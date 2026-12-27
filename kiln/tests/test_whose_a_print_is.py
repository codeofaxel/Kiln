"""Whose a print is: one rule, and every case of it.

It is written down as the print's row is made, and never worked out later:
the account this computer is signed in to, that nobody is, or that the person
keeps the print on this computer.  The print goes to that account and to no
other, whoever is signed in by the time it is sent.  A person who forgets it
has it forgotten everywhere it went.  A print from before the day this
computer began to write that down goes to the one account it has gone to, or
to the first it goes to, and stays here when nobody wrote down where it went.

The table below is the rule.  Each case goes through the start step every
adapter shares, the real store and the real courier, and says what is on the
wire, to whom, and who still has it coming.  Kiln's servers alone are stood in
for: they keep what they are sent, so each case can ask who holds it in the
end.  And whatever leaves is held against the row as it leaves
(:meth:`Bench._check`): the row names the account it goes to, and says that it
went there.
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from collections.abc import Callable
from typing import Any

import pytest

from kiln import after_print_question, auto_record_hook, outcome_courier, persistence, print_keeping, spool_usage
from kiln.auth_session import account_code_of
from kiln.persistence import KilnDB, get_db
from kiln.plugins.learning_tools import record_print_outcome
from kiln.print_accounts import KEPT_HERE, NOT_STARTED_HERE, SIGNED_OUT, SOMEWHERE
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
        self.account.as_it_arrives.append(self._check)
        #: What left that should not have.
        self.wrong: list[str] = []
        self._library: ByName | None = None
        # What a start asks on a thread of its own, it asks here at once.
        monkeypatch.setattr(after_print_question, "ask_at_start", self._asks_at_its_start)

    @staticmethod
    def _asks_at_its_start(row_id: Any, version_id: Any, material: Any = None, *, db: Any = None) -> None:
        if version_id:
            after_print_question.ask_now(row_id, version_id, material, db=db)

    def _check(self, path: str, whose: str, what: Any) -> None:
        """What goes to an account is of a print whose row names that account:
        the one written as it was made or, on an older row, the only one it
        ever went to.  A print forgotten on its way is owed a delete there."""
        code, conn = _code(whose), get_db()._conn
        if path == _account_bench.QUESTION:
            (written,) = conn.execute("SELECT account_at_start FROM print_outcomes ORDER BY id DESC").fetchone()
            if written != code:
                self.wrong.append(f"a question about a print that is {written}'s, as {whose}")
        for one in what["rows"] if path == _account_bench.PUSH else ():
            print_id = one["source_job_id"]
            row = conn.execute(
                "SELECT account_at_start, account_sent_to FROM print_outcomes WHERE account_sync_id = ?", (print_id,),
            ).fetchone()
            if row is None:
                if print_id not in get_db().forget_owed(code)["ids"]:
                    self.wrong.append(f"a forgotten print to {whose}, with no delete owed there")
                continue
            written, went = row
            if written not in (code, NOT_STARTED_HERE + code) and (written, went) != (None, code):
                self.wrong.append(f"a print that is {written}'s and went to {went}, to {whose}")
            if code not in (went or "").split():
                self.wrong.append(f"a print to {whose} that its row does not say goes there")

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

    def says(self) -> tuple[str | None, str | None]:
        """Whose the print's row says it is, and where it says it went."""
        return tuple(get_db()._conn.execute("SELECT account_at_start, account_sent_to FROM print_outcomes").fetchone())

    def updated(self, *, knew_whose: bool = False) -> None:
        """The store as an older Kiln leaves one, opened by this version.  It
        says nowhere where a print was sent and, unless *knew_whose*, nothing
        of whose any print is."""
        path = get_db()._db_path
        assert spool_usage.settle()  # the older Kiln ended, which waits for what a start still writes
        get_db().close()
        with contextlib.closing(sqlite3.connect(path, timeout=30)) as conn:
            held = {column[1] for column in conn.execute("PRAGMA table_info(print_outcomes)").fetchall()}
            for column in held & ({"account_sent_to"} if knew_whose else {"account_at_start", "account_sent_to"}):
                conn.execute(f"ALTER TABLE print_outcomes DROP COLUMN {column}")
            conn.execute("DROP TABLE IF EXISTS account_forgets")
            conn.execute("DELETE FROM settings WHERE key = 'print_accounts_since'")
            conn.commit()
        self.monkeypatch.setattr(persistence, "_db", None)
        get_db()

    def another_kiln(self) -> KilnDB:
        """Another Kiln program on this computer, on the same store."""
        return KilnDB(db_path=get_db()._db_path)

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

    def everybody_signs_in(self) -> None:
        for who in (B, A, B):
            self.courier(who)

    def wire(self) -> list[tuple[str, Any]]:
        """What the servers were sent since this was last asked, and as whom."""
        rows, self.account.rows = self.account.rows, []
        forgets, self.account.forgets = self.account.forgets, []
        return [(whose, row) for whose, row in rows] + [(whose, (ids, designs)) for whose, ids, designs in forgets]

    def holders(self) -> set[str]:
        """Whose accounts hold a print."""
        return {who for who, prints in self.account.holds.items() if prints}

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
def bench(monkeypatch, tmp_path):
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setattr(auto_record_hook, "_HOOK_STATE", auto_record_hook._HookState())
    bench = Bench(monkeypatch, tmp_path)
    yield bench
    assert bench.wrong == []


def _say(ending: str = "success", *, db: KilnDB | None = None, **how: Any) -> None:
    """The person says how the print came out, whoever is signed in."""
    db = db or get_db()
    (row,) = db.list_print_outcomes(include_all=True)
    db.save_print_outcome({
        "job_id": row["job_id"], "printer_name": row["printer_name"], "outcome": ending,
        "determined_by": "user_reported", **how,
    })


def _forget(bench: Bench) -> str | None:
    """The person forgets the print; the id it had."""
    row = bench.row()
    assert record_print_outcome(row["job_id"], "failed", forget=True)["forgotten"] == 1
    return row["account_sync_id"]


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


def old_and_sent_a_kept_version(bench: Bench) -> None:
    signed_in_a_kept_version(bench)
    bench.courier(A)
    bench.updated()


def old_and_sent_a_start_on_record(bench: Bench) -> None:
    bench.sign_in(A)
    bench.desk.prints("failed", FILE, on_record=EVT)
    bench.courier(A)
    bench.updated()


def old_and_nothing_says_it_was_sent(bench: Bench) -> None:
    """It has an id, and may have gone up without an answer."""
    signed_in_a_kept_version(bench)
    bench.updated()


def old_still_running_and_has_an_id(bench: Bench) -> None:
    """The one a start gives a kept version, made on this computer."""
    bench.sign_in(A)
    bench.desk.starts(FILE, on_record=EVT, **MUG)
    assert bench.row()["account_sync_id"]
    bench.updated()
    bench.desk.ends("failed")


def old_still_running_and_the_account_has_it(bench: Bench) -> None:
    """The account handed the start its id, and keeps the print under it.
    The row looks the same."""
    handed = "c" * 32
    bench.sign_in(A)
    bench.desk.starts(FILE, account_sync_id=handed, **MUG)
    bench.account.holds[A] = {handed: None}
    bench.updated()
    bench.desk.ends("failed")


def old_still_running_and_has_none(bench: Bench) -> None:
    bench.sign_in(A)
    bench.desk.starts(FILE, on_record=EVT)
    assert bench.row()["account_sync_id"] is None
    bench.updated()
    bench.desk.ends("failed")


def old_and_never_given_an_id(bench: Bench) -> None:
    signed_out_a_kept_version(bench)
    bench.updated()


def old_and_names_neither(bench: Bench) -> None:
    signed_in_any_file(bench)
    bench.updated()


def sent_and_whose_it_is_known_but_not_where_it_went(bench: Bench) -> None:
    signed_in_a_kept_version(bench)
    bench.courier(A)
    bench.updated(knew_whose=True)


def nobodys_and_yet_it_was_sent(bench: Bench) -> None:
    """By a Kiln that did not look at whose it is."""
    signed_out_a_kept_version(bench)
    db, row = get_db(), bench.row()
    db.claim_account_sync_id(row["id"])
    db.mark_pushed_to_account(row["id"], db.account_push_state(row), row["failure_mode"])
    bench.updated(knew_whose=True)


def _written_down(bench: Bench, **how: Any) -> None:
    bench.sign_in(A)
    said = record_print_outcome("by-hand", "failed", printer_name="garage", file_name=FILE, **how)
    assert said["success"], said


def not_started_here_a_kept_version(bench: Bench) -> None:
    _written_down(bench, **MUG)


def not_started_here_no_version(bench: Bench) -> None:
    _written_down(bench)


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------

#: By who is signed in as it is sent: whom it goes to, and who has it coming
#: afterwards.
TO_ITS_OWN = {A: (A, set()), B: (None, {A}), NOBODY: (None, {A}), ON_THE_WAY: (None, {A})}
HELD = {who: (None, {A}) for who in (A, B, NOBODY, ON_THE_WAY)}
NEVER: dict[str, tuple[str | None, set[str]]] = {who: (None, set()) for who in (A, B, NOBODY, ON_THE_WAY)}
#: It never went anywhere, so the first account it goes to is the only one.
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
    old_and_sent_a_kept_version: (NEVER, NEVER, ASKED_OF_EACH),
    old_and_sent_a_start_on_record: (NEVER, NEVER, ASKED_OF_EACH),
    old_and_nothing_says_it_was_sent: (NEVER, NEVER, ASKED_OF_EACH),
    old_still_running_and_has_an_id: (NEVER, NEVER, ASKED_OF_EACH),
    old_still_running_and_the_account_has_it: (NEVER, NEVER, ASKED_OF_EACH),
    old_still_running_and_has_none: (TO_WHOEVER, TO_ITS_OWN, TO_ITS_OWN),
    old_and_never_given_an_id: (TO_WHOEVER, TO_ITS_OWN, TO_ITS_OWN),
    old_and_names_neither: (NEVER, NEVER, NEVER),
    sent_and_whose_it_is_known_but_not_where_it_went: (NEVER, TO_ITS_OWN, TO_ITS_OWN),
    nobodys_and_yet_it_was_sent: (NEVER, NEVER, ASKED_OF_EACH),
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
    if what != THE_PRINTS_ENDING:
        bench.courier(A)
    bench.wire()
    row = bench.row()
    ending, by = row["outcome"], row["determined_by"]
    if what == A_SURER_WORD:
        ending, by = "success", "user_reported"
        _say(ending)
    if what == ITS_DELETE:
        bench.sign_in(A if who == ON_THE_WAY else who)
        _forget(bench)

    bench.courier(who)

    sent = bench.wire()
    assert [whose for whose, _what in sent] == ([to] if to else [])
    if what == ITS_DELETE:
        assert [asked for _whose, asked in sent] == ([([row["account_sync_id"]], [])] if to else [])
        assert bench.owe_a_delete() == coming
        bench.everybody_signs_in()
        assert bench.holders() == set() == bench.owe_a_delete(), "nobody holds it in the end"
        return
    for _whose, one in sent:
        _check_the_row(one, bench.row(), ending, by)
    assert bench.owed() == coming
    bench.courier(who if who != ON_THE_WAY else A)
    again = [whose for whose, _what in bench.wire()]
    held = TABLE[made][0] is HELD
    assert again == ([A] if who == ON_THE_WAY and coming and not held else []), "once"


#: What each print's row says from the moment this version has it: whose it
#: is, and where it went.
WRITTEN = {
    signed_in_any_file: (_code(A), None),
    signed_in_a_kept_version: (_code(A), None),
    signed_out_any_file: (SIGNED_OUT, None),
    signed_out_a_kept_version: (SIGNED_OUT, None),
    its_design_is_locked: (KEPT_HERE, None),
    locked_and_known_by_its_name_alone: (KEPT_HERE, None),
    print_history_is_kept_on_this_computer: (KEPT_HERE, None),
    the_locks_cannot_be_read: (_code(A), None),
    a_locked_designs_model_cannot_be_compared: (_code(A), None),
    old_and_sent_a_kept_version: (None, SOMEWHERE),
    old_and_sent_a_start_on_record: (None, SOMEWHERE),
    old_and_nothing_says_it_was_sent: (None, SOMEWHERE),
    old_still_running_and_has_an_id: (None, SOMEWHERE),
    old_still_running_and_the_account_has_it: (None, SOMEWHERE),
    old_still_running_and_has_none: (None, None),
    old_and_never_given_an_id: (None, None),
    old_and_names_neither: (None, None),
    sent_and_whose_it_is_known_but_not_where_it_went: (_code(A), _code(A)),
    nobodys_and_yet_it_was_sent: (SIGNED_OUT, SOMEWHERE),
    not_started_here_a_kept_version: (NOT_STARTED_HERE + _code(A), None),
    not_started_here_no_version: (NOT_STARTED_HERE + _code(A), None),
}


@pytest.mark.parametrize("made", TABLE, ids=lambda f: f.__name__)
def test_what_is_written_down_and_that_nothing_changes_it(bench, made):
    """Blank is for a print from before the day, and for nothing else.  And
    whatever is said of it, by whoever is signed in, it goes to one account
    at the most."""
    made(bench)
    whose, went = WRITTEN[made]
    assert bench.says() == (whose, went)
    for who in (B, A, NOBODY, ON_THE_WAY):
        _say(notes=f"as {who} said", note_by="person")
        bench.courier(who)
        assert bench.says()[0] == whose
        assert len((bench.says()[1] or "").split()) <= 1
    assert len({as_whom for as_whom, _row in bench.wire()}) <= 1


def test_the_table_is_whole():
    assert set(TABLE) == set(WRITTEN) and len(CELLS) == len(TABLE) * 3 * 4
    assert len({SIGNED_OUT, KEPT_HERE, SOMEWHERE, _code(A), _code(B)}) == 5


# ---------------------------------------------------------------------------
# The question asked as a print starts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("made", TABLE, ids=lambda f: f.__name__)
def test_what_a_start_asks_is_asked_for_its_own_account_alone(bench, made):
    """It names the version.  Not asked when nobody is signed in, when the
    person keeps the print here, or while its design may be locked."""
    made(bench)
    asks = made in {
        signed_in_a_kept_version, old_and_sent_a_kept_version, old_and_nothing_says_it_was_sent,
        old_still_running_and_has_an_id, old_still_running_and_the_account_has_it,
        sent_and_whose_it_is_known_but_not_where_it_went,
    }
    assert bench.account.questions == ([(A, "v-mug")] if asks else [])


def test_a_start_asks_nothing_for_somebody_who_signs_in_after_it(bench):
    bench.sign_in(NOBODY)
    bench.desk.starts(FILE, **MUG)
    row = bench.row()
    for who in (A, B):
        bench.sign_in(who)
        after_print_question.ask_now(row["id"], "v-mug")
    assert bench.account.questions == [] and bench.row()["account_sync_id"] is None


def test_what_somebody_signed_out_is_told_is_what_happens_once_they_sign_in(bench):
    """The prints they make from then on are on the account, and the one they
    were told it about is not."""
    said = record_print_outcome("by-hand", "success", printer_name="garage", file_name=FILE, **MUG)
    assert "each print you make from then on of a design you keep in Kiln shows on" in said["signin_offer"]["message"]
    bench.courier(A)
    assert bench.wire() == []
    bench.desk.prints("failed", "next.gcode", **MUG)
    bench.courier(A)
    assert [(whose, sent["ending"]) for whose, sent in bench.wire()] == [(A, "failed")]


# ---------------------------------------------------------------------------
# What a person takes back
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("made", [signed_in_any_file, old_and_never_given_an_id], ids=lambda f: f.__name__)
def test_a_print_that_never_went_anywhere_is_asked_of_nobody(bench, made):
    made(bench)
    assert _forget(bench) is None
    bench.everybody_signs_in()
    assert bench.wire() == []


def test_a_print_with_an_id_and_no_word_of_where_it_went_is_asked_of_everybody(bench):
    """An older Kiln still running beside this one may have sent it."""
    signed_in_a_kept_version(bench)
    print_id = _forget(bench)
    assert print_id and bench.owe_a_delete() == {A, B}
    bench.everybody_signs_in()
    assert bench.wire() == [(B, ([print_id], [])), (A, ([print_id], []))], "once each"


@pytest.mark.parametrize("ended", [False, True], ids=["still running", "ended, and somebody else signed in"])
def test_an_old_print_the_account_has_is_forgotten_there_whoever_has_signed_in_since(bench, ended):
    old_still_running_and_the_account_has_it(bench)
    if not ended:
        get_db()._conn.execute("UPDATE print_outcomes SET outcome = 'pending', failure_mode = NULL")
        get_db()._conn.commit()
    bench.courier(B)
    assert bench.wire() == [] and bench.holders() == {A}
    _forget(bench)
    bench.everybody_signs_in()
    assert bench.holders() == set()


def test_a_print_an_older_kiln_beside_this_one_sent_is_asked_of_everybody(bench):
    """Its row says that it was taken, and not by whom."""
    signed_in_a_kept_version(bench)
    db, row = get_db(), bench.row()
    db.claim_account_sync_id(row["id"])
    db.mark_pushed_to_account(row["id"], db.account_push_state(row), row["failure_mode"])
    _forget(bench)
    assert bench.owe_a_delete() == {A, B}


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


def test_an_old_print_first_sent_since_is_forgotten_where_it_went_and_nowhere_else(bench):
    old_and_never_given_an_id(bench)
    bench.courier(B)
    bench.wire()
    print_id = _forget(bench)
    assert bench.owe_a_delete() == {B}
    bench.everybody_signs_in()
    assert bench.wire() == [(B, ([print_id], []))] and bench.holders() == set()


def test_a_print_the_account_opened_itself_is_forgotten_there(bench):
    """The account keeps a print it asked for under an id it hands the start,
    so it has something to forget before this computer has sent a word."""
    bench.sign_in(A)
    bench.desk.starts(FILE, account_sync_id="c" * 32, **MUG)
    _forget(bench)
    assert bench.owe_a_delete() == {A}
    bench.courier(A)
    assert bench.wire() == [(A, (["c" * 32], []))]


# ---------------------------------------------------------------------------
# A print forgotten while it is being sent
# ---------------------------------------------------------------------------


def _by_this_kiln(bench: Bench, job_id: str) -> None:
    assert get_db().forget_prints(job_id=job_id) == 1


def _by_another(bench: Bench, job_id: str) -> None:
    other = bench.another_kiln()
    assert other.forget_prints(job_id=job_id) == 1
    other.close()


def _by_another_that_asks_at_once(bench: Bench, job_id: str) -> None:
    """The account is asked before the print has reached it."""
    other = bench.another_kiln()
    assert other.forget_prints(job_id=job_id) == 1
    outcome_courier.forget_owed(db=other)
    other.close()


FORGOTTEN_BY = pytest.mark.parametrize(
    "forgets", [_by_this_kiln, _by_another, _by_another_that_asks_at_once], ids=lambda f: f.__name__.strip("_"),
)
SENT = pytest.mark.parametrize(
    "made", [signed_in_any_file, signed_in_a_kept_version, old_and_never_given_an_id], ids=lambda f: f.__name__,
)


@SENT
@FORGOTTEN_BY
def test_a_print_forgotten_before_it_leaves_does_not_leave(bench, made, forgets):
    """It is picked, and then forgotten."""
    made(bench)
    job_id, choose = bench.row()["job_id"], outcome_courier._rows_that_may_go

    def _chosen_and_then(*args: Any) -> Any:
        chosen = choose(*args)
        assert len(chosen[0]) == 1
        forgets(bench, job_id)
        return chosen

    with bench.monkeypatch.context() as as_it_is_picked:
        as_it_is_picked.setattr(outcome_courier, "_rows_that_may_go", _chosen_and_then)
        bench.sign_in(A)
        outcome_courier.push_owed(db=get_db())
    assert bench.account.rows == []
    bench.everybody_signs_in()
    assert bench.account.rows == [] and bench.holders() == set()


@SENT
@FORGOTTEN_BY
@pytest.mark.parametrize("when", ["as_it_arrives", "once_it_is_done"])
def test_a_print_forgotten_on_its_way_is_forgotten_there(bench, made, forgets, when):
    """It has left, and is forgotten before the servers have it or before
    their answer is here."""
    made(bench)
    job_id = bench.row()["job_id"]
    told = getattr(bench.account, when)

    def _forgotten(path: str, _whose: str, _what: Any) -> None:
        if path == _account_bench.PUSH:
            told.remove(_forgotten)
            forgets(bench, job_id)

    told.append(_forgotten)
    bench.courier(A)
    assert _forgotten not in told and get_db().list_print_outcomes(include_all=True) == []
    assert bench.owe_a_delete() == {A}
    bench.everybody_signs_in()
    assert bench.holders() == set() == bench.owe_a_delete()


@pytest.mark.parametrize("answer", ["lost", "refused"])
def test_a_print_forgotten_on_its_way_is_owed_a_delete_whatever_came_of_the_send(bench, answer):
    signed_in_any_file(bench)
    job_id = bench.row()["job_id"]

    def _forgotten(path: str, _whose: str, _what: Any) -> None:
        if path != _account_bench.PUSH:
            return
        bench.account.once_it_is_done.remove(_forgotten)
        _by_another_that_asks_at_once(bench, job_id)
        bench.account.holds[A] = {_what["rows"][0]["source_job_id"]: None}  # it lands after all
        if answer == "lost":
            raise TimeoutError("no answer came")

    bench.account.takes = lambda _row: answer != "refused"
    bench.account.once_it_is_done.append(_forgotten)
    bench.courier(A)
    assert bench.owe_a_delete() == {A}
    bench.everybody_signs_in()
    assert bench.holders() == set()


@SENT
def test_a_delete_owed_again_while_the_first_is_answered_still_goes(bench, made):
    """Another Kiln has sent the print, and it lands once the account has
    been asked to forget it: that Kiln owes the delete again before the
    answer to the first is back."""
    made(bench)
    job_id, other = bench.row()["job_id"], bench.another_kiln()
    left, lands = threading.Event(), threading.Event()
    sends = threading.Thread(target=outcome_courier.push_owed, kwargs={"db": other})

    def _on_its_way(path: str, _whose: str, _what: Any) -> None:
        if path == _account_bench.PUSH:
            left.set()
            assert lands.wait(20)

    def _landed_before_the_answer(path: str, _whose: str, _what: Any) -> None:
        if path == _account_bench.FORGET and not lands.is_set():
            lands.set()
            sends.join(20)

    bench.account.as_it_arrives.append(_on_its_way)
    bench.account.once_it_is_done.append(_landed_before_the_answer)
    bench.sign_in(A)
    sends.start()
    assert left.wait(20)
    assert get_db().forget_prints(job_id=job_id) == 1
    outcome_courier.forget_owed(db=get_db())
    assert lands.is_set() and not sends.is_alive()
    other.close()
    # Asked for twice in all, whichever step asks the second time.
    bench.everybody_signs_in()
    assert [whose for whose, _ids, _designs in bench.account.forgets] == [A, A]
    assert bench.holders() == set() == bench.owe_a_delete()


def test_every_print_of_a_design_asked_for_again_while_the_first_is_answered_still_goes(bench):
    signed_in_a_kept_version(bench)
    bench.courier(A)
    bench.wire()

    def _again(path: str, _whose: str, _what: Any) -> None:
        if path == _account_bench.FORGET:
            bench.account.once_it_is_done.remove(_again)
            get_db().forget_prints(design_id="mug", account=_code(A))

    bench.account.once_it_is_done.append(_again)
    assert record_print_outcome("all", "failed", design_id="mug", forget=True)["forgotten"] == 1
    for _run in range(3):
        bench.courier(A)
    assert [designs for _whose, (_ids, designs) in bench.wire()] == [["mug"], ["mug"]], "and no more than that"


def test_an_answer_for_everybody_settles_only_what_it_was_asked(bench):
    """The same for a print nobody wrote down the account of."""
    db = get_db()
    db._owe_forgets([("print", "d" * 32, "")])
    first = db.forget_owed(_code(A))
    db._owe_forgets([("print", "d" * 32, "")])
    db.forget_taken(_code(A), first["ids"], first["designs"])
    assert bench.owe_a_delete() == {A, B}
    again = db.forget_owed(_code(A))
    db.forget_taken(_code(A), again["ids"], again["designs"])
    assert bench.owe_a_delete() == {B}
    db._owe_forgets([("print", "d" * 32, "")])
    assert bench.owe_a_delete() == {A, B}, "owed again, it is asked of everybody again"


@SENT
def test_two_programs_at_once_one_forgetting_and_one_sending(bench, made):
    """The other sends between this one's look at the print and its delete."""
    made(bench)
    job_id, other = bench.row()["job_id"], bench.another_kiln()
    run, sends = get_db()._conn.execute, threading.Thread(target=outcome_courier.push_owed, kwargs={"db": other})

    def _execute(sql: str, *args: Any) -> Any:
        if sql.startswith("DELETE FROM print_outcomes") and sends.ident is None:
            sends.start()
            sends.join(1.5)
        return run(sql, *args)

    bench.sign_in(A)
    with bench.monkeypatch.context() as in_between:
        in_between.setattr(get_db()._conn, "execute", _execute)
        assert get_db().forget_prints(job_id=job_id) == 1
    sends.join(30)
    assert not sends.is_alive()
    other.close()
    bench.everybody_signs_in()
    assert bench.holders() == set() == bench.owe_a_delete()


def test_an_old_print_two_accounts_would_take_goes_to_one(bench):
    """Both pick it while it is free, and the first to send it has it."""
    old_and_never_given_an_id(bench)
    db = get_db()
    (picked,) = db.outcomes_owed_to_account(account=_code(B))
    bench.courier(A)
    assert db.going_to_account([picked["id"]], _code(B)) == {}
    assert bench.says() == (None, _code(A)) and bench.owed() == set()


# ---------------------------------------------------------------------------
# What cannot be read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("made", [old_and_never_given_an_id, old_still_running_and_has_none], ids=lambda f: f.__name__)
def test_with_the_day_unread_no_print_from_before_it_goes_anywhere(bench, made):
    made(bench)
    get_db().set_setting("print_accounts_since", "not a time")
    bench.everybody_signs_in()
    assert bench.wire() == []


@pytest.mark.parametrize("made", [signed_in_a_kept_version, old_and_never_given_an_id], ids=lambda f: f.__name__)
def test_a_sign_in_that_names_no_account_is_sent_nothing(bench, monkeypatch, made):
    import kiln.history_courier as history_courier
    from kiln import auth_session

    made(bench)
    asked: list[str] = []
    with monkeypatch.context() as unread:
        unread.setattr(auth_session, "resolve_api_bearer", lambda *a, **k: auth_session.ApiBearer(token="tok", state="license"))
        unread.setattr(auth_session, "account_code_on_file", lambda *a, **k: "")
        unread.setattr(print_keeping, "refresh_account_choice", lambda *a, **k: print_keeping.ACCOUNT)
        unread.setattr(history_courier, "_request", lambda _tool, _how, path, *a, **k: asked.append(path) or {})
        outcome_courier.push_owed(db=get_db())
        _forget(bench)
        outcome_courier.forget_owed(db=get_db())
    assert asked == []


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
    bench.everybody_signs_in()
    assert bench.wire() == [] and bench.owed() == set()
