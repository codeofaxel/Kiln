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
        print_gate.print_in_one_color()
        return print_gate._colors_flattened_verdict(str(gcode), "plate.gcode", None)

    assert contextvars.copy_context().run(after_the_choice) is None
    plain = tmp_path / "plain.gcode"
    plain.write_text("G28\nG1 X1 E1\n")
    assert print_gate._colors_flattened_verdict(str(plain), "plain.gcode", None) is None


def test_every_start_meets_the_hold_and_the_choice_of_feed_answers_it() -> None:
    """The hold sits in the start step every start passes through, and the
    one spool decision every print door makes answers it."""
    import ast
    import inspect

    from kiln import server
    from kiln.printers import print_gate

    def calls(func, name: str) -> bool:
        tree = ast.parse(inspect.getsource(func).lstrip())
        return any(
            isinstance(n, ast.Call) and (getattr(n.func, "id", None) == name or getattr(n.func, "attr", None) == name)
            for n in ast.walk(tree)
        )

    gate = [f for f in vars(print_gate).values() if callable(f) and getattr(f, "__module__", "") == print_gate.__name__
            and calls(f, "_filament_path_verdict")]
    assert gate and all(calls(f, "_colors_flattened_verdict") for f in gate)
    assert calls(server._resolve_use_ams, "print_in_one_color")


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
