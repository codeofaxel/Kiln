"""Tests for the Moonraker / Klipper printer adapter.

Every public method of :class:`MoonrakerAdapter` is exercised with mocked
HTTP responses so the test suite runs without a real Moonraker instance.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest import mock

import pytest
import requests
from requests.exceptions import ConnectionError as ReqConnectionError
from requests.exceptions import Timeout

from kiln.printers.base import (
    JobProgress,
    PrinterCapabilities,
    PrinterError,
    PrinterFile,
    PrinterStatus,
    PrintResult,
    UploadResult,
)
from kiln.printers.moonraker import (
    MoonrakerAdapter,
    MoonrakerWebSocketMonitor,
    _map_moonraker_state,
    _merge_status_into,
    _safe_get,
)


def _unmarked(script: str | None) -> str | None:
    """*script* as written, without the comment that names each send."""
    return re.sub(r"\n; kiln [0-9a-f]{8}$", "", script) if isinstance(script, str) else script

# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------

HOST = "http://klipper.local:7125"


def _adapter(**kwargs: Any) -> MoonrakerAdapter:
    """Create a :class:`MoonrakerAdapter` with sensible test defaults."""
    defaults: dict[str, Any] = {
        "host": HOST,
        "timeout": 5,
        "retries": 1,
    }
    defaults.update(kwargs)
    return MoonrakerAdapter(**defaults)


def _mock_response(
    status_code: int = 200,
    json_data: dict[str, Any] | None = None,
    text: str = "",
    ok: bool | None = None,
) -> mock.MagicMock:
    """Build a fake :class:`requests.Response`."""
    resp = mock.MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.ok = ok if ok is not None else (200 <= status_code < 300)
    resp.text = text or json.dumps(json_data or {})
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("No JSON")
    return resp


# ---------------------------------------------------------------------------
# Constructor tests
# ---------------------------------------------------------------------------

class TestMoonrakerAdapterInit:
    """Tests for adapter construction and identity properties."""

    def test_empty_host_raises(self) -> None:
        with pytest.raises(ValueError, match="host must not be empty"):
            MoonrakerAdapter(host="")

    def test_trailing_slash_stripped(self) -> None:
        adapter = _adapter(host="http://klipper.local:7125/")
        assert adapter._host == "http://klipper.local:7125"

    def test_name_property(self) -> None:
        adapter = _adapter()
        assert adapter.name == "moonraker"

    def test_capabilities(self) -> None:
        caps = _adapter().capabilities
        assert isinstance(caps, PrinterCapabilities)
        assert caps.can_upload is True
        assert caps.can_set_temp is True
        assert caps.can_send_gcode is True
        assert caps.can_pause is True
        assert ".gcode" in caps.supported_extensions

    def test_repr(self) -> None:
        adapter = _adapter()
        assert "MoonrakerAdapter" in repr(adapter)
        assert HOST in repr(adapter)

    def test_no_api_key_by_default(self) -> None:
        adapter = _adapter()
        assert "X-Api-Key" not in adapter._session.headers

    def test_api_key_set_when_provided(self) -> None:
        adapter = _adapter(api_key="my-secret-key")
        assert adapter._session.headers["X-Api-Key"] == "my-secret-key"

    def test_empty_string_api_key_treated_as_none(self) -> None:
        adapter = _adapter(api_key="")
        assert "X-Api-Key" not in adapter._session.headers

    def test_retries_at_least_one(self) -> None:
        adapter = _adapter(retries=0)
        assert adapter._retries == 1


# ---------------------------------------------------------------------------
# _safe_get helper
# ---------------------------------------------------------------------------

class TestSafeGet:

    def test_simple_nested(self) -> None:
        data = {"a": {"b": {"c": 42}}}
        assert _safe_get(data, "a", "b", "c") == 42

    def test_missing_key(self) -> None:
        data = {"a": {"b": 1}}
        assert _safe_get(data, "a", "x") is None

    def test_custom_default(self) -> None:
        assert _safe_get({}, "missing", default="fallback") == "fallback"

    def test_non_dict_intermediate(self) -> None:
        data = {"a": "not-a-dict"}
        assert _safe_get(data, "a", "b") is None

    def test_empty_keys(self) -> None:
        data = {"x": 1}
        assert _safe_get(data) == data


# ---------------------------------------------------------------------------
# _map_moonraker_state helper
# ---------------------------------------------------------------------------

class TestMapMoonrakerState:

    @pytest.mark.parametrize(
        "state_string, expected",
        [
            ("ready", PrinterStatus.IDLE),
            ("printing", PrinterStatus.PRINTING),
            ("paused", PrinterStatus.PAUSED),
            ("error", PrinterStatus.ERROR),
            ("shutdown", PrinterStatus.ERROR),
            ("startup", PrinterStatus.BUSY),
            ("standby", PrinterStatus.IDLE),
            ("complete", PrinterStatus.IDLE),
            ("cancelled", PrinterStatus.IDLE),
        ],
    )
    def test_basic_states(self, state_string: str, expected: PrinterStatus) -> None:
        assert _map_moonraker_state(state_string) == expected

    def test_unknown_state(self) -> None:
        assert _map_moonraker_state("garbage") == PrinterStatus.UNKNOWN

    def test_ready_with_printing_print_state(self) -> None:
        assert _map_moonraker_state("ready", "printing") == PrinterStatus.PRINTING

    def test_ready_with_paused_print_state(self) -> None:
        assert _map_moonraker_state("ready", "paused") == PrinterStatus.PAUSED

    def test_ready_with_standby_print_state(self) -> None:
        assert _map_moonraker_state("ready", "standby") == PrinterStatus.IDLE

    def test_ready_with_a_print_state_nobody_knows_is_not_idle(self) -> None:
        assert _map_moonraker_state("ready", "never-heard-of-this") == PrinterStatus.UNKNOWN

    def test_non_ready_ignores_print_state(self) -> None:
        # If klippy is not "ready", we don't check print_state.
        assert _map_moonraker_state("error", "printing") == PrinterStatus.ERROR


# ---------------------------------------------------------------------------
# HTTP layer tests
# ---------------------------------------------------------------------------

class TestHTTPLayer:
    """Tests for _request, _get_json, _post retry / error handling."""

    def test_successful_get(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})
        with mock.patch.object(adapter._session, "request", return_value=resp):
            result = adapter._get_json("/printer/info")
        assert result == {"result": "ok"}

    def test_non_retryable_http_error(self) -> None:
        adapter = _adapter()
        resp = _mock_response(status_code=404, text="Not Found", ok=False)
        with mock.patch.object(adapter._session, "request", return_value=resp):
            with pytest.raises(PrinterError, match="doesn't have what Kiln asked for") as caught:
                adapter._get_json("/printer/info")
        assert "HTTP 404" in caught.value.detail

    def test_retryable_http_error_exhausts_retries(self) -> None:
        adapter = _adapter(retries=2)
        resp = _mock_response(status_code=503, text="Unavailable", ok=False)
        with mock.patch.object(adapter._session, "request", return_value=resp):
            with mock.patch("kiln.printers.moonraker.time.sleep"):
                with pytest.raises(PrinterError, match="isn't answering right now") as caught:
                    adapter._get_json("/printer/info")
        assert "HTTP 503" in caught.value.detail

    def test_timeout_raises_printer_error(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter._session, "request", side_effect=Timeout("timed out")
        ), pytest.raises(PrinterError, match="took longer than"):
            adapter._get_json("/printer/info")

    def test_connection_error_raises_printer_error(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter._session, "request", side_effect=ReqConnectionError("refused")
        ), pytest.raises(PrinterError, match="couldn't reach Moonraker"):
            adapter._get_json("/printer/info")

    def test_invalid_json_raises_printer_error(self) -> None:
        adapter = _adapter()
        resp = _mock_response(status_code=200)
        resp.json.side_effect = ValueError("bad json")
        with mock.patch.object(adapter._session, "request", return_value=resp):
            with pytest.raises(PrinterError, match="reply Kiln couldn't read"):
                adapter._get_json("/printer/info")

    def test_post_delegates_to_request(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"ok": True})
        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            adapter._post("/printer/print/cancel")
        mock_req.assert_called_once()
        assert mock_req.call_args[0][0] == "POST"

    def test_retryable_succeeds_on_second_attempt(self) -> None:
        adapter = _adapter(retries=3)
        fail_resp = _mock_response(status_code=502, ok=False, text="Bad Gateway")
        ok_resp = _mock_response(json_data={"result": "ok"})
        with mock.patch.object(
            adapter._session, "request", side_effect=[fail_resp, ok_resp]
        ), mock.patch("kiln.printers.moonraker.time.sleep"):
            result = adapter._get_json("/printer/info")
        assert result == {"result": "ok"}

    def test_non_transient_request_exception_raises_immediately(self) -> None:
        adapter = _adapter(retries=3)
        with mock.patch.object(
            adapter._session,
            "request",
            side_effect=requests.exceptions.InvalidURL("bad url"),
        ), pytest.raises(PrinterError, match="couldn't reach Moonraker"):
            adapter._get_json("/printer/info")


# ---------------------------------------------------------------------------
# get_state tests
# ---------------------------------------------------------------------------

class TestGetState:

    def _printer_info_response(self, state: str = "ready") -> dict[str, Any]:
        return {"result": {"state": state, "state_message": ""}}

    def _objects_response(
        self,
        extruder_temp: float = 25.0,
        extruder_target: float = 0.0,
        bed_temp: float = 22.0,
        bed_target: float = 0.0,
        print_state: str = "standby",
    ) -> dict[str, Any]:
        return {
            "result": {
                "status": {
                    "extruder": {
                        "temperature": extruder_temp,
                        "target": extruder_target,
                    },
                    "heater_bed": {
                        "temperature": bed_temp,
                        "target": bed_target,
                    },
                    "print_stats": {
                        "state": print_state,
                        "filename": "",
                        "print_duration": 0,
                        "total_duration": 0,
                    },
                }
            }
        }

    def test_idle_state(self) -> None:
        adapter = _adapter()
        info_resp = _mock_response(json_data=self._printer_info_response("ready"))
        obj_resp = _mock_response(json_data=self._objects_response(print_state="standby"))

        with mock.patch.object(
            adapter._session, "request", side_effect=[info_resp, obj_resp]
        ):
            state = adapter.get_state()

        assert state.connected is True
        assert state.state == PrinterStatus.IDLE
        assert state.tool_temp_actual == 25.0
        assert state.tool_temp_target == 0.0
        assert state.bed_temp_actual == 22.0
        assert state.bed_temp_target == 0.0

    def _second_head_in_use(self) -> dict[str, Any]:
        objects = self._objects_response(extruder_temp=25.0, extruder_target=0.0, print_state="printing")
        objects["result"]["status"]["toolhead"] = {"extruder": "extruder1"}
        return objects

    def test_the_temperature_shown_is_the_head_in_use(self) -> None:
        adapter = _adapter()
        adapter._heads = ["extruder", "extruder1"]
        replies = [
            _mock_response(json_data=self._printer_info_response("ready")),
            _mock_response(json_data=self._second_head_in_use()),
            _mock_response(json_data={"result": {"status": {"extruder1": {"temperature": 231.0, "target": 235.0}}}}),
        ]
        with mock.patch.object(adapter._session, "request", side_effect=replies):
            state = adapter.get_state()
        assert (state.tool_temp_actual, state.tool_temp_target) == (231.0, 235.0)
        assert state.active_tool == 1

    def test_an_unread_head_in_use_has_no_temperature_rather_than_another_heads(self) -> None:
        adapter = _adapter()
        adapter._heads = ["extruder", "extruder1"]
        replies = [
            _mock_response(json_data=self._printer_info_response("ready")),
            _mock_response(json_data=self._second_head_in_use()),
            requests.ConnectionError("gone"),
        ]
        with mock.patch.object(adapter._session, "request", side_effect=replies):
            state = adapter.get_state()
        assert state.tool_temp_actual is None
        assert state.tool_temp_target is None
        assert state.active_tool == 1

    def test_printing_state(self) -> None:
        adapter = _adapter()
        info_resp = _mock_response(json_data=self._printer_info_response("ready"))
        obj_resp = _mock_response(
            json_data=self._objects_response(
                extruder_temp=205.0,
                extruder_target=210.0,
                bed_temp=60.0,
                bed_target=60.0,
                print_state="printing",
            )
        )

        with mock.patch.object(
            adapter._session, "request", side_effect=[info_resp, obj_resp]
        ):
            state = adapter.get_state()

        assert state.connected is True
        assert state.state == PrinterStatus.PRINTING
        assert state.tool_temp_actual == 205.0
        assert state.bed_temp_target == 60.0

    def test_paused_state(self) -> None:
        adapter = _adapter()
        info_resp = _mock_response(json_data=self._printer_info_response("ready"))
        obj_resp = _mock_response(json_data=self._objects_response(print_state="paused"))

        with mock.patch.object(
            adapter._session, "request", side_effect=[info_resp, obj_resp]
        ):
            state = adapter.get_state()

        assert state.state == PrinterStatus.PAUSED

    def test_connection_error_returns_offline(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter._session,
            "request",
            side_effect=ReqConnectionError("refused"),
        ):
            state = adapter.get_state()

        assert state.connected is False
        assert state.state == PrinterStatus.OFFLINE

    def test_timeout_returns_offline(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter._session,
            "request",
            side_effect=Timeout("timed out"),
        ):
            state = adapter.get_state()

        assert state.connected is False
        assert state.state == PrinterStatus.OFFLINE

    def test_klippy_not_ready_returns_early(self) -> None:
        adapter = _adapter()
        info_resp = _mock_response(json_data=self._printer_info_response("startup"))

        with mock.patch.object(
            adapter._session, "request", return_value=info_resp
        ) as mock_req:
            state = adapter.get_state()

        # The objects query is skipped: with Klipper not ready it would
        # only fail.  (Asserted by endpoint rather than by call count —
        # a first connect also fires the one-shot history import on its
        # own thread, which is a different endpoint entirely.)
        queried = [call.args[1] for call in mock_req.call_args_list]
        assert "/printer/objects/query" not in queried
        assert state.connected is True
        assert state.state == PrinterStatus.BUSY

    def test_shutdown_state(self) -> None:
        adapter = _adapter()
        answer = self._printer_info_response("shutdown")
        answer["result"]["state_message"] = "MCU 'mcu' shutdown: Timer too close\nOnce the underlying issue is corrected, use ..."
        info_resp = _mock_response(json_data=answer)

        with mock.patch.object(adapter._session, "request", side_effect=[info_resp]):
            state = adapter.get_state()

        assert state.connected is True
        assert state.state == PrinterStatus.ERROR
        assert "MCU 'mcu' shutdown: Timer too close" in state.fault_note and "Once the underlying" not in state.fault_note

    def test_error_state(self) -> None:
        adapter = _adapter()
        info_resp = _mock_response(json_data=self._printer_info_response("error"))

        with mock.patch.object(adapter._session, "request", side_effect=[info_resp]):
            state = adapter.get_state()

        assert state.connected is True
        assert state.state == PrinterStatus.ERROR

    def test_a_question_about_the_print_that_fails_is_no_reading(self) -> None:
        adapter = _adapter()
        info_resp = _mock_response(json_data=self._printer_info_response("ready"))
        obj_resp = _mock_response(status_code=500, text="Internal Error", ok=False)

        with (
            mock.patch.object(adapter._session, "request", side_effect=[info_resp, *[obj_resp] * 5]),
            pytest.raises(PrinterError),
        ):
            adapter.get_state()

    def test_non_connection_error_re_raises(self) -> None:
        adapter = _adapter()
        resp = _mock_response(status_code=401, text="Unauthorized", ok=False)
        with mock.patch.object(adapter._session, "request", return_value=resp):
            with pytest.raises(PrinterError, match="didn't accept the API key"):
                adapter.get_state()

    def test_non_string_klippy_state_handled(self) -> None:
        adapter = _adapter()
        info_resp = _mock_response(json_data={"result": {"state": 12345}})

        with mock.patch.object(adapter._session, "request", side_effect=[info_resp]):
            state = adapter.get_state()

        assert state.connected is True
        assert state.state == PrinterStatus.UNKNOWN


# ---------------------------------------------------------------------------
# get_job tests
# ---------------------------------------------------------------------------

class TestGetJob:

    def _job_response(
        self,
        filename: str = "test.gcode",
        progress: float = 0.5,
        print_duration: float = 600.0,
        total_duration: float = 620.0,
    ) -> dict[str, Any]:
        return {
            "result": {
                "status": {
                    "print_stats": {
                        "filename": filename,
                        "print_duration": print_duration,
                        "total_duration": total_duration,
                        "state": "printing",
                    },
                    "virtual_sdcard": {
                        "progress": progress,
                        "is_active": True,
                        "file_position": 1000,
                    },
                }
            }
        }

    def test_active_job(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data=self._job_response())

        with mock.patch.object(adapter._session, "request", return_value=resp):
            job = adapter.get_job()

        assert isinstance(job, JobProgress)
        assert job.file_name == "test.gcode"
        assert job.completion == 50.0
        assert job.print_time_seconds == 600
        # time_left = (600 / 0.5) - 600 = 600
        assert job.print_time_left_seconds == 600

    def test_no_active_job(self) -> None:
        adapter = _adapter()
        resp = _mock_response(
            json_data={
                "result": {
                    "status": {
                        "print_stats": {
                            "filename": "",
                            "print_duration": 0,
                            "total_duration": 0,
                            "state": "standby",
                        },
                        "virtual_sdcard": {
                            "progress": 0.0,
                            "is_active": False,
                        },
                    }
                }
            }
        )

        with mock.patch.object(adapter._session, "request", return_value=resp):
            job = adapter.get_job()

        assert job.file_name is None
        assert job.completion == 0.0

    def test_completed_job(self) -> None:
        adapter = _adapter()
        resp = _mock_response(
            json_data=self._job_response(progress=1.0, print_duration=3600.0)
        )

        with mock.patch.object(adapter._session, "request", return_value=resp):
            job = adapter.get_job()

        assert job.completion == 100.0
        assert job.print_time_seconds == 3600
        assert job.print_time_left_seconds == 0

    def test_progress_at_zero_no_time_left(self) -> None:
        adapter = _adapter()
        resp = _mock_response(
            json_data=self._job_response(progress=0.0, print_duration=0.0)
        )

        with mock.patch.object(adapter._session, "request", return_value=resp):
            job = adapter.get_job()

        assert job.completion == 0.0
        assert job.print_time_left_seconds is None

    def test_connection_error_raises(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter._session,
            "request",
            side_effect=ReqConnectionError("down"),
        ), pytest.raises(PrinterError):
            adapter.get_job()


# ---------------------------------------------------------------------------
# list_files tests
# ---------------------------------------------------------------------------

class TestListFiles:

    def _files_response(self) -> dict[str, Any]:
        return {
            "result": [
                {
                    "path": "test_print.gcode",
                    "modified": 1700000000.0,
                    "size": 12345,
                    "permissions": "rw",
                },
                {
                    "path": "subdir/nested.gcode",
                    "modified": 1700001000.0,
                    "size": 67890,
                    "permissions": "rw",
                },
            ]
        }

    def test_lists_files(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data=self._files_response())

        with mock.patch.object(adapter._session, "request", return_value=resp):
            files = adapter.list_files()

        assert len(files) == 2
        assert all(isinstance(f, PrinterFile) for f in files)

        assert files[0].name == "test_print.gcode"
        assert files[0].path == "test_print.gcode"
        assert files[0].size_bytes == 12345
        assert files[0].date == 1700000000

        assert files[1].name == "nested.gcode"
        assert files[1].path == "subdir/nested.gcode"

    def test_empty_file_list(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": []})

        with mock.patch.object(adapter._session, "request", return_value=resp):
            files = adapter.list_files()

        assert files == []

    def test_non_list_result_handled(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "not-a-list"})

        with mock.patch.object(adapter._session, "request", return_value=resp):
            files = adapter.list_files()

        assert files == []

    def test_non_dict_entries_skipped(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": ["not-a-dict", 123]})

        with mock.patch.object(adapter._session, "request", return_value=resp):
            files = adapter.list_files()

        assert files == []

    def test_file_without_modified_field(self) -> None:
        adapter = _adapter()
        resp = _mock_response(
            json_data={
                "result": [
                    {"path": "nodate.gcode", "size": 100},
                ]
            }
        )

        with mock.patch.object(adapter._session, "request", return_value=resp):
            files = adapter.list_files()

        assert len(files) == 1
        assert files[0].date is None

    def test_passes_root_gcodes_param(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": []})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            adapter.list_files()

        call_kwargs = mock_req.call_args
        assert call_kwargs.kwargs.get("params") == {"root": "gcodes"}


# ---------------------------------------------------------------------------
# upload_file tests
# ---------------------------------------------------------------------------

class TestUploadFile:

    def test_successful_upload(self, tmp_path: Any) -> None:
        gcode_file = tmp_path / "test.gcode"
        gcode_file.write_text("G28\nG1 X10 Y10 Z10\n")

        adapter = _adapter()
        resp = _mock_response(
            json_data={
                "result": {
                    "item": {"path": "test.gcode", "root": "gcodes"},
                    "action": "create_file",
                }
            }
        )

        with mock.patch.object(adapter._session, "request", return_value=resp):
            result = adapter.upload_file(str(gcode_file))

        assert isinstance(result, UploadResult)
        assert result.success is True
        assert result.file_name == "test.gcode"
        assert "Uploaded" in result.message

    def test_file_not_found_raises(self) -> None:
        adapter = _adapter()
        with pytest.raises(FileNotFoundError, match="Local file not found"):
            adapter.upload_file("/nonexistent/path/file.gcode")

    def test_permission_error_raises_printer_error(self, tmp_path: Any) -> None:
        gcode_file = tmp_path / "locked.gcode"
        gcode_file.write_text("G28\n")

        adapter = _adapter()
        with mock.patch("builtins.open", side_effect=PermissionError("no read")):
            with pytest.raises(PrinterError, match="Permission denied"):
                adapter.upload_file(str(gcode_file))

    def test_upload_with_no_json_response(self, tmp_path: Any) -> None:
        gcode_file = tmp_path / "test.gcode"
        gcode_file.write_text("G28\n")

        adapter = _adapter()
        resp = _mock_response(status_code=200)
        resp.json.side_effect = ValueError("no json")

        with mock.patch.object(adapter._session, "request", return_value=resp):
            result = adapter.upload_file(str(gcode_file))

        assert result.success is True
        assert result.file_name == "test.gcode"


# ---------------------------------------------------------------------------
# start_print tests
# ---------------------------------------------------------------------------

class TestStartPrint:
    """A start by name: the printer holds the file, so the print gate reads
    it back before the start is sent (the fake serves it as Moonraker does)."""

    @staticmethod
    def _printer_holding(name: str) -> tuple[MoonrakerAdapter, Any]:
        from tests.test_moonraker_hands_its_file_back import HOMED, FakeMoonraker

        adapter = _adapter()
        adapter.set_safety_profile("voron_2")
        fake = FakeMoonraker(api_key=None)
        fake.hold(name, HOMED)
        adapter._session.mount("http://", fake)
        return adapter, fake

    def test_start_print(self) -> None:
        adapter, fake = self._printer_holding("test.gcode")

        with mock.patch("kiln.heater_check_readings.note_print_started"), \
                mock.patch("kiln.print_evidence.note_start_firmware"):
            result = adapter.start_print("test.gcode")

        assert isinstance(result, PrintResult)
        assert result.success is True
        assert "test.gcode" in result.message

        # The filename went as the start's query param.  (A start also
        # reads the heater checks and asks the firmware version, each on a
        # thread of its own, stubbed here.)
        assert fake.started == ["test.gcode"]

    def test_a_refusal_inside_a_successful_reply_is_not_a_start(self) -> None:
        adapter, fake = self._printer_holding("busy.gcode")
        fake.start_refusal = (200, b'{"result": {"state": "error", "message": "Printer is not ready."}}')

        with mock.patch("kiln.heater_check_readings.note_print_started"), \
                mock.patch("kiln.print_evidence.note_start_firmware"):
            result = adapter.start_print("busy.gcode")

        assert result.success is False
        assert "did not start" in result.message and "Printer is not ready." in result.message

    def test_start_print_failure(self) -> None:
        adapter, fake = self._printer_holding("refused.gcode")
        fake.start_refusal = (400, b"No file")

        with pytest.raises(PrinterError, match="didn't complete the request") as caught:
            adapter.start_print("refused.gcode")
        assert "HTTP 400" in caught.value.detail


# ---------------------------------------------------------------------------
# cancel_print tests
# ---------------------------------------------------------------------------

class TestCancelPrint:

    def test_cancel_print(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": {}})

        with mock.patch.object(adapter._session, "request", return_value=resp):
            result = adapter.cancel_print()

        assert result.success is True
        assert "cancelled" in result.message.lower()

    def test_cancel_when_not_printing(self) -> None:
        adapter = _adapter()
        resp = _mock_response(status_code=400, text="Not printing", ok=False)

        with mock.patch.object(adapter._session, "request", return_value=resp), pytest.raises(PrinterError):
            adapter.cancel_print()


# ---------------------------------------------------------------------------
# emergency_stop tests
# ---------------------------------------------------------------------------


class TestEmergencyStop:

    def test_emergency_stop(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": {}})

        with mock.patch.object(adapter._session, "request", return_value=resp) as m:
            result = adapter.emergency_stop()

        assert result.success is True
        assert "emergency" in result.message.lower()
        call_args = m.call_args
        assert "/printer/emergency_stop" in call_args[1].get("url", call_args[0][1] if len(call_args[0]) > 1 else "")

    def test_emergency_stop_connection_error(self) -> None:
        adapter = _adapter()
        adapter._STOP_WAIT_S = 0.1  # type: ignore[misc]
        resp = _mock_response(status_code=500, text="Error", ok=False)

        with mock.patch.object(adapter._session, "request", return_value=resp), pytest.raises(PrinterError):
            adapter.emergency_stop()


    @staticmethod
    def _printer(
        monkeypatch: pytest.MonkeyPatch, *, socket_stops: bool, klippy_after: str
    ) -> tuple[MoonrakerAdapter, list[str]]:
        """A printer whose web stop is missing (404); its websocket stop shuts
        Klipper down when *socket_stops*; ``/printer/info`` then reads *klippy_after*."""
        from urllib.parse import urlparse

        from kiln.printers import moonraker as moonraker_mod

        adapter = _adapter()
        adapter._STOP_WAIT_S = 0.1  # type: ignore[misc]
        seen: list[str] = []
        state = {"klippy": "ready"}

        def request(method: str, url: str, **kwargs: Any) -> Any:
            path = urlparse(url).path
            script = (kwargs.get("params") or {}).get("script", "")
            seen.append(f"{method} {path} {script}".strip())
            if path == "/printer/emergency_stop":
                return _mock_response(status_code=404, text="404: Not Found", ok=False)
            if path == "/printer/info":
                return _mock_response(json_data={"result": {"state": state["klippy"]}})
            if script == "M112":
                state["klippy"] = klippy_after
            return _mock_response(json_data={"result": "ok"})

        class Socket:
            sent: list[dict[str, Any]] = []

            def send(self, text: str) -> None:
                self.sent.append(json.loads(text))
                seen.append(f"WS {self.sent[-1]['method']}")
                if socket_stops:
                    state["klippy"] = "shutdown"

            def recv(self, timeout: float | None = None) -> str:
                return json.dumps({"jsonrpc": "2.0", "result": "ok", "id": self.sent[-1]["id"]})

            def close(self) -> None:
                pass

        monkeypatch.setattr(moonraker_mod, "_open_rpc_socket", lambda *_a, **_k: Socket())
        monkeypatch.setattr(adapter._session, "request", request)
        return adapter, seen

    def test_a_missing_web_stop_is_sent_over_the_websocket_and_read_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter, seen = self._printer(monkeypatch, socket_stops=True, klippy_after="shutdown")
        result = adapter.emergency_stop()
        assert result.success is True and "websocket" in result.message
        assert "WS printer.emergency_stop" in seen and "POST /printer/gcode/script M112" not in seen

    def test_a_websocket_stop_not_read_back_goes_on_to_m112(self, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter, seen = self._printer(monkeypatch, socket_stops=False, klippy_after="shutdown")
        result = adapter.emergency_stop()
        assert result.success is True and "M112" in result.message
        assert "POST /printer/gcode/script M112" in seen

    def test_a_stop_never_read_back_raises_and_points_at_the_printer(self, monkeypatch: pytest.MonkeyPatch) -> None:
        adapter, _seen = self._printer(monkeypatch, socket_stops=False, klippy_after="ready")
        with pytest.raises(PrinterError, match="own stop control or switch it off"):
            adapter.emergency_stop()


# ---------------------------------------------------------------------------
# pause_print tests
# ---------------------------------------------------------------------------

class TestPausePrint:

    def test_pause_print(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": {}})

        with mock.patch.object(adapter._session, "request", return_value=resp):
            result = adapter.pause_print()

        assert result.success is True
        assert "paused" in result.message.lower()


# ---------------------------------------------------------------------------
# resume_print tests
# ---------------------------------------------------------------------------

class TestResumePrint:

    def test_resume_print(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": {}})

        with mock.patch.object(adapter._session, "request", return_value=resp):
            result = adapter.resume_print()

        assert result.success is True
        assert "resumed" in result.message.lower()


# ---------------------------------------------------------------------------
# set_tool_temp tests
# ---------------------------------------------------------------------------

class TestSetToolTemp:

    def test_set_tool_temp(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            ok = adapter.set_tool_temp(210.0)

        assert ok.ok and not ok.confirmed
        # Verify M104 G-code was sent.
        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "M104 S210"

    def test_turn_off_tool(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            ok = adapter.set_tool_temp(0)

        assert ok.ok and not ok.confirmed
        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "M104 S0"

    def test_set_tool_temp_error(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter._session,
            "request",
            side_effect=ReqConnectionError("down"),
        ), pytest.raises(PrinterError):
            adapter.set_tool_temp(200)


# ---------------------------------------------------------------------------
# set_bed_temp tests
# ---------------------------------------------------------------------------

class TestSetBedTemp:

    def test_set_bed_temp(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            ok = adapter.set_bed_temp(60.0)

        assert ok.ok and not ok.confirmed
        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "M140 S60"

    def test_turn_off_bed(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            ok = adapter.set_bed_temp(0)

        assert ok.ok and not ok.confirmed
        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "M140 S0"


# ---------------------------------------------------------------------------
# set_fan tests
# ---------------------------------------------------------------------------

class TestSetFan:
    """Tests for MoonrakerAdapter.set_fan() -- the part-cooling fan only."""

    def test_full_speed(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            ok = adapter.set_fan("part", 100)

        assert ok.ok and not ok.confirmed
        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "M106 S255"

    def test_zero_sends_m107(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            adapter.set_fan("part", 0)

        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "M107"

    def test_aliases_accepted(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp):
            adapter.set_fan("part_cooling", 50)
            adapter.set_fan("cooling", 50)

    def test_aux_is_rejected(self) -> None:
        adapter = _adapter()
        with pytest.raises(PrinterError):
            adapter.set_fan("aux", 100)

    def test_chamber_is_rejected(self) -> None:
        adapter = _adapter()
        with pytest.raises(PrinterError):
            adapter.set_fan("chamber", 100)

    def test_percent_out_of_range_raises(self) -> None:
        adapter = _adapter()
        with pytest.raises(PrinterError):
            adapter.set_fan("part", 101)


# ---------------------------------------------------------------------------
# _send_gcode tests
# ---------------------------------------------------------------------------

class TestSendGcode:

    def test_single_command(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            adapter._send_gcode("G28")

        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "G28"

    def test_multi_line_script(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            adapter._send_gcode("G28\nG1 X10 Y10 Z10 F300")

        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "G28\nG1 X10 Y10 Z10 F300"


# ---------------------------------------------------------------------------
# send_gcode (public interface) tests
# ---------------------------------------------------------------------------

class TestSendGcodePublic:

    def test_single_command(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            ok = adapter.send_gcode(["G28"])

        assert ok.ok and not ok.confirmed
        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "G28"

    def test_multiple_commands_joined(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            ok = adapter.send_gcode(["G28", "G1 X10 Y10 F300", "M104 S200"])

        assert ok.ok and not ok.confirmed
        call_kwargs = mock_req.call_args
        assert _unmarked(call_kwargs.kwargs["params"]["script"]) == "G28\nG1 X10 Y10 F300\nM104 S200"

    def test_error_raises(self) -> None:
        adapter = _adapter()
        with mock.patch.object(
            adapter._session,
            "request",
            side_effect=ReqConnectionError("down"),
        ), pytest.raises(PrinterError):
            adapter.send_gcode(["G28"])


# ---------------------------------------------------------------------------
# delete_file tests
# ---------------------------------------------------------------------------

class TestDeleteFile:

    def test_success(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            ok = adapter.delete_file("benchy.gcode")

        assert ok is True
        # Verify the DELETE request was made to the correct endpoint.
        args, kwargs = mock_req.call_args
        assert args[0] == "DELETE"
        assert "benchy.gcode" in args[1]

    def test_url_encodes_path(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": "ok"})

        with mock.patch.object(adapter._session, "request", return_value=resp) as mock_req:
            adapter.delete_file("folder/my file.gcode")

        args, _kwargs = mock_req.call_args
        # Spaces and slashes should be encoded.
        assert "folder%2Fmy%20file.gcode" in args[1]

    def test_error_raises(self) -> None:
        adapter = _adapter()
        resp = _mock_response(status_code=404, json_data=None, text="Not Found")

        with mock.patch.object(adapter._session, "request", return_value=resp), pytest.raises(PrinterError):
            adapter.delete_file("nonexistent.gcode")


# ---------------------------------------------------------------------------
# PrinterState serialization
# ---------------------------------------------------------------------------

class TestPrinterStateSerialization:

    def test_to_dict_roundtrip(self) -> None:
        adapter = _adapter()
        info_resp = _mock_response(
            json_data={"result": {"state": "ready", "state_message": ""}}
        )
        obj_resp = _mock_response(
            json_data={
                "result": {
                    "status": {
                        "extruder": {"temperature": 200.0, "target": 210.0},
                        "heater_bed": {"temperature": 58.5, "target": 60.0},
                        "print_stats": {"state": "printing"},
                    }
                }
            }
        )

        with mock.patch.object(
            adapter._session, "request", side_effect=[info_resp, obj_resp]
        ):
            state = adapter.get_state()

        d = state.to_dict()
        assert d["connected"] is True
        assert d["state"] == "printing"
        assert d["tool_temp_actual"] == 200.0
        assert d["bed_temp_target"] == 60.0


# ---------------------------------------------------------------------------
# Integration-style: verify the adapter is a valid PrinterAdapter
# ---------------------------------------------------------------------------

class TestAdapterInterface:
    """Verify that MoonrakerAdapter correctly implements the abstract interface."""

    def test_is_printer_adapter_subclass(self) -> None:
        from kiln.printers.base import PrinterAdapter

        assert issubclass(MoonrakerAdapter, PrinterAdapter)

    def test_instance_check(self) -> None:
        from kiln.printers.base import PrinterAdapter

        adapter = _adapter()
        assert isinstance(adapter, PrinterAdapter)

    def test_importable_from_package(self) -> None:
        from kiln.printers import MoonrakerAdapter as Imported

        assert Imported is MoonrakerAdapter


class TestResumeNotPausedHonest:
    """resume_print() must not falsely report success when nothing is paused —
    the base template gates on get_state().  (Creality runs on this backend,
    so this honesty covers Creality + every Klipper printer.)
    """

    def test_resume_when_not_paused_is_honest(self):
        adapter = _adapter()
        adapter.get_state = mock.Mock(
            return_value=mock.Mock(state=PrinterStatus.IDLE)
        )
        adapter._post = mock.Mock()
        result = adapter.resume_print()
        assert result.success is False
        assert "no paused print" in result.message.lower()
        adapter._post.assert_not_called()  # never fires a no-op resume

    def test_resume_when_paused_proceeds(self):
        adapter = _adapter()
        # PAUSED on the way in, PRINTING on the read-back — the template
        # re-reads the printer afterwards, because a resume command that was
        # accepted by the transport is not yet a print that resumed.
        adapter.get_state = mock.Mock(
            side_effect=[
                mock.Mock(state=PrinterStatus.PAUSED),
                mock.Mock(state=PrinterStatus.PRINTING),
            ]
        )
        adapter._post = mock.Mock()
        result = adapter.resume_print()
        assert result.success is True
        adapter._post.assert_called_once_with("/printer/print/resume")

    def test_resume_the_printer_ignored_is_reported_as_a_failure(self):
        """Still paused after the resume means the resume did not happen.

        Klipper will accept the HTTP call and answer 200 whether or not the
        print comes back, so the POST returning cleanly proves only that the
        message was delivered.
        """
        adapter = _adapter()
        adapter._RESUME_VERIFY_TIMEOUT = 0.0  # no sleeping in the suite
        adapter.get_state = mock.Mock(
            return_value=mock.Mock(state=PrinterStatus.PAUSED)
        )
        adapter._post = mock.Mock()
        result = adapter.resume_print()
        assert result.success is False
        assert "still reports paused" in result.message
        adapter._post.assert_called_once_with("/printer/print/resume")


# ---------------------------------------------------------------------------
# WebSocket push cache -- Klipper pushes deltas, not snapshots
# ---------------------------------------------------------------------------


def _monitor() -> MoonrakerWebSocketMonitor:
    """A monitor that believes it is connected, without opening a socket."""
    mon = MoonrakerWebSocketMonitor(HOST, printer_name="moonraker")
    mon._connected = True
    return mon


def _frame(status: dict[str, Any]) -> str:
    """A notify_status_update frame exactly as Moonraker sends it."""
    return json.dumps(
        {"jsonrpc": "2.0", "method": "notify_status_update", "params": [status, 1234.5]}
    )


class TestPushCacheMerge:
    """Klipper's subscriptions send only fields whose value CHANGED, so each
    push is merged into the cached objects; a print_stats update without
    ``state`` keeps the last known state."""

    def test_merge_keeps_fields_absent_from_the_delta(self):
        cache: dict[str, Any] = {}
        _merge_status_into(cache, {"print_stats": {"state": "printing", "filename": "a.gcode"}})
        _merge_status_into(cache, {"print_stats": {"total_duration": 12.3}})
        assert cache["print_stats"]["state"] == "printing"
        assert cache["print_stats"]["filename"] == "a.gcode"
        assert cache["print_stats"]["total_duration"] == 12.3

    def test_merge_overwrites_changed_fields(self):
        cache: dict[str, Any] = {"extruder": {"temperature": 20.0, "target": 0.0}}
        _merge_status_into(cache, {"extruder": {"temperature": 210.5}})
        assert cache["extruder"]["temperature"] == 210.5
        assert cache["extruder"]["target"] == 0.0

    def test_merge_does_not_mutate_a_handed_out_snapshot(self):
        cache: dict[str, Any] = {"extruder": {"temperature": 20.0}}
        snapshot = {k: v for k, v in cache.items()}
        _merge_status_into(cache, {"extruder": {"temperature": 210.5}})
        assert snapshot["extruder"]["temperature"] == 20.0

    def test_state_survives_a_stream_of_deltas(self):
        mon = _monitor()
        # initial subscribe response: full objects
        mon._on_message(
            None,
            json.dumps(
                {
                    "result": {
                        "status": {
                            "print_stats": {"state": "printing", "filename": "a.gcode"},
                            "extruder": {"temperature": 210.0, "target": 210.0},
                        }
                    }
                }
            ),
        )
        # then the deltas a real print emits
        for i in range(20):
            mon._on_message(None, _frame({"print_stats": {"total_duration": float(i)}}))

        cached = mon.get_cached_state()
        assert cached is not None
        assert cached["print_stats"]["state"] == "printing"
        assert cached["extruder"]["target"] == 210.0

    def test_get_state_reports_printing_from_the_push_cache(self):
        """A printer that is printing is never reported idle."""
        adapter = _adapter()
        mon = _monitor()
        mon._on_message(
            None,
            json.dumps({"result": {"status": {"print_stats": {"state": "printing"}}}}),
        )
        for i in range(10):
            mon._on_message(None, _frame({"print_stats": {"total_duration": float(i)}}))
        adapter._ws_monitor = mon

        assert adapter.get_state().state == PrinterStatus.PRINTING


class TestJobElapsedTime:
    def test_sub_second_elapsed_does_not_read_as_zero(self):
        adapter = _adapter()
        adapter._get_json = mock.Mock(
            return_value={
                "result": {
                    "status": {
                        "print_stats": {"filename": "a.gcode", "print_duration": 0.6},
                        "virtual_sdcard": {"progress": 0.5},
                    }
                }
            }
        )
        assert adapter.get_job().print_time_seconds == 1


class TestReadMachineIdentity:
    """``/machine/system_info`` ``cpu_info.serial_number`` names the host."""

    def test_host_cpu_serial_is_read(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={
            "result": {"system_info": {"cpu_info": {"serial_number": "b898bdb4", "model": "Raspberry Pi 3"}}}
        })
        with mock.patch.object(adapter._session, "request", return_value=resp) as req:
            identity = adapter.read_machine_identity()
        assert identity is not None
        assert identity.value == "b898bdb4"
        assert identity.source == "moonraker_system_info.cpu_info.serial_number"
        assert identity.kind == "host_board_serial"
        assert req.call_args[0][1].endswith("/machine/system_info")

    def test_a_host_without_a_cpu_serial_is_none(self) -> None:
        adapter = _adapter()
        resp = _mock_response(json_data={"result": {"system_info": {"cpu_info": {"serial_number": ""}}}})
        with mock.patch.object(adapter._session, "request", return_value=resp):
            assert adapter.read_machine_identity() is None

    @pytest.mark.parametrize("nothing", ["0", "0000000000000000", "unknown"])
    def test_a_serial_a_board_fills_in_with_nothing_reaches_no_setup_door(self, nothing) -> None:
        from kiln.printers.base import read_machine_identity_bounded

        adapter = _adapter()
        resp = _mock_response(json_data={"result": {"system_info": {"cpu_info": {"serial_number": nothing}}}})
        with mock.patch.object(adapter._session, "request", return_value=resp):
            assert read_machine_identity_bounded(adapter.read_machine_identity) is None

    def test_an_unreachable_host_is_none_not_an_error(self) -> None:
        adapter = _adapter()
        with mock.patch.object(adapter._session, "request", side_effect=requests.ConnectionError("down")):
            assert adapter.read_machine_identity() is None



class TestWebsocketCallsOnEveryInstall:
    """A websocket call needs only the packages every install of Kiln has."""

    def test_a_call_is_answered_without_the_optional_websocket_package(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import asyncio
        import threading

        from websockets.asyncio.server import serve

        from kiln.printers import moonraker as moonraker_mod

        monkeypatch.setattr(moonraker_mod, "_WS_AVAILABLE", False)
        monkeypatch.setattr(moonraker_mod, "_ws_mod", None)
        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, daemon=True).start()
        asked: list[dict] = []

        async def answer(channel) -> None:
            async for message in channel:
                call = json.loads(message)
                asked.append({"method": call["method"], "key": channel.request.headers.get("X-Api-Key")})
                await channel.send(json.dumps({"jsonrpc": "2.0", "result": {"state": "success"}, "id": call["id"]}))

        async def _start():
            return await serve(answer, "127.0.0.1", 0)

        server = asyncio.run_coroutine_threadsafe(_start(), loop).result(10)
        port = server.sockets[0].getsockname()[1]
        try:
            adapter = MoonrakerAdapter(host=f"http://127.0.0.1:{port}", api_key="moonraker-key")
            assert adapter._rpc("camera.start_monitor", {"domain": "lan"}) == {"state": "success"}
        finally:
            async def _shut() -> None:
                server.close()
                await server.wait_closed()

            asyncio.run_coroutine_threadsafe(_shut(), loop).result(10)
            loop.call_soon_threadsafe(loop.stop)
        assert asked == [{"method": "camera.start_monitor", "key": "moonraker-key"}]
