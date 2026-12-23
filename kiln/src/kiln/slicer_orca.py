"""OrcaSlicer / BambuStudio preset emission — the second serializer.

Kiln's bundled printer settings are one flat dict per printer
(``data/slicer_profiles.json``), and :func:`kiln.slicer_profiles._settings_to_ini`
turns that dict into the PrusaSlicer ``.ini`` that ``--load`` wants.  This
module turns the SAME dict into what the other command line wants:
standalone JSON presets — one machine, one process, and one filament per
loaded slot — that ``--load-settings`` / ``--load-filaments`` accept.  A
plain slice emits the classic three; a multicolor input emits a filament
preset per color (see the multicolor block below).

It is a serializer, not a second source of truth.  A profile is authored once,
in PrusaSlicer's vocabulary, and this file is the only place that knows how
that vocabulary is spelled on the other side.

The presets are written in Orca's vocabulary, flat and self-contained; the
slicer_orca tests pin the translation.

:func:`kiln.slicer.slice_file` reports a slicer crash for what it is.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from kiln.slicer_material import CONCEPT_KEYS
from kiln.slicer_profiles import (
    ORCA_PLATE_TYPES,
    TEMPERATURE_KEYS,
    UnsafeSettingError,
    ensure_layer_e_reset,
    judged_numbers,
    nozzle_positions,
    refuse_unsafe_settings,
    speed_mm_s,
)

logger = logging.getLogger(__name__)

__all__ = [
    "PRIME_TOWER_WIDTH_MM",
    "OrcaPresets",
    "PresetExtrasError",
    "SpellingConflict",
    "drawn_brim_type",
    "in_prusaslicer_spelling",
    "ini_to_settings",
    "outside_brim_mm",
    "prusa_key_for",
    "settings_to_orca_presets",
    "write_orca_presets",
]


# ---------------------------------------------------------------------------
# Key mapping
# ---------------------------------------------------------------------------

# PrusaSlicer key -> Orca key, for values that live on the MACHINE preset and
# are a plain scalar on both sides.
_MACHINE_SCALAR: dict[str, str] = {
    "gcode_flavor": "gcode_flavor",
    "max_print_height": "printable_height",
    "use_relative_e_distances": "use_relative_e_distances",
}

# Machine keys Orca stores PER EXTRUDER, so a scalar becomes a one-item list.
_MACHINE_PER_EXTRUDER: dict[str, str] = {
    "nozzle_diameter": "nozzle_diameter",
    "retract_length": "retraction_length",
    "retract_speed": "retraction_speed",
    "deretract_speed": "deretraction_speed",
    "retract_lift": "z_hop",
    "retract_lift_above": "retract_lift_above",
    "retract_layer_change": "retract_when_changing_layer",
    "retract_before_travel": "retraction_minimum_travel",
    "wipe": "wipe",
    "retract_before_wipe": "retract_before_wipe",
}

# The highest layer the nozzle lifts on, spelled the same on both sides and
# written by :func:`_lift_ceiling_mm`, never copied across.
_LIFT_BELOW = "retract_lift_below"
#: How far the nozzle wipes along the line it just laid, in mm: Orca's alone.
_WIPE_LENGTH = "wipe_distance"
#: The lift ceiling, in mm, for settings that state no printer height.
_EVERY_LAYER_MM = 10000.0

# Machine keys carrying G-code, which needs its escaped newlines turned real.
_MACHINE_GCODE: dict[str, str] = {
    "start_gcode": "machine_start_gcode",
    "end_gcode": "machine_end_gcode",
    "layer_gcode": "layer_change_gcode",
    # The printer's own pause, run where a person placed a pause in their file.
    "pause_print_gcode": "machine_pause_gcode",
}

# Machine limits: the same names on both sides except that PrusaSlicer's
# "feedrate" is Orca's "speed".  A PrusaSlicer vector ("1500,1250": normal
# mode, then stealth) becomes Orca's list.  Whether they reach the G-code is
# decided once, below; either way they feed the estimate.
_MACHINE_LIMITS: dict[str, str] = {
    "machine_max_acceleration_e": "machine_max_acceleration_e",
    "machine_max_acceleration_extruding": "machine_max_acceleration_extruding",
    "machine_max_acceleration_retracting": "machine_max_acceleration_retracting",
    "machine_max_acceleration_travel": "machine_max_acceleration_travel",
    "machine_max_acceleration_x": "machine_max_acceleration_x",
    "machine_max_acceleration_y": "machine_max_acceleration_y",
    "machine_max_acceleration_z": "machine_max_acceleration_z",
    "machine_max_feedrate_e": "machine_max_speed_e",
    "machine_max_feedrate_x": "machine_max_speed_x",
    "machine_max_feedrate_y": "machine_max_speed_y",
    "machine_max_feedrate_z": "machine_max_speed_z",
    "machine_max_jerk_e": "machine_max_jerk_e",
    "machine_max_jerk_x": "machine_max_jerk_x",
    "machine_max_jerk_y": "machine_max_jerk_y",
    "machine_max_jerk_z": "machine_max_jerk_z",
    "machine_min_extruding_rate": "machine_min_extruding_rate",
    "machine_min_travel_rate": "machine_min_travel_rate",
}

# PrusaSlicer acceleration key -> (Orca key, the PrusaSlicer key a zero falls
# back to), following PrusaSlicer's documented fallbacks.  An unstated role
# is written out with the acceleration PrusaSlicer would use for it.
_PROCESS_ACCELERATION: dict[str, tuple[str, str]] = {
    "perimeter_acceleration": ("inner_wall_acceleration", "default_acceleration"),
    "external_perimeter_acceleration": ("outer_wall_acceleration", "perimeter_acceleration"),
    "infill_acceleration": ("sparse_infill_acceleration", "default_acceleration"),
    "solid_infill_acceleration": ("internal_solid_infill_acceleration", "infill_acceleration"),
    "top_solid_infill_acceleration": ("top_surface_acceleration", "solid_infill_acceleration"),
    "first_layer_acceleration": ("initial_layer_acceleration", "default_acceleration"),
    "bridge_acceleration": ("bridge_acceleration", "default_acceleration"),
    "travel_acceleration": ("travel_acceleration", "default_acceleration"),
}

# Accelerations that only some slicers of the family read, written for all
# of them, with the PrusaSlicer key each falls back to.
_FAMILY_ACCELERATION: dict[str, tuple[str, str]] = {
    "travel_short_distance_acceleration": ("travel_short_distance_acceleration", "travel_acceleration"),
    "first_layer_travel_acceleration": ("initial_layer_travel_acceleration", "travel_acceleration"),
    "wipe_tower_acceleration": ("prime_tower_acceleration", "default_acceleration"),
}

# The machine limits Orca clamps a role's acceleration to (same name on both
# sides).
_ACCELERATION_CLAMP_LIMITS: tuple[str, ...] = (
    "machine_max_acceleration_extruding",
    "machine_max_acceleration_travel",
    "machine_max_acceleration_x",
    "machine_max_acceleration_y",
)

# PrusaSlicer key -> Orca key on the PROCESS preset.  Orca renamed most of
# these; the shape is the same scalar on both sides.
_PROCESS_SCALAR: dict[str, str] = {
    "layer_height": "layer_height",
    "first_layer_height": "initial_layer_print_height",
    "perimeters": "wall_loops",
    "top_solid_layers": "top_shell_layers",
    "bottom_solid_layers": "bottom_shell_layers",
    "fill_density": "sparse_infill_density",
    "fill_pattern": "sparse_infill_pattern",
    "first_layer_speed": "initial_layer_speed",
    "travel_speed": "travel_speed",
    "support_material": "enable_support",
    "support_material_buildplate_only": "support_on_build_plate_only",
    "dont_support_bridges": "bridge_no_support",
    # A support plan's keys (kiln-pro's plan_supports writes them through
    # reslice_with_overrides): the gap to the part, the interface layers,
    # and which extruder prints the support and its interface.
    "support_material_contact_distance": "support_top_z_distance",
    "support_material_bottom_contact_distance": "support_bottom_z_distance",
    "support_material_interface_layers": "support_interface_top_layers",
    "support_material_bottom_interface_layers": "support_interface_bottom_layers",
    "support_material_extruder": "support_filament",
    "support_material_interface_extruder": "support_interface_filament",
    "brim_width": "brim_width",
    "skirts": "skirt_loops",
    "skirt_distance": "skirt_distance",
    # The dimensional compensations, spelled Orca's way when a caller states
    # them that way.  Both are radial.  A stated value is written into the
    # G-code's settings block as given; unstated, both are 0.
    "xy_hole_compensation": "xy_hole_compensation",
    "xy_contour_compensation": "xy_contour_compensation",
    # How thin walls are laid (kiln.slicer_profiles.WALL_MODE): Orca names
    # the generator its own way and spells the two width rules the same.
    # The mapping is what carries a stated "classic" through to Orca's
    # generator setting.
    "perimeter_generator": "wall_generator",
    "min_feature_size": "min_feature_size",
    "min_bead_width": "min_bead_width",
    # The crack the slicer fills as it cuts a layer
    # (kiln.slicer_profiles.SLICE_CLOSING_RADIUS_MM), mapped so a stated
    # value reaches the slice.
    "slice_closing_radius": "slice_closing_radius",
    # The pattern of the top and bottom faces; unstated, ``_FACE_PATTERNS``.
    "top_fill_pattern": "top_surface_pattern",
    "bottom_fill_pattern": "bottom_surface_pattern",
    # How far the first layer's outline is pulled in against its spread on
    # the bed, in mm; the same name and meaning in all three slicers.
    "elefant_foot_compensation": "elefant_foot_compensation",
    # Ironing's flow, a share of a normal layer's, and the gap between its
    # passes in mm.  Whether a surface is ironed at all is ``_ironing_type``.
    "ironing_flowrate": "ironing_flow",
    "ironing_spacing": "ironing_spacing",
}

# PrusaSlicer switches ironing on with ``ironing`` and names the surfaces
# with ``ironing_type``; Orca says both in its one ``ironing_type``, where
# IRONING_OFF is off.  With the switch on and no surfaces named, PrusaSlicer
# irons every top surface.
IRONING_OFF = "no ironing"
_IRONING_SWITCH, _IRONING_TYPE = "ironing", "ironing_type"
_IRONING_DEFAULT_TYPE = "top"

# PrusaSlicer's one XY size compensation grows the whole part outward by the
# value: outer contours move out by it, and the walls of a hole move into the
# hole by the same amount.  Orca splits that into its two radial keys, so
# the single value is a contour compensation of the value and a hole
# compensation of its negative.  Stated only when the settings do not state
# Orca's own pair, which is the more exact statement.
_XY_SIZE_COMPENSATION = "xy_size_compensation"

# PrusaSlicer speed key -> Orca key on the PROCESS preset, written as the
# absolute mm/s the settings state.  A percentage cannot be
# copied across: the two slicers read it against different bases -- a small
# perimeter's "50%" is of the perimeter speed in PrusaSlicer and of the outer
# wall in Orca.
_PROCESS_SPEED: dict[str, str] = {
    "perimeter_speed": "inner_wall_speed",
    "external_perimeter_speed": "outer_wall_speed",
    "infill_speed": "sparse_infill_speed",
    "solid_infill_speed": "internal_solid_infill_speed",
    "top_solid_infill_speed": "top_surface_speed",
    "gap_fill_speed": "gap_infill_speed",
    "small_perimeter_speed": "small_perimeter_speed",
    "ironing_speed": "ironing_speed",
}

# PrusaSlicer key -> Orca key on the FILAMENT preset.  Orca stores every
# filament value per extruder, so all of these become one-item lists.
_FILAMENT_PER_EXTRUDER: dict[str, str] = {
    "filament_diameter": "filament_diameter",
    # Spelled the same on both sides, as a one-item list.  With it stated
    # the slicer writes the print's weight itself in its "filament used [g]"
    # line.  Every slice arrives with one
    # (kiln.slicer_filament); a caller building presets by hand may omit
    # it, and then Orca reports 0 and the after-the-fact fill stands in.
    "filament_density": "filament_density",
    "temperature": "nozzle_temperature",
    "first_layer_temperature": "nozzle_temperature_initial_layer",
    "min_fan_speed": "fan_min_speed",
    "max_fan_speed": "fan_max_speed",
    "bridge_fan_speed": "overhang_fan_speed",
    "disable_fan_first_layers": "close_fan_the_first_x_layers",
    # Nearest equivalent: both keep the fan from stopping.
    "fan_always_on": "reduce_fan_stop_start_freq",
    # Flow and pressure advance, as a caller states them.  PrusaSlicer's
    # extrusion multiplier is Orca's flow ratio, the same number with the
    # same meaning.  Pressure advance has no
    # PrusaSlicer key, so it is stated under Orca's own name together with
    # the flag that switches it on (``enable_pressure_advance`` = 1), so the
    # stated value reaches the print as ``M900``.
    "extrusion_multiplier": "filament_flow_ratio",
    "pressure_advance": "pressure_advance",
    "enable_pressure_advance": "enable_pressure_advance",
}

# Orca's own keys a caller may state in Orca's spelling (``filament_flow_ratio``,
# ``retraction_length``), and the preset each lives on with the shape it
# takes there: every key the maps above write, read back from them so the
# two cannot disagree, plus the few that exist only on Orca's side.  A
# stated key the maps do not translate is passed through to that preset as
# written, after the translated keys, so a caller's native spelling wins
# over the same setting spelled PrusaSlicer's way.
_NATIVE_SCALAR, _NATIVE_LIST, _NATIVE_GCODE, _NATIVE_LIMITS = "scalar", "list", "gcode", "limits"
_NATIVE_HOME: dict[str, tuple[str, str]] = {
    **{dst: ("machine", _NATIVE_SCALAR) for dst in _MACHINE_SCALAR.values()},
    **{dst: ("machine", _NATIVE_LIST) for dst in _MACHINE_PER_EXTRUDER.values()},
    **{dst: ("machine", _NATIVE_GCODE) for dst in _MACHINE_GCODE.values()},
    **{dst: ("machine", _NATIVE_LIMITS) for dst in _MACHINE_LIMITS.values()},
    **{dst: ("process", _NATIVE_SCALAR) for dst in _PROCESS_SCALAR.values()},
    **{dst: ("process", _NATIVE_SCALAR) for dst in _PROCESS_SPEED.values()},
    **{dst: ("process", _NATIVE_SCALAR) for dst, _fallback in _PROCESS_ACCELERATION.values()},
    **{dst: ("filament", _NATIVE_LIST) for dst in _FILAMENT_PER_EXTRUDER.values()},
    # Orca's process-level flow ratio and its own spelling of the retraction
    # a filament carries.
    "print_flow_ratio": ("process", _NATIVE_SCALAR),
    # How the nozzle lifts, and how far it wipes along the line it just laid.
    "z_hop_types": ("machine", _NATIVE_LIST),
    _WIPE_LENGTH: ("machine", _NATIVE_LIST),
    # The first layer's infill, which Orca states apart from its walls.
    "initial_layer_infill_speed": ("process", _NATIVE_SCALAR),
    "filament_retraction_length": ("filament", _NATIVE_LIST),
}

#: The PrusaSlicer-spelled keys the maps and the rules above translate: a
#: value under one of these is handled where it is translated, never passed
#: through, even when Orca spells it the same way.
_TRANSLATED_KEYS: frozenset[str] = frozenset(
    {
        *_MACHINE_SCALAR, *_MACHINE_PER_EXTRUDER, *_MACHINE_GCODE, *_MACHINE_LIMITS,
        *_PROCESS_SCALAR, *_PROCESS_SPEED, *_PROCESS_ACCELERATION, *_FILAMENT_PER_EXTRUDER,
        "filament_max_volumetric_speed", "max_volumetric_speed", "default_acceleration",
        "first_layer_extrusion_width", _LIFT_BELOW,
    }
)

#: Orca key -> the PrusaSlicer key it is the spelling of: the maps above
#: read backwards (the first PrusaSlicer key to reach an Orca key names it),
#: so a caller's Orca spelling can be written for PrusaSlicer without a
#: second hand-kept list.  An Orca key no map reaches (``print_flow_ratio``,
#: ``filament_retraction_length``) has no PrusaSlicer twin.
_PRUSA_SPELLING: dict[str, str] = {}
for _forward in (
    _MACHINE_SCALAR, _MACHINE_PER_EXTRUDER, _MACHINE_GCODE, _MACHINE_LIMITS, _PROCESS_SCALAR,
    _PROCESS_SPEED, {src: dst for src, (dst, _fb) in _PROCESS_ACCELERATION.items()}, _FILAMENT_PER_EXTRUDER,
):
    for _src, _dst in _forward.items():
        _PRUSA_SPELLING.setdefault(_dst, _src)
del _forward, _src, _dst

#: Keys the maps above carry under Orca's own name because PrusaSlicer has
#: no setting for them: pressure advance and its switch, and the split XY
#: pair.  PrusaSlicer reads none of them.
_ORCA_ONLY_KEYS: frozenset[str] = frozenset(
    {"pressure_advance", "enable_pressure_advance", "xy_hole_compensation", "xy_contour_compensation"}
)


def prusa_key_for(key: str) -> str | None:
    """PrusaSlicer's key for a value stated under the Orca spelling *key*
    (``filament_flow_ratio`` is ``extrusion_multiplier``,
    ``retraction_length`` is ``retract_length``), the key itself when the
    two slicers spell it the same, or ``None`` when PrusaSlicer has no
    setting the maps translate from (``print_flow_ratio``,
    ``pressure_advance``: a key both spell the same but PrusaSlicer does
    not read is not a twin either).  Derived from the forward maps, never a
    second list."""
    twin = _PRUSA_SPELLING.get(key)
    if twin is None:
        return None
    # The same spelling on both sides is PrusaSlicer's own key -- except
    # the keys the maps carry under Orca's own name because PrusaSlicer has
    # no setting for them (_ORCA_ONLY_KEYS).
    if twin == key and key in _ORCA_ONLY_KEYS:
        return None
    return twin


class SpellingConflict(UnsafeSettingError):
    """One setting stated twice, under PrusaSlicer's spelling and Orca's,
    with two values.  Refused the way a line break is: a profile carrying
    both would hand each reader whichever it looks for."""


def _same_value(first: str, second: str) -> bool:
    """Whether two statements of one setting agree: numerically when both
    read as numbers (``330`` and ``330.0`` are one value), else as text."""
    if str(first) == str(second):
        return True
    a, b = judged_numbers(first, per_slot=True), judged_numbers(second, per_slot=True)
    return a is not None and a == b


def _spelling_of(key: str, home: str) -> str:
    """How *key* names the setting *home*: PrusaSlicer's own key, or
    OrcaSlicer's spelling of it."""
    return "PrusaSlicer's spelling" if key == home else f"OrcaSlicer's spelling of {home!r}"


def in_prusaslicer_spelling(settings: Mapping[str, str]) -> dict[str, str]:
    """*settings* with every key stated in Orca's spelling moved under its
    PrusaSlicer twin (:func:`prusa_key_for`), so one value is what every
    reader of the profile sees: the temperature check, the safety ceiling,
    the start routine and the slicer itself.  A key with no twin
    (``print_flow_ratio``, ``pressure_advance``) is kept as written.  The
    same setting stated both ways with two different values raises
    :class:`SpellingConflict`; stated both ways with one value (``330``
    and ``330.0`` are one value), it is kept once.  Order is the caller's,
    each key where its twin, or itself, first appeared.

    A conflict is between two values the CALLER stated.  A door that fills
    settings of its own (the speeds for a printer Kiln has no profile for,
    the empty start block a wrapped Bambu slice needs) translates the
    caller's settings here FIRST and fills only what is still unset, so
    its fill never contradicts a caller's Orca spelling of the same key."""
    out: dict[str, str] = {}
    spelled: dict[str, str] = {}
    for key, value in settings.items():
        twin = prusa_key_for(key)
        home = twin if twin is not None else key
        if home in out and not _same_value(out[home], value):
            first = spelled[home]
            raise SpellingConflict(
                f"The slicer settings state one setting twice and disagree: {first} = {out[home]} "
                f"({_spelling_of(first, home)}) and {key} = {value} ({_spelling_of(key, home)}), so it "
                "was refused and nothing was sliced. State it once, under either name."
            )
        if home not in out:
            spelled[home] = key
            out[home] = value
    for key in _PATTERN_KEYS:
        if key in out:
            out[key] = _PRUSA_PATTERNS.get(str(out[key]).strip().lower(), out[key])
    return _ironing_in_prusaslicer_spelling(out)


def _switched_on(value: Any) -> bool | None:
    """A switch setting as a bool, ``None`` when it is not one."""
    text = str(value).strip().lower()
    return True if text in {"1", "true"} else False if text in {"0", "false"} else None


def _ironing_in_prusaslicer_spelling(settings: dict[str, str]) -> dict[str, str]:
    """*settings* with Orca's one ``ironing_type`` said PrusaSlicer's way:
    surfaces named with no switch stated switch ironing on, and Orca's
    IRONING_OFF is the switch off with no surfaces named, a value
    PrusaSlicer's ``ironing_type`` does not have.  A switch stated on beside
    IRONING_OFF raises :class:`SpellingConflict`."""
    kind = settings.get(_IRONING_TYPE)
    if kind is None:
        return settings
    if not str(kind).strip():
        # A blank type names no surfaces and says nothing about ironing.
        return {key: value for key, value in settings.items() if key != _IRONING_TYPE}
    if kind.strip().lower() != IRONING_OFF:
        said = {**settings, _IRONING_TYPE: kind.strip().lower()}
        return said if _IRONING_SWITCH in said else {**said, _IRONING_SWITCH: "1"}
    if _switched_on(settings.get(_IRONING_SWITCH)):
        raise SpellingConflict(
            f"The slicer settings say {_IRONING_SWITCH} = {settings[_IRONING_SWITCH]} and "
            f"{_IRONING_TYPE} = {kind}, which disagree, so they were refused and nothing was sliced. "
            "Say whether to iron once."
        )
    return {
        (_IRONING_SWITCH if key == _IRONING_TYPE else key): ("0" if key == _IRONING_TYPE else value)
        for key, value in settings.items()
        if key != _IRONING_SWITCH
    }


def _ironing_type(settings: Mapping[str, str]) -> str | None:
    """Orca's ``ironing_type`` for what *settings* say about ironing, or
    ``None`` when they say nothing: the switch decides when it is stated,
    else the surfaces named stand as written."""
    kind = str(settings.get(_IRONING_TYPE, "")).strip().lower()
    switch = _switched_on(settings.get(_IRONING_SWITCH, ""))
    if switch is False:
        return IRONING_OFF
    if switch is True:
        return kind if kind and kind.lower() != IRONING_OFF else _IRONING_DEFAULT_TYPE
    return kind or None


# Orca types its build plates and keeps a temperature per plate, where
# PrusaSlicer has one bed (:func:`plate_temperatures`).
_PLATE_TYPES = ORCA_PLATE_TYPES

# The infill patterns the slicers spell differently.  Everything else
# passes through unchanged — they share the rest of the vocabulary (gyroid,
# grid, cubic, triangles, honeycomb, concentric, monotonic).
_FILL_PATTERN_ALIASES: dict[str, str] = {
    "rectilinear": "zig-zag",
    "stars": "grid",
    "monotoniclines": "monotonicline",
}
#: Orca's spelling of a pattern -> PrusaSlicer's, for a caller who states one.
_PRUSA_PATTERNS: dict[str, str] = {"zig-zag": "rectilinear", "monotonicline": "monotoniclines"}
_PATTERN_KEYS: tuple[str, ...] = ("fill_pattern", "top_fill_pattern", "bottom_fill_pattern")

#: The pattern of a flat top and a flat bottom when the settings state none,
#: so every slicer of the family lays them alike.
_FACE_PATTERNS: dict[str, str] = {
    "top_surface_pattern": "monotonicline",
    "bottom_surface_pattern": "monotonic",
}

# PrusaSlicer's brim types.  Any other value, Orca's
# ``auto_brim`` / ``brim_ears`` / ``painted`` among them, means PrusaSlicer's
# default ``outer_only`` here, as it does to PrusaSlicer.
_BRIM_TYPES = frozenset({"no_brim", "outer_only", "inner_only", "outer_and_inner"})
_DEFAULT_BRIM_TYPE = "outer_only"

# Filament family assumed when the settings do not say.  Kiln's bundled
# profiles are printer settings and carry no filament identity of their own;
# a slice through slice_file arrives with one written on (the declared
# material, the loaded spool, or PLA -- kiln.slicer_filament), and this is
# the default for presets built straight from a bare profile.  The
# temperatures the profile DOES carry are what actually drive the print,
# and they are translated exactly.
_DEFAULT_FILAMENT_TYPE = "PLA"

# Spelled the same on both sides, and always stated.  ``0`` is "no volumetric limit",
# PrusaSlicer's default for the very same profiles.
_FILAMENT_MAX_VOLUMETRIC_SPEED = "filament_max_volumetric_speed"

# ---------------------------------------------------------------------------
# Multicolor: one filament preset per slot plus a prime tower; the slicer_orca
# multicolor tests pin the produced file.
# ---------------------------------------------------------------------------

#: Line width as a multiple of nozzle diameter — the ~105% every slicer
#: defaults to (0.42 mm on a 0.4 mm nozzle).
_LINE_WIDTH_NOZZLE_FACTOR = 1.05

#: Process keys that must all state that width for a multicolor slice.
_LINE_WIDTH_KEYS = (
    "line_width",
    "inner_wall_line_width",
    "outer_wall_line_width",
    "top_surface_line_width",
    "sparse_infill_line_width",
    "internal_solid_infill_line_width",
    "initial_layer_line_width",
    "support_line_width",
)

#: Prime (wipe) tower geometry for multicolor slices: a 30 mm tower with
#: 30 mm³ prime volume and a 3 mm brim.
PRIME_TOWER_WIDTH_MM = 30.0
PRIME_VOLUME_MM3 = 30.0
_PRIME_TOWER_BRIM_MM = 3.0

#: Filament settings each filament's preset states for itself in a print of
#: several filaments.  The prime volume is the amount the print settings state.
PER_FILAMENT_BY_PLACE: dict[str, str] = {
    "filament_prime_volume": f"{PRIME_VOLUME_MM3:g}",
    "filament_prime_volume_nc": "60",
    "filament_enable_overhang_speed": "1",
    "override_process_overhang_speed": "0",
    "filament_bridge_speed": "25",
    "filament_printable": "3",
    "filament_tower_interface_pre_extrusion_length": "0",
    "filament_vendor": "(Undefined)",
}


@dataclass(frozen=True)
class OrcaPresets:
    """The presets one Orca slice needs, plus where they were written.

    ``filaments`` / ``filament_paths`` carry one entry per filament slot;
    a single-filament slice has exactly one.  ``filament`` and
    ``filament_path`` remain the first slot, for the callers and tests
    that predate multicolor.
    """

    machine: dict[str, Any]
    process: dict[str, Any]
    filament: dict[str, Any]
    machine_path: str | None = None
    process_path: str | None = None
    filament_path: str | None = None
    filaments: tuple[dict[str, Any], ...] = ()
    filament_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.filaments:
            object.__setattr__(self, "filaments", (self.filament,))
        if not self.filament_paths and self.filament_path:
            object.__setattr__(self, "filament_paths", (self.filament_path,))


# ---------------------------------------------------------------------------
# INI parsing
# ---------------------------------------------------------------------------


def ini_to_settings(ini_path: str) -> dict[str, str]:
    """Read a Kiln-generated PrusaSlicer ``.ini`` back into a settings dict.

    The ``.ini`` is the interface every slicing door already speaks: each of
    them resolves a profile to a temp ``.ini`` path and hands that to
    :func:`kiln.slicer.slice_file`.  Reading it back is what lets the Orca
    backend serve all of those doors without one of them being told about it.

    Deliberately not :mod:`configparser`: these files are a flat
    ``key = value`` list with no sections, and their G-code values contain
    ``%`` and ``;`` which configparser reads as interpolation and comments.
    """
    from kiln.slicer_profiles import profile_lines

    settings: dict[str, str] = {}
    with open(ini_path, encoding="utf-8", newline="") as fh:
        # One line per ``\n`` only (profile_lines): a reader that also ends
        # a line at ``\x85`` or `` `` would read a setting out of the
        # middle of a value the slicer reads whole.
        for raw_line in profile_lines(fh.read()):
            line = raw_line.strip()
            if not line or line.startswith(("#", ";", "[")):
                continue
            key, sep, value = line.partition("=")
            if not sep:
                continue
            settings[key.strip()] = value.strip()
    return settings


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def _unescape_gcode(value: str) -> str:
    r"""Turn an INI-escaped G-code value into real lines.

    PrusaSlicer's ini format carries a multi-line start/end G-code as a single
    line with literal ``\n`` sequences, and Kiln writes them that way.  JSON
    holds real newlines, so leaving the escape in place would emit a literal
    backslash-n into the machine's start G-code.
    """
    return value.replace("\\n", "\n").replace("\\r", "")


def _acceleration(settings: dict[str, str], key: str) -> float:
    """The acceleration PrusaSlicer would use for *key*, in mm/s².

    The key's own value, else its documented fallback's (``_PROCESS_ACCELERATION``),
    down to ``default_acceleration``; ``0`` means no acceleration control.
    """
    seen: set[str] = set()
    while key not in seen:
        seen.add(key)
        try:
            value = float(str(settings.get(key, "")).strip() or 0)
        except ValueError:
            value = 0.0
        if value > 0 or key == "default_acceleration":
            return max(value, 0.0)
        key = (_PROCESS_ACCELERATION.get(key) or _FAMILY_ACCELERATION.get(key) or ("", "default_acceleration"))[1]
    return 0.0


def _finite_number(value: Any) -> float | None:
    """*value* as a finite number, or ``None`` (unset, blank, not a number)."""
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _first_layer_width_mm(settings: Mapping[str, Any]) -> float | None:
    """The first layer's line width in mm, or ``None`` to leave it automatic.

    A percent is a share of the first layer's height; the width crosses in
    mm, and ``0`` (automatic) stays unstated.
    """
    raw = str(settings.get("first_layer_extrusion_width", "")).strip()
    if raw.endswith("%"):
        share = _finite_number(raw[:-1])
        height = _finite_number(settings.get("first_layer_height"))
        width = share / 100 * height if share is not None and height is not None else None
    else:
        width = _finite_number(raw)
    return width if width is not None and width > 0 else None


def _positive(value: str) -> float | None:
    """*value* as a number above zero, else ``None`` (zero means no limit)."""
    try:
        number = float(value)
    except ValueError:
        return None
    return number if number > 0 else None


def _lift_ceiling_mm(settings: Mapping[str, Any]) -> float | None:
    """The highest layer, in mm, the nozzle lifts on for *settings*, or
    ``None`` when they ask for no lift.

    The stated ``retract_lift_below``, where 0 and unstated both mean every
    layer; never so high that a lift would take the nozzle past the
    printer's own height.
    """
    lift = _positive(_as_list(str(settings.get("retract_lift") or settings.get("z_hop") or "0"))[0])
    if lift is None:
        return None
    stated = _positive(_as_list(str(settings.get(_LIFT_BELOW, "0")))[0])
    height = _positive(_as_list(str(settings.get("max_print_height", "0")))[0])
    if height is not None and height <= lift:
        return 0.0
    reach = height - lift if height is not None else None
    return min(value for value in (stated, reach, _EVERY_LAYER_MM) if value is not None)


def drawn_brim_type(settings: dict[str, str]) -> str:
    """The ``brim_type`` that draws what PrusaSlicer would draw for *settings*.

    ``no_brim`` when the settings ask for no brim width (or state none --
    PrusaSlicer's default width is 0); otherwise the stated type when
    PrusaSlicer knows it, else ``outer_only``, PrusaSlicer's reading of an
    unstated or foreign type.  Never ``auto_brim``: that is the slicer
    choosing a brim nobody asked for.  All three slicers spell
    the four types the same, so this is also what any of them draws from
    these settings.
    """
    if _positive(str(settings.get("brim_width", "0")).strip() or "0") is None:
        return "no_brim"
    stated = str(settings.get("brim_type", "")).strip().lower()
    return stated if stated in _BRIM_TYPES else _DEFAULT_BRIM_TYPE


def outside_brim_mm(settings: dict[str, str]) -> float:
    """How far past the part's outside the brim *settings* ask for reaches,
    in mm: its width when it is drawn round the outside
    (:func:`drawn_brim_type`), 0 for none or for one only inside the part's
    holes.  What the first layer occupies beyond the part itself, for every
    check that keeps something else -- the bed's edge, a prime tower -- clear
    of it."""
    if drawn_brim_type(settings) not in ("outer_only", "outer_and_inner"):
        return 0.0
    return _positive(str(settings.get("brim_width", "0")).strip()) or 0.0


def _as_list(value: str) -> list[str]:
    """One-item list, the shape Orca uses for every per-extruder value.

    A PrusaSlicer vector (``1.75,1.75,1.75,1.75`` or ``PLA;PLA``) collapses
    to its first slot: the presets emitted here are single-extruder by
    contract (the module docstring's crash is the multi-extruder path), and
    a comma-joined string inside a one-item list is a value Orca cannot
    read at all.
    """
    first = re.split(r"[,;]", str(value), maxsplit=1)[0].strip()
    return [first if first else str(value)]


def _extruding_relative(settings: dict[str, str]) -> dict[str, str]:
    """A copy of *settings* that extrudes in relative distances, reset
    every layer, for a slice with a prime tower.  A layer G-code of the profile's own is kept
    after the reset."""
    relative = dict(settings)
    relative["use_relative_e_distances"] = "1"
    ensure_layer_e_reset(relative)
    return relative


#: The three presets a nozzle record's ``preset_extras`` may add to.
_EXTRAS_PRESETS: tuple[str, ...] = ("machine", "process", "filament")


class PresetExtrasError(UnsafeSettingError):
    """A nozzle record whose ``preset_extras`` are not the shape this
    writer lays over a preset, refused before any preset is written."""


def _preset_extras(nozzles: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """The ``preset_extras`` of *nozzles*, by preset, checked.

    Each of ``machine`` / ``process`` / ``filament`` is a mapping of setting
    name to a string or a list of strings.  A name is held to the rules
    every other setting is (:func:`refuse_unsafe_settings`: the shape of a
    name, never a program to run), and may not command a heater: a
    temperature is stated in the settings, where it is checked against the
    printer.  Anything else raises :class:`PresetExtrasError` or the
    setting rule's own error.
    """
    raw = (nozzles or {}).get("preset_extras")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise PresetExtrasError("The printer's nozzle record has preset extras Kiln cannot read, so nothing was sliced.")
    extras: dict[str, dict[str, Any]] = {}
    for preset, body in raw.items():
        if preset not in _EXTRAS_PRESETS or not isinstance(body, Mapping):
            raise PresetExtrasError(
                f"The printer's nozzle record has preset extras for {str(preset)!r}, which is not a "
                "preset Kiln writes, so nothing was sliced."
            )
        # Names only: an extra's value is written as JSON, where a G-code
        # value keeps its real line breaks.
        refuse_unsafe_settings(dict.fromkeys(body, ""))
        for key, value in body.items():
            if key in TEMPERATURE_KEYS or (prusa_key_for(key) or key) in TEMPERATURE_KEYS:
                raise PresetExtrasError(
                    f"The printer's nozzle record sets the temperature {key!r} outside the settings "
                    "Kiln checks against the printer, so nothing was sliced."
                )
            listed = isinstance(value, list) and all(isinstance(item, str) for item in value)
            if not (isinstance(value, str) or listed):
                raise PresetExtrasError(
                    f"The printer's nozzle record gives {key!r} a value that is neither text nor a "
                    "list of text, so nothing was sliced."
                )
        extras[preset] = {key: (list(value) if isinstance(value, list) else value) for key, value in body.items()}
    return extras


#: Every machine setting Orca keeps one entry of per nozzle.
_PER_NOZZLE_KEYS: tuple[str, ...] = (*_MACHINE_PER_EXTRUDER.values(), _LIFT_BELOW, "z_hop_types", _WIPE_LENGTH)


def _for_nozzle_positions(machine: dict[str, Any], positions: int) -> None:
    """Widen, in place, each per-extruder value of *machine* that holds one
    entry to *positions* entries of it."""
    for key in _PER_NOZZLE_KEYS:
        value = machine.get(key)
        if isinstance(value, list) and len(value) == 1:
            machine[key] = value * positions


#: A nozzle's pull-back, by machine setting, and the filament setting that
#: takes the place of each.
_PULL_BACK: tuple[str, ...] = ("retraction_length", "retraction_speed", "deretraction_speed")

#: A setting of a filament a caller may state under another slicer's names.
_ALSO_STATED_AS: dict[str, tuple[str, ...]] = {
    "chamber_temperatures": ("chamber_temperature", "chamber_minimal_temperature"),
}


def _pull_back_stated(stated: Collection[str]) -> set[str]:
    """The settings of :data:`_PULL_BACK`, and the filament's own of each,
    that the caller chose (*stated*), as this family spells them."""
    names = (*_PULL_BACK, *(f"filament_{key}" for key in _PULL_BACK))
    return {name for name in names if name in stated or (prusa_key_for(name) or name) in stated}


def _at_most(value: Any, asked: Any) -> Any:
    """A served setting of one number per nozzle, *value*, with each number no higher than the one this
    slice states, *asked*.  Anything else is *value* as it is."""
    most = _positive(asked) if isinstance(asked, str) else None
    numbers = [_positive(one) for one in value] if isinstance(value, list) else []
    if most is None or not numbers or None in numbers:
        return value
    return [one if number <= most else asked for one, number in zip(value, numbers, strict=True)]


#: The machine setting Kiln writes its own per-layer step into: its
#: ``layer_gcode``, as this family spells it.
_PER_LAYER = _MACHINE_GCODE["layer_gcode"]


def _routines(routines: Mapping[str, str] | None, machine: Mapping[str, Any]) -> dict[str, str]:
    """*routines* checked for the machine preset *machine*: each name a
    routine's (``*_gcode``) and held to the rule every setting name is
    (:func:`refuse_unsafe_settings`), each value text.  A routine's value
    keeps its real line breaks: it is written as JSON.

    A per-layer routine runs after Kiln's own per-layer step, never in its
    place: its value is the step *machine* states, then the routine.  Every
    other routine takes the place of the preset's own.
    """
    if not routines:
        return {}
    refuse_unsafe_settings(dict.fromkeys(routines, ""))
    for key, value in routines.items():
        if not str(key).endswith("_gcode") or not isinstance(value, str):
            raise PresetExtrasError(
                f"The printer's routine {key!r} is not a routine Kiln writes into a preset, so nothing was sliced."
            )
    out = dict(routines)
    own = str(machine.get(_PER_LAYER) or "").rstrip("\n")
    theirs = out.get(_PER_LAYER)
    if theirs is not None and own.strip() and not theirs.startswith(own):
        out[_PER_LAYER] = f"{own}\n{theirs}"
    return out


def plate_temperatures(
    settings: Mapping[str, Any], maker: Any = None, *, maker_values: bool = False, stated: Collection[str] = (),
) -> dict[str, list[str]]:
    """The filament preset's bed temperature for each build plate, by setting
    name (``cool_plate_temp``, ``cool_plate_temp_initial_layer``, ...).

    The one place Kiln decides them.  Every plate of :data:`ORCA_PLATE_TYPES`
    gets the settings' ``bed_temperature`` and ``first_layer_bed_temperature``.
    *maker* is the maker's own facts for this filament on this printer
    (:class:`kiln.maker_slicer.MakerFilament`): a plate it says the filament
    must not be printed on keeps the maker's 0 on both of its settings,
    whichever plate it is, so no usable temperature is written there and the
    slicer's own check of the chosen plate still has the maker's mark.
    With *maker_values*, a plate the maker states a temperature for gets
    the maker's, and Kiln's one value stays only where the maker states
    none: the slice whose whole file the maker's slicer writes.  *stated*
    names the settings the caller chose: a bed temperature among them is
    theirs, and every plate the maker allows gets it.
    """
    out: dict[str, list[str]] = {}
    bed = settings.get("bed_temperature")
    bed_first = settings.get("first_layer_bed_temperature", bed)
    for plate in _PLATE_TYPES:
        if bed is not None:
            out[f"{plate}_temp"] = _as_list(str(bed))
        if bed_first is not None:
            out[f"{plate}_temp_initial_layer"] = _as_list(str(bed_first))
    if maker_values and not set(stated).intersection(CONCEPT_KEYS["bed"]):
        for plate, (theirs, theirs_first) in (getattr(maker, "plates", None) or {}).items():
            if plate not in _PLATE_TYPES:
                continue
            if theirs:
                out[f"{plate}_temp"] = [f"{theirs:g}"]
            if theirs_first:
                out[f"{plate}_temp_initial_layer"] = [f"{theirs_first:g}"]
    for plate in getattr(maker, "unsupported", ()) or ():
        out[f"{plate}_temp"] = ["0"]
        out[f"{plate}_temp_initial_layer"] = ["0"]
    return out


def settings_to_orca_presets(
    settings: dict[str, str],
    *,
    name: str = "kiln",
    filament_colors: Sequence[str] | None = None,
    wipe_tower_xy: tuple[float, float] | None = None,
    wipe_tower_width_mm: float | None = None,
    nozzles: Mapping[str, Any] | None = None,
    routines: Mapping[str, str] | None = None,
    makers: Sequence[Any] | None = None,
    bed_type_name: str | None = None,
    maker_plate_values: bool = False,
    machine_facts: Mapping[str, Any] | None = None,
    process_facts: Mapping[str, Any] | None = None,
    stated: Collection[str] = (),
) -> OrcaPresets:
    """Translate Kiln's flat PrusaSlicer settings into Orca presets.

    Args:
        settings: PrusaSlicer-keyed settings, as bundled in
            ``slicer_profiles.json`` or parsed back out of a generated ini.
        name: Base name for the emitted presets.  The machine's name is what
            the process and filament declare themselves compatible with, so
            all three are derived from this one string.
        filament_colors: One display hex per filament SLOT.  Two-plus
            entries switch on multicolor emission: one filament preset
            per slot (identical but for name and ``filament_colour``),
            plus the prime-tower and line-width process keys the painted
            path needs — see the multicolor block comment above.  ``None``
            or a single entry emits the classic single filament, in that
            entry's color when there is one.
        wipe_tower_xy: Prime tower corner position in bed coordinates;
            multicolor slices place it explicitly.  Ignored for
            single-filament.
        wipe_tower_width_mm: The tower's width along X when the placement
            chose one; :data:`PRIME_TOWER_WIDTH_MM` otherwise.
        nozzles: The printer's nozzle record
            (:func:`kiln.slicer_profiles.nozzles_of`).  One sliced for two
            or more nozzle positions widens the machine's per-extruder
            values to that many entries and lays the record's served preset
            extras over the presets, the filament's onto every filament
            preset.  ``None``, or a record sliced for one position, leaves
            the presets exactly as they are without it.
        routines: The printer's own routines, by machine setting name, as
            its maker's slicer holds them (:mod:`kiln.maker_slicer`): the
            last word on the machine preset's routines, except that a
            per-layer routine runs after Kiln's own per-layer step.  Each
            name is held to the rule every setting name is.
        makers: The maker's own facts for each filament slot's filament
            (:class:`kiln.maker_slicer.MakerFilament` or ``None``), in slot
            order; the first is the single filament's.  Each slot's plate
            temperatures follow them (:func:`plate_temperatures`).
        bed_type_name: The plate the print is for, as this slicer is told it
            (:data:`kiln.maker_slicer.PLATE_SETTING_NAMES`); written as the
            process preset's ``curr_bed_type``.  ``None`` leaves the
            slicer's own default plate.
        process_facts: The maker's own settings of the print, for a file of
            more than one filament its slicer writes whole
            (:func:`kiln.maker_slicer.whole_file_process_facts`); a setting
            the caller states by that name is the caller's.
        stated: The names of the settings the caller chose
            (:attr:`kiln.slicer_profiles.ProfileOrigin.stated`): a bed
            temperature among them is kept on every plate the maker allows
            (:func:`plate_temperatures`).

    Returns:
        An :class:`OrcaPresets` with the preset bodies filled in.

    Raises:
        UnsafeSettingError: A setting, or a preset extra, this writer
            refuses to serialize.
    """
    # The same refusal as the .ini writer (kiln.slicer_profiles), at this
    # writer: a key or value carrying a line break is never serialized.
    refuse_unsafe_settings(settings)
    machine_name = f"{name}_machine"
    multicolor = bool(filament_colors) and len(filament_colors) >= 2
    if multicolor and wipe_tower_xy is not None:
        settings = _extruding_relative(settings)

    # --- machine -------------------------------------------------------
    machine: dict[str, Any] = {
        "type": "machine",
        "name": machine_name,
        # Written as "system" so Orca accepts the generated process and
        # filament presets as compatible with this machine.
        "from": "system",
        "instantiation": "true",
        "printer_technology": "FFF",
        "printer_model": name,
        "printer_variant": str(settings.get("nozzle_diameter", "0.4")),
    }
    for src, dst in _MACHINE_SCALAR.items():
        if src in settings:
            machine[dst] = str(settings[src])
    for src, dst in _MACHINE_PER_EXTRUDER.items():
        if src in settings:
            machine[dst] = _as_list(settings[src])
    for src, dst in _MACHINE_GCODE.items():
        if src in settings:
            machine[dst] = _unescape_gcode(str(settings[src]))

    # A stated wipe length is a wipe asked for; PrusaSlicer has no length to
    # state.
    if _positive(_as_list(str(settings.get(_WIPE_LENGTH, "0")))[0]) is not None:
        machine.setdefault("wipe", ["1"])
    below = _lift_ceiling_mm(settings)
    if below == 0:
        machine["z_hop"] = ["0"]
    elif below is not None:
        machine[_LIFT_BELOW] = [f"{below:g}"]
        # A lift the settings ask for is one between layers too, unless they
        # say otherwise.
        machine.setdefault(_MACHINE_PER_EXTRUDER["retract_layer_change"], ["1"])

    # Stated either way, so both slicers read a profile that never
    # mentioned it alike.
    machine.setdefault("use_relative_e_distances", str(settings.get("use_relative_e_distances", "0")))

    if "bed_shape" in settings:
        # "0x0,220x0,220x220,0x220" -> ["0x0", "220x0", "220x220", "0x220"]
        corners = [c.strip() for c in str(settings["bed_shape"]).split(",") if c.strip()]
        if corners:
            machine["printable_area"] = corners

    # Limits the settings state are translated, and they reach the
    # G-code only when the settings say so; stated either way.
    for src, dst in _MACHINE_LIMITS.items():
        if src in settings:
            machine[dst] = [p.strip() for p in str(settings[src]).split(",") if p.strip()]
    usage = str(settings.get("machine_limits_usage", "")).strip()
    machine["emit_machine_limits_to_gcode"] = "1" if usage == "emit_to_gcode" else "0"

    # --- process -------------------------------------------------------
    process: dict[str, Any] = {
        "type": "process",
        "name": f"{name}_process",
        "from": "system",
        "instantiation": "true",
        "compatible_printers": [machine_name],
        "compatible_printers_condition": "",
    }
    for src, dst in _PROCESS_SCALAR.items():
        if src in settings:
            process[dst] = str(settings[src])
    # Stated on every slice, brim or not: left out, Orca's auto brim decides.
    process["brim_type"] = drawn_brim_type(settings)
    # PrusaSlicer's threshold 0 means "detect the angle"; Orca has no such
    # setting, so only a stated angle crosses and 0 leaves Orca's own.
    threshold = _positive(str(settings.get("support_material_threshold", "")))
    if threshold:
        process["support_threshold_angle"] = f"{threshold:g}"
    # PrusaSlicer's support STYLE is Orca's support TYPE: organic supports
    # are Orca's tree supports; snug and grid are its normal supports.
    # PrusaSlicer's support_material_auto off is Orca's manual: supports
    # only where they are painted.
    style = str(settings.get("support_material_style", "")).strip().lower()
    painted_only = str(settings.get("support_material_auto", "")).strip() == "0"
    if style or painted_only:
        shape = "tree" if style == "organic" else "normal"
        process["support_type"] = f"{shape}({'manual' if painted_only else 'auto'})"
    for src, dst in _PROCESS_SPEED.items():
        raw = str(settings.get(src, "")).strip()
        if raw.endswith("%"):
            resolved = speed_mm_s(settings, src)
            if resolved is None:
                # A percentage of a speed nobody stated: Orca's own value
                # stands rather than a number made up here.
                continue
            raw = f"{round(resolved, 2):g}"
        if raw:
            process[dst] = raw
    # The first layer's infill: PrusaSlicer prints it at first_layer_infill_speed,
    # where 0 or unstated means the first-layer speed.  The Orca family states
    # it apart from the first layer's walls, with a default of its own, so the
    # same speed is handed over.
    first_infill = speed_mm_s(settings, "first_layer_infill_speed") or speed_mm_s(settings, "first_layer_speed")
    if first_infill:
        process["initial_layer_infill_speed"] = f"{round(first_infill, 2):g}"

    # Every role is written out, stated or not: the stated value, else its
    # fallback, down to the default; "0" throughout when no default is
    # stated, and the printer keeps its own.
    default_accel = _acceleration(settings, "default_acceleration")
    process["default_acceleration"] = f"{default_accel:g}"
    role_accels = {
        src: _acceleration(settings, src) if default_accel else 0.0
        for src in (*_PROCESS_ACCELERATION, *_FAMILY_ACCELERATION)
    }
    for src, (dst, _fallback) in (*_PROCESS_ACCELERATION.items(), *_FAMILY_ACCELERATION.items()):
        process[dst] = f"{role_accels[src]:g}"
    if default_accel:
        # A machine limit the settings do not state is set to the highest
        # acceleration they ask for, so every stated acceleration reaches
        # the G-code as asked; the printer's firmware stays the real ceiling.
        ceiling = f"{max(default_accel, *role_accels.values()):g}"
        for key in _ACCELERATION_CLAMP_LIMITS:
            if key not in settings:
                machine[key] = [ceiling, ceiling]

    ironing = _ironing_type(settings)
    if ironing is not None:
        process[_IRONING_TYPE] = ironing

    for key, pattern in _FACE_PATTERNS.items():
        process.setdefault(key, pattern)
    for key in ("sparse_infill_pattern", *_FACE_PATTERNS):
        if key in process:
            process[key] = _FILL_PATTERN_ALIASES.get(process[key], process[key])

    # PrusaSlicer's single XY compensation, as Orca's pair, unless the
    # settings state the pair themselves (see _XY_SIZE_COMPENSATION).
    single = _finite_number(settings.get(_XY_SIZE_COMPENSATION))
    if single is not None:
        process.setdefault("xy_contour_compensation", f"{single:g}")
        process.setdefault("xy_hole_compensation", f"{-single:g}")

    first_width = _first_layer_width_mm(settings)
    if first_width is not None:
        process["initial_layer_line_width"] = f"{first_width:g}"

    if multicolor or nozzle_positions(nozzles) >= 2:
        # Each line as wide as the nozzle lays it.
        try:
            nozzle = float(settings.get("nozzle_diameter", "0.4"))
        except (TypeError, ValueError):
            nozzle = 0.4
        width = f"{nozzle * _LINE_WIDTH_NOZZLE_FACTOR:.2f}"
        for key in _LINE_WIDTH_KEYS:
            process.setdefault(key, width)
        # Prime tower: enabled only together with a placement.  A caller
        # that states no placement gets no tower, and every color still
        # prints, purged into the object.
        if multicolor and wipe_tower_xy is not None:
            process["enable_prime_tower"] = "1"
            process["prime_tower_width"] = f"{wipe_tower_width_mm or PRIME_TOWER_WIDTH_MM:g}"
            process["prime_volume"] = f"{PRIME_VOLUME_MM3:g}"
            process["prime_tower_brim_width"] = f"{_PRIME_TOWER_BRIM_MM:g}"
            process["wipe_tower_x"] = f"{wipe_tower_xy[0]:.2f}"
            process["wipe_tower_y"] = f"{wipe_tower_xy[1]:.2f}"

    # --- filament ------------------------------------------------------
    # The settings' own type when stated (PrusaSlicer's ";"-joined vector,
    # first slot), else the default.
    filament_type = (
        str(settings.get("filament_type", "")).split(";")[0].split(",")[0].strip()
        or _DEFAULT_FILAMENT_TYPE
    )
    filament: dict[str, Any] = {
        "type": "filament",
        "name": f"{name}_filament",
        "from": "system",
        "instantiation": "true",
        "filament_type": [filament_type],
        "compatible_printers": [machine_name],
        "compatible_printers_condition": "",
    }
    for src, dst in _FILAMENT_PER_EXTRUDER.items():
        if src in settings:
            filament[dst] = _as_list(settings[src])
    # A pressure advance stated without its switch is asked for, so the
    # switch is turned on for the slice.  A switch the settings state is
    # theirs either way.
    if "pressure_advance" in settings and "enable_pressure_advance" not in settings:
        filament["enable_pressure_advance"] = ["1"]

    # Stated outright, like use_relative_e_distances above: a profile that
    # names a limit gets that limit, and one that says nothing gets 0 (no
    # limit), so both slicers slice it alike.  The value carried is the
    # lower of the filament's limit and the hotend's print-level ceiling
    # (kiln.slicer_profiles._ensure_flow_ceiling).
    limits = [
        value
        for key in (_FILAMENT_MAX_VOLUMETRIC_SPEED, "max_volumetric_speed")
        if (value := _positive(_as_list(settings.get(key, "0"))[0])) is not None
    ]
    filament[_FILAMENT_MAX_VOLUMETRIC_SPEED] = [f"{min(limits):g}" if limits else "0"]

    slot_makers = list(makers or ())
    filament.update(plate_temperatures(
        settings, slot_makers[0] if slot_makers else None, maker_values=maker_plate_values, stated=stated,
    ))
    # The settings the maker's routines read about the filament, wherever the
    # settings above state none of their own.
    from_maker: set[str] = set()
    ours = set(filament)
    if (maker_plate_values or nozzle_positions(nozzles) >= 2) and slot_makers:
        for key, value in (getattr(slot_makers[0], "facts", None) or {}).items():
            if key in filament:
                continue
            own = next((str(settings[name]) for name in (key, *_ALSO_STATED_AS.get(key, ())) if name in settings), None)
            if own is not None:
                # The slice's own, in the shape the maker's preset keeps it.
                filament[key] = _as_list(own) if isinstance(value, list) else own
            else:
                filament[key] = value
                from_maker.add(key)
    if bed_type_name:
        process["curr_bed_type"] = bed_type_name

    # --- keys stated in Orca's own spelling (_NATIVE_HOME) --------------
    # Last, so a caller's native spelling wins over the translated one.  A
    # key the maps translate from is theirs, whatever it is also spelled on
    # this side (nozzle_diameter, pressure_advance, the volumetric limit).
    bodies = {"machine": machine, "process": process, "filament": filament}
    for key, value in settings.items():
        home = _NATIVE_HOME.get(key)
        if home is None or key in _TRANSLATED_KEYS:
            continue
        preset, shape = home
        text = str(value)
        if shape == _NATIVE_LIST:
            bodies[preset][key] = _as_list(text)
        elif shape == _NATIVE_LIMITS:
            bodies[preset][key] = [p.strip() for p in text.split(",") if p.strip()]
        elif shape == _NATIVE_GCODE:
            bodies[preset][key] = _unescape_gcode(text)
        else:
            bodies[preset][key] = text

    # --- more than one nozzle position ----------------------------------
    # After everything above, so a served extra is the last word on its key.
    positions = nozzle_positions(nozzles)
    served_filament: set[str] = set()
    served_machine: set[str] = set()
    if positions >= 2:
        extras = _preset_extras(nozzles)
        _for_nozzle_positions(machine, positions)
        if "process" in extras:
            extras["process"] = {key: _at_most(value, process.get(key)) for key, value in extras["process"].items()}
        # A pull-back the caller stated is theirs at every nozzle.
        theirs = _pull_back_stated(stated)
        for preset in _EXTRAS_PRESETS:
            bodies[preset].update({key: value for key, value in extras.get(preset, {}).items() if key not in theirs})
        served_filament, served_machine = (set(extras.get(preset, {})) - theirs for preset in ("filament", "machine"))
    machine.update(_routines(routines, machine))
    # The maker's own settings of the printer, for a file its slicer writes
    # whole or one for more than one nozzle; a setting the caller states by
    # that name is the caller's, and a served one stands.
    if machine_facts:
        refuse_unsafe_settings(dict.fromkeys(machine_facts, ""))
        machine.update({
            key: value for key, value in machine_facts.items() if key not in settings and key not in served_machine
        })
    if process_facts:
        refuse_unsafe_settings(dict.fromkeys(process_facts, ""))
        process.update({key: value for key, value in process_facts.items() if key not in settings})

    if not multicolor:
        if filament_colors:
            filament["filament_colour"] = [str(filament_colors[0])]  # spelling-ok: slicer key
        return OrcaPresets(machine=machine, process=process, filament=filament)

    # One preset per slot, identical but for identity, color, and any
    # filament value the settings state once per slot (_per_slot_filament).
    # Every per-filament vector stays one item long within each file, and
    # each file states filament_is_support and the settings of
    # PER_FILAMENT_BY_PLACE.
    own = _per_slot_filament(settings, len(filament_colors), keep=served_filament)
    filaments: list[dict[str, Any]] = []
    for i, color in enumerate(filament_colors, start=1):
        slot = dict(filament)
        slot.update(own[i - 1])
        if len(slot_makers) >= 2:
            maker = slot_makers[i - 1] if i <= len(slot_makers) else None
            for_slot = plate_temperatures(settings, maker, maker_values=maker_plate_values, stated=stated)
            slot.update({k: v for k, v in for_slot.items() if k not in served_filament})
            theirs = getattr(maker, "facts", None) or {}
            if positions >= 2:
                # Each filament's own maker's facts, never another's.
                slot = {k: v for k, v in slot.items() if k not in from_maker or k in served_filament}
                kept = ours | served_filament | set(settings) | {
                    key for key, names in _ALSO_STATED_AS.items() if not settings.keys().isdisjoint(names)
                }
                slot.update({k: v for k, v in theirs.items() if k not in kept})
            else:
                slot.update({k: v for k, v in theirs.items() if k in from_maker})
        slot["name"] = f"{name}_filament_{i}"
        slot["filament_colour"] = [str(color)]  # spelling-ok: slicer key
        slot["filament_is_support"] = ["0"]
        for key, value in PER_FILAMENT_BY_PLACE.items():
            slot.setdefault(key, [value])
        filaments.append(slot)
    return OrcaPresets(
        machine=machine,
        process=process,
        filament=filaments[0],
        filaments=tuple(filaments),
    )


def _per_slot_filament(settings: Mapping[str, Any], slots: int, *, keep: set[str]) -> list[dict[str, list[str]]]:
    """Per filament slot, the filament preset values it carries of its own:
    each filament setting (its ``filament_type`` and the
    :data:`_FILAMENT_PER_EXTRUDER` keys) whose value states exactly one entry
    per slot, PrusaSlicer's per-extruder vector (``220,250``,
    ``PLA;PLA-CF``).  A value with any other count is the same in every slot,
    and an Orca key in *keep* is left as it stands."""
    own: list[dict[str, list[str]]] = [{} for _ in range(slots)]
    pairs = [("filament_type", "filament_type"), *_FILAMENT_PER_EXTRUDER.items()]
    for src, dst in pairs:
        if src not in settings or dst in keep:
            continue
        pieces = [piece.strip() for piece in re.split(r"[,;]", str(settings[src]))]
        if len(pieces) != slots or not all(pieces):
            continue
        for slot, piece in enumerate(pieces):
            own[slot][dst] = [piece]
    return own


def write_orca_presets(
    settings: dict[str, str],
    out_dir: str,
    *,
    name: str = "kiln",
    filament_colors: Sequence[str] | None = None,
    wipe_tower_xy: tuple[float, float] | None = None,
    wipe_tower_width_mm: float | None = None,
    nozzles: Mapping[str, Any] | None = None,
    routines: Mapping[str, str] | None = None,
    makers: Sequence[Any] | None = None,
    bed_type_name: str | None = None,
    maker_plate_values: bool = False,
    machine_facts: Mapping[str, Any] | None = None,
    process_facts: Mapping[str, Any] | None = None,
    stated: Collection[str] = (),
) -> OrcaPresets:
    """Serialize *settings* to preset files in *out_dir*.

    Returns the same :class:`OrcaPresets` with its ``*_path`` fields filled
    in, ready to be handed to ``--load-settings`` / ``--load-filaments``.
    Multicolor (see :func:`settings_to_orca_presets`) writes one filament
    file per slot; ``filament_paths`` lists them in slot order.
    """
    presets = settings_to_orca_presets(
        settings,
        name=name,
        filament_colors=filament_colors,
        wipe_tower_xy=wipe_tower_xy,
        wipe_tower_width_mm=wipe_tower_width_mm,
        nozzles=nozzles,
        routines=routines,
        makers=makers,
        bed_type_name=bed_type_name,
        maker_plate_values=maker_plate_values,
        machine_facts=machine_facts,
        process_facts=process_facts,
        stated=stated,
    )
    os.makedirs(out_dir, mode=0o700, exist_ok=True)

    paths: dict[str, str] = {}
    for kind, body in (
        ("machine", presets.machine),
        ("process", presets.process),
    ):
        path = os.path.join(out_dir, f"{name}_{kind}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(body, fh, indent=1)
        paths[kind] = path

    filament_paths: list[str] = []
    single = len(presets.filaments) == 1
    for i, body in enumerate(presets.filaments, start=1):
        # The single-filament file keeps its historical name so nothing
        # downstream of a plain slice changes.
        suffix = "filament" if single else f"filament_{i}"
        path = os.path.join(out_dir, f"{name}_{suffix}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(body, fh, indent=1)
        filament_paths.append(path)

    logger.debug("Wrote Orca presets for %s to %s", name, out_dir)
    return replace(
        presets,
        machine_path=paths["machine"],
        process_path=paths["process"],
        filament_path=filament_paths[0],
        filament_paths=tuple(filament_paths),
    )
