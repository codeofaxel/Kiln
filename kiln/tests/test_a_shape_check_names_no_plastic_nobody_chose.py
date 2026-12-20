"""A shape check called with no plastic checks the shape with general
figures, leaves out warping, weight and cost, says no plastic was named, and
names none itself.

Each door is called through the real tool dispatcher, the way an agent calls
it.  The same call with a plastic named carries no such line.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import pytest

trimesh = pytest.importorskip("trimesh")

from kiln.named_plastic import NOT_NAMED_KEY  # noqa: E402

#: A plastic's name standing as a word of its own in a reply.
_A_PLASTIC = re.compile(r"(?i)(?<![a-z0-9_])(pla|petg|abs)(?![a-z0-9_])")
#: A sentence left with a hole where a plastic's name would stand.
_A_HOLE = re.compile(r"for\s+—|for\s+is\b|\(\s*\)|for\s{2,}printing")


def _call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from kiln import server

    out = asyncio.run(server.mcp.call_tool(name, arguments))
    content = getattr(out, "content", None)
    if content is None:
        content = out[0] if isinstance(out, tuple) else out
    for item in content:
        text = getattr(item, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"{name} answered nothing readable: {out!r}")


@pytest.fixture()
def plate(tmp_path) -> str:
    """A wide thin plate: the shape whose corners a check has most to say about."""
    path = tmp_path / "plate.stl"
    mesh = trimesh.creation.box(extents=(120.0, 120.0, 3.0))
    mesh.apply_translation((0.0, 0.0, 1.5))
    mesh.export(str(path))
    return str(path)


def _doors(plate: str) -> dict[str, dict[str, Any]]:
    return {
        "analyze_printability": {"file_path": plate},
        "mesh_quality_scorecard": {"file_path": plate},
        "check_print_readiness": {"file_path": plate},
        "optimize_print_orientation": {"file_path": plate, "output_path": plate.replace(".stl", "_turned.stl")},
        "validate_and_prepare_mesh": {"file_path": plate},
        "prepare_ai_model_for_print": {"input_path": plate},
        "validate_and_prepare": {"input_path": plate},
    }


DOORS = sorted(_doors(""))


def _answered(out: dict[str, Any]) -> bool:
    """Whether the door gave its answer, not an error."""
    return out.get("success") is not False and "error" not in out


def _said(out: dict[str, Any]) -> str:
    """The reply as text, without the line that says no plastic was named
    (it gives an example plastic), without the print-time line's own words
    for which plastic its time is for, and without file paths."""
    from kiln.plugins._validation_pipeline_internals import _TIME_ALONE_PLASTIC

    rest = _given({key: value for key, value in out.items() if key != NOT_NAMED_KEY})
    text = re.sub(r"/[^\s\"']+", "", json.dumps(rest, default=str))
    return text.replace(f"the time {_TIME_ALONE_PLASTIC.upper()} takes", "the time it takes")


def _given(value: Any) -> Any:
    """*value* without the fields that hold nothing."""
    if isinstance(value, dict):
        return {key: _given(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_given(item) for item in value]
    return value


@pytest.mark.parametrize("door", DOORS)
def test_a_check_with_no_plastic_says_so_and_names_none(plate, door):
    out = _call(door, _doors(plate)[door])
    assert _answered(out), out
    assert "No plastic was named" in str(out.get(NOT_NAMED_KEY)), out
    said = _said(out)
    assert not _A_PLASTIC.search(said), _A_PLASTIC.search(said).group(0) + " in: " + said[:3000]
    assert not _A_HOLE.search(said), _A_HOLE.search(said).group(0) + " in: " + said[:3000]


@pytest.mark.parametrize("door", DOORS)
def test_the_same_check_with_a_plastic_named_carries_no_such_line(plate, door):
    out = _call(door, {**_doors(plate)[door], "material": "PETG"})
    assert _answered(out), out
    assert NOT_NAMED_KEY not in out, out


def test_a_check_with_no_plastic_gives_no_weight_or_cost(plate):
    report = _call("analyze_printability", {"file_path": plate})["report"]
    assert not report.get("cost"), report.get("cost")
    named = _call("analyze_printability", {"file_path": plate, "material": "PETG"})["report"]
    assert named.get("cost"), named


#: Words for the answers that are one plastic's: how much it warps as it cools.
_ONE_PLASTICS_ANSWER = re.compile(r"(?i)warp|thermal_stress")


@pytest.mark.parametrize("door", DOORS)
def test_a_check_with_no_plastic_leaves_out_warping(plate, door):
    out = _call(door, _doors(plate)[door])
    assert _answered(out), out
    found = _ONE_PLASTICS_ANSWER.search(_said(out))
    assert not found, found.group(0) + " in: " + _said(out)[:3000]


def test_the_same_check_with_a_plastic_named_still_gives_them(plate):
    report = _call("analyze_printability", {"file_path": plate, "material": "ABS"})["report"]
    assert report.get("warping") and report.get("adhesion_force") and report.get("adhesion"), report


@pytest.mark.parametrize("door", ["validate_and_prepare", "prepare_ai_model_for_print"])
def test_a_file_that_is_not_there_is_not_called_judged(tmp_path, door):
    out = _call(door, {"input_path": str(tmp_path / "nothing_here.stl")})
    assert NOT_NAMED_KEY not in out, out


def test_a_plastic_kiln_does_not_know_is_not_called_unnamed(plate):
    out = _call("validate_and_prepare", {"input_path": plate, "material": "unobtainium"})
    said = json.dumps(out, default=str)
    assert "Name a plastic" not in said, said[:3000]
    assert "unobtainium" in said.lower(), said[:3000]


def test_the_estimate_weighs_in_the_plastic_that_was_named(plate):
    def grams(material: str) -> float:
        out = _call("validate_and_prepare", {"input_path": plate, "material": material})
        return float(json.dumps(out, default=str).split('"estimated_filament_g": ')[1].split(",")[0].split("}")[0])

    assert grams("PETG") > grams("PLA")


def test_supports_are_still_judged_with_no_plastic_named(plate):
    out = _call("validate_and_prepare", {"input_path": plate})
    checks = {check["name"]: check for check in out["checks"]}
    assert "support_assessment" in checks, sorted(checks)
    assert "support_assessment" not in out.get("model_info", {}), out["model_info"].get("support_assessment")
