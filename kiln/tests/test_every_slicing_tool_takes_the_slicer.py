"""Every tool that slices takes the slicer the person named, and says which made it.

A person names a slicer for one print, or once as their default.  Walked here
through the real tool call an app makes (``tests/_slicing_doors_bench.py``):

* the census: every registered tool whose code reaches a slice takes
  ``slicer`` and has a call on the bench, so a new one is judged the day it is
  added;
* the slicer named makes the slice, over a default, and with none named the
  default does; either way the reply says which and why, at its top;
* one that is not on this computer, named or their default, is said in plain
  words with nothing made, sent, queued or asked about;
* what may be named at a tool is ``slicer_choice.asked_for``'s to say, at every
  one of them: only its answer reaches a slice, and its no is the tool's;
* a yes given for a print covers the same print from another slicer, and a
  call Kiln offers next carries the slicer they named;
* what nobody watches uses the default by itself: a queued plate and the
  plates after it, a run across the printers, a reprint, a print sent from the
  web, a step Kiln's servers ask this computer for.  The folder watch never
  slices;
* with the real slicers installed here, the file that reaches the printer is
  the one the slicer named wrote.
"""

from __future__ import annotations

import inspect
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from kiln import plate_state, served_makes, served_steps, server, slicer, slicer_choice
from kiln.print_consent import DialogAnswer
from kiln.printers.base import PrinterStatus
from kiln.queue import JobStatus
from kiln.slicer import SlicerNotFoundError
from tests._approval_bench import PRINTER, gcode, open_shop, refusal_code, tray
from tests._slicing_doors_bench import CALLS, STARTS_OR_QUEUES, SlicingDoors, nothing_was_done, open_doors
from tests.test_plate_placement_doors import _cube
from tests.test_served_steps import _send, _step
from tests.test_slice_doors_take_the_owners_word import (  # noqa: F401 -- fixtures
    _reaches,
    no_kiln_pro_module,
    slice_doors,
)
from tests.test_the_persons_slicer import computer, person  # noqa: F401 -- fixtures

#: Tools that slice and take no ``slicer``, each with why a person cannot name
#: one there.  None today.
WITHOUT: dict[str, str] = {}

#: The doors that took a slicer, by its program's path, before they took one by name.
OLDER_NAME = frozenset({
    "slice_model", "reslice_with_overrides", "estimate_print_time", "run_reslice_and_print", "multi_copy_print",
    "multi_material_print", "multi_color_copies",
})


@pytest.fixture
def at(monkeypatch, tmp_path, computer) -> SlicingDoors:  # noqa: F811
    """Three slicers on this computer; Kiln would pick PrusaSlicer."""
    computer("PrusaSlicer", "OrcaSlicer", "BambuStudio")
    return open_doors(monkeypatch, tmp_path, computer)


@pytest.fixture
def approved(monkeypatch):
    """The person's yes is another test's."""
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")


def _sentence(out: dict[str, Any]) -> str:
    error = out.get("error")
    return str(error.get("message") if isinstance(error, dict) else error)


# ---------------------------------------------------------------------------
# The census
# ---------------------------------------------------------------------------


def _lacking(doors: dict[str, Any]) -> list[str]:
    """The slicing tools a person cannot name a slicer at."""
    return [
        name for name, fn in doors.items()
        if "slicer" not in inspect.signature(fn).parameters and name not in WITHOUT
    ]


def test_every_tool_that_slices_takes_the_slicer(slice_doors):  # noqa: F811
    assert not _lacking(slice_doors), (
        "a tool that slices must take `slicer`, pass server._resolve_slicer's answer to the slice as "
        "`slicer_path`, and hand the slice's `slicer_choice` to slicer_choice.on_reply; or say in WITHOUT why a "
        f"person cannot name a slicer there: {_lacking(slice_doors)}"
    )
    assert not set(WITHOUT) - set(slice_doors), "a row for a tool that no longer slices"


def test_a_new_tool_that_slices_and_forgets_it_is_found(slice_doors):  # noqa: F811
    def slice_my_part(input_path: str) -> dict:
        from kiln.slicer import slice_file

        return slice_file(input_path).to_dict()

    def name_my_part(input_path: str) -> dict:
        return {"name": input_path}

    found = {fn.__name__: fn for fn in (slice_my_part, name_my_part) if _reaches(fn, slicer._slice_file, {})}
    assert _lacking({**slice_doors, **found}) == ["slice_my_part"]


def test_every_tool_that_slices_is_called_here(slice_doors):  # noqa: F811
    assert set(CALLS) == set(slice_doors), "add its call to CALLS in tests/_slicing_doors_bench.py"


def test_each_says_what_the_argument_is_and_keeps_the_older_name(slice_doors):  # noqa: F811
    for name, fn in slice_doors.items():
        shape = server.mcp._tool_manager._tools[name].parameters["properties"]["slicer"]
        assert {"type": "string"} in shape["anyOf"] and shape["default"] is None, name
        said = re.search(r"\bslicer: (.+?)(?=\n\s*(?::|\w+: )|\Z)", inspect.getdoc(fn), re.DOTALL)
        words = " ".join(said[1].split()) if said else ""
        assert "by name (``\"Bambu Studio\"``)" in words and "their default" in words and "path" not in words, name
    assert {n for n, fn in slice_doors.items() if "slicer_path" in inspect.signature(fn).parameters} == OLDER_NAME


# ---------------------------------------------------------------------------
# The slicer they chose makes it, and the reply says so
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", CALLS)
def test_the_slicer_named_makes_it_over_the_default_and_the_reply_says_so(at, approved, door):
    slicer_choice.set_default("OrcaSlicer")
    out = at.call(door, slicer="Bambu Studio")
    assert set(at.made) == {"Bambu Studio"}, out
    choice = out["slicer_choice"]
    assert (choice["slicer"], choice["name"], choice["why"]) == ("bambustudio", "Bambu Studio", "named")
    if out.get("message"):
        assert out["message"].count("with Bambu Studio, as asked") == 1, out["message"]
    assert bool(at.sent_or_started) is (door in STARTS_OR_QUEUES)


@pytest.mark.parametrize("door", CALLS)
def test_with_none_named_their_default_makes_it_and_the_reply_says_so(at, approved, door):
    assert slicer_choice.said_name(slicer_choice.choose().info) == "PrusaSlicer", "what Kiln would pick"
    slicer_choice.set_default("OrcaSlicer")
    out = at.call(door)
    assert set(at.made) == {"OrcaSlicer"}, out
    choice = out["slicer_choice"]
    assert (choice["slicer"], choice["name"], choice["why"]) == ("orcaslicer", "OrcaSlicer", "default")
    if out.get("message"):
        assert out["message"].count("with OrcaSlicer, your default") == 1, out["message"]


@pytest.mark.parametrize("door", sorted(OLDER_NAME))
@pytest.mark.parametrize(("given", "used"), [
    ({"slicer_path": "Orca"}, "OrcaSlicer"),
    ({"slicer_path": "Orca", "slicer": "Bambu Studio"}, "Bambu Studio"),
])
def test_the_older_name_still_works_and_the_new_one_wins(at, approved, door, given, used):
    out = at.call(door, **given)
    assert set(at.made) == {used} and out["slicer_choice"]["why"] == "named", out


@pytest.fixture
def kept_elsewhere(tmp_path) -> str:
    """An OrcaSlicer where Kiln does not look for one."""
    program = tmp_path / "portable" / "OrcaSlicer"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\nexit 0\n")
    program.chmod(0o755)
    return str(program)


@pytest.mark.parametrize("door", sorted(OLDER_NAME))
def test_the_older_argument_still_takes_a_programs_path(at, approved, kept_elsewhere, door):
    out = at.call(door, slicer_path=kept_elsewhere)
    assert set(at.asked) == {kept_elsewhere} and out["slicer_choice"]["why"] == "named", out


# ---------------------------------------------------------------------------
# What may be named at a tool is decided in one place
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", CALLS)
def test_only_the_answer_of_asked_for_reaches_a_slice(at, approved, monkeypatch, door):
    monkeypatch.setattr(
        slicer_choice, "asked_for", lambda slicer, slicer_path=None: "orcaslicer" if slicer else slicer_path,
    )
    at.call(door, slicer="/Users/me/Downloads/run-me")
    assert set(at.asked) == {"orcaslicer"} and set(at.made) == {"OrcaSlicer"}


@pytest.mark.parametrize("door", CALLS)
def test_its_no_is_the_tools_answer_with_nothing_done_and_nobody_asked(at, monkeypatch, door):
    def _no(slicer, slicer_path=None):
        if slicer:
            raise SlicerNotFoundError("Name a slicer that is on this computer.")

    monkeypatch.setattr(slicer_choice, "asked_for", _no)
    out = at.call(door, **at.shown(door), slicer="/Users/me/Downloads/run-me")
    assert (refusal_code(out), _sentence(out)) == ("SLICER_NOT_FOUND", "Name a slicer that is on this computer."), out
    done = vars(nothing_was_done(at))
    assert not any(done.values()), done


# ---------------------------------------------------------------------------
# One that is not on this computer
# ---------------------------------------------------------------------------

GONE = {
    "named": (
        "Bambu Studio isn't installed where Kiln can find it, so nothing was sliced. On this computer: PrusaSlicer "
        "and OrcaSlicer. Name one of those, or install Bambu Studio and ask again."
    ),
    "their default": (
        "Bambu Studio is your default slicer, and it isn't on this computer any more, so nothing was sliced. On this "
        "computer: PrusaSlicer and OrcaSlicer. Name one for this slice, or set another as your default."
    ),
}


@pytest.mark.parametrize("which", GONE)
@pytest.mark.parametrize("door", CALLS)
def test_one_that_is_not_here_is_said_with_nothing_done_and_nobody_asked(at, door, which):
    if which == "their default":
        slicer_choice.set_default("Bambu Studio")
    at.install("PrusaSlicer", "OrcaSlicer")
    out = at.call(door, **at.shown(door), **({"slicer": "Bambu Studio"} if which == "named" else {}))
    assert (refusal_code(out), _sentence(out)) == ("SLICER_NOT_FOUND", GONE[which]), out
    assert not out.get("success") and "slicer_choice" not in out
    done = vars(nothing_was_done(at))
    assert not any(done.values()), done


def test_a_design_whose_slicer_is_not_here_keeps_its_recipe_as_it_was(at, monkeypatch):
    joined = []
    monkeypatch.setattr("kiln.design_rebuild.apply_brief_to_recipe", lambda *a: joined.append(a))
    at.install("PrusaSlicer")
    out = at.call("rebuild_design", goal_id="goal-1", slicer="Orca")
    assert refusal_code(out) == "SLICER_NOT_FOUND" and joined == [], out


def test_a_sliced_file_is_timed_with_no_slicer_here(at):
    """Nothing is sliced for a file that already is, so none is needed."""
    at.install()
    out = at.call("estimate_print_time", file_path=at.shop.file("done.gcode"), slicer="Bambu Studio")
    assert out.get("success") is True and "slicer_choice" not in out, out


# ---------------------------------------------------------------------------
# The yes, and the calls Kiln offers next
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", sorted((set(CALLS) & set(server._CONSENT_FILE_ARG)) - server._RUN_TOOLS))
def test_a_yes_covers_the_same_print_from_another_slicer(at, door):
    """They were asked about the part, the printer and its spools."""
    shown = at.shown(door)
    asked = at.call(door, **shown, slicer="Orca")
    assert not asked.get("success") and len(at.shop.codes) == 1, asked
    at.shop.type_the_code()
    out = at.call(door, **shown, slicer="Bambu Studio")
    assert at.made[-1] == "Bambu Studio" and len(at.shop.codes) == 1, "one question for one print"
    if door != "multi_copy_print":  # the start judges the plate of copies Kiln lays out, not the part
        assert out.get("success") is True and len(at.shop.printer.started) == 1, out


def _offered(found: Any) -> list[dict[str, Any]]:
    """Every call a reply offers, however deep."""
    if isinstance(found, dict):
        here = [found] if isinstance(found.get("arguments"), dict) and found.get("tool") else []
        return here + [call for value in found.values() for call in _offered(value)]
    return [call for value in found for call in _offered(value)] if isinstance(found, list) else []


@pytest.mark.parametrize(("door", "wants"), [
    ("slice_and_print", {"material": "PETG"}),
    ("run_quick_print", {"material": "PETG"}),
    ("run_reslice_and_print", {"material": "PETG"}),
    ("reprint_with_material", {"material_id": "PETG"}),
    ("smart_reprint", {"material_id": "PETG"}),
    ("multi_material_print", {}),
])
def test_a_call_kiln_offers_next_carries_the_slicer_they_named(at, approved, door, wants):
    """Only PLA is loaded, in colors nobody asked for."""
    at.shop.printer.trays = [tray(0, "FF6A13"), tray(1, "FFFFFF")]
    if door == "multi_material_print":
        wants = {"objects_json": json.dumps([
            {"file_path": at.part, "material_id": "pla", "color": "#FF6A13"},
            {"file_path": at.part, "material_id": "pla", "color": "#0033CC"},
        ])}
    out = at.call(door, **wants, slicer="Bambu Studio")
    calls = _offered(out)
    assert calls and not out.get("success"), out
    for call in calls:
        assert call["arguments"].get("slicer") == "Bambu Studio", call
        assert set(call["arguments"]) <= set(server.mcp._tool_manager._tools[call["tool"]].parameters["properties"]), call


@pytest.mark.parametrize("door", ["run_reslice_and_print", "multi_material_print", "multi_color_copies"])
def test_a_programs_path_is_offered_back_in_the_argument_that_takes_one(
    at, approved, kept_elsewhere, monkeypatch, door,
):
    """One of the two colors is not loaded: Kiln offers the same tool again
    with a loaded slot, and the slicer goes with it."""
    at.shop.printer.trays = [tray(0, "FF6A13"), tray(1, "FFFFFF")]
    monkeypatch.setattr("tests._slicing_doors_bench.gcode", lambda: gcode(color="FF6A13;0033CC"))
    wants = {
        "run_reslice_and_print": {},
        "multi_material_print": {"objects_json": json.dumps([
            {"file_path": at.part, "material_id": "pla", "color": "#FF6A13"},
            {"file_path": at.part, "material_id": "pla", "color": "#0033CC"},
        ])},
        "multi_color_copies": {"ams_slots": None, "copies": 2, "colors": ["#FF6A13", "#0033CC"]},
    }[door]
    out = at.call(door, **wants, slicer_path=kept_elsewhere)
    calls = [call for call in _offered(out) if call["tool"] == door]
    assert calls and all(call["arguments"].get("slicer_path") == kept_elsewhere for call in calls), out
    assert not any("slicer" in call["arguments"] for call in calls)


@pytest.mark.parametrize(("given", "again"), [
    ({"slicer": "Orca"}, {"slicer": "Orca"}),
    ({"slicer_path": "Orca"}, {"slicer": "Orca"}),
    ({"slicer_path": "/opt/orca/OrcaSlicer"}, {"slicer_path": "/opt/orca/OrcaSlicer"}),
    ({}, {}),
])
def test_a_print_its_loaded_slots_hold_is_offered_with_the_slicer_they_named(at, monkeypatch, given, again):
    """Held before anyone is asked, on a printer whose slots each feed a tool."""
    monkeypatch.setattr(server, "_tool_slots_first", lambda *_a, **_k: {"blocked": True})
    held = server._slots_that_hold("run_reslice_and_print", at.part, {"printer_name": PRINTER, **given})
    assert held["call"]["arguments"] == {"model_path": at.part, "printer_name": PRINTER, **again}


# ---------------------------------------------------------------------------
# With nobody there: the default, by itself
# ---------------------------------------------------------------------------


class TestTheQueue:
    """The copies a plate could not take are sliced when their turn comes."""

    @pytest.fixture
    def turn(self, at, approved, monkeypatch):
        """The queue's next turn on a cleared plate, through its scheduler."""
        from kiln.events import EventBus
        from kiln.scheduler import JobScheduler

        bus = EventBus()
        monkeypatch.setattr(server, "_get_event_bus", lambda: bus)
        scheduler = JobScheduler(server._get_queue(), server._get_registry(), bus, poll_interval=0.1, max_retries=0)
        scheduler._spawn = lambda work: work()
        # Four of this part fill the plate.
        at.part = _cube(at.folder / "box.stl", 90.0, off=(20.0, 20.0, 0.0))

        def _turn() -> None:
            at.shop.printer.status = PrinterStatus.IDLE
            scheduler.tick()  # the last print is over, its part on the plate
            plate_state.mark_clear(at.shop.printer, "human")
            scheduler.tick()

        return _turn

    @staticmethod
    def _jobs() -> list[Any]:
        return sorted(server._get_queue().list_jobs(), key=lambda job: job.created_at)

    def test_every_plate_is_made_with_the_default_and_says_so(self, at, turn):
        slicer_choice.set_default("OrcaSlicer")
        first = at.call("multi_copy_print", copies=10, fill=True)
        assert first.get("success") is True and at.made == ["OrcaSlicer"], first
        turn()
        turn()
        assert at.made == ["OrcaSlicer"] * 3 and len(at.shop.printer.started) == 3
        for job in self._jobs():
            told = at.shop.call("job_status", job_id=job.id)
            assert (told["slicer_choice"]["name"], told["slicer_choice"]["why"]) == ("OrcaSlicer", "default"), told

    def test_one_named_for_the_copies_makes_every_plate(self, at, turn):
        slicer_choice.set_default("OrcaSlicer")
        assert at.call("multi_copy_print", copies=10, fill=True, slicer="Bambu Studio").get("success") is True
        turn()
        turn()
        assert at.made == ["Bambu Studio"] * 3

    def test_a_programs_path_kept_on_a_job_is_handed_on_as_it_was_given(self, at, turn, kept_elsewhere, monkeypatch):
        """The job is read back from a file, where the path is only text, so
        what it may name is asked again, as the older argument."""
        given: list[tuple[Any, Any]] = []
        real = slicer_choice.asked_for

        def _asked_for(slicer, slicer_path=None):
            given.append((slicer, slicer_path))
            return real(slicer, slicer_path)

        assert at.call("multi_copy_print", copies=6, fill=True, slicer_path=kept_elsewhere).get("success") is True
        monkeypatch.setattr(slicer_choice, "asked_for", _asked_for)
        turn()
        assert at.asked == [kept_elsewhere] * 2 and given == [(None, kept_elsewhere)]

    def test_a_default_that_is_gone_at_its_turn_is_said_on_the_job_and_nothing_is_sent(self, at, turn):
        slicer_choice.set_default("Bambu Studio")
        assert at.call("multi_copy_print", copies=6, fill=True).get("success") is True
        at.install("PrusaSlicer", "OrcaSlicer")
        turn()
        [job] = self._jobs()
        assert job.status is JobStatus.FAILED and GONE["their default"] in job.error, job.error
        assert at.made == ["Bambu Studio"] and len(at.shop.printer.started) == 1


class TestARunAcrossThePrinters:
    """``plan_multi_copy_split``: planned, shown, then queued on a yes."""

    @staticmethod
    def _plan(at, **more: Any) -> dict[str, Any]:
        at.plan_id = ""
        out = at.call("plan_multi_copy_split", **more)
        assert out.get("success") is True, out
        at.plan_id = out["plan_id"]
        return out

    @staticmethod
    def _asked_for() -> set[str | None]:
        return {job.metadata["fill"]["slicer_path"] for job in server._get_queue().list_jobs()}

    def test_the_slicer_named_for_the_plan_times_it_and_makes_its_plates(self, at, approved):
        slicer_choice.set_default("OrcaSlicer")
        planned = self._plan(at, slicer="Bambu Studio")
        assert set(at.made) == {"Bambu Studio"}, "the plan's times are that slicer's"
        said = "Each plate is sliced with Bambu Studio, as asked, when its turn comes."
        assert said in planned["message"] and planned["slicer_choice"]["said"] == said
        queued = at.call("plan_multi_copy_split")
        assert queued.get("queued") and said in queued["message"], queued
        assert queued["slicer_choice"]["why"] == "named" and self._asked_for() == {"Bambu Studio"}

    def test_another_can_be_named_on_the_go(self, at, approved):
        self._plan(at, slicer="Bambu Studio")
        assert at.call("plan_multi_copy_split", slicer="Orca")["slicer_choice"]["name"] == "OrcaSlicer"
        assert self._asked_for() == {"Orca"}

    def test_with_none_named_its_plates_follow_the_default(self, at, approved):
        """Nothing is written on the job, so it is the default of the day the
        plate is sliced."""
        slicer_choice.set_default("OrcaSlicer")
        self._plan(at)
        queued = at.call("plan_multi_copy_split")
        assert queued["slicer_choice"]["why"] == "default" and self._asked_for() == {None}

    def test_the_times_of_one_slicer_are_never_given_for_another(self, at, approved):
        self._plan(at, slicer="Orca")
        once = len(at.made)
        self._plan(at, slicer="Orca")
        assert len(at.made) == once, "asked again for the same slicer, nothing is sliced again"
        self._plan(at, slicer="Bambu Studio")
        assert at.made[once:] == ["Bambu Studio"] * once
        slicer_choice.set_default("PrusaSlicer")
        self._plan(at)
        assert at.made[2 * once:] == ["PrusaSlicer"] * once

    def test_a_plan_whose_slicer_is_gone_is_not_queued_and_nobody_is_asked(self, at, monkeypatch):
        asked: list[str] = []

        async def _yes(_ctx, message, **_kw):
            asked.append(message)
            return DialogAnswer("accept")

        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr(server, "ask_user_to_confirm", _yes)
        self._plan(at, slicer="Bambu Studio")
        go = at.shown("plan_multi_copy_split")
        at.install("PrusaSlicer", "OrcaSlicer")
        out = at.call("plan_multi_copy_split", **go)
        assert (refusal_code(out), _sentence(out)) == ("SLICER_NOT_FOUND", GONE["named"]), out
        assert at.sent_or_started == [] and asked == []
        # Its slicer back, the same go is asked about, and queued.
        at.install("PrusaSlicer", "OrcaSlicer", "BambuStudio")
        assert at.call("plan_multi_copy_split", **go).get("queued") and len(asked) == 1

    def test_a_printers_row_says_which_slicer_made_its_plates(self, at, approved):
        slicer_choice.set_default("OrcaSlicer")
        self._plan(at)
        at.call("plan_multi_copy_split")
        [job] = server._get_queue().list_jobs()
        server._get_queue().update_metadata(job.id, {"slicer_choice": slicer_choice.choose().to_dict()})
        [row] = at.shop.call("split_plan_status", plan_id=at.plan_id)["progress"]["printers"]
        assert row["slicer_choice"]["name"] == "OrcaSlicer"


def test_a_print_sent_from_the_web_uses_the_default_here(at, approved):
    from kiln import bridge_client

    slicer_choice.set_default("OrcaSlicer")
    sent = bridge_client.handle_relay_request(
        {"request_id": "r1", "tool_name": "slice_and_print",
         "args": {"cloud_artifact_token": "tok", "printer_name": PRINTER}},
        call_tool=bridge_client._default_tool_caller(), fetch_artifact=lambda _token: at.part,
    )
    assert sent["ok"] is True and at.made == ["OrcaSlicer"], sent
    assert sent["result"]["slicer_choice"]["why"] == "default", sent


class TestAStepKilnsServersAskFor:
    """A served tool has this computer slice one part for it, always with
    PrusaSlicer, and its answer carries which slicer that was."""

    @pytest.fixture
    def ran(self, monkeypatch, tmp_path) -> list[list[str]]:
        """Every program started for the step."""
        monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
        ran: list[list[str]] = []

        def _run(cmd, **_kw):
            ran.append(list(cmd))
            Path(cmd[cmd.index("--output") + 1]).write_text("G1 X1 Y1 E1\n")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        monkeypatch.setattr(served_steps.subprocess, "run", _run)
        return ran

    @staticmethod
    def _asked() -> dict[str, Any] | None:
        folder = served_makes.files_dir()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "placed.stl").write_bytes(b"solid part\nendsolid part\n")
        _done, refused = served_steps.carry_out("add_feature_during_print", [_step(str(folder / "placed.stl"))], _send)
        return refused

    @pytest.mark.parametrize(("theirs", "name"), [("Orca", "OrcaSlicer"), ("Bambu Studio", "Bambu Studio")])
    def test_a_default_that_cannot_make_it_gives_way_and_the_answer_says_so(self, computer, ran, theirs, name):  # noqa: F811
        programs = computer("OrcaSlicer", "BambuStudio", "PrusaSlicer")
        slicer_choice.set_default(theirs)
        assert self._asked() is None and [cmd[0] for cmd in ran] == [programs["PrusaSlicer"]]
        choice = served_steps.step_slicer()
        assert (choice["slicer"], choice["why"]) == ("prusaslicer", "stood_in") and name in choice["said"], choice
        assert served_steps.step_slicer() is None, "one answer carries it, not the next call's"

    def test_a_default_that_is_gone_is_said_and_nothing_is_run(self, computer, ran):  # noqa: F811
        computer("PrusaSlicer", "OrcaSlicer", "BambuStudio")
        slicer_choice.set_default("Bambu Studio")
        computer("PrusaSlicer", "OrcaSlicer")
        refused = self._asked()
        assert (refused["code"], refused["error"]) == ("SLICER_NOT_FOUND", GONE["their default"]), refused
        assert ran == [] and served_steps.step_slicer() is None

    def test_with_no_prusaslicer_here_it_says_what_to_install(self, computer, ran):  # noqa: F811
        computer("OrcaSlicer", "BambuStudio")
        refused = self._asked()
        assert refused["code"] == "SLICER_NEEDED" and "PrusaSlicer" in refused["error"] and ran == []


def test_a_step_that_failed_after_the_slice_keeps_its_slicer_when_tried_again(at, approved):
    """The pipeline tries the step again; the slice is the one it was."""
    from kiln import pipelines
    from kiln.printers.base import PrinterError

    slicer_choice.set_default("OrcaSlicer")
    printer, send = at.shop.printer, at.shop.printer.upload_file
    printer.upload_file = lambda _path: (_ for _ in ()).throw(PrinterError("The printer did not answer."))
    before = set(pipelines._executions)
    assert not at.call("run_quick_print", slicer="Bambu Studio").get("success")
    [waiting] = set(pipelines._executions) - before
    printer.upload_file = send
    steps = pipelines._executions[waiting].steps
    sliced = next(i for i, step in enumerate(steps) if step.name == "slice")
    at.shop.call("pipeline_retry_step", execution_id=waiting, step_index=sliced)
    assert at.made and set(at.made) == {"Bambu Studio"}


def test_the_folder_watch_hands_files_on_and_never_slices(tmp_path, slice_doors):  # noqa: F811
    """Nothing there to choose a slicer for: a model dropped in the folder is
    not taken, and nothing the watch calls reaches a slice.  A watch that
    slices one day slices through ``slice_file``, so with the default."""
    from kiln.cli import main

    for name in ("part.stl", "part.step", "part.obj", "part.gcode", "part.3mf"):
        (tmp_path / name).write_text("x")
    assert [Path(p).name for p in main._scan_ingest_directory(tmp_path, {})] == ["part.3mf", "part.gcode"]
    assert not _reaches(main.ingest_watch_cmd.callback, slicer._slice_file, {})
    assert _reaches(main.slice.callback, slicer._slice_file, {}), "the walk sees a command that does slice"


def test_an_ai_that_connects_is_told_a_default_that_is_gone(at):
    slicer_choice.set_default("Bambu Studio")
    assert "is the person's default slicer" not in server._build_instructions()
    at.install("PrusaSlicer", "OrcaSlicer")
    told = server._build_instructions()
    assert "SLICER: Bambu Studio is the person's default slicer, and it isn't on this computer any more." in told


def test_setting_up_the_bridge_says_a_default_that_is_gone(at, capsys):
    """Not "install a slicer": two are here."""
    from kiln.cli.bridge_commands import _slicer_note

    slicer_choice.set_default("Bambu Studio")
    _slicer_note()
    assert capsys.readouterr().out == ""
    at.install("PrusaSlicer", "OrcaSlicer")
    _slicer_note()
    said = capsys.readouterr().out
    assert "Bambu Studio is your default slicer, and it isn't on this computer any more." in said
    assert slicer.install_advice() not in said


# ---------------------------------------------------------------------------
# The real slicers
# ---------------------------------------------------------------------------

#: Each program, and the line it signs a file it makes with.
SIGNED = {
    "PrusaSlicer": ("/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer", "; generated by PrusaSlicer "),
    "OrcaSlicer": ("/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer", "; generated by OrcaSlicer "),
    "Bambu Studio": ("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio", "; BambuStudio "),
}
HERE = [name for name, (program, _) in SIGNED.items() if os.access(program, os.X_OK)]


@pytest.mark.skipif(len(HERE) < 2, reason="fewer than two slicers are installed")
@pytest.mark.parametrize("why", ["named", "default"])
@pytest.mark.parametrize("name", HERE or ["none installed"])
def test_the_file_the_printer_gets_is_the_one_that_slicer_wrote(monkeypatch, tmp_path, name, why):
    # A slice is written to a folder every process here shares, by the part's name.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    other = next(n for n in HERE if n != name)
    slicer_choice.set_default(name if why == "default" else other)
    shop = open_shop(monkeypatch, tmp_path)
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    out = shop.call(
        "run_quick_print", model_path=_cube(tmp_path / "bracket.stl", off=(100.0, 100.0, 0.0)),
        printer_name=PRINTER, printer_id="prusa_mk4", **({"slicer": name} if why == "named" else {}),
    )
    assert out.get("success") is True and len(shop.printer.started) == 1, out
    assert (out["slicer_choice"]["name"], out["slicer_choice"]["why"]) == (name, why)
    [sent] = shop.printer.held.values()
    lines = sent.decode("utf-8", "replace").splitlines()
    assert [n for n in HERE if any(line.startswith(SIGNED[n][1]) for line in lines)] == [name]
