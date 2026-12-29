"""A printer that feeds one filament is not handed a file that changes
filament.

A slice for a printer the door read as feeding one filament keeps one
filament and says so, whichever slicer makes it; a slice with no printer read keeps the file's
filaments and says what kind of printer it needs.  A start of a file that
prints with two or more filaments is held on a printer Kiln has not seen a
filament changer on, until the person says the printer has one.

The start checks read hand-written G-code and need no slicer.  What a
slicer is handed is read with a stand-in for it.  The slice checks read what
a real slicer wrote and skip where none is installed.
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
    (none_status("test printer:no_multi_material_path"), True),
    (unknown_status("test printer:probe_failed", "not read"), None),
])
def test_the_tool_doors_reading_of_the_printer(status, expected) -> None:
    from kiln.plugins.slicer_tools import _one_feed_reader

    assert _one_feed_reader(_Printer(status), None)() is expected


def test_a_count_the_owner_gave_outranks_a_changer_kiln_cannot_see(monkeypatch) -> None:
    """A printer Kiln sees no filament changer on, whose owner said it
    prints several filaments by itself, is not read as holding one spool."""
    from kiln import printer_feeds as feeds_mod
    from kiln.plugins.slicer_tools import _one_feed_reader

    printer = _Printer(none_status("test printer:reported"))
    printer._kiln_registered_name = "the-voron"
    monkeypatch.setattr(feeds_mod, "_owner_feeds", lambda machine: 4 if machine == "the-voron" else None)
    assert _one_feed_reader(printer, None)() is False
    monkeypatch.setattr(feeds_mod, "_owner_feeds", lambda machine: 1)
    assert _one_feed_reader(printer, None)() is True
    monkeypatch.setattr(feeds_mod, "_owner_feeds", lambda machine: None)
    assert _one_feed_reader(printer, None)() is True


def test_a_connection_that_cannot_show_a_changer_goes_by_the_count_a_start_goes_by(tmp_path: Path, monkeypatch) -> None:
    """OctoPrint, USB, Duet and Elegoo show Kiln no filament changer.  A slice
    for one holds one filament exactly where the start check would hold a
    file of two, the owner's number first."""
    from kiln import printer_feeds as feeds_mod
    from kiln.plugins.slicer_tools import _one_feed_reader

    printer = _Printer(none_status("test printer:no_multi_material_path"))
    monkeypatch.setattr(print_gate, "_resolve_printer_model", lambda _printer: "prusa_mk4")
    two = _file(tmp_path, TWO_FILAMENTS)
    for told, one in ((None, True), (1, True), (2, False), (5, False)):
        monkeypatch.setattr(feeds_mod, "_owner_feeds", lambda _machine, told=told: told)
        assert _one_feed_reader(printer, None, "prusa_mk4")() is one, told
        assert (_held(printer, two) is not None) is one, told
    monkeypatch.setattr(feeds_mod, "_owner_feeds", lambda _machine: None)
    assert _one_feed_reader(printer, None, "bambu_x1c")() is None, "a slice for another printer keeps its colors"


def test_every_tool_door_hands_the_slice_that_reading() -> None:
    import inspect

    from kiln.plugins import slicer_tools

    assert 'setdefault("one_feed", _one_feed_reader(' in inspect.getsource(slicer_tools._placed_slice)


# ---------------------------------------------------------------------------
# What a slicer that keeps every filament is handed, with a stand-in for it
# ---------------------------------------------------------------------------

_PRINTS_WITH_TWO = "T0\nG1 X1 Y1 E1\nT1\nG1 X2 Y2 E1\n"
#: A file with one tool line, and one with none: each prints with one filament.
_PRINTS_WITH_ONE = ("T0\nG1 X1 Y1 E1\n", "G1 X1 Y1 E1\n")


def _handed(tmp_path: Path, monkeypatch, slicer_name: str, body: str, **kwargs):
    """Slice the two-filament file with a stand-in for the slicer called
    *slicer_name* that writes *body*: what it was handed, and the result."""
    pytest.importorskip("trimesh")
    from kiln import slicer as sl
    from kiln.slicer_profiles import resolve_slicer_profile
    from tests import _stated_files as files
    from tests.test_slicer_multi_nozzle import _slicer_that_writes

    seen: dict = {}
    info = sl.SlicerInfo(path=f"/fake/{slicer_name}", name=slicer_name, version=f"{slicer_name}-2.3.2:")
    monkeypatch.setattr(sl, "find_slicer", lambda path=None: info)
    monkeypatch.setattr(sl, "_run_slicer_with_startup_retry", _slicer_that_writes("; stand-in\n", seen, body=body))
    result = sl.slice_file(
        str(files.compose(tmp_path)), output_dir=str(tmp_path / "out"), profile=resolve_slicer_profile("prusa_mk4"), **kwargs,
    )
    assert result.success, result.message
    return seen, result


@pytest.mark.parametrize("slicer_name", ["orcaslicer", "bambustudio"])
@pytest.mark.parametrize("body", _PRINTS_WITH_ONE, ids=["one tool line", "no tool line"])
def test_a_slicer_that_keeps_every_filament_is_handed_one_for_a_one_feed_printer(
    tmp_path: Path, monkeypatch, slicer_name: str, body: str,
) -> None:
    seen, result = _handed(tmp_path, monkeypatch, slicer_name, body, one_feed=True)
    assert len(seen["filaments"]) == 1, "the slicer was handed a filament for each color"
    assert result.message.startswith("Sliced in ONE color: this file has 2 colors")
    assert "This printer holds one spool, so Kiln sliced it for one filament." in result.message
    for opposite in ("needs a printer that changes filament", "cannot print it as sliced", "to keep the colors"):
        assert opposite not in result.message


@pytest.mark.parametrize("slicer_name", ["orcaslicer", "bambustudio"])
def test_the_same_slicer_is_handed_every_filament_when_no_printer_was_read(
    tmp_path: Path, monkeypatch, slicer_name: str,
) -> None:
    seen, result = _handed(tmp_path, monkeypatch, slicer_name, _PRINTS_WITH_TWO)
    assert len(seen["filaments"]) == 2
    assert "needs a printer that changes filament" in result.message
    assert "ONE color" not in result.message


def test_a_file_that_still_changes_filament_is_said_as_one_the_printer_cannot_print(tmp_path: Path, monkeypatch) -> None:
    """The sliced file is read, not the request: one that changes filament
    is never called a print in one color."""
    seen, result = _handed(tmp_path, monkeypatch, "orcaslicer", _PRINTS_WITH_TWO, one_feed=True)
    assert len(seen["filaments"]) == 1
    assert "A printer that holds one spool cannot print it as sliced." in result.message
    assert "ONE color" not in result.message and result.multicolor_flattened is None


@pytest.mark.parametrize("painted", [False, True], ids=["parts on two filaments", "paint in a second filament"])
def test_a_plate_stated_in_one_filament_names_no_other_and_keeps_every_part(tmp_path: Path, painted: bool) -> None:
    import zipfile

    pytest.importorskip("trimesh")
    from kiln.multicolor_3mf import one_object_copy
    from tests import _stated_files as files

    source = files.compose(tmp_path)
    if painted:
        source = files.rewrite(
            source, tmp_path / "painted.3mf",
            lambda raw: re.sub(rb"<triangle ([^/]*)/>", rb'<triangle \1 paint_color="8"/>', raw, count=4),
        )
    out = tmp_path / "one.3mf"
    assert one_object_copy(str(source), str(out), as_kiln_plate=True, marks=True, one_filament=True)
    with zipfile.ZipFile(out) as zf:
        settings = zf.read("Metadata/model_settings.config").decode()
        model = zf.read("3D/3dmodel.model").decode()
    assert set(re.findall(r'key="extruder"\s+value="(\d+)"', settings)) == {"1"}
    assert settings.count("<part ") == 2 and "paint_color" not in model
    # The same plate with its filaments kept states both, and the paint.
    kept = tmp_path / "kept.3mf"
    assert one_object_copy(str(source), str(kept), as_kiln_plate=True, marks=True)
    with zipfile.ZipFile(kept) as zf:
        assert set(re.findall(r'key="extruder"\s+value="(\d+)"', zf.read("Metadata/model_settings.config").decode())) == {"1", "2"}
        assert ("paint_color" in zf.read("3D/3dmodel.model").decode()) is painted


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
def test_a_painted_file_is_sliced_in_one_filament_for_a_one_feed_printer(tmp_path: Path) -> None:
    """A cube with its top painted in a second filament, and no part on one."""
    from kiln.slicer import slice_file
    from kiln.slicer_profiles import resolve_slicer_profile
    from tests import _stated_files as files
    from tests.test_a_partly_painted_part_keeps_its_colors import _TOP, _painted

    out = tmp_path / "out"
    out.mkdir()
    result = slice_file(
        _painted(tmp_path / "logo.3mf", dict.fromkeys(_TOP, 2)), output_dir=str(out),
        profile=resolve_slicer_profile("prusa_mk4"), one_feed=True,
    )
    assert result.success, result.message
    text = Path(result.output_path).read_text(encoding="utf-8", errors="replace")
    assert files.gcode_tools_that_print(text) <= {0} and not re.search(r"^T1\b", text, re.M)
    assert "ONE color" in result.message and "cannot print it as sliced" not in result.message


@needs_both
def test_a_slice_with_no_printer_read_keeps_the_filaments_and_says_what_it_needs(tmp_path: Path) -> None:
    result, tools, _text = _sliced(tmp_path)
    assert tools == {0, 1}
    assert "needs a printer that changes filament" in result.message
