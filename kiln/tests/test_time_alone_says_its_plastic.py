"""A print time given with no plastic to weigh says which plastic it is for."""

from __future__ import annotations

from unittest.mock import patch

from kiln.plugins import _validation_pipeline_internals as pipeline


def _estimate_line(material: str, asked: dict) -> str:
    def fake(path, **kwargs):
        asked.update(kwargs)
        return {"time_min": 42}

    report = pipeline._PipelineReport()
    with patch("kiln.generation.validation.estimate_print_time_from_mesh", fake):
        pipeline._step_estimate(report, "part.stl", material)
    return next(c.details for c in report.checks if c.name == "estimate")


def test_with_no_plastic_named_the_time_says_which_plastic_it_is_for():
    asked: dict = {}
    line = _estimate_line("", asked)
    assert asked.get("material") == pipeline._TIME_ALONE_PLASTIC
    assert "~42 min, the time PLA takes" in line
    assert "another plastic can take a little longer" in line
    assert "Name a plastic for its weight and cost." in line


def test_a_plastic_kiln_cannot_weigh_gets_the_same_said_time():
    asked: dict = {}
    line = _estimate_line("unobtainium", asked)
    assert asked.get("material") == pipeline._TIME_ALONE_PLASTIC
    assert "the time PLA takes" in line
    assert "`unobtainium`" in line


def test_a_rough_time_from_the_parts_size_names_no_plastic():
    def broken(path, **kwargs):
        raise RuntimeError("no reader")

    report = pipeline._PipelineReport()
    report.model_info["bounding_box_volume_cm3"] = 5.0
    with patch("kiln.generation.validation.estimate_print_time_from_mesh", broken):
        pipeline._step_estimate(report, "part.stl", "")
    line = next(c.details for c in report.checks if c.name == "estimate")
    assert "rough, from bounding box" in line
    assert "PLA" not in line
