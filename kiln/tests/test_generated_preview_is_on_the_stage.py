"""The generated-model preview is the main preview path, like every other.

It goes through the main preview path (the stage first, then that path's
own fallbacks), saves each call's pictures in a folder of its own, and keeps
its reply shape and angle names.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
trimesh = pytest.importorskip("trimesh")
pytest.importorskip("PIL")
from PIL import Image  # noqa: E402

from tests import _stage_stub  # noqa: E402

_BG = _stage_stub.background()
_ANGLES = ["isometric", "front", "right_side", "top", "bottom"]
needs_openscad = pytest.mark.skipif(shutil.which("openscad") is None, reason="OpenSCAD is not installed")


@pytest.fixture()
def preview(monkeypatch):
    from kiln import model_visualizer
    from kiln.plugins.generation_tools import plugin

    # No time limit on the call: the test waits for the picture from every angle.
    monkeypatch.setattr(model_visualizer, "_CALL_BUDGET_S", 0.0)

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
def no_browser(monkeypatch):
    from kiln import stage_still

    monkeypatch.setattr(stage_still, "try_render_stage_views", lambda *a, **k: None)


@pytest.fixture()
def stage(monkeypatch, tmp_path, no_browser):
    monkeypatch.delenv("KILN_NO_STAGE_STILLS", raising=False)
    _stage_stub.install(monkeypatch, tmp_path / "home")


@pytest.fixture()
def no_stage(monkeypatch, no_browser):
    from kiln import stage_cache

    monkeypatch.setattr(stage_cache, "document", lambda: None)


def _part(tmp_path: Path, name: str, extents) -> str:
    path = tmp_path / f"{name}.stl"
    trimesh.creation.box(extents=extents).export(path)
    return str(path)


def _corners(reply: dict) -> dict[str, tuple[int, int, int]]:
    out = {}
    for view in reply["previews"]:
        with Image.open(view["path"]) as picture:
            out[view["angle"]] = picture.convert("RGB").getpixel((2, 2))
    return out


def test_with_a_stage_every_angle_is_the_stages(preview, stage, tmp_path):
    reply = preview(_part(tmp_path, "slab", (60, 40, 12)))

    assert reply["success"] is True
    assert [view["angle"] for view in reply["previews"]] == _ANGLES
    # From straight above the bed fills the corner; every other angle shows
    # the stage's backdrop there.
    corners = _corners(reply)
    assert {angle for angle, corner in corners.items() if corner == _BG} == set(_ANGLES) - {"top"}
    assert reply["message"].startswith("Rendered 5 preview angles")


def test_two_previews_never_share_a_picture(preview, stage, tmp_path):
    """The first caller's files are unchanged by a second preview."""
    first = preview(_part(tmp_path, "slab", (60, 40, 12)))
    kept = {view["angle"]: Path(view["path"]).read_bytes() for view in first["previews"]}

    second = preview(_part(tmp_path, "tower", (12, 12, 50)))

    assert not {v["path"] for v in first["previews"]} & {v["path"] for v in second["previews"]}
    assert {view["angle"]: Path(view["path"]).read_bytes() for view in first["previews"]} == kept


@needs_openscad
def test_with_no_stage_two_previews_never_share_a_picture_either(preview, no_stage, tmp_path):
    """On a machine with no stage page, the fallback path also keeps each
    preview's pictures apart."""
    first = preview(_part(tmp_path, "slab", (60, 40, 12)))
    kept = {view["angle"]: Path(view["path"]).read_bytes() for view in first["previews"]}

    second = preview(_part(tmp_path, "tower", (12, 12, 50)))

    assert not {v["path"] for v in first["previews"]} & {v["path"] for v in second["previews"]}
    assert {view["angle"]: Path(view["path"]).read_bytes() for view in first["previews"]} == kept


@needs_openscad
def test_with_no_stage_the_main_paths_own_pictures_are_drawn(preview, no_stage, tmp_path):
    reply = preview(_part(tmp_path, "slab", (60, 40, 12)))

    assert reply["success"] is True
    assert [view["angle"] for view in reply["previews"]] == _ANGLES
    assert all(corner != _BG for corner in _corners(reply).values())


def test_with_no_stage_and_no_openscad_it_says_how_to_get_one(preview, no_stage, tmp_path, monkeypatch):
    """The one case that changed: with nothing to draw with, the reply is the
    main preview path's own refusal, which says how to set OpenSCAD up."""
    from kiln import model_visualizer

    def missing():
        raise FileNotFoundError("OpenSCAD was not found on this computer.")

    monkeypatch.setattr(model_visualizer, "_find_openscad", missing)
    reply = preview(_part(tmp_path, "slab", (60, 40, 12)))

    assert reply["success"] is False
    assert reply["code"] == "OPENSCAD_NOT_FOUND"
    assert "OpenSCAD" in reply["error"]


def test_a_colored_part_keeps_its_colors_and_its_angle_names(preview, no_stage, tmp_path):
    from kiln.multicolor_3mf import compose_painted_3mf

    mesh = trimesh.creation.box(extents=(40, 40, 10))
    triangles = [tuple(tuple(float(c) for c in point) for point in tri) for tri in mesh.triangles.tolist()]
    top = mesh.triangles_center[:, 2] > 4.9
    painted = tmp_path / "painted.3mf"
    made = compose_painted_3mf(
        triangles, ["#FF6B2B" if is_top else "#E6E6E6" for is_top in top],
        output_path=str(painted), color_only=True,
    )
    assert made.get("success"), made

    reply = preview(str(painted))

    assert reply["success"] is True
    assert [view["angle"] for view in reply["previews"]] == ["isometric", "front", "right", "top", "bottom"]
    with Image.open(next(v["path"] for v in reply["previews"] if v["angle"] == "top")) as picture:
        pixels = np.asarray(picture.convert("RGB"), float)
    orange = (pixels[..., 0] > 180) & (pixels[..., 2] < 120)
    assert orange.mean() > 0.05
