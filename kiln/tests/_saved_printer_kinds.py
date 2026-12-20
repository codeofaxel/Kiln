"""Saved printers of every kind Kiln can save, for tests that open them.

``saved_entry`` gives a ``config.yaml`` entry for each kind in
``kiln.printer_backends.PRINTER_TYPES``, filled with each thing that kind
needs to connect.  ``stand_in_serial_module`` is a ``serial`` module whose
ports are Marlin stand-ins (``tests/_marlin_stand_in.py``) that print as an
open pyserial port does, so the real USB adapter opens one with no pyserial
installed.  ``found_creality`` stands in
for the network search a Creality adapter makes for its control service when
it is built.
"""

from __future__ import annotations

import types

from ._marlin_stand_in import MarlinStandIn

PORT = "/dev/kiln-stand-in-usb"

#: The server's own name for each kind's adapter class.
ADAPTER_CLASS = {
    "bambu": "BambuAdapter",
    "creality": "CrealityAdapter",
    "prusalink": "PrusaLinkAdapter",
    "elegoo": "ElegooAdapter",
    "moonraker": "MoonrakerAdapter",
    "octoprint": "OctoPrintAdapter",
    "duet": "DuetAdapter",
    "usb": "SerialPrinterAdapter",
}

#: A value for each thing a saved printer of some kind needs to connect.
NEED_VALUES = {"api_key": "K" * 32, "access_code": "12345678", "serial": "01P00A123456789"}


def saved_entry(kind: str, index: int = 0) -> dict[str, str]:
    """A saved printer of *kind*: a USB port, else a documentation address."""
    from kiln.printer_backends import backend_for

    entry = {"type": kind, "host": f"{PORT}-{index}" if kind == "usb" else f"192.0.2.{10 + index}"}
    for need in backend_for(kind).needs:
        entry[need.key] = NEED_VALUES[need.key]
    return entry


class OpenPort(MarlinStandIn):
    """A Marlin stand-in that prints as an open pyserial port does: with its
    object id, its port and its settings, so it differs per connection."""

    port = ""

    def __repr__(self) -> str:
        return (
            f"Serial<id=0x{id(self):x}, open={self.is_open}>(port={self.port!r}, baudrate=115200, "
            f"bytesize=8, parity='N', stopbits=1, timeout={self.timeout})"
        )

    __str__ = __repr__


def stand_in_serial_module() -> types.ModuleType:
    """A ``serial`` module whose every opened port is a new Marlin stand-in."""
    module = types.ModuleType("serial")

    def _open(*args, **kwargs):
        printer = OpenPort()
        printer.port = str(kwargs.get("port") or (args[0] if args else ""))
        printer.timeout = kwargs.get("timeout", printer.timeout)
        return printer

    module.Serial = _open
    module.SerialException = type("SerialException", (OSError,), {})
    return module


def found_creality(host: str, **_kwargs) -> types.SimpleNamespace:
    """The Creality control-service search, answering that it is at *host*."""
    return types.SimpleNamespace(candidates=[host], ok=True, resolved_url=f"http://{host}:7125", checks=[])
