"""The report of a printer with one nozzle fixed on the left and a rack of six
places for the right, cut to what the tests read, and a stand-in that answers
what the printer is asked before a start."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

from kiln.printers.bambu import BambuAdapter
from tests._tool_slot_prints import BLACK, GRAY, RED, WHITE
from tests.test_bambu_one_color_start_by_slot import _adapter

H2C = {"model": "bambu_h2c", "serial": "31B00A000000001"}
#: The nozzle on each place of the rack, by the number the printer gives the place.
RACK = {16: 0.2, 17: 0.4, 18: 0.4, 20: 0.4, 21: 0.4}
#: The place the mounted nozzle came from.
FROM_PLACE = 19
#: What an AMS that feeds the left nozzle, the right one, or either says of itself.
FEEDS_LEFT, FEEDS_RIGHT, FEEDS_BOTH = "1103", "1003", "10002E03"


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


def report(*, box: str = FEEDS_LEFT, **fitted: Any) -> dict[str, Any]:
    """A printer that is ready for a print, with an ordinary four-slot AMS that feeds the left nozzle, or
    as *box* says.  What it says is its nozzle is the one mounted on the right."""
    mounted = fitted.get("mounted", 0.6) or 0.4
    return {
        "ams": {"ams": [{"id": "0", "info": box, "tray": [
            {"id": str(i), "tray_type": "PLA", "tray_color": color + "FF", "remain": 80}
            for i, color in enumerate([RED, BLACK, WHITE, GRAY])]}], "tray_now": "255"},
        "device": {"nozzle": nozzles(**fitted)},
        "gcode_state": "IDLE", "print_error": 0, "hms": [], "sdcard": False,
        "nozzle_diameter": f"{mounted:g}", "nozzle_type": f"HS01-{mounted:g}",
    }


def h2c(**fitted: Any) -> BambuAdapter:
    """The printer with those nozzles fitted; its MQTT only records."""
    return _adapter(report(**fitted), **H2C)


ASK = "get_auto_nozzle_mapping"


class Rack:
    """The printer behind an adapter: it sends its report when it is asked for one, and answers which nozzle
    each filament prints from with *places*, one for each filament of the file (or a whole answer of its own).
    Its AMS feeds both nozzles."""

    def __init__(self, places: Any, *, says: dict[str, Any] | None = None, **fitted: Any) -> None:
        fitted = {"box": FEEDS_BOTH, **fitted}
        self.places, self.says = places, says or report(**fitted)
        self.adapter = h2c(**fitted)
        self.sent: list[dict[str, Any]] = []
        self.before_answer: Callable[[], None] | None = None
        done = self.adapter._mqtt_client.publish.return_value
        self.adapter._mqtt_client.publish.side_effect = lambda _topic, body, **_kw: (self._hears(json.loads(body)), done)[1]
        self.adapter._ANSWER_WAIT_S = 0.2
        self.push(self.says)

    def push(self, status: dict[str, Any]) -> None:
        self._tells({"command": "push_status", **copy.deepcopy(status)})

    def _tells(self, said: dict[str, Any]) -> None:
        self.adapter._on_message(None, None, type("Message", (), {"payload": json.dumps({"print": said}).encode()}))

    def _hears(self, body: dict[str, Any]) -> None:
        self.sent.append(body)
        if body.get("pushing", {}).get("command") == "pushall":
            self.push(self.says)
        asked = body.get("print", {})
        if asked.get("command") != ASK:
            return
        if self.before_answer is not None:
            self.before_answer()
        if self.places is None:
            return
        whole = self.places if isinstance(self.places, dict) else {
            "result": "success", "reason": "", "errno": 0, "mapping": [*self.places, *[-1] * (33 - len(self.places))],
        }
        self._tells({"command": ASK, "sequence_id": asked["sequence_id"], **whole})

    @property
    def asked(self) -> list[dict[str, Any]]:
        """Each question about its nozzles, in order."""
        return [body["print"] for body in self.sent if body.get("print", {}).get("command") == ASK]

    @property
    def started(self) -> list[dict[str, Any]]:
        """Each start it was sent."""
        return [body["print"] for body in self.sent if body.get("print", {}).get("command") in ("project_file", "gcode_file")]
