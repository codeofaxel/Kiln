"""Public-Kiln -> Kiln's servers: one material's fuller record.

The public catalog (``data/design_knowledge/materials.json``) is each
material's floor: print and bed ranges, warping, the volumetric ceiling, and
the food, fume, ventilation and flame words.  The rest of a material's record is kiln-pro's
(https://kiln3d.com), free with a free account, asked one material at a time
in one of three places, in order:

1. **kiln-pro on this computer** (Kiln's servers), imported by name in
   :func:`_local`, never by a string, so a static reader of the call graph
   sees the crossing.
2. **kept on this computer**: the answer the servers gave the last time
   this material was asked about, in ``~/.kiln/material_properties/<id>.json``,
   read for :data:`KEPT_FOR_S` and only while this computer is signed in.
3. **served**: Kiln's servers answer through :data:`WIRE_TOOL`, asked through
   the door every served tool uses (:func:`kiln.server._pro_api_call`), and
   the answer is kept (2).  A refusal drops the kept copy.

An answer is ``{"thermal": {...}, "chemical": {...}, "bonding": {...}}``,
also kept for the process once it comes (:func:`kept` reads it back without
asking).  A miss (offline, signed out, no answer, refused) comes back as a
:class:`kiln.served_answer.Miss` and never as a record: the door answers with
the floor and says, in :func:`missing_sentence`, that the fuller record was
not in hand and why.

A material's printing temperatures (its nozzle and bed ranges) are read by
every door through :func:`material_temperatures`, the one reader: the
figures when they are in hand, else the miss that says why.  Nothing here
raises.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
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
#: The record's nozzle and bed ranges, in degrees C, in its ``thermal`` block.
NOZZLE_FIELD = "print_temp_range_c"
BED_FIELD = "bed_temp_range_c"
#: How long a kept record is read without asking again.  Older, it is asked
#: for again, and a miss then leaves it unread.
KEPT_FOR_S: float = 7 * 24 * 3600.0
#: Where a served record is kept on an install without kiln-pro.
KEEP_DIR = Path.home() / ".kiln" / "material_properties"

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
    on_disk = _kept_on_disk(key)
    if on_disk is not None:
        _answers[key] = on_disk
        return kept(key), None
    record, miss = _served(key, asked_by_user=asked_by_user)
    if record is not None:
        _answers[key] = record
        _keep_on_disk(key, record)
    elif miss is not None and miss.cause == "refused":
        _forget_on_disk(key)
    return record, miss


def _signed_in() -> bool:
    """Whether this computer holds a Kiln sign-in it can send with."""
    try:
        from kiln.auth_session import resolve_api_bearer

        return bool(resolve_api_bearer().token)
    except Exception:  # noqa: BLE001 -- unsure is signed out
        return False


def _is_kept_record(value: Any) -> bool:
    return isinstance(value, dict) and bool(value) and all(
        block in BLOCKS and isinstance(values, dict) for block, values in value.items()
    )


def _shared_server() -> bool:
    """Whether this process serves many accounts at once (nothing is kept on its disk)."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- unsure keeps nothing
        return True


def _kept_on_disk(key: str) -> dict[str, dict[str, Any]] | None:
    """The record kept on this computer for *key*, while it is younger than
    :data:`KEPT_FOR_S` and this computer is signed in; else ``None``."""
    from kiln._pro_material_bridge import read_kept

    if _shared_server():
        return None
    found = read_kept(KEEP_DIR, key)
    if found is None:
        return None
    record, kept_at = found
    if not _is_kept_record(record) or time.time() - kept_at > KEPT_FOR_S:
        return None
    if not _signed_in():
        return None
    return {block: dict(values) for block, values in record.items()}


def _keep_on_disk(key: str, record: dict[str, dict[str, Any]]) -> None:
    from kiln._pro_material_bridge import write_kept

    if _shared_server():
        return
    write_kept(KEEP_DIR, key, {block: dict(values) for block, values in record.items() if block in BLOCKS})


def _forget_on_disk(key: str) -> None:
    from kiln._pro_material_bridge import forget_kept_file

    forget_kept_file(KEEP_DIR, key)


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


# ---------------------------------------------------------------------------
# A material's printing temperatures: the one reader every door asks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MaterialTemperatures:
    """A catalog material's nozzle and bed ranges in degrees C, or why they
    are not in hand.

    ``known`` is whether Kiln's catalog has the material at all; an unknown
    material carries no ranges and no miss.  For a known material,
    ``miss`` says why the ranges are not in hand (one of the four served
    causes), and is ``None`` when they are.
    """

    material_id: str
    nozzle_range: tuple[int, int] | None
    bed_range: tuple[int, int] | None
    miss: Miss | None = None
    known: bool = True

    @property
    def in_hand(self) -> bool:
        """Whether the nozzle range is in hand."""
        return self.nozzle_range is not None

    @property
    def missing(self) -> bool:
        """Whether Kiln knows the material and its temperatures are not in hand."""
        return self.known and self.miss is not None and not self.in_hand


def _span(pair: Any) -> tuple[int, int] | None:
    if isinstance(pair, (list, tuple)) and len(pair) >= 2:
        try:
            return int(pair[0]), int(pair[1])
        except (TypeError, ValueError):
            return None
    return None


def _public_profile(word: str) -> Any:
    """The public catalog's profile for *word*, or ``None``."""
    try:
        from kiln.catalog_keys import resolve_material_key
        from kiln.design_intelligence import get_public_material_profile, list_public_material_profiles

        keys = [row.material_id for row in list_public_material_profiles()]
        key = resolve_material_key(word, keys) or word
        return get_public_material_profile(key)
    except Exception:  # noqa: BLE001 -- an unreadable catalog knows nothing
        logger.debug("material %r not looked up", word, exc_info=True)
        return None


def _catalog_stand_in(profile: Any) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """The nozzle and bed ranges the bundled catalog states for *profile*,
    read as the record in hand.  ``(None, None)`` when it states none."""
    thermal = getattr(profile, "thermal", None)
    if not isinstance(thermal, dict):
        return None, None
    return _span(thermal.get("print_temp_range_c")), _span(thermal.get("bed_temp_range_c"))


def material_temperatures(
    material: Any, *, asked_by_user: bool = False, profile: Any = None
) -> MaterialTemperatures:
    """*material*'s printing temperatures (a catalog id or any spelling the
    catalog resolves), or why they are not in hand.  A caller that already
    holds the material's profile hands it in as *profile*; otherwise the
    material is looked up in the public catalog alone.  Never raises."""
    word = str(material or "").strip()
    if not word:
        return MaterialTemperatures("", None, None, known=False)
    if profile is None:
        profile = _public_profile(word)
    if profile is None:
        return MaterialTemperatures(word.lower(), None, None, known=False)
    material_id = str(getattr(profile, "material_id", "") or word).lower()
    nozzle, bed = _catalog_stand_in(profile)
    if nozzle is not None:
        return MaterialTemperatures(material_id, nozzle, bed)
    record, miss = ask(material_id, asked_by_user=asked_by_user)
    thermal = (record or {}).get("thermal") or {}
    nozzle, bed = _span(thermal.get(NOZZLE_FIELD)), _span(thermal.get(BED_FIELD))
    if nozzle is not None:
        return MaterialTemperatures(material_id, nozzle, bed)
    return MaterialTemperatures(
        material_id, None, bed,
        miss=miss or Miss("unanswered", detail="the material's record carries no printing temperatures"),
    )


def _possessive(name: str) -> str:
    """``"PETG's"``, ``"ABS's"``, ``"these materials'"``."""
    return f"{name}'" if name.endswith("s") else f"{name}'s"


def temperatures_missing_sentence(
    temps: MaterialTemperatures,
    *,
    name: str,
    on_the_line: str,
    wont: str,
    then: str = "try again",
    safe_remedy: str = "",
) -> str:
    """The one sentence a door says when *temps* are not in hand: what was on
    the line, why Kiln can't get *name*'s printing temperatures, what it
    therefore did not do, what still works (*safe_remedy*), and how to get
    them.  ``""`` when they are in hand or Kiln does not know the material."""
    if not temps.missing or temps.miss is None:
        return ""
    return sentence(
        temps.miss,
        feature="material record",
        on_the_line=on_the_line,
        cannot=f"get {_possessive(name)} printing temperatures",
        wont=wont,
        safe_remedy=safe_remedy,
        then=then + free_account_note(temps.miss),
    )


def forget() -> None:
    """Drop every answer kept for the process.  Records kept on disk stay."""
    _answers.clear()


__all__ = [
    "BED_FIELD",
    "BLOCKS",
    "KEEP_DIR",
    "KEPT_FOR_S",
    "LOCAL_MODULE",
    "MAX_MATERIAL_CHARS",
    "NOZZLE_FIELD",
    "SIGN_IN_NAME",
    "WIRE_TOOL",
    "MaterialTemperatures",
    "ask",
    "available",
    "forget",
    "kept",
    "material_temperatures",
    "merged",
    "missing_sentence",
    "temperatures_missing_sentence",
    "with_fuller_record",
]
