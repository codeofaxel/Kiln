"""A printer's own start-up is no heater fault.

A start-up warms the nozzle, lowers it, raises it again, and on a printer
with several tools does that with each.  The health check is run over the
start of a real five-tool print
(``tests/data/bambu_five_tool_start_up_reports.json``) from different moments
and at different paces, and never calls it a fault.  The other half holds it
to a heater that really is one, in a start-up and out of it.
"""
# ruff: noqa: F811 -- "clock" is the replay's fixture, taken by name

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from kiln import server
from kiln.print_health_monitor import HealthSeverity, PrintHealthMonitor
from kiln.print_recovery import FailureType, PrintRecovery
from kiln.print_watchdog import DEFAULT_NO_RISE_TIMEOUT_S
from kiln.printers.base import JobProgress, PrinterState, PrinterStatus
from tests.test_heater_off_is_not_drift import _one_shot, check_print_health  # noqa: F401
from tests.test_start_up_is_not_a_stall import (  # noqa: F401
    FIRST_LAYER_AT,
    REPORTS,
    Clock,
    _replaying,
    _without_the_door,
    clock,
)

OK, CRITICAL = HealthSeverity.OK, HealthSeverity.CRITICAL
#: A step of the printer's own start-up, as the printer states it.
STARTING = {"number": 14, "plan": [13, 2, 14, 1]}
BEFORE_LAYER_ONE = JobProgress(completion=0.0, current_layer=0)


@pytest.mark.parametrize("every", [10.0, 30.0, 60.0])
def test_the_health_check_reads_no_heater_fault_in_a_real_start_up(clock, monkeypatch, every):
    adapter = _replaying(clock, _without_the_door(REPORTS))
    monkeypatch.setattr(server, "_get_registry", lambda: SimpleNamespace(get=lambda _name: adapter))
    seen: set[str | None] = set()
    for begin in range(0, 240, 40):
        monitor = PrintHealthMonitor()
        monitor._clock = clock
        clock.now = float(begin)
        while clock.now < FIRST_LAYER_AT:
            heaters = [m for m in monitor.check_health("bench").metrics if m.metric_name.endswith("_temperature")]
            assert [(m.severity, m.detail) for m in heaters if m.severity is not OK] == [], f"at {clock.now:.0f} s"
            seen |= {m.heater_state for m in heaters}
            clock.now += every
    assert {"heating", "cooling", "at_target"} <= seen


class _Watch:
    """One monitor watching one nozzle, on a clock the test moves."""

    def __init__(self, *, starting_up: bool = False) -> None:
        self.clock, self.monitor, self.starting_up = Clock(), PrintHealthMonitor(), starting_up
        self.monitor._clock = self.clock

    def look(self, actual: float, target: float, *, tool: int | None = None, changing: bool | None = None, after: float = 10.0) -> Any:
        self.clock.now += after
        state = PrinterState(
            connected=True, state=PrinterStatus.PRINTING, tool_temp_actual=actual, tool_temp_target=target,
            active_tool=tool, changing_tool=changing, reported_stage=STARTING if self.starting_up else None,
        )
        job = BEFORE_LAYER_ONE if self.starting_up else JobProgress(completion=40.0, current_layer=20)
        return next(m for m in self.monitor.judge_heaters("bench", state, job=job) if m.metric_name == "hotend_temperature")

    def looks(self, *pairs: tuple[float, float], **kw: Any) -> list[Any]:
        return [self.look(actual, target, **kw).severity for actual, target in pairs]


class TestInItsOwnStartUp:
    def test_a_first_look_at_a_nozzle_above_its_setting_is_it_cooling(self):
        first = _Watch(starting_up=True).look(220.0, 180.0)
        assert first.severity is OK and first.heater_state == "cooling"
        assert first.detail == "The hotend is cooling to its new setting: 220 °C now, set to 180 °C."

    def test_one_climb_between_two_looks_is_a_setting_that_came_and_went(self):
        assert _Watch(starting_up=True).looks((140, 140), (172, 140), (150, 140), (178, 140), (161, 140), (141, 140)) == [OK] * 6

    def test_a_nozzle_that_keeps_climbing_is_a_fault(self):
        assert _Watch(starting_up=True).looks((180, 180), (200, 180), (220, 180), (240, 180))[-2:] == [OK, CRITICAL]

    def test_a_nozzle_that_will_not_cool_is_a_fault(self):
        watch = _Watch(starting_up=True)
        looks = int(DEFAULT_NO_RISE_TIMEOUT_S // 10) + 1
        assert watch.looks(*[(220, 180)] * looks) == [OK] * (looks - 1) + [CRITICAL]

    def test_a_warm_up_that_was_cut_may_coast_and_no_more(self):
        """The nozzle is switched off and still a little warmer at the next look."""
        assert _Watch(starting_up=True).looks((97, 0), (105, 0), (104, 0)) == [OK] * 3
        assert _Watch(starting_up=True).looks((97, 0), (106, 0), (115, 0), (124, 0))[-1] is CRITICAL

    def test_a_nozzle_that_is_off_and_keeps_heating_is_a_fault(self):
        assert _Watch(starting_up=True).looks((48, 0), (97, 0), (99, 0)) == [OK] * 3
        assert _Watch(starting_up=True).looks((48, 0), (97, 0), (140, 0))[-1] is CRITICAL

    def test_the_one_shot_check_says_it_is_cooling(self, check_print_health):
        reading = PrinterState(
            connected=True, state=PrinterStatus.PRINTING, tool_temp_actual=220.0, tool_temp_target=180.0,
            bed_temp_actual=55.0, bed_temp_target=55.0, reported_stage=STARTING,
        )
        out = _one_shot(check_print_health, reading, completion=0.0)
        assert out["checks"]["temperature"]["status"] == "ok", out["checks"]["temperature"]
        assert "The hotend is cooling to its new setting: 220 °C now, set to 180 °C." in out["message"]


class TestAToolThatHasJustComeOn:
    def test_it_is_cooling_to_its_setting(self):
        watch = _Watch()
        assert watch.look(220.0, 220.0, tool=0).severity is OK
        came_on = watch.look(179.0, 140.0, tool=1)
        assert came_on.severity is OK and came_on.heater_state == "cooling"
        assert watch.looks((165, 140), (150, 140), (141, 140), tool=1) == [OK] * 3

    def test_one_that_climbs_or_stays_hot_is_a_fault(self):
        climbs = _Watch()
        assert climbs.looks((220, 220), tool=0) + climbs.looks((179, 140), (186, 140), tool=1) == [OK, OK, CRITICAL]
        stays = _Watch()
        assert stays.looks((220, 220), tool=0) + stays.looks(*[(179, 140)] * 13, tool=1) == [OK] * 13 + [CRITICAL]

    def test_the_first_tool_of_a_print_already_running_is_judged_as_before(self):
        assert _Watch().looks((240, 210), tool=0) == [CRITICAL]


class TestWhileItChangesTools:
    def test_the_hotend_is_not_judged_against_another_tools_setting(self):
        look = _Watch().look(124.0, 80.0, tool=0, changing=True)
        assert (look.severity, look.heater_state) == (OK, "changing_tool")
        assert look.detail == "The printer is changing tools, so its 124 °C hotend is not judged until it is done."

    def test_the_failure_detector_reads_it_the_same_and_keeps_its_ceiling(self):
        def found(hotend: float) -> Any:
            return PrintRecovery().detect_failure(
                printer_name="bench", telemetry={"hotend_temp": hotend, "hotend_target": 80.0, "hotend_state": "changing_tool"})

        assert found(124.0) is None
        assert found(310.0).failure_type is FailureType.THERMAL_RUNAWAY
