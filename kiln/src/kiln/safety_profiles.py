"""Curated and locally-overridden safety profiles for G-code validation.

Ships a curated JSON database of per-printer safety limits (temperatures,
feedrates, volumetric flow, build volume) so that the G-code validator
can enforce tighter — or more permissive — constraints when the target
printer is known.

A curated profile describes a printer AS SHIPPED.  Machines get modified,
so a profile may also carry ``variants``: named, sourced, curated
alternatives for a documented hardware change, such as an Ender 3 whose
PTFE-lined hotend has been replaced with an all-metal one.  A variant is
still Kiln's number — the operator SELECTS which machine they have, they
do not type a ceiling.  See ``_resolve_variant``.

Local overrides live in ``~/.kiln/local_printer_overrides.json`` (read
under the older name ``community_profiles.json`` too, so existing installs
keep working).  Despite that older name nothing here is shared, uploaded,
or federated: it is one person's machine, on one person's disk.  An
override may only TIGHTEN a curated limit — see ``_clamp_to_curated`` —
and the file also records which curated variant the operator has selected.

Every resolved profile also says where its numbers came from, so a limit
Kiln verified and a limit the machine's owner typed are never
indistinguishable once loaded.  ``owner_supplied`` names the fields whose
values are the owner's, ``curated_base`` says whether a Kiln-verified
profile stands underneath, and ``limits_provenance_note`` renders the
one-line human answer every surface can quote.

Usage::

    from kiln.safety_profiles import get_profile, list_profiles

    profile = get_profile("ender3")
    print(profile.max_hotend_temp)   # 260.0  — as shipped
    print(profile.notes)             # "PTFE-lined hotend ..."

    hot = get_profile("ender3", variant="all_metal_e3d_v6")
    print(hot.max_hotend_temp)       # the curated variant ceiling

    all_ids = list_profiles()        # ["default", "ender3", ...]
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from dataclasses import replace as _dc_replace
from pathlib import Path
from typing import Any

from kiln.catalog_keys import printer_key_candidates

logger = logging.getLogger(__name__)

_DATA_FILE = Path(__file__).resolve().parent / "data" / "safety_profiles.json"
_LOCAL_DIR = Path.home() / ".kiln"

#: One person's machine, on one person's disk.  Never uploaded, never pooled.
_LOCAL_OVERRIDE_FILE = _LOCAL_DIR / "local_printer_overrides.json"

#: The file's former name.  Still READ so existing installs lose nothing;
#: never written.
_LEGACY_OVERRIDE_FILE = _LOCAL_DIR / "community_profiles.json"

#: Reserved key inside the local file holding ``{profile_id: variant_id}``.
#: Underscore-prefixed so :func:`_parse_profiles` skips it as data.
_VARIANT_SELECTION_KEY = "_variant_selections"

# Validation constants
_MAX_TEMP_CEILING = 500.0
_MAX_FEEDRATE_CEILING = 50000.0  # mm/min — matches units used in all bundled profiles
_REQUIRED_FIELDS = ("max_hotend_temp", "max_bed_temp", "max_feedrate", "build_volume")

#: Limit-bearing fields an override's owner can state — the fields the
#: provenance stamp is drawn from.  Presentation fields (display_name,
#: notes) are not limits and are never labelled.
_OWNER_STATEABLE_FIELDS = (
    "max_hotend_temp",
    "max_bed_temp",
    "max_chamber_temp",
    "max_feedrate",
    "min_safe_z",
    "max_volumetric_flow",
    "build_volume",
)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SafetyProfile:
    """Validated safety limits for a specific printer model.

    Attributes:
        id: Short identifier key (e.g. ``"ender3"``, ``"bambu_x1c"``).
        display_name: Human-readable name.
        max_hotend_temp: Absolute max hotend temperature (°C).
        max_bed_temp: Absolute max bed temperature (°C).
        max_chamber_temp: Max chamber temperature (°C), or ``None``.
        max_feedrate: Max recommended feedrate (mm/min).
        min_safe_z: Minimum safe Z value (mm).  Usually 0.
        max_volumetric_flow: Max volumetric flow (mm³/s), or ``None``.
        build_volume: ``[X, Y, Z]`` build dimensions in mm, or ``None``.
        notes: Free-text notes about the printer's safety characteristics.
        variant: Curated hardware variant in force, or ``None`` for as-shipped.
        available_variants: Variant IDs this profile offers.
        owner_supplied: Limit fields whose values came from the machine's
            owner, not from Kiln's curated data.
        curated_base: ``False`` when Kiln has no curated profile under
            these limits at all.
    """

    id: str
    display_name: str
    max_hotend_temp: float
    max_bed_temp: float
    max_chamber_temp: float | None
    max_feedrate: float
    min_safe_z: float
    max_volumetric_flow: float | None
    build_volume: list[int] | None
    notes: str
    #: The curated hardware variant in force, or ``None`` for the machine as
    #: shipped.  A variant is SELECTED by the operator and RESOLVED from
    #: curated data; it is never a number anybody typed.
    variant: str | None = None
    #: Variant IDs this profile offers, for "what can I select" callers.
    #: Empty for a machine Kiln has curated no modified configuration for.
    available_variants: tuple[str, ...] = ()
    #: Limit fields whose value in THIS object came from the machine's
    #: owner rather than from Kiln's curated data.  The invariant, true at
    #: every point in a profile's life: a field is listed exactly while
    #: this object's value for it is the owner's.  Stamped where an
    #: override is created (``_owner_stated_fields``, called by both
    #: doors); ``_clamp_to_curated`` removes any field whose value it
    #: replaced with the curated number.  Empty for curated profiles —
    #: every number is Kiln's.
    owner_supplied: tuple[str, ...] = ()
    #: ``False`` when this profile was resolved for a printer Kiln has no
    #: curated profile for: every limit here is somebody's typed number,
    #: bounded only by the absolute validation range, and output must not
    #: present it with a verified profile's authority.  Set by
    #: ``_clamp_to_curated`` on resolved override profiles; ``True`` is
    #: trivially correct for curated ones.  The two fields are separate
    #: because an owner who tightens EVERY field on a curated machine is
    #: still standing on Kiln-verified ceilings — reporting that machine
    #: as "never verified" would be false.
    curated_base: bool = True
    #: Where an override's bed came from, ``(kind, where)``: one of
    #: :data:`BED_SOURCE_KINDS` and the page, file or configuration line it
    #: was read from.  ``None`` on a curated profile, and on an override
    #: saved before beds carried a source (:func:`local_printer_bed_source`
    #: reads those from their notes).
    bed_source: tuple[str, str] | None = None


# ---------------------------------------------------------------------------
# Singleton cache
# ---------------------------------------------------------------------------

_cache: dict[str, SafetyProfile] = {}
_local_override_cache: dict[str, SafetyProfile] = {}
_loaded: bool = False
_local_overrides_loaded: bool = False

#: ``{profile_id: display_name}`` for every printer the bundled file LISTS.
#: The bundled file is a roster: which printers exist and what they are
#: called.  A printer's limits are kiln-pro's, one record per printer,
#: fetched through :mod:`kiln._pro_catalog_bridge` the first time a door
#: asks and parsed into ``_cache`` under the catalog's own id.  A roster
#: row never becomes a profile on its own -- a profile with no limits in it
#: would be a ceiling nobody set.  Only the generic ``default`` row (and a
#: test fixture's rows) carry limits in the bundled file.
_roster: dict[str, str] = {}

#: Printers this process has already minted a limits nudge for, and the
#: nudges not yet spoken, oldest first, each with the printer it is about.
#: See :func:`warm_profile`.
_nudged: set[str] = set()
_pending_nudges: dict[str, str] = {}

#: ``{profile_id: {variant_id: {field: value, ...}}}`` — curated only.
#: The sole source of a number that is HIGHER than a base curated limit.
_variant_data: dict[str, dict[str, dict[str, Any]]] = {}

#: ``{profile_id: variant_id}`` — what the operator says they own.  Read from
#: the local file; a name, never a number.  Stays on this machine.
_variant_selections: dict[str, str] = {}

_locked_profiles: set[str] = set()
_LOCK_FILE = _LOCAL_DIR / "locked_profiles.json"
_locks_loaded: bool = False


def _normalize(name: str) -> str:
    """Canonical form of a printer identifier: lowercase, underscores.

    One helper rather than the same three chained string calls at each door,
    so a profile ID, an override key and a variant selection can never
    disagree about what ``Ender-3`` normalizes to.
    """
    return name.lower().replace("-", "_").strip()


def _owner_stated_fields(data: dict[str, Any]) -> tuple[str, ...]:
    """The limit fields *data* actually states — the provenance stamp.

    One helper for BOTH doors that create an override profile (the file
    parse, which also covers hand-edited and legacy files, and
    :func:`set_local_printer_override`), so the doors can never disagree
    about what counts as owner-stated.  A key that is absent or ``None``
    was not stated: the parse defaults that fill it are Kiln's numbers,
    and labelling them owner-supplied would be its own small lie.

    Honest bound: a file written by the pre-provenance save carries every
    field explicitly (``min_safe_z: 0.0`` included), so its defaulted
    optionals read as owner-stated.  That error direction is safe — it
    claims LESS verification than reality, never more — and dies out as
    entries are re-saved, because the save now writes optional limit
    fields only when the owner stated them.
    """
    return tuple(f for f in _OWNER_STATEABLE_FIELDS if data.get(f) is not None)


#: Where the bed of a printer outside the catalog can come from, as an
#: override records it: the printer's own configuration (its axis travel),
#: the maker's published spec confirmed by the printer's owner, a slicer
#: project saved with the printer chosen, or the owner's own statement.
BED_FROM_PRINTER = "printer"
BED_FROM_MAKER_SPEC = "maker_spec"
BED_FROM_SLICER_FILE = "slicer_file"
BED_FROM_OWNER = "owner"
BED_SOURCE_KINDS = (BED_FROM_PRINTER, BED_FROM_MAKER_SPEC, BED_FROM_SLICER_FILE, BED_FROM_OWNER)


def _bed_source_of(data: dict[str, Any]) -> tuple[str, str] | None:
    """The ``bed_source`` an override file entry records, or ``None``."""
    stated = data.get("bed_source")
    if not isinstance(stated, dict) or stated.get("kind") not in BED_SOURCE_KINDS:
        return None
    return str(stated["kind"]), str(stated.get("from") or "")


def _load_locks() -> None:
    """Load the set of admin-locked profile IDs."""
    global _locks_loaded
    if _locks_loaded:
        return
    if not _LOCK_FILE.exists():
        _locks_loaded = True
        return
    try:
        data = json.loads(_LOCK_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            _locked_profiles.update(data)
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to load locked profiles: %s", exc)
    _locks_loaded = True


def _save_locks() -> None:
    """Persist locked profile IDs to disk."""
    _LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    _LOCK_FILE.write_text(json.dumps(sorted(_locked_profiles), indent=2), encoding="utf-8")


def _parse_profiles(
    raw: dict[str, Any],
    target: dict[str, SafetyProfile],
    *,
    variants_into: dict[str, dict[str, dict[str, Any]]] | None = None,
    stamp_owner: bool = False,
    roster_into: dict[str, str] | None = None,
) -> None:
    """Parse raw JSON profile entries into *target* dict.

    *roster_into*, when given, collects the rows that carry a name and no
    limits -- the BUNDLED file's rows, whose limits live in kiln-pro's
    catalog.  Only the bundled load passes it: an override row with no
    ``max_hotend_temp`` is malformed.

    Keys beginning with ``_`` are metadata, not printers, and are skipped —
    the same convention the other bundled data files use.

    *variants_into*, when given, collects each profile's curated ``variants``
    block.  Only the BUNDLED file passes it: a variant is the one thing that
    may raise a ceiling, so it may only ever come from curated data.  The
    local override file supplies a variant NAME and nothing more.

    *stamp_owner* marks each entry's stated limit fields as
    ``owner_supplied`` (see :func:`_owner_stated_fields`).  Only the LOCAL
    OVERRIDE load passes it — a bundled profile's numbers are Kiln's own.
    """
    for key, data in raw.items():
        if key.startswith("_"):
            continue
        if roster_into is not None and isinstance(data, dict) and "max_hotend_temp" not in data:
            # A roster row: the printer exists and has a name; its limits
            # are fetched per printer.  Never a profile.
            roster_into[key] = str(data.get("display_name") or key)
            continue
        try:
            target[key] = SafetyProfile(
                id=key,
                display_name=data.get("display_name", key),
                max_hotend_temp=float(data["max_hotend_temp"]),
                max_bed_temp=float(data["max_bed_temp"]),
                max_chamber_temp=float(data["max_chamber_temp"]) if data.get("max_chamber_temp") is not None else None,
                max_feedrate=float(data.get("max_feedrate", 10_000)),
                min_safe_z=float(data.get("min_safe_z", 0.0)),
                max_volumetric_flow=float(data["max_volumetric_flow"])
                if data.get("max_volumetric_flow") is not None
                else None,
                build_volume=data.get("build_volume"),
                notes=data.get("notes", ""),
                available_variants=tuple(sorted(data.get("variants", {})))
                if isinstance(data.get("variants"), dict)
                else (),
                owner_supplied=_owner_stated_fields(data) if stamp_owner else (),
                bed_source=_bed_source_of(data) if stamp_owner else None,
            )
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Skipping malformed safety profile '%s': %s", key, exc)
            continue

        if variants_into is not None:
            block = data.get("variants")
            if isinstance(block, dict) and block:
                variants_into[key] = {
                    vid: vdata
                    for vid, vdata in block.items()
                    if not vid.startswith("_") and isinstance(vdata, dict)
                }


def _load() -> None:
    """Load profiles from the bundled JSON file.  Called once on first access."""
    global _loaded
    if _loaded:
        return

    try:
        raw = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        logger.error("Failed to load safety profiles: %s", exc)
        _loaded = True
        return

    _parse_profiles(raw, _cache, variants_into=_variant_data, roster_into=_roster)
    _loaded = True
    logger.debug(
        "Loaded %d safety profiles (%d with curated variants) and a roster of %d from %s",
        len(_cache),
        len(_variant_data),
        len(_roster),
        _DATA_FILE,
    )


def _override_file_to_read() -> Path | None:
    """The local override file to read, honoring the legacy name.

    The current name wins when both exist; the legacy name is read as-is so
    an install that never writes again keeps working forever.  Nothing is
    migrated in place — this is a read path that must not fail, and a write
    here would be a side effect on a path the G-code validator depends on.
    The next save lands under the current name.
    """
    if _LOCAL_OVERRIDE_FILE.exists():
        if _LEGACY_OVERRIDE_FILE.exists():
            logger.warning(
                "Both %s and the legacy %s exist; reading the former. Delete "
                "the legacy file once you have confirmed nothing is missing.",
                _LOCAL_OVERRIDE_FILE.name,
                _LEGACY_OVERRIDE_FILE.name,
            )
        return _LOCAL_OVERRIDE_FILE
    if _LEGACY_OVERRIDE_FILE.exists():
        logger.info(
            "Reading printer overrides from the legacy %s; the next save will "
            "write %s. Nothing in this file has ever been shared.",
            _LEGACY_OVERRIDE_FILE.name,
            _LOCAL_OVERRIDE_FILE.name,
        )
        return _LEGACY_OVERRIDE_FILE
    return None


def _load_local_overrides() -> None:
    """Load this machine's own overrides and variant selections.

    Skipped entirely on the hosted multi-tenant deploy, where the file is
    one shared ``~/.kiln`` for every customer.  An override entry replaces
    part of the bundled curated ceiling, so on a shared box one caller
    could affect another's ``max_hotend_temp`` — an Ender-3's bundled
    260 °C exists because of its PTFE-lined hotend, and a stranger's
    500 °C is a fume-and-fire claim that ``validate_gcode`` would then
    honor.  The same argument applies to a variant SELECTION: which hotend
    is fitted is a fact about one person's machine, and on a shared box it
    is a fact about somebody else's.

    Skipping is deliberately NOT the same as refusing.  The read side of
    this module feeds the G-code validator and must answer at every tier
    on every deploy — refusing here would remove the ceiling altogether,
    which is a worse outcome than the override it prevents.  Falling
    through to the bundled curated profile is strictly safer than both:
    the packaged limits are identical for every caller and are the
    numbers the validator was designed around.
    """
    global _local_overrides_loaded
    if _local_overrides_loaded:
        return

    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        _local_overrides_loaded = True
        return

    source = _override_file_to_read()
    if source is None:
        _local_overrides_loaded = True
        return

    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to load local printer overrides: %s", exc)
        _local_overrides_loaded = True
        return

    _parse_profiles(raw, _local_override_cache, stamp_owner=True)

    # Rebuilt from the file rather than merged into, so a cleared selection
    # stays cleared if anything ever reloads the overlay.
    _variant_selections.clear()
    selections = raw.get(_VARIANT_SELECTION_KEY)
    if isinstance(selections, dict):
        for profile_id, variant_id in selections.items():
            if isinstance(profile_id, str) and isinstance(variant_id, str):
                _variant_selections[_normalize(profile_id)] = variant_id.strip()

    # An older file may carry `hardware_modified: true`.  Selecting a curated
    # variant is the only way to exceed a curated ceiling, so the key does
    # nothing and the entry is clamped like any other.  That LOWERS a limit
    # the operator may be relying on, so say so plainly rather than let their
    # ceiling change in silence.
    stale = sorted(
        k
        for k, v in raw.items()
        if not k.startswith("_") and isinstance(v, dict) and v.get("hardware_modified")
    )
    if stale:
        logger.warning(
            "Printer override(s) %s still declare 'hardware_modified', which no "
            "longer raises a limit — they are now held to the curated ceiling. "
            "If the hardware really is modified, select a curated variant "
            "instead: select_printer_variant(<printer>, <variant>). "
            "list_printer_variants(<printer>) shows what is available.",
            ", ".join(stale),
        )

    _local_overrides_loaded = True
    logger.debug(
        "Loaded %d local printer overrides and %d variant selection(s) from %s",
        len(_local_override_cache),
        len(_variant_selections),
        source,
    )


# ---------------------------------------------------------------------------
# Hardware variants
# ---------------------------------------------------------------------------

#: Fields a curated variant may restate.  Deliberately the enforced limits
#: plus presentation — a variant describes the same machine with different
#: hardware, so it may not move the build volume or claim a different ID.
_VARIANT_OVERRIDABLE = (
    "display_name",
    "max_hotend_temp",
    "max_bed_temp",
    "max_chamber_temp",
    "max_feedrate",
    "min_safe_z",
    "max_volumetric_flow",
    "notes",
)


def _resolve_variant(base: SafetyProfile, variant_id: str | None) -> SafetyProfile:
    """Apply a CURATED variant to a curated base profile.

    This is the one place in the module where a limit may come out HIGHER
    than the bundled base.  The operator supplies a NAME; every number comes from
    ``safety_profiles.json``, vetted and cited the same way the base numbers
    are.  There is no code path from a user-supplied value to this function.

    An unrecognised variant resolves to the BASE profile, not to an error and
    not to nothing.  A machine whose declared variant Kiln no longer curates
    (a renamed entry, a downgrade, a typo) must still print under the
    conservative as-shipped ceiling; a stale label never drops the limit.

    Fields the variant does not restate are inherited from the base, so a
    curated variant only has to say what physically changed.
    """
    if not variant_id:
        return base

    available = _variant_data.get(base.id, {})
    spec = available.get(variant_id)
    if spec is None:
        logger.warning(
            "Unknown hardware variant %r for printer %r; falling back to the "
            "as-shipped profile. Known variants: %s",
            variant_id,
            base.id,
            ", ".join(sorted(available)) or "(none curated)",
        )
        return base

    replacements: dict[str, Any] = {}
    for field in _VARIANT_OVERRIDABLE:
        if field not in spec:
            continue
        value = spec[field]
        if field in ("display_name", "notes"):
            if isinstance(value, str) and value:
                replacements[field] = value
            continue
        if value is None:
            replacements[field] = None
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            replacements[field] = float(value)
        else:
            logger.warning(
                "Curated variant %r on %r has a non-numeric %s (%r); ignoring "
                "that field and inheriting the base value.",
                variant_id,
                base.id,
                field,
                value,
            )

    return _dc_replace(base, variant=variant_id, **replacements)


def _selected_variant(profile_id: str) -> str | None:
    """The variant this operator has declared for *profile_id*, if any.

    Keyed on the exact curated profile ID and nothing looser — see
    :func:`_curated_resolved` for why that matters.
    """
    return _variant_selections.get(_normalize(profile_id))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


#: Fields where a HIGHER number is a LOOSER limit.  A local override
#: may lower these; it may never raise them above the curated value.
_CEILING_FIELDS = (
    "max_hotend_temp",
    "max_bed_temp",
    "max_chamber_temp",
    "max_feedrate",
    "max_volumetric_flow",
)

#: Fields where a LOWER number is a looser limit — clamped the other way.
_FLOOR_FIELDS = ("min_safe_z",)


def _clamp_to_curated(
    community: SafetyProfile, curated: SafetyProfile | None
) -> SafetyProfile:
    """Let a local override tighten a curated limit, never loosen it.

    An override entry REPLACED the curated profile wholesale, and nothing
    compared the two: ``validate_safety_profile`` only checks a flat
    absolute range, so an Ender-3 could be given a 500 C hotend ceiling
    and pass.  The curated 260 C is not a preference — it is what a
    PTFE-lined hotend tolerates before it off-gasses.

    So the merge is directional.  An override value that is more
    conservative than the curated one is honored, because a user
    tightening their own machine's limits is exactly what this file is
    for.  A value that is less conservative is discarded in favor of
    the curated number.  That makes exceeding a curated safety limit
    structurally impossible rather than merely disallowed, whatever path
    the value arrived by — this tool, a hand-edited file, or any future
    federation that learns to write here.

    There is NO exception, and no way to declare one.  A
    ``hardware_modified: true`` key does not let an entry keep a ceiling
    above the curated number: a user who really has fitted an all-metal
    hotend says so by selecting a curated variant, so the modified machine
    resolves through *curated* — see ``_resolve_variant`` — and this
    function never has to trust a number anybody typed.  *curated* is the
    profile the request actually
    resolves to INCLUDING any selected variant, so an operator who has
    declared an all-metal Ender 3 is clamped to the all-metal ceiling
    rather than the as-shipped one.

    An unknown printer has no curated profile to clamp against; the
    override entry stands, having already passed the absolute-range
    validation — and comes back marked ``curated_base=False``, so output
    can say plainly that Kiln has not verified this machine.
    """
    if curated is None:
        return _dc_replace(community, curated_base=False)

    replaced: dict[str, float] = {}
    for field in _CEILING_FIELDS:
        mine, theirs = getattr(community, field, None), getattr(curated, field, None)
        if (
            isinstance(mine, (int, float))
            and isinstance(theirs, (int, float))
            and mine > theirs
        ):
            replaced[field] = theirs
    for field in _FLOOR_FIELDS:
        mine, theirs = getattr(community, field, None), getattr(curated, field, None)
        if (
            isinstance(mine, (int, float))
            and isinstance(theirs, (int, float))
            and mine < theirs
        ):
            replaced[field] = theirs

    # Whether or not a ceiling had to be replaced, the variant the machine
    # actually resolves to is a fact about the curated side, not the override.
    # Carrying it through keeps "which configuration am I being judged as"
    # answerable from the profile the caller is handed.  The provenance
    # stamp follows its invariant here: a field stays in ``owner_supplied``
    # exactly while this object's value for it is still the owner's, so a
    # clamped-away field — whose value is now Kiln's — leaves the list.
    carry: dict[str, Any] = {
        "variant": curated.variant,
        "available_variants": curated.available_variants,
        "owner_supplied": tuple(
            f for f in community.owner_supplied if f not in replaced
        ),
    }

    if not replaced:
        return _dc_replace(community, **carry)

    logger.warning(
        "local printer override %r tried to loosen %s beyond the curated "
        "limits; the curated values are being used instead",
        community.id,
        ", ".join(sorted(replaced)),
    )
    return _dc_replace(community, **replaced, **carry)


def _clamp_override(
    override: SafetyProfile, curated: SafetyProfile | None, candidates: list[str]
) -> SafetyProfile:
    """Clamp *override* against the curated record, or against what stands in
    for one that is not held.

    The curated record when it is held.  Otherwise, for an override whose
    OWN key -- or the spelling that reached it -- names a CATALOG printer
    (a signed-out install, a kept record gone), the generic floor, never
    nothing: an override saved under a catalog name was exempted from a
    person's confirmation on the strength of the record it would be clamped
    against (:func:`limits_above_floor`), so the day the record cannot be
    had, that number has nothing of Kiln's underneath it, and standing it
    unclamped would hand a typed 500 C to the G-code validator through a
    door the save-time check could not see.  Judged by the override's own
    key as well as the request's, because a request can reach an override
    by prefix under a spelling the roster does not list.  A name the roster
    does not list keeps today's rule: a person confirmed it, and it stands.
    Clamped to the floor, the profile reads as not on a curated base,
    whatever its name.
    """
    if curated is not None:
        return _clamp_to_curated(override, curated)
    if _catalog_lists([override.id, *candidates]) is None:
        return _clamp_to_curated(override, None)
    logger.info(
        "local printer override %r names a catalog printer whose record is not held "
        "right now; held to the generic floor until it is",
        override.id,
    )
    return _dc_replace(_clamp_to_curated(override, _cache.get("default")), curated_base=False)


def _curated_match(candidates: list[str]) -> SafetyProfile | None:
    """The curated profile these candidates resolve to, exact then fuzzy.

    The one answer to "what does the bundled database say about this machine",
    used both to ANSWER a lookup and to clamp a local override against.  They
    have to be the same answer: clamping against the curated entry filed under
    the OVERRIDE's key instead meant an override key with no curated twin
    clamped against nothing.  An override ``"ender"`` at 500 C then satisfied a
    request for ``"ender3_pro_custom"`` and stood unclamped, while curated
    ``"ender3"`` — the profile that request actually resolves to — sat right
    there saying 260.  Same prefix rule, one place.
    """
    for candidate in candidates:
        profile = _cache.get(candidate)
        if profile is not None:
            return profile
    # Not held here: ask the catalog for the row -- by the roster id when
    # a spelling names one outright (one ask, never one per spelling), else
    # by the spelling itself.  One resolver -- kiln-pro's, by name, never
    # by family or prefix -- answers for every door, so the ceilings and the spec sheet
    # can never come from two different rows.  The answer lands in
    # ``_cache`` under the catalog's own id, and the next ask is a dict hit.
    listed = next((c for c in candidates if c in _roster), None)
    fetched = _fetch_curated(listed or (candidates[0] if candidates else ""))
    if fetched is not None:
        return fetched
    # No row, or no answer (offline, signed out, the service silent): no
    # profile.  Never a prefix rule over whatever rows this process holds:
    # a bare brand spelling would take whichever sibling happens to be
    # loaded -- another machine's limits, looser as often as not, for a
    # spelling the catalog's own resolver rejects.  The generic floor is
    # the honest answer for a machine no name identifies.
    return None


def _fetch_curated(spelling: str) -> SafetyProfile | None:
    """The catalog's profile for *spelling*, parsed into ``_cache``, or
    ``None`` when the catalog has no row or nothing answered."""
    if not spelling:
        return None
    try:
        from kiln._pro_catalog_bridge import printer_record

        record = printer_record(spelling)
    except Exception:  # noqa: BLE001 -- the bridge never raises, and a lookup never fails for it
        logger.debug("printer record not fetched", exc_info=True)
        return None
    if record is None:
        return None
    key = str(record["printer_id"])
    held = _cache.get(key)
    if held is not None:
        return held
    row = dict(record.get("safety") or {})
    row.setdefault("display_name", record.get("display_name") or key)
    _parse_profiles({key: row}, _cache, variants_into=_variant_data)
    _roster.setdefault(key, str(row["display_name"]))
    return _cache.get(key)


def _curated_resolved(
    candidates: list[str], explicit_variant: str | None
) -> SafetyProfile | None:
    """The curated answer for this request, INCLUDING the hardware variant.

    Everything downstream — the lookup result and the clamp target — goes
    through here, so a machine cannot be answered as an all-metal Ender 3 and
    then clamped as a stock one, or the reverse.  One resolution, used twice.

    An explicit ``variant=`` argument beats the operator's stored selection,
    so a caller can ask "what would this machine be rated at with X fitted"
    without touching what the operator has declared.  ``variant=""`` is how a
    caller asks for the as-shipped profile specifically.

    A stored selection is honored ONLY when the request names this exact
    curated profile.  ``_curated_match`` will happily answer a request for
    ``cr10_smart_pro`` with the ``cr10`` profile, and for a BASE ceiling that
    is the right thing to do — a conservative number for a near relative
    beats no number.  Carrying a VARIANT across that same fuzzy edge would be
    a different and much worse claim: that the hotend somebody upgraded on
    their CR-10 is also fitted to a CR-10 Smart Pro, which is a machine they
    do not own.  The vendor compatibility lists these upgrades ship with are
    explicit that the later CR-10 revisions are NOT covered.  So a fuzzy hit
    resolves to as-shipped, always.
    """
    base = _curated_match(candidates)
    if base is None:
        return None

    if explicit_variant is not None:
        return _resolve_variant(base, explicit_variant or None)

    if base.id not in candidates:
        selected = _selected_variant(base.id)
        if selected is not None:
            logger.debug(
                "Not applying variant %r: %r resolved to curated %r by prefix "
                "match, not by name. Using the as-shipped ceiling.",
                selected,
                candidates[0],
                base.id,
            )
        return base

    return _resolve_variant(base, _selected_variant(base.id))


def get_profile(printer_id: str, *, variant: str | None = None) -> SafetyProfile:
    """Return the safety profile for *printer_id*.

    Local overrides (``~/.kiln/local_printer_overrides.json``) take
    precedence over bundled profiles, but only in the tightening
    direction.  Falls back to the ``"default"`` profile if no specific
    profile is found.  Raises ``KeyError`` only if even the default is
    missing (shouldn't happen with the bundled data).

    Variant resolution happens HERE rather than at each call site.  Every
    consumer of printer limits in the codebase — the G-code interceptor,
    ``validate_gcode``, the slicer-profile resolver, the estimators — comes
    through this one function, so an operator who declares an all-metal
    hotend is answered consistently everywhere, and a door added tomorrow
    inherits it without knowing variants exist.

    Args:
        printer_id: Short identifier (e.g. ``"ender3"``, ``"bambu_x1c"``).
            Case-insensitive; hyphens are normalized to underscores.
        variant: Ask for a specific curated variant instead of whatever the
            operator has declared for this machine.  ``""`` asks for the
            as-shipped profile.  An unrecognised name falls back to
            as-shipped — a stale label must never remove a ceiling.
    """
    _load()
    _load_local_overrides()
    normalized = _normalize(printer_id)
    # The shared spelling resolver's candidates ("Creality K1C" → k1c), with
    # this module's own normalization kept first so an override keyed the
    # old way still matches exactly.
    candidates = [normalized] + [
        c for c in printer_key_candidates(printer_id) if c != normalized
    ]

    # The curated answer, variant included.  Computed once and used for both
    # branches below so the profile a caller is handed and the ceiling an
    # override is clamped against can never be different configurations.
    curated = _curated_resolved(candidates, variant)

    # Local overrides take precedence over bundled — but only in the SAFE
    # direction, and BOTH override doors go through the same clamp against
    # the same curated answer.  See _clamp_to_curated, _curated_resolved and
    # _clamp_override (which decides what stands in for a record not held).
    for candidate in candidates:
        override = _local_override_cache.get(candidate)
        if override is not None:
            return _clamp_override(override, curated, candidates)

    # An EXACT curated match beats a fuzzy override match.  `curated` is
    # already this profile with the variant applied —
    # _curated_resolved ran the same exact-match-first rule over the same
    # candidates — so there is nothing left to resolve here.
    for candidate in candidates:
        if candidate in _cache:
            return curated  # type: ignore[return-value]  # non-None: exact hit

    # An override saved under another spelling, reached by prefix
    # ("ender-3-v2" → an override saved as "ender3"), only ever TIGHTENS:
    # against the curated row the request names, else the generic floor.
    # The owner's limits are for the machine they named; a prefix is not
    # that machine, so it never gets limits looser than the floor, even
    # when no row names the request.
    for key in _local_override_cache:
        for candidate in candidates:
            if candidate.startswith(key) or key.startswith(candidate):
                override = _local_override_cache[key]
                if curated is not None:
                    return _clamp_to_curated(override, curated)
                return _dc_replace(_clamp_to_curated(override, _cache.get("default")), curated_base=False)

    if curated is not None:
        return curated

    default = _cache.get("default")
    if default is not None:
        return default

    raise KeyError(f"No safety profile for '{printer_id}' and no default profile available.")


def list_profiles() -> list[str]:
    """Return all available profile IDs sorted alphabetically.

    Includes both bundled and community profiles.
    """
    _load()
    _load_local_overrides()
    return sorted(set(_roster) | set(_cache) | set(_local_override_cache))


def get_all_profiles() -> dict[str, SafetyProfile]:
    """The profiles this process HOLDS, keyed by id: the generic row and
    every cataloged printer a door has resolved so far.  Not the roster
    (:func:`list_profiles`): a printer's limits are fetched per printer."""
    _load()
    return dict(_cache)


def roster_display_name(profile_id: str) -> str | None:
    """The bundled roster's name for a CANONICAL id, or ``None``."""
    _load()
    key = _normalize(profile_id or "")
    held = _cache.get(key)
    return held.display_name if held is not None else _roster.get(key)


def match_display_name(name: str) -> str | None:
    """Fuzzy-match a human-readable printer name to a profile ID.

    Tries normalized matching (lowercase, strip separators) and substring
    matching against all loaded profiles' ``display_name`` fields.

    Returns the profile ID if found, or ``None``.
    """
    _load()
    normalized = name.lower().replace("-", "_").replace(" ", "_").strip("_")
    names = {**_roster, **{key: profile.display_name for key, profile in _cache.items()}}

    # Check display_name fields
    for key, display_name in names.items():
        if key == "default":
            continue
        dn = display_name.lower().replace("-", "_").replace(" ", "_").strip("_")
        if normalized == dn or normalized in dn or dn in normalized:
            return key

    # Fallback: try key matching
    for key in names:
        if key == "default":
            continue
        if normalized.startswith(key) or key.startswith(normalized):
            return key

    return None


# Last-resort limits for when even the `default` profile cannot be loaded.
# The generic floor is below every cataloged printer's ceiling, so a printer
# whose record is unknown or unfetched is treated as the weakest machine.
# The hotend floor is the PTFE-safe 240 C (the same margin
# ``server._PTFE_SAFE_MAX`` applies to a lined hotend), because an install
# without the record cannot know whether the hotend is lined.  PLA and PETG
# print under it.
_UNKNOWN_PRINTER_MAX_HOTEND_C = 240.0
_UNKNOWN_PRINTER_MAX_BED_C = 80.0


def resolve_limits(printer_id: str | None = None) -> tuple:
    """Return ``(max_hotend, max_bed)`` for a printer, with fallback.

    When *printer_id* is provided, loads the matching profile.  Falls back to
    the ``default`` profile, and finally to
    ``_UNKNOWN_PRINTER_MAX_HOTEND_C`` / ``_UNKNOWN_PRINTER_MAX_BED_C`` — the
    least-capable machine in the registry — if no profile data is available at
    all.  Both limits are RATED CAPABILITY, not a guard band; safety margin is
    applied separately and by name (see ``_PTFE_SAFE_MAX``).
    """
    if printer_id:
        try:
            profile = get_profile(printer_id)
            return profile.max_hotend_temp, profile.max_bed_temp
        except KeyError:
            pass
    # Try the default profile
    try:
        default = get_profile("default")
        return default.max_hotend_temp, default.max_bed_temp
    except KeyError:
        return _UNKNOWN_PRINTER_MAX_HOTEND_C, _UNKNOWN_PRINTER_MAX_BED_C


def held_limits(printer_id: Any) -> tuple[float, float] | None:
    """``(max_hotend, max_bed)`` of a printer whose record this install holds, or ``None``.

    For a reader that says a heater is hotter than its printer is made for:
    the generic floor is no printer's own limit, so it is never returned, and
    a record that is not held is not fetched, because a status read never
    waits on the network.
    """
    if not isinstance(printer_id, str) or not printer_id.strip():
        return None
    _load()
    if not any(candidate in _cache for candidate in (_normalize(printer_id), *printer_key_candidates(printer_id))):
        return None
    profile = get_profile(printer_id)
    return None if profile.id == "default" else (profile.max_hotend_temp, profile.max_bed_temp)


#: Degrees over its setting each heater is allowed.
_ORDINARY_SWING_C = {"tool": 10.0, "bed": 5.0}


def hotter_than_made_for(reading: dict[str, Any], adapter: Any) -> str:
    """The sentence for each heater hotter than its printer is made to run it, or "".

    *reading* is a printer state's fields and *adapter* the printer it was
    read from.  It is judged whatever the printer is doing.  A printer that
    names no model, or whose record this install does not hold, has no limit
    to pass.
    """
    limits = held_limits(getattr(adapter, "declared_printer_model", str)())
    if limits is None:
        return ""
    said = []
    for key, name, limit in (("tool", "nozzle", limits[0]), ("bed", "bed", limits[1])):
        actual, target = reading.get(f"{key}_temp_actual"), reading.get(f"{key}_temp_target")
        if key == "tool" and (reading.get("changing_tool") or reading.get("tool_temp_note")):
            target = None
        if not isinstance(actual, (int, float)) or actual <= limit:
            continue
        if target and target <= limit and actual - target <= _ORDINARY_SWING_C[key]:
            continue
        said.append(
            f"The {name} is at {actual:.0f}°C, hotter than the {limit:.0f}°C this printer is made for. "
            "Go and look at the printer now, and turn it off at its power switch if it keeps getting hotter."
        )
    return " ".join(said)


# ---------------------------------------------------------------------------
# Setup: fetch the record once, and say what an install without it is told
# ---------------------------------------------------------------------------


def _catalog_lists(candidates: list[str]) -> str | None:
    """The roster's name for the printer *candidates* spell, or ``None``.

    For WORDING only: whether the nudge says "Kiln knows this printer" or
    "Kiln doesn't know this printer yet".  The enforcement answer is the
    catalog's (:func:`_curated_match`), never this.
    """
    _load()
    names = {**_roster, **{key: profile.display_name for key, profile in _cache.items() if key != "default"}}
    for candidate in candidates:
        if candidate in names:
            return names[candidate]
    try:
        from kiln.printer_profile_ids import map_printer_hint_to_profile_id

        mapped = map_printer_hint_to_profile_id(candidates[0]) if candidates else None
    except Exception:  # noqa: BLE001
        mapped = None
    return names.get(mapped) if mapped else None


def _count_limits_offer(stage: str, spelling: str, *, leads_to_signin: bool = True) -> None:
    """Count a limits nudge in the sign-in funnel and, for one that asks for
    a sign-in, leave the marker the sign-in it leads to reads
    (``daily_stats``).  The one writer: the nudge is minted here and nowhere
    else.  Never raises."""
    try:
        from kiln.daily_stats import record_limits_nudge_offer

        record_limits_nudge_offer(stage, spelling, leads_to_signin=leads_to_signin)
    except Exception:  # noqa: BLE001 -- a counter never costs a setup
        logger.debug("limits nudge not counted", exc_info=True)


def _count_resignin() -> None:
    """Count a sign-back-in sentence in the sign-in funnel.  Never raises."""
    try:
        from kiln.daily_stats import record_account_nudge

        record_account_nudge("offered_resignin")
    except Exception:  # noqa: BLE001 -- a counter never costs a setup
        logger.debug("re-sign-in nudge not counted", exc_info=True)


def _catalog_row_for_local_setup(key: str, profile: SafetyProfile) -> tuple[str, str] | None:
    """``(catalog id, its listed name)`` when *key* is a printer set up on
    this machine from a slicer file that the catalog has since come to list.

    Only a setup Kiln wrote from a file: limits an owner typed are their own
    statement and are left alone.  The name tried is the one the file gave,
    as the key holds it and as the saved record displays it.
    """
    from kiln.printer_setup import _FROM_FILE, LOCAL_PREFIX

    if not key.startswith(LOCAL_PREFIX) or f"[source: {_FROM_FILE}]" not in (profile.notes or ""):
        return None
    from kiln.printer_profile_ids import map_printer_hint_to_profile_id

    for hint in (key[len(LOCAL_PREFIX) :], profile.display_name):
        row = map_printer_hint_to_profile_id(hint) if hint else None
        if row and row != "default" and not row.startswith(LOCAL_PREFIX):
            return row, _catalog_lists([row]) or row
    return None


def _mint_support_note(normalized: str) -> None:
    """Queue, once per process, the sentence a printer Kiln cannot drive or
    has not tried on hardware is owed (:mod:`kiln.printer_support`).  It rides
    the same queue as the limits sentence, so the door that speaks to the
    person says both.  Never raises."""
    marker = f"support:{normalized}"
    if marker in _nudged:
        return
    try:
        from kiln.printer_support import support_sentence

        sentence = support_sentence(normalized)
    except Exception:  # noqa: BLE001 -- a setup never fails over the sentence
        sentence = None
    _nudged.add(marker)
    if sentence:
        _pending_nudges[sentence] = normalized


def warm_profile(printer_id: str) -> str | None:
    """Fetch *printer_id*'s record now, at setup, and mint the one sentence an
    install that could not get it is owed.  Returns that sentence, or ``None``.

    The chokepoint every setup door reaches (``PrinterAdapter.set_safety_profile``):
    the record is fetched here so a print-time door never waits on the
    network, and so the miss is said ONCE, at setup, never on every command.
    Two sentences, for two different people:

    * a cataloged printer the install is SIGNED OUT for: Kiln knows the
      machine and is holding it to the generic floor only for want of a
      sign-in -- sign in free and it works to the real limits;
    * a printer the catalog has no row for: Kiln holds it to the generic
      floor until a person states its limits (an agent may find them from
      the maker's own page), on a signed-in install (free), confirmed with
      a code on this screen, as a print start is.

    Offline or unanswered is neither: the record is fetched on the next
    command that needs it, and the floor stands meanwhile with nothing to
    say to the person.  A process mints each printer's sentence once; the
    door that speaks it takes it with :func:`pending_limits_nudge`.  The two
    signed-out sentences are an offer of a free account, so they are paced
    by :mod:`kiln.signin_offer` (once per printer model per install, once
    more after two weeks), and a lapsed session hears "sign back in" instead.

    The two signed-out sentences are the sign-in funnel's ``offered_limits``
    and ``offered_limits_unknown`` (``daily_stats.record_limits_nudge_offer``),
    counted here, where they are minted, so no door that speaks one has to
    remember to.  The third sentence asks for no sign-in and counts nothing.
    """
    spelling = str(printer_id or "").strip()
    if not spelling:
        return None
    normalized = _normalize(spelling)
    _mint_support_note(normalized)
    if normalized in _nudged:
        return None
    try:
        profile = get_profile(spelling)
    except KeyError:
        return None
    joined = _catalog_row_for_local_setup(normalized, profile)
    if joined is not None:
        row, listed_as = joined
        sentence = (
            f"Kiln now knows the {listed_as}. This printer was set up on this machine from a slicer "
            f"file before that, so it is still held to generic limits ({profile.max_hotend_temp:g} C "
            f"hotend, {profile.max_bed_temp:g} C bed). To use that printer's own limits and tuned "
            f"profile, set its model to {row!r} (set_printer_model with replace=True); nothing "
            "changes until you do."
        )
        _nudged.add(normalized)
        _pending_nudges[sentence] = normalized
        return sentence
    if profile.id != "default" or normalized == "default":
        return None
    from kiln._pro_catalog_bridge import why_unanswered

    cause = why_unanswered(normalized)
    candidates = [normalized] + [c for c in printer_key_candidates(spelling) if c != normalized]
    listed = _catalog_lists(candidates)
    hotend, bed = profile.max_hotend_temp, profile.max_bed_temp
    if cause == "signed_out":
        from kiln.signin_offer import claim, never_signed_in

        if not never_signed_in():
            # A lapsed session: a returning owner, told to sign back in,
            # never offered an account.
            if listed is None:
                return None
            sentence = (
                f"Kiln knows the {listed} well, and is holding it to generic limits "
                f"({hotend:g} C hotend, {bed:g} C bed) only because your Kiln session has expired. "
                "Sign back in and Kiln works to that printer's real limits again."
            )
            _count_resignin()
            _nudged.add(normalized)
            _pending_nudges[sentence] = normalized
            return sentence
        # Once per printer model per install (kiln.signin_offer), not once
        # per server start: an install that stays signed out heard it.
        if not claim("printer", listed or normalized):
            _nudged.add(normalized)
            return None
    if listed is not None:
        if cause != "signed_out":
            return None
        sentence = (
            f"Kiln knows the {listed} well, and is holding it to generic limits "
            f"({hotend:g} C hotend, {bed:g} C bed) only because this install is signed out. "
            "Sign in free and Kiln works to that printer's real limits (hotend and bed temperatures) "
            "and slices with its tuned profile and material settings."
        )
        _count_limits_offer("offered_limits", spelling)
    elif cause == "signed_out":
        # A printer the catalog has no row for, on a signed-out install:
        # limits above the floor take a signed-in install (free) and a
        # person's code, so this sentence asks for the sign-in and leaves
        # the conversion marker.
        sentence = (
            f"Kiln doesn't know the {spelling!r} yet, so it holds it to generic limits "
            f"({hotend:g} C hotend, {bed:g} C bed). Sign in free, and your agent can read its real "
            "limits off the printer itself when it runs Klipper, find them on the maker's own spec "
            "page, or you can enter them (add_safety_profile); you confirm them with a code on this "
            "screen, as a print start is."
        )
        _count_limits_offer("offered_limits_unknown", spelling)
    else:
        # The same printer on a signed-in install: nothing to sign in for,
        # so no offer is counted.
        sentence = (
            f"Kiln doesn't know the {spelling!r} yet, so it holds it to generic limits "
            f"({hotend:g} C hotend, {bed:g} C bed). Your agent can read its real limits off the "
            "printer itself when it runs Klipper, find them on the maker's own spec page, or you can "
            "enter them (add_safety_profile); you confirm them with a code on this screen, as a "
            "print start is."
        )
    _nudged.add(normalized)
    _pending_nudges[sentence] = normalized
    return sentence


def take_pending_sentence(sentence: str | None) -> bool:
    """Take *sentence* out of the queue when it is waiting there; ``True``
    when it was.  For a door that says one particular sentence itself and
    must not hand it out a second time under another name."""
    if sentence and sentence in _pending_nudges:
        del _pending_nudges[sentence]
        return True
    return False


def pending_limits_nudge(printer_id: str | None = None) -> str | None:
    """What is waiting to be said about *printer_id*, or ``None``.  Taking it
    is saying it: a sentence leaves the queue once.

    A door that sets one printer up names it and is handed that printer's
    sentences only; the others stay waiting.  A door that speaks for the
    whole install names none and is handed the oldest sentence.
    """
    if printer_id is None:
        sentence = next(iter(_pending_nudges), None)
        waiting = [sentence] if sentence else []
    else:
        key = _normalize(str(printer_id))
        waiting = [sentence for sentence, about in _pending_nudges.items() if about == key]
    for sentence in waiting:
        del _pending_nudges[sentence]
    return " ".join(waiting) or None


#: Human names for the sentence in :func:`limits_provenance_note`.  The
#: machine-readable ``owner_supplied`` list keeps exact field names for
#: programmatic callers; the sentence is quoted to people, who should not
#: be handed snake_case.
_FIELD_LABELS = {
    "max_hotend_temp": "hotend temperature",
    "max_bed_temp": "bed temperature",
    "max_chamber_temp": "chamber temperature",
    "max_feedrate": "speed",
    "min_safe_z": "minimum Z height",
    "max_volumetric_flow": "flow rate",
    "build_volume": "build volume",
}


def limit_provenance_suffix(profile: SafetyProfile, field: str) -> str:
    """A short parenthetical for ONE limit, for use inside a refusal.

    :func:`limits_provenance_note` answers "where did this profile's
    numbers come from" for a caller inspecting the whole profile.  A
    refusal is a narrower moment: it quotes exactly ONE limit, and
    pasting the whole-profile sentence there would name fields the
    refusal is not about.  So this answers only for *field*.

    Silence is the common, correct case.  A Kiln-verified limit says
    nothing extra — a refusal that appended a provenance clause every
    time would train people to skim past the clause that matters.  The
    string is emitted only when the number is NOT a verified limit for
    this machine, which is exactly when the reader's next move changes:

    - an owner-set limit may be the reader's OWN old setting, so the fix
      might be to change it rather than to respect it;
    - a generic-fallback limit belongs to no particular printer, so it
      is a conservative stand-in rather than a measured ceiling.

    Deliberately says only the provenance CLASS — never a source, a
    document, or how the verified value was established.  A refusal is
    a user-facing surface, and the account of how a limit was
    established is not part of what makes the refusal actionable.

    Returns a leading-space parenthetical ready to append, or ``""``.
    """
    if field in profile.owner_supplied:
        return " (owner-set limit, not Kiln-verified)"
    if profile.id == "default":
        return " (generic fallback — this printer model is not recognized)"
    return ""


def limits_provenance_note(profile: SafetyProfile) -> str:
    """One pre-composed sentence saying where this profile's limits came from.

    Composed HERE, once, rather than by each agent reading the raw
    ``owner_supplied`` list — a limit's provenance matters most at the
    moment it is quoted, and a sentence every surface can repeat verbatim
    is how a verified number and a typed one stop being presented with
    the same authority.

    Four shapes, and only four:

    - every value is Kiln's, verified for this machine (curated profiles
      and variants);
    - Kiln's generic conservative fallback — the values are Kiln's, but
      claiming them "verified" for a machine Kiln does not recognize
      would borrow authority the profile has not earned;
    - some fields are the owner's, standing on a curated base — which
      also covers the owner who tightened EVERY field, because Kiln's
      verified ceilings still cap that machine and "never verified"
      would be false;
    - Kiln has no curated profile at all, so nothing here is verified.

    Deliberately does NOT claim owner values "can only tighten" — that is
    true for the clamped temperature/flow/feedrate fields but not for
    ``build_volume``, which the clamp does not touch, and a provenance
    line must not overclaim.
    """
    if not profile.owner_supplied:
        if profile.id == "default":
            return (
                "Kiln's conservative generic limits — not verified for "
                "this specific printer model."
            )
        return "All limits are Kiln-verified values."
    fields = ", ".join(_FIELD_LABELS.get(f, f) for f in profile.owner_supplied)
    if profile.curated_base:
        return (
            f"Set by this machine's owner: {fields}. "
            "Remaining limits are Kiln-verified."
        )
    return (
        "Kiln has not verified this printer: its limits were supplied by "
        "its owner."
    )


def profile_to_dict(profile: SafetyProfile) -> dict[str, Any]:
    """Serialize a :class:`SafetyProfile` to a plain dict for MCP responses."""
    return {
        "id": profile.id,
        "display_name": profile.display_name,
        "max_hotend_temp": profile.max_hotend_temp,
        "max_bed_temp": profile.max_bed_temp,
        "max_chamber_temp": profile.max_chamber_temp,
        "max_feedrate": profile.max_feedrate,
        "min_safe_z": profile.min_safe_z,
        "max_volumetric_flow": profile.max_volumetric_flow,
        "build_volume": profile.build_volume,
        "notes": profile.notes,
        "variant": profile.variant,
        "available_variants": list(profile.available_variants),
        "owner_supplied": list(profile.owner_supplied),
        "curated_base": profile.curated_base,
        "limits_provenance": limits_provenance_note(profile),
    }


# ---------------------------------------------------------------------------
# Clamping a recommendation to the machine's curated ceiling
# ---------------------------------------------------------------------------

#: Recommendation / override keys that name an ABSOLUTE temperature or flow,
#: mapped to the :class:`SafetyProfile` ceiling each must not exceed.
#:
#: Only unambiguous keys are listed.  A bare ``speed`` is deliberately absent:
#: the learning stores record it in mm/s while ``max_feedrate`` is mm/min, and
#: a clamp that guesses units is worse than no clamp.  Feedrate is already held
#: at the G-code boundary by ``validate_gcode`` and the interceptor's
#: ``max_feedrate`` rule, which see the real units.
_SETTING_CEILINGS: dict[str, str] = {
    # Hotend — slicer keys, learning-store keys, and the community corpus's
    # free-form settings dicts all land here.
    "temperature": "max_hotend_temp",
    "first_layer_temperature": "max_hotend_temp",
    "temp_tool": "max_hotend_temp",
    "tool_temp": "max_hotend_temp",
    "nozzle_temp": "max_hotend_temp",
    "nozzle_temp_c": "max_hotend_temp",
    "nozzle_temperature": "max_hotend_temp",
    "hotend_temp": "max_hotend_temp",
    "hotend_temperature": "max_hotend_temp",
    # Bed.
    "bed_temperature": "max_bed_temp",
    "first_layer_bed_temperature": "max_bed_temp",
    "temp_bed": "max_bed_temp",
    "bed_temp": "max_bed_temp",
    "bed_temp_c": "max_bed_temp",
    # Chamber.
    "chamber_temperature": "max_chamber_temp",
    "chamber_temp": "max_chamber_temp",
    "chamber_temp_c": "max_chamber_temp",
    # Volumetric flow.
    "max_volumetric_speed": "max_volumetric_flow",
    "filament_max_volumetric_speed": "max_volumetric_flow",
    "max_volumetric_speed_mm3s": "max_volumetric_flow",
}


@dataclass(frozen=True)
class ClampedSettings:
    """Result of :func:`clamp_settings_to_profile`.

    Attributes:
        settings: The settings dict, with any over-ceiling value replaced by
            the curated ceiling.  A copy; the input is never mutated.
        clamped: One human-readable line per key that was lowered, suitable
            for a ``rationale`` list or a log line.  Empty when nothing was
            over the ceiling, which is the ordinary case.
    """

    settings: dict[str, Any]
    clamped: tuple[str, ...] = ()


def clamp_settings_to_profile(
    settings: dict[str, Any] | None,
    printer_id: str | None,
) -> ClampedSettings:
    """Hold a recommended or applied setting under the machine's curated ceiling.

    The read-side twin of :func:`_clamp_to_curated`.  That one stops a
    community profile from RAISING a limit; this one stops any number produced
    downstream of a limit — a community median, a learned aggregate, a replayed
    recovery fix, a calibrated flow figure — from being handed to a slicer or a
    printer ABOVE it.  Same rule, other end of the pipe: a value more
    conservative than the ceiling passes through untouched, a value less
    conservative is replaced by the ceiling.

    This never refuses.  A setting nobody has a ceiling for, an unknown
    printer, an unparseable value, or a missing profile all return the input
    unchanged — clamping down to nothing would remove the limit rather than
    enforce it, which is the failure this whole path exists to prevent.  When
    the printer IS known, its ceiling comes from :func:`get_profile`, the same
    authority ``validate_gcode`` consults, so a recommendation can never
    disagree with the enforcement that will judge it.

    A declared hardware variant needs no special case here: :func:`get_profile`
    has already resolved it from curated data, so the variant's curated ceiling
    is simply the ceiling this clamps against.

    Args:
        settings: Recommendation / override dict.  Never mutated.
        printer_id: The machine the settings are for.  ``None`` means there is
            nothing curated to clamp against and the settings pass through.
    """
    if not isinstance(settings, dict) or not settings:
        return ClampedSettings(dict(settings) if isinstance(settings, dict) else {})
    if not printer_id:
        return ClampedSettings(dict(settings))

    try:
        profile = get_profile(printer_id)
    except KeyError:
        # No profile at all — nothing to clamp against.  Pass through rather
        # than invent a ceiling.
        return ClampedSettings(dict(settings))

    out = dict(settings)
    notes: list[str] = []
    for key, ceiling_field in _SETTING_CEILINGS.items():
        if key not in out:
            continue
        ceiling = getattr(profile, ceiling_field, None)
        if not isinstance(ceiling, (int, float)):
            continue  # e.g. a printer with no chamber, or no published flow cap
        raw = out[key]
        if isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if value <= ceiling:
            continue
        # Keep the caller's own type — the slicer-override surface is
        # string-typed and the learning stores are numeric.  int() truncates,
        # which rounds toward the conservative side.
        if isinstance(raw, str):
            out[key] = f"{ceiling:g}"
        elif isinstance(raw, int):
            out[key] = int(ceiling)
        else:
            out[key] = ceiling
        notes.append(
            f"{key} {value:g} exceeds {profile.display_name}'s "
            f"{ceiling_field} of {ceiling:g}; using {ceiling:g}"
        )

    if notes:
        logger.warning(
            "clamped %d setting(s) to %s's curated limits: %s",
            len(notes),
            profile.id,
            "; ".join(notes),
        )
    return ClampedSettings(out, tuple(notes))


# ---------------------------------------------------------------------------
# Community profile contribution
# ---------------------------------------------------------------------------


def validate_safety_profile(profile: dict[str, Any]) -> list[str]:
    """Validate a candidate safety profile dict.

    Returns a list of human-readable error strings.  An empty list means
    the profile is valid and safe to persist.

    Checks:
    - All required fields are present (``max_hotend_temp``,
      ``max_bed_temp``, ``max_feedrate``, ``build_volume``).
    - Temperature values are numeric and within ``[0, 500]``.
    - Feedrate is numeric and within ``[0, 50000]`` mm/min.
    - Build volume is a list of 3 positive numbers.
    """
    errors: list[str] = []

    # --- required fields ---
    for field in _REQUIRED_FIELDS:
        if field not in profile:
            errors.append(f"`{field}` is missing")

    # Early-out if required fields are absent — further checks would KeyError.
    if errors:
        return errors

    # --- type + range: temperatures ---
    for temp_field in ("max_hotend_temp", "max_bed_temp"):
        val = profile[temp_field]
        if not isinstance(val, (int, float)):
            errors.append(f"`{temp_field}` must be a number of degrees")
        elif not (0 <= val <= _MAX_TEMP_CEILING):
            errors.append(f"`{temp_field}` must be from 0 to {_MAX_TEMP_CEILING}°C, not {val}")

    # Optional chamber temp — same range when present.
    if "max_chamber_temp" in profile and profile["max_chamber_temp"] is not None:
        val = profile["max_chamber_temp"]
        if not isinstance(val, (int, float)):
            errors.append("`max_chamber_temp` must be a number of degrees")
        elif not (0 <= val <= _MAX_TEMP_CEILING):
            errors.append(f"`max_chamber_temp` must be from 0 to {_MAX_TEMP_CEILING}°C, not {val}")

    # --- feedrate ---
    fr = profile["max_feedrate"]
    if not isinstance(fr, (int, float)):
        errors.append("`max_feedrate` must be a number")
    elif not (0 <= fr <= _MAX_FEEDRATE_CEILING):
        errors.append(f"`max_feedrate` must be from 0 to {_MAX_FEEDRATE_CEILING} mm/min, not {fr}")

    # --- build volume ---
    bv = profile["build_volume"]
    if not isinstance(bv, list) or len(bv) != 3:
        errors.append("`build_volume` must be three numbers: width, depth and height")
    else:
        for axis, dim in zip(("width", "depth", "height"), bv, strict=True):
            if not isinstance(dim, (int, float)):
                errors.append(f"the {axis} in `build_volume` must be a number")
            elif dim <= 0:
                errors.append(f"the {axis} in `build_volume` must be above 0, not {dim}")

    return errors


#: Written into the local file so the next person to open it knows what it is
#: and, more to the point, what it is NOT.
_LOCAL_FILE_META = {
    "description": (
        "Kiln printer overrides for THIS machine only. Never uploaded, never "
        "pooled, never federated. Renamed from community_profiles.json on "
        "2026-08-07 because the old name described sharing that has never "
        "happened."
    ),
    "limits_are_clamped": (
        "An override may only TIGHTEN a curated limit. A higher number is "
        "discarded in favor of Kiln's curated value. To run a modified "
        "machine hotter, select a curated variant instead of typing a "
        "ceiling: _variant_selections below."
    ),
    "federation_bucketing_rule": (
        "If shared printer intelligence is ever built: bucket on "
        "(model, variant), never model alone, and contribute NOTHING from a "
        "machine whose variant is undeclared. A modified printer must never "
        "feed the base model's pool."
    ),
}


def _save_local_overrides() -> None:
    """Persist this machine's overrides and variant selections.

    Always writes the current filename, never the legacy one, so an install
    reading ``community_profiles.json`` moves across on its first save.  The
    legacy file is left on disk untouched — this function's job is to save,
    not to delete somebody's data.
    """
    _LOCAL_DIR.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {"_meta": _LOCAL_FILE_META}
    for key, sp in _local_override_cache.items():
        entry: dict[str, Any] = {
            "display_name": sp.display_name,
            "max_hotend_temp": sp.max_hotend_temp,
            "max_bed_temp": sp.max_bed_temp,
            "max_feedrate": sp.max_feedrate,
            "build_volume": sp.build_volume,
            "notes": sp.notes,
        }
        # Optional limit fields are written only when the owner stated
        # them.  The file IS the owner's statement, and the reload stamp
        # is drawn from which keys are present — writing the parse
        # defaults back (min_safe_z 0.0, chamber None) would launder
        # Kiln's fill-ins into owner-stated values on the next load.
        for field in ("max_chamber_temp", "min_safe_z", "max_volumetric_flow"):
            if field in sp.owner_supplied:
                entry[field] = getattr(sp, field)
        if sp.bed_source is not None:
            entry["bed_source"] = {"kind": sp.bed_source[0], "from": sp.bed_source[1]}
        payload[key] = entry
    if _variant_selections:
        payload[_VARIANT_SELECTION_KEY] = dict(sorted(_variant_selections.items()))
    _LOCAL_OVERRIDE_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")


class LimitsNeedAPerson(ValueError):
    """An override would raise a limit above Kiln's floor for a printer
    Kiln has no number of its own for, and no person has confirmed it.

    ``above_floor`` names the fields asking for more than the generic
    profile allows.  A door that can put the question to a person (the
    code on the screen) does so and calls again with ``confirmed=True``.
    """

    def __init__(self, printer_model: str, above_floor: tuple[str, ...]) -> None:
        self.printer_model = printer_model
        self.above_floor = above_floor
        super().__init__(
            f"Kiln has no verified limits for {printer_model!r}, so these numbers would be the only "
            f"ceiling it has, and they go above the generic floor on {', '.join(above_floor)}. "
            "A person has to confirm them."
        )


#: Fields where a typed number can loosen what Kiln would otherwise hold,
#: each with the direction that loosens it: a ceiling above the floor's, or
#: a floor (min_safe_z) below it.  A ceiling the generic profile leaves
#: unset (``max_volumetric_flow``) is unbounded there, so any number stated
#: for it stands with nothing of Kiln's underneath and needs a person too.
_FLOOR_BOUND_FIELDS = (
    ("max_hotend_temp", "above"),
    ("max_bed_temp", "above"),
    ("max_chamber_temp", "above"),
    ("max_feedrate", "above"),
    ("max_volumetric_flow", "above"),
    ("min_safe_z", "below"),
)


def limits_above_floor(printer_model: str, profile: dict[str, Any]) -> tuple[str, ...]:
    """The limit fields in *profile* that would LOOSEN Kiln's floor with
    nothing of Kiln's underneath them: a ceiling above the generic one, a
    minimum below it, or a ceiling the generic profile leaves unbounded.

    Empty when a curated profile answers for this printer BY NAME (an
    override can only tighten it, so the number typed can never win), and
    empty when every stated limit is at or below the generic profile's.  A
    field named here is a ceiling a person typed that Kiln would then
    enforce as its own -- which is why that takes a person, never only an
    agent.

    The exemption is the override's OWN key being a curated key, nothing
    looser.  :func:`get_profile` reaches an override by prefix, and a
    request can match the override's key without matching any curated key
    (``"enderx"`` reaches an override saved as ``"ender"``, which no
    curated row answers), so a ceiling exempted on a fuzzy curated hit --
    or on a spelling that resolves to a curated key but is saved under
    another -- could stand unclamped under some request.  The key that is
    saved is the key that is judged.

    And a curated key is one whose record this process HOLDS (fetched from
    the catalog, or kiln-pro here), not merely one the roster lists.  A
    cataloged printer whose record could not be had -- a signed-out
    install -- has nothing of Kiln's to clamp against, so it is judged like
    a printer Kiln has no number for: the floor, and a person for anything
    above it.  Exempting on the roster alone would let a typed 500 C stand
    unclamped under a catalog name.
    """
    _load()
    normalized = _normalize(printer_model)
    curated = _curated_match([normalized])
    if curated is not None and curated.id == normalized:
        return ()
    floor = _cache.get("default")
    if floor is None:
        return tuple(f for f, _ in _FLOOR_BOUND_FIELDS if profile.get(f) is not None)
    loosened: list[str] = []
    for field, direction in _FLOOR_BOUND_FIELDS:
        value = profile.get(field)
        if value is None:
            continue
        limit = getattr(floor, field, None)
        try:
            past = limit is None or (
                float(value) > float(limit) if direction == "above" else float(value) < float(limit)
            )
        except (TypeError, ValueError):
            past = True
        if past:
            loosened.append(field)
    return tuple(loosened)


def set_local_printer_override(
    printer_model: str,
    profile: dict[str, Any],
    *,
    source: str = "local",
    confirmed: bool = False,
    bed_source: tuple[str, str] | None = None,
) -> None:
    """Validate and save an override for a printer on THIS machine.

    A limit above the generic floor for a printer Kiln has no curated
    number for is refused with :class:`LimitsNeedAPerson` unless
    *confirmed* says a person has confirmed these numbers.  Only a door
    that put the question to a person may pass it; an agent's say-so is
    not a confirmation.  A curated printer is never asked (the override
    can only tighten it), and neither is an override at or below the
    floor, which is what Kiln would hold anyway.

    Persisted to ``~/.kiln/local_printer_overrides.json`` so it survives
    restarts.  It takes precedence over the bundled profile only in the
    tightening direction — see :func:`_clamp_to_curated`.  Nothing written
    here is shared, uploaded, or federated.

    This is the right tool for a machine Kiln has never heard of, and for an
    operator who wants their own limits held BELOW the curated ones.  It is
    the wrong tool for "my hotend is upgraded": that is
    :func:`select_printer_variant`, which resolves to a number Kiln vetted
    instead of one the caller supplied.

    :param printer_model: Short identifier key (e.g. ``"my_custom_printer"``).
    :param profile: Dict with at least ``max_hotend_temp``, ``max_bed_temp``,
        ``max_feedrate``, and ``build_volume``.
    :param source: Attribution tag stored in the profile notes.
    :param bed_source: Where the bed came from, ``(kind, where)``
        (:data:`BED_SOURCE_KINDS`), when the caller knows.
    :raises ValueError: If validation fails.
    """
    _load_local_overrides()
    _load_locks()

    normalized = _normalize(printer_model)
    if normalized in _locked_profiles:
        raise ValueError(
            f"Safety profile '{printer_model}' is admin-locked. "
            f"An admin must unlock it before modifications are allowed."
        )

    errors = validate_safety_profile(profile)
    if errors:
        raise ValueError(f"The safety profile has problems: {'; '.join(errors)}.")
    if not confirmed:
        above = limits_above_floor(printer_model, profile)
        if above:
            raise LimitsNeedAPerson(printer_model, above)

    notes = profile.get("notes", "")
    if source and source not in ("local", "community"):
        notes = f"[source: {source}] {notes}".strip()
    elif not notes:
        notes = f"Local override for {printer_model} on this machine."

    sp = SafetyProfile(
        id=normalized,
        display_name=profile.get("display_name", printer_model),
        max_hotend_temp=float(profile["max_hotend_temp"]),
        max_bed_temp=float(profile["max_bed_temp"]),
        max_chamber_temp=float(profile["max_chamber_temp"]) if profile.get("max_chamber_temp") is not None else None,
        max_feedrate=float(profile["max_feedrate"]),
        min_safe_z=float(profile.get("min_safe_z", 0.0)),
        max_volumetric_flow=float(profile["max_volumetric_flow"])
        if profile.get("max_volumetric_flow") is not None
        else None,
        build_volume=profile["build_volume"],
        notes=notes,
        # The dict handed in IS the owner's statement — same stamp rule as
        # the file-parse door, through the same helper.
        owner_supplied=_owner_stated_fields(profile),
        bed_source=bed_source,
    )

    _local_override_cache[normalized] = sp
    _save_local_overrides()
    logger.info("Saved local printer override '%s' (source=%s)", normalized, source)


#: Legacy name.  The file it wrote never left the machine, so the word
#: "community" promised a sharing path that has never existed.  Kept as
#: a thin alias so external callers and older tests keep working.
add_community_profile = set_local_printer_override


def export_profile(printer_model: str) -> dict[str, Any]:
    """Export a safety profile as a shareable dict.

    Looks up the profile (local override first, then bundled) and returns a
    plain dict suitable for JSON serialization and sharing.

    The result carries the ``variant`` in force, because a limit exported
    without the hardware configuration it belongs to is the exact confusion
    this module now exists to prevent: a 300 C ceiling means one thing on a
    modified machine and is simply wrong on a stock one.  It carries the
    provenance fields for the same reason — the person receiving a shared
    profile is precisely the person who cannot tell a Kiln-verified number
    from one the exporter typed.

    :param printer_model: Printer model identifier.
    :raises KeyError: If no profile matches *printer_model*.
    """
    profile = get_profile(printer_model)
    result = profile_to_dict(profile)
    result.pop("id", None)  # ID is the key, not part of the shareable payload.
    return result


def local_printer_build_volume(printer_model: str) -> tuple[float, float, float] | None:
    """The bed its owner stated for *printer_model* on this machine, by exact
    key, or ``None``.

    The raw statement, whatever the key.  Whether it may stand as a
    printer's bed is :func:`kiln.printers.bed_fit.owner_stated_build_volume`'s
    call: only for a printer the catalog has no row for.
    """
    _load_local_overrides()
    override = _local_override_cache.get(_normalize(printer_model or ""))
    volume = override.build_volume if override is not None else None
    if not volume or len(volume) < 3:
        return None
    try:
        return (float(volume[0]), float(volume[1]), float(volume[2]))
    except (TypeError, ValueError):
        return None


def local_printer_bed_source(printer_model: str) -> tuple[str, str] | None:
    """Where the bed :func:`local_printer_build_volume` answers for
    *printer_model* came from, ``(kind, where)``, or ``None`` when no bed
    is stated for it.

    An override saved before beds carried a source is read from its notes:
    one written from a slicer file says so in its ``[source: ...]`` tag, one
    read off the printer opens with the configuration's own label
    (:data:`kiln.machine_limits.SOURCE_LABEL`), and anything else is a bed
    its owner stated.
    """
    if local_printer_build_volume(printer_model) is None:
        return None
    override = _local_override_cache[_normalize(printer_model or "")]
    if override.bed_source is not None:
        return override.bed_source
    from kiln.machine_limits import SOURCE_LABEL

    notes = override.notes or ""
    if notes.startswith(f"[source: {BED_FROM_SLICER_FILE}]"):
        return BED_FROM_SLICER_FILE, ""
    if notes.startswith(SOURCE_LABEL):
        return BED_FROM_PRINTER, ""
    return BED_FROM_OWNER, ""


def set_local_printer_bed(printer_model: str, build_volume: Any, *, kind: str, where: str = "") -> None:
    """Record the bed of a printer outside Kiln's catalog on THIS machine.

    The bed and where it came from, ``kind`` (:data:`BED_SOURCE_KINDS`) and
    ``where`` (the page, file or configuration line).  An override already
    saved for the printer keeps every limit it holds and gets this bed; a
    printer with none is saved under the generic floor's limits, which no
    person needs to confirm.  The caller has settled that the printer is not
    in the catalog and that whoever had to confirm the bed did.

    :raises ValueError: an admin-locked profile, an unknown kind, or a bed
        that is not three positive numbers.
    """
    if kind not in BED_SOURCE_KINDS:
        raise ValueError(f"bed source must be one of {', '.join(BED_SOURCE_KINDS)}, got {kind!r}")
    try:
        bed = [float(side) for side in build_volume]
    except (TypeError, ValueError):
        raise ValueError("build_volume must be a list of 3 numbers [X, Y, Z]") from None
    if len(bed) != 3 or min(bed) <= 0:
        raise ValueError("build_volume must be a list of 3 positive numbers [X, Y, Z]")
    _load()
    _load_local_overrides()
    _load_locks()
    normalized = _normalize(printer_model)
    if normalized in _locked_profiles:
        raise ValueError(
            f"Safety profile '{printer_model}' is admin-locked. "
            f"An admin must unlock it before modifications are allowed."
        )
    source = (kind, str(where or "").strip())
    existing = _local_override_cache.get(normalized)
    if existing is not None:
        stated = tuple(dict.fromkeys((*existing.owner_supplied, "build_volume")))
        _local_override_cache[normalized] = _dc_replace(
            existing, build_volume=bed, bed_source=source, owner_supplied=stated,
        )
        _save_local_overrides()
        logger.info("Recorded the bed of local printer override '%s' (%s)", normalized, kind)
        return
    generic = get_profile("default")
    set_local_printer_override(
        normalized,
        {
            "display_name": printer_model,
            "max_hotend_temp": generic.max_hotend_temp,
            "max_bed_temp": generic.max_bed_temp,
            "max_feedrate": generic.max_feedrate,
            "build_volume": bed,
            "notes": (
                f"Set up on this machine for its bed ({kind.replace('_', ' ')}); the temperature and "
                "speed limits are Kiln's generic ones."
            ),
        },
        bed_source=source,
    )


def list_local_printer_overrides() -> list[str]:
    """Return model names overridden on this machine."""
    _load_local_overrides()
    return sorted(_local_override_cache.keys())


#: Legacy name — see :data:`add_community_profile`.
list_community_profiles = list_local_printer_overrides


# ---------------------------------------------------------------------------
# Hardware variant selection
# ---------------------------------------------------------------------------


def list_printer_variants(printer_model: str) -> dict[str, Any]:
    """Describe the curated hardware variants available for a printer.

    The "what can I select" side of :func:`select_printer_variant`.  Returns
    the as-shipped limits alongside each curated variant's, so an operator
    can see what selecting one would actually change before they select it.

    A machine with no curated variants returns an empty ``variants`` map,
    which is the honest answer: Kiln has not vetted a modified configuration
    for it, and no amount of asking will produce one.
    """
    _load()
    _load_local_overrides()
    base = _curated_match([_normalize(printer_model)])
    if base is None:
        return {
            "printer": printer_model,
            "known": False,
            "selected": None,
            "as_shipped": None,
            "variants": {},
        }

    variants: dict[str, Any] = {}
    for vid in sorted(_variant_data.get(base.id, {})):
        resolved = _resolve_variant(base, vid)
        spec = _variant_data[base.id][vid]
        variants[vid] = {
            "display_name": resolved.display_name,
            "max_hotend_temp": resolved.max_hotend_temp,
            "max_bed_temp": resolved.max_bed_temp,
            "max_chamber_temp": resolved.max_chamber_temp,
            "max_volumetric_flow": resolved.max_volumetric_flow,
            "description": spec.get("description", ""),
            "requires": list(spec.get("requires", [])),
        }

    return {
        "printer": base.id,
        "known": True,
        "selected": _selected_variant(base.id),
        "as_shipped": {
            "display_name": base.display_name,
            "max_hotend_temp": base.max_hotend_temp,
            "max_bed_temp": base.max_bed_temp,
            "max_chamber_temp": base.max_chamber_temp,
            "max_volumetric_flow": base.max_volumetric_flow,
        },
        "variants": variants,
    }


def select_printer_variant(printer_model: str, variant_id: str | None) -> dict[str, Any]:
    """Declare which curated hardware variant this machine actually is.

    The whole point of this function is what it does NOT accept: a number.
    An operator who has fitted an all-metal hotend says WHICH ONE, and Kiln
    supplies the ceiling from curated, sourced data.  There is no argument
    here through which a caller can raise a limit to a value of their own
    choosing, which is why the old ``hardware_modified`` escape could be
    deleted rather than merely discouraged.

    The declaration is a statement about one person's machine.  It is stored
    locally, is never uploaded or pooled, and is not loaded at all on the
    hosted multi-tenant deploy, where "this machine" has no single owner.

    Pass ``variant_id=None`` to go back to the as-shipped profile.

    :raises ValueError: If the printer is unknown to the curated database, or
        the variant is not one Kiln curates for it.  Refusing is safe here —
        this is a declaration path, not the enforcement path, and the
        conservative as-shipped ceiling stays in force either way.
    """
    _load()
    _load_local_overrides()

    base = _curated_match([_normalize(printer_model)])
    if base is None:
        raise ValueError(
            f"Unknown printer '{printer_model}' — no curated profile to take a "
            f"variant. Use set_local_printer_override() for a machine Kiln "
            f"does not know."
        )

    if variant_id is None:
        removed = _variant_selections.pop(base.id, None)
        _variant_selections.pop(_normalize(printer_model), None)
        _save_local_overrides()
        logger.info("Cleared hardware variant for '%s' (was %r)", base.id, removed)
        return {"printer": base.id, "variant": None, "cleared": removed}

    available = _variant_data.get(base.id, {})
    if variant_id not in available:
        raise ValueError(
            f"'{variant_id}' is not a curated variant of '{base.id}'. "
            f"Available: {', '.join(sorted(available)) or '(none)'}. "
            f"Kiln only enforces limits it has verified, so a variant has to "
            f"exist in the curated database before it can be selected."
        )

    _variant_selections[base.id] = variant_id
    _save_local_overrides()
    resolved = _resolve_variant(base, variant_id)
    logger.info(
        "Printer '%s' declared as variant '%s' (hotend ceiling %.0fC, was %.0fC)",
        base.id,
        variant_id,
        resolved.max_hotend_temp,
        base.max_hotend_temp,
    )
    return {
        "printer": base.id,
        "variant": variant_id,
        "resolved": profile_to_dict(resolved),
    }


def get_selected_variants() -> dict[str, str]:
    """Return ``{printer_id: variant_id}`` for this machine's declarations."""
    _load_local_overrides()
    return dict(_variant_selections)


# ---------------------------------------------------------------------------
# Lockable safety profiles (Enterprise)
# ---------------------------------------------------------------------------


def lock_safety_profile(printer_model: str) -> bool:
    """Lock a safety profile so agents cannot modify its limits.

    When locked, calls to ``add_community_profile`` for this model
    are rejected. Only an admin can unlock.

    Args:
        printer_model: Profile identifier to lock.

    Returns:
        ``True`` if the profile was locked (or was already locked).
    """
    _load_locks()
    normalized = printer_model.lower().replace("-", "_").strip()
    _locked_profiles.add(normalized)
    _save_locks()
    logger.info("Locked safety profile '%s'", normalized)
    return True


def unlock_safety_profile(printer_model: str) -> bool:
    """Unlock a previously locked safety profile.

    Args:
        printer_model: Profile identifier to unlock.

    Returns:
        ``True`` if the profile was unlocked, ``False`` if it wasn't locked.
    """
    _load_locks()
    normalized = printer_model.lower().replace("-", "_").strip()
    if normalized not in _locked_profiles:
        return False
    _locked_profiles.discard(normalized)
    _save_locks()
    logger.info("Unlocked safety profile '%s'", normalized)
    return True


def is_profile_locked(printer_model: str) -> bool:
    """Check whether a safety profile is admin-locked.

    Args:
        printer_model: Profile identifier.

    Returns:
        ``True`` if the profile is locked.
    """
    _load_locks()
    normalized = printer_model.lower().replace("-", "_").strip()
    return normalized in _locked_profiles


def list_locked_profiles() -> list[str]:
    """Return all admin-locked profile IDs."""
    _load_locks()
    return sorted(_locked_profiles)
