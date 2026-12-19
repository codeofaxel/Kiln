"""An SVG is carved as a drawing whatever the call named it.

A caller that sends every logo with ``content_type="image"`` sent its SVG
logos that way too.  The file was then opened as a picture and the engrave
failed with "cannot identify image file", on a logo that carves as a drawing.
"""

from __future__ import annotations

import struct

import pytest

from kiln import _pro_decorate_bridge, decoration_quota
from kiln.decoration_quota import DecorationQuota
from kiln.server import decorate_surface

_SQUARE = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
    '<rect x="30" y="30" width="40" height="40" fill="#000000"/></svg>'
)


@pytest.fixture()
def part(tmp_path):
    path = tmp_path / "body.stl"
    with open(path, "wb") as handle:
        handle.write(b"\0" * 80)
        handle.write(struct.pack("<I", 1))
        handle.write(struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0))
    return str(path)


@pytest.fixture()
def drawing_route(tmp_path, monkeypatch):
    """Stand in for the drawing route; keep what it was asked."""
    quota = DecorationQuota(quota_path=tmp_path / "decoration_usage.json")
    quota._get_tier = lambda: "free"  # noqa: SLF001 -- test seam
    monkeypatch.setattr(decoration_quota, "_quota", quota)
    asked: list[dict] = []

    def served(call):
        asked.append(dict(call))
        return {"status": "success", "took": "the drawing route"}, None

    monkeypatch.setattr(_pro_decorate_bridge, "drawing_on_servers", served)
    return asked


@pytest.mark.parametrize("named", ["image", "svg", "auto"])
def test_an_svg_takes_the_drawing_route_whatever_it_is_called(tmp_path, part, drawing_route, named):
    logo = tmp_path / "logo.svg"
    logo.write_text(_SQUARE, encoding="utf-8")
    result = decorate_surface(model_path=part, content=str(logo), content_type=named)
    assert result.get("took") == "the drawing route", result
    assert len(drawing_route) == 1


def test_a_picture_called_an_image_is_still_a_picture(tmp_path, part, drawing_route):
    picture = tmp_path / "logo.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n")
    decorate_surface(model_path=part, content=str(picture), content_type="image")
    assert drawing_route == []
