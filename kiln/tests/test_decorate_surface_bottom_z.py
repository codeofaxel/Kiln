"""Tests for decorate_surface on face='bottom': the deboss cuts into the body.

A bottom-face deboss places the text prism with ``z_offset = +depth_mm``, the
mirror of the top face: the requested depth into the body, with its overlap
left proud of the surface.  Every test here except the last reads the
generated SCAD text; :func:`test_every_cardinal_face_carves_the_depth_requested`
compiles real geometry and measures the cut.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kiln.emboss_generator import generate_emboss_scad


def _openscad_available() -> bool:
    try:
        subprocess.run(["openscad", "--version"], capture_output=True, check=True)
        return True
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False


needs_openscad = pytest.mark.skipif(
    not _openscad_available(), reason="OpenSCAD required for real text compiles"
)


def _make_bottom_face(center_z: float = 0.0, w: float = 160.0, h: float = 160.0) -> dict:
    """Fabricate a face descriptor for a tray's exterior bottom."""
    return {
        "face_name": "bottom",
        "center": [0.0, 0.0, center_z],
        "normal": [0.0, 0.0, -1.0],
        "width_mm": w,
        "height_mm": h,
        "area_mm2": w * h,
    }


def _make_top_face(center_z: float = 7.0, w: float = 90.0, h: float = 90.0) -> dict:
    """Fabricate a face descriptor for a coaster's top."""
    return {
        "face_name": "top",
        "center": [0.0, 0.0, center_z],
        "normal": [0.0, 0.0, 1.0],
        "width_mm": w,
        "height_mm": h,
        "area_mm2": w * h,
    }


@needs_openscad
def test_deboss_on_bottom_face_places_prism_inside_material(tmp_path: Path) -> None:
    """The translate Z on a bottom-face deboss should push the prism UP so it
    overlaps with the body material above the face — by exactly the requested
    depth, no more.

    Correct: z_offset = depth_mm, giving Z=[-0.1, 0.8] — 0.8mm into the
    material and 0.1mm proud of the surface, the mirror of the top face.
    """
    # Create a minimal dummy STL so import() in the generated SCAD has a target.
    dummy_stl = tmp_path / "dummy.stl"
    dummy_stl.write_bytes(b"solid dummy\nendsolid dummy\n")

    content_info = {
        "type": "openscad_text",
        "text": "Hello",
        "font": "Liberation Sans",
    }
    face = _make_bottom_face()

    result = generate_emboss_scad(
        model_path=str(dummy_stl),
        content_info=content_info,
        face=face,
        output_dir=str(tmp_path),
        scale=0.7,
        depth_mm=0.8,
        mode="deboss",
    )

    scad = Path(result["scad_path"]).read_text()

    # - translate Z should equal +depth_mm (0.8)
    # - rotate([180, 0, 0]) should be present for bottom face normal
    assert "rotate([180, 0, 0])" in scad, f"Expected bottom-face rotation:\n{scad}"
    # Translate line contains Z=0.800000 (= depth_mm)
    assert "0.800000])" in scad, (
        f"Expected translate Z == +0.8 (depth_mm) for bottom deboss; got:\n{scad}"
    )
    # Pins the prism inside the body, sunk exactly depth_mm, with its
    # overlap left proud of the surface.
    assert "-0.800000])" not in scad, (
        f"Buggy translate Z=-0.8 should no longer be emitted:\n{scad}"
    )
    assert "0.900000])" not in scad, (
        f"Buggy translate Z=+0.9 (extrude_height) cuts 0.1mm too deep:\n{scad}"
    )


@needs_openscad
def test_deboss_on_top_face_still_works(tmp_path: Path) -> None:
    """Top-face deboss places the prism into the body from above."""
    dummy_stl = tmp_path / "dummy.stl"
    dummy_stl.write_bytes(b"solid dummy\nendsolid dummy\n")

    content_info = {
        "type": "openscad_text",
        "text": "Hi",
        "font": "Liberation Sans",
    }
    face = _make_top_face(center_z=7.0)

    result = generate_emboss_scad(
        model_path=str(dummy_stl),
        content_info=content_info,
        face=face,
        output_dir=str(tmp_path),
        scale=0.7,
        depth_mm=0.8,
        mode="deboss",
    )

    scad = Path(result["scad_path"]).read_text()

    # Top face: no rotate needed (normal already +Z)
    assert "rotate([180, 0, 0])" not in scad
    # Translate Z should be cz - depth_mm = 7 - 0.8 = 6.2
    assert "6.200000])" in scad, (
        f"Expected translate Z == cz - depth_mm (6.2) for top deboss; got:\n{scad}"
    )


@needs_openscad
def test_emboss_on_bottom_face_protrudes_outward(tmp_path: Path) -> None:
    """Emboss on a bottom face should protrude AWAY from material (below the
    tray) — z_offset should be 0 so the prism sits at Z=[-h, 0] outside body.
    """
    dummy_stl = tmp_path / "dummy.stl"
    dummy_stl.write_bytes(b"solid dummy\nendsolid dummy\n")

    content_info = {
        "type": "openscad_text",
        "text": "Hi",
        "font": "Liberation Sans",
    }
    face = _make_bottom_face()

    result = generate_emboss_scad(
        model_path=str(dummy_stl),
        content_info=content_info,
        face=face,
        output_dir=str(tmp_path),
        scale=0.7,
        depth_mm=0.8,
        mode="emboss",
    )

    scad = Path(result["scad_path"]).read_text()

    assert "rotate([180, 0, 0])" in scad
    assert "0.000000])" in scad, (
        f"Expected emboss translate Z == cz+0 for bottom; got:\n{scad}"
    )


@needs_openscad
def test_every_cardinal_face_carves_the_depth_requested(tmp_path: Path) -> None:
    """Measure the cut, do not read the SCAD.

    Every cardinal face is debossed at 1.2mm and the cut depth is measured
    on the compiled mesh, within 0.02mm.
    """
    import subprocess

    import numpy as np
    import trimesh

    from kiln.decoration_helpers import emboss_text_lines_on_face

    body_scad = tmp_path / "body.scad"
    body_scad.write_text("cube([60,50,40], center=false);\n")
    body = tmp_path / "body.stl"
    subprocess.run(
        ["openscad", "-o", str(body), str(body_scad)],
        check=True,
        capture_output=True,
        timeout=180,
    )

    requested = 1.2
    # face name -> (axis, outer coordinate, inward sign)
    faces = {
        "top": (2, 40.0, -1),
        "bottom": (2, 0.0, 1),
        "left": (0, 0.0, 1),
        "right": (0, 60.0, -1),
    }
    for face, (axis, outer, inward) in faces.items():
        out = emboss_text_lines_on_face(
            str(body),
            ["AB"],
            face_name=face,
            mode="deboss",
            depth_mm=requested,
            output_dir=str(tmp_path / f"o_{face}"),
        )
        mesh = trimesh.load(out)
        # The body's own outer surfaces must not move.
        assert mesh.bounds[0].tolist() == pytest.approx(
            [0.0, 0.0, 0.0], abs=1e-6
        )
        assert mesh.bounds[1].tolist() == pytest.approx(
            [60.0, 50.0, 40.0], abs=1e-6
        )
        flat = np.abs(mesh.face_normals[:, axis]) > 0.999
        coords = mesh.triangles_center[flat][:, axis]
        recessed = coords[(coords - outer) * inward > 1e-6]
        assert len(recessed) > 0, f"{face}: no recessed floor — nothing carved"
        floor = recessed.min() if inward > 0 else recessed.max()
        measured = abs(floor - outer)
        assert measured == pytest.approx(requested, abs=0.02), (
            f"{face} face carved {measured:.4f}mm for {requested}mm requested"
        )
