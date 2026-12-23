"""Every print a person made is in their history, however it was started.

A print the queue ran and a print started directly are both listed, each
once.  Pinned through the real adapter template, the real database and the
real tools: the history, the printer's statistics, the terminal, the plastic
used, the note on a print and the print certificate read one list.
"""

from __future__ import annotations

import json
import time

import pytest

from kiln.persistence import KilnDB
from tests.test_learned_print_time import _Adapter, _row, _watch_to_the_end, kiln_env  # noqa: F401
from tests.test_material_used import _printed_through_the_queue, _sliced

HOUR = 3600.0


@pytest.fixture
def db(tmp_path):
    instance = KilnDB(db_path=str(tmp_path / "own.db"))
    yield instance
    instance.close()


def _outcome(db, job_id, outcome="success", *, start=0.0, took=HOUR, by="observed", **more):
    began = time.time() - 40 * HOUR + start
    db.save_print_outcome({
        "job_id": job_id, "printer_name": "voron", "file_name": f"{job_id}.gcode", "outcome": outcome,
        "determined_by": by, "created_at": began, "ended_at": began + took, **more})
    return began


def _queue_job(db, job_id, began, *, took=HOUR, status="completed", printer="voron"):
    db.save_print_record({"job_id": job_id, "printer_name": printer, "file_name": f"{job_id}.gcode",
                          "status": status, "duration_seconds": took, "started_at": began, "completed_at": began + took})


# ─────────────────────────── the print itself ────────────────────────────────

def test_a_print_started_directly_is_in_the_history(kiln_env):  # noqa: F811
    from kiln.server import print_history, printer_stats

    adapter = _Adapter()
    assert adapter.start_print(_sliced(kiln_env)).success
    assert print_history()["records"] == [], "a print still running has no ending to list"
    _watch_to_the_end(adapter, elapsed=600)
    row = _row()

    answer = print_history()
    (record,) = answer["records"]
    assert (record["job_id"], record["status"]) == (row["job_id"], "completed")
    assert record["printer_name"] == row["printer_name"] and record["file_name"] == row["file_name"]
    assert record["material_used"]["said"] == "used 48 g of PETG"
    assert answer["scope"]["local"]["total_records"] == 1
    assert print_history(status="failed")["count"] == 0

    stats = printer_stats(row["printer_name"])
    assert (stats["total_prints"], stats["settled_prints"], stats["success_rate"]) == (1, 1, 1.0)


def test_the_terminal_lists_it_too(kiln_env):  # noqa: F811
    from click.testing import CliRunner

    from kiln.cli.main import cli

    adapter = _Adapter()
    assert adapter.start_print(_sliced(kiln_env)).success
    _watch_to_the_end(adapter, elapsed=600)
    out = CliRunner().invoke(cli, ["history", "--json"])
    assert out.exit_code == 0, out.output
    (job,) = json.loads(out.output)["data"]["jobs"]
    assert job["id"] == _row()["job_id"] and job["status"] == "completed" and job["submitted_at"]
    shown = CliRunner().invoke(cli, ["history"])
    assert shown.exit_code == 0 and "completed" in shown.output


def test_a_queue_job_and_the_print_it_started_are_one_print(kiln_env):  # noqa: F811
    from kiln.server import print_history, printer_stats

    queue_id, row = _printed_through_the_queue(kiln_env)
    answer = print_history()
    assert [r["job_id"] for r in answer["records"]] == [queue_id]
    assert answer["scope"]["local"]["total_records"] == 1
    assert printer_stats(row["printer_name"])["total_prints"] == 1


# ─────────────────────────── the list ────────────────────────────────────────

def test_both_kinds_come_newest_first_and_the_limit_counts_both(db):
    now = time.time()
    _queue_job(db, "queued-old", now - 40 * HOUR)
    _outcome(db, "direct", start=10 * HOUR)
    _queue_job(db, "queued-new", now - 5 * HOUR)
    assert [r["job_id"] for r in db.list_print_history()] == ["queued-new", "direct", "queued-old"]
    assert [r["job_id"] for r in db.list_print_history(limit=2)] == ["queued-new", "direct"]
    assert db.count_print_history() == 3 and db.count_print_history(printer_name="ender") == 0
    assert [r["job_id"] for r in db.list_print_history(queue_only=True)] == ["queued-new", "queued-old"]


def test_two_prints_on_two_printers_at_once_are_two_prints(db):
    began = _outcome(db, "direct")
    _queue_job(db, "queued", began, printer="ender")
    assert {r["job_id"] for r in db.list_print_history()} == {"direct", "queued"}


def test_every_ending_reads_as_the_history_says_it(db):
    for n, word in enumerate(("success", "failed", "partial", "cancelled", "unknown")):
        _outcome(db, word, word, start=n * 2 * HOUR)
    said = {r["job_id"]: r["status"] for r in db.list_print_history()}
    assert said == {"success": "completed", "failed": "failed", "partial": "failed",
                    "cancelled": "cancelled", "unknown": "unknown"}


def test_a_running_print_and_the_printers_own_log_are_left_out(db):
    _outcome(db, "running", "pending", by=None)
    _outcome(db, "from-the-log", by="printer_log")
    assert db.list_print_history() == [] and db.count_print_history() == 0
    assert db.get_printer_stats("voron")["total_prints"] == 0


def test_a_hooks_own_words_are_not_shown_as_a_note(db):
    _outcome(db, "a", notes="auto-recorded on terminal state transition")
    _outcome(db, "b", start=HOUR * 3, notes="the corner lifted", note_by="person")
    assert {r["job_id"]: r["notes"] for r in db.list_print_history()} == {"a": None, "b": "the corner lifted"}


# ─────────────────────────── the statistics ──────────────────────────────────

def test_a_print_someone_cancelled_is_neither_a_success_nor_a_failure(db):
    _outcome(db, "good")
    _outcome(db, "bad", "failed", start=2 * HOUR, failure_mode="warping")
    for n in range(3):
        _outcome(db, f"cancelled-{n}", "cancelled", start=(4 + 2 * n) * HOUR)
    _outcome(db, "power", "failed", start=12 * HOUR, failure_mode="power_loss")
    _queue_job(db, "queued-cancel", time.time() - 2 * HOUR, status="cancelled")
    stats = db.get_printer_stats("voron")
    assert (stats["total_prints"], stats["settled_prints"], stats["success_rate"]) == (7, 2, 0.5)


def test_the_time_a_print_took_is_the_one_kiln_can_vouch_for(db):
    from kiln.print_figures import row_took

    _outcome(db, "watched", took=2 * HOUR)
    _outcome(db, "said-next-morning", start=3 * HOUR, took=14 * HOUR, by="user_reported")
    _outcome(db, "went-idle", "unknown", start=20 * HOUR, took=HOUR, by="inferred")
    _outcome(db, "timed", start=24 * HOUR, took=14 * HOUR, by="user_reported")
    db._conn.execute("UPDATE print_outcomes SET print_seconds = 1800 WHERE job_id = 'timed'")
    db._conn.commit()
    listed = {r["job_id"]: r["duration_seconds"] for r in db.list_print_history()}
    assert {k: v and round(v) for k, v in listed.items()} == {
        "watched": 7200, "said-next-morning": None, "went-idle": 3600, "timed": 1800}
    for job_id, seconds in listed.items():
        took = row_took(db.get_print_outcome(job_id))
        assert took == seconds or abs(took - seconds) < 1.5, (job_id, took, seconds)
    assert db.get_printer_stats("voron")["total_print_hours"] == 3.5


def test_the_printers_trend_is_still_read_from_the_judged_endings(db):
    from kiln.print_trend_analysis import analyze_printer_trends

    for n in range(6):
        _outcome(db, f"good-{n}", start=n * 2 * HOUR)
    for n in range(6):
        _outcome(db, f"cancelled-{n}", "cancelled", start=(12 + 2 * n) * HOUR)
    assert analyze_printer_trends("voron", db=db).success_rate == 1.0


# ─────────────────────────── the other readers ───────────────────────────────

def test_the_plastic_used_counts_a_print_started_directly(db):
    from kiln.material_inventory import get_consumption_history

    _outcome(db, "direct", material_type="PETG", took=HOUR)
    db._conn.execute("UPDATE print_outcomes SET material_grams = 48.2")
    db._conn.commit()
    (petg,) = get_consumption_history(db, days=30)
    assert (petg.material_type, petg.print_count) == ("PETG", 1) and petg.grams_used == pytest.approx(48.2, abs=0.05)


def test_a_print_certificate_times_a_print_started_directly(db):
    _outcome(db, "a", file_hash="f" * 64, took=HOUR)
    _outcome(db, "b", start=3 * HOUR, file_hash="f" * 64, took=2 * HOUR)
    assert sorted(round(s) for s in db.print_durations("f" * 64)) == [3600, 7200]


def test_a_note_lands_on_a_print_started_directly(kiln_env):  # noqa: F811
    from kiln.persistence import get_db
    from kiln.server import annotate_print, print_history

    adapter = _Adapter()
    assert adapter.start_print(_sliced(kiln_env)).success
    assert annotate_print(_row()["job_id"], "too early")["success"] is False, "a print still running is not annotated"
    _watch_to_the_end(adapter, elapsed=600)

    (record,) = print_history()["records"]
    job_id = record["job_id"]
    assert annotate_print(job_id, "slight stringing")["success"] is True
    assert print_history()["records"][0]["notes"] == "slight stringing"
    get_db()._conn.execute("UPDATE print_outcomes SET notes = 'mine', note_by = 'person'")
    refused = annotate_print(job_id, "an agent's second thought")
    assert refused["success"] is False and "own words" in json.dumps(refused)
    assert get_db().get_print_outcome(job_id)["notes"] == "mine"
    assert annotate_print("no-such-print", "x")["success"] is False
