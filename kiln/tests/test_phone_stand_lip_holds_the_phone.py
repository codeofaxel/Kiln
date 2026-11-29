"""The phone stand's lip stands in front of the phone it holds.

A phone-sized body is leaned on the built stand's support at the stand's
own angle and let slide down until it stops.  The lip must then rise in
front of it, above the floor its bottom edge stands on, by the lip height
asked for, and the phone must not be able to slide forward off the stand.

The geometry half needs OpenSCAD.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

trimesh = pytest.importorskip("trimesh", reason="needs trimesh to read the stand")
np = pytest.importorskip("numpy")
m3d = pytest.importorskip("manifold3d", reason="needs manifold3d to place the phone")

import kiln  # noqa: E402

_TEMPLATES = Path(kiln.__file__).resolve().parent / "data" / "design_templates.json"
_PHONE_LENGTH = 160.0
_CORNER_RADIUS = 3.0
_TOLERANCE_MM = 0.2


def _openscad_available() -> bool:
    try:
        from kiln.generation.openscad import _find_openscad

        _find_openscad()
        return True
    except Exception:  # noqa: BLE001 - any failure to find it means "not here"
        return False


needs_openscad = pytest.mark.skipif(not _openscad_available(), reason="OpenSCAD not installed on this machine")


def _build(tmp_path: Path, overrides: dict) -> tuple[m3d.Manifold, dict]:
    from kiln.parametric import compile_scad_code, render_template_scad

    tpl = json.loads(_TEMPLATES.read_text(encoding="utf-8"))["phone_stand"]
    params = {k: v["default"] for k, v in tpl["parameters"].items()}
    params.update(overrides)
    stl = tmp_path / "stand.stl"
    compile_scad_code(render_template_scad(tpl, params), output_path=str(stl), timeout=300)
    mesh = trimesh.load(str(stl))
    stand = m3d.Manifold(
        m3d.Mesh(
            vert_properties=np.asarray(mesh.vertices, np.float32),
            tri_verts=np.asarray(mesh.faces, np.uint32),
        )
    )
    return stand, params


class _Phone:
    """A rounded phone body whose back leans at the stand's angle."""

    def __init__(self, stand: m3d.Manifold, width: float, thickness: float, angle_deg: float, x_centre: float):
        self.stand = stand
        a = math.radians(angle_deg)
        self.up = np.array([0.0, math.cos(a), math.sin(a)])  # along the phone's back, upward
        self.out = np.array([0.0, -math.sin(a), math.cos(a)])  # out of the screen
        self.x_centre = x_centre
        r = _CORNER_RADIUS
        corners = [
            m3d.Manifold.sphere(r, 16).translate((x, u, v))
            for x in (-width / 2 + r, width / 2 - r)
            for u in (r, _PHONE_LENGTH - r)
            for v in (r, thickness - r)
        ]
        self.body = m3d.Manifold.batch_hull(corners)

    def at(self, origin: np.ndarray) -> m3d.Manifold:
        u, n = self.up, self.out
        return self.body.transform(
            [[1, 0, 0, origin[0]], [0, u[1], n[1], origin[1]], [0, u[2], n[2], origin[2]]]
        )

    def hits(self, origin: np.ndarray) -> bool:
        return (self.at(origin) ^ self.stand).volume() > 1e-3

    def move_until_contact(self, origin: np.ndarray, direction: np.ndarray, far: float = 200.0) -> np.ndarray:
        lo, step = 0.0, 1.0
        while lo < far and not self.hits(origin + direction * (lo + step)):
            lo += step
        hi = lo + step
        while hi - lo > 0.02:
            mid = (lo + hi) / 2
            if self.hits(origin + direction * mid):
                hi = mid
            else:
                lo = mid
        return origin + direction * lo


def _seat_phone(stand: m3d.Manifold, params: dict) -> tuple[_Phone, np.ndarray]:
    """Lean the phone on the support, well above the lip, and let it slide down."""
    box = stand.bounding_box()
    phone = _Phone(
        stand,
        width=float(params["phone_width"]),
        thickness=float(params.get("phone_thickness", 11.0)),
        angle_deg=float(params["angle"]),
        x_centre=(box[0] + box[3]) / 2,
    )
    origin = np.array([phone.x_centre, 0.0, box[5] * 0.5]) + 60 * phone.out
    assert not phone.hits(origin)
    for _ in range(4):
        origin = phone.move_until_contact(origin, -phone.out)
        origin = phone.move_until_contact(origin, -phone.up)
    return phone, origin


def _measure(stand: m3d.Manifold, params: dict) -> dict:
    phone, origin = _seat_phone(stand, params)
    seated = phone.at(origin).bounding_box()
    front_y, rest_z = seated[1], seated[2]
    width = float(params["phone_width"])
    ahead = stand ^ m3d.Manifold.cube([width, 300, 300]).translate(
        [phone.x_centre - width / 2, front_y - 300, -100]
    )
    lip_top = ahead.bounding_box()[5] if ahead.volume() > 1e-6 else None
    slides_off = not any(
        phone.hits(origin + np.array([0.0, -s, 0.0])) for s in np.arange(0.5, 40.01, 1.0)
    )
    return {
        "rest_z": rest_z,
        "rise_in_front": None if lip_top is None else lip_top - rest_z,
        "slides_off": slides_off,
    }


@needs_openscad
class TestTheLipHoldsThePhone:
    @pytest.mark.parametrize(
        "overrides",
        [
            {},
            {"lip_height": 8},
            {"angle": 45, "phone_thickness": 16},
            {"angle": 80, "phone_thickness": 6},
        ],
        ids=["defaults", "lowest_lip", "shallow_thick", "steep_thin"],
    )
    def test_the_lip_rises_its_height_in_front_of_the_resting_phone(self, tmp_path, overrides):
        stand, params = _build(tmp_path, overrides)
        got = _measure(stand, params)
        floor = float(params["thickness"])
        assert got["rest_z"] == pytest.approx(floor, abs=_TOLERANCE_MM), got
        assert got["rise_in_front"] is not None, f"nothing stands in front of the phone: {got}"
        assert got["rise_in_front"] >= float(params["lip_height"]) - _TOLERANCE_MM, got
        assert not got["slides_off"], got

    def test_the_default_lip_rises_ten_millimetres(self, tmp_path):
        stand, params = _build(tmp_path, {})
        got = _measure(stand, params)
        assert got["rise_in_front"] is not None, got
        assert got["rise_in_front"] >= 10.0 - _TOLERANCE_MM, got
