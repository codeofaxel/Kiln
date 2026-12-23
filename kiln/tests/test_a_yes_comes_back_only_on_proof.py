"""A start gives the person's yes back only on proof that it started nothing.

Two things prove it: a connection that was never made, and the printer's own
web server answering that very request with a refusal (a 4xx status, save 408
and 429).  Both are read from what the request recorded.  The words of an
answer prove nothing: a printer's fault page, or a proxy's, can quote any
status it likes, and a start that arrived may be printing.

Every adapter Kiln has, through the start step they share.  The web printers
are asked over a real socket; the refused connections are real.
"""

from __future__ import annotations

import http.server
import json
import socket
import sys
import threading
import types
from collections.abc import Callable
from typing import Any
from unittest import mock

import pytest

from kiln import print_signoff
from kiln.printers import base
from kiln.printers.base import PrinterAdapter, PrinterError

FILE = "tag.gcode"
#: A server's own fault whose words quote a refusal.
QUOTED = "upstream said: HTTP 403 on /api/files/local/tag.gcode: Forbidden. HTTP 404 on POST /api/v1/files/usb/tag.gcode"


class _WebPrinter:
    """A printer's web server on a real socket.  It answers every read, and a
    start with *status* and *body*."""

    def __init__(self, status: int = 200, body: str = "{}", headers: dict[str, str] | None = None) -> None:
        self.starts: list[str] = []
        self.on = True
        shop = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def _answer(self) -> None:
                sent = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8", "replace")
                starting = (
                    (self.command == "POST" and (
                        self.path.startswith(("/printer/print/start", "/api/v1/files/")) or '"print": true' in sent
                    )) or "M32" in self.path
                )
                if starting:
                    shop.starts.append(self.path)
                code, said = (status, body) if starting else (200, json.dumps({"err": 0, "result": {}}))
                self.send_response(code)
                for name, value in ((headers or {}) if starting else {}).items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(said.encode())))
                self.end_headers()
                self.wfile.write(said.encode())

            do_GET = do_POST = do_PUT = _answer

            def log_message(self, *_a: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def switch_off(self) -> None:
        """Nothing listens at its address any more."""
        if self.on:
            self.on = False
            self.server.shutdown()
            self.server.server_close()


class _NotThere(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_error(404)

    def log_message(self, *_a: Any) -> None:
        pass


def _octoprint(url: str) -> PrinterAdapter:
    from kiln.printers.octoprint import OctoPrintAdapter

    return OctoPrintAdapter(url, "key", timeout=3, retries=2)


def _moonraker(url: str) -> PrinterAdapter:
    from kiln.printers.moonraker import MoonrakerAdapter

    return MoonrakerAdapter(url, timeout=3, retries=2)


def _creality(url: str) -> PrinterAdapter:
    from kiln.printers.creality import CrealityAdapter

    with mock.patch.object(CrealityAdapter, "_resolve_moonraker_url", lambda self: url):
        return CrealityAdapter(url, timeout=3, retries=2)


def _prusalink(url: str) -> PrinterAdapter:
    from kiln.printers.prusalink import PrusaLinkAdapter

    return PrusaLinkAdapter(url, "key", timeout=3, retries=2)


def _duet(url: str) -> PrinterAdapter:
    from kiln.printers.duet import DuetAdapter

    return DuetAdapter(url, timeout=3, retries=2)


WEB: dict[str, Callable[[str], PrinterAdapter]] = {
    "octoprint": _octoprint, "moonraker": _moonraker, "creality": _creality, "prusalink": _prusalink, "duet": _duet,
}


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _bambu(monkeypatch: pytest.MonkeyPatch) -> tuple[PrinterAdapter, Callable[[], None], Callable[[], None]]:
    import paho.mqtt.client as mqtt

    from kiln.printers import bambu

    port = _closed_port()
    adapter = bambu.BambuAdapter(host="127.0.0.1", access_code="12345678", serial="01P00A000000009", timeout=2)
    link = adapter._mqtt_client = mock.MagicMock()
    link.publish.return_value = mock.MagicMock(rc=mqtt.MQTT_ERR_SUCCESS)
    adapter._mqtt_connected.set()
    adapter._last_status = {"gcode_state": "IDLE"}
    real = mqtt.Client.connect
    monkeypatch.setattr(mqtt.Client, "connect", lambda self, host, _port=0, *a, **k: real(self, host, port))

    def fault() -> None:
        link.publish.side_effect = RuntimeError(QUOTED)

    def unreachable() -> None:
        adapter._mqtt_client = None
        adapter._mqtt_connected.clear()

    return adapter, fault, unreachable


def _elegoo(monkeypatch: pytest.MonkeyPatch) -> tuple[PrinterAdapter, Callable[[], None], Callable[[], None]]:
    from kiln.printers import elegoo

    class _Link:
        """The websocket library's client, its connection a real one."""

        def settimeout(self, _s: float) -> None:
            pass

        def connect(self, url: str) -> None:
            host, port = url.removeprefix("ws://").split("/")[0].split(":")
            socket.create_connection((host, int(port)), timeout=2).close()

        def send(self, _said: str) -> None:
            raise RuntimeError(QUOTED)

        def close(self) -> None:
            pass

    monkeypatch.setitem(sys.modules, "websocket", types.SimpleNamespace(WebSocket=_Link))
    monkeypatch.setattr(elegoo, "_WS_PORT", _closed_port())
    adapter = elegoo.ElegooAdapter("127.0.0.1", mainboard_id="mb1", timeout=1)
    adapter._ws, adapter._connected = _Link(), True

    def unreachable() -> None:
        adapter._ws, adapter._connected = None, False

    return adapter, lambda: None, unreachable


def _serial(monkeypatch: pytest.MonkeyPatch) -> tuple[PrinterAdapter, Callable[[], None], Callable[[], None]]:
    from kiln.printers import serial_adapter

    answers = {"M23": ["File opened: tag.gcode Size: 812\n", "ok\n"], "M24": [f"Error: {QUOTED}\n"]}
    lines: list[str] = []
    wire = mock.MagicMock(is_open=True)
    wire.write.side_effect = lambda sent: lines.__setitem__(
        slice(None), answers.get(sent.decode().split()[0], ["ok\n"]),
    )
    wire.readline.side_effect = lambda: (lines.pop(0) if lines else "").encode()
    port = {"there": True}

    def _open(*_a: Any, **said: Any) -> Any:
        return wire if port["there"] else open(said["port"], "rb")  # no such device: the real error

    monkeypatch.setitem(sys.modules, "serial", types.SimpleNamespace(Serial=_open, SerialException=OSError))
    adapter = serial_adapter.SerialPrinterAdapter("/dev/cu.kiln-no-such-port", timeout=1)
    adapter._serial, adapter._connected = wire, True

    def unreachable() -> None:
        port["there"], adapter._connected, wire.is_open = False, False, False

    return adapter, lambda: None, unreachable


OTHER = {"bambu": _bambu, "elegoo": _elegoo, "serial": _serial}


@pytest.fixture(autouse=True)
def _the_start_step(monkeypatch, tmp_path):
    """The shared start step with nothing in its way but the yes: the other
    checks before the start command have tests of their own."""

    def _only_the_yes(_adapter: PrinterAdapter, file_name: str, *_a: Any, **_k: Any) -> None:
        print_signoff.take(file_name, None)

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KILN_SKIP_PREFLIGHT", "1")
    monkeypatch.setattr(base, "_PRINT_STARTED_HOOKS", ())
    monkeypatch.setattr("kiln.printers.print_gate.run_adapter_gate", _only_the_yes)
    monkeypatch.setattr("kiln.approved_bytes.refusal", lambda *a, **k: None)
    monkeypatch.setattr("time.sleep", lambda _s: None)
    print_signoff._reset_for_tests()
    yield
    print_signoff._reset_for_tests()


def _yes_still_good(adapter: PrinterAdapter, before_the_command: Callable[[], None] = lambda: None) -> bool:
    """Start on one yes; whether that yes is good afterwards.
    *before_the_command* runs when everything but the start command is done."""
    yes = print_signoff.new_approval_id()
    print_signoff.grant("start_print", FILE, None, source=print_signoff.SOURCE_ELICITED, approval_id=yes)
    told: list[bool] = []
    tell = type(adapter)._start_print_impl

    def _tell(self: PrinterAdapter, file_name: str, **kwargs: Any) -> Any:
        told.append(True)
        before_the_command()
        return tell(self, file_name, **kwargs)

    watching = print_signoff.watch_for_a_start()
    try:
        with mock.patch.object(type(adapter), "_start_print_impl", _tell):
            try:
                result = adapter.start_print(FILE)
                assert result.success is False, result
            except PrinterError:
                pass
        assert told == [True], "the start never got to its command, so this proves nothing"
        good = print_signoff.nothing_was_started()
        assert good is not print_signoff.approval_spent(yes), "the call and the yes disagree"
        return good
    finally:
        print_signoff.stop_watching(watching)


def test_every_adapter_is_asked_here():
    """An adapter Kiln gains is a start of its own: it joins the cases."""
    import importlib
    import pkgutil

    import kiln.printers

    for found in pkgutil.iter_modules(kiln.printers.__path__):
        importlib.import_module(f"kiln.printers.{found.name}")
    own = {
        c.__module__.rsplit(".", 1)[-1].removesuffix("_adapter")
        for c in PrinterAdapter.__subclasses__() if c.__module__.startswith("kiln.printers.")
    }
    assert own == set(WEB) | set(OTHER)


@pytest.mark.parametrize("family", sorted(WEB))
class TestAPrinterWithAWebServer:
    @pytest.fixture
    def printer(self, family, request):
        made: list[_WebPrinter] = []

        def _make(*args: Any, **kwargs: Any) -> tuple[_WebPrinter, PrinterAdapter]:
            made.append(_WebPrinter(*args, **kwargs))
            return made[-1], WEB[family](made[-1].url)

        yield _make
        for web in made:
            web.switch_off()

    @pytest.mark.parametrize("status", [500, 502, 408, 429])
    def test_a_fault_that_quotes_a_refusal_keeps_the_yes_used(self, printer, status):
        web, adapter = printer(status, QUOTED)
        assert _yes_still_good(adapter) is False
        assert len(web.starts) == 1, "a start that may have arrived is sent once"

    @pytest.mark.parametrize("status", [401, 403, 409])
    def test_a_refusal_answered_to_the_start_gives_it_back(self, printer, status):
        web, adapter = printer(status, "no")
        assert _yes_still_good(adapter) is True
        assert web.starts

    def test_a_connection_never_made_gives_it_back(self, printer):
        web, adapter = printer()
        assert _yes_still_good(adapter, web.switch_off) is True
        assert web.starts == []

    def test_a_refusal_from_the_address_a_start_was_sent_on_to_keeps_it_used(self, printer):
        """The printer took the request and sent Kiln on to a page that is
        not there: the page's 404 is not the printer's answer."""
        gone = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _NotThere)
        threading.Thread(target=gone.serve_forever, daemon=True).start()
        try:
            web, adapter = printer(303, "", {"Location": f"http://127.0.0.1:{gone.server_address[1]}/done"})
            assert _yes_still_good(adapter) is False
            assert len(web.starts) == 1
        finally:
            gone.shutdown()
            gone.server_close()


@pytest.mark.parametrize("family", sorted(OTHER))
class TestAPrinterWithNoWebServer:
    def test_a_failure_that_quotes_a_refusal_keeps_the_yes_used(self, monkeypatch, family):
        adapter, fault, _unreachable = OTHER[family](monkeypatch)
        assert _yes_still_good(adapter, fault) is False

    def test_a_connection_never_made_gives_it_back(self, monkeypatch, family):
        adapter, _fault, unreachable = OTHER[family](monkeypatch)
        assert _yes_still_good(adapter, unreachable) is True


def test_a_refusal_read_after_the_start_is_not_the_starts(monkeypatch):
    """The start went out; something Kiln asked the printer next was refused."""
    web = _WebPrinter()
    try:
        adapter = _octoprint(web.url)

        def _asked_next(*_a: Any, **_k: Any) -> None:
            refused = PrinterError("the printer has no such page")
            refused.http_status = 404
            raise refused

        monkeypatch.setattr("kiln.print_keeping.print_started", _asked_next)
        yes = print_signoff.new_approval_id()
        print_signoff.grant("start_print", FILE, None, source=print_signoff.SOURCE_ELICITED, approval_id=yes)
        watching = print_signoff.watch_for_a_start()
        with pytest.raises(PrinterError):
            adapter.start_print(FILE)
        assert len(web.starts) == 1
        assert print_signoff.nothing_was_started() is False and print_signoff.approval_spent(yes)
        print_signoff.stop_watching(watching)
    finally:
        web.switch_off()


@pytest.mark.parametrize("quoted", ["HTTP 404 on POST", "HTTP 403"])
def test_prusa_link_never_starts_from_a_second_storage_on_a_quoted_status(quoted):
    """A fault from the first storage may have started the print; only that
    storage's own refusal sends the start to the next."""
    web = _WebPrinter(500, f"fault: {quoted}")
    try:
        assert _yes_still_good(_prusalink(web.url)) is False
        assert len(web.starts) == 1
    finally:
        web.switch_off()


def test_prusa_link_gives_it_back_when_every_storage_refused():
    web = _WebPrinter(404, "")
    try:
        assert _yes_still_good(_prusalink(web.url)) is True
        assert len(web.starts) == 2
    finally:
        web.switch_off()


@pytest.mark.parametrize("family", ["creality", "moonraker"])
def test_a_reply_that_says_error_under_a_good_status_keeps_the_yes_used(family):
    """The request arrived and was answered: only a refusing status is proof."""
    web = _WebPrinter(200, json.dumps({"result": {"state": "error", "message": QUOTED}}))
    try:
        assert _yes_still_good(WEB[family](web.url)) is False
    finally:
        web.switch_off()


def test_a_card_that_does_not_open_the_file_gives_it_back(monkeypatch):
    """Over USB the start command follows the card opening the file; when it
    does not, the start command is never sent."""
    adapter, _fault, _unreachable = _serial(monkeypatch)
    wire = adapter._serial
    sent: list[str] = []
    wire.write.side_effect = lambda data: sent.append(data.decode().split()[0])
    wire.readline.side_effect = [b"open failed, File: tag.gcode\n", b"ok\n"]
    assert _yes_still_good(adapter) is True
    assert "M24" not in sent
