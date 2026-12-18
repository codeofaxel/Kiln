"""What a material asks of the slicer: temperatures, melt rate and cooling.

A slice declared for a material carries that material's settings, not
only its density.  The material's settings come from the curated material ranges,
Kiln's settings per printer, or a product's own figures through the
filament resolver, and each must reach the slice, every speed the material
limits included.

So the settings a material needs are decided HERE, once, and written at the
chokepoint every slice passes through
(:func:`kiln.slicer_filament.ensure_profile_filament`):

* **Temperatures** -- the product's own when the caller named one
  (``bambu_tpu_95a``), else Kiln's settings for the material on this
  printer, else the middle of the material's printing range.  Never above
  what the printer is rated for, and a material whose lowest printing
  temperature the hotend cannot reach is refused, by the verdict the print
  gate itself gives (:func:`kiln.printers.print_gate.check_material_temp`).
* **Melt rate** -- ``filament_max_volumetric_speed``, the most plastic a
  second the material can be pushed through a nozzle.  PrusaSlicer holds
  every extruding move under it, and OrcaSlicer takes it as its filament's
  own ceiling (:mod:`kiln.slicer_orca`).
* **Cooling** -- the part fan's ceiling.

Three rules keep it honest:

* A setting the caller stated is theirs.  A caller who states any key of a
  concept (:data:`CONCEPT_KEYS`) owns the concept, and the response names it
  as kept.
* A printer profile's own numbers stand for the material it was tuned for
  (:data:`PROFILE_MATERIAL`) wherever they sit inside that material's range;
  with the range not in hand they stand unchecked, and the slice says so.
* A profile that is the caller's own file is never edited, only compared,
  and the response says where it differs from what the material needs.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)

#: The material Kiln's bundled printer profiles are tuned for.  Pinned by
#: ``test_slicer_material.py``: every bundled profile's temperatures sit in
#: this material's range, or the profile says what it is tuned for instead.
PROFILE_MATERIAL = "pla"

#: Each thing a material decides, and the slicer keys that carry it.  The
#: hotend's own ceiling (``max_volumetric_speed``, written for every printer
#: profile) is in the flow concept so that a caller who states it is heard as
#: speaking about flow; the material writes only its own key.
CONCEPT_KEYS: dict[str, tuple[str, ...]] = {
    "nozzle": ("temperature", "first_layer_temperature"),
    "bed": ("bed_temperature", "first_layer_bed_temperature"),
    "flow": ("filament_max_volumetric_speed", "max_volumetric_speed"),
    "fan": ("min_fan_speed", "max_fan_speed"),
}

#: Where a value came from.  The response carries these words.
SOURCE_PRODUCT = "product"
SOURCE_PRINTER = "printer"
SOURCE_MATERIAL = "material"
#: The slicer's own preset for the filament (:func:`kiln.maker_slicer.maker_temperatures`).
SOURCE_SLICER_PRESET = "slicer_preset"

#: The code a slice is refused with when the material's printing
#: temperatures are not in hand and the slicer keeps no preset of its own.
TEMPERATURES_NOT_IN_HAND = "MATERIAL_TEMPERATURES_NOT_IN_HAND"

#: What the slicing chokepoint did with a material's settings.
APPLIED = "applied"
PROFILE = "profile"
YOURS = "yours"
UNKNOWN = "unknown"


class MaterialRefused(Exception):
    """The printer cannot print the material: its hotend never gets hot enough.

    Carries the print gate's verdict -- ``code`` and the reason in words --
    so a slice refuses with exactly the sentence a print would.
    """

    def __init__(self, verdict: Mapping[str, Any]) -> None:
        super().__init__(str(verdict.get("reason") or "This printer cannot print that material."))
        self.code = str(verdict.get("code") or "MATERIAL_EXCEEDS_HOTEND")
        self.verdict = dict(verdict)


class TemperaturesNotInHand(MaterialRefused):
    """The material's printing temperatures are not in hand and the slicer
    keeps no preset of its own for it, so nothing is sliced: ``code`` is
    :data:`TEMPERATURES_NOT_IN_HAND`."""


@dataclass(frozen=True)
class Need:
    """One concept's settings, and why they are what they are."""

    concept: str
    values: tuple[tuple[str, str], ...]
    source: str
    why: str
    #: A sentence when the value was held under the printer's rating.
    held: str = ""
    #: A sentence when a better figure could not be had, and why.
    missing: str = ""


@dataclass(frozen=True)
class MaterialNeeds:
    """What a material asks of the slicer on one printer."""

    #: The material as a person names it: ``"TPU"``, ``"Bambu Lab TPU 95A"``.
    label: str
    #: The curated catalog id, ``"tpu"``.
    material_id: str
    #: True when the caller named a product, whose own figures were used.
    product: bool
    needs: tuple[Need, ...]
    nozzle_range: tuple[int, int] | None
    bed_range: tuple[int, int] | None
    flow_ceiling: float | None
    #: The print gate's verdict when the printer cannot melt the material.
    refusal: dict[str, Any] | None = None
    #: The concepts (``"nozzle"``, ``"bed"``) given no value because the
    #: material's printing temperatures are not in hand.
    missing: tuple[str, ...] = ()
    #: Why they are not in hand (:class:`kiln.served_answer.Miss`), when they are not.
    miss: Any = None
    #: The sentence said when the printer's melt check could not be made.
    unchecked: str = ""
    #: The sentence said when the slicer's own preset gave the temperatures
    #: (:func:`with_slicer_preset`).
    preset_note: str = ""

    def values(self) -> dict[str, str]:
        """Every setting this material asks for, as slicer keys."""
        return {key: value for need in self.needs for key, value in need.values}


@dataclass(frozen=True)
class MaterialReport:
    """What the slicing chokepoint did with a material's settings, in words."""

    material: str
    outcome: str
    note: str
    #: ``(key, before, after, source)`` for each value written.
    changed: tuple[tuple[str, str, str, str], ...] = ()
    #: ``(key, value)`` the caller stated, left as they were.
    kept: tuple[tuple[str, str], ...] = ()
    #: ``(setting, value in the profile, what the material needs)`` -- a
    #: caller's own profile, compared and not edited.
    differs: tuple[tuple[str, str, str], ...] = ()
    #: The sentences a slice's own message carries beside the note: where
    #: its temperatures came from when they were not Kiln's, and a check
    #: that could not be made.  ``""`` when there is nothing to say.
    said: str = ""

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"material": self.material, "outcome": self.outcome, "note": self.note}
        if self.changed:
            d["changed"] = [
                {"setting": k, "from": before, "to": after, "because": source}
                for k, before, after, source in self.changed
            ]
        if self.kept:
            d["kept"] = [{"setting": k, "value": v, "because": "stated"} for k, v in self.kept]
        if self.differs:
            d["differs"] = [{"setting": s, "profile": p, "material": m} for s, p, m in self.differs]
        return d


# ---------------------------------------------------------------------------
# Resolving a material
# ---------------------------------------------------------------------------


def _number(value: Any) -> float | None:
    """The first number in a scalar or a ``,``/``;`` vector, or ``None``."""
    for raw in str(value if value is not None else "").replace(";", ",").split(","):
        raw = raw.strip()
        if raw:
            try:
                return float(raw)
            except ValueError:
                return None
    return None


def _span(pair: Any) -> tuple[int, int] | None:
    if isinstance(pair, (list, tuple)) and len(pair) >= 2:
        return int(pair[0]), int(pair[1])
    return None


def _middle(span: tuple[int, int] | None) -> int | None:
    return (span[0] + span[1]) // 2 if span else None


def _short_name(display_name: str) -> str:
    """``"TPU (Thermoplastic Polyurethane)"`` -> ``"TPU"``."""
    return display_name.split(" (")[0].strip() or display_name


def _catalog_profile(word: str) -> Any:
    """The curated material *word* names, through the cost table's family as a last resort.

    ``catalog_keys`` matches spellings and never a family, which is right for
    an engineering table.  A slice is told what a filament IS, and "PLA
    Basic", "Rapid PETG" and "Hyper PLA" are PLA and PETG to a slicer -- so
    the one lookup the weight already uses (:func:`kiln.cost_estimator.resolve_material`)
    answers when the catalog has no spelling for the word.
    """
    from kiln.cost_estimator import resolve_material
    from kiln.design_intelligence import get_material_profile

    profile = get_material_profile(word)
    if profile is None:
        row = resolve_material(word)
        if row is not None:
            profile = get_material_profile(row.name)
    return profile


def _printer_settings(printer_id: str, catalog_id: str) -> tuple[Any, str] | None:
    """Kiln's settings for the material on *printer_id*, and the printer's name.

    The printer table spells materials the way printers and their makers do
    (``"PLA-CF"``, ``"PA-CF"``, ``"PEI 9085"``); each is matched to the
    catalog through :func:`kiln.catalog_keys.resolve_material_key`, so one
    vocabulary decides both.  A printer the table does not know answers
    nothing: its fallback profile describes no machine in particular.
    """
    from kiln.catalog_keys import resolve_material_key
    from kiln.design_intelligence import _get_kb
    from kiln.printer_intelligence import get_printer_intel

    try:
        intel = get_printer_intel(printer_id)
    except KeyError:
        return None
    if intel.id == "default":
        return None
    catalog = list(_get_kb().materials)
    for spelled, settings in intel.materials.items():
        if resolve_material_key(spelled, catalog) == catalog_id:
            return settings, intel.display_name
    return None


def material_needs(
    material: str | None,
    *,
    printer_id: str | None = None,
    label: str | None = None,
    nozzle_mm: float | None = None,
) -> MaterialNeeds | None:
    """What *material* asks of the slicer on *printer_id*, or ``None`` when Kiln knows nothing of it.

    *material* is a caller's word for a filament -- a catalog id (``"tpu"``),
    a printer's spelling (``"PLA-CF"``), or a product (``"bambu_tpu_95a"``).
    *label* is the name the response should use; the material's own short
    name when omitted.  *nozzle_mm* is the nozzle the slice is for; the
    printer's own profile's when omitted.  Never raises.
    """
    word = str(material or "").strip()
    if not word:
        return None
    try:
        return _resolve(word, printer_id=printer_id, label=label, nozzle_mm=nozzle_mm)
    except Exception:  # noqa: BLE001 -- a lookup must never fail a slice
        logger.debug("Material settings for %r could not be resolved", word, exc_info=True)
        return None


def _resolve(word: str, *, printer_id: str | None, label: str | None, nozzle_mm: float | None) -> MaterialNeeds | None:
    from kiln._pro_material_properties_bridge import material_temperatures
    from kiln.design_intelligence import get_brand_filament_profile

    product = get_brand_filament_profile(word.lower())
    catalog = _catalog_profile(product.parent_material if product else word)
    if catalog is None:
        return None
    # The product's name when the caller named one; the material's for every
    # figure that is the material's, whatever the product.
    material_name = label if label and not product else _short_name(catalog.display_name)
    name = f"{product.brand} {product.product_name}" if product else material_name
    slicing = catalog.slicing or {}
    temps = material_temperatures(catalog.material_id, profile=catalog)
    nozzle_range = temps.nozzle_range
    bed_range = temps.bed_range

    tuned = _printer_settings(printer_id, catalog.material_id) if printer_id else None
    printer_name = tuned[1] if tuned else ""
    on_printer = tuned[0] if tuned else None
    limits = _limits(printer_id)

    def pick(product_value: Any, printer_value: Any, material_value: Any, *, material_why: str) -> tuple[Any, str, str]:
        if product is not None and product_value is not None:
            return product_value, SOURCE_PRODUCT, f"{name}'s own settings"
        if printer_value is not None:
            return printer_value, SOURCE_PRINTER, f"Kiln's settings for {material_name} on the {printer_name}"
        return material_value, SOURCE_MATERIAL, material_why

    needs: list[Need] = []
    # A named spool whose own tune is not in hand (below Kiln Pro, signed
    # out, offline) is sliced at its family's range, and the reason says so
    # by name -- never a family figure passed off as the brand's.
    tune_missing = ""
    if product is not None and not product.has_figures():
        from kiln.design_intelligence import brand_figures_unanswered

        why_missing = brand_figures_unanswered(product.parent_material)
        tune_missing = f"; {name}'s own tune is not in hand" + (f" ({why_missing})" if why_missing else "")
    nozzle, source, why = pick(
        product.nozzle_temp_optimal_c if product else None,
        on_printer.hotend if on_printer else None,
        _middle(nozzle_range),
        material_why=f"the middle of {material_name}'s printing range{tune_missing}",
    )
    unset: list[str] = []
    if nozzle is not None:
        nozzle, held = _hold(int(nozzle), limits.get("hotend"), "hotend", name)
        needs.append(Need("nozzle", (("temperature", str(nozzle)), ("first_layer_temperature", str(nozzle))), source, why, held))
    elif temps.missing:
        unset.append("nozzle")
    bed, source, why = pick(
        product.bed_temp_optimal_c if product else None,
        on_printer.bed if on_printer else None,
        _middle(bed_range),
        material_why=f"the middle of {material_name}'s bed range{tune_missing}",
    )
    if bed is not None:
        bed, held = _hold(int(bed), limits.get("bed"), "bed", name)
        needs.append(Need("bed", (("bed_temperature", str(bed)), ("first_layer_bed_temperature", str(bed))), source, why, held))
    elif temps.missing:
        unset.append("bed")
    own_flow = product.max_volumetric_speed_mm3s if product else None
    machine = _printer_melt(printer_id, nozzle_mm, catalog.material_id) if printer_id and own_flow is None else None
    missing = ""
    if own_flow is not None:
        flow, source, why = own_flow, SOURCE_PRODUCT, f"{name}'s own settings"
    elif machine and machine.mm3s is not None:
        flow, source = machine.mm3s, SOURCE_PRINTER
        why = f"{BASIS_WORDS.get(machine.basis, BASIS_WORDS['slicer_presets'])} {material_name} on the {machine.printer}"
    else:
        flow, source = slicing.get("max_volumetric_speed_mm3s"), SOURCE_MATERIAL
        why = f"the most cautious figure slicer makers give {material_name}"
        missing = machine.missing if machine else ""
    if flow:
        needs.append(
            Need("flow", (("filament_max_volumetric_speed", f"{float(flow):g}"),), source, why, missing=missing)
        )
    fan, source, why = pick(
        None,
        on_printer.fan if on_printer else None,
        slicing.get("fan_max_pct"),
        material_why=f"{material_name}'s cooling",
    )
    if fan is not None:
        values = [("max_fan_speed", str(int(fan)))]
        if slicing.get("fan_min_pct") is not None and source == SOURCE_MATERIAL:
            values.insert(0, ("min_fan_speed", str(int(slicing["fan_min_pct"]))))
        needs.append(Need("fan", tuple(values), source, why))

    return MaterialNeeds(
        label=name,
        material_id=catalog.material_id,
        product=product is not None,
        needs=tuple(needs),
        nozzle_range=nozzle_range,
        bed_range=bed_range,
        flow_ceiling=float(flow) if flow else None,
        refusal=_refusal(printer_id, catalog.material_id),
        missing=tuple(unset),
        miss=temps.miss if temps.missing else None,
        unchecked=_unchecked(printer_id, catalog.material_id),
    )


#: How a printer's own figure was established, in a slice note's words.
BASIS_WORDS = {
    "maker": "the figure the printer's maker gives",
    "slicer_presets": "the figure slicer presets give",
}


class _MachineFlow(NamedTuple):
    """A printer's own melt rate for one material, or why there is none."""

    mm3s: float | None
    #: How it was established: ``"maker"`` or ``"slicer_presets"``.
    basis: str
    #: The printer as the catalog names it.
    printer: str
    #: The sentence saying why no figure came; empty when the table has none.
    missing: str


def _printer_melt(printer_id: str, nozzle_mm: float | None, material_id: str) -> _MachineFlow | None:
    """The printer's own melt rate for the material at the nozzle; ``None``
    for a printer the catalog does not know."""
    from kiln import _pro_melt_bridge as melt
    from kiln.printer_intelligence import get_printer_intel

    try:
        intel = get_printer_intel(printer_id)
    except KeyError:
        return None
    if intel.id == "default":
        return None
    nozzle = float(nozzle_mm) if nozzle_mm else _profile_nozzle(printer_id)
    hit = melt.printer_melt_rate(intel.id, nozzle, material_id)
    if hit is not None:
        return _MachineFlow(hit[0], hit[1], intel.display_name, "")
    why_not = melt.unanswered(intel.id, nozzle)
    return _MachineFlow(None, "", intel.display_name, f"{why_not}." if why_not else "")


def _profile_nozzle(printer_id: str) -> float:
    """The nozzle the printer's own profile is written for; 0.4 mm without one."""
    from kiln.slicer_profiles import get_slicer_profile

    try:
        raw = str(get_slicer_profile(printer_id).settings.get("nozzle_diameter", "0.4"))
        return float(raw.replace(";", ",").split(",")[0])
    except (KeyError, ValueError):
        return 0.4


def _limits(printer_id: str | None) -> dict[str, float]:
    """The printer's rated hotend and bed ceilings, through the one door for printer limits."""
    if not printer_id:
        return {}
    from kiln.safety_profiles import get_profile

    try:
        profile = get_profile(printer_id)
    except KeyError:
        return {}
    return {"hotend": profile.max_hotend_temp, "bed": profile.max_bed_temp}


def _hold(value: int, ceiling: float | None, heater: str, name: str) -> tuple[int, str]:
    """*value*, held at the printer's rated *ceiling* when it asks for more."""
    if ceiling is None or value <= ceiling:
        return value, ""
    held = int(ceiling)
    return held, (
        f"{name} wants {value} °C on the {heater}; this printer's {heater} is rated to {held} °C, "
        f"so the {heater} is set to {held} °C."
    )


def _refusal(printer_id: str | None, catalog_id: str) -> dict[str, Any] | None:
    if not printer_id:
        return None
    try:
        from kiln.printers.print_gate import check_material_temp

        return check_material_temp(printer_id, catalog_id)
    except Exception:  # noqa: BLE001 -- the gate soft-passes on anything it cannot read
        return None


def _unchecked(printer_id: str | None, catalog_id: str) -> str:
    """The print gate's sentence when it could not check *catalog_id* on
    *printer_id* for want of the material's printing temperatures, or ``""``."""
    if not printer_id:
        return ""
    try:
        from kiln.printers.print_gate import material_temp_unchecked

        return material_temp_unchecked(printer_id, catalog_id, then="slice again")
    except Exception:  # noqa: BLE001 -- a sentence never fails a slice
        return ""


def _missing_sentence(needs: MaterialNeeds, *, wont: str) -> str:
    """What a slice or a preview says when *needs* left a temperature unset
    because the material's printing temperatures are not in hand."""
    if not needs.missing or needs.miss is None:
        return ""
    from kiln.served_answer import free_account_note, sentence

    return sentence(
        needs.miss,
        feature="material record",
        on_the_line=f"Kiln's printing temperatures for {needs.label} come from Kiln's servers",
        cannot=f"get {needs.label}'s printing temperatures",
        wont=wont,
        then="try again" + free_account_note(needs.miss),
    )


def _unchecked_after(needs: MaterialNeeds, said_before: str) -> str:
    """The melt check's sentence, short when *said_before* already gave its cause."""
    if not needs.unchecked or not said_before:
        return needs.unchecked
    return (
        f"For the same reason, Kiln did not check that this printer's hotend can reach "
        f"{needs.label}'s printing temperature."
    )


def maker_types(filament_type: str | None, material_id: str) -> list[str]:
    """The filament types a slicer's own presets may be named for, for a
    slice told *filament_type* of the catalog material *material_id*: that
    type first, then each type the material's own name states, kept only
    when it is a type the slicers name their presets for."""
    import re

    from kiln.maker_slicer import prusa_generic_words
    from kiln.printers.bambu_3mf import BAMBU_FILAMENT_TYPES

    words = [str(filament_type or "").strip().upper()]
    try:
        from kiln.design_intelligence import get_public_material_profile

        profile = get_public_material_profile(material_id)
        name = str(getattr(profile, "display_name", "") or "").upper().replace("NYLON", "PA")
        words += re.findall(r"[A-Z0-9+]+(?:-[A-Z0-9+]+)*", name)
    except Exception:  # noqa: BLE001 -- the slice's own type stands alone
        logger.debug("material name not read for its preset types", exc_info=True)
    known = set(BAMBU_FILAMENT_TYPES) | set(prusa_generic_words())
    return [word for word in dict.fromkeys(words) if word in known]


def with_slicer_preset(
    needs: MaterialNeeds,
    *,
    slicer: Any,
    printer_id: str | None,
    printer_name: str | None,
    filament_type: str | None,
    stated: frozenset[str] = frozenset(),
) -> MaterialNeeds:
    """*needs* with each temperature it lacks for want of the material's
    printing temperatures filled from the slicer's own preset for the
    filament (:func:`kiln.maker_slicer.maker_temperatures`), held under the
    printer's ratings, and the sentence that says so in ``preset_note``.
    A concept the caller stated is theirs and needs no
    preset.  Raises :class:`TemperaturesNotInHand` when a temperature is
    neither stated nor given by the slicer's own preset: nothing is sliced at
    another material's temperatures."""
    wanted = [c for c in needs.missing if not any(k in stated for k in CONCEPT_KEYS[c])]
    if not wanted:
        return replace(needs, missing=())
    from kiln.maker_slicer import maker_temperatures, said_name

    preset = None
    for kind in maker_types(filament_type, needs.material_id):
        preset = maker_temperatures(kind, slicer=slicer, printer_name=printer_name)
        if preset is not None:
            break
    values = {
        "nozzle": (preset.nozzle, preset.nozzle_first) if preset else (None, None),
        "bed": (preset.bed, preset.bed_first) if preset else (None, None),
    }
    if preset is None or any(values[c][0] is None for c in wanted):
        raise TemperaturesNotInHand({
            "code": TEMPERATURES_NOT_IN_HAND,
            "reason": _no_preset_sentence(needs, said_name(slicer) if slicer is not None else "the slicer"),
        })
    limits = _limits(printer_id)
    why = f"{preset.said}'s own {preset.preset_said} preset"
    added: list[Need] = []
    for concept in wanted:
        value, first = values[concept]
        heater = "hotend" if concept == "nozzle" else "bed"
        keys = CONCEPT_KEYS[concept]
        held_value, held = _hold(int(round(value)), limits.get(heater), heater, needs.label)
        held_first, _ = _hold(int(round(first if first is not None else value)), limits.get(heater), heater, needs.label)
        added.append(Need(concept, ((keys[0], str(held_value)), (keys[1], str(held_first))), SOURCE_SLICER_PRESET, why, held))
    from kiln.served_answer import free_account_note, sentence

    said = sentence(
        needs.miss,
        feature="material record",
        on_the_line=f"Kiln's printing temperatures for {needs.label} come from Kiln's servers",
        cannot="get them",
        wont=f"used {why} instead",
        then="slice again for Kiln's settings" + free_account_note(needs.miss),
    ) if needs.miss is not None else ""
    order = {concept: i for i, concept in enumerate(CONCEPT_KEYS)}
    merged = sorted((*needs.needs, *added), key=lambda need: order[need.concept])
    return replace(needs, needs=tuple(merged), missing=(), preset_note=said)


def _no_preset_sentence(needs: MaterialNeeds, slicer_said: str) -> str:
    """The refusal when neither Kiln's temperatures nor the slicer's own preset is in hand."""
    from kiln.served_answer import free_account_note, sentence

    if needs.miss is None:
        return (
            f"{slicer_said} has no preset of its own for {needs.label} on this computer, so nothing was "
            f"sliced. Set the temperatures yourself with `temperature` and `bed_temperature`, then slice again."
        )
    return sentence(
        needs.miss,
        feature="material record",
        on_the_line=f"A slice of {needs.label} needs its printing temperatures",
        cannot=f"get {needs.label}'s printing temperatures",
        wont=(
            f"sliced nothing: {slicer_said} has no preset of its own for {needs.label} on this computer, "
            "and Kiln won't slice it at another material's temperatures"
        ),
        safe_remedy="set the temperatures yourself with `temperature` and `bed_temperature`",
        then="slice again" + free_account_note(needs.miss),
    )


# ---------------------------------------------------------------------------
# Writing them into a profile
# ---------------------------------------------------------------------------


def _within(settings: Mapping[str, str], needs: MaterialNeeds) -> bool:
    """True when the profile states both temperatures and they sit inside the
    material's ranges, each range that is in hand.

    A profile that states none (an overrides-only file, a bare slice) has
    no tuning to keep: the slicer's own defaults would answer, and those
    are a 0 °C bed.
    """
    nozzle = _number(settings.get("temperature"))
    bed = _number(settings.get("bed_temperature"))
    if nozzle is None or bed is None:
        return False
    lo_hi = ((nozzle, needs.nozzle_range), (bed, needs.bed_range))
    return all(span is None or span[0] <= v <= span[1] for v, span in lo_hi)


def profile_tuning_stands(settings: Mapping[str, str], needs: MaterialNeeds) -> bool:
    """Whether the printer profile's own temperatures stand for *needs*.

    They do when the material is the one Kiln's printer profiles are tuned
    for (:data:`PROFILE_MATERIAL`) and not a product, and the profile states
    both temperatures inside the material's ranges.  A range that is not in
    hand is not checked, and the slice says so
    (:func:`apply_material_needs`): a slice that names no material prints at
    the printer profile's own temperatures whether or not the material's
    record is in hand.
    """
    return needs.material_id == PROFILE_MATERIAL and not needs.product and _within(settings, needs)


def _unchecked_tuning_said(needs: MaterialNeeds) -> str:
    """What a slice says when the profile's own temperatures stood for the
    material while that material's ranges were not in hand, or ``""``."""
    said = _missing_sentence(
        needs,
        wont=f"kept the printer profile's own temperatures without checking them against {needs.label}'s range",
    )
    return " ".join(part for part in (said, _unchecked_after(needs, said)) if part)


def apply_material_needs(
    settings: dict[str, str],
    needs: MaterialNeeds,
    *,
    stated: frozenset[str] = frozenset(),
) -> MaterialReport:
    """Write *needs* into *settings*, in place, and say what was done.

    Concepts with a stated key are left alone and named as kept.  When the
    material is the one the profile was tuned for and the profile's own
    temperatures suit it, nothing is written.  A start block that is Kiln's
    own warm-up floor is written again at the new temperatures -- the floor
    quotes them literally, and left as it was it would heat the printer for
    the old material before the first layer asked for the new one.
    """
    from kiln.slicer_profiles import split_file_checks, start_floor, with_file_checks

    if not needs.needs and not needs.missing:
        return unknown_material_report(needs.label)
    native = profile_tuning_stands(settings, needs)
    if native:
        # The profile's tuning stands where it speaks; where it is silent the
        # material's figure is written.
        silent = tuple(n for n in needs.needs if not settings.get(CONCEPT_KEYS[n.concept][0]))
        own = (
            f"{needs.label}: the printer profile's own temperatures, cooling and speeds, "
            f"which are tuned for {needs.label}."
        )
        if not silent:
            said = _unchecked_tuning_said(needs)
            return MaterialReport(
                material=needs.label, outcome=PROFILE, note=" ".join(part for part in (own, said) if part), said=said,
            )
        needs = replace(needs, needs=silent)

    floor = start_floor(settings)
    file_checks, own_start = split_file_checks(settings.get("start_gcode"))
    floor_is_kilns = floor is not None and own_start == floor
    changed: list[tuple[str, str, str, str]] = []
    kept: list[tuple[str, str]] = []
    applied: list[Need] = []
    for need in needs.needs:
        mine = [k for k in CONCEPT_KEYS[need.concept] if k in stated]
        if mine:
            kept.extend((k, str(settings.get(k, ""))) for k in mine)
            continue
        applied.append(need)
        for key, value in need.values:
            before = str(settings.get(key, ""))
            after = _per_slot(settings, key, value)
            if before != after:
                settings[key] = after
                changed.append((key, before, after, need.source))
        if need.concept == "fan":
            _fan_floor_under_ceiling(settings, changed, need.source)

    if floor_is_kilns and any(k in CONCEPT_KEYS["nozzle"] + CONCEPT_KEYS["bed"] for k, *_ in changed):
        refloored = start_floor(settings)
        if refloored is not None:
            settings["start_gcode"] = with_file_checks(file_checks, refloored)

    note = _applied_sentence(needs, applied, kept) if needs.needs else ""
    if native:
        rest = note.removeprefix(f"Set for {needs.label}: ")
        note = f"{own[:-1]}; where it leaves the rest to the slicer, {rest}" if applied else own
        said = _unchecked_tuning_said(needs)
    else:
        unset = _missing_sentence(needs, wont="set no temperature for it in this profile")
        said = " ".join(
            part for part in (needs.preset_note, unset, _unchecked_after(needs, needs.preset_note or unset)) if part
        )
    return MaterialReport(
        material=needs.label,
        outcome=PROFILE if native else APPLIED,
        note=" ".join(part for part in (note, said) if part),
        changed=tuple(changed),
        kept=tuple(kept),
        said=said,
    )


def _per_slot(settings: Mapping[str, str], key: str, value: str) -> str:
    """*value* once per extruder slot, in the spelling the key already uses.

    A multi-extruder profile states its per-extruder keys as vectors
    (``220;220;220;220``); a scalar written over one would leave three slots
    to the slicer's own default.  A key the profile does not state yet takes
    one value per nozzle the profile declares.
    """
    existing = str(settings.get(key, ""))
    for sep in (";", ","):
        if sep in existing:
            return sep.join([value] * len(existing.split(sep)))
    slots = len([v for v in str(settings.get("nozzle_diameter", "")).replace(";", ",").split(",") if v.strip()])
    return ",".join([value] * slots) if slots > 1 and not existing else value


def _fan_floor_under_ceiling(settings: dict[str, str], changed: list, source: str) -> None:
    """Keep the fan's running speed at or under the material's ceiling."""
    ceiling = _number(settings.get("max_fan_speed"))
    floor = _number(settings.get("min_fan_speed"))
    if ceiling is not None and floor is not None and floor > ceiling:
        before = settings["min_fan_speed"]
        settings["min_fan_speed"] = _per_slot(settings, "min_fan_speed", f"{ceiling:g}")
        changed.append(("min_fan_speed", before, settings["min_fan_speed"], source))


def _accepted(span: tuple[int, int] | None, chosen: str | None) -> tuple[int, int] | None:
    """The temperatures a profile may hold without being called wrong.

    The material's range, widened to take in Kiln's own setting for it on
    this printer, so a profile that holds Kiln's own number is never flagged
    as wrong.
    """
    value = _number(chosen)
    if span is None or value is None:
        return span
    return min(span[0], int(value)), max(span[1], int(value))


def compare_material_needs(settings: Mapping[str, str], needs: MaterialNeeds) -> MaterialReport:
    """Compare a caller's own profile with what the material needs; edit nothing."""
    chosen = needs.values()
    differs: list[tuple[str, str, str]] = []
    for setting, key, span in (
        ("nozzle", "temperature", _accepted(needs.nozzle_range, chosen.get("temperature"))),
        ("bed", "bed_temperature", _accepted(needs.bed_range, chosen.get("bed_temperature"))),
    ):
        value = _number(settings.get(key))
        if value is not None and span and not span[0] <= value <= span[1]:
            differs.append((setting, f"{value:g} °C", f"{span[0]}-{span[1]} °C"))
    if needs.flow_ceiling:
        limits = [v for k in CONCEPT_KEYS["flow"] if (v := _number(settings.get(k))) and v > 0]
        ceiling = min(limits) if limits else None
        if ceiling is None or ceiling > needs.flow_ceiling * 1.001:
            stated = f"{ceiling:g} mm³/s" if ceiling else "no limit"
            differs.append(("melt rate", stated, f"at most {needs.flow_ceiling:g} mm³/s"))
    if differs:
        listed = "; ".join(f"{s} {p} (it needs {m})" for s, p, m in differs)
        note = f"Your profile was used as written. For {needs.label} it differs: {listed}."
    elif needs.missing:
        note = "Your profile was used as written."
    else:
        note = f"Your profile was used as written; its temperatures and melt rate suit {needs.label}."
    unset = _missing_sentence(needs, wont="did not compare your profile's temperatures with them")
    said = " ".join(part for part in (unset, _unchecked_after(needs, unset)) if part)
    return MaterialReport(
        material=needs.label, outcome=YOURS, note=" ".join(part for part in (note, said) if part),
        differs=tuple(differs), said=said,
    )


def unknown_material_report(word: str) -> MaterialReport:
    return MaterialReport(
        material=word,
        outcome=UNKNOWN,
        note=f"Kiln has no printing settings for {word}, so the printer profile's own were used.",
    )


def preview_material_values(
    printer_id: str | None,
    material: str | None,
    *,
    overrides: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The temperatures a slice for *material* on *printer_id* will carry.

    For a door that must hand a temperature to something BEFORE the slice
    runs -- a printer's own start macro takes its heat-up temperatures as
    arguments -- so what it hands is what the slice prints at: the bundled
    profile under the caller's *overrides*, with the material written in by
    the very function the slice uses.  Empty when there is nothing to
    preview (no printer profile, no material Kiln knows, one it refuses, or
    one whose printing temperatures are not in hand and that the profile's
    own temperatures do not stand for).
    """
    if not printer_id or not material:
        return {}
    from kiln.slicer_profiles import get_slicer_profile

    try:
        settings = dict(get_slicer_profile(printer_id).settings)
    except KeyError:
        return {}
    settings.update(overrides or {})
    needs = material_needs(material, printer_id=printer_id)
    if needs is None or needs.refusal is not None:
        return {}
    if needs.missing and not profile_tuning_stands(settings, needs):
        return {}
    apply_material_needs(settings, needs, stated=frozenset(overrides or ()))
    return {k: settings[k] for k in CONCEPT_KEYS["nozzle"] + CONCEPT_KEYS["bed"] if k in settings}


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

_PHRASES: dict[str, str] = {
    "nozzle": "nozzle {temperature} °C",
    "bed": "bed {bed_temperature} °C",
    "flow": "at most {filament_max_volumetric_speed} mm³/s of plastic, which every feature slows to",
    "fan": "part fan at most {max_fan_speed}%",
}


def _applied_sentence(needs: MaterialNeeds, applied: list[Need], kept: list[tuple[str, str]]) -> str:
    """One sentence: each setting once, each reason once.

    ``Set for TPU: nozzle N °C, bed B °C and part fan at most F% (Kiln's
    settings for TPU on the Bambu Lab A1); at most M mm³/s of plastic,
    which every feature slows to (TPU's melt rate).``
    """
    by_reason: dict[str, list[str]] = {}
    for need in applied:
        by_reason.setdefault(need.why, []).append(_PHRASES[need.concept].format(**dict(need.values)))
    groups = [
        f"{', '.join(phrases[:-1])} and {phrases[-1]}" if len(phrases) > 1 else phrases[0]
        for phrases in by_reason.values()
    ]
    clauses = [f"{group} ({why})" for group, why in zip(groups, by_reason, strict=True)]
    sentence = f"Set for {needs.label}: " + "; ".join(clauses) + "." if clauses else (
        f"{needs.label}: every setting it needs was stated."
    )
    if kept:
        sentence += " Kept as stated: " + ", ".join(f"{k} {v}" for k, v in kept) + "."
    after = [n.held for n in applied if n.held] + [n.missing for n in applied if n.missing]
    if after:
        sentence += " " + " ".join(after)
    return sentence
