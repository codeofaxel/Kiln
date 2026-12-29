"""A printer that is slow to wake or to answer is found by the scan, and the scan still ends.

The scan looks at every address of a network in one pass.  An address nobody
is at, a device that takes a question and never answers it, and a printer
asleep on Wi-Fi all look alike at first, so what is held here is both halves:
the slow printer is found, and nothing on the network makes the pass run past
its limit or say it checked an address it did not.
"""

from __future__ import annotations

import heapq
import json
import threading
from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests
from click.testing import CliRunner

from kiln import discovery
from kiln.discovery import DiscoveredPrinter

from ._printers_on_a_network import (
    ANY,
    WANTS_A_KEY,
    Answer,
    StandIn,
    at_home,
    klipper,
    page,
    said,
    with_mainsail,
)
from ._save_doors import Doors

#: What each make answers the question that names it with.
PRUSA_LINK = {ANY: (401, b'{"title": "401: Unauthorized","message":""}', "application/json")}
DUET = {"/rr_connect": said({"err": 0, "sessionTimeout": 8000, "boardType": "duet3mini"})}
OCTOPRINT = {"/api/version": said({"server": "1.9.3", "api": "0.1", "text": "OctoPrint 1.9.3"})}


class Network:
    """254 addresses: one printer, devices that take a question and never
    answer it, and nobody at the rest.  Nothing here really waits: each
    address adds up the seconds a real one would have kept Kiln waiting.

    A port that is closed says so at once on some computers, and on a Mac a
    second after it is asked."""

    def __init__(
        self, answers: dict[str, Answer], *, at: int, port: int = 80, opens_in_s: float = 0.02,
        every_time: bool = False, refuses_in_s: float = 0.0, hung: range = range(0), unanswered: str = "",
    ) -> None:
        self.answers, self.at, self.port, self.hung = answers, at, port, hung
        self.opens_in, self.every_time, self.unanswered = opens_in_s, every_time, unanswered
        self.refuses_in = refuses_in_s
        self.waited: Counter[int] = Counter()

    def get(self, url: str, timeout: Any = None, **_: Any) -> requests.Response:
        connect, answer = timeout if isinstance(timeout, tuple) else (timeout, timeout)
        asked = urlsplit(url)
        number, port = int(str(asked.hostname).rsplit(".", 1)[1]), asked.port or 80
        hangs = number in self.hung and port in (80, 8080)
        says_so_in = 0.02 if hangs else float("inf")
        if number == self.at:
            says_so_in = self.opens_in + (0.0 if port == self.port else self.refuses_in)
            if not self.every_time:
                self.opens_in = 0.02  # awake now
        self.waited[number] += min(says_so_in, connect)
        if says_so_in > connect:
            raise requests.ConnectTimeout("nobody there, or asleep")
        if hangs or (port == self.port and asked.path == self.unanswered):
            self.waited[number] += answer
            raise requests.ReadTimeout("took the question and never answered")
        if port != self.port:
            raise requests.ConnectionError("refused")
        reply = requests.Response()
        reply.status_code, reply._content, _kind = self.answers.get(asked.path, self.answers.get(ANY, page(404)))
        return reply

    def seconds(self) -> float:
        """How long a real pass over it takes: each address goes to the first one asking that is free."""
        free = [0.0] * discovery._ASKED_AT_ONCE
        for number in range(1, 255):
            heapq.heapreplace(free, free[0] + self.waited[number])
        return max(free)


def _scan(monkeypatch: pytest.MonkeyPatch, network: Network, *, timeout: float = 5.0) -> tuple[list[tuple[int, str]], str]:
    """What a scan of *network* finds, and what it says it did."""
    monkeypatch.setattr(discovery.requests, "get", network.get)
    report: list[dict[str, Any]] = []
    found = discovery.discover_printers(timeout=timeout, subnet="192.0.2", methods=["http_probe"], report=report)
    return [(int(p.host.rsplit(".", 1)[1]), p.printer_type) for p in found], report[0]["said"]


#: A printer of each kind, and the port it answers at.
SLOW = [("prusalink", PRUSA_LINK, 80), ("duet", DUET, 80), ("octoprint", OCTOPRINT, 5000), ("prusalink", PRUSA_LINK, 8080),
        ("moonraker", klipper(), 7125)]


@pytest.mark.parametrize("refuses_in_s", [0.0, 1.0], ids=["", "on a Mac"])
@pytest.mark.parametrize("asked_for_s", [5.0, 12.0])
@pytest.mark.parametrize(("make", "answers", "port"), SLOW, ids=[f"{make}-{port}" for make, _, port in SLOW])
@pytest.mark.parametrize("opens_in_s", [0.42, 0.8, 1.1, 1.5, 2.5])
def test_a_printer_asleep_on_wifi_is_found(monkeypatch, opens_in_s, make, answers, port, asked_for_s, refuses_in_s):
    network = Network(answers, at=20, port=port, opens_in_s=opens_in_s, refuses_in_s=refuses_in_s)
    found, _said = _scan(monkeypatch, network, timeout=asked_for_s)
    assert found == [(20, make)]


@pytest.mark.parametrize("refuses_in_s", [0.0, 1.0], ids=["", "on a Mac"])
@pytest.mark.parametrize(("make", "answers", "port", "opens_in_s"), [
    *[(make, answers, port, 0.42) for make, answers, port in SLOW],
    ("prusalink", PRUSA_LINK, 80, 1.1), ("duet", DUET, 80, 1.1),
])
def test_a_printer_slow_to_open_every_connection_is_found(monkeypatch, make, answers, port, opens_in_s, refuses_in_s):
    network = Network(answers, at=20, port=port, opens_in_s=opens_in_s, every_time=True, refuses_in_s=refuses_in_s)
    found, _said = _scan(monkeypatch, network)
    assert found == [(20, make)]


@pytest.mark.parametrize(("make", "answers"), [("prusalink", PRUSA_LINK), ("duet", DUET)])
def test_a_printer_that_leaves_one_question_unanswered_is_asked_the_next(monkeypatch, make, answers):
    found, _said = _scan(monkeypatch, Network(answers, at=20, unanswered="/api/version"))
    assert found == [(20, make)]


@pytest.mark.parametrize("asked_for_s", [5.0, 12.0, 20.0, 30.0, 60.0])
@pytest.mark.parametrize(("hung", "within_s"), [(range(0), 12.0), (range(100, 120), 15.0), (range(100, 160), 16.0)])
def test_the_last_address_is_reached_in_time(monkeypatch, hung, within_s, asked_for_s):
    """Nobody at any other address, and then 20 and 60 devices that take a question and never answer."""
    network = Network(OCTOPRINT, at=254, port=5000, hung=hung)
    found, told = _scan(monkeypatch, network, timeout=asked_for_s)
    assert found == [(254, "octoprint")]
    assert told == "Checked every address on 192.0.2.x for OctoPrint, Klipper, Prusa Link and Duet printers: one answered."
    assert network.seconds() <= max(within_s, asked_for_s)


def test_a_scan_leaves_room_for_what_a_server_already_has_open():
    """Each address asked holds a connection, and a program a desktop app starts may have 256 files open."""
    assert 2 * discovery._ASKED_AT_ONCE <= 256 - 64


def test_the_pass_ends_at_its_limit_whatever_a_device_keeps_open(monkeypatch):
    """What answered by then is listed, and the scan says how far it got."""
    over = threading.Event()
    answer = Network(OCTOPRINT, at=3).get

    def get(url: str, **how: Any) -> requests.Response:
        if "//192.0.2.7:" in url:
            over.wait(30)  # an answer that goes on long after the pass is over
            raise requests.ConnectionError("over")
        return answer(url, **how)

    monkeypatch.setattr(discovery.requests, "get", get)
    monkeypatch.setattr(discovery, "_PASS_FLOOR_S", 1.0)
    release = threading.Timer(12.0, over.set)
    release.daemon = True
    release.start()
    report: list[dict[str, Any]] = []
    found = discovery.discover_printers(timeout=0.5, subnet="192.0.2", methods=["http_probe"], report=report)
    waited_for_it = over.is_set()
    over.set()
    release.cancel()
    assert not waited_for_it, "the pass waited for an address after its time ran out"
    assert [(p.host, p.printer_type) for p in found] == [("192.0.2.3", "octoprint")]
    checked = report[0]["said"].removeprefix("Checked ").split(" of the 254 addresses on 192.0.2.x")
    assert len(checked) == 2 and 0 < int(checked[0]) < 254, report[0]["said"]
    assert report[0]["said"].endswith("before time ran out: one answered.")


# ---------------------------------------------------------------------------
# One printer, one row, the right type
# ---------------------------------------------------------------------------


@pytest.fixture
def put(monkeypatch) -> Iterator[Callable[[dict[int, dict[str, Answer]]], StandIn]]:
    """``put(ports)``: a printer on this computer's network, answering at *ports*."""
    printers: list[StandIn] = []

    def add(ports: dict[int, dict[str, Answer]]) -> StandIn:
        printers.append(StandIn(ports))
        at_home(monkeypatch, printers[-1])
        return printers[-1]

    yield add
    for printer in printers:
        printer.close()


def _found(printer: StandIn) -> list[tuple[str, int]]:
    """Every row a scan and the address typed by hand give *printer*: its type, and which of its ports."""
    named = {moved: port for port, moved in printer.at.items()}
    scanned = [(p.printer_type, named[p.port]) for p in discovery.discover_printers(timeout=0.5)]
    typed = [(p.printer_type, named[p.port]) for p in discovery.probe_host("127.0.0.1", timeout=2.0)]
    assert scanned == typed
    return scanned


EVERY_MAKE: list[tuple[str, int, dict[int, dict[str, Answer]]]] = [
    ("octoprint", 80, {80: OCTOPRINT}),
    ("octoprint", 5000, {5000: OCTOPRINT}),
    ("prusalink", 80, {80: PRUSA_LINK}),
    ("prusalink", 80, {80: {"/api/v1/status": said({"printer": {"state": "IDLE"}})}}),
    ("prusalink", 8080, {8080: PRUSA_LINK}),
    ("duet", 80, {80: DUET}),
    ("moonraker", 7125, {7125: klipper()}),
    ("moonraker", 7125, with_mainsail()),
    ("moonraker", 80, {80: with_mainsail()[80]}),
    ("moonraker", 4408, {4408: klipper()}),
]


@pytest.mark.parametrize(
    ("make", "port", "ports"), EVERY_MAKE, ids=[f"{make}-{port}-{n}" for n, (make, port, _) in enumerate(EVERY_MAKE)]
)
def test_every_make_is_one_row_of_its_own_type(put, make, port, ports):
    assert _found(put(ports)) == [(make, port)]


def test_a_login_on_a_klipper_printers_page_is_not_a_prusa(put):
    printer = put({7125: klipper(), 80: {ANY: page(401)}})
    printer.login[80] = 'Basic realm="Restricted"'
    assert _found(printer) == [("moonraker", 7125)]


@pytest.mark.parametrize("login", ['Digest realm="Administrator", nonce="0"', 'ApiKey realm="Printer API"'])
def test_one_computer_that_runs_a_klipper_printer_and_a_prusa_link_is_both(put, login):
    printer = put({7125: klipper(), 8080: PRUSA_LINK})
    printer.login[8080] = login
    assert _found(printer) == [("moonraker", 7125), ("prusalink", 8080)]


def test_a_klipper_owner_is_not_asked_for_an_octoprint_key(put, monkeypatch, tmp_path):
    from kiln.cli.main import cli

    printer = put(with_mainsail())
    doors = Doors(monkeypatch, tmp_path)
    doors._model = "voron_2"
    done = CliRunner().invoke(cli, ["setup"], input="1\nmy-voron\nn\nn\nn\nn\n")
    entry = doors.saved().get("my-voron") or {}
    assert (entry.get("type"), entry.get("host")) == ("moonraker", f"http://127.0.0.1:{printer.at[7125]}"), done.output
    assert "OctoPrint" not in done.output and "API key" not in done.output, done.output


# ---------------------------------------------------------------------------
# A Klipper printer that answers only with its key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ports", [
    {7125: WANTS_A_KEY, 80: WANTS_A_KEY},
    {7125: WANTS_A_KEY, 80: {ANY: page(401)}},
    {7125: WANTS_A_KEY},
    {80: WANTS_A_KEY},
], ids=["on every port", "with a login on its page", "with no page", "on its page alone"])
def test_a_klipper_printer_that_wants_its_key_is_said_and_never_called_a_prusa(put, ports):
    printer = put(ports)
    report: list[dict[str, Any]] = []
    assert discovery.discover_printers(timeout=0.5, report=report) == []
    told = discovery.nothing_found(report)
    assert told["message"] == "Kiln found a printer on this network that asks for its key before it answers."
    where = f"127.0.0.1:{printer.at[max(ports)]}"
    assert told["searched"][-1].startswith(f"The printer at {where} answered and asked for its key. ")
    assert "Moonraker API key" in told["searched"][-1] and "/access/api_key" in told["searched"][-1]


def test_its_address_typed_by_hand_asks_for_that_key(put, monkeypatch, tmp_path):
    from kiln.cli.main import cli

    put({7125: WANTS_A_KEY})
    doors = Doors(monkeypatch, tmp_path)
    doors._model = "voron_2"
    done = CliRunner().invoke(cli, ["setup", "--skip-discovery"], input="127.0.0.1\nmy-voron\nthe-key\nn\nn\nn\nn\n")
    assert "Detected: Moonraker (Klipper)" in done.output, done.output
    entry = doors.saved().get("my-voron") or {}
    assert (entry.get("type"), entry.get("api_key")) == ("moonraker", "the-key"), done.output


def test_a_port_that_answers_without_the_key_is_the_one_offered(put):
    assert _found(put({7125: WANTS_A_KEY, 80: with_mainsail()[80]})) == [("moonraker", 80)]


def test_it_is_said_beside_the_printers_that_were_found(monkeypatch):
    from kiln.plugins.printer_management_tools import plugin

    tools: dict[str, Any] = {}

    class _Server:
        def tool(self, *_a: Any, **_k: Any) -> Any:
            return lambda fn: tools.setdefault(fn.__name__, fn)

    plugin.register(_Server())
    rows = [
        DiscoveredPrinter("192.0.2.4", 5000, "octoprint", api_available=True, discovery_method="http_probe"),
        DiscoveredPrinter("192.0.2.9", 7125, "moonraker", api_available=False, discovery_method="http_probe"),
    ]
    monkeypatch.setattr(discovery, "DEFAULT_METHODS", ("http_probe",))
    monkeypatch.setattr(discovery, "_detect_subnet", lambda: "192.0.2")
    monkeypatch.setattr(discovery, "_try_http_probe", lambda *_a, **_k: rows)
    monkeypatch.setattr(discovery.requests, "get", Network({}, at=0).get)
    reply = tools["discover_printers"](timeout=0.5)
    assert [p["host"] for p in reply["printers"]] == ["192.0.2.4"]
    assert [line.split(" answered")[0] for line in reply["could_not_search"]] == ["The printer at 192.0.2.9:7125"]
    json.dumps(reply)
