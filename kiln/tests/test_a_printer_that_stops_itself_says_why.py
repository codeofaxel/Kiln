"""A printer that stops in the middle of a print: a heater that failed, a cable pulled out, an emergency stop.

Each kind of printer says that in its own way, so each one is stopped here the
way its own software does it, and everything that can be watching the print has
to say the same thing: that the print stopped, the printer's own reason, and a
step that this printer takes.
"""

from __future__ import annotations

import json
import sys
import time
import types
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import yaml
from click.testing import CliRunner, Result

import kiln.registry as registry_module
from kiln import print_monitor, server
from kiln.cli.main import _make_adapter, cli
from kiln.events import EventBus
from kiln.plugins import monitoring_tools
from kiln.printer_backends import PRINTER_TYPES
from kiln.printers import base
from kiln.printers.base import PrinterStatus
from kiln.printers.serial_adapter import SerialPrinterAdapter
from kiln.queue import JobStatus, PrintQueue
from kiln.scheduler import JobScheduler
from tests._marlin_stand_in import MarlinStandIn
from tests._printers_on_the_web import (
    OnTheWeb,
    duet,
    klipper,
    klipper_not_running,
    klipper_told_to_stop,
    octoprint,
    prusa,
)
from tests._saved_printer_kinds import saved_entry

#: How many times the printer is looked at before it stops itself.
LOOKS = 3


class Stopping(OnTheWeb):
    """One that stops itself after it has been looked at :data:`LOOKS` times."""

    def __init__(self, kind: str, says: Callable[..., tuple[int, Any]], looked_at: str) -> None:
        self.looked_at, self.looks = looked_at, 0
        super().__init__(kind, says)

    def answer(self, path: str, asked: dict[str, str]) -> tuple[int, Any]:
        self.looks += path == self.looked_at
        return self.says(path, asked, self.looks > LOOKS)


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
    "moonraker": (lambda _m: Stopping("moonraker", klipper, "/printer/info"), "Heater extruder not heating at expected rate"),
    "moonraker, Klipper not running": (
        lambda _m: Stopping("moonraker", klipper_not_running, "/printer/info"), "Klipper, the program that runs the printer, isn't running",
    ),
    "moonraker, an emergency stop": (lambda _m: Stopping("moonraker", klipper_told_to_stop, "/printer/info"), TOLD_TO_STOP),
    "creality": (lambda _m: Stopping("creality", klipper, "/printer/info"), "Heater extruder not heating at expected rate"),
    "octoprint": (lambda _m: Stopping("octoprint", octoprint, "/api/printer"), "Heating failed, system stopped! Heater_ID: 0"),
    "prusalink": (lambda _m: Stopping("prusalink", prusa, "/api/v1/status"), "Hotend fan not spinning"),
    "duet": (lambda _m: Stopping("duet", duet, "/rr_model"), TOLD_TO_STOP),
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
    assert words in _as_one_line(out) and "⟦" not in out.output, out.output
    assert out.exit_code in (1, 4) and "may still be running" not in out.output


def test_kiln_monitor_says_why(stopping) -> None:
    _printer, words = stopping
    out = _typed("monitor", "--interval", "0.05", "--timeout", "20")
    last = _as_one_line(out).rsplit("Hotend:", 1)[-1]
    assert words in last and "the print is not over" not in last and "⟦" not in last, out.output
    assert out.exit_code in (1, 4)


def test_kiln_status_says_why(stopping) -> None:
    _printer, words = stopping
    for _ in range(LOOKS + 1):
        out = _typed("status")
    assert out.exit_code == 0 and words in _as_one_line(out) and "⟦" not in out.output, out.output


def test_kiln_health_calls_it_unhealthy_and_says_why(stopping) -> None:
    printer, words = stopping
    printer.looks = LOOKS
    out = _typed("health", "--json")
    said = json.loads(out.stdout)["data"]
    assert said["healthy"] is False and words in json.dumps(said, ensure_ascii=False).replace("\\", ""), said


def test_kiln_health_says_it_to_a_person_in_plain_quotes(stopping) -> None:
    printer, words = stopping
    printer.looks = LOOKS
    out = _typed("health")
    assert words in _as_one_line(out) and "⟦" not in out.output, out.output


def test_the_queue_never_starts_it_again_by_itself(stopping, monkeypatch) -> None:
    _printer, words = stopping
    server.register_configured_printers()
    queue = PrintQueue()
    job = queue.submit("part.gcode", "m1")
    queue.mark_starting(job)
    queue.mark_printing(job)
    scheduler = JobScheduler(queue, server._get_registry(), EventBus(), max_retries=2)
    scheduler._active_jobs[job] = "m1"
    learned: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        scheduler, "_auto_record_outcome", lambda _job, _on, outcome, contribute=False, **_k: learned.append((outcome, contribute)),
    )
    for _ in range(4 * LOOKS):
        scheduler.tick()
    ended = queue.get_job(job)
    if ended.status is JobStatus.PRINTING:          # nothing answers for the printer, so how it ended can't be read
        assert server._get_registry().get("m1").get_state().state is PrinterStatus.OFFLINE
        return
    assert ended.status is JobStatus.FAILED and words in ended.error, ended
    assert "Kiln does not start it again by itself" in ended.error
    assert learned == [("failed", words != TOLD_TO_STOP)], "a stop somebody made teaches nobody else about the print"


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


def test_octoprint_says_to_find_the_cause_before_connecting_again(monkeypatch) -> None:
    printer = Stopping("octoprint", octoprint, "/api/printer")
    printer.looks = LOOKS
    try:
        remedy = _adapter(printer).get_state().remedy
    finally:
        printer.close()
    assert "Heating failed" in remedy and remedy.index("Find out what caused that") < remedy.index("press Connect")


def test_a_usb_printer_that_halts_after_an_error_is_known_by_the_error(monkeypatch) -> None:
    """The error answers the command, and the halt comes on the next one."""
    at_port = AtTheUsbPort(monkeypatch, "Error:Printer halted. kill() called!")
    printer = _adapter(at_port)
    printer.get_state()
    port, answers = at_port.port, at_port.port._command
    monkeypatch.setattr(port, "_command", lambda command: port._say("Error:Homing Failed") if command == "G28" else answers(command))
    with pytest.raises(base.PrinterError):
        printer.send_gcode(["G28"])
    at_port.looks = LOOKS                       # it halts at the next look
    said = printer.get_state().fault_note
    assert "Homing Failed" in said and TOLD_TO_STOP not in said


def test_a_reading_that_shows_an_error_and_names_none_is_still_said() -> None:
    assert base.why_it_stopped(base.PrinterState(connected=True, state=PrinterStatus.ERROR)) == (
        "The printer reports an error. Its own screen says what went wrong."
    )


def test_a_usb_printer_kiln_told_to_stop_says_so_once_its_link_is_closed(monkeypatch) -> None:
    printer = _adapter(AtTheUsbPort(monkeypatch))
    printer.get_state()
    printer.emergency_stop()
    assert "Kiln sent the printer an emergency stop. If it is still moving, turn it off." in printer.get_state().remedy
