"""The person sees the plate before they say yes to a recovery.

A recovery picks a stopped print up again on the part still on the plate,
and starts only on the person's own yes to that print: a part can lift off
the bed as it cools, and they are the one who says it has not.  Where the
machine has a camera, every door that takes that yes shows them the plate
first, from one look (:func:`kiln.plate_state.recovery_look`):

* the approval dialog names the picture, beside the check;
* the terminal names it and opens it before it asks;
* the code shown on this computer's screen carries the check, and the
  refusal the agent gets while the code or the account answers carries the
  picture, for the agent to show them;
* a start held without that yes hands over the same picture.

A print that is not a recovery takes no picture on any of these doors.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from pathlib import Path
from types import SimpleNamespace

import click
import pytest

from kiln import plate_state, print_signoff, screen_code, server
from kiln.print_consent import DialogAnswer
from tests.test_a_look_never_starts_a_recovery import (  # noqa: F401 -- fixtures
    FRAME,
    _Machine,
    _recovery,
    machine,
)

CHECK = "check it is still stuck down"


def _frames_named(text: str) -> list[str]:
    """Every saved frame of the plate a sentence names."""
    return re.findall(r"(/\S*kiln_plate_\d+\.png)", text)


@pytest.fixture()
def camera_calls(machine, monkeypatch):
    """How many times the camera is asked for a frame."""
    calls: list[int] = []
    original = _Machine.get_snapshot

    def counted(self):
        calls.append(1)
        return original(self)

    monkeypatch.setattr(_Machine, "get_snapshot", counted)
    return calls


def _consent(name: str):
    """The question put to the person for a start of *name*, then, in the
    same call, the refusal the start gets while their yes is awaited."""

    async def _run():
        refusal = None
        with contextlib.suppress(RuntimeError):  # the person said no
            await server._obtain_print_consent(
                "start_print", {"file_name": name, "printer_name": "garage"}, SimpleNamespace(),
            )
            refusal = server._preview_gate_error("start_print", name, None, printer_name="garage")
        return refusal

    return asyncio.run(_run())


@pytest.fixture()
def dialog(monkeypatch):
    """An app that can draw a dialog; the person declines, so nothing starts."""
    asked: list[str] = []
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda mcp, ctx: True)

    async def _ask(ctx, message, **_kw):
        asked.append(message)
        return DialogAnswer("decline", "")

    monkeypatch.setattr(server, "ask_user_to_confirm", _ask)
    return asked


@pytest.fixture()
def screen(monkeypatch):
    """An app that cannot draw a dialog: the code goes on this computer's screen."""
    shown: list[dict] = []
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda mcp, ctx: False)

    def _issue(**kwargs):
        shown.append(kwargs)
        return {"outcome": screen_code.SHOWN}

    monkeypatch.setattr(screen_code, "issue", _issue)
    return shown


def test_the_dialog_names_the_picture_beside_the_check(machine, tmp_path, dialog, camera_calls):
    name = _recovery(machine, tmp_path)
    _consent(name)
    [message] = dialog
    assert CHECK in message
    [frame] = _frames_named(message)
    assert Path(frame).read_bytes() == FRAME, "the plate as the camera saw it for this question"
    assert len(camera_calls) == 1


def test_the_screens_code_carries_the_check_and_the_agent_carries_the_picture(machine, tmp_path, screen, camera_calls):
    name = _recovery(machine, tmp_path)
    refusal = _consent(name)
    [banner] = screen
    assert CHECK in " ".join(banner["rows"].values())
    assert refusal["error"]["code"] == "PREVIEW_NOT_CONFIRMED"
    assert Path(refusal["snapshot_path"]).read_bytes() == FRAME
    assert "Show it to the person" in refusal["error"]["message"]
    assert refusal["look"]["settle_with"] == "persons_yes"
    assert len(camera_calls) == 1, "one look for the question and the refusal that follows it"


def test_the_account_door_carries_the_picture_for_the_agent(machine, tmp_path, monkeypatch, camera_calls):
    """No screen to show a code on: the print is put to the person's account,
    and the agent is handed the plate to show them while it waits."""
    name = _recovery(machine, tmp_path)
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda mcp, ctx: False)
    monkeypatch.setattr(screen_code, "issue", lambda **_k: {"outcome": screen_code.UNAVAILABLE, "reason": "no_screen"})

    async def _asked(*_a, **_k):
        return ":pending=ask-1"

    monkeypatch.setattr(server, "_ask_the_account", _asked)
    refusal = _consent(name)
    assert Path(refusal["snapshot_path"]).read_bytes() == FRAME
    assert CHECK in refusal["error"]["message"]


def test_the_terminal_names_the_picture_and_opens_it_before_it_asks(machine, tmp_path, monkeypatch, camera_calls):
    from kiln.cli import print_gate

    name = _recovery(machine, tmp_path)
    order: list[tuple[str, str]] = []
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    monkeypatch.setattr(print_gate, "show_at_terminal", lambda *_a, **_k: print_gate.Shown())
    monkeypatch.setattr(click, "echo", lambda message="", **_k: order.append(("said", str(message))))
    monkeypatch.setattr(click, "launch", lambda target, **_k: order.append(("opened", str(target))) or 0)
    monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: False)  # a person's own run

    def _no(question, default=False):
        order.append(("asked", question))
        return False

    monkeypatch.setattr(click, "confirm", _no)
    with pytest.raises(SystemExit):
        print_gate.confirm_print_at_terminal(
            tool="start_print", file_path=str(tmp_path / name), printer_name="garage",
        )
    said = " ".join(text for kind, text in order if kind == "said")
    assert CHECK in said
    [frame] = _frames_named(said)
    assert Path(frame).read_bytes() == FRAME
    kinds = [kind for kind, _ in order]
    assert ("opened", frame) in order
    assert kinds.index("asked") > order.index(("opened", frame)), "the picture opens before the question"


@pytest.mark.parametrize("how", ["held_back", "failed", "opened"])
def test_the_picture_of_the_plate_counts_only_when_it_opened(machine, tmp_path, monkeypatch, camera_calls, how):
    """Held back or failed to open: Kiln says so and asks whether they looked;
    a no ends it before the start question.  Opened: straight to the question."""
    from kiln.cli import print_gate

    name = _recovery(machine, tmp_path)
    said: list[str] = []
    questions: list[str] = []
    opened: list[str] = []
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    monkeypatch.setattr(print_gate, "show_at_terminal", lambda *_a, **_k: print_gate.Shown())
    monkeypatch.setattr(click, "echo", lambda message="", **_k: said.append(str(message)))
    monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: how == "held_back")
    monkeypatch.setattr(click, "launch", lambda target, **_k: opened.append(str(target)) or (1 if how == "failed" else 0))
    monkeypatch.setattr(click, "confirm", lambda question, default=False: questions.append(question) or False)
    recorded: list = []
    monkeypatch.setattr(print_gate, "set_consent", recorded.append)
    with pytest.raises(SystemExit):
        print_gate.confirm_print_at_terminal(tool="start_print", file_path=str(tmp_path / name), printer_name="garage")
    assert recorded == []
    [frame] = set(_frames_named(" ".join(said)))
    if how == "opened":
        assert opened == [frame] and len(questions) == 1 and questions[0].startswith("Start printing")
        return
    assert f"Kiln did not open the picture of the plate. It is here: {frame}" in said
    assert questions == ["Have you opened the picture of the plate and looked at it?"]
    assert opened == ([frame] if how == "failed" else [])


@pytest.mark.parametrize("stop", ["interrupt", "eof", "error"])
def test_stopping_at_the_plate_look_question_is_no_look(machine, tmp_path, monkeypatch, camera_calls, stop):
    from kiln.cli import print_gate

    name = _recovery(machine, tmp_path)
    questions: list[str] = []
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    monkeypatch.setattr(print_gate, "show_at_terminal", lambda *_a, **_k: print_gate.Shown())
    monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: True)

    def confirm(question, default=False):
        questions.append(question)
        if question.startswith("Have you"):
            raise click.Abort() if stop != "error" else RuntimeError(stop)  # click says Ctrl-C and end of input as Abort
        return True

    monkeypatch.setattr(click, "confirm", confirm)
    recorded: list = []
    monkeypatch.setattr(print_gate, "set_consent", recorded.append)
    with pytest.raises(SystemExit):
        print_gate.confirm_print_at_terminal(tool="start_print", file_path=str(tmp_path / name), printer_name="garage")
    assert questions == ["Have you opened the picture of the plate and looked at it?"] and recorded == []


def test_a_start_held_without_the_yes_hands_over_the_same_kind_of_look(machine, tmp_path):
    name = _recovery(machine, tmp_path)
    print_signoff.grant("start_print", name, "garage", source="standing_window")
    held = plate_state.start_refusal(machine, file_name=name)
    assert held["error"]["code"] == plate_state.RECOVERY_NEEDS_A_YES_CODE
    assert Path(held["snapshot_path"]).read_bytes() == FRAME
    assert held["look"]["settle_with"] == "persons_yes"
    assert 'seen="clear"' not in held["error"]["message"], "the picture is the person's to judge"


def test_a_print_that_is_not_a_recovery_is_asked_about_without_a_recovery_check(machine, tmp_path, dialog, camera_calls):
    """An ordinary print's bed is looked at once, before anybody is asked;
    the question that follows carries no recovery check and no picture."""
    plain = tmp_path / "bracket.gcode"
    plain.write_bytes(b"G28\nG1 X10 Y10\n")
    name = machine.upload_file(str(plain)).file_name
    held = _consent(name)
    assert held["error"]["code"] == "BED_LOOK_FIRST" and dialog == [] and len(camera_calls) == 1
    plate_state.mark_from_camera(machine, seen="clear", judged_by="agent")
    _consent(name)
    [message] = dialog
    assert CHECK not in message and not _frames_named(message)
    assert len(camera_calls) == 1
