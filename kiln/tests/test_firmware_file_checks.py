"""A printer whose firmware checks a file before printing it is handed the
lines it checks by, at the top of the print.

The printer's settings state them (``firmware_file_checks``); Kiln writes
them above its own warm-up lines and nowhere else, and only in the one shape
such a line has.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kiln.slicer_profiles import (
    _NOZZLES_MARK,
    FILE_CHECKS_KEY,
    _apply_profile_invariants,
    file_checks,
    split_file_checks,
    start_floor,
    with_file_checks,
)

_CHECK = 'M862.6 P"Input shaper"'
_TEMPS = {"temperature": "215", "bed_temperature": "60"}


def test_the_checks_open_the_warm_up_lines_and_the_setting_never_reaches_a_slicer():
    settings = {**_TEMPS, FILE_CHECKS_KEY: _CHECK}
    _apply_profile_invariants(settings)
    assert settings["start_gcode"] == f"{_CHECK}\\n{start_floor(_TEMPS)}"
    assert FILE_CHECKS_KEY not in settings


def test_a_profile_with_no_checks_starts_as_before():
    settings = dict(_TEMPS)
    _apply_profile_invariants(settings)
    assert settings["start_gcode"] == start_floor(_TEMPS)


def test_a_start_routine_the_profile_states_is_left_whole():
    settings = {**_TEMPS, "start_gcode": "PRINT_START", FILE_CHECKS_KEY: _CHECK}
    _apply_profile_invariants(settings)
    assert settings["start_gcode"] == "PRINT_START" and FILE_CHECKS_KEY not in settings


@pytest.mark.parametrize(
    "stated",
    [
        "G28", "M104 S300", f"{_CHECK}\\nM104 S300", 'M862.6 P"Input shaper" ; M104 S300',
        'M862.6 P"a\\nG28"', "M862.9 P1", "\\n".join([_CHECK] * 5),
    ],
)
def test_anything_but_a_check_line_writes_nothing(stated):
    assert file_checks(stated) == []
    settings = {**_TEMPS, FILE_CHECKS_KEY: stated}
    _apply_profile_invariants(settings)
    assert settings["start_gcode"] == start_floor(_TEMPS)


def test_several_checks_are_kept_in_order_and_read_back():
    stated = 'M862.3 P "MK4"\\nM862.5 P2\\n' + _CHECK
    checks = file_checks(stated)
    assert checks == ['M862.3 P "MK4"', "M862.5 P2", _CHECK]
    floor = start_floor(_TEMPS)
    assert split_file_checks(with_file_checks(checks, floor)) == (checks, floor)
    assert split_file_checks(floor) == ([], floor)


_PRUSASLICER = "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer"


@pytest.mark.skipif(not Path(_PRUSASLICER).exists(), reason="needs PrusaSlicer")
def test_a_real_slice_opens_with_the_check_and_keeps_it_when_the_material_changes_the_heat(tmp_path):
    import trimesh

    from kiln.slicer import slice_file
    from kiln.slicer_profiles import resolve_slicer_profile

    box = trimesh.creation.box(extents=(20, 20, 4))
    box.apply_translation((0, 0, 2))
    stl = tmp_path / "box.stl"
    box.export(str(stl))
    # The start Kiln writes: a profile that states no start and names no
    # routine of the printer's maker's slicer, whatever the printer's record
    # carries where this runs.
    lines = [
        line for line in Path(resolve_slicer_profile("prusa_mk4")).read_text().splitlines()
        if not line.startswith(("start_gcode", _NOZZLES_MARK))
    ]
    ini = tmp_path / "checked.ini"
    ini.write_text("\n".join([*lines, f"{FILE_CHECKS_KEY} = {_CHECK}", ""]))

    def opens(**how) -> list[str]:
        out = slice_file(
            str(stl), output_dir=str(tmp_path / f"out{len(how)}"), output_name="box.gcode",
            profile=str(ini), slicer_path=_PRUSASLICER, **how,
        )
        assert out.success, out.message
        text = Path(out.output_path).read_text(errors="replace")
        assert FILE_CHECKS_KEY not in text
        return [line.strip() for line in text.split("\n") if line.strip() and not line.startswith(";")][:4]

    plain = opens()
    assert plain[0] == _CHECK and plain[2] == "G28"
    hotter = opens(material="PETG")
    assert hotter[0] == _CHECK and hotter[2] == "G28"
    assert (hotter[1], hotter[3]) != (plain[1], plain[3])
