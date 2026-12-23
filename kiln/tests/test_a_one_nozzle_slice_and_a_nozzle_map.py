"""A printer sliced for one nozzle whose record keeps what a slice for a chosen nozzle takes.

With an invented machine and a stand-in slicer: a slice given no
filament-to-nozzle map is what it is without that entry; a map is sliced with
the entry's settings; an entry with no settings, or a nozzle its owner says
isn't fitted, is refused before the slicer runs; and with the slicer it needs
missing or too old, or a part that doesn't fit, the refusal says what to do.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from kiln import assumed_nozzle, maker_slicer, slicer_profiles
from kiln.slicer import (
    REFUSED_DOES_NOT_FIT,
    NozzleMapError,
    SlicerRefusal,
    nozzle_bed_for_slice,
    slice_file,
)
from kiln.slicer_profiles import (
    nozzle_record_of,
    nozzles_of,
    printer_nozzles,
    profile_for_map,
    profile_origin,
    resolve_slicer_profile,
)
from tests.test_slicer_multi_nozzle import _never_runs, _plate, _prusa, _slicer_that_writes, _studio
from tests.test_slicer_multi_nozzle import invented_printer as invented_printer

_POSITIONS = [
    {"id": 1, "reach": "0x0,190x0,190x200,0x200", "max_height": 190},
    {"id": 2, "reach": "10x0,210x0,210x200,10x200", "max_height": 200},
]
_PLAIN = {"kind": "rack", "stock": 2, "max": 2, "sliced_as": 1, "bed": "0x0,210x0,210x200,0x200", "positions": _POSITIONS,
          "maker_slicer": {"name": "bambu_studio"}}
_ENTRY = {
    "sliced_as": 2, "maker_slicer": {"name": "bambu_studio", "min_version": "2.0"},
    "preset_extras": {"machine": {"example_machine_key": ["a", "b"]}},
}
_RECORD = {**_PLAIN, "with_map": _ENTRY}


def _fitted(*ids: int):
    stated = [{"id": i, "fitted": i in ids, "diameter_mm": 0.4, "material": None} for i in (1, 2)]
    return lambda _printer: {"positions": stated, "material": None}


@pytest.fixture
def sliced(invented_printer, tmp_path):
    """Slices one filament for the invented machine, its record as given."""

    def run(record, runner, *, studio=_studio(), slicer=None, **kwargs):  # noqa: B008 -- one stand-in for every run
        invented_printer(record)
        with (
            patch("kiln.slicer.find_slicer", return_value=slicer or studio),
            patch("kiln.maker_slicer._find", return_value=studio),
            patch("kiln.slicer._run_slicer_with_startup_retry", runner),
        ):
            return slice_file(
                _plate(tmp_path, 1), output_dir=str(tmp_path / "out"),
                profile=resolve_slicer_profile("invented_two"), **kwargs,
            )

    return run


def test_with_no_map_the_slice_is_what_it_is_without_the_entry(sliced, invented_printer):
    plain, kept = {}, {}
    sliced(_PLAIN, _slicer_that_writes("", plain))
    before = Path(resolve_slicer_profile("invented_two")).read_bytes()
    sliced(_RECORD, _slicer_that_writes("", kept))
    assert Path(resolve_slicer_profile("invented_two")).read_bytes() == before
    assert (plain["machine"], plain["process"], plain["filaments"]) == (kept["machine"], kept["process"], kept["filaments"])
    assert kept["machine"]["nozzle_diameter"] == ["0.4"] and "--filament-map" not in kept["cmd"]
    assert printer_nozzles("invented_two") is None


@pytest.mark.parametrize("nozzle", [1, 2])
def test_a_map_is_sliced_with_what_the_entry_says(sliced, nozzle):
    seen: dict = {}
    result = sliced(_RECORD, _slicer_that_writes(f"; filament_map = {nozzle}\n", seen), filament_map=[nozzle])
    assert seen["cmd"][seen["cmd"].index("--filament-map") + 1] == str(nozzle)
    assert seen["machine"]["nozzle_diameter"] == ["0.4", "0.4"]
    assert seen["machine"]["example_machine_key"] == ["a", "b"]
    assert result.filament_map["filament_to_nozzle"] == [nozzle]


@pytest.mark.parametrize("entry", [None, "two", {"sliced_as": 2}, {**_ENTRY, "preset_extras": None}], ids=str)
def test_an_entry_with_no_settings_is_not_sliced_with(sliced, entry):
    with pytest.raises(NozzleMapError) as refused:
        sliced({**_PLAIN, "with_map": entry}, _never_runs, filament_map=[2])
    assert refused.value.code == "NOZZLE_MAP_NOT_USED"


def test_the_nozzles_the_owner_fitted_stay_on_the_record(sliced, monkeypatch):
    monkeypatch.setattr(assumed_nozzle, "recorded_statement", _fitted(1, 2))
    seen: dict = {}
    sliced(_RECORD, _slicer_that_writes("; filament_map = 2\n", seen), filament_map=[2])
    assert seen["machine"]["example_machine_key"] == ["a", "b"]
    assert slicer_profiles.fitted_count(printer_nozzles("invented_two", with_map=True)) == 2


def test_a_nozzle_the_owner_says_is_not_fitted_is_refused(sliced, monkeypatch):
    monkeypatch.setattr(assumed_nozzle, "recorded_statement", _fitted(1))
    with pytest.raises(NozzleMapError):
        sliced(_RECORD, _never_runs, filament_map=[2])


def test_the_record_is_told_apart_for_a_map(invented_printer, tmp_path):
    invented_printer(_RECORD)
    profile = resolve_slicer_profile("invented_two")
    assert nozzles_of(profile) is None and printer_nozzles("invented_two") is None
    asked = nozzles_of(profile, with_map=True)
    assert asked == printer_nozzles("invented_two", with_map=True)
    assert (asked["sliced_as"], asked["bed"], "with_map" in asked) == (2, _PLAIN["bed"], False)
    made = profile_for_map(profile)
    assert nozzle_record_of(made) == asked and profile_for_map(made) == made
    assert profile_origin(made).printer_id == "invented_two"
    assert profile_for_map(None) is None
    plate = _plate(tmp_path, 1)
    with patch("kiln.maker_slicer._find", return_value=_studio()), patch("kiln.slicer._get_version", return_value="2.9"):
        assert nozzle_bed_for_slice(plate, profile, [2]) == (0.0, 0.0, 210.0, 200.0)
        assert nozzle_bed_for_slice(plate, profile) is None


@pytest.mark.parametrize("studio, version, words", [
    (None, None, ("Bambu Studio is not installed", "install or update it from")),
    (_studio(), "1.9", ("1.9", "older than the 2.0")),
])
def test_without_the_slicer_it_needs_a_map_is_refused_with_the_way_out(sliced, monkeypatch, studio, version, words):
    monkeypatch.setattr("kiln.slicer._get_version", lambda _path: version)
    with pytest.raises(NozzleMapError) as refused:
        sliced(_RECORD, _never_runs, studio=studio, slicer=_prusa(), filament_map=[2])
    said = str(refused.value)
    assert refused.value.code == maker_slicer.NEEDS_MAKER_SLICER
    assert all(word in said for word in (*words, "nothing was sliced", "leave the map out".capitalize()))
    assert "filament swaps" not in said


def test_a_part_that_does_not_fit_is_said_in_plain_words(sliced):
    slicer_said = "One of the plate is empty or has no object fully inside it."
    with pytest.raises(SlicerRefusal) as refused:
        sliced(_RECORD, _slicer_that_writes("", {}, returncode=206, said=slicer_said), filament_map=[2])
    assert (refused.value.kind, refused.value.code) == (REFUSED_DOES_NOT_FIT, "DOES_NOT_FIT")
    assert "side to side or in height" in str(refused.value) and "plate is empty" not in str(refused.value)
