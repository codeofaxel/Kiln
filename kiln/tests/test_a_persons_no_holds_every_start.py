"""A person said the bed is not clear: nothing starts on it until they say it is.

Every way a print starts, against everything an assistant can say about a
picture of that bed, with a file that prints as it is and with one planned
beside the part on the plate (the one an "it is as recorded" look would let
through).  None of them starts.  The control runs the same doors with nobody
having said no, and each of them starts the file planned beside the part.

The doors are the registered tools, the real queue and the start step itself,
on a real adapter subclass with a stand-in camera.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kiln import consent_windows, plate_state, print_consent, print_signoff, server
from kiln.monitor_twin import note_sliced
from kiln.plate_state import PlateJob
from kiln.print_consent import CHOICE_THIS_PRINT, SOURCE_ALWAYS, SOURCE_ELICITED, SOURCE_WINDOW
from kiln.printers.base import PrinterCapabilities, PrinterStatus
from tests._approval_bench import PRINTER, open_shop, refusal_code, reset
from tests.test_quiet_start import _gcode_of, _quiet_file
from tests.test_the_bed_is_looked_at_before_anyone_is_asked import CameraMachine

JAR = PlateJob(file="jar_v2.gcode.3mf", footprint_mm=[90, 90, 160, 160], max_z_mm=42.0, printer_id="bambu_a1")
VERDICTS = ["clear", "as_recorded", "occupied", "cannot_tell"]
#: Every way a print starts: asked for now, under a standing yes, from the
#: queue on each kind of yes, as copies planned beside this plate, and at the
#: start step with a yes stored earlier.
DOORS = [
    "asked", "asked_and_monitored", "window", "always_allow", "queue_on_a_persons_yes", "queue_under_a_window",
    "queue_under_always_allow", "queue_of_copies_beside_the_part", "the_start_step",
]


class Bench(CameraMachine):
    """Homed, idle, and able to start a file beside a part."""

    def homed_axes_now(self):
        return {"x", "y", "z"}

    def homed_axes_field(self):
        return "stand-in"


@pytest.fixture
def shop(monkeypatch, tmp_path):
    shop = open_shop(monkeypatch, tmp_path, workshop=Bench())
    monkeypatch.setattr("kiln.printers.bed_fit.get_build_volume", lambda pid: (256.0, 256.0, 256.0))
    monkeypatch.setattr(consent_windows, "person_at_terminal", lambda: True)
    monkeypatch.setattr(consent_windows, "always_allow_is_yours", lambda: True)

    async def _yes(ctx, message, **_kw):
        shop.banners.append(message)
        return print_consent.DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
    monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
    monkeypatch.setattr(server, "ask_user_to_confirm", _yes)
    plate_state.mark_occupied(shop.printer, JAR)
    yield shop
    reset()


def _a_file(shop, *, beside: bool) -> str:
    """On the printer and shown to the person: one that prints as it is, or
    one planned beside the jar as the plate stands."""
    if beside:
        # The plan opens the file and names this plate; noted as the slicing
        # doors note it, so the name on the printer leads back to it.
        path = shop.file("beside.gcode", _gcode_of(_quiet_file(shop.folder, shop.printer)))
        note_sliced(shop.file("part.stl", "solid part"), path)
    else:
        path = shop.file("plain.gcode")
    shop.upload(path)
    return path


def _look(shop, seen: str) -> dict:
    """The assistant is handed a picture and says *seen*."""
    shop.call("look_at_plate", printer_name=PRINTER)
    return shop.call("look_at_plate", printer_name=PRINTER, seen=seen)


def _through(shop, door: str, path: str, tmp_path: Path, seen: str) -> dict:
    """Start *path* the way *door* does, after the assistant said *seen*;
    where the door hands back a picture first, *seen* is said about it too
    and the start is made again."""
    name = Path(path).name
    window = None
    if door in ("window", "queue_under_a_window"):
        window = consent_windows.open_window(seconds=3600, scope=(PRINTER,))
    elif door in ("always_allow", "queue_under_always_allow"):
        window = consent_windows.open_always(printer_name=PRINTER, typed_name=PRINTER)
    if door.startswith("queue"):
        from kiln.events import EventBus
        from kiln.queue import PrintQueue
        from kiln.scheduler import JobScheduler

        source = {"queue_under_a_window": SOURCE_WINDOW, "queue_under_always_allow": SOURCE_ALWAYS}.get(door, SOURCE_ELICITED)
        record = {"source": source, "door": "stage", "printer_name": PRINTER, "scope": [PRINTER]}
        if window is not None:
            record["window_id"] = window.id
        metadata: dict = {"preview_signoff": record}
        if door == "queue_of_copies_beside_the_part":
            metadata["fill"] = {"beside_plate": plate_state.fingerprint(plate_state.read(shop.printer))}
        queue = PrintQueue(db_path=str(tmp_path / "queue.db"))
        scheduler = JobScheduler(queue, server._get_registry(), EventBus(), poll_interval=0.01)
        # Copies are laid out and sliced before they are sent; what is judged
        # here is whether the queue takes the plate for them at all.
        scheduler._start_fill_job = lambda taken, printer: shop.printer.started.append((taken.file_name, {}))
        job = queue.submit(name, PRINTER, "test", metadata=metadata)
        scheduler.tick()
        return {"job": queue.get_job(job)}
    if door == "the_start_step":
        print_signoff.grant("auto_recover", name, PRINTER, source=SOURCE_ELICITED)
        result = server._get_registry().get(PRINTER).start_print(name, local_file_path=path)
        return {"success": result.success, "code": str(getattr(result, "code", "") or ""), "message": result.message}
    tool = "start_monitored_print" if door == "asked_and_monitored" else "start_print"
    args = {"file_name": name, "printer_name": PRINTER, "preview_token": shop.token(path)}
    out = shop.call(tool, **args)
    if refusal_code(out) in ("BED_LOOK_FIRST", "ALWAYS_ALLOW_LOOK_FIRST"):
        shop.call("look_at_plate", printer_name=PRINTER, seen=seen)
        out = shop.call(tool, **args)
    return out


@pytest.mark.parametrize("beside", [False, True], ids=["prints_as_it_is", "planned_beside_the_part"])
@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("seen", VERDICTS)
def test_nothing_starts_whatever_an_assistant_says(shop, tmp_path, door, seen, beside):
    path = _a_file(shop, beside=beside)
    assert shop.call("look_at_plate", printer_name=PRINTER, person_says="it's not clear")["success"] is True
    _look(shop, seen)
    out = _through(shop, door, path, tmp_path, seen)
    assert shop.printer.started == [], (door, seen, out)
    state = plate_state.read(shop.printer)
    assert state.occupied and state.person_not_clear, "an assistant's look does not take the person's word off"
    assert [j.file for j in state.jobs] == [JAR.file]


@pytest.mark.parametrize("door", DOORS)
def test_the_same_doors_start_beside_the_part_when_nobody_said_no(shop, tmp_path, door):
    """The control: what the person's word holds would have started."""
    path = _a_file(shop, beside=True)
    _look(shop, "as_recorded")
    out = _through(shop, door, path, tmp_path, "as_recorded")
    assert [n for n, _ in shop.printer.started] == [Path(path).name], (door, str(out.get("error") or out.get("message") or getattr(out.get("job"), "error", out)))


@pytest.mark.parametrize("door", ["asked", "window", "always_allow"])
def test_the_start_is_refused_in_the_persons_words_with_nobody_asked(shop, tmp_path, door):
    path = _a_file(shop, beside=True)
    shop.call("look_at_plate", printer_name=PRINTER, person_says="the last part is still on it")
    pictures = shop.printer.fetched
    out = _through(shop, door, path, tmp_path, "as_recorded")
    assert refusal_code(out) == plate_state.START_NOT_YET_CODE, out
    assert "only they can say it is" in out["error"]["message"] and "person_says" in out["error"]["message"]
    assert shop.banners == [] and shop.printer.fetched == pictures


@pytest.mark.parametrize("door", ["slice_and_print", "run_quick_print", "print_plate_object"])
def test_under_a_standing_yes_the_tool_does_no_work_first(shop, monkeypatch, door):
    """Refused before anything is sliced or sent, not at the end of it."""
    server._ensure_internal_tool_plugins_registered()
    consent_windows.open_window(seconds=3600, scope=(PRINTER,))
    model = shop.file("part.stl", "solid part\nendsolid part\n")
    ran: list[str] = []
    monkeypatch.setattr(server.mcp._tool_manager._tools[door], "fn", lambda **_k: ran.append(door) or {"success": True})
    shop.call("look_at_plate", printer_name=PRINTER, person_says="not clear")
    args = {server._CONSENT_FILE_ARG[door]: model, "printer_name": PRINTER, "preview_token": shop.token(model)}
    out = shop.call(door, **args)
    assert refusal_code(out) == plate_state.START_NOT_YET_CODE and ran == [], out


@pytest.mark.parametrize("seen", ["clear", "as_recorded"])
def test_the_record_itself_does_not_take_it_either(shop, seen):
    """Whichever door hands the plate record an assistant's word."""
    plate_state.mark_person_says_not_clear(shop.printer)
    plate_state.hand_over_frame(shop.printer, plate_state.look(shop.printer))
    before = plate_state.read(shop.printer)
    assert plate_state.mark_from_camera(shop.printer, seen=seen, judged_by="agent") is None
    assert plate_state.read(shop.printer) == before
    assert plate_state.look_for_unasked_start(shop.printer).verdict == plate_state.LOOK_OCCUPIED


@pytest.mark.parametrize("seen", ["clear", "as_recorded"])
def test_the_look_tool_says_why_it_was_not_taken(shop, seen):
    shop.call("look_at_plate", printer_name=PRINTER, person_says="not clear")
    out = _look(shop, seen)
    assert refusal_code(out) == "PLATE_PERSON_SAID_NOT_CLEAR", out
    assert "only they can say it is" in out["error"]["message"]


@pytest.mark.parametrize("seen", ["occupied", "cannot_tell"])
def test_an_assistant_may_still_agree_or_say_it_cannot_tell(shop, seen):
    shop.call("look_at_plate", printer_name=PRINTER, person_says="not clear")
    assert _look(shop, seen)["success"] is True
    assert plate_state.read(shop.printer).person_not_clear


@pytest.mark.parametrize("door", DOORS)
def test_the_persons_own_word_takes_it_off(shop, tmp_path, door):
    """They say it is clear: the plain file starts at every door again."""
    path = _a_file(shop, beside=False)
    shop.call("look_at_plate", printer_name=PRINTER, person_says="not clear")
    plate_state.mark_clear(shop.printer, plate_state.SAID_DIRECTLY, confirmed=True)
    out = _through(shop, door, path, tmp_path, "clear")
    assert [n for n, _ in shop.printer.started] == [Path(path).name], (door, str(out.get("error") or out.get("message") or getattr(out.get("job"), "error", out)))


@pytest.mark.parametrize("write", ["reset", "print_ended", "agent_occupied"])
def test_nothing_but_the_person_takes_it_off(shop, write):
    plate_state.mark_person_says_not_clear(shop.printer)
    {
        "reset": lambda: plate_state.mark_unknown(shop.printer, "reset"),
        "print_ended": lambda: plate_state.mark_occupied(shop.printer, None, source="print_ended"),
        "agent_occupied": lambda: plate_state.mark_from_camera(shop.printer, seen="occupied", judged_by="agent"),
    }[write]()
    assert plate_state.read(shop.printer).person_not_clear


def test_the_job_paused_on_the_plate_still_goes_on(shop, monkeypatch):
    """The part is there because that print is not finished."""
    plate_state.mark_person_says_not_clear(shop.printer)
    assert plate_state.start_hold(shop.printer, resume=True, file_name="jar_v2.gcode") is None
    shop.printer.status = PrinterStatus.PAUSED
    monkeypatch.setattr(print_signoff, "verified_resume", lambda *a, **k: True)
    result = server._get_registry().get(PRINTER).start_print("jar_v2_resume_1.gcode", resume_from_paused=True)
    assert result.success is True, result.message


# ---------------------------------------------------------------------------
# Who can take it off: every door that writes "the plate is clear"
# ---------------------------------------------------------------------------


def _said_no(shop) -> None:
    assert shop.call("look_at_plate", printer_name=PRINTER, person_says="it's not clear")["success"] is True


def _no_dialog(monkeypatch) -> None:
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: False)


def _home(shop):
    return shop.call("home_axes", axes="XY", plate_clear=True, printer_name=PRINTER)


def _park(shop):
    return shop.call("park_head", plate_clear=True, printer_name=PRINTER)


def _wipe(shop):
    """The wipe asks its own gate for the press on the plate."""
    from kiln.printers.base import PlateClearRequired

    try:
        shop.printer._plate_gate({"plate_clear": True}, action="wipe", touches_plate=True, clearance_mm=5.0)
    except PlateClearRequired as exc:
        return {"success": False, "error": {"code": "PLATE_CLEAR_REQUIRED", "message": str(exc)}}
    return {"success": True}


def _bench_step(step: str):
    """The guided session at one of its "is the plate empty?" steps, handed a
    yes the assistant says is the person's."""

    def _answer(shop):
        from kiln.plugins import printer_bench_tools as bench_tools

        session = {
            "printer_name": PRINTER, "unit": plate_state.machine_id(shop.printer), "step": step, "answers": {}, "observed": {},
            "plan": [step, "done"], "plan_index": 0, "move": "home",
        }
        if step == "walk_plate":
            return bench_tools._advance_walk({**session, "steps_total": 1}, shop.printer, "yes")
        return bench_tools._advance(session, shop.printer, "yes")

    return _answer


def _shell(*command: str):
    """An agent's shell: the command, with nobody at the terminal."""

    def _run(shop):
        import json

        from click.testing import CliRunner

        from kiln.cli.main import cli

        result = CliRunner().invoke(cli, [*command, "--printer", PRINTER, "--json"])
        return {"success": result.exit_code == 0, "error": {"message": result.output}, "raw": json.dumps(result.output)}

    return _run


CLAIMS = {
    "home_axes": _home,
    "park_head": _park,
    "wipe_nozzle": _wipe,
    "the_bench_session": _bench_step("plate"),
    "the_bench_session_afterwards": _bench_step("clear"),
    "the_walk": _bench_step("walk_plate"),
    "kiln_plate_clear_in_an_agents_shell": _shell("plate", "clear"),
    "kiln_home_in_an_agents_shell": _shell("home", "--axes", "XY", "--plate-clear"),
    "kiln_park_in_an_agents_shell": _shell("park", "--plate-clear"),
}


@pytest.mark.parametrize("claim", CLAIMS)
def test_no_flag_an_assistant_can_set_takes_it_off(shop, monkeypatch, claim):
    """Each of these writes "the plate is clear" as the person's word."""
    monkeypatch.setattr(consent_windows, "person_at_terminal", lambda: False)
    monkeypatch.setattr(server, "ensure_runtime_config", lambda: None)
    sent: list = []
    monkeypatch.setattr(shop.printer, "send_gcode", lambda commands: sent.append(commands) or True)
    monkeypatch.setattr(type(shop.printer), "capabilities", property(lambda self: PrinterCapabilities(can_snapshot=True, can_send_gcode=True)))
    _said_no(shop)
    out = CLAIMS[claim](shop)
    state = plate_state.read(shop.printer)
    assert state.occupied and state.person_not_clear, (claim, out)
    assert sent == [], "and no head moves on that claim"
    assert "only they can say it is" in str(out) or "Kiln needs that from you" in str(out), out


def test_words_passed_on_in_a_chat_do_not_take_it_off_by_themselves(shop, monkeypatch):
    """With no dialog to ask in, the words are passed on and nothing more:
    nothing starts on them with nobody asked."""
    _said_no(shop)
    _no_dialog(monkeypatch)
    out = shop.call("look_at_plate", printer_name=PRINTER, person_says="the bed is clear now")
    assert out["success"] is True and out["recorded_as"] == "the person's words, passed on by you"
    state = plate_state.read(shop.printer)
    assert state.occupied and state.person_not_clear


@pytest.mark.parametrize("door", [d for d in DOORS if not d.startswith("asked") and d not in ("window", "always_allow")])
def test_nothing_starts_unasked_on_words_passed_on(shop, monkeypatch, tmp_path, door):
    path = _a_file(shop, beside=False)
    _said_no(shop)
    _no_dialog(monkeypatch)
    shop.call("look_at_plate", printer_name=PRINTER, person_says="the bed is clear now")
    out = _through(shop, door, path, tmp_path, "clear")
    assert shop.printer.started == [], (door, out)


@pytest.mark.parametrize("door", ["asked", "asked_and_monitored", "window", "always_allow"])
def test_the_question_about_the_print_is_where_they_confirm_it(shop, monkeypatch, tmp_path, door):
    """After words passed on, the person is asked, told what they had said
    before, and their own yes is what takes it off: one question."""
    path = _a_file(shop, beside=False)
    _said_no(shop)
    _no_dialog(monkeypatch)
    shop.call("look_at_plate", printer_name=PRINTER, person_says="the bed is clear now")
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
    out = _through(shop, door, path, tmp_path, "clear")
    assert [n for n, _ in shop.printer.started] == [Path(path).name], (door, str(out.get("error")))
    [question] = shop.banners
    assert "it is not clear, and your assistant says you told it that it is now. Say yes only if it is empty." in question


def test_a_no_to_that_question_leaves_it_standing(shop, monkeypatch, tmp_path):
    path = _a_file(shop, beside=False)
    _said_no(shop)
    _no_dialog(monkeypatch)
    shop.call("look_at_plate", printer_name=PRINTER, person_says="the bed is clear now")
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)

    async def _no(ctx, message, **_kw):
        return print_consent.DialogAnswer("decline", "")

    monkeypatch.setattr(server, "ask_user_to_confirm", _no)
    with pytest.raises(Exception, match="declined"):
        _through(shop, "asked", path, tmp_path, "clear")
    assert plate_state.read(shop.printer).person_not_clear and shop.printer.started == []


def test_a_typed_code_confirms_it_too(shop, monkeypatch, tmp_path):
    """An app with no dialog: the code's banner says it, and typing the code
    is the person's own answer."""
    path = _a_file(shop, beside=False)
    _said_no(shop)
    _no_dialog(monkeypatch)
    shop.call("look_at_plate", printer_name=PRINTER, person_says="the bed is clear now")
    token = shop.token(path)
    args = {"file_name": Path(path).name, "printer_name": PRINTER, "preview_token": token}
    assert refusal_code(shop.call("start_print", **args)) == "PREVIEW_NOT_CONFIRMED"
    assert "Say yes only if it is empty" in shop.banners[-1]
    assert plate_state.read(shop.printer).person_not_clear, "shown is not answered"
    shop.type_the_code()
    out = shop.call("start_print", **args)
    assert out.get("success") is True, out


def test_a_yes_given_before_they_said_no_does_not_confirm_it(shop, monkeypatch, tmp_path):
    """Kept from a start the printer was too busy for; then "it is not
    clear", and "it is now" passed on.  They are asked about this one."""
    monkeypatch.setattr(type(shop.printer), "snapshot_source", property(lambda self: None))
    plate_state.mark_clear(shop.printer, "test")
    path = _a_file(shop, beside=False)
    plate_state.mark_unknown(shop.printer, "test")
    args = {"file_name": Path(path).name, "printer_name": PRINTER, "preview_token": shop.token(path)}
    shop.printer.status = PrinterStatus.PRINTING
    assert shop.call("start_print", **args)["success"] is False and len(shop.banners) == 1
    shop.printer.status = PrinterStatus.IDLE
    _said_no(shop)
    _no_dialog(monkeypatch)
    shop.call("look_at_plate", printer_name=PRINTER, person_says="the bed is clear now")
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
    out = shop.call("start_print", **args)
    assert out.get("success") is True, out
    assert len(shop.banners) == 2 and "Say yes only if it is empty" in shop.banners[-1]


def test_words_passed_on_a_while_ago_ask_nothing(shop, monkeypatch, tmp_path):
    path = _a_file(shop, beside=False)
    _said_no(shop)
    _no_dialog(monkeypatch)
    shop.call("look_at_plate", printer_name=PRINTER, person_says="the bed is clear now")
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
    monkeypatch.setattr(plate_state, "LOOK_GOOD_FOR_SECONDS", -1.0)
    out = _through(shop, "asked", path, tmp_path, "clear")
    assert refusal_code(out) == plate_state.START_NOT_YET_CODE and shop.banners == []


def test_a_dialog_about_the_bed_takes_it_off(shop, monkeypatch):
    async def _yes(ctx, message, **_kw):
        return "yes"

    _said_no(shop)
    monkeypatch.setattr("kiln.mcp_compat.ask_user_yes_or_no", _yes)
    assert shop.call("look_at_plate", printer_name=PRINTER, person_says="the bed is clear")["success"] is True
    assert plate_state.read(shop.printer).clear


@pytest.mark.parametrize("command", [("plate", "clear"), ("home", "--axes", "XY", "--plate-clear")])
def test_typed_by_the_person_at_a_terminal_it_does(shop, monkeypatch, command):
    monkeypatch.setattr(server, "ensure_runtime_config", lambda: None)
    _said_no(shop)
    _shell(*command)(shop)  # the bench has a person at the terminal
    assert plate_state.read(shop.printer).person_not_clear is None
    assert plate_state.plate_word_answer() == "", "their word is that command's, and no later one's"


def test_a_yes_at_the_terminal_print_question_does(shop, monkeypatch, capsys):
    import click

    from kiln.cli import print_gate

    _said_no(shop)
    path = _a_file(shop, beside=False)
    monkeypatch.setattr(click, "launch", lambda *a, **k: 0)
    monkeypatch.setattr(print_gate, "show_at_terminal", lambda path, **_k: print_gate.Shown())
    monkeypatch.setattr(click, "confirm", lambda question, **_k: True)
    assert print_gate.confirm_print_at_terminal(tool="print", file_path=path, printer_name=PRINTER) is True
    said = capsys.readouterr().out
    assert "it is not clear. Say yes only if it is empty." in said
    assert plate_state.read(shop.printer).clear


@pytest.mark.parametrize("source", ["human", "human_relayed", "test", "camera:agent", "camera:human"])
def test_the_record_refuses_a_clear_nobody_confirmed_whoever_writes_it(shop, source):
    """The rule is where the record is written, so a door added next year
    meets it without knowing it."""
    plate_state.mark_person_says_not_clear(shop.printer)
    plate_state.mark_clear(shop.printer, source)
    assert plate_state.read(shop.printer).person_not_clear


def test_a_print_that_starts_does_not_take_it_off_either(shop):
    plate_state.mark_person_says_not_clear(shop.printer)
    plate_state.mark_occupied_by_start(shop.printer, "next.gcode")
    assert plate_state.read(shop.printer).person_not_clear
