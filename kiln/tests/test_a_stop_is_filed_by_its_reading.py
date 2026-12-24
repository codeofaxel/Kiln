"""A print that stopped is filed under the kind of failure its code names.

The kind comes with Kiln's reading of the code (``kiln._pro_fault_bridge``).
Pinned here, against a stand-in for Kiln's servers:

* the ending is recorded at once, whatever the servers are doing;
* a reading in hand names the failure as it is recorded, and one that comes a
  moment later fills it in, on this computer and for the person's account;
* with no reading, or one that names no kind, the record says "other";
* the code stays on the record every time;
* what a person said first stands.
"""

from __future__ import annotations

import sys
import threading
from typing import Any

import pytest

import kiln.server as srv
from kiln import auto_record_hook as hook
from kiln import ending_question, failure_vocabulary, outcome_courier
from kiln import persistence as store
from kiln._pro_fault_bridge import failure_mode_of as _the_real_one
from kiln._pro_fault_bridge import served_reading
from tests import _account_bench
from tests._account_bench import owed_here

CODE = 0x0F00_0001
SHOWN = "0F00-0001"
NAMES_IT = {"success": True, "reading": None, "guide": None, "failure_mode": "filament_runout"}


class _Servers:
    """Kiln's servers: one answer for every code, given when :attr:`open` is set."""

    def __init__(self) -> None:
        self.answer: Any = NAMES_IT
        self.asked: list[str] = []
        self.open = threading.Event()
        self.open.set()

    def __call__(self, tool: str, _timeout: float | None = None, _asked_by_user: bool = True, **kw: Any) -> Any:
        assert tool == "fault_reading" and _asked_by_user is False
        self.asked.append(kw["code"])
        assert self.open.wait(20)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> Any:
    """An install with no kiln-pro on it, its own empty records, and the stand-in above."""
    monkeypatch.setitem(sys.modules, "kiln_pro.device_intelligence.hms_catalog", None)
    monkeypatch.setattr("kiln._pro_fault_bridge.failure_mode_of", _the_real_one)
    monkeypatch.setenv("KILN_DB_PATH", str(tmp_path / "kiln.db"))
    monkeypatch.setattr(store, "_db", None)
    monkeypatch.setattr(hook, "_HOOK_STATE", hook._HookState())
    s = _Servers()
    monkeypatch.setattr(srv, "_pro_api_call", s)
    yield s
    s.open.set()
    _settle()
    store._db = None


def _fillers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name in ("kiln-failure-mode", "kiln-fault-reading")]


def _settle() -> None:
    for thread in _fillers():
        thread.join(20)
        assert not thread.is_alive()


def _stops(job: str = "job-1", code: int = CODE) -> dict[str, Any]:
    """The print *job* stops on *code*; its row as it is the moment the ending is recorded."""
    hook.fire_terminal_state_hook(
        prev_state="running", new_state="failed", print_error_code=code, printer_name="p1", job_id=job,
    )
    return _row(job)


def _row(job: str = "job-1") -> dict[str, Any]:
    row = store.get_db().get_print_outcome(job)
    assert row is not None and row["outcome"] == "failed"
    return row


def _said(row: dict[str, Any]) -> tuple[str | None, bool]:
    """What the person's history says of the stop, and whether they are asked why it stopped."""
    facts = row["outcome"], row["failure_mode"], row["determined_by"]
    return failure_vocabulary.stop_said(*facts), failure_vocabulary.stop_wants_a_reason(*facts)


def test_a_reading_in_hand_names_the_failure_as_it_is_recorded(servers: _Servers) -> None:
    served_reading(SHOWN)  # the printer showed the code before the print ended
    row = _stops()
    assert (row["failure_mode"], row["print_error"], row["determined_by"]) == ("filament_runout", CODE, "observed")
    assert _stops("job-2", code=0)["failure_mode"] == "other", "no code, nothing to ask about"
    assert servers.asked == [SHOWN] and not _fillers()


def test_an_ending_never_waits_and_is_named_when_the_reading_comes(servers: _Servers) -> None:
    servers.open.clear()
    at_once = _stops()
    assert (at_once["failure_mode"], at_once["print_error"]) == ("other", CODE)
    servers.open.set()
    _settle()
    row = _row()
    assert (row["failure_mode"], row["print_error"]) == ("filament_runout", CODE)
    assert _said(row) == ("Stopped: filament ran out", False)
    assert {k: v for k, v in row.items() if k != "failure_mode"} == {k: v for k, v in at_once.items() if k != "failure_mode"}
    assert servers.asked == [SHOWN], "the record joins the ask already made"


def test_a_person_is_not_asked_why_while_the_answer_is_on_its_way(servers: _Servers) -> None:
    servers.open.clear()
    _stops()
    threading.Timer(0.3, servers.open.set).start()
    assert ending_question.for_printer("p1") is None
    assert servers.asked == [SHOWN]


def test_a_print_settled_after_the_fact_is_named_too(servers: _Servers) -> None:
    servers.open.clear()
    hook.open_pending_outcome("p1", "vase.3mf")
    hook.reconcile_pending_outcomes(
        printer_name="p1", gcode_state="failed", print_error_code=CODE, current_job_label="vase",
    )
    (row,) = store.get_db().list_print_outcomes(printer_name="p1", include_all=True)
    assert (row["failure_mode"], row["determined_by"]) == ("other", "inferred")
    servers.open.set()
    _settle()
    (row,) = store.get_db().list_print_outcomes(printer_name="p1", include_all=True)
    assert (row["failure_mode"], row["print_error"]) == ("filament_runout", CODE)


@pytest.mark.parametrize("answer", [
    pytest.param(OSError("no network"), id="offline"),
    pytest.param({"status": "error", "code": "KILN_ACCOUNT_NOT_PAIRED", "why": "signed_out"}, id="signed out"),
    pytest.param({"status": "error", "success": False, "code": "SERVER_UNREACHABLE"}, id="no answer"),
    pytest.param({"status": "error", "success": False, "code": "FORBIDDEN", "error": "no"}, id="refused"),
    pytest.param({"success": True, "reading": None, "guide": None}, id="names no kind"),
    pytest.param({"success": True, "reading": None, "failure_mode": "a word of its own"}, id="an unknown word"),
    pytest.param({"success": True, "reading": None, "failure_mode": "other"}, id="other"),
    pytest.param(None, id="nothing"),
])
def test_with_nothing_to_go_by_the_stop_is_other_and_keeps_its_code(servers: _Servers, answer: Any) -> None:
    servers.answer = answer
    _stops()
    _settle()
    _stops("job-2")  # and once that answer is in hand
    _settle()
    assert set(servers.asked) == {SHOWN}
    for row in (_row(), _row("job-2")):
        assert (row["failure_mode"], row["print_error"]) == ("other", CODE)
        assert _said(row)[1] is True, "the person is asked why it stopped"
    assert (ending_question.for_printer("p1") or {}).get("about") == "stop"


@pytest.mark.parametrize("answered", [
    {"outcome": "failed", "failure_mode": "spaghetti"}, {"outcome": "failed", "failure_mode": "other"},
    {"outcome": "failed", "notes": "the spool was fine"},
])
def test_what_a_person_said_first_stands(servers: _Servers, answered: dict[str, Any]) -> None:
    from kiln.plugins.learning_tools import record_print_outcome

    servers.open.clear()
    _stops()
    assert record_print_outcome(job_id="job-1", determined_by="user_reported", **answered)["success"]
    said = _row()
    servers.open.set()
    _settle()
    assert servers.asked == [SHOWN] and _row() == said


def test_a_process_about_to_end_finishes_the_record(servers: _Servers) -> None:
    """The printer's own thread is a daemon; the one that fills the record in is not."""
    servers.open.clear()
    printers_own = threading.Thread(target=_stops, daemon=True)
    printers_own.start()
    printers_own.join(20)
    (filler,) = (t for t in _fillers() if t.name == "kiln-failure-mode")
    assert filler.daemon is False


def _owed_row(job: str = "job-1") -> int:
    return store.get_db().save_print_outcome({
        "job_id": job, "printer_name": "p1", "outcome": "failed", "failure_mode": "other", "print_error": CODE,
        "agent_id": "auto", "determined_by": "observed", "version_id": "v1",
    })


def test_the_account_is_sent_the_name_after_it_took_the_row(servers: _Servers, monkeypatch, tmp_path) -> None:
    _account_bench.signed_in(monkeypatch, tmp_path)
    db = store.get_db()
    row_id = _owed_row()
    db.mark_pushed_to_account(row_id, db.account_push_state(_row()), "other")
    assert owed_here(db) == []
    assert not db.name_failure(row_id, "filament_runout", print_error=CODE + 1), "another code's name"
    assert owed_here(db) == []
    assert db.name_failure(row_id, "filament_runout", print_error=CODE)
    (owed,) = owed_here(db)
    assert outcome_courier.account_row(owed, "0" * 32)["failure_mode"] == "filament_runout"


def test_a_row_named_while_it_was_on_its_way_is_sent_again(
    servers: _Servers, monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    import kiln.history_courier as history_courier
    from kiln import print_keeping

    _account_bench.signed_in(monkeypatch, tmp_path)
    db = store.get_db()
    row_id = _owed_row()
    sent: list[str] = []

    def _account(_tool: str, _method: str, _path: str, body: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        sent.extend(r["failure_mode"] for r in body["rows"])
        if len(sent) == 1:
            assert db.name_failure(row_id, "filament_runout", print_error=CODE)
        return {"success": True, "kept": [], "held": [], "refused": 0}

    monkeypatch.setattr(history_courier, "_request", _account)
    monkeypatch.setattr(print_keeping, "refresh_account_choice", lambda *a, **k: print_keeping.ACCOUNT)
    outcome_courier.push_owed()
    outcome_courier.push_owed()
    assert sent == ["other", "filament_runout"]
    assert outcome_courier.push_owed()["why"] == "nothing_owed"
