"""A print canceled at the printer is recorded as canceled, and a fault is told what works.

A Bambu calls a canceled job failed and sends a code whose own sentence is
that the job was canceled.  Kiln records it as canceled, which counts neither
as a success nor as a failure, and never prints it again.  Where a fault was
showing as the print was canceled, who ended it cannot be told: that one is
unknown.  The last part holds the sentence beside a fault to the tools that
work for what the printer is doing.
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from typing import Any

import pytest

import kiln.server  # noqa: F401  (registers the tool plugins)
from kiln import auto_record_hook as hook
from kiln.printers.bambu import BambuAdapter
from kiln.printers.bambu_pauses import names_a_cancel, stopped_by_a_fault
from kiln.printers.base import (
    PrinterState,
    PrinterStatus,
    describe_fault_remedy,
    ending_on_evidence,
    fault_banner,
)

CANCELED = 0x0300_400C
Z_HOMING_FAILED = 0x0300_4000
SPAGHETTI = 0x0300_8003
#: Health entries: a sensor that stopped the printer, one that only advises, and an empty slot.
SENSOR = {"attr": 0x0300_1800, "code": 0x0001_0003}
ADVICE = {"attr": 0x0500_0100, "code": 0x0003_0007}
EMPTY_SLOT = {"attr": 0x0700_2100, "code": 0x0002_0002}


@pytest.fixture(autouse=True)
def _own_store(tmp_path, monkeypatch):
    import kiln.persistence as persistence

    monkeypatch.setenv("KILN_DB_PATH", str(tmp_path / "kiln.db"))
    monkeypatch.setattr(persistence, "_db", None)
    hook._HOOK_STATE = hook._HookState()
    yield
    hook._HOOK_STATE = hook._HookState()
    persistence._db = None


@pytest.fixture
def printer(monkeypatch) -> BambuAdapter:
    from kiln.registry import PrinterRegistry

    monkeypatch.setattr(BambuAdapter, "_ensure_mqtt", lambda self: None)
    adapter = BambuAdapter(host="192.0.2.20", access_code="00000000", serial="03900A000000000")
    PrinterRegistry().register("garage", adapter)
    return adapter


def _push(adapter: BambuAdapter, state: str, error: int = 0, hms: list[Any] | None = None) -> None:
    body = {
        "command": "push_status", "gcode_state": state, "subtask_name": "bracket", "gcode_file": "/sdcard/bracket.3mf",
        "print_error": error, "hms": hms or [], "layer_num": 12, "mc_percent": 40,
    }
    adapter._on_message(None, None, SimpleNamespace(payload=json.dumps({"print": body}).encode()))


def _row() -> dict[str, Any]:
    from kiln.persistence import get_db

    (row,) = get_db().list_print_outcomes(printer_name="garage", include_all=True)
    return row


class TestCanceledAtThePrintersOwnScreen:
    @pytest.mark.parametrize("hms", [[], [ADVICE], [EMPTY_SLOT]], ids=["nothing else", "advice", "an empty slot"])
    def test_it_is_recorded_as_canceled(self, printer, hms):
        _push(printer, "RUNNING", hms=hms)
        _push(printer, "FAILED", CANCELED, hms)
        row = _row()
        assert (row["outcome"], row["failure_mode"], row["print_error"]) == ("cancelled", None, CANCELED)

    def test_every_reader_of_the_ending_says_canceled(self, printer):
        _push(printer, "RUNNING")
        _push(printer, "FAILED", CANCELED)
        state = printer._build_state_from_cache(dict(printer._last_status), age=1.0)
        printer._get_cached_status = lambda: dict(printer._last_status)
        assert ending_on_evidence(state, printer.get_job()) == "cancelled"
        assert state.confirmed_state is PrinterStatus.IDLE, "the print is over"

    def test_it_counts_neither_as_a_success_nor_as_a_failure(self, printer):
        from kiln.failure_vocabulary import is_judged_ending
        from kiln.persistence import get_db

        _push(printer, "RUNNING")
        _push(printer, "FAILED", CANCELED)
        row = _row()
        assert not is_judged_ending(row["outcome"], row["failure_mode"], row["determined_by"])
        stats = get_db().get_printer_learning_insights("garage")
        assert stats["success_rate"] in (0, 0.0, None) and not stats.get("failure_breakdown")

    def test_a_start_already_on_record_is_settled_the_same_way(self, printer):
        for beside, word in ((False, "cancelled"), (True, "unknown")):
            hook.open_pending_outcome("garage", f"part-{word}.3mf")
            settled = hook.reconcile_pending_outcomes(
                printer_name="garage", gcode_state="failed", print_error_code=CANCELED,
                current_job_label=f"part-{word}", fault_beside=beside,
            )
            assert [r["outcome"] for r in settled] == [word]

    def test_a_queued_print_canceled_at_the_screen_is_not_printed_again(self, printer):
        from kiln.events import EventBus
        from kiln.queue import JobStatus, PrintQueue
        from kiln.registry import PrinterRegistry
        from kiln.scheduler import JobScheduler

        queue, registry = PrintQueue(), PrinterRegistry()
        registry.register("garage", printer)
        scheduler = JobScheduler(queue, registry, EventBus(), poll_interval=0.01)
        printer._get_cached_status = lambda: dict(printer._last_status)
        printer._gcode_state_age_locked = lambda: 1.0
        job_id = queue.submit(file_name="bracket.3mf", printer_name="garage", submitted_by="t")
        queue.mark_starting(job_id)
        queue.mark_printing(job_id)
        scheduler._active_jobs[job_id] = "garage"
        _push(printer, "RUNNING")
        scheduler.tick()
        _push(printer, "FAILED", CANCELED)
        scheduler.tick()
        assert queue.get_job(job_id).status is JobStatus.COMPLETED
        assert queue.get_job(job_id).status is not JobStatus.QUEUED


class TestWhenAFaultWasShowing:
    def test_a_fault_beside_the_cancel_leaves_it_unknown_and_keeps_the_code(self, printer):
        _push(printer, "RUNNING", hms=[SENSOR])
        _push(printer, "FAILED", CANCELED, [SENSOR])
        row = _row()
        assert (row["outcome"], row["print_error"]) == ("unknown", CANCELED)
        assert "ask the person" in row["notes"]

    def test_a_print_paused_on_a_fault_and_then_canceled_is_unknown_too(self, printer):
        _push(printer, "RUNNING")
        _push(printer, "PAUSE", SPAGHETTI)
        _push(printer, "FAILED", CANCELED)
        assert _row()["outcome"] == "unknown"

    def test_a_print_paused_at_an_open_door_and_then_canceled_is_canceled(self, printer):
        _push(printer, "RUNNING")
        _push(printer, "PAUSE", 0x0300_8042, [{"attr": 0x0300_9600, "code": 0x0001_0001}])
        _push(printer, "FAILED", CANCELED, [{"attr": 0x0300_9600, "code": 0x0001_0001}])
        assert _row()["outcome"] == "cancelled"

    def test_a_real_failure_is_still_a_failure(self, printer):
        _push(printer, "RUNNING")
        _push(printer, "FAILED", Z_HOMING_FAILED)
        assert (_row()["outcome"], _row()["print_error"]) == ("failed", Z_HOMING_FAILED)


def test_only_the_makers_two_canceled_codes_name_a_cancel():
    assert names_a_cancel(0x0300_400C) and names_a_cancel(0x0500_400E)
    for other in (0, None, True, "0300-400C", Z_HOMING_FAILED, 0x1A00_4001):
        assert not names_a_cancel(other)
    assert not stopped_by_a_fault(None) and not stopped_by_a_fault([{"attr": "x"}, 3])


class TestWhatToDoWorksForWhatThePrinterIsDoing:
    """``clear_printer_error`` refuses while a print is on the printer."""

    @staticmethod
    def _state(doing: PrinterStatus) -> PrinterState:
        return PrinterState(connected=True, state=doing, print_error=0x0300_8005)

    @pytest.mark.parametrize("doing", [PrinterStatus.PAUSED, PrinterStatus.PRINTING, PrinterStatus.IDLE])
    def test_the_tool_offered_is_one_that_does_it(self, doing, monkeypatch):
        """Every tool the sentence names is tried against the printer it was said about."""
        from kiln import server

        said = {self._state(doing).fault_remedy, fault_banner(self._state(doing))["what_to_do"]}
        assert len(said) == 1
        named = set(re.findall(r"\b(clear_printer_error|resume_print|cancel_print)\b", said.pop()))
        monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
        printer = SimpleNamespace(
            name="bench", get_state=lambda: self._state(doing), capabilities=SimpleNamespace(can_clear_error=True),
            clear_error=lambda: SimpleNamespace(success=True, message="cleared"),
        )
        monkeypatch.setattr(server, "_get_adapter", lambda *a, **k: printer)
        clears = bool(server.clear_printer_error().get("success"))
        assert ("clear_printer_error" in named) is clears
        assert ("resume_print" in named) is (doing is PrinterStatus.PAUSED)
        assert ("cancel_print" in named) is (doing is not PrinterStatus.IDLE)

    def test_the_fix_still_leads(self):
        for doing in (None, "paused", "printing"):
            assert describe_fault_remedy("Reseat the spool.", doing=doing).startswith("Reseat the spool. Once that is done, ")

    def test_a_pause_puts_no_tool_name_in_the_fix_a_page_shows(self, printer):
        """The entry's fix is read out on the web page beside its own Resume button."""
        for code in (0x0300_8042, 0x0300_8001, 0x0300_8013):
            _push(printer, "PAUSE", code)
            state = printer._build_state_from_cache(dict(printer._last_status), age=1.0)
            assert "resume_print" in state.fault_remedy
            assert "resume_print" not in json.dumps(state.faults)
