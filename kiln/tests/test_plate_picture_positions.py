"""A picture of a plate shows every piece where it sits on the plate.

Covers: the 3MF reader's plate-coordinates mode (build items, components,
units, mirrors, repeated objects, parts that do not print), the unchanged
file-coordinates mode, and the three picture makers that draw from it — every
Bambu preview slot, the still renderer and the SVG preview.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest

from kiln.threemf_parser import parse_colored_3mf

_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"

#: A 10 mm cube with its corner at the origin, faces wound outward.
_CUBE_VERTICES = [
    (0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0),
    (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10),
]
_CUBE_TRIANGLES = [
    (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
    (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
]

#: Where the three cubes of the fixture plate sit: (x, y) of each one's corner.
_PLACES = [(0.0, 0.0), (40.0, 0.0), (40.0, 40.0)]


def _cube_object(object_id: int, extra: str = "") -> str:
    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in _CUBE_VERTICES)
    triangles = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in _CUBE_TRIANGLES)
    return (
        f'<object id="{object_id}" type="model"{extra}><mesh><vertices>{vertices}</vertices>'
        f"<triangles>{triangles}</triangles></mesh></object>"
    )


def _model(resources: str, build: str, unit: str = "millimeter") -> str:
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="{unit}" xmlns="{_CORE}">'
        f"<resources>{resources}</resources><build>{build}</build></model>"
    )


def _three_cube_model(colored: bool = False) -> str:
    """One cube placed three ways: a plain item, a moved item, and a moved
    item holding a moved component."""
    palette = '<basematerials id="9"><base name="red" displaycolor="#FF0000"/></basematerials>' if colored else ""
    paint = ' pid="9" pindex="0"' if colored else ""
    resources = (
        palette + _cube_object(1, paint)
        + '<object id="2" type="model"><components>'
        '<component objectid="1" transform="1 0 0 0 1 0 0 0 1 0 40 0"/></components></object>'
    )
    build = (
        '<item objectid="1"/>'
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 40 0 0"/>'
        '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 40 0 0"/>'
    )
    return _model(resources, build)


def _write_3mf(path, model: str, extra: dict[str, str | bytes] | None = None) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", model)
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
    return str(path)


def _footprints(mesh) -> list[tuple[float, float, float, float]]:
    """(min x, max x, min y, max y) of each segment."""
    out = []
    for seg in mesh.segments:
        points = [v for t in mesh.triangles[seg.start:seg.start + seg.count] for v in (t.v0, t.v1, t.v2)]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        out.append((min(xs), max(xs), min(ys), max(ys)))
    return out


def _signed_volume(triangles) -> float:
    total = 0.0
    for t in triangles:
        (ax, ay, az), (bx, by, bz), (cx, cy, cz) = t.v0, t.v1, t.v2
        total += ax * (by * cz - bz * cy) - ay * (bx * cz - bz * cx) + az * (bx * cy - by * cx)
    return total / 6.0


def _blobs(png: bytes, is_model) -> int:
    """How many separate groups of model pixels *png* holds."""
    from PIL import Image

    img = Image.open(io.BytesIO(png)).convert("RGB")
    width, height = img.size
    pixels = img.load()
    todo = {(x, y) for x in range(width) for y in range(height) if is_model(pixels[x, y])}
    blobs = 0
    while todo:
        stack = [todo.pop()]
        size = 0
        while stack:
            x, y = stack.pop()
            size += 1
            for near in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if near in todo:
                    todo.remove(near)
                    stack.append(near)
        # A few stray edge pixels are not a piece.
        if size >= width * height / 2000:
            blobs += 1
    return blobs


def _is_red(rgb) -> bool:
    r, g, b = rgb
    return r > 80 and r > 2 * g and r > 2 * b


class TestPlateCoordinates:
    def test_each_placement_sits_where_its_transforms_put_it(self, tmp_path):
        mesh = parse_colored_3mf(_write_3mf(tmp_path / "p.3mf", _three_cube_model()), placed=True)
        assert _footprints(mesh) == [(x, x + 10.0, y, y + 10.0) for x, y in _PLACES]
        assert len(mesh.triangles) == 3 * len(_CUBE_TRIANGLES)

    def test_file_coordinates_stay_the_default_with_one_segment_per_object(self, tmp_path):
        mesh = parse_colored_3mf(_write_3mf(tmp_path / "p.3mf", _three_cube_model()))
        assert _footprints(mesh) == [(0.0, 10.0, 0.0, 10.0)]
        assert len(mesh.triangles) == len(_CUBE_TRIANGLES)

    def test_a_single_untransformed_piece_reads_the_same_both_ways(self, tmp_path):
        path = _write_3mf(tmp_path / "one.3mf", _model(_cube_object(1), '<item objectid="1"/>'))
        assert parse_colored_3mf(path, placed=True).triangles == parse_colored_3mf(path).triangles

    def test_model_units_become_millimeters(self, tmp_path):
        model = _model(_cube_object(1), '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 2 0 0"/>', unit="centimeter")
        mesh = parse_colored_3mf(_write_3mf(tmp_path / "cm.3mf", model), placed=True)
        assert _footprints(mesh) == [(20.0, 120.0, 0.0, 100.0)]

    def test_a_mirrored_piece_still_faces_outward(self, tmp_path):
        model = _model(_cube_object(1), '<item objectid="1" transform="-1 0 0 0 1 0 0 0 1 0 0 0"/>')
        mesh = parse_colored_3mf(_write_3mf(tmp_path / "m.3mf", model), placed=True)
        assert _footprints(mesh) == [(-10.0, 0.0, 0.0, 10.0)]
        assert _signed_volume(mesh.triangles) == pytest.approx(1000.0)

    def test_a_modifier_is_not_part_of_the_plate(self, tmp_path):
        resources = (
            _cube_object(1) + _cube_object(2)
            + '<object id="3" type="model"><components><component objectid="1"/>'
            '<component objectid="2" transform="1 0 0 0 1 0 0 0 1 50 0 0"/></components></object>'
        )
        settings = (
            '<config><object id="3"><part id="1" subtype="normal_part"/>'
            '<part id="2" subtype="modifier_part"/></object></config>'
        )
        path = _write_3mf(
            tmp_path / "mod.3mf", _model(resources, '<item objectid="3"/>'),
            {"Metadata/model_settings.config": settings},
        )
        assert _footprints(parse_colored_3mf(path, placed=True)) == [(0.0, 10.0, 0.0, 10.0)]


class TestPicturesShowEveryPiece:
    def _sliced(self, tmp_path) -> str:
        return _write_3mf(
            tmp_path / "plate.gcode.3mf", _three_cube_model(),
            {
                "Metadata/plate_1.gcode": "G1 X1 Y1 E1\n",
                "Metadata/plate_1.json": json.dumps({"filament_colors": ["#FF0000"]}),
            },
        )

    def test_every_bambu_preview_slot_shows_three_separate_pieces(self, tmp_path):
        from kiln.printers import bambu_3mf

        path = bambu_3mf.complete_bambu_archive(self._sliced(tmp_path))
        with zipfile.ZipFile(path) as zf:
            counts = {name: _blobs(zf.read(name), _is_red) for name in bambu_3mf._BAMBU_THUMBNAIL_SPECS}
        assert counts == dict.fromkeys(bambu_3mf._BAMBU_THUMBNAIL_SPECS, 3)

    def test_the_still_renderer_shows_three_separate_pieces(self, tmp_path):
        from kiln.model_visualizer import visualize_model

        path = _write_3mf(tmp_path / "plate.3mf", _three_cube_model(colored=True))
        result = visualize_model(
            path, output_dir=str(tmp_path / "views"), angles=["isometric", "top"],
            allow_stage=False, share_link=False,
        )
        assert result["renderer"] == "colored_mesh"
        counts = {}
        for view in result["views"]:
            with open(view["path"], "rb") as fh:
                counts[view["angle"]] = _blobs(fh.read(), _is_red)
        assert counts == {"isometric": 3, "top": 3}

    def test_the_svg_preview_draws_from_plate_coordinates(self, tmp_path):
        from kiln import preview

        triangles, _colors = preview._load_triangles(_write_3mf(tmp_path / "plate.3mf", _three_cube_model()))
        xs = [v[0] for t in triangles for v in t]
        ys = [v[1] for t in triangles for v in t]
        assert (min(xs), max(xs), min(ys), max(ys)) == (0.0, 50.0, 0.0, 50.0)
        assert len(triangles) == 3 * len(_CUBE_TRIANGLES)
