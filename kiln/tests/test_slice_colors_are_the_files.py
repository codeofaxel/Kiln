"""The colors a slice gives each filament are the ones the file states.

A 3MF states its colors in several ways, and every one is the file's own
word for what each filament slot prints in:

* a palette in the materials extension, under whatever prefix the writer
  bound to that namespace (``m:``, the ``ns1:`` Python's XML library picks,
  or the default namespace);
* the core ``basematerials``' display colors;
* which parts the file puts on which slot, each part carrying a palette
  color, in whatever order the parts are listed;
* a slicer project's own per-slot setting (``filament_colour`` saved by
  Bambu Studio and OrcaSlicer, ``extruder_colour`` by PrusaSlicer).

Each case reads back, as values, the color per slot the slice step hands the
slicer (:func:`kiln.multicolor_3mf.multicolor_filament_colors` over
:func:`kiln.multicolor_3mf.detect_3mf_multicolor`).  A stand-in color is
allowed only for a slot the file gives none.  The same files sliced through
``slice_model`` with every slicer installed are
``test_slice_keeps_what_the_file_states.py``.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("trimesh")

from kiln.multicolor_3mf import detect_3mf_multicolor, multicolor_filament_colors  # noqa: E402
from tests import _stated_files as files  # noqa: E402


def _slot_colors(path: Path) -> list[str]:
    evidence = detect_3mf_multicolor(str(path))
    assert evidence is not None, "a two-filament file read as one filament"
    return multicolor_filament_colors(evidence, int(evidence["filament_slots_needed"]))


def test_a_palette_under_the_m_prefix(tmp_path: Path) -> None:
    assert _slot_colors(files.compose(tmp_path)) == files.STATED


@pytest.mark.parametrize("prefix", [b"ns1", b"mat", b"material"])
def test_a_palette_under_any_prefix_bound_to_the_materials_namespace(tmp_path: Path, prefix: bytes) -> None:
    path = files.rewrite(files.compose(tmp_path), tmp_path / "renamed.3mf", files.prefix_renamed(prefix))
    raw = zipfile.ZipFile(path).read(files.MODEL)
    assert b"<m:" not in raw and b"<" + prefix + b":color " in raw
    assert _slot_colors(path) == files.STATED


def test_a_palette_in_the_default_namespace(tmp_path: Path) -> None:
    path = files.rewrite(files.compose(tmp_path), tmp_path / "default.3mf", files.palette_in_default_namespace)
    assert _slot_colors(path) == files.STATED


def test_a_file_written_back_by_pythons_xml_library(tmp_path: Path) -> None:
    path = files.rewrite(files.compose(tmp_path), tmp_path / "round_trip.3mf", files.python_xml_round_trip)
    raw = zipfile.ZipFile(path).read(files.MODEL)
    assert b"<m:color " not in raw and re.search(rb"<ns\d+:color ", raw), "the library kept the prefix"
    assert _slot_colors(path) == files.STATED


def test_parts_listed_in_another_order_than_their_slots(tmp_path: Path) -> None:
    """The orange part is listed first and sits on slot 2: slot 1 is still
    the charcoal part's."""
    assert _slot_colors(files.compose(tmp_path, second_listed_first=True)) == files.STATED


def test_two_slots_stated_in_one_color(tmp_path: Path) -> None:
    """Copies printed in colors: slot 3 is charcoal like slot 1, never a
    stand-in because the palette lists charcoal once."""
    assert _slot_colors(files.compose_three_slots_two_colors(tmp_path)) == files.THREE_SLOTS


def test_base_materials_display_colors(tmp_path: Path) -> None:
    path = files.rewrite(files.compose(tmp_path), tmp_path / "base.3mf", files.palette_as_basematerials)
    assert _slot_colors(path) == files.STATED


def test_a_bambu_or_orca_project_states_its_slot_colors(tmp_path: Path) -> None:
    path = files.rewrite(
        files.compose(tmp_path), tmp_path / "project.3mf", files.without_palette, files.project_settings(),
    )
    assert _slot_colors(path) == files.STATED


def test_a_prusaslicer_project_states_its_slot_colors(tmp_path: Path) -> None:
    path = files.rewrite(
        files.compose(tmp_path), tmp_path / "prusa.3mf", files.without_palette, files.prusa_project_settings(),
    )
    assert _slot_colors(path) == files.STATED


def test_the_object_settings_colors_are_the_files(tmp_path: Path) -> None:
    """No palette at all: each part's color in the file's object settings
    still states its slot's color."""
    path = files.rewrite(files.compose(tmp_path), tmp_path / "settings_only.3mf", files.without_palette)
    assert _slot_colors(path) == files.STATED


def test_a_file_that_states_no_color_gets_none_made_up(tmp_path: Path) -> None:
    """A slot the file gives no color has none here: never a stand-in
    passed off as the file's."""
    path = files.without_any_color(files.compose(tmp_path), tmp_path / "bare.3mf")
    assert _slot_colors(path) == [None, None]


@pytest.mark.parametrize(
    "body",
    [
        b'<m:colorgroup id="1">' * 20_000,
        b'<basematerials id="1">' * 20_000,
        b'<triangle v1="1" ' * 20_000,
        b'<m:color color="#FFFFFF" ' * 20_000,
    ],
    ids=["unclosed color groups", "unclosed base materials", "tags with no end", "colors with no end"],
)
def test_a_hostile_file_is_read_in_one_pass(tmp_path: Path, body: bytes) -> None:
    """A 3MF is a stranger's file.  Twenty thousand elements that never
    close, in a few hundred kilobytes, are read in a fraction of a second;
    a scan that looked for each one's end from its start took half a
    minute here, and a file a hundred times that size would hold a server."""
    import time

    head = (
        b'<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        b'xmlns:m="http://schemas.microsoft.com/3dmanufacturing/material/2015/02"><resources>'
    )
    path = tmp_path / "hostile.3mf"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(files.MODEL, head + body)
        zf.writestr("Metadata/model_settings.config", b"<config>" + b'<object id="1"><part id="2">' * 5_000)
    started = time.monotonic()
    detect_3mf_multicolor(str(path))
    assert time.monotonic() - started < 3.0


def test_a_file_whose_note_says_its_colors_were_folded_is_held_until_the_person_says(tmp_path: Path) -> None:
    """The start reads the file's own note (written when it was sliced), so a
    file started later, from anywhere, is held too; the person's choice of
    feed lets it print, and the print's record says they agreed."""
    import contextvars

    from kiln.printers import print_gate
    from kiln.slicer import COLORS_FLATTENED_LINE

    gcode = tmp_path / "plate.gcode"
    gcode.write_text(COLORS_FLATTENED_LINE + '{"v":1,"in_file":3,"printed":1}\nG28\nG1 X1 E1\n')
    held = print_gate._colors_flattened_verdict(str(gcode), "plate.gcode", None)
    assert held["code"] == print_gate.COLORS_FLATTENED_CODE and held["blocked"] is True
    assert held["reason"].startswith("plate.gcode has 3 colors and was sliced to print in one color. Kiln did not start it.")

    def after_the_choice() -> object:
        print_gate.answer_one_color(False)
        return print_gate._colors_flattened_verdict(str(gcode), "plate.gcode", None)

    assert contextvars.copy_context().run(after_the_choice) is None
    plain = tmp_path / "plain.gcode"
    plain.write_text("G28\nG1 X1 E1\n")
    assert print_gate._colors_flattened_verdict(str(plain), "plain.gcode", None) is None


def test_the_printers_own_copy_of_one_is_not_called_unsafe(tmp_path: Path, monkeypatch) -> None:
    """Only Kiln writes that note, so the copy read back from the printer is Kiln's own file."""
    from kiln.printers import print_gate
    from kiln.printers.creality import CrealityAdapter
    from kiln.slicer import COLORS_FLATTENED_LINE

    copy = tmp_path / "read-back.gcode"
    copy.write_text(COLORS_FLATTENED_LINE + '{"v":1,"in_file":2,"printed":1}\nG28\nG1 X1 Y1 E1\n')
    monkeypatch.setattr(print_gate, "_fetch_printer_copy", lambda *_: str(copy))
    monkeypatch.setattr(CrealityAdapter, "_resolve_moonraker_url", lambda self: "http://127.0.0.1:9")
    held = print_gate.run_adapter_gate(CrealityAdapter("127.0.0.1", model="k2_plus"), "plate.gcode", {})
    assert held["code"] == print_gate.COLORS_FLATTENED_CODE and "Kiln did not start it" in held["reason"]
    assert "not safe to start" not in held["reason"] and "current Kiln" not in held["reason"]


def test_every_start_meets_the_hold_and_every_feed_choice_answers_it() -> None:
    """The hold sits in the start step every start passes through; and every
    function that takes a feed (``use_ams``) and starts a print passes it to
    the one reader of the answer, so the words the hold asks for work at its
    door (`kiln print --no-ams` included)."""
    import ast
    import importlib
    import inspect

    from kiln.printers import print_gate

    def calls(tree: ast.AST, *names: str) -> bool:
        return any(
            isinstance(n, ast.Call) and (getattr(n.func, "id", None) in names or getattr(n.func, "attr", None) in names)
            for n in ast.walk(tree)
        )

    gate_src = ast.parse(inspect.getsource(print_gate))
    gates = [f for f in ast.walk(gate_src) if isinstance(f, ast.FunctionDef) and calls(f, "_filament_path_verdict")]
    assert gates and all(calls(f, "_colors_flattened_verdict") for f in gates)

    deaf: list[str] = []
    for name in ("kiln.server", "kiln.cli.main", "kiln.pipelines", "kiln.plugins.slicer_tools",
                 "kiln.plugins.smart_print_tools", "kiln.plugins.generation_ai_tools", "kiln.print_doors"):
        tree = ast.parse(inspect.getsource(importlib.import_module(name)))
        for f in ast.walk(tree):
            if not isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            takes_feed = any(a.arg == "use_ams" for a in [*f.args.args, *f.args.kwonlyargs])
            # A printer started directly (adapter.start_print); a call to the
            # start_print tool reads the answer there.
            starts = any(
                isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "start_print"
                for n in ast.walk(f)
            )
            if takes_feed and starts and not calls(f, "answer_one_color", "_resolve_use_ams"):
                deaf.append(f"{name}.{f.name}")
    assert not deaf, deaf


def test_a_note_in_a_file_wrapped_for_the_printer_is_read(tmp_path: Path) -> None:
    """A file wrapped for a Bambu printer carries its header and start lines
    above Kiln's notes, and its printed G-code runs to megabytes: both notes
    are still read, so both holds see them."""
    from kiln import color_only
    from kiln.printers import print_gate
    from kiln.slicer import COLORS_FLATTENED_LINE

    header = "".join(f"; header line {i}\n" for i in range(700))
    notes = (
        COLORS_FLATTENED_LINE + '{"v":1,"in_file":2,"printed":1}\n'
        + color_only.LINE_PREFIX + '{"v":1,"base":1,"look":[{"name":"Logo","filament":2}],"what":"mark"}\n'
    )
    body = "G1 X1 Y1 E0.1\n" * 200_000
    wrapped = tmp_path / "plate.gcode.3mf"
    with zipfile.ZipFile(wrapped, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_1.gcode", header + notes + body)
    assert wrapped.stat().st_size < 2_000_000
    assert color_only.read_note(str(wrapped)) is not None
    held = print_gate._colors_flattened_verdict(str(wrapped), wrapped.name, None)
    assert held is not None and held["code"] == print_gate.COLORS_FLATTENED_CODE


def test_a_binary_gcode_slice_is_never_written_into(tmp_path: Path) -> None:
    """A slice made as binary G-code (a person's own profile can ask the
    slicer for one) is never written into: text above its header would
    make a file no printer reads.  Neither the color notes nor the
    color-only note touch it."""
    from kiln import color_only
    from kiln.slicer import SliceResult, carry_color_notes
    from tests._binary_gcode import write_binary_gcode

    made = write_binary_gcode(tmp_path / "plate.gcode", "G28\nT0\nG1 X1 E1\n")
    before = Path(made).read_bytes()
    result = SliceResult(
        success=True, output_path=made, message="Sliced.",
        slot_colors=[{"slot": 1, "color": "#808080", "from": "not_stated"}],
        multicolor_flattened={"colors_in_file": 2, "distinct_tools": 1, "said": "x"},
    )
    carry_color_notes(result)
    source = files.compose(tmp_path)
    color_only.write_into_3mf(str(source), color_only.make_note([{"filament": 2, "name": "Logo"}]))
    color_only.carry_into_gcode(str(source), made)
    assert Path(made).read_bytes() == before


@pytest.mark.parametrize(("use_ams", "agreed"), [(False, True), ("false", True), (True, False), ("true", False), ("auto", False)])
def test_only_a_person_saying_one_feed_answers_the_hold(use_ams: object, agreed: bool) -> None:
    """Only an explicit one-feed answer (``use_ams`` false) is the person
    agreeing to print a multi-color file in one color; a true or "auto" is
    a choice of feed and answers nothing."""
    import contextvars
    from unittest.mock import MagicMock

    from kiln import server
    from kiln.printers import print_gate

    def decide() -> bool:
        server._resolve_use_ams(use_ams, None, MagicMock())
        return print_gate._ONE_COLOR.get()

    assert contextvars.Context().run(decide) is agreed


def test_an_answer_is_one_start_and_a_later_feed_takes_it_back(tmp_path: Path) -> None:
    """An answer lasts one start: a later feed choice takes it back, and the
    start it answers uses it up."""
    import contextvars

    from kiln.printers import print_gate
    from kiln.slicer import COLORS_FLATTENED_LINE

    gcode = tmp_path / "plate.gcode"
    gcode.write_text(COLORS_FLATTENED_LINE + '{"v":1,"in_file":2,"printed":1}\nG28\n')

    def run() -> list[bool]:
        held = []
        print_gate.answer_one_color(False)
        print_gate.answer_one_color("auto")
        held.append(print_gate._colors_flattened_verdict(str(gcode), "plate.gcode", None) is not None)
        print_gate.answer_one_color("false")
        held.append(print_gate._colors_flattened_verdict(str(gcode), "plate.gcode", None) is not None)
        held.append(print_gate._colors_flattened_verdict(str(gcode), "plate.gcode", None) is not None)
        return held

    assert contextvars.Context().run(run) == [True, False, True]


_FOUR_TRAYS = {
    "success": True,
    "units": [{"trays": [
        {"slot": 0, "tray_type": "PLA", "tray_color": "FF0000FF"},
        {"slot": 1, "tray_type": "PLA", "tray_color": "00FF00FF"},
        {"slot": 2, "tray_type": "PLA", "tray_color": "0000FFFF"},
        {"slot": 3, "tray_type": "PLA", "tray_color": "FFFF00FF"},
    ]}],
}


def _box_stl(tmp_path: Path, name: str) -> str:
    import trimesh

    path = tmp_path / f"{name}.stl"
    trimesh.creation.box(extents=(10, 10, 4)).export(path)
    return str(path)


def test_copies_on_chosen_trays_carry_those_trays_colors(tmp_path: Path, monkeypatch) -> None:
    """Copies on trays the person chose, with no colors given, carry the
    colors those trays hold, never a palette nobody chose."""
    from unittest import mock

    from kiln import server

    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setattr(server, "_adapter", None)
    with mock.patch.object(server, "_check_auth", return_value=None), \
            mock.patch.object(server, "run_reslice_and_print", return_value={"success": True, "gcode_path": "/x.gcode"}), \
            mock.patch.object(server, "ams_status", return_value=_FOUR_TRAYS):
        reply = server.multi_color_copies(model_path=_box_stl(tmp_path, "part"), ams_slots=[2, 0], spacing_mm=10.0)
    assert reply.get("multi_color_copies") is True, reply
    assert _slot_colors(Path(reply["multi_color_3mf"])) == ["#0000FF", "#FF0000"]


def test_objects_given_no_color_get_none_made_up_in_the_file(tmp_path: Path, monkeypatch) -> None:
    """An object given no color is written with none: the slice then says
    so, rather than reading a made-up color as the file's."""
    import json
    from unittest import mock

    from kiln import server

    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setattr(server, "_adapter", None)
    objects = [{"file_path": _box_stl(tmp_path, "a"), "material_id": "pla"},
               {"file_path": _box_stl(tmp_path, "b"), "material_id": "petg"}]
    with mock.patch.object(server, "_check_auth", return_value=None), \
            mock.patch.object(server, "run_reslice_and_print", return_value={"success": True, "gcode_path": "/x.gcode"}):
        reply = server.multi_material_print(objects_json=json.dumps(objects), auto_ams=False)
    assert reply.get("multi_material") is True, reply
    assert _slot_colors(Path(reply["multi_material_3mf"])) == [None, None]


def test_command_line_copies_carry_their_trays_colors() -> None:
    """`kiln slice --copies` on a Bambu printer labels each copy with the
    color its tray holds, as the printer reports it; a tray it does not
    report is plain gray."""
    from types import SimpleNamespace
    from unittest import mock

    from kiln.ams_routing import Tray
    from kiln.cli import main
    from kiln.slicer import UNSTATED_COLOR

    status = SimpleNamespace(slots=(
        Tray(slot=0, material="PLA", hex6="FF0000", unit=0), Tray(slot=2, material="PLA", hex6="0000FF", unit=0),
    ))
    with mock.patch("kiln.multi_material.multi_material_status", return_value=status):
        assert main._tray_colors_for(object(), [2, 0, 1]) == ["#0000FF", "#FF0000", UNSTATED_COLOR]


def test_every_note_kept_on_a_slices_record_is_read_back() -> None:
    """Every note a writer keeps on a slice's record by name is one the
    record's answer reads back (a note with a reader of its own names it
    here): a note written and never read is said by nobody."""
    import ast
    import inspect
    from pathlib import Path as _Path

    import kiln
    from kiln import print_lineage

    own_readers = {
        print_lineage.SPEED_BY_HEIGHT_KEY: print_lineage.speed_by_height_of,
        "untried_changes": print_lineage.untried_changes,
    }
    read_back = inspect.getsource(print_lineage._answer)
    kept: set[str] = set()
    for source in _Path(kiln.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if (isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "_note_on_record"
                    and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)):
                kept.add(node.args[1].value)
    assert {"slot_colors", "colors_flattened"} <= kept
    unread = sorted(key for key in kept if f'"{key}"' not in read_back and key not in own_readers)
    assert not unread, f"kept on the record and never read back: {unread}"
