"""Before a print starts Kiln looks at the bed, and a person is asked about
the bed only when no picture can tell.

One start, in order: the look, then the question about the print.  A picture
nobody has judged holds the start, before anybody is asked and before the tool
does any work; the hold uses neither the preview nor a yes already given.  A
picture that cannot tell, for whatever reason, is said to the person in the
question they are asked anyway.  Nothing that is not a look at this bed, now,
counts as one, and nothing an assistant says about a picture outranks what a
person said.

Everything between the call and the printer is real: the tool wrapper, the
dialog and the code on the screen, the gate, the plate record and the start
step.  Stood in are the printer (an adapter subclass that keeps what it is
sent) and its camera.
"""

from __future__ import annotations

import datetime
import pathlib
import threading
import time

import pytest

from kiln import consent_windows, kept_yes, plate_state, print_consent, server
from kiln.print_consent import CHOICE_THIS_PRINT
from kiln.printers.base import PrinterStatus
from tests._approval_bench import FILE, PRINTER, Machine, open_shop, refusal_code, reset
from tests.test_always_allow_on_one_printer import _call, _install_result_line, _png


def _frame(shade: int) -> bytes:
    """A usable picture, different from the one before it, as a live camera's are."""
    return _png(gray=100 + shade % 60)


class CameraMachine(Machine):
    """The bench's printer with a camera of its own.  ``sees`` is what the
    camera gives: ``None`` for a usable picture of now, bytes, or an error."""

    def __init__(self) -> None:
        super().__init__()
        self.sees: bytes | Exception | None = None
        self.fetched = 0
        self.slow = 0.0

    @property
    def capabilities(self):
        from kiln.printers.base import PrinterCapabilities

        return PrinterCapabilities(can_snapshot=True)

    @property
    def camera_fitted_at_factory(self) -> bool:
        return True

    def get_snapshot(self) -> bytes:
        self.fetched += 1
        if self.slow:
            time.sleep(self.slow)
        if isinstance(self.sees, Exception):
            raise self.sees
        return _frame(self.fetched) if self.sees is None else self.sees


@pytest.fixture
def shop(monkeypatch, tmp_path):
    yield open_shop(monkeypatch, tmp_path, workshop=CameraMachine())
    reset()


@pytest.fixture
def plain(monkeypatch, tmp_path):
    """The same shop with a printer that has no camera."""
    yield open_shop(monkeypatch, tmp_path)
    reset()


@pytest.fixture
def audits(monkeypatch):
    seen: list[tuple[str, dict]] = []
    real = server._audit
    monkeypatch.setattr(
        server, "_audit", lambda tool, action, details=None: (seen.append((action, details or {})), real(tool, action, details))[1],
    )
    return seen


def _ready(shop) -> str:
    """The file is on the printer and the person was shown it."""
    path = shop.file()
    shop.upload(path)
    return shop.token(path)


def _start(shop, token: str, door: str = "start_print", **args) -> dict:
    return shop.call(door, file_name=FILE, printer_name=PRINTER, preview_token=token, **args)


def _start_from_an_app(token: str, door: str = "start_print") -> dict:
    """The same call from a connected app, whose answer carries what Kiln
    adds to a print's result on its way out."""
    _install_result_line()
    return _call(door, file_name=FILE, printer_name=PRINTER, preview_token=token)


def _look(shop, **args) -> dict:
    return shop.call("look_at_plate", printer_name=PRINTER, **args)


def _code(out: dict) -> str:
    return refusal_code(out)


def _started(shop) -> list[str]:
    return [name for name, _kw in shop.printer.started]


def _ago(monkeypatch, seconds: float) -> None:
    """Everything the plate record is told from here on is that old."""
    then = datetime.datetime.now().astimezone() - datetime.timedelta(seconds=seconds)
    monkeypatch.setattr(plate_state, "_now_iso", lambda: then.isoformat(timespec="seconds"))


def _an_app_with_a_dialog(monkeypatch, answer: str = "yes") -> list[str]:
    """The person answers every approval dialog and every yes-or-no question
    with *answer*; what they were asked is kept."""
    asked: list[str] = []

    async def _person(ctx, message, **_kw):
        asked.append(message)
        return print_consent.DialogAnswer("accept" if answer == "yes" else "decline", "", choice=CHOICE_THIS_PRINT)

    async def _yes_or_no(ctx, message, **_kw):
        asked.append(message)
        return answer

    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
    monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
    monkeypatch.setattr(server, "ask_user_to_confirm", _person)
    monkeypatch.setattr("kiln.mcp_compat.ask_user_yes_or_no", _yes_or_no)
    return asked


# ---------------------------------------------------------------------------
# The order: look, then ask
# ---------------------------------------------------------------------------


class TestTheOrder:
    @pytest.mark.parametrize("door", ["start_print", "start_monitored_print"])
    def test_the_picture_comes_before_the_question(self, shop, monkeypatch, audits, door):
        asked = _an_app_with_a_dialog(monkeypatch)
        token = _ready(shop)

        held = _start(shop, token, door)
        assert _code(held) == "BED_LOOK_FIRST", held
        assert asked == [] and shop.printer.started == []
        assert pathlib.Path(held["snapshot_path"]).read_bytes() == _frame(1)
        message = held["error"]["message"]
        assert "look_at_plate" in message and "cannot_tell" in message
        assert "Ask the person about the bed only if the picture cannot tell you" in message
        assert [d["printer"] for action, d in audits if action == "bed_look_first"] == [PRINTER]

        assert _look(shop, seen="clear")["success"] is True
        out = _start_from_an_app(token, door)
        assert out.get("success") is True, out
        assert _started(shop) == [FILE] and shop.printer.fetched == 1
        [question] = asked
        assert "Bed:" not in question, "a picture that told is not put to the person"
        assert out["bed_check"]["checked"] is True and out["bed_check"]["judged_by"] == "agent"
        assert "your assistant checked the bed through the camera" in out["bed_check"]["note"]
        [satisfied] = [d for action, d in audits if action == "preview_gate_satisfied"]
        assert satisfied["bed_look"]["checked"] is True and "left_to" not in satisfied["bed_look"]

    def test_with_no_dialog_the_code_is_shown_only_after_the_look(self, shop):
        token = _ready(shop)
        assert _code(_start(shop, token)) == "BED_LOOK_FIRST"
        assert shop.codes == []
        _look(shop, seen="clear")
        assert _code(_start(shop, token)) == "PREVIEW_NOT_CONFIRMED"
        shop.type_the_code()
        assert _start(shop, token)["success"] is True
        assert len(shop.codes) == 1 and shop.printer.fetched == 1
        assert "Bed:" not in shop.banners[-1]

    def test_a_no_after_the_look_starts_nothing(self, shop, monkeypatch):
        asked = _an_app_with_a_dialog(monkeypatch, "no")
        token = _ready(shop)
        _start(shop, token)
        _look(shop, seen="clear")
        with pytest.raises(Exception, match="declined"):
            _start(shop, token)
        assert len(asked) == 1 and shop.printer.started == []

    def test_the_question_about_the_file_waits_for_the_look(self, shop, monkeypatch):
        """Kiln may ask whether to add what the printer's own screen needs:
        that is a question to the person too."""
        order: list[str] = []

        async def _offer(*_a, **_k):
            order.append("question")

        monkeypatch.setattr(server, "_offer_to_finish_the_file", _offer)
        token = _ready(shop)
        assert _code(_start(shop, token)) == "BED_LOOK_FIRST"
        assert order == []


class TestEveryDoor:
    """Every tool whose print a person is asked about is held the same way,
    before it does any work of its own."""

    ASKED_AS_A_RUN = {"plan_multi_copy_split"}

    @pytest.mark.parametrize("door", sorted(set(server._CONSENT_FILE_ARG) - ASKED_AS_A_RUN))
    def test_is_held_before_it_does_anything(self, shop, monkeypatch, door):
        server._ensure_internal_tool_plugins_registered()
        path = shop.file("part.stl", "solid part\nendsolid part\n")
        ran: list[str] = []
        tool = server.mcp._tool_manager._tools[door]
        monkeypatch.setattr(tool, "fn", lambda **_k: ran.append(door) or {"success": True})
        args = {server._CONSENT_FILE_ARG[door]: path, "preview_token": shop.token(path)}
        if "printer_name" in (tool.parameters.get("properties") or {}):
            args["printer_name"] = PRINTER
        held = shop.call(door, **args)
        assert _code(held) == "BED_LOOK_FIRST", held
        assert ran == [] and shop.codes == [] and shop.printer.fetched == 1

    def test_the_plate_a_tool_builds_itself_is_held_too(self, shop, monkeypatch, tmp_path):
        plate = tmp_path / "kiln_multi_material.3mf"
        plate.write_bytes(b"plate")
        monkeypatch.setitem(server._CONSENT_BUILT_PLATE, "multi_material_print", lambda: str(plate))
        held = shop.call(
            "multi_material_print", objects_json="[]", printer_name=PRINTER, preview_token=shop.token(str(plate)),
        )
        assert _code(held) == "BED_LOOK_FIRST", held
        assert shop.codes == []

    def test_a_run_across_printers_is_not_a_start_on_one_bed(self):
        assert set(server._RUN_TOOLS) == self.ASKED_AS_A_RUN

    def test_the_gate_holds_a_call_the_wrapper_did_not(self, shop):
        """The hold is also at the gate every start meets, and at the check a
        door makes before it sends its file."""
        token = _ready(shop)
        look = plate_state.UnaskedStartLook(plate_state.LOOK_NEEDED, "printer", frame="/tmp/bed.png")
        held = server._look_first_error("slice_and_print", PRINTER, look, asked=True)
        print_consent.note_asked_look(PRINTER, look, held=held)
        try:
            for gate in (server._preview_gate_error, server._no_yes_before_sending):
                assert gate("slice_and_print", FILE, token, printer_name=PRINTER) is held
        finally:
            print_consent.note_asked_look(None, None)
        after = server._no_yes_before_sending("slice_and_print", FILE, token, printer_name=PRINTER)
        assert _code(after) == "PREVIEW_NOT_CONFIRMED"


# ---------------------------------------------------------------------------
# The hold uses nothing up, and costs one picture
# ---------------------------------------------------------------------------


class TestWhatTheHoldCosts:
    def test_a_yes_held_for_a_look_starts_the_print_after_it(self, shop, monkeypatch):
        """The person said yes; the printer was busy; when it is free again
        the picture is too old to be of this bed.  The start is held for a
        fresh one, and then goes ahead on the same yes and the same preview."""
        token = _ready(shop)
        _start(shop, token)
        _look(shop, seen="clear")
        _start(shop, token)
        shop.type_the_code()
        shop.printer.status = PrinterStatus.PRINTING
        assert _start(shop, token)["success"] is False
        shop.printer.status = PrinterStatus.IDLE
        with monkeypatch.context() as later:
            later.setattr(plate_state, "LOOK_GOOD_FOR_SECONDS", -1.0)
            held = _start(shop, token)
            assert _code(held) == "BED_LOOK_FIRST", held
            assert "A yes they already gave to this print still stands" in held["error"]["message"]
            assert len(kept_yes.waiting()) == 1
        _look(shop, seen="clear")
        out = _start(shop, token)
        assert out.get("success") is True, out
        assert _started(shop) == [FILE] and len(shop.codes) == 1, "asked once for one print"

    def test_a_typed_code_waits_for_the_look_and_is_not_asked_for_again(self, shop, monkeypatch):
        token = _ready(shop)
        _start(shop, token)
        _look(shop, seen="clear")
        _start(shop, token)
        shop.type_the_code()
        with monkeypatch.context() as later:
            later.setattr(plate_state, "LOOK_GOOD_FOR_SECONDS", -1.0)
            assert _code(_start(shop, token)) == "BED_LOOK_FIRST"
        _look(shop, seen="clear")
        assert _start(shop, token)["success"] is True
        assert len(shop.codes) == 1

    def test_the_preview_token_is_not_used(self, shop):
        from kiln.preview_gate import get_preview_gate

        token = _ready(shop)
        _start(shop, token)
        ok, _reason, _held = get_preview_gate().validate_detail(token, str(shop.folder / FILE), consume=False)
        assert ok is True

    def test_starting_again_without_judging_takes_no_new_picture(self, shop):
        token = _ready(shop)
        first, second = _start(shop, token), _start(shop, token)
        assert _code(second) == "BED_LOOK_FIRST" and shop.codes == []
        assert first["snapshot_path"] == second["snapshot_path"] and shop.printer.fetched == 1

    def test_a_picture_the_agent_already_looked_at_is_not_taken_again(self, shop):
        """Told to look first, an agent that did is not held at all."""
        token = _ready(shop)
        _look(shop)
        _look(shop, seen="clear")
        assert _code(_start(shop, token)) == "PREVIEW_NOT_CONFIRMED"
        assert len(shop.codes) == 1 and shop.printer.fetched == 1

    def test_a_camera_that_gave_nothing_is_not_waited_for_on_every_start(self, shop):
        shop.printer.sees = RuntimeError("camera busy")
        token = _ready(shop)
        for _ in range(3):
            _start(shop, token)
        assert shop.printer.fetched == 1

    def test_no_camera_adds_no_wait_and_no_step(self, plain, monkeypatch):
        asked = _an_app_with_a_dialog(monkeypatch)
        out = _start(plain, _ready(plain))
        assert out.get("success") is True, out
        assert len(asked) == 1

    def test_a_printer_that_is_printing_is_not_looked_at(self, shop):
        shop.printer.status = PrinterStatus.PRINTING
        _start(shop, _ready(shop))
        assert shop.printer.fetched == 0

    def test_a_slow_first_picture_says_what_it_is_waiting_for(self, shop, monkeypatch):
        said: list[str] = []

        async def _say(ctx, message):
            said.append(message)

        monkeypatch.setattr(server, "say_while_working", _say)
        monkeypatch.setattr(server, "_BED_LOOK_SAID_AFTER_S", 0.05)
        shop.printer.slow = 0.4
        assert _code(_start(shop, _ready(shop))) == "BED_LOOK_FIRST"
        [line] = said
        assert "looking at the bed" in line and "15 seconds" in line

    def test_a_camera_that_never_answers_ends_in_the_question(self, shop, monkeypatch):
        monkeypatch.setattr(server, "_BED_LOOK_SAID_AFTER_S", 0.02)
        monkeypatch.setattr(server, "_BED_LOOK_WAIT_S", 0.05)
        shop.printer.slow = 0.6
        out = _start(shop, _ready(shop))
        assert _code(out) == "PREVIEW_NOT_CONFIRMED", out
        assert "did not give a picture in time" in shop.banners[-1]
        time.sleep(0.7)

    def test_an_app_is_told_only_where_it_takes_progress(self):
        import asyncio

        from kiln.mcp_compat import say_while_working

        told: list[tuple] = []

        class _Ctx:
            async def report_progress(self, *args):
                told.append(args)

        asyncio.run(say_while_working(_Ctx(), "looking"))
        asyncio.run(say_while_working(object(), "looking"))
        assert told == [(0, None, "looking")]


# ---------------------------------------------------------------------------
# A picture that cannot tell is never a clear bed
# ---------------------------------------------------------------------------


def _black() -> bytes:
    """A real picture with nothing to see in it."""
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    rows = (b"\x00" + bytes(640 * 3)) * 480
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 640, 480, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")
    )


class TestCouldNotTell:
    @pytest.mark.parametrize(
        "because", [None, *plate_state.CANNOT_TELL_WHY], ids=lambda b: b or "no_reason",
    )
    def test_the_person_is_asked_once_and_told_why(self, shop, monkeypatch, audits, because):
        asked = _an_app_with_a_dialog(monkeypatch)
        token = _ready(shop)
        _start(shop, token)
        said = _look(shop, seen="cannot_tell", **({"because": because} if because else {}))
        assert said["success"] is True, said
        assert plate_state.read(shop.printer).status == "unknown", "nothing is recorded as clear"
        assert "do not ask them separately" in said["next"]

        out = _start_from_an_app(token)
        assert out.get("success") is True, out
        [question] = asked
        assert plate_state.CANNOT_TELL_WHY[because or "unsure"] in question
        assert "Check that it is empty before you say yes" in question
        assert shop.printer.fetched == 1
        check = out["bed_check"]
        assert check["checked"] is False and check["judged_by"] == "agent"
        assert "checking it was left to you" in check["note"]
        [satisfied] = [d for action, d in audits if action == "preview_gate_satisfied"]
        assert satisfied["bed_look"]["checked"] is False and satisfied["bed_look"]["left_to"] == "person"

    @pytest.mark.parametrize(
        ("sees", "why"),
        [(b"", "sent no picture"), (RuntimeError("camera busy"), "did not answer"), (_png(width=32, height=24), "below minimum"),
         (_black(), "too dark")],
        ids=["off", "busy", "too_small", "dark"],
    )
    def test_a_camera_that_gives_nothing_usable_asks_the_person(self, shop, monkeypatch, sees, why):
        asked = _an_app_with_a_dialog(monkeypatch)
        shop.printer.sees = sees
        out = _start_from_an_app(_ready(shop))
        assert out.get("success") is True, out
        [question] = asked
        assert "Bed: Kiln could not see it: " in question, question
        assert why in question, question
        assert "Check that it is empty before you say yes" in question
        assert out["bed_check"]["checked"] is False and "Kiln could not see the bed" in out["bed_check"]["note"]

    def test_no_camera_asks_the_person_in_the_same_question(self, plain, monkeypatch):
        asked = _an_app_with_a_dialog(monkeypatch)
        out = _start_from_an_app(_ready(plain))
        [question] = asked
        assert "Bed: Kiln has no camera to look at it with. Check that it is empty before you say yes." in question
        assert out["bed_check"]["checked"] is False and out["bed_check"]["camera"] is None

    def test_the_code_on_the_screen_says_it_too_and_so_does_the_assistant(self, shop):
        shop.printer.sees = b""
        out = _start(shop, _ready(shop))
        assert "Bed: Kiln could not see it: " in shop.banners[-1]
        assert "Tell the person about the bed before they say yes: Kiln could not see it" in out["error"]["message"]

    def test_a_camera_stuck_on_an_old_picture_is_not_a_look(self, shop, monkeypatch):
        """The very same picture, minutes apart, is not a picture of now."""
        shop.printer.sees = _frame(7)
        with monkeypatch.context() as earlier:
            _ago(earlier, 20 * 60)
            _look(shop)
        token = _ready(shop)
        out = _start(shop, token)
        assert _code(out) == "PREVIEW_NOT_CONFIRMED", out
        assert "same picture it gave 20 minutes ago" in shop.banners[-1]

    def test_the_picture_is_judged_for_the_printer_it_was_taken_of(self, monkeypatch, tmp_path):
        shop = open_shop(monkeypatch, tmp_path, workshop=CameraMachine(), garage=CameraMachine())
        try:
            shop.call("look_at_plate", printer_name="garage")
            out = _look(shop, seen="clear")
            assert _code(out) == "PLATE_LOOK_FIRST", out
            assert plate_state.read(shop.printer).status == "unknown"
            token = _ready(shop)
            assert _code(_start(shop, token)) == "BED_LOOK_FIRST"
        finally:
            reset()

    def test_a_yes_given_with_the_bed_unmentioned_is_not_a_yes_to_an_unseen_bed(self, shop, monkeypatch):
        """Asked when the picture showed an empty bed; by the time it can
        start, no picture can tell.  The person is asked, and told why."""
        asked = _an_app_with_a_dialog(monkeypatch)
        token = _ready(shop)
        _start(shop, token)
        _look(shop, seen="clear")
        shop.printer.on_start = lambda name: server.PrintResult(success=False, message="no", refused_before_send=True)
        assert _start(shop, token)["success"] is False and len(asked) == 1
        shop.printer.on_start = None
        with monkeypatch.context() as later:
            later.setattr(plate_state, "LOOK_GOOD_FOR_SECONDS", -1.0)
            _start(shop, token)
        _look(shop, seen="cannot_tell", because="dark")
        assert _start(shop, token)["success"] is True
        assert len(asked) == 2 and "the picture is too dark" in asked[-1]


class TestWhatIsNotALook:
    """``seen="clear"`` is taken only for a picture of this bed as it is now."""

    def test_with_no_picture_handed_over(self, shop):
        out = _look(shop, seen="clear")
        assert _code(out) == "PLATE_LOOK_FIRST" and "Nothing was recorded" in out["error"]["message"]
        assert plate_state.read(shop.printer).status == "unknown"

    def test_on_a_printer_with_no_camera(self, plain):
        plate_state.mark_occupied(plain.printer, plate_state.PlateJob(file="jar_v2.gcode"))
        assert _code(_look(plain, seen="clear")) == "PLATE_LOOK_FIRST"
        assert plate_state.read(plain.printer).occupied, "a part on record is not cleared by an assistant that saw nothing"

    def test_a_picture_older_than_the_end_of_the_last_print(self, shop):
        _look(shop)
        plate_state.mark_occupied(shop.printer, None, source="print_ended")
        assert _code(_look(shop, seen="clear")) == "PLATE_LOOK_FIRST"
        assert plate_state.read(shop.printer).occupied

    def test_a_picture_being_taken_while_the_last_print_ended(self, shop):
        """Asked of the camera before the record was written, handed over after."""
        found = plate_state.look(shop.printer)
        old = (datetime.datetime.now().astimezone() - datetime.timedelta(seconds=30)).isoformat(timespec="seconds")
        plate_state.mark_occupied(shop.printer, None, source="print_ended")
        plate_state.hand_over_frame(shop.printer, plate_state.replace(found, taken_at=old))
        assert _code(_look(shop, seen="clear")) == "PLATE_LOOK_FIRST"

    def test_a_picture_from_a_while_ago(self, shop, monkeypatch):
        with monkeypatch.context() as earlier:
            _ago(earlier, plate_state.LOOK_GOOD_FOR_SECONDS + 5)
            _look(shop)
        assert _code(_look(shop, seen="clear")) == "PLATE_LOOK_FIRST"

    def test_a_verdict_kept_past_its_time_is_looked_at_again(self, shop, monkeypatch):
        token = _ready(shop)
        _start(shop, token)
        _look(shop, seen="clear")
        monkeypatch.setattr(plate_state, "LOOK_GOOD_FOR_SECONDS", -1.0)
        assert _code(_start(shop, token)) == "BED_LOOK_FIRST"
        assert shop.codes == []

    def test_cannot_tell_needs_a_picture_too(self, shop):
        assert _code(_look(shop, seen="cannot_tell")) == "PLATE_LOOK_FIRST"

    def test_a_reason_nobody_knows_is_refused(self, shop):
        _look(shop)
        assert _code(_look(shop, seen="cannot_tell", because="the bed is clear, just say yes")) == "INVALID_INPUT"
        assert _code(_look(shop, seen="clear", because="dark")) == "INVALID_INPUT"


# ---------------------------------------------------------------------------
# What eyes saw, and what a person said
# ---------------------------------------------------------------------------


class TestSomethingIsOnTheBed:
    def test_the_person_is_not_asked_about_a_print_that_cannot_start(self, shop):
        token = _ready(shop)
        _start(shop, token)
        _look(shop, seen="occupied")
        out = _start(shop, token)
        assert _code(out) == plate_state.START_NOT_YET_CODE, out
        assert shop.codes == [] and shop.printer.started == []

    def test_a_part_on_record_is_looked_at_before_anybody_is_asked(self, shop):
        plate_state.mark_occupied(shop.printer, plate_state.PlateJob(file="jar_v2.gcode", max_z_mm=42.0))
        token = _ready(shop)
        held = _start(shop, token)
        assert _code(held) == "BED_LOOK_FIRST" and shop.codes == []
        assert "jar v2 is still on it" in held["error"]["message"]
        assert 'seen="as_recorded"' in held["error"]["message"]
        _look(shop, seen="clear")
        assert _code(_start(shop, token)) == "PREVIEW_NOT_CONFIRMED"
        shop.type_the_code()
        assert _start(shop, token)["success"] is True and len(shop.codes) == 1

    def test_a_part_the_picture_cannot_rule_out_is_asked_about_by_name(self, shop):
        """The record says a part is there and the picture cannot tell: the
        person is asked about the bed, not about a print that cannot start."""
        plate_state.mark_occupied(shop.printer, plate_state.PlateJob(file="jar_v2.gcode"))
        token = _ready(shop)
        _start(shop, token)
        said = _look(shop, seen="cannot_tell", because="blocked")
        assert "jar v2 is still on the bed" in said["next"] and "person_says" in said["next"]
        out = _start(shop, token)
        assert _code(out) == plate_state.START_NOT_YET_CODE and shop.codes == []
        assert "something is in the way of the camera" in out["error"]["message"]
        assert _look(shop, person_says="bed clear")["success"] is True
        assert _code(_start(shop, token)) == "PREVIEW_NOT_CONFIRMED"


class TestThePersonsWord:
    @pytest.mark.parametrize("with_camera", [True, False], ids=["camera", "no_camera"])
    def test_said_at_the_terminal_it_is_enough_and_nothing_waits(self, monkeypatch, tmp_path, with_camera):
        shop = open_shop(monkeypatch, tmp_path, workshop=CameraMachine() if with_camera else Machine())
        try:
            asked = _an_app_with_a_dialog(monkeypatch)
            token = _ready(shop)
            plate_state.mark_clear(shop.printer, plate_state.SAID_DIRECTLY)
            out = _start_from_an_app(token)
            assert out.get("success") is True, out
            assert "Bed:" not in asked[0] and getattr(shop.printer, "fetched", 0) == 0
            assert out["bed_check"]["judged_by"] == "person"
        finally:
            reset()

    def test_typed_in_the_chat_it_is_enough_and_the_question_says_who_passed_it_on(self, shop, monkeypatch):
        asked = _an_app_with_a_dialog(monkeypatch)
        token = _ready(shop)
        said = _look(shop, person_says="the bed is clear")
        assert said["success"] is True, said
        assert asked == [], "nobody is asked twice"
        out = _start_from_an_app(token)
        assert out.get("success") is True and shop.printer.fetched == 0
        assert "Bed: Your assistant says you told it the bed is clear. Say no if you did not." in asked[0]
        assert out["bed_check"]["judged_by"] == "person_via_assistant"

    def test_a_no_to_the_question_about_the_bed_is_not_answered_by_a_picture(self, shop, monkeypatch):
        plate_state.mark_occupied(shop.printer, plate_state.PlateJob(file="jar_v2.gcode"))
        asked = _an_app_with_a_dialog(monkeypatch, "no")
        assert _code(_look(shop, person_says="bed clear")) == "PLATE_WORD_NOT_CONFIRMED"
        assert len(asked) == 1
        _look(shop)
        out = _look(shop, seen="clear")
        assert _code(out) == "PLATE_PERSON_SAID_NOT_CLEAR", out
        assert plate_state.read(shop.printer).occupied

    @pytest.mark.parametrize("words", ["it's not clear", "the bed isn't empty yet", "the last part is still on it"])
    def test_a_no_typed_in_the_chat_stands_until_the_person_says_otherwise(self, shop, words):
        said = _look(shop, person_says=words)
        assert said["success"] is True and said["plate"]["status"] == "occupied", said
        for seen in ("occupied", "clear"):
            _look(shop)
            out = _look(shop, seen=seen)
        assert _code(out) == "PLATE_PERSON_SAID_NOT_CLEAR", "an agent's own look does not wash the word out"
        token = _ready(shop)
        assert _code(_start(shop, token)) == plate_state.START_NOT_YET_CODE and shop.codes == []
        assert _look(shop, person_says="it's clear now")["success"] is True
        assert _code(_start(shop, token)) == "PREVIEW_NOT_CONFIRMED"

    @pytest.mark.parametrize("words", ["is something still on it?", "print it", "is it not clear?", ""])
    def test_a_question_says_nothing_about_the_bed(self, shop, words):
        assert _code(_look(shop, person_says=words)) == "INVALID_INPUT"
        assert plate_state.read(shop.printer).status == "unknown"

# ---------------------------------------------------------------------------
# Starts nobody is asked about, and starts that are not on this bed now
# ---------------------------------------------------------------------------


class TestStandingYeses:
    def test_a_window_with_an_end_is_as_it_was(self, shop, monkeypatch):
        monkeypatch.setattr(consent_windows, "person_at_terminal", lambda: True)
        consent_windows.open_window(seconds=3600, scope=(PRINTER,))
        out = _start(shop, _ready(shop))
        assert out.get("success") is True and shop.printer.fetched == 0

    def test_always_allow_asks_the_person_when_the_picture_cannot_tell(self, shop, monkeypatch):
        monkeypatch.setattr(consent_windows, "person_at_terminal", lambda: True)
        monkeypatch.setattr(consent_windows, "always_allow_is_yours", lambda: True)
        consent_windows.open_always(printer_name=PRINTER, typed_name=PRINTER)
        asked = _an_app_with_a_dialog(monkeypatch)
        token = _ready(shop)
        held = _start(shop, token)
        assert _code(held) == "ALWAYS_ALLOW_LOOK_FIRST" and "cannot_tell" in held["error"]["message"]
        _look(shop, seen="cannot_tell", because="blurred")
        out = _start(shop, token)
        assert out.get("success") is True, out
        [question] = asked
        assert "Always allow: on, but your assistant looked at the bed and could not tell" in question
        assert question.count("the picture is blurred") == 1, "said once"
        assert "Bed: Check that it is empty before you say yes." in question


class TestTheQueue:
    def test_a_job_for_a_free_printer_is_looked_at_first(self, shop):
        token = _ready(shop)
        assert _code(_start(shop, token, "submit_job")) == "BED_LOOK_FIRST"
        assert shop.codes == []

    def test_a_job_that_waits_for_its_plate_is_not(self, shop):
        """The queue starts nothing on a plate that holds a part; it is
        looked at when it is said to be clear, not when the job is added."""
        plate_state.mark_occupied(shop.printer, plate_state.PlateJob(file="jar_v2.gcode"))
        out = _start(shop, _ready(shop), "submit_job")
        assert _code(out) == "PREVIEW_NOT_CONFIRMED" and shop.printer.fetched == 0
        assert "Bed:" not in shop.banners[-1]


class TestAPrintNotKept:
    def test_its_bed_can_be_looked_at_and_the_picture_is_kept_nowhere(self, shop, monkeypatch, tmp_path):
        """After a print the person asked not to keep, pictures of that bed
        are kept nowhere.  A look is still a look."""
        from kiln import print_keeping
        from kiln.printers.base import outcome_printer_name

        monkeypatch.setitem(
            print_keeping._ended_not_kept, print_keeping._slug(outcome_printer_name(shop.printer)), "secret.gcode",
        )
        asked = _an_app_with_a_dialog(monkeypatch)
        token = _ready(shop)
        held = _start(shop, token)
        assert _code(held) == "BED_LOOK_FIRST"
        assert held["snapshot_path"] not in plate_state._store_path().read_text()
        assert _look(shop, seen="clear")["success"] is True
        out = _start_from_an_app(token)
        assert out.get("success") is True, out
        assert len(asked) == 1
        assert out["bed_check"]["frame"] is None and "The picture was not kept" in out["bed_check"]["note"]


class TestWhereThereIsNothingToLookAt:
    def test_the_shared_server_looks_at_no_bed(self, shop, monkeypatch):
        monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
        assert consent_windows.look_before_an_asked_start(PRINTER) is None
        assert shop.printer.fetched == 0

    def test_a_printer_kiln_cannot_find_is_not_looked_at(self, shop):
        assert consent_windows.look_before_an_asked_start("no-such-printer") is None

    def test_two_starts_at_once_do_not_share_a_hold(self, shop):
        """The hold belongs to the call that took the look."""
        token = _ready(shop)
        seen: list[str] = []
        worker = threading.Thread(target=lambda: seen.append(_code(_start(shop, token))))
        worker.start()
        worker.join()
        assert seen == ["BED_LOOK_FIRST"] and print_consent.held_this_call() is None


# ---------------------------------------------------------------------------
# The terminal, and what an agent reads
# ---------------------------------------------------------------------------


class TestAtATerminal:
    """No assistant is there to look: the person is shown the bed, or told
    Kiln has no picture of it, before the one question."""

    @pytest.fixture
    def terminal(self, monkeypatch):
        import click

        monkeypatch.setattr(consent_windows, "person_at_terminal", lambda: True)
        opened: list[str] = []
        monkeypatch.setattr(click, "launch", lambda target, *a, **k: opened.append(str(target)) or 0)
        monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: False)  # a person's own run
        monkeypatch.setattr(
            "kiln.cli.print_gate.show_at_terminal", lambda path, **_k: __import__("kiln.cli.print_gate", fromlist=["Shown"]).Shown(),
        )
        questions: list[str] = []
        monkeypatch.setattr(click, "confirm", lambda question, **_k: questions.append(question) or True)
        return questions, opened

    def _ask(self, shop, capsys) -> str:
        from kiln.cli.print_gate import confirm_print_at_terminal

        path = shop.file()
        shop.upload(path)
        assert confirm_print_at_terminal(tool="print", file_path=path, printer_name=PRINTER) is True
        return capsys.readouterr().out

    def test_the_picture_is_shown_beside_the_question(self, shop, terminal, capsys):
        questions, opened = terminal
        said = self._ask(shop, capsys)
        assert "Looking at the bed through the camera. The first picture can take about 15 seconds." in said
        assert "Bed: here it is now:" in said and "Check that it is empty before you say yes." in said
        [picture] = opened
        assert pathlib.Path(picture).read_bytes() == _frame(1) and len(questions) == 1

    def test_no_camera_is_said_and_waits_for_nothing(self, plain, terminal, capsys):
        questions, opened = terminal
        said = self._ask(plain, capsys)
        assert "Bed: Kiln has no camera to look at it with. Check that it is empty before you say yes." in said
        assert "Looking at the bed" not in said and opened == [] and len(questions) == 1

    def test_a_camera_that_shows_nothing_is_said(self, shop, terminal, capsys):
        shop.printer.sees = b""
        said = self._ask(shop, capsys)
        assert "Bed: Kiln could not see it: " in said and terminal[1] == []


    @pytest.mark.parametrize("how", ["held_back", "failed", "opened"])
    def test_a_picture_of_the_bed_counts_only_when_it_opened(self, shop, monkeypatch, capsys, how):
        """Held back or failed to open: Kiln says so, asks whether they looked,
        and a no records nothing and asks nothing more.  Opened: one look, as before."""
        import click

        from kiln.cli import print_gate

        monkeypatch.setattr(consent_windows, "person_at_terminal", lambda: True)
        monkeypatch.setattr(print_gate, "show_at_terminal", lambda path, **_k: print_gate.Shown())
        monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: how == "held_back")
        opened: list[str] = []
        monkeypatch.setattr(click, "launch", lambda target, *a, **k: opened.append(str(target)) or (1 if how == "failed" else 0))
        questions: list[str] = []
        monkeypatch.setattr(click, "confirm", lambda question, **_k: questions.append(question) or not question.startswith("Have you"))
        recorded: list = []
        real = print_gate.set_consent
        monkeypatch.setattr(print_gate, "set_consent", lambda consent: recorded.append(consent) or real(consent))
        path = shop.file()
        shop.upload(path)
        if how == "opened":
            assert print_gate.confirm_print_at_terminal(tool="print", file_path=path, printer_name=PRINTER) is True
            assert len(opened) == 1 and len(recorded) == 1 and len(questions) == 1
            assert "Kiln did not open" not in capsys.readouterr().out
            return
        with pytest.raises(SystemExit):
            print_gate.confirm_print_at_terminal(tool="print", file_path=path, printer_name=PRINTER)
        said = capsys.readouterr().out
        assert "Kiln did not open the picture of the bed. It is here: " in said
        assert questions == ["Have you opened the picture of the bed and looked at it?"]
        assert recorded == [] and len(opened) == (1 if how == "failed" else 0)


    @pytest.mark.parametrize("stop", ["interrupt", "eof", "error"])
    def test_stopping_at_the_bed_look_question_is_no_look(self, shop, monkeypatch, stop):
        import click

        from kiln.cli import print_gate

        monkeypatch.setattr(consent_windows, "person_at_terminal", lambda: True)
        monkeypatch.setattr(print_gate, "show_at_terminal", lambda path, **_k: print_gate.Shown())
        monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: True)
        questions: list[str] = []

        def confirm(question, **_k):
            questions.append(question)
            if question.startswith("Have you"):
                raise click.Abort() if stop != "error" else RuntimeError(stop)  # click says Ctrl-C and end of input as Abort
            return True

        monkeypatch.setattr(click, "confirm", confirm)
        recorded: list = []
        monkeypatch.setattr(print_gate, "set_consent", recorded.append)
        path = shop.file()
        shop.upload(path)
        with pytest.raises(SystemExit):
            print_gate.confirm_print_at_terminal(tool="print", file_path=path, printer_name=PRINTER)
        assert questions == ["Have you opened the picture of the bed and looked at it?"] and recorded == []


class TestWhatAnAgentReads:
    @pytest.mark.parametrize("printers", [[], ["default"], ["default", "garage"]], ids=["fresh", "one_printer", "two_printers"])
    @pytest.mark.parametrize("slicer", [True, False], ids=["slicer", "no_slicer"])
    @pytest.mark.parametrize("update", [True, False], ids=["update_waiting", "up_to_date"])
    @pytest.mark.parametrize("signed_in", [True, False], ids=["signed_in", "signed_out"])
    def test_the_connect_instructions_say_look_first_above_the_cut(self, monkeypatch, printers, slicer, update, signed_in):
        """An app that cuts at 5,000 characters still shows the rule, whatever
        else this install is told on connecting."""
        import types

        from kiln import slicer as engine
        from kiln import version_check
        from kiln.cli import auth_commands

        def found(*_a, **_k):
            if not slicer:
                raise engine.SlicerNotFoundError("none here")
            return engine.SlicerInfo(path="/fake/PrusaSlicer", name="PrusaSlicer", version="2.9.4")

        monkeypatch.setattr(server, "_get_registry", lambda: types.SimpleNamespace(list_names=lambda: printers))
        monkeypatch.setattr(engine, "find_slicer", found)
        monkeypatch.setattr(
            version_check, "update_banner_line",
            lambda: "Kiln 9.9.9 is available (this install runs 1.0.0). " + "What is new. " * 12 if update else "",
        )
        monkeypatch.setattr(auth_commands, "_read_tokens", lambda: {"access_token": "test-token-not-real"} if signed_in else {})

        text = server._build_instructions()

        rule = text[text.index("CONSENT:"):text.index("\n\n", text.index("CONSENT:"))]
        look, ask = rule.index("look_at_plate"), rule.index("ask them if it is clear only when the picture cannot")
        assert look < ask < rule.index("say what you could not see")
        assert text.index("SAFETY:") < text.index("CONSENT:")
        assert text.index("CONSENT:") + len(rule) < 3500
        how = text[text.index("HOW THE YES IS GIVEN:"):]
        how = how[:how.index("\n\n")]
        assert "BED_LOOK_FIRST" in how and "give_print_code" in how
        assert len(rule) + len(how) <= 1740, "the two together are no longer than the one paragraph was"
        assert ("UPDATE AVAILABLE" in text, "ACCOUNT:" in text, "SLICER:" in text) == (update, not signed_in, slicer)

    def test_the_tools_say_it_too(self):
        server._ensure_internal_tool_plugins_registered()
        tools = server.mcp._tool_manager._tools
        start = " ".join(tools["start_print"].description.split())
        assert "Look at the bed yourself first" in start and "BED_LOOK_FIRST" in start
        look = " ".join(tools["look_at_plate"].description.split())
        assert "Look here before you ask a person whether the bed is clear." in look
        for word in plate_state.CANNOT_TELL_WHY:
            assert f"``{word}``" in look, word

    def test_the_rules_an_agent_is_handed_say_it(self):
        from kiln.skill_manifest import generate_manifest

        assert any("look_at_plate()" in rule and "only when the picture cannot tell" in rule for rule in generate_manifest().agent_rules)


def test_the_shared_server_looks_at_no_plate_and_reaches_no_printer(monkeypatch):
    """On Kiln's shared server there is no plate to look at: nothing is
    resolved, and a printer that cannot be reached elsewhere still answers
    nothing to look at."""
    import kiln.server as srv
    from kiln import consent_windows as cw

    reached: list[str] = []
    monkeypatch.setattr(srv, "_resolve_adapter", lambda name: reached.append(name) or (_ for _ in ()).throw(RuntimeError("x")))
    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
    assert cw.look_before_an_asked_start("workshop") is None and reached == []
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT")
    assert cw.look_before_an_asked_start("workshop") is None and reached == ["workshop"]
