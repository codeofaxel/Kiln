"""Which nozzle a sliced file prints from, on a Bambu model with a nozzle on its left and one on its right.

Where the right side is a rack of hotends, a start from it says which hotend each filament prints from.  The
printer picks them: its answer (:func:`question`) is used only when it fits the file and the nozzles it reports
(:func:`nozzles_answered`).
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from kiln.plain_words import listed

logger = logging.getLogger(__name__)

__all__ = [
    "FIXED_PAIR", "HOTEND_CODE", "LEFT", "MODELS", "RIGHT", "SIDE_NAMES", "Hotend", "PrintedFilament", "RackStart",
    "filaments_of_file", "fitted_hotends", "held", "missing_nozzle", "named_by_unit", "nozzles_answered", "nozzles_said",
    "other_nozzle", "question", "settled_start", "side_fed", "sides_by_filament", "sides_of_file", "sizes_of_file",
    "slot_pairs", "start_hold",
]

#: The models that keep a rack of hotends for their right side.
MODELS = frozenset({"bambu_h2c"})
#: The models with one nozzle fixed on each side.
FIXED_PAIR = frozenset({"bambu_h2d", "bambu_h2d_pro", "bambu_x2d"})
#: The sides, as a sliced file numbers them.
LEFT, RIGHT = 1, 2
_SIDES = frozenset({LEFT, RIGHT})
#: What a person is told each side is called.
SIDE_NAMES = {LEFT: "left", RIGHT: "right"}
#: The numbers the printer's report gives its nozzles.
_MOUNTED, _FIXED, _FIRST_PLACE = 0, 1, 16
#: The places of the rack, by those numbers.
_PLACES = range(_FIRST_PLACE, _FIRST_PLACE + 6)
#: The bits of a nozzle's ``stat`` that say its reading or the nozzle itself is in doubt.
_STAT_IN_DOUBT = 0b111
#: A start that has to say which hotend on the rack to use, and doesn't.
HOTEND_CODE = "RACK_HOTEND_NOT_CHOSEN"

#: How many filaments the lists of a start, and of the question before it, have room for.
_MOST_FILAMENTS = 32
#: A filament the print doesn't use, where the question lists the slots.
_NO_SLOT = 0xFFFF
#: The file's own list of the filaments each plate takes up, in order.
_ORDER = "Metadata/filament_sequence.json"

#: Lines read from the top of a plate, enough for the slicer's settings and the start routine after them.
_HEAD_LINES = 4000
_MAP_LINE = re.compile(r";\s*filament_map\s*=\s*([\d,\s]+)$")
#: The start routine's lines for the nozzle it gets ready first, by the printer's own number for it.
_FIRST_NOZZLE = re.compile(r"G151\s+P([01])\b|M104\s+S\d+\s+T([01])\s*;\s*rise temp in advance")


def sides_of_file(path: str, plate: int) -> frozenset[int]:
    """The sides plate *plate* of the sliced file at *path* lays plastic from
    (:data:`LEFT`, :data:`RIGHT`), by every place the file says it: the
    nozzles its record lists, each filament's side, and the nozzle its start
    routine gets ready first.  Empty where that leaves a filament's side
    unsaid, or the file can't be read."""
    from kiln.printers.print_gate import _filaments_printed_with

    try:
        rows, sides, head = _stated(path, plate)
        nozzles = {int(row.get("extruder_id") or 0) for row in rows}
        said = set(nozzles)
        if set(sides) & _SIDES:
            used = range(len(sides)) if len(set(sides)) == 1 else _filaments_printed_with(path, plate)
            said |= {sides[i] if i < len(sides) else 0 for i in used}
        elif not nozzles and len(_filaments_printed_with(path, plate)) != 1:
            return frozenset()
        first = next((m.group(1) or m.group(2) for line in head if (m := _FIRST_NOZZLE.match(line))), None)
        if first is not None:
            said.add(LEFT if first == "1" else RIGHT)
        return frozenset(said) if said <= _SIDES else frozenset()
    except Exception:  # noqa: BLE001 -- a file that cannot be read says nothing
        logger.debug("sides of %s not read", path, exc_info=True)
        return frozenset()


def sides_by_filament(path: str, plate: int) -> dict[int, int]:
    """The side each filament plate *plate* of the sliced file at *path*
    prints with is printed from, by its number in the file from 0: that of
    the nozzle the plate's record gives it, or the one the file lists for it.
    Empty where that is not said of every one, or doesn't add up to the sides
    the file prints from (:func:`sides_of_file`)."""
    from kiln.printers.print_gate import _filaments_printed_with

    sides = sides_of_file(path, plate)
    printed = _filaments_printed_with(path, plate) if sides else set()
    if len(sides) == 1:
        return dict.fromkeys(sorted(printed), next(iter(sides)))
    if not printed:
        return {}
    rows, listed, _head = _stated(path, plate)
    each = _sides_by_nozzle(path, plate, rows) or dict(enumerate(listed))
    found = {number: each.get(number, 0) for number in sorted(printed)}
    return found if set(found.values()) == sides else {}


def _sides_by_nozzle(path: str, plate: int, nozzles: list[dict[str, str]]) -> dict[int, int]:
    """The side of the nozzle the plate's record gives each filament, ``0`` for one it gives nozzles on both.
    Empty where the record gives one of them no nozzle of *nozzles*."""
    of = {row.get("id"): _numbers(row.get("extruder_id")) for row in nozzles}
    found: dict[int, int] = {}
    for row in _record_rows(path, plate, "filament") if of else []:
        given = [of.get(group.strip()) for group in str(row.get("group_id") or "").split(",")]
        number = _numbers(row.get("id"))
        if not number or not all(given):
            return {}
        sides = {side[0] for side in given if side}
        found[number[0] - 1] = sides.pop() if len(sides) == 1 else 0
    return found


def _stated(path: str, plate: int) -> tuple[list[dict[str, str]], list[int], list[str]]:
    """``(the nozzles the plate lists, the side of each filament the file lists, its first lines)``."""
    from kiln.printers.print_gate import _gcode_head

    sliced = str(path).lower().endswith(".3mf")
    settings, rows = _plate_record(path, plate) if sliced else ({}, [])
    head = [line.strip() for line in _gcode_head(path, _HEAD_LINES, plate if sliced else None) or []]
    sides = _numbers(settings.get("filament_maps"))
    if not set(sides) & _SIDES:
        sides = next((_numbers(m.group(1)) for line in head if (m := _MAP_LINE.match(line))), [])
    return rows, sides, head


def side_fed(info: Any) -> int | None:
    """The one side a filament unit is connected to, from the ``info`` word of
    the printer's report.  ``None`` for one that feeds both, or doesn't say."""
    try:
        word = int(str(info), 16)
    except ValueError:
        return None
    return {0: RIGHT, 1: LEFT}.get(word >> 8 & 0xF) if word & 0xF else None


def sizes_of_file(path: str, plate: int) -> dict[int, set[float]]:
    """The nozzle sizes plate *plate* of the sliced file at *path* was sliced
    for, by side (:func:`sides_of_file`).  Empty where it doesn't say a side
    it prints from or a size, or says two different things about one."""
    from kiln.file_metadata import printed_gcode_lines
    from kiln.gcode import slicer_nozzle_diameters

    sides = sides_of_file(path, plate)
    try:
        rows = _plate_record(path, plate)[1] if str(path).lower().endswith(".3mf") else []
        stated = slicer_nozzle_diameters("\n".join(printed_gcode_lines(path, plate) or []))
        sizes: dict[int, set[float]] = {}
        for side in sides:
            listed = {round(float(row["nozzle_diameter"]), 3) for row in rows if row.get("extruder_id") == str(side)}
            # The setting for the side asked for.
            slicer = {round(each[side - 1] if len(each) > 1 else each[0], 3) for each in stated}
            if (listed and slicer and listed != slicer) or (not listed and len(slicer) != 1):
                return {}
            sizes[side] = listed or slicer
        return sizes
    except Exception:  # noqa: BLE001 -- a file that cannot be read says nothing
        logger.debug("nozzle sizes of %s not read", path, exc_info=True)
        return {}


@dataclass(frozen=True)
class PrintedFilament:
    """A filament a plate prints with, and the nozzle it was sliced for."""

    side: int
    #: Filaments of one group print from one nozzle; two groups need two.
    group: int
    size_mm: float
    #: What that nozzle is made for, in the slicer's word (:func:`kiln.bambu_trays.tool_kind`).
    kind: str
    #: Where in the order of the print's filament changes it comes first.
    first: int


def filaments_of_file(path: str, plate: int) -> dict[int, PrintedFilament]:
    """The filaments plate *plate* of the sliced 3MF at *path* prints with, by
    number counted from 0.  Empty where the file leaves one of those facts
    unsaid, says two different things of it, or gives a filament more than one
    nozzle."""
    from kiln.printers.print_gate import _filaments_printed_with

    try:
        said, nozzles = _plate_record(path, plate)
        sides, order = _numbers(said.get("filament_maps")), _change_order(path, plate)
        listed = {int(row["id"]): (int(row["extruder_id"]), *_size_and_kind(row)) for row in nozzles}
        rows = _record_rows(path, plate, "filament")
        found: dict[int, PrintedFilament] = {}
        for row in rows:
            number, group = int(row["id"]) - 1, int(row["group_id"])
            size, kind = _size_and_kind(row)
            if number < 0 or (listed and listed.get(group) != (sides[number], size, kind)):
                return {}
            found[number] = PrintedFilament(sides[number], group, size, kind, order.index(number))
        sizes, printed = sizes_of_file(path, plate), found.values()
        if (
            len(found) != len(rows) or max(found) >= _MOST_FILAMENTS
            or said.get("enable_filament_dynamic_map", "false").strip().lower() != "false"
            or not set(found) == set(order) == _filaments_printed_with(path, plate)
            or {f.side for f in printed} != sides_of_file(path, plate)
            or any(sizes.get(f.side) != {f.size_mm} for f in printed)
            or len({(f.group, f.side, f.size_mm, f.kind) for f in printed}) != len({f.group for f in printed})
        ):
            return {}
        return found
    except Exception:  # noqa: BLE001 -- a file that cannot be read says nothing
        logger.debug("nozzles of the filaments of %s not read", path, exc_info=True)
        return {}


def _size_and_kind(row: dict[str, str]) -> tuple[float, str]:
    size, kind = round(float(row["nozzle_diameter"]), 3), row["volume_type"].strip()
    if size <= 0 or not kind:
        raise ValueError("a nozzle with no size or no kind")
    return size, kind


def _change_order(path: str, plate: int) -> list[int]:
    """The filaments plate *plate* takes up, in the order it does, counted from 0."""
    from kiln.untrusted_zip import UntrustedZipFile

    with UntrustedZipFile(path) as zf:
        said = json.loads(zf.read(_ORDER)) if _ORDER in zf.namelist() else {}
    return [int(number) - 1 for number in said[f"plate_{plate}"]["sequence"]]


def _plate_record(path: str, plate: int) -> tuple[dict[str, str], list[dict[str, str]]]:
    """``(what the plate says of itself, the nozzles it lists)`` from a sliced 3MF's own record."""
    said = {str(row.get("key")): str(row.get("value") or "") for row in _record_rows(path, plate, "metadata")}
    return said, _record_rows(path, plate, "nozzle")


def _record_rows(path: str, plate: int, kind: str) -> list[dict[str, str]]:
    """The rows of one *kind* in the record a sliced 3MF keeps of a plate."""
    import xml.etree.ElementTree as ET

    from kiln.cost_estimator import _slice_info_plate
    from kiln.untrusted_zip import UntrustedZipFile

    with UntrustedZipFile(path) as zf:
        if "Metadata/slice_info.config" not in zf.namelist():
            return []
        raw = zf.read("Metadata/slice_info.config")
    # A slicer declares no document type; a record that does is not read.
    record = None if b"<!" in raw.replace(b"<!--", b"") else _slice_info_plate(ET.fromstring(raw), plate)
    return [dict(row.attrib) for row in record.findall(kind)] if record is not None else []


def _numbers(text: str | None) -> list[int]:
    return [int(part) for part in re.findall(r"\d+", text or "")]


@dataclass(frozen=True)
class Hotend:
    """A nozzle the printer reports as fitted, with nothing wrong with it."""

    side: int
    size_mm: float
    #: The printer's own code for what it is.
    code: str
    #: The number a start names it by; ``None`` for one the printer gives no such number.
    place: int | None = None
    #: The printer's own record of it.
    record: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def fits(self) -> tuple[int, float, str | None]:
        """What a file has to be sliced for to print from it."""
        from kiln.bambu_trays import tool_kind

        return self.side, self.size_mm, tool_kind(self.code)


def fitted_hotends(status: dict[str, Any]) -> list[Hotend]:
    """The nozzles a printer's *status* lists as fitted.  One that is out, or
    that the printer reports a fault, no size or a doubtful reading for, is
    left out."""
    device = status.get("device")
    nozzle = device.get("nozzle") if isinstance(device, dict) else None
    listed = nozzle.get("info") if isinstance(nozzle, dict) else None
    found: dict[int, Hotend] = {}
    for entry in listed if isinstance(listed, list) else []:
        try:
            number, size = int(entry["id"]), round(float(entry["diameter"]), 3)
            out = "exist" in nozzle and not int(nozzle["exist"]) >> number & 1
            doubtful = int(entry.get("stat") or 0) & _STAT_IN_DOUBT
        except (AttributeError, KeyError, TypeError, ValueError):
            continue
        side = LEFT if number == _FIXED else RIGHT if number == _MOUNTED or number >= _FIRST_PLACE else None
        if side is not None and size > 0 and not out and not doubtful:
            place = number if number == _FIXED or number in _PLACES else None
            found[number] = Hotend(side, size, str(entry.get("type") or ""), place, entry)
    # The mounted one is named by its place on the rack.
    home = nozzle.get("tar_id") if isinstance(nozzle, dict) else None
    if _MOUNTED in found and type(home) is int and home in _PLACES and home not in found:
        found[_MOUNTED] = replace(found[_MOUNTED], place=home)
    return [found[number] for number in sorted(found)]


# ---------------------------------------------------------------------------
# Which hotend each filament prints from
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RackStart:
    """A start of a print from the right side, settled with the printer, or why there is none."""

    #: ``{"code", "reason"}`` for a start that is not made.
    refused: dict[str, str] | None = None
    #: The tray each filament of the file prints from, ``-1`` for one it doesn't use, and those as units and slots.
    mapping: list[int] = field(default_factory=list)
    pairs: list[dict[str, int]] = field(default_factory=list)
    #: The spools in those trays, as an approval names them.
    slots: list[list[Any]] = field(default_factory=list)
    #: The printer's own answer, as the start sends it back, and the same as ``[filament, nozzle]`` for each that prints.
    nozzles: list[int] = field(default_factory=list)
    hotends: list[list[int]] = field(default_factory=list)
    #: What the printer had fitted when it was asked.
    fitted: list[Hotend] = field(default_factory=list)
    #: ``nozzle_offset_cali``: whether the printer checks how its two nozzles line up before it prints.
    offset_check: int = 0

    @property
    def right_places(self) -> frozenset[int]:
        """The places of the rack it prints from when it uses the right side alone; none when it uses both."""
        places = frozenset(place for _number, place in self.hotends)
        return frozenset() if LEFT in places else places


#: ``nozzle_offset_cali`` for a check the printer makes when it finds one due, and for none.
_CHECK_WHEN_DUE, _NO_CHECK = 2, 0
#: What a person can do with a file no start is made from.
_SLICE_AGAIN = "slice the model again through Kiln, which prints one color from the left nozzle."
_AGAIN = f"then start it again, or {_SLICE_AGAIN}"


def settled_start(
    adapter: Any, file_name: str, path: str, plate: int, trays: Sequence[int] | None, *, calibrate: bool = False,
) -> RackStart:
    """Settle with the printer which nozzle each filament of the sliced 3MF at
    *path* prints from.  *trays* names a slot for each filament, of the file
    or of the plate; without it each takes the loaded spool that matches.  The
    printer is asked only when it is ready for a print and has the nozzles."""
    from kiln.several_filaments import approval_slots

    name = os.path.basename(str(file_name))

    def no(why: str, then: str) -> RackStart:
        return RackStart(refused=held(name, why, then))

    if (refused := start_hold(name, path, plate)) is not None:
        return RackStart(refused=refused)
    if (status := adapter._fresh_report()) is None:
        return no("the printer hasn't said lately which nozzles and spools it has",
                  "Check that it is on and connected, then start it again.")
    if (busy := adapter._printer_hold_refusal(name, status)) is not None:
        return RackStart(refused={"code": busy.code, "reason": busy.message})
    filaments, reading, hotends = filaments_of_file(path, plate), adapter._read_ams_status(status), fitted_hotends(status)
    mapping, why = _slots_chosen(path, plate, trays, reading)
    if not why and any(number >= len(mapping) or mapping[number] == -1 for number in filaments):
        why = "Kiln couldn't tell which loaded spool each of its filaments prints from"
    if why:
        return no(why, "Load the spool it needs in the AMS or name the slot that holds it, then start it again.")
    if why := missing_nozzle(filaments, hotends):
        return no(why, f"Fit what it needs, {_AGAIN}")
    pairs = slot_pairs(mapping, reading) or []
    answer = adapter._answer_to(question(filaments, hotends, pairs, status, calibrate=calibrate))
    nozzles, why = nozzles_answered(answer, filaments, hotends)
    if why:
        return no(why, f"Check that the printer is connected and look at the nozzles on its rack, {_AGAIN}")
    both = len({f.side for f in filaments.values()}) == 2
    return RackStart(
        mapping=mapping, pairs=pairs, slots=approval_slots(mapping, reading), nozzles=nozzles,
        hotends=[[number, nozzles[number]] for number in sorted(filaments)], fitted=hotends,
        offset_check=_CHECK_WHEN_DUE if both or _has_track_switch(status) else _NO_CHECK,
    )


def _slots_chosen(path: str, plate: int, trays: Sequence[int] | None, reading: Any) -> tuple[list[int], str]:
    """``(the tray for each filament the file lists, "")``, or ``([], why)``."""
    from kiln.ams_routing import loaded_trays, plan_ams_mapping, plastic_words, reaches, same_plastic, tray_for
    from kiln.print_plate import filaments_that_print
    from kiln.spool_sides import spools_for

    printed, loaded = filaments_that_print(path, plate), loaded_trays(reading)
    sides = spools_for(path, plate, reading)
    wanted = sides.sided(printed.filaments, printed.at)
    if not loaded:
        return [], (
            "the printer reports no spool in its AMS, and Kiln starts a print from this printer's right side only "
            "from the AMS for now"
        )
    if not sides.near:
        return [], "every spool in the printer's AMS feeds the other nozzle than the one it prints from"
    if trays:
        chosen = printed.of_the_file(list(trays))
        if len(chosen) != len(wanted):
            named = "one slot" if len(chosen) == 1 else f"{len(chosen)} slots"
            return [], f"it prints with {len(wanted)} filaments, and the start names {named}"
    elif len(wanted) == 1:
        found, _ = tray_for(wanted[0], sides.near)
        chosen = [found.tray_id] if found is not None else []
    else:
        chosen = plan_ams_mapping(wanted, sides.near).mapping or []
    if not chosen:
        return [], f"no loaded spool matches the {' and the '.join(w.label for w in wanted)} it prints in"
    by_id = {tray.tray_id: tray for tray in loaded}
    if any(tray not in by_id for tray in chosen):
        return [], "it would print from a slot the printer reports no spool in"
    if len(set(chosen)) != len(chosen):
        return [], "two of its filaments would print from one slot"
    for want, tray in zip(wanted, chosen, strict=True):
        if not reaches(want, by_id[tray]):
            return [], (f"its {want.label} prints from the {want.nozzle} nozzle, and {by_id[tray].where} feeds the "
                        f"{by_id[tray].feeds} one")
        if want.material and same_plastic(want.material, by_id[tray].material) is False:
            holds = plastic_words(by_id[tray].material)
            return [], f"it is made for {plastic_words(want.material)}, and {by_id[tray].where} holds {holds}"
    mapping = [-1] * printed.listed
    for number, tray in zip(printed.at, chosen, strict=True):
        mapping[number] = int(tray)
    return mapping, ""


def _has_track_switch(status: dict[str, Any]) -> bool:
    """Whether the printer reports the unit that lets every slot feed either nozzle."""
    try:
        return bool(int(str(status.get("aux")), 16) >> 29 & 1)
    except ValueError:
        return False


def slot_pairs(mapping: Sequence[int], reading: Any) -> list[dict[str, int]] | None:
    """The trays of *mapping* as units and slots, as a start names them; ``None`` when one is no loaded slot."""
    from kiln.bambu_trays import NO_TRAY, reading_slots

    loaded = {found.tray_id: found.pair for found in reading_slots(reading) if found.loaded and found.tray_id is not None}
    pairs = [{"ams_id": NO_TRAY, "slot_id": NO_TRAY} if tray == -1 else loaded.get(tray) for tray in mapping]
    return [pair for pair in pairs if pair is not None] if None not in pairs else None


def named_by_unit(path: str, plate: int, mapping: Sequence[int], reading: Any) -> dict[str, Any]:
    """What a start from the slots *mapping* also says, on a model with one
    nozzle fixed on each side, when plate *plate* of the file at *path* prints
    from the right one: each slot as its unit and slot, and whether the
    printer checks how its two nozzles line up.  Empty for a print from the
    left nozzle alone, and where the file or the printer doesn't say a side."""
    from kiln.spool_sides import nozzles_fed

    sides = sides_of_file(path, plate)
    pairs = slot_pairs(mapping, reading) if RIGHT in sides and nozzles_fed(mapping, reading) else None
    if not pairs:
        return {}
    return {"ams_mapping2": pairs, "nozzle_offset_cali": _CHECK_WHEN_DUE if len(sides) == 2 else _NO_CHECK}


def _and(places: Sequence[str]) -> str:
    return listed(places, last="and", quoted=False)


def nozzles_said(hotends: Sequence[Sequence[int]]) -> str:
    """The nozzles a print is started with (:attr:`RackStart.hotends`), for the person asked to say yes to it."""
    used = {place for _number, place in hotends}
    rack = [str(place - _PLACES[0] + 1) for place in sorted(used) if place in _PLACES]
    if not rack:
        return ""
    where = f"hotend{'s' if len(rack) > 1 else ''} from place{'s' if len(rack) > 1 else ''} {_and(rack)}"
    side = "the left nozzle and the right one" if LEFT in used else "the right nozzle"
    return (
        f"It prints from {side}, with the {where} of the rack on the right. "
        "Kiln has not tried this on a real H2C, so stay with it for the first layer."
    )


def other_nozzle(status: dict[str, Any], places: Collection[int]) -> str:
    """What the printer's *status* says of a print started on the right side alone with the hotends of *places*:
    the sentence when it prints with another nozzle, ``""`` when it prints with one of them or doesn't say."""
    device = status.get("device")
    extruder = device.get("extruder") if isinstance(device, dict) else None
    state = extruder.get("state") if isinstance(extruder, dict) else None
    # Two nozzles, and the one in use is the one it is going to: no change between them is under way.
    if type(state) is not int or state & 0xF != 2 or state >> 4 & 0xF != state >> 8 & 0xF:
        return ""
    if state >> 4 & 0xF == _FIXED:
        return "The printer is printing from its left nozzle, and Kiln asked for the right one."
    mounted = next((h.place for h in fitted_hotends(status) if str(h.record.get("id")) == str(_MOUNTED)), None)
    if mounted is None or mounted in places:
        return ""
    asked = [str(place - _PLACES[0] + 1) for place in sorted(places)]
    return (
        f"The printer is printing with the hotend from place {mounted - _PLACES[0] + 1} of its rack, and Kiln asked "
        f"for the one{'s' if len(asked) > 1 else ''} from place{'s' if len(asked) > 1 else ''} {_and(asked)}."
    )


def missing_nozzle(filaments: dict[int, PrintedFilament], hotends: Sequence[Hotend]) -> str:
    """The nozzles *filaments* need and *hotends* lack, as the reason a start is held; ``""`` when none is."""
    groups = {f.group: (f.side, f.size_mm, f.kind) for f in filaments.values()}
    has = Counter(h.fits for h in hotends if h.place is not None)
    for needs, count in sorted(Counter(groups.values()).items()):
        if has[needs] < count:
            side, size, kind = needs
            wants = f"a {kind} {size:g} mm nozzle" if count == 1 else f"{count} {kind} {size:g} mm nozzles"
            return (
                f"it needs {wants} for this printer's {SIDE_NAMES[side]} side, and the printer reports "
                f"{has[needs] or 'none'} there that it can use"
            )
    return ""


def question(
    filaments: dict[int, PrintedFilament], hotends: Sequence[Hotend], pairs: Sequence[dict[str, int]],
    status: dict[str, Any], *, calibrate: bool = False,
) -> dict[str, Any]:
    """The command that asks the printer which of *hotends* each of *filaments*
    prints from, with the spools its *status* reports in the slots *pairs*
    names.  Its lists count filaments from 1."""
    ams = status.get("ams")
    spools = {
        (int(unit["id"]), int(tray["id"])): tray
        for unit in (ams.get("ams") if isinstance(ams, dict) else ams) or [] for tray in unit.get("tray") or []
    }
    slots, wanted = [_NO_SLOT] * (_MOST_FILAMENTS + 1), []
    for number, one in sorted(filaments.items()):
        unit, slot = pairs[number]["ams_id"], pairs[number]["slot_id"]
        slots[number + 1] = unit << 8 | slot
        wanted.append({
            "id": number + 1, "direction": one.side, "group": one.group,
            "nozzle_d": f"{one.size_mm:.2f}", "nozzle_v": one.kind,
            "cate": str(spools[unit, slot].get("tray_info_idx") or ""),
            "color": str(spools[unit, slot].get("tray_color") or ""),
        })
    return {
        "command": "get_auto_nozzle_mapping",
        "calibration": int(calibrate),
        "extrude_cali_manual_mode": 0,
        "filament_seq": [-1, *(filaments[n].first if n in filaments else -1 for n in range(max(filaments) + 1))],
        "ams_mapping": slots,
        "fila_info": wanted,
        "nozzle_info": [
            {
                "pos": h.place, "nozzle_d": f"{h.size_mm:.2f}", "nozzle_v": h.fits[2] or "",
                "wear": h.record.get("wear") or 0, "cate": str(h.record.get("fila_id") or ""),
                "color": str(h.record.get("color_m") or ""),
            }
            for h in hotends if h.place is not None
        ],
    }


def nozzles_answered(
    answer: dict[str, Any] | None, filaments: dict[int, PrintedFilament], hotends: Sequence[Hotend],
) -> tuple[list[int], str]:
    """``(the printer's list, as a start sends it back, "")``, or ``([], why)``
    for an *answer* no start is made on: one that gives a filament no nozzle
    of *hotends* with its side, size and kind, gives a group two or two groups
    one, or names one for a filament the print doesn't use."""
    if answer is None:
        return [], "the printer didn't say in time which nozzle on its rack to use"
    if str(answer.get("result")).strip().lower() != "success" or answer.get("errno") not in (None, 0):
        return [], "the printer couldn't work out which nozzle on its rack to use for it"
    wrong = "the nozzles the printer picked for it are not the ones it was sliced for"
    named, places = answer.get("mapping"), {h.place: h.fits for h in hotends if h.place is not None}
    if answer.get("version") not in (None, 0) or not isinstance(named, list) or len(named) <= max(filaments):
        return [], wrong
    groups: dict[int, int] = {}
    for number, place in enumerate(named):
        one = filaments.get(number)
        if type(place) is not int or (one is None and place != -1):
            return [], wrong
        if one is not None and (
            places.get(place) != (one.side, one.size_mm, one.kind) or groups.setdefault(one.group, place) != place
        ):
            return [], wrong
    return (named[:_MOST_FILAMENTS], "") if len(set(groups.values())) == len(groups) else ([], wrong)


def held(file_name: str, why: str, then: str = f"You can {_SLICE_AGAIN}") -> dict[str, str]:
    """The refusal of a start that has to say which nozzle on the rack to use and can't."""
    return {"code": HOTEND_CODE, "reason": (
        f"Kiln did not start {os.path.basename(str(file_name))}: {why}. No start was sent to the printer. {then}"
    )}


def start_hold(file_name: str, path: Any, plate: int, *, resume: bool = False) -> dict[str, str] | None:
    """Why no start of *file_name* is made on one of :data:`MODELS`, whatever
    the printer has fitted: its copy on this computer (*path*) doesn't say
    which side it prints from, or there is none, or it prints from the right
    side and goes on with a print (*resume*) or doesn't say each filament's
    nozzle in full (:func:`filaments_of_file`).  ``None`` for any other."""
    copy = path if isinstance(path, str) and os.path.isfile(path) else None
    sides = sides_of_file(copy, plate) if copy else frozenset()
    if sides == {LEFT}:
        return None
    has_to = "A start of a print from this printer's right side has to say which nozzle on the rack to use"
    if copy is None:
        return held(
            file_name,
            f"Kiln has no copy of it on this computer, so it can't tell which nozzle it prints from. {has_to}",
            f"Send the file again through Kiln and start it, or {_SLICE_AGAIN}",
        )
    if RIGHT not in sides:
        why = f"the file doesn't say which nozzle it prints from. {has_to}"
    elif resume:
        why = (
            "it goes on with a print from this printer's right side, and Kiln can't tell the printer which nozzle on "
            "the rack that print was using"
        )
    elif copy.lower().endswith(".3mf") and filaments_of_file(copy, plate):
        return None
    else:
        why = (
            "it prints from this printer's right side, and the file doesn't say enough for Kiln to ask the printer "
            "which nozzle on the rack to use"
        )
    return held(file_name, why)
