"""Which spool feeds each filament of a print that just started.

:func:`said_at_start` gives, for each filament the file uses, what is said of
the spool that feeds it (:mod:`kiln.spool_said`).  One whose spool cannot be
told has the file's plastic alone; no slot is guessed for it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from kiln.bambu_trays import EXTERNAL_SPOOL_TRAY
from kiln.multi_material import KIND_AFC, KIND_NONE, KIND_TOOL_CHANGER, MultiMaterialStatus

__all__ = ["said_at_start"]


def _wanted(
    filaments: Sequence[Any], grams: Sequence[float] | None, plastic: str | None, named: Sequence[int] | None,
) -> list[tuple[int, str | None]]:
    """The filaments the print uses, each as its place in the file (from 0)
    and the plastic it was sliced for."""
    if filaments:
        alone = len(filaments) == 1
        weighed = grams if grams is not None and len(grams) == len(filaments) else None
        return [
            (place, filament.material or (plastic if alone else None)) for place, filament in enumerate(filaments)
            if filament.used and (weighed is None or weighed[place] > 0)
        ]
    # No copy of the file to read: the slots its start named are its filaments.
    places = [place for place, slot in enumerate(named or ()) if slot >= 0] or [0]
    return [(place, plastic if len(places) == 1 else None) for place in places]


def _slot_of(place: int, named: Sequence[int] | None, status: MultiMaterialStatus) -> int | None:
    """The number of the slot that feeds the file's filament *place*,
    :data:`EXTERNAL_SPOOL_TRAY` for the feed outside any unit, or ``None``
    when nothing says."""
    if named is not None:
        if not named:
            return EXTERNAL_SPOOL_TRAY
        slot = named[place] if place < len(named) else -1
    elif status.kind == KIND_NONE:
        return EXTERNAL_SPOOL_TRAY
    elif not status.detected or status.driven_by_kiln:
        return None
    elif status.tool_map is not None:
        slot = status.tool_map[place] if place < len(status.tool_map) else -1
    else:
        slot = place if status.kind in (KIND_AFC, KIND_TOOL_CHANGER) else -1
    return slot if slot >= 0 else None


def _names_a_slot(adapter: Any) -> bool:
    """Whether the printer names a slot in use though it lists no unit."""
    return adapter.read_active_slot() is not None


def said_at_start(
    adapter: Any,
    status: MultiMaterialStatus,
    *,
    filaments: Sequence[Any] = (),
    grams: Sequence[float] | None = None,
    plastic: str | None = None,
    told: Mapping[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """What is said of each filament of the print *adapter* just started, as
    :mod:`kiln.print_filaments` keeps it.

    *status* is the printer's filament unit as read now, *filaments* and
    *grams* what the file declares, *plastic* its one plastic when the
    filaments name none, and *told* what the person said is loaded, by slot
    or tool number.
    """
    told = told or {}
    named = adapter.slots_named_at_start()
    wanted = _wanted(filaments, grams, plastic, named)
    trays = {tray.tray_id: tray for tray in status.slots}
    out: list[dict[str, Any]] = []
    for place, sliced_for in wanted:
        slot = _slot_of(place, named, status)
        printer = trays[slot].said if slot in trays else None
        mine = told.get(slot) if slot is not None else None
        if slot == EXTERNAL_SPOOL_TRAY:
            if len(wanted) == 1:
                printer = adapter.spool_on_the_feed()
            if mine is None and told and status.kind == KIND_NONE and (named is not None or not _names_a_slot(adapter)):
                mine = told.get(place) or (next(iter(told.values())) if len(told) == len(wanted) == 1 else None)
        said = {"file": sliced_for, "printer": printer, "told": mine}
        out.append({"position": place + 1, **{who: what for who, what in said.items() if what}})
    return out
