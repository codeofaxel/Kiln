"""Moonraker: active tool on multi-tool printers and webcam URL resolution."""

from __future__ import annotations

from typing import Any
from unittest import mock

from kiln.printers.moonraker import MoonrakerAdapter

HOST = "http://klipper.local:7125"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32 + b"\xff\xd9"


def _adapter() -> MoonrakerAdapter:
    return MoonrakerAdapter(host=HOST, timeout=5, retries=1)


def _router(active: Any, queried: list[dict[str, Any]]):
    def fake(path: str, **kwargs: Any) -> dict[str, Any]:
        params = kwargs.get("params") or {}
        queried.append(params)
        if path == "/printer/info":
            return {"result": {"state": "ready"}}
        if "extruder1" in params:
            return {"result": {"status": {"extruder1": {"temperature": 220.0, "target": 220.0}}}}
        return {
            "result": {
                "status": {
                    "extruder": {"temperature": 23.0, "target": 0.0},
                    "toolhead": {"extruder": active},
                    "heater_bed": {"temperature": 60.0, "target": 60.0},
                    "print_stats": {"state": "printing"},
                }
            }
        }

    return fake


class TestActiveTool:
    def test_single_tool_unchanged(self) -> None:
        a = _adapter()
        queried: list[dict[str, Any]] = []
        with mock.patch.object(a, "_get_json", side_effect=_router("extruder", queried)):
            state = a._read_state()
        assert state.tool_temp_actual == 23.0
        assert state.tool_temp_target == 0.0
        assert not any("extruder1" in q for q in queried)

    def test_multi_tool_reads_active_extruder(self) -> None:
        a = _adapter()
        with mock.patch.object(a, "_get_json", side_effect=_router("extruder1", [])):
            state = a._read_state()
        assert state.tool_temp_actual == 220.0
        assert state.tool_temp_target == 220.0

    def test_multi_tool_query_failure_falls_back(self) -> None:
        from kiln.printers.base import PrinterError

        inner = _router("extruder1", [])

        def fake(path: str, **kwargs: Any) -> dict[str, Any]:
            if "extruder1" in (kwargs.get("params") or {}):
                raise PrinterError("boom")
            return inner(path, **kwargs)

        a = _adapter()
        with mock.patch.object(a, "_get_json", side_effect=fake):
            state = a._read_state()
        assert state.tool_temp_actual == 23.0

    def test_subscribe_includes_toolhead(self) -> None:
        from kiln.printers.moonraker import MoonrakerWebSocketMonitor

        assert MoonrakerWebSocketMonitor._SUBSCRIBE_OBJECTS["toolhead"] == ["extruder"]

    def _with_cache(self, cache: dict[str, Any]) -> MoonrakerAdapter:
        a = _adapter()
        ws = mock.Mock()
        ws.connected = True
        ws.get_cached_state.return_value = cache
        ws.get_print_state_age.return_value = 1.0
        a._ws_monitor = ws
        return a

    def test_push_cache_uses_active_tool(self) -> None:
        a = self._with_cache(
            {
                "extruder": {"temperature": 23.0, "target": 0.0},
                "extruder1": {"temperature": 220.0, "target": 220.0},
                "toolhead": {"extruder": "extruder1"},
                "print_stats": {"state": "printing"},
            }
        )
        state = a._state_from_push_cache()
        assert state is not None
        assert state.tool_temp_actual == 220.0

    def test_push_cache_missing_active_tool_returns_none(self) -> None:
        a = self._with_cache(
            {
                "extruder": {"temperature": 23.0, "target": 0.0},
                "toolhead": {"extruder": "extruder1"},
                "print_stats": {"state": "printing"},
            }
        )
        assert a._state_from_push_cache() is None


def _resp(ok: bool, status: int = 200, content: bytes = b"") -> mock.Mock:
    r = mock.Mock()
    r.ok = ok
    r.status_code = status
    r.content = content
    return r


class TestWebcamUrls:
    def _cams(self, **cam: str) -> dict[str, Any]:
        return {"result": {"webcams": [cam]}}

    def test_relative_snapshot_tries_frontend_origin_first(self) -> None:
        a = _adapter()
        with (
            mock.patch.object(a, "_get_json", return_value=self._cams(snapshot_url="/webcam/snapshot.jpg")),
            mock.patch.object(a._session, "get", return_value=_resp(True, content=JPEG)) as get,
        ):
            assert a.get_snapshot() == JPEG
        assert get.call_count == 1
        assert get.call_args[0][0] == "http://klipper.local/webcam/snapshot.jpg"

    def test_relative_snapshot_falls_back_to_api_host(self) -> None:
        a = _adapter()
        with (
            mock.patch.object(a, "_get_json", return_value=self._cams(snapshot_url="/webcam/snapshot.jpg")),
            mock.patch.object(a._session, "get", side_effect=[_resp(False, 404), _resp(True, content=JPEG)]) as get,
        ):
            assert a.get_snapshot() == JPEG
        urls = [c[0][0] for c in get.call_args_list]
        assert urls == [
            "http://klipper.local/webcam/snapshot.jpg",
            f"{HOST}/webcam/snapshot.jpg",
        ]

    def test_relative_snapshot_falls_back_on_connection_error(self) -> None:
        from requests.exceptions import ConnectionError as ReqConnectionError

        a = _adapter()
        with (
            mock.patch.object(a, "_get_json", return_value=self._cams(snapshot_url="/webcam/snapshot.jpg")),
            mock.patch.object(
                a._session, "get", side_effect=[ReqConnectionError("x"), _resp(True, content=JPEG)]
            ) as get,
        ):
            assert a.get_snapshot() == JPEG
        assert get.call_count == 2

    def test_relative_snapshot_falls_back_on_html_page(self) -> None:
        html = _resp(True, content=b"<!DOCTYPE html><html></html>")
        html.headers = {"Content-Type": "text/html"}
        a = _adapter()
        with (
            mock.patch.object(a, "_get_json", return_value=self._cams(snapshot_url="/webcam/snapshot.jpg")),
            mock.patch.object(a._session, "get", side_effect=[html, _resp(True, content=JPEG)]) as get,
        ):
            assert a.get_snapshot() == JPEG
        assert get.call_args[0][0] == f"{HOST}/webcam/snapshot.jpg"
        assert get.call_count == 2

    def test_relative_stream_url_uses_frontend_origin(self) -> None:
        a = _adapter()
        with mock.patch.object(a, "_get_json", return_value=self._cams(stream_url="/webcam/?action=stream")):
            assert a.get_stream_url() == "http://klipper.local/webcam/?action=stream"
