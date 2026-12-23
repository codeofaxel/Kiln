"""A printer's identity is a fact about the machine, never an object's printed form.

``kiln.registry.machine_fingerprint`` is what one machine is counted, named,
announced to Kiln's servers, kept apart in its print history and held to the
one-printer rule by, in this process and in every other.  For every kind of
printer Kiln can save (``kiln.printer_backends.PRINTER_TYPES``): two adapters
built from the same saved settings have one identity, it names the machine
(no object id), and it holds no memory address or printed object.  A USB
printer's identity is its port: the same however its connection stands.  The
last test proves the check catches the printed form of a connection object.
"""

from __future__ import annotations

import contextlib
import re
import sys

import pytest

import kiln.server as server
from kiln.printer_backends import PRINTER_TYPES
from kiln.registry import machine_fingerprint, stable_machine_fingerprint

from ._saved_printer_kinds import found_creality, saved_entry, stand_in_serial_module

#: What an object's printed form leaves in a string: a memory address, an
#: ``id=``, or angle brackets.
_PRINTED_OBJECT = re.compile(r"0x[0-9a-f]{4,}|\bid=|<|object at", re.IGNORECASE)


def _printed_object(identity: str) -> bool:
    return bool(_PRINTED_OBJECT.search(identity))


@pytest.fixture
def builds(monkeypatch):
    """Build real adapters from saved settings; disconnect them afterwards."""
    monkeypatch.setitem(sys.modules, "serial", stand_in_serial_module())
    monkeypatch.setattr("kiln.printers.creality.diagnose_creality_moonraker", found_creality)
    made: list = []

    def build(entry: dict):
        adapter = server._build_adapter_from_config_entry("airwolf", entry)
        made.append(adapter)
        return adapter

    yield build
    for adapter in made:
        with contextlib.suppress(Exception):  # teardown must never mask a failure
            adapter.disconnect()


@pytest.mark.parametrize("kind", PRINTER_TYPES)
def test_one_saved_printer_has_one_identity_naming_the_machine(builds, kind):
    entry = saved_entry(kind)
    first, second = builds(entry), builds(entry)

    identity = machine_fingerprint(first)
    assert machine_fingerprint(second) == identity
    assert stable_machine_fingerprint(first) == identity
    assert not _printed_object(identity), identity


def test_a_usb_printers_identity_is_its_port_however_the_connection_stands(builds):
    adapter = builds(saved_entry("usb"))
    identity = machine_fingerprint(adapter)

    adapter._serial.timeout = 15.0  # a long command in flight
    during = machine_fingerprint(adapter)
    adapter.disconnect()
    closed = machine_fingerprint(adapter)

    assert identity == during == closed == f"serial:host:{saved_entry('usb')['host']}"


def test_an_attribute_holding_an_object_is_never_read_as_a_serial():
    class _Handle:
        def __str__(self) -> str:
            return "Serial<id=0x10bc572b0, open=True>(port='/dev/ttys000')"

    class _Adapter:
        name = "fake"
        _serial = _Handle()
        host = "192.0.2.5"

    assert machine_fingerprint(_Adapter()) == "fake:host:192.0.2.5"


def test_the_check_catches_a_printed_object():
    """The check above can fail: the printed form of a pyserial handle is caught."""
    assert _printed_object(
        "serial:serial:serial<id=0x107b58070, open=true>(port='/dev/ttys000', baudrate=115200, timeout=10)"
    )
