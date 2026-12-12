"""The Bambu Lab P3C is cataloged, on every roster and by every identifier.

The P3C is a seven-tool changer.  Kiln reaches it through the existing Bambu
connection; it does not route work across the tools, so it must never read as
a changer Kiln drives.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from kiln.cli.printer_model_prompt import suggest_bambu_model
from kiln.motion_facts import motion_facts_for
from kiln.multi_material import KILN_DRIVEN_CHANGERS
from kiln.printer_profile_ids import map_printer_hint_to_profile_id
from kiln.printers.bambu import (
    _BAMBU_MODEL_FAMILIES,
    _INTERNAL_STORAGE_FAMILIES,
    _PORT6000_FAMILIES,
    _RTSPS_FAMILIES,
    _SD_CARD_FAMILIES,
    model_of_serial,
)

DATA = Path(__file__).resolve().parents[1] / "src" / "kiln" / "data"

ROSTER_FILES = {
    "printer_profiles": DATA / "design_knowledge" / "printer_profiles.json",
    "safety_profiles": DATA / "safety_profiles.json",
    "printer_intelligence": DATA / "printer_intelligence.json",
    "slicer_profiles": DATA / "slicer_profiles.json",
}


def _body(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return raw.get("profiles", raw.get("printers", raw))


@pytest.mark.parametrize("roster", sorted(ROSTER_FILES))
def test_every_roster_file_carries_the_p3c(roster: str):
    assert _body(ROSTER_FILES[roster])["bambu_p3c"]["display_name"] == "Bambu Lab P3C"


@pytest.mark.parametrize("hint", ["p3c", "P3C", "bambu p3c", "Bambu Lab P3C", "p3c combo"])
def test_the_p3c_names_resolve_to_its_row(hint: str):
    assert map_printer_hint_to_profile_id(hint) == "bambu_p3c"


def test_the_p3c_is_not_mistaken_for_its_siblings():
    assert map_printer_hint_to_profile_id("h3c") == "bambu_h3c"
    assert map_printer_hint_to_profile_id("p2s") == "bambu_p2s"
    assert map_printer_hint_to_profile_id("p1s") == "bambu_p1s"


def test_the_p3c_is_found_by_serial_prefix_model_id_and_name():
    assert suggest_bambu_model("33100A000000001") == "bambu_p3c"
    assert model_of_serial("33100A000000001") == "bambu_p3c"
    assert _BAMBU_MODEL_FAMILIES["331"] == "p3c"
    assert _BAMBU_MODEL_FAMILIES["N11"] == "p3c"
    assert _BAMBU_MODEL_FAMILIES["Bambu Lab P3C"] == "p3c"


def test_the_p3c_prints_from_internal_storage():
    assert "p3c" in _INTERNAL_STORAGE_FAMILIES
    assert "p3c" not in _SD_CARD_FAMILIES


def test_the_p3c_camera_is_whatever_the_printer_reports():
    assert "p3c" not in _RTSPS_FAMILIES | _PORT6000_FAMILIES


def test_the_p3c_motion_block_leaves_the_unstated_cells_unknown():
    facts = motion_facts_for("bambu_p3c")
    assert facts is not None
    assert facts.z_carrier == "bed" and facts.xy_layout == "corexy"
    assert facts.firmware_family == "bambu"
    assert facts.z_home_method is None
    assert facts.park_position_mm is None
    assert facts.purge_wipe_station is None
    assert facts.z_travel_limit_mm is None


def test_the_p3c_rated_bed_is_the_makers_build_volume():
    row = _body(ROSTER_FILES["printer_intelligence"])["bambu_p3c"]
    assert row["rated_build_volume_mm"] == [256, 256, 260]


def test_the_p3c_is_marked_untested():
    support = json.loads((DATA / "printer_support.json").read_text(encoding="utf-8"))
    assert support["printers"]["bambu_p3c"] == {"state": "untested"}


def test_kiln_does_not_drive_the_tool_changer():
    assert "tool_changer" not in KILN_DRIVEN_CHANGERS
