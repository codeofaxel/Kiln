"""A part on a print video's end card is drawn in the colors it prints in.

Pins :mod:`kiln.print_video_colors`: a project a slicer saved names each
piece's filament slot and each slot's color, and places each piece on its own;
both are read.  A file that says more than one color is drawn before a plain
copy of the same part, and whatever is drawn sits on the flat background the
card cuts the part out of.
"""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from kiln import print_video_colors as colors
from kiln import print_video_maker as maker

_BOX_POINTS = [(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0), (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10)]
_BOX_FACES = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
              (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
_NS = 'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
_P = 'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"'


def _object(number: int) -> str:
    points = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in _BOX_POINTS)
    faces = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in _BOX_FACES)
    return (f'<object id="{number}" type="model"><mesh><vertices>{points}</vertices>'
            f"<triangles>{faces}</triangles></mesh></object>")


def _project(path: Path, *, slot_colors=("#F99963", "#FFFFFF"), kinds=("normal_part", "normal_part")) -> Path:
    """Two boxes in one object as a slicer's project keeps them: each its own
    piece in a second model file, moved into place, printing from its own slot."""
    model = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" {_NS} {_P} requiredextensions="p"><resources>'
        '<object id="5" type="model"><components>'
        '<component p:path="/3D/Objects/object_1.model" objectid="1" transform="1 0 0 0 1 0 0 0 1 100 0 0"/>'
        '<component p:path="/3D/Objects/object_1.model" objectid="2" transform="1 0 0 0 1 0 0 0 1 100 0 10"/>'
        '</components></object></resources><build><item objectid="5"/></build></model>'
    )
    pieces = (f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" {_NS}><resources>'
              f"{_object(1)}{_object(2)}</resources><build/></model>")
    parts = "".join(
        f'<part id="{n}" subtype="{kind}"><metadata key="extruder" value="{n}"/></part>' for n, kind in enumerate(kinds, 1)
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        zf.writestr("_rels/.rels", '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                   '<Relationship Target="/3D/3dmodel.model" Id="r1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
        zf.writestr("3D/3dmodel.model", model)
        zf.writestr("3D/Objects/object_1.model", pieces)
        zf.writestr("Metadata/model_settings.config",
                    f'<config><object id="5"><metadata key="extruder" value="1"/>{parts}</object></config>')
        zf.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": list(slot_colors)}))  # spelling-ok: the slicer's own key
    return path


def test_each_piece_is_read_in_its_slots_color_where_the_file_places_it(tmp_path):
    found = dict(colors.color_pieces(_project(tmp_path / "part.gcode.3mf")))
    assert set(found) == {"#F99963", "#FFFFFF"}
    low, high = found["#F99963"], found["#FFFFFF"]
    assert len(low) == len(high) == len(_BOX_FACES)
    assert (low[..., 0].min(), low[..., 2].min(), low[..., 2].max()) == (100, 0, 10)
    assert (high[..., 0].min(), high[..., 2].min(), high[..., 2].max()) == (100, 10, 20)


def test_a_piece_that_never_prints_is_left_out(tmp_path):
    found = colors.color_pieces(_project(tmp_path / "part.3mf", kinds=("normal_part", "support_blocker")))
    assert [color for color, _ in found] == ["#F99963"]


def test_a_slot_with_no_color_said_leaves_the_piece_unknown(tmp_path):
    found = colors.color_pieces(_project(tmp_path / "part.3mf", slot_colors=("#F99963", "not a color")))
    assert {color for color, _ in found} == {"#F99963", None}


def test_a_file_with_no_colors_of_its_own_reads_as_nothing(tmp_path):
    stl = tmp_path / "part.stl"
    stl.write_text("solid\nendsolid\n")
    broken = tmp_path / "broken.3mf"
    broken.write_bytes(b"not an archive")
    assert colors.color_pieces(stl) == [] and colors.color_pieces(broken) == []


def test_a_file_in_several_colors_is_drawn_before_a_plain_copy(tmp_path, monkeypatch):
    plain = tmp_path / "part.stl"
    plain.write_text("solid\nendsolid\n")
    colored = _project(tmp_path / "part.gcode.3mf")
    monkeypatch.setattr(colors, "draw", lambda pieces, *_a: sorted(str(color) for color, _ in pieces))
    monkeypatch.setattr(maker, "part_picture", lambda model, *_a: model.name)
    assert maker.part_still([plain, colored], 100, 100, tmp_path) == ["#F99963", "#FFFFFF"]
    assert maker.part_still([plain], 100, 100, tmp_path) == "part.stl"


def _openscad_here() -> bool:
    return bool(shutil.which("openscad")) or os.path.exists("/Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD")


@pytest.mark.skipif(not _openscad_here(), reason="no OpenSCAD on this computer")
def test_the_drawing_shows_both_colors_and_can_be_cut_out(tmp_path):
    pieces = colors.color_pieces(_project(tmp_path / "part.gcode.3mf", slot_colors=("#FF0000", "#00FF00")))
    still = colors.draw(pieces, 200, 200, tmp_path)
    assert still is not None and still.size == (200, 200)
    part = maker.cut_out(still, "#333333")
    assert part is not None, "the part cannot be cut out of its background"
    raw = part.convert("RGB").tobytes()
    seen = [raw[i:i + 3] for i in range(0, len(raw), 3) if max(raw[i:i + 3]) > 90]
    red = sum(p[0] > 2 * max(p[1], p[2]) for p in seen)
    green = sum(p[1] > 2 * max(p[0], p[2]) for p in seen)
    assert red > 200 and green > 200, (red, green)


def _flat(color, part=None):
    picture = Image.new("RGB", (8, 8), (0x33, 0x33, 0x33))
    if part:
        picture.paste(color, part)
    return picture


def test_a_relit_part_keeps_each_color_and_shows_it_as_the_table_says():
    own, lit = _flat(None), _flat(None)
    # Left half lit fully (the plain color as it is), right half lit a quarter as much.
    lit.paste((128, 32, 128), (2, 2, 4, 6))
    lit.paste((32, 8, 32), (4, 2, 6, 6))
    own.paste((127, 0, 0), (2, 2, 4, 6))  # red at half brightness, lit fully
    own.paste((32, 32, 32), (4, 2, 6, 6))  # white at half brightness, lit a quarter
    shaded = colors.relit(own, lit, [[0.0, 0.4], [128.0, 1.0]])
    assert shaded.getpixel((0, 0))[3] == 0
    red = shaded.getpixel((2, 3))
    assert red[0] >= 250 and red[1] <= 2 and red[2] <= 2 and red[3] == 255
    white = shaded.getpixel((5, 3))  # white where little light falls: 40% + 60% x 32 / 128 = 55%
    assert all(abs(v - 140) <= 6 for v in white[:3]) and white[3] == 255, white


def test_an_edge_pixel_is_as_see_through_as_the_background_in_it():
    """A pixel half on the part and half off it was cut as all part, which
    left every outline notched."""
    own, lit = _flat(None), _flat(None)
    lit.paste((128, 32, 128), (2, 1, 6, 7))
    own.paste((127, 0, 0), (2, 1, 6, 7))
    for share, y in ((0.75, 2), (0.5, 3), (0.25, 4)):  # the part's share of the pixel at the outline
        ground = 0x33 * (1 - share)
        lit.putpixel((5, y), tuple(round(v * share + ground) for v in (128, 32, 128)))
        own.putpixel((5, y), tuple(round(v * share + ground) for v in (127, 0, 0)))
    shaded = colors.relit(own, lit, [[0.0, 1.0], [128.0, 1.0]])
    part = maker.cut_out(shaded, "#333333")
    assert part.size == (4, 6)
    for share, y in ((0.75, 1), (0.5, 2), (0.25, 3)):
        red, green, blue, seen = part.getpixel((3, y))
        assert abs(seen / 255 - share) <= 0.05, (share, seen)
        # Its color is the part's, never the background's mixed in.
        assert red >= 245 and green <= 4 and blue <= 4
    assert {part.getpixel((1, y))[3] for y in range(6)} == {255}


def test_a_spot_shaded_to_the_backgrounds_own_color_is_still_part():
    own, lit = _flat(None), _flat(None)
    lit.paste((128, 32, 128), (2, 2, 6, 6))
    own.paste((26, 26, 26), (2, 2, 6, 6))  # its color is gray 52, shown 98% of the way: gray 51, the background's
    shaded = colors.relit(own, lit, [[0.0, 0.98], [128.0, 0.98]])
    assert all(abs(v - 0x33) <= 1 for v in shaded.getpixel((3, 3))[:3])
    assert maker.cut_out(shaded, "#333333").getpixel((1, 1))[3] == 255


def test_two_pictures_that_are_not_one_view_of_a_part_are_not_relit():
    table = [[0.0, 0.4], [128.0, 1.0]]
    lit = _flat((128, 32, 128), (2, 2, 6, 6))
    assert colors.relit(_flat((60, 60, 60), (2, 2, 6, 6)), Image.new("RGB", (9, 9)), table) is None
    # The second picture is not in the one plain color: something else drew it.
    assert colors.relit(_flat((60, 60, 60), (2, 2, 6, 6)), _flat((128, 20, 20), (2, 2, 6, 6)), table) is None
    # The part is missing from the first picture.
    assert colors.relit(_flat(None), lit, table) is None
    assert colors.relit(_flat(None), _flat(None), table) is None


@pytest.mark.skipif(not _openscad_here(), reason="no OpenSCAD on this computer")
def test_a_shaded_drawing_keeps_a_white_part_from_one_flat_white(tmp_path):
    pieces = colors.color_pieces(_project(tmp_path / "part.gcode.3mf", slot_colors=("#FFFFFF", "#FFFFFF")))
    table = [[0.0, 0.35], [166.0, 1.0]]
    plain = maker.cut_out(colors.draw(pieces, 200, 200, tmp_path), "#333333")
    shaded = maker.cut_out(colors.draw(pieces, 200, 200, tmp_path, shading=table), "#333333")
    assert plain is not None and shaded is not None and abs(shaded.width - plain.width) <= 2

    def levels(part):
        raw = part.convert("LA").tobytes()
        return [raw[i] for i in range(0, len(raw), 2) if raw[i + 1] == 255]

    assert min(levels(shaded)) >= 0.3 * 255, "a side turned from the light went dark"
    flat = sum(v >= 254 for v in levels(shaded)) / len(levels(shaded))
    assert flat < 0.5 <= sum(v >= 254 for v in levels(plain)) / len(levels(plain)) or flat < 0.2
