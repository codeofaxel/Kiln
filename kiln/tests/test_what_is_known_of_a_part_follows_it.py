"""What is known of a part goes with it into every file made from it.

A part keeps notes beside its file: the color it was asked for, who designed it
and under which license, the goal it was made for, and the layer height a
relief on it was designed in.  Each note names the bytes it describes, so a
mirrored, repaired, hollowed or saved part started over with none: a red part
was gray, and a part somebody else designed lost their name and license.

These tests call the registered tools through the MCP door, as a host does, on
an install without kiln-pro, signed out.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

import kiln.server as server
from kiln import arrival, declared_color, edit_lineage, slicer_layer

part_notes = pytest.importorskip("kiln.part_notes")
trimesh = pytest.importorskip("trimesh")

RED = declared_color.ShownColor("red", "#ff0000")
BLUE = declared_color.ShownColor("blue", "#0000ff")
HOOK = arrival.Arrival(
    kind=arrival.DOWNLOADED, by="Printables", name="Hook", creator="Ana", license="CC BY-NC 4.0",
    url="https://www.printables.com/model/1",
)


class _NoKilnPro:
    def find_spec(self, name, path=None, target=None):
        if name == "kiln_pro" or name.startswith("kiln_pro."):
            raise ImportError("kiln_pro is not installed")
        return None


@pytest.fixture(autouse=True)
def plain_install(monkeypatch, tmp_path):
    for key in [k for k in sys.modules if k == "kiln_pro" or k.startswith("kiln_pro.")]:
        monkeypatch.delitem(sys.modules, key)
    monkeypatch.setattr(sys, "meta_path", [_NoKilnPro(), *sys.meta_path])
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("KILN_HOME", str(home / ".kiln"))
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_served_bearer", lambda: (None, None))
    monkeypatch.setattr("kiln.local_stage.host_renders_apps", lambda *a, **k: False)
    manifest = json.loads((Path(server.__file__).parent / "pro_tool_manifest.json").read_text())
    edit_lineage.load(manifest.get("edit_lineage"))
    yield


def _call(tool: str, **arguments) -> dict:
    async def _one():
        return await server.mcp._tool_manager.call_tool(tool, arguments, convert_result=False)

    answer = asyncio.run(_one())
    return answer if isinstance(answer, dict) else next(item for item in answer if isinstance(item, dict))


def _solid(path: Path, size=(20, 20, 10)) -> str:
    """A box with a small loose piece beside it, so every edit has work to do."""
    loose = trimesh.creation.box((6, 6, 6))
    loose.apply_translation((40, 0, 0))
    trimesh.util.concatenate([trimesh.creation.box(size), loose]).export(str(path))
    return str(path)


def _noted(path: Path, color=RED, came_from=HOOK, goal="goal-1", layer=0.08) -> str:
    part = _solid(path)
    if color is not None:
        declared_color.record(part, color)
    if came_from is not None:
        arrival.record(part, came_from)
        arrival.record_pose(part, {"status": "standing", "said": "It stands on its base."})
        arrival.note_goal(part, goal)
    if layer is not None:
        slicer_layer.record(part, slicer_layer.DesignedLayer(height_mm=layer, levels=5))
    return part


def _beside(path: str) -> dict:
    color, came_from, layer = declared_color.read(path), arrival.read(path), slicer_layer.read(path)
    return {
        "color": color.shown if color else None,
        "by": came_from.creator if came_from else None,
        "license": came_from.license if came_from else None,
        "goal": arrival.noted_goal(path) or None,
        "stands": bool(arrival.read_pose(path)),
        "layer": layer.height_mm if layer else None,
    }


ALL_OF_IT = {"color": "red", "by": "Ana", "license": "CC BY-NC 4.0", "goal": "goal-1", "stands": True, "layer": 0.08}


def _made(answer: dict) -> list[str]:
    found = []
    for key in ("file_paths", "oriented_file", "output_path", "path", "stl_path"):
        value = answer.get(key)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and os.path.isfile(item) and item not in found:
                found.append(item)
    assert found, answer
    return found


# ---------------------------------------------------------------------------
# Every tool that answers with the part it was handed
# ---------------------------------------------------------------------------

EDITS = {
    "mirror_mesh_model": {"axis": "x"},
    "center_model_on_bed": {"bed_x_mm": 220, "bed_y_mm": 220},
    "repair_mesh": {},
    "hollow_mesh_model": {"wall_thickness_mm": 2},
    "remove_mesh_floating_regions": {},
    "export_model_3mf": {},
}


class TestAnEdit:
    @pytest.mark.parametrize("tool", sorted(EDITS))
    def test_the_file_it_makes_says_what_the_part_said(self, tool, tmp_path):
        part = _noted(tmp_path / "part.stl")
        for made in _made(_call(tool, file_path=part, **EDITS[tool])):
            assert _beside(made) == ALL_OF_IT, made

    @pytest.mark.parametrize("tool", ["mirror_mesh_model", "repair_mesh"])
    def test_and_so_does_the_next_one_made_from_it(self, tool, tmp_path):
        part = _noted(tmp_path / "part.stl")
        (first,) = _made(_call(tool, file_path=part, output_path=str(tmp_path / "one.stl"), **EDITS[tool]))
        (again,) = _made(_call("center_model_on_bed", file_path=first, bed_x_mm=220, bed_y_mm=220,
                               output_path=str(tmp_path / "two.stl")))
        assert _beside(first) == _beside(again) == ALL_OF_IT

    def test_written_over_the_file_it_was_handed(self, tmp_path):
        part = _noted(tmp_path / "part.stl")
        before = Path(part).read_bytes()
        answer = _call("mirror_mesh_model", file_path=part, axis="x", output_path=part)
        assert _made(answer) == [part] and Path(part).read_bytes() != before
        assert _beside(part) == ALL_OF_IT

    def test_each_piece_of_a_split_says_it_and_joins_no_goal(self, tmp_path):
        """The goal is for the whole part: a piece never becomes its newest version."""
        part = _noted(tmp_path / "part.stl")
        pieces = _made(_call("split_mesh_by_component", file_path=part))
        assert len(pieces) == 2
        for piece in pieces:
            assert _beside(piece) == {**ALL_OF_IT, "goal": None}

    def test_a_part_turned_over_says_nothing_of_how_it_stood_or_its_layers(self, tmp_path):
        part = _noted(tmp_path / "part.stl")
        turned = {**ALL_OF_IT, "stands": False, "layer": None}
        for tool, arguments in (
            ("mirror_mesh_model", {"file_path": part, "axis": "z", "output_path": str(tmp_path / "z.stl")}),
            ("rotate_model", {"input_path": part, "rotation_x": 90, "output_path": str(tmp_path / "x.stl")}),
        ):
            for made in _made(_call(tool, **arguments)):
                assert _beside(made) == turned, tool

    def test_a_part_turned_where_it_stands_still_stands(self, tmp_path):
        part = _noted(tmp_path / "part.stl")
        (made,) = _made(_call("rotate_model", input_path=part, rotation_z=90, output_path=str(tmp_path / "r.stl")))
        assert _beside(made) == ALL_OF_IT

    def test_a_size_somebody_chose_stays_the_real_size(self, tmp_path):
        """The resize says its numbers are millimeters now; the older note does not undo that."""
        part = _noted(tmp_path / "part.stl", came_from=arrival.Arrival(
            kind=arrival.GENERATED, by="Meshy", prompt="a hook", real_size=False))
        (made,) = _made(_call("rescale_model", file_path=part, longest_side_mm=80))
        assert arrival.read(made).real_size is True
        assert _beside(made)["color"] == "red" and _beside(made)["layer"] is None

    def test_what_a_file_says_itself_stands(self, tmp_path):
        part, made = _noted(tmp_path / "part.stl"), _solid(tmp_path / "blue.stl", (30, 20, 10))
        declared_color.record(made, BLUE)
        part_notes.lay(part_notes.of_file(part), made)
        assert _beside(made)["color"] == "blue" and _beside(made)["by"] == "Ana"

    def test_a_part_with_no_notes_gets_none(self, tmp_path):
        part = _solid(tmp_path / "part.stl")
        (made,) = _made(_call("mirror_mesh_model", file_path=part, axis="x", output_path=str(tmp_path / "m.stl")))
        assert not [p for p in tmp_path.iterdir() if p.suffix == ".json"], made

    def test_a_refused_edit_leaves_nothing_behind(self, tmp_path):
        part = _noted(tmp_path / "part.stl")
        answer = _call("mirror_mesh_model", file_path=part, axis="sideways", output_path=str(tmp_path / "m.stl"))
        assert answer.get("success") is not True
        assert not list(tmp_path.glob("m.stl*"))

    def test_an_edit_at_the_terminal(self, tmp_path):
        from click.testing import CliRunner

        from kiln.cli.main import cli

        part, out = _noted(tmp_path / "part.stl"), str(tmp_path / "fixed.stl")
        ran = CliRunner().invoke(cli, ["repair", part, "-o", out, "--json"])
        assert ran.exit_code == 0, ran.output
        assert _beside(out) == ALL_OF_IT

    def test_a_note_that_cannot_be_read_never_costs_the_edit(self, tmp_path, monkeypatch):
        part = _noted(tmp_path / "part.stl")

        def broken(*_a, **_k):
            raise RuntimeError("no")

        monkeypatch.setattr(part_notes, "of_file", broken)
        (made,) = _made(_call("mirror_mesh_model", file_path=part, axis="x", output_path=str(tmp_path / "m.stl")))
        assert os.path.isfile(made)


class TestAColorTheAnswerNames:
    def test_is_kept_beside_the_file_it_made(self, tmp_path):
        made = _solid(tmp_path / "made.stl")
        call = part_notes.begin("compile_scad", {"scad_code": "cube(5);", "color": "red"})
        part_notes.finish(call, {"success": True, "stl_path": made,
                                 "color": {"shown": "red", "source": "caller", "hex": "#ff0000"}})
        assert _beside(made)["color"] == "red"

    @pytest.mark.parametrize("said", ["red", {"name": "red", "hex": "#ff0000"}, {"shown": "red", "source": "caller"}])
    def test_only_when_it_is_the_color_of_what_was_made(self, tmp_path, said):
        made = _solid(tmp_path / "made.stl")
        part_notes.finish(part_notes.begin("list_spools", {}), {"path": made, "color": said})
        assert _beside(made)["color"] is None


# ---------------------------------------------------------------------------
# A copy, and a saved version
# ---------------------------------------------------------------------------


def _save(design_id: str, stl: str) -> dict:
    out = _call("save_design_version", design_id=design_id, scad_source="", stl_path=stl)
    assert out.get("ok") is True, out
    return out["version"]


def _version(design_id: str, number: int) -> dict:
    folder = Path.home() / ".kiln" / "designs" / design_id
    return json.loads((folder / f".kiln_recipe.v{number}.json").read_text())


def _record(design_id: str, number: int) -> dict:
    """What a saved version's own record says of its part."""
    held = _version(design_id, number).get("provenance") or {}
    colors = (held.get("part_color") or {}).get("colors") or [{}]
    return {"color": colors[0].get("word"), "by": (held.get("arrival") or {}).get("creator"),
            "credit": held.get("source_attribution"), "layer": bool(held.get("designed_layer"))}


CREDITED = {"color": "red", "by": "Ana", "credit": HOOK.line(), "layer": True}


class TestASavedVersion:
    def test_says_its_color_and_who_designed_it(self, tmp_path):
        _save("hook", _noted(tmp_path / "part.stl"))
        assert _record("hook", 1) == CREDITED
        assert _beside(_version("hook", 1)["stl_path"]) == ALL_OF_IT

    def test_an_edit_of_it_is_the_next_version_and_says_the_same(self, tmp_path):
        part = _noted(tmp_path / "part.stl")
        _save("hook", part)
        kept = _call("mirror_mesh_model", file_path=part, axis="x", output_path=str(tmp_path / "m.stl"))
        assert kept["saved_version"]["version"] == 2, kept
        assert _record("hook", 2) == CREDITED
        assert _beside(_version("hook", 2)["stl_path"]) == ALL_OF_IT

    def test_an_edit_of_the_librarys_own_copy_too(self, tmp_path):
        _save("hook", _noted(tmp_path / "part.stl"))
        own = _version("hook", 1)["stl_path"]
        kept = _call("mirror_mesh_model", file_path=own, axis="x", output_path=str(tmp_path / "m.stl"))
        assert kept["saved_version"]["version"] == 2, kept
        assert _record("hook", 2) == CREDITED

    def test_the_next_save_keeps_the_color_and_the_credit_when_it_says_neither(self, tmp_path):
        _save("hook", _noted(tmp_path / "part.stl"))
        _save("hook", _solid(tmp_path / "taller.stl", (20, 20, 30)))
        assert _record("hook", 2) == {"color": "red", "by": None, "credit": HOOK.line(), "layer": False}

    def test_one_shape_in_two_colors_is_never_shown_in_the_wrong_one(self, tmp_path):
        """Both versions name one file on disk, so that file names no color; each record names its own."""
        _save("hook", _noted(tmp_path / "red.stl"))
        _save("hook", _noted(tmp_path / "blue.stl", color=BLUE))
        shared = _version("hook", 1)["stl_path"]
        assert _version("hook", 2)["stl_path"] == shared
        assert _beside(shared)["color"] is None
        assert (_record("hook", 1)["color"], _record("hook", 2)["color"]) == ("red", "blue")
        _save("hook", _noted(tmp_path / "again.stl", color=BLUE))
        assert _beside(shared)["color"] is None

    def test_a_color_named_later_is_not_told_of_the_version_before(self, tmp_path):
        _save("hook", _noted(tmp_path / "plain.stl", color=None))
        _save("hook", _noted(tmp_path / "red.stl"))
        assert _beside(_version("hook", 1)["stl_path"])["color"] is None
        assert (_record("hook", 1)["color"], _record("hook", 2)["color"]) == (None, "red")

    def test_going_back_to_a_version_brings_its_own_color(self, tmp_path):
        _save("hook", _noted(tmp_path / "red.stl"))
        _save("hook", _noted(tmp_path / "blue.stl", color=BLUE))
        out = _call("rollback_design_version", design_id="hook", to_version_id="1")
        assert out.get("ok") is True, out
        assert _record("hook", 3)["color"] == "red" and _record("hook", 3)["credit"] == HOOK.line()

    def test_a_credit_somebody_typed_stands(self):
        typed = {"source_attribution": "Designed by my sister"}
        known = part_notes.Known(came_from={"arrival": HOOK.to_dict()})
        assert part_notes.on_record(typed, known)["source_attribution"] == "Designed by my sister"

    def test_a_part_with_no_notes_records_none(self, tmp_path):
        _save("mug", _solid(tmp_path / "mug.stl"))
        assert not {"part_color", "arrival", "source_attribution"} & set(_version("mug", 1).get("provenance") or {})

    def test_a_copy_in_the_design_cache(self, tmp_path):
        from kiln.design_cache import DesignCache

        cache = DesignCache(cache_dir=str(tmp_path / "cache"))
        entry = cache.add(_noted(tmp_path / "part.stl"), printer_type="fdm")
        assert _beside(entry.file_path) == ALL_OF_IT


class TestAVersionPulledFromTheAccount:
    def test_the_model_beside_its_record_says_what_the_record_says(self, tmp_path):
        made = _solid(tmp_path / "pulled.stl")
        record = part_notes.on_record(None, part_notes.of_file(_noted(tmp_path / "part.stl")))
        part_notes.lay(part_notes.from_record(record), made)
        said = _beside(made)
        assert (said["color"], said["by"], said["license"]) == ("red", "Ana", "CC BY-NC 4.0")

    @pytest.mark.parametrize("record", [
        None, "red", {"part_color": "red"}, {"part_color": {"state": "not_named", "colors": [], "drawn": "none"}},
        {"part_color": {"state": "named", "drawn": "whole", "colors": [{"word": "red"}]}},
        {"part_color": {"state": "named", "drawn": "whole", "colors": []}},
        {"part_color": {"state": "named", "drawn": "whole", "colors": ["red"]}}, {"arrival": {"kind": "downloaded"}},
    ])
    def test_a_record_that_says_neither_lays_neither(self, record):
        assert not part_notes.from_record(record)


# ---------------------------------------------------------------------------
# A make that is still on Kiln's servers
# ---------------------------------------------------------------------------


class TestAMakeOnKilnsServers:
    ONE, TWO = "a" * 24, "b" * 24

    def test_a_kept_make_says_what_the_part_it_was_made_from_said(self, tmp_path, monkeypatch):
        from kiln import served_makes

        part = _noted(tmp_path / "part.stl")
        for named, token in ((part, self.ONE), (self.ONE, self.TWO)):
            call = part_notes.begin("apply_geometric_texture", {"input_path": named})
            part_notes.finish(call, {"success": True, "made_on_kiln_servers": {"artifact_token": token}})
        made = Path(_solid(tmp_path / "served.stl", (22, 20, 10))).read_bytes()

        class _Answer:
            status_code, content, headers = 200, made, {}

        monkeypatch.setattr("httpx.post", lambda *a, **k: _Answer())
        monkeypatch.setattr(served_makes, "_bearer", lambda: "a sign-in")
        monkeypatch.setattr(served_makes, "lay_notes_beside", lambda *a, **k: [])
        kept = served_makes.keep(self.TWO)
        assert _beside(kept["mesh_path"]) == {**ALL_OF_IT, "layer": None}

    def test_a_token_nobody_noted_says_nothing(self):
        assert not part_notes.begin("apply_geometric_texture", {"input_path": self.ONE}).known


# ---------------------------------------------------------------------------
# The notes themselves
# ---------------------------------------------------------------------------


class TestTheNotes:
    def test_one_is_never_written_through_a_link(self, tmp_path):
        part, target = _noted(tmp_path / "part.stl"), tmp_path / "mine.txt"
        target.write_text("mine")
        made = _solid(tmp_path / "made.stl", (30, 20, 10))
        for suffix in (arrival.NOTE_SUFFIX, declared_color.NOTE_SUFFIX, slicer_layer.NOTE_SUFFIX):
            os.symlink(target, made + suffix)
        part_notes.lay(part_notes.of_file(part), made)
        arrival.record(made, HOOK)
        arrival.record_pose(made, {"status": "standing"})
        assert target.read_text() == "mine"

    def test_every_door_is_a_tool_that_takes_the_part_it_names(self):
        tools = server.mcp._tool_manager._tools
        edits = part_notes._edits()["doors"]
        for name, door in part_notes._DOORS.items():
            assert name in tools, name
            assert set(door.part) <= set(tools[name].parameters["properties"]), name
        for name in part_notes._TURN | part_notes._KEEP_HEIGHTS:
            assert name in edits, name

    def test_a_tool_that_makes_nothing_of_a_part_is_no_door(self):
        for tool in ("printer_status", "list_spools", "start_print", "no_such_tool"):
            assert part_notes.door_of(tool) is None
