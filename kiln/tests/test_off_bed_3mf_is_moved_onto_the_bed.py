"""A 3MF that sits off the bed is moved onto it before slicing, like an STL.

CAD programs and mesh tools export a 3MF with the part centered on the
origin, so half of it lies at negative coordinates and below the plate.
With ``auto_center`` on (the default) the slice gate moves such a 3MF onto
the bed in a copy, by its build-item transforms, so its parts, colors and
settings are untouched, exactly as it moves an STL.  A format Kiln does not
move is refused with a sentence that says what does work, and never offers
``auto_center``, which is already on.

The bed is a stated one (bed_fit's own table of stated volumes), so the
gate needs no catalog record.
"""

from __future__ import annotations

import os
import shutil
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from kiln.printers import bed_fit

trimesh = pytest.importorskip("trimesh")

_PRINTER = "prusa_mk4"
_BED = (250.0, 210.0, 220.0)


@pytest.fixture(autouse=True)
def _a_stated_bed(monkeypatch):
    monkeypatch.setitem(bed_fit._BUILD_VOLUME_OVERRIDES, _PRINTER, _BED)


def _origin_centered(path: Path) -> str:
    """A 20 x 20 x 30 mm cylinder centered on the origin, as exporters write it."""
    trimesh.creation.cylinder(radius=10, height=30).export(str(path))
    return str(path)


def _gate(path: str, auto_center: bool = True):
    from kiln.plugins.slicer_tools import _apply_bed_fit_gate

    return _apply_bed_fit_gate(path, _PRINTER, auto_center)


def test_an_origin_centered_3mf_is_sliced_from_a_copy_on_the_bed(tmp_path: Path) -> None:
    src = _origin_centered(tmp_path / "part.3mf")
    before = Path(src).read_bytes()
    assert bed_fit.validate_mesh_for_printer(src, _PRINTER)["error_code"] == "OFF_BED_GEOMETRY"

    sliced, refusal, fit = _gate(src)

    assert refusal is None, fit
    assert sliced != src and sliced.endswith(".3mf")
    assert fit["auto_centered"] is True
    assert fit["approval_carries"] is False
    box = bed_fit.compute_mesh_bbox(sliced)
    # Centered on the bed, standing on the plate, the same size as before.
    assert (box["x_min"] + box["x_max"]) / 2 == pytest.approx(_BED[0] / 2, abs=0.01)
    assert (box["y_min"] + box["y_max"]) / 2 == pytest.approx(_BED[1] / 2, abs=0.01)
    assert box["z_min"] == pytest.approx(0.0, abs=0.01)
    assert box["z_max"] - box["z_min"] == pytest.approx(30.0, abs=0.01)
    # The person's file is untouched.
    assert Path(src).read_bytes() == before


def test_the_copy_changes_nothing_but_where_the_build_stands(tmp_path: Path) -> None:
    src = _origin_centered(tmp_path / "part.3mf")
    sliced, refusal, _fit = _gate(src)
    assert refusal is None and sliced != src
    with zipfile.ZipFile(src) as a, zipfile.ZipFile(sliced) as b:
        assert a.namelist() == b.namelist()
        from kiln.threemf_parser import _find_model_xml

        root = _find_model_xml(a)
        for name in a.namelist():
            if name != root:
                assert a.read(name) == b.read(name), name


def test_with_auto_center_off_it_is_still_refused(tmp_path: Path) -> None:
    src = _origin_centered(tmp_path / "part.3mf")
    sliced, refusal, _fit = _gate(src, auto_center=False)
    assert sliced == src
    assert refusal is not None and refusal["error_code"] == "OFF_BED_GEOMETRY"


def test_a_format_kiln_does_not_move_says_what_does_work(tmp_path: Path) -> None:
    src = _origin_centered(tmp_path / "part.obj")
    sliced, refusal, _fit = _gate(src)
    assert sliced == src
    assert refusal is not None and refusal["error_code"] == "OFF_BED_GEOMETRY"
    message = refusal["error_message"]
    assert "center_model_on_bed" in message
    # auto_center is already on, so the sentence never offers it.
    assert "auto_center" not in message


def _real_prusaslicer() -> str | None:
    found = shutil.which("prusa-slicer") or shutil.which("PrusaSlicer")
    if found:
        return found
    mac = "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer"
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


@pytest.mark.skipif(_real_prusaslicer() is None, reason="needs a real PrusaSlicer")
def test_the_slice_model_tool_slices_it(tmp_path: Path) -> None:
    """The door a person meets, with the real slicer behind it."""
    from kiln.plugins.slicer_tools import _SlicerToolsPlugin

    tools: dict = {}

    class _FakeMcp:
        def tool(self, name=None, **_kwargs):
            def decorator(fn):
                tools[name or fn.__name__] = fn
                return fn

            return decorator

    _SlicerToolsPlugin().register(_FakeMcp())
    src = _origin_centered(tmp_path / "part.3mf")
    with patch("kiln.server._check_auth", return_value=None):
        result = tools["slice_model"](
            input_path=src, output_dir=str(tmp_path / "out"), printer_id=_PRINTER,
            slicer_path=_real_prusaslicer(),
        )
    assert result.get("success") is True, result
    assert result["bed_fit"]["auto_centered"] is True
