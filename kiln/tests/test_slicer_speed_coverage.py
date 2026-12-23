"""Every feature prints at the profile's own pace, never at the slicer's.

Every feature in the emitted G-code prints at a speed the profile states or
Kiln derives, never at a slicer default.  The ledger and effective-profile
checks need no slicer and run everywhere, CI included.  The slicer-backed
checks read the real G-code of every bundled profile and skip only where no
slicer is installed; the Orca backend (:mod:`kiln.slicer_orca`) is checked
the same way.
"""

from __future__ import annotations

import math
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

import kiln.slicer_profiles as sp_mod
from kiln.slicer_orca import ini_to_settings, settings_to_orca_presets
from kiln.slicer_profiles import (
    get_slicer_profile,
    list_slicer_profiles,
    profile_with_overrides,
    resolve_slicer_profile,
    speed_mm_s,
)


def _profiles_in_hand() -> list[str]:
    """The roster printers whose own profile this process holds.

    A printer's slicer profile is its served record; here
    that is every printer with kiln-pro's catalog on this computer (the
    pre-push pace gate's run) and only the generic profile and the session's
    synthetic printers without it (public CI).  A roster printer with no
    record slices with the generic profile, which is judged once under its
    own name, never 70 more times under theirs.
    """
    return [pid for pid in list_slicer_profiles() if get_slicer_profile(pid).id == pid]


def _real_profiles_in_hand(*printer_ids: str) -> list[str]:
    """Of *printer_ids*, the ones whose own record is in hand, or a skip."""
    held = [pid for pid in printer_ids if get_slicer_profile(pid).id == pid]
    if not held:
        pytest.skip(f"no record for {', '.join(printer_ids)} here: public CI holds no real printer's profile")
    return held

# ---------------------------------------------------------------------------
# The ledger: every speed and acceleration PrusaSlicer documents, decided
# ---------------------------------------------------------------------------

#: Every bundled profile states these.
STATED: frozenset[str] = frozenset(
    {
        "perimeter_speed",
        "external_perimeter_speed",
        "infill_speed",
        "first_layer_speed",
        "travel_speed",
        "retract_speed",
    }
)

#: Absent from a profile, these are derived from the stated ones
#: (:func:`kiln.slicer_profiles._ensure_speed_coverage`).
DERIVED: frozenset[str] = frozenset(
    {
        "solid_infill_speed",
        "top_solid_infill_speed",
        "gap_fill_speed",
        "small_perimeter_speed",
    }
)

_NO_ACCELERATION = (
    "The default is stated for a printer whose own start sequence sets one "
    "(slicer_profiles._ensure_acceleration_coverage), and a role by the "
    "printer's record; otherwise none, and the printer keeps its own.  "
    "Either way the same values reach every slicer."
)
_ESTIMATE_ONLY = (
    "Used for the time estimate only (machine_limits_usage defaults to "
    "time_estimate_only) -- never written into the G-code.  Where the maker's "
    "own start sequence states them, Kiln reads them from it "
    "(slicer_profiles._ensure_estimate_motion); otherwise the slicer's stand."
)
_MULTI_MATERIAL = "Filament loading, cooling and ramming moves of a multi-material unit."

#: The slicer's own default stands, for the reason given.
SLICER_DEFAULT: dict[str, str] = {
    "bridge_speed": "Bridges are paced by cooling and sag, not by the machine.",
    "over_bridge_speed": "0 means the solid infill speed, which is derived.",
    "overhang_speed_0": "Dynamic overhang slowdown: slow on purpose.",
    "overhang_speed_1": "Dynamic overhang slowdown: slow on purpose.",
    "overhang_speed_2": "Dynamic overhang slowdown: slow on purpose.",
    "overhang_speed_3": "Dynamic overhang slowdown: slow on purpose.",
    "ironing_speed": "Ironing is off unless asked for, and slow is its point.",
    "support_material_speed": (
        "Supports are off in every bundled profile; a door that turns them on "
        "prints them at 60 mm/s.  Slower than a fast machine's pace -- an "
        "open decision, not an oversight."
    ),
    "support_material_interface_speed": "100% of the support speed.",
    "first_layer_infill_speed": (
        "0 means the first-layer speed, which is stated; the Orca family, "
        "which has its own default for it, is handed that speed."
    ),
    "first_layer_speed_over_raft": "Only over a raft, where adhesion sets the pace.",
    "travel_speed_z": "0 means the travel speed, which is stated.",
    "deretract_speed": "0 means the retract speed, which is stated.",
    "filament_retract_speed": "Unset per filament: the printer's retract speed applies.",
    "filament_deretract_speed": "Unset per filament: the printer's speed applies.",
    "max_print_speed": "Only caps speeds set to 0 (auto); no bundled profile uses auto.",
    "min_print_speed": "The floor cooling may slow a short layer to -- a cooling rule, not a pace.",
    "filament_infill_max_speed": "0 means no cap.",
    "filament_infill_max_crossing_speed": "0 means no cap.",
    "filament_cooling_final_speed": _MULTI_MATERIAL,
    "filament_cooling_initial_speed": _MULTI_MATERIAL,
    "filament_loading_speed": _MULTI_MATERIAL,
    "filament_loading_speed_start": _MULTI_MATERIAL,
    "filament_stamping_loading_speed": _MULTI_MATERIAL,
    "filament_unloading_speed": _MULTI_MATERIAL,
    "filament_unloading_speed_start": _MULTI_MATERIAL,
    "default_acceleration": _NO_ACCELERATION,
    "perimeter_acceleration": _NO_ACCELERATION,
    "external_perimeter_acceleration": _NO_ACCELERATION,
    "infill_acceleration": _NO_ACCELERATION,
    "solid_infill_acceleration": _NO_ACCELERATION,
    "top_solid_infill_acceleration": _NO_ACCELERATION,
    "bridge_acceleration": _NO_ACCELERATION,
    "first_layer_acceleration": _NO_ACCELERATION,
    "first_layer_acceleration_over_raft": _NO_ACCELERATION,
    "travel_acceleration": _NO_ACCELERATION,
    "travel_short_distance_acceleration": _NO_ACCELERATION,
    "wipe_tower_acceleration": _NO_ACCELERATION,
    "machine_max_acceleration_e": _ESTIMATE_ONLY,
    "machine_max_acceleration_extruding": _ESTIMATE_ONLY,
    "machine_max_acceleration_retracting": _ESTIMATE_ONLY,
    "machine_max_acceleration_travel": _ESTIMATE_ONLY,
    "machine_max_acceleration_x": _ESTIMATE_ONLY,
    "machine_max_acceleration_y": _ESTIMATE_ONLY,
    "machine_max_acceleration_z": _ESTIMATE_ONLY,
    "machine_max_feedrate_e": _ESTIMATE_ONLY,
    "machine_max_feedrate_x": _ESTIMATE_ONLY,
    "machine_max_feedrate_y": _ESTIMATE_ONLY,
    "machine_max_feedrate_z": _ESTIMATE_ONLY,
    "machine_max_jerk_e": _ESTIMATE_ONLY,
    "machine_max_jerk_x": _ESTIMATE_ONLY,
    "machine_max_jerk_y": _ESTIMATE_ONLY,
    "machine_max_jerk_z": _ESTIMATE_ONLY,
    "machine_min_extruding_rate": _ESTIMATE_ONLY,
    "machine_min_travel_rate": _ESTIMATE_ONLY,
}

#: Feature types that print slowly on purpose, and the first layer, are left
#: out of the pace check.  Every other type -- including one a future slicer
#: invents -- must keep the profile's pace.
_SLOW_ON_PURPOSE = frozenset(
    {
        "Overhang perimeter",
        "Bridge infill",
        "Internal bridge infill",
        "Skirt/Brim",
        "Skirt",
        "Brim",
        "Support material",
        "Support material interface",
        "Ironing",
        "Wipe tower",
        "Custom",
    }
)

#: A routine feature may run no slower than this share of the profile's
#: slowest stated routine speed.
_PACE_FLOOR_SHARE = 0.4

#: ...and no more than this share of the routine extrusion time may run below
#: that floor (cooling may slow a short layer; nothing else should).
_MAX_SLOW_SHARE = 0.05


def _ini(path: str) -> dict[str, str]:
    return ini_to_settings(path)


def _pace_floor(settings: dict[str, str]) -> float:
    anchors = [
        speed_mm_s(settings, key)
        for key in ("perimeter_speed", "external_perimeter_speed", "infill_speed")
    ]
    return _PACE_FLOOR_SHARE * min(a for a in anchors if a)


@pytest.fixture(autouse=True)
def _fresh_profile_cache(signed_out_install) -> Iterator[None]:
    # Signed out on purpose: this file judges the profiles REALLY in hand --
    # the generic one and the session's synthetic rows here, every real
    # printer's record where kiln-pro's catalog is on the machine (the
    # pre-push pace gate's run).  Serving 71 synthetic copies of one
    # profile and slicing each would judge nothing about any printer.
    sp_mod._cache.clear()
    sp_mod._loaded = False
    sp_mod._temp_cache.clear()
    yield
    sp_mod._cache.clear()
    sp_mod._loaded = False
    sp_mod._temp_cache.clear()


# ---------------------------------------------------------------------------
# The effective profile -- no slicer needed, so this half runs in CI
# ---------------------------------------------------------------------------


class TestEveryProfileStatesItsPace:
    def test_every_bundled_profile_states_every_routine_speed(self) -> None:
        """The contract is the EFFECTIVE profile, the one the slicer reads:
        a profile that reaches PrusaSlicer without the four derived keys
        fails here.
        """
        missing = [
            f"{pid}: {key}"
            for pid in _profiles_in_hand()
            for settings in [_ini(resolve_slicer_profile(pid))]
            for key in sorted(STATED | DERIVED)
            if speed_mm_s(settings, key) is None
        ]
        assert not missing, "speeds left to the slicer's defaults:\n" + "\n".join(missing)

    def test_no_derived_speed_outruns_the_feature_it_is_tied_to(self) -> None:
        for pid in _profiles_in_hand():
            s = _ini(resolve_slicer_profile(pid))
            perimeter = speed_mm_s(s, "perimeter_speed")
            external = speed_mm_s(s, "external_perimeter_speed")
            infill = speed_mm_s(s, "infill_speed")
            solid = speed_mm_s(s, "solid_infill_speed")
            assert solid is not None and solid <= min(perimeter, infill), pid
            assert speed_mm_s(s, "top_solid_infill_speed") <= min(external, solid), pid
            assert speed_mm_s(s, "gap_fill_speed") <= min(external, perimeter), pid
            assert speed_mm_s(s, "small_perimeter_speed") <= min(external, perimeter), pid

    def test_no_routine_speed_sits_below_the_profiles_pace_floor(self) -> None:
        """The floor the slicer-backed check applies to the G-code, applied
        to the profile itself so CI sees it too."""
        slow: list[str] = []
        for pid in _profiles_in_hand():
            s = _ini(resolve_slicer_profile(pid))
            floor = _pace_floor(s)
            for key in sorted(DERIVED):
                value = speed_mm_s(s, key)
                if value is None or value < floor:
                    slow.append(f"{pid}: {key}={value} under {floor:g}")
        assert not slow, "\n".join(slow)

    def test_the_derived_speeds_of_a_held_profile(self) -> None:
        """Spelled out on a synthetic profile (the machine the bug was found
        on is pinned beside its record, in kiln-pro): the four derived from
        perimeter 150, outer wall 120, infill 200."""
        s = _ini(resolve_slicer_profile("kilntest_enclosed"))
        assert s["perimeter_speed"] == "150"
        assert s["external_perimeter_speed"] == "120"
        assert s["infill_speed"] == "200"
        assert s["solid_infill_speed"] == "150"
        assert s["top_solid_infill_speed"] == "120"
        assert s["gap_fill_speed"] == "60"
        assert s["small_perimeter_speed"] == "60"


class TestEveryDoorDerivesThem:
    """Three doors write an ``.ini``; the rule reaches all three.  On the
    session's synthetic profiles (``kilntest_enclosed``: perimeter 150, outer
    wall 120, infill 200; ``kilntest_open``: 60, 45, 80) -- a real printer's
    profile is its served record."""

    def test_an_override_moves_the_speeds_tied_to_it(self) -> None:
        s = _ini(resolve_slicer_profile("kilntest_enclosed", overrides={"perimeter_speed": "120"}))
        assert s["solid_infill_speed"] == "120"

    def test_a_stated_speed_is_never_replaced(self) -> None:
        s = _ini(
            resolve_slicer_profile(
                "kilntest_enclosed", overrides={"top_solid_infill_speed": "40", "gap_fill_speed": "20"}
            )
        )
        assert s["top_solid_infill_speed"] == "40"
        assert s["gap_fill_speed"] == "20"
        assert s["small_perimeter_speed"] == "60"

    def test_slowed_walls_are_never_outrun_by_a_derived_speed(self) -> None:
        """A caller that slows the inner walls and leaves the outer one alone
        still gets holes and gap fill at the profile's pace, not a slicer
        default.  (A material caps every feature through its melt rate,
        kiln.slicer_material; a caller still can.)"""
        slowed = {"perimeter_speed": "20", "infill_speed": "20"}
        s = _ini(resolve_slicer_profile("kilntest_enclosed", overrides=slowed))
        wall = float(slowed["perimeter_speed"])
        assert float(s["solid_infill_speed"]) <= wall
        assert float(s["top_solid_infill_speed"]) <= wall
        assert float(s["gap_fill_speed"]) <= wall / 2
        assert float(s["small_perimeter_speed"]) <= wall / 2

    def test_a_percentage_anchor_is_read_against_its_documented_base(self) -> None:
        # PrusaSlicer reads the outer wall's "50%" against the perimeter speed.
        s = _ini(resolve_slicer_profile("kilntest_open", overrides={"external_perimeter_speed": "50%"}))
        assert s["top_solid_infill_speed"] == "30"
        assert s["small_perimeter_speed"] == "15"

    def test_the_override_fallback_door_writes_them_into_the_file(self, tmp_path: Path) -> None:
        base = tmp_path / "mine.ini"
        base.write_text(
            "perimeter_speed = 120\nexternal_perimeter_speed = 80\ninfill_speed = 150\n",
            encoding="utf-8",
        )
        s = _ini(profile_with_overrides(str(base), {"temperature": "215"}))
        assert s["solid_infill_speed"] == "120"
        assert s["top_solid_infill_speed"] == "80"
        assert s["gap_fill_speed"] == "40"
        assert s["small_perimeter_speed"] == "40"
        assert s["temperature"] == "215"

    def test_a_profile_stating_no_pace_is_left_to_the_slicer(self) -> None:
        """No anchor, no derivation: a speed is never invented from nothing."""
        s = _ini(profile_with_overrides(None, {"temperature": "215"}))
        assert not DERIVED & set(s)


class TestTheAccelerationsAreStated:
    """A printer whose start sequence sets its acceleration states it; one
    with none states none."""

    _SPEEDS = {
        "perimeter_speed": "200",
        "external_perimeter_speed": "150",
        "infill_speed": "250",
        "first_layer_speed": "50",
        "nozzle_diameter": "0.4",
    }

    def _effective(self, printer_id: str, **stated: str) -> dict[str, str]:
        settings = {**self._SPEEDS, **stated}
        sp_mod._apply_printer_invariants(settings, printer_id)
        return settings

    def test_the_working_acceleration_is_the_start_sequences(self) -> None:
        from kiln.printers.bambu_3mf import start_sequence_motion

        for printer_id in ("bambu_p1s", "bambu_a1"):
            working = start_sequence_motion(printer_id)["accel"]
            settings = self._effective(printer_id)
            assert float(settings["default_acceleration"]) == working, printer_id

    def test_no_role_is_added_to_the_default(self) -> None:
        settings = self._effective("bambu_p1s")
        assert [key for key in sp_mod._ROLE_ACCELERATIONS if key in settings] == ["default_acceleration"]

    def test_a_stated_acceleration_is_never_replaced(self) -> None:
        own = self._effective("bambu_p1s", default_acceleration="4000")
        assert own["default_acceleration"] == "4000"
        role = self._effective("bambu_p1s", first_layer_acceleration="700")
        assert role["first_layer_acceleration"] == "700"
        assert float(role["default_acceleration"]) > 700

    def test_a_printer_with_no_start_sequence_states_none(self) -> None:
        settings = self._effective("ender3")
        assert not [key for key in sp_mod._ROLE_ACCELERATIONS if key in settings]

    def test_the_estimate_is_made_at_the_same_acceleration(self) -> None:
        settings = self._effective("bambu_p1s")
        assert settings["machine_max_acceleration_extruding"].split(",")[0] == settings["default_acceleration"]


class TestTheHotendCeilingIsStated:
    """The flow bound the derived speeds rest on (``_ensure_flow_ceiling``)."""

    def test_every_profile_states_its_printers_ceiling(self) -> None:
        from kiln.safety_profiles import get_profile

        wrong: list[str] = []
        for pid in _profiles_in_hand():
            ceiling = get_profile(pid).max_volumetric_flow
            stated = _ini(resolve_slicer_profile(pid)).get("max_volumetric_speed")
            expected = f"{ceiling:g}" if ceiling else None
            if stated != expected:
                wrong.append(f"{pid}: {stated!r}, safety profile says {expected!r}")
        assert not wrong, "\n".join(wrong)

    def test_a_callers_ceiling_is_theirs(self) -> None:
        s = _ini(resolve_slicer_profile("bambu_a1", overrides={"max_volumetric_speed": "15"}))
        assert s["max_volumetric_speed"] == "15"


class TestOrcaCarriesThePace:
    """The second backend reads the same profile the same way."""

    def test_every_derived_speed_reaches_the_orca_process(self) -> None:
        orca_key = {
            "solid_infill_speed": "internal_solid_infill_speed",
            "top_solid_infill_speed": "top_surface_speed",
            "gap_fill_speed": "gap_infill_speed",
            "small_perimeter_speed": "small_perimeter_speed",
        }
        for pid in _profiles_in_hand():
            settings = _ini(resolve_slicer_profile(pid))
            process = settings_to_orca_presets(settings).process
            for src, dst in orca_key.items():
                assert process.get(dst) == settings[src], f"{pid}: {dst}"

    def test_the_first_layers_infill_is_handed_the_first_layer_speed(self) -> None:
        """Every slicer is handed the first-layer speed for the first layer's infill."""
        for pid in _profiles_in_hand():
            settings = _ini(resolve_slicer_profile(pid))
            first = speed_mm_s(settings, "first_layer_speed")
            assert first, pid
            process = settings_to_orca_presets(settings).process
            assert process.get("initial_layer_infill_speed") == f"{round(first, 2):g}", pid

    def test_a_stated_first_layer_infill_speed_is_the_one_handed_over(self) -> None:
        process = settings_to_orca_presets({"first_layer_speed": "20", "first_layer_infill_speed": "35"}).process
        assert process["initial_layer_infill_speed"] == "35"
        unset = settings_to_orca_presets({"first_layer_speed": "20", "first_layer_infill_speed": "0"}).process
        assert unset["initial_layer_infill_speed"] == "20"

    def test_a_percentage_is_translated_as_prusaslicer_reads_it(self) -> None:
        """Orca reads a small perimeter's "40%" against the outer wall;
        PrusaSlicer against the perimeter speed.  The number crosses, not the
        percentage."""
        process = settings_to_orca_presets(
            {
                "perimeter_speed": "200",
                "external_perimeter_speed": "50%",
                "small_perimeter_speed": "40%",
                "infill_speed": "250",
                "solid_infill_speed": "80%",
                "top_solid_infill_speed": "50%",
            }
        ).process
        assert process["outer_wall_speed"] == "100"
        assert process["small_perimeter_speed"] == "80"
        assert process["internal_solid_infill_speed"] == "200"
        assert process["top_surface_speed"] == "100"

    def test_no_stated_acceleration_means_none_is_written(self) -> None:
        """Every role is handed over as "0", never left out: a role a slicer
        is not handed is one it fills from its own defaults."""
        presets = settings_to_orca_presets(_ini(resolve_slicer_profile("default")))
        assert presets.machine["emit_machine_limits_to_gcode"] == "0"
        accelerations = {k: v for k, v in presets.process.items() if k.endswith("_acceleration")}
        assert set(_EVERY_FAMILY_ACCELERATION) <= set(accelerations)
        assert set(accelerations.values()) == {"0"}

    def test_every_role_is_handed_over_once_one_is_stated(self) -> None:
        process = settings_to_orca_presets(
            {**_ini(resolve_slicer_profile("default")), "default_acceleration": "3000", "travel_acceleration": "4000"}
        ).process
        assert set(_EVERY_FAMILY_ACCELERATION) <= set(process)
        assert process["travel_short_distance_acceleration"] == "4000"
        assert process["initial_layer_travel_acceleration"] == "4000"
        assert process["prime_tower_acceleration"] == "3000"
        assert process["outer_wall_acceleration"] == "3000"

    def test_stated_accelerations_reach_orca_unclamped(self) -> None:
        settings = {
            "default_acceleration": "7000",
            "perimeter_acceleration": "5500",
            "external_perimeter_acceleration": "4500",
            "infill_acceleration": "8000",
            "first_layer_acceleration": "1000",
        }
        presets = settings_to_orca_presets(settings)
        process, machine = presets.process, presets.machine
        assert process["inner_wall_acceleration"] == "5500"
        assert process["outer_wall_acceleration"] == "4500"
        assert process["sparse_infill_acceleration"] == "8000"
        # Each role carries the value it resolves to.
        assert process["internal_solid_infill_acceleration"] == "8000"
        assert process["top_surface_acceleration"] == "8000"
        assert process["travel_acceleration"] == "7000"
        # Each is stated so the slicer applies the profile's value.
        assert machine["machine_max_acceleration_extruding"] == ["8000", "8000"]

    def test_stated_machine_limits_cross_with_orca_spelling(self) -> None:
        machine = settings_to_orca_presets(
            {"machine_max_feedrate_x": "500,200", "machine_limits_usage": "emit_to_gcode"}
        ).machine
        assert machine["machine_max_speed_x"] == ["500", "200"]
        assert machine["emit_machine_limits_to_gcode"] == "1"


# ---------------------------------------------------------------------------
# The real slicers -- the outcome, read out of the G-code
# ---------------------------------------------------------------------------


class TestALimitTheSlicerAddedOnItsOwnIsTakenOut:
    """Machine limits the settings did not ask for are taken out of the
    opening run of the executable block, and nothing else is."""

    _FILE = (
        "; HEADER_BLOCK_END\n"
        "M204 S999 ; a comment line before the block, not the slicer's\n"
        "; EXECUTABLE_BLOCK_START\n"
        "M73 P0 R10\n"
        "M201 X1000 Y1000 Z500 E5000\n"
        "M203 X500 Y500 Z12 E120\n"
        "M204 P1500 R1500 T1500\n"
        "M205 X10.00 Y10.00 Z0.20 E2.50\n"
        "M106 S0\n"
        "M204 P20000 R5000 T20000 ; the start sequence's own\n"
        "M204 S3000\n"
        "G1 X1 Y1 E1\n"
    )

    def test_only_the_opening_run_goes(self, tmp_path: Path) -> None:
        from kiln.slicer import _drop_unasked_machine_limits

        path = tmp_path / "plate.gcode"
        path.write_text(self._FILE, encoding="utf-8")
        assert _drop_unasked_machine_limits(str(path)) == 4
        kept = path.read_text(encoding="utf-8").splitlines()
        assert kept == [
            "; HEADER_BLOCK_END",
            "M204 S999 ; a comment line before the block, not the slicer's",
            "; EXECUTABLE_BLOCK_START",
            "M73 P0 R10",
            "M106 S0",
            "M204 P20000 R5000 T20000 ; the start sequence's own",
            "M204 S3000",
            "G1 X1 Y1 E1",
        ]

    def test_a_file_with_no_such_opening_is_left_byte_for_byte(self, tmp_path: Path) -> None:
        from kiln.slicer import _drop_unasked_machine_limits

        path = tmp_path / "plate.gcode"
        body = "; EXECUTABLE_BLOCK_START\r\nG28\r\nM204 S500\r\nM201 X9 Y9\r\n"
        path.write_bytes(body.encode())
        assert _drop_unasked_machine_limits(str(path)) == 0
        assert path.read_bytes() == body.encode()
        assert not list(tmp_path.glob("*.limits"))


def _find_prusaslicer() -> str | None:
    for name in ("prusa-slicer", "PrusaSlicer", "prusaslicer"):
        found = shutil.which(name)
        if found:
            return found
    mac = "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer"
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


def _find_orca() -> str | None:
    for name in ("orca-slicer", "OrcaSlicer", "orcaslicer"):
        found = shutil.which(name)
        if found:
            return found
    mac = "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


def _find_bambu_studio() -> str | None:
    for name in ("bambu-studio", "BambuStudio", "bambustudio"):
        found = shutil.which(name)
        if found:
            return found
    mac = "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


def _find_creality_print() -> str | None:
    named = os.environ.get("KILN_TEST_CREALITY_PRINT")
    if named and os.path.isfile(named) and os.access(named, os.X_OK):
        return named
    for name in ("CrealityPrint", "crealityprint"):
        found = shutil.which(name)
        if found:
            return found
    mac = "/Applications/Creality Print.app/Contents/MacOS/CrealityPrint"
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


_PRUSA = _find_prusaslicer()
_ORCA = _find_orca()
_BAMBU_STUDIO = _find_bambu_studio()
_CREALITY_PRINT = _find_creality_print()

#: Every acceleration a slicer of the Orca family reads from its process
#: preset.  Each is handed over on every slice.
_EVERY_FAMILY_ACCELERATION = (
    "default_acceleration",
    "inner_wall_acceleration",
    "outer_wall_acceleration",
    "sparse_infill_acceleration",
    "internal_solid_infill_acceleration",
    "top_surface_acceleration",
    "initial_layer_acceleration",
    "bridge_acceleration",
    "travel_acceleration",
    "travel_short_distance_acceleration",
    "initial_layer_travel_acceleration",
    "prime_tower_acceleration",
)


def _box(x0: float, y0: float, x1: float, y1: float, h: float) -> list[tuple]:
    v = [
        (x0, y0, 0.0), (x1, y0, 0.0), (x1, y1, 0.0), (x0, y1, 0.0),
        (x0, y0, h), (x1, y0, h), (x1, y1, h), (x0, y1, h),
    ]
    faces = [
        (0, 3, 2), (0, 2, 1), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
        (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
    ]
    return [(v[a], v[b], v[c]) for a, b, c in faces]


def _write_fixture(path: Path) -> str:
    """A 60 x 40 x 3 mm plate and four 4 mm pillars beside it.

    The plate gives perimeters, solid, top and sparse infill on layers too
    long for cooling to slow; the pillars' walls are small perimeters.
    """
    triangles = _box(0, 0, 60, 40, 3)
    for i in range(4):
        x, y = 64 + (i % 2) * 8, 6 + (i // 2) * 20
        triangles += _box(x, y, x + 4, y + 4, 3)
    return _write_stl(path, triangles)


def _write_stl(path: Path, triangles: list[tuple]) -> str:
    # ASCII, not binary: PrusaSlicer sniffs the first bytes of an STL, and a
    # binary file of round coordinates at the origin with zero normals holds
    # no byte above 127, so it is read as ASCII and refused.
    lines = ["solid pace"]
    for tri in triangles:
        lines.append(" facet normal 0 0 0\n  outer loop")
        lines.extend(f"   vertex {vx:g} {vy:g} {vz:g}" for vx, vy, vz in tri)
        lines.append("  endloop\n endfacet")
    lines.append("endsolid pace")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")
    return str(path)


_G1 = re.compile(r"^G1\b([^;]*)")
_WORD = re.compile(r"([XYEF])(-?\d*\.?\d+)")


def _pace_report(gcode: str) -> dict:
    """Extrusion time by speed and feature type, first layer left out."""
    x = y = e = 0.0
    feed = 0.0
    relative_e = False
    feature = ""
    layer = 0
    by_type: dict[str, list[tuple[float, float]]] = {}
    for line in gcode.splitlines():
        if line.startswith(";TYPE:"):
            feature = line[6:].strip()
            continue
        if line.startswith(";LAYER_CHANGE"):
            layer += 1
            continue
        if line.startswith("M83"):
            relative_e = True
        elif line.startswith("M82"):
            relative_e = False
        elif line.startswith("G92"):
            for word, value in _WORD.findall(line):
                if word == "E":
                    e = float(value)
        m = _G1.match(line)
        if not m:
            continue
        words = dict(_WORD.findall(m.group(1)))
        nx, ny = float(words.get("X", x)), float(words.get("Y", y))
        if "F" in words:
            feed = float(words["F"]) / 60.0
        extruding = False
        if "E" in words:
            ne = float(words["E"])
            extruding = ne > 0 if relative_e else ne > e
            e = e + ne if relative_e else ne
        dist = ((nx - x) ** 2 + (ny - y) ** 2) ** 0.5
        x, y = nx, ny
        if extruding and dist > 0 and feed > 0 and layer > 1:
            by_type.setdefault(feature, []).append((feed, dist / feed))
    return by_type


def _slow_share(by_type: dict, floor: float) -> tuple[float, dict[str, float]]:
    total = slow = 0.0
    slow_types: dict[str, float] = {}
    for feature, moves in by_type.items():
        if feature in _SLOW_ON_PURPOSE:
            continue
        for speed, seconds in moves:
            total += seconds
            if speed < floor:
                slow += seconds
                slow_types[feature] = slow_types.get(feature, 0.0) + seconds
    return (slow / total if total else 0.0), slow_types


def _peak_flow(gcode: str, filament_diameter: float) -> float:
    """The most plastic any extruding move asks for, in mm³/s, from its own E.

    Read from the extruder's commands rather than a line's reported width:
    a width times a height overstates a rounded line by several percent.
    Moves under half a millimeter are skipped, where E's rounding dominates.
    """
    area = 3.141592653589793 * filament_diameter**2 / 4
    x = y = e = feed = 0.0
    relative_e = False
    peak = 0.0
    for line in gcode.splitlines():
        if line.startswith("M83"):
            relative_e = True
        elif line.startswith("M82"):
            relative_e = False
        elif line.startswith("G92"):
            for word, value in _WORD.findall(line):
                if word == "E":
                    e = float(value)
        m = _G1.match(line)
        if not m:
            continue
        words = dict(_WORD.findall(m.group(1)))
        nx, ny = float(words.get("X", x)), float(words.get("Y", y))
        if "F" in words:
            feed = float(words["F"]) / 60.0
        delta_e = 0.0
        if "E" in words:
            ne = float(words["E"])
            delta_e = ne if relative_e else ne - e
            e = e + ne if relative_e else ne
        dist = ((nx - x) ** 2 + (ny - y) ** 2) ** 0.5
        x, y = nx, ny
        if delta_e > 0 and dist > 0.5 and feed > 0:
            peak = max(peak, delta_e * area * feed / dist)
    return peak


def _estimate_seconds(gcode: str) -> int:
    m = re.search(r"^; estimated printing time \(normal mode\) = (.+)$", gcode, re.MULTILINE)
    assert m, "no time estimate in the G-code"
    return sum(
        int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u]
        for n, u in re.findall(r"(\d+)([dhms])", m.group(1))
    )


def _prusa_slice(ini: str, model: str, out_dir: str) -> str:
    out = os.path.join(out_dir, "out.gcode")
    run = subprocess.run(
        [_PRUSA, "--load", ini, "--export-gcode", "--output", out, model],
        capture_output=True, text=True, timeout=300,
    )
    assert os.path.isfile(out), (
        f"PrusaSlicer wrote no G-code for {ini}: {(run.stderr or run.stdout).strip()[-400:]}"
    )
    return Path(out).read_text(encoding="utf-8", errors="replace")


_MOTION_LIMIT = re.compile(r"^(M201|M203|M204|M205|SET_VELOCITY_LIMIT)\b[^;\n]*", re.MULTILINE)
_PRINT_ACCELERATION = re.compile(r"^M204\s+S(\d+(?:\.\d+)?)\s*$")


def _stated_accelerations(settings: dict[str, str]) -> set[float]:
    """The accelerations *settings* ask for, in mm/s²."""
    stated: set[float] = set()
    for key in sp_mod._ROLE_ACCELERATIONS:
        try:
            value = float(str(settings.get(key, "")).strip() or 0)
        except ValueError:
            continue
        if value > 0:
            stated.add(value)
    return stated


def _written_accelerations(gcode: str) -> set[float]:
    """Every acceleration the G-code sets for the print itself."""
    return {
        float(m.group(1))
        for found in _MOTION_LIMIT.finditer(gcode)
        if (m := _PRINT_ACCELERATION.match(found.group(0).strip()))
    }


def _unasked_motion(settings: dict[str, str], gcode: str) -> list[str]:
    """The motion-limit lines in *gcode* that *settings* did not ask for.

    A print's acceleration (``M204 S``) is asked for when the settings state
    that value for some role.  Every other limit -- an axis limit, a jerk, a
    machine acceleration limit -- is asked for only by settings that say
    their limits go into the G-code.
    """
    stated = _stated_accelerations(settings)
    emits = str(settings.get("machine_limits_usage", "")).strip() == "emit_to_gcode"
    unasked: set[str] = set()
    for found in _MOTION_LIMIT.finditer(gcode):
        line = found.group(0).strip()
        m = _PRINT_ACCELERATION.match(line)
        if m:
            if float(m.group(1)) not in stated:
                unasked.add(line)
        elif not emits:
            unasked.add(line)
    return sorted(unasked)


@pytest.fixture(scope="module")
def prusa_slices(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[dict, str]]:
    """Every bundled profile's effective ini, and the G-code it slices to."""
    work = tmp_path_factory.mktemp("pace")
    model = _write_fixture(work / "plate.stl")
    sp_mod._cache.clear()
    sp_mod._loaded = False
    inis = {pid: resolve_slicer_profile(pid) for pid in _profiles_in_hand()}

    def run(pid: str) -> tuple[str, tuple[dict, str]]:
        out_dir = tempfile.mkdtemp(dir=work)
        return pid, (_ini(inis[pid]), _prusa_slice(inis[pid], model, out_dir))

    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 2)) as pool:
        return dict(pool.map(run, inis))


@pytest.fixture(scope="module")
def slice_ceilings(prusa_slices) -> dict[str, float | None]:
    """Each sliced printer's hotend ceiling, read in the same posture the
    slices were made in.  A module fixture resolves before this file's
    signed-out autouse fixture, so a ceiling read in the test body would come
    from the generic floor while the G-code came from the printer's own
    record, judging every printer against the floor's ceiling wherever
    kiln-pro's catalog is on the machine."""
    from kiln.safety_profiles import get_profile

    return {pid: get_profile(pid).max_volumetric_flow for pid in prusa_slices}


@pytest.mark.skipif(_PRUSA is None, reason="PrusaSlicer not installed")
class TestTheGcodeKeepsThePace:
    def test_no_routine_feature_prints_below_the_profiles_pace(self, prusa_slices) -> None:
        """Any key, known or not: whatever the slicer filled in, the G-code
        must not spend its time far below the speeds the profile chose."""
        failures: list[str] = []
        for pid, (settings, gcode) in sorted(prusa_slices.items()):
            floor = _pace_floor(settings)
            share, slow_types = _slow_share(_pace_report(gcode), floor)
            if share > _MAX_SLOW_SHARE:
                worst = ", ".join(f"{t} {s:.0f}s" for t, s in sorted(slow_types.items(), key=lambda kv: -kv[1]))
                failures.append(f"{pid}: {share:.0%} of routine extrusion under {floor:g} mm/s ({worst})")
        assert not failures, "\n".join(failures)

    def test_no_line_asks_the_hotend_for_more_than_its_ceiling(self, prusa_slices, slice_ceilings) -> None:
        """Faster features must stay inside the flow the printer is rated
        for."""
        over: list[str] = []
        for pid, (settings, gcode) in sorted(prusa_slices.items()):
            ceiling = slice_ceilings[pid]
            if not ceiling:
                continue
            diameter = float(str(settings.get("filament_diameter", "1.75")).split(",")[0])
            peak = _peak_flow(gcode, diameter)
            # 2% for E's own rounding on the shortest moves counted.
            if peak > ceiling * 1.02:
                over.append(f"{pid}: {peak:.1f} mm³/s against a ceiling of {ceiling:g}")
        assert not over, "\n".join(over)

    def test_no_motion_limit_kiln_did_not_ask_for(self, prusa_slices) -> None:
        """Every acceleration in the G-code is one the profile states, and
        no other limit reaches a printer: the machine keeps its own."""
        unasked = {pid: _unasked_motion(settings, gcode) for pid, (settings, gcode) in prusa_slices.items()}
        assert not any(unasked.values()), {pid: lines for pid, lines in unasked.items() if lines}

    def test_a_stated_acceleration_is_written(self, prusa_slices) -> None:
        """The other half: what a profile states is in the file."""
        # The working acceleration, which every print uses; a role the
        # fixture never prints (a bridge, a raft) writes nothing.
        missing = [
            pid
            for pid, (settings, gcode) in prusa_slices.items()
            if settings.get("default_acceleration", "0") not in ("", "0")
            and float(settings["default_acceleration"]) not in _written_accelerations(gcode)
        ]
        assert not missing, missing

    def test_the_solid_layers_print_at_the_derived_speed(self, prusa_slices) -> None:
        """The printing half, read off the feedrates: the A1's solid infill
        runs at 200 mm/s, not the slicer's 20.

        Judged where the printer's own flow ceiling is in hand (kiln-pro
        here, as the pre-push pace gate runs it).  With no record -- public
        CI, a signed-out install -- the generic row's flow floor caps the
        slice below the profile's pace on purpose: slower than the printer
        could go, never faster, so the pace is not this run's to judge.
        """
        _real_profiles_in_hand("bambu_a1")
        settings, gcode = prusa_slices["bambu_a1"]
        report = _pace_report(gcode)
        fastest = max(speed for speed, _ in report["Solid infill"])
        assert fastest >= 0.9 * float(settings["solid_infill_speed"])

    def test_the_estimate_falls_with_the_pace(self, tmp_path: Path) -> None:
        """A/B against the same profile with the four speeds put back to the
        slicer's defaults -- what every bundled profile emitted before."""
        _real_profiles_in_hand("bambu_a1")
        model = _write_fixture(tmp_path / "plate.stl")
        emitted = resolve_slicer_profile("bambu_a1")
        slicer_defaults = {
            "solid_infill_speed": "20",
            "top_solid_infill_speed": "15",
            "gap_fill_speed": "20",
            "small_perimeter_speed": "15",
        }
        reverted = profile_with_overrides(emitted, slicer_defaults)
        fast = _estimate_seconds(_prusa_slice(emitted, model, tempfile.mkdtemp(dir=tmp_path)))
        slow = _estimate_seconds(_prusa_slice(reverted, model, tempfile.mkdtemp(dir=tmp_path)))
        assert fast < 0.8 * slow, f"{fast}s as emitted against {slow}s with the slicer's defaults"


# ---------------------------------------------------------------------------
# The material axis: a slice declared for a material keeps ITS pace
# ---------------------------------------------------------------------------

#: Two flavors: a Bambu (wrapped later, relative E) and a Klipper machine.
_MATERIAL_PRINTERS = ("bambu_a1", "voron_2")


def _materials_with_a_melt_rate() -> list[str]:
    from kiln.design_intelligence import _get_kb

    return sorted(m for m, rec in _get_kb().materials.items() if (rec.get("slicing") or {}).get("max_volumetric_speed_mm3s"))


@pytest.fixture(scope="module")
def material_slices(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, str], tuple[object, str]]:
    """Every material Kiln states a melt rate for, sliced through slice_file on each printer."""
    from kiln.slicer import MaterialNotPrintableError, slice_file
    from kiln.slicer_material import material_needs

    work = tmp_path_factory.mktemp("material_pace")
    model = _write_fixture(work / "plate.stl")
    jobs = [(pid, m) for pid in _real_profiles_in_hand(*_MATERIAL_PRINTERS) for m in _materials_with_a_melt_rate()]

    def run(job: tuple[str, str]):
        pid, material = job
        needs = material_needs(material, printer_id=pid)
        if needs is None or needs.refusal is not None:
            return job, (needs, "")
        try:
            result = slice_file(
                model, profile=resolve_slicer_profile(pid), material=material,
                output_dir=tempfile.mkdtemp(dir=work), slicer_path=_PRUSA,
            )
        except MaterialNotPrintableError:
            return job, (needs, "")
        if result.filament.settings.outcome != "applied":
            # The profile's own material: its author's tuning stands
            # (kiln.slicer_material.PROFILE_MATERIAL), judged by the rest of
            # this file at the profile's own pace.
            return job, (needs, "")
        return job, (needs, Path(result.output_path).read_text(encoding="utf-8", errors="replace"))

    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 2)) as pool:
        return dict(pool.map(run, jobs))


@pytest.mark.skipif(_PRUSA is None, reason="PrusaSlicer not installed")
class TestEveryMaterialKeepsItsOwnPace:
    """If ``material`` reached the slicer as a weight and nothing else, a
    TPU slice would be a PLA slice with TPU's density -- 220 °C and outer
    walls at 150 mm/s (:mod:`kiln.slicer_material`)."""

    def test_no_line_asks_for_more_plastic_than_the_material_takes(self, material_slices) -> None:
        over: list[str] = []
        for (pid, material), (needs, gcode) in sorted(material_slices.items()):
            if not gcode:
                continue
            ceiling = needs.flow_ceiling
            peak = _peak_flow(gcode, 1.75)
            # 2% for E's own rounding on the shortest moves counted.
            if ceiling and peak > ceiling * 1.02:
                over.append(f"{pid} {material}: {peak:.2f} mm³/s against {ceiling:g}")
        assert not over, "\n".join(over)

    def test_the_file_heats_to_the_materials_temperature(self, material_slices) -> None:
        wrong: list[str] = []
        for (pid, material), (needs, gcode) in sorted(material_slices.items()):
            if not gcode:
                continue
            want = needs.values().get("first_layer_temperature")
            m = re.search(r"^; first_layer_temperature = (\d+)", gcode, re.MULTILINE)
            if want and (not m or m.group(1) != want):
                wrong.append(f"{pid} {material}: {m.group(1) if m else None} against {want}")
        assert not wrong, "\n".join(wrong)

    def test_the_axis_sliced_something(self, material_slices) -> None:
        """A run where every job was refused or skipped proves nothing."""
        assert sum(1 for _, gcode in material_slices.values() if gcode) >= len(_MATERIAL_PRINTERS) * 5


# Orca: one profile per G-code flavor is enough to prove the translation.
_ORCA_SAMPLE = ("bambu_a1", "k1c", "ender3")


@pytest.mark.skipif(_ORCA is None, reason="OrcaSlicer not installed")
class TestOrcaPrintsTheSameProfile:
    @pytest.fixture(scope="class")
    def orca_slices(self, tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[dict, str]]:
        from kiln.slicer_orca import write_orca_presets

        work = tmp_path_factory.mktemp("orca_pace")
        model = _write_fixture(work / "plate.stl")
        out: dict[str, tuple[dict, str]] = {}
        for pid in _ORCA_SAMPLE:
            settings = _ini(resolve_slicer_profile(pid))
            run_dir = tempfile.mkdtemp(dir=work)
            presets = write_orca_presets(settings, run_dir, name="pace")
            subprocess.run(
                [
                    _ORCA, "--slice", "0", "--outputdir", run_dir,
                    "--load-settings", f"{presets.machine_path};{presets.process_path}",
                    "--load-filaments", ";".join(presets.filament_paths),
                    model,
                ],
                capture_output=True, text=True, timeout=600,
            )
            produced = [f for f in os.listdir(run_dir) if f.endswith(".gcode")]
            assert produced, f"OrcaSlicer wrote no G-code for {pid}"
            out[pid] = (settings, Path(run_dir, produced[0]).read_text(errors="replace"))
        return out

    def test_orca_prints_the_derived_speeds(self, orca_slices) -> None:
        pairs = {
            "solid_infill_speed": "internal_solid_infill_speed",
            "top_solid_infill_speed": "top_surface_speed",
            "gap_fill_speed": "gap_infill_speed",
            "small_perimeter_speed": "small_perimeter_speed",
        }
        for pid, (settings, gcode) in orca_slices.items():
            for src, dst in pairs.items():
                m = re.search(rf"^; {dst} = (.+)$", gcode, re.MULTILINE)
                assert m and m.group(1).strip() == settings[src], f"{pid}: {dst}"

    def test_orca_writes_no_motion_limit_kiln_did_not_ask_for(self, orca_slices) -> None:
        for pid, (settings, gcode) in orca_slices.items():
            assert not _unasked_motion(settings, gcode), f"{pid}: {_unasked_motion(settings, gcode)}"


# ---------------------------------------------------------------------------
# Every slicer Kiln can drive, through the door a slice really goes through
# ---------------------------------------------------------------------------

_SLICERS = {
    "PrusaSlicer": _PRUSA, "OrcaSlicer": _ORCA, "Bambu Studio": _BAMBU_STUDIO, "Creality Print": _CREALITY_PRINT,
}

#: One printer per start-sequence family and G-code flavor, and the generic
#: profile.  A printer whose record is not in hand slices as the generic one.
_MOTION_SAMPLE = ("bambu_p1s", "bambu_a1", "k1c", "ender3", "default")

#: A case that states accelerations whatever records are in hand, so the
#: stated path is judged on every machine that has a slicer.
_STATED_CASE = "default, accelerations stated"
_STATED_OVERRIDES = {
    "default_acceleration": "3000",
    "first_layer_acceleration": "1000",
    "external_perimeter_acceleration": "2000",
}


@pytest.fixture(scope="module")
def door_slices(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, str], tuple[dict, str]]:
    """(slicer, case) -> the effective settings and the G-code
    :func:`kiln.slicer.slice_file` hands back, for every slicer installed."""
    from kiln.slicer import slice_file

    work = tmp_path_factory.mktemp("door_motion")
    model = _write_fixture(work / "plate.stl")
    sp_mod._cache.clear()
    sp_mod._loaded = False
    inis = {pid: resolve_slicer_profile(pid) for pid in _MOTION_SAMPLE}
    inis[_STATED_CASE] = resolve_slicer_profile("default", overrides=dict(_STATED_OVERRIDES))
    jobs = [(name, path, case) for name, path in _SLICERS.items() if path for case in inis]

    def run(job: tuple[str, str, str]):
        name, path, case = job
        out_dir = tempfile.mkdtemp(dir=work)
        result = slice_file(model, output_dir=out_dir, profile=inis[case], slicer_path=path, timeout=600)
        return (name, case), (_ini(inis[case]), Path(result.output_path).read_text(encoding="utf-8", errors="replace"))

    with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as pool:
        return dict(pool.map(run, jobs))


class TestEverySlicerWritesTheAccelerationsKilnStates:
    """The G-code of every installed slicer carries the accelerations the
    settings state and no motion limit besides, judged on the file each one
    writes."""

    @pytest.mark.parametrize("slicer", list(_SLICERS))
    def test_no_motion_limit_kiln_did_not_ask_for(self, slicer: str, door_slices) -> None:
        if not _SLICERS[slicer]:
            pytest.skip(f"{slicer} not installed")
        unasked = {
            case: _unasked_motion(settings, gcode)
            for (name, case), (settings, gcode) in door_slices.items()
            if name == slicer
        }
        assert unasked, f"{slicer} sliced nothing"
        assert not any(unasked.values()), {case: lines for case, lines in unasked.items() if lines}

    @pytest.mark.parametrize("slicer", list(_SLICERS))
    def test_the_stated_accelerations_are_written(self, slicer: str, door_slices) -> None:
        if not _SLICERS[slicer]:
            pytest.skip(f"{slicer} not installed")
        settings, gcode = door_slices[(slicer, _STATED_CASE)]
        assert _written_accelerations(gcode) == {3000.0, 1000.0, 2000.0}, settings

    def test_every_slicer_writes_the_same_accelerations(self, door_slices) -> None:
        installed = [name for name, path in _SLICERS.items() if path]
        if len(installed) < 2:
            pytest.skip("fewer than two slicers installed: nothing to compare")
        cases = {case for _name, case in door_slices}
        differing = {}
        for case in cases:
            written = {name: sorted(_written_accelerations(door_slices[(name, case)][1])) for name in installed}
            if len({tuple(v) for v in written.values()}) > 1:
                differing[case] = written
        assert not differing, differing


_FIRST_LAYER_INFILL = re.compile(r"infill|surface", re.IGNORECASE)


def _first_layer_infill_speeds(gcode: str) -> set[float]:
    """The speeds, in mm/s, of every extruding infill move on the first
    layer, as each slicer marks its layers and line types."""
    layer = 0
    feature = ""
    feed = 0.0
    found: set[float] = set()
    for raw in gcode.splitlines():
        line = raw.strip()
        if line.startswith((";LAYER_CHANGE", "; CHANGE_LAYER")):
            layer += 1
            if layer > 1:
                break
            continue
        marked = re.match(r";\s*(?:TYPE|FEATURE):\s*(.+)", line)
        if marked:
            feature = marked.group(1).strip()
            continue
        if layer != 1 or not re.match(r"G[123]\b", line):
            continue
        words = dict(_WORD.findall(line.split(";", 1)[0]))
        if "F" in words:
            feed = float(words["F"]) / 60.0
        if _FIRST_LAYER_INFILL.search(feature) and float(words.get("E", 0)) > 0 and ("X" in words or "Y" in words):
            found.add(round(feed, 1))
    return found


class TestEverySlicerPrintsTheFirstLayerAtItsSpeed:
    """The first layer's infill prints no faster than the first-layer speed
    on every installed slicer, judged on the file each one writes."""

    @pytest.mark.parametrize("slicer", list(_SLICERS))
    def test_the_first_layers_infill_keeps_the_first_layer_speed(self, slicer: str, door_slices) -> None:
        if not _SLICERS[slicer]:
            pytest.skip(f"{slicer} not installed")
        faster = {}
        for (name, case), (settings, gcode) in door_slices.items():
            if name != slicer:
                continue
            first = speed_mm_s(settings, "first_layer_speed")
            speeds = _first_layer_infill_speeds(gcode)
            assert speeds, f"{slicer} {case}: no first-layer infill read"
            if first and max(speeds) > first + 0.5:
                faster[case] = (first, sorted(speeds))
        assert not faster, faster


# ---------------------------------------------------------------------------
# Every slicer lifts the nozzle over what it has finished
# ---------------------------------------------------------------------------

#: The height of the tag's flat top, and of the blocks standing on it.
_TAG_TOP_MM = 2.0
_BLOCK_TOP_MM = 3.2
#: The longest move that may cross a finished top at the height it was laid.
_LONGEST_CROSSING_MM = 2.5
#: A move this long counts as a long one.
_LONG_MOVE_MM = 5.0
_CELL_MM = 0.4


def _write_tag_and_block(path: Path) -> str:
    """A flat tag with a block standing at each end, and a block beside it."""
    return _write_stl(
        path,
        _box(0, 0, 50, 30, _TAG_TOP_MM)
        + _box(4, 4, 12, 12, _BLOCK_TOP_MM)
        + _box(38, 18, 46, 26, _BLOCK_TOP_MM)
        + _box(60, 8, 72, 20, _BLOCK_TOP_MM),
    )


@dataclass(frozen=True)
class _Move:
    """One move of the head: where from, where to, whether it lays plastic,
    and what for."""

    start: tuple[float, float, float]
    end: tuple[float, float, float]
    lays: bool
    feature: str

    @property
    def length(self) -> float:
        return math.hypot(self.end[0] - self.start[0], self.end[1] - self.start[1])

    def cells(self) -> list[tuple[int, int]]:
        """The cells of the plate the move passes over, one per step."""
        steps = max(1, round(self.length / (_CELL_MM / 2)))
        (x0, y0, _), (x1, y1, _) = self.start, self.end
        shares = [(i + 0.5) / steps for i in range(steps)]
        return [(round((x0 + (x1 - x0) * s) / _CELL_MM), round((y0 + (y1 - y0) * s) / _CELL_MM)) for s in shares]


def _print_moves(gcode: str) -> list[_Move]:
    """Every move from the first layer's start to the last line laid."""
    at = (0.0, 0.0, 0.0)
    e = 0.0
    relative_e = started = False
    feature = ""
    moves: list[_Move] = []
    for raw in gcode.splitlines():
        line = raw.strip()
        if line.startswith((";LAYER_CHANGE", "; CHANGE_LAYER")):
            started = True
            continue
        marked = re.match(r";\s*(?:TYPE|FEATURE):\s*(.+)", line)
        if marked:
            feature = marked.group(1).strip().lower()
            continue
        if line.startswith(("M82", "M83")):
            relative_e = line.startswith("M83")
            continue
        words = {k: float(v) for k, v in re.findall(r"([XYZE])(-?\d*\.?\d+)", line.split(";", 1)[0])}
        if line.startswith("G92"):
            e = words.get("E", e)
            continue
        if not re.match(r"G[0123]\b", line):
            continue
        fed = words.get("E", 0.0) if relative_e else words.get("E", e) - e
        e = words.get("E", e)
        to = (words.get("X", at[0]), words.get("Y", at[1]), words.get("Z", at[2]))
        if started:
            moves.append(_Move(at, to, fed > 0 and to[:2] != at[:2], feature))
        at = to
    last = max((i for i, move in enumerate(moves) if move.lays), default=-1)
    return moves[: last + 1]


def _travels(moves: list[_Move]) -> list[list[_Move]]:
    """The moves between one laid line and the next, a group per gap."""
    groups: list[list[_Move]] = [[]]
    for move in moves:
        if move.lays:
            groups.append([])
        else:
            groups[-1].append(move)
    return [group for group in groups if sum(m.length for m in group) > 0.05]


def _lifted_share(moves: list[_Move], lift: float) -> float:
    """Of the long travels, the share that rise by the stated *lift*."""
    long = [group for group in _travels(moves) if sum(m.length for m in group) >= _LONG_MOVE_MM]
    assert long, "the part made no long move to judge"
    risen = [
        group for group in long
        if max(z for m in group for z in (m.start[2], m.end[2])) >= max(group[0].start[2], group[-1].end[2]) + 0.9 * lift
    ]
    return len(risen) / len(long)


#: The tallest layer any bundled profile lays: the tag's top lands within it.
_TALLEST_LAYER_MM = 0.4


def _tag_top(moves: list[_Move]) -> float:
    """The height the slicer laid the tag's flat top at: the top-surface
    layer nearest the tag's own top, whatever the layer heights."""
    heights = {
        round(m.end[2], 3) for m in moves
        if m.lays and "top" in m.feature and abs(m.end[2] - _TAG_TOP_MM) <= _TALLEST_LAYER_MM
    }
    assert heights, "the part's flat top was not read"
    return min(heights, key=lambda z: (abs(z - _TAG_TOP_MM), -z))


def _crossings(moves: list[_Move]) -> list[float]:
    """How far each travel runs over a finished top at the height that top
    was laid, in mm, longest first."""
    top = _tag_top(moves)
    finished: dict[tuple[int, int], float] = {}
    for move in moves:
        if move.lays and move.end[2] >= top - 0.05:
            for cell in move.cells():
                finished[cell] = max(finished.get(cell, 0.0), move.end[2])
    laid: dict[tuple[int, int], float] = {}
    out: list[float] = []
    over = 0.0
    for move in moves:
        if move.lays:
            out.append(over)
            over = 0.0
            if move.end[2] >= top - 0.05:
                laid.update(dict.fromkeys(move.cells(), move.end[2]))
            continue
        # A move that rises or falls as it goes is judged by its height over
        # each cell, read at that cell's place along the move.
        cells = move.cells()
        (*_, z0), (*_, z1) = move.start, move.end
        touched = sum(
            1 for i, cell in enumerate(cells)
            if cell in laid and laid[cell] == finished[cell]
            and z0 + (z1 - z0) * (i + 0.5) / len(cells) <= laid[cell] + 0.02
        )
        over += move.length * touched / len(cells)
    return sorted((round(mm, 1) for mm in out if mm > 0), reverse=True)


def _one_way_share(moves: list[_Move]) -> float:
    """Of the neighboring lines on the tag's flat top, the share laid in the
    commoner order: 1.0 when every line overlaps the one before it."""
    height = _tag_top(moves)
    top = [
        m for m in moves
        if m.lays and "top" in m.feature and abs(m.end[2] - height) < 0.01 and m.length > 2.0
    ]
    assert len(top) > 20, "the part's flat top was not read"
    (x0, y0, _), (x1, y1, _) = top[len(top) // 2].start, top[len(top) // 2].end
    size = math.hypot(x1 - x0, y1 - y0)
    along = ((x1 - x0) / size, (y1 - y0) / size)
    lines = []
    for order, m in enumerate(top):
        a, b = (p[0] * along[0] + p[1] * along[1] for p in (m.start, m.end))
        across = m.end[1] * along[0] - m.end[0] * along[1]
        lines.append((across, min(a, b), max(a, b), order))
    lines.sort()
    ways = [0, 0]
    for i, (across, lo, hi, order) in enumerate(lines):
        for other, o_lo, o_hi, o_order in lines[i + 1:]:
            if other - across > 0.65:
                break
            if other - across > 0.2 and min(hi, o_hi) - max(lo, o_lo) > 1.0:
                ways[o_order > order] += 1
    assert sum(ways), "no two lines of the flat top lie side by side"
    return max(ways) / sum(ways)


def _over_a_top(*travel: tuple[tuple[float, float, float], tuple[float, float, float]]) -> list[float]:
    """The crossings measured for *travel* run over a 10 mm line of finished
    top laid along X at the tag's height, with no slicer involved."""
    top = _TAG_TOP_MM
    moves = [_Move((0.0, 0.0, top), (10.0, 0.0, top), True, "top surface")]
    moves += [_Move(a, b, False, "") for a, b in travel]
    moves.append(_Move((20.0, 0.0, top), (21.0, 0.0, top), True, "top surface"))
    return _crossings(moves)


class TestACrossingIsJudgedAtItsHeight:
    """What counts as a drag across a finished top."""

    def test_a_flat_drag_across_the_top_is_counted(self) -> None:
        top = _TAG_TOP_MM
        assert max(_over_a_top(((0.0, 0.0, top), (10.0, 0.0, top)))) > _LONGEST_CROSSING_MM

    def test_a_travel_that_rises_off_the_top_is_not_counted_as_a_drag(self) -> None:
        top = _TAG_TOP_MM
        crossings = _over_a_top(((0.0, 0.0, top), (10.0, 0.0, top + 1.0)))
        assert max(crossings, default=0.0) <= _LONGEST_CROSSING_MM

    def test_a_travel_that_comes_down_onto_the_top_counts_the_low_part(self) -> None:
        # The last fifth of the descent is low enough to drag, about 2 mm;
        # the flat 2 mm after it alone would pass, so only the descent's low
        # end carries the total over the limit.
        top = _TAG_TOP_MM
        crossings = _over_a_top(
            ((0.0, 0.0, top + 0.1), (10.0, 0.0, top)),
            ((10.0, 0.0, top), (8.0, 0.0, top)),
        )
        assert max(crossings) > _LONGEST_CROSSING_MM


#: G-code flavors a slicer cannot write.  A profile in such a flavor is not
#: judged with that slicer, and the pair is named in the class's own test.
_FLAVORS_NOT_WRITTEN = {"Bambu Studio": frozenset({"reprapfirmware"})}


#: (slicer, printer) -> (why, the printer's profile, words of the refusal) for
#: each pair the lift judgment left out, as the slices were made.
_LEFT_OUT: dict[tuple[str, str], tuple[str, str, str]] = {}


@pytest.fixture(scope="module")
def lift_slices(tmp_path_factory: pytest.TempPathFactory) -> dict[tuple[str, str], tuple[dict, list[_Move]]]:
    """(slicer, printer) -> the effective settings and the moves of the file
    :func:`kiln.slicer.slice_file` hands back, for every profile in hand and
    every slicer installed."""
    from kiln.maker_slicer import maker_slicer_for_own_start
    from kiln.slicer import find_slicer, slice_file
    from kiln.slicer_profiles import nozzle_record_of

    work = tmp_path_factory.mktemp("lift")
    model = _write_tag_and_block(work / "tag.stl")
    sp_mod._cache.clear()
    sp_mod._loaded = False
    inis = {pid: resolve_slicer_profile(pid) for pid in _profiles_in_hand()}
    _LEFT_OUT.clear()
    for name, path in _SLICERS.items():
        for pid in inis if path else ():
            flavor = _ini(inis[pid]).get("gcode_flavor", "")
            if flavor in _FLAVORS_NOT_WRITTEN.get(name, ()):
                _LEFT_OUT[(name, pid)] = (f"{name} writes no {flavor} G-code", inis[pid], "gcode_flavor")
            elif maker_slicer_for_own_start(nozzle_record_of(inis[pid]), find_slicer(path), printer=pid) is not None:
                _LEFT_OUT[(name, pid)] = ("it only starts a file its maker's slicer made", inis[pid], "only starts a file")
    jobs = [(name, path, pid) for name, path in _SLICERS.items() if path for pid in inis if (name, pid) not in _LEFT_OUT]

    def run(job: tuple[str, str, str]):
        name, path, pid = job
        out_dir = tempfile.mkdtemp(dir=work)
        result = slice_file(model, output_dir=out_dir, profile=inis[pid], slicer_path=path, timeout=600)
        text = Path(result.output_path).read_text(encoding="utf-8", errors="replace")
        shutil.rmtree(out_dir, ignore_errors=True)
        return (name, pid), (_ini(inis[pid]), _print_moves(text))

    with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as pool:
        return dict(pool.map(run, jobs))


@pytest.mark.parametrize("slicer", list(_SLICERS))
class TestEverySlicerLiftsOverWhatItFinished:
    """A lift a profile states is a lift in every slicer's file, and nothing
    is dragged across a finished top, judged on the file each one writes."""

    @staticmethod
    def _files(slicer: str, slices) -> dict[str, tuple[dict, list[_Move]]]:
        if not _SLICERS[slicer]:
            pytest.skip(f"{slicer} not installed")
        files = {pid: made for (name, pid), made in slices.items() if name == slicer}
        assert files, f"{slicer} sliced nothing"
        return files

    def test_a_stated_lift_is_in_the_file(self, slicer: str, lift_slices) -> None:
        still = {}
        for pid, (settings, moves) in self._files(slicer, lift_slices).items():
            lift = float(settings.get("retract_lift", "0"))
            assert lift > 0, f"{pid} states no lift"
            share = _lifted_share(moves, lift)
            if share < 0.5:
                still[pid] = f"{share:.0%} of its long moves rise {lift:g} mm"
        assert not still, still

    def test_no_move_drags_across_a_finished_top(self, slicer: str, lift_slices) -> None:
        dragged = {
            pid: crossed
            for pid, (_settings, moves) in self._files(slicer, lift_slices).items()
            if (crossed := [mm for mm in _crossings(moves) if mm > _LONGEST_CROSSING_MM])
        }
        assert not dragged, dragged

    def test_a_pair_left_out_is_one_the_slicer_refuses(self, slicer: str, lift_slices, tmp_path: Path) -> None:
        """A profile left out is refused with that slicer, for the reason it
        was left out, so leaving it out hides nothing."""
        from kiln.slicer import SlicerError, slice_file

        pairs = {pid: made for (name, pid), made in _LEFT_OUT.items() if name == slicer}
        if not pairs:
            pytest.skip(f"every profile in hand is judged with {slicer}")
        model = _write_tag_and_block(tmp_path / "tag.stl")
        for pid, (why, profile, words) in pairs.items():
            print(f"not judged: {slicer} x {pid}: {why}")
            with pytest.raises(SlicerError, match=f"(?i){words}"):
                slice_file(model, output_dir=str(tmp_path), profile=profile, slicer_path=_SLICERS[slicer], timeout=600)

    def test_a_flat_top_is_laid_one_way(self, slicer: str, lift_slices) -> None:
        """Every line of a flat top overlaps the last one on the same side,
        so the whole top catches the light alike."""
        striped = {
            pid: f"{share:.0%}"
            for pid, (_settings, moves) in self._files(slicer, lift_slices).items()
            if (share := _one_way_share(moves)) < 0.97
        }
        assert not striped, striped


# ---------------------------------------------------------------------------
# The ledger stays complete as the slicer grows
# ---------------------------------------------------------------------------


def _documented_motion_options() -> set[str]:
    """Every option PrusaSlicer's own help gives a speed or acceleration unit."""
    help_text = subprocess.run(
        [_PRUSA, "--help-fff"], capture_output=True, text=True, timeout=60
    ).stdout
    found: set[str] = set()
    for block in re.split(r"\n(?= --[a-z0-9-]+)", help_text):
        m = re.match(r"\s*--([a-z0-9-]+)", block)
        flat = " ".join(block.split())
        if m and re.search(r"\((?:mm/s²|mm/s or %|mm/s)[,)]", flat):
            found.add(m.group(1).replace("-", "_"))
    return found


class TestTheLedger:
    def test_no_key_is_decided_twice(self) -> None:
        assert not (STATED & DERIVED)
        assert not ((STATED | DERIVED) & set(SLICER_DEFAULT))

    @pytest.mark.skipif(_PRUSA is None, reason="PrusaSlicer not installed")
    def test_every_speed_the_slicer_documents_is_decided(self) -> None:
        """A slicer release that adds a speed fails here until someone says
        whether its default is right for a fast machine."""
        documented = _documented_motion_options()
        # The parse itself must still work: every stated speed is documented
        # by any slicer version Kiln drives, so finding none of them means the
        # help format moved and this check would pass by reading nothing.
        assert documented >= STATED, "the help parse lost the stated speeds -- the format moved"
        undecided = documented - STATED - DERIVED - set(SLICER_DEFAULT)
        assert not undecided, "decide these in the ledger: " + ", ".join(sorted(undecided))
