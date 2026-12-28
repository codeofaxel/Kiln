"""Each request to Kiln's servers names the AI app driving this Kiln.

One word from a closed list, on the one header builder every sender uses
(``kiln.api_device.client_headers``; ``test_client_version_header.py`` pins
that every sender builds its headers there).  These pin: nothing is sent
until an app has made a call, a known app goes as its own word, an app
nobody listed goes as ``other``, a host's own text never goes, and the word
passes the outbound guard on its way out.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from mcp.types import InitializeRequestParams

from kiln import agent_host, api_device, daily_stats, outbound_guard, surface
from kiln.api_device import AGENT_APP_HEADER, CLIENT_VERSION_HEADER, client_headers


#: A request made with this computer's own sign-in.
_SIGNED = {"Authorization": "Bearer this-computers-sign-in"}


@pytest.fixture(autouse=True)
def _no_host_before_or_after(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_stats, "_STATS_PATH", tmp_path / "stats.json")
    monkeypatch.delenv("KILN_TELEMETRY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    monkeypatch.setattr(surface, "process_started", agent_host.time.monotonic())
    monkeypatch.setattr(api_device, "_signed_in_here", lambda: True)
    for name in (agent_host.APP_ENV, "KILN_SURFACE", *(marker for marker, _app in agent_host._SHELL_MARKERS)):
        monkeypatch.delenv(name, raising=False)
    surface.reset_surface()
    agent_host.reset_recorded()
    yield
    agent_host.reset_recorded()
    surface.reset_surface()


def _connect(name: str) -> None:
    """A host with this ``clientInfo.name`` makes its first tool call."""
    params = {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": name, "version": "1.0.0"},
    }
    ctx = SimpleNamespace(session=SimpleNamespace(
        client_params=InitializeRequestParams.model_validate(params)
    ))
    agent_host.record_once(SimpleNamespace(), ctx)


def test_no_app_sends_no_app_header():
    """A terminal command or a background service: the version, and no app."""
    headers = client_headers(_SIGNED)
    assert CLIENT_VERSION_HEADER in headers
    assert AGENT_APP_HEADER not in headers


@pytest.mark.parametrize(
    ("name", "word"),
    [
        ("claude-code", "claude-code"),
        ("claude-ai", "claude-desktop"),
        ("local-agent-mode-my-private-label", "claude-cowork"),
        ("codex-mcp-client", "codex"),
        ("gemini-cli-mcp-client", "gemini"),
        ("grok", "grok"),
        ("cursor-vscode", "cursor"),
        ("Visual Studio Code", "vs-code"),
        ("Hermes Agent", "hermes"),
    ],
)
def test_a_known_app_is_named_by_its_word(name, word):
    _connect(name)
    assert client_headers(_SIGNED)[AGENT_APP_HEADER] == word
    assert word in agent_host.APPS


@pytest.mark.parametrize("name", ["probe-host", "Dana's laptop at 10.0.0.5", "x" * 300])
def test_an_app_nobody_listed_is_other_and_its_own_text_never_leaves(name):
    _connect(name)
    headers = client_headers(_SIGNED)
    assert headers[AGENT_APP_HEADER] == agent_host.APP_OTHER
    assert all("dana" not in str(v).lower() and "10.0.0.5" not in str(v) for v in headers.values())


def test_a_host_with_no_name_sends_nothing():
    _connect("")
    assert AGENT_APP_HEADER not in client_headers(_SIGNED)


def test_a_caller_cannot_hand_the_header_in():
    """The header is this builder's alone: a value passed in is dropped."""
    assert AGENT_APP_HEADER not in client_headers({**_SIGNED, AGENT_APP_HEADER: "anything at all"})
    _connect("codex-mcp-client")
    assert client_headers({**_SIGNED, AGENT_APP_HEADER: "anything at all"})[AGENT_APP_HEADER] == "codex"


def test_the_word_leaves_through_the_outbound_guard(monkeypatch):
    """The guard passes a listed word and nothing else; the header is built
    from what the guard returned."""
    assert outbound_guard.scrub({"agent_app": "codex"}) == {"agent_app": "codex"}
    assert "agent_app" not in outbound_guard.scrub({"agent_app": "my-own-host 10.0.0.5"})
    assert "agent_app" not in outbound_guard.scrub({"agent_app": 7})

    _connect("codex-mcp-client")
    seen: list[object] = []
    real = outbound_guard.scrub

    def _watching(value, *a, **kw):
        seen.append(value)
        return real(value, *a, **kw)

    monkeypatch.setattr(outbound_guard, "scrub", _watching)
    assert client_headers(_SIGNED)[AGENT_APP_HEADER] == "codex"
    assert {"agent_app": "codex"} in seen

    monkeypatch.setattr(outbound_guard, "scrub", lambda value, *a, **kw: {})
    assert AGENT_APP_HEADER not in client_headers(_SIGNED)


@pytest.mark.parametrize("off", ["false", "0", "off"])
def test_the_app_is_named_with_sharing_turned_off(monkeypatch, off):
    """The label belongs to the account's own history, so it does not
    follow the switch the daily heartbeat follows."""
    monkeypatch.setenv("KILN_TELEMETRY", off)
    _connect("codex-mcp-client")
    assert client_headers(_SIGNED)[AGENT_APP_HEADER] == "codex"


def test_a_word_off_the_list_is_never_sent(monkeypatch):
    monkeypatch.setattr(agent_host, "_app", "not-on-the-list")
    assert agent_host.connected_app() == ""
    assert AGENT_APP_HEADER not in client_headers(_SIGNED)


def test_the_words_leave_the_names_a_person_reads_alone():
    """An app can have a word without a name a person is shown."""
    for name in ("grok", "ChatGPT"):
        assert agent_host.app_word(name) in ("grok", "chatgpt")
        assert agent_host.host_name_for_a_person(SimpleNamespace(name=name)) == ""
    assert all(label for _word, label in agent_host._PERSON_NAMES)


def test_nobody_signed_in_sends_no_app(monkeypatch):
    """The label is for an account's history; with no sign-in on this
    computer there is no account for it to belong to."""
    _connect("codex-mcp-client")
    assert client_headers(_SIGNED)[AGENT_APP_HEADER] == "codex"
    monkeypatch.setattr(api_device, "_signed_in_here", lambda: False)
    headers = client_headers({"Authorization": "Bearer anything"})
    assert AGENT_APP_HEADER not in headers
    assert CLIENT_VERSION_HEADER in headers


def test_signed_in_is_read_from_the_sign_in_file(monkeypatch):
    from kiln import auth_session

    monkeypatch.undo()
    monkeypatch.setattr(auth_session, "holds_machine_credential", lambda stored=None: False)
    for state, signed in (("stored", True), ("signed_out", False), ("needs_signin", False)):
        monkeypatch.setattr(auth_session, "stored_session_state", lambda state=state: state)
        assert api_device._signed_in_here() is signed
    monkeypatch.setattr(auth_session, "holds_machine_credential", lambda stored=None: True)
    assert api_device._signed_in_here() is True


@pytest.mark.parametrize("key", ["apikey", "ApiKey", "APIKEY"])
def test_a_request_straight_to_the_database_names_no_app(key):
    _connect("codex-mcp-client")
    headers = client_headers({key: "shared-key", "Authorization": "Bearer shared-key"})
    assert AGENT_APP_HEADER not in headers
    assert CLIENT_VERSION_HEADER in headers


@pytest.mark.parametrize("spelling", ["x-kiln-agent-app", "X-KILN-AGENT-APP", "X-Kiln-Agent-App"])
def test_a_handed_in_header_is_dropped_under_any_spelling(spelling):
    assert not [name for name in client_headers({**_SIGNED, spelling: "anything"}) if name.lower() == AGENT_APP_HEADER.lower()]
    _connect("codex-mcp-client")
    headers = client_headers({**_SIGNED, spelling: "anything"})
    assert [value for name, value in headers.items() if name.lower() == AGENT_APP_HEADER.lower()] == ["codex"]


@pytest.mark.parametrize("name", ["precursor-ai", "grokking-mcp", "notcodex", "geminiish", "reclaude"])
def test_a_word_inside_another_word_is_not_that_app(name):
    assert agent_host.app_word(name) == agent_host.APP_OTHER


@pytest.mark.parametrize("name", ["my-claude-proxy", "codex_mcp.client", "Cursor (VS Code)"])
def test_a_word_that_is_a_whole_part_of_the_name_is_that_app(name):
    assert agent_host.app_word(name) in ("claude", "codex", "cursor")


def test_every_word_names_itself():
    """A word handed back in (a server reading the list, a name that is
    already the word) stays that word."""
    for word in agent_host.APPS:
        if word != agent_host.APP_OTHER:
            assert agent_host.app_word(word) == word
    assert agent_host.app_word("VS Code") == "vs-code"


def test_a_server_shared_by_many_accounts_names_no_app(monkeypatch):
    from kiln import runtime_env

    _connect("codex-mcp-client")
    assert agent_host.connected_app() == "codex"
    monkeypatch.setattr(runtime_env, "is_hosted_multitenant", lambda: True)
    assert agent_host.connected_app() == ""
    assert AGENT_APP_HEADER not in client_headers(_SIGNED)


def test_every_known_app_word_is_a_short_plain_token():
    assert agent_host.APP_OTHER in agent_host.APPS
    assert len(set(agent_host.APPS)) == len(agent_host.APPS)
    for word in agent_host.APPS:
        assert word == agent_host.token(word) and len(word) <= 24


@pytest.mark.parametrize(
    "headers",
    [None, {}, {"Content-Type": "application/json"}, {"User-Agent": "kiln-cli/1"}],
)
def test_a_request_with_no_sign_in_on_it_names_no_app(headers):
    """An anonymous send from a signed-in computer is still anonymous."""
    _connect("codex-mcp-client")
    sent = client_headers(headers)
    assert AGENT_APP_HEADER not in sent
    assert CLIENT_VERSION_HEADER in sent
    assert client_headers({"authorization": "Bearer x"})[AGENT_APP_HEADER] == "codex"


def test_the_served_door_hands_its_sign_in_to_the_header_builder():
    """The door most calls leave by builds its headers with the sign-in
    already on them, so the app's name goes with it."""
    import inspect

    from kiln import server

    source = inspect.getsource(server._pro_api_call)
    assert 'client_headers({"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"})' in source
    assert 'headers["Authorization"] =' not in source


def test_signed_in_is_read_from_a_real_sign_in_file(monkeypatch, tmp_path):
    import json

    monkeypatch.undo()
    monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path))
    assert api_device._signed_in_here() is False
    (tmp_path / ".kiln").mkdir(exist_ok=True)
    (tmp_path / ".kiln" / "auth_tokens.json").write_text(json.dumps({"access_token": "a.b.c", "refresh_token": "r"}))
    assert api_device._signed_in_here() is True


# -- a terminal command -----------------------------------------------------------


@pytest.mark.parametrize(
    ("marker", "word"),
    [("CLAUDECODE", "claude-code"), ("GEMINI_CLI", "gemini"), ("CODEX_THREAD_ID", "codex")],
)
def test_a_terminal_command_is_named_by_its_apps_own_marker(monkeypatch, marker, word):
    surface.set_surface("cli")
    assert AGENT_APP_HEADER not in client_headers(_SIGNED)  # a person at a terminal
    monkeypatch.setenv(marker, "1")
    assert client_headers(_SIGNED)[AGENT_APP_HEADER] == word


@pytest.mark.parametrize(
    ("said", "word"),
    [("cursor", "cursor"), ("Codex", "codex"), ("grok", "grok"), ("my own agent at 10.0.0.5", "other")],
)
def test_an_app_can_say_which_it_is(monkeypatch, said, word):
    surface.set_surface("cli")
    monkeypatch.setenv(agent_host.APP_ENV, said)
    assert client_headers(_SIGNED)[AGENT_APP_HEADER] == word


def test_what_the_app_says_comes_before_a_marker(monkeypatch):
    surface.set_surface("cli")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv(agent_host.APP_ENV, "cursor")
    assert agent_host.connected_app() == "cursor"


@pytest.mark.parametrize("door", [None, "mcp"])
def test_only_a_terminal_command_reads_the_shell(monkeypatch, door):
    """A service a command started inherits the shell's markers; it is not
    the app's own work, so it is not named by them."""
    if door:
        surface.set_surface(door)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv(agent_host.APP_ENV, "codex")
    assert agent_host.connected_app() == ""
    assert AGENT_APP_HEADER not in client_headers(_SIGNED)


def test_a_connected_host_outranks_the_shell(monkeypatch):
    surface.set_surface("cli")
    monkeypatch.setenv("CLAUDECODE", "1")
    _connect("cursor-vscode")
    assert agent_host.connected_app() == "cursor"


def test_an_empty_marker_names_nothing(monkeypatch):
    surface.set_surface("cli")
    monkeypatch.setenv("CLAUDECODE", " ")
    monkeypatch.setenv(agent_host.APP_ENV, "")
    assert agent_host.connected_app() == ""


def test_every_marker_names_a_listed_app():
    for _marker, app in agent_host._SHELL_MARKERS:
        assert app in agent_host.APPS and app != agent_host.APP_OTHER


@pytest.mark.parametrize(
    "markers",
    [("CLAUDECODE", "CODEX_THREAD_ID"), ("GEMINI_CLI", "CODEX_THREAD_ID"), ("CLAUDECODE", "GEMINI_CLI")],
)
def test_one_app_run_inside_another_names_neither(monkeypatch, markers):
    """Which of the two typed the command cannot be told, so neither is
    named."""
    surface.set_surface("cli")
    for marker in markers:
        monkeypatch.setenv(marker, "1")
    assert agent_host.connected_app() == ""
    monkeypatch.setenv(agent_host.APP_ENV, "codex")  # unless the app says so itself
    assert agent_host.connected_app() == "codex"


@pytest.mark.parametrize("off", ["0", "false", "False", "no", "off", " "])
def test_a_marker_switched_off_is_not_set(monkeypatch, off):
    surface.set_surface("cli")
    monkeypatch.setenv("CLAUDECODE", off)
    assert agent_host.connected_app() == ""
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv(agent_host.APP_ENV, off)
    assert agent_host.connected_app() == "claude-code"


@pytest.mark.parametrize(("entrypoint", "word"), [("sdk-ts", "other"), ("sdk-py", "other"), ("cli", "claude-code"), ("claude-desktop", "claude-code"), ("", "claude-code")])
def test_an_app_built_on_claude_codes_kit_is_not_claude_code(monkeypatch, entrypoint, word):
    surface.set_surface("cli")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", entrypoint)
    assert agent_host.connected_app() == word


def test_a_command_still_running_long_after_names_no_app(monkeypatch):
    """A watcher or a server an app started goes on to serve whoever comes
    later; its requests are not the app's own work."""
    surface.set_surface("cli")
    monkeypatch.setenv("CLAUDECODE", "1")
    assert agent_host.connected_app() == "claude-code"
    monkeypatch.setattr(surface, "process_started", agent_host.time.monotonic() - agent_host._SHELL_WORD_S - 1)
    assert agent_host.connected_app() == ""
    _connect("cursor-vscode")  # a connected host is named for as long as it is connected
    assert agent_host.connected_app() == "cursor"


def test_the_clock_runs_from_the_commands_start_not_its_first_request():
    """The door a process came in through is declared at its start, and the
    clock is read from there."""
    import importlib
    import inspect

    assert "process_started" in inspect.getsource(importlib.import_module("kiln.surface"))
    assert "_started = " not in inspect.getsource(agent_host)
    from kiln.cli import main as cli_main

    assert "from kiln.surface import set_surface" in inspect.getsource(cli_main.main)


@pytest.mark.parametrize("said", ["none", "None", " NONE "])
def test_a_process_can_say_it_is_no_apps_work(monkeypatch, said):
    """A service Kiln starts inherits the shell's markers and says this, so
    what it does later is not named after the app whose shell started it."""
    surface.set_surface("cli")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv(agent_host.APP_ENV, said)
    assert agent_host.connected_app() == ""
    assert AGENT_APP_HEADER not in client_headers(_SIGNED)


def test_the_file_watching_service_is_started_as_no_apps_work():
    """What the service is handed for its environment, and how that reads."""
    import inspect

    from kiln.cli import main as cli_main

    source = inspect.getsource(cli_main)
    start = source.index("starting ingest service")
    assert "env={**os.environ, APP_ENV: NO_APP}" in source[start:start + 900]
    handed = {"CLAUDECODE": "1", agent_host.APP_ENV: agent_host.NO_APP}
    assert agent_host.app_from_shell(handed) == ""
    assert agent_host.app_from_shell({"CLAUDECODE": "1"}) == "claude-code"


# -- what agents are told ---------------------------------------------------------

#: Apps that connect to Kiln and never run its commands in a terminal, so
#: the guide's list does not need them.  A new word in ``APPS`` goes here
#: or into the guide's list; the test below fails until it is in one.
_NEVER_IN_A_TERMINAL = {"claude", "claude-desktop", "claude-cowork", "chatgpt", agent_host.APP_OTHER}


def _guide_names(path) -> set[str]:
    import re

    text = " ".join(path.read_text(encoding="utf-8").split())
    start = text.index("Use your app's name from this list:")
    listed = text[start:text.index('Any other name is recorded as "other"', start)]
    return set(re.findall(r"`([a-z0-9-]+)`", listed))


def test_the_agent_guides_name_exactly_the_apps_kiln_knows():
    """The guide tells an agent which names to use; a name Kiln does not
    know is recorded as "other", and an app Kiln learns later must reach
    the guide.  The guide packaged for Hermes sends its agent to no
    terminal, so it names no app to say there."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    guide = root / "SKILL.md"
    packaged = root / "plugins" / "hermes" / "skills" / "kiln" / "SKILL.md"
    if not (guide.is_file() and packaged.is_file()):
        pytest.skip("the agent guides are not in this copy of Kiln (an installed package)")
    wanted = set(agent_host.APPS) - _NEVER_IN_A_TERMINAL
    assert _guide_names(guide) == wanted, guide
    text = " ".join(guide.read_text(encoding="utf-8").split())
    assert f"set `{agent_host.APP_ENV}` on each command" in text
    assert "This is not optional." in text
    assert agent_host.APP_ENV not in packaged.read_text(encoding="utf-8")
    assert _NEVER_IN_A_TERMINAL <= set(agent_host.APPS)
    for name in wanted:
        assert agent_host.app_from_shell({agent_host.APP_ENV: name}) == name
