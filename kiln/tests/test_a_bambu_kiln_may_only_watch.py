"""A Bambu printer that lets Kiln watch it and turns down every command.

With LAN Only Mode or Developer Mode off, a printer can take Kiln's sign-in
and send its status while it turns down what Kiln asks it to do, and keeps its
file port closed.  A status read says what the printer reports.  A print, a
control and a file are each refused in words that name both switches and what
they turn off: never as sent or done, and never as a wrong access code.

These are stand-ins for such a printer.  Nothing Kiln says promises that
watching one works.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import kiln.server as srv
from kiln.printer_backends import backend_for
from kiln.printers import engagement
from kiln.printers.base import CODE_REFUSED_ACCESS, PrinterError, PrinterStatus
from kiln.registry import PrinterRegistry

from ._printers_with_a_fault import kiln_set_up_on, printer

_NAME = "Workshop"


@pytest.fixture
def watched(monkeypatch, tmp_path):
    """The printer, and Kiln's adapter set up on it as the active one."""
    monkeypatch.setattr("kiln.serve_siblings.printer_connection_holders", lambda _host: {"supported": False})
    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: True)
    monkeypatch.setattr(srv, "_tool_limiter", srv._ToolRateLimiter())
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    with socket.create_server(("127.0.0.1", 0)) as nobody_there:
        monkeypatch.setattr("kiln.printers.bambu._FTPS_PORT", nobody_there.getsockname()[1])
    machine = printer("BambuAdapter", monkeypatch, tmp_path, watched_only=True)
    adapter = kiln_set_up_on("BambuAdapter", machine)
    adapter._confirm_window_s = 1.0
    registry = PrinterRegistry()
    registry.register(_NAME, adapter)
    monkeypatch.setattr("kiln.registry.get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_adapter", adapter)
    try:
        yield machine, adapter
    finally:
        adapter.disconnect()
        machine.close()


def _file(folder: Path) -> str:
    path = folder / "gasket.gcode"
    path.write_text("G28\nG1 X10 Y10 F3000\nM104 S0\n")
    return str(path)


def _outcome(do: Callable[[], Any]) -> tuple[bool, str, str | None]:
    """Whether Kiln says it was done, its words, and its code."""
    try:
        result = do()
    except PrinterError as exc:
        return False, str(exc), exc.code
    if isinstance(result, dict):
        error = result.get("error")
        words = error.get("message") if isinstance(error, dict) else error or result.get("message")
        return bool(result.get("success")), str(words), error.get("code") if isinstance(error, dict) else None
    return bool(getattr(result, "success", result)), str(getattr(result, "message", "")), getattr(result, "code", None)


def _is_refused_for_the_switches(done: bool, words: str, code: str | None) -> None:
    assert not done, words
    assert "LAN Only Mode and Developer Mode both on" in words, words
    assert "Bambu Handy" in words, words
    assert "turned down the access code" not in words and "save it in Kiln" not in words, words
    assert code != CODE_REFUSED_ACCESS, words


def test_its_status_reads(watched):
    machine, adapter = watched
    machine.status.update(gcode_state="RUNNING", mc_percent=40, nozzle_temper=219.0, nozzle_target_temper=220)
    state = adapter.get_state()
    assert (state.connected, state.state) == (True, PrinterStatus.PRINTING)
    assert state.tool_temp_actual == 219.0
    assert adapter.get_job().completion == 40.0
    assert srv.printer_status(printer_name=_NAME)["printer"]["state"] == "printing"


_CONTROLS: dict[str, Callable[[Any], Any]] = {
    "pause": lambda a: a.pause_print(),
    "resume": lambda a: a.resume_print(),
    "cancel": lambda a: a.cancel_print(),
    "emergency stop": lambda a: a.emergency_stop(),
    "nozzle heat": lambda a: a.set_tool_temp(200),
    "bed heat": lambda a: a.set_bed_temp(60),
    "a line of G-code": lambda a: a.send_gcode(["G28"]),
}


@pytest.mark.parametrize("control", list(_CONTROLS))
def test_a_control_is_refused_for_the_switches(control, watched):
    machine, adapter = watched
    machine.status.update(gcode_state="PAUSE" if control == "resume" else "RUNNING", mc_percent=40)
    adapter.get_state()
    _is_refused_for_the_switches(*_outcome(lambda: _CONTROLS[control](adapter)))
    assert machine.asked, "the printer was never asked"
    assert adapter.get_state().connected


def test_an_emergency_stop_it_turns_down_sends_the_person_to_the_machine(watched):
    machine, adapter = watched
    machine.status.update(gcode_state="RUNNING", mc_percent=40)
    adapter.get_state()
    done, words, _ = _outcome(adapter.emergency_stop)
    assert not done
    assert "did not stop it" in words and "Stop it at the machine now" in words


@pytest.mark.parametrize("stop", ["cancel", "emergency stop"])
def test_a_fault_after_a_stop_it_turned_down_is_noticed(stop, watched, monkeypatch):
    """The print was never stopped, so a fault is not the end of Kiln's own stop."""
    machine, adapter = watched
    noticed: list[int] = []
    monkeypatch.setattr(adapter, "_notice_fault", lambda code, _name: noticed.append(code))
    machine.status.update(gcode_state="RUNNING", mc_percent=40, print_error=0)
    adapter.get_state()
    _CONTROLS[stop](adapter)
    report = {"print": {"command": "push_status", "gcode_state": "FAILED", "print_error": 0x03008014}}
    adapter._on_message(None, None, mock.Mock(payload=json.dumps(report).encode(), topic="device/report"))
    assert noticed == [0x03008014]


def test_a_second_command_is_refused_too(watched):
    _, adapter = watched
    for _ in range(2):
        _is_refused_for_the_switches(*_outcome(lambda: adapter.set_bed_temp(60)))


def test_a_print_is_refused_for_the_switches(watched, monkeypatch):
    """The start itself is turned down, for a checked file already on a
    printer whose file port is open."""
    machine, adapter = watched
    files = mock.MagicMock()
    files.nlst.return_value = ["gasket.3mf"]
    monkeypatch.setattr(adapter, "_ftp_connect", lambda: files)
    adapter.get_state()
    _is_refused_for_the_switches(*_outcome(lambda: adapter._start_print_impl("gasket.3mf")))
    assert "project_file" in [command.get("command") for command in machine.asked]


@pytest.mark.parametrize("name", ["gasket.3mf", "gasket.gcode"])
def test_a_print_is_refused_for_the_switches_at_the_closed_file_port(name, watched):
    """Where the file is has to be read first."""
    _, adapter = watched
    adapter.get_state()
    _is_refused_for_the_switches(*_outcome(lambda: adapter.start_print(name)))


def test_a_file_is_refused_for_the_switches(watched, tmp_path):
    _, adapter = watched
    adapter.get_state()
    _is_refused_for_the_switches(*_outcome(lambda: adapter.upload_file(_file(tmp_path))))


@pytest.mark.parametrize("door", ["pause_print", "cancel_print", "set_temperature", "upload_file"])
def test_the_doors_a_person_uses_say_it_too(door, watched, tmp_path):
    machine, adapter = watched
    if door in ("pause_print", "cancel_print"):
        machine.status.update(gcode_state="RUNNING", mc_percent=40, nozzle_target_temper=220)
    adapter.get_state()
    asked = {
        "pause_print": lambda: srv.pause_print(printer_name=_NAME),
        "cancel_print": lambda: srv.cancel_print(printer_name=_NAME),
        "set_temperature": lambda: srv.set_temperature(bed_temp=60, printer_name=_NAME),
        "upload_file": lambda: srv.upload_file(file_path=_file(tmp_path), printer_name=_NAME),
    }[door]
    _is_refused_for_the_switches(*_outcome(asked))


def test_a_pause_it_turned_down_holds_no_heat(watched):
    """The print is still running: nothing is kept warm for it."""
    machine, adapter = watched
    machine.status.update(gcode_state="RUNNING", mc_percent=40, nozzle_target_temper=220, bed_target_temper=60)
    adapter.get_state()
    reply = srv._pause_print_on(adapter, _NAME)
    assert reply["success"] is False
    assert "keep_alive" not in reply
    assert not srv._pause_keepalive.is_running(adapter)


def test_nobody_is_promised_that_watching_works():
    said = " ".join(backend_for("bambu").first)
    assert "Kiln can read the printer's status" not in said
    assert "can at most read the printer's status" in said and "Bambu Handy" in said
