"""A heater that is off, warming up or cooling to a lowered setting is not drift.

Every door that judges a heater (the health check, the monitor loop, the
one-shot print health tool, the MCP health check and the ``kiln monitor``
lines) reads one shared heater rule.  A heater that reached its setting
and then moves away from it still warns, and pauses the print when it
moves far.
"""

from __future__ import annotations

import os
import threading
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import kiln.print_health_monitor as phm
from kiln.print_health_monitor import (
    HealthMetric,
    HealthSeverity,
    MonitorPolicy,
    MonitorSession,
    MonitorStatus,
    PrinterHealthReport,
    PrintHealthMonitor,
    PrintPhase,
)
from kiln.print_watchdog import (
    DEFAULT_NO_RISE_TIMEOUT_S,
    DEFAULT_WARMUP_TIMEOUT_S,
    HEATING_RISE_C,
    MIN_ACTIVE_TARGET_C,
)
from kiln.printers.base import JobProgress, PrinterState, PrinterStatus

OK = HealthSeverity.OK
WARNING = HealthSeverity.WARNING
CRITICAL = HealthSeverity.CRITICAL

PRINTER = "workshop"
START = 1_000.0
DAY = 24 * 3600.0
PROBLEM = "The heater or its temperature sensor may have a problem."


def _reading(
    tool: float | None = None,
    tool_target: float | None = None,
    bed: float | None = None,
    bed_target: float | None = None,
    *,
    state: PrinterStatus = PrinterStatus.PRINTING,
) -> PrinterState:
    return PrinterState(
        connected=True,
        state=state,
        tool_temp_actual=tool,
        tool_temp_target=tool_target,
        bed_temp_actual=bed,
        bed_temp_target=bed_target,
    )


def _metric(report: PrinterHealthReport, name: str = "hotend_temperature") -> HealthMetric:
    return next(m for m in report.metrics if m.metric_name == name)


def _states(metrics: list[HealthMetric]) -> list[Any]:
    return [m.heater_state for m in metrics]


class _Clock:
    """A clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


class _Printer:
    """A printer that reports the reading the test gives it."""

    def __init__(self) -> None:
        self.reading = _reading()
        self.cancelled = 0

    def get_state(self) -> PrinterState:
        return self.reading

    def cancel_print(self) -> None:
        self.cancelled += 1


class _Registry:
    def __init__(self, printers: dict[str, _Printer]) -> None:
        self._printers = printers

    def get(self, name: str) -> _Printer:
        return self._printers[name]


class _Bench:
    """One health monitor, a table of stand-in printers and a hand-moved clock."""

    def __init__(self, monitor: PrintHealthMonitor, printers: dict[str, _Printer], clock: _Clock) -> None:
        self.monitor = monitor
        self.printers = printers
        self.clock = clock

    def check(
        self, reading: PrinterState, *, at: float | None = None, printer: str = PRINTER
    ) -> PrinterHealthReport:
        if at is not None:
            self.clock.now = START + at
        self.printers.setdefault(printer, _Printer()).reading = reading
        return self.monitor.check_health(printer)

    def walk(
        self, readings: list[PrinterState], *, step: float = 30.0, name: str = "hotend_temperature"
    ) -> list[HealthMetric]:
        seen: list[HealthMetric] = []
        for i, reading in enumerate(readings):
            if i:
                self.clock.now += step
            seen.append(_metric(self.check(reading), name))
        return seen

    def loop(
        self, readings: list[PrinterState], *, policy: MonitorPolicy, step: float = 30.0
    ) -> MonitorSession:
        """Run the real monitor loop, one check per reading."""
        session = MonitorSession(session_id="loop", printer_name=PRINTER, job_id="job-1", policy=policy)
        self.monitor._sessions[session.session_id] = session
        self.monitor._stall_state[session.session_id] = phm._StallTracker()
        self.monitor._emergency_state[session.session_id] = phm._EmergencyTracker()
        # The failure warning is its own detector, not the heater rule.
        self.monitor._maybe_record_predictive_signals = lambda _session: None
        queue = list(readings)
        printer = self.printers[PRINTER]
        printer.reading = queue.pop(0)

        def _next_reading(_report: PrinterHealthReport) -> None:
            if queue:
                printer.reading = queue.pop(0)
                self.clock.now += step

        self.monitor._monitor_loop(session.session_id, PRINTER, 0, threading.Event(), _next_reading)
        return session


def _loop_policy(checks: int, *, auto_cancel: bool = False) -> MonitorPolicy:
    return MonitorPolicy(
        check_delay_seconds=0,
        check_count=checks,
        auto_pause_on_failure=True,
        auto_cancel_on_emergency=auto_cancel,
    )


def _health_criticals(session: MonitorSession) -> list[dict[str, Any]]:
    return [i for i in session.issues if i["issue_type"] == "health_critical"]


@pytest.fixture(autouse=True)
def _monitor_env(monkeypatch: pytest.MonkeyPatch):
    for key in list(os.environ):
        if key.startswith("KILN_MONITOR_"):
            monkeypatch.delenv(key, raising=False)
    phm._print_health_monitor = None
    yield
    phm._print_health_monitor = None


@pytest.fixture
def printers(monkeypatch: pytest.MonkeyPatch) -> dict[str, _Printer]:
    table: dict[str, _Printer] = {PRINTER: _Printer()}
    registry = _Registry(table)
    monkeypatch.setattr("kiln.server._get_registry", lambda: registry)
    monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: registry)
    return table


@pytest.fixture
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr(
        "kiln.server._pause_print_on", lambda _adapter, name, **_kwargs: calls.append(name)
    )
    return calls


@pytest.fixture
def bench(printers: dict[str, _Printer]) -> _Bench:
    clock = _Clock()
    monitor = PrintHealthMonitor()
    monitor._clock = clock
    return _Bench(monitor, printers, clock)


# ---------------------------------------------------------------------------
# The reported reading: an unused hotend at 0 beside a bed at its setting
# ---------------------------------------------------------------------------


class TestOffHeaterWhilePrinting:
    def test_off_hotend_beside_a_bed_at_its_setting_is_ok(self, bench: _Bench) -> None:
        report = bench.check(_reading(23.0, 0.0, 36.0, 35.0))
        hotend = _metric(report)

        assert hotend.severity is OK
        assert report.overall_status is OK
        assert hotend.deviation == 0.0
        assert (hotend.current_value, hotend.expected_value) == (23.0, 0.0)
        assert hotend.heater_state == "off"
        assert hotend.detail == "The hotend heater is off. It reads 23 °C."

    def test_the_monitor_loop_pauses_nothing(self, bench: _Bench, pauses: list[str]) -> None:
        session = bench.loop([_reading(23.0, 0.0, 36.0, 35.0)] * 3, policy=_loop_policy(3))

        assert [r.overall_status for r in session.health_reports] == [OK, OK, OK]
        assert _health_criticals(session) == []
        assert pauses == []

    def test_the_active_tool_at_its_setting_is_ok(self, bench: _Bench) -> None:
        report = bench.check(_reading(220.0, 220.0, 60.0, 60.0))

        assert _metric(report).severity is OK
        assert report.overall_status is OK


# ---------------------------------------------------------------------------
# Warming up
# ---------------------------------------------------------------------------


class TestWarmUp:
    def test_single_tool_start_reads_off_then_heating_then_at_target(self, bench: _Bench) -> None:
        readings = [
            _reading(23.0, 0.0),
            _reading(23.0, 210.0),
            _reading(90.0, 210.0),
            _reading(180.0, 210.0),
            _reading(207.0, 210.0),
            _reading(210.0, 210.0),
        ]
        reports = [bench.check(r, at=30.0 * i) for i, r in enumerate(readings)]
        hotends = [_metric(r) for r in reports]

        assert [m.severity for m in hotends] == [OK] * 6
        assert _states(hotends) == ["off", "heating", "heating", "heating", "at_target", "at_target"]
        assert [r.phase for r in reports[1:4]] == [PrintPhase.HEATING] * 3
        assert hotends[2].detail == "The hotend is heating up: 90 °C now, set to 210 °C."

    def test_heater_that_never_warms_is_caught_after_the_no_rise_window(self, bench: _Bench) -> None:
        hotends = [
            _metric(bench.check(_reading(23.0, 210.0), at=0.0)),
            _metric(bench.check(_reading(23.4, 210.0), at=60.0)),
            _metric(bench.check(_reading(23.5, 210.0), at=DEFAULT_NO_RISE_TIMEOUT_S + 1)),
        ]

        assert [m.severity for m in hotends] == [OK, OK, CRITICAL]
        assert _states(hotends) == ["heating", "heating", "not_heating"]
        assert hotends[2].detail == f"The hotend has stopped getting warmer at 24 °C and is set to 210 °C. {PROBLEM}"

    def test_heater_that_climbs_too_slowly_hits_the_warm_up_limit(self, bench: _Bench) -> None:
        step = 100.0
        assert step < DEFAULT_NO_RISE_TIMEOUT_S
        steps = int(DEFAULT_WARMUP_TIMEOUT_S // step)
        target = 210.0
        first = target - 40.0 - steps * HEATING_RISE_C
        hotends = [
            _metric(bench.check(_reading(first + i * HEATING_RISE_C, target), at=i * step))
            for i in range(steps + 1)
        ]

        assert [m.severity for m in hotends[:-1]] == [OK] * steps
        assert set(_states(hotends[:-1])) == {"heating"}
        assert (hotends[-1].severity, hotends[-1].heater_state) == (CRITICAL, "not_heating")
        minutes = f"{DEFAULT_WARMUP_TIMEOUT_S / 60:.0f}"
        assert hotends[-1].detail == (
            f"The hotend has been heating for {minutes} minutes and is still 40 °C below "
            f"its setting of 210 °C. {PROBLEM}"
        )

    def test_watch_that_starts_on_a_dead_heater_catches_it_after_the_no_rise_window(
        self, bench: _Bench
    ) -> None:
        first = _metric(bench.check(_reading(120.0, 210.0), at=0.0))
        later = _metric(bench.check(_reading(110.0, 210.0), at=DEFAULT_NO_RISE_TIMEOUT_S + 10))

        assert (first.severity, later.severity) == (OK, CRITICAL)
        assert first.detail == "The hotend is heating up: 120 °C now, set to 210 °C."
        assert later.detail == f"The hotend has stopped getting warmer at 110 °C and is set to 210 °C. {PROBLEM}"
        assert _states([first, later]) == ["heating", "not_heating"]

    def test_tight_threshold_does_not_warn_in_the_last_degrees_of_warm_up(
        self, bench: _Bench, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KILN_MONITOR_TEMP_DRIFT_THRESHOLD", "2.0")
        hotends = bench.walk([_reading(204.0, 210.0), _reading(207.0, 210.0), _reading(209.0, 210.0)])

        assert [m.severity for m in hotends] == [OK, OK, OK]
        assert _states(hotends) == ["heating", "heating", "at_target"]


# ---------------------------------------------------------------------------
# A heater that reached its setting and then moved away from it
# ---------------------------------------------------------------------------


class TestDriftAfterReachingTheSetting:
    def test_heater_that_dies_mid_print_still_warns_then_pauses(
        self, bench: _Bench, pauses: list[str]
    ) -> None:
        readings = [
            _reading(210.0, 210.0, 60.0, 60.0),
            _reading(200.0, 210.0, 60.0, 60.0),
            _reading(180.0, 210.0, 60.0, 60.0),
        ]
        session = bench.loop(readings, policy=_loop_policy(3))

        assert [_metric(r).severity for r in session.health_reports] == [OK, WARNING, CRITICAL]
        assert len(_health_criticals(session)) == 1
        assert pauses == [PRINTER]

    def test_heater_that_dies_mid_print_is_named_in_plain_words(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(210.0, 210.0), _reading(200.0, 210.0), _reading(180.0, 210.0)])

        assert [m.detail for m in hotends] == [
            None,
            "The hotend is 10 °C below its setting of 210 °C.",
            f"The hotend has fallen 30 °C below its setting of 210 °C after reaching it. {PROBLEM}",
        ]
        assert _states(hotends) == ["at_target", "drifted", "drifted"]

    def test_overheat_after_settling_is_critical(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(210.0, 210.0), _reading(225.0, 210.0)])

        assert [m.severity for m in hotends] == [OK, CRITICAL]

    def test_overheat_after_settling_says_it_rose(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(210.0, 210.0), _reading(225.0, 210.0)])

        assert hotends[1].detail == (
            f"The hotend has risen 15 °C above its setting of 210 °C after reaching it. {PROBLEM}"
        )
        assert hotends[1].heater_state == "drifted"


# ---------------------------------------------------------------------------
# A lowered setting
# ---------------------------------------------------------------------------


class TestLoweredSetting:
    def test_lowered_setting_reads_cooling_then_at_target(self, bench: _Bench) -> None:
        hotends = bench.walk(
            [_reading(230.0, 230.0), _reading(229.0, 210.0), _reading(215.0, 210.0), _reading(210.0, 210.0)]
        )

        assert [m.severity for m in hotends] == [OK] * 4
        assert _states(hotends) == ["at_target", "cooling", "at_target", "at_target"]
        assert hotends[1].detail == "The hotend is cooling to its new setting: 229 °C now, set to 210 °C."

    def test_heater_stuck_on_after_a_lowered_setting_is_critical(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(230.0, 230.0), _reading(230.0, 210.0), _reading(236.0, 210.0)])

        assert [m.severity for m in hotends] == [OK, OK, CRITICAL]
        assert _states(hotends) == ["at_target", "cooling", "drifted"]
        assert hotends[2].detail == f"The hotend is 26 °C above its setting of 210 °C. {PROBLEM}"


# ---------------------------------------------------------------------------
# Switched off: a cancelled print, or a heater turned off mid-print
# ---------------------------------------------------------------------------


class TestSwitchedOff:
    def test_cancelled_print_reads_off_without_a_warning(self, bench: _Bench) -> None:
        bench.check(_reading(210.0, 210.0), at=0.0)
        for word in (PrinterStatus.IDLE, PrinterStatus.CANCELLING):
            off = _metric(bench.check(_reading(150.0, 0.0, state=word), at=30.0))
            assert (off.severity, off.is_warning) == (OK, False)
            assert off.heater_state == "off"
        again = _metric(bench.check(_reading(30.0, 210.0), at=60.0))

        assert again.severity is OK
        assert again.heater_state == "heating"

    def test_new_heat_up_after_a_cancel_starts_a_fresh_clock(self, bench: _Bench) -> None:
        bench.check(_reading(30.0, 210.0), at=0.0)
        bench.check(_reading(30.0, 0.0, state=PrinterStatus.IDLE), at=60.0)
        late = _metric(bench.check(_reading(30.0, 210.0), at=200.0))

        assert late.severity is OK
        assert late.heater_state == "heating"

    def test_setting_toggled_through_off_mid_print_keeps_the_no_rise_clock(self, bench: _Bench) -> None:
        start = _metric(bench.check(_reading(30.0, 210.0), at=0.0))
        toggled = _metric(bench.check(_reading(30.0, 0.0), at=60.0))
        late = _metric(bench.check(_reading(30.0, 210.0), at=200.0))

        assert [start.severity, toggled.severity, late.severity] == [OK, WARNING, CRITICAL]
        assert _states([start, toggled, late]) == ["heating", "off", "not_heating"]

    def test_heater_switched_off_while_printing_warns_and_pauses_nothing(
        self, bench: _Bench, pauses: list[str]
    ) -> None:
        readings = [_reading(210.0, 210.0), _reading(190.0, 0.0), _reading(190.0, 210.0)]
        session = bench.loop(readings, policy=_loop_policy(3))
        hotends = [_metric(r) for r in session.health_reports]

        assert [m.severity for m in hotends] == [OK, WARNING, OK]
        assert _states(hotends) == ["at_target", "off", "heating"]
        assert [m.is_warning for m in hotends] == [False, True, False]
        assert hotends[1].detail == (
            "The hotend heater was switched off while the printer still says it is printing "
            "(it was set to 210 °C). That is normal at the very end of a print or for a tool "
            "that is finished. If this print still needs it, check the printer."
        )
        assert _health_criticals(session) == []
        assert pauses == []


# ---------------------------------------------------------------------------
# The bed
# ---------------------------------------------------------------------------


class TestBed:
    def test_idle_bed_beside_a_hot_nozzle_is_off(self, bench: _Bench) -> None:
        report = bench.check(_reading(210.0, 210.0, 24.0, 0.0))
        bed = _metric(report, "bed_temperature")

        assert bed.severity is OK
        assert report.overall_status is OK
        assert bed.detail == "The bed heater is off. It reads 24 °C."
        assert bed.heater_state == "off"

    def test_bed_with_no_setting_reported_has_no_metric(self, bench: _Bench) -> None:
        report = bench.check(_reading(210.0, 210.0, 24.0, None))

        assert "bed_temperature" not in {m.metric_name for m in report.metrics}

    def test_bed_that_dies_mid_print_pauses_then_auto_cancels(
        self, bench: _Bench, pauses: list[str]
    ) -> None:
        readings = [
            _reading(210.0, 210.0, 60.0, 60.0),
            _reading(210.0, 210.0, 48.0, 60.0),
            _reading(210.0, 210.0, 48.0, 60.0),
        ]
        session = bench.loop(readings, policy=_loop_policy(3, auto_cancel=True))
        beds = [_metric(r, "bed_temperature") for r in session.health_reports]

        assert [m.severity for m in beds] == [OK, CRITICAL, CRITICAL]
        assert "bed" in (beds[1].detail or "").lower()
        assert len(_health_criticals(session)) == 2
        assert pauses == [PRINTER, PRINTER]
        assert bench.printers[PRINTER].cancelled == 1
        assert any(i.get("auto_cancel_triggered") for i in session.issues)


# ---------------------------------------------------------------------------
# What a printer sends for "off"
# ---------------------------------------------------------------------------


class TestOffSpellings:
    @pytest.mark.parametrize("target", [0, 0.0, -273.15, 20.0, MIN_ACTIVE_TARGET_C - 0.5])
    def test_any_setting_below_an_active_one_reads_off(self, bench: _Bench, target: float) -> None:
        hotend = _metric(bench.check(_reading(23.0, target)))

        assert (hotend.severity, hotend.deviation) == (OK, 0.0)
        assert hotend.heater_state == "off"

    def test_whole_number_readings_are_judged_too(self, bench: _Bench) -> None:
        off = _metric(bench.check(_reading(23, 0), at=0.0))
        hot = _metric(bench.check(_reading(210, 210), at=30.0))

        assert off.detail == "The hotend heater is off. It reads 23 °C."
        assert (hot.severity, hot.heater_state) == (OK, "at_target")


# ---------------------------------------------------------------------------
# What the monitor remembers
# ---------------------------------------------------------------------------


class TestMemory:
    def test_two_printers_keep_their_own_memory(self, bench: _Bench) -> None:
        bench.check(_reading(23.0, 210.0), at=0.0)
        later = DEFAULT_NO_RISE_TIMEOUT_S + 10
        other = _metric(bench.check(_reading(23.0, 210.0), at=later, printer="garage"))
        mine = _metric(bench.check(_reading(23.5, 210.0), at=later))

        assert (other.severity, mine.severity) == (OK, CRITICAL)
        assert _states([other, mine]) == ["heating", "not_heating"]

    def test_starting_a_monitoring_session_judges_afresh(self, bench: _Bench) -> None:
        bench.check(_reading(23.0, 210.0), at=0.0)
        bench.monitor.start_monitoring(PRINTER, policy=MonitorPolicy(check_delay_seconds=3600))
        bench.monitor.stop_monitoring(PRINTER)
        again = _metric(bench.check(_reading(23.0, 210.0), at=DEFAULT_NO_RISE_TIMEOUT_S + 10))

        assert again.severity is OK
        assert again.heater_state == "heating"

    def test_a_reading_older_than_the_warm_up_limit_is_forgotten(self, bench: _Bench) -> None:
        bench.check(_reading(210.0, 210.0), at=0.0)
        later = _metric(bench.check(_reading(23.0, 210.0), at=DEFAULT_WARMUP_TIMEOUT_S + 1))

        assert later.severity is OK
        assert later.heater_state == "heating"

    def test_a_warm_up_left_unfinished_yesterday_does_not_count_today(self, bench: _Bench) -> None:
        bench.check(_reading(23.0, 210.0), at=0.0)
        next_day = _metric(bench.check(_reading(23.0, 210.0), at=DAY))

        assert next_day.severity is OK
        assert next_day.heater_state == "heating"


# ---------------------------------------------------------------------------
# Every door reads the same rule
# ---------------------------------------------------------------------------


@pytest.fixture
def check_print_health() -> Any:
    from kiln.plugins.material_tools import plugin

    tools: dict[str, Any] = {}

    class _Capture:
        def tool(self, **_kwargs: Any) -> Any:
            def _register(fn: Any) -> Any:
                tools[fn.__name__] = fn
                return fn

            return _register

    plugin.register(_Capture())
    return tools["check_print_health"]


def _one_shot(tool: Any, reading: PrinterState, *, completion: float | None = None) -> dict[str, Any]:
    adapter = MagicMock()
    adapter.get_state.return_value = reading
    adapter.get_job.return_value = JobProgress(completion=completion)
    with patch("kiln.server._get_adapter", return_value=adapter):
        return tool()


class TestEveryDoor:
    def test_one_shot_check_says_an_idle_printers_heaters_are_off(self, check_print_health: Any) -> None:
        out = _one_shot(check_print_health, _reading(23.0, 0.0, 24.0, 0.0, state=PrinterStatus.IDLE))

        assert out["health"] == "healthy"
        assert out["checks"]["temperature"]["status"] == "ok"
        assert "Tool: 23 °C (off)" in out["checks"]["temperature"]["detail"]
        assert "Bed: 24 °C (off)" in out["checks"]["temperature"]["detail"]
        assert out["anomalies"] == []
        assert "The hotend heater is off. It reads 23 °C." in out["message"]

    def test_one_shot_check_never_calls_a_warming_heater_fine(self, check_print_health: Any) -> None:
        out = _one_shot(check_print_health, _reading(150.0, 210.0, 60.0, 60.0), completion=12.0)
        heating = "The hotend is heating up: 150 °C now, set to 210 °C."

        assert out["checks"]["temperature"]["status"] == "ok"
        assert heating in out["checks"]["temperature"]["detail"]
        assert heating in out["message"]
        assert "nominal" not in out["message"]

    def test_one_shot_check_gives_the_health_checks_sentence_for_a_drop(
        self, check_print_health: Any, bench: _Bench
    ) -> None:
        settled = _reading(210.0, 210.0, 60.0, 60.0)
        dropped = _reading(180.0, 210.0, 60.0, 60.0)
        _one_shot(check_print_health, settled)
        out = _one_shot(check_print_health, dropped)
        said = bench.walk([settled, dropped])[-1].detail

        assert said == f"The hotend has fallen 30 °C below its setting of 210 °C after reaching it. {PROBLEM}"
        assert out["checks"]["temperature"]["status"] == "critical"
        assert out["health"] == "critical"
        assert said in out["anomalies"]

    def test_mcp_health_check_reads_the_shared_rule(self, bench: _Bench) -> None:
        import kiln.server as server

        bench.printers[PRINTER].reading = _reading(23.0, 0.0, 36.0, 35.0)
        out = server.check_printer_health(PRINTER)
        hotend = next(m for m in out["health_report"]["metrics"] if m["metric_name"] == "hotend_temperature")

        assert out["health_report"]["overall_status"] == "ok"
        assert (hotend["severity"], hotend["heater_state"]) == ("ok", "off")

    def test_kiln_monitor_line_says_off(self, bench: _Bench) -> None:
        from click.testing import CliRunner

        from kiln.cli.main import cli

        report = bench.check(_reading(23.0, 0.0, 36.0, 35.0))
        stub = MagicMock()
        stub.start_monitoring.return_value = "session-1"
        stub.iter_reports.side_effect = lambda _sid, **_kwargs: iter([report])
        stub.get_session.return_value = MonitorSession(
            session_id="session-1",
            printer_name=PRINTER,
            job_id="job-1",
            policy=MonitorPolicy(),
            status=MonitorStatus.COMPLETED,
        )
        config = {"type": "moonraker", "host": "http://test.local:7125", "timeout": 30, "retries": 3}
        with (
            patch("kiln.cli.main._make_adapter", return_value=MagicMock()),
            patch("kiln.cli.main.load_printer_config", return_value=config),
            patch("kiln.cli.main.validate_printer_config", return_value=(True, None)),
            patch("kiln.print_health_monitor.PrintHealthMonitor", return_value=stub),
            patch("kiln.server._coverage_line_for", return_value=None),
        ):
            result = CliRunner().invoke(cli, ["--printer", PRINTER, "monitor", "--timeout", "1"])

        assert "Hotend: 23.0°C (off)" in result.output, result.output
        assert "[CRITICAL]" not in result.output, result.output
        assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# The shared rule itself
# ---------------------------------------------------------------------------


class TestSharedHeaterRule:
    def test_the_watch_says_where_the_heater_stands(self) -> None:
        from kiln.print_watchdog import new_heater_watch

        watch = new_heater_watch(prefix="hotend", label="Hotend", drop_c=10.0)

        assert watch.evaluate(23.0, None, 0.0).phase == "unknown"
        assert watch.evaluate(None, 210.0, 0.0).phase == "unknown"
        assert watch.evaluate(23.0, 0.0, 0.0).phase == "off"
        assert watch.evaluate(100.0, 210.0, 1.0).phase == "warming"
        assert watch.evaluate(209.0, 210.0, 2.0).phase == "holding"

    def test_a_stalled_warm_up_is_red_and_still_warming(self) -> None:
        from kiln.print_watchdog import new_heater_watch

        watch = new_heater_watch(prefix="hotend", label="Hotend", drop_c=10.0)
        watch.evaluate(100.0, 210.0, 0.0)
        verdict = watch.evaluate(100.0, 210.0, DEFAULT_NO_RISE_TIMEOUT_S)

        assert verdict.red is not None and verdict.red.rule == "hotend_not_heating"
        assert verdict.phase == "warming"
