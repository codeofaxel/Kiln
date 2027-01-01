"""Tests for kiln.model_visualizer."""

from __future__ import annotations

import os
import struct
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kiln.model_visualizer import (
    _ANGLE_ROTATIONS,
    _CAMERA_ANGLES,
    _BoundingBoxInfo,
    _compile_scad_for_bbox,
    _find_openscad,
    _get_bounding_box,
    _make_scad_wrapper,
    visualize_model,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _openscad_look_only(monkeypatch: pytest.MonkeyPatch):
    """These tests exercise the OpenSCAD loop and assert on its argv.

    The stage-look backends (photograph and software paint) sit ahead of
    that loop and would happily satisfy a render without ever shelling
    OpenSCAD -- the paint backend needs nothing but numpy, so unlike the
    browser path there is no environmental reason it would decline here.
    Opting the whole family out keeps every assertion below about the
    code it was written to test.  Stage-look behavior has its own
    files: test_stage_still.py and test_stage_paint.py.
    """
    monkeypatch.setenv("KILN_NO_STAGE_STILLS", "1")


@pytest.fixture
def tmp_stl(tmp_path: Path) -> Path:
    """Create a minimal valid binary STL with 1 triangle."""
    stl = tmp_path / "test.stl"
    header = b"\x00" * 80
    num_triangles = struct.pack("<I", 1)
    # Normal + 3 vertices + attribute byte count
    triangle = struct.pack("<fff", 0, 0, 1)  # normal
    triangle += struct.pack("<fff", 0, 0, 0)  # v1
    triangle += struct.pack("<fff", 1, 0, 0)  # v2
    triangle += struct.pack("<fff", 0, 1, 0)  # v3
    triangle += struct.pack("<H", 0)  # attribute
    stl.write_bytes(header + num_triangles + triangle)
    return stl


@pytest.fixture
def tmp_scad(tmp_path: Path) -> Path:
    """Create a minimal SCAD file."""
    scad = tmp_path / "test.scad"
    scad.write_text("cube([10, 10, 10]);")
    return scad


# ---------------------------------------------------------------------------
# _find_openscad
# ---------------------------------------------------------------------------


def test_find_openscad_on_path(tmp_path):
    """Previews use the same OpenSCAD as every make: the shared finder's pick."""
    program = tmp_path / "openscad"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    with patch("kiln.openscad_setup._candidates", return_value=[str(program)]):
        assert _find_openscad() == str(program)


def test_find_openscad_not_found():
    """Should raise FileNotFoundError when no openscad binary exists."""
    with (
        patch("kiln.openscad_setup._candidates", return_value=["/nowhere/openscad"]),
        pytest.raises(FileNotFoundError, match="OpenSCAD not found"),
    ):
        _find_openscad()


# ---------------------------------------------------------------------------
# _make_scad_wrapper
# ---------------------------------------------------------------------------


def test_make_scad_wrapper_stl(tmp_stl: Path):
    """Should create a wrapper .scad that imports the STL."""
    wrapper = _make_scad_wrapper(str(tmp_stl))
    try:
        assert wrapper != str(tmp_stl)
        content = Path(wrapper).read_text()
        assert "import(" in content
        # The path is embedded in an OpenSCAD string literal, so
        # backslashes are escaped (``\`` -> ``\\``).  On POSIX the
        # path has none and the escaped form equals the raw path;
        # on Windows the check must use the escaped form.
        escaped = str(tmp_stl).replace("\\", "\\\\")
        assert escaped in content
    finally:
        os.unlink(wrapper)


def test_make_scad_wrapper_scad(tmp_scad: Path):
    """SCAD files should be returned directly, no wrapper."""
    result = _make_scad_wrapper(str(tmp_scad))
    assert result == str(tmp_scad)


# ---------------------------------------------------------------------------
# visualize_model — error cases
# ---------------------------------------------------------------------------


def test_visualize_file_not_found():
    result = visualize_model("/nonexistent/model.stl")
    assert result["success"] is False
    assert result["code"] == "FILE_NOT_FOUND"


def test_visualize_unsupported_format(tmp_path: Path):
    other = tmp_path / "test.txt"
    other.write_text("G28\n")
    result = visualize_model(str(other))
    assert result["success"] is False
    assert result["code"] == "UNSUPPORTED_FORMAT"


def test_a_gcode_file_nothing_can_draw_says_so(tmp_path: Path):
    gcode = tmp_path / "test.gcode"
    gcode.write_text("G28\n")
    result = visualize_model(str(gcode), share_link=False)
    assert result["success"] is False
    assert result["code"] == "NOT_DRAWN"
    assert result["error"].startswith("Kiln couldn't draw test.gcode here")


def test_visualize_invalid_angles(tmp_stl: Path):
    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"):
        result = visualize_model(str(tmp_stl), angles=["nonexistent_angle"])
    assert result["success"] is False
    assert result["code"] == "INVALID_ANGLES"


def test_visualize_openscad_not_found(tmp_stl: Path):
    with patch("kiln.model_visualizer._find_openscad", side_effect=FileNotFoundError("not found")):
        result = visualize_model(str(tmp_stl))
    assert result["success"] is False
    assert result["code"] == "OPENSCAD_NOT_FOUND"


# ---------------------------------------------------------------------------
# visualize_model — successful rendering (mocked OpenSCAD)
# ---------------------------------------------------------------------------


def test_visualize_all_angles(tmp_stl: Path, tmp_path: Path):
    """Mock OpenSCAD to produce dummy PNGs and verify all 6 angles are rendered."""
    output_dir = str(tmp_path / "output")

    def mock_run(cmd, **kwargs):
        # Find the -o argument and create a dummy PNG there
        for i, arg in enumerate(cmd):
            if arg == "-o" and i + 1 < len(cmd):
                Path(cmd[i + 1]).write_bytes(b"fake-png-data")
        mock = MagicMock()
        mock.returncode = 0
        return mock

    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", side_effect=mock_run):
        result = visualize_model(str(tmp_stl), output_dir=output_dir)

    assert result["success"] is True
    assert result["rendered"] == 7
    assert result["failed"] == 0
    assert len(result["views"]) == 7

    angle_names = {v["angle"] for v in result["views"]}
    # `wedge_iso` is the pitched-up 3/4 view for tilted-canvas products
    # (nameplates, awards, desk signs).  Default isometric
    # (rz=25) flattens those; wedge_iso (rz=35) shows the slope.
    assert angle_names == {
        "isometric", "wedge_iso", "front", "right", "top", "bottom", "back",
    }

    for view in result["views"]:
        assert view["path"] is not None
        assert view["description"]


def test_visualize_subset_angles(tmp_stl: Path, tmp_path: Path):
    """Should only render requested angles."""
    output_dir = str(tmp_path / "output")

    def mock_run(cmd, **kwargs):
        for i, arg in enumerate(cmd):
            if arg == "-o" and i + 1 < len(cmd):
                Path(cmd[i + 1]).write_bytes(b"fake-png-data")
        mock = MagicMock()
        mock.returncode = 0
        return mock

    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", side_effect=mock_run):
        result = visualize_model(
            str(tmp_stl), angles=["top", "bottom"], output_dir=output_dir,
        )

    assert result["success"] is True
    assert result["rendered"] == 2
    assert len(result["views"]) == 2


def test_visualize_partial_failure(tmp_stl: Path, tmp_path: Path):
    """If some angles fail, should still return partial success."""
    output_dir = str(tmp_path / "output")
    call_count = 0

    def mock_run(cmd, **kwargs):
        nonlocal call_count
        call_count += 1
        mock = MagicMock()
        if call_count <= 3:
            # First 3 succeed
            for i, arg in enumerate(cmd):
                if arg == "-o" and i + 1 < len(cmd):
                    Path(cmd[i + 1]).write_bytes(b"fake-png-data")
            mock.returncode = 0
        else:
            # Rest fail
            mock.returncode = 1
            mock.stderr = "render error"
        return mock

    with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
         patch("subprocess.run", side_effect=mock_run):
        result = visualize_model(str(tmp_stl), output_dir=output_dir)

    assert result["success"] is True  # partial success
    # First 3 mock-succeed, the remaining (now 4 with wedge_iso added)
    # mock-fail.  Total angles = 7.
    assert result["rendered"] == 3
    assert result["failed"] == 4


# ---------------------------------------------------------------------------
# Camera angles config
# ---------------------------------------------------------------------------


def test_camera_angles_have_seven_entries():
    """Six cardinal angles + wedge_iso (the view for tilted-canvas products
    like nameplates / awards / desk signs).  Bumping this count
    is mandatory whenever a new preset rotation lands in
    :data:`_ANGLE_ROTATIONS`."""
    assert len(_CAMERA_ANGLES) == 7


def test_camera_angles_have_required_fields():
    for label, description in _CAMERA_ANGLES:
        assert isinstance(label, str)
        assert isinstance(description, str)
        assert label  # non-empty
        assert label in _ANGLE_ROTATIONS


# ---------------------------------------------------------------------------
# _get_bounding_box — pure SCAD path
# ---------------------------------------------------------------------------


class TestGetBoundingBoxPureScad:
    """_get_bounding_box compiles pure SCAD to STL for bbox measurement."""

    def test_pure_scad_uses_compile_path(self, tmp_scad: Path, tmp_stl: Path):
        """A pure parametric SCAD file (no import()) triggers compilation."""
        with patch(
            "kiln.model_visualizer._compile_scad_for_bbox",
            return_value=str(tmp_stl),
        ) as mock_compile:
            result = _get_bounding_box(str(tmp_scad))
        mock_compile.assert_called_once_with(str(tmp_scad))
        assert isinstance(result, _BoundingBoxInfo)
        assert result.distance > 0

    def test_scad_with_import_skips_compile(self, tmp_path: Path, tmp_stl: Path):
        """A SCAD file that uses import() reads the STL directly, no compile."""
        scad = tmp_path / "wrapper.scad"
        scad.write_text(f'import("{tmp_stl}");')
        with patch("kiln.model_visualizer._compile_scad_for_bbox") as mock_compile:
            result = _get_bounding_box(str(scad))
        mock_compile.assert_not_called()
        assert isinstance(result, _BoundingBoxInfo)

    def test_compile_failure_returns_default(self, tmp_scad: Path):
        """If compilation fails, fall back to default bbox (no crash)."""
        with patch(
            "kiln.model_visualizer._compile_scad_for_bbox",
            return_value=None,
        ):
            result = _get_bounding_box(str(tmp_scad))
        assert result.distance == 250  # _DEFAULT_DISTANCE


# ---------------------------------------------------------------------------
# _compile_scad_for_bbox
# ---------------------------------------------------------------------------


class TestCompileScadForBbox:
    """_compile_scad_for_bbox wraps OpenSCAD subprocess correctly."""

    def test_returns_stl_path_on_success(self, tmp_scad: Path, tmp_path: Path):
        """Returns a non-None path when OpenSCAD exits 0 and produces output."""
        fake_stl = tmp_path / "fake.stl"
        # Write > 84 bytes so size check passes.
        fake_stl.write_bytes(b"\x00" * 200)

        def _fake_mkstemp(suffix="", prefix="", **_kw):
            import os
            fd = os.open(str(fake_stl), os.O_WRONLY | os.O_CREAT)
            return fd, str(fake_stl)

        mock_result = MagicMock()
        mock_result.returncode = 0

        with patch("kiln.model_visualizer._find_openscad", return_value="/usr/bin/openscad"), \
             patch("tempfile.mkstemp", side_effect=_fake_mkstemp), \
             patch("subprocess.run", return_value=mock_result):
            path = _compile_scad_for_bbox(str(tmp_scad))

        assert path == str(fake_stl)

    def test_returns_none_when_openscad_missing(self, tmp_scad: Path):
        """Returns None if OpenSCAD binary is not found."""
        with patch(
            "kiln.model_visualizer._find_openscad",
            side_effect=FileNotFoundError("not found"),
        ):
            assert _compile_scad_for_bbox(str(tmp_scad)) is None

    def test_returns_none_on_nonzero_exit(self, tmp_scad: Path):
        """Returns None if OpenSCAD exits non-zero (compile error in SCAD)."""
        mock_result = MagicMock()
        mock_result.returncode = 1

        with patch("kiln.model_visualizer._find_openscad", return_value="/usr/bin/openscad"), \
             patch("subprocess.run", return_value=mock_result):
            assert _compile_scad_for_bbox(str(tmp_scad)) is None

    def test_returns_none_on_timeout(self, tmp_scad: Path):
        """Returns None if OpenSCAD times out."""
        with patch("kiln.model_visualizer._find_openscad", return_value="/usr/bin/openscad"), \
             patch("subprocess.run", side_effect=subprocess.TimeoutExpired("openscad", 30)):
            assert _compile_scad_for_bbox(str(tmp_scad)) is None


# ---------------------------------------------------------------------------
# Bambu-wrapped 3MF thumbnail extraction
# ---------------------------------------------------------------------------
#
# A Bambu-wrapped 3MF has ``Metadata/plate_1.gcode`` as the real payload
# and a 1-2KB placeholder in ``3D/3dmodel.model``.  OpenSCAD renders
# such files as an empty black frame, which breaks the preview gate for
# every Bambu print.  ``visualize_model`` short-circuits that path by
# surfacing the slicer's embedded thumbnails — tested here with
# synthetic fixtures because we don't want to depend on a real sliced
# 3MF bundled with the tests.


def _cube_stl(path: Path, x0: float) -> str:
    """A 10 mm binary-STL cube starting at ``x0`` on X."""
    corners = [(x0 + 10 * (i & 1), 10 * ((i >> 1) & 1), 10 * ((i >> 2) & 1)) for i in range(8)]
    faces = [(0, 2, 1), (1, 2, 3), (4, 5, 6), (5, 7, 6), (0, 1, 4), (1, 5, 4),
             (2, 6, 3), (3, 6, 7), (0, 4, 2), (2, 4, 6), (1, 3, 5), (3, 7, 5)]
    body = b"".join(
        struct.pack("<12f", 0, 0, 0, *corners[a], *corners[b], *corners[c]) + b"\x00\x00"
        for a, b, c in faces
    )
    path.write_bytes(b"\x00" * 80 + struct.pack("<I", len(faces)) + body)
    return str(path)


class TestAPaintedPartTheStageDeclines:
    """A painted 3MF the stage does not draw is painted by the color renderer,
    handed every angle this module picks -- which that renderer must draw.

    The autouse fixture above keeps the stage out, which is exactly the case:
    a part too dense for a stage still lands here.
    """

    def test_every_default_angle_is_drawn(self, tmp_path: Path) -> None:
        from kiln.step_import import _write_3mf

        painted = tmp_path / "painted.3mf"
        _write_3mf(
            [
                {"stl_path": _cube_stl(tmp_path / "a.stl", 0.0), "name": "base", "color": "#D92626"},
                {"stl_path": _cube_stl(tmp_path / "b.stl", 20.0), "name": "lid", "color": "#1A59D9"},
            ],
            str(painted),
        )

        result = visualize_model(str(painted), output_dir=str(tmp_path / "out"), share_link=False)

        assert result["success"], result
        assert result["renderer"] == "colored_mesh"
        drawn = [v["angle"] for v in result["views"] if v.get("path")]
        assert drawn == [label for label, _ in _CAMERA_ANGLES]


def _make_bambu_wrapped_3mf(
    path: Path,
    *,
    include_middle_thumb: bool = True,
    include_plate_png: bool = True,
    include_top_png: bool = True,
    placeholder_model_size: int = 1300,
    gcode_size: int = 2048,
) -> Path:
    """Build a synthetic Bambu-wrapped 3MF for testing."""
    import zipfile as _zipfile
    with _zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", b"X" * placeholder_model_size)
        zf.writestr("Metadata/plate_1.gcode", b"G28\n" + b";" * gcode_size)
        # 8-byte PNG magic makes an easy "valid PNG" stub.
        png_stub = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
        if include_middle_thumb:
            zf.writestr("Auxiliaries/.thumbnails/thumbnail_middle.png", png_stub)
            zf.writestr("Auxiliaries/.thumbnails/thumbnail_small.png", png_stub)
        if include_plate_png:
            zf.writestr("Metadata/plate_1.png", png_stub)
        if include_top_png:
            zf.writestr("Metadata/top_1.png", png_stub)
    return path


@pytest.fixture
def bambu_3mf(tmp_path: Path) -> Path:
    return _make_bambu_wrapped_3mf(tmp_path / "coaster_bedcentered.3mf")


class TestThePrintFileRule:
    """Whether an archive's model is the print is read in the file, by the
    one rule the stage and the link door use (``drawn_from_lines``)."""

    def test_a_placeholder_model_is_not_the_print(self, tmp_path: Path):
        from kiln.stage_link import drawn_from_lines

        path = tmp_path / "wrapped.gcode.3mf"
        import zipfile as _zipfile
        with _zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", "<model><resources></resources></model>")
            zf.writestr("Metadata/plate_1.gcode", "G28\n")
        assert drawn_from_lines(str(path)) is True

    def test_a_plain_3mf_is_its_model(self, tmp_path: Path):
        """A 3MF without plate_1.gcode is not a print file."""
        import zipfile as _zipfile

        from kiln.stage_link import drawn_from_lines
        path = tmp_path / "geom.3mf"
        with _zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", b"<model>" + b"X" * 10000 + b"</model>")
        assert drawn_from_lines(str(path)) is False

    def test_corrupt_archive_is_not_read_as_a_print(self, tmp_path: Path):
        from kiln.stage_link import drawn_from_lines
        path = tmp_path / "corrupt.3mf"
        path.write_bytes(b"not a zip")
        assert drawn_from_lines(str(path)) is False


class TestBambuThumbnailExtraction:
    def test_extracts_all_thumbnails(self, bambu_3mf: Path, tmp_path: Path):
        from kiln.model_visualizer import _extract_bambu_thumbnails
        out_dir = tmp_path / "out"
        views = _extract_bambu_thumbnails(str(bambu_3mf), str(out_dir))
        assert len(views) >= 3  # at least middle/top/plate
        for v in views:
            assert "path" in v
            assert os.path.isfile(v["path"])
            assert v["source"] == "bambu_3mf_thumbnail"

    def test_filter_by_angles(self, bambu_3mf: Path, tmp_path: Path):
        from kiln.model_visualizer import _extract_bambu_thumbnails
        views = _extract_bambu_thumbnails(
            str(bambu_3mf), str(tmp_path / "out"), angles=["top"],
        )
        assert len(views) == 1
        assert views[0]["angle"] == "top"

    def test_missing_thumbnail_skipped_not_faked(self, tmp_path: Path):
        """If the archive lacks a thumbnail, no faked view is produced."""
        from kiln.model_visualizer import _extract_bambu_thumbnails
        path = _make_bambu_wrapped_3mf(
            tmp_path / "no_plate.3mf",
            include_plate_png=False,
            include_top_png=False,
        )
        views = _extract_bambu_thumbnails(str(path), str(tmp_path / "out"))
        angles = {v["angle"] for v in views}
        assert "top" not in angles
        assert "front" not in angles


class TestVisualizeModelOnBambu3MF:
    def test_visualize_returns_thumbnails_without_openscad(self, bambu_3mf: Path, tmp_path: Path):
        """Bambu-wrapped 3MFs should return a success response backed
        by the slicer's own thumbnails, never falling through to an
        OpenSCAD render of the empty placeholder mesh (which would
        produce a black frame)."""
        result = visualize_model(
            str(bambu_3mf), output_dir=str(tmp_path / "out"),
        )
        assert result["success"] is True
        assert result.get("source") == "bambu_3mf_thumbnails"
        assert result["rendered"] >= 1
        for v in result["views"]:
            assert os.path.isfile(v["path"])


# ---------------------------------------------------------------------------
# Preview supersampling (SSAA)
# ---------------------------------------------------------------------------


class TestPreviewSupersample:
    """OpenSCAD preview edges are jagged at native resolution; the engine
    renders oversized and Lanczos-downscales for crisp anti-aliased output.

    Unit tests for the shared ``preview_supersample`` / ``downscale_png``
    primitives live in ``test_preview_render.py``; these assert
    ``visualize_model`` actually wires them into its OpenSCAD invocation."""

    def test_render_uses_supersampled_imgsize(self, tmp_stl: Path, tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch):
        """With the default 2x factor, OpenSCAD is invoked at 2x the
        requested size, and the returned PNG is downscaled back to it."""
        from PIL import Image

        monkeypatch.delenv("KILN_PREVIEW_SUPERSAMPLE", raising=False)
        captured: list[list[str]] = []

        def mock_run(cmd, **kwargs):
            captured.append(cmd)
            # Honor the requested --imgsize so the real downscale runs.
            w = h = None
            for arg in cmd:
                if arg.startswith("--imgsize="):
                    w, h = (int(x) for x in arg.split("=", 1)[1].split(","))
            for i, arg in enumerate(cmd):
                if arg == "-o" and i + 1 < len(cmd):
                    stand_in = Image.new("RGB", (w, h), (170, 170, 170))
                    stand_in.putpixel((0, 0), (51, 51, 77))  # a picture with something on it
                    stand_in.save(cmd[i + 1])
            mock = MagicMock()
            mock.returncode = 0
            return mock

        with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
             patch("subprocess.run", side_effect=mock_run):
            result = visualize_model(
                str(tmp_stl), angles=["isometric"],
                output_dir=str(tmp_path / "out"), width=800, height=600,
            )

        assert result["success"] is True
        imgsize_args = [a for c in captured for a in c if a.startswith("--imgsize=")]
        assert imgsize_args == ["--imgsize=1600,1200"], imgsize_args
        # Final artifact honors the requested size, not the oversized render.
        with Image.open(result["views"][0]["path"]) as img:
            assert img.size == (800, 600)

    def test_render_native_imgsize_when_disabled(self, tmp_stl: Path, tmp_path: Path,
                                                 monkeypatch: pytest.MonkeyPatch):
        from PIL import Image

        monkeypatch.setenv("KILN_PREVIEW_SUPERSAMPLE", "1")
        captured: list[list[str]] = []

        def mock_run(cmd, **kwargs):
            captured.append(cmd)
            for i, arg in enumerate(cmd):
                if arg == "-o" and i + 1 < len(cmd):
                    stand_in = Image.new("RGB", (800, 600), (170, 170, 170))
                    stand_in.putpixel((0, 0), (51, 51, 77))  # a picture with something on it
                    stand_in.save(cmd[i + 1])
            mock = MagicMock()
            mock.returncode = 0
            return mock

        with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
             patch("subprocess.run", side_effect=mock_run):
            result = visualize_model(
                str(tmp_stl), angles=["isometric"],
                output_dir=str(tmp_path / "out"), width=800, height=600,
            )

        assert result["success"] is True
        imgsize_args = [a for c in captured for a in c if a.startswith("--imgsize=")]
        assert imgsize_args == ["--imgsize=800,600"], imgsize_args


class TestDefaultOutputDirIsUnshared:
    """Two calls may never share an intermediate, whatever the inputs are named.

    The default writes into a fresh per-call subdirectory, so concurrent
    sessions never read each other's intermediates.  These tests pin that,
    since the collision only shows with two live sessions.
    """

    def test_two_default_dirs_never_collide(self):
        from kiln.model_visualizer import _default_output_dir

        a, b = _default_output_dir(), _default_output_dir()
        assert a != b
        assert os.path.isdir(a) and os.path.isdir(b)
        # Both stay under the one discoverable, prunable root.
        import tempfile

        root = os.path.join(tempfile.gettempdir(), "kiln_visualizations")
        assert os.path.dirname(a) == root and os.path.dirname(b) == root

    def test_same_basename_meshes_get_distinct_view_paths(self, tmp_path: Path):
        """End to end through visualize_model, no output_dir supplied.

        Stubs OpenSCAD the way the supersample tests do — the renderer
        is not what's under test, and CI has no OpenSCAD binary.
        """
        from PIL import Image

        # Two different "objects" that share the emboss engine's generic
        # basename, in separate work dirs — exactly the shipped shape.
        dir_a = tmp_path / "make_a"
        dir_b = tmp_path / "make_b"
        dir_a.mkdir()
        dir_b.mkdir()
        mesh_a = dir_a / "line_0.stl"
        mesh_b = dir_b / "line_0.stl"
        one_tri = (
            b"\x00" * 80
            + struct.pack("<I", 1)
            + struct.pack("<fff", 0, 0, 1)
            + struct.pack("<fff", 0, 0, 0)
            + struct.pack("<fff", 1, 0, 0)
            + struct.pack("<fff", 0, 1, 0)
            + struct.pack("<H", 0)
        )
        mesh_a.write_bytes(one_tri)
        mesh_b.write_bytes(one_tri)

        def mock_run(cmd, **kwargs):
            w = h = 100
            for arg in cmd:
                if arg.startswith("--imgsize="):
                    w, h = (int(x) for x in arg.split("=", 1)[1].split(","))
            for i, arg in enumerate(cmd):
                if arg == "-o" and i + 1 < len(cmd) and cmd[i + 1].endswith(".png"):
                    stand_in = Image.new("RGB", (w, h), (170, 170, 170))
                    stand_in.putpixel((0, 0), (51, 51, 77))  # a picture with something on it
                    stand_in.save(cmd[i + 1])
            mock = MagicMock()
            mock.returncode = 0
            return mock

        with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
             patch("subprocess.run", side_effect=mock_run):
            va = visualize_model(str(mesh_a), angles=["isometric"])
            vb = visualize_model(str(mesh_b), angles=["isometric"])

        paths_a = {v["path"] for v in va.get("views", []) if v.get("path")}
        paths_b = {v["path"] for v in vb.get("views", []) if v.get("path")}
        assert paths_a and paths_b, (va, vb)
        assert paths_a.isdisjoint(paths_b), (
            "same-basename meshes rendered to the same intermediate paths — "
            "a concurrent session would clobber them and poison the "
            "content-keyed render cache"
        )


# ---------------------------------------------------------------------------
# The whole-call budget -- one clock every backend honors
# ---------------------------------------------------------------------------


def _preview_run_advancing(clock: list[float], step_s: float, timeouts: list):
    """A fake ``subprocess.run`` that writes a PNG and burns *step_s* per view."""

    def mock_run(cmd, **kwargs):
        if "--preview" in cmd:
            clock[0] += step_s
            timeouts.append(kwargs.get("timeout"))
        for i, arg in enumerate(cmd):
            if arg == "-o" and i + 1 < len(cmd):
                Path(cmd[i + 1]).write_bytes(b"fake-png-data")
        mock = MagicMock()
        mock.returncode = 0
        return mock

    return mock_run


class TestCallBudget:
    """One budget for the whole ``visualize_model`` call, honored by every backend.

    One deadline for the call, handed to each backend and checked between
    views, keeps the call inside the MCP host's request window; the angles
    that no longer fit are reported as skipped -- not drawn late.

    The deadline is a ``time.monotonic()`` INSTANT the caller passes in,
    not a duration the engine assumes: an instant can be shared by every
    render one caller makes (``compare_renders`` hands one to each of its
    models), and a caller with no request window -- the CLI -- passes
    none and waits.  The 40 s default belongs to the MCP door, the one
    caller that has a window; see :func:`host_window_deadline`.
    """

    def test_openscad_loop_skips_the_angles_past_the_budget(
        self, tmp_stl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ):
        from kiln import model_visualizer

        clock = [1000.0]
        monkeypatch.setattr(model_visualizer.time, "monotonic", lambda: clock[0])
        timeouts: list = []

        with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
             patch("subprocess.run", side_effect=_preview_run_advancing(clock, 30.0, timeouts)):
            result = visualize_model(
                str(tmp_stl), output_dir=str(tmp_path / "out"), deadline=clock[0] + 40.0,
            )

        # 0 s -> view 1 (40 s left) -> 30 s -> view 2 (10 s left, its
        # OpenSCAD timeout clamped to what is left) -> 60 s -> the rest skip.
        assert len(timeouts) == 2, "views past the budget must not be rendered"
        assert timeouts[1] <= 10.0, "an in-flight view is clamped to the remaining budget"
        assert result["success"] is True
        assert result["renderer"] == "openscad"
        assert result["rendered"] == 2
        assert result["skipped"] == 5
        assert result["failed"] == 5  # rendered + failed still spans every angle
        assert len(result["views"]) == 7
        skipped = [v for v in result["views"] if v.get("skipped")]
        assert [v["angle"] for v in skipped] == [a[0] for a in _CAMERA_ANGLES][2:]
        for v in skipped:
            assert v["path"] is None
            assert "budget" in v["error"]
        assert "skipped" in result["message"]
        assert "40" in result["message"]
        for v in skipped:
            assert v["angle"] in result["message"], "the message names each skipped angle"

    def test_stage_backends_get_the_deadline_and_a_partial_paint_is_honest(
        self, tmp_stl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ):
        from kiln import model_visualizer

        monkeypatch.delenv("KILN_NO_STAGE_STILLS", raising=False)
        clock = [1000.0]
        monkeypatch.setattr(model_visualizer.time, "monotonic", lambda: clock[0])
        seen: dict = {}

        def fake_still(file_path, selected, rotations, *, deadline, **kw):
            seen["still_deadline"] = deadline
            return None  # the browser declines, as it did in the field

        def fake_paint(file_path, selected, rotations, *, deadline, output_dir, **kw):
            seen["paint_deadline"] = deadline
            os.makedirs(output_dir, exist_ok=True)
            label, description = selected[0]
            png = os.path.join(output_dir, f"first_{label}.png")
            Path(png).write_bytes(b"fake-png-data")
            clock[0] = deadline + 5.0  # one slow view spends the whole budget
            return [{"angle": label, "description": description, "path": png}]

        with patch("kiln.stage_still.try_render_stage_views", side_effect=fake_still), \
             patch("kiln.stage_paint.try_paint_stage_views", side_effect=fake_paint), \
             patch("kiln.model_visualizer._find_openscad",
                   side_effect=AssertionError("OpenSCAD must not be resolved past the budget")), \
             patch("subprocess.run", side_effect=_preview_run_advancing(clock, 0.0, [])):
            result = visualize_model(
                str(tmp_stl), output_dir=str(tmp_path / "out"),
                deadline=1040.0, share_link=False,
            )

        assert seen["still_deadline"] == pytest.approx(1040.0)
        assert seen["paint_deadline"] == pytest.approx(1040.0)
        assert result["success"] is True
        assert result["renderer"] == "stage_paint"
        assert result["rendered"] == 1
        assert result["skipped"] == 6
        assert len(result["views"]) == 7
        assert [v["angle"] for v in result["views"]] == [a[0] for a in _CAMERA_ANGLES]
        for v in result["views"][1:]:
            assert v["path"] is None and v.get("skipped")
            assert "budget" in v["error"]
        assert "6 angle(s) skipped" in result["message"]

    def test_no_deadline_means_no_ceiling(
        self, tmp_stl: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ):
        """The engine assumes nothing: a caller without a window waits."""
        from kiln import model_visualizer

        clock = [1000.0]
        monkeypatch.setattr(model_visualizer.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(model_visualizer, "_CALL_BUDGET_S", 40.0)  # must NOT apply
        timeouts: list = []

        with patch("kiln.model_visualizer._find_openscad", return_value="openscad"), \
             patch("subprocess.run", side_effect=_preview_run_advancing(clock, 30.0, timeouts)):
            result = visualize_model(str(tmp_stl), output_dir=str(tmp_path / "out"))

        assert len(timeouts) == 7
        assert result["rendered"] == 7
        assert result["skipped"] == 0
        assert "skipped" not in result["message"]

    def test_host_window_deadline_reads_the_knob(self, monkeypatch: pytest.MonkeyPatch):
        from kiln import model_visualizer
        from kiln.model_visualizer import host_window_deadline

        monkeypatch.setattr(model_visualizer.time, "monotonic", lambda: 1000.0)
        monkeypatch.setattr(model_visualizer, "_CALL_BUDGET_S", 40.0)
        assert host_window_deadline() == pytest.approx(1040.0)
        monkeypatch.setattr(model_visualizer, "_CALL_BUDGET_S", 0.0)
        assert host_window_deadline() is None

    def test_an_already_spent_deadline_says_so_plainly(
        self, tmp_stl: Path, tmp_path: Path,
    ):
        """A deadline already behind us is not a "0s budget that ran out".

        That sentence reads like a broken clock.  The honest report is
        that there was no time left when this render was asked for.
        """
        import time as _time

        result = visualize_model(
            str(tmp_stl), output_dir=str(tmp_path / "out"),
            deadline=_time.monotonic() - 1.0, share_link=False,
        )
        assert result["skipped"] == 7
        # Nothing was drawn, so the person's sentence is the plain one and
        # the count with its reason is the detail.
        assert "0s" not in result["detail"]
        assert "no time left" in result["detail"].lower()
        assert "0s" not in result["views"][0]["error"]
        assert "no time left" in result["views"][0]["error"].lower()


def test_a_corners_numbers_are_each_read_once():
    from kiln.model_visualizer import _bbox_from_ascii_stl

    began = time.process_time()
    assert _bbox_from_ascii_stl(b"vertex " + b"0" * 16_000) == _BoundingBoxInfo()
    assert time.process_time() - began < 1.0
    box = _bbox_from_ascii_stl(b"vertex 0 .5 -1.5\nvertex 1e1 2.5 +3\n")
    assert (box.dx, box.dy, box.dz) == (10.0, 2.0, 4.5)
