"""A project PrusaSlicer saved prints its own parts in OrcaSlicer, Bambu
Studio and Creality Print.

PrusaSlicer keeps every part of an object in one mesh, and says in a settings
file of its own which run of triangles is which part: its filament, and
whether it prints, cuts, or marks where supports go.  Pinned here:

* the first class slices one plate with each real program installed: every
  part prints in its own filament, a support blocker keeps supports away and
  prints no plastic, a cut is made, and every part stands where it was placed;
* the file those programs are handed states each part's filament, kind and
  painting, with every corner where the project has it, and a file with
  nothing to state is handed over untouched;
* a modifier is left out and said, and a file whose marks cannot be told from
  its part is refused.

Every class but the first stands in for the slicer.
"""

from __future__ import annotations

import os
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from pathlib import Path

import pytest

from kiln import slicer as sl
from tests import _stated_files as files
from tests._bambu_studio import BAMBU_STUDIO, skip_unless_wanted
from tests.test_slicer_creality import _PROGRAM as _CREALITY
from tests.test_slicer_multi_nozzle import _slicer_that_writes

_ORCA = "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"
_CORE = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
_THEIR_SETTINGS = "Metadata/model_settings.config"

#: One part of an object: its name, its box ``(x0, y0, z0, x1, y1, z1)``, its
#: filament and PrusaSlicer's word for its kind.
_BASE = ("base", (0, 0, 0, 24, 24, 3), 1, "ModelPart")
_TOP = ("top", (0, 0, 3, 24, 24, 6), 2, "ModelPart")
_MARK = (-2, -2, 0, 8, 26, 5)
_FACES = ((0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
          (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7))


def _object(number: int, parts, *, attributes: str = "") -> tuple[str, str]:
    """One object as PrusaSlicer writes it: its mesh, all parts in one, and its record."""
    corners = [(x, y, z) for _n, (x0, y0, z0, x1, y1, z1), _f, _k in parts
               for z in (z0, z1) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in corners)
    faces = "".join(f'<triangle v1="{a + 8 * n}" v2="{b + 8 * n}" v3="{c + 8 * n}"{attributes}/>'
                    for n in range(len(parts)) for a, b, c in _FACES)
    volumes = "".join(
        f'<volume firstid="{12 * n}" lastid="{12 * n + 11}"><metadata type="volume" key="name" value="{name}"/>'
        f'<metadata type="volume" key="volume_type" value="{kind}"/>'
        + (f'<metadata type="volume" key="extruder" value="{filament}"/>' if filament else "") + "</volume>"
        for n, (name, _box, filament, kind) in enumerate(parts)
    )
    return (f'<object id="{number}" type="model"><mesh><vertices>{vertices}</vertices><triangles>{faces}</triangles></mesh></object>',
            f'<object id="{number}" instances_count="1"><metadata type="object" key="name" value="thing {number}"/>{volumes}</object>')


def _project(path: Path, *objects, items=(), also: dict[str, str] | None = None, record=lambda text: text) -> str:
    """The *objects* as a project PrusaSlicer saved: *items* places them
    (``(object, x, y, prints)``), *record* edits the settings file."""
    from kiln.multicolor_3mf import _CONTENT_TYPES, _RELS

    placed = items or [(n, 90 + 40 * (n - 1), 90, True) for n in range(1, len(objects) + 1)]
    build = "".join(f'<item objectid="{n}" transform="1 0 0 0 1 0 0 0 1 {x} {y} 0" printable="{int(prints)}"/>' for n, x, y, prints in placed)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr("3D/3dmodel.model", (
            '<?xml version="1.0" encoding="UTF-8"?>\n<model unit="millimeter" xml:lang="en-US"'
            ' xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
            ' xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06">\n'
            ' <metadata name="slic3rpe:Version3mf">1</metadata>\n <metadata name="Application">PrusaSlicer-2.9.4</metadata>\n'
            f" <resources>{''.join(mesh for mesh, _ in objects)}</resources>\n <build>{build}</build>\n</model>\n"))
        zf.writestr("Metadata/Slic3r_PE_model.config", record(f"<config>{''.join(said for _, said in objects)}</config>"))
        for name, text in (also or {}).items():
            zf.writestr(name, text)
    return str(path)


def _profile(printer: str = "bambu_a1") -> str:
    from kiln.slicer_profiles import resolve_slicer_profile

    return resolve_slicer_profile(printer)


# ---------------------------------------------------------------------------
# What each program prints
# ---------------------------------------------------------------------------

#: A slab on one leg, its underside in the air all round.
_LEG, _SLAB = (10, 10, 0, 20, 20, 12), (0, 0, 12, 30, 30, 15)


def _plastic(gcode_path: str) -> dict[tuple[str, bool], list[tuple[float, float, float]]]:
    """Where plastic is laid, ``(x, y, z)``, per filament and whether it is
    support; the skirt, the towers and the printer's own lines left out."""
    laid = defaultdict(list)
    x = y = z = 0.0
    tool, kind = "0", "Custom"
    for line in Path(gcode_path).read_text(errors="replace").splitlines():
        if found := re.match(r"T(\d{1,2})\b", line):
            tool = found[1]
        elif found := re.match(r";\s*(?:Z|Z_HEIGHT):\s*([\d.]+)", line):
            z = float(found[1])
        elif found := re.match(r";\s*(?:TYPE|FEATURE):\s*(.+?)\s*$", line):
            kind = found[1].lower()
        elif re.match(r"G[123] ", line):
            at = {axis: float(value) for axis, value in re.findall(r"\b([XYE])(-?\d*\.?\d+)", line)}
            nx, ny = at.get("X", x), at.get("Y", y)
            if at.get("E", 0) > 0 and (nx, ny) != (x, y) and not re.search("custom|skirt|brim|tower", kind):
                laid[tool, "support" in kind].append(((x + nx) / 2, (y + ny) / 2, z))
            x, y = nx, ny
    return laid


@pytest.mark.parametrize("program, printer", [
    pytest.param(_ORCA, "bambu_a1", id="orcaslicer", marks=pytest.mark.skipif(not os.access(_ORCA, os.X_OK), reason="OrcaSlicer not installed")),
    pytest.param(BAMBU_STUDIO, "bambu_a1", id="bambustudio", marks=skip_unless_wanted()),
    pytest.param(_CREALITY, "creality_k1", id="crealityprint", marks=pytest.mark.skipif(_CREALITY is None, reason="Creality Print not installed")),
])
def test_every_part_marks_and_cuts_as_the_project_says(tmp_path, program, printer):
    """Two tables, the first on filament 1 with a support blocker under one
    end of its top, the second on filament 2 with that end cut away."""
    plate = _project(
        tmp_path / "tables.3mf",
        _object(1, (("leg", _LEG, 1, "ModelPart"), ("top", _SLAB, 1, "ModelPart"), ("no", (-2, -2, 0, 8, 32, 13), None, "SupportBlocker"))),
        _object(2, (("leg", _LEG, 2, "ModelPart"), ("top", _SLAB, 2, "ModelPart"), ("cut", (-2, -2, 11, 8, 32, 16), None, "NegativeVolume"))),
        items=((1, 50, 90, True), (2, 120, 90, True)),
    )
    made = sl.slice_file(plate, output_dir=str(tmp_path / "out"), profile=_profile(printer), slicer_path=program)
    laid = _plastic(made.output_path)
    part = {tool: points for (tool, support), points in laid.items() if not support}
    support = [point for (_tool, is_support), points in laid.items() if is_support for point in points]

    def spans(points):
        return [(round(min(p[axis] for p in points)), round(max(p[axis] for p in points))) for axis in (0, 1)]

    assert {tool: spans(points) for tool, points in part.items()} == {"0": [(50, 80), (90, 120)], "1": [(128, 150), (90, 120)]}
    ends = {name: [p for p in support if low < p[0] < high and 1 < p[2] < 11] for name, low, high in (("no", 50, 54), ("yes", 76, 80))}
    assert ends["yes"] and not ends["no"], "supports stand under the end of the top with no blocker, and only there"
    assert not [p for p in part["0"] if p[0] < 59 and p[2] < 11], "the blocker itself printed as plastic"


# ---------------------------------------------------------------------------
# The file the slicer is handed
# ---------------------------------------------------------------------------


def _corners(path: str) -> list[tuple]:
    """Every triangle's three corners where the file places them, leaving out
    an item it says not to print; read apart from Kiln's own readers."""
    with zipfile.ZipFile(path) as zf:
        root = ET.fromstring(zf.read("3D/3dmodel.model"))  # noqa: S314 -- the test's own file
    objects = {o.get("id"): o for o in root.iter(f"{_CORE}object")}

    def of(object_id: str) -> list[tuple]:
        found = [t for c in objects[object_id].iter(f"{_CORE}component") for t in of(c.get("objectid"))]
        at = [tuple(float(v.get(axis)) for axis in "xyz") for v in objects[object_id].iter(f"{_CORE}vertex")]
        return found + [tuple(at[int(t.get(k))] for k in ("v1", "v2", "v3")) for t in objects[object_id].iter(f"{_CORE}triangle")]

    placed = []
    for item in root.iter(f"{_CORE}item"):
        if item.get("printable") != "0":
            move = [float(n) for n in item.get("transform").split()[-3:]]
            placed += [tuple(tuple(round(c + m, 4) for c, m in zip(corner, move, strict=True)) for corner in face)
                       for face in of(item.get("objectid"))]
    return sorted(placed)


def _stated(path: str) -> list[list[tuple[str, str, str, int]]] | None:
    """Per object of their settings file, each part's name, kind, filament
    and how many triangles its mesh holds; ``None`` for a file with no such
    settings."""
    with zipfile.ZipFile(path) as zf:
        if _THEIR_SETTINGS not in zf.namelist():
            return None
        model = ET.fromstring(zf.read("3D/3dmodel.model"))  # noqa: S314 -- the test's own file
        settings = ET.fromstring(zf.read(_THEIR_SETTINGS))  # noqa: S314 -- the test's own file
    held = {o.get("id"): len(list(o.iter(f"{_CORE}triangle"))) for o in model.iter(f"{_CORE}object")}

    def said(part: ET.Element, key: str) -> str:
        return next(md.get("value") for md in part.findall("metadata") if md.get("key") == key)

    return [[(said(p, "name"), p.get("subtype"), said(p, "extruder"), held[p.get("id")]) for p in obj.findall("part")]
            for obj in settings.iter("object")]


@pytest.fixture
def handed(monkeypatch, tmp_path):
    """Slice with a stand-in for OrcaSlicer, and return the file it was
    handed (a copy, kept past the slice) with the result."""
    monkeypatch.setattr(
        sl, "find_slicer", lambda path=None: sl.SlicerInfo(path="/fake/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2:"),
    )

    def slice_it(source: str, **asked) -> tuple[str, sl.SliceResult]:
        kept = tmp_path / "handed.3mf"
        kept.unlink(missing_ok=True)
        run = _slicer_that_writes("; generated by a stand-in\n", {}, body="T0\nG1 X1 E1\nT1\nG1 X2 E1\n")

        def keeping(cmd, **kwargs):
            kept.write_bytes(Path(cmd[-1]).read_bytes())
            return run(cmd, **kwargs)

        monkeypatch.setattr(sl, "_run_slicer_with_startup_retry", keeping)
        result = sl.slice_file(source, output_dir=str(tmp_path / "out"), profile=_profile(), **asked)
        return str(kept), result

    return slice_it


class TestTheFileHandedOver:
    def test_each_part_is_stated_on_its_own_filament_with_every_corner_in_place(self, handed, tmp_path):
        source = _project(tmp_path / "slabs.3mf", _object(1, (_BASE, _TOP)))
        given, _ = handed(source)
        assert _stated(given) == [[("base", "normal_part", "1", 12), ("top", "normal_part", "2", 12)]]
        assert _corners(given) == _corners(source)

    @pytest.mark.parametrize("word, kind", [
        ("NegativeVolume", "negative_part"), ("SupportBlocker", "support_blocker"), ("SupportEnforcer", "support_enforcer"),
    ])
    @pytest.mark.parametrize("top", [_TOP, ("top", _TOP[1], 1, "ModelPart")], ids=["two filaments", "one filament"])
    def test_a_part_that_is_not_plastic_keeps_its_kind(self, handed, tmp_path, word, kind, top):
        source = _project(tmp_path / "marked.3mf", _object(1, (_BASE, top, ("mark", _MARK, None, word))))
        given, result = handed(source)
        assert _stated(given) == [[("base", "normal_part", "1", 12), ("top", "normal_part", str(top[2]), 12), ("mark", kind, "1", 12)]]
        assert _corners(given) == _corners(source)
        assert "Left out" not in result.message

    @pytest.mark.parametrize("words", [
        'key="volume_type" value="ParameterModifier"', 'key="modifier" value="1"',
    ], ids=["today's word", "an older PrusaSlicer's"])
    def test_a_modifier_is_left_out_and_said(self, handed, tmp_path, words):
        source = _project(
            tmp_path / "modified.3mf", _object(1, (_BASE, _TOP, ("denser", _MARK, None, "ParameterModifier"))),
            record=lambda text: text.replace('key="volume_type" value="ParameterModifier"', words),
        )
        given, result = handed(source)
        assert _stated(given) == [[("base", "normal_part", "1", 12), ("top", "normal_part", "2", 12)]]
        assert "Left out, because its settings are PrusaSlicer's own: 1 modifier." in result.message

    def test_copies_are_kept_and_one_set_not_to_print_is_not(self, handed, tmp_path):
        source = _project(tmp_path / "copies.3mf", _object(1, (_BASE, _TOP)),
                          items=((1, 60, 90, True), (1, 120, 90, True), (1, 180, 90, False)))
        given, _ = handed(source)
        assert [len(parts) for parts in _stated(given)] == [2, 2]
        assert _corners(given) == _corners(source) and len(_corners(given)) == 48

    def test_objects_of_their_own_and_painting_are_stated_too(self, handed, tmp_path):
        source = _project(
            tmp_path / "objects.3mf",
            _object(1, (_BASE,), attributes=' slic3rpe:mmu_segmentation="8"'), _object(2, (("base", _BASE[1], 2, "ModelPart"),)),
        )
        given, _ = handed(source)
        assert _stated(given) == [[("base", "normal_part", "1", 12)], [("base", "normal_part", "2", 12)]]
        assert zipfile.ZipFile(given).read("3D/3dmodel.model").count(b'paint_color="8"') == 12

    def test_a_printer_that_feeds_one_filament_is_handed_one(self, handed, tmp_path):
        source = _project(tmp_path / "marked.3mf", _object(
            1, (_BASE, _TOP, ("mark", _MARK, None, "SupportBlocker")), attributes=' slic3rpe:mmu_segmentation="8"'))
        given, _ = handed(source, one_feed=True)
        assert [filament for parts in _stated(given) for _n, _k, filament, _t in parts] == ["1", "1", "1"]
        assert b"paint_color=" not in zipfile.ZipFile(given).read("3D/3dmodel.model")

    def test_a_file_with_nothing_to_state_is_handed_over_untouched(self, handed, tmp_path):
        """One filament and only plastic; settings those programs read; and a
        plastic part Kiln cannot find in the mesh."""
        gap = _project(tmp_path / "gap.3mf", _object(1, (_BASE, _TOP)), record=lambda text: text.replace('lastid="11"', 'lastid="10"'))
        for name, source, asked in (
            ("one filament", _project(tmp_path / "one.3mf", _object(1, (_BASE, _TOP))), {"one_feed": True}),
            ("both settings", _project(tmp_path / "both.3mf", _object(1, (_BASE, _TOP)), also={_THEIR_SETTINGS: "<config/>"}), {}),
            ("Kiln's own", str(files.compose(tmp_path)), {}),
            ("a gap", gap, {}),
        ):
            given, _ = handed(source, **asked)
            assert Path(given).read_bytes() == Path(source).read_bytes(), name

    def test_parts_past_the_limit_are_not_read_and_a_name_is_kept_short(self, handed, tmp_path, monkeypatch):
        """Every copy counts: two copies of two parts are four."""
        from kiln import multicolor_3mf

        source = _project(tmp_path / "copies.3mf", _object(1, (("n" * 5000, *_BASE[1:]), _TOP)), items=((1, 60, 90, True), (1, 120, 90, True)))
        monkeypatch.setattr(multicolor_3mf, "_MAX_PARTS_READ", 4)
        given, _ = handed(source)
        assert [len(name) for parts in _stated(given) for name, *_ in parts] == [200, 3, 200, 3]
        monkeypatch.setattr(multicolor_3mf, "_MAX_PARTS_READ", 3)
        given, _ = handed(source)
        assert Path(given).read_bytes() == Path(source).read_bytes()

    def test_marks_that_cannot_be_told_from_the_part_are_refused(self, handed, tmp_path):
        source = _project(tmp_path / "unclear.3mf", _object(1, (_BASE, ("mark", _MARK, None, "SupportBlocker"))),
                          record=lambda text: text.replace('lastid="11"', 'lastid="10"'))
        with pytest.raises(sl.SlicerError, match="holds a shape that is not meant to print.*Slice it with PrusaSlicer"):
            handed(source)
