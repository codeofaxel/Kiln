"""A heater above its setting because it is cooling to a lowered one is not
a thermal runaway.

The failure detector called a hotend falling from 260C toward a new 200C
setting a runaway ("25C above target") unless the caller also sent a field
the tool never documents; the readings it was handed already showed the
fall.  A heater out of control never cools, so a fall across the last
readings is read as cooling.  A heater that holds or climbs above its
setting is still a runaway, and the absolute ceiling holds whatever the
readings do.
"""

from __future__ import annotations

from kiln.print_recovery import FailureType, PrintRecovery


def _detect(now: float, earlier: list[float], target: float = 200.0, heater: str = "hotend"):
    # The detector reads a bed only beside a hotend reading: a steady one.
    steady = {} if heater == "hotend" else {"hotend_temp": 200.0, "hotend_target": 200.0}
    history = [{**steady, f"{heater}_temp": temp, f"{heater}_target": target} for temp in earlier]
    telemetry = {**steady, f"{heater}_temp": now, f"{heater}_target": target}
    return PrintRecovery().detect_failure(printer_name="bench", telemetry=telemetry, telemetry_history=history)


def test_a_hotend_falling_toward_a_lowered_setting_is_not_a_runaway():
    assert _detect(225.0, [260.0, 245.0, 230.0]) is None


def test_a_bed_falling_toward_a_lowered_setting_is_not_a_runaway():
    assert _detect(85.0, [100.0, 95.0, 90.0], target=60.0, heater="bed") is None


def test_a_hotend_holding_or_climbing_above_its_setting_is_still_a_runaway():
    for earlier in ([225.0, 225.0], [215.0, 220.0], [226.0, 224.0, 230.0]):
        report = _detect(225.0 if earlier != [226.0, 224.0, 230.0] else 231.0, earlier)
        assert report is not None and report.failure_type == FailureType.THERMAL_RUNAWAY, earlier


def test_a_bed_holding_above_its_setting_is_still_a_runaway():
    report = _detect(85.0, [84.0, 85.0], target=60.0, heater="bed")
    assert report is not None and report.failure_type == FailureType.THERMAL_RUNAWAY


def test_one_reading_proves_no_fall():
    report = _detect(225.0, [])
    assert report is not None and report.failure_type == FailureType.THERMAL_RUNAWAY


def test_the_absolute_ceiling_holds_while_falling():
    report = _detect(310.0, [330.0, 320.0, 315.0])
    assert report is not None and report.failure_type == FailureType.THERMAL_RUNAWAY


def test_a_bed_reading_with_no_hotend_reading_is_still_judged():
    """The detector read nothing at all when the reading held no hotend, so a
    bed far above its setting went unremarked."""
    report = PrintRecovery().detect_failure(
        printer_name="bench", telemetry={"bed_temp": 95.0, "bed_target": 60.0},
        telemetry_history=[{"bed_temp": 94.0}, {"bed_temp": 95.0}],
    )
    assert report is not None and report.failure_type == FailureType.THERMAL_RUNAWAY


def test_a_heater_that_rose_before_it_fell_is_still_a_runaway():
    """Cooler than it was, but not falling the whole way: out of control."""
    for heater, target, now, earlier in (("hotend", 200.0, 225.0, [230.0, 240.0]), ("bed", 60.0, 85.0, [90.0, 95.0])):
        report = _detect(now, earlier, target=target, heater=heater)
        assert report is not None and report.failure_type == FailureType.THERMAL_RUNAWAY, heater
