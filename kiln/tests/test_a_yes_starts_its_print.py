"""A person's yes starts the print it was given for, at every tool and in every way.

Each tool that asks a person before it prints is walked the way they meet it:
the call, the question, the yes, the same call again.  Then exactly one print
has started, on the printer the question named, and the file on it holds the
part they said yes to, as many times as they were told.  A call that asks for
anything else on that yes, one more copy, another part, another printer,
starts nothing and is a question of its own.  And every print that started
reports how it ended to the account the person is signed in to.

Everything between the call and the printer is real, the slicing step
included: only the slicer is a program that does not slice
(``tests/_a_slicer_program.py``), so this runs on a computer with none.

No list here is kept by hand.  The tools are the ones Kiln asks about; what
each can be asked for is read from what it takes; the places that make a copy
of the part on the way to the printer are read from the code.  A new one of
any of these fails the census below until it has a walk.
"""

from __future__ import annotations

import ast
import itertools
import json
import sys
import threading
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import kiln
from kiln import outcome_courier, plate_state, print_signoff, server
from kiln.licensing import LicenseTier
from kiln.persistence import get_db
from kiln.printers.base import PrinterStatus
from tests import _account_bench
from tests._a_slicer_program import parts_in, put, said, width_in
from tests._approval_bench import PRINTER, Machine, gcode, refusal_code, reset, tray
from tests._slicing_doors_bench import CALLS, MODEL, SlicingDoors, open_doors
from tests.test_plate_fill_doors import _fill_verdict
from tests.test_plate_placement_doors import _cube
from tests.test_the_persons_slicer import computer, person  # noqa: F401 -- fixtures

ANOTHER = "yard"
WIDTH, OTHER_WIDTH = 20.0, 25.0


class Bench(SlicingDoors):
    """The slicing bench with nothing of the slice stood in, a second printer
    and the queue's own turns."""

    turn: Callable[[], None]
    first_part: str
    another_part: str
    slicer_here: str
    #: Where Kiln's service puts copies of the part, for a person it answers.
    spots: tuple[list[float], ...] = ()

    def printer(self, name: str) -> Any:
        return self.shop.printers[name]

    def started(self) -> dict[str, list[tuple[int, float]]]:
        """How many parts, and how wide, each print that started holds, by printer."""
        return {
            name: [(parts_in(m.held[file]), width_in(m.held[file])) for file, _how in m.started]
            for name, m in self.shop.printers.items() if m.started
        }

    def serve(self, tool: str, **asked: Any) -> dict[str, Any]:
        """Four of the part on each printer now, and two more on the first
        after; and the :attr:`spots` for a plate of copies."""
        if tool == "placement_plan" and self.spots:
            many = int(asked["copies"])
            return {"verdict": _fill_verdict([*self.spots[:many]], wanted=many, size=asked["part"]["size_mm"][0])}
        if tool != "plan_fleet_fill":
            return super().serve(tool, **asked)
        from tests.test_fleet_fill_door import _fill

        return {"success": True, "fill": _fill(**{PRINTER: (4, 2, 1, "clear"), ANOTHER: (4, 0, 0, "clear")})}

    def waiting(self) -> list[Any]:
        """What waits in the queue."""
        return [job for job in server._get_queue().list_jobs() if job.status.value == "queued"]

    def sliced(self, part: str) -> str:
        """*part* sliced by Kiln, on every printer here."""
        made = self.shop.call("slice_model", input_path=part, printer_id=MODEL)
        assert made.get("success") is True, made
        for name in self.shop.printers:
            self.shop.upload(made["output_path"], name)
        return str(made["output_path"])


@pytest.fixture
def at(request, monkeypatch, tmp_path, computer) -> Bench:  # noqa: F811
    """The bench, on a computer with the one slicer a test names."""
    from kiln.events import EventBus
    from kiln.scheduler import JobScheduler

    slicer_here = getattr(request, "param", "OrcaSlicer")
    # A plain install: where copies go is asked of the bench's service only.
    monkeypatch.setattr("kiln._pro_placement_bridge._local_pro", lambda: None)
    put(computer(slicer_here)[slicer_here], gcode())
    made = open_doors(
        monkeypatch, tmp_path, computer, slices_stood_in=False, bench=Bench,
        **{PRINTER: Machine(), ANOTHER: Machine()},
    )
    made.first_part, made.slicer_here = made.part, slicer_here
    for machine in made.shop.printers.values():
        machine.trays = [tray(0, "FF6A13"), tray(1, "FFFFFF")]
    (tmp_path / "other").mkdir()
    made.another_part = _cube(tmp_path / "other" / "hook.stl", OTHER_WIDTH, off=(100.0, 100.0, 0.0))
    bus = EventBus()
    monkeypatch.setattr(server, "_get_event_bus", lambda: bus)
    scheduler = JobScheduler(server._get_queue(), server._get_registry(), bus, poll_interval=0.1, max_retries=0)

    def _and_wait(work: Callable[[], None]) -> None:
        plate = threading.Thread(target=work)
        plate.start()
        plate.join()

    scheduler._spawn = _and_wait
    # A plate is cleared some time after its print ends, never in the same second.
    began, seconds = datetime.now().astimezone(), itertools.count()
    monkeypatch.setattr(
        plate_state, "_now_iso", lambda: (began + timedelta(seconds=next(seconds))).isoformat(timespec="seconds"),
    )

    def turn() -> None:
        for machine in made.shop.printers.values():
            machine.status = PrinterStatus.IDLE
        scheduler.tick()  # what printed is over, its part on the plate
        for machine in made.shop.printers.values():
            plate_state.mark_clear(machine, "human")
        scheduler.tick()

    made.turn = turn
    yield made
    reset()


# ---------------------------------------------------------------------------
# Every tool, in every way it can be asked
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Way:
    """One way of asking a tool for a print of the part it is handed."""

    #: The call, for that part, with whatever has to be there first.
    call: Callable[[Bench, str], dict[str, Any]]
    #: How many parts each print holds, in the order they start on the first
    #: printer: the one the yes starts, then what the queue starts under it.
    starts: tuple[int, ...] = (1,)
    #: What the question says before the part's name.
    says: str = ""
    #: The function that makes the copy of the part that prints, where the part
    #: is not sliced as it is; by slicer where they differ.
    made_in: str | dict[str, str] = ""
    #: The slicers here that can make it.
    slicers: frozenset[str] = frozenset({"PrusaSlicer", "OrcaSlicer"})
    #: Nothing starts before the queue's turn.
    queued: bool = False
    #: A run on every printer here: asked in the app's own dialog, about them all.
    run: bool = False
    #: How wide the part is.
    width: float = WIDTH

    def makers(self, slicer: str) -> set[str]:
        made_in = self.made_in.get(slicer, "") if isinstance(self.made_in, dict) else self.made_in
        return {made_in} if made_in else set()


def _asks(tool: str, **more: Any) -> Callable[[Bench, str], dict[str, Any]]:
    """The bench's own call of *tool*, asking for *more*."""
    def call(at: Bench, part: str) -> dict[str, Any]:
        at.part = part
        return {**CALLS[tool](at), **more}
    return call


def _of_a_part(how: Callable[[Path, float], str], call: Callable[[Bench, str], dict[str, Any]]) -> Any:
    """*call*, for a part made by *how* rather than the bench's cube."""
    def made(at: Bench, part: str) -> dict[str, Any]:
        return call(at, how(Path(part).parent, OTHER_WIDTH if part == at.another_part else WIDTH))
    return made


def _off_the_bed(folder: Path, width: float) -> str:
    return _cube(folder / "far.stl", width, off=(-400.0, -400.0, 0.0))


def _four_fill_the_plate(folder: Path, width: float) -> str:
    return _cube(folder / "box.stl", 90.0 if width == WIDTH else 95.0, off=(20.0, 20.0, 0.0))


def _in_another_format(folder: Path, width: float) -> str:
    trimesh = pytest.importorskip("trimesh")
    path = folder / "bracket.glb"
    trimesh.load(_cube(folder / "a_glb.stl", width)).export(str(path))
    return str(path)


def _on_the_printer(at: Bench, part: str) -> dict[str, Any]:
    at.part = at.sliced(part)
    return {"file_name": Path(at.part).name, "printer_name": PRINTER}


def _one_object_of_a_plate(at: Bench, part: str) -> dict[str, Any]:
    """A sliced plate of two objects, as the makers' slicers save one."""
    at.part = str(Path(part).with_name("plate.gcode.3mf"))
    wide = WIDTH if part != at.another_part else OTHER_WIDTH
    each = "".join(
        f"; start printing object, unique label id: {n}\n{said(1, wide)}G1 X{100 + n} Y100 E1.5\n"
        f"; stop printing object, unique label id: {n}\n" for n in (7, 8)
    )
    start, end = gcode().split(";LAYER_CHANGE", 1)[0], "M104 S0\n" + gcode().split("M104 S0\n", 1)[1]
    with zipfile.ZipFile(at.part, "w") as plate:
        plate.writestr("Metadata/plate_1.json", json.dumps(
            {"bbox_objects": [{"name": name, "bbox": [90, 90, 120, 120]} for name in ("cap", "jar")]},
        ))
        plate.writestr("Metadata/plate_1.gcode", (
            f"; model label id: 7,8\n{start}; MACHINE_START_GCODE_END\n;LAYER_CHANGE\n;Z:0.2\nG1 Z0.2 F6000\n"
            f"{each}; MACHINE_END_GCODE_START\n{end}"
        ))
    return {"file_path": at.part, "object_name": "cap", "printer_name": PRINTER}


def _a_plate_of_two_materials(at: Bench, part: str) -> dict[str, Any]:
    """The call without the person's look at it builds the plate; the next prints it."""
    asked = _asks("multi_material_print")(at, part)
    built = at.shop.call("multi_material_print", **asked)
    assert refusal_code(built) == "PREVIEW_NOT_CONFIRMED" and not at.shop.codes, built
    at.part = server._multi_material_plate()
    return asked


def _where_the_service_says(call: Callable[[Bench, str], dict[str, Any]]) -> Callable[[Bench, str], dict[str, Any]]:
    """*call*, by a person Kiln's service answers with a spot for each copy."""
    def placed(at: Bench, part: str) -> dict[str, Any]:
        at.spots = ([11.0, 13.0], [109.0, 13.0], [11.0, 111.0], [109.0, 111.0])
        return call(at, part)
    return placed


def _a_run(at: Bench, part: str) -> dict[str, Any]:
    """The go of a plan already made."""
    at.part, at.plan_id = part, ""
    planned = at.shop.call("plan_multi_copy_split", **{**CALLS["plan_multi_copy_split"](at), "copies": 10})
    at.plan_id = str(planned["plan_id"])
    return {**CALLS["plan_multi_copy_split"](at), "copies": 10}


ORCA = frozenset({"OrcaSlicer"})
ONE_MESH = "auto_orient.duplicate_stl_on_plate"
COPIES = {"PrusaSlicer": "slicer._slice_file", "OrcaSlicer": ONE_MESH}

WALK: dict[str, dict[str, Way]] = {
    "start_print": {"a sliced file": Way(_on_the_printer)},
    "start_monitored_print": {"a sliced file": Way(_on_the_printer)},
    "submit_job": {"a queued plate at its turn": Way(_on_the_printer, queued=True)},
    "slice_and_print": {
        "one part": Way(_asks("slice_and_print")),
        "a part off the bed": Way(
            _of_a_part(_off_the_bed, _asks("slice_and_print")), made_in="slicer_tools._auto_center_off_bed",
        ),
    },
    "run_quick_print": {
        "one part": Way(_asks("run_quick_print")),
        "a part in another format": Way(
            _of_a_part(_in_another_format, _asks("run_quick_print", skip_validation=False)),
            made_in="colored_model.file_to_slice",
        ),
    },
    "run_reslice_and_print": {
        "one part": Way(_asks("run_reslice_and_print")),
        "with other settings": Way(_asks("run_reslice_and_print", overrides='{"fill_density": "30%"}')),
    },
    "retry_print_with_fix": {"one part": Way(_asks("retry_print_with_fix"))},
    "reprint_with_material": {"one part": Way(_asks("reprint_with_material"))},
    "multi_copy_print": {
        "2 copies": Way(_asks("multi_copy_print", copies=2), (2,), "2 copies of ", COPIES),
        "3 copies": Way(
            _asks("multi_copy_print", copies=3, spacing_mm=6.0, overrides='{"fill_density": "30%"}'), (3,),
            "3 copies of ", COPIES,
        ),
        "as many as fit, and all do": Way(
            _asks("multi_copy_print", copies=2, fill=True), (2,), "2 copies of ", ONE_MESH,
        ),
        "as many as fit, and the rest after": Way(
            _of_a_part(_four_fill_the_plate, _asks("multi_copy_print", copies=6, fill=True)), (4, 2),
            "6 copies of ", ONE_MESH, width=90.0,
        ),
        "as many as fit, where Kiln's service says": Way(
            _where_the_service_says(_of_a_part(_four_fill_the_plate, _asks("multi_copy_print", copies=6, fill=True))),
            (4, 2), "6 copies of ", "slicer_tools._fill_plate_placement", width=90.0,
        ),
    },
    "multi_color_copies": {
        "a color each, from the spools named": Way(_asks("multi_color_copies"), (2,), "2 copies of ", slicers=ORCA),
        "a color each, from every spool loaded": Way(
            _asks("multi_color_copies", ams_slots=None), (2,), "2 copies of ", slicers=ORCA,
        ),
        "a color each, and how many": Way(
            _asks("multi_color_copies", copies=2, spacing_mm=6.0), (2,), "2 copies of ", slicers=ORCA,
        ),
    },
    "multi_material_print": {
        "two parts, a material each": Way(_a_plate_of_two_materials, (2,), slicers=ORCA),
    },
    "plan_multi_copy_split": {
        "a run across printers": Way(
            _of_a_part(_four_fill_the_plate, _a_run), (4, 2), "10 copies of ", ONE_MESH, queued=True, run=True,
            width=90.0,
        ),
    },
    "print_plate_object": {"one object of a plate": Way(_one_object_of_a_plate)},
}

EVERY_WAY = [
    (slicer, tool, name) for tool, ways in WALK.items() for name, way in ways.items() for slicer in sorted(way.slicers)
]


def _more(at: Bench, tool: str, asked: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The same call asking for something they were not told of: each way it can."""
    takes = server.mcp._tool_manager._tools[tool].parameters["properties"]
    other: dict[str, dict[str, Any]] = {}
    if "printer_name" in takes:
        other["another printer"] = {**asked, "printer_name": ANOTHER}
    if "copies" in takes and "copies" in asked:
        other["one more copy"] = {**asked, "copies": asked["copies"] + 1}
        if asked["copies"] > 2:
            other["one copy fewer"] = {**asked, "copies": asked["copies"] - 1}
    return other


@pytest.fixture
def said_in_the_dialog(monkeypatch) -> list[str]:
    """What the app's own dialog said, each time the person said yes in it."""
    from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer

    asked: list[str] = []

    async def _person(_ctx: Any, message: str, **_kw: Any) -> DialogAnswer:
        asked.append(message)
        return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

    monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
    monkeypatch.setattr(server, "ask_user_to_confirm", _person)
    return asked


@pytest.mark.parametrize(("at", "tool", "name"), EVERY_WAY, indirect=["at"], ids=["-".join(w) for w in EVERY_WAY])
def test_the_yes_starts_that_print_once_and_no_other(at, monkeypatch, tmp_path, said_in_the_dialog, tool, name):
    way = WALK[tool][name]
    here, account = _account_bench.here(monkeypatch, tmp_path)
    here.sign_in("mine")
    made_in: set[str] = set()
    real = print_signoff.note_copy

    def _noted(*args: Any, **more: Any) -> None:
        by = sys._getframe(1).f_code
        made_in.add(f"{Path(by.co_filename).stem}.{by.co_name}")
        real(*args, **more)

    monkeypatch.setattr(print_signoff, "note_copy", _noted)

    # Another part of the same name, asked for the same way: its own yes, never this one's.
    theirs = way.call(at, at.another_part) if tool != "multi_material_print" else None
    asked = way.call(at, at.first_part)
    shown = {"preview_token": at.shop.token(at.part)}
    takes_a_file = server._CONSENT_FILE_ARG.get(tool, "")

    if way.run:
        monkeypatch.setattr("kiln.licensing.get_tier", lambda: LicenseTier.BUSINESS)
        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        out = at.shop.call(tool, **asked, **shown)
        question = said_in_the_dialog[0]
    else:
        first = at.shop.call(tool, **asked, **shown)
        assert refusal_code(first) == "PREVIEW_NOT_CONFIRMED" and len(at.shop.codes) == 1, first
        question = at.shop.banners[-1]
        at.shop.type_the_code()

        others = _more(at, tool, asked)
        if theirs is not None:
            others["another part"] = {**asked, takes_a_file: theirs[takes_a_file]}
        for what, other in others.items():
            held = at.shop.call(tool, **other, **shown)
            assert held.get("success") is not True, (what, held)
            assert at.started() == {} and at.waiting() == [], f"a yes to this print started {what}"

        out = at.shop.call(tool, **asked, **shown)

    assert out.get("success") is True, out
    if way.queued:
        assert at.started() == {}
        at.turn()
    first_printer = {PRINTER: [(way.starts[0], way.width)]}
    assert at.started() == ({**first_printer, ANOTHER: [(4, way.width)]} if way.run else first_printer), out
    assert made_in == way.makers(at.slicer_here), "where the copy of the part that prints was made"
    assert way.says in question and ("copies of" in question) == bool(way.says), question

    # Used: the same call again is a question again.
    if not way.run:
        again = at.shop.call(tool, **asked, **shown)
        assert again.get("success") is not True, again
    for _ in range(3):
        at.turn()
    assert at.started()[PRINTER] == [(many, way.width) for many in way.starts], "what the queue held, and no more"

    # How each of them ended goes to their account.
    db = get_db()
    for running in db.list_print_outcomes(outcome="pending"):
        db.save_print_outcome({
            "job_id": running["job_id"], "printer_name": running["printer_name"], "outcome": "failed",
            "determined_by": "observed",
        })
    outcome_courier.push_owed(db=db)
    assert len(account.sent()) == sum(len(prints) for prints in at.started().values())


# ---------------------------------------------------------------------------
# The same at a terminal
# ---------------------------------------------------------------------------


@pytest.fixture
def terminal(at, monkeypatch) -> Callable[..., Any]:
    """A person typing ``kiln slice ... --print-after``, and their answer."""
    from click.testing import CliRunner

    from kiln.cli import main, print_gate

    monkeypatch.setattr(main, "_make_adapter", lambda _cfg: at.printer(PRINTER))
    monkeypatch.setattr(main, "load_printer_config", lambda *_a, **_k: {"type": "moonraker", "host": "http://192.0.2.20"})
    monkeypatch.setattr(main, "validate_printer_config", lambda _cfg: (True, None))
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)

    def typed(part: str, *asked: str, says: str = "y") -> Any:
        return CliRunner().invoke(main.cli, [
            "slice", part, "--print-after", "--printer-id", MODEL, "--preview-token", at.shop.token(part), *asked,
        ], input=f"{says}\n" * 4)

    return typed


@pytest.mark.parametrize("at", ["PrusaSlicer", "OrcaSlicer"], indirect=True)
@pytest.mark.parametrize(("asked", "says", "started"), [
    ((), "Start printing “", (1, WIDTH)),
    (("--copies", "2"), "Start printing 2 copies of “", (2, WIDTH)),
    (("--copies", "6", "--fill"), "Start printing 6 copies of “", (4, 90.0)),
], ids=["one part", "2 copies", "as many as fit"])
def test_a_yes_at_the_terminal_starts_that_print_once(at, terminal, asked, says, started):
    part = _four_fill_the_plate(at.folder, WIDTH) if "--fill" in asked else at.first_part
    turned_down = terminal(part, *asked, says="n")
    assert turned_down.exit_code == 1 and at.started() == {}, turned_down.output
    done = terminal(part, *asked)
    assert done.exit_code == 0 and at.started() == {PRINTER: [started]}, done.output
    assert says in done.output and ("as many as fit on the plate print now" in done.output) == ("--fill" in asked)


def test_copies_in_a_color_each_at_the_terminal_say_how_many(at, terminal):
    from kiln.printers.bambu import BambuAdapter

    class ABambu(Machine, BambuAdapter):
        """The command names trays only at a Bambu.  What its file is wrapped in is not this test's."""

        def __init__(self) -> None:
            BambuAdapter.__init__(self, host="192.0.2.21", access_code="12345678", serial="01S00C000000001")
            Machine.__init__(self)

        def wrap_gcode_as_3mf(self, path: str, **_how: Any) -> str:
            return path

    trays = at.printer(PRINTER).trays
    at.shop.printers[PRINTER] = ABambu()
    at.printer(PRINTER).trays = trays
    done = terminal(at.first_part, "--copies", "2", "--ams-mapping", "0,1")
    assert "Start printing 2 copies of “" in done.output, done.output
    assert done.exit_code == 0 and at.started() == {PRINTER: [(2, WIDTH)]}, done.output


# ---------------------------------------------------------------------------
# A color each, from the spools loaded when they said yes
# ---------------------------------------------------------------------------


def _in_colors(at: Bench, **more: Any) -> dict[str, Any]:
    at.part = at.first_part
    return {**CALLS["multi_color_copies"](at), "ams_slots": None, **more}


def test_a_spool_loaded_after_the_yes_prints_no_copy_nobody_was_told_of(at, monkeypatch):
    asked = _in_colors(at)
    shown = {"preview_token": at.shop.token(at.part)}
    at.shop.call("multi_color_copies", **asked, **shown)
    assert "2 copies of" in at.shop.banners[-1]
    at.shop.type_the_code()
    three = [tray(n, color) for n, color in enumerate(("FF6A13", "FFFFFF", "0033CC"))]
    monkeypatch.setattr(server, "ams_status", lambda: {"success": True, "units": [{"unit_id": "0", "trays": three}]})
    held = at.shop.call("multi_color_copies", **asked, **shown)
    assert refusal_code(held) == "PREVIEW_NOT_CONFIRMED" and at.started() == {}, held
    assert "3 copies of" in at.shop.banners[-1], "asked again, about three"


def test_fewer_spools_than_copies_print_none(at):
    asked = _in_colors(at, copies=3)
    shown = {"preview_token": at.shop.token(at.part)}
    at.shop.call("multi_color_copies", **asked, **shown)
    at.shop.type_the_code()
    out = at.shop.call("multi_color_copies", **asked, **shown)
    assert refusal_code(out) == "NO_MATERIAL" and at.started() == {}, out
    assert "2 loaded spools hold PLA" in out["error"]["message"]


# ---------------------------------------------------------------------------
# Every tool and every way: found from the code
# ---------------------------------------------------------------------------

#: What a tool can be asked for that lays out no other plate, each with why.
#: Anything a tool takes is walked above, is not the print at all
#: (``server._NOT_THE_PRINT``), or is here.
SAME_PLATE: dict[str, str] = {
    "profile": "how the part is sliced", "profile_path": "how the part is sliced",
    "extra_overrides": "how the part is sliced", "custom_overrides": "how the part is sliced",
    "quality": "how the part is sliced", "speed_by_height": "how the part is sliced",
    "auto_center": "off only: the part is then printed where it stands, or refused",
    "color": "the spool, not the part", "colors": "the spools, not the part", "auto_ams": "the spools, not the part",
    "swap_spools": "the spools, not the part", "filament_map": "which nozzle prints each filament",
    "soft_nozzle_confirmed": "their word about the nozzle", "mixed_nozzle_experiment": "their word about the nozzles",
    "hardware": "what they will put in the part", "share": "how a plan divides its copies, before its go",
    "placement": "beside a part still on the plate: tests/test_plate_placement_doors.py",
}

#: What makes a copy of the part and has no walk to a start above, each with
#: what holds it instead.
MADE_ELSEWHERE: dict[str, str] = {
    "slicer_tools._place_copy": (
        "beside a part still on the plate, up to the sliced file: tests/test_plate_placement_doors.py"
    ),
    "validation_pipeline_tools.gate_for_print": (
        "a part repaired or put in another unit is another part, which no yes to this one starts"
    ),
    "server._offer_to_finish_the_file": (
        "a sliced file, finished before the person is asked: tests/test_every_printers_file_leaves_complete.py"
    ),
}


def _makers_of_a_copy(node: ast.AST, inside: str = "") -> set[str]:
    """The functions in *node* that say they made a copy of a part."""
    found: set[str] = set()
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.Call) and "note_copy" in (getattr(child.func, "attr", ""), getattr(child.func, "id", "")):
            found.add(inside)
        is_function = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
        found |= _makers_of_a_copy(child, child.name if is_function else inside)
    return found


def _without_a_walk(takes: dict[str, set[str]], walked: dict[str, set[str]]) -> list[str]:
    """The tools, and what each takes, that nothing above walks."""
    missing = [f"{tool}: no walk from its question to a start" for tool in takes if tool not in walked]
    for tool in takes.keys() & walked.keys():
        left = takes[tool] - walked[tool] - server._NOT_THE_PRINT - SAME_PLATE.keys()
        missing += [f"{tool}({name}=...): no walk asks for it" for name in left]
    return sorted(missing)


@pytest.fixture
def every_tool_that_asks() -> dict[str, set[str]]:
    """Every registered tool the person is asked about, and what it takes."""
    server._ensure_internal_tool_plugins_registered()
    return {
        name: set(tool.parameters["properties"])
        for name, tool in server.mcp._tool_manager._tools.items() if server._asks_for_consent(name)
    }


def test_every_tool_that_asks_is_walked_in_every_way_it_can_be_asked(at, every_tool_that_asks):
    walked = {tool: {n for way in ways.values() for n in way.call(at, at.first_part)} for tool, ways in WALK.items()}
    assert len(every_tool_that_asks) > 10
    assert _without_a_walk(every_tool_that_asks, walked) == []
    assert walked.keys() <= every_tool_that_asks.keys(), "a walk of a tool that no longer asks"
    known = {name for takes in every_tool_that_asks.values() for name in takes}
    assert SAME_PLATE.keys() <= known, "no tool takes these any more"

    every_tool_that_asks["print_a_new_way"] = {"file_path"}
    every_tool_that_asks["multi_copy_print"].add("mirrored")
    assert _without_a_walk(every_tool_that_asks, walked) == [
        "multi_copy_print(mirrored=...): no walk asks for it", "print_a_new_way: no walk from its question to a start",
    ]


def test_every_place_that_makes_a_copy_of_the_part_is_walked():
    makers = {
        f"{path.stem}.{function}" for path in Path(kiln.__file__).parent.rglob("*.py")
        if "note_copy(" in (code := path.read_text(encoding="utf-8")) for function in _makers_of_a_copy(ast.parse(code))
    }
    walked = {
        maker for ways in WALK.values() for way in ways.values() for slicer in way.slicers for maker in way.makers(slicer)
    }
    assert walked | MADE_ELSEWHERE.keys() == makers
    assert walked.isdisjoint(MADE_ELSEWHERE)
    assert _makers_of_a_copy(ast.parse("def lay_out():\n    signoff.note_copy(part, plate)")) == {"lay_out"}
