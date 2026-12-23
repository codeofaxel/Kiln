"""Every door that reports on a print says the same of the same reading, and
none of them calls a print healthy, or going well, that Kiln only read numbers of.

Pinned here: the terminal's report closes with the chat report's own comment and
names a fault as it does; the one-shot health check says how far along the print
is in the report's words and that no picture was judged; and a watch on a printer
with no camera says what it read.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from kiln import print_figures
from kiln.print_monitor import FirstLayerMonitor, MonitorPolicy
from kiln.printers.base import JobProgress, PrinterState, PrinterStatus
from tests.test_a_print_report_says_what_the_print_takes import (  # noqa: F401 -- fixtures, taken by name
    _command,
    _tool,
    clock,
    printer,
)

# ruff: noqa: F811 -- the printer and clock fixtures are taken by name

STEADY = {"nozzle_temper": 220.0, "nozzle_target_temper": 220.0, "bed_temper": 60.0, "bed_target_temper": 60.0}


def _line(text: str, starts: str) -> str:
    """What the report's line that opens with *starts* says."""
    found = [line.removeprefix("- ") for line in text.splitlines() if line.removeprefix("- ").startswith(starts)]
    assert len(found) == 1, text
    return found[0].removeprefix(starts).strip()


def _both(printer: object, starts: str) -> tuple[str, str]:
    chat = str(_tool("monitor_print", printer_name="shelf", include_snapshot=False))
    return _line(chat, starts), _line(_command(printer, "report", "--no-snapshot"), starts)


@pytest.mark.parametrize("reading", [
    ("RUNNING", 40, 30, 10, STEADY),
    ("RUNNING", 40, 30, 10, {**STEADY, "nozzle_temper": 150.0}),
    ("RUNNING", 40, 30, 10, {}),
    ("RUNNING", 10, 56, 0, STEADY),
    ("RUNNING", 95, 3, 23, STEADY),
    ("PAUSE", 40, 30, 10, STEADY),
    ("IDLE", 0, 0, 0, {}),
])
def test_the_terminal_closes_with_the_chats_comment(printer, reading) -> None:
    state, percent, left, layer, temps = reading
    printer.says(state, percent, left, layer, **temps)
    chat, terminal = _both(printer, "Comments:")
    # In the printer's own start-up the chat's adds what the person will see there.
    assert terminal and chat.startswith(terminal) and (terminal == chat or layer == 0)
    assert "progressing normally" not in terminal


def test_a_steady_print_is_said_as_it_was_read(printer) -> None:
    printer.says("RUNNING", 40, 30, 10, **STEADY)
    assert _both(printer, "Comments:") == (print_figures.NO_FAULT_READ,) * 2


def test_the_terminal_names_a_fault_as_the_chat_does(printer) -> None:
    printer.says("RUNNING", 40, 30, 10, **STEADY, hms=[{"attr": 0x03000100, "code": 0x00010001}])
    chat, terminal = _both(printer, "Errors:")
    assert chat != "None" and terminal == chat
    assert _both(printer, "Comments:")[1].startswith("The printer reports a fault: see Errors.")


def test_the_health_check_says_what_it_read(printer) -> None:
    printer.says("RUNNING", 10, 56, 0, layers=20, **STEADY)
    out = _tool("check_print_health", printer_name="shelf")
    said = out["message"]
    assert "getting ready, layer 0 of 20" in said and "10% complete" not in said
    assert said.endswith(print_figures.PICTURE_NOT_JUDGED)
    assert not {"healthy", "nominal"} & set(said.lower().replace(":", " ").split()), said


def test_a_watch_with_no_camera_says_what_it_read(monkeypatch) -> None:
    adapter = MagicMock()
    adapter.capabilities.can_snapshot = False
    adapter.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.PRINTING, tool_temp_actual=220.0)
    adapter.get_job.return_value = JobProgress(completion=3.0)
    watch = FirstLayerMonitor(adapter, "shelf", policy=MonitorPolicy(first_layer_delay_seconds=0, first_layer_interval_seconds=0))
    said = watch.monitor().message
    assert said.startswith("Kiln read the printer 3 times over ") and "had not ended (last reading: printing)" in said
    assert "has not seen the print" in said and "normally" not in said
