"""A part in two colors from a printer that feeds one: one filament change.

A mark raised on a part's top face, or cut into it, can print in a second
color on a printer with one feed: the print stops once, at the layer where
the second color begins, the person swaps the filament, and the print goes
on.  The print file says where, in itself (:data:`MEMBER` in a 3MF), and the
stop is written into the G-code when Kiln slices it
(:func:`apply_to_gcode`, called by :func:`kiln.slicer.slice_file`): before
the first layer above :data:`after_mm`, the height the first color ends
at, whatever layer height the slice used.

A note may also carry several changes (:func:`make_notes`, at most
:data:`MAX_CHANGES`, each at a greater height than the one before), for a
part in several colors stacked by height: each stop is written once, at the
first layer above its own height, and all of them or none are written
(:func:`apply_note`).  A binary G-code file is never written into.  A file
holding a written change starts only with a person there
(:func:`unattended_refusal`).

The lines written are the ones the file names, checked against a short list
of lines this module accepts (:data:`_STOP_WORDS` and the patterns beside
it); a file naming anything else gets no stop, so nothing else is ever
written into a print this way.  Nothing here raises.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "MAX_CHANGES",
    "MEMBER",
    "STOPS_UNATTENDED_CODE",
    "apply_note",
    "apply_to_gcode",
    "changes_of",
    "make_note",
    "make_notes",
    "not_written",
    "note_not_written",
    "part_with_change",
    "read_note",
    "stops_in_file",
    "unattended_refusal",
]

#: Where a 3MF keeps the change.
MEMBER = "Metadata/kiln_filament_change.json"
VERSION = 1
#: A note carrying several changes, in order of height.
VERSION_SEVERAL = 2
#: The most changes one note may carry.
MAX_CHANGES = 8
#: A start refused because nobody is at the printer to swap the filament.
STOPS_UNATTENDED_CODE = "FILAMENT_SWAPS_NEED_A_PERSON"
#: The comment that opens a written change, so it is written once.
_MARK = "; kiln filament change"
#: The stops a written change may use, as each family's firmware takes them.
_STOP_WORDS = frozenset({"M600", "M601", "M400 U1", "PAUSE", "M0", "M25", "M226"})
#: The other lines a change may carry, besides the stop itself.
_MESSAGE = re.compile(r"^M117 [A-Za-z0-9 .,'()#:+-]{1,40}$")
_IDLE_TIMEOUT = re.compile(r"^SET_IDLE_TIMEOUT TIMEOUT=([0-9]{1,5})$")
#: The shortest and longest wait a file may set, in seconds.
_IDLE_TIMEOUT_S = (60, 3600)
_MAX_LINES = 6


def make_note(*, after_mm: float, lines: list[str], color: str = "", color_words: str = "") -> dict[str, Any] | None:
    """A change after *after_mm* (the top of the last layer in the first
    color) running *lines*, into *color*; ``None`` when the lines are
    not a stop this module writes."""
    return _validated({
        "v": VERSION, "after_mm": after_mm, "lines": lines, "color": color, "color_words": color_words,
    })


def make_notes(changes: list[dict[str, Any]]) -> dict[str, Any] | None:
    """A note carrying every change in *changes* (each with ``after_mm``,
    ``lines``, and optionally ``color`` and ``color_words``), or ``None``
    when any of them is not a stop this module writes, there are none or
    more than :data:`MAX_CHANGES`, or the heights do not rise from one
    change to the next.  One change makes the single-change note."""
    if not isinstance(changes, list) or not 0 < len(changes) <= MAX_CHANGES:
        return None
    if len(changes) == 1:
        one = changes[0] if isinstance(changes[0], dict) else {}
        return _validated({**one, "v": VERSION})
    return _validated({"v": VERSION_SEVERAL, "changes": changes})


def changes_of(note: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The changes a validated *note* carries, lowest first; empty for none."""
    if not isinstance(note, dict):
        return []
    if note.get("v") == VERSION_SEVERAL:
        return list(note.get("changes") or [])
    return [note] if note.get("v") == VERSION else []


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
        from kiln.untrusted_zip import replace_member

        if not replace_member(made["output_path"], MEMBER, json.dumps(note, sort_keys=True)):
            return {"error": "the print file could not take the filament change"}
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
    """Write the change *model_path* carries into the G-code sliced from it
    (:func:`apply_note`)."""
    return apply_note(read_note(model_path), gcode_path)


def apply_note(note: dict[str, Any] | None, gcode_path: str | None) -> dict[str, Any] | None:
    """Write every change *note* carries into the G-code at *gcode_path*,
    each at the start of the first layer above its own height.  Returns
    where: ``{"layer": n, "z_mm": z}`` for the first stop, and for a note
    of several changes ``"stops"``, one ``{"layer", "z_mm", "color",
    "color_words"}`` per change.  ``None`` when there is nothing to write,
    a change is already written, the file is binary G-code, or any change
    has no layer above it (then nothing is written)."""
    changes = changes_of(_validated(note) if isinstance(note, dict) else None)
    if not changes or not gcode_path or not os.path.isfile(gcode_path):
        return None
    try:
        from kiln.binary_gcode import holds_binary_gcode, is_binary_gcode

        if is_binary_gcode(gcode_path) or holds_binary_gcode(gcode_path):
            return None
        from kiln.gcode import LAYER_CHANGE_LINE, LAYER_Z_LINE

        with open(gcode_path, encoding="utf-8", errors="surrogateescape") as fh:
            lines = fh.read().split("\n")
        if any(line.startswith(_MARK) for line in lines):
            return None
        places: list[tuple[int, int, float]] = []
        wanted = 0
        layer, z_seen = 0, None
        for index, line in enumerate(lines):
            if wanted >= len(changes):
                break
            if LAYER_CHANGE_LINE.match(line):
                layer += 1
                z_seen = None
                continue
            found = LAYER_Z_LINE.match(line)
            if found and layer and z_seen is None:
                z_seen = float(found.group(1))
                if z_seen > float(changes[wanted]["after_mm"]) + 1e-3:
                    places.append((_after_layer_header(lines, index), layer, z_seen))
                    # A layer takes at most one stop: the next change waits
                    # for a layer above its own height.
                    wanted += 1
        if len(places) < len(changes):
            return None
        for (at, at_layer, at_z), change in reversed(list(zip(places, changes, strict=True))):
            said = change.get("color_words") or change.get("color") or (
                "the next color" if len(changes) > 1 else "the second color"
            )
            block = [f"{_MARK}: before layer {at_layer} (Z {at_z:.2f}) to {said}", *change["lines"], f"{_MARK} end"]
            lines[at:at] = block
        from kiln.print_lineage import changed_here

        with changed_here(gcode_path), open(gcode_path, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write("\n".join(lines))
        out: dict[str, Any] = {"layer": places[0][1], "z_mm": round(places[0][2], 3)}
        if note is not None and note.get("v") == VERSION_SEVERAL:
            out["stops"] = [
                {"layer": at_layer, "z_mm": round(at_z, 3), "color": change.get("color") or "",
                 "color_words": change.get("color_words") or ""}
                for (_at, at_layer, at_z), change in zip(places, changes, strict=True)
            ]
        return out
    except Exception:  # noqa: BLE001 -- the slice stands without it, and says so where it is read
        logger.debug("filament change not written into %s", gcode_path, exc_info=True)
        return None


def not_written(model_path: str | None, gcode_path: str | None) -> bool:
    """Whether *model_path* carries a change that the G-code sliced from it
    does not hold (:func:`note_not_written`)."""
    return note_not_written(read_note(model_path), gcode_path)


def note_not_written(note: dict[str, Any] | None, gcode_path: str | None) -> bool:
    """Whether *note* carries any change the G-code at *gcode_path* does not
    hold: no layer starts above its height, the file is binary G-code, or
    the file could not be written.  The print then runs in one filament,
    start to end."""
    changes = changes_of(_validated(note) if isinstance(note, dict) else None)
    if not changes or not gcode_path or not os.path.isfile(gcode_path):
        return False
    try:
        from kiln.binary_gcode import holds_binary_gcode, is_binary_gcode

        if is_binary_gcode(gcode_path) or holds_binary_gcode(gcode_path):
            return True
        with open(gcode_path, encoding="utf-8", errors="surrogateescape") as fh:
            return _count_stops(fh) < len(changes)
    except OSError:
        return True


def _count_stops(lines: Any) -> int:
    """How many written changes the G-code *lines* hold."""
    opened = f"{_MARK}:"
    count = 0
    for raw in lines:
        line = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
        if line.startswith(opened):
            count += 1
    return count


def stops_in_file(path: str | None, plate_number: int | None = None) -> int:
    """How many filament changes Kiln wrote into the print file at *path*
    (G-code, or plate *plate_number* of a 3MF print package); 0 when it
    holds none or cannot be read."""
    if not path or not os.path.isfile(path):
        return 0
    try:
        from kiln.binary_gcode import holds_binary_gcode, is_binary_gcode

        if str(path).lower().endswith(".3mf"):
            from kiln.untrusted_zip import UntrustedZipFile

            with UntrustedZipFile(path) as zf:
                member = f"Metadata/plate_{plate_number or 1}.gcode"
                if member not in set(zf.namelist()):
                    return 0
                with zf.open(member) as body:
                    return _count_stops(body)
        if is_binary_gcode(path) or holds_binary_gcode(path):
            return 0
        with open(path, encoding="utf-8", errors="replace") as fh:
            return _count_stops(fh)
    except Exception:  # noqa: BLE001 -- a file that cannot be read holds no stop
        logger.debug("filament changes not counted in %s", path, exc_info=True)
        return 0


def _stops_of_job(file_name: str, local_copy: str | None, plate_number: int | None) -> int:
    """The stops in the file a start would print: its local copy, else the
    file itself on this computer, else the copy Kiln sliced under its name."""
    if local_copy:
        return stops_in_file(local_copy, plate_number)
    if file_name and os.path.isfile(str(file_name)):
        return stops_in_file(str(file_name), plate_number)
    try:
        from kiln.monitor_twin import sliced_entry_for

        entry = sliced_entry_for(str(file_name or "")) or {}
    except Exception:  # noqa: BLE001 -- no record: nothing to read
        entry = {}
    for key in ("wrapped", "output"):
        if isinstance(entry.get(key), str):
            found = stops_in_file(entry[key], plate_number)
            if found:
                return found
    return 0


def unattended_refusal(
    adapter: Any, file_name: str, local_copy: str | None, a_person_asked: bool, *, plate_number: int | None = None,
) -> dict[str, str] | None:
    """The refusal for a start no person asked for in the call making it, of
    a file that stops for filament swaps; ``None`` otherwise.  The stops are
    read from *local_copy* (a copy of the file this start would print, when
    the start has one), else from the file Kiln sliced under that name.
    Never raises."""
    if a_person_asked:
        return None
    try:
        stops = _stops_of_job(file_name, local_copy, plate_number)
        if not stops:
            return None
        from kiln.quoted_text import fence

        base = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
        shown = fence(base) if base else "This print"
        times = "once for a spool swap" if stops == 1 else f"{stops} times for spool swaps"
        return {
            "reason": (
                f"{shown} stops {times}, and someone has to be at the printer to change the spool each time, "
                "so Kiln did not start it without you. Start it yourself when you are at the printer."
            ),
            "code": STOPS_UNATTENDED_CODE,
        }
    except Exception:  # noqa: BLE001 -- a check that cannot run refuses nothing
        logger.debug("filament swap start check not run", exc_info=True)
        return None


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
    if isinstance(note, dict) and note.get("v") == VERSION_SEVERAL:
        return _validated_several(note.get("changes"))
    return _validated_one(note)


def _validated_several(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, list) or not 2 <= len(raw) <= MAX_CHANGES:
        return None
    changes: list[dict[str, Any]] = []
    for item in raw:
        one = _validated_one({**item, "v": VERSION}) if isinstance(item, dict) else None
        if one is None or (changes and one["after_mm"] <= changes[-1]["after_mm"]):
            return None
        changes.append({key: value for key, value in one.items() if key != "v"})
    return {"v": VERSION_SEVERAL, "changes": changes}


def _validated_one(note: Any) -> dict[str, Any] | None:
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
