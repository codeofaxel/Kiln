"""A printer stopped with the emergency stop starts nothing until the stop is cleared.

Read by the start step itself (:meth:`kiln.printers.base.PrinterAdapter.start_print`),
so every door that starts a print meets it, whoever asks.
"""

from __future__ import annotations

import logging
from typing import Any

from kiln.emergency import get_emergency_coordinator

logger = logging.getLogger(__name__)


#: The code a start refused on a stopped printer carries, the same one the
#: start tools give.
LATCHED_CODE = "E_STOP_LATCHED"
_LATCH_NAMES_ATTR = "_kiln_latch_names"


def also_latched_as(adapter: Any, *names: str) -> None:
    """Tell *adapter* the other names a stop for it may be filed under (a
    door that names the printer its own way).  Never raises."""
    try:
        setattr(adapter, _LATCH_NAMES_ATTR, tuple(n for n in names if isinstance(n, str) and n))
    except Exception:  # noqa: BLE001 -- a slotted adapter is checked under its own name
        logger.debug("latch names not set", exc_info=True)


def start_refusal(adapter: Any) -> dict[str, str] | None:
    """The refusal for any start on a printer whose emergency stop has not
    been cleared, asked for in person or not; ``None`` when it may start.

    Read under every name the machine is known by (the name it is
    registered under, ``"default"`` beside the saved printer's own name,
    the names a door gives it), from what every Kiln process has saved.
    A latch that cannot be read refuses nothing.
    """
    try:
        from kiln.printers.base import outcome_printer_name
        from kiln.registry import printer_names

        name = outcome_printer_name(adapter)
        coordinator = get_emergency_coordinator()
        status: dict[str, Any] = {}
        for latched_as in dict.fromkeys([name, *printer_names(adapter)]):
            status = coordinator.get_latch_status(latched_as)
            if bool(status.get("latched")):
                break
    except Exception:  # noqa: BLE001 -- an unreadable latch refuses nothing
        logger.debug("emergency latch not read at start", exc_info=True)
        return None
    if not bool(status.get("latched")):
        return None
    pending = [str(x) for x in (status.get("critical_interlocks_pending") or [])]
    still = f" These safety checks are still open: {', '.join(pending)}." if pending else ""
    return {
        "reason": (
            f"{name} was stopped with the emergency stop and the stop has not been cleared, so Kiln "
            f"starts nothing on it.{still} Check the printer, clear the stop with "
            "`clear_emergency_stop`, then start the print again."
        ),
        "code": LATCHED_CODE,
    }
