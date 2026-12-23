"""A print file of one part that nobody placed prints in the middle of the bed,
a part at the bed's edge is said to be there, and a print in one filament
states the color someone chose or says that nobody chose one.  Every number is
read back from the file that was written."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from kiln.ams_routing import read_file_filaments
from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf, compose_painted_3mf
from kiln.printers.bed_fit import compute_3mf_geometry_bbox, compute_gcode_bbox

trimesh = pytest.importorskip("trimesh")

SLICERS = {
    "prusa": shutil.which("prusa-slicer") or "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer",
    "orca": "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer",
    "bambu": "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio",
}
each_slicer = pytest.mark.parametrize("slicer", [
    pytest.param(path, id=name, marks=pytest.mark.skipif(not os.path.exists(path), reason=f"needs {name}"))
    for name, path in SLICERS.items()
])
#: A 256 mm bed.
PRINTER = "bambu_p1s"


def _box(path: Path, size=(226.0, 140.0, 1.0), at=(0.0, 0.0, 0.0)) -> str:
    """A block with its lowest corner at *at*."""
    box = trimesh.creation.box(extents=size)
    box.apply_translation([at[i] + size[i] / 2 for i in range(3)])
    box.export(str(path))
    return str(path)


def _spans(path: str) -> tuple[float, float, float, float]:
    box = compute_3mf_geometry_bbox(path)
    return box["x_min"], box["x_max"], box["y_min"], box["y_max"]


def _tools() -> dict:
    from kiln.plugins.slicer_tools import _SlicerToolsPlugin

    found: dict = {}

    class _MCP:
        def tool(self, *_a, **kw):
            def keep(fn):
                found[kw.get("name") or fn.__name__] = fn
                return fn
            return keep

    _SlicerToolsPlugin().register(_MCP())
    return found


def _slice(path: str, out: Path, slicer: str, **more) -> dict:
    out.mkdir()
    made = _tools()["slice_model"](
        input_path=path, output_dir=str(out), printer_id=PRINTER, slicer_path=slicer, material="PLA", **more,
    )
    assert made.get("success"), made
    return made


def _gcode(made: dict) -> str:
    return made.get("raw_gcode_path") or made["output_path"]


class TestWhereItIsPlaced:
    def _compose(self, tmp_path, parts, **more):
        from kiln.server import compose_multicolor_3mf as tool

        made = tool(parts=parts, output_path=str(tmp_path / "c.3mf"), printer_id=PRINTER, **more)
        assert made["success"], made
        return made["output_path"]

    def test_one_part_with_no_place_is_centered(self, tmp_path):
        stl = _box(tmp_path / "a.stl")
        path = self._compose(tmp_path, [{"stl_path": stl, "color": "#FFFFFF"}])
        assert _spans(path) == pytest.approx((15.0, 241.0, 58.0, 198.0))

    @pytest.mark.parametrize("place", [{"x": 0, "y": 0}, {"x": 0}, {"y": 3.0}])
    def test_a_place_the_caller_gave_is_kept(self, tmp_path, place):
        stl = _box(tmp_path / "a.stl")
        path = self._compose(tmp_path, [{"stl_path": stl, **place}])
        x, y = float(place.get("x", 0)), float(place.get("y", 0))
        assert _spans(path) == pytest.approx((x, x + 226.0, y, y + 140.0))

    def test_colors_of_one_object_are_centered_together(self, tmp_path):
        body = _box(tmp_path / "body.stl", (60, 40, 4))
        mark = _box(tmp_path / "mark.stl", (10, 10, 1), (5, 5, 4))
        path = self._compose(tmp_path, [
            {"stl_path": body, "extruder": 1, "color": "#FFFFFF"}, {"stl_path": mark, "extruder": 2, "color": "#000000"},
        ])
        assert _spans(path) == pytest.approx((98.0, 158.0, 108.0, 148.0))
        import zipfile

        with zipfile.ZipFile(path) as zf:
            xml = zf.read("3D/3dmodel.model").decode()
        assert xml.count("98.000000 108.000000 0.000000") == 2, "both colors moved by the same amount"

    def test_a_layout_of_separate_parts_is_kept(self, tmp_path):
        a, b = _box(tmp_path / "a.stl", (20, 20, 4)), _box(tmp_path / "b.stl", (20, 20, 4), (60, 0, 0))
        path = self._compose(tmp_path, [{"stl_path": a}, {"stl_path": b, "extruder": 2}])
        assert _spans(path) == pytest.approx((0.0, 80.0, 0.0, 20.0))

    def test_parts_placed_by_a_layout_are_kept(self, tmp_path):
        a = _box(tmp_path / "a.stl", (20, 20, 4))
        made = compose_multicolor_3mf([ColorPart(a, placed=True)], str(tmp_path / "c.3mf"))
        assert _spans(made["output_path"]) == pytest.approx((0.0, 20.0, 0.0, 20.0))

    def test_a_painted_part_is_centered(self, tmp_path):
        mesh = trimesh.load(_box(tmp_path / "a.stl", (20, 20, 4)))
        tris = [tuple(map(tuple, t)) for t in mesh.triangles.tolist()]
        made = compose_painted_3mf(tris, ["#FF0000"] * len(tris), output_path=str(tmp_path / "p.3mf"))
        assert _spans(made["output_path"]) == pytest.approx((118.0, 138.0, 118.0, 138.0))


class TestTheSlice:
    @each_slicer
    def test_the_composed_part_prints_where_the_plain_part_does(self, tmp_path, slicer):
        stl = _box(tmp_path / "a.stl")
        composed = compose_multicolor_3mf(
            [ColorPart(stl, color="#FFFFFF")], str(tmp_path / "c.3mf"), printer_id=PRINTER,
        )["output_path"]
        plain, made = _slice(stl, tmp_path / "s", slicer), _slice(composed, tmp_path / "m", slicer)
        want, got = compute_gcode_bbox(_gcode(plain)), compute_gcode_bbox(_gcode(made))
        for side in ("x_min", "x_max", "y_min", "y_max"):
            assert got[side] == pytest.approx(want[side], abs=0.5), side
        assert got["x_min"] > 5 and got["x_max"] < 251
        assert "at_the_edge" not in made["bed_fit"] and "skirt_dropped" not in made["bed_fit"]
        assert [f.hex6 for f in read_file_filaments(_gcode(made)).filaments] == ["FFFFFF"]
        assert [(f.hex6, f.material) for f in read_file_filaments(_gcode(plain)).filaments] == [(None, "PLA")]

    @each_slicer
    def test_a_part_put_in_the_corner_is_said_to_be_there(self, tmp_path, slicer):
        stl = _box(tmp_path / "a.stl", (60, 40, 1))
        from kiln.server import compose_multicolor_3mf as tool

        corner = tool(
            parts=[{"stl_path": stl, "x": 0, "y": 0}], output_path=str(tmp_path / "c.3mf"), printer_id=PRINTER,
        )["output_path"]
        made = _slice(corner, tmp_path / "m", slicer)
        got = compute_gcode_bbox(_gcode(made))
        assert got["x_min"] < 1 and got["y_min"] < 1, "it prints where it was put"
        said = made["bed_fit"]["at_the_edge"]
        assert "mm from the left side and" in said and "mm from the front" in said and "nearer the middle" in said
        assert said in made["warnings"] and said in made["message"]


def _one_filament_file(path: Path, *extra: str, footprint=(0.2, 0.2, 60.0, 40.0)) -> str:
    x0, y0, x1, y1 = footprint
    path.write_text("\n".join([
        "; generated by a slicer", *extra, "G90", "M83", "G1 Z0.2", ";TYPE:External perimeter", f"G1 X{x0} Y{y0}",
        *(f"G1 X{x} Y{y} E1" for x, y in ((x1, y0), (x1, y1), (x0, y1), (x0, y0))), "",
    ]))
    return str(path)


class TestTheEdgeSentence:
    BED = (256.0, 256.0, 256.0)

    def test_room_to_move_in(self, tmp_path):
        from kiln.printers.bed_fit import at_the_edge_sentence

        said = at_the_edge_sentence(_one_filament_file(tmp_path / "a.gcode"), self.BED)
        assert "0.2 mm from the left side and 0.2 mm from the front" in said and "nearer the middle" in said

    def test_a_part_as_wide_as_the_bed_is_not_told_to_move(self, tmp_path):
        from kiln.printers.bed_fit import at_the_edge_sentence

        path = _one_filament_file(tmp_path / "a.gcode", footprint=(1.0, 100.0, 255.0, 150.0))
        said = at_the_edge_sentence(path, self.BED)
        assert "nearly fills the bed" in said and "nearer the middle" not in said

    def test_a_part_well_in_says_nothing(self, tmp_path):
        from kiln.printers.bed_fit import at_the_edge_sentence

        path = _one_filament_file(tmp_path / "a.gcode", footprint=(20.0, 20.0, 80.0, 80.0))
        assert at_the_edge_sentence(path, self.BED) is None

    def test_a_skirt_that_was_dropped_says_it(self, tmp_path):
        from kiln.printers.bed_fit import at_the_edge_sentence

        path = _one_filament_file(tmp_path / "a.gcode", footprint=(3.0, 20.0, 80.0, 80.0))
        assert at_the_edge_sentence(path, self.BED) is None
        assert "3.0 mm from the left side" in at_the_edge_sentence(path, self.BED, skirt_dropped=True)


class TestTheColor:
    @pytest.mark.parametrize("slot", [1, 2])
    def test_a_file_of_one_filament_states_its_color(self, tmp_path, slot):
        from kiln.multicolor_3mf import one_filament_color

        stl = _box(tmp_path / "a.stl", (20, 20, 4))
        made = compose_multicolor_3mf([ColorPart(stl, extruder=slot, color="#FFFFFF")], str(tmp_path / "c.3mf"))
        assert one_filament_color(made["output_path"]) == "#FFFFFF"
        made = compose_multicolor_3mf([ColorPart(stl, extruder=slot)], str(tmp_path / "d.3mf"))
        assert one_filament_color(made["output_path"]) is None

    @each_slicer
    def test_the_color_someone_chose_is_stated(self, tmp_path, slicer):
        from kiln import declared_color
        from kiln.slicer_profiles import resolve_slicer_profile

        own = tmp_path / "own.ini"
        own.write_text(Path(resolve_slicer_profile(PRINTER)).read_text() + "\nfilament_colour = #123456\n")  # spelling-ok: slicer key
        stl = _box(tmp_path / "a.stl", (20, 20, 1))
        made = _slice(stl, tmp_path / "m", slicer, profile=str(own))
        assert [f.hex6 for f in read_file_filaments(_gcode(made)).filaments] == ["123456"]
        declared_color.record(stl, declared_color.ShownColor(shown="teal", hex6="#008080"))
        made = _slice(stl, tmp_path / "n", slicer, profile=str(own))
        assert [f.hex6 for f in read_file_filaments(_gcode(made)).filaments] == ["008080"]

    @each_slicer
    def test_a_start_names_no_color_nobody_stated(self, tmp_path, slicer, monkeypatch):
        from kiln import server
        from kiln.print_consent import missing_words, slice_facts_words
        from kiln.spool_pick import for_the_start
        from tests.test_an_approval_names_the_saved_version import ORANGE, _Changer

        made = _slice(_box(tmp_path / "a.stl", (20, 20, 1)), tmp_path / "m", slicer)
        path, changer = _gcode(made), _Changer(ORANGE)
        monkeypatch.setattr(server, "_resolve_adapter", lambda name=None: changer)
        facts = server._slice_facts("start_print", path, None, {})
        said = " ".join([
            missing_words(facts), slice_facts_words(facts),
            for_the_start("a.gcode", {"local_file_path": path}, changer.get_ams_status(), approved=None).said,
            *server._resolve_use_ams("auto", None, changer, file_path=path)["warnings"],
        ])
        assert "orange PLA from slot A1" in said
        assert "The file says" not in said and "no loaded spool is close" not in said, said

    def test_the_note_leaves_the_first_line_first(self, tmp_path):
        from kiln.made_with import put_near_the_top
        from kiln.slicer import SLOT_COLORS_LINE

        path = _one_filament_file(tmp_path / "a.gcode", "; filament_colour = #808080")  # spelling-ok: slicer key
        assert put_near_the_top(path, [SLOT_COLORS_LINE + "not_stated"])
        assert Path(path).read_text().splitlines()[0] == "; generated by a slicer"
        assert [f.hex6 for f in read_file_filaments(path).filaments] == [None]
