"""A terminal command keeps to the question the person's app asks.

An app that asks the person before each thing Kiln does marks the commands
it runs in a terminal.  Run by such an app, a ``kiln`` command goes on only
when it is listed in ``asks_first.RUNS_FOR_AN_APP_THAT_ASKS_FIRST``; every
other command is refused before anything of it runs.  Run by a person, or by
any other app, every command goes on as before.

The census walks the command tree this install really has and types every
command there is.  No command's own code runs in it: a command that gets
past the check is only noted as reached.
"""

from __future__ import annotations

import json
from typing import Any

import click
import pytest
from click.testing import CliRunner

from kiln import agent_host, consent_windows, print_signoff, surface
from kiln.cli import asks_first, consent_commands
from kiln.cli import main as cli_main
from kiln.cli import print_gate as cli_print_gate

MARKER = "HERMES_SESSION_ID"
ALLOWED = asks_first.RUNS_FOR_AN_APP_THAT_ASKS_FIRST


def _paths(group: click.Group, above: tuple[str, ...] = ()) -> list[str]:
    """Every command path under *group* that runs something: each command,
    and each group that runs with none of its commands named."""
    found: list[str] = []
    for name in sorted(group.commands):
        command = group.commands[name]
        here = (*above, name)
        if isinstance(command, click.Group):
            if command.invoke_without_command:
                found.append(" ".join(here))
            found.extend(_paths(command, here))
        else:
            found.append(" ".join(here))
    return found


EVERY_COMMAND = _paths(cli_main.cli)
NOT_ALLOWED = [path for path in EVERY_COMMAND if path not in ALLOWED]


@pytest.fixture(autouse=True)
def _a_terminal_no_app_marked(monkeypatch):
    """Start from a person's own terminal: no app's marker, no app's word,
    no door declared for the process."""
    for name in (agent_host.APP_ENV, "KILN_SKIP_PREVIEW_GATE", *(marker for marker, _app in agent_host._SHELL_MARKERS)):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(surface, "_surface", None)


@pytest.fixture
def reached(monkeypatch) -> list[str]:
    """Stand in for every command's own code: a command that would run is
    noted by its path and nothing of it runs.  Reading the words typed and
    finding the command stay click's own."""
    seen: list[str] = []

    def note(self: click.Command, ctx: click.Context) -> None:
        seen.append(ctx.command_path)

    def no_printer(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a printer was reached")

    monkeypatch.setattr(click.Command, "invoke", note)
    monkeypatch.setattr(cli_main, "_get_adapter_from_ctx", no_printer)
    return seen


def _type(words: list[str]):
    return CliRunner().invoke(cli_main.cli, words, prog_name="kiln")


def _ran(reached: list[str], path: str) -> bool:
    return f"kiln {path}" in reached


def _code(result) -> str:
    try:
        return str(json.loads(result.stdout)["error"]["code"])
    except Exception:  # noqa: BLE001 -- an answer that is not an error has no code
        return ""


def _refused(result) -> bool:
    return result.exit_code == 1 and _code(result) == asks_first.REFUSAL_CODE


# ---------------------------------------------------------------------------
# The census: every command this install has
# ---------------------------------------------------------------------------


def test_the_census_found_the_tree():
    assert len(EVERY_COMMAND) > 150
    assert {"print", "status", "consent window", "cloud push"} <= set(EVERY_COMMAND)


@pytest.mark.parametrize("path", NOT_ALLOWED)
def test_a_command_not_on_the_list_is_refused_before_it_starts(path, monkeypatch, reached):
    monkeypatch.setenv(MARKER, "abc")
    result = _type([*path.split(), "--json"])
    assert _refused(result), result.output
    assert reached == []


@pytest.mark.parametrize("path", sorted(ALLOWED))
def test_a_command_on_the_list_is_not_refused(path, monkeypatch, reached):
    monkeypatch.setenv(MARKER, "abc")
    result = _type(path.split())
    assert asks_first.REFUSAL_CODE not in result.output
    assert "Kiln did not run this" not in result.output
    # It ran, or click turned it back for something it needs typed.
    assert _ran(reached, path) or result.exit_code == 2, result.output


@pytest.mark.parametrize("path", sorted(ALLOWED))
def test_every_command_on_the_list_is_a_real_command(path):
    assert path in EVERY_COMMAND
    assert ALLOWED[path].strip()


#: Commands that start, heat, move, feed, upload, flash, open a standing yes
#: or change a setting.  None may ever be listed.
NEVER_LISTED = (
    "print", "slice", "generate-and-print", "upload", "resume", "calibrate", "temp", "gcode", "home", "park",
    "fan", "speed", "light", "level", "filament load", "filament unload", "filament purge", "filament wipe",
    "firmware update", "firmware rollback", "queue submit", "ingest watch", "ingest service start",
    "emergency-clear", "plate clear", "consent window", "consent extend", "autonomy set", "autonomy configure",
    "cloud push", "cloud release push", "cloud feature push", "cloud preset push", "design unlock",
    "self-update", "restore", "auth", "use", "trust", "setup", "agent", "bridge start", "bridge enable",
    "order place", "material set", "sharing on", "accept-terms",
)


@pytest.mark.parametrize("path", NEVER_LISTED)
def test_nothing_that_acts_is_on_the_list(path):
    assert path not in ALLOWED


#: The same commands typed the way they are used, with what they take.
TYPED_IN_FULL = (
    ["print", "part.gcode"],
    ["-p", "shop", "print", "part.gcode"],
    ["slice", "part.stl", "--print"],
    ["generate-and-print", "a cube"],
    ["queue", "submit", "part.gcode"],
    ["ingest", "watch", "--dir", ".", "--auto-queue"],
    ["level", "--trigger"],
    ["firmware", "update"],
    ["upload", "part.gcode"],
    ["fan", "--percent", "100"],
    ["speed", "sport"],
    ["emergency-clear"],
    ["plate", "clear"],
    ["consent", "window", "--for", "2h"],
    ["consent", "extend", "w1", "--for", "2h"],
    ["autonomy", "set", "2"],
    ["temp", "--tool", "200"],
    ["temp", "--tool", "0"],
    ["temp"],
    ["gcode", "G28"],
    ["gcode", "M105"],
    ["gcode", "M104 S0"],
    ["gcode", "--", "G28", "--help"],
    ["home", "--plan"],
    ["print", "--printer", "--help", "part.gcode"],
)


@pytest.mark.parametrize("words", TYPED_IN_FULL, ids=" ".join)
def test_typed_in_full_it_is_refused_whole(words, monkeypatch, reached):
    monkeypatch.setenv(MARKER, "abc")
    result = _type([*words, "--json"])
    assert _refused(result), result.output
    assert reached == []


# ---------------------------------------------------------------------------
# Help, the version, and how Kiln itself starts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "words",
    [["print", "--help"], ["gcode", "--help"], ["consent", "window", "--help"], ["consent", "--help"], ["--help"]],
    ids=" ".join,
)
def test_help_is_shown_for_a_refused_command(words, monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    result = _type(words)
    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output
    assert "Kiln did not run this" not in result.output


def test_the_version_is_shown(monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    result = _type(["--version"])
    assert result.exit_code == 0, result.output
    assert "version" in result.output and "Kiln did not run this" not in result.output


def test_serve_starts_the_server_the_apps_tools_run_through(monkeypatch):
    """The app starts Kiln with ``kiln serve``, marked like every command it
    runs: refusing it would leave the app with no Kiln at all."""
    import kiln.server

    started: list[bool] = []
    monkeypatch.setattr(kiln.server, "main", lambda: started.append(True))
    monkeypatch.setattr(cli_main, "_enforce_terms_gate", lambda: None)
    monkeypatch.setenv(MARKER, "abc")
    result = _type(["serve"])
    assert "Kiln did not run this" not in result.output
    assert started == [True], result.output
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("path", ["serve", "bridge restart"])
def test_how_kiln_starts_itself_is_on_the_list(path):
    assert path in ALLOWED


def test_a_server_the_app_is_served_from_is_not_a_terminal_command(monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    assert asks_first.typed_by_an_app_that_asks_first() is True
    surface.set_surface("mcp")
    assert asks_first.typed_by_an_app_that_asks_first() is False
    monkeypatch.setenv("KILN_SURFACE", "cli")
    assert asks_first.typed_by_an_app_that_asks_first() is False


def test_saying_it_is_a_server_does_not_make_a_terminal_command_one(monkeypatch):
    monkeypatch.setenv(MARKER, "abc")
    surface.set_surface("cli")
    monkeypatch.setenv("KILN_SURFACE", "mcp")
    assert asks_first.typed_by_an_app_that_asks_first() is True


# ---------------------------------------------------------------------------
# A check that cannot be made lets the command run
# ---------------------------------------------------------------------------


def _breaks(*_args: Any, **_kwargs: Any) -> Any:
    raise RuntimeError("the check broke")


@pytest.mark.parametrize("part", ["app_that_asks_first", "typed_command", "refusal_words"])
def test_a_check_that_breaks_lets_the_command_run(part, monkeypatch, reached):
    monkeypatch.setenv(MARKER, "abc")
    monkeypatch.setattr(asks_first, part, _breaks)
    result = _type(["gcode", "G28", "--json"])
    assert not _refused(result), result.output
    assert _ran(reached, "gcode")


def test_an_environment_that_cannot_be_read_marks_no_app():
    class Unreadable:
        def get(self, *_args: Any) -> Any:
            raise RuntimeError("no environment")

    assert asks_first.app_that_asks_first(Unreadable()) == ""


# ---------------------------------------------------------------------------
# Who is refused
# ---------------------------------------------------------------------------

_A_FEW = (
    ("gcode", ["gcode", "G28"]),
    ("temp", ["temp", "--tool", "200"]),
    ("home", ["home"]),
    ("print", ["print", "part.gcode"]),
    ("consent window", ["consent", "window", "--for", "2h"]),
)


@pytest.mark.parametrize(("path", "words"), _A_FEW, ids=[path for path, _words in _A_FEW])
def test_run_by_a_person_nothing_is_refused(path, words, reached):
    result = _type([*words, "--json"])
    assert not _refused(result), result.output
    assert _ran(reached, path), result.output


@pytest.mark.parametrize(
    "env",
    [
        {"CLAUDECODE": "1"},
        {"CODEX_THREAD_ID": "t1"},
        {"GEMINI_CLI": "1"},
        {agent_host.APP_ENV: "cursor"},
        {agent_host.APP_ENV: "my own agent"},
    ],
    ids=lambda env: next(iter(env)) + "=" + next(iter(env.values())),
)
def test_another_app_is_not_refused(env, monkeypatch, reached):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    result = _type(["gcode", "G28", "--json"])
    assert not _refused(result), result.output
    assert _ran(reached, "gcode")


def test_the_app_saying_which_it_is_refuses_it_too(monkeypatch, reached):
    monkeypatch.setenv(agent_host.APP_ENV, "hermes")
    assert _refused(_type(["gcode", "G28", "--json"]))
    assert reached == []


@pytest.mark.parametrize("said", ["none", "cursor", "claude-code", "0", ""])
def test_the_marker_refuses_it_whatever_the_app_says_of_itself(said, monkeypatch, reached):
    monkeypatch.setenv(MARKER, "abc")
    monkeypatch.setenv(agent_host.APP_ENV, said)
    assert _refused(_type(["temp", "--tool", "200", "--json"]))
    assert reached == []


def test_the_marker_refuses_it_beside_another_apps_marker(monkeypatch, reached):
    monkeypatch.setenv(MARKER, "abc")
    monkeypatch.setenv("CLAUDECODE", "1")
    assert _refused(_type(["gcode", "G28", "--json"]))
    assert reached == []


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "1"])
def test_a_marker_with_any_value_refuses(value, monkeypatch, reached):
    monkeypatch.setenv(MARKER, value)
    assert _refused(_type(["temp", "--tool", "200", "--json"]))
    assert reached == []


@pytest.mark.parametrize("value", ["", " "])
def test_a_blank_marker_refuses_nothing(value, monkeypatch, reached):
    monkeypatch.setenv(MARKER, value)
    result = _type(["temp", "--tool", "200", "--json"])
    assert not _refused(result), result.output
    assert _ran(reached, "temp")


@pytest.mark.parametrize(
    ("env", "app"),
    [
        ({}, ""),
        ({MARKER: "abc"}, "hermes"),
        ({MARKER: "abc", agent_host.APP_ENV: "none"}, "hermes"),
        ({MARKER: "abc", agent_host.APP_ENV: "cursor"}, "hermes"),
        ({MARKER: "abc", "CLAUDECODE": "1"}, "hermes"),
        ({MARKER: "0"}, "hermes"),
        ({MARKER: "off", agent_host.APP_ENV: "none"}, "hermes"),
        ({agent_host.APP_ENV: "hermes"}, "hermes"),
        ({agent_host.APP_ENV: "Hermes Agent"}, "hermes"),
        ({MARKER: ""}, ""),
        ({MARKER: "  "}, ""),
        ({agent_host.APP_ENV: "cursor"}, ""),
        ({agent_host.APP_ENV: "none"}, ""),
        ({"CLAUDECODE": "1"}, ""),
    ],
)
def test_which_app_ran_the_command(env, app):
    assert asks_first.app_that_asks_first(env) == app


def test_naming_the_app_keeps_its_own_rule_for_a_marker_switched_off():
    assert agent_host.app_from_shell({MARKER: "abc"}) == "hermes"
    assert agent_host.apps_marked_in_shell({MARKER: "abc", "CLAUDECODE": "1"}) == {"hermes", "claude-code"}
    assert agent_host.apps_marked_in_shell({MARKER: "0", agent_host.APP_ENV: "hermes"}) == frozenset()


def test_every_app_that_asks_first_is_a_listed_app_a_person_can_name():
    marked = {app for _marker, app in agent_host._SHELL_MARKERS}
    for app in asks_first.APPS_THAT_ASK_FIRST:
        assert app in agent_host.APPS and app != agent_host.APP_OTHER
        assert app in marked
        assert "This app" not in asks_first.refusal_words(app)


# ---------------------------------------------------------------------------
# What the person reads
# ---------------------------------------------------------------------------


def test_the_refusal_says_what_happened_why_and_what_works(monkeypatch, reached):
    monkeypatch.setenv(MARKER, "abc")
    result = _type(["temp", "--tool", "200"])
    said = " ".join(result.output.replace("│", " ").split())
    assert result.exit_code == 1 and reached == []
    assert "Kiln did not run this" in said
    assert "Hermes Agent asks you before each thing Kiln does" in said
    assert "in the chat" in said
    assert "If you typed this yourself, open a new terminal window and run it there." in said
    assert MARKER not in said and "abc" not in said


def test_the_json_answer_carries_the_same_words(monkeypatch, reached):
    monkeypatch.setenv(MARKER, "abc")
    result = _type(["home", "--json"])
    error = json.loads(result.stdout)["error"]
    assert error["code"] == asks_first.REFUSAL_CODE
    assert error["message"] == asks_first.refusal_words("hermes")
    assert error["message"].endswith("If you typed this yourself, open a new terminal window and run it there.")


# ---------------------------------------------------------------------------
# A terminal the app gave its command is not a person
# ---------------------------------------------------------------------------


class _ATerminal:
    def isatty(self) -> bool:
        return True


@pytest.fixture
def a_terminal(monkeypatch):
    """Both ends of the command are a terminal, as when an app gives the
    command it runs a terminal of its own."""
    from types import SimpleNamespace

    monkeypatch.setattr(consent_windows, "sys", SimpleNamespace(stdin=_ATerminal(), stdout=_ATerminal()))


def test_a_person_at_a_terminal_is_a_person(a_terminal):
    assert consent_windows.person_at_terminal() is True


@pytest.mark.parametrize("env", [{MARKER: "abc"}, {MARKER: "0"}, {agent_host.APP_ENV: "hermes"}])
def test_the_apps_own_terminal_is_not_a_person(env, a_terminal, monkeypatch):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert consent_windows.person_at_terminal() is False
    assert cli_print_gate._person_is_present() is False


def test_another_apps_terminal_is_judged_as_before(a_terminal, monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    assert consent_windows.person_at_terminal() is True


def test_the_plate_word_of_the_apps_command_is_not_a_persons(a_terminal, monkeypatch):
    from kiln import plate_state

    noted: list[str] = []
    monkeypatch.setattr(plate_state, "note_plate_word_answer", noted.append)
    monkeypatch.setenv(MARKER, "abc")
    cli_main._the_persons_own_word(True)
    assert noted == [""]


def test_consent_window_is_refused_and_opens_nothing(a_terminal, monkeypatch):
    opened: list[Any] = []
    monkeypatch.setattr(consent_windows, "open_window", lambda *a, **k: opened.append((a, k)))
    monkeypatch.setenv(MARKER, "abc")
    result = CliRunner().invoke(cli_main.cli, ["consent", "window", "--for", "2h", "--printer", "shop", "--json"], prog_name="kiln")
    assert result.exit_code == 1 and asks_first.REFUSAL_CODE in result.output
    assert opened == []
    assert consent_windows.standing_now() == []


def test_reached_another_way_a_window_still_does_not_open(a_terminal, monkeypatch):
    """Past the ``kiln`` command's check, the rule that opens a window finds
    no person at the app's terminal."""
    consent_windows._require_person()
    monkeypatch.setenv(MARKER, "abc")
    with pytest.raises(consent_windows.NotAPerson):
        consent_windows._require_person()
    result = CliRunner().invoke(consent_commands.consent, ["window", "--for", "2h", "--printer", "shop", "--json"])
    assert result.exit_code != 0, result.output
    assert consent_windows.standing_now() == []


# ---------------------------------------------------------------------------
# The switch that skips the preview
# ---------------------------------------------------------------------------


def test_the_skip_switch_is_not_read_for_the_apps_terminal_command(monkeypatch):
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    assert print_signoff._bypassed() is True
    assert cli_print_gate._ci_bypass_set() is True
    monkeypatch.setenv(MARKER, "abc")
    assert print_signoff._bypassed() is False
    assert cli_print_gate._ci_bypass_set() is False
    assert print_signoff.exemption_verdict("start_print", "part.gcode", "shop") is None


def test_the_skip_switch_is_read_as_before_by_a_server(monkeypatch):
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setenv(MARKER, "abc")
    surface.set_surface("mcp")
    assert print_signoff._bypassed() is True


def test_the_skip_switch_is_read_as_before_for_another_app(monkeypatch):
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setenv("CLAUDECODE", "1")
    assert print_signoff._bypassed() is True
    assert cli_print_gate._ci_bypass_set() is True
