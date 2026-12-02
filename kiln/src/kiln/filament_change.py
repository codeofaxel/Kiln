"""A part in two colors from a printer that feeds one: one filament change.

A mark raised on a part's top face, or cut into it, can print in a second
color on a printer with one feed: the print stops once, at the layer where
the second color begins, the person swaps the filament, and the print goes
on.  The print file says where, in itself (:data:`MEMBER` in a 3MF), and the
stop is written into the G-code when Kiln slices it
(:func:`apply_to_gcode`, called by :func:`kiln.slicer.slice_file`): before
the first layer above :data:`after_mm`, the height the first color ends
at, whatever layer height the slice used.

The lines written are the ones the file names, checked against a short list
of stops a printer honours (:data:`_STOP_WORDS`), a screen message and a
Klipper printer's wait before it switches itself off; a file naming anything
else gets no stop, so nothing else is ever written into a print this way.
Nothing here raises.
"""

from __future__ import annotations

import json
import logging
import os
import re
import zipfile
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["MEMBER", "apply_to_gcode", "make_note", "not_written", "part_with_change", "read_note"]

#: Where a 3MF keeps the change.
MEMBER = "Metadata/kiln_filament_change.json"
VERSION = 1
#: The comment that opens a written change, so it is written once.
_MARK = "; kiln filament change"
#: The stops a written change may use, as each family's firmware takes them.
_STOP_WORDS = frozenset({"M600", "M601", "M400 U1", "PAUSE", "M0", "M25", "M226"})
#: The other lines a change may carry: a message on the printer's screen,
#: and how long a Klipper printer waits before it switches itself off.
_MESSAGE = re.compile(r"^M117 [A-Za-z0-9 .,'()#:+-]{1,40}$")
_IDLE_TIMEOUT = re.compile(r"^SET_IDLE_TIMEOUT TIMEOUT=([0-9]{1,5})$")
#: The shortest and longest wait a file may set, in seconds: a printer left
#: hot while nobody comes is switched off within the hour.
_IDLE_TIMEOUT_S = (60, 3600)
_MAX_LINES = 6


def make_note(*, after_mm: float, lines: list[str], color: str = "", color_words: str = "") -> dict[str, Any] | None:
    """A change after *after_mm* (the top of the last layer in the first
    color) running *lines*, into *color*; ``None`` when the lines are
    not a stop this module writes."""
    return _validated({
        "v": VERSION, "after_mm": after_mm, "lines": lines, "color": color, "color_words": color_words,
    })


def part_with_change(
    stl_path: str,
    *,
    after_mm: float,
    first: str,
    then: str,
    lines: list[str],
    color_words: str = "",
    output_path: str | None = None,
    printer_id: str | None = None,
) -> dict[str, Any]:
    """The part at *stl_path* as one print file in *first*, carrying a
    change to *then* after *after_mm*.  ``{"output_3mf": ...}`` or
    ``{"error": ...}``."""
    note = make_note(after_mm=after_mm, lines=lines, color=then, color_words=color_words)
    if note is None:
        return {"error": "the filament change names no stop this printer takes"}
    try:
        from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

        out = output_path or os.path.join(
            os.path.dirname(os.path.abspath(stl_path)),
            os.path.splitext(os.path.basename(stl_path))[0] + "_one_change.3mf",
        )
        made = compose_multicolor_3mf(
            [ColorPart(stl_path=stl_path, extruder=1, name=os.path.splitext(os.path.basename(stl_path))[0], color=first)],
            output_path=out, printer_id=printer_id,
            color_only=False,
        )
        if not made.get("success"):
            return {"error": f"the print file could not be written ({made.get('error')})"}
        with zipfile.ZipFile(made["output_path"], "a") as zf:
            zf.writestr(MEMBER, json.dumps(note, sort_keys=True))
        return {"output_3mf": made["output_path"]}
    except Exception as exc:  # noqa: BLE001 -- the carved part still stands
        logger.debug("filament change file not written for %s", stl_path, exc_info=True)
        from kiln.plain_words import said

        return {"error": f"the print file with the filament change could not be written ({said(exc)})"}


def read_note(path: str | None) -> dict[str, Any] | None:
    """The change a 3MF carries, or ``None``."""
    if not path or not str(path).lower().endswith(".3mf") or not os.path.isfile(path):
        return None
    try:
        from kiln.gcode_metadata import read_member_text
        from kiln.untrusted_zip import UntrustedZipFile

        with UntrustedZipFile(path) as zf:
            if MEMBER not in set(zf.namelist()):
                return None
            return _validated(json.loads(read_member_text(zf, MEMBER, 64 * 1024)))
    except Exception:  # noqa: BLE001 -- unreadable: no change
        logger.debug("filament change not read from %s", path, exc_info=True)
        return None


def apply_to_gcode(model_path: str | None, gcode_path: str | None) -> dict[str, Any] | None:
    """Write the change *model_path* carries into the G-code sliced from it,
    at the start of the first layer above its height.  Returns where
    (``{"layer": n, "z_mm": z}``) or ``None`` when there is nothing to
    write, it is already written, or no layer is above it."""
    note = read_note(model_path)
    if note is None or not gcode_path or not os.path.isfile(gcode_path):
        return None
    try:
        from kiln.gcode import LAYER_CHANGE_LINE, LAYER_Z_LINE

        with open(gcode_path, encoding="utf-8", errors="surrogateescape") as fh:
            lines = fh.read().split("\n")
        if any(line.startswith(_MARK) for line in lines):
            return None
        layer, at, z_seen = 0, None, None
        for index, line in enumerate(lines):
            if LAYER_CHANGE_LINE.match(line):
                layer += 1
                z_seen = None
                continue
            found = LAYER_Z_LINE.match(line)
            if found and layer and z_seen is None:
                z_seen = float(found.group(1))
                if z_seen > float(note["after_mm"]) + 1e-3:
                    at = _after_layer_header(lines, index)
                    break
        if at is None:
            return None
        said = note.get("color_words") or note.get("color") or "the second color"
        block = [f"{_MARK}: before layer {layer} (Z {z_seen:.2f}) to {said}", *note["lines"], f"{_MARK} end"]
        lines[at:at] = block
        with open(gcode_path, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write("\n".join(lines))
        return {"layer": layer, "z_mm": round(z_seen, 3)}
    except Exception:  # noqa: BLE001 -- the slice stands without it, and says so where it is read
        logger.debug("filament change not written into %s", gcode_path, exc_info=True)
        return None


def not_written(model_path: str | None, gcode_path: str | None) -> bool:
    """Whether *model_path* carries a change that the G-code sliced from it
    does not hold: no layer starts above its height, or the file could not
    be written.  The print then runs in one filament, start to end."""
    if read_note(model_path) is None or not gcode_path or not os.path.isfile(gcode_path):
        return False
    try:
        with open(gcode_path, encoding="utf-8", errors="surrogateescape") as fh:
            return not any(line.startswith(_MARK) for line in fh)
    except OSError:
        return True


def _after_layer_header(lines: list[str], index: int) -> int:
    """The line after a layer's own comment lines, starting at *index*."""
    at = index + 1
    while at < len(lines) and lines[at].lstrip().startswith(";") and len(lines[at]) < 80 and (
        "HEIGHT" in lines[at].upper()
    ):
        at += 1
    return at


def _idle_timeout_ok(line: str) -> bool:
    found = _IDLE_TIMEOUT.match(line)
    return bool(found) and _IDLE_TIMEOUT_S[0] <= int(found.group(1)) <= _IDLE_TIMEOUT_S[1]


def _validated(note: Any) -> dict[str, Any] | None:
    if not isinstance(note, dict) or note.get("v") != VERSION:
        return None
    after = note.get("after_mm")
    if isinstance(after, bool) or not isinstance(after, (int, float)) or not 0 < float(after) < 2000:
        return None
    raw = note.get("lines")
    if not isinstance(raw, list) or not 0 < len(raw) <= _MAX_LINES:
        return None
    lines = [" ".join(str(line).split()) for line in raw]
    if not any(line in _STOP_WORDS for line in lines):
        return None
    if any(line not in _STOP_WORDS and not _MESSAGE.match(line) and not _idle_timeout_ok(line) for line in lines):
        return None
    color = str(note.get("color") or "")
    color = color if re.fullmatch(r"#[0-9A-Fa-f]{6}", color) else ""
    words = " ".join(str(note.get("color_words") or "").split())[:40]
    words = words if re.fullmatch(r"[A-Za-z0-9 #-]*", words) else ""
    return {"v": VERSION, "after_mm": round(float(after), 3), "lines": lines, "color": color, "color_words": words}
