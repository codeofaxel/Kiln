"""A mark cut in or raised in the part's own colour is drawn darker in a
picture of the part, so its words can be read; the result says so."""

from __future__ import annotations

import shutil

import pytest

from kiln import _pro_decorate_bridge as bridge
from kiln import model_visualizer as viz

needs_openscad = pytest.mark.skipif(shutil.which("openscad") is None, reason="carving needs OpenSCAD")


@pytest.fixture
def carved(tmp_path, monkeypatch):
    import trimesh

    import kiln.decoration_quota as allowance
    import kiln.server as server
    from kiln.tool_results import unwrap_tool_result

    for name in ("before_carve", "qr_on_part", "style_for"):
        monkeypatch.setattr(bridge, name, lambda **_: None)
    monkeypatch.setattr(bridge, "sketch_face", lambda *_: None)
    monkeypatch.setattr(bridge, "plan_includes_recess", lambda: False)
    monkeypatch.setattr(allowance, "check_decoration_quota", lambda *a, **k: (True, None))
    part = trimesh.creation.box(extents=(60.0, 30.0, 4.0))
    part.apply_translation((0.0, 0.0, 2.0))
    plain = tmp_path / f"plain_{tmp_path.name}.stl"
    part.export(str(plain))
    made = unwrap_tool_result(server.decorate_surface(
        model_path=str(plain), content="text:ROOM 12", face="top", mode="deboss",
    ))
    assert made["success"] is True, made
    return str(plain), made


@needs_openscad
def test_the_marks_faces_are_the_dark_ones_and_the_rest_keep_the_parts_colour(carved):
    _plain, made = carved
    shown = viz._mark_highlighted(made["output_stl"], "")
    assert shown is not None and shown.colors_found
    tones = {t.color for t in shown.triangles}
    assert tones == {viz.MARK_HIGHLIGHT, (170, 170, 170)}
    dark = [t for t in shown.triangles if t.color == viz.MARK_HIGHLIGHT]
    # Only the mark: every dark face sits inside the words' own patch of the top.
    assert 0 < len(dark) < len(shown.triangles)
    xs = [v[0] for t in dark for v in (t.v0, t.v1, t.v2)]
    ys = [v[1] for t in dark for v in (t.v0, t.v1, t.v2)]
    assert max(xs) - min(xs) < 60.0 and max(ys) - min(ys) < 30.0
    assert all(v[2] > 3.0 for t in dark for v in (t.v0, t.v1, t.v2))


@needs_openscad
def test_a_plain_part_is_drawn_as_it_always_was(carved):
    plain, _made = carved
    assert viz._mark_highlighted(plain, "") is None


@needs_openscad
def test_a_part_changed_since_its_mark_was_recorded_gets_no_highlight(carved, tmp_path):
    """The record names faces of the file it was made for: a different file
    under the same record would have the wrong faces darkened."""
    import trimesh

    _plain, made = carved
    other = trimesh.load(made["output_stl"])
    other.apply_scale(1.01)
    other.export(made["output_stl"])
    assert viz._mark_highlighted(made["output_stl"], "") is None


@needs_openscad
def test_the_picture_and_the_reply_both_say_the_dark_tone_is_not_a_second_colour(carved):
    _plain, made = carved
    assert made["preview_note"] == viz.MARK_HIGHLIGHT_NOTE
    pictures = viz.visualize_model(made["output_stl"], angles=["top"], allow_stage=False, share_link=False)
    assert pictures["success"] is True and pictures["renderer"] == "colored_mesh"
    assert pictures["mark_highlight"] == viz.MARK_HIGHLIGHT_NOTE
    assert "one colour" in pictures["mark_highlight"]
