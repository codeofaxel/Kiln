"""What Kiln's servers offer and ask at two moments on this computer.

When a printer has been added and has answered, every door that adds one
calls :func:`after_added`: the ``register_printer`` tool, ``kiln setup``,
``kiln auth`` and the first-printer step of ``kiln bridge enable``.  As a
print starts, :func:`print_started` asks again when the servers said to.

Kiln's servers decide whether anything is offered and write every word of
it; this module sends the moment, what the offers ledger holds for the
printer and the status just read, shows what comes back, and keeps the
ledger lines the servers send.  Up to two blocks come back:

* ``learn`` -- an offer of a short lesson that teaches Kiln this printer,
  with its ask, the answers on offer and the call for each;
* ``status_check`` -- what Kiln reads from the printer, and one yes/no
  question about it.

The ledger lines the servers send are the only thing that changes when
they are asked again.

Offline, signed out, or no answer: nothing is offered and nothing is held
up.  Never raises.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

logger = logging.getLogger(__name__)

LEARN_KEY = "learn"
STATUS_KEY = "status_check"

_ASKING: set[str] = set()
_LOCK = threading.Lock()
_TERMINAL_ASKS: ContextVar[bool] = ContextVar("kiln_terminal_asks", default=False)

__all__ = ["LEARN_KEY", "STATUS_KEY", "after_added", "ask_before_print", "print_started", "reading_of",
           "terminal_asks"]


def reading_of(adapter: Any, state: Any = None) -> dict[str, Any] | None:
    """The status just read from the printer, as the servers are sent it, or
    ``None`` when it did not answer."""
    try:
        if state is None:
            from kiln.printers.engagement import internal_read

            with internal_read():
                state = adapter.get_state()
        if state is None or not getattr(state, "connected", True):
            return None
        status = getattr(getattr(state, "state", None), "value", getattr(state, "state", None))

        def temp(value: Any) -> float | None:
            return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

        return {"connection": str(getattr(adapter, "name", "") or ""), "status": str(status or ""),
                "hotend_c": temp(getattr(state, "tool_temp_actual", None)),
                "bed_c": temp(getattr(state, "bed_temp_actual", None))}
    except Exception:  # noqa: BLE001 -- no reading is sent as none
        logger.debug("printer added: no reading", exc_info=True)
        return None


def _hosted() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001
        return False


def after_added(adapter: Any, printer_name: str | None, *, state: Any = None, ask_status: bool = True) -> dict[str, Any]:
    """The blocks for the printer just added, as fields to merge into the
    door's reply.  *state* is a status the door has already read; *ask_status*
    false leaves the status question for a door a person answers at."""
    try:
        from kiln import bench
        from kiln.plate_state import declared_model_of

        printer_id = declared_model_of(adapter)
        if _hosted() or not printer_id:
            return {}
        reading = reading_of(adapter, state) if ask_status else None
        offer = bench.ask_served_offer(adapter, printer_id, bench.ADDED, printer_name=printer_name, reading=reading)
        if offer is None:
            return {}
        bench.keep_served(bench.unit_of(adapter), offer.get("keep"))
        out: dict[str, Any] = {}
        if ask_status and isinstance(offer.get(STATUS_KEY), dict):
            out[STATUS_KEY] = offer[STATUS_KEY]
            bench.count("offered", bench.STATUS, bench.ADDED)
        learn = offer.get(LEARN_KEY)
        if isinstance(learn, dict):
            out[LEARN_KEY] = learn
            bench.count("offered", str(learn.get("lesson") or ""), bench.ADDED)
        return out
    except Exception:  # noqa: BLE001 -- the printer is added; a courtesy never undoes that
        logger.debug("printer added: nothing offered", exc_info=True)
        return {}


def ask_before_print(adapter: Any) -> dict[str, Any] | None:
    """As a print starts on the printer behind *adapter*: when a kept ledger
    line says to ask again now, ask Kiln's servers, keep the lines they send,
    and return the ``learn`` block they offer (``None`` when nothing is
    offered, nothing is due, or the servers did not answer, which leaves the
    line to ask at the next print).  One ask per printer at a time; the
    print is never held.  Never raises."""
    mine = None
    try:
        from kiln import bench
        from kiln.plate_state import declared_model_of
        from kiln.printers.base import outcome_printer_name

        unit = bench.unit_of(adapter)
        if _hosted() or not unit or not bench.calls_back(unit, bench.BEFORE_PRINT):
            return None
        with _LOCK:
            if unit in _ASKING:
                return None
            _ASKING.add(unit)
            mine = unit
        printer_id = declared_model_of(adapter)
        if not printer_id:
            return None
        offer = bench.ask_served_offer(adapter, printer_id, bench.BEFORE_PRINT,
                                       printer_name=outcome_printer_name(adapter))
        if offer is None:
            return None
        bench.keep_served(unit, offer.get("keep"))
        learn = offer.get(LEARN_KEY)
        if not isinstance(learn, dict):
            return None
        bench.count("offered", str(learn.get("lesson") or ""), bench.BEFORE_PRINT)
        return learn
    except Exception:  # noqa: BLE001
        logger.debug("printer added: nothing asked as the print starts", exc_info=True)
        return None
    finally:
        if mine:
            with _LOCK:
                _ASKING.discard(mine)


@contextmanager
def terminal_asks() -> Iterator[None]:
    """Around a print a terminal command starts: the terminal asks as the
    print starts (:func:`kiln.cli.printer_added_terminal.say_before_print`),
    so :func:`print_started` leaves the asking to it."""
    token = _TERMINAL_ASKS.set(True)
    try:
        yield
    finally:
        _TERMINAL_ASKS.reset(token)


def print_started(adapter: Any, file_name: str = "") -> None:
    """The print-started hook: on another thread, :func:`ask_before_print`,
    and keep what it offers for the person's next reply.  Inside
    :func:`terminal_asks` it does nothing.  Returns at once; never raises."""
    if _TERMINAL_ASKS.get():
        return
    try:
        from kiln import bench

        unit = bench.unit_of(adapter)
        if _hosted() or not unit or not bench.calls_back(unit, bench.BEFORE_PRINT):
            return
        threading.Thread(target=_keep_before_print, args=(adapter, unit), name="kiln-before-print-offer",
                         daemon=True).start()
    except Exception:  # noqa: BLE001 -- a start never turns into a fault
        logger.debug("printer added: nothing asked as the print starts", exc_info=True)


def _keep_before_print(adapter: Any, unit: str) -> None:
    from kiln import bench

    learn = ask_before_print(adapter)
    if learn is not None:
        bench.keep_for_next_reply(unit, learn)
