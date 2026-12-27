"""Slicer profiles for per-printer G-code generation.

The bundled ``slicer_profiles.json`` is a ROSTER: each
printer's row carries its name, and the tuned PrusaSlicer/OrcaSlicer
settings a printer slices with are its catalog record's ``slicer`` block
(kiln-pro's, https://kiln3d.com), fetched ONE printer at a time through
:mod:`kiln._pro_catalog_bridge` the first time a door asks and parsed into
this module's cache -- the same way :mod:`kiln.safety_profiles` takes a
printer's limits.  The generic ``default`` profile and the multi-material
add-on table stay bundled whole.  The settings are written to a temporary
``.ini`` file at slicing time, so agents never need to supply or manage
external profile files.

A roster printer whose record is not in hand (a signed-out install, a first
setup offline) slices with the generic profile on its own RATED bed (the
roster's ``rated_build_volume_mm``, via :func:`_ensure_bed`), and the
``.ini`` says so on its origin line (:class:`ProfileOrigin.standing_in_for`),
so no door mistakes the generic numbers for that machine's.

Usage::

    from kiln.slicer_profiles import resolve_slicer_profile, list_slicer_profiles

    ini_path = resolve_slicer_profile("ender3")   # writes temp .ini
    result = slice_file("model.stl", profile=ini_path)

    profiles = list_slicer_profiles()              # ["default", "ender3", ...]
"""

from __future__ import annotations

import atexit
import json
import logging
import math
import os
import re
import tempfile
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DATA_FILE = Path(__file__).resolve().parent / "data" / "slicer_profiles.json"

# Reuse temp files per printer_id so we don't leak thousands of files.
# Keyed with the folder the files are written under (see _write_profile),
# so a cached path is only ever handed back inside the folder it was
# written for.
_temp_cache: dict[str, str] = {}

#: Folders this process wrote profiles into, removed at exit.
_profile_dirs: list[str] = []


def _cache_key(key: str) -> str:
    """*key* scoped to the folder profiles are written under right now."""
    from kiln.output_paths import kiln_temp_dir

    return f"{kiln_temp_dir()}\0{key}"


def _write_profile(content: str, *, prefix: str) -> str:
    """Write a slicer profile into a fresh folder of its own and return the
    file's path.

    The folder is made by ``tempfile`` with a random name inside
    :func:`kiln.output_paths.kiln_temp_dir`: the request's own folder on the
    shared server, the machine's temp folder elsewhere.  Never a folder with
    a fixed name, which anything else on the machine could make first.
    Every folder written here is removed when this process exits.
    """
    from kiln.output_paths import kiln_temp_dir

    folder = tempfile.mkdtemp(prefix="kiln_slicer_", dir=kiln_temp_dir())
    _profile_dirs.append(folder)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=folder, prefix=prefix, suffix=".ini", delete=False,
    ) as fh:
        fh.write(content)
        return fh.name


def _remove_profile_dirs() -> None:
    """Remove every folder :func:`_write_profile` made in this process."""
    import shutil

    while _profile_dirs:
        shutil.rmtree(_profile_dirs.pop(), ignore_errors=True)
    _temp_cache.clear()


atexit.register(_remove_profile_dirs)


class UnsafeSettingError(ValueError):
    """A slicer setting whose key or value holds a line break or another
    control character, refused before any profile file is written."""


class ProgramSettingError(UnsafeSettingError):
    """A slicer setting that makes the slicer run a program on this
    computer, refused at every writer."""


class UnreadableNumberError(UnsafeSettingError):
    """A setting Kiln checks against the printer's limits whose value it
    cannot read as a number, refused rather than handed to the slicer
    unjudged."""


class SettingNameError(UnsafeSettingError):
    """A slicer setting whose key is not the shape of a setting name
    (:data:`SETTING_NAME`), refused at every writer: a profile file is one
    ``name = value`` per line, so a key that is not a name is a line nobody
    stated."""


#: What a slicer setting's name looks like: a lowercase letter, then
#: letters, digits and underscores.  Any other name is refused, so a name
#: cannot carry a value, a second setting, or a key the temperature check
#: would not look up.
SETTING_NAME = re.compile(r"[a-z][A-Za-z0-9_]*")

#: Settings that make the slicer run a program after slicing.  PrusaSlicer,
#: OrcaSlicer and Bambu Studio all spell it ``post_process``; a key ending
#: in ``_script`` / ``_command`` is read as the same kind of thing.
_PROGRAM_SETTINGS: frozenset[str] = frozenset({"post_process"})
_PROGRAM_SETTING_SHAPE = re.compile(r"(?:^|_)(?:scripts?|commands?)$")


def runs_a_program(name: str) -> bool:
    """Whether the setting *name* makes the slicer run a program on this
    computer: ``post_process``, or any ``*_script`` / ``*_command`` key."""
    return name in _PROGRAM_SETTINGS or bool(_PROGRAM_SETTING_SHAPE.search(name))

#: Orca's build plates, each with its own temperature keys.
ORCA_PLATE_TYPES: tuple[str, ...] = ("cool_plate", "eng_plate", "hot_plate", "textured_plate")

#: Build plates OrcaSlicer and Bambu Studio also carry a temperature for,
#: which Kiln judges and writes only as the maker's 0 for a filament the
#: maker rules off them (:func:`kiln.slicer_orca.plate_temperatures`).
_JUDGED_ONLY_PLATE_TYPES: tuple[str, ...] = ("supertack_plate", "textured_cool_plate")

#: Every setting that commands a heater, by the heater, in the spelling
#: the checks read: PrusaSlicer's where it has the key (an Orca spelling is
#: moved under it at the door -- ``nozzle_temperature`` is judged as
#: ``temperature``), OrcaSlicer's and Bambu Studio's own where only they
#: have it.  Every key with ``temp`` in its name is sorted into a heater
#: it commands, a heater it does not, or not a temperature:
#:
#: * hotend: ``temperature`` / ``first_layer_temperature`` (every slicer),
#:   ``idle_temperature`` (the ooze-prevention standby heat; PrusaSlicer
#:   and Orca), and Bambu Studio's heat during a flush and on the prime
#:   tower (``filament_flush_temp``, ``filament_flush_temp_fast``,
#:   ``filament_tower_interface_print_temp``);
#: * bed: ``bed_temperature`` / ``first_layer_bed_temperature``, Orca's and
#:   Bambu Studio's per-plate twins (``<plate>_temp``,
#:   ``<plate>_temp_initial_layer``) and ``bed_temperature_initial_layer``;
#: * chamber: ``chamber_temperature`` / ``chamber_minimal_temperature``
#:   (PrusaSlicer) and ``chamber_temperatures`` (Orca, Bambu Studio).
#:
#: ``standby_temperature_delta`` is a hotend command stated RELATIVE to the
#: hotend temperature (every slicer has it) and is judged as that sum
#: (:func:`validate_profile_for_printer`).  Not heater commands, so not
#: judged: the ranges a filament is rated for
#: (``nozzle_temperature_range_low`` / ``_high``, ``temperature_vitrification``),
#: the drying and pre-cooling targets (``filament_dev_*``,
#: ``filament_pre_cooling_temperature``, ``filament_preheat_temperature_delta``),
#: the switches (``activate_chamber_temp_control`` and kin), the templates
#: that merely contain the word, and ``filament_toolchange_temp``, which
#: two vendor bundles still state and no slicer's option list has.
HEATER_KEYS: dict[str, tuple[str, ...]] = {
    "hotend": (
        "temperature", "first_layer_temperature", "idle_temperature",
        "filament_flush_temp", "filament_flush_temp_fast", "filament_tower_interface_print_temp",
    ),
    "bed": (
        "bed_temperature", "first_layer_bed_temperature", "bed_temperature_initial_layer",
        *(f"{plate}_temp" for plate in (*ORCA_PLATE_TYPES, *_JUDGED_ONLY_PLATE_TYPES)),
        *(f"{plate}_temp_initial_layer" for plate in (*ORCA_PLATE_TYPES, *_JUDGED_ONLY_PLATE_TYPES)),
    ),
    "chamber": ("chamber_temperature", "chamber_minimal_temperature", "chamber_temperatures"),
}

#: The standby heat, stated as a difference from ``temperature``.
STANDBY_DELTA_KEY = "standby_temperature_delta"

#: Every setting the temperature check reads: a door that took one of
#: these checks the file it is about to slice against the target machine.
TEMPERATURE_KEYS: frozenset[str] = frozenset(
    {key for keys in HEATER_KEYS.values() for key in keys} | {STANDBY_DELTA_KEY}
)

#: What a number looks like to every slicer Kiln writes for: ASCII digits,
#: an optional decimal point with digits after it, an optional leading
#: minus.  Any other form is refused, so a number the rule admits is one
#: every slicer reads as the number Kiln judged.
_PLAIN_NUMBER = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")

#: Settings a slice is judged or clamped by -- the temperature check and
#: the start floor, the speed and flow derivations, the estimate's motion
#: limits -- and that may carry one number per extruder, filament or
#: motion mode (``210,210``).  A value here that Kiln cannot read as a
#: number is refused, never dropped: an unread temperature is a slice the
#: check never saw.
_JUDGED_PER_SLOT: frozenset[str] = frozenset(
    {
        *TEMPERATURE_KEYS,
        "machine_max_acceleration_e", "machine_max_acceleration_extruding",
        "machine_max_acceleration_retracting", "machine_max_acceleration_travel",
        "machine_max_acceleration_x", "machine_max_acceleration_y", "machine_max_acceleration_z",
        "machine_max_feedrate_e", "machine_max_feedrate_x", "machine_max_feedrate_y", "machine_max_feedrate_z",
        "machine_max_jerk_e", "machine_max_jerk_x", "machine_max_jerk_y", "machine_max_jerk_z",
        "machine_min_extruding_rate", "machine_min_travel_rate",
        # A filament setting: Kiln's multi-filament writer states one per
        # slot (``3.2,3.2,3.2,3.2``).
        "filament_max_volumetric_speed",
    }
)

#: Speeds: one number, or a percentage of the speed PrusaSlicer documents
#: as that key's base.
_JUDGED_SPEEDS: frozenset[str] = frozenset(
    {
        "perimeter_speed", "external_perimeter_speed", "small_perimeter_speed",
        "infill_speed", "solid_infill_speed", "top_solid_infill_speed", "gap_fill_speed",
        "bridge_speed", "support_material_speed", "support_material_interface_speed",
        "first_layer_speed", "first_layer_speed_over_raft", "travel_speed", "max_print_speed",
        "ironing_speed",
    }
)

#: One number: the accelerations written into the print, and the print's
#: flow ceiling.
_JUDGED_SCALAR: frozenset[str] = frozenset(
    {
        "default_acceleration", "perimeter_acceleration", "external_perimeter_acceleration",
        "infill_acceleration", "solid_infill_acceleration", "top_solid_infill_acceleration",
        "first_layer_acceleration", "first_layer_acceleration_over_raft", "bridge_acceleration",
        "travel_acceleration", "travel_short_distance_acceleration", "wipe_tower_acceleration",
        "max_volumetric_speed",
    }
)


#: Settings PrusaSlicer lets a profile leave unset per extruder by writing
#: ``nil`` in that slot: ``idle_temperature=nil`` means no standby heat of
#: its own (the standby delta applies), and vendor profiles carry it.  A
#: ``nil`` slot heats nothing, so there is nothing in it to check.
NULLABLE_KEYS: frozenset[str] = frozenset({"idle_temperature"})


def judged_numbers(
    raw: Any, *, per_slot: bool = False, whole: bool = False, nullable: bool = False
) -> list[float] | None:
    """The numbers a judged setting's value states, or ``None`` when any
    part of it is not a plain number (:data:`_PLAIN_NUMBER`, the form every
    slicer reads as the number Kiln judges; spaces and tabs around it are
    forgiven, as the slicers forgive them).  *per_slot* reads a list, one
    number per extruder, filament or motion mode, separated by commas (or
    the semicolons Kiln's own multi-extruder writer uses); an empty item
    (``330,``) is not a number.  *whole* reads each number as whole
    degrees, the fraction dropped, so what is judged is what the G-code
    carries.  *nullable* lets a slot
    say ``nil`` (:data:`NULLABLE_KEYS`): it is skipped, not judged."""
    text = str(raw).strip(" \t")
    pieces = re.split(r"[,;]", text) if per_slot else [text]
    numbers: list[float] = []
    for piece in pieces:
        piece = piece.strip(" \t")
        if nullable and piece == "nil":
            continue
        if not _PLAIN_NUMBER.fullmatch(piece):
            return None
        value = float(piece)
        numbers.append(float(math.trunc(value)) if whole else value)
    return numbers


def heater_numbers(raw: Any, *, nullable: bool = False) -> list[float] | None:
    """A temperature setting's value as the slicers heat to it: one whole
    number per slot (:func:`judged_numbers` with ``per_slot`` and
    ``whole``), or ``None`` when it is not a plain number."""
    return judged_numbers(raw, per_slot=True, whole=True, nullable=nullable)


#: How a number is written, for the refusal.
_NUMBER_FORM = "digits, with a decimal point and digits after it if needed, and a leading minus if needed"


def refuse_unreadable_numbers(settings: Mapping[str, Any]) -> None:
    """Raise :class:`UnreadableNumberError` for any judged setting in
    *settings* whose value Kiln cannot read as a number.  Called at the
    override door (:func:`one_spelling`), after an Orca spelling has been
    moved under its PrusaSlicer name, so the check reads the keys the
    checks read.  A value is judged by its own key, as written -- never
    trimmed or otherwise normalized, so a key that is not a setting name
    is refused by :func:`refuse_unsafe_settings` and never slips past
    here as the name it resembles: a setting Kiln does not check is
    passed to the slicer as written."""
    for key, value in settings.items():
        name = str(key)
        if name in _JUDGED_PER_SLOT:
            readable = judged_numbers(value, per_slot=True, nullable=name in NULLABLE_KEYS) is not None
            form = f"a plain number ({_NUMBER_FORM}), or one per extruder separated by commas"
            if name in NULLABLE_KEYS:
                form += ", or nil to leave it unset"
        elif name in _JUDGED_SPEEDS:
            text = str(value).strip(" \t")
            readable = judged_numbers(text[:-1] if text.endswith("%") else text) is not None
            form = f"a plain number in mm/s ({_NUMBER_FORM}), or a percentage"
        elif name in _JUDGED_SCALAR:
            readable = judged_numbers(value) is not None
            form = f"a plain number ({_NUMBER_FORM})"
        else:
            continue
        if not readable:
            raise UnreadableNumberError(
                f"The slicer setting {name!r} has the value {str(value)!r}, which Kiln cannot read as "
                f"a number, so it was refused and nothing was sliced. Kiln checks {name!r} against the "
                f"printer's limits before slicing; write it as {form}."
            )


def _line_boundaries() -> frozenset[str]:
    """Every character :meth:`str.splitlines` ends a line at, found by
    asking it: one string of every code point, split once, and the last
    character of each piece is a boundary.  Derived rather than listed,
    because the list is longer than the two everyone names (``\\n`` and
    ``\\r``): the three ASCII separators ``\\x1c``-``\\x1e``, ``\\x0b``,
    ``\\x0c``, and the three Unicode ones (``\\x85``, ``\\u2028``,
    ``\\u2029``), and a guard that knew only the ASCII control range let a
    value carrying ``\\u2028`` through to a reader that split on it."""
    pieces = "".join(map(chr, range(0x110000))).splitlines(keepends=True)
    return frozenset(piece[-1] for piece in pieces[:-1])


#: Every character a line can end at, for any reader Kiln's profile files
#: meet (:func:`_line_boundaries`).
LINE_BOUNDARIES: frozenset[str] = _line_boundaries()

#: A line break -- any character a reader could end a line at -- or any
#: other control character.  A profile file is one ``key = value`` per line,
#: so a line break inside a value would end it and start a setting nobody
#: stated; G-code values say a line break as the two characters ``\n``,
#: which PrusaSlicer reads as one.
_CONTROL_CHARACTER = re.compile(
    "[\\x00-\\x1f\\x7f" + "".join(re.escape(c) for c in sorted(LINE_BOUNDARIES)) + "]"
)


def refuse_unsafe_settings(settings: Mapping[str, Any]) -> None:
    """Raise :class:`UnsafeSettingError` when any key of *settings* is not
    the shape of a setting name (:class:`SettingNameError`,
    :data:`SETTING_NAME`: a key is read exactly as given, never trimmed),
    when any key or value holds a line break (any character in
    :data:`LINE_BOUNDARIES`) or another control character, or when a key
    makes the slicer run a program on this computer
    (:class:`ProgramSettingError`: ``post_process`` in every slicer, and
    any ``*_script`` / ``*_command`` key).  Every profile file Kiln writes
    for a slicer passes here first."""
    for key, value in settings.items():
        name = str(key)
        # The line break first: it is the more exact reason for a key that
        # holds one, and the only reason a value can be refused.
        for part, what in ((name, "name"), (str(value), "value")):
            found = _CONTROL_CHARACTER.search(part)
            if found:
                raise UnsafeSettingError(
                    f"The slicer setting {name!r} has a {what} holding a line break or "
                    f"another control character ({found.group()!r}), so it was refused and nothing was "
                    "sliced. A setting is one line; write a G-code line break as \\n."
                )
        if not SETTING_NAME.fullmatch(name):
            raise SettingNameError(
                f"The slicer setting {name!r} is not the name of a setting, so it was refused and "
                "nothing was sliced. A setting's name is a lowercase letter followed by letters, "
                "digits and underscores (temperature, `first_layer_bed_temperature`), with no spaces "
                "around it and the value given separately."
            )
        if runs_a_program(name):
            raise ProgramSettingError(
                f"The slicer setting {name!r} makes the slicer run a program on this computer after "
                "slicing, so it was refused and nothing was sliced. Kiln hands a slicer settings for "
                "the print only, never a program to run."
            )


def one_spelling(overrides: Mapping[str, Any] | None) -> dict[str, str] | None:
    """*overrides* with every key in Orca's spelling moved under its
    PrusaSlicer twin (:func:`kiln.slicer_orca.in_prusaslicer_spelling`), at
    every writer, so a profile never carries one setting under two names:
    the temperature check, the safety ceiling, the start routine, the
    material layer (which leaves a STATED key alone, and looks for it by
    PrusaSlicer's name) and the slicer then all read one value.  The same
    setting stated both ways with two values is refused
    (:class:`kiln.slicer_orca.SpellingConflict`, an
    :class:`UnsafeSettingError`), and so is a judged setting whose value is
    not a plain number (:func:`refuse_unreadable_numbers`), read under the
    name the checks read.  ``None`` and ``{}`` are returned as they are."""
    if not overrides:
        return None if overrides is None else {}
    from kiln.slicer_orca import in_prusaslicer_spelling

    refuse_unsafe_settings(overrides)
    spelled = in_prusaslicer_spelling({str(k): str(v) for k, v in overrides.items()})
    refuse_unreadable_numbers(spelled)
    return spelled


def profile_lines(text: str) -> list[str]:
    """*text*, a profile file's, as its lines: split on ``\\n`` alone, a
    ``\\r`` before it dropped, and no empty line made of the file's final
    newline.  Never :meth:`str.splitlines`, which also ends a line at
    ``\\x85``, ``\\u2028`` and the rest of :data:`LINE_BOUNDARIES`: a value
    the slicer reads as one line must be one line here too, or a copy of
    the file carries a setting the original did not."""
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    if lines and lines[-1] == "" and text.endswith("\n"):
        lines.pop()
    return lines


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlicerProfile:
    """A printer-specific slicer configuration.

    Attributes:
        id: Short identifier (e.g. ``"ender3"``, ``"bambu_x1c"``).
        display_name: Human-readable printer name.
        slicer: Recommended slicer (``"prusaslicer"`` or ``"orcaslicer"``).
        notes: Guidance about the profile.
        settings: INI key-value pairs suitable for ``--load``.
        tier: Minimum license tier required (``"free"`` or ``"pro"``).
    """

    id: str
    display_name: str
    slicer: str
    notes: str
    settings: dict[str, str]
    tier: str = "free"


# Profile IDs available on the free tier.  Everything else requires PRO.
_FREE_PROFILES: frozenset[str] = frozenset(
    {
        "default",
        "ender3",
        "prusa_mk3s",
        "klipper_generic",
    }
)


# ---------------------------------------------------------------------------
# Singleton cache
# ---------------------------------------------------------------------------

#: The profiles this process HOLDS, by id: the bundled full rows (the generic
#: profile; a fixture's rows) and every record block a door has fetched.
_cache: dict[str, SlicerProfile] = {}
#: The raw row behind each held profile (``display_name``, ``slicer``,
#: ``notes``, ``settings``, ``tool_change``), for the readers that want the
#: tool-change record rather than a :class:`SlicerProfile`.
_raw_rows: dict[str, dict[str, Any]] = {}
#: The roster: ``{id: display_name}`` for every printer the bundled file
#: lists, whether or not its profile is in hand.
_roster: dict[str, str] = {}
#: ``{id: nozzles}`` for each bundled row that states more than one nozzle,
#: read when no nozzle record is in hand (:func:`prints_with_several_nozzles`).
_nozzle_counts: dict[str, int] = {}
#: ``{id: filaments}`` for each bundled row that states how many filaments the
#: model prints in one job by itself, read when the printer's record states
#: none (:func:`stated_feeds`).
_feeds: dict[str, int] = {}
_loaded: bool = False


def _tier_of(key: str) -> str:
    return "free" if key in _FREE_PROFILES else "pro"


def _parse_profile(key: str, data: dict[str, Any]) -> SlicerProfile:
    return SlicerProfile(
        id=key,
        display_name=str(data.get("display_name") or key),
        slicer=str(data.get("slicer") or "prusaslicer"),
        notes=str(data.get("notes") or ""),
        settings={str(k): str(v) for k, v in dict(data.get("settings") or {}).items()},
        tier=_tier_of(key),
    )


def _load() -> None:
    global _loaded
    if _loaded:
        return

    try:
        raw = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError) as exc:
        logger.error("Failed to load slicer profiles: %s", exc)
        _loaded = True
        return

    for key, data in raw.items():
        if key.startswith("_") or not isinstance(data, dict):
            continue
        count = data.get("nozzle_count")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 2:
            _nozzle_counts[key] = count
        feeds = data.get("feeds")
        if isinstance(feeds, int) and not isinstance(feeds, bool) and feeds >= 2:
            _feeds[key] = feeds
        if "settings" not in data:
            # A roster row: the printer exists and has a name; its profile
            # is fetched per printer.  Never a profile.
            _roster[key] = str(data.get("display_name") or key)
            continue
        try:
            _cache[key] = _parse_profile(key, data)
            _raw_rows[key] = dict(data)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Skipping malformed slicer profile '%s': %s", key, exc)

    _loaded = True
    logger.debug(
        "Loaded %d slicer profiles and a roster of %d from %s", len(_cache), len(_roster), _DATA_FILE,
    )


def _reset() -> None:
    """Drop every held profile and the roster (tests, and a deliberate reload)."""
    global _loaded
    _cache.clear()
    _raw_rows.clear()
    _roster.clear()
    _nozzle_counts.clear()
    _feeds.clear()
    _temp_cache.clear()
    _loaded = False


def _catalog_here() -> bool:
    try:
        from kiln.printer_intelligence import catalog_here

        return catalog_here()
    except Exception:  # noqa: BLE001
        return False


def _fetch_profile(spelling: str) -> SlicerProfile | None:
    """The catalog's profile for *spelling*, parsed into ``_cache``, or
    ``None`` when the catalog has no row for it or nothing answered.

    One resolver for every per-printer block
    (:func:`kiln.printer_intelligence.catalog_block`): the slicer profile
    lands under the same id the spec sheet and the ceilings did.
    """
    if not spelling or spelling == "default":
        return None
    try:
        from kiln.printer_intelligence import catalog_block

        found = catalog_block(spelling, "slicer")
    except Exception:  # noqa: BLE001 -- the bridge never raises; a lookup never fails for it
        logger.debug("slicer profile not fetched", exc_info=True)
        return None
    if found is None:
        return None
    key, block = found
    held = _cache.get(key)
    if held is not None:
        return held
    try:
        profile = _parse_profile(key, block)
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("Skipping malformed served slicer profile '%s': %s", key, exc)
        return None
    _cache[key] = profile
    _raw_rows[key] = dict(block)
    _roster.setdefault(key, profile.display_name)
    return profile


# ---------------------------------------------------------------------------
# Profile invariants
# ---------------------------------------------------------------------------

# The reset PrusaSlicer requires in layer_gcode for a relative-E profile,
# and the form Kiln writes to satisfy it.
_E_RESET = "G92 E0"
_E_RESET_NEEDLE = "g92e0"


def ensure_layer_e_reset(settings: dict[str, str]) -> None:
    """Give a relative-E profile the per-layer E reset, in place.

    PrusaSlicer refuses to slice a Marlin-flavor profile that uses relative
    extruder addressing without resetting E at every layer.  So every door
    that turns settings into an ``.ini`` gives such a profile a per-layer
    ``G92 E0`` when it declares no ``layer_gcode`` reset of its own.

    Absolute-E profiles are left alone: a per-layer ``G92 E0`` there resets
    the extruder counter mid-print, and the next absolute E value would
    extrude the whole layer's filament in one move.
    """
    if str(settings.get("use_relative_e_distances", "0")).strip() != "1":
        return

    existing = settings.get("layer_gcode", "")
    if _E_RESET_NEEDLE in "".join(existing.split()).lower():
        return

    # Prepend rather than replace, so a caller that set its own layer_gcode
    # (an M73 progress line, an M117 label) keeps it.  ``\n`` stays escaped:
    # PrusaSlicer reads a literal backslash-n in an INI value as a newline,
    # and a real one would end the key.
    settings["layer_gcode"] = f"{_E_RESET}\\n{existing}" if existing else _E_RESET


# The warm-up floor, written with literal temperatures so the same start
# sequence means the same thing to every slicer Kiln drives.
_START_FLOOR_BED = "M190 S{bed}"
_START_FLOOR_HOME = "G28"
_START_FLOOR_HOTEND = "M109 S{hotend}"


#: The printer setting that states the lines its firmware checks a file by,
#: written at the top of the print (a line break written ``\\n``).  Kiln's own
#: key: it is taken out before a slicer reads the settings.
FILE_CHECKS_KEY = "firmware_file_checks"
#: The one shape such a line may have: a check command and what it checks
#: for, a short name in quotes or a number.  Nothing else is ever written.
_FILE_CHECK_LINE = re.compile(r'M862\.[1-6] P ?(?:"[A-Za-z0-9 .]{1,24}"|[0-9]{1,4}(?:\.[0-9]{1,3})?)')
_MOST_FILE_CHECKS = 4


def file_checks(stated: Any) -> list[str]:
    """The firmware's file-check lines in *stated* (the
    :data:`FILE_CHECKS_KEY` setting), each of the one shape allowed; ``[]``
    when any line is anything else, or there are too many."""
    lines = [line.strip() for line in str(stated or "").replace("\\n", "\n").split("\n") if line.strip()]
    if not lines or len(lines) > _MOST_FILE_CHECKS or not all(_FILE_CHECK_LINE.fullmatch(line) for line in lines):
        return []
    return lines


def split_file_checks(start_gcode: Any) -> tuple[list[str], str]:
    """``(checks, rest)``: the file-check lines a start routine opens with
    and the routine after them, as :func:`with_file_checks` joined them."""
    lines = str(start_gcode or "").split("\\n")
    checks: list[str] = []
    while lines and len(checks) < _MOST_FILE_CHECKS and _FILE_CHECK_LINE.fullmatch(lines[0].strip()):
        checks.append(lines.pop(0).strip())
    return checks, "\\n".join(lines)


def with_file_checks(checks: list[str], start_gcode: str) -> str:
    """*start_gcode* opened by the firmware's file-check *checks*."""
    return "\\n".join([*checks, start_gcode]) if checks else start_gcode


def _ensure_start_temperatures(settings: dict[str, str]) -> None:
    """Give a profile with no start routine the warm-up floor, in place.

    A profile that declares no ``start_gcode`` is given a floor that runs
    before any extrusion: ``M190`` (bed, wait), ``G28``, then ``M109``
    (hotend, wait).  ``G28`` is part of the floor because a stated
    ``start_gcode`` replaces the slicer's own homing.

    A profile that states a ``start_gcode``, including the empty string, is
    left alone; the Bambu profiles rely on this, because
    :mod:`kiln.printers.bambu_3mf` adds Bambu's own initialization
    afterwards.

    The floor does not heat a chamber, run a bed mesh, or purge; it
    guarantees a homed printer and a nozzle at temperature before the first
    extrusion.
    """
    # The lines this printer's firmware checks a file by open the floor; a
    # start routine the profile states itself is the author's, whole.
    checks = file_checks(settings.pop(FILE_CHECKS_KEY, ""))
    if "start_gcode" in settings:
        return
    floor = start_floor(settings)
    if floor is not None:
        settings["start_gcode"] = with_file_checks(checks, floor)


#: What a print ends with when nothing says otherwise: both heaters off, the
#: head sent off the part, the motors released.  ``\\n`` stays escaped, the
#: same rule :func:`start_floor` follows.
END_FLOOR = "M104 S0\\nM140 S0\\nG28 X0\\nM84"


def _ensure_heaters_off_at_the_end(settings: dict[str, str]) -> None:
    """Give a profile with no end routine :data:`END_FLOOR`, in place.

    A slicer handed no ``end_gcode`` writes one of its own that turns the
    nozzle off and leaves the bed heating.  A profile that states an end,
    including the empty string, is left alone, and so is one that states an
    empty start: its start and end are put around the print afterwards
    (:mod:`kiln.printers.bambu_3mf`).
    """
    if "end_gcode" not in settings and settings.get("start_gcode") != "":
        settings["end_gcode"] = END_FLOOR


def start_floor(settings: Mapping[str, str]) -> str | None:
    """The warm-up floor :func:`_ensure_start_temperatures` writes for *settings*.

    A pure function of the temperatures, so a later layer that changes them
    (a declared material, at the slicing chokepoint) can tell the floor from
    an author's own start block -- the floor is exactly this text -- and
    write it again at the new temperatures rather than leave the printer
    heating for the old material.  ``None`` when the settings do not name
    both temperatures.
    """
    bed = settings.get("first_layer_bed_temperature") or settings.get("bed_temperature")
    hotend = settings.get("first_layer_temperature") or settings.get("temperature")

    # Both or neither: a start_gcode that names one temperature and not the
    # other is a half-floor (a slicer may not add the missing heat-up, and
    # may drop its own automatic ``G28``), which is worse than none, so a
    # profile that does not name both temperatures is left to the slicer
    # entirely.
    if not (bed and hotend):
        return None

    lines = [
        _START_FLOOR_BED.format(bed=str(bed).strip()),
        _START_FLOOR_HOME,
        _START_FLOOR_HOTEND.format(hotend=str(hotend).strip()),
    ]

    # ``\n`` stays escaped: PrusaSlicer reads a literal backslash-n in an INI
    # value as a newline, and a real one would end the key.  Same rule the
    # E-reset follows.
    return "\\n".join(lines)


#: PrusaSlicer's documented base for each speed it accepts as a percentage:
#: ``"50%"`` is half of THIS key's speed.  Every other speed key is mm/s only.
_SPEED_PERCENT_BASE: dict[str, str] = {
    "external_perimeter_speed": "perimeter_speed",
    "small_perimeter_speed": "perimeter_speed",
    "solid_infill_speed": "infill_speed",
    "top_solid_infill_speed": "solid_infill_speed",
}

#: Gap fill and small perimeters (holes and bosses, radius 6.5 mm or less)
#: print at this share of the slower wall speed: both are short, tight moves
#: the slicer's own help says to keep slow.
_SHORT_MOVE_SHARE_OF_EXTERNAL = 0.5


def speed_mm_s(settings: Mapping[str, str], key: str) -> float | None:
    """The speed *settings* state for *key*, in mm/s, or ``None``.

    A percentage is read against the key PrusaSlicer documents as its base,
    so ``external_perimeter_speed = 50%`` is half the perimeter speed.
    ``None`` when the key is unstated, unreadable, zero (the slicer's
    "auto"), or a percentage of something unstated: a derivation needs a
    speed somebody chose.
    """
    raw = str(settings.get(key, "")).strip()
    if not raw:
        return None
    try:
        if raw.endswith("%"):
            base_key = _SPEED_PERCENT_BASE.get(key)
            base = speed_mm_s(settings, base_key) if base_key else None
            value = None if base is None else float(raw[:-1]) / 100.0 * base
        else:
            value = float(raw)
    except ValueError:
        return None
    return value if value is not None and value > 0 else None


def _speed_value(value: float) -> str:
    """A speed as an INI value: ``200``, ``67.5``."""
    return f"{round(value, 2):g}"


def _ensure_speed_coverage(settings: dict[str, str]) -> None:
    """Give every feature the profile's pace instead of the slicer's, in place.

    PrusaSlicer fills every speed it was not given from its own defaults,
    which are written into the G-code; Kiln states every speed so none falls
    through to them.  Each missing speed is derived from a speed the author
    did state, and never runs faster than that feature.  Flow is bounded
    separately, by :func:`_ensure_flow_ceiling`.

    A stated key is the author speaking and is never replaced -- an override
    wins, and so does a profile that states the slicer's own value on
    purpose.  A profile that states no anchor speed is left to the slicer:
    its defaults at least agree with each other.
    """
    perimeter = speed_mm_s(settings, "perimeter_speed")
    external = speed_mm_s(settings, "external_perimeter_speed")
    infill = speed_mm_s(settings, "infill_speed")

    if "solid_infill_speed" not in settings and perimeter and infill:
        settings["solid_infill_speed"] = _speed_value(min(perimeter, infill))
    solid = speed_mm_s(settings, "solid_infill_speed")

    if external:
        top = min(external, solid) if solid else external
        # The slower wall: a material or a caller that slows the inner walls
        # and leaves the outer one alone must not be outrun by a hole.
        slower_wall = min(external, perimeter) if perimeter else external
        short_move = slower_wall * _SHORT_MOVE_SHARE_OF_EXTERNAL
        settings.setdefault("top_solid_infill_speed", _speed_value(top))
        settings.setdefault("gap_fill_speed", _speed_value(short_move))
        settings.setdefault("small_perimeter_speed", _speed_value(short_move))


def _ensure_flow_ceiling(settings: dict[str, str], profile_id: str) -> None:
    """Hand the slicer the hotend's flow ceiling for *profile_id*, in place.

    A speed times a line's cross-section is a flow, and a hotend melts only
    so much plastic a second.  Kiln's safety profile states that ceiling for
    each printer, and Kiln states it to the slicer, so no speed -- stated,
    derived, or a caller's override at a thicker layer -- can ask for more
    flow than the printer's safety profile allows.  Where a profile and its
    ceiling disagree, the ceiling wins.

    Read through :func:`kiln.safety_profiles.get_profile`, the one door for
    printer limits, so a declared hotend variant or an owner's tightened
    ceiling is honored here as everywhere else.  A value the settings state
    -- a caller's override -- is theirs; a printer with no stated ceiling is
    left without one.
    """
    if "max_volumetric_speed" in settings:
        return
    from kiln.safety_profiles import get_profile

    try:
        ceiling = get_profile(profile_id).max_volumetric_flow
    except KeyError:
        return
    if ceiling:
        settings["max_volumetric_speed"] = f"{ceiling:g}"


#: Every acceleration a profile or a door can state for a role.
_ROLE_ACCELERATIONS: tuple[str, ...] = (
    "default_acceleration",
    "perimeter_acceleration",
    "external_perimeter_acceleration",
    "infill_acceleration",
    "solid_infill_acceleration",
    "top_solid_infill_acceleration",
    "first_layer_acceleration",
    "first_layer_acceleration_over_raft",
    "bridge_acceleration",
    "travel_acceleration",
    "travel_short_distance_acceleration",
    "wipe_tower_acceleration",
)

#: PrusaSlicer machine limit <- what the start sequence states.
_ESTIMATE_MOTION_KEYS: dict[str, str] = {
    "machine_max_acceleration_x": "max_accel_x",
    "machine_max_acceleration_y": "max_accel_y",
    "machine_max_feedrate_x": "max_feedrate_x",
    "machine_max_feedrate_y": "max_feedrate_y",
    "machine_max_jerk_x": "jerk_x",
    "machine_max_jerk_y": "jerk_y",
}


def _ensure_estimate_motion(settings: dict[str, str], profile_id: str) -> None:
    """Estimate at the acceleration the machine will really run, in place.

    The estimate is made at the acceleration set by the start sequence Kiln
    wraps the print in, which is the acceleration the printer runs.

    The limits come from :func:`kiln.printers.bambu_3mf.start_sequence_motion`,
    which reads the same sequence the wrap sends.  The working acceleration
    is raised to any role acceleration the settings state, because those
    are written into the print and the machine runs them.  A printer with no
    start sequence of its own is left at the slicer's default; so is a
    caller that states any limit of its own, and a profile that writes its
    limits into the G-code, where a number from here would reach the
    machine.
    """
    if str(settings.get("machine_limits_usage", "")).strip() == "emit_to_gcode":
        return
    stated = (
        "machine_max_acceleration_extruding",
        "machine_max_acceleration_travel",
        *_ESTIMATE_MOTION_KEYS,
    )
    if any(key in settings for key in stated):
        return
    from kiln.printers.bambu_3mf import start_sequence_motion

    nozzle = str(settings.get("nozzle_diameter", "0.4")).replace(";", ",").split(",")[0]
    motion = start_sequence_motion(profile_id, nozzle)
    if not motion:
        return

    def _limit(value: float) -> str:
        # PrusaSlicer reads machine limits as "normal,stealth".
        return f"{value:g},{value:g}"

    accel = motion.get("accel")
    if accel:
        for key in _ROLE_ACCELERATIONS:
            try:
                accel = max(accel, float(str(settings.get(key, "0")).strip() or 0))
            except ValueError:
                continue
        settings["machine_max_acceleration_extruding"] = _limit(accel)
        settings["machine_max_acceleration_travel"] = _limit(accel)
    for key, source in _ESTIMATE_MOTION_KEYS.items():
        if source in motion:
            settings[key] = _limit(motion[source])


def _ensure_acceleration_coverage(settings: dict[str, str], profile_id: str) -> None:
    """State the acceleration the print runs at, in place.

    Every slicer Kiln drives is handed the same accelerations.  A printer
    whose own start sequence sets one
    (:func:`kiln.printers.bambu_3mf.start_sequence_motion`) states it as
    the default, which is the one the estimate is made at.  A stated
    ``default_acceleration`` is kept, and so is every stated role.  A
    printer with no start sequence of its own states none, and keeps its
    own.
    """
    if "default_acceleration" in settings:
        return
    from kiln.printers.bambu_3mf import start_sequence_motion

    nozzle = str(settings.get("nozzle_diameter", "0.4")).replace(";", ",").split(",")[0]
    working = (start_sequence_motion(profile_id, nozzle) or {}).get("accel")
    if working:
        settings["default_acceleration"] = f"{working:g}"


def _ensure_bed(settings: dict[str, str], profile_id: str, printer_id: str) -> None:
    """Give the generic profile the bed of the printer it is standing in for.

    A printer with no tuned profile in hand slices with the generic one,
    which states no bed, so the slicer lays the part out for its own default
    bed whatever the machine's is.  The generic profile is given the bed
    every other door reads for *printer_id* -- a roster printer's rated bed
    on a signed-out install, or the bed its owner stated for a printer the
    roster does not list -- so the part is centered on the machine's own
    plate and the print-start gate judges the same edges the slicer drew
    for (a part sliced for the slicer's default bed can be refused at the
    gate for hanging off the real, smaller one).  A tuned
    profile's own bed is never touched.
    """
    if profile_id != "default" or "bed_shape" in settings:
        return
    from kiln.printers.bed_fit import printer_bed_volume

    volume = printer_bed_volume(printer_id)
    if volume is None:
        return
    x, y, z = (f"{side:g}" for side in volume)
    settings["bed_shape"] = f"0x0,{x}x0,{x}x{y},0x{y}"
    settings.setdefault("max_print_height", z)


#: The comment line a written profile carries its nozzle answer on.  A
#: comment, so both slicers ignore it and every profile derived from this
#: one (:func:`profile_with_overrides` copies its base line for line) still
#: carries it to :func:`nozzle_fit_of`.
_NOZZLE_FIT_MARK = "# kiln_nozzle_fit = "

#: Two nozzle sizes closer than this are one size.
_NOZZLE_SAME_MM = 0.005

#: The layer heights a slice states, each held inside the nozzle's window.
_LAYER_HEIGHT_KEYS: tuple[str, ...] = ("layer_height", "first_layer_height")

#: PrusaSlicer's first-layer line width when a profile states none: this
#: share of the first layer's HEIGHT, whatever the nozzle.
_SLICER_FIRST_LAYER_WIDTH_OF_HEIGHT = 2.0

#: First-layer settings a profile states for its own nozzle: the line width,
#: and how far that line's spread is pulled back.  Through another nozzle
#: neither number describes the line being laid, so a slice for that nozzle
#: uses the slicer's own (automatic width, no compensation).
_FIRST_LAYER_NOZZLE_TUNED: tuple[str, ...] = (
    "first_layer_extrusion_width",
    "elefant_foot_compensation",
)


def _numbers(raw: Any) -> list[float]:
    """Every number in a per-extruder value (``0.4`` / ``0.4,0.4`` / ``0.4;0.4``)."""
    out: list[float] = []
    for part in str(raw or "").replace(";", ",").split(","):
        try:
            out.append(float(part))
        except ValueError:
            continue
    return out


def _layer_window_mm(nozzle_mm: float) -> tuple[float, float]:
    """The thinnest and thickest layer *nozzle_mm* lays well, to 0.01 mm
    and rounded inward.  The ratios are the adaptive planner's own."""
    from kiln.adaptive_slicer import _MAX_LAYER_NOZZLE_RATIO, _MIN_LAYER_NOZZLE_RATIO

    low = math.ceil(nozzle_mm * _MIN_LAYER_NOZZLE_RATIO * 100 - 1e-9) / 100
    high = math.floor(nozzle_mm * _MAX_LAYER_NOZZLE_RATIO * 100 + 1e-9) / 100
    return low, high


def _fit_nozzle(
    settings: dict[str, str],
    profile_id: str,
    *,
    stated: Collection[str] = (),
    printer_name: str | None = None,
    profile_nozzle_mm: float | None = None,
    nozzles: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Slice for the nozzle that is fitted, in place, and say which.

    A bundled profile is written for its model's stock nozzle; a machine
    with another size fitted is sliced for the size fitted.  The size
    comes from :func:`kiln.assumed_nozzle.nozzle_for_profile` -- the nozzle
    on record for the machine, else the machine's own setting -- and only
    those two replace the profile's: a stock size or a default is the
    profile's own number said twice.

    What follows from the size, and nothing else:

    * ``nozzle_diameter`` -- every slot, when the profile's slots agree.
      Line widths are left on the slicer's automatic setting in every
      bundled profile, so they follow it.
    * the layer heights -- held inside the window the nozzle lays well
      (:func:`_layer_window_mm`); a 0.2 mm layer through a 0.2 mm nozzle
      is not a layer.
    * the first layer's line width -- no bundled profile states one; where
      the slicer's own would be narrower than the nozzle it is set to the
      slicer's automatic width, like every other line.
    * a first-layer line width or spread compensation the profile states
      (:data:`_FIRST_LAYER_NOZZLE_TUNED`) -- tuned for the profile's own
      nozzle (*profile_nozzle_mm*, before any caller override), so a slice
      through any other size uses the slicer's own for that size.
    * the flow ceiling -- unchanged (:func:`_ensure_flow_ceiling`), so a
      wider line slows down rather than asking the hotend for more.

    Speeds, retraction and cooling stay the profile's.  A key in *stated*
    is the caller speaking and is never replaced: a stated nozzle size is
    the answer, and a stated layer height outside the window is kept and
    named.  Returns what was done, for the reply; ``None`` for a profile
    that states no nozzle.

    What the owner stated on the same machine's nozzle record goes with
    it: the nozzle's material as ``nozzle_material``, and for a printer
    with a nozzle record (*nozzles*) each stated nozzle position as
    ``positions``; when every nozzle a slice uses was stated at one size
    (:func:`fitted_size_mm`), that is the size on record.
    """
    sizes = _numbers(settings.get("nozzle_diameter"))
    if not sizes:
        return None
    own = sizes[0]
    uniform = max(sizes) - min(sizes) <= _NOZZLE_SAME_MM
    from kiln.assumed_nozzle import AssumedNozzle, nozzle_for_profile, recorded_statement

    changed: dict[str, str] = {}
    if "nozzle_diameter" in stated:
        answer = AssumedNozzle(own, "stated", printer_name or None)
        said_on_record = recorded_statement(answer.printer_id)
    else:
        answer = nozzle_for_profile(profile_id, printer_name)
        said_on_record = recorded_statement(answer.printer_id)
        if isinstance(nozzles, Mapping):
            size = fitted_size_mm(_with_fitted(nozzles, said_on_record["positions"]))
            if size is not None:
                answer = AssumedNozzle(
                    size, "record", answer.printer_id, answer.record_unreachable, answer.inferred_printer,
                )
        fitted = answer.source in ("record", "printer_setting")
        if fitted and uniform and abs(answer.diameter_mm - own) > _NOZZLE_SAME_MM:
            raw = str(settings["nozzle_diameter"])
            joiner = ";" if ";" in raw else ","
            settings["nozzle_diameter"] = joiner.join([f"{answer.diameter_mm:g}"] * len(sizes))
            changed["nozzle_diameter"] = f"{own:g} -> {answer.diameter_mm:g}"
        elif not (fitted and uniform):
            answer = AssumedNozzle(
                own, "profile", answer.printer_id, answer.record_unreachable, answer.inferred_printer,
            )

    notes: list[str] = []
    tuned_for = own if profile_nozzle_mm is None else profile_nozzle_mm
    if abs(answer.diameter_mm - tuned_for) > _NOZZLE_SAME_MM:
        fell_back = [k for k in _FIRST_LAYER_NOZZLE_TUNED if k in settings and k not in stated]
        for key in fell_back:
            changed[key] = f"{settings.pop(key)} -> the slicer's own"
        if "first_layer_extrusion_width" in fell_back:
            settings["first_layer_extrusion_width"] = "0"
        if fell_back:
            what = " and ".join(
                "line width" if k == "first_layer_extrusion_width" else "spread compensation"
                for k in fell_back
            )
            notes.append(
                f"The first layer's {what} {'is' if len(fell_back) == 1 else 'are'} tuned for "
                f"a {tuned_for:g} mm nozzle, so this slice uses the slicer's own for "
                f"{answer.diameter_mm:g} mm."
            )
    if uniform:
        low, high = _layer_window_mm(answer.diameter_mm)
        for key in _LAYER_HEIGHT_KEYS:
            heights = _numbers(settings.get(key))
            if len(heights) != 1 or str(settings.get(key, "")).strip().endswith("%"):
                continue
            height = heights[0]
            held = min(max(height, low), high)
            if abs(held - height) < 1e-9:
                continue
            if key in stated:
                notes.append(
                    f"{key} {height:g} mm was asked for and kept; this nozzle lays {low:g}-{high:g} mm well."
                )
                continue
            settings[key] = f"{held:g}"
            changed[key] = f"{height:g} -> {held:g}"
            notes.append(f"{key} {height:g} -> {held:g} mm, inside the {low:g}-{high:g} mm this nozzle lays well.")

        first = _numbers(settings.get("first_layer_height"))
        if (
            "first_layer_extrusion_width" not in settings
            and len(first) == 1
            and first[0] * _SLICER_FIRST_LAYER_WIDTH_OF_HEIGHT < answer.diameter_mm - _NOZZLE_SAME_MM
        ):
            settings["first_layer_extrusion_width"] = "0"
            changed["first_layer_extrusion_width"] = "automatic"
            notes.append("The first layer's lines are as wide as the rest, not narrower than the nozzle.")

    said = answer.sentence("Sliced")
    if "nozzle_diameter" in changed:
        said += (
            f" The profile is written for {own:g} mm: line widths follow the nozzle,"
            " and speeds, retraction and cooling are the profile's."
        )
    fit: dict[str, Any] = {
        "diameter_mm": answer.diameter_mm,
        "source": answer.source,
        "printer_id": answer.printer_id,
        "profile_mm": own,
        "changed": changed,
        "note": " ".join([said, *notes]),
    }
    if isinstance(nozzles, Mapping) and said_on_record["positions"] is not None:
        fit["positions"] = said_on_record["positions"]
    if said_on_record["material"] is not None:
        fit["nozzle_material"] = said_on_record["material"]
    return fit


def _with_nozzle_fit(ini: str, fit: dict[str, Any] | None) -> str:
    """*ini* carrying *fit* on its comment line."""
    if not fit:
        return ini
    return f"{ini}{_NOZZLE_FIT_MARK}{json.dumps(fit, sort_keys=True)}\n"


def nozzle_fit_of(profile_path: str | None) -> dict[str, Any] | None:
    """What :func:`_fit_nozzle` did for the profile at *profile_path*, read
    from the file -- or ``None``: a profile Kiln did not write, or one that
    cannot be read.  Never raises."""
    if not profile_path:
        return None
    try:
        with open(profile_path, encoding="utf-8", newline="") as fh:
            for line in profile_lines(fh.read()):
                if line.startswith(_NOZZLE_FIT_MARK):
                    fit = json.loads(line[len(_NOZZLE_FIT_MARK):])
                    return fit if isinstance(fit, dict) else None
    except (OSError, UnicodeDecodeError, ValueError):
        logger.debug("nozzle fit of %s could not be read", profile_path, exc_info=True)
    return None


#: The comment line a written profile carries its printer's nozzle record
#: on, when that record is sliced for more than one nozzle position.  A
#: comment, as :data:`_NOZZLE_FIT_MARK` is, so every slicer ignores it and
#: every profile derived from this one still carries it to
#: :func:`nozzles_of`.
_NOZZLES_MARK = "# kiln_nozzles = "


#: The key a nozzle record carries the owner's stated nozzle positions under
#: (:func:`fitted_record`), each ``{"id", "fitted", "diameter_mm", "material"}``.
_FITTED_KEY = "fitted"

#: The key a nozzle record keeps what a slice given a filament-to-nozzle map
#: takes under, for a printer sliced for one nozzle without a map.
_WITH_MAP_KEY = "with_map"


def nozzle_positions(nozzles: Any) -> int:
    """How many nozzle positions a slice with the nozzle record *nozzles* uses.

    The one answer every door reads.  With the owner's fitted positions on
    the record (:func:`fitted_record`): the record's positions in order from
    the first, while each is fitted and states a reach Kiln can read, and at
    most the record's ``max``; never fewer than 1.  More than the record's
    ``sliced_as`` only when the record carries the settings for slicing them
    (``preset_extras``); without them a slice uses ``sliced_as``.  Without
    an owner statement, ``sliced_as``: 1 for no record, a record that does
    not say, or one that says fewer than two.
    """
    if not isinstance(nozzles, Mapping):
        return 1
    raw = nozzles.get("sliced_as")
    sliced_as = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 2 else 1
    if _owner_positions(nozzles) is None:
        return sliced_as
    used = max(1, len(_used_positions(nozzles)))
    if used > sliced_as and not isinstance(nozzles.get("preset_extras"), Mapping):
        return sliced_as
    return used


def _owner_positions(nozzles: Any) -> list[Mapping[str, Any]] | None:
    """The owner's stated positions on *nozzles*, or ``None`` when the
    record carries none with a fitted nozzle."""
    raw = nozzles.get(_FITTED_KEY) if isinstance(nozzles, Mapping) else None
    if not isinstance(raw, list):
        return None
    stated = [entry for entry in raw if isinstance(entry, Mapping)]
    return stated if any(entry.get("fitted") is True for entry in stated) else None


def _whole(raw: Any) -> int | None:
    """*raw* as a whole number of 1 or more, else ``None``."""
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else None


def _used_positions(nozzles: Any) -> list[Mapping[str, Any]]:
    """The record positions a slice uses, in order: from the first, while
    each is one the owner fitted and states a readable reach, at most the
    record's ``max``.  Empty with no owner statement."""
    stated = _owner_positions(nozzles)
    positions = nozzles.get("positions") if isinstance(nozzles, Mapping) else None
    if stated is None or not isinstance(positions, list):
        return []
    fitted = {entry.get("id") for entry in stated if entry.get("fitted") is True}
    most = _whole(nozzles.get("max"))
    used: list[Mapping[str, Any]] = []
    for index, entry in enumerate(positions):
        if most is not None and len(used) >= most:
            break
        if not isinstance(entry, Mapping) or entry.get("id", index + 1) not in fitted:
            break
        if _rect_of(entry.get("reach")) is None:
            break
        used.append(entry)
    return used


def _stated_for(nozzles: Any, position: Mapping[str, Any], index: int) -> Mapping[str, Any]:
    """The owner's statement for the record *position* at *index*, or ``{}``."""
    pid = position.get("id", index + 1)
    return next((e for e in _owner_positions(nozzles) or () if e.get("id") == pid), {})


def used_nozzles(nozzles: Any) -> list[dict[str, Any]]:
    """The nozzles a slice with *nozzles* uses, as the owner stated them:
    ``{"id", "diameter_mm", "material"}`` per nozzle, in slice order (entry
    ``k`` is the slice's nozzle ``k + 1``).  Empty when the record carries
    no owner statement."""
    used = []
    for index, position in enumerate(_used_positions(nozzles)):
        said = _stated_for(nozzles, position, index)
        used.append(
            {
                "id": position.get("id", index + 1),
                "diameter_mm": said.get("diameter_mm"),
                "material": said.get("material"),
            }
        )
    return used


def fitted_count(nozzles: Any) -> int:
    """How many nozzles the owner stated fitted on *nozzles*; 0 for none."""
    return sum(1 for entry in _owner_positions(nozzles) or () if entry.get("fitted") is True)


def _with_fitted(nozzles: Any, positions: Any) -> dict[str, Any] | None:
    """The printer's record *nozzles* with the owner's *positions* on it
    when any is fitted; the record alone otherwise.  ``None`` for no record."""
    if not isinstance(nozzles, Mapping):
        return None
    record = {key: value for key, value in nozzles.items() if key != _FITTED_KEY}
    stated = [dict(entry) for entry in positions if isinstance(entry, Mapping)] if isinstance(positions, list) else []
    if any(entry.get("fitted") is True for entry in stated):
        record[_FITTED_KEY] = stated
    return record


def fitted_record(nozzles: Any, positions: Any) -> dict[str, Any] | None:
    """The nozzle record a slice carries: the printer's record *nozzles*
    with the owner's stated *positions* on it.

    ``None`` when a slice with it uses one nozzle and the owner fitted no
    more than that -- so a printer sliced with one nozzle carries nothing,
    exactly as with no statement -- unless the record names its maker's
    routines for a print for one nozzle (:func:`kiln.maker_slicer.slicer_for_layer_routines`).
    *positions* is the shape :func:`kiln._pro_nozzle_bridge.recorded_positions_of`
    reads; ``None`` or no fitted entry is no statement.
    """
    record = _with_fitted(nozzles, positions)
    if record is None:
        return None
    used = nozzle_positions(record)
    if used >= 2 or fitted_count(record) > used or _names_layer_routines(record):
        return record
    return None


def _for_a_map(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """The nozzle *record* as a slice given a filament-to-nozzle map reads
    it: each entry it keeps for one (:data:`_WITH_MAP_KEY`) in place of its
    own of that name.  *record* itself when it slices for more than one
    nozzle without a map, or keeps no settings (``preset_extras``) for one."""
    if record is None or nozzle_positions(record) >= 2:
        return record
    chosen = record.get(_WITH_MAP_KEY)
    if not isinstance(chosen, Mapping) or not isinstance(chosen.get("preset_extras"), Mapping):
        return record
    return {**{key: value for key, value in record.items() if key != _WITH_MAP_KEY}, **chosen}


def _names_layer_routines(record: Mapping[str, Any]) -> bool:
    """Whether the nozzle record *record* names any routines of its maker's
    slicer for a print for one nozzle."""
    from kiln.maker_slicer import FILE_KEYS, OWN_FILE_KEYS, SEVERAL_FILAMENTS

    maker = record.get("maker_slicer")
    routines = maker.get("routines") if isinstance(maker, Mapping) else None
    if not isinstance(routines, Mapping):
        return False
    several = routines.get(SEVERAL_FILAMENTS)
    return any(isinstance(routines.get(k), list) for k in ("layer_keys", FILE_KEYS, OWN_FILE_KEYS)) or (
        isinstance(several, Mapping) and isinstance(several.get(FILE_KEYS), list)
    )


def fitted_size_mm(nozzles: Any) -> float | None:
    """The one size the nozzles a slice with *nozzles* may print with were
    stated at -- each nozzle it uses, or for a slice for one nozzle every
    nozzle fitted -- or ``None``: no statement, a nozzle with no size, or
    sizes that differ."""
    if nozzle_positions(nozzles) >= 2:
        sizes = [n["diameter_mm"] for n in used_nozzles(nozzles)]
    else:
        sizes = [e.get("diameter_mm") for e in _owner_positions(nozzles) or () if e.get("fitted") is True]
    if not sizes or any(not isinstance(size, (int, float)) or isinstance(size, bool) for size in sizes):
        return None
    return sizes[0] if max(sizes) - min(sizes) <= _NOZZLE_SAME_MM else None


def _nozzle_words(ids: list[Any]) -> str:
    """``nozzle 1`` / ``nozzles 1 and 2`` / ``nozzles 1, 2 and 3``."""
    named = [str(i) for i in ids]
    if len(named) == 1:
        return f"nozzle {named[0]}"
    return f"nozzles {', '.join(named[:-1])} and {named[-1]}"


def mixed_sizes(nozzles: Any) -> list[dict[str, Any]]:
    """The nozzles a slice with *nozzles* uses, when they were stated at
    different sizes: ``{"id", "diameter_mm", "material"}`` per nozzle in
    slice order.  Empty when they are one size, or any has no stated size."""
    used = used_nozzles(nozzles)
    sizes = [n["diameter_mm"] for n in used]
    if len(used) < 2 or any(isinstance(s, bool) or not isinstance(s, (int, float)) for s in sizes):
        return []
    return used if max(sizes) - min(sizes) > _NOZZLE_SAME_MM else []


def _sizes_said(used: list[dict[str, Any]]) -> str:
    """``nozzle 1 is 0.4 mm and nozzle 2 is 0.6 mm``."""
    return " and ".join(f"nozzle {n['id']} is {n['diameter_mm']:g} mm" for n in used)


#: The slicing argument a person's yes to the experiment is passed as.
MIXED_SIZES_ARGUMENT = "mixed_nozzle_experiment"
#: The yes a slice refused for nozzles of different sizes can be sliced
#: with, as its refusal says it: one clause, the same at every door.
MIXED_SIZES_CONFIRM = f"if they say yes to trying it for this print, call again with {MIXED_SIZES_ARGUMENT}=true"
#: What every door calls a print that uses nozzles of different sizes.
MIXED_SIZES_EXPERIMENT = "mixed_nozzle_sizes"
#: The code of a slice refused for nozzles of different sizes nobody agreed
#: to try.
MIXED_SIZES_CODE = "MULTI_NOZZLE_MIXED_SIZES"


@dataclass(frozen=True)
class RefusalParts:
    """A slicing refusal that one answer from the person lets through, in
    parts a door can lay out: ``headline`` (one short line), ``reason`` (one
    sentence), ``fix`` (one sentence: what else would let it slice) and
    ``ask`` (the clause naming the answer, in this door's words, which
    :func:`kiln.slicer.said_for` respells for a door that takes it another
    way).  :meth:`message` is the whole refusal as one text."""

    headline: str
    reason: str
    fix: str
    ask: str
    #: Said before the ask in :meth:`message`, for a reader who must go and
    #: put the question to the person.
    ask_lead: str = ""

    def message(self) -> str:
        fix = self.fix[:-1] if self.fix.endswith(".") else self.fix
        return f"{self.reason} Nothing was sliced. {fix}; {self.ask_lead}{self.ask}."

    def to_dict(self) -> dict[str, str]:
        return {"headline": self.headline, "reason": self.reason, "fix": self.fix, "ask": self.ask}


def mixed_size_parts(nozzles: Any) -> RefusalParts | None:
    """The refusal of a slice with *nozzles* when the nozzles it uses were
    stated at different sizes and nobody agreed to the experiment; ``None``
    when they are one size."""
    used = mixed_sizes(nozzles)
    if not used:
        return None
    said = _sizes_said(used)
    return RefusalParts(
        headline="Two nozzle sizes at once is an experiment",
        reason=f"{said[0].upper()}{said[1:]}, a pairing Kiln has not proven on a printer.",
        fix="Slice it with one filament for one nozzle, or fit nozzles of one size.",
        ask=MIXED_SIZES_CONFIRM,
        ask_lead="to try it, ask the person: ",
    )


def mixed_size_experiment(nozzles: Any) -> dict[str, Any] | None:
    """What a slice made with *nozzles* of different sizes says about
    itself: ``{"experiment", "nozzles", "note"}``; ``None`` when they are
    one size."""
    used = mixed_sizes(nozzles)
    if not used:
        return None
    return {
        "experiment": MIXED_SIZES_EXPERIMENT,
        "nozzles": [{"id": n["id"], "diameter_mm": n["diameter_mm"]} for n in used],
        "note": (
            f"Experimental: this print uses nozzles of different sizes at once ({_sizes_said(used)}). "
            "Kiln has not proven that on a printer. The person agreed to try it for this print; watch "
            "the first layers, and afterwards tell Kiln how it came out."
        ),
    }


def unused_fitted_note(nozzles: Any) -> str:
    """One sentence when the owner fitted more nozzles than a slice with
    *nozzles* uses, saying which it uses; ``""`` otherwise."""
    fitted = fitted_count(nozzles)
    used = nozzle_positions(nozzles)
    if fitted <= used:
        return ""
    if used < 2:
        return f"This slice is for one nozzle of the {fitted} fitted; the others are not used."
    ids = [n["id"] for n in used_nozzles(nozzles)]
    return f"This slice uses {used} of the {fitted} nozzles fitted ({_nozzle_words(ids)}); the others are not used."


Rect = tuple[float, float, float, float]


def _rect_of(polygon: Any) -> Rect | None:
    """``"0x0,200x0,200x200,0x200"`` as ``(x_min, y_min, x_max, y_max)``;
    ``None`` unless it reads as three corners or more."""
    if not isinstance(polygon, str):
        return None
    points: list[tuple[float, float]] = []
    for corner in polygon.split(","):
        x, sep, y = corner.strip().partition("x")
        try:
            points.append((float(x), float(y)))
        except ValueError:
            return None
        if not sep:
            return None
    if len(points) < 3:
        return None
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def nozzle_bed(nozzles: Any) -> Rect | None:
    """The bed a nozzle record states for slicing with more than one
    nozzle, or ``None`` when it states none Kiln can read."""
    if nozzle_positions(nozzles) < 2:
        return None
    return _rect_of(nozzles.get("bed"))


def nozzle_reaches(nozzles: Any) -> list[Rect] | None:
    """Where each nozzle position a slice with the record uses reaches
    (:func:`nozzle_positions`), in position order, or ``None`` unless every
    one of them states a reach Kiln can read."""
    used = nozzle_positions(nozzles)
    if used < 2:
        return None
    positions = nozzles.get("positions")
    if not isinstance(positions, list) or not positions:
        return None
    reaches = [_rect_of(p.get("reach")) if isinstance(p, Mapping) else None for p in positions[:used]]
    return None if any(r is None for r in reaches) else reaches  # type: ignore[return-value]


def shared_reach(nozzles: Any) -> Rect | None:
    """The part of the bed every nozzle position of the record reaches, or
    ``None`` when the reaches are not stated or do not overlap."""
    reaches = nozzle_reaches(nozzles)
    if not reaches:
        return None
    x0, y0 = max(r[0] for r in reaches), max(r[1] for r in reaches)
    x1, y1 = min(r[2] for r in reaches), min(r[3] for r in reaches)
    return (x0, y0, x1, y1) if x0 < x1 and y0 < y1 else None


def rect_polygon(rect: Rect) -> str:
    """*rect* as a bed shape: ``"x0xy0,x1xy0,x1xy1,x0xy1"``."""
    x0, y0, x1, y1 = (f"{v:g}" for v in rect)
    return f"{x0}x{y0},{x1}x{y0},{x1}x{y1},{x0}x{y1}"


def printer_nozzles(printer_id: str | None, *, with_map: bool = False) -> dict[str, Any] | None:
    """The nozzle record of *printer_id*'s slicer profile, with the nozzles
    its owner stated fitted on it (:func:`fitted_record`), when a slice uses
    more than one nozzle; ``None`` otherwise.  *with_map* asks about a slice
    given a filament-to-nozzle map (:func:`_for_a_map`).  The statement read
    is that of the machine a slice for the model is for
    (:func:`kiln.assumed_nozzle.nozzle_for_profile`), as every slice reads
    it.  Never raises."""
    if not printer_id:
        return None
    try:
        profile_id = get_slicer_profile(str(printer_id)).id
        block = _nozzle_block(profile_id)
        if block is None:
            return None
        from kiln.assumed_nozzle import nozzle_for_profile, recorded_positions

        # A machine's own name is read for that machine; the model's own id
        # names none, and the slice for it reads the machine set up as it.
        named = str(printer_id).strip()
        printer_name = None if named.lower().replace("-", "_") == profile_id else named
        machine = nozzle_for_profile(profile_id, printer_name=printer_name).printer_id
        positions = recorded_positions(machine)
        record = _for_a_map(_with_fitted(block, positions)) if with_map else fitted_record(block, positions)
        return record if nozzle_positions(record) >= 2 else None
    except Exception:  # noqa: BLE001 -- no record reads as one nozzle
        logger.debug("nozzle record of %s unavailable", printer_id, exc_info=True)
        return None


def prints_with_several_nozzles(printer_id: str | None) -> bool:
    """Whether a print for *printer_id* uses more than one nozzle: the nozzle
    record's answer (:func:`printer_nozzles`) when Kiln holds the record, else
    the ``nozzle_count`` the printer's bundled row states.  Never raises."""
    if not printer_id:
        return False
    if printer_nozzles(printer_id) is not None:
        return True
    try:
        if _nozzle_block(get_slicer_profile(str(printer_id)).id) is not None:
            return False
        return max((_nozzle_counts.get(c, 1) for c in _spellings(str(printer_id))), default=1) >= 2
    except Exception:  # noqa: BLE001 -- no answer reads as one nozzle
        logger.debug("nozzle count of %s unavailable", printer_id, exc_info=True)
        return False


def stated_feeds(printer_id: str | None) -> tuple[int | None, int | None]:
    """``(feeds, most)`` for *printer_id*'s model: how many filaments it
    prints in one job by itself as sold, and the most its owner can fit when
    that varies by machine (else ``None``).  The printer's record answers
    when Kiln holds one that states it, else the bundled row;
    ``(None, None)`` when neither does.  A filament changer is never counted
    here.  Never raises."""
    if not printer_id:
        return None, None
    try:
        _load()
        held = _raw_rows.get(get_slicer_profile(str(printer_id)).id) or {}
        feeds = _whole(held.get("feeds"))
        if feeds is not None and feeds >= 1:
            most = _whole(held.get("feeds_max"))
            return feeds, (most if most is not None and most > feeds else None)
        bundled = max((_feeds.get(c, 0) for c in _spellings(str(printer_id))), default=0)
        return (bundled or None), None
    except Exception:  # noqa: BLE001 -- no answer reads as nothing stated
        logger.debug("filament count of %s unavailable", printer_id, exc_info=True)
        return None, None


def nozzle_heights(printer_id: str | None) -> dict[int, float] | None:
    """How tall each nozzle position on *printer_id*'s nozzle record prints,
    by position number (1 for the first), or ``None`` unless the record
    states a height for every position.  Never raises."""
    try:
        block = _nozzle_block(get_slicer_profile(str(printer_id)).id) if printer_id else None
        positions = block.get("positions") if block else None
        if not isinstance(positions, list) or not positions:
            return None
        heights: dict[int, float] = {}
        for number, position in enumerate(positions, start=1):
            height = position.get("max_height") if isinstance(position, Mapping) else None
            if isinstance(height, bool) or not isinstance(height, (int, float)) or height <= 0:
                return None
            ident = position.get("id")
            heights[ident if isinstance(ident, int) and not isinstance(ident, bool) else number] = float(height)
        return heights
    except Exception:  # noqa: BLE001 -- no heights reads as the printer's own bed
        logger.debug("nozzle heights of %s unavailable", printer_id, exc_info=True)
        return None


def _nozzle_block(profile_id: str) -> dict[str, Any] | None:
    """The nozzle record of the held profile *profile_id*, whatever it is
    sliced for, or ``None`` when it states none."""
    block = (_raw_rows.get(profile_id) or {}).get("nozzles")
    return dict(block) if isinstance(block, Mapping) else None


def _nozzles_key(nozzles: dict[str, Any] | None) -> dict[str, str]:
    """*nozzles* as an entry of a profile's cache key; nothing with none,
    so a profile that carries no record keeps the key it had."""
    return {_NOZZLES_MARK: json.dumps(nozzles, sort_keys=True)} if nozzles else {}


def _with_nozzles(ini: str, nozzles: dict[str, Any] | None) -> str:
    """*ini* carrying *nozzles* on its comment line; unchanged with none."""
    if not nozzles:
        return ini
    return f"{ini}{_NOZZLES_MARK}{json.dumps(nozzles, sort_keys=True)}\n"


def nozzles_of(profile_path: str | None, *, with_map: bool = False) -> dict[str, Any] | None:
    """The nozzle record the profile at *profile_path* carries when a slice
    with it uses more than one nozzle (:func:`nozzle_positions`), or
    ``None``: a profile for a printer sliced with one nozzle, one Kiln did
    not write, or one that cannot be read.  *with_map* asks about a slice
    given a filament-to-nozzle map (:func:`profile_for_map`).  Never raises."""
    block = nozzle_record_of(profile_path)
    if with_map:
        if block is None:
            # A profile sliced with one nozzle carries no record: its printer's own.
            row = raw_profile(profile_origin(profile_path).printer_id or "")
            block = _with_fitted((row or {}).get("nozzles"), (nozzle_fit_of(profile_path) or {}).get("positions"))
        block = _for_a_map(block)
    return block if nozzle_positions(block) >= 2 else None


def profile_for_map(profile_path: str | None) -> str | None:
    """The profile a slice given a filament-to-nozzle map is made with:
    *profile_path* itself, or, for a printer sliced for one nozzle whose
    record keeps what such a slice takes, the same settings carrying that
    record.  A slice given no map never comes here."""
    record = nozzles_of(profile_path, with_map=True)
    if profile_path is None or record is None or record == nozzle_record_of(profile_path):
        return profile_path
    kept = [
        line for line in profile_lines(Path(profile_path).read_text(encoding="utf-8"))
        if not line.startswith(_NOZZLES_MARK)
    ]
    return _write_profile(_with_nozzles("\n".join(kept) + "\n", record), prefix=f"{Path(profile_path).stem}_")


def nozzle_record_of(profile_path: str | None) -> dict[str, Any] | None:
    """The nozzle record the profile at *profile_path* carries, whatever a
    slice with it uses, or ``None`` when it carries none.  Never raises."""
    if not profile_path:
        return None
    try:
        with open(profile_path, encoding="utf-8", newline="") as fh:
            for line in profile_lines(fh.read()):
                if line.startswith(_NOZZLES_MARK):
                    block = json.loads(line[len(_NOZZLES_MARK):])
                    return block if isinstance(block, dict) else None
    except (OSError, UnicodeDecodeError, ValueError):
        logger.debug("nozzle record of %s could not be read", profile_path, exc_info=True)
    return None


def _apply_printer_invariants(settings: dict[str, str], profile_id: str) -> None:
    """The rules that need to know the printer, then every general one."""
    _ensure_flow_ceiling(settings, profile_id)
    _ensure_estimate_motion(settings, profile_id)
    _apply_profile_invariants(settings)
    _ensure_acceleration_coverage(settings, profile_id)


#: How thin walls are laid, stated on every profile Kiln writes.  The
#: thin-wall check in :mod:`kiln.printability` judges a part
#: against this mode, and ``test_printability_matches_the_slicer`` slices
#: test shapes to hold the two together.  A mode the caller states is kept.
WALL_MODE: Mapping[str, str] = {
    "perimeter_generator": "arachne",
    "min_feature_size": "25%",
    "min_bead_width": "85%",
}

#: The slicer fills a crack narrower than twice this radius as it cuts each
#: layer (``slice_closing_radius``, spelled the same in every slicer Kiln
#: drives).  Stated beside :data:`WALL_MODE` on every profile, and read by
#: the thin-wall check, so the crack width the check treats as sealed and
#: the one the slicer seals cannot drift apart.
SLICE_CLOSING_RADIUS_MM: float = 0.049


def _ensure_wall_mode(settings: dict[str, str]) -> None:
    """State how thin walls and cracks are sliced (:data:`WALL_MODE`,
    :data:`SLICE_CLOSING_RADIUS_MM`) wherever *settings* leave it unstated."""
    for key, value in WALL_MODE.items():
        settings.setdefault(key, value)
    settings.setdefault("slice_closing_radius", f"{SLICE_CLOSING_RADIUS_MM:g}")


def _apply_profile_invariants(settings: dict[str, str]) -> None:
    """Every rule an ``.ini`` must satisfy before a slicer reads it, in place.

    One call for every door that writes one -- the bundled resolver, the
    multi-extruder builder and the override fallback -- so a rule added here
    reaches all three, and no door can carry a copy that drifts.
    """
    ensure_layer_e_reset(settings)
    _ensure_start_temperatures(settings)
    _ensure_heaters_off_at_the_end(settings)
    _ensure_speed_coverage(settings)
    _ensure_wall_mode(settings)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _spellings(printer_id: str) -> list[str]:
    """The ids *printer_id* may be held under: case-insensitive, hyphens
    normalized, a ``creality_`` prefix optional."""
    normalized = printer_id.lower().replace("-", "_").strip()
    if normalized.startswith("creality_"):
        return [normalized, normalized.removeprefix("creality_")]
    return [normalized]


def get_slicer_profile(printer_id: str) -> SlicerProfile:
    """Return the slicer profile for *printer_id*.

    Exact among the profiles held, else the catalog's record (fetched once
    per printer and held), else -- with no catalog on this computer to
    give a final answer -- the prefix rule over the profiles held, else
    ``"default"``: the generic profile, which is what a roster printer with
    no record in hand slices with.

    Args:
        printer_id: Short identifier (case-insensitive, hyphens normalized).
    """
    _load()
    candidates = _spellings(printer_id)
    for candidate in candidates:
        profile = _cache.get(candidate)
        if profile is not None:
            return profile

    # Not held here: the catalog's answer, by the roster id when a
    # spelling names one outright (one ask, never one per spelling), else by
    # the spelling itself.
    listed = next((c for c in candidates if c in _roster), None)
    fetched = _fetch_profile(listed or (candidates[0] if candidates else ""))
    if fetched is not None:
        return fetched
    if not _catalog_here():
        # No answer (offline, signed out, the service silent): the prefix
        # rule over whatever this process already holds, as before.  With
        # kiln-pro here its "no row" is final (see
        # safety_profiles._curated_match for why a prefix hit would be wrong
        # on a shared server).
        for key in _cache:
            if key == "default":
                continue
            for candidate in candidates:
                if candidate.startswith(key) or key.startswith(candidate):
                    return _cache[key]

    default = _cache.get("default")
    if default is not None:
        return default
    raise KeyError(f"No slicer profile for '{printer_id}' and no default available.")


def raw_profile(printer_id: str) -> dict[str, Any] | None:
    """The raw profile row for the EXACT id *printer_id* (``settings``,
    ``tool_change``, ...), held or fetched, or ``None``.  Never a prefix hit
    and never the generic row: the estimator reads a tool-change record off
    it, and a sibling's would be a wrong fact stated confidently."""
    _load()
    key = (printer_id or "").lower().replace("-", "_").strip()
    if not key:
        return None
    held = _raw_rows.get(key)
    if held is not None:
        return dict(held)
    if key == "default" or key not in _roster:
        return None
    fetched = _fetch_profile(key)
    if fetched is None or fetched.id != key:
        return None
    return dict(_raw_rows[key])


def list_slicer_profiles() -> list[str]:
    """Every printer the roster lists (plus the profiles held), by id."""
    _load()
    return sorted(set(_roster) | set(_cache))


def roster_display_name(printer_id: str) -> str | None:
    """The bundled roster's name for a CANONICAL id, or ``None``."""
    _load()
    key = (printer_id or "").lower().replace("-", "_").strip()
    held = _cache.get(key)
    return held.display_name if held is not None else _roster.get(key)


def roster_entries() -> list[dict[str, Any]]:
    """One entry per roster printer -- ``id``, ``display_name``, ``tier`` and
    ``slicer`` -- for a listing door.  ``slicer`` (which backend the profile
    is tuned for) is read off the profile where it is in hand and is
    ``None`` otherwise.  With kiln-pro's catalog on this computer every
    profile is a dict read away and all are resolved; on an install whose
    records are served, a listing never asks the servers for the whole
    roster -- that is the harvest the per-printer wire exists to prevent.
    """
    _load()
    resolve_all = _catalog_here()
    entries: list[dict[str, Any]] = []
    for key in list_slicer_profiles():
        profile = _cache.get(key)
        if profile is None and resolve_all:
            profile = _fetch_profile(key)
            if profile is not None and profile.id != key:
                profile = None
        entries.append(
            {
                "id": key,
                "display_name": profile.display_name if profile else _roster.get(key, key),
                "slicer": profile.slicer if profile else None,
                "tier": _tier_of(key),
            }
        )
    return entries


def resolve_slicer_profile(
    printer_id: str,
    *,
    overrides: dict[str, str] | None = None,
    printer_name: str | None = None,
) -> str:
    """Write a temporary .ini profile file for *printer_id*.

    Generates a PrusaSlicer-compatible INI file from the bundled settings,
    optionally merged with *overrides* (e.g. to change layer height or
    temperature for a specific job), and sliced for the nozzle that is
    fitted rather than the model's stock one (:func:`_fit_nozzle`;
    :func:`nozzle_fit_of` reads back what was done).

    The temp file is cached per ``printer_id`` + effective settings
    so that repeated calls don't create new files.

    Args:
        printer_id: Printer model identifier.
        overrides: Optional key-value pairs to override bundled settings.
        printer_name: The machine the slice is for, when the door knows it.
            Left out, it is the one registered machine that slices with
            this profile, if there is exactly one.

    Returns:
        Absolute path to the generated ``.ini`` file.
    """
    profile = get_slicer_profile(printer_id)
    merged = dict(profile.settings)
    _ensure_bed(merged, profile.id, printer_id)
    if overrides:
        refuse_unsafe_settings(overrides)
        overrides = one_spelling(overrides)
        merged.update(overrides or {})
    # Before the printer invariants: the estimate's motion limits are read
    # for the nozzle the slice is for.  A printer with no bundled profile is
    # still asked for by the model the door named, not by the generic one's.
    model = profile.id if profile.id != "default" else printer_id
    block = _nozzle_block(profile.id)
    fit = _fit_nozzle(
        merged, model, stated=overrides or (), printer_name=printer_name,
        profile_nozzle_mm=next(iter(_numbers(profile.settings.get("nozzle_diameter"))), None),
        nozzles=block,
    )
    # After the merge: an override can switch relative-E on, replace the
    # layer_gcode that was satisfying the rule, change the temperatures the
    # start floor quotes, change a speed a derived one is tied to, or state
    # a flow ceiling or machine limits of its own.
    _apply_printer_invariants(merged, profile.id)
    standing_in_for = generic_stand_in(printer_id, profile)

    # Build a cache key from what the file records beside the settings: the
    # nozzle answer (two machines can reach the same settings for different
    # reasons, and the file says the reason) and which keys the caller
    # stated (an override equal to the printer's own value is still theirs).
    stated = sorted(overrides or ())
    nozzles = fitted_record(block, (fit or {}).get("positions"))
    fit_key = _settings_hash(
        {**merged, _NOZZLE_FIT_MARK: json.dumps(fit, sort_keys=True), **_nozzles_key(nozzles)}
    )
    cache_key = _cache_key(f"{profile.id}:{fit_key}:{','.join(stated)}:{standing_in_for or ''}")
    if cache_key in _temp_cache and os.path.isfile(_temp_cache[cache_key]):
        return _temp_cache[cache_key]

    ini_content = _with_nozzles(
        _with_nozzle_fit(
            _settings_to_ini(
                merged, profile.display_name, printer_id=profile.id, stated=stated,
                standing_in_for=standing_in_for,
            ),
            fit,
        ),
        nozzles,
    )

    path = _write_profile(ini_content, prefix=f"{profile.id}_")
    _temp_cache[cache_key] = path
    logger.debug("Wrote slicer profile %s → %s", profile.id, path)
    return path


def profile_with_overrides(
    base_profile: str | None,
    overrides: dict[str, str] | None,
    *,
    prefix: str | None = None,
    stated: bool = True,
) -> str | None:
    """Return a profile path that CARRIES *overrides*, whatever the base.

    :func:`resolve_slicer_profile` merges overrides into a bundled profile,
    but it needs a printer id.  Callers reach the slicer without one more
    often than it looks: a printer whose TYPE is known while its model is
    unset or unmappable ("bambu" / "my-printer" resolve to no profile id).
    A caller that dropped its overrides there would lose the three settings
    ``wrap_gcode_as_3mf`` requires of a Bambu slice (relative extrusion,
    empty start/end gcode), which is a wrong FILE, not merely untuned
    settings.

    So this is the fallback that keeps overrides reaching the slicer:

    * no overrides -> the base is returned untouched;
    * no base -> a partial ini of just the overrides, which PrusaSlicer
      loads over its own defaults (that IS its override mechanism, so this
      is the intended path, not a workaround);
    * a base -> its lines with the override keys replaced in place and any
      new ones appended, so an explicit profile keeps everything the
      caller chose except what was deliberately overridden.

    *prefix* names the written file (default ``overrides_``); a caller that
    derives from a bundled profile passes that profile's stem so the file
    still reads as the printer's -- slice telemetry counts by that stem.

    *stated* says whose the overrides are.  ``True`` (a caller's, or a door
    deciding for its caller) adds their keys to the file's record of stated
    keys (:class:`ProfileOrigin`), so a later layer leaves them alone;
    ``False`` is Kiln's own layers at the slicing chokepoint -- the filament
    identity and the material's settings -- which must stay replaceable by
    the next slice that names a different material.

    Returns ``None`` only when there is nothing at all to say.
    """
    if not overrides:
        return base_profile
    refuse_unsafe_settings(overrides)
    overrides = one_spelling(overrides) or {}

    lines: list[str] = []
    remaining = dict(overrides)
    newly_stated = set(overrides) if stated else set()
    if base_profile and os.path.isfile(base_profile):
        origin = profile_origin(base_profile)
        for raw in profile_lines(Path(base_profile).read_text(encoding="utf-8")):
            key = raw.split("=", 1)[0].strip() if "=" in raw else ""
            if key and key in remaining:
                lines.append(f"{key} = {remaining.pop(key)}")
            elif origin.kiln and raw.startswith(_STATED_LINE.rstrip()):
                continue  # rewritten below, with this call's keys added
            else:
                lines.append(raw)
        if origin.kiln:
            at = 2 if len(lines) > 1 and lines[1].startswith(_PRINTER_LINE) else 1
            # The stated line only: the stand-in line, when there is one,
            # was kept where it stood by the loop above.
            lines[at:at] = _origin_lines(None, origin.stated | newly_stated)
    else:
        lines.append(f"{_KILN_HEADER}overrides only")
        lines.extend(_origin_lines(None, newly_stated))
        lines.append("")
    lines.extend(f"{key} = {remaining[key]}" for key in sorted(remaining))

    # The same invariants the bundled resolvers apply, for the same reason:
    # this door writes an .ini too, and slice_and_print pushes
    # use_relative_e_distances=1 through it for every Bambu whose model is
    # unset or unmappable — the exact callers this helper exists to serve.
    # Every key an invariant adds or changes is written back, not a named
    # few: a list here is a second copy of the rules, and it drifts.
    effective = {
        raw.split("=", 1)[0].strip(): raw.split("=", 1)[1].strip()
        for raw in lines
        if "=" in raw and not raw.lstrip().startswith("#")
    }
    patched = dict(effective)
    _apply_profile_invariants(patched)
    for key in patched:
        if patched[key] == effective.get(key):
            continue
        patched_line = f"{key} = {patched[key]}"
        for idx, raw in enumerate(lines):
            if "=" in raw and raw.split("=", 1)[0].strip() == key:
                lines[idx] = patched_line
                break
        else:
            lines.append(patched_line)

    content = "\n".join(lines) + "\n"

    cache_key = _cache_key(f"overrides:{_settings_hash({'base': base_profile or '', 'body': content})}")
    if cache_key in _temp_cache and os.path.isfile(_temp_cache[cache_key]):
        return _temp_cache[cache_key]

    path = _write_profile(content, prefix=prefix or "overrides_")
    _temp_cache[cache_key] = path
    logger.debug("Wrote override profile (base=%s) → %s", base_profile, path)
    return path


def start_gcode_override_from_printer(
    adapter: Any,
    printer_id: str | None,
    overrides: dict[str, str] | None,
    *,
    material: str | None = None,
) -> tuple[dict[str, str] | None, str]:
    """Ask kiln-pro for a start G-code that calls the printer's OWN macro.

    The floor above (:func:`_ensure_start_temperatures`) guarantees a safe
    minimum start; what it cannot supply is the machine's own warm-up —
    the chamber heat, bed mesh and purge its Klipper config defines as a
    ``PRINT_START`` / ``START_PRINT`` macro.  Kiln is connected to the
    printer and can read that config; the logic that does so lives in
    kiln-pro, and this is its one public seam.

    Free-tier no-op: without kiln-pro installed this returns
    ``(None, "kiln-pro-not-installed")`` and the floor stands.  A returned
    patch is an ordinary ``start_gcode`` override — merged by the caller
    into the overrides it was already resolving, where the floor's
    "a stated start_gcode wins" rule makes the two mutually exclusive by
    construction.  Never raises.

    *material* is the material the slice will be told.  The macro takes the
    heat-up temperatures as arguments, decided here before the slice runs,
    so it is handed the temperatures the slice will print at
    (:func:`kiln.slicer_material.preview_material_values`) -- not the
    printer profile's, or a TPU print would warm up for PLA.
    """
    try:
        from kiln_pro.bridge import pro_features
    except Exception:
        return None, "kiln-pro-not-installed"
    try:
        from kiln.slicer_material import preview_material_values

        heat = preview_material_values(printer_id, material, overrides=overrides)
        if heat:
            overrides = {**heat, **(overrides or {})}
        return pro_features.start_gcode_override(adapter, printer_id, overrides)
    except Exception:
        logger.debug("start-gcode handoff declined", exc_info=True)
        return None, "handoff-error"


def slicer_profile_to_dict(profile: SlicerProfile) -> dict[str, Any]:
    """Serialize a :class:`SlicerProfile` to a plain dict for MCP responses.

    The ``expanded_profile`` pointer names the plan and its page only to a
    caller who would buy it, and carries the plan check's own words to one
    who pays for it already.
    """
    from kiln.tiers_and_terms import plan_offer

    offer = plan_offer("pro", "The expanded profile")
    expanded: dict[str, Any] = {"available_with": "Kiln Pro", "resolver": "get_printer_profile"}
    if offer.buying:
        expanded.update({"requires_tier": "pro", "url": "https://kiln3d.com/pricing"})
    elif not offer.covered:
        expanded["plan_note"] = offer.words
    return {
        "id": profile.id,
        "display_name": profile.display_name,
        "slicer": profile.slicer,
        "notes": profile.notes,
        "settings": dict(profile.settings),
        "tier": profile.tier,
        "expanded_profile": expanded,
    }


def validate_profile_for_printer(
    profile_id: str,
    printer_model: str,
    *,
    settings: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check if a slicer profile is compatible with a printer model.

    Compares the slicer profile's temperature settings against the printer's
    safety profile limits to catch mismatches (e.g. using a Bambu X1C profile
    on an Ender 3 whose PTFE hotend cannot handle high temps).

    :param profile_id: Slicer profile identifier (e.g. ``"bambu_x1c"``).
    :param printer_model: Registered printer model (e.g. ``"ender3"``).
    :param settings: The settings the slice will actually use -- the bundled
        profile's when omitted.  A door that took temperature overrides
        passes the file it is about to slice: judging the bundled profile
        instead would pass every override, however hot.
    :returns: Dict with ``compatible`` (bool), ``warnings`` (list[str]),
        and ``errors`` (list[str]).
    """
    from kiln.safety_profiles import get_profile as get_safety_profile

    warnings: list[str] = []
    errors: list[str] = []

    # --- Resolve slicer profile ---
    try:
        slicer_prof = get_slicer_profile(profile_id)
    except KeyError:
        return {"compatible": True, "warnings": [], "errors": []}

    # --- Resolve safety profile ---
    try:
        safety_prof = get_safety_profile(printer_model)
    except KeyError:
        warnings.append(f"No safety profile for printer model {printer_model!r} -- cannot validate temperature limits.")
        return {"compatible": True, "warnings": warnings, "errors": []}

    # --- Check 1: Profile target mismatch ---
    profile_norm = slicer_prof.id.lower().replace("-", "_")
    printer_norm = printer_model.lower().replace("-", "_")

    if (
        profile_norm != "default"
        and profile_norm != printer_norm
        and not profile_norm.startswith(printer_norm)
        and not printer_norm.startswith(profile_norm)
    ):
        # Profile target doesn't share a family prefix (e.g. "ender3" vs "ender3_s1")
        warnings.append(
            f"Slicer profile {slicer_prof.id!r} (target: {slicer_prof.display_name}) "
            f"does not match printer model {printer_model!r} "
            f"({safety_prof.display_name}). Speeds and settings may be unsuitable."
        )

    # --- Checks 2-4: hotend, bed and chamber temperatures ---
    # Every key that commands a heater (HEATER_KEYS: a key left out, such
    # as ``idle_temperature`` -- the standby heat -- reaches every slicer
    # unjudged).  Every number a per-slot value
    # states is judged (``330,215`` is two extruders, and the first one
    # is the one that heats), and a value that cannot be read as a number
    # is SAID, never skipped: skipped, ``temperature=330abc`` reaches every
    # slicer as 330 with no warning.
    settings = slicer_prof.settings if settings is None else settings
    from kiln.gcode import _MAX_CHAMBER_TEMP

    chamber_limit = safety_prof.max_chamber_temp
    chamber_name = (
        f"{safety_prof.display_name} max chamber limit"
        if chamber_limit is not None
        else f"the generic chamber ceiling ({safety_prof.display_name} states no chamber limit)"
    )
    limits: dict[str, tuple[float, str]] = {
        "hotend": (safety_prof.max_hotend_temp, f"{safety_prof.display_name} max hotend limit"),
        "bed": (safety_prof.max_bed_temp, f"{safety_prof.display_name} max bed limit"),
        "chamber": (chamber_limit if chamber_limit is not None else _MAX_CHAMBER_TEMP, chamber_name),
    }

    def judge(heater: str, key: str, temps: list[float]) -> None:
        limit, limit_name = limits[heater]
        for temp in temps:
            if temp > limit:
                errors.append(f"Profile {heater} temp {key}={temp}°C exceeds {limit_name} of {limit}°C.")
            elif temp > limit - 10:
                warnings.append(
                    f"Profile {heater} temp {key}={temp}°C is within 10°C of {limit_name} ({limit}°C)."
                )

    read: dict[str, list[float]] = {}
    for heater, keys in HEATER_KEYS.items():
        for key in keys:
            val = settings.get(key)
            if val is None:
                continue
            temps = heater_numbers(val, nullable=key in NULLABLE_KEYS)
            if temps is None:
                limit, limit_name = limits[heater]
                errors.append(
                    f"Profile {heater} temp {key}={str(val)!r} could not be read as a number, "
                    f"so it was not checked against {limit_name} of {limit}°C."
                )
                continue
            read[key] = temps
            judge(heater, key, temps)

    # The standby heat stated as a difference: the hotend reaches the
    # temperature it is printing at plus the delta.  PrusaSlicer prints the
    # first layer at ``first_layer_temperature`` and every later layer at
    # ``temperature`` (or the first-layer heat again when ``temperature``
    # is 0), so the delta is judged on top of each heat it can print at.
    delta_val = settings.get(STANDBY_DELTA_KEY)
    if delta_val is not None:
        deltas = heater_numbers(delta_val)
        if deltas is None:
            limit, limit_name = limits["hotend"]
            errors.append(
                f"Profile hotend temp {STANDBY_DELTA_KEY}={str(delta_val)!r} could not be read as a "
                f"number, so it was not checked against {limit_name} of {limit}°C."
            )
        else:
            base = read.get("first_layer_temperature", []) + [
                t for t in read.get("temperature", []) if t != 0
            ]
            judge("hotend", f"temperature+{STANDBY_DELTA_KEY}", [t + d for t in base for d in deltas])

    compatible = len(errors) == 0
    return {"compatible": compatible, "warnings": warnings, "errors": errors}


# ---------------------------------------------------------------------------
# Multi-extruder (AMS / MMU) profile generation
# ---------------------------------------------------------------------------

# Settings that need to be repeated N times (semicolon-joined) for multi-extruder.
_PER_EXTRUDER_KEYS: tuple[str, ...] = (
    "nozzle_diameter",
    "filament_diameter",
    "temperature",
    "first_layer_temperature",
    "retract_length",
    "retract_speed",
    "retract_lift",
    "retract_lift_above",
    "retract_lift_below",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def generic_stand_in(printer_id: str | None, profile: SlicerProfile) -> str | None:
    """The roster id the generic profile is standing in for, or ``None``.

    A roster printer whose record is not in hand slices with the generic
    profile; this is how the file, and every door that reads it back, can
    say so instead of passing the generic numbers off as that machine's.
    ``None`` for the printer's own profile, for the generic profile asked
    for by name, and for a printer the roster does not list.
    """
    if profile.id != "default":
        return None
    key = (printer_id or "").lower().replace("-", "_").strip()
    if not key or key == "default":
        return None
    _load()
    return key if key in _roster else None


def _settings_to_ini(
    settings: dict[str, str],
    header: str = "",
    *,
    printer_id: str | None = None,
    stated: Iterable[str] = (),
    standing_in_for: str | None = None,
) -> str:
    """Convert a flat dict to PrusaSlicer INI format, with its origin on top.
    A key or value holding a line break is refused
    (:func:`refuse_unsafe_settings`)."""
    refuse_unsafe_settings(settings)
    lines = [f"{_KILN_HEADER}{header}", *_origin_lines(printer_id, stated, standing_in_for), ""]
    for key in sorted(settings):
        lines.append(f"{key} = {settings[key]}")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Where a profile came from
# ---------------------------------------------------------------------------

#: The first line of every ``.ini`` Kiln writes.  A profile without it is
#: somebody's own: every value in it is the author speaking.
_KILN_HEADER = "# Kiln auto-generated profile: "
#: The bundled printer profile the file was built from.
_PRINTER_LINE = "# kiln-printer: "
#: The keys a caller (or a door, for the caller) stated on top of it.
_STATED_LINE = "# kiln-stated: "
#: The roster printer the generic profile is standing in for, when it is.
_STAND_IN_LINE = "# kiln-generic-for: "


def _origin_lines(
    printer_id: str | None, stated: Iterable[str], standing_in_for: str | None = None,
) -> list[str]:
    lines = [f"{_PRINTER_LINE}{printer_id}"] if printer_id else []
    lines.append(f"{_STATED_LINE}{' '.join(sorted(set(stated)))}".rstrip())
    if standing_in_for:
        lines.append(f"{_STAND_IN_LINE}{standing_in_for}")
    return lines


@dataclass(frozen=True)
class ProfileOrigin:
    """Where an ``.ini`` came from, read off its first lines.

    ``kiln`` is False for a profile Kiln did not write -- the caller's own,
    every value of which they chose.  For one Kiln wrote, ``printer_id`` is
    the bundled printer profile it was built from (``None`` for an
    overrides-only file), and ``stated`` the keys a caller set on top of it:
    the values a later layer must leave alone.  The material a slice is
    declared for writes its settings at the slicing chokepoint, long after
    the doors resolved their profiles, and this is how it knows which of the
    file's numbers are the printer's defaults and which are somebody's
    decision (:mod:`kiln.slicer_material`).
    """

    kiln: bool
    printer_id: str | None = None
    stated: frozenset[str] = frozenset()
    #: The roster printer the generic profile stood in for -- the record was
    #: not in hand when the file was written -- or ``None``.
    standing_in_for: str | None = None


def profile_origin(path: str | None) -> ProfileOrigin:
    """Read :class:`ProfileOrigin` from *path*; an unreadable file is the caller's own."""
    if not path:
        return ProfileOrigin(kiln=False)
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            head = (profile_lines(fh.read()) + [""] * 5)[:5]
    except (OSError, UnicodeDecodeError):
        return ProfileOrigin(kiln=False)
    if not head[0].startswith(_KILN_HEADER):
        return ProfileOrigin(kiln=False)
    printer_id: str | None = None
    stated: frozenset[str] = frozenset()
    standing_in_for: str | None = None
    for line in head[1:]:
        if line.startswith(_PRINTER_LINE):
            printer_id = line[len(_PRINTER_LINE):].strip() or None
        elif line.startswith(_STATED_LINE.rstrip()):
            stated = frozenset(line[len(_STATED_LINE.rstrip()):].split())
        elif line.startswith(_STAND_IN_LINE):
            standing_in_for = line[len(_STAND_IN_LINE):].strip() or None
    return ProfileOrigin(kiln=True, printer_id=printer_id, stated=stated, standing_in_for=standing_in_for)


def _settings_hash(settings: dict[str, str]) -> str:
    """Deterministic short hash for cache keying."""
    import hashlib

    raw = json.dumps(settings, sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()
