"""Every way an emergency stop can be declined or fail, through the real path.

A stop is recorded as done only when a stop command reached the printer.  A
stop Kiln declines (the one-printer rule: Kiln is working with another
printer) sent nothing: it is never latched, never marks that printer's print
as cancelled, and its record names the machine's own controls.  A stop Kiln
tried and could not confirm is never a success; it holds new prints on that
printer until the stop is cleared, and says so.

Pinned through the real coordinator and the real sending function
(:meth:`kiln.emergency.EmergencyCoordinator._send_emergency_gcode`), the real
one-printer rule, and the real USB adapter on stand-in Marlin ports
(``tests/_saved_printer_kinds.py``) whose writes can be made to fail.  The doors a
person stops a printer through (the ``emergency_stop`` tool and
``kiln emergency-stop``) say the same.  The last test proves the check itself
catches a declined stop that is latched anyway.
"""

from __future__ import annotations

import json
import sys
import types
import uuid

import pytest
from click.testing import CliRunner

import kiln.registry as registry_module
import kiln.server as server
from kiln import emergency
from kiln.auto_record_hook import cancel_intent_pending
from kiln.emergency import EmergencyCoordinator
from kiln.printers import engagement
from kiln.registry import PrinterRegistry

from ._saved_printer_kinds import OpenPort

STOP_COMMANDS = {"M112", "M104 S0", "M140 S0", "M84"}


class _Port(OpenPort):
    """A Marlin stand-in on a port whose writes can fail: ``broken`` fails
    every write, ``fail_writes`` fails that many and then works."""

    broken = False
    fail_writes = 0

    def write(self, data: bytes) -> int:
        if self.broken or self.fail_writes > 0:
            self.fail_writes = max(0, self.fail_writes - 1)
            raise OSError(5, "Input/output error")
        return super().write(data)

    def _command(self, command: str) -> None:
        if self.saving is None and command.partition(" ")[0].upper() == "M27":
            self._say("SD printing byte 1000/690000" if self.printing else "Not SD printing", "ok")
            return
        super()._command(command)


@pytest.fixture
def shop(tmp_path, monkeypatch):
    """Two USB printers, A and B, on the plan that runs one printer at a time."""
    from kiln.printers.serial_adapter import SerialPrinterAdapter

    monkeypatch.setenv("KILN_HOME", str(tmp_path / ".kiln"))
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: False)
    ports: dict[str, _Port] = {}

    def _open(*args, **kwargs):
        where = kwargs.get("port") or args[0]
        port = ports.setdefault(where, _Port())
        port.port, port.timeout, port.is_open = where, kwargs.get("timeout", port.timeout), True
        return port

    fake = types.ModuleType("serial")
    fake.Serial = _open
    fake.SerialException = type("SerialException", (OSError,), {})
    monkeypatch.setitem(sys.modules, "serial", fake)

    registry = PrinterRegistry()
    monkeypatch.setattr(registry_module, "_registry_singleton", registry)
    monkeypatch.setattr(server, "_registry", registry)
    coordinator = EmergencyCoordinator()
    monkeypatch.setattr(emergency, "_coordinator", coordinator)

    tag = uuid.uuid4().hex[:8]
    printers = {}
    for key in ("a", "b"):
        name, port = f"shop-{key}-{tag}", f"/dev/stand-in-{key}-{tag}"
        adapter = SerialPrinterAdapter(port=port, timeout=0.3)
        registry.register(name, adapter)
        printers[key] = types.SimpleNamespace(name=name, adapter=adapter, port=ports[port])
    return types.SimpleNamespace(registry=registry, coordinator=coordinator, **printers)


def _fresh_rate_limits() -> None:
    limiter = server._tool_limiter
    for table in (limiter._call_history, limiter._last_call, limiter._block_history, limiter._cooldown_until):
        table.clear()


def _kiln_works_with(printer) -> None:
    """Kiln started a print on *printer*, which is printing it now."""
    printer.port.printing = "PART.GCO"
    engagement.engage(printer.adapter, None, reason="started", label=printer.name)


def _stops_received(printer) -> list[str]:
    return [line for line in printer.port.received if line in STOP_COMMANDS]


def _outcome(shop, printer) -> dict:
    """Stop *printer* through the coordinator; what came of it."""
    record = shop.coordinator.emergency_stop(printer.name)
    return {
        "record": record,
        "latched": shop.coordinator.is_stopped(printer.name),
        "received": _stops_received(printer),
        "marked_cancelled": cancel_intent_pending(printer.name),
    }


def _problems(way: str, outcome: dict) -> list[str]:
    """What breaks the rule, in words.  A success needs a stop the printer
    received; a declined stop is never latched or marked cancelled."""
    record, problems = outcome["record"], []
    if record.success and not outcome["received"]:
        problems.append(f"{way}: recorded as stopped, but the printer received no stop")
    if way.startswith("declined"):
        if outcome["latched"]:
            problems.append(f"{way}: latched as stopped, though nothing was sent")
        if outcome["marked_cancelled"]:
            problems.append(f"{way}: its running print was marked cancelled")
        if outcome["received"] or record.gcode_sent or record.actions_taken:
            problems.append(f"{way}: commands are recorded or received for a stop Kiln declined")
    if not record.success and "power switch" not in (record.error or ""):
        problems.append(f"{way}: a stop that did not go through does not say to use the machine's own controls")
    if "Partial G-code" in (record.error or ""):
        problems.append(f"{way}: the record speaks in Kiln's internals")
    return problems


def _declined(shop):
    _kiln_works_with(shop.a)
    return shop.b


def _the_printer_kiln_works_with(shop):
    _kiln_works_with(shop.a)
    return shop.a


def _nothing_engaged(shop):
    return shop.b


def _port_takes_no_writes(shop):
    shop.b.port.broken = True
    return shop.b


def _own_stop_unwritten_then_sent(shop):
    shop.b.port.fail_writes = 1
    return shop.b


#: Every way a stop can go: (what was set up, latched afterwards, a success, the printer received a stop).
WAYS = {
    "declined: Kiln is working with another printer": (_declined, False, False, False),
    "the printer Kiln is working with": (_the_printer_kiln_works_with, True, True, True),
    "no printer engaged yet": (_nothing_engaged, True, True, True),
    "a USB port that takes no writes": (_port_takes_no_writes, True, False, False),
    "the printer's own stop unwritten, the stop commands then sent": (_own_stop_unwritten_then_sent, True, True, True),
}


@pytest.mark.parametrize("way", list(WAYS))
def test_every_way_a_stop_can_go(shop, way):
    set_up, latched, success, received = WAYS[way]
    outcome = _outcome(shop, set_up(shop))

    assert _problems(way, outcome) == []
    assert outcome["latched"] is latched
    assert outcome["record"].success is success
    assert bool(outcome["received"]) is received


def test_a_declined_stop_names_the_machines_own_controls(shop):
    outcome = _outcome(shop, _declined(shop))

    error = outcome["record"].error
    assert error.startswith("Not stopped by Kiln:")
    assert shop.a.name in error
    assert "own controls" in error and "power switch" in error


def test_the_stop_tool_says_a_declined_stop_is_not_a_success(shop):
    _kiln_works_with(shop.a)
    _fresh_rate_limits()

    reply = server.emergency_stop(printer_name=shop.b.name)

    assert reply["success"] is False
    assert reply["emergency_stop"]["error"].startswith("Not stopped by Kiln:")
    assert not shop.coordinator.is_stopped(shop.b.name)
    assert _stops_received(shop.b) == []


def test_the_stop_tool_says_when_it_reached_no_printer(shop, monkeypatch):
    monkeypatch.setattr(registry_module, "_registry_singleton", PrinterRegistry())
    monkeypatch.setattr(server, "_registry", registry_module._registry_singleton)
    _fresh_rate_limits()

    reply = server.emergency_stop()

    assert reply["success"] is False
    assert reply["error"]["code"] == "NO_PRINTER_REACHED"
    assert reply["error"]["message"] == emergency.NO_PRINTER_STOPPED


def test_the_terminal_never_calls_a_declined_stop_held(shop):
    from kiln.cli import main as cli_main

    _kiln_works_with(shop.a)

    result = CliRunner().invoke(
        cli_main.cli, ["emergency-stop", "--json", "--printer", shop.b.name], catch_exceptions=False,
    )

    reply = json.loads(result.output)
    assert result.exit_code == 1
    assert "Not stopped by Kiln" in reply["error"]["message"]
    assert "will start nothing" not in reply["error"]["message"]
    assert not shop.coordinator.is_stopped(shop.b.name)


def test_the_terminal_says_when_a_stop_of_every_printer_reached_none(shop, monkeypatch):
    from kiln.cli import main as cli_main

    monkeypatch.setattr(registry_module, "_registry_singleton", PrinterRegistry())
    monkeypatch.setattr(server, "_registry", registry_module._registry_singleton)
    monkeypatch.setattr(cli_main, "_list_configured_printer_names", lambda: [])
    monkeypatch.setattr("kiln.cli.config.configured_printer_name", lambda name=None: None)

    result = CliRunner().invoke(cli_main.cli, ["emergency-stop", "--json", "--all"], catch_exceptions=False)

    reply = json.loads(result.output)
    assert result.exit_code == 1
    assert reply["error"] == {"code": "NO_PRINTER_REACHED", "message": emergency.NO_PRINTER_STOPPED}


def test_a_stop_of_every_printer_stops_one_machine_once(shop):
    """``default`` beside a saved name is the same printer: one stop, under
    the name its owner chose."""
    shop.registry.register("default", shop.a.adapter)

    records = shop.coordinator.emergency_stop_all()

    assert sorted(r.printer_id for r in records) == sorted([shop.a.name, shop.b.name])
    assert _stops_received(shop.a).count("M112") == 1


def test_the_check_catches_a_declined_stop_latched_anyway(shop, monkeypatch):
    """The check above can fail: with the refusal swallowed like any other
    failure, the declined stop is latched and the check says so."""

    class _NeverRaised(Exception):
        pass

    monkeypatch.setattr(emergency, "_engagement_refusal", lambda: _NeverRaised)
    way = "declined: Kiln is working with another printer"

    problems = _problems(way, _outcome(shop, _declined(shop)))

    assert any("latched as stopped" in problem for problem in problems)
