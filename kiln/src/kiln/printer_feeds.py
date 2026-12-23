"""How many filaments a printer prints in one job without anyone swapping a spool.

The one answer the print-start check asks (:func:`printer_feeds`).  A
filament changer the printer reports is not counted here: it is read live,
apart (:func:`kiln.multi_material.multi_material_status`).

The owner's number for this machine answers when they told Kiln one; else
Kiln's record of the model does, the heads the owner said are fitted
counted; else nothing does, and that is said.  Never raises.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)

#: Who said the number: the printer's owner (as a number, or as the heads
#: they said are fitted), or Kiln's record of the model.
OWNER = "owner"
FITTED = "fitted"
RECORD = "record"
#: Nothing Kiln holds says how many filaments this printer prints.
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Feeds:
    """How many filaments a printer prints in one job by itself.

    ``count`` is ``None`` when nothing Kiln holds says.  ``most`` is the most
    the model takes when its owners fit different numbers of heads, else
    ``None``.  ``said_by`` is :data:`OWNER`, :data:`FITTED`, :data:`RECORD`
    or :data:`UNKNOWN`.
    """

    count: int | None
    most: int | None = None
    said_by: str = UNKNOWN


def printer_feeds(printer_model: str | None, machine: str | None = None) -> Feeds:
    """How many filaments *machine*, a *printer_model*, prints in one job
    without anyone swapping a spool.  Never raises."""
    try:
        told = _owner_feeds(machine)
        if told is not None:
            return Feeds(told, None, OWNER)
        from kiln.slicer_profiles import stated_feeds

        stated, most = stated_feeds(printer_model)
        fitted = _fitted_positions(printer_model)
        if fitted is not None and (stated is None or fitted > stated):
            return Feeds(fitted, most, FITTED if stated is not None else RECORD)
        if stated is not None:
            return Feeds(stated, most, RECORD)
        return Feeds(None, most, UNKNOWN)
    except Exception:  # noqa: BLE001 -- a reader that cannot read says nothing
        logger.debug("filament count not read", exc_info=True)
        return Feeds(None)


def _owner_feeds(machine: str | None) -> int | None:
    """The number this printer's owner told Kiln, or ``None``."""
    name = (machine or "").strip()
    if not name:
        return None
    from kiln._pro_nozzle_bridge import consult_recorded_nozzle

    count = consult_recorded_nozzle(name).get("feeds")
    return count if isinstance(count, int) and not isinstance(count, bool) and count >= 1 else None


def _fitted_positions(printer_model: str | None) -> int | None:
    """How many nozzle positions a slice for *printer_model* uses, the ones
    its owner said are fitted included, when that is two or more."""
    from kiln.slicer_profiles import nozzle_positions, printer_nozzles

    record = printer_nozzles(printer_model)
    return nozzle_positions(record) if record is not None else None


__all__ = ["FITTED", "OWNER", "RECORD", "UNKNOWN", "Feeds", "printer_feeds"]
