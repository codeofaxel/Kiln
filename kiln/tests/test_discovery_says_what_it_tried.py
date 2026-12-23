"""A scan for printers says what it tried, and finds a printer the network
does not announce.

A scan that finds nothing is never a bare "0 printers": each search says what
it did, a search that could not run says why, and the reply says what the
person can do next.  A printer that never announces itself is still found by
the port it answers on, and is handed over as unconfirmed.
"""

from __future__ import annotations

import socket
import threading
import time
from unittest.mock import patch

import pytest

from kiln import discovery
from kiln.discovery import DiscoveredPrinter

_ANNOUNCE = (
    "NOTIFY * HTTP/1.1\r\n"
    "Host: 239.255.255.250:1990\r\n"
    "Server: UPnP/1.0\r\n"
    "Location: 127.0.0.1\r\n"
    "NT: urn:bambulab-com:device:3dprinter:1\r\n"
    "USN: 01P00A123456789\r\n"
    "DevName.bambu.com: Workshop P1S\r\n"
    "DevVersion.bambu.com: 01.08.00.00\r\n\r\n"
)


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def announce_port(monkeypatch) -> int:
    port = _free_udp_port()
    monkeypatch.setattr(discovery, "_BAMBU_ANNOUNCE_PORT", port)
    return port


def _announce_soon(port: int) -> threading.Thread:
    def send() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
            for _ in range(20):
                time.sleep(0.05)
                out.sendto(_ANNOUNCE.encode(), ("127.0.0.1", port))

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    return thread


def test_a_printer_that_announces_itself_is_heard_and_the_search_says_so(announce_port):
    report: list = []
    _announce_soon(announce_port)
    found = discovery._try_ssdp(timeout=1.5, report=report)
    assert [(p.host, p.serial, p.printer_type) for p in found] == [("127.0.0.1", "01P00A123456789", "bambu")]
    assert report == [{
        "method": "ssdp", "ran": True, "found": 1,
        "said": "Listened 2 seconds for Bambu Lab printers announcing themselves: one heard.",
    }]


def test_two_kiln_programs_on_one_computer_can_listen_at_once(announce_port):
    if not hasattr(socket, "SO_REUSEPORT"):
        pytest.skip("this system has no way for two programs to share the port")
    other_kiln = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    other_kiln.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    other_kiln.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    other_kiln.bind(("", announce_port))
    try:
        report: list = []
        discovery._try_ssdp(timeout=0.3, report=report)
    finally:
        other_kiln.close()
    assert report[0]["ran"] is True
    assert report[0]["said"] == "Listened 1 second for Bambu Lab printers announcing themselves: none heard."


def test_a_port_another_program_holds_is_said_never_a_silent_nothing(announce_port):
    holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    holder.bind(("", announce_port))
    try:
        report: list = []
        assert discovery._try_ssdp(timeout=0.3, report=report) == []
    finally:
        holder.close()
    assert report == [{"method": "ssdp", "ran": False, "found": 0, "said": discovery._PORT_TAKEN}]
    assert discovery._PORT_TAKEN == (
        "Could not listen for Bambu Lab printers announcing themselves: another program on this computer "
        "has that port to itself. Bambu Studio does while it is open; quit it and scan again."
    )


def test_a_printer_that_never_announces_itself_is_found_by_its_port(monkeypatch):
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    port = listener.getsockname()[1]
    assert discovery._port_answers("127.0.0.1", port, 0.5) is True
    listener.close()
    assert discovery._port_answers("127.0.0.1", port, 0.5) is False

    monkeypatch.setattr(discovery, "_port_answers", lambda host, p, _t: (host, p) == ("192.0.2.44", 8883))
    report: list = []
    found = discovery._try_lan_ports("192.0.2", timeout=5.0, report=report)
    assert [(p.host, p.port, p.printer_type, p.serial, p.api_available) for p in found] == [
        ("192.0.2.44", 8883, "bambu", "", False),
    ]
    assert report[0]["said"] == (
        "Checked every address on 192.0.2.x for Bambu Lab and Elegoo printers: one answered."
    )
    assert discovery.unconfirmed_note(found[0]) == (
        "Something at this address answers the way a Bambu Lab printer does. Kiln has not confirmed "
        "it is a printer: check the address against the one on the printer's own screen."
    )


def test_a_printer_heard_announcing_itself_is_kept_over_the_same_one_found_by_its_port():
    heard = DiscoveredPrinter("192.0.2.44", 8883, "bambu", serial="01P00A123456789", api_available=True, discovery_method="ssdp")
    by_port = DiscoveredPrinter("192.0.2.44", 8883, "bambu", discovery_method="lan_port")
    assert discovery._deduplicate([by_port, heard]) == [heard]
    assert discovery.unconfirmed_note(heard) is None


def test_every_search_runs_by_default_and_each_leaves_its_line(monkeypatch):
    ran: list[str] = []

    def search(name):
        def run(*args, report=None, **kwargs):
            ran.append(name)
            discovery._tell(report, name, ran=True, said=f"{name} looked.")
            return []
        return run

    monkeypatch.setattr(discovery, "_try_mdns", search("mdns"))
    monkeypatch.setattr(discovery, "_try_ssdp", search("ssdp"))
    monkeypatch.setattr(discovery, "_try_http_probe", search("http_probe"))
    monkeypatch.setattr(discovery, "_try_lan_ports", search("lan_port"))
    monkeypatch.setattr(discovery, "_detect_subnet", lambda: "192.0.2")
    report: list = []
    assert discovery.discover_printers(timeout=1.0, report=report) == []
    assert sorted(ran) == ["http_probe", "lan_port", "mdns", "ssdp"]
    assert discovery.nothing_found(report) == {
        "message": "Kiln found no printers on this network.",
        "searched": ["mdns looked.", "ssdp looked.", "http_probe looked.", "lan_port looked."],
        "next": discovery.ADD_BY_ADDRESS,
    }


def test_a_network_kiln_cannot_place_says_no_addresses_were_checked(monkeypatch):
    monkeypatch.setattr(discovery, "_detect_subnet", lambda: None)
    report: list = []
    discovery.discover_printers(timeout=0.5, methods=["http_probe", "lan_port"], report=report)
    told = discovery.nothing_found(report)
    assert told["message"] == "Kiln could not search this network for printers."
    assert told["searched"] == [discovery._NO_SUBNET, discovery._NO_SUBNET]


def test_a_pass_that_runs_out_of_time_says_how_far_it_got():
    assert discovery._checked("192.0.2", 120, 0, "Bambu Lab and Elegoo printers") == (
        "Checked 120 of the 254 addresses on 192.0.2.x for Bambu Lab and Elegoo printers "
        "before time ran out: none answered."
    )


def _tool():
    from kiln.plugins.printer_management_tools import plugin

    tools: dict = {}

    class _FakeMCP:
        def tool(self, *a, **kw):
            def deco(fn):
                tools[fn.__name__] = fn
                return fn
            return deco

    plugin.register(_FakeMCP())
    return tools["discover_printers"]


def test_the_tool_never_answers_a_bare_zero():
    def scan(timeout, report):
        discovery._tell(report, "ssdp", ran=False, said=discovery._PORT_TAKEN)
        discovery._tell(report, "lan_port", ran=True, said="Checked every address on 192.0.2.x for Bambu Lab and Elegoo printers: none answered.")
        return []

    with patch("kiln.discovery.discover_printers", side_effect=scan):
        reply = _tool()(timeout=1.0)
    assert reply["success"] is True and reply["count"] == 0 and reply["printers"] == []
    assert reply["message"] == "Kiln found no printers on this network, and part of the search could not run."
    assert reply["searched"] == [
        discovery._PORT_TAKEN,
        "Checked every address on 192.0.2.x for Bambu Lab and Elegoo printers: none answered.",
    ]
    assert reply["next"].startswith("A printer can still be added by its address")
    assert "`register_printer`" in reply["next"]


def test_the_tool_hands_over_a_printer_found_by_its_port_as_unconfirmed_with_what_it_needs():
    by_port = DiscoveredPrinter("192.0.2.44", 8883, "bambu", discovery_method="lan_port")

    def scan(timeout, report):
        discovery._tell(report, "ssdp", ran=False, said=discovery._PORT_TAKEN)
        return [by_port]

    with patch("kiln.discovery.discover_printers", side_effect=scan):
        reply = _tool()(timeout=1.0)
    assert reply["message"] == "Found 1 printer on this network."
    assert reply["could_not_search"] == [discovery._PORT_TAKEN]
    entry = reply["printers"][0]
    assert entry["address"] == "192.0.2.44" and entry["unconfirmed"].startswith("Something at this address answers the way a Bambu Lab printer does.")
    needed = [need["name"] for need in entry["to_connect"]["still_needed"]]
    assert "serial number" in needed and "LAN access code" in needed


def test_the_terminal_says_what_each_search_did_when_nothing_is_found():
    from click.testing import CliRunner

    from kiln.cli.main import cli

    def scan(timeout, subnet, methods, report):
        discovery._tell(report, "ssdp", ran=False, said=discovery._PORT_TAKEN)
        return []

    with patch("kiln.cli.discovery.discover_printers", side_effect=scan):
        result = CliRunner().invoke(cli, ["discover"])
    assert result.exit_code == 0, result.output
    flat = " ".join(result.output.split())
    assert "another program on this computer has that port to itself" in flat
    assert "A printer can still be added by its address" in flat
