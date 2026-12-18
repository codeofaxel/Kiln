"""A plastic named in another spelling or grade reads the row it belongs to.

"petg", "PETG-HF" and "TPU 95A" each land on a name the lists these doors
read carry; they are answered from it, and a name that lands on none is
said to have none.
"""

from __future__ import annotations

import trimesh

from kiln.design_reasoning import infer_print_settings
from kiln.gcode import filament_change_material
from kiln.generation.validation import estimate_print_time_from_mesh


def _block(tmp_path) -> str:
    path = tmp_path / "block.stl"
    trimesh.creation.box(extents=(40.0, 40.0, 20.0)).export(str(path))
    return str(path)


def test_the_filament_change_name_is_found_whatever_the_spelling():
    assert filament_change_material("pla") == filament_change_material("PLA") == "PLA"
    assert filament_change_material("PA6") == filament_change_material("Nylon") == "Nylon"
    assert filament_change_material("PETG-HF") == filament_change_material("PETG") == "PETG"
    assert filament_change_material("TPU 95A") == filament_change_material("TPU") == "TPU"
    assert filament_change_material("unobtainium") is None
    assert filament_change_material("") is None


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
