"""A printer in the middle of a print that answers only in part: a question fails, or an answer leaves something out.

Idle is what a printer says, never what is left when it says nothing.  Read as
idle, a running print is called over, and the next one can start on top of it.
Each kind of printer is asked how it is with every question failing in turn,
and with everything in every answer left out in turn.
"""

from __future__ import annotations

import copy
import json
import sys
import time
import types
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from kiln.cli.main import _make_adapter
from kiln.printer_backends import PRINTER_TYPES
from kiln.printers.base import PRINT_OVER_STATES, PrinterError, PrinterState, PrinterStatus
from tests._marlin_stand_in import MarlinStandIn
from tests._printers_on_the_web import OnTheWeb, duet, klipper, octoprint, prusa
from tests._saved_printer_kinds import saved_entry

ON_THE_WEB: dict[str, Callable[..., tuple[int, Any]]] = {
    "moonraker": klipper, "creality": klipper, "octoprint": octoprint, "prusalink": prusa, "duet": duet,
}
#: What a printer that reports on its own last said of a print that is running.
LAST_SAID: dict[str, dict[str, Any]] = {
    "elegoo": {"CurrentStatus": [13], "TempOfNozzle": 215.0, "TempTargetNozzle": 215.0, "PrintInfo": {"Status": 13, "Filename": "part.gcode"}},
    "bambu": {"gcode_state": "RUNNING", "mc_percent": 40, "nozzle_temper": 215.0, "nozzle_target_temper": 215.0, "gcode_file": "part.gcode"},
}


def left_out(answer: Any, named: str = "") -> Iterator[tuple[str, Any]]:
    """*answer* with each thing in it left out in turn, and that thing's name."""
    for key in list(answer) if isinstance(answer, dict) else []:
        without = {k: v for k, v in answer.items() if k != key}
        yield f"{named}.{key}", without
        for deeper, inside in left_out(answer[key], f"{named}.{key}"):
            yield deeper, {**answer, key: inside}


def still_on(adapter: Any, without: str) -> None:
    """Whatever *adapter* reads now, it is not that the print is over."""
    try:
        state, job = adapter.get_state(), adapter.get_job()
    except PrinterError:
        return
    assert state.confirmed_state not in PRINT_OVER_STATES, f"without {without}: {state.state.value}"
    assert state.last_job_result is None and getattr(job, "ended_as", None) is None, f"without {without}: {state} {job}"


class InPart(OnTheWeb):
    """A printer whose answer to ``spoiled`` is ``instead``; ``asked`` is every question it was put."""

    spoiled: str | None = None
    instead: tuple[int, Any] = (500, {})

    def __init__(self, kind: str, says: Callable[..., tuple[int, Any]]) -> None:
        self.asked: dict[str, tuple[int, Any]] = {}
        super().__init__(kind, says)

    def answer(self, path: str, asked: dict[str, str]) -> tuple[int, Any]:
        question = f"{path} {json.dumps(asked, sort_keys=True)}"
        self.asked[question] = self.says(path, asked, False)
        return self.instead if question == self.spoiled else self.asked[question]


def test_every_kind_of_printer_is_asked_here() -> None:
    assert set(ON_THE_WEB) | set(LAST_SAID) | {"usb"} == set(PRINTER_TYPES)


@pytest.mark.parametrize("kind", ON_THE_WEB)
def test_a_printer_that_answers_in_part_is_not_idle(kind: str, monkeypatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    printer = InPart(kind, ON_THE_WEB[kind])
    try:
        adapter = _make_adapter(printer.saved_as)
        printer.asked.clear()
        assert adapter.get_state().confirmed_state is PrinterStatus.PRINTING
        adapter.get_job()
        tried = 0
        for question, (_code, answer) in copy.deepcopy(printer.asked).items():
            spoiled = [("an answer", (500, {"error": "Timeout"})), ("anything in it", (200, {})), *(
                (what, (200, rest)) for what, rest in left_out(answer)
            )]
            for what, instead in spoiled:
                printer.spoiled, printer.instead, tried = question, instead, tried + 1
                still_on(adapter, f"{what} to {question}")
        assert tried > 8
    finally:
        printer.close()


class _HalfHeard(MarlinStandIn):
    """Marlin in the middle of a print from its card, one of whose answers goes wrong."""

    printing = "part.gcode"
    instead: dict[str, tuple[str, ...]] = {}

    def _command(self, command: str) -> None:
        if command in self.instead:
            self._say(*self.instead[command])
        else:
            super()._command(command)


def _at_the_usb_port(monkeypatch, port: MarlinStandIn) -> Any:
    module = types.ModuleType("serial")
    module.Serial = lambda *_a, **_k: port  # type: ignore[attr-defined]
    module.SerialException = OSError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "serial", module)
    adapter = _make_adapter(saved_entry("usb"))
    adapter._timeout = 0.05
    return adapter


@pytest.mark.parametrize("command", ["M105", "M27"])
@pytest.mark.parametrize(("what", "heard"), [
    ("an answer", ()), ("anything in it", ("ok",)), ("its own answer", ("ok T:215.00 /215.00 B:60.00 /60.00",)),
    ("a line it can read", ("SD pri~~ng by#e", "ok")), ("the end of it", ("SD printing byte",)),
])
def test_a_usb_printer_that_answers_in_part_is_not_idle(command: str, what: str, heard: tuple[str, ...], monkeypatch) -> None:
    port = _HalfHeard(printing="part.gcode")
    adapter = _at_the_usb_port(monkeypatch, port)
    assert adapter.get_state().confirmed_state is PrinterStatus.PRINTING
    port.instead = {command: heard}
    still_on(adapter, f"{what} to {command}")


@pytest.mark.parametrize(("answer", "state"), [
    ("Not SD printing", PrinterStatus.IDLE), ("Not SD printing.", PrinterStatus.IDLE), ("Not currently playing", PrinterStatus.IDLE),
    ('echo:Unknown command: "M27"', PrinterStatus.IDLE), ("SD printing byte 1000/1000", PrinterStatus.IDLE),
    ("SD print paused", PrinterStatus.PAUSED), ("SD print is paused at 400/1000", PrinterStatus.PAUSED), ("Print saved", PrinterStatus.PAUSED),
    ("SD printing byte 400/1000", PrinterStatus.PRINTING),
])
def test_what_each_firmware_says_of_its_card_is_read(answer: str, state: PrinterStatus, monkeypatch) -> None:
    port = _HalfHeard()
    port.instead = {"M27": (answer, "ok")}
    assert _at_the_usb_port(monkeypatch, port).get_state().confirmed_state is state


@pytest.mark.parametrize("kind", LAST_SAID)
def test_a_report_with_something_left_out_is_not_idle(kind: str) -> None:
    from kiln.printers.bambu import BambuAdapter
    from kiln.printers.elegoo import ElegooAdapter

    entry = saved_entry(kind)
    adapter = (
        ElegooAdapter(host=entry["host"]) if kind == "elegoo"
        else BambuAdapter(host=entry["host"], access_code=entry["access_code"], serial=entry["serial"])
    )
    assert adapter._build_state_from_cache(LAST_SAID[kind]).confirmed_state is PrinterStatus.PRINTING
    for what, report in [("anything", {}), *left_out(LAST_SAID[kind])]:
        state = adapter._build_state_from_cache(report)
        assert isinstance(state, PrinterState) and state.confirmed_state not in PRINT_OVER_STATES, f"without {what}: {state.state.value}"
