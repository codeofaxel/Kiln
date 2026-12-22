"""A glTF from Blender is shown like any STL: pictures, the stage, the link.

The file is built here the way Blender writes one: +Y up, in meters, each
part a mesh with its own material.  The part is a 10 x 10 mm column 40 mm
tall: a dough-colored base whose color is stated in linear light as glTF
states every color (Blender's #F99963), and a top whose material states no
color, which glTF reads as white.  Where the colors land tells standing
from lying down, and what they look like tells a linear color shown as
such from one shown as a screen would.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from tests import _stage_stub

trimesh = pytest.importorskip("trimesh")
Image = pytest.importorskip("PIL.Image")

#: Blender's #F99963 as its glTF exporter writes it: linear light.
DOUGH_LINEAR = (0.9473, 0.3185, 0.1248)
#: The same color as a screen shows it.
DOUGH_SHOWN = (0xF9, 0x99, 0x63)


def _blender_glb(path: Path) -> Path:
    """A two-part column written in glTF's own frame: up is +Y, units are meters."""
    from trimesh.visual.material import PBRMaterial
    from trimesh.visual.texture import TextureVisuals

    scene = trimesh.Scene()
    for name, factor, y0 in (("dough", [*DOUGH_LINEAR, 1.0], 0.0), ("icing", None, 0.02)):
        box = trimesh.creation.box(extents=(0.01, 0.02, 0.01))
        box.apply_translation((0.0, y0 + 0.01, 0.0))
        box.visual = TextureVisuals(material=PBRMaterial(baseColorFactor=factor))
        scene.add_geometry(box, geom_name=name, node_name=name)
    path.write_bytes(scene.export(file_type="glb"))
    return path


def _dough(rgb: np.ndarray) -> np.ndarray:
    """Clearly warm pixels: red well above blue."""
    return (rgb[..., 0] > 90) & (rgb[..., 0] > rgb[..., 2] + 50)


def _icing(rgb: np.ndarray) -> np.ndarray:
    """Bright, colorless pixels."""
    return (rgb.min(axis=-1) > 150) & (rgb.max(axis=-1) - rgb.min(axis=-1) < 25)


def _assert_standing_in_its_shown_colors(png: str) -> None:
    rgb = np.asarray(Image.open(png).convert("RGB")).astype(int)
    assert rgb.std() > 5, "the picture is blank"
    dough, icing = _dough(rgb), _icing(rgb)
    assert dough.sum() > 200, f"no dough-colored part in the picture ({dough.sum()} px)"
    assert icing.sum() > 200, (
        f"the top, whose material states no color, is not drawn white ({icing.sum()} px): "
        "glTF reads a missing color as white"
    )
    # Light scales all three channels of a lit surface together, so the
    # ratio between them is the color's own.  Linear #F99963 painted as if
    # it were a screen value comes out green/red ~0.33; shown, ~0.61.
    lit = rgb[dough]
    lit = lit[lit.sum(axis=-1) >= np.percentile(lit.sum(axis=-1), 75)]
    ratio = lit[:, 1].mean() / lit[:, 0].mean()
    shown = DOUGH_SHOWN[1] / DOUGH_SHOWN[0]
    assert abs(ratio - shown) < 0.12, (
        f"the base is drawn green/red {ratio:.2f}; #F99963 is {shown:.2f}.  "
        "A glTF color is linear light and must be converted before it is shown"
    )
    assert np.nonzero(icing)[0].mean() < np.nonzero(dough)[0].mean() - 10, (
        "the white top is not above the dough base: the part is not standing as it stood in Blender"
    )


@pytest.fixture
def glb(tmp_path: Path) -> Path:
    return _blender_glb(tmp_path / "column.glb")


class TestThePictures:
    def test_the_painter_draws_it_standing_in_its_colors(self, glb, tmp_path, monkeypatch):
        """The stage-look picture a person is shown when no browser is here."""
        monkeypatch.delenv("KILN_NO_STAGE_STILLS", raising=False)
        _stage_stub.install(monkeypatch, tmp_path / "home")
        monkeypatch.setattr("kiln.stage_still.try_render_stage_views", lambda *a, **k: None)
        from kiln.model_visualizer import visualize_model

        result = visualize_model(str(glb), output_dir=str(tmp_path / "out"),
                                 angles=["front"], share_link=False)
        assert result["success"], result
        assert result["renderer"] == "stage_paint", result["renderer"]
        _assert_standing_in_its_shown_colors(result["views"][0]["path"])

    def test_the_colored_renderer_draws_it_when_the_stage_cannot(self, glb, tmp_path, monkeypatch):
        """No stage look at all: the per-face color renderer, the same one a
        colored 3MF falls back to, still draws the part's own colors."""
        monkeypatch.setattr("kiln.stage_still.try_render_stage_views", lambda *a, **k: None)
        monkeypatch.setattr("kiln.stage_paint.try_paint_stage_views", lambda *a, **k: None)
        from kiln.model_visualizer import visualize_model

        result = visualize_model(str(glb), output_dir=str(tmp_path / "out"),
                                 angles=["front"], share_link=False)
        assert result["success"], result
        assert result["renderer"] == "colored_mesh", result["renderer"]
        _assert_standing_in_its_shown_colors(result["views"][0]["path"])


class TestTheStage:
    def test_a_result_naming_a_glb_opens_the_stage_on_it(self, glb):
        from kiln import local_stage

        class _Block:
            def __init__(self, text):
                self.text = text

        class _Result:
            isError = False
            structuredContent = None

            def __init__(self, body):
                import json

                self.content = [_Block(json.dumps(body))]

        token = local_stage.token_for_call_result(
            _Result({"success": True, "mesh_path": str(glb)})
        )
        assert token, "no stage token for a result naming a glTF file"
        assert local_stage.resolve(token) == str(glb)

    def test_the_stage_draws_it_standing_at_real_size(self, glb):
        from kiln.local_stage import _payload_for_mesh

        payload = _payload_for_mesh(str(glb), plate_printer="")
        lo, hi = payload["bbox"]["min"], payload["bbox"]["max"]
        size = [b - a for a, b in zip(lo, hi, strict=True)]
        assert size[2] == pytest.approx(40.0, abs=0.01), size
        assert size[0] == pytest.approx(10.0, abs=0.01), size

    def test_the_stage_is_handed_the_colors_a_screen_shows(self, glb):
        """The stage paints the payload's colors as they come: they must
        already be the shown ones, not the file's linear-light numbers."""
        import base64

        from kiln.local_stage import _payload_for_mesh

        payload = _payload_for_mesh(str(glb), plate_printer="")
        raw = np.frombuffer(base64.b64decode(payload["vertex_colors"]), dtype=np.uint8)
        colors = {tuple(c) for c in raw.reshape(payload["counts"]["vertices"], 4)[:, :3].tolist()}
        assert colors == {DOUGH_SHOWN, (255, 255, 255)}, colors

    def test_a_color_is_read_from_the_files_own_numbers(self, tmp_path):
        """Blender's #DE4343 is written as 0.730461, 0.056128, 0.056128.  Read
        through a copy rounded to whole steps of 255 it is shown #DE4242; read
        from the file's own numbers, #DE4343."""
        import base64
        import json
        import struct

        from kiln.local_stage import _payload_for_mesh

        path = _blender_glb(tmp_path / "red.glb")
        data = path.read_bytes()
        length = struct.unpack("<I", data[12:16])[0]
        document = json.loads(data[20:20 + length])
        for material in document["materials"]:
            if (material.get("pbrMetallicRoughness") or {}).get("baseColorFactor"):
                material["pbrMetallicRoughness"]["baseColorFactor"] = [0.730461, 0.056128, 0.056128, 1.0]
        chunk = json.dumps(document).encode()
        chunk += b" " * (-len(chunk) % 4)
        rest = data[20 + length:]
        body = struct.pack("<II", len(chunk), 0x4E4F534A) + chunk + rest
        path.write_bytes(b"glTF" + struct.pack("<II", 2, 12 + len(body)) + body)

        payload = _payload_for_mesh(str(path), plate_printer="")
        raw = np.frombuffer(base64.b64decode(payload["vertex_colors"]), dtype=np.uint8)
        colors = {tuple(c) for c in raw.reshape(payload["counts"]["vertices"], 4)[:, :3].tolist()}
        assert (0xDE, 0x43, 0x43) in colors, colors

    def test_show_on_stage_takes_a_glb(self, glb):
        from kiln.preview_evidence import stage_file_for

        staged, why = stage_file_for(str(glb))
        assert staged == str(glb), why


class TestTheLink:
    def test_the_browser_link_is_sent_an_stl_of_it(self, glb):
        """The hosted viewer opens STL, 3MF and OBJ: a glTF goes as an STL
        copy of itself, standing and in millimeters."""
        from kiln.stage_link import _bytes_to_send

        with _bytes_to_send(glb) as sent:
            assert sent is not None
            path, name = sent
            assert name == "column.stl"
            mesh = trimesh.load(str(path))  # raw frame: the copy is already Kiln's
            assert mesh.extents[2] == pytest.approx(40.0, abs=0.01)
        assert not path.exists(), "the copy outlived the upload"


def _shown_colors(path: Path) -> set[tuple[int, int, int]]:
    """Every color the stage is handed for the file at *path*."""
    import base64

    from kiln.local_stage import _payload_for_mesh

    payload = _payload_for_mesh(str(path), plate_printer="")
    assert payload.get("vertex_colors"), "the stage is handed no colors"
    raw = np.frombuffer(base64.b64decode(payload["vertex_colors"]), dtype=np.uint8)
    return {tuple(c) for c in raw.reshape(-1, 4)[:, :3].tolist()}


def _rewrite(path: Path, change) -> Path:
    """The GLB at *path* with *change* made to its description."""
    import json
    import struct

    data = path.read_bytes()
    length = struct.unpack("<I", data[12:16])[0]
    document = json.loads(data[20:20 + length])
    change(document)
    text = json.dumps(document).encode()
    text += b" " * (-len(text) % 4)
    body = struct.pack("<II", len(text), 0x4E4F534A) + text + data[20 + length:]
    path.write_bytes(b"glTF" + struct.pack("<II", 2, 12 + len(body)) + body)
    return path


class TestTheColorsAFileStates:
    def test_two_materials_of_one_name_keep_their_own_colors(self, glb):
        def change(document):
            assert len(document["materials"]) == 2
            for material, factor in zip(document["materials"], ([1, 0, 0, 1], [0, 0, 1, 1]), strict=True):
                material.update(name="Material", pbrMetallicRoughness={"baseColorFactor": factor})

        assert _shown_colors(_rewrite(glb, change)) == {(255, 0, 0), (0, 0, 255)}

    def test_a_number_past_full_light_is_full_light(self, glb):
        """1.5 is brighter than a screen, not a color out of 255."""
        def change(document):
            for material in document["materials"]:
                material["pbrMetallicRoughness"] = {"baseColorFactor": [1.5, 0.5, 0.5, 1]}

        assert _shown_colors(_rewrite(glb, change)) == {(255, 188, 188)}

    @pytest.mark.parametrize("with_material", [True, False])
    def test_colors_painted_on_a_glb_are_shown_as_painted(self, with_material, tmp_path):
        """Blender writes a painted part's colors per point, in linear light."""
        from trimesh.visual.material import PBRMaterial
        from trimesh.visual.texture import TextureVisuals

        box = trimesh.creation.box(extents=(0.02, 0.02, 0.02))
        painted = np.tile(np.array([*DOUGH_LINEAR, 1.0], dtype=np.float32), (len(box.vertices), 1))
        box.vertex_attributes["_PAINT"] = painted
        if with_material:
            box.visual = TextureVisuals(material=PBRMaterial(name="painted"))
        path = tmp_path / "painted.glb"
        path.write_bytes(trimesh.Scene([box]).export(file_type="glb"))

        def change(document):
            for mesh in document["meshes"]:
                for primitive in mesh["primitives"]:
                    primitive["attributes"]["COLOR_0"] = primitive["attributes"].pop("_PAINT")

        shown = _shown_colors(_rewrite(path, change))
        assert len(shown) == 1
        # Without a material trimesh keeps the painted color in whole steps
        # of 255, which can land one step off on a screen.
        step = 0 if with_material else 1
        assert all(abs(a - b) <= step for a, b in zip(shown.pop(), DOUGH_SHOWN, strict=True))

    def test_colors_painted_on_a_ply_are_shown_as_painted(self, tmp_path):
        """A PLY as Blender writes one: a place on a picture for every point
        (s, t) beside the painted color, and no picture."""
        path = tmp_path / "painted.ply"
        path.write_text(
            "ply\nformat ascii 1.0\nelement vertex 4\nproperty float x\nproperty float y\nproperty float z\n"
            "property uchar red\nproperty uchar green\nproperty uchar blue\nproperty uchar alpha\n"
            "property float s\nproperty float t\nelement face 4\nproperty list uchar uint vertex_indices\n"
            "end_header\n0 0 0 249 153 99 255 0 0\n20 0 0 249 153 99 255 1 0\n0 20 0 249 153 99 255 0 1\n"
            "0 0 20 249 153 99 255 1 1\n3 0 2 1\n3 0 1 3\n3 1 2 3\n3 0 3 2\n"
        )
        assert _shown_colors(path) == {DOUGH_SHOWN}
        from kiln.drawable_mesh import colored_mesh

        assert {t.color for t in colored_mesh(path).triangles} == {DOUGH_SHOWN}

    def test_a_gltf_finds_its_points_under_a_name_with_a_space(self, tmp_path):
        """A name in a glTF is written as a web address is: "my%20part.bin"."""
        import json

        from kiln.local_stage import _payload_for_mesh

        box = trimesh.creation.box(extents=(0.02, 0.02, 0.02))
        for name, data in trimesh.Scene([box]).export(file_type="gltf").items():
            if name.endswith(".gltf"):
                document = json.loads(data)
                for buffer in document["buffers"]:
                    buffer["uri"] = "my%20" + buffer["uri"]
                (tmp_path / "my part.gltf").write_text(json.dumps(document))
            else:
                (tmp_path / f"my {name}").write_bytes(data)
        assert _payload_for_mesh(str(tmp_path / "my part.gltf"), plate_printer="")["counts"]["triangles"] == 12
