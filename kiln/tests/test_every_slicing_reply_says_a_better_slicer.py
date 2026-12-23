"""When another slicer here would suit the job better, the person hears it, whichever tool they used.

Kiln's servers are asked once per slice made with a slicer the person chose
(``tests/test_slicer_advice.py``).  Here every tool that slices is called the
way a connected app calls it (``tests/_slicing_doors_bench.py``), and its
reply is read:

* the sentence ends the reply's message, once, and ``slicer_advice`` sits at
  its top beside ``slicer_choice``, and it is nowhere else in the reply;
* nothing is said for a slicer nobody chose, or on a refusal;
* a sliced plate that waits for the person's yes carries it beside those
  words, never in them, and the question itself never holds it;
* of several slices in one reply, one sentence is said, the first;
* a sentence about the printer is said once, by the first reply that says it:
  a print that was refused, and a plate nobody was there for, use up nothing.
"""

from __future__ import annotations

import json
import struct
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kiln import print_signoff, server, slicer, slicer_choice
from kiln.printers.bambu import CodedPrintResult
from kiln.printers.base import PrintResult
from kiln.slicer import SlicerError, SliceResult
from kiln.slicer_profiles import resolve_slicer_profile
from tests._approval_bench import Machine
from tests._slicing_doors_bench import CALLS, MODEL, STARTS_OR_QUEUES, queue_turns
from tests.test_every_slicing_tool_takes_the_slicer import approved, at  # noqa: F401 -- fixtures
from tests.test_plate_placement_doors import _cube
from tests.test_the_persons_slicer import computer, person  # noqa: F401 -- fixtures

#: About this one job: said each time.
THIS_JOB = "PrusaSlicer, also on this computer, would suit this job better: say to slice it with PrusaSlicer."
#: About every print on this printer: said once.
FOR_GOOD = "Say to make Bambu Studio your default slicer for this printer."

#: Tools whose reply has no message to end, each with what it answers instead.
#: There the sentence is in ``slicer_advice``, at the reply's top.
NO_MESSAGE = {
    "estimate_print_time": "the time, the filament and the sliced file, as figures",
    "design_to_gcode_pipeline": "the files it made and the steps it took, as lists",
}

#: Tools that start the print in the same call.
STARTS = sorted(STARTS_OR_QUEUES - {"generate_and_print", "run_benchmark"})


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    """What was said to the person is kept in their own folder."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def _suggests(slicer: str, says: str, about: str = "job") -> Callable[[dict[str, Any]], dict[str, Any]]:
    return lambda job: {"slicer": slicer, "says": says, "about": about}


def _where(part: Any, sentence: str, place: str = "") -> list[str]:
    """Every place in a reply that holds *sentence*."""
    if isinstance(part, dict):
        return [found for key, value in part.items() for found in _where(value, sentence, f"{place}.{key}".strip("."))]
    if isinstance(part, list):
        return [found for number, value in enumerate(part) for found in _where(value, sentence, f"{place}[{number}]")]
    return [place] if isinstance(part, str) and sentence in part else []


# ---------------------------------------------------------------------------
# Every tool says it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", CALLS)
def test_every_tool_that_slices_ends_its_reply_with_it_once(at, approved, door):  # noqa: F811
    at.suggest = _suggests("prusaslicer", THIS_JOB)
    out = at.call(door, slicer="Orca")
    assert out["slicer_advice"] == {"slicer": "prusaslicer", "name": "PrusaSlicer", "says": THIS_JOB, "about": "job"}, out
    assert out["slicer_choice"]["name"] == "OrcaSlicer", "the slicer they named made it"
    if door in NO_MESSAGE:
        assert "message" not in out, "it has a message now: take it off NO_MESSAGE"
        assert _where(out, THIS_JOB) == ["slicer_advice.says"]
    else:
        assert out["message"].endswith(THIS_JOB) and out["message"].count(THIS_JOB) == 1, out["message"]
        assert sorted(_where(out, THIS_JOB)) == ["message", "slicer_advice.says"]


@pytest.mark.parametrize("door", CALLS)
def test_nothing_is_said_for_a_slicer_nobody_chose(at, approved, door):  # noqa: F811
    at.suggest = _suggests("orcaslicer", THIS_JOB)
    out = at.call(door)
    assert out["slicer_choice"]["why"] == "picked" and at.compared == []
    assert "slicer_advice" not in json.dumps(out, default=str) and not _where(out, THIS_JOB), out


@pytest.mark.parametrize("door", CALLS)
def test_an_answer_that_never_came_is_in_the_reply_and_not_in_its_message(at, approved, monkeypatch, door):  # noqa: F811
    monkeypatch.setattr(server, "_pro_api_call", lambda tool, **asked: (
        {"status": "error", "error": "no answer"} if tool == "slicer_advice" else at.serve(tool, **asked)
    ))
    out = at.call(door, slicer="Orca")
    assert _where(out, out["slicer_advice"]["not_read"]) == ["slicer_advice.not_read"], out


# ---------------------------------------------------------------------------
# What must not carry it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", STARTS)
def test_a_print_that_did_not_start_says_only_that_and_the_next_reply_says_it(at, approved, door):  # noqa: F811
    """A sentence said once must not be lost in a reply about something else."""
    at.suggest = _suggests("bambustudio", FOR_GOOD, "printer")
    at.shop.printer.on_start = lambda name: PrintResult(success=False, message="The printer turned the start down.")
    refused = at.call(door, slicer="Orca")
    assert refused["success"] is False and at.compared, refused
    assert "slicer_advice" not in json.dumps(refused, default=str) and not _where(refused, FOR_GOOD), refused
    at.shop.printer.on_start = None
    started = at.call(door, slicer="Orca")
    assert started["success"] is True and started["message"].endswith(FOR_GOOD), started
    again = at.call("slice_and_estimate", slicer="Orca")
    assert "slicer_advice" not in again and FOR_GOOD not in again["message"], "said once for this printer"


@pytest.mark.parametrize("door", STARTS)
def test_a_plate_that_waits_for_their_yes_carries_it_beside_those_words(at, approved, door):  # noqa: F811
    """A plate in several colors is sliced, then starts on a yes of its own."""
    waits = print_signoff.kept_for_later_refusal("bracket.gcode")
    at.shop.printer.on_start = lambda name: CodedPrintResult(success=False, code=waits["code"], message=waits["reason"])
    at.suggest = _suggests("prusaslicer", THIS_JOB)
    out = at.call(door, slicer="Orca")
    assert out["success"] is False and waits["reason"] in out["message"], out
    assert _where(out, THIS_JOB) == ["slicer_advice.says"], out


def _with_a_loose_piece(at) -> str:  # noqa: F811
    """The part, and beside it a piece hanging in the air."""
    pytest.importorskip("trimesh")
    part = Path(at.part).read_bytes()
    piece = Path(_cube(at.folder / "piece.stl", 5.0, off=(140.0, 100.0, 60.0))).read_bytes()
    both = at.folder / "loose.stl"
    both.write_bytes(part[:80] + struct.pack("<I", 24) + part[84:] + piece[84:])
    return str(both)


def _with_its_own_source(at) -> dict[str, Any]:  # noqa: F811
    from kiln.design_recipe import create_recipe, save_recipe

    folder = at.folder / "drawn"
    folder.mkdir()
    save_recipe(create_recipe("bracket", [], source_scad="cube(20);"), str(folder))
    return {"recipe_path": str(folder)}


@pytest.mark.parametrize("door, asked", [
    ("design_to_gcode_pipeline", CALLS["design_to_gcode_pipeline"]), ("rebuild_design", _with_its_own_source),
])
def test_a_part_refused_after_its_slice_says_only_why(at, approved, door, asked):  # noqa: F811
    """These two look for a piece in the air once the file is made."""
    at.part = _with_a_loose_piece(at)
    at.suggest = _suggests("prusaslicer", THIS_JOB)
    out = at.shop.call(door, **asked(at), slicer="Orca")
    assert out["code"] == "FLOATING_PIECES" and at.compared, out
    assert "slicer_advice" not in out and not _where(out, THIS_JOB), out


def test_a_design_with_a_part_that_did_not_slice_says_only_that(at, approved, monkeypatch, tmp_path):  # noqa: F811
    at.suggest = _suggests("prusaslicer", THIS_JOB)

    def _one_part_only(input_path: str, **asked: Any) -> SliceResult:
        if at.made:
            raise SlicerError("OrcaSlicer couldn't slice this part.")
        return at.slice(input_path, **asked)

    monkeypatch.setattr("kiln.slicer._slice_file", _one_part_only)
    out = at.shop.call("rebuild_design", recipe_path=_clock(tmp_path), slicer="Orca")
    assert "couldn't slice this part" in out["error"] and len(at.compared) == 1, out
    assert "slicer_advice" not in out and not _where(out, THIS_JOB), out


def test_the_question_about_a_file_never_holds_it(at):  # noqa: F811
    at.suggest = _suggests("prusaslicer", THIS_JOB)
    made = at.call("slice_model", slicer="Orca")
    assert made["message"].endswith(THIS_JOB)
    at.shop.upload(made["output_path"])
    asked = at.shop.call("start_print", file_name="bracket.gcode", printer_name="workshop")
    assert at.shop.banners and "PrusaSlicer" not in " ".join(at.shop.banners), at.shop.banners
    assert THIS_JOB not in json.dumps(asked)


# ---------------------------------------------------------------------------
# Several slices in one reply
# ---------------------------------------------------------------------------


def _clock(tmp_path: Path) -> str:
    """A design of three parts, each sliced on its own."""
    from kiln.design_recipe import create_recipe, save_recipe

    folder = tmp_path / "clock"
    folder.mkdir()
    save_recipe(create_recipe("clock", [
        {"name": name, "role": "structural", "stl_path": _cube(folder / f"{name}.stl"), "color": "white"}
        for name in ("base", "face", "hand")
    ]), str(folder))
    return str(folder)


def test_a_design_of_several_parts_says_the_first_part_that_has_one(at, approved, tmp_path):  # noqa: F811
    answers = iter([None, "first", "second"])
    at.suggest = lambda job: (said := next(answers)) and _suggests("prusaslicer", f"PrusaSlicer suits the {said} part.")(job)
    out = at.shop.call("rebuild_design", recipe_path=_clock(tmp_path), slicer="Orca")
    assert len(at.compared) == 3, out
    assert out["slicer_advice"]["says"] == "PrusaSlicer suits the first part."
    assert out["message"].endswith("PrusaSlicer suits the first part.") and "second" not in out["message"]


@pytest.mark.parametrize("about", ["job", "printer"])
def test_copies_in_colors_at_a_terminal_say_it_of_the_file_handed_over(at, monkeypatch, about):  # noqa: F811
    """The copies are sliced as one scratch plate whose own words nobody reads."""
    monkeypatch.setattr(slicer, "_one_print_faults", lambda *_a, **_k: [])
    at.suggest = _suggests("bambustudio", FOR_GOOD, about)
    profile = resolve_slicer_profile(MODEL)
    made = slicer.slice_multicolor_copies(at.part, 2, printer_id=MODEL, profile=profile, slicer_path="OrcaSlicer")
    assert len(at.compared) == 1 and made.message.count(FOR_GOOD) == 1, made.message
    assert made.slicer_advice["says"] == FOR_GOOD


def test_a_message_that_says_it_already_is_left_as_it_is():
    advice = {"slicer": "prusaslicer", "name": "PrusaSlicer", "says": THIS_JOB, "about": "job"}
    made = SliceResult(success=True, message="", slicer_advice=advice)
    for message in (f"Sliced it. {THIS_JOB}", f"Sliced it. {THIS_JOB} The print stops once, before layer 5."):
        assert slicer_choice.on_reply({"success": True, "message": message}, made, made)["message"] == message


def test_a_sentence_is_said_before_a_note_that_nothing_was_read():
    unread = {"slicer_advice": {"not_read": "Kiln didn't check whether another slicer here suits this job better."}}
    found = {"slicer_advice": {"slicer": "prusaslicer", "name": "PrusaSlicer", "says": THIS_JOB, "about": "job"}}
    out = slicer_choice.on_reply({"success": True, "message": "Done."}, unread, found)
    assert out["slicer_advice"] == found["slicer_advice"] and out["message"] == f"Done. {THIS_JOB}"


# ---------------------------------------------------------------------------
# A run of copies, and what is sliced with nobody there
# ---------------------------------------------------------------------------


def test_a_plan_says_it_before_they_say_go_one_printer_at_a_time(at, approved, monkeypatch):  # noqa: F811
    """The plan slices the part once for each model, to time it, and throws
    those files away."""
    attic = Machine()
    attic.host = "192.0.2.21"
    monkeypatch.setattr(attic, "declared_printer_model", lambda: "bambu_a1")
    server._get_registry().register("attic", attic)
    at.suggest = lambda job: {"slicer": "bambustudio", "says": f"Better on the {job['printer']}.", "about": "printer"}
    said = []
    for _ in range(3):
        at.plan_id = ""
        out = at.call("plan_multi_copy_split", slicer="Orca")
        advice = out.get("slicer_advice")
        assert out["message"].endswith(advice["says"] if advice else "submit=True."), out["message"]
        said.append(advice and advice["printer"])
    assert set(said[:2]) == {"bambu_a1", "prusa_mk4"} and said[2] is None, said
    assert len(at.compared) == 4, "each model is sliced for its time once, with one copy and with two"


def test_a_plate_sliced_with_nobody_there_keeps_it_for_whoever_asks(at, approved, monkeypatch):  # noqa: F811
    turn = queue_turns(at, monkeypatch)
    slicer_choice.set_default("OrcaSlicer")
    assert at.call("multi_copy_print", copies=6, fill=True).get("success") is True
    at.suggest = _suggests("bambustudio", FOR_GOOD, "printer")
    turn()
    plate = max(server._get_queue().list_jobs(), key=lambda job: job.created_at)
    told = [at.shop.call("job_status", job_id=plate.id).get("slicer_advice") for _ in range(2)]
    assert told[0]["says"] == FOR_GOOD and told[1] is None, told


def test_a_runs_status_says_it_beside_each_printers_plates(at, approved, monkeypatch):  # noqa: F811
    turn = queue_turns(at, monkeypatch)
    planned = at.call("plan_multi_copy_split", slicer="Orca")
    at.plan_id = planned["plan_id"]
    assert at.call("plan_multi_copy_split").get("queued")
    at.suggest = _suggests("prusaslicer", THIS_JOB)
    turn()
    row, = at.shop.call("split_plan_status", plan_id=planned["plan_id"])["progress"]["printers"]
    assert row["slicer_advice"]["says"] == THIS_JOB and row["slicer_choice"]["name"] == "OrcaSlicer", row


def test_what_an_earlier_try_said_is_not_kept_with_the_next(at, approved, monkeypatch):  # noqa: F811
    """A plate sliced again by another slicer is described by its own slice."""
    from kiln.pipelines import PipelineResult, PipelineStep
    from kiln.scheduler import JobScheduler

    queue = server._get_queue()
    job_id = queue.submit(file_name="box.stl", printer_name="workshop", submitted_by="test", metadata={
        "fill": {"model_path": at.part, "copies": 1},
        "slicer_choice": {"slicer": "orcaslicer", "name": "OrcaSlicer", "why": "default"},
        "slicer_advice": {"slicer": "prusaslicer", "name": "PrusaSlicer", "says": THIS_JOB, "about": "job"},
    })
    queue.mark_starting(job_id)
    now = {"slicer": "prusaslicer", "name": "PrusaSlicer", "why": "default"}
    step = PipelineStep(name="slice", success=True, message="", data={"slicer_choice": now})
    scheduler = JobScheduler(queue, server._get_registry(), server._get_event_bus(), poll_interval=0.1, max_retries=0)
    scheduler._finish_fill_job(queue.get_job(job_id), "workshop", PipelineResult("fill", True, steps=[step]), None)
    told = at.shop.call("job_status", job_id=job_id)
    assert told["slicer_choice"] == now and "slicer_advice" not in told, told
