"""Tests for the Elegoo SDCP printer adapter.

Every public method of :class:`ElegooAdapter` is exercised with mocked
WebSocket and HTTP responses so the test suite runs without a real printer.

Coverage areas:
- Constructor validation
- State mapping from SDCP status codes
- Job progress parsing
- File listing
- File upload (HTTP pull mechanism)
- Print control (start, pause, resume, cancel, emergency stop)
- Temperature control via G-code
- G-code command sending
- File deletion
- WebSocket connection management and backoff
- Discovery (UDP broadcast)
- Stream URL retrieval
- Helper functions (_safe_float, _safe_int)
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Any
from unittest import mock

import pytest

from kiln.printers.base import (
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterStatus,
    ReconnectBackoff,
)
from kiln.printers.command_verdict import CommandVerdict
from kiln.printers.elegoo import (
    _CMD_CANCEL_PRINT,
    _CMD_LIST_FILES,
    _CMD_START_PRINT,
    _CMD_STATUS_REQUEST,
    _CMD_UPDATE_SETTINGS,
    _PRINT_STATUS_MAP,
    ElegooAdapter,
    _safe_float,
    _safe_int,
)

# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------

HOST = "192.168.1.50"
MAINBOARD_ID = "ABCD1234ABCD1234"


def _adapter(**kwargs: Any) -> ElegooAdapter:
    """Create an :class:`ElegooAdapter` with sensible test defaults."""
    defaults: dict[str, Any] = {
        "host": HOST,
        "mainboard_id": MAINBOARD_ID,
        "timeout": 2,
    }
    defaults.update(kwargs)
    return ElegooAdapter(**defaults)


@pytest.fixture
def adapter_with_ws() -> ElegooAdapter:
    """Create an adapter with pre-mocked WebSocket connection state.

    This simulates a successfully connected WebSocket client so that tests
    can exercise adapter methods without triggering real network calls.
    """
    adapter = _adapter()
    # Pre-populate the WebSocket state to avoid actual connection.
    mock_ws = mock.MagicMock()
    mock_ws.send = mock.MagicMock()
    mock_ws.recv = mock.MagicMock(return_value="")
    mock_ws.close = mock.MagicMock()
    adapter._ws = mock_ws
    adapter._connected = True
    # Pre-set a status so state queries work.
    adapter._last_status = {"CurrentStatus": 0}
    adapter._last_state_time = time.monotonic()
    return adapter


#: A complete, homed G-code file, as the printer holds it.
_HOMED_GCODE = (
    b"M140 S60\nM104 S210\nM190 S60\nM109 S210\nG28\nG90\nG92 E0\n"
    b"G1 Z0.3 F600\nG1 X50 Y50 F3000\nG1 X60 Y50 E1 F1200\nG1 Z10 F600\nM84\n"
)


class _Download:
    """The printer's HTTP answer to a download of a file it holds."""

    def __init__(self, body: bytes) -> None:
        self.status_code = 200
        self.headers = {"Content-Length": str(len(body))}
        self._body = body

    def __enter__(self) -> _Download:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def iter_content(self, chunk_size: int = 1) -> Any:
        yield self._body


@pytest.fixture
def printer_holds_test_gcode(adapter_with_ws: ElegooAdapter) -> Any:
    """A connected Centauri Carbon holding ``test.gcode`` in onboard
    storage: its attributes are cached, and its download serves the file
    the way the printer does, so a start by name reads it back."""
    adapter_with_ws._last_status["MachineName"] = "Centauri Carbon"
    asked: list[str] = []

    def _get(url: str, **_kwargs: Any) -> _Download:
        asked.append(url)
        assert url == f"http://{HOST}:80/downloadFile/local/test.gcode"
        return _Download(_HOMED_GCODE)

    with mock.patch("kiln.printers.elegoo.requests.get", side_effect=_get):
        yield asked


# ---------------------------------------------------------------------------
# Constructor tests
# ---------------------------------------------------------------------------


class TestElegooAdapterInit:
    """Tests for adapter construction and validation."""

    def test_empty_host_raises(self) -> None:
        with pytest.raises(ValueError, match="host must not be empty"):
            ElegooAdapter(host="")

    def test_valid_construction(self) -> None:
        adapter = _adapter()
        assert adapter._host == HOST
        assert adapter._mainboard_id == MAINBOARD_ID

    def test_timeout_stored(self) -> None:
        adapter = _adapter(timeout=15)
        assert adapter._timeout == 15

    def test_default_mainboard_id_empty(self) -> None:
        adapter = ElegooAdapter(host=HOST)
        assert adapter._mainboard_id == ""

    def test_host_stripped(self) -> None:
        adapter = ElegooAdapter(host="  192.168.1.50  ")
        assert adapter._host == "192.168.1.50"


# ---------------------------------------------------------------------------
# Identity and capabilities
# ---------------------------------------------------------------------------


class TestElegooAdapterIdentity:
    """Tests for name and capabilities properties."""

    def test_name(self) -> None:
        adapter = _adapter()
        assert adapter.name == "elegoo"

    def test_capabilities_type(self) -> None:
        adapter = _adapter()
        caps = adapter.capabilities
        assert isinstance(caps, PrinterCapabilities)

    def test_can_upload(self) -> None:
        adapter = _adapter()
        assert adapter.capabilities.can_upload is True

    def test_can_pause(self) -> None:
        adapter = _adapter()
        assert adapter.capabilities.can_pause is True

    def test_can_set_temp(self) -> None:
        adapter = _adapter()
        assert adapter.capabilities.can_set_temp is True

    def test_supported_extensions(self) -> None:
        adapter = _adapter()
        exts = adapter.capabilities.supported_extensions
        assert ".gcode" in exts
        assert ".ctb" in exts
        assert ".3mf" in exts

    def test_is_printer_adapter(self) -> None:
        adapter = _adapter()
        assert isinstance(adapter, PrinterAdapter)

    def test_repr(self) -> None:
        adapter = _adapter()
        r = repr(adapter)
        assert "ElegooAdapter" in r
        assert HOST in r
        assert MAINBOARD_ID in r


# ---------------------------------------------------------------------------
# State mapping
# ---------------------------------------------------------------------------


class TestStateMapping:
    """Tests for SDCP print status → PrinterStatus mapping."""

    def test_idle_maps_correctly(self) -> None:
        assert _PRINT_STATUS_MAP[0] == PrinterStatus.IDLE

    def test_printing_maps_correctly(self) -> None:
        assert _PRINT_STATUS_MAP[13] == PrinterStatus.PRINTING

    def test_paused_maps_correctly(self) -> None:
        assert _PRINT_STATUS_MAP[10] == PrinterStatus.PAUSED

    def test_busy_states(self) -> None:
        for code in (5, 8, 9, 20):
            assert _PRINT_STATUS_MAP[code] == PrinterStatus.BUSY

    def test_build_state_from_cache_idle(self, adapter_with_ws: ElegooAdapter) -> None:
        state = adapter_with_ws._build_state_from_cache({"CurrentStatus": 0})
        assert state.state == PrinterStatus.IDLE
        assert state.connected is True

    def test_build_state_from_cache_printing(self, adapter_with_ws: ElegooAdapter) -> None:
        state = adapter_with_ws._build_state_from_cache({"CurrentStatus": 13})
        assert state.state == PrinterStatus.PRINTING

    def test_build_state_from_cache_unknown_code(self, adapter_with_ws: ElegooAdapter) -> None:
        state = adapter_with_ws._build_state_from_cache({"CurrentStatus": 999})
        assert state.state == PrinterStatus.UNKNOWN

    def test_build_state_temperatures(self, adapter_with_ws: ElegooAdapter) -> None:
        state = adapter_with_ws._build_state_from_cache({
            "CurrentStatus": 0,
            "TempOfNozzle": 210.5,
            "TempOfNozzleTarget": 220.0,
            "TempOfHotbed": 60.0,
            "TempOfHotbedTarget": 65.0,
            "TempOfBox": 35.0,
        })
        assert state.tool_temp_actual == 210.5
        assert state.tool_temp_target == 220.0
        assert state.bed_temp_actual == 60.0
        assert state.bed_temp_target == 65.0
        assert state.chamber_temp_actual == 35.0

    def test_build_state_alternate_temp_keys(self, adapter_with_ws: ElegooAdapter) -> None:
        state = adapter_with_ws._build_state_from_cache({
            "CurrentStatus": 0,
            "NozzleTemp": 200.0,
            "BedTemp": 55.0,
            "ChamberTemp": 30.0,
        })
        assert state.tool_temp_actual == 200.0
        assert state.bed_temp_actual == 55.0
        assert state.chamber_temp_actual == 30.0

    def test_build_state_string_status(self, adapter_with_ws: ElegooAdapter) -> None:
        state = adapter_with_ws._build_state_from_cache({"CurrentStatus": "13"})
        assert state.state == PrinterStatus.PRINTING

    def test_build_state_invalid_string_status(self, adapter_with_ws: ElegooAdapter) -> None:
        state = adapter_with_ws._build_state_from_cache({"CurrentStatus": "invalid"})
        assert state.state == PrinterStatus.UNKNOWN


# ---------------------------------------------------------------------------
# get_state
# ---------------------------------------------------------------------------


class TestGetState:
    """Tests for the get_state method."""

    def test_returns_offline_when_connection_fails(self) -> None:
        adapter = _adapter()
        with mock.patch.object(adapter, "_ensure_ws", side_effect=PrinterError("fail")):
            state = adapter.get_state()
        assert state.state == PrinterStatus.OFFLINE
        assert state.connected is False

    def test_a_printer_not_heard_from_yet_is_not_called_idle(self) -> None:
        adapter = _adapter(timeout=1)
        with mock.patch.object(adapter, "_ensure_ws"), mock.patch.object(adapter, "_send_command"):
            adapter._connected = True
            state = adapter.get_state()
        assert (state.state, state.cause) == (PrinterStatus.STALE, "reachable_but_silent")

    def test_the_first_word_from_a_slow_printer_is_waited_for(self) -> None:
        adapter, waits = _adapter(), []

        def wait(seconds: float) -> None:
            waits.append(seconds)
            if sum(waits) > 2.0:
                adapter._last_status = {"CurrentStatus": [0]}

        with (
            mock.patch.object(adapter, "_ensure_ws"), mock.patch.object(adapter, "_send_command"),
            mock.patch("kiln.printers.elegoo.time.sleep", wait),
        ):
            assert adapter.get_state().state == PrinterStatus.IDLE
            waits.clear()
            adapter.get_state()
        assert sum(waits) <= 1.0, "a printer that has spoken is not waited for again"

    def test_returns_cached_state_during_backoff(self) -> None:
        adapter = _adapter()
        adapter._backoff.record_failure()
        adapter._backoff.next_retry_time = time.monotonic() + 100  # far future
        adapter._last_status = {"CurrentStatus": 13, "TempOfNozzle": 200.0}
        adapter._last_state_time = time.monotonic()
        state = adapter.get_state()
        assert state.state == PrinterStatus.PRINTING
        assert state.tool_temp_actual == 200.0

    def test_returns_offline_during_backoff_without_cache(self) -> None:
        adapter = _adapter()
        adapter._backoff.record_failure()
        adapter._backoff.next_retry_time = time.monotonic() + 100
        adapter._last_status = {}
        state = adapter.get_state()
        assert state.state == PrinterStatus.OFFLINE


# ---------------------------------------------------------------------------
# get_job
# ---------------------------------------------------------------------------


class TestGetJob:
    """Tests for the get_job method."""

    def test_empty_status_returns_empty_progress(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter_with_ws._last_status = {}
        job = adapter_with_ws.get_job()
        assert job.file_name is None
        assert job.completion is None

    def test_job_with_progress(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter_with_ws._last_status = {
            "Filename": "test.gcode",
            "Progress": 45.0,
            "CurrentTicks": 3600,
            "TotalTicks": 7200,
        }
        job = adapter_with_ws.get_job()
        assert job.file_name == "test.gcode"
        assert job.completion == 45.0
        assert job.print_time_seconds == 3600
        assert job.print_time_left_seconds == 3600

    def test_job_clamps_completion(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter_with_ws._last_status = {"Progress": 150.0}
        job = adapter_with_ws.get_job()
        assert job.completion == 100.0

    def test_job_alternate_keys(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter_with_ws._last_status = {
            "PrintFilename": "alt.gcode",
            "PrintProgress": 50.0,
            "PrintTime": 1800,
            "PrintTimeTotal": 3600,
        }
        job = adapter_with_ws.get_job()
        assert job.file_name == "alt.gcode"
        assert job.completion == 50.0


# ---------------------------------------------------------------------------
# list_files
# ---------------------------------------------------------------------------


class TestListFiles:
    """Tests for the list_files method."""

    def test_list_files_success(self, adapter_with_ws: ElegooAdapter) -> None:
        response = {
            "Data": {
                "Ack": 0,
                "FileList": [
                    {"name": "test.gcode", "path": "/local/test.gcode", "size": 1024, "date": 1700000000},
                    {"name": "model.ctb", "path": "/local/model.ctb", "size": 2048},
                ],
            },
        }
        with mock.patch.object(adapter_with_ws, "_send_command_checked", return_value=response):
            files = adapter_with_ws.list_files()
        assert len(files) == 2
        assert files[0].name == "test.gcode"
        assert files[0].size_bytes == 1024
        assert files[1].name == "model.ctb"

    def test_list_files_empty(self, adapter_with_ws: ElegooAdapter) -> None:
        response = {"Data": {"Ack": 0, "FileList": []}}
        with mock.patch.object(adapter_with_ws, "_send_command_checked", return_value=response):
            files = adapter_with_ws.list_files()
        assert files == []

    def test_list_files_error(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(
            adapter_with_ws,
            "_send_command_checked",
            side_effect=PrinterError("fail"),
        ), pytest.raises(PrinterError):
            adapter_with_ws.list_files()


# ---------------------------------------------------------------------------
# upload_file
# ---------------------------------------------------------------------------


class TestUploadFile:
    """Tests for the upload_file method."""

    def test_file_not_found(self, adapter_with_ws: ElegooAdapter) -> None:
        with pytest.raises(FileNotFoundError, match="Local file not found"):
            adapter_with_ws.upload_file("/nonexistent/file.gcode")

    def test_upload_success(self, adapter_with_ws: ElegooAdapter) -> None:
        with tempfile.NamedTemporaryFile(suffix=".gcode", delete=False) as f:
            f.write(b"G28\nG1 X10 Y10\n")
            tmp_path = f.name

        try:
            from kiln.printers.elegoo import _UploadHTTPHandler

            def _fake_send_command_checked(cmd: int, data: Any = None, *, timeout: float = 10.0) -> dict:
                # Simulate the printer downloading the file after the command.
                _UploadHTTPHandler._served = True
                return {"Data": {"Ack": 0}}

            with mock.patch.object(
                adapter_with_ws,
                "_send_command_checked",
                side_effect=_fake_send_command_checked,
            ):
                result = adapter_with_ws.upload_file(tmp_path)
            assert result.success is True
            assert os.path.basename(tmp_path) in result.file_name
        finally:
            os.unlink(tmp_path)


# ---------------------------------------------------------------------------
# Print control
# ---------------------------------------------------------------------------


class TestPrintControl:
    """Tests for start/pause/resume/cancel/emergency_stop."""

    def test_start_print(
        self, adapter_with_ws: ElegooAdapter, printer_holds_test_gcode: list[str],
    ) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command_checked") as m:
            result = adapter_with_ws.start_print("test.gcode")
        assert result.success is True
        assert "test.gcode" in result.message
        # The start was checked against the printer's own copy.
        assert printer_holds_test_gcode
        # Verify the right command was sent.
        call_args = m.call_args
        assert call_args[0][0] == _CMD_START_PRINT

    def test_cancel_print(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command_checked"):
            result = adapter_with_ws.cancel_print()
        assert result.success is True
        assert "cancelled" in result.message.lower()

    def test_pause_print(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command_checked"):
            result = adapter_with_ws.pause_print()
        assert result.success is True
        assert "paused" in result.message.lower()

    def test_resume_print(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command_checked"):
            # Gate is in the base resume_print() template; test the transport impl.
            result = adapter_with_ws._resume_print_impl()
        assert result.success is True
        assert "resumed" in result.message.lower()

    def test_emergency_stop(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command_checked") as asked:
            with mock.patch.object(adapter_with_ws, "send_gcode") as sent:
                result = adapter_with_ws.emergency_stop()
        assert result.success is True
        assert "emergency" in result.message.lower()
        assert asked.call_args[0][0] == _CMD_CANCEL_PRINT
        sent.assert_called_once_with(["M112"])

    def test_start_print_strips_path(
        self, adapter_with_ws: ElegooAdapter, printer_holds_test_gcode: list[str],
    ) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command_checked") as m:
            adapter_with_ws.start_print("/local/subdir/test.gcode")
        data = m.call_args[0][1]
        assert data["Filename"] == "test.gcode"

    def test_start_print_error(
        self, adapter_with_ws: ElegooAdapter, printer_holds_test_gcode: list[str],
    ) -> None:
        with mock.patch.object(
            adapter_with_ws,
            "_send_command_checked",
            side_effect=PrinterError("fail"),
        ), pytest.raises(PrinterError):
            adapter_with_ws.start_print("test.gcode")


# ---------------------------------------------------------------------------
# Temperature control
# ---------------------------------------------------------------------------

_SENT = CommandVerdict.accepted_only("sent", corroboration="sdcp_sent")


class TestTemperatureControl:
    """Tests for set_tool_temp and set_bed_temp.

    The heater setters hand their line to ``send_gcode`` and return ITS
    verdict, so the stub must answer with one.
    """

    def test_set_tool_temp(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "send_gcode", return_value=_SENT) as m:
            result = adapter_with_ws.set_tool_temp(210.0)
        assert result.ok and not result.confirmed
        m.assert_called_once_with(["M104 S210"])

    def test_set_bed_temp(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "send_gcode", return_value=_SENT) as m:
            result = adapter_with_ws.set_bed_temp(60.0)
        assert result.ok and not result.confirmed
        m.assert_called_once_with(["M140 S60"])

    def test_set_tool_temp_zero(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "send_gcode", return_value=_SENT):
            result = adapter_with_ws.set_tool_temp(0.0)
        assert result.ok and not result.confirmed

    def test_set_bed_temp_zero(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "send_gcode", return_value=_SENT):
            result = adapter_with_ws.set_bed_temp(0.0)
        assert result.ok and not result.confirmed


# ---------------------------------------------------------------------------
# G-code
# ---------------------------------------------------------------------------


class TestSendGcode:
    """Tests for send_gcode."""

    def test_send_single_command(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command") as m:
            result = adapter_with_ws.send_gcode(["G28"])
        assert result.ok and not result.confirmed
        assert m.call_count == 1

    def test_send_multiple_commands(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command") as m:
            result = adapter_with_ws.send_gcode(["G28", "G1 X10", "G1 Y10"])
        assert result.ok and not result.confirmed
        assert m.call_count == 3

    def test_send_gcode_error(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(
            adapter_with_ws,
            "_send_command",
            side_effect=PrinterError("fail"),
        ), pytest.raises(PrinterError):
            adapter_with_ws.send_gcode(["G28"])


# ---------------------------------------------------------------------------
# Fan control
# ---------------------------------------------------------------------------


class TestSetFan:
    """Tests for set_fan() -- gated to Elegoo's FDM (Centauri) line only."""

    def _fdm_adapter(self, adapter_with_ws: ElegooAdapter) -> ElegooAdapter:
        adapter_with_ws._last_status["Name"] = "Centauri Carbon"
        return adapter_with_ws

    def test_full_speed_on_centauri(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter = self._fdm_adapter(adapter_with_ws)
        with mock.patch.object(adapter, "_send_command_checked") as m:
            m.return_value = {"Data": {"Ack": 0}}
            ok = adapter.set_fan("part", 100)
        assert ok.ok and not ok.confirmed
        m.assert_called_once_with(
            _CMD_UPDATE_SETTINGS, {"TargetFanSpeed": {"ModelFan": 100}},
        )

    def test_percent_sent_directly_no_pwm_scaling(self, adapter_with_ws: ElegooAdapter) -> None:
        # SDCP takes 0-100 directly -- unlike Marlin's M106 S0-255, there is
        # no *255/100 scaling here.
        adapter = self._fdm_adapter(adapter_with_ws)
        with mock.patch.object(adapter, "_send_command_checked") as m:
            m.return_value = {"Data": {"Ack": 0}}
            adapter.set_fan("part", 50)
        m.assert_called_once_with(
            _CMD_UPDATE_SETTINGS, {"TargetFanSpeed": {"ModelFan": 50}},
        )

    def test_aliases_accepted(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter = self._fdm_adapter(adapter_with_ws)
        with mock.patch.object(adapter, "_send_command_checked", return_value={"Data": {"Ack": 0}}):
            adapter.set_fan("part_cooling", 50)
            adapter.set_fan("cooling", 50)

    def test_aux_is_rejected(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter = self._fdm_adapter(adapter_with_ws)
        with pytest.raises(PrinterError):
            adapter.set_fan("aux", 100)

    def test_percent_out_of_range_raises(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter = self._fdm_adapter(adapter_with_ws)
        with pytest.raises(PrinterError):
            adapter.set_fan("part", 101)

    def test_machine_without_a_fan_is_refused(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter_with_ws._last_status["Name"] = "Unrecognised Machine"
        with (
            mock.patch.object(adapter_with_ws, "_send_command_checked") as m,
            pytest.raises(PrinterError, match="no part-cooling fan"),
        ):
            adapter_with_ws.set_fan("part", 100)
        m.assert_not_called()

    def test_unknown_machine_name_fails_closed(self, adapter_with_ws: ElegooAdapter) -> None:
        # No cached Name, and the attributes fetch returns nothing --
        # must refuse rather than assume FDM.
        with (
            mock.patch.object(adapter_with_ws, "_send_command", return_value=None),
            pytest.raises(PrinterError),
        ):
            adapter_with_ws.set_fan("part", 100)

    def test_uses_cached_name_without_a_round_trip(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter = self._fdm_adapter(adapter_with_ws)
        with (
            mock.patch.object(adapter, "_send_command") as attrs_call,
            mock.patch.object(adapter, "_send_command_checked", return_value={"Data": {"Ack": 0}}),
        ):
            adapter.set_fan("part", 100)
        attrs_call.assert_not_called()

    def test_fetches_attributes_when_name_not_cached(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter_with_ws._last_status.pop("Name", None)
        adapter_with_ws._last_status.pop("MachineName", None)
        with (
            mock.patch.object(
                adapter_with_ws, "_send_command",
                return_value={"Data": {"Name": "Centauri Carbon 2"}},
            ) as attrs_call,
            mock.patch.object(
                adapter_with_ws, "_send_command_checked", return_value={"Data": {"Ack": 0}},
            ),
        ):
            ok = adapter_with_ws.set_fan("part", 100)
        assert ok.ok and not ok.confirmed
        attrs_call.assert_called_once()


# ---------------------------------------------------------------------------
# File deletion
# ---------------------------------------------------------------------------


class TestDeleteFile:
    """Tests for delete_file."""

    def test_delete_file_success(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command_checked"):
            result = adapter_with_ws.delete_file("/local/test.gcode")
        assert result is True

    def test_delete_file_strips_path(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command_checked") as m:
            adapter_with_ws.delete_file("/local/subdir/test.gcode")
        data = m.call_args[0][1]
        assert data["Filename"] == "test.gcode"

    def test_delete_file_error(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(
            adapter_with_ws,
            "_send_command_checked",
            side_effect=PrinterError("fail"),
        ), pytest.raises(PrinterError):
            adapter_with_ws.delete_file("test.gcode")


# ---------------------------------------------------------------------------
# WebSocket connection management
# ---------------------------------------------------------------------------


class TestWebSocketConnection:
    """Tests for WebSocket connection and backoff."""

    def test_ensure_ws_raises_during_backoff(self) -> None:
        adapter = _adapter()
        adapter._backoff.record_failure()
        adapter._backoff.next_retry_time = time.monotonic() + 100
        with pytest.raises(PrinterError, match="backoff cooldown"):
            adapter._ensure_ws()

    def test_ensure_ws_import_error(self) -> None:
        adapter = _adapter()
        with mock.patch.dict("sys.modules", {"websocket": None}):
            with mock.patch("builtins.__import__", side_effect=ImportError("no module")):
                with pytest.raises(PrinterError, match="websocket-client"):
                    adapter._ensure_ws()

    def test_disconnect(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter_with_ws.disconnect()
        assert adapter_with_ws._ws is None
        assert adapter_with_ws._connected is False


# ---------------------------------------------------------------------------
# Backoff state
# ---------------------------------------------------------------------------


class TestBackoffState:
    """Tests for ReconnectBackoff dataclass."""

    def test_initial_state(self) -> None:
        bs = ReconnectBackoff()
        assert bs.attempt_count == 0
        assert bs.in_cooldown() is False

    def test_record_failure(self) -> None:
        bs = ReconnectBackoff()
        bs.record_failure()
        assert bs.attempt_count == 1
        assert bs.in_cooldown() is True

    def test_record_success_resets(self) -> None:
        bs = ReconnectBackoff()
        bs.record_failure()
        bs.record_failure()
        bs.record_success()
        assert bs.attempt_count == 0
        assert bs.in_cooldown() is False

    def test_exponential_backoff(self) -> None:
        bs = ReconnectBackoff()
        bs.record_failure()  # delay = 1s
        first_retry = bs.next_retry_time
        bs.record_failure()  # delay = 2s
        second_retry = bs.next_retry_time
        # Second retry should be further in the future.
        assert second_retry > first_retry


# ---------------------------------------------------------------------------
# Message handling
# ---------------------------------------------------------------------------


class TestMessageHandling:
    """Tests for _handle_message."""

    def test_status_update(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter_with_ws._handle_message({
            "Data": {
                "Cmd": 0,
                "Data": {"CurrentStatus": 13, "TempOfNozzle": 210.0},
                "RequestID": "",
                "MainboardID": MAINBOARD_ID,
            },
        })
        assert adapter_with_ws._last_status.get("CurrentStatus") == 13
        assert adapter_with_ws._last_status.get("TempOfNozzle") == 210.0

    def test_mainboard_id_discovery(self) -> None:
        adapter = ElegooAdapter(host=HOST)
        assert adapter._mainboard_id == ""
        adapter._handle_message({
            "Data": {
                "MainboardID": "DISCOVERED123",
                "Data": {},
            },
        })
        assert adapter._mainboard_id == "DISCOVERED123"

    def test_pending_response(self, adapter_with_ws: ElegooAdapter) -> None:
        import threading
        event = threading.Event()
        request_id = "test-req-123"
        adapter_with_ws._pending[request_id] = event

        adapter_with_ws._handle_message({
            "Data": {
                "Cmd": 258,
                "Data": {"FileList": []},
                "RequestID": request_id,
                "MainboardID": MAINBOARD_ID,
            },
        })
        assert event.is_set()
        assert request_id in adapter_with_ws._responses

    def test_invalid_data_ignored(self, adapter_with_ws: ElegooAdapter) -> None:
        # Should not raise.
        adapter_with_ws._handle_message({"Data": "not a dict"})
        adapter_with_ws._handle_message({})


# ---------------------------------------------------------------------------
# Send command
# ---------------------------------------------------------------------------


class TestSendCommand:
    """Tests for _send_command and _send_command_checked."""

    def test_send_command_fire_and_forget(self, adapter_with_ws: ElegooAdapter) -> None:
        result = adapter_with_ws._send_command(_CMD_STATUS_REQUEST)
        assert result is None
        adapter_with_ws._ws.send.assert_called_once()

    def test_send_command_with_timeout(self, adapter_with_ws: ElegooAdapter) -> None:
        # The command will time out because no response handler fires.
        result = adapter_with_ws._send_command(_CMD_STATUS_REQUEST, timeout=0.1)
        assert result is None  # timed out

    def test_send_command_raises_on_ws_error(self, adapter_with_ws: ElegooAdapter) -> None:
        adapter_with_ws._ws.send.side_effect = Exception("ws broken")
        with pytest.raises(PrinterError, match="couldn't send the command"):
            adapter_with_ws._send_command(_CMD_STATUS_REQUEST)

    def test_send_command_checked_no_response(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command", return_value=None):
            with pytest.raises(PrinterError, match="No response"):
                adapter_with_ws._send_command_checked(_CMD_START_PRINT)

    def test_send_command_checked_ack_failure(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(
            adapter_with_ws,
            "_send_command",
            return_value={"Data": {"Ack": 1}},
        ), pytest.raises(PrinterError, match="failed with ack code"):
            adapter_with_ws._send_command_checked(_CMD_START_PRINT)

    def test_send_command_checked_success(self, adapter_with_ws: ElegooAdapter) -> None:
        with mock.patch.object(
            adapter_with_ws,
            "_send_command",
            return_value={"Data": {"Ack": 0, "FileList": []}},
        ):
            resp = adapter_with_ws._send_command_checked(_CMD_LIST_FILES)
        assert resp is not None


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


class TestDiscovery:
    """Tests for UDP discovery."""

    def test_discover_no_printers(self) -> None:
        with mock.patch("socket.socket") as mock_socket_cls:
            mock_sock = mock.MagicMock()
            mock_socket_cls.return_value = mock_sock
            mock_sock.recvfrom.side_effect = TimeoutError()
            results = ElegooAdapter.discover(timeout=0.1)
        assert results == []

    def test_discover_returns_printer(self) -> None:
        response_data = json.dumps({
            "MainboardID": MAINBOARD_ID,
            "Name": "Centauri Carbon",
            "MachineName": "Centauri Carbon",
            "FirmwareVersion": "1.2.3",
        }).encode("utf-8")

        with mock.patch("socket.socket") as mock_socket_cls:
            mock_sock = mock.MagicMock()
            mock_socket_cls.return_value = mock_sock
            # First recvfrom returns data, second times out.
            mock_sock.recvfrom.side_effect = [
                (response_data, ("192.168.1.50", 3000)),
                TimeoutError(),
            ]
            results = ElegooAdapter.discover(timeout=0.1)

        assert len(results) == 1
        assert results[0]["host"] == "192.168.1.50"
        assert results[0]["mainboard_id"] == MAINBOARD_ID
        assert results[0]["type"] == "elegoo"


# ---------------------------------------------------------------------------
# Stream URL
# ---------------------------------------------------------------------------


class TestStreamUrl:
    """Tests for get_stream_url and stream_capability.

    Elegoo's published protocol (SDCP V3.0.0, command 386) answers an
    enable request with ``{"Ack": <code>, "VideoUrl": "..."}``; the adapter
    reports the stream from ``VideoUrl`` only, never reads ``StreamUrl``, and
    never offers an address the printer did not give.
    """

    @staticmethod
    def _reply(**data):
        return {"Cmd": 386, "Data": data, "RequestID": "r1"}

    def test_a_bare_video_url_is_opened_over_http_as_elegoos_own_ui_does(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        with mock.patch.object(
            adapter_with_ws, "_send_command",
            return_value=self._reply(Ack=0, VideoUrl="192.168.1.50:3031/video"),
        ):
            url = adapter_with_ws.get_stream_url()
        assert url == "http://192.168.1.50:3031/video"

    def test_a_video_url_with_its_own_scheme_is_kept(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        with mock.patch.object(
            adapter_with_ws, "_send_command",
            return_value=self._reply(Ack=0, VideoUrl="rtsp://192.168.1.50:554/video"),
        ):
            url = adapter_with_ws.get_stream_url()
        assert url == "rtsp://192.168.1.50:554/video"

    def test_no_reply_means_no_url_never_a_guessed_one(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        with mock.patch.object(adapter_with_ws, "_send_command", return_value=None):
            assert adapter_with_ws.get_stream_url() is None

    def test_the_old_key_is_not_read(self, adapter_with_ws: ElegooAdapter) -> None:
        """A ``StreamUrl`` in the reply is not read."""
        with mock.patch.object(
            adapter_with_ws, "_send_command",
            return_value={"Data": {"StreamUrl": "http://192.168.1.50:8080/stream"}},
        ):
            assert adapter_with_ws.get_stream_url() is None

    @pytest.mark.parametrize(
        ("ack", "words"),
        [(1, "simultaneous"), (2, "no camera"), (3, "unknown error")],
    )
    def test_a_refusal_code_is_named_in_the_printers_own_terms(
        self, adapter_with_ws: ElegooAdapter, ack: int, words: str
    ) -> None:
        with mock.patch.object(
            adapter_with_ws, "_send_command", return_value=self._reply(Ack=ack)
        ):
            assert adapter_with_ws.get_stream_url() is None
        cap = adapter_with_ws.stream_capability()
        assert cap.available is False
        assert words in (cap.reason or "").lower()

    def test_a_webrtc_printer_is_not_relayable_and_says_so(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        adapter_with_ws._last_status["Capabilities"] = [
            "FILE_TRANSFER", "PRINT_CONTROL", "VIDEO_STREAM", "VIDEO_WEBRTC",
        ]
        cap = adapter_with_ws.stream_capability()
        assert cap.available is False
        assert cap.channel == "webrtc"
        assert "webrtc" in (cap.reason or "").lower()
        assert "web" in (cap.reason or "").lower()

    def test_a_printer_without_video_stream_capability_says_so(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        adapter_with_ws._last_status["Capabilities"] = ["FILE_TRANSFER", "PRINT_CONTROL"]
        cap = adapter_with_ws.stream_capability()
        assert cap.available is False
        assert cap.channel is None
        assert "video" in (cap.reason or "").lower()

    def test_a_video_stream_printer_is_relayable_over_http(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        adapter_with_ws._last_status["Capabilities"] = [
            "FILE_TRANSFER", "PRINT_CONTROL", "VIDEO_STREAM",
        ]
        cap = adapter_with_ws.stream_capability()
        assert cap.available is True
        assert cap.channel == "http_mjpeg"

    def test_an_rtsp_answer_is_reported_as_rtsp(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        adapter_with_ws._last_status["Capabilities"] = ["VIDEO_STREAM"]
        with mock.patch.object(
            adapter_with_ws, "_send_command",
            return_value=self._reply(Ack=0, VideoUrl="rtsp://192.168.1.50:554/video"),
        ):
            adapter_with_ws.get_stream_url()
        cap = adapter_with_ws.stream_capability()
        assert cap.available is False
        assert cap.channel == "rtsp"

    def test_unknown_capabilities_are_tried_not_refused(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        """No attributes frame yet: the relay tries the printer rather than
        refusing on an absence."""
        adapter_with_ws._last_status.pop("Capabilities", None)
        cap = adapter_with_ws.stream_capability()
        assert cap.available is True
        assert cap.channel == "http_mjpeg"


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------


class TestHelpers:
    """Tests for _safe_float and _safe_int."""

    def test_safe_float_valid(self) -> None:
        assert _safe_float(42.5) == 42.5
        assert _safe_float("42.5") == 42.5
        assert _safe_float(0) == 0.0

    def test_safe_float_none(self) -> None:
        assert _safe_float(None) is None

    def test_safe_float_invalid(self) -> None:
        assert _safe_float("not a number") is None
        assert _safe_float([]) is None

    def test_safe_int_valid(self) -> None:
        assert _safe_int(42) == 42
        assert _safe_int("42") == 42
        assert _safe_int(0) == 0

    def test_safe_int_none(self) -> None:
        assert _safe_int(None) is None

    def test_safe_int_invalid(self) -> None:
        assert _safe_int("not a number") is None
        assert _safe_int([]) is None

    def test_safe_int_float(self) -> None:
        assert _safe_int(42.9) == 42


# ---------------------------------------------------------------------------
# Printer model self-report (get_printer_info)
# ---------------------------------------------------------------------------


class TestGetPrinterInfo:
    """Model self-report from SDCP's Name/MachineName attributes —
    canonical Kiln key when the name maps, the machine's own name
    verbatim otherwise.  Telemetry/display only."""

    def test_cached_machine_name_maps_to_canonical_key(self) -> None:
        adapter = _adapter()
        adapter._last_status = {"MachineName": "Centauri Carbon"}
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "elegoo_centauri_carbon"
        assert info.raw_model == "Centauri Carbon"
        assert info.source == "sdcp"

    def test_a_carbon_2_lands_on_its_own_row_not_the_carbon_and_not_verbatim(self) -> None:
        """The catalog keys the Carbon 2 family ``elegoo_centauri_carbon_2``,
        with the underscore the digit-collapsing rule would drop; the
        normalizer tries that spelling too, so the machine's own name maps."""
        adapter = _adapter()
        adapter._last_status = {"MachineName": "Centauri Carbon 2"}
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "elegoo_centauri_carbon_2"
        assert info.raw_model == "Centauri Carbon 2"

    def test_digit_spacing_normalizes_to_canonical_key(self) -> None:
        """"Neptune 4" must land on elegoo_neptune4, not elegoo_neptune_4."""
        adapter = _adapter()
        adapter._last_status = {"Name": "Neptune 4"}
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "elegoo_neptune4"

    def test_unmapped_name_reported_verbatim(self) -> None:
        adapter = _adapter()
        adapter._last_status = {"MachineName": "Workshop Special 9"}
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "Workshop Special 9"
        assert info.raw_model == "Workshop Special 9"

    def test_fresh_attributes_fetched_when_nothing_cached(self) -> None:
        adapter = _adapter()
        response = {"Data": {"MachineName": "Centauri Carbon"}}
        with mock.patch.object(
            adapter, "_send_command", return_value=response
        ) as m:
            info = adapter.get_printer_info()
        m.assert_called_once()
        assert info is not None
        assert info.model == "elegoo_centauri_carbon"

    def test_unreachable_printer_reports_nothing(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter, "_send_command", side_effect=PrinterError("down")
        ):
            assert adapter.get_printer_info() is None

    def test_machine_name_beats_user_device_name(self) -> None:
        """MachineName is the model; Name is the user's device name.
        When both are present the model field must win."""
        adapter = _adapter()
        adapter._last_status = {
            "Name": "garage printer",
            "MachineName": "Centauri Carbon",
        }
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "elegoo_centauri_carbon"
        assert info.raw_model == "Centauri Carbon"

    def test_user_device_name_never_reported_verbatim(self) -> None:
        """A renamed machine with no MachineName must not surface its
        nickname as a model — canonical match or nothing."""
        adapter = _adapter()
        adapter._last_status = {"Name": "garage printer"}
        assert adapter.get_printer_info() is None

    def test_non_dict_attribute_response_is_not_an_identity(self) -> None:
        adapter = _adapter()
        for body in ([], "text", None):
            with mock.patch.object(adapter, "_send_command", return_value=body):
                assert adapter.get_printer_info() is None

    def test_identity_channels_separate_model_from_device_name(self) -> None:
        adapter = _adapter()
        adapter._last_status = {"MachineName": "Centauri Carbon", "Name": "Neptune 4"}
        assert adapter.get_identity_channels() == {
            "sdcp_machine_name": "elegoo_centauri_carbon",
            "sdcp_device_name": "elegoo_neptune4",
        }

    def test_identity_channels_ignore_a_non_model_nickname(self) -> None:
        adapter = _adapter()
        adapter._last_status = {"MachineName": "Centauri Carbon", "Name": "garage"}
        assert adapter.get_identity_channels() == {
            "sdcp_machine_name": "elegoo_centauri_carbon"
        }


# ---------------------------------------------------------------------------
# Telemetry vintage — a cached state says how old it is
# ---------------------------------------------------------------------------


class TestTelemetryVintage:
    """SDCP is a push transport too, so the same honesty applies here.

    ``get_state`` asks the printer on every call, but the reply is not
    guaranteed: the wait is bounded, and a printer that answers nothing leaves
    the previous cache in place and reports it as ``connected=True``.  The age
    is what tells those two apart.
    """

    def test_pushed_state_reports_a_small_age(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        adapter_with_ws._handle_message({"Status": {"CurrentStatus": 13}})

        with mock.patch.object(adapter_with_ws, "_ensure_ws"), mock.patch.object(
            adapter_with_ws, "_send_command"
        ):
            state = adapter_with_ws.get_state()

        assert state.state is PrinterStatus.PRINTING
        assert state.state_age_seconds is not None
        assert state.state_age_seconds < 5.0
        assert state.staleness_note() is None

    def test_silent_printer_leaves_the_old_state_labelled_with_its_age(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        adapter_with_ws._handle_message({"Status": {"CurrentStatus": 13}})
        adapter_with_ws._print_state_time -= 300.0
        adapter_with_ws._last_state_time -= 300.0

        # The request goes out; nothing comes back.
        with mock.patch.object(adapter_with_ws, "_ensure_ws"), mock.patch.object(
            adapter_with_ws, "_send_command", return_value=None
        ):
            state = adapter_with_ws.get_state()

        # The age is the headline; the run state moves underneath it, where
        # `effective_state` and `is_occupied` keep reading it — so a stale
        # print still blocks a second one.
        assert state.state is PrinterStatus.STALE
        assert state.effective_state is PrinterStatus.PRINTING
        assert state.is_occupied is True
        assert state.is_stale() is True
        assert state.staleness_note() is not None

    def test_temperature_only_push_does_not_refresh_the_state_age(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        adapter_with_ws._handle_message({"Status": {"CurrentStatus": 13}})
        adapter_with_ws._print_state_time -= 300.0
        adapter_with_ws._last_state_time -= 300.0

        adapter_with_ws._handle_message({"Status": {"TempOfNozzle": 35.0}})

        with mock.patch.object(adapter_with_ws, "_ensure_ws"), mock.patch.object(
            adapter_with_ws, "_send_command"
        ):
            state = adapter_with_ws.get_state()

        # The frame landed in the cache; the READING, being past its budget,
        # carries no temperature at all — one rule for every push adapter
        # (``PrinterState.__post_init__``), so a stale state can never be
        # read beside a number that looks current.
        assert state.tool_temp_actual is None
        assert state.temperature_note is not None
        assert state.state_age_seconds is not None
        assert state.state_age_seconds > 295.0  # the state is not current
        assert state.is_stale() is True

    def test_never_pushed_state_claims_no_age(
        self, adapter_with_ws: ElegooAdapter
    ) -> None:
        with mock.patch.object(adapter_with_ws, "_ensure_ws"), mock.patch.object(
            adapter_with_ws, "_send_command"
        ):
            state = adapter_with_ws.get_state()

        assert state.state_age_seconds is None
        assert state.staleness_note() is None
