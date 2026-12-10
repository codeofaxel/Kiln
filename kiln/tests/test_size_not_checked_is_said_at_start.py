"""A print whose size Kiln could not check says so where it starts, and arcs are measured.

The size check reads where a file's moves lay plastic and holds the part to
the printer's bed.  A start whose file it could not read (a binary G-code file
that does not unpack, moves it cannot follow) used to start in silence; it now
says the size was not checked, in the words pre-flight uses.  Arcs (``G2`` /
``G3``) are measured from their center and radius, and a move written indented,
in lower case or with a line number is read like any other; an arc that cannot
be measured exactly makes the size "not checked", never "fits".

Through the real start step, on the synthetic 220 mm test bed.
"""

from __future__ import annotations

import pytest

from kiln.printers import print_gate as pg
from kiln.printers.base import PrinterAdapter, PrintResult

HEADER = "G28\nG90\nM83\nG1 X20 Y20 Z0.2 F3000\nG1 X60 Y20 E1.0\n"


class _Printer(PrinterAdapter):
    """A printer on the synthetic 220 mm bed, started from a file here."""

    printer_id = "kilntest_open"

    def __init__(self) -> None:
        self.started: list[str] = []

    def _start_print_impl(self, file_name: str, **kwargs) -> PrintResult:
        self.started.append(file_name)
        return PrintResult(success=True, message="Started printing.")


_Printer.__abstractmethods__ = frozenset()


@pytest.fixture(autouse=True)
def _clear_overrides():
    pg._oversize_grants.clear()
    yield
    pg._oversize_grants.clear()


def _start(tmp_path, text: str, name: str = "part.gcode") -> tuple[_Printer, PrintResult]:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    printer = _Printer()
    return printer, printer.start_print(str(path))


def test_a_binary_file_that_does_not_unpack_starts_saying_its_size_was_not_checked(tmp_path):
    from kiln.printers.bed_fit import BINARY_GCODE_UNREAD

    path = tmp_path / "part.bgcode"
    path.write_bytes(b"GCDE\x01\x00\x00\x00" + b"\xff" * 64)
    printer = _Printer()
    result = printer.start_print(str(path))
    assert result.success, result.message
    assert BINARY_GCODE_UNREAD in result.message


def test_an_arc_that_bulges_past_the_bed_is_refused(tmp_path):
    # From (60, 190) to (160, 190) clockwise around (110, 190): over the top, to y = 240.
    printer, result = _start(tmp_path, HEADER + "G1 X60 Y190 F3000\nG2 X160 Y190 I50 J0 E5.0\n")
    assert result.success is False and printer.started == []


def test_an_arc_that_ends_past_the_bed_is_refused(tmp_path):
    printer, result = _start(tmp_path, HEADER + "G1 X100 Y100 F3000\nG3 X300 Y100 I100 J0 E5.0\n")
    assert result.success is False and printer.started == []


def test_an_arc_given_by_its_radius_is_measured(tmp_path):
    # Counter-clockwise from (60, 190) to (160, 190), radius 50: under the chord, to y = 140 -- fits.
    printer, result = _start(tmp_path, HEADER + "G1 X60 Y190 F3000\nG3 X160 Y190 R50 E5.0\n")
    assert result.success, result.message
    # Clockwise, the same radius: over the chord, to y = 240 -- does not fit.
    printer, result = _start(tmp_path, HEADER + "G1 X60 Y190 F3000\nG2 X160 Y190 R50 E5.0\n")
    assert result.success is False and printer.started == []


@pytest.mark.parametrize("arc", ["G2 X200 Y110 R100 E5.0", "G3 X200 Y110 R100 E5.0"])
def test_a_radius_arc_goes_the_short_way_round(tmp_path, arc):
    """From (100, 110) to (200, 110), radius 100: the short way round stays
    within 14 mm of the line, on the bed; the long way would swing out to
    x = 250, past the 220 mm bed."""
    printer, result = _start(tmp_path, HEADER + "G1 X100 Y110 F3000\n" + arc + "\n")
    assert result.success, result.message


def test_a_negative_radius_arc_goes_the_long_way_round(tmp_path):
    printer, result = _start(tmp_path, HEADER + "G1 X100 Y110 F3000\nG3 X200 Y110 R-100 E5.0\n")
    assert result.success is False and printer.started == []


@pytest.mark.parametrize("line", ["   G1 X300 Y50 E1.0", "g1 x300 y50 e1.0", "N7 G1 X300 Y50 E1.0", "\tG01 X300 Y50 E1.0"])
def test_a_move_written_another_way_is_still_measured(tmp_path, line):
    printer, result = _start(tmp_path, HEADER + line + "\n")
    assert result.success is False and printer.started == []


@pytest.mark.parametrize("arc", [
    # Straight after homing: where the arc starts is the machine's, not the file's.
    "G28\nG90\nM83\nG2 X100 Y100 I10 J0 E1.0\nG1 X60 Y60 E1.0\n",
    # In another plane than the bed's.
    HEADER + "G18\nG2 X100 Z5 I10 K0 E1.0\nG17\n",
])
def test_an_arc_that_cannot_be_measured_exactly_starts_saying_its_size_was_not_checked(tmp_path, arc):
    from kiln.printers.bed_fit import MOVES_UNREAD

    printer, result = _start(tmp_path, arc)
    assert result.success, result.message
    assert MOVES_UNREAD in result.message


@pytest.mark.parametrize("text", [
    # An arc Kiln cannot place, then a straight move past the 220 mm bed.
    "G28\nG90\nM83\nG2 X100 Y100 I10 J0 E1.0\nG1 X300 Y50 E1.0\n",
    # A move past the bed in millimeters, then moves in inches.
    HEADER + "G1 X300 Y50 E1.0\nG20\nG1 X1 Y1 E0.5\n",
])
def test_a_move_kiln_cannot_measure_never_hides_one_past_the_bed(tmp_path, text):
    """A file with a move the size check cannot measure is still refused for
    a move it can measure past the bed's edge: "not checked" is said only
    when everything that was measured is on the bed."""
    printer, result = _start(tmp_path, text)
    assert result.success is False and printer.started == []


def test_the_size_reader_marks_a_file_it_could_not_read_whole(tmp_path):
    """Readers that need every move (where objects sit on the plate) get no
    size for such a file; the size check gets what was measured, marked."""
    from kiln.printers.bed_fit import compute_gcode_bbox

    path = tmp_path / "part.gcode"
    path.write_text("G28\nG90\nM83\nG2 X100 Y100 I10 J0 E1.0\nG1 X150 Y50 E1.0\n", encoding="utf-8")
    assert compute_gcode_bbox(str(path)) is None
    measured = compute_gcode_bbox(str(path), partial=True)
    assert measured is not None and measured["unread"] is True and measured["x_max"] == 150.0


def test_moves_in_inches_start_saying_the_size_was_not_checked(tmp_path):
    """Eleven inches is 279 mm, past the 220 mm bed; read as millimeters it
    would have been 11 mm and "fit"."""
    from kiln.printers.bed_fit import MOVES_UNREAD

    printer, result = _start(tmp_path, "G28\nG20\nG90\nM83\nG1 X1 Y1 Z0.01 F100\nG1 X12 Y12 E0.5\n")
    assert result.success, result.message
    assert MOVES_UNREAD in result.message


def test_a_relative_arc_after_a_known_position_is_measured(tmp_path):
    # Relative from (60, 20): the arc is known exactly and goes past the bed's edge.
    printer, result = _start(tmp_path, HEADER + "G91\nG3 X200 Y0 I100 J0 E1.0\nG90\n")
    assert result.success is False and printer.started == []


def test_a_file_that_fits_starts_with_nothing_more_said(tmp_path):
    printer, result = _start(tmp_path, HEADER + "G1 X60 Y60 F3000\nG2 X100 Y60 I20 J0 E2.0\n")
    assert result.success and "not checked" not in result.message
