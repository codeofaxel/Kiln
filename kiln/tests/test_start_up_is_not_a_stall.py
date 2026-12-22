"""A printer working through its own start-up is not a stalled print.

The replay is the start of a real five-tool print: seventeen minutes at 0%
and layer 0, while the printer states the step it is on
(``tests/data/bambu_five_tool_start_up_reports.json``).  Every check that can
call a print stalled is run over it: the background watch, the status
warning, the print watchdog and the health session.  The other half holds
them to a print that really has stopped, which each still catches.
"""

from __future__ import annotations

import ast
import json
import re
import time as _real_time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

import kiln.server  # noqa: F401  (registers the tool plugins)
from kiln.plugins import monitoring_tools
from kiln.printers import progress_motion as pm
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import JobProgress, PrinterCapabilities, PrinterState, PrinterStatus

DATA = Path(__file__).parent / "data"
REPORTS: list[list[Any]] = json.loads((DATA / "bambu_five_tool_start_up_reports.json").read_text())
SRC = Path(kiln.server.__file__).parent
MINUTE = 60.0
#: One step of a start-up is given half an hour.
STEP_LIMIT = 30 * MINUTE
#: Where the print reaches its first layer.
FIRST_LAYER_AT = next(at for at, seen in REPORTS if seen.get("layer_num") == 1)


class Clock:
    """The one clock every module under test reads."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    shim = SimpleNamespace(
        time=lambda: 1_000_000.0 + clock.now, monotonic=clock, sleep=lambda _s: None,
        strftime=_real_time.strftime, localtime=_real_time.localtime,
    )
    for module in (monitoring_tools, pm):
        monkeypatch.setattr(module, "time", shim)
    pm.reset_progress_observations()
    yield clock
    pm.reset_progress_observations()


def _replaying(clock: Clock, reports: list[list[Any]] = REPORTS) -> BambuAdapter:
    """A real adapter whose printer has sent everything up to ``clock.now``."""
    adapter = BambuAdapter(
        host="192.0.2.44", access_code="12345678", serial="33100A000000001", timeout=2, printer_model="bambu_p3c",
    )

    def status() -> dict[str, Any]:
        seen: dict[str, Any] = {"subtask_name": "start.3mf"}
        for at, changed in reports:
            if at > clock.now:
                break
            seen.update(changed)
        return seen

    adapter._get_cached_status = status  # type: ignore[method-assign]
    adapter._gcode_state_age_locked = lambda: 1.0  # type: ignore[method-assign]
    adapter.get_snapshot = lambda: None  # type: ignore[method-assign]
    return adapter


def _watch(adapter: Any, clock: Clock, *, bus: Any = None, **kw: Any) -> dict[str, Any]:
    """Run a whole background watch on the test's clock and return how it ended."""
    watcher = monitoring_tools._PrintWatcher("w1", adapter, "bench", poll_interval=15, event_bus=bus, **kw)
    watcher._start_time = 1_000_000.0 + clock.now

    def wait(seconds: float) -> bool:
        clock.now += seconds
        return False

    watcher._stop_event = SimpleNamespace(is_set=lambda: False, wait=wait)
    watcher._run()
    assert watcher._result is not None
    return watcher._result


def _without_the_door(reports: list[list[Any]]) -> list[list[Any]]:
    """The same start with the nine seconds the door was open left out."""
    door = next(i for i, (_, seen) in enumerate(reports) if seen.get("gcode_state") == "PAUSE")
    shut = next(i for i, (_, seen) in enumerate(reports) if i > door and seen.get("gcode_state") == "RUNNING")
    return reports[:door] + reports[shut + 1:]


def _health_session(phm: Any) -> tuple[Any, Any]:
    monitor = phm.PrintHealthMonitor()
    session = phm.MonitorSession(session_id="s", printer_name="bench", job_id="j", policy=phm.MonitorPolicy())
    monitor._sessions["s"], monitor._stall_state["s"] = session, phm._StallTracker()
    return monitor, session


class TestTheRealStartUp:
    def test_the_watch_stays_through_to_the_first_layer(self, clock):
        result = _watch(_replaying(clock, _without_the_door(REPORTS)), clock, timeout=int(FIRST_LAYER_AT + 30))
        assert result["outcome"] == "timeout", result.get("message")
        assert result["final_state"]["state"] == "printing"

    def test_the_status_warning_stays_quiet(self, clock):
        adapter = _replaying(clock, _without_the_door(REPORTS))
        while clock.now < FIRST_LAYER_AT + 60:
            assert pm.progress_stall_note(adapter, adapter.get_state(), adapter.get_job()) is None, clock.now
            clock.now += 30

    def test_the_print_watchdog_raises_nothing(self, clock):
        from kiln.print_watchdog import PrintWatchdog

        said: list[Any] = []
        adapter = _replaying(clock, _without_the_door(REPORTS))
        adapter.get_state = lambda real=adapter.get_state: _with_chamber_fan(real(), 0)  # type: ignore[method-assign]
        dog = PrintWatchdog(adapter=adapter, on_anomaly=said.append, time_fn=clock)
        while clock.now < FIRST_LAYER_AT - 5:
            assert dog.step() is None, clock.now
            clock.now += 5
        assert [flag.rule for flag in said] == []

    def test_a_health_session_does_not_call_it_stalled(self, clock):
        from kiln import print_health_monitor as phm

        monitor, session = _health_session(phm)
        adapter = _replaying(clock, _without_the_door(REPORTS))
        while clock.now < FIRST_LAYER_AT + 60:
            job = adapter.get_job()
            sample = pm.sample_from(adapter.get_state(), job)
            assert monitor._check_stall("s", job.completion or 0.0, sample=sample) is None
            clock.now += 30
        assert session.status is phm.MonitorStatus.MONITORING

    def test_a_moving_picture_is_not_broken_telemetry(self, clock):
        """The head moves in front of the camera at 0%: nothing is printed yet, and nothing is wrong."""
        adapter = _replaying(clock, _without_the_door(REPORTS))
        frames = iter(bytes([n % 251]) * 200 for n in range(10_000))
        adapter.get_snapshot = lambda: next(frames)
        bus = mock.MagicMock()
        with mock.patch("kiln.printers.base.adapter_has_camera", return_value=True):
            result = _watch(adapter, clock, bus=bus, timeout=int(FIRST_LAYER_AT - 60), max_snapshots=10_000)
        assert result["snapshots"] and not any(s.get("telemetry_mismatch") for s in result["snapshots"])
        seen = [c.args[1] for c in bus.publish.call_args_list if "snapshot_b64" in c.args[1]]
        assert seen and all(e["before_first_layer"] and e["time_since_last_progress_seconds"] < 45 for e in seen)


def _with_chamber_fan(state: PrinterState, speed: int) -> PrinterState:
    state.chamber_fan_speed = speed
    return state


class _Printer:
    """A printer of any make: a state and a job that a test moves by hand."""

    name = "bench"

    def __init__(self, clock: Clock, state=None, job=None) -> None:
        self.clock, self._state, self._job = clock, state or (lambda t: {}), job or (lambda t: {})
        self.capabilities = PrinterCapabilities(can_snapshot=False)

    def get_state(self) -> PrinterState:
        return PrinterState(**{"connected": True, "state": PrinterStatus.PRINTING, **self._state(self.clock.now)})

    def get_job(self) -> JobProgress:
        return JobProgress(**{"file_name": "part.gcode", "completion": 0.0, **self._job(self.clock.now)})


class TestAPrintThatReallyStopped:
    """Each of these still ends the watch as stalled, and says so."""

    def test_stuck_in_one_start_up_step(self, clock):
        """The printer never leaves its tool line-up: caught when that step has had its half hour."""
        lineup = next(at for at, seen in REPORTS if seen.get("stg_cur") == 39)
        stuck = [e for e in _without_the_door(REPORTS) if e[0] <= lineup]
        result = _watch(_replaying(clock, stuck), clock, timeout=4 * 3600)
        assert result["outcome"] == "stalled"
        assert STEP_LIMIT <= result["stall_duration_seconds"] < STEP_LIMIT + 60
        assert "the printer's own start-up, before the first layer" in result["message"]

    @pytest.mark.parametrize(
        "job",
        [
            {"completion": 40.0, "current_layer": 12},
            {"completion": 0.0, "current_layer": 1},
            {"completion": 40.0},
        ],
    )
    def test_frozen_mid_print(self, clock, job):
        result = _watch(_Printer(clock, job=lambda t: job), clock)
        assert result["outcome"] == "stalled" and 600 <= result["stall_duration_seconds"] <= 630

    def test_a_countdown_that_moved_once_does_not_hide_it(self, clock):
        """The countdown ticks for a minute, then everything stops."""
        printer = _Printer(clock, job=lambda t: {
            "completion": 40.0, "current_layer": 12, "print_time_left_seconds": 3600 - 60 * min(int(t // 60), 1),
        })
        verdict = None
        while clock.now < 20 * MINUTE:
            verdict = pm.observe_progress(printer, printer.get_state(), printer.get_job())
            clock.now += 30
        assert verdict is not None and verdict.stalled

    def test_an_estimate_that_only_grows_is_not_a_countdown(self, clock):
        """Time left worked out from time gone rises for as long as a print is stuck."""
        printer = _Printer(clock, job=lambda t: {
            "completion": 40.0, "current_layer": 12, "print_time_left_seconds": int(3600 + t * 1.5),
        })
        assert _watch(printer, clock)["outcome"] == "stalled"
        clock.now, verdict = 0.0, None
        while clock.now < 20 * MINUTE:
            verdict = pm.observe_progress(printer, printer.get_state(), printer.get_job())
            clock.now += 30
        assert verdict is not None and verdict.stalled

    def test_a_printer_that_went_silent(self, clock):
        printer = _Printer(
            clock, state=lambda t: {"state_age_seconds": t, "state_stale_after_seconds": 60.0},
            job=lambda t: {"completion": 40.0, "current_layer": 12},
        )
        result = _watch(printer, clock)
        assert result["outcome"] == "stalled" and "no fresh report" in result["message"]

    def test_a_health_session_says_it_and_goes_on_watching(self, clock, monkeypatch):
        from kiln import print_health_monitor as phm

        bus = mock.MagicMock()
        monkeypatch.setattr("kiln.server._get_event_bus", lambda: bus)
        monitor, session = _health_session(phm)
        layer = {"current_layer": 12}
        printer = _Printer(clock, job=lambda t: {"completion": 40.0, **layer})

        def look() -> Any:
            return monitor._check_stall("s", 40.0, sample=pm.sample_from(printer.get_state(), printer.get_job()))

        alerts = []
        while clock.now < 20 * MINUTE:
            alerts.append(look())
            clock.now += 30
        said = [a for a in alerts if a]
        assert len(said) == 1 and bus.publish.call_count == 1
        assert "still checking" in said[0]["message"]
        assert session.status is phm.MonitorStatus.STALLED and session.is_watching
        assert monitor.list_sessions(watching=True) == [session]
        assert session.issues[-1]["auto_pause_triggered"] is False, "nothing was paused"
        layer["current_layer"] = 13
        look()
        assert session.status is phm.MonitorStatus.MONITORING

    def test_a_paused_or_idle_printer_is_not_stalled(self, clock):
        from kiln import print_health_monitor as phm

        for still in (PrinterStatus.PAUSED, PrinterStatus.IDLE):
            monitor, session = _health_session(phm)
            printer = _Printer(clock, state=lambda t, still=still: {"state": still}, job=lambda t: {"completion": 40.0})
            for _ in range(60):
                sample = pm.sample_from(printer.get_state(), printer.get_job())
                assert monitor._check_stall("s", 40.0, sample=sample) is None
                clock.now += 30


class TestPrintersThatStateNoStep:
    def test_a_warming_bed_is_work_and_a_warm_one_is_not(self, clock):
        """25 to 100 degrees in fifteen minutes at 0%, then nothing."""
        printer = _Printer(clock, state=lambda t: {
            "bed_temp_target": 100.0, "bed_temp_actual": min(100.0, 25.0 + t / 12),
        })
        result = _watch(printer, clock)
        assert result["outcome"] == "stalled"
        assert result["elapsed_seconds"] > 15 * MINUTE + 540

    def test_cooling_with_the_heater_off_is_not_work(self, clock):
        printer = _Printer(clock, state=lambda t: {
            "tool_temp_target": 0.0, "tool_temp_actual": max(30.0, 220.0 - t / 5),
        }, job=lambda t: {"completion": 40.0})
        assert _watch(printer, clock)["stall_duration_seconds"] <= 630

    def test_a_print_clock_that_has_not_begun_is_not_lagging(self, clock, monkeypatch):
        """A printer that starts its print clock at the first extrusion shows
        zero all through its warm-up."""
        from kiln import server

        elapsed = {"seconds": 0}
        printer = _Printer(clock, job=lambda t: {"print_time_seconds": elapsed["seconds"]})
        monkeypatch.setattr(server, "_get_adapter", lambda *a, **k: printer)
        monkeypatch.setattr(server, "_MONITOR_ELAPSED_HISTORY", {})
        now = {"at": _real_time.time()}
        monkeypatch.setattr(_real_time, "time", lambda: now["at"])
        for _ in range(3):
            assert "Telemetry may be stale" not in str(server.monitor_print(include_snapshot=False))
            now["at"] += 60
        elapsed["seconds"] = 100
        server.monitor_print(include_snapshot=False)
        now["at"] += 60
        assert "Telemetry may be stale" in str(server.monitor_print(include_snapshot=False)), "a clock that stuck is said"


class TestTheMovingPictureFlag:
    """A picture that changes is every healthy print; only counters that stand
    still far longer than a healthy print's make it worth a look."""

    def _pictures(self, clock, job, **kw):
        printer = _Printer(clock, job=job)
        printer.capabilities = PrinterCapabilities(can_snapshot=True)
        frames = iter(bytes([n % 251]) * 200 for n in range(10_000))
        printer.get_snapshot = lambda: next(frames)
        return _watch(printer, clock, max_snapshots=10_000, **kw)["snapshots"]

    def test_a_four_hour_print_counting_whole_percents_and_minutes_is_never_flagged(self, clock):
        total = 4 * 3600

        def job(t: float) -> dict[str, Any]:
            counted = t - min(t % 3600, 120)  # a filament change an hour, two minutes long
            return {
                "completion": float(int(100 * counted / total)), "current_layer": 1 + int(counted // 240),
                "print_time_left_seconds": 60 * int((total - counted) // 60),
            }

        shots = self._pictures(clock, job, timeout=total - 60)
        assert len(shots) > 200 and not any(s.get("telemetry_mismatch") for s in shots)

    def test_counters_that_stopped_are_flagged_before_the_watch_gives_up(self, clock):
        shots = self._pictures(clock, lambda t: {"completion": 40.0, "current_layer": 12})
        assert [s.get("telemetry_mismatch", False) for s in shots].count(True) >= 3


class TestAWatchThatEndsSaysSo:
    def test_nobody_is_watching_and_how_to_start_again(self, clock):
        printer = _Printer(clock, job=lambda t: {"completion": 40.0})
        bus = mock.MagicMock()
        for result in (_watch(printer, clock, bus=bus), _watch(printer, clock, timeout=60)):
            assert "nobody is watching this print now" in result["watch_ended"]
            assert "`watch_print`" in result["watch_ended"] and result["watch_ended"] in result["message"]
        ended = [c.args[1] for c in bus.publish.call_args_list if c.args[1].get("outcome") == "stalled"]
        assert ended and "nobody is watching" in ended[0]["message"]

    def test_what_is_still_watching_is_named(self, clock, monkeypatch):
        from kiln import server

        printer = _Printer(clock, job=lambda t: {"completion": 40.0})
        dog = SimpleNamespace(_adapter=printer, status=lambda: {"running": True})
        monkeypatch.setattr(server, "_print_watchdogs", {"the bench printer": dog})
        said = _watch(printer, clock)["watch_ended"]
        assert "print watchdog" in said and "nobody" not in said

    def test_a_print_that_ended_owes_no_such_line(self, clock):
        printer = _Printer(clock, state=lambda t: {"state": PrinterStatus.IDLE}, job=lambda t: {"completion": 100.0})
        result = _watch(printer, clock)
        assert result["outcome"] == "completed" and "watch_ended" not in result


def test_a_health_check_reads_progress_from_a_real_printer(clock, monkeypatch):
    """The progress a session's stall rule reads is there on a real adapter."""
    from kiln import print_health_monitor as phm

    clock.now = FIRST_LAYER_AT + 30
    adapter = _replaying(clock)
    monkeypatch.setattr("kiln.server._get_registry", lambda: SimpleNamespace(get=lambda _name: adapter))
    report = phm.PrintHealthMonitor().check_health("bench")
    assert [m.current_value for m in report.metrics if m.metric_name == "print_progress"]
    assert report.progress_sample is not None and report.progress_sample.layer == 1


# ---------------------------------------------------------------------------
# The class: one rule for every stall check, and no advice to cancel
# ---------------------------------------------------------------------------

_SAYS_STALLED = re.compile(r"\bstalled\b|no progress|not actually moved", re.IGNORECASE)


def _sentences() -> list[tuple[str, str]]:
    """Every string a person could be shown, an f-string read as one, docstrings left out."""
    out = []
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if not _SAYS_STALLED.search(text):
            continue
        tree = ast.parse(text)
        docs = {
            id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body and isinstance(node.body[0], ast.Expr)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                out.append((path.name, "".join(v.value for v in node.values if isinstance(v, ast.Constant))))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                out.append((path.name, node.value))
    return out


def test_no_stall_sentence_suggests_cancelling():
    said = [(name, text) for name, text in _sentences() if _SAYS_STALLED.search(text) and len(text) > 60]
    assert {"print_health_monitor.py", "monitoring_tools.py", "progress_motion.py"} <= {name for name, _ in said}
    assert [(n, t) for n, t in said if "cancel" in t.lower()] == []


def test_every_stall_check_judges_by_the_shared_rule():
    """Whoever says "stalled" got it from :mod:`kiln.printers.progress_motion`."""
    readers = {"observe_progress", "progress_stall_note", "ProgressClock"}
    for name in ("print_watchdog.py", "scheduler.py", "server.py", "print_health_monitor.py", "plugins/monitoring_tools.py"):
        used = {n.id for n in ast.walk(ast.parse((SRC / name).read_text(encoding="utf-8"))) if isinstance(n, ast.Name)}
        assert used & readers, f"{name} judges a stall on its own"


def test_the_fixture_names_no_printer():
    assert {key for _, seen in REPORTS for key in seen} <= {
        "gcode_state", "stg", "stg_cur", "layer_num", "total_layer_num", "mc_percent", "mc_remaining_time",
        "nozzle_temper", "nozzle_target_temper", "bed_temper", "bed_target_temper", "print_error", "hms",
    }
