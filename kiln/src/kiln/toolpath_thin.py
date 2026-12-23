"""A sliced file's printed lines, thinned to what a still picture can draw in
time.

A still of a sliced file is a photograph of Kiln's 3D stage drawing every
printed line, and the time that takes grows with the file.  Past
:data:`STILL_MOVES` printing moves the lines handed to a still are thinned,
by one rule tied to the file's size, so the shape still reads:

1. every layer's outer wall, and the whole top layer, where the file labels
   its lines;
2. that, on every few layers, each drawn as tall as the layers it stands
   for, when even the walls are too many;
3. every printing line of those layers, for a file that labels nothing.

Points closer together than a small step are left out of a fine curve; the
ends of straight lines stay where they are.

The result says when a picture was drawn from thinned lines.  Never raises.
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: The printing moves a still draws in full; past this the lines are thinned.
STILL_MOVES = 3_000

_MOVE = re.compile(r"^\s*G0*([0123])\b", re.IGNORECASE)
_WORD = re.compile(r"\b([XYZE])\s*(-?\d*\.?\d+)", re.IGNORECASE)
_FEATURE = re.compile(r"^\s*;\s*(?:FEATURE|TYPE)\s*:\s*(.+?)\s*$", re.IGNORECASE)
_KEEP_COMMENT = re.compile(
    r"^\s*;\s*(?:FEATURE|TYPE|LAYER|CHANGE_LAYER|LAYER_CHANGE|Z_HEIGHT|HEIGHT|WIDTH)\b"
    r"|filament_colou?r|extruder_colou?r|filament_type",
    re.IGNORECASE,
)
_OUTER = ("outer wall", "external perimeter", "wall-outer", "outer perimeter")
_MODE = re.compile(r"^\s*(G9[01]|M8[23]|G92)\b", re.IGNORECASE)
_TOOL = re.compile(r"^\s*T\d+\b", re.IGNORECASE)


@dataclass(frozen=True)
class Thinned:
    """A thinned copy of the lines (a temp file the caller removes), or the
    original when nothing was thinned, and what was kept, in words."""

    path: str
    thinned: bool
    said: str = ""


def _prints(code: str, words: dict[str, float]) -> bool:
    e = words.get("E")
    return e is not None and e > 0 and ("X" in words or "Y" in words)


def _coords(words: dict[str, float], at: tuple[float, float, float], relative: bool) -> tuple[float, float, float]:
    x, y, z = at
    if relative:
        return x + words.get("X", 0.0), y + words.get("Y", 0.0), z + words.get("Z", 0.0)
    return words.get("X", x), words.get("Y", y), words.get("Z", z)


#: The steps, in millimeters, a fine curve may be drawn in, finest first.
#: Past the widest, whole layers are left out.
_STEPS_MM = (0.4, 0.8, 1.5, 3.0, 5.0)
#: The tallest line a stage draws, and an ordinary one, in millimeters.
_TALLEST_LINE_MM = 2.5
_LINE_MM = 0.45
_WIDTH_NOTE = re.compile(r"^\s*;\s*(?:LINE_)?WIDTH\s*:", re.IGNORECASE)


def _scan(text_path: str) -> tuple[int, int, bool, float | None, set[float], list[float], list[float]]:
    """Printing moves, outer-wall moves, whether lines are labelled, the top
    printing height, every printing height, and about how many moves the
    outer walls, and all lines, take at each of :data:`_STEPS_MM`."""
    moves = walls = 0
    labelled = outer = relative = False
    at = (0.0, 0.0, 0.0)
    heights: set[float] = set()
    wall_cost = [0.0] * len(_STEPS_MM)
    all_cost = [0.0] * len(_STEPS_MM)
    with open(text_path, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            feature = _FEATURE.match(line)
            if feature:
                labelled = True
                outer = any(word in feature.group(1).lower() for word in _OUTER)
                continue
            mode = _MODE.match(line)
            if mode:
                word = mode.group(1).upper()
                relative = word == "G91" or (relative and word != "G90")
                continue
            if not _MOVE.match(line):
                continue
            code = line.split(";", 1)[0]
            words = {k.upper(): float(v) for k, v in _WORD.findall(code)}
            before = at
            at = _coords(words, at, relative)
            if _prints(code, words):
                length = math.hypot(at[0] - before[0], at[1] - before[1])
                moves += 1
                heights.add(round(at[2], 3))
                walls += outer
                for i, step in enumerate(_STEPS_MM):
                    cost = min(1.0, length / step)
                    all_cost[i] += cost
                    if outer:
                        wall_cost[i] += cost
    return moves, walls, labelled, (max(heights) if heights else None), heights, wall_cost, all_cost


def for_a_still(text_path: str, *, max_moves: int = STILL_MOVES) -> Thinned:
    """The lines of *text_path* a still draws (see the module)."""
    try:
        moves, walls, labelled, top, heights, wall_cost, all_cost = _scan(text_path)
        if moves <= max_moves:
            return Thinned(path=text_path, thinned=False)
        use_walls = bool(labelled and walls)
        costs = wall_cost if use_walls else all_cost
        step, cost = next(
            ((s, c) for s, c in zip(_STEPS_MM, costs, strict=True) if c <= max_moves), (_STEPS_MM[-1], costs[-1]),
        )
        stride = max(1, round(cost / max_moves))
        # A drawn layer stands as tall as the layers left out under it, so the
        # walls close; no further apart than a line can be drawn.
        thick = (max(heights) - min(heights)) / max(1, len(heights) - 1)
        stride = max(1, min(stride, int(_TALLEST_LINE_MM / thick))) if thick > 0 else stride
        line_mm = round(min(_TALLEST_LINE_MM, 1.15 * stride * thick), 2) if stride > 1 else None
        layers = sorted(heights)
        kept = {h for i, h in enumerate(layers) if i % stride == 0} | {top}
        which = "every layer" if stride == 1 else f"every {stride} layers"
        said = (
            f"drawn from part of its printed lines: the outer wall of {which}, with fine curves simplified, "
            "and the whole top layer"
            if use_walls else
            f"drawn from part of its printed lines: {which}, with fine curves simplified, and the whole top layer"
        )
        path = _write(text_path, step=step, layers=kept, top=top, walls_only=use_walls, line_mm=line_mm)
        return Thinned(path=path, thinned=True, said=said)
    except Exception:  # noqa: BLE001 -- the full lines are the fallback
        logger.debug("printed lines not thinned for %s", text_path, exc_info=True)
        return Thinned(path=text_path, thinned=False)


def still_payload(path: str, plate_printer: str | None, *, max_moves: int = STILL_MOVES) -> dict:
    """The stage payload a still of the sliced file at *path* is drawn from
    (:func:`kiln.local_stage._payload_for_sliced_file`'s), its lines thinned
    when there are more than *max_moves*, with ``toolpath_thinned`` saying
    how."""
    from kiln import binary_gcode
    from kiln.local_stage import _payload_for_sliced_file

    with binary_gcode.text_file(path) as text_path:
        drawn = for_a_still(text_path, max_moves=max_moves) if text_path else None
        if drawn is None or not drawn.thinned:
            return _payload_for_sliced_file(path, plate_printer)
        try:
            payload = _payload_for_sliced_file(drawn.path, plate_printer)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(drawn.path)
    payload["file_name"] = os.path.basename(path)
    payload["toolpath_thinned"] = drawn.said
    return payload


def _write(
    text_path: str, *, step: float, layers: set[float], top: float | None, walls_only: bool,
    line_mm: float | None = None,
) -> str:
    """Write the kept printing moves of *text_path* to a temp file: the runs
    drawn here, each with the points closer than *step* to the last drawn
    one left out, and the plastic of the points left out carried by the move
    drawn; the top layer whole.  With *line_mm*, the lines of the layers drawn
    under the top one are stated that wide, to stand for the layers between.  Each kept run starts with a travel to where
    the printer really is."""
    fd, out_path = tempfile.mkstemp(prefix="kiln_thinned_", suffix=".gcode")
    at = (0.0, 0.0, 0.0)
    last = (0.0, 0.0)
    relative = relative_e = outer = joined = False
    pending: tuple[float, float, float] | None = None
    carried = 0.0
    with os.fdopen(fd, "w", encoding="utf-8") as out, open(text_path, encoding="utf-8", errors="ignore") as fh:

        def place(kind: str, x: float, y: float, e: float) -> None:
            if relative:
                out.write("G90\n")
            out.write(f"{kind} X{x:.3f} Y{y:.3f} E{e:.5f}\n")
            if relative:
                out.write("G91\n")

        def flush() -> None:
            nonlocal pending, carried, last
            if pending is not None and joined:
                px, py, pe = pending
                place("G1", px, py, carried if relative_e else pe)
                last = (px, py)
            pending = None
            carried = 0.0

        def broken() -> None:
            nonlocal joined
            flush()
            joined = False

        for line in fh:
            feature = _FEATURE.match(line)
            if feature:
                broken()
                outer = any(word in feature.group(1).lower() for word in _OUTER)
                out.write(line)
                continue
            if line.lstrip().startswith(";"):
                if line_mm is not None and _WIDTH_NOTE.match(line):
                    continue
                if _KEEP_COMMENT.search(line):
                    out.write(line)
                continue
            mode = _MODE.match(line)
            if mode:
                broken()
                word = mode.group(1).upper()
                if word in ("G90", "G91"):
                    relative = word == "G91"
                elif word in ("M82", "M83"):
                    relative_e = word == "M83"
                out.write(line)
                continue
            if _TOOL.match(line):
                broken()
                out.write(line)
                continue
            move = _MOVE.match(line)
            if not move:
                continue
            code = line.split(";", 1)[0]
            words = {k.upper(): float(v) for k, v in _WORD.findall(code)}
            before = at
            at = _coords(words, at, relative)
            if not _prints(code, words):
                broken()
                continue
            height = round(at[2], 3)
            whole = height == top
            if not whole and (height not in layers or (walls_only and not outer)):
                broken()
                continue
            if not joined:
                if line_mm is not None:
                    out.write(f";WIDTH:{_LINE_MM if whole else line_mm}\n")
                if relative:
                    out.write("G90\n")
                out.write(f"G0 X{before[0]:.3f} Y{before[1]:.3f} Z{before[2]:.3f}\n")
                if relative:
                    out.write("G91\n")
                joined = True
                last = (before[0], before[1])
            e_here = words.get("E", 0.0)
            length = math.hypot(at[0] - before[0], at[1] - before[1])
            near = math.hypot(at[0] - last[0], at[1] - last[1]) < step
            if not whole and near and length < step:
                carried += e_here
                pending = (at[0], at[1], e_here)
                continue
            if pending is not None and length < step:
                carried += e_here
                pending = (at[0], at[1], e_here)
                flush()
                continue
            # A long line: the last point left out is drawn first, so a
            # corner stays where it is and an arc starts where the file does.
            flush()
            out.write(line)
            last = (at[0], at[1])
        flush()
    return out_path
