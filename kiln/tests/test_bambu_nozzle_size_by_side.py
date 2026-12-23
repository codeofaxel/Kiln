"""A printer that prints from two nozzles, one on each side, or a rack of them
on its right.

Covered: a print is judged against the nozzle on the side it prints from, at
the gate every start passes and in the pre-flight; the size Kiln slices for
is the left nozzle's, which Kiln's own files print from; a side the file or
the printer doesn't state is never counted as agreeing and never blocks; and
other printers are read as before.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kiln.nozzle_size_check import MISMATCH_CODE, check_nozzle_size
from kiln.printers import print_gate
from kiln.printers.bambu_nozzle_plan import LEFT, RIGHT, sizes_of_file
from tests._h2c_report import h2c, report
from tests._tool_slot_prints import BLACK, RED, plate, starts
from tests.test_bambu_one_color_start_by_slot import _adapter
from tests.test_bambu_right_side_start import _edit

NAME = "part.gcode.3mf"
RECORD, BODY = "Metadata/slice_info.config", "Metadata/plate_1.gcode"


def _file(tmp_path: Path, sides: list[int], *, stated: str | None = None, listed: dict[int, str] | None = None) -> Path:
    """A plate printing from *sides*, with the size its settings state and
    the size its record lists for a side's nozzle, 0.4 unless given."""
    path = plate(tmp_path / NAME, [RED, BLACK][: len(sides)], sides=sides)
    if stated is not None:
        _edit(path, BODY, lambda text: text.replace("; nozzle_diameter = 0.4", f"; nozzle_diameter = {stated}"))
    for side, size in (listed or {}).items():
        _edit(path, RECORD, lambda text, side=side, size=size: re.sub(
            rf'(extruder_id="{side}" nozzle_diameter=)"[^"]*"', rf'\1"{size}"', text))
    return path


def _kilns_own(adapter: Any, tmp_path: Path, size: str = "0.4") -> Path:
    from tests._approval_bench import gcode as sliced

    bare = tmp_path / "part.gcode"
    bare.write_text(sliced() + f"; nozzle_diameter = {size}\n")
    return Path(adapter.wrap_gcode_as_3mf(str(bare)))


def _start(adapter: Any, path: Path) -> Any:
    return adapter.start_print(path.name, local_file_path=str(path), use_ams=True, ams_mapping=[0])


# ---------------------------------------------------------------------------
# A print from the left
# ---------------------------------------------------------------------------


def test_kilns_own_file_starts_beside_another_size_on_the_right(tmp_path):
    adapter = h2c(left=0.4, mounted=0.6)
    path = _kilns_own(adapter, tmp_path)
    check = check_nozzle_size(adapter, str(path), 1)
    assert (check.status, check.printer_mm) == ("match", 0.4), check
    assert "0.4 mm on the left" in check.sentence(NAME)
    result = _start(adapter, path)
    assert result.success, result.message
    assert len(starts(adapter)) == 1


@pytest.mark.parametrize("kilns", [True, False], ids=["kilns-file", "studio-file"])
def test_a_print_the_left_nozzle_does_not_fit_is_not_started(tmp_path, kilns):
    """The nozzle on the right is the size the file needs; the print does not come from there."""
    adapter = h2c(left=0.6, mounted=0.4)
    path = _kilns_own(adapter, tmp_path) if kilns else _file(tmp_path, [LEFT], stated="0.4,0.4")
    result = _start(adapter, path)
    assert not result.success and starts(adapter) == []
    assert "prints from the left nozzle and was sliced for a 0.4 mm one" in result.message
    assert "its left nozzle is 0.6 mm" in result.message
    verdict = print_gate.run_adapter_gate(adapter, path.name, {"local_file_path": str(path)})
    assert verdict["code"] == MISMATCH_CODE
    assert (verdict["nozzle_size"]["side"], verdict["nozzle_size"]["printer_mm"]) == ("left", 0.6)
    assert verdict["suggestions"][0] == "Slice the part again for a 0.6 mm nozzle, if that is the one fitted."


# ---------------------------------------------------------------------------
# A print from the right, or from both
# ---------------------------------------------------------------------------


def test_a_print_from_the_right_is_judged_against_what_the_right_side_has(tmp_path):
    path = _file(tmp_path, [RIGHT])
    # The right side's size is the one the printer's record gives for that side.
    assert check_nozzle_size(h2c(left=0.6, mounted=0.6), str(path), 1).status == "match"
    check = check_nozzle_size(h2c(left=0.4, mounted=0.6, rack={16: 0.2}), str(path), 1)
    assert check.refuses and (check.side, check.fitted_mm) == ("right", (0.2, 0.6))
    assert "says it has none of that size there, only 0.2 mm and 0.6 mm" in check.sentence(NAME)
    assert check.ways_on() == [
        "Put a 0.4 mm nozzle on the rack.",
        "Slice the part again for a nozzle size the right side has: 0.2 mm and 0.6 mm.",
    ]


def test_each_side_of_a_print_from_both_is_judged_on_its_own(tmp_path):
    path = _file(tmp_path, [LEFT, RIGHT], stated="0.4,0.6", listed={RIGHT: "0.6"})
    assert sizes_of_file(str(path), 1) == {LEFT: {0.4}, RIGHT: {0.6}}
    check = check_nozzle_size(h2c(left=0.4, mounted=0.6), str(path), 1)
    assert check.status == "match" and "0.4 mm on the left and 0.6 mm on the right" in check.sentence(NAME)
    assert check_nozzle_size(h2c(left=0.6, mounted=0.4), str(path), 1).side == "left"
    assert check_nozzle_size(h2c(left=0.4, mounted=0.4), str(path), 1).side == "right"


def test_a_plate_nobody_named_is_judged_too(tmp_path):
    path = _file(tmp_path, [LEFT])
    assert check_nozzle_size(h2c(left=0.6, mounted=0.4), str(path)).refuses


# ---------------------------------------------------------------------------
# Nothing is claimed for what nobody said
# ---------------------------------------------------------------------------


def _changed(change: Any) -> Any:
    said = report(left=0.6, mounted=0.4)
    change(said["device"]["nozzle"])
    return _adapter(said, model="bambu_h2c", serial="31B00A000000001")


@pytest.mark.parametrize("change", [
    lambda nozzle: nozzle.pop("info"),
    lambda nozzle: nozzle["info"].pop(1),
    lambda nozzle: nozzle.update(exist=nozzle["exist"] & ~2),
    lambda nozzle: nozzle["info"][1].update(stat=2),
    lambda nozzle: nozzle["info"][1].update(stat=1),
    lambda nozzle: nozzle["info"][1].update(diameter=0),
], ids=["no-list", "not-listed", "out", "faulty", "doubtful", "no-size"])
def test_a_left_nozzle_the_printer_does_not_vouch_for_never_blocks(tmp_path, change):
    adapter = _changed(change)
    path = _file(tmp_path, [LEFT])
    check = check_nozzle_size(adapter, str(path), 1)
    assert check.status == "unchecked" and check.why and not check.refuses
    assert _start(adapter, path).success


def test_a_right_side_the_printer_lists_nothing_for_is_not_compared(tmp_path):
    check = check_nozzle_size(h2c(mounted=None, rack={}), str(_file(tmp_path, [RIGHT])), 1)
    assert (check.status, check.why) == ("unchecked", "the printer reports no nozzle size for its right side")


@pytest.mark.parametrize("sides, stated, listed", [
    ([LEFT], "0.6", {}), ([RIGHT], "0.4,0.6", {}), ([LEFT], None, {LEFT: "0.6"}),
], ids=["settings-left", "settings-right", "record-left"])
def test_a_file_that_says_two_sizes_for_one_side_is_not_compared(tmp_path, sides, stated, listed):
    path = _file(tmp_path, sides, stated=stated, listed=listed)
    assert sizes_of_file(str(path), 1) == {}
    assert check_nozzle_size(h2c(left=0.6), str(path), 1).status == "unchecked"


# ---------------------------------------------------------------------------
# The other doors
# ---------------------------------------------------------------------------


def test_the_preflight_says_which_side(tmp_path):
    from kiln.server import preflight_check

    path = _file(tmp_path, [LEFT])
    with patch("kiln.server._get_adapter", return_value=h2c(left=0.6, mounted=0.4)):
        rows = {row["name"]: row for row in preflight_check(file_path=str(path))["checks"]}
    assert rows["nozzle_size"]["passed"] is False
    assert "its left nozzle is 0.6 mm" in rows["nozzle_size"]["message"]


def test_kiln_slices_for_the_nozzle_its_files_print_from(monkeypatch):
    import kiln._pro_nozzle_bridge as bridge
    import kiln.assumed_nozzle as assumed
    from kiln import printer_nozzle_reading as reading

    adapter = h2c(left=0.4, mounted=0.6)
    monkeypatch.setattr(assumed, "_setting_memo", {})
    monkeypatch.setattr(bridge, "consult_recorded_nozzle", lambda _name: {"diameter_mm": None, "answered": True})
    monkeypatch.setattr(reading, "resolve_machine", lambda _name: (adapter, "h2c", "name"))
    answer = assumed.assumed_nozzle("h2c")
    assert (answer.diameter_mm, answer.source) == (0.4, "printer_setting")


# ---------------------------------------------------------------------------
# One nozzle fixed on each side
# ---------------------------------------------------------------------------

PAIR = [("bambu_h2d", "09400A000000001"), ("bambu_h2d_pro", "23900A000000001"), ("bambu_x2d", "20P00A000000001")]


def _pair(model: str, serial: str, left: float | None, right: float | None) -> Any:
    """That printer, with the right nozzle the one in use."""
    return _adapter(report(left=left, mounted=right, rack={}, box="10002E03"), model=model, serial=serial)


@pytest.mark.parametrize("model, serial", PAIR)
def test_a_print_is_judged_by_the_nozzle_it_prints_from_and_not_the_one_in_use(tmp_path, model, serial):
    fits_left, fits_right = _pair(model, serial, 0.4, 0.6), _pair(model, serial, 0.6, 0.4)
    assert fits_left.read_nozzle_setting().by_side == {LEFT: (0.4,), RIGHT: (0.6,)}
    left = _file(tmp_path, [LEFT])
    assert check_nozzle_size(fits_left, str(left), 1).status == "match" and _start(fits_left, left).success
    refused = _start(fits_right, left)
    assert not refused.success and starts(fits_right) == []
    assert "prints from the left nozzle and was sliced for a 0.4 mm one" in refused.message
    assert "its left nozzle is 0.6 mm" in refused.message
    right = _file(tmp_path, [RIGHT])
    assert check_nozzle_size(fits_right, str(right), 1).status == "match" and _start(fits_right, right).success


@pytest.mark.parametrize("model, serial", PAIR)
def test_a_print_the_right_nozzle_does_not_fit_is_not_started(tmp_path, model, serial):
    adapter, path = _pair(model, serial, 0.4, 0.6), _file(tmp_path, [RIGHT])
    result = _start(adapter, path)
    assert not result.success and starts(adapter) == []
    check = check_nozzle_size(adapter, str(path), 1)
    assert check.refuses and (check.side, check.printer_mm, check.fitted_mm) == ("right", 0.6, (0.6,))
    assert check.sentence(NAME) == (
        f"{NAME} prints from the right nozzle and was sliced for a 0.4 mm one, and this printer's own setting says its "
        "right nozzle is 0.6 mm. One of the two is wrong, and Kiln does not start a print while they disagree: plastic "
        "laid out for one nozzle size comes out the wrong width through another. If the right nozzle is 0.6 mm, slice "
        "the part again for 0.6 mm; if it is 0.4 mm, correct the nozzle setting on the printer."
    )
    assert check.ways_on() == [
        "Slice the part again for a 0.6 mm nozzle, if that is the one fitted.",
        "Correct the nozzle setting on the printer, if a 0.4 mm nozzle is the one fitted.",
    ]


@pytest.mark.parametrize("model, serial", PAIR)
@pytest.mark.parametrize("left, right, status", [
    (0.4, 0.4, "match"), (0.4, 0.6, "unchecked"), (0.6, 0.4, "unchecked"), (0.6, 0.6, "differs"), (0.6, 0.8, "differs"),
    (0.6, None, "unchecked"), (0.4, None, "unchecked"),
])
def test_a_file_that_names_no_side_is_refused_only_when_neither_nozzle_fits(tmp_path, model, serial, left, right, status):
    path = plate(tmp_path / NAME, [RED])
    assert sizes_of_file(str(path), 1) == {}
    adapter = _pair(model, serial, left, right)
    check = check_nozzle_size(adapter, str(path), 1)
    assert (check.status, check.refuses) == (status, status == "differs"), check
    assert _start(adapter, path).success is (status != "differs")


@pytest.mark.parametrize("model, serial", PAIR)
def test_a_right_nozzle_the_printer_gives_no_size_for_never_blocks(tmp_path, model, serial):
    adapter, path = _pair(model, serial, 0.6, None), _file(tmp_path, [RIGHT])
    check = check_nozzle_size(adapter, str(path), 1)
    assert (check.status, check.why) == ("unchecked", "the printer reports no nozzle size for its right side")
    assert _start(adapter, path).success


@pytest.mark.parametrize("model, serial", PAIR)
def test_kiln_slices_for_the_left_of_two_fixed_nozzles(monkeypatch, model, serial):
    import kiln._pro_nozzle_bridge as bridge
    import kiln.assumed_nozzle as assumed
    from kiln import printer_nozzle_reading as reading

    adapter = _pair(model, serial, 0.4, 0.6)
    monkeypatch.setattr(assumed, "_setting_memo", {})
    monkeypatch.setattr(bridge, "consult_recorded_nozzle", lambda _name: {"diameter_mm": None, "answered": True})
    monkeypatch.setattr(reading, "resolve_machine", lambda _name: (adapter, model, "name"))
    answer = assumed.assumed_nozzle(model)
    assert (answer.diameter_mm, answer.source) == (0.4, "printer_setting")


@pytest.mark.parametrize("model, serial", PAIR)
def test_a_printer_that_lists_no_nozzle_by_side_is_judged_by_the_one_it_names(tmp_path, model, serial):
    said = report(left=0.4, mounted=0.6, rack={}, box="10002E03")
    del said["device"]
    adapter = _adapter(said, model=model, serial=serial)
    assert (adapter.read_nozzle_setting().diameter_mm, adapter.read_nozzle_setting().by_side) == (0.6, None)
    check = check_nozzle_size(adapter, str(_file(tmp_path, [RIGHT])), 1)
    assert (check.status, check.file_mm, check.printer_mm) == ("differs", 0.4, 0.6)


@pytest.mark.parametrize("model, serial", [("bambu_x1c", "00M00A000000001")])
def test_another_printer_is_judged_by_the_nozzle_it_names(tmp_path, model, serial):
    adapter = _adapter(copy.deepcopy(report(left=0.4, mounted=0.6)), model=model, serial=serial)
    path = _file(tmp_path, [LEFT])
    setting = adapter.read_nozzle_setting()
    assert (setting.material, setting.diameter_mm, setting.by_side) == ("HS01-0.6", 0.6, None)
    check = check_nozzle_size(adapter, str(path), 1)
    assert type(check).__name__ == "NozzleSizeCheck" and (check.status, check.printer_mm) == ("differs", 0.6)
    assert check.to_dict() == {
        "status": "differs", "file_mm": 0.4, "printer_mm": 0.6, "held_by": "machine", "why": None,
    }
    assert check.sentence(NAME) == (
        f"{NAME} was sliced for a 0.4 mm nozzle, and this printer's own setting says a 0.6 mm nozzle is fitted. "
        "One of the two is wrong, and Kiln does not start a print while they disagree: plastic laid out for one "
        "nozzle size comes out the wrong width through another. If a 0.6 mm nozzle is fitted, slice the part again "
        "for 0.6 mm; if a 0.4 mm one is, correct the nozzle setting on the printer."
    )
    verdict = print_gate.run_adapter_gate(adapter, path.name, {"local_file_path": str(path)})
    assert verdict["suggestions"] == [
        "Slice the part again for a 0.6 mm nozzle, if that is the one fitted.",
        "Correct the nozzle setting on the printer, if a 0.4 mm nozzle is the one fitted.",
    ]
