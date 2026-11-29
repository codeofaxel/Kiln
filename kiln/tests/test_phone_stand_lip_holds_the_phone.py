"""The phone and tablet stands hold what they are made for.

A device-sized body is leaned on the built stand's support at the stand's
own angle and let slide down until it stops.  The lip must then rise in
front of it, above the floor its bottom edge stands on, by the lip height
asked for; the device must not be able to slide forward off the stand; and
the device's centre must sit inside the base, so the loaded stand cannot tip
over backwards.  The stand's own weight sits inside its base too, so the
device's centre being inside is enough for the pair.

The geometry half needs OpenSCAD.
"""

from __future__ import annotations

import itertools
import json
import math
from pathlib import Path

import pytest

trimesh = pytest.importorskip("trimesh", reason="needs trimesh to read the stand")
np = pytest.importorskip("numpy")
m3d = pytest.importorskip("manifold3d", reason="needs manifold3d to place the device")

import kiln  # noqa: E402

_TEMPLATES = Path(kiln.__file__).resolve().parent / "data" / "design_templates.json"
_CORNER_RADIUS = 3.0
_TOLERANCE_MM = 0.2

#: Per template: the parameter naming the device's thickness, the device's
#: width across the stand (clear of the side gussets), and its length up the support (a long phone in a
#: case; a 13-inch tablet in a case, in landscape).
_DEVICES = {
    "phone_stand": {"thickness_param": "phone_thickness", "width": lambda p: float(p["phone_width"]), "length": 165.0},
    "tablet_stand": {"thickness_param": "tablet_thickness", "width": lambda p: float(p["width"]) - 2 * float(p["thickness"]) - 2, "length": 220.0},
}


def _openscad_available() -> bool:
    try:
        from kiln.generation.openscad import _find_openscad

        _find_openscad()
        return True
    except Exception:  # noqa: BLE001 - any failure to find it means "not here"
        return False


needs_openscad = pytest.mark.skipif(not _openscad_available(), reason="OpenSCAD not installed on this machine")


def _template(name: str) -> dict:
    return json.loads(_TEMPLATES.read_text(encoding="utf-8"))[name]


def _build(tmp_path: Path, name: str, overrides: dict) -> tuple[m3d.Manifold, dict]:
    from kiln.parametric import compile_scad_code, render_template_scad

    tpl = _template(name)
    params = {k: v["default"] for k, v in tpl["parameters"].items()}
    params.update(overrides)
    stl = tmp_path / f"{name}_{abs(hash(json.dumps(params, sort_keys=True)))}.stl"
    compile_scad_code(render_template_scad(tpl, params), output_path=str(stl), timeout=300)
    mesh = trimesh.load(str(stl))
    stand = m3d.Manifold(
        m3d.Mesh(
            vert_properties=np.asarray(mesh.vertices, np.float32),
            tri_verts=np.asarray(mesh.faces, np.uint32),
        )
    )
    return stand, params


class _Device:
    """A rounded slab whose back leans at the stand's angle."""

    def __init__(self, stand: m3d.Manifold, width: float, length: float, thickness: float, angle_deg: float):
        self.stand = stand
        a = math.radians(angle_deg)
        self.up = np.array([0.0, math.cos(a), math.sin(a)])  # along the back, upward
        self.out = np.array([0.0, -math.sin(a), math.cos(a)])  # out of the screen
        box = stand.bounding_box()
        self.x_centre = (box[0] + box[3]) / 2
        self.width = width
        self.length = length
        self.thickness = thickness
        r = _CORNER_RADIUS
        corners = [
            m3d.Manifold.sphere(r, 16).translate((x, u, v))
            for x in (-width / 2 + r, width / 2 - r)
            for u in (r, length - r)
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

    def move_until_contact(self, origin: np.ndarray, direction: np.ndarray, far: float = 300.0) -> np.ndarray:
        lo, step = 0.0, 2.0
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


def _seat(stand: m3d.Manifold, name: str, params: dict) -> tuple[_Device, np.ndarray]:
    """Lean the device on the support, well above the lip, and let it slide down."""
    spec = _DEVICES[name]
    device = _Device(
        stand,
        width=spec["width"](params),
        length=spec["length"],
        thickness=float(params.get(spec["thickness_param"], 11.0)),
        angle_deg=float(params["angle"]),
    )
    above_lip = float(params["thickness"]) + float(params["lip_height"]) + 10
    origin = np.array([device.x_centre, 0.0, above_lip]) + 80 * device.out
    assert not device.hits(origin)
    for _ in range(3):
        origin = device.move_until_contact(origin, -device.out)
        origin = device.move_until_contact(origin, -device.up)
    return device, origin


def _measure(stand: m3d.Manifold, name: str, params: dict) -> dict:
    device, origin = _seat(stand, name, params)
    placed = device.at(origin)
    seated = placed.bounding_box()
    front_y, rest_z = seated[1], seated[2]
    ahead = stand ^ m3d.Manifold.cube([device.width, 400, 400]).translate(
        [device.x_centre - device.width / 2, front_y - 400, -100]
    )
    lip_top = ahead.bounding_box()[5] if ahead.volume() > 1e-6 else None
    slides_off = not any(
        device.hits(origin + np.array([0.0, -s, 0.0])) for s in np.arange(0.5, 40.01, 1.0)
    )
    box = stand.bounding_box()
    centre_y = float((origin + device.up * device.length / 2 + device.out * device.thickness / 2)[1])
    return {
        "rest_z": rest_z,
        "rise_in_front": None if lip_top is None else lip_top - rest_z,
        "slides_off": slides_off,
        "centre_y": centre_y,
        "base_y": (box[1], box[4]),
    }


@needs_openscad
class TestTheLipHoldsTheDevice:
    @pytest.mark.parametrize(
        ("name", "overrides"),
        [
            ("phone_stand", {}),
            ("phone_stand", {"lip_height": 8}),
            ("phone_stand", {"angle": 45, "phone_thickness": 16}),
            ("phone_stand", {"angle": 80, "phone_thickness": 6}),
            ("tablet_stand", {}),
            ("tablet_stand", {"lip_height": 8}),
            ("tablet_stand", {"angle": 50, "tablet_thickness": 25}),
            ("tablet_stand", {"angle": 85, "tablet_thickness": 6}),
        ],
        ids=[
            "phone_defaults",
            "phone_lowest_lip",
            "phone_shallow_thick",
            "phone_steep_thin",
            "tablet_defaults",
            "tablet_lowest_lip",
            "tablet_shallow_thick",
            "tablet_steep_thin",
        ],
    )
    def test_the_lip_rises_its_height_in_front_of_the_resting_device(self, tmp_path, name, overrides):
        stand, params = _build(tmp_path, name, overrides)
        got = _measure(stand, name, params)
        floor = float(params["thickness"])
        assert got["rest_z"] == pytest.approx(floor, abs=_TOLERANCE_MM), got
        assert got["rise_in_front"] is not None, f"nothing stands in front of the device: {got}"
        assert got["rise_in_front"] >= float(params["lip_height"]) - _TOLERANCE_MM, got
        assert not got["slides_off"], got

    def test_the_default_phone_lip_rises_ten_millimetres(self, tmp_path):
        stand, params = _build(tmp_path, "phone_stand", {})
        got = _measure(stand, "phone_stand", params)
        assert got["rise_in_front"] is not None, got
        assert got["rise_in_front"] >= 10.0 - _TOLERANCE_MM, got


def _corners(name: str) -> list[dict]:
    spec = _template(name)["parameters"]
    keys = ["base_depth", "angle", "thickness", "lip_height", _DEVICES[name]["thickness_param"]]
    return [
        dict(zip(keys, values))
        for values in itertools.product(*[(spec[k]["min"], spec[k]["max"]) for k in keys])
    ]


@needs_openscad
class TestTheLoadedStandStandsUp:
    @pytest.mark.parametrize("name", ["phone_stand", "tablet_stand"])
    def test_every_corner_keeps_the_device_centre_over_the_base(self, tmp_path, name):
        tipping = []
        for overrides in _corners(name):
            stand, params = _build(tmp_path, name, overrides)
            got = _measure(stand, name, params)
            if not got["base_y"][0] < got["centre_y"] < got["base_y"][1]:
                tipping.append((overrides, round(got["centre_y"], 1), got["base_y"]))
        assert not tipping, f"{len(tipping)} corners tip over backwards: {tipping}"

    @pytest.mark.parametrize(
        ("name", "overrides"),
        [("phone_stand", {"base_depth": 60, "angle": 45}), ("tablet_stand", {"base_depth": 60, "angle": 50})],
        ids=["phone", "tablet"],
    )
    def test_a_deepened_base_is_said(self, name, overrides):
        from kiln.generation.openscad import OpenSCADProvider
        from kiln.parametric import render_template_scad

        tpl = _template(name)
        params = {k: v["default"] for k, v in tpl["parameters"].items()}
        params.update(overrides)
        job = OpenSCADProvider().generate(render_template_scad(tpl, params), format="stl")
        assert job.status.value == "succeeded", job.error
        assert any("instead of 60 mm" in n for n in (job.notes or [])), job.notes
