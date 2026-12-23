"""How a Bambu names an AMS tray — one rule, one place."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "AMS_HT_UNIT_IDS",
    "CHAINED_UNIT_IDS",
    "EXTERNAL_SPOOL_TRAY",
    "KIND_AMS_3P",
    "PROVEN_AMS_3P_SLOTS",
    "UNPICKED_COLOR",
    "KIND_UNKNOWN",
    "NO_TRAY",
    "TRAYS_PER_UNIT",
    "ReadingSlot",
    "TrayRef",
    "describe_tray_id",
    "feeding_record",
    "mapping_pairs",
    "read_extruder_slot",
    "read_tray_id",
    "reading_slots",
    "slot_name",
    "slot_tray_id",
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
KIND_UNKNOWN = "unknown"
#: Bits 0-3 of a unit's ``info`` word in the printer's report, for an AMS 3P.
_AMS_3P_INFO_TYPE = 7
#: The AMS 3P slots, counted from 0, that a start names by tray id.
PROVEN_AMS_3P_SLOTS: frozenset[int] = frozenset(range(5))
#: The color an AMS 3P slot reports until somebody picks one on the printer.
UNPICKED_COLOR = "474747"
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

    ``None`` for a chained unit or an AMS HT.  Any other id is an AMS 3P when
    its ``info`` says so, and :data:`KIND_UNKNOWN` otherwise.
    """
    unit = _as_int(unit)
    if unit is None or unit in CHAINED_UNIT_IDS or unit in AMS_HT_UNIT_IDS:
        return None
    return KIND_AMS_3P if _info_type(info) == _AMS_3P_INFO_TYPE else KIND_UNKNOWN


def slot_tray_id(unit: int, slot: int, kind: str | None = None) -> int | None:
    """The id a start names *slot* of *unit* by; ``None`` on a unit of unknown kind."""
    unit, slot = int(unit), int(slot)
    if kind is None:
        return tray_id(unit, slot)
    if kind == KIND_AMS_3P and slot >= 0:
        return unit * TRAYS_PER_UNIT + slot
    return None


def slot_name(unit: int, slot: int, kind: str | None = None) -> str:
    """The name a person reads for a slot: ``B2``, ``HT-A``, ``1`` on an AMS 3P."""
    unit, slot = int(unit), int(slot)
    if kind is None:
        return tray_name(unit, slot)
    if kind == KIND_AMS_3P:
        return str(slot + 1)
    return f"{slot + 1} of unit {unit}"


def unit_label(unit: int, kind: str | None = None) -> str:
    """The name of a unit: ``A``, ``HT-A``, ``AMS 3P``; empty for a unit of unknown kind."""
    if kind is None:
        return unit_name(unit)
    return "AMS 3P" if kind == KIND_AMS_3P else ""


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


def read_tray_id(value: Any, *, reading: Any = None) -> TrayRef | None:
    """Resolve a ``tray_now`` / ``target`` / ``ams_mapping`` value; ``None`` when it is not one.

    Given the printer's ``get_ams_status`` *reading*, a slot the reading lists
    under that id is the answer, whatever the id rule would make of the number.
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
