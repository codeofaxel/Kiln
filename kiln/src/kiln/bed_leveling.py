"""Bed leveling trigger system for Kiln.

Automatically triggers bed leveling (mesh probing) based on configurable
conditions: number of prints since last level, time elapsed, or manual
trigger.  Integrates with the event bus and persistence layer.
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from kiln import plain_words as _plain_words
from kiln.events import EventType

logger = logging.getLogger(__name__)


#: The commands a leveling command may be: the leveling and homing words,
#: and the leveling macros a firmware ships.  A fixed table, because the
#: command is saved once and sent later with nobody reading it; anything
#: else, a person sends through the raw command door, where it is read.
LEVELING_WORDS = frozenset({"G28", "G29", "G32", "G33", "G34", "G80", "M420"})
LEVELING_MACROS = frozenset({"BED_MESH_CALIBRATE", "Z_TILT_ADJUST", "QUAD_GANTRY_LEVEL", "SCREWS_TILT_CALCULATE"})
_MACRO_CALL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\s+[A-Za-z_][A-Za-z0-9_]*=[A-Za-z0-9_.+-]+)*$")
_NOT_A_LEVELING_COMMAND = (
    "A leveling command is one line that levels the bed, such as `G29` or "
    "`BED_MESH_CALIBRATE`."
)


def leveling_command_refusal(command: Any, printer_id: str | None = None) -> str | None:
    """Why *command* cannot be a leveling command, or ``None`` when it can.

    It must start with a word from the fixed table, and the whole line must
    pass the check every command sent to a printer passes, against
    *printer_id*'s own rules when the printer's model is known.
    """
    from kiln.gcode import validate_commands

    text = command.strip() if isinstance(command, str) else ""
    if not text or "\n" in text or "\r" in text:
        return _NOT_A_LEVELING_COMMAND
    first = text.split()[0].upper()
    if first in LEVELING_MACROS:
        if not _MACRO_CALL_RE.match(text):
            return _NOT_A_LEVELING_COMMAND
    elif first not in LEVELING_WORDS:
        return (
            f"Kiln will not save or send `{text}` as a leveling command: a leveling "
            "command runs with nobody reading it, so it can only be one that levels "
            "the bed, such as `G29` or `BED_MESH_CALIBRATE`."
        )
    verdict = validate_commands([text], printer_id or None, macros=True)
    if verdict.valid and len(verdict.commands) == 1:
        return None
    return (
        f"Kiln will not send `{text}` as a leveling command: it does more than "
        "level the bed, and a saved leveling command runs with nobody reading it."
    )


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class LevelingPolicy:
    """Configuration for automatic bed leveling triggers."""

    enabled: bool = False
    max_prints_between_levels: int = 10
    max_hours_between_levels: float = 48.0
    temp_delta_trigger: float = 5.0
    auto_before_first_print: bool = True
    gcode_command: str = "G29"  # or "BED_MESH_CALIBRATE" for Klipper

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LevelingPolicy:
        """Create a policy from a dict (e.g. from settings)."""
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


@dataclass
class LevelingStatus:
    """Current bed leveling state for a printer."""

    printer_name: str
    last_leveled_at: float | None = None
    prints_since_level: int = 0
    needs_leveling: bool = False
    trigger_reason: str | None = None
    policy: LevelingPolicy | None = None
    mesh_point_count: int | None = None
    mesh_variance: float | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.policy:
            d["policy"] = self.policy.to_dict()
        return d


# ---------------------------------------------------------------------------
# Bed level manager
# ---------------------------------------------------------------------------


class BedLevelManager:
    """Manages bed leveling policies and triggers.

    Parameters:
        db: Optional :class:`~kiln.persistence.KilnDB` for persisting
            leveling history.
        event_bus: Optional :class:`~kiln.events.EventBus` for event
            integration.
        registry: Optional :class:`~kiln.registry.PrinterRegistry` for
            looking up printers.
    """

    def __init__(
        self,
        db: Any = None,
        event_bus: Any = None,
        registry: Any = None,
    ) -> None:
        self._db = db
        self._bus = event_bus
        self._registry = registry
        self._lock = threading.Lock()
        # In-memory policy + counter storage (keyed by printer_name)
        self._policies: dict[str, LevelingPolicy] = {}
        self._prints_since: dict[str, int] = {}

    def subscribe_events(self) -> None:
        """Subscribe to job completion events on the event bus."""
        if self._bus is None:
            return
        self._bus.subscribe(EventType.JOB_COMPLETED, self._on_job_completed)

    def _on_job_completed(self, event: Any) -> None:
        """Handler for job completion events — increments print counter."""
        printer_name = event.data.get("printer_name")
        if not printer_name:
            return
        with self._lock:
            self._prints_since[printer_name] = self._prints_since.get(printer_name, 0) + 1
        # Check if leveling is now needed
        status = self.check_needed(printer_name)
        if status.needs_leveling and self._bus is not None:
            self._bus.publish(
                EventType.LEVELING_NEEDED,
                data=status.to_dict(),
                source=f"printer:{printer_name}",
            )

    # -- policy management ----------------------------------------------

    def set_policy(
        self,
        printer_name: str,
        policy: LevelingPolicy,
    ) -> None:
        """Set the leveling policy for a printer."""
        with self._lock:
            self._policies[printer_name] = policy
        # Persist via settings table
        if self._db is not None:
            import json

            self._db.set_setting(
                f"leveling_policy:{printer_name}",
                json.dumps(policy.to_dict()),
            )

    def get_policy(self, printer_name: str) -> LevelingPolicy:
        """Get the leveling policy for a printer (or default)."""
        return self._saved_policy(printer_name) or LevelingPolicy()

    def _saved_policy(self, printer_name: str) -> LevelingPolicy | None:
        """The policy set for *printer_name*, or ``None`` when none was set."""
        with self._lock:
            cached = self._policies.get(printer_name)
            if cached is not None:
                return cached

        # Try loading from DB
        if self._db is not None:
            import json

            raw = self._db.get_setting(f"leveling_policy:{printer_name}")
            if raw:
                try:
                    policy = LevelingPolicy.from_dict(json.loads(raw))
                    with self._lock:
                        self._policies[printer_name] = policy
                    return policy
                except (json.JSONDecodeError, TypeError):
                    pass

        return None

    # -- status checks --------------------------------------------------

    def check_needed(self, printer_name: str, *, also: Sequence[str] = ()) -> LevelingStatus:
        """Evaluate whether bed leveling is needed for a printer.

        *also* names the other names the same machine is known by
        (:func:`kiln.registry.printer_names`): the policy is the first one
        set under any of its names, the last leveling the newest under any,
        and the prints since it are counted under every one.
        """
        names = list(dict.fromkeys(n for n in (printer_name, *also) if n))
        policy = next((p for p in map(self._saved_policy, names) if p is not None), LevelingPolicy())
        last_record = None
        if self._db is not None:
            for name in names:
                record = self._db.last_leveling(name, leveled_only=True)
                if record and (last_record is None or record["started_at"] > last_record["started_at"]):
                    last_record = record

        last_leveled_at = last_record["started_at"] if last_record else None

        # Per name, the most any record says: the prints this process saw
        # finish, the prints on record, and the prints Kiln started, so the
        # count survives a restart and is the same in every process.
        prints_since = 0
        for name in names:
            with self._lock:
                counted = self._prints_since.get(name, 0)
            if self._db is not None:
                try:
                    counted = max(
                        counted,
                        _prints_on_record_since(self._db, name, last_leveled_at),
                        _prints_started_since(self._db, name, last_leveled_at),
                    )
                except Exception:  # noqa: BLE001 -- a count that cannot be read adds nothing
                    logger.debug("prints since leveling not read", exc_info=True)
            prints_since += counted

        needs = False
        reason = None

        # Mesh stats if available
        mesh_points = None
        mesh_var = None
        if last_record and last_record.get("mesh_data"):
            mesh = last_record["mesh_data"]
            if isinstance(mesh, dict):
                points = mesh.get("probed_matrix") or mesh.get("points")
                if isinstance(points, list):
                    flat = []
                    for row in points:
                        if isinstance(row, list):
                            flat.extend(row)
                        else:
                            flat.append(row)
                    # Filter to only numeric values to prevent type errors
                    flat = [v for v in flat if isinstance(v, (int, float))]
                    if flat:
                        mesh_points = len(flat)
                        mean = sum(flat) / len(flat)
                        mesh_var = sum((x - mean) ** 2 for x in flat) / len(flat)

        if not policy.enabled:
            return LevelingStatus(
                printer_name=printer_name,
                last_leveled_at=last_leveled_at,
                prints_since_level=prints_since,
                needs_leveling=False,
                policy=policy,
                mesh_point_count=mesh_points,
                mesh_variance=round(mesh_var, 6) if mesh_var is not None else None,
            )

        # Check first-print condition
        if policy.auto_before_first_print and last_leveled_at is None:
            needs = True
            reason = "No leveling history found (first print)"

        # Check prints threshold
        if not needs and prints_since >= policy.max_prints_between_levels:
            needs = True
            reason = f"Prints since last level ({prints_since}) >= threshold ({policy.max_prints_between_levels})"

        # Check time threshold
        if not needs and last_leveled_at is not None:
            hours_since = (time.time() - last_leveled_at) / 3600.0
            if hours_since >= policy.max_hours_between_levels:
                needs = True
                reason = f"Hours since last level ({hours_since:.1f}) >= threshold ({policy.max_hours_between_levels})"

        return LevelingStatus(
            printer_name=printer_name,
            last_leveled_at=last_leveled_at,
            prints_since_level=prints_since,
            needs_leveling=needs,
            trigger_reason=reason,
            policy=policy,
            mesh_point_count=mesh_points,
            mesh_variance=round(mesh_var, 6) if mesh_var is not None else None,
        )

    # -- trigger leveling -----------------------------------------------

    def trigger_level(
        self,
        printer_name: str,
        adapter: Any,
        triggered_by: str = "manual",
        printer_id: str | None = None,
    ) -> dict[str, Any]:
        """Level the bed through :func:`kiln.level_bed.level_bed`.

        ``success`` is true only for a ``leveled`` verdict.

        Args:
            printer_name: Target printer name.
            adapter: The :class:`~kiln.printers.base.PrinterAdapter` instance.
            triggered_by: Source of the trigger (manual, auto_prints, etc.).
            printer_id: The printer's model, when known, so its own command
                rules are applied to the leveling command.

        Returns:
            Dict with ``success``, ``message``, and timing info.

        Raises:
            PrinterEngagementError: Kiln is working with a different printer
                and declined this one.  Nothing was sent, so it is not
                recorded as a failed leveling.
        """
        # Probing needs a CLEAR bed: while a job is printing or paused the
        # plate carries a part, and G29 / BED_MESH_CALIBRATE would drive
        # the probe into it.  Every trigger source (manual tool, auto
        # policy, future callers) passes through here, so the refusal
        # lives here.  A printer that does not say whether it is printing
        # may be: it is refused as well.
        from kiln.gcode import print_in_flight, unread_refusal
        from kiln.printers.base import PrinterStatus

        live = None
        with contextlib.suppress(Exception):
            live = adapter.get_state()
        # `is True` and not merely truthy: a duck-typed adapter's attribute
        # must not read as "occupied" just by existing.
        if getattr(live, "is_occupied", False) is True:
            doing = live.effective_state.value
            aged = (
                " (from a reading that has gone stale — check the machine)"
                if live.state is PrinterStatus.STALE
                else ""
            )
            return {
                "success": False,
                "message": (
                    f"Refused to level the bed: printer '{printer_name}' is "
                    f"{doing}{aged} and the plate carries a print — "
                    f"probing would drive the nozzle into it.  Level after "
                    f"the job finishes and the plate is clear."
                ),
                "state": live.state.value,
                "verdict": "not_leveled",
            }
        if print_in_flight(adapter) == "unread":
            return {
                "success": False,
                "message": unread_refusal("level the bed: leveling drives the nozzle down to the plate"),
                "verdict": "not_leveled",
            }

        policy = self.get_policy(printer_name)
        command = policy.gcode_command
        # A command saved before this check existed is still read here.
        if (refused := leveling_command_refusal(command, printer_id)) is not None:
            return {
                "success": False,
                "message": f"{refused} Nothing was sent to the printer. Set a leveling command with `set_leveling_policy`.",
                "verdict": "not_leveled",
            }

        started_at = time.time()

        if self._bus is not None:
            self._bus.publish(
                EventType.LEVELING_TRIGGERED,
                data={
                    "printer_name": printer_name,
                    "command": command,
                    "triggered_by": triggered_by,
                },
                source=f"printer:{printer_name}",
            )

        try:
            from kiln.level_bed import LEVELED, NOT_LEVELED, level_bed, signin_fields

            outcome = level_bed(adapter, command=command, printer_id=printer_id)
            completed_at = time.time()
            duration = round(completed_at - started_at, 2)
            mesh_data = outcome.mesh_data

            if self._db is not None:
                self._db.save_leveling(
                    {
                        "printer_name": printer_name,
                        "triggered_by": triggered_by,
                        "started_at": started_at,
                        "completed_at": completed_at,
                        "success": outcome.leveled,
                        "mesh_data": mesh_data if outcome.leveled else None,
                        "trigger_reason": triggered_by if outcome.leveled else outcome.verdict,
                    }
                )

            if outcome.verdict == LEVELED:
                with self._lock:
                    self._prints_since[printer_name] = 0

            if self._bus is not None and outcome.verdict == LEVELED:
                self._bus.publish(
                    EventType.LEVELING_COMPLETED,
                    data={"printer_name": printer_name, "duration_seconds": duration},
                    source=f"printer:{printer_name}",
                )
            elif self._bus is not None and outcome.verdict == NOT_LEVELED:
                self._bus.publish(
                    EventType.LEVELING_FAILED,
                    data={"printer_name": printer_name, "error": outcome.message},
                    source=f"printer:{printer_name}",
                )

            return {
                "success": outcome.leveled,
                "verdict": outcome.verdict,
                "message": outcome.message,
                "commands_sent": list(outcome.commands_sent),
                "duration_seconds": duration,
                "mesh_data": mesh_data,
                **signin_fields(outcome.message),
            }

        except Exception as exc:
            from kiln.printers.engagement import refusal_in_flight

            if refusal_in_flight(exc) is not None:
                # Kiln declined this machine, so nothing was sent and nothing
                # failed: no failed leveling on record, and the caller answers
                # with the refusal's own words.
                raise
            logger.error("Bed leveling failed on %s: %s", printer_name, exc)
            if self._db is not None:
                self._db.save_leveling(
                    {
                        "printer_name": printer_name,
                        "triggered_by": triggered_by,
                        "started_at": started_at,
                        "completed_at": time.time(),
                        "success": False,
                        "mesh_data": None,
                        "trigger_reason": str(exc),
                    }
                )

            if self._bus is not None:
                self._bus.publish(
                    EventType.LEVELING_FAILED,
                    data={
                        "printer_name": printer_name,
                        "error": _plain_words.sentence(exc),
                        **_plain_words.detail_field(exc),
                    },
                    source=f"printer:{printer_name}",
                )

            return {
                "success": False,
                "message": f"The bed leveling didn't finish: {_plain_words.said(exc)}.",
                **_plain_words.detail_field(exc),
            }


def _prints_on_record_since(db: Any, printer_name: str, since: float | None) -> int:
    """The prints on record for *printer_name* that finished since *since*
    (every one with *since* ``None``)."""
    query = "SELECT COUNT(*) FROM print_history WHERE printer_name = ?"
    params: tuple[Any, ...] = (printer_name,)
    if since is not None:
        query += " AND COALESCE(completed_at, created_at) >= ?"
        params = (printer_name, since)
    row = db._conn.execute(query, params).fetchone()
    return int(row[0]) if row else 0


#: The setting each printer's print starts are kept under, by registered name.
PRINTS_STARTED_PREFIX = "leveling_prints:"
#: How many start times are kept per printer, newest last.
_STARTS_KEPT = 500


def note_print_started(adapter: Any, *, db: Any = None, now: float | None = None) -> None:
    """Count a print Kiln started on *adapter* toward its leveling schedule.

    Called by the start step once a print has started, so a print counts
    whichever door started it.  Kept under the name the printer is
    registered under.  Never raises.
    """
    try:
        import json

        from kiln.printers.base import outcome_printer_name

        name = outcome_printer_name(adapter)
        if db is None:
            from kiln import persistence

            db = persistence.get_db()
        starts = _starts_on_record(db, name)
        starts.append(time.time() if now is None else now)
        db.set_setting(PRINTS_STARTED_PREFIX + name, json.dumps(starts[-_STARTS_KEPT:]))
    except Exception:  # noqa: BLE001 -- a count not kept never stops a print
        logger.debug("print start not counted for leveling", exc_info=True)


def _starts_on_record(db: Any, printer_name: str) -> list[float]:
    """The start times kept for *printer_name*, oldest first."""
    import json

    raw = db.get_setting(PRINTS_STARTED_PREFIX + printer_name)
    if not raw:
        return []
    try:
        values = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(values, list):
        return []
    return [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]


def _prints_started_since(db: Any, printer_name: str, since: float | None) -> int:
    """The prints Kiln started on *printer_name* since *since* (every one
    kept with *since* ``None``)."""
    starts = _starts_on_record(db, printer_name)
    return len(starts) if since is None else sum(1 for t in starts if t >= since)


#: The code a start nobody asked for carries when the person's leveling
#: schedule says the bed is due to be leveled.
LEVELING_DUE_CODE = "LEVELING_DUE"


def _why_due(status: LevelingStatus) -> str:
    """Which part of the person's schedule says leveling is due, in words."""
    policy = status.policy or LevelingPolicy()
    if status.last_leveled_at is None and policy.auto_before_first_print:
        return "Kiln has no record of it being leveled"
    if status.prints_since_level >= policy.max_prints_between_levels:
        count = status.prints_since_level
        return f"{count} print{'s' if count != 1 else ''} since it was last leveled"
    if status.last_leveled_at is not None:
        hours = round((time.time() - status.last_leveled_at) / 3600.0)
        return f"{hours} hour{'s' if hours != 1 else ''} since it was last leveled"
    return "its schedule says so"


def unattended_refusal(adapter: Any, a_person_asked: bool, *, db: Any = None) -> dict[str, str] | None:
    """The refusal for a start no person asked for in the call making it, on
    a printer whose leveling schedule (:meth:`BedLevelManager.set_policy`)
    says the bed is due to be leveled; ``None`` otherwise.  The schedule and
    the records are read under every name the machine is known by.  A
    schedule that cannot be read refuses nothing."""
    if a_person_asked:
        return None
    try:
        name = getattr(adapter, "_kiln_registered_name", None) or None
        if not name:
            return None
        if db is None:
            from kiln import persistence

            db = persistence.get_db()
        from kiln.registry import printer_names

        status = BedLevelManager(db=db).check_needed(name, also=printer_names(adapter))
        if not status.needs_leveling:
            return None
        return {
            "reason": (
                f"Your leveling schedule says {name} is due to be leveled ({_why_due(status)}), and nobody "
                "is there to level it, so Kiln did not start this print without you. Level the bed with "
                "`trigger_bed_level`, or start the print yourself."
            ),
            "code": LEVELING_DUE_CODE,
        }
    except Exception:  # noqa: BLE001 -- a check that cannot run refuses nothing
        logger.debug("leveling schedule not read at start", exc_info=True)
        return None

