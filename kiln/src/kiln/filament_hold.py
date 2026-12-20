"""A print waits for a printer that is loading or unloading filament.

A printer reports filament it is moving while no job runs
(:class:`kiln.printers.base.FilamentActivity`).  A start that reaches such a
printer waits for the reading to clear, then goes ahead.

* A start waits up to :data:`WAIT_S`; the queue's own start waits up to
  :data:`QUEUE_WAIT_S`.  When the reading clears, the print starts and
  :func:`waited_note` says how long it waited.
* A reading still there at the end of the wait refuses the start with
  :data:`CODE`.  Nothing was sent to the printer.
* A person who starts again after the same reading has stood for
  :data:`STUCK_S` is taken at their word: the print starts.  A start nobody
  asked for in the call making it never is.
* An adapter that never reports such a reading is not read here at all.  A
  status that cannot be read, and any error here, let the print start as it
  would have.

Stop, pause, cancel and status never come through here.
"""

from __future__ import annotations

import logging
import threading
import time
from contextvars import ContextVar
from typing import Any

logger = logging.getLogger(__name__)

#: The code a start refused for moving filament answers with.
CODE = "FILAMENT_MOVING"
#: The longest a start waits for the reading to clear (seconds).
WAIT_S = 60.0
#: The longest the queue's own start waits (seconds).
QUEUE_WAIT_S = 600.0
#: Seconds between looks at the printer while waiting.
LOOK_EVERY_S = 5.0
#: How long one unchanged reading stands before a person's next start goes
#: ahead anyway (seconds).
STUCK_S = 300.0
#: The name the queue starts a print under.
_QUEUE = "scheduler"

_WAITED: ContextVar[str] = ContextVar("kiln_filament_hold_waited", default="")

#: Per printer: the reading first seen and when, for the stuck rule.  Process
#: memory only; lost on restart, which only makes the rule wait again.
_first_seen: dict[str, tuple[tuple[str, str], float]] = {}
_lock = threading.Lock()


def waited_note() -> str:
    """What the last start on this context waited for, or an empty string."""
    return _WAITED.get()


def _activity_of(adapter: Any) -> Any:
    state = adapter.get_state()
    activity = getattr(state, "filament_activity", None)
    kind = getattr(activity, "kind", None)
    return activity if isinstance(kind, str) and kind else None


def _key(activity: Any) -> tuple[str, str]:
    return (str(activity.kind), str(getattr(activity, "slot", "") or ""))


def _doing(activity: Any) -> str:
    slot = str(getattr(activity, "slot", "") or "")
    where = "" if not slot else (" from the external spool" if slot == "Ext" else f" from slot {slot}")
    return f"{'loading' if activity.kind == 'loading' else 'unloading'} filament{where}"


def _who_asked() -> tuple[bool, bool]:
    """(a person asked for this start in the call making it, it is the queue's)."""
    from kiln import print_signoff

    cleared = print_signoff.current()
    queue = cleared is not None and cleared.tool == _QUEUE
    return (not queue and print_signoff.a_person_asked_now(cleared)), queue


def hold_for_filament(adapter: Any, *, printer_name: str = "") -> dict[str, Any] | None:
    """Wait while *adapter* reports filament moving; a refusal in the
    pre-print gate's shape when it still does, else ``None``."""
    _WAITED.set("")
    if not getattr(adapter, "reports_filament_activity", False):
        return None
    try:
        activity = _activity_of(adapter)
        if activity is None:
            with _lock:
                _first_seen.pop(printer_name, None)
            return None
        person, queue = _who_asked()
        now = time.monotonic()
        with _lock:
            seen = _first_seen.get(printer_name)
            if seen is None or seen[0] != _key(activity):
                seen = (_key(activity), now)
                _first_seen[printer_name] = seen
        # The sentence names the printer as its owner does, never the
        # ``default`` alias the registry also knows it by.
        from kiln.registry import ACTIVE_ALIAS

        name = printer_name if printer_name and printer_name.strip().lower() != ACTIVE_ALIAS else "The printer"
        if person and now - seen[1] >= STUCK_S:
            with _lock:
                _first_seen.pop(printer_name, None)
            _WAITED.set(
                f"{name} still reported {_doing(activity)} when this print started. "
                "It was started because you asked again."
            )
            return None

        began = now
        limit = QUEUE_WAIT_S if queue else WAIT_S
        doing = _doing(activity)
        while time.monotonic() - began < limit:
            time.sleep(LOOK_EVERY_S)
            activity = _activity_of(adapter)
            if activity is None:
                with _lock:
                    _first_seen.pop(printer_name, None)
                waited = max(1, round(time.monotonic() - began))
                _WAITED.set(f"{name} was {doing}, so Kiln waited {waited} seconds before starting.")
                return None
            if _key(activity) != seen[0]:
                seen = (_key(activity), time.monotonic())
                with _lock:
                    _first_seen[printer_name] = seen
                doing = _doing(activity)
    except Exception:  # noqa: BLE001 -- a print goes on without it
        logger.debug("filament hold: could not read the printer; starting", exc_info=True)
        return None

    reason = (
        f"{name} is still {_doing(activity)}, so Kiln did not start the print. "
        "Nothing was sent to the printer."
    )
    if person:
        hint = (
            "Try again in a minute. If the printer is not moving filament and still "
            "says this in five minutes, start the same print again and Kiln will go ahead."
        )
    else:
        hint = "Someone at the printer needs to look at it before a print starts here by itself."
    return {
        "ok": False,
        "blocked": True,
        "code": CODE,
        "reason": reason,
        "override_hint": hint,
        "retryable": True,
        "filament_activity": activity.to_dict() if hasattr(activity, "to_dict") else None,
    }


def _reset_for_tests() -> None:
    with _lock:
        _first_seen.clear()
    _WAITED.set("")


__all__ = ["CODE", "LOOK_EVERY_S", "QUEUE_WAIT_S", "STUCK_S", "WAIT_S", "hold_for_filament", "waited_note"]
