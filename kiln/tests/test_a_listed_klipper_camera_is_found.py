"""A camera a Klipper printer lists is asked for where the printer serves it.

Moonraker lists a camera's address from the printer's side, and that address
often names no machine (``/webcam/?action=snapshot``).  Such an address is on
the printer at its web page's port, never at the port Moonraker answers on.
Each printer here is a set of ports with what each one answers; a port with
no answer refuses the connection, as a printer's closed port does.
"""

from __future__ import annotations

import socket
from collections.abc import Iterator
from typing import Any

import pytest
import requests

from kiln.printers.base import CAMERA_REFUSED, CAMERA_UNREACHABLE, CameraStreamError, PrinterError, camera_request
from kiln.printers.camera_places import from_here
from kiln.printers.creality import CrealityAdapter
from kiln.printers.moonraker import MoonrakerAdapter

JPEG = b"\xff\xd8\xff\xe0" + b"frame" * 40 + b"\xff\xd9"
VIDEO = "multipart/x-mixed-replace; boundary=frame"
SNAPSHOT, STREAM = "/webcam/?action=snapshot", "/webcam/?action=stream"
MAINSAIL = [{"name": "cam", "snapshot_url": SNAPSHOT, "stream_url": STREAM}]


@pytest.fixture(autouse=True)
def looked_up(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """The addresses names are looked up as: another machine's, unless a test says otherwise."""
    addresses: dict[str, str] = {}

    def look_up(host: str, *_a: Any, **_k: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_DGRAM, 0, "", (addresses.get(host, "192.0.2.77"), 0))]

    monkeypatch.setattr(socket, "getaddrinfo", look_up)
    return addresses


class Answer:
    is_redirect = False

    def __init__(self, status: int = 200, body: bytes = JPEG, content_type: str = "image/jpeg") -> None:
        self.status_code, self.ok = status, status < 400
        self.body, self.headers = body, {"Content-Type": content_type}

    def iter_content(self, _size: int) -> Iterator[bytes]:
        yield self.body

    def close(self) -> None: ...

    def __enter__(self) -> Answer:
        return self

    def __exit__(self, *_exc: Any) -> None: ...


PICTURE = Answer()
WEB_PAGE = Answer(body=b"<!doctype html><title>Printer</title>", content_type="text/html")
NOT_FOUND = Answer(404, b'{"error": "Not Found"}', "application/json")
BAD_GATEWAY = Answer(502, b"<html>502 Bad Gateway</html>", "text/html")


def video() -> Answer:
    return Answer(body=b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + JPEG + b"\r\n", content_type=VIDEO)


class Printer:
    """What answers at each ``host:port`` of a printer; anything else refuses the connection."""

    def __init__(self, adapter: Any, ports: dict[str, Answer], webcams: list[dict[str, Any]] = MAINSAIL) -> None:
        self.ports, self.asked, self.keys = ports, [], {}
        self.adapter = adapter
        link = getattr(adapter, "_backend", adapter)
        link._get_json = lambda path, **_kw: self._list(path, webcams)
        link._camera_session.send = self._send

    @staticmethod
    def _list(path: str, webcams: list[dict[str, Any]]) -> dict[str, Any]:
        if path == "/server/webcams/list":
            return {"result": {"webcams": webcams}}
        raise PrinterError("not served here")

    def _send(self, prepared: Any, **_kw: Any) -> Answer:
        self.asked.append(prepared.url)
        self.keys[prepared.url] = prepared.headers.get("X-Api-Key")
        where = prepared.url.split("/")[2].rpartition("@")[2]
        usual = 443 if prepared.url.startswith("https:") else 80
        where = where if ":" in where.rpartition("]")[2] else f"{where}:{usual}"
        if where not in self.ports:
            raise requests.ConnectionError("refused")
        return self.ports[where]


def klipper(ports: dict[str, Answer], *, host: str = "http://voron.local:7125", **kw: Any) -> Printer:
    webcams = kw.pop("webcams", MAINSAIL)
    return Printer(MoonrakerAdapter(host=host, **kw), ports, webcams)


@pytest.mark.parametrize("page", ["voron.local:80", "voron.local:4408", "voron.local:4409", "voron.local:10088"])
def test_the_picture_comes_from_the_port_the_printers_web_page_is_on(page: str) -> None:
    printer = klipper({page: PICTURE, "voron.local:7125": NOT_FOUND})
    assert printer.adapter.get_snapshot() == JPEG


@pytest.mark.parametrize("page", ["voron.local:80", "voron.local:4408", "voron.local:10088"])
def test_the_live_video_address_is_on_the_port_the_printers_web_page_is_on(page: str) -> None:
    printer = klipper({page: video(), "voron.local:7125": NOT_FOUND})
    assert printer.adapter.get_stream_url() == f"http://{page.removesuffix(':80')}{STREAM}"


def test_the_second_printer_on_one_computer_is_looked_for_the_same_way() -> None:
    printer = klipper({"voron.local:80": PICTURE, "voron.local:7126": NOT_FOUND}, host="http://voron.local:7126")
    assert printer.adapter.get_snapshot() == JPEG


def test_a_printer_saved_by_its_web_pages_address_is_asked_there_and_nowhere_else() -> None:
    for host, where in (("http://voron.local", "voron.local:80"), ("http://voron.local:4408", "voron.local:4408")):
        printer = klipper({where: PICTURE}, host=host)
        assert printer.adapter.get_snapshot() == JPEG
        assert printer.asked == [f"{host}{SNAPSHOT}"]


def test_a_printer_reached_through_a_port_of_its_owners_is_asked_there_first() -> None:
    printer = klipper({"voron.local:8443": PICTURE}, host="https://voron.local:8443")
    assert printer.adapter.get_snapshot() == JPEG
    assert printer.asked == [f"https://voron.local:8443{SNAPSHOT}"]


def test_a_web_page_is_never_taken_for_a_picture() -> None:
    """Some printers answer any address at port 80 with their own page."""
    printer = klipper({"voron.local:80": WEB_PAGE, "voron.local:4408": PICTURE, "voron.local:7125": NOT_FOUND})
    assert printer.adapter.get_snapshot() == JPEG
    nothing = klipper({"voron.local:80": WEB_PAGE, "voron.local:7125": NOT_FOUND})
    with pytest.raises(CameraStreamError, match="answered, but gave no picture") as refused:
        nothing.adapter.get_snapshot()
    assert refused.value.code == CAMERA_REFUSED


def test_a_camera_that_is_down_says_why_and_names_every_place_asked() -> None:
    printer = klipper({"voron.local:80": BAD_GATEWAY, "voron.local:7125": NOT_FOUND}, host="http://me:secret@voron.local:7125")
    with pytest.raises(CameraStreamError, match="answered, but gave no picture") as refused:
        printer.adapter.get_snapshot()
    assert "HTTP 502" in refused.value.detail and "voron.local:7125" in refused.value.detail
    assert "secret" not in refused.value.detail


def test_a_printer_with_no_web_page_running_says_kiln_could_not_connect() -> None:
    printer = klipper({"voron.local:7125": NOT_FOUND})
    with pytest.raises(CameraStreamError, match="couldn't connect to the printer's camera") as refused:
        printer.adapter.get_snapshot()
    assert refused.value.code == CAMERA_UNREACHABLE


def test_the_place_that_answered_is_asked_first_until_it_stops_answering() -> None:
    printer = klipper({"voron.local:10088": PICTURE})
    printer.adapter.get_snapshot()
    printer.asked.clear()
    assert printer.adapter.get_snapshot() == JPEG
    assert printer.asked == [f"http://voron.local:10088{SNAPSHOT}"]
    printer.ports.clear()
    printer.ports["voron.local:80"] = PICTURE
    assert printer.adapter.get_snapshot() == JPEG


def test_looking_stops_after_long_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter(range(0, 1000, 20))
    monkeypatch.setattr("kiln.printers.moonraker.time.monotonic", lambda: float(next(clock)))
    printer = klipper({"voron.local:7125": NOT_FOUND})
    with pytest.raises(CameraStreamError):
        printer.adapter.get_snapshot()
    assert printer.asked == [f"http://voron.local{SNAPSHOT}"]


def test_the_api_key_goes_to_moonraker_and_not_to_the_web_page() -> None:
    printer = klipper({"voron.local:80": BAD_GATEWAY, "voron.local:7125": PICTURE}, api_key="moonraker-key")
    assert printer.adapter.get_snapshot() == JPEG
    assert printer.keys[f"http://voron.local{SNAPSHOT}"] is None
    assert printer.keys[f"http://voron.local:7125{SNAPSHOT}"] == "moonraker-key"


def test_an_address_that_names_a_machine_is_asked_as_it_is() -> None:
    listed = "http://192.0.2.50:8080/?action=snapshot"
    printer = klipper({"192.0.2.50:8080": PICTURE}, webcams=[{"snapshot_url": listed}])
    assert printer.adapter.get_snapshot() == JPEG
    assert printer.asked == [listed]


@pytest.mark.parametrize("itself", ["localhost", "127.0.0.1", "[::1]"])
def test_a_printer_that_lists_itself_as_localhost_is_asked_and_not_this_computer(itself: str) -> None:
    webcams = [{"snapshot_url": f"http://{itself}:8080{SNAPSHOT}"}]
    printer = klipper({"voron.local:8080": PICTURE}, webcams=webcams)
    assert printer.adapter.get_snapshot() == JPEG
    assert printer.asked == [f"http://voron.local:8080{SNAPSHOT}"]


THIS_COMPUTER = (
    "localhost", "LOCALHOST", "localhost.", "cam.localhost", "127.0.0.1", "127.0.1.1", "127.1", "0x7f.1", "2130706433",
    "0177.0.0.1", "0.0.0.0", "0", "[::1]", "[::]", "[::ffff:127.0.0.1]", "%6cocalhost", "me:pass@127.0.0.1", "localhost\\@192.0.2.50",
)


@pytest.mark.parametrize("printer", ["http://voron.local:7125", "http://octopi.local:5000", "http://[fd00::9]:7125"])
@pytest.mark.parametrize("itself", THIS_COMPUTER)
def test_no_spelling_of_localhost_is_ever_this_computer(itself: str, printer: str) -> None:
    """The machine asked is read as the web library that connects reads it, so no spelling gets by."""
    reached = camera_request(from_here(f"http://{itself}:8080{SNAPSHOT}", printer))
    assert reached.host == camera_request(printer).host


@pytest.mark.parametrize("other", ["192.0.2.50", "cam.local", "[fd00::7]", "notlocalhost", "localhost.example.com"])
def test_a_camera_on_another_machine_is_asked_there(other: str) -> None:
    listed = f"http://{other}:8080{SNAPSHOT}"
    assert from_here(listed, "http://voron.local:7125") == listed


def test_a_printer_saved_with_a_secure_address_is_never_asked_over_an_open_one() -> None:
    page = {"voron.local:80": PICTURE, "voron.local:4408": video()}
    secure = klipper({**page, "voron.local:443": PICTURE}, host="https://voron.local:7130")
    assert secure.adapter.get_snapshot() == JPEG
    assert secure.asked == [f"https://voron.local{SNAPSHOT}"]
    open_only = klipper(page, host="https://voron.local:7130")
    with pytest.raises(CameraStreamError, match="starts with http://, add it to this printer"):
        open_only.adapter.get_snapshot()
    assert open_only.adapter.get_stream_url().startswith("https://")
    assert open_only.asked and all(address.startswith("https://") for address in open_only.asked)


def test_kiln_running_on_the_printer_itself_asks_localhost() -> None:
    webcams = [{"snapshot_url": f"http://127.0.0.1:8080{SNAPSHOT}"}]
    printer = klipper({"127.0.0.1:8080": PICTURE}, host="http://localhost:7125", webcams=webcams)
    assert printer.adapter.get_snapshot() == JPEG


@pytest.mark.parametrize("saved_as", ["voron.local", "192.0.2.9"])
def test_kiln_on_the_printers_own_computer_asks_localhost_however_the_printer_is_saved(saved_as: str, looked_up) -> None:
    looked_up[saved_as] = "127.0.0.1"           # an address this computer has
    webcams = [{"snapshot_url": f"http://127.0.0.1:8080{SNAPSHOT}"}]
    printer = klipper({"127.0.0.1:8080": PICTURE}, host=f"http://{saved_as}:7125", webcams=webcams)
    assert printer.adapter.get_snapshot() == JPEG


def test_a_printer_whose_name_nothing_knows_is_another_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    def unknown(*_a: Any, **_k: Any) -> Any:
        raise socket.gaierror("no such name")

    monkeypatch.setattr(socket, "getaddrinfo", unknown)
    listed = f"http://127.0.0.1:8080{SNAPSHOT}"
    assert from_here(listed, "http://voron.local:7125") == f"http://voron.local:8080{SNAPSHOT}"


def test_an_ipv6_printer_is_looked_for_at_its_own_address() -> None:
    printer = klipper({"[fd00::9]:80": PICTURE}, host="http://[fd00::9]:7125")
    assert printer.adapter.get_snapshot() == JPEG


def test_an_address_nothing_can_read_is_refused_in_words() -> None:
    printer = klipper({}, webcams=[{"snapshot_url": "http://[broken/webcam"}])
    with pytest.raises(PrinterError, match="camera"):
        printer.adapter.get_snapshot()


def test_a_creality_printers_listed_camera_is_found_beside_its_own_page(monkeypatch: pytest.MonkeyPatch) -> None:
    ready = Answer(body=b"{}", content_type="application/json")
    ready.json = lambda: {"result": {"klippy_state": "ready"}}  # type: ignore[attr-defined]
    monkeypatch.setattr("kiln.printers.creality.requests.get", lambda *_a, **_k: ready)
    printer = Printer(CrealityAdapter("192.0.2.9", timeout=5, retries=1), {"192.0.2.9:80": WEB_PAGE, "192.0.2.9:4408": PICTURE})
    assert printer.adapter.get_snapshot() == JPEG


def test_the_setup_check_asks_the_address_that_answers() -> None:
    printer = klipper({"voron.local:80": video(), "voron.local:7125": NOT_FOUND})
    assert [probe.url for probe in printer.adapter.camera_probes()] == [f"http://voron.local{STREAM}"]
