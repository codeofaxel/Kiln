"""A terminal command keeps to the question the person's app asks.

An app that asks the person before each thing Kiln does marks the commands
it runs in a terminal.  The commands that heat, move, feed or resume a
printer, or send a design to the person's Kiln account, are refused when
such an app ran them, before anything reaches a printer or the network.
Run by a person, or by any other app, the same commands go on as before.
Stopping, pausing, cooling and reading are never refused.

Each case runs the real command and watches the first thing it would use
to reach a printer or Kiln's servers.
"""

from __future__ import annotations

import json
from typing import Any

import click
import pytest
from click.testing import CliRunner

from kiln import agent_host
from kiln.cli import asks_first, history_commands
from kiln.cli import main as cli_main

MARKER = "HERMES_SESSION_ID"


class _Reach:
    """Stands where a command first reaches a printer or Kiln's servers:
    counts the calls and stops the command there."""

    def __init__(self, answer: Any = None) -> None:
        self.calls = 0
        self._answer = answer

    def __call__(self, *_args: Any, **_kwargs: Any) -> Any:
        self.calls += 1
        if self._answer is None:
            raise click.ClickException("stopped where the printer would be reached")
        return dict(self._answer)


_TOOL_SAID_NO = {"success": False, "error": {"code": "STOPPED_BY_THE_TEST", "message": "stopped by the test"}}
_SERVER_SAID_NO = {"status": "error", "error": "stopped by the test"}

#: Each held-back command: the words typed, where it first reaches out
#: (module path, attribute), and what that place answers (None stops the
#: command there).
HELD_BACK: dict[str, tuple[list[str], str, str, Any]] = {
    "temp --tool": (["temp", "--tool", "200"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "temp --bed": (["temp", "--bed", "60"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "temp --tool 0 --bed": (["temp", "--tool", "0", "--bed", "60"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "gcode": (["gcode", "G28"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "calibrate": (["calibrate"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "resume": (["resume"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "filament load": (["filament", "load"], "kiln.plugins.filament_handling_tools", "load_filament", _TOOL_SAID_NO),
    "filament unload": (["filament", "unload"], "kiln.plugins.filament_handling_tools", "unload_filament", _TOOL_SAID_NO),
    "filament purge": (["filament", "purge"], "kiln.plugins.filament_handling_tools", "purge_filament", _TOOL_SAID_NO),
    "filament wipe": (["filament", "wipe"], "kiln.plugins.filament_handling_tools", "wipe_nozzle", _TOOL_SAID_NO),
    "home": (["home"], "kiln.plugins.homing_tools", "home_axes", _TOOL_SAID_NO),
    "park": (["park"], "kiln.plugins.homing_tools", "park_head", _TOOL_SAID_NO),
    "cloud push": (["cloud", "push", "a-design"], "kiln.history_courier", "push", _SERVER_SAID_NO),
    "cloud auto-push on": (["cloud", "auto-push", "on"], "kiln.history_courier", "auto_push_setting", _SERVER_SAID_NO),
}

#: Commands in the safe direction, or that only read: never held back.
ALWAYS_RUN: dict[str, tuple[list[str], str, str, Any]] = {
    "temp": (["temp"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "temp --tool 0": (["temp", "--tool", "0"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "temp --tool 0 --bed 0": (["temp", "--tool", "0", "--bed", "0"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "pause": (["pause"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "cancel": (["cancel"], "kiln.cli.main", "_get_adapter_from_ctx", None),
    "emergency-stop": (["emergency-stop"], "kiln.emergency", "get_emergency_coordinator", None),
    "fan": (["fan", "--percent", "0"], "kiln.server", "set_fan", {"success": False, "error": "stopped by the test"}),
    "cloud auto-push off": (["cloud", "auto-push", "off"], "kiln.history_courier", "auto_push_setting", _SERVER_SAID_NO),
    "cloud auto-push status": (["cloud", "auto-push", "status"], "kiln.history_courier", "auto_push_setting", _SERVER_SAID_NO),
    "cloud auto-push": (["cloud", "auto-push"], "kiln.history_courier", "auto_push_setting", _SERVER_SAID_NO),
}


@pytest.fixture(autouse=True)
def _a_terminal_no_app_marked(monkeypatch):
    """Start from a person's own terminal: no app's marker, no app's word."""
    for name in (agent_host.APP_ENV, *(marker for marker, _app in agent_host._SHELL_MARKERS)):
        monkeypatch.delenv(name, raising=False)


def _typed(argv: list[str]) -> tuple[click.Group, list[str]]:
    """The group to run *argv* on: the ``kiln`` command itself, and for a
    ``cloud`` command this package's own group where the ``kiln`` command
    carries another's."""
    if argv[0] == "cloud" and cli_main.cli.commands.get("cloud") is not history_commands.cloud_group:
        return history_commands.cloud_group, argv[1:]
    return cli_main.cli, argv


def _run(case: tuple[list[str], str, str, Any], monkeypatch, *, json_mode: bool = True):
    """Run the command for real, watched at the place it first reaches out."""
    import importlib

    argv, module, attribute, answer = case
    reach = _Reach(answer)
    monkeypatch.setattr(importlib.import_module(module), attribute, reach)
    group, argv = _typed(argv)
    result = CliRunner().invoke(group, [*argv, "--json"] if json_mode else argv)
    return result, reach


def _code(result) -> str:
    try:
        return str(json.loads(result.output)["error"]["code"])
    except Exception:  # noqa: BLE001 -- an answer that is not an error has no code
        return ""


def _refused(result) -> bool:
    return _code(result) == asks_first.REFUSAL_CODE


# ---------------------------------------------------------------------------
# The held-back commands
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", list(HELD_BACK))
def test_run_by_an_app_that_asks_first_it_is_refused_before_anything_is_reached(name, monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    result, reach = _run(HELD_BACK[name], monkeypatch)
    assert result.exit_code == 1, result.output
    assert _refused(result), result.output
    assert reach.calls == 0


@pytest.mark.parametrize("name", list(HELD_BACK))
def test_run_by_a_person_it_goes_on_as_before(name, monkeypatch):
    result, reach = _run(HELD_BACK[name], monkeypatch)
    assert reach.calls == 1, result.output
    assert asks_first.REFUSAL_CODE not in result.output


@pytest.mark.parametrize("name", list(HELD_BACK))
def test_the_app_saying_which_it_is_refuses_it_too(name, monkeypatch):
    monkeypatch.setenv(agent_host.APP_ENV, "hermes")
    result, reach = _run(HELD_BACK[name], monkeypatch)
    assert result.exit_code == 1 and _refused(result), result.output
    assert reach.calls == 0


@pytest.mark.parametrize("said", ["none", "cursor", "claude-code", "0", ""])
def test_the_marker_refuses_it_whatever_the_app_says_of_itself(said, monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    monkeypatch.setenv(agent_host.APP_ENV, said)
    result, reach = _run(HELD_BACK["temp --tool"], monkeypatch)
    assert result.exit_code == 1 and _refused(result), result.output
    assert reach.calls == 0


def test_the_marker_refuses_it_beside_another_apps_marker(monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    monkeypatch.setenv("CLAUDECODE", "1")
    result, reach = _run(HELD_BACK["gcode"], monkeypatch)
    assert _refused(result), result.output
    assert reach.calls == 0


@pytest.mark.parametrize("off", ["0", "", " ", "false", "no", "off"])
def test_a_marker_switched_off_refuses_nothing(off, monkeypatch):
    monkeypatch.setenv(MARKER, off)
    result, reach = _run(HELD_BACK["temp --tool"], monkeypatch)
    assert reach.calls == 1, result.output
    assert not _refused(result)


@pytest.mark.parametrize(
    "env",
    [{agent_host.APP_ENV: "cursor"}, {"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t1"}, {agent_host.APP_ENV: "my own agent"}],
)
def test_another_app_is_not_refused(env, monkeypatch):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    result, reach = _run(HELD_BACK["gcode"], monkeypatch)
    assert reach.calls == 1, result.output
    assert not _refused(result)


def test_a_target_that_is_not_a_number_is_held_back_as_heat_is(monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    result, reach = _run((["temp", "--tool", "nan"], "kiln.cli.main", "_get_adapter_from_ctx", None), monkeypatch)
    assert _refused(result), result.output
    assert reach.calls == 0


# ---------------------------------------------------------------------------
# The safe direction always works
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", list(ALWAYS_RUN))
@pytest.mark.parametrize("env", [{MARKER: "abc"}, {agent_host.APP_ENV: "hermes"}])
def test_stopping_cooling_and_reading_are_never_refused(name, env, monkeypatch):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    result, reach = _run(ALWAYS_RUN[name], monkeypatch)
    assert reach.calls == 1, result.output
    assert asks_first.REFUSAL_CODE not in result.output


# ---------------------------------------------------------------------------
# What the person reads
# ---------------------------------------------------------------------------


def test_the_refusal_says_what_happened_why_and_what_works(monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    result, reach = _run(HELD_BACK["temp --tool"], monkeypatch, json_mode=False)
    said = " ".join(result.output.split())
    assert result.exit_code == 1 and reach.calls == 0
    assert "Kiln did not run this" in said
    assert "Hermes Agent asks you before each thing Kiln does" in said
    assert "in the chat" in said and "your own terminal" in said
    assert MARKER not in said and "abc" not in said


def test_the_json_answer_carries_the_same_words(monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    result, _reach = _run(HELD_BACK["home"], monkeypatch)
    error = json.loads(result.output)["error"]
    assert error["code"] == asks_first.REFUSAL_CODE
    assert error["message"] == asks_first.refusal_words("hermes")


# ---------------------------------------------------------------------------
# Which app ran the command
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "app"),
    [
        ({}, ""),
        ({MARKER: "abc"}, "hermes"),
        ({MARKER: "abc", agent_host.APP_ENV: "none"}, "hermes"),
        ({MARKER: "abc", agent_host.APP_ENV: "cursor"}, "hermes"),
        ({MARKER: "abc", "CLAUDECODE": "1"}, "hermes"),
        ({agent_host.APP_ENV: "hermes"}, "hermes"),
        ({agent_host.APP_ENV: "Hermes Agent"}, "hermes"),
        ({MARKER: "0"}, ""),
        ({MARKER: ""}, ""),
        ({agent_host.APP_ENV: "cursor"}, ""),
        ({agent_host.APP_ENV: "none"}, ""),
        ({"CLAUDECODE": "1"}, ""),
    ],
)
def test_which_app_ran_the_command(env, app):
    assert asks_first.app_that_asks_first(env) == app


def test_the_shell_names_the_app_by_its_marker():
    assert agent_host.app_from_shell({MARKER: "abc"}) == "hermes"
    assert agent_host.apps_marked_in_shell({MARKER: "abc", "CLAUDECODE": "1"}) == {"hermes", "claude-code"}
    assert agent_host.apps_marked_in_shell({MARKER: "0", agent_host.APP_ENV: "hermes"}) == frozenset()


def test_every_app_that_asks_first_is_a_listed_app_a_person_can_name():
    marked = {app for _marker, app in agent_host._SHELL_MARKERS}
    for app in asks_first.APPS_THAT_ASK_FIRST:
        assert app in agent_host.APPS and app != agent_host.APP_OTHER
        assert app in marked
        assert "This app" not in asks_first.refusal_words(app)
