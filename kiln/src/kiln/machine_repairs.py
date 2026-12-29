"""A printer's condition, as the person says it: needs repair, or repaired.

Kiln judges a machine by its own prints.  A person who fixes a printer
tells Kiln here, and from that moment the machine is judged by what it does
next, not by what it did before: nothing is deleted, the old prints stay in
the record, they just stop counting against the machine.  A person taking
a printer out of service says so here too: from then on Kiln starts nothing
on it that a person did not ask for in that moment (a queued job, a standing
window, always allow), and routing does not choose it, until they say it is
repaired.

Two states, one record, keyed by the machine's own identity (the same
fingerprint its print rows carry, :func:`kiln.registry.stable_machine_fingerprint`)::

    ok --[needed]--> needs_repair --[done]--> ok (older prints stop counting)

Every door -- the ``set_machine_repair`` tool, ``kiln machine repair``, the
routing candidates, the start-print warning and refusal -- reads and writes through the
two functions here, :func:`mark` and :func:`condition`.  Kiln never sets a
state itself: the record is the person's own claim (``user_reported``),
about their own printer, and the worst it can do is mislead their own
routing.

A ``done`` may be backdated up to :data:`BACKDATE_LIMIT_S` (the person fixed
it last week and forgot); nothing may be dated in the future.  ``clear``
retracts the latest mark still standing, as a row of its own.

When the person is signed in, a mark made here follows the printer to their
account and to every other computer of theirs
(:mod:`kiln.machine_repair_courier`), and marks made elsewhere -- another
computer, the web -- come down into this record.  The account tells two
computers' records of one machine apart by a shared code
(:func:`shared_code`, from a printer's own secret or its own board's id), by
a controller code (:func:`controller_code`) or by asking the person once; a question is answered with
:func:`answer_identity`.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
from datetime import datetime, timezone
from typing import Any

from kiln.served_answer import read_refusal

logger = logging.getLogger(__name__)

#: What a person may say about a printer.
STATUSES = ("needed", "done", "clear")
#: What was repaired.  A label for the person; Kiln never reasons from it.
KINDS = ("nozzle", "hotend", "extruder", "bed", "belts", "other")
#: A marked printer, said so that it is true whether the person called it out
#: of use or in need of repair: the mark is one mark and keeps neither word.
MARKED = "out of use or needing repair"
#: The parts a recorded nozzle swap repairs.  A standing "needs repair" about
#: one of these, or naming no part, is closed by the swap; one about any
#: other part stands until the person says it is repaired.
SWAP_CLOSES = ("", "nozzle", "hotend")
#: How far back a repair may be dated.
BACKDATE_LIMIT_S = 30 * 86400
#: The longest note kept.
NOTE_MAX = 500

#: Refusal codes, so a door can branch and a person can read.
CODE_BAD_STATUS = "REPAIR_STATUS_UNKNOWN"
CODE_BAD_KIND = "REPAIR_KIND_UNKNOWN"
CODE_KIND_REQUIRED = "REPAIR_KIND_REQUIRED"
CODE_BAD_WHEN = "REPAIR_TIME_INVALID"
CODE_BAD_NOTE = "REPAIR_NOTE_INVALID"
CODE_NO_IDENTITY = "PRINTER_IDENTITY_UNKNOWN"
CODE_NOTHING_TO_CLEAR = "REPAIR_NOTHING_TO_CLEAR"
CODE_LOCAL_ONLY = "LOCAL_ONLY"
CODE_NOT_FOUND = "NOT_FOUND"


class RepairRefused(ValueError):
    """A mark Kiln will not write, with the sentence that says why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat(timespec="seconds")


def day_word(ts: float | None) -> str:
    """``Oct 20`` for a sentence; the year too when it is not this year."""
    if ts is None:
        return "an unknown date"
    when = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    if when.year != datetime.now(tz=timezone.utc).year:
        return f"{when.strftime('%b')} {when.day}, {when.year}"
    return f"{when.strftime('%b')} {when.day}"


def _parse_when(when: Any, status: str, now: float) -> float:
    """The moment a mark is for: now by default; a ``done`` may be dated
    back to :data:`BACKDATE_LIMIT_S` ago; nothing is dated ahead."""
    if when is None or (isinstance(when, str) and not when.strip()):
        return now
    if isinstance(when, bool) or not isinstance(when, (int, float, str)):
        raise RepairRefused(CODE_BAD_WHEN, "when must be a date and time (ISO 8601, like 2026-10-20T14:00), or left out for now.")
    if isinstance(when, (int, float)):
        ts = float(when)
    else:
        text = when.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            try:
                ts = float(text)
            except ValueError:
                raise RepairRefused(
                    CODE_BAD_WHEN, f"when={when!r} is not a date Kiln can read; write it as ISO 8601, like 2026-10-20T14:00.",
                ) from None
        else:
            if parsed.tzinfo is None:
                parsed = parsed.astimezone()  # the person's own clock
            ts = parsed.timestamp()
    if ts > now + 60:
        raise RepairRefused(CODE_BAD_WHEN, "when is in the future; a repair is recorded when it has happened, not before.")
    if status == "done" and ts < now - BACKDATE_LIMIT_S:
        raise RepairRefused(
            CODE_BAD_WHEN,
            f"when is more than {BACKDATE_LIMIT_S // 86400} days ago; a repair can be dated at most that far back. "
            "Prints it has run since then already stand for the repaired machine.",
        )
    if status != "done" and ts < now - BACKDATE_LIMIT_S:
        raise RepairRefused(CODE_BAD_WHEN, f"when is more than {BACKDATE_LIMIT_S // 86400} days ago; mark it as of today.")
    return ts


def _resolve(adapter_or_name: Any) -> tuple[Any, str]:
    """``(adapter, name)`` for a registered printer, by adapter or by name."""
    if isinstance(adapter_or_name, str):
        name = adapter_or_name.strip()
        if not name:
            raise RepairRefused(CODE_NOT_FOUND, "machine_name is required.")
        import kiln.server as _srv

        try:
            adapter = _srv._get_registry().get(name)
        except Exception:  # noqa: BLE001 -- the registry's own error names the name; this says it plainly
            raise RepairRefused(CODE_NOT_FOUND, f"No printer named {name!r} is set up here.") from None
        return adapter, name
    adapter = adapter_or_name
    name = getattr(adapter, "_kiln_registered_name", None) or getattr(adapter, "name", None) or "this printer"
    return adapter, str(name)


def _fingerprint(adapter: Any, name: str) -> str:
    from kiln.registry import stable_machine_fingerprint

    fp = stable_machine_fingerprint(adapter)
    if not fp:
        raise RepairRefused(
            CODE_NO_IDENTITY,
            f"Kiln cannot tell {name} apart from another machine (it has no serial number or address on "
            "record), so it cannot keep a repair record for it. Set the printer up with its address or "
            "serial and try again.",
        )
    return fp


def _db(db: Any):
    if db is not None:
        return db
    from kiln.persistence import get_db

    return get_db()


def mark(
    adapter_or_name: Any,
    status: str,
    *,
    kind: str | None = None,
    note: str | None = None,
    when: Any = None,
    db: Any = None,
) -> dict[str, Any]:
    """Write one mark on a printer's repair record and say what it changed.

    *status* is ``needed`` (the printer leaves routing until repaired; a
    start on it is still allowed, with a warning), ``done`` (the repair
    happened at *when*; prints before it stop counting against the
    machine; *kind* required) or ``clear`` (retract the latest mark still
    standing).  Refuses, by name, a status or kind outside the lists, a
    ``done`` with no kind, a time in the future or too far back, a machine
    with no stable identity, a ``clear`` with nothing standing, and the
    hosted server, where this record is not kept.

    Returns ``{"recorded": True, "printer", "status", "kind", "marked_at",
    "condition", "next"}`` plus ``reset`` (``prints_before``,
    ``versions_affected``) for a ``done`` and ``cleared`` for a ``clear``.
    """
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        raise RepairRefused(
            CODE_LOCAL_ONLY,
            "A printer's repair record is kept on the computer your printer is connected to, so this runs "
            "there, not on Kiln's servers (https://kiln3d.com/install). On the web, the fleet view's buttons "
            "mark a printer on your account, and a signed-in computer picks the mark up.",
        )
    status_word = str(status or "").strip().lower()
    if status_word not in STATUSES:
        raise RepairRefused(CODE_BAD_STATUS, f"status must be one of {', '.join(STATUSES)}; got {status!r}.")
    kind_word = str(kind).strip().lower() if kind is not None else None
    if kind_word == "":
        kind_word = None
    if kind_word is not None and kind_word not in KINDS:
        raise RepairRefused(CODE_BAD_KIND, f"kind must be one of {', '.join(KINDS)}; got {kind!r}.")
    if status_word == "done" and kind_word is None:
        raise RepairRefused(CODE_KIND_REQUIRED, f"A repair says what was done: kind is one of {', '.join(KINDS)}.")
    if note is not None and not isinstance(note, str):
        raise RepairRefused(CODE_BAD_NOTE, "note must be text.")
    note_text = (note or "").strip()[:NOTE_MAX] or None

    adapter, name = _resolve(adapter_or_name)
    fingerprint = _fingerprint(adapter, name)
    store = _db(db)
    import time as _time

    before = store.machine_condition(fingerprint)
    # The latest mark is the printer's state, and one made elsewhere carries
    # another clock's time: what is said now is never dated before it.
    now = max([_time.time(), *(m["marked_at"] + 0.001 for m in before["marks"])])
    # The same for when it is written, which is what a "works again" is read by.
    written = max([_time.time(), *((m.get("created_at") or 0.0) + 0.001 for m in before["marks"])])
    out: dict[str, Any] = {"recorded": True, "printer": name, "status": status_word}

    if status_word == "clear":
        standing = store.standing_repair_marks(before["marks"])
        if not standing:
            raise RepairRefused(CODE_NOTHING_TO_CLEAR, f"{name} has no repair mark to clear.")
        last = standing[-1]
        store.add_machine_repair(fingerprint, name, "clear", marked_at=now, written_at=written)
        out["cleared"] = {"status": last["status"], "kind": last["kind"], "marked_at": _iso(last["marked_at"])}
        out["marked_at"] = _iso(now)
    else:
        ts = _parse_when(when, status_word, now)
        store.add_machine_repair(
            fingerprint, name, status_word, kind=kind_word, note=note_text, marked_at=ts, written_at=written,
        )
        out["kind"] = kind_word
        out["marked_at"] = _iso(ts)
        if status_word == "done":
            out["reset"] = store.prints_before_repair(fingerprint, ts)

    after = store.machine_condition(fingerprint)
    out["condition"] = condition_summary(after)
    out["next"] = _next_sentence(name, status_word, out)
    try:
        from kiln.machine_repair_courier import push_soon

        push_soon()
    except Exception:  # noqa: BLE001 -- the record is written; the account is told when it can be
        logger.debug("printer repair courier not started", exc_info=True)
    return out


#: The shared-code recipe's version word, part of its salt.
SHARED_CODE_SALT = "kiln-printer-code-v1"
#: PBKDF2 rounds for the shared code: slow enough that a code never helps
#: anyone guess an access code, cached so each printer pays it once.
SHARED_CODE_ROUNDS = 200_000
_shared_codes: dict[str, str] = {}
_shared_lock = threading.Lock()


def shared_code(adapter: Any, *, account_id: str | None = None) -> str | None:
    """One code for one physical printer, the same on every computer of the
    signed-in person's that holds the printer's own secret, and nothing the
    account could turn back into a serial or an access code.

    Today that is a printer set up with a serial and a LAN access code (a
    Bambu printer): ``"pc:"`` and 24 hex digits of
    ``HMAC(PBKDF2-SHA256(access_code, salt), "machine")`` where the salt
    is ``kiln-printer-code-v1|<account id>|<serial>``.  The account id is in
    the salt so two accounts that share a printer never produce the same
    code; the access code is the password, so a changed code is a new
    printer to the account (the person is then asked once, and links the
    two).

    A printer with no such secret gets its code from the id its own board
    reports, when one is saved for it (:data:`PRINTER_ID_SOURCES`): ``"pc:"``
    and 24 hex digits of a slow, memory-hard one-way function of that id,
    salted with the account id and the id's source.  ``None`` for a printer
    with neither, for an id too plain to name one machine, or when nobody is
    signed in -- never a code made from an address or a name.
    """
    serial = getattr(adapter, "serial", None) or getattr(adapter, "_serial", None) or ""
    serial = serial.strip().lower() if isinstance(serial, str) else ""
    access = str(getattr(adapter, "access_code", None) or getattr(adapter, "_access_code", None) or "").strip()
    if not serial or not access:
        return _hardware_code(adapter, PRINTER_ID_SOURCES, "pc:", account_id)
    if account_id is None:
        from kiln.auth_session import signed_in_account_id

        account_id = signed_in_account_id()
    account = str(account_id or "").strip()
    if not account:
        return None
    cache_key = hashlib.sha256(f"{account}|{serial}|{access}".encode()).hexdigest()
    with _shared_lock:
        cached = _shared_codes.get(cache_key)
    if cached:
        return cached
    salt = f"{SHARED_CODE_SALT}|{account}|{serial}".encode()
    key = hashlib.pbkdf2_hmac("sha256", access.encode("utf-8"), salt, SHARED_CODE_ROUNDS)
    code = "pc:" + hmac.new(key, b"machine", hashlib.sha256).hexdigest()[:24]
    with _shared_lock:
        _shared_codes[cache_key] = code
    return code


#: Where a saved id names the PRINTER's own board: the same from every
#: computer, and another printer never reports it.
PRINTER_ID_SOURCES: tuple[str, ...] = (
    "mainboard_id",
    "prusalink_info.serial",
    "rrf_object_model.boards[0].uniqueId",
)
#: Where a saved id names the CONTROLLER a printer is run from: a computer
#: that can run more than one printer.  Two different controllers are two
#: printers; one controller says nothing about how many.
CONTROLLER_ID_SOURCES: tuple[str, ...] = ("moonraker_system_info.cpu_info.serial_number",)

#: How each printer type is told apart on the account: ``printer`` (a shared
#: code from the printer's own id), ``controller`` (a controller code) or
#: ``none``, each with the id's source or the reason there is none.
IDENTITY_BY_TYPE: dict[str, tuple[str, str]] = {
    "bambu": ("printer", "serial"),
    "elegoo": ("printer", "mainboard_id"),
    "prusalink": ("printer", "prusalink_info.serial"),
    "duet": ("printer", "rrf_object_model.boards[0].uniqueId"),
    "moonraker": ("controller", "moonraker_system_info.cpu_info.serial_number"),
    "creality": ("controller", "moonraker_system_info.cpu_info.serial_number"),
    "octoprint": ("none", "OctoPrint reports no id of the printer or of its host; it is known by its address only"),
    "usb": ("none", "a printer on a cable is known by the port it is plugged into on one computer"),
}

#: The cost of one hardware code: 64 MB and a tenth of a second.
_HARDWARE_CODE_N = 2 ** 16
_HARDWARE_CODE_MAXMEM = 128 * 1024 * 1024
#: Words a board reports when it has no id of its own.
_PLACEHOLDER_IDS = ("unknown", "default", "tobefilled", "notspecified", "notavailable", "0123456789", "123456789")


def usable_hardware_id(value: Any) -> str | None:
    """*value* as a hardware id fit to name one machine, upper-cased, or
    ``None``: too short, one character repeated, or a placeholder word."""
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value).strip().upper()
    plain = "".join(ch for ch in text.lower() if ch.isalnum())
    if len(plain) < 8 or len(set(plain)) < 4:
        return None
    if any(word in plain for word in _PLACEHOLDER_IDS):
        return None
    return text


#: The fewest characters a board serial keeps, its leading zeros aside, and
#: still names one machine.
_SHORTEST_BOARD_SERIAL = 6
#: Serials that only count up, which a board writes when it has none.
_COUNTED_UP = frozenset("123456789abcdef"[:n] for n in range(6, 16)) | frozenset({"1234567890", "0123456789abcdef"})


def names_one_machine(value: Any) -> bool:
    """Whether an id a board reports names one machine.  A serial number
    handed over without its leading zeros is judged with them."""
    text = str(value or "").strip()
    if not text or not set(text.lower()) <= set("0123456789abcdef"):
        return usable_hardware_id(text) is not None
    kept = text.lower().lstrip("0")
    if len(kept) < _SHORTEST_BOARD_SERIAL or len(set(kept)) < 4 or kept in _COUNTED_UP:
        return False
    return usable_hardware_id(text.zfill(8)) is not None


def saved_hardware_id(adapter: Any) -> tuple[str, str] | None:
    """``(source, id)`` saved in this computer's config for the printer at
    *adapter*'s address, or ``None``.  Read from the saved entries of the
    adapter's own type at the same address; two entries there that disagree
    answer ``None``.  Never raises."""
    try:
        from kiln.cli.config import _normalize_printer_type, _read_config_file, get_config_path
        from kiln.registry import _normalize_host

        family = str(getattr(adapter, "name", "") or "").strip().lower()
        host = _normalize_host(getattr(adapter, "host", None) or getattr(adapter, "_host", None) or "")
        if not family or not host:
            return None
        printers = _read_config_file(get_config_path()).get("printers")
        found: set[tuple[str, str]] = set()
        for entry in (printers or {}).values() if isinstance(printers, dict) else ():
            if not isinstance(entry, dict):
                continue
            if _normalize_printer_type(str(entry.get("type") or "").strip().lower()) != family:
                continue
            if _normalize_host(str(entry.get("host") or "")) != host:
                continue
            if family == "elegoo":
                source, raw = "mainboard_id", entry.get("mainboard_id")
            else:
                source, raw = str(entry.get("machine_id_source") or ""), entry.get("machine_id")
            value = usable_hardware_id(raw)
            if source and value:
                found.add((source, value))
        return next(iter(found)) if len(found) == 1 else None
    except Exception:  # noqa: BLE001 -- an id that cannot be read is no id
        logger.debug("saved hardware id not read", exc_info=True)
        return None


def _hardware_code(adapter: Any, sources: tuple[str, ...], prefix: str, account_id: str | None) -> str | None:
    saved = saved_hardware_id(adapter)
    if saved is None or saved[0] not in sources:
        return None
    source, value = saved
    if account_id is None:
        from kiln.auth_session import signed_in_account_id

        account_id = signed_in_account_id()
    account = str(account_id or "").strip()
    if not account:
        return None
    cache_key = hashlib.sha256(f"{prefix}|{account}|{source}|{value}".encode()).hexdigest()
    with _shared_lock:
        cached = _shared_codes.get(cache_key)
    if cached:
        return cached
    salt = f"{SHARED_CODE_SALT}|{account}|{source}".encode()
    try:
        key = hashlib.scrypt(value.encode("utf-8"), salt=salt, n=_HARDWARE_CODE_N, r=8, p=1,
                             maxmem=_HARDWARE_CODE_MAXMEM, dklen=32)
    except Exception:  # noqa: BLE001 -- no slow function here, no code
        logger.debug("hardware code not made", exc_info=True)
        return None
    code = prefix + hmac.new(key, b"machine", hashlib.sha256).hexdigest()[:24]
    with _shared_lock:
        _shared_codes[cache_key] = code
    return code


def controller_code(adapter: Any, *, account_id: str | None = None) -> str | None:
    """One code for the controller a printer is run from, the same on every
    computer of the signed-in person's: ``"cc:"`` and 24 hex digits, made as
    :func:`shared_code` makes a code from a board's id, from the saved id of
    a source in :data:`CONTROLLER_ID_SOURCES`.  Two printers with different
    controller codes are two printers; the same code says nothing.  ``None``
    for a printer with no such id saved, or when nobody is signed in."""
    return _hardware_code(adapter, CONTROLLER_ID_SOURCES, "cc:", account_id)


def answer_identity(adapter_or_name: Any, question_id: str, *, same: bool, db: Any = None) -> dict[str, Any]:
    """Answer the account's question whether a printer here is the one
    marked from another computer: *same* links the two records on the
    account (the mark made there now stands here too), a no is remembered
    so the pair is never asked again.  Refuses the hosted server like
    :func:`mark`, and a printer Kiln cannot tell apart."""
    from kiln.machine_repair_courier import answer_question
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        raise RepairRefused(
            CODE_LOCAL_ONLY,
            "Which computer's printer this is can only be answered from that computer, or on the web "
            "(https://kiln3d.com/install).",
        )
    adapter, name = _resolve(adapter_or_name)
    _fingerprint(adapter, name)
    answer = answer_question(question_id, same=same, db=db)
    if answer.get("success") is False or answer.get("status") == "error":
        raise RepairRefused(str(answer.get("code") or "ACCOUNT_NOT_ANSWERED"), read_refusal(answer).words())
    out = {"recorded": True, "printer": name, "question_id": answer.get("question_id"),
           "answer": answer.get("answer"), "linked": answer.get("linked"), "account": answer.get("account")}
    out["condition"] = condition(adapter, db=db)
    out["next"] = (
        f"{name} and the printer marked from the other computer are one record now; its marks stand here too."
        if same else f"{name} keeps its own record; you will not be asked about that pair again."
    )
    return out


def _next_sentence(name: str, status: str, out: dict[str, Any]) -> str:
    if status == "needed":
        return (
            f"{name} is out of service until you say it is back to normal: Kiln starts no queued job, standing-window "
            "or always-allow print on it, and routing skips it. A print you start on it yourself still runs, "
            "with a warning."
        )
    if status == "done":
        reset = out.get("reset") or {}
        n = int(reset.get("prints_before") or 0)
        set_aside = (f"{n} earlier print{'s' if n != 1 else ''} no longer count{'' if n != 1 else 's'} against it; ") if n else ""
        return f"{set_aside}its next prints decide its standing."
    state = out["condition"]["state"]
    if state == "needs_repair":
        return f"{name} is marked as {MARKED} again, as it was before the cleared mark."
    return f"{name} is judged by its whole record again."


def condition(adapter_or_name: Any, *, db: Any = None) -> dict[str, Any]:
    """A printer's condition for a reader: ``{"state": "ok" | "needs_repair"
    | "repaired", "since", "repaired_at", "kind"}`` with ISO times, or
    ``None`` fields when nothing is on record.  Never raises: a machine with
    no stable identity, or a store that cannot be read, reads as ``ok`` with
    ``known: False``, so a blank never becomes a verdict."""
    try:
        adapter, name = _resolve(adapter_or_name)
        from kiln.registry import stable_machine_fingerprint

        fp = stable_machine_fingerprint(adapter)
        if not fp:
            return {"state": "ok", "since": None, "repaired_at": None, "kind": None, "known": False}
        return condition_summary(_db(db).machine_condition(fp))
    except Exception:  # noqa: BLE001 -- a condition that cannot be read is unknown, never a mark
        logger.debug("printer condition not read", exc_info=True)
        return {"state": "ok", "since": None, "repaired_at": None, "kind": None, "known": False}


def condition_summary(raw: dict[str, Any]) -> dict[str, Any]:
    """The store's condition with its times as ISO strings and no marks."""
    return {
        "state": raw["state"],
        "since": _iso(raw.get("since")),
        "repaired_at": _iso(raw.get("repaired_at")),
        "kind": raw.get("kind"),
        "known": True,
    }


def routing_block(summary: dict[str, Any]) -> dict[str, Any] | None:
    """The ``repair`` block a routing candidate carries, from
    :func:`condition_summary`: ``{"status": "needed", "since"}`` for a machine
    out of service, ``{"status": "done", "at", "kind"}`` for a repaired one,
    ``None`` for a machine with nothing on record.  Carries no name and no
    note: the note may say where a machine stands or what it is called."""
    if summary.get("state") == "needs_repair":
        return {"status": "needed", "since": summary.get("since")}
    if summary.get("state") == "repaired" and summary.get("repaired_at"):
        return {"status": "done", "at": summary["repaired_at"], "kind": summary.get("kind") or "other"}
    return None


def attach_repairs(statuses: list[dict[str, Any]], *, db: Any = None) -> list[str]:
    """Put each printer's ``repair`` block (:func:`routing_block`) on its row
    of a fleet listing, by the row's ``name``, and return the names marked
    needs repair, in listing order.  The one reader every fleet listing
    uses (``fleet_status``, flat and grouped by site), so a printer out of
    service is never idle in one view and out of service in another."""
    needs_repair: list[str] = []
    for row in statuses:
        name = row.get("name") or ""
        if not name:
            continue
        block = routing_block(condition(name, db=db))
        if block:
            row["repair"] = block
            if block["status"] == "needed":
                needs_repair.append(name)
    return needs_repair


#: The code a start nobody asked for in that moment is refused with on a
#: printer marked needs repair.
NEEDS_REPAIR_CODE = "MACHINE_NEEDS_REPAIR"


def unattended_refusal(
    adapter: Any, file_name: str, a_person_asked: bool, *, db: Any = None,
) -> dict[str, str] | None:
    """The refusal for a start on a printer marked needs repair that no
    person asked for in the call making it (*a_person_asked* is false: a
    queued job, a standing window, always allow, a resume, a yes stored
    earlier); ``None`` for a printer in good standing or a person's own yes,
    which starts with :func:`start_warning`'s sentence.  Never raises: a
    record that cannot be read allows."""
    if a_person_asked:
        return None
    try:
        summary = condition(adapter, db=db)
    except Exception:  # noqa: BLE001 -- a record that cannot be read refuses nothing
        return None
    if summary.get("state") != "needs_repair":
        return None
    name = getattr(adapter, "_kiln_registered_name", None) or getattr(adapter, "name", None) or "This printer"
    since = summary.get("since")
    try:
        since_ts = datetime.fromisoformat(since).timestamp() if since else None
    except ValueError:
        since_ts = None
    from kiln.quoted_text import fence

    base = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
    shown = fence(base) if base else "this print"
    return {
        "reason": (
            f"{name} is marked as {MARKED} since {day_word(since_ts)}, so Kiln did not start {shown} on it "
            "without you. Once it is back to normal, say so and it can print again."
        ),
        "code": NEEDS_REPAIR_CODE,
        "record": back_to_normal(name),
    }


def back_to_normal(name: str) -> dict[str, str]:
    """What an assistant calls once the person says a marked printer is back
    to normal: beside the sentence, never in it."""
    return {"tool": "set_machine_repair", "machine_name": name, "status": "done"}


def queue_refusal(printer_name: str | None, *, db: Any = None) -> dict[str, Any] | None:
    """The refusal for queuing a print for *printer_name* while the person
    has it marked needs repair; ``None`` for a job for any printer, a printer
    in good standing, or a record that cannot be read."""
    name = str(printer_name or "").strip()
    if not name:
        return None
    try:
        summary = condition(name, db=db)
    except Exception:  # noqa: BLE001 -- a record that cannot be read refuses nothing
        return None
    if summary.get("state") != "needs_repair":
        return None
    return {
        "reason": (
            f"{name} is marked as {MARKED}, so Kiln won't queue a print for it. Queue it for another "
            f"printer or for any printer, or say so once {name} is back to normal."
        ),
        "code": NEEDS_REPAIR_CODE,
        "record": back_to_normal(name),
    }


def start_warning(adapter: Any, *, db: Any = None) -> str | None:
    """One sentence for a person's own start on a printer marked needs
    repair; ``None`` otherwise.  A warning, never a refusal: the person
    asked for this print, on this printer, in that moment.  A start nobody
    asked for is refused instead (:func:`unattended_refusal`)."""
    summary = condition(adapter, db=db)
    if summary.get("state") != "needs_repair":
        return None
    name = getattr(adapter, "_kiln_registered_name", None) or getattr(adapter, "name", None) or "This printer"
    since = summary.get("since")
    try:
        since_ts = datetime.fromisoformat(since).timestamp() if since else None
    except ValueError:
        since_ts = None
    return (
        f"{name} is marked as {MARKED} since {day_word(since_ts)}; it was started as asked, and Kiln will "
        "judge it by how this print goes. Once it is back to normal, say so."
    )


def mark_nozzle_swap(printer_id: Any, install_date: Any = None, *, db: Any = None) -> dict[str, Any] | None:
    """A nozzle swap Kiln recorded is a repair of that printer: ``done`` /
    ``nozzle``, never ``needed``, and no second question.  A printer
    standing marked needs repair for another part (:data:`SWAP_CLOSES`)
    keeps that mark, and the reply says so.  The one helper
    every door that records a swap calls, on the computer the printer is
    connected to.

    Marks a printer only when *printer_id* names exactly one set up here
    (:func:`kiln.printer_identity.resolve_machine` never guesses between two
    of a model).  A swap dated today is marked now; one dated earlier keeps
    its date, and :func:`mark` refuses one more than
    :data:`BACKDATE_LIMIT_S` back.  Returns the reply's ``machine_repair``
    block, or ``None`` with nothing written: on Kiln's servers, for an id
    that names no single printer here, and for a mark the engine refuses.
    Never raises: the swap is recorded either way.
    """
    try:
        from kiln.printer_identity import resolve_machine

        found = resolve_machine(str(printer_id or ""))
        if found is None:
            return None
        _adapter, name, _how = found
        standing = condition(name, db=db)
        if standing.get("state") == "needs_repair" and (standing.get("kind") or "") not in SWAP_CLOSES:
            return {
                "marked": False,
                "printer": name,
                "status": "needs_repair",
                "kind": standing.get("kind"),
                "next": (
                    f"{name} stays marked as {MARKED}: a nozzle swap does not close that. "
                    "Say when it is back to normal."
                ),
            }
        day = str(install_date or "").strip()
        when = day if day and day[:10] != datetime.now().date().isoformat() else None
        out = mark(name, "done", kind="nozzle", when=when, db=db)
    except RepairRefused:
        return None
    except Exception:  # noqa: BLE001 -- the swap is recorded; the repair mark is a courtesy
        logger.debug("nozzle swap not marked as a repair", exc_info=True)
        return None
    return {
        "marked": True,
        "printer": name,
        "status": "done",
        "kind": "nozzle",
        "marked_at": out.get("marked_at"),
        "next": f"Marked {name} repaired (nozzle): {out.get('next')}",
    }


def after_served_swap(answer: Any, call: dict[str, Any]) -> Any:
    """A swap Kiln's servers recorded, with the printer it names marked
    repaired (nozzle) on this computer.

    The servers hold the account's nozzle record but no printer, so their
    answer says the printer was not marked (``machine_repair.marked`` is
    false).  When the swap succeeded, this computer marks the printer
    *call* names through :func:`mark_nozzle_swap`; a printer not set up here
    is said, in place of the servers' sentence.  Any other answer is
    returned as it came.
    """
    if not isinstance(answer, dict) or answer.get("success") is not True:
        return answer
    if (answer.get("machine_repair") or {}).get("marked") is True:
        return answer
    printer_id = str(call.get("printer_id") or "").strip()
    repaired = mark_nozzle_swap(printer_id, call.get("install_date"))
    if repaired is None:
        repaired = {
            "marked": False,
            "next": (
                f"No single printer named {printer_id!r} is set up on this computer, so the swap did not mark "
                "one repaired. Mark it with set_machine_repair (status done, kind nozzle) on the computer "
                "it is connected to."
            ),
        }
    return {**answer, "machine_repair": repaired}


__all__ = [
    "BACKDATE_LIMIT_S",
    "KINDS",
    "STATUSES",
    "RepairRefused",
    "after_served_swap",
    "answer_identity",
    "condition",
    "condition_summary",
    "controller_code",
    "day_word",
    "mark",
    "mark_nozzle_swap",
    "routing_block",
    "saved_hardware_id",
    "shared_code",
    "start_warning",
    "unattended_refusal",
    "queue_refusal",
    "NEEDS_REPAIR_CODE",
]
