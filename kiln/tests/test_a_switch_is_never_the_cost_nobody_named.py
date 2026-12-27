"""Advice about LAN Only Mode or Developer Mode says what it turns off.

With both on, Bambu Handy and Bambu's cloud stop working with the printer.  A
person who is told to switch one is told that in the same breath, wherever the
sentence is, and a person whose access code was turned down is not sent to a
switch at all: a code is read from the screen and saved again.

Every other make is told of its own key, in its own place, and of nothing that
only a Bambu printer has.
"""

from __future__ import annotations

import ast
import ftplib
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

import kiln
import kiln.server as srv
from kiln.printer_backends import backend_for
from kiln.printers import bambu, engagement
from kiln.printers.base import PrinterError
from kiln.registry import PrinterRegistry

from ._printers_with_a_fault import REFUSES, WRONG, kiln_set_up_on, printer

_PACKAGE = Path(kiln.__file__).resolve().parent
_REPO = _PACKAGE.parents[2]
_NAME = "Workshop"

#: The camera's own switch is another switch, and costs a person nothing; the
#: LAN Only page is where the access code is.
_SWITCH = re.compile(r"LAN[ -]Only(?! Liveview| page)|Developer Mode|LAN mode", re.I)
_TELLS_TO_SWITCH = re.compile(
    r"\b(turn|switch|toggle|flip|enable|disable|activate|deactivate|put|set)\b|\bboth on\b|\bmust be on\b"
    r"|\bmode\b[^.]{0,40}\bis on\b", re.I,
)
_COST = "Bambu Handy"
#: What stands for the cost in a sentence built from parts.
_COST_NAMES = {"BAMBU_SWITCHES_COST", "takes_commands_only_with_both_switches"}
_LEAVE_THEM = "Leave LAN Only Mode and Developer Mode as they are."


# ---------------------------------------------------------------------------
# Every sentence in the package and its pages
# ---------------------------------------------------------------------------


def _whole(node: ast.AST) -> tuple[str, set[str]] | None:
    """The text a string expression spells, and the names it is built from."""
    if isinstance(node, ast.Constant):
        return (node.value, set()) if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        text, names = "", set()
        for part in node.values:
            if isinstance(part, ast.Constant):
                text += str(part.value)
            else:
                text += " "
                names |= {n.id for n in ast.walk(part) if isinstance(n, ast.Name)}
                names |= {n.attr for n in ast.walk(part) if isinstance(n, ast.Attribute)}
        return text, names
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _whole(node.left), _whole(node.right)
        if left is None and right is None:
            return None
        text, names = "", set()
        for side, found in ((node.left, left), (node.right, right)):
            if found is not None:
                text, names = text + found[0], names | found[1]
            else:
                names |= {n.id for n in ast.walk(side) if isinstance(n, ast.Name)}
        return text, names
    return None


def _notes_to_developers(tree: ast.Module) -> set[int]:
    """The docstrings nobody but a developer reads: every one but a tool's."""
    notes = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        is_tool = any("tool" in ast.unparse(d) for d in getattr(node, "decorator_list", []))
        first = node.body[0] if node.body else None
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and not is_tool:
            notes.add(id(first.value))
    return notes


def _sentences_in_code() -> Iterator[tuple[str, str, set[str]]]:
    for path in sorted(_PACKAGE.rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not _SWITCH.search(source):
            continue
        tree = ast.parse(source)
        notes, stack = _notes_to_developers(tree), [tree]
        while stack:
            node = stack.pop()
            found = None if id(node) in notes else _whole(node)
            if found is not None:
                yield f"{path.relative_to(_PACKAGE)}:{node.lineno}", *found
            else:
                stack.extend(ast.iter_child_nodes(node))


def _paragraphs_in_pages() -> Iterator[tuple[str, str, set[str]]]:
    for path in sorted([*_REPO.glob("*.md"), *_REPO.glob("kiln/*.md"), *_REPO.glob("docs/**/*.md")]):
        if "CHANGELOG" in path.name:
            continue
        for paragraph in re.split(r"\n\s*\n", path.read_text(encoding="utf-8")):
            yield str(path.relative_to(_REPO)), paragraph, set()


def _costs_somebody_and_does_not_say(text: str, names: set[str]) -> bool:
    return bool(
        _SWITCH.search(text) and _TELLS_TO_SWITCH.search(text) and _COST not in text and not names & _COST_NAMES
    )


def test_every_sentence_that_sends_a_person_to_a_switch_says_what_it_turns_off():
    silent = [
        f"{where}: {' '.join(text.split())[:160]}"
        for where, text, names in (*_sentences_in_code(), *_paragraphs_in_pages())
        if _costs_somebody_and_does_not_say(text, names)
    ]
    assert silent == []


def test_the_reading_can_find_one():
    assert _costs_somebody_and_does_not_say("Turn LAN Only Mode off and on again to make a new code.", set())
    assert _costs_somebody_and_does_not_say("Check that Developer Mode is on.", set())
    assert not _costs_somebody_and_does_not_say(_LEAVE_THEM, set())
    assert not _costs_somebody_and_does_not_say("Turn on LAN Only Liveview on the printer's screen.", set())
    where = {where.split(":")[0] for where, text, _ in _sentences_in_code() if _SWITCH.search(text)}
    assert "printer_backends.py" in where


# ---------------------------------------------------------------------------
# What a person whose credential was turned down is told
# ---------------------------------------------------------------------------


@pytest.fixture
def refused(monkeypatch, tmp_path):
    """The reply of a status read on a printer of *make* that turned Kiln's credential down."""
    monkeypatch.setattr("kiln.serve_siblings.printer_connection_holders", lambda _host: {"supported": False})
    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: True)
    monkeypatch.setattr(srv, "_tool_limiter", srv._ToolRateLimiter())
    machines = []

    def _read(make: str) -> tuple[str, str, object]:
        machine = printer(make, monkeypatch, tmp_path, mood=REFUSES)
        machines.append(machine)
        adapter = kiln_set_up_on(make, machine, WRONG)
        registry = PrinterRegistry()
        registry.register(_NAME, adapter)
        monkeypatch.setattr("kiln.registry.get_registry", lambda: registry)
        monkeypatch.setattr(srv, "_get_registry", lambda: registry)
        monkeypatch.setattr(srv, "_adapter", adapter)
        reply = srv.printer_status(printer_name=_NAME)
        read, error = reply.get("printer") or {}, reply.get("error") or {}
        return read.get("remedy") or error.get("message") or "", adapter.name, adapter

    yield _read
    for machine in machines:
        machine.close()


def _names_no_switch(said: str) -> None:
    assert not _SWITCH.search(said.replace(_LEAVE_THEM, "")), said


def test_a_bambu_printers_refused_code_is_read_again_and_saved(refused):
    said, _, adapter = refused("BambuAdapter")
    _names_no_switch(said)
    assert "answered and turned down the access code" in said
    assert "on the printer's screen" in said and "save it in Kiln again" in said
    assert "refresh icon" in said and _LEAVE_THEM in said
    with pytest.raises(PrinterError) as sent:
        adapter.set_tool_temp(200)
    _names_no_switch(str(sent.value))
    assert "save it in Kiln again" in str(sent.value)


def test_a_code_turned_down_at_the_file_port_too_names_no_switch(refused, monkeypatch, tmp_path):
    _, _, adapter = refused("BambuAdapter")

    class _TurnsItDown:
        def __init__(self, *_args: object, **_settings: object) -> None:
            pass

        def connect(self, *_args: object, **_settings: object) -> None:
            pass

        def login(self, *_args: object) -> None:
            raise ftplib.error_perm("530 Login incorrect.")

        def __getattr__(self, _name: str):
            return lambda *_args, **_settings: None

    monkeypatch.setattr(bambu, "_ImplicitFTP_TLS", _TurnsItDown)
    part = tmp_path / "gasket.gcode"
    part.write_text("G28\n")
    with pytest.raises(PrinterError) as sent:
        adapter.upload_file(str(part))
    _names_no_switch(str(sent.value))
    assert "save it in Kiln again" in str(sent.value)


@pytest.mark.parametrize(
    "make", ["CrealityAdapter", "DuetAdapter", "MoonrakerAdapter", "OctoPrintAdapter", "PrusaLinkAdapter"]
)
def test_every_other_make_is_told_of_its_own_key_in_its_own_place(make, refused):
    said, slug, _ = refused(make)
    need = next(n for n in backend_for(slug).needs if n.key == "api_key")
    assert need.where in said, said
    assert not re.search(r"bambu|\bLAN\b|developer mode|handy|access code|studio", said, re.I), said


def test_a_printer_that_turns_commands_down_says_the_switches_and_their_cost():
    """Error 0502-4007 comes with the switches off, and after a restart with
    them on; only a person who has them on is told to switch them off and on."""
    said = bambu._KNOWN_PRINT_ERRORS[0x05024007]
    assert "LAN Only Mode and Developer Mode both on" in said and _COST in said
    again = said.index("If both are on already")
    assert "off and on" in said[again:] and "off and on" not in said[:again]
    assert "access code will NOT work" not in said and "NEW access code" not in said
