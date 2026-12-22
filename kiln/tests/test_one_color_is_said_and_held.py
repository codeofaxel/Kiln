"""A slice that prints a file of several colors in one says so, and is held.

Pinned here, with a stand-in for the slicer: the reply says the file came out
in one color, what to do next, and nothing that contradicts it, on a printer
of one nozzle, of several, and one that feeds one filament; and the start
check holds the file until the person says, when it is sliced again into the
same folder and when the slicer wrote the print package itself.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from kiln import slicer as sl
from tests.test_slicer_multi_nozzle import _profile as _several_nozzle_profile
from tests.test_slicer_multi_nozzle import _slicer_that_writes, _studio, _write_package

_ONE_FILAMENT = "T0\nG1 X1 E1\n"
_FACES = ((0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
          (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7))


def _two_colors(path: Path) -> str:
    """A 24 mm block carrying two colors and naming no filament for either."""
    from kiln.multicolor_3mf import _CONTENT_TYPES, _RELS

    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for z in (0, 6) for x, y in ((0, 0), (24, 0), (24, 24), (0, 24)))
    triangles = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in _FACES)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr(
            "3D/3dmodel.model",
            '<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter"'
            ' xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
            ' xmlns:m="http://schemas.microsoft.com/3dmanufacturing/material/2015/02"><resources>'
            '<m:colorgroup id="9"><m:color color="#303030"/><m:color color="#FF6B2B"/></m:colorgroup>'
            f'<object id="1" type="model"><mesh><vertices>{vertices}</vertices><triangles>{triangles}</triangles></mesh></object>'
            '</resources><build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 90 90 0"/></build></model>',
        )
    return str(path)


@pytest.fixture
def slice_it(monkeypatch, tmp_path):
    """Slice the two-color block with a stand-in that prints it in one filament."""
    from kiln.slicer_profiles import resolve_slicer_profile

    monkeypatch.setattr(sl, "find_slicer", lambda path=None: sl.SlicerInfo(path="/fake/PrusaSlicer", name="prusa-slicer", version="PrusaSlicer-2.9.4"))
    orca = sl.SlicerInfo(path="/fake/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2:")
    monkeypatch.setattr(sl, "_find_bambu_dialect_slicer", lambda **_kw: orca)
    monkeypatch.setattr(sl, "_run_slicer_with_startup_retry", _slicer_that_writes("; stand-in\n", {}, body=_ONE_FILAMENT))

    def run(*, orca_only: bool = False, **asked) -> sl.SliceResult:
        if orca_only:
            monkeypatch.setattr(sl, "find_slicer", lambda path=None: orca)
        return sl.slice_file(
            _two_colors(tmp_path / "block.3mf"), output_dir=str(tmp_path / "out"), profile=resolve_slicer_profile("bambu_a1"), **asked,
        )

    return run


def _held(path: str) -> str | None:
    from kiln.printers import print_gate

    verdict = print_gate._colors_flattened_verdict(path, Path(path).name, None)
    return verdict and verdict["code"]


class TestWhatIsSaid:
    @pytest.mark.parametrize("asked, next_step", [
        ({}, "choose a filament for each color there"),
        ({"one_feed": True, "orca_only": True}, "This printer holds one spool, so Kiln sliced it for one filament."),
    ], ids=["no printer read", "a printer that feeds one filament"])
    def test_one_color_is_said_with_what_to_do_and_never_the_opposite(self, slice_it, asked, next_step):
        result = slice_it(**asked)
        assert (result.multicolor_flattened["colors_in_file"], result.multicolor_flattened["distinct_tools"]) == (2, 1)
        assert result.message.startswith("Sliced in ONE color: this file has 2 colors")
        assert next_step in result.message
        for opposite in ("to keep the colors", "This file prints in 2 filaments", "cannot print it as sliced"):
            assert opposite not in result.message

    def test_a_slice_for_several_nozzles_says_it_too(self, tmp_path, monkeypatch):
        """Such a slice is its printer's maker's slicer's own."""
        monkeypatch.setattr(sl, "find_slicer", lambda path=None: _studio())
        monkeypatch.setattr(sl, "_run_slicer_with_startup_retry", _slicer_that_writes("; stand-in\n", {}, body=_ONE_FILAMENT))
        result = sl.slice_file(
            _two_colors(tmp_path / "block.3mf"), output_dir=str(tmp_path / "out"), profile=_several_nozzle_profile(tmp_path),
        )
        assert result.sliced_with, "the stand-in was not the slicer for several nozzles"
        assert result.message.startswith("Sliced in ONE color: this file has 2 colors")
        assert _held(result.output_path) == "COLORS_FLATTENED"


class TestTheStartIsHeld:
    """``Starting this print asks first`` is so for every file it is said of."""

    def test_a_file_sliced_again_into_the_same_folder(self, slice_it):
        """The first slice's wrapped file stands beside the second."""
        codes = []
        for _ in range(2):
            result = slice_it()
            codes.append(_held(result.output_path))
            Path(result.output_path).with_suffix(".gcode.3mf").write_bytes(b"an earlier wrap")
        assert codes == ["COLORS_FLATTENED", "COLORS_FLATTENED"]

    def test_a_file_whose_slicer_wrote_its_print_package(self, tmp_path, monkeypatch):
        """The package holds the same file, note included."""
        out = tmp_path / "part.gcode"
        out.write_text(_ONE_FILAMENT)
        package = tmp_path / "part.gcode.3mf"
        _write_package(package, out.read_bytes())
        note = {"colors_flattened": True, "colors_in_file": 2, "distinct_tools": 1, "said": "Sliced in ONE color."}
        monkeypatch.setattr(sl, "_slice_file", lambda _path, **_kw: sl.SliceResult(
            success=True, output_path=str(out), message="Sliced.", multicolor_flattened=dict(note),
        ))
        result = sl.slice_file(_two_colors(tmp_path / "block.3mf"))
        assert (_held(result.output_path), _held(str(package))) == ("COLORS_FLATTENED", "COLORS_FLATTENED")
        assert zipfile.ZipFile(package).read("Metadata/plate_1.gcode") == out.read_bytes()
