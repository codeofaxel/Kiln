"""Public-Kiln → kiln-pro bridge for ONE printer's catalog record.

The limits a print on a cataloged printer is held to, the curated hardware
variants that may raise one, the spec sheet and the per-material recipes,
the design capability profile, the tuned slicer profile and which materials
the printer runs are kiln-pro's (https://kiln3d.com): one record per
printer, served one printer at a time.
Public Kiln keeps the ROSTER -- which printers exist and what they are
called -- the ``motion`` block, the multi-material add-on table and the
generic ``default`` rows.  Its four loaders (:mod:`kiln.safety_profiles`,
:mod:`kiln.printer_intelligence`, :mod:`kiln.design_intelligence`,
:mod:`kiln.slicer_profiles`) ask here for a row they do not hold and parse
their block of the answer into their own caches, so every door downstream
resolves exactly as it did when the rows were bundled.

A record comes from one of four places, tried in order:

1. **kiln-pro importable** (and the hosted server, which is one):
   :func:`kiln_pro.device_intelligence.printer_catalogue.printer_record`
   answers on this computer.  Nothing is kept on disk: kiln-pro is the disk.
2. **kept on this computer**, fresh: the answer the servers gave when the
   printer was set up, in ``~/.kiln/printer_catalogue/<id>.json``.  The
   catalog changes only when Kiln is deployed, so a kept record is read
   for a week before it is asked about again.
3. **served**: Kiln's servers answer through :data:`WIRE_TOOL`, asked through
   the door every served tool uses (:func:`kiln.server._pro_api_call`), and
   the answer is kept (2) -- this is what makes print-time safety work
   offline after setup.
4. **kept, however old**: on any miss (offline, signed out, the service
   silent) the record this computer was last told is still the record.

No record is a miss, worded by :func:`why_unanswered` from the four served
causes (:mod:`kiln.served_answer`), and the loaders fall back to the generic
floor: a ceiling below every cataloged printer's, never above one.  A
printer the catalog has no row for is a SETTLED answer (``known: false``),
remembered for the process and kept on disk for a day
(:data:`UNKNOWN_FRESH_FOR_S`), so an unknown machine is asked about once a
day rather than by every new Kiln process, and a row added later is still
found the next day.  Only a settled answer is kept that way; a miss never is.

One record per call, never a roster: the catalog is served the way every
other curated table is.  Nothing here raises.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from kiln.served_answer import LOCAL_FAULT_CODE, Miss, classify_answer, classify_transport_error, clause, local_fault

logger = logging.getLogger(__name__)

#: The served tool that answers for one printer.
WIRE_TOOL = "get_printer_record"
#: The five blocks a record carries; each public loader parses its own
#: (safety_profiles / printer_intelligence / design_intelligence, which reads
#: ``design`` and ``compat`` / slicer_profiles).
BLOCKS = ("safety", "intel", "design", "slicer", "compat")
#: Blocks a record may arrive without and still be the record.  ``compat``
#: (which materials the printer runs) joined the record after installs had
#: kept four-block records and while servers still answer with four: a
#: record without it is whole for the other four loaders, and the
#: compatibility check answers that printer from the generic floor.
OPTIONAL_BLOCKS = ("compat",)
#: The blocks without which an answer is not a record at all.
REQUIRED_BLOCKS = tuple(block for block in BLOCKS if block not in OPTIONAL_BLOCKS)
#: Where the same answer is read from when kiln-pro IS installed here
#: (imported by name in :func:`_local`, never by a string, so a static
#: reader of the call graph sees the crossing).
LOCAL_MODULE = "kiln_pro.device_intelligence.printer_catalogue"  # spelling-ok: kiln-pro path
#: Setting a printer up is a person waiting; a command on the way to a
#: print must not wait longer than this for a record it can do without.
_CONSULT_TIMEOUT_S: float = 4.0
#: After the service fails to answer, how long it is left alone.  The same
#: backoff the nozzle, blade and melt bridges use.
SERVICE_BACKOFF_S: float = 300.0
#: How long a kept record is read without asking again.  The catalog is
#: corrected by a deploy, not by the hour.
FRESH_FOR_S: float = 7 * 24 * 3600.0
#: How long a kept "no row" answer is read without asking again.  Shorter
#: than a record's week: a printer the catalog gains should reach the
#: install that owns it within a day.  Kept on disk, not only in process
#: memory: an install starting Kiln every few minutes would otherwise ask
#: about its uncatalogued printer hundreds of times a day.
UNKNOWN_FRESH_FOR_S: float = 24 * 3600.0
#: Where a served record is kept on an install without kiln-pro.
KEEP_DIR = Path.home() / ".kiln" / "printer_catalogue"  # spelling-ok: stored folder

_service_down_until: float = 0.0
_service_down_miss: Miss | None = None
#: spelling (as asked) -> the record, or ``None`` for a settled "no row".
_answers: dict[str, dict[str, Any] | None] = {}
#: spelling -> why the last ask for it had no answer; cleared by an answer.
_last_miss: dict[str, Miss] = {}
#: spelling -> when it may be asked about again after a miss that was not
#: the service's (signed out, refused).  Every command on the way to a
#: print asks for the record; without this a signed-out install would read
#: its token file on each one.  Short, so a sign-in is noticed within it.
_retry_after: dict[str, float] = {}
MISS_RETRY_S: float = 15.0
#: A miss with nothing asked of Kiln's servers: kiln-pro on this computer failed.
_NOT_ASKED = LOCAL_FAULT_CODE


def available() -> bool:
    """True when kiln-pro is installed here WITH its catalog file.

    The reader alone is not enough: kiln-pro's wheel leaves the file out,
    so a pip-installed kiln-pro has the reader and nothing to read, and
    trusting it would hand every printer the floor and never ask the
    servers.  The Fly deploy and a repo checkout have the file.
    """
    try:
        from kiln_pro.device_intelligence.printer_catalogue import (  # spelling-ok: kiln-pro path
            catalogue_present as catalog_present,  # spelling-ok: kiln-pro name
        )

        return bool(catalog_present())
    except Exception:  # noqa: BLE001 -- an older kiln-pro, or none: the served door
        return False


def _key(printer_id: Any) -> str:
    return str(printer_id or "").strip().lower() if isinstance(printer_id, str) else ""


def _is_record(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("printer_id"), str)
        and bool(value["printer_id"])
        and all(isinstance(value.get(block), dict) for block in REQUIRED_BLOCKS)
    )


def _blocks_of(value: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The blocks *value* (a record) carries, each a copy; an optional block
    that is missing or malformed is left out rather than spoiling the rest."""
    return {block: dict(value[block]) for block in BLOCKS if isinstance(value.get(block), dict)}


def printer_record(printer_id: Any) -> dict[str, Any] | None:
    """ONE printer's record for *printer_id*, or ``None``.

    ``{"printer_id", "matched_by", "display_name", "safety", "intel",
    "design", "slicer", "compat"}`` (``compat`` may be absent: an older
    server's answer, or a record kept by an older Kiln, which is asked for
    again once and stands on any miss) --
    ``printer_id`` is the catalog's own id, which may differ from the
    spelling asked (``creality_k1c`` is answered as ``k1c``), and is the key
    a loader caches under.  ``None`` is one of two things, told apart by
    :func:`why_unanswered`: the catalog has no row (``""``), or nothing
    answered (a served cause).  Never raises.
    """
    key = _key(printer_id)
    if not key:
        return None
    if available():
        record, miss = _local(key)
        if miss is None:
            _last_miss.pop(key, None)
            return record
        _last_miss[key] = miss
        return None
    if key in _answers:
        return _answers[key]
    kept = _kept(key)
    if kept is not None and kept[1] <= FRESH_FOR_S and not _kept_before_blocks(key):
        _last_miss.pop(key, None)
        _answers[key] = kept[0]
        return kept[0]
    if kept is None:
        unknown_age = _kept_unknown(key)
        if unknown_age is not None and unknown_age <= UNKNOWN_FRESH_FOR_S:
            _last_miss.pop(key, None)
            _answers[key] = None
            return None
    if time.monotonic() < _retry_after.get(key, 0.0):
        return kept[0] if kept is not None else None
    answer, miss = _served(key)
    if miss is None:
        _last_miss.pop(key, None)
        _retry_after.pop(key, None)
        _answers[key] = answer
        if answer is not None:
            _keep(key, answer)
        elif kept is None:
            # A record kept earlier is never overwritten by a "no row".
            _keep_unknown(key)
        return answer
    _last_miss[key] = miss
    _retry_after[key] = time.monotonic() + MISS_RETRY_S
    if kept is not None:
        if kept[1] <= FRESH_FOR_S:
            # Kept by an older Kiln that did not know every block: asked for
            # again once, and on a miss the kept record still stands, as a
            # record and not a miss (its four loaders have their answer).
            _last_miss.pop(key, None)
            _answers[key] = kept[0]
        return kept[0]
    return None


def _local(key: str) -> tuple[dict[str, Any] | None, Miss | None]:
    try:
        from kiln_pro.device_intelligence.printer_catalogue import printer_record as local_record

        record = local_record(key)
    except Exception as exc:  # noqa: BLE001 -- a loader never fails for want of it
        return None, local_fault(exc)
    return ({**record, **_blocks_of(record)} if _is_record(record) else None), None


def _served(key: str) -> tuple[dict[str, Any] | None, Miss | None]:
    """The hosted record (``None`` for a settled "no row"), or a miss."""
    global _service_down_until, _service_down_miss
    if time.monotonic() < _service_down_until:
        return None, _service_down_miss or Miss("unanswered", "SERVER_UNREACHABLE")
    try:
        from kiln.server import _pro_api_call
    except Exception:  # noqa: BLE001
        return None, Miss("unanswered", _NOT_ASKED, "this install could not open its connection to Kiln's servers")
    try:
        answer = _pro_api_call(WIRE_TOOL, _timeout=_CONSULT_TIMEOUT_S, _asked_by_user=False, printer_model=key)
    except Exception as exc:  # noqa: BLE001 -- the network is a degrade, never a refusal to go on
        logger.debug("printer record not served", exc_info=True)
        miss = classify_transport_error(exc)
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        _service_down_miss = miss
        return None, miss
    if isinstance(answer, dict) and answer.get("success"):
        if answer.get("known") is False:
            return None, None
        if _is_record(answer):
            return {
                "printer_id": answer["printer_id"],
                "matched_by": str(answer.get("matched_by") or ""),
                "display_name": str(answer.get("display_name") or answer["printer_id"]),
                **_blocks_of(answer),
            }, None
        return None, Miss("unanswered", detail="an answer with no record in it")
    miss = classify_answer(answer) or Miss("unanswered", detail="an answer that did not say it succeeded")
    if isinstance(answer, dict) and answer.get("code") == "SERVER_UNREACHABLE":
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        _service_down_miss = miss
    return None, miss


def nozzles_for_sizes(
    printer_id: Any, sizes: list[float], filament_map: list[int] | None = None,
) -> tuple[dict[str, Any] | None, Miss | None]:
    """The nozzle record of *printer_id* for ONE slice whose nozzles are
    fitted at different *sizes* (one per nozzle position, in order), and for
    *filament_map* when the person chose which nozzle each filament prints
    from: ``(record, None)``, or ``(None, miss)``.

    Asked for each such slice and kept nowhere.  With kiln-pro on this
    computer it answers here; otherwise Kiln's servers do, signed in.  A
    printer or a set of sizes there is no answer for is a ``refused`` miss
    carrying the reason.  Never raises.
    """
    key = _key(printer_id)
    if not key:
        return None, Miss("refused", "INVALID_ARGUMENT", "the slice names no printer")
    asked: dict[str, Any] = {"nozzle_sizes": [float(size) for size in sizes]}
    if filament_map:
        asked["filament_map"] = [int(position) for position in filament_map]
    if available():
        try:
            from kiln_pro.device_intelligence.printer_catalogue import printer_record as local_record

            answer: Any = local_record(key, **asked)
        except Exception as exc:  # noqa: BLE001 -- a slice never fails for want of it
            code = getattr(exc, "code", None)
            if isinstance(code, str) and code:
                return None, Miss("refused", code, str(exc))
            return None, local_fault(exc)
    else:
        try:
            from kiln.server import _pro_api_call

            answer = _pro_api_call(
                WIRE_TOOL, _timeout=_CONSULT_TIMEOUT_S, _asked_by_user=False, printer_model=key, **asked,
            )
        except Exception as exc:  # noqa: BLE001 -- the network is a miss, said by the caller
            logger.debug("nozzle record for sizes not served", exc_info=True)
            return None, classify_transport_error(exc)
        miss = classify_answer(answer)
        if miss is not None:
            return None, miss
    nozzles = (answer.get("slicer") or {}).get("nozzles") if isinstance(answer, dict) else None
    if not isinstance(nozzles, dict) or not isinstance(nozzles.get("preset_extras"), dict):
        return None, Miss("unanswered", detail="an answer with no nozzle record in it")
    return dict(nozzles), None


# ---------------------------------------------------------------------------
# Kept on this computer (an install without kiln-pro only)
# ---------------------------------------------------------------------------


def _keep_path(key: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "_-." else "_" for ch in key)[:96]
    return KEEP_DIR / f"{safe}.json"


def _kept(key: str) -> tuple[dict[str, Any], float] | None:
    """``(record, age in seconds)`` kept for *key*, or ``None``."""
    path = _keep_path(key)
    try:
        if not path.exists():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- an unreadable record is no record
        logger.debug("kept printer record unreadable", exc_info=True)
        return None
    record = raw.get("record") if isinstance(raw, dict) else None
    if not _is_record(record):
        return None
    try:
        kept_at = float(raw.get("kept_at") or 0.0)
    except (TypeError, ValueError):
        kept_at = 0.0
    return record, max(0.0, time.time() - kept_at)


def _kept_before_blocks(key: str) -> bool:
    """True when the record kept for *key* was kept by a Kiln that did not
    know every block in :data:`BLOCKS` and is missing one: it is asked for
    again once, so this install picks up the block.  A record kept by this
    Kiln that lacks a block is the servers' whole answer and is not."""
    try:
        raw = json.loads(_keep_path(key).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- nothing kept: nothing to re-ask
        return False
    record = raw.get("record") if isinstance(raw, dict) else None
    if not isinstance(record, dict) or all(isinstance(record.get(b), dict) for b in BLOCKS):
        return False
    known = raw.get("blocks")
    return not (isinstance(known, list) and set(BLOCKS) <= set(known))


def _kept_unknown(key: str) -> float | None:
    """Age in seconds of a kept "no row" answer for *key*, or ``None``."""
    try:
        raw = json.loads(_keep_path(key).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 -- nothing kept, or unreadable: ask
        return None
    if not isinstance(raw, dict) or raw.get("known") is not False:
        return None
    try:
        kept_at = float(raw.get("kept_at") or 0.0)
    except (TypeError, ValueError):
        return None
    return max(0.0, time.time() - kept_at)


def _keep(key: str, record: dict[str, Any]) -> None:
    _write_kept(key, {"kept_at": time.time(), "blocks": list(BLOCKS), "record": record})


def _keep_unknown(key: str) -> None:
    _write_kept(key, {"kept_at": time.time(), "known": False})


def _write_kept(key: str, payload: dict[str, Any]) -> None:
    try:
        KEEP_DIR.mkdir(parents=True, exist_ok=True)
        path = _keep_path(key)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 -- not kept costs one more ask later
        logger.debug("printer catalog answer not kept", exc_info=True)


def kept_record(printer_id: Any) -> dict[str, Any] | None:
    """The record this computer was last told for *printer_id*, however old,
    or ``None``.  Never asks anything."""
    kept = _kept(_key(printer_id))
    return kept[0] if kept else None


# ---------------------------------------------------------------------------
# Misses
# ---------------------------------------------------------------------------


def last_miss(printer_id: Any) -> Miss | None:
    """Why the last ask for *printer_id* had no answer, or ``None``."""
    return _last_miss.get(_key(printer_id))


def why_unanswered(printer_id: Any) -> str:
    """Which served cause left the last ask for *printer_id* without an
    answer: ``offline`` / ``signed_out`` / ``unanswered`` / ``refused``, or
    ``""`` when it was answered (a record, or a settled "no row")."""
    miss = _last_miss.get(_key(printer_id))
    return str(getattr(miss, "cause", "") or "") if miss is not None else ""


def unanswered(printer_id: Any) -> str | None:
    """Why this printer's record could not be had, as a clause, or ``None``.

    Worded to follow the generic floor's own reason in a door's note.
    """
    miss = _last_miss.get(_key(printer_id))
    if miss is None:
        return None
    if miss.code == _NOT_ASKED:
        return f"Kiln can't read this printer's record ({miss.detail.rstrip('. ')})"
    return clause(miss, feature="servers", cannot="get this printer's record", then="set it up again")


def forget() -> None:
    """Drop every remembered answer and miss (tests, and a deliberate reload).
    Records kept on disk stay."""
    global _service_down_until, _service_down_miss
    _answers.clear()
    _last_miss.clear()
    _retry_after.clear()
    _service_down_until, _service_down_miss = 0.0, None


__all__ = [
    "BLOCKS",
    "FRESH_FOR_S",
    "OPTIONAL_BLOCKS",
    "REQUIRED_BLOCKS",
    "KEEP_DIR",
    "MISS_RETRY_S",
    "SERVICE_BACKOFF_S",
    "UNKNOWN_FRESH_FOR_S",
    "WIRE_TOOL",
    "available",
    "forget",
    "kept_record",
    "last_miss",
    "nozzles_for_sizes",
    "printer_record",
    "unanswered",
    "why_unanswered",
]
