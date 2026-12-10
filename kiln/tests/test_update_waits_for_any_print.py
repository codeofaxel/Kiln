"""Kiln's update restart asks the printers, so it never cuts off a print started elsewhere.

A print started from the web app, the terminal or the printer's own screen has
no watcher in the MCP server, yet that server may be running its speed
schedule or holding the temperature a paused print must reheat to.  Before
it restarts, Kiln asks every printer it knows whether it is in a job, the
same check the sibling-server cleanup makes
(:func:`kiln.serve_siblings.printing_now`), and waits; a printer it cannot
read holds the restart too, and the reply names it.

Through the registered ``upgrade_kiln`` tool, the reply hook and the
required-update door, with the restart recorded instead of run.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import kiln.server as server
from kiln import self_update, update_restart, version_check
from kiln.printers.base import PrinterAdapter, PrinterState, PrinterStatus
from kiln.registry import PrinterRegistry

UPDATED = {
    "ok": True, "status": "updated", "current": "1.6.0", "installed": "1.6.1",
    "restart_required": True, "message": "Updated Kiln 1.6.0 → 1.6.1. " + self_update.RESTART_NOTE,
}


class _Result:
    def __init__(self) -> None:
        self.structuredContent = {"success": True}
        self.isError = False
        self.content: list = []


def _printer(state: PrinterStatus | None) -> MagicMock:
    """A printer this process knows and is not watching, in *state*, or one
    that cannot be read (``None``)."""
    printer = MagicMock(spec=PrinterAdapter)
    printer.name = "moonraker"
    if state is None:
        printer.get_state.side_effect = ConnectionError("no answer")
    else:
        printer.get_state.return_value = PrinterState(state=state, connected=True)
    return printer


@pytest.fixture(autouse=True)
def _computer(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.delenv(self_update.MANAGED_UPDATE_ENV, raising=False)
    monkeypatch.setattr(self_update, "perform_upgrade", lambda **_kw: dict(UPDATED))
    monkeypatch.setattr(version_check, "installed_version", lambda: "1.6.1")
    monkeypatch.setattr("kiln.daily_stats.record_update_nudge", lambda stage: None)
    monkeypatch.setattr(server, "_print_watchdogs", {})
    monkeypatch.setattr(server, "_watchers", {})
    monkeypatch.setattr(server, "_first_layer_monitors", {})
    monkeypatch.setattr(server, "_registry", PrinterRegistry())
    update_restart._reset_for_tests()
    update_restart.mark_serving()
    yield
    update_restart._reset_for_tests()


@pytest.fixture
def restarts(monkeypatch) -> list:
    seen: list = []

    def schedule(clean_env: bool = True, *, on_failure=None) -> dict:
        seen.append(on_failure)
        return {"relaunch": "in-place", "relaunch_note": "", "stripped": [], "keeps_connection": True}

    monkeypatch.setattr(server, "_schedule_restart", schedule)
    return seen


@pytest.fixture
def cycles(monkeypatch) -> list:
    seen: list = []
    monkeypatch.setattr("kiln.cli.bridge_commands.cycle_running_bridge", lambda: seen.append(1) or True)
    return seen


@pytest.fixture
def bridge(tmp_path):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    state = Path(tmp_path, ".kiln", "bridge.state")
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"pid": proc.pid, "connected": True, "version": "1.6.0"}))
    yield state
    proc.kill()
    proc.wait()


@pytest.fixture
def upgrade_kiln():
    from kiln.plugins.utility_tools import _UtilityToolsPlugin

    tools: dict[str, Any] = {}

    class _MCP:
        def tool(self, **_kwargs):
            def deco(fn):
                tools[fn.__name__] = fn
                return fn

            return deco

    _UtilityToolsPlugin().register(_MCP())
    return tools["upgrade_kiln"]


def _reply() -> dict | None:
    result = _Result()
    update_restart._at_reply(result, None, "printer_status")
    return result.structuredContent.get(update_restart.RESULT_KEY)


@pytest.mark.parametrize("state", [PrinterStatus.PRINTING, PrinterStatus.PAUSED], ids=["printing", "paused"])
def test_a_print_started_elsewhere_holds_the_restart(upgrade_kiln, restarts, cycles, bridge, state):
    server._get_registry().register("garage", _printer(state))
    out = upgrade_kiln(confirm=True)
    assert restarts == [] and cycles == [], "restarted while a printer was in a job"
    assert out["restart"] == "after_print" and "garage" in out["message"]


def test_a_printer_kiln_cannot_read_holds_the_restart_and_is_named(upgrade_kiln, restarts, cycles, bridge):
    server._get_registry().register("garage", _printer(None))
    out = upgrade_kiln(confirm=True)
    assert restarts == [] and cycles == []
    assert "garage" in out["message"] and "could not" in out["message"]


def test_the_owed_restart_waits_for_the_printer_then_happens(upgrade_kiln, restarts, cycles, monkeypatch):
    monkeypatch.setattr(update_restart, "_PRINTERS_RECHECK_S", 0.0, raising=False)
    printer = _printer(PrinterStatus.PRINTING)
    server._get_registry().register("garage", printer)
    upgrade_kiln(confirm=True)
    assert _reply() is None and restarts == [], "restarted while the printer still printed"
    printer.get_state.return_value = PrinterState(state=PrinterStatus.IDLE, connected=True)
    said = _reply()
    assert said and said["restarting"] is True and len(restarts) == 1


def test_a_required_update_waits_for_the_printer_too(restarts, cycles):
    server._get_registry().register("garage", _printer(PrinterStatus.PAUSED))
    assert update_restart.finish_on_disk("1.6.1") == "after_print"
    assert restarts == []


def test_an_idle_printer_lets_the_restart_happen_now(upgrade_kiln, restarts, cycles):
    server._get_registry().register("garage", _printer(PrinterStatus.IDLE))
    out = upgrade_kiln(confirm=True)
    assert out["restart"] == "now" and len(restarts) == 1
