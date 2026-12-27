"""How a Bambu names an AMS tray — one rule, one place."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "AMS_HT_UNIT_IDS",
    "CHAINED_UNIT_IDS",
    "EXTERNAL_SPOOL_TRAY",
    "KIND_AMS_3H",
    "KIND_AMS_3P",
    "UNPICKED_COLOR",
    "KIND_UNKNOWN",
    "NO_TRAY",
    "TOOL_BOXES",
    "TOOL_STANDARD",
    "TOOL_THICK",
    "TRAYS_PER_UNIT",
    "ReadingSlot",
    "ToolBox",
    "TrayRef",
    "describe_tray_id",
    "feeding_record",
    "mapping_pairs",
    "read_extruder_slot",
    "read_tray_id",
    "reading_slots",
    "slot_name",
    "slot_numbers",
    "slot_tray_id",
    "spool_fields",
    "tool_box",
    "tool_kind",
    "tray_id",
    "tray_name",
    "unit_kind",
    "unit_label",
    "unit_name",
]

TRAYS_PER_UNIT = 4
#: ``tray_now`` / load ``target`` for the external spool holder.
EXTERNAL_SPOOL_TRAY = 254
#: ``tray_now`` for "nothing feeding"; the load ``target`` that unloads.
NO_TRAY = 255
CHAINED_UNIT_IDS = range(0, 16)
AMS_HT_UNIT_IDS = range(128, 136)

#: The kind a reading gives a unit the id rule does not name.  A chained
#: unit and an AMS HT carry no kind: their ids say what they are.
KIND_AMS_3P = "ams_3p"
KIND_AMS_3H = "ams_3h"
KIND_UNKNOWN = "unknown"


@dataclass(frozen=True)
class ToolBox:
    """A filament unit whose slots each feed a tool of their own; its slots
    are named together with the reading they came from."""

    kind: str
    #: The maker's name for it.
    label: str
    #: The kind code this unit reports itself by.
    info_type: int
    #: How many slots it has.
    slots: int
    #: The id a start uses for this unit's slots.
    first_tray: int
    #: Where this unit's slots are found in the printer's report.
    first_bit: int
    #: The slots, counted from 0, that Kiln starts a print from.
    prints_from: frozenset[int]
    feeds_tools: bool = False
    #: Whether the kind of a slot's tool is checked before a start.
    checks_tool_kind: bool = False

    @property
    def most_colors(self) -> int:
        """The most colors this unit prints in one job."""
        return len(self.prints_from)

    @property
    def numbers(self) -> str:
        """Those slots as a person numbers them: ``1 to 5``, ``1 to 7 and 9``."""
        return slot_numbers(self.prints_from)


#: Every such unit, by kind.
TOOL_BOXES: dict[str, ToolBox] = {
    box.kind: box
    for box in (
        ToolBox(
            KIND_AMS_3P, "AMS 3P", info_type=7, slots=7, first_tray=132, first_bit=37,
            prints_from=frozenset(range(5)),
        ),
        ToolBox(
            KIND_AMS_3H, "AMS 3H", info_type=6, slots=9, first_tray=28, first_bit=28,
            prints_from=frozenset(range(9)) - {7}, feeds_tools=True, checks_tool_kind=True,
        ),
    )
}
#: The color read as "not picked" on such a unit.
UNPICKED_COLOR = "474747"
#: What a tool is made for, in the word a sliced file names it by: ordinary
#: 1.75 mm filament, and 2.85 mm filament, which no slot holds.
TOOL_STANDARD = "Standard"
TOOL_THICK = "TPU285"
#: The same by the second letter of the type code the printer reports.
_TOOL_KINDS = {
    **dict.fromkeys("SAX", TOOL_STANDARD), **dict.fromkeys("HE", "High Flow"), "U": "TPU High Flow",
    "B": "E3D High Flow", "T": TOOL_THICK,
}
#: ``ams_mapping2`` for a filament no tray feeds.
_NO_PAIR = {"ams_id": NO_TRAY, "slot_id": NO_TRAY}

_LETTERS = "ABCDEFGHIJKLMNOP"
_VIRTUAL_UNITS = (EXTERNAL_SPOOL_TRAY, NO_TRAY)


def tray_id(unit: int, slot: int) -> int:
    """The printer's id for *slot* of *unit*."""
    unit = int(unit)
    slot = int(slot)
    if unit in AMS_HT_UNIT_IDS:
        if slot != 0:
            raise ValueError(f"an AMS HT (unit {unit}) has one slot, 0; slot {slot} does not exist")
        return unit
    if unit in CHAINED_UNIT_IDS and slot >= 0:
        return unit * TRAYS_PER_UNIT + slot
    raise ValueError(f"no Bambu AMS unit has id {unit} (chained units are 0-15, AMS HT 128-135)")


def _info_type(info: Any) -> int | None:
    """Bits 0-3 of a unit's ``info`` word, which the report writes in hex."""
    if isinstance(info, bool) or info is None:
        return None
    try:
        return int(str(info).strip(), 16) & 0xF
    except ValueError:
        return None


def unit_kind(unit: Any, info: Any = None) -> str | None:
    """What a unit the id rule does not name is, from its report ``info`` word.

    ``None`` for a chained unit or an AMS HT.  Any other id is one of
    :data:`TOOL_BOXES` when its ``info`` says so, and :data:`KIND_UNKNOWN`
    otherwise.
    """
    unit = _as_int(unit)
    if unit is None or unit in CHAINED_UNIT_IDS or unit in AMS_HT_UNIT_IDS:
        return None
    said = _info_type(info)
    return next((box.kind for box in TOOL_BOXES.values() if box.info_type == said), KIND_UNKNOWN)


def tool_kind(code: Any) -> str | None:
    """What a tool is made for, from the type code the printer reports for it
    (``HS01`` is :data:`TOOL_STANDARD`), in the word a sliced file uses;
    ``None`` for a tool that is no hotend or a code not known."""
    said = str(code or "").strip().upper()
    return _TOOL_KINDS.get(said[1]) if len(said) >= 4 and said[0] == "H" else None


def slot_tray_id(unit: int, slot: int, kind: str | None = None) -> int | None:
    """The id a start names *slot* of *unit* by; ``None`` on a unit of unknown kind."""
    unit, slot = int(unit), int(slot)
    if kind is None:
        return tray_id(unit, slot)
    box = TOOL_BOXES.get(kind)
    return box.first_tray + slot if box is not None and 0 <= slot < box.slots else None


def slot_name(unit: int, slot: int, kind: str | None = None) -> str:
    """The name a person reads for a slot: ``B2``, ``HT-A``, ``1`` on one of :data:`TOOL_BOXES`."""
    unit, slot = int(unit), int(slot)
    if kind is None:
        return tray_name(unit, slot)
    return str(slot + 1) if kind in TOOL_BOXES else f"{slot + 1} of unit {unit}"


def slot_numbers(slots: Iterable[int]) -> str:
    """Slots counted from 0 as a person numbers them: ``1 to 5``, ``1 to 7 and 9``."""
    runs: list[list[int]] = []
    for number in sorted(slot + 1 for slot in slots):
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    said = [str(run[0]) if len(run) == 1 else f"{run[0]} to {run[-1]}" for run in runs]
    return " and ".join([", ".join(said[:-1]), said[-1]] if len(said) > 1 else said)


def spool_fields(tray: dict[str, Any]) -> dict[str, Any]:
    """What a slot's report adds about the spool in it, under the printer's
    own names: its product line, its maker's code for the filament, and the
    colors of a spool of several (:func:`kiln.spool_said.from_bambu_tray`)."""
    from kiln.spool_said import from_bambu_tray

    said = from_bambu_tray(tray) or {}
    names = {"name": "tray_sub_brands", "code": "tray_info_idx", "colors": "cols"}
    return {name: said[key] for key, name in names.items() if key in said}


def unit_label(unit: int, kind: str | None = None) -> str:
    """The name of a unit: ``A``, ``HT-A``, ``AMS 3P``; empty for a unit of unknown kind."""
    if kind is None:
        return unit_name(unit)
    return TOOL_BOXES[kind].label if kind in TOOL_BOXES else ""


@dataclass(frozen=True)
class TrayRef:
    """A tray id read off the wire, resolved to what it names.

    ``tray_id`` is ``None`` only for a slot of a unit of unknown kind, which
    a report can name and a start cannot.
    """

    tray_id: int | None
    unit: int | None
    slot: int | None
    #: The slot's own name where the id rule does not give one.
    label: str = field(default="", compare=False)

    @property
    def external(self) -> bool:
        return self.tray_id == EXTERNAL_SPOOL_TRAY

    @property
    def none(self) -> bool:
        return self.tray_id == NO_TRAY

    @property
    def loaded_tray(self) -> bool:
        """A tray on a unit — something ``ams_mapping`` and the load command can name."""
        return self.unit is not None

    @property
    def name(self) -> str:
        """The vendor's own name: ``B2``, ``HT-A``, ``Ext``; empty for "no tray"."""
        if self.label:
            return self.label
        if self.unit is not None and self.slot is not None:
            return tray_name(self.unit, self.slot)
        return "Ext" if self.external else ""


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        value = int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            return None
        value = int(text)
    return value if isinstance(value, int) else None


def read_tray_id(value: Any, *, reading: Any = None, kinds: dict[int, str] | None = None) -> TrayRef | None:
    """Resolve a ``tray_now`` / ``target`` / ``ams_mapping`` value; ``None`` when it is not one.

    Given the printer's ``get_ams_status`` *reading*, a slot the reading lists under that id is the answer,
    whatever the id rule would make of the number.  *kinds* says the same of a raw report: the kind of each
    unit it lists that the id rule does not name (:func:`unit_kind`).
    """
    value = _as_int(value)
    if value is None:
        return None
    if value in (EXTERNAL_SPOOL_TRAY, NO_TRAY):
        return TrayRef(value, None, None)
    for found in reading_slots(reading):
        if found.tray_id == value:
            return found.ref
    if _names_other_units(reading):
        return None
    for unit, kind in (kinds or {}).items():
        box = TOOL_BOXES.get(kind)
        if box is not None and 0 <= value - box.first_tray < box.slots:
            slot = value - box.first_tray
            return TrayRef(value, unit, slot, slot_name(unit, slot, kind))
    if kinds:
        return None
    if value in AMS_HT_UNIT_IDS:
        return TrayRef(value, value, 0)
    if 0 <= value < len(CHAINED_UNIT_IDS) * TRAYS_PER_UNIT:
        unit, slot = divmod(value, TRAYS_PER_UNIT)
        return TrayRef(value, unit, slot)
    return None


def read_extruder_slot(value: Any, *, kinds: dict[int, str] | None = None) -> TrayRef | None:
    """Resolve a per-nozzle ``snow`` / ``star`` / ``spre`` value; ``None`` when it is not one.

    *kinds* is the kind of each unit the same report lists that the id rule
    does not name (:func:`unit_kind`); a slot on one of those is named by it.
    """
    value = _as_int(value)
    if value is None or value < 0 or value > 0xFFFF:
        return None
    unit, slot = value >> 8, value & 0xFF
    if slot == 0xFF:
        return TrayRef(NO_TRAY, None, None)
    kind = (kinds or {}).get(unit)
    if kind is not None:
        return TrayRef(slot_tray_id(unit, slot, kind), unit, slot, slot_name(unit, slot, kind))
    if unit in _VIRTUAL_UNITS:
        return TrayRef(EXTERNAL_SPOOL_TRAY, None, None)
    try:
        return TrayRef(tray_id(unit, slot), unit, slot)
    except ValueError:
        return None


def feeding_record(ref: TrayRef | None, source: str) -> dict[str, Any] | None:
    """The ``feeding`` entry an AMS report carries: ``None`` when nothing feeds."""
    if ref is None or ref.none:
        return None
    return {"tray_id": ref.tray_id, "unit": ref.unit, "slot": ref.slot, "name": ref.name, "source": source}


def unit_name(unit: int) -> str:
    """``A``-``P`` for a chained unit, ``HT-A``-``HT-H`` for an AMS HT."""
    unit = int(unit)
    if unit in AMS_HT_UNIT_IDS:
        return "HT-" + _LETTERS[unit - AMS_HT_UNIT_IDS.start]
    if unit in CHAINED_UNIT_IDS:
        return _LETTERS[unit]
    raise ValueError(f"no Bambu AMS unit has id {unit}")


def tray_name(unit: int, slot: int) -> str:
    """The name the vendor shows for a tray: ``A1``…``D4``, or ``HT-A`` (one slot)."""
    tray_id(unit, slot)  # refuse an impossible pair the same way
    unit = int(unit)
    if unit in AMS_HT_UNIT_IDS:
        return unit_name(unit)
    return f"{unit_name(unit)}{int(slot) + 1}"


def describe_tray_id(value: Any, *, reading: Any = None) -> str:
    """A tray id for a sentence: ``tray 5 (slot B2)``, ``the external spool``, ``no tray``.

    *reading* is the printer's ``get_ams_status`` reading (:func:`read_tray_id`).
    """
    ref = read_tray_id(value, reading=reading)
    if ref is None:
        return f"tray {value!r} (not an id this printer uses)"
    if ref.external:
        return "the external spool"
    if ref.none:
        return "no tray"
    return f"tray {ref.tray_id} (slot {ref.name})"


# ---------------------------------------------------------------------------
# A reading: the slots a ``get_ams_status`` answer lists
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReadingSlot:
    """One slot a ``get_ams_status`` reading lists."""

    unit: int
    slot: int
    #: The id a start names the slot by; ``None`` on a unit of unknown kind.
    tray_id: int | None
    name: str
    #: The unit's kind (:func:`unit_kind`); ``None`` for a chained unit or an AMS HT.
    kind: str | None
    #: The reading's own records of the slot and of its unit.
    tray: dict[str, Any] = field(compare=False)
    unit_record: dict[str, Any] = field(compare=False)

    @property
    def loaded(self) -> bool:
        """The slot reports a filament type."""
        return bool(str(self.tray.get("tray_type", "") or "").strip())

    @property
    def ref(self) -> TrayRef:
        return TrayRef(self.tray_id, self.unit, self.slot, self.name if self.kind is not None else "")

    @property
    def pair(self) -> dict[str, int]:
        """The slot as an ``ams_mapping2`` entry."""
        return {"ams_id": self.unit, "slot_id": self.slot}


def reading_slots(reading: Any) -> list[ReadingSlot]:
    """Every slot a ``get_ams_status`` reading lists, in the reading's order.

    A slot is numbered and named by its unit's kind when the reading states
    one, by the id rule otherwise; a slot neither can place is left out.
    """
    out: list[ReadingSlot] = []
    if not isinstance(reading, dict):
        return out
    for position, unit in enumerate(reading.get("units", []) or []):
        if not isinstance(unit, dict):
            continue
        unit_id = _as_int(unit.get("unit_id", position))
        if unit_id is None:
            unit_id = position
        kind = unit.get("kind") if isinstance(unit.get("kind"), str) else None
        for tray in unit.get("trays", []) or []:
            if not isinstance(tray, dict):
                continue
            slot = _as_int(tray.get("slot", -1))
            if slot is None or slot < 0:
                continue
            try:
                out.append(
                    ReadingSlot(
                        unit_id, slot, slot_tray_id(unit_id, slot, kind), slot_name(unit_id, slot, kind),
                        kind, tray, unit,
                    )
                )
            except ValueError:
                continue
    return out


def tool_box(reading: Any) -> ToolBox | None:
    """The unit of :data:`TOOL_BOXES` a ``get_ams_status`` reading lists, or ``None``."""
    return next((TOOL_BOXES[found.kind] for found in reading_slots(reading) if found.kind in TOOL_BOXES), None)


def _names_other_units(reading: Any) -> bool:
    """True when a reading lists a unit the id rule does not name."""
    return any(found.kind is not None for found in reading_slots(reading))


def mapping_pairs(mapping: Any, reading: Any) -> list[dict[str, int]] | None:
    """``ams_mapping2`` for *mapping*: each tray id as its unit and slot.

    ``None`` when the reading lists only units the id rule names (the list of
    ids says everything there), or when an entry is not a slot the reading lists.
    """
    slots = reading_slots(reading)
    if not any(found.kind is not None for found in slots) or not isinstance(mapping, list):
        return None
    by_id = {found.tray_id: found for found in slots if found.tray_id is not None}
    pairs: list[dict[str, int]] = []
    for entry in mapping:
        value = _as_int(entry) if entry != -1 else -1
        if value == -1:
            pairs.append(dict(_NO_PAIR))
        elif value in by_id:
            pairs.append(by_id[value].pair)
        else:
            return None
    return pairs
