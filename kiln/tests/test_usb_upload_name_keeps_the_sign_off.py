"""A USB printer keeps an uploaded file under its SD-card name; a print a
person cleared starts by that name, and nothing uncleared does.

The real :class:`SerialPrinterAdapter` (its upload naming and its start),
with the port replaced by a stand-in that answers as Marlin does
(``tests/_marlin_stand_in.py``).  Nothing is sent to a printer.
"""

from __future__ import annotations

from pathlib import Path

import pytest

serial = pytest.importorskip("serial", reason="the USB adapter needs pyserial")

from kiln import monitor_twin, print_signoff  # noqa: E402
from kiln.print_consent import SOURCE_HOSTED_APPROVAL  # noqa: E402
from kiln.printers.serial_adapter import SerialPrinterAdapter  # noqa: E402

from ._marlin_stand_in import MarlinStandIn, port_factory  # noqa: E402


class _StandInUSB(SerialPrinterAdapter):
    """The real adapter on a stand-in port; ``sent`` is every line it wrote."""

    def __init__(self, printer: MarlinStandIn) -> None:
        self.printer = printer
        super().__init__(port="/dev/stand-in", timeout=0.3, printer_name="usb")

    @property
    def sent(self) -> list[str]:
        return self.printer.received


@pytest.fixture
def card(monkeypatch: pytest.MonkeyPatch) -> MarlinStandIn:
    """One printer card for the whole test: a second session sees what the first stored."""
    printer = MarlinStandIn()
    monkeypatch.setattr(serial, "Serial", port_factory(printer))
    return printer


@pytest.fixture(autouse=True)
def _fresh_signoff():
    print_signoff._reset_for_tests()
    yield
    print_signoff._reset_for_tests()


def _usb_printer(printer: MarlinStandIn) -> _StandInUSB:
    adapter = _StandInUSB(printer)
    print_signoff.require_signoff(adapter)
    adapter._kiln_registered_name = "usb"
    return adapter


def _sliced(tmp_path: Path, stem: str) -> tuple[str, str]:
    model, gcode = tmp_path / f"{stem}.stl", tmp_path / f"{stem}.gcode"
    model.write_text("solid t\nendsolid t\n")
    gcode.write_text("G28\nG1 X10 Y10 F3000\nM84\n")
    monitor_twin.note_sliced(str(model), str(gcode))
    return str(model), str(gcode)


def _starts(adapter: _StandInUSB) -> list[str]:
    return [c for c in adapter.sent if c.startswith(("M23", "M24"))]


@pytest.mark.parametrize("stem", ["model", "model_bedcentered"])
def test_a_cleared_print_starts_by_its_sd_card_name(tmp_path: Path, stem: str, card: MarlinStandIn) -> None:
    model, gcode = _sliced(tmp_path, stem)
    adapter = _usb_printer(card)
    upload = adapter.upload_file(gcode)
    assert upload.file_name != Path(gcode).name  # the card renames it
    print_signoff.grant("slice_and_print", model, "usb", source=SOURCE_HOSTED_APPROVAL, door="stage")

    result = adapter.start_print(upload.file_name)

    assert result.success, result.message
    assert _starts(adapter) == [f"M23 {upload.file_name}", "M24"]


@pytest.mark.parametrize(
    ("cleared_part", "cleared_printer"),
    [(None, None), ("other", "usb"), ("model", "another_printer")],
    ids=["nobody_cleared_it", "a_different_part", "another_printer"],
)
def test_nothing_uncleared_starts_by_that_name(
    tmp_path: Path, cleared_part: str | None, cleared_printer: str | None, card: MarlinStandIn,
) -> None:
    model, gcode = _sliced(tmp_path, "model")
    other = tmp_path / "other.stl"
    other.write_text("solid o\nendsolid o\n")
    adapter = _usb_printer(card)
    upload = adapter.upload_file(gcode)
    if cleared_part is not None:
        part = model if cleared_part == "model" else str(other)
        print_signoff.grant("slice_and_print", part, cleared_printer, source=SOURCE_HOSTED_APPROVAL, door="stage")

    result = adapter.start_print(upload.file_name)

    assert not result.success
    assert getattr(result, "code", "") == print_signoff.CODE_NOT_CONFIRMED
    assert _starts(adapter) == []


def test_two_long_names_that_shorten_alike_never_share_one_approval(tmp_path: Path, card: MarlinStandIn) -> None:
    # Sliced in this order, so the part that is cleared is the newer slice:
    # a join by the card name alone would find it first.  The second upload
    # comes from a new session, which cannot know the first one's names.
    _, other_gcode = _sliced(tmp_path, "longnamebravo")
    model, gcode = _sliced(tmp_path, "longnamealpha")
    first = _usb_printer(card).upload_file(gcode)
    adapter = _usb_printer(card)
    second = adapter.upload_file(other_gcode)
    assert first.file_name == second.file_name == "LONGNAME.GCO"  # the card keeps the second
    print_signoff.grant("slice_and_print", model, "usb", source=SOURCE_HOSTED_APPROVAL, door="stage")

    result = adapter.start_print(second.file_name)

    assert not result.success
    assert getattr(result, "code", "") == print_signoff.CODE_NOT_CONFIRMED
    assert _starts(adapter) == []


def test_a_file_kiln_did_not_slice_takes_the_card_name_from_an_older_slice(
    tmp_path: Path, card: MarlinStandIn,
) -> None:
    model, gcode = _sliced(tmp_path, "longnamealpha")
    unsliced = tmp_path / "longnamecharlie.gcode"
    unsliced.write_text("G28\nM84\n")
    _usb_printer(card).upload_file(gcode)
    adapter = _usb_printer(card)
    replaced = adapter.upload_file(str(unsliced))
    print_signoff.grant("slice_and_print", model, "usb", source=SOURCE_HOSTED_APPROVAL, door="stage")

    result = adapter.start_print(replaced.file_name)

    assert not result.success
    assert getattr(result, "code", "") == print_signoff.CODE_NOT_CONFIRMED
    assert _starts(adapter) == []
