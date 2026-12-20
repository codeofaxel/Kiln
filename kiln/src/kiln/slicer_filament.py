"""The filament identity every slice carries: density, diameter, and where they came from.

A slicer weighs a print by multiplying the volume it extruded by the
filament's density, and density lives on a FILAMENT profile.  Kiln's
bundled profiles describe a printer -- bed, speeds, temperatures -- and
name no filament, so a slicer handed no density writes no weight; Kiln
supplies one with every slice and the slicer writes the true figure itself.
The after-the-fact weight from the length
(:func:`kiln.printers.bambu_3mf.filament_usage_from_gcode`) stays as the
safety net.

One resolver, one ladder, applied at the chokepoint every slicing door
funnels through (:func:`kiln.slicer.slice_file`), so no door has to know:

1. the material the CALLER DECLARED for this slice;
2. the spool the PRINTER REPORTS loaded (its AMS), when the door has one;
3. the profile's own filament -- a stated ``filament_density`` as stated,
   else a stated ``filament_type`` looked up;
4. PLA, Kiln's default, named as such.

The first of these that is present is the one used.

The density always comes from the one materials table Kiln already has,
:data:`kiln.cost_estimator.BUILTIN_MATERIALS`, through :func:`material_density`
-- the same lookup the after-the-fact fill uses, so the two can never
disagree about what a spool weighs.

How each slicer takes it: PrusaSlicer reads ``filament_density``,
``filament_diameter`` and ``filament_type`` from the loaded INI; for
OrcaSlicer, :mod:`kiln.slicer_orca` writes the same three keys into the
filament preset it loads.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, replace
from typing import Any

# The last rung is the table's own default, PLA: its figure is the table's,
# never restated here.
from kiln.cost_estimator import DEFAULT_MATERIAL
from kiln.material_used import GENERAL, MAKER
from kiln.slicer_material import (
    MaterialRefused,
    MaterialReport,
    apply_material_needs,
    compare_material_needs,
    material_needs,
    unknown_material_report,
)

logger = logging.getLogger(__name__)

#: Where a slice's density came from, in ladder order.
SOURCE_DECLARED = "declared"
SOURCE_LOADED = "loaded"
#: The kept version the sliced file is was saved in that filament
#: (:func:`kiln.recorded_version.of_file`).
SOURCE_RECORD = "version_record"
SOURCE_PROFILE = "profile"
SOURCE_DEFAULT = "default"

#: The INI keys the identity is written to.  PrusaSlicer's spelling; the
#: Orca serializer maps them to its preset keys.
DENSITY_KEY = "filament_density"
DIAMETER_KEY = "filament_diameter"
TYPE_KEY = "filament_type"

#: What a caller's word may look like once it is a ``filament_type`` line in
#: a slicer profile.  The word is written verbatim when the table has no row
#: for it, and an INI value ends at the line -- so nothing that could start
#: a new key survives, and the slicers' own type strings (``PLA-CF``,
#: ``PLA+``, ``PETG HF``, ``Nylon 6``) all do.
_TYPE_ALLOWED_RE = re.compile(r"[^A-Za-z0-9+._ /-]+")
_TYPE_MAX_LEN = 32
_TYPE_FALLBACK = "unspecified"

#: Who decided the loaded spool's type -- :class:`kiln.materials.LoadedMaterial`'s
#: ``determined_by`` vocabulary.  "The printer reports PETG" and "Kiln was told
#: PETG" are different facts, and the note a slice carries must say which; a
#: reader that cannot tell them apart ends up stating the weaker as the
#: stronger.  A door that read the machine's own unit passes ``observed``;
#: one that read Kiln's record of what a person loaded passes what the record
#: says (``user_reported`` unless a machine wrote the row).
LOADED_OBSERVED = "observed"
LOADED_USER_REPORTED = "user_reported"
LOADED_INFERRED = "inferred"
_LOADED_NOTES: dict[str, str] = {
    LOADED_OBSERVED: "the spool the printer reports loaded",
    LOADED_USER_REPORTED: "the spool Kiln has recorded as loaded (as you told it)",
    LOADED_INFERRED: "the spool Kiln inferred is loaded",
}
_LOADED_NOTE_FALLBACK = "the spool recorded as loaded"


@dataclass(frozen=True)
class SliceFilament:
    """What the slicer is told about the filament, and why.

    ``material`` is the table's row the density came from (``"PETG"``,
    ``"CF-PLA"``), or the caller's own word when the table has no row for
    it and PLA's density stood in.  ``filament_type`` is the spelling the
    slicer is handed and echoes into the file, the word as the caller or
    the printer's unit said it (``"PLA-CF"``).  ``source`` is one of the ``SOURCE_*
    constants; ``note`` is the plain-English sentence a tool response
    carries.
    """

    material: str
    density_g_per_cm3: float
    diameter_mm: float
    source: str
    note: str
    filament_type: str = ""
    #: For the ``loaded`` rung only: who decided the spool's type (``observed``
    #: by the machine, ``user_reported`` to Kiln, ``inferred``).  ``None`` on
    #: every other rung.
    determined_by: str | None = None
    #: What the slice was set to for this material -- temperatures, melt
    #: rate, cooling -- and why (:mod:`kiln.slicer_material`).  ``None`` only
    #: where no profile was read.
    settings: MaterialReport | None = None
    #: The figure the slicer weighs the print by, in :mod:`kiln.material_used`'s
    #: words: ``maker`` or ``general`` when Kiln hands it, ``""`` when Kiln
    #: hands none and the profile's own stands.
    figure: str = GENERAL
    #: The filament as the caller or the printer named it (``"WOOD PLA"``),
    #: where ``material`` is the row it was weighed by (``"PLA"``) and
    #: ``filament_type`` the type the slicer is handed.  ``""`` where no word
    #: was matched to the table.
    as_named: str = ""

    def __post_init__(self) -> None:
        if not self.filament_type:
            object.__setattr__(self, "filament_type", safe_filament_type(self.material))

    def to_dict(self) -> dict[str, Any]:
        d = {
            "material": self.material,
            "filament_type": self.filament_type,
            "density_g_per_cm3": self.density_g_per_cm3,
            "diameter_mm": self.diameter_mm,
            "source": self.source,
            "note": self.note,
        }
        if self.determined_by is not None:
            d["determined_by"] = self.determined_by
        if self.settings is not None:
            d["settings"] = self.settings.to_dict()
        return d


# ---------------------------------------------------------------------------
# The one lookup
# ---------------------------------------------------------------------------


def material_density(name: str | None) -> tuple[str, float] | None:
    """The table row a material name lands on: ``(row, g/cm³)``, or ``None``.

    The one lookup every estimate uses, :func:`kiln.cost_estimator.resolve_material`,
    so a slice and a cost estimate can never disagree about what a spool
    weighs.  ``None`` means the table has no row and no family for it; the
    caller decides what that means.
    """
    try:
        from kiln.cost_estimator import resolve_material
    except ImportError:  # pragma: no cover -- the cost table always ships
        return None
    row = resolve_material(name)
    return (row.name, row.density_g_per_cm3) if row is not None else None


def safe_filament_type(name: Any) -> str:
    """*name* as a ``filament_type`` value: one line, printable, bounded."""
    text = _TYPE_ALLOWED_RE.sub(" ", str(name or ""))
    text = " ".join(text.split())[:_TYPE_MAX_LEN].strip()
    return text or _TYPE_FALLBACK


#: A filament type as slicers and printers write it: letters and digits, a
#: plus, words joined by hyphens ("PLA", "PLA-CF", "PETG-HF", "PA6-CF").
_SHORT_TYPE_RE = re.compile(r"[A-Z0-9+]+(?:-[A-Z0-9+]+)*")


def slicer_type_name(word: Any) -> str:
    """*word* as the short filament type a sliced file states and a printer
    reads ("PLA", "PLA-CF", "PETG"): a word already in that form is kept, in
    capitals; a long name ("Carbon Fiber PLA", "PLA Polylactic Acid",
    "cf_pla") becomes the type it names
    (:func:`kiln.printers.bambu_3mf.bambu_filament_type`); a name that names
    no type Kiln knows is ``""``, never a guess."""
    text = " ".join(str(word or "").split()).upper()
    if _SHORT_TYPE_RE.fullmatch(text):
        return text
    from kiln.printers.bambu_3mf import BAMBU_FILAMENT_TYPES, bambu_filament_type

    typed = bambu_filament_type(text)
    named = re.findall(r"[A-Z0-9]+", text.replace("NYLON", "PA"))
    if typed.split("-")[0] in named or material_density(text) is not None:
        return typed
    # A type named among other words ("Polycarbonate (PC)"); otherwise the
    # name is not read, and that is said rather than guessed.
    return next((token for token in named if token in BAMBU_FILAMENT_TYPES), "")


def _vector_count(settings: dict[str, str]) -> int:
    """How many extruders the profile declares: its ``nozzle_diameter`` entries."""
    return max(1, len([v for v in str(settings.get("nozzle_diameter", "")).split(",") if v.strip()]))


def _first_number(value: Any) -> float | None:
    """The first positive number in a scalar or a ``,``/``;`` vector."""
    for raw in re.split(r"[,;]", str(value or "")):
        raw = raw.strip()
        if not raw:
            continue
        try:
            number = float(raw)
        except ValueError:
            return None
        return number if number > 0 else None
    return None


# ---------------------------------------------------------------------------
# The ladder
# ---------------------------------------------------------------------------


#: The profile keys that name a filament's maker or product.
_BRAND_KEYS = ("filament_vendor", "filament_settings_id")


def _makers_figure(word: str, family: str, brand: str) -> float | None:
    """The density of a known maker's filament named by *word* (and the
    profile's *brand* words) from Kiln's servers, or ``None``.  Asked only
    when the words name more than the bare *family*."""
    named = re.findall(r"[A-Za-z0-9]+", f"{brand} {word}")
    if len(named) <= len(re.findall(r"[A-Za-z0-9]+", family)):
        return None
    try:
        from kiln._pro_file_weight_bridge import maker_density

        return maker_density(word, brand)
    except Exception:  # noqa: BLE001 -- the general figure stands
        return None


def resolve_slice_filament(
    material: str | None = None,
    *,
    loaded_type: str | None = None,
    loaded_determined_by: str = LOADED_OBSERVED,
    settings: dict[str, str] | None = None,
    recorded: str | None = None,
) -> SliceFilament:
    """Decide the filament a slice is told about.  Never raises.

    Args:
        material: What the caller declared for this slice, in any spelling.
        loaded_type: The spool loaded on the target printer, when the door
            knows it (see :func:`loaded_filament_type`).
        loaded_determined_by: Who decided *loaded_type* -- ``observed`` when
            the door read the machine's own unit, ``user_reported`` when it
            read Kiln's record of what a person loaded.  Chooses the words
            the ``loaded`` rung's note uses; it never changes the density.
        settings: The profile's own settings, PrusaSlicer-keyed, as
            :func:`kiln.slicer_orca.ini_to_settings` reads them.  The third
            rung: a stated positive ``filament_density`` is taken as stated,
            else a stated ``filament_type`` is looked up.  A stated
            ``filament_diameter`` is kept whatever the density source.
        recorded: The filament the kept version being sliced was saved in
            (:func:`kiln.recorded_version.of_file`): the rung after the
            printer's spool and before the profile's own, so a saved part is
            never sliced in a profile's default while its record names one.
    """
    settings = settings or {}
    from kiln.cost_estimator import BUILTIN_MATERIALS

    table_diameter = BUILTIN_MATERIALS[DEFAULT_MATERIAL].filament_diameter_mm
    diameter = _first_number(settings.get(DIAMETER_KEY)) or table_diameter
    profile_type = str(settings.get(TYPE_KEY) or "").split(";")[0].split(",")[0].strip()
    brand = " ".join(
        str(settings.get(key) or "").split(";")[0].strip().strip('"') for key in _BRAND_KEYS
    ).strip()
    material = str(material).strip() if material is not None else ""
    loaded_type = str(loaded_type).strip() if loaded_type is not None else ""
    recorded = str(recorded).strip() if recorded is not None else ""
    determined_by = str(loaded_determined_by or "").strip().lower()
    loaded_note = _LOADED_NOTES.get(determined_by, _LOADED_NOTE_FALLBACK)

    def _from_table(candidate: str, source: str, why: str) -> SliceFilament | None:
        """The rung's answer when the table has a row for *candidate*."""
        row = material_density(candidate)
        if row is None:
            if candidate:
                logger.debug("No density row for %r (%s); trying the next rung", candidate, source)
            return None
        name, density = row
        # The spelling as given, uppercased as every unit reports it -- unless
        # the word needed cleaning, when the table's row is the safer label.
        clean = safe_filament_type(candidate)
        as_given = clean.upper() if clean == candidate else name
        spelled = f" ({as_given})" if name.upper() != as_given.upper() else ""
        makers = _makers_figure(candidate, name, brand if source == SOURCE_PROFILE else "")
        figure = f"{makers:g} g/cm³ (its maker's own figure, to the nearest 0.02)" if makers else f"{density:g} g/cm³"
        return SliceFilament(
            material=name,
            density_g_per_cm3=makers or density,
            diameter_mm=diameter,
            source=source,
            note=f"{name}{spelled} at {figure} — {why}",
            filament_type=slicer_type_name(as_given) or as_given,
            determined_by=(determined_by or None) if source == SOURCE_LOADED else None,
            figure=MAKER if makers else GENERAL,
            as_named=as_given,
        )

    # Rungs one and two: the caller, then the printer; then what the kept
    # version being sliced was saved in.
    answer = (
        _from_table(material, SOURCE_DECLARED, "the material declared for this slice")
        or _from_table(loaded_type, SOURCE_LOADED, loaded_note)
        or _from_table(recorded, SOURCE_RECORD, "no filament was named, and this version was saved in it")
    )
    if answer is not None:
        return answer

    # A word the caller or the printer used that the table has no row for,
    # named in every later rung's note so it never vanishes silently.
    unmatched = next((c for c in (material, loaded_type) if c), "")
    unmatched_note = (
        f"; {safe_filament_type(unmatched)} is not in Kiln's material table" if unmatched else ""
    )

    # Rung three, the profile's own filament: a stated density as stated,
    # else its type looked up.
    stated = _first_number(settings.get(DENSITY_KEY))
    if stated is not None:
        return SliceFilament(
            material=safe_filament_type(profile_type) if profile_type else _TYPE_FALLBACK,
            density_g_per_cm3=stated,
            diameter_mm=diameter,
            source=SOURCE_PROFILE,
            note=f"the profile states its own filament density ({stated:g} g/cm³){unmatched_note}",
            figure="",
        )
    answer = _from_table(profile_type, SOURCE_PROFILE, "the profile's own filament type")
    if answer is not None:
        return replace(answer, note=answer.note + unmatched_note) if unmatched_note else answer

    # Rung four: PLA, named as the default -- or as the stand-in for a word
    # the table does not know, which stays the material's name so a reader
    # sees what was asked for.
    default = BUILTIN_MATERIALS[DEFAULT_MATERIAL]
    unknown = unmatched or profile_type
    if unknown:
        material_name = safe_filament_type(unknown)
        note = (
            f"{material_name} is not in Kiln's material table; "
            f"{default.name}'s density ({default.density_g_per_cm3:g} g/cm³) stood in"
        )
    else:
        note = (
            f"{default.name} at {default.density_g_per_cm3:g} g/cm³, Kiln's default — "
            f"nothing declared, no loaded spool could be named, and the profile names no filament"
        )
        material_name = default.name
    return SliceFilament(
        material=material_name,
        density_g_per_cm3=default.density_g_per_cm3,
        diameter_mm=diameter,
        source=SOURCE_DEFAULT,
        note=note,
    )


# ---------------------------------------------------------------------------
# What the printer reports loaded
# ---------------------------------------------------------------------------


def loaded_slot_colors(adapter: Any) -> list[str | None] | None:
    """The color loaded in each of *adapter*'s filament slots, in slot
    order (unit by unit), ``None`` for a slot whose color the unit does not
    report; for a printer with no unit, the one loaded spool's color when it
    reports one.  ``None`` when nothing could be read.  Never raises."""
    try:
        from kiln.multi_material import multi_material_status

        status = multi_material_status(adapter)
        if status.detected and status.slots:
            ordered = sorted(status.slots, key=lambda tray: (tray.unit, tray.slot))
            colors = [tray.hex6 if tray.hex6 else None for tray in ordered]
            return [("#" + c.lstrip("#").upper()[:6]) if c else None for c in colors] if any(colors) else None
        single = getattr(adapter, "active_filament_color", None)
        color = single() if callable(single) else None
        return ["#" + str(color).lstrip("#").upper()[:6]] if color else None
    except Exception:  # noqa: BLE001 -- a slice never fails on a status query
        logger.debug("loaded colors not read", exc_info=True)
        return None


def loaded_filament_type(adapter: Any) -> str | None:
    """The material of the spool *adapter*'s multi-material unit is feeding, or ``None``.

    One question, every make: :func:`kiln.multi_material.multi_material_status`
    reads a Bambu AMS, a Klipper Happy Hare or AFC, or a Creality CFS into
    the one record, and this decides from the record alone.  The slot the
    unit reports FEEDING answers when the record names one.  The external
    spool is ``None``: the unit can say nothing about it.  When the record
    names no feeding slot, the loaded slots answer only when they all name
    the same material.  A slot loaded with an unread material
    (an uncurated MMU gate, a CFS bay without RFID) is ``None`` too: the
    ladder falls through and says so rather than crediting the printer
    with a fact it never reported.  Never raises -- a slice must never
    fail on a status query.
    """
    try:
        from kiln.ams_routing import UNREAD_MATERIAL
        from kiln.multi_material import multi_material_status

        status = multi_material_status(adapter)
        if not status.detected or not status.slots or status.external_spool:
            return None
        if status.feeding is not None:
            unit, slot = status.feeding
            for tray in status.slots:
                if (tray.unit, tray.slot) == (unit, slot):
                    return None if tray.material == UNREAD_MATERIAL else tray.material
            return None
        materials = {tray.material for tray in status.slots}
        if len(materials) != 1 or UNREAD_MATERIAL in materials:
            return None
        return status.slots[0].material
    except Exception:  # noqa: BLE001 -- a spool query must never fail a slice
        logger.debug("Loaded-spool read failed; the slice resolves without it", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# The invariant slice_file applies
# ---------------------------------------------------------------------------


def ensure_profile_filament(
    profile: str | None,
    *,
    material: str | None = None,
    loaded_type: str | None = None,
    loaded_determined_by: str = LOADED_OBSERVED,
    slicer: Any = None,
    recorded: str | None = None,
) -> tuple[str | None, SliceFilament]:
    """Return a profile path that CARRIES the filament identity, and the identity.

    The profile is read back, the ladder is run against it, and unless it
    already states a density the three keys are written through
    :func:`kiln.slicer_profiles.profile_with_overrides` -- the same door
    every other Kiln-written ``.ini`` passes through, so the derived file
    keeps every invariant those have.  ``None`` in becomes an overrides-only
    profile: PrusaSlicer's own default density is 0, so even the bare
    ``slice_file("model.stl")`` form needs one.

    A path that names no file is returned as given: the slicer runners
    raise the "Profile file not found" error where they always did, and a
    derived profile here would have hidden it.

    *slicer* is the installed slicer the slice is made with: when the
    material's printing temperatures are not in hand, Kiln's own profile
    takes them from that slicer's own preset for the filament
    (:func:`kiln.slicer_material.with_slicer_preset`).
    """
    import os

    if profile and not os.path.isfile(profile):
        return profile, resolve_slice_filament(
            material, loaded_type=loaded_type, loaded_determined_by=loaded_determined_by, recorded=recorded,
        )

    settings: dict[str, str] = {}
    if profile:
        from kiln.slicer_orca import ini_to_settings

        try:
            settings = ini_to_settings(profile)
        except (OSError, UnicodeDecodeError):
            # A profile Kiln cannot read is handed to the slicer exactly as
            # it was before this existed -- and the answer says the slicer
            # was not given the density, rather than claiming it was.
            logger.debug("Profile %s could not be read; handed on untouched", profile, exc_info=True)
            filament = resolve_slice_filament(
                material, loaded_type=loaded_type, loaded_determined_by=loaded_determined_by, recorded=recorded,
            )
            return profile, replace(
                filament,
                note=filament.note + " — but the profile could not be read, so the slicer "
                "was handed it as-is and not given this density",
                figure="",
            )

    filament = resolve_slice_filament(
        material,
        loaded_type=loaded_type,
        loaded_determined_by=loaded_determined_by,
        settings=settings,
        recorded=recorded,
    )
    material_overrides, report = _material_settings(
        filament, settings, profile, material=material, loaded_type=loaded_type, slicer=slicer,
    )
    filament = replace(filament, settings=report)
    overrides = {**_identity_overrides(filament, settings), **material_overrides}
    if not overrides:
        return profile, filament

    from pathlib import Path

    from kiln.slicer_profiles import profile_with_overrides

    # Named for the printer profile it derives from, so the slice is still
    # counted against that printer and Orca's presets still carry its name.
    # Not the caller's keys: the next slice that names another material
    # must be free to set its own.
    prefix = f"{Path(profile).stem}_" if profile else None
    return profile_with_overrides(profile, overrides, prefix=prefix, stated=False), filament


def _identity_overrides(filament: SliceFilament, settings: dict[str, str]) -> dict[str, str]:
    """The density, type and diameter keys the profile still needs."""
    # One value per extruder, in each key's own vector spelling (PrusaSlicer
    # reads floats ``,``-joined and strings ``;``-joined), so a multi-slot
    # profile weighs and names every slot rather than the first.
    slots = _vector_count(settings)
    density_value = ",".join([f"{filament.density_g_per_cm3:g}"] * slots)
    type_value = ";".join([filament.filament_type] * slots)

    # Already carrying exactly this identity (its own earlier output, or a
    # profile whose stated density answered): nothing to write.
    if settings.get(DENSITY_KEY) == density_value and settings.get(TYPE_KEY) == type_value:
        return {}
    if filament.source == SOURCE_PROFILE and _first_number(settings.get(DENSITY_KEY)) is not None:
        return {}

    overrides = {DENSITY_KEY: density_value, TYPE_KEY: type_value}
    # A stated diameter is kept as stated -- a multi-extruder profile
    # carries a vector here, and a scalar would shorten it.
    if _first_number(settings.get(DIAMETER_KEY)) is None:
        overrides[DIAMETER_KEY] = ",".join([f"{filament.diameter_mm:g}"] * slots)
    return overrides


def _material_settings(
    filament: SliceFilament,
    settings: dict[str, str],
    profile: str | None,
    *,
    material: str | None,
    loaded_type: str | None,
    slicer: Any = None,
) -> tuple[dict[str, str], MaterialReport]:
    """The keys the material sets on this profile, and the report of it.

    The material is the one the ladder answered with: the caller's word, the
    printer's spool, or -- with neither -- the material the printer profiles
    are tuned for, which is the one a default slice says it is.  Kiln's own
    profiles are written to (leaving every key a caller stated); a profile
    that is the caller's own file is only compared.  Raises
    :class:`kiln.slicer_material.MaterialRefused` when the printer cannot
    melt the material at all, and when its printing temperatures are not in
    hand, the printer profile's own do not stand for it
    (:func:`kiln.slicer_material.profile_tuning_stands`), and *slicer* keeps
    no preset of its own for it.
    """
    from kiln.slicer_material import PROFILE, PROFILE_MATERIAL, profile_tuning_stands, with_slicer_preset
    from kiln.slicer_profiles import ProfileOrigin, profile_origin

    if filament.source == SOURCE_PROFILE:
        return {}, MaterialReport(
            material=filament.material,
            outcome=PROFILE,
            note=f"{filament.material}: the profile names its own filament, and its settings were used as written.",
        )
    if filament.source == SOURCE_DECLARED:
        word = material
    elif filament.source == SOURCE_LOADED:
        word = loaded_type
    elif filament.source == SOURCE_RECORD:
        word = filament.as_named or filament.material
    else:
        word = material or loaded_type or PROFILE_MATERIAL
    # No profile at all is an overrides-only file Kiln writes: Kiln's, with
    # no printer behind it and nothing stated.
    origin = profile_origin(profile) if profile else ProfileOrigin(kiln=True)
    # The word as the caller or the printer said it ("PA-CF", not the
    # weight table's "NYLON"), unless the ladder stood PLA in for a word it
    # had no row for: then the material's own name says what was asked.
    label = filament.filament_type if filament.source != SOURCE_DEFAULT else None
    nozzle = str(settings.get("nozzle_diameter") or "").replace(";", ",").split(",")[0]
    needs = material_needs(
        word, printer_id=origin.printer_id, label=label, nozzle_mm=float(nozzle) if nozzle else None,
    )
    if needs is None:
        return {}, unknown_material_report(filament.material)
    if needs.refusal is not None:
        raise MaterialRefused(needs.refusal)
    if not origin.kiln:
        return {}, compare_material_needs(settings, needs)
    if needs.missing and not profile_tuning_stands(settings, needs):
        from kiln.slicer_profiles import roster_display_name

        printer_id = origin.standing_in_for or origin.printer_id
        needs = with_slicer_preset(
            needs,
            slicer=slicer,
            printer_id=origin.printer_id,
            printer_name=roster_display_name(printer_id) if printer_id else None,
            filament_type=filament.filament_type,
            stated=origin.stated,
        )
    work = dict(settings)
    report = apply_material_needs(work, needs, stated=origin.stated)
    return {k: v for k, v in work.items() if settings.get(k) != v}, report
