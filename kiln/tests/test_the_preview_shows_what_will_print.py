"""A print's preview is the solid the file prints, in the spool that will print
it; a file that labels nothing is drawn from its lines, in time; and an archive
of several plates shows the plate that prints."""

from __future__ import annotations

import base64
import gzip
import os
import time
import zipfile
from pathlib import Path

import pytest

from kiln import shown_color
from kiln.cli.main import cli
from tests.test_a_sliced_file_is_shown_like_everything import (  # noqa: F401 -- fixtures
    _isolated,
    _signed_out,
    sliced_archive,
    stage_pictures,
    terminal,
)


class _Spools:
    """A printer that answers which spools are loaded, after *delay* seconds."""

    def __init__(self, trays: list[dict], delay: float = 0.0) -> None:
        self.trays, self.delay = trays, delay

    def get_ams_status(self) -> dict:
        time.sleep(self.delay)
        return {"units": [{"unit_id": 0, "trays": self.trays}]}


def _loaded(monkeypatch, trays: list[dict], delay: float = 0.0) -> None:
    monkeypatch.setattr("kiln.server._resolve_adapter", lambda *_a, **_k: _Spools(trays, delay))


_ORANGE = {"slot": 0, "tray_type": "PLA", "tray_color": "FF8000FF", "remain": 80}
_WHITE = {"slot": 1, "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 80}


# ---------------------------------------------------------------------------
# The spool it prints in
# ---------------------------------------------------------------------------


def test_one_filament_is_shown_in_the_loaded_spool(tmp_path, monkeypatch):
    _loaded(monkeypatch, [_ORANGE])
    shown = shown_color.for_print(sliced_archive(tmp_path / "tag.gcode.3mf"), "p3c")
    assert shown.color == "#FF8000"
    assert shown.said == "shown in the orange PLA loaded in slot A1"


def test_a_printer_slow_to_answer_does_not_hold_the_preview(tmp_path, monkeypatch):
    _loaded(monkeypatch, [_ORANGE], delay=5.0)
    started = time.monotonic()
    shown = shown_color.for_print(sliced_archive(tmp_path / "tag.gcode.3mf"), "p3c")
    assert time.monotonic() - started < shown_color.SPOOL_READ_WAIT_S + 1.0
    assert shown.color is None
    assert shown.said == "shown in gray: Kiln could not read the loaded spool"


def test_the_slicers_color_is_never_the_shown_color(tmp_path):
    """No printer read and no color asked for: gray, never the file's green."""
    shown = shown_color.for_print(sliced_archive(tmp_path / "tag.gcode.3mf"), read_printer=False)
    assert shown.color is None and shown.one
    assert "gray" in shown.said
    green = {"vertex_colors": base64.b64encode(bytes([0x00, 0xAE, 0x42, 255]) * 3).decode()}
    with shown_color.showing(shown):
        shown_color.apply(green)
    assert "vertex_colors" not in green and "tint" not in green


def test_each_part_is_painted_its_own_spool(tmp_path):
    rgba = bytes([0x00, 0xAE, 0x42, 255]) * 3 + bytes([0x11, 0x22, 0x33, 255]) * 3
    payload = {"vertex_colors": base64.b64encode(rgba).decode()}
    with shown_color.showing(shown_color.ShownIn(recolor={"#00AE42": "#FF8000", "#112233": "#FFFFFF"})):
        shown_color.apply(payload)
    out = base64.b64decode(payload["vertex_colors"])
    assert out[:3] == bytes([0xFF, 0x80, 0x00]) and out[12:15] == bytes([0xFF, 0xFF, 0xFF])


def test_one_color_rides_to_the_stage_as_its_tint():
    payload = {"positions": "x"}
    with shown_color.showing(shown_color.ShownIn(color="#FF8000")):
        shown_color.apply(payload)
    assert payload["tint"] == "#FF8000"


def test_the_terminal_shows_and_says_the_spool(terminal, tmp_path, monkeypatch):  # noqa: F811
    runner, printer, _opened = terminal
    _signed_out(monkeypatch)
    _loaded(monkeypatch, [_ORANGE])
    drawn_in: list[str | None] = []

    def _shoot(file_path, selected, rotations, *, output_dir, width, height, color=None, **_how):
        from PIL import Image

        drawn_in.append(color)
        views = []
        for label, description in selected:
            out = os.path.join(output_dir, f"s_{label}.png")
            picture = Image.new("RGB", (width, height), (33, 33, 33))
            picture.paste((255, 128, 0), (10, 10, width // 2, height // 2))
            picture.save(out)
            views.append({"angle": label, "description": description, "path": out})
        return views

    monkeypatch.setattr("kiln.stage_still.try_render_stage_views", _shoot)
    path = sliced_archive(tmp_path / "tag.gcode.3mf")
    result = runner.invoke(cli, ["print", path], input="y\n")
    assert result.exit_code == 0, result.output
    assert drawn_in == ["#FF8000"]
    assert "Colors: shown in the orange PLA loaded in slot A1." in result.output
    assert result.output.count("Start printing") == 1
    assert printer.started == ["tag.gcode.3mf"]


def test_lines_an_older_stage_colors_by_kind_never_claim_the_spools_color(tmp_path, monkeypatch, stage_pictures):  # noqa: F811
    """A file that labels nothing is drawn from its lines.  A stage that
    knows only a color for each kind of line is said to have drawn that."""
    from kiln.model_visualizer import visualize_model

    monkeypatch.setattr("kiln.preview_evidence.stage_draws_sliced_files", lambda: True)
    _loaded(monkeypatch, [_ORANGE])
    path = _unlabelled(_labelled_gcode(tmp_path / "vase.gcode", layers=5, points=20))
    shown = shown_color.for_print(path, "p3c")

    monkeypatch.setattr("kiln.stage_still.stage_paints_lines_in_one_color", lambda: False)
    result = visualize_model(path, share_link=False, shown_in=shown)
    assert result["success"] and result["from_lines"], result
    assert result["shown_in"] == "drawn in colors for each kind of line, not in the filament's"
    assert [v["angle"] for v in result["views"]] == ["isometric", "front", "top"]

    monkeypatch.setattr("kiln.stage_still.stage_paints_lines_in_one_color", lambda: True)
    assert visualize_model(path, share_link=False, shown_in=shown)["shown_in"] == shown.said


def test_a_project_that_lists_four_filaments_and_prints_one_is_one_color(tmp_path, monkeypatch):
    """A slicer's file lists every filament of the project.  Only the ones
    that lay plastic are on the part."""
    gcode = tmp_path / "part.gcode"
    gcode.write_text(
        "; filament_colour = #FF0000;#00FF00;#0000FF;#FFFFFF\nM83\nT1\nG1 Z0.2\nG1 X10 Y0\n"
        "G1 X20 Y0 E1\nG1 X20 Y10 E1\n"
    )
    trays = [dict(_ORANGE, slot=i, tray_color=c + "FF") for i, c in enumerate(("FF0000", "00FF00", "0000FF", "FFFFFF"))]
    _loaded(monkeypatch, trays)
    each_its_own = shown_color.Start("kiln print", {"use_ams": True, "ams_mapping": "[0,1,2,3]"})
    shown = shown_color.for_print(str(gcode), "p3c", start=each_its_own)
    assert shown.one and shown.color == "#00FF00"
    assert shown.said == "shown in the green PLA loaded in slot A2"


# ---------------------------------------------------------------------------
# A large sliced file is drawn in time
# ---------------------------------------------------------------------------


def _labelled_gcode(path, layers: int = 200, points: int = 400) -> str:
    """A sliced file that labels its lines: a 40 mm round wall of *points*
    moves per layer, and a solid top layer."""
    import math

    lines = ["; filament_colour = #00AE42", "G90", "M83"]
    for i in range(layers):
        z = 0.2 * (i + 1)
        lines.append(f"G1 Z{z:.2f}")
        lines.append(";TYPE:External perimeter")
        lines.append("G1 X140 Y100")
        for k in range(1, points + 1):
            a = 2 * math.pi * k / points
            lines.append(f"G1 X{100 + 40 * math.cos(a):.3f} Y{100 + 40 * math.sin(a):.3f} E0.05")
        lines.append(";TYPE:Internal infill")
        for k in range(points):
            lines.append(f"G1 X{70 + (k % 60):.1f} Y{80 + k % 40:.1f} E0.04")
    path.write_text("\n".join(lines) + "\n")
    return str(path)


def _unlabelled(path: str) -> str:
    """The same print from a slicer that says nothing about its lines."""
    text = Path(path).read_text()
    Path(path).write_text("\n".join(line for line in text.splitlines() if not line.startswith(";TYPE")) + "\n")
    return path


def _printed(path: str) -> tuple[int, list[float], list[float]]:
    from kiln.toolpath_thin import _MOVE, _WORD, _prints

    x = y = z = 0.0
    lo, hi, layers = [1e9] * 3, [-1e9] * 3, set()
    with open(path) as fh:
        for line in fh:
            if not _MOVE.match(line):
                continue
            words = {k.upper(): float(v) for k, v in _WORD.findall(line.split(";")[0])}
            x, y, z = words.get("X", x), words.get("Y", y), words.get("Z", z)
            if _prints(line, words):
                layers.add(round(z, 3))
                for i, v in enumerate((x, y, z)):
                    lo[i], hi[i] = min(lo[i], v), max(hi[i], v)
    return len(layers), [round(v) for v in lo], [round(v) for v in hi]


def test_a_large_file_is_thinned_to_its_walls_and_keeps_its_shape(tmp_path):
    from kiln.toolpath_thin import _scan, for_a_still

    path = _labelled_gcode(tmp_path / "vase.gcode")
    drawn = for_a_still(path, max_moves=16_000)
    try:
        assert drawn.thinned
        assert _scan(drawn.path)[0] <= 16_000 * 1.2
        whole, thinned = _printed(path), _printed(drawn.path)
        assert thinned[0] == whole[0], "every layer is drawn"
        assert thinned[1][:2] == whole[1][:2] and thinned[2][:2] == [140, 140]
        assert "outer wall of every layer" in drawn.said
    finally:
        os.unlink(drawn.path)


def test_a_file_too_large_even_for_its_walls_draws_some_layers_and_says_so(tmp_path):
    from kiln.toolpath_thin import _scan, for_a_still

    path = _labelled_gcode(tmp_path / "vase.gcode", layers=300, points=600)
    drawn = for_a_still(path, max_moves=3_000)
    try:
        assert _scan(drawn.path)[0] <= 3_000 * 1.5
        assert "every" in drawn.said and "layers" in drawn.said
        assert _printed(drawn.path)[2][2] == _printed(path)[2][2], "the top is drawn"
    finally:
        os.unlink(drawn.path)


def test_a_layer_drawn_for_several_stands_as_tall_as_them(tmp_path):
    """Layers left out would show as gaps between rings: each layer drawn is
    stated as tall as the ones it stands for, and never further apart than
    a stage can draw one line."""
    from kiln.toolpath_thin import for_a_still

    path = _unlabelled(_labelled_gcode(tmp_path / "vase.gcode", layers=300, points=600))
    drawn = for_a_still(path, max_moves=3_000)
    try:
        width, heights = 0.0, []
        for line in Path(drawn.path).read_text().splitlines():
            if line.startswith(";WIDTH:"):
                width = float(line[7:])
            elif line.startswith("G0") and "Z" in line:
                z = float(line.split("Z")[1])
                if not heights or z != heights[-1][0]:
                    heights.append((z, width))
        gaps = [b[0] - a[0] for a, b in zip(heights, heights[1:], strict=False)]
        assert max(gaps) > 0.3, "layers are left out"
        assert all(line >= gap - 0.01 for gap, (_z, line) in zip(gaps[:-1], heights, strict=False))
    finally:
        os.unlink(drawn.path)


def test_a_still_is_handed_the_thinned_lines(tmp_path):
    from kiln.local_stage import _payload_for_mesh

    path = _labelled_gcode(tmp_path / "vase.gcode")
    payload = _payload_for_mesh(path, toolpath_moves=5_000)
    sent = gzip.decompress(base64.b64decode(payload["gcode_gz_base64"])).decode()
    assert len(sent) < os.path.getsize(path) / 4
    assert payload["toolpath_thinned"].startswith("drawn from part of its printed lines")
    assert "toolpath_thinned" not in _payload_for_mesh(path)


# ---------------------------------------------------------------------------
# The plate that prints
# ---------------------------------------------------------------------------


def test_a_file_that_never_names_its_filament_keeps_every_color_it_lists(tmp_path):
    """Two filaments listed and no word on which one prints is not a print of
    one filament: the colors the file states stay on the part."""
    gcode = tmp_path / "part.gcode"
    gcode.write_text("; filament_colour = #FFFFFF;#F72323\nM83\nG1 Z0.2\nG1 X20 Y0 E1\nG1 X20 Y10 E1\n")
    shown = shown_color.for_print(str(gcode), read_printer=False)
    assert not shown.one and shown.filaments == ("#FFFFFF", "#F72323")


def _several_plates(tmp_path) -> str:
    """Plate 1 prints to 10 mm, plate 2 to 20."""
    one = _labelled_gcode(tmp_path / "one.gcode", layers=50, points=40)
    two = _labelled_gcode(tmp_path / "two.gcode", layers=100, points=40)
    archive = tmp_path / "project.gcode.3mf"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model><resources></resources></model>")
        zf.writestr("Metadata/plate_1.gcode", Path(one).read_text())
        zf.writestr("Metadata/plate_2.gcode", Path(two).read_text())
    return str(archive)


@pytest.mark.parametrize("linked", [True, False])
def test_the_link_and_the_pictures_are_of_the_plate_that_prints(tmp_path, monkeypatch, stage_pictures, linked):  # noqa: F811
    """The browser page opens on plate 2's own lines, never on the whole
    project, and that look counts for the print; with no link the pictures
    of plate 2 do."""
    from kiln import preview_evidence, stage_link
    from kiln.cli.print_gate import show_at_terminal

    handed: list[tuple[str, bool]] = []

    def _link(path, **_how):
        handed.append((os.path.basename(path), "G1 Z20.00\n" in Path(path).read_text()))
        if not linked:
            stage_link._refused(Path(path), "signed_out")
            return None
        stage_link._issued(Path(path), "https://api.kiln3d.com/s/p2", time.time() + 1800)
        return {"viewer_url": "https://api.kiln3d.com/s/p2", "expires_at": time.time() + 1800}

    monkeypatch.setattr("kiln.stage_link.stage_link_for", _link)
    _loaded(monkeypatch, [_ORANGE])
    shown = show_at_terminal(_several_plates(tmp_path), printer_name="p3c", plate_number=2)
    assert handed == [("project_plate2.gcode", True)]
    assert shown.token, shown.lines
    assert shown.door == (preview_evidence.DOOR_URL if linked else preview_evidence.DOOR_PNG)
    assert shown.viewer_url == ("https://api.kiln3d.com/s/p2" if linked else None)

    missing = show_at_terminal(_several_plates(tmp_path), plate_number=3)
    assert missing.door == "described" and len(handed) == 1
    assert "holds no plate 3" in " ".join(missing.lines)


def test_an_archive_of_several_plates_shows_the_plate_that_prints(tmp_path, monkeypatch):
    from kiln.mesh_frame import load_mesh
    from kiln.model_visualizer import visualize_model

    drawn: list[list[float]] = []

    def _shoot(file_path, selected, rotations, *, output_dir, width, height, color=None, **_how):
        from PIL import Image

        drawn.append([round(float(v)) for v in load_mesh(file_path, force="mesh").extents])
        out = os.path.join(output_dir, "p.png")
        picture = Image.new("RGB", (40, 40), (33, 33, 33))
        picture.paste((200, 200, 200), (5, 5, 20, 20))
        picture.save(out)
        return [{"angle": selected[0][0], "description": "", "path": out}]

    monkeypatch.setattr("kiln.stage_still.try_render_stage_views", _shoot)
    archive = _several_plates(tmp_path)
    result = visualize_model(archive, plate_number=2, share_link=False, angles=["isometric"])

    assert result["success"], result
    assert "plate 2 of the 2 plates" in result["shows"]
    assert drawn[0][2] == 20, "the second plate prints to 20 mm, the first to 10"
    assert visualize_model(archive, share_link=False, angles=["isometric"])["success"]
    assert drawn[1][2] == 10
    assert visualize_model(archive, plate_number=3, share_link=False)["code"] == "NOT_DRAWN"


@pytest.mark.parametrize("name", ["tag.gcode.3mf"])
def test_the_registered_tool_says_what_the_part_is_shown_in(tmp_path, stage_pictures, name):  # noqa: F811
    from kiln import server

    result = server.visualize_model(sliced_archive(tmp_path / name), angles=["isometric"])
    assert result["success"], result
    assert result["shown_in"] == "shown in gray: no printer was asked which spool is loaded"
