"""A slice with no printing temperatures in hand prints at the slicer's own preset.

When a material's printing temperatures are not in hand (here: no kiln-pro,
nothing kept, Kiln signed out) and the printer's own
settings for it are not either, a slice made with Kiln's profile takes them
from the installed slicer's own preset for that filament, read off this
computer, and says so in its message.  When the slicer keeps no such preset,
nothing is sliced.  Each case runs on every slicer installed here; the
figures it expects are read from that slicer's own preset, never written here.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

from kiln import _pro_material_properties_bridge as bridge
from kiln.served_answer import Miss

_SLICERS = {
    "prusaslicer": "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer",
    "orcaslicer": "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer",
    "bambu_studio": "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio",
}
_INSTALLED = [name for name, path in _SLICERS.items() if os.path.isfile(path) and os.access(path, os.X_OK)]
_PRINTER = "bambu_a1"


@pytest.fixture
def absent(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    monkeypatch.setattr(bridge, "KEEP_DIR", tmp_path / "material_properties")
    monkeypatch.setattr(
        bridge, "_served", lambda key, *, asked_by_user: (None, Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED")),
    )
    monkeypatch.setattr("kiln.slicer_material._printer_settings", lambda printer_id, catalog_id: None)
    # A ceiling above every preset, so what reaches the file is the preset's own figure.
    monkeypatch.setattr("kiln.slicer_material._limits", lambda printer_id: {"hotend": 999.0, "bed": 999.0})
    bridge._answers.clear()
    yield
    bridge._answers.clear()


def _cube(path: Path) -> str:
    trimesh = pytest.importorskip("trimesh")
    mesh = trimesh.creation.box(extents=[20, 20, 20])
    mesh.apply_translation([10, 10, 10])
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


def _preset(slicer_id: str, filament_type: str):
    from kiln.maker_slicer import maker_temperatures
    from kiln.slicer import SlicerInfo, slicer_name
    from kiln.slicer_profiles import roster_display_name

    path = _SLICERS[slicer_id]
    return maker_temperatures(
        filament_type, slicer=SlicerInfo(path=path, name=slicer_name(path)), printer_name=roster_display_name(_PRINTER),
    )


@pytest.mark.skipif(not _INSTALLED, reason="no slicer installed")
@pytest.mark.parametrize("slicer_id", _INSTALLED)
class TestTheSlicersOwnPreset:
    def test_petg_prints_at_the_slicers_own_petg_preset(self, absent, tmp_path, slicer_id):
        from kiln.slicer import slice_file
        from kiln.slicer_profiles import resolve_slicer_profile

        petg = _preset(slicer_id, "PETG")
        assert petg is not None, "the premise: the slicer keeps a PETG preset for this printer"
        result = slice_file(
            _cube(tmp_path / "c.stl"), profile=resolve_slicer_profile(_PRINTER), material="PETG",
            slicer_path=_SLICERS[slicer_id], output_dir=str(tmp_path / "out"),
        )
        heat = _heat(Path(result.output_path).read_text(errors="replace"))
        assert heat["nozzle"][0] == round(petg.nozzle_first) and heat["bed"][0] == round(petg.bed_first)
        assert set(heat["nozzle"]) <= {round(petg.nozzle_first), round(petg.nozzle)}
        assert set(heat["bed"]) <= {round(petg.bed_first), round(petg.bed)}
        pla = _preset(slicer_id, "PLA")
        if pla is not None:
            assert (pla.nozzle_first, pla.bed_first) != (petg.nozzle_first, petg.bed_first)
        assert f"own {petg.preset_said} preset" in result.message and "Kiln is signed out" in result.message

    def test_in_hand_petg_prints_at_kilns_own_figures(self, tmp_path, slicer_id, monkeypatch):
        from kiln.slicer import slice_file
        from kiln.slicer_material import material_needs
        from kiln.slicer_profiles import resolve_slicer_profile

        monkeypatch.setattr("kiln.slicer_material._printer_settings", lambda printer_id, catalog_id: None)
        values = material_needs("PETG", printer_id=_PRINTER).values()
        result = slice_file(
            _cube(tmp_path / "c.stl"), profile=resolve_slicer_profile(_PRINTER), material="PETG",
            slicer_path=_SLICERS[slicer_id], output_dir=str(tmp_path / "out"),
        )
        heat = _heat(Path(result.output_path).read_text(errors="replace"))
        assert heat["nozzle"][0] == int(values["first_layer_temperature"])
        assert heat["bed"][0] == int(values["first_layer_bed_temperature"])
        assert "preset instead" not in result.message


@pytest.mark.skipif(not _INSTALLED, reason="no slicer installed")
@pytest.mark.parametrize("slicer_id", _INSTALLED)
@pytest.mark.parametrize("material", ["PETG", "ABS", "TPU"])
def test_another_plastic_never_prints_at_the_generic_profiles_figures(absent, tmp_path, slicer_id, material):
    """With nothing in hand, a plastic other than the one the generic profile
    is tuned for prints at its own preset, never at the profile's figures."""
    from kiln.slicer import slice_file
    from kiln.slicer_profiles import get_slicer_profile, resolve_slicer_profile

    if _preset(slicer_id, material) is None:
        pytest.skip(f"the slicer keeps no {material} preset for this printer")
    tuned = get_slicer_profile("default").settings
    tuned_nozzle = {int(tuned[k]) for k in ("temperature", "first_layer_temperature")}
    tuned_bed = {int(tuned[k]) for k in ("bed_temperature", "first_layer_bed_temperature")}
    result = slice_file(
        _cube(tmp_path / "c.stl"), profile=resolve_slicer_profile(_PRINTER), material=material,
        slicer_path=_SLICERS[slicer_id], output_dir=str(tmp_path / "out"),
    )
    heat = _heat(Path(result.output_path).read_text(errors="replace"))
    assert heat["nozzle"] and heat["bed"]
    assert not (set(heat["nozzle"]) <= tuned_nozzle and set(heat["bed"]) <= tuned_bed)
    assert "preset instead" in result.message


@pytest.mark.skipif("prusaslicer" not in _INSTALLED, reason="PrusaSlicer not installed")
def test_no_preset_of_its_own_and_nothing_is_sliced(absent, tmp_path):
    from kiln.slicer import MaterialNotPrintableError, slice_file
    from kiln.slicer_material import TEMPERATURES_NOT_IN_HAND
    from kiln.slicer_profiles import resolve_slicer_profile

    assert _preset("prusaslicer", "ASA") is None, "the premise: PrusaSlicer keeps no generic ASA preset"
    with pytest.raises(MaterialNotPrintableError) as caught:
        slice_file(
            _cube(tmp_path / "c.stl"), profile=resolve_slicer_profile(_PRINTER), material="ASA",
            slicer_path=_SLICERS["prusaslicer"], output_dir=str(tmp_path / "out"),
        )
    assert caught.value.code == TEMPERATURES_NOT_IN_HAND
    said = str(caught.value)
    assert "another material's temperatures" in said and "`temperature`" in said and "Kiln is signed out" in said
    assert not list((tmp_path / "out").glob("*.gcode"))


@pytest.mark.skipif("prusaslicer" not in _INSTALLED, reason="PrusaSlicer not installed")
def test_stated_temperatures_need_no_preset(absent, tmp_path):
    from kiln.slicer import slice_file
    from kiln.slicer_profiles import profile_with_overrides, resolve_slicer_profile

    profile = profile_with_overrides(
        resolve_slicer_profile(_PRINTER),
        {"temperature": "201", "first_layer_temperature": "201", "bed_temperature": "51", "first_layer_bed_temperature": "51"},
    )
    result = slice_file(
        _cube(tmp_path / "c.stl"), profile=profile, material="ASA",
        slicer_path=_SLICERS["prusaslicer"], output_dir=str(tmp_path / "out"),
    )
    heat = _heat(Path(result.output_path).read_text(errors="replace"))
    assert heat["nozzle"][0] == 201 and heat["bed"][0] == 51
