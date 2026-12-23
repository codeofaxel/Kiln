"""The report of a printer with one nozzle fixed on the left and a rack of six
places for the right, cut to what the tests read."""

from __future__ import annotations

from typing import Any

from kiln.printers.bambu import BambuAdapter
from tests._tool_slot_prints import BLACK, GRAY, RED, WHITE
from tests.test_bambu_one_color_start_by_slot import _adapter

H2C = {"model": "bambu_h2c", "serial": "31B00A000000001"}
#: The nozzle on each place of the rack, by the number the printer gives the place.
RACK = {16: 0.2, 17: 0.4, 18: 0.4, 20: 0.4, 21: 0.4}
#: The place the mounted nozzle came from.
FROM_PLACE = 19


def nozzles(left: float | None = 0.4, mounted: float | None = 0.6, rack: dict[int, float] | None = None) -> dict[str, Any]:
    """The ``device.nozzle`` part of a report; ``None`` for a nozzle that is out."""
    fitted = {0: mounted, 1: left, **(RACK if rack is None else rack)}
    info = [
        {"id": number, "diameter": size, "type": "HS00" if size == 0.2 else "HS01", "stat": 0, "wear": 0.0,
         "fila_id": "", "color_m": "00000000"}
        for number, size in fitted.items() if size is not None
    ]
    return {
        "exist": sum(1 << row["id"] for row in info), "info": info, "src_id": FROM_PLACE, "tar_id": FROM_PLACE,
        "state": 0,
    }


def report(**fitted: Any) -> dict[str, Any]:
    """A printer that is ready for a print, with an ordinary four-slot AMS that feeds the left nozzle.
    What it says is its nozzle is the one mounted on the right."""
    mounted = fitted.get("mounted", 0.6) or 0.4
    return {
        "ams": {"ams": [{"id": "0", "info": "1103", "tray": [
            {"id": str(i), "tray_type": "PLA", "tray_color": color + "FF", "remain": 80}
            for i, color in enumerate([RED, BLACK, WHITE, GRAY])]}], "tray_now": "255"},
        "device": {"nozzle": nozzles(**fitted)},
        "gcode_state": "IDLE", "print_error": 0, "sdcard": False,
        "nozzle_diameter": f"{mounted:g}", "nozzle_type": f"HS01-{mounted:g}",
    }


def h2c(**fitted: Any) -> BambuAdapter:
    """The printer with those nozzles fitted; its MQTT only records."""
    return _adapter(report(**fitted), **H2C)
