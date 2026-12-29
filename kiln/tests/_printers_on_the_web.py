"""Printers on this computer that answer over the web as each kind of printer does in the middle of a print."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from tests._saved_printer_kinds import saved_entry

KLIPPERS_ADVICE = 'Once the underlying issue is corrected, use the\n"FIRMWARE_RESTART" command to reset the firmware.\nPrinter is shutdown'
TEMPERATURES = {"tool0": {"actual": 215.0, "target": 215.0}, "bed": {"actual": 60.0, "target": 60.0}}

# What each kind of printer answers on its own web address: ``(path, asked for, stopped) -> (code, answer)``.


def klipper(
    path: str, _asked: dict[str, str], stopped: bool, why: str = "Heater extruder not heating at expected rate",
) -> tuple[int, Any]:
    status = {
        "print_stats": {"state": "printing", "filename": "part.gcode"}, "virtual_sdcard": {"progress": 0.4},
        "extruder": {"temperature": 215.0, "target": 215.0}, "heater_bed": {"temperature": 60.0, "target": 60.0},
    }
    info = {"state": "ready", "state_message": "Printer is ready"}
    if stopped:
        info = {"state": "shutdown", "state_message": f"{why}\n{KLIPPERS_ADVICE}"}
    known: dict[str, Any] = {
        "/printer/info": info, "/printer/objects/query": {"status": status}, "/printer/objects/list": {"objects": list(status)},
        "/server/info": {"klippy_connected": True, "klippy_state": info["state"], "components": []},
    }
    return 200, {"result": known.get(path, {})}


def klipper_told_to_stop(path: str, asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
    return klipper(path, asked, stopped, "Shutdown due to webhooks request")


def klipper_not_running(path: str, asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
    if stopped and path.startswith("/printer/"):
        return 503, {"error": {"code": 503, "message": "Klippy Host not connected"}}
    return klipper(path, asked, False)


def octoprint(path: str, _asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
    if path == "/api/printer":
        if stopped:
            return 409, {"error": "Printer is not operational"}
        return 200, {"temperature": TEMPERATURES, "state": {"text": "Printing", "flags": {"printing": True, "operational": True}}}
    if path == "/api/job":
        job = {"job": {"file": {"name": "part.gcode"}}, "progress": {"completion": 40.0}, "state": "Printing"}
        return 200, {**job, "state": "Error", "error": "Heating failed, system stopped! Heater_ID: 0"} if stopped else job
    return 404, {}


def prusa(path: str, _asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
    if path != "/api/v1/status":
        return 404, {}
    if stopped:
        return 200, {"printer": {"state": "ERROR", "status_printer": {"ok": False, "message": "Hotend fan not spinning"}}}
    return 200, {
        "printer": {"state": "PRINTING", "temp_nozzle": 215.0, "target_nozzle": 215.0, "temp_bed": 60.0, "target_bed": 60.0},
        "job": {"id": 7, "progress": 40.0, "time_printing": 600},
    }


def duet(path: str, asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
    if path != "/rr_model":
        return 200, {"err": 0}
    model = {"state.status": "halted" if stopped else "processing", "job": {"file": {"fileName": "part.gcode"}}}
    return 200, {"key": asked.get("key"), "result": model.get(asked.get("key", ""))}


class _OnTheWeb(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None: ...

    def do_GET(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        at = urlsplit(self.path)
        code, answer = self.server.printer.answer(at.path, {k: v[0] for k, v in parse_qs(at.query).items()})  # type: ignore[attr-defined]
        body = json.dumps(answer).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_DELETE = do_GET


class OnTheWeb:
    """A printer of *kind*, saved as ``saved_as``, that gives each question the answer *says* gives."""

    def __init__(self, kind: str, says: Callable[..., tuple[int, Any]]) -> None:
        self.kind, self.says = kind, says
        self.web = ThreadingHTTPServer(("127.0.0.1", 0), _OnTheWeb)
        self.web.daemon_threads = True
        self.web.printer = self  # type: ignore[attr-defined]
        threading.Thread(target=self.web.serve_forever, daemon=True).start()

    def answer(self, path: str, asked: dict[str, str]) -> tuple[int, Any]:
        return self.says(path, asked, False)

    @property
    def saved_as(self) -> dict[str, str]:
        return {**saved_entry(self.kind), "host": f"http://127.0.0.1:{self.web.server_port}"}

    def close(self) -> None:
        self.web.shutdown()
        self.web.server_close()
