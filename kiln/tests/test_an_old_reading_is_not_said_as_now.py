"""A report on a printer Kiln has not heard from for hours says what was true
then as then: how far along it was, never how long the print has been going or
has left now.  The same at every report door, and said once.  A printer with
no print on it is said to be printing nothing.
"""

from __future__ import annotations

import json

import pytest

from tests.test_a_print_report_says_what_the_print_takes import (  # noqa: F401 -- fixtures, taken by name
    WHOLE_SIGN,
    _command,
    _finish,
    _lines,
    _tool,
    clock,
    printer,
    running,
)

# ruff: noqa: F811 -- the printer and clock fixtures are taken by name

HOURS = 4 * 3600
ELAPSED = "Time elapsed: not known, because Kiln has not heard from the printer for about 4 hours | Remaining: not known"


@pytest.fixture
def silent(running, monkeypatch):
    """A print that was running when the printer was last heard, 4 hours ago."""
    running.says("RUNNING", 42, 30, 10)
    _hours_old(running, monkeypatch)
    return running


def _hours_old(printer, monkeypatch) -> None:
    from dataclasses import replace

    now = printer.get_state()
    old = replace(now, state_age_seconds=float(HOURS), state_stale_after_seconds=60.0)
    assert old.state.value == "stale"
    monkeypatch.setattr(printer, "get_state", lambda *_a, **_k: old)


def _says(text: str) -> None:
    lines = text.splitlines()
    assert lines[0] == "Print Status — last heard about 4 hours ago: 42% complete then", text
    assert f"- {ELAPSED}" in lines, text
    assert "Kiln expects" not in text and "30 min" not in text
    comment = next(line for line in lines if line.startswith("Comments: "))
    assert comment.count("has not heard from the printer for about 4 hours") == 1
    assert "When Kiln last heard, it was printing." in comment
    assert "Telemetry" not in text and "14400" not in text and "Printer state:" not in text


def test_the_report_tool(silent) -> None:
    _says(str(_tool("monitor_print", printer_name="shelf", include_snapshot=False)))


def test_the_report_command(silent) -> None:
    _says(_command(silent, "report", "--no-snapshot"))
    data = json.loads(_command(silent, "report", "--no-snapshot", "--json"))["data"]
    assert data["elapsed_seconds"] is None and data["remaining_seconds"] is None
    assert data["print_figures"]["say"][0] == ELAPSED


def test_the_camera_report(silent) -> None:
    told = _tool("monitor_print_vision", printer_name="shelf", include_snapshot=False)
    assert told["print_figures"]["say"][0] == ELAPSED
    assert "time_elapsed_seconds" not in told["print_figures"]


def test_the_health_check(silent) -> None:
    told = _tool("check_print_health", printer_name="shelf")
    detail = told["checks"]["progress"]["detail"]
    assert detail.startswith("last heard about 4 hours ago: 42% complete then"), detail
    assert "remaining" not in detail and "Kiln expects" not in detail


def test_the_status_carries_no_time_worked_out_since(silent) -> None:
    assert "print_time_from" not in _tool("printer_status", printer_name="shelf")["job"]


def test_a_current_reading_is_said_as_before(running) -> None:
    text = str(_tool("monitor_print", printer_name="shelf", include_snapshot=False))
    assert "last heard" not in text and "not known, because Kiln has not heard" not in text
    assert _lines(text)["Material"] == WHOLE_SIGN


def test_a_printer_out_of_reach_is_not_said_to_be_still_going(running, clock, monkeypatch) -> None:
    from kiln.printers.base import PrinterState, PrinterStatus

    running.says("RUNNING", 42, 30, 10)
    job = running.get_job()
    monkeypatch.setattr(running, "get_job", lambda *_a, **_k: job)
    clock.now += HOURS
    gone = PrinterState(connected=False, state=PrinterStatus.OFFLINE)
    monkeypatch.setattr(running, "get_state", lambda *_a, **_k: gone)
    for text in (
        str(_tool("monitor_print", printer_name="shelf", include_snapshot=False)),
        _command(running, "report", "--no-snapshot"),
    ):
        assert text.splitlines()[0] == "Print Status — the printer cannot be reached; when last heard: 42% complete"
        assert "Time elapsed: not known, because Kiln cannot reach the printer | Remaining: not known" in text


def test_a_finished_print_keeps_how_long_it_took(running, clock, monkeypatch) -> None:
    _finish(running, clock)
    before = _tool("monitor_print_vision", printer_name="shelf", include_snapshot=False)["print_figures"]
    _hours_old(running, monkeypatch)
    after = _tool("monitor_print_vision", printer_name="shelf", include_snapshot=False)["print_figures"]
    assert after["ended"] == "completed" and after["say"] == before["say"]
    text = str(_tool("monitor_print", printer_name="shelf", include_snapshot=False))
    assert text.count("has not heard from the printer") == 1, text


def test_an_idle_printer_is_printing_nothing(printer, monkeypatch) -> None:
    printer.says("IDLE", 0, 0, 0, layers=0, name="", gcode_file="")
    for text in (
        str(_tool("monitor_print", printer_name="shelf", include_snapshot=False)),
        _command(printer, "report", "--no-snapshot"),
    ):
        assert text.splitlines()[0] == "Print Status — nothing is printing", text
    _hours_old(printer, monkeypatch)
    text = str(_tool("monitor_print", printer_name="shelf", include_snapshot=False))
    assert text.splitlines()[0].startswith("Print Status — last heard about 4 hours ago:")
    assert "nothing is printing" not in text


def test_the_camera_report_names_the_goals_material(printer, clock, monkeypatch) -> None:
    from kiln import recorded_version

    printer.says("RUNNING", 50, 7, 12)
    asked: list = []
    seen: list = []
    real = recorded_version.of_goal
    monkeypatch.setattr(recorded_version, "of_goal", lambda goal: (asked.append(goal), recorded_version.Recorded(
        material="PETG"))[1] if goal else real(goal))
    from kiln.plugins import monitoring_tools

    report_of = monitoring_tools.report_of
    monkeypatch.setattr(monitoring_tools, "report_of", lambda *a, **k: (seen.append(k), report_of(*a, **k))[1])
    _tool("monitor_print_vision", printer_name="shelf", include_snapshot=False, goal_id="g1")
    assert asked == ["g1"] and seen[-1]["material"] == "PETG"
