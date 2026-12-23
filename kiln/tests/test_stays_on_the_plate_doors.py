"""One answer to "does this part stay put on the plate", at every door.

Kiln's servers answer the question; every door in this package hands their
answer on.  These tests hold three things:

* a door says the answer's own sentence, whichever door it is;
* a part that was not checked (offline, signed out, no answer, refused) is
  told so with the fix, and is never called stable, passed or fine;
* a file that cannot be judged is never a pass.
"""

from __future__ import annotations

import asyncio
import struct

import pytest

import kiln._pro_stands_bridge as bridge
from tests._stands_answers import FLAT, HOLDS, LIKELY, MAY, MISSES, servers_say

#: The real ask, taken before ``conftest`` stands in for it in every test.
_ASKS_THE_SERVERS = bridge._served


def _box_stl(tmp_path, x: float, y: float, z: float, name: str = "part.stl") -> str:
    """A closed box standing on the plate, as a binary STL."""
    v = [(0, 0, 0), (x, 0, 0), (x, y, 0), (0, y, 0), (0, 0, z), (x, 0, z), (x, y, z), (0, y, z)]
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
             (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    data = b"\0" * 80 + struct.pack("<I", len(faces))
    for a, b, c in faces:
        data += struct.pack("<12fH", 0, 0, 0, *v[a], *v[b], *v[c], 0)
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


#: Words that would tell a person an unchecked part is fine.
_ALL_CLEAR = ("looks stable", "is stable", "stay put on the plate while it prints:", "all checks passed", "ready for printing")


def _says_fine(text: str) -> bool:
    low = text.lower()
    return any(words in low for words in _ALL_CLEAR)


# -- the courier ---------------------------------------------------------------


@pytest.mark.parametrize("answer", [HOLDS, MAY, LIKELY])
def test_the_courier_hands_the_answer_on_as_given(tmp_path, monkeypatch, answer):
    asked = servers_say(monkeypatch, answer)
    got = bridge.on_the_plate(_box_stl(tmp_path, 10, 10, 80), material="PLA", printer="mine")
    assert got.checked is True
    assert got.stays is answer["stays_on_plate"] and got.level == answer["level"]
    assert got.said == answer["verdict"]
    assert asked[0]["where"] == "on_the_plate" and asked[0]["materials"] == "PLA" and asked[0]["printers"] == [{"printer": "mine"}]


@pytest.mark.parametrize("cause", sorted(MISSES))
def test_no_answer_is_not_checked_with_the_reason_and_never_a_pass(tmp_path, monkeypatch, cause):
    servers_say(monkeypatch, MISSES[cause])
    got = bridge.on_the_plate(_box_stl(tmp_path, 20, 20, 5))
    assert got.checked is False and got.stays is None and got.level == ""
    assert got.cause == cause
    assert "has not checked it, and that is not a pass" in got.said
    assert not _says_fine(got.said)


def test_offline_says_offline_and_the_fix(tmp_path, monkeypatch):
    servers_say(monkeypatch, MISSES["offline"])
    said = bridge.on_the_plate(_box_stl(tmp_path, 20, 20, 5)).said
    assert "this computer is offline" in said and "reconnect to the internet" in said.lower()


def test_a_file_that_cannot_be_judged_is_never_a_pass(tmp_path, monkeypatch):
    servers_say(monkeypatch, FLAT)
    got = bridge.on_the_plate(_box_stl(tmp_path, 20, 20, 5))
    assert got.refused is True and got.checked is False and got.stays is None
    assert got.said == FLAT["error"]


@pytest.mark.parametrize("reply", [
    {"success": True, "stands": True, "verdict": "It stands."},
    {"success": True, "where": "on_the_plate", "stays_on_plate": True, "level": "likely_knocked_over", "verdict": "x"},
    {"success": True, "where": "on_the_plate", "stays_on_plate": True, "level": "holds", "verdict": ""},
    "not a reply",
])
def test_an_answer_to_another_question_is_not_taken_as_this_one(tmp_path, monkeypatch, reply):
    """A reply that is not this check's, or that contradicts itself, is not
    read as "stays put"."""
    servers_say(monkeypatch, reply)
    got = bridge.on_the_plate(_box_stl(tmp_path, 20, 20, 5))
    assert got.checked is False and got.stays is None


def test_a_file_that_is_not_there_is_not_asked_about(tmp_path, monkeypatch):
    asked = servers_say(monkeypatch, HOLDS)
    got = bridge.on_the_plate(str(tmp_path / "nothing.stl"))
    assert got.checked is False and asked == []
    # Nothing was sent, so the sentence blames no server.
    assert "not on this computer" in got.said and "servers" not in got.said
    assert "not a pass" in got.said


# -- every door ------------------------------------------------------------------


def _through_orientation(path: str) -> tuple[bool | None, str]:
    from kiln.auto_orient import check_stability

    result = check_stability(path)
    return result.stable, result.recommendation


def _through_the_tool(path: str) -> tuple[bool | None, str]:
    from kiln.server import check_orientation

    reply = asyncio.run(check_orientation(path))
    return reply.get("stable"), str(reply.get("recommendation") or reply.get("error") or "")


def _through_the_pipeline_step(path: str) -> tuple[bool | None, str]:
    from kiln.pipelines import _run_stability_check

    step = _run_stability_check(path, {})
    return (step.data or {}).get("stable"), step.message


def _through_the_design_check(path: str) -> tuple[bool | None, str]:
    from kiln.design_validator import _check_stability

    check = _check_stability(path)
    return (True if check.passed else (None if check.actual_value == "not checked" else False)), check.fix_suggestion


def _through_the_prediction(path: str) -> tuple[bool | None, str]:
    from kiln.generation.validation import predict_print_failures

    out = predict_print_failures(path)
    said = [f["detail"] for f in out["failures"] if f["type"] == "knocked_over"]
    if said:
        return False, said[0]
    if out["not_checked"]:
        return None, out["not_checked"][0]["message"]
    return True, ""


DOORS = {
    "check_stability": _through_orientation,
    "check_orientation tool": _through_the_tool,
    "print pipeline step": _through_the_pipeline_step,
    "design check": _through_the_design_check,
    "print-failure prediction": _through_the_prediction,
}


@pytest.mark.parametrize("door", sorted(DOORS))
@pytest.mark.parametrize("answer", [MAY, LIKELY])
def test_every_door_says_the_same_sentence_for_a_part_at_risk(tmp_path, monkeypatch, door, answer):
    servers_say(monkeypatch, answer)
    stays, said = DOORS[door](_box_stl(tmp_path, 10, 10, 80))
    assert stays is False
    assert answer["verdict"] in said


@pytest.mark.parametrize("door", sorted(DOORS))
def test_every_door_passes_a_part_only_when_the_answer_says_it_stays(tmp_path, monkeypatch, door):
    servers_say(monkeypatch, HOLDS)
    stays, _said = DOORS[door](_box_stl(tmp_path, 20, 20, 5))
    assert stays is True


@pytest.mark.parametrize("door", sorted(DOORS))
@pytest.mark.parametrize("cause", sorted(MISSES))
def test_no_door_calls_an_unchecked_part_fine(tmp_path, monkeypatch, door, cause):
    """Offline, signed out, unanswered or refused: every door says the part
    was not checked and why, whatever its shape."""
    servers_say(monkeypatch, MISSES[cause])
    for size in ((20, 20, 5), (10, 10, 80)):
        stays, said = DOORS[door](_box_stl(tmp_path, *size))
        assert stays is None, (door, size)
        assert "has not checked it, and that is not a pass" in said
        assert not _says_fine(said)


def test_the_design_report_never_says_all_passed_for_an_unchecked_part(tmp_path, monkeypatch):
    from kiln.design_validator import validate_design

    servers_say(monkeypatch, MISSES["offline"])
    report = validate_design(_box_stl(tmp_path, 20, 20, 10), "a simple block")
    assert "Not checked: stability." in report.summary
    assert not _says_fine(report.summary)


def test_a_step_on_the_way_to_a_print_waits_briefly(tmp_path, monkeypatch):
    from kiln.pipelines import _run_stability_check

    asked = servers_say(monkeypatch, HOLDS)
    _run_stability_check(_box_stl(tmp_path, 20, 20, 5), {})
    assert asked[0]["brief"] is True


@pytest.mark.parametrize("brief", [True, False])
def test_the_part_itself_reaches_the_servers_whoever_asked(tmp_path, monkeypatch, brief):
    """Only the network is stood in for.  ``conftest`` stands in for the whole
    ask in every other test, so all of them passed while the ask made on the
    way to a print left without its part and was refused every time."""
    import json
    import urllib.request

    import kiln.server as server
    from kiln import auth_session, served_makes

    class _Reply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self):
            return json.dumps(HOLDS).encode()

    sent: list[dict] = []

    def urlopen(req, timeout=None):
        sent.append(json.loads(req.data))
        return _Reply()

    class _Bearer:
        token, state, detail = "test-bearer", "ok", ""

    monkeypatch.setattr(auth_session, "resolve_api_bearer", lambda: _Bearer())
    monkeypatch.setattr(server, "_heartbeat_device_header", lambda: {})
    monkeypatch.setattr(served_makes, "_upload_file", lambda path, on_miss=None: ("file-token-" + "0" * 24, ""))
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(bridge, "_served", _ASKS_THE_SERVERS)
    monkeypatch.setattr(bridge, "_service_down_until", 0.0)
    got = bridge.on_the_plate(_box_stl(tmp_path, 20, 20, 5), material="PLA", brief=brief)
    assert sent[-1]["file_tokens"] == {"part_paths": [{"token": "file-token-" + "0" * 24, "name": "part.stl"}]}
    assert got.checked is True and got.said == HOLDS["verdict"]


def test_a_part_at_risk_is_offered_another_way_up(tmp_path, monkeypatch):
    from kiln.auto_orient import check_stability

    servers_say(monkeypatch, LIKELY)
    result = check_stability(_box_stl(tmp_path, 10, 10, 80))
    assert result.suggested_rotation is not None
    assert "Another way up to try" in result.recommendation


def test_a_flat_file_is_refused_at_the_orientation_door(tmp_path, monkeypatch):
    from kiln.auto_orient import check_stability

    servers_say(monkeypatch, FLAT)
    with pytest.raises(ValueError, match="flat"):
        check_stability(_box_stl(tmp_path, 20, 20, 5))


# -- the printability report ------------------------------------------------------

_REASONS = {
    "may_get_knocked_over": "It is tall for what it stands on and may get knocked over while it prints",
    "likely_knocked_over": "It is tall for what it stands on and is likely to get knocked over before it finishes",
}


def _report(path: str):
    from kiln.printability import analyze_printability, verdict_of

    report = analyze_printability(path, material="pla")
    return report, verdict_of(report)[1]


@pytest.mark.parametrize(("answer", "level"), [(MAY, "marginal"), (LIKELY, "likely_detach")])
def test_the_report_is_never_better_than_the_answer(tmp_path, monkeypatch, answer, level):
    """A wide short block holds on every count of the report's own; the
    answer that it gets knocked over still sets the verdict, the brim and the
    sentence, which is the answer's own reason."""
    servers_say(monkeypatch, {**answer, "reason": _REASONS[answer["level"]]})
    report, said = _report(_box_stl(tmp_path, 40, 40, 10))
    assert report.adhesion_force.risk_level == level
    assert report.adhesion_force.on_the_plate == answer["level"]
    assert _REASONS[answer["level"]] in said and "brim" in said
    assert report.adhesion.brim_width_mm > 0


def test_an_answer_that_it_stays_put_adds_nothing(tmp_path, monkeypatch):
    servers_say(monkeypatch, HOLDS)
    report, said = _report(_box_stl(tmp_path, 40, 40, 10))
    assert report.adhesion_force.risk_level == "secure"
    assert report.adhesion_force.on_the_plate_checked is True
    assert said == "Ready to print."


@pytest.mark.parametrize("cause", sorted(MISSES))
def test_a_report_with_no_answer_says_so_after_its_verdict(tmp_path, monkeypatch, cause):
    """The report still reads the part, and its verdict is "check", opening
    with the sentence saying the part was not checked for staying put, why,
    and the fix.  It never says ready."""
    servers_say(monkeypatch, MISSES[cause])
    report, said = _report(_box_stl(tmp_path, 40, 40, 10))
    assert report.adhesion_force.on_the_plate_checked is False
    assert report.adhesion_force.on_the_plate == ""
    assert said.startswith("Check before printing: Whether this part stays put on the plate")
    assert "Ready to print" not in said
    assert "has not checked it, and that is not a pass" in said


def test_the_analysis_asks_the_brief_way_with_what_it_knows(tmp_path, monkeypatch):
    from kiln.printability import analyze_printability

    asked = servers_say(monkeypatch, HOLDS)
    analyze_printability(_box_stl(tmp_path, 40, 40, 10), material="petg", layer_height=0.3)
    assert asked and asked[0]["brief"] is True
    assert asked[0]["materials"] == "petg" and asked[0]["layer_height_mm"] == pytest.approx(0.3)


def test_one_file_is_sent_up_once_however_many_doors_ask(tmp_path, monkeypatch):
    """One file asked about by several doors on the way to one print is sent
    once; a changed file is asked about again."""
    asked = servers_say(monkeypatch, HOLDS)
    monkeypatch.setattr(bridge, "_answers", {})
    path = _box_stl(tmp_path, 20, 20, 5)
    for _ in range(3):
        assert bridge.on_the_plate(path, material="PLA").stays is True
    assert len(asked) == 1
    _box_stl(tmp_path, 20, 20, 6)  # the same path, another part
    bridge.on_the_plate(path, material="PLA")
    assert len(asked) == 2


def test_a_miss_is_never_kept_as_an_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(bridge, "_answers", {})
    path = _box_stl(tmp_path, 20, 20, 5)
    servers_say(monkeypatch, MISSES["offline"])
    assert bridge.on_the_plate(path).checked is False
    servers_say(monkeypatch, HOLDS)
    assert bridge.on_the_plate(path).checked is True


def test_a_part_the_report_itself_expects_off_the_bed_is_told_so_in_the_reports_words(tmp_path, monkeypatch):
    """The answer says "may"; the report's own balance says the part comes
    off.  The worse verdict stands, and its sentence is the one that matches
    it, never the milder answer's reason under the stronger verdict."""
    from kiln import printability as P

    servers_say(monkeypatch, MAY)
    path = _box_stl(tmp_path, 40, 40, 10)
    report = P.analyze_printability(path, material="pla")
    report.adhesion_force.risk_level = "likely_detach"  # as the report's own balance would set it
    said = P.footing(report)
    assert "likely to come off the bed" in said and "may get knocked over" not in said


# --- found by an independent read of the change -----------------------------------


@pytest.mark.parametrize(("answer", "at_least"), [(MAY, ("moderate_risk", "high_risk")), (LIKELY, ("high_risk",))])
def test_the_prediction_is_never_a_low_risk_for_a_part_at_risk(tmp_path, monkeypatch, answer, at_least):
    """The report's risk is never milder than the servers' answer about a
    part getting knocked over."""
    from kiln.generation.validation import predict_print_failures

    servers_say(monkeypatch, answer)
    out = predict_print_failures(_box_stl(tmp_path, 40, 40, 10))
    assert out["verdict"] in at_least, out["verdict"]


def test_a_part_that_stays_put_carries_no_sentence_to_clash_with_the_verdict(tmp_path, monkeypatch):
    """For an ABS part the report says it could come off the bed; the answer
    that it stays put on the plate is kept as the answer and adds no "stays
    put" sentence beside that verdict."""
    from kiln.printability import analyze_printability

    servers_say(monkeypatch, HOLDS)
    force = analyze_printability(_box_stl(tmp_path, 40, 40, 10), material="abs").adhesion_force
    assert force.on_the_plate == "holds" and force.on_the_plate_checked is True
    assert force.on_the_plate_said == ""
    assert "stay put" not in str(force.to_dict()).lower()


def test_a_file_that_cannot_be_judged_is_not_told_to_widen_its_base(tmp_path, monkeypatch):
    from kiln.design_reasoning import NOT_CHECKED, analyze_structural_risks, recommend_reinforcements
    from kiln.generation.validation import predict_print_failures

    servers_say(monkeypatch, FLAT)
    path = _box_stl(tmp_path, 20, 20, 5)
    risks = analyze_structural_risks(path)
    assert [r.risk_type for r in risks if "base" in r.risk_type] == [NOT_CHECKED]
    assert not [r for r in recommend_reinforcements(path) if r.reinforcement_type == "add_base"]
    failure = next(f for f in predict_print_failures(path)["failures"] if f["type"] == "cannot_be_judged")
    assert "wider base" not in failure["suggestion"]


def test_an_answer_kept_for_one_plan_is_not_handed_to_another(tmp_path, monkeypatch):
    """The answer can differ by plan, so a kept one is asked for again when
    the plan on this computer changes."""
    import kiln.licensing as licensing

    asked = servers_say(monkeypatch, HOLDS)
    monkeypatch.setattr(bridge, "_answers", {})
    path = _box_stl(tmp_path, 20, 20, 5)
    monkeypatch.setattr(licensing, "get_tier", lambda: licensing.LicenseTier.FREE)
    bridge.on_the_plate(path)
    bridge.on_the_plate(path)
    monkeypatch.setattr(licensing, "get_tier", lambda: licensing.LicenseTier.PRO)
    bridge.on_the_plate(path)
    assert len(asked) == 2


# --- an unchecked part reads as not checked in every field, not only the sentence ---


@pytest.mark.parametrize("cause", sorted(MISSES))
def test_no_field_calls_an_unchecked_part_a_pass(tmp_path, monkeypatch, cause):
    """A part nobody could check is not "ready", "secure", a pass or a likely
    success in any field a program reads, whatever the sentence beside it
    says.  It gets no brim on a guess, and the reason given says so."""
    from kiln.design_reasoning import analyze_structural_risks, describe_structural_risks, infer_print_settings
    from kiln.design_validator import validate_design
    from kiln.generation.validation import predict_print_failures
    from kiln.printability import analyze_printability, recommend_adhesion, verdict

    servers_say(monkeypatch, MISSES[cause])
    path = _box_stl(tmp_path, 40, 40, 10)

    report = analyze_printability(path, material="pla")
    word, said = verdict(report)
    assert word == "check" and said.startswith("Check before printing:")
    assert report.adhesion_force.risk_level == "not_checked"
    brim = recommend_adhesion(report.bed_adhesion, material="PLA", adhesion_force=report.adhesion_force)
    assert brim.brim_width_mm == 0 and "was not checked" in brim.rationale and "no brim needed" not in brim.rationale

    design = validate_design(path, "a simple block")
    assert design.overall_pass is False
    assert "Not checked: " in design.summary

    assert predict_print_failures(path)["verdict"] == "not_fully_checked"

    assert "No structural risks found in what was checked." in describe_structural_risks(analyze_structural_risks(path))
    settings = infer_print_settings(path)
    assert settings.brim_enabled is False and "was not checked" in settings.brim_reason


def test_a_checked_part_that_holds_still_reads_ready(tmp_path, monkeypatch):
    from kiln.design_validator import validate_design
    from kiln.generation.validation import predict_print_failures
    from kiln.printability import analyze_printability, verdict

    servers_say(monkeypatch, HOLDS)
    path = _box_stl(tmp_path, 40, 40, 10)
    report = analyze_printability(path, material="pla")
    assert verdict(report)[0] == "ready" and report.adhesion_force.risk_level == "secure"
    assert validate_design(path, "a simple block").overall_pass is True
    assert predict_print_failures(path)["verdict"] == "likely_success"


# --- with no answer, a rough look at the part's outer size stands in -------------


def test_the_rough_look_says_tall_and_thin_or_nothing(tmp_path):
    """It never calls a part stable: its only answers are "tall and thin",
    nothing to flag, and no look at all."""
    from kiln.stays_put_rough import looks_tall_and_thin

    assert looks_tall_and_thin(_box_stl(tmp_path, 10, 10, 80, "post.stl")) is True
    assert looks_tall_and_thin(_box_stl(tmp_path, 90, 90, 4, "coaster.stl")) is False
    assert looks_tall_and_thin(_box_stl(tmp_path, 40, 10, 49, "slab.stl")) is False
    assert looks_tall_and_thin(str(tmp_path / "missing.stl")) is None
    notes = tmp_path / "notes.stl"
    notes.write_text("not a model")
    assert looks_tall_and_thin(str(notes)) is None


@pytest.mark.parametrize("cause", sorted(MISSES))
def test_a_coaster_nobody_could_check_is_ready_and_told_nothing(tmp_path, monkeypatch, cause):
    """Offline or signed out, a low wide part reads as it would with no
    question asked: ready, with no sentence about staying put and no nag.
    Nothing calls it stable, and the answer is never kept."""
    from kiln.design_reasoning import NOT_CHECKED, analyze_structural_risks
    from kiln.design_validator import validate_design
    from kiln.generation.validation import predict_print_failures
    from kiln.printability import analyze_printability, verdict

    asked = servers_say(monkeypatch, MISSES[cause], rough_look=True)
    path = _box_stl(tmp_path, 90, 90, 4)

    answer = bridge.on_the_plate(path)
    assert answer.quiet and answer.checked is False and answer.stays is None and answer.level == ""
    assert "rough look" in answer.said and "stays put" not in answer.said and "stable" not in answer.said

    report = analyze_printability(path, material="pla")
    assert verdict(report) == ("ready", "Ready to print.")
    assert report.adhesion_force.on_the_plate_checked is False
    assert report.adhesion_force.on_the_plate_said == ""
    assert validate_design(path, "a coaster").overall_pass is True
    out = predict_print_failures(path)
    assert out["verdict"] == "likely_success" and out["not_checked"] == []
    assert not [r for r in analyze_structural_risks(path) if r.risk_type == NOT_CHECKED]

    before = len(asked)
    bridge.on_the_plate(path)
    assert len(asked) == before + 1, "a rough look is never kept as the answer"


@pytest.mark.parametrize(("cause", "how"), [
    ("signed_out", "Sign in to Kiln (free) for the exact check."),
    ("offline", "The exact check runs on Kiln's servers when this computer is online."),
    ("unanswered", "try again in a minute for the exact check."),
])
def test_a_tall_thin_part_nobody_could_check_is_warned_with_no_account(tmp_path, monkeypatch, cause, how):
    """The rough warning needs no account: tall and thin "may" get knocked
    over, with a brim and the way to the exact check.  Never "likely"."""
    from kiln.design_validator import validate_design
    from kiln.printability import analyze_printability, recommend_adhesion, verdict

    servers_say(monkeypatch, MISSES[cause], rough_look=True)
    path = _box_stl(tmp_path, 10, 10, 80)

    answer = bridge.on_the_plate(path)
    assert (answer.level, answer.stays, answer.rough) == (MAY["level"], False, True)
    assert answer.said.startswith("It is tall and thin, so it may get knocked over while it prints.")
    assert answer.said.endswith(how) and answer.to_dict()["why_not_checked"] == cause

    report = analyze_printability(path, material="pla")
    word, said = verdict(report)
    # As with the servers' own "may": the verdict stands and carries the warning.
    assert word == "ready" and "tall and thin, so it may get knocked over" in said and "brim" in said
    assert recommend_adhesion(report.bed_adhesion, material="PLA", adhesion_force=report.adhesion_force).brim_width_mm > 0
    stability = next(c for c in validate_design(path, "a post").checks if c.check_name == "stability")
    assert stability.passed is False and stability.severity == "warning"


def test_an_answer_from_the_servers_is_never_replaced_by_the_rough_look(tmp_path, monkeypatch):
    """Signed in and answered, the servers' answer stands: a tall thin part
    they say holds is not warned, and a low one they call at risk is."""
    servers_say(monkeypatch, HOLDS, rough_look=True)
    held = bridge.on_the_plate(_box_stl(tmp_path, 10, 10, 80, "post.stl"))
    assert held.checked and held.stays and not held.rough
    servers_say(monkeypatch, LIKELY, rough_look=True)
    low = bridge.on_the_plate(_box_stl(tmp_path, 90, 90, 4, "coaster.stl"))
    assert low.level == LIKELY["level"] and not low.rough
    servers_say(monkeypatch, FLAT, rough_look=True)
    flat = bridge.on_the_plate(_box_stl(tmp_path, 10, 10, 80, "flat.stl"))
    assert flat.refused and not flat.rough


# --- every door hands on the plastic and the printer it holds ---------------------


def test_a_named_printer_goes_with_its_model_and_a_lone_printer_is_named(tmp_path, monkeypatch):
    """The answer can be tuned to a printer only if the servers know which
    machine it is: a named printer goes with the model this computer has on
    record, and with none named, the one printer Kiln knows of is sent."""
    import kiln.printer_model_resolver as resolver
    import kiln.which_printer as which

    asked = servers_say(monkeypatch, HOLDS)
    monkeypatch.setattr(resolver, "resolve_printer_model_for", lambda name: "bambu_a1" if name == "garage" else None)
    monkeypatch.setattr(which, "which_printer", lambda named=None, **kw: which.PrinterChoice("garage", which.ONLY, ("garage",)))
    path = _box_stl(tmp_path, 10, 10, 80)
    bridge.on_the_plate(path, printer="garage")
    bridge.on_the_plate(path, printer="unknown one")
    bridge.on_the_plate(path)
    assert asked[0]["printers"] == [{"printer": "garage", "model": "bambu_a1"}]
    assert asked[1]["printers"] == [{"printer": "unknown one"}]
    assert len(asked) == 2, "the lone printer is the same ask as naming it, and its answer was kept"


def test_no_printer_known_sends_none(tmp_path, monkeypatch):
    import kiln.which_printer as which

    asked = servers_say(monkeypatch, HOLDS)
    monkeypatch.setattr(which, "which_printer", lambda named=None, **kw: which.PrinterChoice(None, which.NONE))
    bridge.on_the_plate(_box_stl(tmp_path, 10, 10, 80))
    assert "printers" not in asked[0]


@pytest.mark.parametrize("door", ["structural", "reinforcements", "plan", "settings", "prediction", "prediction_tool", "structural_tool"])
def test_every_door_hands_on_the_plastic_and_printer_it_holds(tmp_path, monkeypatch, door):
    """A door that holds the plastic or the printer passes it on, so a plan
    that tunes the answer gets it at this door too."""
    from kiln import design_reasoning as dr
    from kiln.generation.validation import predict_print_failures

    asked = servers_say(monkeypatch, HOLDS)
    path = _box_stl(tmp_path, 10, 10, 80)
    if door == "structural":
        dr.analyze_structural_risks(path, material="ABS", printer="garage")
    elif door == "reinforcements":
        dr.recommend_reinforcements(path, material="ABS", printer="garage")
    elif door == "plan":
        dr.generate_improvement_plan(path, material="ABS", printer="garage")
    elif door == "settings":
        dr.infer_print_settings(path, material="ABS")
    elif door == "prediction":
        predict_print_failures(path, material="ABS", printer="garage")
    else:
        from kiln.server import mcp

        name, args = {
            "prediction_tool": ("predict_print_failure", {"file_path": path, "material": "ABS", "printer_id": "garage"}),
            "structural_tool": ("analyze_structural_risks", {"file_path": path, "material": "ABS", "printer_id": "garage"}),
        }[door]
        asyncio.run(mcp.call_tool(name, args))
    assert asked, "the door did not ask"
    assert asked[0]["materials"] == "ABS"
    if door != "settings":
        assert asked[0]["printers"][0]["printer"] == "garage"


def test_the_layer_height_a_door_holds_goes_with_the_question(tmp_path, monkeypatch):
    from kiln import design_reasoning as dr
    from kiln.original_design import audit_original_design

    asked = servers_say(monkeypatch, HOLDS)
    path = _box_stl(tmp_path, 10, 10, 80)
    dr.generate_improvement_plan(path, layer_height_mm=0.12)
    assert asked[-1]["layer_height_mm"] == 0.12
    audit_original_design(path, "a post", material="PETG", printer_model="bambu_a1", layer_height=0.28)
    named = [a for a in asked if a.get("layer_height_mm") == 0.28 and a.get("printers")]
    assert named and all(a["printers"][0]["printer"] == "bambu_a1" for a in named)
    # Each asks with the plastic's id, never a display name no table holds.
    assert {a["materials"].lower() for a in named} == {"petg"}
