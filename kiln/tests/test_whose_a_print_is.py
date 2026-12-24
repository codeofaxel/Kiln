"""Whose a print is: one rule, and every case of it.

It is written down as the print's row is made, and never worked out later:
the account this computer is signed in to, that nobody is, or that the person
keeps the print on this computer.  The print goes to that account and to no
other, whoever is signed in by the time it is sent.  A person who forgets it
has it forgotten everywhere it went.  A print from before the day this
computer began to write that down goes on as it did.

The table below is the rule.  Each case goes through the start step every
adapter shares, the real store and the real courier, and says what is on the
wire, to whom, and who still has it coming.  Kiln's servers alone are stood in
for.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Callable
from typing import Any

import pytest

from kiln import auto_record_hook, outcome_courier, persistence, print_keeping
from kiln.auth_session import account_code_of
from kiln.persistence import KilnDB, get_db
from kiln.plugins.learning_tools import record_print_outcome
from kiln.print_accounts import KEPT_HERE, NOT_STARTED_HERE, SIGNED_OUT
from tests import _account_bench
from tests.test_every_print_reports_its_ending import EVT, THE_ENDING, ByName, Desk, _the_locks

A, B = "a", "b"
NOBODY = "nobody"
#: A is signed in as it is picked, and B before it goes.
ON_THE_WAY = "a, then b"

FILE = "secret_bracket.gcode"
MUG = {"version_id": "v-mug", "design_id": "mug"}


class Bench:
    """One computer, two people with an account, and a print."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, folder: Any) -> None:
        self.monkeypatch = monkeypatch
        self.desk = Desk(monkeypatch, folder)
        self.account = self.desk.account
        self._library: ByName | None = None

    @property
    def library(self) -> ByName:
        """The designs ``mug`` and ``jar``, saved here."""
        if self._library is None:
            self._library = ByName(self.desk, self.monkeypatch)
        return self._library

    def sign_in(self, who: str) -> None:
        if who == NOBODY:
            self.desk.computer.sign_out()
        else:
            self.desk.computer.sign_in(who)

    def row(self) -> dict[str, Any]:
        (row,) = get_db().list_print_outcomes(include_all=True)
        return row

    def opened_by_this_version_for_the_first_time(self) -> None:
        """The store as an older Kiln leaves one, with nothing in it of whose
        a print is, then opened by this version."""
        path = get_db()._db_path
        get_db().close()
        with contextlib.closing(sqlite3.connect(path, timeout=30)) as conn:
            held = {column[1] for column in conn.execute("PRAGMA table_info(print_outcomes)").fetchall()}
            for column in held & {"account_at_start", "account_sent_to"}:
                conn.execute(f"ALTER TABLE print_outcomes DROP COLUMN {column}")
            conn.execute("DROP TABLE IF EXISTS account_forgets")
            conn.execute("DELETE FROM settings WHERE key = 'print_accounts_since'")
            conn.commit()
        self.monkeypatch.setattr(persistence, "_db", None)
        get_db()

    def courier(self, who: str) -> None:
        """What is owed is sent, with *who* signed in."""
        self.sign_in(A if who == ON_THE_WAY else who)
        with self.monkeypatch.context() as on_the_way:
            if who == ON_THE_WAY:
                for choose in ("outcomes_owed_to_account", "forget_owed"):
                    on_the_way.setattr(KilnDB, choose, self._and_then_b(getattr(KilnDB, choose)))
            outcome_courier.forget_owed(db=get_db())
            self.sign_in(A if who == ON_THE_WAY else who)
            outcome_courier.push_owed(db=get_db())

    def _and_then_b(self, choose: Callable[..., Any]) -> Callable[..., Any]:
        def _chosen(db: KilnDB, *args: Any, **how: Any) -> Any:
            chosen = choose(db, *args, **how)
            self.sign_in(B)
            return chosen

        return _chosen

    def wire(self) -> list[tuple[str, Any]]:
        """What the servers were sent since this was last asked, and as whom."""
        rows, self.account.rows = self.account.rows, []
        forgets, self.account.forgets = self.account.forgets, []
        return [(whose, row) for whose, row in rows] + [(whose, (ids, designs)) for whose, ids, designs in forgets]

    @staticmethod
    def owed() -> set[str]:
        """Who has the print's ending coming."""
        return {who for who in (A, B) if get_db().outcomes_owed_to_account(account=_code(who))}

    @staticmethod
    def owe_a_delete() -> set[str]:
        """Who has yet to forget it."""
        return {who for who in (A, B) if get_db().forget_owed(_code(who))["ids"]}


def _code(who: str) -> str:
    return account_code_of(_account_bench.token_of(who))


@pytest.fixture
def bench(monkeypatch, tmp_path) -> Bench:
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setattr(auto_record_hook, "_HOOK_STATE", auto_record_hook._HookState())
    return Bench(monkeypatch, tmp_path)


# ---------------------------------------------------------------------------
# The prints
# ---------------------------------------------------------------------------


def signed_in_any_file(bench: Bench) -> None:
    bench.sign_in(A)
    bench.desk.prints("failed", FILE)


def signed_in_a_kept_version(bench: Bench) -> None:
    bench.sign_in(A)
    bench.desk.prints("failed", FILE, on_record=EVT, **MUG)


def signed_out_any_file(bench: Bench) -> None:
    bench.desk.prints("failed", FILE)


def signed_out_a_kept_version(bench: Bench) -> None:
    bench.desk.prints("failed", FILE, on_record=EVT, **MUG)


def its_design_is_locked(bench: Bench) -> None:
    """And unlocked once it has printed."""
    bench.library.lock("mug")
    bench.sign_in(A)
    bench.desk.prints("failed", FILE, on_record=EVT, **MUG)
    bench.library.lock("mug", False)


def locked_and_known_by_its_name_alone(bench: Bench) -> None:
    """And unlocked once it has printed."""
    bench.library.lock("mug")
    bench.sign_in(A)
    bench.desk.prints("failed", FILE, by_hand=True, on_record=EVT)
    bench.library.lock("mug", False)


def print_history_is_kept_on_this_computer(bench: Bench) -> None:
    """And on the account again once it has printed."""
    bench.sign_in(A)
    bench.account.keeps_prints_on[A] = "computer"
    assert print_keeping.refresh_account_choice(fresh=True) == "computer"
    bench.desk.prints("failed", FILE, on_record=EVT, **MUG)
    bench.account.keeps_prints_on[A] = "account"
    assert print_keeping.refresh_account_choice(fresh=True) == "account"


def the_locks_cannot_be_read(bench: Bench) -> None:
    bench.library.lock("jar")
    bench.sign_in(A)
    _the_locks(bench.monkeypatch, bench.desk)
    bench.desk.prints("failed", FILE, on_record=EVT, **MUG)


def a_locked_designs_model_cannot_be_compared(bench: Bench) -> None:
    """The file is gone, and nothing kept its hash, so any print may be of it."""
    bench.library.lock("jar")
    for model in (bench.desk.folder / ".kiln" / "designs" / "jar").glob("mesh.*.stl"):
        model.unlink()
    bench.sign_in(A)
    bench.desk.prints("failed", FILE, by_hand=True, on_record=EVT)


def before_the_day_a_kept_version(bench: Bench) -> None:
    bench.sign_in(A)
    bench.desk.prints("failed", FILE, **MUG)


def before_the_day_a_start_on_record(bench: Bench) -> None:
    bench.sign_in(A)
    bench.desk.prints("failed", FILE, on_record=EVT)


def before_the_day_neither(bench: Bench) -> None:
    bench.sign_in(A)
    bench.desk.prints("failed", FILE)


def _written_down(bench: Bench, **how: Any) -> None:
    bench.sign_in(A)
    said = record_print_outcome("by-hand", "failed", printer_name="garage", file_name=FILE, **how)
    assert said["success"], said


def not_started_here_a_kept_version(bench: Bench) -> None:
    _written_down(bench, **MUG)


def not_started_here_no_version(bench: Bench) -> None:
    _written_down(bench)


BEFORE_THE_DAY = {before_the_day_a_kept_version, before_the_day_a_start_on_record, before_the_day_neither}


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------

#: By who is signed in as it is sent: whom it goes to, and who has it coming
#: afterwards.
TO_ITS_OWN = {A: (A, set()), B: (None, {A}), NOBODY: (None, {A}), ON_THE_WAY: (None, {A})}
HELD = {who: (None, {A}) for who in (A, B, NOBODY, ON_THE_WAY)}
NEVER: dict[str, tuple[str | None, set[str]]] = {who: (None, set()) for who in (A, B, NOBODY, ON_THE_WAY)}
TO_WHOEVER = {A: (A, set()), B: (B, set()), NOBODY: (None, {A, B}), ON_THE_WAY: (None, {A, B})}
#: Nobody wrote down whom it went to: each account answers for itself alone.
ASKED_OF_EACH = {A: (A, {B}), B: (B, {A}), NOBODY: (None, {A, B}), ON_THE_WAY: (None, {A, B})}

#: Each print: its ending, a later and surer word about it, and its delete.
#: The last two once the ending went out with A signed in, if it could.
TABLE = {
    signed_in_any_file: (TO_ITS_OWN, TO_ITS_OWN, TO_ITS_OWN),
    signed_in_a_kept_version: (TO_ITS_OWN, TO_ITS_OWN, TO_ITS_OWN),
    signed_out_any_file: (NEVER, NEVER, NEVER),
    signed_out_a_kept_version: (NEVER, NEVER, NEVER),
    its_design_is_locked: (NEVER, NEVER, NEVER),
    locked_and_known_by_its_name_alone: (NEVER, NEVER, NEVER),
    print_history_is_kept_on_this_computer: (NEVER, NEVER, NEVER),
    the_locks_cannot_be_read: (HELD, HELD, NEVER),
    a_locked_designs_model_cannot_be_compared: (HELD, HELD, NEVER),
    before_the_day_a_kept_version: (TO_WHOEVER, TO_WHOEVER, ASKED_OF_EACH),
    before_the_day_a_start_on_record: (TO_WHOEVER, TO_WHOEVER, ASKED_OF_EACH),
    before_the_day_neither: (NEVER, NEVER, NEVER),
    not_started_here_a_kept_version: (TO_ITS_OWN, TO_ITS_OWN, TO_ITS_OWN),
    not_started_here_no_version: (NEVER, NEVER, NEVER),
}
THE_PRINTS_ENDING, A_SURER_WORD, ITS_DELETE = "its ending", "a surer word", "its delete"
CELLS = [
    pytest.param(made, who, what, *TABLE[made][n][who], id=f"{made.__name__}-{what}-{who}")
    for made in TABLE
    for n, what in enumerate((THE_PRINTS_ENDING, A_SURER_WORD, ITS_DELETE))
    for who in (A, B, NOBODY, ON_THE_WAY)
]


def _check_the_row(sent: dict[str, Any], row: dict[str, Any], ending: str, by: str) -> None:
    """The print's own id, the word and who gave it, the version and the
    start when it has them, and for a print of no version nothing more."""
    assert sent["source_job_id"] == row["account_sync_id"]
    assert (sent["ending"], sent["determined_by"]) == (ending, by)
    assert sent.get("version_id") == row["version_id"] and sent.get("print_event_id") == row["start_event_id"]
    if not row["version_id"]:
        assert set(sent) - {"print_event_id"} <= THE_ENDING


@pytest.mark.parametrize(("made", "who", "what", "to", "coming"), CELLS)
def test_whose_it_is(bench, made, who, what, to, coming):
    made(bench)
    if what != THE_PRINTS_ENDING and made is not before_the_day_neither:
        # An older Kiln never sent a print that names neither.
        bench.courier(A)
    if made in BEFORE_THE_DAY:
        bench.opened_by_this_version_for_the_first_time()
    bench.wire()
    row = bench.row()
    ending, by = row["outcome"], row["determined_by"]
    if what == A_SURER_WORD:
        ending, by = "success", "user_reported"
        get_db().save_print_outcome({
            "job_id": row["job_id"], "printer_name": row["printer_name"], "outcome": ending, "determined_by": by,
        })
    if what == ITS_DELETE:
        bench.sign_in(A if who == ON_THE_WAY else who)
        assert record_print_outcome(row["job_id"], "failed", forget=True)["forgotten"] == 1

    bench.courier(who)

    sent = bench.wire()
    assert [whose for whose, _what in sent] == ([to] if to else [])
    if what == ITS_DELETE:
        assert [asked for _whose, asked in sent] == ([([row["account_sync_id"]], [])] if to else [])
        assert bench.owe_a_delete() == coming
        return
    for _whose, one in sent:
        _check_the_row(one, bench.row(), ending, by)
    assert bench.owed() == coming
    bench.courier(who if who != ON_THE_WAY else A)
    again = [whose for whose, _what in bench.wire()]
    held = TABLE[made][0] is HELD
    assert again == ([A] if who == ON_THE_WAY and coming and not held else []), "once"


#: What each print's row says of whose it is, from the moment it is made.
WRITTEN = {
    signed_in_any_file: _code(A),
    signed_in_a_kept_version: _code(A),
    signed_out_any_file: SIGNED_OUT,
    signed_out_a_kept_version: SIGNED_OUT,
    its_design_is_locked: KEPT_HERE,
    locked_and_known_by_its_name_alone: KEPT_HERE,
    print_history_is_kept_on_this_computer: KEPT_HERE,
    the_locks_cannot_be_read: _code(A),
    a_locked_designs_model_cannot_be_compared: _code(A),
    before_the_day_a_kept_version: None,
    before_the_day_a_start_on_record: None,
    before_the_day_neither: None,
    not_started_here_a_kept_version: NOT_STARTED_HERE + _code(A),
    not_started_here_no_version: NOT_STARTED_HERE + _code(A),
}


@pytest.mark.parametrize("made", TABLE, ids=lambda f: f.__name__)
def test_what_is_written_down_and_that_nothing_changes_it(bench, made):
    """Blank is for a print from before the day, and for nothing else."""
    made(bench)
    if made in BEFORE_THE_DAY:
        bench.opened_by_this_version_for_the_first_time()

    def written() -> str | None:
        return get_db()._conn.execute("SELECT account_at_start FROM print_outcomes").fetchone()[0]

    assert written() == WRITTEN[made]
    for who in (B, A, NOBODY, ON_THE_WAY):
        row = bench.row()
        get_db().save_print_outcome({
            "job_id": row["job_id"], "printer_name": row["printer_name"], "outcome": "success",
            "determined_by": "user_reported", "notes": f"as {who} said", "note_by": "person",
        })
        bench.courier(who)
        assert written() == WRITTEN[made]


def test_the_table_is_whole():
    assert set(TABLE) == set(WRITTEN) and len(CELLS) == len(TABLE) * 3 * 4
    assert len({SIGNED_OUT, KEPT_HERE, _code(A), _code(B)}) == 4


# ---------------------------------------------------------------------------
# What one step does not show
# ---------------------------------------------------------------------------


def _forget(bench: Bench) -> str:
    row = bench.row()
    assert record_print_outcome(row["job_id"], "failed", forget=True)["forgotten"] == 1
    return row["account_sync_id"]


def test_an_old_print_that_went_to_one_account_and_then_another_is_forgotten_by_both(bench):
    before_the_day_a_kept_version(bench)
    bench.courier(A)
    bench.opened_by_this_version_for_the_first_time()
    get_db().save_print_outcome({
        "job_id": bench.row()["job_id"], "printer_name": "garage", "outcome": "success", "determined_by": "user_reported",
    })
    bench.courier(B)
    bench.wire()
    print_id = _forget(bench)
    for who in (B, A):
        bench.courier(who)
        assert bench.wire() == [(who, ([print_id], []))]
        bench.courier(who)
        assert bench.wire() == [], "once each"


def test_a_print_asked_about_since_is_still_known_to_have_gone(bench):
    """That the person had nothing to add owes the row again, as if no
    account had taken it."""
    signed_in_any_file(bench)
    bench.courier(A)
    assert record_print_outcome(bench.row()["job_id"], "failed", ending_asked=True)["success"]
    bench.wire()
    print_id = _forget(bench)
    bench.courier(B)
    assert bench.wire() == [] and bench.owe_a_delete() == {A}
    bench.courier(A)
    assert bench.wire() == [(A, ([print_id], []))] and bench.owe_a_delete() == set()


@pytest.mark.parametrize("made", [signed_in_any_file, signed_in_a_kept_version, before_the_day_a_kept_version],
                         ids=lambda f: f.__name__)
def test_a_print_that_never_went_anywhere_is_asked_of_nobody(bench, made):
    made(bench)
    if made in BEFORE_THE_DAY:
        bench.opened_by_this_version_for_the_first_time()
    _forget(bench)
    for who in (A, B):
        bench.courier(who)
    assert bench.wire() == []


def test_an_old_print_first_sent_since_is_forgotten_where_it_went_and_nowhere_else(bench):
    before_the_day_a_kept_version(bench)
    bench.opened_by_this_version_for_the_first_time()
    bench.courier(B)
    bench.wire()
    print_id = _forget(bench)
    assert bench.owe_a_delete() == {B}
    bench.courier(B)
    assert bench.wire() == [(B, ([print_id], []))] and bench.owe_a_delete() == set()


def test_a_print_the_account_opened_itself_is_forgotten_there(bench):
    """The account keeps a print it asked for under an id it hands the start,
    so it has something to forget before this computer has sent a word."""
    bench.sign_in(A)
    bench.desk.starts(FILE, account_sync_id="c" * 32, **MUG)
    _forget(bench)
    assert bench.owe_a_delete() == {A}
    bench.courier(A)
    assert bench.wire() == [(A, (["c" * 32], []))]


def test_with_the_day_unread_no_print_from_before_it_goes_anywhere(bench):
    before_the_day_a_kept_version(bench)
    bench.opened_by_this_version_for_the_first_time()
    get_db().set_setting("print_accounts_since", "not a time")
    for who in (A, B):
        bench.courier(who)
    assert bench.wire() == []


def test_once_the_locks_can_be_read_again_it_goes_to_its_own_account(bench, monkeypatch):
    with monkeypatch.context() as unread:
        bench.monkeypatch = unread
        the_locks_cannot_be_read(bench)
        bench.courier(A)
        assert bench.wire() == []
    bench.monkeypatch = monkeypatch
    bench.courier(B)
    assert bench.wire() == []
    bench.courier(A)
    assert [whose for whose, _row in bench.wire()] == [A]


def test_a_row_that_does_not_say_whose_it_is_stays_here(bench):
    """One an older Kiln still running writes beside this one."""
    signed_in_a_kept_version(bench)
    get_db()._conn.execute("UPDATE print_outcomes SET account_at_start = NULL")
    get_db()._conn.commit()
    for who in (A, B):
        bench.courier(who)
    assert bench.wire() == [] and bench.owed() == set()


def test_a_row_an_older_kiln_still_running_sent_is_asked_of_everybody(bench):
    """It says that the row was taken, and not by whom."""
    signed_in_a_kept_version(bench)
    db, row = get_db(), bench.row()
    print_id = db.claim_account_sync_id(row["id"])
    db.mark_pushed_to_account(row["id"], db.account_push_state(row), row["failure_mode"])
    assert _forget(bench) == print_id
    assert bench.owe_a_delete() == {A, B}
