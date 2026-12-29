"""A printer Kiln finds on the network has a camera Kiln can read, at the address Kiln saves for it.

Kiln's search saves a printer at the port it answered on.  Each printer here is
set up the way its maker sets one up, camera included, and is saved and opened
by Kiln's own code; nothing past the network is replaced.  A new kind of
address the search learns to save needs its printer here.
"""

from __future__ import annotations

import io
import json
import time
from collections.abc import Callable
from email.utils import formatdate
from typing import Any

import pytest
import requests

from kiln.discovery import _PROBE_TARGETS, DiscoveredPrinter

JPEG = b"\xff\xd8\xff\xe0" + b"frame" * 40 + b"\xff\xd9"
Port = Callable[[str], requests.Response]


def answer(body: Any = b"", kind: str = "application/json", status: int = 200) -> requests.Response:
    said = requests.Response()
    said.status_code = status
    said.headers["Content-Type"] = kind
    said.raw = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
    return said


def serving(*places: tuple[str, Any], page: bool = False) -> Port:
    """A port that serves *places* (a path, and an answer or JSON for it), and else its web page or a 404."""

    def port(path: str) -> requests.Response:
        for prefix, what in places:
            if path.startswith(prefix):
                return what() if callable(what) else answer(what)
        return answer(b"<!doctype html><title>Printer</title>", "text/html") if page else answer({"error": "Not Found"}, status=404)

    return port


def picture() -> requests.Response:
    said = answer(JPEG, "image/jpeg")
    now = time.time()
    for stamp, at in (("Last-Modified", now), ("Date", now), ("Expires", now + 11)):
        said.headers[stamp] = formatdate(at, usegmt=True)
    return said


def video() -> requests.Response:
    part = b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + JPEG + b"\r\n"
    return answer(part, "multipart/x-mixed-replace; boundary=frame")


def camera(at: str = "") -> tuple[tuple[str, Any], ...]:
    return (f"{at}/?action=snapshot", picture), (f"{at}/?action=stream", video)


KLIPPER = (
    ("/server/webcams/list", {"result": {"webcams": [
        {"name": "cam", "snapshot_url": "/webcam/?action=snapshot", "stream_url": "/webcam/?action=stream"},
    ]}}),
    ("/server/info", {"result": {"klippy_state": "ready"}}),
)
#: The page a Creality printer keeps on the usual web port.
CREALITY = serving(("/info", {"mac": "FCEE28000A1B", "model": "F005", "version": "1.0.0"}))
PRUSA = (
    ("/api/v1/cameras/snap", picture),
    ("/api/v1/cameras", {"camera_list": [{"camera_id": "a", "connected": True}]}),
)


def octoprint(stream: str, snapshot: str) -> tuple[str, Any]:
    return "/api/settings", {"webcam": {"webcamEnabled": True, "streamUrl": stream, "snapshotUrl": snapshot}}


#: What each printer has on its ports, by the kind and port Kiln's search finds it at.
SET_UP: dict[tuple[str, int], dict[int, Port]] = {
    # OctoPi: OctoPrint and the camera behind one page.
    ("octoprint", 80): {
        80: serving(octoprint("/webcam/?action=stream", "http://127.0.0.1:8080/?action=snapshot"), *camera("/webcam"), page=True),
    },
    # OctoPrint run by itself, with the camera on its own port, as its settings say.
    ("octoprint", 5000): {
        5000: serving(octoprint("http://printer.local:8080/?action=stream", "http://127.0.0.1:8080/?action=snapshot")),
        8080: serving(*camera()),
    },
    # MainsailOS and FluiddPI: Moonraker on its own port, the page and camera at the usual one.
    ("moonraker", 7125): {7125: serving(*KLIPPER), 80: serving(*KLIPPER, *camera("/webcam"), page=True)},
    ("moonraker", 80): {80: serving(*KLIPPER, *camera("/webcam"), page=True)},
    ("moonraker", 4408): {4408: serving(*KLIPPER, *camera("/webcam"), page=True), 7125: serving(*KLIPPER)},
    # A Creality: the same service, with its page and camera on their own port.
    ("creality", 7125): {
        7125: serving(*KLIPPER), 4408: serving(*KLIPPER, *camera("/webcam"), page=True), 80: CREALITY,
    },
    ("creality", 4408): {4408: serving(*KLIPPER, *camera("/webcam"), page=True), 80: CREALITY},
    ("creality", 80): {80: serving(*KLIPPER, *camera("/webcam"), page=True)},
    ("prusalink", 80): {80: serving(*PRUSA)},
    ("prusalink", 8080): {8080: serving(*PRUSA)},
}
#: The printers whose camera is not at a web address Kiln works out from the saved one.
ITS_OWN_WAY = {
    "bambu": "a fixed camera port of its own",
    "elegoo": "the printer names its video address over its own connection",
    "duet": "Kiln reads no camera from it",
}


def test_every_address_kilns_search_saves_has_its_printer_here() -> None:
    found_at = {(kind, port) for port, _path, _key, kind in _PROBE_TARGETS if kind not in ITS_OWN_WAY}
    # A Klipper printer that says it is a Creality is saved as one, at the port it answered on.
    found_at |= {("creality", port) for kind, port in found_at if kind == "moonraker"}
    assert found_at == set(SET_UP)


@pytest.fixture
def saved(tmp_path, monkeypatch) -> Callable[[str, int], Any]:
    """``saved(kind, port)``: the printer Kiln's search found there, saved and opened as Kiln does."""
    from kiln.cli.config import load_printer_config, save_printer
    from kiln.cli.main import _make_adapter

    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: tmp_path / "config.yaml")
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)

    def make(kind: str, port: int) -> Any:
        ports = SET_UP[kind, port]

        def send(_session: Any, asked: Any, **_kw: Any) -> requests.Response:
            _scheme, _, where, path = asked.url.split("/", 3)
            host, _, on = where.partition(":")
            if host != "printer.local" or int(on or 80) not in ports:
                raise requests.ConnectionError(f"nothing answers at {where}")
            return ports[int(on or 80)](f"/{path}")

        monkeypatch.setattr(requests.Session, "send", send)
        found = DiscoveredPrinter(host="printer.local", port=port, printer_type=kind)
        save_printer("found", kind, found.address, api_key="key")
        return _make_adapter(load_printer_config("found"))

    return make


@pytest.mark.parametrize(("kind", "port"), sorted(SET_UP))
def test_its_picture_is_read(kind: str, port: int, saved: Callable[[str, int], Any]) -> None:
    printer = saved(kind, port)
    assert printer.get_snapshot() == JPEG
    assert printer.get_snapshot() == JPEG, "and again"


@pytest.mark.parametrize(("kind", "port"), sorted(key for key in SET_UP if key[0] != "prusalink"))
def test_its_video_address_answers_with_video(kind: str, port: int, saved: Callable[[str, int], Any]) -> None:
    address = saved(kind, port).get_stream_url()
    assert requests.get(address, timeout=5).headers["Content-Type"].startswith("multipart/"), address


def test_a_camera_octoprint_is_pointed_away_from_is_left_for_the_new_one(saved, monkeypatch) -> None:
    from kiln.printers import octoprint as adapter_module

    another = JPEG.replace(b"frame", b"other")
    placed_at = {"port": 8080}
    monkeypatch.setitem(SET_UP, ("octoprint", 5000), {
        5000: lambda path: serving(octoprint("", f"http://127.0.0.1:{placed_at['port']}/?action=snapshot"))(path),
        8080: serving(*camera()), 8081: serving(("/?action=snapshot", lambda: answer(another, "image/jpeg"))),
    })
    printer = saved("octoprint", 5000)
    assert printer.get_snapshot() == JPEG
    placed_at["port"] = 8081
    now = time.monotonic()
    monkeypatch.setattr(adapter_module.time, "monotonic", lambda: now + 301.0)
    assert printer.get_snapshot() == another, "the old camera still answers, and is not the one OctoPrint shows"
