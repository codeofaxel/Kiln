"""A plastic named in another spelling or grade reads the row it belongs to.

"petg", "PETG-HF" and "TPU 95A" each have a row in the tables these doors
read; they are answered from it, and a name with no row is said to have
none.
"""

from __future__ import annotations

import trimesh

from kiln.design_reasoning import infer_print_settings
from kiln.gcode import material_temp_range, validate_gcode_for_material
from kiln.generation.validation import estimate_print_time_from_mesh


def _block(tmp_path) -> str:
    path = tmp_path / "block.stl"
    trimesh.creation.box(extents=(40.0, 40.0, 20.0)).export(str(path))
    return str(path)


def test_the_temperature_row_is_found_whatever_the_spelling():
    assert material_temp_range("pla") == material_temp_range("PLA") is not None
    assert material_temp_range("PA6") == material_temp_range("Nylon") is not None
    assert material_temp_range("PETG-HF") == material_temp_range("PETG")
    assert material_temp_range("TPU 95A") == material_temp_range("TPU")
    assert material_temp_range("unobtainium") is None
    assert material_temp_range("") is None


def test_a_nozzle_too_hot_for_the_plastic_is_said_in_any_spelling():
    for name in ("PLA", "pla", "PETG-HF", "TPU 95A"):
        said = " ".join(validate_gcode_for_material(["M104 S320"], name).warnings)
        assert "Unknown material" not in said, name
        assert "320" in said, name


def test_a_plastic_with_no_row_is_said_to_have_none():
    said = " ".join(validate_gcode_for_material(["M104 S210"], "unobtainium").warnings)
    assert "Unknown material" in said


def test_print_settings_are_the_named_plastics_own(tmp_path):
    block = _block(tmp_path)
    petg = infer_print_settings(block, material="PETG")
    grade = infer_print_settings(block, material="PETG-HF")
    pla = infer_print_settings(block, material="PLA")
    assert grade.infill_percent == petg.infill_percent != pla.infill_percent
    assert not any("no settings of its own" in note for note in grade.special_notes)


def test_print_settings_for_a_plastic_with_no_row_say_whose_they_are(tmp_path):
    out = infer_print_settings(_block(tmp_path), material="unobtainium")
    assert any("unobtainium" in note and "PLA" in note for note in out.special_notes)


def test_the_weight_estimate_uses_the_named_plastics_own_density(tmp_path):
    block = _block(tmp_path)
    assert (
        estimate_print_time_from_mesh(block, material="Rapid PETG")["filament_g"]
        == estimate_print_time_from_mesh(block, material="PETG")["filament_g"]
        > estimate_print_time_from_mesh(block, material="ABS")["filament_g"]
    )
    assert (
        estimate_print_time_from_mesh(block, material="TPU 95A")["filament_g"]
        == estimate_print_time_from_mesh(block, material="TPU")["filament_g"]
    )
