"""Print-outcome lifecycle: open at start, record at end, reconcile on reconnect.

Records print outcomes without relying on an agent to call
``record_print_outcome``:

1. :func:`open_pending_outcome`, called from
   ``PrinterAdapter.start_print``, writes the outcome row at print START
   with ``outcome='pending'``.
2. :func:`fire_terminal_state_hook` resolves the pending row when a live
   process sees the ending.  An ending the printer named (a finish, a
   failure, a cancel) or Kiln asked for is ``determined_by='observed'``;
   a printer that merely goes idle names no ending, and is recorded as
   ``unknown`` unless its own progress reading shows the job complete
   (a success, ``determined_by='inferred'``).  Idempotent per job.
3. :func:`reconcile_pending_outcomes`, called once per adapter
   connection, settles pending rows: a matching terminal state resolves
   to success/failed (``determined_by='inferred'``); a printer that is
   merely idle with the job gone resolves to ``unknown``, never to
   success.  Unknown rows are surfaced to the user to settle
   (``determined_by='user_reported'``).

An ending is said only on evidence: the printer's own word, a fault code
present at the end, a stop Kiln asked for, or a reading that shows the job
complete.  With none of those the row says ``unknown``.

Any adapter may call :func:`fire_terminal_state_hook` from its
state-change path; :func:`cancel_print` in the public server also fires
it so a user cancel is recorded at once.

Outcome inference
-----------------
The ``gcode_state`` / ``print_error`` pair maps to outcomes as:

==========================  ==========  =====================
previous state              new         outcome
==========================  ==========  =====================
printing / paused / busy    finish      success
printing / paused / busy    completed   success
printing / paused / busy    failed      failed
printing / paused / busy    cancelled   cancelled
printing / paused / busy    idle(*)     cancelled with a live
                                         intent; failed with a
                                         fault code; success
                                         (inferred) at 100%;
                                         else unknown (*)
anything                    anything    (no record, not a
                                         terminal-after-active
                                         transition)
==========================  ==========  =====================

Two vocabularies arrive here: a printer's raw firmware state, and
``JobResult`` (``completed`` / ``cancelled`` / ``failed``) or the
``PrinterStatus`` value from every adapter's polled path.

(*) The bare ``idle`` row is used only when the printer names no
ending.  There, an idle reads as a cancel only when Kiln registered the
intent shortly before (:func:`register_cancel_intent`, from the
``cancel_print`` tool), or the job was already ``cancelling``.  A fault
code present at the idle reads as ``failed``.  A progress reading at 100%
reads as a success Kiln reasoned and did not see.  Anything else is
``unknown``: a cancel pressed on the printer's own screen, a stop in the
start routine and a finished print all look the same from here, and the
person holding the part is asked.  An adapter that names the ending
reports it outright.

Upsert semantics
----------------
``record_print_outcome`` is extended with ``auto_recorded: bool =
False``.  When True, the row is inserted with the ``auto_recorded``
flag set, but a second call with the same ``job_id`` and
``auto_recorded=False`` (agent-curated) UPDATES the existing row
rather than inserting a duplicate.  Agents can always refine an
auto-recorded outcome with quality_grade, notes, or a corrected
outcome.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Any

from kiln.failure_vocabulary import UNNAMED_CAUSE
from kiln.printers.bambu_pauses import names_a_cancel, pause_named_by

_logger = logging.getLogger(__name__)

# Debounce window for firmware state flicker: a brief idle during a
# pause or resume is not recorded as an ending.
_TERMINAL_STATE_DEBOUNCE_S: float = 2.5

# Cancel intent TTL: after register_cancel_intent(), the next idle
# transition within this window is classified as a cancel.
_CANCEL_INTENT_TTL_S: float = 5.0

# Age bound for the DURABLE half of the same intent (see _HookState).
# ``clear_cancel_intent`` drops the intent when a new print starts on the
# printer; this bound limits how long an unobserved intent can sit when
# no next print comes.
_CANCEL_INTENT_MAX_AGE_S: float = 120.0

#: ``settings`` key holding one printer's durable cancel intent.
_CANCEL_INTENT_KEY = "cancel_intent:{}"

# Which state values count as "actively printing" (a transition OUT of
# one into a terminal state is the trigger).  Callers ``.lower()`` before
# passing in.  Both firmware state values and the normalized
# ``PrinterStatus`` values ("printing" / "cancelling") read as active.
_ACTIVE_STATES: frozenset[str] = frozenset({
    "running",
    "pause",
    "paused",
    "prepare",
    "slicing",
    "init",
    "busy",
    "printing",    # normalized PrinterStatus vocabulary
    "cancelling",  # a cancel in flight is still an active job
})

# States that mean "the print finished cleanly": firmware "finish" and
# ``JobResult.COMPLETED``.
_FINISH_STATES: frozenset[str] = frozenset({"finish", "completed"})

# States that mean "the print failed": firmware "failed", the normalized
# PrinterStatus "error", and ``JobResult.FAILED``.
_FAILED_STATES: frozenset[str] = frozenset({"failed", "error"})

# ``JobResult.CANCELLED``: a print the machine says ENDED without
# completing.  Distinct from the ACTIVE "cancelling", a cancel still in
# flight.
_CANCELLED_STATES: frozenset[str] = frozenset({"cancelled"})

# Neutral idle: finished, cancelled, or startup.  Used only for firmware
# that names no ending.
_IDLE_STATES: frozenset[str] = frozenset({"idle"})

# The printer's own start routine: heating, homing, leveling.  A job that
# ends from one of these with no progress reading laid no plastic.
_START_ROUTINE_STATES: frozenset[str] = frozenset({"prepare", "slicing", "init"})

# Readings that say nothing about a job: the printer could not be reached
# or read.  Nothing is settled on one of these.
_NO_READING_STATES: frozenset[str] = frozenset(
    {"offline", "unknown", "stale", "unauthorized", "connection_limit"}
)

#: The note on a row whose ending the printer did not name.
_UNNAMED_ENDING_NOTE = (
    "the printer stopped printing and did not say how the print ended; "
    "ask the person, who has the part"
)
_CANCEL_BESIDE_A_FAULT_NOTE = (
    "the printer said the print was canceled while it was showing a fault, so "
    "whether a person or the fault ended it is not known; ask the person"
)


def _write_durable_cancel_intent(printer: str, at: float) -> None:
    """Record the intent where another PROCESS can find it.  Never raises."""
    try:
        from kiln.persistence import get_db

        get_db().set_setting(_CANCEL_INTENT_KEY.format(printer), repr(float(at)))
    except Exception as exc:  # noqa: BLE001 — telemetry never blocks a cancel
        _logger.debug("durable cancel intent write failed: %s", exc)


def _durable_intent_live(raw: Any) -> bool:
    """Is a stored wall-clock intent stamp inside its age bound?  A stamp in the future reads as no intent."""
    if not raw:
        return False
    age = time.time() - float(raw)
    return 0 <= age <= _CANCEL_INTENT_MAX_AGE_S


def _consume_durable_cancel_intent(printer: str) -> bool:
    """Read-and-clear the durable intent.  ``True`` only if one was live.

    Never raises: a database that will not answer must cost a print its
    label, never its recording.
    """
    key = _CANCEL_INTENT_KEY.format(printer)
    try:
        from kiln.persistence import get_db

        db = get_db()
        raw = db.get_setting(key)
        if not raw:
            return False
        # Cleared by overwrite — one row per printer, reused, never grows.
        db.set_setting(key, "")
        return _durable_intent_live(raw)
    except Exception as exc:  # noqa: BLE001
        _logger.debug("durable cancel intent read failed: %s", exc)
        return False


def _peek_durable_cancel_intent(printer: str) -> bool:
    """Is a durable intent live?  Reads without clearing.  Never raises."""
    try:
        from kiln.persistence import get_db

        return _durable_intent_live(get_db().get_setting(_CANCEL_INTENT_KEY.format(printer)))
    except Exception as exc:  # noqa: BLE001
        _logger.debug("durable cancel intent peek failed: %s", exc)
        return False


class _HookState:
    """Thread-safe state the hook needs: debouncing, cancel intents,
    and the "did we already record this job_id" idempotency ledger.
    Single process-wide instance; callers don't touch this directly.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # printer_name -> {"prev_state": str, "read_at": float}; read_at is
        # when the filed reading was TAKEN (time.monotonic), see advance().
        self._prev_by_printer: dict[str, dict[str, Any]] = {}
        # printer_name -> timestamp of most recent register_cancel_intent
        self._cancel_intents: dict[str, float] = {}
        # (printer_name, job_id) -> True once we've auto-recorded this job
        # Prevents double-recording if the hook fires multiple times
        # for the same terminal transition (e.g. MQTT retry).
        self._recorded: set[tuple[str, str]] = set()

    def previous_state(self, printer: str) -> str | None:
        with self._lock:
            entry = self._prev_by_printer.get(printer)
            if entry is None:
                return None
            return entry.get("prev_state")

    def advance(
        self, printer: str, state: str, read_at: float
    ) -> tuple[bool, str | None]:
        """File *state* unless the table already holds a later reading.

        Returns ``(filed, previous)``.  The check and the write share one
        lock, so two doors filing at once cannot both see the same previous
        state and both find the same edge in it.
        """
        with self._lock:
            entry = self._prev_by_printer.get(printer)
            if entry is not None and read_at < entry["read_at"]:
                return False, entry.get("prev_state")
            self._prev_by_printer[printer] = {"prev_state": state, "read_at": read_at}
            return True, None if entry is None else entry.get("prev_state")

    def register_cancel_intent(self, printer: str) -> None:
        with self._lock:
            self._cancel_intents[printer] = time.monotonic()
        _write_durable_cancel_intent(printer, time.time())

    def consume_cancel_intent(self, printer: str) -> bool:
        """Return True and clear the intent if a cancel was registered
        recently; else False.  Single-consumer — the first terminal
        transition after a cancel claims the intent.

        Checks memory first and the durable record second, and clears BOTH
        either way, so an intent filed by another process is found.
        """
        with self._lock:
            ts = self._cancel_intents.pop(printer, None)
        in_memory = ts is not None and time.monotonic() - ts <= _CANCEL_INTENT_TTL_S
        durable = _consume_durable_cancel_intent(printer)
        return in_memory or durable

    def cancel_intent_pending(self, printer: str) -> bool:
        """What :meth:`consume_cancel_intent` would answer now, spending nothing."""
        with self._lock:
            ts = self._cancel_intents.get(printer)
        if ts is not None and time.monotonic() - ts <= _CANCEL_INTENT_TTL_S:
            return True
        return _peek_durable_cancel_intent(printer)

    def clear_cancel_intent(self, printer: str) -> None:
        """Drop any intent without consuming it as an answer."""
        with self._lock:
            self._cancel_intents.pop(printer, None)
        _consume_durable_cancel_intent(printer)

    def forget_recorded(self, printer: str) -> None:
        """A new print began on *printer*: forget its earlier recorded endings,
        so a reprint of the same file is recorded too."""
        with self._lock:
            self._recorded = {key for key in self._recorded if key[0] != printer}

    def mark_recorded(self, printer: str, job_id: str) -> bool:
        """Return True if this is the first recording for (printer,
        job_id); False if we've already recorded this terminal event.
        Call SITE must skip the record when False is returned."""
        with self._lock:
            key = (printer, job_id)
            if key in self._recorded:
                return False
            self._recorded.add(key)
            return True


_HOOK_STATE = _HookState()


def register_cancel_intent(printer_name: str) -> None:
    """Record that the next ending on ``printer_name`` was ASKED for.

    Prefer :func:`note_cancel_requested`, which takes the adapter and so
    cannot file the intent under a name the reader will not look up.  This
    remains for callers holding only a name.

    The next idle transition for that printer is then classified as a
    cancelled outcome.
    """
    _HOOK_STATE.register_cancel_intent(printer_name)


def note_cancel_requested(adapter: Any) -> None:
    """THE call for any path that deliberately ends a running print.

    The intent is filed under :func:`~kiln.printers.base.outcome_printer_name`,
    the name the lifecycle looks it up under when the ending arrives.
    Every deliberate stop calls it: the cancel tool, a cancel from the CLI,
    a stop the health monitor orders, a watchdog's emergency stop.

    Never raises: a print must always be stoppable.
    """
    try:
        from kiln.printers.base import outcome_printer_name

        _HOOK_STATE.register_cancel_intent(outcome_printer_name(adapter))
    except Exception as exc:  # noqa: BLE001
        _logger.debug("note_cancel_requested failed (non-fatal): %s", exc)


def clear_cancel_intent(printer_name: str) -> None:
    """Forget any pending intent — a NEW print is starting on this printer.

    Never raises.
    """
    try:
        _HOOK_STATE.clear_cancel_intent(printer_name)
    except Exception as exc:  # noqa: BLE001
        _logger.debug("clear_cancel_intent failed (non-fatal): %s", exc)


def cancel_intent_pending(printer_name: str) -> bool:
    """Is a stop Kiln asked for still in flight on ``printer_name``?

    The read half of :func:`register_cancel_intent`: answers what the next
    terminal transition would, and spends nothing.  For a caller that must
    not mistake the tail of a deliberate stop for a fault of its own.

    Never raises; an unreadable record reads as no stop in flight.
    """
    try:
        return _HOOK_STATE.cancel_intent_pending(printer_name)
    except Exception as exc:  # noqa: BLE001
        _logger.debug("cancel_intent_pending failed (non-fatal): %s", exc)
        return False


def _mode_named_by(print_error_code: int, *, wait: bool) -> str | None:
    """The failure mode Kiln's reading of a firmware error code names, or
    ``None`` (:func:`kiln._pro_fault_bridge.failure_mode_of`).  Never raises."""
    try:
        from kiln._pro_fault_bridge import failure_mode_of
        from kiln.printers.base import format_error_code

        shown = format_error_code(print_error_code)
        return failure_mode_of(shown, kind="print_error", wait=wait) if shown else None
    except Exception as exc:  # noqa: BLE001 -- a reading never costs a record
        _logger.debug("failure mode not read for code %s: %s", print_error_code, exc)
        return None


def _failure_mode_from_code(print_error_code: int) -> str:
    """The canonical failure_mode a firmware error code is recorded under.

    Only a code that says a mode outright gives one; every other code gives
    "other", and so does one whose reading has not reached this computer.
    Never waits: an ending is recorded on the printer's own message thread.
    The code itself is kept on the record, and the operator can refine via a
    manual record_print_outcome call with a specific failure_mode.
    """
    return _mode_named_by(print_error_code, wait=False) or UNNAMED_CAUSE


def _name_failure_soon(row_id: Any, print_error_code: int) -> None:
    """Fill in the mode of a failure just recorded as "other", when the
    reading of its code arrives.

    On a thread of its own, so no record waits for it.  The wait is a few
    seconds at most and the thread is not a daemon, so a process about to end
    finishes it.  Never raises.
    """
    if not print_error_code or isinstance(row_id, bool) or not isinstance(row_id, int):
        return
    try:
        from kiln.persistence import get_db

        threading.Thread(
            target=name_failure, args=(get_db(), row_id, print_error_code), name="kiln-failure-mode", daemon=False,
        ).start()
    except Exception as exc:  # noqa: BLE001 -- the record stands as it is
        _logger.debug("failure mode not asked for on row %s: %s", row_id, exc)


def name_failure(db: Any, row_id: int, print_error_code: int) -> None:
    """Give the reading of *print_error_code* its few seconds to arrive, and
    write the mode it names on row *row_id*, recorded as "other".  Never
    raises."""
    mode = _mode_named_by(print_error_code, wait=True)
    if mode is None:
        return
    try:
        if db.name_failure(row_id, mode, print_error=print_error_code):
            _logger.info("auto_record_hook: row %s names its failure: %r", row_id, mode)
    except Exception as exc:  # noqa: BLE001 -- the record stands as it is
        _logger.debug("failure mode not written on row %s: %s", row_id, exc)


def _infer_outcome(
    new_state: str,
    print_error_code: int,
    printer_name: str,
    *,
    fault_beside: bool = False,
) -> tuple[str, str | None] | None:
    """Map a printer state + print_error_code to (outcome,
    failure_mode).  Returns ``None`` when the new state isn't a
    terminal transition we should record.

    :param new_state: Lower-cased ``gcode_state`` after transition.
    :param print_error_code: Firmware-reported HMS code (0 = none).
    :param printer_name: For cancel-intent lookup.
    :param fault_beside: Whether a fault was showing as the print ended.
    :returns: ``("success", None)``, ``("failed", <mode>)``,
        ``("cancelled", None)``, ``("unknown", None)`` for an idle that
        names no ending or a cancel with a fault beside it, or ``None`` if
        not a terminal transition.
    """
    state = new_state.lower().strip()
    # Every terminal transition spends the intent, including the ones that
    # do not need it to classify.
    if state in _FAILED_STATES:
        # A stop Kiln asked for is recorded as "cancelled", never as a
        # machine failure.  A monitor that diagnosed a real failure refines
        # the row through record_print_outcome.
        if _HOOK_STATE.consume_cancel_intent(printer_name):
            return ("cancelled", None)
        if names_a_cancel(print_error_code):
            return ("unknown" if fault_beside else "cancelled", None)
        return ("failed", _failure_mode_from_code(print_error_code))
    if state in _FINISH_STATES:
        _HOOK_STATE.consume_cancel_intent(printer_name)
        return ("success", None)
    if state in _CANCELLED_STATES:
        # The machine said the job ended without completing: cancelled,
        # with or without a cancel intent.
        _HOOK_STATE.consume_cancel_intent(printer_name)
        return ("cancelled", None)
    if state in _IDLE_STATES:
        # The printer named no ending.  A stop Kiln asked for is a cancel;
        # a fault code still showing is a failure; anything else is not
        # known from the state alone.
        if _HOOK_STATE.consume_cancel_intent(printer_name):
            return ("cancelled", None)
        if names_a_cancel(print_error_code):
            return ("unknown" if fault_beside else "cancelled", None)
        # A code that only names a pause (a door open) is no failure.
        if int(print_error_code or 0) and pause_named_by(int(print_error_code)) is None:
            return ("failed", _failure_mode_from_code(print_error_code))
        return ("unknown", None)
    return None


def _reading_at_end(job: Any) -> tuple[float | None, int | None]:
    """``(share complete 0..1, layer)`` from the printer's reading at the
    ending, each ``None`` when it gave none."""
    if job is None:
        return None, None
    try:
        from kiln.print_evidence import progress_reading

        return progress_reading(job)
    except Exception:  # noqa: BLE001 -- a reading that cannot be read is no reading
        return None, None


def _reached_plastic(prev_state: str, outcome: str, job: Any) -> bool | None:
    """Whether plastic was laid before this ending: ``True`` for a layer or
    a share of the job done (or a job that finished), ``False`` for a stop
    in the printer's start routine or at layer zero with nothing done,
    ``None`` when the readings cannot say."""
    share, layer = _reading_at_end(job)
    if outcome == "success" or (layer is not None and layer >= 1) or (share is not None and share > 0):
        return True
    if prev_state in _START_ROUTINE_STATES:
        return False
    if layer == 0 and share == 0.0:
        return False
    return None


def ending_is_a_finish(new_state: Any) -> bool:
    """Whether the printer itself said the job finished: a finish word, never
    a bare idle."""
    return str(getattr(new_state, "value", new_state) or "").lower().strip() in _FINISH_STATES


def no_reading(state: Any) -> bool:
    """Whether *state* is a reading that says nothing about a job: the
    printer could not be reached or read."""
    return str(getattr(state, "value", state) or "").lower().strip() in _NO_READING_STATES


def job_on_printer(printer_name: str) -> bool:
    """Whether the last state this process filed for *printer_name*
    (:func:`observe_state`) shows a job on the printer: printing, paused, or
    getting ready to print.  ``False`` when none was filed."""
    filed = _HOOK_STATE.previous_state(printer_name)
    return bool(filed) and str(filed).lower().strip() in _ACTIVE_STATES


def is_terminal_transition(prev_state: str | None, new_state: str | None) -> bool:
    """Cheap predicate: could this edge produce an outcome record?

    Callers that must pay for job identity (a ``get_job()`` network round
    trip) before firing use this to skip the cost on benign transitions.
    """
    if not prev_state or not new_state:
        return False
    prev = prev_state.lower().strip()
    new = new_state.lower().strip()
    return prev in _ACTIVE_STATES and (
        new in _FINISH_STATES
        or new in _FAILED_STATES
        or new in _CANCELLED_STATES
        or new in _IDLE_STATES
    )


def fire_terminal_state_hook(
    *,
    prev_state: str | None,
    new_state: str,
    print_error_code: int,
    printer_name: str,
    job_id: str,
    file_name: str | None = None,
    material_type: str | None = None,
    job: Any = None,
    fault_beside: bool = False,
) -> dict[str, Any] | None:
    """Fire the auto-record hook if ``(prev_state, new_state)`` is a
    terminal transition from an actively-printing state.

    Idempotent per (printer_name, job_id): the first call for a given
    pair records; subsequent calls return ``None`` (already recorded).

    *job* is the printer's progress reading at the ending (a
    :class:`kiln.printers.base.JobProgress`), when the caller has one.  It
    is the only thing that turns an idle naming no ending into a success,
    and it says whether any plastic was laid.  *fault_beside* is whether a
    fault was showing as the print ended, which leaves a cancel unexplained.

    :returns: The structured record payload on first call, or None
        when the transition isn't a terminal-after-active edge or when
        this (printer, job_id) was already auto-recorded.
    """
    if not prev_state or not job_id:
        return None
    from kiln.print_keeping import keeps

    if not keeps(printer_name, file_name or job_id):
        return None

    prev_lc = prev_state.lower().strip()
    new_lc = new_state.lower().strip()

    # Only record transitions FROM active states TO terminal states.
    # Idle→idle, idle→busy, busy→idle (on boot) all no-op.
    if prev_lc not in _ACTIVE_STATES:
        return None

    outcome_info = _infer_outcome(new_lc, print_error_code, printer_name, fault_beside=fault_beside)
    if outcome_info is None:
        return None

    # Idempotency gate: a replayed terminal transition is not recorded twice.
    if not _HOOK_STATE.mark_recorded(printer_name, job_id):
        return None

    outcome, failure_mode = outcome_info
    determined_by = "observed"

    if outcome == "unknown":
        if prev_lc == "cancelling":
            # A job that was CANCELLING and then settled was cancelled, with
            # or without a registered intent.
            outcome = "cancelled"
        elif new_lc in _IDLE_STATES and (_reading_at_end(job)[0] or 0.0) >= 1.0:
            # The printer's own reading shows the whole job done: a success
            # Kiln reasoned from that reading, not one the printer named.
            outcome, determined_by = "success", "inferred"

    from kiln.print_links import link_soon

    reached = _reached_plastic(prev_lc, outcome, job)
    reached_written = _note_reached_plastic(printer_name, file_name or job_id, reached)

    if outcome == "unknown":
        result = _record_unnamed_ending(
            printer_name=printer_name, job_id=job_id, file_name=file_name,
            material_type=material_type, prev_state=prev_lc,
            print_error=print_error_code if names_a_cancel(print_error_code) else 0,
        )
        if result is not None and not reached_written:
            _note_reached_plastic(printer_name, file_name or job_id, reached, settled=True)
        link_soon()
        return result

    # Lazy import to avoid an import cycle at module load.
    try:
        from kiln.plugins.learning_tools import record_print_outcome
    except Exception as exc:  # pragma: no cover
        _logger.warning(
            "auto_record_hook: record_print_outcome unavailable: %s", exc,
        )
        return None

    kwargs: dict[str, Any] = {
        "job_id": job_id,
        "outcome": outcome,
        "printer_name": printer_name,
        "auto_recorded": True,
        # ``observed``: a live process watched the printer name this ending.
        # ``inferred``: reasoned from the reading at an idle that named none.
        "determined_by": determined_by,
        "notes": (
            f"auto-recorded on terminal state transition "
            f"({prev_lc!r} → {new_lc!r}, print_error={print_error_code})"
        ),
        # Kept whatever the outcome word is: the code is evidence, and a
        # cancel keeps it while withholding a failure_mode.
        "print_error": print_error_code,
    }
    if file_name is not None:
        kwargs["file_name"] = file_name
    if material_type is not None:
        kwargs["material_type"] = material_type
    if failure_mode is not None:
        kwargs["failure_mode"] = failure_mode

    try:
        result = record_print_outcome(**kwargs)
    except Exception as exc:  # pragma: no cover
        _logger.warning(
            "auto_record_hook: record_print_outcome raised: %s", exc,
        )
        return None

    if not reached_written:
        _note_reached_plastic(printer_name, file_name or job_id, reached, settled=True)
    if failure_mode == UNNAMED_CAUSE and isinstance(result, dict):
        _name_failure_soon(result.get("outcome_id"), print_error_code)
    link_soon()

    _logger.info(
        "auto_record_hook: recorded outcome=%r for job_id=%r "
        "printer=%r (prev=%r→new=%r, hms=%s, failure_mode=%r)",
        outcome, job_id, printer_name, prev_lc, new_lc,
        print_error_code, failure_mode,
    )
    return result if isinstance(result, dict) else {"raw": result}


def note_plastic_for_settled(
    printer_name: str, row: dict[str, Any], prev_state: str | None, job: Any,
) -> None:
    """Write whether plastic was laid onto *row*, a row an ending just
    settled, from the state the printer left and its reading at the end.
    Never raises."""
    reached = _reached_plastic((prev_state or "").lower().strip(), str(row.get("outcome") or ""), job)
    _note_reached_plastic(printer_name, row.get("job_id"), reached, settled=True)


def _note_reached_plastic(
    printer_name: str, job_label: str | None, reached: bool | None, *, settled: bool = False,
) -> bool:
    """Write *reached* onto the row this ending belongs to; ``True`` when a
    row took it or there is nothing to write.  Never raises."""
    if reached is None:
        return True
    try:
        from kiln.persistence import get_db

        return bool(get_db().record_reached_plastic(printer_name, job_label, reached, settled=settled))
    except Exception as exc:  # noqa: BLE001 -- bookkeeping never affects a record
        _logger.debug("reached-plastic not written for %r: %s", job_label, exc)
        return False


def _record_unnamed_ending(
    *,
    printer_name: str,
    job_id: str,
    file_name: str | None,
    material_type: str | None,
    prev_state: str,
    print_error: int = 0,
) -> dict[str, Any] | None:
    """Record an ending the printer did not name as ``unknown``; a cancel
    beside a fault (*print_error* names it) is one, and keeps its code.

    Written straight to the store: ``unknown`` is not a word a caller of the
    record tool may say.  The row keeps the time the printer was seen to
    stop.  Never raises.
    """
    row: dict[str, Any] = {
        "job_id": job_id,
        "printer_name": printer_name,
        "outcome": "unknown",
        "agent_id": "auto",
        "determined_by": "inferred",
        "notes": _CANCEL_BESIDE_A_FAULT_NOTE if print_error else _UNNAMED_ENDING_NOTE,
        "ended_at": time.time(),
    }
    if print_error:
        row["print_error"] = print_error
    if file_name is not None:
        row["file_name"] = file_name
    if material_type is not None:
        row["material_type"] = material_type
    try:
        from kiln.persistence import get_db

        get_db().save_print_outcome(row)
    except Exception as exc:  # noqa: BLE001 -- a record never breaks a status read
        _logger.debug("auto_record_hook: unnamed ending not recorded for %r: %s", job_id, exc)
        return None
    _logger.info(
        "auto_record_hook: recorded outcome='unknown' for job_id=%r printer=%r (prev=%r, idle named no ending)",
        job_id, printer_name, prev_state,
    )
    return {"success": True, "recorded": True, "job_id": job_id, "outcome": "unknown", "determined_by": "inferred"}


def observe_state(
    printer_name: str, current_state: str, *, read_at: float | None = None, adapter: Any = None
) -> str | None:
    """Track the previous state for ``printer_name`` and return it.

    Call from the adapter's state-update path BEFORE mutating its
    cached state.  The returned value is the caller's previous-state
    argument to :func:`fire_terminal_state_hook`.

    Watching a printer ENTER an active state retires any pending cancel
    intent and its recorded endings, for prints started anywhere, the
    printer's own screen included.  Watching a printer LEAVE a job is
    announced through :func:`kiln.printers.base.fire_print_ended_hooks`.
    Both read the edge from this one table.

    ``read_at`` is when the reading was TAKEN, on ``time.monotonic()``; a
    door filing what it has just received leaves it out.  A reading older
    than the one the table holds changes nothing (no write, no clear, no
    announcement) and reports no previous state.

    The record of where the print has got to (:mod:`kiln.print_progress`)
    is told about an ending here: removed for a finish the printer named,
    and marked as a stop Kiln saw for a printer that went dark or stopped
    without one.  *adapter*, when the filing door has it, names the machine.
    """
    taken = time.monotonic() if read_at is None else read_at
    filed, prev = _HOOK_STATE.advance(printer_name, current_state, taken)
    if not filed:
        return None
    # Cheap string checks first: the clear touches durable storage.
    if (
        current_state
        and current_state.lower().strip() in _ACTIVE_STATES
        and (prev or "").lower().strip() not in _ACTIVE_STATES
    ):
        clear_cancel_intent(printer_name)
        _HOOK_STATE.forget_recorded(printer_name)
    printer = adapter if adapter is not None else printer_name
    if is_terminal_transition(prev, current_state):
        _announce_print_ended(printer_name)
        if ending_is_a_finish(current_state):
            _forget_progress(printer)
    if stopped_without_finishing(prev, current_state):
        # When the reading was taken, on the wall clock the record keeps.
        _progress_stop_seen(printer, time.time() - max(0.0, time.monotonic() - taken))
    return prev


#: Readings that say the printer went dark: it cannot be reached, or its own
#: readings stopped coming.
_DARK_STATES: frozenset[str] = frozenset({"offline", "stale"})


def stopped_without_finishing(prev_state: str | None, new_state: str | None) -> bool:
    """Whether a printer that had a job on it went dark or stopped without a
    finish it named: offline or silent, a fault, a cancel, or an idle that
    names no ending."""
    if not prev_state or not new_state:
        return False
    prev, new = prev_state.lower().strip(), new_state.lower().strip()
    if prev not in _ACTIVE_STATES or new in _ACTIVE_STATES or new in _FINISH_STATES:
        return False
    return new in _DARK_STATES or new in _FAILED_STATES or new in _CANCELLED_STATES or new in _IDLE_STATES


def _forget_progress(printer: Any) -> None:
    """The printer said its print finished: where it had got to is no longer
    kept (:mod:`kiln.print_progress`).  Only a finish the printer named does
    this.  Never raises into a read."""
    try:
        from kiln.print_progress import clear

        clear(printer)
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks a status read
        _logger.debug("print progress not cleared for %r", printer, exc_info=True)


def _progress_stop_seen(printer: Any, read_at: float) -> None:
    """The printer went dark or stopped without a finish, seen in a reading
    taken at *read_at* (wall clock): the record of where its print had got
    to says Kiln saw it stop, when Kiln was watching right up to it.  Never
    raises into a read."""
    try:
        from kiln.print_progress import stopped

        stopped(printer, read_at=read_at)
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks a status read
        _logger.debug("print progress stop not noted for %r", printer, exc_info=True)


def _announce_print_ended(printer_name: str) -> None:
    """Tell the print-ended hooks about *printer_name*; never raise into a read.

    A print the person asked not to keep has its start record deleted here
    first (:func:`kiln.print_keeping.print_ended`)."""
    try:
        from kiln.print_keeping import print_ended

        print_ended(printer_name)
    except Exception:  # noqa: BLE001 — a cleanup never breaks a status read
        _logger.debug("print-not-kept cleanup failed for %r", printer_name, exc_info=True)
    try:
        from kiln.printers.base import fire_print_ended_hooks

        fire_print_ended_hooks(printer_name)
    except Exception:  # noqa: BLE001 — an announcement never breaks a status read
        _logger.debug(
            "print-ended announcement failed for %r", printer_name, exc_info=True
        )


def open_pending_outcome(
    printer_name: str,
    file_name: str | None,
    material_type: str | None = None,
    identity: dict[str, Any] | None = None,
) -> str | None:
    """Open a ``pending`` outcome row the moment a print starts.

    Called from ``PrinterAdapter.start_print``, so every print Kiln
    initiates leaves a row.  The job id is synthetic; the resolution paths
    match by printer + file and adopt the real id.  Never raises.

    *identity* is what the start knows that no later reader can recover:
    the version and design the file came from, the machine's fingerprint
    and model, the nozzle in it (see ``print_identity_at_start``).

    *material_type* is the filament the start commanded.  When it named
    none, the row takes the filament the sliced file names
    (:func:`kiln._pro_goal_material_bridge.material_printed`).

    :returns: The synthetic job id, or ``None`` when nothing was opened.
    """
    try:
        from kiln.persistence import get_db

        try:
            from kiln._pro_goal_material_bridge import material_printed

            material_type = material_printed(file_name or "", material_type) or None
        except Exception:  # noqa: BLE001 -- a filament nobody can name stays blank
            _logger.debug("start material not read", exc_info=True)
        job_id = f"start:{(printer_name or '').strip()[:64]}:{int(time.time() * 1000)}"
        row_id = get_db().open_pending_outcome(
            job_id=job_id,
            printer_name=printer_name,
            file_name=file_name,
            material_type=material_type,
            identity=identity,
        )
        if row_id is not None and identity and identity.get("lineage_id"):
            get_db().set_outcome_part(job_id, identity.get("lineage_id"), identity.get("part_source"))
        if row_id is not None and identity and identity.get("start_event_id"):
            get_db().set_outcome_start_event(job_id, identity["start_event_id"])
        if row_id is not None and (account := _account_told(file_name, identity)):
            get_db().set_outcome_account(job_id, account)
        if row_id is not None and identity and identity.get("version_id"):
            # What this print will owe the person once it comes out, asked
            # now so it is in hand the moment it finishes.
            from kiln.after_print_question import ask_at_start

            ask_at_start(row_id, identity.get("version_id"), material_type)
        return job_id if row_id is not None else None
    except Exception as exc:
        _logger.debug("open_pending_outcome failed (non-fatal): %s", exc)
        return None


def _account_told(file_name: str | None, identity: dict[str, Any] | None) -> str:
    """The account the print starting now reports its ending to, as the code
    its row keeps (:func:`kiln.auth_session.account_code_on_file`): the one
    this computer is signed in to, or ``""`` when nobody is.

    :data:`kiln.persistence.KilnDB.TOLD_TO_NOBODY` for a print of a design
    locked to this computer whose row does not name the design, so nothing
    later mistakes it for a print of no design.  One whose row names it, and
    one whose design could not be read just now, are judged when the row is
    sent (:mod:`kiln.outcome_courier`).  Never raises."""
    from kiln.persistence import KilnDB

    try:
        from kiln.auth_session import account_code_on_file
        from kiln.outcome_courier import locked_here

        row = {**(identity or {}), "file_name": file_name}
        if not (row.get("version_id") or row.get("design_id")) and locked_here(row):
            return KilnDB.TOLD_TO_NOBODY
        return account_code_on_file()
    except Exception:  # noqa: BLE001 -- a print is told to nobody rather than to a guess
        _logger.debug("the account a print reports to was not read", exc_info=True)
        return KilnDB.TOLD_TO_NOBODY


def _saved_version_of(file_name: str | None, part: dict[str, Any], *, by_name: bool = False) -> dict[str, Any]:
    """The saved version *file_name* is a print of, by this computer's own
    records; ``{}`` when they cannot say so for certain.

    *part* is what the file is a print of (:func:`kiln.print_lineage.resolve`):
    the record of its slice, which keeps the hash the model had when it was
    sliced, or for a file nobody here sliced its own hash.  A record found by
    the file's name alone names no version, unless *by_name* asks for the one
    that name was last sliced from.  Which version holds those bytes,
    and which version a moved or changed copy came from, is
    :mod:`kiln.held_versions`' one answer, never a file name.  This is what
    lets a reprint, a retry or a print started any other way land on the
    version it really printed.
    """
    from kiln import held_versions

    if part.get("matched_by") == "name" and not by_name:
        return {}
    shas = [part[key] for key in ("model_sha256", "part_sha256") if part.get(key)]
    if not shas and part.get("file_sha256"):
        shas = [part["file_sha256"]]
    paths = _models_in_ledger(file_name)
    for sha in shas:
        found = held_versions.traced([sha], paths=paths, settle=True)
        if found:
            return found
    return {}


def _models_in_ledger(file_name: str | None) -> list[str]:
    """The model files the slice ledger says *file_name* was sliced from
    (:func:`kiln.monitor_twin.sliced_entry_for`), leaving out any written
    since that slice."""
    if not file_name:
        return []
    from datetime import datetime

    from kiln.monitor_twin import sliced_entry_for

    entry = sliced_entry_for(file_name) or {}
    try:
        sliced_at = datetime.fromisoformat(str(entry.get("at"))).timestamp()
    except ValueError:
        return []
    kept = []
    for path in (entry.get("input"), entry.get("source")):
        # A second of slack: some file systems keep whole seconds.
        if isinstance(path, str) and os.path.isfile(path) and os.stat(path).st_mtime <= sliced_at + 1.0:
            kept.append(path)
    return kept


def saved_version_of_print_file(file_path: str | None, *, by_name: bool = False) -> dict[str, Any]:
    """The kept design, and version when it is certain, that *file_path* is a
    print of: ``{"design_id", "version_id"}``, or ``{}``.

    The same identity the print's own row gets at its start
    (:func:`print_identity_at_start`), asked before or after the print.
    *by_name* is for a question asked of a name on the printer before its
    bytes are known, whose answer is never written down as what a print was.
    Never raises.
    """
    if not isinstance(file_path, str) or not file_path.strip():
        return {}
    try:
        from kiln import held_versions, print_lineage

        name = os.path.basename(file_path)
        sha = held_versions.file_sha256(file_path) if os.path.isfile(file_path) else None
        part = print_lineage.resolve(
            name, local_paths=[file_path] if sha else [], keep_foreign=False, printed_sha256=sha,
        )
        return _saved_version_of(name, part, by_name=by_name)
    except Exception:  # noqa: BLE001 -- identity never blocks a print
        _logger.debug("version of %r not resolved", file_path, exc_info=True)
        return {}


def version_of_print_file(file_path: str | None, *, by_name: bool = False) -> str | None:
    """The kept version *file_path* is a print of, or ``None``, for a door
    that chooses a machine for it.  Exactly one version or none: a design with
    two versions of one model names no version.  *by_name* as in
    :func:`saved_version_of_print_file`.  Never raises."""
    version_id = saved_version_of_print_file(file_path, by_name=by_name).get("version_id")
    return version_id if isinstance(version_id, str) and version_id else None


def _printed_file(adapter: Any, file_name: str | None) -> tuple[str | None, str | None]:
    """``(its sha256, a copy of it on this computer)`` for the file a start
    that just went ahead prints, each ``None`` when Kiln does not know."""
    from kiln import resume_provenance
    from kiln.gcode_objects import commands_sha256
    from kiln.printer_copy import kept_copy
    from kiln.printers.print_gate import read_back_sha256

    sent, held = resume_provenance.sent_on_record(adapter, file_name), read_back_sha256(file_name)
    source = resume_provenance.sent_file(adapter, file_name) if sent else None
    if held is None or held == sent:
        return sent, source
    copy = kept_copy(held, str(file_name))
    if source and copy and commands_sha256(source) == commands_sha256(copy):
        return sent, source
    return held, copy


def print_identity_at_start(
    adapter: Any, kwargs: dict[str, Any], file_name: str | None = None,
) -> dict[str, Any]:
    """What a print's row can know at the start, and never again this cheaply.

    The version, design and branch come from the CALLER (``version_id`` /
    ``design_id`` / ``branch_id`` in the start kwargs -- a print of a foreign
    file names none, and gets none).  The machine comes from the registry's
    fingerprint (serial, else address), the model from what the person
    declared, the nozzle from :func:`kiln.assumed_nozzle.assumed_nozzle`,
    which says which source answered.  Every piece is best-effort: a blank
    is a blank, never a guess, and nothing here can raise into a print.
    """
    out: dict[str, Any] = {}
    for key in ("version_id", "design_id", "branch_id"):
        value = kwargs.get(key)
        if isinstance(value, str) and value.strip():
            out[key] = value.strip()
    # Which part this file is a print of, by the one resolver
    # (kiln.print_lineage) and the bytes that print, or, for a file Kiln made
    # to carry on a print, that print's: the slice's record, a file with no
    # model behind it, or nothing.  A name alone is nobody's part.  Pinned to
    # this start, so the ending is answered by the same record.
    try:
        from kiln import approved_bytes, print_lineage, resume_provenance
        from kiln.printers.print_gate import _plate_number

        printed, copy = _printed_file(adapter, file_name)
        carries_on = resume_provenance.continuation_started(adapter, file_name)
        part = print_lineage.resolve(
            file_name, plate_number=_plate_number(kwargs or {}), printed_sha256=carries_on[1] if carries_on else printed,
            local_paths=[*([copy] if copy else []), *approved_bytes._local_files(str(file_name or ""), kwargs)],
        )
        if part.get("matched_by") in ("start", "name"):
            part = {}
        if part.get("lineage_id"):
            out["lineage_id"] = part["lineage_id"]
            out["part_source"] = part["part"]
        print_lineage.note_print_started(file_name, part.get("lineage_id"))
        # Nothing named the version: this computer's records say which saved
        # version the file is, exactly or not at all.
        if "version_id" not in out and "design_id" not in out:
            out.update(_saved_version_of(file_name, part))
    except Exception:  # noqa: BLE001 -- identity never blocks a print
        _logger.debug("print lineage not resolved at start", exc_info=True)
    # The row's id on the person's account, when the door that started the
    # print already opened it there (the connector's print_design): the
    # account and this row then name the same print from the start.
    sync_id = kwargs.get("account_sync_id")
    if isinstance(sync_id, str) and re.fullmatch(r"[0-9a-f]{32}", sync_id.strip()):
        out["account_sync_id"] = sync_id.strip()
    # The record Kiln's servers made for this start, when the yes it rests on
    # carries one: the ending then names the start it ends.
    try:
        from kiln.print_signoff import starting_event

        event_id = starting_event()
        if event_id:
            out["start_event_id"] = event_id
    except Exception:  # noqa: BLE001 -- identity never blocks a print
        pass
    try:
        from kiln.registry import stable_machine_fingerprint

        # The machine, or nothing: an adapter that fingerprints as its own
        # object id names no machine (stable_machine_fingerprint).
        fp = stable_machine_fingerprint(adapter)
        if fp:
            out["machine_fingerprint"] = fp
    except Exception:  # noqa: BLE001 -- identity never blocks a print
        pass
    try:
        declared = adapter.declared_printer_model()
        if declared:
            out["printer_model"] = str(declared)
    except Exception:  # noqa: BLE001
        pass
    try:
        from kiln.assumed_nozzle import _printer_setting_mm
        from kiln.printers.base import outcome_printer_name

        # The printer's OWN setting, read locally; blank when it has none.
        size, _working_with = _printer_setting_mm(outcome_printer_name(adapter))
        if size:
            out["nozzle_diameter_mm"] = float(size)
    except Exception:  # noqa: BLE001
        pass
    return out


def reconcile_pending_outcomes(
    *,
    printer_name: str,
    gcode_state: str,
    print_error_code: int = 0,
    current_job_label: str | None = None,
    legacy_printer_name: str | None = None,
    watched: bool = False,
    fault_beside: bool = False,
) -> list[dict[str, Any]]:
    """Settle pending outcome rows with what a reconnected printer can say.

    Runs once per adapter connection, and with *watched* true when a live
    process sees a printer that names no job leave its print: an ending the
    printer names is then ``determined_by='observed'``.  Each pending row
    resolves only as far as the printer's current state says:

    - the printer still shows a TERMINAL state for the matching job →
      ``success`` / ``failed`` (``determined_by='inferred'``), or
      ``cancelled`` when its code says so and no fault was showing with it
      (*fault_beside*);
    - the printer is actively printing → every pending row is left
      alone (the live terminal-state hook owns the ending);
    - the printer could not be reached or read → every pending row is
      left alone, for the next reading that can say something;
    - anything else (idle, job gone, a different job's remains) →
      ``unknown``, never success.  An unknown row is excluded from
      success-rate and proven-settings math and surfaced to the user to
      settle.

    *legacy_printer_name* also sweeps pending rows filed under an older
    name for the same machine.  They resolve by the same file-name match,
    except that a lone unlabelled legacy row never adopts a terminal
    state.

    :returns: The rows that were resolved (possibly empty).
    """
    state = (gcode_state or "").lower().strip()
    if not printer_name or state in _ACTIVE_STATES or state in _NO_READING_STATES:
        return []

    try:
        from kiln.persistence import _file_stem_token, get_db

        db = get_db()
        pending = db.list_print_outcomes(
            printer_name=printer_name, outcome="pending", limit=50,
        )
        legacy: list[dict[str, Any]] = []
        if legacy_printer_name and legacy_printer_name != printer_name:
            # Bounded and drained over successive connects, not all at once.
            legacy = db.list_print_outcomes(
                printer_name=legacy_printer_name, outcome="pending", limit=200,
            )
    except Exception as exc:
        _logger.debug("reconcile_pending_outcomes: DB unavailable: %s", exc)
        return []

    if not pending and not legacy:
        return []

    label_token = _file_stem_token(current_job_label)
    how = "seen as it ended" if watched else "resolved on reconnect"
    resolved: list[dict[str, Any]] = []
    rows = [(r, False) for r in pending] + [(r, True) for r in legacy]
    for row, is_legacy in rows:
        row_token = _file_stem_token(row.get("file_name"))
        # A terminal report counts only for the job it names: a file-stem
        # match, or a lone pending row with an unlabelled report.
        matches = bool(label_token) and label_token == row_token
        lone_unlabelled = (
            not is_legacy and not label_token and len(pending) == 1
        )

        outcome: str
        failure_mode: str | None = None
        # The error code is filed only when the printer's report is about
        # THIS job, never on the ``unknown`` fallback.
        row_error: int = 0
        if state in _FINISH_STATES and (matches or lone_unlabelled):
            outcome = "success"
            row_error = print_error_code
            note = f"{how}: printer reported this job finished cleanly"
        elif state in _FAILED_STATES and (matches or lone_unlabelled) and names_a_cancel(print_error_code):
            outcome = "unknown" if fault_beside else "cancelled"
            row_error = print_error_code
            note = f"{how}: " + (
                _CANCEL_BESIDE_A_FAULT_NOTE if fault_beside else "printer reported this job as canceled"
            )
        elif state in _FAILED_STATES and (matches or lone_unlabelled):
            outcome = "failed"
            failure_mode = _failure_mode_from_code(print_error_code)
            row_error = print_error_code
            note = (
                f"{how}: printer reported this job "
                f"in a failed state (print_error={print_error_code})"
            )
        elif state in _CANCELLED_STATES and (matches or lone_unlabelled):
            outcome = "cancelled"
            row_error = print_error_code
            note = f"{how}: printer reported this job as ended without completing"
        else:
            outcome = "unknown"
            note = (
                "print ended while Kiln was not watching; the printer's "
                "state on reconnect could not say how it went — ask the "
                "user, who has the part"
            )

        try:
            update: dict[str, Any] = {
                "job_id": row["job_id"],
                "printer_name": printer_name,
                "outcome": outcome,
                "agent_id": "auto",
                "determined_by": "observed" if watched and outcome != "unknown" else "inferred",
                "notes": note,
            }
            if failure_mode:
                update["failure_mode"] = failure_mode
            if row_error:
                update["print_error"] = row_error
            if watched:
                # Seen to stop now; a row settled on a later reconnect keeps
                # no ending time for a word the printer did not name.
                update["ended_at"] = time.time()
            row_id = db.save_print_outcome(update)
            if failure_mode == UNNAMED_CAUSE:
                _name_failure_soon(row_id, row_error)
            resolved.append({**row, "outcome": outcome, "notes": note})
            # Share a success or failure resolution with the community
            # pool; ``unknown`` contributes nothing.
            if outcome in ("success", "failed"):
                try:
                    from kiln import community_autofire

                    community_autofire.contribute_resolved_outcome(
                        outcome=outcome,
                        printer_file_name=row.get("file_name"),
                        job_id=row.get("job_id"),
                        printer_name=printer_name,
                        material=row.get("material_type"),
                        failure_mode=failure_mode,
                        print_error=row_error or None,
                    )
                except Exception:
                    _logger.debug(
                        "reconcile federation skipped (best-effort)",
                        exc_info=True,
                    )
            _logger.info(
                "reconcile_pending_outcomes: %r (started %s) → %r",
                row.get("file_name") or row["job_id"],
                row.get("created_at"),
                outcome,
            )
        except Exception as exc:
            _logger.debug(
                "reconcile_pending_outcomes: could not resolve %r: %s",
                row.get("job_id"), exc,
            )
    return resolved


__all__ = [
    "cancel_intent_pending",
    "fire_terminal_state_hook",
    "clear_cancel_intent",
    "no_reading",
    "note_cancel_requested",
    "note_plastic_for_settled",
    "observe_state",
    "open_pending_outcome",
    "reconcile_pending_outcomes",
    "register_cancel_intent",
]
