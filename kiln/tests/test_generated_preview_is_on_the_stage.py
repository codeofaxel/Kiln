"""The generated-model preview is drawn on the stage, like every other preview.

It drew its five angles with another painter whatever the machine held.  It
asks for the stage's pictures first and draws its own only when there are
none; the reply keeps its shape and its angle names.
"""

from __future__ import annotations

from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
trimesh = pytest.importorskip("trimesh")
pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from tests import _stage_stub  # noqa: E402

_BG = _stage_stub.background()
_ANGLES = ["isometric", "front", "right_side", "top", "bottom"]


@pytest.fixture()
def preview():
    from kiln.plugins.generation_tools import plugin

    tools: dict = {}

    class _MCP:
        def tool(self, *args, **_kwargs):
            def deco(fn):
                tools[fn.__name__] = fn
                return fn

            return deco(args[0]) if args and callable(args[0]) else deco

    plugin.register(_MCP())
    return tools["preview_generated_model"]


@pytest.fixture()
def slab(tmp_path: Path) -> str:
    path = tmp_path / "slab.stl"
    trimesh.creation.box(extents=(60, 40, 12)).export(path)
    return str(path)


def _corners(reply: dict) -> list[tuple[int, int, int]]:
    out = []
    for view in reply["previews"]:
        with Image.open(view["path"]) as picture:
            out.append(picture.convert("RGB").getpixel((2, 2)))
    return out


def test_with_a_stage_every_angle_is_the_stages(preview, slab, monkeypatch, tmp_path):
    from kiln import stage_still

    monkeypatch.delenv("KILN_NO_STAGE_STILLS", raising=False)
    _stage_stub.install(monkeypatch, tmp_path / "home")
    monkeypatch.setattr(stage_still, "try_render_stage_views", lambda *a, **k: None)

    reply = preview(slab)

    assert reply["success"] is True
    assert [view["angle"] for view in reply["previews"]] == _ANGLES
    corners = dict(zip(_ANGLES, _corners(reply), strict=True))
    # From straight above the bed fills the corner; every other angle shows
    # the stage's backdrop there.
    assert {angle for angle, corner in corners.items() if corner == _BG} == set(_ANGLES) - {"top"}
    assert reply["message"].startswith("Rendered 5 preview angles")


def test_with_no_stage_the_older_pictures_are_drawn(preview, slab, monkeypatch):
    from kiln import stage_cache, stage_still

    monkeypatch.setattr(stage_cache, "document", lambda: None)
    monkeypatch.setattr(stage_still, "try_render_stage_views", lambda *a, **k: None)

    reply = preview(slab)

    assert reply["success"] is True
    assert [view["angle"] for view in reply["previews"]] == _ANGLES
    assert all(corner != _BG for corner in _corners(reply))
