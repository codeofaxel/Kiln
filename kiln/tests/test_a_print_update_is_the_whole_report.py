"""Asked how a print is going, an agent is sent to the report a person is shown whole.

Each place an agent reads on the way to an answer is driven here: the status
read it reaches for, the two tools' descriptions, and what it reads first.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from kiln import server
from kiln.printers.base import JobProgress, PrinterState, PrinterStatus
from kiln.printers.octoprint import OctoPrintAdapter
from kiln.skill_manifest import PRINT_UPDATE_LINE, SkillManifest


def _status(state: PrinterStatus, detail: str, **fields) -> dict:
    adapter = MagicMock(spec=OctoPrintAdapter)
    adapter.get_state.return_value = PrinterState(connected=True, state=state, **fields)
    adapter.get_job.return_value = JobProgress(file_name="part.gcode", completion=47.0)
    with patch("kiln.server._get_adapter", return_value=adapter):
        return server.printer_status(detail=detail)


def _tool(name: str):
    return next(tool for tool in server.mcp._tool_manager.list_tools() if tool.name == name)


@pytest.mark.parametrize("detail", ["full", "lite"])
@pytest.mark.parametrize("state", [PrinterStatus.PRINTING, PrinterStatus.PAUSED])
def test_a_status_read_during_a_print_names_the_report_to_show(state, detail):
    said = _status(state, detail)["show_the_person"]
    assert "whole report" in said and "`monitor_print`" in said
    assert "\n" not in said and len(said) < 120, "one short line: this read is polled"


@pytest.mark.parametrize("detail", ["full", "lite"])
def test_with_no_print_on_nothing_is_added(detail):
    assert "show_the_person" not in _status(PrinterStatus.IDLE, detail)


def test_the_tool_it_names_gives_the_report():
    adapter = MagicMock(spec=OctoPrintAdapter)
    adapter.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.PRINTING)
    adapter.get_job.return_value = JobProgress(file_name="part.gcode", completion=47.0)
    with patch("kiln.server._get_adapter", return_value=adapter):
        report = server.monitor_print(include_snapshot=False)
    for line in ("Print Status", "- Layer:", "Remaining:", "- Nozzle:", "- Bed:", "- Speed:", "- Errors:", "- Material", "- Cost:"):
        assert line in report, line


def test_both_tools_say_it_where_an_agent_chooses_between_them():
    assert "asks how a print is going" in " ".join(_tool("printer_status").description.split())
    assert "``monitor_print``" in _tool("printer_status").description
    assert "whole report, every line as written" in " ".join(_tool("monitor_print").description.split())


def test_what_an_agent_reads_first_says_it():
    steps = _tool("get_started").fn()["quick_start"]
    assert sum(PRINT_UPDATE_LINE in step for step in steps) == 1
    assert PRINT_UPDATE_LINE in SkillManifest().agent_rules
