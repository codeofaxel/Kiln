"""Which side of the printer a sliced file prints from, on a Bambu model with one nozzle fixed on the left and
a rack of hotends for the right.

A start of a print from the right side has to say which hotend on the rack each filament uses; a print from
the left side needs nothing said.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "HOTEND_CODE", "LEFT", "MODELS", "RIGHT", "SIDE_NAMES", "Hotend", "fitted_hotends", "side_fed",
    "sides_by_filament", "sides_of_file", "sizes_of_file", "start_hold",
]

#: The models that keep a rack of hotends for their right side.
MODELS = frozenset({"bambu_h2c"})
#: The sides, as a sliced file numbers them.
LEFT, RIGHT = 1, 2
_SIDES = frozenset({LEFT, RIGHT})
#: What a person is told each side is called.
SIDE_NAMES = {LEFT: "left", RIGHT: "right"}
#: How the printer's report numbers its nozzles: the one mounted on the right, the one fixed on the left, and
#: the first place of the rack.
_MOUNTED, _FIXED, _FIRST_PLACE = 0, 1, 16
#: The bits of a nozzle's ``stat`` that say its reading or the nozzle itself is in doubt.
_STAT_IN_DOUBT = 0b111
#: A start that has to say which hotend on the rack to use, and doesn't.
HOTEND_CODE = "RACK_HOTEND_NOT_CHOSEN"

#: Lines read from the top of a plate, enough for the slicer's settings and the start routine after them.
_HEAD_LINES = 4000
_MAP_LINE = re.compile(r";\s*filament_map\s*=\s*([\d,\s]+)$")
#: The start routine's line for the nozzle it gets ready first, by the printer's own number for it.
_FIRST_NOZZLE = re.compile(r"G151\s+P([01])\b")


def sides_of_file(path: str, plate: int) -> frozenset[int]:
    """The sides plate *plate* of the sliced file at *path* lays plastic from
    (:data:`LEFT`, :data:`RIGHT`), by every place the file says it: the
    nozzles its record lists, each filament's side, and the nozzle its start
    routine gets ready first.  Empty where that leaves a filament's side
    unsaid, or the file can't be read."""
    from kiln.printers.print_gate import _filaments_printed_with

    try:
        rows, sides, head = _stated(path, plate)
        nozzles = {int(row.get("extruder_id") or 0) for row in rows}
        said = set(nozzles)
        if set(sides) & _SIDES:
            used = range(len(sides)) if len(set(sides)) == 1 else _filaments_printed_with(path, plate)
            said |= {sides[i] if i < len(sides) else 0 for i in used}
        elif not nozzles and len(_filaments_printed_with(path, plate)) != 1:
            return frozenset()
        first = next((m.group(1) for line in head if (m := _FIRST_NOZZLE.match(line))), None)
        if first is not None:
            said.add(LEFT if first == "1" else RIGHT)
        return frozenset(said) if said <= _SIDES else frozenset()
    except Exception:  # noqa: BLE001 -- a file that cannot be read says nothing
        logger.debug("sides of %s not read", path, exc_info=True)
        return frozenset()


def sides_by_filament(path: str, plate: int) -> dict[int, int]:
    """The side each filament plate *plate* of the sliced file at *path*
    prints with is printed from, by its number in the file from 0.  Empty
    where the file doesn't say every one's (:func:`sides_of_file`)."""
    from kiln.printers.print_gate import _filaments_printed_with

    sides = sides_of_file(path, plate)
    printed = _filaments_printed_with(path, plate) if sides else set()
    if len(sides) == 1:
        return dict.fromkeys(sorted(printed), next(iter(sides)))
    each = _stated(path, plate)[1] if printed else []
    if any(number >= len(each) or each[number] not in _SIDES for number in printed):
        return {}
    return {number: each[number] for number in sorted(printed)}


def _stated(path: str, plate: int) -> tuple[list[dict[str, str]], list[int], list[str]]:
    """``(the nozzles the plate lists, the side of each filament the file lists, its first lines)``."""
    from kiln.printers.print_gate import _gcode_head

    sliced = str(path).lower().endswith(".3mf")
    settings, rows = _plate_record(path, plate) if sliced else ({}, [])
    head = [line.strip() for line in _gcode_head(path, _HEAD_LINES, plate if sliced else None) or []]
    sides = _numbers(settings.get("filament_maps"))
    if not set(sides) & _SIDES:
        sides = next((_numbers(m.group(1)) for line in head if (m := _MAP_LINE.match(line))), [])
    return rows, sides, head


def side_fed(info: Any) -> int | None:
    """The one side a filament unit is connected to, from the ``info`` word of
    the printer's report.  ``None`` for one that feeds both, or doesn't say."""
    try:
        word = int(str(info), 16)
    except ValueError:
        return None
    return {0: RIGHT, 1: LEFT}.get(word >> 8 & 0xF) if word & 0xF else None


def sizes_of_file(path: str, plate: int) -> dict[int, set[float]]:
    """The nozzle sizes plate *plate* of the sliced file at *path* was sliced
    for, by side (:func:`sides_of_file`).  Empty where it doesn't say a side
    it prints from or a size, or says two different things about one."""
    from kiln.file_metadata import printed_gcode_lines
    from kiln.gcode import slicer_nozzle_diameters

    sides = sides_of_file(path, plate)
    try:
        rows = _plate_record(path, plate)[1] if str(path).lower().endswith(".3mf") else []
        stated = slicer_nozzle_diameters("\n".join(printed_gcode_lines(path, plate) or []))
        sizes: dict[int, set[float]] = {}
        for side in sides:
            listed = {round(float(row["nozzle_diameter"]), 3) for row in rows if row.get("extruder_id") == str(side)}
            # One entry in the settings is for every side, else there is one for each, left first.
            slicer = {round(each[side - 1] if len(each) > 1 else each[0], 3) for each in stated}
            if (listed and slicer and listed != slicer) or (not listed and len(slicer) != 1):
                return {}
            sizes[side] = listed or slicer
        return sizes
    except Exception:  # noqa: BLE001 -- a file that cannot be read says nothing
        logger.debug("nozzle sizes of %s not read", path, exc_info=True)
        return {}


def _plate_record(path: str, plate: int) -> tuple[dict[str, str], list[dict[str, str]]]:
    """``(what the plate says of itself, the nozzles it lists)`` from a sliced 3MF's own record."""
    import xml.etree.ElementTree as ET

    from kiln.cost_estimator import _slice_info_plate
    from kiln.untrusted_zip import UntrustedZipFile

    with UntrustedZipFile(path) as zf:
        if "Metadata/slice_info.config" not in zf.namelist():
            return {}, []
        raw = zf.read("Metadata/slice_info.config")
    # A slicer declares no document type; a record that does is not read.
    record = None if b"<!" in raw.replace(b"<!--", b"") else _slice_info_plate(ET.fromstring(raw), plate)
    if record is None:
        return {}, []
    said = {str(m.get("key")): str(m.get("value") or "") for m in record.findall("metadata")}
    return said, [dict(row.attrib) for row in record.findall("nozzle")]


def _numbers(text: str | None) -> list[int]:
    return [int(part) for part in re.findall(r"\d+", text or "")]


@dataclass(frozen=True)
class Hotend:
    """A nozzle the printer reports as fitted, with nothing wrong with it."""

    side: int
    size_mm: float
    #: The printer's own code for what it is.
    code: str


def fitted_hotends(status: dict[str, Any]) -> list[Hotend]:
    """The nozzles a printer's *status* lists: the fixed one on the left, and
    the one mounted and those on the rack for the right.  One that is out, or
    that the printer reports a fault, no size or a doubtful reading for, is
    left out."""
    device = status.get("device")
    nozzle = device.get("nozzle") if isinstance(device, dict) else None
    listed = nozzle.get("info") if isinstance(nozzle, dict) else None
    found: list[Hotend] = []
    for entry in listed if isinstance(listed, list) else []:
        try:
            number, size = int(entry["id"]), round(float(entry["diameter"]), 3)
            out = "exist" in nozzle and not int(nozzle["exist"]) >> number & 1
            doubtful = int(entry.get("stat") or 0) & _STAT_IN_DOUBT
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        side = LEFT if number == _FIXED else RIGHT if number == _MOUNTED or number >= _FIRST_PLACE else None
        if side is not None and size > 0 and not out and not doubtful:
            found.append(Hotend(side, size, str(entry.get("type") or "")))
    return found


def start_hold(file_name: str, path: Any, plate: int) -> dict[str, str] | None:
    """Why a start of *file_name* is held on one of :data:`MODELS`: its copy
    on this computer (*path*) prints from the right side, or doesn't say
    which side, or there is none.  ``None`` for a print from the left side."""
    copy = path if isinstance(path, str) and os.path.isfile(path) else None
    sides = sides_of_file(copy, plate) if copy else frozenset()
    if sides == {LEFT}:
        return None
    if RIGHT in sides:
        why = "the file is fine, but it prints from this printer's right side, and the start has"
    elif copy is None:
        why = (
            "Kiln has no copy of it on this computer, so it can't tell which nozzle it prints from. A start of a "
            "print from this printer's right side has"
        )
    else:
        why = "the file doesn't say which nozzle it prints from. A start of a print from this printer's right side has"
    return {"code": HOTEND_CODE, "reason": (
        f"Kiln did not start {os.path.basename(str(file_name))}: {why} to say which nozzle on the rack to use. "
        "Bambu Studio says that when it sends a print, and Kiln can't yet. No start was sent to the printer. "
        "Slice the model again through Kiln, which prints one color from the left nozzle, or start this file from "
        "Bambu Studio."
    )}
