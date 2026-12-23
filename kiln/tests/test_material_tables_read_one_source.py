"""Two material lookups read the source that owns their answer, never a copy.

* ``kiln.materials.normalize_material_type`` writes a short name out through
  the shared spelling map, ``kiln.catalog_keys._MATERIAL_ABBREVIATIONS``.
* ``kiln preflight --material`` checks the printer's targets against the
  filament-change temperatures the live-printer filament doors read: each
  material's record (``kiln._pro_material_properties_bridge``).

Each lookup gets two tests: every name it answered still gets the same
answer, and the answer moves when the owning source moves.  Every figure
here is made up.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from kiln import catalog_keys
from kiln.cli.main import cli
from kiln.gcode import FILAMENT_CHANGE_MATERIALS
from kiln.materials import MATERIAL_TYPES, normalize_material_type
from kiln.printers.base import PrinterCapabilities, PrinterState, PrinterStatus

# ---------------------------------------------------------------------------
# normalize_material_type
# ---------------------------------------------------------------------------

#: The short names normalize_material_type wrote out from its own map, and
#: what it answered for each.
SHORT_NAMES_ANSWERED = {"PA": "NYLON", "PA6": "NYLON", "PA12": "NYLON"}


@pytest.mark.parametrize(("raw", "answer"), sorted(SHORT_NAMES_ANSWERED.items()))
def test_every_short_name_gets_the_answer_it_got(raw, answer):
    assert normalize_material_type(raw) == answer
    assert normalize_material_type(f"  {raw.lower()} ") == answer


@pytest.mark.parametrize("name", sorted(MATERIAL_TYPES))
def test_a_name_with_defaults_is_returned_as_it_is(name):
    assert normalize_material_type(name) == name
    assert normalize_material_type(name.lower()) == name


@pytest.mark.parametrize("raw", ["", None, "POLYCARBONATE", "PETG-CF", "PA11", "wood"])
def test_a_name_without_defaults_is_unknown(raw):
    # "POLYCARBONATE" is what the shared map writes "PC" out to; this table
    # spells it "PC", so the long form stays unknown here, as it was.
    assert normalize_material_type(raw) is None


def test_a_short_name_added_to_the_shared_map_is_read(monkeypatch):
    monkeypatch.setitem(catalog_keys._MATERIAL_ABBREVIATIONS, "pa11", "nylon")
    assert normalize_material_type("PA11") == "NYLON"


# ---------------------------------------------------------------------------
# kiln preflight --material
# ---------------------------------------------------------------------------

#: Every material ``kiln preflight --material`` accepts.
PREFLIGHT_MATERIALS = ("PLA", "PETG", "ABS", "TPU", "ASA", "Nylon", "PC")
#: Made-up filament-change figures, the same for every material.
_NOZZLE, _BED = (177.0, 288.0), (33.0, 44.0)


def _preflight(material: str, tool_target: float, bed_target: float) -> dict:
    adapter = MagicMock()
    adapter.name = "mock"
    adapter.capabilities = PrinterCapabilities()
    adapter.get_state.return_value = PrinterState(
        connected=True,
        state=PrinterStatus.IDLE,
        tool_temp_actual=22.0,
        tool_temp_target=tool_target,
        bed_temp_actual=22.0,
        bed_temp_target=bed_target,
    )
    with patch("kiln.cli.main._get_adapter_from_ctx", return_value=adapter):
        result = CliRunner().invoke(cli, ["preflight", "--material", material, "--json"], catch_exceptions=False)
    checks = json.loads(result.output)["data"]["checks"]
    (match,) = [c for c in checks if c["name"] == "material_match"]
    return match


def test_preflight_accepts_exactly_the_listed_materials():
    assert set(PREFLIGHT_MATERIALS) == set(FILAMENT_CHANGE_MATERIALS)


@pytest.mark.parametrize("material", PREFLIGHT_MATERIALS)
def test_preflight_checks_every_material_against_its_record(material, material_records):
    from kiln._pro_material_properties_bridge import listed_temperatures

    material_records(
        listed_temperatures(material).material_id,
        filament_change_nozzle_range_c=list(_NOZZLE),
        filament_change_bed_range_c=list(_BED),
    )
    (tool_min, tool_max), (bed_min, bed_max) = _NOZZLE, _BED

    assert _preflight(material, tool_min, bed_min)["passed"] is True
    assert _preflight(material, tool_max, bed_max)["passed"] is True

    too_hot = _preflight(material, tool_max + 1, bed_max + 1)
    assert too_hot["passed"] is False
    assert too_hot["message"] == (
        f"Tool target ({tool_max + 1:.0f}C) outside {material} range ({tool_min:g}-{tool_max:g}C); "
        f"Bed target ({bed_max + 1:.0f}C) outside {material} range ({bed_min:g}-{bed_max:g}C)"
    )
    # A whole-degree range reads as whole degrees, never "180.0-220.0C".
    assert ".0-" not in too_hot["message"]


def test_preflight_follows_the_record(material_records):
    material_records("pla", filament_change_nozzle_range_c=list(_NOZZLE), filament_change_bed_range_c=list(_BED))
    assert _preflight("PLA", 200.0, 40.0)["passed"] is True
    material_records("pla", filament_change_nozzle_range_c=[101.0, 121.0], filament_change_bed_range_c=[11.0, 21.0])
    moved = _preflight("PLA", 200.0, 40.0)
    assert moved["passed"] is False
    assert "outside PLA range (101-121C)" in moved["message"]
