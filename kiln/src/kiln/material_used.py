"""How much plastic a print used, kept on the print's own record.

Each print Kiln starts is one row (``print_outcomes`` in
:mod:`kiln.persistence`).  At the start the file Kiln sent is read once
(:func:`kiln.learned_print_time.note_start_estimate`), and :func:`note_start`
writes four facts onto the row the start opened, from what that file states:

* ``material_grams``: the grams the print uses, to two decimals; empty when
  the file states no weight;
* ``material_basis``: where that figure came from, one of :data:`BASES`:
  ``slicer`` (the slicer worked it out from its own filament settings),
  ``maker`` (worked out from the filament maker's own figure that Kiln
  supplied), ``general`` (worked out from the material's general figure,
  an estimate), or ``unknown`` (the file states no weight);
* ``material_label``: the filament the weight is for, as the file names it,
  else the material the row already names; empty when neither does;
* ``material_grams_by_extruder``: one figure per extruder, only when the file
  states more than one.

Where Kiln supplied the figure behind a weight, the file says so in one
comment line (:func:`mark_line`), so the word travels with the file: Kiln's
own slice writes it (``kiln.slicer._record_slice``), and so does the copy
Kiln finishes for a printer's screen
(:func:`kiln.printers.gcode_complete.complete_gcode_for_printer`).  A weight
in a file without that line is the slicer's own.

Free at every plan, and on this computer whether or not anyone is signed in;
the row's account copy carries the same fields
(:func:`kiln.outcome_courier.account_row`).  No reply or record holds a
density.  Nothing here raises into a print or a slice, and on Kiln's servers
nothing is written.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from collections.abc import Iterable, Mapping
from typing import Any

from kiln import print_filaments

logger = logging.getLogger(__name__)

__all__ = [
    "BASES",
    "CAME_OUT",
    "COLUMNS",
    "GENERAL",
    "KILN_FIGURES",
    "MAKER",
    "SLICER",
    "UNKNOWN",
    "fields_of",
    "figure_of_served",
    "for_prints",
    "mark_file",
    "mark_line",
    "marked_figure",
    "note_start",
    "read",
    "said",
    "with_material_used",
]

#: The slicer worked the weight out from its own filament settings.
SLICER = "slicer"
#: Worked out from the filament maker's own figure, supplied by Kiln.
MAKER = "maker"
#: Worked out from the material's general figure: an estimate.
GENERAL = "general"
#: The file states no weight.
UNKNOWN = "unknown"
#: Every word ``material_basis`` may hold.
BASES = (SLICER, MAKER, GENERAL, UNKNOWN)
#: The words a file's own line may hold: the figures Kiln supplies.
KILN_FIGURES = (MAKER, GENERAL)

#: The four columns, on the computer's row and on the account's copy.
COLUMNS = ("material_grams", "material_basis", "material_label", "material_grams_by_extruder")

#: The key of the line Kiln writes into a file whose weight Kiln's figure made.
MARK_KEY = "kiln_filament_weight"
_MARK = re.compile(r"^\s*;\s*kiln_filament_weight\s*=\s*([a-z_]+)\s*$")

#: The most grams one print is taken to use; a larger figure is a broken count.
MAX_GRAMS = 100_000.0
#: The most extruders one row lists.
MAX_EXTRUDERS = 16
#: A filament's words as a row keeps them.
_LABEL = re.compile(r"^[A-Za-z0-9 +._\-]{1,40}$")
_LABEL_CHARS = 40

_GCODE_EXTENSIONS = (".gcode", ".gco", ".g")


# ---------------------------------------------------------------------------
# The line in the file
# ---------------------------------------------------------------------------


def mark_line(figure: str) -> str:
    """The comment line saying a file's weight was worked out from *figure*
    (one of :data:`KILN_FIGURES`).

    :raises ValueError: any other word.
    """
    if figure not in KILN_FIGURES:
        raise ValueError(f"not a figure Kiln supplies: {figure!r}")
    return f"; {MARK_KEY} = {figure}"


def mark_file(path: str | os.PathLike[str] | None, figure: str | None) -> bool:
    """Append :func:`mark_line` to the G-code file at *path*.  Only ever adds
    a comment after the last line.  ``False`` for a file that is not G-code,
    one that cannot be written, or a word not in :data:`KILN_FIGURES`.
    Never raises."""
    if not path or figure not in KILN_FIGURES or not str(path).lower().endswith(_GCODE_EXTENSIONS):
        return False
    try:
        with open(path, "rb+") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            last = b"\n"
            if size:
                fh.seek(size - 1)
                last = fh.read(1)
                fh.seek(0, os.SEEK_END)
            line = (mark_line(figure) + "\n").encode("ascii")
            fh.write(line if last in (b"\n", b"\r") else b"\n" + line)
        return True
    except OSError:
        logger.debug("weight line not written to %s", path, exc_info=True)
        return False


def marked_figure(lines: Iterable[str] | None) -> str | None:
    """The figure *lines* say their weight was worked out from: ``maker``
    when every such line says so, ``general`` when any line says anything
    else, ``None`` when there is none."""
    found = {m.group(1) for m in (_MARK.match(str(line)) for line in lines or ()) if m}
    if not found:
        return None
    return MAKER if found == {MAKER} else GENERAL


def figure_of_served(words: Any) -> str:
    """The figure a weight from Kiln's servers was worked out from, by what
    the answer says of it: ``maker`` when it was the filament named, else
    ``general``."""
    return MAKER if isinstance(words, str) and words.strip() == "the filament named" else GENERAL


# ---------------------------------------------------------------------------
# Reading a file
# ---------------------------------------------------------------------------


def _grams(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return round(number, 2) if math.isfinite(number) and 0 < number <= MAX_GRAMS else None


def _label(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    names = filter(None, print_filaments.plastic_names(value.split(" + ")))
    text = " + ".join(dict.fromkeys(names))[:_LABEL_CHARS].strip()
    return text if _LABEL.fullmatch(text) else None


def _file_label(text: str, per_extruder: tuple[float, ...]) -> str | None:
    """The filament the file names for what it prints, as one label
    (:func:`kiln.gcode.slicer_material_label`): one type for every filament
    it lists, or the types of the extruders that push filament when the
    lists line up; ``None`` when that cannot be told."""
    from kiln.gcode import slicer_filament_types, slicer_material_label

    types = [t.strip() for t in slicer_filament_types(text)]
    lined_up = len(types) == len(per_extruder) > 1
    if lined_up:
        types = [t for t, g in zip(types, per_extruder, strict=True) if g > 0]
    if len({t.upper() for t in types if t}) > 1 and not lined_up:
        return None
    return _label(slicer_material_label(types))


def read(lines: Iterable[str] | None, *, material: str | None = None) -> dict[str, Any]:
    """The four facts of the file whose top and end are *lines*
    (:func:`kiln.file_metadata.printed_gcode_lines`), by the one reader of a
    file's filament totals (:func:`kiln.gcode.slicer_filament_totals`).

    *material* is what the print's row already names, the label when the
    file names none.  A file with no weight answers ``material_basis``
    ``unknown`` and no grams.  Never raises.
    """
    held = [str(line).rstrip("\r\n") for line in lines or ()]
    out: dict[str, Any] = {"material_grams": None, "material_basis": UNKNOWN,
                           "material_label": None, "material_grams_by_extruder": None}
    try:
        from kiln.gcode import slicer_filament_totals

        text = "\n".join(held)
        totals = slicer_filament_totals(text) if held else None
        grams = _grams(totals.weight_g) if totals is not None else None
        per = tuple(float(g) for g in totals.grams) if totals is not None else ()
        if grams is not None:
            out["material_grams"] = grams
            out["material_basis"] = marked_figure(held) or SLICER
            listed = [_grams(g) or 0.0 for g in per]
            if 1 < len(listed) <= MAX_EXTRUDERS and sum(listed) > 0:
                out["material_grams_by_extruder"] = listed
        out["material_label"] = (_file_label(text, per) if held else None) or _label(material)
    except Exception:  # noqa: BLE001 -- a file that cannot be read states no weight
        logger.debug("the file's weight was not read", exc_info=True)
        out["material_label"] = out["material_label"] or _label(material)
    return out


# ---------------------------------------------------------------------------
# The start
# ---------------------------------------------------------------------------


def _hosted() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- unsure is treated as hosted: write nothing
        return True


def note_start(job_id: str | None, lines: Iterable[str] | None) -> None:
    """Write the four facts of the file a start sent (*lines*, or ``None``
    when Kiln could not read it) onto the row that start opened, once.
    Never raises."""
    if not job_id:
        return
    try:
        from kiln.runtime_env import is_hosted_multitenant
    except ImportError:  # cannot tell where this runs: write nothing
        return
    if is_hosted_multitenant():
        return
    try:
        from kiln.persistence import get_db

        db = get_db()
        row = db.get_print_outcome(job_id) or {}
        db.set_outcome_material(job_id, read(lines, material=row.get("material_type")))
    except Exception:  # noqa: BLE001 -- bookkeeping never affects a print
        logger.debug("material use not written for %s", job_id, exc_info=True)


# ---------------------------------------------------------------------------
# Reading a row back
# ---------------------------------------------------------------------------


def fields_of(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """The four facts of a print row, each in its own shape, and only those
    it holds; empty for a row written before they were kept."""
    if not isinstance(row, Mapping):
        return {}
    basis = row.get("material_basis")
    if basis not in BASES:
        return {}
    out: dict[str, Any] = {"material_basis": basis}
    grams = _grams(row.get("material_grams"))
    if grams is not None and basis != UNKNOWN:
        out["material_grams"] = grams
    elif basis != UNKNOWN:
        return {}
    label = _label(row.get("material_label"))
    if label:
        out["material_label"] = label
    per = row.get("material_grams_by_extruder")
    if isinstance(per, str):
        try:
            per = json.loads(per)
        except ValueError:
            per = None
    if isinstance(per, list) and 1 < len(per) <= MAX_EXTRUDERS and "material_grams" in out:
        listed = [_grams(g) or 0.0 for g in per]
        if all(isinstance(g, (int, float)) and not isinstance(g, bool) for g in per) and sum(listed) > 0:
            out["material_grams_by_extruder"] = listed
    return out


def _amount(grams: float) -> str:
    if grams >= 10:
        return f"{math.floor(grams + 0.5):d} g"
    return f"{round(grams, 1):g} g"


#: The endings that mean the print came out, in every record's words: the
#: print's own row (``outcome``), the account's copy (``ending``) and the
#: print history (``status``).
CAME_OUT = frozenset({"success", "completed", "came_out"})


def _ending(row: Mapping[str, Any]) -> str:
    for key in ("outcome", "ending", "status"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def said(row: Mapping[str, Any] | None) -> str | None:
    """How much plastic the print on *row* used, in words: "used 48 g of
    black PETG" for a print that came out (the filament it was made in, when
    the row says: :mod:`kiln.print_filaments`).  "Its file called for 48 g of
    PETG" for any other ending and "its file calls for ..." while the ending
    is not known, since the file's figure is the whole print's: there the
    filament is the one the file names, never the spool.  "(estimated)" after
    any of them when the figure is the material's general one.  ``None``
    when the row holds no weight."""
    facts = fields_of(row)
    grams = facts.get("material_grams")
    if grams is None:
        return None
    amount, in_the_file = _amount(grams), facts.get("material_label") or "filament"
    ending = _ending(row or {})
    if ending in CAME_OUT:
        words = f"used {amount} of {print_filaments.said(row) or in_the_file}"
    elif ending in ("", "pending"):
        words = f"its file calls for {amount} of {in_the_file}"
    else:
        words = f"its file called for {amount} of {in_the_file}"
    return f"{words} (estimated)" if facts["material_basis"] == GENERAL else words


def with_material_used(record: dict[str, Any], row: Mapping[str, Any] | None) -> dict[str, Any]:
    """*record* with what the print row *row* says of its plastic:
    ``material_used`` (the facts and ``said``) when it holds a weight, and
    ``printed_with`` when it says what the print was made in
    (:func:`kiln.print_filaments.with_filaments_said`)."""
    record = print_filaments.with_filaments_said(record, row)
    if isinstance(row, Mapping) and _ending(row) in ("", "pending"):
        # The row's ending not settled yet: the record's own word stands.
        row = {**row, "outcome": None, "ending": None, "status": record.get("status")}
    words = said(row)
    if words is None:
        return record
    return {**record, "material_used": {**fields_of(row), "said": words}}


def for_prints(entries: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """The print row behind each history entry in *entries* (each with
    ``job_id``, ``printer_name``, ``started_at``, ``completed_at`` and
    ``file_name``) that says something of its plastic, by the entry's
    ``job_id``, as :func:`with_material_used` reads them
    (:meth:`kiln.persistence.KilnDB.material_used_for_prints`).  Empty on
    Kiln's servers or when the rows cannot be read.  Never raises."""
    asked = [
        {**{k: entry.get(k) for k in ("job_id", "printer_name", "started_at", "completed_at", "file_name")},
         "key": entry.get("job_id")}
        for entry in entries
        if isinstance(entry, Mapping) and isinstance(entry.get("job_id"), str) and entry.get("job_id")
    ]
    if not asked or _hosted():
        return {}
    try:
        from kiln.persistence import get_db

        rows = get_db().material_used_for_prints(asked)
        return {key: row for key, row in rows.items() if said(row) or row.get(print_filaments.MADE_IN)}
    except Exception:  # noqa: BLE001 -- a history read never fails on this
        logger.debug("material use not read", exc_info=True)
        return {}
