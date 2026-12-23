"""A printer whose start Kiln does not hold is sliced by its maker's slicer,
which writes the whole file, and the print package that slicer makes with the
slice is the file that is sent.

With the maker's slicer in use the file opens and ends with the printer's own
routines, read from that slicer's settings, and its package is kept beside
the slice.  With another slicer found first, an unnamed slicer gives way to
the maker's when it is installed, and one the person named is refused.  With
the maker's slicer absent the slice is made and no print file is: packing it
would start the printer on another machine's sequence, which Kiln refuses.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from kiln import maker_slicer, slicer_profiles
from kiln.maker_slicer import (
    FILAMENT_KEYS,
    FILE_KEYS,
    MACHINE_KEYS,
    NEEDS_MAKER_SLICER,
    OWN_FILE_KEYS,
    MakerFilament,
    maker_slicer_for_own_start,
    maker_writes_whole_file,
    whole_file_filament_keys,
    whole_file_machine_facts,
)
from kiln.printers.bambu_3mf import (
    NoOwnSequenceError,
    build_bambu_3mf,
    multi_nozzle_print_package,
    print_package_path_for,
)
from kiln.slicer import NozzleMapError, slice_file
from kiln.slicer_orca import plate_temperatures, settings_to_orca_presets

from .test_maker_slicer import _SETTINGS, _plate, _preset_bundle, _prusa, _studio
from .test_maker_slicer import _slicer_that_writes as _prusa_that_writes
from .test_slicer_multi_nozzle import _slicer_that_writes as _studio_that_writes

#: A one-nozzle machine whose record names the routines its maker's slicer
#: opens and ends a print with.
_RECORD = {
    "kind": "rack",
    "stock": 1,
    "max": 1,
    "sliced_as": 1,
    "maker_slicer": {
        "name": "bambu_studio",
        "routines": {
            "vendor": "Invented",
            "min_profile_version": "01.02.00.00",
            "preset": "Invented Two {nozzle} nozzle",
            FILE_KEYS: ["machine_start_gcode", "machine_end_gcode"],
            FILAMENT_KEYS: ["temperature_vitrification", "filament_id"],
            MACHINE_KEYS: ["invented_flag", "invented_fans", "invented_number", "machine_start_gcode"],
        },
    },
}

#: A Bambu printer Kiln holds no start for.
_PRINTER = "bambu_p3c"

_BODY = "G28\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\nG1 X1 Y1 E1\n"


def _profile(tmp_path: Path, *, printer_id: str = _PRINTER, stated: dict[str, str] | None = None) -> str:
    merged = {**_SETTINGS, **(stated or {})}
    slicer_profiles._apply_profile_invariants(merged)
    body = slicer_profiles._settings_to_ini(merged, "Invented", printer_id=printer_id, stated=list(stated or ()))
    ini = tmp_path / f"{printer_id}.ini"
    ini.write_text(slicer_profiles._with_nozzles(body, slicer_profiles.fitted_record(_RECORD, None)))
    return str(ini)


def _slice(tmp_path, *, found_first, installed, seen, printer_id: str = _PRINTER, stated=None, **kwargs):
    def run(cmd, **more):
        seen["ran"] = cmd[0]
        fake = _studio_that_writes("", seen, body=_BODY) if "--load-settings" in cmd else _prusa_that_writes(seen)
        return fake(cmd, **more)

    with (
        patch("kiln.slicer.find_slicer", return_value=found_first),
        patch("kiln.maker_slicer._find", return_value=installed),
        patch("kiln.maker_slicer._vendor_files", return_value=[_preset_bundle(tmp_path / "app")]),
        patch("kiln.slicer._find_bambu_dialect_slicer", return_value=None),
        patch("kiln.slicer._gcode_output_is_complete", return_value=True),
        patch("kiln.slicer._run_slicer_with_startup_retry", run),
    ):
        return slice_file(
            _plate(tmp_path, 1), output_dir=str(tmp_path / "out"),
            profile=_profile(tmp_path, printer_id=printer_id, stated=stated), **kwargs,
        )


class TestTheMakersSlicerWritesTheWholeFile:
    def test_the_file_opens_and_ends_with_the_printers_own(self, tmp_path):
        seen: dict = {}
        result = _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen)
        # The maker's start names no home of its own, so the file opens with one.
        assert seen["machine"]["machine_start_gcode"] == "G28\nTWO START\nLINE TWO"
        assert seen["machine"]["machine_end_gcode"] == "COMMON END"
        assert result.start_routine["in_file"] is True and result.start_routine["slicer"] == "bambu_studio"

    def test_the_slicers_own_package_is_made_and_kept(self, tmp_path):
        seen: dict = {}
        result = _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen)
        assert "--export-3mf" in seen["cmd"]
        package = print_package_path_for(result.output_path)
        assert os.path.isfile(package)
        assert multi_nozzle_print_package(result.output_path) == package

    def test_an_unnamed_slicer_gives_way_to_the_makers(self, tmp_path):
        seen: dict = {}
        result = _slice(tmp_path, found_first=_prusa(), installed=_studio(), seen=seen)
        assert seen["ran"] == "/fake/BambuStudio"
        assert result.start_routine["in_file"] is True

    def test_a_named_slicer_is_never_swapped(self, tmp_path):
        seen: dict = {}
        with pytest.raises(NozzleMapError, match="ask for this slice again with Bambu Studio") as refused:
            _slice(tmp_path, found_first=_prusa(), installed=_studio(), seen=seen, slicer_path="/fake/PrusaSlicer")
        assert refused.value.code == NEEDS_MAKER_SLICER and "ran" not in seen

    def test_a_named_slicer_still_slices_when_the_makers_is_absent(self, tmp_path):
        seen: dict = {}
        result = _slice(tmp_path, found_first=_prusa(), installed=None, seen=seen, slicer_path="/fake/PrusaSlicer")
        assert seen["ran"] == "/fake/PrusaSlicer"
        assert not os.path.isfile(print_package_path_for(result.output_path))


class TestWhenItGivesWay:
    def test_only_for_a_printer_kiln_holds_no_start_for(self):
        with patch("kiln.maker_slicer._find", return_value=_studio()):
            assert maker_slicer_for_own_start(_RECORD, _prusa(), printer=_PRINTER).path == "/fake/BambuStudio"
            assert maker_slicer_for_own_start(_RECORD, _prusa(), printer="bambu_a1") is None
            assert maker_slicer_for_own_start(_RECORD, _prusa(), printer="invented_one") is None
            assert maker_slicer_for_own_start(_RECORD, _prusa(), printer=None) is None

    def test_not_when_the_makers_slicer_is_absent_or_the_record_names_no_such_routines(self):
        with patch("kiln.maker_slicer._find", return_value=None):
            assert maker_slicer_for_own_start(_RECORD, _prusa(), printer=_PRINTER) is None
        bare = {**_RECORD, "maker_slicer": {"name": "bambu_studio"}}
        with patch("kiln.maker_slicer._find", return_value=_studio()):
            assert maker_slicer_for_own_start(bare, _prusa(), printer=_PRINTER) is None
            assert maker_slicer_for_own_start(None, _prusa(), printer=_PRINTER) is None


class TestAPrinterWhoseOwnStartIsNamedApart:
    """Kiln can write this printer's file, with a start that is not the
    printer's own: its maker's slicer makes the print when it can state that
    start, and any other slicer still makes one without it."""

    _MACHINE = "invented_two"

    @pytest.fixture(autouse=True)
    def _named_apart(self, monkeypatch):
        routines = {
            OWN_FILE_KEYS if key == FILE_KEYS else key: value
            for key, value in _RECORD["maker_slicer"]["routines"].items()
        }
        record = {**_RECORD, "maker_slicer": {**_RECORD["maker_slicer"], "routines": routines}}
        monkeypatch.setitem(globals(), "_RECORD", record)

    def test_an_unnamed_slicer_gives_way_to_the_makers(self, tmp_path):
        seen: dict = {}
        result = _slice(tmp_path, found_first=_prusa(), installed=_studio(), seen=seen, printer_id=self._MACHINE)
        assert seen["ran"] == "/fake/BambuStudio" and result.start_routine["in_file"] is True
        assert seen["machine"]["machine_start_gcode"] == "G28\nTWO START\nLINE TWO"

    def test_not_to_one_that_cannot_state_it(self, tmp_path, monkeypatch):
        routines = {**_RECORD["maker_slicer"]["routines"], "min_profile_version": "99.00.00.00"}
        newer = {**_RECORD, "maker_slicer": {**_RECORD["maker_slicer"], "routines": routines}}
        monkeypatch.setitem(globals(), "_RECORD", newer)
        seen: dict = {}
        result = _slice(tmp_path, found_first=_prusa(), installed=_studio(), seen=seen, printer_id=self._MACHINE)
        assert seen["ran"] == "/fake/PrusaSlicer" and result.start_routine["in_file"] is False

    def test_a_named_slicer_and_a_computer_without_it_slice_as_before(self, tmp_path):
        for installed, named in ((_studio(), {"slicer_path": "/fake/PrusaSlicer"}), (None, {})):
            seen: dict = {}
            result = _slice(tmp_path, found_first=_prusa(), installed=installed, seen=seen, printer_id=self._MACHINE, **named)
            assert seen["ran"] == "/fake/PrusaSlicer" and result.start_routine["in_file"] is False

    @pytest.mark.parametrize("found_first", [_prusa(), _studio()], ids=["another slicer first", "the maker's slicer first"])
    def test_a_start_somebody_stated_is_theirs(self, tmp_path, found_first):
        seen: dict = {}
        result = _slice(
            tmp_path, found_first=found_first, installed=_studio(), seen=seen, printer_id=self._MACHINE,
            stated={"start_gcode": "G28\\nMY START"},
        )
        assert seen["ran"] == found_first.path and result.start_routine is None
        if "machine" in seen:
            assert "MY START" in seen["machine"]["machine_start_gcode"]

    @pytest.mark.parametrize(("start", "found_first", "installed", "named", "calls"), [
        ("G28\nTWO START\nT[initial_tool]", _prusa(), _studio(), None, True),
        ("G28\nTWO START\nT[initial_tool]", _studio(), _studio(), None, True),
        ("G28\nTWO START", _studio(), _studio(), None, False),
        ("G28\nTWO START\nT[initial_tool]", _prusa(), _studio(), "/fake/PrusaSlicer", False),
        ("G28\nTWO START\nT[initial_tool]", _prusa(), None, None, False),
    ], ids=["another slicer first", "the maker's first", "a start that calls for none", "another named", "not installed"])
    def test_whether_a_print_will_call_for_its_filament(
        self, tmp_path, monkeypatch, start, found_first, installed, named, calls,
    ):
        """Told before it is sliced, from the slicer that will make it."""
        asked: list = []
        whole = maker_slicer._maker_printer_preset

        def preset(*args, **kwargs):
            resolved, vendor, shown = whole(*args, **kwargs)
            return {**resolved, "machine_start_gcode": start}, vendor, shown

        def profile(printer, **_kwargs):
            asked.append(printer)
            return _profile(tmp_path, printer_id=self._MACHINE)

        monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", profile)
        monkeypatch.setattr("kiln.slicer.find_slicer", lambda path=None: found_first)
        monkeypatch.setattr("kiln.slicer.installed_slicer_paths", lambda: ["/fake/PrusaSlicer", "/fake/BambuStudio"])
        monkeypatch.setattr("kiln.slicer._runs", lambda path: str(path).startswith("/fake/"))
        monkeypatch.setattr(maker_slicer, "_find", lambda name: installed)
        monkeypatch.setattr(maker_slicer, "_vendor_files", lambda *_a, **_k: [_preset_bundle(tmp_path / "app")])
        monkeypatch.setattr(maker_slicer, "_maker_printer_preset", preset)
        assert maker_slicer.will_name_its_filament("Creality K2 Plus", named) is calls
        assert asked == ["k2_plus"]

    @pytest.mark.parametrize(("machine", "makes_it"), [
        (_MACHINE, "/fake/PrusaSlicer"), (_PRINTER, "/fake/BambuStudio"),
    ], ids=["a file can be written with it", "no other slicer writes its file"])
    def test_a_default_slicer_gives_way_only_where_no_file_can_be_written_with_it(
        self, tmp_path, monkeypatch, machine, makes_it,
    ):
        """And what a person is told before the slice goes by the slicer that will make it."""
        from kiln import slicer_choice

        monkeypatch.setattr(slicer_choice, "default", lambda: "prusaslicer")
        if machine == _PRINTER:
            named = _RECORD["maker_slicer"]["routines"]
            routines = {FILE_KEYS if key == OWN_FILE_KEYS else key: value for key, value in named.items()}
            whole = {**_RECORD, "maker_slicer": {**_RECORD["maker_slicer"], "routines": routines}}
            monkeypatch.setitem(globals(), "_RECORD", whole)
        seen: dict = {}
        result = _slice(tmp_path, found_first=_prusa(), installed=_studio(), seen=seen, printer_id=machine)
        assert seen["ran"] == makes_it and result.start_routine["in_file"] is (machine == _PRINTER)
        assert result.slicer_choice["why"] == (slicer_choice.STOOD_IN if machine == _PRINTER else slicer_choice.DEFAULT)

        asked: list = []
        monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *_a, **_k: _profile(tmp_path, printer_id=machine))
        monkeypatch.setattr("kiln.slicer.find_slicer", lambda path=None: _prusa())
        monkeypatch.setattr(maker_slicer, "_find", lambda name: _studio())
        monkeypatch.setattr(
            maker_slicer, "slicer_for_file_routines", lambda _record, current, **_k: asked.append(current.path),
        )
        maker_slicer.will_name_its_filament(machine)
        assert asked[-1] == makes_it

    def test_a_program_that_is_no_slicer_here_is_not_started_to_find_out(self, tmp_path, monkeypatch):
        """The question is built before the person has said anything."""
        ran, program = tmp_path / "ran", tmp_path / "PrusaSlicer"
        program.write_text(f"#!/bin/sh\ntouch '{ran}'\necho PrusaSlicer-2.9.4\n")
        program.chmod(0o755)
        monkeypatch.setattr("kiln.slicer.installed_slicer_paths", lambda: ["/fake/BambuStudio"])
        monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *_a, **_k: _profile(tmp_path, printer_id=self._MACHINE))
        assert maker_slicer.will_name_its_filament(self._MACHINE, str(program)) is None
        assert not ran.exists()

    @pytest.mark.parametrize("said", ["Bambu Studio", "bambu", "/fake/BambuStudio"])
    def test_a_slicer_named_in_plain_words_is_the_one_foreseen(self, tmp_path, monkeypatch, said):
        seen: list = []
        monkeypatch.setattr("kiln.slicer.installed_slicer_paths", lambda: ["/fake/PrusaSlicer", "/fake/BambuStudio"])
        monkeypatch.setattr("kiln.slicer._runs", lambda path: str(path).startswith("/fake/"))
        monkeypatch.setattr("kiln.slicer.find_slicer", lambda path=None: seen.append(path) or _studio())
        monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *_a, **_k: _profile(tmp_path, printer_id=self._MACHINE))
        assert maker_slicer.will_name_its_filament(self._MACHINE, said) is False
        assert seen == ["/fake/BambuStudio"]
        seen.clear()
        assert maker_slicer.will_name_its_filament(self._MACHINE, "OrcaSlicer") is None and seen == []

    @pytest.mark.parametrize(("arguments", "named"), [
        ({"slicer": "Bambu Studio"}, "Bambu Studio"), ({"slicer_path": "/fake/PrusaSlicer"}, "/fake/PrusaSlicer"),
        ({"slicer": "orca", "slicer_path": "/fake/PrusaSlicer"}, "orca"), ({"slicer": "auto"}, None), ({}, None), (None, None),
    ])
    def test_the_slicer_a_call_names(self, arguments, named):
        from kiln import server

        assert server._named_slicer(arguments) == named

    def test_a_print_nothing_is_known_of_is_not_foreseen(self, monkeypatch):
        def unknown(*_args, **_kwargs):
            raise KeyError("no such printer")

        monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", unknown)
        assert maker_slicer.will_name_its_filament("invented_two") is None


class TestWithoutTheMakersSlicer:
    def test_the_slice_is_made_and_no_print_file_is(self, tmp_path):
        seen: dict = {}
        result = _slice(tmp_path, found_first=_prusa(), installed=None, seen=seen)
        assert seen["ran"] == "/fake/PrusaSlicer"
        assert not os.path.isfile(print_package_path_for(result.output_path))
        assert multi_nozzle_print_package(result.output_path) is None
        out = tmp_path / "packed.3mf"
        with pytest.raises(NoOwnSequenceError):
            build_bambu_3mf(_BODY, str(out), printer_model=_PRINTER)
        assert not out.exists()


#: One filament as its maker states it: a temperature of its own for two
#: plates, one plate ruled out, and nothing said about the rest.
_MAKERS = MakerFilament(
    slicer="bambu_studio", vendor="Invented", preset="Generic PLA", version="1.2", filament_type="PLA",
    plates={"cool_plate": (35.0, 38.0), "textured_plate": (55.0, 55.0), "eng_plate": (0.0, 0.0)},
    facts={"temperature_vitrification": ["45"], "filament_id": "INV01"},
)


class TestItsPlatesAreTheMakersToo:
    """Kiln has one bed temperature and the maker's slicer one per plate.
    In a file the maker's slicer writes whole, each plate the maker states a
    temperature for carries the maker's, in place of Kiln's one value."""

    _KILNS = {"bed_temperature": "60", "first_layer_bed_temperature": "65"}

    def test_each_plate_the_maker_states_carries_the_makers(self):
        out = plate_temperatures(self._KILNS, _MAKERS, maker_values=True)
        assert (out["cool_plate_temp"], out["cool_plate_temp_initial_layer"]) == (["35"], ["38"])
        assert (out["textured_plate_temp"], out["textured_plate_temp_initial_layer"]) == (["55"], ["55"])

    def test_a_plate_the_maker_rules_out_stays_ruled_out(self):
        out = plate_temperatures(self._KILNS, _MAKERS, maker_values=True)
        assert (out["eng_plate_temp"], out["eng_plate_temp_initial_layer"]) == (["0"], ["0"])

    def test_a_plate_the_maker_says_nothing_about_keeps_kilns(self):
        out = plate_temperatures(self._KILNS, _MAKERS, maker_values=True)
        assert (out["hot_plate_temp"], out["hot_plate_temp_initial_layer"]) == (["60"], ["65"])

    def test_any_other_slice_keeps_kilns_one_value(self):
        out = plate_temperatures(self._KILNS, _MAKERS)
        assert (out["cool_plate_temp"], out["textured_plate_temp"]) == (["60"], ["60"])
        assert out["eng_plate_temp"] == ["0"]

    def test_the_whole_file_slice_hands_the_slicer_the_makers(self, tmp_path):
        seen: dict = {}
        with patch("kiln.maker_slicer.maker_filament", return_value=_MAKERS):
            _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen)
        filament = seen["filaments"][0]
        assert (filament["cool_plate_temp"], filament["cool_plate_temp_initial_layer"]) == (["35"], ["38"])
        assert filament["textured_plate_temp"] == ["55"]

    @pytest.mark.parametrize("key", ["bed_temperature", "first_layer_bed_temperature"])
    def test_a_bed_temperature_the_person_states_is_theirs_on_every_plate_allowed(self, key):
        out = plate_temperatures(self._KILNS, _MAKERS, maker_values=True, stated=[key])
        for plate in ("cool_plate", "hot_plate", "textured_plate"):
            assert (out[f"{plate}_temp"], out[f"{plate}_temp_initial_layer"]) == (["60"], ["65"])
        assert (out["eng_plate_temp"], out["eng_plate_temp_initial_layer"]) == (["0"], ["0"])

    def test_any_other_setting_they_state_leaves_the_plates_the_makers(self):
        out = plate_temperatures(self._KILNS, _MAKERS, maker_values=True, stated=["temperature", "layer_height"])
        assert (out["cool_plate_temp"], out["textured_plate_temp"]) == (["35"], ["55"])

    def test_the_whole_file_slice_keeps_the_bed_temperature_the_person_states(self, tmp_path):
        seen: dict = {}
        asked = {"bed_temperature": "70", "first_layer_bed_temperature": "72"}
        with patch("kiln.maker_slicer.maker_filament", return_value=_MAKERS):
            _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, stated=asked)
        filament = seen["filaments"][0]
        assert (filament["textured_plate_temp"], filament["textured_plate_temp_initial_layer"]) == (["70"], ["72"])
        assert (filament["cool_plate_temp"], filament["hot_plate_temp"]) == (["70"], ["70"])
        assert filament["eng_plate_temp"] == ["0"]
        # The rest of the filament is still the maker's.
        assert filament["filament_id"] == "INV01"

    def test_which_slices_those_are(self):
        assert maker_writes_whole_file(_RECORD, "bambu_studio") is True
        assert maker_writes_whole_file(_RECORD, "orcaslicer") is False
        assert maker_writes_whole_file({**_RECORD, "maker_slicer": {"name": "bambu_studio"}}, "bambu_studio") is False
        assert maker_writes_whole_file(None, "bambu_studio") is False


class TestItsFilamentIsTheMakersToo:
    """The maker's routines read settings of the filament.  In a file the
    maker's slicer writes whole, the filament carries each of the settings
    the printer's record names as the maker states it, unless the slice
    states its own."""

    def test_the_slice_asks_for_the_settings_the_record_names(self, tmp_path):
        seen: dict = {}
        asked: dict = {}

        def reader(kind, printer, **kwargs):
            asked.update(kwargs)
            return _MAKERS

        with patch("kiln.maker_slicer.maker_filament", reader):
            _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen)
        assert tuple(asked["keys"]) == ("temperature_vitrification", "filament_id")
        filament = seen["filaments"][0]
        assert filament["temperature_vitrification"] == ["45"]
        assert filament["filament_id"] == "INV01"

    def test_a_setting_the_slice_states_is_its_own(self):
        settings = {**_SETTINGS, "temperature_vitrification": "70"}
        filament = settings_to_orca_presets(settings, makers=[_MAKERS], maker_plate_values=True).filament
        assert filament["temperature_vitrification"] == ["70"]
        assert filament["filament_id"] == "INV01"

    def test_any_other_slice_carries_none_of_them(self):
        filament = settings_to_orca_presets(dict(_SETTINGS), makers=[_MAKERS]).filament
        assert "temperature_vitrification" not in filament and "filament_id" not in filament

    def test_which_settings_those_are(self):
        assert whole_file_filament_keys(_RECORD, "bambu_studio") == ("temperature_vitrification", "filament_id")
        assert whole_file_filament_keys(_RECORD, "orcaslicer") == ()
        bare = {**_RECORD, "maker_slicer": {"name": "bambu_studio", "routines": {FILE_KEYS: ["machine_start_gcode"]}}}
        assert whole_file_filament_keys(bare, "bambu_studio") == ()
        assert whole_file_filament_keys(None, "bambu_studio") == ()


_READ_PRESET = maker_slicer._maker_printer_preset


def _preset_with_flags(*args, **kwargs):
    """The maker's printer preset, stating three settings more."""
    resolved, vendor, shown = _READ_PRESET(*args, **kwargs)
    return {**resolved, "invented_flag": "1", "invented_fans": ["2", "3"], "invented_number": 3}, vendor, shown


class TestItsPrinterSettingsAreTheMakersToo:
    """In a file the maker's slicer writes whole, the printer's preset
    carries each setting of the printer the record names, as the maker's
    slicer states it."""

    def test_the_slicer_is_handed_the_settings_the_record_names(self, tmp_path):
        seen: dict = {}
        with patch("kiln.maker_slicer._maker_printer_preset", _preset_with_flags):
            _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen)
        assert seen["machine"]["invented_flag"] == "1"
        assert seen["machine"]["invented_fans"] == ["2", "3"]

    def test_only_text_settings_and_never_a_routine(self, tmp_path):
        with (
            patch("kiln.maker_slicer._maker_printer_preset", _preset_with_flags),
            patch("kiln.maker_slicer._vendor_files", return_value=[_preset_bundle(tmp_path / "app")]),
        ):
            facts = whole_file_machine_facts(_RECORD, _studio(), profile=_profile(tmp_path))
        assert facts == {"invented_flag": "1", "invented_fans": ["2", "3"]}

    def test_a_setting_the_caller_states_is_the_callers(self):
        settings = {**_SETTINGS, "invented_flag": "0"}
        machine = settings_to_orca_presets(settings, machine_facts={"invented_flag": "1", "invented_fans": ["2"]}).machine
        assert machine.get("invented_flag") != "1"
        assert machine["invented_fans"] == ["2"]

    def test_no_other_slice_is_handed_them(self, tmp_path):
        with patch("kiln.maker_slicer._maker_printer_preset", _preset_with_flags):
            assert whole_file_machine_facts(_RECORD, _prusa(), profile=_profile(tmp_path)) == {}
            assert whole_file_machine_facts(None, _studio(), profile=_profile(tmp_path)) == {}
        seen: dict = {}
        with patch("kiln.maker_slicer._maker_printer_preset", _preset_with_flags):
            _slice(tmp_path, found_first=_prusa(), installed=None, seen=seen)
        assert "machine" not in seen
