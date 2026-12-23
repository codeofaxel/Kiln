"""Which loaded spool a print in one filament is sent from.

The spool is picked once, by :func:`kiln.ams_routing.tray_for`, when the person is asked about
the print, and the question names it.  Their yes carries it
(:func:`picked`, on :class:`kiln.print_signoff.Clearance`), and the start step
sends that slot (:func:`for_the_start`).  A slot that no longer holds what
they were told starts nothing, and they are asked again.  A start nobody was
told a spool for is picked for here, by the same rule, and says which spool
it is.  A print is never sent to a spool known to be another plastic than its
file's: with only those loaded it is not started, and the refusal says so.
"""

from __future__ import annotations

import contextlib
import filecmp
import logging
import os
from dataclasses import dataclass
from typing import Any

from kiln.ams_routing import (
    MATERIAL_NOT_LOADED_CODE,
    UNREAD_MATERIAL,
    Filament,
    Tray,
    _color_name,
    loaded_trays,
    no_plastic_said,
    plan_ams_mapping,
    plastic_note,
    plastic_words,
    same_plastic,
    tray_for,
    unsure_of,
)
from kiln.loaded_plastic import PLASTIC_DIFFERS_CODE
from kiln.quoted_text import fence
from kiln.spool_sides import spools_for

logger = logging.getLogger(__name__)

__all__ = [
    "CHANGED_CODE", "GIVEN_BEFORE", "SpoolStart", "color_note", "for_the_start", "picked", "same_spool", "tray_for",
    "not_settled", "spool_note", "unread_yes",
]

#: The color a slicer writes into a file when nobody picked one: a spool of
#: it is used when one is loaded, and no other spool is short of it.
SLICERS_OWN_COLOR = "00AE42"

#: The refusal of a start whose approved slot holds something else now.
CHANGED_CODE = "APPROVED_SPOOL_CHANGED"

#: The refusal of a start whose spool could not be settled.
NOT_SETTLED_CODE = "SPOOL_NOT_SETTLED"

#: What a stored yes from a Kiln that kept no spool carries: its start feeds
#: the first loaded spool, the one its question named.
GIVEN_BEFORE: dict[str, Any] = {"given_before": True}


def color_note(want: Filament | None, tray: Tray | None, *, asked: bool = True) -> str:
    """One sentence when *tray* is not the color *want* names; ``""`` when it
    is close enough or either is not known.  In a question (*asked*) the
    slicer's own color is left out; a start nobody was asked about says it."""
    if want is None or tray is None or not want.hex6 or not tray.hex6 or tray.unlabeled:
        return ""
    if asked and want.hex6.upper() == SLICERS_OWN_COLOR:
        return ""
    alike = Filament(hex6=want.hex6)
    if plan_ams_mapping([alike], [tray]).ok:
        return ""
    said = _color_name(want.hex6)
    said = f"a different {said}" if said == _color_name(tray.hex6) else said
    return f"The file says {said}, and that spool is not that color."


def spool_note(want: Filament | None, tray: Tray | None, *, asked: bool = True, color: bool = True) -> str:
    """What is said of *tray* beside its name: that it is another plastic than
    the file's or may be (:func:`kiln.ams_routing.plastic_note`), and, with
    *color*, that it is another color (:func:`color_note`)."""
    said = [plastic_note(want.material, tray) if want is not None and tray is not None else ""]
    if color:
        said.append(color_note(want, tray, asked=asked))
    return " ".join(s for s in said if s)


def picked(tray: Tray, machine: str = "") -> dict[str, Any]:
    """*tray* as a yes carries it: the slot, and what was in it."""
    return {
        "tray": tray.tray_id, "material": tray.material,
        "color": "" if tray.unlabeled else tray.hex6 or "", "where": tray.where, "machine": machine or "",
    }


def _holds(pick: dict[str, Any]) -> tuple[Any, ...]:
    return pick.get("tray"), str(pick.get("material") or ""), str(pick.get("color") or "")


def same_spool(told: Any, now: Any) -> bool:
    """Whether *now* names the slot *told* named, holding the same spool."""
    if not isinstance(told, dict) or not told:
        return True
    return isinstance(now, dict) and _holds(told) == _holds(now)


def _words(material: Any, color: Any) -> str:
    plastic = "filament" if not material or material == UNREAD_MATERIAL else str(material)
    return f"{_color_name(str(color))} {plastic}" if color else plastic


def _changed(pick: dict[str, Any], tray: Tray | None) -> str:
    """What the approved slot holds now, when that is not what the person was
    told; ``""`` when it is."""
    if tray is None:
        return "is empty now"
    told = str(pick.get("material") or "")
    if told and told != UNREAD_MATERIAL and told != tray.material and same_plastic(told, tray.material) is not True:
        return f"holds {_words(tray.material, tray.hex6)} now"
    color = str(pick.get("color") or "")
    if color and color != (tray.hex6 or ""):
        now = _words(tray.material, tray.hex6)
        if not tray.hex6:
            return f"holds {now} now, and the printer does not say its color"
        return f"holds {now} of another shade now" if now == _words(told, color) else f"holds {now} now"
    return ""


@dataclass(frozen=True)
class SpoolStart:
    """What :func:`for_the_start` settled for one start."""

    #: The start's arguments, naming the slot when one was settled.
    kwargs: dict[str, Any]
    #: The refusal, as ``{"reason", "code"}``.
    refused: dict[str, str] | None = None
    #: One line on the spool it prints from.
    said: str = ""


def _asked_color(path: str, file_name: str) -> Any:
    """The color the print at *path* was asked for in, from the note beside
    it, or beside Kiln's own copy of the same bytes: a file read back from
    the printer has no note of its own."""
    from kiln.declared_color import read as read_color

    asked = read_color(path)
    if asked is not None:
        return asked
    from kiln.monitor_twin import sliced_entry_for

    entry = sliced_entry_for(file_name) or {}
    for own in (entry.get("wrapped"), entry.get("output")):
        if isinstance(own, str) and own and (asked := read_color(own)) is not None:
            with contextlib.suppress(OSError):
                if filecmp.cmp(own, path, shallow=False):
                    return asked
    return None


def _wanted(path: str | None, plate_number: Any, file_name: str) -> tuple[Any, Filament | None, bool]:
    """``(plate, filament, several)`` for the plate at *path* that prints: its
    one filament, in the color someone asked for when they did."""
    from kiln._pro_goal_material_bridge import material_printed
    from kiln.print_plate import filaments_that_print

    plate = filaments_that_print(path, plate_number)
    if len(plate.filaments) >= 2:
        return plate, None, True
    want = plate.filaments[0] if plate.filaments else None
    if path is None:
        return plate, want, False
    # A file can name its plastic and list no filaments.
    plastic = want.material if want is not None else material_printed("", "", {"gcode": path}) or None
    asked = _asked_color(path, file_name)
    if asked is not None and asked.hex6:
        want = Filament(hex6=asked.hex6.lstrip("#").upper(), material=plastic)
    elif want is None and plastic:
        want = Filament(hex6=None, material=plastic)
    return plate, want, False


def _named(file_name: str) -> str:
    base = os.path.basename(str(file_name or ""))
    return fence(base) if base else "this file"


def unread_yes(kwargs: dict[str, Any], file_name: str) -> SpoolStart:
    """The refusal of a start whose yes named a spool Kiln cannot read back."""
    name = _named(file_name)
    return SpoolStart(kwargs, refused={"code": CHANGED_CODE, "reason": (
        f"Kiln did not start {name}: the yes was for one loaded spool, and Kiln can't read which one it was. "
        f"Nothing was sent to the printer. Ask Kiln to print {name} again: it names the spool loaded now, and asks."
    )})


def not_settled(kwargs: dict[str, Any], file_name: str) -> SpoolStart:
    """The refusal of a start whose spool Kiln failed to settle."""
    return SpoolStart(kwargs, refused={"code": NOT_SETTLED_CODE, "reason": (
        f"Kiln did not start {_named(file_name)}: it could not work out which loaded spool to print from. Nothing "
        "was sent to the printer. Try again, or start it from the printer's own screen, where you choose the spool."
    )})


def for_the_start(
    file_name: str, kwargs: dict[str, Any], reading: dict[str, Any] | None, *,
    approved: dict[str, Any] | None, machine: str = "",
) -> SpoolStart:
    """The slot a start in one filament is sent from.

    *reading* is what the printer reports loaded, ``None`` when it does not
    say; *approved* is the spool the person said yes to.  With one, that slot
    or a refusal.  With none, a start that names no trays gets the spool
    :func:`kiln.ams_routing.tray_for` picks, and one that names its tray that
    tray; either is refused when the spool is known to be another plastic
    than the file's, or Kiln cannot tell.  A print in several filaments, and
    one whose feed is not the changer, are left as given."""
    as_given = SpoolStart(kwargs)
    if approved is not None and approved.get("given_before"):
        return as_given
    if approved is not None and machine and approved.get("machine") and approved["machine"] != machine:
        approved = None  # a yes given at one printer, started on another it covers
    path = kwargs.get("local_file_path")
    path = path if isinstance(path, str) and os.path.isfile(path) else None
    plate, want, several = _wanted(path, kwargs.get("plate_number"), str(file_name or ""))
    mapping = kwargs.get("ams_mapping")
    mapping = mapping if isinstance(mapping, list) and mapping else None
    if several or (mapping is not None and len({v for v in plate.of_the_file(mapping) if v != -1}) >= 2):
        return as_given
    trays = loaded_trays(reading)
    by_id = {t.tray_id: t for t in trays}
    sides = spools_for(path, kwargs.get("plate_number"), reading)
    name = _named(file_name)
    if approved is None:
        if kwargs.get("use_ams", True) is not True or not trays or path is None:
            return as_given
        if mapping is not None:
            tray = by_id.get((plate.of_the_file(mapping) or mapping)[0])
            if tray is not None and want is not None and same_plastic(want.material, tray.material) is False:
                kind = plastic_words(want.material)
                return SpoolStart(kwargs, refused={"code": PLASTIC_DIFFERS_CODE, "reason": (
                    f"Kiln did not start {name}: it is made for {kind}, {tray.where} holds "
                    f"{_words(tray.material, tray.hex6)}, and nobody was asked about printing it in that. Nothing was "
                    f"sent to the printer. Name a slot that holds {kind}, or start it where Kiln can ask you."
                )})
            if tray is None or want is None or not unsure_of(want.material, tray):
                return as_given
            trays = [tray]
        elif sides.far:
            # A slot that feeds the nozzle this print doesn't come out of is not one to pick.
            trays = sides.near
            if not trays:
                miss = sides.nothing_near(want or Filament(hex6=None))
                return SpoolStart(kwargs, refused={
                    "code": miss.code,
                    "reason": f"Kiln did not start {name}. {miss.message} Nothing was sent to the printer.",
                })
        if want is not None and (why := no_plastic_said(want, trays)):
            return SpoolStart(kwargs, refused={
                "code": MATERIAL_NOT_LOADED_CODE,
                "reason": f"Kiln did not start {name}. {why} Nothing was sent to the printer.",
            })
        tray, matched = tray_for(want, trays)
        said = f"Printing from {tray.where}, {_words(tray.material, '' if tray.unlabeled else tray.hex6)}."
        if not matched and (note := color_note(want, tray, asked=False)):
            said = f"{said} {note}"
        return SpoolStart({**kwargs, "use_ams": True, "ams_mapping": plate.for_the_file([tray.tray_id])}, said=said)
    try:
        slot = int(approved["tray"])
    except (KeyError, TypeError, ValueError):
        return unread_yes(kwargs, file_name)
    told = _words(approved.get("material"), approved.get("color"))
    if reading is not None and (reading.get("units") or trays) and (now := _changed(approved, by_id.get(slot))):
        return SpoolStart(kwargs, refused={"code": CHANGED_CODE, "reason": (
            f"Kiln did not start {name}: the yes was for {told} from {approved.get('where') or 'its slot'}, and that "
            f"slot {now}. Nothing was sent to the printer. Ask Kiln to print {name} again: it names the spool "
            "loaded now, and asks."
        )})
    named = mapping is not None and slot in (plate.of_the_file(mapping) or mapping)
    if not named and want is not None and same_plastic(want.material, approved.get("material")) is False:
        return SpoolStart(kwargs, refused={"code": CHANGED_CODE, "reason": (
            f"Kiln did not start {name}: it is sliced for {_words(want.material, '')}, and the yes was for {told} from "
            f"{approved.get('where') or 'its slot'}. Nothing was sent to the printer. Ask Kiln to print {name} again: "
            "it names the spool of that plastic loaded now, and asks."
        )})
    said = f"Printing from {approved.get('where') or 'the slot approved'}, {told}."
    if by_id.get(slot) is not None and (note := spool_note(want, by_id[slot])):
        said = f"{said} {note}"
    if mapping is None or slot not in plate.of_the_file(mapping):
        mapping = plate.for_the_file([slot])
    return SpoolStart({**kwargs, "use_ams": True, "ams_mapping": mapping}, said=said)
