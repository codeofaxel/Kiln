"""A material's printing temperatures are read through one reader.

``kiln._pro_material_properties_bridge.material_temperatures`` answers a
catalog material's nozzle and bed ranges, or why they are not in hand:

* no other code in the package reads the two range fields;
* each door's answer follows the reader: made-up figures in, made-up figures out;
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
_FIELDS = frozenset({"print_temp_range_c", "bed_temp_range_c"})
#: Code allowed to read the two fields, and why.
_ALLOWED: dict[tuple[str, str], str] = {
    ("_pro_material_properties_bridge.py", "_catalog_stand_in"): "the one stand-in for the record in hand",
    ("design_intelligence.py", "_build_brand_profile"): "a brand's own record, whose bed field has the same name",
}
_MADE_UP = ((111, 222), (33, 44))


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


@pytest.fixture
def made_up(monkeypatch):
    monkeypatch.setattr(bridge, "_catalog_stand_in", lambda profile: _MADE_UP)


class TestTheDoorsFollowTheReader:
    def test_the_reader_answers_the_stand_in(self, made_up):
        temps = bridge.material_temperatures("PETG")
        assert (temps.material_id, temps.nozzle_range, temps.bed_range) == ("petg", *_MADE_UP)
        assert temps.in_hand and not temps.missing

    def test_an_unknown_material_is_neither_in_hand_nor_missing(self):
        temps = bridge.material_temperatures("unobtainium")
        assert temps.known is False and temps.miss is None and not temps.missing

    def test_the_slice_sets_the_middle_of_the_figures(self, made_up):
        from kiln.slicer_material import material_needs

        values = material_needs("petg").values()
        assert values["temperature"] == "166" and values["bed_temperature"] == "38"

    def test_the_print_gate_judges_the_figures(self, made_up, monkeypatch):
        from kiln.printers import print_gate as pg

        assert pg._temp_verdict("kilntest_ptfe", "petg")[0] is False
        monkeypatch.setattr(bridge, "_catalog_stand_in", lambda profile: ((999, 1000), (33, 44)))
        assert pg._temp_verdict("kilntest_ptfe", "petg")[0] is True

    def test_the_comparison_says_the_figures(self, made_up):
        from kiln.server import compare_material_properties

        result = compare_material_properties("pla", "petg")
        assert result["thermal"]["print_temp_range_c"] == {"pla": [111, 222], "petg": [111, 222]}

    def test_the_design_check_judges_the_figures(self, monkeypatch):
        from kiln.design_intelligence import get_design_constraints

        monkeypatch.setattr(bridge, "_catalog_stand_in", lambda profile: ((999, 1000), (33, 44)))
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
    monkeypatch.setattr(bridge, "_catalog_stand_in", lambda profile: (None, None))
    monkeypatch.setattr(bridge, "KEEP_DIR", tmp_path / "material_properties")
    monkeypatch.setattr(bridge, "_served", fake)
    monkeypatch.setattr(bridge, "_signed_in", lambda: True)
    bridge.forget()
    yield calls, answers
    bridge.forget()


class TestTheKeptCopy:
    def test_a_served_record_is_kept_on_this_computer(self, served):
        assert bridge.material_temperatures("petg").nozzle_range == (111, 222)
        kept = json.loads((bridge.KEEP_DIR / "petg.json").read_text(encoding="utf-8"))
        assert kept["record"]["thermal"]["print_temp_range_c"] == [111, 222]

    def test_a_kept_record_answers_without_asking(self, served):
        calls, _ = served
        bridge.material_temperatures("petg")
        bridge.forget()
        assert bridge.material_temperatures("petg").nozzle_range == (111, 222)
        assert calls == ["petg"]

    def test_a_kept_record_is_not_read_signed_out(self, served, monkeypatch):
        calls, answers = served
        bridge.material_temperatures("petg")
        bridge.forget()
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
        bridge.forget()
        answers.append({"success": False, "code": "SERVER_UNREACHABLE", "error": "No answer."})
        assert bridge.material_temperatures("petg").missing
        assert calls == ["petg", "petg"]

    def test_a_refusal_drops_the_kept_copy(self, served):
        _, answers = served
        bridge.material_temperatures("petg")
        bridge.forget()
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
        bridge.forget()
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

    def test_a_profile_handed_in_is_the_one_read(self):
        from types import SimpleNamespace

        from kiln._pro_material_properties_bridge import material_temperatures

        held = SimpleNamespace(material_id="made_up", thermal={"print_temp_range_c": [111, 222], "bed_temp_range_c": [33, 44]})
        temps = material_temperatures("made_up", profile=held)
        assert temps.nozzle_range == (111, 222) and temps.bed_range == (33, 44)
