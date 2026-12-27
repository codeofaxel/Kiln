"""A printer's fault is told the same way however often it is asked about.

Kiln waits between tries at a printer that did not let it in, and a person or
an AI app asks again inside that wait.  Every read and every command, inside
the waits and after them, gives the reason of the last real try: a refused
credential stays refused, a full printer stays full, one that is off stays off
and a silent one stays silent, with the same next step.  Other copies of Kiln
on the same computer do not change it.

What Kiln remembers is that try and nothing more.  A printer switched off, a
code saved again, a slot freed and a connection that succeeds are each told as
what they are at the next try.

:data:`FAULTS` answers for every make in ``kiln.printers.__all__``: each fault
is either tried here on a printer that has it, or says why that make cannot
have it.  A new make fails until it answers.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

import kiln.printers as printers
import kiln.server as srv
from kiln.printers import engagement
from kiln.printers.base import (
    CAUSE_CONNECTION_LIMIT,
    CAUSE_POWERED_OFF,
    CAUSE_SILENT,
    CAUSE_WRONG_ACCESS_CODE,
    PrinterAdapter,
    PrinterError,
)
from kiln.registry import PrinterRegistry

from ._printers_with_a_fault import (
    FULL,
    HANGS_UP,
    IMPATIENT_S,
    MUTE,
    OFF,
    PATIENT_S,
    REFUSES,
    RIGHT,
    SILENT,
    WELL,
    WRONG,
    kiln_set_up_on,
    printer,
    waits,
)

_NAME = "Workshop"
#: A printer that says nothing because Kiln's own copies hold its connections.
HELD_BY_KILN = "held by Kiln's own copies"

_CAUSE = {
    REFUSES: CAUSE_WRONG_ACCESS_CODE,
    OFF: CAUSE_POWERED_OFF,
    SILENT: CAUSE_SILENT,
    MUTE: CAUSE_SILENT,
    FULL: CAUSE_CONNECTION_LIMIT,
    HANGS_UP: CAUSE_SILENT,
    HELD_BY_KILN: CAUSE_CONNECTION_LIMIT,
}


def _cause_of(make: str, fault: str) -> str:
    """What *fault* is on a printer of *make*: a Bambu printer with no
    connection free takes the next caller and never signs it in."""
    if make == "BambuAdapter" and fault in (HANGS_UP, SILENT):
        return CAUSE_CONNECTION_LIMIT
    return _CAUSE[fault]


_NO_CREDENTIAL = "it asks nobody who they are"
_NO_LIMIT = "it answers each request on its own and has no limit Kiln can meet"
_NO_FEED = "it answers each read itself, so letting Kiln in and saying nothing is being silent"
_ONE_CABLE = "a USB port has one program on it, and opening it is refused, not counted"

#: Every fault, for every make: ``True`` is tried here.
FAULTS: dict[str, dict[str, bool | str]] = {
    "BambuAdapter": {
        REFUSES: True, OFF: True, SILENT: True, HANGS_UP: True, MUTE: True, FULL: True, HELD_BY_KILN: True,
    },
    "CrealityAdapter": {
        REFUSES: True, OFF: True, SILENT: True, HANGS_UP: True, MUTE: _NO_FEED,
        FULL: _NO_LIMIT, HELD_BY_KILN: _NO_LIMIT,
    },
    "DuetAdapter": {
        REFUSES: True, OFF: True, SILENT: True, HANGS_UP: True, MUTE: _NO_FEED, FULL: True,
        HELD_BY_KILN: "the board says itself when its sessions are taken",
    },
    "ElegooAdapter": {
        REFUSES: _NO_CREDENTIAL, OFF: True, SILENT: True, HANGS_UP: True, MUTE: True, HELD_BY_KILN: True,
        FULL: "what it says when it is full is not known, so only Kiln's own copies are counted",
    },
    "MoonrakerAdapter": {
        REFUSES: True, OFF: True, SILENT: True, HANGS_UP: True, MUTE: _NO_FEED,
        FULL: _NO_LIMIT, HELD_BY_KILN: _NO_LIMIT,
    },
    "OctoPrintAdapter": {
        REFUSES: True, OFF: True, SILENT: True, HANGS_UP: True, MUTE: _NO_FEED,
        FULL: _NO_LIMIT, HELD_BY_KILN: _NO_LIMIT,
    },
    "PrusaLinkAdapter": {
        REFUSES: True, OFF: True, SILENT: True, HANGS_UP: True, MUTE: _NO_FEED,
        FULL: _NO_LIMIT, HELD_BY_KILN: _NO_LIMIT,
    },
    "SerialPrinterAdapter": {
        REFUSES: _NO_CREDENTIAL, OFF: True, SILENT: True, HANGS_UP: "a cable carries no connection to drop",
        MUTE: _NO_FEED, FULL: _ONE_CABLE, HELD_BY_KILN: _ONE_CABLE,
    },
}

#: Set up on a printer that answers, and only then given the fault: opening
#: one of these needs an answer.
_OPENED_WHILE_WELL = {("CrealityAdapter", fault) for fault in (OFF, SILENT, HANGS_UP)} | {
    ("SerialPrinterAdapter", fault) for fault in (OFF, SILENT)
}

#: What this computer can see of other Kilns connected to the printer: nothing
#: (no scan on this system), or several copies.
_CANNOT_SEE = {"supported": False}
_SEVERAL = {"supported": True, "kiln_count": 4}


@pytest.fixture(autouse=True)
def _nothing_of_this_computer(monkeypatch):
    """No printer, plan or connection of the machine the test runs on is read."""
    monkeypatch.setattr("kiln.serve_siblings.printer_connection_holders", lambda _host: _CANNOT_SEE)
    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: True)
    monkeypatch.setattr(srv, "_tool_limiter", srv._ToolRateLimiter())
    yield
    while _OPENED:
        _OPENED.pop().disconnect()


#: What each test set up, so its connections end with it.
_OPENED: list[PrinterAdapter] = []


def _several_kilns_run(monkeypatch) -> None:
    monkeypatch.setattr("kiln.serve_siblings.printer_connection_holders", lambda _host: _SEVERAL)


def _in_kilns_hands(monkeypatch, adapter: PrinterAdapter) -> PrinterAdapter:
    registry = PrinterRegistry()
    registry.register(_NAME, adapter)
    monkeypatch.setattr("kiln.registry.get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_adapter", adapter)
    _OPENED.append(adapter)
    return adapter


def _the_wait_ends(adapter: Any) -> None:
    """The next read is a real try again, as it is once the wait is over."""
    backoff = getattr(adapter, "_backoff", None)
    if backoff is not None:
        backoff.next_retry_time = 0.0


def _told() -> tuple[str | None, str]:
    """The cause and the next step a person asking for the printer's status is given."""
    reply = srv.printer_status(printer_name=_NAME)
    read, error = reply.get("printer") or {}, reply.get("error") or {}
    cause = read.get("cause") or reply.get("cause") or error.get("cause")
    said = read.get("remedy") or reply.get("remedy") or error.get("message") or ""
    return cause, said


def _status() -> str:
    return srv.printer_status(printer_name=_NAME)["printer"]["state"]


def _once_noticed(adapter: Any, seconds: float = 20.0) -> list[tuple[str | None, str]]:
    """What six reads say from the first that tells of a fault: a connection
    that has just dropped is noticed a moment later."""
    end = time.monotonic() + seconds
    while (first := _told())[0] is None and time.monotonic() < end:
        time.sleep(0.05)
    return [first, _told(), _told(), *(_the_wait_ends(adapter) or [_told(), _told(), _told()])]


def _read_again_and_again(adapter: Any, *, inside: int = 2) -> list[tuple[str | None, str]]:
    """What status reads say across three tries at the printer, *inside* of them for each try and the wait after it."""
    told = []
    for _wait in range(3):
        told += [_told() for _ in range(inside)]
        _the_wait_ends(adapter)
    return told


def _is_one_reason(told: list[tuple[str | None, str]], cause: str) -> None:
    assert [said_cause for said_cause, _ in told] == [cause] * len(told)
    assert len({said for _, said in told}) == 1, {said for _, said in told}
    assert told[0][1], "no next step was given"


def _commanded(adapter: Any) -> str | None:
    """The cause a command is refused with, or ``None`` when it states none."""
    try:
        adapter._ensure_mqtt() if hasattr(adapter, "_ensure_mqtt") else adapter._ensure_ws()
    except PrinterError as exc:
        return getattr(exc, "read_cause", None)
    return "sent"


def test_every_make_answers_for_every_fault():
    makes = {
        name for name in printers.__all__
        if isinstance(kind := getattr(printers, name), type)
        and issubclass(kind, PrinterAdapter) and kind is not PrinterAdapter
    }
    assert set(FAULTS) == makes
    for make, faults in FAULTS.items():
        assert set(faults) == set(_CAUSE), make
        assert all(answer is True or (isinstance(answer, str) and answer) for answer in faults.values()), make


@pytest.mark.parametrize(
    ("make", "fault"),
    [(make, fault) for make, faults in FAULTS.items() for fault, tried in faults.items() if tried is True],
)
def test_the_reason_never_changes_while_the_fault_does_not(make, fault, monkeypatch, tmp_path):
    mood = SILENT if fault == HELD_BY_KILN else fault
    if fault == HELD_BY_KILN:
        _several_kilns_run(monkeypatch)
    late = (make, fault) in _OPENED_WHILE_WELL
    machine = printer(make, monkeypatch, tmp_path, mood=WELL if late else mood)
    try:
        adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on(make, machine, WRONG if fault == REFUSES else RIGHT))
        if late:
            machine.becomes(mood)
            waits(adapter, IMPATIENT_S)
        # A connection that opened starts no wait, and an Elegoo read waits seconds on one that says nothing.
        inside = 1 if (make, fault) == ("ElegooAdapter", MUTE) else 2
        _is_one_reason(_read_again_and_again(adapter, inside=inside), _cause_of(make, fault))
    finally:
        machine.close()


@pytest.mark.parametrize(
    ("make", "fault"),
    [("BambuAdapter", REFUSES), ("BambuAdapter", FULL), ("BambuAdapter", HANGS_UP), ("BambuAdapter", MUTE)],
)
def test_what_the_printer_answered_stands_whatever_other_kilns_run(make, fault, monkeypatch, tmp_path):
    """Several copies of Kiln explain a printer that says nothing, never one that gave its reason."""
    _several_kilns_run(monkeypatch)
    machine = printer(make, monkeypatch, tmp_path, mood=fault)
    try:
        adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on(make, machine))
        _is_one_reason(_read_again_and_again(adapter), _cause_of(make, fault))
    finally:
        machine.close()


@pytest.mark.parametrize("several_kilns", [False, True], ids=["alone", "several-kilns"])
@pytest.mark.parametrize(
    ("make", "fault"),
    [("BambuAdapter", REFUSES), ("BambuAdapter", FULL), ("BambuAdapter", HANGS_UP), ("BambuAdapter", OFF),
     ("BambuAdapter", SILENT), ("ElegooAdapter", OFF), ("ElegooAdapter", SILENT)],
)
def test_a_command_in_the_wait_is_refused_for_the_same_reason(make, fault, several_kilns, monkeypatch, tmp_path):
    if several_kilns:
        _several_kilns_run(monkeypatch)
    machine = printer(make, monkeypatch, tmp_path, mood=fault)
    try:
        adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on(make, machine))
        cause = _told()[0]
        if not several_kilns or fault not in (OFF, SILENT):
            # Kiln's own copies are a reason for a printer that says nothing.
            assert cause == _cause_of(make, fault)
        assert adapter._backoff.in_cooldown()
        assert [_commanded(adapter) for _ in range(3)] == [cause] * 3
    finally:
        machine.close()


class TestAChangedFaultIsToldAsWhatItIs:
    """What Kiln remembers ends at the next try, whatever that try learns."""

    @pytest.mark.parametrize(
        ("make", "was"),
        [(make, was) for make in ("BambuAdapter", "ElegooAdapter") for was in (REFUSES, FULL, HANGS_UP, SILENT)
         if FAULTS[make][was] is True],
    )
    def test_a_printer_switched_off_after_it_answered(self, make, was, monkeypatch, tmp_path):
        machine = printer(make, monkeypatch, tmp_path, mood=was)
        try:
            adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on(make, machine))
            assert _told()[0] == _cause_of(make, was)
            machine.becomes(OFF)
            waits(adapter, IMPATIENT_S)
            _the_wait_ends(adapter)
            assert [_told()[0] for _ in range(3)] == [CAUSE_POWERED_OFF] * 3
        finally:
            machine.close()

    @pytest.mark.parametrize(
        ("make", "was"),
        [(make, was) for make, faults in FAULTS.items() for was in (REFUSES, FULL, HANGS_UP, SILENT, OFF)
         if faults[was] is True and make != "SerialPrinterAdapter"],
    )
    def test_a_printer_that_lets_kiln_in_again(self, make, was, monkeypatch, tmp_path):
        """A key the printer now takes, a slot freed, a printer switched on:
        the next try connects, and nothing of the old fault is left."""
        late = (make, was) in _OPENED_WHILE_WELL
        machine = printer(make, monkeypatch, tmp_path, mood=WELL if late else was)
        try:
            adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on(make, machine))
            if late:
                machine.becomes(was)
                waits(adapter, IMPATIENT_S)
            assert _told()[0] == _cause_of(make, was)
            machine.becomes(WELL)
            waits(adapter, PATIENT_S)
            _the_wait_ends(adapter)
            assert _status() == "idle"
            assert _told()[0] is None
            backoff = getattr(adapter, "_backoff", None)
            assert backoff is None or (backoff.attempt_count, backoff.in_cooldown()) == (0, False)
        finally:
            machine.close()

    @pytest.mark.parametrize("fault", [REFUSES, FULL])
    def test_a_printer_kiln_was_reading_turns_it_down(self, fault, monkeypatch, tmp_path):
        """What it last reported is older than its answer, and is not told in between."""
        machine = printer("BambuAdapter", monkeypatch, tmp_path)
        try:
            adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on("BambuAdapter", machine))
            assert _status() == "idle"
            machine.becomes(fault)
            _is_one_reason(_once_noticed(adapter), _CAUSE[fault])
        finally:
            machine.close()

    @pytest.mark.parametrize("make", [make for make in FAULTS if make != "SerialPrinterAdapter"])
    def test_a_printer_switched_off_and_on_while_kiln_reads_it(self, make, monkeypatch, tmp_path):
        machine = printer(make, monkeypatch, tmp_path)
        try:
            adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on(make, machine))
            assert _status() == "idle"
            machine.becomes(OFF)
            waits(adapter, IMPATIENT_S)
            _is_one_reason(_once_noticed(adapter), CAUSE_POWERED_OFF)
            machine.becomes(WELL)
            waits(adapter, PATIENT_S)
            _the_wait_ends(adapter)
            assert _status() == "idle"
            assert _told()[0] is None
        finally:
            machine.close()

    def test_a_code_saved_again_is_tried_at_once(self, monkeypatch, tmp_path):
        """The wait belongs to the code that was refused, not to the next one."""
        machine = printer("BambuAdapter", monkeypatch, tmp_path)
        try:
            adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on("BambuAdapter", machine, WRONG))
            assert _told()[0] == CAUSE_WRONG_ACCESS_CODE
            assert adapter._backoff.in_cooldown()
            adapter.update_credentials(access_code=RIGHT)
            assert _status() == "idle"
        finally:
            machine.close()

    def test_a_second_wrong_code_is_refused_as_the_first_was(self, monkeypatch, tmp_path):
        machine = printer("BambuAdapter", monkeypatch, tmp_path)
        try:
            adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on("BambuAdapter", machine, WRONG))
            first = _told()
            adapter.update_credentials(access_code="another-wrong-one")
            assert _told() == first
        finally:
            machine.close()

    @pytest.mark.parametrize("make", ["BambuAdapter", "ElegooAdapter"])
    def test_the_last_failure_can_be_dropped_from_one_place(self, make, monkeypatch, tmp_path):
        """``forget_last_failure`` is all a door with news of its own has to call."""
        machine = printer(make, monkeypatch, tmp_path, mood=OFF)
        try:
            adapter = _in_kilns_hands(monkeypatch, kiln_set_up_on(make, machine))
            assert _told()[0] == CAUSE_POWERED_OFF
            machine.becomes(WELL)
            assert _told()[0] == CAUSE_POWERED_OFF
            adapter.forget_last_failure()
            assert _status() == "idle"
        finally:
            machine.close()
