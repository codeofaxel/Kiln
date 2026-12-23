"""A print with no layer down is getting ready, whatever its percent reads.

Pinned here: the words at layer 0 of a known layer count, and at every other
reading; that every report door says them, through a real adapter with only
its wire stood in for; and that a print the printer is not at work on is never
said to be getting ready.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from kiln import print_figures
from kiln.print_figures import progress_words
from tests.test_a_print_report_says_what_the_print_takes import (  # noqa: F401 -- fixtures, taken by name
    _command,
    _tool,
    clock,
    printer,
)

# ruff: noqa: F811 -- the printer and clock fixtures are taken by name

AT_TEN = "layer 0 of 20, and the printer's own counter reads 10%"


def _first_line(text: str) -> str:
    return text.splitlines()[0].removeprefix("Print Status — ")


def _report() -> str:
    return _first_line(str(_tool("monitor_print", printer_name="shelf", include_snapshot=False)))


def test_the_words_from_the_start_sequence_to_the_layers() -> None:
    readings = [
        (None, 0, 20), (0, 0, 20), (0.4, 0, 20), (10, 0, 20), (45, 0, 20), (100, 0, 20),
        (15, 1, 20), (32, 1, 20), (56, 7, 45), (50, 12, 24), (100, 20, 20),
        (10, None, None), (10, 0, 0), (10, 0, None), (None, None, None), (None, 7, 45),
    ]
    assert [progress_words(*reading) for reading in readings] == [
        "getting ready, layer 0 of 20",
        "getting ready, layer 0 of 20",
        "getting ready, layer 0 of 20",
        f"getting ready, {AT_TEN}",
        "getting ready, layer 0 of 20, and the printer's own counter reads 45%",
        "getting ready, layer 0 of 20, and the printer's own counter reads 100%",
        "15% complete",
        "layer 1 of 20, and the printer's own counter reads 32%",
        "layer 7 of 45, and the printer's own counter reads 56%",
        "50% complete",
        "100% complete",
        "10% complete",
        "10% complete",
        "10% complete",
        "progress not known",
        "progress not known",
    ]


def test_every_report_door_until_the_first_layer(printer) -> None:
    printer.says("RUNNING", 0, 62, 0, layers=20)
    assert _report() == "getting ready, layer 0 of 20"
    printer.says("RUNNING", 10, 56, 0, layers=20)
    assert _report() == f"getting ready, {AT_TEN}"
    assert _first_line(_command(printer, "report", "--no-snapshot")) == f"getting ready, {AT_TEN}"
    checked = _tool("check_print_health", printer_name="shelf")["checks"]["progress"]["detail"]
    assert checked.startswith(f"getting ready, {AT_TEN}"), checked
    printer.says("RUNNING", 15, 53, 1, layers=20)
    assert _report() == "15% complete"


@pytest.mark.parametrize("state", ["PREPARE", "RUNNING"])
def test_a_printer_at_work_before_its_first_layer_is_getting_ready(printer, state) -> None:
    printer.says(state, 10, 56, 0, layers=20)
    assert _report() == f"getting ready, {AT_TEN}"


@pytest.mark.parametrize("state", ["PAUSE", "FAILED", "IDLE"])
def test_a_print_nobody_is_working_on_is_not_getting_ready(printer, state) -> None:
    printer.says(state, 10, 56, 0, layers=20)
    assert _report() == AT_TEN


def test_a_printer_not_heard_from_is_said_as_it_was(printer, monkeypatch) -> None:
    from kiln.printers.base import PrinterState, PrinterStatus

    printer.says("RUNNING", 10, 56, 0, layers=20)
    job = printer.get_job()
    old = replace(printer.get_state(), state_age_seconds=4 * 3600.0, state_stale_after_seconds=60.0)
    monkeypatch.setattr(printer, "get_job", lambda *_a, **_k: job)
    monkeypatch.setattr(printer, "get_state", lambda *_a, **_k: old)
    assert _report() == f"last heard about 4 hours ago: {AT_TEN} then"
    gone = PrinterState(connected=False, state=PrinterStatus.OFFLINE)
    monkeypatch.setattr(printer, "get_state", lambda *_a, **_k: gone)
    assert _report() == f"the printer cannot be reached; when last heard: {AT_TEN}"


def test_a_reading_with_no_fault_judges_no_picture() -> None:
    assert print_figures.NO_FAULT_READ == (
        "The printer reports no fault and its heaters are on target. Kiln has not judged the picture."
    )
