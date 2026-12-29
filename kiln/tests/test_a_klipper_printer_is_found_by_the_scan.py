"""A Klipper printer on the network is found by the scan and by its address.

A stand-in answers over real HTTP the way a Klipper printer's own server
does: the state inside a ``result`` envelope, the same service on two ports,
and a web page on another port that answers 404 to everything Kiln asks.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from kiln import discovery

_ANSWERS = {
    "/server/info": {
        "result": {
            "klippy_connected": True,
            "klippy_state": "ready",
            "components": ["klippy_connection", "application", "websockets", "file_manager", "webcam"],
            "failed_components": [],
            "registered_directories": ["config", "gcodes", "logs"],
            "warnings": [],
            "websocket_count": 1,
            "api_version": [1, 5, 0],
            "api_version_string": "1.5.0",
        }
    },
    "/printer/info": {
        "result": {
            "state": "ready",
            "state_message": "Printer is ready",
            "hostname": "K2Plus-0A1B",
            "software_version": "09faed31-dirty",
            "cpu_info": "2 core ARMv7 Processor rev 5 (v7l)",
        }
    },
}


class _StandIn:
    def __init__(self) -> None:
        self.answers: dict[str, object] = dict(_ANSWERS)
        self.delay_s = 0.0
        outer = self

        class _Printer(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                time.sleep(outer.delay_s)
                answer = outer.answers.get(self.path)
                self._send(200 if answer is not None else 404, json.dumps(answer).encode(), "application/json")

            def _send(self, code: int, body: bytes, kind: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                pass

        class _WebPage(_Printer):
            def do_GET(self) -> None:
                self._send(404, b"<!DOCTYPE html><title>404 Not Found</title>", "text/html")

        self.servers = [ThreadingHTTPServer(("127.0.0.1", 0), kind) for kind in (_Printer, _Printer, _WebPage)]
        self.api_port, self.second_port, self.web_port = (s.server_address[1] for s in self.servers)
        for server in self.servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()

    def close(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()


@pytest.fixture
def printer(monkeypatch) -> Iterator[_StandIn]:
    # The other addresses of this computer's own network are nobody's, and are soon passed.
    for limit, seconds in (("_PASS_FLOOR_S", 20.0), ("_FIRST_CONNECT_S", 0.2), ("_NEXT_CONNECT_S", 0.05)):
        monkeypatch.setattr(discovery, limit, seconds, raising=False)
    stand_in = _StandIn()
    ports = {7125: stand_in.api_port, 4408: stand_in.second_port, 80: stand_in.web_port}
    monkeypatch.setattr(
        discovery,
        "_PROBE_TARGETS",
        [(ports[port], *rest) for port, *rest in discovery._PROBE_TARGETS if port in ports],
    )
    monkeypatch.setattr(discovery, "_CREALITY_PAGE_PORT", stand_in.web_port, raising=False)
    yield stand_in
    stand_in.close()


def _scan() -> list[discovery.DiscoveredPrinter]:
    found = discovery.discover_printers(timeout=0.5, subnet="127.0.0", methods=["http_probe"])
    return [p for p in found if p.host == "127.0.0.1"]


def test_the_scan_finds_it_once_with_its_name_and_the_port_it_answers_on(printer):
    from kiln.printer_names import discovered_name

    found = _scan()
    assert [(p.address, p.printer_type, p.name, p.version, p.api_available) for p in found] == [
        (f"127.0.0.1:{printer.api_port}", "moonraker", "K2Plus-0A1B", "ready", True)
    ]
    assert discovered_name(found[0]).startswith("k2plus")


def test_asking_its_address_finds_it_once(printer):
    found = discovery.probe_host("127.0.0.1", timeout=2.0)
    assert [(p.port, p.printer_type, p.name) for p in found] == [(printer.api_port, "moonraker", "K2Plus-0A1B")]


def test_it_is_found_when_the_printer_will_not_say_its_name(printer):
    printer.answers["/server/info"] = {"result": {"klippy_connected": False, "klippy_state": "disconnected"}}
    del printer.answers["/printer/info"]
    found = _scan()
    assert [(p.printer_type, p.name, p.version) for p in found] == [("moonraker", "", "disconnected")]


def test_a_printer_slow_to_answer_is_still_found_on_a_short_scan(printer):
    printer.delay_s = 0.6
    found = _scan()
    assert [p.printer_type for p in found] == ["moonraker"]


@pytest.mark.parametrize("answer", [{"result": "ok"}, {"result": {"version": "1"}}, {}, [], 7, "ok"])
def test_another_device_on_that_port_is_not_called_a_printer(printer, answer):
    printer.answers["/server/info"] = answer
    assert discovery.probe_host("127.0.0.1", timeout=2.0) == []


def test_a_short_scan_of_a_silent_network_reaches_the_last_address(monkeypatch):
    for limit, seconds in (("_PASS_FLOOR_S", 20.0), ("_FIRST_CONNECT_S", 0.2), ("_NEXT_CONNECT_S", 0.05)):
        monkeypatch.setattr(discovery, limit, seconds, raising=False)

    def get(url: str, timeout) -> requests.Response:
        if url.startswith("http://192.0.2.254:7125/"):
            resp = requests.Response()
            resp.status_code = 200
            resp._content = json.dumps(_ANSWERS[url.removeprefix("http://192.0.2.254:7125")]).encode()
            return resp
        time.sleep(timeout[0] if isinstance(timeout, tuple) else timeout)
        raise requests.ConnectTimeout("no answer")

    monkeypatch.setattr(discovery.requests, "get", get)
    report: list[dict] = []
    found = discovery.discover_printers(timeout=0.5, subnet="192.0.2", methods=["http_probe"], report=report)
    assert [p.host for p in found] == ["192.0.2.254"]
    assert report[0]["said"].startswith("Checked every address on 192.0.2.x")
