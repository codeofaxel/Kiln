"""The Bambu codes that name a pause, a cancel or a notice, not a fault.

A door is open, a person pressed pause, or the sliced file asked for one: the
printer reads as paused, no failure is recorded and there is nothing to clear.
A canceled print is neither a success nor a failure.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from kiln.printers.bambu_tool_slots import runout_of

__all__ = ["Pause", "names_a_cancel", "notice_said", "only_a_cancel", "pause_kind_of", "pause_named_by", "stopped_by_a_fault"]


@dataclass(frozen=True)
class Pause:
    """One pause: what kind, what happened and what to do next.

    *fix* is what to put right first, on its own; ``None`` when nothing is.
    """

    kind: str
    happened: str
    next: str
    fix: str | None = None


_RESUME = "tap Resume on the printer's screen or use `resume_print`"

_DOOR = Pause(
    kind="door",
    happened="The front door or top cover is open.",
    next=f"Close the front door and top cover, then {_RESUME}.",
    fix="Close the front door and top cover.",
)
_PERSON = Pause(
    kind="person",
    happened="Someone paused it, at the printer or from an app.",
    next=f"When you are ready to go on, {_RESUME}.",
)
_FILE = Pause(
    kind="file",
    happened="The sliced file has a pause at this point.",
    next=f"Do what the pause is there for, then {_RESUME}.",
    fix="Do what the pause is there for.",
)

#: Hex digits of the screen code (8) or of the health code (16) -> the pause.
_PAUSES: dict[str, Pause] = {
    "03008042": _DOOR,
    "0300800F": _DOOR,
    "0300960000010001": _DOOR,
    "03008001": _PERSON,
    "03008013": _FILE,
}


def pause_kind_of(reading: Any) -> str | None:
    """The ``pause_kind`` a printer state carries, whether it is the state
    itself or its serialized form; ``None`` when it names no pause."""
    kind = reading.get("pause_kind") if isinstance(reading, dict) else getattr(reading, "pause_kind", None)
    return kind if isinstance(kind, str) and kind else None


#: The screen codes whose own sentence is that the job was canceled.
_CANCELS: frozenset[int] = frozenset({0x0300_400C, 0x0500_400E})
#: The level a health code's third group carries for a fault that stops the printer.
_STOPPING_LEVEL = 1


#: The third group of a health code the printer reports while it carries on.
_CARRIES_ON = "0003"
_SPOOLS = r"(?:07[0-9A-F]{2}|18[0-9A-F]{2}|2A00)"
#: ``(the code's first two groups, its last group)`` -> what the notice says.
#: Others of that level stay faults: some are about the print itself, and a
#: full, read-only or unformatted card can hold the file being printed.
_NOTICES: tuple[tuple[re.Pattern[str], re.Pattern[str], str], ...] = tuple(
    (re.compile(where), re.compile(which), said)
    for where, which, said in (
        ("05000100", "0007", "There is no storage stick in the printer, so it can't record a timelapse."),
        ("05000100", "0015", "The space the printer keeps for timelapses is running low, so one may not be recorded."),
        (_SPOOLS + "2[0-9A-F]00", "0002", "A spool ran out, and the printer switched to another one with the same "
                                          "filament."),
        (_SPOOLS + "5600", "0001", "The filament unit is cooling down after drying."),
        ("05010400", "0002|0004|0005", "The printer asks for its rods or rails to be cleaned and lubricated."),
        ("29000000", "0001", "The air filter is near the end of its life."),
        ("05000400", "0057", "The print is done, and the printer is cleaning the air."),
    )
)


def notice_said(code: Any) -> str | None:
    """The sentence for a health code that is a notice the printer carries on
    through, or ``None`` for a fault and for any code Kiln cannot place."""
    digits = "".join(c for c in str(code).upper() if c in "0123456789ABCDEF")
    if len(digits) != 16 or digits[8:12] != _CARRIES_ON:
        return None
    return next(
        (said for where, which, said in _NOTICES if where.fullmatch(digits[:8]) and which.fullmatch(digits[12:])), None,
    )


def names_a_cancel(code: Any) -> bool:
    """Whether *code*, as the report's number, is the printer saying the print was canceled."""
    return isinstance(code, int) and not isinstance(code, bool) and code in _CANCELS


def stopped_by_a_fault(hms: Any, screen_code_before: Any = 0) -> bool:
    """Whether a fault was showing as a print was canceled, so who ended it cannot be told.

    *hms* is the report's own list; *screen_code_before* the screen code of
    the report before the cancel.
    """
    before = screen_code_before if isinstance(screen_code_before, int) else 0
    if before and not names_a_cancel(before) and pause_named_by(before) is None:
        return True
    for entry in hms if isinstance(hms, list) else []:
        attr, code = (entry.get("attr"), entry.get("code")) if isinstance(entry, dict) else (None, None)
        if not isinstance(attr, int) or not isinstance(code, int):
            continue
        if code >> 16 == _STOPPING_LEVEL and pause_named_by(f"{attr:08X}{code:08X}") is None:
            return True
    return False


def health_unread(hms: Any) -> bool:
    """Whether a report carries a health list Kiln cannot read.  A report with
    no list at all names nothing, and is read."""
    if hms is None:
        return False
    return not isinstance(hms, list) or any(
        not isinstance(entry, dict) or not all(isinstance(entry.get(key), int) for key in ("attr", "code"))
        for entry in hms
    )


def only_a_cancel(code: Any, hms: Any) -> bool:
    """Whether *code* says only that a print was canceled: no fault that stops
    the printer stands beside it, on a health list Kiln can read."""
    return names_a_cancel(code) and not stopped_by_a_fault(hms) and not health_unread(hms)


def pause_named_by(code: Any) -> Pause | None:
    """The pause *code* names, or ``None`` when it names anything else.

    *code* is the raw number a report carries, or the code in any spelling
    the printer's screen or Kiln writes it.
    """
    if isinstance(code, bool) or code is None:
        return None
    if (slot := runout_of(code)) is not None:
        return Pause(
            kind="filament",
            happened=f"The filament in slot {slot} ran out, or isn't pushed in.",
            next=(
                f"Load filament in slot {slot} and push it into its tool until the printer takes it, then go on "
                "from the printer's screen."
            ),
        )
    if isinstance(code, int):
        return _PAUSES.get(f"{code:08X}") if code > 0 else None
    return _PAUSES.get("".join(c for c in str(code).upper() if c in "0123456789ABCDEF"))
