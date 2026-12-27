"""A latched firmware error must not be a dead end.

A firmware error that stays latched after a cancelled print must not block
every later print.

It clears the LATCH, never the cause: a printer that halted for a real fault
halts again on the next attempt.  ``duet.emergency_stop`` sends only ``M112``;
clearing is this separate, deliberate action.
"""

from __future__ import annotations

import importlib

import pytest

from kiln.printers.base import (
    PrinterAdapter,
    PrinterCapabilities,
    PrinterState,
    PrinterStatus,
    PrintResult,
    nothing_behind_state,
)

#: Every shipped backend, and whether it is expected to know its firmware's
#: acknowledgement.  The two that do not are declared, not forgotten.
_BACKENDS = [
    ("kiln.printers.bambu", "BambuAdapter", True),
    ("kiln.printers.moonraker", "MoonrakerAdapter", True),
    ("kiln.printers.octoprint", "OctoPrintAdapter", True),
    ("kiln.printers.duet", "DuetAdapter", True),
    ("kiln.printers.serial_adapter", "SerialPrinterAdapter", True),
    ("kiln.printers.creality", "CrealityAdapter", True),
    ("kiln.printers.prusalink", "PrusaLinkAdapter", False),
    ("kiln.printers.elegoo", "ElegooAdapter", False),
]


def _cls(module: str, name: str):
    return getattr(importlib.import_module(module), name)


def _tool(server):
    """The tool's callable, however the MCP decorator happens to wrap it."""
    fn = server.clear_printer_error
    return getattr(fn, "fn", getattr(fn, "callback", fn))


@pytest.mark.parametrize(("module", "name", "expected"), _BACKENDS)
def test_every_backend_declares_whether_it_can_clear(module, name, expected):
    """The roster is explicit, so a NEW backend cannot join by silence.

    Every backend states whether it implements ``clear_error``.
    """
    implements = "clear_error" in _cls(module, name).__dict__
    assert implements is expected, (
        f"{name} {'no longer implements' if expected else 'now implements'} "
        "clear_error — update this roster deliberately, and say why in "
        "scripts/adapter_conformance.yaml"
    )


def test_an_adapter_never_claims_more_than_it_implements():
    """An adapter that delegates its capabilities claims only what it does.

    Creality delegates ``capabilities`` to the Moonraker backend it holds;
    the claim and the implementation are pinned together here.
    """

    class _ClaimsButCannot(PrinterAdapter):
        # Filament handling is part of the adapter contract; these stubs
        # never move filament, so the hooks refuse.
        def _load_filament_impl(self, plan):
            raise NotImplementedError
        def _unload_filament_impl(self, plan):
            raise NotImplementedError
        def _purge_filament_impl(self, plan):
            raise NotImplementedError

        @property
        def name(self) -> str:
            return "liar"

        @property
        def capabilities(self) -> PrinterCapabilities:
            return PrinterCapabilities(can_clear_error=True)

        def get_state(self) -> PrinterState:
            return PrinterState(connected=True, state=PrinterStatus.ERROR)

        def get_job(self): ...
        def _start_print_impl(self, file_name, **kw): ...
        def list_files(self): return []
        def upload_file(self, file_path): ...
        def delete_file(self, file_name): return True
        def cancel_print(self): ...
        def pause_print(self): ...
        def _resume_print_impl(self): ...
        def emergency_stop(self): ...
        def send_gcode(self, command): return "ok"
        def set_tool_temp(self, celsius, tool=0): return True
        def set_bed_temp(self, celsius): return True

    adapter = _ClaimsButCannot()
    # It claims the capability but never overrode the method, so it falls back
    # to the base refusal — the shape the real audit above is guarding against.
    assert adapter.capabilities.can_clear_error is True
    assert "clear_error" not in type(adapter).__dict__
    assert adapter.clear_error().success is False


def test_the_default_refuses_rather_than_pretending():
    """An unteachable backend must say so, not report a hollow success."""

    class _Unteachable(PrinterAdapter):
        # Filament handling is part of the adapter contract; these stubs
        # never move filament, so the hooks refuse.
        def _load_filament_impl(self, plan):
            raise NotImplementedError
        def _unload_filament_impl(self, plan):
            raise NotImplementedError
        def _purge_filament_impl(self, plan):
            raise NotImplementedError

        @property
        def name(self) -> str:
            return "mystery-printer"

        @property
        def capabilities(self) -> PrinterCapabilities:
            return PrinterCapabilities()

        def get_state(self): ...
        def get_job(self): ...
        def _start_print_impl(self, file_name, **kw): ...
        def list_files(self): return []
        def upload_file(self, file_path): ...
        def delete_file(self, file_name): return True
        def cancel_print(self): ...
        def pause_print(self): ...
        def _resume_print_impl(self): ...
        def emergency_stop(self): ...
        def send_gcode(self, command): return "ok"
        def set_tool_temp(self, celsius, tool=0): return True
        def set_bed_temp(self, celsius): return True

    result = _Unteachable().clear_error()

    assert result.success is False
    assert isinstance(result, PrintResult)
    # It names the machine and the way out, because the user still has to get
    # the printer going and Kiln has just admitted it cannot help.
    assert "mystery-printer" in result.message
    assert "turn the printer off and on" in result.message.lower()
    assert _Unteachable().capabilities.can_clear_error is False


def test_bambu_sends_bambustudios_own_payload(monkeypatch):
    """Field for field and type for type, from BambuStudio's source.

    ``MachineObject::command_clean_print_error(std::string subtask_id,
    int print_error)`` sets a string sequence_id, a string subtask_id and an
    INTEGER print_error.  An acknowledgement names the error it clears, so
    this pins all three fields, print_error included.
    """
    from kiln.printers.bambu import BambuAdapter

    monkeypatch.setattr(BambuAdapter, "_ensure_mqtt", lambda self: None)
    sent: list[dict] = []
    monkeypatch.setattr(
        BambuAdapter, "_publish_command", lambda self, payload, **kw: sent.append(payload)
    )
    adapter = BambuAdapter(
        host="192.0.2.20", access_code="00000000", serial="00M09A000000000",
    )
    adapter._last_status.update({"subtask_id": "12345", "print_error": 50348044})

    result = adapter.clear_error()

    assert result.success is True
    payload = sent[0]["print"]
    assert payload["command"] == "clean_print_error"
    assert payload["subtask_id"] == "12345"
    # The integer, not a string of it — the type is part of the contract.
    assert payload["print_error"] == 50348044
    assert isinstance(payload["print_error"], int)
    assert isinstance(payload["sequence_id"], str)


def test_bambu_falls_back_to_a_local_jobs_id(monkeypatch):
    """Once the cache no longer names a job, "0" is what Bambu itself uses."""
    from kiln.printers.bambu import BambuAdapter

    monkeypatch.setattr(BambuAdapter, "_ensure_mqtt", lambda self: None)
    sent: list[dict] = []
    monkeypatch.setattr(
        BambuAdapter, "_publish_command", lambda self, payload, **kw: sent.append(payload)
    )
    adapter = BambuAdapter(
        host="192.0.2.20", access_code="00000000", serial="00M09A000000000",
    )

    adapter.clear_error()

    assert sent[0]["print"]["subtask_id"] == "0"
    assert sent[0]["print"]["print_error"] == 0


def test_the_tool_refuses_mid_print(monkeypatch):
    """A live print is not an error to be cleared.

    Some acknowledgements reset the board, which would end a running print
    far less gracefully than ``cancel_print`` does.
    """
    from unittest.mock import MagicMock

    from kiln import server

    adapter = MagicMock()
    adapter.get_state.return_value = PrinterState(
        connected=True, state=PrinterStatus.PRINTING,
    )
    monkeypatch.setattr(server, "_get_adapter", lambda: adapter)

    result = _tool(server)()

    assert result["success"] is False
    assert result["error"]["code"] == "PRINTER_BUSY"
    adapter.clear_error.assert_not_called()


def _asked(monkeypatch, *states):
    """The tool's answer at a printer that reads as *states*, one look after another, and the printer."""
    from unittest.mock import MagicMock

    from kiln import server

    adapter = MagicMock()
    adapter.name = "stand-in"
    adapter.capabilities = PrinterCapabilities(can_clear_error=True)
    adapter.get_state.side_effect = list(states)
    adapter.clear_error.return_value = PrintResult(success=True, message="sent")
    monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
    return _tool(server)(), adapter


@pytest.mark.parametrize("state", [
    PrinterState(connected=False, state=PrinterStatus.OFFLINE),
    PrinterState(connected=True, state=PrinterStatus.UNKNOWN),
    PrinterState(connected=True, state=PrinterStatus.STALE, state_age_seconds=400.0),
], ids=["no_answer", "does_not_say", "old_answer"])
def test_a_printer_that_does_not_say_what_it_is_doing_is_sent_nothing(monkeypatch, state):
    """It may be printing, and an acknowledgement that restarts the board ends that print."""
    result, adapter = _asked(monkeypatch, state)

    assert result["success"] is False
    assert result["error"]["message"]
    adapter.clear_error.assert_not_called()


def test_a_program_that_has_lost_its_printer_is_still_sent_the_clear(monkeypatch):
    """No print is on a printer its own program cannot reach, and the clear is how that one comes back."""
    lost = nothing_behind_state("The printer's own program has no printer behind it.")
    result, adapter = _asked(monkeypatch, lost, lost)

    assert result["success"] is True
    adapter.clear_error.assert_called_once_with()
    assert result["cleared"] is None, "a printer that is not back yet has not said its error is gone"


def test_the_tool_reports_the_state_it_read_back(monkeypatch):
    """Not the state it hoped for.

    Firmware takes a moment, and a tool that echoed its own request would let
    a caller believe a printer recovered when it had not.
    """
    from unittest.mock import MagicMock

    from kiln import server

    adapter = MagicMock()
    adapter.name = "bambu"
    adapter.capabilities = PrinterCapabilities(can_clear_error=True)
    adapter.get_state.side_effect = [
        PrinterState(connected=True, state=PrinterStatus.ERROR),   # before
        PrinterState(connected=True, state=PrinterStatus.ERROR),   # still stuck
    ]
    adapter.clear_error.return_value = PrintResult(success=True, message="sent")
    monkeypatch.setattr(server, "_get_adapter", lambda: adapter)

    result = _tool(server)()

    # The send succeeded; the printer did not recover. Both are reported.
    assert result["success"] is True
    assert result["cleared"] is False
    assert result["printer_state"] == "error"


def test_the_tool_declines_for_a_backend_that_cannot(monkeypatch):
    """And says where to go instead, rather than failing silently."""
    from unittest.mock import MagicMock

    from kiln import server

    adapter = MagicMock()
    adapter.name = "prusalink"
    adapter.capabilities = PrinterCapabilities(can_clear_error=False)
    adapter.get_state.return_value = PrinterState(
        connected=True, state=PrinterStatus.ERROR,
    )
    monkeypatch.setattr(server, "_get_adapter", lambda: adapter)

    result = _tool(server)()

    assert result["success"] is False
    assert result["error"]["code"] == "NOT_SUPPORTED"
    assert "power-" in result["error"]["message"]
    adapter.clear_error.assert_not_called()


def _stand_in(*readings: PrinterState):
    """A Bambu stand-in that can clear, reading back *readings* in turn."""
    from unittest.mock import MagicMock

    from kiln.printers.bambu import BambuAdapter

    adapter = MagicMock(spec=BambuAdapter)
    adapter.name = "bambu"
    adapter.capabilities = PrinterCapabilities(can_clear_error=True)
    adapter.get_state.side_effect = list(readings)
    adapter.clear_error.return_value = PrintResult(success=True, message="sent")
    return adapter


def _stale_idle() -> PrinterState:
    """A reading 5 h 42 min old, last known idle."""
    return PrinterState(
        connected=True, state=PrinterStatus.IDLE,
        state_age_seconds=20535.0, state_stale_after_seconds=60.0,
    )


def test_nothing_is_sent_on_a_reading_too_old_to_vouch_for(monkeypatch):
    """A stale reading shows neither a fault nor a clear bed."""
    from kiln import server

    adapter = _stand_in(_stale_idle())
    monkeypatch.setattr(server, "_get_adapter", lambda: adapter)

    result = _tool(server)()

    assert result["success"] is False
    said = result["error"]["message"]
    assert "cannot tell" in said and "about 5 hours 42 minutes" in said
    assert said.count("power-cycl") == 2  # the screen check and the "do not"
    adapter.clear_error.assert_not_called()


def test_a_current_idle_reading_has_nothing_to_clear(monkeypatch):
    from kiln import server

    adapter = _stand_in(PrinterState(connected=True, state=PrinterStatus.IDLE))
    monkeypatch.setattr(server, "_get_adapter", lambda: adapter)

    result = _tool(server)()

    assert result["success"] is False
    assert result["error"]["code"] == "NOTHING_TO_CLEAR"
    assert "no error" in result["error"]["message"]
    adapter.clear_error.assert_not_called()


def test_a_stale_read_back_does_not_say_cleared(monkeypatch):
    """The send happened; whether it took is not known from an old reading."""
    from kiln import server

    adapter = _stand_in(PrinterState(connected=True, state=PrinterStatus.ERROR), _stale_idle())
    monkeypatch.setattr(server, "_get_adapter", lambda: adapter)

    result = _tool(server)()

    assert result["success"] is True
    assert result["printer_state"] == "stale"
    assert result["cleared"] is None


@pytest.mark.parametrize("before", [PrinterStatus.ERROR, PrinterStatus.OFFLINE], ids=["klipper_shutdown", "answers_that_it_is_off"])
def test_a_printer_that_has_stopped_itself_still_gets_the_clear(monkeypatch, before):
    """The clear is the way out of a shutdown, and one that answers that it is off has no print on it."""
    from kiln import server

    adapter = _stand_in(
        PrinterState(connected=True, state=before),
        PrinterState(connected=True, state=PrinterStatus.IDLE),
    )
    monkeypatch.setattr(server, "_get_adapter", lambda: adapter)

    result = _tool(server)()

    assert result["success"] is True
    adapter.clear_error.assert_called_once()
