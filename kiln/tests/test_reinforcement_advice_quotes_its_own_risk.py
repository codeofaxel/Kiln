"""Reinforcement advice quotes the threshold its risk was flagged against.

The advice for a structural risk ("redesign with a minimum ... mm
dimension", "give it a base at least ... mm across") quotes the risk's own
figure, so it agrees with the risk it answers.

Kiln Pro's tuning is stood in for with numbers no real setting has, so a
number in a sentence can only have come from the stand-in.
"""

from __future__ import annotations

import math

import pytest

trimesh = pytest.importorskip("trimesh")
pytest.importorskip("manifold3d")

MIN_SECTION = 3.61    # stand-in for Kiln Pro's minimum cross-section, mm² (public: 5.0)


def _tuned(monkeypatch) -> None:
    import kiln.design_intelligence as di

    overlay = {"min_cross_section_mm2": MIN_SECTION}
    monkeypatch.setattr(
        di, "load_pro_overlay_or_empty",
        lambda kind: dict(overlay) if kind == "structural_thresholds" else {},
    )


def _tall_post(tmp_path) -> str:
    """A 10 x 10 mm post 45 mm tall."""
    post = trimesh.creation.box(extents=(10.0, 10.0, 45.0))
    post.apply_translation((0.0, 0.0, 22.5))
    path = tmp_path / "tall_post.stl"
    post.export(path)
    return str(path)


def _necked(tmp_path) -> str:
    """Two 20 mm blocks joined by a 2 x 2 mm neck: 4 mm² of section, under
    the public 5 mm² and over the stand-in 3.61."""
    low = trimesh.creation.box(extents=(20.0, 20.0, 10.0))
    low.apply_translation((0.0, 0.0, 5.0))
    neck = trimesh.creation.box(extents=(2.0, 2.0, 12.0))
    neck.apply_translation((0.0, 0.0, 16.0))
    high = trimesh.creation.box(extents=(20.0, 20.0, 10.0))
    high.apply_translation((0.0, 0.0, 27.0))
    part = trimesh.boolean.union([low, neck, high], engine="manifold")
    path = tmp_path / "necked.stl"
    part.export(path)
    return str(path)


def _advice(path: str) -> list[str]:
    from kiln.design_reasoning import recommend_reinforcements

    return [r.description for r in recommend_reinforcements(path)]


def _said(numbers: list[str], sentences: list[str]) -> list[str]:
    return [n for n in numbers if any(n in s for s in sentences)]


def test_the_base_advice_names_the_base_the_answer_named(tmp_path, monkeypatch):
    """The width in the advice is the one Kiln's servers' answer named for
    this part, and no tuning on this computer moves the finding."""
    from kiln.design_reasoning import analyze_structural_risks
    from tests._stands_answers import LIKELY, servers_say

    _tuned(monkeypatch)
    servers_say(monkeypatch, {**LIKELY, "wider_base": {"across_mm": 15.0, "said": "x"}})
    path = _tall_post(tmp_path)
    base = [r for r in analyze_structural_risks(path) if r.risk_type == "insufficient_base"]
    assert [(r.severity, r.metric_threshold) for r in base] == [("critical", 15.0)]
    advice = [s for s in _advice(path) if "base" in s]
    assert advice and all("at least 15 mm across" in s for s in advice), advice


def test_the_neck_advice_never_quotes_the_tuned_section(tmp_path, monkeypatch):
    _tuned(monkeypatch)
    advice = [s for s in _advice(_necked(tmp_path)) if "minimum" in s]
    assert advice, "control: the neck is advised a minimum dimension"
    assert _said([f"{math.sqrt(MIN_SECTION):.1f} mm"], advice) == [], advice
    assert any(f"{math.sqrt(5.0):.1f} mm" in s for s in advice), advice
