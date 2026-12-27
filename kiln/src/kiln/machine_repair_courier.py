"""Carries a printer's repair marks to the person's Kiln account, and back.

A mark on a printer's repair record (:mod:`kiln.machine_repairs`) is made on
the computer the printer is connected to.  A person with two computers, or
one who marks a printer from the web, wants that mark to follow the printer
everywhere: when the person is signed in, this courier sends every mark made
here up to their account and brings down the marks made elsewhere for the
same printers, so routing, the start warning and ``set_machine_repair``'s
``condition`` read one record wherever the mark was made.

What goes up, and nothing else: for each mark, its own account id (random,
minted here once), the machine as a one-way code
(:func:`kiln.outbound_guard.machine_code`: the same code for the same machine
on this computer, meaningless anywhere else), the status, the kind, and when
it was made -- never the note (a note can name a serial or a place) and never
the printer's name.  Beside the marks, one announcement per printer this
computer has set up: its code, its model word, and, for a printer whose own
secret both computers already hold or whose own board reports an id, a
shared code (:func:`kiln.machine_repairs.shared_code`) that lets the account
tell two computers are looking at one machine without either serial leaving;
and, for a printer run from a controller that reports an id, a controller
code (:func:`kiln.machine_repairs.controller_code`) that lets the account
tell two printers on two controllers apart; and, for a printer built in one
of several sizes, the size it is recorded as here (three numbers and whether
its own configuration or its owner said it).

What comes down: the account's marks for this computer's printers, resolved
through the account's links, absorbed into this computer's record under the
ids they already carry (so a mark is never taken twice, and this computer's
own marks come back as themselves), with any copy the account no longer
names for that printer taken back (a link the person undid); the size the
account holds for each, kept here unless the printer itself said one; and the
questions the account cannot
answer alone -- a printer marked from another computer that may be one of
this computer's unlinked printers of the same model.  Those are answered
through :func:`answer_question` (``set_machine_repair(same_as=...)`` /
``different_from=...``), or on the web, or in the host's own dialog.

Not sent: anything at all when nobody is signed in, and anything on Kiln's
own servers.  Switched off with ``KILN_REPAIR_COURIER=0``; quiet under a
test run or a sandbox unless ``KILN_REPAIR_COURIER_IN_TESTS=1``.
:func:`push_soon` is called by :func:`kiln.machine_repairs.mark` after every
mark, so every door that writes one is covered without knowing this module
exists; it never raises and never waits.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from typing import Any

from kiln.served_answer import read_refusal

logger = logging.getLogger(__name__)

TOOL = "machine_repair_courier"
SYNC_PATH = "/api/cloud/machines/repairs/sync"
ANSWER_PATH = "/api/cloud/machines/links/answer"
SWITCH_ENV = "KILN_REPAIR_COURIER"
TEST_OPT_IN_ENV = "KILN_REPAIR_COURIER_IN_TESTS"
#: The most marks one sync carries, matching what the server takes.
MAX_ROWS = 200
#: How long a burst of marks is gathered before it goes up (seconds).
_GATHER_S = 3.0
#: The longest one sync waits on Kiln's servers (seconds).
_WAIT_S = 15.0
#: How long a tool reply waits for the account before answering without it.
_ACCOUNT_REPLY_WAIT_S = 8.0

#: How long this computer waits before it asks again (seconds) when the
#: account did not say, and the least and the most it waits when it did.
ASK_AGAIN_S = 300.0
_ASK_AGAIN_MIN_S, _ASK_AGAIN_MAX_S = 60.0, 3600.0
#: The most names one printer is asked about under.
_MAX_NAMES = 8

_SYNC_ID = re.compile(r"^[0-9a-f]{32}$")
_QUESTION_ID = re.compile(r"^q:[0-9a-f]{16,32}$")
_WORD = re.compile(r"^[a-z_]{1,40}$")

_lock = threading.Lock()
_timer: threading.Timer | None = None
#: Set while a sync is on the wire, and when a mark was offered during
#: it: that sync may have read its marks already, so one more follows it.
_syncing = threading.Event()
_offered_while_syncing = False
#: The open questions the account last handed this computer, by the
#: machine code of the printer here they are about.  Read by the tool and
#: the host dialog; filled only by :func:`sync`.
_questions: dict[str, list[dict[str, Any]]] = {}


def _enabled() -> bool:
    if os.environ.get(SWITCH_ENV, "").strip() == "0":
        return False
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return False
    except Exception:  # noqa: BLE001 -- an unknown posture sends nothing
        return False
    try:
        from kiln.dev_home_guard import SANDBOX_ENV, _pytest_running

        if (_pytest_running() or os.environ.get(SANDBOX_ENV, "").strip()) and not os.environ.get(
            TEST_OPT_IN_ENV, ""
        ).strip():
            return False
    except Exception:  # noqa: BLE001
        return False
    return True


def push_soon() -> None:
    """Send the owed marks a moment from now, on one background thread."""
    global _timer, _offered_while_syncing
    if not _enabled():
        return
    with _lock:
        if _timer is not None and _timer.is_alive():
            if _syncing.is_set():
                _offered_while_syncing = True
            return
        _timer = threading.Timer(_GATHER_S, _sync_quietly)
        _timer.daemon = True
        _timer.start()


def _sync_quietly() -> None:
    global _timer, _offered_while_syncing
    _syncing.set()
    try:
        sync()
    except Exception:  # noqa: BLE001 -- the next mark tries again
        logger.debug("printer repair courier sync failed", exc_info=True)
    finally:
        _syncing.clear()
        with _lock:
            _timer = None
            again, _offered_while_syncing = _offered_while_syncing, False
        if again:
            push_soon()


def _cancel_pending() -> None:
    global _timer
    with _lock:
        if _timer is not None:
            _timer.cancel()
            _timer = None


def account_mark(row: dict[str, Any], sync_id: str) -> dict[str, Any]:
    """*row* as it goes to the account: the named fields, nothing else."""
    from kiln.outbound_guard import machine_code

    out: dict[str, Any] = {
        "source_id": sync_id,
        "status": row.get("status"),
        "marked_at": float(row.get("marked_at") or 0.0),
        "created_at": float(row.get("created_at") or 0.0),
    }
    code = machine_code(row.get("machine_fingerprint")) if row.get("machine_fingerprint") else None
    if code:
        out["machine_code"] = code
    kind = row.get("kind")
    if isinstance(kind, str) and _WORD.match(kind):
        out["kind"] = kind
    return out


def name_code(name: str) -> str:
    """The one-way code of a printer's name here: what tells the account which
    of the printers on the website this one is, without the name."""
    said = str(name).strip()[:64].strip().lower()
    return "nc:" + hashlib.sha256(f"kiln-printer-name-v1|{said}".encode()).hexdigest()[:24]


def _model_of(adapter: Any, *, open_printer: bool = True) -> str | None:
    try:
        from kiln.community_autofire import _declared_model, resolve_adapter_model

        model = resolve_adapter_model(adapter) if open_printer else _declared_model(adapter)
    except Exception:  # noqa: BLE001 -- the model word is a label; the code is the identity
        model = getattr(adapter, "printer_model", None) or getattr(adapter, "_printer_model", None)
    text = " ".join(str(model or "").split())
    return text[:80] or None


def _saved_entry(name: str) -> dict[str, Any]:
    from kiln.printer_model_resolver import _load_yaml_config

    entry = ((_load_yaml_config() or {}).get("printers") or {}).get(name)
    return entry if isinstance(entry, dict) else {}


def _kit_size_of(name: str) -> dict[str, Any]:
    """The size a printer built in several sizes is recorded as here, as the
    announcement carries it: three numbers and the kind of source."""
    from kiln.served_steps import _kit_size_fact

    fact: dict[str, Any] = {}
    _kit_size_fact(_saved_entry(name), fact)
    return fact


def _take_kit_sizes(machines: dict[str, Any], by_code: dict[str, dict[str, Any]]) -> int:
    """Keep the account's size for each printer here that has none read off
    the printer itself (an answer given on the web, or read by another
    computer).  How many were taken."""
    from kiln.printers.bed_fit import catalog_printer_id, kit_bed_named
    from kiln.printers.kit_bed import remember
    from kiln.safety_profiles import BED_FROM_OWNER, BED_FROM_PRINTER

    taken = 0
    for code, held in (machines or {}).items():
        announced = by_code.get(code)
        kept = (held or {}).get("kit_bed") if isinstance(held, dict) else None
        if not announced or not isinstance(kept, dict):
            continue
        entry = _saved_entry(announced["name"])
        row = catalog_printer_id(str(entry.get("printer_model") or ""), typos=False)
        # Only one of the maker's sizes, and only ever as the owner's word: what
        # the account says is never taken as read off this printer.
        bed = kit_bed_named(row, kept.get("bed_mm")) if row else None
        here = _kit_size_of(announced["name"])
        if bed is None or here.get("kit_bed_source") == BED_FROM_PRINTER or here.get("kit_bed_mm") == list(bed):
            continue
        try:
            remember(announced["name"], bed, kind=BED_FROM_OWNER, where="your Kiln account")
            taken += 1
        except ValueError:
            continue
    return taken


def announcements(registry: Any = None, *, open_printer: bool = True) -> list[dict[str, Any]]:
    """One announcement per printer set up here that Kiln can tell apart:
    ``{"fingerprint", "name", "machine_code", "model", "shared_code",
    "controller_code", "name_codes"}``.  The fingerprint and name never leave;
    they key what comes back.  ``name_codes`` are the one-way codes of every
    name it is saved under.  A shared code two printers here both carry is
    left off both.  Without *open_printer* no printer is asked for its model:
    one nobody declared is left out."""
    from kiln.machine_repairs import controller_code, shared_code
    from kiln.outbound_guard import machine_code
    from kiln.registry import ACTIVE_ALIAS, stable_machine_fingerprint

    if registry is None:
        import kiln.server as _srv

        registry = _srv._get_registry()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    names: dict[str, list[str]] = {}
    for name, adapter in registry.list_all().items():
        names.setdefault(stable_machine_fingerprint(adapter) or "", []).append(str(name))
    for name, adapter in registry.list_all().items():
        fp = stable_machine_fingerprint(adapter)
        if not fp or fp in seen:
            continue
        seen.add(fp)
        code = machine_code(fp)
        if not code:
            continue
        entry: dict[str, Any] = {"fingerprint": fp, "name": str(name), "machine_code": code}
        own = [n for n in names[fp] if n.strip().lower() != ACTIVE_ALIAS] or names[fp]
        entry["name_codes"] = [name_code(n) for n in own][:_MAX_NAMES]
        model = _model_of(adapter, open_printer=open_printer)
        if model:
            entry["model"] = model
        shared = shared_code(adapter)
        if shared:
            entry["shared_code"] = shared
        controller = controller_code(adapter)
        if controller:
            entry["controller_code"] = controller
        entry.update(_kit_size_of(str(name)))
        out.append(entry)
    # One shared code on two of this computer's printers names neither.
    carried: dict[str, int] = {}
    for entry in out:
        if entry.get("shared_code"):
            carried[entry["shared_code"]] = carried.get(entry["shared_code"], 0) + 1
    for entry in out:
        if carried.get(entry.get("shared_code") or "", 0) > 1:
            del entry["shared_code"]
    return out


def _absorb(db: Any, printers: dict[str, Any], by_code: dict[str, dict[str, Any]]) -> tuple[int, int]:
    """Keep the account's marks for this computer's printers here, and take
    back the copies the account no longer names for them (a link the person
    undid).  A printer the answer says nothing about keeps what it holds.
    Returns ``(new, taken_back)``."""
    taken = withdrawn = 0
    for code, block in (printers or {}).items():
        here = by_code.get(code)
        if here is None or not isinstance(block, dict) or not isinstance(block.get("marks", []), list):
            continue
        standing: set[str] = set()
        for mark in block.get("marks") or []:
            if not isinstance(mark, dict):
                continue
            source_id = str(mark.get("source_id") or "")
            status = str(mark.get("status") or "")
            if not _SYNC_ID.match(source_id) or status not in ("needed", "done", "clear"):
                continue
            standing.add(source_id)
            kind = mark.get("kind")
            kind = kind if isinstance(kind, str) and _WORD.match(kind) else None
            try:
                marked_at = float(mark.get("marked_at"))
                created_at = float(mark.get("created_at") or marked_at)
            except (TypeError, ValueError):
                continue
            if db.absorb_account_repair(
                here["fingerprint"], here["name"], account_source_id=source_id,
                status=status, kind=kind, marked_at=marked_at, created_at=created_at,
            ):
                taken += 1
        withdrawn += db.withdraw_account_repairs(here["fingerprint"], standing)
    return taken, withdrawn


def _keep_questions(questions: Any, by_code: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for q in questions or []:
        if not isinstance(q, dict) or not _QUESTION_ID.match(str(q.get("id") or "")):
            continue
        code = str(q.get("this_code") or "")
        here = by_code.get(code)
        if here is None:
            continue
        entry = {
            "id": q["id"],
            "printer": here["name"],
            "words": str(q.get("words") or ""),
            "other": {k: q.get(k) for k in ("other_label", "other_model", "other_state", "other_since") if q.get(k)},
        }
        kept.append(entry)
    with _lock:
        _questions.clear()
        for code, here in by_code.items():
            own = [e for e in kept if e["printer"] == here["name"]]
            if own:
                _questions[code] = own
    return kept


def open_questions(fingerprint_or_adapter: Any) -> list[dict[str, Any]]:
    """The questions the account last asked about one printer here, from
    the most recent sync.  Empty when there are none or nothing synced."""
    from kiln.outbound_guard import machine_code

    fp = fingerprint_or_adapter
    if not isinstance(fp, str):
        from kiln.registry import stable_machine_fingerprint

        fp = stable_machine_fingerprint(fp)
    if not fp:
        return []
    code = machine_code(fp)
    with _lock:
        return [dict(q) for q in _questions.get(code or "", [])]


def _held(db: Any, printers: list[dict[str, Any]]) -> dict[str, bool]:
    """Whether this computer's own record holds each printer now."""
    return {p["machine_code"]: db.machine_condition(p["fingerprint"])["state"] == "needs_repair" for p in printers}


def sync(*, db: Any = None, registry: Any = None, limit: int = MAX_ROWS,
         timeout: float | None = None, open_printer: bool = True) -> dict[str, Any]:
    """Send every mark the account has not taken, announce this computer's
    printers, and bring down the account's marks and open questions for
    them.  When what came down changed whether a printer is held here, once
    more, so the account knows it.  Returns what happened, in words a caller
    can show; never raises for the network."""
    how = {"db": db, "registry": registry, "limit": limit, "timeout": timeout, "open_printer": open_printer}
    out, changed = _sync(**how)
    if changed:
        _sync(**how)
    return out


def ask() -> float:
    """Ask the account for the marks on this computer's printers, with nobody
    at it, and how long to wait before asking again (seconds).  A miss of any
    kind changes nothing here."""
    try:
        said = sync(open_printer=False).get("ask_again_s")
    except Exception:  # noqa: BLE001 -- the next ask tries again
        logger.debug("printer repair courier: asking failed", exc_info=True)
        said = None
    again = float(said) if isinstance(said, (int, float)) and not isinstance(said, bool) else ASK_AGAIN_S
    return min(_ASK_AGAIN_MAX_S, max(_ASK_AGAIN_MIN_S, again))


def _sync(*, db: Any, registry: Any, limit: int, timeout: float | None,
          open_printer: bool) -> tuple[dict[str, Any], bool]:
    from kiln.auth_session import resolve_api_bearer

    _cancel_pending()
    # The one switch every door reaches: off by the person, off under a test
    # or a sandbox, off on the hosted process -- nothing is read and nothing
    # is sent.  push_soon checks it too, but a caller that syncs directly
    # (the tool's reply, the command, the host's dialog) lands here.
    if not _enabled():
        return {"synced": False, "why": "switched_off"}, False
    if not resolve_api_bearer().token:
        return {"synced": False, "why": "signed_out"}, False
    if db is None:
        from kiln.persistence import get_db

        db = get_db()
    try:
        printers = announcements(registry, open_printer=open_printer)
    except Exception:  # noqa: BLE001 -- a registry that cannot be read announces nothing
        logger.debug("printer repair courier: printers not announced", exc_info=True)
        printers = []
    by_code = {p["machine_code"]: p for p in printers}
    owed = db.repairs_owed_to_account(limit=limit)

    from kiln.history_courier import _request
    from kiln.outbound_guard import scrub

    marks: list[dict[str, Any]] = []
    sent_ids: dict[str, int] = {}
    for row in owed:
        sync_id = db.claim_repair_sync_id(row["id"])
        if not _SYNC_ID.match(sync_id):
            continue
        marks.append(account_mark(row, sync_id))
        sent_ids[sync_id] = row["id"]
    held = _held(db, printers)
    body = {
        "marks": marks,
        "machines": [{k: v for k, v in p.items() if k in ("machine_code", "model", "shared_code", "controller_code",
                                                         "kit_bed_mm", "kit_bed_source", "name_codes")}
                     | {"needs_repair": held[p["machine_code"]]} for p in printers],
    }
    answer = _request(TOOL, "POST", SYNC_PATH, scrub(body), timeout=timeout or _WAIT_S)
    if answer.get("success") is False or answer.get("status") == "error":
        return {"synced": False, "why": "not_taken", "code": answer.get("code"),
                "error": read_refusal(answer).words(), "owed": len(marks)}, False
    # Taken and refused (a mark the account cannot keep) both mean the
    # account has seen it; nothing is owed twice.
    for row_id in sent_ids.values():
        db.mark_repair_pushed(row_id)
    absorbed, withdrawn = _absorb(db, answer.get("machines") or {}, by_code)
    try:
        sizes = _take_kit_sizes(answer.get("machines") or {}, by_code)
    except Exception:  # noqa: BLE001 -- a size not taken is asked about again
        logger.debug("printer repair courier: sizes not taken", exc_info=True)
        sizes = 0
    questions = _keep_questions(answer.get("questions"), by_code)
    return {
        "synced": True,
        "sent": len(marks),
        "kept": len(answer.get("kept") or []),
        "absorbed": absorbed,
        "withdrawn": withdrawn,
        "sizes_taken": sizes,
        "questions": questions,
        "ask_again_s": answer.get("ask_again_s"),
        "at": time.time(),
    }, _held(db, printers) != held


def answer_question(question_id: str, *, same: bool, db: Any = None, registry: Any = None,
                    timeout: float | None = None) -> dict[str, Any]:
    """Answer one of the account's identity questions: the printer it asks
    about IS (*same*) or is NOT the one marked elsewhere.  A yes links the
    two records on the account; a no is remembered so the pair is never
    asked again.  Then the account's marks are brought down, so a yes shows
    at once in the printer's condition here."""
    from kiln.auth_session import resolve_api_bearer
    from kiln.history_courier import _request

    qid = str(question_id or "").strip()
    if not _QUESTION_ID.match(qid):
        return {"status": "error", "success": False, "code": "QUESTION_UNKNOWN",
                "error": "That is not one of the questions your account asked; `set_machine_repair` lists them."}
    if not _enabled():
        return {"status": "error", "success": False, "code": "REPAIR_COURIER_OFF", "why": "switched_off",
                "error": "Syncing a printer's repair record with your account is switched off here "
                         f"({SWITCH_ENV}=0, a test or sandbox run, or Kiln's own servers); nothing was sent."}
    if not resolve_api_bearer().token:
        return {"status": "error", "success": False, "code": "KILN_ACCOUNT_NOT_PAIRED", "why": "signed_out",
                "error": "Answering needs this computer signed in to your Kiln account."}
    answer = _request(TOOL, "POST", ANSWER_PATH, {"question_id": qid, "answer": "same" if same else "different"},
                      timeout=timeout or _WAIT_S)
    if answer.get("success") is False or answer.get("status") == "error":
        return answer
    after = sync(db=db, registry=registry, timeout=timeout)
    return {"status": "success", "success": True, "question_id": qid, "answer": "same" if same else "different",
            "linked": bool(answer.get("linked")), "account": after}


__all__ = [
    "ANSWER_PATH",
    "MAX_ROWS",
    "SYNC_PATH",
    "TOOL",
    "account_mark",
    "announcements",
    "answer_question",
    "open_questions",
    "push_soon",
    "sync",
]
