"""A cancel or a pause is a success only once the printer shows it.

:func:`cancel_print` and :func:`pause_print` send the command and then read the printer.
The answer is the printer's own only when its reading agrees: a printer that
took the command and goes on saying it prints, or that cannot be read, gets
an answer that says so (``success=False``, :data:`CODE_CANCEL_NOT_SHOWN` or
:data:`CODE_PAUSE_NOT_SHOWN`), never "Print cancelled." or "Print paused.".

The readings are looks only (:func:`kiln.printers.base.looking_only`):
they change no record of the print.

Every door that cancels or pauses a print calls these two, never the
adapter's own methods of the same names
(``tests/test_a_cancel_or_pause_is_said_only_once_shown.py`` reads the
callers from the source).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from kiln.printers.base import CodedPrintResult, PrinterStatus, PrintResult

logger = logging.getLogger(__name__)

#: How long a printer is read for after it took a cancel.
CANCEL_SHOWS_S: float = 20.0
#: How long a printer is read for after it took a pause.
PAUSE_SHOWS_S: float = 30.0
#: The gap between two readings.
SHOWS_EVERY_S: float = 0.5

CODE_CANCEL_NOT_SHOWN = "CANCEL_NOT_SHOWN"
CODE_PAUSE_NOT_SHOWN = "PAUSE_NOT_SHOWN"

#: Readings that say a print is still on the printer.
_STILL_ON: dict[PrinterStatus, str] = {
    PrinterStatus.PRINTING: "it still says it is printing",
    PrinterStatus.BUSY: "it still says it is busy",
}
#: Readings that say nothing either way.
_SAYS_NOTHING: frozenset[PrinterStatus] = frozenset(
    {
        PrinterStatus.STALE,
        PrinterStatus.OFFLINE,
        PrinterStatus.UNAUTHORIZED,
        PrinterStatus.CONNECTION_LIMIT,
    }
)
#: Readings that say no print is running.
_NO_PRINT: frozenset[PrinterStatus] = frozenset(
    {PrinterStatus.IDLE, PrinterStatus.ERROR, PrinterStatus.CANCELLING}
)

_NOT_ANSWERED = "it has not answered since"


def not_shown(result: Any) -> bool:
    """Whether *result* is a command the printer took and did not show."""
    return getattr(result, "code", None) in (CODE_CANCEL_NOT_SHOWN, CODE_PAUSE_NOT_SHOWN)


def _reading(adapter: Any, left: float) -> Any:
    """The printer's status now, ``None`` when it could not be read in *left* seconds."""
    from kiln.emergency import _answer_within
    from kiln.printers.base import looking_only
    from kiln.printers.engagement import internal_read

    def read() -> Any:
        with internal_read(), looking_only():
            return adapter.get_state()

    try:
        state = _answer_within(left, read)
    except Exception as exc:  # noqa: BLE001 -- a printer that cannot be read has shown nothing
        logger.debug("printer not read after a command: %s", exc)
        return None
    if getattr(state, "cause", None):
        from kiln.printers.base import nothing_behind

        if not nothing_behind(state):
            return None
    status = getattr(state, "state", None)
    return status if isinstance(status, PrinterStatus) else None


def cancel_not_shown(adapter: Any, before: float = float("inf")) -> str | None:
    """Why a printer that took a cancel is not known to have stopped its
    print, for a person, or ``None`` as soon as it reads as no longer
    printing.

    Read for at most :data:`CANCEL_SHOWS_S`, and never past *before* on the
    monotonic clock.
    """
    until = min(time.monotonic() + CANCEL_SHOWS_S, before)
    said = _NOT_ANSWERED
    looked = False
    while (left := until - time.monotonic()) > 0:
        if looked and left < SHOWS_EVERY_S / 2:
            break  # too little time left for a reading: the last one stands
        looked = True
        status = _reading(adapter, left)
        if status is None or status in _SAYS_NOTHING:
            said = _NOT_ANSWERED
        elif status in _STILL_ON:
            said = _STILL_ON[status]
        elif status is PrinterStatus.PAUSED:
            said = "it still says its print is paused, not canceled"
        elif status is PrinterStatus.UNKNOWN:
            said = "it does not say whether it stopped"
        else:
            return None
        time.sleep(max(0.0, min(SHOWS_EVERY_S, until - time.monotonic())))
    return (
        f"The printer took the cancel, but {said}. Check the printer again in a moment. If it is still "
        "printing then, cancel the print on the printer's own screen."
    )


def pause_not_shown(adapter: Any, before: float = float("inf")) -> str | None:
    """Why a printer that took a pause is not known to have paused, for a
    person, or ``None`` as soon as it reads as paused.

    Read for at most :data:`PAUSE_SHOWS_S`, and never past *before* on the
    monotonic clock.  A printer that twice in a row says no print is running
    is not read further.
    """
    until = min(time.monotonic() + PAUSE_SHOWS_S, before)
    said = _NOT_ANSWERED
    no_print = 0
    looked = False
    while (left := until - time.monotonic()) > 0:
        if looked and left < SHOWS_EVERY_S / 2:
            break  # too little time left for a reading: the last one stands
        looked = True
        status = _reading(adapter, left)
        no_print = no_print + 1 if status in _NO_PRINT else 0
        if status is None or status in _SAYS_NOTHING:
            said = _NOT_ANSWERED
        elif status in _STILL_ON:
            said = _STILL_ON[status]
        elif status is PrinterStatus.UNKNOWN:
            said = "it does not say whether it paused"
        elif status in _NO_PRINT:
            if no_print >= 2:
                return "The printer took the pause, but it says no print is running now, so nothing is paused."
            said = "it says no print is running now"
        else:
            return None
        time.sleep(max(0.0, min(SHOWS_EVERY_S, until - time.monotonic())))
    return (
        f"The printer took the pause, but {said}. Check the printer again in a moment. If it is still "
        "printing then, pause the print on the printer's own screen."
    )


def cancel_print(adapter: Any) -> PrintResult:
    """Cancel the print on *adapter*: the printer's own answer once it shows
    the print stopped, and an answer that says it does not otherwise.

    The ending is noted as asked for just before the command, as every
    deliberate stop does.  Raises what the adapter's own cancel raises.
    """
    from kiln.auto_record_hook import note_cancel_requested

    note_cancel_requested(adapter)
    result = adapter.cancel_print()
    if getattr(result, "success", True) is False:
        return result
    why = cancel_not_shown(adapter)
    if why is None:
        return result
    return CodedPrintResult(success=False, message=why, code=CODE_CANCEL_NOT_SHOWN)


def pause_print(adapter: Any) -> PrintResult:
    """Pause the print on *adapter*: the printer's own answer once it shows
    the print paused, and an answer that says it does not otherwise.

    Raises what the adapter's own pause raises.
    """
    result = adapter.pause_print()
    if getattr(result, "success", True) is False:
        return result
    why = pause_not_shown(adapter)
    if why is None:
        return result
    return CodedPrintResult(success=False, message=why, code=CODE_PAUSE_NOT_SHOWN)
