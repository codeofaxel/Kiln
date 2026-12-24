"""A print forgotten on this computer is forgotten by the account it went to.

By that one and no other.  What an account is owed a delete of waits for it
while somebody else is signed in here, and is owed until it has answered, so
no print stays on an account because another one was asked in its place.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from kiln import auto_record_hook, outcome_courier
from kiln.persistence import KilnDB, get_db
from kiln.plugins.learning_tools import record_print_outcome
from tests.test_every_print_reports_its_ending import Desk

MUG = {"version_id": "v-mug", "design_id": "mug"}


class Forgetful(Desk):
    def row(self, file: str) -> dict[str, Any]:
        return next(r for r in get_db().list_print_outcomes(include_all=True) if r["file_name"] == file)

    def reports(self, whose: str, file: str, **how: Any) -> str:
        """One failed print of *whose*, on their account; its id there."""
        self.computer.sign_in(whose)
        self.prints("failed", file, **how)
        assert len(self.push()) == 1
        return self.row(file)["account_sync_id"]

    def forgets_450_prints(self) -> None:
        """Every print of one design, all of them on *mine*'s account."""
        self.reports("mine", "first.gcode", **MUG)
        db = get_db()
        for n in range(449):
            db._conn.execute(
                "INSERT INTO print_outcomes (job_id, printer_name, file_name, outcome, created_at, design_id, "
                "account_sync_id, account_at_start) SELECT ?, printer_name, ?, outcome, created_at, design_id, ?, "
                "account_at_start FROM print_outcomes WHERE file_name = 'first.gcode'",
                (f"job-{n}", f"{n}.gcode", f"{n:032x}"),
            )
        db._conn.commit()
        assert self.forget_every_print_of("mug") == 450

    def forget(self, file: str) -> None:
        said = record_print_outcome(self.row(file)["job_id"], "failed", forget=True)
        assert said["forgotten"] == 1, said

    def forget_every_print_of(self, design_id: str) -> int:
        return record_print_outcome("all", "failed", design_id=design_id, forget=True)["forgotten"]

    def asked(self) -> list[tuple[str, list[str], list[str]]]:
        """What the servers are asked to forget when the courier runs now."""
        outcome_courier.forget_owed(db=get_db())
        asked, self.account.forgets = self.account.forgets, []
        return asked


@pytest.fixture
def desk(monkeypatch, tmp_path) -> Forgetful:
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setattr(auto_record_hook, "_HOOK_STATE", auto_record_hook._HookState())
    return Forgetful(monkeypatch, tmp_path)


def test_each_account_is_asked_to_forget_its_own_and_no_others(desk):
    mine = desk.reports("mine", "mine.gcode")
    theirs = desk.reports("theirs", "theirs.gcode")
    desk.forget("mine.gcode")
    desk.forget("theirs.gcode")
    assert desk.asked() == [("theirs", [theirs], [])]
    assert desk.asked() == [], "it has answered"
    desk.computer.sign_in("mine")
    assert desk.asked() == [("mine", [mine], [])], "it waited for its own account"
    assert desk.asked() == []


def test_every_print_of_a_design_is_asked_of_the_account_signed_in_as_it_was_asked(desk):
    """The account may hold prints of it made elsewhere: whoever asks can
    speak for their own, and for nobody else's."""
    mine = desk.reports("mine", "mine.gcode", **MUG)
    theirs = desk.reports("theirs", "theirs.gcode", **MUG)
    assert desk.forget_every_print_of("mug") == 2
    assert desk.asked() == [("theirs", [theirs], ["mug"])]
    desk.computer.sign_in("mine")
    assert desk.asked() == [("mine", [mine], [])]


def test_prints_forgotten_while_signed_out_wait_for_their_own_account(desk):
    mine = desk.reports("mine", "mine.gcode", **MUG)
    desk.computer.sign_out()
    assert desk.forget_every_print_of("mug") == 1
    assert desk.asked() == []
    desk.computer.sign_in("theirs")
    assert desk.asked() == []
    desk.computer.sign_in("mine")
    assert desk.asked() == [("mine", [mine], [])]


@pytest.mark.parametrize("written", [None, KilnDB.TOLD_TO_NOBODY], ids=["none written down", "told to nobody"])
def test_a_print_whose_account_is_not_known_is_asked_of_each_once(desk, written):
    """Its id is random and says nothing to an account that does not have the
    print, so asking every one leaves it with none."""
    mine = desk.reports("mine", "mine.gcode")
    get_db()._conn.execute("UPDATE print_outcomes SET account_at_start = ?", (written,))
    get_db()._conn.commit()
    desk.computer.sign_in("theirs")
    desk.forget("mine.gcode")
    assert desk.asked() == [("theirs", [mine], [])]
    assert desk.asked() == []
    desk.computer.sign_in("mine")
    assert desk.asked() == [("mine", [mine], [])]
    desk.computer.sign_in("theirs")
    assert desk.asked() == []


def _a_surer_word(desk: Forgetful, job_id: str) -> None:
    get_db().save_print_outcome({
        "job_id": job_id, "printer_name": "garage", "outcome": "success", "determined_by": "user_reported",
    })


def _asked_and_nothing_to_add(desk: Forgetful, job_id: str) -> None:
    """Which owes the row to the account again, as if it had taken nothing."""
    assert record_print_outcome(job_id, "failed", ending_asked=True)["success"]
    (still,) = get_db()._conn.execute(
        "SELECT account_pushed_state FROM print_outcomes WHERE job_id = ?", (job_id,)).fetchone()
    assert still is None


@pytest.mark.parametrize("since", [_a_surer_word, _asked_and_nothing_to_add], ids=["a surer word", "asked, nothing to add"])
def test_a_print_sent_before_its_account_was_written_down_is_never_taken_for_the_next_ones(desk, since):
    """It went to one account, and a later word about it goes to another: a
    delete has to reach both, so neither answers for the other."""
    mine = desk.reports("mine", "mine.gcode", **MUG)
    get_db()._conn.execute("UPDATE print_outcomes SET account_at_start = NULL")
    get_db()._conn.commit()
    desk.computer.sign_in("theirs")
    since(desk, desk.row("mine.gcode")["job_id"])
    assert [row["source_job_id"] for row in desk.push()] == [mine]
    desk.forget("mine.gcode")
    assert desk.asked() == [("theirs", [mine], [])]
    desk.computer.sign_in("mine")
    assert desk.asked() == [("mine", [mine], [])], "the account it went to first"
    assert desk.asked() == []


def test_a_print_is_given_its_account_with_its_id_and_never_after(desk):
    db = get_db()
    files = ("new.gcode", "sent_before.gcode", "taken_before.gcode")
    for file in files:
        desk.prints("failed", file, **MUG)
    row_of = {file: desk.row(file)["id"] for file in files}
    db._conn.execute("UPDATE print_outcomes SET account_sync_id = ? WHERE id = ?", ("b" * 32, row_of["sent_before.gcode"]))
    db._conn.execute("UPDATE print_outcomes SET account_pushed_state = 'failed|observed' WHERE id = ?", (row_of["taken_before.gcode"],))
    db._conn.commit()

    def kept(file: str) -> tuple[str | None, str | None]:
        return tuple(db._conn.execute(
            "SELECT account_sync_id, account_at_start FROM print_outcomes WHERE id = ?", (row_of[file],)).fetchone())

    given = db.claim_account_sync_id(row_of["new.gcode"], "a-code")
    assert kept("new.gcode") == (given, "a-code")
    assert db.claim_account_sync_id(row_of["new.gcode"], "another") == given
    assert kept("new.gcode") == (given, "a-code")
    assert db.claim_account_sync_id(row_of["sent_before.gcode"], "a-code") == "b" * 32
    assert kept("sent_before.gcode") == ("b" * 32, None), "whom it went to is not on record"
    assert db.claim_account_sync_id(row_of["taken_before.gcode"], "a-code") == kept("taken_before.gcode")[0]
    assert kept("taken_before.gcode")[1] is None


def test_an_id_made_as_a_print_starts_carries_its_account_too(desk):
    """What a print will owe the person is asked for as it starts, and that
    makes the id it goes by."""
    from kiln import after_print_question

    desk.starts("mine.gcode", **MUG)
    desk.computer.sign_in("mine")
    after_print_question.ask_now(desk.row("mine.gcode")["id"], "v-mug", db=get_db())
    desk.ends("failed")
    desk.computer.sign_in("theirs")
    assert desk.push() == []
    desk.computer.sign_in("mine")
    assert len(desk.push()) == 1


def test_more_than_the_servers_take_in_one_call_go_in_several(desk):
    desk.forgets_450_prints()
    calls = desk.asked()
    assert [(whose, len(ids), designs) for whose, ids, designs in calls] == [
        ("mine", 200, ["mug"]), ("mine", 200, []), ("mine", 50, []),
    ]
    assert len({i for _whose, ids, _designs in calls for i in ids}) == 450
    assert desk.asked() == []


def test_all_of_it_together_waits_no_longer_than_it_was_given(desk, monkeypatch):
    """A process on its way out waits for this, however many calls it takes."""
    import time

    import kiln.history_courier as history_courier

    desk.forgets_450_prints()
    ask = history_courier._request

    def _slowly(*args: Any, **how: Any) -> dict[str, Any]:
        time.sleep(0.2)
        return ask(*args, **how)

    monkeypatch.setattr(history_courier, "_request", _slowly)
    outcome_courier.forget_owed(db=get_db(), wait=0.1)
    assert len(desk.account.forgets) == 1
    outcome_courier.forget_owed(db=get_db())
    assert sum(len(ids) for _whose, ids, _designs in desk.account.forgets) == 450, "the rest went with the next"


@pytest.mark.parametrize("then", ["theirs", None], ids=["another account signs in", "they sign out"])
def test_a_sign_in_that_changes_on_the_way_asks_nothing_and_clears_nothing(desk, monkeypatch, then):
    mine = desk.reports("mine", "mine.gcode")
    desk.forget("mine.gcode")
    chosen = KilnDB.forget_owed

    def _chosen_and_then(self: Any, *args: Any, **how: Any) -> Any:
        owed = chosen(self, *args, **how)
        desk.computer.sign_in(then) if then else desk.computer.sign_out()
        return owed

    with monkeypatch.context() as while_it_changes:
        while_it_changes.setattr(KilnDB, "forget_owed", _chosen_and_then)
        assert desk.asked() == []
    desk.computer.sign_in("mine")
    assert desk.asked() == [("mine", [mine], [])]


def test_it_is_asked_as_the_account_that_owes_it(desk, monkeypatch):
    """The sign-in changes in the last instant, once the call is under way."""
    import kiln.history_courier as history_courier

    mine = desk.reports("mine", "mine.gcode")
    desk.forget("mine.gcode")
    ask = history_courier._request

    def _changed_as_it_goes(*args: Any, **how: Any) -> dict[str, Any]:
        desk.computer.sign_in("theirs")
        return ask(*args, **how)

    monkeypatch.setattr(history_courier, "_request", _changed_as_it_goes)
    assert desk.asked() == [("mine", [mine], [])]


def test_an_account_that_could_not_be_reached_is_asked_again(desk):
    mine = desk.reports("mine", "mine.gcode")
    desk.forget("mine.gcode")
    desk.account.answers_forgets = False
    assert desk.asked() == []
    desk.account.answers_forgets = True
    assert desk.asked() == [("mine", [mine], [])]


def test_a_delete_this_computer_cannot_clear_is_not_asked_without_end(desk, monkeypatch):
    desk.reports("mine", "mine.gcode")
    desk.forget("mine.gcode")
    monkeypatch.setattr(KilnDB, "forget_taken", lambda *_a: None)
    assert 1 <= len(desk.asked()) <= 20


def test_a_print_started_signed_out_is_the_accounts_it_first_went_to(desk):
    """From then on: a surer word about it, and its delete, go nowhere else."""
    desk.starts("mine.gcode", **MUG)
    desk.computer.sign_in("mine")
    desk.ends("failed")
    assert len(desk.push()) == 1
    row = desk.row("mine.gcode")
    get_db().save_print_outcome({
        "job_id": row["job_id"], "printer_name": row["printer_name"], "outcome": "success",
        "determined_by": "user_reported",
    })
    desk.computer.sign_in("theirs")
    assert desk.push() == []
    desk.forget("mine.gcode")
    assert desk.asked() == []
    desk.computer.sign_in("mine")
    assert desk.asked() == [("mine", [row["account_sync_id"]], [])]


def test_deletes_owed_before_each_was_kept_with_its_account(desk):
    """Whose they are is not on record.  A print is asked of every account
    that signs in; every print of a design is asked of none, since another
    account's design may go by the same name."""
    db = get_db()
    db.set_setting(KilnDB.FORGET_OWED_SETTING, json.dumps({"ids": ["a" * 32], "designs": ["mug"]}))
    KilnDB(db_path=db._db_path).close()
    assert not db.get_setting(KilnDB.FORGET_OWED_SETTING)
    for whose in ("theirs", "mine"):
        desk.computer.sign_in(whose)
        assert desk.asked() == [(whose, ["a" * 32], [])]
        assert desk.asked() == []
