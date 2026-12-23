"""Kiln restarts itself, and its bridge, to finish an update; never mid-print.

Through the registered ``upgrade_kiln`` tool and the reply hook, with the
restart scheduler and the bridge restart recorded instead of run (nothing in
the test process is replaced or stopped), a sleeping process standing in for
a running bridge, a printer watchdog standing in for a watched print, and
Kiln's print records in a throwaway home.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import click
import pytest

import kiln.server as server
from kiln import self_update, update_restart, version_check
from kiln.cli_command import kiln_command

UPDATED = {
    "ok": True, "status": "updated", "current": "1.6.0", "installed": "1.6.1",
    "restart_required": True, "message": "Updated Kiln 1.6.0 → 1.6.1. " + self_update.RESTART_NOTE,
}


class _Result:
    """A tool result as the lowlevel handler hands it to a reply hook."""

    def __init__(self) -> None:
        self.structuredContent = {"success": True}
        self.isError = False
        self.content: list = []


class _Watchdog:
    """A print watchdog whose print is still running."""

    running = True

    def status(self) -> dict:
        return {"running": self.running, "flags": []}

    def stop(self, timeout: float | None = None) -> None:
        self.running = False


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
    update_restart._reset_for_tests()
    update_restart.mark_serving()
    yield
    update_restart._reset_for_tests()


@pytest.fixture
def restarts(monkeypatch) -> list:
    """Each scheduled restart of this process, by its failure callback."""
    seen: list = []

    def schedule(clean_env: bool = True, *, on_failure=None) -> dict:
        seen.append(on_failure)
        return {"relaunch": "in-place", "relaunch_note": "", "stripped": [], "keeps_connection": True}

    monkeypatch.setattr(server, "_schedule_restart", schedule)
    return seen


@pytest.fixture
def cycles(monkeypatch) -> list:
    """Each bridge restart, recorded instead of run."""
    seen: list = []

    def cycle() -> bool:
        seen.append(time.time())
        return True

    monkeypatch.setattr("kiln.cli.bridge_commands.cycle_running_bridge", cycle)
    return seen


@pytest.fixture
def bridge(tmp_path):
    """A bridge running on this computer, on Kiln 1.6.0."""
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


def test_an_update_restarts_kiln_and_its_bridge_at_once(upgrade_kiln, restarts, cycles, bridge):
    out = upgrade_kiln(confirm=True)

    assert out["restart"] == "now" and out["restart_required"] is False
    assert out["message"] == (
        "Kiln is updated to 1.6.1 and restarting now, along with its bridge on this "
        "computer; it will be back in a few seconds."
    )
    assert len(restarts) == 1 and len(cycles) == 1


def test_with_no_bridge_only_kiln_restarts(upgrade_kiln, restarts, cycles):
    out = upgrade_kiln(confirm=True)

    assert out["message"] == "Kiln is updated to 1.6.1 and restarting now; it will be back in a few seconds."
    assert len(restarts) == 1 and cycles == []


def test_a_watched_print_holds_the_restart_until_it_ends(upgrade_kiln, restarts, cycles, bridge):
    server._print_watchdogs["garage"] = _Watchdog()

    out = upgrade_kiln(confirm=True)

    assert out["restart"] == "after_print" and out["restart_required"] is False
    assert out["message"] == (
        "Kiln is updated to 1.6.1. A print is running on garage, so Kiln and its bridge on "
        "this computer will restart after it finishes, the next time Kiln is used; that "
        "takes a few seconds."
    )
    assert restarts == [] and cycles == []
    assert _reply() is None and restarts == [], "restarted while the print was still watched"

    server._install_print_lifecycle_hooks()
    from kiln.printers.base import fire_print_ended_hooks

    fire_print_ended_hooks("garage")
    said = _reply()

    assert said and said["restarting"] is True
    assert said["say"] == (
        "The print has finished, so Kiln is restarting now to finish updating to 1.6.1, "
        "along with its bridge on this computer; it will be back in a few seconds."
    )
    assert len(restarts) == 1 and len(cycles) == 1
    assert _reply() is None and len(restarts) == 1, "a restart is owed once"


def test_a_print_kiln_started_elsewhere_holds_only_the_bridge(upgrade_kiln, restarts, cycles, bridge):
    from kiln.persistence import get_db

    get_db().open_pending_outcome(job_id="start:garage:1", printer_name="garage", file_name="cube.gcode")

    out = upgrade_kiln(confirm=True)

    assert out["message"] == (
        "Kiln is updated to 1.6.1 and restarting now; it will be back in a few seconds. "
        "Kiln's bridge on this computer restarts onto it once nothing is printing."
    )
    assert len(restarts) == 1 and cycles == []
    assert update_restart.open_prints(now=time.time() + 25 * 3600) == [], "a day-old record holds nothing"


def test_a_bridge_that_cannot_restart_is_given_the_line(upgrade_kiln, restarts, bridge, monkeypatch):
    def signed_out() -> bool:
        raise click.ClickException("Sign in so the relay can route to you")

    monkeypatch.setattr("kiln.cli.bridge_commands.cycle_running_bridge", signed_out)

    out = upgrade_kiln(confirm=True)

    assert out["restart"] == "now" and len(restarts) == 1
    assert out["message"].endswith(
        "Kiln's bridge on this computer didn't restart, so it's still on the older version; "
        f"restart it once with `{kiln_command('bridge restart')}`."
    )


def test_a_kiln_that_cannot_restart_itself_says_the_line(upgrade_kiln, restarts, cycles, bridge):
    update_restart._reset_for_tests()  # not the MCP server an AI app started

    out = upgrade_kiln(confirm=True)

    assert out["restart"] == "by_hand" and out["restart_required"] is True
    assert out["message"] == (
        "Kiln is updated to 1.6.1. Restart Kiln once (or your AI app) to finish, at a moment "
        "nothing is printing; it takes about ten seconds. Kiln's bridge on this computer has "
        "restarted onto it."
    )
    assert restarts == []


def test_a_restart_that_fails_is_said_on_the_next_reply(upgrade_kiln, restarts, cycles):
    upgrade_kiln(confirm=True)
    restarts[0](OSError("exec failed"))

    said = _reply()

    assert said == {
        "restarting": False,
        "say": "Kiln is updated to 1.6.1 but couldn't restart itself. Restart Kiln once (or your "
               "AI app) to finish, at a moment nothing is printing; it takes about ten seconds.",
        "note": update_restart._BY_HAND_NOTE,
    }
    assert _reply() is None


def test_the_shared_hosted_server_restarts_nothing(upgrade_kiln, restarts, cycles, bridge, monkeypatch):
    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
    started: list = []
    monkeypatch.setattr(update_restart.threading, "Thread", lambda *a, **k: started.append(k))

    out = upgrade_kiln(confirm=True)
    update_restart._owed = {"version": "1.6.1"}
    reply = _reply()
    caught_up = update_restart.catch_up_bridge()
    update_restart.kick_bridge_catch_up()

    assert "restart" not in out and out["message"] == UPDATED["message"]
    assert reply is None and caught_up == update_restart.NOT_RUNNING and started == []
    assert restarts == [] and cycles == []


def test_a_kiln_start_catches_up_a_bridge_on_an_older_kiln(cycles, bridge):
    assert update_restart.catch_up_bridge() == update_restart.RESTARTED
    assert len(cycles) == 1

    bridge.write_text(json.dumps({**json.loads(bridge.read_text()), "version": "1.6.1"}))
    assert update_restart.catch_up_bridge() == update_restart.CURRENT

    bridge.write_text(json.dumps({**json.loads(bridge.read_text()), "version": ""}))
    assert update_restart.catch_up_bridge() == update_restart.CURRENT, "an unknown version is not called old"
    assert len(cycles) == 1


def test_a_kiln_start_leaves_a_bridge_alone_while_a_print_is_open(cycles, bridge):
    from kiln.persistence import get_db

    get_db().open_pending_outcome(job_id="start:garage:2", printer_name="garage", file_name="cube.gcode")

    assert update_restart.catch_up_bridge() == update_restart.WAITING
    assert cycles == []


def test_kiln_self_update_restarts_the_bridge(cycles, bridge, monkeypatch):
    from click.testing import CliRunner

    from kiln.cli.main import cli

    monkeypatch.setattr(version_check, "latest_version", lambda *a, **k: "1.6.1")
    monkeypatch.setattr(self_update, "update_argvs", lambda **_kw: [["uv", "tool", "install", "kiln3d"]])
    monkeypatch.setattr("kiln.cli.main.run_program.call", lambda cmd, **_: 0)

    out = CliRunner().invoke(cli, ["self-update", "--yes"])

    assert out.exit_code == 0, out.output
    assert "Kiln's bridge on this computer restarted onto the new version." in out.output
    assert len(cycles) == 1
