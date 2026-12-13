"""``list_spools`` and tracking every spool across machines.

On Kiln Business the spool list also carries ``spool_tracking``: every
spool with what is left on it from the grams its prints used, when it runs
out, and what each part cost in plastic.  It is answered on Kiln's servers,
asked through the one material router, sent only the rows it reads.  On any
other plan the list says once what Kiln Business adds, and nothing is asked.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

import kiln.server as srv
from kiln.materials import MaterialTracker
from kiln.persistence import KilnDB
from kiln.tiers_and_terms import PlanOffer, reset_spoken_keys

#: What a row of each kind may carry when the spool question sends it.
SENT_FIELDS = {
    "spools": {"id", "material_type", "color", "brand", "weight_grams", "cost_usd", "remaining_grams"},
    "loaded": {"printer_name", "tool_index", "material_type", "color", "spool_id", "loaded_at"},
    "history": {"printer_name", "material_type", "status", "started_at", "completed_at", "spool_id",
                "material_grams", "material_basis", "material_grams_by_extruder"},
}

#: What the servers answer, as Kiln's servers shape it.
TRACKED = {"period_days": 30, "spools": [{"spool_id": "s1", "remaining_grams": 880.0}], "materials": [],
           "part_costs": [], "prints": {"with_grams": 1, "without_grams": 0, "not_on_a_tracked_spool": 0},
           "note": "Estimates from the print records."}


def _printed(db: KilnDB, job: str, file_name: str, lines: list[str], *, spool: str | None = None,
             outcome: str = "success") -> None:
    """A print as Kiln starts and settles it: the row opens at the start
    with the grams its file states and the spool that fed it, then its
    ending lands under the printer's own job label, with a note."""
    from kiln import material_used

    db.open_pending_outcome(job_id=job, printer_name="a1", file_name=file_name, material_type="PLA")
    db.set_outcome_material(job, material_used.read(lines))
    if spool:
        db.set_outcome_evidence(job, "spool_id", spool)
    db.save_print_outcome({"job_id": f"printer-label-{job[-1]}", "printer_name": "a1", "file_name": file_name,
                           "outcome": outcome, "notes": "kilntest print note", "determined_by": "observed"})


@pytest.fixture()
def db(tmp_path, monkeypatch):
    db = KilnDB(str(tmp_path / "spools.db"))
    db.save_spool({"id": "s1", "material_type": "PLA", "color": "red", "brand": "Acme", "weight_grams": 1000.0,
                   "remaining_grams": 900.0, "cost_usd": 20.0, "notes": "kilntest private note"})
    db.save_material("a1", 0, "PLA", color="red", spool_id="s1", remaining_grams=900.0)
    _printed(db, "start:a1:1", "/home/kilntest/secret-part.gcode", ["; filament used [g] = 12.5"], spool="s1")
    monkeypatch.setattr(srv, "get_db", lambda: db)
    monkeypatch.setattr(srv, "_material_tracker", MaterialTracker(db=db))
    # A kiln-pro on this computer is never what these measure.
    monkeypatch.setitem(sys.modules, "kiln_pro.fleet_materials", None)
    # Several printers unless a test says one.
    monkeypatch.setattr("kiln.material_inventory.registered_machines", lambda: 2)
    reset_spoken_keys()
    yield db
    reset_spoken_keys()
    db.close()


@pytest.fixture()
def plan(monkeypatch):
    def _set(offer: PlanOffer) -> None:
        monkeypatch.setattr("kiln.tiers_and_terms.plan_offer", lambda *_a, **_k: offer)

    return _set


@pytest.fixture()
def servers(monkeypatch):
    asked: list[dict[str, Any]] = []

    def _answer(name, /, _timeout=None, _asked_by_user=True, **kwargs):
        asked.append({"tool": name, **json.loads(json.dumps(kwargs))})
        return {"success": True, "status": "ok", "question": kwargs["question"], "answer": TRACKED}

    monkeypatch.setattr(srv, "_pro_api_call", _answer)
    return asked


BUSINESS = PlanOffer("", True, covered=True)
FREE = PlanOffer("Tracking every spool across your machines needs Kiln Business. https://kiln3d.com/pricing", True)
UNCONFIRMED = PlanOffer("Tracking every spool across your machines is part of your Business plan; sign back in.", False)


def test_on_business_the_tracking_comes_from_the_servers_sent_only_what_it_reads(db, plan, servers):
    plan(BUSINESS)
    out = srv.list_spools()
    assert out["success"] is True and [s["id"] for s in out["spools"]] == ["s1"]
    assert out["spool_tracking"] == TRACKED and "spool_tracking_note" not in out
    assert [(a["tool"], a["question"]) for a in servers] == [("plan_fleet_materials", "spools")]
    (asked,) = servers
    assert asked["params"]["days"] == 30 and isinstance(asked["params"]["now"], float)
    for kind in ("spools", "loaded", "history"):
        assert asked[kind], kind
        for row in asked[kind]:
            assert set(row) <= SENT_FIELDS[kind], (kind, sorted(row))
    (sent_print,) = asked["history"]
    assert (sent_print["material_grams"], sent_print["material_basis"]) == (12.5, "slicer")
    assert (sent_print["status"], sent_print["spool_id"]) == ("completed", "s1")
    assert asked["spools"][0]["cost_usd"] == 20.0 and asked["loaded"][0]["loaded_at"] > 0
    text = json.dumps(servers)
    for private in ("kilntest private note", "kilntest print note", "secret-part", "printer-label"):
        assert private not in text


def test_the_days_asked_reach_the_servers_and_a_bad_window_is_refused(db, plan, servers):
    plan(BUSINESS)
    srv.list_spools(days=7)
    assert servers[-1]["params"]["days"] == 7
    for bad in (0, 3651, 2.5, True):
        out = srv.list_spools(days=bad)
        assert out["success"] is False and out["error"]["code"] == "VALIDATION_ERROR", bad


def test_below_business_the_one_line_is_said_once_and_nothing_is_asked(db, plan, servers):
    """A/B: with the plan check taken out, a Free list asked Kiln's servers."""
    plan(FREE)
    first = srv.list_spools()
    note = first["spool_tracking_note"]
    assert note.startswith("When each spool will run out") and "Kiln Business" in note
    assert "With one printer it's free with a Kiln account." in note
    assert note.count("kiln3d.com/pricing") == 1 and "tool=list_spools" in note
    assert "spool_tracking" not in first and servers == []
    second = srv.list_spools()
    assert "spool_tracking_note" not in second and second["spools"] == first["spools"]


def test_a_business_owner_kiln_cannot_confirm_is_told_how_to_get_back_not_sold(db, plan, servers):
    plan(UNCONFIRMED)
    note = srv.list_spools()["spool_tracking_note"]
    assert note == UNCONFIRMED.words and "pricing" not in note and servers == []


def test_a_miss_on_business_is_said_and_the_spools_still_list(db, plan, monkeypatch):
    plan(BUSINESS)
    monkeypatch.setattr(srv, "_pro_api_call", lambda *a, **k: {
        "status": "error", "success": False, "code": "KILN_ACCOUNT_NOT_PAIRED", "error": "x"})
    out = srv.list_spools()
    assert out["success"] is True and out["spools"] and "spool_tracking" not in out
    note = out["spool_tracking_note"]
    assert "Your spools are listed above" in note and "one printer" not in note


def test_an_answer_in_the_wrong_shape_is_a_miss(db, plan, monkeypatch):
    plan(BUSINESS)
    monkeypatch.setattr(srv, "_pro_api_call", lambda *a, **k: {
        "success": True, "status": "ok", "question": "spools", "answer": ["not", "a record"]})
    out = srv.list_spools()
    assert "spool_tracking" not in out and out["spool_tracking_note"]


def test_no_spools_no_tracking_and_nothing_asked(tmp_path, monkeypatch, plan, servers):
    empty = KilnDB(str(tmp_path / "empty.db"))
    monkeypatch.setattr(srv, "get_db", lambda: empty)
    monkeypatch.setattr(srv, "_material_tracker", MaterialTracker(db=empty))
    plan(BUSINESS)
    assert srv.list_spools() == {"success": True, "spools": []} and servers == []
    empty.close()


def test_every_print_kiln_started_is_sent_from_its_own_row_with_its_spool(tmp_path):
    """The spool question reads each print's own row, not the queue's
    history: a print started straight on the printer is there, a failed one
    says so, and a print whose file stated no weight sends none."""
    from kiln.material_inventory import _print_rows

    db = KilnDB(str(tmp_path / "own.db"))
    try:
        _printed(db, "start:a1:1", "part.gcode", ["; filament used [g] = 30.00, 12.50", "; filament_type = PLA;PETG"],
                 spool="s1")
        _printed(db, "start:a1:2", "other.gcode", ["G1 X0"], outcome="failed")
        rows = sorted(_print_rows(db), key=lambda r: r["started_at"])
    finally:
        db.close()
    first, second = rows
    assert (first["material_grams"], first["material_basis"], first["spool_id"]) == (42.5, "slicer", "s1")
    assert first["material_grams_by_extruder"] == [30.0, 12.5] and first["status"] == "completed"
    assert (second["material_grams"], second["status"]) == (None, "failed")


def test_the_spool_question_never_answers_for_one_named_printer(db):
    from kiln.material_inventory import inventory_answer

    with pytest.raises(ValueError, match="one named printer"):
        inventory_answer("spools", db, feature="Spool tracking", printer_name="a1", days=30)


def test_the_terminal_spool_list_carries_the_same_answer(db, plan, servers, monkeypatch):
    from click.testing import CliRunner

    from kiln.cli.main import cli

    monkeypatch.setattr("kiln.persistence.get_db", lambda: db)
    plan(BUSINESS)
    out = CliRunner().invoke(cli, ["material", "spools", "--json", "--days", "7"])
    assert out.exit_code == 0, out.output
    body = json.loads(out.output)
    assert body["spool_tracking"] == TRACKED and servers[-1]["params"]["days"] == 7

    plan(FREE)
    reset_spoken_keys()
    text = CliRunner().invoke(cli, ["material", "spools"]).output
    assert "Kiln Business" in text and "src=cli" in text and len(servers) == 1


def test_one_printer_is_answered_for_any_signed_in_account_whatever_the_plan(db, plan, servers, monkeypatch):
    """With one printer the plan is never checked: a signed-in account asks,
    a signed-out install is told once that a free account adds it, and
    nothing leaves."""
    monkeypatch.setattr("kiln.material_inventory.registered_machines", lambda: 1)
    plan(FREE)
    monkeypatch.setattr("kiln.material_inventory._signed_in", lambda: True)
    out = srv.list_spools()
    assert out["spool_tracking"] == TRACKED and "spool_tracking_note" not in out and len(servers) == 1

    monkeypatch.setattr("kiln.material_inventory._signed_in", lambda: False)
    reset_spoken_keys()
    first = srv.list_spools()
    assert first["spool_tracking_note"].startswith("Sign in to your free Kiln account")
    assert "Kiln Business" not in first["spool_tracking_note"] and len(servers) == 1
    assert "spool_tracking_note" not in srv.list_spools()


def test_only_the_prints_of_the_days_asked_leave(db, plan, servers):
    """A print older than the window asked is never sent."""
    import time

    _printed(db, "start:a1:2", "old.gcode", ["; filament used [g] = 99.0"])
    db._conn.execute("UPDATE print_outcomes SET created_at = ? WHERE file_name = 'old.gcode'",
                     (time.time() - 40 * 86400,))
    db._conn.commit()
    plan(BUSINESS)
    srv.list_spools(days=30)
    sent = servers[-1]["history"]
    assert all(row["material_grams"] != 99.0 for row in sent) and len(sent) == 1
    srv.list_spools(days=60)
    assert len(servers[-1]["history"]) == 2
