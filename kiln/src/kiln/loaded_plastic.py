"""Is the plastic a print was sliced for loaded on the printer that would run it?

One answer for every place Kiln hands a print to a printer without a person
looking at the spool in that moment: the queue choosing a printer for a
waiting job, the start of a print nobody asked for in that call
(:meth:`kiln.printers.base.PrinterAdapter.start_print`), and job routing's
list of printers (:mod:`kiln.routing_candidates`).

Three facts, each read where Kiln already keeps it:

* **what the print wants**: the plastic its file was sliced for, read by the
  one reader of a print file's material (:func:`kiln.gcode.slicer_filament_types`,
  through :func:`kiln.file_metadata.extract_metadata`), from the job's own
  record, a local copy, or the copy Kiln sliced (:mod:`kiln.monitor_twin`).
  A file that names more than one plastic answers nothing here: which slot
  feeds which part is the multi-colour check's question;
* **what is loaded**: every slot Kiln has a record for on that printer
  (:class:`kiln.materials.MaterialTracker`), as a person told Kiln or the
  printer reported it;
* **whether they are the same plastic**: :func:`kiln.ams_routing.same_plastic`,
  which tells two spellings of one plastic apart from two plastics.

The verdict is ``differs`` only when both sides are known and no slot on
record holds the plastic; anything unknown is ``unknown``, and an unknown
never holds a print back.  Never raises.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

logger = logging.getLogger(__name__)

MATCH = "match"
DIFFERS = "differs"
UNKNOWN = "unknown"

#: The code a start nobody asked for in that moment is refused with when the
#: printer has another plastic loaded than its file was sliced for.
PLASTIC_DIFFERS_CODE = "LOADED_PLASTIC_DIFFERS"

#: What a plastic's name may be: letters, digits, ``+`` and ``-``, no spaces,
#: at most 16 characters (``PLA``, ``PLA+``, ``PETG-CF``).  A name read from a
#: print file or a record is anyone's text; anything else is no plastic, so no
#: sentence Kiln writes ever carries more than a word from it.
_PLASTIC_NAME = re.compile(r"[A-Z0-9][A-Z0-9+-]{0,15}")


def _plastic_name(raw: Any) -> str | None:
    """*raw* as a plastic's name, upper-cased, or ``None`` when it is not one."""
    text = str(raw or "").strip().upper()
    return text if _PLASTIC_NAME.fullmatch(text) else None


def plastic_of_file(path: str | None) -> str | None:
    """The one plastic the print file at *path* was sliced for, upper-cased,
    or ``None`` for no file, no plastic named, or more than one."""
    if not path or not os.path.isfile(str(path)):
        return None
    try:
        from kiln.file_metadata import extract_metadata

        label = extract_metadata(str(path)).material_hint
    except Exception:  # noqa: BLE001 -- a file that cannot be read names nothing
        logger.debug("plastic of a print file not read", exc_info=True)
        return None
    label = str(label or "").strip()
    if " + " in label:
        return None
    return _plastic_name(label)


def plastic_of_job(file_name: str | None, metadata: dict[str, Any] | None = None) -> str | None:
    """The plastic a print was sliced for: the job's own record, else the
    file itself when it is on this computer, else the copy Kiln sliced under
    that name.  ``None`` when none of them says."""
    stated = _plastic_name((metadata or {}).get("material_type"))
    if stated:
        return stated
    if file_name and os.path.isfile(str(file_name)):
        return plastic_of_file(str(file_name))
    try:
        from kiln.monitor_twin import sliced_entry_for

        entry = sliced_entry_for(str(file_name or "")) or {}
    except Exception:  # noqa: BLE001
        entry = {}
    for key in ("wrapped", "output"):
        found = plastic_of_file(entry.get(key)) if isinstance(entry.get(key), str) else None
        if found:
            return found
    return None


def loaded_rows(printer: Any, *, db: Any = None) -> list[Any]:
    """What Kiln has on record as loaded on *printer* (an adapter or a name),
    one row per slot: read under every name the machine is known by, and in
    each slot the newest record under any of them.  Empty when nothing is on
    record or the record cannot be read."""
    if not printer:
        return []
    try:
        from kiln.materials import MaterialTracker
        from kiln.registry import printer_names

        if db is None:
            from kiln.persistence import get_db

            db = get_db()
        tracker = MaterialTracker(db=db)
        newest: dict[int, Any] = {}
        for name in printer_names(printer) or [str(printer)]:
            for row in tracker.get_all_materials(name):
                held = newest.get(row.tool_index)
                if held is None or (row.loaded_at or 0.0) > (held.loaded_at or 0.0):
                    newest[row.tool_index] = row
    except Exception:  # noqa: BLE001 -- a record that cannot be read is no record
        logger.debug("loaded plastic not read", exc_info=True)
        return []
    return [newest[slot] for slot in sorted(newest)]


def loaded_plastics(printer_name: Any, *, db: Any = None) -> list[str]:
    """Every plastic Kiln has on record as loaded on *printer_name* (a name
    or an adapter), one per slot, upper-cased; empty when nothing is on
    record."""
    rows = loaded_rows(printer_name, db=db)
    out: list[str] = []
    for row in rows:
        kind = _plastic_name(getattr(row, "material_type", None))
        if kind and kind != "UNKNOWN" and kind not in out:
            out.append(kind)
    return out


def verdict(wanted: str | None, loaded: list[str]) -> str:
    """:data:`MATCH` when a slot holds the plastic, :data:`DIFFERS` when every
    slot on record holds another, :data:`UNKNOWN` otherwise."""
    if not wanted or not loaded:
        return UNKNOWN
    from kiln.ams_routing import same_plastic

    answers = [same_plastic(wanted, kind) for kind in loaded]
    if any(answer is True for answer in answers):
        return MATCH
    if all(answer is False for answer in answers):
        return DIFFERS
    return UNKNOWN


def loaded_words(loaded: list[str]) -> str:
    """The plastics on record, for a sentence: ``PLA``, ``PLA and PETG``."""
    if len(loaded) <= 1:
        return "".join(loaded)
    return ", ".join(loaded[:-1]) + " and " + loaded[-1]


def unattended_refusal(
    adapter: Any, file_name: str, local_copy: str | None, a_person_asked: bool, *, db: Any = None,
) -> dict[str, str] | None:
    """The refusal for a start no person asked for in the call making it, on
    a printer whose loaded plastic differs from the one its file was sliced
    for; ``None`` otherwise.  *local_copy* is a copy of the file this start
    would print, when the start has one."""
    if a_person_asked:
        return None
    try:
        name = getattr(adapter, "_kiln_registered_name", None) or None
        if not name:
            return None
        wanted = plastic_of_file(local_copy) or plastic_of_job(file_name)
        loaded = loaded_plastics(adapter, db=db)
        if verdict(wanted, loaded) != DIFFERS:
            return None
        from kiln.quoted_text import fence

        base = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
        shown = fence(base) if base else "this print"
        return {
            "reason": (
                f"{name} has {loaded_words(loaded)} loaded, as Kiln last heard, and {shown} was sliced for "
                f"{wanted}, so Kiln did not start it without you. Load {wanted} and tell Kiln with "
                "`set_material`, or start the print yourself."
            ),
            "code": PLASTIC_DIFFERS_CODE,
        }
    except Exception:  # noqa: BLE001 -- a check that cannot run refuses nothing
        logger.debug("loaded plastic check not run", exc_info=True)
        return None


__all__ = [
    "DIFFERS",
    "MATCH",
    "PLASTIC_DIFFERS_CODE",
    "UNKNOWN",
    "loaded_plastics",
    "loaded_words",
    "plastic_of_file",
    "plastic_of_job",
    "unattended_refusal",
    "verdict",
]
