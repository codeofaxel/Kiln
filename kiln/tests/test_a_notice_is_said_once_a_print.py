"""A notice that asks for nothing is said in a print's first report, not all of them.

The printer is the real Bambu adapter fed reports.  It keeps its videos in
storage of its own, so its "no USB drive" notice is nothing to act on.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from kiln import notices_said
from kiln.cli.main import cli
from kiln.printers.base import describe_notices
from tests.test_a_print_report_says_what_the_print_takes import _tool, clock, printer  # noqa: F401 -- fixtures

# ruff: noqa: F811 -- the fixtures are taken by name

NO_DRIVE = {"attr": 0x0500_0100, "code": 0x0003_0007}
#: The air filter: a notice the person has something to do about.
FILTER = {"attr": 0x2900_0000, "code": 0x0003_0001}
OWN_STORAGE = {"tl_internal_free_kb": 60_000_000, "tl_internal_total_kb": 64_000_000}
SAID = (
    "0500-0100-0003-0007: That is about a USB drive. This printer has room of its own for videos. "
    "It is not a problem with the print, and there is nothing to do."
)


def _says(printer, percent, *hms, name="B", state="RUNNING"):
    printer.says(state, percent, 60, 40, layers=150, name=name, hms=list(hms), ipcam=OWN_STORAGE)


def _notices(printer) -> str | None:
    said = _tool("monitor_print", printer_name="shelf", include_snapshot=False)
    report = said if isinstance(said, str) else said.get("report") or json.dumps(said, ensure_ascii=False)
    return report.split("- Printer notices: ")[1].split("\n")[0] if "- Printer notices: " in report else None


def test_it_reads_as_sentences(printer):
    _says(printer, 10, NO_DRIVE)
    assert describe_notices(printer.get_state().notices) == SAID


def test_the_first_report_says_it_and_the_later_ones_do_not(printer):
    _says(printer, 10, NO_DRIVE)
    assert _notices(printer) == SAID
    for percent in (10, 20, 90):
        _says(printer, percent, NO_DRIVE)
        assert _notices(printer) is None
    # Still in the reading, for whoever asks.
    assert [n["code"] for n in printer.get_state().notices] == ["0500-0100-0003-0007"]


def test_one_that_asks_for_something_is_said_every_time(printer):
    _says(printer, 10, NO_DRIVE, FILTER)
    assert SAID in _notices(printer)
    _says(printer, 40, NO_DRIVE, FILTER)
    assert _notices(printer) == "2900-0000-0003-0001: The air filter is near the end of its life."


def test_one_that_appears_mid_print_is_said_then(printer):
    _says(printer, 10)
    assert _notices(printer) is None
    _says(printer, 30, NO_DRIVE)
    assert _notices(printer) == SAID


@pytest.mark.parametrize("next_print", [{"name": "C", "percent": 60}, {"name": "B", "percent": 2}])
def test_the_next_print_says_it_again(printer, next_print):
    """Another file, or the same one started over."""
    _says(printer, 50, NO_DRIVE)
    assert _notices(printer) == SAID and _notices(printer) is None
    _says(printer, next_print["percent"], NO_DRIVE, name=next_print["name"])
    assert _notices(printer) == SAID


def test_the_terminals_report_says_it_once_too(printer, monkeypatch):
    monkeypatch.setattr("kiln.cli.main._get_adapter_from_ctx", lambda _ctx: printer)
    _says(printer, 10, NO_DRIVE)
    first, second = (CliRunner().invoke(cli, ["report", "--no-snapshot"]).output for _ in range(2))
    assert SAID in first and "Print Status" in second and "0500-0100-0003-0007" not in second


def test_a_reading_with_no_print_or_odd_shapes_never_raises():
    assert notices_said.still_to_say(object(), None, None) == []
    assert notices_said.still_to_say(object(), {"completion": True}, ["x", {"code": None}]) == [{"code": None}]
