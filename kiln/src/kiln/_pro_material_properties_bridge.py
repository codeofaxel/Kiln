"""Public-Kiln -> Kiln's servers: one material's fuller record.

The public catalog (``data/design_knowledge/materials.json``) is each
material's floor: print and bed ranges, warping, the volumetric ceiling, and
the food, fume, ventilation and flame words.  The rest of a material's record
is kiln-pro's (https://kiln3d.com), free with a free account, asked one
material at a time in one of two places, in order:

1. **kiln-pro on this computer** (Kiln's servers), imported by name in
   :func:`_local`, never by a string, so a static reader of the call graph
   sees the crossing.
2. **served**: Kiln's servers answer through :data:`WIRE_TOOL`, asked through
   the door every served tool uses (:func:`kiln.server._pro_api_call`).

An answer is ``{"thermal": {...}, "chemical": {...}, "bonding": {...}}``,
kept for the process once it comes (:func:`kept` reads it back without
asking).  A miss (offline, signed out, no answer, refused) comes back as a
:class:`kiln.served_answer.Miss` and never as a record: the door answers with
the floor and says, in :func:`missing_sentence`, that the fuller record was
not in hand and why.  Nothing here raises.
"""

from __future__ import annotations

import logging
from typing import Any

from kiln.served_answer import (
    Miss,
    ask_briefly,
    classify_answer,
    fields,
    free_account_note,
    local_fault,
    sentence,
)

logger = logging.getLogger(__name__)

#: The served tool that answers one material's record.
WIRE_TOOL = "material_properties"
#: What the sign-in sentence calls the answer asked for.
SIGN_IN_NAME = "Kiln's material record"
#: Where the same answer is read from when kiln-pro IS installed here.
LOCAL_MODULE = "kiln_pro.material_properties"
#: The blocks a record carries; nothing else in an answer travels on.
BLOCKS: tuple[str, ...] = ("thermal", "chemical", "bonding")
#: The longest material name asked about.
MAX_MATERIAL_CHARS = 64

#: material -> the record Kiln's servers gave, for this process.
_answers: dict[str, dict[str, dict[str, Any]]] = {}

#: ``_local``'s answer when kiln-pro is not on this computer.
_NOT_HERE = object()


def available() -> bool:
    """True when kiln-pro is installed here with its material record."""
    try:
        import kiln_pro.material_properties  # noqa: F401

        return True
    except ImportError:
        return False


def _key(material: Any) -> str:
    return str(material or "").strip().lower()


def kept(material: str) -> dict[str, dict[str, Any]] | None:
    """The record already in hand for *material*, or ``None``.  Asks nothing."""
    record = _answers.get(_key(material))
    return {block: dict(values) for block, values in record.items()} if record else None


def ask(material: str, *, asked_by_user: bool = True) -> tuple[dict[str, dict[str, Any]] | None, Miss | None]:
    """``(record, None)`` for one material, or ``(None, miss)``.

    A record already in hand is returned without asking.  *asked_by_user*
    says whether the person asked about this material (a lookup) or the
    record is read on the way to something else.  Never raises."""
    key = _key(material)
    if not key or len(key) > MAX_MATERIAL_CHARS:
        return None, Miss("refused", code="INVALID_INPUT", detail="Name one material as text, such as `petg`.")
    local = _local(key)
    if local is not _NOT_HERE:
        return local  # type: ignore[return-value]
    in_hand = kept(key)
    if in_hand is not None:
        return in_hand, None
    record, miss = _served(key, asked_by_user=asked_by_user)
    if record is not None:
        _answers[key] = record
    return record, miss


def _local(material: str) -> Any:
    try:
        from kiln_pro.material_properties import for_the_wire as _engine_record
    except ImportError:
        return _NOT_HERE
    try:
        answer = _engine_record(material)
    except Exception as exc:  # noqa: BLE001 -- a local fault is a miss to word, never a traceback
        return None, local_fault(exc, where="the material record on this computer")
    return _read(answer)


def _served(material: str, *, asked_by_user: bool) -> tuple[dict[str, dict[str, Any]] | None, Miss | None]:
    try:
        import kiln.server as _srv
    except Exception as exc:  # noqa: BLE001 -- no served door here is a miss, never a traceback
        return None, local_fault(exc, where="the served door on this computer")
    answer, miss = ask_briefly(
        lambda wait: _srv._pro_api_call(
            WIRE_TOOL,
            _timeout=wait,
            _asked_by_user=asked_by_user,
            _feature=SIGN_IN_NAME,
            material=material,
        ),
        host=getattr(_srv, "_HOSTED_KILN_API_URL", None),
    )
    if miss is not None:
        return None, miss
    return _read(answer)


def _read(answer: Any) -> tuple[dict[str, dict[str, Any]] | None, Miss | None]:
    """The record an answer carries, or the miss it is instead."""
    if isinstance(answer, dict) and answer.get("success") is True:
        record = answer.get("record")
        if isinstance(record, dict):
            blocks = {b: dict(record[b]) for b in BLOCKS if isinstance(record.get(b), dict)}
            if blocks and all(isinstance(record.get(b), dict) for b in BLOCKS if b in record):
                return blocks, None
        return None, Miss("unanswered", detail="no material record in the answer")
    miss = classify_answer(answer) if isinstance(answer, dict) else None
    return None, miss or Miss("unanswered", detail="an answer that did not say it succeeded")


def merged(floor: dict[str, Any], record: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    """*floor* (a material's public blocks) with *record*'s blocks added.

    A value the floor states is kept as the floor states it; the record only
    adds what the floor leaves out."""
    out = {key: (dict(value) if isinstance(value, dict) else value) for key, value in floor.items()}
    for block, values in (record or {}).items():
        current = out.get(block)
        base = dict(current) if isinstance(current, dict) else {}
        out[block] = {**values, **base}
    return out


def with_fuller_record(
    floor: dict[str, Any], material: str, *, key: str | None = None, asked_by_user: bool = True,
) -> dict[str, Any]:
    """A lookup's reply body: *floor* with the record merged in when it
    comes, under *key* (or at the top level), plus ``record_in_hand``; on a
    miss, ``record_note`` (:func:`missing_sentence`) and the miss's fields.
    Never raises."""
    record, miss = ask(material, asked_by_user=asked_by_user)
    body = merged(floor, record)
    out: dict[str, Any] = {key: body} if key else dict(body)
    out["record_in_hand"] = record is not None
    if record is None:
        miss = miss or Miss("unanswered", detail="no material record in the answer")
        out["record_note"] = missing_sentence(miss)
        out.update(fields(miss))
    return out


def missing_sentence(
    miss: Miss,
    *,
    on_the_line: str = "This answer is the material's public floor; its fuller record comes from Kiln's servers",
    cannot: str = "get this material's fuller record",
    wont: str = "answers with the floor only, which is not the whole record",
) -> str:
    """The one sentence a door adds when the fuller record was not in hand."""
    return sentence(
        miss,
        feature="material record",
        on_the_line=on_the_line,
        cannot=cannot,
        wont=wont,
        then="ask again" + free_account_note(miss),
    )


__all__ = [
    "BLOCKS",
    "LOCAL_MODULE",
    "MAX_MATERIAL_CHARS",
    "SIGN_IN_NAME",
    "WIRE_TOOL",
    "ask",
    "available",
    "kept",
    "merged",
    "missing_sentence",
    "with_fuller_record",
]
