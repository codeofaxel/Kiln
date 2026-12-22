"""A part can be looked at before a print with no Kiln sign-in and no network.

On an app that draws no 3D panel, the browser link is the stage, and the link
needs a sign-in and Kiln's servers.  Without them the person is still shown the
part: ``show_on_stage`` hands back still pictures made on this computer, says
in a sentence why the link was not given, and those pictures count as the look
the print needs.  A print with no look at all is still refused.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kiln import local_stage, preview_evidence
from tests.test_an_existing_file_on_the_stage import (
    _isolated,  # noqa: F401 -- the same signed-out, isolated install
    _show,
    _sliced_archive,
)
from tests.test_local_stage import _Caps, _Host


def _no_panel() -> _Host:
    return _Host(_Caps())


def _offline(monkeypatch) -> None:
    """Signed in, with no route to Kiln's servers."""
    import httpx

    from kiln import stage_link

    stage_link._cache.clear()
    stage_link._REFUSED_BEARER = None
    monkeypatch.delenv(stage_link._OPT_OUT_ENV, raising=False)
    monkeypatch.setattr(
        "kiln.auth_session.resolve_api_bearer",
        lambda *a, **k: type("B", (), {"token": "bearer-abc", "state": "license"})(),
    )

    def _no_route(url, **kw):
        raise httpx.ConnectError("no route to host")

    monkeypatch.setattr(httpx, "post", _no_route)


def _expired(monkeypatch) -> None:
    monkeypatch.setattr(
        "kiln.auth_session.resolve_api_bearer",
        lambda *a, **k: type("B", (), {"token": "", "state": "needs_signin"})(),
    )


@pytest.fixture(autouse=True)
def _paints(monkeypatch, tmp_path):
    """This computer paints the stage's look; no browser is on hand."""
    pytest.importorskip("PIL")
    from kiln import stage_still
    from tests import _stage_stub
    from tests import test_an_existing_file_on_the_stage as door

    monkeypatch.delenv("KILN_NO_STAGE_STILLS", raising=False)
    monkeypatch.delenv("KILN_NO_STAGE_LINKS", raising=False)
    monkeypatch.setattr(stage_still, "try_render_stage_views", lambda *a, **k: None)
    monkeypatch.setattr(door, "_cache_the_stage", lambda: _stage_stub.install(monkeypatch, tmp_path / "home"))


def _the_look_counts(path: str) -> None:
    refusal, verdict = preview_evidence.judge(path, "png", host_renders=False)
    assert refusal is None, refusal
    assert verdict["evidence"]["png"]["renderer"] in preview_evidence.STAGE_RENDERERS


class TestNoSignIn:
    def test_signed_out_the_answer_carries_pictures_that_count(self, tmp_path):
        archive = _sliced_archive(tmp_path)
        sc = _show(archive, host=_no_panel())
        assert not sc.get("viewer_url")
        shown = sc["shown"]
        assert shown["door"] == "still", shown
        assert shown["pictures"] and all(Path(p).is_file() for p in shown["pictures"])
        assert sc["pictures"] == shown["pictures"]
        assert "needs a Kiln sign-in" in shown["reason"]
        assert "still pictures, made on this computer" in shown["reason"]
        assert shown["sign_in"]["tool"] == "kiln_signin"
        _the_look_counts(archive)

    def test_an_expired_sign_in_says_so(self, tmp_path, monkeypatch):
        _expired(monkeypatch)
        archive = _sliced_archive(tmp_path)
        sc = _show(archive, host=_no_panel())
        assert sc["shown"]["door"] == "still", sc["shown"]
        assert "this install's sign-in has expired" in sc["shown"]["reason"]
        _the_look_counts(archive)

    def test_offline_the_answer_carries_pictures_that_count(self, tmp_path, monkeypatch):
        _offline(monkeypatch)
        archive = _sliced_archive(tmp_path)
        sc = _show(archive, host=_no_panel())
        assert not sc.get("viewer_url")
        assert sc["shown"]["door"] == "still", sc["shown"]
        assert "no browser link could be given" in sc["shown"]["reason"].lower()
        assert "sign_in" not in sc["shown"]
        _the_look_counts(archive)


class TestTheGateStillAsksForALook:
    def test_a_print_with_no_look_at_all_is_refused(self, tmp_path):
        archive = _sliced_archive(tmp_path)
        for door in preview_evidence.DOORS:
            refusal, _ = preview_evidence.judge(archive, door, host_renders=False)
            assert refusal is not None, door

    def test_a_panel_host_is_not_handed_pictures_in_place_of_the_panel(self, tmp_path):
        archive = _sliced_archive(tmp_path)
        sc = _show(archive)
        assert sc["shown"]["door"] != "still"
        assert "pictures" not in sc

    def test_the_marker_never_reaches_the_host(self, tmp_path):
        sc = _show(_sliced_archive(tmp_path), host=_no_panel())
        assert local_stage.STILLS_WHEN_NO_DOOR not in sc


class TestOnlyTheStagesLookIsHandedOver:
    def test_raw_pictures_are_never_handed_over_as_the_look(self, tmp_path, monkeypatch):
        from kiln import model_visualizer

        archive = _sliced_archive(tmp_path)
        raw = tmp_path / "raw.png"
        raw.write_bytes(b"not a stage picture")

        def _raw_only(*a, **k):
            return {"success": True, "renderer": "openscad", "views": [{"angle": "isometric", "path": str(raw)}]}

        monkeypatch.setattr(model_visualizer, "visualize_model", _raw_only)
        sc = _show(archive, host=_no_panel())
        assert sc["shown"]["door"] == "none", sc["shown"]
        assert "pictures" not in sc and "pictures" not in sc["shown"]

    def test_the_hosted_server_sets_no_marker(self, tmp_path, monkeypatch):
        from tests.test_an_existing_file_on_the_stage import _door, _served

        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        body = _door(_served()).fn(file_path=_sliced_archive(tmp_path))
        assert local_stage.STILLS_WHEN_NO_DOOR not in body
