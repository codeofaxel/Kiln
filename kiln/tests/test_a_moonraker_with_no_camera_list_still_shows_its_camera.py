"""A Moonraker that keeps no webcam list (it answers the list with a 404) is
read as one with none listed: Kiln goes on to the printer's own camera, and
says there is no camera only when there is none."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from kiln.printers.base import NO_WEBCAM, CameraStreamError, PrinterError
from kiln.printers.moonraker import MoonrakerAdapter

_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"


@contextlib.contextmanager
def _printer(list_status: int) -> Iterator[str]:
    """A printer whose webcam list answers *list_status*, with live video at /video."""

    class _Answers(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path.startswith("/video"):
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + _JPEG + b"\r\n--frame--\r\n")
                return
            self.send_response(list_status if self.path.startswith("/server/webcams/list") else 404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Answers)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def test_its_own_camera_is_shown_when_the_list_is_not_there() -> None:
    with _printer(404) as host:
        adapter = MoonrakerAdapter(host=host, timeout=2, retries=1, unlisted_camera=f"{host}/video")
        assert adapter.get_snapshot() == _JPEG
        assert adapter.get_stream_url() == f"{host}/video"


def test_with_no_camera_at_all_it_says_so_and_never_names_a_file() -> None:
    with _printer(404) as host:
        adapter = MoonrakerAdapter(host=host, timeout=2, retries=1)
        with pytest.raises(CameraStreamError) as raised:
            adapter.get_snapshot()
    assert raised.value.code == NO_WEBCAM
    assert "file" not in str(raised.value).lower()


def test_a_list_the_printer_refuses_is_still_a_failure() -> None:
    with _printer(403) as host:
        adapter = MoonrakerAdapter(host=host, timeout=2, retries=1, unlisted_camera=f"{host}/video")
        with pytest.raises(PrinterError) as raised:
            adapter.get_snapshot()
    assert raised.value.code != NO_WEBCAM
