"""A heater that is off, warming up or cooling to a lowered setting is not drift.

Every door that judges a heater (the health check, the monitor loop, the
one-shot print health tool, the MCP health check and the ``kiln monitor``
lines) reads one shared heater rule.  A heater that reached its setting
and then moves away from it still warns, and pauses the print when it
moves far.
"""

from __future__ import annotations

import dataclasses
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
from kiln.registry import PrinterRegistry

OK = HealthSeverity.OK
WARNING = HealthSeverity.WARNING
CRITICAL = HealthSeverity.CRITICAL

PRINTER = "workshop"
START = 1_000.0
DAY = 24 * 3600.0
PROBLEM = "The heater or its temperature sensor may have a problem."


def _cannot_tell(name: str, actual: int, target: int) -> str:
    return (
        f"Kiln has just started watching the {name} and cannot tell yet whether it is warming up. "
        f"It reads {actual} °C and is set to {target} °C."
    )


def _colder(name: str, was: int, actual: int, target: int) -> str:
    return (
        f"The {name} is getting colder instead of warmer: it was {was} °C, now {actual} °C, "
        f"and is set to {target} °C."
    )


def _reading(
    tool: float | None = None,
    tool_target: float | None = None,
    bed: float | None = None,
    bed_target: float | None = None,
    *,
    state: PrinterStatus = PrinterStatus.PRINTING,
    tool_number: int | None = None,
) -> PrinterState:
    return PrinterState(
        connected=True,
        state=state,
        active_tool=tool_number,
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
    """A printer that reports the reading the test gives it, and shows a
    cancel it took: the same reading, with no print running."""

    def __init__(self) -> None:
        self.reading = _reading()
        self.cancelled = 0

    def get_state(self) -> PrinterState:
        return self.reading

    def cancel_print(self) -> None:
        self.cancelled += 1
        self.reading = dataclasses.replace(self.reading, state=PrinterStatus.IDLE)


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
        assert first.detail == _cannot_tell("hotend", 120, 210)
        assert later.detail == f"The hotend has stopped getting warmer at 110 °C and is set to 210 °C. {PROBLEM}"
        assert _states([first, later]) == ["heating", "not_heating"]

    def test_tight_threshold_does_not_warn_in_the_last_degrees_of_warm_up(
        self, bench: _Bench, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KILN_MONITOR_TEMP_DRIFT_THRESHOLD", "2.0")
        hotends = bench.walk(
            [_reading(204.0, 210.0), _reading(205.5, 210.0), _reading(207.0, 210.0), _reading(209.0, 210.0)]
        )

        assert [m.severity for m in hotends] == [OK] * 4
        assert _states(hotends) == ["heating", "heating", "heating", "at_target"]

    def test_a_heater_stuck_just_short_of_its_setting_is_not_called_warming_forever(
        self, bench: _Bench, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KILN_MONITOR_TEMP_DRIFT_THRESHOLD", "2.0")
        bench.check(_reading(120.0, 210.0), at=0.0)
        waits = [0.0, 60.0, DEFAULT_NO_RISE_TIMEOUT_S, DEFAULT_NO_RISE_TIMEOUT_S + 30.0, DEFAULT_WARMUP_TIMEOUT_S]
        hotends = [_metric(bench.check(_reading(206.0, 210.0), at=60.0 + wait)) for wait in waits]

        assert [m.severity for m in hotends] == [OK, OK, WARNING, WARNING, WARNING]
        assert hotends[2].detail == "The hotend is 4 °C below its setting of 210 °C."

    def test_heating_up_is_said_only_once_the_reading_has_climbed(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(150.0, 210.0), _reading(150.4, 210.0), _reading(151.0, 210.0)])

        assert [m.detail for m in hotends] == [
            _cannot_tell("hotend", 150, 210),
            _cannot_tell("hotend", 150, 210),
            "The hotend is heating up: 151 °C now, set to 210 °C.",
        ]
        assert [m.severity for m in hotends] == [OK, OK, OK]
        assert _states(hotends) == ["heating", "heating", "heating"]

    def test_a_bed_below_its_setting_at_first_look_is_not_called_warming(self, bench: _Bench) -> None:
        bed = _metric(bench.check(_reading(210.0, 210.0, 40.0, 60.0)), "bed_temperature")

        assert bed.detail == _cannot_tell("bed", 40, 60)
        assert (bed.severity, bed.heater_state) == (OK, "heating")

    def test_heater_that_falls_while_it_should_warm_warns_then_is_critical(self, bench: _Bench) -> None:
        hotends = bench.walk(
            [_reading(180.0, 210.0), _reading(176.0, 210.0), _reading(174.0, 210.0), _reading(169.0, 210.0)]
        )

        assert [m.severity for m in hotends] == [OK, OK, WARNING, CRITICAL]
        assert [m.detail for m in hotends[2:]] == [
            _colder("hotend", 180, 174, 210),
            f"{_colder('hotend', 180, 169, 210)} {PROBLEM}",
        ]
        assert _states(hotends) == ["heating", "heating", "not_heating", "not_heating"]

    def test_the_fall_is_measured_from_the_highest_reading_of_the_warm_up(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(60.0, 210.0), _reading(150.0, 210.0), _reading(139.0, 210.0)])

        assert [m.severity for m in hotends] == [OK, OK, CRITICAL]
        assert hotends[2].detail == f"{_colder('hotend', 150, 139, 210)} {PROBLEM}"

    def test_heater_already_failing_at_first_look_pauses_the_print(
        self, bench: _Bench, pauses: list[str]
    ) -> None:
        readings = [_reading(180.0, 210.0), _reading(150.0, 210.0), _reading(120.0, 210.0)]
        session = bench.loop(readings, policy=_loop_policy(3))

        assert [_metric(r).severity for r in session.health_reports] == [OK, CRITICAL, CRITICAL]
        assert pauses == [PRINTER, PRINTER]

    def test_lowering_the_setting_does_not_clear_a_warm_up_that_is_losing_heat(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(180.0, 210.0), _reading(165.0, 210.0), _reading(150.0, 200.0)])

        assert [m.severity for m in hotends] == [OK, CRITICAL, CRITICAL]

    def test_a_warm_up_after_an_off_is_judged_from_its_own_start(self, bench: _Bench) -> None:
        hotends = bench.walk(
            [_reading(180.0, 210.0), _reading(165.0, 210.0), _reading(150.0, 0.0), _reading(140.0, 210.0)]
        )

        assert [m.severity for m in hotends] == [OK, CRITICAL, WARNING, OK]
        assert hotends[3].heater_state == "heating"

    def test_a_setting_that_keeps_changing_does_not_hide_a_falling_heater(self, bench: _Bench) -> None:
        hotends = bench.walk(
            [_reading(180.0, 210.0), _reading(176.0, 212.0), _reading(172.0, 214.0), _reading(168.0, 216.0)]
        )

        assert [m.severity for m in hotends] == [OK, OK, WARNING, CRITICAL]

    @pytest.mark.parametrize(
        "readings",
        [
            pytest.param(
                [(140.0, 210.0), (170.0, 210.0), (166.0, 210.0), (184.0, 210.0), (210.0, 210.0)],
                id="a fan blows on it part way",
            ),
            pytest.param(
                [(23.0, 150.0), (155.0, 150.0), (147.0, 150.0), (146.0, 210.0), (214.0, 210.0), (208.0, 210.0)],
                id="two-stage start that overshoots each stage",
            ),
            pytest.param(
                [(220.0, 220.0), (205.0, 170.0), (174.0, 170.0), (171.0, 220.0), (167.0, 220.0), (216.0, 220.0)],
                id="a parked tool kept warm, then picked up",
            ),
            pytest.param(
                [(120.0, 210.0), (180.0, 210.0), (165.0, 0.0), (150.0, 210.0), (190.0, 210.0), (210.0, 210.0)],
                id="switched off and on again before it arrived",
            ),
            pytest.param(
                [(250.0, 250.0), (215.0, 170.0), (180.0, 220.0), (176.0, 220.0), (205.0, 220.0), (220.0, 220.0)],
                id="cooled for a wipe, then raised before it got there",
            ),
            pytest.param(
                [(140.0, 140.0), (216.0, 230.0), (186.0, 200.0), (199.0, 200.0)],
                id="lowered before it arrived, after a short wipe no check saw",
            ),
        ],
    )
    def test_ordinary_dips_in_a_warm_up_never_raise_an_alarm(
        self, bench: _Bench, readings: list[tuple[float, float]]
    ) -> None:
        hotends = bench.walk([_reading(actual, target) for actual, target in readings])

        assert [m.severity for m in hotends if m.heater_state != "off"] == [OK] * len(
            [target for _, target in readings if target]
        )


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

    def test_raising_the_setting_does_not_clear_a_dying_heater(self, bench: _Bench) -> None:
        hotends = bench.walk(
            [_reading(210.0, 210.0), _reading(180.0, 210.0), _reading(150.0, 215.0), _reading(130.0, 215.0)]
        )

        assert [m.severity for m in hotends] == [OK, CRITICAL, CRITICAL, CRITICAL]
        assert hotends[2].detail == f"{_colder('hotend', 210, 150, 215)} {PROBLEM}"

    def test_lowering_the_setting_does_not_clear_a_dying_heater(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(220.0, 220.0), _reading(195.0, 220.0), _reading(180.0, 210.0)])

        assert [m.severity for m in hotends] == [OK, CRITICAL, CRITICAL]

    def test_a_dying_bed_stays_critical_when_its_setting_moves(self, bench: _Bench) -> None:
        readings = [(60.0, 60.0), (48.0, 60.0), (47.0, 65.0), (46.0, 65.0), (45.0, 65.0)]
        beds = bench.walk([_reading(210.0, 210.0, a, t) for a, t in readings], name="bed_temperature")

        assert [m.severity for m in beds] == [OK, CRITICAL, CRITICAL, CRITICAL, CRITICAL]

    def test_a_heater_that_died_just_short_of_its_setting_stays_critical_when_the_setting_moves(
        self, bench: _Bench, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KILN_MONITOR_TEMP_DRIFT_THRESHOLD", "2.0")
        hotends = bench.walk([_reading(226.0, 230.0), _reading(200.0, 230.0), _reading(180.0, 225.0)])

        assert [m.severity for m in hotends] == [OK, CRITICAL, CRITICAL]

    def test_a_heater_that_fell_through_its_setting_between_checks_had_reached_it(self, bench: _Bench) -> None:
        hotends = bench.walk(
            [_reading(250.0, 250.0), _reading(240.0, 225.0), _reading(205.0, 225.0), _reading(185.0, 235.0)]
        )

        assert [m.severity for m in hotends] == [OK, OK, CRITICAL, CRITICAL]
        assert hotends[2].detail == (
            f"The hotend has fallen 20 °C below its setting of 225 °C after reaching it. {PROBLEM}"
        )

    def test_a_heater_that_climbed_past_its_setting_between_checks_had_reached_it(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(190.0, 210.0), _reading(222.0, 210.0)])

        assert hotends[1].severity is CRITICAL
        assert hotends[1].detail == (
            f"The hotend has risen 12 °C above its setting of 210 °C after reaching it. {PROBLEM}"
        )

    def test_a_steady_heater_inside_a_wider_threshold_is_never_a_fault(
        self, bench: _Bench, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KILN_MONITOR_TEMP_DRIFT_THRESHOLD", "8.0")
        checks = int(DEFAULT_NO_RISE_TIMEOUT_S // 30) + 3
        hotends = bench.walk([_reading(203.0, 210.0)] * checks)

        assert [m.severity for m in hotends] == [OK] * checks
        assert set(_states(hotends)) == {"at_target"}

    def test_a_heater_that_leaves_a_wider_threshold_drifts(
        self, bench: _Bench, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("KILN_MONITOR_TEMP_DRIFT_THRESHOLD", "8.0")
        hotends = bench.walk([_reading(203.0, 210.0), _reading(195.0, 210.0), _reading(190.0, 210.0)])

        assert [m.severity for m in hotends] == [OK, WARNING, CRITICAL]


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

    @pytest.mark.parametrize(
        ("actual", "severity", "state"),
        [(300.0, CRITICAL, "drifted"), (218.0, WARNING, "drifted"), (214.0, OK, "at_target")],
    )
    def test_first_look_above_the_setting_is_not_called_cooling(
        self, bench: _Bench, actual: float, severity: HealthSeverity, state: str
    ) -> None:
        hotend = _metric(bench.check(_reading(actual, 210.0)))

        assert hotend.severity is severity
        assert hotend.heater_state == state

    def test_heater_that_stays_hot_after_a_lowered_setting_is_critical_once_the_window_ends(
        self, bench: _Bench
    ) -> None:
        _metric(bench.check(_reading(230.0, 230.0), at=0.0))
        times = [30.0 * i for i in range(1, 122)]
        hotends = [_metric(bench.check(_reading(230.0, 210.0), at=at)) for at in times]
        waited = [at - times[0] for at in times]

        assert [m.severity for m in hotends] == [
            OK if w < DEFAULT_NO_RISE_TIMEOUT_S else CRITICAL for w in waited
        ]
        assert hotends[0].heater_state == "cooling"
        assert hotends[-1].heater_state == "drifted"
        assert hotends[-1].detail == f"The hotend is 20 °C above its setting of 210 °C. {PROBLEM}"

    def test_heater_that_stays_hot_after_a_lowered_setting_pauses_the_print(
        self, bench: _Bench, pauses: list[str]
    ) -> None:
        stuck = int(DEFAULT_NO_RISE_TIMEOUT_S // 30) + 1
        session = bench.loop([_reading(224.0, 224.0)] + [_reading(224.0, 210.0)] * stuck, policy=_loop_policy(stuck + 1))

        assert [_metric(r).severity for r in session.health_reports] == [OK] * stuck + [CRITICAL]
        assert pauses == [PRINTER]

    def test_slow_but_real_fall_stays_cooling(self, bench: _Bench) -> None:
        step = 100.0
        assert step < DEFAULT_NO_RISE_TIMEOUT_S
        bench.check(_reading(None, None, 100.0, 100.0), at=0.0)
        beds = [
            _metric(bench.check(_reading(None, None, 100.0 - i * HEATING_RISE_C, 60.0), at=(i + 1) * step), "bed_temperature")
            for i in range(41)
        ]

        assert [m.severity for m in beds] == [OK] * 41
        assert _states(beds) == ["cooling"] * 35 + ["at_target"] * 6

    @pytest.mark.parametrize("state", [PrinterStatus.PRINTING, PrinterStatus.IDLE])
    def test_cooldown_through_off_to_a_lower_setting_is_not_a_fault(
        self, bench: _Bench, state: PrinterStatus
    ) -> None:
        bench.check(_reading(230.0, 230.0), at=0.0)
        bench.check(_reading(225.0, 0.0, state=state), at=30.0)
        hotends = [
            _metric(bench.check(_reading(actual, 190.0), at=60.0 + 30.0 * i))
            for i, actual in enumerate([215.0, 203.0, 192.0])
        ]

        assert [m.severity for m in hotends] == [OK, OK, OK]
        assert _states(hotends) == ["cooling", "cooling", "at_target"]

    def test_lowering_the_setting_again_does_not_restart_the_window(self, bench: _Bench) -> None:
        bench.check(_reading(230.0, 230.0), at=0.0)
        hotends = [
            _metric(bench.check(_reading(230.0, target), at=at))
            for at, target in ((30.0, 215.0), (90.0, 210.0), (30.0 + DEFAULT_NO_RISE_TIMEOUT_S, 205.0))
        ]

        assert [m.severity for m in hotends] == [OK, OK, CRITICAL]

    def test_toggling_off_mid_print_does_not_restart_the_window(self, bench: _Bench) -> None:
        bench.check(_reading(230.0, 230.0), at=0.0)
        bench.check(_reading(230.0, 210.0), at=30.0)
        bench.check(_reading(230.0, 0.0), at=90.0)
        back = _metric(bench.check(_reading(230.0, 210.0), at=30.0 + DEFAULT_NO_RISE_TIMEOUT_S))

        assert back.severity is CRITICAL

    @pytest.mark.parametrize(
        "readings",
        [
            pytest.param([(300.0, 210.0), (299.0, 200.0)], id="hot at first look"),
            pytest.param([(210.0, 210.0), (260.0, 210.0), (259.0, 190.0)], id="overheated after settling"),
            pytest.param(
                [(250.0, 250.0), (212.0, 210.0), (240.0, 210.0), (239.0, 200.0)],
                id="overheated after an earlier, hotter stage",
            ),
        ],
    )
    def test_lowering_the_setting_does_not_clear_an_overheating_heater(
        self, bench: _Bench, readings: list[tuple[float, float]]
    ) -> None:
        hotends = bench.walk([_reading(actual, target) for actual, target in readings])

        assert [m.severity for m in hotends[-2:]] == [CRITICAL, CRITICAL]

    @pytest.mark.parametrize(
        "readings",
        [
            pytest.param(
                [(230.0, 230.0), (228.0, 210.0), (225.0, 200.0), (214.0, 200.0), (204.0, 200.0)],
                id="lowered twice before it arrived",
            ),
            pytest.param(
                [(23.0, 0.0), (60.0, 210.0), (150.0, 210.0), (148.0, 100.0), (120.0, 100.0), (103.0, 100.0)],
                id="lowered before it ever reached the higher setting",
            ),
            pytest.param(
                [(210.0, 210.0), (217.0, 210.0), (216.0, 190.0), (203.0, 190.0), (192.0, 190.0)],
                id="lowered while a few degrees over",
            ),
        ],
    )
    def test_a_heater_falling_from_a_higher_setting_is_cooling(
        self, bench: _Bench, readings: list[tuple[float, float]]
    ) -> None:
        hotends = bench.walk([_reading(actual, target) for actual, target in readings])
        lowered = [m for m, (_, target) in zip(hotends, readings, strict=True) if target == readings[-1][1]]

        assert [m.severity for m in lowered] == [OK] * len(lowered)
        assert _states(lowered) == ["cooling"] * (len(lowered) - 1) + ["at_target"]


def _runaways(session: MonitorSession) -> list[dict[str, Any]]:
    return [i for i in session.issues if i["issue_type"] == "detect_failure_thermal_runaway"]


class TestLoweredSettingAndTheFailureDetector:
    @pytest.mark.parametrize(
        "readings",
        [
            pytest.param([(230.0, 230.0), (228.0, 210.0), (222.0, 210.0), (214.0, 210.0), (210.0, 210.0)], id="230 to 210"),
            pytest.param([(220.0, 220.0), (210.0, 170.0), (190.0, 170.0), (174.0, 170.0)], id="220 to a 170 standby"),
        ],
    )
    def test_a_healthy_lowered_hotend_setting_pauses_nothing(
        self, bench: _Bench, pauses: list[str], readings: list[tuple[float, float]]
    ) -> None:
        session = bench.loop([_reading(a, t) for a, t in readings], policy=_loop_policy(len(readings)))

        assert [_metric(r).severity for r in session.health_reports] == [OK] * len(readings)
        assert _runaways(session) == []
        assert pauses == []

    def test_a_healthy_lowered_bed_setting_pauses_nothing(self, bench: _Bench, pauses: list[str]) -> None:
        readings = [(100.0, 100.0), (97.0, 60.0), (80.0, 60.0), (63.0, 60.0)]
        session = bench.loop(
            [_reading(210.0, 210.0, a, t) for a, t in readings], policy=_loop_policy(len(readings))
        )

        assert _runaways(session) == []
        assert pauses == []

    def test_a_heater_that_climbs_after_a_lowered_setting_is_still_a_runaway(
        self, bench: _Bench, pauses: list[str]
    ) -> None:
        readings = [(230.0, 230.0), (229.0, 210.0), (236.0, 210.0)]
        session = bench.loop([_reading(a, t) for a, t in readings], policy=_loop_policy(3))

        assert len(_runaways(session)) == 1
        assert PRINTER in pauses

    def test_a_first_look_far_above_the_setting_is_still_a_runaway(
        self, bench: _Bench, pauses: list[str]
    ) -> None:
        session = bench.loop([_reading(240.0, 210.0)], policy=_loop_policy(1))

        assert len(_runaways(session)) == 1
        assert PRINTER in pauses

    def test_a_cooling_heater_past_the_absolute_limit_is_still_a_runaway(self) -> None:
        from kiln.print_recovery import PrintRecovery

        report = PrintRecovery().detect_failure(
            printer_name=PRINTER,
            telemetry={"hotend_temp": 305.0, "hotend_target": 280.0, "hotend_state": "cooling"},
        )

        assert report is not None
        assert report.failure_type.value == "thermal_runaway"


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
# Switched off and getting hotter
# ---------------------------------------------------------------------------

NO_SWITCH = (
    "Kiln cannot switch off a heater that heats while it is off, and neither can a pause. "
    "If you did not expect this, turn the printer off at its power switch."
)


def _hotter(name: str, was: int, actual: int, ago: str = "under a minute ago") -> str:
    return f"The {name} heater is switched off but has heated up: it was {was} °C {ago}, now {actual} °C."


def _beds(metrics_of: list[PrinterHealthReport]) -> list[HealthMetric]:
    return [_metric(r, "bed_temperature") for r in metrics_of]


class TestOffAndGettingHotter:
    def test_a_hotend_that_climbs_after_it_is_switched_off_pauses_the_print(
        self, bench: _Bench, pauses: list[str]
    ) -> None:
        readings = [(210.0, 210.0), (205.0, 0.0), (200.0, 0.0), (214.0, 0.0), (240.0, 0.0)]
        session = bench.loop([_reading(a, t) for a, t in readings], policy=_loop_policy(len(readings)))
        hotends = [_metric(r) for r in session.health_reports]

        assert [m.severity for m in hotends] == [OK, WARNING, WARNING, CRITICAL, CRITICAL]
        assert _states(hotends) == ["at_target", "off", "off", "heating_while_off", "heating_while_off"]
        assert hotends[3].detail == f"{_hotter('hotend', 200, 214)} {NO_SWITCH} {PROBLEM}"
        assert hotends[3].deviation == 14.0
        assert len(_health_criticals(session)) == 2
        assert len(_runaways(session)) == 2
        assert PRINTER in pauses

    def test_an_idle_printers_bed_that_heats_while_off_is_critical(self, bench: _Bench) -> None:
        readings = [(24.0, 24.0), (24.0, 31.0), (24.0, 40.0), (25.0, 52.0)]
        beds = bench.walk(
            [_reading(tool, 0.0, bed, 0.0, state=PrinterStatus.IDLE) for tool, bed in readings],
            name="bed_temperature",
        )

        assert [m.severity for m in beds] == [OK, WARNING, CRITICAL, CRITICAL]
        assert beds[1].heater_state == "off"
        assert beds[1].detail == _hotter("bed", 24, 31)
        assert beds[3].detail == f"{_hotter('bed', 24, 52, 'about 2 minutes ago')} {NO_SWITCH} {PROBLEM}"

    def test_a_heater_alarm_is_announced_once_until_it_clears(
        self, bench: _Bench, pauses: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        published: list[Any] = []
        bus = MagicMock()
        bus.publish.side_effect = published.append
        monkeypatch.setattr("kiln.server._get_event_bus", lambda: bus)
        hot = [(200.0, 0.0), (214.0, 0.0), (240.0, 0.0)]
        cool = [(196.0, 0.0), (190.0, 0.0)]
        readings = [(210.0, 210.0), (205.0, 0.0), *hot, *cool, (212.0, 0.0), (230.0, 0.0)]
        session = bench.loop([_reading(a, t) for a, t in readings], policy=_loop_policy(len(readings)))
        hotends = [_metric(r) for r in session.health_reports]

        assert [m.severity is CRITICAL for m in hotends] == [False, False, False, True, True, False, False, True, True]
        heater = [e.data for e in published if e.data.get("alert_type") == "heater"]
        assert [(d["heater"], d["reading_c"], d["pause_asked"]) for d in heater] == [
            ("hotend", 214.0, True),
            ("hotend", 212.0, True),
        ]
        assert heater[0]["printer_name"] == PRINTER
        assert heater[0]["heater_state"] == "heating_while_off"
        assert heater[0]["message"] == hotends[3].detail
        assert {e.type.value for e in published} == {"printer.error"}

    def test_a_heater_warning_announces_nothing(
        self, bench: _Bench, pauses: list[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        published: list[Any] = []
        bus = MagicMock()
        bus.publish.side_effect = published.append
        monkeypatch.setattr("kiln.server._get_event_bus", lambda: bus)
        readings = [(100.0, 0.0), (100.0, 0.0), (107.0, 0.0)]
        bench.loop([_reading(a, t, state=PrinterStatus.IDLE) for a, t in readings], policy=_loop_policy(3))

        assert published == []

    def test_the_message_says_how_long_ago_the_rise_began(self) -> None:
        said = {seconds: phm._how_long_ago(seconds) for seconds in (5.0, 59.0, 60.0, 89.0, 90.0, 600.0)}

        assert said == {
            5.0: "under a minute ago",
            59.0: "under a minute ago",
            60.0: "about a minute ago",
            89.0: "about a minute ago",
            90.0: "about 2 minutes ago",
            600.0: "about 10 minutes ago",
        }

    def test_a_small_rise_warns_and_pauses_nothing(self, bench: _Bench, pauses: list[str]) -> None:
        readings = [(100.0, 0.0), (100.0, 0.0), (107.0, 0.0)]
        session = bench.loop(
            [_reading(a, t, state=PrinterStatus.IDLE) for a, t in readings], policy=_loop_policy(3)
        )
        hotends = [_metric(r) for r in session.health_reports]

        assert [m.severity for m in hotends] == [OK, OK, WARNING]
        assert _states(hotends) == ["off"] * 3
        assert hotends[2].detail == _hotter("hotend", 100, 107)
        assert _runaways(session) == []
        assert pauses == []

    def test_an_idle_tool_warmed_by_the_bed_under_it_is_plain_off(self, bench: _Bench) -> None:
        readings = [(23.0, 30.0), (27.0, 55.0), (34.0, 80.0), (45.0, 100.0), (52.0, 100.0)]
        reports = [bench.check(_reading(tool, 0.0, bed, 100.0), at=30.0 * i) for i, (tool, bed) in enumerate(readings)]
        hotends = [_metric(r) for r in reports]

        assert [m.severity for m in hotends] == [OK] * 5
        assert _states(hotends) == ["off"] * 5

    def test_an_off_bed_no_warmer_than_the_chamber_is_plain_off(self, bench: _Bench) -> None:
        reports = []
        for i, (bed, chamber) in enumerate([(25.0, 30.0), (33.0, 45.0), (42.0, 55.0), (50.0, 58.0)]):
            reading = _reading(210.0, 210.0, bed, 0.0)
            reading.chamber_temp_actual = chamber
            reports.append(bench.check(reading, at=30.0 * i))

        assert [m.severity for m in _beds(reports)] == [OK] * 4

    def test_an_off_bed_hotter_than_the_chamber_is_not_explained_by_it(self, bench: _Bench) -> None:
        reports = []
        for i, bed in enumerate([25.0, 40.0, 60.0]):
            reading = _reading(210.0, 210.0, bed, 0.0)
            reading.chamber_temp_actual = 30.0
            reports.append(bench.check(reading, at=30.0 * i))

        assert [m.severity for m in _beds(reports)] == [OK, CRITICAL, CRITICAL]

    def test_a_room_that_warms_through_the_day_is_plain_off(self, bench: _Bench) -> None:
        hours = 4
        checks = hours * 120
        hotends = [
            _metric(bench.check(_reading(18.0 + 14.0 * i / checks, 0.0, state=PrinterStatus.IDLE), at=30.0 * i))
            for i in range(checks)
        ]

        assert {m.severity for m in hotends} == {OK}

    def test_a_heater_that_coasts_after_it_is_cut_mid_warm_up_is_plain_off(self, bench: _Bench) -> None:
        readings = [(23.0, 0.0), (60.0, 210.0), (110.0, 210.0), (150.0, 0.0), (158.0, 0.0), (156.0, 0.0), (149.0, 0.0)]
        hotends = bench.walk([_reading(a, t, state=PrinterStatus.IDLE) for a, t in readings], step=5.0)

        assert [m.severity for m in hotends] == [OK] * 7

    def test_a_heater_cut_mid_warm_up_that_keeps_climbing_is_critical(self, bench: _Bench) -> None:
        readings = [(23.0, 0.0), (60.0, 210.0), (110.0, 210.0), (150.0, 0.0), (163.0, 0.0), (176.0, 0.0)]
        hotends = bench.walk([_reading(a, t, state=PrinterStatus.IDLE) for a, t in readings], step=5.0)

        assert [m.severity for m in hotends[-3:]] == [OK, OK, CRITICAL]
        assert hotends[-1].heater_state == "heating_while_off"

    def test_a_heater_that_stays_hot_while_off_stays_critical_until_it_cools_back(self, bench: _Bench) -> None:
        climb = [(25.0, 0.0), (45.0, 0.0), (90.0, 0.0), (140.0, 0.0)]
        held = [(140.0, 0.0)] * 30
        cooled = [(80.0, 0.0), (40.0, 0.0), (29.0, 0.0)]
        beds = bench.walk(
            [_reading(None, None, a, t, state=PrinterStatus.IDLE) for a, t in climb + held + cooled],
            name="bed_temperature",
        )

        assert [m.severity for m in beds[1:-1]] == [CRITICAL] * (len(beds) - 2)
        assert beds[-2].detail == f"{_hotter('bed', 25, 40, 'about 18 minutes ago')} {NO_SWITCH} {PROBLEM}"
        assert (beds[-1].severity, beds[-1].heater_state) == (OK, "off")

    def test_a_heater_cooling_after_a_print_is_plain_off(self, bench: _Bench) -> None:
        temps = [210.0, 190.0, 160.0, 120.0, 90.0, 61.0, 60.5, 61.2, 45.0, 30.0]
        hotends = bench.walk(
            [_reading(210.0, 210.0)] + [_reading(a, 0.0, state=PrinterStatus.IDLE) for a in temps]
        )

        assert [m.severity for m in hotends] == [OK] * 11

    def test_switching_the_heater_on_ends_the_off_reading(self, bench: _Bench) -> None:
        hotends = bench.walk(
            [_reading(a, t, state=PrinterStatus.IDLE) for a, t in [(25.0, 0.0), (60.0, 0.0), (90.0, 210.0), (150.0, 210.0)]]
        )

        assert [m.severity for m in hotends] == [OK, CRITICAL, OK, OK]
        assert _states(hotends) == ["off", "heating_while_off", "heating", "heating"]

    def test_the_failure_detector_reads_only_the_critical_state(self) -> None:
        from kiln.print_recovery import PrintRecovery

        engine = PrintRecovery()
        off = {"hotend_temp": 180.0, "hotend_target": 0.0, "hotend_state": "off"}
        bed = {"hotend_temp": 24.0, "hotend_target": 0.0, "bed_temp": 90.0, "bed_target": 0.0}

        assert engine.detect_failure(printer_name=PRINTER, telemetry=off) is None
        assert engine.detect_failure(printer_name=PRINTER, telemetry={**bed, "bed_state": "off"}) is None
        for telemetry in ({**off, "hotend_state": "heating_while_off"}, {**bed, "bed_state": "heating_while_off"}):
            report = engine.detect_failure(printer_name=PRINTER, telemetry=telemetry)
            assert report is not None
            assert report.failure_type.value == "thermal_runaway"

    def test_the_one_shot_check_says_it(self, check_print_health: Any) -> None:
        clock = _Clock()
        phm.get_print_health_monitor()._clock = clock
        _one_shot(check_print_health, _reading(24.0, 0.0, 25.0, 0.0, state=PrinterStatus.IDLE))
        clock.now += 30.0
        out = _one_shot(check_print_health, _reading(24.0, 0.0, 48.0, 0.0, state=PrinterStatus.IDLE))

        assert out["checks"]["temperature"]["status"] == "critical"
        assert "Bed: 48 °C (off)" in out["checks"]["temperature"]["detail"]
        assert f"{_hotter('bed', 25, 48)} {NO_SWITCH} {PROBLEM}" in out["anomalies"]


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
# Which nozzle a reading belongs to
# ---------------------------------------------------------------------------


class TestWhichNozzle:
    def test_a_change_of_tool_is_not_one_heater_falling(self, bench: _Bench, pauses: list[str]) -> None:
        readings = [
            _reading(220.0, 220.0, tool_number=0),
            _reading(180.0, 220.0, tool_number=1),
            _reading(200.0, 220.0, tool_number=1),
            _reading(219.0, 220.0, tool_number=1),
        ]
        session = bench.loop(readings, policy=_loop_policy(4))
        hotends = [_metric(r) for r in session.health_reports]

        assert [m.severity for m in hotends] == [OK] * 4
        assert _states(hotends) == ["at_target", "heating", "heating", "at_target"]
        assert [m.tool for m in hotends] == [0, 1, 1, 1]
        assert hotends[1].detail == _cannot_tell("T1 hotend", 180, 220)
        assert pauses == []

    def test_a_tool_that_comes_back_is_judged_afresh(self, bench: _Bench) -> None:
        hotends = bench.walk(
            [
                _reading(220.0, 220.0, tool_number=0),
                _reading(220.0, 220.0, tool_number=1),
                _reading(175.0, 220.0, tool_number=0),
                _reading(205.0, 220.0, tool_number=0),
            ]
        )

        assert [m.severity for m in hotends] == [OK] * 4
        assert _states(hotends) == ["at_target", "at_target", "heating", "heating"]

    def test_a_tool_that_never_warms_after_a_change_is_still_caught(self, bench: _Bench) -> None:
        bench.check(_reading(220.0, 220.0, tool_number=0), at=0.0)
        first = _metric(bench.check(_reading(150.0, 220.0, tool_number=1), at=30.0))
        late = _metric(bench.check(_reading(150.0, 220.0, tool_number=1), at=30.0 + DEFAULT_NO_RISE_TIMEOUT_S))

        assert (first.severity, late.severity) == (OK, CRITICAL)
        assert late.heater_state == "not_heating"
        assert late.detail == f"The T1 hotend has stopped getting warmer at 150 °C and is set to 220 °C. {PROBLEM}"

    def test_one_tool_that_falls_is_still_named_and_critical(self, bench: _Bench) -> None:
        hotends = bench.walk([_reading(220.0, 220.0, tool_number=1), _reading(180.0, 220.0, tool_number=1)])

        assert [m.severity for m in hotends] == [OK, CRITICAL]
        assert hotends[1].detail == (
            f"The T1 hotend has fallen 40 °C below its setting of 220 °C after reaching it. {PROBLEM}"
        )

    def test_a_printer_that_names_no_tool_reads_as_before(self, bench: _Bench) -> None:
        hotend = bench.walk([_reading(220.0, 220.0), _reading(180.0, 220.0)])[1]

        assert hotend.tool is None
        assert hotend.detail == f"The hotend has fallen 40 °C below its setting of 220 °C after reaching it. {PROBLEM}"

    def test_the_bed_keeps_its_memory_through_a_change_of_tool(self, bench: _Bench) -> None:
        first = bench.check(_reading(220.0, 220.0, 60.0, 60.0, tool_number=0), at=0.0)
        second = bench.check(_reading(180.0, 220.0, 45.0, 60.0, tool_number=1), at=30.0)

        assert _metric(first, "bed_temperature").tool is None
        assert _metric(second, "bed_temperature").severity is CRITICAL

    def test_the_reading_says_which_tool_only_when_the_printer_does(self) -> None:
        assert _reading(220.0, 220.0, tool_number=1).to_dict()["active_tool"] == 1
        assert "active_tool" not in _reading(220.0, 220.0).to_dict()

    def test_the_one_shot_check_names_the_tool(self, check_print_health: Any) -> None:
        out = _one_shot(check_print_health, _reading(220.0, 220.0, 60.0, 60.0, tool_number=1), completion=40.0)

        assert "Tool T1: 220/220 °C" in out["checks"]["temperature"]["detail"]

    def test_the_monitor_line_names_the_tool(self, bench: _Bench) -> None:
        output = TestEveryDoor._monitor_output(bench.check(_reading(220.0, 220.0, tool_number=1)))

        assert "Hotend T1: 220.0°C → 220°C" in output, output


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
        unsure = _cannot_tell("hotend", 150, 210)

        assert out["checks"]["temperature"]["status"] == "ok"
        assert unsure in out["checks"]["temperature"]["detail"]
        assert unsure in out["message"]
        assert "nominal" not in out["message"]

    def test_one_shot_check_calls_a_first_look_far_above_the_setting_critical(
        self, check_print_health: Any
    ) -> None:
        out = _one_shot(check_print_health, _reading(300.0, 210.0, 60.0, 60.0))

        assert out["checks"]["temperature"]["status"] == "critical"
        assert out["health"] == "critical"
        assert f"The hotend is 90 °C above its setting of 210 °C. {PROBLEM}" in out["anomalies"]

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
        output = self._monitor_output(bench.check(_reading(23.0, 0.0, 36.0, 35.0)))

        assert "Hotend: 23.0°C (off)" in output, output
        assert "[CRITICAL]" not in output, output

    def test_kiln_monitor_line_says_off_for_a_heater_that_heats_while_off(self, bench: _Bench) -> None:
        bench.check(_reading(None, None, 25.0, 0.0), at=0.0)
        output = self._monitor_output(bench.check(_reading(None, None, 48.0, 0.0), at=30.0))

        assert "Bed: 48.0°C (off)" in output, output
        assert "status=critical" in output, output

    @staticmethod
    def _monitor_output(report: PrinterHealthReport) -> str:
        from click.testing import CliRunner

        from kiln.cli.main import cli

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
        printer = MagicMock()
        printer.get_state.side_effect = [
            PrinterState(state=PrinterStatus.PRINTING, connected=True), PrinterState(state=PrinterStatus.IDLE, connected=True),
        ]
        printer.get_job.return_value = JobProgress(completion=100.0)
        with (
            patch("kiln.registry.get_printer_registry", return_value=PrinterRegistry()),
            patch("kiln.cli.main._make_adapter", return_value=printer),
            patch("kiln.cli.main.load_printer_config", return_value=config),
            patch("kiln.cli.main.validate_printer_config", return_value=(True, None)),
            patch("kiln.print_health_monitor.PrintHealthMonitor", return_value=stub),
            patch("kiln.server._coverage_line_for", return_value=None),
        ):
            result = CliRunner().invoke(cli, ["--printer", PRINTER, "monitor", "--timeout", "1"])

        assert result.exit_code == 0, result.output
        return result.output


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
