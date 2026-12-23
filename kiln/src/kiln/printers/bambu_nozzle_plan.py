"""Which side of the printer a sliced file prints from, on a Bambu model with one nozzle fixed on the left and
a rack of hotends for the right.

A start of a print from the right side has to say which hotend on the rack each filament uses; a print from
the left side needs nothing said.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["HOTEND_CODE", "LEFT", "MODELS", "RIGHT", "sides_of_file", "start_hold"]

#: The models that keep a rack of hotends for their right side.
MODELS = frozenset({"bambu_h2c"})
#: The sides, as a sliced file numbers them.
LEFT, RIGHT = 1, 2
_SIDES = frozenset({LEFT, RIGHT})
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
    from kiln.printers.print_gate import _filaments_printed_with, _gcode_head

    try:
        sliced = str(path).lower().endswith(".3mf")
        nozzles, sides = _plate_record(path, plate) if sliced else (frozenset(), [])
        head = [line.strip() for line in _gcode_head(path, _HEAD_LINES, plate if sliced else None) or []]
        if not set(sides) & _SIDES:
            sides = next((_numbers(m.group(1)) for line in head if (m := _MAP_LINE.match(line))), [])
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


def _plate_record(path: str, plate: int) -> tuple[frozenset[int], list[int]]:
    """``(the sides of the nozzles the plate lists, each filament's side)`` from a sliced 3MF's own record."""
    import xml.etree.ElementTree as ET

    from kiln.cost_estimator import _slice_info_plate
    from kiln.untrusted_zip import UntrustedZipFile

    with UntrustedZipFile(path) as zf:
        if "Metadata/slice_info.config" not in zf.namelist():
            return frozenset(), []
        raw = zf.read("Metadata/slice_info.config")
    # A slicer declares no document type; a record that does is not read.
    record = None if b"<!" in raw.replace(b"<!--", b"") else _slice_info_plate(ET.fromstring(raw), plate)
    if record is None:
        return frozenset(), []
    listed = next((m.get("value") for m in record.findall("metadata") if m.get("key") == "filament_maps"), "")
    return frozenset(int(row.get("extruder_id") or 0) for row in record.findall("nozzle")), _numbers(listed or "")


def _numbers(text: str) -> list[int]:
    return [int(part) for part in re.findall(r"\d+", text)]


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
