"""Two-filament 3MFs that state their slot colors in each way a file can, and
readers for what a slice made of them.

Every file here states slot 1 charcoal and slot 2 orange (:data:`STATED`),
the first part (a box) on slot 1 and the second (a smaller box) on slot 2.
The readers measure the slicer's own output as values: the color it wrote
for each filament, which filaments it printed with, and what the wrapped
printer file says each filament is.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

CHARCOAL = "#303030"
ORANGE = "#FF6B2B"
#: Slot 1, slot 2: what every file here states.
STATED = [CHARCOAL, ORANGE]
#: The plastic each slot is stated as, in the files that state one.
STATED_TYPES = ["PLA", "PETG"]

MODEL = "3D/3dmodel.model"
MATERIAL_NS = "http://schemas.microsoft.com/3dmanufacturing/material/2015/02"
CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
SLIC3RPE_NS = "http://schemas.slic3r.org/3mf/2017/06"


def compose(tmp_path: Path, *, second_listed_first: bool = False) -> Path:
    """A Kiln-composed file: a box on slot 1 in charcoal and a smaller box
    on slot 2 in orange, listed in slot order unless *second_listed_first*."""
    import trimesh

    from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

    body, mark = tmp_path / "body.stl", tmp_path / "mark.stl"
    trimesh.creation.box(extents=(24, 24, 6)).export(body)
    trimesh.creation.box(extents=(12, 12, 4)).export(mark)
    parts = [
        ColorPart(stl_path=str(body), extruder=1, name="body", color=CHARCOAL, x=90, y=90),
        ColorPart(stl_path=str(mark), extruder=2, name="mark", color=ORANGE, x=150, y=150),
    ]
    if second_listed_first:
        parts.reverse()
    out = tmp_path / ("listed_out_of_order.3mf" if second_listed_first else "composed.3mf")
    result = compose_multicolor_3mf(parts, str(out), printer_id="bambu_a1")
    assert result.get("success"), result
    return out


def compose_three_slots_two_colors(tmp_path: Path) -> Path:
    """Three boxes on slots 1-3, the first and third both charcoal: two
    slots stated in one color (the shape of copies printed in colors)."""
    import trimesh

    from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

    box = tmp_path / "copy.stl"
    trimesh.creation.box(extents=(16, 16, 5)).export(box)
    parts = [
        ColorPart(stl_path=str(box), extruder=i + 1, name=f"copy {i + 1}", color=color, x=70 + 45 * i, y=120)
        for i, color in enumerate(THREE_SLOTS)
    ]
    out = tmp_path / "three_slots.3mf"
    result = compose_multicolor_3mf(parts, str(out), printer_id="bambu_a1")
    assert result.get("success"), result
    return out


#: Slots 1-3 of :func:`compose_three_slots_two_colors`.
THREE_SLOTS = [CHARCOAL, ORANGE, CHARCOAL]


def rewrite(src: Path, dst: Path, edit_model=None, extra: dict[str, str] | None = None) -> Path:
    """*src* copied to *dst*, its model member passed through *edit_model*
    and the *extra* members added."""
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as zout:
        for name in zin.namelist():
            data = zin.read(name)
            if name == MODEL and edit_model is not None:
                data = edit_model(data)
            zout.writestr(name, data)
        for name, text in (extra or {}).items():
            zout.writestr(name, text)
    return dst


def prefix_renamed(new: bytes):
    """An edit binding the materials namespace to *new* instead of ``m``."""
    def edit(raw: bytes) -> bytes:
        return (
            raw.replace(b"xmlns:m=", b"xmlns:" + new + b"=")
            .replace(b"<m:", b"<" + new + b":")
            .replace(b"</m:", b"</" + new + b":")
        )
    return edit


def palette_in_default_namespace(raw: bytes) -> bytes:
    raw = raw.replace(b'xmlns:m="' + MATERIAL_NS.encode() + b'"', b"")
    raw = raw.replace(b"<m:colorgroup ", b'<colorgroup xmlns="' + MATERIAL_NS.encode() + b'" ')
    return raw.replace(b"<m:color ", b"<color ").replace(b"</m:colorgroup>", b"</colorgroup>")


def python_xml_round_trip(raw: bytes) -> bytes:
    """The model read and written back with Python's own XML library, the
    way an agent editing a 3MF writes it: the core namespace kept as the
    default and PrusaSlicer's prefix kept, the materials namespace given the
    prefix the library picks."""
    ET.register_namespace("", CORE_NS)
    ET.register_namespace("slic3rpe", SLIC3RPE_NS)
    try:
        # The test's own file, built above: no outside input is parsed here.
        return ET.tostring(ET.fromstring(raw), encoding="utf-8", xml_declaration=True)  # noqa: S314
    finally:
        ET._namespace_map.pop(CORE_NS, None)  # noqa: SLF001 -- leave the library as found
        ET._namespace_map.pop(SLIC3RPE_NS, None)  # noqa: SLF001


def without_palette(raw: bytes) -> bytes:
    raw = re.sub(rb"\s*<m:colorgroup\b.*?</m:colorgroup>", b"", raw, flags=re.S)
    return re.sub(rb' pid="\d+" p1="\d+"', b"", raw)


def without_any_color(src: Path, dst: Path) -> Path:
    """*src* with every color statement taken out: no palette, no colors in
    its object settings, no saved project colors."""
    rewrite(src, dst, without_palette)
    out = dst.with_name(dst.stem + "_bare.3mf")
    with zipfile.ZipFile(dst) as zin, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zout:
        for name in zin.namelist():
            data = zin.read(name)
            if name.lower().endswith(".config"):
                data = re.sub(rb'\s*<metadata\s+key="color"\s+value="[^"]*"\s*/>', b"", data)
            zout.writestr(name, data)
    return out


def palette_as_basematerials(raw: bytes) -> bytes:
    group = re.search(rb'<m:colorgroup id="(\d+)">', raw)
    assert group is not None
    bases = b"".join(
        b'<base name="' + name + b'" displaycolor="' + color.encode() + b'FF"/>'
        for name, color in ((b"charcoal", CHARCOAL), (b"orange", ORANGE))
    )
    raw = re.sub(
        rb"<m:colorgroup\b.*?</m:colorgroup>",
        b'<basematerials id="' + group.group(1) + b'">' + bases + b"</basematerials>",
        raw,
        flags=re.S,
    )
    return raw.replace(b'xmlns:m="' + MATERIAL_NS.encode() + b'"', b"")


def project_settings(colors: list[str] = STATED, types: list[str] | None = None) -> dict[str, str]:
    """The member a Bambu Studio or OrcaSlicer project saves its filaments in."""
    settings: dict[str, list[str]] = {"filament_colour": [c + "FF" for c in colors]}  # spelling-ok: slicer key
    if types:
        settings["filament_type"] = list(types)
    return {"Metadata/project_settings.config": json.dumps(settings)}


def prusa_project_settings(colors: list[str] = STATED) -> dict[str, str]:
    """The member a PrusaSlicer project saves its settings in."""
    quoted = ";".join(f'"{c}"' for c in colors)
    return {
        "Metadata/Slic3r_PE.config": (
            "; generated by PrusaSlicer 2.9.4\n"
            f"; extruder_colour = {quoted}\n"  # spelling-ok: slicer key
            "; filament_colour = #FFFFFF;#FFFFFF\n"  # spelling-ok: slicer key
        )
    }


BAMBU_STUDIO = "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"


def bambu_studio_project(tmp_path: Path, binary: str) -> Path:
    """The composed file saved as a project by Bambu Studio's own command
    line, its two filaments set to the stated colors: the shape a project
    downloaded from a model site has (no palette; the colors in the
    project's own settings; each object in a model file of its own)."""
    import subprocess

    from kiln.slicer_orca import ini_to_settings, write_orca_presets
    from kiln.slicer_profiles import resolve_slicer_profile

    work = (tmp_path / "bambu_studio").resolve()
    work.mkdir()
    presets = write_orca_presets(
        ini_to_settings(resolve_slicer_profile("bambu_a1")), str(work), name="kiln_bambu_a1", filament_colors=STATED,
    )
    out = work / "project.3mf"
    subprocess.run(
        [binary, "--slice", "0", "--arrange", "0", "--orient", "0",
         "--load-settings", f"{presets.machine_path};{presets.process_path}",
         "--load-filaments", ";".join(presets.filament_paths),
         "--export-3mf", out.name, "--outputdir", str(work), str(compose(tmp_path).resolve())],
        capture_output=True, timeout=300, check=False,
    )
    assert out.is_file(), "Bambu Studio wrote no project"
    with zipfile.ZipFile(out) as zf:
        raw = b"".join(zf.read(n) for n in zf.namelist() if n.endswith(".model"))
        assert b"colorgroup" not in raw and "Metadata/project_settings.config" in zf.namelist()
    return out


# ---------------------------------------------------------------------------
# What a slice made
# ---------------------------------------------------------------------------

_SETTING = re.compile(r"^;\s*([A-Za-z_]+)\s*=\s*(.*?)\s*$", re.M)


def gcode_settings(gcode: str) -> dict[str, str]:
    """Every ``; key = value`` line of a G-code file, the first of each."""
    out: dict[str, str] = {}
    for key, value in _SETTING.findall(gcode):
        out.setdefault(key, value)
    return out


def gcode_colors(gcode: str) -> list[str]:
    """The color the G-code says each filament is, ``#RRGGBB``, in slot order."""
    value = gcode_settings(gcode).get("filament_colour", "")  # spelling-ok: slicer key
    return [w.strip().strip("\"'")[:7].upper() for w in re.split(r"[;,]", value) if w.strip().strip("\"'")]


def gcode_types(gcode: str) -> list[str]:
    value = gcode_settings(gcode).get("filament_type", "")
    return [w.strip().strip("\"'") for w in re.split(r"[;,]", value) if w.strip()]


_TOOL = re.compile(r"^T(\d+)\b")
_EXTRUDE = re.compile(r"^G[123]\b[^;]*\bE(\d*\.?\d+)")


def gcode_tools_that_print(gcode: str) -> set[int]:
    """Each tool (0-based slot) the G-code extrudes plastic with after
    selecting it; extrusion before any tool is chosen is not counted."""
    tool: int | None = None
    printing: set[int] = set()
    for line in gcode.splitlines():
        chosen = _TOOL.match(line)
        if chosen:
            tool = int(chosen.group(1))
            continue
        if tool is not None and tool not in printing:
            moved = _EXTRUDE.match(line)
            if moved and float(moved.group(1)) > 0:
                printing.add(tool)
    return printing


def wrapped_colors(path: Path) -> dict[str, list[str]]:
    """What a wrapped printer file (``.gcode.3mf``) says each filament is:
    the slice record's filaments and the plate record's list, by member."""
    out: dict[str, list[str]] = {}
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            if name.endswith("slice_info.config"):
                text = zf.read(name).decode("utf-8", errors="replace")
                found = sorted(
                    (int(i), c.upper()[:7])
                    for i, c in re.findall(r'<filament\b[^>]*\bid="(\d+)"[^>]*\bcolor="([^"]+)"', text)
                )
                out[name] = [c for _, c in found]
            elif re.search(r"Metadata/plate_\d+\.json$", name):
                colors = json.loads(zf.read(name)).get("filament_colors")
                if colors:
                    out[name] = [str(c).upper()[:7] for c in colors]
    return out
