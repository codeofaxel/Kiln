"""A picture Kiln could not draw says so in one plain sentence.

``visualize_model`` draws still pictures of a part.  When not one could be
drawn, the answer used to be a count ("Rendered 0/7 angles") with no reason
and nothing to do next.  The person asked to see their part, so they are
told one thing: it was not drawn, and what to do.  Out of time, the file is
fine and they try again; a drawing that failed never says the file is fine,
because nothing shows it is.  Why it was not drawn is a reason code, and what to do differently on the next try is a
note for the assistant, never a task for the person.

A picture that was drawn, even one of several, answers as it always has.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kiln.model_visualizer import NOT_DRAWN, NOT_DRAWN_FAILED, visualize_model
from tests.test_model_visualizer import _preview_run_advancing, tmp_stl  # noqa: F401 -- the fixture

SAID = "Kiln couldn't draw test.stl this time. Your file is fine. Try again."
FAILED = "Kiln couldn't draw test.stl. Something in the file may be stopping it. Check the file, then try again."


@pytest.fixture(autouse=True)
def _openscad_look_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KILN_NO_STAGE_STILLS", "1")


def test_a_drawing_that_failed_says_so_and_why(tmp_stl: Path, tmp_path: Path) -> None:  # noqa: F811
    broke = MagicMock(returncode=1, stderr="ERROR: boom", stdout="")
    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", return_value=broke):
        result = visualize_model(str(tmp_stl), output_dir=str(tmp_path / "out"))

    assert result["success"] is False and result["rendered"] == 0
    assert result["error"] == FAILED == NOT_DRAWN_FAILED.format(name="test.stl")
    assert result["message"] == FAILED, "the count is not what a person is told"
    assert "fine" not in result["error"], "a failed drawing is no sign the file is sound"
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


def test_an_empty_picture_is_not_counted_as_drawn(tmp_path: Path) -> None:
    """A file with nothing to draw gives a picture of the background alone.
    That is not a picture of the part, so the answer is the not-drawn one."""
    from PIL import Image

    nothing = tmp_path / "nothing.scad"
    nothing.write_text("// draws nothing\n")

    def blank(cmd: list[str], **_: object) -> MagicMock:
        out = next((cmd[i + 1] for i, a in enumerate(cmd) if a == "-o"), None)
        if out and out.endswith(".png"):
            Image.new("RGB", (64, 48), (51, 51, 77)).save(out)
        return MagicMock(returncode=0, stderr="", stdout="")

    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", side_effect=blank):
        result = visualize_model(str(nothing), output_dir=str(tmp_path / "out"), angles=["isometric"])

    assert result["success"] is False and result["rendered"] == 0
    assert result["error"] == NOT_DRAWN_FAILED.format(name="nothing.scad")
    assert result["code"] == "RENDER_FAILED"
    assert all(v["path"] is None for v in result["views"])


def test_a_picture_with_a_part_on_it_still_counts(tmp_path: Path) -> None:
    from PIL import Image

    from kiln.model_visualizer import _shows_nothing

    shown = tmp_path / "part.png"
    picture = Image.new("RGB", (64, 48), (51, 51, 77))
    picture.putpixel((10, 10), (170, 170, 170))
    picture.save(shown)
    assert not _shows_nothing(str(shown))
    assert not _shows_nothing(str(tmp_path / "missing.png")), "an unreadable picture is not judged"
