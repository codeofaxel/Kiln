"""Shared pieces for the tests of prints in several colors on a printer whose
filament slots each feed a tool of their own: its report with five spools
loaded, a sliced plate in any colors, and what the printer was sent."""

from __future__ import annotations

import copy
import io
import json
import zipfile
from pathlib import Path
from typing import Any

from kiln.printers import bambu_3mf

#: The test colors loaded in slots 1 to 5.
ORANGE, WHITE, BLACK, GRAY, RED = "F99963", "FFFFFF", "161616", "8E9089", "DE4343"
#: The color a slot reports before anybody picks one.
UNPICKED = "474747"

EMPTY_SLOT = {"tray_type": "", "tray_color": "00000000", "remain": -1, "remain_g": -1, "tray_weight": "-1"}
EMPTY_TOOL = {"color_m": "00000000", "fila_id": ""}


def report(**slots: Any) -> dict[str, Any]:
    """The printer's report, with slot changes by number: ``s3={"tray_color": "474747FF"}``
    edits the slot, ``t3={"diameter": 0.6}`` the tool it feeds, and ``t3=None`` takes the tool out."""
    colors = (ORANGE, WHITE, BLACK, GRAY, RED)
    trays = [
        {"id": str(i), "tray_type": "PLA", "tray_color": color + "FF", "remain": -1,
         "remain_g": 180, "tray_weight": "1000"}
        for i, color in enumerate(colors)
    ]
    trays.extend({"id": str(i), **EMPTY_SLOT} for i in range(len(colors), 7))
    tools = [
        {"id": 16 + i, "addr_id": i, "diameter": 0.4, "color_m": color + "FF", "fila_id": "GFL99"}
        for i, color in enumerate(colors)
    ]
    out = {
        "ams": {"ams": [{"id": "33", "info": "140001007", "tray": trays}], "tray_now": "255"},
        "device": {"nozzle": {"info": tools}},
        "gcode_state": "IDLE",
        "nozzle_diameter": "0.4",
        "print_error": 0,
        "sdcard": False,
    }
    for key, change in slots.items():
        number = int(key[1:]) - 1
        if key[0] == "s":
            trays[number].update(change)
        elif change is None:
            out["device"]["nozzle"]["info"] = tools = [t for t in tools if t["addr_id"] != number]
        else:
            next(t for t in tools if t["addr_id"] == number).update(change)
    return out


def gcode(
    colors: list[str], *, types: list[str] | None = None, grams: list[float] | None = None,
    nozzle: float = 0.4, used: list[int] | None = None,
) -> str:
    """A sliced plate that lays plastic with each filament in *used* (all, unless given)."""
    used = list(range(len(colors))) if used is None else used
    types = types or ["PLA"] * len(colors)
    grams = grams or [2.0] * len(used)
    lines = [
        "; HEADER_BLOCK_START", "; BambuStudio 02.09.02.65", "; total estimated time: 1h 3m 12s",
        "; total layer number: 2",
        "; total filament weight [g] : " + ",".join(f"{g:.2f}" for g in grams),
        "; filament: " + ",".join(str(i + 1) for i in used), "; HEADER_BLOCK_END",
        "; CONFIG_BLOCK_START", "; filament_colour = " + ";".join(f"#{c}" for c in colors),
        "; filament_type = " + ";".join(types), f"; nozzle_diameter = {nozzle:g}",
        "; CONFIG_BLOCK_END", "G28", "G90", "M83", "M140 S55",
    ]
    for layer in (0.2, 0.4):
        for i in used:
            lines += [f"T{i}", f"G1 Z{layer} F600", f"G1 X{100 + i * 5} Y100 F6000", f"G1 X{104 + i * 5} Y104 E0.5 F1200"]
    return "\n".join([*lines, "M104 S0", "M140 S0", ""])


def plate(path: Path, colors: list[str], **shape: Any) -> Path:
    """A sliced plate archive the upload door accepts."""
    from PIL import Image

    def png(w: int, h: int) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (w, h), (40, 120, 200)).save(buf, format="PNG")
        return buf.getvalue()

    used = shape.get("used")
    used = list(range(len(colors))) if used is None else used
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode(colors, **shape))
        zf.writestr("Metadata/plate_1.json", json.dumps({
            "filament_colors": [f"#{colors[i]}" for i in used], "filament_ids": used, "version": 2,
        }))
        for slot, (w, h) in bambu_3mf._BAMBU_THUMBNAIL_SPECS.items():
            zf.writestr(slot, png(w, h))
        zf.writestr("Metadata/plate_no_light_1.png", png(512, 512))
    assert bambu_3mf.bambu_archive_problems(path) == []
    return path


def starts(adapter: Any) -> list[dict[str, Any]]:
    """Every start the printer was sent."""
    sent = [json.loads(c.args[1]).get("print", {}) for c in adapter._mqtt_client.publish.call_args_list]
    return [copy.deepcopy(p) for p in sent if p.get("command") in ("project_file", "gcode_file")]
