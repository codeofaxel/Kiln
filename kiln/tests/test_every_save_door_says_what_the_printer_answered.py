"""Every door that saves a printer says what the printer answered to its login.

A code, key or password is saved whatever the printer makes of it, so the
reply is where a person learns that it works, that the printer turned it
down, or that nobody knows yet.  Each door is tried with each make that has a
login, against a printer that takes the credential, one that turns it down
and one that is switched off.

The doors are read from the source: every caller of ``save_printer`` is one,
and a new one fails here until it is driven like the rest.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from click.testing import CliRunner

import kiln
from kiln.cli.main import cli

from ._login_stand_ins import MAKES, stand_in, switched_off
from ._save_doors import DOORS, PARTS, Doors, flat

SOURCE = Path(kiln.__file__).parent
RIGHT, WRONG = "right-one", "wrong-one"

#: What a person calls each make's credential.
CREDENTIAL = {
    "bambu": "access code", "octoprint": "OctoPrint API key", "moonraker": "Moonraker API key",
    "creality": "Moonraker API key", "prusalink": "PrusaLink password", "duet": "machine password",
}


def _callers_of(called: str) -> dict[str, ast.AST]:
    """Each function under ``src/kiln`` that calls *called*, by file and name."""
    found: dict[str, ast.AST] = {}
    for path in SOURCE.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if f"{called}(" not in text:
            continue
        for function in ast.walk(ast.parse(text)):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and _calls(function, called):
                found[f"{path.relative_to(SOURCE).as_posix()}:{function.name}"] = function
    return found


def _calls(function: ast.AST, called: str) -> bool:
    return any(
        isinstance(node, ast.Call)
        and (node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")) == called
        for node in ast.walk(function)
    )


def test_every_door_that_saves_a_printer_is_driven_here_and_says_the_answer():
    doors = _callers_of("save_printer")
    driven = {where for where, _ in DOORS.values()} | set(PARTS)
    assert set(doors) == driven, (
        "A function that saves a printer has no driver in tests/_save_doors.py, or a driver has no function: "
        f"{sorted(set(doors) ^ driven)}"
    )
    silent = [where for where, function in doors.items() if not _calls(function, "after_save")]
    assert not silent, f"These save a printer and never say what it answered (kiln.saved_login.after_save): {silent}"


@pytest.fixture
def doors(monkeypatch, tmp_path) -> Doors:
    return Doors(monkeypatch, tmp_path)


@pytest.mark.parametrize("make", MAKES)
@pytest.mark.parametrize("door", DOORS)
class TestEachDoorAndMake:
    def test_a_credential_the_printer_turns_down_is_said_first(self, door, make, doors, monkeypatch, tmp_path):
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            said = doors.save(door, make, printer.host, WRONG)
            tried = [word for word, _ in printer.logins if word]
        # Saved, as the person asked, and the reply opens with what is wrong with it.
        assert doors.holds("mine") == WRONG
        opening = said.first[:200]
        assert "The printer answered and" in opening and CREDENTIAL[make] in opening, said.first
        assert "turned down" in opening or "refused" in opening, said.first
        assert "Connected!" not in said.text and "answered and let Kiln in" not in said.text
        # Nobody is sent after a camera, or offered a test print, on a printer Kiln cannot use.
        assert not doors.cameras and "Camera" not in said.text, said.text
        assert not doors.offers
        if door.startswith("auth"):
            assert said.exit_code == 1
        if door == "auth --json":
            assert said.fields["status"] == "error" and said.fields["saved"] == "added"
        if make == "bambu":
            assert tried == [WRONG], "asked once, never again to say the same thing"

    def test_a_printer_that_is_off_is_saved_and_its_credential_called_unchecked(self, door, make, doors, monkeypatch):
        said = doors.save(door, make, switched_off(make, monkeypatch), RIGHT)
        assert doors.holds("mine") == RIGHT
        why, called_unchecked, _ = said.text.partition("is saved but not checked")
        assert called_unchecked and why.endswith(f"{CREDENTIAL[make]} "), said.text
        assert "Connected!" not in said.text and "turned down" not in said.text
        assert not doors.cameras and not doors.offers

    def test_a_credential_the_printer_takes_is_said_to_work(self, door, make, doors, monkeypatch, tmp_path):
        with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
            said = doors.save(door, make, printer.host, RIGHT)
        assert doors.holds("mine") == RIGHT and said.exit_code == 0, said.text
        assert "The printer answered and let Kiln in." in said.text
        assert "not checked" not in said.text and "turned down" not in said.text
        # The status that settled it is the one the offer is made from: the printer is read once.
        assert [name for name, state in doors.offers if getattr(state, "connected", False)] == ["mine"]


def test_a_printer_that_asks_for_a_key_nobody_gave_says_so(doors, monkeypatch, tmp_path):
    with stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        said = doors.save("auth --json", "moonraker", printer.host, "")
    assert said.fields["login_check"]["answer"] == "refused"
    assert "asked for its Moonraker API key, which Kiln does not have" in said.first


def test_octoprint_that_took_the_key_with_its_printer_unplugged_is_not_a_refused_key(doors, monkeypatch, tmp_path):
    with stand_in("octoprint", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        answer = printer.answer
        monkeypatch.setattr(printer, "answer", lambda path, key, headers: (
            (409, {"error": "Printer is not operational"}) if path == "/api/printer" and key == RIGHT
            else answer(path, key, headers)
        ))
        said = doors.save("auth --json", "octoprint", printer.host, RIGHT)
    assert said.fields["login_check"]["answer"] == "accepted" and said.exit_code == 0


def test_a_bambu_code_that_works_with_a_serial_that_does_not_points_at_the_serial(doors, monkeypatch, tmp_path):
    with stand_in("bambu", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        said = doors.save("auth", "bambu", printer.host, RIGHT, serial="01P00A999999999")
    assert "let Kiln in. It has not sent its status yet" in said.text and "check the serial number" in said.text


def test_the_printer_asked_is_the_one_just_saved_whatever_the_shell_names(doors, monkeypatch, tmp_path):
    with stand_in("moonraker", monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        monkeypatch.setenv("KILN_PRINTER_HOST", "http://127.0.0.1:9")
        monkeypatch.setenv("KILN_PRINTER_TYPE", "moonraker")
        said = doors.save("auth --json", "moonraker", printer.host, WRONG)
    assert said.fields["login_check"]["answer"] == "refused"


@pytest.mark.parametrize("make", MAKES)
def test_the_command_a_refusal_names_is_all_it_takes(make, doors, monkeypatch, tmp_path):
    """A printer already saved keeps its address, type and serial, so the
    right code or key is the only thing left to type."""
    with stand_in(make, monkeypatch, tmp_path / "printer", takes=RIGHT) as printer:
        said = doors.save("auth", make, printer.host, WRONG)
        command = said.text.partition("The command: `kiln ")[2].partition("`")[0].split()
        before = doors.saved()["mine"]
        done = CliRunner().invoke(cli, [RIGHT if word.startswith("<") else word for word in command])
    assert done.exit_code == 0 and "let Kiln in" in flat(done.output), (command, done.output)
    assert doors.holds("mine") == RIGHT
    kept = {key: value for key, value in doors.saved()["mine"].items() if value != RIGHT}
    assert kept == {key: value for key, value in before.items() if value != WRONG}


def test_a_printer_that_is_not_saved_yet_still_needs_its_address_and_type(doors):
    done = CliRunner().invoke(cli, ["auth", "--name", "mine", "--access-code", RIGHT])
    assert done.exit_code == 2 and "--host and --type" in done.output and not doors.saved()


def test_a_serial_is_not_carried_to_another_address(doors, monkeypatch, tmp_path):
    doors.put("mine", "bambu", "10.0.0.8", WRONG, serial="01P00A123456789")
    done = CliRunner().invoke(cli, ["auth", "--name", "mine", "--host", "10.0.0.9", "--access-code", RIGHT])
    assert done.exit_code == 2 and "--serial" in done.output and doors.holds("mine") == WRONG
