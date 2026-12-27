"""A picture from a printer's camera is read within a bound, from every address the printer names.

A camera's video address answers with a stream that never ends.  Kiln takes
a still picture as that stream's first whole frame and stops reading; it never
reads the answer to its end.  These run the real adapters against stand-in
answers: no printer, no network.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from typing import Any
from unittest import mock

import pytest
import requests

from kiln.printers.base import PrinterError, picture_from_answer
from kiln.printers.moonraker import MoonrakerAdapter

JPEG = b"\xff\xd8\xff\xe0" + b"frame" * 40 + b"\xff\xd9"
_STREAM_TYPE = "multipart/x-mixed-replace; boundary=frame"


class _Answer:
    """A camera's HTTP answer: endless video frames, endless bytes with no picture, or one still."""

    ok = True
    status_code = 200

    def __init__(self, kind: str = "frames") -> None:
        self.kind = kind
        self.headers = {"Content-Type": "image/jpeg" if kind == "still" else _STREAM_TYPE}
        self.closed = False

    def iter_content(self, _size: int) -> Iterator[bytes]:
        if self.kind == "still":
            yield JPEG
            return
        while True:
            if self.kind == "frames":
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + JPEG + b"\r\n"
            else:
                yield b"\x00" * 8192

    @property
    def content(self) -> bytes:
        if self.kind == "still":
            return JPEG
        raise AssertionError("a video stream was read to its end")

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> _Answer:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def _klipper(
    webcams: list[dict[str, Any]], *, unlisted: str | None = None, api_key: str | None = None
) -> MoonrakerAdapter:
    adapter = MoonrakerAdapter(host="http://192.0.2.7:7125", api_key=api_key, unlisted_camera=unlisted)

    def _get_json(path: str, **_kwargs: Any) -> dict[str, Any]:
        if path == "/server/webcams/list":
            return {"result": {"webcams": webcams}}
        raise PrinterError("not served here")

    adapter._get_json = _get_json  # type: ignore[method-assign]
    return adapter


class TestTheSharedReader:
    def test_a_video_stream_gives_its_first_frame(self) -> None:
        assert picture_from_answer(_Answer().iter_content(8192), _STREAM_TYPE) == JPEG

    def test_a_stream_with_no_picture_stops_at_the_bound(self) -> None:
        assert picture_from_answer(_Answer("noise").iter_content(8192), _STREAM_TYPE, max_bytes=100_000) is None

    def test_an_answer_that_never_ends_is_not_read_to_its_end(self) -> None:
        assert picture_from_answer(_Answer("noise").iter_content(8192), "image/jpeg", max_bytes=100_000) is None

    def test_one_still_is_read_whole(self) -> None:
        assert picture_from_answer(_Answer("still").iter_content(8192), "image/jpeg") == JPEG


class TestAKlipperPrinter:
    def test_a_camera_listed_with_only_a_video_address_gives_its_first_frame(self) -> None:
        adapter = _klipper([{"name": "cam", "stream_url": "/webcam/?action=stream", "snapshot_url": ""}])
        answer = _Answer()
        with mock.patch.object(adapter._camera_session, "send", return_value=answer) as get:
            assert adapter.get_snapshot() == JPEG
        assert get.call_args.args[0].url == "http://192.0.2.7/webcam/?action=stream"
        assert answer.closed

    def test_a_video_address_with_no_picture_is_refused_in_words(self) -> None:
        adapter = _klipper([{"name": "cam", "stream_url": "/webcam/?action=stream"}])
        with (
            mock.patch.object(adapter._camera_session, "send", return_value=_Answer("noise")),
            mock.patch("kiln.printers.moonraker.picture_from_answer", lambda c, t: picture_from_answer(c, t, max_bytes=100_000)),
            pytest.raises(PrinterError, match="sent no picture in time"),
        ):
            adapter.get_snapshot()

    def test_a_listed_still_address_is_still_read(self) -> None:
        adapter = _klipper([{"name": "cam", "snapshot_url": "/webcam/?action=snapshot", "stream_url": "/webcam/?action=stream"}])
        with mock.patch.object(adapter._camera_session, "send", return_value=_Answer("still")) as get:
            assert adapter.get_snapshot() == JPEG
        assert get.call_args.args[0].url == "http://192.0.2.7/webcam/?action=snapshot"

    def test_with_no_camera_listed_the_printers_own_video_address_is_read(self) -> None:
        own = "http://192.0.2.7:8080/?action=stream"
        adapter = _klipper([], unlisted=own)
        with mock.patch.object(adapter._camera_session, "send", return_value=_Answer()) as get:
            assert adapter.get_snapshot() == JPEG
            assert adapter.get_stream_url() == own
        assert all(call.args[0].url == own for call in get.call_args_list)

    def test_an_own_video_address_that_does_not_answer_is_no_camera(self) -> None:
        adapter = _klipper([], unlisted="http://192.0.2.7:8080/?action=stream")
        with mock.patch.object(adapter._camera_session, "send", side_effect=requests.ConnectionError("refused")):
            assert adapter.get_stream_url() is None
            with pytest.raises(PrinterError, match="No webcams configured"):
                adapter.get_snapshot()

    def test_a_printer_with_no_own_video_address_asks_nothing_more(self) -> None:
        adapter = _klipper([])
        with mock.patch.object(adapter._session, "send") as keyed, mock.patch.object(adapter._camera_session, "send") as plain:
            assert adapter.get_stream_url() is None
            with pytest.raises(PrinterError, match="No webcams configured"):
                adapter.get_snapshot()
        keyed.assert_not_called()
        plain.assert_not_called()

    def test_the_api_key_never_leaves_moonrakers_own_origin(self) -> None:
        own = "http://192.0.2.7:8080/?action=stream"
        adapter = _klipper([], unlisted=own, api_key="moonraker-key")
        with (
            mock.patch.object(adapter._session, "send") as keyed,
            mock.patch.object(adapter._camera_session, "send", return_value=_Answer()) as plain,
        ):
            assert adapter.get_snapshot() == JPEG
        keyed.assert_not_called()
        assert plain.call_args.args[0].url == own
        assert "X-Api-Key" not in plain.call_args.args[0].headers
        assert "X-Api-Key" not in adapter._camera_session.headers

    def test_the_api_key_goes_only_to_moonrakers_own_origin(self) -> None:
        adapter = _klipper([{"name": "cam", "snapshot_url": "/webcam/?action=snapshot"}], api_key="moonraker-key")
        with mock.patch.object(adapter._camera_session, "send", side_effect=[requests.ConnectionError("refused"), _Answer("still")]) as send:
            assert adapter.get_snapshot() == JPEG
        frontend, sent = (call.args[0] for call in send.call_args_list)
        assert frontend.url == "http://192.0.2.7/webcam/?action=snapshot"
        assert "X-Api-Key" not in frontend.headers
        assert sent.url == "http://192.0.2.7:7125/webcam/?action=snapshot"
        assert sent.headers.get("X-Api-Key") == "moonraker-key"

    def test_an_address_that_only_looks_like_moonraker_gets_no_key(self) -> None:
        tricked = "http://camera.example\\@192.0.2.7:7125/webcam"
        adapter = _klipper([{"name": "cam", "snapshot_url": tricked}], api_key="moonraker-key")
        with mock.patch.object(adapter._camera_session, "send", return_value=_Answer("still")) as send:
            adapter.get_snapshot()
        sent = send.call_args.args[0]
        assert sent.url.startswith("http://camera.example/")
        assert "X-Api-Key" not in sent.headers

    def test_a_camera_redirect_to_another_machine_is_never_followed(self) -> None:
        listed = "http://192.0.2.7:8080/?action=snapshot"
        adapter = _klipper([{"name": "cam", "snapshot_url": listed}])
        moved = _Answer("still")
        moved.is_redirect = True  # type: ignore[attr-defined]
        moved.headers = {"Location": "http://203.0.113.9/elsewhere"}
        with (
            mock.patch.object(adapter._camera_session, "send", return_value=moved) as get,
            pytest.raises(PrinterError, match="another machine"),
        ):
            adapter.get_snapshot()
        assert [call.args[0].url for call in get.call_args_list] == [listed]
        assert get.call_args.kwargs["allow_redirects"] is False

    def test_a_camera_redirect_within_its_own_origin_is_followed(self) -> None:
        adapter = _klipper([{"name": "cam", "snapshot_url": "http://192.0.2.7:8080/webcam"}])
        moved = _Answer("still")
        moved.is_redirect = True  # type: ignore[attr-defined]
        moved.headers = {"Location": "/webcam/?action=snapshot"}
        with mock.patch.object(adapter._camera_session, "send", side_effect=[moved, _Answer("still")]) as get:
            assert adapter.get_snapshot() == JPEG
        assert [call.args[0].url for call in get.call_args_list] == [
            "http://192.0.2.7:8080/webcam",
            "http://192.0.2.7:8080/webcam/?action=snapshot",
        ]


class TestACrealityPrinter:
    def _adapter(self) -> Any:
        from kiln.printers.creality import CrealityAdapter

        ok = mock.MagicMock(ok=True, status_code=200)
        ok.json.return_value = {"result": {"klippy_state": "ready"}}
        with mock.patch("kiln.printers.creality.requests.get", return_value=ok):
            return CrealityAdapter("192.0.2.9", timeout=5, retries=1)

    def test_with_no_camera_listed_its_own_camera_port_gives_the_picture(self) -> None:
        adapter = self._adapter()
        backend = adapter._backend
        backend._get_json = lambda path, **_kw: (  # type: ignore[method-assign]
            {"result": {"webcams": []}} if path == "/server/webcams/list" else (_ for _ in ()).throw(PrinterError("no"))
        )
        with mock.patch.object(backend._camera_session, "send", return_value=_Answer()) as get:
            assert adapter.get_snapshot() == JPEG
        assert get.call_args.args[0].url == "http://192.0.2.9:8080/?action=stream"


class TestAnElegooPrinter:
    def _adapter(self, status: dict[str, Any], video: dict[str, Any]) -> Any:
        from kiln.printers.elegoo import ElegooAdapter

        adapter = ElegooAdapter(host="192.0.2.50", mainboard_id="ABCD1234ABCD1234", timeout=2)
        adapter._last_status = dict(status)
        adapter._send_command = lambda cmd, data=None, **_kw: {"Data": video} if cmd == 386 else {}  # type: ignore[method-assign]
        return adapter

    _CAMERA = {"CameraStatus": 1, "Capabilities": ["FILE_TRANSFER", "PRINT_CONTROL", "VIDEO_STREAM"]}

    def test_the_picture_is_the_first_frame_of_the_video_address_it_names(self) -> None:
        adapter = self._adapter(self._CAMERA, {"Ack": 0, "VideoUrl": "192.0.2.50:3031/video"})
        answer = _Answer()
        with mock.patch.object(adapter._camera_session, "send", return_value=answer) as get:
            assert adapter.get_snapshot() == JPEG
        assert get.call_args.args[0].url == "http://192.0.2.50:3031/video"
        assert answer.closed

    def test_it_has_a_camera_only_when_it_says_so(self) -> None:
        assert self._adapter(self._CAMERA, {}).capabilities.can_snapshot is True
        assert self._adapter({"CameraStatus": 0, "Capabilities": ["VIDEO_STREAM"]}, {}).capabilities.can_snapshot is False
        assert self._adapter({"CameraStatus": 1, "Capabilities": ["FILE_TRANSFER"]}, {}).capabilities.can_snapshot is False

    def test_a_refused_video_request_is_said(self) -> None:
        adapter = self._adapter(self._CAMERA, {"Ack": 2})
        with pytest.raises(PrinterError, match="no camera fitted"):
            adapter.get_snapshot()

    def test_a_video_address_on_another_machine_is_never_opened(self) -> None:
        adapter = self._adapter(self._CAMERA, {"Ack": 0, "VideoUrl": "192.0.2.99:3031/video"})
        with (
            mock.patch.object(adapter._camera_session, "send") as get,
            pytest.raises(PrinterError, match="on another machine"),
        ):
            adapter.get_snapshot()
        get.assert_not_called()
        assert adapter.get_stream_url() is None

    def test_an_address_that_only_looks_like_the_printer_is_never_opened(self) -> None:
        adapter = self._adapter(self._CAMERA, {"Ack": 0, "VideoUrl": "camera.example\\@192.0.2.50:3031/video"})
        assert adapter.get_stream_url() is None
        with (
            mock.patch.object(adapter._camera_session, "send") as get,
            pytest.raises(PrinterError, match="on another machine"),
        ):
            adapter.get_snapshot()
        get.assert_not_called()

    def test_a_name_the_printer_gives_is_never_looked_up(self) -> None:
        adapter = self._adapter(self._CAMERA, {"Ack": 0, "VideoUrl": "camera.example:3031/video"})
        with (
            mock.patch("kiln.printers.elegoo.socket.getaddrinfo") as lookup,
            mock.patch.object(adapter._camera_session, "send") as get,
            pytest.raises(PrinterError, match="on another machine"),
        ):
            adapter.get_snapshot()
        lookup.assert_not_called()
        get.assert_not_called()

    def test_the_address_its_own_name_resolves_to_is_its_own(self) -> None:
        from kiln.printers.elegoo import ElegooAdapter

        adapter = ElegooAdapter(host="centauri.local", mainboard_id="ABCD1234ABCD1234", timeout=2)
        adapter._last_status = dict(self._CAMERA)
        video = {"Ack": 0, "VideoUrl": "192.0.2.50:3031/video"}
        adapter._send_command = lambda cmd, data=None, **_kw: {"Data": video} if cmd == 386 else {}  # type: ignore[method-assign]
        resolved = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.50", 0))]
        with (
            mock.patch("kiln.printers.elegoo.socket.getaddrinfo", return_value=resolved) as lookup,
            mock.patch.object(adapter._camera_session, "send", return_value=_Answer()),
        ):
            assert adapter.get_snapshot() == JPEG
        assert {call.args[0] for call in lookup.call_args_list} == {"centauri.local"}

    def test_a_video_address_kiln_cannot_read_is_refused_in_words(self) -> None:
        adapter = self._adapter(self._CAMERA, {"Ack": 0, "VideoUrl": "rtsp://192.0.2.50/live"})
        with (
            mock.patch.object(adapter._camera_session, "send") as get,
            pytest.raises(PrinterError, match="in a form Kiln does not read"),
        ):
            adapter.get_snapshot()
        get.assert_not_called()
