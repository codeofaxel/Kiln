"""A slice for one nozzle and one filament opens with its printer's own
routines when the record names them and the printer's maker's slicer, which
writes the whole file, is the one making it.

Made by any other slicer the file keeps the start Kiln writes, and the reply
says so and what adds the printer's own.  A start somebody stated is theirs,
a plate of several filaments keeps Kiln's start, and the routines read the
print's temperatures from the settings the slicer is handed, so a declared
material is the one the printer heats for.

A record can name the routine the print ends with the same way: the file
then ends with the printer's own too, and an ending somebody chose is kept.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from kiln import maker_slicer, maker_slicer_notes, slicer_profiles
from kiln.maker_slicer import FILE_KEYS, slicer_for_file_routines, with_file_routines
from kiln.slicer import ini_to_settings, slice_file
from kiln.slicer_profiles import start_floor

from .test_maker_slicer import (
    _SETTINGS,
    _bundle,
    _orca,
    _plate,
    _prusa,
    _slicer_that_writes,
    notes,  # noqa: F401 -- a fixture
)
from .test_slicer_multi_nozzle import _slicer_that_writes as _orca_that_writes

#: The start the invented bundle states for the invented printer.
_MAKERS_START = "SEVERAL START\\nLINE TWO"

#: An invented one-nozzle machine whose record names the routine its maker's
#: slicer opens a print with.
_ONE = {
    "kind": "single",
    "stock": 1,
    "max": 1,
    "sliced_as": 1,
    "maker_slicer": {
        "name": "prusaslicer",
        "min_version": "2.5.0",
        "routines": {
            "vendor": "Invented",
            "min_profile_version": "1.2.0",
            "preset": "Invented Three {nozzle} nozzle",
            FILE_KEYS: ["start_gcode"],
        },
    },
}

#: The ending the invented bundle states for the invented printer.
_MAKERS_END = "BASE END"

#: The same machine, its record also naming the routine its maker's slicer
#: ends a print with.
_ONE_WITH_END = {
    **_ONE,
    "maker_slicer": {
        **_ONE["maker_slicer"],
        "routines": {**_ONE["maker_slicer"]["routines"], FILE_KEYS: ["start_gcode", "end_gcode"]},
    },
}


def _profile(tmp_path: Path, record: dict | None = _ONE, *, settings: dict | None = None, stated=()) -> str:
    """The invented machine's profile, as Kiln writes one for a printer."""
    merged = {**_SETTINGS, **(settings or {})}
    slicer_profiles._apply_profile_invariants(merged)
    body = slicer_profiles._settings_to_ini(merged, "Invented One", printer_id="invented_one", stated=sorted(stated))
    ini = tmp_path / "invented_one.ini"
    tmp_path.mkdir(parents=True, exist_ok=True)
    ini.write_text(slicer_profiles._with_nozzles(body, slicer_profiles.fitted_record(record, None)))
    return str(ini)


def _slice(tmp_path, *, slicer=None, found=None, bundles=None, seen=None, filaments=1, profile=None, **kwargs):
    seen = {} if seen is None else seen
    slicer = slicer or _prusa()
    run = _slicer_that_writes(seen) if slicer.name == "prusa-slicer" else _orca_that_writes("", seen)
    with (
        patch("kiln.slicer.find_slicer", return_value=slicer),
        patch("kiln.maker_slicer._find", return_value=found),
        patch(
            "kiln.maker_slicer._vendor_files",
            return_value=[_bundle(tmp_path / "app")] if bundles is None else bundles,
        ),
        patch("kiln.slicer._find_bambu_dialect_slicer", return_value=None),
        patch("kiln.slicer._gcode_output_is_complete", return_value=True),
        patch("kiln.slicer._run_slicer_with_startup_retry", run),
    ):
        return slice_file(
            _plate(tmp_path, filaments), output_dir=str(tmp_path / "out"),
            profile=profile or _profile(tmp_path), **kwargs,
        )


class TestTheRecord:
    def test_a_one_nozzle_record_naming_them_rides_on_the_profile(self, tmp_path):
        assert slicer_profiles.nozzle_record_of(_profile(tmp_path)) == _ONE

    def test_they_are_read_from_the_makers_slicer_only(self, tmp_path):
        profile = _profile(tmp_path)
        with patch("kiln.maker_slicer._vendor_files", return_value=[_bundle(tmp_path / "app")]):
            read = slicer_for_file_routines(_ONE, _prusa(), profile=profile)
        assert read.routines == {"start_gcode": _MAKERS_START}
        with patch("kiln.maker_slicer._find", return_value=None):
            miss = slicer_for_file_routines(_ONE, _orca(), profile=profile)
        assert (miss.slicer, miss.need) == ("prusaslicer", maker_slicer.INSTALL)

    def test_a_record_naming_none_is_no_answer(self, tmp_path):
        record = {**_ONE, "maker_slicer": {"name": "prusaslicer"}}
        assert slicer_for_file_routines(record, _prusa(), profile=_profile(tmp_path)) is None
        assert slicer_for_file_routines(None, _prusa()) is None

    def test_a_record_naming_them_only_for_several_filaments_is_no_answer_for_one(self, tmp_path):
        only_several = {
            **_ONE,
            "maker_slicer": {
                **_ONE["maker_slicer"],
                "routines": {
                    **{key: named for key, named in _ONE["maker_slicer"]["routines"].items() if key != FILE_KEYS},
                    maker_slicer.SEVERAL_FILAMENTS: {FILE_KEYS: ["start_gcode"]},
                },
            },
        }
        profile = _profile(tmp_path, only_several)
        with patch("kiln.maker_slicer._vendor_files", return_value=[_bundle(tmp_path / "app")]):
            assert slicer_for_file_routines(only_several, _prusa(), profile=profile) is None
            read = slicer_for_file_routines(only_several, _prusa(), profile=profile, filaments=2)
        assert read.routines == {"start_gcode": _MAKERS_START}
        with patch("kiln.maker_slicer._find", return_value=None):
            assert slicer_for_file_routines(only_several, _orca(), profile=profile) is None


    @pytest.mark.parametrize("filaments", [1, 2])
    def test_the_list_under_its_other_name_is_read_the_same(self, tmp_path, filaments):
        """A record may name its list so that an earlier version of Kiln does not read it."""
        named = {**_ONE["maker_slicer"]["routines"], maker_slicer.SEVERAL_FILAMENTS: {FILE_KEYS: ["end_gcode"]}}
        other = {maker_slicer.OWN_FILE_KEYS if key == FILE_KEYS else key: value for key, value in named.items()}
        assert FILE_KEYS not in other
        read = []
        for routines in (named, other):
            record = {**_ONE, "maker_slicer": {**_ONE["maker_slicer"], "routines": routines}}
            with patch("kiln.maker_slicer._vendor_files", return_value=[_bundle(tmp_path / "app")]):
                read.append(slicer_for_file_routines(
                    record, _prusa(), profile=_profile(tmp_path, record), filaments=filaments,
                ).routines)
            assert maker_slicer.maker_writes_whole_file(record, "prusaslicer", filaments=filaments) is True
        assert read[0] == read[1] and read[0]


    def test_a_routine_named_in_both_lists_is_read_once(self, tmp_path):
        named = _ONE["maker_slicer"]["routines"]
        routines = {**named, maker_slicer.SEVERAL_FILAMENTS: {FILE_KEYS: list(named[FILE_KEYS])}}
        record = {**_ONE, "maker_slicer": {**_ONE["maker_slicer"], "routines": routines}}
        with patch("kiln.maker_slicer._vendor_files", return_value=[_bundle(tmp_path / "app")]):
            read = slicer_for_file_routines(record, _prusa(), profile=_profile(tmp_path, record), filaments=2)
        assert set(read.routines) == set(named[FILE_KEYS])


class TestTheSettingsFile:
    def test_kilns_start_gives_way_to_the_printers_own(self, tmp_path):
        profile = _profile(tmp_path)
        assert ini_to_settings(profile)["start_gcode"] == start_floor(_SETTINGS)
        carrying = with_file_routines(profile, {"start_gcode": _MAKERS_START})
        assert ini_to_settings(carrying)["start_gcode"] == _MAKERS_START

    def test_kilns_start_opened_by_the_firmwares_file_checks_gives_way_too(self, tmp_path):
        profile = _profile(tmp_path, settings={slicer_profiles.FILE_CHECKS_KEY: 'M862.6 P"Input shaper"'})
        assert ini_to_settings(profile)["start_gcode"].startswith('M862.6 P"Input shaper"\\nM190 ')
        carrying = with_file_routines(profile, {"start_gcode": _MAKERS_START})
        assert ini_to_settings(carrying)["start_gcode"] == _MAKERS_START

    def test_a_start_somebody_stated_is_kept(self, tmp_path):
        profile = _profile(tmp_path, settings={"start_gcode": "MY START"}, stated=["start_gcode"])
        assert with_file_routines(profile, {"start_gcode": _MAKERS_START}) == profile

    def test_a_start_that_is_not_kilns_is_kept_whoever_wrote_it(self, tmp_path):
        profile = _profile(tmp_path, settings={"start_gcode": "PRINT_START BED=60 EXTRUDER=220"})
        assert with_file_routines(profile, {"start_gcode": _MAKERS_START}) == profile


class TestTheEnding:
    def test_the_printers_own_ending_is_read_beside_its_start(self, tmp_path):
        profile = _profile(tmp_path, _ONE_WITH_END)
        with patch("kiln.maker_slicer._vendor_files", return_value=[_bundle(tmp_path / "app")]):
            read = slicer_for_file_routines(_ONE_WITH_END, _prusa(), profile=profile)
        assert read.routines == {"start_gcode": _MAKERS_START, "end_gcode": _MAKERS_END}

    def test_the_makers_slicer_making_it_ends_the_file_with_the_printers_own(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        result = _slice(tmp_path, seen=seen, profile=_profile(tmp_path, _ONE_WITH_END))
        assert seen["settings"]["start_gcode"] == _MAKERS_START
        assert seen["settings"]["end_gcode"] == _MAKERS_END
        assert result.start_routine["in_file"] is True

    def test_a_declared_material_keeps_the_printers_own_ending(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        _slice(tmp_path, seen=seen, profile=_profile(tmp_path, _ONE_WITH_END), material="PETG")
        assert seen["settings"]["end_gcode"] == _MAKERS_END
        assert seen["settings"]["temperature"] != _SETTINGS["temperature"]

    def test_an_ending_the_caller_stated_is_the_one_sliced(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        profile = _profile(tmp_path, _ONE_WITH_END, settings={"end_gcode": "MY END"}, stated=["end_gcode"])
        result = _slice(tmp_path, seen=seen, profile=profile)
        assert seen["settings"]["end_gcode"] == "MY END"
        assert result.start_routine is None

    def test_an_ending_the_settings_already_carry_is_kept_whoever_wrote_it(self, tmp_path):
        profile = _profile(tmp_path, _ONE_WITH_END, settings={"end_gcode": "END_PRINT"})
        assert ini_to_settings(profile)["start_gcode"] == start_floor(_SETTINGS)
        routines = {"start_gcode": _MAKERS_START, "end_gcode": _MAKERS_END}
        assert with_file_routines(profile, routines) == profile

    def test_an_ending_emptied_on_purpose_is_kept(self, tmp_path):
        profile = _profile(tmp_path, _ONE_WITH_END, settings={"end_gcode": ""})
        assert with_file_routines(profile, {"start_gcode": _MAKERS_START, "end_gcode": _MAKERS_END}) == profile

    def test_another_slicer_making_it_is_handed_no_ending_of_the_printers(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        result = _slice(tmp_path, slicer=_orca(), found=_prusa(), seen=seen, profile=_profile(tmp_path, _ONE_WITH_END))
        assert _MAKERS_END not in str(seen["machine"].get("machine_end_gcode"))
        assert result.start_routine["in_file"] is False

    def test_a_plate_of_several_filaments_is_handed_no_ending_of_the_printers(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        result = _slice(tmp_path, seen=seen, filaments=2, profile=_profile(tmp_path, _ONE_WITH_END))
        assert seen["settings"].get("end_gcode") != _MAKERS_END
        assert result.start_routine is None


class TestTheSlice:
    def test_the_makers_slicer_making_it_opens_the_file_with_the_printers_own_start(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        result = _slice(tmp_path, seen=seen)
        assert seen["settings"]["start_gcode"] == _MAKERS_START
        assert result.start_routine == {
            "in_file": True, "slicer": "prusaslicer", "name": "PrusaSlicer", "version": "2.9.4",
            "profile": "Invented", "profile_version": "1.2.0",
        }
        assert "start routine" not in result.message

    def test_a_declared_material_changes_the_temperatures_and_keeps_the_printers_own_start(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        result = _slice(tmp_path, seen=seen, material="PETG")
        assert seen["settings"]["start_gcode"] == _MAKERS_START
        assert seen["settings"]["temperature"] != _SETTINGS["temperature"]
        assert result.start_routine["in_file"] is True

    def test_another_slicer_making_it_keeps_kilns_start_and_the_reply_says_so(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        result = _slice(tmp_path, slicer=_orca(), found=_prusa(), seen=seen)
        assert "SEVERAL START" not in str(seen["machine"].get("machine_start_gcode"))
        assert "M190 S60\nG28\nM109 S220" in seen["machine"]["machine_start_gcode"]
        assert result.start_routine == {
            "in_file": False,
            "maker_slicer": {"name": "PrusaSlicer", "need": "use", "path": "/fake/PrusaSlicer"},
        }
        assert (
            "This print warms up and homes, without the printer's own start routine: it was sliced with "
            "OrcaSlicer. PrusaSlicer is installed: slice with it and Kiln adds the printer's own." in result.message
        )

    def test_it_is_said_once_on_a_printer_and_again_when_what_adds_it_changes(self, tmp_path, notes):  # noqa: F811
        first = _slice(tmp_path / "a", slicer=_orca())
        assert "Install PrusaSlicer (free) and slice with it, and Kiln adds the printer's own: " in first.message
        again = _slice(tmp_path / "b", slicer=_orca())
        assert again.start_routine == {"in_file": False} and "start routine" not in again.message
        installed = _slice(tmp_path / "c", slicer=_orca(), found=_prusa())
        assert "PrusaSlicer is installed" in installed.message

    def test_settings_older_than_the_record_accepts_keep_kilns_start_and_say_to_update(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        result = _slice(tmp_path, bundles=[_bundle(tmp_path / "old", version="1.1.0")], seen=seen)
        assert seen["settings"]["start_gcode"] == start_floor(_SETTINGS)
        assert result.start_routine["maker_slicer"]["need"] == "update"
        assert "Update PrusaSlicer (free) and Kiln adds the printer's own" in result.message

    def test_a_start_the_caller_stated_is_the_one_sliced(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        profile = _profile(tmp_path, settings={"start_gcode": "MY START"}, stated=["start_gcode"])
        result = _slice(tmp_path, seen=seen, profile=profile)
        assert seen["settings"]["start_gcode"] == "MY START"
        assert result.start_routine is None

    def test_a_plate_of_several_filaments_keeps_kilns_start(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        result = _slice(tmp_path, seen=seen, filaments=2)
        assert "SEVERAL START" not in seen["settings"]["start_gcode"]
        assert result.start_routine is None

    def test_a_record_naming_no_such_routines_changes_nothing(self, tmp_path, notes):  # noqa: F811
        seen: dict = {}
        record = {**_ONE, "maker_slicer": {"name": "prusaslicer"}}
        result = _slice(tmp_path, seen=seen, profile=_profile(tmp_path, record))
        assert seen["settings"]["start_gcode"] == start_floor(_SETTINGS)
        assert result.start_routine is None and "start routine" not in result.message

    def test_on_the_shared_server_the_file_says_it_and_nothing_is_said_or_kept(self, tmp_path, notes, monkeypatch):  # noqa: F811
        monkeypatch.setattr(maker_slicer_notes, "_hosted", lambda: True)
        result = _slice(tmp_path, slicer=_orca())
        assert result.start_routine == {"in_file": False} and "start routine" not in result.message
        assert not notes.exists()
