"""Each door says it when a material's printing temperatures are not in hand.

With the figures in hand each door answers as it always has.  With them not
in hand (here: no kiln-pro, nothing kept, and Kiln signed out), no door
passes, defaults or heats on a guess:

* the melt check (start, slice, route) says it was not made, and refuses nothing;
* a slice with no figures sets none of its own and says so;
* the plate check of several materials says it judged nothing;
* the command-line pre-flight marks the check not made, never passed;
* the chamber check says the material's check was not made, never safe;
* the comparison says "not in hand", the design check says the hotend was not checked;
* a filament load with no temperature given heats nothing; a given one is said to be checked
  only against the printer's own limits;
* lists and filament answers give no temperature for the material.
"""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock, patch

import pytest

from kiln import _pro_material_properties_bridge as bridge
from kiln.printers.base import (
    FilamentOpResult,
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
)
from kiln.served_answer import Miss

_SIGNED_OUT = "because Kiln is signed out"


@pytest.fixture
def absent(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    monkeypatch.setattr(bridge, "KEEP_DIR", tmp_path / "material_properties")
    monkeypatch.setattr(
        bridge, "_served", lambda key, *, asked_by_user: (None, Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED")),
    )
    bridge._answers.clear()
    yield
    bridge._answers.clear()


@pytest.fixture
def no_printer_row(monkeypatch):
    """The printer's own settings for the material are not in hand either."""
    monkeypatch.setattr("kiln.slicer_material._printer_settings", lambda printer_id, catalog_id: None)


# ---------------------------------------------------------------------------
# The melt check: start, slice, route
# ---------------------------------------------------------------------------


class _Adapter(PrinterAdapter):
    printer_id = "kilntest_ptfe"

    def _start_print_impl(self, file_name, **kwargs):
        return PrintResult(success=True, message="IMPL")


_Adapter.__abstractmethods__ = frozenset()


@pytest.fixture
def small(tmp_path):
    trimesh = pytest.importorskip("trimesh")
    mesh = trimesh.creation.box(extents=[20, 20, 20])
    mesh.apply_translation([10, 10, 10])
    path = tmp_path / "small.stl"
    mesh.export(path)
    return str(path)


class TestTheMeltCheck:
    def test_in_hand_the_check_refuses_and_says_nothing_more(self, material_records):
        from kiln.printers import print_gate as pg

        material_records("polycarbonate", print_temp_range_c=[999, 1000])

        assert pg._temp_verdict("kilntest_ptfe", "polycarbonate")[0] is True
        assert pg.material_temp_unchecked("kilntest_ptfe", "polycarbonate") == ""

    def test_not_in_hand_it_refuses_nothing_and_says_so(self, absent):
        from kiln.printers import print_gate as pg

        assert pg._temp_verdict("kilntest_ptfe", "polycarbonate")[0] is False
        said = pg.material_temp_unchecked("kilntest_ptfe", "polycarbonate")
        assert "did not check it" in said and _SIGNED_OUT in said and "Polycarbonate" in said

    def test_an_unknown_material_is_not_a_miss(self, absent):
        from kiln.printers import print_gate as pg

        assert pg.material_temp_unchecked("kilntest_ptfe", "unobtainium") == ""

    def test_a_start_says_the_check_was_not_made(self, absent, small):
        result = _Adapter().start_print(small, material="petg")
        assert result.success is True
        assert "did not check it" in result.message and "PETG" in result.message

    def test_a_start_in_hand_carries_no_such_sentence(self, small):
        result = _Adapter().start_print(small, material="petg")
        assert result.success is True and "did not check it" not in result.message

    def test_a_route_says_the_check_was_not_made(self, absent):
        from kiln.routing_candidates import hotend_unchecked

        said = hotend_unchecked([{"printer_id": "a", "printer_model": "kilntest_ptfe"}], "petg")
        assert "did not check it" in said and "route it again" in said

    def test_a_route_in_hand_says_nothing(self):
        from kiln.routing_candidates import hotend_unchecked

        assert hotend_unchecked([{"printer_id": "a", "printer_model": "kilntest_ptfe"}], "petg") == ""


# ---------------------------------------------------------------------------
# The slice's settings
# ---------------------------------------------------------------------------


class TestTheSliceSettings:
    def test_in_hand_the_material_sets_its_temperatures(self, no_printer_row):
        from kiln.slicer_material import material_needs

        needs = material_needs("petg", printer_id="kilntest_ptfe")
        assert needs.missing == () and "temperature" in needs.values()

    def test_not_in_hand_no_temperature_is_set_and_the_note_says_why(self, absent, no_printer_row):
        from kiln.slicer_material import apply_material_needs, material_needs

        needs = material_needs("petg", printer_id="kilntest_ptfe")
        assert needs.missing == ("nozzle", "bed") and "temperature" not in needs.values()
        report = apply_material_needs({"temperature": "999", "bed_temperature": "888"}, needs)
        assert "set no temperature for it" in report.note and _SIGNED_OUT in report.note
        assert report.said and "For the same reason" in report.said

    def test_the_overrides_tool_hands_out_no_temperature(self, absent, no_printer_row):
        from kiln.server import build_material_overrides

        result = build_material_overrides("petg", "kilntest_ptfe")
        assert result["success"] is True
        assert not {"temperature", "first_layer_temperature", "bed_temperature"} & set(result["overrides"])

    def test_the_start_macro_is_handed_no_temperature(self, absent, no_printer_row):
        from kiln.slicer_material import preview_material_values

        assert preview_material_values("bambu_a1", "petg") == {}

    def test_a_printer_row_in_hand_is_still_kiln_s_figure(self, absent):
        from kiln.slicer_material import SOURCE_PRINTER, material_needs

        needs = material_needs("petg", printer_id="kilntest_ptfe")
        nozzle = next(n for n in needs.needs if n.concept == "nozzle")
        assert nozzle.source == SOURCE_PRINTER and "nozzle" not in needs.missing


# ---------------------------------------------------------------------------
# The command-line pre-flight
# ---------------------------------------------------------------------------


def _preflight(material: str, tool_target: float, bed_target: float) -> dict:
    from click.testing import CliRunner

    from kiln.cli.main import cli

    adapter = MagicMock()
    adapter.name = "mock"
    adapter.capabilities = PrinterCapabilities()
    adapter.get_state.return_value = PrinterState(
        connected=True, state=PrinterStatus.IDLE, tool_temp_actual=22.0,
        tool_temp_target=tool_target, bed_temp_actual=22.0, bed_temp_target=bed_target,
    )
    with patch("kiln.cli.main._get_adapter_from_ctx", return_value=adapter):
        result = CliRunner().invoke(cli, ["preflight", "--material", material, "--json"], catch_exceptions=False)
    return json.loads(result.output)["data"]


class TestTheCommandLinePreflight:
    def test_not_in_hand_the_check_is_not_made_and_does_not_stop(self, absent):
        data = _preflight("PLA", 999.0, 888.0)
        (match,) = [c for c in data["checks"] if c["name"] == "material_match"]
        assert match["passed"] is None
        assert "did not check them" in match["message"] and _SIGNED_OUT in match["message"]
        assert data["ready"] is True

    def test_in_hand_a_target_outside_the_range_still_fails(self):
        data = _preflight("PLA", 999.0, 888.0)
        (match,) = [c for c in data["checks"] if c["name"] == "material_match"]
        assert match["passed"] is False and data["ready"] is False


# ---------------------------------------------------------------------------
# The chamber check
# ---------------------------------------------------------------------------


class TestTheChamberCheck:
    def test_in_hand_a_hot_chamber_is_warned_about(self):
        from kiln.ambient_safety import check_ambient_safety

        result = check_ambient_safety(chamber_temp_c=99.0, material="PLA")
        assert result.safe is False and any(w.category == "too_hot" for w in result.warnings)

    def test_not_in_hand_the_check_is_not_made_and_never_safe(self, absent):
        from kiln.ambient_safety import check_ambient_safety

        result = check_ambient_safety(chamber_temp_c=99.0, material="PLA")
        assert result.safe is None
        (said,) = [w for w in result.warnings if w.category == "material_not_checked"]
        assert _SIGNED_OUT in said.message and not any(w.category == "too_hot" for w in result.warnings)

    def test_a_runaway_is_still_said_when_the_material_is_not_checked(self, absent):
        from kiln.ambient_safety import check_ambient_safety

        result = check_ambient_safety(chamber_temp_c=99.0, material="PLA", max_chamber_temp_c=60.0)
        assert result.safe is False and any(w.category == "thermal_runaway" for w in result.warnings)


# ---------------------------------------------------------------------------
# Comparison, design check, filament answer, lists, pairs
# ---------------------------------------------------------------------------


class TestTheAnswers:
    def test_the_comparison_says_not_in_hand(self, absent):
        from kiln.server import compare_material_properties

        result = compare_material_properties("pla", "petg")
        assert result["success"] is True
        assert result["thermal"]["print_temp_range_c"] == {"pla": None, "petg": None}
        assert any("not in hand vs" in line for line in result["summary"])
        assert not any("0-0C" in line for line in result["summary"])

    def test_the_design_check_says_the_hotend_was_not_checked(self, absent):
        from kiln.design_intelligence import get_design_constraints

        brief = get_design_constraints("a bracket", material="petg", printer_model="kilntest_ptfe")
        assert any("did not check its hotend" in w for w in brief.recommended_material.warnings)

    def test_the_filament_answer_gives_no_temperature(self, absent):
        from kiln.design_intelligence import resolve_filament

        resolved = resolve_filament("petg")
        assert resolved.nozzle_temp_range_c is None and resolved.bed_temp_optimal_c is None
        assert any(_SIGNED_OUT in w for w in resolved.warnings)

    def test_the_filament_answer_in_hand_gives_its_figures(self):
        from kiln.design_intelligence import resolve_filament

        assert resolve_filament("petg").nozzle_temp_range_c

    def test_the_material_list_gives_no_temperature(self, absent):
        from kiln.server import list_materials

        result = list_materials()
        petg = next(row for row in result["materials"] if row["name"] == "PETG")
        assert petg["tool_temp_default"] is None and "one material at a time" in result["temperatures_note"]

    def test_the_melt_list_is_not_narrowed_and_says_common_plastics(self, absent):
        from kiln.material_basics import basic_pick_line, hotend_narrowing_made, plastics_printer_can_melt

        assert hotend_narrowing_made(100.0) is False
        assert len(plastics_printer_can_melt(100.0)) == len(plastics_printer_can_melt(None))
        assert "lists common plastics instead" in basic_pick_line(None, feature="material pick", hotend_known=False)

    def test_the_pair_check_says_why_it_judged_nothing(self, absent):
        from kiln.material_safety import basic_pair_finding

        sentence, judged, _a, _b = basic_pair_finding("pla", "petg")
        assert judged is False and "Kiln is signed out" in sentence


# ---------------------------------------------------------------------------
# Filament load, unload, purge, wipe
# ---------------------------------------------------------------------------


class _Stub(PrinterAdapter):
    def __init__(self):
        self.plans = []
        self.temps = []

    name = "stub"
    capabilities = PrinterCapabilities(can_handle_filament=True)

    def get_state(self):
        return PrinterState(connected=True, state=PrinterStatus.IDLE, tool_temp_actual=25.0)

    def get_job(self):
        return JobProgress()

    def list_files(self):
        return []

    def upload_file(self, file_path):
        return UploadResult(success=True, file_name="", message="")

    def _start_print_impl(self, file_name, **kwargs):
        return PrintResult(success=True, message="")

    def cancel_print(self):
        return PrintResult(success=True, message="")

    def pause_print(self):
        return PrintResult(success=True, message="")

    def _resume_print_impl(self):
        return PrintResult(success=True, message="")

    def emergency_stop(self):
        return PrintResult(success=True, message="")

    def set_tool_temp(self, target):
        self.temps.append(target)
        return True

    def set_bed_temp(self, target):
        return True

    def send_gcode(self, commands):
        return True

    def delete_file(self, file_path):
        return True

    def _record(self, plan):
        self.plans.append(plan)
        return FilamentOpResult(success=True, action=plan.action, message="recorded")

    _load_filament_impl = _record
    _unload_filament_impl = _record
    _purge_filament_impl = _record


@pytest.fixture(autouse=True)
def _no_engagement(monkeypatch):
    from kiln.printers import engagement

    monkeypatch.setattr(engagement, "check_command", lambda adapter, action: None)
    monkeypatch.setattr(engagement, "observe", lambda adapter, action, result: None)


class TestTheFilamentDoors:
    def test_in_hand_a_material_alone_heats_to_its_window(self):
        stub = _Stub()
        stub.purge_filament(material="PLA")
        assert stub.plans[0].material_window is not None

    @pytest.mark.parametrize("door", ["load_filament", "unload_filament", "purge_filament"])
    def test_not_in_hand_no_temperature_given_heats_nothing(self, absent, door):
        stub = _Stub()
        with pytest.raises(PrinterError, match="won't heat the nozzle to a guess") as caught:
            getattr(stub, door)(material="PLA")
        assert _SIGNED_OUT in str(caught.value)
        assert stub.plans == [] and stub.temps == []

    def test_giving_a_temperature_is_offered_only_where_it_can_be_checked(self, absent, monkeypatch):
        monkeypatch.setattr(_Stub, "_maker_filament_window", lambda self, material, material_id: None)
        with pytest.raises(PrinterError) as uncheckable:
            _Stub().purge_filament(material="PLA")
        assert "`temperature`" not in str(uncheckable.value)
        monkeypatch.setattr(
            _Stub, "_maker_filament_window", lambda self, material, material_id: (111.0, 122.0, "a slicer's own preset")
        )
        with pytest.raises(PrinterError) as checkable:
            _Stub().purge_filament(material="PLA")
        assert "`temperature`" in str(checkable.value)

    def test_not_in_hand_a_given_temperature_with_no_range_to_check_it_heats_nothing(self, absent, monkeypatch):
        monkeypatch.setattr(_Stub, "_maker_filament_window", lambda self, material, material_id: None)
        stub = _Stub()
        with pytest.raises(PrinterError, match="could not check") as caught:
            stub.purge_filament(material="PLA", temperature=215)
        assert _SIGNED_OUT in str(caught.value)
        assert stub.plans == [] and stub.temps == []

    def test_not_in_hand_a_given_temperature_meets_the_slicers_own_window(self, absent, monkeypatch):
        monkeypatch.setattr(
            _Stub, "_maker_filament_window", lambda self, material, material_id: (111.0, 122.0, "a slicer's own preset"),
        )
        stub = _Stub()
        with pytest.raises(PrinterError, match="outside the 111–122°C window a slicer's own preset reports"):
            stub.purge_filament(material="PLA", temperature=215)
        assert stub.plans == []

    def test_with_no_material_named_the_ceiling_and_the_cold_floor_still_hold(self, absent):
        stub = _Stub()
        with pytest.raises(PrinterError, match="cold-extrusion floor"):
            stub.purge_filament(temperature=100)
        with pytest.raises(PrinterError, match="safety limit"):
            stub.purge_filament(temperature=999)


# ---------------------------------------------------------------------------
# A plate of several materials
# ---------------------------------------------------------------------------


class TestThePlateOfSeveralMaterials:
    @staticmethod
    def _plate(tmp_path, materials):
        trimesh = pytest.importorskip("trimesh")
        from kiln.server import multi_material_print

        objects = []
        for i, material in enumerate(materials):
            mesh = trimesh.creation.box(extents=[10, 10, 10])
            mesh.apply_translation([5, 5, 5])
            path = tmp_path / f"part{i}.stl"
            mesh.export(path)
            objects.append({"file_path": str(path), "material_id": material})
        with patch("kiln.server._check_auth", return_value=None):
            return multi_material_print(objects_json=json.dumps(objects), auto_ams=False)

    def test_in_hand_figures_that_do_not_overlap_are_refused(self, tmp_path, material_records):
        material_records("pla", print_temp_range_c=[111, 122], bed_temp_range_c=[33, 44])
        material_records("polycarbonate", print_temp_range_c=[333, 344], bed_temp_range_c=[33, 44])
        result = self._plate(tmp_path, ["pla", "polycarbonate"])
        assert result["success"] is False and result["error"]["code"] == "MATERIAL_INCOMPATIBLE"

    def test_not_in_hand_nothing_is_judged_and_nothing_runs_at_another_materials_temperatures(
        self, absent, no_printer_row, tmp_path,
    ):
        result = self._plate(tmp_path, ["pla", "polycarbonate"])
        assert result["success"] is False
        assert result["error"]["code"] == "MATERIAL_TEMPERATURES_NOT_IN_HAND"
        message = result["error"]["message"]
        assert "another material's temperatures" in message and _SIGNED_OUT in message
        assert "`extra_overrides`" in message


# ---------------------------------------------------------------------------
# The picked material, every plan below Kiln Pro
# ---------------------------------------------------------------------------

_PICK = {
    "material_id": "petg", "score": 62.0, "reasons": ["made-up reason"], "warnings": ["made-up warning"],
    "alternatives": [{"material_id": "asa", "display_name": "ASA", "score": 50.0, "reasons": [], "warnings": ["w"]}],
    "recommended_brands": [], "fallback": False,
}
_SIX = (("thermal", "glass_transition_c"), ("thermal", "max_service_temp_c"), ("chemical", "uv_resistance"),
        ("chemical", "moisture_absorption"), ("chemical", "outgassing"), ("chemical", "biodegradable"))
_FULLER = {
    "thermal": {"glass_transition_c": 111, "max_service_temp_c": 99},
    "chemical": {"uv_resistance": "made-up", "moisture_absorption": "made-up", "outgassing": "made-up",
                 "biodegradable": "made-up"},
    "bonding": {},
}


@pytest.fixture
def fuller_record(monkeypatch):
    """The servers answer the picked material's fuller record; every ask is recorded."""
    asked: list[str] = []

    def served(key, *, asked_by_user):
        asked.append(key)
        return {block: dict(values) for block, values in _FULLER.items()}, None

    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    monkeypatch.setattr(bridge, "_served", served)
    monkeypatch.setattr(bridge, "_keep_on_disk", lambda key, record: None)
    bridge._answers.clear()
    yield asked
    bridge._answers.clear()


class TestThePickedMaterialsFullerRecord:
    @staticmethod
    def _rebuilt():
        from kiln._pro_material_pick_bridge import _rebuild_floor

        return _rebuild_floor(json.loads(json.dumps(_PICK)))

    def test_in_hand_the_six_fields_are_back_and_one_material_was_asked(self, fuller_record):
        rec = self._rebuilt()
        material = rec.material
        assert all(getattr(material, block).get(name) == _FULLER[block][name] for block, name in _SIX)
        assert rec.record_in_hand is True and "record_note" not in rec.to_dict()
        assert fuller_record == ["petg"]

    def test_not_in_hand_the_note_says_so_and_nothing_reads_as_whole(self, absent):
        rec = self._rebuilt()
        out = rec.to_dict()
        assert out["record_in_hand"] is False and "not the whole record" in out["record_note"]
        assert _SIGNED_OUT in out["record_note"]
        assert not any(name in getattr(rec.material, block) for block, name in _SIX)

    @pytest.mark.parametrize("posture", ["fuller_record", "absent"])
    def test_reasons_warnings_and_score_are_the_picks_own(self, request, posture):
        request.getfixturevalue(posture)
        rec = self._rebuilt()
        assert (rec.score, rec.reasons, rec.warnings, rec.alternatives) == (
            _PICK["score"], _PICK["reasons"], _PICK["warnings"], _PICK["alternatives"],
        )


# ---------------------------------------------------------------------------
# The pre-print check's material line
# ---------------------------------------------------------------------------


class TestThePrePrintMaterialLine:
    @staticmethod
    def _checks(model: str, material: str) -> list[dict]:
        from kiln import server

        state = MagicMock()
        state.connected = True
        state.state = PrinterStatus.IDLE
        state.tool_temp_actual = state.bed_temp_actual = 25.0
        state.tool_temp_target = state.bed_temp_target = 0.0
        with (
            patch.object(server, "_get_adapter") as adapter,
            patch.object(server, "_get_temp_limits", return_value=(300.0, 120.0)),
            patch.object(server, "get_db"),
            patch.object(server, "_registry") as registry,
            patch.object(server, "_PRINTER_MODEL", model),
        ):
            adapter.return_value.get_state.return_value = state
            registry.count = 0
            result = server.preflight_check(expected_material=material)
        return [c for c in result["checks"] if c["name"] == "material_compatible"]

    def test_a_printer_with_its_own_settings_for_the_material_is_said_to_validate_it(self):
        from kiln.printer_intelligence import get_material_settings

        settings = get_material_settings("kilntest_ptfe", "PETG")
        assert settings is not None, "the premise: the synthetic printer lists PETG"
        (line,) = self._checks("kilntest_ptfe", "PETG")
        assert line["passed"] is True
        assert line["message"] == (
            f"PETG is validated for 'kilntest_ptfe' (hotend {settings.hotend}C, bed {settings.bed}C)"
        )

    def test_a_printer_kiln_has_no_record_of_is_not_said_to_be_damaged(self):
        (line,) = self._checks("not_a_printer_model", "ABS")
        assert "could not check ABS" in line["message"] and "no record of this printer model" in line["message"]
        assert "may damage" not in line["message"]

    def test_the_generic_settings_are_never_called_this_printers_own(self):
        (line,) = self._checks("not_a_printer_model", "PLA")
        assert line["passed"] is True and "only against Kiln's generic settings" in line["message"]
        assert "validated for" not in line["message"] and "hotend" not in line["message"]
