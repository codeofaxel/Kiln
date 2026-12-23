"""A printer that feeds one filament is not handed a file that changes
filament.

A slice for a printer the door read as feeding one filament keeps one
filament and says so; a slice with no printer read keeps the file's
filaments and says what kind of printer it needs.  A start of a file that
prints with two or more filaments is held on a printer Kiln has not seen a
filament changer on, until the person says the printer has one.

The start checks read hand-written G-code and need no slicer.  The slice
checks read what a real slicer wrote and skip where none is installed.
"""

from __future__ import annotations

import contextvars
import os
import re
import shutil
from pathlib import Path

import pytest

from kiln.multi_material import KIND_AMS, MultiMaterialStatus, none_status, unknown_status
from kiln.printers import print_gate

TWO_FILAMENTS = "\n".join([
    "G90", "M83", "T0", "G1 Z0.2 F600", "G1 X10 Y10 F3000", "G1 X20 Y10 E0.5",
    "T1", "G1 X20 Y20 E0.5", "T0", "G1 X10 Y20 E0.5", "",
])
ONE_FILAMENT = "\n".join([
    "G90", "M83", "T0", "G1 Z0.2 F600", "G1 X10 Y10 F3000", "G1 X20 Y10 E0.5", "T1", "T0", "G1 X10 Y20 E0.5", "",
])


class _Printer:
    name = "test printer"

    def __init__(self, status: MultiMaterialStatus) -> None:
        self._status = status

    def get_multi_material_status(self) -> MultiMaterialStatus:
        return self._status


def _file(tmp_path: Path, text: str) -> str:
    path = tmp_path / "part.gcode"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _held(printer: _Printer, path: str) -> dict | None:
    return contextvars.copy_context().run(print_gate._no_changer_verdict, printer, path, Path(path).name)


@pytest.mark.parametrize("status, changer", [
    (none_status("test printer:reported"), "Kiln sees no filament changer on it"),
    (
        none_status("test printer:no_multi_material_path"),
        "Kiln does not read a filament changer on this kind of printer connection",
    ),
    (
        unknown_status("test printer:probe_failed", "not read"),
        "Kiln could not read whether it has a filament changer",
    ),
])
def test_a_file_that_changes_filament_is_held_where_no_changer_is_seen(tmp_path: Path, status, changer) -> None:
    held = _held(_Printer(status), _file(tmp_path, TWO_FILAMENTS))
    assert held is not None and held["blocked"] is True
    assert held["code"] == print_gate.FILAMENT_CHANGER_CODE
    assert held["filaments"] == 2
    # What was and was not read is said as such: a connection Kiln never
    # asks about a changer is not reported as having none.
    assert held["reason"].startswith("part.gcode uses 2 filaments, ")
    assert changer in held["reason"]
    assert "`set_nozzle_state`" in held["reason"] and "`feeds`" in held["reason"]
    assert "`use_ams`" in held["reason"]


def test_a_printer_with_a_changer_is_not_held(tmp_path: Path) -> None:
    seen = MultiMaterialStatus(kind=KIND_AMS, driven_by_kiln=True, source="test", num_slots=4)
    assert _held(_Printer(seen), _file(tmp_path, TWO_FILAMENTS)) is None


class _TwoNozzlePrinter(_Printer):
    """A printer whose record states two nozzles, with no filament unit."""

    model = "bambu_x2d"


def test_a_printer_with_two_nozzles_is_not_held_and_is_not_read_as_one_feed(tmp_path: Path, monkeypatch) -> None:
    from kiln.plugins.slicer_tools import _one_feed_reader

    monkeypatch.setattr(print_gate, "_resolve_printer_model", lambda adapter: getattr(adapter, "model", None))
    printer = _TwoNozzlePrinter(none_status("test printer:reported"))
    assert _held(printer, _file(tmp_path, TWO_FILAMENTS)) is None
    assert _one_feed_reader(printer, None)() is False
    # The same reading with one nozzle on record is still a one-feed printer.
    one = _Printer(none_status("test printer:reported"))
    assert _held(one, _file(tmp_path, TWO_FILAMENTS)) is not None


def test_a_nozzle_record_in_hand_outranks_the_bundled_count(monkeypatch) -> None:
    from kiln import slicer_profiles

    monkeypatch.setattr(slicer_profiles, "printer_nozzles", lambda printer_id, **_: None)
    monkeypatch.setattr(slicer_profiles, "_nozzle_block", lambda profile_id: None)
    # No record in hand: the bundled row's count answers.
    assert slicer_profiles.prints_with_several_nozzles("bambu_x2d") is True
    assert slicer_profiles.prints_with_several_nozzles("bambu_p1s") is False
    # A record in hand that slices one nozzle answers instead.
    monkeypatch.setattr(slicer_profiles, "_nozzle_block", lambda profile_id: {"kind": "fixed_pair", "sliced_as": 1})
    assert slicer_profiles.prints_with_several_nozzles("bambu_x2d") is False


def test_a_file_that_prints_with_one_filament_is_not_held(tmp_path: Path) -> None:
    # A tool named and never printed with is not a filament the file uses.
    assert _held(_Printer(none_status("test printer:reported")), _file(tmp_path, ONE_FILAMENT)) is None


def test_the_persons_word_that_the_printer_has_a_changer_is_one_start(tmp_path: Path) -> None:
    printer = _Printer(none_status("test printer:no_multi_material_path"))
    path = _file(tmp_path, TWO_FILAMENTS)

    def said(feed: object) -> list[dict | None]:
        print_gate.answer_one_color(feed)
        return [print_gate._no_changer_verdict(printer, path, "part.gcode") for _ in range(2)]

    first, second = contextvars.copy_context().run(said, True)
    assert first is None and second is not None, "an answer is used up by the start it answers"
    for feed in ("auto", False):
        assert contextvars.copy_context().run(said, feed)[0] is not None


def test_the_start_step_asks(tmp_path: Path) -> None:
    """The hold is reached from the one step every start passes through."""
    import inspect

    assert "_no_changer_verdict(" in inspect.getsource(print_gate.run_adapter_gate)


@pytest.mark.parametrize("status, expected", [
    (none_status("test printer:reported"), True),
    (MultiMaterialStatus(kind=KIND_AMS, driven_by_kiln=True, source="test", num_slots=4), False),
    (none_status("test printer:no_multi_material_path"), None),
    (unknown_status("test printer:probe_failed", "not read"), None),
])
def test_the_tool_doors_reading_of_the_printer(status, expected) -> None:
    from kiln.plugins.slicer_tools import _one_feed_reader

    assert _one_feed_reader(_Printer(status), None)() is expected


def test_every_tool_door_hands_the_slice_that_reading() -> None:
    import inspect

    from kiln.plugins import slicer_tools

    assert 'setdefault("one_feed", _one_feed_reader(' in inspect.getsource(slicer_tools._placed_slice)


# ---------------------------------------------------------------------------
# The slice
# ---------------------------------------------------------------------------


def _find(names: tuple[str, ...], mac: str) -> str | None:
    for name in names:
        found = shutil.which(name)
        if found:
            return found
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


ORCA = _find(("orca-slicer", "OrcaSlicer", "orcaslicer"), "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer")
PRUSA = _find(("prusa-slicer", "PrusaSlicer", "prusaslicer"), "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer")
needs_both = pytest.mark.skipif(
    not (ORCA and PRUSA), reason="needs PrusaSlicer and OrcaSlicer installed: this reads what each wrote",
)


def _sliced(tmp_path: Path, **kwargs):
    pytest.importorskip("trimesh")
    from kiln.slicer import slice_file
    from kiln.slicer_profiles import resolve_slicer_profile
    from tests import _stated_files as files

    source = files.compose(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    result = slice_file(str(source), output_dir=str(out), profile=resolve_slicer_profile("prusa_mk4"), **kwargs)
    assert result.success, result.message
    text = Path(result.output_path).read_text(encoding="utf-8", errors="replace")
    return result, files.gcode_tools_that_print(text), text


@needs_both
def test_a_slice_for_a_one_feed_printer_keeps_one_filament_and_says_so(tmp_path: Path) -> None:
    result, tools, text = _sliced(tmp_path, one_feed=True)
    assert tools <= {0}, "the file changes filament on a printer that feeds one"
    assert not re.search(r"^T1\b", text, re.M)
    assert result.multicolor_flattened is not None
    assert "ONE color" in result.message
    assert "to keep the colors" not in result.message


@needs_both
def test_a_reading_is_made_only_for_a_file_of_several_filaments(tmp_path: Path) -> None:
    asked: list[int] = []

    def one_feed() -> bool:
        asked.append(1)
        return True

    _result, tools, _text = _sliced(tmp_path, one_feed=one_feed)
    assert asked == [1] and tools <= {0}


@needs_both
def test_a_slice_with_no_printer_read_keeps_the_filaments_and_says_what_it_needs(tmp_path: Path) -> None:
    result, tools, _text = _sliced(tmp_path)
    assert tools == {0, 1}
    assert "needs a printer that changes filament" in result.message
