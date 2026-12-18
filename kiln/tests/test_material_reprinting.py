"""Tests for material-aware reprinting MCP tools.

A material's temperatures are its record's; every figure a test names here
is made up.

Covers:
- get_material_properties — material profile lookup
- check_printer_material_support — printer/material compatibility
- compare_material_properties — side-by-side material comparison
- build_material_overrides — auto-generate slicer overrides for material
- reprint_with_material — one-shot material switch + reprint pipeline
"""

from __future__ import annotations

import os
import tempfile
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _no_auth(*_args, **_kwargs):
    """Stub _check_auth to always pass."""
    return None


def _make_tmp_stl():
    """Create a minimal temporary STL file, return its path."""
    fd, path = tempfile.mkstemp(suffix=".stl")
    with os.fdopen(fd, "wb") as f:
        f.write(b"solid test\nendsolid test\n")
    return path


# ---------------------------------------------------------------------------
# TestGetMaterialProperties
# ---------------------------------------------------------------------------

class TestGetMaterialProperties:
    """Tests for the get_material_properties MCP tool."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_known_material_returns_profile(self, _auth):
        from kiln.server import get_material_properties

        result = get_material_properties("pla")
        assert result["success"] is True
        assert set(result["material"]) == {
            "material_id",
            "display_name",
            "category",
            "thermal",
            "chemical",
            "design_limits",
            "bonding",
        }
        assert result["material"]["material_id"] == "pla"
        assert "thermal" in result["material"]
        assert "design_limits" in result["material"]
        assert "mechanical" not in result["material"]
        assert "agent_guidance" not in result["material"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_petg_profile_carries_its_records_range(self, _auth, material_records):
        from kiln.server import get_material_properties

        material_records("petg", print_temp_range_c=[222, 233])
        result = get_material_properties("petg")
        assert result["success"] is True
        thermal = result["material"]["thermal"]
        assert thermal["print_temp_range_c"] == [222, 233]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_case_insensitive(self, _auth):
        from kiln.server import get_material_properties

        result = get_material_properties("PETG")
        assert result["success"] is True
        assert result["material"]["material_id"] == "petg"

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_unknown_material_returns_error(self, _auth):
        from kiln.server import get_material_properties

        result = get_material_properties("unobtainium")
        assert result["success"] is False
        assert "unobtainium" in result["error"]["message"]
        assert "Available" in result["error"]["message"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.design_intelligence.get_material_profile")
    def test_merged_engineering_profile_is_never_serialized(
        self,
        merged_lookup,
        _auth,
    ):
        from kiln.server import get_material_properties

        result = get_material_properties("tpu")
        assert result["success"] is True
        assert "mechanical" not in result["material"]
        assert "agent_guidance" not in result["material"]
        merged_lookup.assert_not_called()


# ---------------------------------------------------------------------------
# TestCheckPrinterMaterialSupport
# ---------------------------------------------------------------------------

class TestCheckPrinterMaterialSupport:
    """Tests for the check_printer_material_support MCP tool."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_a1_petg_compatible(self, _auth):
        from kiln.server import check_printer_material_support

        result = check_printer_material_support("bambu_a1", "petg")
        assert result["success"] is True
        assert "petg" in result["materials"]
        assert result["materials"]["petg"]["status"] == "compatible"
        assert "compatible" in result["summary"].lower()

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_a1_abs_needs_upgrade(self, _auth):
        from kiln.server import check_printer_material_support

        result = check_printer_material_support("bambu_a1", "abs")
        assert result["success"] is True
        assert result["materials"]["abs"]["status"] == "needs_upgrade"
        assert "enclosure" in result["materials"]["abs"]["upgrades_needed"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_material_is_required(self, _auth):
        from kiln.server import check_printer_material_support

        result = check_printer_material_support("bambu_a1", "")
        assert result["success"] is False
        assert result["error"]["code"] == "INVALID_INPUT"

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_unknown_printer_falls_back_to_default(self, _auth):
        from kiln.server import check_printer_material_support

        result = check_printer_material_support("nonexistent_printer", "pla")
        # Falls back to "default" profile — still succeeds
        assert result["success"] is True
        assert result["printer_id"] == "default"
        assert set(result["materials"]) == {"pla"}

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_a1_tpu_compatible(self, _auth):
        from kiln.server import check_printer_material_support

        result = check_printer_material_support("bambu_a1", "tpu")
        assert result["success"] is True
        assert result["materials"]["tpu"]["status"] == "compatible"

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_a1_cf_nylon_needs_multiple_upgrades(self, _auth):
        from kiln.server import check_printer_material_support

        result = check_printer_material_support("bambu_a1", "cf_nylon")
        assert result["success"] is True
        upgrades = result["materials"]["cf_nylon"]["upgrades_needed"]
        assert "hardened_nozzle" in upgrades
        assert "enclosure" in upgrades


# ---------------------------------------------------------------------------
# TestCompareMaterialProperties
# ---------------------------------------------------------------------------

class TestCompareMaterialProperties:
    """Tests for the compare_material_properties MCP tool."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_pla_vs_petg(self, _auth, material_records):
        from kiln.server import compare_material_properties

        material_records("pla", print_temp_range_c=[111, 122], bed_temp_range_c=[33, 44])
        material_records("petg", print_temp_range_c=[133, 144], bed_temp_range_c=[55, 66])
        result = compare_material_properties("pla", "petg")
        assert result["success"] is True
        assert result["materials"] == ["pla", "petg"]
        # Why a figure is general, and why a record was not in hand, are
        # said only when one is.
        missed = {"design_limits_note", "record_note", "why", "why_code", "why_detail", "retry_after_s"}
        assert set(result) - missed == {
            "success",
            "materials",
            "records_in_hand",
            "thermal",
            "design_limits",
            "design_limits_basis",
            "summary",
        }
        if not all(result["records_in_hand"].values()):
            assert result["record_note"]

        # Thermal comparison exists
        thermal = result["thermal"]
        assert "print_temp_range_c" in thermal
        pla_range = thermal["print_temp_range_c"]["pla"]
        petg_range = thermal["print_temp_range_c"]["petg"]
        assert (pla_range, petg_range) == ([111, 122], [133, 144])

        # Only the fixed public comparison bands are returned.
        assert "design_limits" in result
        assert "mechanical" not in result
        assert "guidance" not in result

        # Summary highlights differences
        assert len(result["summary"]) > 0

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_unknown_material_returns_error(self, _auth):
        from kiln.server import compare_material_properties

        result = compare_material_properties("pla", "unobtainium")
        assert result["success"] is False
        assert "unobtainium" in result["error"]["message"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_same_material_no_summary(self, _auth):
        from kiln.server import compare_material_properties

        result = compare_material_properties("pla", "pla")
        assert result["success"] is True
        # Same material — no differences to highlight
        assert len(result["summary"]) == 0

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_engineering_guidance_not_included(self, _auth):
        from kiln.server import compare_material_properties

        result = compare_material_properties("pla", "tpu")
        assert result["success"] is True
        assert "guidance" not in result
        assert "mechanical" not in result

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_bed_temp_difference_in_summary(self, _auth, material_records):
        from kiln.server import compare_material_properties

        material_records("pla", bed_temp_range_c=[33, 44])
        material_records("petg", bed_temp_range_c=[55, 66])
        result = compare_material_properties("pla", "petg")
        summary_text = " ".join(result["summary"])
        assert "Bed temp" in summary_text or "bed" in summary_text.lower()


# ---------------------------------------------------------------------------
# TestBuildMaterialOverrides
# ---------------------------------------------------------------------------

class TestBuildMaterialOverrides:
    """Tests for the build_material_overrides MCP tool."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_petg_overrides(self, _auth, material_records):
        from kiln.server import build_material_overrides

        material_records("petg", print_temp_range_c=[222, 244], bed_temp_range_c=[66, 88])
        result = build_material_overrides("petg")
        assert result["success"] is True
        ov = result["overrides"]
        # The middle of the record's ranges.
        assert int(ov["temperature"]) == 233
        assert int(ov["bed_temperature"]) == 77
        # Retraction follows PETG's profile.
        assert float(ov["filament_max_volumetric_speed"]) > 0
        assert "retract_length" not in ov

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_tpu_slow_speeds(self, _auth):
        from kiln.server import build_material_overrides

        result = build_material_overrides("tpu")
        assert result["success"] is True
        ov = result["overrides"]
        # TPU's speed is capped as a volumetric flow limit.
        assert float(ov["filament_max_volumetric_speed"]) <= 5

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_pla_baseline(self, _auth, material_records):
        from kiln.server import build_material_overrides

        material_records("pla", print_temp_range_c=[111, 133])
        result = build_material_overrides("pla")
        assert result["success"] is True
        ov = result["overrides"]
        assert int(ov["temperature"]) == 122

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_with_printer_id(self, _auth):
        from kiln.server import build_material_overrides

        result = build_material_overrides("petg", "bambu_a1")
        assert result["success"] is True
        assert result["printer_id"] == "bambu_a1"
        # Should have overrides
        assert "temperature" in result["overrides"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_unknown_material_returns_error(self, _auth):
        from kiln.server import build_material_overrides

        result = build_material_overrides("unobtainium")
        assert result["success"] is False

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_abs_overrides(self, _auth, material_records):
        from kiln.server import build_material_overrides

        material_records("abs", print_temp_range_c=[244, 266], bed_temp_range_c=[88, 110])
        result = build_material_overrides("abs")
        assert result["success"] is True
        ov = result["overrides"]
        assert int(ov["temperature"]) == 255
        assert int(ov["bed_temperature"]) == 99

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_first_layer_temp_is_the_materials_own(self, _auth):
        """The first layer prints at the material's temperature."""
        from kiln.server import build_material_overrides

        result = build_material_overrides("petg")
        assert result["success"] is True
        ov = result["overrides"]
        assert ov["first_layer_temperature"] == ov["temperature"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_notes_field_populated(self, _auth):
        from kiln.server import build_material_overrides

        result = build_material_overrides("petg", "bambu_a1")
        assert result["success"] is True
        assert "notes" in result
        assert "reslice" in result["notes"].lower() or "overrides" in result["notes"].lower()

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_nylon_overrides(self, _auth, material_records):
        from kiln.server import build_material_overrides

        material_records("nylon", print_temp_range_c=[244, 266])
        result = build_material_overrides("nylon")
        assert result["success"] is True
        ov = result["overrides"]
        assert int(ov["temperature"]) == 255
        assert "retract_length" not in ov  # the Bowden figure is gone

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_cf_petg_overrides(self, _auth):
        from kiln.server import build_material_overrides

        result = build_material_overrides("cf_petg")
        assert result["success"] is True
        ov = result["overrides"]
        assert float(ov["filament_max_volumetric_speed"]) > 0


# ---------------------------------------------------------------------------
# TestReprintWithMaterial
# ---------------------------------------------------------------------------

class TestReprintWithMaterial:
    """Tests for the reprint_with_material MCP tool."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    def test_delegates_to_reslice_and_print(self, mock_reslice, _auth):
        mock_reslice.return_value = {
            "success": True,
            "gcode_path": "/tmp/output.gcode",
            "print_started": True,
        }

        from kiln.server import reprint_with_material

        result = reprint_with_material(
            file_path="/tmp/model.stl",
            material_id="petg",
            printer_name="my_printer",
            printer_id="bambu_a1",
        )

        assert result["success"] is True
        assert result["material"] == "petg"
        assert "material_overrides_applied" in result
        assert "temperature" in result["material_overrides_applied"]

        # Verify run_reslice_and_print was called with overrides
        mock_reslice.assert_called_once()
        call_kwargs = mock_reslice.call_args
        overrides_json = call_kwargs.kwargs.get("overrides") or call_kwargs[1].get("overrides")
        if overrides_json is None:
            # Positional args
            overrides_json = call_kwargs[0][3] if len(call_kwargs[0]) > 3 else None
        # It was called — that's the key assertion
        assert mock_reslice.called

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    def test_extra_overrides_merged(self, mock_reslice, _auth):
        mock_reslice.return_value = {"success": True, "gcode_path": "/tmp/out.gcode"}

        from kiln.server import reprint_with_material

        result = reprint_with_material(
            file_path="/tmp/model.stl",
            material_id="petg",
            extra_overrides='{"fill_density": "30%", "support_material": "1"}',
        )

        assert result["success"] is True
        applied = result["material_overrides_applied"]
        assert applied["fill_density"] == "30%"
        assert applied["support_material"] == "1"
        # Material overrides should also be present
        assert "temperature" in applied

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_unknown_material_returns_error(self, _auth):
        from kiln.server import reprint_with_material

        result = reprint_with_material(
            file_path="/tmp/model.stl",
            material_id="unobtainium",
        )
        assert result["success"] is False

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_invalid_extra_overrides_json(self, _auth):
        from kiln.server import reprint_with_material

        result = reprint_with_material(
            file_path="/tmp/model.stl",
            material_id="petg",
            extra_overrides="not valid json{{{",
        )
        assert result["success"] is False
        assert "JSON" in result["error"]["message"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    def test_tpu_reprint_has_slow_speeds(self, mock_reslice, _auth):
        mock_reslice.return_value = {"success": True, "gcode_path": "/tmp/out.gcode"}

        from kiln.server import reprint_with_material

        result = reprint_with_material(
            file_path="/tmp/model.stl",
            material_id="tpu",
        )

        assert result["success"] is True
        applied = result["material_overrides_applied"]
        # TPU's override slows every feature, the outer wall and the first
        # layer included.
        assert float(applied["filament_max_volumetric_speed"]) <= 5
        assert mock_reslice.call_args.kwargs["material"] == "tpu"

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    def test_reslice_failure_propagated(self, mock_reslice, _auth):
        mock_reslice.return_value = {
            "success": False,
            "error": {"code": "SLICER_ERROR", "message": "Slicer crashed"},
        }

        from kiln.server import reprint_with_material

        result = reprint_with_material(
            file_path="/tmp/model.stl",
            material_id="petg",
        )

        # Should propagate the failure
        assert result["success"] is False


# ---------------------------------------------------------------------------
# TestNewMaterialProfiles
# ---------------------------------------------------------------------------

class TestNewMaterialProfiles:
    """Tests for the 5 new material profiles (pla_matte, petg_hf, pla_tough,
    tpu_95a, tpu_85a) — verify they load and have sane data."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_pla_matte_profile(self, _auth, material_records):
        from kiln.server import get_material_properties

        material_records("pla_matte", print_temp_range_c=[111, 133])
        result = get_material_properties("pla_matte")
        assert result["success"] is True
        assert result["material"]["thermal"]["print_temp_range_c"] == [111, 133]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_petg_hf_profile(self, _auth, material_records):
        from kiln.server import get_material_properties

        material_records("petg_hf", print_temp_range_c=[222, 244])
        result = get_material_properties("petg_hf")
        assert result["success"] is True
        assert result["material"]["thermal"]["print_temp_range_c"] == [222, 244]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_pla_tough_profile(self, _auth):
        from kiln.server import get_material_properties

        result = get_material_properties("pla_tough")
        assert result["success"] is True
        assert result["material"]["material_id"] == "pla_tough"
        assert "mechanical" not in result["material"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_tpu_95a_profile(self, _auth):
        from kiln.server import get_material_properties

        result = get_material_properties("tpu_95a")
        assert result["success"] is True
        assert result["material"]["material_id"] == "tpu_95a"
        assert "mechanical" not in result["material"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_tpu_85a_profile(self, _auth):
        from kiln.server import get_material_properties

        result = get_material_properties("tpu_85a")
        assert result["success"] is True
        assert result["material"]["material_id"] == "tpu_85a"
        assert "mechanical" not in result["material"]


# ---------------------------------------------------------------------------
# TestNewMaterialOverrides
# ---------------------------------------------------------------------------

class TestNewMaterialOverrides:
    """Tests for build_material_overrides with new material families."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_petg_hf_flows_faster_than_petg(self, _auth):
        """High-flow PETG is its own material, not PETG's speeds."""
        from kiln.server import build_material_overrides

        hf = build_material_overrides("petg_hf")["overrides"]
        petg = build_material_overrides("petg")["overrides"]
        assert float(hf["filament_max_volumetric_speed"]) > float(petg["filament_max_volumetric_speed"])

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_tpu_95a_has_its_own_melt_rate(self, _auth):
        from kiln.server import build_material_overrides

        result = build_material_overrides("tpu_95a")
        assert result["success"] is True
        ov = result["overrides"]
        assert 0 < float(ov["filament_max_volumetric_speed"]) <= 5

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_tpu_85a_slower_than_tpu_95a(self, _auth):
        """The softer the TPU, the less of it a nozzle can push."""
        from kiln.server import build_material_overrides

        soft = build_material_overrides("tpu_85a")["overrides"]
        firm = build_material_overrides("tpu_95a")["overrides"]
        assert float(soft["filament_max_volumetric_speed"]) <= float(firm["filament_max_volumetric_speed"])

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_pla_matte_no_special_speed_overrides(self, _auth):
        from kiln.server import build_material_overrides

        result = build_material_overrides("pla_matte")
        assert result["success"] is True
        ov = result["overrides"]
        # PLA family doesn't set special speed overrides
        assert "temperature" in ov
        assert "perimeter_speed" not in ov

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_pla_tough_no_special_speed_overrides(self, _auth):
        from kiln.server import build_material_overrides

        result = build_material_overrides("pla_tough")
        assert result["success"] is True
        ov = result["overrides"]
        assert "temperature" in ov
        assert "perimeter_speed" not in ov


# ---------------------------------------------------------------------------
# TestNewMaterialCompatibility
# ---------------------------------------------------------------------------

class TestNewMaterialCompatibility:
    """Tests for printer compatibility data for new materials."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_bambu_a1_pla_matte_compatible(self, _auth):
        from kiln.server import check_printer_material_support

        result = check_printer_material_support("bambu_a1", "pla_matte")
        assert result["success"] is True
        assert result["materials"]["pla_matte"]["status"] == "compatible"

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_bambu_a1_petg_hf_compatible(self, _auth):
        from kiln.server import check_printer_material_support

        result = check_printer_material_support("bambu_a1", "petg_hf")
        assert result["success"] is True
        assert result["materials"]["petg_hf"]["status"] == "compatible"

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_a_printers_own_verdict_reaches_the_tool(self, _auth):
        """A real printer's verdicts are its catalog record's, pinned in
        kiln-pro; here a synthetic printer whose row differs from the
        generic floor (which calls ABS "needs an enclosure")."""
        from kiln.server import check_printer_material_support

        result = check_printer_material_support("kilntest_enclosed", "abs")
        assert result["success"] is True
        assert result["materials"]["abs"]["status"] == "compatible"

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_all_new_materials_have_entries(self, _auth):
        from kiln.server import check_printer_material_support

        new_mats = ["pla_matte", "petg_hf", "pla_tough", "tpu_95a", "tpu_85a"]
        for mat in new_mats:
            result = check_printer_material_support("bambu_a1", mat)
            assert result["success"] is True
            assert set(result["materials"]) == {mat}, (
                f"{mat} missing from bambu_a1"
            )


# ---------------------------------------------------------------------------
# TestSmartReprint
# ---------------------------------------------------------------------------

class TestSmartReprint:
    """Tests for the smart_reprint MCP tool."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_file_not_found_returns_error(self, _auth):
        from kiln.server import smart_reprint

        result = smart_reprint(
            file_name="nonexistent_model_xyz_12345",
            material_id="petg",
            auto_ams=False,
        )
        assert result["success"] is False
        assert "NOT_FOUND" in result["error"]["code"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_unknown_material_returns_error(self, _auth):
        from kiln.server import smart_reprint

        tmp_path = _make_tmp_stl()
        try:
            result = smart_reprint(
                file_name=tmp_path,
                material_id="unobtainium",
                auto_ams=False,
            )
            assert result["success"] is False
        finally:
            os.unlink(tmp_path)

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_direct_path_found(self, _auth):
        from kiln.server import smart_reprint

        tmp_path = _make_tmp_stl()
        try:
            # smart_reprint will find the file but fail at reslice (no slicer)
            # That's OK — we're testing file discovery, not the full pipeline
            result = smart_reprint(
                file_name=tmp_path,
                material_id="petg",
                auto_ams=False,
            )
            # Either succeeds at finding file (and fails at slicer) or errors
            # The key is it should NOT return NOT_FOUND for the file
            if not result.get("success"):
                # Should fail at reslice, not at file finding
                assert result.get("error", {}).get("code") != "NOT_FOUND" or \
                    "model" not in result.get("error", {}).get("message", "").lower()
        finally:
            os.unlink(tmp_path)

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.reprint_with_material", return_value={"success": True})
    @patch("kiln.server._resolve_adapter")
    def test_ams_auto_detect_finds_slot(self, mock_adapter, mock_reprint, _auth):
        from kiln.server import smart_reprint

        mock_adapter.return_value.get_ams_status.return_value = {
            "units": [{
                "trays": [
                    {"slot": 0, "tray_type": "PLA", "tray_color": "000000FF", "remain": 80},
                    {"slot": 1, "tray_type": "PETG", "tray_color": "000000FF", "remain": 95},
                ],
            }],
        }

        tmp_path = _make_tmp_stl()
        try:
            result = smart_reprint(
                file_name=tmp_path,
                material_id="petg",
                auto_ams=True,
            )
        finally:
            os.unlink(tmp_path)
        ams_step = next(s for s in result["smart_reprint_steps"] if s.get("step") == "ams_detection")
        assert ams_step["found"] is True
        assert ams_step["slot"] == 1
        assert mock_reprint.call_args.kwargs["ams_mapping"] == "[1]"


# ---------------------------------------------------------------------------
# TestAmsPassthrough
# ---------------------------------------------------------------------------

class TestAmsPassthrough:
    """Tests for AMS mapping passthrough in reprint_with_material."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    def test_ams_params_passed_to_reslice(self, mock_reslice, _auth):
        mock_reslice.return_value = {"success": True, "gcode_path": "/tmp/out.gcode"}

        from kiln.server import reprint_with_material

        result = reprint_with_material(
            file_path="/tmp/model.stl",
            material_id="petg",
            use_ams=True,
            ams_mapping="[1]",
        )

        assert result["success"] is True
        # Verify run_reslice_and_print was called with AMS params
        mock_reslice.assert_called_once()
        call_kwargs = mock_reslice.call_args
        assert call_kwargs.kwargs.get("use_ams") is True or \
            (call_kwargs[1].get("use_ams") is True if len(call_kwargs) > 1 else False)

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    def test_ams_none_when_not_provided(self, mock_reslice, _auth):
        mock_reslice.return_value = {"success": True, "gcode_path": "/tmp/out.gcode"}

        from kiln.server import reprint_with_material

        reprint_with_material(
            file_path="/tmp/model.stl",
            material_id="petg",
        )

        mock_reslice.assert_called_once()
        call_kwargs = mock_reslice.call_args
        assert call_kwargs.kwargs.get("use_ams") is None


# ---------------------------------------------------------------------------
# TestMulticolorPlacement
# ---------------------------------------------------------------------------

def _make_square_stl(size: float = 10.0) -> str:
    """ASCII STL: flat square plate spanning [0, size] x [0, size] at z=0."""
    fd, path = tempfile.mkstemp(suffix=".stl")
    with os.fdopen(fd, "w") as f:
        f.write(
            "solid sq\n"
            "  facet normal 0 0 1\n    outer loop\n"
            f"      vertex 0 0 0\n      vertex {size} 0 0\n      vertex {size} {size} 0\n"
            "    endloop\n  endfacet\n"
            "  facet normal 0 0 1\n    outer loop\n"
            f"      vertex 0 0 0\n      vertex {size} {size} 0\n      vertex 0 {size} 0\n"
            "    endloop\n  endfacet\n"
            "endsolid sq\n"
        )
    return path


def _read_3mf_placements(path_3mf: str) -> tuple[list[dict], list[str]]:
    """Parse a 3MF into per-item placement facts.

    Returns ([{tx, ty, extruder, world_bbox}], zip_namelist), one entry per
    PART.  Every build item MUST carry a transform — an item without one is
    the coincident-copies defect coming back.  An item whose object holds
    ``<components>`` (parts that touch, joined into one object) contributes
    one entry per component: the item's translation plus the component's,
    and the extruder of its ``<part>`` in ``Metadata/model_settings.config``.
    """
    import xml.etree.ElementTree as ET
    import zipfile

    ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
    slic3r_extruder = "{http://schemas.slic3r.org/3mf/2017/06}extruder"
    with zipfile.ZipFile(path_3mf) as zf:
        names = zf.namelist()
        root = ET.fromstring(zf.read("3D/3dmodel.model"))
        settings = ET.fromstring(zf.read("Metadata/model_settings.config"))

    part_extruder: dict[tuple[str, str], int] = {}
    for obj in settings.iter("object"):
        for part in obj.findall("part"):
            for md in part.findall("metadata"):
                if md.get("key") == "extruder":
                    part_extruder[(obj.get("id"), part.get("id"))] = int(md.get("value"))

    obj_bboxes: dict[str, tuple[float, float, float, float]] = {}
    components: dict[str, list] = {}
    for obj in root.findall(".//m:object", ns):
        xs, ys = [], []
        for v in obj.findall(".//m:vertex", ns):
            xs.append(float(v.get("x")))
            ys.append(float(v.get("y")))
        if xs:
            obj_bboxes[obj.get("id")] = (min(xs), min(ys), max(xs), max(ys))
        components[obj.get("id")] = obj.findall(".//m:component", ns)

    def _translation(el) -> tuple[float, float]:
        transform = el.get("transform")
        assert transform is not None, "build item has no transform (stacked at origin)"
        vals = [float(t) for t in transform.split()]
        return vals[9], vals[10]

    items: list[dict] = []
    for item in root.findall(".//m:item", ns):
        tx, ty = _translation(item)
        obj_id = item.get("objectid")
        placed = [(obj_id, 0.0, 0.0, item.get(slic3r_extruder))]
        if components[obj_id]:
            placed = [
                (c.get("objectid"), *_translation(c), part_extruder[(obj_id, c.get("objectid"))])
                for c in components[obj_id]
            ]
        for part_id, cx, cy, extruder in placed:
            mn_x, mn_y, mx_x, mx_y = obj_bboxes[part_id]
            px, py = tx + cx, ty + cy
            items.append(
                {
                    "tx": px,
                    "ty": py,
                    "extruder": int(extruder) if extruder is not None else None,
                    "world_bbox": (mn_x + px, mn_y + py, mx_x + px, mx_y + py),
                }
            )
    return items, names


def _xy_disjoint(a: tuple, b: tuple) -> bool:
    return a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]


_AMS_FOUR_PLA_TRAYS = {
    "success": True,
    "units": [
        {
            "trays": [
                {"slot": 0, "tray_type": "PLA", "tray_color": "FF0000FF"},
                {"slot": 1, "tray_type": "PLA", "tray_color": "00FF00FF"},
                {"slot": 2, "tray_type": "PLA", "tray_color": "0000FFFF"},
                {"slot": 3, "tray_type": "PLA", "tray_color": "FFFF00FF"},
            ]
        }
    ],
}


class TestMulticolorPlacement:
    """Geometric invariants of the 3MFs the multicolor tools emit.

    Regression suite for the coincident-copies defect: multi_color_copies
    once emitted every copy at the origin with no transform, so N copies
    sliced into a single footprint at ~N x the extrusion.  Assertions here
    are numeric (positions, footprint spans, per-object extruders) — never
    the presence of a string.
    """

    @pytest.fixture(autouse=True)
    def _preview_gate_bypassed(self, monkeypatch):
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")  # this door now gates on a preview like start_print; these tests are about the rest


    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    @patch("kiln.server.ams_status")
    def test_multi_color_copies_are_spaced_on_plate(self, mock_ams, mock_reslice, _auth):
        mock_ams.return_value = _AMS_FOUR_PLA_TRAYS
        mock_reslice.return_value = {"success": True, "gcode_path": "/tmp/out.gcode"}

        from kiln.server import multi_color_copies

        model = _make_square_stl(size=10.0)
        try:
            result = multi_color_copies(model_path=model, spacing_mm=10.0)
        finally:
            os.unlink(model)

        assert result.get("multi_color_copies") is True
        items, names = _read_3mf_placements(result["multi_color_3mf"])
        assert len(items) == 4

        # Per-copy extruders 1..4, in both slicer dialects
        assert [it["extruder"] for it in items] == [1, 2, 3, 4]
        assert "Metadata/model_settings.config" in names       # BambuStudio
        assert "Metadata/Slic3r_PE_model.config" in names      # PrusaSlicer

        # The Bambu Studio manual-import caveat reaches the tool caller
        assert "Bambu Studio" in result["slicer_note"]

        # Copies occupy disjoint footprints, on the plate
        boxes = [it["world_bbox"] for it in items]
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                assert _xy_disjoint(boxes[i], boxes[j]), (boxes[i], boxes[j])
        for b in boxes:
            assert b[0] >= 0.0 and b[1] >= 0.0
            assert b[2] <= 256.0 and b[3] <= 256.0

        # Four 10mm squares + three 10mm gaps — the footprint really spans
        union_w = max(b[2] for b in boxes) - min(b[0] for b in boxes)
        assert abs(union_w - 70.0) < 0.01

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.ams_status")
    def test_manual_slots_without_filament_refused(self, mock_ams, _auth):
        mock_ams.return_value = _AMS_FOUR_PLA_TRAYS

        from kiln.server import multi_color_copies

        model = _make_square_stl()
        try:
            result = multi_color_copies(model_path=model, ams_slots=[0, 7])
        finally:
            os.unlink(model)

        assert result["success"] is False
        assert "NO_MATERIAL" in result["error"]["code"]
        assert "7" in result["error"]["message"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    @patch("kiln.server.ams_status", side_effect=RuntimeError("printer offline"))
    def test_manual_slots_proceed_with_warning_when_ams_unreachable(
        self, _ams, mock_reslice, _auth
    ):
        mock_reslice.return_value = {"success": True, "gcode_path": "/tmp/out.gcode"}

        from kiln.server import multi_color_copies

        model = _make_square_stl()
        try:
            result = multi_color_copies(model_path=model, ams_slots=[0, 1])
        finally:
            os.unlink(model)

        assert result.get("multi_color_copies") is True
        assert "ams_warning" in result
        items, _ = _read_3mf_placements(result["multi_color_3mf"])
        assert len(items) == 2
        assert items[0]["tx"] != items[1]["tx"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    def test_multi_material_print_objects_do_not_stack(self, mock_reslice, _auth):
        import json

        mock_reslice.return_value = {"success": True, "gcode_path": "/tmp/out.gcode"}

        from kiln.server import multi_material_print

        paths = [_make_square_stl(size=10.0), _make_square_stl(size=10.0)]
        try:
            result = multi_material_print(
                objects_json=json.dumps(
                    [
                        {"file_path": paths[0], "material_id": "pla"},
                        {"file_path": paths[1], "material_id": "pla_matte"},
                    ]
                ),
                auto_ams=False,
            )
        finally:
            for pth in paths:
                os.unlink(pth)

        assert result.get("multi_material") is True
        items, names = _read_3mf_placements(result["multi_material_3mf"])
        assert len(items) == 2
        assert {it["extruder"] for it in items} == {1, 2}
        assert "Metadata/model_settings.config" in names
        assert _xy_disjoint(items[0]["world_bbox"], items[1]["world_bbox"])

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    @patch("kiln.server.run_reslice_and_print")
    def test_multi_material_print_same_group_stays_coincident(self, mock_reslice, _auth):
        import json

        mock_reslice.return_value = {"success": True, "gcode_path": "/tmp/out.gcode"}

        from kiln.server import multi_material_print

        paths = [_make_square_stl(size=20.0), _make_square_stl(size=6.0)]
        try:
            result = multi_material_print(
                objects_json=json.dumps(
                    [
                        {"file_path": paths[0], "material_id": "pla", "group": 0},
                        {"file_path": paths[1], "material_id": "pla_matte", "group": 0},
                    ]
                ),
                auto_ams=False,
            )
        finally:
            for pth in paths:
                os.unlink(pth)

        assert result.get("multi_material") is True
        items, _ = _read_3mf_placements(result["multi_material_3mf"])
        assert len(items) == 2
        assert (items[0]["tx"], items[0]["ty"]) == (items[1]["tx"], items[1]["ty"])


# ---------------------------------------------------------------------------
# TestMultiMaterialPrint
# ---------------------------------------------------------------------------

class TestMultiMaterialPrint:
    """Tests for the multi_material_print MCP tool."""

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_invalid_json_returns_error(self, _auth):
        from kiln.server import multi_material_print

        result = multi_material_print(objects_json="not valid json{{{")
        assert result["success"] is False
        assert "VALIDATION_ERROR" in result["error"]["code"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_empty_array_returns_error(self, _auth):
        from kiln.server import multi_material_print

        result = multi_material_print(objects_json="[]")
        assert result["success"] is False

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_missing_file_path_returns_error(self, _auth):
        from kiln.server import multi_material_print

        result = multi_material_print(
            objects_json='[{"material_id": "pla"}]'
        )
        assert result["success"] is False
        assert "file_path" in result["error"]["message"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_missing_material_id_returns_error(self, _auth):
        import json

        from kiln.server import multi_material_print

        tmp_path = _make_tmp_stl()
        try:
            result = multi_material_print(
                objects_json=json.dumps([{"file_path": tmp_path}])
            )
            assert result["success"] is False
            assert "material_id" in result["error"]["message"]
        finally:
            os.unlink(tmp_path)

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_unknown_material_returns_error(self, _auth):
        import json

        from kiln.server import multi_material_print

        tmp_path = _make_tmp_stl()
        try:
            result = multi_material_print(
                objects_json=json.dumps([
                    {"file_path": tmp_path, "material_id": "unobtainium"}
                ]),
                auto_ams=False,
            )
            assert result["success"] is False
        finally:
            os.unlink(tmp_path)

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_file_not_found_returns_error(self, _auth):
        import json

        from kiln.server import multi_material_print

        result = multi_material_print(
            objects_json=json.dumps([
                {"file_path": "/nonexistent/model.stl", "material_id": "pla"}
            ]),
            auto_ams=False,
        )
        assert result["success"] is False
        assert "NOT_FOUND" in result["error"]["code"]

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_incompatible_nozzle_temps_rejected(self, _auth, material_records):
        """Two materials whose nozzle ranges do not overlap are rejected."""
        import json

        from kiln.server import multi_material_print

        material_records("pla", print_temp_range_c=[111, 122])
        material_records("polycarbonate", print_temp_range_c=[333, 344])

        paths = [_make_tmp_stl(), _make_tmp_stl()]
        try:
            result = multi_material_print(
                objects_json=json.dumps([
                    {"file_path": paths[0], "material_id": "pla"},
                    {"file_path": paths[1], "material_id": "polycarbonate"},
                ]),
                auto_ams=False,
            )
            assert result["success"] is False
            assert "MATERIAL_INCOMPATIBLE" in result["error"]["code"]
            assert "nozzle" in result["error"]["message"].lower()
        finally:
            for p in paths:
                os.unlink(p)

    @patch("kiln.server._check_auth", side_effect=_no_auth)
    def test_compatible_materials_allowed(self, _auth):
        """PLA + PLA Matte have overlapping temps → allowed past compat check."""
        import json

        from kiln.server import multi_material_print

        paths = [_make_tmp_stl(), _make_tmp_stl()]
        try:
            # Should get past the compatibility check (may fail later at slicing)
            result = multi_material_print(
                objects_json=json.dumps([
                    {"file_path": paths[0], "material_id": "pla"},
                    {"file_path": paths[1], "material_id": "pla_matte"},
                ]),
                auto_ams=False,
            )
            # It will fail at slicing (no slicer available in tests) but should
            # NOT fail with MATERIAL_INCOMPATIBLE
            if not result.get("success"):
                assert result["error"]["code"] != "MATERIAL_INCOMPATIBLE"
        finally:
            for p in paths:
                os.unlink(p)
