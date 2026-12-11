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


FILES = {
    "written_back_by_python": _as_python_writes_it,
    "listed_out_of_order": _listed_out_of_order,
    "slicer_project": _bambu_project,
    "two_slots_one_color": files.compose_three_slots_two_colors,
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


@pytest.mark.parametrize("slicer", sorted(KEEPING))
@pytest.mark.parametrize("made", sorted(FILES))
def test_each_filament_keeps_what_the_file_states(tmp_path: Path, slicer: str, made: str) -> None:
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
    return step.message, gcode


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
    assert words.count("Multicolor flattened") == 1, f"{door} printed one filament and said: {words[:400]}"
