"""A command Kiln tells a person to run is built where Kiln runs, never typed in.

Plugins start Kiln through uvx (the Claude Code plugin, the Hermes package), so
the person's terminal has no ``kiln`` and a message saying "run ``kiln signin``"
names a command that fails.  Messages build the line with
:func:`kiln.cli_command.kiln_command`, which names one that runs on this
computer.  This gate reads the real source and refuses a literal
``kiln <command>`` in any string outside a docstring and outside ``kiln/cli/``
(where the person is already running kiln).

The commands it knows are the CLI a plain ``pip install kiln3d`` has, read from
the live command group in a process where kiln-pro cannot load, so a new
command is covered the day it is added and a command only kiln-pro registers
never counts.  A string that names a command without asking anyone to type it
(a label, a description, the CLI's own words kept outside the CLI) sits in
``ALLOWED`` with its count and its reason; an entry the source no longer
matches fails as stale.  And every line built with ``kiln_command`` has to
name a command that exists there, with options it takes and every option it
will not run without.
"""

from __future__ import annotations

import ast
import functools
import json
import os
import re
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "kiln"

# Prints the plain-install command tree: path -> group?, options, the options
# it will not run without, argument room.
_TREE = r"""
import json, sys
sys.modules["kiln_pro"] = None
import click
from kiln.cli.main import cli

def walk(cmd, path, out):
    options, required = {}, []
    for p in cmd.params:
        if isinstance(p, click.Option):
            for o in p.opts + p.secondary_opts:
                options[o] = not (p.is_flag or p.count)
            if p.required:
                required.append(p.opts)
    nargs = [p.nargs for p in cmd.params if isinstance(p, click.Argument)]
    out[" ".join(path)] = {
        "group": isinstance(cmd, click.Group) and not cmd.invoke_without_command,
        "options": options,
        "required": required,
        "room": -1 if -1 in nargs else sum(nargs),
    }
    for name, sub in getattr(cmd, "commands", {}).items():
        walk(sub, path + [name], out)

out = {}
walk(cli, [], out)
print(json.dumps(out))
"""

#: (file under kiln/src/kiln, "kiln <command>") -> (how many, why it stays literal).
ALLOWED: dict[tuple[str, str], tuple[int, str]] = {
    ("server.py", "kiln generate-and-print"): (
        1,
        "_FED_IN_FILE_ORDER names the start doors as the approval records them; a key, never shown or typed",
    ),
    ("server.py", "kiln print"): (
        1,
        "_FED_IN_FILE_ORDER names the start doors as the approval records them; a key, never shown or typed",
    ),
    ("server.py", "kiln slice"): (
        1,
        "_FED_IN_FILE_ORDER names the start doors as the approval records them; a key, never shown or typed",
    ),
    ("filament_change.py", "kiln filament"): (
        1,
        "_MARK is the comment line Kiln writes into a print's G-code to open a filament change, "
        "so it is written once; a line in a print file, never a command anyone types",
    ),
    ("auth_session.py", "kiln signin"): (
        1,
        "LICENSE_KEYS_RETIRED is also the sentence Kiln's servers send an older install "
        "that still hands them a key; built with the helper it would name the server's "
        "own interpreter, not the command on the person's computer",
    ),
    ("bridge_version.py", "kiln bridge"): (
        1,
        "RESTART_COMMAND is read only by `kiln bridge status` (cli/bridge_commands.py), "
        "where the person is already running kiln and every other line names it too",
    ),
    ("camera_check.py", "kiln auth"): (
        2,
        'the "cli" door\'s wording, chosen only for `kiln stream --check`, '
        "where the person is already running kiln",
    ),
    ("camera_check.py", "kiln stream"): (
        1,
        'the "cli" door\'s wording, chosen only for `kiln stream --check`',
    ),
    ("consent_windows.py", "kiln consent"): (
        1,
        "the audit log's name for the door a window was opened through, not an instruction",
    ),
    ("plugins/homing_tools.py", "kiln plate"): (
        1,
        "the plate record's note of the door the plate was cleared through, not an instruction",
    ),
    ("outbound_guard.py", "kiln manual"): (
        1,
        "describes what a CLI sender sends, in the senders roster; nobody is asked to run it",
    ),
    ("print_consent.py", "kiln consent"): (
        2,
        "the consent record's name for the door that gave the yes, not an instruction",
    ),
    ("printer_setup.py", "kiln set-model"): (
        2,
        "CLI_REMEDY is printed only by the CLI (cli/main.py, cli/printer_model_prompt.py); "
        "the agent's remedy is AGENT_REMEDY beside it",
    ),
    ("served_answer.py", "kiln signin"): (
        1,
        "describes a CLI module in the served-doors roster; nobody is asked to run it",
    ),
    ("skill_manifest.py", "kiln status"): (
        1,
        "the agent rule names the CLI only to say to use the tool instead",
    ),
    ("streaming.py", "kiln serve"): (
        1,
        "said by Kiln's hosted server about the person's own computer, whose command "
        "line that process cannot know",
    ),
    ("shown_color.py", "kiln print"): (
        1,
        "Start names the door a preview is for, the key _FED_IN_FILE_ORDER uses; never shown or typed",
    ),
}


#: (file, "command") -> why a line that leaves out an option its command needs
#: is right as it is: the sentence goes on with the rest, or names the command
#: and says what to give it.
GOES_ON: dict[tuple[str, str], str] = {
    ("printers/prusalink.py", "auth"): "the sentence goes on with --type and --api-key",
    ("cli/history_commands.py", "pr propose"): "the line goes on with the branch and --title",
    ("camera_find.py", "auth"): "names the command that takes --camera-stream-url",
    ("cli/main.py", "auth"): "names the command to give the address just read off the printer's screen",
    ("_pro_order_bridge.py", "order quote"): "names the command that takes a quote, beside the tool that does",
}


@functools.lru_cache(maxsize=1)
def _plain_cli() -> dict[str, Any]:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(SRC.parent), os.environ.get("PYTHONPATH", "")])}
    env["KILN_SANDBOX"] = "1"
    # About a second on an idle machine; the ceiling only bounds a hang, and a
    # machine running several test workers at once has measured past 120 s.
    out = subprocess.run(
        [sys.executable, "-c", _TREE], capture_output=True, text=True, env=env, timeout=600, check=True
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def _known_commands() -> list[str]:
    top = [path for path in _plain_cli() if path and " " not in path]
    return sorted(top, key=len, reverse=True)


def _pattern(commands: list[str]) -> re.Pattern[str]:
    # Not part of a path ("~/.kiln config"), a name ("kiln_signin") or a
    # longer word; "kiln" followed by the CLI's own command, as typed.
    names = "|".join(re.escape(c) for c in commands)
    return re.compile(rf"(?<![\w./~\-])kiln ({names})(?![\w\-])")


def _docstrings(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def literal_commands(source: str, pattern: re.Pattern[str]) -> list[tuple[int, str, str]]:
    """Each ``kiln <command>`` typed into a string: (line, command, the string).

    Python joins implicitly concatenated literals, f-string pieces included,
    before this sees them, so a command split across source lines is one hit.
    """
    tree = ast.parse(source)
    skip = _docstrings(tree)
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            hits.extend(
                (node.lineno, f"kiln {m.group(1)}", node.value) for m in pattern.finditer(node.value)
            )
    return hits


def _source_hits() -> dict[tuple[str, str], list[tuple[int, str]]]:
    pattern = _pattern(_known_commands())
    found: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC)
        if rel.parts[0] == "cli":
            continue
        for line, command, text in literal_commands(path.read_text(encoding="utf-8"), pattern):
            found.setdefault((rel.as_posix(), command), []).append((line, text))
    return found


def test_no_message_types_a_kiln_command():
    over = []
    for key, hits in sorted(_source_hits().items()):
        allowed = ALLOWED.get(key, (0, ""))[0]
        if len(hits) > allowed:
            where = "; ".join(f"line {line}: {text.strip()[:90]!r}" for line, text in hits)
            over.append(f"{key[0]}: {len(hits)} x {key[1]!r} (allowed {allowed}) -- {where}")
    assert not over, (
        "Build the command with kiln.cli_command.kiln_command('<subcommand>') so it runs "
        "where no kiln is on PATH, or add an ALLOWED entry saying why nobody types it:\n  "
        + "\n  ".join(over)
    )


def test_every_allowed_entry_is_still_found():
    found = _source_hits()
    stale = [
        f"{path}: {command!r} allowed {count}, found {len(found.get((path, command), []))}"
        for (path, command), (count, _) in sorted(ALLOWED.items())
        if len(found.get((path, command), [])) < count
    ]
    assert not stale, "Lower or delete these ALLOWED entries:\n  " + "\n  ".join(stale)


def test_every_allowed_entry_says_why():
    assert all(count > 0 and why.strip() for count, why in ALLOWED.values())


# --- the reader sees every way a command can be typed -----------------------

_SHAPES = '''
"""Module docstring: run ``kiln signin`` -- never read."""
PLAIN = "Run `kiln signin` first."
SPLIT = (
    "run `kiln consent "
    "window --for 2h`"
)
def f(name):
    """Docstring: kiln doctor -- never read."""
    msg = f"try `kiln print {name}` or `kiln queue submit {name}`"
    return {"command": f"kiln design unlock {name}", "tool": "lock_design"}
FINE = ["~/.kiln setup", "kiln_signin", "the kiln setup-agent page", "kiln3d signin"]
'''


def test_the_reader_finds_each_shape_and_skips_docstrings():
    pattern = _pattern(["signin", "consent", "print", "queue", "design", "doctor", "setup"])
    commands = Counter(command for _, command, _ in literal_commands(_SHAPES, pattern))
    assert commands == Counter(
        {"kiln signin": 1, "kiln consent": 1, "kiln print": 1, "kiln queue": 1, "kiln design": 1}
    )


def test_the_known_commands_are_the_clis_own():
    names = _known_commands()
    assert {"signin", "accept-terms", "consent", "doctor", "setup", "plate"} <= set(names)


@pytest.mark.parametrize("subcommand", ["signin", "consent window --for 2h --printer NAME"])
def test_kiln_command_output_passes_the_gate_only_through_the_helper(subcommand, monkeypatch):
    """The helper's own output names kiln (that is the point); the gate reads source, not output."""
    from kiln import cli_command

    monkeypatch.setenv(cli_command.CLI_ENV, "uvx --from kiln3d==9.9.9 kiln")
    assert cli_command.kiln_command(subcommand).endswith(f"kiln {subcommand}")
    source = f"X = kiln_command({subcommand!r})\n"
    assert literal_commands(source, _pattern(_known_commands())) == []


# --- subcommands assembled from literal words ---


def _words(node: ast.expr) -> list[str] | None:
    """The words of a literal subcommand; a formatted value reads as ``{}``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return shlex.split(node.value)
    if isinstance(node, ast.JoinedStr):
        return shlex.split("".join(v.value if isinstance(v, ast.Constant) else " {} " for v in node.values))
    return None


def command_line_problem(words: list[str], tree: dict[str, Any]) -> str | None:
    """Why ``kiln <words>`` would not run on a plain install, or ``None``.

    Placeholders (``NAME``, ``<file>``, a formatted ``{}``) count as arguments.
    """
    path: list[str] = []
    while words and words[0] in tree.get("", {}).get("options", {}):
        # An option of kiln itself; the command may follow outside the call.
        words = words[2 if tree[""]["options"][words[0]] else 1:]
        if not words:
            return None
    for word in words:
        if " ".join([*path, word]) not in tree:
            break
        path.append(word)
    rest = words[len(path):]
    said = "kiln " + " ".join(path) if path else "kiln"
    if not path or tree[" ".join(path)]["group"]:
        return f"`{said}` has no command {rest[0]!r}" if rest else f"`{said}` needs one of its commands"
    node = tree[" ".join(path)]
    arguments = 0
    given: set[str] = set()
    tokens = iter(rest)
    for word in tokens:
        if word.startswith("-") and word != "-":
            name = word.split("=", 1)[0]
            given.add(name)
            if name not in node["options"]:
                return f"`{said}` has no option {name}"
            if node["options"][name] and "=" not in word:
                next(tokens, None)
        else:
            arguments += 1
    if node["room"] != -1 and arguments > node["room"]:
        return f"`{said}` takes {node['room']} argument(s), not {arguments}"
    left_out = [spellings[0] for spellings in node.get("required", []) if not given.intersection(spellings)]
    if left_out:
        return f"`{said}` does not run without {', '.join(left_out)}"
    return None


def _named_lines() -> list[tuple[str, int, list[str] | None]]:
    """Each ``kiln_command(...)`` call, the CLI's own included: (file, line, its words)."""
    found = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC)
        if rel.name == "cli_command.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            func = getattr(node, "func", None)
            if not isinstance(node, ast.Call) or getattr(func, "id", getattr(func, "attr", None)) != "kiln_command":
                continue
            words = _words(node.args[0]) if node.args else None
            if words is not None:
                for value in node.args[1:]:
                    if isinstance(value, ast.Starred):
                        continue  # an optional flag and its value; their count is not known here
                    literal = value.value if isinstance(value, ast.Constant) else None
                    words.append(literal if isinstance(literal, str) and literal.startswith("-") else "{}")
            found.append((rel.as_posix(), node.lineno, words))
    return found


def _named(words: list[str]) -> str:
    return " ".join(w for w in words if not w.startswith("-") and w != "{}" and not w.startswith("<"))


def _only_goes_on(words: list[str], tree: dict[str, Any]) -> bool:
    return "does not run without" in (command_line_problem(words, tree) or "")


def test_every_named_command_exists_on_a_plain_install():
    """A lap found two messages naming commands no install has: a push refusal
    said a design id is "as `kiln design` lists it" (``design`` only holds
    lock/unlock/archive), and the fulfillment auth refusal said "See: kiln
    auth setup" (``auth`` saves printer credentials and takes no argument).
    The literal gate asked only whether a line was BUILT where Kiln runs, never
    whether the command it built exists."""
    tree = _plain_cli()
    lines = _named_lines()
    assert len(lines) > 50, "the reader stopped seeing kiln_command calls"
    problems = [
        f"{path}:{line}: " + (command_line_problem(words, tree) if words is not None
                              else "pass Kiln's own words as a literal, values after them")
        for path, line, words in lines
        if words is None or command_line_problem(words, tree)
        and not (_only_goes_on(words, tree) and (path, _named(words)) in GOES_ON)
    ]
    assert not problems, "Name a command that runs as written on a plain install:\n  " + "\n  ".join(problems)
    going_on = {(path, _named(words)) for path, _line, words in lines if words and _only_goes_on(words, tree)}
    assert set(GOES_ON) <= going_on, f"delete these GOES_ON rows: {sorted(set(GOES_ON) - going_on)}"


def test_the_command_reader_can_fail():
    tree = {
        "": {"group": True, "options": {}, "room": 0},
        "design": {"group": True, "options": {}, "room": 0},
        "design lock": {"group": False, "options": {"--json": False}, "room": 1},
        "consent": {"group": True, "options": {}, "room": 0},
        "consent window": {"group": False, "options": {"--for": True, "--printer": True}, "room": 0},
        "auth": {"group": False, "options": {"--name": True}, "room": 0},
    }
    assert command_line_problem(["design"], tree) == "`kiln design` needs one of its commands"
    assert command_line_problem(["merge", "run"], tree) == "`kiln` has no command 'merge'"
    assert command_line_problem(["auth", "setup"], tree) == "`kiln auth` takes 0 argument(s), not 1"
    assert command_line_problem(["consent", "window", "--fleet"], tree) == "`kiln consent window` has no option --fleet"
    assert command_line_problem(["consent", "window", "--for", "2h", "--printer", "{}"], tree) is None
    assert command_line_problem(["design", "lock", "{}", "--json"], tree) is None
    tree["clear"] = {"group": False, "options": {"--note": True, "-n": True}, "required": [["--note", "-n"]], "room": 0}
    assert command_line_problem(["clear"], tree) == "`kiln clear` does not run without --note"
    assert command_line_problem(["clear", "-n", "looked"], tree) is None


def test_the_line_an_active_stop_prints_clears_that_stop(tmp_path, monkeypatch):
    """The words a person reads when a command is refused under a stop, run as
    written, clear the stop on the printer they name."""
    from click.testing import CliRunner

    import kiln.emergency as emergency
    from kiln.cli import main as cli_main

    asked: list[tuple[str, str]] = []

    class _Stops:
        def clear_stop_with_ack(self, printer, *, acknowledged_by, ack_note):
            asked.append((printer, ack_note))
            return {"success": True, "status": {}}

    monkeypatch.setenv("KILN_CLI", "kiln")
    monkeypatch.setattr(emergency, "get_emergency_coordinator", lambda: _Stops())
    said = cli_main._emergency_block_message("Garage A1", {})
    line = shlex.split(re.search(r"`([^`]+)`", said).group(1))
    run = CliRunner().invoke(cli_main.cli, line[1:])

    assert run.exit_code == 0, run.output
    assert asked == [("Garage A1", "what you checked")]


def test_a_name_with_a_space_stays_one_argument(monkeypatch):
    """Printer and file names went into the line unquoted, so a printer called
    "Garage A1" was told `kiln consent window --for 2h --printer Garage A1`,
    which hands the CLI two words.  Every test used one-word names."""
    from kiln import cli_command, server

    monkeypatch.setenv(cli_command.CLI_ENV, "kiln")
    message = server._no_yes_at_home("start_print", "my part.3mf", "Garage A1")
    lines = [shlex.split(line) for line in re.findall(r"`([^`]*\bkiln [^`]*)`", message)]
    assert ["kiln", "print", "my part.3mf"] in lines, message
    assert any(line[-2:] == ["--printer", "Garage A1"] for line in lines), message


def test_a_value_is_quoted_the_windows_way_there(monkeypatch):
    """The design-history commands quoted their ids with POSIX single quotes,
    which Windows' cmd does not read."""
    from kiln import cli_command

    monkeypatch.setenv(cli_command.CLI_ENV, "kiln")
    monkeypatch.setattr(cli_command, "_ON_WINDOWS", True)
    assert cli_command.kiln_command("design unlock", "my mug") == 'kiln design unlock "my mug"'
    assert cli_command.kiln_command("cloud push", "mug") == "kiln cloud push mug"
