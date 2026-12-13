"""A pause a person placed in their own file runs the printer's own pause
command, in every slicer Kiln drives.

The command is the printer setting ``pause_print_gcode``; the OrcaSlicer
family reads it as ``machine_pause_gcode``.  Creality Print slices a project
as a copy Kiln writes, and that copy keeps the person's per-layer list.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import pytest

from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf, one_object_copy
from kiln.slicer_orca import settings_to_orca_presets

_PER_LAYER = "Metadata/custom_gcode_per_layer.xml"
_PAUSE_AT_3MM = (
    '<?xml version="1.0" encoding="utf-8"?>\n<custom_gcodes_per_layer>\n<plate>\n<plate_info id="1"/>\n'
    '<layer top_z="3" type="1" extruder="1" color="" extra="swap" gcode=""/>\n'
    '<mode value="SingleExtruder"/>\n</plate>\n</custom_gcodes_per_layer>\n'
)
_SLICERS = {
    "orcaslicer": "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer",
    "bambustudio": "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio",
    "crealityprint": "/Applications/Creality Print.app/Contents/MacOS/CrealityPrint",
}
_PAUSE_MARK = re.compile(r"^;\s*PAUSE_PRINT(?:ING)?\b")


def _project_with_a_pause(tmp_path: Path, *, saved_by: str = "Kiln") -> str:
    """A one-box plate whose per-layer list pauses at 3 mm, as *saved_by* wrote it."""
    import trimesh

    stl = tmp_path / "box.stl"
    trimesh.creation.box(extents=(30, 30, 6)).export(str(stl))
    made = compose_multicolor_3mf([ColorPart(stl_path=str(stl), name="box")], str(tmp_path / "plain.3mf"))
    assert made["success"], made
    out = tmp_path / "paused.3mf"
    with zipfile.ZipFile(made["output_path"]) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == "3D/3dmodel.model" and saved_by != "Kiln":
                data = data.replace(b'name="Application">Kiln<', f'name="Application">{saved_by}<'.encode())
            dst.writestr(name, data)
        dst.writestr(_PER_LAYER, _PAUSE_AT_3MM)
    return str(out)


def test_the_printers_pause_reaches_the_orca_family_with_its_line_breaks():
    presets = settings_to_orca_presets({"pause_print_gcode": "M117 Swap\\nM601"})
    assert presets.machine["machine_pause_gcode"] == "M117 Swap\nM601"


def test_a_preset_with_no_pause_stated_leaves_the_slicers_own():
    assert "machine_pause_gcode" not in settings_to_orca_presets({}).machine


def test_a_project_copied_as_kilns_plate_keeps_its_pauses_and_drops_the_other_slicers_settings(tmp_path):
    project = _project_with_a_pause(tmp_path, saved_by="OrcaSlicer-2.3.2")
    copy = tmp_path / "copy.3mf"
    assert one_object_copy(project, str(copy), as_kiln_plate=True)
    with zipfile.ZipFile(copy) as zf:
        kept = zf.read(_PER_LAYER).decode()
        assert '<layer top_z="3" type="1" extruder="1" color="" extra="swap" gcode=""/>' in kept
        assert "Metadata/project_settings.config" not in zf.namelist()


def _copied_list(tmp_path: Path, entries: str) -> str | None:
    project = _project_with_a_pause(tmp_path, saved_by="OrcaSlicer-2.3.2")
    doctored = tmp_path / "doctored.3mf"
    with zipfile.ZipFile(project) as src, zipfile.ZipFile(doctored, "w", zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            dst.writestr(name, _PAUSE_AT_3MM.replace(
                '<layer top_z="3" type="1" extruder="1" color="" extra="swap" gcode=""/>', entries,
            ) if name == _PER_LAYER else src.read(name))
    copy = tmp_path / "doctored_copy.3mf"
    assert one_object_copy(str(doctored), str(copy), as_kiln_plate=True)
    with zipfile.ZipFile(copy) as zf:
        return zf.read(_PER_LAYER).decode() if _PER_LAYER in zf.namelist() else None


def test_a_copy_keeps_the_stops_and_none_of_the_gcode_the_list_carries(tmp_path):
    """A per-layer list can also carry G-code of the file's own (an entry of
    its own kind, a pause's saved command, a note with a line break in it).
    The copy holds the stops and where they are, never that."""
    kept = _copied_list(
        tmp_path,
        '<layer top_z="2" type="4" extruder="1" color="" extra="M104 S300" gcode="M104 S300"/>\n'
        '<layer top_z="3" type="1" extruder="1" color="" extra="swap&#10;M104 S300" gcode="M104 S300"/>\n'
        '<layer top_z="4" type="0" extruder="2" color="#FF8000" extra="" gcode="M600"/>',
    )
    assert kept is not None
    assert "M104" not in kept and "M600" not in kept and "&#10;" not in kept
    assert 'type="4"' not in kept
    assert '<layer top_z="3" type="1" extruder="1" color="" extra="" gcode=""/>' in kept
    assert '<layer top_z="4" type="0" extruder="2" color="#FF8000" extra="" gcode=""/>' in kept


def test_a_list_with_no_stop_in_it_is_not_copied(tmp_path):
    assert _copied_list(tmp_path, '<layer top_z="2" type="4" extruder="1" color="" extra="G28" gcode="G28"/>') is None


def _ini_with_pause(tmp_path: Path, word: str) -> str:
    from kiln.slicer_profiles import resolve_slicer_profile

    lines = [
        line for line in Path(resolve_slicer_profile("bambu_a1")).read_text().splitlines()
        if not line.startswith(("pause_print_gcode", "color_change_gcode"))
    ]
    ini = tmp_path / "with_pause.ini"
    ini.write_text("\n".join([*lines, f"pause_print_gcode = {word}", ""]))
    return str(ini)


def _what_the_pause_runs(gcode_path: str) -> list[str]:
    """The commands written at each pause marker, up to the next comment."""
    lines = Path(gcode_path).read_text(errors="replace").splitlines()
    found = []
    for index, line in enumerate(lines):
        if _PAUSE_MARK.match(line.strip()):
            said = []
            for after in lines[index + 1: index + 6]:
                if after.strip().startswith(";"):
                    break
                if after.strip():
                    said.append(after.strip())
            found.append(" | ".join(said))
    return found


_SAVED = Path(__file__).parent / "data" / "paused_projects"


@pytest.mark.parametrize(
    ("slicer", "made_by"),
    [
        ("orcaslicer", "kiln"),
        ("orcaslicer", "orcaslicer_saved"),
        ("bambustudio", "bambu_studio_saved"),
        ("crealityprint", "kiln"),
        ("crealityprint", "orcaslicer_saved"),
    ],
)
def test_a_real_slice_stops_where_the_person_paused(tmp_path, slicer, made_by):
    """Each slicer, with a file it is handed in real use: Kiln's own plate, or
    a project the person saved in their slicer (each pauses at 3 mm).  The
    printer's word here is one the saved projects do not carry, so the pause
    can only run what Kiln states for the printer."""
    path = _SLICERS[slicer]
    if not Path(path).exists():
        pytest.skip(f"needs {slicer}")
    from kiln.slicer import slice_file

    if made_by == "kiln":
        source = _project_with_a_pause(tmp_path)
    else:
        source = _saved_with_its_own_word(tmp_path, made_by)
    result = slice_file(
        source, output_dir=str(tmp_path / "out"), output_name="paused.gcode",
        profile=_ini_with_pause(tmp_path, "M601"), slicer_path=path,
    )
    assert result.success, result.message
    ran = _what_the_pause_runs(result.output_path)
    # Bambu Studio is handed this printer's own settings where Kiln has them,
    # and then its own pause; never the word the file saved for itself.
    assert ran == ["M601"] or (slicer == "bambustudio" and ran == ["M400 U1"]), ran


_FILES_OWN_WORD = "M998"


def _saved_with_its_own_word(tmp_path: Path, made_by: str) -> str:
    """The project *made_by* saved, its own pause command changed to one no
    printer setting here states, so a slice that ran the file's word shows."""
    import json

    source = tmp_path / "saved.3mf"
    with zipfile.ZipFile(_SAVED / f"{made_by}_pause_at_3mm.3mf") as src, zipfile.ZipFile(
        source, "w", zipfile.ZIP_DEFLATED,
    ) as dst:
        for name in src.namelist():
            data = src.read(name)
            if name == _PER_LAYER:
                data = data.replace(b'gcode="M400 U1"', f'gcode="{_FILES_OWN_WORD}"'.encode())
            elif name == "Metadata/project_settings.config":
                settings = json.loads(data)
                assert settings.get("machine_pause_gcode") == "M400 U1"
                settings["machine_pause_gcode"] = _FILES_OWN_WORD
                data = json.dumps(settings).encode()
            dst.writestr(name, data)
    return str(source)


def test_a_list_built_to_be_slow_to_read_is_read_quickly_or_left_out():
    """Thousands of plates that never close, and a list past the size read."""
    import time

    from kiln.multicolor_3mf import _layer_stops_only

    started = time.monotonic()
    assert _layer_stops_only(("<plate>" * 30000).encode()) is None
    assert _layer_stops_only(b"<plate>" + b" " * (300 * 1024) + b"</plate>") is None
    assert time.monotonic() - started < 1.0
