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
    "history": {"printer_name", "material_type", "status", "started_at", "completed_at",
                "material_grams", "material_basis", "material_grams_by_extruder"},
}

#: What the servers answer, as Kiln's servers shape it.
TRACKED = {"period_days": 30, "spools": [{"spool_id": "s1", "remaining_grams": 880.0}], "materials": [],
           "part_costs": [], "prints": {"with_grams": 1, "without_grams": 0, "not_on_a_tracked_spool": 0},
           "note": "Estimates from the print records."}


@pytest.fixture()
def db(tmp_path, monkeypatch):
    db = KilnDB(str(tmp_path / "spools.db"))
    db.save_spool({"id": "s1", "material_type": "PLA", "color": "red", "brand": "Acme", "weight_grams": 1000.0,
                   "remaining_grams": 900.0, "cost_usd": 20.0, "notes": "kilntest private note"})
    db.save_material("a1", 0, "PLA", color="red", spool_id="s1", remaining_grams=900.0)
    db.save_print_record({"job_id": "j1", "printer_name": "a1", "file_name": "/home/kilntest/secret-part.gcode",
                          "status": "completed", "material_type": "PLA", "started_at": 5.0, "completed_at": 9.0,
                          "notes": "kilntest print note",
                          "metadata": {"material_grams": 12.5, "material_basis": "slicer", "kilntest": "private",
                                       "filament_used_mm": 4000.0}})
    monkeypatch.setattr(srv, "get_db", lambda: db)
    monkeypatch.setattr(srv, "_material_tracker", MaterialTracker(db=db))
    # A kiln-pro on this computer is never what these measure.
    monkeypatch.setitem(sys.modules, "kiln_pro.fleet_materials", None)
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
    assert asked["spools"][0]["cost_usd"] == 20.0 and asked["loaded"][0]["loaded_at"] > 0
    text = json.dumps(servers)
    for private in ("kilntest private note", "kilntest print note", "secret-part", "kilntest\": \"private",
                    "filament_used_mm"):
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
    assert note.startswith("Every spool across your machines") and "Kiln Business" in note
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
    assert out["spool_tracking_note"] and "one printer" in out["spool_tracking_note"]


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


def test_a_print_record_s_grams_are_read_where_the_record_keeps_them():
    from kiln.material_inventory import _print_rows

    class _Db:
        @staticmethod
        def list_print_history(limit):
            return [
                {"printer_name": "a1", "material_type": "PLA", "status": "completed", "started_at": 1.0,
                 "completed_at": 2.0, "material_grams": 3.25, "material_basis": "maker",
                 "metadata": {"material_grams": 99.0}},
                {"printer_name": "b2", "material_type": "PETG", "status": "failed", "started_at": None,
                 "completed_at": 3.0, "metadata": {"material_grams_by_extruder": [1.0, 2.0],
                                                   "material_basis": "unknown"}},
            ]

    first, second = _print_rows(_Db())
    assert (first["material_grams"], first["material_basis"]) == (3.25, "maker")
    assert second["material_grams"] is None and second["material_basis"] == "unknown"
    assert second["material_grams_by_extruder"] == [1.0, 2.0]


def test_the_spool_question_never_answers_for_one_named_printer(db):
    from kiln.material_inventory import inventory_answer

    with pytest.raises(ValueError, match="one named printer"):
        inventory_answer("spools", db, feature="Spool tracking", printer_name="a1", days=30)


def test_a_print_kiln_started_is_counted_from_its_own_record(tmp_path):
    """The grams a start wrote onto the print's own row (kiln.material_used)
    reach the spool question, joined by the job, with each extruder's grams
    as a list."""
    from kiln import material_used
    from kiln.material_inventory import _print_rows
    from kiln.persistence import KilnDB

    db = KilnDB(db_path=str(tmp_path / "own.db"))
    try:
        db.open_pending_outcome(job_id="j1", printer_name="a1", file_name="part.gcode")
        db.set_outcome_material("j1", material_used.read(
            ["; filament used [g] = 30.00, 12.50", "; filament_type = PLA;PETG"]))
        db.save_print_record({"job_id": "j1", "printer_name": "a1", "file_name": "part.gcode",
                              "material_type": "PLA", "status": "completed", "started_at": 1.0,
                              "completed_at": 2.0})
        db.save_print_record({"job_id": "j2", "printer_name": "a1", "file_name": "other.gcode",
                              "status": "completed", "started_at": 3.0, "completed_at": 4.0})
        rows = {r["started_at"]: r for r in _print_rows(db)}
    finally:
        db.close()
    assert (rows[1.0]["material_grams"], rows[1.0]["material_basis"]) == (42.5, "slicer")
    assert rows[1.0]["material_grams_by_extruder"] == [30.0, 12.5]
    assert rows[3.0]["material_grams"] is None and rows[3.0]["material_basis"] is None
