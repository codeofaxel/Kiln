"""A person who could not see the 3D panel is never counted as having seen it.

Pinned here:

* a part named again long after the panel above is drawn again, not answered
  with a one-line "already above" card;
* a repeat never tells an agent the print gate needs no second look, and
  says what to do when the person cannot see the panel above;
* ``show_on_stage(file_path, browser_link=True)`` hands a browser link on a
  host whose panel has fetched, and from then on the panel's fetch does not
  sign that file off: the link does, or a still when no link can be issued.
"""

from __future__ import annotations

from kiln import local_stage, preview_evidence
from tests.test_an_existing_file_on_the_stage import (  # noqa: F401 -- _isolated is the fixture
    _UI,
    _door,
    _isolated,
    _named_again,
    _panel_fetches,
    _served,
    _show,
    _sliced_archive,
    _through_the_hook,
)
from tests.test_local_stage import _Caps, _Host, _wire_link_door


def _panel_host() -> _Host:
    return _Host(_Caps(extensions={_UI: {}}))


def _show_with_link(file_path: str) -> dict:
    mcp = _served()
    body = _door(mcp).fn(file_path=file_path, browser_link=True)
    return _through_the_hook(mcp, _panel_host(), body)


class TestAboveMeansOnScreen:
    def test_a_result_long_after_the_panel_above_is_drawn_again(self, tmp_path, monkeypatch):
        archive = _sliced_archive(tmp_path)
        _panel_fetches(_show(archive))
        clock = [local_stage._now()]
        monkeypatch.setattr(local_stage, "_now", lambda: clock[0])
        clock[0] += 21 * 60.0
        later = _named_again(archive)
        assert "repeat" not in later["shown"], (
            "a drawing twenty minutes up the conversation is not on the person's screen"
        )

    def test_a_result_right_after_is_still_a_repeat(self, tmp_path):
        archive = _sliced_archive(tmp_path)
        _panel_fetches(_show(archive))
        assert _named_again(archive)["shown"]["repeat"] == "same_file"


class TestARepeatIsNoReasonToSkipALook:
    def test_the_note_says_nothing_about_the_print_gate(self, tmp_path):
        archive = _sliced_archive(tmp_path)
        _panel_fetches(_show(archive))
        shown = _named_again(archive)["shown"]
        assert "needs no second showing" not in shown["repeat_note"]
        assert "issue_preview_token" not in shown["repeat_note"]

    def test_the_result_says_what_to_do_when_the_person_cannot_see_it(self, tmp_path):
        archive = _sliced_archive(tmp_path)
        _panel_fetches(_show(archive))
        shown = _named_again(archive)["shown"]
        assert "browser_link=True" in shown["not_seen"]
        assert "has not seen" in shown["not_seen"]


class TestThePersonSaysTheyCouldNotSeeIt:
    def test_a_browser_link_is_handed_over_on_a_host_whose_panel_fetched(self, tmp_path, monkeypatch):
        calls = _wire_link_door(monkeypatch)
        archive = _sliced_archive(tmp_path)
        first = _show(archive)
        _panel_fetches(first)
        assert local_stage.panel_proven()
        assert "viewer_url" not in _show(archive), "a proven panel's result carries no link"
        before = len(calls)
        sc = _show_with_link(archive)
        assert sc["viewer_url"], sc["shown"]
        assert sc["shown"]["door"] == "link"
        assert "could not see the inline panel" in sc["shown"]["reason"]
        assert "repeat" not in sc["shown"], "nothing the person did not see is repeated"
        assert local_stage.BROWSER_LINK_ASKED not in sc
        assert len(calls) >= before, calls

    def test_the_panels_fetch_stops_signing_the_file_off(self, tmp_path, monkeypatch):
        _wire_link_door(monkeypatch)
        archive = _sliced_archive(tmp_path)
        _panel_fetches(_show(archive))
        refusal, _ = preview_evidence.judge(archive, "stage", host_renders=True, panel_proven=True)
        assert refusal is None, "a fetch signs off until the person says otherwise"
        sc = _show_with_link(archive)
        # The panel this result opens fetches by itself, as any panel does.
        _panel_fetches(sc)
        refusal, _ = preview_evidence.judge(archive, "stage", host_renders=True, panel_proven=True)
        assert refusal is not None, "a fetch is not a look once the person said they saw nothing"
        assert "did not show" in refusal["message"]
        assert "browser_link=True" in refusal["message"]
        refusal, verdict = preview_evidence.judge(archive, "url", host_renders=True, panel_proven=True)
        assert refusal is None, refusal
        assert verdict["door"] == "url"

    def test_a_still_signs_off_when_no_link_can_be_issued(self, tmp_path):
        archive = _sliced_archive(tmp_path)
        _panel_fetches(_show(archive))
        preview_evidence.record("png", archive, renderer="stage", shown_sha="abc")
        refusal, _ = preview_evidence.judge(archive, "png", host_renders=True, panel_proven=True)
        assert refusal is not None and "browser_link=True" in refusal["message"], (
            "the refusal must name the way out for a person whose panel shows nothing"
        )
        sc = _show_with_link(archive)  # this install is signed out: no link
        assert "viewer_url" not in sc
        assert sc["shown"]["door"] == "none"
        assert "could not see the inline panel" in sc["shown"]["reason"]
        refusal, verdict = preview_evidence.judge(archive, "png", host_renders=True, panel_proven=True)
        assert refusal is None, refusal
        assert "did not show" in verdict["skipped"]["stage"]

    def test_an_expired_link_names_the_door_that_hands_a_fresh_one(self, tmp_path):
        archive = _sliced_archive(tmp_path)
        preview_evidence.record("url", archive, viewer_url="https://x", expires_at=1.0)
        refusal, _ = preview_evidence.judge(archive, "url", host_renders=True, panel_proven=True)
        assert refusal is not None
        assert "browser_link=True" in refusal["message"]
