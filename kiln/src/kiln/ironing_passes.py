"""The ironing passes a sliced file carries, measured from its own lines.

For each layer the file irons: the layer's height, the seconds its ironing
moves take at the speeds the file states, and the length of the ironing path.
"""

from __future__ import annotations

import math
import re

from kiln.gcode import LAYER_Z_LINE, feature_label

IRONING_FEATURE = "ironing"
#: What OrcaSlicer and Bambu Studio write for a file that does not iron.
NOT_IRONED = "no ironing"

_MOVE = re.compile(r"^G[01]\b", re.IGNORECASE)
_WORD = re.compile(r"(?<![A-Za-z])([XYEF])\s*(-?\d*\.?\d+)", re.IGNORECASE)

__all__ = ["IRONING_FEATURE", "NOT_IRONED", "ironing_passes", "ironing_type_of"]


def ironing_passes(gcode_text: str) -> list[tuple[float, float, float]]:
    """``(height_mm, seconds, path_mm)`` for each layer *gcode_text* irons,
    lowest first; empty for a file with no ironing moves."""
    x = y = 0.0
    feed = 0.0
    height = 0.0
    ironing = False
    seconds: dict[float, float] = {}
    path: dict[float, float] = {}
    for line in gcode_text.split("\n"):
        if line.startswith(";") or line.startswith(" ;"):
            level = LAYER_Z_LINE.match(line)
            if level:
                height = float(level.group(1))
                continue
            label = feature_label(line)
            if label is not None:
                ironing = label.strip().lower() == IRONING_FEATURE
            continue
        if not _MOVE.match(line):
            continue
        words = {letter.upper(): float(number) for letter, number in _WORD.findall(line.split(";", 1)[0])}
        feed = words.get("F", feed)
        new_x, new_y = words.get("X", x), words.get("Y", y)
        if ironing and feed > 0:
            distance = math.hypot(new_x - x, new_y - y)
            seconds[height] = seconds.get(height, 0.0) + distance / (feed / 60.0)
            if words.get("E", 0.0) > 0:
                path[height] = path.get(height, 0.0) + distance
        x, y = new_x, new_y
    return [(z, round(seconds[z], 1), round(path.get(z, 0.0), 1)) for z in sorted(seconds) if path.get(z, 0.0) > 0]


def ironing_type_of(settings: dict[str, str]) -> str | None:
    """The surfaces a sliced file's settings say it irons (``top``,
    ``topmost``, ``solid``), or ``None`` for a file that does not iron.
    PrusaSlicer states a switch beside the surfaces; OrcaSlicer and Bambu
    Studio state the one type."""
    kind = str(settings.get("ironing_type", "")).strip().lower()
    switch = str(settings.get("ironing", "")).strip().lower()
    if not kind or kind == NOT_IRONED or switch in {"0", "false"}:
        return None
    return kind
