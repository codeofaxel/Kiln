"""A material's temperatures are read through one reader, from its record.

``kiln._pro_material_properties_bridge`` answers a material's temperatures
(:func:`material_temperatures`, :func:`listed_temperatures`) from the
material's record, or says why they are not in hand:

* no other code in the package reads a temperature field of the record;
* the figures come from the record alone, never from the public catalog;
* each door's answer follows the reader: made-up figures in, made-up figures out;
* a record that lacks a figure a list needs is a miss, never a pass;
* a record Kiln's servers gave is kept on this computer, read for a week and
  only while this computer is signed in, and a refusal drops it.

Every figure here is made up.
"""

from __future__ import annotations

import ast
import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from kiln import _pro_material_properties_bridge as bridge
from kiln.served_answer import Miss

_PACKAGE = Path(__file__).resolve().parents[1] / "src" / "kiln"
#: Every temperature field of the record, as the reader names them.
_FIELDS = frozenset({bridge.NOZZLE_FIELD, bridge.BED_FIELD, *bridge.FIGURE_FIELDS.values()})
#: Code allowed to read one of those fields by name, and why.
_ALLOWED: dict[tuple[str, str], str] = {
    ("design_intelligence.py", "_build_brand_profile"): "a brand's own record, whose bed field has the same name",
}


def _field_reads(path: Path) -> list[tuple[str, int]]:
    """``(function, line)`` of every read of a range field in *path*."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    owners: dict[int, str] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for node in ast.walk(fn):
                owners.setdefault(id(node), fn.name)
    found: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        key = None
        if (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get"
            and node.args and isinstance(node.args[0], ast.Constant)
        ):
            key = node.args[0].value
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and isinstance(node.slice, ast.Constant):
            key = node.slice.value
        if key in _FIELDS:
            found.append((owners.get(id(node), "<module>"), node.lineno))
    return found


class TestOneReader:
    def test_nothing_else_reads_the_range_fields(self):
        stray = []
        for path in sorted(_PACKAGE.rglob("*.py")):
            rel = path.relative_to(_PACKAGE).as_posix()
            for function, line in _field_reads(path):
                if (rel, function) not in _ALLOWED:
                    stray.append(f"{rel}:{line} in {function}")
        assert not stray, "read the reader (material_temperatures), not the field:\n" + "\n".join(stray)

    def test_every_allowed_reader_still_exists(self):
        for (rel, function), why in _ALLOWED.items():
            names = [f for f, _ in _field_reads(_PACKAGE / rel)]
            assert function in names, f"stale allowance ({why}): {rel}::{function}"

    def test_no_other_module_reads_the_field_names_through_the_readers_constants(self):
        constants = {"NOZZLE_FIELD", "BED_FIELD", "FIGURE_FIELDS"}
        stray = []
        for path in sorted(_PACKAGE.rglob("*.py")):
            rel = path.relative_to(_PACKAGE).as_posix()
            if rel == "_pro_material_properties_bridge.py":
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.ImportFrom) and node.module == "kiln._pro_material_properties_bridge":
                    stray += [f"{rel}:{node.lineno}" for alias in node.names if alias.name in constants]
                elif isinstance(node, ast.Attribute) and node.attr in constants:
                    stray.append(f"{rel}:{node.lineno}")
        assert not stray, "read the reader's answer, not its field names:\n" + "\n".join(stray)


class TestTheDoorsFollowTheReader:
    def test_the_reader_answers_the_record(self, material_records):
        material_records("petg", print_temp_range_c=[101, 202], bed_temp_range_c=[31, 42])
        temps = bridge.material_temperatures("PETG")
        assert (temps.material_id, temps.nozzle_range, temps.bed_range) == ("petg", (101, 202), (31, 42))
        assert temps.in_hand and not temps.missing

    def test_an_unknown_material_is_neither_in_hand_nor_missing(self):
        temps = bridge.material_temperatures("unobtainium")
        assert temps.known is False and temps.miss is None and not temps.missing

    def test_the_slice_sets_the_middle_of_the_figures(self, material_records):
        from kiln.slicer_material import material_needs

        material_records("petg", print_temp_range_c=[111, 222], bed_temp_range_c=[33, 44])
        values = material_needs("petg").values()
        assert values["temperature"] == "166" and values["bed_temperature"] == "38"

    def test_the_print_gate_judges_the_figures(self, material_records):
        from kiln.printers import print_gate as pg

        material_records("petg", print_temp_range_c=[111, 222])
        assert pg._temp_verdict("kilntest_ptfe", "petg")[0] is False
        material_records("petg", print_temp_range_c=[999, 1000])
        assert pg._temp_verdict("kilntest_ptfe", "petg")[0] is True

    def test_the_comparison_says_the_figures(self, material_records):
        from kiln.server import compare_material_properties

        material_records("pla", print_temp_range_c=[101, 202])
        material_records("petg", print_temp_range_c=[111, 222])
        result = compare_material_properties("pla", "petg")
        assert result["thermal"]["print_temp_range_c"] == {"pla": [101, 202], "petg": [111, 222]}

    def test_the_design_check_judges_the_figures(self, material_records):
        from kiln.design_intelligence import get_design_constraints

        material_records("petg", print_temp_range_c=[999, 1000])
        brief = get_design_constraints("a bracket", material="petg", printer_model="kilntest_ptfe")
        assert any("needs 999C hotend temperature" in w for w in brief.recommended_material.warnings)


# ---------------------------------------------------------------------------
# The kept copy
# ---------------------------------------------------------------------------

_RECORD = {"thermal": {"print_temp_range_c": [111, 222], "bed_temp_range_c": [33, 44]}, "chemical": {}, "bonding": {}}


@pytest.fixture
def served(monkeypatch, tmp_path):
    """No kiln-pro here, the catalog states no figures, the servers answer
    with a made-up record, and this computer is signed in."""
    calls: list[str] = []
    answers: list[Any] = []

    def fake(key: str, *, asked_by_user: bool):
        calls.append(key)
        answer = answers[0] if answers else {"success": True, "record": json.loads(json.dumps(_RECORD))}
        return bridge._read(answer)

    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    monkeypatch.setattr(bridge, "KEEP_DIR", tmp_path / "material_properties")
    monkeypatch.setattr(bridge, "_served", fake)
    monkeypatch.setattr(bridge, "_signed_in", lambda: True)
    bridge._answers.clear()
    yield calls, answers
    bridge._answers.clear()


class TestTheKeptCopy:
    def test_a_served_record_is_kept_on_this_computer(self, served):
        assert bridge.material_temperatures("petg").nozzle_range == (111, 222)
        kept = json.loads((bridge.KEEP_DIR / "petg.json").read_text(encoding="utf-8"))
        assert kept["record"]["thermal"]["print_temp_range_c"] == [111, 222]

    def test_a_kept_record_answers_without_asking(self, served):
        calls, _ = served
        bridge.material_temperatures("petg")
        bridge._answers.clear()
        assert bridge.material_temperatures("petg").nozzle_range == (111, 222)
        assert calls == ["petg"]

    def test_a_kept_record_is_not_read_signed_out(self, served, monkeypatch):
        calls, answers = served
        bridge.material_temperatures("petg")
        bridge._answers.clear()
        monkeypatch.setattr(bridge, "_signed_in", lambda: False)
        answers.append({"success": False, "code": "KILN_ACCOUNT_NOT_PAIRED", "error": "Sign in to Kiln."})
        temps = bridge.material_temperatures("petg")
        assert temps.missing and temps.miss.cause == "signed_out"
        assert calls == ["petg", "petg"]

    def test_a_kept_record_older_than_a_week_is_asked_for_again(self, served):
        calls, answers = served
        bridge.material_temperatures("petg")
        path = bridge.KEEP_DIR / "petg.json"
        old = json.loads(path.read_text(encoding="utf-8"))
        old["kept_at"] = time.time() - bridge.KEPT_FOR_S - 60
        path.write_text(json.dumps(old), encoding="utf-8")
        bridge._answers.clear()
        answers.append({"success": False, "code": "SERVER_UNREACHABLE", "error": "No answer."})
        assert bridge.material_temperatures("petg").missing
        assert calls == ["petg", "petg"]

    def test_a_refusal_drops_the_kept_copy(self, served):
        _, answers = served
        bridge.material_temperatures("petg")
        bridge._answers.clear()
        old = json.loads((bridge.KEEP_DIR / "petg.json").read_text(encoding="utf-8"))
        old["kept_at"] = time.time() - bridge.KEPT_FOR_S - 60
        (bridge.KEEP_DIR / "petg.json").write_text(json.dumps(old), encoding="utf-8")
        answers.append({"success": False, "code": "NOT_FOUND", "error": "Kiln has no record for that material."})
        assert bridge.material_temperatures("petg").miss.cause == "refused"
        assert not (bridge.KEEP_DIR / "petg.json").exists()

    def test_a_record_with_no_temperatures_is_a_miss_never_a_pass(self, served):
        _, answers = served
        answers.append({"success": True, "record": {"thermal": {"glass_transition_c": 1}, "chemical": {}, "bonding": {}}})
        temps = bridge.material_temperatures("petg")
        assert temps.missing and temps.nozzle_range is None and isinstance(temps.miss, Miss)

    def test_the_shared_server_keeps_nothing_on_its_disk(self, served, monkeypatch):
        calls, _ = served
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        assert bridge.material_temperatures("petg").nozzle_range == (111, 222)
        assert not (bridge.KEEP_DIR / "petg.json").exists()
        bridge._answers.clear()
        bridge.material_temperatures("petg")
        assert calls == ["petg", "petg"]


class TestTheLookupReadsThePublicCatalogAlone:
    """A door that names a material and holds no profile reads the public
    catalog and nothing else."""

    @staticmethod
    def _refuse(*_args, **_kwargs):
        raise AssertionError("the merged knowledge base was read")

    def test_temperatures_for_a_named_material(self, monkeypatch):
        import kiln.design_intelligence as di
        from kiln._pro_material_properties_bridge import material_temperatures

        monkeypatch.setattr(di, "get_material_profile", self._refuse)
        monkeypatch.setattr(di, "_get_kb", self._refuse)
        temps = material_temperatures("PETG")
        assert temps.known and temps.material_id == "petg"

    def test_preset_types_for_a_named_material(self, monkeypatch):
        import kiln.design_intelligence as di
        from kiln.slicer_material import maker_types

        monkeypatch.setattr(di, "get_material_profile", self._refuse)
        monkeypatch.setattr(di, "_get_kb", self._refuse)
        assert "PA" in maker_types("", "nylon")

    def test_a_profile_handed_in_names_the_material_whose_record_is_read(self, material_records):
        from types import SimpleNamespace

        from kiln._pro_material_properties_bridge import material_temperatures

        material_records("petg", print_temp_range_c=[101, 202], bed_temp_range_c=[31, 42])
        held = SimpleNamespace(material_id="petg", thermal={"print_temp_range_c": [1, 2], "bed_temp_range_c": [3, 4]})
        temps = material_temperatures("petg", profile=held)
        assert temps.nozzle_range == (101, 202) and temps.bed_range == (31, 42)


class TestTheFiguresComeFromTheRecordAlone:
    """The public catalog states no temperatures, and the reader takes none
    from it: with the record not in hand, a known material is a miss."""

    def test_the_public_catalog_states_no_temperatures(self):
        catalog = json.loads((_PACKAGE / "data" / "design_knowledge" / "materials.json").read_text(encoding="utf-8"))
        stated = sorted(
            f"{material}.{name}"
            for material, row in catalog.items()
            if not material.startswith("_") and isinstance(row, dict)
            for name in (row.get("thermal") or {})
            if name in _FIELDS
        )
        assert not stated, f"the public catalog states temperatures: {stated}"

    def test_a_known_material_without_its_record_is_a_miss(self, monkeypatch):
        monkeypatch.setattr(bridge, "_served", lambda key, *, asked_by_user: (None, Miss("offline", "OFFLINE")))
        bridge._answers.clear()
        try:
            temps = bridge.material_temperatures("pla")
        finally:
            bridge._answers.clear()
        assert temps.missing and temps.nozzle_range is None and temps.miss.cause == "offline"


class TestAListedMaterial:
    """A name one of Kiln's own lists carries is read under its catalog id,
    and a figure the list needs must be in the record."""

    def test_the_figure_the_list_needs_is_read(self, material_records):
        material_records("pla", filament_change_nozzle_range_c=[177.0, 288.0])
        temps = bridge.listed_temperatures("PLA", "filament_change_nozzle")
        assert temps.material_id == "pla" and temps.filament_change_nozzle == (177.0, 288.0)
        assert temps.in_hand and not temps.missing

    def test_a_record_without_the_figure_is_a_miss_never_a_pass(self, material_records):
        material_records("pla", chamber_air_range_c=None)
        temps = bridge.listed_temperatures("PLA", "chamber_air")
        assert temps.missing and temps.chamber_air is None
        assert "chamber temperatures" in temps.miss.detail

    def test_a_figure_in_the_wrong_shape_is_not_in_hand(self, material_records):
        material_records("pla", chamber_air_range_c=[50.0, 10.0], typical_nozzle_c=True)
        assert bridge.listed_temperatures("PLA", "chamber_air").missing
        assert bridge.listed_temperatures("PLA", "typical_nozzle").missing
