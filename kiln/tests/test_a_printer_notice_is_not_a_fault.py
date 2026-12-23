"""What the printer reports while it carries on is a notice, shown and never a fault.

The printer here is the real Bambu adapter fed reports.  A notice raises no
fault banner, no "paused for it", no error state, and holds no start; the
report lists it under the printer's notices.  Any other code, and any Kiln
cannot place, reads as a fault as before.
"""

from __future__ import annotations

import json
import re

import pytest

from kiln.cli.output import format_status
from kiln.printers.bambu_pauses import notice_said
from kiln.printers.base import PrinterStatus, describe_fault_remedy, fault_banner
from tests.test_a_print_report_says_what_the_print_takes import _tool, clock, printer  # noqa: F401 -- fixtures

# ruff: noqa: F811 -- the fixtures are taken by name

NO_STICK = {"attr": 0x0500_0100, "code": 0x0003_0007}
CLOGGED = {"attr": 0x0300_0900, "code": 0x0002_0002}
#: The same level as the notice, and about the print itself.
SPAGHETTI = {"attr": 0x0C00_0300, "code": 0x0003_0008}
NO_SUCH_LEVEL = {"attr": 0x0500_0100, "code": 0x0009_0007}
PAUSED_BY_A_PERSON = 0x0300_8001
MAPPING_FAILED = 0x2A00_8012


def _reads(printer, state="RUNNING", hms=(NO_STICK,), error=0):
    printer.says(state, 30, 60, 40, layers=150, name="B", print_error=error, hms=list(hms))
    return printer.get_state()


def _report() -> str:
    said = _tool("monitor_print", printer_name="shelf", include_snapshot=False)
    return said if isinstance(said, str) else said.get("report") or json.dumps(said, ensure_ascii=False)


@pytest.mark.parametrize(("state", "word"), [("RUNNING", "printing"), ("PAUSE", "paused"), ("IDLE", "idle")])
def test_a_notice_is_no_fault_whatever_the_printer_is_doing(printer, state, word):
    reading = _reads(printer, state)
    assert reading.state.value == word and reading.faults is None and reading.fault_note is None
    assert fault_banner(reading) is None and fault_banner(reading.to_dict()) is None
    assert [n["code"] for n in reading.to_dict()["notices"]] == ["0500-0100-0003-0007"]


def test_the_report_lists_it_once_as_a_notice(printer):
    _reads(printer)
    said = _report()
    errors, notices = (said.split(f"- {head}: ")[1].split("\n")[0] for head in ("Errors", "Printer notices"))
    assert errors == "None" and notices.startswith("0500-0100-0003-0007: ") and "storage" in notices
    assert said.count("0500-0100-0003-0007") == 1
    status = _tool("printer_status", printer_name="shelf", detail="lite")
    assert status["printer"]["notices"] and "fault_warning" not in status
    shown = " ".join(format_status(printer.get_state().to_dict(), {}).replace("│", " ").split())
    assert "Notices" in shown and "Screen" not in shown and "Fault" not in shown


def test_a_person_pausing_the_print_is_not_blamed_on_the_notice(printer):
    banner = fault_banner(_reads(printer, "PAUSE", error=PAUSED_BY_A_PERSON))
    assert banner["pause_kind"] == "person" and banner["codes"] == ["0300-8001"]
    assert "paused for it" not in banner["note"]


def test_it_keeps_the_code_and_what_kiln_reads_in_it(printer, monkeypatch):
    from kiln.printers import bambu
    from kiln.printers.base import describe_notices, describe_screen_faults

    def read(entry, **_kw):
        entry.update(reading="The slot for the stick is empty.", remedy="Push a stick in until it clicks.")

    monkeypatch.setattr(bambu, "_attach_reading", read)
    monkeypatch.setattr(bambu, "lookup_screen_text", lambda *_a, **_k: ("No external storage detected.", "maker"))
    reading = _reads(printer)
    as_a_fault = " ".join(
        line.strip() for line in describe_screen_faults(bambu.compose_bambu_faults(dict(printer._last_status)))
    )
    assert describe_notices(reading.notices) == as_a_fault
    for told in ("0500-0100-0003-0007: No external storage detected.", "The slot for the stick", "Push a stick in"):
        assert told in as_a_fault and told in _report().split("- Printer notices: ")[1].split("\n")[0]


def test_the_next_print_is_offered_with_no_fault_said(printer):
    reading = _reads(printer, "IDLE")
    assert reading.faults is None and fault_banner(reading) is None
    checks = {c["name"]: c["passed"] for c in _tool("preflight_check", printer_name="shelf")["checks"]}
    assert checks["printer_idle"] and checks["no_errors"]


@pytest.mark.parametrize("fault", [CLOGGED, SPAGHETTI, NO_SUCH_LEVEL])
def test_a_fault_beside_a_notice_and_one_kiln_cannot_place_are_faults(printer, fault):
    reading = _reads(printer, "PAUSE", hms=[NO_STICK, fault])
    banner = fault_banner(reading)
    assert len(banner["codes"]) == 1 and banner["code"] != "0500-0100-0003-0007"
    assert banner["needs_person"] and "PRINTER FAULT" in banner["note"]
    assert banner["code"] in _report().split("- Errors: ")[1].split("\n")[0]
    assert reading.notices


def test_a_fault_code_beside_a_notice_is_the_state(printer):
    reading = _reads(printer, "FAILED", error=0x0300_4000)
    assert reading.state is PrinterStatus.ERROR and reading.fault_note and reading.notices
    assert fault_banner(reading)["codes"] == ["0300-4000"]


@pytest.mark.parametrize("code", ["0500-0100-0002-0007", "0500-0100", "", None, "0700-7000-0003-0012",
                                  "0300-0900-0003-0009", "0500-0100-0003-00FF",
                                  # A card that is full, read-only or unformatted can hold the print file.
                                  "0500-0100-0003-0004", "0500-0100-0003-0005", "0500-0100-0003-0006"])
def test_only_a_placed_code_of_that_level_is_a_notice(code):
    assert notice_said(code) is None


@pytest.mark.parametrize("code", ["0500-0100-0003-0007", "0500-0100-0003-0015", "0701-2200-0003-0002", "2A00-2100-0003-0002",
                                  "0700-5600-0003-0001", "0501-0400-0003-0002"])
def test_the_notices_kiln_knows(code):
    assert notice_said(code)


class TestResumeIsSaidOnce:
    READING = 'Failed to get AMS 3P mapping table; please select "Resume" to retry.'

    def test_a_reading_that_says_it(self, printer, monkeypatch):
        monkeypatch.setattr("kiln.printers.bambu.lookup_screen_text", lambda *_a, **_k: (self.READING, "maker"))
        reading = _reads(printer, "PAUSE", hms=(), error=MAPPING_FAILED)
        said = f"{reading.fault_note} {reading.fault_remedy}"
        assert len(re.findall(r'(?i)(tap|press|select) "?resume', said)) == 1 and "cancel_print" in said
        assert said.count("`resume_print`") == 1
        reply = json.dumps(_tool("printer_status", printer_name="shelf"))
        assert "`resume_print`" in reply

    def test_a_fix_that_says_it_and_one_that_does_not(self):
        told = describe_fault_remedy("Free the spool, then press Resume on the printer's screen.", doing="paused")
        assert len(re.findall(r"(?i)(tap|press) resume", told)) == 1 and "`resume_print`" in told and told.startswith("Free the spool")
        assert "tap Resume" in describe_fault_remedy("Free the spool.", doing="paused", reading="It is stuck.")
