"""A Klipper printer in the middle of a print, answering on this computer, and a Kiln with it saved."""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import yaml

NAME = "voron"
#: What this stand-in can be set to answer about its print.
UNSAID, FAILED, UNANSWERED = "unsaid", "failed", "unanswered"
#: What Kiln says when it did not find, or did not reach, a printer that is saved and on.
NOT_THERE = re.compile(
    r"set up here|no printer named|not (?:registered|found)|no active|unknown printer|\boffline\b|has no attribute"
    r"|not iterable|Traceback|didn't answer|couldn't reach", re.IGNORECASE,
)


class Klipper(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None: ...

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        self.server.asked.append(path)  # type: ignore[attr-defined]
        sent = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8", errors="replace")
        if self.command != "GET":
            self.server.told.append(" ".join([self.path, sent]).strip())  # type: ignore[attr-defined]
        if path == "/printer/emergency_stop" and not self.server.deaf:  # type: ignore[attr-defined]
            self.server.klippy = "shutdown"  # type: ignore[attr-defined]
        took = {"/printer/print/cancel": "cancelled", "/printer/print/pause": "paused"}.get(path)
        if took and self.command != "GET" and self.server.doing in ("printing", "paused"):  # type: ignore[attr-defined]
            self.server.doing = took  # type: ignore[attr-defined]
        klippy = self.server.klippy  # type: ignore[attr-defined]
        status = {
            "print_stats": {"state": self.server.doing, "filename": "part.gcode", "print_duration": 60, "total_duration": 60},  # type: ignore[attr-defined]
            "virtual_sdcard": {"progress": 0.4, "is_active": True}, "display_status": {"progress": 0.4},
            "toolhead": {"extruder": "extruder", "homed_axes": "xyz"}, "webhooks": {"state": klippy},
            "extruder": {"temperature": 215.0, "target": 215.0}, "heater_bed": {"temperature": 60.0, "target": 60.0},
        }
        if self.server.doing == UNSAID:  # type: ignore[attr-defined]
            del status["print_stats"]
        answers: dict[str, Any] = {
            "/printer/objects/query": {"status": status}, "/printer/objects/list": {"objects": list(status)},
            "/server/info": {"klippy_connected": True, "klippy_state": klippy, "components": []},
            "/printer/info": {"state": klippy, "hostname": NAME, "software_version": "v0.12"},
            "/server/files/list": [{"path": "part.gcode", "size": 100, "modified": 1.0}],
            "/server/files/metadata": {"filename": "part.gcode", "size": 100, "estimated_time": 600},
            "/server/webcams/list": {"webcams": []}, "/server/history/list": {"count": 0, "jobs": []},
            "/machine/update/status": {"busy": False, "version_info": {"klipper": {"version": "v0.12", "remote_version": "v0.12"}}},
        }
        failed = path == "/printer/objects/query" and self.server.doing == FAILED  # type: ignore[attr-defined]
        if path == "/printer/objects/query" and self.server.doing == UNANSWERED:  # type: ignore[attr-defined]
            self.close_connection = True
            return
        body = json.dumps({"error": {"code": 500, "message": "Timeout"}} if failed else {"result": answers.get(path, "ok")}).encode()
        self.send_response(500 if failed else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_DELETE = do_GET


def turned_on(doing: str = "printing", *, deaf: bool = False) -> ThreadingHTTPServer:
    """The printer, answering; ``asked`` is what it was asked, ``told`` what it was told to do.
    An emergency stop shuts it down, unless it is *deaf*: then it takes the stop and prints on."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Klipper)
    server.daemon_threads = True
    server.asked, server.told = [], []  # type: ignore[attr-defined]
    server.doing, server.deaf, server.klippy = doing, deaf, "ready"  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def saved_in(config: Path, server: ThreadingHTTPServer) -> None:
    """Save the printer in *config* the way Kiln keeps one."""
    config.touch(mode=0o600)
    host = f"http://127.0.0.1:{server.server_port}"
    config.write_text(yaml.safe_dump({
        "active_printer": NAME, "printers": {NAME: {"type": "moonraker", "host": host, "printer_model": "voron_2"}},
    }), encoding="utf-8")
