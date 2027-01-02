"""Tests for the Bambu Lab printer adapter.

Every public method of :class:`BambuAdapter` is exercised with mocked
MQTT and FTPS responses so the test suite runs without a real Bambu printer.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import ssl
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

import paho.mqtt.client as mqtt
import pytest

from kiln.printers.bambu import (
    _STATE_MAP,
    BambuAdapter,
    _ImplicitFTP_TLS,
)
from kiln.printers.base import (
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterFile,
    PrinterStatus,
    PrintResult,
    UploadResult,
    silence_in_words,
)

# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------

HOST = "192.168.1.100"
ACCESS_CODE = "12345678"
SERIAL = "01P00A000000001"
#: A serial prefix that names no model, so the camera transport is not decided.
UNPLACED_SERIAL = "ZZZ00A000000001"


def _clock_past_deadline() -> Any:
    """A monotonic clock that leaps 100s per read, so every wait times out.

    Unbounded on purpose: a finite ``side_effect`` list pins the exact NUMBER
    of clock reads on the path under test, so adding one anywhere (the
    idle-release activity stamp did) fails these with a bare
    ``StopIteration`` that says nothing about the behavior they assert.

    ADVANCING, not repeating, and that part is load-bearing.  A clock stuck
    at one value satisfies ``while now() < deadline`` forever whenever the
    deadline is computed from a read taken at that same value — a finite
    list breaks such a loop by raising StopIteration, so swapping it for a
    constant turns a passing test into a hung suite.  Always moving
    forward means any deadline loop terminates on its next read.
    """
    return itertools.count(0.0, 100.0)


def _adapter(**kwargs: Any) -> BambuAdapter:
    """Create a :class:`BambuAdapter` with sensible test defaults."""
    defaults: dict[str, Any] = {
        "host": HOST,
        "access_code": ACCESS_CODE,
        "serial": SERIAL,
        "timeout": 2,
    }
    defaults.update(kwargs)
    return BambuAdapter(**defaults)


@pytest.fixture
def adapter_with_mqtt() -> BambuAdapter:
    """Create an adapter with pre-mocked MQTT connection state.

    This simulates a successfully connected MQTT client so that tests
    can exercise adapter methods without triggering real network calls.
    """
    adapter = _adapter()
    # Pre-populate the MQTT state to avoid actual connection.
    adapter._mqtt_connected.set()
    adapter._connected = True
    adapter._mqtt_client = mock.MagicMock()
    # Mock publish result.
    publish_result = mock.MagicMock()
    publish_result.wait_for_publish = mock.MagicMock()
    publish_result.rc = mqtt.MQTT_ERR_SUCCESS
    adapter._mqtt_client.publish.return_value = publish_result
    # Writes wait for the printer to show their effect; a mocked printer
    # never speaks, so do not charge every command the window.  Tests about
    # read-back set their own.
    adapter._confirm_window_s = 0.0
    # Pre-set a running state so start_print skips confirmation wait.
    adapter._last_status = {"gcode_state": "running"}
    # Stamp that state as having arrived AFTER whatever command a test is
    # about to send.  The push cache is only evidence about a job if the
    # frame postdates the command (see _wait_for_print_start), and a test
    # that pre-loads a status is describing what the printer said about
    # THIS print — not a leftover from a previous one.  Without the stamp
    # the default 0.0 makes every pre-loaded status read as stale, which
    # is the behavior the guard exists to produce and the opposite of
    # what these fixtures mean.  Tests about staleness set their own.
    adapter._last_state_time = float("inf")
    return adapter


@pytest.fixture(autouse=True)
def _pin_store_env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Use a writable temporary pin-store path for every test."""
    monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(tmp_path / "bambu_tls_pins.json"))


#: The one class whose subject IS the read-back, so it keeps the real method.
_READ_BACK_CLASS = "TestBambuAdapterReadPrintFile"


@pytest.fixture(autouse=True)
def _no_read_back(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Make the pre-print gate's read-back a non-event for every other test.

    ``start_print`` asks the adapter for the printer's own copy of the file
    (``kiln.printers.print_gate._fetch_printer_copy``) before starting it by
    name.  These tests mock MQTT but not FTPS, so the real
    ``read_print_file`` dials 192.168.1.100 for real, times out through
    ``_ftp_connect``'s retries, and the gate then refuses the start — which
    turns every start_print unit test (they are about the MQTT command, not
    the file gate) red and costs minutes.

    Returning ``None`` is the BASE adapter's semantics, which the gate
    already handles: "this backend cannot read this one back" -> soft-pass.
    The refuse/soft-pass rules are pinned by
    ``kiln/tests/test_print_gate.py::TestFileOnPrinterIsRead``, and Bambu's
    real FTPS read-back is pinned by :data:`_READ_BACK_CLASS`, which opts
    out of this fixture.
    """
    if getattr(request.cls, "__name__", None) == _READ_BACK_CLASS:
        return
    monkeypatch.setattr(
        BambuAdapter, "read_print_file", lambda self, file_name: None,
    )


@pytest.fixture
def mock_ftp_class() -> mock.MagicMock:
    """Create a mock _ImplicitFTP_TLS class that returns a configured mock instance."""
    import ftplib as _ftplib

    mock_ftp = mock.MagicMock()
    mock_ftp.connect = mock.MagicMock()
    mock_ftp.login = mock.MagicMock()
    mock_ftp.prot_p = mock.MagicMock()
    mock_ftp.mlsd = mock.MagicMock(return_value=[])
    mock_ftp.storbinary = mock.MagicMock()
    mock_ftp.delete = mock.MagicMock()
    mock_ftp.quit = mock.MagicMock()
    mock_ftp.close = mock.MagicMock()

    # Default: simulate X1/P1 printer (/model fails, /sdcard succeeds).
    def _cwd_side_effect(path: str) -> None:
        if path == "/model":
            raise _ftplib.error_perm("550 No such directory")

    mock_ftp.cwd = mock.MagicMock(side_effect=_cwd_side_effect)
    mock_sock = mock.MagicMock()
    mock_sock.getpeercert.return_value = b"fake-cert-der"
    mock_ftp.sock = mock_sock
    return mock_ftp


# ---------------------------------------------------------------------------
# Constructor tests
# ---------------------------------------------------------------------------

class TestBambuAdapterInit:
    """Tests for adapter construction and validation."""

    def test_empty_host_raises(self) -> None:
        with pytest.raises(ValueError, match="host must not be empty"):
            BambuAdapter(host="", access_code=ACCESS_CODE, serial=SERIAL)

    def test_empty_access_code_raises(self) -> None:
        with pytest.raises(ValueError, match="access_code must not be empty"):
            BambuAdapter(host=HOST, access_code="", serial=SERIAL)

    def test_empty_serial_raises(self) -> None:
        with pytest.raises(ValueError, match="serial must not be empty"):
            BambuAdapter(host=HOST, access_code=ACCESS_CODE, serial="")

    def test_valid_construction(self) -> None:
        adapter = _adapter()
        assert adapter._host == HOST
        assert adapter._access_code == ACCESS_CODE
        assert adapter._serial == SERIAL

    def test_timeout_stored(self) -> None:
        adapter = _adapter(timeout=15)
        assert adapter._timeout == 15

    def test_default_tls_mode_is_pin(self) -> None:
        adapter = _adapter()
        assert adapter._tls_mode == "pin"

    def test_invalid_tls_mode_raises(self) -> None:
        with pytest.raises(ValueError, match="tls_mode must be one of"):
            BambuAdapter(
                host=HOST,
                access_code=ACCESS_CODE,
                serial=SERIAL,
                tls_mode="bogus",
            )

    def test_invalid_tls_fingerprint_raises(self) -> None:
        with pytest.raises(ValueError, match="tls_fingerprint must be a SHA-256 fingerprint"):
            BambuAdapter(
                host=HOST,
                access_code=ACCESS_CODE,
                serial=SERIAL,
                tls_fingerprint="short",
            )

    def test_tls_context_floors_at_tls12_in_all_modes(self) -> None:
        import ssl

        for mode in ("pin", "ca", "insecure"):
            adapter = _adapter(tls_mode=mode)
            ctx = adapter._build_tls_context()
            assert ctx.minimum_version >= ssl.TLSVersion.TLSv1_2

    def test_topics_constructed_from_serial(self) -> None:
        adapter = _adapter()
        assert adapter._topic_report == f"device/{SERIAL}/report"
        assert adapter._topic_request == f"device/{SERIAL}/request"

    def test_initial_state_disconnected(self) -> None:
        adapter = _adapter()
        assert adapter._connected is False
        assert adapter._mqtt_client is None
        assert not adapter._mqtt_connected.is_set()

    def test_initial_status_empty(self) -> None:
        adapter = _adapter()
        assert adapter._last_status == {}

    def test_repr(self) -> None:
        adapter = _adapter()
        repr_str = repr(adapter)
        assert "BambuAdapter" in repr_str
        assert HOST in repr_str
        assert SERIAL in repr_str


# ---------------------------------------------------------------------------
# Properties tests
# ---------------------------------------------------------------------------

class TestBambuAdapterProperties:
    """Tests for name and capabilities properties."""

    def test_name_property(self) -> None:
        adapter = _adapter()
        assert adapter.name == "bambu"

    def test_capabilities_type(self) -> None:
        caps = _adapter().capabilities
        assert isinstance(caps, PrinterCapabilities)

    def test_capabilities_can_upload(self) -> None:
        caps = _adapter().capabilities
        assert caps.can_upload is True

    def test_capabilities_can_set_temp(self) -> None:
        caps = _adapter().capabilities
        assert caps.can_set_temp is True

    def test_capabilities_can_send_gcode(self) -> None:
        caps = _adapter().capabilities
        assert caps.can_send_gcode is True

    def test_capabilities_can_pause(self) -> None:
        caps = _adapter().capabilities
        assert caps.can_pause is True

    def test_capabilities_supported_extensions(self) -> None:
        caps = _adapter().capabilities
        assert ".3mf" in caps.supported_extensions
        assert ".gcode" in caps.supported_extensions
        assert ".gco" in caps.supported_extensions


# ---------------------------------------------------------------------------
# State map tests
# ---------------------------------------------------------------------------

class TestStateMap:
    """Tests for the gcode_state to PrinterStatus mapping."""

    @pytest.mark.parametrize(
        "gcode_state, expected",
        [
            ("idle", PrinterStatus.IDLE),
            ("finish", PrinterStatus.IDLE),
            ("running", PrinterStatus.PRINTING),
            ("prepare", PrinterStatus.BUSY),
            ("slicing", PrinterStatus.BUSY),
            ("init", PrinterStatus.BUSY),
            ("pause", PrinterStatus.PAUSED),
            ("failed", PrinterStatus.ERROR),
            ("offline", PrinterStatus.OFFLINE),
            ("unknown", PrinterStatus.UNKNOWN),
        ],
    )
    def test_state_mapping(self, gcode_state: str, expected: PrinterStatus) -> None:
        assert _STATE_MAP[gcode_state] == expected

    def test_unknown_state_defaults_to_unknown(self) -> None:
        # Any state not in _STATE_MAP should default to UNKNOWN when used
        # via .get() in get_state()
        assert _STATE_MAP.get("nonexistent_state", PrinterStatus.UNKNOWN) == PrinterStatus.UNKNOWN


# ---------------------------------------------------------------------------
# get_state tests
# ---------------------------------------------------------------------------

class TestBambuAdapterGetState:
    """Tests for the get_state method."""

    @pytest.mark.parametrize(
        ("extruder", "tool"),
        [
            pytest.param({"state": 0x02, "info": [{"id": 0}, {"id": 1}]}, 0, id="two nozzles, the first active"),
            pytest.param({"state": 0x12, "info": [{"id": 0}, {"id": 1}]}, 1, id="two nozzles, the second active"),
            pytest.param({"state": 0x01, "info": [{"id": 0}]}, None, id="one nozzle"),
            pytest.param({"info": [{"id": 0}, {"id": 1}]}, None, id="no state word"),
            pytest.param({"state": 0x32, "info": [{"id": 0}, {"id": 1}]}, None, id="an active nozzle it does not have"),
            pytest.param(None, None, id="no extruder block"),
        ],
    )
    def test_the_reading_says_which_nozzle_is_active(
        self, adapter_with_mqtt: BambuAdapter, extruder: dict[str, Any] | None, tool: int | None
    ) -> None:
        status: dict[str, Any] = {"gcode_state": "running", "nozzle_temper": 219.5, "nozzle_target_temper": 220.0}
        if extruder is not None:
            status["device"] = {"extruder": extruder}
        adapter_with_mqtt._last_status = status

        state = adapter_with_mqtt.get_state()

        assert state.active_tool == tool
        assert (state.tool_temp_actual, state.tool_temp_target) == (219.5, 220.0)

    def test_idle_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "idle",
            "nozzle_temper": 25.0,
            "nozzle_target_temper": 0.0,
            "bed_temper": 22.0,
            "bed_target_temper": 0.0,
        }

        state = adapter_with_mqtt.get_state()

        assert state.connected is True
        assert state.state == PrinterStatus.IDLE
        assert state.tool_temp_actual == 25.0
        assert state.tool_temp_target == 0.0
        assert state.bed_temp_actual == 22.0
        assert state.bed_temp_target == 0.0

    def test_printing_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "nozzle_temper": 210.0,
            "nozzle_target_temper": 210.0,
            "bed_temper": 60.0,
            "bed_target_temper": 60.0,
        }

        state = adapter_with_mqtt.get_state()

        assert state.connected is True
        assert state.state == PrinterStatus.PRINTING
        assert state.tool_temp_actual == 210.0

    def test_paused_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "pause"}

        state = adapter_with_mqtt.get_state()

        assert state.state == PrinterStatus.PAUSED

    def test_error_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "failed"}

        state = adapter_with_mqtt.get_state()

        assert state.state == PrinterStatus.ERROR

    def test_busy_prepare_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "prepare"}

        state = adapter_with_mqtt.get_state()

        assert state.state == PrinterStatus.BUSY

    def test_busy_slicing_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "slicing"}

        state = adapter_with_mqtt.get_state()

        assert state.state == PrinterStatus.BUSY

    def test_unknown_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "garbage_state"}

        state = adapter_with_mqtt.get_state()

        assert state.state == PrinterStatus.UNKNOWN

    def test_missing_gcode_state_defaults_to_unknown(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "nozzle_temper": 25.0,
        }

        state = adapter_with_mqtt.get_state()

        assert state.state == PrinterStatus.UNKNOWN

    def test_non_string_gcode_state_handled(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": 12345}

        state = adapter_with_mqtt.get_state()

        assert state.state == PrinterStatus.UNKNOWN

    def test_offline_on_mqtt_failure(self) -> None:
        adapter = _adapter()
        # Don't set up MQTT - it will fail to connect.
        with mock.patch.object(adapter, "_ensure_mqtt", side_effect=PrinterError("Connection failed")):
            state = adapter.get_state()

        assert state.connected is False
        assert state.state == PrinterStatus.OFFLINE

    def test_state_with_temperatures(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "nozzle_temper": 215.5,
            "nozzle_target_temper": 220.0,
            "bed_temper": 65.3,
            "bed_target_temper": 70.0,
        }

        state = adapter_with_mqtt.get_state()

        assert state.tool_temp_actual == 215.5
        assert state.tool_temp_target == 220.0
        assert state.bed_temp_actual == 65.3
        assert state.bed_temp_target == 70.0

    def test_state_missing_temperatures(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "idle"}

        state = adapter_with_mqtt.get_state()

        assert state.tool_temp_actual is None
        assert state.tool_temp_target is None
        assert state.bed_temp_actual is None
        assert state.bed_temp_target is None


# ---------------------------------------------------------------------------
# Stale "failed" state after cancel
# ---------------------------------------------------------------------------


class TestBambuAdapterStaleCancelState:
    """Tests that gcode_state="failed" with print_error=0 maps to IDLE, so a
    printer reporting no error passes preflight checks."""

    def test_failed_with_print_error_zero_maps_to_idle(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "failed", "print_error": 0}
        state = adapter_with_mqtt.get_state()
        assert state.state == PrinterStatus.IDLE

    def test_failed_with_print_error_zero_string_maps_to_idle(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "failed", "print_error": "0"}
        state = adapter_with_mqtt.get_state()
        assert state.state == PrinterStatus.IDLE

    def test_failed_with_nonzero_print_error_maps_to_error(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "failed", "print_error": 318734337}
        state = adapter_with_mqtt.get_state()
        assert state.state == PrinterStatus.ERROR

    def test_failed_with_no_print_error_key_maps_to_error(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "failed"}
        state = adapter_with_mqtt.get_state()
        assert state.state == PrinterStatus.ERROR

    def test_failed_with_print_error_zero_still_reports_error_code(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "failed", "print_error": 0}
        state = adapter_with_mqtt.get_state()
        assert state.print_error == 0

    def test_failed_uppercase_with_print_error_zero_maps_to_idle(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "FAILED", "print_error": 0}
        state = adapter_with_mqtt.get_state()
        assert state.state == PrinterStatus.IDLE


# ---------------------------------------------------------------------------
# get_job tests
# ---------------------------------------------------------------------------

class TestBambuAdapterGetJob:
    """Tests for the get_job method."""

    def test_active_job(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_file": "model.3mf",
            "mc_percent": 50,
            "mc_remaining_time": 60,  # 60 minutes remaining
        }

        job = adapter_with_mqtt.get_job()

        assert isinstance(job, JobProgress)
        assert job.file_name == "model.3mf"
        assert job.completion == 50.0
        assert job.print_time_left_seconds == 3600  # 60 * 60

    def test_job_with_subtask_name(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "subtask_name": "test_print.3mf",
            "mc_percent": 25,
            "mc_remaining_time": 120,
        }

        job = adapter_with_mqtt.get_job()

        assert job.file_name == "test_print.3mf"

    @pytest.mark.parametrize(("report", "named"), [
        # A file field that holds only a plate path gives way to the job's name.
        ({"gcode_file": "/data/Metadata/plate_1.gcode", "subtask_name": "test2.gcode"}, "test2.gcode"),
        ({"gcode_file": "/data/Metadata/plate_12.gcode", "subtask_name": "Scraper Grip"}, "Scraper Grip"),
        ({"gcode_file": "/data/Metadata/plate_1.gcode", "subtask_name": ""}, "/data/Metadata/plate_1.gcode"),
        ({"gcode_file": "my_plate_1.gcode", "subtask_name": "other"}, "my_plate_1.gcode"),
        ({"gcode_file": "", "subtask_name": "bench.gcode"}, "bench.gcode"),
        ({"gcode_file": "", "subtask_name": ""}, None),
    ])
    def test_a_job_is_named_as_the_person_knows_it(self, adapter_with_mqtt: BambuAdapter, report, named) -> None:
        adapter_with_mqtt._last_status = {**report, "gcode_state": "RUNNING", "mc_percent": 5}
        assert adapter_with_mqtt.get_job().file_name == named

    def test_gcode_file_takes_precedence(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_file": "primary.3mf",
            "subtask_name": "fallback.3mf",
            "mc_percent": 10,
        }

        job = adapter_with_mqtt.get_job()

        assert job.file_name == "primary.3mf"

    def test_no_active_job(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {}

        job = adapter_with_mqtt.get_job()

        assert job.file_name is None
        assert job.completion is None

    def test_completed_job(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_file": "finished.3mf",
            "mc_percent": 100,
            "mc_remaining_time": 0,
        }

        job = adapter_with_mqtt.get_job()

        assert job.completion == 100.0
        assert job.print_time_left_seconds == 0

    def test_job_elapsed_is_measured_not_extrapolated(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """Elapsed comes from the start Kiln witnessed, or it is not reported.

        Extrapolating elapsed from the percentage is a tautology: "elapsed =
        (remaining / 0.5) - remaining = remaining".  At 50 % that looks
        plausible; at 99 % with one minute left the same formula gives
        5940 s, and the web would render "1h 39m" for a print that has run
        about half an hour.  It is never a measurement of time, only a
        restatement of the percentage.
        """
        from kiln.printers import progress_motion as pm

        adapter_with_mqtt._last_status = {
            "gcode_file": "test.3mf",
            "mc_percent": 50,
            "mc_remaining_time": 30,  # 30 minutes
        }

        pm.reset_progress_observations()
        try:
            # Kiln did not start this print, so it cannot know when it began.
            assert adapter_with_mqtt.get_job().print_time_seconds is None

            # With a witnessed start, elapsed is the real clock — and stays
            # the real clock whatever the percentage says.
            pm.note_job_start(adapter_with_mqtt, "test.3mf")
            elapsed = adapter_with_mqtt.get_job().print_time_seconds
            assert elapsed is not None and 0 <= elapsed < 5

            adapter_with_mqtt._last_status["mc_percent"] = 99
            adapter_with_mqtt._last_status["mc_remaining_time"] = 1
            still_measured = adapter_with_mqtt.get_job().print_time_seconds
            assert still_measured is not None and still_measured < 5
            assert still_measured != 5940  # what the old formula returned here
        finally:
            pm.reset_progress_observations()

    def test_job_zero_percent_no_elapsed(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_file": "test.3mf",
            "mc_percent": 0,
            "mc_remaining_time": 120,
        }

        job = adapter_with_mqtt.get_job()

        # Can't calculate elapsed time when 0% complete
        assert job.print_time_seconds is None

    def test_job_on_mqtt_failure(self) -> None:
        adapter = _adapter()
        with mock.patch.object(adapter, "_get_cached_status", side_effect=PrinterError("Failed")):
            job = adapter.get_job()

        # Should return empty JobProgress on failure
        assert job.file_name is None
        assert job.completion is None


# ---------------------------------------------------------------------------
# list_files tests
# ---------------------------------------------------------------------------

class TestBambuAdapterListFiles:
    """Tests for the list_files method."""

    def test_normal_listing(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        mock_ftp_class.mlsd.return_value = [
            ("test.3mf", {"type": "file", "size": "12345", "modify": "20241201120000"}),
            ("print.gcode", {"type": "file", "size": "67890", "modify": "20241202150000"}),
        ]

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 2
        assert all(isinstance(f, PrinterFile) for f in files)
        assert files[0].name == "test.3mf"
        assert files[0].path == "/sdcard/test.3mf"
        assert files[0].size_bytes == 12345
        assert files[1].name == "print.gcode"

    def test_empty_listing(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        mock_ftp_class.mlsd.return_value = [
            (".", {"type": "dir"}),
            ("..", {"type": "dir"}),
        ]

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert files == []

    def test_directories_skipped(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        mock_ftp_class.mlsd.return_value = [
            (".", {"type": "dir"}),
            ("..", {"type": "dir"}),
            ("subfolder", {"type": "dir"}),
            ("actual_file.3mf", {"type": "file", "size": "1000"}),
        ]

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 1
        assert files[0].name == "actual_file.3mf"

    def test_ftp_connection_error(self, adapter_with_mqtt: BambuAdapter) -> None:
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS") as mock_ftp_cls:
            mock_ftp_cls.return_value.connect.side_effect = Exception("Connection refused")
            with pytest.raises(PrinterError, match="file connection"):
                adapter_with_mqtt.list_files()

    def test_ftp_mlsd_error(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        mock_ftp_class.mlsd.side_effect = Exception("MLSD failed")

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                pytest.raises(PrinterError, match="couldn't list the printer's files"):
            adapter_with_mqtt.list_files()

    def test_mlsd_502_falls_back_to_nlst(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        import ftplib

        mock_ftp_class.mlsd.side_effect = ftplib.error_perm("502 Command not implemented")
        mock_ftp_class.nlst.return_value = ["/sdcard/test.3mf", "/sdcard/print.gcode"]

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 2
        assert files[0].name == "test.3mf"
        assert files[0].path == "/sdcard/test.3mf"
        assert files[0].size_bytes is None
        assert files[0].date is None
        assert files[1].name == "print.gcode"

    def test_mlsd_502_nlst_fails_falls_back_to_list(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        import ftplib

        mock_ftp_class.mlsd.side_effect = ftplib.error_perm("502 Command not implemented")
        mock_ftp_class.nlst.side_effect = ftplib.error_perm("502 Command not implemented")

        def fake_retrlines(cmd: str, callback: Any) -> str:
            callback("-rw-r--r-- 1 user group 12345 Jan  1 12:00 model.3mf")
            callback("drw-r--r-- 1 user group  4096 Jan  1 12:00 subdir")
            return "226 Transfer complete"

        mock_ftp_class.retrlines = fake_retrlines

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 1
        assert files[0].name == "model.3mf"
        assert files[0].path == "/sdcard/model.3mf"
        assert files[0].size_bytes == 12345

    def test_mlsd_non_502_error_still_raises(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        import ftplib

        mock_ftp_class.mlsd.side_effect = ftplib.error_perm("550 Permission denied")

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                pytest.raises(PrinterError, match="couldn't list the printer's files"):
            adapter_with_mqtt.list_files()

    def test_nlst_skips_dot_entries(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        import ftplib

        mock_ftp_class.mlsd.side_effect = ftplib.error_perm("502 Command not implemented")
        mock_ftp_class.nlst.return_value = [".", "..", "/sdcard/file.3mf"]

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 1
        assert files[0].name == "file.3mf"

    def test_file_without_size(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        mock_ftp_class.mlsd.return_value = [
            ("nosize.3mf", {"type": "file", "modify": "20241201120000"}),
        ]

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 1
        assert files[0].size_bytes is None

    def test_file_without_modify(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        mock_ftp_class.mlsd.return_value = [
            ("nodate.3mf", {"type": "file", "size": "1000"}),
        ]

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 1
        assert files[0].date is None

    def test_ftp_quit_called(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        mock_ftp_class.mlsd.return_value = []

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            adapter_with_mqtt.list_files()

        mock_ftp_class.quit.assert_called_once()



# ---------------------------------------------------------------------------
# list_files NLST fallback tests (LIST answered with 550)
# ---------------------------------------------------------------------------

class TestListFilesNlstFallback:
    """Tests for LIST → NLST fallback when the printer returns 550."""

    def test_list_falls_back_to_nlst_on_550(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        import ftplib as _ftplib

        # MLSD fails with 502, NLST fails, LIST fails with 550 → retry NLST.
        mock_ftp_class.mlsd.side_effect = _ftplib.error_perm("502 Command not implemented")

        # First NLST call fails, second (fallback from LIST 550) succeeds.
        mock_ftp_class.nlst.side_effect = [
            _ftplib.error_perm("500 NLST failed"),
            ["/sdcard/benchy.3mf", "/sdcard/cube.gcode"],
        ]
        mock_ftp_class.retrlines.side_effect = _ftplib.error_perm("550 Not supported")

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 2
        assert files[0].name == "benchy.3mf"
        assert files[0].path == "/sdcard/benchy.3mf"
        assert files[0].size_bytes is None
        assert files[1].name == "cube.gcode"

        # NLST was called twice (first attempt + fallback from LIST 550).
        assert mock_ftp_class.nlst.call_count == 2

    def test_list_uses_list_when_available(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        import ftplib as _ftplib

        # MLSD fails with 502, NLST fails, LIST succeeds.
        mock_ftp_class.mlsd.side_effect = _ftplib.error_perm("502 Command not implemented")
        mock_ftp_class.nlst.side_effect = _ftplib.error_perm("500 NLST failed")

        def fake_retrlines(cmd: str, callback: Any) -> str:
            callback("-rw-r--r-- 1 user group 12345 Jan  1 12:00 benchy.3mf")
            return "226 Transfer complete"

        mock_ftp_class.retrlines = fake_retrlines

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 1
        assert files[0].name == "benchy.3mf"
        assert files[0].path == "/sdcard/benchy.3mf"
        assert files[0].size_bytes == 12345
        # NLST was only called once (the initial attempt), not as fallback.
        assert mock_ftp_class.nlst.call_count == 1

    def test_a1_storage_path_with_nlst_fallback(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        import ftplib as _ftplib

        # Simulate A1 printer: /model succeeds in _detect_storage_path.
        mock_ftp_class.cwd = mock.MagicMock()  # All cwd calls succeed.

        # MLSD fails with 502, NLST fails, LIST fails with 550, NLST retry works.
        mock_ftp_class.mlsd.side_effect = _ftplib.error_perm("502 Command not implemented")
        mock_ftp_class.nlst.side_effect = [
            _ftplib.error_perm("500 NLST failed"),
            ["/model/plate_1.3mf"],
        ]
        mock_ftp_class.retrlines.side_effect = _ftplib.error_perm("550 Not supported")

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            files = adapter_with_mqtt.list_files()

        assert len(files) == 1
        assert files[0].name == "plate_1.3mf"
        assert files[0].path == "/model/plate_1.3mf"

    def test_list_non_550_error_still_raises(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        import ftplib as _ftplib

        # MLSD fails with 502, NLST fails, LIST fails with 530 (auth error).
        mock_ftp_class.mlsd.side_effect = _ftplib.error_perm("502 Command not implemented")
        mock_ftp_class.nlst.side_effect = _ftplib.error_perm("500 NLST failed")
        mock_ftp_class.retrlines.side_effect = _ftplib.error_perm("530 Not logged in")

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                pytest.raises(PrinterError, match="couldn't list the printer's files"):
            adapter_with_mqtt.list_files()


# ---------------------------------------------------------------------------
# upload_file tests
# ---------------------------------------------------------------------------

def _sliced_plate(path) -> None:
    """A minimal plate the upload door accepts: sliced, with its preview
    family (the door refuses a text file named .3mf, by design)."""
    import io
    import zipfile

    from PIL import Image

    from kiln.printers.bambu_3mf import _BAMBU_THUMBNAIL_SPECS, _REQUIRED_TILE_SLOTS

    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", "G28\nG1 X1\n")
        for slot in _REQUIRED_TILE_SLOTS:
            b = io.BytesIO()
            Image.new("RGB", _BAMBU_THUMBNAIL_SPECS[slot], (90, 90, 90)).save(b, format="PNG")
            zf.writestr(slot, b.getvalue())
        b = io.BytesIO()
        Image.new("RGB", (512, 512), (90, 90, 90)).save(b, format="PNG")
        zf.writestr("Metadata/plate_no_light_1.png", b.getvalue())  # the slicer's own witness


class TestBambuAdapterUploadFile:
    """Tests for the upload_file method."""

    def test_successful_upload(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock, tmp_path: Any) -> None:
        test_file = tmp_path / "test.3mf"
        _sliced_plate(test_file)

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            result = adapter_with_mqtt.upload_file(str(test_file))

        assert isinstance(result, UploadResult)
        assert result.success is True
        assert result.file_name == "test.3mf"
        assert result.message.startswith("Sent")
        mock_ftp_class.storbinary.assert_called_once()

    def test_file_not_found(self, adapter_with_mqtt: BambuAdapter) -> None:
        with pytest.raises(FileNotFoundError, match="Local file not found"):
            adapter_with_mqtt.upload_file("/nonexistent/path/file.3mf")

    def test_ftp_connection_error(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        test_file = tmp_path / "test.3mf"
        _sliced_plate(test_file)

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS") as mock_ftp_cls:
            mock_ftp_cls.return_value.connect.side_effect = Exception("Connection refused")
            with pytest.raises(PrinterError, match="file connection"):
                adapter_with_mqtt.upload_file(str(test_file))

    def test_ftp_upload_error(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock, tmp_path: Any) -> None:
        test_file = tmp_path / "test.3mf"
        _sliced_plate(test_file)
        mock_ftp_class.storbinary.side_effect = Exception("Upload failed")

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                pytest.raises(PrinterError, match="The upload didn't finish"):
            adapter_with_mqtt.upload_file(str(test_file))

    def test_permission_error(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock, tmp_path: Any) -> None:
        test_file = tmp_path / "locked.3mf"
        _sliced_plate(test_file)
        real_open = open

        def selective_open(path, *args, **kwargs):
            candidate = os.path.abspath(os.fspath(path))
            if candidate == os.path.abspath(str(test_file)):
                raise PermissionError("no read")
            return real_open(path, *args, **kwargs)

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                mock.patch("builtins.open", side_effect=selective_open), \
                pytest.raises(PrinterError, match="isn't allowed to read"):
            adapter_with_mqtt.upload_file(str(test_file))

    def test_ftp_quit_called_on_success(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock, tmp_path: Any) -> None:
        test_file = tmp_path / "test.3mf"
        _sliced_plate(test_file)

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            adapter_with_mqtt.upload_file(str(test_file))

        mock_ftp_class.quit.assert_called_once()


# ---------------------------------------------------------------------------
# start_print tests
# ---------------------------------------------------------------------------

class TestBambuAdapterStartPrint:
    """Tests for the start_print method."""

    def test_start_3mf_file(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.start_print("model.3mf")

        assert isinstance(result, PrintResult)
        assert result.success is True
        assert "model.3mf" in result.message

        # Verify MQTT publish was called with project_file command
        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["command"] == "project_file"
        assert payload["print"]["subtask_name"] == "model"

    def test_start_gcode_file(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.start_print("test.gcode")

        assert result.success is True

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["command"] == "gcode_file"
        assert "/sdcard/model/test.gcode" in payload["print"]["param"]

    def test_start_print_strips_path(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.start_print("/sdcard/subdir/model.3mf")

        assert result.success is True

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["subtask_name"] == "model"

    def test_start_print_gcode_with_full_path(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.start_print("/sdcard/test.gcode")

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        # Full path should be preserved for gcode files
        assert payload["print"]["param"] == "/sdcard/test.gcode"

    def test_start_print_3mf_uppercase(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.start_print("MODEL.3MF")

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["command"] == "project_file"


# ---------------------------------------------------------------------------
# Print control tests
# ---------------------------------------------------------------------------

class TestBambuAdapterPrintControl:
    """Tests for cancel, pause, resume operations."""

    def test_cancel_print(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.cancel_print()

        assert isinstance(result, PrintResult)
        assert result.success is True
        assert "cancelled" in result.message.lower()

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["command"] == "stop"

    def test_pause_print(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.pause_print()

        assert result.success is True
        assert "paused" in result.message.lower()

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["command"] == "pause"

    def test_resume_print(self, adapter_with_mqtt: BambuAdapter) -> None:
        # The not-paused gate lives in the base resume_print() template; this
        # exercises the transport impl directly.
        result = adapter_with_mqtt._resume_print_impl()

        assert result.success is True
        assert "resumed" in result.message.lower()

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["command"] == "resume"

    def test_emergency_stop(self, adapter_with_mqtt: BambuAdapter) -> None:
        """Sent is not stopped: a printer still reporting running was not stopped.

        Asserting success for any send would report an emergency stop as
        done while the printer kept running.
        """
        _printer_answers_stop(adapter_with_mqtt, gcode_state="RUNNING")

        result = adapter_with_mqtt.emergency_stop()

        assert isinstance(result, PrintResult)
        assert result.success is False
        assert "not confirmed" in result.message.lower()
        assert "stop it at the machine" in result.message.lower()


def _published(adapter: BambuAdapter) -> list[dict[str, Any]]:
    """Every payload the adapter published, in order."""
    return [json.loads(call.args[1]) for call in adapter._mqtt_client.publish.call_args_list]


def _printer_answers_stop(adapter: BambuAdapter, **frame: Any) -> None:
    """The printer reports *frame* the moment the ``stop`` command reaches it."""
    delivered = adapter._mqtt_client.publish.return_value

    def _publish(topic: str, payload: str, qos: int = 0) -> Any:
        if json.loads(payload).get("print", {}).get("command") == "stop":
            _push(adapter, **frame)
        return delivered

    adapter._mqtt_client.publish.side_effect = _publish


def _printer_answers_status_request(adapter: BambuAdapter, **frame: Any) -> None:
    """An idle printer: silent through the stop, it reports *frame* only when asked."""
    delivered = adapter._mqtt_client.publish.return_value

    def _publish(topic: str, payload: str, qos: int = 0) -> Any:
        if json.loads(payload).get("pushing", {}).get("command") == "pushall":
            _push(adapter, **frame)
        return delivered

    adapter._mqtt_client.publish.side_effect = _publish


def _naps_taken(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record every wait a call makes, and make each one free.

    A read-back that answers on its FIRST look never waits; one that sits out
    its window waits at least once.  Recording the waits says which happened
    without timing the machine the test runs on -- a shared runner can spend
    seconds of one such call on work that has nothing to do with the window,
    failing a wall-clock bar that passes on a re-run.
    """
    naps: list[float] = []
    monkeypatch.setattr(time, "sleep", naps.append)
    return naps


class TestBambuEmergencyStop:
    """The stop the firmware obeys goes first, and success is what it reported back."""

    def test_the_stop_command_goes_first(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.emergency_stop()

        assert _published(adapter_with_mqtt)[0]["print"]["command"] == "stop"

    def test_the_heater_cut_goes_out_before_m112(self, adapter_with_mqtt: BambuAdapter) -> None:
        """On firmware that honors M112 nothing after it may run, so the
        heaters are cut first, in one line."""
        adapter_with_mqtt.emergency_stop()

        lines = [
            p["print"]["param"]
            for p in _published(adapter_with_mqtt)
            if p.get("print", {}).get("command") == "gcode_line"
        ]
        assert lines == ["M104 S0\nM140 S0", "M112"]

    @pytest.mark.parametrize(("state", "reads"), [("FAILED", "error"), ("IDLE", "idle")])
    def test_a_report_after_the_stop_confirms_it(
        self, adapter_with_mqtt: BambuAdapter, state: str, reads: str
    ) -> None:
        _printer_answers_stop(
            adapter_with_mqtt, gcode_state=state, nozzle_target_temper=0, bed_target_temper=0
        )

        result = adapter_with_mqtt.emergency_stop()

        assert result.success is True
        # What was observed, not a claim about what the machine was doing
        # before: "left printing" is false for a printer that was idle.
        assert result.message.startswith(f"Emergency stop confirmed: the printer reports {reads} ")
        assert "hotend 0 (confirmed)" in result.message
        assert "bed 0 (confirmed)" in result.message

    def test_a_stopped_reading_from_before_the_command_does_not_confirm(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """A cached ``failed`` is about the last job, not about this stop."""
        _push(adapter_with_mqtt, gcode_state="FAILED")

        result = adapter_with_mqtt.emergency_stop()  # and nothing is reported after it

        assert result.success is False
        assert "not confirmed" in result.message.lower()
        assert "stop it at the machine" in result.message.lower()

    def test_a_read_back_that_fails_never_reports_success(
        self, adapter_with_mqtt: BambuAdapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _printer_answers_stop(adapter_with_mqtt, gcode_state="FAILED")

        def _unreadable() -> Any:
            raise RuntimeError("status cache unreadable")

        monkeypatch.setattr(adapter_with_mqtt, "_estop_snapshot", _unreadable, raising=False)

        result = adapter_with_mqtt.emergency_stop()

        assert result.success is False
        assert "stop it at the machine" in result.message.lower()

    @pytest.mark.parametrize("refused", ["stop", "M112"])
    def test_one_failed_publish_never_blocks_the_others(
        self, adapter_with_mqtt: BambuAdapter, refused: str
    ) -> None:
        delivered = adapter_with_mqtt._mqtt_client.publish.return_value
        reached: list[tuple[str, str | None]] = []

        def _publish(topic: str, payload: str, qos: int = 0) -> Any:
            body = json.loads(payload).get("print")
            if body is None:  # the status request after the stop, not a stop command
                return delivered
            if refused in (body.get("command"), body.get("param")):
                raise OSError("socket closed mid-publish")
            reached.append((body["command"], body.get("param")))
            return delivered

        adapter_with_mqtt._mqtt_client.publish.side_effect = _publish

        result = adapter_with_mqtt.emergency_stop()

        everything = [("stop", None), ("gcode_line", "M104 S0\nM140 S0"), ("gcode_line", "M112")]
        assert reached == [sent for sent in everything if refused not in sent]
        assert result.success is False  # and nothing reported back
        assert f"Not sent: {refused}." in result.message

    def test_confirmation_returns_as_soon_as_the_printer_reports(
        self, adapter_with_mqtt: BambuAdapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter_with_mqtt._confirm_window_s = None  # the real window, not the fixture's zero
        _printer_answers_stop(adapter_with_mqtt, gcode_state="FAILED")
        naps = _naps_taken(monkeypatch)

        result = adapter_with_mqtt.emergency_stop()

        assert result.message.startswith("Emergency stop confirmed")
        assert naps == []

    def test_a_stop_that_never_left_the_process_says_so_without_waiting(
        self, adapter_with_mqtt: BambuAdapter, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        adapter_with_mqtt._confirm_window_s = None  # nothing to wait for must cost nothing
        adapter_with_mqtt._mqtt_client.publish.side_effect = OSError("network unreachable")
        naps = _naps_taken(monkeypatch)

        result = adapter_with_mqtt.emergency_stop()

        assert result.success is False
        assert result.message.startswith("Emergency stop NOT sent")
        assert "stop it at the machine" in result.message.lower()
        assert naps == []

    def test_an_idle_printer_that_reports_only_when_asked_is_confirmed(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """An idle Bambu reports far more slowly than a printing one.  Without a
        status request, a stop that reaches a machine doing nothing waits out
        the window and reads as unconfirmed -- and across a fleet stop, a
        verdict that fails on idle printers teaches people to ignore it."""
        adapter_with_mqtt._last_status = {"gcode_state": "IDLE"}
        _printer_answers_status_request(adapter_with_mqtt, gcode_state="IDLE")
        asked_before = adapter_with_mqtt._last_forced_refresh

        result = adapter_with_mqtt.emergency_stop()

        assert result.success is True
        assert result.message.startswith("Emergency stop confirmed: the printer reports idle ")
        assert adapter_with_mqtt._last_forced_refresh > asked_before

    def test_a_status_request_that_fails_changes_no_verdict(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        delivered = adapter_with_mqtt._mqtt_client.publish.return_value

        def _publish(topic: str, payload: str, qos: int = 0) -> Any:
            body = json.loads(payload)
            if "pushing" in body:
                raise OSError("socket closed on the status request")
            if body["print"]["command"] == "stop":
                _push(adapter_with_mqtt, gcode_state="FAILED")
            return delivered

        adapter_with_mqtt._mqtt_client.publish.side_effect = _publish

        result = adapter_with_mqtt.emergency_stop()

        assert result.success is True
        assert "Not sent" not in result.message


# ---------------------------------------------------------------------------
# Temperature tests
# ---------------------------------------------------------------------------

class TestBambuAdapterTemperature:
    """Tests for temperature control methods."""

    def test_set_tool_temp(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.set_tool_temp(210.0)

        assert result.ok and not result.confirmed

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["command"] == "gcode_line"
        assert "M104 S210" in payload["print"]["param"]

    def test_set_tool_temp_off(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.set_tool_temp(0)

        assert result.ok and not result.confirmed

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert "M104 S0" in payload["print"]["param"]

    def test_set_bed_temp(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.set_bed_temp(60.0)

        assert result.ok and not result.confirmed

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["command"] == "gcode_line"
        assert "M140 S60" in payload["print"]["param"]

    def test_set_bed_temp_off(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.set_bed_temp(0)

        assert result.ok and not result.confirmed

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert "M140 S0" in payload["print"]["param"]

    def test_temperature_truncates_float(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.set_tool_temp(210.7)

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        # Should truncate to int
        assert "M104 S210" in payload["print"]["param"]

    def test_an_unprofiled_bambu_is_held_to_the_generic_floor(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        # The rule, on purpose: a printer Kiln has not been told the model of
        # is held to the generic floor (a PTFE-safe ceiling, below every
        # cataloged printer's), never to the adapter's own hottest net, and
        # a limit above it takes the model (set_printer_model) or a person's
        # confirmation.  A green test asserting the opposite is how a
        # decision gets reversed by accident.
        from kiln.safety_profiles import get_profile

        floor = get_profile("default").max_hotend_temp
        assert adapter_with_mqtt.set_tool_temp(floor).ok
        with pytest.raises(PrinterError, match="hasn't been told this printer's model"):
            adapter_with_mqtt.set_tool_temp(floor + 1)

    def test_the_adapter_net_still_binds_above_a_hotter_profile(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        # The other half of the old test's intent: the adapter's own net sits
        # at the hottest Bambu (H2S, 350 C), so a bound profile rated above it
        # (the session's synthetic 500 C row) is still clamped there.
        adapter_with_mqtt.set_safety_profile("kilntest_hot")
        assert adapter_with_mqtt.set_tool_temp(350.0).ok
        with pytest.raises(PrinterError, match=r"is above .*safety limit"):
            adapter_with_mqtt.set_tool_temp(351.0)

    def test_bound_profile_lets_each_model_reach_its_rating(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        # The per-model profile TIGHTENS the net to the machine's real rating
        # (a 320 C machine clamped to the generic net could not reach its own
        # firmware ceiling; each real number is pinned beside its record in
        # kiln-pro).  On the session's synthetic 320 C row:
        adapter_with_mqtt.set_safety_profile("kilntest_enclosed")
        assert adapter_with_mqtt.set_tool_temp(320.0).ok
        with pytest.raises(PrinterError, match=r"is above .*safety limit"):
            adapter_with_mqtt.set_tool_temp(321.0)

    def test_bound_profile_still_tightens_below_the_net(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        # Raising the net must not loosen a cooler machine: a 300 C profile
        # still caps at 300 even though the net is now 350.
        adapter_with_mqtt.set_safety_profile("kilntest_open")
        assert adapter_with_mqtt.set_tool_temp(300.0).ok
        with pytest.raises(PrinterError, match=r"is above .*safety limit"):
            adapter_with_mqtt.set_tool_temp(320.0)


# ---------------------------------------------------------------------------
# send_gcode tests
# ---------------------------------------------------------------------------

class TestBambuAdapterSendGcode:
    """Tests for the send_gcode method."""

    def test_single_command(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.send_gcode(["G28"])

        assert result.ok and not result.confirmed

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["command"] == "gcode_line"
        assert payload["print"]["param"] == "G28"

    def test_multiple_commands(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.send_gcode(["G28", "G1 X10 Y10 Z5 F1200", "M104 S200"])

        assert result.ok and not result.confirmed

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        expected = "G28\nG1 X10 Y10 Z5 F1200\nM104 S200"
        assert payload["print"]["param"] == expected

    def test_empty_command_list(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.send_gcode([])

        assert result.ok and not result.confirmed

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        payload = json.loads(call_args[0][1])
        assert payload["print"]["param"] == ""


# ---------------------------------------------------------------------------
# delete_file tests
# ---------------------------------------------------------------------------

class TestBambuAdapterDeleteFile:
    """Tests for the delete_file method."""

    def test_successful_delete(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            result = adapter_with_mqtt.delete_file("/sdcard/old_model.3mf")

        assert result is True
        mock_ftp_class.delete.assert_called_once_with("/sdcard/old_model.3mf")

    def test_ftp_connection_error(self, adapter_with_mqtt: BambuAdapter) -> None:
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS") as mock_ftp_cls:
            mock_ftp_cls.return_value.connect.side_effect = Exception("Connection refused")
            with pytest.raises(PrinterError, match="file connection"):
                adapter_with_mqtt.delete_file("/sdcard/file.3mf")

    def test_ftp_delete_error(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        mock_ftp_class.delete.side_effect = Exception("File not found")

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                pytest.raises(PrinterError, match="couldn't delete"):
            adapter_with_mqtt.delete_file("/sdcard/nonexistent.3mf")

    def test_ftp_quit_called(self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock) -> None:
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            adapter_with_mqtt.delete_file("/sdcard/file.3mf")

        mock_ftp_class.quit.assert_called_once()


# ---------------------------------------------------------------------------
# disconnect tests
# ---------------------------------------------------------------------------

class TestBambuAdapterDisconnect:
    """Tests for the disconnect method."""

    def test_disconnect_stops_mqtt_loop(self, adapter_with_mqtt: BambuAdapter) -> None:
        client = adapter_with_mqtt._mqtt_client
        adapter_with_mqtt.disconnect()

        client.loop_stop.assert_called_once()
        client.disconnect.assert_called_once()

    def test_disconnect_clears_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.disconnect()

        assert adapter_with_mqtt._mqtt_client is None
        assert not adapter_with_mqtt._mqtt_connected.is_set()
        assert adapter_with_mqtt._connected is False

    def test_disconnect_when_not_connected(self) -> None:
        adapter = _adapter()
        # Should not raise even when not connected
        adapter.disconnect()

        assert adapter._mqtt_client is None

    def test_disconnect_handles_exception(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._mqtt_client.loop_stop.side_effect = Exception("Loop stop failed")

        # Should not raise
        adapter_with_mqtt.disconnect()

        assert adapter_with_mqtt._mqtt_client is None


# ---------------------------------------------------------------------------
# Interface compliance tests
# ---------------------------------------------------------------------------

class TestBambuAdapterInterfaceCompliance:
    """Verify that BambuAdapter correctly implements the abstract interface."""

    def test_is_printer_adapter_subclass(self) -> None:
        assert issubclass(BambuAdapter, PrinterAdapter)

    def test_instance_check(self) -> None:
        adapter = _adapter()
        assert isinstance(adapter, PrinterAdapter)

    def test_all_abstract_methods_implemented(self) -> None:
        # Verify all abstract methods exist and are callable
        adapter = _adapter()
        abstract_methods = [
            "name",
            "capabilities",
            "get_state",
            "get_job",
            "list_files",
            "upload_file",
            "start_print",
            "cancel_print",
            "pause_print",
            "resume_print",
            "set_tool_temp",
            "set_bed_temp",
            "send_gcode",
            "delete_file",
        ]
        for method_name in abstract_methods:
            assert hasattr(adapter, method_name), f"Missing method: {method_name}"

    def test_importable_from_package(self) -> None:
        from kiln.printers import BambuAdapter as Imported

        assert Imported is BambuAdapter


# ---------------------------------------------------------------------------
# MQTT internal tests
# ---------------------------------------------------------------------------

class TestBambuAdapterMQTTInternals:
    """Tests for internal MQTT methods."""

    def test_next_seq_increments(self, adapter_with_mqtt: BambuAdapter) -> None:
        seq1 = adapter_with_mqtt._next_seq()
        seq2 = adapter_with_mqtt._next_seq()
        seq3 = adapter_with_mqtt._next_seq()

        assert seq1 == "1"
        assert seq2 == "2"
        assert seq3 == "3"

    def test_publish_command_calls_mqtt_publish(self, adapter_with_mqtt: BambuAdapter) -> None:
        payload = {"test": "command"}
        adapter_with_mqtt._publish_command(payload)

        adapter_with_mqtt._mqtt_client.publish.assert_called_once()
        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        assert call_args[0][0] == adapter_with_mqtt._topic_request
        assert json.loads(call_args[0][1]) == payload

    def test_publish_command_uses_qos_zero(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._publish_command({"test": "data"})

        call_args = adapter_with_mqtt._mqtt_client.publish.call_args
        assert call_args.kwargs.get("qos", call_args[0][2] if len(call_args[0]) > 2 else None) == 0
        # QoS 0 is fire-and-forget — no wait_for_publish call expected.
        publish_result = adapter_with_mqtt._mqtt_client.publish.return_value
        publish_result.wait_for_publish.assert_not_called()

    def test_publish_command_raises_on_failure(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._mqtt_client.publish.side_effect = Exception("Publish failed")

        with pytest.raises(PrinterError, match="couldn't send the command"):
            adapter_with_mqtt._publish_command({"test": "data"})

    def test_on_message_updates_status(self) -> None:
        adapter = _adapter()
        adapter._mqtt_client = mock.MagicMock()

        # Simulate incoming MQTT message
        msg = mock.MagicMock()
        msg.payload = json.dumps({
            "print": {
                "command": "push_status",
                "gcode_state": "running",
                "nozzle_temper": 200,
            }
        }).encode()

        adapter._on_message(adapter._mqtt_client, None, msg)

        assert adapter._last_status.get("gcode_state") == "running"
        assert adapter._last_status.get("nozzle_temper") == 200

    def test_on_message_ignores_non_push_status(self) -> None:
        adapter = _adapter()
        adapter._mqtt_client = mock.MagicMock()

        msg = mock.MagicMock()
        msg.payload = json.dumps({
            "print": {
                "command": "other_command",
                "data": "value",
            }
        }).encode()

        adapter._on_message(adapter._mqtt_client, None, msg)

        assert adapter._last_status == {}

    def test_on_message_handles_invalid_json(self) -> None:
        adapter = _adapter()
        adapter._mqtt_client = mock.MagicMock()

        msg = mock.MagicMock()
        msg.payload = b"not valid json"

        # Should not raise
        adapter._on_message(adapter._mqtt_client, None, msg)

        assert adapter._last_status == {}

    def test_on_connect_subscribes_and_requests_status(self) -> None:
        adapter = _adapter()
        mock_client = mock.MagicMock()
        publish_result = mock.MagicMock()
        publish_result.rc = mqtt.MQTT_ERR_SUCCESS
        mock_client.publish.return_value = publish_result

        adapter._on_connect(mock_client, None, None, None)

        mock_client.subscribe.assert_called_once_with(adapter._topic_report, qos=0)
        assert adapter._mqtt_connected.is_set()
        assert adapter._connected is True
        mock_client.publish.assert_called_once()

    def test_on_disconnect_clears_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._on_disconnect(adapter_with_mqtt._mqtt_client, None)

        assert not adapter_with_mqtt._mqtt_connected.is_set()
        assert adapter_with_mqtt._connected is False


# ---------------------------------------------------------------------------
# FTPS internal tests
# ---------------------------------------------------------------------------

class TestBambuAdapterFTPSInternals:
    """Tests for internal FTPS connection handling."""

    def test_ftp_connect_calls_all_setup_methods(self, mock_ftp_class: mock.MagicMock) -> None:
        adapter = _adapter()

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            ftp = adapter._ftp_connect()

        mock_ftp_class.connect.assert_called_once_with(HOST, 990, timeout=2)
        mock_ftp_class.login.assert_called_once_with("bblp", ACCESS_CODE)
        mock_ftp_class.prot_p.assert_called_once()
        assert ftp is mock_ftp_class

    def test_ftp_connect_raises_on_failure(self) -> None:
        adapter = _adapter()

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS") as mock_ftp_cls:
            mock_ftp_cls.return_value.connect.side_effect = Exception("Connection failed")
            with pytest.raises(PrinterError, match="file connection"):
                adapter._ftp_connect()

    def test_ftp_connect_pins_cert_on_first_use(
        self, mock_ftp_class: mock.MagicMock, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pin_file = tmp_path / "pins.json"
        monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(pin_file))
        adapter = _adapter()
        mock_ftp_class.sock.getpeercert.return_value = b"cert-a"

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            adapter._ftp_connect()

        assert pin_file.exists()
        pins = json.loads(pin_file.read_text(encoding="utf-8"))
        assert pins.get(HOST.lower()) == hashlib.sha256(b"cert-a").hexdigest()

    def test_ftp_connect_rejects_pin_mismatch(
        self, mock_ftp_class: mock.MagicMock, tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        pin_file = tmp_path / "pins.json"
        pins = {HOST.lower(): hashlib.sha256(b"cert-a").hexdigest()}
        pin_file.write_text(json.dumps(pins), encoding="utf-8")
        monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(pin_file))
        adapter = _adapter()
        mock_ftp_class.sock.getpeercert.return_value = b"cert-b"

        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                pytest.raises(PrinterError, match="pin mismatch"):
            adapter._ftp_connect()

    def test_ftp_connect_insecure_mode_skips_cert_checks(
        self, mock_ftp_class: mock.MagicMock,
    ) -> None:
        adapter = _adapter(tls_mode="insecure")
        mock_ftp_class.sock.getpeercert.return_value = None
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            ftp = adapter._ftp_connect()
        assert ftp is mock_ftp_class


# ---------------------------------------------------------------------------
# PrinterState serialization tests
# ---------------------------------------------------------------------------

class TestBambuAdapterSnapshot:
    """Tests for get_snapshot and get_stream_url."""

    def test_get_stream_url(self) -> None:
        adapter = _adapter()
        url = adapter.get_stream_url()
        assert url == f"rtsps://bblp:****@{HOST}:322/streaming/live/1"

    @mock.patch("kiln.printers.bambu._find_ffmpeg", return_value="/usr/bin/ffmpeg")
    @mock.patch("kiln.printers.base.subprocess.run")
    @mock.patch.object(BambuAdapter, "_capture_jpeg_frame", return_value=None)
    def test_get_snapshot_rtsps_fallback(self, mock_jpeg, mock_run, mock_ffmpeg) -> None:
        # A model Kiln cannot place: both feeds are tried.
        adapter = _adapter(serial=UNPLACED_SERIAL)
        fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9"
        mock_run.return_value = mock.MagicMock(
            returncode=0,
            stdout=fake_jpeg,
        )
        result = adapter.get_snapshot()
        assert result is not None
        assert result == fake_jpeg
        mock_run.assert_called_once()
        call_args = mock_run.call_args
        assert call_args[0][0][0] == "/usr/bin/ffmpeg"
        assert "pipe:1" in call_args[0][0]

    @mock.patch("kiln.printers.bambu._find_ffmpeg", return_value=None)
    @mock.patch.object(BambuAdapter, "_capture_jpeg_frame", return_value=None)
    def test_get_snapshot_no_camera(self, mock_jpeg, mock_ffmpeg) -> None:
        # A model Kiln cannot place: both feeds are tried, and the port's answer stands.
        adapter = _adapter(serial=UNPLACED_SERIAL)
        with pytest.raises(
            PrinterError,
            match=r"^The printer's camera sent no picture\. Check the printer is on and on the same network as this computer\.$",
        ) as caught:
            adapter.get_snapshot()
        assert getattr(caught.value, "code", None) == "CAMERA_UNREACHABLE"
        assert "ended with no frame" in caught.value.detail

    @mock.patch("kiln.printers.bambu._find_ffmpeg", return_value="/usr/bin/ffmpeg")
    @mock.patch("kiln.printers.base.subprocess.run")
    @mock.patch.object(BambuAdapter, "_capture_jpeg_frame", return_value=None)
    def test_get_snapshot_ffmpeg_timeout(self, mock_jpeg, mock_run, mock_ffmpeg) -> None:
        # A model Kiln cannot place: both feeds are tried.
        adapter = _adapter(serial=UNPLACED_SERIAL)
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="ffmpeg", timeout=10)
        with pytest.raises(PrinterError, match="didn't send a picture in time") as caught:
            adapter.get_snapshot()
        from kiln.printers.base import STREAM_FIRST_FRAME_WAIT

        assert f"timed out after {STREAM_FIRST_FRAME_WAIT:g}s" in caught.value.detail

    @mock.patch("kiln.printers.bambu._find_ffmpeg", return_value="/usr/bin/ffmpeg")
    def test_capabilities_with_ffmpeg(self, mock_ffmpeg) -> None:
        adapter = _adapter()
        caps = adapter.capabilities
        assert caps.can_snapshot is True
        assert caps.can_stream is True

    @mock.patch("kiln.printers.bambu._find_ffmpeg", return_value=None)
    def test_capabilities_without_ffmpeg(self, mock_ffmpeg) -> None:
        """A1 / A1 Mini / P1P / P1S use port 6000 TLS+JPEG and don't need
        ffmpeg.  Reporting can_snapshot=False when ffmpeg is missing
        would silently disable the watcher's snapshot capture for the
        majority of Bambu printers in the wild.  get_snapshot() handles
        the X1-series RTSPS fallback and raises a clear PrinterError
        if that path also fails."""
        adapter = _adapter()
        caps = adapter.capabilities
        assert caps.can_snapshot is True
        assert caps.can_stream is True


class TestPrinterStateSerialization:
    """Tests for PrinterState serialization."""

    def test_to_dict_roundtrip(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "nozzle_temper": 200.0,
            "nozzle_target_temper": 210.0,
            "bed_temper": 58.5,
            "bed_target_temper": 60.0,
        }

        state = adapter_with_mqtt.get_state()
        d = state.to_dict()

        assert d["connected"] is True
        assert d["state"] == "printing"
        assert d["tool_temp_actual"] == 200.0
        assert d["bed_temp_target"] == 60.0


# ---------------------------------------------------------------------------
# A1/A1 mini: uppercase state parsing
# ---------------------------------------------------------------------------


class TestBambuAdapterUppercaseState:
    """Tests for A1/A1 mini uppercase gcode_state values."""

    @pytest.mark.parametrize("state_str,expected", [
        ("IDLE", PrinterStatus.IDLE),
        ("RUNNING", PrinterStatus.PRINTING),
        ("PREPARE", PrinterStatus.BUSY),
        ("PAUSE", PrinterStatus.PAUSED),
        ("FAILED", PrinterStatus.ERROR),
        ("Idle", PrinterStatus.IDLE),
        ("Running", PrinterStatus.PRINTING),
        ("idle", PrinterStatus.IDLE),
        ("running", PrinterStatus.PRINTING),
    ])
    def test_case_insensitive_state_mapping(
        self, adapter_with_mqtt: BambuAdapter, state_str: str, expected: PrinterStatus,
    ) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": state_str}
        state = adapter_with_mqtt.get_state()
        assert state.state == expected

    def test_on_message_uppercase_push_status(
        self, adapter_with_mqtt: BambuAdapter,
    ) -> None:
        """push_status command matching should be case-insensitive."""
        adapter_with_mqtt._last_status = {}
        msg = mock.MagicMock()
        msg.payload = json.dumps({
            "print": {
                "command": "PUSH_STATUS",
                "gcode_state": "RUNNING",
                "nozzle_temper": 210,
            }
        }).encode()
        adapter_with_mqtt._on_message(None, None, msg)
        assert adapter_with_mqtt._last_status.get("gcode_state") == "RUNNING"
        # get_state() should still normalize to lowercase.
        state = adapter_with_mqtt.get_state()
        assert state.state == PrinterStatus.PRINTING


# ---------------------------------------------------------------------------
# Print start confirmation
# ---------------------------------------------------------------------------


class TestBambuAdapterPrintConfirmation:
    """Tests for the print-start confirmation polling."""

    def test_confirmed_on_running(self, adapter_with_mqtt: BambuAdapter) -> None:
        # Pre-set idle so it enters the wait path.
        adapter_with_mqtt._last_status = {"gcode_state": "idle"}
        # Simulate state transition after a brief delay.

        call_count = 0

        def fake_sleep(secs: float) -> None:
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                adapter_with_mqtt._last_status["gcode_state"] = "running"

        with mock.patch("kiln.printers.bambu.time.sleep", side_effect=fake_sleep):
            result = adapter_with_mqtt.start_print("test.3mf")
        assert result.success is True

    def test_timeout_returns_success_with_preparing(self, adapter_with_mqtt: BambuAdapter) -> None:
        """Cold-start Bambu transitions can exceed the MQTT ack window.

        Historically this returned a scary ``success=False, "did not transition"``
        even though the print command had been accepted and the printer was
        simply still in its preheat / calibration phase.  The honest behavior
        is to return success with a clear ``preparing`` hint and tell the
        caller to poll ``printer_status`` to confirm.
        """
        adapter_with_mqtt._last_status = {"gcode_state": "idle"}
        # Mock time.monotonic to simulate timeout.
        with mock.patch("kiln.printers.bambu.time.monotonic", side_effect=_clock_past_deadline()), \
                mock.patch("kiln.printers.bambu.time.sleep"):
            result = adapter_with_mqtt.start_print("test.3mf")
        assert result.success is True
        assert "accepted" in result.message
        assert "preparing" in result.message
        assert "printer_status" in result.message
        assert "did not transition" not in result.message

    def test_skips_wait_when_already_active(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "running"}
        result = adapter_with_mqtt.start_print("test.3mf")
        assert result.success is True

    def test_failure_on_error_state(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "idle"}

        def fake_sleep(secs: float) -> None:
            adapter_with_mqtt._last_status["gcode_state"] = "failed"

        with mock.patch("kiln.printers.bambu.time.sleep", side_effect=fake_sleep):
            result = adapter_with_mqtt.start_print("test.3mf")
        assert result.success is False


# ---------------------------------------------------------------------------
# Implicit FTPS
# ---------------------------------------------------------------------------


class TestImplicitFTPTLS:
    """Tests for the _ImplicitFTP_TLS subclass."""

    def test_is_ftp_tls_subclass(self) -> None:
        import ftplib
        assert issubclass(_ImplicitFTP_TLS, ftplib.FTP_TLS)

    def test_ftp_connect_uses_implicit_class(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            ftp = adapter_with_mqtt._ftp_connect()
        assert ftp is mock_ftp_class
        mock_ftp_class.connect.assert_called_once()
        mock_ftp_class.login.assert_called_once()
        mock_ftp_class.prot_p.assert_called_once()


# ---------------------------------------------------------------------------
# Speed profile control
# ---------------------------------------------------------------------------


class TestBambuAdapterSpeedProfile:
    """Tests for speed profile get/set."""

    def test_get_speed_profile_standard(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"spd_lvl": 2, "spd_mag": 100}
        result = adapter_with_mqtt.get_speed_profile()
        assert result["level"] == 2
        assert result["name"] == "standard"
        assert result["speed_magnitude"] == 100

    def test_get_speed_profile_ludicrous(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"spd_lvl": 4, "spd_mag": 166}
        result = adapter_with_mqtt.get_speed_profile()
        assert result["level"] == 4
        assert result["name"] == "ludicrous"

    def test_get_speed_profile_missing(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {}
        result = adapter_with_mqtt.get_speed_profile()
        assert result["level"] is None
        assert result["name"] == "unknown"

    def test_get_speed_profile_mqtt_failure(self) -> None:
        adapter = _adapter()
        result = adapter.get_speed_profile()
        assert result["name"] == "unknown"

    def test_set_speed_profile_silent(self, adapter_with_mqtt: BambuAdapter) -> None:
        ok = adapter_with_mqtt.set_speed_profile("silent")
        assert ok.ok and not ok.confirmed
        adapter_with_mqtt._mqtt_client.publish.assert_called_once()
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["command"] == "print_speed"
        assert payload["print"]["param"] == "1"

    def test_set_speed_profile_sport(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.set_speed_profile("sport")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["param"] == "3"

    def test_set_speed_profile_case_insensitive(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.set_speed_profile("LUDICROUS")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["param"] == "4"

    def test_set_speed_profile_invalid(self, adapter_with_mqtt: BambuAdapter) -> None:
        with pytest.raises(PrinterError, match="Unknown speed profile"):
            adapter_with_mqtt.set_speed_profile("turbo")

    @pytest.mark.parametrize("profile,expected_param", [
        ("silent", "1"),
        ("standard", "2"),
        ("sport", "3"),
        ("ludicrous", "4"),
    ])
    def test_set_all_profiles(
        self, adapter_with_mqtt: BambuAdapter, profile: str, expected_param: str,
    ) -> None:
        adapter_with_mqtt.set_speed_profile(profile)
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["param"] == expected_param


# ---------------------------------------------------------------------------
# LED / light control
# ---------------------------------------------------------------------------


class TestBambuAdapterLightControl:
    """Tests for set_light."""

    def test_chamber_light_on(self, adapter_with_mqtt: BambuAdapter) -> None:
        ok = adapter_with_mqtt.set_light("chamber_light", "on")
        assert ok.ok and not ok.confirmed
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["system"]["command"] == "ledctrl"
        assert payload["system"]["led_node"] == "chamber_light"
        assert payload["system"]["led_mode"] == "on"

    def test_work_light_off(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.set_light("work_light", "off")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["system"]["led_node"] == "work_light"
        assert payload["system"]["led_mode"] == "off"

    def test_flashing_mode(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.set_light("chamber_light", "flashing")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["system"]["led_mode"] == "flashing"

    def test_invalid_node(self, adapter_with_mqtt: BambuAdapter) -> None:
        with pytest.raises(PrinterError, match="Unknown LED node"):
            adapter_with_mqtt.set_light("disco_ball", "on")

    def test_invalid_mode(self, adapter_with_mqtt: BambuAdapter) -> None:
        with pytest.raises(PrinterError, match="Unknown LED mode"):
            adapter_with_mqtt.set_light("chamber_light", "strobe")

    def test_case_insensitive(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.set_light("CHAMBER_LIGHT", "ON")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["system"]["led_node"] == "chamber_light"
        assert payload["system"]["led_mode"] == "on"


# ---------------------------------------------------------------------------
# Rich monitoring (extended state + layer tracking)
# ---------------------------------------------------------------------------


class TestBambuAdapterRichMonitoring:
    """Tests for extended PrinterState and JobProgress fields."""

    def test_state_includes_fan_speeds(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "cooling_fan_speed": 255,
            "big_fan1_speed": 128,
            "big_fan2_speed": 0,
            "heatbreak_fan_speed": 200,
        }
        state = adapter_with_mqtt.get_state()
        assert state.cooling_fan_speed == 255
        assert state.aux_fan_speed == 128
        assert state.chamber_fan_speed == 0
        assert state.heatbreak_fan_speed == 200

    @pytest.mark.parametrize("model", ["bambu_a1", "bambu_a1_mini", "bambu_p1p"])
    def test_a_printer_with_no_chamber_fan_reports_none_and_is_never_flagged_for_one(
        self, adapter_with_mqtt: BambuAdapter, model: str,
    ) -> None:
        """A printer model with no chamber fan has no chamber fan reading in
        its state, and the print watchdog raises no flag about one."""
        from kiln.print_watchdog import PrintWatchdog

        adapter_with_mqtt._printer_model = model
        adapter_with_mqtt._last_status = {"gcode_state": "RUNNING", "big_fan1_speed": 128, "big_fan2_speed": "0"}
        state = adapter_with_mqtt.get_state()
        assert state.aux_fan_speed == 128
        assert state.chamber_fan_speed is None
        flags = PrintWatchdog(adapter=adapter_with_mqtt)._evaluate_yellow_flags(state, None)
        assert "chamber_fan_stalled" not in [f.rule for f in flags]

    def test_a_printer_with_a_chamber_fan_keeps_its_reading(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._printer_model = "bambu_p1s"
        adapter_with_mqtt._last_status = {"gcode_state": "RUNNING", "big_fan2_speed": "0"}
        assert adapter_with_mqtt.get_state().chamber_fan_speed is not None

    def test_state_includes_speed_profile(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "spd_lvl": 3,
            "spd_mag": 124,
        }
        state = adapter_with_mqtt.get_state()
        assert state.speed_profile == "sport"
        assert state.speed_magnitude == 124

    def test_state_includes_wifi_signal(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "idle",
            "wifi_signal": "-45dBm",
        }
        state = adapter_with_mqtt.get_state()
        assert state.wifi_signal == "-45dBm"

    def test_state_includes_nozzle_info(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "idle",
            "nozzle_diameter": "0.4",
            "nozzle_type": "stainless_steel",
        }
        state = adapter_with_mqtt.get_state()
        assert state.nozzle_diameter == "0.4"
        assert state.nozzle_type == "stainless_steel"

    def test_state_includes_print_error(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "failed",
            "print_error": 318734337,
        }
        state = adapter_with_mqtt.get_state()
        assert state.state == PrinterStatus.ERROR
        assert state.print_error == 318734337

    def test_state_to_dict_omits_none_extended(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "idle"}
        state = adapter_with_mqtt.get_state()
        d = state.to_dict()
        assert "cooling_fan_speed" not in d
        assert "wifi_signal" not in d
        assert "print_error" not in d
        assert "speed_profile" not in d

    def test_state_to_dict_includes_present_extended(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "spd_lvl": 2,
            "spd_mag": 100,
            "cooling_fan_speed": 255,
        }
        state = adapter_with_mqtt.get_state()
        d = state.to_dict()
        assert d["speed_profile"] == "standard"
        assert d["speed_magnitude"] == 100
        assert d["cooling_fan_speed"] == 255

    def test_job_includes_layer_info(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "gcode_file": "test.gcode",
            "mc_percent": 50,
            "mc_remaining_time": 30,
            "layer_num": 50,
            "total_layer_num": 200,
        }
        job = adapter_with_mqtt.get_job()
        assert job.current_layer == 50
        assert job.total_layers == 200

    def test_job_layer_info_missing(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "gcode_file": "test.gcode",
            "mc_percent": 10,
        }
        job = adapter_with_mqtt.get_job()
        assert job.current_layer is None
        assert job.total_layers is None

    def test_job_to_dict_omits_none_layers(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "gcode_file": "test.gcode",
            "mc_percent": 10,
        }
        job = adapter_with_mqtt.get_job()
        d = job.to_dict()
        assert "current_layer" not in d
        assert "total_layers" not in d

    def test_job_to_dict_includes_layers_when_present(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {
            "gcode_state": "running",
            "layer_num": 10,
            "total_layer_num": 100,
        }
        job = adapter_with_mqtt.get_job()
        d = job.to_dict()
        assert d["current_layer"] == 10
        assert d["total_layers"] == 100


# ---------------------------------------------------------------------------
# RTSP camera auth
# ---------------------------------------------------------------------------


class TestBambuAdapterRTSPAuth:
    """Tests for RTSP camera URL authentication."""

    def test_stream_url_includes_credentials(self) -> None:
        adapter = _adapter()
        url = adapter.get_stream_url()
        # Public URL masks the access code for safety
        assert "bblp:****@" in url
        assert url.startswith("rtsps://")
        assert url.endswith("/streaming/live/1")

    @mock.patch("kiln.printers.bambu._find_ffmpeg", return_value="/usr/bin/ffmpeg")
    @mock.patch("kiln.printers.base.subprocess.run")
    def test_snapshot_uses_authenticated_url(self, mock_run, mock_ffmpeg) -> None:
        adapter = _adapter(printer_model="bambu_x1c")
        fake_jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 200 + b"\xff\xd9"
        mock_run.return_value = mock.MagicMock(returncode=0, stdout=fake_jpeg)
        adapter.get_snapshot()
        call_args = mock_run.call_args[0][0]
        # Find the -i argument
        i_index = call_args.index("-i")
        rtsp_url = call_args[i_index + 1]
        assert f"bblp:{ACCESS_CODE}@" in rtsp_url


# ---------------------------------------------------------------------------
# AMS Intelligence tests
# ---------------------------------------------------------------------------


class TestBambuAdapterAMSStatus:
    """Tests for the get_ams_status method: tray queries, edge cases."""

    def _adapter_with_ams(
        self, ams_data: list[dict[str, Any]], *, printer_model: str | None = None
    ) -> BambuAdapter:
        """Create an adapter with pre-populated AMS data in the MQTT cache."""
        adapter = _adapter(printer_model=printer_model)
        adapter._mqtt_connected.set()
        adapter._connected = True
        adapter._mqtt_client = mock.MagicMock()
        publish_result = mock.MagicMock()
        publish_result.wait_for_publish = mock.MagicMock()
        adapter._mqtt_client.publish.return_value = publish_result
        adapter._last_status = {
            "gcode_state": "IDLE",
            "ams": ams_data,
            "ams_exist_bits": "1",
            "tray_exist_bits": "f",
            "tray_now": "0",
        }
        adapter._last_state_time = time.monotonic()
        return adapter

    def _adapter_with_tray_now(
        self, ams_data: list[dict[str, Any]], tray_now: str
    ) -> BambuAdapter:
        adapter = self._adapter_with_ams(ams_data)
        adapter._last_status["tray_now"] = tray_now
        return adapter

    def test_the_active_tray_names_the_color_that_gets_declared(self) -> None:
        """A red spool must not produce a white preview.

        The wrap declares the color it prints in, and that declaration
        draws the printer's thumbnail and feeds the AMS mismatch check.
        Left to defaults it said white for everyone, so Kiln drew a white
        preview at a printer holding red and then warned about the
        discrepancy it had introduced itself.
        """
        adapter = self._adapter_with_tray_now(
            [
                {
                    "id": 0,
                    "tray": [
                        {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF"},
                        {"id": 1, "tray_type": "PLA", "tray_color": "0000FFFF"},
                    ],
                }
            ],
            tray_now="1",
        )
        # Slot 1 is loaded, so the blue one — not the first in the list.
        assert adapter.active_filament_color() == "#0000FF"

    def test_a_lone_loaded_tray_needs_no_active_slot(self) -> None:
        adapter = self._adapter_with_tray_now(
            [{"id": 0, "tray": [
                {"id": 0, "tray_type": "PLA", "tray_color": "1A2B3CFF"},
            ]}],
            tray_now="",
        )
        assert adapter.active_filament_color() == "#1A2B3C"

    def test_an_external_spool_declares_nothing(self) -> None:
        """255 is "no tray" — nothing reports that spool's color."""
        adapter = self._adapter_with_tray_now(
            [{"id": 0, "tray": [
                {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF"},
            ]}],
            tray_now="255",
        )
        assert adapter.active_filament_color() is None

    def test_several_trays_with_no_active_one_refuses_to_guess(self) -> None:
        """Picking the first would state a color the machine never did."""
        adapter = self._adapter_with_tray_now(
            [{"id": 0, "tray": [
                {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF"},
                {"id": 1, "tray_type": "PLA", "tray_color": "0000FFFF"},
            ]}],
            tray_now="",
        )
        assert adapter.active_filament_color() is None

    def test_an_unusable_tray_color_declares_nothing(self) -> None:
        for bad in ("", "zzz", "FF"):
            adapter = self._adapter_with_tray_now(
                [{"id": 0, "tray": [
                    {"id": 0, "tray_type": "PLA", "tray_color": bad},
                ]}],
                tray_now="0",
            )
            assert adapter.active_filament_color() is None, f"accepted {bad!r}"

    def test_no_ams_data_declares_nothing(self) -> None:
        adapter = _adapter()
        adapter._last_status = {}
        assert adapter.active_filament_color() is None

    def test_a_cold_cache_never_talks_to_the_printer(self) -> None:
        """Emitting a file must not wait on a machine.

        Reads the cache directly and never connects or asks for a status.

        Asserts the calls were never MADE rather than letting them raise,
        because this method swallows exceptions.
        """
        adapter = _adapter()
        adapter._last_status = {}
        with mock.patch.object(adapter, "_ensure_mqtt") as ensure, \
             mock.patch.object(adapter, "_get_cached_status") as cached, \
             mock.patch("time.sleep") as slept:
            assert adapter.active_filament_color() is None

        ensure.assert_not_called()
        cached.assert_not_called()
        slept.assert_not_called()

    def test_ams_status_single_unit_four_trays(self) -> None:
        adapter = self._adapter_with_ams([
            {
                "id": 0,
                "humidity": 3,
                "tray": [
                    {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 85, "tag_uid": "abc123", "nozzle_temp_min": 190, "nozzle_temp_max": 230, "bed_temp": 60},
                    {"id": 1, "tray_type": "PETG", "tray_color": "00FF00FF", "remain": 42, "tag_uid": "def456", "nozzle_temp_min": 220, "nozzle_temp_max": 260, "bed_temp": 80},
                    {"id": 2, "tray_type": "PLA", "tray_color": "0000FFFF", "remain": 100, "tag_uid": "", "nozzle_temp_min": 190, "nozzle_temp_max": 230, "bed_temp": 60},
                    {"id": 3, "tray_type": "", "tray_color": "", "remain": None, "tag_uid": ""},
                ],
            }
        ])
        result = adapter.get_ams_status()
        assert result["ams_exist_bits"] == "1"
        assert result["tray_exist_bits"] == "f"
        assert result["tray_now"] == "0"
        assert len(result["units"]) == 1
        unit = result["units"][0]
        assert unit["unit_id"] == 0
        assert unit["humidity"] == 3
        assert len(unit["trays"]) == 4
        # Verify first tray
        t0 = unit["trays"][0]
        assert t0["slot"] == 0
        assert t0["tray_type"] == "PLA"
        assert t0["tray_color"] == "FF0000FF"
        assert t0["remain"] == 85
        assert t0["tag_uid"] == "abc123"
        assert t0["nozzle_temp_min"] == 190
        assert t0["nozzle_temp_max"] == 230
        assert t0["bed_temp"] == 60
        # Empty slot
        t3 = unit["trays"][3]
        assert t3["tray_type"] == ""
        assert t3["remain"] is None

    def test_ams_status_surfaces_module_name_from_get_version(self) -> None:
        # AMS unit type isn't in print.ams.ams[]; it's resolved downstream from
        # the firmware module name.  Pre-seed the module cache so the method
        # surfaces module_name without a live get_version round-trip.
        adapter = self._adapter_with_ams([
            {"id": 0, "humidity": 3, "tray": [
                {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF"},
            ]},
        ])
        adapter._fw_modules = [{"name": "ota"}, {"name": "ams_f1/0"}]
        unit = adapter.get_ams_status()["units"][0]
        assert unit["module_name"] == "ams_f1/0"

    def test_ams_status_drying_telemetry_passthrough(self) -> None:
        adapter = self._adapter_with_ams([
            {"id": 0, "humidity": 2, "humidity_raw": 18, "dry_time": 120,
             "dry_setting": {"dry_temperature": 55, "dry_duration": 480},
             "tray": [{"id": 0, "tray_type": "PETG", "tray_color": "00FF00FF"}]},
        ])
        adapter._fw_modules = [{"name": "n3f/0"}]
        unit = adapter.get_ams_status()["units"][0]
        assert unit["module_name"] == "n3f/0"
        assert unit["humidity_raw"] == 18
        assert unit["dry_time"] == 120
        assert unit["dry_setting"] == {"dry_temperature": 55, "dry_duration": 480}

    def test_ams_status_no_module_name_when_modules_absent(self) -> None:
        # Older adapter with no get_version cache -> module_name absent (graceful).
        adapter = self._adapter_with_ams([
            {"id": 0, "tray": [{"id": 0, "tray_type": "PLA"}]},
        ])
        adapter._fw_modules = []
        adapter._fw_modules_requested = True  # skip the live get_version fetch
        unit = adapter.get_ams_status()["units"][0]
        assert "module_name" not in unit

    def test_ams_status_no_ams_attached(self) -> None:
        adapter = _adapter()
        adapter._mqtt_connected.set()
        adapter._connected = True
        adapter._mqtt_client = mock.MagicMock()
        publish_result = mock.MagicMock()
        publish_result.wait_for_publish = mock.MagicMock()
        publish_result.rc = mqtt.MQTT_ERR_SUCCESS
        adapter._mqtt_client.publish.return_value = publish_result
        adapter._last_status = {"gcode_state": "IDLE"}
        adapter._last_state_time = time.monotonic()
        result = adapter.get_ams_status()
        assert result["units"] == []
        assert result["ams_exist_bits"] == "0"

    def test_ams_status_ams_data_not_list(self) -> None:
        adapter = self._adapter_with_ams([])
        adapter._last_status["ams"] = "invalid"
        result = adapter.get_ams_status()
        assert result["units"] == []

    def test_ams_status_multiple_units(self) -> None:
        adapter = self._adapter_with_ams([
            {"id": 0, "humidity": 2, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 50, "tag_uid": ""}]},
            {"id": 1, "humidity": 5, "tray": [{"id": 0, "tray_type": "ABS", "tray_color": "000000FF", "remain": 30, "tag_uid": "xyz"}]},
        ])
        result = adapter.get_ams_status()
        assert len(result["units"]) == 2
        assert result["units"][0]["unit_id"] == 0
        assert result["units"][1]["unit_id"] == 1
        assert result["units"][1]["humidity"] == 5

    def test_ams_status_tray_now_255_means_external(self) -> None:
        adapter = self._adapter_with_ams([
            {"id": 0, "humidity": 3, "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 85, "tag_uid": ""}]},
        ])
        adapter._last_status["tray_now"] = "255"
        result = adapter.get_ams_status()
        assert result["tray_now"] == "255"

    def test_ams_status_remain_as_string(self) -> None:
        """Some firmware versions report remain as a string."""
        adapter = self._adapter_with_ams([
            {"id": 0, "humidity": "3", "tray": [{"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": "72", "tag_uid": ""}]},
        ])
        result = adapter.get_ams_status()
        assert result["units"][0]["humidity"] == 3
        assert result["units"][0]["trays"][0]["remain"] == 72

    def test_ams_status_malformed_tray_entry_skipped(self) -> None:
        adapter = self._adapter_with_ams([
            {"id": 0, "humidity": 3, "tray": ["not_a_dict", {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 50, "tag_uid": ""}]},
        ])
        result = adapter.get_ams_status()
        assert len(result["units"][0]["trays"]) == 1

    def test_ams_status_malformed_unit_skipped(self) -> None:
        adapter = self._adapter_with_ams(["not_a_dict"])
        result = adapter.get_ams_status()
        assert result["units"] == []

    def test_ams_status_missing_tray_key(self) -> None:
        adapter = self._adapter_with_ams([{"id": 0, "humidity": 3}])
        result = adapter.get_ams_status()
        assert len(result["units"]) == 1
        assert result["units"][0]["trays"] == []

    def test_ams_status_remaining_known_tracks_tag_uid(self) -> None:
        """`remain` is real only for an RFID-tagged spool — the AMS has
        no scale — so `remaining_known` follows a non-zero tag_uid."""
        adapter = self._adapter_with_ams([
            {
                "id": 0,
                "humidity": 3,
                "tray": [
                    {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 85, "tag_uid": "abc123"},
                    {"id": 1, "tray_type": "PLA", "tray_color": "00FF00FF", "remain": 0, "tag_uid": ""},
                    {"id": 2, "tray_type": "PLA", "tray_color": "0000FFFF", "remain": 0, "tag_uid": "0000000000000000"},
                ],
            }
        ])
        trays = adapter.get_ams_status()["units"][0]["trays"]
        assert trays[0]["remaining_known"] is True   # real RFID tag
        assert trays[1]["remaining_known"] is False  # no tag
        assert trays[2]["remaining_known"] is False  # all-zero placeholder tag

    def test_ams_status_humidity_known_false_on_ams_lite(self) -> None:
        """AMS Lite (A1 / A1 mini) has no humidity sensor, so its
        `humidity` is a placeholder; `humidity_known` flags that."""
        ams = [{"id": 0, "humidity": 3, "tray": [
            {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 50, "tag_uid": ""},
        ]}]
        for model in ("bambu_a1", "bambu_a1_mini"):
            adapter = self._adapter_with_ams(ams, printer_model=model)
            assert adapter.get_ams_status()["units"][0]["humidity_known"] is False

        full_ams = self._adapter_with_ams(ams, printer_model="bambu_x1c")
        assert full_ams.get_ams_status()["units"][0]["humidity_known"] is True

    # ------------------------------------------------------------------
    # Dict-wrapper AMS format (A1 / AMS Lite)
    # ------------------------------------------------------------------
    # The A1 series sends AMS data as a dict containing an inner "ams"
    # list plus top-level metadata, rather than a flat list at the
    # status level.  These tests verify the unwrapping logic.

    def _adapter_with_ams_dict_wrapper(
        self, ams_units: list[dict[str, Any]], **extra_fields: Any,
    ) -> BambuAdapter:
        """Create adapter with A1-style dict-wrapped AMS data in cache."""
        adapter = _adapter()
        adapter._mqtt_connected.set()
        adapter._connected = True
        adapter._mqtt_client = mock.MagicMock()
        publish_result = mock.MagicMock()
        publish_result.wait_for_publish = mock.MagicMock()
        adapter._mqtt_client.publish.return_value = publish_result
        wrapper: dict[str, Any] = {
            "ams": ams_units,
            "ams_exist_bits": "1",
            "tray_exist_bits": "f",
            "tray_now": "0",
            "tray_is_bbl_bits": "f",
            "tray_tar": "0",
            "tray_pre": "0",
            "tray_read_done_bits": "f",
            "tray_reading_bits": "0",
            "version": 4,
            "insert_flag": True,
            "power_on_flag": True,
        }
        wrapper.update(extra_fields)
        adapter._last_status = {
            "gcode_state": "IDLE",
            "ams": wrapper,
        }
        adapter._last_state_time = time.monotonic()
        return adapter

    def test_ams_dict_wrapper_basic(self) -> None:
        """A1-style dict wrapper is unwrapped and trays are parsed."""
        adapter = self._adapter_with_ams_dict_wrapper([
            {
                "id": "0",
                "humidity": "5",
                "tray": [
                    {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 80, "tag_uid": ""},
                    {"id": "1", "tray_type": "PLA", "tray_color": "161616FF", "remain": 60, "tag_uid": ""},
                    {"id": "2", "tray_type": "PLA", "tray_color": "898989FF", "remain": 40, "tag_uid": ""},
                    {"id": "3", "tray_type": "PLA", "tray_color": "F72323FF", "remain": 20, "tag_uid": ""},
                ],
            }
        ])
        result = adapter.get_ams_status()
        assert result["ams_exist_bits"] == "1"
        assert result["tray_exist_bits"] == "f"
        assert result["tray_now"] == "0"
        assert len(result["units"]) == 1
        trays = result["units"][0]["trays"]
        assert len(trays) == 4
        assert trays[0]["tray_color"] == "FFFFFFFF"
        assert trays[1]["tray_color"] == "161616FF"
        assert trays[3]["tray_color"] == "F72323FF"

    def test_ams_dict_wrapper_metadata_from_wrapper(self) -> None:
        """ams_exist_bits / tray_exist_bits come from the wrapper, not status root."""
        adapter = self._adapter_with_ams_dict_wrapper(
            [],
            ams_exist_bits="3",
            tray_exist_bits="ff",
            tray_now="2",
            tray_pre="1",
            tray_tar="3",
        )
        result = adapter.get_ams_status()
        assert result["ams_exist_bits"] == "3"
        assert result["tray_exist_bits"] == "ff"
        assert result["tray_now"] == "2"
        assert result["tray_pre"] == "1"
        assert result["tray_tar"] == "3"

    def test_ams_dict_wrapper_empty_units(self) -> None:
        """Dict wrapper with empty inner ams list returns no units."""
        adapter = self._adapter_with_ams_dict_wrapper([])
        result = adapter.get_ams_status()
        assert result["units"] == []
        # Metadata still comes from wrapper.
        assert result["ams_exist_bits"] == "1"

    def test_ams_dict_wrapper_inner_not_list(self) -> None:
        """Dict wrapper where inner 'ams' is not a list returns no units."""
        adapter = self._adapter_with_ams_dict_wrapper([])
        adapter._last_status["ams"]["ams"] = "corrupt"
        result = adapter.get_ams_status()
        assert result["units"] == []

    def test_ams_dict_wrapper_missing_inner_ams_key(self) -> None:
        """Dict wrapper missing the inner 'ams' key returns no units."""
        adapter = self._adapter_with_ams_dict_wrapper([])
        del adapter._last_status["ams"]["ams"]
        result = adapter.get_ams_status()
        assert result["units"] == []

    def test_ams_dict_wrapper_string_ids_coerced(self) -> None:
        """A1 sends slot IDs as strings; they should be parsed correctly."""
        adapter = self._adapter_with_ams_dict_wrapper([
            {
                "id": "0",
                "humidity": "3",
                "tray": [
                    {"id": "0", "tray_type": "PLA", "tray_color": "FF0000FF", "remain": "72", "tag_uid": ""},
                ],
            }
        ])
        result = adapter.get_ams_status()
        unit = result["units"][0]
        assert unit["humidity"] == 3
        assert unit["trays"][0]["remain"] == 72

    def test_ams_dict_wrapper_tray_now_255_external_spool(self) -> None:
        """tray_now=255 inside dict wrapper means external spool."""
        adapter = self._adapter_with_ams_dict_wrapper(
            [{"id": "0", "humidity": "5", "tray": []}],
            tray_now="255",
        )
        result = adapter.get_ams_status()
        assert result["tray_now"] == "255"

    def test_ams_flat_list_still_works(self) -> None:
        """Flat list format (X1/P1 style) continues to work after fix."""
        adapter = self._adapter_with_ams([
            {"id": 0, "humidity": 3, "tray": [
                {"id": 0, "tray_type": "PLA", "tray_color": "FF0000FF", "remain": 85, "tag_uid": ""},
            ]},
        ])
        result = adapter.get_ams_status()
        assert len(result["units"]) == 1
        assert result["units"][0]["trays"][0]["tray_color"] == "FF0000FF"
        assert result["ams_exist_bits"] == "1"


class TestBambuAdapterStartPrintConfigurable:
    """Tests for configurable start_print parameters (AMS, calibration, etc.)."""

    def test_start_print_with_ams_enabled(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.start_print("model.3mf", use_ams=True, ams_mapping=[0, 1, 2, 3])
        assert result.success is True
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["use_ams"] is True
        assert payload["print"]["ams_mapping"] == [0, 1, 2, 3]

    def test_start_print_defaults_ams_off(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.start_print("model.3mf")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["use_ams"] is False
        # External spool is sent as an empty mapping, so no AMS slot is
        # named.
        assert payload["print"]["ams_mapping"] == []

    def test_start_print_timelapse_enabled(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.start_print("model.3mf", timelapse=True)
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["timelapse"] is True

    def test_start_print_skip_calibrations(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.start_print(
            "model.3mf", bed_leveling=False, flow_cali=False, vibration_cali=False,
        )
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["bed_leveling"] is False
        assert payload["print"]["flow_cali"] is False
        assert payload["print"]["vibration_cali"] is False

    def test_start_print_layer_inspect(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.start_print("model.3mf", layer_inspect=True)
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["layer_inspect"] is True

    def test_start_print_custom_bed_type(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.start_print("model.3mf", bed_type="textured_plate")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["bed_type"] == "textured_plate"

    def test_start_print_plate_number(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.start_print("model.3mf", plate_number=3)
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["param"] == "Metadata/plate_3.gcode"

    def test_start_print_ams_mapping_negative_one(self, adapter_with_mqtt: BambuAdapter) -> None:
        """ams_mapping with -1 means unused slot."""
        adapter_with_mqtt.start_print("model.3mf", use_ams=True, ams_mapping=[0, -1, -1, -1])
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["ams_mapping"] == [0, -1, -1, -1]

    def test_start_print_invalid_ams_mapping_type(self, adapter_with_mqtt: BambuAdapter) -> None:
        """Non-list ams_mapping falls back to default."""
        adapter_with_mqtt.start_print("model.3mf", ams_mapping="invalid")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["ams_mapping"] == []

    def test_start_print_gcode_ignores_ams_params(self, adapter_with_mqtt: BambuAdapter) -> None:
        """G-code files use gcode_file command, not project_file — kwargs are ignored."""
        adapter_with_mqtt.start_print("test.gcode", use_ams=True, timelapse=True)
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["command"] == "gcode_file"
        assert "use_ams" not in payload["print"]

    def test_start_print_all_params_combined(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt.start_print(
            "multi.3mf",
            use_ams=True,
            ams_mapping=[2, 0, 1, 3],
            timelapse=True,
            bed_leveling=False,
            flow_cali=False,
            vibration_cali=False,
            layer_inspect=True,
            bed_type="engineering_plate",
            plate_number=2,
        )
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        p = payload["print"]
        assert p["use_ams"] is True
        assert p["ams_mapping"] == [2, 0, 1, 3]
        assert p["timelapse"] is True
        assert p["bed_leveling"] is False
        assert p["flow_cali"] is False
        assert p["vibration_cali"] is False
        assert p["layer_inspect"] is True
        assert p["bed_type"] == "engineering_plate"
        assert p["param"] == "Metadata/plate_2.gcode"


# ---------------------------------------------------------------------------
# 3MF filament detection tests
# ---------------------------------------------------------------------------


class TestDetect3mfFilaments:
    """Tests for _detect_3mf_filaments static method."""

    def test_single_plate_two_colors(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF", "#808080"]}),
            )
        result = BambuAdapter._detect_3mf_filaments(str(threemf), 1)
        assert result == ["#FFFFFF", "#808080"]

    def test_plate_2_metadata(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FF0000"]}),
            )
            zf.writestr(
                "Metadata/plate_2.json",
                json.dumps({"filament_colors": ["#00FF00", "#0000FF"]}),
            )
        result = BambuAdapter._detect_3mf_filaments(str(threemf), 2)
        assert result == ["#00FF00", "#0000FF"]

    def test_missing_metadata_returns_none(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr("3D/model.model", "<model/>")
        result = BambuAdapter._detect_3mf_filaments(str(threemf), 1)
        assert result is None

    def test_empty_colors_returns_none(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": []}),
            )
        result = BambuAdapter._detect_3mf_filaments(str(threemf), 1)
        assert result is None

    def test_invalid_zip_returns_none(self, tmp_path: Any) -> None:
        bad_file = tmp_path / "notazip.3mf"
        bad_file.write_text("not a zip")
        result = BambuAdapter._detect_3mf_filaments(str(bad_file), 1)
        assert result is None

    def test_nonexistent_file_returns_none(self) -> None:
        result = BambuAdapter._detect_3mf_filaments("/nonexistent/path.3mf", 1)
        assert result is None

    def test_missing_filament_colors_key(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"other_key": "value"}),
            )
        result = BambuAdapter._detect_3mf_filaments(str(threemf), 1)
        assert result is None


class TestBuildAmsMappingFrom3mf:
    """Tests for _build_ams_mapping_from_3mf: gap-aware mapping builder."""

    def _make_3mf(
        self, tmp_path: Any, *,
        filament_colors: list[str],
        filament_ids: list[int] | None = None,
    ) -> str:
        import zipfile
        meta: dict[str, Any] = {"filament_colors": filament_colors}
        if filament_ids is not None:
            meta["filament_ids"] = filament_ids
        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr("Metadata/plate_1.json", json.dumps(meta))
        return str(threemf)

    def test_contiguous_ids(self, tmp_path: Any) -> None:
        """filament_ids [0, 1] produces simple [0, 1] mapping."""
        path = self._make_3mf(
            tmp_path,
            filament_colors=["#000000", "#FFFFFF"],
            filament_ids=[0, 1],
        )
        result = BambuAdapter._build_ams_mapping_from_3mf(path)
        assert result == [0, 1]

    def test_gap_in_ids(self, tmp_path: Any) -> None:
        """filament_ids [0, 2] produces [0, -1, 1] with placeholder for unused ID 1."""
        path = self._make_3mf(
            tmp_path,
            filament_colors=["#161616", "#FFFFFF"],
            filament_ids=[0, 2],
        )
        result = BambuAdapter._build_ams_mapping_from_3mf(path)
        assert result == [0, -1, 1]

    def test_three_filaments_with_gap(self, tmp_path: Any) -> None:
        """filament_ids [0, 2, 3] → [0, -1, 1, 2]."""
        path = self._make_3mf(
            tmp_path,
            filament_colors=["#FF0000", "#00FF00", "#0000FF"],
            filament_ids=[0, 2, 3],
        )
        result = BambuAdapter._build_ams_mapping_from_3mf(path)
        assert result == [0, -1, 1, 2]

    def test_single_filament_returns_none(self, tmp_path: Any) -> None:
        """Single-color model doesn't need multi-material mapping."""
        path = self._make_3mf(
            tmp_path,
            filament_colors=["#000000"],
            filament_ids=[0],
        )
        result = BambuAdapter._build_ams_mapping_from_3mf(path)
        assert result is None

    def test_missing_filament_ids_falls_back_to_sequential(self, tmp_path: Any) -> None:
        """No filament_ids key → sequential fallback [0, 1]."""
        path = self._make_3mf(
            tmp_path,
            filament_colors=["#000000", "#FFFFFF"],
        )
        result = BambuAdapter._build_ams_mapping_from_3mf(path)
        assert result == [0, 1]

    def test_mismatched_lengths_falls_back_to_sequential(self, tmp_path: Any) -> None:
        """filament_ids length != colors length → sequential fallback."""
        path = self._make_3mf(
            tmp_path,
            filament_colors=["#000000", "#FFFFFF"],
            filament_ids=[0, 1, 2],  # 3 IDs but only 2 colors
        )
        result = BambuAdapter._build_ams_mapping_from_3mf(path)
        assert result == [0, 1]

    def test_nonexistent_file_returns_none(self) -> None:
        result = BambuAdapter._build_ams_mapping_from_3mf("/nonexistent.3mf")
        assert result is None

    def test_gba_holder_real_metadata(self, tmp_path: Any) -> None:
        """Reproduces the exact GBA holder case: filament_ids [0, 2]."""
        path = self._make_3mf(
            tmp_path,
            filament_colors=["#161616", "#FFFFFF"],
            filament_ids=[0, 2],
        )
        mapping = BambuAdapter._build_ams_mapping_from_3mf(path)
        # ID 0 (black) → tray 0, ID 1 → unused, ID 2 (white) → tray 1
        assert mapping == [0, -1, 1]
        # So for the user's AMS (slot 0=white, slot 1=black):
        # They'd override: ams_mapping=[1, -1, 0]
        # mapping[0]=1 → filament 0 (black) → AMS tray 1 (black) ✓
        # mapping[2]=0 → filament 2 (white) → AMS tray 0 (white) ✓


class TestFilamentCount3mf:
    """Tests for filament_count_3mf: the single- vs multi-material gate that
    decides whether a reslice routes through the resolver or defers to the
    adapter's multi-material auto-detect."""

    def _make_3mf(
        self, tmp_path: Any, *,
        filament_colors: list[str] | None = None,
        filament_ids: list[int] | None = None,
    ) -> str:
        import zipfile
        meta: dict[str, Any] = {}
        if filament_colors is not None:
            meta["filament_colors"] = filament_colors
        if filament_ids is not None:
            meta["filament_ids"] = filament_ids
        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr("Metadata/plate_1.json", json.dumps(meta))
        return str(threemf)

    def test_single_material_returns_one(self, tmp_path: Any) -> None:
        path = self._make_3mf(tmp_path, filament_colors=["#000000"])
        assert BambuAdapter.filament_count_3mf(path) == 1

    def test_multi_material_returns_count(self, tmp_path: Any) -> None:
        path = self._make_3mf(tmp_path, filament_colors=["#000000", "#FFFFFF"])
        assert BambuAdapter.filament_count_3mf(path) == 2

    def test_unreadable_returns_none(self) -> None:
        # Fail-safe: callers treat None as "assume multi-material → defer".
        assert BambuAdapter.filament_count_3mf("/nonexistent.3mf") is None

    def test_counts_filament_ids_when_no_colors(self, tmp_path: Any) -> None:
        path = self._make_3mf(tmp_path, filament_ids=[0, 2])
        assert BambuAdapter.filament_count_3mf(path) == 2


# ---------------------------------------------------------------------------
# AMS color mismatch check tests
# ---------------------------------------------------------------------------


class TestCheckAmsColorMismatch:
    """Tests for _check_ams_color_mismatch method."""

    def test_matching_colors_no_warnings(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF", "#000000"]}),
            )
        # Mock AMS status with matching colors.
        adapter_with_mqtt.get_ams_status = mock.MagicMock(return_value={
            "units": [{
                "trays": [
                    {"slot": 0, "tray_color": "FFFFFFFF"},
                    {"slot": 1, "tray_color": "000000FF"},
                ],
            }],
        })
        warnings = adapter_with_mqtt._check_ams_color_mismatch(str(threemf), 1, [0, 1])
        assert warnings == []

    def test_mismatched_color_returns_warning(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF", "#808080"]}),
            )
        # AMS slot 1 has black instead of gray.
        adapter_with_mqtt.get_ams_status = mock.MagicMock(return_value={
            "units": [{
                "trays": [
                    {"slot": 0, "tray_color": "FFFFFFFF"},
                    {"slot": 1, "tray_color": "000000FF"},
                ],
            }],
        })
        warnings = adapter_with_mqtt._check_ams_color_mismatch(str(threemf), 1, [0, 1])
        assert len(warnings) == 1
        assert "mismatch" in warnings[0].lower()
        assert "808080" in warnings[0]
        assert "000000" in warnings[0]

    def test_no_3mf_metadata_returns_empty(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr("3D/model.model", "<model/>")
        warnings = adapter_with_mqtt._check_ams_color_mismatch(str(threemf), 1, [0])
        assert warnings == []

    def test_ams_error_returns_empty(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF"]}),
            )
        # Simulate AMS status failure.
        adapter_with_mqtt.get_ams_status = mock.MagicMock(side_effect=Exception("AMS offline"))
        warnings = adapter_with_mqtt._check_ams_color_mismatch(str(threemf), 1, [0])
        assert warnings == []


# ---------------------------------------------------------------------------
# Auto-detect filament + AMS integration in start_print
# ---------------------------------------------------------------------------


class TestStartPrintAutoDetect:
    """Tests for auto-detection of filament count and AMS color warnings in start_print."""

    def test_auto_detect_enables_ams_for_multi_filament(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF", "#808080"]}),
            )
        result = adapter_with_mqtt.start_print(
            "model.3mf", local_file_path=str(threemf),
        )
        assert result.success is True
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["use_ams"] is True
        assert payload["print"]["ams_mapping"] == [0, 1]

    def test_explicit_ams_mapping_overrides_auto_detect(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF", "#808080"]}),
            )
        result = adapter_with_mqtt.start_print(
            "model.3mf", ams_mapping=[2, 3], use_ams=True, local_file_path=str(threemf),
        )
        assert result.success is True
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["ams_mapping"] == [2, 3]

    def test_single_filament_no_auto_ams(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF"]}),
            )
        result = adapter_with_mqtt.start_print(
            "model.3mf", local_file_path=str(threemf),
        )
        assert result.success is True
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        # Single filament: no AMS needed, so the external-spool empty mapping.
        assert payload["print"]["use_ams"] is False
        assert payload["print"]["ams_mapping"] == []

    def test_color_warning_in_result_message(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF", "#808080"]}),
            )
        adapter_with_mqtt.get_ams_status = mock.MagicMock(return_value={
            "units": [{
                "trays": [
                    {"slot": 0, "tray_color": "FFFFFFFF"},
                    {"slot": 1, "tray_color": "000000FF"},
                ],
            }],
        })
        result = adapter_with_mqtt.start_print(
            "model.3mf", local_file_path=str(threemf),
        )
        assert result.success is True
        assert "WARNING" in result.message
        assert "mismatch" in result.message.lower()


# ---------------------------------------------------------------------------
# Gcode path based on storage detection
# ---------------------------------------------------------------------------


class TestStartPrintGcodePath:
    """Tests for gcode file path construction based on detected storage path."""

    def test_default_path_a1_series(self, adapter_with_mqtt: BambuAdapter) -> None:
        """Default (no cached storage path) uses /sdcard/model/ (A1 series)."""
        adapter_with_mqtt.start_print("test.gcode")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["param"] == "/sdcard/model/test.gcode"

    def test_cached_model_path(self, adapter_with_mqtt: BambuAdapter) -> None:
        """When upload detected /model (A1), gcode uses /sdcard/model/."""
        adapter_with_mqtt._last_storage_path = "/model"
        adapter_with_mqtt.start_print("test.gcode")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["param"] == "/sdcard/model/test.gcode"

    def test_cached_sdcard_path_x1_p1(self, adapter_with_mqtt: BambuAdapter) -> None:
        """When upload detected /sdcard (X1/P1), gcode uses /sdcard/."""
        adapter_with_mqtt._last_storage_path = "/sdcard"
        adapter_with_mqtt.start_print("test.gcode")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["param"] == "/sdcard/test.gcode"

    def test_full_path_preserved(self, adapter_with_mqtt: BambuAdapter) -> None:
        """Full path (starts with /) is preserved regardless of cache."""
        adapter_with_mqtt._last_storage_path = "/model"
        adapter_with_mqtt.start_print("/sdcard/custom/test.gcode")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["param"] == "/sdcard/custom/test.gcode"


class TestWaitForPrintStartErrorDetection:
    """Tests for print_error detection during _wait_for_print_start polling."""

    def test_stale_failed_from_a_cancelled_job_is_not_this_jobs_failure(
        self, adapter_with_mqtt: BambuAdapter,
    ) -> None:
        """A start must not be declared failed on a "failed" state that
        names no error, or nothing that hangs off a successful start runs:
        keep waiting."""
        adapter_with_mqtt._last_status = {"gcode_state": "failed", "print_error": 0}
        reports = iter([
            {"gcode_state": "failed", "print_error": 0},
            {"gcode_state": "failed", "print_error": 0},
            {"gcode_state": "prepare", "print_error": 0},
        ])

        def _next_report(_seconds: float) -> None:
            adapter_with_mqtt._last_status = next(reports)

        with mock.patch("kiln.printers.bambu.time.sleep", side_effect=_next_report):
            state, err = adapter_with_mqtt._wait_for_print_start(timeout=5.0)
        assert state == "prepare"
        assert err is None

    def test_stale_failed_that_never_clears_times_out_rather_than_failing(
        self, adapter_with_mqtt: BambuAdapter,
    ) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "failed", "print_error": 0}
        with mock.patch("kiln.printers.bambu.time.monotonic", side_effect=_clock_past_deadline()), \
                mock.patch("kiln.printers.bambu.time.sleep"):
            state, err = adapter_with_mqtt._wait_for_print_start(timeout=2.0)
        assert state == "timeout"
        assert err is None

    def test_failed_with_a_real_error_code_is_still_a_failure(
        self, adapter_with_mqtt: BambuAdapter,
    ) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "failed", "print_error": 302022657}
        with mock.patch("kiln.printers.bambu.time.sleep"):
            state, err = adapter_with_mqtt._wait_for_print_start(timeout=2.0)
        assert state == "failed"
        assert err == 302022657

    def test_returns_error_code_on_known_error(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "idle", "print_error": 84033543}
        with mock.patch("kiln.printers.bambu.time.sleep"):
            state, err = adapter_with_mqtt._wait_for_print_start(timeout=2.0)
        assert state == "failed"
        assert err == 84033543

    def test_returns_none_error_on_clean_start(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "running", "print_error": 0}
        state, err = adapter_with_mqtt._wait_for_print_start(timeout=2.0)
        assert state == "running"
        assert err is None

    def test_timeout_with_no_error(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "idle", "print_error": 0}
        with mock.patch("kiln.printers.bambu.time.monotonic", side_effect=_clock_past_deadline()), \
                mock.patch("kiln.printers.bambu.time.sleep"):
            state, err = adapter_with_mqtt._wait_for_print_start()
        assert state == "timeout"
        assert err is None

    def test_error_code_surfaces_while_idle(self, adapter_with_mqtt: BambuAdapter) -> None:
        """If printer reports error while still IDLE, short-circuit to failed."""
        adapter_with_mqtt._last_status = {"gcode_state": "idle", "print_error": 0}
        call_count = 0

        def fake_sleep(secs: float) -> None:
            nonlocal call_count
            call_count += 1
            if call_count >= 2:
                adapter_with_mqtt._last_status["print_error"] = 84033543

        with mock.patch("kiln.printers.bambu.time.sleep", side_effect=fake_sleep):
            state, err = adapter_with_mqtt._wait_for_print_start(timeout=30.0)
        assert state == "failed"
        assert err == 84033543

    def test_string_error_code_parsed(self, adapter_with_mqtt: BambuAdapter) -> None:
        """print_error may arrive as a string — ensure it's parsed."""
        adapter_with_mqtt._last_status = {"gcode_state": "idle", "print_error": "84033543"}
        with mock.patch("kiln.printers.bambu.time.sleep"):
            state, err = adapter_with_mqtt._wait_for_print_start(timeout=2.0)
        assert err == 84033543

    def test_the_last_job_s_error_is_not_this_job_s_rejection(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """A cancelled job can leave its error in the cache; a frame older
        than the start command describes the previous job, so it is not
        evidence about this start."""
        adapter_with_mqtt._last_status = {
            "gcode_state": "idle", "print_error": 50348032,
        }
        adapter_with_mqtt._last_state_time = 100.0  # last frame: the cancel
        command_sent_at = 150.0                     # command went out later

        with mock.patch("kiln.printers.bambu.time.sleep"), mock.patch(
            "kiln.printers.bambu.time.monotonic",
            side_effect=[151.0, 151.0, 200.0],
        ):
            state, err = adapter_with_mqtt._wait_for_print_start(
                sent_at=command_sent_at,
            )

        assert state == "timeout", (
            "a pre-command frame was read as this job's verdict"
        )
        assert err is None, "the previous job's error code leaked into this start"

    def test_a_fresh_frame_after_the_command_is_still_believed(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """The freshness guard must not blind the check to real failures."""
        adapter_with_mqtt._last_status = {
            "gcode_state": "failed", "print_error": 84033543,
        }
        adapter_with_mqtt._last_state_time = 200.0  # frame POSTDATES command

        with mock.patch("kiln.printers.bambu.time.sleep"), mock.patch(
            "kiln.printers.bambu.time.monotonic", side_effect=[151.0, 151.0, 300.0],
        ):
            state, err = adapter_with_mqtt._wait_for_print_start(sent_at=150.0)

        assert state == "failed"
        assert err == 84033543


class TestStartPrintErrorMessages:
    """Tests that start_print surfaces actionable error messages."""

    def test_known_error_includes_fix_instructions(self, adapter_with_mqtt: BambuAdapter) -> None:
        adapter_with_mqtt._last_status = {"gcode_state": "idle", "print_error": 84033543}
        with mock.patch("kiln.printers.bambu.time.sleep"):
            result = adapter_with_mqtt.start_print("test.3mf")
        assert result.success is False
        assert "LAN Only Mode and Developer Mode both on" in result.message
        assert "Bambu Handy" in result.message
        assert "switch them off and on again" in result.message

    def test_nozzle_clump_error_suggests_bypass(self, adapter_with_mqtt: BambuAdapter) -> None:
        # 0x03008014 = 50364436 decimal — nozzle clumping detection by probing.
        adapter_with_mqtt._last_status = {"gcode_state": "idle", "print_error": 0x03008014}
        with mock.patch("kiln.printers.bambu.time.sleep"):
            result = adapter_with_mqtt.start_print("test.3mf")
        assert result.success is False
        assert "nozzle_clog_detect=False" in result.message
        assert "--no-nozzle-check" in result.message

    def test_unknown_error_is_said_as_the_printer_screen_shows_it(self, adapter_with_mqtt: BambuAdapter) -> None:
        from kiln.plain_words import technical_words

        adapter_with_mqtt._last_status = {"gcode_state": "idle", "print_error": 12345678}
        with mock.patch("kiln.printers.bambu.time.sleep"):
            result = adapter_with_mqtt.start_print("test.3mf")
        assert result.success is False
        # 12345678 is 0x00BC614E: the screen's two groups of four.
        assert "00BC-614E" in result.message
        assert "printer's screen" in result.message
        for raw in ("12345678", "hex", "Wiki", "LCD", "test.3mf"):
            assert raw not in result.message, raw
        assert technical_words(result.message) == [], result.message

    def test_no_error_code_returns_preparing_success(self, adapter_with_mqtt: BambuAdapter) -> None:
        """No error code + ack timeout = printer is simply still preparing.

        The honest response is ``success=True`` with a ``preparing`` hint.
        Previously this returned a scary ``did not transition`` failure
        even though the command had been accepted.
        """
        adapter_with_mqtt._last_status = {"gcode_state": "idle", "print_error": 0}
        with mock.patch("kiln.printers.bambu.time.monotonic", side_effect=_clock_past_deadline()), \
                mock.patch("kiln.printers.bambu.time.sleep"):
            result = adapter_with_mqtt.start_print("test.3mf")
        assert result.success is True
        assert "accepted" in result.message
        assert "preparing" in result.message
        assert "did not transition" not in result.message


class TestValidate3mfFilamentIds:
    """Tests for filament_ids vs AMS capacity validation."""

    def test_valid_filament_ids(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        """filament_ids within AMS capacity passes validation."""
        import zipfile

        three_mf = tmp_path / "test.3mf"
        with zipfile.ZipFile(three_mf, "w") as zf:
            meta = json.dumps({"filament_ids": [0, 1], "filament_colors": ["#000000", "#FFFFFF"]})
            zf.writestr("Metadata/plate_1.json", meta)

        adapter_with_mqtt._last_status = {
            "gcode_state": "idle",
            "ams": [{"id": 0, "tray": [
                {"id": "0"}, {"id": "1"}, {"id": "2"}, {"id": "3"},
            ]}],
        }
        issues = adapter_with_mqtt._validate_3mf_filament_ids(str(three_mf), 1)
        assert issues == []

    def test_filament_ids_exceed_ams_capacity(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        """filament_ids referencing slot 7 on a 4-slot AMS is caught."""
        import zipfile

        three_mf = tmp_path / "test.3mf"
        with zipfile.ZipFile(three_mf, "w") as zf:
            meta = json.dumps({"filament_ids": [7], "filament_colors": ["#161616"]})
            zf.writestr("Metadata/plate_1.json", meta)

        adapter_with_mqtt._last_status = {
            "gcode_state": "idle",
            "ams": [{"id": 0, "tray": [
                {"id": "0"}, {"id": "1"}, {"id": "2"}, {"id": "3"},
            ]}],
        }
        issues = adapter_with_mqtt._validate_3mf_filament_ids(str(three_mf), 1)
        assert len(issues) == 1
        assert "index 7" in issues[0]
        assert "4 tray(s) (A1, A2, A3, A4)" in issues[0]

    def test_no_metadata_no_issues(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        """Missing plate metadata returns no issues."""
        import zipfile

        three_mf = tmp_path / "test.3mf"
        with zipfile.ZipFile(three_mf, "w") as zf:
            zf.writestr("dummy.txt", "placeholder")
        issues = adapter_with_mqtt._validate_3mf_filament_ids(str(three_mf), 1)
        assert issues == []

    def test_no_ams_data_skips_validation(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        """No AMS info available — validation is silently skipped."""
        import zipfile

        three_mf = tmp_path / "test.3mf"
        with zipfile.ZipFile(three_mf, "w") as zf:
            meta = json.dumps({"filament_ids": [7], "filament_colors": ["#161616"]})
            zf.writestr("Metadata/plate_1.json", meta)

        adapter_with_mqtt._last_status = {"gcode_state": "idle"}
        issues = adapter_with_mqtt._validate_3mf_filament_ids(str(three_mf), 1)
        assert issues == []

    def test_start_print_blocks_on_filament_ids_mismatch(
        self, adapter_with_mqtt: BambuAdapter, tmp_path: Any,
    ) -> None:
        """start_print refuses to print if filament_ids exceed AMS slots."""
        import zipfile

        three_mf = tmp_path / "test.3mf"
        with zipfile.ZipFile(three_mf, "w") as zf:
            meta = json.dumps({"filament_ids": [7], "filament_colors": ["#161616"]})
            zf.writestr("Metadata/plate_1.json", meta)

        adapter_with_mqtt._last_status = {
            "gcode_state": "idle",
            "ams": [{"id": 0, "tray": [
                {"id": "0"}, {"id": "1"}, {"id": "2"}, {"id": "3"},
            ]}],
        }
        result = adapter_with_mqtt.start_print(
            "test.3mf",
            local_file_path=str(three_mf),
        )
        assert result.success is False
        assert "filament profile index 7" in result.message
        assert "Re-slice" in result.message


# ---------------------------------------------------------------------------
# 3MF printer model detection tests
# ---------------------------------------------------------------------------


class TestDetect3mfPrinterModel:
    """Tests for _detect_3mf_printer_model static method.

    Covers: plate JSON model field, XML config files, missing metadata,
    invalid zip, nonexistent file.
    """

    def test_model_from_plate_json(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "BBL-X1C", "filament_colors": ["#FFFFFF"]}),
            )
        result = BambuAdapter._detect_3mf_printer_model(str(threemf))
        assert result == "BBL-X1C"

    def test_model_from_plate_json_plate_2(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "BBL-X1C"}),
            )
            zf.writestr(
                "Metadata/plate_2.json",
                json.dumps({"printer_model": "BBL-A1"}),
            )
        result = BambuAdapter._detect_3mf_printer_model(str(threemf), plate_number=2)
        assert result == "BBL-A1"

    def test_model_from_xml_config_machine_tag(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        xml_content = '<config><machine>Bambu Lab X1 Carbon</machine></config>'
        with zipfile.ZipFile(threemf, "w") as zf:
            # No printer_model in plate JSON — fall through to XML.
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF"]}),
            )
            zf.writestr("Metadata/model_settings.config", xml_content)
        result = BambuAdapter._detect_3mf_printer_model(str(threemf))
        assert result == "Bambu Lab X1 Carbon"

    def test_model_from_xml_config_printer_model_tag(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        xml_content = '<config><printer_model>BBL-P1S</printer_model></config>'
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF"]}),
            )
            zf.writestr("Metadata/slice_info.config", xml_content)
        result = BambuAdapter._detect_3mf_printer_model(str(threemf))
        assert result == "BBL-P1S"

    def test_model_from_xml_attribute(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        xml_content = '<config printer_model="BBL-A1M" />'
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF"]}),
            )
            zf.writestr("Metadata/model_settings.config", xml_content)
        result = BambuAdapter._detect_3mf_printer_model(str(threemf))
        assert result == "BBL-A1M"

    def test_no_model_in_metadata_returns_none(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"filament_colors": ["#FFFFFF"]}),
            )
        result = BambuAdapter._detect_3mf_printer_model(str(threemf))
        assert result is None

    def test_missing_plate_metadata_returns_none(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr("3D/model.model", "<model/>")
        result = BambuAdapter._detect_3mf_printer_model(str(threemf))
        assert result is None

    def test_invalid_zip_returns_none(self, tmp_path: Any) -> None:
        bad_file = tmp_path / "notazip.3mf"
        bad_file.write_text("not a zip")
        result = BambuAdapter._detect_3mf_printer_model(str(bad_file))
        assert result is None

    def test_nonexistent_file_returns_none(self) -> None:
        result = BambuAdapter._detect_3mf_printer_model("/nonexistent/path.3mf")
        assert result is None

    def test_empty_printer_model_returns_none(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "  "}),
            )
        result = BambuAdapter._detect_3mf_printer_model(str(threemf))
        assert result is None

    def test_plate_json_takes_priority_over_xml(self, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        xml_content = '<config><machine>Bambu Lab A1</machine></config>'
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "BBL-X1C"}),
            )
            zf.writestr("Metadata/model_settings.config", xml_content)
        result = BambuAdapter._detect_3mf_printer_model(str(threemf))
        assert result == "BBL-X1C"


# ---------------------------------------------------------------------------
# Printer model mismatch check tests
# ---------------------------------------------------------------------------


class TestCheckPrinterModelMismatch:
    """Tests for _check_printer_model_mismatch method.

    Covers: matching model (no warning), mismatched model (warning),
    unknown 3MF model (no warning), unknown serial prefix (no warning),
    no metadata (no warning), exception handling.
    """

    def test_matching_model_no_warning(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "BBL-P1S"}),
            )
        # Default fixture serial is "01P00A000000001" — prefix "01P" → p1s.
        warnings = adapter_with_mqtt._check_printer_model_mismatch(str(threemf))
        assert warnings == []

    def test_mismatched_model_returns_warning(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "BBL-X1C"}),
            )
        # Fixture serial "01P00A000000001" → p1s, but 3MF is for x1c.
        warnings = adapter_with_mqtt._check_printer_model_mismatch(str(threemf))
        assert len(warnings) == 1
        assert "mismatch" in warnings[0].lower()
        assert "BBL-X1C" in warnings[0]
        assert "x1c" in warnings[0]
        assert "p1s" in warnings[0]

    def test_unknown_3mf_model_no_warning(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "UNKNOWN-PRINTER-2099"}),
            )
        warnings = adapter_with_mqtt._check_printer_model_mismatch(str(threemf))
        assert warnings == []

    def test_unknown_serial_prefix_no_warning(self, tmp_path: Any) -> None:
        import zipfile

        adapter = _adapter(serial="ZZZ00000000001")
        adapter._mqtt_connected.set()
        adapter._connected = True
        adapter._mqtt_client = mock.MagicMock()

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "BBL-X1C"}),
            )
        warnings = adapter._check_printer_model_mismatch(str(threemf))
        assert warnings == []

    def test_no_metadata_no_warning(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        import zipfile

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr("3D/model.model", "<model/>")
        warnings = adapter_with_mqtt._check_printer_model_mismatch(str(threemf))
        assert warnings == []

    def test_invalid_zip_no_warning(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        bad_file = tmp_path / "notazip.3mf"
        bad_file.write_text("not a zip")
        warnings = adapter_with_mqtt._check_printer_model_mismatch(str(bad_file))
        assert warnings == []

    def test_a1_serial_with_x1c_profile_warns(self, tmp_path: Any) -> None:
        import zipfile

        adapter = _adapter(serial="03900A000000001")
        adapter._mqtt_connected.set()
        adapter._connected = True
        adapter._mqtt_client = mock.MagicMock()

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "BBL-X1C"}),
            )
        warnings = adapter._check_printer_model_mismatch(str(threemf))
        assert len(warnings) == 1
        assert "x1c" in warnings[0]
        assert "a1" in warnings[0]

    def test_matching_a1_mini_no_warning(self, tmp_path: Any) -> None:
        import zipfile

        adapter = _adapter(serial="03000A000000001")
        adapter._mqtt_connected.set()
        adapter._connected = True
        adapter._mqtt_client = mock.MagicMock()

        threemf = tmp_path / "model.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr(
                "Metadata/plate_1.json",
                json.dumps({"printer_model": "BBL-A1M"}),
            )
        warnings = adapter._check_printer_model_mismatch(str(threemf))
        assert warnings == []


class TestBambuAdapterCalibration:
    """Tests for run_calibration() MQTT command generation and validation."""

    def test_default_bed_leveling(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.run_calibration()
        assert result.success is True
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["command"] == "calibration"
        assert payload["print"]["option"] == 2

    def test_all_calibration(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.run_calibration(options=["all"])
        assert result.success is True
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["command"] == "calibration"
        assert payload["print"]["option"] == 7

    def test_vibration_only(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.run_calibration(options=["vibration"])
        assert result.success is True
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["command"] == "calibration"
        assert payload["print"]["option"] == 1

    def test_multiple_options(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.run_calibration(options=["bed_leveling", "vibration"])
        assert result.success is True
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["command"] == "calibration"
        assert payload["print"]["option"] == 3

    def test_invalid_option(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.run_calibration(options=["invalid"])
        assert result.success is False
        assert "Unknown calibration option" in result.message
        adapter_with_mqtt._mqtt_client.publish.assert_not_called()

    def test_success_message_includes_description(self, adapter_with_mqtt: BambuAdapter) -> None:
        result = adapter_with_mqtt.run_calibration(options=["vibration", "flow"])
        assert result.success is True
        assert "vibration" in result.message
        assert "flow" in result.message
        assert "calibration" in result.message


class TestDisableNozzleDetection:
    """Tests for _disable_nozzle_detection() and nozzle_clog_detect param in start_print."""

    def test_disable_sends_two_commands(self, adapter_with_mqtt: BambuAdapter) -> None:
        """_disable_nozzle_detection sends print_option + xcam_control_set."""
        adapter_with_mqtt._disable_nozzle_detection()
        assert adapter_with_mqtt._mqtt_client.publish.call_count == 2

        # First call: print_option with nozzle_blob_detect=False
        call0 = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args_list[0][0][1])
        assert call0["print"]["command"] == "print_option"
        assert call0["print"]["nozzle_blob_detect"] is False

        # Second call: xcam_control_set with clump_detector off
        call1 = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args_list[1][0][1])
        assert call1["xcam"]["command"] == "xcam_control_set"
        assert call1["xcam"]["module_name"] == "clump_detector"
        assert call1["xcam"]["control"] is False
        assert call1["xcam"]["print_halt"] is False

    def test_start_print_with_nozzle_clog_detect_false(
        self, adapter_with_mqtt: BambuAdapter, tmp_path: Path,
    ) -> None:
        """start_print(nozzle_clog_detect=False) disables detection before sending print."""
        three_mf = tmp_path / "test.gcode.3mf"
        with zipfile.ZipFile(three_mf, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", "; HEADER_BLOCK_START\n; HEADER_BLOCK_END\nG28\n")

        # Simulate print_active state so we skip _wait_for_print_start
        with adapter_with_mqtt._state_lock:
            adapter_with_mqtt._last_status["gcode_state"] = "RUNNING"

        adapter_with_mqtt.start_print(
            "test.gcode.3mf",
            nozzle_clog_detect=False,
            local_file_path=str(three_mf),
        )

        # Should have 3 publishes: print_option + xcam_control_set + project_file
        assert adapter_with_mqtt._mqtt_client.publish.call_count == 3

        call0 = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args_list[0][0][1])
        assert call0["print"]["command"] == "print_option"

        call1 = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args_list[1][0][1])
        assert call1["xcam"]["command"] == "xcam_control_set"

        call2 = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args_list[2][0][1])
        assert call2["print"]["command"] == "project_file"

    def test_start_print_default_does_not_disable(
        self, adapter_with_mqtt: BambuAdapter, tmp_path: Path,
    ) -> None:
        """By default (nozzle_clog_detect=True), no disable commands are sent."""
        three_mf = tmp_path / "test.gcode.3mf"
        with zipfile.ZipFile(three_mf, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", "; HEADER_BLOCK_START\n; HEADER_BLOCK_END\nG28\n")

        with adapter_with_mqtt._state_lock:
            adapter_with_mqtt._last_status["gcode_state"] = "RUNNING"

        adapter_with_mqtt.start_print(
            "test.gcode.3mf",
            local_file_path=str(three_mf),
        )

        # Only 1 publish: the project_file command
        assert adapter_with_mqtt._mqtt_client.publish.call_count == 1
        call0 = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args_list[0][0][1])
        assert call0["print"]["command"] == "project_file"


# ---------------------------------------------------------------------------
# MQTT single-client error messaging
# ---------------------------------------------------------------------------


class TestMqttSingleClientErrorMessaging:
    """Tests that MQTT/FTPS connection-rejected errors surface a clear
    single-client message instead of a generic connection failure.

    The message names Kiln's own servers on this machine first, then other
    Bambu software.
    """

    def test_connection_reset_shows_single_client_message(self) -> None:
        adapter = _adapter()
        exc = ConnectionResetError(54, "Connection reset by peer")
        with mock.patch("paho.mqtt.client.Client") as mock_mqtt_cls:
            mock_client = mock_mqtt_cls.return_value
            mock_client.connect_async.side_effect = exc
            with pytest.raises(PrinterError, match="only a few LAN clients"):
                adapter._ensure_mqtt()

    def test_ssl_error_shows_single_client_message(self) -> None:
        adapter = _adapter()
        exc = ssl.SSLError("TLS handshake timed out")
        with mock.patch("paho.mqtt.client.Client") as mock_mqtt_cls:
            mock_client = mock_mqtt_cls.return_value
            mock_client.connect_async.side_effect = exc
            with pytest.raises(PrinterError, match="only a few LAN clients"):
                adapter._ensure_mqtt()

    def test_generic_error_preserves_original_message(self) -> None:
        adapter = _adapter()
        exc = OSError("Network is unreachable")
        with mock.patch("paho.mqtt.client.Client") as mock_mqtt_cls:
            mock_client = mock_mqtt_cls.return_value
            mock_client.connect_async.side_effect = exc
            with pytest.raises(PrinterError, match="Network is unreachable"):
                adapter._ensure_mqtt()

    def test_ftps_connection_reset_shows_single_client_message(self) -> None:
        adapter = _adapter()
        exc = ConnectionResetError(54, "Connection reset by peer")
        with mock.patch(
            "kiln.printers.bambu._ImplicitFTP_TLS",
        ) as mock_ftp_cls:
            mock_ftp_cls.return_value.connect.side_effect = exc
            with pytest.raises(PrinterError, match="only a few LAN clients"):
                adapter._ftp_connect()

    def test_ftps_generic_error_preserves_original_message(self) -> None:
        adapter = _adapter()
        exc = OSError("Connection refused")
        with mock.patch(
            "kiln.printers.bambu._ImplicitFTP_TLS",
        ) as mock_ftp_cls:
            mock_ftp_cls.return_value.connect.side_effect = exc
            with pytest.raises(PrinterError, match="refused"):
                adapter._ftp_connect()


# ---------------------------------------------------------------------------
# Printer model self-report (get_printer_info)
# ---------------------------------------------------------------------------


class TestGetPrinterInfo:
    """Model self-report for telemetry — MQTT product_name first, then
    the verified serial-prefix table.  Telemetry/display only: the
    probe must never touch ``_printer_model`` (config-declared, drives
    AMS interpretation and safety keying)."""

    def test_product_name_from_mqtt_get_version_payload(self) -> None:
        """A get_version reply carrying product_name is parsed and
        corroborates the serial prefix (both say P1S here)."""
        adapter = _adapter()  # serial 01P… → p1s
        msg = mock.MagicMock()
        msg.payload = json.dumps({
            "info": {
                "command": "get_version",
                "module": [
                    {"name": "ota", "hw_ver": "OTA",
                     "product_name": "Bambu Lab P1S", "sw_ver": "01.08.00.00"},
                    {"name": "esp32", "hw_ver": "AP04", "product_name": ""},
                ],
            }
        }).encode()
        adapter._on_message(mock.MagicMock(), None, msg)

        assert adapter._mqtt_reported_family() == ("p1s", "Bambu Lab P1S")
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_p1s"

    def test_accessory_product_name_not_reported_as_printer(self) -> None:
        """An AMS module's product_name must never masquerade as the
        printer model; with no printer module reporting one, resolution
        falls to the serial prefix (01P → P1S)."""
        adapter = _adapter()
        adapter._fw_modules = [
            {"name": "ams/0", "product_name": "Bambu Lab AMS 2 Pro"},
        ]
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_p1s"
        assert info.source == "serial_prefix"

    def test_accessory_before_printer_module_still_resolves_printer(self) -> None:
        adapter = _adapter(serial="03000A000000001")  # 030 → a1_mini
        adapter._fw_modules = [
            {"name": "ams/0", "product_name": "Bambu Lab AMS 2 Pro"},
            {"name": "ota", "product_name": "Bambu Lab A1 mini"},
        ]
        assert adapter._mqtt_reported_family()[0] == "a1_mini"
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_a1_mini"

    def test_serial_prefix_fallback_when_no_modules_cached(self) -> None:
        """With no product_name reported, the serial-prefix table answers
        instead (00M → X1C)."""
        adapter = _adapter(serial="00M09A312345678")
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_x1c"
        assert info.raw_model == "00M"
        assert info.source == "serial_prefix"

    def test_lowercase_serial_still_matches_prefix(self) -> None:
        adapter = _adapter(serial="00m09a312345678")
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_x1c"

    def test_unknown_serial_prefix_reports_nothing(self) -> None:
        """Unknown hardware stays at family grain — no guessing."""
        adapter = _adapter(serial="ZZZ00A000000001")
        assert adapter.get_printer_info() is None

    def test_probe_never_writes_config_declared_model(self) -> None:
        """SAFETY BOUNDARY: the probe result must not leak into
        ``_printer_model`` — config.yaml owns behavior; the probe is
        telemetry only."""
        adapter = _adapter(serial="03000A000000001", printer_model="bambu_p1s")
        adapter._fw_modules = [
            {"name": "ota", "product_name": "Bambu Lab A1 mini"},
        ]
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_a1_mini"  # probe reports what it saw
        assert adapter._printer_model == "bambu_p1s"  # config untouched

    @pytest.mark.parametrize(
        ("serial", "expected"),
        [
            ("20P00A000000001", "bambu_x2d"),
            ("31B00A000000001", "bambu_h2c"),
            ("09400A000000001", "bambu_h2d"),
            ("23900A000000001", "bambu_h2d_pro"),
        ],
    )
    def test_new_model_serial_prefixes(self, serial: str, expected: str) -> None:
        """X2D / H2 family prefixes, verified against Bambu's own
        find-sn wiki page."""
        adapter = _adapter(serial=serial)
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == expected

    def test_new_model_product_name(self) -> None:
        adapter = _adapter(serial="23900A000000001")  # 239 → h2d_pro
        adapter._fw_modules = [{"name": "ota", "product_name": "Bambu Lab H2D Pro"}]
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_h2d_pro"

    # -- regression guards against misidentifying an A1 ----------------

    def test_adams_a1_serial_resolves_a1(self) -> None:
        """Serial 039... is A1 per Bambu's find-sn wiki page."""
        adapter = _adapter(serial="03900D5C2513213")
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_a1"

    def test_ams_lite_accessory_cannot_rename_an_a1(self) -> None:
        """Only a printer module's product_name names the printer; an
        accessory's never does."""
        adapter = _adapter(serial="03900D5C2513213")
        adapter._fw_modules = [
            {"name": "ams_f1/0", "product_name": "Bambu Lab P1S"},
            {"name": "ota", "product_name": "Bambu Lab A1"},
        ]
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_a1"

    def test_disagreeing_channels_report_nothing(self) -> None:
        """Serial says A1, firmware says X1C — when the sources disagree, no
        printer model is named."""
        adapter = _adapter(serial="03900D5C2513213")
        adapter._fw_modules = [
            {"name": "ota", "product_name": "Bambu Lab X1 Carbon"},
        ]
        assert adapter.get_printer_info() is None

    def test_mqtt_fills_in_when_serial_prefix_unknown(self) -> None:
        """A model too new for the prefix table still resolves from the
        firmware's own product_name."""
        adapter = _adapter(serial="ZZZ00A000000001")
        adapter._fw_modules = [
            {"name": "ota", "product_name": "Bambu Lab H2D Pro"},
        ]
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_h2d_pro"
        assert info.source == "mqtt"

    def test_agreeing_channels_report_the_agreed_model(self) -> None:
        adapter = _adapter(serial="01P00A000000001")
        adapter._fw_modules = [{"name": "ota", "product_name": "Bambu Lab P1S"}]
        info = adapter.get_printer_info()
        assert info is not None
        assert info.model == "bambu_p1s"


# ---------------------------------------------------------------------------
# Job URL form — per-model
# ---------------------------------------------------------------------------


class TestBuildPrintUrl:
    """The MQTT job URL is not the same string on every Bambu model.

    The job URL form is chosen per model, and these tests pin each model's
    form; the forms must never converge.
    """

    def test_default_is_the_filesystem_form(self) -> None:
        """An undeclared printer gets the filesystem form."""
        assert _adapter()._build_print_url("a.3mf") == "file:///sdcard/model/a.3mf"

    @pytest.mark.parametrize("declared", ["bambu_p2s", "p2s", "BAMBU_P2S", " bambu_p2s "])
    def test_p2s_gets_the_ftp_form(self, declared: str) -> None:
        """Declared P2S wins, and the declaration is normalized."""
        adapter = _adapter(printer_model=declared)
        assert adapter._build_print_url("a.3mf") == "ftp://cache/a.3mf"

    @pytest.mark.parametrize(
        "declared",
        ["bambu_a1", "bambu_a1_mini", "bambu_x1c", "bambu_p1s", "bambu_p1p"],
    )
    def test_other_models_never_get_ftp(self, declared: str) -> None:
        """Every other model keeps the filesystem start URL."""
        url = _adapter(printer_model=declared)._build_print_url("a.3mf")
        assert url == "file:///sdcard/model/a.3mf"
        assert not url.startswith("ftp://")

    def test_observed_cache_upload_implies_ftp_form(self) -> None:
        """Where the upload actually landed decides the URL form, for an
        unidentified printer with no declared model or SD-card serial."""
        adapter = _adapter(serial=UNPLACED_SERIAL)
        adapter._last_storage_path = "/cache"
        assert adapter._build_print_url("a.3mf") == "ftp://cache/a.3mf"

    @pytest.mark.parametrize(
        "declared",
        ["bambu_a1", "bambu_a1_mini", "bambu_x1c", "bambu_p1s", "bambu_p1p"],
    )
    def test_sd_card_models_in_cache_get_sdcard_cache_url(self, declared: str) -> None:
        """SD-card families whose upload landed in /cache use file:///sdcard/cache/."""
        adapter = _adapter(serial=UNPLACED_SERIAL, printer_model=declared)
        adapter._last_storage_path = "/cache"
        assert adapter._build_print_url("a.3mf") == "file:///sdcard/cache/a.3mf"

    def test_sd_card_serial_in_cache_gets_sdcard_cache_url(self) -> None:
        """An undeclared P1S identified by serial gets file:///sdcard/cache/ too."""
        adapter = _adapter(serial=SERIAL)
        adapter._last_storage_path = "/cache"
        assert adapter._build_print_url("a.3mf") == "file:///sdcard/cache/a.3mf"

    @pytest.mark.parametrize("observed", ["/sdcard", "/model"])
    def test_observed_non_cache_upload_keeps_filesystem_form(self, observed: str) -> None:
        adapter = _adapter()
        adapter._last_storage_path = observed
        assert adapter._build_print_url("a.3mf") == "file:///sdcard/model/a.3mf"

    def test_declared_model_outranks_observed_path(self) -> None:
        """A declaration is the owner's word; an observation is a fallback."""
        adapter = _adapter(printer_model="bambu_p2s")
        adapter._last_storage_path = "/sdcard"
        assert adapter._build_print_url("a.3mf") == "ftp://cache/a.3mf"

    def test_basename_is_carried_verbatim(self) -> None:
        name = "towel_stand_p2s_petg.gcode.3mf"
        assert _adapter(printer_model="bambu_p2s")._build_print_url(name) == f"ftp://cache/{name}"


# ---------------------------------------------------------------------------
# External-spool mapping — the wire shape when AMS feeding is off
# ---------------------------------------------------------------------------


class TestExternalSpoolMapping:
    """``ams_mapping`` defaults to [] with AMS off and [0] with AMS on, so a
    job never names a tray when AMS is not in use."""

    def _published(self, adapter: BambuAdapter) -> dict[str, Any]:
        return json.loads(adapter._mqtt_client.publish.call_args[0][1])["print"]

    def test_ams_on_still_gets_slot_zero(self, adapter_with_mqtt: BambuAdapter, tmp_path: Any) -> None:
        """With AMS on, a one-filament plate gets slot 0.

        Given a one-filament plate record, which is the start [0] is right
        for.  A plate Kiln cannot read at all is refused with AMS on rather
        than fed from one tray (see
        test_print_gate_judges_the_machine_it_starts).
        """
        plate = tmp_path / "model.3mf"
        with zipfile.ZipFile(plate, "w") as zf:
            zf.writestr("Metadata/plate_1.json", json.dumps({"filament_colors": ["#FFFFFF"], "filament_ids": [0]}))
        adapter_with_mqtt.start_print("model.3mf", use_ams=True, local_file_path=str(plate))
        payload = self._published(adapter_with_mqtt)
        assert payload["use_ams"] is True
        assert payload["ams_mapping"] == [0]

    def test_explicit_empty_mapping_is_preserved(self, adapter_with_mqtt: BambuAdapter) -> None:
        """An explicitly passed [] must not be rewritten.

        Callers already send one — kiln_pro's material routing normalizes
        with ``list(mapping or [])`` — so the default branch must leave a
        deliberate empty list alone rather than treating it as absent.
        """
        adapter_with_mqtt.start_print("model.3mf", ams_mapping=[])
        assert self._published(adapter_with_mqtt)["ams_mapping"] == []

    def test_explicit_mapping_survives_ams_off(self, adapter_with_mqtt: BambuAdapter) -> None:
        """A caller forcing a slot with AMS off keeps their mapping."""
        adapter_with_mqtt.start_print("model.3mf", use_ams=False, ams_mapping=[2])
        payload = self._published(adapter_with_mqtt)
        assert payload["use_ams"] is False
        assert payload["ams_mapping"] == [2]

    def test_no_magic_tray_numbers_reach_the_mapping(self, adapter_with_mqtt: BambuAdapter) -> None:
        """254/255 are tray identifiers and belong in other fields.

        255 is the virtual external tray in ``ams_mapping2`` and in the
        ``tray_now`` status field.  Neither is a slot index, so neither may
        appear here by default.
        """
        adapter_with_mqtt.start_print("model.3mf")
        assert self._published(adapter_with_mqtt)["ams_mapping"] == []
        assert 254 not in self._published(adapter_with_mqtt)["ams_mapping"]
        assert 255 not in self._published(adapter_with_mqtt)["ams_mapping"]


# ---------------------------------------------------------------------------
# Storage path probe — /cache, and the two readers that must agree with it
# ---------------------------------------------------------------------------


class TestCacheStoragePath:
    """End-to-end assertions that the storage probe itself selects
    ``cache/`` where it applies, rather than tests that set
    ``_last_storage_path`` by hand."""

    @staticmethod
    def _ftp_accepting(*allowed: str) -> mock.MagicMock:
        """A fake FTP whose ``cwd`` succeeds only for ``allowed`` paths."""
        import ftplib as _ftplib

        ftp = mock.MagicMock()

        def _cwd(path: str) -> None:
            if path not in allowed:
                raise _ftplib.error_perm("550 No such directory")

        ftp.cwd = mock.MagicMock(side_effect=_cwd)
        return ftp

    def test_probe_finds_cache_when_only_cache_exists(self) -> None:
        adapter = _adapter(printer_model="bambu_p2s")
        assert adapter._detect_storage_path(self._ftp_accepting("/cache")) == "/cache"

    def test_declared_p2s_prefers_cache_over_model(self) -> None:
        """Both exist — the declared model decides, not probe order."""
        adapter = _adapter(printer_model="bambu_p2s")
        ftp = self._ftp_accepting("/cache", "/model", "/sdcard")
        assert adapter._detect_storage_path(ftp) == "/cache"

    def test_undeclared_printer_ordering_is_unchanged(self) -> None:
        """/model still wins when the printer is undeclared."""
        adapter = _adapter()
        ftp = self._ftp_accepting("/cache", "/model", "/sdcard")
        assert adapter._detect_storage_path(ftp) == "/model"

    def test_undeclared_printer_still_resolves_sdcard(self) -> None:
        adapter = _adapter()
        assert adapter._detect_storage_path(self._ftp_accepting("/sdcard")) == "/sdcard"

    def test_total_failure_warns_rather_than_looking_like_sdcard(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """"Found nothing" must be distinguishable from "found /sdcard"."""
        adapter = _adapter()
        with caplog.at_level("WARNING"):
            assert adapter._detect_storage_path(self._ftp_accepting()) == "/sdcard"
        assert "No Bambu storage directory answered CWD" in caplog.text

    def test_cache_upload_reaches_the_3mf_job_url(self) -> None:
        """The whole point: probe → cached path → ftp:// URL, end to end."""
        adapter = _adapter(printer_model="bambu_p2s")
        adapter._last_storage_path = adapter._detect_storage_path(
            self._ftp_accepting("/cache")
        )
        assert adapter._last_storage_path == "/cache"
        assert adapter._build_print_url("a.3mf") == "ftp://cache/a.3mf"

    def test_cache_upload_reaches_the_raw_gcode_path(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """The reader nobody enumerated.

        Making /cache reachable for the first time would otherwise upload a
        .gcode to cache/ and then tell the firmware to print
        /sdcard/model/<name> — breaking the raw-G-code flow on the very
        machine this change exists to fix.
        """
        adapter_with_mqtt._last_storage_path = "/cache"
        adapter_with_mqtt.start_print("test.gcode")
        payload = json.loads(adapter_with_mqtt._mqtt_client.publish.call_args[0][1])
        assert payload["print"]["param"] == "/cache/test.gcode"


# ---------------------------------------------------------------------------
# Telemetry vintage — a cached state says how old it is
# ---------------------------------------------------------------------------


def _push(adapter: BambuAdapter, **fields: Any) -> None:
    """Feed *fields* to the adapter as a real push_status MQTT message.

    Goes through ``_on_message`` rather than assigning ``_last_status``, so
    the merge, the stale-timestamp guard and the vintage stamp are all
    exercised the way the printer exercises them.
    """
    msg = mock.MagicMock()
    msg.payload = json.dumps({"print": {"command": "push_status", **fields}}).encode()
    adapter._on_message(adapter._mqtt_client, None, msg)


class TestTelemetryVintage:
    """The reported state carries the age of the push that produced it.

    The incident: a P2S sat PAUSED at layer 0 with an error and a cooling
    nozzle while Kiln reported the print as running — read out of an MQTT
    cache that had stopped advancing.

    The age is not a footnote under a state word that still sounds current:
    past the freshness budget the state reads STALE and the run state moves
    to ``last_known_state``.  The safety property that motivated the
    footnote shape is unchanged and asserted
    below — ``is_occupied`` and ``effective_state`` read the run state
    through the staleness, so a stale PRINTING still blocks a second print.
    """

    def test_fresh_push_reports_a_small_age(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        _push(adapter_with_mqtt, gcode_state="RUNNING", nozzle_temper=210)

        state = adapter_with_mqtt.get_state()

        assert state.state is PrinterStatus.PRINTING
        assert state.state_age_seconds is not None
        assert state.state_age_seconds < 5.0
        assert state.staleness_note() is None

    def test_frozen_cache_is_reported_as_stale_not_as_current(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """The incident, as a unit test.

        The headline is the age; the run state is kept underneath, because
        demoting it outright would let a second concurrent print start.
        """
        _push(adapter_with_mqtt, gcode_state="RUNNING", nozzle_temper=210)
        # Five minutes with nothing arriving: a dropped socket, a QoS-0 push
        # that was never retransmitted, or a discarded timestamp.
        adapter_with_mqtt._gcode_state_time -= 300.0
        adapter_with_mqtt._last_state_time -= 300.0

        state = adapter_with_mqtt.get_state()

        assert state.state is PrinterStatus.STALE
        assert state.last_known_state is PrinterStatus.PRINTING
        assert state.effective_state is PrinterStatus.PRINTING
        # The property every concurrency gate now reads, unchanged.
        assert state.is_occupied is True
        assert state.state_age_seconds is not None
        assert 295.0 < state.state_age_seconds < 320.0
        assert state.is_stale() is True
        note = state.staleness_note()
        assert note is not None
        # Tied to the age actually reported, not to a literal: the read
        # itself takes measurable time now that an expired cache is
        # re-asked before being called stale.
        assert f"{silence_in_words(state.state_age_seconds)} old" in note
        assert "printing" in note
        # And it rides the serialized form every reporting surface reads.
        assert state.to_dict()["state_age_seconds"] == state.state_age_seconds

    def test_partial_push_does_not_refresh_a_stale_state(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """The cache is a MERGE, so the dict's age is not the state's age.

        A temperature-only push says nothing about what the printer is doing.
        Letting it reset the clock would print a small, confident freshness
        number beside a state minutes old — a new wrong answer, not a fix.

        The temperature that frame carried lands in the CACHE and stays out
        of the READING: a reading past its budget carries no temperatures at
        all (``PrinterState.__post_init__``), because the one thing a
        temperature beside a stale state can do is be believed.  A session
        that delivers frames but answers no ``pushall`` is the half-open
        case; it is resolved by the ask-and-reconnect path, not by showing
        the number.
        """
        _push(adapter_with_mqtt, gcode_state="RUNNING", nozzle_temper=210)
        adapter_with_mqtt._gcode_state_time -= 300.0
        adapter_with_mqtt._last_state_time -= 300.0

        _push(adapter_with_mqtt, nozzle_temper=35, bed_temper=22)

        state = adapter_with_mqtt.get_state()
        # Unchanged by the merge — and reported as the expired reading it is.
        assert state.effective_state is PrinterStatus.PRINTING
        assert state.state is PrinterStatus.STALE
        assert adapter_with_mqtt._last_status["nozzle_temper"] == 35  # the merge landed it
        assert state.tool_temp_actual is None  # the reading does not vouch for it
        assert state.temperature_note is not None
        assert state.state_age_seconds is not None
        assert state.state_age_seconds > 295.0
        assert state.is_stale() is True

    def test_never_populated_cache_claims_no_age(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """No measurement is reported as None, never as an age since boot."""
        adapter_with_mqtt._last_status = {"gcode_state": "running"}

        state = adapter_with_mqtt.get_state()

        assert state.state_age_seconds is None
        assert state.is_stale() is False
        assert state.staleness_note() is None
        assert "state_age_seconds" not in state.to_dict()

    def test_cooldown_branch_reports_the_state_vintage(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """The serve/refuse decision and the reported age are different clocks.

        A cache still receiving temperature pushes is a live connection, so it
        is still served during a backoff cooldown; the age handed to the caller
        is the gcode_state's own, which can be much older.
        """
        _push(adapter_with_mqtt, gcode_state="RUNNING")
        adapter_with_mqtt._gcode_state_time -= 300.0
        _push(adapter_with_mqtt, nozzle_temper=210)  # refreshes the dict only
        adapter_with_mqtt._backoff.record_failure()

        assert adapter_with_mqtt._backoff.in_cooldown()
        state = adapter_with_mqtt.get_state()

        assert state.effective_state is PrinterStatus.PRINTING
        assert state.state is PrinterStatus.STALE
        assert state.state_age_seconds is not None
        assert state.state_age_seconds > 295.0

    def test_reconnect_leaves_the_cache_and_the_age_keeps_running(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """Characterises mechanism one: a drop does not clear the snapshot.

        ``_on_disconnect`` clears only the connection flags, and the pushall
        that ``_on_connect`` fires is awaited by nobody — so the first read
        after any drop answers from the pre-drop snapshot.  That is not fixed
        here (it needs a wire trace to settle); it is made visible.
        """
        _push(adapter_with_mqtt, gcode_state="RUNNING")
        adapter_with_mqtt._gcode_state_time -= 300.0
        adapter_with_mqtt._last_state_time -= 300.0

        adapter_with_mqtt._on_disconnect(adapter_with_mqtt._mqtt_client, None)
        assert adapter_with_mqtt._last_status.get("gcode_state") == "RUNNING"

        # Reconnected, as _on_connect leaves things: flags back up, a pushall
        # in flight that nothing waits for, and the old snapshot still cached.
        adapter_with_mqtt._mqtt_connected.set()
        adapter_with_mqtt._connected = True

        state = adapter_with_mqtt.get_state()
        assert state.effective_state is PrinterStatus.PRINTING
        assert state.state is PrinterStatus.STALE
        assert state.is_stale() is True

    def test_timestamp_guard_freeze_becomes_visible_as_age(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """Characterises mechanism two: one high msg_timestamp poisons the cache.

        The guard discards every later push with no floor and no reset, at
        DEBUG level with no counter — so the cache can freeze for the life of
        the process.  Also not fixed here; the age is what makes it sayable.
        """
        _push(adapter_with_mqtt, gcode_state="RUNNING", msg_timestamp=10**12)
        adapter_with_mqtt._gcode_state_time -= 300.0
        adapter_with_mqtt._last_state_time -= 300.0
        frozen_at = adapter_with_mqtt._gcode_state_time

        _push(adapter_with_mqtt, gcode_state="PAUSE", print_error=134184978,
              msg_timestamp=1000)

        # Discarded outright: the pause never entered the cache.
        assert adapter_with_mqtt._last_status.get("gcode_state") == "RUNNING"
        assert adapter_with_mqtt._gcode_state_time == frozen_at
        state = adapter_with_mqtt.get_state()
        assert state.effective_state is PrinterStatus.PRINTING
        assert state.state is PrinterStatus.STALE
        assert state.is_stale() is True

    def test_a_landed_pause_is_reported_fresh_and_with_its_error(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """Nothing here suppresses a pause that does arrive.

        "PAUSE" maps to a PAUSED verdict and carries print_error, and once
        the push lands the age is small.
        """
        _push(adapter_with_mqtt, gcode_state="RUNNING")
        adapter_with_mqtt._gcode_state_time -= 300.0
        adapter_with_mqtt._last_state_time -= 300.0

        _push(adapter_with_mqtt, gcode_state="PAUSE", print_error=134184978,
              nozzle_temper=180)

        state = adapter_with_mqtt.get_state()
        # The pause is reported -- under the fault that caused it.  A code
        # nobody has cleared takes the headline (PrinterState.__post_init__)
        # and the run state moves down one, exactly as a stale reading's
        # does; the pause is not lost, it is answered by effective_state.
        assert state.state is PrinterStatus.ERROR
        assert state.effective_state is PrinterStatus.PAUSED
        assert state.print_error == 134184978
        assert state.state_age_seconds is not None
        assert state.state_age_seconds < 5.0
        assert state.staleness_note() is None


# ---------------------------------------------------------------------------
# Push-status deltas merge INTO the cache; they never replace a section
# ---------------------------------------------------------------------------

_FULL_AMS_REPORT: dict[str, Any] = {
    "ams_exist_bits": "1",
    "tray_exist_bits": "f",
    "tray_now": "255",
    "tray_tar": "255",
    "version": 6,
    "ams": [
        {
            "id": "0",
            "humidity": "5",
            "tray": [
                {"id": "0", "tray_type": "PLA", "tray_color": "FFFFFFFF"},
                {"id": "1", "tray_type": "PLA", "tray_color": "000000FF"},
                {"id": "2", "tray_type": "PLA", "tray_color": "0000FFFF"},
                {"id": "3", "tray_type": "PLA", "tray_color": "FF0000FF"},
            ],
        }
    ],
}


class TestPushStatusDeltaMerge:
    """A partial push updates only the fields it carries.

    The A1 pushes deltas: right after a filament load, the push carrying
    ``tray_now`` arrives as ``{"ams": {"tray_now": "3", "version": 7}}``,
    and a shallow ``dict.update`` would replace the merged ``ams`` section
    with it, so ``ams_status`` answers ``ams_exist_bits "0", units [],
    tray_now "3"`` -- a report that contradicts itself (a tray feeding the
    nozzle on a unit that does not exist) -- and keeps answering it on the
    next read.
    """

    def test_a_tray_now_only_delta_keeps_the_ams_units(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        _push(adapter_with_mqtt, gcode_state="IDLE", ams=json.loads(json.dumps(_FULL_AMS_REPORT)))
        _push(adapter_with_mqtt, ams={"tray_now": "3", "version": 7})

        cached = adapter_with_mqtt._last_status["ams"]
        assert cached["tray_now"] == "3"
        assert cached["version"] == 7
        assert cached["ams_exist_bits"] == "1"
        assert cached["tray_exist_bits"] == "f"
        assert len(cached["ams"]) == 1
        assert len(cached["ams"][0]["tray"]) == 4

    def test_the_reading_door_agrees_after_the_delta(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        adapter_with_mqtt._fw_modules_requested = True
        _push(adapter_with_mqtt, gcode_state="IDLE", ams=json.loads(json.dumps(_FULL_AMS_REPORT)))
        _push(adapter_with_mqtt, ams={"tray_now": "3", "version": 7})

        report = adapter_with_mqtt.get_ams_status()
        assert report["tray_now"] == "3"
        assert report["ams_exist_bits"] == "1"
        assert [int(t["slot"]) for t in report["units"][0]["trays"]] == [0, 1, 2, 3]

    def test_a_delta_that_removes_the_unit_is_honored(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """Merging is not hoarding: a push that SAYS the unit is gone wins."""
        _push(adapter_with_mqtt, gcode_state="IDLE", ams=json.loads(json.dumps(_FULL_AMS_REPORT)))
        _push(adapter_with_mqtt, ams={"ams_exist_bits": "0", "tray_exist_bits": "0", "ams": [], "version": 8})

        cached = adapter_with_mqtt._last_status["ams"]
        assert cached["ams_exist_bits"] == "0"
        assert cached["ams"] == []
        assert cached["tray_now"] == "255"  # not carried, so kept

    def test_the_run_state_survives_a_delta_that_lacks_it(
        self, adapter_with_mqtt: BambuAdapter
    ) -> None:
        """Same code path, checked the same way: ``gcode_state`` is a
        top-level scalar, so a temperature-only delta leaves it alone."""
        _push(adapter_with_mqtt, gcode_state="RUNNING", nozzle_temper=200)
        _push(adapter_with_mqtt, nozzle_temper=205)

        assert adapter_with_mqtt._last_status["gcode_state"] == "RUNNING"
        assert adapter_with_mqtt._last_status["nozzle_temper"] == 205
        assert adapter_with_mqtt.get_state().state is PrinterStatus.PRINTING


# ---------------------------------------------------------------------------
# read_print_file: the printer's own copy, for the pre-print gate
# ---------------------------------------------------------------------------

class TestBambuAdapterReadPrintFile:
    """The gate reads a file back before starting it by name."""

    def _serve(self, mock_ftp_class: mock.MagicMock, payload: bytes) -> None:
        def _retr(cmd: str, callback: Any) -> str:
            callback(payload)
            return "226 Transfer complete"

        mock_ftp_class.retrbinary = mock.MagicMock(side_effect=_retr)

    def test_bare_name_is_read_from_the_detected_storage_dir(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        self._serve(mock_ftp_class, b"G28\n")
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            data = adapter_with_mqtt.read_print_file("disc.gcode.3mf")
        assert data == b"G28\n"
        cmd = mock_ftp_class.retrbinary.call_args.args[0]
        # the shared FTP mock refuses /model (550), so detection lands on /sdcard
        assert cmd == "RETR /sdcard/disc.gcode.3mf"
        mock_ftp_class.quit.assert_called_once()

    def test_full_path_is_read_as_given(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        self._serve(mock_ftp_class, b"x")
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            assert adapter_with_mqtt.read_print_file("/sdcard/a.3mf") == b"x"
        assert mock_ftp_class.retrbinary.call_args.args[0] == "RETR /sdcard/a.3mf"

    def test_read_failure_raises_printer_error(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        mock_ftp_class.retrbinary = mock.MagicMock(side_effect=Exception("550 no such file"))
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                pytest.raises(PrinterError, match="back from the printer"):
            adapter_with_mqtt.read_print_file("missing.3mf")
        mock_ftp_class.quit.assert_called_once()

    def test_oversized_file_is_refused_not_waved_through(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # None would read as "this backend cannot read back" and soft-pass --
        # the one door the read-back ruling closed.  Over the cap raises, so
        # the gate refuses with the override named.
        monkeypatch.setattr(BambuAdapter, "_READ_BACK_CAP_BYTES", 8)

        def _retr(cmd: str, callback: Any) -> str:
            for _ in range(4):
                callback(b"abcd")
            return "226"

        mock_ftp_class.retrbinary = mock.MagicMock(side_effect=_retr)
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                pytest.raises(PrinterError, match="read-back cap"):
            adapter_with_mqtt.read_print_file("huge.3mf")
        mock_ftp_class.quit.assert_called_once()


class TestBambuAdapterDeleteFileOnA1Storage:
    """A1-series files live under /model/; delete_file refused that path."""

    def test_model_dir_is_deletable(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            assert adapter_with_mqtt.delete_file("/model/old.gcode.3mf") is True
        mock_ftp_class.delete.assert_called_once_with("/model/old.gcode.3mf")

    def test_bare_name_resolves_to_the_detected_storage_dir(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class):
            assert adapter_with_mqtt.delete_file("old.gcode.3mf") is True
        mock_ftp_class.delete.assert_called_once_with("/sdcard/old.gcode.3mf")

    def test_paths_outside_printer_storage_are_refused(
        self, adapter_with_mqtt: BambuAdapter, mock_ftp_class: mock.MagicMock,
    ) -> None:
        with mock.patch("kiln.printers.bambu._ImplicitFTP_TLS", return_value=mock_ftp_class), \
                pytest.raises(PrinterError, match="printer storage"):
            adapter_with_mqtt.delete_file("/etc/passwd")
        mock_ftp_class.delete.assert_not_called()
