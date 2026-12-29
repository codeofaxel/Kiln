"""Tests for kiln.server -- MCP tool functions with mocked adapter.

All tests patch ``kiln.server._get_adapter`` (or the module-level globals)
so that no real HTTP requests are made and no real OctoPrint instance is
needed.

Covers:
- printer_status() returns structured response
- printer_files() returns file list
- upload_file() success and file not found
- start_print(), cancel_print(), pause_print(), resume_print()
- set_temperature() with tool, bed, both, neither (error)
- preflight_check() all-pass and various failure scenarios
- send_gcode() success, empty commands, and non-supported adapter
- _get_adapter() missing env vars raises RuntimeError
- _get_adapter() unsupported printer type raises RuntimeError
import json
- _get_adapter() creates correct adapter for octoprint and moonraker
- _validate_local_file() with valid, invalid extension, missing, and empty files
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import struct
import sys
import tempfile
import zipfile
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from kiln import quoted_text
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import (
    PrinterError,
    PrinterFile,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
)
from kiln.printers.moonraker import MoonrakerAdapter
from kiln.printers.octoprint import OctoPrintAdapter
from kiln.server import (
    _drain_restart_stdin,
    _error_dict,
    _format_duration,
    _generate_print_comment,
    _tool_limiter,
    _validate_local_file,
    cfs_status,
    check_orientation,
    get_bed_mesh,
    get_filament_status,
    get_speed_profile,
    get_tool_position,
    monitor_print,
    multi_copy_print,
    preflight_check,
    printer_files,
    printer_status,
    reslice_with_overrides,
    rotate_model,
    send_gcode,
    set_temperature,
    wrap_gcode_as_3mf,
)
from kiln.server import (
    cancel_print as server_cancel_print,
)
from kiln.server import (
    clear_emergency_stop as server_clear_emergency_stop,
)
from kiln.server import (
    delete_file as server_delete_file,
)
from kiln.server import (
    emergency_status as server_emergency_status,
)
from kiln.server import (
    emergency_stop as server_emergency_stop,
)
from kiln.server import (
    emergency_trip_input as server_emergency_trip_input,
)
from kiln.server import (
    pause_print as server_pause_print,
)
from kiln.server import (
    resume_print as server_resume_print,
)
from kiln.server import (
    start_print as server_start_print,
)
from kiln.server import (
    upload_file as server_upload_file,
)


@pytest.fixture(autouse=True)
def _disable_rate_limiter(monkeypatch):
    """Disable rate limiting in tests to prevent timing-dependent failures."""
    monkeypatch.setattr(_tool_limiter, "check", lambda *a, **kw: None)


@pytest.fixture(autouse=True)
def _reset_emergency_state(monkeypatch):
    """Keep server tests isolated from any local persisted E-stop state."""
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    import kiln.emergency as _emergency_mod

    _emergency_mod._coordinator = None
    yield
    _emergency_mod._coordinator = None



# ---------------------------------------------------------------------------
# _error_dict helper
# ---------------------------------------------------------------------------

class TestErrorDict:
    """Tests for the _error_dict helper function."""

    def test_default_code(self):
        d = _error_dict("something broke")
        assert d["success"] is False
        assert d["error"]["code"] == "ERROR"
        assert d["error"]["message"] == "something broke"

    def test_custom_code(self):
        d = _error_dict("not found", code="FILE_NOT_FOUND")
        assert d["error"]["code"] == "FILE_NOT_FOUND"

    def test_retryable_inferred_true_for_generic_error(self):
        d = _error_dict("timeout")
        assert d["error"]["retryable"] is True

    def test_retryable_inferred_true_for_internal_error(self):
        d = _error_dict("oops", code="INTERNAL_ERROR")
        assert d["error"]["retryable"] is True

    def test_retryable_inferred_false_for_not_found(self):
        d = _error_dict("missing", code="NOT_FOUND")
        assert d["error"]["retryable"] is False

    def test_retryable_inferred_false_for_auth(self):
        d = _error_dict("denied", code="AUTH_ERROR")
        assert d["error"]["retryable"] is False

    def test_retryable_inferred_false_for_unsupported(self):
        d = _error_dict("nope", code="UNSUPPORTED")
        assert d["error"]["retryable"] is False

    def test_retryable_explicit_override(self):
        d = _error_dict("network flake", code="NOT_FOUND", retryable=True)
        assert d["error"]["retryable"] is True


class TestRestartServerStdio:
    """Coverage for restart_server stdio handoff helpers."""

    def test_drain_restart_stdin_drains_available_pipe_bytes(self, monkeypatch):
        read_fd, write_fd = os.pipe()
        stdin_file = os.fdopen(read_fd, "rb", buffering=0)
        try:
            os.set_blocking(read_fd, True)
            queued_frame = b'{"jsonrpc":"2.0","id":99}\n'
            os.write(write_fd, queued_frame)
            monkeypatch.setattr(sys, "stdin", stdin_file)

            drained = _drain_restart_stdin()

            assert drained == len(queued_frame)
            assert os.get_blocking(read_fd) is True
        finally:
            stdin_file.close()
            os.close(write_fd)

    def test_drain_restart_stdin_handles_unreadable_stdin(self, monkeypatch):
        class BrokenStdin:
            def fileno(self):
                raise ValueError("closed")

        monkeypatch.setattr(sys, "stdin", BrokenStdin())

        assert _drain_restart_stdin() == 0


# ---------------------------------------------------------------------------
# printer_status()
# ---------------------------------------------------------------------------

class TestPrinterStatus:
    """Tests for the printer_status MCP tool."""

    @patch("kiln.server._get_adapter")
    def test_success(self, mock_get_adapter, mock_printer_state_idle, mock_job_progress, mock_capabilities):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_idle
        adapter.get_job.return_value = mock_job_progress
        type(adapter).capabilities = PropertyMock(return_value=mock_capabilities)
        mock_get_adapter.return_value = adapter

        result = printer_status()
        assert result["success"] is True
        assert result["printer"]["state"] == "idle"
        assert result["printer"]["connected"] is True
        assert result["job"]["file_name"] == "benchy.gcode"
        assert "capabilities" in result

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        # An unreachable printer is a STATE the caller can render, not a tool
        # failure: structured offline, with the adapter's words preserved.
        # (Auth refusals and missing config remain typed errors — pinned in
        # test_lite_status_contract.py.)
        mock_get_adapter.side_effect = PrinterError("connection lost")
        result = printer_status()
        assert result["success"] is True
        assert result["printer"]["connected"] is False
        assert result["printer"]["state"] == "offline"
        assert "connection lost" in result["offline_reason"]

    @patch("kiln.server._get_adapter")
    def test_runtime_error(self, mock_get_adapter):
        mock_get_adapter.side_effect = RuntimeError("env not set")
        result = printer_status()
        assert result["success"] is False
        assert "env not set" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_unexpected_error(self, mock_get_adapter):
        mock_get_adapter.side_effect = ValueError("weird")
        result = printer_status()
        assert result["success"] is False
        assert result["error"]["code"] == "INTERNAL_ERROR"

    def test_unnamed_call_resolves_registry_default(
        self, monkeypatch, mock_printer_state_idle, mock_job_progress, mock_capabilities
    ):
        """Registry holds 'default', env unset → printer_status() with no
        printer_name resolves it instead of demanding KILN_PRINTER_HOST."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "")

        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_idle
        adapter.get_job.return_value = mock_job_progress
        type(adapter).capabilities = PropertyMock(return_value=mock_capabilities)

        fresh_registry = PrinterRegistry()
        fresh_registry.register("default", adapter)
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = printer_status()
        assert result["success"] is True
        assert result["printer"]["state"] == "idle"


# ---------------------------------------------------------------------------
# printer_files()
# ---------------------------------------------------------------------------

class TestPrinterFiles:
    """Tests for the printer_files MCP tool."""

    @patch("kiln.server._get_adapter")
    def test_success(self, mock_get_adapter, mock_file_list):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.list_files.return_value = mock_file_list
        mock_get_adapter.return_value = adapter

        result = printer_files()
        assert result["success"] is True
        assert result["count"] == 2
        assert len(result["files"]) == 2
        assert result["files"][0]["name"] == "benchy.gcode"

    @patch("kiln.server._get_adapter")
    def test_empty_list(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.list_files.return_value = []
        mock_get_adapter.return_value = adapter

        result = printer_files()
        assert result["success"] is True
        assert result["count"] == 0
        assert result["files"] == []

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.list_files.side_effect = PrinterError("timeout")
        mock_get_adapter.return_value = adapter

        result = printer_files()
        assert result["success"] is False


# ---------------------------------------------------------------------------
# upload_file()
# ---------------------------------------------------------------------------

class TestUploadFile:
    """Tests for the upload_file MCP tool."""

    @patch("kiln.server.os.path.getsize", return_value=1024)
    @patch("kiln.server.os.path.isfile", return_value=True)
    @patch("kiln.server._get_adapter")
    def test_success(self, mock_get_adapter, mock_isfile, mock_getsize):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.upload_file.return_value = UploadResult(
            success=True, file_name="test.gcode", message="Uploaded test.gcode"
        )
        mock_get_adapter.return_value = adapter

        result = server_upload_file("/some/path/test.gcode")
        assert result["success"] is True
        assert result["file_name"] == "test.gcode"

    @patch("kiln.server._get_adapter")
    def test_file_not_found(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.upload_file.side_effect = FileNotFoundError("not found: /bad/path")
        mock_get_adapter.return_value = adapter

        result = server_upload_file("/bad/path")
        assert result["success"] is False
        assert result["error"]["code"] == "FILE_NOT_FOUND"

    @patch("kiln.server.os.path.getsize", return_value=1024)
    @patch("kiln.server.os.path.isfile", return_value=True)
    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter, mock_isfile, mock_getsize):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.upload_file.side_effect = PrinterError("upload failed")
        mock_get_adapter.return_value = adapter

        result = server_upload_file("/some/file.gcode")
        assert result["success"] is False
        assert "upload failed" in result["error"]["message"]


# ---------------------------------------------------------------------------
# delete_file()
# ---------------------------------------------------------------------------

class TestDeleteFile:
    """Tests for the delete_file MCP tool."""

    @patch("kiln.server._get_adapter")
    def test_success(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.delete_file.return_value = True
        mock_get_adapter.return_value = adapter

        result = server_delete_file("benchy.gcode")
        assert result["success"] is True
        assert "Deleted" in result["message"]
        adapter.delete_file.assert_called_once_with("benchy.gcode")

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.delete_file.side_effect = PrinterError("file not found")
        mock_get_adapter.return_value = adapter

        result = server_delete_file("missing.gcode")
        assert result["success"] is False

    @patch("kiln.server._get_adapter")
    def test_runtime_error(self, mock_get_adapter):
        mock_get_adapter.side_effect = RuntimeError("no adapter")
        result = server_delete_file("test.gcode")
        assert result["success"] is False


# ---------------------------------------------------------------------------
# start_print()
# ---------------------------------------------------------------------------

class TestStartPrint:
    """Tests for the start_print MCP tool."""

    @patch.dict("os.environ", {"KILN_SKIP_PREVIEW_GATE": "1"})
    @patch("kiln.server._get_adapter")
    def test_success(self, mock_get_adapter):
        # KILN_SKIP_PREVIEW_GATE=1 bypasses the preview-token gate;
        # production paths go through issue_preview_token() + preview_token=.
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.start_print.return_value = PrintResult(
            success=True, message="Started printing benchy.gcode."
        )
        # Provide a proper PrinterState so the auto-preflight check passes
        adapter.get_state.return_value = PrinterState(
            state=PrinterStatus.IDLE,
            connected=True,
            tool_temp_actual=22.0,
            tool_temp_target=0.0,
            bed_temp_actual=21.0,
            bed_temp_target=0.0,
        )
        adapter.get_job.return_value = MagicMock(file_name=None)
        # Mock list_files so the file_on_printer preflight check passes
        adapter.list_files.return_value = [
            PrinterFile(name="benchy.gcode", path="benchy.gcode", size_bytes=1234),
        ]
        mock_get_adapter.return_value = adapter

        result = server_start_print("benchy.gcode")
        assert result["success"] is True
        assert "benchy" in result["message"]

    @patch.dict("os.environ", {"KILN_SKIP_PREVIEW_GATE": "1"})
    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.start_print.side_effect = PrinterError("file not found on printer")
        mock_get_adapter.return_value = adapter

        result = server_start_print("missing.gcode")
        assert result["success"] is False

    @patch("kiln.server._emergency_latch_error")
    def test_blocked_when_emergency_latched(self, mock_latch_error):
        mock_latch_error.return_value = _error_dict("latched", code="E_STOP_LATCHED", retryable=False)
        result = server_start_print("benchy.gcode")
        assert result["success"] is False
        assert result["error"]["code"] == "E_STOP_LATCHED"


# ---------------------------------------------------------------------------
# cancel_print()
# ---------------------------------------------------------------------------

def _reads_like_a_printer(adapter, **targets):
    """Give *adapter* a real printer's readings: printing, then stopped once
    it took a cancel, or paused once it took a pause."""

    def get_state():
        if adapter.cancel_print.called:
            status = PrinterStatus.IDLE
        elif adapter.pause_print.called:
            status = PrinterStatus.PAUSED
        else:
            status = PrinterStatus.PRINTING
        return PrinterState(connected=True, state=status, **targets)

    adapter.get_state.side_effect = get_state


class TestCancelPrint:
    """Tests for the cancel_print MCP tool."""

    @patch("kiln.server._get_adapter")
    def test_success(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.cancel_print.return_value = PrintResult(success=True, message="Print cancelled.")
        _reads_like_a_printer(adapter)
        mock_get_adapter.return_value = adapter

        result = server_cancel_print()
        assert result["success"] is True

    @patch("kiln.server._get_adapter")
    def test_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.cancel_print.side_effect = PrinterError("no active job")
        mock_get_adapter.return_value = adapter

        result = server_cancel_print()
        assert result["success"] is False

    @patch("kiln.server._get_adapter")
    def test_preserve_temperatures_restores_targets(self, mock_get_adapter):
        """preserve_temperatures=True re-asserts the pre-cancel bed and nozzle
        targets after the cancel instead of letting the printer cool to idle."""
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.cancel_print.return_value = PrintResult(success=True, message="Print cancelled.")
        _reads_like_a_printer(adapter, tool_temp_target=220.0, bed_temp_target=65.0)
        mock_get_adapter.return_value = adapter

        result = server_cancel_print(preserve_temperatures=True)

        assert result["success"] is True
        assert result["preserved_temperatures"] == {
            "tool_target": 220.0, "bed_target": 65.0,
        }
        adapter.set_tool_temp.assert_called_once_with(220.0)
        adapter.set_bed_temp.assert_called_once_with(65.0)

    @patch("kiln.server._get_adapter")
    def test_preserve_temperatures_noop_when_already_idle(self, mock_get_adapter):
        """Nothing to restore if both targets are already 0."""
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.cancel_print.return_value = PrintResult(success=True, message="Print cancelled.")
        _reads_like_a_printer(adapter, tool_temp_target=0, bed_temp_target=0)
        mock_get_adapter.return_value = adapter

        result = server_cancel_print(preserve_temperatures=True)

        assert result["success"] is True
        assert result["preserved_temperatures"] is None
        adapter.set_tool_temp.assert_not_called()
        adapter.set_bed_temp.assert_not_called()

    @patch("kiln.server._get_adapter")
    def test_preserve_temperatures_default_false_preserves_legacy(self, mock_get_adapter):
        """Without the opt-in, cancel_print does not re-assert temperature
        targets — the printer cools to idle.

        The printer's state is read during cancel, but no set_*_temp calls
        fire and no preserved_temperatures field is returned.
        """
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.cancel_print.return_value = PrintResult(success=True, message="Print cancelled.")
        _reads_like_a_printer(adapter)
        mock_get_adapter.return_value = adapter

        result = server_cancel_print()  # default: preserve_temperatures=False

        assert result["success"] is True
        assert "preserved_temperatures" not in result
        adapter.set_tool_temp.assert_not_called()
        adapter.set_bed_temp.assert_not_called()


# ---------------------------------------------------------------------------
# pause_print()
# ---------------------------------------------------------------------------

class TestPausePrint:
    """Tests for the pause_print MCP tool."""

    @patch("kiln.server._get_adapter")
    def test_success(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.pause_print.return_value = PrintResult(success=True, message="Print paused.")
        _reads_like_a_printer(adapter)
        mock_get_adapter.return_value = adapter

        result = server_pause_print()
        assert result["success"] is True

    @patch("kiln.server._get_adapter")
    def test_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.pause_print.side_effect = PrinterError("cannot pause")
        mock_get_adapter.return_value = adapter

        result = server_pause_print()
        assert result["success"] is False


# ---------------------------------------------------------------------------
# resume_print()
# ---------------------------------------------------------------------------

class TestResumePrint:
    """Tests for the resume_print MCP tool."""

    @patch("kiln.server._get_adapter")
    def test_success(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.resume_print.return_value = PrintResult(success=True, message="Print resumed.")
        mock_get_adapter.return_value = adapter

        result = server_resume_print()
        assert result["success"] is True

    @patch("kiln.server._get_adapter")
    def test_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.resume_print.side_effect = PrinterError("not paused")
        mock_get_adapter.return_value = adapter

        result = server_resume_print()
        assert result["success"] is False

    @patch("kiln.server._emergency_latch_error")
    def test_blocked_when_emergency_latched(self, mock_latch_error):
        mock_latch_error.return_value = _error_dict("latched", code="E_STOP_LATCHED", retryable=False)
        result = server_resume_print()
        assert result["success"] is False
        assert result["error"]["code"] == "E_STOP_LATCHED"


class TestEmergencyTools:
    @patch("kiln.emergency.get_emergency_coordinator")
    def test_emergency_status_single(self, mock_get_coord):
        coord = MagicMock()
        coord.get_latch_status.return_value = {"printer_id": "default", "latched": False}
        mock_get_coord.return_value = coord

        result = server_emergency_status("default")
        assert result["success"] is True
        assert result["emergency_status"]["printer_id"] == "default"

    @patch("kiln.emergency.get_emergency_coordinator")
    def test_emergency_clear_success(self, mock_get_coord):
        coord = MagicMock()
        coord.clear_stop_with_ack.return_value = {
            "success": True,
            "status": {"printer_id": "default", "latched": False},
            "message": "cleared",
        }
        mock_get_coord.return_value = coord

        result = server_clear_emergency_stop("default", "operator confirmed", acknowledged_by="adam")
        assert result["success"] is True
        assert result["cleared"] is True

    _NOT_CONFIRMED = (
        "Emergency stop SENT but NOT confirmed: the printer still reports printing "
        "5s later. Stop it at the machine now, with its own screen or its power switch."
    )

    @staticmethod
    def _record(printer_id, success, error=None):
        from kiln.emergency import EmergencyReason, EmergencyRecord

        return EmergencyRecord(
            printer_id=printer_id,
            success=success,
            reason=EmergencyReason.USER_REQUEST,
            timestamp=0.0,
            error=error,
        )

    @patch("kiln.emergency.get_emergency_coordinator")
    def test_emergency_stop_the_printer_did_not_confirm_is_not_a_success(self, mock_get_coord):
        coord = MagicMock()
        coord.emergency_stop.return_value = self._record("workshop", False, self._NOT_CONFIRMED)
        mock_get_coord.return_value = coord

        result = server_emergency_stop(printer_name="workshop")

        assert result["success"] is False
        assert result["emergency_stop"]["success"] is False
        assert result["emergency_stop"]["error"] == self._NOT_CONFIRMED

    @patch("kiln.emergency.get_emergency_coordinator")
    def test_fleet_stop_with_one_unconfirmed_printer_is_not_a_success(self, mock_get_coord):
        coord = MagicMock()
        coord.emergency_stop_all.return_value = [
            self._record("a1", True),
            self._record("garage", False, self._NOT_CONFIRMED),
        ]
        mock_get_coord.return_value = coord

        result = server_emergency_stop()

        assert result["success"] is False
        assert [row["printer_id"] for row in result["emergency_stop"]] == ["a1", "garage"]
        assert result["not_confirmed_stopped"] == [
            {"printer_name": "garage", "error": self._NOT_CONFIRMED}
        ]

    @patch("kiln.emergency.get_emergency_coordinator")
    def test_fleet_stop_with_every_printer_confirmed_is_a_success(self, mock_get_coord):
        coord = MagicMock()
        coord.emergency_stop_all.return_value = [self._record("a1", True), self._record("garage", True)]
        mock_get_coord.return_value = coord

        result = server_emergency_stop()

        assert result["success"] is True
        assert result["not_confirmed_stopped"] == []

    @patch("kiln.server._ESTOP_INPUT_TOKEN", "abc123")
    def test_emergency_trip_input_requires_token(self):
        result = server_emergency_trip_input("default", token="wrong")
        assert result["success"] is False
        assert result["error"]["code"] == "AUTH_ERROR"


# ---------------------------------------------------------------------------
# set_temperature()
# ---------------------------------------------------------------------------

class TestSetTemperature:
    """Tests for the set_temperature MCP tool."""

    @patch("kiln.server._get_adapter")
    def test_tool_only(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.set_tool_temp.return_value = True
        mock_get_adapter.return_value = adapter

        result = set_temperature(tool_temp=210.0)
        assert result["success"] is True
        assert result["tool"]["target"] == 210.0
        assert result["tool"]["accepted"] is True
        assert "bed" not in result

    @patch("kiln.server._get_adapter")
    def test_bed_only(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.set_bed_temp.return_value = True
        mock_get_adapter.return_value = adapter

        result = set_temperature(bed_temp=60.0)
        assert result["success"] is True
        assert result["bed"]["target"] == 60.0
        assert result["bed"]["accepted"] is True
        assert "tool" not in result

    @patch("kiln.server._get_adapter")
    def test_both(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.set_tool_temp.return_value = True
        adapter.set_bed_temp.return_value = True
        mock_get_adapter.return_value = adapter

        result = set_temperature(tool_temp=200.0, bed_temp=60.0)
        assert result["success"] is True
        assert "tool" in result
        assert "bed" in result

    def test_neither_returns_error(self):
        result = set_temperature(tool_temp=None, bed_temp=None)
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.set_tool_temp.side_effect = PrinterError("printer busy")
        mock_get_adapter.return_value = adapter

        result = set_temperature(tool_temp=200.0)
        assert result["success"] is False


# ---------------------------------------------------------------------------
# preflight_check()
# ---------------------------------------------------------------------------

class TestPreflightCheck:
    """Tests for the preflight_check MCP tool."""

    @patch("kiln.server._get_adapter")
    def test_all_pass_no_file(self, mock_get_adapter, mock_printer_state_idle):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_idle
        mock_get_adapter.return_value = adapter

        result = preflight_check()
        assert result["success"] is True
        assert result["ready"] is True
        assert len(result["errors"]) == 0
        check_names = [c["name"] for c in result["checks"]]
        assert "printer_connected" in check_names
        assert "printer_idle" in check_names
        assert "no_errors" in check_names
        assert "temperatures_safe" in check_names

    @patch("kiln.server._get_adapter")
    def test_offline_printer_fails(self, mock_get_adapter, mock_printer_state_offline):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_offline
        mock_get_adapter.return_value = adapter

        result = preflight_check()
        assert result["success"] is True
        assert result["ready"] is False
        assert len(result["errors"]) > 0

    @patch("kiln.server._get_adapter")
    def test_printing_state_fails(self, mock_get_adapter, mock_printer_state_printing):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_printing
        mock_get_adapter.return_value = adapter

        result = preflight_check()
        assert result["ready"] is False
        errors_text = " ".join(result["errors"])
        assert "not idle" in errors_text.lower()

    @patch("kiln.server._get_adapter")
    def test_error_state_fails(self, mock_get_adapter, mock_printer_state_error):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_error
        mock_get_adapter.return_value = adapter

        result = preflight_check()
        assert result["ready"] is False
        errors_text = " ".join(result["errors"])
        assert "error" in errors_text.lower()

    @patch("kiln.server._get_adapter")
    def test_high_tool_temp_warning(self, mock_get_adapter):
        state = PrinterState(
            connected=True,
            state=PrinterStatus.IDLE,
            tool_temp_actual=310.0,
            tool_temp_target=0.0,
            bed_temp_actual=23.0,
            bed_temp_target=0.0,
        )
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = state
        mock_get_adapter.return_value = adapter

        result = preflight_check()
        assert result["ready"] is False
        temp_check = next(c for c in result["checks"] if c["name"] == "temperatures_safe")
        assert temp_check["passed"] is False
        assert "Tool temp" in temp_check["message"]

    @patch("kiln.server._get_adapter")
    def test_high_bed_temp_warning(self, mock_get_adapter):
        state = PrinterState(
            connected=True,
            state=PrinterStatus.IDLE,
            tool_temp_actual=24.0,
            tool_temp_target=0.0,
            bed_temp_actual=140.0,
            bed_temp_target=0.0,
        )
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = state
        mock_get_adapter.return_value = adapter

        result = preflight_check()
        assert result["ready"] is False
        temp_check = next(c for c in result["checks"] if c["name"] == "temperatures_safe")
        assert temp_check["passed"] is False
        assert "Bed temp" in temp_check["message"]

    @patch("kiln.server._get_adapter")
    def test_with_valid_file(self, mock_get_adapter, mock_printer_state_idle):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_idle
        mock_get_adapter.return_value = adapter

        with tempfile.NamedTemporaryFile(suffix=".gcode", delete=False) as f:
            f.write(b"G28\nG1 X10\n")
            tmp_path = f.name

        try:
            result = preflight_check(file_path=tmp_path)
            assert result["ready"] is True
            assert "file" in result
            assert result["file"]["valid"] is True
            file_check = next(c for c in result["checks"] if c["name"] == "file_valid")
            assert file_check["passed"] is True
        finally:
            os.unlink(tmp_path)

    @patch("kiln.server._get_adapter")
    def test_with_missing_file(self, mock_get_adapter, mock_printer_state_idle):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_idle
        mock_get_adapter.return_value = adapter

        result = preflight_check(file_path="/nonexistent/file.gcode")
        assert result["ready"] is False
        assert "file" in result
        assert result["file"]["valid"] is False

    @patch("kiln.server._get_adapter")
    def test_with_bad_extension(self, mock_get_adapter, mock_printer_state_idle):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_idle
        mock_get_adapter.return_value = adapter

        with tempfile.NamedTemporaryFile(suffix=".stl", delete=False) as f:
            f.write(b"solid model\n")
            tmp_path = f.name

        try:
            result = preflight_check(file_path=tmp_path)
            assert result["ready"] is False
            assert result["file"]["valid"] is False
            assert any("extension" in e.lower() for e in result["file"]["errors"])
        finally:
            os.unlink(tmp_path)

    @patch("kiln.server._get_adapter")
    def test_printer_error_in_preflight(self, mock_get_adapter):
        mock_get_adapter.side_effect = PrinterError("cannot reach printer")
        result = preflight_check()
        assert result["success"] is False

    @patch("kiln.server._get_adapter")
    def test_summary_message_all_pass(self, mock_get_adapter, mock_printer_state_idle):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_idle
        mock_get_adapter.return_value = adapter

        result = preflight_check()
        assert "Ready to print" in result["summary"]

    @patch("kiln.server._get_adapter")
    def test_summary_message_failure(self, mock_get_adapter, mock_printer_state_offline):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_offline
        mock_get_adapter.return_value = adapter

        result = preflight_check()
        assert "failed" in result["summary"].lower()

    @patch("kiln.server._get_adapter")
    def test_temperatures_included(self, mock_get_adapter, mock_printer_state_idle):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_state.return_value = mock_printer_state_idle
        mock_get_adapter.return_value = adapter

        result = preflight_check()
        assert "temperatures" in result
        assert result["temperatures"]["tool_actual"] == 24.5


def _reads_idle(adapter):
    adapter.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.IDLE)
    return adapter


# ---------------------------------------------------------------------------
# send_gcode()
# ---------------------------------------------------------------------------

class TestSendGcode:
    """Tests for the send_gcode MCP tool."""

    @patch("kiln.server._get_adapter")
    def test_single_command_octoprint(self, mock_get_adapter):
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("G28")
        assert result["success"] is True
        assert result["count"] == 1
        assert result["commands_sent"] == ["G28"]

    @patch("kiln.server._get_adapter")
    def test_multiple_commands_newline(self, mock_get_adapter):
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("G28\nG1 X10 Y10\nM104 S200")
        assert result["success"] is True
        assert result["count"] == 3
        assert result["commands_sent"] == ["G28", "G1 X10 Y10", "M104 S200"]

    @patch("kiln.server._get_adapter")
    def test_empty_commands(self, mock_get_adapter):
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("")
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"

    @patch("kiln.server._get_adapter")
    def test_whitespace_only(self, mock_get_adapter):
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("   \n  \n  ")
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"

    @patch("kiln.server._get_adapter")
    def test_commands_with_extra_whitespace(self, mock_get_adapter):
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("  G28  \n\n  G1 Z10  \n")
        assert result["success"] is True
        assert result["commands_sent"] == ["G28", "G1 Z10"]

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        adapter.capabilities.can_send_gcode = True
        adapter.send_gcode.side_effect = PrinterError("printer busy")
        mock_get_adapter.return_value = adapter

        result = send_gcode("G28")
        assert result["success"] is False

    @patch("kiln.server._get_adapter")
    def test_moonraker_adapter(self, mock_get_adapter):
        """send_gcode works with MoonrakerAdapter via adapter.send_gcode."""
        adapter = _reads_idle(MagicMock(spec=MoonrakerAdapter))
        adapter.capabilities.can_send_gcode = True
        mock_get_adapter.return_value = adapter

        result = send_gcode("G28\nG1 Z10")
        assert result["success"] is True
        assert result["count"] == 2
        adapter.send_gcode.assert_called_once_with(["G28", "G1 Z10"])

    @patch("kiln.server._get_adapter")
    def test_unsupported_adapter(self, mock_get_adapter):
        """send_gcode returns UNSUPPORTED when capabilities.can_send_gcode is False."""
        adapter = _reads_idle(MagicMock())
        adapter.name = "other_printer"
        adapter.capabilities.can_send_gcode = False
        mock_get_adapter.return_value = adapter

        result = send_gcode("G28")
        assert result["success"] is False
        assert result["error"]["code"] == "UNSUPPORTED"


# ---------------------------------------------------------------------------
# _get_adapter() tests
# ---------------------------------------------------------------------------

class TestGetAdapter:
    """Tests for the _get_adapter lazy-initialization function."""

    def test_missing_host(self, monkeypatch):
        """Missing KILN_PRINTER_HOST raises RuntimeError."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "")
        monkeypatch.setattr(mod, "_PRINTER_API_KEY", "somekey")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "octoprint")
        # The getter now resolves config.yaml once before giving up; this
        # pin is about what happens when that finds nothing, so it must not
        # read the developer's real ~/.kiln/config.yaml.
        monkeypatch.setattr(mod, "_runtime_config_resolved", True)

        with pytest.raises(RuntimeError, match=re.escape(mod.NO_PRINTER_CONFIGURED)):
            mod._get_adapter()

    def test_registry_default_answers_when_env_unset(self, monkeypatch):
        """Registry populated + no env/YAML host → the unnamed door resolves.

        An embedding host (kiln-pro's REST server, a bare ``create_app()``)
        loads printers straight into the registry without ever running the
        config-resolution step that fills the env/YAML globals.  The named
        door already finds those adapters; the unnamed door must not answer
        "No printer configured" off the same registry.
        """
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "")

        fresh_registry = PrinterRegistry()
        adapter = MagicMock(spec=OctoPrintAdapter)
        fresh_registry.register("default", adapter)
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        assert mod._get_adapter() is adapter
        # Uncached: the registry owns this adapter's lifecycle, so it must
        # not be pinned into the env-default slot.
        assert mod._adapter is None

    def test_registry_sole_printer_answers_when_env_unset(self, monkeypatch):
        """A single registry entry not named 'default' also answers unnamed calls."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "")

        fresh_registry = PrinterRegistry()
        adapter = MagicMock(spec=OctoPrintAdapter)
        fresh_registry.register("workshop-a1", adapter)
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        assert mod._get_adapter() is adapter

    def test_empty_registry_still_raises_env_error(self, monkeypatch):
        """No env host AND empty registry still raises the no-printer error."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "")
        monkeypatch.setattr(mod, "_registry", PrinterRegistry())
        monkeypatch.setattr(mod, "_runtime_config_resolved", True)  # see test_missing_host

        with pytest.raises(RuntimeError, match=re.escape(mod.NO_PRINTER_CONFIGURED)):
            mod._get_adapter()

    def test_a_printer_door_with_no_printer_hands_setup_to_the_agent(self, monkeypatch):
        """With nothing set up, every printer door gives the same refusal:
        one plain sentence for the person (no tool names, none of the door's
        own "Failed to ..." or a hint meant for another fault, no
        environment variables), the setup conversation in ``agent_hint``,
        and the code the print monitor panels read to show setup rather
        than "printer offline"."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "")
        monkeypatch.setattr(mod, "_registry", PrinterRegistry())
        monkeypatch.setattr(mod, "_runtime_config_resolved", True)  # see test_missing_host

        for door in (mod.printer_status, mod.pause_print, mod.preflight_check):
            result = door()
            assert result["success"] is False, result
            assert result["error"]["code"] == "NO_PRINTER_CONFIGURED", result
            assert result["error"]["message"] == mod.NO_PRINTER_MESSAGE, result
            assert "register_printer" in result["agent_hint"], result
            assert "make and model" in result["agent_hint"], result

    def test_the_hosted_server_says_it_reaches_no_printer(self, monkeypatch):
        """On Kiln's hosted server the same refusal points the agent at a
        local install instead of a setup this server cannot do."""
        import kiln.runtime_env
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "")
        monkeypatch.setattr(mod, "_registry", PrinterRegistry())
        monkeypatch.setattr(mod, "_runtime_config_resolved", True)  # see test_missing_host
        monkeypatch.setattr(kiln.runtime_env, "is_hosted_multitenant", lambda: True)

        result = mod.printer_status()
        assert result["error"]["code"] == "NO_PRINTER_CONFIGURED", result
        assert "kiln3d.com/install" in result["agent_hint"], result
        assert "register_printer" not in result["agent_hint"], result

    def test_missing_api_key_for_octoprint(self, monkeypatch):
        """A missing OctoPrint key is said in plain words; the setting is in the detail."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "http://localhost")
        monkeypatch.setattr(mod, "_PRINTER_API_KEY", "")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "octoprint")

        with pytest.raises(RuntimeError, match="without its OctoPrint API key") as caught:
            mod._get_adapter()
        assert "KILN_PRINTER_API_KEY" not in str(caught.value)
        assert "KILN_PRINTER_API_KEY" in caught.value.detail

    def test_unsupported_printer_type(self, monkeypatch):
        """Unsupported printer type raises RuntimeError."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "http://localhost")
        monkeypatch.setattr(mod, "_PRINTER_API_KEY", "key123")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "unknown_brand")

        with pytest.raises(RuntimeError, match="Unsupported printer type"):
            mod._get_adapter()

    def test_octoprint_type_creates_adapter(self, monkeypatch):
        """Valid config with type='octoprint' creates an OctoPrintAdapter."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "http://localhost:5000")
        monkeypatch.setattr(mod, "_PRINTER_API_KEY", "key123")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "octoprint")

        adapter = mod._get_adapter()
        assert isinstance(adapter, OctoPrintAdapter)

        # Clean up the global singleton
        monkeypatch.setattr(mod, "_adapter", None)

    def test_moonraker_type_creates_adapter(self, monkeypatch):
        """Valid config with type='moonraker' creates a MoonrakerAdapter."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "http://localhost:7125")
        monkeypatch.setattr(mod, "_PRINTER_API_KEY", "")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "moonraker")

        adapter = mod._get_adapter()
        assert isinstance(adapter, MoonrakerAdapter)

        # Clean up the global singleton
        monkeypatch.setattr(mod, "_adapter", None)

    def test_creality_type_creates_adapter(self, monkeypatch):
        """Valid config with type='creality' creates a CrealityAdapter."""
        import kiln.server as mod

        created = {}

        class FakeCrealityAdapter:
            name = "creality"

            def __init__(self, *, host, api_key=None, model=None):
                created["host"] = host
                created["api_key"] = api_key
                created["model"] = model

            def set_safety_profile(self, profile_id):
                created["safety_profile"] = profile_id

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "http://k1-max.local")
        monkeypatch.setattr(mod, "_PRINTER_API_KEY", "")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "creality")
        monkeypatch.setattr(mod, "_PRINTER_MODEL", "creality_k1_max")
        monkeypatch.setattr(mod, "CrealityAdapter", FakeCrealityAdapter)

        adapter = mod._get_adapter()

        assert isinstance(adapter, FakeCrealityAdapter)
        assert created["host"] == "http://k1-max.local"
        assert created["model"] == "creality_k1_max"
        assert created["safety_profile"] == "creality_k1_max"

        monkeypatch.setattr(mod, "_adapter", None)

    def test_bambu_type_creates_adapter(self, monkeypatch):
        """Valid config with type='bambu' creates a BambuAdapter."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "192.168.1.100")
        monkeypatch.setattr(mod, "_PRINTER_API_KEY", "12345678")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "bambu")
        monkeypatch.setattr(mod, "_PRINTER_SERIAL", "01P00A000000001")

        adapter = mod._get_adapter()
        assert isinstance(adapter, BambuAdapter)

        # Clean up the global singleton
        monkeypatch.setattr(mod, "_adapter", None)

    def test_bambu_missing_api_key(self, monkeypatch):
        """Bambu requires access code (via api_key env var)."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "192.168.1.100")
        monkeypatch.setattr(mod, "_PRINTER_API_KEY", "")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "bambu")
        monkeypatch.setattr(mod, "_PRINTER_SERIAL", "01P00A000000001")

        with pytest.raises(RuntimeError, match="without its LAN access code") as caught:
            mod._get_adapter()
        assert "KILN_PRINTER_API_KEY" not in str(caught.value)
        assert "KILN_PRINTER_API_KEY" in caught.value.detail

    def test_bambu_missing_serial(self, monkeypatch):
        """Bambu requires serial number."""
        import kiln.server as mod

        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "192.168.1.100")
        monkeypatch.setattr(mod, "_PRINTER_API_KEY", "12345678")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "bambu")
        monkeypatch.setattr(mod, "_PRINTER_SERIAL", "")

        with pytest.raises(RuntimeError, match="without its serial number") as caught:
            mod._get_adapter()
        assert "KILN_PRINTER_SERIAL" not in str(caught.value)
        assert "KILN_PRINTER_SERIAL" in caught.value.detail

    def test_returns_cached_adapter(self, monkeypatch):
        """Second call returns the same cached adapter."""
        import kiln.server as mod

        mock_adapter = MagicMock(spec=OctoPrintAdapter)
        monkeypatch.setattr(mod, "_adapter", mock_adapter)

        result = mod._get_adapter()
        assert result is mock_adapter


# ---------------------------------------------------------------------------
# _get_registry() singleton convergence
# ---------------------------------------------------------------------------

class TestGetRegistryAdoption:
    """_get_registry() adopts the canonical singleton, never clobbers it."""

    def test_adopts_prepopulated_singleton(self, monkeypatch):
        """Printers loaded into ``get_printer_registry()`` before the server's
        first registry touch must survive it — the earlier build-and-replace
        shape wiped them with a fresh empty registry."""
        import kiln.registry as regmod
        import kiln.server as mod

        prepopulated = PrinterRegistry()
        adapter = MagicMock(spec=OctoPrintAdapter)
        prepopulated.register("embedded", adapter)
        monkeypatch.setattr(regmod, "_registry_singleton", prepopulated)
        monkeypatch.setattr(mod, "_registry", None)

        registry = mod._get_registry()
        assert registry is prepopulated
        assert registry.get("embedded") is adapter

    def test_server_first_still_converges(self, monkeypatch):
        """Server touching the registry first: module accessor sees the same
        instance, as before."""
        import kiln.registry as regmod
        import kiln.server as mod

        monkeypatch.setattr(regmod, "_registry_singleton", None)
        monkeypatch.setattr(mod, "_registry", None)

        assert mod._get_registry() is regmod.get_printer_registry()


# ---------------------------------------------------------------------------
# _validate_local_file() tests
# ---------------------------------------------------------------------------

class TestValidateLocalFile:
    """Tests for the _validate_local_file helper function."""

    def test_valid_gcode_file(self):
        with tempfile.NamedTemporaryFile(suffix=".gcode", delete=False) as f:
            f.write(b"G28\nG1 X10 Y10 Z5 F1500\n")
            tmp_path = f.name

        try:
            result = _validate_local_file(tmp_path)
            assert result["valid"] is True
            assert len(result["errors"]) == 0
            assert result["info"]["extension"] == ".gcode"
            assert result["info"]["size_bytes"] > 0
        finally:
            os.unlink(tmp_path)

    def test_valid_gco_extension(self):
        with tempfile.NamedTemporaryFile(suffix=".gco", delete=False) as f:
            f.write(b"G28\n")
            tmp_path = f.name

        try:
            result = _validate_local_file(tmp_path)
            assert result["valid"] is True
        finally:
            os.unlink(tmp_path)

    def test_valid_g_extension(self):
        with tempfile.NamedTemporaryFile(suffix=".g", delete=False) as f:
            f.write(b"G28\n")
            tmp_path = f.name

        try:
            result = _validate_local_file(tmp_path)
            assert result["valid"] is True
        finally:
            os.unlink(tmp_path)

    def test_missing_file(self):
        result = _validate_local_file("/nonexistent/path/missing.gcode")
        assert result["valid"] is False
        assert any("not found" in e.lower() for e in result["errors"])

    def test_bad_extension(self):
        with tempfile.NamedTemporaryFile(suffix=".stl", delete=False) as f:
            f.write(b"solid model\n")
            tmp_path = f.name

        try:
            result = _validate_local_file(tmp_path)
            assert result["valid"] is False
            assert any("extension" in e.lower() for e in result["errors"])
            assert result["info"]["extension"] == ".stl"
        finally:
            os.unlink(tmp_path)

    def test_empty_file(self):
        with tempfile.NamedTemporaryFile(suffix=".gcode", delete=False) as f:
            tmp_path = f.name
            # Write nothing -- 0 bytes

        try:
            result = _validate_local_file(tmp_path)
            assert result["valid"] is False
            assert any("empty" in e.lower() for e in result["errors"])
        finally:
            os.unlink(tmp_path)

    def test_directory_path(self):
        with tempfile.TemporaryDirectory() as d:
            result = _validate_local_file(d)
            assert result["valid"] is False
            assert any("not a regular file" in e.lower() for e in result["errors"])

    def test_info_contains_size_and_extension(self):
        with tempfile.NamedTemporaryFile(suffix=".gcode", delete=False) as f:
            f.write(b"G28\nG1 X50 Y50\n")
            tmp_path = f.name

        try:
            result = _validate_local_file(tmp_path)
            assert "info" in result
            assert result["info"]["size_bytes"] > 0
            assert result["info"]["extension"] == ".gcode"
        finally:
            os.unlink(tmp_path)

    def test_warnings_and_errors_are_lists(self):
        result = _validate_local_file("/no/such/file.gcode")
        assert isinstance(result["errors"], list)
        assert isinstance(result["warnings"], list)

    def test_uppercase_extension_accepted(self):
        """Extensions are lowercased during validation; .GCODE should still work."""
        with tempfile.NamedTemporaryFile(suffix=".GCODE", delete=False) as f:
            f.write(b"G28\n")
            tmp_path = f.name

        try:
            result = _validate_local_file(tmp_path)
            # .GCODE -> .gcode after lower(), which is valid
            assert result["valid"] is True
        finally:
            os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# New tool imports
# ---------------------------------------------------------------------------

from kiln.events import EventBus, EventType
from kiln.plugins.queue_tools import (
    cancel_queued_job as server_cancel_queued_job,
)
from kiln.plugins.queue_tools import (
    job_status as server_job_status,
)
from kiln.plugins.queue_tools import (
    queue_summary,
)
from kiln.plugins.queue_tools import (
    submit_job as server_submit_job,
)
from kiln.queue import JobStatus, PrintQueue
from kiln.registry import PrinterRegistry
from kiln.server import (
    browse_models,
    download_model,
    fleet_status,
    list_model_categories,
    model_details,
    model_files,
    recent_events,
    register_printer,
    search_models,
)
from kiln.server import (
    validate_gcode as server_validate_gcode,
)
from kiln.thingiverse import (
    Category as TvCategory,
)
from kiln.thingiverse import (
    ThingDetail,
    ThingiverseClient,
    ThingiverseError,
    ThingiverseNotFoundError,
    ThingSummary,
)
from kiln.thingiverse import (
    ThingFile as TvFile,
)

# ---------------------------------------------------------------------------
# validate_gcode()
# ---------------------------------------------------------------------------

class TestValidateGcode:
    """Tests for the validate_gcode MCP tool."""

    def test_valid_commands(self):
        result = server_validate_gcode("G28\nG1 X10 Y10 Z5 F1200")
        assert result["success"] is True
        assert result["valid"] is True
        assert result["commands"] == ["G28", "G1 X10 Y10 Z5 F1200"]
        assert result["errors"] == []
        assert result["blocked_commands"] == []

    def test_blocked_command_m112(self):
        result = server_validate_gcode("M112")
        assert result["success"] is True
        assert result["valid"] is False
        assert len(result["errors"]) > 0
        assert "M112" in result["blocked_commands"][0]

    def test_blocked_command_m502(self):
        result = server_validate_gcode("M502")
        assert result["success"] is True
        assert result["valid"] is False
        assert len(result["blocked_commands"]) == 1

    def test_blocked_high_temp(self):
        result = server_validate_gcode("M104 S999")
        assert result["success"] is True
        assert result["valid"] is False
        assert any("temperature" in e.lower() for e in result["errors"])
        assert "M104 S999" in result["blocked_commands"]

    def test_blocked_high_bed_temp(self):
        result = server_validate_gcode("M140 S200")
        assert result["success"] is True
        assert result["valid"] is False
        assert any("bed" in e.lower() for e in result["errors"])

    def test_empty_input(self):
        result = server_validate_gcode("")
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"

    def test_whitespace_only_input(self):
        result = server_validate_gcode("  \n  \n  ")
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"

    def test_warnings_included(self):
        """G28 should produce a warning but still be valid."""
        result = server_validate_gcode("G28")
        assert result["success"] is True
        assert result["valid"] is True
        assert len(result["warnings"]) > 0
        assert any("home" in w.lower() or "G28" in w for w in result["warnings"])

    def test_mixed_valid_and_blocked(self):
        """When one command is blocked, the whole set is invalid."""
        result = server_validate_gcode("G28\nM112\nG1 X10")
        assert result["success"] is True
        assert result["valid"] is False
        assert len(result["blocked_commands"]) == 1

    def test_safe_temperature(self):
        result = server_validate_gcode("M104 S200")
        assert result["success"] is True
        assert result["valid"] is True

    def test_comments_stripped(self):
        result = server_validate_gcode("G28 ; home all axes")
        assert result["success"] is True
        assert result["valid"] is True
        assert result["commands"] == ["G28"]


# ---------------------------------------------------------------------------
# send_gcode() with G-code safety validation
# ---------------------------------------------------------------------------

class TestSendGcodeWithValidation:
    """Tests for send_gcode with integrated G-code safety validation."""

    @patch("kiln.server._get_adapter")
    def test_blocked_command_returns_gcode_blocked(self, mock_get_adapter):
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("M112")
        assert result["success"] is False
        assert result["error"]["code"] == "GCODE_BLOCKED"
        assert "blocked_commands" in result
        assert len(result["blocked_commands"]) > 0
        # Verify adapter was NOT called
        adapter._post.assert_not_called()

    @patch("kiln.server._get_adapter")
    def test_blocked_high_hotend_temp(self, mock_get_adapter):
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("M104 S999")
        assert result["success"] is False
        assert result["error"]["code"] == "GCODE_BLOCKED"
        assert any("temperature" in e.lower() for e in result["errors"])
        adapter._post.assert_not_called()

    @patch("kiln.server._get_adapter")
    def test_blocked_eeprom_save(self, mock_get_adapter):
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("M500")
        assert result["success"] is False
        assert result["error"]["code"] == "GCODE_BLOCKED"
        adapter._post.assert_not_called()

    @patch("kiln.server._get_adapter")
    def test_warnings_included_in_success(self, mock_get_adapter):
        """Commands that trigger warnings (e.g. G28) should succeed but include warnings."""
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("G28")
        assert result["success"] is True
        assert "warnings" in result
        assert len(result["warnings"]) > 0

    @patch("kiln.server._get_adapter")
    def test_no_warnings_field_when_clean(self, mock_get_adapter):
        """Safe command with no warnings should not have a warnings key."""
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("G1 X10 Y10 Z5 F1200")
        assert result["success"] is True
        # When there are no warnings the key should be absent
        assert "warnings" not in result

    @patch("kiln.server._get_adapter")
    def test_partial_block_blocks_all(self, mock_get_adapter):
        """If any command in a batch is blocked, nothing is sent."""
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        result = send_gcode("G28\nM112\nG1 X10")
        assert result["success"] is False
        assert result["error"]["code"] == "GCODE_BLOCKED"
        adapter._post.assert_not_called()

    @patch("kiln.server._get_adapter")
    def test_firmware_settings_blocked(self, mock_get_adapter):
        """M500, M501, M502 should all be blocked."""
        adapter = _reads_idle(MagicMock(spec=OctoPrintAdapter))
        mock_get_adapter.return_value = adapter

        for cmd in ["M500", "M501", "M502"]:
            result = send_gcode(cmd)
            assert result["success"] is False, f"{cmd} should be blocked"
            assert result["error"]["code"] == "GCODE_BLOCKED"


# ---------------------------------------------------------------------------
# fleet_status()
# ---------------------------------------------------------------------------

class TestFleetStatus:
    """Tests for the fleet_status MCP tool."""

    @pytest.fixture(autouse=True)
    def _bypass_license(self, monkeypatch):
        """Stand in a plan that covers fleet tools, so these exercise the
        tool logic: kiln-pro's gate where it is installed, the signed-in
        account's plan on a plain install."""
        monkeypatch.setattr("kiln.licensing.check_tier", lambda _tier: (True, None))
        monkeypatch.setattr("kiln.account_plan._covers", lambda _required: True)

    def test_empty_registry_no_env(self, monkeypatch):
        """Empty registry with no env adapter returns empty list."""
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)
        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_PRINTER_HOST", "")
        monkeypatch.setattr(mod, "_PRINTER_TYPE", "octoprint")

        result = fleet_status()
        assert result["success"] is True
        assert result["printers"] == []
        assert result["count"] == 0

    def test_auto_register_from_env(self, monkeypatch):
        """When the registry is empty but env is configured, default printer is auto-registered."""
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        mock_adapter = MagicMock(spec=OctoPrintAdapter)
        mock_adapter.name = "OctoPrint"
        mock_adapter.get_state.return_value = PrinterState(
            connected=True,
            state=PrinterStatus.IDLE,
            tool_temp_actual=24.0,
            tool_temp_target=0.0,
            bed_temp_actual=22.0,
            bed_temp_target=0.0,
        )

        monkeypatch.setattr(mod, "_registry", fresh_registry)
        monkeypatch.setattr(mod, "_adapter", mock_adapter)

        result = fleet_status()
        assert result["success"] is True
        assert result["count"] == 1
        assert result["printers"][0]["name"] == "default"
        assert "idle_printers" in result

    def test_with_pre_registered_printers(self, monkeypatch):
        """Registry with existing printers returns their status."""
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        adapter1 = MagicMock(spec=OctoPrintAdapter)
        adapter1.name = "OctoPrint"
        adapter1.get_state.return_value = PrinterState(
            connected=True,
            state=PrinterStatus.IDLE,
            tool_temp_actual=24.0,
            tool_temp_target=0.0,
            bed_temp_actual=22.0,
            bed_temp_target=0.0,
        )

        adapter2 = MagicMock(spec=MoonrakerAdapter)
        adapter2.name = "Moonraker"
        adapter2.get_state.return_value = PrinterState(
            connected=True,
            state=PrinterStatus.PRINTING,
            tool_temp_actual=210.0,
            tool_temp_target=210.0,
            bed_temp_actual=60.0,
            bed_temp_target=60.0,
        )

        fresh_registry.register("printer-1", adapter1)
        fresh_registry.register("printer-2", adapter2)
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = fleet_status()
        assert result["success"] is True
        assert result["count"] == 2
        names = [p["name"] for p in result["printers"]]
        assert "printer-1" in names
        assert "printer-2" in names
        assert result["connected_count"] == 2
        assert result["disconnected_count"] == 0
        assert result["state_counts"]["idle"] == 1
        assert result["state_counts"]["printing"] == 1
        assert "printer-2" in result["busy_printers"]


# ---------------------------------------------------------------------------
# register_printer()
# ---------------------------------------------------------------------------

class TestRegisterPrinter:
    """Tests for the register_printer MCP tool."""

    @pytest.fixture(autouse=True)
    def _no_config_write(self, monkeypatch, tmp_path):
        import kiln.server as mod
        from kiln.cli.config import PrinterSaveResult

        monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: tmp_path / "config.yaml")
        monkeypatch.setattr(
            mod,
            "save_printer",
            lambda name, *a, **kw: PrinterSaveResult(tmp_path / "config.yaml", name, "added"),
        )

    def test_octoprint_success(self, monkeypatch):
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="my-octoprint",
            printer_type="octoprint", printer_model="ender3",
            host="http://octo.local",
            api_key="KEY123",
        )
        assert result["success"] is True
        assert result["name"] == "my-octoprint"
        assert "my-octoprint" in fresh_registry

    def test_moonraker_success(self, monkeypatch):
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="my-moonraker",
            printer_type="moonraker", printer_model="voron_2",
            host="http://moonraker.local",
        )
        assert result["success"] is True
        assert result["name"] == "my-moonraker"
        assert "my-moonraker" in fresh_registry

    def test_an_unknown_printer_model_is_recorded_and_said_so(self, monkeypatch):
        """A model the catalog does not know is recorded once its make is
        said (kiln.printer_declaration), and the door says what the home/park
        gate will say later.  With no make it is refused, never guessed.
        (The unknown printer is one Kiln has no row for, the Switchwire; a
        spelling one letter off the Trident under its maker IS the Trident.)"""
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="mystery", printer_type="moonraker", host="http://klipper.local",
            printer_model="Voron Trident",
        )
        assert result["success"] is True
        assert not any("catalog row" in w for w in result.get("warnings", []))  # a name the row lists

        result = register_printer(
            name="mystery2", printer_type="moonraker", host="http://klipper.local",
            printer_model="voron_switchwire",
        )
        assert result["success"] is False
        assert result["error"]["code"] == "PRINTER_MAKE_REQUIRED"
        assert "mystery2" not in fresh_registry

        result = register_printer(
            name="mystery2", printer_type="moonraker", host="http://klipper.local",
            printer_model="voron_switchwire", printer_make="Voron",
        )
        assert result["success"] is True
        warning = "\n".join(result["warnings"])
        assert "'voron_switchwire' is not a catalog row" in warning
        assert "home_axes / park_head will refuse" in warning
        assert "Closest catalog rows: voron_trident" in warning
        assert fresh_registry.get("mystery2").declared_printer_model() == "voron_switchwire"

    def test_moonraker_no_api_key(self, monkeypatch):
        """Moonraker does not require an api_key."""
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="klipper-box",
            printer_type="moonraker", printer_model="voron_2",
            host="http://klipper.local",
            api_key=None,
        )
        assert result["success"] is True

    def test_creality_success(self, monkeypatch):
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        created = {}

        class FakeCrealityAdapter:
            name = "creality"

            def __init__(self, *, host, api_key=None, model=None, verify_ssl=True):
                created["host"] = host
                created["api_key"] = api_key
                created["model"] = model
                created["verify_ssl"] = verify_ssl

            def set_safety_profile(self, profile_id):
                created["safety_profile"] = profile_id

        monkeypatch.setattr(mod, "CrealityAdapter", FakeCrealityAdapter)
        monkeypatch.setattr(
            mod,
            "_check_printer_url",
            lambda host, printer_type: (f"http://{host}" if "://" not in host else host, [], None),
        )

        result = register_printer(
            name="k1-max",
            printer_type="creality",
            host="192.168.1.55",
            printer_model="creality_k1_max",
        )

        assert result["success"] is True
        assert result["name"] == "k1-max"
        assert created["host"] == "http://192.168.1.55"
        assert created["model"] == "creality_k1_max"
        assert created["safety_profile"] == "creality_k1_max"

    def test_bambu_success(self, monkeypatch):
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="my-bambu",
            printer_type="bambu", printer_model="P1S",
            host="192.168.1.100",
            api_key="12345678",
            serial="01P00A000000001",
            verify_connection=False,
        )
        assert result["success"] is True
        assert result["name"] == "my-bambu"
        assert "my-bambu" in fresh_registry

    def test_bambu_registration_returns_ams_proof(self, monkeypatch):
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        class FakeBambuAdapter:
            name = "bambu"

            def __init__(self, *, host, access_code, serial, tls_mode, printer_model=None):
                self.host = host
                self.access_code = access_code
                self.serial = serial
                self.tls_mode = tls_mode
                self._printer_model = (printer_model or "").strip().lower()

            def set_safety_profile(self, profile_id):
                self.profile_id = profile_id

            def get_state(self):
                return PrinterState(connected=True, state=PrinterStatus.IDLE)

            def get_ams_status(self):
                return {
                    "tray_now": "255",
                    "tray_pre": "0",
                    "tray_tar": "0",
                    "units": [
                        {
                            "unit_id": "0",
                            "trays": [
                                {
                                    "slot": 0,
                                    "tray_type": "PLA",
                                    "tray_color": "FFFFFFFF",
                                },
                                {
                                    "slot": 1,
                                    "tray_type": "PLA",
                                    "tray_color": "161616FF",
                                },
                            ],
                        }
                    ],
                }

        monkeypatch.setattr(mod, "BambuAdapter", FakeBambuAdapter)

        result = register_printer(
            name="shop-a1",
            printer_type="bambu",
            host="192.168.1.100",
            api_key="12345678",
            serial="03900D5C2513213",
            printer_model="bambu_a1",
        )

        assert result["success"] is True
        assert result["persisted"] is True
        assert result["bambu_ready"] is True
        assert result["ams_summary"]["loaded_tray_count"] == 2
        assert result["ams_summary"]["tray_pre"] == "0"

    def test_bambu_missing_api_key(self, monkeypatch):
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="bambu-nokey",
            printer_type="bambu",
            host="192.168.1.100",
            serial="01P00A000000001",
        )
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"

    def test_bambu_missing_serial(self, monkeypatch):
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="bambu-noserial",
            printer_type="bambu",
            host="192.168.1.100",
            api_key="12345678",
        )
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"

    def test_unsupported_type(self, monkeypatch):
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="unknown",
            printer_type="nonexistent_printer_type",
            host="http://prusa.local",
        )
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"

    def test_octoprint_missing_api_key(self, monkeypatch):
        """OctoPrint requires an api_key."""
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="no-key",
            printer_type="octoprint",
            host="http://octo.local",
            api_key=None,
        )
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"
        assert "api_key" in result["error"]["message"].lower()

    def test_octoprint_empty_api_key(self, monkeypatch):
        """Empty string api_key is treated as missing for OctoPrint."""
        import kiln.server as mod

        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        result = register_printer(
            name="empty-key",
            printer_type="octoprint",
            host="http://octo.local",
            api_key="",
        )
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"


class TestRegisterPrinterUnderASavedName:
    """register_printer and a name already saved: a different machine is
    refused before anything is built or registered; the same machine keeps
    the model and camera saved for it, live and on disk."""

    _SERIAL = "01P00A000000001"

    @pytest.fixture
    def saved(self, monkeypatch, tmp_path):
        import kiln.bench
        import kiln.server as mod
        from kiln.cli.config import save_printer

        cfg = tmp_path / "config.yaml"
        monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: cfg)
        registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", registry)
        monkeypatch.setattr(mod, "_adapter", None)
        built: list = []

        class FakeBambuAdapter:
            name = "bambu"

            def __init__(self, *, host, access_code, serial, tls_mode, printer_model=None):
                self.printer_model = printer_model
                self.camera = None
                built.append(self)

            def set_safety_profile(self, profile_id):
                self.profile_id = profile_id

            def set_external_camera(self, *, snapshot_url=None, stream_url=None):
                self.camera = (snapshot_url, stream_url)

            def set_safety_profile(self, profile_id):
                self.model = profile_id

        monkeypatch.setattr(mod, "BambuAdapter", FakeBambuAdapter)
        save_printer(
            "a1", "bambu", "192.168.1.6",
            access_code="x", serial=self._SERIAL, printer_model="bambu_a1",
            camera_stream_url="rtsps://192.168.1.50/live", config_path=cfg, probe=False,
        )
        return cfg, registry, built

    def test_a_different_serial_is_refused_and_not_registered(self, saved):
        cfg, registry, built = saved
        before = cfg.read_text()
        result = register_printer(
            name="a1", printer_type="bambu", host="192.168.1.7",
            api_key="y", serial="01P00A000000002", verify_connection=False,
        )
        assert result["success"] is False
        assert result["error"]["code"] == "NAME_TAKEN"
        assert "serial ending 0001" in result["error"]["message"]
        assert result["suggested_name"] == "a1-2"
        assert "a1" not in registry
        assert built == []
        assert cfg.read_text() == before

    def test_the_same_serial_updates_and_keeps_model_and_camera(self, saved):
        import yaml

        cfg, registry, built = saved
        result = register_printer(
            name="a1", printer_type="bambu", host="192.168.1.7",
            api_key="y", serial=self._SERIAL, verify_connection=False,
        )
        assert result["success"] is True
        assert result["saved"] == "updated"
        assert "Updated existing printer 'a1'" in result["message"]
        assert "a1" in registry
        assert built[0].printer_model == "bambu_a1"
        assert built[0].camera == (None, "rtsps://192.168.1.50/live")
        entry = yaml.safe_load(cfg.read_text())["printers"]["a1"]
        assert entry["host"] == "192.168.1.7"
        assert entry["printer_model"] == "bambu_a1"


class TestRegisterPrinterReplacedName:
    """A name saved for a printer Kiln cannot match to this one (no serial,
    address changed) is replaced: nothing saved for the old address --
    credential, camera -- reaches the live adapter or the new entry."""

    @pytest.fixture
    def door(self, monkeypatch, tmp_path):
        import kiln.bench
        import kiln.server as mod
        from kiln.cli.config import save_printer

        cfg = tmp_path / "config.yaml"
        monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: cfg)
        registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", registry)
        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_SESSION_PRINTERS", {}, raising=False)
        built: list = []

        class FakeMoonrakerAdapter:
            name = "moonraker"

            def __init__(self, *, host, api_key=None, verify_ssl=True):
                self.host = host
                self.api_key = api_key
                self.camera = None
                built.append(self)

            def set_external_camera(self, *, snapshot_url=None, stream_url=None):
                self.camera = (snapshot_url, stream_url)

            def set_safety_profile(self, profile_id):
                self.model = profile_id

            def disconnect(self):
                pass

        monkeypatch.setattr(mod, "MoonrakerAdapter", FakeMoonrakerAdapter)
        save_printer(
            "voron", "moonraker", "http://10.0.0.5", api_key="k", printer_model="voron_2",
            camera_stream_url="rtsp://user:secret@10.0.0.50/live",
            config_path=cfg, probe=False,
        )
        return cfg, registry, built

    def test_the_saved_camera_and_key_do_not_follow_the_name_to_a_new_address(self, door):
        import yaml

        cfg, registry, built = door
        result = register_printer(
            name="voron", printer_type="moonraker", printer_model="voron_2", host="http://10.0.0.9", verify_connection=False,
        )
        assert result["success"] is True, result
        assert result["saved"] == "replaced"
        # The model is said again for the new machine (every setup says
        # which printer it is); the key and the camera do not follow.
        assert "api_key" in result["notice"] and "camera_stream_url" in result["notice"]
        assert "secret" not in json.dumps(result)
        assert built[0].camera is None
        entry = yaml.safe_load(cfg.read_text())["printers"]["voron"]
        assert entry == {"type": "moonraker", "host": "http://10.0.0.9", "printer_model": "voron_2"}
        assert registry.get("voron") is built[0]


class TestRegisterPrinterMatchedByMachineId:
    """register_printer reads the id the machine reports for itself once
    the address answers, and a name saved for a printer that moved is
    judged by that id: the same id updates and keeps the credential and
    camera, live and on disk; a different id is refused unregistered."""

    _ID = "b898bdb4"

    @pytest.fixture
    def door(self, monkeypatch, tmp_path):
        import kiln.bench
        import kiln.server as mod
        from kiln.cli.config import save_printer
        from kiln.printers.base import MachineIdentity

        cfg = tmp_path / "config.yaml"
        monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: cfg)
        registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", registry)
        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_SESSION_PRINTERS", {}, raising=False)
        # The address answers; what the machine then reports is the fake's.
        monkeypatch.setattr(mod, "_check_printer_url", lambda host, *, printer_type: (host, [], True))
        built: list = []
        reports = {"value": self._ID}

        class FakeMoonrakerAdapter:
            name = "moonraker"

            def __init__(self, *, host, api_key=None, verify_ssl=True):
                self.host = host
                self.api_key = api_key
                self.camera = None
                built.append(self)

            def set_external_camera(self, *, snapshot_url=None, stream_url=None):
                self.camera = (snapshot_url, stream_url)

            def set_safety_profile(self, profile_id):
                self.model = profile_id

            def set_safety_profile(self, profile_id):
                self.profile_id = profile_id

            def read_machine_identity(self):
                if reports["value"] is None:
                    return None
                return MachineIdentity(
                    value=reports["value"],
                    source="moonraker_system_info.cpu_info.serial_number",
                    kind="host_board_serial",
                )

            def disconnect(self):
                pass

        monkeypatch.setattr(mod, "MoonrakerAdapter", FakeMoonrakerAdapter)
        save_printer(
            "voron", "moonraker", "http://10.0.0.5", api_key="k", printer_model="voron_2",
            camera_stream_url="rtsp://user:secret@10.0.0.50/live",
            machine_identity=FakeMoonrakerAdapter(host="x").read_machine_identity(),
            config_path=cfg, probe=False,
        )
        built.clear()
        return cfg, registry, built, reports

    def test_the_same_id_at_a_new_address_updates_and_keeps_key_and_camera(self, door):
        import yaml

        cfg, registry, built, _reports = door
        result = register_printer(
            name="voron", printer_type="moonraker", printer_model="voron_2", host="http://10.0.0.9", verify_connection=False,
        )
        assert result["success"] is True, result
        assert result["saved"] == "updated"
        assert result["machine_identity"]["value"] == self._ID
        assert result["machine_identity"]["kind"] == "host_board_serial"
        assert "secret" not in json.dumps(result)
        assert built[0].camera == (None, "rtsp://user:secret@10.0.0.50/live")
        assert built[0].profile_id == "voron_2"
        entry = yaml.safe_load(cfg.read_text())["printers"]["voron"]
        assert entry["host"] == "http://10.0.0.9"
        assert entry["api_key"] == "k"
        assert entry["machine_id"] == self._ID
        assert registry.get("voron") is built[0]

    def test_a_different_id_is_refused_and_nothing_is_registered(self, door):
        cfg, registry, built, reports = door
        reports["value"] = "0badf00d"
        before = cfg.read_text()
        result = register_printer(
            name="voron", printer_type="moonraker", printer_model="voron_2", host="http://10.0.0.9", verify_connection=False,
        )
        assert result["success"] is False, result
        assert result["error"]["code"] == "NAME_TAKEN"
        assert "machine id ending BDB4" in result["error"]["message"]
        assert result["suggested_name"] == "voron-2"
        assert "voron" not in registry
        assert cfg.read_text() == before

    @pytest.mark.parametrize("reported", [None, "0"])
    def test_an_id_that_cannot_be_read_replaces_and_says_so(self, door, reported):
        import yaml

        cfg, registry, built, reports = door
        reports["value"] = reported
        result = register_printer(
            name="voron", printer_type="moonraker", printer_model="voron_2", host="http://10.0.0.9", verify_connection=False,
        )
        assert result["success"] is True, result
        assert result["saved"] == "replaced"
        assert "machine_identity" not in result
        assert any("gave Kiln no id of its own" in w for w in result.get("warnings", []))
        assert built[0].camera is None
        entry = yaml.safe_load(cfg.read_text())["printers"]["voron"]
        assert "api_key" not in entry
        assert "machine_id" not in entry

    def test_a_session_only_registration_carries_the_read_id(self, door, monkeypatch):
        import kiln.server as mod

        _cfg, registry, built, reports = door
        reports["value"] = "feedface"
        first = register_printer(
            name="k1", printer_type="moonraker", printer_model="voron_2", host="http://10.0.0.7", persist=False, verify_connection=False,
        )
        assert first["success"] is True, first
        assert mod._SESSION_PRINTERS["k1"]["machine_id"] == "feedface"
        reports["value"] = "0badf00d"
        second = register_printer(
            name="k1", printer_type="moonraker", printer_model="voron_2", host="http://10.0.0.8", persist=False, verify_connection=False,
        )
        assert second["success"] is False
        assert second["error"]["code"] == "NAME_TAKEN"
        assert registry.get("k1") is built[0]


class TestRegisterPrinterSessionOnly:
    """register_printer(persist=False) under a name in use: judged by the
    same rule as a saved registration, against both the saved config and
    printers registered earlier in the session without saving."""

    @pytest.fixture
    def door(self, monkeypatch, tmp_path):
        import kiln.bench
        import kiln.server as mod

        cfg = tmp_path / "config.yaml"
        monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: cfg)
        registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_registry", registry)
        monkeypatch.setattr(mod, "_adapter", None)
        monkeypatch.setattr(mod, "_SESSION_PRINTERS", {}, raising=False)
        built: list = []

        class FakeBambuAdapter:
            name = "bambu"

            def __init__(self, *, host, access_code, serial, tls_mode, printer_model=None):
                self.host = host
                self.printer_model = printer_model
                self.camera = None
                built.append(self)

            def set_safety_profile(self, profile_id):
                self.profile_id = profile_id

            def set_external_camera(self, *, snapshot_url=None, stream_url=None):
                self.camera = (snapshot_url, stream_url)

            def set_safety_profile(self, profile_id):
                self.model = profile_id

            def disconnect(self):
                pass

        monkeypatch.setattr(mod, "BambuAdapter", FakeBambuAdapter)

        def register(serial, host="192.168.1.6", **kw):
            # A printer not yet in this session says its model; an update of
            # the same machine may leave it out and keeps the one it had.
            if "a1" not in registry and "printer_model" not in kw:
                kw["printer_model"] = "A1"
            return register_printer(
                name="a1", printer_type="bambu", host=host, api_key="x",
                serial=serial, persist=False, verify_connection=False, **kw,
            )

        return cfg, registry, built, register

    def test_a_different_serial_is_refused_and_the_first_stays(self, door):
        _cfg, registry, built, register = door
        assert register("01P00A000000001")["success"] is True
        result = register("01P00A000000002", host="192.168.1.7")
        assert result["success"] is False
        assert result["error"]["code"] == "NAME_TAKEN"
        assert "serial ending 0001" in result["error"]["message"]
        assert len(built) == 1
        assert registry.get("a1") is built[0]

    def test_the_same_serial_updates_and_keeps_the_model(self, door):
        _cfg, registry, built, register = door
        register("01P00A000000001", printer_model="bambu_a1")
        result = register("01P00A000000001", host="192.168.1.7")
        assert result["success"] is True
        assert "Updated printer 'a1' for this session" in result["message"]
        assert registry.get("a1") is built[1]
        assert built[1].printer_model == "bambu_a1"

    def test_a_saved_name_is_not_bypassed_by_skipping_the_save(self, door):
        from kiln.cli.config import save_printer

        cfg, registry, built, register = door
        save_printer(
            "a1", "bambu", "192.168.1.6", access_code="x",
            serial="01P00A000000001", config_path=cfg, probe=False,
        )
        result = register("01P00A000000002", host="192.168.1.7")
        assert result["success"] is False
        assert result["error"]["code"] == "NAME_TAKEN"
        assert built == []
        assert "a1" not in registry

    def test_a_name_no_longer_registered_is_free_again(self, door):
        _cfg, registry, built, register = door
        register("01P00A000000001")
        registry.unregister("a1")
        result = register("01P00A000000002", host="192.168.1.7")
        assert result["success"] is True
        assert "notice" not in result
        assert registry.get("a1") is built[1]


# ---------------------------------------------------------------------------
# submit_job()
# ---------------------------------------------------------------------------

class TestSubmitJob:
    """Tests for the submit_job MCP tool."""

    def test_basic_submission(self, monkeypatch):
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")  # submit_job now gates like start_print
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        result = server_submit_job("benchy.gcode", printer_name="voron-350", priority=5)
        assert result["success"] is True
        assert "job_id" in result
        assert result["message"].startswith("Job")

    def test_job_appears_in_queue(self, monkeypatch):
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")  # submit_job now gates like start_print
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        result = server_submit_job("cube.gcode")
        assert result["success"] is True
        job_id = result["job_id"]

        job = fresh_queue.get_job(job_id)
        assert job.file_name == "cube.gcode"
        assert job.status == JobStatus.QUEUED
        assert job.submitted_by == "mcp-agent"

    def test_submission_publishes_event(self, monkeypatch):
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")  # submit_job now gates like start_print
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        server_submit_job("test.gcode")
        events = fresh_bus.recent_events()
        assert len(events) == 1
        assert events[0].type == EventType.JOB_QUEUED

    def test_priority_ordering(self, monkeypatch):
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")  # submit_job now gates like start_print
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        server_submit_job("low.gcode", priority=0)
        server_submit_job("high.gcode", priority=10)

        next_job = fresh_queue.next_job()
        assert next_job is not None
        assert next_job.file_name == "high.gcode"

    def test_submit_with_no_printer_name(self, monkeypatch):
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")  # submit_job now gates like start_print
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        result = server_submit_job("any_printer.gcode")
        assert result["success"] is True
        job_id = result["job_id"]
        job = fresh_queue.get_job(job_id)
        assert job.printer_name is None


# ---------------------------------------------------------------------------
# job_status()
# ---------------------------------------------------------------------------

class TestJobStatus:
    """Tests for the job_status MCP tool."""

    def test_found_job(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        monkeypatch.setattr(mod, "_queue", fresh_queue)

        job_id = fresh_queue.submit(
            file_name="benchy.gcode",
            printer_name="voron",
            submitted_by="test",
        )
        result = server_job_status(job_id)
        assert result["success"] is True
        assert result["job"]["id"] == job_id
        assert result["job"]["file_name"] == "benchy.gcode"
        assert result["job"]["status"] == "queued"

    def test_not_found(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        monkeypatch.setattr(mod, "_queue", fresh_queue)

        result = server_job_status("nonexistent-id")
        assert result["success"] is False
        assert result["error"]["code"] == "NOT_FOUND"

    def test_completed_job(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        monkeypatch.setattr(mod, "_queue", fresh_queue)

        job_id = fresh_queue.submit(file_name="done.gcode", submitted_by="test")
        fresh_queue.mark_starting(job_id)
        fresh_queue.mark_printing(job_id)
        fresh_queue.mark_completed(job_id)

        result = server_job_status(job_id)
        assert result["success"] is True
        assert result["job"]["status"] == "completed"


# ---------------------------------------------------------------------------
# queue_summary()
# ---------------------------------------------------------------------------

class TestQueueSummary:
    """Tests for the queue_summary MCP tool."""

    def test_empty_queue(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        monkeypatch.setattr(mod, "_queue", fresh_queue)

        result = queue_summary()
        assert result["success"] is True
        assert result["total"] == 0
        assert result["pending"] == 0
        assert result["active"] == 0
        assert result["next_job"] is None
        assert result["recent_jobs"] == []
        assert "registered_printers" in result
        assert result["dispatch_blocked"] is False

    def test_with_queued_jobs(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        monkeypatch.setattr(mod, "_queue", fresh_queue)

        fresh_queue.submit(file_name="a.gcode", submitted_by="test", priority=0)
        fresh_queue.submit(file_name="b.gcode", submitted_by="test", priority=5)

        result = queue_summary()
        assert result["success"] is True
        assert result["total"] == 2
        assert result["pending"] == 2
        assert result["active"] == 0
        assert result["next_job"] is not None
        assert result["next_job"]["file_name"] == "b.gcode"
        assert len(result["recent_jobs"]) == 2
        assert result["dispatch_blocked"] in (True, False)

    def test_with_mixed_statuses(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        monkeypatch.setattr(mod, "_queue", fresh_queue)

        id1 = fresh_queue.submit(file_name="printing.gcode", submitted_by="test")
        fresh_queue.mark_starting(id1)
        fresh_queue.mark_printing(id1)
        fresh_queue.submit(file_name="queued.gcode", submitted_by="test")

        result = queue_summary()
        assert result["success"] is True
        assert result["total"] == 2
        assert result["pending"] == 1
        assert result["active"] == 1
        assert "queued" in result["counts"]
        assert "printing" in result["counts"]

    def test_dispatch_blocked_when_jobs_queued_and_no_printers(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_registry = PrinterRegistry()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_registry", fresh_registry)

        fresh_queue.submit(file_name="queued.gcode", submitted_by="test")
        result = queue_summary()
        assert result["success"] is True
        assert result["dispatch_blocked"] is True
        assert "no printers are registered" in (result["dispatch_block_reason"] or "").lower()


# ---------------------------------------------------------------------------
# cancel_queued_job()
# ---------------------------------------------------------------------------

class TestCancelJob:
    """Tests for the cancel_queued_job MCP tool."""

    def test_cancel_queued_job(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        job_id = fresh_queue.submit(file_name="cancel_me.gcode", submitted_by="test")
        result = server_cancel_queued_job(job_id)
        assert result["success"] is True
        assert result["job"]["status"] == "cancelled"

        # Verify event was published
        events = fresh_bus.recent_events()
        assert any(e.type == EventType.JOB_CANCELLED for e in events)

    @pytest.mark.parametrize(
        "advance_to",
        ["starting", "printing", "paused"],
    )
    def test_refuses_a_job_already_at_the_printer(self, monkeypatch, advance_to):
        """The queue must not claim it stopped a print it cannot reach.

        ``cancel_queued_job`` is queue bookkeeping — it makes no adapter
        call.  The state machine still permits STARTING/PRINTING/PAUSED ->
        CANCELLED, so without an explicit guard the row reads "cancelled"
        while the machine keeps extruding.  Stopping the hardware is
        ``cancel_print``'s job, and the refusal has to say so.
        """
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        job_id = fresh_queue.submit(file_name="active.gcode", submitted_by="test")
        fresh_queue.mark_starting(job_id)
        if advance_to in ("printing", "paused"):
            fresh_queue.mark_printing(job_id)
        if advance_to == "paused":
            fresh_queue.mark_paused(job_id)

        result = server_cancel_queued_job(job_id)

        assert result["success"] is False
        assert result["error"]["code"] == "PRINT_IN_PROGRESS"
        assert "cancel_print" in result["error"]["message"]

        # The row is untouched — the queue still agrees with the machine.
        assert fresh_queue.get_job(job_id).status.value == advance_to
        assert not any(
            e.type == EventType.JOB_CANCELLED for e in fresh_bus.recent_events()
        )

    def test_cancel_not_found(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        result = server_cancel_queued_job("nonexistent-id")
        assert result["success"] is False
        assert result["error"]["code"] == "NOT_FOUND"

    def test_cancel_already_completed(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        job_id = fresh_queue.submit(file_name="done.gcode", submitted_by="test")
        fresh_queue.mark_starting(job_id)
        fresh_queue.mark_printing(job_id)
        fresh_queue.mark_completed(job_id)

        result = server_cancel_queued_job(job_id)
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_STATE"

    def test_cancel_already_cancelled(self, monkeypatch):
        import kiln.server as mod

        fresh_queue = PrintQueue()
        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_queue", fresh_queue)
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        job_id = fresh_queue.submit(file_name="twice.gcode", submitted_by="test")
        fresh_queue.cancel(job_id)

        result = server_cancel_queued_job(job_id)
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_STATE"


# ---------------------------------------------------------------------------
# recent_events()
# ---------------------------------------------------------------------------

class TestRecentEvents:
    """Tests for the recent_events MCP tool."""

    def test_empty_bus(self, monkeypatch):
        import kiln.server as mod

        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        result = recent_events()
        assert result["success"] is True
        assert result["events"] == []
        assert result["count"] == 0

    def test_after_publishing_events(self, monkeypatch):
        import kiln.server as mod
        from kiln.events import Event

        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        fresh_bus.publish(Event(
            type=EventType.PRINT_STARTED,
            data={"file": "benchy.gcode"},
            source="test",
        ))
        fresh_bus.publish(Event(
            type=EventType.PRINT_COMPLETED,
            data={"file": "benchy.gcode"},
            source="test",
        ))

        result = recent_events()
        assert result["success"] is True
        assert result["count"] == 2
        # Events are returned newest first
        assert result["events"][0]["type"] == "print.completed"
        assert result["events"][1]["type"] == "print.started"

    def test_limit_parameter(self, monkeypatch):
        import kiln.server as mod
        from kiln.events import Event

        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        for i in range(10):
            fresh_bus.publish(Event(
                type=EventType.PRINT_PROGRESS,
                data={"progress": i * 10},
                source="test",
            ))

        result = recent_events(limit=3)
        assert result["success"] is True
        assert result["count"] == 3

    def test_limit_capped_at_100(self, monkeypatch):
        """Limit is capped at 100 even if larger value is requested."""
        import kiln.server as mod

        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        # Just verify the function doesn't error with a high limit
        result = recent_events(limit=200)
        assert result["success"] is True
        # With empty bus the count should be 0
        assert result["count"] == 0

    def test_limit_capped_at_1_minimum(self, monkeypatch):
        """Limit is at least 1 even if 0 or negative is requested."""
        import kiln.server as mod
        from kiln.events import Event

        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        fresh_bus.publish(Event(
            type=EventType.PRINT_STARTED,
            data={},
            source="test",
        ))

        result = recent_events(limit=0)
        assert result["success"] is True
        assert result["count"] == 1

    def test_event_data_structure(self, monkeypatch):
        """Each event in the response has the expected keys."""
        import kiln.server as mod
        from kiln.events import Event

        fresh_bus = EventBus()
        monkeypatch.setattr(mod, "_event_bus", fresh_bus)

        fresh_bus.publish(Event(
            type=EventType.JOB_CANCELLED,
            data={"job_id": "abc123"},
            source="mcp",
        ))

        result = recent_events()
        assert result["count"] == 1
        event = result["events"][0]
        assert "type" in event
        assert "data" in event
        assert "timestamp" in event
        assert "source" in event
        assert event["data"]["job_id"] == "abc123"


# ---------------------------------------------------------------------------
# _get_thingiverse() tests
# ---------------------------------------------------------------------------

class TestGetThingiverse:
    """Tests for the _get_thingiverse lazy-initialization function."""

    def test_missing_token(self, monkeypatch):
        import kiln.server as mod

        monkeypatch.setattr(mod, "_thingiverse", None)
        monkeypatch.setattr(mod, "_THINGIVERSE_TOKEN", "")

        with pytest.raises(RuntimeError, match="KILN_THINGIVERSE_TOKEN"):
            mod._get_thingiverse()

    def test_creates_client_with_token(self, monkeypatch):
        import kiln.server as mod

        monkeypatch.setattr(mod, "_thingiverse", None)
        monkeypatch.setattr(mod, "_THINGIVERSE_TOKEN", "test-token-xyz")

        client = mod._get_thingiverse()
        assert isinstance(client, ThingiverseClient)
        assert client._token == "test-token-xyz"
        # Clean up
        monkeypatch.setattr(mod, "_thingiverse", None)

    def test_returns_cached_client(self, monkeypatch):
        import kiln.server as mod

        mock_client = MagicMock(spec=ThingiverseClient)
        monkeypatch.setattr(mod, "_thingiverse", mock_client)

        result = mod._get_thingiverse()
        assert result is mock_client


# ---------------------------------------------------------------------------
# search_models()
# ---------------------------------------------------------------------------

class TestSearchModels:
    """``search_models`` is the one model search (tests/test_one_model_search.py
    holds its cases); here, that a connected Thingiverse is one of the sites
    it searches and a missing one is never a refusal."""

    @staticmethod
    def _only_thingiverse(monkeypatch, summaries, *, fails=False):
        import kiln.server as mod
        from kiln import model_search
        from kiln.marketplaces import MarketplaceRegistry
        from kiln.marketplaces.base import MarketplaceAdapter, MarketplaceError, ModelSummary

        class Site(MarketplaceAdapter):
            name = "thingiverse"
            display_name = "Thingiverse"

            def search(self, query, *, page=1, per_page=10, sort="relevant"):
                if fails:
                    raise MarketplaceError("rate limit")
                return [ModelSummary(id=str(i), name=n, url=f"/t/{i}", creator="u", source="thingiverse")
                        for i, n in enumerate(summaries, start=1)]

            def get_details(self, model_id):
                raise NotImplementedError

            def get_files(self, model_id):
                raise NotImplementedError

            def download_file(self, file_id, dest_dir, *, file_name=None):
                raise NotImplementedError

        registry = MarketplaceRegistry()
        registry.register(Site())
        monkeypatch.setattr(mod, "_marketplace_registry", registry)
        monkeypatch.setattr(mod, "_init_marketplace_registry", lambda: None)
        monkeypatch.setattr(model_search, "_kiln_search_door", lambda: None)

    def test_success(self, monkeypatch):
        self._only_thingiverse(monkeypatch, ["Benchy", "Cube"])
        result = search_models("benchy")
        assert result["success"] is True
        assert result["count"] == 2
        assert result["query"] == "benchy"
        assert result["models"][0]["name"] == "Benchy"
        assert result["searched"] == ["thingiverse"]

    def test_empty_results(self, monkeypatch):
        self._only_thingiverse(monkeypatch, [])
        result = search_models("noresults")
        assert result["success"] is True
        assert result["count"] == 0

    def test_api_error(self, monkeypatch):
        self._only_thingiverse(monkeypatch, [], fails=True)
        result = search_models("test")
        assert result["success"] is False
        assert result["error"]["code"] == "SEARCH_UNAVAILABLE"

    def test_missing_token(self, monkeypatch):
        import kiln.server as mod
        from kiln import model_search
        from kiln.marketplaces import MarketplaceRegistry

        monkeypatch.setattr(mod, "_marketplace_registry", MarketplaceRegistry())
        monkeypatch.setattr(mod, "_init_marketplace_registry", lambda: None)
        monkeypatch.setattr(model_search, "_kiln_search_door", lambda: None)

        result = search_models("test")
        assert result["success"] is False
        assert result["error"]["code"] == "NO_MODEL_SOURCES"
        assert "KILN_THINGIVERSE_TOKEN" not in result["error"]["message"]


# ---------------------------------------------------------------------------
# model_details()
# ---------------------------------------------------------------------------

class TestModelDetails:
    """Tests for the model_details MCP tool."""

    @patch("kiln.server._get_thingiverse")
    def test_success(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.get_thing.return_value = ThingDetail(
            id=123, name="Benchy", url="/t/123", creator="user",
            description="A boat", tags=["benchy"],
        )
        mock_get_tv.return_value = client

        result = model_details(123)
        assert result["success"] is True
        assert result["model"]["name"] == "Benchy"
        assert result["model"]["description"] == "A boat"

    @patch("kiln.server._get_thingiverse")
    def test_not_found(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.get_thing.side_effect = ThingiverseNotFoundError("not found")
        mock_get_tv.return_value = client

        result = model_details(999)
        assert result["success"] is False
        assert result["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# model_files()
# ---------------------------------------------------------------------------

class TestModelFiles:
    """Tests for the model_files MCP tool."""

    @patch("kiln.server._get_thingiverse")
    def test_success(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.get_files.return_value = [
            TvFile(id=10, name="model.stl", size_bytes=5000, download_url="/dl"),
        ]
        mock_get_tv.return_value = client

        result = model_files(123)
        assert result["success"] is True
        assert result["count"] == 1
        assert result["files"][0]["name"] == "model.stl"
        assert result["thing_id"] == 123

    @patch("kiln.server._get_thingiverse")
    def test_not_found(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.get_files.side_effect = ThingiverseNotFoundError("not found")
        mock_get_tv.return_value = client

        result = model_files(999)
        assert result["success"] is False
        assert result["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# download_model()
# ---------------------------------------------------------------------------

class TestDownloadModel:
    """Tests for the download_model MCP tool."""

    @patch("kiln.server._get_thingiverse")
    def test_success(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.download_file.return_value = "/tmp/kiln_downloads/model.stl"
        mock_get_tv.return_value = client

        result = download_model(10)
        assert result["success"] is True
        assert result["local_path"] == "/tmp/kiln_downloads/model.stl"
        assert result["file_id"] == 10

    @patch("kiln.server._get_thingiverse")
    def test_custom_dest_and_name(self, mock_get_tv, tmp_path):
        dest = str(tmp_path / "custom")
        client = MagicMock(spec=ThingiverseClient)
        client.download_file.return_value = f"{dest}/custom.stl"
        mock_get_tv.return_value = client

        result = download_model(10, dest_dir=dest, file_name="custom.stl")
        assert result["success"] is True
        client.download_file.assert_called_once_with(
            10, dest, file_name="custom.stl",
        )

    @patch("kiln.server._get_thingiverse")
    def test_not_found(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.download_file.side_effect = ThingiverseNotFoundError("not found")
        mock_get_tv.return_value = client

        result = download_model(999)
        assert result["success"] is False
        assert result["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------------------
# browse_models()
# ---------------------------------------------------------------------------

class TestBrowseModels:
    """Tests for the browse_models MCP tool."""

    @patch("kiln.server._get_thingiverse")
    def test_popular(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.popular.return_value = [
            ThingSummary(id=1, name="Hot", url="/t/1", creator="u"),
        ]
        mock_get_tv.return_value = client

        result = browse_models("popular")
        assert result["success"] is True
        assert result["browse_type"] == "popular"
        assert result["count"] == 1

    @patch("kiln.server._get_thingiverse")
    def test_newest(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.newest.return_value = []
        mock_get_tv.return_value = client

        result = browse_models("newest")
        assert result["success"] is True
        assert result["browse_type"] == "newest"

    @patch("kiln.server._get_thingiverse")
    def test_featured(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.featured.return_value = []
        mock_get_tv.return_value = client

        result = browse_models("featured")
        assert result["success"] is True
        assert result["browse_type"] == "featured"

    @patch("kiln.server._get_thingiverse")
    def test_by_category(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.category_things.return_value = [
            ThingSummary(id=5, name="Art", url="/t/5", creator="u"),
        ]
        mock_get_tv.return_value = client

        result = browse_models(category="art")
        assert result["success"] is True
        assert result["browse_type"] == "category:art"
        client.category_things.assert_called_once_with(
            "art", page=1, per_page=10,
        )

    def test_invalid_browse_type(self, monkeypatch):
        import kiln.server as mod
        mock_client = MagicMock(spec=ThingiverseClient)
        monkeypatch.setattr(mod, "_thingiverse", mock_client)

        result = browse_models("invalid")
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_ARGS"


# ---------------------------------------------------------------------------
# list_model_categories()
# ---------------------------------------------------------------------------

class TestListModelCategories:
    """Tests for the list_model_categories MCP tool."""

    @patch("kiln.server._get_thingiverse")
    def test_success(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.list_categories.return_value = [
            TvCategory(name="Art", slug="art", url="/cat/art", count=100),
            TvCategory(name="Tools", slug="tools", url="/cat/tools", count=50),
        ]
        mock_get_tv.return_value = client

        result = list_model_categories()
        assert result["success"] is True
        assert result["count"] == 2
        assert result["categories"][0]["name"] == "Art"

    @patch("kiln.server._get_thingiverse")
    def test_api_error(self, mock_get_tv):
        client = MagicMock(spec=ThingiverseClient)
        client.list_categories.side_effect = ThingiverseError("timeout")
        mock_get_tv.return_value = client

        result = list_model_categories()
        assert result["success"] is False


# ---------------------------------------------------------------------------
# get_speed_profile()
# ---------------------------------------------------------------------------


class TestGetSpeedProfile:
    """Tests for the get_speed_profile MCP tool (Bambu-only)."""

    @patch("kiln.server._get_adapter")
    def test_returns_current_profile(self, mock_get_adapter):
        adapter = MagicMock(spec=BambuAdapter)
        adapter.get_speed_profile.return_value = {
            "level": 2,
            "name": "standard",
            "speed_magnitude": 100,
        }
        mock_get_adapter.return_value = adapter

        result = get_speed_profile()
        assert result["success"] is True
        assert result["level"] == 2
        assert result["name"] == "standard"
        assert result["speed_magnitude"] == 100

    @patch("kiln.server._get_adapter")
    def test_unsupported_printer_returns_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        # OctoPrintAdapter does not have get_speed_profile
        del adapter.get_speed_profile
        mock_get_adapter.return_value = adapter

        result = get_speed_profile()
        assert result["success"] is False
        assert result["error"]["code"] == "UNSUPPORTED"
        assert "Bambu" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = MagicMock(spec=BambuAdapter)
        adapter.get_speed_profile.side_effect = PrinterError("MQTT timeout")
        mock_get_adapter.return_value = adapter

        result = get_speed_profile()
        assert result["success"] is False
        assert "MQTT timeout" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_runtime_error(self, mock_get_adapter):
        mock_get_adapter.side_effect = RuntimeError("not configured")

        result = get_speed_profile()
        assert result["success"] is False
        assert "not configured" in result["error"]["message"]


# ---------------------------------------------------------------------------
# get_bed_mesh()
# ---------------------------------------------------------------------------


class TestGetBedMesh:
    """Tests for the get_bed_mesh MCP tool (OctoPrint / Moonraker)."""

    @patch("kiln.server._get_adapter")
    def test_returns_mesh_data(self, mock_get_adapter):
        adapter = MagicMock(spec=MoonrakerAdapter)
        adapter.get_bed_mesh.return_value = {
            "probed_matrix": [[0.1, 0.2], [0.0, -0.1]],
            "mesh_min": [10.0, 10.0],
            "mesh_max": [200.0, 200.0],
            "variance": 0.05,
        }
        mock_get_adapter.return_value = adapter

        result = get_bed_mesh()
        assert result["success"] is True
        assert result["probed_matrix"] == [[0.1, 0.2], [0.0, -0.1]]
        assert result["variance"] == 0.05

    @patch("kiln.server._get_adapter")
    def test_unsupported_returns_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_bed_mesh.return_value = None
        mock_get_adapter.return_value = adapter

        result = get_bed_mesh()
        assert result["success"] is False
        assert result["error"]["code"] == "UNSUPPORTED"
        assert "G29" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = MagicMock(spec=MoonrakerAdapter)
        adapter.get_bed_mesh.side_effect = PrinterError("connection refused")
        mock_get_adapter.return_value = adapter

        result = get_bed_mesh()
        assert result["success"] is False
        assert "connection refused" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_runtime_error(self, mock_get_adapter):
        mock_get_adapter.side_effect = RuntimeError("env not set")

        result = get_bed_mesh()
        assert result["success"] is False
        assert "env not set" in result["error"]["message"]


# ---------------------------------------------------------------------------
# get_filament_status()
# ---------------------------------------------------------------------------


class TestGetFilamentStatus:
    """Tests for the get_filament_status MCP tool (OctoPrint / Moonraker)."""

    @patch("kiln.server._get_adapter")
    def test_returns_filament_status(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_filament_status.return_value = {
            "detected": True,
            "sensor_enabled": True,
        }
        mock_get_adapter.return_value = adapter

        result = get_filament_status()
        assert result["success"] is True
        assert result["detected"] is True
        assert result["sensor_enabled"] is True

    @patch("kiln.server._get_adapter")
    def test_unsupported_suggests_ams_status(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_filament_status.return_value = None
        mock_get_adapter.return_value = adapter

        result = get_filament_status()
        assert result["success"] is False
        assert result["error"]["code"] == "UNSUPPORTED"
        assert "ams_status" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_filament_status.side_effect = PrinterError("sensor fault")
        mock_get_adapter.return_value = adapter

        result = get_filament_status()
        assert result["success"] is False
        assert "sensor fault" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_runtime_error(self, mock_get_adapter):
        mock_get_adapter.side_effect = RuntimeError("missing config")

        result = get_filament_status()
        assert result["success"] is False
        assert "missing config" in result["error"]["message"]


# ---------------------------------------------------------------------------
# cfs_status()
# ---------------------------------------------------------------------------


class TestCfsStatus:
    """Tests for the cfs_status MCP tool (Creality / Moonraker)."""

    @patch("kiln.server._get_adapter")
    def test_returns_cfs_status(self, mock_get_adapter):
        adapter = MagicMock()
        adapter.get_cfs_status.return_value = {
            "detected": True,
            "hardware_unverified": True,
            "active_slot_control_supported": False,
            "candidate_objects": ["cfs"],
            "candidate_commands": ["CFS_LOAD"],
            "slots": [{"slot": 0, "material": "PLA"}],
            "slot_count": 1,
            "warnings": ["read-only"],
        }
        mock_get_adapter.return_value = adapter

        result = cfs_status()
        assert result["success"] is True
        assert result["detected"] is True
        assert result["hardware_unverified"] is True
        assert result["active_slot_control_supported"] is False
        assert result["slots"][0]["material"] == "PLA"

    @patch("kiln.server._get_adapter")
    def test_unsupported_returns_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        mock_get_adapter.return_value = adapter

        result = cfs_status()
        assert result["success"] is False
        assert result["error"]["code"] == "UNSUPPORTED"
        assert "Creality" in result["error"]["message"]


# ---------------------------------------------------------------------------
# get_tool_position()
# ---------------------------------------------------------------------------


class TestGetToolPosition:
    """Tests for the get_tool_position MCP tool (Moonraker / Serial)."""

    @patch("kiln.server._get_adapter")
    def test_returns_xyz_position(self, mock_get_adapter):
        adapter = MagicMock(spec=MoonrakerAdapter)
        adapter.get_tool_position.return_value = {
            "x": 120.5,
            "y": 80.3,
            "z": 0.2,
        }
        mock_get_adapter.return_value = adapter

        result = get_tool_position()
        assert result["success"] is True
        assert result["position"]["x"] == 120.5
        assert result["position"]["y"] == 80.3
        assert result["position"]["z"] == 0.2

    @patch("kiln.server._get_adapter")
    def test_unsupported_returns_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        adapter.get_tool_position.return_value = None
        mock_get_adapter.return_value = adapter

        result = get_tool_position()
        assert result["success"] is False
        assert result["error"]["code"] == "UNSUPPORTED"
        assert "printer_status" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_includes_extruder_position(self, mock_get_adapter):
        adapter = MagicMock(spec=MoonrakerAdapter)
        adapter.get_tool_position.return_value = {
            "x": 0.0,
            "y": 0.0,
            "z": 10.0,
            "e": 5.2,
        }
        mock_get_adapter.return_value = adapter

        result = get_tool_position()
        assert result["success"] is True
        assert result["position"]["e"] == 5.2

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = MagicMock(spec=MoonrakerAdapter)
        adapter.get_tool_position.side_effect = PrinterError("homing required")
        mock_get_adapter.return_value = adapter

        result = get_tool_position()
        assert result["success"] is False
        assert "homing required" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_runtime_error(self, mock_get_adapter):
        mock_get_adapter.side_effect = RuntimeError("env not set")

        result = get_tool_position()
        assert result["success"] is False
        assert "env not set" in result["error"]["message"]


# ---------------------------------------------------------------------------
# wrap_gcode_as_3mf()
# ---------------------------------------------------------------------------


class TestWrapGcodeAs3mf:
    """Tests for the wrap_gcode_as_3mf MCP tool (Bambu-only)."""

    @patch("kiln.server._get_adapter")
    def test_wraps_gcode_successfully(self, mock_get_adapter):
        adapter = MagicMock(spec=BambuAdapter)
        adapter.wrap_gcode_as_3mf.return_value = "/tmp/output.3mf"
        mock_get_adapter.return_value = adapter

        result = wrap_gcode_as_3mf(
            gcode_path="/tmp/test.gcode",
            hotend_temp=210,
            bed_temp=60,
            filament_type="PLA",
        )
        assert result["success"] is True
        assert result["output_path"] == "/tmp/output.3mf"
        assert result["gcode_path"] == "/tmp/test.gcode"
        assert result["filament_type"] == "PLA"

        adapter.wrap_gcode_as_3mf.assert_called_once_with(
            "/tmp/test.gcode",
            hotend_temp=210,
            bed_temp=60,
            filament_type="PLA",
            source_3mf_path=None,
            num_filaments=1,
            filament_colors=None,
            filament_types=None,
            stl_paths=None,
            resume_mode=False,
            bed_type=None,
        )

    @patch("kiln.server._get_adapter")
    def test_an_stl_without_a_thumbnail_still_reaches_the_builder(
        self, mock_get_adapter, tmp_path
    ):
        adapter = MagicMock(spec=BambuAdapter)
        out = tmp_path / "output.3mf"
        out.write_bytes(b"")
        adapter.wrap_gcode_as_3mf.return_value = str(out)
        mock_get_adapter.return_value = adapter
        stl = tmp_path / "part.stl"
        stl.write_text("solid s\nendsolid s\n")

        wrap_gcode_as_3mf(gcode_path="/tmp/test.gcode", stl_path=str(stl))

        _, kwargs = adapter.wrap_gcode_as_3mf.call_args
        assert kwargs["stl_paths"] == [str(stl)]

    @patch("kiln.server._get_adapter")
    def test_a_supplied_thumbnail_outranks_a_generated_one(
        self, mock_get_adapter, tmp_path
    ):
        """The caller's own image must not be silently discarded.

        The injection below the builder call only fills slots the archive
        does not already have.  Once the builder learned to render a
        preview from ``stl_path``, it filled all seven of them first — so
        a caller who passed BOTH got our render and never their picture,
        with nothing logged.  Passing both is the case to pin.
        """
        adapter = MagicMock(spec=BambuAdapter)
        out = tmp_path / "output.3mf"
        out.write_bytes(b"")
        adapter.wrap_gcode_as_3mf.return_value = str(out)
        mock_get_adapter.return_value = adapter
        stl = tmp_path / "part.stl"
        stl.write_text("solid s\nendsolid s\n")
        thumb = tmp_path / "mine.png"
        thumb.write_bytes(b"\x89PNG\r\n\x1a\n")

        wrap_gcode_as_3mf(
            gcode_path="/tmp/test.gcode",
            stl_path=str(stl),
            thumbnail_path=str(thumb),
        )

        _, kwargs = adapter.wrap_gcode_as_3mf.call_args
        assert kwargs["stl_paths"] is None, (
            "the builder rendered a preview over the caller's own thumbnail"
        )

    @patch("kiln.server._get_adapter")
    def test_a_missing_thumbnail_file_falls_back_to_rendering(
        self, mock_get_adapter, tmp_path
    ):
        """A path that is not a file cannot outrank anything."""
        adapter = MagicMock(spec=BambuAdapter)
        out = tmp_path / "output.3mf"
        out.write_bytes(b"")
        adapter.wrap_gcode_as_3mf.return_value = str(out)
        mock_get_adapter.return_value = adapter
        stl = tmp_path / "part.stl"
        stl.write_text("solid s\nendsolid s\n")

        wrap_gcode_as_3mf(
            gcode_path="/tmp/test.gcode",
            stl_path=str(stl),
            thumbnail_path=str(tmp_path / "nope.png"),
        )

        _, kwargs = adapter.wrap_gcode_as_3mf.call_args
        assert kwargs["stl_paths"] == [str(stl)]

    @patch("kiln.server._get_adapter")
    def test_unsupported_printer_returns_error(self, mock_get_adapter):
        adapter = MagicMock(spec=OctoPrintAdapter)
        # OctoPrintAdapter does not have wrap_gcode_as_3mf
        del adapter.wrap_gcode_as_3mf
        mock_get_adapter.return_value = adapter

        result = wrap_gcode_as_3mf(gcode_path="/tmp/test.gcode")
        assert result["success"] is False
        assert result["error"]["code"] == "UNSUPPORTED"
        assert "upload_file" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_file_not_found(self, mock_get_adapter):
        adapter = MagicMock(spec=BambuAdapter)
        adapter.wrap_gcode_as_3mf.side_effect = FileNotFoundError(
            "/tmp/missing.gcode"
        )
        mock_get_adapter.return_value = adapter

        result = wrap_gcode_as_3mf(gcode_path="/tmp/missing.gcode")
        assert result["success"] is False
        assert "couldn't find that g-code file" in result["error"]["message"].lower()

    @patch("kiln.server._get_adapter")
    def test_invalid_gcode(self, mock_get_adapter):
        adapter = MagicMock(spec=BambuAdapter)
        adapter.wrap_gcode_as_3mf.side_effect = ValueError(
            "Missing relative E distances"
        )
        mock_get_adapter.return_value = adapter

        result = wrap_gcode_as_3mf(gcode_path="/tmp/bad.gcode")
        assert result["success"] is False
        assert "can't use this G-code" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_printer_error(self, mock_get_adapter):
        adapter = MagicMock(spec=BambuAdapter)
        adapter.wrap_gcode_as_3mf.side_effect = PrinterError("3MF generation failed")
        mock_get_adapter.return_value = adapter

        result = wrap_gcode_as_3mf(gcode_path="/tmp/test.gcode")
        assert result["success"] is False
        assert "3MF generation failed" in result["error"]["message"]

    @patch("kiln.server._get_adapter")
    def test_with_source_3mf(self, mock_get_adapter):
        adapter = MagicMock(spec=BambuAdapter)
        adapter.wrap_gcode_as_3mf.return_value = "/tmp/output.3mf"
        mock_get_adapter.return_value = adapter

        result = wrap_gcode_as_3mf(
            gcode_path="/tmp/test.gcode",
            source_3mf_path="/tmp/source.3mf",
        )
        assert result["success"] is True
        # Omitted settings reach the adapter as None: the file's own type
        # and temperatures are read there, never a forced PLA at 220/65.
        adapter.wrap_gcode_as_3mf.assert_called_once_with(
            "/tmp/test.gcode",
            hotend_temp=None,
            bed_temp=None,
            filament_type=None,
            source_3mf_path="/tmp/source.3mf",
            num_filaments=1,
            filament_colors=None,
            filament_types=None,
            stl_paths=None,
            resume_mode=False,
            bed_type=None,
        )

    @patch("kiln.server._get_adapter")
    def test_runtime_error(self, mock_get_adapter):
        mock_get_adapter.side_effect = RuntimeError("not configured")

        result = wrap_gcode_as_3mf(gcode_path="/tmp/test.gcode")
        assert result["success"] is False
        assert "not configured" in result["error"]["message"]


# ---------------------------------------------------------------------------
# reslice_with_overrides
# ---------------------------------------------------------------------------


class TestMapPrinterHintToProfileId:
    """Direct unit tests for the slice-profile hint resolver.

    Every Bambu model Kiln ships a slicer profile for must resolve from a
    free-form hint, including the canonical id.
    """

    def test_a2l_hints_resolve(self):
        from kiln.server import _map_printer_hint_to_profile_id as m

        assert m("bambu_a2l") == "bambu_a2l"
        assert m("a2l") == "bambu_a2l"
        assert m("A2L") == "bambu_a2l"
        assert m("A2L Combo") == "bambu_a2l"
        assert m("Bambu Lab A2L") == "bambu_a2l"

    def test_a2l_does_not_shadow_siblings(self):
        from kiln.server import _map_printer_hint_to_profile_id as m

        # "a2l" shares no substring with the a1 / x1 / p1 branches,
        # so adding it must not perturb their resolution.
        assert m("a1") == "bambu_a1"
        assert m("bambu_a1") == "bambu_a1"
        assert m("p2s") == "bambu_p2s"
        assert m("x1e") == "bambu_x1e"

    def test_h2s_hints_resolve(self):
        from kiln.server import _map_printer_hint_to_profile_id as m

        assert m("bambu_h2s") == "bambu_h2s"
        assert m("h2s") == "bambu_h2s"
        assert m("H2S") == "bambu_h2s"
        assert m("Bambu Lab H2S") == "bambu_h2s"

    def test_h2s_does_not_shadow_siblings(self):
        from kiln.server import _map_printer_hint_to_profile_id as m

        # "h2s" shares no substring with the a1 / x1 / p1 / p2s / a2l
        # branches, so adding it must not perturb their resolution.
        assert m("a1") == "bambu_a1"
        assert m("p1s") == "bambu_p1s"
        assert m("p2s") == "bambu_p2s"
        assert m("a2l") == "bambu_a2l"
        assert m("x1e") == "bambu_x1e"


class TestResliceWithOverrides:
    """Tests for the reslice_with_overrides MCP tool.

    Covers: basic overrides, no overrides, invalid JSON, missing file,
    unsupported format, slicer not found, temperature safety validation.
    """

    @patch("kiln.server._check_auth", return_value=None)
    @patch("kiln.slicer_profiles.resolve_slicer_profile")
    @patch("kiln.server._map_printer_hint_to_profile_id", return_value="prusa_mini")
    def test_reslice_basic_overrides(
        self, mock_map, mock_resolve, mock_auth, tmp_path
    ):
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")
        mock_resolve.return_value = "/tmp/merged_profile.ini"

        from kiln.slicer import SliceResult

        with patch("kiln.slicer.slice_file") as mock_slice:
            mock_slice.return_value = SliceResult(
                success=True,
                output_path=str(tmp_path / "model.gcode"),
                slicer="prusa-slicer",
                message="Sliced",
            )
            result = reslice_with_overrides(
                input_path=str(stl),
                printer_id="prusa_mini",
                overrides=json.dumps({"brim_width": "8", "fill_density": "25%"}),
            )

        assert result["success"] is True
        assert result["applied_overrides"] == {"brim_width": "8", "fill_density": "25%"}
        assert result["printer_id"] == "prusa_mini"
        mock_resolve.assert_called_once_with(
            "prusa_mini",
            overrides={"brim_width": "8", "fill_density": "25%"},
            printer_name=None,
        )

    @patch("kiln.server._check_auth", return_value=None)
    @patch("kiln.slicer_profiles.resolve_slicer_profile")
    @patch("kiln.server._map_printer_hint_to_profile_id", return_value="prusa_mini")
    def test_reslice_no_overrides(
        self, mock_map, mock_resolve, mock_auth, tmp_path
    ):
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")
        mock_resolve.return_value = "/tmp/profile.ini"

        from kiln.slicer import SliceResult

        with patch("kiln.slicer.slice_file") as mock_slice:
            mock_slice.return_value = SliceResult(
                success=True,
                output_path=str(tmp_path / "model.gcode"),
                slicer="prusa-slicer",
                message="Sliced",
            )
            result = reslice_with_overrides(
                input_path=str(stl),
                printer_id="prusa_mini",
            )

        assert result["success"] is True
        assert "applied_overrides" not in result
        # With no overrides, resolve_slicer_profile is called with overrides=None
        mock_resolve.assert_called_once_with("prusa_mini", overrides=None, printer_name=None)

    @patch("kiln.server._check_auth", return_value=None)
    def test_reslice_invalid_json_overrides(self, mock_auth, tmp_path):
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")

        result = reslice_with_overrides(
            input_path=str(stl),
            overrides="not valid json{{{",
        )
        assert result["success"] is False
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "overrides" in result["error"]["message"]
        assert "not valid JSON" in result["error"]["message"]

    @patch("kiln.server._check_auth", return_value=None)
    def test_reslice_invalid_input_path(self, mock_auth):
        result = reslice_with_overrides(
            input_path="/nonexistent/model.stl",
        )
        assert result["success"] is False
        assert result["error"]["code"] == "FILE_NOT_FOUND"

    @patch("kiln.server._check_auth", return_value=None)
    def test_reslice_unsupported_format(self, mock_auth, tmp_path):
        txt = tmp_path / "readme.txt"
        txt.write_text("not a model")

        result = reslice_with_overrides(input_path=str(txt))
        assert result["success"] is False
        assert result["error"]["code"] == "UNSUPPORTED_FORMAT"
        assert ".txt" in result["error"]["message"]

    @patch("kiln.server._check_auth", return_value=None)
    @patch("kiln.server._map_printer_hint_to_profile_id", return_value=None)
    def test_reslice_slicer_not_found(self, mock_map, mock_auth, tmp_path):
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")

        from kiln.slicer import SlicerNotFoundError

        with patch("kiln.slicer.slice_file") as mock_slice:
            mock_slice.side_effect = SlicerNotFoundError("No slicer is installed where Kiln can find it.")
            result = reslice_with_overrides(input_path=str(stl))

        assert result["success"] is False
        assert result["error"]["code"] == "SLICER_NOT_FOUND"
        assert result["error"]["message"] == (
            "Kiln couldn't reslice the model: No slicer is installed where Kiln can find it."
        )

    @patch("kiln.server._check_auth", return_value=None)
    @patch("kiln.slicer_profiles.validate_profile_for_printer")
    @patch("kiln.slicer_profiles.resolve_slicer_profile")
    @patch("kiln.server._map_printer_hint_to_profile_id", return_value="bambu_a1")
    @patch("kiln.server._PRINTER_MODEL", "bambu_a1")
    def test_reslice_with_temperature_validation(
        self, mock_map, mock_resolve, mock_validate, mock_auth, tmp_path
    ):
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")
        mock_resolve.return_value = "/tmp/merged.ini"
        mock_validate.return_value = {
            "compatible": False,
            "warnings": [],
            "errors": ["Profile hotend temp temperature=350°C exceeds max 300°C."],
        }

        from kiln.slicer import SliceResult

        with patch("kiln.slicer.slice_file") as mock_slice:
            mock_slice.return_value = SliceResult(
                success=True,
                output_path=str(tmp_path / "model.gcode"),
                slicer="prusa-slicer",
                message="Sliced",
            )
            result = reslice_with_overrides(
                input_path=str(stl),
                printer_id="bambu_a1",
                overrides=json.dumps({"temperature": "350"}),
            )

        assert result["success"] is True
        assert "profile_validation" in result
        assert "profile_validation_warning" in result
        assert "unsafe" in result["profile_validation_warning"].lower()
        # The check reads the file about to be sliced, the override in it: a
        # check of the bundled profile could never see the 350 it warns about.
        # (That file also carries what every profile Kiln writes states, such
        # as the wall mode, so the override is looked up rather than matched.)
        mock_validate.assert_called_once()
        args, kwargs = mock_validate.call_args
        assert args == ("bambu_a1", "bambu_a1")
        assert kwargs["settings"]["temperature"] == "350"


# ---------------------------------------------------------------------------
# TestRotateModel — MCP tool tests
# ---------------------------------------------------------------------------


class TestRotateModel:
    """Tests for the rotate_model MCP tool.

    Covers STL rotation, 3MF rotation, error cases, and default paths.
    """

    @staticmethod
    def _make_stl(path: str) -> str:
        """Create a minimal binary STL with one triangle."""
        with open(path, "wb") as f:
            f.write(b"\x00" * 80)  # header
            f.write(struct.pack("<I", 1))  # 1 triangle
            f.write(struct.pack("<fff", 0, 0, 1))  # normal
            f.write(struct.pack("<fff", 0, 0, 0))  # v1
            f.write(struct.pack("<fff", 1, 0, 0))  # v2
            f.write(struct.pack("<fff", 0, 1, 0))  # v3
            f.write(struct.pack("<H", 0))  # attribute
        return path

    @staticmethod
    def _make_3mf(path: str) -> str:
        """Create a minimal valid 3MF with one build item."""
        ns = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
        model_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<model xmlns="{ns}" unit="millimeter">'
            "<resources>"
            '<object id="1" type="model">'
            "<mesh>"
            "<vertices>"
            '<vertex x="0" y="0" z="0"/>'
            '<vertex x="1" y="0" z="0"/>'
            '<vertex x="0" y="1" z="0"/>'
            "</vertices>"
            "<triangles>"
            '<triangle v1="0" v2="1" v3="2"/>'
            "</triangles>"
            "</mesh>"
            "</object>"
            "</resources>"
            '<build><item objectid="1"/></build>'
            "</model>"
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", model_xml)
        return path

    def test_rotate_stl_z_axis(self, tmp_path):
        stl = self._make_stl(str(tmp_path / "model.stl"))
        result = rotate_model(input_path=stl, rotation_z=45.0)
        assert result["success"] is True
        assert os.path.isfile(result["output_path"])
        assert result["rotations_applied"]["z"] == 45.0

    def test_rotate_3mf_z_axis(self, tmp_path):
        threemf = self._make_3mf(str(tmp_path / "model.3mf"))
        result = rotate_model(input_path=threemf, rotation_z=90.0)
        assert result["success"] is True
        assert os.path.isfile(result["output_path"])
        assert result["rotations_applied"]["z"] == 90.0

    def test_rotate_nonexistent_file(self):
        result = rotate_model(input_path="/nonexistent/model.stl", rotation_z=45.0)
        assert result["success"] is False
        assert result["error"]["code"] == "FILE_NOT_FOUND"

    def test_rotate_unsupported_format(self, tmp_path):
        obj_path = str(tmp_path / "model.gcode")
        (tmp_path / "model.gcode").write_text("G28")
        result = rotate_model(input_path=obj_path, rotation_z=45.0)
        assert result["success"] is False
        assert result["error"]["code"] == "UNSUPPORTED"

    def test_rotate_default_output_path(self, tmp_path):
        stl = self._make_stl(str(tmp_path / "my_part.stl"))
        result = rotate_model(input_path=stl, rotation_z=10.0)
        assert result["success"] is True
        assert "_rotated" in result["output_path"]
        assert result["output_path"].endswith(".stl")

    def test_rotate_3mf_default_output_path(self, tmp_path):
        threemf = self._make_3mf(str(tmp_path / "my_part.3mf"))
        result = rotate_model(input_path=threemf, rotation_z=10.0)
        assert result["success"] is True
        assert "_rotated" in result["output_path"]
        assert result["output_path"].endswith(".3mf")

    def test_rotate_zero_degrees(self, tmp_path):
        stl = self._make_stl(str(tmp_path / "model.stl"))
        result = rotate_model(input_path=stl)
        assert result["success"] is True
        assert os.path.isfile(result["output_path"])
        assert result["rotations_applied"] == {"x": 0.0, "y": 0.0, "z": 0.0}

    def test_rotate_custom_output_path(self, tmp_path):
        stl = self._make_stl(str(tmp_path / "model.stl"))
        out = str(tmp_path / "custom_out.stl")
        result = rotate_model(input_path=stl, rotation_z=90.0, output_path=out)
        assert result["success"] is True
        assert result["output_path"] == out
        assert os.path.isfile(out)


# ---------------------------------------------------------------------------
# reslice_with_overrides
# ---------------------------------------------------------------------------


class TestCheckOrientation:
    """Tests for the check_orientation MCP tool.

    Covers: the answer's fields reach the reply, a refusal is an error, and
    a part at risk carries its sentence and a way up to try.
    """

    _HOLDS = {
        "checked": True, "stable": True, "level": "holds",
        "recommendation": "It should stay put on the plate while it prints.",
        "suggested_rotation": None, "why_not_checked": "", "tuned_to": "",
    }

    def test_returns_stability_result(self):
        mock_result = MagicMock()
        mock_result.to_dict.return_value = dict(self._HOLDS)
        with patch("kiln.auto_orient.check_stability", create=True, return_value=mock_result):
            data = asyncio.run(check_orientation(model_path="/tmp/test.stl"))
        assert data["stable"] is True
        assert data["level"] == "holds"

    def test_error_returns_json_error(self):
        with patch("kiln.auto_orient.check_stability", create=True, side_effect=ValueError("bad file")):
            data = asyncio.run(check_orientation(model_path="/tmp/bad.stl"))
        assert "error" in data

    def test_at_risk_includes_recommendation(self):
        mock_result = MagicMock()
        mock_result.to_dict.return_value = {
            **self._HOLDS, "stable": False, "level": "likely_knocked_over",
            "recommendation": "It is likely to get knocked over before it finishes.",
            "suggested_rotation": {"x": 90, "y": 0, "z": 0},
        }
        with patch("kiln.auto_orient.check_stability", create=True, return_value=mock_result):
            data = asyncio.run(check_orientation(model_path="/tmp/tall.stl"))
        assert data["stable"] is False
        assert data["suggested_rotation"] is not None
        assert data["suggested_rotation"]["x"] == 90

    def test_runtime_error_returns_error_json(self):
        with patch(
            "kiln.auto_orient.check_stability",
            create=True,
            side_effect=RuntimeError("mesh parse failed"),
        ):
            data = asyncio.run(check_orientation(model_path="/tmp/broken.stl"))
        assert "error" in data

    def test_the_material_and_printer_named_are_passed_on(self):
        mock_result = MagicMock()
        mock_result.to_dict.return_value = dict(self._HOLDS)
        with patch("kiln.auto_orient.check_stability", create=True, return_value=mock_result) as asked:
            asyncio.run(check_orientation(model_path="/tmp/cube.stl", material="PETG", printer_name="mine"))
        assert asked.call_args.kwargs == {"material": "PETG", "printer": "mine"}


# ---------------------------------------------------------------------------
# monitor_print
# ---------------------------------------------------------------------------


class TestFormatDuration:
    """Tests for _format_duration helper."""

    def test_none_is_not_known(self):
        assert _format_duration(None) == "not known"

    def test_negative_is_not_known(self):
        assert _format_duration(-5) == "not known"

    def test_zero_seconds(self):
        assert _format_duration(0) == "~0s"

    def test_minutes_only(self):
        assert _format_duration(300) == "~5 min"

    def test_hours_and_minutes(self):
        assert _format_duration(5580) == "~1h 33min"

    def test_seconds_only(self):
        assert _format_duration(45) == "~45s"

    def test_exactly_one_hour(self):
        assert _format_duration(3600) == "~1h 0min"

    def test_large_value_24h(self):
        assert _format_duration(86400) == "~24h 0min"

    def test_float_seconds(self):
        assert _format_duration(90.7) == "~1 min"


class TestGeneratePrintComment:
    """Tests for _generate_print_comment helper."""

    def test_normal_printing(self):
        result = _generate_print_comment(
            "printing",
            completion=50.0,
            tool_actual=210.0,
            tool_target=210.0,
            bed_actual=60.0,
            bed_target=60.0,
            print_error=0,
        )
        # Not "going normally": the comment claims what was read, and no picture was judged.
        assert result == "The printer reports no fault and its heaters are on target. Kiln has not judged the picture."

    def test_error_detected(self):
        result = _generate_print_comment(
            "printing",
            completion=50.0,
            tool_actual=210.0,
            tool_target=210.0,
            bed_actual=60.0,
            bed_target=60.0,
            print_error=84033543,
        )
        assert "Error detected" in result

    def test_paused(self):
        result = _generate_print_comment(
            "paused",
            completion=50.0,
            tool_actual=210.0,
            tool_target=210.0,
            bed_actual=60.0,
            bed_target=60.0,
            print_error=0,
        )
        assert result == "Print is paused."

    def test_nozzle_heating(self):
        result = _generate_print_comment(
            "printing",
            completion=50.0,
            tool_actual=150.0,
            tool_target=210.0,
            bed_actual=60.0,
            bed_target=60.0,
            print_error=0,
        )
        assert "Nozzle still heating" in result

    def test_almost_done(self):
        result = _generate_print_comment(
            "printing",
            completion=95.0,
            tool_actual=210.0,
            tool_target=210.0,
            bed_actual=60.0,
            bed_target=60.0,
            print_error=0,
        )
        assert "Almost done" in result

    def test_just_started(self):
        result = _generate_print_comment(
            "printing",
            completion=2.0,
            tool_actual=210.0,
            tool_target=210.0,
            bed_actual=60.0,
            bed_target=60.0,
            print_error=0,
        )
        assert "just started" in result

    def test_idle_state(self):
        result = _generate_print_comment(
            "idle",
            completion=None,
            tool_actual=25.0,
            tool_target=0.0,
            bed_actual=25.0,
            bed_target=0.0,
            print_error=0,
        )
        assert "idle" in result

    def test_bed_heating(self):
        result = _generate_print_comment(
            "printing",
            completion=3.0,
            tool_actual=210.0,
            tool_target=210.0,
            bed_actual=30.0,
            bed_target=60.0,
            print_error=0,
        )
        assert "Bed still heating" in result

    def test_nozzle_overtemp(self):
        result = _generate_print_comment(
            "printing",
            completion=50.0,
            tool_actual=230.0,
            tool_target=210.0,
            bed_actual=60.0,
            bed_target=60.0,
            print_error=0,
        )
        assert "Nozzle temperature deviation" in result

    def test_all_none_temps(self):
        result = _generate_print_comment(
            "printing",
            completion=50.0,
            tool_actual=None,
            tool_target=None,
            bed_actual=None,
            bed_target=None,
            print_error=0,
        )
        assert result == "The printer reports no fault. Kiln has not judged the picture."


class TestMonitorPrint:
    """Tests for the monitor_print MCP tool.

    Covers: standard output format, snapshot handling, error states,
    printer not found, all report sections present.
    """

    def _mock_state(self, **kwargs):
        defaults = {
            "connected": True,
            "state": "printing",
            "tool_temp_actual": 210.0,
            "tool_temp_target": 210.0,
            "bed_temp_actual": 60.0,
            "bed_temp_target": 60.0,
            "speed_profile": "Normal",
            "speed_magnitude": 100,
            "print_error": 0,
        }
        defaults.update(kwargs)
        state = MagicMock()
        state.to_dict.return_value = defaults
        return state

    def _mock_job(self, **kwargs):
        defaults = {
            "file_name": "test_model.gcode",
            "completion": 45.0,
            "print_time_seconds": 1800,
            "print_time_left_seconds": 2200,
            "current_layer": 50,
            "total_layers": 120,
        }
        defaults.update(kwargs)
        job = MagicMock()
        job.to_dict.return_value = defaults
        return job

    def test_standard_format_contains_all_sections(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state()
        adapter.get_job.return_value = self._mock_job()
        adapter.get_snapshot.return_value = b"\xff\xd8\xff"

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        assert "Print Status" in result
        assert "45% complete" in result
        assert f"File: {quoted_text.fence('test_model.gcode')}" in result
        assert "Layer: 50 / 120" in result
        assert "Time elapsed:" in result
        assert "Remaining:" in result
        assert "Nozzle: 210°C" in result
        assert "Bed: 60°C" in result
        assert "Speed: Normal (100%)" in result
        assert "Errors: None" in result
        assert "Camera:" in result
        assert "Comments:" in result

    def test_snapshot_saved_when_enabled(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state()
        adapter.get_job.return_value = self._mock_job()
        adapter.get_snapshot.return_value = b"\xff\xd8\xff\xe0"

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=True)

        assert "Camera:" in result
        assert "kiln_monitor_" in result
        assert ".jpg" in result
        adapter.get_snapshot.assert_called_once()

    def test_no_snapshot_when_disabled(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state()
        adapter.get_job.return_value = self._mock_job()

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        assert "Camera: No camera available" in result
        adapter.get_snapshot.assert_not_called()

    def test_snapshot_failure_graceful(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state()
        adapter.get_job.return_value = self._mock_job()
        adapter.get_snapshot.side_effect = RuntimeError("camera offline")

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=True)

        assert "Snapshot capture failed" in result

    def test_error_code_shown(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state(print_error=84033543)
        adapter.get_job.return_value = self._mock_job()

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        # The form the printer's own screen shows (0x05024007 → 0502-4007),
        # with the raw decimal kept beside it: one is searchable, the other
        # is what the firmware actually said.
        assert "Errors: Code 0502-4007 (raw 84033543)" in result
        assert "Error detected (code 0502-4007, raw 84033543)" in result

    def test_printer_not_found(self):
        from kiln.registry import PrinterNotFoundError

        with patch("kiln.server._registry") as mock_reg:
            mock_reg.get.side_effect = PrinterNotFoundError("ghost")
            result = monitor_print(printer_name="ghost", include_snapshot=False)

        if isinstance(result, dict):
            assert result.get("success") is False
        else:
            assert "not found" in result

    def test_printer_error(self):
        with patch("kiln.server._get_adapter", side_effect=PrinterError("offline")):
            result = monitor_print(include_snapshot=False)

        if isinstance(result, dict):
            assert result.get("success") is False
        else:
            assert "Error:" in result

    def test_na_when_fields_missing(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state(
            tool_temp_actual=None,
            tool_temp_target=None,
            bed_temp_actual=None,
            bed_temp_target=None,
        )
        adapter.get_job.return_value = self._mock_job(
            completion=None,
            current_layer=None,
            total_layers=None,
            print_time_seconds=None,
            print_time_left_seconds=None,
            file_name=None,
        )

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        assert "Print Status — progress not known" in result
        assert "File: N/A" in result
        assert "Layer: N/A" in result
        assert "Nozzle: N/A" in result
        assert "Bed: N/A" in result

    def test_uses_named_printer(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state()
        adapter.get_job.return_value = self._mock_job()

        with patch("kiln.server._registry") as mock_reg:
            mock_reg.get.return_value = adapter
            result = monitor_print(printer_name="bambu-a1", include_snapshot=False)

        mock_reg.get.assert_called_once_with("bambu-a1")
        assert "Print Status" in result

    def test_chamber_temp_shown_when_available(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state(chamber_temp_actual=45.0)
        adapter.get_job.return_value = self._mock_job()

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        assert "Chamber: 45°C" in result

    def test_chamber_temp_hidden_when_none(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state()
        adapter.get_job.return_value = self._mock_job()

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        assert "Chamber:" not in result

    def test_speed_na_when_both_fields_none(self):
        adapter = MagicMock()
        adapter.get_state.return_value = self._mock_state(
            speed_profile=None, speed_magnitude=None,
        )
        adapter.get_job.return_value = self._mock_job()

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        assert "Speed: N/A" in result
        # Must NOT show "N/A (N/A%)"
        assert "N/A%" not in result

    def test_snapshot_adapter_no_get_snapshot(self):
        adapter = MagicMock(spec=[])  # empty spec — no get_snapshot method
        adapter.get_state = MagicMock(return_value=self._mock_state())
        adapter.get_job = MagicMock(return_value=self._mock_job())

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=True)

        # Should degrade gracefully (snapshot capture failed or no camera)
        assert "Camera:" in result


# ---------------------------------------------------------------------------
# monitor_print — telemetry staleness
# ---------------------------------------------------------------------------


class TestMonitorPrintStaleness:
    """The report says when it is describing the past.

    A status cache that has stopped advancing is reported as stale even before
    the print shows any progress, so a paused printer is not reported as
    printing.
    """

    def _adapter(self, state_fields: dict, job_fields: dict):
        state = MagicMock()
        state.to_dict.return_value = {
            "connected": True,
            "state": "printing",
            "tool_temp_actual": 180.0,
            "tool_temp_target": 0.0,
            "bed_temp_actual": 60.0,
            "bed_temp_target": 60.0,
            "print_error": 0,
            **state_fields,
        }
        job = MagicMock()
        job.to_dict.return_value = {
            "file_name": "part.3mf",
            "completion": 0.0,
            **job_fields,
        }
        adapter = MagicMock()
        adapter.get_state.return_value = state
        adapter.get_job.return_value = job
        adapter.get_snapshot.return_value = None
        return adapter

    def test_stale_reading_at_layer_zero_is_named(self):
        """No elapsed time to compare, so only the reading's age can speak."""
        adapter = self._adapter(
            {"state_age_seconds": 312.0, "print_error": 134184978},
            {"print_time_seconds": None, "print_time_left_seconds": None},
        )

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        assert "This reading is about 5 minutes old" in result
        assert '"printing" describes then, not now' in result
        # The error the frozen cache was hiding still leads the commentary.
        assert "Error" in result

    def test_fresh_reading_adds_no_warning(self):
        adapter = self._adapter(
            {"state_age_seconds": 1.5},
            {"print_time_seconds": 90, "print_time_left_seconds": 900},
        )

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        assert "This reading is" not in result

    def test_untracked_age_adds_no_warning(self):
        """A polling adapter reports no age; the report reads as before."""
        adapter = self._adapter(
            {}, {"print_time_seconds": 90, "print_time_left_seconds": 900}
        )

        with patch("kiln.server._get_adapter", return_value=adapter):
            result = monitor_print(include_snapshot=False)

        assert "This reading is" not in result

    def test_elapsed_history_is_kept_per_printer(self):
        """Not one slot on the function object, shared by every machine:
        with one slot, a two-printer shop compares each reading against
        whichever machine was polled last.
        """
        from kiln.server import _MONITOR_ELAPSED_HISTORY

        _MONITOR_ELAPSED_HISTORY.clear()
        registry = MagicMock()
        registry.get.side_effect = lambda name: self._adapter(
            {},
            {
                "print_time_seconds": 100 if name == "alpha" else 900,
                "print_time_left_seconds": 100,
            },
        )

        with patch("kiln.server._get_registry", return_value=registry):
            monitor_print(printer_name="alpha", include_snapshot=False)
            monitor_print(printer_name="beta", include_snapshot=False)

        assert _MONITOR_ELAPSED_HISTORY["alpha"][0] == 100
        assert _MONITOR_ELAPSED_HISTORY["beta"][0] == 900
        _MONITOR_ELAPSED_HISTORY.clear()


# ---------------------------------------------------------------------------
# multi_copy_print
# ---------------------------------------------------------------------------


class TestMultiCopyPrint:
    """Tests for the multi_copy_print MCP tool.

    Covers: validation errors, PrusaSlicer strategy, OrcaSlicer fallback,
    file not found, invalid overrides, auth check.
    """

    @pytest.fixture(autouse=True)
    def _preview_gate_bypassed(self, monkeypatch):
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")  # this door now gates on a preview like start_print; these tests are about the rest


    def _mock_pipeline_result(self, success=True):
        result = MagicMock()
        result.success = success
        result.to_dict.return_value = {
            "pipeline": "reslice_and_print",
            "success": success,
            "steps": [],
        }
        return result

    def test_copies_less_than_2_rejected(self, tmp_path):
        stl = os.path.join(str(tmp_path), "model.stl")
        with open(stl, "wb") as f:
            f.write(b"\x00" * 84)
        result = multi_copy_print(model_path=stl, copies=1)
        assert result["success"] is False
        assert "copies must be >= 2" in result["error"]["message"]

    def test_copies_more_than_20_rejected(self, tmp_path):
        stl = os.path.join(str(tmp_path), "model.stl")
        with open(stl, "wb") as f:
            f.write(b"\x00" * 84)
        result = multi_copy_print(model_path=stl, copies=21)
        assert result["success"] is False
        assert "copies must be <= 20" in result["error"]["message"]

    def test_non_stl_file_rejected(self, tmp_path):
        gcode = os.path.join(str(tmp_path), "model.gcode")
        with open(gcode, "w") as f:
            f.write("G28\n")
        result = multi_copy_print(model_path=gcode, copies=2)
        assert result["success"] is False
        assert "STL or OBJ" in result["error"]["message"]

    def test_file_not_found(self):
        result = multi_copy_print(model_path="/nonexistent/model.stl", copies=2)
        assert result["success"] is False
        assert "not found" in result["error"]["message"].lower()

    def test_invalid_overrides_json(self, tmp_path):
        stl = os.path.join(str(tmp_path), "model.stl")
        with open(stl, "wb") as f:
            f.write(b"\x00" * 84)
        result = multi_copy_print(
            model_path=stl, copies=2, overrides="not json",
        )
        assert result["success"] is False
        assert "overrides" in result["error"]["message"]
        assert "not valid JSON" in result["error"]["message"]

    def test_overrides_not_dict_rejected(self, tmp_path):
        stl = os.path.join(str(tmp_path), "model.stl")
        with open(stl, "wb") as f:
            f.write(b"\x00" * 84)
        result = multi_copy_print(
            model_path=stl, copies=2, overrides="[1, 2, 3]",
        )
        assert result["success"] is False
        assert "JSON object" in result["error"]["message"]

    def test_prusaslicer_uses_duplicate_flag(self, tmp_path):
        stl = os.path.join(str(tmp_path), "model.stl")
        with open(stl, "wb") as f:
            f.write(b"\x00" * 84)

        mock_slicer = MagicMock()
        mock_slicer.name = "PrusaSlicer"

        pipeline_result = self._mock_pipeline_result()

        with (
            patch("kiln.slicer.find_slicer", return_value=mock_slicer),
            patch("kiln.server._pipeline_reslice_and_print", return_value=pipeline_result) as mock_pipeline,
        ):
            result = multi_copy_print(model_path=stl, copies=3, spacing_mm=15.0)

        assert result["success"] is True
        assert result["strategy"] == "prusaslicer_duplicate"
        assert result["copies"] == 3
        # Verify extra_args passed to pipeline
        call_kwargs = mock_pipeline.call_args[1]
        assert "--duplicate" in call_kwargs["extra_args"]
        assert "3" in call_kwargs["extra_args"]
        assert "--duplicate-distance" in call_kwargs["extra_args"]
        assert "15.0" in call_kwargs["extra_args"]

    def test_orcaslicer_uses_stl_duplication(self, tmp_path):
        # Create a valid STL with geometry (need parseable triangles)
        stl = _make_test_stl(tmp_path, 20, 20, 10)

        mock_slicer = MagicMock()
        mock_slicer.name = "OrcaSlicer"

        pipeline_result = self._mock_pipeline_result()

        with (
            patch("kiln.slicer.find_slicer", return_value=mock_slicer),
            patch("kiln.server._pipeline_reslice_and_print", return_value=pipeline_result) as mock_pipeline,
        ):
            result = multi_copy_print(model_path=stl, copies=2)

        assert result["success"] is True
        assert result["strategy"] == "stl_mesh_duplication"
        assert result["copies"] == 2
        # The model_path passed to the pipeline should be the merged STL, not the original
        call_kwargs = mock_pipeline.call_args[1]
        assert call_kwargs["model_path"] != stl

    def test_negative_spacing_rejected(self, tmp_path):
        stl = os.path.join(str(tmp_path), "model.stl")
        with open(stl, "wb") as f:
            f.write(b"\x00" * 84)
        result = multi_copy_print(model_path=stl, copies=2, spacing_mm=-5)
        assert result["success"] is False
        assert "spacing" in result["error"]["message"].lower()

    def test_auth_check_applied(self):
        with patch("kiln.server._check_auth", return_value={"error": "denied"}):
            result = multi_copy_print(model_path="/tmp/model.stl", copies=2)
        assert result == {"error": "denied"}

    def test_slicer_not_found(self, tmp_path):
        from kiln.slicer import SlicerNotFoundError

        stl = os.path.join(str(tmp_path), "model.stl")
        with open(stl, "wb") as f:
            f.write(b"\x00" * 84)
        with patch("kiln.slicer.find_slicer", side_effect=SlicerNotFoundError("No slicer installed")):
            result = multi_copy_print(model_path=stl, copies=2)
        assert result["success"] is False
        assert "No slicer" in result["error"]["message"]
        assert result["error"]["code"] == "SLICER_NOT_FOUND", "every slicing door's code for a missing slicer"

    def test_valid_overrides_passed_to_pipeline(self, tmp_path):
        stl = os.path.join(str(tmp_path), "model.stl")
        with open(stl, "wb") as f:
            f.write(b"\x00" * 84)

        mock_slicer = MagicMock()
        mock_slicer.name = "PrusaSlicer"
        pipeline_result = self._mock_pipeline_result()

        with (
            patch("kiln.slicer.find_slicer", return_value=mock_slicer),
            patch("kiln.server._pipeline_reslice_and_print", return_value=pipeline_result) as mock_pipeline,
        ):
            result = multi_copy_print(
                model_path=stl, copies=2,
                overrides='{"fill_density": "20%"}',
            )

        assert result["success"] is True
        call_kwargs = mock_pipeline.call_args[1]
        assert call_kwargs["overrides"] == {"fill_density": "20%"}

    def test_obj_file_accepted(self, tmp_path):
        obj = os.path.join(str(tmp_path), "model.obj")
        with open(obj, "w") as f:
            f.write("v 0 0 0\n")

        mock_slicer = MagicMock()
        mock_slicer.name = "PrusaSlicer"
        pipeline_result = self._mock_pipeline_result()

        with (
            patch("kiln.slicer.find_slicer", return_value=mock_slicer),
            patch("kiln.server._pipeline_reslice_and_print", return_value=pipeline_result),
        ):
            result = multi_copy_print(model_path=obj, copies=2)

        assert result["success"] is True

    def test_zero_spacing_accepted(self, tmp_path):
        stl = os.path.join(str(tmp_path), "model.stl")
        with open(stl, "wb") as f:
            f.write(b"\x00" * 84)

        mock_slicer = MagicMock()
        mock_slicer.name = "PrusaSlicer"
        pipeline_result = self._mock_pipeline_result()

        with (
            patch("kiln.slicer.find_slicer", return_value=mock_slicer),
            patch("kiln.server._pipeline_reslice_and_print", return_value=pipeline_result) as mock_pipeline,
        ):
            result = multi_copy_print(model_path=stl, copies=2, spacing_mm=0)

        assert result["success"] is True
        call_kwargs = mock_pipeline.call_args[1]
        assert "0" in call_kwargs["extra_args"]


def _make_test_stl(tmp_path, width: float, depth: float, height: float) -> str:
    """Create a binary STL rectangular prism for testing."""
    w, d, h = float(width), float(depth), float(height)
    v = [
        (0, 0, 0), (w, 0, 0), (w, d, 0), (0, d, 0),
        (0, 0, h), (w, 0, h), (w, d, h), (0, d, h),
    ]
    faces = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
    ]
    path = os.path.join(str(tmp_path), f"test_{width}x{depth}x{height}.stl")
    with open(path, "wb") as f:
        f.write(b"\x00" * 80)
        f.write(struct.pack("<I", len(faces)))
        for a, b, c in faces:
            f.write(struct.pack("<3f", 0.0, 0.0, 0.0))
            f.write(struct.pack("<3f", *v[a]))
            f.write(struct.pack("<3f", *v[b]))
            f.write(struct.pack("<3f", *v[c]))
            f.write(struct.pack("<H", 0))
    return path


# ---------------------------------------------------------------------------
# AMS auto-detect (_resolve_use_ams)
# ---------------------------------------------------------------------------


class TestResolveUseAms:
    """Tests for the tri-state use_ams auto-detection logic."""

    def test_bool_true_passes_through(self):
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        result = _resolve_use_ams(True, None, adapter)
        assert result["use_ams"] is True
        adapter.get_ams_status.assert_not_called()

    def test_bool_false_passes_through(self):
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        result = _resolve_use_ams(False, None, adapter)
        assert result["use_ams"] is False
        adapter.get_ams_status.assert_not_called()

    def test_string_true_enables(self):
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        result = _resolve_use_ams("true", None, adapter)
        assert result["use_ams"] is True

    def test_string_false_disables(self):
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        result = _resolve_use_ams("false", None, adapter)
        assert result["use_ams"] is False

    def test_auto_with_loaded_ams_enables(self):
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {
            "units": [
                {
                    "unit_id": 0,
                    "trays": [
                        {"slot": 0, "tray_type": "PLA", "remain": 85},
                        {"slot": 1, "tray_type": "PLA", "remain": 50},
                    ],
                }
            ]
        }
        result = _resolve_use_ams("auto", None, adapter)
        assert result["use_ams"] is True
        assert result["ams_mapping"] == [0]

    def test_auto_with_empty_ams_disables(self):
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {"units": []}
        result = _resolve_use_ams("auto", None, adapter)
        assert result["use_ams"] is False

    def test_auto_with_no_loaded_trays_disables(self):
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {
            "units": [
                {
                    "unit_id": 0,
                    "trays": [
                        {"slot": 0, "tray_type": "", "remain": 0},
                    ],
                }
            ]
        }
        result = _resolve_use_ams("auto", None, adapter)
        assert result["use_ams"] is False

    def test_auto_no_get_ams_status_method(self):
        from kiln.server import _resolve_use_ams

        adapter = MagicMock(spec=[])  # no methods at all
        result = _resolve_use_ams("auto", None, adapter)
        assert result["use_ams"] is False

    def test_auto_probe_exception_falls_back(self):
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.side_effect = RuntimeError("MQTT timeout")
        result = _resolve_use_ams("auto", None, adapter)
        assert result["use_ams"] is False

    def test_auto_respects_explicit_mapping(self):
        """When caller provides ams_mapping, auto should not override it."""
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {
            "units": [
                {
                    "unit_id": 0,
                    "trays": [
                        {"slot": 0, "tray_type": "PLA", "remain": 85},
                        {"slot": 3, "tray_type": "PETG", "remain": 60},
                    ],
                }
            ]
        }
        result = _resolve_use_ams("auto", [3, 1], adapter)
        assert result["use_ams"] is True
        # Should NOT override the caller's mapping
        assert result["ams_mapping"] is None

    def test_auto_selects_first_loaded_slot(self):
        """Auto-mapping should pick the first slot with filament."""
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {
            "units": [
                {
                    "unit_id": 0,
                    "trays": [
                        {"slot": 0, "tray_type": "", "remain": 0},  # empty
                        {"slot": 1, "tray_type": "", "remain": 0},  # empty
                        {"slot": 2, "tray_type": "ABS", "remain": 40},  # loaded
                        {"slot": 3, "tray_type": "PLA", "remain": 90},  # loaded
                    ],
                }
            ]
        }
        result = _resolve_use_ams("auto", None, adapter)
        assert result["use_ams"] is True
        assert result["ams_mapping"] == [2]

    def test_auto_routes_despite_tray_now_255(self):
        """On an A1 with AMS Lite, auto must route to AMS whenever trays are
        loaded."""
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {
            "tray_now": "255",
            "ams_exist_bits": "1",
            "tray_exist_bits": "f",
            "units": [
                {
                    "unit_id": 0,
                    "trays": [
                        {"slot": 0, "tray_type": "PLA", "tray_color": "161616FF", "remain": 0},
                    ],
                }
            ],
        }
        result = _resolve_use_ams("auto", None, adapter)
        assert result["use_ams"] is True
        assert result["ams_mapping"] == [0]
        assert result["selection"] == {"slot": 0, "name": "A1", "type": "PLA", "color": "161616FF"}

    def test_selection_record_includes_color(self):
        """The positive branch returns a {slot, type, color} selection record."""
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {
            "units": [
                {"unit_id": 0, "trays": [
                    {"slot": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 80},
                ]}
            ]
        }
        result = _resolve_use_ams("auto", None, adapter)
        assert result["selection"] == {"slot": 0, "name": "A1", "type": "PLA", "color": "FF0000FF"}

    def test_selection_material_matched_tray(self):
        """A material hint routes to the matching tray; selection reflects it."""
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {
            "units": [
                {"unit_id": 0, "trays": [
                    {"slot": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 80},
                    {"slot": 1, "tray_type": "PETG", "tray_color": "00FF00FF", "remain": 60},
                ]}
            ]
        }
        result = _resolve_use_ams("auto", None, adapter, material="PETG")
        assert result["ams_mapping"] == [1]
        assert result["selection"]["slot"] == 1
        assert result["selection"]["type"] == "PETG"

    def test_selection_absent_when_no_ams(self):
        """Non-AMS routes carry no selection record (callers use .get)."""
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {"units": []}
        result = _resolve_use_ams("auto", None, adapter)
        assert result["use_ams"] is False
        assert result.get("selection") is None

    def test_selection_color_empty_when_absent(self):
        """color defaults to '' when the tray reports none."""
        from kiln.server import _resolve_use_ams

        adapter = MagicMock()
        adapter.get_ams_status.return_value = {
            "units": [{"unit_id": 0, "trays": [{"slot": 0, "tray_type": "PLA", "remain": 50}]}]
        }
        result = _resolve_use_ams("auto", None, adapter)
        assert result["selection"] == {"slot": 0, "name": "A1", "type": "PLA", "color": ""}


class TestWrapGcodeSaysWhetherColorsAreLoaded:
    """wrap_gcode_as_3mf is a coloring door when filament colors are given."""

    _AMS = {
        "units": [{"unit_id": "0", "trays": [
            {"slot": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF"},
            {"slot": "1", "tray_type": "PLA", "tray_color": "161616FF"},
        ]}],
    }

    @patch("kiln.server._resolve_effective_printer_name", return_value="default")
    @patch("kiln.server._get_adapter")
    def test_colors_given_are_checked_against_the_spools(self, mock_get_adapter, _name):
        adapter = MagicMock(spec=BambuAdapter)
        adapter.wrap_gcode_as_3mf.return_value = "/tmp/output.3mf"
        adapter.get_ams_status.return_value = self._AMS
        mock_get_adapter.return_value = adapter

        result = wrap_gcode_as_3mf(
            gcode_path="/tmp/test.gcode", num_filaments=2,
            filament_colors=["#FFFFFF", "#F72323"],
        )
        assert result["success"] is True
        availability = result["colour_availability"]
        assert availability["colours"] == [
            {"colour": "#FFFFFF", "state": "loaded", "slot": "slot A1"},
            {"colour": "#F72323", "state": "missing"},
        ]
        assert "ams_advisory" not in result

    @patch("kiln.server._get_adapter")
    def test_no_colors_given_means_nothing_to_say(self, mock_get_adapter):
        adapter = MagicMock(spec=BambuAdapter)
        adapter.wrap_gcode_as_3mf.return_value = "/tmp/output.3mf"
        mock_get_adapter.return_value = adapter

        result = wrap_gcode_as_3mf(gcode_path="/tmp/test.gcode")
        assert result["success"] is True
        assert "colour_availability" not in result
        adapter.get_ams_status.assert_not_called()
