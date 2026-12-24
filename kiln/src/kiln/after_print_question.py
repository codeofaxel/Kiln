"""The question a finished print can owe the person, carried from Kiln's servers.

A print of a kept design that came out can owe the person a question once
they have the part in hand.  Kiln's servers decide whether one is owed and
word it.  It is asked for when the print STARTS (:func:`ask_at_start`), so
it is on the print's own row by the time the print finishes, and given the
moment it comes out, in the slot every door that reports an ending uses
(:mod:`kiln.ending_question`).  A start that could not ask (offline then)
is covered by the answer to the print record this computer sends to the
person's account afterwards (:mod:`kiln.outcome_courier`).

Contract
--------
* :func:`ask_at_start` asks Kiln's servers, on a background thread, what a
  print of the version being started will owe; it sends the version id and
  the plastic word, and nothing else.  A print that has not come out never
  shows what was asked for it.
* :func:`keep` takes the block out of an answer and keeps it on the
  row it names, after :func:`checked` has read it as data: its sentences and
  the calls its answers name, bounded in size and in number, and nothing
  else.  A block that is not as Kiln's servers write it keeps nothing.
* :func:`for_the_ending` gives the block waiting on a printer's newest print
  to the slot and records that it was given; :func:`listed` gives every
  waiting block on a printer to its insights, the same way.  A block is
  given once: this computer cannot tell when the person has answered.
* The block is shown with the print's job id, the printer's name and the
  plastic beside it, so the call an answer names can be filled in.  Nothing
  here words a question, picks an answer or works anything out.

Nothing is asked without a signed-in account whose print history is kept in
it: the block rides a push, and a push is not made otherwise.  A miss
(offline, signed out, no answer, refused) keeps nothing and says nothing;
the next print asks again.  Never raises.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

#: The key a push's answer carries the block under, and the key a push says
#: it can show one with.
ANSWER_KEY = "ask"
REQUEST_KEY = "asks"

#: The largest block kept, in characters of its JSON.
MAX_CHARS = 24_000
#: The most separate questions one block holds, and the most answers each.
MAX_QUESTIONS = 16
MAX_ANSWERS = 8
_SENTENCE_MAX = 600
_CALL_MAX = 900
_SAY_MAX = 120
_WORD = re.compile(r"[a-z_]{1,40}")
_ID = re.compile(r"[A-Za-z0-9._:\-]{1,128}")
_CALL = re.compile(r"[a-z_]{3,64}\(")
#: The key a second block rides under inside the first.
THEN = "then"

#: Where a print's start asks what the print will owe.
OWED_PATH = "/api/cloud/outcomes/owed"
TOOL = "after_print_question"
SWITCH_ENV = "KILN_AFTER_PRINT_QUESTION"
TEST_OPT_IN_ENV = "KILN_AFTER_PRINT_QUESTION_IN_TESTS"
#: The longest the ask at a print's start waits on Kiln's servers (seconds).
_WAIT_S = 10.0
#: The endings a question is given at: the print came out.
_CAME_OUT = frozenset({"success", "completed"})


def _sentence(value: Any, limit: int = _SENTENCE_MAX) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text if 0 < len(text) <= limit else None


def _record(value: Any) -> dict[str, str] | None:
    """``{what the person says: the call that records it}``, or ``None``."""
    if not isinstance(value, dict) or not 0 < len(value) <= MAX_ANSWERS:
        return None
    out: dict[str, str] = {}
    for say, call in value.items():
        said = _sentence(say, _SAY_MAX)
        if said is None or not isinstance(call, str) or not 0 < len(call) <= _CALL_MAX or not _CALL.match(call):
            return None
        out[said] = call
    return out


def checked(block: Any, *, _inner: bool = False) -> dict[str, Any] | None:
    """*block* as this computer keeps it, or ``None`` when it is not as
    Kiln's servers write it.  Only what is named here is kept."""
    if not isinstance(block, dict):
        return None
    question = _sentence(block.get("question"))
    rule = _sentence(block.get("rule"))
    about = block.get("about")
    if question is None or rule is None or not isinstance(about, str) or not _WORD.fullmatch(about):
        return None
    out: dict[str, Any] = {"about": about, "question": question, "rule": rule}
    version = block.get("version_id")
    if isinstance(version, str) and _ID.fullmatch(version):
        out["version_id"] = version
    own = _record(block.get("record")) if block.get("record") is not None else None
    if block.get("record") is not None and own is None:
        return None
    if own:
        out["record"] = own
    joints = block.get("joints")
    if joints is not None:
        if not isinstance(joints, list) or not 0 < len(joints) <= MAX_QUESTIONS:
            return None
        kept = []
        for one in joints:
            if not isinstance(one, dict):
                return None
            name, asked, record = _sentence(one.get("joint"), _SAY_MAX), _sentence(one.get("question")), _record(one.get("record"))
            if name is None or asked is None or record is None:
                return None
            kept.append({"joint": name, "question": asked, "record": record})
        out["joints"] = kept
    if "record" not in out and "joints" not in out:
        return None
    if block.get(THEN) is not None and not _inner:
        then = checked(block[THEN], _inner=True)
        if then is not None:
            out[THEN] = then
    return out if len(json.dumps(out)) <= MAX_CHARS else None


def keep(answer: Any, *, db: Any) -> bool:
    """Keep the block a push's *answer* carries on the print row it names.
    ``True`` when one was kept.  Never raises."""
    try:
        ask = answer.get(ANSWER_KEY) if isinstance(answer, dict) else None
        if not isinstance(ask, dict):
            return False
        job = ask.get("job")
        block = checked(ask)
        if block is None or not isinstance(job, str) or not re.fullmatch(r"[0-9a-f]{32}", job):
            return False
        return bool(db.keep_after_print_ask(job, json.dumps(block, separators=(",", ":"))))
    except Exception:  # noqa: BLE001 -- a question is never worth failing the push that carried it
        logger.debug("after-print question not kept", exc_info=True)
        return False


def _enabled() -> bool:
    """Whether this process asks at a print's start: never on Kiln's shared
    servers, never with the switch at 0, and quiet under a test run or a
    sandbox unless asked."""
    import os

    if os.environ.get(SWITCH_ENV, "").strip() == "0":
        return False
    if not _local():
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


def ask_at_start(row_id: Any, version_id: Any, material: Any = None, *, db: Any = None) -> None:
    """Ask, a moment after a print of *version_id* starts, what it will owe
    once it comes out, on a background thread.  Returns at once; never
    raises and never holds the start."""
    try:
        if not row_id or not isinstance(version_id, str) or not version_id.strip() or not _enabled():
            return
        import threading

        threading.Thread(
            target=_ask_quietly, args=(row_id, version_id.strip(), material, db), daemon=True,
        ).start()
    except Exception:  # noqa: BLE001 -- a question is never worth failing the start
        logger.debug("after-print question not asked at the start", exc_info=True)


def _ask_quietly(row_id: Any, version_id: str, material: Any, db: Any) -> None:
    try:
        ask_now(row_id, version_id, material, db=db)
    except Exception:  # noqa: BLE001 -- the print record's answer asks again
        logger.debug("after-print question not asked at the start", exc_info=True)


def ask_now(row_id: Any, version_id: str, material: Any = None, *, db: Any = None,
            wait: float = _WAIT_S) -> dict[str, Any]:
    """Ask now what a print of *version_id* will owe, and keep the answer on
    the print's row (*row_id*).  Returns ``{"asked": bool, "why": ...}``.
    Nothing is sent from Kiln's shared servers, signed out, when the person
    keeps print history on this computer only, for a print that is not the
    signed-in account's own (:mod:`kiln.print_accounts`), or while its design
    may be locked to this computer."""
    if not _local():
        return {"asked": False, "why": "local_only"}
    from kiln.auth_session import account_code_of, resolve_api_bearer

    bearer = resolve_api_bearer()
    if not bearer.token:
        return {"asked": False, "why": "signed_out"}
    from kiln import print_keeping

    if print_keeping.account_choice() != print_keeping.ACCOUNT:
        return {"asked": False, "why": "kept_on_this_computer"}
    store = db
    if store is None:
        from kiln.persistence import get_db

        store = get_db()
    from kiln.outcome_courier import locked_here

    row = store.print_of_account(int(row_id), account_code_of(bearer.token))
    if row is None:
        return {"asked": False, "why": "not_this_accounts"}
    if locked_here(row) is not False:
        return {"asked": False, "why": "locked_to_this_computer"}
    sync_id = store.claim_account_sync_id(int(row_id))
    from kiln.history_courier import _request
    from kiln.outbound_guard import scrub

    body: dict[str, Any] = {"version_id": version_id}
    if isinstance(material, str) and material.strip():
        body["material"] = material.strip()[:40]
    answer = _request(TOOL, "POST", OWED_PATH, scrub(body), timeout=wait, bearer=bearer)
    if not isinstance(answer, dict) or answer.get("success") is False or answer.get("status") == "error":
        return {"asked": True, "why": "not_answered"}
    ask = answer.get(ANSWER_KEY)
    if not isinstance(ask, dict):
        return {"asked": True, "why": "nothing_owed"}
    kept = keep({ANSWER_KEY: {"job": sync_id, **ask}}, db=store)
    return {"asked": True, "why": "kept" if kept else "not_kept"}


def _shown(row: dict[str, Any]) -> dict[str, Any] | None:
    """The block kept on *row*, with the print's own facts beside it; only
    once the print came out."""
    raw = row.get("after_print_ask")
    if not isinstance(raw, str) or not raw or row.get("after_print_shown"):
        return None
    if str(row.get("outcome") or "") not in _CAME_OUT:
        return None
    try:
        block = checked(json.loads(raw))
    except ValueError:
        return None
    if block is None:
        return None
    for key, value in (("job_id", row.get("job_id")), ("printer_id", row.get("printer_name")),
                       ("material", row.get("material_type"))):
        if isinstance(value, str) and value.strip():
            block[key] = value.strip()
    return block


def _local() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return not is_hosted_multitenant()
    except Exception:  # noqa: BLE001 -- an unknown posture shows nothing
        return False


def for_the_ending(printer_name: str | None, *, db: Any = None) -> dict[str, Any] | None:
    """The question waiting on *printer_name*'s newest print, for the slot of
    the tool that reports its ending, or ``None``.  Given once: it is
    recorded as given here.  Reads only this computer's record, and only when
    this process has it open.  Never raises."""
    try:
        if not printer_name or not _local():
            return None
        store = db
        if store is None:
            from kiln.persistence import db_if_open

            store = db_if_open()
        if store is None:
            return None
        row = store.latest_outcome_row(printer_name)
        block = _shown(row) if isinstance(row, dict) else None
        if block is not None:
            store.mark_after_print_shown(row["id"])
        return block
    except Exception:  # noqa: BLE001 -- a question is never worth failing the tool that carries it
        logger.debug("after-print question not read", exc_info=True)
        return None


def listed(printer_name: str | None, *, db: Any = None, limit: int = 5) -> list[dict[str, Any]]:
    """Every question waiting on *printer_name*'s prints, newest first, for
    the printer's own insights: a print that ended while nobody was watching
    is asked about there.  Each is recorded as given.  Never raises."""
    try:
        if not printer_name or not _local():
            return []
        store = db
        if store is None:
            from kiln.persistence import get_db

            store = get_db()
        out = []
        for row in store.list_after_print_asks(printer_name, limit=limit):
            block = _shown(row)
            if block is not None:
                store.mark_after_print_shown(row["id"])
                out.append(block)
        return out
    except Exception:  # noqa: BLE001
        logger.debug("after-print questions not listed", exc_info=True)
        return []


__all__ = [
    "ANSWER_KEY", "MAX_CHARS", "OWED_PATH", "REQUEST_KEY", "THEN", "ask_at_start", "ask_now", "checked",
    "for_the_ending", "keep", "listed",
]
