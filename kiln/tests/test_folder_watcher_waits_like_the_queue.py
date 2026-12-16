"""A dropped file the start step holds waits, says why, and starts later.

``kiln ingest watch --auto-queue`` starts each file dropped in a folder, with
nobody there.  When the start step holds a print for what the person said
about the printer (marked needs repair, another plastic loaded, another
nozzle size on record, leveling due, an emergency stop, another printer's
turn), the queue keeps the job in line and says why; the watcher must do the
same, in its normal running mode as well as with ``--json``, and start the
file once the hold is gone.  Its start also names the dropped file, so the
rules that read the file (the plastic and nozzle it was sliced for) can read
it on a printer that cannot hand a file back.

The holds are read from the queue's own code, so a new one reaches both.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, PropertyMock

import pytest
from click.testing import CliRunner

from kiln.printers.base import (
    CodedPrintResult,
    JobProgress,
    PrinterCapabilities,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
)
from kiln import scheduler
from kiln.loaded_plastic import PLASTIC_DIFFERS_CODE
from kiln.machine_repairs import NEEDS_REPAIR_CODE

#: Every refusal after which the queue keeps a job in line, from its code.
QUEUE_WAITS = frozenset({NEEDS_REPAIR_CODE, PLASTIC_DIFFERS_CODE}) | scheduler._START_RULE_CODES | scheduler._TURN_CODES

HELD_SENTENCE = "lid was not started on A: the plastic loaded is PETG and the file was sliced for PLA."


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    import kiln.emergency as emergency

    monkeypatch.setattr(emergency, "_coordinator", None)


def _held(code: str) -> CodedPrintResult:
    return CodedPrintResult(success=False, message=HELD_SENTENCE, refused_before_send=True, code=code)


@pytest.fixture()
def watcher(tmp_path, monkeypatch):
    import kiln.cli.main as cli_main
    import kiln.cli.print_gate as cli_gate

    a = MagicMock()
    type(a).name = PropertyMock(return_value="A")
    type(a).capabilities = PropertyMock(return_value=PrinterCapabilities())
    a.serial = "SER-A"
    a.snapshot_source = None
    a.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.IDLE)
    a.get_job.return_value = JobProgress()
    a.upload_file.return_value = UploadResult(success=True, file_name="lid.gcode", message="ok")
    a.start_print.return_value = PrintResult(success=True, message="started")

    monkeypatch.setattr(cli_main, "_load_fleet_adapters", lambda printer_filter=None: ({"A": a}, []))
    monkeypatch.setattr(cli_main, "_route_printer_for_job", lambda **kw: ("A", None, None))
    monkeypatch.setattr(cli_gate, "confirm_standing_auto_print_at_terminal", lambda **kw: None)
    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "lid.gcode").write_text("G28\nG1 X10 Y10\n")
    return a, drop


def _once(drop) -> dict:
    import kiln.cli.main as cli_main

    result = CliRunner().invoke(
        cli_main.cli, ["ingest", "watch", "--dir", str(drop), "--auto-queue", "--once", "--printer", "A", "--json"],
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output[result.output.index("{"):])["data"]


def _running(drop, monkeypatch, cycles: int) -> str:
    """The watcher in its normal mode for *cycles* scans; what it printed."""
    import time

    import kiln.cli.main as cli_main

    done = {"n": 0}

    def sleep(_seconds):
        done["n"] += 1
        if done["n"] >= cycles:
            raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", sleep)
    result = CliRunner().invoke(
        cli_main.cli, ["ingest", "watch", "--dir", str(drop), "--auto-queue", "--printer", "A"],
    )
    assert result.exit_code == 0, result.output
    return result.output


def test_the_watcher_and_the_queue_wait_on_one_list():
    assert scheduler.START_WAIT_CODES == QUEUE_WAITS


@pytest.mark.parametrize("code", sorted(QUEUE_WAITS))
def test_a_held_file_keeps_its_place_and_says_why(watcher, code):
    a, drop = watcher
    a.start_print.return_value = _held(code)
    out = _once(drop)
    assert out["pending"]["A"] == [str(drop / "lid.gcode")], "the file keeps its place"
    assert out["dispatched"] == [] and out["errors"] == []
    assert [(w["printer"], w["code"], w["sentence"]) for w in out["waiting"]] == [("A", code, HELD_SENTENCE)]


def test_the_running_watcher_says_the_hold_once_and_starts_the_file_after_it(watcher, monkeypatch):
    a, drop = watcher
    a.start_print.side_effect = [_held(PLASTIC_DIFFERS_CODE), PrintResult(success=True, message="started")]
    said = _running(drop, monkeypatch, cycles=3)
    assert said.count(HELD_SENTENCE) == 1, said
    assert "Dispatched: lid.gcode -> A" in said
    assert a.start_print.call_count == 2


def test_a_hold_that_waits_on_time_is_not_sent_again_every_scan(watcher, monkeypatch):
    a, drop = watcher
    a.start_print.return_value = _held(sorted(scheduler._TURN_CODES)[0])
    said = _running(drop, monkeypatch, cycles=4)
    assert a.upload_file.call_count == 1 and a.start_print.call_count == 1
    assert said.count(HELD_SENTENCE) == 1


def test_the_start_names_the_dropped_file(watcher):
    a, drop = watcher
    _once(drop)
    assert a.start_print.call_args.kwargs.get("local_file_path") == str(drop / "lid.gcode")


def test_the_running_watcher_says_what_went_wrong(watcher, monkeypatch):
    a, drop = watcher
    a.upload_file.return_value = UploadResult(success=False, file_name="", message="the printer's storage is full")
    said = _running(drop, monkeypatch, cycles=2)
    assert "storage is full" in said
