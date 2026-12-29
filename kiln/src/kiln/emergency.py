"""Emergency stop and safety interlock system for multi-printer FDM farms.

Provides immediate printer shutdown capability across all registered
printers.  The :class:`EmergencyCoordinator` is the central coordinator
-- it tracks interlock states, records stop events, and enforces the
invariant that a printer cannot resume until all critical interlocks are
re-engaged.

For FDM printers the emergency sequence is:

1. **M112** — firmware-level emergency stop (immediate halt).
2. **M104 S0** — turn off hotend heater.
3. **M140 S0** — turn off heated bed.
4. **M84** — disable stepper motors.

Thread safety is guaranteed via :class:`threading.Lock` on all mutable
state.  The module-level :func:`emergency_stop` and
:func:`emergency_stop_all` convenience functions delegate to a lazy
singleton coordinator.

Usage::

    from kiln.emergency import emergency_stop, emergency_stop_all

    # Stop a single printer
    result = emergency_stop("voron-350", reason=EmergencyReason.THERMAL_RUNAWAY)

    # Stop ALL printers
    results = emergency_stop_all(reason=EmergencyReason.POWER_ANOMALY)
"""

from __future__ import annotations

import contextvars
import enum
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from kiln import plain_words as _plain_words
from kiln.auto_record_hook import note_cancel_requested
from kiln.events import Event, EventBus, EventType

logger = logging.getLogger(__name__)

_PERSIST_SETTING_KEY = "emergency_latch_state_v1"
_PERSIST_ENABLED_ENV = "KILN_EMERGENCY_PERSIST"
_DEFAULT_DEBOUNCE_SECONDS = 2.0

#: Most printers a fleet-wide emergency stop commands at once.  Each printer's
#: stop runs on its own worker, so a printer slow to confirm never delays
#: another printer's stop.  Past the cap, the remaining stops queue behind the
#: first to finish.
_FLEET_STOP_MAX_WORKERS = 32


def _as_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _printer_registry() -> Any:
    """The registry a stop reaches printers through: the server's own once
    it has one, else the shared one every other door fills (a terminal
    command puts the printers it names there)."""
    try:
        from kiln.server import _registry as registry
    except ImportError:
        registry = None
    if registry is None:
        from kiln.registry import get_printer_registry

        registry = get_printer_registry()
    return registry


def _machine_names(printer_id: str) -> list[str]:
    """Every name *printer_id*'s machine is known by, the registered one first."""
    try:
        from kiln.registry import printer_names

        return printer_names(printer_id) or [printer_id]
    except Exception:  # noqa: BLE001 -- the name as given
        return [printer_id]


def _latch_moment(latch: Any) -> float:
    """When *latch* last changed: its stop or its clear, whichever is later."""
    return max(latch.triggered_at or 0.0, latch.cleared_at or 0.0)


# ---------------------------------------------------------------------------
# G-code sequences for FDM emergency shutdown
# ---------------------------------------------------------------------------

_FDM_EMERGENCY_GCODE: list[str] = [
    "M112",  # Emergency stop — immediate firmware halt
    "M104 S0",  # Hotend heater off
    "M140 S0",  # Bed heater off
    "M84",  # Disable stepper motors
]

_FDM_EMERGENCY_ACTIONS: list[str] = [
    "emergency_stop_m112",
    "hotend_heater_off",
    "bed_heater_off",
    "steppers_disabled",
]

#: What a stop of every printer says when it reached none: nothing was
#: stopped, so it is never a success.  Every door that stops every printer
#: says this sentence.
NO_PRINTER_STOPPED = (
    "Kiln reached no printer, so nothing was stopped. If a printer is moving or heating, stop it at the "
    "machine now, with its own screen or its power switch."
)

#: What an answer says when a stop was asked for and none went out, whatever
#: the reason: a person at a button has to know to go to the machine.
NO_STOP_SENT = "No stop was sent. If the printer is still moving or heating, switch it off at its power switch."


def no_stop_sent(why: str) -> str:
    """*why* a stop did not go out, then that it did not and what to do."""
    why = why.strip()
    return why if NO_STOP_SENT in why else f"{why.rstrip('.')}. {NO_STOP_SENT}".lstrip(". ")


#: How long the printer's own emergency stop is waited on, each G-code line
#: after it, and all of them together.  Past that the answer is that the stop
#: is not confirmed, so a person hears it in seconds from a printer that takes
#: the connection and never answers.
_STOP_ANSWER_S = 20.0
_STOP_LINE_S = 5.0
_STOP_TOTAL_S = 30.0

#: How long a printer that took the stop is read for the sign that it stopped,
#: and the wait between two readings.
_STOP_SHOWS_S = 8.0
_STOP_SHOWS_EVERY_S = 0.5


def _answer_within(seconds: float, send: Callable[[], Any]) -> Any:
    """What *send* returns, waited on for at most *seconds*.

    Raises what *send* raises, and :class:`~kiln.printers.base.PrinterError`
    (``STOP_NOT_CONFIRMED``) when it has not answered by then; it is left to
    end on its own.
    """
    from kiln.printers.base import PrinterError

    answers: list[Any] = []
    failures: list[BaseException] = []

    def run() -> None:
        try:
            answers.append(send())
        except BaseException as exc:  # noqa: BLE001 -- raised below, where it is waited on
            failures.append(exc)

    # In a copy of the caller's context: a thread does not inherit it.
    sending = threading.Thread(
        target=contextvars.copy_context().run, args=(run,), name="kiln-estop-send", daemon=True,
    )
    sending.start()
    sending.join(max(0.0, seconds))
    if failures:
        raise failures[0]
    if not answers:
        raise PrinterError(f"The printer did not answer within {seconds:.0f} seconds.", code="STOP_NOT_CONFIRMED")
    return answers[0]


#: The words that open what :func:`stop_not_shown` says: the stop reached the printer.
TOOK_THE_STOP = "took the emergency stop"


def stop_not_shown(adapter: Any, before: float = float("inf")) -> str | None:
    """Why a printer that took a stop is not known to have stopped, for a
    person, or ``None`` as soon as it reads as stopped.

    Read for at most :data:`_STOP_SHOWS_S`, and never past *before* on the
    monotonic clock.  Only a reading that says the print is over counts; a
    printer that goes on saying it prints, that cannot be read, or whose
    reading is not one Kiln knows has not confirmed its stop.
    """
    from kiln.printers.base import PrinterStatus, looking_only, nothing_behind

    def look() -> Any:
        with looking_only():
            return adapter.get_state()

    _STOP_SHOWN = {PrinterStatus.IDLE, PrinterStatus.ERROR, PrinterStatus.CANCELLING, PrinterStatus.OFFLINE}
    _SAYS_NOTHING = {PrinterStatus.STALE, PrinterStatus.UNAUTHORIZED, PrinterStatus.CONNECTION_LIMIT}

    until = min(time.monotonic() + _STOP_SHOWS_S, before)
    said = "it has not answered since"
    looked = heard = False
    while (left := until - time.monotonic()) > 0:
        if looked and left < _STOP_SHOWS_EVERY_S / 2:
            break  # too little time left for a reading: the last one stands
        looked = True
        try:
            state = _answer_within(left, look)
        except Exception as exc:  # noqa: BLE001 -- a printer that cannot be read has confirmed nothing
            logger.debug("printer not read after a stop: %s", exc)
            cut_short = heard and left < 1.0 and getattr(exc, "code", None) == "STOP_NOT_CONFIRMED"
            if not cut_short:  # a reading the end of the wait cut short is no silence: what it last said stands
                said = "it has not answered since"
        else:
            heard = True
            status = getattr(state, "state", None)
            unread = not isinstance(status, PrinterStatus) or status in _SAYS_NOTHING
            if unread or (getattr(state, "cause", None) and not nothing_behind(state)):
                said = "it has not answered since"
            elif status in _STOP_SHOWN:
                return None
            elif status is PrinterStatus.PRINTING:
                said = "it still says it is printing"
            elif status is PrinterStatus.PAUSED:
                said = "it still says its print is paused, not stopped"
            elif status is PrinterStatus.BUSY:
                said = "it still says it is busy"
            else:
                said = "it does not say whether it stopped"
        time.sleep(max(0.0, min(_STOP_SHOWS_EVERY_S, until - time.monotonic())))
    return (
        f"The printer {TOOK_THE_STOP}, but {said}. Stop it at the machine now, with its own screen or "
        "its power switch."
    )


def _reads_halted(adapter: Any) -> bool:
    """Whether the printer says it is halted the way an emergency stop leaves it.  Never raises."""
    from kiln.printers.base import emergency_stopped

    try:
        return emergency_stopped(_answer_within(_STOP_LINE_S, adapter.get_state))
    except Exception as exc:  # noqa: BLE001 -- a printer that cannot be read has said nothing
        logger.debug("printer not read after the stop commands: %s", exc)
        return False


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class EmergencyReason(str, enum.Enum):
    """Reason codes for emergency stop events.

    Uses string values for JSON serialization.
    """

    USER_REQUEST = "user_request"
    THERMAL_RUNAWAY = "thermal_runaway"
    COLLISION_DETECTED = "collision_detected"
    MATERIAL_JAM = "material_jam"
    POWER_ANOMALY = "power_anomaly"
    SOFTWARE_FAULT = "software_fault"
    INTERLOCK_BREACH = "interlock_breach"
    AGENT_REQUEST = "agent_request"


class StopReading(str, enum.Enum):
    """What Kiln can say about a stop on one printer
    (:meth:`EmergencyCoordinator.read_stop`)."""

    STOPPED = "stopped"
    NOT_STOPPED = "not_stopped"
    #: Saving is on, and what was saved could not be read whole.
    UNREADABLE = "unreadable"


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class EmergencyRecord:
    """Outcome of an emergency stop command on a single printer.

    :param printer_id: Identifier of the stopped printer.
    :param success: ``True`` if the stop was executed (or printer was
        already stopped).  ``False`` when the adapter could not confirm its
        own stop, even if the fallback G-code was delivered after it:
        delivery is not confirmation.
    :param reason: Why the stop was triggered.
    :param timestamp: Unix timestamp when the stop was recorded.
    :param actions_taken: Printer-specific shutdown actions performed
        (e.g. ``["emergency_stop_m112", "hotend_heater_off"]``).
    :param gcode_sent: G-code commands that were sent to the printer.
    :param error: Error message if the stop could not be executed.
    """

    printer_id: str
    success: bool
    reason: EmergencyReason
    timestamp: float
    actions_taken: list[str] = field(default_factory=list)
    gcode_sent: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dictionary."""
        return {
            "printer_id": self.printer_id,
            "success": self.success,
            "reason": self.reason.value,
            "timestamp": self.timestamp,
            "actions_taken": self.actions_taken,
            "gcode_sent": self.gcode_sent,
            "error": self.error,
        }


@dataclass
class EmergencyLatch:
    """Persistent latch state for a printer emergency stop."""

    printer_id: str
    latched: bool = False
    reason: str | None = None
    source: str | None = None
    triggered_at: float | None = None
    cleared_at: float | None = None
    cleared_by: str | None = None
    ack_note: str | None = None
    #: ``False`` when Kiln could not confirm the last stop reached the
    #: printer.  The latch holds all the same; a repeated stop is sent again.
    confirmed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "printer_id": self.printer_id,
            "latched": self.latched,
            "confirmed": self.confirmed,
            "reason": self.reason,
            "source": self.source,
            "triggered_at": self.triggered_at,
            "cleared_at": self.cleared_at,
            "cleared_by": self.cleared_by,
            "ack_note": self.ack_note,
        }


@dataclass
class SafetyInterlock:
    """State of a single safety interlock on a printer.

    :param name: Human-readable interlock name (e.g. ``"enclosure_closed"``).
    :param printer_id: Printer this interlock belongs to.
    :param is_engaged: ``True`` when the interlock condition is satisfied.
    :param is_critical: If ``True``, the printer MUST stop immediately
        when this interlock disengages.
    :param last_checked: Unix timestamp of the most recent state update.
    """

    name: str
    printer_id: str
    is_engaged: bool
    is_critical: bool
    last_checked: float

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable dictionary."""
        return {
            "name": self.name,
            "printer_id": self.printer_id,
            "is_engaged": self.is_engaged,
            "is_critical": self.is_critical,
            "last_checked": self.last_checked,
        }


# ---------------------------------------------------------------------------
# Emergency coordinator
# ---------------------------------------------------------------------------



def _no_such_printer() -> type[Exception]:
    """What the registry raises for a name no printer here has, imported when
    first needed, like the registry itself."""
    from kiln.registry import PrinterNotFoundError

    return PrinterNotFoundError


def _engagement_refusal() -> type[BaseException]:
    """The tier-refusal exception type, or a class that can never be raised.

    Imported lazily and defensively: emergency handling must not acquire a
    hard dependency on the licensing layer, and a build where that type is
    unavailable has to degrade to "no special case" rather than break the
    stop path.
    """
    try:
        from kiln.printers.base import PrinterEngagementError

        return PrinterEngagementError
    except Exception:  # noqa: BLE001

        class _Never(BaseException):
            pass

        return _Never


def _declined_stop_words(exc: BaseException, printer_id: str) -> str:
    """What a stop Kiln declined to send says: that Kiln did not stop the
    machine, the rule's own reason, and the machine's own controls."""
    reason = _plain_words.said(exc).rstrip(".")
    verdict = getattr(exc, "verdict", None)
    suggestions = verdict.get("suggestions") if isinstance(verdict, dict) else None
    controls = next((str(s).strip() for s in suggestions or () if str(s).strip()), "")
    if not controls:
        controls = f"Stop {_person_name(printer_id)} at the machine now, with its own screen or its power switch."
    return f"Not stopped by Kiln: {reason}. {controls}"


def _one_name_per_machine(registry: Any, names: set[str]) -> set[str]:
    """*names* with every registered name of one machine folded into the
    name its owner chose (``default`` beside a saved name is the same
    printer), so a stop of every printer stops each machine once."""
    canonical: dict[str, str] = {}
    try:
        for machine in registry.list_machines():
            for alias in registry.aliases_of(machine):
                canonical[alias] = machine
    except Exception:  # noqa: BLE001 -- unsure: every name is stopped, as named
        return set(names)
    return {canonical.get(name, name) for name in names}


def _person_name(printer_id: str) -> str:
    """The name a person gave *printer_id*'s machine, never the ``default``
    alias; "the printer" when it has no other."""
    from kiln.registry import ACTIVE_ALIAS

    return next((n for n in _machine_names(printer_id) if n.strip().lower() != ACTIVE_ALIAS), "the printer")


class EmergencyCoordinator:
    """Central coordinator for emergency stops and safety interlocks.

    All public methods are thread-safe.  The coordinator maintains five
    pieces of mutable state protected by a single lock:

    - **interlocks** -- ``{(printer_id, name): SafetyInterlock}``
    - **stop_history** -- ordered list of :class:`EmergencyRecord`
    - **stopped_printers** -- set of printer IDs currently in E-stop state
    - **latches** -- per-printer persistent latch metadata
    - **unconfirmed_stops** -- an adapter's "sent but not confirmed" answer,
      held only until the stop that produced it writes its record
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._interlocks: dict[tuple[str, str], SafetyInterlock] = {}
        self._stop_history: list[EmergencyRecord] = []
        self._stopped_printers: set[str] = set()
        self._latches: dict[str, EmergencyLatch] = {}
        self._unconfirmed_stops: dict[str, str] = {}
        self._debounce_seconds = self._resolve_debounce_seconds()
        self._persist_enabled = os.environ.get(_PERSIST_ENABLED_ENV, "1").strip().lower() not in ("0", "false", "no")
        self._load_persisted_state()

    def _resolve_debounce_seconds(self) -> float:
        raw = os.environ.get("KILN_EMERGENCY_DEBOUNCE_SECONDS", "").strip()
        if not raw:
            return _DEFAULT_DEBOUNCE_SECONDS
        try:
            value = float(raw)
        except ValueError:
            logger.warning("Invalid KILN_EMERGENCY_DEBOUNCE_SECONDS=%r, using %.1fs", raw, _DEFAULT_DEBOUNCE_SECONDS)
            return _DEFAULT_DEBOUNCE_SECONDS
        return max(0.0, value)

    def _load_persisted_state(self) -> None:
        """Restore latched state from persistence (best effort)."""
        self.refresh_from_disk()

    def _read_persisted(self) -> dict[str, EmergencyLatch] | None:
        """The latches saved on disk, every stopped printer among them
        latched; ``None`` when nothing could be read."""
        return self._read_saved()[0]

    def _read_saved(self) -> tuple[dict[str, EmergencyLatch] | None, bool]:
        """What :meth:`_read_persisted` returns, and whether it is everything
        saved: ``False`` when saving is on and the store could not be read,
        or any part of the record is not the shape
        :meth:`_persist_state_locked` writes."""
        if not self._persist_enabled:
            return None, True
        try:
            from kiln.persistence import get_db

            raw = get_db().get_setting(_PERSIST_SETTING_KEY, "")
            if not raw:
                return {}, True
            payload = json.loads(raw)
        except Exception as exc:
            logger.debug("Emergency state load skipped: %s", exc)
            return None, False
        if not isinstance(payload, dict):
            return None, False

        saved: dict[str, EmergencyLatch] = {}
        raw_latches = payload.get("latches")
        whole = isinstance(raw_latches, dict)
        if isinstance(raw_latches, dict):
            for printer_id, item in raw_latches.items():
                whole = whole and isinstance(item, dict) and isinstance(item.get("latched"), bool)
                if not isinstance(item, dict):
                    continue
                pid = str(printer_id).strip()
                if not pid:
                    continue
                saved[pid] = EmergencyLatch(
                    printer_id=pid,
                    latched=bool(item.get("latched", False)),
                    reason=str(item.get("reason")) if item.get("reason") is not None else None,
                    source=str(item.get("source")) if item.get("source") is not None else None,
                    triggered_at=_as_float(item.get("triggered_at")),
                    cleared_at=_as_float(item.get("cleared_at")),
                    cleared_by=str(item.get("cleared_by")) if item.get("cleared_by") is not None else None,
                    ack_note=str(item.get("ack_note")) if item.get("ack_note") is not None else None,
                    confirmed=item.get("confirmed") is not False,
                )
        stopped = payload.get("stopped_printers")
        whole = whole and isinstance(stopped, list)
        if isinstance(stopped, list):
            for item in stopped:
                whole = whole and isinstance(item, str)
                pid = str(item).strip()
                if pid:
                    saved.setdefault(pid, EmergencyLatch(printer_id=pid)).latched = True
        return saved, whole

    def refresh_from_disk(self) -> None:
        """Take in the stops and clears another Kiln process saved (a
        terminal command, the folder watcher, the server).  Per printer the
        later of the two records stands, a stop when they are as recent.
        A store that cannot be read leaves what this process holds."""
        saved = self._read_persisted()
        if not saved:
            return
        with self._lock:
            self._merge_saved_locked(saved)

    def _merge_saved_locked(self, saved: dict[str, EmergencyLatch]) -> None:
        """Adopt each saved latch newer than this process's (requires self._lock)."""
        for pid, theirs in saved.items():
            ours = self._latches.get(pid)
            ours_latched = pid in self._stopped_printers or bool(ours and ours.latched)
            if ours is not None:
                if _latch_moment(theirs) < _latch_moment(ours):
                    continue
                if _latch_moment(theirs) == _latch_moment(ours) and (ours_latched or not theirs.latched):
                    continue
            elif ours_latched and not theirs.latched:
                continue
            self._latches[pid] = theirs
            if theirs.latched:
                self._stopped_printers.add(pid)
            else:
                self._stopped_printers.discard(pid)

    def _persist_state_locked(self, *, take_in_saved: bool = True) -> None:
        """Persist stopped/latch state (requires self._lock), first taking in
        what another process saved since, so a process that read the store
        earlier never writes over a newer stop."""
        if not self._persist_enabled:
            return
        if take_in_saved:
            saved = self._read_persisted()
            if saved:
                self._merge_saved_locked(saved)
        payload = {
            "version": 1,
            "updated_at": time.time(),
            "stopped_printers": sorted(self._stopped_printers),
            "latches": {pid: latch.to_dict() for pid, latch in self._latches.items()},
        }
        try:
            from kiln.persistence import get_db

            get_db().set_setting(_PERSIST_SETTING_KEY, json.dumps(payload, sort_keys=True))
        except Exception as exc:
            logger.debug("Emergency state persist skipped: %s", exc)

    def _is_latched_locked(self, printer_id: str) -> bool:
        latch = self._latches.get(printer_id)
        return printer_id in self._stopped_printers or bool(latch and latch.latched)

    def _ensure_latch_locked(self, printer_id: str) -> EmergencyLatch:
        latch = self._latches.get(printer_id)
        if latch is None:
            latch = EmergencyLatch(printer_id=printer_id)
            self._latches[printer_id] = latch
        return latch

    def _critical_interlock_blockers_locked(self, printer_id: str) -> list[str]:
        blockers: list[str] = []
        for (pid, _), interlock in self._interlocks.items():
            if pid == printer_id and interlock.is_critical and not interlock.is_engaged:
                blockers.append(interlock.name)
        return sorted(blockers)

    def _latch_status_locked(self, printer_id: str) -> dict[str, Any]:
        latch = self._ensure_latch_locked(printer_id)
        blockers = self._critical_interlock_blockers_locked(printer_id)
        return {
            **latch.to_dict(),
            "latched": printer_id in self._stopped_printers or latch.latched,
            "critical_interlocks_pending": blockers,
            "all_critical_interlocks_engaged": len(blockers) == 0,
        }

    # -- stop operations ---------------------------------------------------

    def emergency_stop(
        self,
        printer_id: str,
        *,
        reason: EmergencyReason = EmergencyReason.USER_REQUEST,
        source: str = "unknown",
        note: str | None = None,
    ) -> EmergencyRecord:
        """Execute an immediate emergency stop on a single printer.

        Sends FDM emergency G-code (M112, heater off, steppers off),
        records the event, and marks the printer as stopped.  Emits a
        :class:`~kiln.events.EventType` event if the events system is
        importable.

        :param printer_id: Identifier of the printer to stop.  The stop is
            filed under the name the printer is registered under, whatever
            name was given for it.
        :param reason: Why the stop was triggered.
        :param source: Human/agent/system source label for audit context.
        :param note: Optional short note for the latch record.
        :returns: :class:`EmergencyRecord` describing the outcome.
        """
        printer_id = printer_id.strip()
        if not printer_id:
            raise ValueError("printer_id is required")
        printer_id = _machine_names(printer_id)[0]

        now = time.time()
        gcode_sent: list[str] = []
        actions: list[str] = []
        error: str | None = None

        with self._lock:
            existing = self._latches.get(printer_id)
            already_latched = printer_id in self._stopped_printers
            last_trigger = existing.triggered_at if existing is not None and existing.confirmed else None

        if already_latched and last_trigger is not None and 0 <= (now - last_trigger) <= self._debounce_seconds:
            # Debounce repeated stop requests from digital buttons or retries.
            # A stop that failed is not one of them: it is tried again.  Nor
            # is one this computer's clock puts in the future.
            record = EmergencyRecord(
                printer_id=printer_id,
                success=True,
                reason=reason,
                timestamp=now,
                actions_taken=["already_stopped"],
                gcode_sent=[],
                error=None,
            )
            with self._lock:
                latch = self._ensure_latch_locked(printer_id)
                latch.latched = True
                latch.reason = reason.value
                latch.source = source
                if note:
                    latch.ack_note = note
                self._stop_history.append(record)
                self._persist_state_locked()
            logger.warning(
                "EMERGENCY STOP (debounced): printer=%s reason=%s source=%s",
                printer_id,
                reason.value,
                source,
            )
            if source and source != "unknown":
                self._emit_event(printer_id, reason, ["already_stopped"], source=source)
            else:
                self._emit_event(printer_id, reason, ["already_stopped"])
            return record

        # Attempt to send emergency G-code via the printer adapter.
        try:
            gcode_sent, actions = self._send_emergency_gcode(printer_id)
        except _engagement_refusal() as exc:
            # NOT a delivery failure: Kiln declined to command a machine it
            # is not driving, so nothing was sent and the printer is still
            # running.  Returns WITHOUT latching, WITHOUT adding to
            # _stopped_printers, and without emitting a stop event, carrying
            # the refusal's own wording, which names the machine's own
            # controls.
            logger.warning(
                "EMERGENCY STOP NOT SENT: printer=%s is not the machine Kiln "
                "is working with; it was NOT stopped",
                printer_id,
            )
            record = EmergencyRecord(
                printer_id=printer_id,
                success=False,
                reason=reason,
                timestamp=now,
                actions_taken=[],
                gcode_sent=[],
                error=_declined_stop_words(exc, printer_id),
            )
            with self._lock:
                self._stop_history.append(record)
            return record
        except _no_such_printer() as exc:
            # No printer to send to, so nothing was sent and nothing is
            # claimed.  Still latched: whoever asked wanted this one held.
            error = no_stop_sent(_plain_words.sentence(exc))
            actions = []
            logger.error("EMERGENCY STOP NOT SENT: %s", exc)
        except Exception as exc:
            # Even if G-code delivery fails, we still record the stop
            # and mark the printer as stopped — the physical state is
            # indeterminate and must be treated as halted.
            error = (
                f"G-code delivery failed: {_plain_words.said(exc).rstrip('.')}. Kiln could not confirm "
                f"{_person_name(printer_id)} stopped: stop it at the machine now, with its own screen or its "
                "power switch. "
                "Kiln will start nothing on it until the stop is cleared."
            )
            actions = []  # nothing here is known to have been done
            logger.error(
                "Failed to deliver emergency G-code to %s: %s",
                printer_id,
                exc,
            )

        # An adapter that sent its stop but could not confirm it landed did not
        # execute a stop, however the fallback G-code after it went: delivery
        # is not confirmation.  Its own words are kept, because they carry the
        # instruction that matters -- stop the machine at the machine.  Read
        # after every command has gone out, never in front of one.
        with self._lock:
            unconfirmed = self._unconfirmed_stops.pop(printer_id, None)
        if unconfirmed is not None:
            error = unconfirmed if error is None else f"{error.rstrip('.')}. {unconfirmed}"
            actions = []  # nothing here is known to have been done

        # Belt-and-suspenders: an emergency also darkens this printer's AMS
        # dryer(s), scope-matched to the printer stop.  Best-effort and never
        # fatal — a dryer-stop failure must not block the printer E-stop record.
        # A routine cancel_print never reaches this path and leaves the dryer
        # running.
        try:
            actions = list(actions) + _answer_within(_STOP_LINE_S, lambda: self._halt_ams_drying(printer_id))
        except Exception:
            logger.debug(
                "emergency: AMS dryer halt failed for %s", printer_id, exc_info=True
            )

        record = EmergencyRecord(
            printer_id=printer_id,
            success=error is None,
            reason=reason,
            timestamp=now,
            actions_taken=actions,
            gcode_sent=gcode_sent,
            error=error,
        )

        with self._lock:
            self._stopped_printers.add(printer_id)
            latch = self._ensure_latch_locked(printer_id)
            latch.latched = True
            latch.reason = reason.value
            latch.source = source
            latch.triggered_at = now
            latch.confirmed = record.success
            latch.cleared_at = None
            latch.cleared_by = None
            if note:
                latch.ack_note = note
            self._stop_history.append(record)
            self._persist_state_locked()

        logger.warning(
            "EMERGENCY STOP: printer=%s reason=%s source=%s actions=%s",
            printer_id,
            reason.value,
            source,
            actions,
        )

        if source and source != "unknown":
            self._emit_event(printer_id, reason, actions, source=source)
        else:
            self._emit_event(printer_id, reason, actions)

        return record

    def emergency_stop_all(
        self,
        *,
        reason: EmergencyReason = EmergencyReason.USER_REQUEST,
        source: str = "unknown",
        note: str | None = None,
    ) -> list[EmergencyRecord]:
        """Execute an immediate emergency stop on ALL known printers.

        "Known printers" includes any printer that has registered
        interlocks, has been previously stopped, or is present in the
        printer registry, each machine once under the name its owner
        chose.  If no printers are known, returns an empty list.

        :param reason: Why the stop was triggered.
        :param source: Human/agent/system source label for audit context.
        :param note: Optional short note for latch records.
        :returns: List of :class:`EmergencyRecord` for each printer, in
            printer-id order.

        Every printer's stop is commanded at once, one worker each (up to
        :data:`_FLEET_STOP_MAX_WORKERS`), so the call takes as long as the
        slowest printer's stop and no printer waits on another's read-back.
        A printer whose stop raises still gets a failed record, and never
        stops the rest.
        """
        printer_ids: set[str] = set()

        with self._lock:
            printer_ids.update(self._stopped_printers)
            for key in self._interlocks:
                printer_ids.add(key[0])

        registry = _printer_registry()
        printer_ids.update(registry.list_names())

        ordered = sorted(_one_name_per_machine(registry, printer_ids))
        if not ordered:
            return []
        # Every printer at once.  Each worker runs in its own copy of the
        # caller's context: a thread does not inherit context variables, and
        # without the copy every stop event would lose the actor that asked
        # for it (see kiln.events.current_actor_context).
        with ThreadPoolExecutor(
            max_workers=min(len(ordered), _FLEET_STOP_MAX_WORKERS),
            thread_name_prefix="kiln-fleet-estop",
        ) as pool:
            futures = [
                pool.submit(
                    contextvars.copy_context().run,
                    self._stop_one_of_fleet,
                    printer_id,
                    reason,
                    source,
                    note,
                )
                for printer_id in ordered
            ]
        return [future.result() for future in futures]

    def _stop_one_of_fleet(
        self,
        printer_id: str,
        reason: EmergencyReason,
        source: str,
        note: str | None,
    ) -> EmergencyRecord:
        """One printer's part of a fleet stop.  Never raises.

        A stop that fails before it can write its own record still answers
        with a failed one, so it can never take the other printers' stops, or
        the report of them, down with it.
        """
        try:
            return self.emergency_stop(printer_id, reason=reason, source=source, note=note)
        except Exception as exc:  # noqa: BLE001 — one printer never sinks the fleet stop
            logger.exception("EMERGENCY STOP failed for %s during a fleet stop", printer_id)
            return EmergencyRecord(
                printer_id=printer_id,
                success=False,
                reason=reason,
                timestamp=time.time(),
                error=(
                    f"Kiln's emergency stop for this printer failed ({_plain_words.said(exc)}). Stop it at "
                    "the machine now, with its own screen or its power switch."
                ),
            )

    # -- interlock management ----------------------------------------------

    def register_interlock(self, interlock: SafetyInterlock) -> None:
        """Register or update a safety interlock for a printer.

        :param interlock: The interlock to register.
        """
        key = (interlock.printer_id, interlock.name)
        with self._lock:
            self._interlocks[key] = interlock
            self._persist_state_locked()
        logger.info(
            "Interlock registered: printer=%s name=%s critical=%s engaged=%s",
            interlock.printer_id,
            interlock.name,
            interlock.is_critical,
            interlock.is_engaged,
        )

    def update_interlock(
        self,
        printer_id: str,
        name: str,
        *,
        is_engaged: bool,
        source: str = "interlock",
    ) -> None:
        """Update the engaged state of a registered interlock.

        If a **critical** interlock transitions to disengaged, an
        emergency stop is automatically triggered with
        :attr:`EmergencyReason.INTERLOCK_BREACH`.

        :param printer_id: Printer the interlock belongs to.
        :param name: Interlock name as registered.
        :param is_engaged: New engaged state.
        :param source: Source label for auto-triggered emergency stop.
        :raises KeyError: If the interlock is not registered.
        """
        key = (printer_id, name)
        with self._lock:
            if key not in self._interlocks:
                raise KeyError(f"Interlock '{name}' not registered for printer '{printer_id}'.")
            interlock = self._interlocks[key]
            interlock.is_engaged = is_engaged
            interlock.last_checked = time.time()
            is_critical = interlock.is_critical
            self._persist_state_locked()

        if is_critical and not is_engaged:
            logger.warning(
                "CRITICAL interlock disengaged: printer=%s interlock=%s — triggering emergency stop",
                printer_id,
                name,
            )
            self.emergency_stop(
                printer_id,
                reason=EmergencyReason.INTERLOCK_BREACH,
                source=source,
                note=f"critical interlock disengaged: {name}",
            )

    def check_interlocks(self, printer_id: str) -> list[SafetyInterlock]:
        """Return all registered interlocks for a printer.

        :param printer_id: Printer to query.
        :returns: List of :class:`SafetyInterlock` entries (may be empty).
        """
        with self._lock:
            return [il for (pid, _), il in self._interlocks.items() if pid == printer_id]

    # -- stop state queries ------------------------------------------------

    def rename_printer(self, old_name: str, new_name: str, *, allow_latched: bool = False) -> dict[str, int]:
        """Carry *old_name*'s latch record, stopped mark and interlocks to
        *new_name*.  Persisted with the rest of the latch state.  Returns
        what moved.  Nothing moves when *new_name* already holds a latch, a
        stop or an interlock (``ValueError``): a rename never merges two
        printers' safety state.  A LATCHED stop is refused too, unless
        *allow_latched*: another Kiln process holding the same latch by
        name would keep it on the old name and leave the new one open, so
        the rename door asks for the stop to be cleared first
        (:func:`kiln.printer_rename.rename_printer`).  *allow_latched* is
        for a process FOLLOWING a rename made elsewhere, where the latch and
        the registry entry move together and a stop stays a stop.
        """
        if not old_name or not new_name or old_name == new_name:
            raise ValueError("a rename needs two different names")
        with self._lock:
            stopped = old_name in self._stopped_printers or bool(
                self._latches.get(old_name) and self._latches[old_name].latched
            )
            if stopped and not allow_latched:
                raise ValueError(f"{old_name!r} is under an emergency stop; clear it before renaming")
            if (
                new_name in self._latches
                or new_name in self._stopped_printers
                or any(pid == new_name for (pid, _) in self._interlocks)
            ):
                raise ValueError(f"{new_name!r} already has emergency-stop state of its own")
            moved = {"latches": 0, "stopped": 0, "interlocks": 0}
            latch = self._latches.pop(old_name, None)
            if latch is not None:
                latch.printer_id = new_name
                self._latches[new_name] = latch
                moved["latches"] = 1
            if old_name in self._stopped_printers:
                self._stopped_printers.discard(old_name)
                self._stopped_printers.add(new_name)
                moved["stopped"] = 1
            for key in [k for k in self._interlocks if k[0] == old_name]:
                interlock = self._interlocks.pop(key)
                interlock.printer_id = new_name
                self._interlocks[(new_name, key[1])] = interlock
                moved["interlocks"] += 1
            if any(moved.values()):
                self._persist_state_locked(take_in_saved=False)
        return moved

    def is_stopped(self, printer_id: str) -> bool:
        """Check whether a printer is currently in emergency stop state,
        under any name its machine is known by, reading what other Kiln
        processes saved first.

        :param printer_id: Printer to check.
        :returns: ``True`` if the printer has been stopped and not yet
            cleared.
        """
        names = _machine_names(printer_id)
        self.refresh_from_disk()
        with self._lock:
            return any(self._is_latched_locked(name) for name in [printer_id, *names])

    def read_stop(self, printer_id: str) -> StopReading:
        """Whether a printer is in emergency stop state, as :meth:`is_stopped`
        reads it, with a saved record that could not be read said apart from
        one that holds no stop.

        A stop this process holds, or one in the part of the record that
        reads, is a stop.  With saving switched off there is no saved record
        to read, so nothing is unreadable.

        :param printer_id: Printer to check.
        """
        names = _machine_names(printer_id)
        saved, whole = self._read_saved()
        with self._lock:
            if saved:
                self._merge_saved_locked(saved)
            if any(self._is_latched_locked(name) for name in [printer_id, *names]):
                return StopReading.STOPPED
        return StopReading.NOT_STOPPED if whole else StopReading.UNREADABLE

    def get_latch_status(self, printer_id: str) -> dict[str, Any]:
        """Return emergency latch + critical interlock status for a printer:
        the stop filed under any name its machine is known by, reading what
        other Kiln processes saved first."""
        names = _machine_names(printer_id)
        self.refresh_from_disk()
        with self._lock:
            latched_as = next((n for n in [printer_id, *names] if self._is_latched_locked(n)), printer_id)
            return self._latch_status_locked(latched_as)

    def list_latch_statuses(
        self,
        *,
        include_unlatched: bool = False,
    ) -> list[dict[str, Any]]:
        """Return latch status for known printers."""
        self.refresh_from_disk()
        with self._lock:
            known: set[str] = set(self._stopped_printers)
            known.update(self._latches.keys())
            known.update(pid for (pid, _) in self._interlocks)
            rows = [self._latch_status_locked(pid) for pid in sorted(known)]
        if include_unlatched:
            return rows
        return [row for row in rows if bool(row.get("latched"))]

    def clear_stop_with_ack(
        self,
        printer_id: str,
        *,
        acknowledged_by: str | None = None,
        ack_note: str | None = None,
    ) -> dict[str, Any]:
        """Acknowledge and clear an emergency stop for a printer.

        The stop can only be cleared if ALL critical interlocks for the
        printer are currently engaged.  Clears the stop under every name the
        machine is known by.  Returns a structured result for API/CLI usage.
        """
        printer_id = (printer_id or "").strip()
        if not printer_id:
            return {
                "success": False,
                "cleared": False,
                "reason": "invalid_printer_id",
                "status": None,
                "message": "Name the printer (`printer_id`).",
            }

        actor = (acknowledged_by or "").strip() or "operator"
        note = (ack_note or "").strip() or None
        now = time.time()
        names = _machine_names(printer_id)
        self.refresh_from_disk()

        with self._lock:
            latched = [name for name in names if self._is_latched_locked(name)]
            printer_id = latched[0] if latched else names[0]
            status_before = self._latch_status_locked(printer_id)
            if not latched:
                return {
                    "success": False,
                    "cleared": False,
                    "reason": "not_stopped",
                    "status": status_before,
                    "message": f"Printer '{printer_id}' is not latched.",
                }

            blockers = sorted({b for name in latched for b in self._critical_interlock_blockers_locked(name)})
            if blockers:
                return {
                    "success": False,
                    "cleared": False,
                    "reason": "critical_interlocks_pending",
                    "status": status_before,
                    "message": (
                        f"Cannot clear E-stop for '{printer_id}' until critical interlocks are engaged: "
                        + ", ".join(blockers)
                    ),
                }

            for name in latched:
                self._stopped_printers.discard(name)
                latch = self._ensure_latch_locked(name)
                latch.latched = False
                latch.cleared_at = now
                latch.cleared_by = actor
                if note:
                    latch.ack_note = note
            self._persist_state_locked()
            status_after = self._latch_status_locked(printer_id)

        logger.info(
            "E-stop cleared for printer '%s' by %s.",
            printer_id,
            actor,
        )
        self._emit_event(
            printer_id,
            EmergencyReason.USER_REQUEST,
            ["clear_emergency_stop"],
            source=f"clear:{actor}",
            event_name="emergency_clear",
        )
        return {
            "success": True,
            "cleared": True,
            "reason": "cleared",
            "status": status_after,
            "message": f"E-stop cleared for printer '{printer_id}'.",
        }

    def clear_stop(self, printer_id: str) -> bool:
        """Acknowledge and clear an emergency stop for a printer.

        The stop can only be cleared if ALL critical interlocks for the
        printer are currently engaged.  Non-critical interlocks do not
        block clearing.

        :param printer_id: Printer to clear.
        :returns: ``True`` if the stop was successfully cleared,
            ``False`` if a critical interlock is still disengaged or
            the printer was not in a stopped state.
        """
        result = self.clear_stop_with_ack(
            printer_id,
            acknowledged_by="legacy_clear_stop",
            ack_note="legacy clear_stop()",
        )
        return bool(result.get("cleared"))

    # -- history -----------------------------------------------------------

    def get_stop_history(
        self,
        *,
        printer_id: str | None = None,
        limit: int = 50,
    ) -> list[EmergencyRecord]:
        """Retrieve recent emergency stop events.

        :param printer_id: If provided, filter to this printer only.
        :param limit: Maximum number of results to return.
        :returns: List of :class:`EmergencyRecord`, most recent first.
        """
        with self._lock:
            history = list(self._stop_history)

        if printer_id is not None:
            history = [r for r in history if r.printer_id == printer_id]

        # Most recent first, capped at limit.
        return list(reversed(history))[:limit]

    # -- internal helpers --------------------------------------------------

    def _send_emergency_gcode(
        self,
        printer_id: str,
    ) -> tuple[list[str], list[str]]:
        """Send FDM emergency G-code to a printer via its adapter.

        Tries the adapter's hardware-level ``emergency_stop()`` first.
        If that fails, falls back to sending G-code commands individually
        via ``send_gcode()``.  Every wait is bounded, and all of them
        together are (:data:`_STOP_TOTAL_S`).

        :returns: Tuple of (gcode_sent, actions_taken).
        :raises RuntimeError: If the printer is not found in the registry.
        :raises kiln.printers.base.PrinterEngagementError: When Kiln declines
            to command this machine (the one-printer rule): nothing was sent,
            no other command is tried, and no print on it is marked cancelled.
        :raises kiln.printers.base.PrinterError: If all delivery methods fail.

        Pinned through this function itself by
        ``tests/test_every_declined_stop_stays_unlatched.py``.
        """
        # Lazy imports — the registry may not be initialized yet at
        # module load time.
        from kiln.printers.base import PrinterError

        adapter = _printer_registry().get(printer_id)
        end_pause_hold(adapter)
        deadline = time.monotonic() + _STOP_TOTAL_S

        gcode = list(_FDM_EMERGENCY_GCODE)
        actions = list(_FDM_EMERGENCY_ACTIONS)

        # Prefer the adapter's hardware-level emergency stop (M112 or
        # firmware equivalent).  This is the fastest path to halt.
        unconfirmed: str | None = None
        try:
            result = _answer_within(_STOP_ANSWER_S, adapter.emergency_stop)
        except _engagement_refusal():
            # Declined before anything went to the printer: the machine is
            # still running, so nothing more is sent to it and its print is
            # not marked cancelled.
            raise
        except Exception as exc:
            # Noted AFTER the halt is dispatched, never before it.
            note_cancel_requested(adapter)
            if getattr(exc, "code", None) == "STOP_NOT_CONFIRMED":
                unconfirmed = str(exc)
            logger.warning(
                "Hardware emergency_stop() raised for %s: %s — falling back to G-code",
                printer_id,
                exc,
            )
        else:
            note_cancel_requested(adapter)
            # Kept for the record: the fallback below is one more attempt, and
            # its delivery says nothing about whether the machine stopped.
            unconfirmed = stop_not_shown(adapter, deadline) if result.success else (
                str(getattr(result, "message", "") or "") or "The printer did not confirm the emergency stop."
            )
            if unconfirmed is None:
                logger.info("Hardware emergency_stop() confirmed for %s", printer_id)
                return gcode, actions
            logger.warning(
                "Hardware emergency_stop() not confirmed for %s: %s — falling back to G-code",
                printer_id,
                unconfirmed,
            )

        # Fallback: send G-code commands individually so partial
        # delivery still disables heaters even if a later command fails.
        last_error: Exception | None = None
        for cmd in gcode:
            left = deadline - time.monotonic()
            if left <= 0:
                last_error = last_error or PrinterError("The printer did not answer in time.")
                break
            try:
                taken = _answer_within(min(left, _STOP_LINE_S), lambda cmd=cmd: adapter.send_gcode([cmd]))
                if taken is False or getattr(taken, "ok", True) is False:
                    raise PrinterError(str(getattr(taken, "message", "") or "The printer refused the command."))
            except Exception as exc:
                logger.error(
                    "Failed to send G-code %r to %s: %s",
                    cmd,
                    printer_id,
                    exc,
                )
                last_error = exc

        if last_error is not None and _reads_halted(adapter):
            return gcode, actions
        if last_error is None and unconfirmed is None:
            unconfirmed = stop_not_shown(adapter, deadline)
        if unconfirmed is not None:
            # After every stop command has gone out, never in front of one.
            with self._lock:
                self._unconfirmed_stops[printer_id] = unconfirmed

        if last_error is not None:
            raise PrinterError(
                "Kiln could not send every emergency stop command to the printer",
                cause=last_error,
            )

        return gcode, actions

    def _halt_ams_drying(self, printer_id: str) -> list[str]:
        """Send a drying-STOP to every AMS unit on a printer (best-effort).

        A real emergency leaves the whole physical unit dark, so an emergency
        stop also halts active AMS drying — scope-matched to the printer stop.
        A single-printer stop halts only that printer's dryers;
        :meth:`emergency_stop_all` stops every printer and so halts every dryer.
        Routine stops (``cancel_print``) never reach this path and leave the
        dryer running.

        A drying STOP carries no temperature, so it needs none of the
        start-time guards.  Works without kiln-pro installed (builds the
        minimal stop command here) or via the kiln-pro builder when present.
        Never raises — returns the actions performed (for the stop record).
        """
        try:
            adapter = _printer_registry().get(printer_id)
        except Exception:
            return []

        # Active AMS drying is a Bambu feature; other adapters have no dryer.
        if not hasattr(adapter, "publish_print_command") or not hasattr(
            adapter, "get_ams_status"
        ):
            return []

        try:
            status = adapter.get_ams_status()
        except Exception:
            logger.debug(
                "emergency: get_ams_status failed for %s", printer_id, exc_info=True
            )
            return []

        units = status.get("units", []) if isinstance(status, dict) else []
        actions: list[str] = []
        for unit in units:
            if not isinstance(unit, dict):
                continue
            try:
                unit_id = int(unit.get("unit_id", unit.get("ams_id", 0)))
            except (TypeError, ValueError):
                continue
            try:
                adapter.publish_print_command(
                    "ams_filament_drying", self._build_ams_stop_command(unit_id)
                )
                actions.append(f"ams_drying_halted:{unit_id}")
                logger.warning(
                    "EMERGENCY: halted AMS %s drying on %s", unit_id, printer_id
                )
            except Exception:
                logger.debug(
                    "emergency: failed to halt AMS %s drying on %s",
                    unit_id,
                    printer_id,
                    exc_info=True,
                )
        return actions

    @staticmethod
    def _build_ams_stop_command(unit_id: int) -> dict[str, Any]:
        """Build the AMS drying-STOP command.

        Uses the kiln-pro builder when installed (validation parity), else the
        minimal public-side dict — a STOP carries no temperature and needs none
        of the start-time guards.
        """
        try:
            from kiln_pro.device_intelligence.bambu_ams import (
                DRY_MODE_STOP,
                build_ams_drying_command,
            )

            return build_ams_drying_command(ams_id=int(unit_id), mode=DRY_MODE_STOP)
        except Exception:
            return {"ams_id": int(unit_id), "mode": 0, "duration": 0}

    def _emit_event(
        self,
        printer_id: str,
        reason: EmergencyReason,
        actions: list[str],
        *,
        source: str = "unknown",
        event_name: str = "emergency_stop",
    ) -> None:
        """Best-effort event emission.  Never raises."""
        try:
            event = Event(
                type=EventType.SAFETY_ESCALATED,
                data={
                    "printer_id": printer_id,
                    "reason": reason.value,
                    "actions": actions,
                    "event": event_name,
                    "source": source,
                },
                source=f"emergency:{printer_id}",
            )

            # Try to use the server's shared event bus so subscribers
            # (webhooks, scheduler, persistence) receive the event.
            bus: EventBus | None = None
            try:
                from kiln.server import _event_bus as server_bus

                bus = server_bus
            except ImportError:
                pass

            if bus is not None:
                bus.publish(event)
                logger.debug(
                    "Emergency event published for %s",
                    printer_id,
                )
            else:
                logger.debug(
                    "No event bus available — emergency event for %s not published",
                    printer_id,
                )
        except Exception:
            # Best-effort: never let event emission break the stop flow.
            logger.debug(
                "Failed to emit emergency event for %s",
                printer_id,
                exc_info=True,
            )


# ---------------------------------------------------------------------------
# Module-level singleton and convenience functions
# ---------------------------------------------------------------------------

_coordinator: EmergencyCoordinator | None = None
_coordinator_lock = threading.Lock()


def end_pause_hold(adapter: Any) -> None:
    """End the pause hold on *adapter*'s machine before its emergency stop goes out.

    The hold re-sets heater targets while a print is paused, so it is ended
    before the stop goes out and the heaters stay off afterwards.  Called by
    every door that sends an emergency stop, ahead of the send.  Never raises.
    """
    try:
        from kiln.server import _pause_keepalive
    except ImportError:
        return
    try:
        _pause_keepalive.stop(adapter)
    except Exception:
        logger.warning("emergency: could not end the pause hold", exc_info=True)


def get_emergency_coordinator() -> EmergencyCoordinator:
    """Return the module-level :class:`EmergencyCoordinator` singleton.

    The coordinator is created lazily on first access.
    """
    global _coordinator
    if _coordinator is None:
        with _coordinator_lock:
            if _coordinator is None:
                _coordinator = EmergencyCoordinator()
    return _coordinator


def emergency_stop(
    printer_id: str,
    *,
    reason: EmergencyReason = EmergencyReason.USER_REQUEST,
    source: str = "unknown",
    note: str | None = None,
) -> EmergencyRecord:
    """Convenience wrapper: stop a single printer via the global coordinator.

    :param printer_id: Identifier of the printer to stop.
    :param reason: Why the stop was triggered.
    :returns: :class:`EmergencyRecord`.
    """
    if source == "unknown" and note is None:
        return get_emergency_coordinator().emergency_stop(
            printer_id,
            reason=reason,
        )
    return get_emergency_coordinator().emergency_stop(
        printer_id,
        reason=reason,
        source=source,
        note=note,
    )


def emergency_stop_all(
    *,
    reason: EmergencyReason = EmergencyReason.USER_REQUEST,
    source: str = "unknown",
    note: str | None = None,
) -> list[EmergencyRecord]:
    """Convenience wrapper: stop ALL known printers via the global coordinator.

    :param reason: Why the stop was triggered.
    :returns: List of :class:`EmergencyRecord`.
    """
    if source == "unknown" and note is None:
        return get_emergency_coordinator().emergency_stop_all(reason=reason)
    return get_emergency_coordinator().emergency_stop_all(reason=reason, source=source, note=note)


def emergency_status(printer_id: str) -> dict[str, Any]:
    """Return emergency latch status for a single printer."""
    return get_emergency_coordinator().get_latch_status(printer_id)


def clear_emergency_stop(
    printer_id: str,
    *,
    acknowledged_by: str | None = None,
    ack_note: str | None = None,
) -> dict[str, Any]:
    """Acknowledge and clear emergency stop state for a printer."""
    return get_emergency_coordinator().clear_stop_with_ack(
        printer_id,
        acknowledged_by=acknowledged_by,
        ack_note=ack_note,
    )
