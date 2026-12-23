"""Where no 3D panel can be shown, Kiln's own pictures of the file are a look.

An assistant in a terminal draws no panel.  What Kiln can show there is still
pictures, and those count for the print whether or not a browser link for the
same file also exists.  Everywhere else the look a print needs is what it was:
a print nobody was shown, a print whose pictures are of another file or an
older version, and a print from pictures in an app that can show the panel are
all refused.

The tests go through the real doors: the registered tools, called by a
connected client that says at its handshake whether it draws panels; Kiln's
own agent in a terminal, which runs the same tools with no app connected; and
``kiln print`` at a terminal.
"""
# ruff: noqa: F811 -- the terminal and picture fixtures are taken by name

from __future__ import annotations

import asyncio
import json
import os
import struct
import time
from pathlib import Path

import pytest

from kiln import consent_windows, local_stage, preview_evidence, print_consent, print_signoff, server, stage_link
from kiln.cli import print_gate
from kiln.cli.main import cli
from kiln.preview_gate import PreviewGate
from tests.test_a_sliced_file_is_shown_like_everything import (  # noqa: F401 -- fixtures, taken by name
    _signed_in,
    _signed_out,
    sliced_archive,
    stage_pictures,
    terminal,
)

LINK = "https://app.kiln3d.com/view#v=live"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """Fresh ledgers, a fresh gate, nobody at a terminal, no panel seen yet."""
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    for name in ("KILN_SKIP_PREVIEW_GATE", "KILN_HOSTED_MULTITENANT", "KILN_NO_LOCAL_STAGE"):
        monkeypatch.delenv(name, raising=False)
    resets = (
        preview_evidence._reset_for_tests, print_signoff._reset_for_tests, print_consent._reset_for_tests,
        consent_windows._reset_for_tests, local_stage._reset_for_tests,
    )
    for reset in resets:
        reset()
    import kiln.preview_gate as pg

    monkeypatch.setattr(pg, "_gate", PreviewGate())
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_check_rate_limit", lambda *_a, **_k: None)
    monkeypatch.setattr(consent_windows, "person_at_terminal", lambda: False)
    monkeypatch.setattr(stage_link, "_cache", {})
    monkeypatch.setattr(stage_link, "_inflight", {})
    monkeypatch.setattr(stage_link, "_REFUSED_BEARER", None)
    yield
    for reset in resets:
        reset()


@pytest.fixture
def link_is_live(monkeypatch):
    """A signed-in computer: every picture call also issues a browser link."""
    _signed_in(monkeypatch, answer=({"viewer_url": LINK, "expires_at": time.time() + 1800, "cached": False}, ""))


def _part(path: Path, size: float = 10.0) -> str:
    """One triangle as an STL; *size* makes each part's bytes its own."""
    tri = struct.pack("<12f", 0, 0, 1, 0, 0, 0, size, 0, 0, 0, size, 0) + b"\x00\x00"
    path.write_bytes(b"\x00" * 80 + struct.pack("<I", 1) + tri)
    return str(path)


class _Person:
    """Someone at an app that can draw a dialog, who says yes to a print."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def __call__(self, context, params):
        from mcp import types

        self.asked.append(str(getattr(params, "message", "")))
        return types.ElicitResult(action="accept", content={"answer": print_consent.CHOICE_THIS_PRINT})


def _in_an_app(*calls: tuple[str, dict], draws_panels: bool = False, person: _Person | None = None) -> list[dict]:
    """What a connected app gets for each of *calls*, in one session.  With
    *draws_panels* the app declares Kiln's inline panel at its handshake."""
    client_module = pytest.importorskip("mcp.client.extension")
    from mcp import Client

    extensions = [client_module.advertise(local_stage.MCP_APPS_EXTENSION_ID, {})] if draws_panels else []

    async def _go() -> list[dict]:
        extra = {"elicitation_callback": person} if person is not None else {}
        async with Client(server.mcp, mode="legacy", extensions=extensions, **extra) as app:
            got = []
            for tool, arguments in calls:
                answer = await app.call_tool(tool, {
                    key: value(got) if callable(value) else value for key, value in arguments.items()
                })
                got.append(json.loads("".join(b.text for b in answer.content if getattr(b, "type", "") == "text")))
            return got

    return asyncio.run(_go())


def _pictures(path: str) -> tuple[str, dict]:
    return "visualize_model", {"file_path": path, "angles": ["isometric"]}


def _token(path: str, door: str = "png") -> tuple[str, dict]:
    return "issue_preview_token", {"file_path": path, "door": door}


def _refused(answer: dict, *codes: str) -> str:
    assert answer.get("success") is False, answer
    assert answer["error"]["code"] in codes, answer["error"]
    return answer["error"]["message"]


# ---------------------------------------------------------------------------
# An app that draws no panel
# ---------------------------------------------------------------------------


class TestPicturesAreTheLookWhereNoPanelCanBeShown:
    def test_they_count_with_a_live_link_for_the_same_file(self, tmp_path, stage_pictures, link_is_live):
        path = _part(tmp_path / "part.stl")
        shown, issued = _in_an_app(_pictures(path), _token(path))
        assert shown["viewer_url"] == LINK and shown["views"], "both were on hand"
        assert issued.get("success") is True, issued
        assert issued["door"] == "png"
        assert issued["evidence"]["png"]["renderer"] in preview_evidence.STAGE_RENDERERS
        assert "draws no" in issued["skipped"]["stage"]
        assert "browser link" in issued["skipped"]["url"]

    def test_the_link_still_counts_too(self, tmp_path, stage_pictures, link_is_live):
        path = _part(tmp_path / "part.stl")
        _shown, issued = _in_an_app(_pictures(path), _token(path, "url"))
        assert issued.get("success") is True, issued
        assert issued["door"] == "url"

    @pytest.mark.parametrize("link", ["never_asked_for", "refused", "run_out"])
    def test_they_count_whatever_became_of_the_link(self, tmp_path, link):
        path = _part(tmp_path / "part.stl")
        preview_evidence.record("png", path, renderer="stage_paint", shown_sha="abc")
        if link == "refused":
            preview_evidence.record_url_refusal(path, "signed_out")
        elif link == "run_out":
            preview_evidence.record("url", path, viewer_url=LINK, expires_at=time.time() - 1)
        [issued] = _in_an_app(_token(path))
        assert issued.get("success") is True, issued
        assert issued["skipped"]["url"], "why the link was not the look is always said"

    def test_they_count_for_kilns_own_agent_in_a_terminal(self, tmp_path, stage_pictures, link_is_live):
        """``kiln agent`` runs the tools with no app on the other end."""
        from kiln.agent_loop import _execute_tool

        path = _part(tmp_path / "part.stl")
        refused = json.loads(_execute_tool("issue_preview_token", {"file_path": path, "door": "png"}))
        _refused(refused, "PREVIEW_DOOR_NOT_USED")
        assert json.loads(_execute_tool("visualize_model", {"file_path": path, "angles": ["isometric"]}))["viewer_url"]
        issued = json.loads(_execute_tool("issue_preview_token", {"file_path": path, "door": "png"}))
        assert issued.get("success") is True, issued

    def test_a_panel_another_app_drew_does_not_take_their_place(self, tmp_path):
        """One record on this computer serves every app on it: the app at the
        terminal still shows pictures, and says pictures."""
        path = _part(tmp_path / "part.stl")
        preview_evidence.record("stage", path, via="panel_fetch")
        preview_evidence.record("png", path, renderer="stage", shown_sha="abc")
        [issued] = _in_an_app(_token(path))
        assert issued.get("success") is True, issued
        assert issued["door"] == "png"

    def test_the_print_starts_on_them_and_a_yes(self, tmp_path, stage_pictures, link_is_live, monkeypatch):
        from kiln.printers.base import PrinterFile
        from tests.test_a_refused_start_is_not_accepted import _Printer

        path = sliced_archive(tmp_path / "keychain.gcode.3mf")
        name = os.path.basename(path)
        printer = _Printer("SERIAL-GARAGE")
        printer.list_files = lambda: [PrinterFile(name=name, path=name, size_bytes=os.path.getsize(path))]
        monkeypatch.setattr(server, "_registry", None, raising=False)
        server._get_registry().register("garage", printer)
        printer.upload_file(path)
        person = _Person()
        start = ("start_print", {"file_name": name, "printer_name": "garage"})
        unseen, _shown, issued, started = _in_an_app(
            start, _pictures(path), _token(path),
            (start[0], {**start[1], "preview_token": lambda got: got[2]["token"]}),
            person=person,
        )
        _refused(unseen, "PREVIEW_NOT_CONFIRMED")
        assert issued.get("success") is True, issued
        assert started.get("success") is True, started
        assert printer.sent == [name], "one start, after the look and the yes"
        assert person.asked, "the pictures are the look; the yes is still asked for"


# ---------------------------------------------------------------------------
# What is still refused
# ---------------------------------------------------------------------------


class TestNothingElseGotLooser:
    def test_a_print_nobody_was_shown_is_refused(self, tmp_path, stage_pictures, link_is_live):
        path = _part(tmp_path / "part.stl")
        [bare] = _in_an_app(_token(path))
        assert "visualize_model(file_path)" in _refused(bare, "PREVIEW_DOOR_NOT_USED", "PREVIEW_DOOR_SKIPPED")
        # A link on record is a link, never a picture.
        assert stage_link.stage_link_for(path)["viewer_url"] == LINK
        [linked] = _in_an_app(_token(path))
        said = _refused(linked, "PREVIEW_DOOR_NOT_USED", "PREVIEW_DOOR_SKIPPED")
        assert "door='url'" in said and "visualize_model(file_path)" in said, "both ways on are named"

    def test_pictures_of_another_file_are_no_look(self, tmp_path, stage_pictures, link_is_live):
        shown = _part(tmp_path / "shown.stl")
        printed = _part(tmp_path / "printed.stl", size=22.0)
        _made, other = _in_an_app(_pictures(shown), _token(printed))
        _refused(other, "PREVIEW_DOOR_NOT_USED", "PREVIEW_DOOR_SKIPPED")

    def test_pictures_of_an_older_version_are_no_look(self, tmp_path, stage_pictures, link_is_live):
        path = _part(tmp_path / "part.stl")
        _made, first = _in_an_app(_pictures(path), _token(path))
        assert first.get("success") is True, first
        _part(tmp_path / "part.stl", size=11.0)
        [changed] = _in_an_app(_token(path))
        _refused(changed, "PREVIEW_DOOR_NOT_USED", "PREVIEW_DOOR_SKIPPED")

    @pytest.mark.parametrize("door", ["png", "url"])
    def test_a_look_at_a_part_changed_since_the_slice_is_no_look_at_the_sliced_file(self, tmp_path, door):
        """What would print is the part as it was when it was sliced: a look
        at that one counts, before and after the change, and a look at the
        changed one never does."""
        from kiln import monitor_twin

        def _shown(path: str) -> None:
            preview_evidence.record("png", path, renderer="stage", shown_sha="abc")
            preview_evidence.record("url", path, viewer_url=LINK, expires_at=time.time() + 900)

        def _sliced(name: str) -> tuple[str, str]:
            part, sliced = _part(tmp_path / f"{name}.stl"), tmp_path / f"{name}.gcode"
            sliced.write_text(f"; {name}\nG28\n")
            monitor_twin.note_sliced(part, str(sliced))
            return part, str(sliced)

        part, sliced = _sliced("seen_after")
        assert preview_evidence.design_mesh_for(sliced) == part
        _part(Path(part), size=20.0)
        _shown(part)
        [after] = _in_an_app(_token(sliced, door))
        assert "the part it was sliced from has been changed since" in _refused(after, preview_evidence.CODE_NOT_STAGEABLE)
        assert preview_evidence.design_mesh_for(sliced) is None, "and the stage is not handed the changed part"

        part, sliced = _sliced("seen_before")
        _shown(part)
        [as_sliced] = _in_an_app(_token(sliced, door))
        assert as_sliced.get("success") is True, as_sliced
        _part(Path(part), size=20.0)
        [still] = _in_an_app(_token(sliced, door))
        assert still.get("success") is True, still

    @pytest.mark.parametrize("door", ["png", "url"])
    def test_a_look_at_a_part_is_no_look_at_another_file_with_its_slices_name(self, tmp_path, door):
        """Kiln finds a sliced file's part by the file's name, and somebody
        else's file can have the same one."""
        from kiln import monitor_twin

        part, sliced = _part(tmp_path / "part.stl"), tmp_path / "part.gcode"
        sliced.write_text("; mine\nG28\n")
        monitor_twin.note_sliced(part, str(sliced))
        preview_evidence.record("png", part, renderer="stage", shown_sha="abc")
        preview_evidence.record("url", part, viewer_url=LINK, expires_at=time.time() + 900)
        for folder, text in (("downloads", "; not mine\nG28\n"), ("copied", "; mine\nG28\n")):
            (tmp_path / folder).mkdir()
            (tmp_path / folder / "part.gcode").write_text(text)
        [other] = _in_an_app(_token(str(tmp_path / "downloads" / "part.gcode"), door))
        _refused(other, preview_evidence.CODE_NOT_STAGEABLE)
        for mine in (sliced, tmp_path / "copied" / "part.gcode"):
            [issued] = _in_an_app(_token(str(mine), door))
            assert issued.get("success") is True, issued
        # Moved, not copied: the slice itself is no longer where it was made.
        sliced.unlink()
        [moved] = _in_an_app(_token(str(tmp_path / "copied" / "part.gcode"), door))
        assert moved.get("success") is True, moved

    def test_pictures_from_this_morning_are_no_look(self, tmp_path, monkeypatch):
        path = _part(tmp_path / "part.stl")
        preview_evidence.record("png", path, renderer="stage", shown_sha="abc")
        real = time.time
        monkeypatch.setattr(preview_evidence.time, "time", lambda: real() + preview_evidence.EVIDENCE_TTL_S + 1)
        refusal, _ = preview_evidence.judge(path, "png", host_renders=False)
        assert refusal is not None

    def test_a_picture_that_is_not_the_stages_look_is_no_look(self, tmp_path):
        path = _part(tmp_path / "part.stl")
        preview_evidence.record("png", path, renderer="openscad", shown_sha="abc")
        [raw] = _in_an_app(_token(path))
        assert "inspection-only" in _refused(raw, "PREVIEW_DOOR_NOT_USED")

    @pytest.mark.parametrize("link", ["live", "never_asked_for"])
    def test_an_app_that_said_it_draws_panels_is_held_to_the_panel(self, tmp_path, link):
        """Its panel has not opened yet, which is not the same as having
        none: what the app said at its handshake is what is read."""
        path = _part(tmp_path / "part.stl")
        preview_evidence.record("png", path, renderer="stage", shown_sha="abc")
        if link == "live":
            preview_evidence.record("url", path, viewer_url=LINK, expires_at=time.time() + 900)
        [issued] = _in_an_app(_token(path), draws_panels=True)
        _refused(issued, "PREVIEW_DOOR_SKIPPED")
        # The same record, asked about from an app that draws none.
        [issued] = _in_an_app(_token(path))
        assert issued.get("success") is True, issued

    def test_an_app_that_cannot_be_read_is_not_taken_to_draw_no_panel(self, tmp_path, monkeypatch):
        path = _part(tmp_path / "part.stl")
        preview_evidence.record("png", path, renderer="stage", shown_sha="abc")
        preview_evidence.record("url", path, viewer_url=LINK, expires_at=time.time() + 900)

        def _unreadable(*_a, **_k):
            raise RuntimeError("the handshake could not be read")

        monkeypatch.setattr(local_stage, "host_renders_apps", _unreadable)
        [issued] = _in_an_app(_token(path))
        _refused(issued, "PREVIEW_DOOR_SKIPPED")

    def test_an_app_whose_panel_has_drawn_is_held_to_the_panel(self, tmp_path):
        path = _part(tmp_path / "part.stl")
        preview_evidence.record("png", path, renderer="stage", shown_sha="abc")
        for link in (None, LINK):
            if link:
                preview_evidence.record("url", path, viewer_url=link, expires_at=time.time() + 900)
            refusal, _ = preview_evidence.judge(path, "png", host_renders=True, panel_proven=True)
            assert refusal is not None and refusal["code"] == "PREVIEW_DOOR_SKIPPED", refusal


class TestAnAppWhosePanelIsNotLoading:
    """The app draws panels and this server has seen that one is not
    arriving: no panel can be shown there either, until one is."""

    @pytest.fixture
    def stalled(self, monkeypatch, tmp_path):
        clock = [5000.0]
        monkeypatch.setattr(local_stage, "_now", lambda: clock[0])
        local_stage._expect_fetch("panel-token", _part(tmp_path / "earlier.stl", size=30.0))
        clock[0] += local_stage._FETCH_GRACE_S + 1

    def _ready(self, tmp_path) -> str:
        path = _part(tmp_path / "part.stl")
        preview_evidence.record("png", path, renderer="stage", shown_sha="abc")
        preview_evidence.record("url", path, viewer_url=LINK, expires_at=time.time() + 900)
        return path

    def test_the_pictures_count_beside_a_live_link(self, tmp_path, stalled):
        path = self._ready(tmp_path)
        [issued] = _in_an_app(_token(path), draws_panels=True)
        assert issued.get("success") is True, issued
        assert "not loading" in issued["skipped"]["stage"]

    def test_a_panel_that_comes_back_is_asked_for_again(self, tmp_path, stalled):
        path = self._ready(tmp_path)
        assert local_stage.panel_fetches_stalled() is True
        local_stage._fetch_arrived("panel-token")
        [issued] = _in_an_app(_token(path), draws_panels=True)
        _refused(issued, "PREVIEW_DOOR_SKIPPED")

    def test_a_part_the_panel_did_draw_is_signed_off_as_drawn(self, tmp_path, stalled):
        path = self._ready(tmp_path)
        preview_evidence.record("stage", path, via="panel_fetch")
        [issued] = _in_an_app(_token(path), draws_panels=True)
        assert "door='stage'" in _refused(issued, "PREVIEW_DOOR_SKIPPED")


# ---------------------------------------------------------------------------
# ``kiln print`` at a terminal
# ---------------------------------------------------------------------------


class TestKilnPrintWithALinkAnAppIssued:
    @pytest.mark.parametrize("left_s", [1800, 30], ids=["live", "about_to_run_out"])
    def test_a_yes_starts_the_print(self, terminal, tmp_path, monkeypatch, stage_pictures, left_s):
        """The terminal can issue no link of its own; an app on this computer
        issued one for the same file.  The person is shown what the terminal
        can show, and their yes starts the print."""
        monkeypatch.setattr("kiln.local_stage.host_renders_apps", lambda *a, **k: False)
        runner, printer, opened = terminal
        _signed_out(monkeypatch)
        path = sliced_archive(tmp_path / "keychain.gcode.3mf")
        preview_evidence.record("url", path, viewer_url=LINK, expires_at=time.time() + left_s)

        result = runner.invoke(cli, ["print", path], input="y\n")

        assert result.exit_code == 0, result.output
        assert printer.started == ["keychain.gcode.3mf"]
        assert opened and (opened[0] == LINK) is (left_s == 1800), opened
        assert "as Kiln's 3D stage draws it" in result.output, "the pictures are named either way"

    def test_with_nothing_shown_the_terminal_says_so(self, terminal, tmp_path, monkeypatch):
        _signed_out(monkeypatch)
        path = sliced_archive(tmp_path / "keychain.gcode.3mf")
        monkeypatch.setattr(
            "kiln.model_visualizer.visualize_model", lambda *a, **k: {"success": False, "error": "It timed out."},
        )
        shown = print_gate.show_at_terminal(path)
        assert shown.token is None and shown.door == "described", (shown.door, shown.lines)
