"""Ironing on every bundled printer profile, in every installed slicer.

Each profile is sliced with ironing asked for, by each slicer installed here,
and the produced file must carry ironing moves over the part's top.  A slicer
that is not installed skips, saying so, and so does a slicer that cannot
slice a printer's profile with no ironing asked for either.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from kiln.ironing_passes import ironing_passes
from kiln.slicer import SlicerError, slice_file
from kiln.slicer_profiles import get_slicer_profile, list_slicer_profiles, resolve_slicer_profile

_SLICERS = {
    "prusaslicer": "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer",
    "orcaslicer": "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer",
    "bambustudio": "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio",
}
_ON_PATH = {"prusaslicer": ("prusa-slicer", "PrusaSlicer"), "orcaslicer": ("orca-slicer",), "bambustudio": ("bambu-studio",)}
_SIDE_MM = 10.0


def _binary(slicer: str) -> str | None:
    for candidate in (_SLICERS[slicer], *(shutil.which(name) for name in _ON_PATH[slicer])):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _profile_ids() -> list[str]:
    return [pid for pid in list_slicer_profiles() if get_slicer_profile(pid).id == pid]


def _cube(path: Path) -> str:
    import trimesh

    trimesh.creation.box(extents=(_SIDE_MM, _SIDE_MM, _SIDE_MM)).export(path)
    return str(path)


@pytest.fixture(autouse=True)
def _no_servers(monkeypatch):
    """No servers, and the courier's pause after an unanswered ask put back
    when each test ends, so no later test in the run inherits it."""
    monkeypatch.setattr("kiln.server._pro_api_call", lambda tool, **kwargs: None)
    monkeypatch.setattr("kiln._pro_ironing_bridge._service_down_until", 0.0)


def test_the_roster_is_every_bundled_profile():
    assert len(_profile_ids()) >= 50


@pytest.mark.parametrize("slicer", sorted(_SLICERS))
@pytest.mark.parametrize("printer_id", _profile_ids())
def test_every_profile_irons_the_top_in_every_slicer(tmp_path, printer_id, slicer):
    binary = _binary(slicer)
    if binary is None:
        pytest.skip(f"{slicer} is not installed")
    cube = _cube(tmp_path / "cube.stl")

    def sliced(overrides, out):
        return slice_file(cube, output_dir=str(tmp_path / out), slicer_path=binary, material="PLA",
                          profile=resolve_slicer_profile(printer_id, overrides=overrides))

    try:
        result = sliced({"ironing_type": "top"}, "out")
    except SlicerError:
        # A slicer that cannot slice this printer with no ironing asked for
        # either is not judged here; one that can must iron.
        with pytest.raises(SlicerError):
            sliced(None, "plain")
        pytest.skip(f"{slicer} does not slice {printer_id} at all")
    assert result.success, result.message
    passes = ironing_passes(Path(result.output_path).read_text(errors="replace"))
    assert passes, f"{printer_id} sliced by {slicer} carries no ironing moves"
    height, seconds, path = passes[-1]
    # A 10 mm square top ironed in lines a fraction of a millimeter apart.
    assert _SIDE_MM - 0.5 <= height <= _SIDE_MM + 0.5 and path > 100 and seconds > 3
    assert result.ironing is not None and result.ironing["surfaces"] == "top"
