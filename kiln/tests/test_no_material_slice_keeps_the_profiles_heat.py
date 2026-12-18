"""A slice that names no material heats to the printer profile's own temperatures.

Kiln's printer profiles are tuned for the material a slice naming none says
it is (:data:`kiln.slicer_material.PROFILE_MATERIAL`), so such a slice prints
at the profile's own first-layer and later-layer nozzle and bed
temperatures, on every slicer, whether that material's record is in hand or
not.  Each case runs on every slicer installed here; the temperatures it
expects are read from the profile the slice is made with, never written here.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

from kiln import _pro_material_properties_bridge as bridge
from kiln.served_answer import Miss

#: Each slicer route, the program it runs and the printer its case slices for.
_ROUTES: dict[str, tuple[str, tuple[str, ...]]] = {
    "prusaslicer": ("/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer", ("bambu_a1", "default")),
    "orcaslicer": ("/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer", ("bambu_a1", "default")),
    "bambu_studio": ("/Applications/BambuStudio.app/Contents/MacOS/BambuStudio", ("bambu_a1", "default")),
    "creality_print": ("/Applications/Creality Print.app/Contents/MacOS/CrealityPrint", ("k1",)),
}
_CASES = [
    (route, printer)
    for route, (program, printers) in _ROUTES.items()
    if os.path.isfile(program) and os.access(program, os.X_OK)
    for printer in printers
]
#: The profile's four temperatures, first layer first.
_NOZZLE = ("first_layer_temperature", "temperature")
_BED = ("first_layer_bed_temperature", "bed_temperature")


@pytest.fixture(params=["in_hand", "signed_out"])
def posture(request, monkeypatch, tmp_path):
    """The material's record as the tests serve it (made up), or not in hand."""
    if request.param == "signed_out":
        monkeypatch.setitem(sys.modules, "kiln_pro", None)
        monkeypatch.setattr(bridge, "KEEP_DIR", tmp_path / "material_properties")
        monkeypatch.setattr(
            bridge, "_served", lambda key, *, asked_by_user: (None, Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED")),
        )
    bridge._answers.clear()
    yield request.param
    bridge._answers.clear()


def _cube(path: Path) -> str:
    trimesh = pytest.importorskip("trimesh")
    mesh = trimesh.creation.box(extents=[20, 20, 10])
    mesh.apply_translation([10, 10, 5])
    mesh.export(path)
    return str(path)


def _heat(gcode: str) -> dict[str, list[int]]:
    """The nozzle's and the bed's targets, in file order, the switch-offs left out."""
    found: dict[str, list[int]] = {"nozzle": [], "bed": []}
    for line in gcode.splitlines():
        hit = re.match(r"^(M104|M109|M140|M190)\b.*?\bS(\d+)", line.split(";")[0])
        if hit and int(hit.group(2)) > 0:
            found["nozzle" if hit.group(1) in ("M104", "M109") else "bed"].append(int(hit.group(2)))
    return found


def _own(settings: dict[str, str], keys: tuple[str, str]) -> tuple[int, int]:
    """The profile's own first-layer and later-layer figure for one heater."""
    return tuple(round(float(str(settings[key]).split(",")[0].split(";")[0])) for key in keys)  # type: ignore[return-value]


def _assert_heats_to(heat: list[int], own: tuple[int, int], what: str) -> None:
    first, later = own
    assert heat, f"the slice sets no {what} temperature"
    assert heat[0] == first, f"the first layer's {what} is {heat[0]}, the profile's own is {first}"
    assert set(heat) <= {first, later}, f"{what} temperatures {sorted(set(heat))} beside the profile's {own}"
    if later != first:
        assert later in heat, f"the later layers' {what} {later} never set"


@pytest.mark.skipif(not _CASES, reason="no slicer installed")
@pytest.mark.parametrize(("route", "printer"), _CASES)
def test_a_slice_naming_no_material_heats_to_the_profiles_own(posture, tmp_path, route, printer):
    from kiln.slicer import slice_file
    from kiln.slicer_orca import ini_to_settings
    from kiln.slicer_profiles import resolve_slicer_profile

    profile = resolve_slicer_profile(printer)
    settings = ini_to_settings(profile)
    result = slice_file(
        _cube(tmp_path / "c.stl"), profile=profile, slicer_path=_ROUTES[route][0], output_dir=str(tmp_path / "out"),
    )
    heat = _heat(Path(result.output_path).read_text(errors="replace"))
    _assert_heats_to(heat["nozzle"], _own(settings, _NOZZLE), "nozzle")
    _assert_heats_to(heat["bed"], _own(settings, _BED), "bed")
    assert "preset instead" not in result.message


@pytest.mark.parametrize("printer", ["bambu_a1", "default"])
def test_the_orca_family_presets_carry_the_profiles_own(posture, printer):
    """The settings every Orca-family slicer is handed, before any slicer runs."""
    from kiln.slicer_filament import ensure_profile_filament
    from kiln.slicer_orca import ini_to_settings, settings_to_orca_presets
    from kiln.slicer_profiles import resolve_slicer_profile

    profile = resolve_slicer_profile(printer)
    own = ini_to_settings(profile)
    written, _filament = ensure_profile_filament(profile)
    handed = ini_to_settings(written)
    for key in (*_NOZZLE, *_BED):
        assert handed[key] == own[key], key
    filament = settings_to_orca_presets(handed).filament
    assert _own(own, _NOZZLE) == (
        round(float(filament["nozzle_temperature_initial_layer"][0])), round(float(filament["nozzle_temperature"][0]))
    )
    plates = {k: round(float(v[0])) for k, v in filament.items() if k.endswith(("_plate_temp", "_plate_temp_initial_layer"))}
    assert plates and all(
        value == _own(own, _BED)[0 if key.endswith("_initial_layer") else 1] for key, value in plates.items()
    ), plates
