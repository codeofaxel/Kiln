"""Every terminal command that works with a printer, typed at one that is saved.

A terminal starts with no printer open, only the ones saved, so a command that
looks for one already open finds nothing.  Each command here runs whole, as it
is typed, against a small Klipper printer answering on this computer: it has
to reach that printer, never say the printer isn't there, and do no more to a
printer that leaves out that it is printing than to one that says so.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Iterator
from typing import Any

import click
import pytest
from click.testing import CliRunner

from kiln.cli.main import cli
from tests._a_klipper_printer import FAILED, NAME, NOT_THERE, UNANSWERED, UNSAID, saved_in, turned_on

#: What each command is typed with, in ``FILE`` a print file on this computer.
TYPED: dict[str, list[str]] = {
    "ams": [], "calibrate": [], "cancel": [], "files": [], "firmware status": [], "firmware update": [],
    "firmware rollback": ["klipper"], "gcode": ["M115"], "health": [], "level": ["--trigger"], "material show": [],
    "monitor": ["--interval", "0.1", "--timeout", "1"], "pause": [], "preflight": [], "print": ["--status"],
    "report": [], "resume": [], "snapshot": [], "speed": [], "status": [], "stream": ["--check"],
    "upload": ["FILE"], "wait": ["--timeout", "0.1"],
    "emergency-clear": ["--ack-note", "looked", "--printer", NAME], "emergency-status": ["--printer", NAME],
    "emergency-stop": ["--printer", NAME], "emergency-trip": [NAME],
    "filament load": ["--printer", NAME], "filament purge": ["--printer", NAME], "filament unload": ["--printer", NAME],
    "filament wipe": ["--printer", NAME], "home": ["--printer", NAME], "park": ["--printer", NAME],
    "machine repair": ["--kind", "nozzle", NAME, "done"], "machine repair-guide": ["--printer", NAME],
    "plate clear": ["--printer", NAME], "plate status": ["--printer", NAME], "queue clear": ["--printer", NAME],
    "queue submit": ["--printer", NAME, "FILE"], "set-model": ["--printer", NAME, "voron_2"],
    "temp": ["--printer", NAME], "watch": ["--printer", NAME, "--delay", "0", "--checks", "1", "--interval", "0"],
}
#: The commands that answer from Kiln's own records, or before the printer is asked anything.
FROM_KILNS_RECORDS = {
    "ams", "speed", "set-model", "queue clear", "queue submit", "machine repair", "machine repair-guide",
    "emergency-clear", "emergency-status", "plate clear", "plate status", "firmware rollback",
}
NOT_TYPED_HERE = {
    "auth": "saves a printer", "setup": "saves a printer", "quickstart": "saves a printer",
    "doctor": "checks this computer and every saved printer", "verify": "the same check as doctor",
    "consent window": "only a person at a terminal opens one", "sharing team-printers add": "asks the account",
    "ingest watch": "runs until it is stopped", "ingest service install": "sets up a login service",
}

def commands(group: click.Group, path: tuple[str, ...] = ()) -> Iterator[tuple[str, click.Command]]:
    for name in group.list_commands(click.Context(group)):
        command = group.get_command(click.Context(group), name)
        if isinstance(command, click.Group):
            yield from commands(command, (*path, name))
        elif command is not None and not command.hidden:
            yield " ".join((*path, name)), command


def works_with_a_printer(command: click.Command) -> bool:
    named = {"printer", "printers", "printer_name", "machine_name"} & {p.name for p in command.params}
    return bool(named) or bool(re.search(r"\b_(?:get|make|door)_adapter", inspect.getsource(inspect.unwrap(command.callback))))


def test_every_command_that_works_with_a_printer_is_typed_here() -> None:
    kilns_own = {name for name, command in commands(cli) if (command.callback.__module__ or "").startswith("kiln.")}
    here = {name for name, command in commands(cli) if name in kilns_own and works_with_a_printer(command)}
    assert here - set(TYPED) - set(NOT_TYPED_HERE) == set(), "type these at a printer too"
    assert (set(TYPED) | set(NOT_TYPED_HERE)) - here == set(), "these are gone"


@pytest.fixture
def printer(tmp_path, monkeypatch) -> Iterator[Any]:
    """A printer saved as ``voron``, answering on this computer; ``asked`` is what it was asked."""
    server = turned_on()
    config = tmp_path / "config.yaml"
    saved_in(config, server)
    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: config)
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    monkeypatch.setattr("kiln.emergency._coordinator", None)
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("command", sorted(TYPED))
def test_the_command_reaches_the_printer_that_is_saved(command: str, printer: Any, tmp_path) -> None:
    file = tmp_path / "part.gcode"
    file.write_text("G28\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2 E1 F1200\n", encoding="utf-8")
    typed = [*command.split(), *(str(file) if word == "FILE" else word for word in TYPED[command])]
    out = CliRunner().invoke(cli, typed)
    said = re.sub(r"[│╭╮╰╯─\s]+", " ", out.output)
    assert not isinstance(out.exception, Exception) or isinstance(out.exception, SystemExit), repr(out.exception)
    assert not NOT_THERE.search(said), said
    assert "Usage:" not in said, said
    if command not in FROM_KILNS_RECORDS:
        assert printer.asked, f"`kiln {' '.join(typed)}` never asked the printer anything: {said}"


@pytest.mark.parametrize("command", sorted(TYPED))
def test_a_command_for_one_printer_never_reaches_the_one_the_environment_sets(
    command: str, printer: Any, tmp_path, monkeypatch,
) -> None:
    other = turned_on()
    monkeypatch.setenv("KILN_PRINTER_HOST", f"http://127.0.0.1:{other.server_port}")
    monkeypatch.setenv("KILN_PRINTER_TYPE", "moonraker")
    file = tmp_path / "part.gcode"
    file.write_text("G28\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2 E1 F1200\n", encoding="utf-8")
    typed = [*command.split(), *(str(file) if word == "FILE" else word for word in TYPED[command])]
    try:
        out = CliRunner().invoke(cli, ["--printer", NAME, *typed])
        assert other.asked == [], f"`kiln --printer {NAME} {' '.join(typed)}` asked another printer: {out.output}"
        if command not in FROM_KILNS_RECORDS:
            assert printer.asked, out.output
    finally:
        other.shutdown()
        other.server_close()


@pytest.mark.parametrize("command", sorted(TYPED))
def test_a_printer_that_does_not_say_it_is_printing_is_told_no_more_than_one_that_does(
    command: str, printer: Any, tmp_path, monkeypatch,
) -> None:
    file = tmp_path / "part.gcode"
    file.write_text("G28\nM104 S200\nM140 S60\nG1 X10 Y10 Z0.2 E1 F1200\n", encoding="utf-8")
    typed = [*command.split(), *(str(file) if word == "FILE" else word for word in TYPED[command])]
    told: dict[str, set[str]] = {}
    for doing in ("printing", UNSAID, FAILED, UNANSWERED):
        printer.doing = doing  # a cancel or a pause it takes changes what it is doing
        printer.told.clear()
        monkeypatch.setattr("kiln.emergency._coordinator", None)
        CliRunner().invoke(cli, typed)
        told[doing] = {re.sub(r"%3B\+kiln\+\w+|[0-9a-f]{32}", "", said) for said in printer.told}
    if command != "resume":  # a printer that is printing stays as it is
        assert told[UNSAID] | told[FAILED] | told[UNANSWERED] <= told["printing"]


@pytest.mark.parametrize("typed", [["emergency-stop", "--printer", NAME], ["emergency-trip", NAME], ["emergency-trip", NAME.title()]])
def test_a_stop_from_a_terminal_stops_the_printer(typed: list[str], printer: Any) -> None:
    out = CliRunner().invoke(cli, typed)
    assert "/printer/emergency_stop" in printer.asked, out.output
    assert out.exit_code == 0, out.output


def test_a_printer_that_is_working_is_healthy(printer: Any) -> None:
    said = json.loads(CliRunner().invoke(cli, ["health", "--json"]).output)["data"]
    assert (said["printer_online"], said["printer_state"], said["healthy"]) == (True, "printing", True)
