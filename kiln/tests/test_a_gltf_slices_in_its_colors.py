"""A glTF handed to any slicing door is sliced in its colors.

A slicer opens no ``.glb`` or ``.gltf``, so the shared slice step makes the
file it is handed (:func:`kiln.colored_model.file_to_slice`).  These tests
give real files to the terminal command, the slicing tools and the engine,
catch the file each hands the slicer, and read that file for numbers: the
filaments and their colors, the triangles per color, the size in millimeters
and where it stands on the bed.

Covered:

* two or more material colors: a print file in those colors, a body for each
  when they are bodies, one painted object when they are faces of one surface;
* one color, or none: one shape, with no word about colors;
* colors no filament can be (a picture, colors on the points, more colors
  than one surface takes): one shape, and the reply says it prints in one
  color and why;
* a yes for the file covers the file made of it, and the check before a
  print judges that same file;
* one list of the file types every slicing door takes.

The last class slices with a slicer installed here and reads the G-code.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("trimesh")

import kiln.server as srv  # noqa: E402
from kiln import slicer as engine  # noqa: E402
from kiln.multicolor_3mf import detect_3mf_multicolor, multicolor_filament_colors  # noqa: E402
from tests.test_colored_model import _ONE_PIXEL  # noqa: E402

_FACES = (
    (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
    (2, 3, 7), (2, 7, 6), (1, 2, 6), (1, 6, 5), (3, 0, 4), (3, 4, 7),
)
#: The two triangles of a box that face +Y, which is up in a glTF.
_TOP = (6, 7)

RED, BLUE = [1.0, 0.0, 0.0, 1.0], [0.0, 0.0, 1.0, 1.0]
A1_MINI_MIDDLE = 90.0


def _box(lo: tuple[float, float, float], hi: tuple[float, float, float]) -> list[tuple[float, ...]]:
    (x0, y0, z0), (x1, y1, z1) = lo, hi
    corners = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
               (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    return [tuple(v * 0.001 for v in corner) for corner in corners]


CUBE = _box((0, 0, 0), (20, 20, 20))
CAP = _box((0, 20, 0), (20, 30, 20))


def _plain(name: str, factor: list[float]) -> dict[str, Any]:
    return {"name": name, "pbrMetallicRoughness": {"baseColorFactor": factor}}


def _gltf(path: Path, pieces: list[tuple[list[Any], Any, int | None]], materials: list[dict[str, Any]],
          *, on_points: bool = False) -> str:
    """A glTF of one mesh: ``(points in meters, triangles, material)`` a piece."""
    import base64

    blob, views, accessors, primitives = b"", [], [], []

    def put(data: bytes, component: int, count: int, kind: str, **more: Any) -> int:
        nonlocal blob
        views.append({"buffer": 0, "byteOffset": len(blob), "byteLength": len(data)})
        blob += data
        accessors.append({"bufferView": len(views) - 1, "componentType": component, "count": count, "type": kind, **more})
        return len(accessors) - 1

    for points, faces, material in pieces:
        position = put(
            b"".join(struct.pack("<3f", *p) for p in points), 5126, len(points), "VEC3",
            min=[min(p[i] for p in points) for i in range(3)], max=[max(p[i] for p in points) for i in range(3)],
        )
        attributes = {"POSITION": position}
        if on_points:
            attributes["COLOR_0"] = put(struct.pack("<3f", 1.0, 0.5, 0.25) * len(points), 5126, len(points), "VEC3")
        index = put(b"".join(struct.pack("<3I", *f) for f in faces), 5125, 3 * len(faces), "SCALAR")
        primitive: dict[str, Any] = {"attributes": attributes, "indices": index}
        if material is not None:
            primitive["material"] = material
        primitives.append(primitive)
    document: dict[str, Any] = {
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": primitives}], "materials": materials, "accessors": accessors,
        "bufferViews": views, "buffers": [{"byteLength": len(blob)}],
    }
    if any("baseColorTexture" in m.get("pbrMetallicRoughness", {}) for m in materials):
        document["textures"] = [{"source": 0}]
        document["images"] = [{"uri": "data:image/png;base64," + _ONE_PIXEL}]
    if path.suffix == ".gltf":
        document["buffers"][0]["uri"] = "data:application/octet-stream;base64," + base64.b64encode(blob).decode()
        path.write_text(json.dumps(document))
        return str(path)
    text = json.dumps(document).encode()
    text += b" " * (-len(text) % 4)
    blob += b"\0" * (-len(blob) % 4)
    path.write_bytes(
        struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(text) + 8 + len(blob))
        + struct.pack("<II", len(text), 0x4E4F534A) + text + struct.pack("<II", len(blob), 0x004E4942) + blob
    )
    return str(path)


def two_bodies(folder: Path, name: str = "stack.glb") -> str:
    return _gltf(folder / name, [(CUBE, _FACES, 0), (CAP, _FACES, 1)], [_plain("Body", RED), _plain("Cap", BLUE)])


def one_surface(folder: Path) -> str:
    """One closed cube whose top wears its own material."""
    top = [_FACES[i] for i in _TOP]
    rest = [f for i, f in enumerate(_FACES) if i not in _TOP]
    return _gltf(folder / "cube.glb", [(CUBE, rest, 0), (CUBE, top, 1)], [_plain("Body", RED), _plain("Top", BLUE)])


def one_color(folder: Path) -> str:
    return _gltf(folder / "one.glb", [(CUBE, _FACES, 0), (CAP, _FACES, 0)], [_plain("Body", RED)])


# ---------------------------------------------------------------------------
# The doors, each with a stand-in where the slicer runs
# ---------------------------------------------------------------------------


@pytest.fixture
def handed(monkeypatch, tmp_path) -> list[str]:
    """Every file the slicer was handed, newest last."""
    seen: list[str] = []

    def slices(input_path: str, **kwargs: Any) -> engine.SliceResult:
        assert Path(input_path).suffix.lower() in {".stl", ".3mf"}, f"a slicer opens no {Path(input_path).suffix}"
        seen.append(input_path)
        out = tmp_path / f"{Path(input_path).stem}.gcode"
        out.write_text("; a stand-in slice\nG28\n")
        return engine.SliceResult(success=True, output_path=str(out), slicer="stand-in", message="Sliced.")

    monkeypatch.setattr(engine, "_slice_file", slices)
    return seen


def _tool(name: str, **arguments: Any) -> dict[str, Any]:
    return srv.mcp._tool_manager._tools[name].fn(**arguments)


def _terminal(path: str) -> dict[str, Any]:
    from click.testing import CliRunner

    from kiln.cli.main import cli

    run = CliRunner().invoke(cli, ["slice", path, "--printer-id", "bambu_a1mini", "--json"])
    assert run.exit_code == 0, run.output
    return {**json.loads(run.stdout)["data"], "beside": run.stderr}


def _estimated(reply: dict[str, Any]) -> dict[str, Any]:
    """The slice an estimate was read from, or its refusal."""
    return reply.get("slice", reply)


DOORS = {
    "kiln slice": _terminal,
    "slice_model": lambda path: _tool("slice_model", input_path=path, printer_id="bambu_a1mini"),
    "reslice_with_overrides": lambda path: _tool(
        "reslice_with_overrides", input_path=path, printer_id="bambu_a1mini", overrides={"fill_density": "10%"},
    ),
    "slice_and_estimate": lambda path: _estimated(_tool("slice_and_estimate", input_path=path, printer_id="bambu_a1mini")),
    "the engine": lambda path: engine.slice_file(path).to_dict(),
}
every_door = pytest.mark.parametrize("door", list(DOORS))


def _colors(path: str) -> list[str]:
    evidence = detect_3mf_multicolor(path)
    assert evidence is not None, "the file reads as one filament"
    return multicolor_filament_colors(evidence, int(evidence["filament_slots_needed"]))


def _bounds(path: str) -> tuple[list[float], list[float]]:
    from kiln.mesh_frame import load_mesh

    mesh = load_mesh(path, force="mesh")
    return [round(float(v), 2) for v in mesh.bounds[0]], [round(float(v), 2) for v in mesh.bounds[1]]


class TestEveryDoorSlicesAColoredFileInItsColors:
    @every_door
    def test_the_slicer_is_handed_its_colors(self, door, tmp_path, handed):
        reply = DOORS[door](two_bodies(tmp_path))

        assert reply["success"], reply
        assert _colors(handed[-1]) == ["#FF0000", "#0000FF"]
        low, high = _bounds(handed[-1])
        assert [round(h - lo, 2) for lo, h in zip(low, high, strict=True)] == [20.0, 20.0, 30.0]

    @every_door
    def test_the_reply_says_which_material_is_which_filament(self, door, tmp_path, handed):
        reply = DOORS[door](two_bodies(tmp_path))

        assert reply["message"].startswith("Read 2 materials from ")
        assert "#FF0000 from filament 1" in reply["message"]
        assert "#0000FF from filament 2" in reply["message"]
        assert reply["message"].count("It needs 2 filaments.") == 1
        assert [m["filament"] for m in reply["model_colors"]["materials"]] == [1, 2]
        assert "compose_multicolor_3mf" not in json.dumps(reply)
        assert "prints in one color" not in json.dumps(reply)

    @pytest.mark.parametrize("door", ["kiln slice", "slice_model", "reslice_with_overrides"])
    def test_it_stands_in_the_middle_of_the_printers_bed(self, door, tmp_path, handed):
        DOORS[door](two_bodies(tmp_path))

        low, high = _bounds(handed[-1])
        assert [(low[i] + high[i]) / 2 for i in (0, 1)] == [A1_MINI_MIDDLE, A1_MINI_MIDDLE]
        assert low[2] == 0.0

    def test_a_gltf_is_read_as_its_binary_twin(self, tmp_path, handed):
        DOORS["slice_model"](two_bodies(tmp_path, "stack.gltf"))

        assert _colors(handed[-1]) == ["#FF0000", "#0000FF"]

    def test_the_sliced_file_is_named_for_the_model(self, tmp_path, handed):
        reply = DOORS["the engine"](two_bodies(tmp_path, "my donut.glb"))

        assert Path(reply["output_path"]).name == "my donut.gcode"


class TestFacesOfOneSurfaceArePaintedOnIt:
    def test_one_closed_object_is_painted_in_both_colors(self, tmp_path, handed):
        from kiln.mesh_frame import load_mesh

        reply = DOORS["slice_model"](one_surface(tmp_path))

        assert reply["success"], reply
        evidence = detect_3mf_multicolor(handed[-1])
        assert evidence is not None and evidence.get("paint_attribute")
        assert _colors(handed[-1]) == ["#FF0000", "#0000FF"]
        whole = load_mesh(handed[-1], force="mesh")
        whole.merge_vertices()
        assert len(whole.faces) == 12
        assert whole.is_watertight

    def test_the_composer_makes_the_same_kind_of_file(self, tmp_path):
        out = tmp_path / "cube.3mf"
        made = _tool("compose_multicolor_3mf", model_path=one_surface(tmp_path), output_path=str(out), printer_id="bambu_a1mini")

        assert made["success"], made
        assert (made["parts"], made["objects"], made["fits_bed"]) == (2, 1, True)
        assert _colors(str(out)) == ["#FF0000", "#0000FF"]
        assert "painted" in made["message"]

    def test_bodies_that_touch_stay_a_body_each(self, tmp_path):
        from kiln.colored_model import split_by_material

        assert split_by_material(two_bodies(tmp_path), str(tmp_path / "a")).one_surface is False
        assert split_by_material(one_surface(tmp_path), str(tmp_path / "b")).one_surface is True

    def test_a_body_with_a_hole_nothing_fills_is_not_a_painted_surface(self, tmp_path):
        from kiln.colored_model import split_by_material

        open_box = [f for i, f in enumerate(_FACES) if i not in _TOP]
        path = _gltf(
            tmp_path / "open.glb", [(CUBE, open_box, 0), (_box((40, 0, 0), (50, 10, 10)), _FACES, 1)],
            [_plain("Body", RED), _plain("Block", BLUE)],
        )
        assert split_by_material(path, str(tmp_path / "s")).one_surface is False

    def test_filament_numbers_with_one_skipped_are_asked_about(self, tmp_path):
        out = tmp_path / "cube.3mf"
        made = _tool(
            "compose_multicolor_3mf", model_path=one_surface(tmp_path), output_path=str(out),
            material_filaments={"Body": 1, "Top": 3},
        )

        assert made["success"] is False
        assert "numbered from 1 with none skipped" in made["error"]
        assert not out.exists()

    def test_more_colors_than_a_surface_takes_print_as_one_and_say_so(self, tmp_path, handed):
        strips = 20
        points, pieces, materials = [], [], []
        for i in range(strips + 1):
            points += [(i * 0.001, 0.0, 0.0), (i * 0.001, 0.02, 0.0), (i * 0.001, 0.02, 0.02), (i * 0.001, 0.0, 0.02)]
        for i in range(strips):
            a, b = 4 * i, 4 * (i + 1)
            sides = [f for k in range(4) for f in (
                (a + k, b + k, b + (k + 1) % 4), (a + k, b + (k + 1) % 4, a + (k + 1) % 4))]
            pieces.append((points, sides, i))
            materials.append(_plain(f"Strip {i}", [i / strips, 0.2, 0.2, 1.0]))
        ends = [(0, 1, 2), (0, 2, 3), (4 * strips, 4 * strips + 2, 4 * strips + 1), (4 * strips, 4 * strips + 3, 4 * strips + 2)]
        pieces[0] = (points, pieces[0][1] + ends, 0)

        reply = DOORS["slice_model"](_gltf(tmp_path / "strips.glb", pieces, materials))

        assert reply["success"], reply
        assert handed[-1].endswith(".stl")
        assert "As it is, it prints in one color." in reply["message"].split("Sliced.")[0]
        assert "model_colors" not in reply
        # Its start is held, as for every file whose colors were folded.
        from kiln.printers.print_gate import COLORS_FLATTENED_CODE, _colors_flattened_verdict

        assert reply["multicolor_flattened"]["colors_in_file"] == strips
        held = _colors_flattened_verdict(reply.get("raw_gcode_path") or reply["output_path"], "strips", None)
        assert held is not None and held["code"] == COLORS_FLATTENED_CODE


class TestCopiesLaidOutAsOneMeshSayTheColorsAreGone:
    """``--copies`` with a slicer that cannot repeat a part itself."""

    def _copies(self, path: str, monkeypatch) -> dict[str, Any]:
        from click.testing import CliRunner

        from kiln.cli.main import cli

        orca = engine.SlicerInfo(path="/fake/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2:")
        monkeypatch.setattr(engine, "find_slicer", lambda path=None: orca)
        run = CliRunner().invoke(cli, ["slice", path, "--copies", "2", "--printer-id", "bambu_a1mini", "--json"])
        assert run.exit_code == 0, run.output
        return json.loads(run.stdout)["data"]

    @pytest.mark.parametrize("kind", ["glb", "3mf"])
    def test_it_says_one_color_and_the_start_is_held(self, kind, tmp_path, handed, monkeypatch):
        from kiln.printers.print_gate import COLORS_FLATTENED_CODE, _colors_flattened_verdict

        path = two_bodies(tmp_path)
        if kind == "3mf":
            made = _tool("compose_multicolor_3mf", model_path=path, output_path=str(tmp_path / "stack.3mf"))
            path = made["output_path"]
        reply = self._copies(path, monkeypatch)

        assert handed[-1].endswith(".stl")
        assert reply["message"].startswith("Sliced in ONE color: this file has 2 colors")
        held = _colors_flattened_verdict(reply["output_path"], "stack", None)
        assert held is not None and held["code"] == COLORS_FLATTENED_CODE

    def test_copies_of_a_one_color_file_say_nothing_of_colors(self, tmp_path, handed, monkeypatch):
        reply = self._copies(one_color(tmp_path), monkeypatch)

        assert "color" not in reply["message"]
        assert "multicolor_flattened" not in reply


class TestAFileWithOneColorIsOneShape:
    @every_door
    def test_it_is_handed_over_as_a_mesh_and_nothing_is_said_of_colors(self, door, tmp_path, handed):
        reply = DOORS[door](one_color(tmp_path))

        assert reply["success"], reply
        assert handed[-1].endswith(".stl")
        low, high = _bounds(handed[-1])
        assert [round(h - lo, 2) for lo, h in zip(low, high, strict=True)] == [20.0, 20.0, 30.0]
        assert "filament 1" not in reply["message"] and "one color" not in reply["message"]
        assert "model_colors" not in reply

    def test_a_file_with_no_material_slices_too(self, tmp_path, handed):
        assert DOORS["slice_model"](_gltf(tmp_path / "bare.glb", [(CUBE, _FACES, None)], []))["success"]
        assert handed[-1].endswith(".stl")


class TestColorsNoFilamentCanBeAreSaid:
    @every_door
    @pytest.mark.parametrize("kind", ["picture", "points"])
    def test_it_prints_in_one_color_and_the_reply_leads_with_why(self, door, kind, tmp_path, handed):
        if kind == "picture":
            path = _gltf(
                tmp_path / "photo.glb", [(CUBE, _FACES, 0)],
                [{"name": "Photo", "pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
            )
            why = "colored by a picture wrapped on its surface"
        else:
            path = _gltf(tmp_path / "shaded.glb", [(CUBE, _FACES, None)], [], on_points=True)
            why = "carries colors stored on its points"

        reply = DOORS[door](path)

        assert reply["success"], reply
        assert handed[-1].endswith(".stl")
        assert why in reply["message"].split("Sliced.")[0]
        assert "it prints in one color" in reply["message"].split("Sliced.")[0]
        assert "multicolor_flattened" not in reply

    @every_door
    def test_a_speck_is_refused_with_what_to_do(self, door, tmp_path, handed):
        tiny = [tuple(v * 1e-6 for v in p) for p in CUBE]
        path = _gltf(tmp_path / "speck.glb", [(tiny, _FACES, 0)], [_plain("Body", RED)])

        try:
            said = json.dumps(DOORS[door](path))
        except (AssertionError, KeyError, engine.SlicerError) as exc:
            said = str(exc)

        assert "too small to print" in said
        assert not handed


class TestTheFileMadeIsTheSamePart:
    def test_a_yes_for_the_file_covers_the_file_made_of_it(self, tmp_path, handed):
        from kiln.print_signoff import approved_part

        path = two_bodies(tmp_path)
        engine.slice_file(path)

        assert approved_part(handed[-1]) == str(Path(path).resolve())

    @pytest.mark.parametrize("name", ["stack.glb", "stack.gltf"])
    def test_the_check_before_a_print_hands_on_the_file_that_is_sliced(self, name, tmp_path, handed):
        from kiln.plugins.slicer_tools import _placed_slice
        from kiln.plugins.validation_pipeline_tools import gate_for_print

        gate = gate_for_print(two_bodies(tmp_path, name), printer_id="bambu_a1mini", material="PLA")
        assert gate.reason is None, gate.reason
        assert _colors(gate.path) == ["#FF0000", "#0000FF"]

        result, refused, _info = _placed_slice(
            gate.path, effective_printer_id="bambu_a1mini", printer_name=None, placement=None, auto_center=True,
        )
        assert refused is None
        assert result.message.startswith("Read 2 materials from ")
        assert result.message.count("It needs 2 filaments.") == 1

    def test_slices_that_fold_the_colors_say_that_and_not_the_filaments(self, tmp_path):
        from kiln.colored_model import file_to_slice

        made = file_to_slice(two_bodies(tmp_path))
        folded = engine.SliceResult(
            success=True, message="Sliced in ONE color.", multicolor_flattened={"colors_in_file": 2},
        )
        said = engine.say_colored_model(folded, made)

        assert said.message.startswith("Sliced in ONE color.")
        assert "from filament 2" not in said.message
        assert said.model_colors is None


class TestOneListOfFileTypes:
    def test_every_door_refuses_another_type_with_the_same_words(self, tmp_path, monkeypatch):
        path = tmp_path / "scan.ply"
        path.write_text("ply\n")
        said = engine.unsupported_input(str(path))

        assert said is not None
        assert all(ext in said for ext in engine.INPUT_EXTENSIONS)
        assert _tool("reslice_with_overrides", input_path=str(path))["error"]["message"] == said
        with pytest.raises(engine.SlicerError) as refused:
            engine.slice_file(str(path))
        assert str(refused.value) == said

    def test_the_list_holds_every_gltf_type(self):
        from kiln.colored_model import GLTF_TYPES

        assert GLTF_TYPES <= engine.INPUT_EXTENSIONS


# ---------------------------------------------------------------------------
# With a slicer installed here, the G-code itself
# ---------------------------------------------------------------------------


def _changes_filament() -> bool:
    return engine._find_bambu_dialect_slicer() is not None


@pytest.mark.skipif(not _changes_filament(), reason="needs OrcaSlicer or Bambu Studio installed: this reads what it wrote")
class TestTheGcodePrintsInTheFilesColors:
    @pytest.mark.parametrize("make", [two_bodies, one_surface])
    @pytest.mark.parametrize("door", ["kiln slice", "slice_model"])
    def test_both_filaments_are_used(self, door, make, tmp_path):
        from kiln.gcode import extruded_mm_per_tool, tool_changes

        reply = DOORS[door](make(tmp_path))

        assert reply["success"], reply
        assert not reply.get("multicolor_flattened")
        gcode = Path(reply.get("raw_gcode_path") or reply["output_path"]).read_text(errors="replace")
        # A filament is used when the file prints with it.  The one a print
        # opens with is selected by a tool line or named in the slicer's own
        # note, whichever that slicer writes.
        changes, selected = tool_changes(gcode)
        assert (changes >= 1, selected) == (True, 2), (changes, selected)
        laid = extruded_mm_per_tool(gcode)
        assert len(laid) == 2 and min(laid) > 0, f"plastic laid down per filament, in mm: {laid}"
        assert "#FF0000;#0000FF" in gcode
