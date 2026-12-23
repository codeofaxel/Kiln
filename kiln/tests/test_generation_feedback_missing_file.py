"""The generation feedback tools say when the model file is not there.

Each test calls the registered tool, as a plain install does.  A file that
is named and is not on this computer is refused with ``FILE_NOT_FOUND``; a
file no shape can be read from is answered with that said, and nothing in
the reply describes a shape nobody read.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests import _real_exports as rx

ANALYZE = "analyze_generation_feedback"
IMPROVE = "improve_generation_prompt"

_FACETS = (
    ((0, 0, -1), ((0, 0, 0), (0, 1, 0), (1, 1, 0))), ((0, 0, -1), ((0, 0, 0), (1, 1, 0), (1, 0, 0))),
    ((0, 0, 1), ((0, 0, 1), (1, 0, 1), (1, 1, 1))), ((0, 0, 1), ((0, 0, 1), (1, 1, 1), (0, 1, 1))),
    ((0, -1, 0), ((0, 0, 0), (1, 0, 0), (1, 0, 1))), ((0, -1, 0), ((0, 0, 0), (1, 0, 1), (0, 0, 1))),
    ((0, 1, 0), ((0, 1, 0), (0, 1, 1), (1, 1, 1))), ((0, 1, 0), ((0, 1, 0), (1, 1, 1), (1, 1, 0))),
    ((-1, 0, 0), ((0, 0, 0), (0, 0, 1), (0, 1, 1))), ((-1, 0, 0), ((0, 0, 0), (0, 1, 1), (0, 1, 0))),
    ((1, 0, 0), ((1, 0, 0), (1, 1, 0), (1, 1, 1))), ((1, 0, 0), ((1, 0, 0), (1, 1, 1), (1, 0, 1))),
)


def _cube(path: Path, side_mm: float = 20.0) -> Path:
    """An ASCII STL of a cube *side_mm* on a side."""
    lines = ["solid cube"]
    for normal, corners in _FACETS:
        lines.append(f"facet normal {normal[0]} {normal[1]} {normal[2]}")
        lines.append("outer loop")
        lines.extend(f"vertex {x * side_mm} {y * side_mm} {z * side_mm}" for x, y, z in corners)
        lines.extend(["endloop", "endfacet"])
    lines.append("endsolid cube")
    path.write_text("\n".join(lines) + "\n")
    return path


def _call(name: str, **args) -> dict:
    from kiln import server

    with rx.without_kiln_pro():
        return rx.call(server.mcp, name, args)


def _refused_as_missing(reply: dict, path: str) -> None:
    assert reply.get("success") is False, reply
    assert reply["error"]["code"] == "FILE_NOT_FOUND", reply
    said = reply["error"]["message"]
    assert f"`{path}`" in said and "couldn't find" in said and "nothing was checked" in said, reply
    assert "feedback" not in reply and "improved_prompt" not in reply, reply


@pytest.mark.parametrize("tool", [ANALYZE, IMPROVE])
def test_a_file_that_is_not_there_is_refused(tool, tmp_path):
    missing = str(tmp_path / "nope" / "cup.stl")
    _refused_as_missing(_call(tool, file_path=missing, original_prompt="a cup"), missing)


@pytest.mark.parametrize("tool", [ANALYZE, IMPROVE])
def test_a_folder_is_not_a_model_file(tool, tmp_path):
    _refused_as_missing(_call(tool, file_path=str(tmp_path), original_prompt="a cup"), str(tmp_path))


def test_a_missing_file_is_refused_whatever_else_was_measured(tmp_path):
    missing = str(tmp_path / "cup.stl")
    reply = _call(ANALYZE, file_path=missing, original_prompt="a cup", min_wall_thickness=0.5)
    _refused_as_missing(reply, missing)


def test_the_refusal_says_where_to_look_for_a_file_of_that_name(tmp_path):
    reply = _call(ANALYZE, file_path=str(tmp_path / "cup.stl"), original_prompt="a cup")
    assert "`cup.stl`" in reply.get("hint", ""), reply


def test_analyze_with_no_file_named_checks_nothing():
    reply = _call(ANALYZE, file_path="", original_prompt="a cup")
    assert reply.get("success") is False and reply["error"]["code"] == "FILE_NOT_FOUND", reply
    assert "nothing was checked" in reply["error"]["message"], reply


def test_improve_with_no_file_named_still_answers():
    reply = _call(IMPROVE, original_prompt="a cup", min_wall_thickness=0.5)
    assert reply.get("success") is True, reply
    assert reply["improved_prompt"]["constraints_added"], reply
    assert "not checked" not in reply["message"], reply


@pytest.mark.parametrize("tool", [ANALYZE, IMPROVE])
def test_a_real_model_is_answered(tool, tmp_path):
    reply = _call(tool, file_path=str(_cube(tmp_path / "cube.stl")), original_prompt="a cube")
    assert reply.get("success") is True, reply
    assert "not checked" not in reply["message"], reply


@pytest.mark.parametrize("tool", [ANALYZE, IMPROVE])
@pytest.mark.parametrize("name, content", [
    ("list.stl", b"this is a shopping list, not a model\n"),
    ("empty.stl", b""),
    ("part.3mf", b"PK\x03\x04 not an archive"),
])
def test_a_file_no_shape_is_read_from_is_said_to_be_unchecked(tool, name, content, tmp_path):
    path = tmp_path / name
    path.write_bytes(content)
    reply = _call(tool, file_path=str(path), original_prompt="a cup")
    assert reply.get("success") is True and "not checked" in reply["message"], reply
    assert f"`{name}`" in reply["message"] and "was not checked" in reply["message"], reply
    assert "No issues detected" not in reply["message"], reply
    # Nothing is said about a shape nobody read.
    assert reply.get("feedback", []) == [], reply
    if tool == IMPROVE:
        assert reply["improved_prompt"]["constraints_added"] == [], reply
        assert reply["improved_prompt"]["improved_prompt"] == "a cup", reply


def test_an_unread_shape_still_gets_the_measurements_judged(tmp_path):
    path = tmp_path / "list.stl"
    path.write_text("this is a shopping list, not a model\n")
    reply = _call(ANALYZE, file_path=str(path), original_prompt="a cup", min_wall_thickness=0.5)
    assert reply.get("success") is True and reply["feedback_count"] == 1, reply
    assert reply["feedback"][0]["feedback_type"] == "printability", reply
    assert "was not checked" in reply["message"] and "Found 1 feedback items." in reply["message"], reply
