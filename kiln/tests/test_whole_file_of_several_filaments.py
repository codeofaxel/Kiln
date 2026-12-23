"""A print of more than one filament, for a printer Kiln supports this way, is
made whole by its maker's slicer and sent as that slicer's print package.

When that slicer cannot make it on this computer the print is refused before
anything is sliced, in one answer that says what to do.  A print of one
filament is unchanged.
"""

from __future__ import annotations

import json
import os
import shutil
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from kiln import maker_slicer, maker_slicer_notes, slicer_profiles
from kiln.maker_slicer import (
    FILAMENT_KEYS,
    FILE_KEYS,
    MACHINE_KEYS,
    NEEDS_MAKER_SLICER,
    PROCESS_KEYS,
    PROCESS_PRESET,
    SEVERAL_FILAMENTS,
    MakerFilament,
    maker_writes_whole_file,
    whole_file_filament_keys,
    whole_file_process_facts,
)
from kiln.maker_slicer_notes import TOOL_CHANGES_UNPROVEN
from kiln.printers.bambu_3mf import _package_plate, multi_nozzle_print_package, print_package_path_for
from kiln.slicer import NozzleMapError, SlicerInfo, slice_file
from kiln.slicer_orca import settings_to_orca_presets

from .test_maker_slicer import _SETTINGS, _plate, _preset_bundle, _prusa, _slicer_swapping, _studio
from .test_maker_slicer import _slicer_that_writes as _prusa_that_writes
from .test_slicer_multi_nozzle import _slicer_that_writes as _studio_that_writes

#: What the record names for a file of more than one filament.
_SEVERAL = {
    FILE_KEYS: ["change_filament_gcode"],
    MACHINE_KEYS: ["invented_rack"],
    FILAMENT_KEYS: ["invented_change_length"],
    PROCESS_PRESET: "Invented Print",
    PROCESS_KEYS: ["invented_tower"],
}

#: A one-nozzle machine whose record names the routines its maker's slicer
#: writes a whole file with, for one filament and for more than one.
_RECORD = {
    "kind": "rack",
    "stock": 1,
    "max": 1,
    "sliced_as": 1,
    "hardware_unverified": True,
    "maker_slicer": {
        "name": "bambu_studio",
        "min_version": "2.0.0",
        "routines": {
            "vendor": "Invented",
            "min_profile_version": "01.02.00.00",
            "preset": "Invented Two {nozzle} nozzle",
            FILE_KEYS: ["machine_start_gcode", "machine_end_gcode"],
            FILAMENT_KEYS: ["filament_id"],
            MACHINE_KEYS: ["invented_flag"],
            SEVERAL_FILAMENTS: _SEVERAL,
        },
    },
}

#: A printer with one nozzle that changes filament by itself, whose record
#: names its maker's slicer for a print of several filaments and nothing for a
#: print of one.
_SEVERAL_ONLY = {
    "kind": "single",
    "stock": 1,
    "max": 1,
    "sliced_as": 1,
    "maker_slicer": {
        "name": "bambu_studio",
        "routines": {
            "vendor": "Invented",
            "min_profile_version": "01.02.00.00",
            "preset": "Invented Two {nozzle} nozzle",
            SEVERAL_FILAMENTS: {
                FILE_KEYS: ["machine_start_gcode", "change_filament_gcode", "machine_end_gcode"],
                MACHINE_KEYS: ["invented_rack"],
            },
        },
    },
}

#: The same record naming nothing for a file of more than one filament.
_ONE_FILAMENT_ONLY = {
    **_RECORD,
    "maker_slicer": {
        **_RECORD["maker_slicer"],
        "routines": {k: v for k, v in _RECORD["maker_slicer"]["routines"].items() if k != SEVERAL_FILAMENTS},
    },
}

#: A Bambu printer Kiln holds no start for, and one it holds a start for.
_NO_START = "bambu_p3c"
_HELD_START = "bambu_a1"

_CHANGE = "M620 S[next_filament_id]A\nT[next_filament_id]\nM621 S[next_filament_id]A"
_BODY = (
    "G28\nM620 S0A\nT0\nM621 S0A\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\nG1 X1 Y1 E1\n"
    "M620 S1A\nT1\nM621 S1A\nG1 X2 Y2 E1\n"
)

_READ_PRESET = maker_slicer._maker_printer_preset

#: What the maker's filament preset states.
_STATED = {"filament_id": "INV01", "invented_change_length": ["0"]}


def _makers_filament(_kind, _printer, *, keys=(), **_more) -> MakerFilament:
    """The maker's facts for a filament: the settings asked for by name."""
    return MakerFilament(
        slicer="bambu_studio", vendor="Invented", preset="Generic PLA", version="1.2", filament_type="PLA",
        plates={}, facts={key: _STATED[key] for key in keys if key in _STATED},
    )


#: What the maker's print preset states.
_PRINT_STATED = {"invented_tower": "1", "invented_width": "60"}


def _makers_print_preset(_bundles, kind, name):
    """The maker's print preset, by name; any other preset is not held."""
    if (kind, name) != ("processes", "Invented Print"):
        raise KeyError(name)
    return dict(_PRINT_STATED)


def _preset_with_a_rack(*args, **kwargs):
    """The maker's printer preset, stating two settings more."""
    resolved, vendor, shown = _READ_PRESET(*args, **kwargs)
    return {**resolved, "invented_flag": "1", "invented_rack": ["7"]}, vendor, shown


def _profile(tmp_path: Path, record: dict, printer_id: str, stated: dict[str, str] | None = None) -> str:
    merged = {**_SETTINGS, **(stated or {})}
    slicer_profiles._apply_profile_invariants(merged)
    body = slicer_profiles._settings_to_ini(merged, "Invented", printer_id=printer_id, stated=list(stated or ()))
    ini = tmp_path / f"{printer_id}.ini"
    ini.write_text(slicer_profiles._with_nozzles(body, slicer_profiles.fitted_record(record, None)))
    return str(ini)


def _slice(
    tmp_path, *, found_first, installed, seen, filaments=2, record=_RECORD, printer_id=_NO_START,
    other_dialect=None, noted=None, stated=None, **kwargs,
):
    plate = _plate(tmp_path, filaments)
    if noted is not None:
        noted(str(plate))

    def run(cmd, **more):
        seen["ran"] = cmd[0]
        fake = _studio_that_writes("", seen, body=_BODY) if "--load-settings" in cmd else _prusa_that_writes(seen)
        return fake(cmd, **more)

    with (
        patch("kiln.slicer.find_slicer", return_value=found_first),
        patch("kiln.maker_slicer._find", return_value=installed),
        patch("kiln.maker_slicer._vendor_files", return_value=[_preset_bundle(tmp_path / "app")]),
        patch("kiln.maker_slicer._maker_printer_preset", _preset_with_a_rack),
        patch("kiln.maker_slicer.maker_filament", _makers_filament),
        patch("kiln.maker_slicer._maker_bundles", return_value={"Invented": object()}),
        patch("kiln.maker_slicer._resolve_in", _makers_print_preset),
        patch("kiln.slicer._find_bambu_dialect_slicer", return_value=other_dialect),
        patch("kiln.slicer._gcode_output_is_complete", return_value=True),
        patch("kiln.slicer._run_slicer_with_startup_retry", run),
    ):
        return slice_file(
            plate, output_dir=str(tmp_path / "out"),
            profile=_profile(tmp_path, record, printer_id, stated), **kwargs,
        )


def _studio_at(version: str) -> SlicerInfo:
    return SlicerInfo(path="/fake/BambuStudio", name="bambustudio", version=f"BambuStudio-{version}")


class TestTheMakersSlicerWritesItWhole:
    def test_an_unnamed_slicer_gives_way_to_the_makers(self, tmp_path):
        seen: dict = {}
        result = _slice(tmp_path, found_first=_prusa(), installed=_studio(), seen=seen)
        assert seen["ran"] == "/fake/BambuStudio"
        assert result.start_routine["in_file"] is True and result.start_routine["slicer"] == "bambu_studio"

    def test_another_slicer_of_its_kind_found_first_gives_way_too(self, tmp_path):
        seen: dict = {}
        other = SlicerInfo(path="/fake/OrcaSlicer", name="orcaslicer")
        _slice(tmp_path, found_first=other, installed=_studio(), seen=seen, other_dialect=other)
        assert seen["ran"] == "/fake/BambuStudio"

    def test_the_file_opens_ends_and_changes_filament_with_the_printers_own(self, tmp_path):
        seen: dict = {}
        _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen)
        assert seen["machine"]["machine_start_gcode"] == "G28\nTWO START\nLINE TWO"
        assert seen["machine"]["machine_end_gcode"] == "COMMON END"
        assert seen["machine"]["change_filament_gcode"] == _CHANGE

    def test_there_is_one_filament_preset_for_each_filament(self, tmp_path):
        seen: dict = {}
        _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, filaments=3)
        assert len(seen["filaments"]) == 3

    def test_the_printer_and_each_filament_carry_what_the_record_names_for_it(self, tmp_path):
        seen: dict = {}
        _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen)
        assert seen["machine"]["invented_flag"] == "1"
        assert seen["machine"]["invented_rack"] == ["7"]
        assert seen["process"]["invented_tower"] == "1"
        for filament in seen["filaments"]:
            assert filament["filament_id"] == "INV01"
            assert filament["invented_change_length"] == ["0"]

    def test_the_slicers_own_package_is_the_file_that_is_sent(self, tmp_path):
        seen: dict = {}
        result = _slice(tmp_path, found_first=_prusa(), installed=_studio(), seen=seen)
        assert "--export-3mf" in seen["cmd"]
        package = print_package_path_for(result.output_path)
        assert os.path.isfile(package)
        assert multi_nozzle_print_package(result.output_path) == package


class TestAPrintOfOneFilamentIsMadeAsItIs:
    def test_it_carries_nothing_the_record_names_for_several(self, tmp_path):
        seen: dict = {}
        _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, filaments=1)
        assert seen["machine"]["machine_start_gcode"] == "G28\nTWO START\nLINE TWO"
        assert seen["machine"].get("change_filament_gcode") != _CHANGE
        assert "invented_rack" not in seen["machine"]
        assert "invented_tower" not in seen["process"]
        assert "invented_change_length" not in seen["filaments"][0]
        assert seen["filaments"][0]["filament_id"] == "INV01"

    def test_its_reply_says_nothing_of_tool_changes(self, tmp_path):
        result = _slice(tmp_path, found_first=_studio(), installed=_studio(), seen={}, filaments=1)
        assert result.tool_changes is None and TOOL_CHANGES_UNPROVEN not in result.message

    def test_what_the_record_names_for_each(self):
        assert whole_file_filament_keys(_RECORD, "bambu_studio") == ("filament_id",)
        assert whole_file_filament_keys(_RECORD, "bambu_studio", filaments=2) == (
            "filament_id", "invented_change_length",
        )
        with (
            patch("kiln.maker_slicer._maker_bundles", return_value={"Invented": object()}),
            patch("kiln.maker_slicer._resolve_in", _makers_print_preset),
        ):
            assert whole_file_process_facts(_RECORD, _studio(), filaments=1) == {}
            assert whole_file_process_facts(_RECORD, _studio(), filaments=2) == {"invented_tower": "1"}
            assert whole_file_process_facts(_RECORD, _prusa(), filaments=2) == {}
        assert maker_writes_whole_file(_ONE_FILAMENT_ONLY, "bambu_studio") is True
        assert maker_writes_whole_file(_ONE_FILAMENT_ONLY, "bambu_studio", filaments=2) is False

    def test_a_print_setting_the_caller_states_is_the_callers(self):
        settings = {**_SETTINGS, "invented_tower": "0"}
        process = settings_to_orca_presets(settings, process_facts={"invented_tower": "1", "invented_width": "60"}).process
        assert process.get("invented_tower") != "1"
        assert process["invented_width"] == "60"


class TestRefusedBeforeAnythingIsSliced:
    def _refused(self, tmp_path, **kwargs) -> tuple[str, dict]:
        seen: dict = {}
        with pytest.raises(NozzleMapError) as refused:
            _slice(tmp_path, seen=seen, **kwargs)
        assert refused.value.code == NEEDS_MAKER_SLICER
        assert "ran" not in seen
        assert not list((tmp_path / "out").glob("*")) if (tmp_path / "out").exists() else True
        return str(refused.value), seen

    def test_the_makers_slicer_is_not_installed(self, tmp_path):
        said, _ = self._refused(tmp_path, found_first=_prusa(), installed=None)
        assert "Bambu Studio" in said and "isn't installed" in said
        assert "Install Bambu Studio (free) from bambulab.com/download/studio" in said
        assert "so nothing was sliced" in said

    def test_the_makers_slicer_is_too_old(self, tmp_path):
        old = _studio_at("01.09.00.00")
        said, _ = self._refused(tmp_path, found_first=old, installed=old)
        assert "1.9.0.0" in said and "Update Bambu Studio to 2.0.0 or newer" in said

    def test_another_slicer_was_named(self, tmp_path):
        said, _ = self._refused(tmp_path, found_first=_prusa(), installed=_studio(), slicer_path="/fake/PrusaSlicer")
        assert "PrusaSlicer was named" in said and "leave the slicer unnamed, or name Bambu Studio" in said

    def test_the_makers_slicer_does_not_state_the_printers_routines(self, tmp_path):
        seen: dict = {}
        asks = {**_SEVERAL, FILE_KEYS: ["absent_change_gcode"]}
        record = {
            **_RECORD,
            "maker_slicer": {
                **_RECORD["maker_slicer"],
                "routines": {**_RECORD["maker_slicer"]["routines"], SEVERAL_FILAMENTS: asks},
            },
        }
        with pytest.raises(NozzleMapError) as refused:
            _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, record=record)
        assert "ran" not in seen and "does not state every routine" in str(refused.value)

    @pytest.mark.parametrize("which", [MACHINE_KEYS, PROCESS_KEYS])
    def test_the_makers_slicer_does_not_state_a_setting_the_record_names(self, tmp_path, which):
        seen: dict = {}
        asks = {**_SEVERAL, which: [*_SEVERAL[which], "invented_absent"]}
        record = {
            **_RECORD,
            "maker_slicer": {
                **_RECORD["maker_slicer"],
                "routines": {**_RECORD["maker_slicer"]["routines"], SEVERAL_FILAMENTS: asks},
            },
        }
        with pytest.raises(NozzleMapError) as refused:
            _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, record=record)
        assert "ran" not in seen and "does not state every setting" in str(refused.value)

    def test_on_the_shared_server_no_slicer_is_named_to_install(self, tmp_path):
        with patch("kiln.maker_slicer._on_shared_server", return_value=True):
            said, _ = self._refused(tmp_path, found_first=_prusa(), installed=None)
        assert "Install" not in said and "on your own computer" in said

    def test_a_printer_kiln_holds_a_start_for_is_told_what_still_slices(self, tmp_path):
        said, _ = self._refused(tmp_path, found_first=_prusa(), installed=None, printer_id=_HELD_START)
        assert "so nothing was sliced; a print in one color still slices without Bambu Studio. Install" in said

    def test_each_refusal_ends_with_what_to_do(self, tmp_path):
        said, _ = self._refused(tmp_path, found_first=_prusa(), installed=None)
        assert said.startswith("Bambu Studio writes this printer's print file in more than one color")
        assert said.endswith("and slice again.") and said.count(". ") == 1


class TestTheAdviceNamesASlicerKilnCanRead:
    """The newest OrcaSlicer keeps its makers' settings where Kiln cannot read
    them, so a person is told which version to install, wherever Kiln says to
    get it."""

    _RECORD = {**_SEVERAL_ONLY, "maker_slicer": {**_SEVERAL_ONLY["maker_slicer"], "name": "orcaslicer"}}
    _GET = "Install OrcaSlicer 2.3.2 (free) from github.com/OrcaSlicer/OrcaSlicer/releases/tag/v2.3.2 and slice again."

    def _said(self, *, installed, files=(), nozzle="0.4", record=_RECORD) -> str:
        orca = SlicerInfo(path="/fake/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2") if installed else None
        with (
            patch("kiln.maker_slicer._find", return_value=orca),
            patch("kiln.maker_slicer._vendor_files", return_value=list(files)),
            patch("kiln.maker_slicer._nozzle_size", return_value=nozzle),
            pytest.raises(NozzleMapError) as refused,
        ):
            maker_slicer.slicer_for_several_filaments(record, _prusa(), chosen=False, printer=_HELD_START)
        assert refused.value.code == NEEDS_MAKER_SLICER
        return str(refused.value)

    def test_when_it_is_not_installed(self):
        assert self._said(installed=False).endswith(f"a print in one color still slices without OrcaSlicer. {self._GET}")

    def test_when_the_one_installed_keeps_them_where_kiln_cannot_read_them(self):
        said = self._said(installed=True)
        assert said.startswith("The OrcaSlicer installed does not hold its maker's printer settings where Kiln can read them")
        assert said.endswith(self._GET)

    def test_when_the_settings_it_holds_are_too_old(self, tmp_path):
        routines = {**self._RECORD["maker_slicer"]["routines"], "min_profile_version": "99.0"}
        record = {**self._RECORD, "maker_slicer": {**self._RECORD["maker_slicer"], "routines": routines}}
        said = self._said(installed=True, files=[_preset_bundle(tmp_path)], record=record)
        assert "older than the 99.0 Kiln needs" in said and said.endswith(self._GET)

    def test_a_nozzle_size_its_maker_has_no_settings_for_is_not_a_slicer_to_install(self, tmp_path):
        said = self._said(installed=True, files=[_preset_bundle(tmp_path)], nozzle="0.15")
        assert said.endswith("Fit a 0.4 mm nozzle, or print it in one color, and slice again.")
        assert "Install" not in said

    def test_the_notes_and_the_checkup_name_it_too(self):
        for need in (maker_slicer.INSTALL, maker_slicer.UPDATE):
            miss = maker_slicer.Miss("orcaslicer", need, floor="2.3.0")
            assert maker_slicer_notes._what_to_do(miss) == "Install OrcaSlicer 2.3.2 (free)"
            assert maker_slicer.install_words(miss) == {
                "download": "github.com/OrcaSlicer/OrcaSlicer/releases/tag/v2.3.2",
            }
        studio = maker_slicer.Miss("bambu_studio", maker_slicer.UPDATE, floor="2.0.0")
        assert maker_slicer_notes._what_to_do(studio) == "Update Bambu Studio to 2.0.0 or newer (free)"


#: The same record with a rack of two tools on its one nozzle position.
_TWO_TOOLS = {**_RECORD, "positions": [{"id": 1, "hotends": 2}]}


class TestNoMoreColorsThanTheRackHolds:
    def test_a_print_of_more_colors_than_tools_is_refused_before_anything_is_sliced(self, tmp_path):
        seen: dict = {}
        with pytest.raises(NozzleMapError) as refused:
            _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, filaments=3, record=_TWO_TOOLS)
        assert refused.value.code == "MORE_FILAMENTS_THAN_NOZZLES"
        assert "ran" not in seen
        assert str(refused.value) == (
            "This printer's rack holds 2 tools and this print uses 3 colors, so nothing was sliced; "
            "a print of 2 colors or fewer still slices. Use 2 colors or fewer and slice again."
        )

    def test_a_print_of_as_many_colors_as_tools_slices(self, tmp_path):
        seen: dict = {}
        _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, filaments=2, record=_TWO_TOOLS)
        assert seen["ran"] == "/fake/BambuStudio"

    def test_a_record_that_states_no_rack_size_sets_no_limit(self, tmp_path):
        seen: dict = {}
        _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, filaments=3)
        assert seen["ran"] == "/fake/BambuStudio"

    def test_the_tools_of_every_position_count(self):
        both = {"positions": [{"id": 1, "hotends": 1}, {"id": 2, "hotends": 6}]}
        assert maker_slicer.tools_held(both) == 7
        assert maker_slicer.tools_held({"positions": [{"id": 1}, {"id": 2}]}) is None
        assert maker_slicer.tools_held(None) is None


class TestAPrinterThatChangesFilamentByItself:
    """Its record names its maker's slicer for several filaments alone."""

    def _slice(self, tmp_path, **kwargs):
        return _slice(tmp_path, record=_SEVERAL_ONLY, printer_id=_HELD_START, **kwargs)

    def test_a_print_of_several_filaments_is_the_makers_whole_file(self, tmp_path):
        seen: dict = {}
        self._slice(tmp_path, found_first=_prusa(), installed=_studio(), seen=seen)
        assert seen["ran"] == "/fake/BambuStudio"
        assert seen["machine"]["change_filament_gcode"] == _CHANGE
        assert seen["machine"]["machine_end_gcode"] == "COMMON END"
        assert seen["machine"]["invented_rack"] == ["7"]

    def test_a_print_of_one_filament_is_not(self, tmp_path):
        seen: dict = {}
        result = self._slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, filaments=1)
        assert "TWO START" not in seen["machine"].get("machine_start_gcode", "")
        assert seen["machine"].get("change_filament_gcode") != _CHANGE and "invented_rack" not in seen["machine"]
        assert result.start_routine is None

    @pytest.mark.parametrize("found", [_prusa(), SlicerInfo(path="/fake/OrcaSlicer", name="orcaslicer")])
    def test_one_that_holds_one_spool_slices_as_it_did(self, tmp_path, found):
        """The same printer without its filament changer, or with one spool on
        it, is asked for no slicer of its maker's."""
        seen: dict = {}
        other = found if found.name == "orcaslicer" else None
        result = self._slice(tmp_path, found_first=found, installed=None, seen=seen, one_feed=True, other_dialect=other)
        assert result.success and seen["ran"] == found.path

    @pytest.mark.parametrize(("record", "told"), [
        (_SEVERAL_ONLY, "Kiln sees no filament changer on this printer, so it sliced this for one filament. If one is "
                        "fitted, wait a minute after switching the printer on, then slice it again."),
        ({**_SEVERAL_ONLY, "maker_slicer": {}}, "This printer holds one spool, so Kiln sliced it for one filament."),
    ], ids=["one that can have a changer", "one that never has"])
    def test_one_that_shows_no_changer_is_not_said_to_have_none(self, tmp_path, monkeypatch, record, told):
        """It may be fitted and not read yet: the person is told what to do then."""
        monkeypatch.setattr(f"{__name__}._prusa_that_writes", lambda seen: _slicer_swapping(seen, 0, tools=1))
        said = _slice(
            tmp_path, record=record, printer_id=_HELD_START, found_first=_prusa(), installed=None, seen={}, one_feed=True,
        ).message
        assert told in said and ("holds one spool" in said) is (told.startswith("This printer holds"))

    @pytest.mark.parametrize("one_feed", [False, None])
    def test_one_that_feeds_several_or_was_not_read_needs_the_makers_slicer(self, tmp_path, one_feed):
        seen: dict = {}
        with pytest.raises(NozzleMapError) as refused:
            self._slice(tmp_path, found_first=_prusa(), installed=None, seen=seen, one_feed=one_feed)
        assert refused.value.code == NEEDS_MAKER_SLICER and "ran" not in seen

    def test_a_slicer_that_would_write_the_changes_anyway_writes_the_makers(self, tmp_path):
        seen: dict = {}
        self._slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, one_feed=True)
        assert seen["machine"]["change_filament_gcode"] == _CHANGE

    def test_a_start_somebody_stated_opens_it(self, tmp_path):
        """Theirs opens the file; the changes and the end are the maker's."""
        seen: dict = {}
        _slice(
            tmp_path, record=_SEVERAL_ONLY, printer_id="invented_two", found_first=_studio(), installed=_studio(),
            seen=seen, stated={"start_gcode": "G28\\nMY START"},
        )
        machine = seen["machine"]
        assert "MY START" in machine["machine_start_gcode"] and "TWO START" not in machine["machine_start_gcode"]
        assert machine["change_filament_gcode"] == _CHANGE and machine["machine_end_gcode"] == "COMMON END"

    def test_a_printer_with_a_tool_for_each_filament_never_holds_one_spool(self, tmp_path):
        seen: dict = {}
        _slice(
            tmp_path, found_first=_prusa(), installed=_studio(), seen=seen, one_feed=True,
            record={**_RECORD, "positions": [{"id": 1, "hotends": 2}]},
        )
        assert seen["ran"] == "/fake/BambuStudio"


class TestAPrinterThatPurgesByItself:
    """A printer that purges each change of filament by the volumes its file
    states is told the ones its maker's slicer works out from the colors, not
    the ones Kiln composed the plate with."""

    _RECORD = {
        **_SEVERAL_ONLY,
        "maker_slicer": {
            "name": "bambu_studio",
            "routines": {
                **_SEVERAL_ONLY["maker_slicer"]["routines"],
                SEVERAL_FILAMENTS: {
                    FILE_KEYS: ["machine_start_gcode", "change_filament_gcode", "machine_end_gcode"],
                    MACHINE_KEYS: ["single_extruder_multi_material", "purge_in_prime_tower"],
                },
            },
        },
    }

    def _handed_over(self, tmp_path, monkeypatch, project: dict, *, in_the_tower="0") -> dict:
        """What the plate the slicer is handed states of its project."""
        whole, held = _preset_with_a_rack, {}

        def preset(*args, **kwargs):
            resolved, vendor, shown = whole(*args, **kwargs)
            own = {"single_extruder_multi_material": "1", "purge_in_prime_tower": in_the_tower}
            return {**resolved, **own}, vendor, shown

        def project_of(plate) -> dict:
            with zipfile.ZipFile(plate) as zf:
                return json.loads(zf.read("Metadata/project_settings.config"))

        def stated(plate):
            with zipfile.ZipFile(plate, "a") as zf:
                zf.writestr("Metadata/project_settings.config", json.dumps(project))

        writes = _studio_that_writes

        def reads_the_plate(header, seen, **more):
            run = writes(header, seen, **more)

            def reading(cmd, **kwargs):
                held.update(next(project_of(arg) for arg in cmd if str(arg).endswith("plate.3mf")))
                return run(cmd, **kwargs)

            return reading

        monkeypatch.setattr(f"{__name__}._preset_with_a_rack", preset)
        monkeypatch.setattr(f"{__name__}._studio_that_writes", reads_the_plate)
        _slice(
            tmp_path, found_first=_studio(), installed=_studio(), seen={}, record=self._RECORD,
            printer_id=_HELD_START, noted=stated,
        )
        return held

    def test_the_volumes_kiln_composed_the_plate_with_are_left_out(self, tmp_path, monkeypatch):
        composed = {"flush_volumes_matrix": ["0", "30", "30", "0"], "flush_multiplier": ["1"], "filament_type": ["PLA", "PLA"]}
        handed = self._handed_over(tmp_path, monkeypatch, composed)
        assert handed == {"flush_multiplier": ["1"], "filament_type": ["PLA", "PLA"]}

    @pytest.mark.parametrize("project", [
        {"flush_volumes_matrix": ["0", "800", "800", "0"], "flush_multiplier": ["1"], "filament_type": ["PLA", "PETG"]},
        {"flush_volumes_matrix": ["0", "30", "30", "0"], "flush_multiplier": ["1"], "printer_model": "Invented"},
    ], ids=["two plastics Kiln could not check", "a project a person saved"])
    def test_these_volumes_stay(self, tmp_path, monkeypatch, project):
        assert self._handed_over(tmp_path, monkeypatch, project) == project

    def test_a_plate_that_names_a_part_many_times_does_not_grow(self, tmp_path):
        """Copied, each part is copied as itself, or handed over as it is: a plate
        naming a large one many times over never becomes that many copies of it."""
        from kiln.project_plates import for_a_printer_that_purges

        plate, name = tmp_path / "plate.3mf", "Metadata/extra.bin"
        with warnings.catch_warnings(), zipfile.ZipFile(plate, "w", zipfile.ZIP_DEFLATED) as zf:
            warnings.simplefilter("ignore")
            zf.writestr("Metadata/project_settings.config", json.dumps({"flush_volumes_matrix": ["0", "30", "30", "0"]}))
            for body in [b"a"] * 20 + [b"b" * 100_000]:
                zf.writestr(name, body)
        handed, scratch = for_a_printer_that_purges(str(plate))
        try:
            with zipfile.ZipFile(handed) as zf:
                assert [i.file_size for i in zf.infolist() if i.filename == name] == [1] * 20 + [100_000]
        finally:
            if scratch is not None:
                shutil.rmtree(scratch)

    def test_a_printer_that_purges_into_its_tower_keeps_the_plates_volumes(self, tmp_path, monkeypatch):
        composed = {"flush_volumes_matrix": ["0", "30", "30", "0"], "flush_multiplier": ["1"]}
        assert self._handed_over(tmp_path, monkeypatch, composed, in_the_tower="1") == composed


class TestTheFileHomesThePrinter:
    """A maker's start can leave homing to a macro of the printer's own, which
    Kiln's start check cannot always read, so the file homes first."""

    @pytest.mark.parametrize(("start", "opens"), [
        ("M140 S0\nINVENTED_START", "G28\nM140 S0\nINVENTED_START"),
        ("M140 S0\nG28\nINVENTED_START", "M140 S0\nG28\nINVENTED_START"),
        ("M140 S0\n  G28 X Y ; near the chute", "M140 S0\n  G28 X Y ; near the chute"),
        ("M140 S0\nG280 ; a wipe", "G28\nM140 S0\nG280 ; a wipe"),
    ])
    def test_a_start_with_no_home_of_its_own_gets_one(self, tmp_path, start, opens):
        whole = _preset_with_a_rack

        def preset(*args, **kwargs):
            resolved, vendor, shown = whole(*args, **kwargs)
            return {**resolved, "machine_start_gcode": start}, vendor, shown

        seen: dict = {}
        with patch(f"{__name__}._preset_with_a_rack", preset):
            _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen)
        assert seen["machine"]["machine_start_gcode"] == opens


class TestARecordThatNamesNothingForSeveral:
    def test_a_printer_only_its_makers_slicer_writes_for_is_refused(self, tmp_path):
        seen: dict = {}
        with pytest.raises(NozzleMapError) as refused:
            _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen, record=_ONE_FILAMENT_ONLY)
        assert refused.value.code == NEEDS_MAKER_SLICER and "ran" not in seen
        assert "more than one color" in str(refused.value)

    def test_a_printer_kiln_holds_a_start_for_is_sliced_as_any_other(self, tmp_path):
        seen: dict = {}
        result = _slice(
            tmp_path, found_first=_studio(), installed=_studio(), seen=seen, record=_ONE_FILAMENT_ONLY,
            printer_id=_HELD_START,
        )
        assert seen["ran"] == "/fake/BambuStudio"
        assert seen["machine"].get("change_filament_gcode") != _CHANGE
        assert result.tool_changes is None


class TestTheReplySaysWhatIsNotProven:
    def test_once_when_the_record_says_so(self, tmp_path):
        result = _slice(tmp_path, found_first=_studio(), installed=_studio(), seen={})
        assert result.message.count(TOOL_CHANGES_UNPROVEN) == 1
        assert result.tool_changes == {"hardware_unverified": True, "said": TOOL_CHANGES_UNPROVEN}
        assert result.to_dict()["tool_changes"]["hardware_unverified"] is True

    def test_not_when_the_record_does_not(self, tmp_path):
        proven = {k: v for k, v in _RECORD.items() if k != "hardware_unverified"}
        result = _slice(tmp_path, found_first=_studio(), installed=_studio(), seen={}, record=proven)
        assert result.tool_changes is None and TOOL_CHANGES_UNPROVEN not in result.message


def _color_only(path: str) -> None:
    from kiln.color_only import read_note, write_into_3mf

    assert write_into_3mf(path, {"v": 1, "base": 1, "look": [{"filament": 2, "name": "black"}], "what": "colors"})
    assert read_note(path)


class TestANoteWrittenIntoTheFile:
    """Kiln writes notes of its own into the sliced file; the package that
    prints holds the file as it ends up."""

    def test_the_package_still_holds_it_and_is_the_one_sent(self, tmp_path):
        result = _slice(tmp_path, found_first=_studio(), installed=_studio(), seen={}, noted=_color_only)
        text = Path(result.output_path).read_text()
        assert text.count("; kiln_color_only = ") == 1
        package = print_package_path_for(result.output_path)
        assert multi_nozzle_print_package(result.output_path) == package
        assert _package_plate(package)[0] == text.encode()
