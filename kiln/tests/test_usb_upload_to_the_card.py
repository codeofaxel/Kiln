"""A USB printer's card gets the whole file, or Kiln says it did not.

The real :class:`SerialPrinterAdapter`, with only the serial port replaced by
a stand-in that answers the way Marlin's serial host protocol does
(``tests/_marlin_stand_in.py``).  Nothing is sent to a printer.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

serial = pytest.importorskip("serial", reason="the USB adapter needs pyserial")

from kiln import monitor_twin  # noqa: E402
from kiln.printers import serial_adapter  # noqa: E402
from kiln.printers.base import PrinterError, PrinterStatus  # noqa: E402
from kiln.printers.serial_adapter import SerialPrinterAdapter  # noqa: E402

from ._marlin_stand_in import MarlinStandIn, port_factory  # noqa: E402

_FILE = (
    "; sliced for a test\n"
    "M140 S60\n"
    "M104 S200\n"
    "G28 ; home\n"
    "\n"
    "G1 Z0.2 F3000\n"
    "G1 X10 Y10 E1.5 F1200\n"
    "M84\n"
)
_COMMANDS = ["M140 S60", "M104 S200", "G28", "G1 Z0.2 F3000", "G1 X10 Y10 E1.5 F1200", "M84"]


@pytest.fixture
def uploads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(monitor_twin, "note_uploaded", lambda path, name: noted.append((path, name)))
    return noted


def _printer(monkeypatch: pytest.MonkeyPatch, printer: MarlinStandIn, *, timeout: float = 0.3) -> SerialPrinterAdapter:
    monkeypatch.setattr(serial, "Serial", port_factory(printer))
    return SerialPrinterAdapter("/dev/stand-in", timeout=timeout, printer_name="usb")


def _gcode(tmp_path: Path, name: str = "cube20.gcode") -> str:
    path = tmp_path / name
    path.write_text(_FILE)
    return str(path)


def _file_lines_ran(printer: MarlinStandIn) -> list[str]:
    return [c for c in printer.ran if c in _COMMANDS]


@pytest.mark.parametrize("cuts_short", [0, 1, 2])
def test_nothing_on_the_card_is_written_or_deleted_while_a_print_runs_from_it(
    cuts_short: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
) -> None:
    """Opening any file for writing, or deleting one, ends the print the firmware is reading from the card."""
    printer = MarlinStandIn(files={"PART.GCO": b"G28\n", "OLD.GCO": b"G28\n"}, printing="PART.GCO", cuts_short=cuts_short)
    usb = _printer(monkeypatch, printer)
    for change in (lambda: usb.upload_file(_gcode(tmp_path)), lambda: usb.delete_file("OLD.GCO")):
        with pytest.raises(PrinterError, match="while printing or paused"):
            change()
    assert sorted(printer.files) == ["OLD.GCO", "PART.GCO"] and uploads == []
    assert not any(word in line for line in printer.received for word in ("M28", "M30"))


@pytest.mark.parametrize("says", ["Printing file PART.GCO", "SD print is running", "Currently playing: part.gco"])
def test_words_about_a_print_kiln_does_not_know_are_not_no_print(
    says: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
) -> None:
    """Said once and followed by a bare ``ok``, they still leave Kiln not knowing."""
    printer = MarlinStandIn(files={"PART.GCO": b"G28\n"}, printing="PART.GCO", says_printing=says)
    usb, asked = _printer(monkeypatch, printer), []
    send = usb._send_command

    def cut_short_after_the_first(command: str, **how: float) -> str:
        asked.append(command)
        return "ok" if command == "M27" and asked.count("M27") % 3 != 1 else send(command, **how)

    monkeypatch.setattr(usb, "_send_command", cut_short_after_the_first)
    assert usb.get_state().state is PrinterStatus.UNKNOWN
    with pytest.raises(PrinterError, match="without saying what it is doing"):
        usb.upload_file(_gcode(tmp_path))
    assert sorted(printer.files) == ["PART.GCO"] and uploads == []


@pytest.mark.parametrize("says", ["echo:Printer has no card", "echo:Display ready", ""])
def test_a_printer_that_prints_from_no_card_is_idle(says: str, monkeypatch: pytest.MonkeyPatch) -> None:
    usb = _printer(monkeypatch, MarlinStandIn(printing="PART.GCO", says_printing=says))
    assert usb.get_state().state is PrinterStatus.IDLE


def test_a_clean_upload_stores_every_line_numbered_and_checks_the_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
) -> None:
    printer = MarlinStandIn()
    adapter = _printer(monkeypatch, printer)
    path = _gcode(tmp_path)

    result = adapter.upload_file(path)

    assert result.success
    assert result.file_name == "CUBE20.GCO"
    assert printer.files["CUBE20.GCO"] == "".join(c + "\r\n" for c in _COMMANDS).encode()
    numbered = [line for line in printer.received if line.startswith("N")]
    assert len(numbered) == len(_COMMANDS)
    assert all("*" in line for line in numbered)
    assert printer.saving is None  # the file was closed
    assert "M20" in printer.received  # the listing was read back
    assert _file_lines_ran(printer) == []  # nothing ran live
    assert uploads == [(path, "CUBE20.GCO")]


def test_a_resend_request_is_honored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
) -> None:
    printer = MarlinStandIn(garble_once={3})
    adapter = _printer(monkeypatch, printer)

    result = adapter.upload_file(_gcode(tmp_path))

    assert result.success
    assert printer.files["CUBE20.GCO"] == "".join(c + "\r\n" for c in _COMMANDS).encode()
    assert sum(1 for line in printer.received if line.startswith("N3 ")) == 2


@pytest.mark.parametrize(
    ("printer", "code"),
    [
        (MarlinStandIn(card=False), "CARD_NOT_WRITING"),
        (MarlinStandIn(open_fails={"CUBE20.GCO"}), "CARD_FILE_NOT_OPENED"),
        (MarlinStandIn(silent_m28=True), "CARD_NO_ANSWER"),
    ],
    ids=["no_card", "open_failed", "no_answer"],
)
def test_a_printer_that_is_not_writing_gets_not_one_line_of_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
    printer: MarlinStandIn, code: str,
) -> None:
    adapter = _printer(monkeypatch, printer)

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(_gcode(tmp_path))

    assert refused.value.code == code
    assert "nothing was printed" in str(refused.value).lower()
    assert _file_lines_ran(printer) == []
    assert not any(any(c in line for c in _COMMANDS) for line in printer.received)
    assert printer.saving is None
    assert uploads == []


def test_a_stream_the_printer_keeps_rejecting_stops_and_leaves_the_card_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
) -> None:
    printer = MarlinStandIn(garble_all=True)
    adapter = _printer(monkeypatch, printer)

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(_gcode(tmp_path))

    assert refused.value.code == "CARD_WRITE_INTERRUPTED"
    assert "takes commands again" in str(refused.value)
    assert printer.saving is None
    assert "CUBE20.GCO" not in printer.files  # the part that arrived is removed
    assert printer.last_line == 0  # numbering reset
    assert _file_lines_ran(printer) == []
    assert uploads == []
    # The printer takes commands again.
    assert "T:25.00" in adapter._send_command("M105")


@pytest.mark.parametrize(
    "hazard",
    ["G1 X10 Y10 M29", "G1 X5M29", "N5 G28", "M110 N0", "m28 other.gco", "M1100"],
    ids=["m29_mid_line", "m29_inside_a_word", "own_line_number", "numbering_reset", "m28", "m110_then_a_digit"],
)
def test_a_file_that_would_end_the_card_write_is_refused_before_anything_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]], hazard: str,
) -> None:
    printer = MarlinStandIn()
    adapter = _printer(monkeypatch, printer)
    path = tmp_path / "hazard.gcode"
    path.write_text(_FILE + hazard + "\nG1 X20 Y20\nM104 S0\n")

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(str(path))

    assert refused.value.code == "CARD_FILE_HAS_WRITE_COMMAND"
    assert "nothing was sent" in str(refused.value).lower()
    assert not any(line.startswith(("M28", "N")) for line in printer.received)
    assert _file_lines_ran(printer) == []
    assert uploads == []


@pytest.mark.parametrize(
    "line",
    ["G1 X10 M29\u0661", "M117 Caf\u00e9 print"],
    ids=["non_ascii_digit_after_m29", "non_ascii_text"],
)
def test_a_file_line_with_a_non_ascii_character_is_refused_before_anything_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]], line: str,
) -> None:
    printer = MarlinStandIn()
    adapter = _printer(monkeypatch, printer)
    path = tmp_path / "accents.gcode"
    path.write_text(_FILE + line + "\nG1 X20 Y20\n", encoding="utf-8")

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(str(path))

    assert refused.value.code in {"CARD_FILE_NOT_PLAIN_TEXT", "CARD_FILE_HAS_WRITE_COMMAND"}
    assert "nothing was sent" in str(refused.value).lower()
    assert not any(sent.startswith(("M28", "N")) for sent in printer.received)
    assert uploads == []


def test_a_card_write_that_ends_early_stops_the_stream_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
) -> None:
    printer = MarlinStandIn(stops_saving_after=2)
    adapter = _printer(monkeypatch, printer)

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(_gcode(tmp_path))

    assert refused.value.code == "CARD_WRITE_INTERRUPTED"
    assert _file_lines_ran(printer) == []  # not one file line ran live after the write ended
    assert "CUBE20.GCO" not in printer.files
    assert uploads == []


def test_an_empty_file_on_the_card_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
) -> None:
    printer = MarlinStandIn(stores_nothing=True)
    adapter = _printer(monkeypatch, printer)

    with pytest.raises(PrinterError) as refused:
        adapter.upload_file(_gcode(tmp_path))

    assert refused.value.code == "CARD_UPLOAD_NOT_STORED"
    assert "did not arrive" in str(refused.value)
    assert uploads == []


@pytest.mark.parametrize(
    ("given", "card"),
    [
        ("cube20.gcode", "CUBE20.GCO"),
        ("a_very_long_print_file_name_x.gcode", "A_VERY_L.GCO"),
        ("my part v2.gcode", "MY_PART_.GCO"),
        ("noextension", "NOEXTENS.GCO"),
        ("part.g", "PART.G"),
    ],
)
def test_the_card_name_is_always_a_short_name_the_card_can_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]], given: str, card: str,
) -> None:
    printer = MarlinStandIn()
    adapter = _printer(monkeypatch, printer)

    result = adapter.upload_file(_gcode(tmp_path, given))

    base, dot, ext = result.file_name.partition(".")
    assert result.file_name == card
    assert dot and 1 <= len(base) <= 8 and 1 <= len(ext) <= 3
    assert printer.files[card]  # the card really holds it


def test_two_long_names_in_one_session_get_two_card_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
) -> None:
    printer = MarlinStandIn()
    adapter = _printer(monkeypatch, printer)

    first = adapter.upload_file(_gcode(tmp_path, "longnamealpha.gcode"))
    second = adapter.upload_file(_gcode(tmp_path, "longnamebravo.gcode"))
    again = adapter.upload_file(_gcode(tmp_path, "longnamealpha.gcode"))

    assert first.file_name == "LONGNAME.GCO"
    assert second.file_name != first.file_name
    assert again.file_name == first.file_name
    assert set(printer.files) == {first.file_name, second.file_name}


def test_a_start_is_refused_when_the_file_does_not_open(monkeypatch: pytest.MonkeyPatch) -> None:
    printer = MarlinStandIn()
    adapter = _printer(monkeypatch, printer)

    result = adapter._start_print_impl("MISSING.GCO")

    assert not result.success
    assert getattr(result, "code", "") == "CARD_FILE_NOT_OPENED"
    assert printer.printing is None


def test_a_start_is_refused_when_the_file_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    printer = MarlinStandIn(files={"EMPTY.GCO": b""})
    adapter = _printer(monkeypatch, printer)

    result = adapter._start_print_impl("EMPTY.GCO")

    assert not result.success
    assert getattr(result, "code", "") == "CARD_FILE_EMPTY"
    assert printer.printing is None


def test_a_start_of_a_stored_file_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uploads: list[tuple[str, str]],
) -> None:
    printer = MarlinStandIn()
    adapter = _printer(monkeypatch, printer)
    name = adapter.upload_file(_gcode(tmp_path)).file_name

    result = adapter._start_print_impl(name)

    assert result.success
    assert printer.printing is not None


def test_a_running_printer_that_prints_no_startup_line_is_not_waited_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(serial_adapter, "_STARTUP_QUIET_S", 0.2, raising=False)
    printer = MarlinStandIn(says_start=False)
    began = time.monotonic()

    _printer(monkeypatch, printer, timeout=5.0)

    assert time.monotonic() - began < 2.0
    assert "M105" in printer.received
