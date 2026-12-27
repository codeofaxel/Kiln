"""One print is one shared row, and that row holds the last word on it.

A print is shared the moment it finishes, before anyone has looked at the
part.  What this computer learns of it afterwards -- the person says it came
out bad, the printer was marked broken, the print was canceled after all --
replaces that word.  A print its printer stopped by itself is shared as one,
with who said so.

Pinned through the real start, the real lifecycle, both watchers, the real
tools and the real queue: only the printer and the network are stand-ins.
"""

from __future__ import annotations

import contextlib
import json
import time
from types import SimpleNamespace

import pytest

import kiln.community_outbox as outbox
import kiln.community_sync as community_sync
from kiln.persistence import get_db
from kiln.plugins.learning_tools import record_print_outcome
from kiln.plugins.monitoring_tools import _PrintWatcher
from kiln.printers.base import JobResult, PrinterState, PrinterStatus
from tests.test_learned_print_time import _Adapter, _gcode, _row, kiln_env  # noqa: F401

HMS_CODE = 0x0300_8001


@pytest.fixture
def shop(kiln_env, monkeypatch):  # noqa: F811
    """This install, with sharing on and nothing leaving it."""
    monkeypatch.setattr(outbox, "_safe_drain", lambda: None)
    monkeypatch.setattr(community_sync, "community_opt_in_enabled", lambda: True)
    outbox.close()
    yield kiln_env
    outbox.close()


class _Machine(_Adapter):
    """A Bambu P1S, by what it says of itself."""

    def __init__(self, name="shop-p1s"):
        super().__init__(name)
        self._serial = f"SERIAL-{name}"
        self.error = None

    def declared_printer_model(self):
        return "bambu_p1s"

    def get_state(self):
        return PrinterState(connected=True, state=self.status, last_job_result=self.job_result,
                            print_error=self.error)


def _queued():
    """Every shared print held here, oldest first: its row, with what it says."""
    return [{**dict(r), "says": json.loads(r["payload"])}
            for r in outbox._db().execute("SELECT * FROM community_outbox ORDER BY id")]


def _says(entry):
    return {k: v for k, v in entry["says"].items() if k in (
        "outcome", "determined_by", "failure_mode", "quality_grade", "print_error", "revision")}


def _deliver():
    """Every queued word is sent and taken."""
    sent = []

    def _take(payload, send_id):
        sent.append((send_id, payload))
        return True

    held = outbox._senders[outbox.DEFAULT_KIND]
    outbox.register_sender(outbox.DEFAULT_KIND, _take, gate=held[1])
    try:
        import os

        os.environ["KILN_COMMUNITY_TEST_SEND"] = "1"
        outbox.drain()
    finally:
        os.environ.pop("KILN_COMMUNITY_TEST_SEND", None)
        outbox._senders[outbox.DEFAULT_KIND] = held
    return sent


def _print(machine, file, result=JobResult.COMPLETED, *, error=None, watch=True):
    """One print of *file* on *machine*, started by Kiln and watched to its end."""
    machine.status, machine.job_result, machine.error = PrinterStatus.IDLE, None, None
    machine.get_state()
    assert machine.start_print(file).success
    machine.get_state()
    ended = result is JobResult.COMPLETED
    machine.error = error
    machine.status = PrinterStatus.IDLE if ended else PrinterStatus.ERROR
    machine.job_result = result
    machine.get_state()
    if watch:
        watcher = _PrintWatcher("w", machine, machine.name)
        watcher._seen_running = True
        watcher._finish({"outcome": "completed" if ended else "failed"})
    return _row(machine.name)


def _tell(row, outcome, **more):
    said = record_print_outcome(job_id=row["job_id"], outcome=outcome, printer_name=row["printer_name"], **more)
    assert said.get("success"), said


# ───────────────────────── a later word replaces the earlier ─────────────────

def test_it_came_out_bad_replaces_it_finished(shop):
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    (first,) = _queued()
    assert _says(first) == {"outcome": "success", "determined_by": "observed", "revision": 1}

    _deliver()
    _tell(row, "failed", failure_mode="warping", quality_grade="poor")

    (told,) = _queued()
    assert told["send_id"] == first["send_id"], "the same print, under the same random id"
    assert told["sent_at"] is None, "the new word is still to be sent"
    assert _says(told) == {"outcome": "failed", "determined_by": "user_reported", "failure_mode": "warping",
                           "quality_grade": "D", "revision": 2}
    assert told["says"]["printer_model"] == first["says"]["printer_model"]

    ((send_id, _),) = _deliver()
    assert send_id == first["send_id"]
    assert _deliver() == [], "nothing new was said, so nothing is sent again"


def test_saying_the_same_again_sends_nothing(shop):
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    _tell(row, "failed", failure_mode="warping")
    assert len(_deliver()) == 1
    _tell(row, "failed", failure_mode="warping")
    (held,) = _queued()
    assert held["sent_at"] is not None and held["says"]["revision"] == 2


def test_the_person_changing_their_mind_leaves_no_old_cause_or_grade(shop):
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    _tell(row, "failed", failure_mode="warping", quality_grade="poor")
    _tell(row, "success", quality_grade="excellent")
    (held,) = _queued()
    assert _says(held) == {"outcome": "success", "determined_by": "user_reported", "quality_grade": "A", "revision": 3}


def test_a_machines_guess_never_replaces_what_the_person_said(shop):
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    _tell(row, "failed", failure_mode="warping")
    get_db().save_print_outcome({"job_id": row["job_id"], "printer_name": row["printer_name"],
                                 "file_name": row["file_name"], "outcome": "success", "determined_by": "inferred"})
    (held,) = _queued()
    assert (held["says"]["outcome"], held["says"]["determined_by"]) == ("failed", "user_reported")


def test_a_print_canceled_after_all_is_taken_back(shop):
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    _deliver()
    _tell(row, "cancelled")
    (held,) = _queued()
    assert (held["says"]["outcome"], held["says"]["revision"], held["sent_at"]) == ("unknown", 2, None)


def test_a_word_said_while_the_earlier_one_is_on_its_way_is_not_lost(shop, monkeypatch):
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    monkeypatch.setenv("KILN_COMMUNITY_TEST_SEND", "1")

    def _answers_in_the_meantime(payload, send_id):
        if payload["revision"] == 1:
            _tell(row, "failed", failure_mode="warping")
        sent.append(payload["outcome"])
        return True

    sent = []
    held = outbox._senders[outbox.DEFAULT_KIND]
    monkeypatch.setitem(outbox._senders, outbox.DEFAULT_KIND, (_answers_in_the_meantime, held[1]))
    outbox.drain()
    assert sent == ["success", "failed"]
    assert _queued()[0]["sent_at"] is not None


# ───────────────────────── every print is its own ────────────────────────────

def test_a_reprint_the_same_day_is_its_own_print(shop):
    machine, file = _Machine(), _gcode(shop, "bracket.gcode")
    _print(machine, file)
    _deliver()
    row = _print(machine, file)
    _tell(row, "failed", failure_mode="stringing")
    first, second = _queued()
    assert first["send_id"] != second["send_id"]
    assert (first["says"]["outcome"], second["says"]["outcome"]) == ("success", "failed")


def test_two_printers_on_one_file_are_two_prints(shop):
    file = _gcode(shop, "bracket.gcode")
    left, right = _print(_Machine("left"), file), _print(_Machine("right"), file)
    _tell(left, "failed", failure_mode="warping")
    assert sorted(e["says"]["outcome"] for e in _queued()) == ["failed", "success"]
    _tell(right, "failed", failure_mode="layer_shift")
    assert sorted(e["says"]["failure_mode"] for e in _queued()) == ["layer_shift", "warping"]


# ───────────────────────── a printer's own stop ──────────────────────────────

def test_a_printers_own_stop_is_shared_as_one(shop):
    _print(_Machine(), _gcode(shop, "hook.gcode"), JobResult.FAILED, error=HMS_CODE)
    (held,) = _queued()
    says = _says(held)
    assert (says["outcome"], says["determined_by"], says["print_error"]) == ("failed", "observed", HMS_CODE)
    assert "quality_grade" not in says


def test_a_watch_that_loses_sight_of_the_printer_shares_nothing(shop):
    machine = _Machine()
    assert machine.start_print(_gcode(shop, "hook.gcode")).success
    machine.get_state()
    watcher = _PrintWatcher("w", machine, machine.name)
    watcher._seen_running = True
    watcher._finish({"outcome": "failed", "error": "Printer is offline"})
    assert _queued() == []


def test_an_old_job_a_printer_still_shows_is_not_a_new_print(shop):
    machine = _Machine()
    machine.job_label, machine.job_result = "yesterday.gcode", JobResult.COMPLETED
    _PrintWatcher("w", machine, machine.name)._finish({"outcome": "completed"})
    assert _queued() == []


# ───────────────────────── a printer marked broken ───────────────────────────

def test_a_repair_record_changed_afterwards_is_shared_again_under_the_same_id(shop):
    db = get_db()
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    _tell(row, "failed", failure_mode="warping")
    _deliver()
    db.add_machine_repair(machine_fingerprint=row["machine_fingerprint"], printer_name=row["printer_name"],
                          status="needed", marked_at=row["created_at"] - 60)
    (held,) = _queued()
    assert (held["says"]["outcome"], held["says"]["revision"], held["sent_at"]) == ("unknown", 3, None)


def test_a_mark_from_the_account_does_the_same_and_undoing_it_says_it_again(shop):
    db = get_db()
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    _tell(row, "failed", failure_mode="warping")
    db.absorb_account_repair(row["machine_fingerprint"], row["printer_name"], account_source_id="mark-1",
                             status="needed", kind=None, marked_at=row["created_at"] - 60)
    assert _queued()[0]["says"]["outcome"] == "unknown"
    db.withdraw_account_repairs(row["machine_fingerprint"], set())
    (held,) = _queued()
    assert (held["says"]["outcome"], held["says"]["failure_mode"]) == ("failed", "warping")


# ───────────────────────── what stays on this computer ───────────────────────

def test_a_forgotten_print_leaves_nothing_here_to_send(shop):
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    assert len(_queued()) == 1
    assert get_db().forget_prints(job_id=row["job_id"]) == 1
    assert _queued() == []


def test_sharing_turned_off_sends_no_later_word(shop, monkeypatch):
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    _deliver()
    monkeypatch.setattr(community_sync, "community_opt_in_enabled", lambda: False)
    _tell(row, "failed", failure_mode="warping")
    (held,) = _queued()
    assert held["sent_at"] is not None and held["says"]["outcome"] == "success"


def test_a_print_never_shared_is_not_shared_by_a_later_word(shop, monkeypatch):
    monkeypatch.setattr(community_sync, "community_opt_in_enabled", lambda: False)
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    monkeypatch.setattr(community_sync, "community_opt_in_enabled", lambda: True)
    get_db().save_print_outcome({"job_id": row["job_id"], "printer_name": row["printer_name"],
                                 "file_name": row["file_name"], "outcome": "cancelled",
                                 "determined_by": "user_reported"})
    assert _queued() == []


def test_a_shared_print_can_still_be_answered_weeks_later(shop):
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    _deliver()
    weeks_ago = time.time() - 60 * 24 * 60 * 60
    conn = outbox._db()
    conn.execute("UPDATE community_outbox SET sent_at = ?", (weeks_ago,))
    conn.commit()
    outbox.purge_delivered()
    _tell(row, "failed", failure_mode="warping")
    (held,) = _queued()
    assert held["says"]["revision"] == 2


# ───────────────────────── a print shared before this computer had its row ───

def test_a_row_shared_under_the_prints_name_is_the_prints_row(shop):
    """What an earlier Kiln queued under the job's or the file's name."""
    machine, file = _Machine(), _gcode(shop, "bracket.gcode")
    assert machine.start_print(file).success
    machine.get_state()
    outbox.enqueue(outbox.print_contribution_key(None, "", "bracket.gcode"),
                   {"printer_model": "bambu_p1s", "material": "PLA", "outcome": "success"})
    (earlier,) = _queued()
    machine.status, machine.job_result = PrinterStatus.IDLE, JobResult.COMPLETED
    machine.get_state()
    _tell(_row(machine.name), "failed", failure_mode="warping")
    (held,) = _queued()
    assert held["send_id"] == earlier["send_id"]
    assert (held["says"]["outcome"], held["says"]["revision"]) == ("failed", 3)



def test_an_earlier_print_of_the_same_file_keeps_its_own_row(shop):
    """A file's name is every print of that file: a print whose record was
    made at its ending never takes the row of one shared hours before."""
    earlier_key = outbox.print_contribution_key(None, "", "cube.gcode")
    outbox.enqueue(earlier_key, {"printer_model": "bambu_p1s", "material": "PLA", "outcome": "success",
                                 "determined_by": "observed", "revision": 1})
    conn = outbox._db()
    hours_ago = time.time() - 3 * 3600
    conn.execute("UPDATE community_outbox SET created_at = ?, sent_at = ?", (hours_ago, hours_ago + 5))
    conn.commit()
    (earlier,) = _queued()
    get_db().save_print_outcome({"job_id": "job-two", "printer_name": "shop-p1s", "file_name": "cube.gcode",
                                 "outcome": "failed", "failure_mode": "warping",
                                 "determined_by": "user_reported", "material_type": "PLA"})
    kept = [q for q in _queued() if q["send_id"] == earlier["send_id"]]
    assert [(q["dedupe_key"], q["says"]["outcome"]) for q in kept] == [(earlier_key, "success")]


def test_a_shared_copy_that_cannot_be_written_never_holds_the_record_and_is_tried_again(shop, monkeypatch):
    import sqlite3

    import kiln.persistence as persistence

    monkeypatch.setattr(persistence, "_SHARE_AGAIN_WAIT_S", 0.5)
    monkeypatch.setattr(persistence, "_SHARE_AGAIN_RETRY_S", (0.5, 0.5, 0.5, 0.5))
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    real, tries = outbox.word_changed, []

    def locked_twice(now, db):
        tries.append(now["outcome"])
        if len(tries) < 3:
            raise sqlite3.OperationalError("database is locked")
        return real(now, db)

    monkeypatch.setattr(outbox, "word_changed", locked_twice)
    began = time.time()
    _tell(row, "failed", failure_mode="warping")
    assert time.time() - began < 5
    assert get_db().print_outcome_row(row["id"])["outcome"] == "failed"
    for _ in range(100):
        if len(tries) >= 3:
            break
        time.sleep(0.1)
    time.sleep(0.3)
    (held,) = _queued()
    assert held["says"]["outcome"] == "failed" and len(tries) == 3


# ───────────────────────── what goes over the wire ───────────────────────────

class _Wire:
    """Kiln's API, as far as a contribution can tell."""

    def __init__(self, monkeypatch):
        self.asked = []
        monkeypatch.setenv("KILN_COMMUNITY_TEST_SEND", "1")
        monkeypatch.setenv("KILN_COMMUNITY_OPT_IN", "true")
        monkeypatch.setattr("urllib.request.urlopen", self._take)

    def _take(self, request, timeout=None):
        self.asked.append(json.loads(request.data))
        return contextlib.nullcontext(SimpleNamespace(status=202))


def test_the_word_the_id_and_the_count_go_and_nothing_else(shop, monkeypatch):
    wire = _Wire(monkeypatch)
    row = _print(_Machine(), _gcode(shop, "bracket.gcode"))
    outbox.drain()
    _tell(row, "failed", failure_mode="warping", quality_grade="poor")
    outbox.drain()
    first, second = wire.asked
    assert set(first) == {"kind", "record", "send_id", "revision"}
    assert (first["kind"], first["revision"], second["revision"]) == ("print", 1, 2)
    assert first["send_id"] == second["send_id"]
    assert first["record"]["determined_by"] == "observed"
    assert second["record"] == {**first["record"], "outcome": "failed", "determined_by": "user_reported",
                                "failure_mode": "warping", "quality_grade": "D"}
    said = json.dumps(wire.asked)
    for private in (row["job_id"], "bracket", "shop-p1s", str(shop)):
        assert private not in said


def test_a_print_nobody_said_who_decided_goes_as_it_always_has(monkeypatch):
    wire = _Wire(monkeypatch)
    assert community_sync.sync_community_print(
        {"printer_model": "bambu_p1s", "material": "PLA", "outcome": "success", "revision": 1}, send_id="s1") is True
    assert wire.asked == [{"kind": "print", "send_id": "s1",
                           "record": {"printer_model": "bambu_p1s", "material": "PLA", "outcome": "success"}}]
