"""The bed a fit check holds a part to, and where that size came from.

A check that asks whether a part fits needs one bed.  This is the one place
that picks it, so every check picks the same way and can say what it picked:

1. a printer on record for this person: the printer named, when it is one
   of theirs, else the one :mod:`kiln.which_printer` chooses (during a call
   Kiln's servers run for another computer, that computer's printers,
   :mod:`kiln.callers_printers`).  Its own bed, from
   :func:`kiln.printers.bed_fit.printer_bed`;
2. a printer model named that is not on record: that model's bed;
3. a bed size the caller typed, only when no printer is on record;
4. nothing: the fit is not checked.  A layout tool that must lay parts out
   on some plate passes *default*, and the answer says nobody chose it.

A typed size never stands in for the bed of a printer on record: the check
is judged against that printer, and the typed size is only said beside it.
When a different model is named, the answer is for that model, and the
person's own printer rides along (:attr:`AssumedBed.own`) so a door can say
first whether the part fits the printer they have.

Reads names and records only: nothing is sent to a printer.  Never raises.
The same at every plan, signed in or not.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

#: The bed of a printer on record for this person.
PRINTER = "printer"
#: The bed of a printer model the caller named that is not on record.
NAMED_MODEL = "named_model"
#: A bed size the caller typed, with no printer on record.
STATED = "stated"
#: A size a layout tool uses when nobody chose one.
DEFAULT = "default"
#: No bed: the fit was not checked.
NONE = "none"

#: The key every reply carries this answer under.
REPLY_KEY = "bed_used"

Volume = tuple[float, ...]


def _mm(volume: Sequence[float] | None) -> str:
    if not volume:
        return ""
    return " x ".join(f"{float(v):g}" for v in volume) + " mm"


def _display(printer: str | None) -> str:
    """A model's catalogue name, else the name as given."""
    try:
        from kiln.printers.bed_fit import catalogue_printer_id, get_printer_display_name

        return get_printer_display_name(catalogue_printer_id(printer) or "") or str(printer)
    except Exception:  # noqa: BLE001
        return str(printer)


def _valid(size: Any) -> Volume | None:
    """*size* as two or three positive lengths, else ``None``.  A missing
    height (``None`` third value) is a plate: two lengths."""
    if size is None:
        return None
    try:
        values = [v for v in size]
    except TypeError:
        return None
    if len(values) == 3 and values[2] in (None, 0):
        values = values[:2]
    if len(values) not in (2, 3):
        return None
    try:
        out = tuple(float(v) for v in values)
    except (TypeError, ValueError):
        return None
    return out if all(v > 0 for v in out) else None


def holds(volume: Sequence[float] | None, span: Sequence[float] | None) -> bool | None:
    """Whether a part of *span* (x, y, z mm) fits *volume* on the axes
    *volume* states, as it lies or turned a quarter turn on the plate.
    ``None`` when either is unknown."""
    if not volume or not span:
        return None
    try:
        part = [float(s) for s in span]
        bed = [float(b) for b in volume]
    except (TypeError, ValueError):
        return None
    if len(part) < 2 or len(bed) < 2:
        return all(s <= b for s, b in zip(part, bed, strict=False))
    flat = (part[0] <= bed[0] and part[1] <= bed[1]) or (part[1] <= bed[0] and part[0] <= bed[1])
    return flat and all(s <= b for s, b in zip(part[2:], bed[2:], strict=False))


@dataclass(frozen=True)
class AssumedBed:
    """One answer.

    :param volume: The bed the check holds the part to (x, y and, when
        known, z in mm), or ``None`` when the fit is not checked.
    :param source: :data:`PRINTER`, :data:`NAMED_MODEL`, :data:`STATED`,
        :data:`DEFAULT` or :data:`NONE`.
    :param printer: The printer or model the bed belongs to.
    :param bed_said: Where that printer's bed comes from, as a clause.
    :param chosen_as: Why this printer, when nobody named it.
    :param stated: The size the caller typed, when they typed one.
    :param own: The person's own printer, when a different model was named.
    :param no_bed_for: A printer on record whose bed Kiln does not know.
    """

    volume: Volume | None
    source: str
    printer: str | None = None
    bed_said: str = ""
    chosen_as: str = ""
    stated: Volume | None = None
    own: AssumedBed | None = None
    no_bed_for: str | None = None
    #: The size the caller typed, kept within the printer's own bed, is
    #: the size used (a layout or scaling tool aiming smaller than the bed).
    within: Volume | None = None

    @property
    def checked(self) -> bool:
        """Whether a bed was chosen at all."""
        return self.volume is not None

    def holds(self, span: Sequence[float] | None) -> bool | None:
        """Whether a part of *span* fits this bed; ``None`` when unknown."""
        return holds(self.volume, span)

    def sentence(self) -> str:
        """Which bed was used and where it came from, in one or two sentences."""
        size = _mm(self.volume)
        if self.source == PRINTER and self.within is not None:
            why = f" ({self.chosen_as})" if self.chosen_as else ""
            return (
                f"Held to {size}: the size you gave, kept within the bed of your printer "
                f"{self.printer}{why}, {_mm(self.within)}."
            )
        if self.source == PRINTER:
            why = f" ({self.chosen_as})" if self.chosen_as else ""
            said = f", {self.bed_said}" if self.bed_said else ""
            return f"Checked against the bed of your printer {self.printer}{why}: {size}{said}."
        if self.source == NAMED_MODEL:
            return (
                f"Checked against the bed of the {_display(self.printer)}, a printer model you named: {size}. "
                "It is not a printer Kiln has on record for you."
            )
        if self.source == STATED:
            lead = f"Checked against a bed size you gave: {size}. It is not a printer Kiln read"
            if self.no_bed_for:
                return f"{lead}: Kiln has no bed on record for {self.no_bed_for}."
            return f"{lead}; name your printer to check against its real bed."
        if self.source == DEFAULT:
            return (
                f"Laid out on a {size} plate, a size nobody chose. "
                "Name your printer to use its real bed."
            )
        if self.no_bed_for:
            return (
                f"Not checked against a printer bed: Kiln has no bed on record for {self.no_bed_for}. "
                "Give the bed size to check it."
            )
        return (
            "Not checked against a printer bed: Kiln knows of no printer for you. "
            "Name your printer to check whether the part fits."
        )

    def lead(self, span: Sequence[float] | None) -> str:
        """The sentence that comes before anything else: the part does not
        fit the person's own printer while the check was for a model they
        named.  ``""`` when it fits, or when there is no other printer."""
        own = self.own
        if own is None or own.volume is None or own.holds(span) is not False:
            return ""
        return (
            f"This part does not fit your printer {own.printer}: the part is {_mm(span)} "
            f"and its bed is {_mm(own.volume)}."
        )

    def misfit(self, span: Sequence[float] | None) -> str:
        """One sentence when a part of *span* does not fit this bed; ``""``
        when it fits, or when either size is unknown."""
        if self.holds(span) is not False:
            return ""
        if self.source == PRINTER:
            whose = f"the bed of your printer {self.printer}"
        elif self.source == NAMED_MODEL:
            whose = f"the bed of the {_display(self.printer)}"
        else:
            whose = "that bed"
        return f"This part does not fit {whose}: the part is {_mm(span)} and the bed is {_mm(self.volume)}."

    def stated_line(self, span: Sequence[float] | None = None) -> str:
        """One sentence about the size the caller typed, when it was not the
        bed used.  ``""`` when nothing was typed or the typed size was used."""
        if self.stated is None or self.source == STATED or self.within is not None:
            return ""
        if self.volume is not None and tuple(self.stated) == tuple(self.volume[: len(self.stated)]):
            return ""
        whose = f"the bed of your printer {self.printer}" if self.source == PRINTER else "the bed used"
        line = f"The size you gave, {_mm(self.stated)}, is not {whose}"
        fits = holds(self.stated, span)
        if fits is True:
            return f"{line}; that size would hold the part."
        if fits is False:
            return f"{line}; that size would not hold the part either."
        return f"{line}."

    def notes(self, span: Sequence[float] | None = None) -> list[str]:
        """Every sentence this answer adds to a reply, in order: the lead,
        which bed was used, and what the typed size would hold."""
        return [s for s in (self.lead(span), self.sentence(), self.stated_line(span)) if s]

    def to_dict(self, span: Sequence[float] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "checked": self.checked,
            "bed_mm": list(self.volume) if self.volume else None,
            "source": self.source,
            "printer": self.printer,
            "note": " ".join(self.notes(span)),
        }
        if self.stated is not None:
            out["size_you_gave_mm"] = list(self.stated)
        if self.own is not None and self.own.volume is not None:
            out["your_printer"] = {"printer": self.own.printer, "bed_mm": list(self.own.volume)}
            fits = self.own.holds(span)
            if fits is not None:
                out["your_printer"]["fits"] = fits
        return out


def _hosted_without_facts() -> bool:
    try:
        from kiln import callers_printers
        from kiln.runtime_env import is_hosted_multitenant

        return is_hosted_multitenant() and not callers_printers.known()
    except Exception:  # noqa: BLE001 -- a computer of the person's own
        return False


def _on_record(name: str) -> str | None:
    """The person's printer *name* means, as they call it, or ``None`` when
    it is not one of theirs."""
    try:
        from kiln import callers_printers

        if callers_printers.known():
            found = callers_printers.printer(name)
            return str(found.get("name") or name) if found else None
        if _hosted_without_facts():
            return None
        from kiln.registry import get_printer_registry

        found = get_printer_registry().resolve_name(name)
        if found is not None:
            return found
        return name if name in _configured_names() else None
    except Exception:  # noqa: BLE001 -- an unreadable registry holds no printer
        logger.debug("assumed bed: registry not read", exc_info=True)
        return None


def _configured_names() -> set[str]:
    """The printers this install's setup file names."""
    try:
        from kiln.printer_model_resolver import _load_yaml_config

        printers = (_load_yaml_config() or {}).get("printers")
        return {str(n) for n in printers} if isinstance(printers, dict) else set()
    except Exception:  # noqa: BLE001
        return set()


def _printer_bed(name: str) -> Any:
    try:
        from kiln.printers.bed_fit import printer_bed

        return printer_bed(name)
    except Exception:  # noqa: BLE001 -- a bed that cannot be read is no bed
        logger.debug("assumed bed: bed of %r not read", name, exc_info=True)
        return None


def _of_printer(name: str, chosen_as: str = "") -> AssumedBed | None:
    bed = _printer_bed(name)
    if bed is None:
        return None
    return AssumedBed(tuple(float(v) for v in bed.volume), PRINTER, name, bed.said, chosen_as)


def _configured_printer() -> str | None:
    """The printer this install is set up for, by its name when it has one,
    when no printer is registered (a terminal run reads the setup file, not
    a running server)."""
    from kiln import callers_printers

    if callers_printers.known() or _hosted_without_facts():
        return None
    try:
        from kiln.printer_model_resolver import resolve_active_printer_name, resolve_printer_model

        model = resolve_printer_model()
        if not model:
            return None
        return resolve_active_printer_name() or model
    except Exception:  # noqa: BLE001
        return None


def _own_printer(choice: Any) -> tuple[AssumedBed | None, str | None]:
    """The person's own printer as an answer, and the name of a printer on
    record whose bed Kiln does not know."""
    machines = tuple(getattr(choice, "machines", ()) or ())
    chosen = getattr(choice, "printer", None)
    if chosen and getattr(choice, "how", "") != "named":
        found = _of_printer(chosen, getattr(choice, "why", "") or "")
        return (found, None) if found is not None else (None, chosen)
    if machines:
        beds = [b for b in (_of_printer(m) for m in machines) if b is not None]
        if not beds:
            return None, machines[0] if len(machines) == 1 else None
        if len(beds) == 1 and len(machines) == 1:
            return beds[0], None
        largest = max(beds, key=lambda b: _area(b.volume))
        why = f"the largest bed among your {len(machines)} printers; name the one this is for"
        return AssumedBed(largest.volume, PRINTER, largest.printer, largest.bed_said, why), None
    configured = _configured_printer()
    if configured:
        found = _of_printer(configured, "the printer this install is set up for")
        return (found, None) if found is not None else (None, configured)
    return None, None


def _area(volume: Volume | None) -> float:
    total = 1.0
    for v in volume or ():
        total *= float(v)
    return total


def assumed_bed(
    printer_id: str | None = None,
    *,
    stated: Sequence[Any] | None = None,
    default: Sequence[float] | None = None,
    choice: Any = None,
    typed_may_shrink: bool = False,
) -> AssumedBed:
    """The bed a fit check should hold a part to.

    *printer_id* is the printer or model the caller named, if any.  *stated*
    is the bed size the caller typed (two or three lengths); it is the bed
    only when no printer is on record.  *default* is the size a layout tool
    falls back to when nothing else answers; left out, nothing answers and
    the fit is not checked.  *choice* is a
    :class:`kiln.which_printer.PrinterChoice` the caller already made (kiln-pro
    reads the caller's plan when it chooses); left out, it is made here.
    *typed_may_shrink* is for a tool that lays out or scales a part to a
    size: there a typed size smaller than the printer's bed is the size
    used, kept within that bed axis by axis.  A typed size never makes the
    bed bigger.  Never raises.
    """
    try:
        return _assumed_bed(
            printer_id, stated=stated, default=default, choice=choice, typed_may_shrink=typed_may_shrink,
        )
    except Exception:  # noqa: BLE001 -- a check never dies over which bed
        logger.debug("assumed bed failed", exc_info=True)
        size = _valid(stated)
        if size is not None:
            return AssumedBed(size, STATED, stated=size)
        fallback = _valid(default)
        return AssumedBed(fallback, DEFAULT) if fallback else AssumedBed(None, NONE)


def _assumed_bed(
    printer_id: str | None,
    *,
    stated: Sequence[Any] | None,
    default: Sequence[float] | None,
    choice: Any,
    typed_may_shrink: bool = False,
) -> AssumedBed:
    typed = _valid(stated)
    named = (printer_id or "").strip()

    if named:
        mine = _on_record(named)
        if mine is not None:
            found = _of_printer(mine)
            if found is not None:
                return _with_typed(found, typed, typed_may_shrink)
            if typed is not None:
                return AssumedBed(typed, STATED, stated=typed, no_bed_for=mine)
            return AssumedBed(None, NONE, no_bed_for=mine)
        model = _printer_bed(named)
        if model is not None:
            if choice is None:
                from kiln.which_printer import which_printer

                choice = which_printer()
            own, _ = _own_printer(choice)
            return AssumedBed(
                tuple(float(v) for v in model.volume), NAMED_MODEL, named, model.said,
                stated=typed, own=own,
            )
        # A name that is neither one of theirs nor a model Kiln knows: the
        # caller's own words about it stand, said as theirs.
        if typed is not None:
            return AssumedBed(typed, STATED, stated=typed)
        return AssumedBed(None, NONE)

    if choice is None:
        from kiln.which_printer import which_printer

        choice = which_printer()
    own, no_bed_for = _own_printer(choice)
    if own is not None:
        return _with_typed(own, typed, typed_may_shrink)
    if typed is not None:
        return AssumedBed(typed, STATED, stated=typed, no_bed_for=no_bed_for)
    fallback = _valid(default)
    if fallback is not None:
        return AssumedBed(fallback, DEFAULT, no_bed_for=no_bed_for)
    return AssumedBed(None, NONE, no_bed_for=no_bed_for)


def bed_for_door(
    printer_id: str | None = None,
    *,
    stated: Sequence[Any] | None = None,
    default: Sequence[float] | None = None,
    choice: Any = None,
    typed_may_shrink: bool = False,
    instead: str,
) -> AssumedBed:
    """:func:`assumed_bed` for a door that refuses a printer it has no bed
    for: a printer named, with no bed Kiln knows and no size typed, raises
    :class:`kiln.printers.bed_fit.UnknownPrinterError`, its sentence naming
    what to do *instead*."""
    bed = assumed_bed(
        printer_id, stated=stated, default=default, choice=choice, typed_may_shrink=typed_may_shrink,
    )
    if (printer_id or "").strip() and bed.volume is None:
        from kiln.printers.bed_fit import UnknownPrinterError, no_bed_reason

        raise UnknownPrinterError(no_bed_reason(printer_id, instead=instead))
    return bed


def default_plate(height: bool = False) -> Volume:
    """The plate a layout or scaling tool uses when no printer is on record
    and no size was given: :data:`kiln.stage_plate.DEFAULT_PLATE_MM` square
    (a cube with *height*)."""
    from kiln.stage_plate import DEFAULT_PLATE_MM

    side = float(DEFAULT_PLATE_MM)
    return (side, side, side) if height else (side, side)


def plate_for_door(
    printer_id: str | None,
    width: float | None,
    depth: float | None,
    *,
    instead: str,
) -> tuple[AssumedBed, float, float, str | None]:
    """The plate a layout door lays parts out on: ``(answer, width, depth,
    printer)``.  *printer* is the printer whose own bed it is, to hand on to
    a reader that names the bed, else ``None``.  A typed size is the plate
    only with no printer on record, or when it is smaller than that
    printer's bed; with neither, :func:`default_plate`, said as a size
    nobody chose."""
    typed = (width, depth) if width and depth else None
    bed = bed_for_door(
        printer_id, stated=typed, default=default_plate(), typed_may_shrink=True, instead=instead,
    )
    volume = bed.volume or default_plate()
    printer = bed.printer if bed.source in (PRINTER, NAMED_MODEL) and bed.within is None else None
    return bed, float(volume[0]), float(volume[1]), printer


def printer_fields(bed: AssumedBed) -> dict[str, Any]:
    """The catalogue fields a door adds when the bed is a printer's own:
    ``bed_size_source``, ``bed_size_model_id`` and ``bed_dims_mm``; ``{}``
    otherwise."""
    if bed.source not in (PRINTER, NAMED_MODEL) or not bed.printer or bed.volume is None:
        return {}
    try:
        from kiln.printers.bed_fit import resolve_build_volume_printer_id

        model = resolve_build_volume_printer_id(bed.printer)
    except Exception:  # noqa: BLE001
        model = None
    if not model:
        return {}
    return {"bed_size_source": "printer_intelligence", "bed_size_model_id": model, "bed_dims_mm": list(bed.volume)}


def _with_typed(found: AssumedBed, typed: Volume | None, may_shrink: bool = False) -> AssumedBed:
    if typed is None:
        return found
    bed = found.volume or ()
    if may_shrink and any(t < b for t, b in zip(typed, bed, strict=False)):
        kept = tuple(min(t, b) for t, b in zip(typed, bed, strict=False)) + tuple(bed[len(typed):])
        return AssumedBed(
            kept, found.source, found.printer, found.bed_said, found.chosen_as, stated=typed, within=bed,
        )
    return AssumedBed(found.volume, found.source, found.printer, found.bed_said, found.chosen_as, stated=typed)


def volume3(bed: AssumedBed) -> tuple[float, float, float] | None:
    """The bed as three lengths, for a check that needs a height; ``None``
    when the bed is unknown or states no height."""
    if bed.volume is None or len(bed.volume) != 3:
        return None
    x, y, z = bed.volume
    return (x, y, z)


__all__ = [
    "DEFAULT", "NAMED_MODEL", "NONE", "PRINTER", "REPLY_KEY", "STATED",
    "AssumedBed", "assumed_bed", "bed_for_door", "default_plate", "holds", "plate_for_door", "printer_fields",
    "volume3",
]
