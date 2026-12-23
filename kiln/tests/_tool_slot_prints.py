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


def _slice_record(
    colors: list[str], used: list[int], tools: list[str] | None, sides: list[int] | None,
    groups: list[int] | None = None,
) -> str:
    """The plate's own record.  With *sides* it also says what a file for a
    printer with a nozzle on each side does: every filament's side, the group
    each filament used prints with (*groups*, else one for each side), and one
    nozzle for each group."""
    by_side = {side: n for n, side in enumerate(sorted({sides[i] for i in used}))} if sides else {}
    of = {i: groups[i] if groups else by_side[sides[i]] for i in used} if sides else {}
    kind = {i: tools[i] if tools else "Standard" for i in used}
    rows = "".join(
        f'<filament id="{i + 1}" type="PLA" color="#{colors[i]}" used_g="2.00"'
        + (f' group_id="{of[i]}" nozzle_diameter="0.40"' if sides else "")
        + f' volume_type="{kind[i]}"/>'
        for i in used
    )
    nozzles = "".join(
        f'<nozzle id="{n}" extruder_id="{side}" nozzle_diameter="0.4" volume_type="{what}"/>'
        for n, side, what in sorted({(of[i], sides[i], kind[i]) for i in of})
    )
    maps = f'<metadata key="filament_maps" value="{" ".join(map(str, sides))}"/>' if sides else ""
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><config><plate><metadata key="index" value="1"/>'
        f'<metadata key="weight" value="{2.0 * len(used):.2f}"/>{maps}{rows}{nozzles}</plate></config>'
    )


def plate(
    path: Path, colors: list[str], *, tools: list[str] | None = None, sides: list[int] | None = None,
    groups: list[int] | None = None, **shape: Any,
) -> Path:
    """A sliced plate archive the upload door accepts; *tools* is the kind of
    tool its record names for each filament and *sides* the side of the
    printer each one prints from (1 left, 2 right), none unless given.  With
    *groups*, the nozzle each filament shares or has to itself, the file also
    lists the order its filaments come in, as a slicer's own does."""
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
        if tools or sides:
            zf.writestr("Metadata/slice_info.config", _slice_record(colors, used, tools, sides, groups))
        if groups:
            zf.writestr("Metadata/filament_sequence.json", json.dumps({"plate_1": {"sequence": [i + 1 for i in used]}}))
    assert bambu_3mf.bambu_archive_problems(path) == []
    return path


def starts(adapter: Any) -> list[dict[str, Any]]:
    """Every start the printer was sent."""
    sent = [json.loads(c.args[1]).get("print", {}) for c in adapter._mqtt_client.publish.call_args_list]
    return [copy.deepcopy(p) for p in sent if p.get("command") in ("project_file", "gcode_file")]


#: Each slot's color in a printer's own report of nine slots, eight of them loaded.
NINE_SLOT_COLORS = ("CA2525", "FFFFFF", "8C8C8C", "000000", "1976F9", "5C0242", "CA9625", None, "60F52A")


def nine_slot_report(**slots: Any) -> dict[str, Any]:
    """The report of a printer with an AMS 3H, as one gives it: a slot with
    nothing in it names no plastic and no color, and slot 8 feeds the tool for
    2.85 mm filament.  Changes go by number as in :func:`report`;
    ``s4=None`` empties a slot and its tool."""
    trays = [
        {"id": str(i), "state": 160, "print_status": 0} if color is None else
        {"id": str(i), "state": 27, "print_status": 1, "tray_type": "PLA", "tray_info_idx": "GFL99",
         "tray_color": color + "FF", "tray_diameter": "1.75", "remain": -1, "remain_g": -1, "tray_weight": "1000"}
        for i, color in enumerate(NINE_SLOT_COLORS)
    ]
    tools = [
        {"id": 16 + i, "addr_id": i, "diameter": 0.4, "type": "HT01" if i == 7 else "HS01", "stat": 160 if color else 1,
         "color_m": f"{color}FF" if color else "00000000", "fila_id": "GFL99" if color else "",
         "snow": 32 << 8 | i if color else 63488}
        for i, color in enumerate(NINE_SLOT_COLORS)
    ]
    filled = 0x17F << 28
    for key, change in slots.items():
        slot = int(key[1:]) - 1
        if key[0] == "s" and change is None:
            trays[slot] = {"id": str(slot), "state": 160, "print_status": 0}
            tools[slot].update(color_m="00000000", fila_id="", snow=65023, stat=1)
            filled &= ~(1 << 28 + slot)
        elif key[0] == "s":
            trays[slot].update(change)
            filled |= 1 << 28 + slot
        else:
            tools[slot].update(change)
    return {
        "ams": {
            "ams": [{"id": "32", "info": "240002006", "tray": trays}], "ams_exist_bits": "2000",
            "tray_exist_bits": f"{filled:x}", "tray_now": "255", "tray_pre": "255", "tray_tar": "255",
        },
        "device": {"nozzle": {"info": tools}},
        "gcode_state": "IDLE",
        "nozzle_diameter": "0.4",
        "print_error": 0,
        "sdcard": False,
    }
