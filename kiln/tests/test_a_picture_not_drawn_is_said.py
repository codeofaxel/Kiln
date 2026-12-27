"""A picture Kiln could not draw says so in one plain sentence.

``visualize_model`` draws still pictures of a part.  When not one could be
drawn, the answer used to be a count ("Rendered 0/7 angles") with no reason
and nothing to do next.  The person asked to see their part, so they are
told what is wrong, as far as Kiln can tell by reading the file: it is empty,
it is not a 3D model, its code has a mistake on a named line, or it builds
and makes no shape.  Out of time, the file is fine and they try again; "the
file reads as sound" is said only of a file Kiln did read.  The reason is
also a code, and what to do differently on the next try is a
note for the assistant, never a task for the person.

A picture that was drawn, even one of several, answers as it always has.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kiln.model_visualizer import NOT_DRAWN, visualize_model
from tests.test_model_visualizer import _preview_run_advancing, tmp_stl  # noqa: F401 -- the fixture

SAID = "Kiln couldn't draw test.stl this time. Your file is fine. Try again."
FAILED = "Kiln couldn't draw test.stl, though the file itself reads as a sound 3D model. Try again."


@pytest.fixture(autouse=True)
def _openscad_look_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KILN_NO_STAGE_STILLS", "1")


def test_a_drawing_that_failed_says_so_and_why(tmp_stl: Path, tmp_path: Path) -> None:  # noqa: F811
    broke = MagicMock(returncode=1, stderr="ERROR: boom", stdout="")
    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", return_value=broke):
        result = visualize_model(str(tmp_stl), output_dir=str(tmp_path / "out"))

    assert result["success"] is False and result["rendered"] == 0
    assert result["error"] == FAILED, "the file was read and is a model, so the fault is not laid on it"
    assert result["message"] == FAILED, "the count is not what a person is told"
    assert result["code"] == "RENDER_FAILED"
    assert result["detail"].startswith("Rendered 0/7 angles for test.stl."), "the count is kept, as the detail"
    assert "retry_note" not in result
    assert "boom" not in result["error"], "the technical reason stays with each view"
    assert any("boom" in (v.get("error") or "") for v in result["views"])


def test_running_out_of_time_says_the_same_and_tells_the_assistant_what_to_change(
    tmp_stl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    from kiln import model_visualizer

    clock = [1000.0]
    monkeypatch.setattr(model_visualizer.time, "monotonic", lambda: clock[0])
    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", side_effect=AssertionError("nothing is drawn past the deadline")):
        result = visualize_model(str(tmp_stl), output_dir=str(tmp_path / "out"), deadline=clock[0])

    assert result["success"] is False and result["skipped"] == len(result["views"])
    assert result["error"] == SAID == NOT_DRAWN.format(name="test.stl") and result["message"] == SAID
    assert result["code"] == "RENDER_TIMEOUT"
    assert "one" in result["retry_note"] and "angle" in result["retry_note"]
    assert "angle" not in result["error"], "a person never asked for angles"


@pytest.mark.parametrize(("angles", "next_try"), [(None, "ask for one angle"), (["isometric"], "a lighter copy")])
def test_the_picture_in_flight_when_the_time_ran_out_is_out_of_time_too(
    tmp_stl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, angles: list[str] | None, next_try: str,  # noqa: F811
) -> None:
    """A heavy part's first picture is cut off part way.  That was read as a
    drawing that failed, so the person was only told to try again."""
    import subprocess

    from kiln import model_visualizer

    clock = [1000.0]
    monkeypatch.setattr(model_visualizer.time, "monotonic", lambda: clock[0])

    def cut_off(cmd: list[str], **kwargs: object) -> MagicMock:
        if any(str(part).endswith(".png") for part in cmd):
            clock[0] += 41.0
            raise subprocess.TimeoutExpired(cmd, 40)
        return MagicMock(returncode=0, stderr="", stdout="")

    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", side_effect=cut_off):
        result = visualize_model(str(tmp_stl), output_dir=str(tmp_path / "out"), angles=angles, deadline=clock[0] + 40.0)

    assert result["success"] is False and result["rendered"] == 0
    assert result["code"] == "RENDER_TIMEOUT" and result["error"] == SAID
    assert next_try in result["retry_note"]


def test_a_picture_that_was_drawn_answers_as_before(
    tmp_stl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    from kiln import model_visualizer

    clock = [1000.0]
    monkeypatch.setattr(model_visualizer.time, "monotonic", lambda: clock[0])
    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", side_effect=_preview_run_advancing(clock, 30.0, [])):
        result = visualize_model(str(tmp_stl), output_dir=str(tmp_path / "out"), deadline=clock[0] + 40.0)

    assert result["success"] is True and result["rendered"] == 2
    assert "error" not in result and "code" not in result and "retry_note" not in result
    assert result["message"].startswith("Rendered 2/7 angles for test.stl.")


def _blank_picture(cmd: list[str], **_: object) -> MagicMock:
    from PIL import Image

    out = next((cmd[i + 1] for i, a in enumerate(cmd) if a == "-o"), None)
    if out and out.endswith(".png"):
        Image.new("RGB", (64, 48), (51, 51, 77)).save(out)
    return MagicMock(returncode=0, stderr="", stdout="")


def _draw(path: Path, run: object) -> dict:
    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", side_effect=run):
        return visualize_model(str(path), output_dir=str(path.parent / "out"), angles=["isometric"])


def test_a_design_that_makes_no_shape_says_so(tmp_path: Path) -> None:
    """A picture of the background alone is not a picture of the part."""
    nothing = tmp_path / "nothing.scad"
    nothing.write_text("// draws nothing\n")
    result = _draw(nothing, _blank_picture)

    assert result["success"] is False and result["rendered"] == 0
    assert result["error"] == "nothing.scad builds, but nothing in it makes a shape, so there is nothing to draw."
    assert result["code"] == "NOTHING_TO_DRAW"
    assert "no geometry" in result["retry_note"], "the assistant is told what to mend"
    assert all(v["path"] is None for v in result["views"])


def test_a_mistake_in_the_code_names_its_line(tmp_path: Path) -> None:
    broken = tmp_path / "broken.scad"
    broken.write_text("cube([10,10,10);\n")
    said = "ERROR: Parser error: syntax error in file broken.scad, line 1\nCan't parse file 'broken.scad'!"
    result = _draw(broken, lambda *a, **k: MagicMock(returncode=1, stderr=said, stdout=""))

    assert result["error"] == "broken.scad has a mistake on line 1, so it can't be built yet."
    assert result["code"] == "DESIGN_HAS_A_MISTAKE"
    assert "fine" not in result["error"] and "Try again" not in result["error"], "trying again cannot help"
    assert "line 1" in result["retry_note"]
    assert "Parser" not in result["error"], "the program's own words stay out of the sentence"


def test_a_design_that_names_something_nothing_defines_says_what(tmp_path: Path) -> None:
    unfinished = tmp_path / "unfinished.scad"
    unfinished.write_text("roundbox([10, 10, 10], 2);\n")
    said = (
        "OpenSCAD left part of this model out (missing module 'roundbox') and still reported "
        "success, so Kiln deleted the partial file and counts the compile as failed."
    )
    result = _draw(unfinished, lambda *a, **k: MagicMock(returncode=1, stderr=said, stdout=""))

    assert result["error"] == "unfinished.scad has a mistake in it, so it can't be built yet."
    assert result["code"] == "DESIGN_HAS_A_MISTAKE"
    assert "missing module 'roundbox'" in result["retry_note"], "the assistant is told what to mend"


def test_an_empty_file_and_a_file_that_is_no_model_say_which(tmp_path: Path) -> None:
    empty = tmp_path / "empty.stl"
    empty.write_bytes(b"")
    words = tmp_path / "words.stl"
    words.write_bytes(b"this is not a mesh at all\n" * 40)

    result = _draw(empty, _blank_picture)
    assert result["code"] == "FILE_EMPTY"
    assert result["error"] == "empty.stl is an empty file, so there is nothing to draw. Save or export the part again."

    result = _draw(words, _blank_picture)
    assert result["code"] == "FILE_NOT_A_MODEL"
    assert result["error"].startswith("words.stl isn't a 3D model Kiln can read.")
    assert "retry_note" not in result, "nothing the assistant can change in a call"


def test_a_picture_with_a_part_on_it_still_counts(tmp_path: Path) -> None:
    from PIL import Image

    from kiln.model_visualizer import _shows_nothing

    shown = tmp_path / "part.png"
    picture = Image.new("RGB", (64, 48), (51, 51, 77))
    picture.putpixel((10, 10), (170, 170, 170))
    picture.save(shown)
    assert not _shows_nothing(str(shown))
    assert not _shows_nothing(str(tmp_path / "missing.png")), "an unreadable picture is not judged"
