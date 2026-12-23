"""The picture a person says yes to and the question they answer are about one
start: the spool that start feeds, by the trays the command names or the ones
its door would choose, and the plate that prints."""

from __future__ import annotations

import os
import zipfile
from pathlib import Path

import pytest

from kiln import server, shown_color
from kiln.shown_color import Start
from kiln.stage_link import _refused
from tests.test_an_approval_names_the_saved_version import (  # noqa: F401 -- the shared fixture
    ORANGE,
    WHITE,
    _Changer,
    _print_file,
    home,
)
from tests.test_an_approval_names_the_spool_that_prints import GREEN, _loaded

BLUE = "1F79E5"


@pytest.fixture
def drawn(monkeypatch) -> list[tuple[str, str | None]]:
    """What the stage was asked to photograph, and in which color."""
    seen: list[tuple[str, str | None]] = []

    def _shoot(file_path, selected, rotations, *, output_dir, width, height, color=None, **_how):
        from PIL import Image

        seen.append((os.path.basename(file_path), color))
        views = []
        for label, description in selected:
            out = os.path.join(output_dir, f"s_{label}.png")
            picture = Image.new("RGB", (width, height), (33, 33, 33))
            picture.paste((200, 200, 200), (10, 10, width // 2, height // 2))
            picture.save(out)
            views.append({"angle": label, "description": description, "path": out})
        return views

    monkeypatch.setattr("kiln.stage_still.try_render_stage_views", _shoot)
    monkeypatch.setattr("kiln.preview_evidence.stage_draws_sliced_files", lambda: True)
    monkeypatch.setattr("kiln.stage_still.stage_paints_lines_in_one_color", lambda: True)
    monkeypatch.setattr("kiln.stage_link.stage_link_for", lambda path, **_k: _refused(Path(path), "signed_out"))
    return seen


def _tag(path) -> str:
    """A 40 mm square tag in the slicer's own green, its walls labelled."""
    lines = []
    for i in range(12):
        z = 0.2 * (i + 1)
        lines += [f"G1 Z{z:.2f}", ";TYPE:External perimeter", "G1 X100 Y100"]
        lines += [f"G1 X{x} Y{y} E1" for x, y in ((140, 100), (140, 140), (100, 140), (100, 100))]
        lines += [";TYPE:Solid infill", "G1 X102 Y102", "G1 X138 Y138 E1", "G1 X138 Y137 E0.1"]
    path.write_text(f"; filament_colour = #{GREEN}\n; filament_type = PLA\nG90\nM83\n" + "\n".join(lines) + "\n")
    return str(path)


def _command(monkeypatch, args: list[str]) -> str:
    """Everything ``kiln`` says at a terminal with a Bambu printer, up to a no."""
    from click.testing import CliRunner

    from kiln.cli import print_gate
    from kiln.cli.main import cli
    from tests.test_cli_print_gate import _Printer

    monkeypatch.setattr("kiln.cli.main._make_adapter", lambda cfg: _Printer())
    monkeypatch.setattr("kiln.printers.bambu.BambuAdapter", _Printer)
    monkeypatch.setattr(
        "kiln.cli.main.load_printer_config",
        lambda *_a, **_k: {"type": "bambu", "host": "192.0.2.9", "timeout": 1, "retries": 0},
    )
    monkeypatch.setattr("kiln.cli.main.validate_printer_config", lambda cfg: (True, None))
    monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
    monkeypatch.setattr(print_gate, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(print_gate.click, "launch", lambda *_a, **_k: None)
    monkeypatch.setattr(print_gate, "_opened", lambda _target: True)  # the picture opened
    return CliRunner().invoke(cli, args, input="n\n").output


@pytest.mark.parametrize(
    ("trays", "word", "hex6", "slot"),
    [
        (["--ams-mapping", "1"], "white", WHITE, "A2"),
        (["--ams-mapping", "2"], "blue", BLUE, "A3"),
        (["--use-ams"], "orange", ORANGE, "A1"),
        ([], "orange", ORANGE, "A1"),
    ],
    ids=["second_slot", "third_slot", "ams_on", "nothing_named"],
)
def test_the_picture_is_the_spool_the_command_names(monkeypatch, tmp_path, drawn, trays, word, hex6, slot):
    _loaded(monkeypatch, _Changer(ORANGE, WHITE, BLUE))
    said = _command(monkeypatch, ["print", _tag(tmp_path / "tag.gcode"), *trays])
    assert [color for _name, color in drawn] == [f"#{hex6}"], said
    assert f"Colors: shown in the {word} PLA loaded in slot {slot}." in said, said
    assert f"{word} PLA" in said.split("Colors:")[1], "and the question names the same spool"
    assert "green" not in said.lower(), said


def test_the_feed_outside_the_changer_is_shown_in_gray(monkeypatch, tmp_path, drawn):
    """``--no-ams`` prints from a spool Kiln has not read."""
    _loaded(monkeypatch, _Changer(ORANGE))
    said = _command(monkeypatch, ["print", _tag(tmp_path / "tag.gcode"), "--no-ams"])
    assert len(drawn) == 1 and not drawn[0][1], said
    assert "could not tell which loaded spool" in said and "orange" not in said.lower(), said


def test_a_model_about_to_be_sliced_is_shown_in_the_spool_too(monkeypatch, tmp_path, drawn):
    from kiln.cli.print_gate import show_at_terminal

    trimesh = pytest.importorskip("trimesh")
    model = tmp_path / "tag.stl"
    trimesh.creation.box(extents=(40, 40, 4)).export(str(model))
    _loaded(monkeypatch, _Changer(ORANGE, WHITE))
    show_at_terminal(
        str(model), start=Start("kiln slice --print-after", {"use_ams": True, "ams_mapping": "[1]"}),
    )
    assert drawn == [("tag.stl", f"#{WHITE}")]


def test_the_plate_the_command_names_is_the_plate_shown(monkeypatch, tmp_path, drawn):
    archive = tmp_path / "project.gcode.3mf"
    one = _tag(tmp_path / "one.gcode")
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model><resources></resources></model>")
        for plate in (1, 2):
            zf.write(one, f"Metadata/plate_{plate}.gcode")
    _loaded(monkeypatch, _Changer(ORANGE))
    said = _command(monkeypatch, ["print", str(archive), "--plate", "2"])
    assert drawn == [("project_plate2.stl", f"#{ORANGE}")], said


@pytest.mark.parametrize("tool", ["kiln print", "start_print", "submit_job", "slice_and_print"])
@pytest.mark.parametrize("spools", [{}, {"use_ams": True}, {"use_ams": True, "ams_mapping": "[1]"}, {"use_ams": False}])
@pytest.mark.parametrize("colors", [(GREEN,), (ORANGE,), (ORANGE, WHITE)], ids=["slicers_green", "orange", "two"])
def test_the_picture_never_disagrees_with_the_facts_in_the_question(monkeypatch, tmp_path, tool, spools, colors):
    from kiln.print_consent import facts_color

    _loaded(monkeypatch, _Changer(WHITE, ORANGE))
    path = _print_file(tmp_path / "part.gcode", colors)
    Path(path).write_text("M83\n" + Path(path).read_text())
    said = [color for color, _material, _slot in server._slice_facts(tool, path, "p3c", spools).filaments]
    shown = shown_color.for_print(path, "p3c", start=Start(tool, spools))
    seen = [shown.color] if shown.one else list(shown.filaments)
    for word, hex6 in zip(said, seen, strict=True):
        if word:
            assert facts_color((hex6 or "").lstrip("#")) == word, (said, shown)
        else:
            assert hex6 in (None, shown_color.NEUTRAL) or not any(said), (said, shown)
