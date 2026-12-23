"""What a sliced print file says about where it came from.

Contract
--------
* :func:`stamp_gcode` writes one or two comment lines near the top of a G-code
  Kiln has just sliced: ``; kiln_prepared_with = Kiln <version>`` always, and
  ``; kiln_design = <design id> (version <n>)`` when this computer's records
  hold the model that was sliced (:func:`kiln.held_versions.traced`).  The
  version is left out when the records name the design alone, and the whole
  line when they name none.
* It is called at ``kiln.slicer._record_slice``, the tail both slice runners
  share, before a print package is made from the file, so a package's plate
  holds the same bytes and its checksum is made over them.
* :func:`print_of_sentence` is the same answer for a reply.
* :func:`put_near_the_top` writes another step's comment lines in the same
  place.

Safety invariants
-----------------
* Only comment lines are added; no command line changes (pinned by
  ``tests/test_made_with.py``).  A binary G-code is left as made.
* A line holds Kiln's own words, a design id and a version number, and
  nothing else a caller or a model file supplied: no name, note, link, prompt
  or path.  An id that is not short plain text (:data:`_PLAIN_ID`) is not
  written.
* The stamp's lines are for a person to read.  Nothing in Kiln reads them back: which
  design a file is a print of is :mod:`kiln.held_versions`' answer, whatever
  the file says.  Lines of these names already standing between the file's
  blocks before its first command are taken out.
* The first line a slicer wrote stays first, and every block it wrote (its
  header, its settings, a thumbnail) stays whole: the lines go below the
  header block, or below the first line of a file without one.  A file whose
  header has no end is left as made.
* On Kiln's shared servers no design is named.
* Nothing here raises into a slice.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
from typing import Any, BinaryIO

logger = logging.getLogger(__name__)

PREPARED_KEY = "kiln_prepared_with"
DESIGN_KEY = "kiln_design"

#: A design id that may be written into a print file: one short run of plain
#: letters, digits, dots, dashes, underscores and single spaces.
_PLAIN_ID = re.compile(r"[A-Za-z0-9_](?:[ ]?[A-Za-z0-9._-]){0,79}")
#: The largest version number written.
_MAX_NUMBER = 999_999
_OWN_LINE = re.compile(rb"[ \t]*;[ \t]*(?:" + PREPARED_KEY.encode() + rb"|" + DESIGN_KEY.encode() + rb")[ \t]*=")
#: A line that opens or closes a block a slicer wrote.
_BLOCK = re.compile(
    rb"[ \t]*;[ \t]*(?:([A-Z][A-Z_]*)_BLOCK_(START|END)|(thumbnail)(?:_[A-Za-z0-9]+)?[ \t]+(begin|end))\b"
)
#: The most of a file's top read to find where the lines go.
_TOP_BYTES = 4 * 1024 * 1024


def design_of_model(*model_paths: str | None) -> dict[str, Any]:
    """``{"design_id", "version_id"?, "number"?}`` of the saved design the
    first of *model_paths* that one holds is (the file the slicer read, the
    mesh the slice is drawn as), or the part a moved or converted copy of it
    was made from; ``{}`` when none is held, or more than one design holds
    it.  Never raises."""
    try:
        from kiln import held_versions
        from kiln.print_signoff import approved_part

        paths: list[str] = []
        for model in model_paths:
            for path in (model, approved_part(model) if model else None):
                if path and path not in paths and os.path.isfile(path):
                    paths.append(path)
        for path in paths:
            found = held_versions.traced([held_versions.file_sha256(path)], paths=[path])
            if not found:
                continue
            held = held_versions.version(found["version_id"]) if found.get("version_id") else None
            return {**found, **({"number": held.number} if held is not None and held.number >= 1 else {})}
    except Exception:  # noqa: BLE001 -- a file with no design named is still stamped
        logger.debug("design of the sliced model not read", exc_info=True)
    return {}


def head_lines(design: dict[str, Any] | None = None) -> list[str]:
    """The lines a G-code is stamped with; *design* is
    :func:`design_of_model`'s answer for the model sliced."""
    from kiln import __version__

    lines = [f"; {PREPARED_KEY} = Kiln {__version__}"]
    design_id, number = (design or {}).get("design_id"), (design or {}).get("number")
    if type(design_id) is str and _PLAIN_ID.fullmatch(design_id):
        known = type(number) is int and 1 <= number <= _MAX_NUMBER
        lines.append(f"; {DESIGN_KEY} = {design_id}" + (f" (version {number})" if known else ""))
    return lines


def _top_with(fh: BinaryIO, lines: list[str], *, instead_of: re.Pattern[bytes] | None = _OWN_LINE) -> bytes | None:
    """The top of the G-code open at *fh*, up to and with its first command,
    with *lines* put in; ``None`` when it has no place for them.  *fh* is left
    where the rest of the file begins.  *lines* take the place of the standing
    lines *instead_of* matches (the stamp's own), or of none."""
    top: list[bytes] = []
    place: int | None = None
    block, header, read = b"", False, 0
    while read < _TOP_BYTES and (line := fh.readline(_TOP_BYTES)):
        read += len(line)
        edge = _BLOCK.match(line)
        if edge:
            name, opens = edge[1] or edge[3], edge[2] == b"START" or edge[4] == b"begin"
            if opens and not block:
                block = name
                if name == b"HEADER" and not header:
                    header, place = True, None
            elif not opens and name == block:
                block = b""
        elif block in (b"", b"EXECUTABLE") and instead_of is not None and instead_of.match(line):
            continue
        top.append(line)
        if place is None and not block:
            place = len(top)
        if not block or block == b"EXECUTABLE":
            code = line.split(b";", 1)[0].strip()
            if code:
                break
    if place is None:
        return None
    before = top[place - 1]
    end = b"\r\n" if before.endswith(b"\r\n") else b"\n"
    if not before.endswith((b"\n", b"\r")):
        top[place - 1] = before + end
    return b"".join([*top[:place], *(line.encode("ascii") + end for line in lines), *top[place:]])


def stamp_gcode(gcode_path: str | None, *model_paths: str | None) -> dict[str, Any]:
    """Write :func:`head_lines` near the top of the G-code at *gcode_path*, just
    sliced from *model_paths*.  Returns the design the file is a print of
    (:func:`design_of_model`).  Never raises."""
    design = design_of_model(*model_paths)
    put_near_the_top(gcode_path, head_lines(design))
    return design


def put_near_the_top(gcode_path: str | None, lines: list[str]) -> bool:
    """Write comment *lines* into the G-code at *gcode_path*, below its header
    block; whether they were written.  Never raises."""
    path = str(gcode_path or "")
    try:
        from kiln.binary_gcode import holds_binary_gcode

        if not path.lower().endswith(".gcode") or not os.path.isfile(path) or holds_binary_gcode(path):
            return False
        made = path + ".stamping"
        try:
            with open(path, "rb") as src, open(made, "wb") as out:
                top = _top_with(src, lines)
                if top is None:
                    return False
                out.write(top)
                shutil.copyfileobj(src, out, 1 << 20)
            os.replace(made, path)
            return True
        finally:
            with contextlib.suppress(OSError):
                os.unlink(made)
    except Exception:  # noqa: BLE001 -- the slice stands without the lines
        logger.debug("print file not stamped", exc_info=True)
    return False


def print_of_sentence(design: dict[str, Any] | None) -> str:
    """``It is a print of <the saved design's name and version>.`` for a
    reply, the name quoted (:func:`kiln.quoted_text.fence`) and short; ``""``
    for no design.  Never raises."""
    if not design or not design.get("design_id"):
        return ""
    try:
        from kiln.print_consent import _words_on_record
        from kiln.quoted_text import fence

        words = _words_on_record(design)
        return f"It is a print of {fence(str(words))}." if words else ""
    except Exception:  # noqa: BLE001 -- the reply stands without the sentence
        logger.debug("print-of sentence not made", exc_info=True)
        return ""
