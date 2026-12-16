"""The design checker shows the part it checked.

``audit_original_design`` reads a part file and says how it stands.  A
finished check opens Kiln's 3D stage on that same file, so the person can
turn the part over while they read the answer.

Pinned here:

* the checker is stamped to open the stage, like every stage door;
* a finished check names the file it checked as the file to show, and the
  stage draws that file;
* a part that is not ready for print is still a finished check, and is shown;
* a refusal shows nothing;
* an answer that came from Kiln's servers shows the file on this computer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kiln import local_stage
from tests.test_an_existing_file_on_the_stage import (  # noqa: F401 -- _isolated is the autouse fixture
    _isolated,
    _panel_fetches,
    _through_the_hook,
)
from tests.test_local_stage import _cache_the_stage, _Caps, _Host

_UI = local_stage.MCP_APPS_EXTENSION_ID
_CHECKER = "audit_original_design"


def _served() -> object:
    from kiln.mcp_compat import FastMCP
    from kiln.plugins.design_tools import plugin

    mcp = FastMCP("test")
    plugin.register(mcp)
    _cache_the_stage()
    local_stage.install(mcp)
    return mcp


def _checker(mcp: object):
    return mcp._tool_manager._tools[_CHECKER]  # type: ignore[attr-defined]


def _check(file_path: str, requirements: str = "a small block") -> tuple[dict, dict]:
    """``(the tool's own answer, what a host that draws panels receives)``."""
    mcp = _served()
    body = _checker(mcp).fn(file_path=file_path, requirements=requirements)
    host = _Host(_Caps(extensions={_UI: {}}))
    return body, _through_the_hook(mcp, host, dict(body), name=_CHECKER)


def _block(path: Path) -> str:
    trimesh = pytest.importorskip("trimesh")
    mesh = trimesh.creation.box(extents=(30.0, 20.0, 10.0))
    mesh.apply_translation([0.0, 0.0, 5.0])
    mesh.export(str(path))
    return str(path)


def _thin_cup(path: Path) -> str:
    """A cup whose walls are thinner than a nozzle can lay."""
    trimesh = pytest.importorskip("trimesh")
    body = trimesh.creation.box(extents=(30.0, 30.0, 25.0))
    body.apply_translation([0.0, 0.0, 12.5])
    inner = trimesh.creation.box(extents=(29.7, 29.7, 25.0))
    inner.apply_translation([0.0, 0.0, 14.5])
    body.difference(inner).export(str(path))
    return str(path)


class TestAFinishedCheckOpensTheStage:
    def test_the_checker_is_stamped_to_open_the_stage(self):
        tool = _checker(_served())
        assert _CHECKER in local_stage.VIEWER_TOOLS
        assert (tool.meta or {}).get("ui", {}).get("resourceUri") == local_stage.MESH_VIEWER_RESOURCE_URI

    def test_the_stage_draws_the_file_that_was_checked(self, tmp_path):
        part = _block(tmp_path / "block.stl")
        body, sc = _check(part)
        assert body["success"] is True
        assert body["stage_mesh_path"] == part
        assert local_stage.resolve(sc["artifact"]["artifact_token"]) == part
        size = sorted(_panel_fetches(sc)["bbox"]["size"])
        assert size == pytest.approx([10.0, 20.0, 30.0], abs=0.01)

    def test_a_part_that_is_not_ready_is_still_shown(self, tmp_path):
        part = _thin_cup(tmp_path / "cup.stl")
        body, sc = _check(part, "a cup that holds water")
        assert body["success"] is True
        assert body["ready_for_print"] is False
        assert local_stage.resolve(sc["artifact"]["artifact_token"]) == part

    def test_a_refusal_shows_nothing(self, tmp_path):
        broken = tmp_path / "broken.stl"
        broken.write_text("solid nothing\nthis is not a part\n")
        body, sc = _check(str(broken))
        assert body["success"] is False
        assert "stage_mesh_path" not in body
        assert "artifact" not in sc

    def test_the_check_changes_nothing(self, tmp_path):
        part = _block(tmp_path / "block.stl")
        before = Path(part).read_bytes()
        _check(part)
        assert Path(part).read_bytes() == before
        assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".stl") == ["block.stl"]


class TestAnAnswerFromKilnsServersShowsTheFileHere:
    """The servers know the file only by its name; the stage needs the file
    on this computer."""

    _ENTRY = {"inputs": {"files": {"file_path": "one"}}}

    def test_the_file_shown_is_the_one_this_computer_sent(self, tmp_path):
        from kiln import served_public

        part = _block(tmp_path / "block.stl")
        answer = {"success": True, "file_path": "block.stl", "stage_mesh_path": "block.stl"}
        served_public.show_the_file_sent(answer, {"file_path": part}, self._ENTRY)
        assert answer["stage_mesh_path"] == part

    def test_a_name_no_sent_file_carries_is_not_shown(self, tmp_path):
        from kiln import served_public

        part = _block(tmp_path / "block.stl")
        answer = {"success": True, "stage_mesh_path": "another.stl"}
        served_public.show_the_file_sent(answer, {"file_path": part}, self._ENTRY)
        assert "stage_mesh_path" not in answer

    def test_a_file_already_on_this_computer_is_left_alone(self, tmp_path):
        from kiln import served_public

        part = _block(tmp_path / "block.stl")
        answer = {"success": True, "stage_mesh_path": part}
        served_public.show_the_file_sent(answer, {"file_path": "elsewhere.stl"}, self._ENTRY)
        assert answer["stage_mesh_path"] == part

    def test_the_served_path_runs_it(self):
        """The step is on the path every served answer takes."""
        import inspect

        from kiln import served_public

        assert "show_the_file_sent(" in inspect.getsource(served_public.ask)


def test_a_check_of_the_part_on_the_stage_just_above_opens_no_second_view(tmp_path: Path) -> None:
    """The same part drawn twice in a row reads as a glitch.  A check of
    the file the stage above already drew is told so, and its panel shows
    one line and fetches nothing; a part that changed is drawn again."""
    path = _block(tmp_path / "block.stl")
    mcp = _served()
    host = _Host(_Caps(extensions={_UI: {}}))

    def check() -> dict:
        body = _checker(mcp).fn(file_path=path, requirements="a small block")
        return _through_the_hook(mcp, host, dict(body), name=_CHECKER)

    first = check()
    assert "repeat" not in first["shown"]
    _panel_fetches(first)
    again = check()
    assert again["shown"]["repeat"] == "same_file"
    assert "already drew block.stl" in again["shown"]["repeat_note"]

    trimesh = pytest.importorskip("trimesh")
    trimesh.creation.box(extents=(30.0, 20.0, 12.0)).export(path)
    changed = check()
    assert "repeat" not in changed["shown"], "a part that changed is shown again"
