"""Printers on this computer's own loopback, for tests of how Kiln finds one.

:class:`StandIn` answers over real HTTP at the ports a printer's maker uses,
each moved to a free one, and :func:`at_home` has Kiln look for it there.  The
answers are the ones the printers give: a Klipper printer's state inside a
``result`` envelope, a refusal inside an ``error`` one, and a web page that
answers any address with itself.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from kiln import discovery

#: Status, body and content type.
Answer = tuple[int, bytes, str]
#: Where Kiln looks for each kind of printer, before any of it is moved here.
_LOOKED_FOR = tuple(target for target in discovery._PROBE_TARGETS if target[1])
#: The path every question not named has.
ANY = "*"
#: A question the printer takes and leaves unanswered.
NEVER: Answer = (0, b"", "")
#: An answer that goes on and on.
ENDLESS: Answer = (200, b" ", "text/plain")
#: How long either keeps a test that waits for it, in seconds.
KEEPS_WAITING_S = 40.0


def said(body: Any, status: int = 200) -> Answer:
    return status, json.dumps(body).encode(), "application/json"


def page(status: int = 200) -> Answer:
    return status, b"<!doctype html><title>A printer's web page</title>", "text/html"


def _spool(material: str, color: str) -> tuple[str, str, str, str]:
    """A spool the box read by its tag: the tag, what is left, its color and its material code."""
    return f"AB1240276A2{material}{color}0165000001000000", "100", color, material


_SPOOLS = (
    ("unknown", "0", "-1", "-1"), _spool("106003", "0111111"), _spool("101001", "0FF5500"), _spool("101001", "00000FF"),
)
_NO_BOX = {"state": "None", "vender": "-1", "remain_len": "-1", "color_value": "-1", "material_type": "-1"}
#: What a K2 Plus says of its filament box, four spools in it.
FILAMENT_BOX = {
    "state": "connect", "filament": 1,
    "same_material": [["106003", "0111111", ["T1B"], "PETG-CF"], ["101001", "0FF5500", ["T1C"], "PLA"]],
    "map": {f"T1{slot}": f"T1{slot}" for slot in "ABCD"},
    "T1": {
        "state": "connect", "version": "1.5.3", "type": "CFS",
        **{
            fact: [spool[index] for spool in _SPOOLS]
            for index, fact in enumerate(("vender", "remain_len", "color_value", "material_type"))
        },
    },
    "T2": _NO_BOX, "T3": _NO_BOX, "T4": _NO_BOX,
}


def klipper(hostname: str = "mainsailos", *, box: dict[str, Any] | None = None) -> dict[str, Answer]:
    """What a Klipper printer's own service answers."""
    status: dict[str, Any] = {
        "extruder": {"temperature": 25.0, "target": 0.0},
        "heater_bed": {"temperature": 24.0, "target": 0.0},
        "print_stats": {"state": "standby"},
    }
    if box is not None:
        status["box"] = box
    return {
        "/server/info": said({"result": {
            "klippy_connected": True, "klippy_state": "ready", "components": ["file_manager", "webcam"],
            "warnings": [], "api_version": [1, 5, 0], "api_version_string": "1.5.0",
        }}),
        "/printer/info": said({"result": {
            "state": "ready", "state_message": "Printer is ready", "hostname": hostname,
            "software_version": "v0.12.0-1", "cpu_info": "4 core ARMv7 Processor rev 4 (v7l)",
        }}),
        "/printer/objects/list": said({"result": {"objects": sorted(status)}}),
        "/printer/objects/query": said({"result": {"status": status}}),
        "/printer/gcode/help": said({"result": {}}),
        "/server/webcams/list": said({"result": {"webcams": []}}),
        # The same service answers OctoPrint's first question too.
        "/api/version": said({"server": "1.5.0", "api": "0.1", "text": "OctoPrint (Moonraker v0.8.0-38)"}),
        ANY: said({"error": {"code": 404, "message": "Not Found", "traceback": ""}}, 404),
    }


#: A Klipper printer's answer to everything asked without its key.
WANTS_A_KEY = {ANY: said({"error": {"code": 401, "message": "Unauthorized", "traceback": ""}}, 401)}


def own_page(model: Any = "F008", **more: Any) -> dict[str, Answer]:
    """The web port of a Creality printer: its own page on one address, nothing at the rest."""
    stated = {"mac": "FCEE28000A1B", "model": model, "sn": "00000000000A1B", "version": "1.0.0", **more}
    return {"/info": said(stated), ANY: page(404)}


def k2_plus() -> dict[int, dict[str, Answer]]:
    """A K2 Plus with a filament box, as it leaves the factory."""
    service = klipper("K2Plus-0A1B", box=FILAMENT_BOX)
    return {7125: service, 4408: service, 80: own_page()}


def with_mainsail(**service: Any) -> dict[int, dict[str, Answer]]:
    """A Klipper printer whose web page, on the usual port, passes its service through and answers the rest itself."""
    answers = klipper(**service)
    return {7125: answers, 80: {**answers, ANY: page()}}


class StandIn:
    """One printer at 127.0.0.1.  ``at[7125]`` is where its port 7125 is."""

    def __init__(self, ports: dict[int, dict[str, Answer]]) -> None:
        self.ports = ports
        #: Every question it was asked, as ``(port, path)``.
        self.asked: list[tuple[int, str]] = []
        #: How long it takes over a path, in seconds.
        self.slow: dict[str, float] = {}
        #: The kind of login a port asks for, as it says it.
        self.login: dict[int, str] = {}
        self._closing = threading.Event()
        self._servers = {port: self._serve(port) for port in ports}
        self.at = {port: server.server_address[1] for port, server in self._servers.items()}

    def _serve(self, port: int) -> ThreadingHTTPServer:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                path = urlsplit(self.path).path
                outer.asked.append((port, path))
                outer._closing.wait(outer.slow.get(path, 0.0))
                answers = outer.ports[port]
                status, body, kind = answer = answers.get(path, answers.get(ANY, page(404)))
                if answer is NEVER:
                    outer._closing.wait(KEEPS_WAITING_S)
                    return
                self.send_response(status)
                self.send_header("Content-Type", kind)
                if status == 401 and port in outer.login:
                    self.send_header("WWW-Authenticate", outer.login[port])
                if answer is ENDLESS:
                    self.end_headers()
                    until = time.monotonic() + KEEPS_WAITING_S
                    while time.monotonic() < until and not outer._closing.wait(0.05):
                        self.wfile.write(body)
                    return
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            do_GET = do_HEAD = _answer

            def log_message(self, *_args: object) -> None:
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_args: object) -> None:
                """A question Kiln stopped waiting on is not news."""

        server = Server(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return server

    def close(self) -> None:
        self._closing.set()
        for server in self._servers.values():
            server.shutdown()
            server.server_close()


def _nobody() -> int:
    """A port nothing answers at."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def at_home(monkeypatch: Any, printer: StandIn) -> None:
    """Have Kiln look for *printer* at its own ports, on a network of this computer alone."""
    nobody = _nobody()
    monkeypatch.setattr(
        discovery, "_PROBE_TARGETS", [(printer.at.get(port, nobody), *rest) for port, *rest in _LOOKED_FOR]
    )
    monkeypatch.setattr(discovery, "_CREALITY_PAGE_PORT", printer.at.get(80, nobody), raising=False)
    monkeypatch.setattr(discovery, "_detect_subnet", lambda: "127.0.0")
    monkeypatch.setattr(discovery, "DEFAULT_METHODS", ("http_probe",))
    # The other addresses of this computer's own network are nobody's, and are soon passed.
    monkeypatch.setattr(discovery, "_PASS_FLOOR_S", 20.0)
    monkeypatch.setattr(discovery, "_FIRST_CONNECT_S", 0.2, raising=False)
    monkeypatch.setattr(discovery, "_NEXT_CONNECT_S", 0.05, raising=False)
