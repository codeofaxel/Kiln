"""A sliced package in several filaments is drawn in them, where each part prints.

The block from ``test_a_sliced_package_is_drawn_where_it_prints``: a red bottom,
a black middle, a red left top and a black right top, each part's filament in
the project's settings and each filament's color in its saved settings.  The
reader every picture door draws from, the stage's payload through the
registered door, the printer's preview pictures and the still pictures all show
it red and black where it prints; a one-filament file stays one color; and the
stage and still doors say what the colors are.
"""

from __future__ import annotations

import base64

import pytest

from kiln.threemf_parser import parse_colored_3mf
from tests.test_a_sliced_package_is_drawn_where_it_prints import (  # noqa: F401 -- the same isolated install
    _isolated,
    package,
    region_of,
)

RED = (0xDE, 0x43, 0x43)
BLACK = (0x16, 0x16, 0x16)
AS_PRINTED = {"bottom": {RED}, "middle": {BLACK}, "left": {RED}, "right": {BLACK}}


def _by_region(triangles) -> dict[str, set[tuple[int, int, int]]]:
    """The colors of each part's region, each triangle judged by its center
    nudged inward, so a face on a boundary counts for the part it bounds."""
    found: dict[str, set[tuple[int, int, int]]] = {}
    for t in triangles:
        (x, _y, z) = (sum(c) / 3 for c in zip(t.v0, t.v1, t.v2, strict=True))
        found.setdefault(region_of(x, z), set()).add(tuple(t.color))
    return found


def _inside(triangles) -> list:
    """Only the triangles not lying on a face two parts share."""
    out = []
    for t in triangles:
        xs = {round(v[0], 3) for v in (t.v0, t.v1, t.v2)}
        zs = {round(v[2], 3) for v in (t.v0, t.v1, t.v2)}
        if zs in ({3.0}, {6.0}) or xs == {110.0}:
            continue
        out.append(t)
    return out


class TestTheReaderEveryPictureDrawsFrom:
    def test_each_part_is_in_its_filament_where_it_prints(self, tmp_path):
        mesh = parse_colored_3mf(package(tmp_path / "p.gcode.3mf"), placed=True)
        assert mesh.colors_found
        assert _by_region(_inside(mesh.triangles)) == AS_PRINTED

    def test_one_filament_stays_one_color(self, tmp_path):
        mesh = parse_colored_3mf(package(tmp_path / "p.gcode.3mf", filaments=(1, 1, 1, 1)), placed=True)
        assert not mesh.colors_found

    @pytest.mark.parametrize("number", [-1, 3])
    def test_a_filament_number_the_file_has_no_color_for_paints_nothing(self, tmp_path, number):
        from kiln.multicolor_3mf import print_file_part_colors

        path = package(tmp_path / "p.gcode.3mf", filaments=(1, 2, 1, number))
        printed = print_file_part_colors(path)
        assert printed.colors == {}
        mesh = parse_colored_3mf(path, placed=True)
        assert {tuple(t.color) for t in mesh.triangles} & {RED, BLACK} == set()

    def test_the_printers_preview_pictures_draw_the_same(self, tmp_path):
        from kiln.printers.bambu_3mf import _archive_triangles

        triangles = _archive_triangles(package(tmp_path / "p.gcode.3mf"), [])
        assert _by_region(_inside(triangles)) == AS_PRINTED


class TestEveryDoorShowsTheFilaments:
    def test_the_stage_payload_through_the_registered_door(self, tmp_path):
        import numpy as np

        from tests.test_an_existing_file_on_the_stage import _panel_fetches, _show

        path = package(tmp_path / "p.gcode.3mf")
        sc = _show(path)
        assert sc["colors"] == "each part is drawn in the color of the filament that prints it"
        payload = _panel_fetches(sc)
        pos = np.frombuffer(base64.b64decode(payload["positions"]), dtype="<f4").reshape(-1, 3)
        rgba = np.frombuffer(base64.b64decode(payload["vertex_colors"]), dtype=np.uint8).reshape(-1, 4)
        idx = np.frombuffer(base64.b64decode(payload["indices"]), dtype="<u4").reshape(-1, 3)
        # Viewer space is y up: the file's x is x, its height is y.
        lo_x, lo_h = float(pos[:, 0].min()), float(pos[:, 1].min())
        found: dict[str, set[tuple[int, int, int]]] = {}
        for tri in idx:
            xs = {round(float(pos[i][0]) - lo_x + 100.0, 3) for i in tri}
            hs = {round(float(pos[i][1]) - lo_h, 3) for i in tri}
            if hs in ({3.0}, {6.0}) or xs == {110.0}:
                continue  # a face two parts share
            x = float(pos[tri, 0].mean()) - lo_x + 100.0
            h = float(pos[tri, 1].mean()) - lo_h
            found.setdefault(region_of(x, h), set()).add(tuple(int(c) for c in rgba[tri[0]][:3]))
        assert found == AS_PRINTED

    def test_the_still_pictures_show_red_and_black_from_above(self, tmp_path):
        pytest.importorskip("PIL")
        from PIL import Image

        from kiln.model_visualizer import visualize_model

        out = visualize_model(
            package(tmp_path / "p.gcode.3mf"), angles=["top"], allow_stage=False, share_link=False,
            output_dir=str(tmp_path / "pics"),
        )
        assert out["success"], out
        assert out["colors"] == "each part is drawn in the color of the filament that prints it"
        with Image.open(out["views"][0]["path"]) as picture:
            rgb = picture.convert("RGB")
            width, height = rgb.size
            row = [rgb.getpixel((x, height // 2)) for x in range(width)]
        reds = [x for x, (r, g, b) in enumerate(row) if r > 150 and g < 110 and b < 110]
        blacks = [x for x, (r, g, b) in enumerate(row) if r < 40 and g < 40 and b < 40]
        # From above: the red top on the left, the black top on the right.
        assert reds and blacks, (len(reds), len(blacks))
        assert max(reds) < min(blacks), (max(reds), min(blacks))
