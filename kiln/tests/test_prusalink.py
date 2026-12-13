"""Tests for kiln.printers.prusalink — Prusa Link adapter."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

import pytest
import requests

from kiln.printers.base import (
    CameraStreamError,
    PrinterError,
    PrinterStatus,
)
from kiln.printers.prusalink import (
    PrusaLinkAdapter,
    _safe_get,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _mock_response(
    status_code: int = 200,
    json_data: dict[str, Any] | None = None,
    content: bytes = b"",
    ok: bool = True,
) -> MagicMock:
    """Create a mock requests.Response."""
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.ok = ok
    resp.content = content
    resp.text = json.dumps(json_data) if json_data else ""
    resp.json.return_value = json_data or {}
    return resp


def _adapter(**kwargs) -> PrusaLinkAdapter:
    """Create an adapter with sensible defaults."""
    defaults = {"host": "http://prusa.local", "api_key": "test-key", "retries": 1}
    defaults.update(kwargs)
    return PrusaLinkAdapter(**defaults)


# ---------------------------------------------------------------------------
# Constructor
# ---------------------------------------------------------------------------


class TestConstructor:
    def test_empty_host_raises(self):
        with pytest.raises(ValueError, match="host must not be empty"):
            PrusaLinkAdapter(host="")

    def test_strips_trailing_slash(self):
        a = PrusaLinkAdapter(host="http://prusa.local/")
        assert a._host == "http://prusa.local"

    def test_api_key_set_in_session(self):
        a = PrusaLinkAdapter(host="http://prusa.local", api_key="abc123")
        assert a._session.headers.get("X-Api-Key") == "abc123"

    def test_no_api_key(self):
        a = PrusaLinkAdapter(host="http://prusa.local")
        assert "X-Api-Key" not in a._session.headers


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------


class TestProperties:
    def test_name(self):
        assert _adapter().name == "prusalink"

    def test_capabilities(self):
        caps = _adapter().capabilities
        assert caps.can_upload is True
        assert caps.can_set_temp is False
        assert caps.can_send_gcode is False
        assert caps.can_pause is True
        assert ".bgcode" in caps.supported_extensions


# ---------------------------------------------------------------------------
# request errors
# ---------------------------------------------------------------------------


class TestRequestErrors:
    def test_403_file_endpoint_includes_path_hint(self):
        a = _adapter()
        forbidden = _mock_response(status_code=403, ok=False)
        forbidden.text = "Forbidden"

        with patch.object(a._session, "request", return_value=forbidden):
            with pytest.raises(PrinterError) as exc_info:
                a._request("POST", "/api/v1/files/usb/WHISTL~1.GCO")

        message = str(exc_info.value)
        assert "HTTP 403" in exc_info.value.detail
        assert "/api/v1/files/usb/WHISTL~1.GCO" in exc_info.value.detail
        assert "short name" in message


# ---------------------------------------------------------------------------
# get_state
# ---------------------------------------------------------------------------


class TestGetState:
    def test_idle_state(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "printer": {
                "state": "IDLE",
                "temp_nozzle": 25.0,
                "target_nozzle": 0.0,
                "temp_bed": 22.0,
                "target_bed": 0.0,
            },
            "job": {},
        })
        with patch.object(a._session, "request", return_value=resp):
            state = a.get_state()

        assert state.connected is True
        assert state.state == PrinterStatus.IDLE
        assert state.tool_temp_actual == 25.0
        assert state.bed_temp_actual == 22.0

    def test_printing_state(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "printer": {"state": "PRINTING", "temp_nozzle": 215.0, "target_nozzle": 215.0,
                        "temp_bed": 60.0, "target_bed": 60.0},
            "job": {"id": 42, "progress": 45.2, "time_printing": 1234, "time_remaining": 1800},
        })
        with patch.object(a._session, "request", return_value=resp):
            state = a.get_state()

        assert state.state == PrinterStatus.PRINTING
        assert state.tool_temp_target == 215.0

    def test_offline_on_connection_error(self):
        a = _adapter()
        from requests.exceptions import ConnectionError as CE
        with patch.object(a._session, "request", side_effect=CE("refused")):
            state = a.get_state()

        assert state.connected is False
        assert state.state == PrinterStatus.OFFLINE

    def test_error_state(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "printer": {"state": "ERROR"},
            "job": {},
        })
        with patch.object(a._session, "request", return_value=resp):
            state = a.get_state()

        assert state.state == PrinterStatus.ERROR

    def test_attention_without_a_job_maps_to_error(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "printer": {"state": "ATTENTION"},
            "job": {},
        })
        with patch.object(a._session, "request", return_value=resp):
            state = a.get_state()

        assert state.state == PrinterStatus.ERROR

    def test_attention_during_a_job_is_paused_not_failed(self):
        """A Prusa showing a prompt mid-print (a filament change, a feed
        problem) is waiting for a person, so it is reported as waiting, not
        as an error."""
        a = _adapter()
        resp = _mock_response(json_data={
            "printer": {"state": "ATTENTION"},
            "job": {"id": 7, "progress": 42.0},
        })
        with patch.object(a._session, "request", return_value=resp):
            state = a.get_state()

        assert state.state == PrinterStatus.PAUSED

    def test_unknown_state(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "printer": {"state": "SOMETHING_NEW"},
            "job": {},
        })
        with patch.object(a._session, "request", return_value=resp):
            state = a.get_state()

        assert state.state == PrinterStatus.UNKNOWN


# ---------------------------------------------------------------------------
# get_job
# ---------------------------------------------------------------------------


class TestGetJob:
    def test_active_job(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "printer": {"state": "PRINTING"},
            "job": {"id": 42, "progress": 45.2, "time_printing": 1234, "time_remaining": 1800},
        })
        with patch.object(a._session, "request", return_value=resp):
            job = a.get_job()

        assert job.completion == 45.2
        assert job.print_time_seconds == 1234
        assert job.print_time_left_seconds == 1800

    def test_no_job(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "printer": {"state": "IDLE"},
            "job": {},
        })
        with patch.object(a._session, "request", return_value=resp):
            job = a.get_job()

        assert job.completion is None


# ---------------------------------------------------------------------------
# list_files
# ---------------------------------------------------------------------------


class TestListFiles:
    def test_list_files(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "children": [
                {"display_name": "benchy.gcode", "type": "PRINT_FILE", "size": 123456,
                 "m_timestamp": 1700000000},
                {"display_name": "test.gcode", "type": "PRINT_FILE", "size": 789},
            ],
        })
        with patch.object(a._session, "request", return_value=resp):
            files = a.list_files()

        assert len(files) == 2
        assert files[0].name == "benchy.gcode"
        assert files[0].size_bytes == 123456
        assert files[1].name == "test.gcode"
        assert files[0].path == "benchy.gcode"

    def test_list_files_with_folders(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "children": [
                {"display_name": "models", "type": "FOLDER", "children": [
                    {"display_name": "inner.gcode", "type": "PRINT_FILE", "size": 100},
                ]},
                {"display_name": "top.gcode", "type": "PRINT_FILE", "size": 200},
            ],
        })
        with patch.object(a._session, "request", return_value=resp):
            files = a.list_files()

        assert len(files) == 2
        paths = {f.path for f in files}
        assert "models/inner.gcode" in paths
        assert "top.gcode" in paths

    def test_list_files_maps_display_name_to_api_path(self):
        a = _adapter()
        usb_resp = _mock_response(json_data={
            "children": [
                {
                    "display_name": "Whistle_200um_MINI_PLA_32m.gcode",
                    "name": "WHISTL~1.GCO",
                    "type": "PRINT_FILE",
                    "size": 12345,
                },
            ],
        })
        local_404 = _mock_response(status_code=404, ok=False)
        local_404.text = "Not Found"

        with patch.object(a._session, "request", side_effect=[usb_resp, local_404]):
            files = a.list_files()

        assert len(files) == 1
        assert files[0].name == "Whistle_200um_MINI_PLA_32m.gcode"
        assert files[0].path == "WHISTL~1.GCO"

    def test_list_files_falls_back_to_local_when_usb_unavailable(self):
        a = _adapter()
        usb_404 = _mock_response(status_code=404, ok=False)
        usb_404.text = "Not Found"
        local_resp = _mock_response(json_data={
            "children": [
                {"display_name": "test.gcode", "name": "TEST~1.GCO", "type": "PRINT_FILE", "size": 789},
            ],
        })

        with patch.object(a._session, "request", side_effect=[usb_404, local_resp]) as mock_request:
            files = a.list_files()

        assert len(files) == 1
        assert files[0].path == "TEST~1.GCO"
        assert "/api/v1/files/usb" in mock_request.call_args_list[0].args[1]
        assert "/api/v1/files/local" in mock_request.call_args_list[1].args[1]

    def test_list_files_raises_when_no_supported_storage_endpoint(self):
        a = _adapter()
        usb_404 = _mock_response(status_code=404, ok=False)
        usb_404.text = "Not Found"
        local_403 = _mock_response(status_code=403, ok=False)
        local_403.text = "Forbidden"

        with patch.object(a._session, "request", side_effect=[usb_404, local_403]):
            with pytest.raises(PrinterError, match="Kiln couldn't list the files from Prusa Link storage roots"):
                a.list_files()

    def test_list_files_empty(self):
        a = _adapter()
        usb_resp = _mock_response(json_data={"children": []})
        local_404 = _mock_response(status_code=404, ok=False)
        local_404.text = "Not Found"
        with patch.object(a._session, "request", side_effect=[usb_resp, local_404]):
            files = a.list_files()

        assert files == []


# ---------------------------------------------------------------------------
# upload_file
# ---------------------------------------------------------------------------


class TestUploadFile:
    def test_upload_success(self, tmp_path):
        gcode = tmp_path / "model.gcode"
        gcode.write_text("; test gcode")

        a = _adapter()
        resp = _mock_response(status_code=201)
        with patch.object(a._session, "request", return_value=resp):
            result = a.upload_file(str(gcode))

        assert result.success is True
        assert result.file_name == "model.gcode"

    def test_upload_falls_back_to_local_when_usb_forbidden(self, tmp_path):
        gcode = tmp_path / "model.gcode"
        gcode.write_text("; test gcode")

        a = _adapter()
        usb_403 = _mock_response(status_code=403, ok=False)
        usb_403.text = "Forbidden"
        local_201 = _mock_response(status_code=201)
        with patch.object(a._session, "request", side_effect=[usb_403, local_201]) as mock_request:
            result = a.upload_file(str(gcode))

        assert result.success is True
        assert "/api/v1/files/usb/model.gcode" in mock_request.call_args_list[0].args[1]
        assert "/api/v1/files/local/model.gcode" in mock_request.call_args_list[1].args[1]

    def test_upload_file_not_found(self):
        a = _adapter()
        with pytest.raises(FileNotFoundError, match="not found"):
            a.upload_file("/nonexistent/model.gcode")


# ---------------------------------------------------------------------------
# Print control
# ---------------------------------------------------------------------------


def _complete_printer_file() -> bytes:
    """A print file as one sits on an MK4 after a slicer sent it: its moves,
    the previews the file list and the printer's screen draw, and the weight
    the file list reads."""
    import io
    import tempfile
    from pathlib import Path

    from PIL import Image

    from kiln.printers import gcode_complete

    picture = io.BytesIO()
    Image.new("RGB", (400, 300), (200, 60, 60)).save(picture, format="PNG")
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "part.gcode"
        path.write_text("; on the printer\nG28\nG1 X10 Y10 Z0.2 F3000\nG1 X20 E1\n", encoding="utf-8")
        gcode_complete.complete_gcode_for_printer(
            str(path), "prusalink", printer_model="prusa_mk4", preview_png=picture.getvalue()
        )
        return path.read_bytes()


_PRINTER_GCODE = _complete_printer_file()


def _routed(routes: dict[tuple[str, str], Any]):
    """A ``session.request`` stand-in that answers by method and path, as the
    printer does; a path it was not given is answered 404."""

    def request(method: str, url: str, **_kwargs: Any) -> MagicMock:
        answer = routes.get((method, urlsplit(url).path))
        if answer is None:
            answer = _mock_response(status_code=404, ok=False)
            answer.text = "Not Found"
        return answer

    return request


def _file_record(name: str, download: str) -> MagicMock:
    """A file's record as ``GET /api/v1/files/<storage>/<path>`` answers it."""
    return _mock_response(json_data={
        "name": name, "type": "PRINT_FILE", "size": len(_PRINTER_GCODE),
        "m_timestamp": 1_700_000_000, "refs": {"download": download},
    })


def _file_bytes(data: bytes = _PRINTER_GCODE) -> MagicMock:
    """The file itself, as the printer's download address sends it."""
    resp = _mock_response(status_code=200)
    resp.iter_content.side_effect = lambda **_kw: iter([data])
    return resp


def _paths(mock_request: MagicMock, method: str) -> list[str]:
    return [urlsplit(c.args[1]).path for c in mock_request.call_args_list if c.args[0] == method]


def _model_set_up() -> PrusaLinkAdapter:
    """An adapter for a printer saved with its model, so the safety gate can
    check the file read back against that printer's bed."""
    a = _adapter()
    a._printer_model = "prusa_mk4"
    return a


class TestPrintControl:
    def test_start_print(self):
        a = _model_set_up()
        usb_list = _mock_response(json_data={
            "children": [
                {"display_name": "benchy.gcode", "name": "BENCHY.GCO", "type": "PRINT_FILE", "size": 123},
            ],
        })
        routes = {
            ("GET", "/api/v1/files/usb"): usb_list,
            ("GET", "/api/v1/files/usb/BENCHY.GCO"): _file_record("BENCHY.GCO", "/usb/BENCHY.GCO"),
            ("GET", "/usb/BENCHY.GCO"): _file_bytes(),
            ("POST", "/api/v1/files/usb/BENCHY.GCO"): _mock_response(status_code=204),
        }
        with patch.object(a._session, "request", side_effect=_routed(routes)) as mock_request:
            result = a.start_print("benchy.gcode")

        assert result.success is True
        assert _paths(mock_request, "POST") == ["/api/v1/files/usb/BENCHY.GCO"]
        # The safety gate read the printer's own copy before the start.
        assert "/usb/BENCHY.GCO" in _paths(mock_request, "GET")

    def test_start_print_resolves_display_name_to_short_name(self):
        a = _model_set_up()
        usb_list = _mock_response(json_data={
            "children": [
                {
                    "display_name": "Whistle_200um_MINI_PLA_32m.gcode",
                    "name": "WHISTL~1.GCO",
                    "type": "PRINT_FILE",
                    "size": 12345,
                },
            ],
        })
        routes = {
            ("GET", "/api/v1/files/usb"): usb_list,
            ("GET", "/api/v1/files/usb/WHISTL~1.GCO"): _file_record("WHISTL~1.GCO", "/usb/WHISTL~1.GCO"),
            ("GET", "/usb/WHISTL~1.GCO"): _file_bytes(),
            ("POST", "/api/v1/files/usb/WHISTL~1.GCO"): _mock_response(status_code=204),
        }
        with patch.object(a._session, "request", side_effect=_routed(routes)) as mock_request:
            result = a.start_print("Whistle_200um_MINI_PLA_32m.gcode")

        assert result.success is True
        assert _paths(mock_request, "POST") == ["/api/v1/files/usb/WHISTL~1.GCO"]
        assert "/usb/WHISTL~1.GCO" in _paths(mock_request, "GET")

    def test_start_print_falls_back_to_local_when_usb_forbidden(self):
        a = _model_set_up()
        local_list = _mock_response(json_data={
            "children": [
                {"display_name": "benchy.gcode", "name": "BENCHY.GCO", "type": "PRINT_FILE", "size": 100},
            ],
        })
        usb_403 = _mock_response(status_code=403, ok=False)
        usb_403.text = "Forbidden"
        raw = "/api/files/local/PrusaLink gcodes/BENCHY.GCO/raw"
        routes = {
            ("GET", "/api/v1/files/local"): local_list,
            ("GET", "/api/v1/files/local/BENCHY.GCO"): _file_record("BENCHY.GCO", raw),
            ("GET", raw.replace(" ", "%20")): _file_bytes(),
            ("POST", "/api/v1/files/usb/BENCHY.GCO"): usb_403,
            ("POST", "/api/v1/files/local/BENCHY.GCO"): _mock_response(status_code=204),
        }

        with patch.object(a._session, "request", side_effect=_routed(routes)) as mock_request:
            result = a.start_print("benchy.gcode")

        assert result.success is True
        assert _paths(mock_request, "POST") == [
            "/api/v1/files/usb/BENCHY.GCO",
            "/api/v1/files/local/BENCHY.GCO",
        ]
        assert raw.replace(" ", "%20") in _paths(mock_request, "GET")

    def test_cancel_print(self):
        a = _adapter()
        status_resp = _mock_response(json_data={
            "printer": {"state": "PRINTING"},
            "job": {"id": 42, "progress": 50.0},
        })
        cancel_resp = _mock_response(status_code=204)
        with patch.object(a._session, "request", side_effect=[status_resp, cancel_resp]):
            result = a.cancel_print()

        assert result.success is True

    def test_cancel_no_job_raises(self):
        a = _adapter()
        resp = _mock_response(json_data={
            "printer": {"state": "IDLE"},
            "job": {},
        })
        with patch.object(a._session, "request", return_value=resp):
            with pytest.raises(PrinterError, match="No active job"):
                a.cancel_print()

    def test_pause_print(self):
        a = _adapter()
        status_resp = _mock_response(json_data={
            "printer": {"state": "PRINTING"},
            "job": {"id": 42, "progress": 30.0},
        })
        pause_resp = _mock_response(status_code=204)
        with patch.object(a._session, "request", side_effect=[status_resp, pause_resp]):
            result = a.pause_print()

        assert result.success is True

    def test_resume_print(self):
        a = _adapter()
        status_resp = _mock_response(json_data={
            "printer": {"state": "PAUSED"},
            "job": {"id": 42, "progress": 30.0},
        })
        resume_resp = _mock_response(status_code=204)
        with patch.object(a._session, "request", side_effect=[status_resp, resume_resp]):
            # Gate is in the base resume_print() template; test the transport impl.
            result = a._resume_print_impl()

        assert result.success is True

    def test_emergency_stop_delegates_to_cancel(self):
        a = _adapter()
        status_resp = _mock_response(json_data={
            "printer": {"state": "PRINTING"},
            "job": {"id": 42, "progress": 50.0},
        })
        cancel_resp = _mock_response(status_code=204)
        with patch.object(a._session, "request", side_effect=[status_resp, cancel_resp]):
            result = a.emergency_stop()

        assert result.success is True


# ---------------------------------------------------------------------------
# Unsupported operations
# ---------------------------------------------------------------------------


class TestUnsupportedOps:
    def test_set_tool_temp_raises(self):
        a = _adapter()
        with pytest.raises(PrinterError, match="does not support direct temperature"):
            a.set_tool_temp(200)

    def test_set_bed_temp_raises(self):
        a = _adapter()
        with pytest.raises(PrinterError, match="does not support direct temperature"):
            a.set_bed_temp(60)

    def test_send_gcode_raises(self):
        a = _adapter()
        with pytest.raises(PrinterError, match="does not support sending raw G-code"):
            a.send_gcode(["G28"])

    def test_no_set_fan_method(self):
        # Prusa Link has no raw G-code endpoint (see test_send_gcode_raises
        # above), so it can't support fan control either -- there's no
        # set_fan method at all here, rather than one that always raises.
        a = _adapter()
        assert not hasattr(a, "set_fan")


# ---------------------------------------------------------------------------
# File deletion
# ---------------------------------------------------------------------------


class TestDeleteFile:
    def test_delete_file(self):
        a = _adapter()
        resp = _mock_response(status_code=204)
        with patch.object(a._session, "request", return_value=resp):
            result = a.delete_file("old_model.gcode")

        assert result is True


# ---------------------------------------------------------------------------
# Webcam snapshot
# ---------------------------------------------------------------------------


_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"

#: PrusaLink's own answer to GET /api/v1/cameras on a Raspberry Pi (prusa/link/web/cameras.py).
_LISTED = {"camera_list": [{"camera_id": "cam1", "config": {"name": "Pi camera"}, "connected": True}]}


def _picture(content: bytes = _PNG, *, age_s: int = 5, interval_s: int = 31, status_code: int = 200) -> MagicMock:
    """A /api/v1/cameras/snap answer stamped as PrusaLink stamps it: taken, taken plus the interval, sent."""
    from email.utils import format_datetime
    from datetime import datetime, timedelta, timezone

    sent = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    taken = sent - timedelta(seconds=age_s)
    resp = _mock_response(status_code=status_code, content=content)
    resp.headers = {
        "Last-Modified": format_datetime(taken, usegmt=True),
        "Expires": format_datetime(taken + timedelta(seconds=interval_s), usegmt=True),
        "Date": format_datetime(sent, usegmt=True),
    }
    return resp


def _camera_routes(cameras: MagicMock, snap: MagicMock | Exception | None = None):
    """A session that answers the camera list and the picture by path, and counts the pictures asked for."""
    asked: list[str] = []

    def request(method: str, url: str, **kwargs: Any) -> MagicMock:
        path = urlsplit(url).path
        asked.append(path)
        if path == "/api/v1/cameras":
            return cameras
        if path == "/api/v1/cameras/snap":
            if isinstance(snap, Exception):
                raise snap
            return snap
        raise AssertionError(f"unexpected request {path}")

    return request, asked


class TestCamera:
    """PrusaLink says it has a camera only when the printer lists a connected one."""

    def test_a_listed_connected_camera_is_a_camera(self):
        a = _adapter()
        request, _ = _camera_routes(_mock_response(json_data=_LISTED))
        with patch.object(a._session, "request", side_effect=request):
            assert a.has_camera is True
            assert a.snapshot_source == "printer"
            assert a.capabilities.can_snapshot is True

    def test_the_spec_s_bare_list_is_read_too(self):
        a = _adapter()
        cameras = _mock_response()
        cameras.json.return_value = _LISTED["camera_list"]
        request, _ = _camera_routes(cameras)
        with patch.object(a._session, "request", side_effect=request):
            assert a.has_camera is True

    @pytest.mark.parametrize(
        "cameras",
        [
            _mock_response(json_data={"camera_list": []}),
            _mock_response(json_data={"camera_list": [{"camera_id": "cam1", "connected": False}]}),
            _mock_response(status_code=404, ok=False),
        ],
        ids=["none listed", "listed, not connected", "printer firmware, no camera list"],
    )
    def test_no_connected_camera_is_no_camera(self, cameras):
        a = _adapter()
        request, asked = _camera_routes(cameras)
        with patch.object(a._session, "request", side_effect=request):
            assert a.has_camera is False
            assert a.snapshot_source is None
            assert a.get_snapshot() is None
        assert "/api/v1/cameras/snap" not in asked

    def test_an_unreadable_list_is_no_camera_never_a_fault(self):
        a = _adapter()
        with patch.object(a._session, "request", side_effect=requests.ConnectionError("down")):
            assert a.has_camera is False

    def test_the_answer_is_kept_for_a_minute(self):
        a = _adapter()
        request, asked = _camera_routes(_mock_response(json_data=_LISTED))
        with patch.object(a._session, "request", side_effect=request):
            assert a.has_camera and a.has_camera and a.has_camera
        assert asked.count("/api/v1/cameras") == 1


class TestSnapshot:
    def test_snapshot_success(self):
        a = _adapter()
        request, _ = _camera_routes(_mock_response(json_data=_LISTED), _picture())
        with patch.object(a._session, "request", side_effect=request):
            data = a.get_snapshot()

        assert data == _PNG

    def test_snapshot_no_camera(self):
        a = _adapter()
        with patch.object(a._session, "request", side_effect=Exception("no camera")):
            data = a.get_snapshot()

        assert data is None

    def test_a_camera_with_no_picture_yet_says_so(self):
        a = _adapter()
        request, _ = _camera_routes(_mock_response(json_data=_LISTED), _picture(b"", status_code=204))
        with patch.object(a._session, "request", side_effect=request):
            with pytest.raises(CameraStreamError, match="hasn't taken a picture yet") as caught:
                a.get_snapshot()
        assert caught.value.code == "CAMERA_NO_CURRENT_PICTURE"

    def test_an_old_picture_is_not_the_printer_now(self):
        a = _adapter()
        request, _ = _camera_routes(_mock_response(json_data=_LISTED), _picture(age_s=600, interval_s=31))
        with patch.object(a._session, "request", side_effect=request):
            with pytest.raises(CameraStreamError, match="10 minutes ago") as caught:
                a.get_snapshot()
        assert caught.value.code == "CAMERA_NO_CURRENT_PICTURE"

    def test_a_picture_with_no_time_on_it_is_not_trusted(self):
        a = _adapter()
        picture = _picture()
        picture.headers = {}
        request, _ = _camera_routes(_mock_response(json_data=_LISTED), picture)
        with patch.object(a._session, "request", side_effect=request):
            with pytest.raises(CameraStreamError, match="didn't say when"):
                a.get_snapshot()

    def test_a_camera_gone_since_the_list_is_no_camera(self):
        a = _adapter()
        request, _ = _camera_routes(_mock_response(json_data=_LISTED), _mock_response(status_code=404, ok=False))
        with patch.object(a._session, "request", side_effect=request):
            assert a.get_snapshot() is None
            assert a.has_camera is False


# ---------------------------------------------------------------------------
# HTTP retry logic
# ---------------------------------------------------------------------------


class TestRetryLogic:
    def test_retries_on_502(self):
        a = PrusaLinkAdapter(host="http://prusa.local", retries=2)
        bad_resp = _mock_response(status_code=502, ok=False)
        good_resp = _mock_response(json_data={"printer": {"state": "IDLE"}, "job": {}})

        with patch.object(a._session, "request", side_effect=[bad_resp, good_resp]):
            with patch("kiln.printers.prusalink.time.sleep"):
                state = a.get_state()

        assert state.state == PrinterStatus.IDLE

    def test_raises_on_404(self):
        a = _adapter()
        resp = _mock_response(status_code=404, ok=False)
        resp.text = "Not Found"
        with patch.object(a._session, "request", return_value=resp):
            with pytest.raises(PrinterError, match="doesn't offer what Kiln asked for"):
                a._get_json("/api/v1/nonexistent")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class TestHelpers:
    def test_safe_get(self):
        data = {"a": {"b": {"c": 42}}}
        assert _safe_get(data, "a", "b", "c") == 42
        assert _safe_get(data, "a", "x", default="miss") == "miss"
        assert _safe_get(None, "a", default="none") == "none"

    def test_repr(self):
        a = _adapter()
        assert "PrusaLinkAdapter" in repr(a)
        assert "prusa.local" in repr(a)


# ---------------------------------------------------------------------------
# Printer model self-report (get_printer_info)
# ---------------------------------------------------------------------------


class TestGetPrinterInfo:
    """Model self-report via GET /api/version, parsed against both real
    PrusaLink implementations: Buddy firmware reports a ``printer``
    type code; the Python MK3-era PrusaLink reports an ``original``
    name string.  Telemetry/display only — config.yaml keeps owning
    safety decisions."""

    def test_buddy_type_code_resolves_model(self):
        a = _adapter()
        payload = {
            "api": "1.0.0",
            "server": "2.1.2",
            "text": "PrusaLink",
            "firmware": "6.1.3",
            "printer": "1.4.1",
        }
        with patch.object(a, "_get_json", return_value=payload) as m:
            info = a.get_printer_info()
        m.assert_called_once_with("/api/version")
        assert info is not None
        assert info.model == "prusa_mk4s"
        assert info.raw_model == "1.4.1"
        assert info.source == "http"

    @pytest.mark.parametrize(
        ("code", "expected"),
        [
            ("1.3.0", "prusa_mk3"),
            ("1.3.1", "prusa_mk3s"),
            ("2.1.0", "prusa_mini"),
            ("3.1.0", "prusa_xl"),
            ("7.1.0", "prusa_core_one"),
        ],
    )
    def test_known_type_codes(self, code, expected):
        a = _adapter()
        with patch.object(a, "_get_json", return_value={"printer": code}):
            info = a.get_printer_info()
        assert info is not None and info.model == expected

    def test_python_prusalink_original_field_resolves_model(self):
        a = _adapter()
        payload = {
            "api": "2.0.0",
            "server": "0.8.1",
            "original": "PrusaLink I3MK3S",
            "text": "PrusaLink 0.8.1",
        }
        with patch.object(a, "_get_json", return_value=payload):
            info = a.get_printer_info()
        assert info is not None
        assert info.model == "prusa_mk3s"
        assert info.raw_model == "PrusaLink I3MK3S"

    def test_unknown_code_reports_nothing(self):
        """Unknown or ambiguous codes stay at family grain — the
        deliberately unmapped 5.1.0 (XL dev kit vs SL1 clash) included."""
        a = _adapter()
        for payload in ({"printer": "5.1.0"}, {"printer": "9.9.9"}, {}):
            with patch.object(a, "_get_json", return_value=payload):
                assert a.get_printer_info() is None

    def test_unreachable_printer_reports_nothing(self):
        a = _adapter()
        with patch.object(a, "_get_json", side_effect=PrinterError("down")):
            assert a.get_printer_info() is None

    def test_success_is_cached_for_the_session(self):
        a = _adapter()
        with patch.object(a, "_get_json", return_value={"printer": "2.1.0"}) as m:
            first = a.get_printer_info()
            second = a.get_printer_info()
        m.assert_called_once()
        assert first is second
        assert first is not None and first.model == "prusa_mini"

    def test_failure_is_not_cached_forever(self):
        """An offline probe must not poison later attempts — once the
        cooldown passes, the next probe runs and can succeed."""
        a = _adapter()
        with patch.object(a, "_get_json", side_effect=PrinterError("down")):
            assert a.get_printer_info() is None
        a._printer_info_retry_at = 0.0  # cooldown elapsed
        with patch.object(a, "_get_json", return_value={"printer": "1.4.0"}):
            info = a.get_printer_info()
        assert info is not None and info.model == "prusa_mk4"

    def test_mk2_5_codes_from_connect_sdk(self):
        a = _adapter()
        with patch.object(a, "_get_json", return_value={"printer": "1.2.6"}):
            info = a.get_printer_info()
        assert info is not None and info.model == "prusa_mk2_5s"

    def test_failed_probe_backs_off_before_retrying(self):
        """Fleet views resolve models at poll frequency; an offline
        printer must cost one probe per cooldown window, not one per
        poll."""
        a = _adapter()
        with patch.object(a, "_get_json", side_effect=PrinterError("down")) as m:
            assert a.get_printer_info() is None
            assert a.get_printer_info() is None  # inside cooldown — no I/O
        m.assert_called_once()
        # After the cooldown expires the probe runs again.
        a._printer_info_retry_at = 0.0
        with patch.object(a, "_get_json", return_value={"printer": "2.1.0"}):
            info = a.get_printer_info()
        assert info is not None and info.model == "prusa_mini"

    def test_non_dict_json_body_is_not_a_printer(self):
        """A captive portal or proxy answering with a JSON list must not
        crash the probe or be read as an identity."""
        a = _adapter()
        for body in ([], ["nope"], "a string"):
            a._printer_info = None
            a._printer_info_retry_at = 0.0
            with patch.object(a, "_get_json", return_value=body):
                assert a.get_printer_info() is None

    def test_identity_channels_expose_both_fields(self):
        a = _adapter()
        with patch.object(a, "_get_json", return_value={"printer": "2.1.0"}):
            assert a.get_identity_channels() == {"api_version_type_code": "prusa_mini"}

    def test_disagreeing_version_fields_report_nothing_but_stay_visible(self):
        """Buddy fills `printer`, the Python PrusaLink fills `original`.
        If both answer and disagree, one of our tables is wrong."""
        from kiln.community_autofire import detect_identity_conflict

        a = _adapter()
        payload = {"printer": "2.1.0", "original": "PrusaLink I3MK3S"}
        with patch.object(a, "_get_json", return_value=payload):
            assert a.get_printer_info() is None
            conflict = detect_identity_conflict(a)
        assert conflict is not None
        assert conflict.claims == {
            "api_version_type_code": "prusa_mini",
            "api_version_original": "prusa_mk3s",
        }


# ---------------------------------------------------------------------------
# a wrong key on PrusaLink-on-a-Raspberry-Pi
# ---------------------------------------------------------------------------


class TestBadApiKeyOnRaspberryPiPrusaLink:
    """An MK3S running PrusaLink on a Pi answers a wrong or empty API key with
    HTTP 403 and the body ``Bad X-Api-Key.``, not 401.  That is an authentication
    failure and has to be said as one: the key is made in PrusaLink's web
    page, not on the printer's screen, and is empty until someone makes it.
    """

    @staticmethod
    def _bad_key() -> MagicMock:
        resp = _mock_response(status_code=403, ok=False)
        resp.text = "Bad X-Api-Key."
        return resp

    def test_bad_key_is_reported_as_an_authentication_failure(self):
        a = _adapter()
        with (
            patch.object(a._session, "request", return_value=self._bad_key()),
            pytest.raises(PrinterError) as exc_info,
        ):
            a._request("GET", "/api/v1/status")

        message = str(exc_info.value)
        assert "refused the API key" in message
        assert "API key" in message
        assert "web page" in message
        assert "permissions" not in message
        assert "storage" not in message

    def test_bad_key_on_a_files_endpoint_is_not_a_storage_problem(self):
        a = _adapter()
        with (
            patch.object(a._session, "request", return_value=self._bad_key()),
            pytest.raises(PrinterError) as exc_info,
        ):
            a._request("POST", "/api/v1/files/usb/WHISTL~1.GCO")

        message = str(exc_info.value)
        assert "short name" not in message
        assert "refused the API key" in message

    def test_list_files_does_not_fall_back_across_roots_on_a_bad_key(self):
        a = _adapter()
        with (
            patch.object(a._session, "request", side_effect=[self._bad_key(), self._bad_key()]) as req,
            pytest.raises(PrinterError) as exc_info,
        ):
            a.list_files()

        assert "refused the API key" in str(exc_info.value)
        assert "storage roots" not in str(exc_info.value)
        assert req.call_count == 1, "a refused key is the same on every root; stop at the first"


class TestReadMachineIdentity:
    """``/api/v1/info`` ``serial`` is the printer's own serial."""

    def test_serial_is_read_from_info(self):
        a = _adapter()
        resp = _mock_response(json_data={"serial": "CZPX4720X004XC34242", "nozzle_diameter": 0.4})
        with patch.object(a._session, "request", return_value=resp) as req:
            identity = a.read_machine_identity()
        assert identity is not None
        assert identity.value == "CZPX4720X004XC34242"
        assert identity.source == "prusalink_info.serial"
        assert identity.kind == "printer_serial"
        assert req.call_args[0][1].endswith("/api/v1/info")

    def test_info_without_a_serial_is_none(self):
        a = _adapter()
        resp = _mock_response(json_data={"nozzle_diameter": 0.4, "serial": ""})
        with patch.object(a._session, "request", return_value=resp):
            assert a.read_machine_identity() is None

    def test_an_unreachable_printer_is_none_not_an_error(self):
        a = _adapter()
        with patch.object(a._session, "request", side_effect=requests.ConnectionError("down")):
            assert a.read_machine_identity() is None
