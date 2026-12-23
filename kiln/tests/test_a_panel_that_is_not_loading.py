"""A part is still shown when the app's 3D panel is not loading.

Once a panel's fetch has failed to arrive, every result that opens the stage
shows the part another way: the browser link, waited for a little longer;
else still pictures made on this computer; else a plain sentence and what to
do next.  The panel itself is left closed with one line, tried again after a
while, and comes back as soon as a fetch arrives.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from kiln import local_stage, preview_evidence, stage_link
from tests.test_a_look_without_a_sign_in import _paints  # noqa: F401 -- this computer paints stills
from tests.test_an_existing_file_on_the_stage import (
    _UI,
    _isolated,  # noqa: F401 -- a signed-out, isolated install
    _served,
    _show,
    _sliced_archive,
    _through_the_hook,
)
from tests.test_local_stage import _Caps, _Host, _wire_link_door

_SIZES = {"first": 11.0, "part": 20.0, "a": 12.0, "b": 13.0, "c": 14.0}


def _real_cube(path) -> str:
    """A box whose size follows its name, so no two parts here are the same bytes."""
    trimesh = pytest.importorskip("trimesh")
    side = _SIZES[Path(path).stem]
    trimesh.creation.box(extents=(side, side, side)).export(str(path))
    return str(path)


def _panel_host() -> _Host:
    return _Host(_Caps(extensions={_UI: {}}))


def _make(mesh: str, name: str = "import_external_mesh") -> dict:
    """What the app receives when a make or import tool returns *mesh*."""
    body = {"success": True, "message": "made a thing", "stl_path": mesh}
    return _through_the_hook(_served(), _panel_host(), body, name=name)


@pytest.fixture(autouse=True)
def _no_upload_outlives_its_test(_isolated):  # noqa: F811 -- the imported fixture
    """An upload still running when a test ends puts its link on record
    later, where the next test's part of the same size would be handed it."""
    yield
    for thread in threading.enumerate():
        if thread.name == "kiln-stage-link":
            thread.join(10.0)


@pytest.fixture
def clock(monkeypatch):
    now = [5000.0]
    monkeypatch.setattr(local_stage, "_now", lambda: now[0])
    return now


@pytest.fixture
def stalled(clock, tmp_path):
    """A panel was sent a part and never came back for it."""
    first = _make(_real_cube(tmp_path / "first.stl"))
    assert first["artifact"]["artifact_token"]
    clock[0] += local_stage._FETCH_GRACE_S + 1
    return clock


@pytest.fixture
def quick_pictures(monkeypatch, tmp_path):
    """Pictures in the stage's look, without the time it takes to paint them."""
    from kiln import model_visualizer

    def _made(mesh, **kw):
        picture = tmp_path / "isometric.png"
        picture.write_bytes(b"png")
        return {
            "success": True,
            "renderer": sorted(preview_evidence.STAGE_RENDERERS)[0],
            "views": [{"angle": "isometric", "path": str(picture)}],
        }

    monkeypatch.setattr(model_visualizer, "visualize_model", _made)


def _slow_link(monkeypatch, seconds: float) -> None:
    """A signed-in install whose link takes *seconds* to come back."""
    import httpx

    _wire_link_door(monkeypatch)
    # With the address given, the upload loads no module to find it: the only
    # time it takes is *seconds*.
    monkeypatch.setenv("KILN_API_URL", "https://api.kiln3d.com")
    stage_link._slow_until = 0.0
    stage_link._inflight.clear()
    released = threading.Event()

    def _post(url, **kw):
        threading.Timer(seconds, released.set).start()
        released.wait(10.0)
        return type("R", (), {"status_code": 200, "json": staticmethod(lambda: {
            "viewer_url": "https://app.kiln3d.com/view#v=late", "expires_in": 1800})})()

    monkeypatch.setattr(httpx, "post", _post)
    monkeypatch.setattr(local_stage, "_LINK_BUDGET_S", 0.2)
    monkeypatch.setattr(stage_link, "_INLINE_WAIT_S", 0.2)


def _no_tool_names(sentence: str) -> None:
    for word in ("show_on_stage", "visualize_model", "issue_preview_token", "`", "viewer_url"):
        assert word not in sentence, (word, sentence)


class TestTheLinkIsWaitedForALittleLonger:
    def test_a_link_that_lands_in_the_longer_wait_is_the_door(self, stalled, tmp_path, monkeypatch):
        _slow_link(monkeypatch, 0.8)
        monkeypatch.setattr(local_stage, "_STALLED_LINK_EXTRA_S", 5.0, raising=False)
        sc = _make(_real_cube(tmp_path / "part.stl"))
        assert sc["viewer_url"] == "https://app.kiln3d.com/view#v=late"
        assert sc["shown"]["door"] == "link", sc["shown"]

    def test_the_link_doors_own_word_that_it_is_still_uploading_is_waited_on(
        self, stalled, tmp_path, monkeypatch,
    ):
        _slow_link(monkeypatch, 0.8)
        monkeypatch.setattr(local_stage, "_LINK_BUDGET_S", 3.0)
        monkeypatch.setattr(local_stage, "_STALLED_LINK_EXTRA_S", 5.0, raising=False)
        sc = _make(_real_cube(tmp_path / "part.stl"))
        assert sc["shown"]["door"] == "link", sc["shown"]

    def test_a_panel_that_loads_does_not_wait_longer(self, clock, tmp_path, monkeypatch):
        import time

        _slow_link(monkeypatch, 0.8)
        monkeypatch.setattr(local_stage, "_STALLED_LINK_EXTRA_S", 5.0, raising=False)
        started = time.monotonic()
        sc = _make(_real_cube(tmp_path / "part.stl"))
        assert time.monotonic() - started < 0.7, "a first make waited the longer wait"
        assert "viewer_url" not in sc


class TestPicturesStandInWhenNoLinkCame:
    def test_a_link_still_on_its_way_leaves_pictures(self, stalled, quick_pictures, tmp_path, monkeypatch):
        _slow_link(monkeypatch, 1.5)
        monkeypatch.setattr(local_stage, "_STALLED_LINK_EXTRA_S", 0.2, raising=False)
        sc = _make(_real_cube(tmp_path / "part.stl"))
        shown = sc["shown"]
        assert shown["door"] == "still", shown
        assert shown["pictures"] and all(Path(p).is_file() for p in shown["pictures"])
        assert sc["pictures"] == shown["pictures"]
        assert "The 3D view is not loading in this app right now" in shown["reason"]
        assert "part.stl" in shown["reason"]
        assert "still on its way and comes with the next result" in shown["reason"]

    def test_a_signed_out_install_gets_pictures_from_a_make(self, stalled, tmp_path):
        sc = _make(_real_cube(tmp_path / "part.stl"))
        shown = sc["shown"]
        assert shown["door"] == "still", shown
        assert shown["pictures"]
        assert "this install is signed out" in shown["reason"]

    def test_an_existing_file_shown_again_gets_pictures(self, stalled, tmp_path):
        sc = _show(_sliced_archive(tmp_path), host=_panel_host())
        assert sc["shown"]["door"] == "still", sc["shown"]
        assert sc["pictures"]

    def test_the_pictures_count_as_the_look_a_print_needs(self, stalled, tmp_path):
        mesh = _real_cube(tmp_path / "part.stl")
        _make(mesh)
        refusal, verdict = preview_evidence.judge(
            mesh, "png", host_renders=True, panel_proven=local_stage.panel_proven(),
        )
        assert refusal is None, refusal
        assert verdict["evidence"]["png"]["renderer"] in preview_evidence.STAGE_RENDERERS


class TestNeitherCouldBeMade:
    def test_it_is_said_plainly_with_what_to_do(self, stalled, tmp_path, monkeypatch):
        from kiln import model_visualizer

        monkeypatch.setattr(
            model_visualizer, "visualize_model", lambda *a, **k: {"success": False, "views": []},
        )
        sc = _make(_real_cube(tmp_path / "part.stl"))
        shown = sc["shown"]
        assert shown["door"] == "none"
        assert "The 3D view is not loading in this app right now" in shown["reason"]
        assert "no picture of part.stl could be made" in shown["reason"]
        _no_tool_names(shown["reason"])
        assert "show_on_stage(file_path, browser_link=True)" in shown["next"]


class TestThePanelIsLeftClosedAndComesBack:
    def test_a_result_asks_no_fetch_of_a_panel_that_is_not_loading(self, stalled, quick_pictures, tmp_path):
        sc = _make(_real_cube(tmp_path / "part.stl"))
        assert "artifact_token" not in (sc.get("artifact") or {})
        assert sc["stage"]["panel"] == "compact"
        assert "not loading in this app" in sc["stage"]["line"]
        _no_tool_names(sc["stage"]["line"])
        assert not local_stage._awaiting_fetch

    def test_the_panel_is_tried_again_after_a_while(self, stalled, quick_pictures, tmp_path):
        _make(_real_cube(tmp_path / "a.stl"))
        stalled[0] += local_stage._PANEL_RETRY_S
        sc = _make(_real_cube(tmp_path / "b.stl"))
        assert sc["artifact"]["artifact_token"], "the panel was never tried again"
        assert sc.get("stage", {}).get("panel") != "compact"
        assert sc["shown"]["door"] == "still", "the try still shows the part another way"

    def test_a_fetch_that_arrives_brings_the_panel_back(self, stalled, quick_pictures, tmp_path):
        _make(_real_cube(tmp_path / "a.stl"))
        stalled[0] += local_stage._PANEL_RETRY_S
        tried = _make(_real_cube(tmp_path / "b.stl"))
        local_stage._fetch_arrived(tried["artifact"]["artifact_token"])
        sc = _make(_real_cube(tmp_path / "c.stl"))
        assert sc["shown"]["door"] == "panel", sc["shown"]
        assert sc["artifact"]["artifact_token"]
        assert "pictures" not in sc and sc.get("stage", {}).get("panel") != "compact"

    def test_a_try_that_fails_leaves_it_closed_again(self, stalled, quick_pictures, tmp_path):
        _make(_real_cube(tmp_path / "a.stl"))
        stalled[0] += local_stage._PANEL_RETRY_S
        _make(_real_cube(tmp_path / "b.stl"))
        stalled[0] += local_stage._FETCH_GRACE_S + 1
        sc = _make(_real_cube(tmp_path / "c.stl"))
        assert sc["stage"]["panel"] == "compact"
        assert sc["shown"]["door"] == "still"

    def test_a_stalled_panel_must_prove_itself_again(self, clock, tmp_path):
        first = _make(_real_cube(tmp_path / "a.stl"))
        local_stage._fetch_arrived(first["artifact"]["artifact_token"])
        assert local_stage.panel_proven() is True
        _make(_real_cube(tmp_path / "b.stl"))
        clock[0] += local_stage._FETCH_GRACE_S + 1
        assert local_stage.panel_fetches_stalled() is True
        assert local_stage.panel_proven() is False
