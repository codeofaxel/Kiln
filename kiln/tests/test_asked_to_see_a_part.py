"""Asked to show a file, Kiln's 3D panel draws it.

``show_on_stage`` is called for one reason: someone wants to see the file.
Its panel draws the part even when the panel just above holds the same one,
and even while other results leave a panel that is not loading closed.  The
small "it may be above" card belongs to a tool that names the same part while
doing other work, and to nothing else.
"""

from __future__ import annotations

import pytest

from kiln import local_stage, preview_evidence
from tests.test_a_panel_that_is_not_loading import (  # noqa: F401 -- the fixtures are used by name
    _make,
    _panel_host,
    _real_cube,
    clock,
    quick_pictures,
    stalled,
)
from tests.test_an_existing_file_on_the_stage import (  # noqa: F401 -- _isolated is the fixture
    _door,
    _isolated,
    _named_again,
    _panel_fetches,
    _served,
    _show,
    _sliced_archive,
    _through_the_hook,
)


def _without_the_token(sc: dict) -> dict:
    """A result with its one-time key left out, so two can be compared whole."""
    return {**sc, "artifact": {k: v for k, v in sc["artifact"].items() if k != "artifact_token"}}


def _gate(path: str) -> dict | None:
    return preview_evidence.judge(path, "stage", host_renders=True, panel_proven=True)[0]


class TestAnAskedForShowDraws:
    def test_a_show_right_after_an_import_is_everything_a_first_show_is(self, tmp_path):
        part, other = _real_cube(tmp_path / "part.stl"), _real_cube(tmp_path / "a.stl")
        _panel_fetches(_make(other))
        first = _show(part)

        _panel_fetches(_make(part))
        again = _show(part)

        assert "repeat" not in again["shown"] and "not_seen" not in again["shown"], again["shown"]
        assert again["shown"]["door"] == "panel"
        assert local_stage.resolve(again["artifact"]["artifact_token"]) == part
        assert _without_the_token(again) == _without_the_token(first)

    def test_shown_twice_in_a_row_it_draws_twice(self, tmp_path):
        archive = _sliced_archive(tmp_path)
        _panel_fetches(_show(archive))
        again = _show(archive)
        assert "repeat" not in again["shown"], again["shown"]
        assert _panel_fetches(again)["positions"], "the panel is handed the part"

    def test_its_panel_is_expected_to_fetch(self, tmp_path):
        part = _real_cube(tmp_path / "part.stl")
        _panel_fetches(_make(part))
        again = _show(part)
        assert again["artifact"]["artifact_token"] in local_stage._awaiting_fetch

    def test_the_part_rides_the_result_where_that_is_switched_on(self, tmp_path, monkeypatch):
        from kiln.mesh_payload import VIEWER_STRUCTURED_CONTENT_KEY

        part = _real_cube(tmp_path / "part.stl")
        _panel_fetches(_make(part))
        monkeypatch.setattr(local_stage, "inline_geometry_enabled", lambda: True)
        assert _show(part)[VIEWER_STRUCTURED_CONTENT_KEY]["positions"]

    def test_no_marker_is_left_on_the_answer(self, tmp_path):
        assert local_stage.SHOW_ASKED not in _show(_real_cube(tmp_path / "part.stl"))

    def test_the_shared_server_sets_no_marker(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        body = _door(_served()).fn(file_path=_real_cube(tmp_path / "part.stl"))
        assert body["success"] is True and local_stage.SHOW_ASKED not in body


class TestItCountsAsAFirstShowDoes:
    def test_the_look_counts_once_the_panel_has_drawn_it_and_not_before(self, tmp_path):
        part = _real_cube(tmp_path / "part.stl")
        _panel_fetches(_make(part))
        preview_evidence._reset_for_tests()  # the import's own look is off the record
        for ledger in tmp_path.rglob("preview_evidence*"):
            ledger.unlink()
        again = _show(part)
        assert _gate(part) is not None, "nothing has been drawn yet"
        _panel_fetches(again)
        assert _gate(part) is None


class TestAResultThatOnlyNamesThePartStillSaysItIsAbove:
    def test_two_tools_returning_the_same_part_in_a_row(self, tmp_path):
        part = _real_cube(tmp_path / "part.stl")
        _panel_fetches(_make(part))
        again = _make(part, name="center_model_on_bed")
        assert again["shown"]["repeat"] == "same_file"
        assert again["artifact"]["artifact_token"] not in local_stage._awaiting_fetch, "a card fetches nothing"

    def test_a_tool_naming_the_part_a_show_just_drew(self, tmp_path):
        part = _real_cube(tmp_path / "part.stl")
        _panel_fetches(_show(part))
        assert _named_again(part)["shown"]["repeat"] == "same_file"


class TestWhileThePanelIsNotLoading:
    def test_the_panel_is_tried_and_the_part_is_shown_another_way_too(self, stalled, quick_pictures, tmp_path):
        rested = _make(_real_cube(tmp_path / "a.stl"))
        assert "artifact_token" not in (rested.get("artifact") or {}), "other results leave it closed"

        asked = _show(_real_cube(tmp_path / "part.stl"), host=_panel_host())

        assert asked["artifact"]["artifact_token"], "asked to show a file, the panel is tried"
        assert (asked.get("stage") or {}).get("panel") != "compact"
        assert asked["shown"]["door"] == "still" and asked["pictures"]

    def test_a_show_that_draws_brings_the_panel_back(self, stalled, quick_pictures, tmp_path):
        asked = _show(_real_cube(tmp_path / "part.stl"), host=_panel_host())
        _panel_fetches(asked)
        after = _make(_real_cube(tmp_path / "b.stl"))
        assert after["shown"]["door"] == "panel", after["shown"]
        assert after["artifact"]["artifact_token"]

    @pytest.mark.parametrize("name", ["import_external_mesh", "slice_model"])
    def test_other_results_still_leave_it_closed_after_one(self, name, stalled, quick_pictures, tmp_path):
        _show(_real_cube(tmp_path / "part.stl"), host=_panel_host())
        stalled[0] += local_stage._FETCH_GRACE_S + 1.0
        after = _make(_real_cube(tmp_path / "b.stl"), name=name)
        assert after["stage"]["panel"] == "compact"


def test_the_person_who_could_not_see_it_still_gets_the_link_and_the_panel(tmp_path, monkeypatch):
    from tests.test_local_stage import _wire_link_door

    _wire_link_door(monkeypatch)
    part = _real_cube(tmp_path / "part.stl")
    _panel_fetches(_make(part))
    body = _door(_served()).fn(file_path=part, browser_link=True)
    sc = _through_the_hook(_served(), _panel_host(), body)
    assert sc["viewer_url"] and sc["artifact"]["artifact_token"]
    assert "repeat" not in sc["shown"]
