"""Every print Kiln starts while a person is signed in reports how it ended.

To their own account and no other, whatever the ending was and whoever could
name it.  The account learns that a print of no kept version ended, how, on
which model and with what plastic, and nothing about the file.  What a person
keeps on their computer stays there, and a print started with nobody signed in
is nobody's to report.

Each print here goes through the start step every adapter shares, and its
ending is read off the printer the way Kiln reads one.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

import kiln.server
from kiln import auto_record_hook, outcome_courier, plate_state
from kiln.persistence import get_db
from kiln.print_consent import PrintConsent, reset_consent, set_consent
from kiln.printers.base import PrinterStatus
from kiln.registry import PrinterRegistry
from tests import _account_bench
from tests._approval_bench import Machine, gcode

EVT = "evt_0123456789abcdef"
FILE = "secret_bracket.gcode"


class Desk:
    """A person's computer and account, and the one printer beside it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
        self.folder = folder
        self.computer, self.account = _account_bench.here(monkeypatch, folder)
        self.printer = Machine()
        PrinterRegistry().register("garage", self.printer)

    def starts(self, file: str = FILE, *, on_record: str | None = None, by_hand: bool = False, **how: Any) -> None:
        """One print, started; *on_record* is the start the account recorded
        for the yes it rests on, and *by_hand* a file that did not reach the
        printer through Kiln."""
        self.printer.status = PrinterStatus.IDLE
        self.printer.get_state()
        if by_hand:
            self.printer.held[file] = gcode().encode()
        else:
            (self.folder / file).write_text(gcode())
            self.printer.upload_file(str(self.folder / file))
        plate_state.mark_clear(self.printer, "test")
        yes = set_consent(PrintConsent(
            tool="start_print", file_name=file, printer_name=None, start_event_id=on_record or "",
        ))
        try:
            started = self.printer.start_print(file, **how)
        finally:
            reset_consent(yes)
        assert started.success, started.message

    def ends(self, ending: str) -> None:
        """The printer is read while it prints and again when it stopped."""
        self.printer.get_state()
        if ending == "cancelled":
            auto_record_hook.note_cancel_requested(self.printer)
        self.printer.status = PrinterStatus.ERROR if ending == "failed" else PrinterStatus.IDLE
        self.printer.get_state()

    def prints(self, ending: str = "failed", file: str = FILE, **how: Any) -> None:
        self.starts(file, **how)
        self.ends(ending)

    def push(self, **limit: int) -> list[dict[str, Any]]:
        """What the account is sent when the courier runs now."""
        outcome_courier.push_owed(db=get_db(), **limit)
        return self.account.sent()


@pytest.fixture
def desk(monkeypatch, tmp_path) -> Desk:
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setattr(auto_record_hook, "_HOOK_STATE", auto_record_hook._HookState())
    return Desk(monkeypatch, tmp_path)


# ---------------------------------------------------------------------------
# Whose account
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ending", ["failed", "cancelled", "unknown"])
def test_it_goes_to_the_account_this_computer_was_signed_in_to(desk, ending):
    desk.computer.sign_in("mine")
    desk.prints(ending)
    (row,) = desk.push()
    assert row["ending"] == ending
    assert desk.push() == [], "sent once"


def test_a_print_started_signed_out_is_not_sent_by_a_later_sign_in(desk):
    desk.prints("failed", "one.gcode")
    desk.starts("two.gcode")
    desk.computer.sign_in("mine")
    desk.ends("failed")
    assert desk.push() == []
    desk.prints("failed", "three.gcode")
    assert len(desk.push()) == 1, "the one started since"


@pytest.mark.parametrize("version", [{}, {"version_id": "v-1", "design_id": "d-1"}], ids=["any file", "a kept version"])
def test_it_waits_for_its_own_account_and_goes_to_no_other(desk, version):
    desk.computer.sign_in("mine")
    desk.prints("failed", **version)
    desk.computer.sign_in("theirs")
    assert desk.push() == []
    desk.computer.sign_in("mine")
    (row,) = desk.push()
    assert row["ending"] == "failed"


def test_a_sign_in_that_has_run_out_is_still_that_persons(desk):
    desk.computer.sign_in("mine")
    desk.computer.sign_in_runs_out()
    desk.prints("failed")
    assert desk.push() == [], "nothing goes up until they sign in again"
    desk.computer.sign_in("mine")
    assert len(desk.push()) == 1


def test_whose_print_it_is_is_settled_at_its_start(desk):
    desk.computer.sign_in("mine")
    desk.prints("failed")
    job = get_db().list_print_outcomes(include_all=True)[0]["job_id"]
    assert get_db().set_outcome_account(job, "another") is False
    assert len(desk.push()) == 1


def test_whose_print_it_is_stays_with_the_store(desk):
    """Not in a row any reader is handed, nor in what an assistant is told of
    the printer."""
    from kiln.auth_session import account_code_on_file

    desk.computer.sign_in("mine")
    desk.prints("unknown")
    told = kiln.server.mcp._tool_manager.get_tool("get_printer_insights").fn(printer_name="garage")
    assert [row["outcome"] for row in told["unresolved_prints"]] == ["unknown"], told
    code = account_code_on_file()
    assert len(code) == 32 and code not in json.dumps(told, default=str)
    assert len(desk.push()) == 1


def test_a_kept_versions_print_started_signed_out_goes_as_it_always_has(desk):
    desk.prints("failed", version_id="v-1", design_id="d-1")
    desk.computer.sign_in("mine")
    (row,) = desk.push()
    assert (row["version_id"], row["ending"]) == ("v-1", "failed")


def test_a_print_from_before_kiln_noted_the_account_is_never_sent(desk):
    """A computer that is updated holds every print it ever recorded, and the
    person was told of none of them going anywhere."""
    db = get_db()
    desk.computer.sign_in("mine")
    db.open_pending_outcome(job_id="start:garage:1", printer_name="garage", file_name="old.gcode")
    for job, ending in (("start:garage:1", "failed"), ("reported", "success")):
        db.save_print_outcome({"job_id": job, "printer_name": "garage", "outcome": ending, "determined_by": "observed"})
    assert len(db.list_print_outcomes(include_all=True)) == 2
    assert desk.push() == []


def test_a_job_the_printer_ran_by_itself_is_not_sent(desk):
    """Copied from the printer's own log: Kiln started none of them."""
    from kiln.failure_vocabulary import PRINTER_LOG

    desk.computer.sign_in("mine")
    get_db().save_print_outcome({
        "job_id": "moonraker:7", "printer_name": "garage", "file_name": "theirs.gcode", "outcome": "failed",
        "determined_by": PRINTER_LOG, "agent_id": "auto",
    })
    assert desk.push() == []


# ---------------------------------------------------------------------------
# What stays on this computer
# ---------------------------------------------------------------------------


def test_a_print_made_under_this_computer_only_is_never_sent(desk):
    """Not then, and not once the person keeps their prints on the account
    again: the choice was theirs when it printed."""
    from kiln import print_keeping

    desk.computer.sign_in("mine")
    desk.account.keeps_prints_on = "computer"
    assert print_keeping.refresh_account_choice(fresh=True) == "computer"
    desk.prints("failed")
    assert desk.push() == []
    desk.account.keeps_prints_on = "account"
    assert print_keeping.refresh_account_choice(fresh=True) == "account"
    assert desk.push() == []
    assert len(get_db().list_print_outcomes(include_all=True)) == 1, "it is in the history here"


def test_a_print_they_asked_not_to_keep_is_never_sent(desk):
    desk.computer.sign_in("mine")
    desk.prints("failed", keep_record=False)
    assert desk.push() == []


def test_a_print_of_a_design_locked_to_this_computer_waits_here(desk):
    from kiln.history_vault import HistoryVault

    desk.computer.sign_in("mine")
    vault = HistoryVault()
    vault.set_locked("d-1", True)
    desk.prints("failed", design_id="d-1")
    assert desk.push() == []
    vault.set_locked("d-1", False)
    vault.close()
    assert len(desk.push()) == 1


@pytest.mark.parametrize("locked", [True, False], ids=["locked", "not locked"])
def test_a_file_known_only_by_its_name_is_held_for_the_design_it_was_sliced_from(desk, monkeypatch, locked):
    """The printer cannot hand the file back, so its bytes are not known; by
    its name it was last sliced from a design, which may be locked."""
    import kiln.history_vault as history_vault
    from kiln import print_lineage
    from tests.test_every_reader_sees_every_saved_design import _library_only, cube

    monkeypatch.setenv("HOME", str(desk.folder))
    monkeypatch.setattr(history_vault, "_kiln_home", lambda: desk.folder / ".kiln")
    model = cube(desk.folder / "part.stl")
    _library_only(desk.folder, model)
    (desk.folder / FILE).write_text("; Kiln's own slice of it\n")
    print_lineage.record_slice(str(model), str(desk.folder / FILE))
    print_lineage.flush()
    if locked:
        vault = history_vault.HistoryVault()
        vault.set_locked("mug", True)
        vault.close()
    monkeypatch.setattr(desk.printer, "read_print_file", lambda _name: None)
    desk.computer.sign_in("mine")
    desk.prints("failed", by_hand=True)

    (kept,) = get_db().list_print_outcomes(include_all=True)
    assert (kept["version_id"], kept["design_id"]) == (None, None), "a name alone names no version"
    assert len(desk.push()) == (0 if locked else 1)


# ---------------------------------------------------------------------------
# What goes up
# ---------------------------------------------------------------------------

#: All an account is ever sent about a print of no kept version.
THE_ENDING = {
    "source_job_id", "ending", "determined_by", "failure_mode", "reached_plastic", "machine_code", "printer_model",
    "material", "progress_at_end", "layer_at_end", "started_at", "ended_at",
}


@pytest.mark.parametrize("on_record", [None, EVT], ids=["no start on record", "a start on record"])
def test_a_print_of_no_kept_version_sends_its_ending_and_nothing_else(desk, on_record):
    desk.computer.sign_in("mine")
    desk.prints("failed", on_record=on_record, design_id="d-secret", material="PLA")
    # Everything else this computer keeps about a print, on this one's row.
    db = get_db()
    db._conn.execute(
        "UPDATE print_outcomes SET branch_id = 'b-secret', nozzle_diameter_mm = 0.4, settings_code = ?, "
        "spool_id = 'spool-secret', firmware_version = '01.02.03.04', progress_at_end = 0.5, layer_at_end = 12, "
        "reached_plastic = 1, notes = 'their own words', note_by = 'person', stop_reason_asked = 1.0, "
        "experiment = '{\"kind\": \"mixed_nozzle_sizes\", \"nozzle_sizes\": [0.4, 0.6]}'",
        ("ab" * 16,),
    )
    db._conn.commit()
    (row,) = desk.push()
    assert set(row) == THE_ENDING | ({"print_event_id"} if on_record else set())
    assert re.fullmatch(r"[0-9a-f]{32}", row["source_job_id"])
    assert (row["ending"], row["determined_by"], row["material"], row["layer_at_end"]) == ("failed", "observed", "PLA", 12)
    text = json.dumps(row)
    for theirs in ("garage", "secret", "192.0.2.20", desk.printer.serial, "their own words", "01.02.03.04"):
        assert theirs.lower() not in text.lower(), theirs

    # A note taken back later is not said either: there was none to take back.
    db.clear_print_note(db.list_print_outcomes(include_all=True)[0]["job_id"])
    assert all(set(again) == set(row) for again in desk.push())


def test_a_surer_word_later_goes_up_under_the_same_id(desk):
    from kiln.plugins.learning_tools import record_print_outcome

    desk.computer.sign_in("mine")
    desk.prints("unknown")
    (first,) = desk.push()
    assert first["ending"] == "unknown"
    job = get_db().list_print_outcomes(include_all=True)[0]["job_id"]
    said = record_print_outcome(job_id=job, outcome="failed", failure_mode="power_loss")
    assert said.get("success") is True, said
    (again,) = desk.push()
    assert (again["ending"], again["failure_mode"], again["determined_by"]) == ("failed", "power_loss", "user_reported")
    assert again["source_job_id"] == first["source_job_id"]


def test_a_part_saved_after_it_printed_is_the_same_print_on_the_account(desk):
    """Printed first and saved once it came out well: its row names the
    version from then on, and goes up again under the id it already had."""
    desk.computer.sign_in("mine")
    desk.prints("failed")
    (first,) = desk.push()
    (row,) = get_db().list_print_outcomes(include_all=True)
    assert get_db().name_the_design_printed(row["id"], design_id="d-1", version_id="v-1")
    (again,) = desk.push()
    assert (again["source_job_id"], again["version_id"], again["ending"]) == (first["source_job_id"], "v-1", "failed")


# ---------------------------------------------------------------------------
# An account that does not take such a print yet
# ---------------------------------------------------------------------------


def test_an_ending_the_account_does_not_take_yet_stays_owed(desk):
    desk.computer.sign_in("mine")
    desk.account.takes = _account_bench.names_a_version_or_a_start
    desk.prints("failed")
    assert len(desk.push()) == 1 and len(desk.push()) == 1, "refused, so it is offered again"
    desk.account.takes = lambda _row: True
    assert len(desk.push()) == 1
    assert desk.push() == [], "taken"


def test_a_refusal_of_a_print_that_names_a_version_or_a_start_is_final_as_before(desk):
    desk.computer.sign_in("mine")
    desk.account.takes = lambda _row: False
    desk.prints("failed", "one.gcode", version_id="v-1")
    desk.prints("failed", "two.gcode", on_record=EVT)
    assert len(desk.push()) == 2
    assert desk.push() == []


def test_the_ones_not_taken_yet_never_hold_back_the_rest(desk):
    desk.computer.sign_in("mine")
    desk.account.takes = _account_bench.names_a_version_or_a_start
    for n in range(3):
        desk.prints("failed", f"old_{n}.gcode")
    assert len(desk.push(limit=3)) == 3
    desk.prints("failed", "kept.gcode", version_id="v-1")
    desk.prints("cancelled", "newest.gcode")
    sent = desk.push(limit=3)
    assert sent[0].get("version_id") == "v-1", "what the account takes goes first"
    assert "cancelled" in [r["ending"] for r in sent], "and the newest of the rest is among them"
