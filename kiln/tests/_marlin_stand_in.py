"""A scripted stand-in for a Marlin printer on a USB port.

It answers the way Marlin's own serial host protocol does: a numbered line
must carry a checksum and the next number, a card write accepts only such
lines, and a printer that is not writing runs every line it gets as a live
command (recorded in ``ran``).  Replace ``serial.Serial`` with
:func:`port_factory` to drive the real ``SerialPrinterAdapter`` against it.
"""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass, field


def _is_m29(command: str) -> bool:
    """Marlin's own test: ``M29`` anywhere in the line, not followed by a digit."""
    return re.search(r"M29(?!\d)", command) is not None


def _checksum(text: str) -> int:
    value = 0
    for byte in text.encode("utf-8"):
        value ^= byte
    return value


@dataclass
class MarlinStandIn:
    card: bool = True
    says_start: bool = True
    #: Card names the printer cannot open for writing.
    open_fails: set[str] = field(default_factory=set)
    #: Line numbers answered once with a checksum error, as noise on the wire does.
    garble_once: set[int] = field(default_factory=set)
    #: Every numbered line is answered with a checksum error.
    garble_all: bool = False
    #: The card keeps nothing that is written.
    stores_nothing: bool = False
    #: An ``M28`` that is never answered.
    silent_m28: bool = False
    #: How many ``M27`` are answered with the ``ok`` alone.
    cuts_short: int = 0
    #: What a print on the card is called, in words before the ``ok``.
    says_printing: str = "SD printing byte 400/1000"
    #: An emergency stop it takes without a word, and prints on.
    deaf_to_stops: bool = False
    #: The card write ends on its own after this many file lines.
    stops_saving_after: int | None = None

    files: dict[str, bytes] = field(default_factory=dict)
    ran: list[str] = field(default_factory=list)
    received: list[str] = field(default_factory=list)
    saving: str | None = None
    last_line: int = 0
    printing: str | None = None

    halted: bool = False

    is_open: bool = True
    timeout: float | None = 1.0

    def __post_init__(self) -> None:
        self._out: deque[bytes] = deque()
        self._pending = b""
        if self.says_start:
            self._say("start", "echo:Marlin stand-in")

    # -- what the port looks like ----------------------------------------
    def write(self, data: bytes) -> int:
        self._pending += data
        while b"\n" in self._pending:
            line, self._pending = self._pending.split(b"\n", 1)
            self._line(line.decode("utf-8", errors="replace").strip())
        return len(data)

    def readline(self) -> bytes:
        if self._out:
            return self._out.popleft()
        time.sleep(0.001)
        return b""

    @property
    def in_waiting(self) -> int:
        return sum(len(line) for line in self._out)

    def read(self, _size: int = 1) -> bytes:
        said = b"".join(self._out)
        self._out.clear()
        return said

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        self._out.clear()

    def close(self) -> None:
        self.is_open = False

    # -- Marlin ------------------------------------------------------------
    def _say(self, *lines: str) -> None:
        for line in lines:
            self._out.append((line + "\n").encode("utf-8"))

    def _ask_again(self, why: str) -> None:
        self._say(f"Error:{why}, Last Line: {self.last_line}", f"Resend: {self.last_line + 1}", "ok")

    def _line(self, line: str) -> None:
        if not line or self.halted:
            return
        self.received.append(line)
        if line.startswith("N"):
            head, star, tail = line.partition("*")
            number_text, _, command = head[1:].partition(" ")
            number = int(number_text)
            if not star:
                self._ask_again("No Checksum with line number")
                return
            if self.garble_all or number in self.garble_once or int(tail) != _checksum(head):
                self.garble_once.discard(number)
                self._ask_again("checksum mismatch")
                return
            if number != self.last_line + 1 and not command.upper().startswith("M110"):
                self._ask_again("Line Number is not Last Line Number+1")
                return
            self.last_line = number
        else:
            command = line
            if self.saving is not None and not _is_m29(command):
                self._ask_again("No Checksum with line number")
                return
        self._command(command.strip())

    def _command(self, command: str) -> None:
        word, _, rest = command.partition(" ")
        word = word.upper()
        name = rest.strip().upper()
        if self.saving is not None:
            if _is_m29(command):
                self.saving = None
                self._say("Done saving file.", "ok")
                return
            if not self.stores_nothing:
                self.files[self.saving] += (command + "\r\n").encode("utf-8")
            if self.stops_saving_after is not None and self.files[self.saving].count(b"\n") >= self.stops_saving_after:
                self.saving = None
                self._say("Done saving file.", "ok")
                return
            self._say("ok")
            return
        if word == "M112":
            self.ran.append(command)
            if not self.deaf_to_stops:
                self._say("Error:Printer halted. kill() called!")
                self.halted = True
        elif word == "M110":
            self.last_line = int(rest.strip().lstrip("Nn") or 0)
            self._say("ok")
        elif word == "M28":
            if self.silent_m28:
                return
            if not self.card:
                self._say("ok")
                return
            self._say(f"echo:Now fresh file: {name}")
            base, _, ext = name.partition(".")
            if name in self.open_fails or len(base) > 8 or len(ext) > 3:
                self._say(f"open failed, File: {name}.", "ok")
                return
            self.files[name] = b""
            self.saving = name
            self._say(f"Writing to file: {name}", "ok")
        elif word == "M29":
            self._say("ok")
        elif word == "M20":
            listing = [f"{n} {len(b)}" for n, b in self.files.items()] if self.card else []
            self._say("Begin file list", *listing, "End file list", "ok")
        elif word == "M30":
            self.files.pop(name, None)
            self._say(f"File deleted:{name}", "ok")
        elif word == "M23":
            if name in self.files:
                self._say(f"File opened: {name} Size: {len(self.files[name])}", "File selected", "ok")
            else:
                self._say(f"open failed, File: {name}.", "ok")
        elif word == "M24":
            self.printing = name or "selected"
            self.ran.append(command)
            self._say("ok")
        elif word == "M105":
            self._say("ok T:25.00 /0.00 B:25.00 /0.00 @:0 B@:0")
        elif word == "M27":
            if self.cuts_short:
                self.cuts_short -= 1
                self._say("ok")
                return
            self._say(self.says_printing if self.printing else "Not SD printing", "ok")
        elif word == "M115":
            self._say("FIRMWARE_NAME:Marlin stand-in MACHINE_TYPE:Stand-in", "ok")
        else:
            self.ran.append(command)
            self._say("ok")


def port_factory(printer: MarlinStandIn):
    """A replacement for ``serial.Serial`` that always opens *printer*."""

    def _open(*_args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        printer.timeout = kwargs.get("timeout", printer.timeout)
        printer.is_open = True
        return printer

    return _open
