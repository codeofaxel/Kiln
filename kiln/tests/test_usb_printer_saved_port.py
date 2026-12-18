"""A saved USB printer answers every door after a restart, named or not.

Adding a USB printer saves its port as the entry's ``host``.  A fresh Kiln
process (any restart) must open that port for a call that names no printer,
the same as for one that names it, at the saved speed, and must not open the
port a second time when the printer is already open under its saved name.
The USB adapter is stood in for by a recorder, so no port is opened here.
"""

from __future__ import annotations

import pytest
import yaml

import kiln.server as server

PORT = "/dev/cu.usbserial-1410"


class _Usb:
    """Stands in for the USB adapter: records each open."""

    opened: list[tuple[str, int]] = []

    def __init__(self, port: str, baudrate: int = 115200, **_kw) -> None:
        type(self).opened.append((port, baudrate))
        self.port, self.baudrate = port, baudrate
        self.name = "usb"


@pytest.fixture
def fresh_process(tmp_path, monkeypatch):
    """A Kiln process just started on a computer whose one saved printer is
    a USB one, with no printer settings in its environment."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("KILN_PRINTER_HOST", "KILN_PRINTER_TYPE", "KILN_PRINTER_PORT", "KILN_PRINTER_BAUDRATE"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / ".kiln" / "config.yaml"
    config.parent.mkdir(parents=True)

    def save(**entry) -> None:
        config.write_text(yaml.safe_dump({
            "printers": {"airwolf": {"type": "usb", "host": PORT, **entry}},
            "active_printer": "airwolf",
        }))
        server._reload_env_config()

    _Usb.opened = []
    monkeypatch.setattr(server, "SerialPrinterAdapter", _Usb)
    monkeypatch.setattr(server, "_adapter", None)
    monkeypatch.setattr(server, "_install_print_lifecycle_hooks", lambda: None)
    monkeypatch.setattr(server, "apply_declared_model", lambda *a, **k: None)
    monkeypatch.setattr("kiln.printers.base.apply_external_camera", lambda *a, **k: None)
    from kiln.registry import PrinterRegistry

    registry = PrinterRegistry()
    monkeypatch.setattr(server, "_get_registry", lambda: registry)
    return save, registry


def test_a_call_naming_no_printer_opens_the_saved_port(fresh_process):
    save, _registry = fresh_process
    save()

    adapter = server._get_adapter()

    assert (adapter.port, adapter.baudrate) == (PORT, 115200)


def test_it_opens_at_the_saved_speed(fresh_process):
    save, _registry = fresh_process
    save(baudrate=250000)

    assert server._get_adapter().baudrate == 250000


def test_named_and_unnamed_doors_open_the_same_port(fresh_process):
    save, _registry = fresh_process
    save(baudrate=250000)

    named = server._build_adapter_from_config_entry("airwolf", server._read_config_printers()["airwolf"])
    unnamed = server._get_adapter()

    assert (named.port, named.baudrate) == (unnamed.port, unnamed.baudrate) == (PORT, 250000)


def test_a_printer_already_open_under_its_name_is_not_opened_twice(fresh_process):
    save, registry = fresh_process
    save()
    already = _Usb(PORT)
    registry.register("airwolf", already)

    assert server._get_adapter() is already
    assert _Usb.opened == [(PORT, 115200)], "the port was opened a second time"


def test_with_nothing_saved_the_port_setting_still_works(fresh_process, tmp_path, monkeypatch):
    monkeypatch.setenv("KILN_PRINTER_HOST", "usb")
    monkeypatch.setenv("KILN_PRINTER_TYPE", "usb")
    monkeypatch.setenv("KILN_PRINTER_PORT", "/dev/ttyACM0")
    server._reload_env_config()

    assert server._get_adapter().port == "/dev/ttyACM0"
