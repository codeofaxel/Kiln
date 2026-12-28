"""The one clearance every print start carries, and the one place it is checked.

``_preview_gate_error`` in :mod:`kiln.server` is the gate the MCP doors
call.  A rule with a list of callers is only as complete as the list: a
start path that reaches ``adapter.start_print`` with no gate at all lets a
print start unseen.  Adding the missing callers closes the doors that
exist today.  This module is for the door added next year.

Two halves:

* **A clearance.**  When a gate passes — a token verified, a person's
  elicited yes, the CI bypass, a standing opt-in the operator armed, a
  queued job that was cleared at submit — it records WHAT was cleared: the
  file, the machine, the door the preview came through, the source of the
  yes.  A ContextVar, so it lives exactly as long as the call that earned
  it and is consumed by the start it covers.

* **A backstop.**  :meth:`PrinterAdapter.start_print` is the template
  method no entry point can bypass.  An adapter handed out by a printer
  registry or the CLI is marked as requiring sign-off, and the template
  refuses to start a file no clearance covers.  Adapters built bare (unit
  tests, embedding hosts that never registered) are untouched.

A person's yes and the preview it was given on start ONE print.  Both are
used at the moment a printer is told to start (:func:`begin_send`), never
earlier: a start refused before that leaves them good for the next start of
the same print (:mod:`kiln.kept_yes`), and a start whose fate nobody knows
keeps them used.

"Covers" is by name or by lineage: the gate sees the model the person
previewed, the printer sees the slice made from it, and the slice ledger
in :mod:`kiln.monitor_twin` is what joins the two.  A clearance for
``jar.stl`` starts ``jar.gcode`` sliced from it and nothing else.

A copy Kiln makes of a part during a call is part of that lineage too
(:func:`note_copy`).  A copy that only MOVES the part on the plate is the
same part, so a yes for the part covers it (:func:`approved_part`); a copy
that CHANGES it (repaired, rescaled) is a different part, which a yes for
the original never covers, and the refusal says so (:func:`changed_from`).
"""

from __future__ import annotations

import contextlib
import logging
import math
import os
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

from kiln.cli_command import kiln_command
from kiln.print_consent import (
    ONE_COPY,
    PERMISSION_WINDOW,
    SCOPE_FLEET,
    SOURCE_ALWAYS,
    SOURCE_CI_BYPASS,
    SOURCE_CODE,
    SOURCE_DERIVED,
    SOURCE_ELICITED,
    SOURCE_HOSTED_APPROVAL,
    SOURCE_HOSTED_DELEGATION,
    SOURCE_PREVIEW_TOKEN,
    SOURCE_STANDING_OPT_IN,
    SOURCE_TERMINAL,
    SOURCE_WINDOW,
    Copies,
    as_start_event_id,
    start_event_of_this_call,
)
from kiln.spool_pick import GIVEN_BEFORE

logger = logging.getLogger(__name__)

__all__ = [
    "SCOPE_FLEET",
    "SOURCE_CI_BYPASS",
    "SOURCE_ELICITED",
    "SOURCE_PREVIEW_TOKEN",
    "SOURCE_STANDING_OPT_IN",
    "SOURCE_QUEUED",
    "SOURCE_PRIOR_APPROVAL",
    "SOURCE_RESUME",
    "COPY_CONVERTED",
    "COPY_MOVED",
    "COPY_REPAIRED",
    "COPY_RESCALED",
    "Clearance",
    "Verdict",
    "approved_part",
    "changed_from",
    "note_copy",
    "grant",
    "grant_from_record",
    "record_for",
    "record_refusal",
    "current",
    "clear",
    "take",
    "require_signoff",
    "signoff_required",
    "token_rejected_message",
    "token_verdict",
    "adapter_verdict",
    "PERSON_NOW_SOURCES",
    "a_person_asked_now",
    "new_approval_id",
    "approval_spent",
    "begin_send",
]

#: A job cleared when it entered the queue; the scheduler dispatches on that.
SOURCE_QUEUED = "queued_job"
#: A start that leans on an earlier print's approval.  Nothing in it names
#: that print or who approved it, so no public door writes it.
SOURCE_PRIOR_APPROVAL = "prior_approval"
#: A resume file Kiln made continues a print that already had its yes
#: (granted only after :func:`verified_resume`).
SOURCE_RESUME = "resume"

#: The yeses a person gives for one print in the call that starts it.  Every
#: other source (a queued job, a standing window, always allow, a resume, a
#: plate derived from another yes, a delegation, the CI bypass) starts a
#: print nobody is asked about at that moment, and so does any yes a door
#: stored and granted again later (:func:`grant_from_record`).  A source not
#: named here counts as nobody asking (:func:`a_person_asked_now` says when
#: a derived plate is the asked-for print itself).
PERSON_NOW_SOURCES = frozenset({
    SOURCE_ELICITED,
    SOURCE_TERMINAL,
    SOURCE_CODE,
    SOURCE_HOSTED_APPROVAL,
    SOURCE_PREVIEW_TOKEN,
})

CODE_NOT_CONFIRMED = "PREVIEW_NOT_CONFIRMED"
CODE_TOKEN_INVALID = "PREVIEW_TOKEN_INVALID"
#: The yes behind a start has already started a print.
CODE_APPROVAL_USED = "APPROVAL_ALREADY_USED"

#: The attribute a registry or the CLI sets on an adapter it hands out.
_REQUIRED_ATTR = "_kiln_signoff_required"

_BYPASS_VALUES = ("1", "true", "yes")


def _norm(value: str | None) -> str:
    if not value:
        return ""
    text = str(value).strip().replace("\\", "/")
    return (text.rsplit("/", 1)[-1] or text).lower()


def _bypassed() -> bool:
    """Whether the audited switch that skips the preview is set for this
    process.  It is never set for a terminal command run by an app that asks
    the person before each thing Kiln does."""
    if os.environ.get("KILN_SKIP_PREVIEW_GATE", "").strip() not in _BYPASS_VALUES:
        return False
    from kiln.cli.asks_first import typed_by_an_app_that_asks_first

    return not typed_by_an_app_that_asks_first()


def claims_resume(file_name: str, kwargs: dict[str, Any] | None = None) -> bool:
    """Whether a start SAYS it continues a paused print: the caller's
    ``resume_from_paused`` flag, or a file named like a resume file (a
    ``_resume_`` mark, or a ``transformed_resume`` / ``original_resume``
    name, in any format).

    A claim only.  Both are things whoever starts the print chooses, so on
    their own they never skip a person's yes, the preview or the safety
    gate; see :func:`verified_resume`.
    """
    if kwargs and kwargs.get("resume_from_paused"):
        return True
    name = os.path.basename(str(file_name or "")).lower()
    return "_resume_" in name or name.startswith(("transformed_resume", "original_resume"))


#: How a printer is found by name for :func:`printer_reports_paused` when no
#: adapter is handed in.  The server that owns the printers sets it
#: (:func:`set_printer_lookup`); with none set, no printer can be read, and a
#: start is judged as the fresh print it might be.
_printer_lookup: Any = None


def set_printer_lookup(lookup: Any) -> None:
    """Name the function that finds a printer's adapter by name (``None``
    for the default printer); :func:`printer_reports_paused` asks it."""
    global _printer_lookup
    _printer_lookup = lookup


def printer_reports_paused(printer_name: str | None = None, *, adapter: Any = None) -> bool:
    """True only when the printer this start is aimed at says, right now,
    that it is connected and holding a paused job.

    *adapter* is asked when given; otherwise the printer is found by
    *printer_name* (``None`` is the default printer) through the lookup the
    server sets (:func:`set_printer_lookup`).  Anything that cannot be read
    (no lookup, no such printer, no answer, an error) is ``False``: the start
    is then judged as the fresh print it might be.
    """
    try:
        if adapter is None:
            if _printer_lookup is None:
                return False
            adapter = _printer_lookup(printer_name)
        from kiln.printers.base import PrinterStatus

        state = adapter.get_state()
        return bool(getattr(state, "connected", False)) and getattr(state, "state", None) is PrinterStatus.PAUSED
    except Exception:  # noqa: BLE001 -- unreadable is not paused
        logger.debug("resume check: printer state unreadable", exc_info=True)
        return False


def verified_resume(
    file_name: str,
    kwargs: dict[str, Any] | None = None,
    *,
    printer_name: str | None = None,
    adapter: Any = None,
) -> bool:
    """Whether this start really continues a paused print.  The one check
    every start door asks before it skips the person's yes, the preview or
    the print-time safety gate because a start is a resume.

    ``True`` only when the file being started is a resume file Kiln itself
    made for the job this printer is holding
    (:func:`kiln.resume_provenance.made_for_paused_job`: same bytes, same
    machine, same job, made recently) AND the printer reports that job
    paused right now (:func:`printer_reports_paused`).  What the start says
    about itself (:func:`claims_resume`) decides nothing: a start that
    claims to be a resume and is not one is a new print, and when the
    printer is paused that claim is reported
    (:func:`kiln.resume_provenance.report_unrecognized`).
    """
    from kiln import resume_provenance

    claimed = claims_resume(file_name, kwargs)
    shown = os.path.basename(str(file_name or "")) or "a file"
    try:
        adapter = adapter if adapter is not None else find_printer(printer_name)
    except Exception:  # noqa: BLE001 -- no printer, nothing to continue
        adapter = None
    record = resume_provenance.made_for_paused_job(file_name, adapter=adapter) if adapter is not None else None
    if record is None and not claimed:
        return False  # an ordinary start: the printer is not asked anything here
    paused = adapter is not None and printer_reports_paused(adapter=adapter)
    if record is not None and paused:
        return True
    if not claimed:
        return False
    if not paused:
        logger.warning(
            "A start of %s said it continues a paused print, but the printer reports no paused "
            "job; it is treated as a new print and needs a yes, a preview and the safety gate.",
            shown,
        )
        return False
    resume_provenance.report_unrecognized(
        file_name, adapter=adapter, why="no resume file Kiln made for the paused job matches it",
    )
    return False


def find_printer(printer_name: str | None) -> Any:
    """The adapter *printer_name* names (``None`` is the default printer),
    through the lookup the server sets (:func:`set_printer_lookup`).
    Raises ``LookupError`` when no lookup is set."""
    if _printer_lookup is None:
        raise LookupError("no printer lookup is set")
    return _printer_lookup(printer_name)


@dataclass(frozen=True)
class Clearance:
    """One print, cleared: what, where, how the yes was obtained."""

    tool: str
    file_name: str
    printer_name: str | None
    source: str
    door: str = ""
    granted_at: float = field(default_factory=time.time)
    #: ``None`` — the printer it was aimed at; a tuple of names; or
    #: ``"fleet"``.  The scope the person gave, carried to the machine.
    scope: tuple[str, ...] | str | None = None
    #: The standing window the yes rests on, if any — audited by id.
    window_id: str = ""
    #: When the yes ends, and the kind of standing permission the account says
    #: it is (:attr:`kiln.print_consent.PrintConsent.permission`).
    expires_at: float | None = None
    permission: str = ""
    #: The yes came with a start relayed by Kiln's servers.
    relayed: bool = False
    #: Who said yes, as the consent recorded it (``os_user:…``, an account, or "").
    identity: str = ""
    #: The bytes the yes was given about, and the bytes the preview showed
    #: (sha256, or ``""`` when that fact named no bytes).  The start is
    #: held to both by :mod:`kiln.approved_bytes`.
    yes_sha256: str = ""
    preview_sha256: str = ""
    #: True for a yes a door stored and granted again for a later start
    #: (:func:`grant_from_record`): given before this start, not for it.
    from_record: bool = False
    #: The one yes this start rests on (:func:`new_approval_id`), or ``""``
    #: for a yes that may start more than one print (a window, a run).
    approval_id: str = ""
    tool_slot_approval: dict[str, Any] | None = None
    #: The spool the person was told a print in one filament is sent from
    #: (:func:`kiln.spool_pick.picked`), or ``None`` when they were told none.
    spool: dict[str, Any] | None = None
    #: The plate the start was cleared for, when its door named one; a start
    #: of the same file for another plate is not covered.
    plate_number: int | None = None
    #: How many copies of the part the yes is for: a plate of any other
    #: number is not covered.
    copies: Copies = ONE_COPY
    #: The record Kiln's servers made of the start this yes is for
    #: (:attr:`kiln.print_consent.PrintConsent.start_event_id`), or ``""``.
    #: It goes with the yes to whichever print it starts.
    start_event_id: str = ""

    def covers_printer(self, printer_name: str | None) -> bool:
        return _scope_covers(self.scope, self.printer_name, printer_name)

    def covers(self, *, file_name: str, printer_name: str | None) -> bool:
        if printer_name and not self.covers_printer(printer_name):
            return False
        mine, theirs = _norm(self.file_name), _norm(file_name)
        if mine == theirs:
            return True
        drawn, source = _sliced_from(file_name)
        if self.copies[0] <= 1 and (_norm(drawn) == mine or (source is not None and _norm(source) == mine)):
            return True
        if drawn is None:
            return False
        # A slice of a copy that only moved the part is a slice of the part,
        # and a slice of a plate Kiln laid it out on is that many of it.
        part, held = copies_on(drawn)
        return _norm(part) == mine and self.copies[0] <= held <= self.copies[1]


def _scope_covers(scope: Any, aimed: str | None, printer_name: str | None) -> bool:
    """The one rule for "does this clearance reach that printer": the
    fleet reaches every printer, a list reaches the ones it names, and no
    scope reaches the printer the clearance was aimed at (or any, when it
    was aimed at none).  A printer registered under two names is one
    printer: a yes for either name reaches it."""
    if scope == SCOPE_FLEET:
        return True
    if isinstance(scope, (tuple, list)) and scope:
        return any(_same_printer(printer_name, s) for s in scope)
    return not (aimed and printer_name and not _same_printer(printer_name, aimed))


def _same_printer(one: str | None, other: str | None) -> bool:
    """Whether two printer names are one name, or two registered names of
    one machine.  A name that is not registered matches only itself."""
    if _norm(one) == _norm(other):
        return True
    if not one or not other:
        return False
    try:
        from kiln.registry import get_printer_registry

        return other in get_printer_registry().aliases_of(one)
    except Exception:  # noqa: BLE001 -- unproven: two names, two printers
        return False


def _scope_from_record(value: Any) -> tuple[str, ...] | str | None:
    if value == SCOPE_FLEET:
        return SCOPE_FLEET
    if isinstance(value, (list, tuple)):
        names = tuple(str(s) for s in value if str(s).strip())
        return names or None
    return None


def _sliced_from(file_name: str) -> tuple[str | None, str | None]:
    """``(mesh, source)``: the mesh this machine sliced *file_name* from, by
    the slice ledger, and -- when that mesh is Kiln's mesh of a STEP file --
    the STEP file the slicer read.  A yes given for either covers the print."""
    try:
        from kiln.monitor_twin import sliced_entry_for

        entry = sliced_entry_for(os.path.basename(str(file_name or "")))
        if not entry:
            return None, None
        source = entry.get("source")
        return (
            str(entry.get("input") or "") or None,
            str(source) if isinstance(source, str) and source else None,
        )
    except Exception:  # noqa: BLE001
        return None, None


# ---------------------------------------------------------------------------
# Copies Kiln makes of a part during a call
# ---------------------------------------------------------------------------

#: The part only moved on the plate: a yes for the part covers the copy.
COPY_MOVED = "moved"
#: The mesh was repaired: a different part from the one shown.
COPY_REPAIRED = "repaired"
#: The mesh was rescaled: a different part from the one shown.
COPY_RESCALED = "rescaled"
#: The part was turned into another file format and nothing else: a yes for
#: the part covers the copy.
COPY_CONVERTED = "converted"
#: Comment lines the printer's screen reads were added and every move is
#: unchanged: a yes for the file covers the copy.
COPY_FINISHED = "finished"
#: The part was laid out on one plate several times and nothing else: a yes
#: for that many of the part covers it, and a yes for one never does.
COPY_REPEATED = "repeated"

_COPY_KINDS = frozenset({COPY_MOVED, COPY_REPAIRED, COPY_RESCALED, COPY_CONVERTED, COPY_FINISHED, COPY_REPEATED})
#: The copies that are still the part the person was shown.
_SAME_PART = frozenset({COPY_MOVED, COPY_CONVERTED, COPY_FINISHED})

#: How far a chain of copies is followed back (a copy of a copy of ...).
_MAX_COPY_HOPS = 4

#: ``(copy, part, part_hash, copy_hash, how, held)`` for each copy this call
#: made, by real path; *held* is how many of the part it holds.  A
#: ContextVar, like the clearance: it lives as long as the call that made the
#: copies, and a tuple, so no call shares another's.
_copies: ContextVar[tuple[tuple[str, str, str, str, str, int], ...]] = ContextVar("kiln_part_copies", default=())


def _real(path: str | None) -> str:
    return os.path.realpath(str(path)) if path else ""


def _file_hash(path: str) -> str:
    from kiln.preview_gate import hash_file

    return hash_file(path)


def note_copy(part_path: str, copy_path: str, *, how: str, held: int = 1) -> None:
    """Record that Kiln just made *copy_path* from *part_path*, and how;
    *held* is how many of the part a :data:`COPY_REPEATED` plate holds.

    Called by the code that writes the copy, right after it is written.
    The content of both files is recorded, so the copy is read as the part
    only while neither has changed since.  The call that made the copy knows
    it until the call ends; a record of it is kept past the call too, except
    inside the call of a tool marked read-only (:func:`kiln.made_from.note`).
    Never raises.
    """
    try:
        if how not in _COPY_KINDS or not part_path or not copy_path:
            return
        part, copy = _real(part_path), _real(copy_path)
        if part == copy:
            return
        entry = (copy, part, _file_hash(part), _file_hash(copy), how, int(held))
        kept = tuple(e for e in _copies.get() if e[0] != copy)
        _copies.set((*kept, entry)[-64:])
        # Kept past this call too, so a copy sliced later is still traced;
        # a read-only tool's call keeps none.
        from kiln import made_from

        made_from.note(part, copy, how=how, same=how in _SAME_PART)
    except Exception:  # noqa: BLE001 -- bookkeeping never blocks a copy
        logger.debug("copy not recorded", exc_info=True)


def parts_of(digest: str) -> list[str]:
    """The hashes of the files a copy this call made, still the same part,
    was made from, for a copy whose bytes hash to *digest*."""
    text = str(digest or "").lower()
    found: list[str] = []
    for _copy, _part, part_hash, copy_hash, how, _held in _copies.get():
        n = min(len(text), len(copy_hash))
        if how in _SAME_PART and n >= 32 and text[:n] == copy_hash.lower()[:n]:
            found.append(part_hash)
    return found


def _copy_record(path: str) -> tuple[str, str, int] | None:
    """``(part, how, held)`` when *path* is a copy this call made and neither
    file has changed since, else ``None``."""
    real = _real(path)
    for copy, part, part_hash, copy_hash, how, held in reversed(_copies.get()):
        if copy != real:
            continue
        if _file_hash(copy) != copy_hash or _file_hash(part) != part_hash:
            return None
        return part, how, held
    return None


def approved_part(path: str) -> str:
    """The file a person's yes and preview name for *path*: the part a copy
    that only moved or converted it was made from, followed back to the
    first, else *path* itself.  A copy that changed the part stops the
    walk.  Never raises."""
    current = str(path or "")
    try:
        for _ in range(_MAX_COPY_HOPS):
            record = _copy_record(current) if current else None
            if record is None or record[1] not in _SAME_PART:
                break
            current = record[0]
    except Exception:  # noqa: BLE001 -- unreadable lineage is no lineage
        logger.debug("copy lineage unreadable", exc_info=True)
    return current


def copies_on(path: str) -> tuple[str, int]:
    """``(part, held)``: the part the file at *path* holds, and how many of
    it.  A plate Kiln laid the part out on during this call holds as many as
    it laid; any other file is one of the part a yes names for it
    (:func:`approved_part`).  Never raises."""
    plate = approved_part(path)
    try:
        record = _copy_record(plate) if plate else None
    except Exception:  # noqa: BLE001 -- unreadable lineage is no lineage
        logger.debug("copy lineage unreadable", exc_info=True)
        record = None
    if record is None or record[1] != COPY_REPEATED:
        return plate, 1
    return approved_part(record[0]), record[2]


def changed_from(path: str) -> tuple[str, str] | None:
    """``(part, how)`` when *path* (or the part a moved copy of it is, or a
    plate of it holds) is a copy this call made that CHANGED *part*: repaired
    or rescaled.  A yes for *part* does not cover it.  ``None`` otherwise.
    Never raises."""
    try:
        record = _copy_record(copies_on(path)[0])
    except Exception:  # noqa: BLE001
        return None
    if record is None or record[1] not in (COPY_REPAIRED, COPY_RESCALED):
        return None
    return record[:2]


_current: ContextVar[Clearance | None] = ContextVar("kiln_print_clearance", default=None)
#: Why the last stored yes was not granted again (:func:`grant_from_record`):
#: the file it was for and the sentence, so the start step's refusal says why.
_not_regranted: ContextVar[tuple[str, str] | None] = ContextVar("kiln_not_regranted", default=None)


def grant(
    tool: str,
    file_name: str,
    printer_name: str | None,
    *,
    source: str,
    door: str = "",
    scope: tuple[str, ...] | str | None = None,
    window_id: str = "",
    expires_at: float | None = None,
    permission: str = "",
    relayed: bool = False,
    identity: str = "",
    yes_sha256: str = "",
    preview_sha256: str = "",
    from_record: bool = False,
    approval_id: str = "",
    tool_slot_approval: dict[str, Any] | None = None,
    spool: dict[str, Any] | None = None,
    plate_number: int | None = None,
    copies: Copies = ONE_COPY,
    start_event_id: str = "",
) -> Clearance:
    """Record that this call may start *file_name* on *printer_name*:
    *copies* of it, when the yes was for more than one."""
    clearance = Clearance(
        tool=tool, file_name=str(file_name or ""), printer_name=printer_name, source=source, door=door,
        scope=scope, window_id=window_id or "", expires_at=expires_at, permission=permission or "",
        relayed=bool(relayed),
        identity=identity or "",
        yes_sha256=str(yes_sha256 or ""), preview_sha256=str(preview_sha256 or ""),
        from_record=bool(from_record), approval_id=str(approval_id or ""), tool_slot_approval=tool_slot_approval,
        spool=spool if isinstance(spool, dict) and spool else None,
        plate_number=plate_number, copies=copies, start_event_id=as_start_event_id(start_event_id),
    )
    _current.set(clearance)
    if source in PERSON_NOW_SOURCES and not from_record:
        _mark("asked")
    return clearance


def current() -> Clearance | None:
    return _current.get()


def a_person_asked_now(clearance: Clearance | None) -> bool:
    """Whether *clearance* is a person's yes for this print, given in the
    call that starts it: a source in :data:`PERSON_NOW_SOURCES`, or a plate
    this same call built from the part it got such a yes for, and in either
    case not granted again from a stored record."""
    if clearance is None or clearance.from_record:
        return False
    if clearance.source in PERSON_NOW_SOURCES:
        return True
    return clearance.source == SOURCE_DERIVED and bool((_start_marks.get() or {}).get("asked"))


def clear() -> None:
    _current.set(None)


#: What the call now being served did about starting a print: whether the
#: start step was reached, whether it refused before sending anything,
#: how many start commands went to a printer, and whether the call's yes was
#: left behind for a later start (a queued job).  One dict the tool wrapper
#: puts in place before the tool runs, so a mark made anywhere under the call
#: (another thread included) is read back where the call ends.
_start_marks: ContextVar[dict[str, Any] | None] = ContextVar("kiln_start_marks", default=None)

#: The preview tokens this call holds (:meth:`kiln.preview_gate.PreviewGate.hold`):
#: used or let go when the call ends.
_held_tokens: ContextVar[list[str] | None] = ContextVar("kiln_held_preview_tokens", default=None)


def watch_for_a_start() -> Any:
    """Begin a call: nothing is known about a start yet.  Returns what
    :func:`stop_watching` takes when the call ends."""
    return _start_marks.set({}), _held_tokens.set([])


def stop_watching(token: Any, *, unused: bool = False) -> None:
    """End the call :func:`watch_for_a_start` began.  The preview tokens it
    holds are let go when *unused* says it is known to have started nothing,
    and used otherwise.  Never raises."""
    with contextlib.suppress(Exception):
        from kiln.preview_gate import get_preview_gate

        gate = get_preview_gate()
        for held in _held_tokens.get() or ():
            (gate.release if unused else gate.spend)(held)
    ended = _start_marks.get() or {}
    marks, tokens = token
    # Ended in another context: nothing to put back.
    with contextlib.suppress(Exception):
        _held_tokens.reset(tokens)
    with contextlib.suppress(Exception):
        _start_marks.reset(marks)
    # A call made inside another call: what it did, the outer call did.
    outer = _start_marks.get()
    if outer is not None and outer is not ended:
        if ended.get("sent") or (ended.get("entered") and not ended.get("refused")):
            outer["sent"] = int(outer.get("sent") or 0) + 1
        if ended.get("stored"):
            outer["stored"] = 1


def _this_call() -> str:
    """A name for the call now being served; ``""`` when none is watched."""
    marks = _start_marks.get()
    return "" if marks is None else str(marks.setdefault("call", f"call_{uuid.uuid4().hex}"))


def _mark(name: str) -> None:
    marks = _start_marks.get()
    if marks is not None:
        marks[name] = 1


def note_start_step_entered() -> None:
    """The start step every adapter shares has been reached."""
    _starting.set(None)
    _this_send.set(None)
    _mark("entered")


def note_refused_before_send() -> None:
    """The start step answered that it refused and sent the printer nothing."""
    _mark("refused")


def note_start_step_ended(*, nothing_left: bool, unanswered: bool = False) -> None:
    """The start step is over.  One that never got to telling the printer to
    start refused before sending.  One that did, and is known to have started
    nothing (*nothing_left*: the command never left this computer, or the
    printer turned it down), takes back what :func:`begin_send` marked and
    used for it.  *unanswered* is one that told the printer to start and
    never learned what became of it."""
    used = _this_send.get()
    if used is None:
        note_refused_before_send()
        return
    if not nothing_left:
        if unanswered:
            _mark("unanswered")
        return
    _this_send.set(None)
    marks = _start_marks.get()
    if marks is not None:
        marks["sent"] = max(0, int(marks.get("sent") or 0) - 1)
        marks["refused"] = 1
    if used:
        with _spend_lock:
            _spent_approvals.discard(used)


def start_went_unanswered() -> bool:
    """Whether a start under this call told a printer to start and never
    learned whether it did.  The print may be running, so nothing sends it
    again without asking a person."""
    return bool((_start_marks.get() or {}).get("unanswered"))


def note_left_for_later() -> None:
    """This call left a print behind that starts later (a queued job): the
    yes went with it."""
    _mark("stored")


def nothing_was_started() -> bool:
    """Whether this call is KNOWN to have started nothing and to have left
    no yes behind for a later start: no start command went out, nothing was
    queued, and the start step, if it was reached at all, said it refused
    before sending.  Anything unknown (a call nobody is watching, a start
    step that ended some other way) is ``False``."""
    marks = _start_marks.get()
    if marks is None or marks.get("sent") or marks.get("stored"):
        return False
    return bool(marks.get("refused")) or not marks.get("entered")


# ---------------------------------------------------------------------------
# One yes, one print
# ---------------------------------------------------------------------------

_spend_lock = threading.Lock()
#: The yeses that have started a print, by id, for as long as Kiln runs.
_spent_approvals: set[str] = set()

#: The clearance the start step now running consumed (:func:`take`).
_starting: ContextVar[Clearance | None] = ContextVar("kiln_starting_clearance", default=None)
#: The yes the start step now running used (``""`` for one with no name of
#: its own), once it has told the printer to start; ``None`` until then.
_this_send: ContextVar[str | None] = ContextVar("kiln_this_send", default=None)


def new_approval_id() -> str:
    """A name for one person's yes to one print."""
    return f"yes_{uuid.uuid4().hex}"


def approval_spent(approval_id: str | None) -> bool:
    """Whether the yes *approval_id* names has started a print."""
    if not approval_id:
        return False
    with _spend_lock:
        return approval_id in _spent_approvals


def begin_send() -> dict[str, str] | None:
    """Use the yes this start rests on, right before the printer is told to
    start.  ``None`` to go ahead; else the refusal, when that yes has already
    started a print.  Of two starts on one yes, whichever asks first goes."""
    clearance = _starting.get()
    approval_id = clearance.approval_id if clearance is not None else ""
    if approval_id:
        with _spend_lock:
            already = approval_id in _spent_approvals
            _spent_approvals.add(approval_id)
        if already:
            name = os.path.basename(str(clearance.file_name or "")) or "this file"
            return {
                "reason": (
                    f"{name} was not started: the yes for it has already started a print, and one yes starts one "
                    "print. Nothing was sent to the printer. Start it again to ask the person for this one."
                ),
                "code": CODE_APPROVAL_USED,
            }
    _this_send.set(approval_id)
    marks = _start_marks.get()
    if marks is not None:
        marks["sent"] = int(marks.get("sent") or 0) + 1
    return None


def take(file_name: str, printer_name: str | None) -> Clearance | None:
    """The clearance covering this start, consumed.  ``None`` otherwise."""
    clearance = _current.get()
    if clearance is None or not clearance.covers(file_name=file_name, printer_name=printer_name):
        return None
    _current.set(None)
    _starting.set(clearance)
    return clearance


def record_for(clearance: Clearance | None) -> dict[str, Any] | None:
    """A clearance as data, for a job record or a paused pipeline to carry.

    A yes with a name of its own (``approval_id``) rides along under that
    name, so whichever start comes first uses it and no other can.  Any
    other yes lives on in the record alone: this call has used it."""
    if clearance is None:
        return None
    if not clearance.approval_id:
        _mark("stored")
    return {
        "tool": clearance.tool,
        "file_name": clearance.file_name,
        "printer_name": clearance.printer_name,
        "source": clearance.source,
        "door": clearance.door,
        "at": clearance.granted_at,
        "scope": list(clearance.scope) if isinstance(clearance.scope, tuple) else clearance.scope,
        "window_id": clearance.window_id,
        "identity": clearance.identity,
        "yes_sha256": clearance.yes_sha256,
        "preview_sha256": clearance.preview_sha256,
        "spool": clearance.spool,
        **({"expires_at": clearance.expires_at} if clearance.expires_at is not None else {}),
        **({"permission": clearance.permission} if clearance.permission else {}),
        **({"tool_slot_approval": clearance.tool_slot_approval} if clearance.tool_slot_approval else {}),
        **({"approval_id": clearance.approval_id} if clearance.approval_id else {}),
        **({"plate_number": clearance.plate_number} if clearance.plate_number else {}),
        **({"copies": list(clearance.copies)} if clearance.copies != ONE_COPY else {}),
        **({"start_event_id": clearance.start_event_id} if clearance.start_event_id else {}),
        **({"given_in": call} if not clearance.from_record and (call := _this_call()) else {}),
    }


def _copies_from_record(record: dict[str, Any]) -> Copies:
    """How many copies a stored yes is for; one, when it names no number that
    can be read."""
    said = record.get("copies")
    if isinstance(said, (list, tuple)) and len(said) == 2 and all(type(n) is int for n in said) and 1 <= said[0] <= said[1]:
        return said[0], said[1]
    return ONE_COPY


def for_what_is_left(record: dict[str, Any] | None, left: int) -> dict[str, Any] | None:
    """The stored yes *record* for a plate of a run that has *left* copies to
    print: it never covers more of them than that."""
    if not isinstance(record, dict) or "copies" not in record:
        return record
    fewest, most = _copies_from_record(record)
    most = max(1, min(most, int(left)))
    return {**record, "copies": [min(fewest, most), most]}


def handed_to_the_queue(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """*record* as a queued job carries it.  The job holds the yes from here
    on, for its own start and the queue's own tries of it, so the name that
    ties the yes to a single start is left off and the call that queued the
    job has used it."""
    note_left_for_later()
    if not isinstance(record, dict):
        return record
    return {k: v for k, v in record.items() if k not in ("approval_id", "given_in")}


def covered_printers(record: dict[str, Any] | None) -> list[str] | None:
    """The printers a stored clearance reaches, by name -- or ``None`` when
    it reaches every printer (a fleet-wide yes, or one aimed at none).  The
    same rule as :func:`record_refusal`, asked the other way round, for a
    door choosing a printer BEFORE it queues there."""
    if not isinstance(record, dict) or not record:
        return None
    scope = _scope_from_record(record.get("scope"))
    if scope == SCOPE_FLEET:
        return None
    if isinstance(scope, tuple):
        return list(scope)
    aimed = record.get("printer_name") or None
    return [str(aimed)] if aimed else None


def names_printer(record: dict[str, Any] | None, printer_name: str) -> bool:
    """Whether a stored clearance names *printer_name* OUTRIGHT: a fleet-wide
    yes names every printer, a list names the ones in it, and a yes aimed at
    one printer names that one.  A yes with no scope and no printer, or no
    record at all, names none -- :func:`record_refusal` lets such a yes
    start anywhere, which is right for the printer a job was queued on and
    wrong for a printer chosen for it later."""
    if not isinstance(record, dict) or not record:
        return False
    covered = covered_printers(record)
    if covered is None:
        return _scope_from_record(record.get("scope")) == SCOPE_FLEET
    return _norm(printer_name) in {_norm(c) for c in covered}


def record_refusal(record: dict[str, Any] | None, printer_name: str | None) -> str | None:
    """Why a stored clearance may NOT start on *printer_name* now — or
    ``None`` when it may.

    Read by the scheduler before it dispatches a queued job: the yes the
    job carries was for a scope, and a printer outside it gets a reason,
    not a print.  A yes that rested on a standing window is re-checked
    against the window at dispatch, so a revoked or run-out window stops
    the jobs queued under it.  A job with no record at all is not judged
    here — the queue's doors are its gate.
    """
    if not isinstance(record, dict) or not record:
        return None
    scope = _scope_from_record(record.get("scope"))
    aimed = record.get("printer_name") or None
    if not _scope_covers(scope, aimed, printer_name):
        if scope == SCOPE_FLEET:
            covered = "the fleet"
        elif isinstance(scope, tuple):
            covered = ", ".join(scope)
        else:
            covered = str(aimed)
        return (
            f"not started on {printer_name}: the yes this job carries covers {covered}, "
            f"not {printer_name}. Queue it again aimed at a printer the person named, or "
            "have them name a wider scope."
        )
    window_id = str(record.get("window_id") or "")
    if not window_id and str(record.get("source") or "") == SOURCE_ALWAYS:
        # A record that says it rested on always allow and names no entry
        # rests on nothing that can be checked.
        return (
            f"not started on {printer_name}: this job says it was cleared under always allow, "
            "and names no always-allow entry. A person can approve the print."
        )
    if window_id:
        always = False
        try:
            from kiln.consent_windows import get_window, is_live

            # Always allow is for a machine: the question is asked again
            # for the printer this job is about to be sent to.
            live = is_live(window_id, printer_name=printer_name)
            window = get_window(window_id)
            always = bool(window is not None and window.always)
        except Exception:  # noqa: BLE001 — an unreadable store is no window
            live = False
        if live and always and window.account_grant:
            # A copy of the account's always allow is the account's yes:
            # it is asked again now, as it is at every start.
            from kiln.consent_windows import account_confirms

            if not account_confirms(window, printer_name):
                return (
                    f"not started on {printer_name}: this job was queued under always allow turned on "
                    "from the account page, and the account did not confirm it just now — it was "
                    "turned off there, or Kiln could not reach it. A person can approve the print."
                )
        if live and always:
            # Nobody is asked when a queued job is sent, so the plate is
            # looked at here as it is at every other door: seen clear in a
            # fresh frame (beside a part on record, holding only that
            # part), or the job does not go.  A machine with no camera has
            # nothing to look through.
            from kiln.consent_windows import look_at_bed, settle_copy_bed_check
            from kiln.plate_state import LOOK_NEEDED, unvouched

            if window.account_grant and not window.bed_check:
                # A copy of the account's always allow that has not started
                # a print yet: what it says about the bed is decided now.
                settle_copy_bed_check(window.id, printer_name)
            look = look_at_bed(printer_name)
            if look.verdict == LOOK_NEEDED or unvouched(look):
                seen = f"holding only {look.beside}" if look.beside else "clear"
                why = f" ({look.why})" if unvouched(look) and look.why else ""
                return (
                    f"not started on {printer_name}: always allow starts a print only after the bed has "
                    f"been seen {seen} through the camera, and nobody has looked in the last few minutes"
                    f"{why}. Look at the bed (look_at_plate), then queue it again."
                )
        if not live and always:
            return (
                f"not started on {printer_name}: this job was queued while always allow was on, "
                "and it no longer covers this printer — it was turned off, or a different printer "
                "is now set up under that name. A person can approve the print, or turn always "
                f"allow on again at a terminal (`{kiln_command('consent window --always --printer NAME')}`)."
            )
        if not live:
            return (
                f"not started on {printer_name}: standing window {window_id} that this job "
                "was queued under has been revoked or has run out. A person can open a new "
                f"one in the approval dialog of the next print, or with `{kiln_command('consent window')}`."
            )
    return None


def grant_from_record(
    record: dict[str, Any] | None, *, tool: str, file_name: str, printer_name: str | None,
) -> Clearance | None:
    """Re-grant a clearance a door stored earlier — a queued job, a paused
    pipeline — for the start that door is about to make now.  The record
    was written by a gate that passed; it is trusted for what it says and
    aimed at the file actually being started.  A yes given in the call that is
    still running (a door that slices and starts in one go) is that call's own;
    one stored for a later call is not a person asking now."""
    if not isinstance(record, dict):
        return None
    # A stored yes is asked again at every re-grant, whichever door stored
    # it (a queue, a pipeline paused and resumed later): the standing window
    # it rested on still open, and always allow still on for the machine it
    # is sent to with the plate seen clear.  Refused, nothing is granted,
    # and the adapter's own backstop turns the start away, saying why.
    # Judged for the printer it is about to be sent to; a start that names
    # none is judged for the printer the yes was given for.
    refusal = record_refusal(record, printer_name or record.get("printer_name") or None)
    if refusal:
        logger.warning("stored clearance not re-granted: %s", refusal)
        clear()
        _not_regranted.set((_norm(file_name), refusal))
        return None
    _not_regranted.set(None)
    spool = record.get("spool", GIVEN_BEFORE)
    return grant(
        tool, file_name, printer_name,
        source=str(record.get("source") or SOURCE_QUEUED),
        door=str(record.get("door") or ""),
        scope=_scope_from_record(record.get("scope")),
        window_id=str(record.get("window_id") or ""),
        expires_at=record.get("expires_at"),
        permission=str(record.get("permission") or ""),
        identity=str(record.get("identity") or ""),
        yes_sha256=str(record.get("yes_sha256") or ""),
        preview_sha256=str(record.get("preview_sha256") or ""),
        from_record=not record.get("given_in") or record.get("given_in") != _this_call(),
        approval_id=str(record.get("approval_id") or ""),
        tool_slot_approval=record.get("tool_slot_approval"),
        # A spool the record no longer holds readably is still one they were told of.
        spool=spool if spool is None or isinstance(spool, dict) else {"unread": True},
        plate_number=record.get("plate_number") if isinstance(record.get("plate_number"), int) else None,
        copies=_copies_from_record(record),
        start_event_id=record.get("start_event_id") or "",
    )


# ---------------------------------------------------------------------------
# Marking adapters
# ---------------------------------------------------------------------------


def require_signoff(adapter: Any) -> None:
    """Mark *adapter* as one whose starts must be cleared.  Never raises."""
    with contextlib.suppress(Exception):  # a slotted fake is not worth a failed registration
        setattr(adapter, _REQUIRED_ATTR, True)


def signoff_required(adapter: Any) -> bool:
    return bool(getattr(adapter, _REQUIRED_ATTR, False))


# ---------------------------------------------------------------------------
# The token half of the gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """What the token gate decided, for the caller to word and audit."""

    ok: bool
    code: str = ""
    message: str = ""
    source: str = ""
    door: str = ""
    audit: str = ""
    #: The bytes the token was issued for (its hash), when it names any.
    file_hash: str = ""


def not_confirmed_message(tool: str) -> str:
    """The refusal for a start with no preview on record: what to show,
    through which door, and how to hand the token in."""
    return (
        f"{tool} refuses to proceed without a preview confirmation. Show the user the "
        "print first — the inline 3D stage if this host draws one (show_on_stage(file_path) "
        "opens it on the file); if it draws none, a viewer link (show_on_stage's result "
        "carries a viewer_url while this machine is signed in) or the still pictures "
        "(visualize_model) — then call issue_preview_token(file_path, door=<stage|url|png>) and "
        "pass the token as preview_token=<token>. To bypass (advanced / CI only), set "
        "KILN_SKIP_PREVIEW_GATE=1."
    )


def exemption_verdict(
    tool: str, file_name: str, printer_name: str | None, *, is_resume: bool = False,
) -> Verdict | None:
    """The two starts that need neither fact — the audited CI bypass and a
    resume continuation of a print that already had its yes — granted
    here, or ``None`` when this start is not one of them.  Decided before
    anything touches the token, so a refusal for want of a yes does not
    spend a token that is still good for the call that carries one.

    *is_resume* is the caller's claim, and is granted only when
    :func:`verified_resume` says this start continues the job paused on the
    printer it is aimed at.
    """
    if is_resume and not _bypassed() and not verified_resume(
        file_name, {"resume_from_paused": True}, printer_name=printer_name,
    ):
        is_resume = False
    if _bypassed():
        if not is_resume:
            logger.warning(
                "KILN_SKIP_PREVIEW_GATE is set — skipping mandatory preview confirmation for %s(%s).  "
                "Only do this in CI.",
                tool, file_name,
            )
        grant(tool, file_name, printer_name, source=SOURCE_CI_BYPASS)
        return Verdict(ok=True, source=SOURCE_CI_BYPASS, audit="" if is_resume else "preview_gate_skipped")
    if is_resume:
        grant(tool, file_name, printer_name, source=SOURCE_RESUME)
        return Verdict(ok=True, source=SOURCE_RESUME)
    return None


def token_rejected_message(reason: str | None) -> str:
    """What a start is told when its preview token does not fit the print."""
    from kiln.preview_gate import reason_in_words

    if reason == "token_in_use":
        return (
            f"Kiln can't start this print yet: {reason_in_words(reason)}. Wait for that start to answer; if it did "
            "not start the print, the same token still works."
        )
    if reason == "token_plate_mismatch":
        return (
            f"Kiln can't start this print yet: {reason_in_words(reason)}. Show the plate that will print "
            "(`show_on_stage` with the `plate_number` this start names), then issue its token with "
            "`issue_preview_token` and the same `plate_number`."
        )
    return (
        f"Kiln can't start this print yet: {reason_in_words(reason)}. Show the print again, "
        "then issue a fresh token with `issue_preview_token`."
    )


def token_verdict(
    tool: str,
    file_name: str,
    preview_token: str | None,
    *,
    printer_name: str | None = None,
    printer_id: str | None = None,
    is_resume: bool = False,
    strict: bool = False,
    plate_number: int | None = None,
) -> Verdict:
    """Decide a start on its preview token, and grant the clearance on a yes.
    *plate_number* is the plate it prints, of a file that holds several.

    The order is the one ``_preview_gate_error`` has always had: the CI
    bypass, then a resume continuation, then the token.  This is the SAW
    half only; the gate in ``kiln.server`` pairs it with a person's yes.
    """
    exempt = exemption_verdict(tool, file_name, printer_name, is_resume=is_resume)
    if exempt is not None:
        return exempt
    if not preview_token:
        return Verdict(ok=False, code=CODE_NOT_CONFIRMED, message=not_confirmed_message(tool))
    door = ""
    shown = ""
    try:
        from kiln.preview_gate import get_preview_gate

        # Held, not used: the call that ends knowing it started nothing lets
        # it go (:func:`stop_watching`).  A call nobody watches uses it here.
        held = _held_tokens.get()
        gate = get_preview_gate()
        if held is not None and preview_token in held:
            ok, reason, token = gate.validate_detail(
                preview_token, file_name, printer_id=printer_id or None, consume=False, held=True,
                plate_number=plate_number,
            )
        elif held is not None:
            ok, reason, token = gate.hold(
                preview_token, file_name, printer_id=printer_id or None, plate_number=plate_number,
            )
            if ok:
                held.append(preview_token)
        else:
            ok, reason, token = gate.validate_detail(
                preview_token, file_name, printer_id=printer_id or None, plate_number=plate_number,
            )
        if not ok:
            return Verdict(ok=False, code=CODE_TOKEN_INVALID, message=token_rejected_message(reason))
        door = getattr(token, "door", "") or ""
        shown = getattr(token, "file_hash", "") or ""
        if strict and not shown:
            return Verdict(ok=False, code=CODE_TOKEN_INVALID, message=token_rejected_message(None))
    except Exception as exc:  # noqa: BLE001 — a broken gate must not brick printing
        logger.warning("Preview gate validation failed: %s", exc)
        if strict:
            return Verdict(ok=False, code=CODE_TOKEN_INVALID, message=token_rejected_message(None))
    grant(
        tool, file_name, printer_name, source=SOURCE_PREVIEW_TOKEN, door=door, preview_sha256=shown,
        plate_number=plate_number,
    )
    return Verdict(
        ok=True, source=SOURCE_PREVIEW_TOKEN, door=door, audit="preview_gate_satisfied", file_hash=shown,
    )


# ---------------------------------------------------------------------------
# The backstop
# ---------------------------------------------------------------------------


def _another_plate(cleared: Clearance, file_name: str, kwargs: dict[str, Any] | None) -> dict[str, str] | None:
    """The refusal for a start of one plate of a file cleared for another, or
    ``None``.  A door that named no plate cleared the one a start prints when
    it names none."""
    from kiln.print_plate import FIRST_PLATE

    prints = (kwargs or {}).get("plate_number") or FIRST_PLATE
    shown = cleared.plate_number or FIRST_PLATE
    if prints == shown or _norm(cleared.file_name) != _norm(file_name):
        return None
    name = os.path.basename(str(file_name or "")) or "this file"
    return {
        "reason": (
            f"{name} was not started: plate {shown} is the one that was shown and approved, and this start prints "
            f"plate {prints}. Nothing was sent to the printer. Show plate {prints} and ask again."
        ),
        "code": CODE_NOT_CONFIRMED,
    }


def prints_that_need_it(adapter: Any) -> str:
    """How the prints *adapter*'s printer starts only on a yes to their own sliced plate and spools
    print: ``in several colors``."""
    said = getattr(adapter, "_prints_that_need_it", None)
    how = said() if callable(said) else None
    return how if isinstance(how, str) else "in several colors"


def lasts_for(yes: Any, printer_name: str | None) -> bool:
    """Whether *yes* (a consent or a clearance) is a permission with an end
    still ahead, given for *printer_name* by name: a standing window here, or
    one the account says is a window.  Always allow, a delegation, one for
    every printer, one that does not say its kind, its end or its printers,
    and a yes stored for a later call are none of these."""
    if yes is None or not printer_name or getattr(yes, "from_record", False):
        return False
    if yes.source != SOURCE_WINDOW and not (
        yes.source == SOURCE_HOSTED_DELEGATION and yes.permission == PERMISSION_WINDOW
    ):
        return False
    until = yes.expires_at
    if isinstance(until, bool) or not isinstance(until, (int, float)) or not math.isfinite(until) or until <= time.time():
        return False
    return isinstance(yes.scope, tuple) and any(_same_printer(printer_name, name) for name in yes.scope)


#: Why :func:`covered_by_a_permission` does not cover a print, beside
#: :data:`kiln.several_filaments.ATTENDED_CODE`: the yes is no such
#: permission for this printer; the model's prints are asked about each time;
#: no spool was picked for each color, or the pick does not fit what is loaded.
NO_SUCH_PERMISSION = "NO_SUCH_PERMISSION"
ASKED_EACH_TIME = "ASKED_EACH_TIME"
SPOOLS_NOT_PLAIN = "SPOOLS_NOT_PLAIN"


def covered_by_a_permission(
    adapter: Any, sliced_path: str | None, yes: Any, *, plate_number: int = 1, mapping: Any = None,
) -> tuple[dict[str, Any] | None, str, str]:
    """``(binding, code, why)``: whether *yes* (a consent or a clearance)
    lets the sliced file at *sliced_path* start from several tool slots of
    *adapter*'s printer with nobody asked.

    Covered: the plate and spools to print from, read from the printer now,
    and two empty strings.  Not covered: ``None``, one of the codes above, and
    why, as a clause for the person that starts in lower case and has no full
    stop.  The pick is Kiln's servers' (:mod:`kiln._pro_spool_pick_bridge`)
    and no answer covers nothing.  Nothing goes to the printer and nothing is recorded; the start step judges it
    all again.  It does not say the print was shown.  Never raises."""
    each = "a print in several colors on this printer needs a yes to its plate and spools"
    try:
        judge = getattr(adapter, "_slots_with_nobody_asked", None)
        if not callable(judge):
            return None, ASKED_EACH_TIME, each
        name = getattr(adapter, "_kiln_registered_name", None) or None
        if not signoff_required(adapter) or not lasts_for(yes, name):
            return None, NO_SUCH_PERMISSION, "no permission with an end was given for this printer by name"
        if not sliced_path:
            return None, SPOOLS_NOT_PLAIN, "Kiln has no copy of the file on this computer"
        from kiln.several_filaments import ATTENDED_CODE, finished_one

        if not adapter._starts_with_nobody_asked():
            return None, ASKED_EACH_TIME, each
        if not finished_one(adapter):
            return None, ATTENDED_CODE, "this printer hasn't finished a print in several colors through Kiln yet"
        binding, why = judge(sliced_path, plate_number, mapping)
        if not binding:
            return None, SPOOLS_NOT_PLAIN if why else ASKED_EACH_TIME, why or each
        return binding, "", ""
    except Exception:  # noqa: BLE001 -- what cannot be judged is asked about
        logger.debug("a permission was not judged for this plate", exc_info=True)
        return None, SPOOLS_NOT_PLAIN, "Kiln could not check its colors against the loaded spools"


def _under_a_permission(
    adapter: Any, file_name: str, kwargs: dict[str, Any] | None, cleared: Clearance | None, printed: str | None,
) -> tuple[Clearance | None, str, str]:
    """``(clearance, code, why)`` for a start from several tool slots under a
    permission: the clearance bound to the plate and spools
    :func:`covered_by_a_permission` read, or ``None`` and what it said.  A
    start made on this computer also needs a preview that names the bytes it
    showed.  A relayed one has none and claims none: its yes is the server's
    word for the permission."""
    from kiln.approved_bytes import _named
    from kiln.printers.print_gate import _resolve_local_job, printed_plate_number

    asked = kwargs or {}
    binding, code, why = covered_by_a_permission(
        adapter, _resolve_local_job(file_name, asked) or printed, cleared,
        plate_number=printed_plate_number(asked), mapping=asked.get("ams_mapping"),
    )
    if not binding:
        return None, code, why if code not in (NO_SUCH_PERMISSION, ASKED_EACH_TIME) else ""
    relayed = cleared.relayed and cleared.source == SOURCE_HOSTED_DELEGATION
    if not relayed and (not _named(cleared.preview_sha256) or not cleared.door or cleared.door == "described"):
        return None, SPOOLS_NOT_PLAIN, "Kiln has no record on this computer that the print was shown first"
    bound = replace(cleared, tool_slot_approval=binding)
    _starting.set(bound)
    return bound, "", ""


#: What a person far from the printer's computer does about a plate that needs their yes.
ASKED_ON_THE_PHONE = (
    "Ask to start it again: the question, with the plate and its spools, comes up on your phone and in the Kiln Monitor."
)


def relayed_start(cleared: Clearance | None = None) -> bool:
    """Whether the start being judged was relayed from a chat or the web, by
    its clearance or, with none, by the yes recorded for the call, and by
    servers that put the question about a sliced plate on the person's phone.
    Under any other server that question never comes up there."""
    from kiln.print_consent import current_consent

    if cleared is None:
        cleared = _starting.get()
    yes = current_consent()
    return bool(getattr(cleared if cleared is not None else yes, "relayed", False) and getattr(yes, "plate_asks", False))


def tool_slot_refusal(
    file_name: str, cleared: Clearance | None = None, *, judged: bool = False, local_path: str | None = None,
    prints: str = "in several colors", unmet: str = "",
) -> dict[str, str]:
    """Why a print from several tool slots was not started on the approval Kiln holds (*cleared*).
    *judged* is ``False`` when the check itself could not finish; *local_path* is this computer's
    copy of the file being started, when the start names one; *prints* is :func:`prints_that_need_it`'s;
    *unmet* is why a permission that covers such prints here does not cover this one."""
    from kiln.several_filaments import APPROVAL_CODE

    name = os.path.basename(str(file_name or "")) or "this file"
    code = CODE_NOT_CONFIRMED
    ask = (
        f"Ask Kiln to start this file, or run `{kiln_command('print', name)}` in a terminal: Kiln shows the sliced "
        "plate and the spools it prints from, and asks."
    )
    if not judged:
        why = "Kiln could not finish checking the approval for this file, plate and spools"
    elif cleared is None:
        why = "nobody has approved this sliced plate and the spools it prints from"
    elif not cleared.tool_slot_approval:
        why = {
            SOURCE_WINDOW: f"a standing permission for this printer does not cover a print {prints}",
            SOURCE_ALWAYS: f"always allow for this printer does not cover a print {prints}",
            SOURCE_STANDING_OPT_IN: (
                f"a yes given ahead of time, such as a watched folder's, does not cover a print {prints}"
            ),
            SOURCE_QUEUED: f"a print {prints} cannot be started from the queue",
            SOURCE_DERIVED: "the yes was given before the file was sliced, not to this sliced plate",
        }.get(cleared.source, "the yes Kiln holds was not given to this sliced plate and the spools it prints from")
        if cleared.source == SOURCE_WINDOW and cleared.scope == SCOPE_FLEET:
            why = f"a standing permission for every printer does not cover a print {prints}"
        if unmet:
            why = f"the standing permission for this printer does not cover this print: {unmet}"
        why += "; it needs a yes to this sliced plate and the spools it prints from"
        if unmet or cleared.source in (SOURCE_WINDOW, SOURCE_ALWAYS):
            ask = (
                "Ask Kiln to start this file: Kiln shows the sliced plate and the spools it prints from and asks, "
                "with the permission still on."
            )
    elif cleared.yes_sha256 != cleared.tool_slot_approval.get("sha256"):
        why = "the approval was given for a different file"
    elif not cleared.approval_id and (cleared.from_record or cleared.source == SOURCE_QUEUED):
        return kept_for_later_refusal(name, local_path=local_path, prints=prints)
    elif not cleared.approval_id:
        why = "the approval covers more than one print, and this one needs a yes of its own"
    else:
        why = "the approval was given without a picture of the sliced plate"
        ask = "Ask Kiln to start this file in an app that can show the sliced plate, and say yes there."
    if judged and cleared is not None:
        code = APPROVAL_CODE
    if relayed_start(cleared):
        # Read far from the computer: no command to type there, and no place on its disk.
        # A print that names its nozzles is approved at that computer only.
        then = ASKED_ON_THE_PHONE if prints == "in several colors" else (
            "Ask to start it in an app on the computer the printer is set up on: Kiln shows the plate there and asks."
        )
        return {"code": code, "reason": f"Kiln did not start {name}: {why}. Nothing was started on the printer. {then}"}
    before_slicing = (
        judged and cleared is not None and not cleared.tool_slot_approval
        and (cleared.source == SOURCE_DERIVED or cleared.source in PERSON_NOW_SOURCES)
    )
    if before_slicing and local_path:
        return {"code": code, "reason": (
            f"Kiln sliced {name} and did not start it: the yes was given before it was sliced, and a print "
            f"{prints} starts only on a yes to the sliced plate and the spools it prints from. The file is "
            f"on the printer and at {local_path}, and nothing was started. To start it, ask Kiln to start "
            f"{name}: Kiln shows the sliced plate and its spools and asks."
        )}
    return {"code": code, "reason": f"Kiln did not start {name}: {why}. Nothing was sent to the printer. {ask}"}


def kept_for_later_refusal(
    file_name: str, *, local_path: str | None = None, adding: bool = False, prints: str = "in several colors",
) -> dict[str, str]:
    """Why a print from several tool slots does not wait in the queue or a watched folder: said when
    it is added (*adding*) and when a stored yes is tried.  *local_path* is this computer's copy;
    *prints* is :func:`prints_that_need_it`'s."""
    from kiln.several_filaments import APPROVAL_CODE

    name = os.path.basename(str(file_name or "")) or "this file"
    what = f"add {name} to the queue" if adding else f"start {name}"
    where = f" The file is at {local_path}." if local_path else ""
    return {"code": APPROVAL_CODE, "reason": (
        f"Kiln did not {what}: a print {prints} cannot be started from the queue or on a yes kept for "
        "a later start; it needs a yes to this sliced plate and the spools it prints from, given as it starts. "
        f"Nothing was sent to the printer.{where} To start it, ask Kiln to start {name}: Kiln shows the sliced "
        "plate and its spools and asks."
    )}


def starting_tool_slot_approval() -> dict[str, Any] | None:
    """The plate and spools from the approval taken by this adapter start."""
    clearance = _starting.get()
    return clearance.tool_slot_approval if clearance is not None else None


def starting_spool() -> dict[str, Any] | None:
    """The spool the approval taken by this adapter start names, or ``None``."""
    clearance = _starting.get()
    return clearance.spool if clearance is not None else None


def starting_event() -> str:
    """The record Kiln's servers made of the start now being made, or ``""``:
    the one that came with the yes this start used.

    A yes stored for a later start answers for itself alone, whatever call it
    is started from.  Any other was given in this call, whose own consent is
    asked when the clearance names no record."""
    clearance = _starting.get()
    if clearance is not None and (clearance.start_event_id or clearance.from_record):
        return clearance.start_event_id
    return start_event_of_this_call()


def adapter_verdict(
    adapter: Any, file_name: str, kwargs: dict[str, Any] | None = None, *, printed: str | None = None,
    strict: bool = False,
) -> dict[str, str] | None:
    """Called from ``PrinterAdapter.start_print``.  ``None`` to allow.

    Refuses only an adapter marked as requiring sign-off, for a file no
    clearance covers, that is not a resume continuation
    (:func:`verified_resume`), when the CI bypass is off.  A clearance
    whose source is a resume covers nothing on its own: only the check
    does.  A clearance that names the bytes its yes or preview was about
    also has to cover the bytes this start would print
    (:func:`kiln.approved_bytes.refusal`; *printed* is the printer's copy
    the gate read back for this start).  Everything unreadable about the
    bookkeeping allows, so a legitimate print is never stranded on Kiln's
    own records.
    """
    try:
        if not strict and not signoff_required(adapter):
            return None
        if not strict and (_bypassed() or verified_resume(file_name, kwargs, adapter=adapter)):
            return None
        printer_name = getattr(adapter, "_kiln_registered_name", None) or None
        cleared = take(file_name, printer_name)
        bound, unmet_code, unmet = (
            _under_a_permission(adapter, file_name, kwargs, cleared, printed) if strict else (None, "", "")
        )
        cleared = bound or cleared
    except Exception:  # noqa: BLE001
        logger.debug("sign-off backstop could not decide", exc_info=True)
        return tool_slot_refusal(file_name) if strict else None
    if strict and bound is None and (
        cleared is None or not cleared.tool_slot_approval or not cleared.yes_sha256 or not cleared.approval_id
        or not cleared.preview_sha256 or not cleared.door or cleared.door == "described"
        or cleared.yes_sha256 != cleared.tool_slot_approval.get("sha256")
    ):
        refused = tool_slot_refusal(
            file_name, cleared, judged=True, local_path=(kwargs or {}).get("local_file_path"),
            prints=prints_that_need_it(adapter), unmet=unmet,
        )
        from kiln.several_filaments import ATTENDED_CODE

        return {**refused, "code": ATTENDED_CODE} if unmet_code == ATTENDED_CODE else refused
    # A clearance that says "resume" is only ever as good as the check
    # above, which has just said no: it clears nothing here.
    if cleared is not None and cleared.source != SOURCE_RESUME:
        if other := _another_plate(cleared, file_name, kwargs):
            return other
        try:
            from kiln.approved_bytes import refusal

            return refusal(adapter, file_name, kwargs, cleared, printed=printed)
        except Exception:  # noqa: BLE001
            logger.debug("approved-bytes check could not decide", exc_info=True)
            return tool_slot_refusal(file_name) if strict else None
    name = os.path.basename(str(file_name or "")) or "this file"
    stored = _not_regranted.get()
    if stored is not None and stored[0] == _norm(file_name):
        _not_regranted.set(None)
        return {"reason": f"{name} was {stored[1]}", "code": CODE_NOT_CONFIRMED}
    return {
        "reason": (
            f"{name} was not started: no preview sign-off reached the printer. Every door that "
            "starts a print clears it first — pass `preview_token` from `issue_preview_token` "
            "(CLI: --preview-token) so the person sees the stage, the link, or the renders "
            "before the machine moves."
        ),
        "code": CODE_NOT_CONFIRMED,
    }


def _reset_for_tests() -> None:
    _current.set(None)
    _not_regranted.set(None)
    _copies.set(())
    _start_marks.set(None)
    _held_tokens.set(None)
    _starting.set(None)
    _this_send.set(None)
    with _spend_lock:
        _spent_approvals.clear()
