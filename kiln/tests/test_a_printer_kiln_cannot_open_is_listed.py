"""A saved printer Kiln cannot open is listed as offline, never an error.

A USB printer's port is opened when Kiln first uses it, and that fails when
the cable is out, the printer is off, or another program holds the port.  A
networked Creality printer is asked for its control service at that moment,
and one that is off does not answer.  The several-printer read (``fleet_status``, and ``printer_status`` given names)
then answers with that printer as one offline row under its saved name, and
lists it as usual once the port opens.  Asked here the way a call from the
web is: through the bridge's own tool caller.
"""

from __future__ import annotations

import contextlib
import sys
import types

import pytest
import yaml

import kiln.registry as registry_module
import kiln.server as server
from kiln import bridge_client
from kiln.printers import PrinterError
from kiln.registry import PrinterRegistry

from ._saved_printer_kinds import stand_in_serial_module

SAVED = "airwolf"
PORT = "COM3"
#: What the serial library says on Windows, for a port that is not there and
#: for one another program has open.
REFUSALS = {
    "the port is not there":
        "could not open port 'COM3': FileNotFoundError(2, 'The system cannot find the file specified.', None, 2)",
    "another program has the port":
        "could not open port 'COM3': PermissionError(13, 'Access is denied.', None, 5)",
}


@pytest.fixture
def usb_computer(tmp_path, monkeypatch):
    """A Kiln process just started on a computer whose one saved printer is a
    USB one.  Yields ``refuse(words)``: the port fails to open with *words*,
    or opens again with ``None``."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (
        "KILN_PRINTER_HOST", "KILN_PRINTER_TYPE", "KILN_PRINTER_PORT", "KILN_PRINTER_BAUDRATE",
        "KILN_PRINTER_API_KEY", "KILN_PRINTER_MODEL", "KILN_PRINTER_CONFIG_IGNORE_YAML",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)

    serial = stand_in_serial_module()
    opens = serial.Serial
    monkeypatch.setitem(sys.modules, "serial", serial)

    def refuse(words: str | None) -> None:
        def cannot_open(*_a, **_k):
            raise serial.SerialException(words)

        serial.Serial = opens if words is None else cannot_open

    registry = PrinterRegistry()
    monkeypatch.setattr(registry_module, "_registry_singleton", registry)
    monkeypatch.setattr(server, "_registry", registry)
    monkeypatch.setattr(server, "_adapter", None)
    monkeypatch.setattr(server, "_runtime_config_resolved", False)

    config = tmp_path / ".kiln" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(yaml.safe_dump({
        "printers": {SAVED: {"type": "usb", "host": PORT, "printer_model": "ender3"}},
        "active_printer": SAVED,
    }))
    yield refuse
    for adapter in {id(a): a for a in registry.list_all().values()}.values():
        with contextlib.suppress(Exception):  # teardown must never mask a failure
            adapter.disconnect()


@pytest.mark.parametrize("words", REFUSALS.values(), ids=REFUSALS.keys())
@pytest.mark.parametrize(
    ("tool", "args"),
    [("fleet_status", {}), ("printer_status", {"printer_names": [SAVED]})],
    ids=["every printer", "the printer named"],
)
def test_a_usb_printer_whose_port_will_not_open_is_one_offline_row(usb_computer, words, tool, args):
    usb_computer(words)
    bridge_client._default_tool_caller()  # the bridge's start
    reply = getattr(server, tool)(**args)
    assert reply["success"] is True, reply
    assert reply["count"] == 1
    (row,) = reply["printers"]
    assert (row["name"], row["backend"], row["model"]) == (SAVED, "serial", "ender3")
    assert (row["connected"], row["state"]) == (False, "offline")
    assert reply["offline_printers"] == [SAVED]
    assert reply["idle_printers"] == [] and reply["busy_printers"] == []


def test_a_creality_printer_that_is_off_is_one_offline_row(usb_computer, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "kiln.printers.creality.diagnose_creality_moonraker",
        lambda host, **_k: types.SimpleNamespace(
            candidates=[host], ok=False, resolved_url=None, checks=[], likely_cause="", user_message="", next_steps=[],
        ),
    )
    (tmp_path / ".kiln" / "config.yaml").write_text(yaml.safe_dump({
        "printers": {"shop": {"type": "creality", "host": "192.0.2.7", "printer_model": "creality_k1"}},
        "active_printer": "shop",
    }))
    bridge_client._default_tool_caller()
    reply = server.fleet_status()
    assert reply["success"] is True, reply
    (row,) = reply["printers"]
    assert (row["name"], row["backend"], row["model"]) == ("shop", "creality", "creality_k1")
    assert (row["connected"], row["state"]) == (False, "offline")
    assert reply["offline_printers"] == ["shop"]


def test_the_web_gets_the_list_too(usb_computer):
    usb_computer(REFUSALS["another program has the port"])
    call = bridge_client._default_tool_caller()
    answer = bridge_client.handle_relay_request(
        {"request_id": "1", "tool_name": "fleet_status", "args": {}}, call_tool=call, fetch_artifact=lambda _t: "",
    )
    assert answer["ok"] is True
    assert answer["result"]["success"] is True, answer
    assert answer["result"]["offline_printers"] == [SAVED]


def test_it_is_listed_as_usual_once_the_port_opens(usb_computer):
    usb_computer(REFUSALS["the port is not there"])
    bridge_client._default_tool_caller()
    assert server.fleet_status()["disconnected_count"] == 1
    usb_computer(None)
    reply = server.fleet_status()
    assert reply["success"] is True, reply
    assert reply["count"] == 1 and reply["connected_count"] == 1, reply


def test_the_row_has_the_fields_of_any_printer_that_did_not_answer(usb_computer):
    """One shape for an offline printer, whichever way Kiln failed to reach it."""

    class Silent:
        name = "octoprint"
        host = "http://127.0.0.1:9"

        def get_state(self):
            raise PrinterError("no answer")

    registry = PrinterRegistry()
    registry.register("shop", Silent())
    (offline,) = registry.get_fleet_status()
    usb_computer(REFUSALS["the port is not there"])
    server.ensure_runtime_config()
    (row,) = server.fleet_status()["printers"]
    assert set(row) == set(offline)
