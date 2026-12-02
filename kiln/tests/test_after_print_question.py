"""The question a finished print can owe the person, carried and shown once.

What is pinned, against the real ``KilnDB`` and the real courier:

* a push says this computer can show a question, and the block in the
  account's answer is kept on the print row it names;
* the block is given once, in the slot of the tool that reports the ending,
  with the print's job id, printer and plastic beside it, and never again;
* a print nobody watched end is asked about through the printer's insights;
* an ending's own question comes first, and the printer's own after;
* a block that is not as Kiln's servers write it keeps nothing;
* an answer with no block, and a push that is refused, keep nothing;
* nothing is shown on Kiln's shared servers.
"""

from __future__ import annotations

import json

import pytest

from kiln import after_print_question, auth_session, ending_question, outcome_courier
from kiln.persistence import KilnDB

RULE = "Ask once, when they have the part in hand. Record what they say and never pick an answer for them."
CALL = ('ingest_measurement(measurement_kind="joint_fit", payload={"result": "stuck", "joint": "lid", '
        '"version_id": "v-1"}, printer_id="<the printer that printed it>", material="PLA")')


def _block(**more) -> dict:
    return {
        "about": "joints", "version_id": "v-1", "question": "Your print is done.",
        "joints": [{"joint": "lid", "question": "Try the lid: does it move freely, or is it stiff, stuck or loose?",
                    "record": {"it is stuck": CALL, "it moves freely": CALL.replace("stuck", "moved_freely")}}],
        "rule": RULE, **more,
    }


@pytest.fixture
def db(tmp_path):
    instance = KilnDB(db_path=str(tmp_path / "kiln.db"))
    yield instance
    instance.close()


@pytest.fixture
def signed_in(monkeypatch):
    monkeypatch.setattr(
        auth_session, "resolve_api_bearer",
        lambda *a, **k: auth_session.ApiBearer(token="tok", state="license"),
    )


@pytest.fixture
def account(monkeypatch):
    """The account's side of a push: what it was sent, and the block it
    answers with for the first row (set ``account["ask"]``)."""
    state: dict = {"calls": [], "ask": _block(), "refuse": False}

    def fake_request(tool, method, path, body=None, **kw):
        if path == "/api/cloud/user/prefs":
            return {"status": "success", "print_history": "account"}
        state["calls"].append(body)
        if state["refuse"]:
            return {"status": "error", "success": False, "code": "STORE_UNAVAILABLE"}
        rows = (body or {}).get("rows") or []
        answer = {"status": "success", "success": True,
                  "kept": [r["source_job_id"] for r in rows], "held": [], "refused": 0}
        if state["ask"] is not None and rows:
            answer["ask"] = {"job": rows[0]["source_job_id"], **state["ask"]}
        return answer

    import kiln.history_courier as hc

    monkeypatch.setattr(hc, "_request", fake_request)
    monkeypatch.setattr(outcome_courier, "_kept_here", lambda rows: set())
    return state


def _print(db, job="start:a1:1", outcome="success", printer="Shop A1"):
    db.open_pending_outcome(
        job_id=job, printer_name=printer, file_name="box.3mf", material_type="PLA",
        identity={"version_id": "v-1", "design_id": "d-1", "machine_fingerprint": "serial:01P00A123456789",
                  "printer_model": "bambu_a1", "nozzle_diameter_mm": 0.4},
    )
    db.save_print_outcome({"job_id": job, "printer_name": printer, "outcome": outcome, "determined_by": "observed"})


def _ending(db, printer="Shop A1", **more) -> dict:
    """A finished print's reply, as a door that reports the ending builds it."""
    import kiln.persistence as persistence

    held = persistence._db
    persistence._db = db
    try:
        return ending_question.attach({"success": True, "outcome": "completed"}, printer,
                                      ending_can_owe=False, **more)
    finally:
        persistence._db = held


@pytest.fixture(autouse=True)
def this_db_is_open(db, monkeypatch):
    import kiln.persistence as persistence

    monkeypatch.setattr(persistence, "db_if_open", lambda: db)
    monkeypatch.setattr(persistence, "get_db", lambda: db)


def test_the_push_says_it_can_show_one_and_the_block_is_kept_and_given_once(db, signed_in, account):
    _print(db)
    assert outcome_courier.push_owed(db=db)["sent"] == 1
    (body,) = account["calls"]
    assert body[after_print_question.REQUEST_KEY] is True
    out = _ending(db)
    ask = out["ask_the_person"]
    assert ask["about"] == "joints" and ask["question"] == "Your print is done."
    assert ask["joints"][0]["question"] == "Try the lid: does it move freely, or is it stiff, stuck or loose?"
    assert ask["joints"][0]["record"]["it is stuck"] == CALL, "the call is the servers' own, unchanged"
    # The print's own facts ride beside it, so the call can be filled in.
    assert (ask["job_id"], ask["printer_id"], ask["material"]) == ("start:a1:1", "Shop A1", "PLA")
    assert ask["rule"] == RULE
    # Given once.
    assert "ask_the_person" not in _ending(db)
    assert after_print_question.listed("Shop A1", db=db) == []


def test_a_print_nobody_watched_end_is_asked_about_in_the_printers_insights(db, signed_in, account):
    _print(db)
    outcome_courier.push_owed(db=db)
    (block,) = after_print_question.listed("Shop A1", db=db)
    assert block["joints"][0]["joint"] == "lid" and block["job_id"] == "start:a1:1"
    assert after_print_question.listed("Shop A1", db=db) == [], "given once"
    assert "ask_the_person" not in _ending(db)


def test_a_print_that_did_not_come_out_never_shows_it(db, signed_in, account):
    _print(db, job="start:a1:2", outcome="failed")
    outcome_courier.push_owed(db=db)
    out = ending_question.attach({"success": True, "outcome": "failed"}, "Shop A1")
    assert out["ask_the_person"]["about"] == "stop", "the ending's own question, never the part's"
    assert after_print_question.listed("Shop A1", db=db) == []


def test_only_the_printers_newest_print_rides_the_slot(db, signed_in, account):
    _print(db, job="start:a1:1")
    outcome_courier.push_owed(db=db)
    account["ask"] = None
    _print(db, job="start:a1:2")
    outcome_courier.push_owed(db=db)
    assert "ask_the_person" not in _ending(db), "the newest print owes none; an older one is not asked in its place"
    assert len(after_print_question.listed("Shop A1", db=db)) == 1


@pytest.mark.parametrize("spoil", [
    lambda b: b.pop("rule"),
    lambda b: b.update(question=""),
    lambda b: b.update(about="Not A Word"),
    lambda b: b["joints"][0]["record"].update({"it is stuck": "rm -rf ~"}),
    lambda b: b["joints"][0].pop("record"),
    lambda b: b.update(joints=[]),
    lambda b: b.update(joints=[b["joints"][0]] * 40),
    lambda b: b["joints"][0].update(question="x" * 5000),
])
def test_a_block_not_as_the_servers_write_it_keeps_nothing(db, signed_in, account, spoil):
    block = _block()
    spoil(block)
    account["ask"] = block
    _print(db)
    assert outcome_courier.push_owed(db=db)["sent"] == 1, "the push itself still stands"
    assert "ask_the_person" not in _ending(db)
    assert after_print_question.listed("Shop A1", db=db) == []


def test_only_what_is_named_is_kept(db, signed_in, account):
    account["ask"] = _block(score=0.7, how_decided="x", joints=[{**_block()["joints"][0], "gap_mm": 0.25}])
    _print(db)
    outcome_courier.push_owed(db=db)
    text = json.dumps(_ending(db)["ask_the_person"])
    for word in ("score", "how_decided", "gap_mm"):
        assert word not in text, word


def test_a_second_block_rides_inside_the_first(db, signed_in, account):
    fit = {"about": "fit", "version_id": "v-1", "question": "Did your phone fit?", "rule": RULE,
           "record": {"it fit": 'record_thing_fit(version_id="v-1", result="fit")'}, "then": _block()}
    account["ask"] = fit
    _print(db)
    outcome_courier.push_owed(db=db)
    ask = _ending(db)["ask_the_person"]
    assert ask["about"] == "fit" and ask["then"]["about"] == "joints"
    assert "then" not in ask["then"]


def test_no_block_and_a_refused_push_keep_nothing(db, signed_in, account):
    account["ask"] = None
    _print(db)
    outcome_courier.push_owed(db=db)
    assert "ask_the_person" not in _ending(db)
    account["ask"], account["refuse"] = _block(), True
    _print(db, job="start:a1:9")
    assert outcome_courier.push_owed(db=db)["sent"] == 0
    assert "ask_the_person" not in _ending(db) and after_print_question.listed("Shop A1", db=db) == []


def test_a_block_for_a_row_this_computer_did_not_send_is_dropped(db, signed_in, account):
    _print(db)
    assert after_print_question.keep({"ask": {"job": "f" * 32, **_block()}}, db=db) is False
    assert after_print_question.keep({"ask": {"job": "not an id", **_block()}}, db=db) is False
    assert after_print_question.keep({"ask": "words"}, db=db) is False and after_print_question.keep(None, db=db) is False


def test_nothing_is_shown_on_kilns_shared_servers(db, signed_in, account, monkeypatch):
    _print(db)
    outcome_courier.push_owed(db=db)
    monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
    assert after_print_question.for_the_ending("Shop A1", db=db) is None
    assert after_print_question.listed("Shop A1", db=db) == []


# --- asked for at the print's start ------------------------------------------


@pytest.fixture
def at_start(monkeypatch):
    """The account's answer to a print's start: what it will owe."""
    state: dict = {"calls": [], "ask": _block()}

    def fake_request(tool, method, path, body=None, **kw):
        state["calls"].append((path, body))
        if path != after_print_question.OWED_PATH:
            return {"status": "success", "print_history": "account"}
        return {"status": "success", "success": True, **({"ask": state["ask"]} if state["ask"] else {})}

    import kiln.history_courier as hc

    monkeypatch.setattr(hc, "_request", fake_request)
    monkeypatch.setattr("kiln.print_keeping.account_choice", lambda: "account")
    return state


def _started(db, job="start:a1:5", printer="Shop A1"):
    return db.open_pending_outcome(
        job_id=job, printer_name=printer, file_name="box.3mf", material_type="PLA",
        identity={"version_id": "v-1", "design_id": "d-1", "printer_model": "bambu_a1"},
    )


def test_asked_at_the_start_and_given_the_moment_the_print_comes_out(db, signed_in, at_start):
    row_id = _started(db)
    got = after_print_question.ask_now(row_id, "v-1", "PLA", db=db)
    assert got == {"asked": True, "why": "kept"}, got
    ((path, body),) = [c for c in at_start["calls"] if c[0] == after_print_question.OWED_PATH]
    assert body == {"version_id": "v-1", "material": "PLA"}, "the version and the plastic word, nothing else"
    # While it prints, nothing is shown.
    assert "ask_the_person" not in _ending(db) and after_print_question.listed("Shop A1", db=db) == []
    # It comes out: the question is already here, with no push and no wait.
    db.save_print_outcome({"job_id": "start:a1:5", "printer_name": "Shop A1", "outcome": "success",
                           "determined_by": "observed"})
    ask = _ending(db)["ask_the_person"]
    assert ask["joints"][0]["question"] == "Try the lid: does it move freely, or is it stiff, stuck or loose?"
    assert "ask_the_person" not in _ending(db), "given once"


def test_a_print_that_failed_is_never_asked_what_was_fetched_for_it(db, signed_in, at_start):
    row_id = _started(db, job="start:a1:6")
    after_print_question.ask_now(row_id, "v-1", "PLA", db=db)
    db.save_print_outcome({"job_id": "start:a1:6", "printer_name": "Shop A1", "outcome": "failed",
                           "determined_by": "observed"})
    assert after_print_question.listed("Shop A1", db=db) == []


def test_nothing_is_sent_signed_out_or_with_history_kept_here(db, at_start, monkeypatch):
    row_id = _started(db, job="start:a1:7")
    monkeypatch.setattr(auth_session, "resolve_api_bearer",
                        lambda *a, **k: auth_session.ApiBearer(token="", state="none"))
    assert after_print_question.ask_now(row_id, "v-1", db=db)["why"] == "signed_out"
    monkeypatch.setattr(auth_session, "resolve_api_bearer",
                        lambda *a, **k: auth_session.ApiBearer(token="tok", state="license"))
    monkeypatch.setattr("kiln.print_keeping.account_choice", lambda: "local")
    assert after_print_question.ask_now(row_id, "v-1", db=db)["why"] == "kept_on_this_computer"
    assert [c for c in at_start["calls"] if c[0] == after_print_question.OWED_PATH] == []


def test_every_print_start_with_a_kept_version_asks(db, monkeypatch):
    """The print-start chokepoint asks for every print of a kept version,
    and never for a file that is no kept design."""
    from kiln import auto_record_hook

    asked: list = []
    monkeypatch.setattr(after_print_question, "ask_at_start", lambda *a, **k: asked.append(a))
    auto_record_hook.open_pending_outcome("Shop A1", "box.3mf", material_type="PLA",
                                          identity={"version_id": "v-1"})
    auto_record_hook.open_pending_outcome("Shop A1", "other.gcode", material_type="PLA", identity={})
    assert [(a[1], a[2]) for a in asked] == [("v-1", "PLA")], asked
