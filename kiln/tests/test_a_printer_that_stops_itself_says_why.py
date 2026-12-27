"""A printer that stops in the middle of a print: a heater that failed, a cable pulled out, an emergency stop.

Each kind of printer says that in its own way, so each one is stopped here the
way its own software does it, and everything that can be watching the print has
to say the same thing: that the print stopped, the printer's own reason, and a
step that this printer takes.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml
from click.testing import CliRunner, Result

import kiln.registry as registry_module
from kiln import print_monitor, server
from kiln.cli.main import _make_adapter, cli
from kiln.plugins import monitoring_tools
from kiln.printer_backends import PRINTER_TYPES
from kiln.printers import base
from kiln.printers.base import PrinterStatus
from kiln.printers.serial_adapter import SerialPrinterAdapter
from tests._marlin_stand_in import MarlinStandIn
from tests._saved_printer_kinds import saved_entry

#: How many times the printer is looked at before it stops itself.
LOOKS = 3
KLIPPERS_ADVICE = 'Once the underlying issue is corrected, use the\n"FIRMWARE_RESTART" command to reset the firmware.\nPrinter is shutdown'
TEMPERATURES = {"tool0": {"actual": 215.0, "target": 215.0}, "bed": {"actual": 60.0, "target": 60.0}}

# What each kind of printer answers on its own web address: ``(path, asked for, stopped) -> (code, answer)``.


def _klipper(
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


def _klipper_told_to_stop(path: str, asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
    return _klipper(path, asked, stopped, "Shutdown due to webhooks request")


def _klipper_not_running(path: str, asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
    if stopped and path.startswith("/printer/"):
        return 503, {"error": {"code": 503, "message": "Klippy Host not connected"}}
    return _klipper(path, asked, False)


def _octoprint(path: str, _asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
    if path == "/api/printer":
        if stopped:
            return 409, {"error": "Printer is not operational"}
        return 200, {"temperature": TEMPERATURES, "state": {"text": "Printing", "flags": {"printing": True, "operational": True}}}
    if path == "/api/job":
        job = {"job": {"file": {"name": "part.gcode"}}, "progress": {"completion": 40.0}, "state": "Printing"}
        return 200, {**job, "state": "Error", "error": "Heating failed, system stopped! Heater_ID: 0"} if stopped else job
    return 404, {}


def _prusa(path: str, _asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
    if path != "/api/v1/status":
        return 404, {}
    if stopped:
        return 200, {"printer": {"state": "ERROR", "status_printer": {"ok": False, "message": "Hotend fan not spinning"}}}
    return 200, {
        "printer": {"state": "PRINTING", "temp_nozzle": 215.0, "target_nozzle": 215.0, "temp_bed": 60.0, "target_bed": 60.0},
        "job": {"id": 7, "progress": 40.0, "time_printing": 600},
    }


def _duet(path: str, asked: dict[str, str], stopped: bool) -> tuple[int, Any]:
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

    do_POST = do_GET


class Stopping:
    """A printer on this computer that prints, and stops itself after it has been looked at :data:`LOOKS` times."""

    def __init__(self, kind: str, says: Callable[..., tuple[int, Any]], looked_at: str) -> None:
        self.kind, self.says, self.looked_at, self.looks = kind, says, looked_at, 0
        self.web = ThreadingHTTPServer(("127.0.0.1", 0), _OnTheWeb)
        self.web.daemon_threads = True
        self.web.printer = self  # type: ignore[attr-defined]
        threading.Thread(target=self.web.serve_forever, daemon=True).start()

    def answer(self, path: str, asked: dict[str, str]) -> tuple[int, Any]:
        self.looks += path == self.looked_at
        return self.says(path, asked, self.looks > LOOKS)

    @property
    def saved_as(self) -> dict[str, str]:
        return {**saved_entry(self.kind), "host": f"http://127.0.0.1:{self.web.server_port}"}

    def close(self) -> None:
        self.web.shutdown()
        self.web.server_close()


class _AtTheUsbPort(MarlinStandIn):
    """Marlin in the middle of a print from its card.  When it halts it prints why, once, and never answers again."""

    looks, last_words = 0, ("Error:Thermal Runaway, system stopped! Heater_ID: 0", "Error:Printer halted. kill() called!")

    def _command(self, command: str) -> None:
        if command == "M105":
            self.looks += 1
            if self.looks == LOOKS + 1:
                self._say(*self.last_words)
        if self.looks > LOOKS:
            return
        if command == "M27":
            self._say("SD printing byte 400/1000", "ok")
        else:
            super()._command(command)

    @property
    def in_waiting(self) -> int:
        return sum(map(len, self._out))

    def read(self, _size: int) -> bytes:
        said = b"".join(self._out)
        self._out.clear()
        return said


class AtTheUsbPort:
    saved_as = saved_entry("usb")

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *last_words: str) -> None:
        self.port, module = _AtTheUsbPort(), types.ModuleType("serial")
        self.port.last_words = last_words or self.port.last_words
        module.Serial = lambda *_a, **_k: self.port  # type: ignore[attr-defined]
        module.SerialException = OSError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "serial", module)
        opened = SerialPrinterAdapter.__init__
        # The same wait for an answer, shorter.
        monkeypatch.setattr(SerialPrinterAdapter, "__init__", lambda self, *a, **k: opened(self, *a, **{**k, "timeout": 0.05}))

    @property
    def looks(self) -> int:
        return self.port.looks

    @looks.setter
    def looks(self, times: int) -> None:
        self.port.looks = times

    def close(self) -> None: ...


TOLD_TO_STOP = "halted, which is how an emergency stop leaves it"
#: Each way a printer stops: the printer, and the reason every answer has to hold, in its own words where it gives one.
STOPS: dict[str, tuple[Callable[[pytest.MonkeyPatch], Any], str]] = {
    "moonraker": (lambda _m: Stopping("moonraker", _klipper, "/printer/info"), "Heater extruder not heating at expected rate"),
    "moonraker, Klipper not running": (
        lambda _m: Stopping("moonraker", _klipper_not_running, "/printer/info"), "Klipper, the program that runs the printer, isn't running",
    ),
    "moonraker, an emergency stop": (lambda _m: Stopping("moonraker", _klipper_told_to_stop, "/printer/info"), TOLD_TO_STOP),
    "creality": (lambda _m: Stopping("creality", _klipper, "/printer/info"), "Heater extruder not heating at expected rate"),
    "octoprint": (lambda _m: Stopping("octoprint", _octoprint, "/api/printer"), "Heating failed, system stopped! Heater_ID: 0"),
    "prusalink": (lambda _m: Stopping("prusalink", _prusa, "/api/v1/status"), "Hotend fan not spinning"),
    "duet": (lambda _m: Stopping("duet", _duet, "/rr_model"), TOLD_TO_STOP),
    "usb": (AtTheUsbPort, "Thermal Runaway, system stopped! Heater_ID: 0"),
    "usb, an emergency stop": (lambda m: AtTheUsbPort(m, "Error:Printer halted. kill() called!"), TOLD_TO_STOP),
}
#: A Bambu printer's error is read with its own table (tests/test_bambu_*); an Elegoo printer names no error Kiln reads.
ELSEWHERE = {"bambu", "elegoo"}


def test_every_kind_of_printer_is_stopped_here_or_somewhere_else() -> None:
    assert {how.split(",")[0] for how in STOPS} | ELSEWHERE == set(PRINTER_TYPES)


@pytest.fixture(params=list(STOPS))
def stopping(request, tmp_path, monkeypatch) -> Iterator[tuple[Any, str]]:
    """A Kiln whose only printer is one that is about to stop itself, and that printer's words for it."""
    make, words = STOPS[request.param]
    printer = make(monkeypatch)
    config = tmp_path / "config.yaml"
    config.touch(mode=0o600)
    config.write_text(yaml.safe_dump({"active_printer": "m1", "printers": {"m1": printer.saved_as}}), encoding="utf-8")
    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: config)
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    monkeypatch.setattr(server, "_registry", None)
    monkeypatch.setattr(registry_module, "_registry_singleton", None)
    monkeypatch.setattr(base, "NOTHING_BEHIND_LIMIT_S", 0.05, raising=False)
    waits = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: waits(min(s, 0.01)))
    yield printer, words
    printer.close()


def _typed(*words: str) -> Result:
    return CliRunner().invoke(cli, list(words))


def _as_one_line(result: Result) -> str:
    return " ".join(result.output.replace("│", " ").split())


def _adapter(printer: Any) -> Any:
    return _make_adapter(dict(printer.saved_as))


def test_watch_print_ends_and_says_why(stopping, monkeypatch) -> None:
    printer, words = stopping
    watch = monitoring_tools._PrintWatcher("w", _adapter(printer), "m1", poll_interval=0.01, timeout=30)
    watch._start_time = time.time()
    watch._run()
    said = watch._result
    assert words in said["message"], said
    assert "may still be running" not in said["message"]
    assert said["outcome"] in ("failed", "unknown") and not said.get("out_of_contact")


def test_kiln_wait_says_why(stopping) -> None:
    _printer, words = stopping
    out = _typed("wait", "--interval", "0.01")
    assert words in _as_one_line(out), out.output
    assert out.exit_code in (1, 4) and "may still be running" not in out.output


def test_kiln_monitor_says_why(stopping) -> None:
    _printer, words = stopping
    out = _typed("monitor", "--interval", "0.05", "--timeout", "20")
    last = _as_one_line(out).rsplit("Hotend:", 1)[-1]
    assert words in last and "the print is not over" not in last, out.output
    assert out.exit_code in (1, 4)


def test_kiln_status_says_why(stopping) -> None:
    _printer, words = stopping
    for _ in range(LOOKS + 1):
        out = _typed("status")
    assert out.exit_code == 0 and words in _as_one_line(out), out.output


def test_kiln_health_calls_it_unhealthy_and_says_why(stopping) -> None:
    printer, words = stopping
    printer.looks = LOOKS
    out = _typed("health", "--json")
    said = json.loads(out.stdout)["data"]
    assert said["healthy"] is False and words in json.dumps(said, ensure_ascii=False).replace("\\", ""), said


def test_the_wait_an_app_makes_says_why(stopping) -> None:
    _printer, words = stopping
    server.register_configured_printers()
    said = {"outcome": "report_due"}
    while said["outcome"] == "report_due":          # a report of the print so far comes first
        said = server.await_print_completion(printer_name="m1", timeout=20, poll_interval=1)
    assert said["outcome"] in ("failed", "unknown") and words in said["message"], said
    assert "may still be running" not in said["message"]


def test_the_status_an_app_asks_for_says_why(stopping) -> None:
    printer, words = stopping
    server.register_configured_printers()
    for _ in range(LOOKS + 2):
        said = server.printer_status(printer_name="m1")
    assert words in json.dumps(said, ensure_ascii=False).replace("\\", ""), said
    assert "check it is powered on" not in json.dumps(said).lower()


def test_the_step_it_gives_is_one_this_printer_takes(stopping) -> None:
    server.register_configured_printers()
    for _ in range(LOOKS + 2):
        said = json.dumps(server.printer_status(printer_name="m1"))
    cleared = server.clear_printer_error(printer_name="m1")
    if "clear_printer_error" in said:
        assert cleared["success"] is True, cleared
    else:
        assert any(step in said for step in ("off and on again", "own screen", "Connect in OctoPrint", "restart Klipper")), said


def test_the_first_layer_watch_says_why(stopping) -> None:
    printer, words = stopping
    policy = print_monitor.MonitorPolicy(
        first_layer_delay_seconds=0, first_layer_check_count=2 * LOOKS, first_layer_interval_seconds=0,
    )
    printer.looks = LOOKS - 1
    said = print_monitor.FirstLayerMonitor(_adapter(printer), "m1", policy=policy).monitor()
    if said.outcome == "print_ended":
        assert words in said.message, said


def test_a_reading_that_shows_an_error_and_names_none_is_still_said() -> None:
    assert base.why_it_stopped(base.PrinterState(connected=True, state=PrinterStatus.ERROR)) == (
        "The printer reports an error. Its own screen says what went wrong."
    )


def test_a_usb_printer_kiln_told_to_stop_says_so_once_its_link_is_closed(monkeypatch) -> None:
    printer = _adapter(AtTheUsbPort(monkeypatch))
    printer.get_state()
    printer.emergency_stop()
    assert "Kiln sent the printer an emergency stop. If it is still moving, turn it off." in printer.get_state().remedy
