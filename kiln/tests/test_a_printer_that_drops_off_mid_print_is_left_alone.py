"""A printer that drops off the network in the middle of a print, and comes back still printing.

Kiln does some things without being asked: it watches a print and can pause or
cancel it, stops a printer that looks dangerous, cools heaters nobody is using,
and moves a queue along.  A silence says nothing about the print, so none of
them may tell the printer anything, or call the print over.
"""

from __future__ import annotations

import ast
import json
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

import kiln
from kiln import ending_watch, head_moves, print_monitor, server, speed_schedule_runner
from kiln.cli import main as cli_main
from kiln.events import EventBus
from kiln.heater_watchdog import HeaterWatchdog
from kiln.plugins import monitoring_tools
from kiln.print_health_monitor import MonitorPolicy, MonitorSession, PrintHealthMonitor
from kiln.print_watchdog import PrintWatchdog
from kiln.printers.base import (
    CodedPrintResult,
    JobProgress,
    JobResult,
    PrinterCapabilities,
    PrinterError,
    PrinterState,
    PrinterStatus,
    PrintResult,
    nothing_behind_state,
)
from kiln.queue import JobStatus, PrintQueue
from kiln.registry import PrinterRegistry
from kiln.scheduler import JobScheduler
from tests._a_printer_day import APrinterDay

PRINTING, PAUSED, OFFLINE = PrinterStatus.PRINTING, PrinterStatus.PAUSED, PrinterStatus.OFFLINE
EVERY_S = 15.0
FINISHED = PrinterState(state=PrinterStatus.IDLE, connected=True, last_job_result=JobResult.COMPLETED)
A_PICTURE = b"\xff\xd8\xff\xe0" + bytes(range(256)) * 2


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


@pytest.fixture(autouse=True)
def slept(clock, monkeypatch) -> None:
    """A wait costs no time and moves the clock on."""
    def sleep(seconds: float) -> None:
        clock.now += seconds

    monkeypatch.setattr(time, "sleep", sleep)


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


def the_warm_bed(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    """The bed Kiln keeps warm on a paused print, and the nozzle it heats back before a resume."""
    saved(printer, monkeypatch)
    printer.days = [PAUSED if day is PRINTING else day for day in printer.days]
    hold = server._PauseKeepAlive()
    monkeypatch.setattr(hold, "_loop", lambda _key, stop: stop.wait())      # each round is driven below
    hold.start(printer, 215.0, 60.0)
    key = hold._key(printer)
    stop = hold._entries[key]["stop_event"]
    for _ in range(len(printer.days)):
        clock.now += EVERY_S
        assert hold._reassert(key, stop), "the bed was left to go cold"
    assert hold.nozzle_for_resume(printer) == 215.0
    hold.stop(printer)
    assert set(printer.told) <= {"bed 60", "hotend 0"} and printer.told[-1] == "bed 60"
    printer.told.clear()
    return {}


def the_speed_by_layer(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    """A slower speed asked for from layer 50 up, on a print that is not there yet."""
    run = speed_schedule_runner.RunState(
        segments=speed_schedule_runner.parse_segments([{"from_layer": 50, "to_layer": 90, "speed_percent": 60}]),
        printer_name="voron", stop=looks(clock),
    )
    printer.days.append(FINISHED)
    speed_schedule_runner._loop(run, lambda: printer, EVERY_S)
    assert run.ended == "the print ended"
    return {}


def in_a_step(clock: Clock, wait: Callable[..., bool] | None = None) -> speed_schedule_runner.RunState:
    """A schedule whose slower speed is on the printer, in the middle of that step."""
    stop = looks(clock)
    stop.wait = wait or stop.wait
    return speed_schedule_runner.RunState(
        segments=speed_schedule_runner.parse_segments([{"from_layer": 1, "to_layer": 90, "speed_percent": 60}]),
        printer_name="voron", stop=stop, active_segment=0, speed=speed_schedule_runner.PrinterSpeed(on_it=60, own={60}),
    )


def the_speed_given_back(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    """The speed a step left on the printer, given back once its print has ended and not before."""
    def wait(timeout: float | None = None) -> bool:
        clock.now += timeout or 0.0
        assert printer.told == [], "the print was still going"
        return False

    printer.job = JobProgress(file_name="part.gcode", completion=40.0, current_layer=60)
    printer.days.append(FINISHED)
    run = in_a_step(clock, wait)
    speed_schedule_runner._loop(run, lambda: printer, EVERY_S)
    assert (run.ended, printer.told) == ("the print ended", ["gcode ['M220 S100']"])
    printer.told.clear()
    return {}


def the_first_layer_watch(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    policy = print_monitor.MonitorPolicy(
        first_layer_delay_seconds=int(EVERY_S), first_layer_check_count=len(printer.days),
        first_layer_interval_seconds=int(EVERY_S),
    )
    result = print_monitor.FirstLayerMonitor(printer, "voron", policy=policy).monitor()
    return {"outcome": "completed" if result.outcome == "passed" else result.outcome}


def the_first_layer_watch_by_camera(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    printer.capabilities = PrinterCapabilities(can_snapshot=True)
    printer.get_snapshot = lambda: A_PICTURE
    return the_first_layer_watch(printer, clock, monkeypatch)


def kiln_wait(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    """``kiln wait``, typed in a terminal."""
    monkeypatch.setattr(cli_main, "_get_adapter_from_ctx", lambda _ctx: printer)
    printer.days.append(FINISHED)
    out = CliRunner().invoke(cli_main.cli, ["wait", "--interval", str(EVERY_S), "--json"])
    said = json.loads(out.stdout)
    return {"outcome": (said.get("data") or {}).get("ended_as") or said["status"], "exit": out.exit_code}


ACT_ALONE: dict[str, Callable[..., dict[str, Any]]] = {
    "watch_print": the_print_watch, "health watch": the_health_watch, "safety stop": the_safety_stop,
    "idle heaters": the_idle_heaters, "queue": the_queue, "warm bed": the_warm_bed, "speed by layer": the_speed_by_layer,
    "speed given back": the_speed_given_back,
}
WATCH_ALONE: dict[str, Callable[..., dict[str, Any]]] = {
    "first layer": the_first_layer_watch, "first layer by camera": the_first_layer_watch_by_camera, "kiln wait": kiln_wait,
}
GONE = {
    "says it is offline": OFFLINE,
    "refuses Kiln": PrinterState(state=PrinterStatus.UNAUTHORIZED, connected=False),
    "takes no more connections": PrinterState(state=PrinterStatus.CONNECTION_LIMIT, connected=False),
    "read fails": PrinterError("no route to host"),
}


@pytest.mark.parametrize("looks_away", [1, 3, 20])
@pytest.mark.parametrize("gone", list(GONE))
@pytest.mark.parametrize("place", [*ACT_ALONE, *WATCH_ALONE])
def test_nothing_is_done_to_it(place: str, gone: str, looks_away: int, clock, kept, monkeypatch) -> None:
    printer = APrinterDay(*[PRINTING] * 5, *[GONE[gone]] * looks_away, *[PRINTING] * 5)
    if place == "watch_print":
        printer.days.append(FINISHED)
    said = (ACT_ALONE | WATCH_ALONE)[place](printer, clock, monkeypatch)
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
    watch = monitoring_tools._PrintWatcher("w", printer, "voron", poll_interval=int(EVERY_S))
    read_while_silent: list[bool] = []
    monkeypatch.setattr(monitoring_tools, "_print_figures", lambda _adapter: read_while_silent.append(watch._silent) or {})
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
    assert read_while_silent and not any(read_while_silent), "whoever asked waited on a printer that isn't answering"


@pytest.mark.parametrize("gone", list(GONE))
def test_a_watch_whose_time_runs_out_during_a_silence_says_so(gone: str, clock, kept, monkeypatch) -> None:
    printer = APrinterDay(*[PRINTING] * 3, GONE[gone])
    watch = monitoring_tools._PrintWatcher("w", printer, "voron", poll_interval=int(EVERY_S), timeout=int(EVERY_S * 8))
    watch._start_time, watch._stop_event = clock.now, looks(clock)
    watch._run()
    said = watch._result
    assert (said["outcome"], said["out_of_contact"], printer.told) == ("unknown", True, [])
    assert "hasn't been able to reach the printer for" in said["message"] and "nobody is watching" in said["message"]


def test_a_watch_whose_time_runs_out_on_a_printer_with_nothing_behind_it_says_why(clock, kept, monkeypatch) -> None:
    printer = APrinterDay(PRINTING, *[OFFLINE] * 3, nothing_behind_state("Klipper isn't running. Restart the printer."))
    watch = monitoring_tools._PrintWatcher("w", printer, "voron", poll_interval=int(EVERY_S), timeout=int(EVERY_S * 3))
    watch._start_time, watch._stop_event = clock.now, looks(clock)
    watch._run()
    assert "The print has most likely stopped. Klipper isn't running. Restart the printer." in watch._result["message"]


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


def test_kiln_wait_on_a_printer_that_stays_away_says_it_does_not_know(clock, kept, monkeypatch) -> None:
    printer = APrinterDay(*[PRINTING] * 5, OFFLINE)
    monkeypatch.setattr(cli_main, "_get_adapter_from_ctx", lambda _ctx: printer)
    began = clock.now
    out = CliRunner().invoke(cli_main.cli, ["wait", "--interval", str(EVERY_S)])
    assert "hasn't been able to reach the printer for about 15 minutes" in out.output, out.output
    assert "may still be running" in out.output and "failed" not in out.output
    assert out.exit_code == 4 and 14 * 60 < clock.now - began < 18 * 60


@pytest.mark.parametrize("gone", list(GONE))
def test_a_first_layer_nobody_could_look_at_is_said_never_passed(gone: str, clock, kept, monkeypatch) -> None:
    said = print_monitor.FirstLayerMonitor(APrinterDay(PRINTING, GONE[gone]), "voron").monitor()
    assert (said.success, said.outcome) == (False, "error")
    assert "couldn't reach the printer" in said.message and "may still be running" in said.message


def test_a_first_layer_seen_only_now_and_then_says_how_often(clock, kept, monkeypatch) -> None:
    printer = APrinterDay(PRINTING, OFFLINE, PRINTING, PRINTING, PRINTING)
    printer.capabilities = PrinterCapabilities(can_snapshot=True)
    printer.get_snapshot = lambda: A_PICTURE
    policy = print_monitor.MonitorPolicy(
        first_layer_delay_seconds=1, first_layer_check_count=3, first_layer_interval_seconds=1,
    )
    said = print_monitor.FirstLayerMonitor(printer, "voron", policy=policy).monitor()
    assert said.outcome == "passed" and "didn't answer 1 of the 3 times Kiln looked" in said.message


class ByTheClock(APrinterDay):
    """Prints, is out of reach for *away* seconds from *leaves_at*, and prints again."""

    def __init__(self, clock: Clock, gone: Any, *, leaves_at: float, away: float) -> None:
        super().__init__(PRINTING)
        self.clock, self.gone, self.began, self.leaves_at, self.away = clock, gone, clock.now, leaves_at, away

    def get_state(self) -> PrinterState:
        now = self.clock.now - self.began
        self.days = [self.gone if self.leaves_at <= now < self.leaves_at + self.away else PRINTING]
        return super().get_state()


@pytest.mark.parametrize("gone", list(GONE))
def test_how_a_print_ends_is_still_waited_for_after_a_long_silence(gone: str, clock, kept, monkeypatch) -> None:
    printer = ByTheClock(clock, GONE[gone], leaves_at=30.0, away=3600.0)
    ends_at = clock.now + 7200.0
    monkeypatch.setattr(ending_watch, "_keep_filming", lambda *_a: None)
    left = ending_watch.watch(
        "voron", 0, sleep=time.sleep, clock=clock, resolve=lambda _name: printer,
        pending=lambda _name: [{"created_at": 0}] if clock.now < ends_at else [],
    )
    assert left == "settled" and printer.told == []


@pytest.mark.parametrize("gone", list(GONE))
def test_the_log_of_a_prints_last_minutes_goes_on_through_a_silence(gone: str, clock, kept, monkeypatch) -> None:
    monkeypatch.setattr(head_moves, "END_STATE_EVERY_S", 0.0)
    over = head_moves._ended_reader(APrinterDay(PRINTING, GONE[gone], PRINTING, FINISHED))
    assert [over() for _ in range(4)] == [False, False, False, True]


@pytest.mark.parametrize("gone", ["says it is offline", "refuses Kiln", "takes no more connections"])
def test_a_wait_an_app_makes_says_contact_was_lost_and_to_ask_again(gone: str, clock, kept, monkeypatch) -> None:
    class Gone(APrinterDay):
        def get_job(self) -> JobProgress:
            raise PrinterError("no route to host")

    printer = Gone(GONE[gone])
    saved(printer, monkeypatch)
    said = server.await_print_completion(printer_name="voron", timeout=60)
    assert said["outcome"] == "unknown" and "may still be running" in said["message"], said
    assert "it may be back" in said["next"]


# -- it answers again with another print on it ----------------------------------


def on(
    file_name: str | None, percent: float, job_id: str | None = None, *, layer: int | None = None, doing: PrinterStatus = PRINTING,
) -> tuple[PrinterStatus, JobProgress]:
    return doing, JobProgress(file_name=file_name, completion=percent, job_id=job_id, current_layer=layer)


class OneAfterAnother(APrinterDay):
    """A day here is ``on(...)``, a reading, an error, or the seconds nobody
    looked for; ``cancels`` is what each cancel comes to, and ``told_about``
    what the printer was told with which file on it."""

    def __init__(self, *days: Any, cancels: tuple[Any, ...] = ()) -> None:
        super().__init__(*days)
        self.cancels = list(cancels)
        self.told_about: list[tuple[str | None, str]] = []

    def _told(self, what: str) -> Any:
        self.told_about.append((self.job.file_name, what))
        return super()._told(what)

    def pause_print(self) -> PrintResult:
        return self._told("pause")()

    def get_state(self) -> PrinterState:
        if isinstance(self.days[0], float):
            time.sleep(self.days.pop(0))
        if isinstance(self.days[0], tuple):
            state, self.job = self.days[0]
            self.days[0] = state
        return super().get_state()

    def cancel_print(self) -> PrintResult:
        if not self.cancels:
            return super().cancel_print()
        came_to = self.cancels.pop(0)
        self._told("cancel")()
        if isinstance(came_to, Exception):
            raise came_to
        return came_to


@pytest.mark.parametrize(("was", "now_on", "said_as"), [
    (("bracket.gcode",), [on("vase.gcode", 3.0), on("vase.gcode", 95.0)], "vase.gcode"),
    (("bracket.gcode",), [on("bracket.gcode", 2.0), on("bracket.gcode", 95.0)], "the same file"),
    (("bracket.gcode", "7"), [on("bracket.gcode", 95.0, "8")], "the same file"),
    ((None, "7"), [on(None, 95.0, "8")], "another print"),                  # a printer that numbers its prints and names none
], ids=["another file", "started over", "started over, with a number of its own", "another number"])
def test_nothing_asked_for_one_print_is_done_to_the_next(was, now_on, said_as, clock, kept, monkeypatch) -> None:
    file_name, *number = was
    printer = OneAfterAnother(on(file_name, 60.0, *number), on(file_name, 70.0, *number), *[OFFLINE] * 20, *now_on)
    said = the_print_watch(printer, clock, monkeypatch)             # asked to cancel at 90%
    assert printer.told == [] and said["another_print"] is True
    assert said_as in said["message"] and "doesn't know how the first one came out" in said["message"]
    assert "nobody is watching this print now" in said["message"]
    assert "completed" not in kept and "failed" not in kept


def the_queue_after_it(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    """The queue, when somebody starts a print of their own after the queue's."""
    queue = PrintQueue()
    running, waiting = queue.submit(FIRST, "voron"), queue.submit("next.gcode", "voron")
    queue.mark_starting(running)
    queue.mark_printing(running)
    scheduler = JobScheduler(queue, saved(printer, monkeypatch), EventBus(), max_retries=2)
    scheduler._clock = clock
    scheduler._active_jobs[running] = "voron"
    for _ in range(len(printer.days) + 3):
        clock.now += EVERY_S
        assert scheduler.tick()["failed"] == []
    assert queue.get_job(waiting).status is JobStatus.QUEUED
    return {"outcome": queue.get_job(running).metadata.get("ended_as")}


def the_warm_bed_after_it(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    """The bed kept warm for a paused print, and the nozzle heated back for it."""
    saved(printer, monkeypatch)
    hold = server._PauseKeepAlive()
    monkeypatch.setattr(hold, "_loop", lambda _key, stop: stop.wait())
    printer.get_state()
    hold.start(printer, 215.0, 60.0, job=printer.get_job())
    key = hold._key(printer)
    stop = hold._entries[key]["stop_event"]
    while hold._reassert(key, stop):
        clock.now += EVERY_S
    assert hold.nozzle_for_resume(printer) is None
    return {}


def the_speed_by_layer_after_it(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    run = speed_schedule_runner.RunState(
        segments=speed_schedule_runner.parse_segments([{"from_layer": 50, "to_layer": 90, "speed_percent": 60}]),
        printer_name="voron", stop=looks(clock),
    )
    speed_schedule_runner._loop(run, lambda: printer, EVERY_S)
    assert "different print" in run.ended
    return {}


def the_speed_given_back_after_it(printer: APrinterDay, clock: Clock, monkeypatch) -> dict[str, Any]:
    run = in_a_step(clock)
    speed_schedule_runner._loop(run, lambda: printer, EVERY_S)
    assert "different print" in run.ended and "changed nothing on it" in run.speed.said
    return {}


FIRST, NEXT = "part.gcode", "vase.gcode"
#: How the next print comes to be on the printer with Kiln none the wiser.
TAKES_ITS_PLACE = {
    "while the computer slept": [3 * 3600.0], "in a short dropout": [OFFLINE] * 2, "in a long one": [OFFLINE] * 20, "between two looks": [],
}


@pytest.mark.parametrize("how", list(TAKES_ITS_PLACE))
@pytest.mark.parametrize("next_is", ["printing", "paused"])
@pytest.mark.parametrize("place", [*ACT_ALONE, *WATCH_ALONE])
def test_what_was_asked_for_one_print_never_reaches_the_next(place: str, next_is: str, how: str, clock, kept, monkeypatch) -> None:
    doing = PAUSED if place == "warm bed" else PRINTING
    printer = OneAfterAnother(
        *[on(FIRST, 60.0 + n, layer=10 + n, doing=doing) for n in range(3)], *TAKES_ITS_PLACE[how],
        *[on(NEXT, percent, layer=60, doing=PAUSED if next_is == "paused" else PRINTING) for percent in (1.0, 2.0, 92.0, 95.0)],
    )
    after_it = {
        "queue": the_queue_after_it, "warm bed": the_warm_bed_after_it, "speed by layer": the_speed_by_layer_after_it,
        "speed given back": the_speed_given_back_after_it,
    }
    said = (ACT_ALONE | WATCH_ALONE | after_it)[place](printer, clock, monkeypatch)
    assert [what for file, what in printer.told_about if file == NEXT] == []
    if "outcome" in said and not place.startswith("first layer"):      # that watch says what it saw, never how a print ended
        assert said["outcome"] == "unknown", said
    assert set(kept) <= {"unknown"}


@pytest.mark.parametrize("away", [1, 20])
def test_the_same_print_is_still_canceled_where_it_was_asked_to_be(away: int, clock, kept, monkeypatch) -> None:
    printer = OneAfterAnother(on("bracket.gcode", 60.0), *[OFFLINE] * away, on("/sd/Bracket.gcode", 80.0), on("bracket.gcode", 91.0))
    said = the_print_watch(printer, clock, monkeypatch)
    assert (said["outcome"], printer.told) == ("auto_cancelled", ["cancel"])


def test_a_print_with_its_own_number_is_the_same_one_whatever_its_progress_says(clock, kept, monkeypatch) -> None:
    printer = OneAfterAnother(on("bracket.gcode", 60.0, "7"), *[OFFLINE] * 20, on("bracket.gcode", 40.0, "7"), on("bracket.gcode", 91.0, "7"))
    said = the_print_watch(printer, clock, monkeypatch)
    assert (said["outcome"], printer.told) == ("auto_cancelled", ["cancel"])


def test_a_print_that_ended_in_the_silence_is_said_by_its_own_ending(clock, kept, monkeypatch) -> None:
    printer = OneAfterAnother(on("bracket.gcode", 80.0), *[OFFLINE] * 20, FINISHED)
    said = the_print_watch(printer, clock, monkeypatch)
    assert (said["outcome"], printer.told) == ("completed", [])


# -- a cancel that does not get through ----------------------------------------

REFUSED = PrintResult(success=False, message="The printer can't cancel while it is changing filament.")
NOT_REACHED = PrinterError("Kiln couldn't reach the printer.")
NO_ANSWER = PrinterError("Kiln asked the printer to cancel, and it didn't answer.", code="SENT_ONCE_NO_ANSWER")


@pytest.mark.parametrize(("came_to", "why"), [(REFUSED, "changing filament"), (NOT_REACHED, "couldn't reach the printer")])
def test_a_cancel_that_does_not_get_through_is_said_and_tried_again(came_to, why, clock, kept, monkeypatch) -> None:
    printer = OneAfterAnother(on("bracket.gcode", 91.0), cancels=(came_to, came_to))
    watch = monitoring_tools._PrintWatcher("w", printer, "voron", poll_interval=int(EVERY_S), cancel_at_percent=90.0)
    monkeypatch.setattr(monitoring_tools, "_print_figures", lambda _adapter: {})
    heard: list[dict[str, Any]] = []

    def wait(timeout: float | None = None) -> bool:
        clock.now += timeout or 0.0
        heard.append(watch.status())
        return False

    watch._start_time, watch._stop_event = clock.now, SimpleNamespace(is_set=lambda: False, wait=wait, set=lambda: None)
    watch._run()
    assert [said["finished"] for said in heard] == [False, False]
    assert all(why in said["message"] and "Kiln keeps trying" in said["message"] for said in heard)
    assert (watch._result["outcome"], printer.told) == ("auto_cancelled", ["cancel"] * 3)


def test_a_cancel_the_printer_may_have_got_is_given_time_before_another(clock, kept, monkeypatch) -> None:
    printer = OneAfterAnother(*[on("bracket.gcode", 91.0)] * 40, cancels=(NO_ANSWER,))
    began = clock.now
    said = the_print_watch(printer, clock, monkeypatch)
    assert (said["outcome"], printer.told) == ("auto_cancelled", ["cancel", "cancel"])
    assert clock.now - began >= 120.0


def test_a_print_that_finished_uncanceled_says_so(clock, kept, monkeypatch) -> None:
    printer = OneAfterAnother(on("bracket.gcode", 91.0), on("bracket.gcode", 95.0), FINISHED, cancels=(NOT_REACHED, NOT_REACHED))
    said = the_print_watch(printer, clock, monkeypatch)
    assert said["outcome"] == "completed" and printer.told == ["cancel"] * 2
    assert "tried to cancel the print at 95%" in said["message"] and "couldn't reach the printer" in said["message"]


def test_a_printer_that_can_only_pause_is_told_once_and_the_watch_says_what_it_did(clock, kept, monkeypatch) -> None:
    held = CodedPrintResult(
        success=False, message="This printer can't cancel. Kiln paused it; press Stop print on its screen.",
        code="CANCEL_UNSUPPORTED_PAUSED_INSTEAD",
    )
    printer = OneAfterAnother(on("bracket.gcode", 91.0), on("bracket.gcode", 91.0, doing=PAUSED), cancels=(held, held))
    said = the_print_watch(printer, clock, monkeypatch)
    assert (said["outcome"], printer.told) == ("paused", ["cancel"])
    assert "press Stop print on its screen" in said["message"] and "cancel_print" not in said["message"]


@pytest.mark.parametrize("ending", ["still printing", "finished"])
def test_a_watch_whose_time_ran_out_in_a_silence_asks_once_more(ending: str, clock, kept, monkeypatch) -> None:
    last = FINISHED if ending == "finished" else on("bracket.gcode", 42.0)
    printer = OneAfterAnother(on("bracket.gcode", 41.0), on("bracket.gcode", 41.5), 200.0, last)
    watch = monitoring_tools._PrintWatcher("w", printer, "voron", poll_interval=int(EVERY_S), timeout=100)
    watch._start_time, watch._stop_event = clock.now, looks(clock)
    watch._run()
    assert watch._result["outcome"] == ("completed" if ending == "finished" else "timeout"), watch._result
    assert not watch._result.get("out_of_contact")


# -- a queued print whose printer leaves Kiln ------------------------------------


def _printing_job(printer: APrinterDay, clock: Clock, monkeypatch) -> tuple[PrinterRegistry, PrintQueue, JobScheduler, str]:
    queue, registry = PrintQueue(), saved(printer, monkeypatch)
    job = queue.submit("part.gcode", "voron")
    queue.mark_starting(job)
    queue.mark_printing(job)
    scheduler = JobScheduler(queue, registry, EventBus(), max_retries=2)
    scheduler._clock = clock
    scheduler._active_jobs[job] = "voron"
    return registry, queue, scheduler, job


def test_a_print_on_a_printer_removed_from_kiln_is_not_started_when_it_is_set_up_again(clock, kept, monkeypatch) -> None:
    printer = APrinterDay(PRINTING)
    registry, queue, scheduler, job = _printing_job(printer, clock, monkeypatch)
    scheduler.tick()
    registry.unregister("voron")
    scheduler.tick()
    printer.days = [PrinterStatus.IDLE]
    registry.register("voron", printer)
    for _ in range(20):
        clock.now += EVERY_S
        scheduler.tick()
    assert (queue.get_job(job).status, printer.told) == (JobStatus.FAILED, [])
    assert "no longer registered in Kiln" in queue.get_job(job).error


def test_a_print_on_a_printer_that_is_renamed_is_still_watched_to_its_end(clock, kept, monkeypatch) -> None:
    printer = APrinterDay(PRINTING)
    registry, queue, scheduler, job = _printing_job(printer, clock, monkeypatch)
    scheduler.tick()
    registry.rename("voron", "garage")
    queue.follow_rename("voron", "garage")
    assert scheduler.tick()["failed"] == [] and queue.get_job(job).status is JobStatus.PRINTING
    printer.days = [FINISHED]
    scheduler.tick()
    assert queue.get_job(job).status is JobStatus.COMPLETED and printer.told == []


# -- every place that can act alone goes through a dropout ---------------------

#: Every function outside the adapters that sends a printer something, and who asked for it.
#: One that nobody asks names its place in the test above, or why it needs none.
NOBODY_ASKED = {
    "heater_watchdog.py::HeaterWatchdog._tick": "idle heaters",
    "plugins/monitoring_tools.py::_PrintWatcher._cancelled": "watch_print",
    "print_health_monitor.py::PrintHealthMonitor._honor_auto_pause": "health watch",
    "print_health_monitor.py::PrintHealthMonitor._maybe_auto_cancel": "health watch",
    "print_watchdog.py::PrintWatchdog._command_stop": "safety stop",
    "scheduler.py::JobScheduler.tick": "queue",
    "server.py::_PauseKeepAlive._reassert": "warm bed",
    "speed_schedule_runner.py::PrinterSpeed.set": "speed by layer",
    "speed_schedule_runner.py::_not_taken": "speed given back",
    # It starts a file only on a printer that says it is idle.
    "cli/main.py::ingest_watch_cmd._dispatch_pending": "",
    # A stop button or a door switch says stop, whatever the printer reads.
    "emergency.py::EmergencyCoordinator.update_interlock": "",
}
A_PERSON_ASKED = {
    "cli/main.py": {
        "cancel", "emergency_stop_cmd", "gcode", "generate_and_print_cmd", "pause", "print_cmd", "resume", "slice", "speed",
        "temp",
    },
    "emergency.py": {
        "EmergencyCoordinator._send_emergency_gcode", "EmergencyCoordinator._stop_one_of_fleet", "emergency_stop",
    },
    "level_bed.py": {"_carry_out", "_floor"},
    "pipelines.py": {"calibrate", "quick_print._start_print", "reslice_and_print._start_print"},
    "plate_yes.py": {"start"},
    "plugins/generation_ai_tools.py": {"_GenerationAIToolsPlugin.register.generate_and_print"},
    "plugins/monitoring_tools.py": {
        "_MonitoringToolsPlugin.register.monitor_print_vision", "_MonitoringToolsPlugin.register.start_monitored_print",
    },
    "plugins/slicer_tools.py": {"_SlicerToolsPlugin.register.slice_and_print"},
    "plugins/smart_print_tools.py": {"_SmartPrintToolsPlugin.register.retry_print_with_fix"},
    "server.py": {
        "_begin_resume_reheat", "_cancel_print_on", "_pause_print_on", "_reheat_before_resume", "_reheat_before_resume.give_up",
        "_resume_print_on", "_set_speed_percent", "_set_speed_preset", "download_and_upload", "emergency_stop",
        "emergency_trip_input", "pause_print", "print_plate_object", "send_gcode", "set_temperature", "start_print",
    },
    "speed_schedule_runner.py": {"set_speed"},
}
SENDS = {
    "pause_print", "cancel_print", "emergency_stop", "resume_print", "start_print", "send_gcode", "set_tool_temp", "set_bed_temp",
    "_pause_print_on", "set_speed", "set_speed_profile",
}


def senders() -> set[str]:
    root = Path(kiln.__file__).parent
    found: set[str] = set()

    def look(node: ast.AST, where: str, inside: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            used = child.attr if isinstance(child, ast.Attribute) else child.id if isinstance(child, ast.Name) else None
            if used in SENDS:
                found.add(f"{where}::{'.'.join(inside)}")
            look(child, where, (*inside, child.name) if named else inside)

    for file in root.rglob("*.py"):
        where = file.relative_to(root).as_posix()
        if not where.startswith("printers/") and "/data/" not in where:
            look(ast.parse(file.read_text(encoding="utf-8")), where, ())
    return found


def test_every_place_that_can_tell_a_printer_something_is_accounted_for() -> None:
    asked = {f"{where}::{name}" for where, names in A_PERSON_ASKED.items() for name in names}
    assert senders() - asked - set(NOBODY_ASKED) == set(), "does this act without being asked?  If so, put it through a dropout above"
    assert (asked | set(NOBODY_ASKED)) - senders() == set(), "these are gone"
    assert asked & set(NOBODY_ASKED) == set()
    assert {place for place in NOBODY_ASKED.values() if place} == set(ACT_ALONE)
