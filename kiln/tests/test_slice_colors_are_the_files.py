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


def test_a_slot_the_file_gives_no_color_gets_a_stand_in_and_only_that_slot(tmp_path: Path) -> None:
    path = files.rewrite(files.compose(tmp_path), tmp_path / "bare.3mf", files.without_palette)
    colors = _slot_colors(path)
    assert len(colors) == 2 and all(re.fullmatch(r"#[0-9A-F]{6}", c) for c in colors)
    assert colors[0] != colors[1]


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
