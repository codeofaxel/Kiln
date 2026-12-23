"""What a Bambu printer whose filament slots each feed a tool of their own says of its slots and tools.

A slot that ran out is a pause: the print waits for filament and goes on.  A tool the printer could not
pick up, put back or push plastic through is a fault, said with the tool and what to do at the printer.
The slots the printer took are held against the ones its start named (:class:`SlotsAsked`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from kiln.bambu_trays import NO_TRAY, read_extruder_slot, slot_name
from kiln.plain_words import listed

__all__ = [
    "NOZZLE_LEFT", "SLOTS_DIFFER_CODE", "SLOTS_LEFT", "SlotsAsked", "load_ask_of", "load_ask_said", "runout_of", "tool_fault",
    "tool_fault_reading",
]

#: A print whose printer took other slots than its start named.
SLOTS_DIFFER_CODE = "COLOR_SLOTS_DIFFER"
#: What Kiln did about that, and what the person can.
SLOTS_LEFT = (
    "Kiln left the print running. Tell Kiln to cancel it, or let it go on if those spools are right for it."
)


#: What Kiln did about a print made with another nozzle than its start named, and what the person can.
NOZZLE_LEFT = (
    "Kiln left the print running. Look at it now: tell Kiln to cancel it, or let it go on if it is printing well."
)


@dataclass
class SlotsAsked:
    """The slots one start named, held against the ones the printer says it took.

    The printer's report carries its own list for the job it runs, one entry
    per filament of the file.  It is held against the start only until the
    first layer: from then on the printer may move a filament itself.
    """

    #: The file the start named, without its folder.
    file_name: str
    #: When the start was sent, on the monotonic clock.
    sent_at: float
    #: The ``ams_mapping2`` the start carried.
    pairs: list[dict[str, int]]
    #: What each filament is to a person, by its place in the file: ``white PLA``.
    names: dict[int, str]
    #: ``None`` until the printer's list has been read, then whether it names the slots asked for.
    agrees: bool | None = None
    #: The sentence for a list that names others.
    said: str = ""
    #: The printer has reported this job as its own.
    ran: bool = False
    #: The print has laid its first layer.
    past_start: bool = False
    #: On a printer with a rack of hotends, the places a print from its right side alone was started with, and
    #: none for one that uses both sides; ``None`` on any other printer.
    nozzles: frozenset[int] | None = None
    #: The layer such a printer reported before the start, which it can repeat a moment into this job.
    layer_before: int = 0
    #: The printer counts this job's own layers.
    own_layers: bool = False
    #: The sentence for a print made with another nozzle.
    nozzle_said: str = ""

    def layer(self, reported: int) -> int:
        """The layer this job is at, 0 while the printer still repeats the one from before it."""
        self.own_layers = self.own_layers or self.nozzles is None or reported != self.layer_before
        return reported if self.own_layers else 0

    def read(self, mapping: Any, kinds: dict[int, str]) -> bool:
        """Hold *mapping*, the printer's list, against the start; ``True`` when it names another slot and nobody
        was told yet.  A list that says nothing of a filament this print uses decides nothing.  *kinds* is the
        kind of each unit the same report lists (:func:`kiln.bambu_trays.unit_kind`)."""
        if self.past_start or not isinstance(mapping, list):
            return False
        others: list[str] = []
        for i, pair in enumerate(self.pairs):
            unit, slot = pair["ams_id"], pair["slot_id"]
            if unit == NO_TRAY:
                continue
            took = mapping[i] if i < len(mapping) else None
            if not isinstance(took, int) or isinstance(took, bool) or took & 0xFF == 0xFF:
                return False
            if took != unit << 8 | slot:
                ref = read_extruder_slot(took, kinds=kinds)
                where = f"slot {ref.name}" if ref is not None and ref.slot is not None else "another feed"
                others.append(
                    f"{where} in place of slot {slot_name(unit, slot, kinds.get(unit))} for the "
                    f"{self.names.get(i) or f'filament {i + 1}'}"
                )
        told = self.said
        self.agrees = not others
        self.said = (
            f"The printer took {'another filament slot' if len(others) == 1 else 'other filament slots'} than Kiln "
            f"asked for: {listed(others, last='and', quoted=False)}."
        ) if others else ""
        return bool(self.said) and self.said != told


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
