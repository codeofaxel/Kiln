"""A printer Kiln can't reach may still be printing, so no code may take "no answer" for "the print is over".

Two spellings can make that mistake, and both are looked for in every file: one
list that holds the ways a print ends beside the ways a printer goes out of
reach, and "it isn't printing" taken from any state but printing or paused.
Each place that uses one says here what it does with a printer out of reach.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import kiln

OVER = {"IDLE", "ERROR", "CANCELLING"}
OUT_OF_REACH = {"OFFLINE", "UNAUTHORIZED", "CONNECTION_LIMIT"}
RUNNING = {"PRINTING", "PAUSED"}

BOTH_IN_ONE_LIST = {
    "cli/main.py::print_cmd": "before a print starts: a printer in error and one out of reach both can't take it",
    "emergency.py::stop_not_shown": "after an emergency stop: the printer's own word for switched off; one out of reach comes with why and shows no stop",
    "printers/duet.py::DuetAdapter.cancel_print": "the board answered, with its own word for switched off; no answer raises",
    "printers/duet.py::DuetAdapter._wait_for_paused": "the board answered, with its own word for switched off; no answer raises",
}
NOT_PRINTING = {
    "auto_record_hook.py::fire_terminal_state_hook": "reads what the printer did before; out of reach is no ending there",
    "auto_record_hook.py::observe_state": "a print heard again after a silence is taken up again, not ended",
    "auto_record_hook.py::stopped_without_finishing": "notes when it went quiet, so a print cut short can be carried on",
    "gcode.py::_mid_print_refusal": "homing is refused, as it is for a printer Kiln can't read",
    "live_speed_floor.py::running_print_names": "a speed-up is not checked against a file, and the reply says so",
    "plugins/printer_bench_tools.py::_advance": "the lesson waits, and says what the printer reads",
    "print_figures.py::comment": "the report names the state it read",
    "print_watchdog.py::PrintWatchdog._follow_job": "a printer it can't read was left out before this",
    "printers/base.py::PrinterAdapter._not_paused_refusal": "the resume goes on, and the printer answers it",
    "printers/base.py::PrinterAdapter._verify_resume_took": "the resume is said as sent, not as failed",
    "printers/duet.py::DuetAdapter.cancel_print": "the board answered; no answer raises",
    "ran_as_sliced.py::observe_state": "nothing is written down",
    "report_clock.py::_read": "the print last seen is still the one on",
    "server.py::_PauseKeepAlive._reassert": "a reading that says nothing was left out before this",
    "server.py::_begin_resume_reheat": "nothing is heated",
    "traceability.py::TraceabilityEngine.complete_record": "a record's own word, not a printer's",
}


def _status_words(node: ast.AST, named: dict[str, set[str]]) -> set[str]:
    """The printer states *node* names, as members, as words, or through a list the module gave a name."""
    found: set[str] = set()
    for part in ast.walk(node):
        if isinstance(part, ast.Attribute) and ast.unparse(part.value).endswith("PrinterStatus"):
            found.add(part.attr)
        elif isinstance(part, ast.Constant) and isinstance(part.value, str) and part.value == part.value.lower():
            found.add(part.value.upper())
        elif isinstance(part, ast.Name):
            found |= named.get(part.id, set())
    return found & (OVER | OUT_OF_REACH | RUNNING)


def places(root: Path) -> tuple[set[str], set[str]]:
    """``(a list that holds both, "not printing" taken for an answer)``, each as ``file::function``."""
    both: set[str] = set()
    not_printing: set[str] = set()

    def look(node: ast.AST, where: str, inside: tuple[str, ...], named: dict[str, set[str]]) -> None:
        for child in ast.iter_child_nodes(node):
            here = f"{where}::{'.'.join(inside)}"
            if isinstance(child, (ast.Set, ast.List, ast.Tuple)):
                words = _status_words(child, named)
                if words & OVER and words & OUT_OF_REACH:
                    both.add(here)
            elif isinstance(child, ast.Compare) and any(isinstance(op, (ast.NotEq, ast.NotIn, ast.IsNot)) for op in child.ops):
                if any(_status_words(side, named) & RUNNING for side in child.comparators):
                    not_printing.add(here)
            goes_in = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            look(child, where, (*inside, child.name) if goes_in else inside, named)

    for file in root.rglob("*.py"):
        where = file.relative_to(root).as_posix()
        if "/data/" in where:
            continue
        tree = ast.parse(file.read_text(encoding="utf-8"))
        named = {
            target.id: _status_words(line.value, {})
            for line in tree.body if isinstance(line, (ast.Assign, ast.AnnAssign)) and line.value is not None
            for target in (line.targets if isinstance(line, ast.Assign) else [line.target]) if isinstance(target, ast.Name)
        }
        look(tree, where, (), named)
    return both, not_printing


def test_every_place_that_could_make_the_mistake_says_why_it_does_not() -> None:
    both, not_printing = places(Path(kiln.__file__).parent)
    assert both == set(BOTH_IN_ONE_LIST), "use PRINT_OVER_STATES, UNREACHABLE_STATES or NO_WORD_STATES, or say why here"
    assert not_printing == set(NOT_PRINTING), "what does this do with a printer it can't reach?  Say so here"


@pytest.mark.parametrize(("line", "found_in"), [
    ("DONE = {PrinterStatus.IDLE, PrinterStatus.OFFLINE}", "a list"),
    ('DONE = frozenset({"idle", "error", "offline"})', "a list"),
    ("def go(s):\n    return s in (PrinterStatus.ERROR, PrinterStatus.UNAUTHORIZED)", "a list"),
    ("def go(s):\n    if s.state != PrinterStatus.PRINTING:\n        stop()", "not printing"),
    ('GOING = {"printing", "paused"}\ndef go(s):\n    return s.value not in GOING', "not printing"),
    ("def go(s):\n    return s in (PrinterStatus.IDLE, PrinterStatus.ERROR)", ""),
    ("def go(s):\n    return s is PrinterStatus.PRINTING", ""),
])
def test_both_spellings_are_found(line: str, found_in: str, tmp_path) -> None:
    (tmp_path / "new.py").write_text(line, encoding="utf-8")
    both, not_printing = places(tmp_path)
    assert ("a list" if both else "not printing" if not_printing else "") == found_in
