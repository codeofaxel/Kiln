"""The first print in several colors on a model Kiln has not seen change color
starts only with someone there.

Such a file is sliced by Kiln for a printer whose record says its color
changes are untried, and its slice record keeps that.  A start nobody asked
for in the call making it (the queue, a standing window, always allow) waits
until that printer has finished one.  A person's own start, a print in one
color and a file Kiln did not slice that way start as before.
"""

from __future__ import annotations

import shutil

import pytest

from kiln import monitor_twin, print_consent, print_lineage, print_signoff
from kiln.registry import stable_machine_fingerprint
from kiln.several_filaments import ATTENDED_CODE

from .test_maker_slicer import _studio
from .test_swap_stops_start_with_a_person import NOBODY, _isolated, _registered, db  # noqa: F401
from .test_whole_file_of_several_filaments import _HELD_START, _SEVERAL_ONLY, _slice

_COLORS = (
    "; filament_colour = #FFFFFF;#111111\n; filament_type = PLA;PLA\n"
    "G28\nM83\nT0\n;LAYER_CHANGE\n;Z:0.2\nG1 Z0.2\nG1 X10 Y10 E5\nT1\nG1 X20 Y20 E5\n"
    "; filament used [mm] = 5.0, 5.0\n; filament used [g] = 1.0, 1.0\n"
)


@pytest.fixture
def plate(tmp_path, monkeypatch):
    """A sliced file in two colors Kiln has on record, found the way a start finds it."""
    path = tmp_path / "two.gcode"
    path.write_text(_COLORS, encoding="utf-8")
    model = tmp_path / "two.stl"
    model.write_text("solid two\nendsolid two\n", encoding="utf-8")
    assert print_lineage.record_slice(str(model), str(path))
    monkeypatch.setattr(monitor_twin, "sliced_entry_for", lambda name: {"output": str(path)})
    return path


def _start(printer, source, **kwargs):
    print_signoff.grant("scheduler", "two.gcode", "p1s", source=source, **kwargs)
    return printer.start_print("two.gcode")


def _finished(db, printer) -> None:  # noqa: F811 -- the fixture's database
    """A print in two colors Kiln started on this printer, seen to finish."""
    db.open_pending_outcome("start:p1s:1", "p1s", "x.gcode", "PLA", {
        "machine_fingerprint": stable_machine_fingerprint(printer),
    })
    assert db.set_outcome_material("start:p1s:1", {
        "material_grams": 2.0, "material_basis": "slicer", "material_label": "PLA",
        "material_grams_by_extruder": [1.0, 1.0],
    })
    db._conn.execute("UPDATE print_outcomes SET outcome = 'success', determined_by = 'observed'")
    db._conn.commit()


@pytest.mark.parametrize("source", NOBODY)
def test_with_nobody_there_it_waits(plate, source):
    assert print_lineage.note_untried_changes(str(plate))
    printer = _registered("p1s", "SERIAL-P")
    result = _start(printer, source)
    assert printer.sent == [] and result.refused_before_send is True and result.code == ATTENDED_CODE
    assert result.message.endswith(
        "p1s hasn't finished one of those through Kiln yet, so Kiln did not start it without you. "
        "Start it yourself when you are at the printer, and watch its first color change."
    )


def test_a_stored_yes_given_again_is_nobody_asking(plate):
    print_lineage.note_untried_changes(str(plate))
    printer = _registered("p1s", "SERIAL-P")
    assert _start(printer, print_consent.SOURCE_ELICITED, from_record=True).code == ATTENDED_CODE


def test_a_persons_own_start_is_their_call(plate):
    print_lineage.note_untried_changes(str(plate))
    printer = _registered("p1s", "SERIAL-P")
    assert _start(printer, print_consent.SOURCE_ELICITED).success and printer.sent == ["two.gcode"]


def test_once_one_has_finished_the_next_starts_by_itself(plate, db):  # noqa: F811
    print_lineage.note_untried_changes(str(plate))
    printer = _registered("p1s", "SERIAL-P")
    _finished(db, printer)
    assert _start(printer, print_signoff.SOURCE_QUEUED).success


def test_a_file_kiln_did_not_slice_that_way_starts_as_before(plate):
    printer = _registered("p1s", "SERIAL-P")
    assert _start(printer, print_signoff.SOURCE_QUEUED).success


class TestTheSliceSaysSo:
    """Only a slice in several colors, for a record that says so, is marked;
    the package made of it is known by the same record."""

    def _sliced(self, tmp_path, *, unverified: bool, filaments: int) -> str:
        record = {**_SEVERAL_ONLY, "hardware_unverified": unverified}
        result = _slice(
            tmp_path, found_first=_studio(), installed=_studio(), seen={}, record=record, printer_id=_HELD_START,
            filaments=filaments,
        )
        return result.output_path

    @pytest.mark.parametrize(("unverified", "filaments", "said"), [(True, 2, True), (True, 1, False), (False, 2, False)])
    def test_which_slices_are_marked(self, tmp_path, unverified, filaments, said):
        sliced = self._sliced(tmp_path, unverified=unverified, filaments=filaments)
        assert print_lineage.untried_changes(sliced) is said

    def test_the_package_sent_to_the_printer_is_known_too(self, tmp_path):
        sliced = self._sliced(tmp_path, unverified=True, filaments=2)
        package = tmp_path / "two.gcode.3mf"
        shutil.copy(sliced, package)
        package.write_bytes(package.read_bytes() + b"; packed\n")
        assert not print_lineage.untried_changes(str(package))
        print_lineage.note_wrapped(sliced, str(package))
        assert print_lineage.untried_changes(str(package))
