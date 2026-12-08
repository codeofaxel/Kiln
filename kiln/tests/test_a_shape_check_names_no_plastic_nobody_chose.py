"""A shape check called with no plastic judges by limits that hold for any
plastic, says no plastic was named, and names none itself.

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
_A_HOLE = re.compile(r"for\s+—|for\s+is\b|\(\s*\)|for\s+printing")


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
    (it gives an example plastic) and without file paths."""
    rest = {key: value for key, value in out.items() if key != NOT_NAMED_KEY}
    return re.sub(r"/[^\s\"']+", "", json.dumps(rest, default=str))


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
