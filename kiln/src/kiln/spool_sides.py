"""Which loaded spools feed the nozzle a print comes out of.

On most printers every slot feeds every nozzle.  On one whose filament units
are each connected to one nozzle, the printer says which (``feeds_nozzle`` on
a unit of its reading), and a print draws only from a slot on the side its
file prints from.  A side the printer or the file does not say holds nothing.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from kiln.ams_routing import (
    Filament,
    SpoolMiss,
    Tray,
    _cap,
    _color_name,
    _listed,
    _option,
    _spool,
    empty_slots,
    loaded_trays,
    may_feed,
    plan_ams_mapping,
    same_plastic,
)
from kiln.bambu_trays import reading_slots
from kiln.quoted_text import fence

__all__ = ["OTHER_NOZZLE_CODE", "SpoolSides", "feeds_one_nozzle", "mapping_refusal", "spools_for"]

#: The refusal of a start whose slot feeds the nozzle its file does not print from.
OTHER_NOZZLE_CODE = "SPOOL_FEEDS_OTHER_NOZZLE"
_OTHER = {"left": "right", "right": "left"}


@dataclass(frozen=True)
class SpoolSides:
    """The loaded spools, by whether a print can draw from them."""

    near: list[Tray]
    far: list[Tray] = field(default_factory=list)
    #: The nozzle each filament of the file prints from, by its number there from 0.
    nozzles: dict[int, str] = field(default_factory=dict)
    #: The units that feed each nozzle, by name, loaded or empty; none unless every unit says which it feeds.
    units: dict[str, list[str]] = field(default_factory=dict)

    @property
    def one(self) -> str | None:
        """The nozzle the whole print comes out of, when it is one."""
        sides = set(self.nozzles.values())
        return sides.pop() if len(sides) == 1 else None

    def sided(self, wanted: Sequence[Filament] | None, at: Sequence[int] = ()) -> list[Filament]:
        """*wanted* with the nozzle each prints from; *at* says where each stands in the file's own list."""
        wanted = list(wanted or [])
        if not self.nozzles:
            return wanted
        numbers = list(at) if len(at) == len(wanted) else range(len(wanted))
        return [
            dataclasses.replace(want, nozzle=self.one or self.nozzles.get(number))
            for number, want in zip(numbers, wanted, strict=True)
        ]

    def empty(self, reading: Any) -> list[str]:
        """The empty slots of *reading* any missing spool can go in."""
        return [] if self.nozzles and not self.one else empty_slots(reading, self.one)

    def nothing_near(self, want: Filament) -> SpoolMiss:
        """What is said when every loaded spool feeds the other nozzle."""
        side = self.one or ""
        fits = _that_hold(want, self.far)
        if _unfed(side, self.units):
            return SpoolMiss(
                OTHER_NOZZLE_CODE,
                f"This print comes out of the {side} nozzle, and {_no_unit(side)}",
                [_option("load_spool", material=want.material, hex6=want.hex6, feeds_nozzle=side)],
            )
        if fits:
            slots = _listed([t.where for t in fits])
            held = f"the {_spool(None, fits[0].material)} in {slots} {'feeds' if len(fits) == 1 else 'feed'}"
            way = "Put it"
        else:
            held = "every loaded slot feeds"
            way = f"Load {_spool(None, want.material)}"
        return SpoolMiss(
            OTHER_NOZZLE_CODE,
            f"This print comes out of the {side} nozzle, and {held} the {_OTHER.get(side, 'other')} one. "
            f"{way} in {_slot_for(side, self.units)} and I'll start it.",
            [_option("load_spool", material=want.material, hex6=want.hex6, feeds_nozzle=side)],
        )

    def worded(self, miss: SpoolMiss, wanted: Sequence[Filament]) -> SpoolMiss:
        """*miss*, for a print that takes each filament from one side: a spool
        it calls missing that is loaded on the other side is named, and the
        slot to load one into feeds the nozzle that prints it."""
        sides = [want.nozzle or self.one for want in wanted]
        missing, loaded = [], []
        for want, side in zip(wanted, sides, strict=True):
            here = [t for t in (*self.near, *self.far) if t.feeds in (None, side)]
            if side is None or _that_hold(want, here):
                continue
            missing.append(side)
            if fits := _that_hold(want, [t for t in (*self.near, *self.far) if t not in here]):
                loaded.append(f"The {fits[0].label} feeds the {fits[0].feeds} nozzle, and this print takes it from the {side} one.")
        if not missing:
            return miss
        it = "it" if len(missing) == 1 else "each"
        slot = _slot_for(missing[0], self.units) if len(set(missing)) == 1 else "a slot that feeds the nozzle it prints from"
        options = [
            {**o, "feeds_nozzle": sides[o.get("part") or 0]} if o["action"] == "load_spool" else o for o in miss.options
        ]
        if unfed := next((side for side in missing if _unfed(side, self.units)), None):
            return SpoolMiss(OTHER_NOZZLE_CODE, " ".join([*loaded, _cap(_no_unit(unfed))]), options)
        if len(loaded) < len(missing):
            return SpoolMiss(miss.code, " ".join([miss.message, *loaded, f"Load {it} into {slot}."]), options)
        way = f"Put {it} in {slot} and I'll start it"
        if any(o["action"] == "print_from_slot" for o in options):
            way += ", or pick a color that is loaded there"
        return SpoolMiss(OTHER_NOZZLE_CODE, " ".join([*loaded, f"{way}."]), options)


def _unfed(side: str, units: dict[str, list[str]]) -> bool:
    """Whether the printer says of every unit that it feeds the other nozzle than the *side* one."""
    return bool(units) and not units.get(side)


def _slot_for(side: str, units: dict[str, list[str]]) -> str:
    """Where a spool that prints from the *side* nozzle goes, by the units that feed it."""
    named = units.get(side) or []
    if len(named) == 1:
        return f"AMS {named[0]} (it feeds the {side} nozzle)"
    return f"a slot that feeds the {side} nozzle" + (f" (AMS {_listed(named, 'or')})" if named else "")


def _no_unit(side: str) -> str:
    """What is said, and what a person can do, when no unit feeds the *side* nozzle."""
    other = (
        "give me a file sliced for the right nozzle and I'll start that one" if side == "left" else
        "slice the model again through Kiln, which prints from the left nozzle"
    )
    return f"no AMS on this printer feeds the {side} nozzle. Connect one to it and I'll start this print, or {other}."


def _units(reading: Any) -> dict[str, list[str]]:
    """The units of *reading* that feed each nozzle, by name; none unless every unit says which it feeds."""
    listed: dict[str, list[str]] = {}
    for unit in reading.get("units") or []:
        if not (unit.get("feeds_nozzle") and unit.get("name")):
            return {}
        listed.setdefault(unit["feeds_nozzle"], []).append(unit["name"])
    return listed


def _that_hold(want: Filament, trays: Sequence[Tray]) -> list[Tray]:
    """The *trays* holding what *want* asks for, whichever nozzle they feed."""
    alike = dataclasses.replace(want, nozzle=None)
    fits = [t for t in may_feed(alike, trays) if not want.material or same_plastic(want.material, t.material)]
    return [t for t in fits if not want.hex6 or plan_ams_mapping([alike], [t]).ok]


def feeds_one_nozzle(reading: Any) -> bool:
    """Whether a printer's reading says any of its units feeds one nozzle only."""
    return any(found.unit_record.get("feeds_nozzle") for found in reading_slots(reading))


def spools_for(
    path: Any, plate_number: Any, reading: Any, *, sliced: bool = True, filaments: int = 1,
) -> SpoolSides:
    """The spools of *reading* the print at *path* can draw from, and those it
    can't.  A model not *sliced* yet, in one of *filaments*, comes out of the
    nozzle Kiln's own slice uses; one in several is not told."""
    trays = loaded_trays(reading)
    if not any(t.feeds for t in trays):
        return SpoolSides(trays)
    from kiln.printers.bambu_nozzle_plan import LEFT, SIDE_NAMES

    nozzles = _nozzles(path, plate_number) if sliced else {0: SIDE_NAMES[LEFT]} if filaments < 2 else {}
    drawn = set(nozzles.values())
    far = [t for t in trays if drawn and t.feeds and t.feeds not in drawn]
    return SpoolSides([t for t in trays if t not in far], far, nozzles, _units(reading))


def _nozzles(path: Any, plate_number: Any) -> dict[int, str]:
    from kiln.print_plate import plate_that_prints
    from kiln.printers.bambu_nozzle_plan import SIDE_NAMES, sides_by_filament

    if not path:
        return {}
    sides = sides_by_filament(str(path), plate_that_prints(path, plate_number) or 1)
    return {number: SIDE_NAMES[side] for number, side in sides.items()}


def _material_of(path: Any, plate_number: Any, number: int) -> str | None:
    """The filament type the file names for its filament *number*, from 0,
    in Kiln's spelling; ``None`` for any other words."""
    from kiln.catalog_keys import same_material_spelling
    from kiln.print_plate import filaments_that_print
    from kiln.printers.bambu_3mf import BAMBU_FILAMENT_TYPES

    plate = filaments_that_print(path, plate_number)
    named = next((f.material for at, f in zip(plate.at, plate.filaments, strict=True) if at == number), None)
    return next((kind for kind in sorted(BAMBU_FILAMENT_TYPES) if same_material_spelling(named or "", kind)), None)


def mapping_refusal(
    file_name: str, path: Any, plate_number: Any, mapping: Sequence[int], reading: Any, *, material: str | None = None,
) -> SpoolMiss | None:
    """Why a start of *file_name* from the slots *mapping* names, one for each
    filament of the file, is refused: a slot feeds the nozzle its filament is
    not printed from.  ``None`` for any other start.  *material* is what the
    print is in where the file does not say."""
    if not feeds_one_nozzle(reading):
        return None
    slots = {found.tray_id: found for found in reading_slots(reading)}
    for number, side in _nozzles(path, plate_number).items():
        slot = slots.get(mapping[number] if number < len(mapping) else mapping[0] if len(mapping) == 1 else None)
        feeds = slot.unit_record.get("feeds_nozzle") if slot is not None else None
        if slot is None or feeds in (None, side):
            continue
        near, units = [t for t in loaded_trays(reading) if t.feeds in (None, side)], _units(reading)
        way = (
            f"Name {_listed([t.where for t in near], 'or')}, then start it again." if near else
            _cap(_no_unit(side)) if _unfed(side, units) else
            f"Put the spool in {_slot_for(side, units)}, then start it again."
        )
        return SpoolMiss(OTHER_NOZZLE_CODE, (
            f"Kiln did not start {fence(file_name)}: it prints from the {side} nozzle, and slot {slot.name} feeds the {feeds} "
            f"one. Nothing was sent to the printer. {way}"
        ), [
            _option("print_from_slot", tray=t, material=t.material, color=_color_name(t.hex6), hex6=t.hex6) for t in near
        ] or [_option("load_spool", material=_material_of(path, plate_number, number) or material, feeds_nozzle=side)])
    return None
