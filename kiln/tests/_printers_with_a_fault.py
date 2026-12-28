"""A printer on loopback for every make Kiln drives, whose fault can start, stop or change.

:func:`printer` opens the make's own door and answers it the way the printer
does: OctoPrint, Moonraker, Creality and Prusa Link over HTTP with a key, a
Duet board at ``rr_connect`` with a password, an Elegoo printer over its
WebSocket, a Bambu printer over MQTT with TLS and an access code, and a USB
printer on a stand-in for the serial port.

``mood`` is what the printer does to whoever asks, and :meth:`becomes` changes
it while Kiln stays set up on the printer:

``WELL``
    takes the credential in ``takes`` and answers a status read;
``REFUSES``
    answers, and turns down every credential;
``FULL``
    answers, and says it has no connection free;
``HANGS_UP``
    takes the connection and drops it before a word is said;
``SILENT``
    takes the connection and never answers on it;
``MUTE``
    lets Kiln in and never sends its status;
``OFF``
    nothing answers at its address.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import socket
import ssl
import struct
import sys
import threading
import time
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

WELL, REFUSES, FULL, HANGS_UP = "well", "refuses", "full", "hangs up"
SILENT, MUTE, OFF = "silent", "mute", "off"

RIGHT = "right-one"
WRONG = "wrong-one"
SERIAL = "01P00A123456789"
#: How long Kiln waits for a printer that answers, and for one that never will.
PATIENT_S, IMPATIENT_S = 5.0, 0.3


class Printer:
    """One printer's door on a loopback port of its own."""

    def __init__(self, mood: str = WELL, takes: str = RIGHT) -> None:
        self.mood, self.takes = mood, takes
        self.port = 0
        self._held: list[Any] = []
        self._listener: socket.socket | None = None
        self._listen()
        if mood == OFF:
            self._shut()

    @property
    def host(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def becomes(self, mood: str) -> None:
        """Do *mood* from now on, to a caller already connected too."""
        self.mood = mood
        self._shut()
        if mood != OFF:
            self._listen()

    def close(self) -> None:
        self._shut()

    def _listen(self) -> None:
        listener = socket.create_server(("127.0.0.1", self.port))
        listener.settimeout(0.05)
        self.port = listener.getsockname()[1]
        self._listener = listener
        self._accepting = threading.Thread(target=self._accept, args=(listener,), daemon=True)
        self._accepting.start()

    def _shut(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
            # A thread waiting on the listener keeps its port taken until the
            # wait ends, so the port is free, and nothing more is let in, only
            # once that thread is done.
            self._accepting.join()
        held, self._held = self._held, []
        for conn in held:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                conn.close()

    def _accept(self, listener: socket.socket) -> None:
        while self._listener is listener:
            try:
                conn, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.settimeout(None)
            if self.mood == HANGS_UP:
                conn.close()
                continue
            self._held.append(conn)
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn: socket.socket) -> None:
        with contextlib.suppress(OSError, EOFError, ValueError, IndexError):
            self.serve(conn)
        with contextlib.suppress(OSError):
            conn.close()

    def serve(self, conn: Any) -> None:
        raise NotImplementedError


def _read(conn: Any, count: int) -> bytes:
    out = b""
    while len(out) < count:
        part = conn.recv(count - len(out))
        if not part:
            raise EOFError
        out += part
    return out


# ---------------------------------------------------------------------------
# The makes that answer over HTTP
# ---------------------------------------------------------------------------


def _octoprint(path: str) -> dict:
    if path != "/api/printer":
        return {}
    return {
        "state": {"text": "Operational", "flags": {"operational": True, "ready": True}},
        "temperature": {"tool0": {"actual": 25.0, "target": 0.0}, "bed": {"actual": 24.0, "target": 0.0}},
    }


def _moonraker(path: str) -> dict:
    return {"result": {
        "/server/info": {"klippy_state": "ready", "klippy_connected": True, "components": []},
        "/printer/info": {"state": "ready", "software_version": "v0.12.0"},
        "/printer/objects/list": {"objects": ["extruder", "heater_bed"]},
        "/printer/objects/query": {"status": {
            "extruder": {"temperature": 25.0, "target": 0.0},
            "heater_bed": {"temperature": 24.0, "target": 0.0},
            "print_stats": {"state": "standby"},
        }},
    }.get(path, {})}


def _prusalink(path: str) -> dict:
    if path != "/api/v1/status":
        return {}
    return {"printer": {
        "state": "IDLE", "temp_nozzle": 25.0, "target_nozzle": 0.0, "temp_bed": 24.0, "target_bed": 0.0,
    }}


class OverHttp(Printer):
    """OctoPrint, Moonraker, Creality or Prusa Link: a key in ``X-Api-Key``."""

    def __init__(self, answers: Callable[[str], dict], turned_down: int, **settings: Any) -> None:
        self._answers, self._turned_down = answers, turned_down
        super().__init__(**settings)

    def serve(self, conn: Any) -> None:
        head = b""
        while b"\r\n\r\n" not in head:
            head += _read(conn, 1)
        if self.mood == SILENT:
            _read(conn, 1)
        first, *lines = head.decode("latin-1").split("\r\n")
        sent = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines)}
        status, body = self.answer(first.split(" ")[1], sent)
        raw = json.dumps(body).encode()
        conn.sendall(
            f"HTTP/1.1 {status} Answered\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n".encode() + raw
        )

    def answer(self, target: str, sent: dict[str, str]) -> tuple[int, dict]:
        if self.mood == REFUSES or sent.get("x-api-key", "") != self.takes:
            return self._turned_down, {"error": {"code": self._turned_down, "message": "Unauthorized"}}
        return 200, self._answers(urlparse(target).path)


class DuetBoard(OverHttp):
    """A Duet board: a password at ``rr_connect``, and a few sessions."""

    def __init__(self, **settings: Any) -> None:
        super().__init__(lambda _path: {}, 401, **settings)

    def answer(self, target: str, sent: dict[str, str]) -> tuple[int, dict]:
        url = urlparse(target)
        asked = parse_qs(url.query)
        if url.path == "/rr_connect":
            if self.mood == FULL:
                return 200, {"err": 2}
            if self.mood == REFUSES or asked.get("password", [""])[0] != self.takes:
                return 200, {"err": 1}
            return 200, {"err": 0, "sessionTimeout": 8000, "boardType": "duet3mini", "apiLevel": 1}
        if self.mood != WELL:
            return 401, {}
        key = asked.get("key", [""])[0]
        return 200, {"key": key, "flags": "", "result": {
            "state.status": "idle",
            "heat": {"bedHeaters": [0], "chamberHeaters": [], "heaters": [
                {"current": 24.0, "active": 0, "state": "off"}, {"current": 25.0, "active": 0, "state": "off"},
            ]},
        }.get(key)}


# ---------------------------------------------------------------------------
# Elegoo
# ---------------------------------------------------------------------------


class ElegooPrinter(Printer):
    """An Elegoo printer's WebSocket, which asks nobody who they are."""

    host = "127.0.0.1"

    def serve(self, conn: Any) -> None:
        head = b""
        while b"\r\n\r\n" not in head:
            head += _read(conn, 1)
        if self.mood == SILENT:
            _read(conn, 1)
        key = next(
            line.split(":", 1)[1].strip()
            for line in head.decode("latin-1").split("\r\n") if line.lower().startswith("sec-websocket-key")
        )
        accept = base64.b64encode(hashlib.sha1(f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode()).digest())
        conn.sendall(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n"
        )
        while True:
            _, length = _read(conn, 2)
            size = length & 127
            if size == 126:
                size = struct.unpack(">H", _read(conn, 2))[0]
            mask, masked = _read(conn, 4), _read(conn, size)
            if self.mood == MUTE:
                continue
            asked = json.loads(bytes(byte ^ mask[at % 4] for at, byte in enumerate(masked)))
            status = json.dumps({"Data": {"MainboardID": SERIAL, "RequestID": asked["Data"]["RequestID"], "Status": {
                "CurrentStatus": [0], "TempOfNozzle": 25.0, "TempOfNozzleTarget": 0,
                "TempOfHotbed": 24.0, "TempOfHotbedTarget": 0,
            }}}).encode()
            conn.sendall(b"\x81" + bytes([126]) + struct.pack(">H", len(status)) + status)


# ---------------------------------------------------------------------------
# Bambu
# ---------------------------------------------------------------------------


def _field(body: bytes, at: int) -> tuple[bytes, int]:
    size = struct.unpack(">H", body[at:at + 2])[0]
    return body[at + 2:at + 2 + size], at + 2 + size


def _length(count: int) -> bytes:
    out = b""
    while True:
        count, digit = divmod(count, 128)
        out += bytes([digit | 128 if count else digit])
        if not count:
            return out


class BambuPrinter(Printer):
    """A Bambu printer's status door: MQTT over TLS.

    With *watched_only* it lets Kiln in and sends its status, and turns down
    every command it is sent.
    ``asked`` holds every command it was sent and ``status`` what it reports.
    """

    host = "127.0.0.1"
    _SIGN_IN = {WELL: 0, MUTE: 0, FULL: 3, REFUSES: 5}

    def __init__(self, folder: Path, *, watched_only: bool = False, **settings: Any) -> None:
        from ._loopback_bambu_ftps import server_tls_context

        folder.mkdir(parents=True, exist_ok=True)
        self._tls = server_tls_context(folder)
        self._watched_only = watched_only
        self.asked: list[dict[str, Any]] = []
        self.status: dict[str, Any] = {
            "command": "push_status", "msg": 0, "sequence_id": "1", "gcode_state": "IDLE", "mc_percent": 0,
            "nozzle_temper": 25.0, "nozzle_target_temper": 0, "bed_temper": 24.0, "bed_target_temper": 0,
            "print_error": 0, "hms": [], "ams": {"ams": []}, "layer_num": 0, "total_layer_num": 0,
            "subtask_name": "", "gcode_file": "",
        }
        super().__init__(**settings)

    def serve(self, conn: Any) -> None:
        with self._tls.wrap_socket(conn, server_side=True, suppress_ragged_eofs=True) as secure:
            self._held.append(secure)
            while self._packet(secure):
                pass

    def _packet(self, conn: ssl.SSLSocket) -> bool:
        kind = _read(conn, 1)[0] >> 4
        size = shift = 0
        while True:
            byte = _read(conn, 1)[0]
            size |= (byte & 127) << shift
            shift += 7
            if not byte & 128:
                break
        body = _read(conn, size)
        if kind == 1:  # CONNECT
            if self.mood == SILENT:
                return True
            said = self._sign_in(body)
            conn.sendall(bytes([0x20, 2, 0, said]))
            return said == 0
        if kind == 8:  # SUBSCRIBE
            conn.sendall(bytes([0x90, 3]) + body[:2] + b"\x00")
        elif kind == 12:  # PINGREQ
            conn.sendall(b"\xd0\x00")
        elif kind == 3:  # PUBLISH
            topic, at = _field(body, 0)
            if topic == f"device/{SERIAL}/request".encode() and self.mood != MUTE:
                self._asked(conn, json.loads(body[at:]))
        return kind != 14  # DISCONNECT

    def _sign_in(self, body: bytes) -> int:
        _, at = _field(body, 0)
        flags = body[at + 1]
        _, at = _field(body, at + 4)
        if flags & 4:
            _, at = _field(body, at)
            _, at = _field(body, at)
        user, at = _field(body, at) if flags & 128 else (b"", at)
        code, at = _field(body, at) if flags & 64 else (b"", at)
        if self.mood in (WELL, MUTE) and (user != b"bblp" or code.decode() != self.takes):
            return self._SIGN_IN[REFUSES]
        return self._SIGN_IN[self.mood]

    def _asked(self, conn: ssl.SSLSocket, message: dict[str, Any]) -> None:
        for section, command in message.items():
            if not isinstance(command, dict):
                continue
            if section in ("pushing", "info"):
                self._say(conn, {"print": self.status})
                continue
            self.asked.append(command)
            if self._watched_only:
                self._say(conn, {section: {
                    **command, "result": "failed", "reason": "mqtt message verify failed", "err_code": 84033543,
                }})
            else:
                self._say(conn, {section: {**command, "result": "success", "reason": "success"}})

    def _say(self, conn: ssl.SSLSocket, message: dict[str, Any]) -> None:
        topic = f"device/{SERIAL}/report".encode()
        body = struct.pack(">H", len(topic)) + topic + json.dumps(message).encode()
        conn.sendall(b"\x30" + _length(len(body)) + body)


# ---------------------------------------------------------------------------
# A printer on a USB cable
# ---------------------------------------------------------------------------


class UsbPrinter:
    """The serial port of a printer on a cable, in place of ``pyserial``."""

    host = "/dev/ttyUSB0"

    def __init__(self, monkeypatch, mood: str = WELL) -> None:
        self.mood = mood
        outer = self

        class SerialException(OSError):
            pass

        class Serial:
            def __init__(self, **_settings: Any) -> None:
                if outer.mood == OFF:
                    raise SerialException("could not open port: no such file or directory")
                self.is_open, self.timeout = True, 0.1
                self._lines = [b"start\n"]

            def reset_input_buffer(self) -> None:
                self._lines = []

            def write(self, raw: bytes) -> None:
                if outer.mood == OFF:
                    raise SerialException("write failed: device not configured")
                if outer.mood == WELL:
                    self._lines = [b"ok T:25.0 /0.0 B:24.0 /0.0\n" if raw.startswith(b"M105") else b"ok\n"]

            def flush(self) -> None:
                pass

            def readline(self) -> bytes:
                if self._lines:
                    return self._lines.pop(0)
                time.sleep(0.02)
                return b""

            def close(self) -> None:
                self.is_open = False

        port = types.ModuleType("serial")
        port.Serial, port.SerialException = Serial, SerialException  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "serial", port)

    def becomes(self, mood: str) -> None:
        self.mood = mood

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Setting Kiln up on one
# ---------------------------------------------------------------------------


def printer(make: str, monkeypatch, folder: Path, *, mood: str = WELL, **settings: Any) -> Any:
    """A printer of *make* (the name Kiln's adapter for it has) in *mood*."""
    if make == "SerialPrinterAdapter":
        return UsbPrinter(monkeypatch, mood)
    if make == "BambuAdapter":
        machine: Printer = BambuPrinter(folder, mood=mood, **settings)
        monkeypatch.setattr("kiln.printers.bambu._MQTT_PORT", machine.port)
        monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(folder / "pins.json"))
        return machine
    if make == "ElegooAdapter":
        machine = ElegooPrinter(mood=mood, **settings)
        monkeypatch.setattr("kiln.printers.elegoo._WS_PORT", machine.port)
        return machine
    if make == "DuetAdapter":
        return DuetBoard(mood=mood, **settings)
    answers, turned_down = {
        "OctoPrintAdapter": (_octoprint, 403),
        "MoonrakerAdapter": (_moonraker, 401),
        "CrealityAdapter": (_moonraker, 401),
        "PrusaLinkAdapter": (_prusalink, 401),
    }[make]
    return OverHttp(answers, turned_down, mood=mood, **settings)


def waits(adapter: Any, seconds: float) -> None:
    """Have *adapter* wait *seconds* for an answer from now on."""
    adapter._timeout = seconds
    if hasattr(adapter, "_backend"):
        adapter._backend._timeout = seconds


def kiln_set_up_on(make: str, machine: Any, credential: str = RIGHT) -> Any:
    """Kiln's own adapter for *make*, set up on *machine* with *credential* saved."""
    import kiln.printers as printers

    adapter = getattr(printers, make)
    patience = PATIENT_S if machine.mood in (WELL, REFUSES, FULL) else IMPATIENT_S
    if make == "SerialPrinterAdapter":
        return adapter(machine.host, timeout=0.2)
    if make == "BambuAdapter":
        return adapter(machine.host, credential, SERIAL, timeout=patience)
    if make == "ElegooAdapter":
        return adapter(machine.host, mainboard_id=SERIAL, timeout=patience)
    if make == "DuetAdapter":
        return adapter(machine.host, password=credential, timeout=patience, retries=1)
    return adapter(machine.host, api_key=credential, timeout=patience, retries=1)
