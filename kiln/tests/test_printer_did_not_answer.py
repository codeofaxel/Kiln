"""A printer that is set up and does not let Kiln talk to it is said as that.

Every printer door answers a caught printer failure through one helper
(``server._printer_failure`` over :mod:`kiln.printer_reach`).  The reply names
the printer, says why as far as Kiln can tell, what to do next and what still
works, in plain words, and carries ``error.code`` and ``cause`` so no reader
has to read the sentence.  A person with no printer set up at all is the only
one told that no printer is set up.

Pinned here:

* each door that answers about a printer by name,
  driven with a printer that does not answer, one that turns down Kiln's
  access code, and one set up without its key;
* a failure that is not about reaching the printer keeps the door's own words;
* the doors are found by reading the code: every ``except`` that catches a
  printer failure in the server or a plugin answers through the helper, so a
  new door cannot word the case its own way.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest
import requests

import kiln
import kiln.server as srv
from kiln import printer_reach
from kiln.plain_words import technical_words
from kiln.printers import engagement
from kiln.printers.base import (
    CAUSE_POWERED_OFF,
    CAUSE_WRONG_ACCESS_CODE,
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UnsupportedCommand,
    UploadResult,
)
from kiln.registry import PrinterRegistry

_PACKAGE = Path(kiln.__file__).resolve().parent
_NAME = "Workshop A1"


def _no_answer() -> PrinterError:
    """What an HTTP adapter raises when nothing answers at the printer's address."""
    return PrinterError(
        "Kiln couldn't reach OctoPrint at http://192.0.2.5.",
        cause=requests.exceptions.ConnectionError("connection refused"),
        detail="try 3 of 3",
    )


def _refused() -> PrinterError:
    """What the OctoPrint adapter raises for a key the printer turns down."""
    return PrinterError(
        "OctoPrint refused the API key: it is missing, wrong, or its user lacks permission for this.",
        detail="HTTP 403 on GET /api/printer: Forbidden",
    )


class _Printer(PrinterAdapter):
    """A printer whose every read and command raises *failure* when one is set."""

    def __init__(self, backend: str = "octoprint") -> None:
        self.backend = backend
        self.failure: BaseException | None = None
        self._capabilities = PrinterCapabilities(can_upload=True, can_set_temp=True, can_send_gcode=True)

    def _fail(self) -> None:
        if self.failure is not None:
            raise self.failure

    @property
    def name(self) -> str:
        return self.backend

    @property
    def capabilities(self) -> PrinterCapabilities:
        return self._capabilities

    def get_state(self) -> PrinterState:
        self._fail()
        return PrinterState(connected=True, state=PrinterStatus.IDLE, tool_temp_actual=22.0, bed_temp_actual=22.0)

    def get_job(self) -> JobProgress:
        self._fail()
        return JobProgress()

    def list_files(self) -> list:
        self._fail()
        return []

    def upload_file(self, file_path: str) -> UploadResult:
        self._fail()
        return UploadResult(success=True, file_name=Path(file_path).name, message="Uploaded.")

    def set_tool_temp(self, target: float) -> bool:
        self._fail()
        return True

    def set_bed_temp(self, target: float) -> bool:
        self._fail()
        return True

    def send_gcode(self, commands: list[str]) -> bool:
        self._fail()
        return True

    def _start_print_impl(self, file_name, **kwargs) -> PrintResult:
        self._fail()
        return PrintResult(success=True, message="Started.")

    def cancel_print(self) -> PrintResult:
        return PrintResult(success=True, message="Cancelled.")

    def pause_print(self) -> PrintResult:
        return PrintResult(success=True, message="Paused.")

    def _resume_print_impl(self) -> PrintResult:
        return PrintResult(success=True, message="Resumed.")

    def emergency_stop(self) -> PrintResult:
        return PrintResult(success=True, message="Stopped.")


_Printer.__abstractmethods__ = frozenset()


@pytest.fixture
def printer(monkeypatch, tmp_path):
    """One printer, set up as the active one under :data:`_NAME`."""
    home = tmp_path / "home"
    (home / ".kiln").mkdir(parents=True, exist_ok=True)
    (home / ".kiln" / "config.yaml").write_text(
        f"active_printer: {_NAME}\nprinters:\n  {_NAME}:\n    type: octoprint\n    host: http://192.0.2.5\n"
    )
    monkeypatch.setenv("HOME", str(home))
    # The resolver fixes its config path when it is first imported.
    monkeypatch.setattr("kiln.printer_model_resolver._CONFIG_PATH", home / ".kiln" / "config.yaml")
    machine = _Printer()
    registry = PrinterRegistry()
    registry.register(_NAME, machine)
    monkeypatch.setattr("kiln.registry.get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_adapter", machine)
    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: True)
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setattr(srv, "_tool_limiter", srv._ToolRateLimiter())
    # Nothing on this machine holds the printer's connections.
    monkeypatch.setattr(srv, "_unreachable_evidence", lambda printer_name=None: {})
    return machine


def _tool(fn):
    return getattr(fn, "fn", fn)


def _gcode(tmp_path: Path) -> Path:
    path = tmp_path / "gasket.gcode"
    path.write_text("G28\nG1 X10 Y10 F3000\nM104 S0\n")
    return path


#: The doors that answer about a printer by name, each with
#: how to call it.  A door that takes no printer name reads the active one.
def _doors(tmp_path: Path) -> dict[str, Any]:
    gcode = _gcode(tmp_path)

    def _confirm():
        srv._pending_uploads["tok"] = (str(gcode), _NAME, _NAME)
        return _tool(srv.upload_file_confirm)(token="tok")

    return {
        "printer_files": lambda: _tool(srv.printer_files)(),
        "upload_file": lambda: _tool(srv.upload_file)(file_path=str(gcode), printer_name=_NAME),
        "upload_file_confirm": _confirm,
        "set_temperature": lambda: _tool(srv.set_temperature)(tool_temp=200, printer_name=_NAME),
        "preflight_check": lambda: _tool(srv.preflight_check)(printer_name=_NAME),
        "start_print": lambda: _tool(srv.start_print)(file_name="gasket.gcode", printer_name=_NAME),
    }


def _assert_plain(message: str) -> None:
    assert "KILN_PRINTER_HOST" not in message and "KILN_PRINTER" not in message, message
    assert technical_words(message) == [], (technical_words(message), message)


class TestAPrinterThatDidNotAnswer:
    @pytest.mark.parametrize(
        "door",
        ["printer_files", "upload_file", "upload_file_confirm", "set_temperature", "preflight_check", "start_print"],
    )
    def test_every_door_names_the_printer_and_the_case(self, printer, tmp_path, door):
        printer.failure = _no_answer()
        answer = _doors(tmp_path)[door]()
        assert answer["success"] is False, answer
        error = answer["error"]
        assert error["code"] == "PRINTER_DID_NOT_ANSWER", (door, error)
        assert answer["cause"] == CAUSE_POWERED_OFF
        assert answer["printer_name"] == _NAME
        assert error["retryable"] is True
        message = error["message"]
        assert f"{_NAME} didn't answer" in message, message
        assert "switched off or off this network" in message
        assert f"Everything in Kiln that doesn't need {_NAME} still works." in message
        _assert_plain(message)
        # The adapter's own words go to an agent, not the person.
        assert "192.0.2.5" in error["detail"] and "192.0.2.5" not in message

    def test_the_status_read_of_a_silent_printer_is_still_a_reading(self, printer):
        printer.failure = _no_answer()
        answer = _tool(srv.printer_status)(printer_name=_NAME)
        assert answer["success"] is True
        assert answer["printer"]["state"] == "offline"
        assert answer["printer"]["cause"] == CAUSE_POWERED_OFF

    def test_a_printer_that_names_the_case_itself_is_read_by_its_code(self, printer):
        printer.failure = PrinterError(
            "Couldn't reach the printer at 192.0.2.5 — no response within 10s.", code="PRINTER_DID_NOT_ANSWER"
        )
        answer = _tool(srv.set_temperature)(tool_temp=200, printer_name=_NAME)
        assert answer["error"]["code"] == "PRINTER_DID_NOT_ANSWER"
        _assert_plain(answer["error"]["message"])

    def test_a_line_the_door_always_says_comes_right_after_what_happened(self, printer):
        try:
            raise _no_answer()
        except PrinterError as exc:
            answer = srv._printer_failure(
                exc,
                "run the emergency stop",
                printer_name=_NAME,
                always="If the printer is still moving or heating, switch it off at its power switch.",
            )
        message = answer["error"]["message"]
        assert answer["error"]["code"] == "PRINTER_DID_NOT_ANSWER"
        assert message.startswith(
            f"Kiln couldn't run the emergency stop: {_NAME} didn't answer. If the printer is still moving or "
            "heating, switch it off at its power switch. Nothing answered"
        ), message

    def test_a_door_that_words_it_under_a_generic_code_still_carries_the_case(self, printer):
        try:
            raise _no_answer()
        except PrinterError:
            answer = srv._error_dict("Kiln couldn't add the spool: it didn't answer.", code="INTERNAL_ERROR")
        assert answer["error"]["code"] == "PRINTER_DID_NOT_ANSWER"
        assert answer["cause"] == CAUSE_POWERED_OFF
        assert answer["error"]["retryable"] is True


class TestAPrinterThatTurnedDownTheAccessCode:
    def test_the_status_read_says_which_key_and_where_to_find_it(self, printer):
        printer.failure = _refused()
        answer = _tool(srv.printer_status)(printer_name=_NAME)
        assert answer["success"] is False
        error = answer["error"]
        assert error["code"] == "PRINTER_REFUSED_ACCESS"
        assert answer["cause"] == CAUSE_WRONG_ACCESS_CODE
        assert answer["printer_name"] == _NAME
        assert error["retryable"] is False
        message = error["message"]
        assert f"{_NAME} turned down the OctoPrint API key Kiln has for it." in message
        assert "Application Keys" in message
        _assert_plain(message)
        assert "agent_hint" in answer

    def test_a_bambu_printer_is_told_its_own_code(self, printer, tmp_path):
        printer.backend = "bambu"
        printer.failure = PrinterError(
            "The printer at 192.0.2.7 answered and refused Kiln's access code (Not authorized)."
        )
        answer = _tool(srv.set_temperature)(tool_temp=200, printer_name=_NAME)
        assert answer["error"]["code"] == "PRINTER_REFUSED_ACCESS"
        assert "LAN access code" in answer["error"]["message"]
        assert "LAN Only page" in answer["error"]["message"]
        _assert_plain(answer["error"]["message"])

    @pytest.mark.parametrize(
        "door",
        ["printer_files", "upload_file", "upload_file_confirm", "set_temperature", "preflight_check", "start_print"],
    )
    def test_every_door_carries_the_code(self, printer, tmp_path, door):
        printer.failure = _refused()
        answer = _doors(tmp_path)[door]()
        assert answer["error"]["code"] == "PRINTER_REFUSED_ACCESS", (door, answer["error"])
        _assert_plain(answer["error"]["message"])


class TestAPrinterThatReportsItselfUnreachable:
    """A printer read that comes back saying the printer is unreachable,
    rather than raising, is said at a start door the way every printer door
    says it: the case and the next step, never a list of checks whose fixes
    assume a printer that answers, and never the check bypass."""

    @pytest.mark.parametrize("cause, code", [
        (CAUSE_POWERED_OFF, "PRINTER_DID_NOT_ANSWER"),
        (CAUSE_WRONG_ACCESS_CODE, "PRINTER_REFUSED_ACCESS"),
    ])
    def test_a_start_says_the_case_and_the_next_step(self, printer, monkeypatch, cause, code):
        offline = PrinterState(connected=False, state=PrinterStatus.OFFLINE, cause=cause)
        monkeypatch.setattr(printer, "get_state", lambda: offline)
        answer = _tool(srv.start_print)(file_name="gasket.gcode", printer_name=_NAME)
        assert answer["success"] is False
        assert answer["error"]["code"] == code, answer["error"]
        message = answer["error"]["message"]
        assert message.startswith(f"Kiln couldn't start the print: {_NAME} "), message
        assert "KILN_SKIP_PREFLIGHT" not in message and "()" not in message, message
        assert "Failed checks" not in message, message
        _assert_plain(message)


class TestAPrinterSetUpWithoutItsKey:
    def test_the_setting_is_named_in_words_and_the_variable_only_in_detail(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setattr(srv, "_adapter", None)
        monkeypatch.setattr(srv, "_PRINTER_HOST", "http://192.0.2.5")
        monkeypatch.setattr(srv, "_PRINTER_API_KEY", "")
        monkeypatch.setattr(srv, "_PRINTER_TYPE", "octoprint")
        monkeypatch.setattr(srv, "_runtime_config_resolved", True)
        answer = _tool(srv.printer_status)()
        error = answer["error"]
        assert error["code"] == "PRINTER_SETUP_INCOMPLETE"
        assert answer["cause"] == printer_reach.CAUSE_SETUP_INCOMPLETE
        assert "without its OctoPrint API key" in error["message"]
        _assert_plain(error["message"])
        assert "KILN_PRINTER_API_KEY" in error["detail"]


class TestNoPrinterAtAll:
    def test_only_a_person_with_no_printer_is_told_to_set_one_up(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setattr(srv, "_adapter", None)
        monkeypatch.setattr(srv, "_PRINTER_HOST", "")
        monkeypatch.setattr(srv, "_runtime_config_resolved", True)
        monkeypatch.setattr(srv, "_get_registry", lambda: PrinterRegistry())
        for door in (srv.printer_status, srv.printer_files):
            answer = _tool(door)()
            assert answer["error"]["code"] == "NO_PRINTER_CONFIGURED", answer
            assert answer["error"]["message"] == srv.NO_PRINTER_MESSAGE


class TestAnyOtherFailureKeepsTheDoorsWords:
    def test_a_command_the_firmware_does_not_know(self, printer):
        printer.failure = UnsupportedCommand("M104")
        answer = _tool(srv.set_temperature)(tool_temp=200, printer_name=_NAME)
        assert answer["error"]["code"] == "ERROR"
        assert answer["error"]["message"] == (
            "Kiln couldn't set the temperature: The printer's firmware does not know the command 'M104'."
        )
        assert "cause" not in answer


# ---------------------------------------------------------------------------
# The doors, found by reading the code.
# ---------------------------------------------------------------------------

#: A printer-failure handler that answers without the helper, and why.
_OWN_WORDS = {
    ("server.py", "printer_snapshot"): (
        "a camera that gave no picture says so in its own words; a printer that did not answer goes through "
        "the helper first"
    ),
}


def _catches_printer_error(handler: ast.ExceptHandler) -> bool:
    if handler.type is None:
        return False
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return any(ast.unparse(kind).rsplit(".", 1)[-1] == "PrinterError" for kind in kinds)


def _called(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        func = node.func
        return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
    return ""


def _handlers(path: Path) -> list[tuple[str, ast.ExceptHandler]]:
    """Every printer-failure handler in *path*, with the function it is in."""
    found = []
    for fn in ast.walk(ast.parse(path.read_text())):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.ExceptHandler) and _catches_printer_error(node):
                found.append((fn.name, node))
    return found


def worded_by_hand(path: Path, label: str) -> list[str]:
    """Each printer-failure handler in *path* that answers with an error
    reply built without the helper."""
    findings = []
    for fn_name, handler in _handlers(path):
        if (label, fn_name) in _OWN_WORDS:
            continue
        for node in ast.walk(handler):
            if isinstance(node, ast.Return) and _called(node.value) == "_error_dict":
                findings.append(f"{label}::{fn_name}:{node.lineno}")
    return findings


def _door_files() -> list[tuple[Path, str]]:
    files = [(_PACKAGE / "server.py", "server.py")]
    files += [(p, f"plugins/{p.name}") for p in sorted((_PACKAGE / "plugins").glob("*.py"))]
    return files


class TestEveryDoorGoesThroughTheHelper:
    def test_no_printer_failure_is_worded_by_hand(self):
        findings = [f for path, label in _door_files() for f in worded_by_hand(path, label)]
        assert findings == [], "answer these through _printer_failure: " + ", ".join(findings)

    def test_the_doors_that_named_a_variable_use_it(self):
        by_function = {
            fn_name
            for fn_name, handler in _handlers(_PACKAGE / "server.py")
            if any(_called(n) == "_printer_failure" for n in ast.walk(handler))
        }
        for door in ("printer_status", "printer_files", "upload_file", "upload_file_confirm", "set_temperature",
                     "preflight_check"):
            assert door in by_function, door

    def test_every_exemption_is_still_a_door(self):
        for (label, fn_name), _why in _OWN_WORDS.items():
            path = _PACKAGE / label
            assert any(name == fn_name for name, _h in _handlers(path)), (label, fn_name)

    def test_a_door_that_words_it_by_hand_is_found(self, tmp_path):
        door = tmp_path / "door.py"
        door.write_text(
            "def read_it():\n"
            "    try:\n"
            "        adapter.get_state()\n"
            "    except (PrinterError, RuntimeError) as exc:\n"
            "        return _error_dict(f\"Kiln couldn't read it: {exc}. Check the printer.\")\n"
        )
        assert worded_by_hand(door, "door.py") == ["door.py::read_it:5"]
