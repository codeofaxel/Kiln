"""A cancel or a pause is a success only once the printer shows it.

:func:`cancel_print` and :func:`pause_print` send the command, then read the
printer: one that took it and does not show it gets ``success=False`` with
:data:`CODE_CANCEL_NOT_SHOWN` or :data:`CODE_PAUSE_NOT_SHOWN`.  Every door
calls these two, and their readings change no record of the print."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from dataclasses import replace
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
    PrinterStatus.PRINTING: "the printer still says it is printing",
    PrinterStatus.BUSY: "the printer still says it is busy",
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

_NOT_ANSWERED = "the printer has not answered since"
#: How a "not shown" answer ends when the print may still be running.
CHECK_AGAIN = "Check the printer again in a moment. If it is still printing then, {do} the print on the printer's own screen or web page."
#: What a cancel says of a printer that is still carrying it out.
CANCELING = "The printer is canceling the print. It stops once it has finished what it is doing."
#: The longest one reading is waited for when no time is left for more.
_ONE_LOOK_S: float = 2.0


def not_shown(result: Any) -> bool:
    """Whether *result* is a command Kiln sent and the printer did not show."""
    return getattr(result, "code", None) in (CODE_CANCEL_NOT_SHOWN, CODE_PAUSE_NOT_SHOWN)


def may_still_print(result: Any) -> bool:
    """Whether a not-shown *result* leaves the print possibly running."""
    return not_shown(result) and "If it is still printing then" in str(getattr(result, "message", ""))


def _reading(adapter: Any, left: float) -> PrinterStatus | None:
    """What the printer is doing now, a fault code beside it or not; ``None``
    when it could not be read in *left* seconds."""
    return look(adapter, left)[0]


def look(adapter: Any, left: float) -> tuple[PrinterStatus | None, Any]:
    """What the printer is doing now and the reading that says so, as a look
    that changes no record; ``(None, None)`` when unread in *left* seconds."""
    from kiln.emergency import _answer_within
    from kiln.printers.base import confirmed_state_of, looking_only, nothing_behind
    from kiln.printers.engagement import internal_read

    def read() -> Any:
        with internal_read(), looking_only():
            return adapter.get_state()

    try:
        state = _answer_within(left, read)
        if getattr(state, "cause", None) and not nothing_behind(state):
            return None, None
        status = confirmed_state_of(state)
    except Exception as exc:  # noqa: BLE001 -- a printer that cannot be read has shown nothing
        logger.debug("printer not read after a command: %s", exc)
        return None, None
    return (status, state) if isinstance(status, PrinterStatus) else (None, None)


#: Readings that say no print is running, for a watch that waits on a late pause.
NO_PRINT = _NO_PRINT


def _looks(adapter: Any, seconds: float, before: float) -> Iterator[PrinterStatus | None]:
    """A reading every :data:`SHOWS_EVERY_S` for *seconds*, never past
    *before* (monotonic), and one reading at least."""
    until = min(time.monotonic() + seconds, before)
    first = True
    while first or until - time.monotonic() >= SHOWS_EVERY_S / 2:
        if not first:
            time.sleep(max(0.0, min(SHOWS_EVERY_S, until - time.monotonic())))
        first = False
        yield _reading(adapter, max(until - time.monotonic(), _ONE_LOOK_S))


def cancel_not_shown(adapter: Any, before: float = float("inf"), within: float | None = None) -> str | None:
    """Why a printer sent a cancel is not known to have stopped its print,
    for a person, or ``None`` as soon as it reads as no longer printing.

    Read for *within* seconds (:data:`CANCEL_SHOWS_S` unless given)."""
    return _cancel_read(adapter, before, within)[0]


def _cancel_read(adapter: Any, before: float, within: float | None) -> tuple[str | None, PrinterStatus | None]:
    """:func:`cancel_not_shown`'s answer, and the reading that showed the cancel."""
    said = _NOT_ANSWERED
    for status in _looks(adapter, CANCEL_SHOWS_S if within is None else within, before):
        if status is None or status in _SAYS_NOTHING:
            said = _NOT_ANSWERED
        elif status in _STILL_ON:
            said = _STILL_ON[status]
        elif status is PrinterStatus.PAUSED:
            said = "the printer still says its print is paused, not canceled"
        elif status in _NO_PRINT:
            return None, status
        else:
            said = "the printer does not say whether it stopped"
    return f"Kiln sent the cancel, but {said}. {CHECK_AGAIN.format(do='cancel')}", None


def pause_not_shown(adapter: Any, before: float = float("inf"), within: float | None = None) -> str | None:
    """Why a printer sent a pause is not known to have paused, for a person,
    or ``None`` as soon as it reads as paused.

    Read for *within* seconds (:data:`PAUSE_SHOWS_S` unless given).  A printer
    that twice in a row reads as not printing, or says nothing of its print,
    is not read further."""
    said = _NOT_ANSWERED
    same, last = 0, None
    for status in _looks(adapter, PAUSE_SHOWS_S if within is None else within, before):
        same, last = (same + 1 if status == last else 1), status
        if status is PrinterStatus.PAUSED:
            return None
        if status is None or status in _SAYS_NOTHING:
            said = _NOT_ANSWERED
        elif status in _STILL_ON:
            said = _STILL_ON[status]
        elif same >= 2:
            break
    if last in _NO_PRINT:
        return (
            "Kiln sent the pause, and the printer now reads as not printing, so Kiln can't tell whether it "
            "paused or the print ended. Look at the printer."
        )
    if last is PrinterStatus.UNKNOWN:
        return "Kiln sent the pause. This printer does not tell Kiln whether it paused, so look at the printer."
    return f"Kiln sent the pause, but {said}. {CHECK_AGAIN.format(do='pause')}"


def note_asked_for(adapter: Any) -> None:
    """Note that the ending of the print on *adapter* was asked for."""
    from kiln.auto_record_hook import note_cancel_requested

    note_cancel_requested(adapter)


def cancel_print(adapter: Any, *, note: bool = True, within: float | None = None) -> PrintResult:
    """Cancel the print on *adapter*: the printer's own answer once it shows
    the print stopped, and an answer that says it does not otherwise.

    The ending is noted as asked for just before the command, as every
    deliberate stop does, unless *note* is false (a cancel sent again).
    Raises what the adapter's own cancel raises."""
    if note:
        note_asked_for(adapter)
    result = adapter.cancel_print()
    if getattr(result, "success", True) is False:
        return result
    why, read_as = _cancel_read(adapter, float("inf"), within)
    if why is None:
        if not note:
            note_asked_for(adapter)  # it stopped for a cancel sent again: an ending that was asked for
        if read_as is PrinterStatus.CANCELLING and isinstance(result, PrintResult):
            return replace(result, message=CANCELING)
        return result
    return CodedPrintResult(success=False, message=why, code=CODE_CANCEL_NOT_SHOWN)


def pause_print(adapter: Any, *, within: float | None = None) -> PrintResult:
    """Pause the print on *adapter*: the printer's own answer once it shows
    the print paused, and an answer that says it does not otherwise.

    Raises what the adapter's own pause raises."""
    result = adapter.pause_print()
    if getattr(result, "success", True) is False:
        return result
    why = pause_not_shown(adapter, within=within)
    if why is None:
        return result
    return CodedPrintResult(success=False, message=why, code=CODE_PAUSE_NOT_SHOWN)
