"""An emergency stop reaches the printer it names, answers in seconds, and is a success only when it went out.

Every kind of printer Kiln can save is stopped from a terminal while it is
switched off, while it takes the connection and never answers, and while it
refuses.  None of those is a success, and each answer says to go to the
machine.  What decides which printer is stopped, a printer set in the
environment, an empty name, a wrong one, ``default``, is tried the same way.
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
import types
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import yaml
from click.testing import CliRunner, Result

import kiln.registry as registry_module
from kiln import emergency, server
from kiln.cli.main import cli
from kiln.printer_backends import PRINTER_TYPES
from kiln.printers import bambu, elegoo, serial_adapter
from kiln.printers.base import CAUSE_SILENT, PrinterError, PrinterState, PrinterStatus, nothing_behind_state
from kiln.printers.command_verdict import CommandVerdict
from kiln.registry import PrinterRegistry
from tests._a_klipper_printer import turned_on
from tests._printers_on_the_web import OnTheWeb, duet, klipper_told_to_stop, octoprint, prusa
from tests._saved_printer_kinds import OpenPort, saved_entry

SWITCH_IT_OFF = "switch it off at its power switch"
STOP = "/printer/emergency_stop"


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Silent:
    """Takes every connection and never says a word."""

    def __init__(self) -> None:
        self.listening = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.port = self.listening.getsockname()[1]
        self.held: list[socket.socket] = []
        threading.Thread(target=self._take, daemon=True).start()

    def _take(self) -> None:
        while True:
            try:
                self.held.append(self.listening.accept()[0])
            except OSError:
                return

    def close(self) -> None:
        self.listening.close()
        for connection in self.held:
            connection.close()


class _Refuses(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None: ...

    def do_GET(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_PUT = do_DELETE = do_GET


@pytest.fixture
def terminal(tmp_path, monkeypatch) -> Callable[..., None]:
    """A terminal no Kiln has run in, whose saved printers are the ones given."""
    config = tmp_path / "config.yaml"
    config.touch(mode=0o600)
    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: config)
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    for name in ("KILN_PRINTER_HOST", "KILN_PRINTER_TYPE", "KILN_ESTOP_INPUT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(emergency, "_coordinator", None)
    monkeypatch.setattr(server, "_registry", None)
    monkeypatch.setattr(registry_module, "_registry_singleton", None)
    monkeypatch.setattr("kiln.printers.engagement._multi_machine_tier", lambda: True)
    # The same waits, shorter.
    monkeypatch.setattr(emergency, "_STOP_ANSWER_S", 1.0, raising=False)
    monkeypatch.setattr(emergency, "_STOP_LINE_S", 0.3, raising=False)
    monkeypatch.setattr(emergency, "_STOP_TOTAL_S", 1.6, raising=False)
    monkeypatch.setattr(emergency, "_STOP_SHOWS_S", 0.8, raising=False)
    monkeypatch.setattr(emergency, "_STOP_SHOWS_EVERY_S", 0.05, raising=False)
    monkeypatch.setattr(serial_adapter.SerialPrinterAdapter, "_STOP_WAIT_S", 0.3, raising=False)

    def saved(printers: dict[str, dict[str, Any]], active: str | None = None) -> None:
        config.write_text(yaml.safe_dump({"active_printer": active or next(iter(printers)), "printers": printers}))

    saved.config = config  # type: ignore[attr-defined]
    return saved


@pytest.fixture
def printers() -> Iterator[Callable[[], Any]]:
    """Klipper printers on this computer; each one's ``asked`` is what it was asked."""
    on: list[Any] = []

    def another() -> Any:
        on.append(turned_on())
        return on[-1]

    yield another
    for printer in on:
        printer.shutdown()
        printer.server_close()


def _at(printer: Any) -> dict[str, str]:
    return {"type": "moonraker", "host": f"http://127.0.0.1:{printer.server_port}", "printer_model": "voron_2"}


def _typed(*words: str, within: float = 45.0) -> Result:
    """What typing *words* after ``kiln`` came to, which it has to within *within* seconds."""
    ended: list[Result] = []
    typing = threading.Thread(target=lambda: ended.append(CliRunner().invoke(cli, list(words))), daemon=True)
    typing.start()
    typing.join(within)
    assert ended, f"`kiln {' '.join(words)}` had said nothing after {within:g} seconds"
    return ended[0]


def _said(result: Result) -> dict[str, Any]:
    return json.loads(result.stdout)


# ---------------------------------------------------------------------------
# Every kind of printer
# ---------------------------------------------------------------------------

def _reached_at(kind: str, port: int, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A saved printer of *kind* that is reached at *port* on this computer."""
    entry = saved_entry(kind)
    if kind == "bambu":
        monkeypatch.setattr(bambu, "_MQTT_PORT", port)
        return {**entry, "host": "127.0.0.1"}
    if kind == "elegoo":
        monkeypatch.setattr(elegoo, "_WS_PORT", port)
        return {**entry, "host": "127.0.0.1", "mainboard_id": "ABC123"}
    return {**entry, "host": f"http://127.0.0.1:{port}"}


def _no_stop_is_claimed(result: Result) -> None:
    said = _said(result)
    assert result.exit_code == 1 and said["status"] == "error", result.output
    assert said["data"]["emergency_stop"]["success"] is False, result.output
    assert SWITCH_IT_OFF in said["error"]["message"], result.output


@pytest.mark.parametrize("kind", PRINTER_TYPES)
def test_a_printer_that_is_switched_off_is_never_said_to_have_stopped(kind, terminal, monkeypatch) -> None:
    if kind == "usb":
        gone = types.ModuleType("serial")
        gone.SerialException = OSError  # type: ignore[attr-defined]
        gone.Serial = lambda *_a, **_k: open("/dev/kiln-no-such-port", "rb")  # type: ignore[attr-defined]  # noqa: SIM115
        monkeypatch.setitem(sys.modules, "serial", gone)
        terminal({"m1": saved_entry(kind)})
    else:
        terminal({"m1": _reached_at(kind, _closed_port(), monkeypatch)})
    _no_stop_is_claimed(_typed("emergency-trip", "m1", "--json"))


#: A USB printer is written to and never answers a stop, so there is no silence to tell from a stop.
ANSWERS_A_STOP = [kind for kind in PRINTER_TYPES if kind != "usb"]


@pytest.mark.parametrize("kind", ANSWERS_A_STOP)
def test_a_printer_that_never_answers_is_said_so_in_seconds(kind, terminal, monkeypatch) -> None:
    silent = _Silent()
    try:
        terminal({"m1": _reached_at(kind, silent.port, monkeypatch)})
        _no_stop_is_claimed(_typed("emergency-trip", "m1", "--json"))
    finally:
        silent.close()


@pytest.mark.parametrize("kind", [k for k in ANSWERS_A_STOP if k not in ("bambu", "elegoo")])
def test_a_printer_that_refuses_is_never_said_to_have_stopped(kind, terminal, monkeypatch) -> None:
    refusing = ThreadingHTTPServer(("127.0.0.1", 0), _Refuses)
    refusing.daemon_threads = True
    threading.Thread(target=refusing.serve_forever, daemon=True).start()
    try:
        terminal({"m1": _reached_at(kind, refusing.server_port, monkeypatch)})
        _no_stop_is_claimed(_typed("emergency-trip", "m1", "--json"))
    finally:
        refusing.shutdown()
        refusing.server_close()


class _ElegooLink:
    """An Elegoo printer's own connection, answering a cancel with *ack*, or never."""

    def __init__(self, ack: int | None) -> None:
        self.ack, self.sent, self.answers = ack, [], []  # type: ignore[var-annotated]

    def send(self, said: str) -> None:
        asked = json.loads(said)
        self.sent.append(asked["Data"]["Cmd"])
        if self.ack is not None:
            asked_as = asked["Data"]["RequestID"]
            self.answers.append((asked_as, {"Data": {"Ack": self.ack, "RequestID": asked_as}}))


@pytest.mark.parametrize(("ack", "stopped"), [(0, True), (1, False), (None, False)])
def test_an_elegoo_stop_is_what_the_printer_answered(ack, stopped, monkeypatch) -> None:
    printer = elegoo.ElegooAdapter("127.0.0.1", mainboard_id="ABC123", timeout=1)
    link = _ElegooLink(ack)
    monkeypatch.setattr(printer, "_ensure_ws", lambda: link)
    monkeypatch.setattr(elegoo.ElegooAdapter, "_STOP_WAIT_S", 0.2, raising=False)
    real = threading.Event.wait

    def answered(event: threading.Event, timeout: float | None = None) -> bool:
        while link.answers:
            asked_as, answer = link.answers.pop()
            with printer._pending_lock:
                printer._responses[asked_as] = answer
                waiting = printer._pending.get(asked_as)
            if waiting is not None:
                waiting.set()
        return real(event, timeout)

    monkeypatch.setattr(threading.Event, "wait", answered)
    result = printer.emergency_stop()
    assert elegoo._CMD_CANCEL_PRINT in link.sent
    assert result.success is stopped, result.message
    assert stopped or "power switch" in result.message


def _unsure() -> None:
    raise PrinterError("Kiln could not confirm the printer stopped.", code="STOP_NOT_CONFIRMED")


def _broken() -> None:
    raise PrinterError("The printer has no such command.")


@pytest.mark.parametrize(("stop", "line"), [
    (_unsure, True),  # The lines sent after it are one more try, not the printer's word.
    (lambda: time.sleep(5), True),
    (_broken, False),
    (_broken, CommandVerdict.refused("The printer refused the command.")),
], ids=["could-not-confirm", "never-answered", "line-refused", "line-refused-in-words"])
def test_a_stop_nothing_confirmed_is_never_a_success(stop, line, monkeypatch) -> None:
    printer = types.SimpleNamespace(name="stand-in", emergency_stop=stop, send_gcode=lambda _lines: line)
    registry = PrinterRegistry()
    registry._printers["m1"] = printer  # type: ignore[assignment]
    monkeypatch.setattr(server, "_registry", registry)
    monkeypatch.setattr(emergency, "_STOP_ANSWER_S", 0.3, raising=False)
    record = emergency.EmergencyCoordinator().emergency_stop("m1")
    assert record.success is False and record.error


# ---------------------------------------------------------------------------
# A stop the printer takes
# ---------------------------------------------------------------------------

STOPS, PRINTS_ON, GOES_QUIET = "stops", "prints on", "goes quiet"
SPEAKS_AS = {"octoprint": octoprint, "moonraker": klipper_told_to_stop, "duet": duet, "prusalink": prusa}


#: Kinds whose stop is read back in a test of their own, and which.
READ_BACK_ELSEWHERE = {
    "bambu": "tests/test_every_stop_says_so.py",
    "elegoo": "test_an_elegoo_stop_is_what_the_printer_answered",
    "creality": "its stop and its reading are the moonraker connection's, tried here",
}


def test_every_kind_of_printer_is_tried_taking_a_stop_and_printing_on() -> None:
    assert set(PRINTER_TYPES) == {*SPEAKS_AS, "usb", *READ_BACK_ELSEWHERE}, (
        "a new kind of printer needs its answers in SPEAKS_AS, so a stop it takes and ignores is tried"
    )


class _TakesAStop(OnTheWeb):
    """Takes an emergency stop, and then does what *after* says."""

    def __init__(self, kind: str, after: str) -> None:
        super().__init__(kind, SPEAKS_AS[kind])
        self.after, self.taken = after, False
        self.web.handle_error = lambda *_: None  # type: ignore[method-assign]

    def answer(self, path: str, asked: dict[str, str]) -> tuple[int, Any]:
        if self.taken and self.after == GOES_QUIET:
            raise ConnectionAbortedError
        if path in (STOP, "/api/printer/command", "/api/v1/job/7") or asked.get("gcode") == "M112":
            self.taken = True
            return 200, {}
        return self.says(path, asked, self.taken and self.after == STOPS)


@pytest.fixture
def takes_a_stop(terminal, monkeypatch) -> Iterator[Callable[[str, str], None]]:
    """Save as ``m1`` a printer of a kind that takes a stop and then does what it is told to."""
    on: list[_TakesAStop] = []

    def saved(kind: str, after: str) -> None:
        if kind == "usb":
            port = types.ModuleType("serial")
            port.SerialException = OSError  # type: ignore[attr-defined]
            port.Serial = lambda *_a, **_k: OpenPort(deaf_to_stops=after != STOPS)  # type: ignore[attr-defined]
            monkeypatch.setitem(sys.modules, "serial", port)
            terminal({"m1": saved_entry(kind)})
        else:
            on.append(_TakesAStop(kind, after))
            terminal({"m1": on[-1].saved_as})

    yield saved
    for printer in on:
        printer.close()


#: What each reading of a printer that took a stop says of it: that it stopped, or not.
SHOWS_A_STOP = {
    PrinterStatus.ERROR: True, PrinterStatus.IDLE: True, PrinterStatus.CANCELLING: True,
    PrinterStatus.PRINTING: False, PrinterStatus.PAUSED: False, PrinterStatus.BUSY: False, PrinterStatus.UNKNOWN: False,
    PrinterStatus.STALE: False,
}
#: Readings that come with why the printer was not read, or without a printer behind its own program.
NOT_READ = {PrinterStatus.OFFLINE, PrinterStatus.UNAUTHORIZED, PrinterStatus.CONNECTION_LIMIT}


def test_every_reading_of_a_printer_is_decided_after_a_stop(monkeypatch) -> None:
    monkeypatch.setattr(emergency, "_STOP_SHOWS_S", 0.05)
    assert set(PrinterStatus) == {*SHOWS_A_STOP, *NOT_READ}, "a new reading has to be decided here"
    for status, stopped in SHOWS_A_STOP.items():
        printer = types.SimpleNamespace(get_state=lambda status=status: PrinterState(connected=True, state=status))
        assert (emergency.stop_not_shown(printer) is None) is stopped, status
    for status in NOT_READ:
        unread = PrinterState(connected=False, state=status, cause=CAUSE_SILENT)
        assert emergency.stop_not_shown(types.SimpleNamespace(get_state=lambda unread=unread: unread)), status
    gone = types.SimpleNamespace(get_state=lambda: nothing_behind_state("OctoPrint has no printer."))
    assert emergency.stop_not_shown(gone) is None, "a reading with no printer behind it counts as a stop the printer showed"


@pytest.mark.parametrize(("after", "confirmed"), [(PRINTS_ON, False), (STOPS, True)])
def test_the_stop_commands_sent_when_the_printers_own_stop_fails_are_read_back_too(
    after, confirmed, takes_a_stop, monkeypatch,
) -> None:
    takes_a_stop("octoprint", after)

    def broken(_self: Any) -> None:
        raise PrinterError("The printer has no such command.")

    monkeypatch.setattr("kiln.printers.octoprint.OctoPrintAdapter.emergency_stop", broken)
    record = _said(_typed("emergency-trip", "m1", "--json"))["data"]["emergency_stop"]
    assert record["success"] is confirmed, record
    assert confirmed or "still says it is printing" in record["error"]


def _kept_as_confirmed() -> bool:
    return emergency.get_emergency_coordinator().get_latch_status("m1")["confirmed"]


@pytest.mark.parametrize("kind", [*SPEAKS_AS, "usb"])
def test_a_stop_the_printer_shows_is_a_success(kind, takes_a_stop) -> None:
    takes_a_stop(kind, STOPS)
    result = _typed("emergency-trip", "m1", "--json")
    assert result.exit_code == 0 and _said(result)["status"] == "success", result.output
    assert _kept_as_confirmed() is True


@pytest.mark.parametrize("kind", [*SPEAKS_AS, "usb"])
@pytest.mark.parametrize(("after", "said"), [(PRINTS_ON, "still says it is printing"), (GOES_QUIET, "has not answered since")])
def test_a_stop_the_printer_takes_and_does_not_show_is_never_a_success(kind, after, said, takes_a_stop) -> None:
    takes_a_stop(kind, after)
    result = _typed("emergency-trip", "m1", "--json")
    _no_stop_is_claimed(result)
    record = _said(result)["data"]["emergency_stop"]
    assert ("has not said it stopped" if kind == "usb" else said) in record["error"], result.output
    assert record["actions_taken"] == [], "nothing is known to have been done"
    assert _kept_as_confirmed() is False


@pytest.mark.parametrize("reading", [
    None, {}, types.SimpleNamespace(), types.SimpleNamespace(state="printing"), types.SimpleNamespace(state="idle"),
    PrinterState(connected=False, state=PrinterStatus.UNAUTHORIZED),
    PrinterState(connected=False, state=PrinterStatus.CONNECTION_LIMIT),
], ids=["nothing", "a dict", "no state", "the word printing", "the word idle", "turned away", "too many connections"])
def test_a_reading_kiln_does_not_know_never_shows_a_stop(reading, monkeypatch) -> None:
    monkeypatch.setattr(emergency, "_STOP_SHOWS_S", 0.05)
    printer = types.SimpleNamespace(get_state=lambda: reading)
    assert emergency.stop_not_shown(printer) is not None


def test_a_printer_that_answered_every_time_is_never_said_to_have_gone_quiet(monkeypatch) -> None:
    monkeypatch.setattr(emergency, "_STOP_SHOWS_S", 0.5)
    monkeypatch.setattr(emergency, "_STOP_SHOWS_EVERY_S", 0.05)

    def slow() -> PrinterState:
        time.sleep(0.12)
        return PrinterState(connected=True, state=PrinterStatus.PRINTING)

    for _ in range(3):
        assert "still says it is printing" in (emergency.stop_not_shown(types.SimpleNamespace(get_state=slow)) or "")


def test_the_terminal_says_a_stop_the_printer_took_in_the_records_own_words(terminal) -> None:
    printer = turned_on(deaf=True)
    try:
        terminal({"voron": _at(printer)})
        result = _typed("emergency-stop", "--printer", "voron", "--json")
        told = _said(result)["error"]["message"]
        assert result.exit_code == 1
        assert "took the emergency stop" in told and "still says it is printing" in told
        assert "could not confirm the emergency stop reached" not in told
        assert "start nothing on it until the stop is cleared" in told
    finally:
        printer.shutdown()
        printer.server_close()


# ---------------------------------------------------------------------------
# While it is out
# ---------------------------------------------------------------------------

def test_a_person_is_told_to_go_to_the_machine_while_kiln_still_tries(terminal, monkeypatch) -> None:
    monkeypatch.setattr("kiln.cli.main._STOP_HEADS_UP_S", 0.1, raising=False)
    silent = _Silent()
    try:
        terminal({"voron": _reached_at("moonraker", silent.port, monkeypatch)})
        for typed in (("emergency-trip", "voron"), ("emergency-stop", "--printer", "voron"), ("emergency-stop", "--all")):
            monkeypatch.setattr(emergency, "_coordinator", None)
            result = _typed(*typed, "--json")
            assert "No answer from" in result.stderr and SWITCH_IT_OFF in result.stderr, typed
            assert _said(result)["status"] == "error"
    finally:
        silent.close()


def test_a_stop_that_is_answered_says_nothing_extra(terminal, printers) -> None:
    printer = printers()
    terminal({"voron": _at(printer)})
    result = _typed("emergency-trip", "voron", "--json")
    assert result.exit_code == 0 and "No answer from" not in result.stderr
    assert printer.asked.count(STOP) == 1


# ---------------------------------------------------------------------------
# Which printer
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("typed", [
    ("emergency-trip", "voron"), ("emergency-stop", "--printer", "voron"), ("--printer", "voron", "emergency-stop"),
    ("--printer", "voron", "cancel"), ("--printer", "voron", "pause"),
])
def test_the_printer_named_is_the_one_stopped_whatever_the_environment_sets(typed, terminal, printers, monkeypatch) -> None:
    voron, other = printers(), printers()
    terminal({"voron": _at(voron)})
    monkeypatch.setenv("KILN_PRINTER_HOST", _at(other)["host"])
    monkeypatch.setenv("KILN_PRINTER_TYPE", "moonraker")
    result = _typed(*typed)
    assert other.asked == [], result.output
    assert voron.asked, result.output
    assert result.exit_code == 0, result.output


def test_a_stop_of_every_printer_reaches_the_saved_ones_and_the_environments(terminal, printers, monkeypatch) -> None:
    one, two, other = printers(), printers(), printers()
    terminal({"one": _at(one), "two": _at(two)})
    monkeypatch.setenv("KILN_PRINTER_HOST", _at(other)["host"])
    monkeypatch.setenv("KILN_PRINTER_TYPE", "moonraker")
    result = _typed("emergency-stop", "--all", "--json")
    assert [p.asked.count(STOP) for p in (one, two, other)] == [1, 1, 1], result.output
    assert result.exit_code == 0


def test_a_stop_of_every_printer_names_the_one_it_could_not_open(terminal, printers) -> None:
    one = printers()
    terminal({"one": _at(one), "two": {"type": "bambu", "host": "127.0.0.1"}})  # no serial, no access code
    result = _typed("emergency-stop", "--all", "--json")
    assert one.asked.count(STOP) == 1
    said = _said(result)
    assert result.exit_code == 1 and said["status"] == "error"
    assert [row["printer_name"] for row in said["data"]["not_reached"]] == ["two"]
    assert "two can't be opened" in said["error"]["message"] and SWITCH_IT_OFF in said["error"]["message"]


@pytest.mark.parametrize("typed", [
    ("emergency-trip", ""), ("emergency-trip", "  "), ("emergency-stop", "--printer", ""), ("--printer", "", "emergency-stop"),
])
def test_a_stop_with_an_empty_name_stops_no_other_printer(typed, terminal, printers) -> None:
    active = printers()
    terminal({"voron": _at(active)})
    result = _typed(*typed, "--json")
    assert active.asked == []
    message = _said(result)["error"]["message"]
    assert result.exit_code == 1 and "name given is empty" in message
    assert "No stop was sent" in message and SWITCH_IT_OFF in message


def test_a_repair_with_an_empty_name_marks_no_printer(terminal, printers) -> None:
    from kiln.machine_repairs import condition

    terminal({"voron": _at(printers())})
    result = _typed("machine", "repair", "", "needed", "--json")
    assert result.exit_code == 1 and "name given is empty" in _said(result)["error"]["message"]
    assert condition("voron")["state"] != "needs_repair"


@pytest.mark.parametrize("typed", [("emergency-trip", "vorn"), ("emergency-stop", "--printer", "vorn")])
def test_a_name_no_printer_has_says_which_printers_there_are(typed, terminal, printers) -> None:
    voron = printers()
    terminal({"voron": _at(voron)})
    result = _typed(*typed, "--json")
    said = _said(result)
    assert voron.asked == [] and result.exit_code == 1
    assert "No printer called 'vorn' is saved" in said["error"]["message"]
    assert "Saved printers: voron" in said["error"]["message"] and "No stop was sent" in said["error"]["message"]
    assert said["data"]["emergency_stop"]["actions_taken"] == []


@pytest.mark.parametrize("typed", [("emergency-trip", "default"), ("emergency-stop", "--printer", "default"), ("emergency-stop",)])
def test_default_is_the_active_printer(typed, terminal, printers) -> None:
    one, two = printers(), printers()
    terminal({"one": _at(one), "two": _at(two)}, active="two")
    result = _typed(*typed)
    assert result.exit_code == 0, result.output
    assert STOP in two.asked and one.asked == []


# ---------------------------------------------------------------------------
# Nothing holds a stop back, and what does says so
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("typed", [
    ("emergency-trip", "voron"), ("emergency-stop", "--printer", "voron"), ("--printer", "voron", "cancel"),
    ("--printer", "voron", "pause"),
])
def test_a_stop_never_waits_for_the_terms(typed, terminal, printers, monkeypatch) -> None:
    def asked(*_a: Any, **_k: Any) -> bool:
        raise AssertionError("the Terms were looked up in front of a stop")

    voron = printers()
    terminal({"voron": _at(voron)})
    monkeypatch.delenv("KILN_ACCEPT_TERMS", raising=False)
    monkeypatch.setattr("kiln.cli.main._enforce_terms_gate", asked)
    monkeypatch.setattr("kiln.terms.is_current", lambda *_a, **_k: False)
    result = _typed(*typed)
    assert result.exit_code == 0 and voron.asked, result.output


def _unreadable(config: Any, _monkeypatch: pytest.MonkeyPatch) -> None:
    config.write_bytes("printers:\n  voron:\n    note: caf\xe9\n".encode("latin-1"))


@pytest.mark.parametrize(("why", "spoil", "typed"), [
    ("Invalid emergency input token", lambda _c, m: m.setattr(server, "_ESTOP_INPUT_TOKEN", "s3"), ("emergency-trip", "voron")),
    ("API key", lambda _c, m: m.setattr(server, "_auth", types.SimpleNamespace(
        enabled=True, check_request=lambda **_k: {"authenticated": False, "error": "API key required."},
    )), ("emergency-trip", "voron")),
    ("not saved as UTF-8", _unreadable, ("emergency-trip", "voron")),
    ("not saved as UTF-8", _unreadable, ("emergency-stop", "--printer", "voron")),
    ("Invalid reason", lambda _c, _m: None, ("emergency-stop", "--reason", "because")),
    ("not both", lambda _c, _m: None, ("emergency-stop", "--all", "--printer", "voron")),
])
def test_a_stop_that_is_turned_down_says_none_was_sent(why, spoil, typed, terminal, printers, monkeypatch) -> None:
    voron = printers()
    terminal({"voron": _at(voron)})
    spoil(terminal.config, monkeypatch)
    result = _typed(*typed, "--json")
    message = _said(result)["error"]["message"]
    assert voron.asked == [] and result.exit_code == 1
    assert why in message, message
    assert "No stop was sent" in message and SWITCH_IT_OFF in message


# ---------------------------------------------------------------------------
# From an AI app
# ---------------------------------------------------------------------------

@pytest.fixture
def app(terminal, monkeypatch) -> Callable[..., None]:
    """The tools of a Kiln that has been running since before the printers were saved."""
    monkeypatch.setattr(server, "_tool_limiter", server._ToolRateLimiter())
    monkeypatch.setattr(server, "_adapter", None)
    monkeypatch.setattr(server, "_PRINTER_HOST", "")
    monkeypatch.setattr(server, "_registry", PrinterRegistry())
    return terminal


def test_a_printer_saved_after_kiln_started_is_stopped(app, printers) -> None:
    voron = printers()
    app({"voron": _at(voron)})
    assert server.emergency_stop(printer_name="voron")["success"] is True
    assert voron.asked.count(STOP) == 1


def test_a_stop_of_every_printer_includes_one_saved_after_kiln_started(app, printers) -> None:
    voron = printers()
    app({"voron": _at(voron), "gone": {"type": "octoprint", "host": ""}})
    answer = server.emergency_stop()
    assert voron.asked.count(STOP) == 1
    assert answer["success"] is False
    assert [row["printer_name"] for row in answer["not_confirmed_stopped"]] == ["gone"]
    assert SWITCH_IT_OFF in answer["not_confirmed_stopped"][0]["error"]


@pytest.mark.parametrize("stop", ["emergency_stop", "emergency_trip_input", "cancel_print"])
def test_stopping_one_printer_never_holds_back_the_next(stop, app, printers) -> None:
    one, two = printers(), printers()
    app({"one": _at(one), "two": _at(two)})
    assert [getattr(server, stop)(printer_name=name).get("success") for name in ("one", "two")] == [True, True]


def test_a_cancel_is_counted_for_the_machine_whatever_it_is_called(app, printers) -> None:
    app({"voron": _at(printers()), "ender": _at(printers())}, active="voron")
    server.register_configured_printers()
    server._get_registry().register("default", server._get_registry().get("voron"))
    counted = {server._for_printer("cancel_print", name) for name in ("voron", " Voron ", "the voron", "default", "", None)}
    assert counted == {"cancel_print@voron"}
    assert server._for_printer("cancel_print", "ender") == "cancel_print@ender"
    assert {server._for_printer("cancel_print", name) for name in ("nobody", "nobody-2")} == {"cancel_print"}


def test_a_stop_that_failed_can_be_asked_for_again_at_once(app, printers, monkeypatch) -> None:
    off = _closed_port()
    app({"voron": {"type": "moonraker", "host": f"http://127.0.0.1:{off}"}})
    assert server.emergency_stop(printer_name="voron")["success"] is False
    again = server.emergency_stop(printer_name="voron")
    assert "emergency_stop" in again, again


def test_the_terms_never_hold_back_a_stop_from_an_app(monkeypatch) -> None:
    monkeypatch.setattr("kiln.terms.is_current", lambda *_a, **_k: False)
    for tool in ("emergency_stop", "emergency_trip_input", "cancel_print", "pause_print"):
        assert server._terms_gate_blocks(tool) is False, tool
    assert server._terms_gate_blocks("start_print") is True


# ---------------------------------------------------------------------------
# A stop already made
# ---------------------------------------------------------------------------

def test_a_clock_set_back_does_not_pass_for_a_stop_just_made(app, printers, monkeypatch) -> None:
    voron = printers()
    app({"voron": _at(voron)})
    assert server.emergency_stop(printer_name="voron")["success"] is True
    before = time.time() - 3600
    monkeypatch.setattr(emergency.time, "time", lambda: before)
    answer = server.emergency_stop(printer_name="voron")
    assert voron.asked.count(STOP) == 2, answer
    assert answer["emergency_stop"]["actions_taken"] != ["already_stopped"]
