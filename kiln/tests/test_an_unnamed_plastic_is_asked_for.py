"""A door whose answer is about one plastic asks which when none is named.

Each door is called through the real tool dispatcher, the way an agent calls
it, with no plastic: it answers with the question and no figure.  The same
call with a plastic named is answered.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

trimesh = pytest.importorskip("trimesh")

from kiln.named_plastic import MATERIAL_NEEDED  # noqa: E402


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


def _code(out: dict[str, Any]) -> Any:
    error = out.get("error")
    return error.get("code") if isinstance(error, dict) else out.get("code")


@pytest.fixture()
def block(tmp_path) -> str:
    path = tmp_path / "block.stl"
    trimesh.creation.box(extents=(40.0, 40.0, 20.0)).export(str(path))
    return str(path)


def _doors(block: str) -> dict[str, dict[str, Any]]:
    return {
        "estimate_mesh_weight": {"file_path": block},
        "estimate_mesh_print_time": {"file_path": block},
        "estimate_print_cost_from_mesh": {"file_path": block},
        "estimate_material_cost": {"file_path": block},
        "analyze_warping_risk": {"file_path": block},
        "recommend_adhesion_settings": {"model_path": block},
        "infer_print_settings": {"file_path": block},
        "plan_assembly_split": {"file_paths": [block]},
        "create_print_service_order": {"model_path": block},
    }


DOORS = sorted(_doors(""))


@pytest.mark.parametrize("door", DOORS)
def test_a_door_called_with_no_plastic_asks_which(block, door):
    out = _call(door, _doors(block)[door])
    assert _code(out) == MATERIAL_NEEDED, out
    assert "Which plastic" in str(out.get("error")), out
    assert out.get("success") is False, out


@pytest.mark.parametrize("door", ["estimate_mesh_weight", "estimate_mesh_print_time", "infer_print_settings",
                                  "analyze_warping_risk", "recommend_adhesion_settings"])
def test_the_same_door_with_a_plastic_named_answers(block, door):
    out = _call(door, {**_doors(block)[door], "material": "PETG"})
    assert _code(out) != MATERIAL_NEEDED, out
    assert out.get("success") is True, out

