"""A file of several objects names them on the stage, each its own run of
the triangles shown, with its own color, whether or not the file had to be
simplified to fit."""

from __future__ import annotations

import base64
from pathlib import Path

import numpy as np
import pytest

trimesh = pytest.importorskip("trimesh")

from kiln.mesh_frame import linear_to_display  # noqa: E402
from kiln.mesh_payload import mesh_to_viewer_payload  # noqa: E402

_RED = (200, 30, 30, 255)
_BLUE = (30, 30, 200, 255)


def _shown(color: tuple[int, int, int, int]) -> tuple[int, ...]:
    """A file's *color* as the stage draws it: a glTF file holds linear light."""
    return (*(int(v) for v in linear_to_display(np.array(color[:3]) / 255.0)), color[3])


def _two_object_file(tmp_path: Path, *, subdivisions: int = 1, names=("shell", "core")) -> Path:
    outer = trimesh.creation.icosphere(subdivisions=subdivisions, radius=20.0)
    inner = trimesh.creation.icosphere(subdivisions=subdivisions, radius=8.0)
    inner.apply_translation((40.0, 0.0, 0.0))
    outer.visual.vertex_colors = np.tile(np.array(_RED, np.uint8), (len(outer.vertices), 1))
    inner.visual.vertex_colors = np.tile(np.array(_BLUE, np.uint8), (len(inner.vertices), 1))
    scene = trimesh.Scene()
    scene.add_geometry(outer, geom_name=names[0], node_name=names[0])
    scene.add_geometry(inner, geom_name=names[1], node_name=names[1])
    path = tmp_path / "two.glb"
    path.write_bytes(scene.export(file_type="glb"))
    return path


def _colors_of(payload: dict, body: dict) -> set[tuple[int, ...]]:
    indices = np.frombuffer(base64.b64decode(payload["indices"]), dtype="<u4").reshape(-1, 3)
    colors = np.frombuffer(base64.b64decode(payload["vertex_colors"]), dtype=np.uint8).reshape(-1, 4)
    own = np.unique(indices[body["start"]:body["start"] + body["count"]])
    return {tuple(int(v) for v in row) for row in colors[own]}


def _covers(payload: dict) -> bool:
    at = 0
    for body in payload["bodies"]:
        if body["start"] != at or body["count"] < 1:
            return False
        at += body["count"]
    return at == payload["counts"]["triangles"]


def test_each_object_of_a_file_is_named_over_its_own_triangles(tmp_path):
    payload = mesh_to_viewer_payload(_two_object_file(tmp_path))
    assert "decimated_from" not in payload
    named = {b["name"]: b for b in payload["bodies"]}
    assert sorted(named) == ["core", "shell"]
    assert [b["body_id"] for b in payload["bodies"]] == [0, 1]
    assert _covers(payload)
    assert _colors_of(payload, named["shell"]) == {_shown(_RED)}
    assert _colors_of(payload, named["core"]) == {_shown(_BLUE)}


def test_a_file_simplified_to_fit_keeps_its_objects_apart_and_their_colors(tmp_path):
    pytest.importorskip("fast_simplification")
    pytest.importorskip("scipy")
    path = _two_object_file(tmp_path, subdivisions=4)
    whole = mesh_to_viewer_payload(path)["counts"]["triangles"]
    payload = mesh_to_viewer_payload(path, max_triangles=1500)
    assert payload["decimated_from"] == whole
    assert payload["counts"]["triangles"] <= 1500
    named = {b["name"]: b for b in payload["bodies"]}
    assert sorted(named) == ["core", "shell"]
    assert _covers(payload)
    # Every vertex an object's triangles use is that object's color: nothing
    # of its neighbor's bled across.
    assert _colors_of(payload, named["shell"]) == {_shown(_RED)}
    assert _colors_of(payload, named["core"]) == {_shown(_BLUE)}
    assert "kept_runs" not in payload


def test_a_file_of_one_object_names_no_objects(tmp_path):
    path = tmp_path / "one.stl"
    trimesh.creation.box(extents=(10.0, 10.0, 10.0)).export(str(path))
    assert "bodies" not in mesh_to_viewer_payload(path)


def test_an_object_with_no_name_of_its_own_is_still_named(tmp_path):
    payload = mesh_to_viewer_payload(_two_object_file(tmp_path, names=("  ", "core")))
    names = [b["name"] for b in payload["bodies"]]
    assert all(name.strip() for name in names), names


def test_a_callers_own_runs_stay_the_callers(tmp_path):
    pytest.importorskip("fast_simplification")
    a = trimesh.creation.icosphere(subdivisions=4, radius=20.0)
    b = trimesh.creation.icosphere(subdivisions=4, radius=8.0)
    b.apply_translation((40.0, 0.0, 0.0))
    path = tmp_path / "plain.stl"
    trimesh.util.concatenate([a, b]).export(str(path))
    runs = [(0, len(a.faces)), (len(a.faces), len(b.faces))]
    payload = mesh_to_viewer_payload(path, max_triangles=1500, keep_runs=runs)
    assert len(payload["kept_runs"]) == 2
    assert "bodies" not in payload
