"""A part with a mark on it is drawn on the stage like any other part.

The mark's faces are drawn in a darker tone so its words can be read.  That
tone is the caller's, not the file's, and the stage painter takes it as one
color per triangle; the part keeps the stage's backdrop, its bed from above
and no bed from below.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
trimesh = pytest.importorskip("trimesh")
pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from kiln import model_visualizer as mv  # noqa: E402
from kiln import stage_paint  # noqa: E402
from kiln.decoration_faces import load_mesh_triangles, mesh_sha256, sidecar_path_for  # noqa: E402
from kiln.stage_paint import try_paint_stage_views  # noqa: E402
from tests import _stage_stub  # noqa: E402

_BG = _stage_stub.background()
_ISO = {"isometric": (55.0, 0.0, 25.0)}
_SEL = [("isometric", "iso")]
_MARK = (58, 58, 62)
_BODY = (230, 230, 230)


@pytest.fixture(autouse=True)
def _stage_family_live(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("KILN_NO_STAGE_STILLS", raising=False)


@pytest.fixture(autouse=True)
def _stand_in_document(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    return _stage_stub.install(monkeypatch, tmp_path / "home")


@pytest.fixture()
def slab(tmp_path: Path) -> str:
    """A wide flat slab: its top fills most of the picture."""
    path = tmp_path / "slab.stl"
    trimesh.creation.box(extents=(80, 80, 6)).export(path)
    return str(path)


def _top_faces(stl: str) -> list[int]:
    faces = np.asarray(load_mesh_triangles(stl), dtype=float)
    top = faces[:, :, 2].min(axis=1) >= faces[:, :, 2].max() - 1e-6
    return [int(i) for i in np.flatnonzero(top)]


def _record_mark(stl: str, indices: list[int]) -> None:
    record = {
        "mesh_sha256": mesh_sha256(stl),
        "face_indices": indices,
        "triangle_count": len(load_mesh_triangles(stl)),
    }
    Path(sidecar_path_for(stl)).write_text(json.dumps(record), encoding="utf-8")


def _pixels(path: str) -> np.ndarray:
    return np.asarray(Image.open(path).convert("RGB"), float)


def _paint(stl: str, tmp_path: Path, **kw):
    return try_paint_stage_views(
        stl, _SEL, _ISO, output_dir=str(tmp_path / "out"), width=400, height=300, **kw
    )


def test_a_color_per_triangle_is_painted(slab, tmp_path):
    count = len(load_mesh_triangles(slab))
    dark_top = [_MARK if i in set(_top_faces(slab)) else _BODY for i in range(count)]

    plain = _pixels(_paint(slab, tmp_path / "a", color="#E6E6E6")[0]["path"])
    marked = _pixels(_paint(slab, tmp_path / "b", color="#E6E6E6", face_colors=dark_top)[0]["path"])

    center = (slice(120, 180), slice(170, 230))
    assert marked[center].mean() < plain[center].mean() - 60
    assert tuple(marked[2, 2]) == tuple(float(c) for c in _BG)


def test_colors_that_do_not_match_the_part_are_not_used(slab, tmp_path):
    plain = _pixels(_paint(slab, tmp_path / "a", color="#E6E6E6")[0]["path"])
    wrong = _pixels(_paint(slab, tmp_path / "b", color="#E6E6E6", face_colors=[_MARK] * 3)[0]["path"])
    assert np.array_equal(plain, wrong)


def test_a_painted_part_with_no_colors_still_declines(slab, tmp_path):
    assert _paint(slab, tmp_path, color="#E6E6E6", require_colors=True) is None
    count = len(load_mesh_triangles(slab))
    assert _paint(slab, tmp_path, color="#E6E6E6", require_colors=True, face_colors=[_BODY] * count)


def test_a_marked_part_is_drawn_by_the_stage(slab, tmp_path, monkeypatch):
    from kiln import stage_still

    monkeypatch.setattr(stage_still, "try_render_stage_views", lambda *a, **k: None)
    _record_mark(slab, _top_faces(slab))

    result = mv.visualize_model(
        slab, output_dir=str(tmp_path / "views"), width=400, height=300,
        angles=["isometric", "bottom"], color="#E6E6E6", share_link=False,
    )

    assert result["renderer"] == "stage_paint", result
    by_angle = {v["angle"]: _pixels(v["path"]) for v in result["views"]}
    for picture in by_angle.values():
        assert tuple(picture[2, 2]) == tuple(float(c) for c in _BG)
    # The marked top reads dark from above.
    assert by_angle["isometric"][120:180, 170:230].mean() < 120


def test_from_underneath_there_is_no_bed(slab, tmp_path):
    look = stage_paint._look()
    assert look is not None
    below = _pixels(try_paint_stage_views(
        slab, [("bottom", "underside")], {"bottom": (180.0, 0.0, 0.0)},
        output_dir=str(tmp_path / "below"), width=400, height=300, color="#E6E6E6",
    )[0]["path"])
    above = _pixels(_paint(slab, tmp_path / "above", color="#E6E6E6")[0]["path"])

    def backdrop_share(picture):
        return float((np.abs(picture - np.array(_BG, float)) <= 2).all(axis=2).mean())

    # From above the bed covers most of the backdrop; from below nothing but
    # the part stands on it.
    assert backdrop_share(below) > backdrop_share(above) + 0.2
