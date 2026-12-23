"""A printer whose code says only that its last print was canceled is ready, not faulted.

The state is what the printer is, the reports say the print was canceled, no
fault is announced, and the next print is not held for it.  A real fault, alone
or beside the cancel, still reads as a fault.  The printer here is the real
Bambu adapter fed reports; its cancel codes are the ones in Kiln's own table.
"""

from __future__ import annotations

import itertools
import json

import pytest

from kiln import server
from kiln.cli.output import format_status
from kiln.plain_words import technical_words
from kiln.print_start_verdict import FAILED, STARTED, resolve_print_start
from kiln.print_watchdog import PRINT_ERROR_PERSIST_S, PrintWatchdog
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import (
    CANCEL_STILL_SHOWN_NOTE,
    FAULTS_UNREAD_NOTE,
    PRINT_CANCELED_NOTE,
    PrinterStatus,
    ending_on_evidence,
    fault_banner,
)
from tests.test_a_print_report_says_what_the_print_takes import _tool, clock, printer  # noqa: F401 -- fixtures

# ruff: noqa: F811 -- the fixtures are taken by name

CANCELED = 0x0300_400C
UNREADABLE = ["not a list", [{"attr": "50337792", "code": "65539"}], ["03001800"]]
ALSO_CANCELED = 0x0500_400E
Z_HOMING_FAILED = 0x0300_4000
#: Health entries: one that stops the printer, and one below that.
STOPS_IT = {"attr": 0x0300_1800, "code": 0x0001_0003}
HELD = dict(state="FAILED", percent=0, left=0, layer=0, layers=150, name="B", print_error=CANCELED, hms=[])
SERIOUS = {"attr": 0x0700_2100, "code": 0x0002_0002}


def _cancel(printer, *, state: str = "FAILED", code: int = CANCELED, hms=()):
    printer.says("RUNNING", 0, 109, 0, layers=150, name="B")
    printer.says(state, 0, 0, 0, layers=150, name="B", print_error=code, hms=list(hms))
    return printer.get_state()


@pytest.mark.parametrize("code", [CANCELED, ALSO_CANCELED])
@pytest.mark.parametrize("state", ["FAILED", "IDLE"])
def test_the_printer_reads_ready_and_the_print_canceled(printer, state, code):
    reading = _cancel(printer, state=state, code=code)
    assert reading.state is PrinterStatus.IDLE and reading.effective_state is PrinterStatus.IDLE
    assert reading.print_error is None and reading.fault_note is None and reading.faults is None
    assert reading.to_dict()["cancel_note"] == PRINT_CANCELED_NOTE and "cancel_code" not in reading.to_dict()
    assert fault_banner(reading) is None and fault_banner(reading.to_dict()) is None
    assert ending_on_evidence(reading, printer.get_job()) == "cancelled"


def test_the_reports_say_canceled_and_no_error(printer):
    _cancel(printer)
    said = _tool("monitor_print", printer_name="shelf", include_snapshot=False)
    said = said if isinstance(said, str) else json.dumps(said, ensure_ascii=False)
    assert PRINT_CANCELED_NOTE in said and "Errors: None" in said
    assert "FAULT" not in said and "0300-400C" not in said and "Check printer" not in said
    for detail in ("lite", "full"):
        status = _tool("printer_status", printer_name="shelf", detail=detail)
        assert status["printer"]["state"] == "idle" and status["printer"]["cancel_note"] == PRINT_CANCELED_NOTE
        assert "fault_warning" not in status
    shown = " ".join(format_status(printer.get_state().to_dict(), {}).replace("│", " ").split())
    assert "last print was canceled" in shown and "Fault" not in shown


def test_the_next_print_is_not_held(printer):
    _cancel(printer)
    checks = {c["name"]: c["passed"] for c in _tool("preflight_check", printer_name="shelf")["checks"]}
    assert checks["printer_idle"] and checks["no_errors"]
    assert "shelf" in server._get_registry().get_idle_printers(), "the queue offers it work"


def test_nothing_is_announced_as_a_fault(printer):
    announced = []
    printer._notice_fault = lambda code, name: announced.append(code)
    _cancel(printer)
    assert announced == []
    printer.says("IDLE", 0, 0, 0, print_error=Z_HOMING_FAILED)
    assert announced == [Z_HOMING_FAILED]


def test_the_code_can_still_be_cleared_from_kiln(printer, monkeypatch):
    _cancel(printer)
    sent = []
    monkeypatch.setattr(printer, "_publish_command", lambda payload, **_k: sent.append(payload))
    answer = _tool("clear_printer_error", printer_name="shelf")
    assert answer["success"] and sent[0]["print"]["print_error"] == CANCELED
    assert answer["cleared"] is False, "the printer still holds it"
    # Only a notice was showing: the answer says so, in no words for a fault.
    assert "not a fault" in answer["message"] and "does not hold the next print" in answer["message"]
    assert "power-cycle" not in answer["message"] and "bed levelling" not in answer["message"]
    assert technical_words(answer["message"]) == []


def test_clearing_a_real_fault_keeps_the_printers_own_answer(printer, monkeypatch):
    _cancel(printer, code=Z_HOMING_FAILED)
    monkeypatch.setattr(printer, "_publish_command", lambda payload, **_k: None)
    answer = _tool("clear_printer_error", printer_name="shelf")
    assert answer["success"] and "not a fault" not in answer["message"]


class TestARealFaultStaysAFault:
    def test_a_fault_code_of_its_own(self, printer):
        reading = _cancel(printer, code=Z_HOMING_FAILED)
        assert reading.state is PrinterStatus.ERROR and reading.fault_note
        assert "cancel_note" not in reading.to_dict()
        assert fault_banner(reading)["needs_person"]

    def test_one_that_stops_the_printer_beside_the_cancel(self, printer):
        announced = []
        printer._notice_fault = lambda code, name: announced.append(code)
        reading = _cancel(printer, hms=[STOPS_IT])
        assert reading.state is PrinterStatus.ERROR and reading.fault_note and reading.print_error == CANCELED
        assert "0300-1800-0001-0003" in fault_banner(reading)["codes"]
        assert announced == [CANCELED]
        checks = {c["name"]: c["passed"] for c in _tool("preflight_check", printer_name="shelf")["checks"]}
        assert not checks["no_errors"]

    def test_a_lesser_one_beside_the_cancel_is_still_shown(self, printer):
        beside = _cancel(printer, hms=[SERIOUS])
        printer.says("IDLE", 0, 0, 0, print_error=0, hms=[SERIOUS])
        alone = printer.get_state()
        assert beside.faults == alone.faults and beside.faults
        assert beside.state is alone.state is PrinterStatus.IDLE
        assert fault_banner(beside)["codes"] == fault_banner(alone)["codes"]

    @pytest.mark.parametrize("state", ["IDLE", "FINISH", "FAILED"])
    def test_a_ready_word_does_not_hide_one_that_stops_the_printer(self, printer, state):
        reading = _cancel(printer, state=state, hms=[STOPS_IT])
        assert reading.state is PrinterStatus.ERROR and reading.print_error == CANCELED
        assert "0300-1800-0001-0003" in fault_banner(reading)["codes"]
        checks = {c["name"]: c["passed"] for c in _tool("preflight_check", printer_name="shelf")["checks"]}
        assert not checks["no_errors"] and not checks["printer_idle"]
        assert "shelf" not in server._get_registry().get_idle_printers()

    @pytest.mark.parametrize("state", ["IDLE", "FINISH", "FAILED"])
    @pytest.mark.parametrize("hms", UNREADABLE)
    def test_a_list_of_faults_kiln_cannot_read_is_not_taken_as_none(self, printer, state, hms):
        printer.says("RUNNING", 0, 109, 0, layers=150, name="B")
        printer.says(state, 0, 0, 0, layers=150, name="B", print_error=CANCELED, hms=hms)
        reading = printer.get_state()
        assert reading.state is PrinterStatus.ERROR
        assert "could not read the printer's list of faults" in reading.fault_note and "screen" in reading.fault_note
        assert BambuAdapter._tool_slot_start_hold(dict(printer._last_status)) is not None


def _watch(printer, seconds: float = 60.0):
    """What the real watchdog raises over *seconds* of polling every 2 s, and the stops it sent."""
    stops, now = [], [1000.0]
    printer.emergency_stop = lambda: stops.append(now[0]) or True
    watchdog = PrintWatchdog(printer, time_fn=lambda: now[0])
    raised = []
    for _ in range(int(seconds / 2)):
        if (flag := watchdog.step()) is not None:
            raised.append(flag.rule)
            break
        now[0] += 2.0
    assert seconds > PRINT_ERROR_PERSIST_S
    return raised, stops


class TestTheCodeStillShowingOnTheNextPrint:
    @pytest.mark.parametrize(("state", "doing"), [
        ("RUNNING", PrinterStatus.PRINTING), ("PAUSE", PrinterStatus.PAUSED), ("PREPARE", PrinterStatus.BUSY),
    ])
    def test_the_printer_is_what_its_own_word_says(self, printer, state, doing):
        printer.says(state, 30, 60, 40, layers=150, name="C", print_error=CANCELED, hms=[])
        reading = printer.get_state()
        assert reading.state is doing and reading.print_error is None and fault_banner(reading) is None
        assert reading.to_dict()["cancel_note"] == CANCEL_STILL_SHOWN_NOTE

    def test_the_report_carries_one_line_and_no_error(self, printer):
        printer.says("RUNNING", 30, 60, 40, layers=150, name="C", print_error=CANCELED, hms=[])
        said = _tool("monitor_print", printer_name="shelf", include_snapshot=False)
        said = said if isinstance(said, str) else json.dumps(said, ensure_ascii=False)
        assert "- Errors: None" in said or "Errors: None" in said
        assert said.count(CANCEL_STILL_SHOWN_NOTE) == 1 and "Check printer" not in said

    def test_the_watchdog_leaves_the_print_alone(self, printer):
        printer.says("RUNNING", 30, 60, 40, layers=150, name="C", print_error=CANCELED, hms=[])
        assert _watch(printer) == ([], [])

    def test_a_fault_beside_it_is_acted_on_as_before(self, printer):
        printer.says("RUNNING", 30, 60, 40, layers=150, name="C", print_error=CANCELED, hms=[STOPS_IT])
        reading = printer.get_state()
        assert reading.state is PrinterStatus.ERROR and reading.effective_state is PrinterStatus.PRINTING
        raised, stops = _watch(printer)
        assert raised == ["print_error"] and len(stops) == 1

    def test_a_start_is_not_called_failed_for_it(self, printer, monkeypatch):
        ticks = itertools.count(0.0, 0.01)
        monkeypatch.setattr("time.monotonic", lambda: next(ticks))
        monkeypatch.setattr("time.sleep", lambda _s: None)
        printer.says("RUNNING", 0, 60, 0, layers=150, name="C", print_error=CANCELED, hms=[])
        assert printer._wait_for_print_start(timeout=0.05, poll_interval=0.01)[0] == "running"
        printer.says("FAILED", 0, 0, 0, layers=150, name="C", print_error=Z_HOMING_FAILED, hms=[])
        assert printer._wait_for_print_start(timeout=0.05, poll_interval=0.01) == ("failed", Z_HOMING_FAILED)


    @pytest.mark.parametrize("hms", UNREADABLE)
    def test_a_list_of_faults_kiln_cannot_read_never_stops_a_running_print(self, printer, hms):
        printer.says("RUNNING", 30, 60, 40, layers=150, name="C", print_error=CANCELED, hms=hms)
        reading = printer.get_state()
        assert reading.state is PrinterStatus.PRINTING and reading.to_dict()["cancel_note"] == FAULTS_UNREAD_NOTE
        status = _tool("printer_status", printer_name="shelf", detail="lite")
        assert "could not read the printer's list of faults" in status["printer"]["cancel_note"]
        assert "fault_warning" not in status
        assert _watch(printer) == ([], [])

    def test_a_fault_kiln_can_read_in_that_list_still_stops_it(self, printer):
        printer.says("RUNNING", 30, 60, 40, layers=150, name="C", print_error=CANCELED, hms=["03001800", STOPS_IT])
        raised, stops = _watch(printer)
        assert raised == ["print_error"] and len(stops) == 1


class TestAStartWhileTheCodeStillShows:
    """The start is sent for real; what the printer reports after it is each case's."""

    def _start(self, printer, monkeypatch, *after):
        """``(result, verdict)`` of a start answered by the reports *after*, one a second, the last one standing."""
        ticks, reports = itertools.count(5000.0, 0.25), list(after)
        monkeypatch.setattr("time.monotonic", lambda: next(ticks))
        monkeypatch.setattr("time.sleep", lambda _s: reports and printer.says(**reports.pop(0)))
        monkeypatch.setattr(printer, "_publish_command", lambda payload, **_k: None)
        monkeypatch.setattr(BambuAdapter, "read_print_file", lambda self, file_name: None)
        monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", "/nowhere/pins.json")
        printer.says(**HELD)
        result = BambuAdapter._start_print_impl(printer, "C.gcode.3mf")
        return result, resolve_print_start(printer, result, sent_at=5000.0, file_name="C.gcode.3mf")

    @pytest.mark.parametrize("state", ["FAILED", "IDLE"])
    @pytest.mark.parametrize("reports", [0, 3], ids=["it never moves", "it says the same code again"])
    def test_one_that_did_not_take_is_never_accepted(self, printer, monkeypatch, state, reports):
        monkeypatch.setitem(HELD, "state", state)
        result, verdict = self._start(printer, monkeypatch, *[dict(HELD)] * reports)
        assert result.success is False and verdict.state == FAILED and not verdict.ok
        assert verdict.error["code"] == "START_NOT_CONFIRMED"
        assert "has not said it started" in verdict.message and "printer's screen" in verdict.message
        assert "accepted" not in verdict.message and "print it again" in verdict.message
        assert technical_words(verdict.message) == []

    def test_one_the_printer_takes_is_started(self, printer, monkeypatch):
        result, verdict = self._start(printer, monkeypatch, HELD, {**HELD, "state": "RUNNING"})
        assert result.success and "Printer confirmed running" in result.message and verdict.state == STARTED

    def test_a_new_code_is_the_answer(self, printer, monkeypatch):
        result, verdict = self._start(printer, monkeypatch, HELD, {**HELD, "print_error": Z_HOMING_FAILED})
        assert result.success is False and verdict.state == FAILED and "0300-4000" in verdict.message

    def test_nothing_sends_it_again_by_itself(self, printer, monkeypatch):
        told = []
        monkeypatch.setattr("kiln.print_signoff.note_start_step_ended", lambda **said: told.append(said))
        self._start(printer, monkeypatch)
        assert {"nothing_left": False, "unanswered": True} in told


def test_a_print_that_finished_is_not_called_canceled(printer):
    reading = _cancel(printer, state="FINISH")
    assert reading.state is PrinterStatus.IDLE and "cancel_note" not in reading.to_dict()
