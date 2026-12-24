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
    desk.account.keeps_prints_on["mine"] = "computer"
    assert print_keeping.refresh_account_choice(fresh=True) == "computer"
    desk.prints("failed")
    assert desk.push() == []
    desk.account.keeps_prints_on["mine"] = "account"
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


class ByName:
    """A file started by its name, on a printer that cannot hand it back: its
    bytes are not known, and the designs saved here are ``mug`` and ``jar``."""

    def __init__(self, desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
        import kiln.history_vault as history_vault
        from tests.test_every_reader_sees_every_saved_design import _file_in_library, cube

        monkeypatch.setenv("HOME", str(desk.folder))
        monkeypatch.setattr(history_vault, "_kiln_home", lambda: desk.folder / ".kiln")
        monkeypatch.setattr(desk.printer, "read_print_file", lambda _name: None)
        self.desk, self.monkeypatch = desk, monkeypatch
        self.models = {name: cube(desk.folder / f"{name}.stl", at=n * 3.0) for n, name in enumerate(("mug", "jar", "loose"))}
        for name in ("mug", "jar"):
            _file_in_library(desk.folder, self.models[name], version_id=f"v-{name}", design=name)
        self.sliced("mug")
        desk.computer.sign_in("mine")

    def sliced(self, name: str, file: str = FILE) -> None:
        """Kiln slices that model, under the one file name unless told."""
        from kiln import print_lineage

        (self.desk.folder / file).write_text(f"; Kiln's own slice of the {name}\n")
        print_lineage.record_slice(str(self.models[name]), str(self.desk.folder / file))
        print_lineage.flush()

    def lock(self, name: str, locked: bool = True) -> None:
        from kiln.history_vault import HistoryVault

        vault = HistoryVault()
        vault.set_locked(name, locked)
        vault.close()

    def prints(self, **how: Any) -> None:
        self.desk.prints("failed", by_hand=True, **how)
        kept = get_db().list_print_outcomes(include_all=True)[0]
        assert (kept["version_id"], kept["design_id"], kept["lineage_id"]) == (None, None, None), "a name alone"

    def prints_one_it_can_read(self, file: str = FILE) -> dict[str, Any]:
        """The printer hands *file* back, so its bytes are known; its row."""
        printer = self.desk.printer
        self.monkeypatch.setattr(printer, "read_print_file", type(printer).read_print_file.__get__(printer))
        printer.held[file] = (self.desk.folder / file).read_bytes()
        printer.status = PrinterStatus.IDLE
        plate_state.mark_clear(printer, "test")
        printer.get_state()
        assert printer.start_print(file).success
        self.desk.ends("failed")
        self.monkeypatch.setattr(printer, "read_print_file", lambda _name: None)
        return get_db().list_print_outcomes(include_all=True)[0]

    def owed(self) -> list[dict[str, Any]]:
        """Every row any sign-in here could be owed."""
        from kiln.auth_session import account_code_on_file

        return get_db().outcomes_owed_to_account(account=account_code_on_file()) + get_db().outcomes_owed_to_account()


@pytest.fixture
def by_name(desk, monkeypatch) -> ByName:
    return ByName(desk, monkeypatch)


@pytest.mark.parametrize("signed_in", [True, False], ids=["signed in", "signed out as it started"])
@pytest.mark.parametrize("on_record", [None, EVT], ids=["no start on record", "a start on record"])
def test_a_locked_designs_file_printed_by_its_name_is_never_owed(desk, by_name, on_record, signed_in):
    """That it was locked is written on the print, so nothing about the print,
    a start the account has a record of included, reads as free to send."""
    by_name.lock("mug")
    if not signed_in:
        desk.computer.sign_out()
    by_name.prints(on_record=on_record)
    desk.computer.sign_in("mine")
    assert by_name.owed() == [] and desk.push() == []
    by_name.lock("mug", False)
    assert by_name.owed() == [] and desk.push() == [], "it was locked when it printed"


def test_a_file_known_by_its_name_goes_when_every_slice_of_that_name_was_of_an_unlocked_design(desk, by_name):
    by_name.lock("jar")
    by_name.prints()
    assert len(desk.push()) == 1


def test_a_name_two_designs_were_sliced_under_is_held_for_the_locked_one(desk, by_name):
    """The printer may hold either file."""
    by_name.lock("mug")
    by_name.sliced("jar")
    by_name.prints(on_record=EVT)
    assert by_name.owed() == [] and desk.push() == []


def test_a_design_locked_after_its_print_started_holds_it(desk, by_name):
    by_name.lock("jar")
    by_name.prints()
    by_name.lock("mug")
    assert desk.push() == []
    by_name.lock("mug", False)
    assert len(desk.push()) == 1


def test_a_model_two_designs_hold_is_held_for_the_locked_one(desk, by_name):
    """Which of the two it was printed from is not known, so its row names
    neither."""
    from tests.test_every_reader_sees_every_saved_design import _file_in_library

    _file_in_library(desk.folder, by_name.models["mug"], version_id="v-copy", design="copy")
    by_name.lock("copy")
    by_name.prints(on_record=EVT)
    assert by_name.owed() == [] and desk.push() == []


def _the_slice_records(monkeypatch, _desk) -> None:
    from kiln import print_lineage

    monkeypatch.setattr(print_lineage, "store_path", lambda: Path("/dev/null/print_lineage.json"))


def _slice_records_cut_short(monkeypatch, desk) -> None:
    from kiln import print_lineage

    cut = desk.folder / "cut_short.json"
    cut.write_text(print_lineage.store_path().read_text()[:40])
    monkeypatch.setattr(print_lineage, "store_path", lambda: cut)


def _the_monitors_list_of_slices(monkeypatch, _desk) -> None:
    from kiln import monitor_twin

    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", Path("/dev/null/slices.json"))


def _the_design_library(monkeypatch, _desk) -> None:
    from kiln import history_vault

    monkeypatch.setattr(history_vault, "_designs_root", lambda: Path("/dev/null/designs"))


def _the_design_history(monkeypatch, _desk) -> None:
    import sqlite3

    from kiln.history_vault import HistoryVault

    def _fails(self, *_a: Any) -> list[dict[str, Any]]:
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(HistoryVault, "versions_with_mesh", _fails)


def _the_locks(monkeypatch, _desk) -> None:
    import sqlite3

    from kiln.history_vault import HistoryVault

    def _fails(self) -> list[str]:
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(HistoryVault, "locked_designs", _fails)


def _the_locked_designs_folder(monkeypatch, desk) -> None:
    from kiln import held_versions

    scan = held_versions.os.scandir

    def _refused(folder: Any) -> Any:
        if Path(folder).name == "jar":
            raise PermissionError(13, "Permission denied", str(folder))
        return scan(folder)

    monkeypatch.setattr(held_versions.os, "scandir", _refused)


def _the_locked_designs_model(monkeypatch, desk) -> None:
    """Kept under a name that does not say its hash, so it has to be read."""
    from kiln import held_versions

    folder = desk.folder / ".kiln" / "designs" / "jar"
    if not (folder / "model.stl").exists():
        (filed,) = folder.glob("mesh.*.stl")
        filed.rename(folder / "model.stl")
        for recipe in folder.glob(".kiln_recipe*.json"):
            recipe.write_text(recipe.read_text().replace(filed.name, "model.stl"))
    digest = held_versions.file_sha256

    def _refused(path: Any) -> str:
        if Path(path).name == "model.stl":
            raise PermissionError(13, "Permission denied", str(path))
        return digest(path)

    monkeypatch.setattr(held_versions, "file_sha256", _refused)


def _where_the_locked_designs_model_is(monkeypatch, _desk) -> None:
    """The model is there, in a folder this computer may not look into."""
    there = Path.is_file

    def _refused(self: Path) -> bool:
        if self.parent.name == "jar" and self.name.startswith("mesh."):
            raise PermissionError(13, "Permission denied", str(self))
        return there(self)

    monkeypatch.setattr(Path, "is_file", _refused)


def _the_locked_designs_model_gone(monkeypatch, desk) -> None:
    (model,) = (desk.folder / ".kiln" / "designs" / "jar").glob("mesh.*.stl")
    elsewhere = model.rename(desk.folder / "taken_out_of_its_folder.stl")
    monkeypatch.setattr(desk, "push", _then(desk.push, lambda: elsewhere.rename(model)))


def _the_locked_designs_model_written_over(monkeypatch, desk) -> None:
    """Its record names a file outside the design's folder, which another
    model has been written to since."""
    folder = desk.folder / ".kiln" / "designs" / "jar"
    records = {recipe: recipe.read_text() for recipe in folder.glob(".kiln_recipe*.json")}
    (model,) = folder.glob("mesh.*.stl")
    (desk.folder / "work.stl").write_bytes(b"solid something else\nendsolid\n")
    for recipe, said in records.items():
        recipe.write_text(said.replace(str(model), str(desk.folder / "work.stl")))

    def _mended() -> None:
        for recipe, said in records.items():
            recipe.write_text(said)

    monkeypatch.setattr(desk, "push", _then(desk.push, _mended))


def _the_locked_designs_file(monkeypatch, desk) -> None:
    """A link that leads back to itself."""
    record = desk.folder / ".kiln" / "designs" / "jar" / ".kiln_recipe.v2.json"
    record.symlink_to(record)
    monkeypatch.setattr(desk, "push", _then(desk.push, record.unlink))


def _then(push: Any, mend: Any) -> Any:
    """The second push while it is broken is the last: it is mended after."""
    left = [2]

    def _pushed(**limit: int) -> list[dict[str, Any]]:
        sent = push(**limit)
        left[0] -= 1
        if not left[0]:
            mend()
        return sent

    return _pushed


def _anything_else_about_the_library(monkeypatch, _desk) -> None:
    from kiln import held_versions

    def _fails(*_a: Any, **_k: Any) -> list[Any]:
        raise RuntimeError("something nobody thought of")

    monkeypatch.setattr(held_versions, "in_library", _fails)


UNREAD = [
    _the_slice_records, _slice_records_cut_short, _the_monitors_list_of_slices, _the_design_library,
    _the_design_history, _the_locks,
    _the_locked_designs_folder, _the_locked_designs_model, _the_locked_designs_file, _anything_else_about_the_library,
    _where_the_locked_designs_model_is, _the_locked_designs_model_gone, _the_locked_designs_model_written_over,
]


@pytest.mark.parametrize("on_record", [None, EVT], ids=["no start on record", "a start on record"])
@pytest.mark.parametrize("unread", UNREAD, ids=lambda f: f.__name__.strip("_"))
def test_a_design_that_cannot_be_looked_up_keeps_the_ending_here_until_it_can(desk, by_name, monkeypatch, unread, on_record):
    """Something is locked here, and whether this print is of it cannot be
    read: that is not the same as knowing it is not."""
    by_name.lock("jar")
    with monkeypatch.context() as while_it_fails:
        unread(while_it_fails, desk)
        by_name.prints(on_record=on_record)
        assert desk.push() == [] and desk.push() == []
    assert len(desk.push()) == 1, "read again, and it is of a design that is not locked"


def test_the_same_holds_for_a_file_kiln_knows_whose_design_could_not_be_read(desk, by_name, monkeypatch):
    """Its bytes are a slice Kiln made of the locked design's model; as it
    started, no record could say so."""
    by_name.lock("mug")
    with monkeypatch.context() as while_it_fails:
        _the_design_library(while_it_fails, desk)
        _the_design_history(while_it_fails, desk)
        kept = by_name.prints_one_it_can_read()
        assert kept["lineage_id"] and not kept["design_id"], "the slice is known, and its design is not"
        assert desk.push() == []
    assert desk.push() == [], "and once it can be read, it is the locked design's"


def test_a_print_file_saved_as_a_locked_design_is_that_design(desk, by_name, monkeypatch):
    """Kiln did not slice it, and the design's own model is the file."""
    from tests.test_every_reader_sees_every_saved_design import _file_in_library

    (desk.folder / "from_a_friend.gcode").write_text("; sliced by somebody else\nG1 X1\n")
    _file_in_library(desk.folder, desk.folder / "from_a_friend.gcode", version_id="v-friend", design="friend")
    by_name.lock("friend")
    with monkeypatch.context() as while_it_fails:
        _the_design_library(while_it_fails, desk)
        kept = by_name.prints_one_it_can_read("from_a_friend.gcode")
        assert kept["lineage_id"] and not kept["design_id"], "the file is known, and its design is not"
    assert desk.push() == []
    by_name.prints(file="from_a_friend.gcode", on_record=EVT)
    assert [row["job_id"] for row in by_name.owed()] == [kept["job_id"]], "the second is never owed"
    assert desk.push() == []


def test_a_name_the_printer_gave_the_file_is_joined_back_to_its_slice(desk, by_name):
    """A USB printer keeps a file under a short name of its own."""
    from kiln import monitor_twin

    monitor_twin.note_sliced(str(by_name.models["mug"]), str(desk.folder / FILE))
    monitor_twin.note_uploaded(str(desk.folder / FILE), "SECRET~1.GCO")
    by_name.lock("jar")
    by_name.prints(file="SECRET~1.GCO")
    assert len(desk.push()) == 1, "a slice of a design that is not locked"
    by_name.lock("mug")
    by_name.prints(file="SECRET~1.GCO", on_record=EVT)
    assert by_name.owed() == [] and desk.push() == []


def test_the_name_a_slice_was_last_started_under_is_one_of_its_names(desk, by_name):
    from kiln import print_lineage

    data = print_lineage._load()
    print_lineage.note_print_started("PLATE_7.gcode", data["records"][-1]["id"])
    row = {"file_name": "PLATE_7.gcode"}
    by_name.lock("mug")
    assert outcome_courier.locked_here(row) is True
    print_lineage._save({**print_lineage._load(), "records": []})
    assert outcome_courier.locked_here(row) is None, "the slice it named is no longer on record"


def test_a_changed_copy_of_a_locked_design_is_of_that_design(desk, by_name):
    from kiln import made_from

    made_from.note(str(by_name.models["mug"]), str(by_name.models["loose"]), how="rescaled", same=False)
    by_name.sliced("loose", "rescaled.gcode")
    by_name.lock("jar")
    by_name.prints(file="rescaled.gcode")
    assert len(desk.push()) == 1
    by_name.lock("mug")
    by_name.prints(file="rescaled.gcode", on_record=EVT)
    assert by_name.owed() == [] and desk.push() == []


def _the_version_store(monkeypatch, _desk) -> None:
    import sqlite3

    def _fails() -> Any:
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr("kiln.history_vault._open_version_store", _fails)


@pytest.mark.parametrize("version", ["v-mug", "v-from-the-web"])
def test_a_version_whose_design_cannot_be_read_waits_too(desk, by_name, monkeypatch, version):
    """One saved here, and one no place on this computer knows."""
    by_name.lock("jar")
    with monkeypatch.context() as while_it_fails:
        (_the_design_library if version == "v-mug" else _the_version_store)(while_it_fails, desk)
        desk.prints("failed", version_id=version)
        assert desk.push() == []
    (row,) = desk.push()
    assert row["version_id"] == version


def test_a_print_is_told_to_nobody_when_whose_it_is_cannot_be_settled(desk, monkeypatch):
    def _fails(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("something nobody thought of")

    desk.computer.sign_in("mine")
    with monkeypatch.context() as as_it_starts:
        as_it_starts.setattr(outcome_courier, "locked_here", _fails)
        desk.starts(on_record=EVT)
    desk.ends("failed")
    assert len(get_db().list_print_outcomes(outcome="failed")) == 1
    assert get_db().outcomes_owed_to_account() == [] and desk.push() == []


@pytest.mark.parametrize("what", ["a slice with no model hash", "a slice older than its record", "a record since dropped",
                                  "no file name"])
def test_a_slice_that_cannot_be_told_is_in_doubt_while_something_is_locked(desk, by_name, what):
    from kiln import monitor_twin, print_lineage

    row: dict[str, Any] = {"file_name": FILE}
    data = print_lineage._load()
    if what == "a slice with no model hash":
        for record in data["records"]:
            record["model"] = {}
        print_lineage._save(data)
    elif what == "a slice older than its record":
        print_lineage._save({**data, "records": []})
        monitor_twin.note_sliced(str(by_name.models["mug"]), str(desk.folder / FILE))
    elif what == "a record since dropped":
        row["lineage_id"] = data["records"][-1]["id"]
        print_lineage._save({**data, "records": []})
    else:
        row["file_name"] = None
    assert outcome_courier.locked_here(row) is False, "nothing is locked here"
    by_name.lock("jar")
    assert outcome_courier.locked_here(row) is None


def test_a_file_kiln_never_sliced_is_no_design_of_theirs(desk, by_name):
    by_name.lock("jar")
    assert outcome_courier.locked_here({"file_name": "downloaded.gcode"}) is False


def test_a_model_no_design_here_holds_is_nobodys_secret(desk, by_name):
    by_name.sliced("loose")
    by_name.lock("jar")
    (desk.folder / ".kiln" / "designs" / "mug").rename(desk.folder / "mug_moved_away")
    by_name.prints()
    assert len(desk.push()) == 1


def test_a_record_that_cannot_be_read_counts_only_for_its_own_design(desk, by_name):
    """A damaged file in an unlocked design's folder says nothing of a locked
    one; the locked one's own leaves it in doubt."""
    by_name.sliced("loose")
    by_name.lock("jar")
    (desk.folder / ".kiln" / "designs" / "mug").rename(desk.folder / "mug_moved_away")
    other = desk.folder / ".kiln" / "designs" / "other"
    other.mkdir()
    (other / ".kiln_recipe.v1.json").write_text('{"name": "Oth')
    by_name.prints()
    assert len(desk.push()) == 1
    for recipe in (desk.folder / ".kiln" / "designs" / "jar").glob(".kiln_recipe*.json"):
        recipe.write_text('{"name": "Ja')
    by_name.prints()
    assert desk.push() == []


def _taken_into_the_history(desk: Desk) -> Path:
    """The jar's versions, which carried no id, are taken into the history,
    model and all.  The library's copy of the newest one still carries none."""
    from kiln.history_vault import HistoryVault

    folder = desk.folder / ".kiln" / "designs" / "jar"
    for recipe in folder.glob(".kiln_recipe*.json"):
        said = json.loads(recipe.read_text())
        said.pop("version_id")
        recipe.write_text(json.dumps(said))
    vault = HistoryVault()
    assert vault.sync_from_library("jar") == 1
    vault.close()
    return folder


def test_a_model_that_is_gone_is_no_doubt_when_the_history_kept_its_hash(desk, by_name):
    """A save keeps the model's hash in the history, so a file cleaned away
    since leaves nothing to guess: the locked design's prints stay, and
    everybody else's go."""
    for model in _taken_into_the_history(desk).glob("mesh.*.stl"):
        model.unlink()
    by_name.lock("jar")
    by_name.prints()
    assert len(desk.push()) == 1
    by_name.sliced("jar", "jar.gcode")
    by_name.prints(file="jar.gcode", on_record=EVT)
    assert by_name.owed() == [] and desk.push() == []


def test_a_model_that_is_there_and_cannot_be_read_is_in_doubt_whatever_the_history_kept(desk, by_name, monkeypatch):
    """What is in the file now may not be what the history knew."""
    _taken_into_the_history(desk)
    by_name.lock("jar")
    with monkeypatch.context() as while_it_fails:
        _where_the_locked_designs_model_is(while_it_fails, desk)
        by_name.prints()
        assert desk.push() == []
    assert len(desk.push()) == 1


def test_a_version_that_names_no_model_leaves_nothing_to_compare(desk, by_name):
    folder = desk.folder / ".kiln" / "designs" / "jar"
    for recipe in folder.glob(".kiln_recipe*.json"):
        said = json.loads(recipe.read_text())
        said.pop("stl_path")
        recipe.write_text(json.dumps(said))
    by_name.lock("jar")
    by_name.prints()
    assert len(desk.push()) == 1


def test_with_nothing_locked_here_no_lookup_holds_a_print(desk, by_name, monkeypatch):
    _the_design_library(monkeypatch, desk)
    _the_slice_records(monkeypatch, desk)
    by_name.prints()
    assert len(desk.push()) == 1


def test_prints_that_stay_here_hold_back_no_other(desk, by_name):
    """More of them than one push carries, and all older than the ones that
    may go."""
    by_name.lock("mug")
    for n in range(5):
        desk.prints("failed", f"mug_{n}.gcode", version_id="v-mug", design_id="mug")
    for n in range(3):
        desk.prints("failed", f"jar_{n}.gcode", version_id="v-jar", design_id="jar")
    assert [row["design_id"] for row in desk.push(limit=2)] == ["jar", "jar"]
    assert [row["design_id"] for row in desk.push(limit=2)] == ["jar"]
    assert desk.push(limit=2) == []
    by_name.lock("mug", False)
    assert len(desk.push()) == 5


def test_one_push_looks_a_file_up_once_however_often_it_printed(desk, by_name, monkeypatch):
    from kiln import print_lineage

    by_name.lock("jar")
    for _ in range(4):
        by_name.prints()
    looked, look = [], print_lineage.models_behind
    monkeypatch.setattr(print_lineage, "models_behind", lambda *a: looked.append(a) or look(*a))
    assert len(desk.push()) == 4
    assert len(looked) == 1


# ---------------------------------------------------------------------------
# One sign-in for the whole send
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("then", ["theirs", None], ids=["another account signs in", "they sign out"])
def test_a_sign_in_that_changes_before_the_send_sends_nothing_and_marks_nothing(desk, monkeypatch, then):
    desk.computer.sign_in("mine")
    desk.prints("failed")
    db = get_db()
    chosen = type(db).outcomes_owed_to_account

    def _chosen_and_then(self: Any, *args: Any, **how: Any) -> list[dict[str, Any]]:
        rows = chosen(self, *args, **how)
        desk.computer.sign_in(then) if then else desk.computer.sign_out()
        return rows

    with monkeypatch.context() as while_it_changes:
        while_it_changes.setattr(type(db), "outcomes_owed_to_account", _chosen_and_then)
        assert desk.push() == []
    desk.computer.sign_in("mine")
    outcome_courier.push_owed(db=db)
    assert desk.account.sent_as() == ["mine"] and len(desk.account.sent()) == 1, "still owed, to its own account"


def test_the_send_is_made_as_the_account_the_rows_were_chosen_for(desk, monkeypatch):
    """The sign-in changes in the last instant, once the send is under way."""
    import kiln.history_courier as history_courier

    desk.computer.sign_in("mine")
    desk.prints("failed")
    send = history_courier._request

    def _changed_as_it_goes(tool: str, method: str, path: str, *args: Any, **how: Any) -> dict[str, Any]:
        if path == _account_bench.PUSH:
            desk.computer.sign_in("theirs")
        return send(tool, method, path, *args, **how)

    monkeypatch.setattr(history_courier, "_request", _changed_as_it_goes)
    outcome_courier.push_owed(db=get_db())
    assert desk.account.sent_as() == ["mine"]


def test_where_prints_are_kept_is_asked_of_the_account_they_go_to(desk):
    """One account's answer is remembered for a minute, and is no answer for
    the next account to sign in."""
    desk.account.keeps_prints_on["theirs"] = "computer"
    desk.computer.sign_in("mine")
    desk.prints("failed", "mine.gcode")
    assert len(desk.push()) == 1
    desk.computer.sign_in("theirs")
    desk.prints("failed", "theirs.gcode")
    assert desk.push() == []


def test_where_prints_are_kept_is_not_answered_by_whoever_signs_in_meanwhile(desk, monkeypatch):
    import kiln.history_courier as history_courier
    from kiln import print_keeping

    desk.account.keeps_prints_on["mine"] = "computer"
    desk.computer.sign_in("mine")
    ask = history_courier._request

    def _changed_as_it_is_asked(tool: str, method: str, path: str, *args: Any, **how: Any) -> dict[str, Any]:
        desk.computer.sign_in("theirs")
        return ask(tool, method, path, *args, **how)

    from kiln.auth_session import resolve_api_bearer

    with monkeypatch.context() as while_it_changes:
        while_it_changes.setattr(history_courier, "_request", _changed_as_it_is_asked)
        assert print_keeping.refresh_account_choice(fresh=True, bearer=resolve_api_bearer()) == "computer"
    assert print_keeping.refresh_account_choice() == "account", "their own answer, not the last account's"
    assert desk.account.asked == ["mine", "theirs"]


def test_a_push_asks_as_the_account_it_is_for(desk, monkeypatch):
    from kiln import print_keeping

    desk.computer.sign_in("mine")
    desk.prints("failed")
    ask = print_keeping.refresh_account_choice
    desk.account.asked.clear()

    def _changed_before_it_is_asked(**how: Any) -> str | None:
        desk.computer.sign_in("theirs")
        return ask(fresh=True, **how)

    monkeypatch.setattr(print_keeping, "refresh_account_choice", _changed_before_it_is_asked)
    assert desk.push() == []
    assert desk.account.asked == ["mine"]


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
