"""A mark or more than one colour is told the Kiln path that keeps them.

``compile_scad`` makes one solid: a source naming several colours is told it
prints in one colour, and the path that keeps them.  ``decorate_surface``
names the paint step after a carve, and a mark raised on the face that
prints against the bed is offered cut in or on another face, never left as
a bare warning.  No decoration reply suggests glue.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kiln import colour_route

needs_openscad = pytest.mark.skipif(shutil.which("openscad") is None, reason="OpenSCAD not installed")

TWO_COLOURS = (
    'color("red") cube([30, 30, 4]);\n'
    'color("white") translate([10, 10, 4]) cube([10, 10, 1]);\n'
)
ONE_COLOUR = 'color("red") cube([30, 30, 4]);\n'
LOGO_SOURCE = (
    "module logo() { translate([10, 10, 4]) cylinder(h = 1, r = 5); }\n"
    "cube([30, 30, 4]);\nlogo();\n"
)


def _tool(name: str):
    from kiln.server import mcp

    fn = mcp._tool_manager._tools[name].fn

    def call(**args) -> dict:
        result = fn(**args)
        if isinstance(result, dict):
            return result
        return next(item for item in result if isinstance(item, dict))

    return call


def _text(reply: dict) -> str:
    return repr(reply).lower()


@pytest.fixture
def unmetered(monkeypatch):
    import kiln.decoration_quota as quota

    monkeypatch.setattr(quota, "check_decoration_quota", lambda *a, **k: (True, None))


# ---------------------------------------------------------------------------
# Reading the words and the source
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "words",
    [
        "a screw-top jar with our logo raised on the lid in three colours",
        "engrave my name on a keychain",
        "a coaster in two colors",
        "a multicolour plaque",
    ],
)
def test_words_asking_for_a_mark_or_colours_get_the_path(words: str) -> None:
    step = colour_route.next_step_for_words(words)
    assert step is not None
    assert "decorate_surface" in step and "paint_decoration_faces" in step


@pytest.mark.parametrize("words", ["a wall bracket for a 30mm pipe", "a phone stand", ""])
def test_plain_words_get_no_path(words: str) -> None:
    assert colour_route.next_step_for_words(words) is None


def test_colours_are_counted_by_name_and_by_number() -> None:
    assert colour_route.scad_colour_count(TWO_COLOURS) == 2
    assert colour_route.scad_colour_count(ONE_COLOUR) == 1
    assert colour_route.scad_colour_count('color([1,0,0]) cube(1); color([0, 0, 1]) sphere(1);') == 2
    assert colour_route.scad_colour_count('color("red") cube(1); color("RED") sphere(1);') == 1


# ---------------------------------------------------------------------------
# compile_scad, through the registered tool
# ---------------------------------------------------------------------------


@needs_openscad
def test_a_two_colour_source_is_told_it_prints_in_one_colour() -> None:
    reply = _tool("compile_scad")(scad_code=TWO_COLOURS)
    assert reply["success"] is True
    said = " ".join(reply.get("warnings") or [])
    assert "prints in one colour" in said
    assert "compose_multicolor_3mf" in reply["next_step"]
    assert "paint_decoration_faces" in reply["next_step"]


@needs_openscad
def test_a_one_colour_source_is_told_nothing_about_colours() -> None:
    reply = _tool("compile_scad")(scad_code=ONE_COLOUR)
    assert reply["success"] is True
    assert "prints in one colour" not in " ".join(reply.get("warnings") or [])
    assert "next_step" not in reply


@needs_openscad
def test_a_source_drawing_a_logo_is_told_the_decoration_path() -> None:
    reply = _tool("compile_scad")(scad_code=LOGO_SOURCE)
    assert reply["success"] is True
    assert "decorate_surface" in reply["next_step"]


# ---------------------------------------------------------------------------
# decorate_surface, through the registered tool
# ---------------------------------------------------------------------------


@pytest.fixture
def block(tmp_path: Path) -> str:
    from kiln.parametric import compile_scad_source

    built = compile_scad_source("cube([40, 40, 6]);")
    return built.stl_path


@needs_openscad
def test_a_raised_mark_on_the_bed_face_is_offered_cut_in(block: str, unmetered) -> None:
    reply = _tool("decorate_surface")(model_path=block, content="text:KILN", face="bottom", mode="emboss")
    assert reply["success"] is True, reply
    said = " ".join(reply.get("warnings") or [])
    assert colour_route.RAISED_ON_BED in said
    assert "flattened" not in said
    assert "mode='deboss'" in reply["next_step"]
    assert "glue" not in _text(reply)
    assert reply["message"].startswith(colour_route.RAISED_ON_BED), reply["message"]


@needs_openscad
def test_the_offered_cut_in_mark_on_the_bed_face_is_not_warned_against(block: str, unmetered) -> None:
    reply = _tool("decorate_surface")(model_path=block, content="text:KILN", face="bottom", mode="deboss")
    assert reply["success"] is True, reply
    said = " ".join(reply.get("warnings") or [])
    assert colour_route.RAISED_ON_BED not in said
    assert "flattened" not in said and "face='top'" not in said, said
    assert not reply["message"].startswith(colour_route.RAISED_ON_BED), reply["message"]


@needs_openscad
@pytest.mark.parametrize("mode", ["deboss", "emboss"])
def test_a_carve_on_top_names_the_paint_step(block: str, unmetered, mode: str) -> None:
    reply = _tool("decorate_surface")(model_path=block, content="text:KILN", face="top", mode=mode)
    assert reply["success"] is True, reply
    if reply.get("decoration_faces"):
        assert "paint_decoration_faces" in reply["next_step"]
    assert "glue" not in _text(reply)


def test_no_decoration_sentence_suggests_glue() -> None:
    sentences = [
        value for name, value in vars(colour_route).items()
        if name.isupper() and isinstance(value, str)
    ]
    assert sentences
    assert not [s for s in sentences if "glue" in s.lower()]


def test_a_mark_on_the_bed_face_is_offered_the_flush_inlay_first_then_cut_in_then_the_top() -> None:
    """Every sentence that offers a way to keep a mark on the face that prints
    against the bed names the flush colour inlay first, the cut-in mark second
    and the top face third, and never glue."""
    for said in (
        colour_route.RAISED_ON_BED,
        colour_route.RAISED_ON_BED_NEXT_STEP,
        colour_route.MARK_NEXT_STEP,
    ):
        inlay, cut_in, top = (said.index(w) for w in ("mode='inlay'", "mode='deboss'", "face='top'"))
        assert inlay < cut_in < top, said
        assert "glue" not in said.lower()
