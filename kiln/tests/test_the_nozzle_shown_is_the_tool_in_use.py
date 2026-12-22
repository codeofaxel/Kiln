"""On a printer that picks its tools from a rack, the nozzle shown is the one on the head.

The replay is a real print changing tools twice, with two idle reports beside
it (``tests/data/bambu_tool_change_reports.json``).  The printer's top-level
nozzle figure stays with a tool it has put away, which cools on purpose; the
tool on the head is the entry of its own tool list numbered 0.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import PrinterState, PrinterStatus

DATA = json.loads((Path(__file__).parent / "data" / "bambu_tool_change_reports.json").read_text())
PRINTING: list[list[Any]] = DATA["printing"]


def _adapter() -> BambuAdapter:
    return BambuAdapter(
        host="192.0.2.44", access_code="12345678", serial="33100A000000001", timeout=2, printer_model="bambu_p3c",
    )


def _state(report: dict[str, Any]) -> PrinterState:
    return _adapter()._build_state_from_cache(report, age=1.0)


def _unpacked(word: int) -> tuple[int, int]:
    return word & 0xFFFF, word >> 16


def _on_the_head(report: dict[str, Any]) -> tuple[int, int] | None:
    """The reading and setting of the tool on the head, or ``None`` during a hand-over."""
    nozzle = report["device"]["nozzle"]
    held = [tool for tool in nozzle["info"] if tool["id"] == 0]
    return _unpacked(held[0]["temp"]) if held and nozzle["src_id"] == nozzle["tar_id"] else None


def _packed(reading: int, setting: int) -> int:
    return (setting << 16) | reading


def test_the_replay_holds_what_it_is_for():
    apart = [r for _, r in PRINTING if (t := _on_the_head(r)) and abs(t[0] - r["nozzle_temper"]) > 10]
    assert len(apart) > 10, "the top-level figure is another tool's for most of it"
    assert [r for _, r in PRINTING if _on_the_head(r) is None], "and it has hand-overs in it"


def test_every_report_shows_the_tool_on_the_head_or_says_it_is_changing():
    for at, report in PRINTING:
        state, head = _state(report), _on_the_head(report)
        if head is None:
            assert state.tool_temp_actual is None and state.changing_tool, at
            assert "changing tools" in state.tool_temp_note, at
        else:
            assert (state.tool_temp_actual, state.tool_temp_target) == head, at
            assert state.active_tool == report["device"]["nozzle"]["tar_id"] - 16, at
        assert state.reported_nozzle_temp_target is None, "a parked tool is no second reading of a running print"


def test_the_report_never_calls_a_parked_tool_or_a_change_a_deviation(monkeypatch):
    from kiln import server

    adapter = _adapter()
    adapter.get_snapshot = lambda: None  # type: ignore[method-assign]
    adapter._gcode_state_age_locked = lambda: 1.0  # type: ignore[method-assign]
    monkeypatch.setattr(server, "_get_adapter", lambda *a, **k: adapter)
    said_changing = 0
    for at, report in PRINTING:
        adapter._get_cached_status = lambda report=report: report  # type: ignore[method-assign]
        said = str(server.monitor_print(include_snapshot=False))
        assert "deviation" not in said, at
        head = _on_the_head(report)
        if head is None:
            assert "Nozzle: The printer is changing tools" in said, at
        else:
            assert f"Nozzle: {head[0]}°C → {head[1]}°C target" in said, at
        said_changing += "Changing tools." in said
    assert said_changing > 10


def test_the_print_watchdog_does_not_stop_a_print_for_changing_tools():
    from kiln.print_watchdog import PrintWatchdog

    now, adapter, raised = {"at": 0.0}, _adapter(), []
    adapter._gcode_state_age_locked = lambda: 1.0  # type: ignore[method-assign]
    adapter.emergency_stop = lambda: raised.append("stop")  # type: ignore[method-assign]
    dog = PrintWatchdog(adapter=adapter, on_anomaly=raised.append, time_fn=lambda: now["at"])
    for at, report in PRINTING:
        now["at"] = at
        adapter._get_cached_status = lambda report=report: report  # type: ignore[method-assign]
        assert dog.step() is None, at
    assert raised == []


def test_a_real_heater_fault_on_the_tool_in_use_still_stops_the_print():
    """The tool on the head falls away from its setting while the top-level figure looks fine."""
    from kiln.print_watchdog import PrintWatchdog

    report = copy.deepcopy(PRINTING[-1][1])
    report.update(stg_cur=0, nozzle_temper=220.0, nozzle_target_temper=220.0)
    report["device"]["extruder"]["state"] = 1
    nozzle = report["device"]["nozzle"]
    nozzle["src_id"] = nozzle["tar_id"] = 17
    for tool in nozzle["info"]:
        tool["id"] = 0 if tool["addr_id"] == 1 else tool["addr_id"] + 16
    held = next(tool for tool in nozzle["info"] if tool["id"] == 0)
    now, adapter = {"at": 0.0}, _adapter()
    adapter._get_cached_status = lambda: report  # type: ignore[method-assign]
    adapter._gcode_state_age_locked = lambda: 1.0  # type: ignore[method-assign]
    adapter.emergency_stop = lambda: True  # type: ignore[method-assign]
    dog = PrintWatchdog(adapter=adapter, time_fn=lambda: now["at"])
    flag = None
    for minute in range(12):
        held["temp"] = _packed(220 if minute < 3 else max(30, 220 - 25 * (minute - 2)), 220)
        now["at"] = minute * 60.0
        flag = flag or dog.step()
    assert flag is not None and flag.rule == "tool_drop"


class TestWithNothingPrinting:
    def test_the_tool_being_loaded_is_the_one_shown(self):
        """A tool on the head at 250 while the top-level figure reads 34 and off."""
        report = DATA["idle"]["loading"]
        state = _state(report)
        assert (state.tool_temp_actual, state.tool_temp_target) == _on_the_head(report) == (250, 250)

    def test_a_parked_tool_left_on_is_seen_by_the_idle_heat_check(self, monkeypatch):
        from kiln.heater_watchdog import HeaterWatchdog

        report = copy.deepcopy(DATA["idle"]["parked"])
        assert _on_the_head(report) is None and _state(report).tool_temp_target == 0
        report["device"]["nozzle"]["info"][3]["temp"] = _packed(205, 220)
        state = _state(report)
        assert (state.tool_temp_actual, state.tool_temp_target, state.active_tool) == (205, 220, 3)
        assert "warmest of the parked tools" in state.tool_temp_note
        assert not state.changing_tool

        cooled: list[Any] = []
        printer = SimpleNamespace(get_state=lambda: state, set_tool_temp=cooled.append, set_bed_temp=cooled.append)
        dog = HeaterWatchdog(get_adapter=lambda: printer, timeout_minutes=0.0001)
        dog._last_heater_activity = 1.0
        dog._tick()
        assert cooled == [0]

    def test_a_hotter_setting_on_a_parked_tool_is_kept_beside_the_tool_on_the_head(self):
        report = copy.deepcopy(DATA["idle"]["loading"])
        report["device"]["nozzle"]["info"][4]["temp"] = _packed(60, 260)
        state = _state(report)
        assert (state.tool_temp_actual, state.reported_nozzle_temp_target) == (250, 260)


class TestOtherPrintersAreUntouched:
    @pytest.mark.parametrize("extruders", [0, 2], ids=["none stated", "two"])
    def test_only_a_one_head_printer_with_a_rack_is_read_this_way(self, extruders):
        from kiln.printers.bambu import _tool_on_the_head

        report = copy.deepcopy(PRINTING[0][1])
        report["device"]["extruder"]["state"] = extruders
        assert _tool_on_the_head(report, running=True) is None

    def test_a_printer_that_names_no_rack_place_keeps_its_top_level_figure(self):
        report = copy.deepcopy(PRINTING[0][1])
        nozzle = report["device"]["nozzle"]
        nozzle.update(src_id=0, tar_id=0, info=[{"id": 0, "temp": _packed(100, 100)}])
        report.update(nozzle_temper=219.6, nozzle_target_temper=220.0)
        state = _state(report)
        assert (state.tool_temp_actual, state.tool_temp_target, state.active_tool) == (219.6, 220.0, None)
        assert state.changing_tool is None and "changing_tool" not in state.to_dict()

    def test_a_running_print_with_no_tool_on_the_head_shows_no_parked_figure(self):
        report = {**copy.deepcopy(DATA["idle"]["parked"]), "gcode_state": "RUNNING"}
        state = _state(report)
        assert state.state is PrinterStatus.PRINTING and state.tool_temp_actual is None
        assert "No tool is on the head" in state.tool_temp_note


def test_the_fixture_names_no_printer():
    for report in (*DATA["idle"].values(), *(r for _, r in PRINTING)):
        assert set(report) <= {
            "gcode_state", "stg_cur", "stg", "layer_num", "mc_percent", "mc_remaining_time", "nozzle_temper",
            "nozzle_target_temper", "bed_temper", "bed_target_temper", "device",
        }
        assert all(set(tool) == {"addr_id", "id", "temp"} for tool in report["device"]["nozzle"]["info"])
