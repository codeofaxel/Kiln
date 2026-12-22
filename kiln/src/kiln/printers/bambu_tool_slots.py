"""The codes of a Bambu printer whose filament slots each feed a tool of their own.

A slot that ran out is a pause: the print waits for filament and goes on.  A
tool the printer could not pick up, put back or push plastic through is a
fault, said with the tool it is about and what to do at the printer.
"""

from __future__ import annotations

import re
from typing import Any

__all__ = ["load_ask_of", "load_ask_said", "runout_of", "tool_fault", "tool_fault_reading"]

#: The screen code of such a unit: the slot, counted from 0, then what happened.
_SCREEN = re.compile(r"2A0([0-8])([0-9A-F]{4})")
#: The health code of the same: the slot in its second group.
_HEALTH = re.compile(r"2A00([27])([0-8])0000020([0-9A-F]{3})")

_RAN_OUT = frozenset({"8005", "8006", "8011", "801A"})
#: The printer asking for the filament of a slot to be pushed into its tool, as a hand load does.
_PUSH_IT_IN = frozenset({"C006"})
_RAN_OUT_HEALTH = frozenset({("2", "001"), ("2", "002"), ("7", "007")})

_NOT_EXTRUDING = frozenset({"8007", "800F", "8013", "8019"})
_NOT_PICKED = frozenset({"8032", "8040", "8041", "8046", "8049", "804A"})
#: A tool the printer could not pick up, whichever it was.
_NOT_PICKED_ANY = frozenset({"0300405A"})


def _digits(code: Any) -> str:
    if isinstance(code, bool) or code is None:
        return ""
    if isinstance(code, int):
        return f"{code:08X}" if code > 0 else ""
    return "".join(c for c in str(code).upper() if c in "0123456789ABCDEF")


def runout_of(code: Any) -> int | None:
    """The slot, counted from 1, *code* says ran out or holds no filament; ``None`` for any other code."""
    digits = _digits(code)
    if (found := _SCREEN.fullmatch(digits)) and found.group(2) in _RAN_OUT:
        return int(found.group(1)) + 1
    if (found := _HEALTH.fullmatch(digits)) and (found.group(1), found.group(3)) in _RAN_OUT_HEALTH:
        return int(found.group(2)) + 1
    return None


def load_ask_of(code: Any) -> int | None:
    """The slot, counted from 1, whose filament *code* asks a person to push
    into its tool; ``None`` for any other code."""
    found = _SCREEN.fullmatch(_digits(code))
    return int(found.group(1)) + 1 if found and found.group(2) in _PUSH_IT_IN else None


def load_ask_said(code: Any) -> str | None:
    """The sentence for a hand-load ask *code* names, or ``None``."""
    slot = load_ask_of(code)
    if slot is None:
        return None
    return (
        f"The printer is asking for the filament in slot {slot} to be pushed into its tool. Push it in "
        "until the printer takes it; the printer goes on by itself. This is a request, not a fault."
    )


def tool_fault(code: Any) -> tuple[str, int | None] | None:
    """``("not_picked" | "not_extruding", tool)`` for a code about one tool,
    counted from 1 (``None`` where the code names no tool), else ``None``."""
    digits = _digits(code)
    if digits in _NOT_PICKED_ANY:
        return "not_picked", None
    found = _SCREEN.fullmatch(digits)
    if found is None:
        return None
    tool = int(found.group(1)) + 1
    if found.group(2) in _NOT_PICKED:
        return "not_picked", tool
    return ("not_extruding", tool) if found.group(2) in _NOT_EXTRUDING else None


def tool_fault_reading(code: Any) -> str | None:
    """What a fault of one tool means and what to do, in plain words."""
    fault = tool_fault(code)
    if fault is None:
        return None
    kind, number = fault
    tool = f"tool {number}" if number else "a tool"
    if kind == "not_picked":
        return (
            f"The printer couldn't pick up {tool} or put it back on its rack. Keep your hands out until it has "
            "stopped moving, seat the tool in its own place on the rack until it clicks, then go on from the "
            "printer's screen."
        )
    return (
        f"No plastic is coming out of {tool}. Follow the printer's screen: push its filament forward gently, or "
        "pull it out, cut the end flat and push it back in."
    )
