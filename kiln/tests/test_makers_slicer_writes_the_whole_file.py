"""A printer whose start Kiln does not hold is sliced by its maker's slicer,
which writes the whole file, and the print package that slicer makes with the
slice is the file that is sent.

With the maker's slicer in use the file opens and ends with the printer's own
routines, read from that slicer's settings, and its package is kept beside
the slice.  With another slicer found first, an unnamed slicer gives way to
the maker's when it is installed.  With the maker's slicer absent the slice
is made and no print file is: packing it would start the printer on another
machine's sequence, which Kiln refuses.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from kiln import slicer_profiles
from kiln.maker_slicer import FILE_KEYS, maker_slicer_for_own_start
from kiln.printers.bambu_3mf import (
    NoOwnSequenceError,
    build_bambu_3mf,
    multi_nozzle_print_package,
    print_package_path_for,
)
from kiln.slicer import slice_file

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
        },
    },
}

#: A Bambu printer Kiln holds no start for.
_PRINTER = "bambu_p3c"

_BODY = "G28\n; CHANGE_LAYER\n; Z_HEIGHT: 0.2\nG1 X1 Y1 E1\n"


def _profile(tmp_path: Path, *, printer_id: str = _PRINTER) -> str:
    merged = dict(_SETTINGS)
    slicer_profiles._apply_profile_invariants(merged)
    body = slicer_profiles._settings_to_ini(merged, "Invented", printer_id=printer_id, stated=[])
    ini = tmp_path / f"{printer_id}.ini"
    ini.write_text(slicer_profiles._with_nozzles(body, slicer_profiles.fitted_record(_RECORD, None)))
    return str(ini)


def _slice(tmp_path, *, found_first, installed, seen, printer_id: str = _PRINTER, **kwargs):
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
            profile=_profile(tmp_path, printer_id=printer_id), **kwargs,
        )


class TestTheMakersSlicerWritesTheWholeFile:
    def test_the_file_opens_and_ends_with_the_printers_own(self, tmp_path):
        seen: dict = {}
        result = _slice(tmp_path, found_first=_studio(), installed=_studio(), seen=seen)
        assert seen["machine"]["machine_start_gcode"] == "TWO START\nLINE TWO"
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
        result = _slice(tmp_path, found_first=_prusa(), installed=_studio(), seen=seen, slicer_path="/fake/PrusaSlicer")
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
