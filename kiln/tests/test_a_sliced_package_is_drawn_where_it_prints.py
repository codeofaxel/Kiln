"""A sliced package made of several parts is drawn where each part prints.

The package is the shape Bambu Studio writes: one object made of four parts,
each part a block kept in a sub-model around its own origin and placed by its
component's transform: a 20 x 10 x 3 mm bottom, a middle, and two 10 x 10 x 3
mm tops side by side.  Every door that draws it reads the same block, 20 x 10 x
9 mm: the stage's payload through the registered door, the link door's bytes,
the color reader the pictures draw from, the still pictures, and the framing of
an uncolored several-piece file.  The top picture shows a rectangle square.
"""

from __future__ import annotations

import base64
import json
import zipfile
from pathlib import Path

import pytest

from kiln import local_stage, monitor_twin, preview_evidence, stage_cache
from kiln.threemf_parser import parse_colored_3mf

_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
_PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"

#: (part id, name, x of its center, z of its center, filament)
PARTS = (
    (1, "bottom", 110.0, 1.5, 1),
    (2, "middle", 110.0, 4.5, 2),
    (3, "left", 105.0, 7.5, 1),
    (4, "right", 115.0, 7.5, 2),
)


def box_object(object_id: int, half_x: float) -> str:
    """A block 2*half_x x 10 x 3 mm around its own origin, faces outward."""
    xs, ys, zs = (-half_x, half_x), (-5.0, 5.0), (-1.5, 1.5)
    corners = [(x, y, z) for z in zs for y in ys for x in xs]
    faces = [
        (0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6), (0, 1, 5), (0, 5, 4),
        (1, 3, 7), (1, 7, 5), (3, 2, 6), (3, 6, 7), (2, 0, 4), (2, 4, 6),
    ]
    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in corners)
    triangles = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
    return (
        f'<object id="{object_id}" type="model"><mesh><vertices>{vertices}</vertices>'
        f"<triangles>{triangles}</triangles></mesh></object>"
    )


def package(path: Path, *, filaments: tuple[int, ...] | None = None) -> str:
    """The Bambu Studio-shaped sliced package, written to *path*."""
    numbers = filaments or tuple(p[4] for p in PARTS)
    sub = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{_CORE}"><resources>'
        + "".join(box_object(pid, 10.0 if pid <= 2 else 5.0) for pid, *_ in PARTS)
        + "</resources><build/></model>"
    )
    components = "".join(
        f'<component p:path="/3D/Objects/object_1.model" objectid="{pid}" '
        f'transform="1 0 0 0 1 0 0 0 1 {x} 100 {z}"/>'
        for pid, _name, x, z, _f in PARTS
    )
    root = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{_CORE}" '
        f'xmlns:p="{_PROD}" requiredextensions="p"><resources><object id="5" type="model">'
        f"<components>{components}</components></object></resources>"
        '<build><item objectid="5" transform="1 0 0 0 1 0 0 0 1 0 0 0" printable="1"/></build></model>'
    )
    parts = "".join(
        f'<part id="{pid}" subtype="normal_part"><metadata key="name" value="{name}"/>'
        f'<metadata key="extruder" value="{n}"/></part>'
        for (pid, name, *_), n in zip(PARTS, numbers, strict=True)
    )
    settings = (
        '<?xml version="1.0" encoding="UTF-8"?><config><object id="5">'
        '<metadata key="name" value="bottom"/><metadata key="extruder" value="1"/>'
        f"{parts}</object></config>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr("3D/3dmodel.model", root)
        zf.writestr("3D/Objects/object_1.model", sub)
        zf.writestr("Metadata/model_settings.config", settings)
        zf.writestr(
            "Metadata/project_settings.config",
            json.dumps({"filament_colour": ["#DE4343", "#161616"], "filament_type": ["PLA", "PLA"]}),  # spelling-ok: slicer key
        )
        zf.writestr("Metadata/plate_1.gcode", "; HEADER_BLOCK_START\n; HEADER_BLOCK_END\nG1 Z0.2\nG1 X1 E1\n")
    return str(path)


_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?><Types '
    'xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>'
)
_RELS = (
    '<?xml version="1.0" encoding="UTF-8"?><Relationships '
    'xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>'
)


def region_of(x: float, z: float) -> str:
    """Which of the four parts a point inside the block belongs to."""
    if z < 3.0:
        return "bottom"
    if z < 6.0:
        return "middle"
    return "left" if x < 110.0 else "right"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(local_stage._OPT_OUT_ENV, raising=False)
    twin = tmp_path / "twin"
    monkeypatch.setattr(monitor_twin, "_TWIN_DIR", twin)
    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", twin / "slices.json")
    monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", twin / "active.json")
    monkeypatch.setattr(
        "kiln.auth_session.resolve_api_bearer",
        lambda *a, **k: type("B", (), {"token": "", "state": "signed_out"})(),
    )
    local_stage._reset_for_tests()
    stage_cache._reset_for_tests()
    preview_evidence._reset_for_tests()
    yield
    local_stage._reset_for_tests()
    stage_cache._reset_for_tests()
    preview_evidence._reset_for_tests()


def rows_of_the_part(png: str) -> list[tuple[int, int]]:
    """(first, last) column of the part in each row that shows it."""
    from PIL import Image

    with Image.open(png) as picture:
        rgb = picture.convert("RGB")
        width, height = rgb.size
        data = list(rgb.get_flattened_data() if hasattr(rgb, "get_flattened_data") else rgb.getdata())
    rows = []
    for y in range(height):
        # The background shades from top to bottom: each row is judged against its own edge.
        background = data[y * width + 1]
        xs = [
            x for x in range(width)
            if sum(abs(a - b) for a, b in zip(data[y * width + x], background, strict=True)) > 60
        ]
        if xs:
            rows.append((min(xs), max(xs)))
    return rows


class TestTheColorReaderPlacesEveryPart:
    def test_the_parts_stand_where_they_print(self, tmp_path):
        mesh = parse_colored_3mf(package(tmp_path / "p.gcode.3mf"), placed=True)
        boxes = []
        for seg in mesh.segments:
            points = [v for t in mesh.triangles[seg.start:seg.start + seg.count] for v in (t.v0, t.v1, t.v2)]
            boxes.append([
                min(p[0] for p in points), max(p[0] for p in points),
                min(p[2] for p in points), max(p[2] for p in points),
            ])
        # One segment per part, in the order the object places them.
        assert boxes == [
            [100.0, 120.0, 0.0, 3.0],
            [100.0, 120.0, 3.0, 6.0],
            [100.0, 110.0, 6.0, 9.0],
            [110.0, 120.0, 6.0, 9.0],
        ]

    def test_file_coordinates_stay_for_callers_that_ask_for_them(self, tmp_path):
        mesh = parse_colored_3mf(package(tmp_path / "p.gcode.3mf"))
        zs = {round(v[2], 3) for t in mesh.triangles for v in (t.v0, t.v1, t.v2)}
        assert zs == {-1.5, 1.5}


class TestEveryDoorDrawsTheBlock:
    def test_the_stage_payload_through_the_registered_door(self, tmp_path):
        import numpy as np

        from tests.test_an_existing_file_on_the_stage import _panel_fetches, _show

        path = package(tmp_path / "p.gcode.3mf")
        sc = _show(path)
        assert sc["stage_mesh_path"] == path
        payload = _panel_fetches(sc)
        assert [round(v, 3) for v in payload["bbox"]["size"]] == [20.0, 10.0, 9.0]
        pos = np.frombuffer(base64.b64decode(payload["positions"]), dtype="<f4").reshape(-1, 3)
        # Viewer space is y up: the file's heights are the payload's y.
        heights = sorted({round(float(v) - float(pos[:, 1].min()), 3) for v in pos[:, 1]})
        assert heights == [0.0, 3.0, 6.0, 9.0]

    def test_the_link_door_hands_over_the_file_itself(self, tmp_path):
        from kiln.stage_link import _bytes_to_send

        path = Path(package(tmp_path / "p.gcode.3mf"))
        with _bytes_to_send(path) as sent:
            assert sent == (path, path.name)


class TestTheOpenScadPicture:
    def _plate(self, tmp_path: Path) -> str:
        """Two plain blocks placed far from the origin, with no color."""
        model = (
            f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{_CORE}"><resources>'
            + box_object(1, 5.0)
            + '</resources><build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 100 1.5"/>'
            '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 130 100 1.5"/></build></model>'
        )
        path = tmp_path / "plate.3mf"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
            zf.writestr("_rels/.rels", _RELS)
            zf.writestr("3D/3dmodel.model", model)
        return str(path)

    def test_the_camera_frames_the_placed_pieces(self, tmp_path):
        from kiln.model_visualizer import _get_bounding_box, _make_scad_wrapper

        wrapper = _make_scad_wrapper(self._plate(tmp_path))
        try:
            box = _get_bounding_box(wrapper)
        finally:
            Path(wrapper).unlink()
        assert (round(box.center_x, 3), round(box.center_y, 3), round(box.center_z, 3)) == (115.0, 100.0, 1.5)
        assert (round(box.dx, 3), round(box.dy, 3), round(box.dz, 3)) == (40.0, 10.0, 3.0)

    def test_the_pieces_fill_the_picture(self, tmp_path):
        pytest.importorskip("PIL")
        from kiln.model_visualizer import _find_openscad, visualize_model

        try:
            _find_openscad()
        except FileNotFoundError:
            pytest.skip("no OpenSCAD on this computer")
        out = visualize_model(
            self._plate(tmp_path), angles=["isometric"], allow_stage=False, share_link=False,
            output_dir=str(tmp_path / "pics"),
        )
        assert out["success"] and out["renderer"] == "openscad", out
        rows = rows_of_the_part(out["views"][0]["path"])
        width = max(last for _, last in rows) - min(first for first, _ in rows)
        # Two pieces 40 mm across fill much of an 800 px picture, not a speck.
        assert width > 300, width


class TestTheTopView:
    def test_a_rectangle_seen_from_the_top_stands_square_in_the_picture(self, tmp_path):
        pytest.importorskip("PIL")
        from kiln.colored_renderer import render_colored_mesh_multi_angle

        mesh = parse_colored_3mf(package(tmp_path / "p.gcode.3mf"), placed=True)
        out = render_colored_mesh_multi_angle(
            mesh.triangles, output_dir=str(tmp_path / "pics"), angles=["top"],
        )
        views = out.get("views") if isinstance(out, dict) else out
        path = next(v["path"] for v in views if v.get("path"))
        rows = rows_of_the_part(path)
        middle = rows[len(rows) // 4: 3 * len(rows) // 4]
        lefts = [first for first, _ in middle]
        rights = [last for _, last in middle]
        # Seen square on, a block's sides are columns of the picture.
        assert max(lefts) - min(lefts) <= 3, (min(lefts), max(lefts))
        assert max(rights) - min(rights) <= 3, (min(rights), max(rights))
