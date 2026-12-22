"""What a USB printer's card upload does with every answer Marlin can give.

* An ``M28`` that did not say the printer is writing is always followed by
  ``M29``: the printer may be writing even when that line never reached Kiln.
  A printer that then says it closed a file had its answer taken; the empty
  file it made is removed.  The reply says the printer takes commands only
  when it answered that ``M29``.
* Marlin 1.0 answers ``M29`` with ``Done saving file.`` and no ``ok``, and
  lists card files without sizes: the file is closed whole, its size is read
  from ``M23`` (``File opened: NAME Size: N``), and a file whose size the
  printer reports nowhere is kept, with the reply saying the size was not
  checked.  Only a size known to be wrong removes a file.
* A local file uploaded this session starts by the name the card keeps it
  under, given its local name or path.

The real :class:`SerialPrinterAdapter` on Marlin stand-ins
(``tests/_marlin_stand_in.py``), through a stand-in ``serial`` module, so it
runs with no pyserial installed.  Nothing is sent to a printer.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

import pytest

from kiln import monitor_twin
from kiln.printers.base import PrinterError

from ._marlin_stand_in import MarlinStandIn, _is_m29

_FILE = "M140 S60\nM104 S200\nG28\nG1 Z0.2 F3000\nG1 X10 Y10 E1.5 F1200\nM84\n"


class _AnswerTaken(MarlinStandIn):
    """Starts saving on ``M28``, but its "Writing to file" line is taken by
    another reader of the port: Kiln sees only the ``ok``."""

    def _command(self, command: str) -> None:
        if self.saving is None and command.partition(" ")[0].upper() == "M28":
            name = command.partition(" ")[2].strip().upper()
            self.files[name] = b""
            self.saving = name
            self._say("ok")
            return
        super()._command(command)


class _GoesQuiet(MarlinStandIn):
    """Answers ``M28`` with a bare ``ok``, then answers nothing more."""

    quiet = False

    def _command(self, command: str) -> None:
        if self.quiet:
            return
        if command.partition(" ")[0].upper() == "M28":
            self.quiet = True
            self._say("ok")
            return
        super()._command(command)


class _Marlin10(MarlinStandIn):
    """Marlin 1.0: ``M29`` answers ``Done saving file.`` alone; ``M20`` lists
    names with no sizes; ``M23`` reports the size unless ``m23_sizes`` is off."""

    m23_sizes = True

    def _command(self, command: str) -> None:
        word = command.partition(" ")[0].upper()
        if self.saving is not None and _is_m29(command):
            self.saving = None
            self._say("Done saving file.")
            return
        if self.saving is None and word == "M20":
            self._say("Begin file list", *list(self.files), "End file list", "ok")
            return
        if self.saving is None and word == "M23" and not self.m23_sizes:
            self._say(f"File opened: {command.partition(' ')[2].strip().upper()}", "File selected", "ok")
            return
        super()._command(command)


@pytest.fixture
def usb(monkeypatch):
    """``usb(printer)``: the real USB adapter on the stand-in *printer*."""
    from kiln.printers.serial_adapter import SerialPrinterAdapter

    monkeypatch.setattr(monitor_twin, "note_uploaded", lambda *_args: None)
    made: list = []

    def build(printer: MarlinStandIn):
        module = types.ModuleType("serial")

        def _open(*_args, **kwargs):
            printer.timeout, printer.is_open = kwargs.get("timeout", printer.timeout), True
            return printer

        module.Serial = _open
        module.SerialException = type("SerialException", (OSError,), {})
        monkeypatch.setitem(sys.modules, "serial", module)
        adapter = SerialPrinterAdapter("/dev/stand-in", timeout=0.3)
        made.append(adapter)
        return adapter

    yield build
    for adapter in made:
        adapter.disconnect()


@pytest.fixture
def gcode(tmp_path: Path) -> str:
    path = tmp_path / "widget_bracket_v2.gcode"
    path.write_text(_FILE)
    return str(path)


def _after_m28(printer: MarlinStandIn) -> list[str]:
    sent = printer.received
    at = next(i for i, line in enumerate(sent) if line.startswith("M28"))
    return sent[at + 1:]


def test_a_lost_answer_closes_the_file_and_removes_the_empty_one(usb, gcode):
    printer = _AnswerTaken()
    adapter = usb(printer)

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(gcode)

    assert printer.saving is None, "the printer was left writing to its card"
    assert "M29" in _after_m28(printer)
    assert "WIDGET_B.GCO" not in printer.files
    assert refused.value.code == "CARD_ANSWER_LOST"
    assert "still takes commands" in str(refused.value)


def test_no_card_says_the_printer_takes_commands_only_after_m29_answers(usb, gcode):
    printer = MarlinStandIn(card=False)
    adapter = usb(printer)

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(gcode)

    assert refused.value.code == "CARD_NOT_WRITING"
    assert _after_m28(printer)[0] == "M29"
    assert "still takes commands" in str(refused.value)


def test_a_printer_that_goes_quiet_is_never_said_to_take_commands(usb, gcode):
    printer = _GoesQuiet()
    adapter = usb(printer)

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(gcode)

    assert "M29" in _after_m28(printer)
    assert "still takes commands" not in str(refused.value)
    assert "turn the printer off and on again" in str(refused.value)


def test_marlin_1_0_closes_the_file_whole_and_the_size_is_read_on_opening(usb, gcode):
    printer = _Marlin10()
    adapter = usb(printer)

    result = adapter.upload_file(gcode)

    assert result.success and result.file_name == "WIDGET_B.GCO"
    assert "checked it arrived whole" in result.message
    assert printer.files["WIDGET_B.GCO"] == "".join(f"{line}\r\n" for line in _FILE.splitlines()).encode()
    assert not [line for line in printer.received if line.startswith("M30")], "the file was removed"
    assert "M23 WIDGET_B.GCO" in printer.received


def test_a_file_whose_size_is_reported_nowhere_is_kept_and_said_unchecked(usb, gcode):
    printer = _Marlin10()
    printer.m23_sizes = False
    adapter = usb(printer)

    result = adapter.upload_file(gcode)

    assert result.success
    assert "could not check that all of it arrived" in result.message
    assert "WIDGET_B.GCO" in printer.files
    assert not [line for line in printer.received if line.startswith("M30")], "the file was removed"


def test_a_size_known_to_be_wrong_still_removes_the_file(usb, gcode):
    printer = MarlinStandIn(stores_nothing=True)
    adapter = usb(printer)

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(gcode)

    assert refused.value.code == "CARD_UPLOAD_NOT_STORED"
    assert "M30 WIDGET_B.GCO" in printer.received


def test_marlin_2_sends_ok_after_done_saving_and_that_ok_is_not_the_next_answer(usb, gcode):
    printer = MarlinStandIn()
    adapter = usb(printer)

    result = adapter.upload_file(gcode)

    assert result.success and "checked it arrived whole" in result.message
    assert printer.saving is None


def test_a_local_file_starts_by_the_name_the_card_keeps(usb, gcode):
    printer = MarlinStandIn()
    adapter = usb(printer)
    adapter.upload_file(gcode)

    assert adapter.name_on_printer(gcode) == "WIDGET_B.GCO"
    assert adapter.name_on_printer("widget_bracket_v2.gcode") == "WIDGET_B.GCO"
    assert adapter.name_on_printer("WIDGET_B.GCO") == "WIDGET_B.GCO"
    assert adapter.name_on_printer("OTHER.GCO") == "OTHER.GCO"

    started = adapter.start_print("widget_bracket_v2.gcode")

    assert started.success, started.message
    assert "M23 WIDGET_B.GCO" in printer.received
    assert printer.printing


def test_the_start_check_finds_a_local_file_under_its_card_name(usb, gcode, monkeypatch):
    import kiln.server as server
    from kiln.registry import PrinterRegistry

    printer = MarlinStandIn()
    adapter = usb(printer)
    adapter.upload_file(gcode)
    registry = PrinterRegistry()
    registry.register("airwolf", adapter)
    monkeypatch.setattr(server, "_registry", registry)

    found = server.preflight_check(remote_file="widget_bracket_v2.gcode", printer_name="airwolf")

    check = next(c for c in found["checks"] if c["name"] == "file_on_printer")
    assert check["passed"] is True, check


@pytest.fixture
def two_alike(usb, tmp_path):
    """Two different files of one name, both sent to one printer."""
    printer = MarlinStandIn()
    adapter = usb(printer)
    adapter._printer_model = "ender3"  # the start step checks the file against this bed
    paths = []
    for folder in ("monday", "tuesday"):
        path = tmp_path / folder / "bracket.gcode"
        path.parent.mkdir()
        path.write_text(_FILE + f"; {folder}\n")
        paths.append(str(path))
    cards = [adapter.upload_file(path).file_name for path in paths]
    assert len(set(cards)) == 2
    printer.received.clear()
    return printer, adapter, paths, cards


@pytest.mark.parametrize("which", [0, 1])
def test_a_full_path_starts_that_file_and_not_another_of_its_name(two_alike, which):
    printer, adapter, paths, cards = two_alike

    started = adapter.start_print(paths[which])

    assert started.success, started.message
    assert [line for line in printer.received if line.startswith("M23")] == [f"M23 {cards[which]}"]


def test_a_path_never_sent_does_not_start_a_file_of_the_same_name(two_alike, tmp_path):
    printer, adapter, _paths, _cards = two_alike
    adapter._card_names.popitem()  # one file of this name was sent

    started = adapter.start_print(str(tmp_path / "wednesday" / "bracket.gcode"))

    assert not started.success
    assert "M24" not in printer.received


def test_a_bare_name_two_files_share_is_refused_naming_both(two_alike):
    printer, adapter, paths, cards = two_alike

    started = adapter.start_print("bracket.gcode")

    assert not started.success and started.code == "CARD_NAME_SHARED" and started.start_withheld
    assert all(word in started.message for word in (*paths, *cards)), started.message
    assert not [line for line in printer.received if line.startswith(("M23", "M24"))]
    for card in cards:
        assert adapter.name_on_printer(card) == card


def test_the_start_check_refuses_a_name_two_files_share(two_alike, monkeypatch):
    import kiln.server as server
    from kiln.registry import PrinterRegistry

    _printer, adapter, paths, _cards = two_alike
    registry = PrinterRegistry()
    registry.register("airwolf", adapter)
    monkeypatch.setattr(server, "_registry", registry)

    found = server.preflight_check(remote_file="bracket.gcode", printer_name="airwolf")

    check = next(c for c in found["checks"] if c["name"] == "file_on_printer")
    assert found["ready"] is False and check["passed"] is False
    assert all(path in check["message"] for path in paths), check

    exact = server.preflight_check(remote_file=paths[1], printer_name="airwolf")
    assert next(c for c in exact["checks"] if c["name"] == "file_on_printer")["passed"] is True
