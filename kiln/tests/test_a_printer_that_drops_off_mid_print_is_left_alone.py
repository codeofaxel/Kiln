"""A printer that drops off the network in the middle of a print, and comes back still printing.

Kiln does some things without being asked: it watches a print and can pause or
cancel it, stops a printer that looks dangerous, cools heaters nobody is using,
and moves a queue along.  A silence says nothing about the print, so none of
them may tell the printer anything, or call the print over.
"""

from __future__ import annotations

import ast
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import kiln
from kiln.events import EventBus
from kiln.heater_watchdog import HeaterWatchdog
from kiln.plugins import monitoring_tools
from kiln.print_health_monitor import MonitorPolicy, MonitorSession, PrintHealthMonitor
from kiln.print_watchdog import PrintWatchdog
from kiln.printers.base import JobResult, PrinterError, PrinterState, PrinterStatus
from kiln.queue import JobStatus, PrintQueue
from kiln.registry import PrinterRegistry
from kiln.scheduler import JobScheduler
from tests._a_printer_day import APrinterDay

PRINTING, OFFLINE = PrinterStatus.PRINTING, PrinterStatus.OFFLINE
EVERY_S = 15.0
FINISHED = PrinterState(state=PrinterStatus.IDLE, connected=True, last_job_result=JobResult.COMPLETED)


class Clock:
    now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    ticking = Clock()
    monkeypatch.setattr(time, "time", ticking)
    monkeypatch.setattr(time, "monotonic", ticking)
    return ticking


@pytest.fixture
def kept(monkeypatch) -> list[str]:
    """How each print was written down for Kiln to learn from."""
    written: list[str] = []
    monkeypatch.setattr(
        "kiln.community_autofire.auto_contribute_completion", lambda *, outcome, **_k: written.append(outcome) or {},
    )
    return written


def saved(printer: APrinterDay, monkeypatch) -> PrinterRegistry:
    registry = PrinterRegistry()
    registry.register("voron", printer)
    for where in ("kiln.registry.get_printer_registry", "kiln.registry.get_registry", "kiln.server._get_registry"):
        monkeypatch.setattr(where, lambda: registry)
    return registry


def looks(clock: Clock) -> Any:
    """A stop signal that lets the clock run on by each wait."""
    def wait(timeout: float | None = None) -> bool:
        clock.now += timeout or 0.0
        return False

    return SimpleNamespace(is_set=lambda: False, wait=wait, set=lambda: None)


def the_print_watch(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    """``watch_print``, asked to cancel at 90%."""
    watch = monitoring_tools._PrintWatcher("w", printer, "voron", poll_interval=int(EVERY_S), cancel_at_percent=90.0)
    watch._start_time, watch._stop_event = clock.now, looks(clock)
    watch._run()
    assert watch._result is not None
    return watch._result


def the_health_watch(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    """The health watch, allowed to pause and to cancel."""
    saved(printer, monkeypatch)
    monitor = PrintHealthMonitor()
    policy = MonitorPolicy(check_delay_seconds=0, check_count=len(printer.days), auto_cancel_on_emergency=True)
    session = monitor._sessions["s"] = MonitorSession(session_id="s", printer_name="voron", job_id="j", policy=policy)
    monitor._monitor_loop("s", "voron", EVERY_S, looks(clock), None)
    return {"issues": [i["issue_type"] for i in session.issues if i["auto_pause_triggered"]]}


def the_safety_stop(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    dog = PrintWatchdog(printer, poll_interval_sec=EVERY_S, time_fn=clock, started_file="part.gcode")
    for _ in range(len(printer.days)):
        clock.now += EVERY_S
        assert dog.step() is None
    return {}


def the_idle_heaters(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    dog = HeaterWatchdog(lambda: printer, timeout_minutes=1.0)
    dog._last_heater_activity = clock.now - 3600.0
    for _ in range(len(printer.days)):
        clock.now += EVERY_S
        dog._tick()
    return {}


def the_queue(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    """The queue, one print on the printer and one behind it."""
    queue = PrintQueue()
    running, waiting = queue.submit("part.gcode", "voron"), queue.submit("next.gcode", "voron")
    queue.mark_starting(running)
    queue.mark_printing(running)
    scheduler = JobScheduler(queue, saved(printer, monkeypatch), EventBus(), max_retries=2)
    scheduler._clock = clock
    scheduler._active_jobs[running] = "voron"
    failed: list[Any] = []
    for _ in range(len(printer.days)):
        clock.now += EVERY_S
        failed += scheduler.tick()["failed"]
    assert failed == []
    assert (queue.get_job(running).status, queue.get_job(waiting).status) == (JobStatus.PRINTING, JobStatus.QUEUED)
    return {}


ACT_ALONE: dict[str, Callable[..., dict[str, Any]]] = {
    "watch_print": the_print_watch, "health watch": the_health_watch, "safety stop": the_safety_stop,
    "idle heaters": the_idle_heaters, "queue": the_queue,
}
GONE = {
    "says it is offline": OFFLINE,
    "refuses Kiln": PrinterState(state=PrinterStatus.UNAUTHORIZED, connected=False),
    "takes no more connections": PrinterState(state=PrinterStatus.CONNECTION_LIMIT, connected=False),
    "read fails": PrinterError("no route to host"),
}


@pytest.mark.parametrize("looks_away", [1, 3, 20])
@pytest.mark.parametrize("gone", list(GONE))
@pytest.mark.parametrize("place", list(ACT_ALONE))
def test_nothing_is_done_to_it(place: str, gone: str, looks_away: int, clock, kept, monkeypatch) -> None:
    printer = APrinterDay(*[PRINTING] * 5, *[GONE[gone]] * looks_away, *[PRINTING] * 5)
    if place == "watch_print":
        printer.days.append(FINISHED)
    said = ACT_ALONE[place](printer, clock, monkeypatch)
    assert len(printer.days) == 1, "it stopped looking before the printer came back"
    assert printer.told == []
    assert said.get("issues", []) == []
    assert (said.get("outcome", "completed"), "failed" in kept) == ("completed", False)


@pytest.mark.parametrize("gone", list(GONE))
def test_a_watch_on_a_printer_that_stays_away_says_it_does_not_know(gone: str, clock, kept, monkeypatch) -> None:
    printer = APrinterDay(*[PRINTING] * 5, GONE[gone])
    started = clock.now
    said = the_print_watch(printer, clock, monkeypatch)
    assert (said["outcome"], said["out_of_contact"], printer.told) == ("unknown", True, [])
    assert "may still be running" in said["message"] and "nobody is watching this print now" in said["message"]
    assert 14 * 60 < clock.now - started < 18 * 60
    assert "failed" not in kept


@pytest.mark.parametrize("gone", list(GONE))
def test_a_watch_asked_during_a_silence_says_how_long_it_has_been(gone: str, clock, kept, monkeypatch) -> None:
    printer = APrinterDay(*[PRINTING] * 3, *[GONE[gone]] * 6, PRINTING, FINISHED)
    monkeypatch.setattr(monitoring_tools, "_print_figures", lambda _adapter: {})      # it reads the printer too
    watch = monitoring_tools._PrintWatcher("w", printer, "voron", poll_interval=int(EVERY_S))
    heard: list[dict[str, Any]] = []

    def wait(timeout: float | None = None) -> bool:
        clock.now += timeout or 0.0
        heard.append(watch.status())
        return False

    watch._start_time, watch._stop_event = clock.now, SimpleNamespace(is_set=lambda: False, wait=wait, set=lambda: None)
    watch._run()
    silent = [said for said in heard if "out_of_contact_seconds" in said]
    assert [said["out_of_contact_seconds"] for said in silent] == [round(EVERY_S * looks) for looks in range(2, 8)]
    for said in silent:
        assert "hasn't been able to reach the printer for" in said["message"] and "may still be running" in said["message"]
        assert not said["finished"]
    assert "message" not in heard[0] and "message" not in heard[-1]


@pytest.mark.parametrize("gone", list(GONE))
def test_a_watch_whose_time_runs_out_during_a_silence_says_so(gone: str, clock, kept, monkeypatch) -> None:
    printer = APrinterDay(*[PRINTING] * 3, GONE[gone])
    watch = monitoring_tools._PrintWatcher("w", printer, "voron", poll_interval=int(EVERY_S), timeout=int(EVERY_S * 8))
    watch._start_time, watch._stop_event = clock.now, looks(clock)
    watch._run()
    said = watch._result
    assert (said["outcome"], said["out_of_contact"], printer.told) == ("unknown", True, [])
    assert "hasn't been able to reach the printer for" in said["message"] and "nobody is watching" in said["message"]


def test_the_reason_a_printer_gave_comes_with_its_fix(clock, kept, monkeypatch) -> None:
    refused = PrinterState(
        state=PrinterStatus.UNAUTHORIZED, connected=False, remedy="Type the access code on the printer's screen again.",
    )
    said = the_print_watch(APrinterDay(*[PRINTING] * 3, refused), clock, monkeypatch)
    assert said["message"].startswith("Kiln hasn't been able to reach the printer for about 15 minutes")
    assert "Type the access code on the printer's screen again." in said["message"]


def test_a_watch_on_a_printer_that_was_never_there_says_so_at_once(clock, kept, monkeypatch) -> None:
    said = the_print_watch(APrinterDay(OFFLINE), clock, monkeypatch)
    assert (said["outcome"], said["out_of_contact"], said["elapsed_seconds"]) == ("unknown", True, 0.0)


# -- every place that acts alone is one of the five --------------------------

#: Every function outside the adapters that sends a printer something, and who asked for it.
WHO_ASKED = {
    "a person": {
        "cli/main.py", "server.py", "pipelines.py", "plate_yes.py", "level_bed.py", "emergency.py",
        "plugins/generation_ai_tools.py", "plugins/slicer_tools.py", "plugins/smart_print_tools.py",
        "speed_schedule_runner.py",
    },
    "nobody": {
        "print_health_monitor.py", "print_watchdog.py", "heater_watchdog.py", "scheduler.py", "plugins/monitoring_tools.py",
    },
}
SENDS = {
    "pause_print", "cancel_print", "emergency_stop", "resume_print", "start_print", "send_gcode", "set_tool_temp", "set_bed_temp",
    "_pause_print_on",
}


def test_every_place_that_can_tell_a_printer_something_is_accounted_for() -> None:
    root = Path(kiln.__file__).parent
    sends = set()
    for file in root.rglob("*.py"):
        where = file.relative_to(root).as_posix()
        if where.startswith("printers/") or "/data/" in where:
            continue
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                called = node.func
                if (isinstance(called, ast.Attribute) and called.attr in SENDS) or (isinstance(called, ast.Name) and called.id in SENDS):
                    sends.add(where)
    accounted = set().union(*WHO_ASKED.values())
    assert sends - accounted == set(), "does this act without being asked?  If so, put it through a dropout above"
    assert accounted - sends == set(), "these are gone"
