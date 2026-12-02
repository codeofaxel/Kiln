"""A print file whose look is made only of color, saying so in itself.

A raised or cut-in mark shows in one filament by its shape.  A look made
only of color does not: a mark set flush in its own color, a flat color
picture or pattern, color bands.  Printed in one filament it is gone.  A
file like that carries a note saying which of its filaments are the look,
so whatever printer it reaches can be checked before it prints:

* a 3MF carries it as a small file of its own beside its model
  (:data:`MEMBER`);
* G-code carries it as one line near the top (:data:`LINE_PREFIX`), written
  when Kiln slices a 3MF that carries it (:func:`carry_into_gcode`);
* a sliced 3MF carries the line in its plate G-code.

The note::

    {"v": 1, "base": 1, "look": [{"name": "KILN", "filament": 2}], "what": "mark"}

``what`` says whether the look is a mark set in its own color or the
part's colors themselves.  ``filament`` is 1-based, the slot a slicer assigns.  ``base`` is the
filament the rest of the part prints in.  Nothing here decides whether a
look is made only of color: the tool that made the look writes the note.
A file without one is an ordinary print.  Nothing here raises.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import tempfile
import zipfile
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "COLORS",
    "HOLD",
    "LINE_PREFIX",
    "MARK",
    "MEMBER",
    "NOT_SEEN",
    "VERSION",
    "carry_into_gcode",
    "gcode_line",
    "look_filaments",
    "make_note",
    "mark_look",
    "one_feed_verdict",
    "read_note",
    "said",
    "write_into_3mf",
]

#: Where a 3MF keeps the note.
MEMBER = "Metadata/kiln_color_only.json"
#: How a G-code line carrying the note starts.
LINE_PREFIX = "; kiln_color_only = "
VERSION = 1

#: How many lines from the top of a G-code file the note is looked for in.
_HEAD_LINES = 400
#: The most pieces one note names, and the longest name kept.
_MAX_PIECES = 16
_MAX_NAME = 40


#: What a note's look is: a mark (a logo, words, a code) set in its own
#: color, or the part's colors themselves (a picture, zones, bands).
MARK, COLORS = "mark", "colors"


def make_note(look: list[dict[str, Any]], *, base: int = 1, what: str = COLORS) -> dict[str, Any] | None:
    """A note for *look* (``[{"name": ..., "filament": n}]``), a :data:`MARK`
    or the part's :data:`COLORS`, or ``None`` when nothing in it names a
    filament other than *base*."""
    return _validated({"v": VERSION, "base": base, "look": look, "what": what})


def mark_look(path: str, pieces: list[dict[str, Any]] | None = None) -> bool:
    """Write into the 3MF at *path* that its look is made only of color:
    *pieces* (``[{"name", "filament"}]``) are the look, filament 1 the part;
    left out, every color the file declares after its first is.  Returns
    whether the file now says so."""
    if pieces is None:
        from kiln.ams_routing import _colour_name, read_file_filaments

        pieces = [
            {"name": _colour_name(f.hex6) if f.hex6 else "color", "filament": i + 1}
            for i, f in enumerate(read_file_filaments(path).filaments)
        ]
    return write_into_3mf(path, make_note([p for p in pieces if p.get("filament") != 1], base=1))


def look_filaments(note: dict[str, Any] | None) -> set[int]:
    """The 1-based filaments that are the look, from a note."""
    if not note:
        return set()
    return {int(piece["filament"]) for piece in note.get("look") or ()}


def gcode_line(note: dict[str, Any]) -> str:
    """The note as one G-code comment line."""
    return LINE_PREFIX + json.dumps(note, separators=(",", ":"), sort_keys=True)


def write_into_3mf(path: str, note: dict[str, Any] | None) -> bool:
    """Put *note* into the 3MF at *path*, replacing any it held.  Returns
    whether the file now carries it."""
    checked = _validated(note)
    if checked is None or not path or not os.path.isfile(path):
        return False
    folder = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".color_only_", suffix=".3mf", dir=folder)
    os.close(fd)
    try:
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
            for item in src.infolist():
                if item.filename != MEMBER:
                    dst.writestr(item, src.read(item.filename))
            dst.writestr(MEMBER, json.dumps(checked, sort_keys=True))
        shutil.move(tmp, path)
        return True
    except Exception:  # noqa: BLE001 -- a file that cannot take the note keeps none
        logger.debug("color-only note not written into %s", path, exc_info=True)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return False


def read_note(path: str | None) -> dict[str, Any] | None:
    """The note *path* carries (a 3MF, a sliced 3MF or G-code), or ``None``."""
    if not path or not os.path.isfile(path):
        return None
    try:
        if path.lower().endswith(".3mf"):
            from kiln.gcode_metadata import read_member_text, sliced_gcode_member
            from kiln.untrusted_zip import UntrustedZipFile

            with UntrustedZipFile(path) as zf:
                if MEMBER in set(zf.namelist()):
                    return _validated(json.loads(read_member_text(zf, MEMBER, 64 * 1024)))
                member = sliced_gcode_member(zf)
                if member is None:
                    return None
                return _from_lines(read_member_text(zf, member, 512 * 1024).splitlines()[:_HEAD_LINES])
        with open(path, encoding="utf-8", errors="replace") as fh:
            head = [next(fh, "") for _ in range(_HEAD_LINES)]
        return _from_lines(head)
    except Exception:  # noqa: BLE001 -- unreadable is an ordinary print
        logger.debug("color-only note not read from %s", path, exc_info=True)
        return None


def carry_into_gcode(model_path: str | None, gcode_path: str | None) -> bool:
    """Write the note *model_path* carries into the G-code sliced from it,
    as its first line.  Returns whether the G-code now carries it.  A model
    without a note, a sliced 3MF, or a G-code already carrying one is left
    as it is."""
    note = read_note(model_path)
    if note is None or not gcode_path or gcode_path.lower().endswith((".3mf", ".stl", ".obj")):
        return False
    try:
        if read_note(gcode_path) is not None:
            return True
        with open(gcode_path, encoding="utf-8", errors="surrogateescape") as fh:
            body = fh.read()
        with open(gcode_path, "w", encoding="utf-8", errors="surrogateescape") as fh:
            fh.write(gcode_line(note) + "\n" + body)
        return True
    except Exception:  # noqa: BLE001 -- the slice stands without the note
        logger.debug("color-only note not carried into %s", gcode_path, exc_info=True)
        return False


#: What :func:`one_feed_verdict` answers.
HOLD, NOT_SEEN = "hold", "not_seen"


def one_feed_verdict(
    note: dict[str, Any] | None,
    *,
    filaments_in_file: int,
    mapping: list[int] | None,
    single_feed: bool,
    unread: bool,
) -> str | None:
    """Whether a print of a file carrying *note* puts its color-only look
    in the same filament as the rest of the part.

    *filaments_in_file* is how many filaments the file declares, *mapping*
    the slot each filament prints from (0-based by filament, ``None`` when
    nothing routes them), *single_feed* whether the printer prints from one
    feed, *unread* whether it could not be read.  Answers :data:`HOLD` (it
    would not show), :data:`NOT_SEEN` (the printer could not be read), or
    ``None`` (it shows, or the file carries no note).
    """
    look = look_filaments(note)
    if not look:
        return None
    base = int(note["base"]) if note else 1
    if max(look) > max(filaments_in_file, 1) or base > max(filaments_in_file, 1):
        # Sliced to fewer filaments than the look needs: already one color.
        return HOLD
    if mapping:
        try:
            base_slot = mapping[base - 1]
            if any(mapping[f - 1] == base_slot for f in look):
                return HOLD
            return None
        except IndexError:
            return HOLD
    if single_feed:
        return HOLD
    return NOT_SEEN if unread else None


def said(note: dict[str, Any] | None, verdict: str | None, *, feed: str | None = None) -> str:
    """The sentence for *verdict* on a file carrying *note*, or ``""``.
    *feed* is ``"single"`` for a printer that feeds one filament (loading a
    second is no way on) or ``"unit_empty"`` for a unit with nothing loaded
    yet."""
    if not verdict or not note:
        return ""
    names = [p["name"] for p in note.get("look") or () if p.get("name")]
    if note.get("what") == MARK and len(names) == 1 and len(note.get("look") or ()) == 1:
        subject, is_, it, shows = f"{names[0]} on this part", "is", "it", "shows"
        what = "made only of color"
    else:
        subject, is_, it, shows = "the colors on this part", "are", "them", "show"
        what = "its whole look"
    subject = subject[0].upper() + subject[1:]
    if verdict == NOT_SEEN:
        return (
            f"{subject} {is_} {what}: Kiln could not read what this printer has loaded, and "
            f"{it.replace('them', 'they')} {shows} only when printed in {'its' if it == 'it' else 'their'} own filament."
        )
    load = {
        "single": "Print it on a printer that holds every color",
        "unit_empty": f"Nothing is loaded in the printer's unit yet: load the part's color and {'its' if it == 'it' else 'their'} own",
    }.get(feed or "", f"Load a filament for {it} beside the part's")
    return (
        f"{subject} {is_} {what}, and this print puts {it} in the same filament as the rest of "
        f"the part, so {it.replace('them', 'they')} would not show. {load}, or remake {it} as a raised or "
        f"cut-in shape, which {shows} in one color."
    )


def _from_lines(lines: list[str]) -> dict[str, Any] | None:
    for line in lines:
        if line.startswith(LINE_PREFIX):
            try:
                return _validated(json.loads(line[len(LINE_PREFIX):]))
            except ValueError:
                return None
    return None


def _validated(note: Any) -> dict[str, Any] | None:
    """*note* reduced to what a note may hold, or ``None``."""
    if not isinstance(note, dict) or note.get("v") != VERSION:
        return None
    base = note.get("base", 1)
    if isinstance(base, bool) or not isinstance(base, int) or base < 1:
        return None
    pieces: list[dict[str, Any]] = []
    for raw in note.get("look") or ():
        if not isinstance(raw, dict):
            continue
        filament = raw.get("filament")
        if isinstance(filament, bool) or not isinstance(filament, int) or filament < 1 or filament == base:
            continue
        name = " ".join(str(raw.get("name") or "").split())[:_MAX_NAME]
        pieces.append({"name": name, "filament": filament})
        if len(pieces) >= _MAX_PIECES:
            break
    if not pieces:
        return None
    what = note.get("what") if note.get("what") in (MARK, COLORS) else COLORS
    return {"v": VERSION, "base": base, "look": pieces, "what": what}
