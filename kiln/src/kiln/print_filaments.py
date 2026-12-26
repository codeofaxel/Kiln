"""What each print was made in: what was said of its spools, and what came back.

Each print Kiln starts is one row (``print_outcomes`` in
:mod:`kiln.persistence`).  At the start the row is given ``spools_said``: for
each filament the print uses, its place in the file, the plastic the file was
sliced for, what the printer (or a spool tracker beside it) reports of the
spool that feeds it, and what the person told Kiln is loaded, each as its
source wrote it (:mod:`kiln.fed_from`, :mod:`kiln.spool_said`)::

    {"filaments": [{"position": 1, "file": "PETG",
                    "printer": {"from": "bambu", "material": "PETG", "color": "161616FF"},
                    "told": {"material": "PETG", "color": "black"}}]}

It goes to the person's Kiln account with the print's ending
(:mod:`kiln.outcome_courier`).  What the print was made in comes back in the
answer, is kept on the row as ``printed_with`` (:func:`keep`), and is shown as
it came: ``said`` ("black PETG"), ``known_from`` and the ``filaments``.  A
print with no answer says only its plastic, where all of them name the same.

What the person says it was printed in is kept beside the rest in their own
words (``corrected``, :func:`correct`), and shown until the answer comes.

Nothing here raises into a print.  On Kiln's servers no print is the caller's,
and nothing is written.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Iterable, Mapping
from functools import lru_cache
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "MADE_IN",
    "correct",
    "fields_of",
    "forget_slots",
    "keep",
    "note_start",
    "plastic_names",
    "said",
    "with_filaments_said",
]

#: The row's own key for what came back, and a push's answer's.
MADE_IN = "printed_with"
#: The most filaments a row lists, and the most characters of what came back.
MAX_FILAMENTS, _MAX_CHARS = 16, 8000
#: The most characters of what the person says a print was made in.
MAX_WORDS = 200
#: The longest a correction waits on Kiln's servers (seconds).
_WAIT_S = 8.0

#: What a plastic's name is written in, and a short one (``PA6-CF20``).
_NAME = re.compile(r"[A-Za-z0-9 +._-]{1,40}")
_SHORT_NAME = re.compile(r"[A-Za-z0-9+]{1,8}(?:-[A-Za-z0-9]{1,4}| [A-Za-z0-9+]{1,8})?")


@lru_cache(maxsize=512)
def _plastic_in(name: str) -> str:
    """The plastic *name* names, or empty."""
    from kiln.ams_routing import _reported_as

    return _reported_as(" ".join(re.findall(r"[A-Za-z0-9+-]+", name))) or ""


def plastic_names(texts: Iterable[Any]) -> list[str]:
    """Each of *texts* as a plastic's name: as written when Kiln knows it,
    else the plastic it names, empty when it names none.  One short name Kiln
    does not know ("nGen", "PLA Basic") is kept as written among them all.  A
    file's author may have written them, so no sentence is kept, in one name
    or across several."""
    from kiln.catalog_keys import resolve_material_key
    from kiln.design_intelligence import load_table_materials

    known, new, out = load_table_materials(), None, []
    for text in texts:
        name = " ".join(dict.fromkeys(text.split())) if isinstance(text, str) else ""
        if not (_NAME.fullmatch(name) and resolve_material_key(name, known)):
            plastic = _plastic_in(name)
            if name.upper() != plastic and _SHORT_NAME.fullmatch(name) and (plastic or " " not in name):
                new = new or name
            name = name if name == new else plastic
        out.append(name)
    return out


def _hosted() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- unsure is treated as hosted: write nothing
        return True


def note_start(job_id: str | None, filaments: list[dict[str, Any]]) -> bool:
    """Write what is said of the filaments of a print Kiln started
    (:func:`kiln.fed_from.said_at_start`) onto the row that start opened, once,
    with the one plastic all of it names, when the start named none.  A row
    nothing is said on is left as it is.  Never raises."""
    if not job_id or _hosted() or not 1 <= len(filaments) <= MAX_FILAMENTS or not any(len(one) > 1 for one in filaments):
        return False
    try:
        from kiln.persistence import get_db

        names = plastic_names(one.get("file") for one in filaments)
        said_of = [{**one, "file": name} for one, name in zip(filaments, names, strict=True)]
        seen = [(one.get(who) or {}).get("material") for one in said_of for who in ("printer", "told")]
        named = set(filter(None, [*names, *plastic_names(seen)]))
        plastic = named.pop() if len(named) == 1 else None
        return get_db().set_outcome_spools(job_id, {"filaments": said_of}, plastic)
    except Exception:  # noqa: BLE001 -- bookkeeping never affects a print
        logger.debug("spools not written for %s", job_id, exc_info=True)
        return False


def forget_slots(file_name: str) -> None:
    """Take back what the start of *file_name* wrote of its spools: the
    printer took other slots than it named.  Never raises."""
    if _hosted():
        return
    try:
        from kiln.persistence import get_db

        db = get_db()
        row = db.print_row_for_ending(None, file_name)
        if row is not None and row.get("outcome") == "pending":
            db.clear_outcome_spools(row["id"])
    except Exception:  # noqa: BLE001 -- bookkeeping never affects a print
        logger.debug("spools not cleared for %s", file_name, exc_info=True)


def fields_of(row: Mapping[str, Any]) -> dict[str, Any]:
    """``{"spools_said": {...}}``, as a print row goes to its account, else ``{}``."""
    held = row.get("spools_said")
    return {"spools_said": held} if isinstance(held, dict) and held else {}


def _made_in(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    held = row.get(MADE_IN) if isinstance(row, Mapping) else None
    return held if isinstance(held, dict) and held.get("said") else None


def said(row: Mapping[str, Any] | None) -> str | None:
    """What the print on *row* was made in ("black PETG"), when Kiln's
    servers have said; ``None`` otherwise."""
    held = _made_in(row)
    return str(held["said"]) if held and held.get("filaments") else None


def with_filaments_said(record: dict[str, Any], row: Mapping[str, Any] | None) -> dict[str, Any]:
    """*record* with ``printed_with`` from the print row *row* when it has
    one; else *record* as it is."""
    held = _made_in(row)
    return {**record, MADE_IN: held} if held else record


def _checked(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """What a print was made in, as Kiln's servers write it, or ``None``."""
    words, known_from, filaments = raw.get("said"), raw.get("known_from"), raw.get("filaments")
    if not (isinstance(words, str) and words and isinstance(known_from, str) and isinstance(filaments, list)):
        return None
    held = {"said": words, "known_from": known_from, "filaments": filaments}
    return held if filaments and len(json.dumps(held)) <= _MAX_CHARS else None


def keep(answer: Any, went_up: Mapping[str, tuple[int, float]], *, db: Any) -> dict[int, dict[str, str]]:
    """Keep what a push's *answer* says each print was made in, on the rows
    it names (*went_up*: by the id each went up under, its row's own and when
    the person last said what it was made in).  Returns, by row, what to tell
    the person of the words they sent: ``left_out`` for those that were not
    used, ``not_kept`` for why none was."""
    tell: dict[int, dict[str, str]] = {}
    answered = answer.get(MADE_IN) if isinstance(answer, dict) else None
    for sync_id, raw in answered.items() if isinstance(answered, dict) else ():
        if sync_id not in went_up or not isinstance(raw, dict):
            continue
        (row_id, as_of), plastic = went_up[sync_id], raw.get("material")
        about = {key: raw[key][:300] for key in ("left_out", "not_kept") if isinstance(raw.get(key), str)}
        if about:
            tell[row_id] = about
        db.keep_outcome_made_in(
            row_id, _checked(raw), plastic if isinstance(plastic, str) else None,
            as_of=as_of, words_kept="not_kept" not in about,
        )
    return tell


#: Why the person's words have not been read yet, by what became of the push.
_NOT_READ_YET = {
    "signed_out": "nobody is signed in to Kiln on this computer",
    "offline": "this computer is offline",
    "unanswered": "Kiln's servers didn't answer",
    "choice_unread": "Kiln's servers didn't answer",
    "refused": "Kiln's servers didn't take it just now",
}


def correct(row_id: int, words: str) -> dict[str, str]:
    """Keep *words*, what the person says the print with row id *row_id* was
    made in, on its row, and have Kiln's servers read them now.

    Returns what to tell the person: nothing when all of them were read, else
    ``left_out`` or ``not_kept`` (:func:`keep`), or ``waiting`` when they are
    on this computer and not read yet, with why."""
    from kiln import outcome_courier
    from kiln.persistence import get_db

    db = get_db()
    db.add_outcome_words(row_id, words, at=time.time())
    sent = outcome_courier.push_now(wait=_WAIT_S)
    tell, row = (sent.get("told") or {}).get(row_id) or {}, db.print_outcome_row(row_id) or {}
    if tell or said(row):
        return tell
    why = _NOT_READ_YET.get(str(sent.get("cause") or sent.get("why")), "this print isn't in your Kiln account")
    if row.get("outcome") == "pending":
        why = "this print hasn't ended"
    return {"waiting": f"Your words are kept with this print on this computer. Kiln hasn't read them yet because {why}."}
