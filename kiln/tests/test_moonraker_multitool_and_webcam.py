"""Moonraker: active tool on multi-tool printers and webcam URL resolution."""

from __future__ import annotations

import io
from typing import Any
from unittest import mock

import pytest
import requests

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

    def test_push_cache_leaves_another_tool_to_a_poll(self) -> None:
        a = self._with_cache(
            {
                "extruder": {"temperature": 23.0, "target": 0.0},
                "toolhead": {"extruder": "extruder1"},
                "print_stats": {"state": "printing"},
            }
        )
        assert a._state_from_push_cache() is None


def _resp(status: int = 200, content: bytes = b"", **headers: str) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.raw = io.BytesIO(content)
    r.headers.update({name.replace("_", "-"): value for name, value in headers.items()})
    return r


class TestWebcamUrls:
    FRONTEND = "http://klipper.local/webcam/snapshot.jpg"
    API = f"{HOST}/webcam/snapshot.jpg"

    def _cams(self, **cam: str) -> dict[str, Any]:
        return {"result": {"webcams": [cam]}}

    def _snapshot(self, *answers: Any, address: str = "/webcam/snapshot.jpg") -> tuple[bytes | None, list[Any]]:
        """The picture taken with *answers* in turn, and the requests sent, on a printer with an API key."""
        a = MoonrakerAdapter(host=HOST, api_key="secret-key", timeout=5, retries=1)
        with (
            mock.patch.object(a, "_get_json", return_value=self._cams(snapshot_url=address)),
            mock.patch.object(a._session, "send") as keyed,
            mock.patch.object(a._camera_session, "send", side_effect=list(answers)) as send,
        ):
            picture = a.get_snapshot()
        keyed.assert_not_called()
        return picture, [c.args[0] for c in send.call_args_list]

    def test_relative_snapshot_tries_frontend_origin_first(self) -> None:
        picture, sent = self._snapshot(_resp(content=JPEG))
        assert picture == JPEG
        assert [r.url for r in sent] == [self.FRONTEND]

    @pytest.mark.parametrize(
        "frontend",
        [
            pytest.param(_resp(404), id="not found"),
            pytest.param(requests.ConnectionError("x"), id="no connection"),
            pytest.param(_resp(content=b"<!DOCTYPE html><html></html>", Content_Type="text/html"), id="html page"),
            pytest.param(_resp(), id="empty"),
        ],
    )
    def test_relative_snapshot_falls_back_to_api_host(self, frontend: Any) -> None:
        picture, sent = self._snapshot(frontend, _resp(content=JPEG))
        assert picture == JPEG
        assert [r.url for r in sent] == [self.FRONTEND, self.API]

    def test_the_api_key_goes_to_moonraker_only(self) -> None:
        _, (frontend, api) = self._snapshot(_resp(404), _resp(content=JPEG))
        assert "X-Api-Key" not in frontend.headers
        assert "secret-key" not in str(frontend.headers)
        assert api.headers["X-Api-Key"] == "secret-key"

    def test_the_api_key_stays_home_when_the_frontend_redirects(self) -> None:
        moved = _resp(302, Location=self.API)
        picture, sent = self._snapshot(moved, _resp(content=JPEG))
        assert picture == JPEG
        assert [r.url for r in sent] == [self.FRONTEND, self.API]
        assert "X-Api-Key" not in sent[0].headers

    def test_the_api_key_does_not_go_to_an_absolute_address(self) -> None:
        picture, sent = self._snapshot(_resp(content=JPEG), address="http://camera.local/snap.jpg")
        assert picture == JPEG
        assert [r.url for r in sent] == ["http://camera.local/snap.jpg"]
        assert "X-Api-Key" not in sent[0].headers

    def test_relative_stream_url_uses_frontend_origin(self) -> None:
        a = _adapter()
        with mock.patch.object(a, "_get_json", return_value=self._cams(stream_url="/webcam/?action=stream")):
            assert a.get_stream_url() == "http://klipper.local/webcam/?action=stream"
