"""The part a sliced file prints is drawn as the solid its outer walls make,
in the file's own size, hollow where nothing fills it, and in one color."""

from __future__ import annotations

import math
import os
import time

import numpy as np
import pytest

from kiln import printed_solid


def _circle(cx: float, cy: float, r: float, points: int = 120, *, flip: bool = False) -> list[tuple[float, float]]:
    out = [(cx + r * math.cos(2 * math.pi * k / points), cy + r * math.sin(2 * math.pi * k / points)) for k in range(points + 1)]
    return out[::-1] if flip else out


def _rect(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


def _run(label: str, path: list[tuple[float, float]]) -> list[str]:
    lines = [f";TYPE:{label}", f"G1 X{path[0][0]:.3f} Y{path[0][1]:.3f} F9000"]
    return lines + [f"G1 X{x:.3f} Y{y:.3f} E0.05" for x, y in path[1:]]


def _gcode(path, layers: int, per_layer, *, height: float = 0.2, head: str = "") -> str:
    lines = [*head.splitlines(), "G90", "M83", ";WIDTH:0.4"]
    for i in range(layers):
        z = height * (i + 1)
        lines += [";LAYER_CHANGE", f";Z:{z:.3f}", f"G1 Z{z:.3f} F600", *per_layer(i, z)]
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def _volume(solid: printed_solid.PrintedSolid) -> float:
    t = np.concatenate([t for _tool, t in solid.parts])
    return float(np.einsum("ij,ij->i", t[:, 0], np.cross(t[:, 1], t[:, 2])).sum() / 6)


def _block_with_a_hole(i: int, z: float) -> list[str]:
    return [
        *_run("Perimeter", _rect(100.6, 100.6, 139.4, 119.4)),
        *_run("External perimeter", _rect(100.2, 100.2, 139.8, 119.8)),
        *_run("External perimeter", _circle(120, 110, 5.2)),
        *_run("Internal infill", [(101, 101), (139, 119), (138, 119)]),
    ]


def test_a_block_with_a_hole_is_its_own_size_and_volume(tmp_path):
    solid = printed_solid.solid_of(_gcode(tmp_path / "b.gcode", 50, _block_with_a_hole))
    low, high = solid.bounds()
    assert [round(v, 1) for v in low] == [100.0, 100.0, 0.0]
    assert [round(v, 1) for v in high] == [140.0, 120.0, 10.0]
    assert _volume(solid) == pytest.approx((40 * 20 - math.pi * 5**2) * 10, rel=0.01)
    assert solid.layers == 50
    assert solid.triangles < 1000, "fifty layers that say the same thing are one step"


def test_a_wall_nothing_fills_is_hollow_and_open(tmp_path, monkeypatch):
    """A vase printed as one wall is a shell, never a lid over nothing."""
    monkeypatch.setattr(printed_solid, "_LAP_MM", 0.0)
    solid = printed_solid.solid_of(
        _gcode(tmp_path / "v.gcode", 40, lambda i, z: _run("External perimeter", _circle(100, 100, 30 + i * 0.1)))
    )
    shell = sum(2 * math.pi * (30 + i * 0.1) * 0.4 * 0.2 for i in range(40))
    assert _volume(solid) == pytest.approx(shell, rel=0.05)


def test_a_loop_that_overhangs_all_round_from_the_inside_cuts_no_hole(tmp_path):
    """Slicers label a wall by its overhang, inner walls too: an inner wall
    labelled so follows the outer one and is not an outline of its own."""
    def layer(i, z):
        return [
            *_run("Overhang perimeter", _circle(100, 100, 19.4)),
            *_run("External perimeter", _circle(100, 100, 19.8)),
            *_run("Internal infill", [(90, 90), (110, 110), (109, 110)]),
        ]

    solid = printed_solid.solid_of(_gcode(tmp_path / "o.gcode", 10, layer))
    assert _volume(solid) == pytest.approx(math.pi * 20**2 * 2, rel=0.01)


def test_arcs_and_a_seam_that_overlaps_itself_are_followed(tmp_path):
    """A sloped seam runs on past its start: the wall is still one circle."""
    def layer(i, z):
        return [
            ";TYPE:External perimeter", "G1 X120 Y100 F9000",
            "G3 X80 Y100 I-20 J0 E2", "G3 X120 Y100 I20 J0 E2", "G3 X100 Y120 I-20 J0 E1",
            *_run("Internal infill", [(90, 90), (110, 110), (109, 110)]),
        ]

    solid = printed_solid.solid_of(_gcode(tmp_path / "a.gcode", 10, layer))
    low, high = solid.bounds()
    assert high[0] - low[0] == pytest.approx(40.4, abs=0.1)
    assert _volume(solid) == pytest.approx(math.pi * 20.2**2 * 2, rel=0.01)


def test_what_the_slicer_adds_is_not_the_part(tmp_path):
    def layer(i, z):
        return [
            *_run("Skirt", _circle(120, 110, 40)), *_run("Support material", _rect(150, 100, 170, 120)),
            *_block_with_a_hole(i, z),
        ]

    solid = printed_solid.solid_of(_gcode(tmp_path / "s.gcode", 10, layer))
    assert [round(v, 1) for v in solid.bounds()[1]] == [140.0, 120.0, 2.0]


def test_a_file_that_labels_nothing_makes_no_solid(tmp_path):
    path = _gcode(tmp_path / "n.gcode", 10, _block_with_a_hole)
    text = "\n".join(line for line in open(path).read().splitlines() if not line.startswith(";TYPE"))  # noqa: SIM115
    (tmp_path / "n.gcode").write_text(text)
    assert printed_solid.solid_of(path) is None
    assert printed_solid.solid_of(str(tmp_path / "missing.gcode")) is None


def test_a_large_curved_file_is_drawn_quickly_within_its_triangles(tmp_path, monkeypatch):
    """A part that changes on every layer, 1,500 layers of 400 points."""
    monkeypatch.setattr(printed_solid, "_LAP_MM", 0.0)
    path = _gcode(
        tmp_path / "ball.gcode", 1500,
        lambda i, z: [
            *_run("External perimeter", _circle(100, 100, 3 + math.sqrt(max(0.0, 45**2 - (z - 45) ** 2)), 400)),
            *_run("Solid infill", [(99, 99), (101, 101), (100, 101)]),
        ],
        height=0.06,
    )
    assert os.path.getsize(path) > 15_000_000
    started = time.monotonic()
    solid = printed_solid.solid_of(path)
    assert time.monotonic() - started < 40
    assert solid.triangles <= printed_solid.MAX_TRIANGLES * 1.05
    low, high = solid.bounds()
    assert high[0] - low[0] == pytest.approx(96.4, abs=1.0) and high[2] == pytest.approx(90, abs=0.1)
    assert _volume(solid) == pytest.approx(
        sum(math.pi * (3.2 + math.sqrt(max(0.0, 45**2 - (0.06 * (i + 1) - 45) ** 2))) ** 2 * 0.06 for i in range(1500)),
        rel=0.02,
    )


def _two_colors(path) -> str:
    def layer(i, z):
        return [
            "T0", *_run("Outer wall", _rect(100, 100, 120, 120)), *_run("Sparse infill", [(101, 101), (119, 119), (118, 119)]),
            "T2", *_run("Outer wall", _rect(121, 100, 141, 120)), *_run("Sparse infill", [(122, 101), (140, 119), (139, 119)]),
        ]

    return _gcode(path, 20, layer, head="; filament_colour = #FF0000;#00FF00;#0000FF")


def test_two_filaments_make_a_model_in_the_colors_they_print(tmp_path):
    from kiln.threemf_parser import parse_colored_3mf

    made = printed_solid.solid_file(_two_colors(tmp_path / "two.gcode"), str(tmp_path), colors=("#FF8000", "#111111", "#FFFFFF"))
    assert made.path.endswith("two.3mf")
    colors = {t.color for t in parse_colored_3mf(made.path).triangles}
    assert colors == {(255, 128, 0), (255, 255, 255)}


def test_the_stage_is_handed_the_part_and_its_color_beside_the_lines(tmp_path):
    from kiln import declared_color
    from kiln.local_stage import _payload_for_mesh

    path = _gcode(tmp_path / "b.gcode", 10, _block_with_a_hole)
    declared_color.record(path, declared_color.ShownColor(shown="teal", hex6="#008080"))
    payload = _payload_for_mesh(path)
    assert payload["kind"] == "kiln.toolpath.v1" and payload["gcode_gz_base64"]
    assert payload["tint"] == "#008080"
    assert payload["solid"]["layers"] == 10
    import base64

    points = np.frombuffer(base64.b64decode(payload["solid"]["positions"]), dtype="<f4").reshape(-1, 3)
    # The stage's axes: up is y, and depth is the file's y turned away.
    assert points.min(axis=0) == pytest.approx([100, 0, -120], abs=0.1)
    assert points.max(axis=0) == pytest.approx([140, 2, -100], abs=0.1)


def test_a_file_too_large_to_hand_over_still_shows_its_part(tmp_path, monkeypatch):
    from kiln import local_monitor, local_stage

    monkeypatch.setattr(local_monitor, "MAX_TWIN_TOOLPATH_GZ_BYTES", 10)
    path = _gcode(tmp_path / "b.gcode", 10, _block_with_a_hole)
    payload = local_stage._payload_for_mesh(path)
    assert "gcode_gz_base64" not in payload and payload["solid"]["positions"]
    monkeypatch.setattr(local_stage, "_lines_handed", {})
    local_stage._note_lines_handed("tok", payload)
    assert local_stage._sliced_file_drawn("tok", path, 10) == {"success": True}


def test_the_model_on_record_is_drawn_only_when_it_is_the_size_of_the_print(tmp_path, monkeypatch):
    """Two files can share a name.  A model that is not the size of what the
    file prints is not a picture of the print."""
    from kiln.model_visualizer import visualize_model

    drawn: list[str] = []

    def _shoot(file_path, selected, rotations, *, output_dir, width, height, color=None, **_how):
        from PIL import Image

        drawn.append(os.path.basename(file_path))
        out = os.path.join(output_dir, "p.png")
        picture = Image.new("RGB", (40, 40), (33, 33, 33))
        picture.paste((200, 200, 200), (5, 5, 20, 20))
        picture.save(out)
        return [{"angle": selected[0][0], "description": "", "path": out}]

    monkeypatch.setattr("kiln.stage_still.try_render_stage_views", _shoot)
    path = _gcode(tmp_path / "part.gcode", 50, _block_with_a_hole)
    made = printed_solid.solid_file(path, str(tmp_path))
    same = tmp_path / "same.stl"
    os.replace(made.path, same)
    other = tmp_path / "other.stl"
    printed_solid.write_stl(np.array([[[0, 0, 0], [5, 0, 0], [0, 5, 5]]], dtype=float), other)
    for mesh, expected in ((same, "same.stl"), (other, "part.stl")):
        monkeypatch.setattr("kiln.preview_evidence.design_entry_for", lambda *_a, m=mesh: (str(m), None))
        assert visualize_model(path, angles=["isometric"], share_link=False)["success"]
        assert drawn[-1] == expected
