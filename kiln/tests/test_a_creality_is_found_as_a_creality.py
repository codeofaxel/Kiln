"""A Creality printer Kiln finds is offered as a Creality.

Set up as one, its filament box, its slots and its camera are Kiln's to read;
set up as a plain Klipper printer it has none of them.  So the scan, the typed
address and every setup door say Creality for a printer that says so itself,
and for no other.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from kiln import discovery
from kiln.discovery import DiscoveredPrinter
from kiln.multi_material import multi_material_status
from kiln.printer_profile_ids import CREALITY_MODEL_CODES
from kiln.printers.creality import CrealityAdapter

from ._printers_on_a_network import (
    ANY,
    ENDLESS,
    KEEPS_WAITING_S,
    NEVER,
    WANTS_A_KEY,
    Answer,
    StandIn,
    at_home,
    k2_plus,
    klipper,
    own_page,
    page,
    said,
    with_mainsail,
)
from ._save_doors import Doors

Put = Callable[[dict[int, dict[str, Answer]]], StandIn]


@pytest.fixture
def put(monkeypatch) -> Iterator[Put]:
    """``put(ports)``: a printer on this computer's network, answering at *ports*."""
    printers: list[StandIn] = []

    def add(ports: dict[int, dict[str, Answer]]) -> StandIn:
        printers.append(StandIn(ports))
        at_home(monkeypatch, printers[-1])
        return printers[-1]

    yield add
    for printer in printers:
        printer.close()


def _tool() -> Callable[..., dict[str, Any]]:
    from kiln.plugins.printer_management_tools import plugin

    tools: dict[str, Any] = {}

    class _Server:
        def tool(self, *_a: Any, **_k: Any) -> Any:
            return lambda fn: tools.setdefault(fn.__name__, fn)

    plugin.register(_Server())
    return tools["discover_printers"]


def _types_at_its_address() -> list[str]:
    return [p.printer_type for p in discovery.probe_host("127.0.0.1", timeout=2.0)]


def test_a_scan_offers_it_as_a_creality_with_nothing_left_to_ask_or_switch_on(put):
    printer = put(k2_plus())
    for _ in range(2):
        reply = _tool()(timeout=0.5)
        assert reply["count"] == 1, reply
        entry = reply["printers"][0]
        assert entry["printer_type"] == "creality"
        assert entry["address"] == f"127.0.0.1:{printer.at[7125]}"
        assert (entry["name"], entry["version"], entry["api_available"]) == ("K2Plus-0A1B", "ready", True)
        assert entry["suggested_name"] == "k2plus-0a1b"
        assert entry["to_connect"] == {"still_needed": [], "first": []}


def test_its_address_typed_by_hand_says_the_same(put):
    printer = put(k2_plus())
    found = discovery.probe_host("127.0.0.1", timeout=2.0)
    assert [(p.printer_type, p.port, p.name) for p in found] == [("creality", printer.at[7125], "K2Plus-0A1B")]


def test_registering_what_the_scan_offered_reaches_its_filament_box(put, monkeypatch, tmp_path):
    from kiln import server

    put(k2_plus())
    doors = Doors(monkeypatch, tmp_path)
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    offered = _tool()(timeout=0.5)["printers"][0]
    reply = server.register_printer(
        name=offered["suggested_name"], printer_type=offered["printer_type"], host=offered["address"],
        printer_model="K2 Plus",
    )
    assert reply["success"] is True, reply
    printer = doors.registry.get("k2plus-0a1b")
    assert isinstance(printer, CrealityAdapter)
    box = multi_material_status(printer)
    assert (box.kind, box.num_slots) == ("cfs", 4)
    assert [(slot.name, slot.material) for slot in box.slots] == [
        ("1A", "UNKNOWN"), ("1B", "PETG-CF"), ("1C", "PLA"), ("1D", "PLA"),
    ]


def test_kiln_setup_saves_what_the_scan_offered_as_a_creality(put, monkeypatch, tmp_path):
    from kiln.cli.main import cli

    printer = put(k2_plus())
    doors = Doors(monkeypatch, tmp_path)
    doors._model = "k2_plus"
    done = CliRunner().invoke(cli, ["setup"], input="1\nmy-k2\nn\nn\nn\nn\n")
    entry = doors.saved().get("my-k2") or {}
    assert (entry.get("type"), entry.get("host")) == ("creality", f"http://127.0.0.1:{printer.at[7125]}"), done.output
    assert "API key" not in done.output, done.output


#: "F039" stands for one that came out after this Kiln did.
@pytest.mark.parametrize("model", [
    *CREALITY_MODEL_CODES, "F039", "K1", "K1 Max", "K1C", "K1 SE", "CR-K1 Max", "K1C_CFS-C", "Ender-3 V3",
])
def test_every_model_creality_names_is_a_creality(put, model):
    put({7125: klipper(), 80: own_page(model)})
    assert _types_at_its_address() == ["creality"]


#: What the usual web port of a Klipper printer of some other make answers there.
ANOTHER_MAKERS: dict[str, dict[str, Answer]] = {
    "its web page, whatever is asked": {ANY: page()},
    "nothing there": {ANY: page(404)},
    "a login": {ANY: page(401)},
    "a model of another maker's": own_page("Voron 2.4"),
    "a control pad that runs any maker's printer": own_page("Sonic Pad"),
    "a model Kiln does not know": own_page("FT-008"),
    "a number for a model": own_page(8),
    "no hardware address": {"/info": said({"model": "F008"})},
    "a list": {"/info": said(["F008"])},
    "nothing at all": {"/info": said(None)},
    "a page that is not the JSON it says": {"/info": (200, b"{", "application/json")},
    "a page nested past reading": {"/info": (200, b"[" * 200_000, "application/json")},
}


@pytest.mark.parametrize("web", ANOTHER_MAKERS.values(), ids=ANOTHER_MAKERS)
def test_a_klipper_printer_of_another_make_is_never_called_a_creality(put, web):
    put({7125: klipper("voron"), 80: web})
    assert _types_at_its_address() == ["moonraker"]


def test_a_name_its_owner_gave_it_does_not_make_it_a_creality(put):
    put({7125: klipper("K2Plus-0A1B")})
    assert _types_at_its_address() == ["moonraker"]
    assert [p.printer_type for p in discovery.discover_printers(timeout=0.5)] == ["moonraker"]


@pytest.mark.parametrize("web", [{ANY: NEVER}, {"/info": ENDLESS, ANY: page(404)}], ids=["never answers", "never ends"])
def test_a_page_that_keeps_kiln_waiting_costs_a_scan_little_and_no_printer(put, monkeypatch, web):
    monkeypatch.setattr(discovery, "_ANSWER_TIMEOUT_S", 0.3)
    monkeypatch.setattr(discovery, "_ANSWER_AGAIN_S", 0.1, raising=False)
    put({7125: klipper("voron"), 80: web})
    started = time.monotonic()
    found = discovery.discover_printers(timeout=0.5)
    assert [(p.printer_type, p.name) for p in found] == [("moonraker", "voron")]
    assert time.monotonic() - started < KEEPS_WAITING_S / 2


def test_only_a_printer_that_answered_as_klipper_is_asked_who_made_it(put):
    octoprint = put({80: {"/api/version": said({"server": "1.9.3", "text": "OctoPrint 1.9.3"})}})
    assert [p.printer_type for p in discovery.discover_printers(timeout=0.5)] == ["octoprint"]
    assert (80, "/info") not in octoprint.asked
    mainsail = put(with_mainsail())
    assert [p.printer_type for p in discovery.discover_printers(timeout=0.5)] == ["moonraker"]
    assert mainsail.asked.count((80, "/info")) == 1


@pytest.mark.parametrize("first", ["announced", "asked"])
def test_one_that_also_announces_itself_is_one_creality(put, monkeypatch, first):
    printer = put(k2_plus())
    announced = [
        DiscoveredPrinter("127.0.0.1", printer.at[80], "unknown", name="k2.local.", api_available=True, discovery_method="mdns"),
        DiscoveredPrinter("127.0.0.1", printer.at[7125], "moonraker", name="k2.local.", api_available=True, discovery_method="mdns"),
    ]
    asked = discovery._try_http_probe("127.0.0", timeout=0.5)
    both = [*announced, *asked] if first == "announced" else [*asked, *announced]
    monkeypatch.setattr(discovery, "DEFAULT_METHODS", ("mdns",))
    with patch.object(discovery, "_try_mdns", return_value=both):
        found = discovery.discover_printers(timeout=0.5)
    assert [(p.printer_type, p.port) for p in found] == [("creality", printer.at[7125])]


def test_one_that_wants_its_key_is_named_as_a_creality_that_needs_it(put):
    printer = put({7125: WANTS_A_KEY, 80: own_page()})
    reply = _tool()(timeout=0.5)
    assert reply["printers"] == []
    told = reply["searched"][-1]
    assert told.startswith(f"The printer at 127.0.0.1:{printer.at[7125]} answered and asked for its key.")
    assert "this Creality (Klipper/Moonraker) printer" in told and "Moonraker API key" in told
    assert _types_at_its_address() == ["creality"]


def test_a_creality_set_up_by_hand_is_still_told_what_to_switch_on():
    from kiln.printer_backends import backend_for, connection_guide, setup_summary

    first = backend_for("creality").first
    assert first and connection_guide("creality", discovered=False)["first"] == list(first)
    assert first[0] in setup_summary()
    # A Bambu Lab printer answers a scan with its switches off, so it is told either way.
    assert connection_guide("bambu", discovered=True)["first"] == list(backend_for("bambu").first)


def test_a_page_slow_to_open_is_still_read(put):
    printer = put(k2_plus())
    printer.slow["/info"] = 1.0
    assert [p.printer_type for p in discovery.discover_printers(timeout=0.5)] == ["creality"]
    assert _types_at_its_address() == ["creality"]
