"""A heater hotter than its printer is made to run it is said, whatever the
printer is doing.

The limit is the printer's own record, never the generic floor, and a record
this install does not hold is never asked for: these reads are polled.  The
two reports say the sentence first, and a status reply carries the numbers so
a reader elsewhere can say it too.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from kiln import _pro_catalog_bridge, server
from kiln.cli import main as cli
from kiln.printers.base import JobProgress, PrinterState, PrinterStatus
from kiln.safety_profiles import held_limits, hotter_than_made_for

MADE_FOR = "kilntest_open"  # 300 °C nozzle, 110 °C bed
HOT = (
    "The nozzle is at 312°C, hotter than the 300°C this printer is made for. "
    "Go and look at the printer now, and turn it off at its power switch if it keeps getting hotter."
)


def _printer(model: Any = MADE_FOR) -> SimpleNamespace:
    return SimpleNamespace(declared_printer_model=lambda: model)


def _reading(tool: float | None = 220.0, target: float | None = 220.0, bed: float | None = 60.0,
             bed_target: float | None = 60.0, **more: Any) -> dict[str, Any]:
    return {"tool_temp_actual": tool, "tool_temp_target": target, "bed_temp_actual": bed, "bed_temp_target": bed_target, **more}


class TestTheLimitIsThePrintersOwn:
    def test_a_printer_whose_record_is_held(self):
        assert held_limits(MADE_FOR) == (300.0, 110.0)

    @pytest.mark.parametrize("model", [None, "", "default", "a printer nobody listed", MagicMock()])
    def test_the_generic_floor_is_nobodys_limit(self, model):
        assert held_limits(model) is None
        assert hotter_than_made_for(_reading(400.0), _printer(model)) == ""

    def test_a_printer_that_names_no_model_has_none(self):
        assert hotter_than_made_for(_reading(400.0), SimpleNamespace()) == ""

    def test_a_record_that_is_not_held_is_not_asked_for(self, monkeypatch):
        asked: list[Any] = []
        monkeypatch.setattr(_pro_catalog_bridge, "printer_record", asked.append)
        assert held_limits("bambu_p3c") is None
        assert asked == []


class TestWhenItIsSaid:
    @pytest.mark.parametrize("more", [
        {}, {"changing_tool": True}, {"tool_temp_note": "The printer's report does not say which nozzle is in use."},
    ], ids=["printing", "changing_tools", "maybe_another_tool"])
    def test_a_nozzle_past_it(self, more):
        assert hotter_than_made_for(_reading(312.0, 220.0, **more), _printer()) == HOT

    @pytest.mark.parametrize("target", [None, 0.0, 320.0], ids=["no_setting", "switched_off", "a_setting_above_the_limit"])
    def test_whatever_it_is_set_to(self, target):
        assert hotter_than_made_for(_reading(312.0, target), _printer()) == HOT

    def test_a_bed_past_it(self):
        assert hotter_than_made_for(_reading(bed=117.0, bed_target=110.0), _printer()).startswith(
            "The bed is at 117°C, hotter than the 110°C this printer is made for.")

    @pytest.mark.parametrize("reading", [
        _reading(306.0, 300.0), _reading(bed=113.0, bed_target=110.0), _reading(300.0, 220.0), _reading(None, None, None, None),
    ], ids=["the_swing_of_a_setting_at_the_limit", "the_beds_swing", "at_the_limit", "nothing_read"])
    def test_and_when_it_is_not(self, reading):
        assert hotter_than_made_for(reading, _printer()) == ""


@pytest.fixture
def printer(monkeypatch):
    """A printer both reports read, whose state the test sets."""
    adapter = MagicMock()
    adapter.declared_printer_model.return_value = MADE_FOR
    adapter.get_job.return_value = JobProgress(completion=40.0, current_layer=20, total_layers=50)

    def reading(**fields: Any) -> MagicMock:
        state = PrinterState(**{
            "connected": True, "state": PrinterStatus.PRINTING, "tool_temp_actual": 312.0, "tool_temp_target": 220.0,
            "bed_temp_actual": 60.0, "bed_temp_target": 60.0, **fields,
        })
        adapter.get_state.return_value = state
        adapter.get_status.return_value = (state, adapter.get_job.return_value)
        return adapter

    monkeypatch.setattr(server, "_get_adapter", lambda *a, **k: adapter)
    monkeypatch.setattr(server, "_resolve_printer_model_live", lambda *a, **k: MADE_FOR)
    monkeypatch.setattr(cli, "_get_adapter_from_ctx", lambda *a, **k: adapter)
    return reading


def _reports() -> list[str]:
    return [str(server.monitor_print(include_snapshot=False)),
            CliRunner().invoke(cli.cli, ["report", "--no-snapshot"]).output]


class TestBothReportsSayIt:
    def test_in_the_printers_own_start_up(self, printer):
        """The one time neither report grades a heater above its setting."""
        printer(reported_stage={"number": 14, "plan": [2, 14]}).get_job.return_value = JobProgress(completion=0.0, current_layer=0)
        for said in _reports():
            assert HOT in " ".join(said.split()), said
            assert "deviation" not in said and "progressing normally" not in said, said

    def test_in_a_tool_change(self, printer):
        printer(changing_tool=True)
        for said in _reports():
            assert HOT in " ".join(said.split()), said

    def test_and_say_nothing_of_a_nozzle_at_its_setting(self, printer):
        printer(tool_temp_actual=219.0)
        for said in _reports():
            assert "made for" not in said, said


class TestAStatusReplyCarriesTheNumbers:
    @pytest.mark.parametrize("detail", ["lite", "full"])
    def test_at_both_detail_levels(self, printer, detail):
        printer(active_tool=1)
        reply = server.printer_status(detail=detail)
        assert reply["temp_limits"] == {"tool_c": 300.0, "bed_c": 110.0}
        assert reply["printer"]["active_tool"] == 1

    def test_and_none_for_a_printer_kiln_holds_no_record_of(self, printer, monkeypatch):
        printer()
        monkeypatch.setattr(server, "_resolve_printer_model_live", lambda *a, **k: "a printer nobody listed")
        assert "temp_limits" not in server.printer_status(detail="lite")
