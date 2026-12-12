"""What a file of several filaments holds, for a plan of spool swaps.

Per filament slot: the color the file states (never one filled in) and the
pieces on it, each with its place in the build, its height range and its
footprint on the plate, plus the file's height.  A file painted face by face
says so and lists no pieces.  A file of one filament, and a file the reader
will not open, give nothing.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

pytest.importorskip("trimesh")

from kiln.multicolor_3mf import ColorPart, color_swap_facts, compose_multicolor_3mf, compose_painted_3mf  # noqa: E402

RED, WHITE, BLUE = "#CC2222", "#EEEEEE", "#2244CC"


def _box(tmp_path: Path, name: str, size: tuple[float, float, float]) -> str:
    import trimesh

    path = tmp_path / f"{name}.stl"
    trimesh.creation.box(extents=size).export(path)
    return str(path)


def _stacked(tmp_path: Path) -> Path:
    """A 20 mm block in three bands: red to 4 mm, white to 8, blue to 12."""
    band = _box(tmp_path, "band", (20, 20, 4))
    parts = [
        ColorPart(stl_path=band, extruder=1, name="bottom", color=RED, x=100, y=100, z=0),
        ColorPart(stl_path=band, extruder=2, name="middle", color=WHITE, x=100, y=100, z=4),
        ColorPart(stl_path=band, extruder=3, name="top", color=BLUE, x=100, y=100, z=8),
    ]
    out = tmp_path / "stacked.3mf"
    assert compose_multicolor_3mf(parts, str(out), printer_id="bambu_a1").get("success")
    return out


def _side_by_side(tmp_path: Path) -> Path:
    tall, short = _box(tmp_path, "tall", (10, 10, 12)), _box(tmp_path, "short", (16, 16, 3))
    parts = [
        ColorPart(stl_path=tall, extruder=1, name="tall", color=RED, x=60, y=60),
        ColorPart(stl_path=short, extruder=2, name="short", color=None, x=160, y=120),
    ]
    out = tmp_path / "separate.3mf"
    assert compose_multicolor_3mf(parts, str(out), printer_id="bambu_a1").get("success")
    return out


def test_a_stacked_file_names_each_band_by_height(tmp_path: Path) -> None:
    facts = color_swap_facts(str(_stacked(tmp_path)))
    assert facts is not None and facts["painted"] is False
    assert facts["height_mm"] == pytest.approx(12.0, abs=1e-3)
    assert [f["slot"] for f in facts["filaments"]] == [1, 2, 3]
    assert [f["color"] for f in facts["filaments"]] == [RED, WHITE, BLUE]
    lows = [f["pieces"][0]["z_mm"] for f in facts["filaments"]]
    assert lows == [pytest.approx([0.0, 4.0], abs=1e-3), pytest.approx([4.0, 8.0], abs=1e-3),
                    pytest.approx([8.0, 12.0], abs=1e-3)]
    for filament in facts["filaments"]:
        (piece,) = filament["pieces"]
        x0, y0, x1, y1 = piece["box_mm"]
        assert (x1 - x0, y1 - y0) == (pytest.approx(20.0, abs=1e-3), pytest.approx(20.0, abs=1e-3))
        assert piece["object"].isdigit(), "a piece is named by its place, never by the file's own names"


def test_separate_items_each_keep_their_own_footprint(tmp_path: Path) -> None:
    facts = color_swap_facts(str(_side_by_side(tmp_path)))
    assert facts is not None
    tall, short = (f["pieces"][0] for f in facts["filaments"])
    assert tall["z_mm"] == pytest.approx([0.0, 12.0], abs=1e-3)
    assert short["z_mm"][1] - short["z_mm"][0] == pytest.approx(3.0, abs=1e-3)
    assert tall["box_mm"][2] <= short["box_mm"][0] or short["box_mm"][2] <= tall["box_mm"][0]
    assert facts["filaments"][1]["color"] is None, "a slot the file gives no color has none"
    assert facts["height_mm"] == pytest.approx(12.0, abs=1e-3)


def test_a_painted_file_says_so_and_lists_no_pieces(tmp_path: Path) -> None:
    import trimesh

    mesh = trimesh.creation.box(extents=(20, 20, 10))
    mesh.apply_translation((100, 100, 5))
    tris = [tuple(tuple(float(c) for c in v) for v in face) for face in mesh.triangles]
    colors = [RED if i % 2 else BLUE for i in range(len(tris))]
    out = tmp_path / "painted.3mf"
    assert compose_painted_3mf(tris, colors, output_path=str(out)).get("success")
    facts = color_swap_facts(str(out))
    assert facts is not None and facts["painted"] is True
    assert all(f["pieces"] == [] for f in facts["filaments"])
    assert len(facts["filaments"]) >= 2
    assert facts["height_mm"] > 0


def test_a_file_of_one_filament_gives_nothing(tmp_path: Path) -> None:
    one = tmp_path / "one.3mf"
    part = _box(tmp_path, "one", (10, 10, 10))
    assert compose_multicolor_3mf([ColorPart(stl_path=part, extruder=1, color=RED)], str(one)).get("success")
    assert color_swap_facts(str(one)) is None


@pytest.mark.parametrize("build", ["not_a_zip", "entities", "lying_counts", "missing"])
def test_a_hostile_file_reads_as_cannot_tell(tmp_path: Path, build: str) -> None:
    path = tmp_path / "hostile.3mf"
    if build == "not_a_zip":
        path.write_bytes(b"PK\x03\x04" + b"\xff" * 200)
    elif build == "entities":
        laughs = (
            '<?xml version="1.0"?><!DOCTYPE m [<!ENTITY a "aaaaaaaaaa">'
            + "".join(f'<!ENTITY {chr(98 + i)} "&{chr(97 + i)};&{chr(97 + i)};&{chr(97 + i)};">' for i in range(8))
            + ']><model><resources><object id="1"><mesh><vertices><vertex x="&i;" y="0" z="0"/></vertices>'
            "</mesh></object></resources><build><item objectid=\"1\" slic3rpe:extruder=\"2\"/>"
            '<item objectid="1" slic3rpe:extruder="1"/></build></model>'
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", laughs)
    elif build == "lying_counts":
        model = (
            '<?xml version="1.0"?><model xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06">'
            '<resources><object id="1"><mesh><vertices><vertex x="0" y="0" z="0"/></vertices>'
            '<triangles><triangle v1="0" v2="5" v3="900000"/></triangles></mesh></object></resources>'
            '<build><item objectid="1" slic3rpe:extruder="1"/><item objectid="1" slic3rpe:extruder="2"/></build></model>'
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", model)
    assert color_swap_facts(str(path)) is None
