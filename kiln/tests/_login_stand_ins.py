"""A printer on loopback that takes one credential, for every make Kiln signs in to.

``stand_in(make, takes=...)`` opens the printer's own login door as that make
opens it and answers a status read once the credential is right:

* OctoPrint, Moonraker, Creality and Prusa Link read the ``X-Api-Key`` header;
* a Duet board signs in at ``rr_connect`` with a password;
* a Bambu printer takes an access code over MQTT with TLS.

A wrong credential is turned down in that make's own words.  ``open_to_all``
lets anybody in, as a Moonraker that trusts this computer does.
:func:`switched_off` is an address nothing answers at.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import socket
import ssl
import struct
import threading
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlparse

#: Every make whose login a saved printer carries a credential for.
MAKES = ("bambu", "octoprint", "moonraker", "creality", "prusalink", "duet")
SERIAL = "01P00A123456789"


class _Http:
    """One of the makes that answer over HTTP."""

    def __init__(self, make: str, takes: str, open_to_all: bool, identity: str | None) -> None:
        self.make, self.takes, self.open_to_all = make, takes, open_to_all
        self.identity = identity
        #: The credential each status read came with, and whether it was taken.
        self.logins: list[tuple[str, bool]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self) -> None:
                status, body = outer.answer(self.path, self.headers.get("X-Api-Key") or "", self.headers)
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(raw)

            do_GET = do_POST = do_PUT = do_HEAD = _answer

            def log_message(self, *_args: object) -> None:
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.host = f"http://127.0.0.1:{self._server.server_address[1]}"
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def answer(self, path: str, key: str, headers: object) -> tuple[int, dict]:
        url = urlparse(path)
        if self.make == "duet":
            return self._duet(url.path, parse_qs(url.query), headers)
        taken = self.open_to_all or key == self.takes
        self.logins.append((key, taken))
        if not taken:
            return (403 if self.make == "octoprint" else 401), {"error": "refused"}
        return 200, _HTTP_ANSWERS[self.make](url.path, self.identity)

    def _duet(self, path: str, query: dict, headers: object) -> tuple[int, dict]:
        if path == "/rr_connect":
            word = (query.get("password") or [""])[0]
            taken = self.open_to_all or word == self.takes
            self.logins.append((word, taken))
            return 200, {"err": 0, "sessionTimeout": 8000, "boardType": "duet3mini", "apiLevel": 1} if taken else {"err": 1}
        if path != "/rr_model":
            return 404, {}
        key = (query.get("key") or [""])[0]
        result = {
            "state.status": "idle",
            "boards[0].uniqueId": self.identity,
            "boards[0].firmwareVersion": "3.5.0",
            "heat": {"bedHeaters": [0], "chamberHeaters": [], "heaters": [
                {"current": 24.0, "active": 0, "state": "off"}, {"current": 25.0, "active": 0, "state": "off"}]},
        }.get(key)
        return 200, {"key": key, "flags": "", "result": result}

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _octoprint(path: str, _identity: str | None) -> dict:
    if path == "/api/printer":
        return {
            "state": {"text": "Operational", "flags": {"operational": True, "ready": True}},
            "temperature": {"tool0": {"actual": 25.0, "target": 0.0}, "bed": {"actual": 24.0, "target": 0.0}},
        }
    return {}


def _moonraker(path: str, identity: str | None) -> dict:
    if path == "/server/info":
        return {"result": {"klippy_state": "ready", "klippy_connected": True, "components": []}}
    if path == "/printer/info":
        return {"result": {"state": "ready", "software_version": "v0.12.0"}}
    if path == "/machine/system_info":
        return {"result": {"system_info": {"cpu_info": {"serial_number": identity or ""}}}}
    if path == "/printer/objects/query":
        return {"result": {"status": {
            "extruder": {"temperature": 25.0, "target": 0.0},
            "heater_bed": {"temperature": 24.0, "target": 0.0},
            "print_stats": {"state": "standby"},
        }}}
    if path == "/printer/objects/list":
        return {"result": {"objects": ["extruder", "heater_bed"]}}
    return {"result": {}}


def _prusalink(path: str, identity: str | None) -> dict:
    if path == "/api/v1/status":
        return {"printer": {"state": "IDLE", "temp_nozzle": 25.0, "target_nozzle": 0.0, "temp_bed": 24.0, "target_bed": 0.0}}
    if path == "/api/v1/info":
        return {"serial": identity or "", "nozzle_diameter": 0.4, "hostname": "prusa-mk4"}
    if path == "/api/version":
        return {"api": "2.0.0", "text": "PrusaLink", "hostname": "prusa-mk4"}
    if path == "/api/v1/storage":
        return {"storage_list": [{"path": "/usb/", "name": "usb", "type": "USB", "available": True, "read_only": False}]}
    return {}


_HTTP_ANSWERS = {
    "octoprint": _octoprint, "moonraker": _moonraker, "creality": _moonraker, "prusalink": _prusalink,
}


class _Bambu:
    """A Bambu printer's status door: MQTT over TLS, on a free port that
    ``kiln.printers.bambu`` is pointed at while it stands."""

    host = "127.0.0.1"
    _STATUS = {"print": {
        "command": "push_status", "msg": 0, "sequence_id": "1", "gcode_state": "IDLE", "mc_percent": 0,
        "nozzle_temper": 25.0, "nozzle_target_temper": 0, "bed_temper": 24.0, "bed_target_temper": 0,
        "print_error": 0, "hms": [], "ams": {"ams": []}, "layer_num": 0, "total_layer_num": 0,
        "subtask_name": "", "gcode_file": "",
    }}

    def __init__(self, takes: str, open_to_all: bool, folder: Path, serial: str) -> None:
        from ._loopback_bambu_ftps import server_tls_context

        self.takes, self.open_to_all, self._serial = takes, open_to_all, serial
        self.logins: list[tuple[str, bool]] = []
        self._tls = server_tls_context(folder)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                raw, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(raw,), daemon=True).start()

    def _serve(self, raw: socket.socket) -> None:
        with (
            contextlib.suppress(OSError, EOFError, ssl.SSLError),
            self._tls.wrap_socket(raw, server_side=True) as conn,
        ):
            while self._packet(conn):
                pass

    def _packet(self, conn: ssl.SSLSocket) -> bool:
        kind = _read(conn, 1)[0] >> 4
        length = shift = 0
        while True:
            byte = _read(conn, 1)[0]
            length |= (byte & 127) << shift
            shift += 7
            if not byte & 128:
                break
        body = _read(conn, length)
        if kind == 1:  # CONNECT
            taken = self._login(body)
            conn.sendall(bytes([0x20, 2, 0, 0 if taken else 5]))
            return taken
        if kind == 8:  # SUBSCRIBE
            conn.sendall(bytes([0x90, 3]) + body[:2] + b"\x00")
        elif kind == 12:  # PINGREQ
            conn.sendall(b"\xd0\x00")
        elif kind == 3 and _field(body, 0)[0] == f"device/{self._serial}/request".encode():
            # PUBLISH to this printer: answered with its status
            topic = f"device/{self._serial}/report".encode()
            answer = struct.pack(">H", len(topic)) + topic + json.dumps(self._STATUS).encode()
            conn.sendall(b"\x30" + _length(len(answer)) + answer)
        return kind != 14  # DISCONNECT

    def _login(self, body: bytes) -> bool:
        _, at = _field(body, 0)
        flags = body[at + 1]
        at += 4
        _, at = _field(body, at)
        if flags & 4:
            _, at = _field(body, at)
            _, at = _field(body, at)
        user, at = _field(body, at) if flags & 128 else (b"", at)
        word, at = _field(body, at) if flags & 64 else (b"", at)
        taken = user == b"bblp" and (self.open_to_all or word.decode() == self.takes)
        self.logins.append((word.decode(), taken))
        return taken

    def close(self) -> None:
        self._listener.close()


def _read(conn: ssl.SSLSocket, count: int) -> bytes:
    out = b""
    while len(out) < count:
        part = conn.recv(count - len(out))
        if not part:
            raise EOFError
        out += part
    return out


def _length(count: int) -> bytes:
    out = b""
    while True:
        count, digit = divmod(count, 128)
        out += bytes([digit | 128 if count else digit])
        if not count:
            return out


def _field(body: bytes, at: int) -> tuple[bytes, int]:
    size = struct.unpack(">H", body[at:at + 2])[0]
    return body[at + 2:at + 2 + size], at + 2 + size


@contextlib.contextmanager
def stand_in(
    make: str,
    monkeypatch,
    folder: Path,
    *,
    takes: str = "right-one",
    open_to_all: bool = False,
    serial: str = SERIAL,
    identity: str | None = None,
) -> Iterator[_Http | _Bambu]:
    """A printer of *make* that takes the credential *takes* and no other.

    *identity* is the id the printer answers for itself, where that make
    answers one.  A Bambu printer is told by *serial*, the number it was set
    up with.
    """
    if make == "bambu":
        folder.mkdir(parents=True, exist_ok=True)
        printer: _Http | _Bambu = _Bambu(takes, open_to_all, folder, serial)
        monkeypatch.setattr("kiln.printers.bambu._MQTT_PORT", printer.port)
        monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(folder / "pins.json"))
    else:
        printer = _Http(make, takes, open_to_all, identity)
    try:
        yield printer
    finally:
        printer.close()


def switched_off(make: str, monkeypatch) -> str:
    """The address of a printer of *make* that is switched off."""
    with socket.create_server(("127.0.0.1", 0)) as probe:
        port = probe.getsockname()[1]
    if make == "bambu":
        monkeypatch.setattr("kiln.printers.bambu._MQTT_PORT", port)
        return "127.0.0.1"
    return f"http://127.0.0.1:{port}"
