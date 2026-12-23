"""A kept version's own record is read back, and the reply says which filament was used.

A design kept in this computer's library records the filament it was saved
with, the hardware it is shaped to take and the layer it was drawn for.  A
tool handed that version, or the goal it was made for, works in that
filament when the caller names none, and says so; the caller's own word
still wins, and a record that names another is said beside the answer.

The library is a real one in a throwaway home.  The doors are called
through their registered tools with the engine under each stood in, so what
is pinned is what the door handed it and what the reply says.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from kiln import recorded_version as recorded
from kiln.history_vault import HistoryVault

GOAL = "brief-shelf-bracket"


@pytest.fixture()
def library(tmp_path, monkeypatch):
    """This computer's library, in a home of its own."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)

    def keep(version_id: str, design_id: str = "bracket", *, material: str = "", goal: str = "",
             created_at: float = 1.0, **provenance: Any) -> str:
        recipe: dict[str, Any] = {"design_id": design_id, "stl_path": "bracket.stl"}
        if goal:
            recipe["brief_id"] = goal
        facts = {**({"material": material} if material else {}), **provenance}
        if facts:
            recipe["provenance"] = facts
        vault = HistoryVault()
        try:
            vault._put_version(design_id, {"version_id": version_id, "created_at": created_at}, recipe)
            vault._conn.commit()
        finally:
            vault.close()
        return version_id

    return keep


# ---------------------------------------------------------------------------
# The reader
# ---------------------------------------------------------------------------


def test_a_kept_versions_filament_hardware_and_layer_are_read_back(library):
    library("v1", material="petg", layer_height=0.12,
            designed_hardware=[{"kind": "magnet", "size": "6x3", "count": 4, "where": "seam"}, "junk"])
    kept = recorded.of_version(version_id="v1")
    assert kept.found and kept.material == "petg" and kept.layer_height == 0.12
    assert kept.hardware == ({"kind": "magnet", "size": "6x3", "count": 4},)


def test_a_design_named_alone_reads_its_newest_version(library):
    library("v1", material="pla", created_at=1.0)
    library("v2", material="asa", created_at=2.0)
    assert recorded.of_version(design_id="bracket").material == "asa"


def test_a_version_this_computer_does_not_keep_reads_as_one_nobody_has(library):
    for kept in (recorded.of_version(version_id="nobody-has-this"), recorded.of_version(), recorded.of_goal("")):
        assert not kept.found and kept.material == "" and kept.hardware == () and kept.layer_height is None


def test_a_goals_part_is_read_from_the_newest_version_kept_for_it(library):
    library("v1", material="pla", goal=GOAL, created_at=1.0)
    library("v2", material="petg", goal=GOAL, created_at=2.0)
    library("v3", material="abs", goal="another-goal", created_at=3.0)
    assert recorded.of_goal(GOAL).material == "petg"
    assert not recorded.of_goal("a-goal-with-no-version").found


def test_a_version_in_several_parts_names_no_one_filament(library):
    """Each part may print in its own filament, so the version's is never
    claimed for all of them; its hardware is still read."""
    library("v1", material="petg", goal=GOAL, designed_hardware=[{"kind": "magnet", "size": "6x3", "count": 2}])
    from kiln.history_vault import HistoryVault

    vault = HistoryVault()
    try:
        recipe = vault.version("v1")["recipe"]
        recipe["parts"] = [{"name": "base"}, {"name": "lid"}]
        vault._put_version("bracket", {"version_id": "v1", "created_at": 1.0}, recipe)
        vault._conn.commit()
    finally:
        vault.close()
    for kept in (recorded.of_version(version_id="v1"), recorded.of_goal(GOAL)):
        assert kept.found and kept.material == "" and len(kept.hardware) == 1
        assert recorded.settle_material(None, kept).source == recorded.NOT_SAID


def test_nothing_is_read_on_kilns_shared_servers(library, monkeypatch):
    library("v1", material="petg", goal=GOAL)
    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
    assert not recorded.of_version(version_id="v1").found and not recorded.of_goal(GOAL).found


# ---------------------------------------------------------------------------
# Which filament, and what is said
# ---------------------------------------------------------------------------


def test_the_callers_word_wins_and_a_record_that_names_another_is_said(library):
    library("v1", material="petg")
    kept = recorded.of_version(version_id="v1")
    made_of = recorded.settle_material("PLA", kept)
    assert (made_of.material, made_of.source, made_of.stated) == ("PLA", recorded.STATED, "PLA")
    assert made_of.sentence == "This used PLA, as you said. This version was saved as PETG."
    same = recorded.settle_material("PETG", kept)
    assert same.source == recorded.STATED and same.sentence == ""


def test_with_none_named_the_loaded_spool_then_the_record_is_used_and_said(library):
    library("v1", material="petg")
    kept = recorded.of_version(version_id="v1")
    loaded = recorded.settle_material(None, kept, loaded="pla")
    assert (loaded.material, loaded.source, loaded.stated) == ("pla", recorded.LOADED, None)
    assert "the spool the printer reports loaded" in loaded.sentence and "saved as PETG" in loaded.sentence
    from_record = recorded.settle_material("", kept)
    assert (from_record.material, from_record.source) == ("petg", recorded.FROM_RECORD)
    assert "No filament was named, so this used PETG" in from_record.sentence
    assert "`material`" in from_record.sentence
    nothing = recorded.settle_material(None, recorded.Recorded())
    assert (nothing.material, nothing.source, nothing.sentence) == (None, recorded.NOT_SAID, "")
    assumed = recorded.settle_material(None, recorded.Recorded(), fallback="PLA")
    assert (assumed.material, assumed.source) == ("PLA", recorded.ASSUMED) and "assumed PLA" in assumed.sentence


def test_the_reply_carries_the_block_only_when_there_is_something_to_say(library):
    library("v1", material="petg")
    kept = recorded.of_version(version_id="v1")
    said = recorded.say({"success": True}, recorded.settle_material(None, kept))
    assert said[recorded.REPLY_KEY] == {
        "material": "petg", "source": "version_record",
        "sentence": said[recorded.REPLY_KEY]["sentence"],
    }
    assert recorded.REPLY_KEY not in recorded.say({"success": True}, recorded.settle_material("petg", kept))


# ---------------------------------------------------------------------------
# The doors, through their registered tools
# ---------------------------------------------------------------------------


class _FakeMCP:
    def __init__(self) -> None:
        self.tools: dict[str, Any] = {}

    def tool(self, *_a: Any, **_k: Any):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn
        return deco


def _registered(module: Any) -> dict[str, Any]:
    mcp = _FakeMCP()
    module.plugin.register(mcp)
    return mcp.tools


@pytest.fixture()
def signed_off(monkeypatch):
    import kiln.server as server

    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    return server


def test_a_parameter_change_is_checked_in_the_filament_the_goals_part_was_saved_as(library, signed_off):
    from kiln.plugins import design_tools

    library("v1", material="petg", goal=GOAL)
    handed: dict[str, Any] = {}

    def stand_in(scad_code, name, value, *, material=None, **_more):
        handed["material"] = material
        raise ValueError("stopped after the hand-over")

    tweak = _registered(design_tools)["tweak_and_compile_scad"]
    with patch("kiln.parametric.tweak_and_compile", stand_in):
        tweak(scad_code="w = 10; cube(w);", parameter_name="w", new_value="12", goal_id=GOAL)
        assert handed["material"] == "petg"
        tweak(scad_code="w = 10; cube(w);", parameter_name="w", new_value="12", goal_id=GOAL, material="asa")
        assert handed["material"] == "asa"
        tweak(scad_code="w = 10; cube(w);", parameter_name="w", new_value="12")
        assert handed["material"] is None


def test_the_design_to_print_pipeline_uses_the_goals_filament_and_says_so(library, signed_off):
    library("v1", material="petg", goal=GOAL)
    handed: list[str] = []

    class _Result:
        success = False
        stl_file = None

        def to_dict(self) -> dict[str, Any]:
            return {}

    def stand_in(description, *, material, **_more):
        handed.append(material)
        return _Result()

    with patch("kiln.design_reasoning.design_to_gcode", stand_in):
        out = signed_off.design_to_gcode_pipeline("a shelf bracket", goal_id=GOAL)
        assert handed[-1] == "petg"
        assert out[recorded.REPLY_KEY]["source"] == "version_record"
        assert "No filament was named, so this used PETG" in out[recorded.REPLY_KEY]["sentence"]
        named = signed_off.design_to_gcode_pipeline("a shelf bracket", goal_id=GOAL, material="ABS")
        assert handed[-1] == "ABS"
        assert named[recorded.REPLY_KEY]["sentence"] == (
            "This used ABS, as you said. The last version kept for this goal was saved as PETG.")
        plain = signed_off.design_to_gcode_pipeline("a shelf bracket")
        assert handed[-1] == "PLA" and plain[recorded.REPLY_KEY]["source"] == "assumed"
        assert plain[recorded.REPLY_KEY]["sentence"] == (
            "No filament was named and none is on record, so this assumed PLA. "
            "Name one with `material` to change it.")


# ---------------------------------------------------------------------------
# A file is traced to the kept version it is, and the slicer reads its record
# ---------------------------------------------------------------------------


def test_a_print_with_no_version_named_is_traced_by_its_file(library, monkeypatch):
    library("v1", material="petg")
    monkeypatch.setattr("kiln.auto_record_hook.version_of_print_file", lambda path: "v1" if path == "bracket.stl" else None)
    assert recorded.of_print(file_path="bracket.stl").material == "petg"
    assert recorded.of_print(file_path="other.stl").found is False
    # A version named wins over the file.
    library("v2", material="asa", created_at=2.0)
    assert recorded.of_print(version_id="v2", file_path="bracket.stl").material == "asa"


def test_the_slicers_ladder_slices_a_saved_version_in_its_own_filament():
    """Named, then the loaded spool, then the kept version's record, then the
    profile's own filament: a saved part is never sliced in a profile's
    default while its record names one."""
    from kiln.slicer_filament import SOURCE_PROFILE, SOURCE_RECORD, resolve_slice_filament

    profile = {"filament_type": "PLA"}
    kept = resolve_slice_filament(None, settings=profile, recorded="petg")
    assert kept.source == SOURCE_RECORD and kept.material == "PETG"
    assert "this version was saved in it" in kept.note
    assert resolve_slice_filament("ASA", settings=profile, recorded="petg").material == "ASA"
    assert resolve_slice_filament(None, loaded_type="TPU", settings=profile, recorded="petg").material == "TPU"
    assert resolve_slice_filament(None, settings=profile).source == SOURCE_PROFILE


def test_every_call_into_the_filament_ladder_passes_the_record():
    """The census: a new way into the ladder that does not pass the record
    would slice a saved part in a default."""
    import ast
    from pathlib import Path

    src = Path(recorded.__file__).resolve().parent
    missing = []
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in ("resolve_slice_filament", "ensure_profile_filament") and "recorded" not in {
                k.arg for k in node.keywords
            }:
                missing.append(f"{path.relative_to(src).as_posix()}:{node.lineno}")
    assert not missing, missing
