"""Which loaded spools feed the nozzle a print comes out of.

On most printers every slot feeds every nozzle.  On one whose filament units
are each connected to one nozzle, the printer says which (``feeds_nozzle`` on
a unit of its reading), and a print draws only from a slot on the side its
file prints from.  A side the printer or the file does not say holds nothing.
A model Kiln slices itself is sliced for the nozzle its spool feeds.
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

__all__ = [
    "NEEDS_SLICER_CODE", "OTHER_NOZZLE_CODE", "SpoolSides", "feeds_one_nozzle", "is_for", "mapping_refusal", "nozzle_record",
    "nozzle_said", "nozzles_fed", "nozzles_to_slice_for", "slicer_refusal", "slices_for_either", "spools_for",
]

#: The refusal of a start whose slot feeds the nozzle its file does not print from.
OTHER_NOZZLE_CODE = "SPOOL_FEEDS_OTHER_NOZZLE"
#: The refusal of a slice for the right nozzle that the slicer here can't make.
NEEDS_SLICER_CODE = "RIGHT_NOZZLE_NEEDS_SLICER"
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
    #: Whether Kiln slices a model for either nozzle here (:func:`slices_for_either`).
    either: bool = False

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
                f"This print comes out of the {side} nozzle, and {_no_unit(side, self.either)}",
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
            return SpoolMiss(OTHER_NOZZLE_CODE, " ".join([*loaded, _cap(_no_unit(unfed, self.either))]), options)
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


def _no_unit(side: str, either: bool = False) -> str:
    """What is said, and what a person can do, when no unit feeds the *side* nozzle."""
    other = (
        "give me a file sliced for the right nozzle and I'll start that one" if side == "left" and not either else
        f"slice the model again through Kiln, which slices it for the {_OTHER[side]} nozzle"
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


def nozzle_record(adapter: Any) -> dict[str, Any] | None:
    """The nozzle record Kiln slices a model for more than one nozzle of
    *adapter*'s printer with; ``None`` when it slices for one."""
    from kiln.slicer_profiles import printer_nozzles

    stated = getattr(adapter, "declared_printer_model", None)
    model = stated() if callable(stated) else None
    return printer_nozzles(model, with_map=True) if isinstance(model, str) else None


def is_for(profile_path: str | None, adapter: Any) -> bool:
    """Whether the slicer profile at *profile_path* is for the model of *adapter*'s printer."""
    from kiln.slicer_profiles import get_slicer_profile, profile_origin

    stated = getattr(adapter, "declared_printer_model", None)
    model = stated() if callable(stated) else None
    if not profile_path or not isinstance(model, str) or not model:
        return False
    return get_slicer_profile(model).id == profile_origin(profile_path).printer_id


def slices_for_either(adapter: Any) -> bool:
    """Whether Kiln slices a model for either nozzle of *adapter*'s printer."""
    return nozzle_record(adapter) is not None


def spools_for(
    path: Any, plate_number: Any, reading: Any, *, sliced: bool = True, wants: Sequence[Filament] = (),
    at: Sequence[int] = (), either: bool = False,
) -> SpoolSides:
    """The spools of *reading* the print at *path* can draw from, and those it
    can't.  A model not *sliced* yet that *wants* one filament comes out of
    the left nozzle; where Kiln slices for *either*, each filament comes out
    of the nozzle a spool that holds it feeds.  *at* says where each of
    *wants* stands in the file's own list."""
    trays = loaded_trays(reading)
    if not any(t.feeds for t in trays):
        return SpoolSides(trays)
    if sliced:
        nozzles = _nozzles(path, plate_number)
    elif len(wants) >= 2:
        numbers = at if len(at) == len(wants) else range(len(wants))
        nozzles = dict(zip(numbers, _sides_for(wants, trays), strict=False)) if either else {}
    else:
        nozzles = {0: _side_for(wants[0] if wants else None, trays) if either else "left"}
    drawn = set(nozzles.values())
    far = [t for t in trays if drawn and t.feeds and t.feeds not in drawn]
    return SpoolSides([t for t in trays if t not in far], far, nozzles, _units(reading), either)


def _by_side(trays: Sequence[Tray]) -> dict[str, list[Tray]]:
    return {side: [t for t in trays if t.feeds in (None, side)] for side in ("left", "right")}


def _sides_for(wants: Sequence[Filament], trays: Sequence[Tray]) -> list[str]:
    """The nozzle each filament of a model in several is sliced for: the one
    its spool feeds, and the one no other filament is held to for a filament
    with a spool on both sides.  Empty when every filament has one on both,
    or one has none."""
    held = [{side for side, near in _by_side(trays).items() if _that_hold(want, near)} for want in wants]
    settled = {side for sides in held if len(sides) == 1 for side in sides}
    if not settled or not all(held):
        return []
    free = "right" if settled == {"left"} else "left"
    return [next(iter(sides)) if len(sides) == 1 else free for sides in held]


def _side_for(want: Filament | None, trays: Sequence[Tray]) -> str:
    """The nozzle a model in one filament is sliced for."""
    left, right = _by_side(trays).values()
    asked = want or Filament(hex6=None)
    if _that_hold(asked, left) or not right:
        return "left"
    return "right" if _that_hold(asked, right) or not left else "left"


def nozzles_fed(trays: Sequence[int], reading: Any) -> list[int] | None:
    """The nozzle each of *trays* feeds, as a slicer numbers them: one for
    each filament of a print, in the file's order, ``-1`` in *trays* for one
    it doesn't use.  ``None`` unless the printer says it of every one."""
    from kiln.printers.bambu_nozzle_plan import SIDE_NAMES

    number = {name: side for side, name in SIDE_NAMES.items()}
    feeds = {found.tray_id: number.get(found.unit_record.get("feeds_nozzle")) for found in reading_slots(reading)}
    fed = [feeds.get(tray) for tray in trays if tray != -1]
    if not fed or None in fed:
        return None
    return [feeds[tray] if tray != -1 else fed[0] for tray in trays]


def nozzles_to_slice_for(
    trays: Sequence[int] | None, reading: Any, record: Any, *, slicer_path: str | None = None,
) -> tuple[list[int] | None, SpoolMiss | None]:
    """``(the nozzle each filament of a model is sliced for, why it can't
    be)``, for a print from *trays*, one for each filament of the model.

    ``(None, None)`` leaves the slice as it is on any printer: the spools
    don't each feed one nozzle, the nozzle *record* is not one Kiln slices
    more than one nozzle with, or every one feeds the left nozzle and that
    is where the slice prints from anyway."""
    from kiln.maker_slicer import is_ready
    from kiln.printers.bambu_nozzle_plan import RIGHT
    from kiln.slicer_profiles import nozzle_positions

    fed = nozzles_fed(trays or [], reading) if nozzle_positions(record) >= 2 else None
    if fed is None:
        return None, None
    if RIGHT not in fed:
        return (fed, None) if len(fed) >= 2 and is_ready(record) else (None, None)
    tray = trays[fed.index(RIGHT)]
    slot = next(found.name for found in reading_slots(reading) if found.tray_id == tray)
    refused = slicer_refusal(record, f"slot {slot}", slicer_path)
    return (None, refused) if refused is not None else (fed, None)


def nozzle_said(trays: Sequence[int] | None, nozzles: Sequence[int] | None, reading: Any) -> str:
    """One sentence on the slots a slice prints from out of the right nozzle; ``""`` when none is."""
    from kiln.printers.bambu_nozzle_plan import RIGHT

    names = {found.tray_id: found.name for found in reading_slots(reading)}
    right = [names[t] for t, side in zip(trays or [], nozzles or [], strict=False) if side == RIGHT and t in names]
    if not right:
        return ""
    listed = _listed(list(dict.fromkeys(right)))
    return (
        f"Sliced for the right nozzle, which slot {listed} feeds." if len(nozzles or []) < 2 else
        f"Slot {listed} prints from the right nozzle, which it feeds." if len(set(right)) == 1 else
        f"Slots {listed} print from the right nozzle, which they feed."
    )


def slicer_refusal(record: Any, slot: str, slicer_path: str | None = None) -> SpoolMiss | None:
    """Why a print from *slot*, which feeds the right nozzle, can't be sliced
    here: the slicer the printer's nozzle *record* names is missing, too old,
    or not the one *slicer_path* names.  ``None`` when it can."""
    from kiln import maker_slicer, slicer_choice
    from kiln.slicer import SlicerError, find_slicer

    slicer_id = maker_slicer.named_slicer(record)["name"]
    known = maker_slicer._KNOWN[slicer_id]
    miss = maker_slicer.ready_for(record)
    if miss is not None:
        get = maker_slicer.install_words(miss)["download"]
        why, way = (
            (f"The one on this computer is {miss.have or 'an older version'}, and Kiln needs {miss.floor} or newer", "Update")
            if miss.need == maker_slicer.UPDATE else ("It isn't on this computer", "Install")
        )
        way = f"{way} it from {get}"
    else:
        try:
            info = find_slicer(slicer_path)
        except SlicerError:
            return None
        if slicer_choice.why(slicer_path, info).why != slicer_choice.NAMED or maker_slicer.is_slicer(slicer_id, info):
            return None
        why, way = f"This slice was asked for with {maker_slicer.said_name(info)}", f"Let Kiln use {known.said} for this one"
    return SpoolMiss(NEEDS_SLICER_CODE, (
        f"{_cap(slot)} feeds the right nozzle, and Kiln slices for that nozzle with {known.said}. {why}, so nothing was "
        f"sliced. {way}, or put the spool in a slot that feeds the left nozzle."
    ), [])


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
    either: bool = False,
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
            _cap(_no_unit(side, either)) if _unfed(side, units) else
            f"Put the spool in {_slot_for(side, units)}, then start it again."
        )
        return SpoolMiss(OTHER_NOZZLE_CODE, (
            f"Kiln did not start {fence(file_name)}: it prints from the {side} nozzle, and slot {slot.name} feeds the {feeds} "
            f"one. Nothing was sent to the printer. {way}"
        ), [
            _option("print_from_slot", tray=t, material=t.material, color=_color_name(t.hex6), hex6=t.hex6) for t in near
        ] or [_option("load_spool", material=_material_of(path, plate_number, number) or material, feeds_nozzle=side)])
    return None
