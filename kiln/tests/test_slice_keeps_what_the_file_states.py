"""A slice keeps what the file states: each filament's color, the plastic
each slot is stated as, and the parts on each slot, read back from what the
slicer wrote.

Each file is sliced through the registered ``slice_model`` tool, the door an
agent calls, for a two-filament printer, with every slicer Kiln drives that
is installed here, and the slicer's own output is read as values: the
G-code's per-filament colors and plastics, the filaments it extrudes with,
and the colors the wrapped printer file gives each filament.  A slicer that
keeps one filament for a two-filament file (PrusaSlicer, with no
multi-filament printer profile) passes only when the reply says so.

The same reading is made at every door a slice leaves by: the tool, the
command line's ``kiln slice``, and the slice step the print pipelines share
(quick print, design to G-code, reslice and print).

Public CI has no slicer, so here it skips and says why; the pre-push
slicer-pace gate runs it with the slicers on the machine.  The files and the
readers are ``tests/_stated_files.py``; the same files read without a slicer
are ``test_slice_colors_are_the_files.py``.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("trimesh")

from tests import _stated_files as files  # noqa: E402


def _find(names: tuple[str, ...], mac: str) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


#: The slicers that keep each filament of a file, where this machine has them.
KEEPING: dict[str, str] = {
    name: path
    for name, path in (
        ("orcaslicer", _find(("orca-slicer", "OrcaSlicer", "orcaslicer"),
                             "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer")),
        ("bambustudio", _find(("bambu-studio", "BambuStudio", "bambustudio"),
                              "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio")),
    )
    if path
}

PRUSASLICER = _find(("prusa-slicer", "PrusaSlicer", "prusaslicer"),
                    "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer")

pytestmark = pytest.mark.skipif(
    not KEEPING and not PRUSASLICER,
    reason="no slicer installed: this file reads what a real slicer wrote and has none to read",
)

#: The printer every file is sliced for: one nozzle, a filament changer.
PRINTER = "bambu_a1"


def _as_python_writes_it(tmp_path: Path) -> Path:
    """A Kiln file an agent edited and wrote back with
    Python's XML library, so its palette sits under ``ns1:``."""
    return files.rewrite(files.compose(tmp_path), tmp_path / "written_back.3mf", files.python_xml_round_trip)


def _listed_out_of_order(tmp_path: Path) -> Path:
    return files.compose(tmp_path, second_listed_first=True)


def _bambu_project(tmp_path: Path) -> Path:
    """A slicer project: no palette, the colors and plastics in its own settings."""
    return files.rewrite(
        files.compose(tmp_path), tmp_path / "project.3mf", files.without_palette,
        files.project_settings(types=files.STATED_TYPES),
    )


def _bambu_studio_project(tmp_path: Path) -> Path:
    if not os.access(files.BAMBU_STUDIO, os.X_OK):
        pytest.skip("BambuStudio not installed: no project of its own to read")
    return files.bambu_studio_project(tmp_path, files.BAMBU_STUDIO)


def _prusaslicer_project(tmp_path: Path) -> Path:
    """A project in the form PrusaSlicer saves one: its colors in its own
    settings member.  Written here, since PrusaSlicer's command line saves
    no settings into a project."""
    return files.rewrite(
        files.compose(tmp_path), tmp_path / "prusa.3mf", files.without_palette, files.prusa_project_settings(),
    )


def _base_materials(tmp_path: Path) -> Path:
    """The core 3MF way to state colors, base materials with display colors,
    written here to the 3MF core specification (no exporter that writes it
    is installed here)."""
    return files.rewrite(files.compose(tmp_path), tmp_path / "base.3mf", files.palette_as_basematerials)


FILES = {
    "written_back_by_python": _as_python_writes_it,
    "listed_out_of_order": _listed_out_of_order,
    "slicer_project": _bambu_project,
    "two_slots_one_color": files.compose_three_slots_two_colors,
    "bambu_studio_project": _bambu_studio_project,
    "prusaslicer_project": _prusaslicer_project,
    "base_materials": _base_materials,
    "kiln_composed": files.compose,
}

#: What each file states, slot by slot.
STATED = {name: files.STATED for name in FILES} | {"two_slots_one_color": files.THREE_SLOTS}


def _slice(path: Path, out: Path, slicer: str) -> dict[str, Any]:
    from kiln import server

    reply = asyncio.run(server.mcp.call_tool("slice_model", {
        "input_path": str(path), "output_dir": str(out), "printer_id": PRINTER, "slicer_path": slicer,
    }))
    if isinstance(reply, tuple):
        reply = reply[0]
    blocks = reply if isinstance(reply, list) else reply.content
    return json.loads(blocks[0].text)


def _made(out: Path) -> tuple[str, list[Path]]:
    gcode = sorted(p for p in out.rglob("*.gcode"))
    assert gcode, f"no G-code in {out}: {[p.name for p in out.rglob('*')]}"
    return gcode[0].read_text(encoding="utf-8", errors="replace"), sorted(out.rglob("*.gcode.3mf"))


#: A slicer that cannot open a file at all, recorded so it is said on every
#: run and fails the day it opens (a strict expected failure).
CANNOT_OPEN = {
    ("bambu_studio_project", "orcaslicer"): "OrcaSlicer's command line refuses a project a newer Bambu Studio saved",
}


@pytest.mark.parametrize("slicer", sorted(KEEPING))
@pytest.mark.parametrize("made", sorted(FILES))
def test_each_filament_keeps_what_the_file_states(tmp_path: Path, slicer: str, made: str, request) -> None:
    if (made, slicer) in CANNOT_OPEN:
        request.applymarker(pytest.mark.xfail(strict=True, reason=CANNOT_OPEN[(made, slicer)]))
    source = FILES[made](tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    reply = _slice(source, out, KEEPING[slicer])
    assert reply.get("success") is True, reply
    gcode, wrapped = _made(out)

    stated = STATED[made]
    assert files.gcode_colors(gcode) == stated, "the G-code's filament colors are not the file's"
    assert files.gcode_tools_that_print(gcode) == set(range(len(stated))), "a slot's parts were not printed with that slot"
    if made == "slicer_project":
        assert files.gcode_types(gcode) == files.STATED_TYPES, "the G-code's plastics are not the file's"
    for member, colors in (files.wrapped_colors(wrapped[0]) if wrapped else {}).items():
        assert colors == stated, f"the printer file's {member} is not the file's colors"


def _pipeline_step(path: Path, out: Path, slicer: str) -> tuple[str, str]:
    """The slice step every print pipeline shares: its message, and the
    G-code it made."""
    import time

    from kiln.pipelines import _slice_step
    from kiln.slicer_profiles import resolve_slicer_profile

    step, gcode = _slice_step(
        model_path=str(path), effective_pid=PRINTER, printer_name=None, adapter=None, placement=None,
        profile=resolve_slicer_profile(PRINTER), step_start=time.time(), slicer_path=slicer, output_dir=str(out),
    )
    assert step.success and gcode, step.to_dict()
    _STEP_DATA[str(out)] = step.data
    return step.message, gcode


#: The pipeline step's data, by output folder, for a test to read.
_STEP_DATA: dict[str, dict] = {}


def _command_line(path: Path, out: Path, slicer: str) -> tuple[str, str]:
    """``kiln slice``: what it prints, and the G-code it made."""
    from click.testing import CliRunner

    from kiln.cli.main import cli

    run = CliRunner().invoke(cli, ["slice", str(path), "--printer-id", PRINTER, "--slicer", slicer, "-o", str(out)])
    assert run.exit_code == 0, run.output
    gcode = sorted(out.rglob("*.gcode"))
    assert gcode, run.output
    return run.output, str(gcode[0])


def _tool(path: Path, out: Path, slicer: str) -> tuple[str, str]:
    """``slice_model``: its message and warnings, and the G-code it made."""
    reply = _slice(path, out, slicer)
    assert reply.get("success") is True, reply
    words = " ".join([str(reply.get("message") or ""), *(str(w) for w in reply.get("warnings") or [])])
    return words, str(sorted(out.rglob("*.gcode"))[0])


DOORS = {"slice_model": _tool, "kiln slice": _command_line, "pipeline slice step": _pipeline_step}


@pytest.mark.skipif(not KEEPING, reason="no OrcaSlicer or BambuStudio installed")
@pytest.mark.parametrize("door", ["kiln slice", "pipeline slice step"])
def test_every_door_keeps_the_files_colors(tmp_path: Path, door: str) -> None:
    """slice_model is read above with every slicer; here the other doors,
    with the first slicer that keeps each filament."""
    source = _as_python_writes_it(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    _words, gcode = DOORS[door](source, out, KEEPING[sorted(KEEPING)[0]])
    text = Path(gcode).read_text(encoding="utf-8", errors="replace")
    assert files.gcode_colors(text) == files.STATED
    assert files.gcode_tools_that_print(text) == {0, 1}
    if door == "pipeline slice step":
        sources = _STEP_DATA[str(out)].get("slot_colors")
        assert [s["from"] for s in sources or []] == ["file", "file"], "the step names where each color came from"


@pytest.mark.skipif(PRUSASLICER is None, reason="PrusaSlicer not installed")
@pytest.mark.parametrize("door", sorted(DOORS))
def test_every_door_says_a_slice_that_keeps_one_filament(tmp_path: Path, door: str) -> None:
    """A slice in fewer filaments than the file asks for is said at every
    door, once: what the file stated is lost, and the person is told."""
    source = _as_python_writes_it(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    words, gcode = DOORS[door](source, out, PRUSASLICER)
    text = Path(gcode).read_text(encoding="utf-8", errors="replace")
    if files.gcode_tools_that_print(text) == {0, 1}:
        assert files.gcode_colors(text) == files.STATED
        return
    assert words.startswith("Sliced in ONE color"), f"{door} printed one filament and said: {words[:400]}"
    assert words.count("Sliced in ONE color") == 1, f"{door} said it more than once: {words[:400]}"


@pytest.mark.skipif(not KEEPING, reason="no OrcaSlicer or BambuStudio installed")
def test_a_filament_the_file_gives_no_color_is_never_given_one_as_the_files(tmp_path: Path) -> None:
    """No color stated for either slot: the slicer gets a plain placeholder,
    the reply says which filaments had none, the file says it too, and a
    reader of the file asks the printer for no color for them."""
    from kiln.ams_routing import read_file_filaments
    from kiln.slicer import NOTE_HEAD_LINES, UNSTATED_COLOR, slot_color_sources

    source = files.without_any_color(files.compose(tmp_path), tmp_path / "bare.3mf")
    out = tmp_path / "out"
    out.mkdir()
    reply = _slice(source, out, KEEPING[sorted(KEEPING)[0]])
    assert reply.get("success") is True, reply
    gcode, _ = _made(out)
    assert files.gcode_colors(gcode) == [UNSTATED_COLOR, UNSTATED_COLOR]
    assert [s["from"] for s in reply["slot_colors"]] == ["not_stated", "not_stated"]
    assert "gives no color for filaments 1 and 2" in reply["message"]
    assert slot_color_sources(gcode.splitlines()[:NOTE_HEAD_LINES]) == ["not_stated", "not_stated"]
    gcode_path = sorted(out.rglob("*.gcode"))[0]
    assert [f.hex6 for f in read_file_filaments(str(gcode_path)).filaments] == [None, None]


@pytest.mark.skipif(PRUSASLICER is None, reason="PrusaSlicer not installed")
def test_a_file_sliced_into_fewer_colors_is_held_at_the_start_until_the_person_says(tmp_path: Path) -> None:
    """The flattened slice carries its note; the start holds it, and lets it
    print only once the person chose to print it in one color."""
    from kiln.printers import print_gate

    source = _as_python_writes_it(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    words, gcode = DOORS["slice_model"](source, out, PRUSASLICER)
    text = Path(gcode).read_text(encoding="utf-8", errors="replace")
    if files.gcode_tools_that_print(text) == {0, 1}:
        pytest.skip("this PrusaSlicer kept both filaments: nothing is held")
    held = print_gate._colors_flattened_verdict(gcode, Path(gcode).name, None)
    assert held is not None and held["code"] == print_gate.COLORS_FLATTENED_CODE
    assert held["colors_in_file"] == 2 and held["printed_in"] == 1
    # The file wrapped for the printer, its header and start lines above the
    # note, is held the same.
    wrapped = sorted(out.rglob("*.gcode.3mf"))
    assert wrapped, "no file wrapped for the printer"
    held_wrapped = print_gate._colors_flattened_verdict(str(wrapped[0]), wrapped[0].name, None)
    assert held_wrapped is not None and held_wrapped["code"] == print_gate.COLORS_FLATTENED_CODE
    import contextvars

    def chosen() -> object:
        print_gate.answer_one_color(False)
        return print_gate._colors_flattened_verdict(gcode, Path(gcode).name, None)

    assert contextvars.copy_context().run(chosen) is None
    # The print's record says so: N colors in the file, printed in one, and
    # that the person agreed.
    from kiln.print_lineage import resolve

    kept = resolve(Path(gcode).name, local_paths=[gcode]).get("colors_flattened")
    assert kept == {"in_file": 2, "printed": 1, "agreed": True}, kept


@pytest.mark.skipif(not KEEPING, reason="no OrcaSlicer or BambuStudio installed")
def test_a_filament_the_file_leaves_takes_the_color_loaded_at_the_tool_door(tmp_path: Path, monkeypatch) -> None:
    """Through the tool door, which names a printer rather than handing one
    over: a filament the file gives no color takes the color loaded in the
    printer's slot, and the printer is asked once."""
    import kiln.slicer_filament as slicer_filament

    asked: list[object] = []

    def loaded(adapter: object) -> list[str | None]:
        asked.append(adapter)
        return ["#123456", "#654321"]

    import kiln.server as server

    printer = object()
    monkeypatch.setattr(server, "_resolve_adapter", lambda _name=None, *a, **k: printer)
    monkeypatch.setattr(slicer_filament, "loaded_slot_colors", loaded)
    source = files.without_any_color(files.compose(tmp_path), tmp_path / "bare.3mf")
    out = tmp_path / "out"
    out.mkdir()
    reply = _slice(source, out, KEEPING[sorted(KEEPING)[0]])
    assert reply.get("success") is True, reply
    gcode, _ = _made(out)
    assert files.gcode_colors(gcode) == ["#123456", "#654321"]
    assert [s["from"] for s in reply["slot_colors"]] == ["loaded", "loaded"]
    assert asked == [printer], "the printer is asked once, and only when a slot needs it"


@pytest.mark.skipif(not KEEPING, reason="no OrcaSlicer or BambuStudio installed")
def test_a_file_that_states_its_colors_never_asks_the_printer(tmp_path: Path, monkeypatch) -> None:
    import kiln.slicer_filament as slicer_filament

    monkeypatch.setattr(slicer_filament, "loaded_slot_colors", lambda _adapter: pytest.fail("the printer was asked"))
    out = tmp_path / "out"
    out.mkdir()
    reply = _slice(files.compose(tmp_path), out, KEEPING[sorted(KEEPING)[0]])
    assert reply.get("success") is True, reply
    assert [s["from"] for s in reply["slot_colors"]] == ["file", "file"]
