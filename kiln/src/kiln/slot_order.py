"""Which slot of a filament changer each filament of a print file comes from,
on a printer that looks it up in a table of its own.

Kiln reads that table and does not write it.  A file whose spools sit in
other slots than the ones it draws from prints in the wrong colors, so its
start is held, and the person is told which spool goes in which slot.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from kiln.ams_routing import UNREAD_MATERIAL, Filament, Tray, _listed, plan_ams_mapping
from kiln.multi_material import KIND_CFS, MultiMaterialStatus, cfs_slot_name

SLOT_ORDER_CODE = "FILAMENTS_IN_OTHER_SLOTS"

#: Changers whose table, read before a start, is the one the print goes by.
_GOES_BY_ITS_TABLE: frozenset[str] = frozenset({KIND_CFS})


def goes_by_its_table(status: MultiMaterialStatus) -> bool:
    """Whether the printer whose changer reads *status* takes each filament
    of a file from the slot its own table names, and Kiln knows that table."""
    return status.kind in _GOES_BY_ITS_TABLE and bool(status.tool_map)


@dataclass(frozen=True)
class Drawn:
    """One filament of a file, the slot this printer draws it from, and the
    spool in that slot (``None`` for an empty one)."""

    filament: Filament
    slot: int
    where: str
    tray: Tray | None

    @property
    def holds(self) -> str:
        """What the slot holds, in words."""
        if self.tray is None:
            return "nothing"
        material = None if self.tray.material == UNREAD_MATERIAL else self.tray.material
        return Filament(hex6=self.tray.hex6, material=material).label

    @property
    def right(self) -> bool:
        """Whether that spool is the filament the file asks for.  A spool the
        printer names neither the color nor the plastic of is not judged."""
        if self.tray is None:
            return False
        if self.tray.hex6 is None and self.tray.material == UNREAD_MATERIAL:
            return True
        return plan_ams_mapping([self.filament], [self.tray]).ok


def drawn_from(
    filaments: Sequence[Filament], status: MultiMaterialStatus, at: Sequence[int] | None = None,
) -> list[Drawn]:
    """The slot each of a file's *filaments* comes from on the printer whose
    changer reads *status*; *at* is where each stands in the file's own list.
    Empty when the printer's table is not known, or is not the one a print
    goes by."""
    table = status.tool_map or ()
    if not goes_by_its_table(status):
        return []
    places = range(len(filaments)) if at is None else at
    trays = {tray.slot: tray for tray in status.slots}
    out: list[Drawn] = []
    for filament, tool in zip(filaments, places, strict=False):
        if not 0 <= tool < len(table):
            return []
        slot = table[tool]
        out.append(Drawn(filament, slot, f"slot {cfs_slot_name(slot)}", trays.get(slot)))
    return out


def said(drawn: Sequence[Drawn]) -> str:
    """``orange PLA from slot 1A and black PLA from slot 1B``."""
    return _listed([f"{d.filament.label} from {d.where}" for d in drawn])


def held(name: str, drawn: Sequence[Drawn]) -> dict[str, Any] | None:
    """The refusal for the file *name* when a filament it uses is not in the
    slot it is *drawn* from; ``None`` when every one is."""
    wrong = [d for d in drawn if not d.right]
    if len(drawn) < 2 or not wrong:
        return None
    comes = _listed([f"{d.filament.label} from {d.where}, which holds {d.holds}" for d in wrong])
    put = f"Put {_listed([f'{d.filament.label} in {d.where}' for d in wrong])}, then start it again."
    relabel = "If the printer has the wrong color for a slot, set the right one on its screen, then start it again."
    once = "To start it this once anyway, have your AI assistant start it again with `use_ams` set to true."
    return {
        "ok": False,
        "blocked": True,
        "code": SLOT_ORDER_CODE,
        "reason": (
            f"This printer takes the filaments of {name} from these slots: {comes}. It would print in the wrong "
            f"colors, so Kiln did not start it. {put} {relabel} {once}"
        ),
        "slots": [
            {"slot": d.where, "wants": d.filament.label, "holds": d.holds, "right": d.right} for d in drawn
        ],
        "suggestions": [put, relabel, once],
    }
