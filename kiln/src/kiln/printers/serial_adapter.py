"""USB/serial printer adapter for the Kiln printer abstraction layer."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import threading
import time
from typing import Any, ClassVar

from kiln import plain_words as _plain_words
from kiln.print_progress import card_line
from kiln.printers.base import (
    CAUSE_WAITING_FOR_USER,
    DEFAULT_LOAD_LENGTH_MM,
    DEFAULT_PURGE_LENGTH_MM,
    DEFAULT_UNLOAD_LENGTH_MM,
    CodedPrintResult,
    FilamentOpPlan,
    FilamentOpResult,
    FirmwareComponent,
    FirmwareStatus,
    HardwareStopRefusal,
    JobProgress,
    JobResult,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterFile,
    PrinterInfo,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UnsupportedCommand,
    UploadResult,
    WaitingForUser,
    canonical_model_key,
    emergency_stop_words,
    error_words,
    halted_state,
    hardware_stop_waiting,
    nothing_sent_yet,
    refuse_on_a_print,
    reheat_before_resume,
)
from kiln.printers.command_verdict import CommandVerdict
from kiln.printers.safe_motion import firmware_resume_commands, resume_height_limit, resume_height_line
from kiln.quoted_text import fence

logger = logging.getLogger(__name__)

_MAX_HOTEND_TEMP: float = 300.0
_MAX_BED_TEMP: float = 130.0

# Number of reconnect attempts on connection loss.
_MAX_RECONNECT_ATTEMPTS: int = 3

_TEMP_RE = re.compile(r"T:(?P<tool_actual>[\d.]+)\s*/(?P<tool_target>[\d.]+)")
_BED_TEMP_RE = re.compile(r"B:(?P<bed_actual>[\d.]+)\s*/(?P<bed_target>[\d.]+)")

_SD_PROGRESS_RE = re.compile(r"SD printing byte\s+(?P<current>\d+)\s*/\s*(?P<total>\d+)")
#: What firmwares answer M27 with no print on, and with one held.
_NO_CARD_PRINT = ("not sd printing", "not currently playing")
_CARD_PRINT_HELD = ("sd print paused", "sd print is paused", "print saved")
#: Words about a print, which "printer" and "display" are not.
_ABOUT_A_PRINT_RE = re.compile(r"print(?!er)|(?<!dis)play")

_FIRMWARE_RE = re.compile(r"FIRMWARE_NAME:(?P<name>[^\s]+)")
_FIRMWARE_VER_RE = re.compile(r"FIRMWARE_VERSION:(?P<version>[^\s]+)")
_MACHINE_TYPE_RE = re.compile(
    r"MACHINE_TYPE:(?P<machine>.*?)(?=\s+[A-Z_]+:|\s*$)", re.MULTILINE
)

_GENERIC_MACHINE_TYPES = frozenset({"3d printer", "marlin", "unknown", "reprap"})


_UNKNOWN_COMMAND_MARK = "unknown command:"
# The host keepalive
_WAITING_FOR_USER_MARKS = ("busy: paused for user", "busy: paused for input")
#: What Marlin prints when it has halted.
_HALTED_MARKS = ("printer halted", "kill() called", "system stopped")
#: All it prints when it was told to, by an emergency stop.
_TOLD_TO_HALT = "Printer halted. kill() called!"
#: What other firmwares' answers to a stop hold.
_TOOK_A_STOP = "emergency stop"
_CLEARED_BY_POWER = "Then turn the printer off and on again: it takes no commands until that is done."
_EMERGENCY_STOP_SENT = (
    "Kiln sent the printer an emergency stop. If it is still moving, turn it off. To use it again, turn it off and on."
)
#: How it begins a line that names an error.
_ERROR_MARK_RE = re.compile(r"\s*error:?\s*", re.IGNORECASE)
_BUSY_PROCESSING_MARK = "busy: processing"

_WAITING_FOR_USER_REMEDY = (
    "The printer is waiting for a click on the printer: the file told it to "
    "stop here. Press the knob or Resume on the printer to continue."
)

# -- Writing a file to the printer's card -------------------------------------

#: Seconds of silence on a fresh connection before Kiln asks the printer a
#: harmless question; a board that restarts when the port opens is printing
#: its startup lines well before then.
_STARTUP_QUIET_S: float = 3.0

#: Characters kept in a card name besides capital letters and digits; every
#: other character becomes ``_``.  All are valid in a FAT short name.
_CARD_NAME_KEEP = re.compile(r"[^A-Z0-9_\-~]")

#: Resends the printer may ask for in one upload before Kiln stops it.
_MAX_UPLOAD_RESENDS: int = 50
#: Lines in a row the printer may leave unanswered before Kiln stops an upload.
_MAX_SILENT_LINES: int = 3

_RESEND_RE = re.compile(r"^(?:resend|rs)\s*:?\s*N?(?P<line>\d+)", re.IGNORECASE)
_FILE_OPENED_RE = re.compile(r"file opened:\s*(?P<name>\S+)\s+size:\s*(?P<size>\d+)", re.IGNORECASE)
#: What a file line may not carry while it is written to the card: Marlin
#: ends the write at ``M29`` anywhere in a line (even inside a word), and a
#: line number or ``M110`` in the file would take over Kiln's numbering.
_CARD_WRITE_HAZARD_RE = re.compile(r"M2[89](?![0-9])|M110|^N", re.IGNORECASE | re.ASCII)
#: Marlin's answer when a card write has ended.
_WRITE_ENDED_MARK = "done saving"
#: Seconds Kiln reads on after that answer for the ``ok`` newer Marlin sends
#: after it, so the ``ok`` is never taken as the answer to the next command.
_SAVED_OK_GRACE_S: float = 1.0


def card_file_name(file_name: str) -> str:
    """The FAT short name (8.3) a printer's card keeps *file_name* under.

    Capital letters, digits, ``_``, ``-`` and ``~``, at most eight of them,
    then ``.GCO`` (``.G`` for a ``.g`` file): the endings Marlin lists and
    prints.  Every input gives a valid name; an empty stem becomes ``PRINT``.
    """
    stem, dot, ext = os.path.basename(str(file_name or "")).rpartition(".")
    if not dot:
        stem, ext = ext, ""
    base = _CARD_NAME_KEEP.sub("_", stem.upper())[:8] or "PRINT"
    return f"{base}.{'G' if ext.lower() == 'g' else 'GCO'}"


def numbered_line(number: int, text: str) -> str:
    """*text* framed the way Marlin accepts it while writing to its card:
    ``N<number> <text>*<checksum>``, the checksum the XOR of every byte
    before the ``*``."""
    body = f"N{number} {text}"
    checksum = 0
    for byte in body.encode("utf-8"):
        checksum ^= byte
    return f"{body}*{checksum}"


def _card_commands(path: str) -> list[str]:
    """The command lines of the G-code file at *path*: comments and blank
    lines dropped.  Refuses a file that would end the card write itself."""
    commands: list[str] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            text = card_line(raw)
            if not text:
                continue
            if not text.isascii():
                raise PrinterError(
                    "This file has a line with characters a printer reads differently from Kiln, so Kiln "
                    "cannot be sure how the printer would save it. Nothing was sent. Remove the special "
                    "characters (often in a message shown on the printer's screen), then upload it.",
                    code="CARD_FILE_NOT_PLAIN_TEXT",
                    detail=f"line: {text[:80]!r}",
                )
            if _CARD_WRITE_HAZARD_RE.search(text):
                raise PrinterError(
                    "This file contains a command that would stop or take over saving to the printer's card, "
                    "so the rest of the file could run on the printer as it arrived. Nothing was sent. Remove "
                    "that line, or slice the file again, then upload it.",
                    code="CARD_FILE_HAS_WRITE_COMMAND",
                    detail=f"line: {text[:80]}",
                )
            commands.append(text)
    return commands

# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------



def _card_command(word: str, card_name: str) -> str:
    """A G-code command naming a file on the printer's card (``M23``, ``M28``,
    ``M30``): the name as the card holds it, never quoted, because the
    firmware reads it literally."""
    return word + " " + card_name


class SerialPrinterAdapter(PrinterAdapter):
    """Concrete :class:`PrinterAdapter` backed by a USB serial connection."""

    _DURATION_SEMANTICS: ClassVar[str] = "none"

    head_position = "head_and_extruder"

    def __init__(
        self,
        port: str,
        baudrate: int = 115200,
        timeout: float = 10,
        *,
        printer_name: str = "serial",
    ) -> None:
        try:
            import serial as _serial  # noqa: F401
        except ImportError as exc:
            from kiln.self_update import missing_part

            raise PrinterError(missing_part("A printer on a USB cable", "pyserial"), cause=exc) from exc

        if not port:
            raise ValueError("port must not be empty")

        self._port: str = port
        self._baudrate: int = baudrate
        self._timeout: float = timeout
        self._printer_name: str = printer_name

        self._serial: Any | None = None  # serial.Serial instance
        self._lock: threading.Lock = threading.Lock()
        self._connected: bool = False

        # Track active SD print file name (set by start_print).
        self._current_file: str | None = None

        self._paused: bool = False

        self._waiting_for_user: bool = False

        # Whether the firmware has ever said how the print on its card is doing.
        self._says_its_card: bool = False

        # What the firmware printed when it halted; it answers nothing after that.
        self._halted: str | None = None
        # The error it last answered a command with.
        self._complaint: str | None = None
        # Whether the link was closed by an emergency stop.
        self._emergency_stop_sent: bool = False

        self._machine_type: str | None = None
        self._capturing_machine_type: bool = False

        # Card name -> the local file this session stored under it.
        self._card_names: dict[str, str] = {}

        # Open the connection.
        self.connect()

    # -- PrinterAdapter identity properties ---------------------------------

    @property
    def name(self) -> str:  # noqa: D401
        """Human-readable identifier for this adapter."""
        return self._printer_name

    @property
    def host(self) -> str:
        """Where this printer is plugged in: its serial port.  The machine's
        identity is read from it (:func:`kiln.registry.machine_fingerprint`),
        so it is the same for every connection to that port."""
        return self._port

    @property
    def capabilities(self) -> PrinterCapabilities:
        """Capabilities supported by a serial/USB printer."""
        return PrinterCapabilities(
            can_clear_error=True,
            can_upload=True,
            can_set_temp=True,
            can_send_gcode=True,
            can_handle_filament=True,
            can_pause=True,
            can_stream=False,
            can_probe_bed=True,
            can_update_firmware=False,
            can_snapshot=False,
            can_detect_filament=False,
            supported_extensions=(".gcode", ".gco", ".g"),
        )

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    @property
    def is_connected(self) -> bool:
        """Whether the serial port is currently open and connected."""
        return self._connected and self._serial is not None and self._serial.is_open

    def connect(self) -> None:
        """Open the serial port and wait for the printer's startup message."""
        import serial

        if self.is_connected:
            return

        try:
            self._serial = serial.Serial(
                port=self._port,
                baudrate=self._baudrate,
                timeout=self._timeout,
            )
        except serial.SerialException as exc:
            msg = str(exc).lower()
            if "permission" in msg:
                raise PrinterError(
                    f"Permission denied opening {self._port}. "
                    "Add your user to the 'dialout' group: "
                    "sudo usermod -a -G dialout $USER",
                    cause=exc,
                ) from exc
            if "no such file" in msg or "not found" in msg or "filenotfounderror" in msg:
                raise PrinterError(
                    f"Serial port {self._port} not found. Check USB cable and port path.",
                    cause=exc,
                ) from exc
            raise PrinterError(
                f"Kiln couldn't open the serial port {self._port}: {_plain_words.said(exc)}.",
                cause=exc,
            ) from exc
        except OSError as exc:
            raise PrinterError(
                f"Kiln couldn't open the serial port {self._port}: {_plain_words.said(exc)}.",
                cause=exc,
            ) from exc

        self._halted, self._emergency_stop_sent = None, False
        self._wait_for_startup()
        self._connected = True
        logger.info("Connected to serial printer on %s @ %d baud", self._port, self._baudrate)

        self._capture_machine_type()

    def _capture_machine_type(self) -> None:
        """One best-effort M115 to learn the firmware's MACHINE_TYPE."""
        if self._machine_type is not None or self._capturing_machine_type:
            return
        self._capturing_machine_type = True
        try:
            self._capture_machine_type_locked()
        finally:
            self._capturing_machine_type = False

    def _capture_machine_type_locked(self) -> None:
        """Body of :meth:`_capture_machine_type`, guard already held."""
        try:
            response = self._send_command("M115", timeout=min(self._timeout, 3.0))
        except PrinterError:
            logger.debug("M115 machine-type capture failed", exc_info=True)
            return
        match = _MACHINE_TYPE_RE.search(response)
        if match:
            machine = match.group("machine").strip()
            if machine and machine.lower() not in _GENERIC_MACHINE_TYPES:
                self._machine_type = machine

    def disconnect(self) -> None:
        """Close the serial port."""
        if self._serial is not None:
            try:
                self._serial.close()
            except Exception as exc:
                logger.debug("Failed to close serial port on disconnect: %s", exc)
        self._connected = False
        self._serial = None
        logger.info("Disconnected from serial printer on %s", self._port)

    def _wait_for_startup(self) -> None:
        """Read lines until the printer says ``start`` or ``ok``.

        A board that restarts when the port opens prints its startup lines;
        one already running prints nothing, so after :data:`_STARTUP_QUIET_S`
        of silence Kiln asks once for its temperatures (``M105``, harmless).
        """
        if self._serial is None:
            return

        start = time.monotonic()
        deadline = start + self._timeout
        last_heard = start
        probed = False
        old_timeout = getattr(self._serial, "timeout", self._timeout)
        try:
            self._serial.timeout = min(0.5, self._timeout)
            while time.monotonic() < deadline:
                try:
                    line = self._serial.readline().decode("utf-8", errors="replace").strip()
                except Exception as exc:
                    logger.debug("Failed to read startup line from serial port: %s", exc)
                    break
                now = time.monotonic()
                if line:
                    last_heard = now
                    logger.debug("Startup: %s", line)
                    lower = line.lower()
                    if "start" in lower or lower.startswith("ok"):
                        return
                    continue
                if not probed and now - last_heard >= _STARTUP_QUIET_S:
                    probed = True
                    try:
                        self._serial.write(b"M105\n")
                        self._serial.flush()
                    except Exception as exc:
                        logger.debug("Startup probe could not be sent: %s", exc)
        finally:
            with contextlib.suppress(Exception):
                self._serial.timeout = old_timeout
        logger.debug("No explicit startup message received; proceeding anyway")

    def _ensure_connected(self) -> None:
        """Verify the serial connection is alive; attempt reconnect if not."""
        if self.is_connected:
            return

        for attempt in range(1, _MAX_RECONNECT_ATTEMPTS + 1):
            logger.warning(
                "Serial connection lost; reconnect attempt %d/%d",
                attempt,
                _MAX_RECONNECT_ATTEMPTS,
            )
            try:
                self._connected = False
                if self._serial is not None:
                    try:
                        self._serial.close()
                    except Exception as exc:
                        logger.debug("Failed to close stale serial port during reconnect: %s", exc)
                    self._serial = None
                self.connect()
                return
            except PrinterError:
                if attempt < _MAX_RECONNECT_ATTEMPTS:
                    time.sleep(1.0 * attempt)  # Linear backoff

        raise PrinterError(
            f"Lost connection to serial printer on {self._port} after {_MAX_RECONNECT_ATTEMPTS} reconnect attempts."
        )

    # ------------------------------------------------------------------
    # Internal serial communication
    # ------------------------------------------------------------------

    def _send_command(
        self,
        command: str,
        *,
        timeout: float | None = None,
        wait_for_ok: bool = True,
    ) -> str:
        """Send a single G-code command and collect the response."""
        with nothing_sent_yet():
            self._ensure_connected()
        assert self._serial is not None

        effective_timeout = timeout if timeout is not None else self._timeout

        with self._lock:
            return self._send_command_locked(command, effective_timeout, wait_for_ok)

    def _send_command_locked(
        self,
        command: str,
        timeout: float,
        wait_for_ok: bool,
    ) -> str:
        """Send command while already holding the lock."""
        assert self._serial is not None

        try:
            # Flush any stale data in the input buffer, but for the firmware's word that it has stopped.
            self._note_a_halt(self._unread())
            self._serial.reset_input_buffer()

            cmd_line = command.strip() + "\n"
            self._serial.write(cmd_line.encode("utf-8"))
            self._serial.flush()
            logger.debug("TX: %s", command.strip())
        except Exception as exc:
            self._connected = False
            raise PrinterError(
                f"Kiln couldn't send the command '{command}': {_plain_words.said(exc)}.",
                cause=exc,
            ) from exc

        if not wait_for_ok:
            return ""

        # Collect response lines until we see "ok" or an error.
        response_lines: list[str] = []
        old_timeout = self._serial.timeout
        self._serial.timeout = timeout
        deadline = time.monotonic() + timeout
        refused_as_unknown = False

        try:
            while time.monotonic() < deadline:
                try:
                    raw = self._serial.readline()
                except Exception as exc:
                    self._connected = False
                    raise PrinterError(
                        f"Kiln sent '{command}' but couldn't read the printer's answer: {_plain_words.said(exc)}.",
                        cause=exc,
                    ) from exc

                if not raw:
                    # Timeout on readline -- check deadline.
                    continue

                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue

                logger.debug("RX: %s", line)
                lower = line.lower()

                if _BUSY_PROCESSING_MARK in lower:
                    deadline = time.monotonic() + timeout
                    continue
                if any(mark in lower for mark in _WAITING_FOR_USER_MARKS):
                    self._waiting_for_user = True
                    raise WaitingForUser(command.strip())

                response_lines.append(line)

                if _UNKNOWN_COMMAND_MARK in lower:
                    refused_as_unknown = True
                    continue
                if lower.startswith("ok"):
                    self._waiting_for_user = False
                    self._halted = self._complaint = None
                    if refused_as_unknown:
                        raise UnsupportedCommand(command.strip())
                    return "\n".join(response_lines)
                if lower.startswith("error:") or lower.startswith("error"):
                    self._note_a_halt(line)
                    self._complaint = _ERROR_MARK_RE.sub("", line).strip()
                    raise PrinterError(f"Firmware error for '{command}': {line}", detail=_ERROR_MARK_RE.sub("", line))
        finally:
            self._serial.timeout = old_timeout

        if refused_as_unknown:
            raise UnsupportedCommand(command.strip())

        raise PrinterError(
            f"Timeout ({timeout}s) waiting for response to '{command}'. Received so far: {' | '.join(response_lines)}"
        )

    def _unread(self) -> str:
        """What the printer has said since the last command."""
        waiting = getattr(self._serial, "in_waiting", 0)
        said = self._serial.read(waiting) if isinstance(waiting, int) and waiting > 0 else b""
        return said.decode("utf-8", errors="replace") if isinstance(said, bytes) else ""

    def _says_it_halted(self, seconds: float) -> bool:
        """Whether the printer says, within *seconds*, that it has halted."""
        until = time.monotonic() + seconds
        said = ""
        with self._lock:
            while self._halted is None and time.monotonic() < until:
                try:
                    said += self._unread()
                except Exception as exc:  # noqa: BLE001 -- a port that cannot be read has said nothing
                    logger.debug("USB port not read after a stop: %s", exc)
                    break
                self._note_a_halt(said)
                if self._halted is None and _TOOK_A_STOP in said.lower():
                    self._halted = _TOLD_TO_HALT
                if self._halted is None:
                    time.sleep(0.05)
        return self._halted is not None

    def _note_a_halt(self, said: str) -> None:
        """Keep the firmware's own reason, the first it gives, when *said* is it stopping itself."""
        if self._halted is None and any(mark in said.lower() for mark in _HALTED_MARKS):
            lines = [_ERROR_MARK_RE.sub("", line).strip() for line in said.splitlines() if _ERROR_MARK_RE.match(line)]
            if lines == [_TOLD_TO_HALT] and self._complaint:
                lines.insert(0, self._complaint)  # it said why, and halted after
            self._halted = " ".join(lines) or said.strip()

    def _send_and_parse(self, command: str) -> dict[str, Any]:
        """Send a G-code command and parse key:value pairs from the response."""
        response = self._send_command(command)
        return self._parse_response(response)

    @staticmethod
    def _parse_response(response: str) -> dict[str, Any]:
        """Extract key:value pairs from a firmware response string."""
        result: dict[str, Any] = {}
        # Parse temperature-style "KEY:VALUE" pairs.
        for token in response.split():
            if ":" in token and not token.startswith("ok"):
                key, _, value = token.partition(":")
                try:
                    result[key] = float(value)
                except ValueError:
                    result[key] = value
        return result

    # ------------------------------------------------------------------
    # Temperature parsing helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_temps(response: str) -> dict[str, float | None]:
        """Parse M105 temperature response into a structured dict."""
        result: dict[str, float | None] = {
            "tool_actual": None,
            "tool_target": None,
            "bed_actual": None,
            "bed_target": None,
        }

        match = _TEMP_RE.search(response)
        if match:
            result["tool_actual"] = float(match.group("tool_actual"))
            result["tool_target"] = float(match.group("tool_target"))

        bed_match = _BED_TEMP_RE.search(response)
        if bed_match:
            result["bed_actual"] = float(bed_match.group("bed_actual"))
            result["bed_target"] = float(bed_match.group("bed_target"))

        return result

    # ------------------------------------------------------------------
    # PrinterAdapter -- state queries
    # ------------------------------------------------------------------

    def read_facts(self) -> dict[str, Any]:
        """A printer on a cable has no address: the port Kiln holds open is what tells silent from gone."""
        return {"backend": "usb", "reachable": self.is_connected}

    def get_state(self) -> PrinterState:
        """Retrieve the current printer state and temperatures."""
        if not self.is_connected:
            if self._emergency_stop_sent:
                return PrinterState(connected=False, state=PrinterStatus.OFFLINE, remedy=_EMERGENCY_STOP_SENT)
            return self._unreachable(PrinterError("The USB port is not open."))

        try:
            temp_response = self._send_command("M105")
        except WaitingForUser:
            return PrinterState(
                connected=True,
                state=PrinterStatus.PAUSED,
                cause=CAUSE_WAITING_FOR_USER,
                remedy=_WAITING_FOR_USER_REMEDY,
            )
        except PrinterError as exc:
            if self._halted is not None:
                return halted_state(
                    emergency_stop_words(then=_CLEARED_BY_POWER) if self._halted == _TOLD_TO_HALT
                    else error_words(self._halted, stopped=True, then=_CLEARED_BY_POWER)
                )
            if "firmware error" in str(exc).lower():
                return PrinterState(connected=True, state=PrinterStatus.ERROR, **error_words(exc.detail))
            return self._unreachable(exc)

        temps = self._parse_temps(temp_response)

        status, job_result = self._card_print()
        return PrinterState(
            connected=True,
            state=status,
            last_job_result=job_result,
            tool_temp_actual=temps.get("tool_actual"),
            tool_temp_target=temps.get("tool_target"),
            bed_temp_actual=temps.get("bed_actual"),
            bed_temp_target=temps.get("bed_target"),
        )

    def _card_print(self) -> tuple[PrinterStatus, JobResult | None]:
        """What the printer says of the print on its card, and how the last one ended.

        Idle is what it says, never what is left when it says nothing.
        """
        unsaid = self._says_its_card
        for _ in range(3):  # asked up to three times, until it answers with a status
            try:
                said = self._send_command("M27")
            except UnsupportedCommand:
                return PrinterStatus.IDLE, None  # it prints from no card
            except PrinterError:
                logger.debug("M27 query failed; whether it is printing is not known", exc_info=True)
                return PrinterStatus.UNKNOWN, None
            counted, words = _SD_PROGRESS_RE.search(said), said.lower()
            if counted or any(known in words for known in (*_NO_CARD_PRINT, *_CARD_PRINT_HELD)):
                break
            unsaid = unsaid or _ABOUT_A_PRINT_RE.search(words) is not None
        else:
            return (PrinterStatus.UNKNOWN if unsaid else PrinterStatus.IDLE), None
        self._says_its_card = True
        if counted is None and any(held in words for held in _CARD_PRINT_HELD):
            return PrinterStatus.PAUSED, None
        current, total = (int(counted.group("current")), int(counted.group("total"))) if counted else (0, 0)
        if current < total:
            return (PrinterStatus.PAUSED if self._paused else PrinterStatus.PRINTING), None
        if total or counted is None:
            self._paused = False
        # The byte counter has reached the file's size: the print is complete
        return PrinterStatus.IDLE, JobResult.COMPLETED if total else None

    def _refuse_on_a_card_print(self, doing: str) -> None:
        """Raise while a print is on the card, or when the printer does not
        say: writing or deleting any file there ends the print."""
        refuse_on_a_print(PrinterState(connected=True, state=self._card_print()[0]), doing)

    def get_job(self) -> JobProgress:
        """Retrieve progress info for the active SD print job."""
        if not self.is_connected:
            return JobProgress()

        try:
            response = self._send_command("M27")
        except PrinterError:
            return JobProgress()

        sd_match = _SD_PROGRESS_RE.search(response)
        if sd_match:
            current = int(sd_match.group("current"))
            total = int(sd_match.group("total"))
            completion = round((current / total) * 100.0, 2) if total > 0 else 0.0
            # How far into the card file the printer has read, and the file's
            # size on the card: kiln.print_progress maps them to a layer of
            # the file Kiln wrote there.
            return JobProgress(
                file_name=self._current_file,
                completion=completion,
                file_position=current if total > 0 else None,
                file_size=total if total > 0 else None,
            )

        return JobProgress(
            file_name=self._current_file,
        )

    def list_files(self) -> list[PrinterFile]:
        """Return a list of files on the SD card."""
        try:
            response = self._send_command("M20", timeout=15.0)
        except PrinterError as exc:
            if "no sd card" in str(exc).lower() or "volume.init" in str(exc).lower():
                raise PrinterError(
                    "No SD card detected. Insert an SD card and try again.",
                    cause=exc,
                ) from exc
            raise

        return self._parse_file_list(response)

    @staticmethod
    def _parse_file_list(response: str) -> list[PrinterFile]:
        """Parse the M20 file listing response."""
        files: list[PrinterFile] = []
        in_list = False

        for line in response.split("\n"):
            stripped = line.strip()
            lower = stripped.lower()

            if "begin file list" in lower:
                in_list = True
                continue
            if "end file list" in lower:
                break
            if not in_list or not stripped:
                continue
            if lower.startswith("ok"):
                continue

            parts = stripped.split()
            name = parts[0]
            size = None
            if len(parts) >= 2:
                with contextlib.suppress(ValueError):
                    size = int(parts[1])

            files.append(
                PrinterFile(
                    name=name,
                    path=name,
                    size_bytes=size,
                )
            )

        return files

    # ------------------------------------------------------------------
    # PrinterAdapter -- file management
    # ------------------------------------------------------------------

    def upload_file(self, file_path: str) -> UploadResult:
        """Write a local G-code file to the printer's card, and prove it arrived.

        No file line is sent until the printer says it is writing to the card
        (one not writing runs each line live).  Lines go numbered, one at a
        time; ``M20`` must then list the file at the size sent (``M23``'s size
        when the list gives none; a size given nowhere keeps the file, said)."""
        abs_path = os.path.abspath(file_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"Local file not found: {abs_path}")

        try:
            commands = _card_commands(abs_path)
        except PermissionError as exc:
            raise PrinterError(
                f"Kiln couldn't read the file {os.path.basename(abs_path)}: {_plain_words.said(exc)}.",
                cause=exc,
            ) from exc
        if not commands:
            raise PrinterError(
                "This file holds no printer commands, so there is nothing to put on the printer's card. "
                "Nothing was sent.",
                code="CARD_FILE_EMPTY_LOCAL",
            )

        filename = self._card_name_for(abs_path)
        self._ensure_connected()
        assert self._serial is not None
        self._refuse_on_a_card_print("put a file on the printer's card")

        with self._lock:
            self._open_card_file_locked(filename)
            started = time.monotonic()
            try:
                self._stream_to_card_locked(commands)
            except PrinterError as exc:
                cleaned = self._abandon_card_file_locked(filename)
                raise PrinterError(
                    f"The printer stopped taking the file partway through, so Kiln stopped the upload of "
                    f"{filename}. Nothing was printed. "
                    + (
                        "Kiln closed the file on the card, removed the part that arrived, and the printer "
                        "takes commands again. Try the upload again; if it stops again, check the USB cable. "
                        if cleaned
                        else "Kiln could not confirm the printer closed the file on its card: turn the "
                        "printer off and on again before using it, then try the upload again. "
                    ),
                    cause=exc,
                    code="CARD_WRITE_INTERRUPTED",
                    detail=getattr(exc, "detail", "") or str(exc),
                ) from exc
            elapsed = time.monotonic() - started
            self._close_card_file_locked(filename)
            size_checked = self._verify_on_card_locked(filename, commands)

        logger.info(
            "Wrote %d lines to the card as %s in %.1f s (%.0f lines/s)",
            len(commands), filename, elapsed, len(commands) / elapsed if elapsed > 0 else 0.0,
        )
        self._card_names[filename] = abs_path

        # The card keeps the file under this name and the start names it
        # so: the slice ledger joins the name back to the slice the file
        # holds, which the sign-off and the print's record read.
        from kiln.monitor_twin import note_uploaded

        note_uploaded(abs_path, filename)
        return UploadResult(
            success=True,
            file_name=filename,
            message=(
                f"Uploaded {fence(filename)} to the printer's card and checked it arrived whole."
                if size_checked
                else (
                    f"Uploaded {fence(filename)} to the printer's card. It is in the card's list of files, but "
                    "this printer does not say how big its files are, so Kiln could not check that all of it "
                    "arrived."
                )
            ),
        )

    def name_on_printer(self, file_name: str) -> str:
        """The card name a file this session uploaded is kept under, for the
        local file's name or path; any other name as given (a card name is
        its own name on the card).  A path answers for that file alone; a
        bare name that several uploaded files share is refused, naming them
        (``CARD_NAME_SHARED``)."""
        given = str(file_name or "")
        card_names = getattr(self, "_card_names", {})
        if given.upper() in {name.upper() for name in card_names}:
            return given
        if os.path.basename(given) != given:
            path = os.path.realpath(os.path.expanduser(given))
            return next((card for card, local in card_names.items() if os.path.realpath(local) == path), given)
        shared = {card: local for card, local in card_names.items() if given and os.path.basename(local) == given}
        if len(shared) > 1:
            kept = " and ".join(f"{fence(local)} (on the card as {fence(card)})" for card, local in shared.items())
            raise PrinterError(
                f"More than one file named {fence(given)} was sent to this printer: {kept}. Kiln did not pick one, "
                "so nothing was started. Give the full path of the one to print, or its name on the card.",
                code="CARD_NAME_SHARED",
            )
        return next(iter(shared), given)

    def _card_name_for(self, abs_path: str) -> str:
        """The card name for *abs_path*: :func:`card_file_name`, made distinct
        from a name this session already stored a different file under."""
        name = card_file_name(abs_path)
        taken = getattr(self, "_card_names", {})
        if taken.get(name, abs_path) == abs_path:
            return name
        base, _, ext = name.partition(".")
        for i in range(1, 1000):
            tag = f"~{i}"
            candidate = f"{base[: 8 - len(tag)]}{tag}.{ext}"
            if taken.get(candidate, abs_path) == abs_path:
                return candidate
        return name

    def _exchange_locked(
        self, line: str, timeout: float, *, done_mark: str = "", grace_s: float = 0.0,
    ) -> tuple[list[str], bool]:
        """Send one line and read the answer up to the printer's ``ok``.

        Returns the lines and whether it answered: an ``ok``, or a line holding
        *done_mark*, after which the read goes on *grace_s* seconds so a
        trailing ``ok`` is not taken as the next command's answer.  Never
        raises for what the printer says (errors and resends are in the lines)."""
        assert self._serial is not None
        try:
            self._serial.write((line.strip() + "\n").encode("utf-8"))
            self._serial.flush()
        except Exception as exc:
            self._connected = False
            raise PrinterError(
                f"Kiln couldn't send to the printer over USB: {_plain_words.said(exc)}.",
                cause=exc,
            ) from exc
        lines: list[str] = []
        deadline = time.monotonic() + timeout
        done = False
        while time.monotonic() < deadline:
            try:
                raw = self._serial.readline()
            except Exception as exc:
                self._connected = False
                raise PrinterError(
                    f"Kiln couldn't read the printer's answer over USB: {_plain_words.said(exc)}.",
                    cause=exc,
                ) from exc
            text = raw.decode("utf-8", errors="replace").strip() if raw else ""
            if not text:
                continue
            lower = text.lower()
            if _BUSY_PROCESSING_MARK in lower:
                deadline = time.monotonic() + timeout
                continue
            lines.append(text)
            if lower.startswith("ok"):
                return lines, True
            if done_mark and not done and done_mark in lower:
                done = True
                deadline = min(deadline, time.monotonic() + grace_s)
        return lines, done

    def _end_card_write_locked(self) -> tuple[list[str], bool]:
        """Send ``M29`` and read its answer: ``(lines, answered)``.

        Marlin 1.1 and newer answer ``Done saving file.`` and then ``ok``;
        Marlin 1.0 answers ``Done saving file.`` alone.  Either is an answer.
        """
        return self._exchange_locked(
            "M29", self._timeout, done_mark=_WRITE_ENDED_MARK, grace_s=_SAVED_OK_GRACE_S,
        )

    def _open_card_file_locked(self, filename: str) -> None:
        """Reset line numbering and ask the printer to open *filename* for
        writing; raise unless it says it is writing to that file.  Every raise
        closes the file first (the line saying it writes may be lost, and a
        printer left writing stores every later command; ``M29`` is ignored by
        one not writing) and says the printer takes commands only if it
        answered that ``M29``."""
        assert self._serial is not None
        with contextlib.suppress(Exception):
            self._serial.reset_input_buffer()
        self._exchange_locked("M110 N0", self._timeout)
        lines, answered = self._exchange_locked(_card_command("M28", filename), self._timeout)
        reply = "\n".join(lines)
        if "writing to file" in reply.lower():
            return
        closed = self._close_after_failed_open_locked(filename)
        takes_commands = " The printer still takes commands." if closed is not None else ""
        if closed == "was_writing":
            message = (
                f"The printer's answer that it was saving {fence(filename)} did not reach Kiln, so Kiln closed "
                "the file and sent none of it; nothing was printed. The printer still takes commands. Another "
                "program connected to this printer's USB port can take its answers: try the upload again, and "
                "if this happens again, close the other program."
            )
            code = "CARD_ANSWER_LOST"
        elif "open failed" in reply.lower():
            message = (
                f"The printer could not create {fence(filename)} on its card, so Kiln sent none of the file and "
                f"nothing was printed.{takes_commands} Check that the card is not full or locked, then try the "
                "upload again."
            )
            code = "CARD_FILE_NOT_OPENED"
        elif not answered:
            message = (
                "The printer did not answer when Kiln asked it to save the file to its card, so Kiln sent "
                "none of the file and nothing was printed. Check the USB cable and that the printer is on, "
                "then try the upload again."
            )
            code = "CARD_NO_ANSWER"
        else:
            message = (
                "The printer did not start saving the file to its card, so Kiln sent none of the file and "
                f"nothing was printed.{takes_commands} Check that a card is in the printer and shows on its "
                "screen, then try the upload again."
            )
            code = "CARD_NOT_WRITING"
        if closed is None:
            message += (
                " If the printer's screen shows it saving a file, turn the printer off and on again before "
                "using it."
            )
        raise PrinterError(message, code=code, detail=_card_command("M28", filename) + ": " + reply[:300])

    def _close_after_failed_open_locked(self, filename: str) -> str | None:
        """Send ``M29`` after an ``M28`` that did not say it was writing.

        ``"was_writing"`` when the printer says it closed a file (the empty
        file it made is removed), ``"not_writing"`` when it answered
        otherwise, ``None`` when it did not answer.
        """
        try:
            lines, answered = self._end_card_write_locked()
        except PrinterError:
            return None
        if any(_WRITE_ENDED_MARK in text.lower() for text in lines):
            with contextlib.suppress(PrinterError):
                self._exchange_locked(_card_command("M30", filename), self._timeout)
            return "was_writing"
        return "not_writing" if answered else None

    def _stream_to_card_locked(self, commands: list[str]) -> None:
        """Send *commands* numbered and checksummed, one at a time, honoring
        resend requests; raise when the printer stops accepting them."""
        index = 0
        resends = 0
        silent = 0
        while index < len(commands):
            number = index + 1
            lines, answered = self._exchange_locked(numbered_line(number, commands[index]), self._timeout)
            resend_to = None
            for text in lines:
                match = _RESEND_RE.match(text)
                if match:
                    resend_to = int(match.group("line"))
            if resend_to is not None:
                resends += 1
                if resends > _MAX_UPLOAD_RESENDS or not 1 <= resend_to <= number + 1:
                    raise PrinterError(
                        "The printer kept asking for lines again.",
                        detail=f"at line {number} of {len(commands)}, {resends} resends: {' | '.join(lines)[:300]}",
                    )
                silent = 0
                index = resend_to - 1
                continue
            if not answered:
                silent += 1
                if silent >= _MAX_SILENT_LINES:
                    raise PrinterError(
                        "The printer stopped answering.",
                        detail=f"at line {number} of {len(commands)}: {' | '.join(lines)[:300]}",
                    )
                continue  # the same line again; a printer that had it asks for the next
            if any(_WRITE_ENDED_MARK in text.lower() for text in lines):
                raise PrinterError(
                    "The printer stopped saving before the end of the file.",
                    detail=f"at line {number} of {len(commands)}: {' | '.join(lines)[:300]}",
                )
            if any(text.lower().startswith("error") for text in lines):
                raise PrinterError(
                    "The printer reported an error while saving.",
                    detail=f"at line {number} of {len(commands)}: {' | '.join(lines)[:300]}",
                )
            silent = 0
            index += 1

    def _close_card_file_locked(self, filename: str) -> None:
        """Close the card file with ``M29`` and reset the line numbering."""
        lines, answered = self._end_card_write_locked()
        with contextlib.suppress(PrinterError):
            self._exchange_locked("M110 N0", self._timeout)
        if not answered:
            raise PrinterError(
                f"The printer did not confirm it finished saving {filename} to its card. Nothing was printed. "
                "Turn the printer off and on again before using it, then try the upload again.",
                code="CARD_WRITE_NOT_CLOSED",
                detail=" | ".join(lines)[:300],
            )

    def _abandon_card_file_locked(self, filename: str) -> bool:
        """After a failed write: close the file, remove it and reset the
        numbering.  Whether the printer answered every step."""
        steps = ("M29", _card_command("M30", filename), "M110 N0")
        answered_all = True
        for step in steps:
            try:
                if step == "M29":
                    _lines, answered = self._end_card_write_locked()
                else:
                    _lines, answered = self._exchange_locked(step, self._timeout)
            except PrinterError:
                answered = False
            answered_all = answered_all and answered
        return answered_all

    def _verify_on_card_locked(self, filename: str, commands: list[str]) -> bool:
        """Require *filename* in the card's listing, sized between its lines
        with one-byte and with two-byte endings (a listing with no sizes,
        Marlin 1.0, is checked against ``M23``'s size).  Returns whether the
        size was checked: a size reported nowhere never removes the file, only
        a size known to be wrong does."""
        least = sum(len(text.encode("utf-8")) + 1 for text in commands)
        most = least + len(commands)
        lines, answered = self._exchange_locked("M20", 15.0)
        files = {f.name.upper(): f for f in self._parse_file_list("\n".join(lines))}
        stored = files.get(filename.upper())
        size = stored.size_bytes if stored is not None else None
        if stored is not None and size is None:
            size = self._size_when_opened_locked(filename)
            if size is None:
                return False
        if stored is not None and size is not None and least <= size <= most:
            return True
        if stored is None:
            reason = "the card's list of files does not show it"
        elif not size:
            reason = "the card shows it empty"
        else:
            reason = "the card holds a different amount than Kiln sent"
        if stored is not None:
            with contextlib.suppress(PrinterError):
                self._exchange_locked(_card_command("M30", filename), self._timeout)
        raise PrinterError(
            f"The upload of {filename} did not arrive on the printer's card: {reason}. Nothing was printed. "
            "Try the upload again; if it fails again, check the card in the printer.",
            code="CARD_UPLOAD_NOT_STORED",
            detail=(
                f"listing answered={answered}, size={size}, expected {least}..{most} bytes "
                f"for {len(commands)} lines"
            ),
        )

    def _size_when_opened_locked(self, filename: str) -> int | None:
        """The size the printer reports for *filename* when it opens it
        (``M23`` answers ``File opened: NAME Size: N``), or ``None`` when it
        reports none.  Opening a file selects it and starts nothing."""
        try:
            lines, _answered = self._exchange_locked(_card_command("M23", filename), self._timeout)
        except PrinterError:
            return None
        opened = _FILE_OPENED_RE.search("\n".join(lines))
        return int(opened.group("size")) if opened is not None else None

    # ------------------------------------------------------------------
    # PrinterAdapter -- file deletion
    # ------------------------------------------------------------------

    def delete_file(self, file_path: str) -> bool:
        """Delete a G-code file from the SD card."""
        self._refuse_on_a_card_print("delete a file from the printer's card")
        self._send_command(_card_command("M30", file_path))
        return True

    # Prints start from the SD card and Marlin cannot send a stored file
    # back, so read-back stays the base one (read_back.NO_READ_BACK); the
    # M20 size is no identity, since uploads send trimmed command lines.

    # ------------------------------------------------------------------
    # PrinterAdapter -- print control
    # ------------------------------------------------------------------

    def _start_print_impl(self, file_name: str, **_kwargs: Any) -> PrintResult:
        """Begin printing a file from the card, a local file by its card name
        (:meth:`name_on_printer`).  ``M24`` is sent only after ``M23`` says the
        file opened with a size above zero; a file that did not open, an
        empty one, or a name several files share is refused and nothing starts."""
        try:
            file_name = self.name_on_printer(file_name)
        except PrinterError as exc:
            return CodedPrintResult(
                success=False, message=_plain_words.sentence(exc), start_withheld=True, code="CARD_NAME_SHARED",
            )
        reply = self._send_command(_card_command("M23", file_name))
        opened = _FILE_OPENED_RE.search(reply)
        if opened is None or "open failed" in reply.lower():
            return CodedPrintResult(
                success=False,
                message=(
                    f"The printer could not open {fence(file_name)} on its card, so nothing was started. "
                    "Check the name in the printer's list of files, or upload the file again."
                ),
                start_withheld=True,
                code="CARD_FILE_NOT_OPENED",
            )
        if int(opened.group("size")) == 0:
            return CodedPrintResult(
                success=False,
                message=(
                    f"{fence(file_name)} is empty on the printer's card, so nothing was started. "
                    "Upload the file again, then start it."
                ),
                start_withheld=True,
                code="CARD_FILE_EMPTY",
            )
        self._send_command("M24")
        self._current_file = file_name
        return PrintResult(
            success=True,
            message=f"Started printing {fence(file_name)} from SD card.",
        )

    def cancel_print(self) -> PrintResult:
        """Cancel the currently running SD print."""
        try:
            self._send_command("M524")
        except UnsupportedCommand:
            return self._stop_without_abort()

        self._current_file = None
        self._paused = False
        return PrintResult(
            success=True,
            message="Print cancelled.",
        )

    def _stop_without_abort(self) -> PrintResult:
        """Hold a print this firmware cannot abort: pause it, heaters off."""
        try:
            self._send_command("M25")
        except PrinterError:
            return CodedPrintResult(
                success=False,
                message=(
                    "This printer's firmware cannot abort a print over USB, and Kiln could not pause it "
                    "either, so the print may still be printing. Press Stop print on the printer's screen, "
                    "or switch the printer off if that is not safe to wait for."
                ),
                code="CANCEL_UNSUPPORTED_NOT_PAUSED",
            )
        # The job is held: still loaded, still the current one.
        self._paused = True

        stuck = []
        for command, heater in (("M104 S0", "hotend"), ("M140 S0", "bed")):
            try:
                self._send_command(command)
            except PrinterError:
                stuck.append(heater)
        if stuck:
            return CodedPrintResult(
                success=False,
                message=(
                    "This printer's firmware cannot abort a print over USB. Kiln paused it, but switching "
                    f"the {' and '.join(stuck)} heater off failed, so the heaters may still be on; turn "
                    "them off at the printer and press Stop print on the printer's screen to end it."
                ),
                code="CANCEL_UNSUPPORTED_PAUSED_INSTEAD",
            )
        return CodedPrintResult(
            success=False,
            message=(
                "This printer's firmware cannot abort a print over USB. Kiln paused it and switched the "
                "heaters off; press Stop print on the printer's screen to end it."
            ),
            code="CANCEL_UNSUPPORTED_PAUSED_INSTEAD",
        )

    def pause_print(self) -> PrintResult:
        """Pause the currently running SD print."""
        self._send_command("M25")
        self._paused = True
        return PrintResult(
            success=True,
            message="Print paused.",
        )

    def resume_print(self, *, force: bool = False, hardware_confirmed: bool = False) -> PrintResult:
        """Resume a paused SD print — OVERRIDE of the base template."""
        waiting = hardware_stop_waiting(self)
        if waiting is not None and not hardware_confirmed:
            from kiln.hardware_stops import refusal_message

            return HardwareStopRefusal(success=False, message=refusal_message(waiting), hardware=waiting)
        if self._waiting_for_user:
            still_waiting = self._refusal_while_waiting_for_user()
            if still_waiting is not None:
                return still_waiting
        if not (self._paused or force):
            return self._no_paused_print_result()
        refusal, _reheated = reheat_before_resume(self)
        if refusal is not None:
            return refusal
        result = self._resume_print_impl()
        if waiting is not None and result.success:
            from kiln.hardware_stops import note_resumed

            note_resumed(self, waiting)
        return result

    def _refusal_while_waiting_for_user(self) -> PrintResult | None:
        """The refusal to give while the printer waits for a click, or ``None``."""
        try:
            self._send_command("M105")
        except WaitingForUser:
            return CodedPrintResult(
                success=False,
                message=(
                    "Kiln cannot release this wait over USB: the file told the printer to stop and wait "
                    "for a click, and it reads no commands until it gets one. Press the knob or Resume "
                    "on the printer to continue the print."
                ),
                code="WAITING_FOR_CLICK_ON_PRINTER",
            )
        return None

    def _resume_print_impl(self) -> PrintResult:
        """Resume a previously paused SD print."""
        self._send_command("M24")
        self._paused = False
        return PrintResult(
            success=True,
            message="Print resumed.",
        )

    #: How long the printer has to say it halted.
    _STOP_WAIT_S: ClassVar[float] = 3.0

    def emergency_stop(self) -> PrintResult:
        """Perform an immediate emergency stop: ``M112``, then the printer's
        own word that it has halted, waited on for :attr:`_STOP_WAIT_S`.  A
        stop it says nothing of is not a success, and nothing about the print
        is changed.  A port that could not be opened or written to raises
        :class:`PrinterError` (``EMERGENCY_STOP_NOT_SENT``)."""
        try:
            self._send_command("M112", wait_for_ok=False)
        except PrinterError as exc:
            # Nothing is read back, so a failure here is a write that did not happen.
            self._connected = False
            raise PrinterError(
                "Kiln could not send the emergency stop to the printer over USB. Stop it at the machine now, "
                "with its own screen or its power switch.",
                cause=exc,
                code="EMERGENCY_STOP_NOT_SENT",
                detail=_plain_words.detail_of(exc),
            ) from exc

        if not self._says_it_halted(self._STOP_WAIT_S):
            return PrintResult(
                success=False,
                message=(
                    "Kiln sent the emergency stop over USB, but the printer has not said it stopped. Stop it at the "
                    "machine now, with its own screen or its power switch."
                ),
            )

        self._current_file = None
        self._paused = False
        self._connected, self._emergency_stop_sent = False, True
        return PrintResult(
            success=True,
            message="Emergency stop triggered (M112 sent). Printer will need to be reset.",
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- temperature control
    # ------------------------------------------------------------------

    def set_tool_temp(self, target: float) -> CommandVerdict:
        """Set the hotend target temperature in degrees Celsius."""
        self._validate_temp(target, _MAX_HOTEND_TEMP, "Hotend")
        self._send_command(f"M104 S{int(target)}")
        return CommandVerdict.accepted_only(
            f"Hotend target {int(target)}°C: the firmware answered ok. The resulting state is not "
            "read back on this call — read printer_status to confirm.",
            corroboration="firmware_ok",
        )

    def set_bed_temp(self, target: float) -> CommandVerdict:
        """Set the heated-bed target temperature in degrees Celsius."""
        self._validate_temp(target, _MAX_BED_TEMP, "Bed")
        self._send_command(f"M140 S{int(target)}")
        return CommandVerdict.accepted_only(
            f"Bed target {int(target)}°C: the firmware answered ok. The resulting state is not "
            "read back on this call — read printer_status to confirm.",
            corroboration="firmware_ok",
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- G-code
    # ------------------------------------------------------------------

    def clear_error(self) -> PrintResult:
        """Restart Marlin after it has stopped with an error, with ``M999``, which one that has halted does not hear."""
        if self._halted is not None:
            return PrintResult(
                success=False,
                message=(
                    "The printer has halted, and takes no commands until it is turned off and on again. "
                    "Kiln sent nothing."
                ),
            )
        self.send_gcode(["M999"])
        return PrintResult(
            success=True,
            message=(
                "Sent M999 to restart the firmware. Re-read `printer_status` to "
                "confirm it came back ready."
            ),
        )

    def send_gcode(self, commands: list[str]) -> CommandVerdict:
        """Send one or more G-code commands to the printer."""
        commands = self._gcode_lines(commands)
        for cmd in commands:
            self._send_command(cmd)
        return CommandVerdict.accepted_only(
            f"{len(commands)} G-code line(s): the firmware answered ok. The resulting state is not "
            "read back on this call — read printer_status to confirm.",
            corroboration="firmware_ok",
        )

    # ------------------------------------------------------------------
    # Fan control
    # ------------------------------------------------------------------

    def set_fan(self, node: str, percent: int) -> CommandVerdict:
        """Set the part-cooling fan speed via ``M106``/``M107`` G-code."""
        speed = self._validate_part_fan(node, percent)
        return self.send_gcode([f"M106 S{speed}" if speed else "M107"])

    def skip_objects(self, object_ids: list[int]) -> CommandVerdict:
        """Abandon objects on a live multi-object print via ``M486``."""
        if not object_ids:
            raise PrinterError("`skip_objects` requires at least one object id.")
        try:
            ids = [int(x) for x in object_ids]
        except (TypeError, ValueError) as exc:
            raise PrinterError("The objects to skip must be given as whole-number ids.") from exc
        return self.send_gcode([f"M486 P{i}" for i in ids])

    # ------------------------------------------------------------------
    # PrinterAdapter -- calibration
    # ------------------------------------------------------------------

    def run_calibration(self, *, options: list[str] | None = None) -> PrintResult:
        """Run calibration routines via raw G-code over the serial link."""
        if options is None:
            options = ["bed_leveling"]

        supported = {"bed_leveling", "all"}
        unsupported = [opt for opt in options if opt not in supported]
        if unsupported:
            return PrintResult(
                success=False,
                message=(
                    f"Calibration option(s) {', '.join(repr(o) for o in unsupported)} "
                    "not supported over serial. Only `bed_leveling` is available."
                ),
            )

        from kiln.level_bed import level_bed

        outcome = level_bed(self, home_first=True)
        return PrintResult(success=outcome.leveled, message=outcome.message, verdict=outcome.verdict)

    def ask_printer(self, command: str) -> str | None:
        """The printer's reply to one command."""
        try:
            return self._send_command(command)
        except UnsupportedCommand:
            return ""

    # ------------------------------------------------------------------
    # PrinterAdapter -- printer identity self-report (optional)
    # ------------------------------------------------------------------

    def get_printer_info(self) -> PrinterInfo | None:
        """The printer's self-reported model, for telemetry and display."""
        machine = (self._machine_type or "").strip()
        if not machine:
            return None
        key = canonical_model_key(machine)
        return PrinterInfo(model=key or machine, raw_model=machine, source="m115")

    def get_identity_channels(self) -> dict[str, str]:
        """The single M115 channel, when it identified anything."""
        info = self.get_printer_info()
        return {"m115_machine_type": info.model} if info and info.model else {}

    # ------------------------------------------------------------------
    # PrinterAdapter -- what the machine says about its own motion
    # ------------------------------------------------------------------

    def _read_machine_motion_source(self) -> tuple[str, Any] | None:
        """The firmware's own M115 / M211 / M119 reports, for the motion gate."""
        from kiln.printers.marlin_report import read_marlin_motion_report

        state = self.get_state()
        if state.state in (PrinterStatus.PRINTING, PrinterStatus.PAUSED):
            return None
        report = read_marlin_motion_report(
            lambda cmd: self._send_command(cmd, timeout=min(self._timeout, 3.0)),
        )
        return None if report is None else ("marlin_report", report)

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    def get_firmware_status(self) -> FirmwareStatus | None:
        """Query firmware version via ``M115``."""
        try:
            response = self._send_command("M115")
        except PrinterError:
            return None

        fw_name = "Unknown"
        fw_version = "Unknown"

        name_match = _FIRMWARE_RE.search(response)
        if name_match:
            fw_name = name_match.group("name")

        ver_match = _FIRMWARE_VER_RE.search(response)
        if ver_match:
            fw_version = ver_match.group("version")

        return FirmwareStatus(
            busy=False,
            components=[
                FirmwareComponent(
                    name=fw_name,
                    current_version=fw_version,
                    component_type="firmware",
                ),
            ],
            updates_available=0,
        )

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    def get_tool_position(self) -> dict[str, float] | None:
        """Return current tool position via ``M114``."""
        try:
            response = self._send_command("M114")
        except PrinterError:
            return None

        result: dict[str, float] = {}
        for axis in ("X", "Y", "Z", "E"):
            match = re.search(rf"{axis}:(-?[\d.]+)", response)
            if match:
                result[axis.lower()] = float(match.group(1))

        return result if result else None

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    def firmware_resume_print(
        self,
        *,
        z_height_mm: float,
        hotend_temp_c: float,
        bed_temp_c: float,
        file_name: str,
        layer_number: int | None = None,
        fan_speed_pct: float = 100.0,
        flow_rate_pct: float = 100.0,
        prime_length_mm: float = 30.0,
        z_clearance_mm: float = 2.0,
    ) -> PrintResult:
        """Send Marlin M413 power-loss recovery positioning G-code."""
        # -- parameter validation ------------------------------------------
        if z_height_mm <= 0:
            raise PrinterError(f"`z_height_mm` must be above 0, not {z_height_mm}.")
        if hotend_temp_c <= 0:
            raise PrinterError(f"Hotend temperature must be > 0\u00b0C, got {hotend_temp_c}\u00b0C.")
        self._validate_temp(hotend_temp_c, _MAX_HOTEND_TEMP, "Hotend")
        self._validate_temp(bed_temp_c, _MAX_BED_TEMP, "Bed")
        if prime_length_mm < 0:
            raise PrinterError(f"`prime_length_mm` must be 0 or more, not {prime_length_mm}.")
        if z_clearance_mm <= 0 or z_clearance_mm > 10:
            raise PrinterError(f"`z_clearance_mm` must be above 0 and at most 10, not {z_clearance_mm}.")

        commands = firmware_resume_commands(
            z_height_mm=z_height_mm,
            hotend_temp_c=hotend_temp_c,
            bed_temp_c=bed_temp_c,
            fan_speed_pct=fan_speed_pct,
            flow_rate_pct=flow_rate_pct,
            prime_length_mm=prime_length_mm,
            z_clearance_mm=z_clearance_mm,
            height_limit_mm=resume_height_limit(self),
        )

        self.send_gcode(commands)

        layer_info = f" at layer {layer_number}" if layer_number is not None else ""
        return PrintResult(
            success=True,
            message=(
                f"{resume_height_line(z_height_mm, z_clearance_mm)} "
                f"Firmware resume positioning complete for {fence(file_name)}{layer_info}. "
                f"Z={z_height_mm}mm, hotend={hotend_temp_c}\u00b0C, bed={bed_temp_c}\u00b0C. "
                f"Printer is positioned and ready \u2014 start the resume file via `start_print`."
            ),
        )

    # ------------------------------------------------------------------
    # Dunder helpers
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Filament handling — the shared G-code sequence
    # ------------------------------------------------------------------

    def _load_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        """Heat, then feed ``length_mm`` — the manual-load the firmware's own Extrude button performs."""
        return self._gcode_filament_move(
            plan,
            signed_length_mm=float(plan.length_mm or DEFAULT_LOAD_LENGTH_MM),
            mechanism="serial_gcode",
        )

    def _unload_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        """Heat, then retract ``length_mm`` to free the melt zone."""
        return self._gcode_filament_move(
            plan,
            signed_length_mm=-float(plan.length_mm or DEFAULT_UNLOAD_LENGTH_MM),
            mechanism="serial_gcode",
        )

    def _purge_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        """Heat, then extrude ``length_mm`` — the clog test."""
        return self._gcode_filament_move(
            plan,
            signed_length_mm=float(plan.length_mm or DEFAULT_PURGE_LENGTH_MM),
            mechanism="serial_gcode",
        )

    def __repr__(self) -> str:
        return f"<SerialPrinterAdapter port={self._port!r}>"
