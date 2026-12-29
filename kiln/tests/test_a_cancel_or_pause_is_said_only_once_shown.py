"""A print is called canceled or paused only once the printer shows it.

A printer that takes the command and goes on printing, or that cannot be
read, is never answered with "Print cancelled." or "Print paused.": at the
tools, in the terminal, in a watch that was asked to cancel, and when Kiln
cancels by itself because a printer stayed too hot.
"""

from __future__ import annotations

import ast
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from kiln import server
from kiln.print_health_monitor import (
    HealthMetric,
    HealthSeverity,
    MonitorPolicy,
    MonitorSession,
    PrinterHealthReport,
    PrintHealthMonitor,
)
from kiln.printers.base import (
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterFile,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
)
from kiln.registry import PrinterRegistry

SRC = Path(__file__).resolve().parents[1] / "src" / "kiln"


class _Printer(PrinterAdapter):
    """A printer that reads as *after* once it has taken a cancel or a pause.

    *after* is the readings it gives from then on, the last one for good;
    ``None`` in it is a reading that fails.  *takes* ``False`` is a printer
    that turns the command down.
    """

    def __init__(self, *after: PrinterStatus | None, takes: bool = True, host: str = "shown.test") -> None:
        self.host = host
        self.serial = ""
        self.status: PrinterStatus | None = PrinterStatus.PRINTING
        self.after = list(after)
        self.takes = takes
        self.told = False
        self.cancels = 0
        self.pauses = 0
        self.readings = 0
        self.heat_sent: list[tuple[str, float]] = []
        self.bed_target = 60.0
        self.job: JobProgress | None = JobProgress(file_name="bracket.gcode", completion=40.0)

    @property
    def name(self) -> str:
        return "fake"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return PrinterCapabilities(can_set_temp=True)

    def get_state(self) -> PrinterState:
        if self.told and self.after:
            self.readings += 1
            self.status = self.after.pop(0) if len(self.after) > 1 else self.after[0]
        if self.status is None:
            raise ConnectionError("printer did not answer")
        if isinstance(self.status, PrinterState):
            return self.status
        return PrinterState(
            state=self.status, connected=True, tool_temp_actual=210.0, tool_temp_target=210.0,
            bed_temp_actual=60.0, bed_temp_target=self.bed_target,
        )

    def get_job(self) -> JobProgress:
        if self.job is None:
            raise ConnectionError("printer did not answer")
        return self.job

    def cancel_print(self) -> PrintResult:
        self.cancels += 1
        if not self.takes:
            return PrintResult(success=False, message="The printer turned the cancel down.")
        self.told = True
        return PrintResult(success=True, message="Print cancelled.")

    def pause_print(self) -> PrintResult:
        self.pauses += 1
        if not self.takes:
            return PrintResult(success=False, message="The printer turned the pause down.")
        self.told = True
        return PrintResult(success=True, message="Print paused.")

    def _resume_print_impl(self) -> PrintResult:
        return PrintResult(success=True, message="resumed")

    def emergency_stop(self) -> PrintResult:
        self.status = PrinterStatus.ERROR
        return PrintResult(success=True, message="stopped")

    def set_tool_temp(self, target: float) -> bool:
        self.heat_sent.append(("tool", target))
        return True

    def set_bed_temp(self, target: float) -> bool:
        self.heat_sent.append(("bed", target))
        return True

    def list_files(self) -> list[PrinterFile]:
        return []

    def upload_file(self, file_path: str) -> UploadResult:
        return UploadResult(success=True, file_name=file_path, message="ok")

    def _start_print_impl(self, file_name: str, **kwargs: Any) -> PrintResult:
        return PrintResult(success=True, message="started")

    def _load_filament_impl(self, plan: Any) -> Any:
        raise NotImplementedError

    def _unload_filament_impl(self, plan: Any) -> Any:
        raise NotImplementedError

    def _purge_filament_impl(self, plan: Any) -> Any:
        raise NotImplementedError

    def send_gcode(self, commands: list[str]) -> bool:
        return True

    def delete_file(self, file_name: str) -> bool:
        return True


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """A fresh registry, hold and database per test, and a short wait for a printer to show a command."""
    import kiln.auto_record_hook as hook
    import kiln.persistence as persistence
    import kiln.registry as registry_module

    monkeypatch.setenv("KILN_DB_PATH", str(tmp_path / "kiln.db"))
    monkeypatch.setattr(persistence, "_db", None)
    registry = PrinterRegistry()
    monkeypatch.setattr(server, "_registry", registry)
    monkeypatch.setattr(registry_module, "get_printer_registry", lambda: registry)
    monkeypatch.setattr(server, "_print_watchdogs", {})
    monkeypatch.setattr(server, "_pause_keepalive", server._PauseKeepAlive())
    monkeypatch.setattr(server, "_PAUSE_KEEPALIVE_INTERVAL_S", 3600.0)
    monkeypatch.setattr(hook, "_HOOK_STATE", hook._HookState())
    try:
        from kiln.printers import shown
    except ImportError:
        shown = None
    if shown is not None:
        monkeypatch.setattr(shown, "CANCEL_SHOWS_S", 0.6)
        monkeypatch.setattr(shown, "PAUSE_SHOWS_S", 0.6)
        monkeypatch.setattr(shown, "SHOWS_EVERY_S", 0.05)
    yield
    hold = server._pause_keepalive
    with hold._lock:
        entries = list(hold._entries.values())
        hold._entries.clear()
        for watch in hold._awaited.values():
            watch["ended"].set()
        hold._awaited.clear()
    for entry in entries:
        entry["stop_event"].set()
        entry["thread"].join(timeout=2.0)


NOT_STOPPED = [
    (PrinterStatus.PRINTING, "still says it is printing"),
    (PrinterStatus.PAUSED, "paused, not canceled"),
    (PrinterStatus.BUSY, "still says it is busy"),
    (PrinterStatus.UNKNOWN, "does not say whether it stopped"),
    (PrinterStatus.OFFLINE, "has not answered since"),
    (PrinterStatus.STALE, "has not answered since"),
    (None, "has not answered since"),
]


# ---------------------------------------------------------------------------
# The cancel tool's engine
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("reads", "said"), NOT_STOPPED)
def test_a_cancel_the_printer_takes_and_does_not_show_is_never_called_cancelled(reads, said) -> None:
    printer = _Printer(reads)
    out = server._cancel_print_on(printer, "fake")
    assert out["success"] is False
    assert out["code"] == "CANCEL_NOT_SHOWN"
    assert "Print cancelled" not in out["message"]
    assert said in out["message"]
    assert "printer's own screen or web page" in out["message"]
    assert out["message"].startswith("Kiln sent the cancel, but ")


@pytest.mark.parametrize("reads", [PrinterStatus.IDLE, PrinterStatus.ERROR])
def test_a_cancel_the_printer_shows_is_a_success(reads) -> None:
    out = server._cancel_print_on(_Printer(reads), "fake")
    assert out["success"] is True
    assert out["message"] == "Print cancelled."


def test_a_printer_still_carrying_a_cancel_out_is_said_to_be_canceling() -> None:
    out = server._cancel_print_on(_Printer(PrinterStatus.CANCELLING), "fake")
    assert out["success"] is True
    assert out["message"] == "The printer is canceling the print. It stops once it has finished what it is doing."


def test_a_printer_slow_to_show_a_cancel_is_waited_for() -> None:
    printer = _Printer(PrinterStatus.PRINTING, PrinterStatus.PRINTING, PrinterStatus.PRINTING, PrinterStatus.IDLE)
    out = server._cancel_print_on(printer, "fake")
    assert out["success"] is True
    assert printer.readings >= 4


def test_a_cancel_the_printer_turns_down_is_the_printers_own_answer_and_is_not_waited_on() -> None:
    printer = _Printer(PrinterStatus.PRINTING, takes=False)
    began = time.monotonic()
    out = server._cancel_print_on(printer, "fake")
    assert out["success"] is False
    assert out["message"] == "The printer turned the cancel down."
    assert time.monotonic() - began < 0.5


def test_a_print_whose_cancel_is_not_shown_stays_watched_and_its_ending_stays_asked_for() -> None:
    from kiln.auto_record_hook import cancel_intent_pending
    from kiln.printers.base import outcome_printer_name

    printer = _Printer(PrinterStatus.PRINTING)
    watchdog = MagicMock()
    server._print_watchdogs["fake"] = watchdog
    out = server._cancel_print_on(printer, "fake", preserve_temperatures=True)
    assert out["success"] is False
    assert "fake" in server._print_watchdogs, "the print may still be running: it stays watched"
    assert printer.heat_sent == [], "no heat is set for a print that may still be running"
    assert cancel_intent_pending(outcome_printer_name(printer)), "a cancel that lands late is still a cancel"


# ---------------------------------------------------------------------------
# The pause tool's engine
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reads", "said"),
    [
        (PrinterStatus.PRINTING, "still says it is printing"),
        (PrinterStatus.BUSY, "still says it is busy"),
        (PrinterStatus.UNKNOWN, "does not tell Kiln whether it paused"),
        (PrinterStatus.OFFLINE, "has not answered since"),
        (None, "has not answered since"),
        (PrinterStatus.IDLE, "can't tell whether it paused or the print ended"),
        (PrinterStatus.ERROR, "can't tell whether it paused or the print ended"),
    ],
)
def test_a_pause_the_printer_takes_and_does_not_show_is_never_called_paused(reads, said) -> None:
    printer = _Printer(reads)
    out = server._pause_print_on(printer, "fake")
    assert out["success"] is False
    assert out["code"] == "PAUSE_NOT_SHOWN"
    assert "Print paused" not in out["message"]
    assert said in out["message"]
    assert "keep_alive" not in out
    assert not server._pause_keepalive.is_running(printer), "nothing is held for a pause Kiln has not seen"


def test_a_pause_the_printer_shows_is_a_success_and_is_held() -> None:
    printer = _Printer(PrinterStatus.PRINTING, PrinterStatus.PAUSED)
    out = server._pause_print_on(printer, "fake")
    assert out["success"] is True
    assert out["message"] == "Print paused."
    assert out["keep_alive"]["active"] is True


def _soon(happened, within: float = 3.0) -> bool:
    until = time.monotonic() + within
    while time.monotonic() < until:
        if happened():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def quick_watch(monkeypatch):
    monkeypatch.setattr(server, "_LATE_PAUSE_EVERY_S", 0.05)
    monkeypatch.setattr(server, "_LATE_PAUSE_WATCH_S", 5.0)


def test_the_pause_sentence_says_how_long_kiln_watches(monkeypatch) -> None:
    monkeypatch.setattr(server, "_LATE_PAUSE_EVERY_S", 0.05)
    out = server._pause_print_on(_Printer(PrinterStatus.PRINTING), "fake")
    assert out["message"].endswith(
        "Kiln keeps watching for 15 minutes, and holds the bed warm if the printer shows the pause in that time."
    )


def test_a_pause_that_shows_late_is_held_without_being_asked_for_again(quick_watch) -> None:
    printer = _Printer(*[PrinterStatus.PRINTING] * 30, PrinterStatus.PAUSED)
    out = server._pause_print_on(printer, "fake")
    assert out["success"] is False and out["code"] == "PAUSE_NOT_SHOWN"
    assert "Kiln keeps watching" in out["message"]
    assert "`" not in out["message"] and "once more" not in out["message"]
    assert not server._pause_keepalive.is_running(printer) and printer.heat_sent == []
    assert _soon(lambda: server._pause_keepalive.is_running(printer)), "the hold begins when the printer shows the pause"


def test_a_late_pause_is_watched_for_only_where_heat_was_wanted_and_the_print_may_go_on(quick_watch) -> None:
    for reads, heat in ((PrinterStatus.PRINTING, False), (PrinterStatus.IDLE, True), (PrinterStatus.UNKNOWN, True)):
        printer = _Printer(reads)
        out = server._pause_print_on(printer, "fake", keep_temps=heat)
        assert "Kiln keeps watching" not in out["message"], (reads, heat)
        assert server._pause_keepalive._awaited == {}, (reads, heat)


def test_a_print_that_ends_before_its_pause_shows_is_never_held(quick_watch) -> None:
    printer = _Printer(*[PrinterStatus.PRINTING] * 30, PrinterStatus.IDLE)
    server._pause_print_on(printer, "fake")
    assert _soon(lambda: server._pause_keepalive._awaited == {})
    assert not server._pause_keepalive.is_running(printer) and printer.heat_sent == []


def _pause_awaited() -> _Printer:
    """A printer sent a pause it goes on not showing, with the watch for it running."""
    printer = _Printer(PrinterStatus.PRINTING)
    assert server._pause_print_on(printer, "fake")["code"] == "PAUSE_NOT_SHOWN"
    assert server._pause_keepalive._awaited != {}
    return printer


def _never_held(printer: _Printer) -> bool:
    ended = _soon(lambda: server._pause_keepalive._awaited == {})
    return ended and not server._pause_keepalive.is_running(printer) and printer.heat_sent == []


def test_a_late_pause_on_another_print_is_not_held(quick_watch) -> None:
    printer = _pause_awaited()
    printer.job = JobProgress(file_name="another_part.gcode", completion=3.0)
    printer.after = [PrinterStatus.PAUSED]
    assert _never_held(printer)


def test_a_late_pause_whose_print_cannot_be_read_is_not_held(quick_watch) -> None:
    printer = _pause_awaited()
    printer.job = None
    printer.after = [PrinterStatus.PAUSED]
    assert _never_held(printer)


def test_a_temperature_someone_sets_ends_the_watch_for_a_late_pause(quick_watch) -> None:
    printer = _pause_awaited()
    assert server._pause_keepalive.retarget(printer, bed=0.0) is None
    printer.after = [PrinterStatus.PAUSED]
    assert _never_held(printer)


def test_a_later_pause_that_asks_for_no_hold_ends_the_watch(quick_watch) -> None:
    printer = _pause_awaited()
    server._pause_print_on(printer, "fake", keep_temps=False)
    printer.after = [PrinterStatus.PAUSED]
    assert _never_held(printer)


def test_heaters_that_read_off_while_it_prints_end_the_watch(quick_watch) -> None:
    printer = _pause_awaited()
    off = PrinterState(state=PrinterStatus.PRINTING, connected=True, tool_temp_target=0.0, bed_temp_target=0.0)
    printer.after = [off, off, off, PrinterStatus.PAUSED]
    assert _never_held(printer)


def test_the_hold_keeps_the_bed_target_the_print_had_when_it_paused(quick_watch) -> None:
    printer = _pause_awaited()
    printer.bed_target = 45.0
    printer.after = [PrinterStatus.PRINTING] * 6 + [PrinterStatus.PAUSED]
    assert _soon(lambda: server._pause_keepalive.is_running(printer))
    assert server._pause_keepalive.describe(printer)["bed_target"] == 45.0


def test_a_watch_that_was_ended_starts_no_hold_at_the_hand_over() -> None:
    import threading

    printer, hold = _Printer(PrinterStatus.PAUSED), server._pause_keepalive
    ended, stale = threading.Event(), threading.Event()
    hold._awaited[hold._key(printer)] = {"ended": ended, "tool": 210.0, "bed": 60.0, "leave_nozzle": False, "seen": None}
    assert hold.start(printer, 210.0, 60.0, awaited=stale) is False, "another watch's hand-over"
    hold.stop(printer)
    assert ended.is_set() and hold._awaited == {}
    assert hold.start(printer, 210.0, 60.0, awaited=ended) is False and not hold.is_running(printer)


def test_a_cancel_the_printer_shows_ends_the_watch_for_a_late_pause(quick_watch) -> None:
    printer = _Printer(PrinterStatus.PRINTING)
    server._pause_print_on(printer, "fake")
    assert server._pause_keepalive._awaited != {}
    printer.after = [PrinterStatus.IDLE]
    assert server._cancel_print_on(printer, "fake")["success"] is True
    assert _soon(lambda: server._pause_keepalive._awaited == {})
    assert not server._pause_keepalive.is_running(printer)


def test_a_printer_that_says_nothing_of_its_pause_is_not_waited_on(monkeypatch) -> None:
    from kiln.printers import shown

    monkeypatch.setattr(shown, "PAUSE_SHOWS_S", 30.0)
    began = time.monotonic()
    out = server._pause_print_on(_Printer(PrinterStatus.UNKNOWN), "fake")
    assert time.monotonic() - began < 2.0
    assert out["message"] == "Kiln sent the pause. This printer does not tell Kiln whether it paused, so look at the printer."


#: A reading with a fault code showing: the headline is the fault, the print's own state is behind it.
def _with_a_fault(doing: PrinterStatus) -> PrinterState:
    return PrinterState(connected=True, state=PrinterStatus.ERROR, last_known_state=doing, print_error=302022663)


def test_a_print_that_runs_on_behind_a_fault_code_is_never_called_canceled() -> None:
    out = server._cancel_print_on(_Printer(_with_a_fault(PrinterStatus.PRINTING)), "fake")
    assert out["success"] is False and out["code"] == "CANCEL_NOT_SHOWN"
    assert "still says it is printing" in out["message"]


def test_a_pause_behind_a_fault_code_is_a_pause_and_is_held() -> None:
    printer = _Printer(_with_a_fault(PrinterStatus.PAUSED))
    out = server._pause_print_on(printer, "fake")
    assert out["success"] is True and out["keep_alive"]["active"] is True


def test_a_paused_print_whose_cancel_is_not_shown_keeps_its_hold() -> None:
    printer = _Printer(PrinterStatus.PAUSED)
    assert server._pause_print_on(printer, "fake")["success"] is True
    out = server._cancel_print_on(printer, "fake")
    assert out["success"] is False and "paused, not canceled" in out["message"]
    assert server._pause_keepalive.is_running(printer), "it may be resumed: the hold and what it remembers stay"
    printer.after = [PrinterStatus.IDLE]
    assert server._cancel_print_on(printer, "fake")["success"] is True
    assert not server._pause_keepalive.is_running(printer)


# ---------------------------------------------------------------------------
# Kiln's own cancel of a printer that stayed too hot
# ---------------------------------------------------------------------------


def _too_hot(session_id: str) -> PrinterHealthReport:
    now = time.time()
    return PrinterHealthReport(
        printer_name="fake",
        metrics=[
            HealthMetric(
                metric_name="hotend_temperature", current_value=290.0, expected_value=210.0, deviation=80.0,
                is_warning=True, timestamp=now, severity=HealthSeverity.CRITICAL, unit="°C", detail="too hot",
            ),
        ],
        overall_status=HealthSeverity.CRITICAL,
        checked_at=now,
        session_id=session_id,
    )


def _watched(printer: _Printer, monkeypatch) -> tuple[PrintHealthMonitor, MonitorSession]:
    from kiln.print_health_monitor import _EmergencyTracker

    registry = MagicMock()
    registry.get.return_value = printer
    monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: registry)
    monitor = PrintHealthMonitor()
    session = MonitorSession(
        session_id="hot", printer_name="fake", job_id="job", policy=MonitorPolicy(auto_cancel_on_emergency=True),
    )
    monitor._sessions["hot"] = session
    monitor._emergency_state["hot"] = _EmergencyTracker()
    monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=True)
    return monitor, session


def test_a_printer_that_stays_hot_and_prints_on_is_sent_the_cancel_again_at_each_check(monkeypatch) -> None:
    printer = _Printer(PrinterStatus.PRINTING)
    monitor, session = _watched(printer, monkeypatch)
    for _ in range(3):
        monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=False)
    assert printer.cancels == 3
    assert not any(issue.get("auto_cancel_triggered") for issue in session.issues)
    said = [issue for issue in session.issues if issue.get("issue_type") == "auto_cancel_not_confirmed"]
    assert len(said) == 1
    assert "has not shown that the print stopped" in said[0]["detail"]
    assert "power switch" in said[0]["detail"]
    assert said[0]["tries"] == 3


def test_a_printer_that_turns_the_cancel_down_while_too_hot_is_asked_again(monkeypatch) -> None:
    printer = _Printer(PrinterStatus.PRINTING, takes=False)
    monitor, session = _watched(printer, monkeypatch)
    for _ in range(2):
        monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=False)
    assert printer.cancels == 2
    assert not any(issue.get("auto_cancel_triggered") for issue in session.issues)


def test_a_printer_that_shows_the_cancel_is_canceled_once(monkeypatch) -> None:
    printer = _Printer(PrinterStatus.PRINTING, PrinterStatus.IDLE)
    monitor, session = _watched(printer, monkeypatch)
    for _ in range(3):
        monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=False)
    assert printer.cancels == 1
    assert any(issue.get("auto_cancel_triggered") for issue in session.issues)


def test_a_cancel_shown_on_a_later_try_ends_the_trying(monkeypatch) -> None:
    printer = _Printer(PrinterStatus.PRINTING)
    monitor, session = _watched(printer, monkeypatch)
    monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=False)
    printer.after = [PrinterStatus.PRINTING, PrinterStatus.IDLE]  # still printing at the next look, then it stops
    for _ in range(2):
        monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=False)
    assert printer.cancels == 2
    assert any(issue.get("auto_cancel_triggered") for issue in session.issues)


def test_an_automatic_pause_the_printer_does_not_show_is_not_recorded_as_a_pause(monkeypatch) -> None:
    printer = _Printer(PrinterStatus.PRINTING)
    registry = MagicMock()
    registry.get.return_value = printer
    monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: registry)
    monkeypatch.delenv("KILN_MONITOR_PAUSE_DISABLED", raising=False)
    monitor = PrintHealthMonitor()
    session = MonitorSession(session_id="p", printer_name="fake", job_id="job", policy=MonitorPolicy())
    monitor._sessions["p"] = session
    monitor.report_issue("p", "health_critical", 1.0, detail="too hot")
    issue = session.issues[-1]
    assert printer.pauses == 1
    assert not issue.get("auto_paused")
    assert "auto_pause_error" not in issue, "looked at once: whether it paused is read at the next check"


def test_an_automatic_pause_for_work_on_the_filament_is_waited_for_and_held(monkeypatch) -> None:
    printer = _Printer(PrinterStatus.PRINTING, PrinterStatus.PRINTING, PrinterStatus.PAUSED)
    registry = MagicMock()
    registry.get.return_value = printer
    monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: registry)
    monkeypatch.delenv("KILN_MONITOR_PAUSE_DISABLED", raising=False)
    monitor = PrintHealthMonitor()
    session = MonitorSession(session_id="p", printer_name="fake", job_id="job", policy=MonitorPolicy())
    monitor._sessions["p"] = session
    monitor.report_issue("p", "filament_out", 1.0, detail="the spool ran out")
    assert session.issues[-1].get("auto_paused") is True
    assert server._pause_keepalive.is_running(printer), "the bed is held for a pause that showed"


def test_a_cancel_sent_again_that_stops_the_print_is_noted_as_asked_for(monkeypatch) -> None:
    import kiln.auto_record_hook as hook
    from kiln.printers import shown

    noted: list[Any] = []
    monkeypatch.setattr(hook, "note_cancel_requested", lambda adapter: noted.append(adapter))
    shown.cancel_print(_Printer(PrinterStatus.PRINTING), note=False)
    assert noted == [], "a cancel sent again that is not shown notes nothing more"
    shown.cancel_print(_Printer(PrinterStatus.IDLE), note=False)
    assert len(noted) == 1


def test_the_health_watch_never_waits_behind_a_pause(monkeypatch) -> None:
    from kiln.printers import shown

    monkeypatch.setattr(shown, "PAUSE_SHOWS_S", 30.0)
    monkeypatch.setattr(shown, "SHOWS_EVERY_S", 0.5)
    printer = _Printer(PrinterStatus.PRINTING)
    registry = MagicMock()
    registry.get.return_value = printer
    monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: registry)
    monkeypatch.delenv("KILN_MONITOR_PAUSE_DISABLED", raising=False)
    monitor = PrintHealthMonitor()
    monitor._sessions["p"] = MonitorSession(session_id="p", printer_name="fake", job_id="job", policy=MonitorPolicy())
    began = time.monotonic()
    monitor.report_issue("p", "health_critical", 1.0, detail="too hot")
    assert printer.pauses == 1 and time.monotonic() - began < 3.0


def test_the_automatic_cancel_is_noted_as_asked_for_once(monkeypatch) -> None:
    """Sent again at each check, it leaves the print's own safety watch free to act."""
    import kiln.auto_record_hook as hook

    noted: list[Any] = []
    monkeypatch.setattr(hook, "note_cancel_requested", lambda adapter: noted.append(adapter))
    printer = _Printer(PrinterStatus.PRINTING)
    monitor, session = _watched(printer, monkeypatch)
    for _ in range(4):
        monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=False)
    assert printer.cancels == 4 and len(noted) == 1
    printer.after = [PrinterStatus.IDLE]
    monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=False)
    assert len(noted) == 2, "the cancel that landed is an ending that was asked for"


def test_a_cancel_that_landed_between_checks_is_not_sent_again(monkeypatch) -> None:
    printer = _Printer(PrinterStatus.PRINTING)
    monitor, session = _watched(printer, monkeypatch)
    monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=False)
    printer.after, printer.takes = [PrinterStatus.IDLE], False  # it stopped, and turns a second cancel down
    monitor._maybe_auto_cancel(session, _too_hot("hot"), pause_fired_this_tick=False)
    assert printer.cancels == 1
    assert any(issue.get("auto_cancel_triggered") for issue in session.issues)


# ---------------------------------------------------------------------------
# The terminal
# ---------------------------------------------------------------------------


def _typed(printer: _Printer, monkeypatch, *words: str):
    from kiln.cli import main

    monkeypatch.setattr(main, "_get_adapter_from_ctx", lambda ctx: printer)
    return CliRunner().invoke(main.cli, list(words))


@pytest.mark.parametrize(("word", "never"), [("cancel", "Print cancelled"), ("pause", "Print paused")])
def test_the_terminal_never_says_done_for_a_command_the_printer_does_not_show(word, never, monkeypatch) -> None:
    result = _typed(_Printer(PrinterStatus.PRINTING), monkeypatch, word, "--json")
    said = json.loads(result.output)
    assert result.exit_code == 2
    assert said["status"] == "error"
    assert said["data"]["success"] is False
    assert said["error"]["code"] in ("CANCEL_NOT_SHOWN", "PAUSE_NOT_SHOWN") and said["error"]["message"]
    assert never not in result.output


@pytest.mark.parametrize(("word", "reads"), [("cancel", PrinterStatus.IDLE), ("pause", PrinterStatus.PAUSED)])
def test_the_terminal_says_done_once_the_printer_shows_it(word, reads, monkeypatch) -> None:
    result = _typed(_Printer(reads), monkeypatch, word, "--json")
    assert result.exit_code == 0
    assert json.loads(result.output)["status"] == "success"


@pytest.mark.parametrize("word", ["cancel", "pause"])
def test_the_terminal_ends_with_1_for_a_command_the_printer_turns_down(word, monkeypatch) -> None:
    result = _typed(_Printer(PrinterStatus.PRINTING, takes=False), monkeypatch, word, "--json")
    assert result.exit_code == 1
    assert json.loads(result.output)["status"] == "error"


def test_a_cancel_from_a_kiln_that_has_only_just_met_the_printer_keeps_its_note(monkeypatch) -> None:
    """A first ordinary reading of a printing printer drops the note that an
    ending was asked for; the readings a cancel takes are looks only."""
    from kiln.auto_record_hook import cancel_intent_pending
    from kiln.printers.base import outcome_printer_name

    printer = _Printer(PrinterStatus.PRINTING)
    result = _typed(printer, monkeypatch, "cancel", "--json")
    assert result.exit_code == 2
    assert cancel_intent_pending(outcome_printer_name(printer)), "a cancel that lands late is still a cancel"


@pytest.mark.parametrize("word", ["cancel", "pause"])
@pytest.mark.parametrize("reads", [PrinterStatus.PRINTING, PrinterStatus.IDLE, PrinterStatus.PAUSED])
def test_the_looks_a_cancel_or_a_pause_takes_change_no_record_of_the_print(word, reads, monkeypatch) -> None:
    """The print's ending is written down by whatever watched the print,
    with the note the cancel left: never by the look that followed it."""
    import kiln.printers.base as base

    fed: list[Any] = []
    monkeypatch.setattr(base, "_feed_outcome_lifecycle", lambda *a, **k: fed.append(a))
    printer = _Printer(PrinterStatus.PRINTING, reads)
    _typed(printer, monkeypatch, word, "--json")
    assert printer.readings >= 2 and fed == []
    printer.get_state()
    assert len(fed) == 1, "an ordinary reading still feeds the record"


def test_the_looks_after_an_emergency_stop_change_no_record_of_the_print(monkeypatch) -> None:
    import kiln.printers.base as base
    from kiln import emergency

    fed: list[Any] = []
    monkeypatch.setattr(base, "_feed_outcome_lifecycle", lambda *a, **k: fed.append(a))
    monkeypatch.setattr(emergency, "_STOP_SHOWS_S", 0.2)
    monkeypatch.setattr(emergency, "_STOP_SHOWS_EVERY_S", 0.05)
    printer = _Printer(PrinterStatus.PRINTING)
    printer.told = True
    assert "still says it is printing" in (emergency.stop_not_shown(printer) or "")
    assert printer.readings >= 2 and fed == []


# ---------------------------------------------------------------------------
# Every door
# ---------------------------------------------------------------------------


def test_no_door_cancels_or_pauses_a_printer_without_reading_it_after() -> None:
    """Outside the printers' own code, a cancel or a pause goes through the
    one place that reads the printer afterwards."""
    direct: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if path.parent.name == "printers":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("cancel_print", "pause_print")
                and not (isinstance(node.func.value, ast.Name) and node.func.value.id in ("server", "_srv", "shown"))
            ):
                direct.append(f"{path.relative_to(SRC)}:{node.lineno} .{node.func.attr}()")
    assert direct == []
