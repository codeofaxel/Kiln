"""A colored file too large to send whole keeps its colors sharp and its skin
closed on the 3D stage.

Every reading here is a number taken from the payload itself, the arrays the
stage draws: triangles whose corners carry two colors, sides of triangles left
with no neighbor, how much of the skin is there, and how far the edge between
two colors moved.
"""

from __future__ import annotations

import base64
import zipfile
from pathlib import Path

import numpy as np
import pytest

trimesh = pytest.importorskip("trimesh")
pytest.importorskip("fast_simplification", reason="nothing is simplified without it")

from kiln import mesh_payload  # noqa: E402
from kiln.mesh_payload import mesh_to_viewer_payload  # noqa: E402

RED, WHITE = "#DE4343", "#FFFFFF"
_R = 30.0
_LIMIT = 5000


# ---------------------------------------------------------------------------
# Files, made here
# ---------------------------------------------------------------------------


def _ball(subdivisions: int = 5):
    """A 60 mm ball on the plate: 20,480 triangles, all about the same size."""
    ball = trimesh.creation.icosphere(subdivisions=subdivisions, radius=_R)
    ball.apply_translation((100.0, 100.0, _R))
    return ball


def _above_a_wave(ball) -> np.ndarray:
    """Which triangles lie above a wavy line around the ball."""
    c = ball.triangles_center - (100.0, 100.0, _R)
    return c[:, 2] > 5.0 * np.sin(6 * np.arctan2(c[:, 1], c[:, 0]))


def _painted(path: Path, mesh, colors) -> str:
    """One object, painted triangle by triangle."""
    from kiln.multicolor_3mf import compose_painted_3mf

    compose_painted_3mf([tuple(map(tuple, mesh.vertices[f])) for f in mesh.faces], list(colors), output_path=str(path))
    return str(path)


def _two_colors(path: Path, ball=None) -> str:
    ball = ball or _ball()
    return _painted(path, ball, [RED if up else WHITE for up in _above_a_wave(ball)])


def _sheet(mesh, which):
    part = trimesh.Trimesh(vertices=mesh.vertices, faces=mesh.faces[which], process=False)
    part.remove_unreferenced_vertices()
    return part


def _in_two_materials(path: Path, *, flat: bool = False) -> str:
    """One closed ball in two materials, as a modeling program writes it: a
    piece per material.  *flat*, no triangle shares a corner with another."""
    from trimesh.visual import TextureVisuals
    from trimesh.visual.material import PBRMaterial

    ball = _ball()
    up = _above_a_wave(ball)
    scene = trimesh.Scene()
    for name, which, rgb in (("top", up, (222, 67, 67, 255)), ("bottom", ~up, (255, 255, 255, 255))):
        part = _sheet(ball, which)
        part.apply_scale(0.001)
        if flat:
            part = _loose(part)
        part.visual = TextureVisuals(material=PBRMaterial(name=name, baseColorFactor=rgb))
        scene.add_geometry(part, geom_name=name, node_name=name)
    path.write_bytes(scene.export(file_type="glb", include_normals=flat))
    return str(path)


def _loose(mesh):
    """*mesh* with three corners of its own for every triangle, and flat
    normals, the way a flat-shaded model is exported."""
    corners = mesh.vertices[mesh.faces].reshape(-1, 3)
    return trimesh.Trimesh(
        vertices=corners, faces=np.arange(len(corners)).reshape(-1, 3),
        vertex_normals=np.repeat(mesh.face_normals, 3, axis=0), process=False,
    )


# ---------------------------------------------------------------------------
# What the stage would draw, in numbers
# ---------------------------------------------------------------------------


class _Skin:
    def __init__(self, payload: dict) -> None:
        assert payload["downgraded"] is False, payload.get("reason")
        self.payload = payload
        self.at = np.frombuffer(base64.b64decode(payload["positions"]), "<f4").reshape(-1, 3).astype(float)
        self.tri = np.frombuffer(base64.b64decode(payload["indices"]), "<u4").reshape(-1, 3).astype(np.int64)
        assert len(self.tri) == payload["counts"]["triangles"] and len(self.at) == payload["counts"]["vertices"]
        colors = payload.get("vertex_colors")
        self.color = np.frombuffer(base64.b64decode(colors), "<u4").astype(np.int64)[self.tri] if colors else None
        # Corners at the same place are the same point of the skin.
        _, self.spot = np.unique(self.at, axis=0, return_inverse=True)
        self.spot = self.spot.reshape(-1)[self.tri]

    @property
    def blended(self) -> int:
        """Triangles whose corners carry more than one color."""
        return int((self.color != self.color[:, :1]).any(axis=1).sum())

    @property
    def area(self) -> np.ndarray:
        a, b, c = (self.at[self.tri[:, i]] for i in range(3))
        return np.linalg.norm(np.cross(b - a, c - a), axis=1) / 2

    def _sides(self) -> tuple[np.ndarray, np.ndarray]:
        ends = np.sort(self.spot[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1)
        return ends, np.repeat(np.arange(len(self.tri)), 3)

    @property
    def open_sides(self) -> int:
        """Sides of triangles with no triangle on the other side: a gap."""
        ends, _ = self._sides()
        return int((np.unique(ends, axis=0, return_counts=True)[1] == 1).sum())

    def color_edge(self) -> tuple[np.ndarray, np.ndarray]:
        """Both ends of every stretch of edge between two colors."""
        ends, of = self._sides()
        order = np.lexsort((ends[:, 1], ends[:, 0]))
        ends, of = ends[order], of[order]
        meet = (ends[1:] == ends[:-1]).all(axis=1) & (self.color[of[1:], 0] != self.color[of[:-1], 0])
        first = np.zeros(self.spot.max() + 1, dtype=np.int64)
        first[self.spot.ravel()] = self.tri.ravel()
        a, b = ends[1:][meet].T
        return self.at[first[a]], self.at[first[b]]

    def share(self) -> dict[int, tuple[float, float]]:
        """Each color's share of the triangles and of the surface."""
        area = self.area
        return {
            int(c): (float((self.color[:, 0] == c).mean()), float(area[self.color[:, 0] == c].sum() / area.sum()))
            for c in np.unique(self.color)
        }


def _whole(path: str) -> _Skin:
    return _Skin(mesh_to_viewer_payload(path, max_triangles=10**9, max_bytes=10**12))


def _thinned(path: str, limit: int = _LIMIT, **kw) -> _Skin:
    skin = _Skin(mesh_to_viewer_payload(path, max_triangles=limit, **kw))
    assert skin.payload["decimated_from"] > limit
    return skin


def _is_sharp_closed_and_inside(skin: _Skin, limit: int = _LIMIT) -> None:
    """No blended triangle, no gap, and no more triangles than the limit."""
    assert {"blended": skin.blended, "open sides": skin.open_sides} == {"blended": 0, "open sides": 0}
    assert len(skin.tri) <= limit


def _how_far(points: np.ndarray, ends: tuple[np.ndarray, np.ndarray]) -> float:
    """The farthest any of *points* is from the line through *ends*."""
    a, along = ends[0], ends[1] - ends[0]
    worst = 0.0
    for p in points:
        t = np.clip(((p - a) * along).sum(axis=1) / (along * along).sum(axis=1), 0.0, 1.0)
        worst = max(worst, float(np.linalg.norm(p - (a + along * t[:, None]), axis=1).min()))
    return worst


# ---------------------------------------------------------------------------


class TestAPaintedFile:
    @pytest.fixture(scope="class")
    def both(self, tmp_path_factory) -> tuple[_Skin, _Skin]:
        path = _two_colors(tmp_path_factory.mktemp("painted") / "ball.3mf")
        return _whole(path), _thinned(path)

    def test_no_triangle_has_corners_of_two_colors(self, both):
        whole, thinned = both
        assert whole.blended == 0
        assert thinned.blended == 0

    def test_the_limit_is_used_and_never_passed(self, both):
        assert 0.97 * _LIMIT <= len(both[1].tri) <= _LIMIT

    def test_no_gap_opens_along_the_color_edge_or_anywhere_else(self, both):
        whole, thinned = both
        assert whole.open_sides == 0
        assert thinned.open_sides == 0

    def test_all_of_the_skin_is_there(self, both):
        whole, thinned = both
        assert thinned.area.sum() == pytest.approx(whole.area.sum(), rel=0.005)

    def test_the_color_edge_stays_where_the_file_has_it(self, both):
        whole, thinned = both
        a, b = whole.color_edge()
        moved = _how_far(np.concatenate([a, (a + b) / 2]), thinned.color_edge())
        assert moved < 0.1, f"the edge moved {moved:.3f} mm on a 60 mm ball"

    def test_each_color_keeps_its_share_of_the_triangles(self, both):
        """Within 3 in 100 of its share of the surface, on a ball whose
        triangles are all about the same size."""
        share = both[1].share()
        assert len(share) == 2
        for color, (triangles, surface) in share.items():
            assert abs(triangles - surface) < 0.03, (hex(color), triangles, surface)


class TestManyColorsAndFewTriangles:
    def test_twenty_four_colors(self, tmp_path):
        ball = _ball()
        c = ball.triangles_center - (100.0, 100.0, _R)
        slice_of = ((np.arctan2(c[:, 1], c[:, 0]) + np.pi) / (2 * np.pi) * 24).astype(int).clip(0, 23)
        path = _painted(tmp_path / "slices.3mf", ball, [f"#{10 * i + 5:02X}{250 - 10 * i:02X}40" for i in slice_of])
        thinned = _thinned(path)
        assert len(thinned.share()) == 24
        _is_sharp_closed_and_inside(thinned)

    @pytest.mark.parametrize("triangles", [1, 5])
    def test_a_color_of_a_few_triangles_is_still_there(self, triangles, tmp_path):
        ball = _ball()
        near = np.argsort(np.linalg.norm(ball.triangles_center - ball.triangles_center[1234], axis=1))[:triangles]
        colors = np.full(len(ball.faces), WHITE)
        colors[near] = RED
        path = _painted(tmp_path / "patch.3mf", ball, colors)
        whole, thinned = _whole(path), _thinned(path)
        _is_sharp_closed_and_inside(thinned)
        small = min(whole.share(), key=lambda c: whole.share()[c][1])
        assert thinned.share()[small][1] == pytest.approx(whole.share()[small][1], rel=0.25)

    @pytest.mark.parametrize("pattern", ["every triangle by chance", "a color around every other corner"])
    def test_a_pattern_too_fine_to_keep_whole_still_fits(self, pattern, tmp_path):
        """More color edge than the limit has triangles for: the pattern gets
        coarser, and stays sharp, closed and inside the limit."""
        ball = _ball()
        if pattern == "every triangle by chance":
            pick = np.random.default_rng(7).integers(0, 4, len(ball.faces))
        else:
            pick = np.zeros(len(ball.faces), dtype=int)
            taken = np.zeros(len(ball.vertices), dtype=bool)
            for corner, around in enumerate(ball.vertex_faces):
                around = around[around >= 0]
                if not taken[ball.faces[around]].any():
                    taken[ball.faces[around]] = True
                    pick[around] = 1 + corner % 3
        path = _painted(tmp_path / "fine.3mf", ball, np.array([RED, WHITE, "#204080", "#30A050"])[pick])
        thinned = _thinned(path)
        assert len(thinned.share()) == 4
        _is_sharp_closed_and_inside(thinned)


class TestOneShapeInTwoMaterials:
    """A colored model whose colors are materials is written as one open sheet
    per material; the two share a border, and it stays shared."""

    @pytest.mark.parametrize("flat", [False, True], ids=["smooth", "flat"])
    def test_a_glb_stays_closed_and_named(self, flat, tmp_path):
        path = _in_two_materials(tmp_path / "ball.glb", flat=flat)
        whole, thinned = _whole(path), _thinned(path)
        assert whole.open_sides == 0
        _is_sharp_closed_and_inside(thinned)
        assert thinned.area.sum() == pytest.approx(whole.area.sum(), rel=0.005)
        bodies = thinned.payload["bodies"]
        assert {b["name"] for b in bodies} == {"top", "bottom"}
        at = 0
        for body in bodies:
            assert body["start"] == at
            at += body["count"]
            assert len(np.unique(thinned.color[body["start"]:at])) == 1, "a part keeps to its own color"
        assert at == len(thinned.tri)

    def test_an_obj_with_its_materials_stays_closed(self, tmp_path):
        ball = _ball()
        up = _above_a_wave(ball)
        (tmp_path / "ball.mtl").write_text("newmtl red\nKd 0.87 0.26 0.26\nnewmtl white\nKd 1 1 1\n")
        lines = ["mtllib ball.mtl"] + ["v %.6f %.6f %.6f" % tuple(v) for v in ball.vertices]
        for name, which in (("red", up), ("white", ~up)):
            lines += [f"usemtl {name}"] + ["f %d %d %d" % tuple(f + 1) for f in ball.faces[which]]
        (tmp_path / "ball.obj").write_text("\n".join(lines) + "\n")
        thinned = _thinned(str(tmp_path / "ball.obj"))
        assert len(thinned.share()) == 2
        _is_sharp_closed_and_inside(thinned)


class TestSeveralObjects:
    def _two_painted(self, path: Path, *, shells: bool = False) -> str:
        """Two balls side by side in one file, each painted in both colors.
        *shells*, each is a red ball with a white one a hair inside it."""
        ball = _ball(4)
        if shells:
            inner = _ball(4)
            inner.apply_translation((-100.0, -100.0, -_R))
            inner.apply_scale(0.998)
            inner.apply_translation((100.0, 100.0, _R))
            count = len(ball.faces)
            ball = trimesh.util.concatenate([ball, inner])
        c = ball.triangles_center - (100.0, 100.0, _R)

        def _object(i: int, name: str, move: float, red) -> str:
            v = "".join(f'<vertex x="{x + move:.6f}" y="{y:.6f}" z="{z:.6f}"/>' for x, y, z in ball.vertices)
            t = "".join(
                f'<triangle v1="{a}" v2="{b}" v3="{d}" pid="9" p1="{0 if r else 1}"/>'
                for (a, b, d), r in zip(ball.faces, red, strict=True)
            )
            return f'<object id="{i}" type="model" name="{name}"><mesh><vertices>{v}</vertices><triangles>{t}</triangles></mesh></object>'

        model = (
            '<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" '
            'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
            'xmlns:m="http://schemas.microsoft.com/3dmanufacturing/material/2015/02"><resources>'
            f'<m:colorgroup id="9"><m:color color="{RED}"/><m:color color="{WHITE}"/></m:colorgroup>'
            + _object(1, "left", 0.0, np.arange(len(c)) < count if shells else c[:, 2] > 0)
            + _object(2, "right", 70.0, np.arange(len(c)) < count if shells else c[:, 0] > 0)
            + '</resources><build><item objectid="1"/><item objectid="2"/></build></model>'
        )
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("3D/3dmodel.model", model)
        return str(path)

    @pytest.mark.parametrize("shells", [False, True], ids=["colors that meet", "colors a hair apart"])
    def test_each_painted_object_stays_whole_named_and_sharp(self, shells, tmp_path):
        path = self._two_painted(tmp_path / "pair.3mf", shells=shells)
        whole, thinned = _whole(path), _thinned(path, 3000)
        assert whole.open_sides == 0
        _is_sharp_closed_and_inside(thinned, 3000)
        assert [b["name"] for b in thinned.payload["bodies"]] == [b["name"] for b in whole.payload["bodies"]]
        assert sum(b["count"] for b in thinned.payload["bodies"]) == len(thinned.tri)

    def _touching(self, path: Path) -> str:
        """Two closed blocks, one color each, standing face to face."""
        from trimesh.visual import TextureVisuals
        from trimesh.visual.material import PBRMaterial

        scene = trimesh.Scene()
        for name, x, rgb in (("left", 0.0, (222, 67, 67, 255)), ("right", 20.0, (255, 255, 255, 255))):
            block = trimesh.creation.box((20.0, 20.0, 20.0))
            for _ in range(5):
                block = block.subdivide()
            block.apply_translation((x, 0.0, 0.0))
            block.apply_scale(0.001)
            block.visual = TextureVisuals(material=PBRMaterial(name=name, baseColorFactor=rgb))
            scene.add_geometry(block, geom_name=name, node_name=name)
        path.write_bytes(scene.export(file_type="glb"))
        return str(path)

    def test_closed_parts_that_touch_are_still_simplified_one_at_a_time(self, tmp_path, monkeypatch):
        path = self._touching(tmp_path / "blocks.glb")
        now = mesh_to_viewer_payload(path, max_triangles=_LIMIT)
        monkeypatch.setattr(mesh_payload, "_simplify_in_color", lambda *a, **k: None)
        assert now == mesh_to_viewer_payload(path, max_triangles=_LIMIT)
        assert _Skin(now).blended == 0 and len(now["bodies"]) == 2

    def test_too_many_small_parts_to_go_one_at_a_time_keep_their_colors(self, tmp_path, monkeypatch):
        """With room for only a few triangles each, touching parts are
        simplified together, and still no color crosses into the next."""
        path = self._touching(tmp_path / "blocks.glb")
        monkeypatch.setattr(mesh_payload, "_simplify_bodies", lambda *a, **k: None)
        thinned = _thinned(path)
        assert thinned.blended == 0 and len(thinned.share()) == 2

    @pytest.mark.parametrize("shape", ["one ball in two sheets", "two closed blocks"])
    def test_a_callers_own_runs_keep_their_colors_and_are_found_again(self, shape, tmp_path):
        path = (_in_two_materials if shape.startswith("one") else self._touching)(tmp_path / "file.glb")
        whole = _whole(path)
        runs = [(b["start"], b["count"]) for b in whole.payload["bodies"]]
        thinned = _thinned(path, keep_runs=runs)
        _is_sharp_closed_and_inside(thinned)
        assert "bodies" not in thinned.payload
        at = 0
        for (first, count), row in zip(runs, thinned.payload["kept_runs"], strict=True):
            assert row[:3] == [first, count, at]
            at += row[3]
            was, now = np.unique(whole.color[first:first + count]), np.unique(thinned.color[row[2]:at])
            assert was.tolist() == now.tolist()
        assert at == len(thinned.tri)


class TestWhatDoesNotChange:
    def _straight_through(self, path: str, limit: int) -> tuple[bytes, bytes]:
        """The file handed to the simplifier with nothing in between."""
        less = trimesh.load(path).simplify_quadric_decimation(face_count=limit)
        at = np.asarray(less.vertices, dtype=np.float32)
        shown = np.stack([at[:, 0], at[:, 2], -at[:, 1]], axis=1)
        return shown.tobytes(), np.asarray(less.faces, dtype="<u4").tobytes()

    def test_a_file_of_no_color_is_simplified_as_it_always_was(self, tmp_path):
        path = str(tmp_path / "ball.stl")
        _ball().export(path)
        got = mesh_to_viewer_payload(path, max_triangles=_LIMIT)
        assert (base64.b64decode(got["positions"]), base64.b64decode(got["indices"])) == self._straight_through(path, _LIMIT)
        assert "vertex_colors" not in got

    def test_several_objects_of_no_color_are_simplified_as_they_always_were(self, tmp_path, monkeypatch):
        scene = trimesh.Scene()
        for name, x in (("a", 0.0), ("b", 0.07)):
            ball = _ball(4)
            ball.apply_scale(0.001)
            ball.apply_translation((x, 0.0, 0.0))
            scene.add_geometry(ball, geom_name=name, node_name=name)
        path = tmp_path / "pair.glb"
        path.write_bytes(scene.export(file_type="glb"))
        now = mesh_to_viewer_payload(path, max_triangles=3000)
        assert now["decimated_from"] == 10240 and len(now["bodies"]) == 2
        monkeypatch.setattr(mesh_payload, "_corners_shared", lambda mesh: mesh)
        assert now == mesh_to_viewer_payload(path, max_triangles=3000)

    def test_a_file_of_one_color_is_simplified_as_a_file_of_none(self, tmp_path):
        from trimesh.visual import TextureVisuals
        from trimesh.visual.material import PBRMaterial

        plain, red = _ball(), _ball()
        plain.apply_scale(0.001)
        red.apply_scale(0.001)
        red.visual = TextureVisuals(material=PBRMaterial(name="red", baseColorFactor=(222, 67, 67, 255)))
        (tmp_path / "plain.glb").write_bytes(trimesh.Scene([plain]).export(file_type="glb"))
        (tmp_path / "red.glb").write_bytes(trimesh.Scene([red]).export(file_type="glb"))
        a = mesh_to_viewer_payload(tmp_path / "plain.glb", max_triangles=_LIMIT)
        b = mesh_to_viewer_payload(tmp_path / "red.glb", max_triangles=_LIMIT)
        assert (a["positions"], a["indices"]) == (b["positions"], b["indices"])
        assert len(_Skin(b).share()) == 1

    def test_a_painted_file_under_the_limit_is_sent_as_it_is(self, tmp_path, monkeypatch):
        def _never(*a, **k):
            raise AssertionError("a file that fits is not simplified")

        path = _two_colors(tmp_path / "ball.3mf", _ball(3))
        monkeypatch.setattr(mesh_payload, "_simplify_in_color", _never)
        monkeypatch.setattr(mesh_payload, "_corners_shared", _never)
        skin = _Skin(mesh_to_viewer_payload(path))
        assert "decimated_from" not in skin.payload and len(skin.tri) == 1280
        assert skin.payload["counts"]["vertices"] == 3 * 1280

    def test_a_file_that_blends_its_own_colors_is_left_to_blend(self, tmp_path):
        ball = _ball()
        shade = np.clip(ball.vertices[:, 2] * 4, 0, 255).astype(np.uint8)
        ball.visual = trimesh.visual.ColorVisuals(
            ball, vertex_colors=np.stack([shade, shade, shade, np.full_like(shade, 255)], axis=1),
        )
        rgba = np.asarray(ball.visual.vertex_colors, dtype=np.uint8)
        assert mesh_payload._simplify_in_color(ball, None, _LIMIT, rgba) is None
        path = tmp_path / "scan.ply"
        ball.export(str(path))
        assert _thinned(str(path)).blended > 0


class TestTrianglesThatShareNoCorners:
    def test_a_flat_shaded_model_keeps_all_of_its_skin(self, tmp_path):
        """A flat-shaded export gives every triangle corners of its own."""
        ball = _ball()
        ball.apply_scale(0.001)
        path = tmp_path / "flat.glb"
        path.write_bytes(trimesh.Scene([_loose(ball)]).export(file_type="glb", include_normals=True))
        whole, thinned = _whole(str(path)), _thinned(str(path))
        assert whole.payload["counts"]["vertices"] == 3 * len(whole.tri)
        assert thinned.open_sides == 0
        assert thinned.area.sum() == pytest.approx(whole.area.sum(), rel=0.005)
