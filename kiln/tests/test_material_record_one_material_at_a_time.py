"""A material's record reaches a reply one material at a time, shown as it always was.

* A grade answers with its plastic's figures, placed by each list's own name
  resolver: the usual temperatures of ``petg_cf`` and ``pla_esd`` are their
  plastic's, and the filament doors read a window only for a name their list
  carries.
* A block a reply shows (a lookup, a comparison, a pick) carries only the
  record's shown thermal fields: the figures the doors read for themselves
  never show, and neither does a field nobody named.
* A door that lists many materials asks for no material's record: it shows a
  figure only from a record already in hand.
* A name the catalog does not place has no record and is never asked about.

Every figure here is made up.
"""

from __future__ import annotations

import pytest

from kiln import _pro_material_properties_bridge as bridge
from kiln.printers.base import (
    FilamentOpResult,
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
)

#: Every thermal figure the doors read for themselves.
_READ_ONLY = frozenset(bridge.FIGURE_FIELDS.values())
#: A field the record might carry that nobody named.
_UNNAMED = "made_up_ninth_c"


@pytest.fixture
def asks(monkeypatch):
    """Every ask for a material's record, counted; the record answers made up."""
    asked: list[str] = []
    served = bridge._served

    def counted(key, *, asked_by_user=True):
        asked.append(key)
        return served(key, asked_by_user=asked_by_user)

    monkeypatch.setattr(bridge, "_served", counted)
    bridge._answers.clear()
    yield asked
    bridge._answers.clear()


# ---------------------------------------------------------------------------
# A grade reads its plastic's figures
# ---------------------------------------------------------------------------


class TestAGradeReadsItsPlastic:
    @pytest.mark.parametrize(("grade", "plastic"), [("petg_cf", "petg"), ("pla_esd", "pla")])
    def test_a_grades_usual_temperatures_are_its_plastics(self, material_records, grade, plastic):
        from kiln.design_intelligence import resolve_filament

        material_records(plastic, typical_nozzle_c=171.0, typical_bed_c=31.0)
        material_records(grade, typical_nozzle_c=999.0, typical_bed_c=999.0)
        resolved = resolve_filament(grade)
        assert resolved.nozzle_temp_optimal_c == 171 and resolved.nozzle_temp_range_c == [151, 191]
        assert resolved.bed_temp_optimal_c == 31 and resolved.bed_temp_range_c == [21, 41]

    def test_the_preflight_reads_the_plastic_a_grade_belongs_to(self):
        from kiln.gcode import filament_change_material

        assert filament_change_material("PETG-CF") == "PETG"
        assert filament_change_material("pla_esd") == "PLA"

    def test_the_filament_doors_read_a_window_only_for_a_listed_name(self, material_records):
        material_records("pla", filament_change_nozzle_range_c=[181.0, 221.0])
        stub = _Stub()
        stub.purge_filament(material="PLA")
        assert stub.plans[0].material_window[:2] == (181.0, 221.0)
        stub = _Stub()
        stub.purge_filament(material="pla_esd", temperature=235)
        assert stub.plans[0].material_window is None

    def test_a_name_the_catalog_does_not_place_is_never_asked(self, asks):
        temps = bridge.listed_temperatures("HIPS", "typical_nozzle", "typical_bed")
        assert temps.known is False and not temps.in_hand and not temps.missing
        assert asks == []

    def test_a_row_with_no_record_gives_no_temperature_and_says_so(self, asks):
        from kiln.design_intelligence import resolve_filament

        resolved = resolve_filament("hips")
        assert resolved.nozzle_temp_range_c is None and resolved.bed_temp_optimal_c is None
        assert any("no usual printing temperatures for hips" in w for w in resolved.warnings)
        assert asks == []

    def test_a_covered_chamber_with_no_record_is_said_not_checked(self, asks):
        from kiln.ambient_safety import check_ambient_safety

        result = check_ambient_safety(chamber_temp_c=99.0, material="HIPS")
        assert result.safe is None
        (said,) = [w for w in result.warnings if w.category == "material_not_checked"]
        assert said.message == "Kiln has no chamber range for HIPS, so it did not check the chamber for HIPS."
        assert asks == []


class _Stub(PrinterAdapter):
    name = "stub"
    capabilities = PrinterCapabilities(can_handle_filament=True)

    def __init__(self):
        self.plans = []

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


# ---------------------------------------------------------------------------
# A shown block carries only the shown fields
# ---------------------------------------------------------------------------


def _shown_thermal_keys(block: dict) -> set[str]:
    return set((block or {}).get("thermal") or {})


class TestAShownBlock:
    def test_the_merge_shows_only_the_named_thermal_fields(self):
        record = {
            "thermal": {
                **{name: 111 for name in bridge.SHOWN_THERMAL_FIELDS},
                **{name: 222 for name in _READ_ONLY},
                _UNNAMED: 333,
            },
            "chemical": {"made_up_word": "kept"},
        }
        block = bridge.merged({"thermal": {"warping_tendency": "low"}}, record)
        assert set(block["thermal"]) == set(bridge.SHOWN_THERMAL_FIELDS) | {"warping_tendency"}
        assert block["chemical"] == {"made_up_word": "kept"}

    def test_no_shown_field_is_one_the_doors_read_for_themselves(self):
        assert not bridge.SHOWN_THERMAL_FIELDS & _READ_ONLY

    def test_every_door_shows_no_read_only_figure_and_no_unnamed_field(self, material_records):
        from kiln._pro_material_pick_bridge import _rebuild_floor
        from kiln.plugins.design_tools import plugin
        from kiln.server import compare_material_properties, get_material_properties

        for material_id in ("pla", "petg", "abs"):
            material_records(material_id, **{_UNNAMED: 333})
        tools: dict = {}

        class _Mcp:
            def tool(self, **_kw):
                def keep(fn):
                    tools[fn.__name__] = fn
                    return fn

                return keep

        plugin.register(_Mcp())
        pick = {"material_id": "petg", "score": 1.0, "reasons": [], "warnings": [], "alternatives": [],
                "recommended_brands": [], "fallback": False}
        shown = {
            "lookup": _shown_thermal_keys(get_material_properties("pla")["material"]),
            "design profile": _shown_thermal_keys(tools["get_material_design_profile"]("abs")),
            "comparison": set(compare_material_properties("pla", "petg")["thermal"]),
            "pick": set(_rebuild_floor(pick).material.thermal),
        }
        for door, keys in shown.items():
            assert not keys & (_READ_ONLY | {_UNNAMED}), (door, sorted(keys & (_READ_ONLY | {_UNNAMED})))
        assert bridge.NOZZLE_FIELD in shown["lookup"] and bridge.NOZZLE_FIELD in shown["pick"]


# ---------------------------------------------------------------------------
# A list asks for no record
# ---------------------------------------------------------------------------


class TestAListAsksForNoRecord:
    def test_the_list_doors_make_no_ask(self, asks):
        from kiln.material_basics import basic_list, hotend_narrowing_made, plastics_printer_can_melt
        from kiln.printer_intelligence import get_printer_intel, intel_to_dict
        from kiln.server import get_material_recommendation, list_materials

        listed = list_materials()
        assert listed["success"] is True
        assert all(row["tool_temp_default"] is None for row in listed["materials"])
        assert "one material at a time" in listed["temperatures_note"]
        assert plastics_printer_can_melt(240) == plastics_printer_can_melt(None)
        assert hotend_narrowing_made(240) is False
        assert basic_list("a cable clip", 240).plastics
        generic = intel_to_dict(get_printer_intel("not_a_printer_model"))
        assert generic["materials"] == {} and "one plastic at a time" in generic["materials_note"]
        refused = get_material_recommendation("not_a_printer_model", "ABS")
        assert refused["error"]["message"].endswith("Available: PLA, PETG, TPU")
        assert asks == []

    def test_a_record_already_in_hand_is_shown_and_nothing_more_is_asked(self, asks, material_records):
        from kiln.gcode import FILAMENT_CHANGE_MATERIALS
        from kiln.material_basics import hotend_narrowing_made, plastics_printer_can_melt
        from kiln.server import list_materials

        material_records("petg", typical_nozzle_c=171.0, typical_bed_c=31.0)
        material_records("polycarbonate", filament_change_nozzle_range_c=[244.0, 288.0])
        for name in FILAMENT_CHANGE_MATERIALS:  # each looked up once, one material at a time
            bridge.listed_temperatures(name, "filament_change_nozzle")
        looked_up = list(asks)
        rows = {row["name"]: row for row in list_materials()["materials"]}
        assert (rows["PETG"]["tool_temp_default"], rows["PETG"]["bed_temp_default"]) == (171.0, 31.0)
        assert rows["PEEK"]["tool_temp_default"] is None
        assert hotend_narrowing_made(230) is True
        assert "PC" not in plastics_printer_can_melt(230) and "PLA" in plastics_printer_can_melt(230)
        assert asks == looked_up

    def test_one_material_is_asked_for_alone(self, asks):
        from kiln.server import get_material_recommendation

        answer = get_material_recommendation("not_a_printer_model", "PLA")
        assert answer["success"] is True and asks == ["pla"]
