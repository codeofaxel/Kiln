"""A structural risk quieted to a note tells one story in the whole reply.

A risk past the public threshold and short of the tuned one stays in the
reply as a borderline note.  The summary above it, the list it sits in and
the reinforcement that answers it must agree: the summary names the note and
never says nothing was found, and the reinforcement is optional, never a
high-priority fix for a part the summary says has no warning.

Whether a part stays put on the plate is Kiln's servers' answer.  A part
nobody checked is told so after the summary, and that is never counted as a
finding or as a borderline feature.
"""

from __future__ import annotations

import pytest

trimesh = pytest.importorskip("trimesh")

@pytest.fixture()
def tall_post(tmp_path) -> str:
    """A 10 x 10 mm post 45 mm tall."""
    post = trimesh.creation.box(extents=(10.0, 10.0, 45.0))
    post.apply_translation((0.0, 0.0, 22.5))
    path = tmp_path / "tall_post.stl"
    post.export(path)
    return str(path)


@pytest.fixture()
def squat_block(tmp_path) -> str:
    """A 40 x 40 x 10 mm block: nothing for the structural check to find."""
    block = trimesh.creation.box(extents=(40.0, 40.0, 10.0))
    block.apply_translation((0.0, 0.0, 5.0))
    path = tmp_path / "block.stl"
    block.export(path)
    return str(path)


def _call(name: str, **args):
    from kiln import server
    from tests import _real_exports as rx

    return rx.call(server.mcp, name, args)


def test_a_part_nobody_checked_is_told_so_after_the_summary(tall_post, monkeypatch):
    from tests._stands_answers import MISSES, servers_say

    servers_say(monkeypatch, MISSES["offline"])
    plan = _call("design_improvement_plan", file_path=tall_post)
    assert plan.get("success"), plan
    assert [(r["risk_type"], r["severity"]) for r in plan["risks"]] == [("base_not_checked", "info")]
    said = plan["summary"]
    assert said.startswith("No structural risks found in what was checked."), said
    assert "borderline" not in said, said
    assert "has not checked it, and that is not a pass" in said, said
    assert plan["reinforcements"] == []
    assert (plan["critical_count"], plan["warning_count"]) == (0, 0)


def test_the_risk_door_says_the_same_sentence(tall_post, monkeypatch):
    from tests._stands_answers import MISSES, servers_say

    servers_say(monkeypatch, MISSES["offline"])
    reply = _call("analyze_structural_risks", file_path=tall_post)
    assert reply["warning_count"] == 0, reply
    assert reply["summary"].startswith("No structural risks found in what was checked."), reply
    assert "has not checked it, and that is not a pass" in reply["summary"], reply


def test_a_post_at_risk_is_a_finding_with_a_recommended_fix(tall_post, monkeypatch):
    """The twin: the answer that it gets knocked over is a finding in the
    answer's own words, and its fix names the base the answer named."""
    from tests._stands_answers import LIKELY, servers_say

    servers_say(monkeypatch, {**LIKELY, "wider_base": {"across_mm": 15.0, "said": "x"}})
    plan = _call("design_improvement_plan", file_path=tall_post)
    assert plan["summary"].startswith("1 critical structural risk: a base too narrow for its height (critical)."), plan["summary"]
    assert plan["summary"].endswith("1 reinforcement recommended."), plan["summary"]
    assert [r["description"] for r in plan["risks"]] == [LIKELY["verdict"]]
    assert [r["priority"] for r in plan["reinforcements"]] == ["high"]
    assert "at least 15 mm across" in plan["reinforcements"][0]["description"]


def test_a_part_with_nothing_found_is_still_told_so(squat_block, monkeypatch):
    from tests._stands_answers import HOLDS, servers_say

    servers_say(monkeypatch, HOLDS)
    plan = _call("design_improvement_plan", file_path=squat_block)
    assert plan["risks"] == [] and plan["reinforcements"] == [], plan
    assert plan["summary"].startswith("No structural risks found."), plan["summary"]
    assert "not checked" not in plan["summary"]


def test_the_change_sentence_never_says_nothing_was_there():
    """Reinforcing a part whose only finding was a note says what it had."""
    from kiln import design_reasoning as dr

    note = dr.StructuralRisk(
        risk_type="insufficient_base", severity="info", location_mm=(0.0, 0.0, 0.0),
        region_size_mm=(10.0, 10.0, 9.0), description="", metric_name="height_to_base_ratio",
        metric_value=4.5, metric_threshold=4.0,
    )
    before = dr.DesignImprovementPlan(file_path="a.stl", risks=[note])
    after = dr.DesignImprovementPlan(file_path="b.stl", risks=[])
    said = dr.describe_structural_change(before, after)
    assert said.startswith("It had no structural warnings, 1 borderline feature noted; it now has no structural risks."), said
    assert dr.describe_structural_change(after, after).startswith("No structural risks before or after."), said
