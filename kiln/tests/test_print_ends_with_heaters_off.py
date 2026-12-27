"""A print ends with both heaters off.

A slicer handed no end routine writes one of its own that turns the nozzle
off and leaves the bed heating.  Every settings file Kiln writes states an
end unless the profile or the caller states one, and an end read from the
printer's own maker still takes its place.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from kiln.maker_slicer import with_file_routines
from kiln.slicer import SlicerNotFoundError, find_slicer, ini_to_settings, slice_file
from kiln.slicer_profiles import END_FLOOR, profile_with_overrides, resolve_slicer_profile

_LAYS_PLASTIC = re.compile(r"^G1\b(?=.*\b[XY]-?[\d.])(?=.*\bE)")


def test_a_profile_that_states_no_end_is_given_one_that_turns_the_bed_off() -> None:
    settings = ini_to_settings(resolve_slicer_profile("default"))
    lines = settings["end_gcode"].split("\\n")
    assert lines.index("M104 S0") < lines.index("G28 X0") and "M140 S0" in lines


@pytest.mark.parametrize("stated", ["MY END", ""], ids=["an end", "an end emptied on purpose"])
def test_an_end_somebody_stated_is_kept(stated: str) -> None:
    settings = ini_to_settings(resolve_slicer_profile("default", overrides={"end_gcode": stated}))
    assert settings["end_gcode"] == stated


def test_a_bambu_slice_keeps_its_empty_start_and_end() -> None:
    """Its start and end are put around the print after the slice."""
    settings = ini_to_settings(profile_with_overrides(None, {"start_gcode": "", "use_relative_e_distances": "1"}))
    assert settings["start_gcode"] == "" and "end_gcode" not in settings


def test_the_end_read_from_the_printers_maker_takes_its_place() -> None:
    profile = resolve_slicer_profile("default")
    assert ini_to_settings(profile)["end_gcode"] == END_FLOOR
    carrying = with_file_routines(profile, {"start_gcode": "MAKER START", "end_gcode": "MAKER END"})
    settings = ini_to_settings(carrying)
    assert (settings["start_gcode"], settings["end_gcode"]) == ("MAKER START", "MAKER END")


def test_a_sliced_file_ends_with_both_heaters_off(tmp_path: Path) -> None:
    """The file itself, from the slicer on this computer."""
    trimesh = pytest.importorskip("trimesh")
    try:
        find_slicer()
    except SlicerNotFoundError:
        pytest.skip("no slicer on this computer")
    part = tmp_path / "part.stl"
    trimesh.creation.box(extents=(20, 20, 3)).export(part)
    made = slice_file(str(part), output_dir=str(tmp_path / "out"), profile=resolve_slicer_profile("default"))
    lines = [raw.split(";", 1)[0].strip() for raw in Path(made.output_path).read_text(errors="replace").splitlines()]
    after = lines[max(n for n, line in enumerate(lines) if _LAYS_PLASTIC.match(line)) + 1 :]
    assert "M104 S0" in after and "M140 S0" in after, [line for line in after if line]
