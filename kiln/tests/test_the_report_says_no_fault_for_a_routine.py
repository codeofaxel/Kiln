"""The report says no fault for the printer's own routine.

Two of a printer's routines read like trouble to a check that knows only the
numbers: the start-up of a real five-tool print, which cools the nozzle well
below where it was for a step of its own
(``tests/data/bambu_five_tool_start_up_reports.json``), and a spool loaded by
hand, where the printer asks, in its fault field, for the filament of a slot
to be pushed into its tool.  The report a person reads says neither is a fault.
"""
# ruff: noqa: F811 -- "clock" is the replay's fixture, taken by name

from __future__ import annotations

from typing import Any

import pytest

from kiln import server
from tests.test_start_up_is_not_a_stall import (  # noqa: F401
    FIRST_LAYER_AT,
    REPORTS,
    _replaying,
    _without_the_door,
    clock,
)


def _report(adapter: Any, monkeypatch) -> str:
    monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
    said = server.monitor_print(include_snapshot=False)
    assert isinstance(said, str), said
    return said


def test_the_start_up_never_reads_as_a_temperature_deviation(clock, monkeypatch):
    adapter = _replaying(clock, _without_the_door(REPORTS))
    seen: list[str] = []
    while clock.now < FIRST_LAYER_AT:
        said = _report(adapter, monkeypatch)
        assert "deviation" not in said, f"at {clock.now:.0f} s:\n{said}"
        seen.append(said)
        clock.now += 15.0
    assert any("Nozzle: " in said for said in seen)


def test_a_nozzle_running_hot_after_the_start_up_is_still_said(clock, monkeypatch):
    hot = [*REPORTS, [FIRST_LAYER_AT + 60.0, {"nozzle_temper": 260.0, "nozzle_target_temper": 220.0}]]
    adapter = _replaying(clock, _without_the_door(hot))
    clock.now = FIRST_LAYER_AT + 90.0
    assert "Nozzle temperature deviation detected" in _report(adapter, monkeypatch)


@pytest.mark.parametrize(("code", "slot"), [(0x2A02C006, 3), (0x2A03C006, 4), (0x2A04C006, 5)])
def test_a_hand_load_ask_is_said_as_an_ask_not_a_fault(clock, monkeypatch, code, slot):
    """Loading slots 3, 4 and 5 by hand after a print (P3C)."""
    idle = [[0.0, {"gcode_state": "FINISH", "layer_num": 20, "total_layer_num": 20, "mc_percent": 100,
                   "nozzle_temper": 250.0, "nozzle_target_temper": 250.0, "bed_temper": 30.0,
                   "bed_target_temper": 0.0, "print_error": code, "hms": [], "stg_cur": -1, "stg": []}]]
    said = _report(_replaying(clock, idle), monkeypatch)
    assert f"asking for the filament in slot {slot} to be pushed into its tool" in said, said
    assert "Error detected" not in said and "reporting a fault" not in said and "- Errors: None" in said, said


def test_the_terminal_report_says_the_ask_too(clock, monkeypatch):
    from click.testing import CliRunner

    from kiln.cli import main as cli

    idle = [[0.0, {"gcode_state": "FINISH", "layer_num": 20, "total_layer_num": 20, "mc_percent": 100,
                   "nozzle_temper": 250.0, "nozzle_target_temper": 250.0, "print_error": 0x2A03C006,
                   "hms": [], "stg_cur": -1, "stg": []}]]
    adapter = _replaying(clock, idle)
    monkeypatch.setattr(cli, "_get_adapter_from_ctx", lambda _ctx: adapter)
    shown = CliRunner().invoke(cli.cli, ["report", "--no-snapshot"])
    assert shown.exit_code == 0, shown.output
    assert "slot 4 to be pushed into its tool" in shown.output and "Error detected" not in shown.output, shown.output
