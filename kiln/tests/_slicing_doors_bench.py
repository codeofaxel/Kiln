"""Every tool that slices, and a call that makes each one slice.

Everything a call passes is real: the tool wrapper, the question to the
person, the gates, the pipelines, the queue.  Stood in are the slicers on this
computer (programs that do nothing), the slice itself, the printer
(``tests/_approval_bench.py``), the network and what draws a model.  The slice
stand-in picks its slicer the way a real slice does and says so the way a real
slice does, so what a door hands on, and what it answers, is the door's own.
"""

from __future__ import annotations

import json
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kiln import plate_state, server, slicer, slicer_choice
from kiln.monitor_twin import note_sliced
from kiln.printers.base import PrinterStatus
from tests._approval_bench import PRINTER, Shop, gcode, open_shop
from tests.test_plate_placement_doors import _cube

MODEL = "prusa_mk4"


class SlicingDoors:
    """A person's computer with slicers on it, one printer, and every slice
    made there: ``made`` holds the slicer each was made with, ``asked`` what
    each was asked to be made with."""

    def __init__(self, shop: Shop, folder: Path, install: Callable[..., dict[str, str]]) -> None:
        self.shop = shop
        self.folder = folder
        self.install = install
        self.part = _cube(folder / "bracket.stl", off=(100.0, 100.0, 0.0))
        self.made: list[str] = []
        self.asked: list[str | None] = []
        self.generated: list[str] = []
        self.plan_id = ""
        #: What Kiln's servers say of a slice another slicer here would suit
        #: better, and the slices they were asked about.
        self.suggest: Callable[[dict[str, Any]], dict[str, Any] | None] = lambda job: None
        self.compared: list[dict[str, Any]] = []

    def slice(self, input_path: str, *, output_dir: str | None = None, output_name: str | None = None,
              slicer_path: str | None = None, **_: Any) -> Any:
        """:func:`kiln.slicer._slice_file` with no slicer started: the model
        the file came from is recorded as a real slice records it."""
        self.asked.append(slicer_path)
        choice = slicer_choice.choose(slicer_path)
        out = Path(output_dir or self.folder / "sliced") / (output_name or f"{Path(input_path).stem}.gcode")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(gcode())
        note_sliced(input_path, str(out))
        self.made.append(slicer_choice.said_name(choice.info))
        result = slicer.SliceResult(
            success=True, output_path=str(out), slicer=choice.info.name,
            message=f"Sliced {Path(input_path).name} -> {out.name}",
        )
        slicer._say_slicer(result, choice)
        return result

    def serve(self, tool: str, **asked: Any) -> dict[str, Any]:
        """Kiln's servers, for the two answers a door here needs: where a
        run's copies go, and whether another slicer suits a job better."""
        if tool == "plan_fleet_fill":
            from tests.test_fleet_fill_door import _fill

            return {"success": True, "fill": _fill(**{PRINTER: (2, 2, 1, "clear")})}
        if tool == "slicer_advice":
            self.compared.append(asked)
            return {"success": True, "suggestion": self.suggest(asked)}
        return {"status": "error", "error": "no network in tests"}

    @property
    def sent_or_started(self) -> list[Any]:
        """What reached the printer or the queue."""
        return [*self.shop.printer.held, *self.shop.printer.started, *server._get_queue().list_jobs()]

    def call(self, door: str, **more: Any) -> dict[str, Any]:
        """*door* called the way a connected app calls it."""
        return self.shop.call(door, **{**CALLS[door](self), **more})

    def shown(self, door: str) -> dict[str, str]:
        """What proves the person was shown the part, for a door that takes it."""
        takes = server.mcp._tool_manager._tools[door].parameters["properties"]
        return {"preview_token": self.shop.token(self.part)} if "preview_token" in takes else {}


def _on_the_printer(**arguments: Any) -> dict[str, Any]:
    return {**arguments, "printer_name": PRINTER, "printer_id": MODEL}


def _recipe(at: SlicingDoors) -> dict[str, Any]:
    from kiln.design_recipe import create_recipe, save_recipe

    folder = at.folder / "design"
    folder.mkdir(exist_ok=True)
    save_recipe(create_recipe("bracket", [
        {"name": "bracket", "role": "structural", "stl_path": at.part, "color": "white"},
    ]), str(folder))
    return {"recipe_path": str(folder)}


#: One call for each tool that slices.  A new one is added here, or
#: ``test_every_slicing_tool_takes_the_slicer.py`` says it is missing.
CALLS: dict[str, Callable[[SlicingDoors], dict[str, Any]]] = {
    "slice_model": lambda at: {"input_path": at.part, "printer_id": MODEL},
    "reslice_with_overrides": lambda at: {
        "input_path": at.part, "printer_id": MODEL, "overrides": '{"brim_width": "5"}',
    },
    "slice_and_estimate": lambda at: {"input_path": at.part, "printer_id": MODEL},
    "estimate_print_time": lambda at: {"file_path": at.part, "printer_id": MODEL},
    "design_to_gcode_pipeline": lambda at: {"description": "a wall bracket", "printer_model": MODEL},
    "rebuild_design": _recipe,
    "slice_and_print": lambda at: _on_the_printer(input_path=at.part, skip_validation=True),
    "retry_print_with_fix": lambda at: _on_the_printer(
        model_path=at.part, skip_validation=True, skip_diagnosis=True,
    ),
    "generate_and_print": lambda at: _on_the_printer(prompt="a bracket", provider="bench"),
    "run_quick_print": lambda at: _on_the_printer(model_path=at.part, skip_validation=True),
    "run_reslice_and_print": lambda at: _on_the_printer(model_path=at.part, skip_validation=True),
    "run_benchmark": lambda at: _on_the_printer(model_path=at.part, skip_validation=True),
    "reprint_with_material": lambda at: _on_the_printer(file_path=at.part, material_id="PLA"),
    "smart_reprint": lambda at: _on_the_printer(file_name=at.part, material_id="PLA"),
    "multi_copy_print": lambda at: _on_the_printer(model_path=at.part, copies=2),
    "multi_material_print": lambda at: _on_the_printer(objects_json=json.dumps(
        [{"file_path": at.part, "material_id": "pla"}, {"file_path": at.part, "material_id": "pla"}],
    )),
    "multi_color_copies": lambda at: {"model_path": at.part, "ams_slots": [0, 1], "printer_id": MODEL},
    "plan_multi_copy_split": lambda at: {
        "file_path": at.part, "copies": 4, "material": "PLA",
        **({"plan_id": at.plan_id, "submit": True} if at.plan_id else {}),
    },
}

#: What :data:`CALLS` leaves on the printer or in the queue when it goes well.
STARTS_OR_QUEUES = frozenset({
    "slice_and_print", "retry_print_with_fix", "run_quick_print", "run_reslice_and_print", "run_benchmark",
    "reprint_with_material", "smart_reprint", "multi_copy_print", "multi_material_print", "multi_color_copies",
    "generate_and_print",
})


def open_doors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, install: Callable[..., dict[str, str]], *,
    slices_stood_in: bool = True, bench: type[SlicingDoors] = SlicingDoors, **printers: Any,
) -> Any:
    """The *bench*, with *printers* on it (one, named :data:`PRINTER`, when none
    are given).  With *slices_stood_in* off, the slicing step is the real one
    and starts the program at the slicer's path (``tests/_a_slicer_program.py``)."""
    from kiln import persistence, served_answer
    from kiln.generation.base import GenerationJob, GenerationResult, GenerationStatus
    from kiln.persistence import KilnDB
    from kiln.plugins import recovery_tools
    from kiln.queue import PrintQueue

    # A temporary folder of its own: `multi_material_print` builds every plate
    # at one place in the shared one, where another test's would replace it.
    (tmp_path / "temp").mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path / "temp"))
    at = bench(open_shop(monkeypatch, tmp_path, **printers), tmp_path, install)
    if slices_stood_in:
        monkeypatch.setattr(slicer, "_slice_file", at.slice)
    queue = PrintQueue()
    monkeypatch.setattr(server, "_get_queue", lambda: queue)
    db = KilnDB(str(tmp_path / "kiln.db"))
    monkeypatch.setattr(persistence, "get_db", lambda: db)
    monkeypatch.setattr("kiln.account_plan._covers", lambda needed: True)
    monkeypatch.setattr(recovery_tools, "_model_time_cache", {})
    monkeypatch.setattr(server, "_pro_api_call", at.serve)
    monkeypatch.setattr(served_answer, "_service_down_until", 0.0)

    class _Provider:
        display_name = "bench"

        def generate(self, prompt: str, **_kw: Any) -> GenerationJob:
            at.generated.append(prompt)
            return GenerationJob(id="job-1", provider="bench", prompt=prompt, status=GenerationStatus.SUCCEEDED)

        def download_result(self, job_id: str, **_kw: Any) -> GenerationResult:
            return GenerationResult(
                job_id=job_id, provider="bench", local_path=at.part, format="stl", file_size_bytes=1, prompt="",
            )

    monkeypatch.setattr(server, "_get_generation_provider", lambda *_a, **_k: _Provider())
    # OpenSCAD stood in: the model it would write is the bracket.
    monkeypatch.setattr(
        "kiln.parametric.compile_scad_code",
        lambda _code, output_path=None, **_kw: str(shutil.copyfile(at.part, output_path or at.folder / "made.stl")),
    )
    # A plate of several colors prints on this printer as it would on one Kiln
    # drives the changer of.
    monkeypatch.setattr(server, "_refuse_undriven_multi_material", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "ams_status", lambda *_a, **_k: {
        "success": True, "units": [{"unit_id": "0", "trays": [
            {"slot": str(i), "tray_type": "PLA", "tray_color": color, "remain": 90, "remaining_known": True}
            for i, color in enumerate(("FF6A13FF", "FFFFFFFF"))
        ]}],
    })
    return at


def queue_turns(at: SlicingDoors, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """The queue's next turn on a cleared plate, through its scheduler, for
    copies of a part that four of fill the plate."""
    from kiln.events import EventBus
    from kiln.scheduler import JobScheduler

    bus = EventBus()
    monkeypatch.setattr(server, "_get_event_bus", lambda: bus)
    scheduler = JobScheduler(server._get_queue(), server._get_registry(), bus, poll_interval=0.1, max_retries=0)

    def _and_wait(work: Callable[[], None]) -> None:
        plate = threading.Thread(target=work)
        plate.start()
        plate.join()

    scheduler._spawn = _and_wait
    at.part = _cube(at.folder / "box.stl", 90.0, off=(20.0, 20.0, 0.0))

    def turn() -> None:
        at.shop.printer.status = PrinterStatus.IDLE
        scheduler.tick()  # the last print is over, its part on the plate
        plate_state.mark_clear(at.shop.printer, "human")
        scheduler.tick()

    return turn


def nothing_was_done(at: SlicingDoors) -> SimpleNamespace:
    """What a refused call must leave: no slice, nothing made, nothing sent
    or queued, and nobody asked."""
    return SimpleNamespace(
        slices=at.made, generated=at.generated, sent=at.sent_or_started, questions=at.shop.codes,
    )
