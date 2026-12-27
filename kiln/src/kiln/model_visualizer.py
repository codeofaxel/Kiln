"""Universal multi-angle 3D model visualization.

Renders any STL, 3MF, or SCAD file from 6 standard camera angles to PNG
images. Works everywhere — CLI, Claude Desktop, MCP over stdio — because
the output is just PNG files that any multimodal client can display.

This is the universal "show me this model from all angles" capability
that agents and humans use before printing.

Usage::

    from kiln.model_visualizer import visualize_model

    result = visualize_model("/path/to/model.stl")
    for view in result["views"]:
        print(view["angle"], view["path"])
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kiln import _fonts, printed_solid
from kiln import plain_words as _plain_words
from kiln.emboss_generator import _openscad_version_year, get_openscad_version
from kiln.openscad_runner import run_openscad
from kiln.plain_words import listed as _listed
from kiln.preview_render import downscale_png, effective_supersample
from kiln.untrusted_zip import UntrustedZipFile

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Bambu-wrapped 3MF thumbnail fallback
# ---------------------------------------------------------------------------
#
# A sliced archive whose model is not the print, and that Kiln can draw neither
# from a model on record nor from its printed lines, has only the small plate
# pictures its slicer embedded.  They are shown as what they are.

_BAMBU_THUMBNAIL_MAP: list[tuple[str, str, str]] = [
    # (archive_member, angle_label, description)
    (
        "Auxiliaries/.thumbnails/thumbnail_middle.png",
        "isometric",
        "The slicer's own small picture of the plate",
    ),
    (
        "Metadata/top_1.png",
        "top",
        "The slicer's own small picture of the plate, from above",
    ),
    (
        "Metadata/plate_1.png",
        "front",
        "The slicer's own small picture of the plate",
    ),
    (
        "Auxiliaries/.thumbnails/thumbnail_small.png",
        "bottom",
        "The slicer's own smallest picture of the plate",
    ),
]

def _default_output_dir() -> str:
    """A UNIQUE output directory for one visualize call, never shared.

    A fresh subdirectory per call under one shared root.
    """
    from kiln.output_paths import kiln_output_dir

    root = kiln_output_dir("kiln_visualizations")
    return tempfile.mkdtemp(prefix="viz_", dir=root)


def _extract_bambu_thumbnails(
    file_path: str,
    output_dir: str,
    angles: list[str] | None = None,
) -> list[dict]:
    """Extract the slicer-embedded thumbnails from a Bambu-wrapped 3MF.

    Returns a list of view dicts compatible with the ``visualize_model``
    response shape.  Only members that exist in the archive contribute
    views — a missing thumbnail is skipped rather than faked.  When
    *angles* is supplied, thumbnails are filtered to that subset.
    """
    os.makedirs(output_dir, mode=0o700, exist_ok=True)
    stem = Path(file_path).stem
    wanted_angles = {a.lower() for a in angles} if angles else None

    out: list[dict] = []
    try:
        with UntrustedZipFile(file_path, "r") as zf:
            members = set(zf.namelist())
            for member, angle_label, description in _BAMBU_THUMBNAIL_MAP:
                if member not in members:
                    continue
                if wanted_angles is not None and angle_label not in wanted_angles:
                    continue
                # Materialise to a predictable path under output_dir so
                # the caller can Read the image directly.
                png_path = os.path.join(output_dir, f"{stem}_{angle_label}.png")
                with zf.open(member) as src, open(png_path, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                out.append({
                    "angle": angle_label,
                    "description": description,
                    "path": png_path,
                    "source": "bambu_3mf_thumbnail",
                    "archive_member": member,
                })
    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning("Bambu 3MF thumbnail extract failed for %s: %s", file_path, exc)
    return out

# ---------------------------------------------------------------------------
# Camera angles — 6 standard views covering all faces
# ---------------------------------------------------------------------------

_CAMERA_ANGLES: list[tuple[str, str]] = [
    # (label, description) — distance is calculated from bounding box
    # Camera rotation: 7-param format rotX,rotY,rotZ
    # rotX,rotY,rotZ applied to default OpenSCAD view (looking down -Z)
    ("isometric", "3/4 overview showing overall shape"),
    ("wedge_iso", "Pitched-up 3/4 view — optimized for nameplates and angled-canvas products"),
    ("front", "Front face — check symmetry and proportions"),
    ("right", "Right side — check profile and thickness"),
    ("top", "Top-down — check surface features and logo placement"),
    ("bottom", "Bottom-up — check bed adhesion surface and QR codes"),
    ("back", "Rear face — check for artifacts or missing geometry"),
]

# Rotation presets for each angle: (rotX, rotY, rotZ)
# Top/bottom are tilted 15° to show raised and recessed features.
# wedge_iso: a pitched-up 3/4 view for tilted-face products (nameplates,
# awards, desk signs).
_ANGLE_ROTATIONS: dict[str, tuple[float, float, float]] = {
    "isometric": (55, 0, 25),
    "wedge_iso": (55, 0, 35),
    "front": (90, 0, 0),
    "right": (90, 0, 90),
    "top": (15, 0, 0),
    "bottom": (170, 0, 15),
    "back": (90, 0, 180),
}

# Default distance when bounding box detection fails
_DEFAULT_DISTANCE = 250


# Aspect ratio below which a model is "flat": its side views are tilted up by
# _FLAT_TILT_DEGREES so the top face shows.
_FLAT_ASPECT_RATIO = 0.3
_FLAT_TILT_DEGREES = 35

# Aspect ratio above which a model is "tall": its top/bottom views are steepened.
_TALL_ASPECT_RATIO = 1.6


def _adapt_angles_to_bbox(
    bbox: _BoundingBoxInfo,
) -> dict[str, tuple[float, float, float]]:
    """Return angle rotations adjusted for the model's aspect ratio.

    - **Flat models** (z < 0.3 × max(x,y)): side views tilt
      ``_FLAT_TILT_DEGREES`` toward the top so the top face is visible.
    - **Tall models** (z > 1.6 × max(x,y)): top/bottom steepen to 30°.
    - **Cubic-ish models**: keep the defaults.

    Isometric is always a 3/4 overview regardless of aspect ratio.
    """
    dx = max(1e-6, bbox.dx)
    dy = max(1e-6, bbox.dy)
    dz = max(1e-6, bbox.dz)
    planar_max = max(dx, dy)
    aspect = dz / planar_max

    angles = dict(_ANGLE_ROTATIONS)

    if aspect < _FLAT_ASPECT_RATIO:
        # Flat — shift horizontal views to a near-top oblique.
        tilt = 90 - _FLAT_TILT_DEGREES  # e.g. 55° from vertical
        angles["front"] = (tilt, 0, 0)
        angles["right"] = (tilt, 0, 90)
        angles["back"] = (tilt, 0, 180)
    elif aspect > _TALL_ASPECT_RATIO:
        # Tall — pull top/bottom further off-axis to catch detail.
        angles["top"] = (30, 0, 0)
        angles["bottom"] = (150, 0, 15)

    return angles

def _find_openscad() -> str:
    """The OpenSCAD previews are drawn with: the copy every make uses.

    Raises :class:`FileNotFoundError` when no OpenSCAD on this computer will run.
    """
    from kiln.emboss_generator import _find_openscad as find_for_make

    return find_for_make()


def _get_bounding_box(scad_path: str) -> _BoundingBoxInfo:
    """Get model bounding box and return camera center + distance.

    For STL files: parses the binary/ASCII STL header directly.
    For 3MF files: the plate as it prints, every piece where it sits.
    For SCAD files with ``import("...")``: reads the embedded STL path.
    For pure parametric SCAD: compiles to a temp STL via OpenSCAD to get
    the real bounding box.  Falls back to default distance if all else fails.
    """
    try:
        stl_path = None
        if scad_path.lower().endswith((".stl", ".3mf")):
            stl_path = scad_path
        elif scad_path.lower().endswith(".scad"):
            content = Path(scad_path).read_text(encoding="utf-8")
            if 'import("' in content:
                start = content.index('import("') + 8
                end = content.index('"', start)
                stl_path = content[start:end]
            else:
                # Pure parametric SCAD — compile to temp STL to measure bbox.
                stl_path = _compile_scad_for_bbox(scad_path)

        if stl_path and os.path.isfile(stl_path) and stl_path.lower().endswith(".stl"):
            return _distance_from_stl(stl_path)
        if stl_path and os.path.isfile(stl_path) and stl_path.lower().endswith(".3mf"):
            from kiln.threemf_parser import parse_colored_3mf

            return _bbox_from_triangles(parse_colored_3mf(stl_path, placed=True).triangles)

    except Exception:
        logger.debug("Bounding box detection failed", exc_info=True)

    return _BoundingBoxInfo()


def _compile_scad_for_bbox(scad_path: str) -> str | None:
    """Compile a SCAD file to a temporary STL for bounding-box measurement.

    Returns the temp STL path on success, None on failure.  The caller is
    responsible for cleanup — the temp file is created with ``delete=False``
    so it survives the subprocess boundary.
    """
    import tempfile

    try:
        openscad = _find_openscad()
    except FileNotFoundError:
        return None

    fd, tmp_stl = tempfile.mkstemp(suffix=".stl", prefix="kiln_bbox_")
    os.close(fd)
    try:
        result = run_openscad(
            [openscad, "--export-format", "binstl", "-o", tmp_stl, scad_path],
            timeout=30,
            text=False,
            output_path=tmp_stl,
        )
        if result.returncode == 0 and os.path.getsize(tmp_stl) > 84:
            return tmp_stl
    except Exception:
        logger.debug("SCAD bbox compile failed", exc_info=True)
    finally:
        # Clean up temp file if compilation failed or produced empty output.
        if not (os.path.exists(tmp_stl) and os.path.getsize(tmp_stl) > 84):
            with contextlib.suppress(OSError):
                os.unlink(tmp_stl)
    return None


@dataclass
class _BoundingBoxInfo:
    """Bounding box with center, optimal camera distance, and raw extents.

    ``dx``/``dy``/``dz`` are the per-axis extents (max − min), read by
    :func:`_adapt_angles_to_bbox`.
    """

    center_x: float = 0.0
    center_y: float = 0.0
    center_z: float = 0.0
    distance: float = _DEFAULT_DISTANCE
    dx: float = 0.0
    dy: float = 0.0
    dz: float = 0.0


def _bbox_from_ascii_stl(data: bytes) -> _BoundingBoxInfo:
    """Parse ASCII STL vertex lines to compute bounding box."""
    import re

    text = data.decode("utf-8", errors="ignore")
    vertex_re = re.compile(r"vertex\s+([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s+"
                           r"([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s+"
                           r"([-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)")

    min_xyz = [float("inf")] * 3
    max_xyz = [float("-inf")] * 3
    count = 0

    for m in vertex_re.finditer(text):
        x, y, z = float(m.group(1)), float(m.group(2)), float(m.group(3))
        min_xyz[0] = min(min_xyz[0], x)
        min_xyz[1] = min(min_xyz[1], y)
        min_xyz[2] = min(min_xyz[2], z)
        max_xyz[0] = max(max_xyz[0], x)
        max_xyz[1] = max(max_xyz[1], y)
        max_xyz[2] = max(max_xyz[2], z)
        count += 1

    if count == 0:
        return _BoundingBoxInfo()

    dx = max_xyz[0] - min_xyz[0]
    dy = max_xyz[1] - min_xyz[1]
    dz = max_xyz[2] - min_xyz[2]

    import math

    diagonal = math.sqrt(dx * dx + dy * dy + dz * dz)
    distance = max(50.0, min(diagonal * 2.0, 5000.0))

    return _BoundingBoxInfo(
        center_x=(min_xyz[0] + max_xyz[0]) / 2.0,
        center_y=(min_xyz[1] + max_xyz[1]) / 2.0,
        center_z=(min_xyz[2] + max_xyz[2]) / 2.0,
        distance=distance,
        dx=dx, dy=dy, dz=dz,
    )


def _distance_from_stl(stl_path: str) -> _BoundingBoxInfo:
    """Calculate optimal camera distance and center from an STL bounding box."""
    import struct

    data = Path(stl_path).read_bytes()
    if len(data) < 84:
        return _BoundingBoxInfo()

    # Detect ASCII STL: starts with "solid" AND binary size check fails.
    num_triangles = struct.unpack_from("<I", data, 80)[0]
    expected = 84 + num_triangles * 50
    if data[:5] == b"solid" and len(data) != expected:
        # ASCII STL — parse vertex lines for bounding box.
        return _bbox_from_ascii_stl(data)

    if len(data) < expected:
        return _BoundingBoxInfo()

    min_xyz = [float("inf")] * 3
    max_xyz = [float("-inf")] * 3

    for i in range(num_triangles):
        offset = 84 + i * 50 + 12  # skip normal (12 bytes)
        for v in range(3):
            voff = offset + v * 12
            x, y, z = struct.unpack_from("<fff", data, voff)
            min_xyz[0] = min(min_xyz[0], x)
            min_xyz[1] = min(min_xyz[1], y)
            min_xyz[2] = min(min_xyz[2], z)
            max_xyz[0] = max(max_xyz[0], x)
            max_xyz[1] = max(max_xyz[1], y)
            max_xyz[2] = max(max_xyz[2], z)

    dx = max_xyz[0] - min_xyz[0]
    dy = max_xyz[1] - min_xyz[1]
    dz = max_xyz[2] - min_xyz[2]

    # Center of the bounding box — camera target
    cx = (min_xyz[0] + max_xyz[0]) / 2.0
    cy = (min_xyz[1] + max_xyz[1]) / 2.0
    cz = (min_xyz[2] + max_xyz[2]) / 2.0

    # Distance from the 3D diagonal, so elongated shapes are not clipped.
    import math

    diagonal = math.sqrt(dx * dx + dy * dy + dz * dz)
    distance = max(50.0, min(diagonal * 2.0, 5000.0))

    return _BoundingBoxInfo(
        center_x=cx, center_y=cy, center_z=cz,
        distance=distance,
        dx=dx, dy=dy, dz=dz,
    )


def _make_scad_wrapper(
    model_path: str,
    *,
    color: str = "#AAAAAA",
    bbox: _BoundingBoxInfo | None = None,
) -> str:
    """Create a temporary .scad file that imports the model centered at origin.

    For STL/OBJ: uses import() with color(), translated so the bounding
    box center sits at the origin.

    For SCAD: returns the file path directly (no wrapper needed).

    :param color: Hex color string (e.g. "#F72323" for red) or named color.
    :param bbox: Bounding box info for centering.  When ``None`` the model
        is imported without translation (legacy behavior).
    """
    ext = Path(model_path).suffix.lower()

    if ext == ".scad":
        return model_path  # OpenSCAD can render directly

    escaped = model_path.replace("\\", "\\\\").replace('"', '\\"')
    safe_color = color.replace('"', '\\"')
    fd, scad_path = tempfile.mkstemp(suffix=".scad", prefix="kiln_viz_")

    # Center the model at origin so camera framing works for any geometry.
    if bbox and (bbox.center_x != 0 or bbox.center_y != 0 or bbox.center_z != 0):
        tx = -bbox.center_x
        ty = -bbox.center_y
        tz = -bbox.center_z
        with os.fdopen(fd, "w") as fh:
            fh.write(
                f'color("{safe_color}") '
                f'translate([{tx:.2f},{ty:.2f},{tz:.2f}]) '
                f'import("{escaped}");\n'
            )
    else:
        with os.fdopen(fd, "w") as fh:
            fh.write(f'color("{safe_color}") import("{escaped}");\n')

    return scad_path


#: The tone a mark is drawn in so it can be read in a picture of a part that
#: prints in one color.  A shade, not a second filament's color.
MARK_HIGHLIGHT = (58, 58, 62)
#: What the result says when a mark was drawn in that tone.
MARK_HIGHLIGHT_NOTE = (
    "The mark is drawn darker in these pictures so it can be read. The part "
    "itself prints in one color."
)


def _hex_rgb(color: str) -> tuple[int, int, int]:
    text = (color or "").strip().lstrip("#")
    if len(text) == 6:
        try:
            return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
        except ValueError:
            pass
    return (170, 170, 170)


def _mark_highlighted(file_path: str, color: str) -> Any | None:
    """The part at *file_path* with its mark's faces in the highlight tone,
    for a decorated part that carries a current record of which faces the
    mark made.  ``None`` for any other file.  Never raises."""
    try:
        from kiln.decoration_faces import load_decoration_faces, load_mesh_triangles
        from kiln.threemf_parser import ColoredMesh, ColoredTriangle

        record, _why = load_decoration_faces(file_path)
        if record is None:
            return None
        marked = {int(i) for i in record.get("face_indices") or []}
        faces = load_mesh_triangles(file_path)
        if not marked or len(faces) != int(record.get("triangle_count") or -1):
            return None
        base = _hex_rgb(color)
        triangles = [
            ColoredTriangle(
                tuple(map(float, face[0])), tuple(map(float, face[1])), tuple(map(float, face[2])),
                MARK_HIGHLIGHT if index in marked else base,
            )
            for index, face in enumerate(faces)
        ]
        return ColoredMesh(triangles=triangles, colors_found=True, color_count=2)
    except Exception:  # noqa: BLE001 -- no highlight is the plain picture
        logger.debug("mark highlight not drawn for %s", file_path, exc_info=True)
        return None


#: Wall-clock budget for a :func:`visualize_model` call made from inside an MCP
#: tool call, covering every backend together.  Callers without a window pass
#: no deadline.  Env-tunable; 0 disables.
_CALL_BUDGET_S = float(os.environ.get("KILN_VISUALIZE_BUDGET_S", "40") or 0)


def host_window_deadline() -> float | None:
    """The ``deadline`` an MCP tool call hands :func:`visualize_model`.

    A ``time.monotonic()`` instant :data:`_CALL_BUDGET_S` from now, or
    ``None`` when the knob is 0.  Struck once per tool call and passed to
    every render that call makes, so they share one clock.
    """
    return time.monotonic() + _CALL_BUDGET_S if _CALL_BUDGET_S > 0 else None


def _budget_skipped_view(
    label: str, description: str, *, budget_s: float, done: int, total: int,
) -> dict:
    """The view entry for an angle the call's deadline left no time for.

    A deadline already past when the call started is reported as such.
    """
    return {
        "angle": label,
        "description": description,
        "path": None,
        "skipped": "budget",
        "error": (
            "Skipped: no time left in the call's budget when this render started"
            if budget_s < 1.0 else
            f"Skipped: the call's {budget_s:.0f}s time budget ran out "
            f"after {done}/{total} angle(s)"
        ),
    }


def _bbox_from_triangles(triangles: list) -> _BoundingBoxInfo:
    """The camera framing for a parsed colored mesh, the same as the STL path gives its unpainted twin."""
    import struct
    import tempfile

    if not triangles:
        return _BoundingBoxInfo()
    fd, tmp = tempfile.mkstemp(suffix=".stl", prefix="kiln_bbox_")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(b"\0" * 80 + struct.pack("<I", len(triangles)))
            for t in triangles:
                fh.write(struct.pack("<fff", 0.0, 0.0, 0.0))
                for v in (t.v0, t.v1, t.v2):
                    fh.write(struct.pack("<fff", *v))
                fh.write(b"\0\0")
        return _distance_from_stl(tmp)
    except Exception:  # noqa: BLE001 — default framing beats no render
        logger.debug("bbox from triangles failed; default framing", exc_info=True)
        return _BoundingBoxInfo()
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def _shows_nothing(png_path: str) -> bool:
    """True when a drawn picture is one flat color: the background with no
    part on it.  A picture that cannot be read is not judged."""
    try:
        from PIL import Image

        with Image.open(png_path) as picture:
            low, high = zip(*picture.convert("RGB").getextrema(), strict=True)
    except Exception:
        return False
    return low == high


def _empty_pictures_unseated(views: list[dict]) -> None:
    """A view whose picture shows nothing is not a picture of the part: it
    loses its path and says why, so it is never counted as drawn."""
    for view in views:
        path = view.get("path")
        if path and _shows_nothing(path):
            view["path"] = None
            view["error"] = "The picture came out empty: nothing in the file was drawn."


def _sha_of_views(views: list[dict]) -> str:
    """One hash over every PNG a result shows, in view order."""
    import hashlib

    h = hashlib.sha256()
    for view in views:
        try:
            h.update(Path(view["path"]).read_bytes())
        except OSError:
            h.update(str(view.get("path")).encode())
    return h.hexdigest()[:32]


#: Said when the time ran out before one picture of the part was drawn.  The
#: person asked to see their part, so this is all they are told; why is the
#: reply's ``code``, and what to change on the next try is ``retry_note``.
NOT_DRAWN = "Kiln couldn't draw {name} this time. Your file is fine. Try again."

#: Said when no picture was drawn and it was not for lack of time.  Each says
#: what is wrong with the file, as far as Kiln can tell by reading it; the
#: last two are for a file Kiln read without trouble and one it has no
#: reading of.
NOT_DRAWN_EMPTY_FILE = "{name} is an empty file, so there is nothing to draw. Save or export the part again."
NOT_DRAWN_NOT_A_MODEL = (
    "{name} isn't a 3D model Kiln can read. It may be damaged, or another kind of file "
    "saved under this name. Export it again from the program it was made in."
)
NOT_DRAWN_MISTAKE = "{name} has a mistake on line {line}, so it can't be built yet."
NOT_DRAWN_MISTAKE_NO_LINE = "{name} has a mistake in it, so it can't be built yet."
NOT_DRAWN_NO_SHAPE = "{name} builds, but nothing in it makes a shape, so there is nothing to draw."
NOT_DRAWN_FILE_READS = "Kiln couldn't draw {name}, though the file itself reads as a sound 3D model. Try again."
NOT_DRAWN_UNKNOWN = "Kiln couldn't draw {name} and could not tell why. Try again."

#: For the assistant, beside a design file that does not build or draws nothing.
FIX_THE_DESIGN = "Fix this in the design's code, then draw it again: {reason}"
NO_SHAPE_REASON = "the code runs but produces no geometry (nothing is called, or every shape is cut away)"

_MISTAKE_LINE = re.compile(r"(?:Parser error|ERROR)[^\n]*?line (\d+)")
#: What a design names and nothing defines, as the compile lists it.
_LEFT_OUT = re.compile(r"left part of this model out \((missing [^)]*)")


def _why_not_drawn(file_path: str, views: list[dict]) -> tuple[str, str, str | None]:
    """Why no picture was drawn, read from the file itself: the reason code,
    the sentence for the person, and a note for the assistant when the file is
    one it can mend."""
    name = Path(file_path).name
    try:
        if os.path.getsize(file_path) == 0:
            return "FILE_EMPTY", NOT_DRAWN_EMPTY_FILE.format(name=name), None
    except OSError:
        return "RENDER_FAILED", NOT_DRAWN_UNKNOWN.format(name=name), None
    said_by_openscad = " ".join(str(v.get("error") or "") for v in views)
    if file_path.lower().endswith(".scad"):
        if "Parser error" in said_by_openscad or "Can't parse" in said_by_openscad:
            found = _MISTAKE_LINE.search(said_by_openscad)
            sentence = (
                NOT_DRAWN_MISTAKE.format(name=name, line=found.group(1))
                if found else NOT_DRAWN_MISTAKE_NO_LINE.format(name=name)
            )
            reason = f"a syntax error on line {found.group(1)}" if found else "a syntax error OpenSCAD could not place"
            return "DESIGN_HAS_A_MISTAKE", sentence, FIX_THE_DESIGN.format(reason=reason)
        if left_out := _LEFT_OUT.search(said_by_openscad):
            return (
                "DESIGN_HAS_A_MISTAKE", NOT_DRAWN_MISTAKE_NO_LINE.format(name=name),
                FIX_THE_DESIGN.format(reason=left_out.group(1)),
            )
        if any("came out empty" in str(v.get("error") or "") for v in views):
            return (
                "NOTHING_TO_DRAW", NOT_DRAWN_NO_SHAPE.format(name=name),
                FIX_THE_DESIGN.format(reason=NO_SHAPE_REASON),
            )
        return "RENDER_FAILED", NOT_DRAWN_UNKNOWN.format(name=name), None
    try:
        from kiln.mesh_frame import load_mesh

        faces = len(load_mesh(file_path, force="mesh", process=False).faces)
    except Exception:
        faces = 0
    if not faces:
        return "FILE_NOT_A_MODEL", NOT_DRAWN_NOT_A_MODEL.format(name=name), None
    return "RENDER_FAILED", NOT_DRAWN_FILE_READS.format(name=name), None

#: For the assistant, when the time ran out before any picture was drawn.
RETRY_WITH_ONE = "No picture fit in the time this call had. On the next try, ask for one angle."
#: The same, when one angle is what was asked for.
RETRY_LIGHTER = "One picture did not fit in the time this call had: the part is heavy. On the next try, draw a lighter copy of it."

#: Sliced print files that hold printed lines and no model.
_PRINT_FILE_SUFFIXES = frozenset({".gcode", ".gco", ".bgcode"})

#: The pictures a print file drawn from its printed lines is shown in.
LINE_ANGLES = ("isometric", "front", "top")

#: Said beside the slicer's own small pictures, the only pictures of a print
#: file Kiln could not draw.
SLICER_PICTURE_NOTE = (
    "Kiln couldn't draw {name} here ({why}). These are the slicer's own small pictures "
    "of the plate, not a view of the part: they show its outline, not its shape or its colors."
)
NOT_DRAWN_PRINT_FILE = "Kiln couldn't draw {name} here: {why}."


def _with_link(result: dict, target: str, share_link: bool) -> dict:
    """*result* with the browser link for *target* when one can be issued,
    and the still door's ``shown`` field."""
    if share_link:
        from kiln.stage_link import stage_link_for

        link = stage_link_for(target)
        if link:
            result["viewer_url"] = link["viewer_url"]
            result["viewer_expires_at"] = link["expires_at"]
    result["shown"] = _shown_by_the_still_door(result, target)
    return result


def _visualize_print_file(
    file_path: str, *, output_dir: str | None, width: int, height: int, angles: list[str] | None,
    color: str, timeout: int, allow_stage: bool, share_link: bool, deadline: float | None,
    plate_number: int = 1, patient: bool = False,
) -> dict:
    """:func:`visualize_model` for a print file whose model is not the print:
    the model this computer sliced it from when one is on record, else the
    solid its printed lines make (:mod:`kiln.printed_solid`), else the lines
    themselves photographed on the stage, else the slicer's own small
    pictures, said as such.  An archive of several plates is drawn as the
    plate that prints."""
    from kiln import shown_color
    from kiln.preview_evidence import stage_file_for
    from kiln.print_plate import plate_file, plate_words, plates_in

    name = Path(file_path).name
    shown = shown_color.current()
    plates = len(plates_in(file_path))
    if angles and not {x.lower() for x in angles} & {a[0] for a in _CAMERA_ANGLES}:
        return {
            "success": False,
            "error": f"No valid angles in {angles}. Valid: {_listed([a[0] for a in _CAMERA_ANGLES])}",
            "code": "INVALID_ANGLES",
        }
    out_dir = output_dir or _default_output_dir()
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    work = tempfile.mkdtemp(prefix="kiln_print_file_")
    try:
        drawn_file, which = file_path, name
        if plates > 1:
            which = plate_words(file_path, plate_number)
            drawn_file = plate_file(file_path, plate_number)
            if drawn_file is None:
                said = NOT_DRAWN_PRINT_FILE.format(name=name, why=f"it holds {plates} plates and no plate {plate_number}")
                return {"success": False, "error": said, "message": said, "code": "NOT_DRAWN", "file_path": file_path}
        # A link, like the pictures, is to the plate: its page opens on it.
        linked = drawn_file if plates > 1 else file_path
        drawing: dict[str, Any] = {
            "plate_number": plate_number, "output_dir": out_dir, "width": width, "height": height, "angles": angles, "color": color,
            "timeout": timeout, "allow_stage": allow_stage, "deadline": deadline, "patient": patient,
        }
        solid = printed_solid.solid_file(drawn_file, work, colors=shown.filaments if shown is not None else ())
        if plates <= 1:
            # The model it was sliced from draws the same part more finely,
            # when it is the size of what the file prints.
            staged, shows = stage_file_for(file_path)
            if staged and os.path.abspath(staged) != file_path and (solid is None or solid.is_the_size_of(staged)):
                result = visualize_model(staged, share_link=share_link, shown_in=shown, **{**drawing, "plate_number": 1})
                result["shows"] = shows
                return result
        result = _drawn_as_a_solid(solid.path, evidence_for=file_path, **drawing) if solid is not None else None
        if allow_stage and solid is not None and solid.triangles > _PAINTED_TRIANGLES and (
            result is None or result.get("renderer") not in _stage_renderers()
        ):
            # A part this heavy is drawn as a plainer solid.
            os.makedirs(coarse := os.path.join(work, "coarse"), exist_ok=True)
            plainer = printed_solid.solid_file(
                drawn_file, coarse, colors=shown.filaments if shown is not None else (), max_triangles=_PAINTED_TRIANGLES,
            )
            if plainer is not None:
                result = _drawn_as_a_solid(
                    plainer.path, evidence_for=file_path, photograph=False, **drawing,
                ) or result
        if result is not None:
            result["shows"] = printed_solid.SOLID_SAID.format(name=which)
        elif allow_stage:
            result = _drawn_from_lines(
                drawn_file, evidence_for=file_path, which=which, output_dir=out_dir, width=width, height=height,
                angles=angles, deadline=deadline, plate_number=plate_number,
            )
        if result is not None:
            result.update(output_dir=out_dir, file_path=file_path, file_type=Path(file_path).suffix.lower())
            if plates > 1:
                result["plate_number"] = plate_number
            return _with_link(result, linked, share_link)
        why = _why_no_picture(drawn_file, which)
        thumbs = (
            _extract_bambu_thumbnails(file_path, out_dir, angles=angles)
            if file_path.lower().endswith(".3mf") and plates <= 1 else []
        )
        if thumbs:
            said = SLICER_PICTURE_NOTE.format(name=name, why=why)
            result = {
                "success": True, "views": thumbs, "output_dir": out_dir, "file_path": file_path,
                "file_type": ".3mf",
                # The slicer's own embedded plate pictures, not a drawing of the part.
                "renderer": "slicer_thumbnails", "source": "bambu_3mf_thumbnails",
                "rendered": len(thumbs), "failed": 0, "message": said, "not_drawn": said,
            }
            return _with_link(result, file_path, share_link)
        said = NOT_DRAWN_PRINT_FILE.format(name=name, why=why)
        return _with_link(
            {"success": False, "error": said, "message": said, "code": "NOT_DRAWN", "file_path": file_path},
            linked, share_link,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


#: The triangles a solid is painted with where it could not be photographed.
_PAINTED_TRIANGLES = 30_000


def _stage_renderers() -> tuple[str, ...]:
    from kiln.preview_evidence import STAGE_RENDERERS

    return STAGE_RENDERERS


def _drawn_as_a_solid(solid: str, *, evidence_for: str, **drawing: Any) -> dict | None:
    """The model file *solid*, which a print's lines make, as pictures of
    the print at *evidence_for*, or ``None`` when it could not be drawn."""
    from kiln import shown_color

    shown = shown_color.current()
    # A solid of several filaments already carries the colors it is shown in.
    with shown_color.showing(shown if shown is not None and shown.one else None):
        result = _visualize_model(solid, evidence_for=evidence_for, share_link=False, **drawing)
    return result if result.get("success") else None


def _drawn_from_lines(
    drawn_file: str, *, evidence_for: str, which: str, output_dir: str, width: int, height: int,
    angles: list[str] | None, deadline: float | None, plate_number: int = 1,
) -> dict | None:
    """*drawn_file*'s printed lines photographed on the stage, or ``None``."""
    from kiln.preview_evidence import record, sliced_file_prints_something, stage_draws_sliced_files
    from kiln.stage_still import try_render_stage_views

    if not stage_draws_sliced_files() or not sliced_file_prints_something(drawn_file):
        return None
    # Printed lines are photographed one picture at a time, so three by default.
    wanted = {x.lower() for x in angles or LINE_ANGLES}
    selected = [a for a in _CAMERA_ANGLES if a[0] in wanted]
    views = try_render_stage_views(
        drawn_file, selected, dict(_ANGLE_ROTATIONS), output_dir=output_dir, width=width, height=height,
        deadline=deadline,
    )
    if not views:
        return None
    record(
        "png", evidence_for, plate_number=plate_number, renderer="stage", views=len(views),
        shown_sha=_sha_of_views(views),
        picture=str(views[0]["path"]),
    )
    shows = f"the printed lines of {which}, drawn from the sliced file"
    result: dict[str, Any] = {
        "success": True, "views": views, "renderer": "stage", "rendered": len(views), "failed": 0,
        "shows": shows, "from_lines": True,
        "message": f"Rendered {len(views)}/{len(selected)} angles of {shows}.",
    }
    if thinned := views[0].get("drawn"):
        result["drawn"] = thinned
        result["message"] += f" The pictures are {thinned}."
    return result


def _why_no_picture(drawn_file: str, which: str) -> str:
    """Why nothing could be drawn of a print file, as a clause."""
    from kiln.preview_evidence import sliced_file_prints_something, stage_draws_sliced_files

    if not sliced_file_prints_something(drawn_file):
        return f"{which} lays down no plastic that Kiln can read"
    if not stage_draws_sliced_files():
        return "the lines in it aren't labelled, and Kiln's 3D stage isn't on this computer"
    return "Kiln's 3D stage could not be photographed on this computer"


def _holds_plates(file_path: str) -> int:
    """How many sliced plates the archive at *file_path* holds (0 for none)."""
    from kiln.print_plate import plates_in

    return len(plates_in(file_path))


def visualize_model(
    file_path: str,
    *,
    shown_in: Any = None,
    plate_number: int = 1,
    **kwargs: Any,
) -> dict:
    """Still renders of a 3D model (:func:`_visualize_model`'s arguments), a
    print file drawn in the color it will print in.

    *shown_in* is what the print is shown in (:func:`kiln.shown_color.for_print`),
    worked out here without asking a printer when it is not given; the
    result says it in ``shown_in``.  *plate_number* is the plate of a
    several-plate archive that prints."""
    from kiln import shown_color

    path = os.path.abspath(file_path) if file_path else file_path
    ext = Path(path or "").suffix.lower()
    is_print = bool(path) and os.path.isfile(path) and (
        ext in _PRINT_FILE_SUFFIXES or (ext == ".3mf" and _holds_plates(path) > 0)
    )
    if shown_in is None and is_print and not kwargs.get("color"):
        shown_in = shown_color.for_print(path, read_printer=False, plate_number=plate_number)
    if shown_in is not None and not kwargs.get("color") and shown_in.color:
        kwargs["color"] = shown_in.color
    with shown_color.showing(shown_in):
        result = _visualize_model(file_path, plate_number=plate_number, **kwargs)
    if (
        shown_in is not None and shown_in.said and isinstance(result, dict) and result.get("success")
        and result.get("renderer") != "slicer_thumbnails"
    ):
        from kiln.stage_still import stage_paints_lines_in_one_color

        result["shown_in"] = (
            shown_in.said if not result.get("from_lines") or stage_paints_lines_in_one_color()
            else "drawn in colors for each kind of line, not in the filament's"
        )
    if is_print and ext == ".3mf" and isinstance(result, dict) and result.get("success") and not result.get("from_lines"):
        from kiln.multicolor_3mf import print_file_colors_sentence

        said = print_file_colors_sentence(path)
        if said:
            result["colors"] = said
    return result


def _visualize_model(
    file_path: str,
    *,
    evidence_for: str | None = None,
    patient: bool = False,
    photograph: bool = True,
    plate_number: int = 1,
    output_dir: str | None = None,
    width: int = 800,
    height: int = 600,
    angles: list[str] | None = None,
    color: str = "",
    timeout: int = 120,
    allow_stage: bool = True,
    share_link: bool = True,
    deadline: float | None = None,
) -> dict:
    """Still renders of a 3D model — the engine behind the still door.

    Preferred over ``render_multi_view_preview()`` (which produces
    lightweight SVGs) for pictures.  The interactive 3D stage is a
    different door: :mod:`kiln.local_stage`, which ``show_on_stage``
    opens on a file that already exists.

    Render a 3D model from multiple camera angles.

    Args:
        file_path: Path to an STL, 3MF, OBJ, glTF (.glb / .gltf), PLY or SCAD file.
        output_dir: Directory for output PNGs. Defaults to a temp dir.
        width: Image width in pixels.
        height: Image height in pixels.
        angles: Subset of angle labels to render (e.g. ["top", "bottom"]).
            Defaults to all 6 standard angles.
        timeout: Max seconds per OpenSCAD render.
        allow_stage: Whether the three.js stage may serve this render.
            The stage is the right look for a preview a person is shown —
            it draws the plate grid the web viewer draws.  Pass ``False``
            when the image is going somewhere that grid would read as
            part of the model rather than as the room around it, such as
            a 3MF thumbnail bound for a printer's screen.  Controls the
            RENDER only — see *share_link* for the upload.
        share_link: Whether to attach a shareable viewer URL to the
            result.  Doing so uploads the mesh, so a caller that only
            wants pixels — anything embedding the image in a file rather
            than handing a person a link — passes ``False`` and keeps the
            whole call local.  ``allow_stage=False`` alone does NOT stop
            this: the render goes local while the link upload still goes
            out.  While the inline 3D panel is not fetching geometry on
            this connection (``local_stage.panel_fetches_stalled``), the
            result also carries ``stage_fallback`` — the same sentence the
            make results carry — so an agent knows the link is the stage
            today rather than a courtesy.
        deadline: A ``time.monotonic()`` instant by which the WHOLE call,
            every backend included, must be back — or ``None`` (the
            default) for no ceiling at all.  Every backend checks it
            between views; the angles that no longer fit come back as
            skipped entries (``path`` ``None``, ``skipped`` set, an
            ``error`` saying why) and the message names them.  An
            instant, not a duration, so one caller can hand the same
            deadline to several renders.  MCP doors pass
            :func:`host_window_deadline`; see :data:`_CALL_BUDGET_S`.

    Returns:
        Dict with ``success``, ``views`` list, ``output_dir``, and metadata.
    """
    # Seconds this call was given, for the report; a spent deadline is 0 s.
    budget_s = max(0.0, deadline - time.monotonic()) if deadline is not None else 0.0

    file_path = os.path.abspath(file_path)
    if not os.path.isfile(file_path):
        return {
            "success": False,
            "error": f"File not found: {file_path}",
            "code": "FILE_NOT_FOUND",
        }

    ext = Path(file_path).suffix.lower()
    from kiln.drawable_mesh import DRAWABLE_MESH_SUFFIXES, needs_copy

    supported = DRAWABLE_MESH_SUFFIXES | {".scad", *_PRINT_FILE_SUFFIXES}
    if ext not in supported:
        return {
            "success": False,
            "error": f"Unsupported file type '{ext}'. Supported: {', '.join(sorted(supported))}",
            "code": "UNSUPPORTED_FORMAT",
        }

    # A print file whose model is not the print (none, a placeholder, or one
    # its plate does not print) is drawn as the stage draws it.
    from kiln.stage_link import drawn_from_lines

    if ext in _PRINT_FILE_SUFFIXES or (
        ext == ".3mf" and (_holds_plates(file_path) > 1 or drawn_from_lines(file_path))
    ):
        return _visualize_print_file(
            file_path, output_dir=output_dir, width=width, height=height, angles=angles,
            color=color, timeout=timeout, allow_stage=allow_stage, share_link=share_link, deadline=deadline,
            plate_number=plate_number, patient=patient,
        )

    # ------------------------------------------------------------------
    # Colored 3MF — per-face colors.  With the stage allowed, the stage
    # backends draw it first; the colored renderer is the fallback.
    # ------------------------------------------------------------------
    colored_mesh = None
    mark_highlighted = False
    if needs_copy(file_path):
        # A glTF or PLY: the stage reads it as it is; the colored renderer
        # draws its stated colors, and OpenSCAD an STL copy of it.
        from kiln.drawable_mesh import colored_mesh as _read_colors

        colored_mesh = _read_colors(file_path)
    if ext in (".stl", ".obj"):
        # A part with a mark in its own color: the mark's faces are drawn in a darker
        # tone so its words can be read.
        colored_mesh = _mark_highlighted(file_path, color)
        mark_highlighted = colored_mesh is not None
    from kiln.shown_color import one_color

    if ext == ".3mf" and not one_color():
        try:
            from kiln.colored_renderer import render_colored_mesh_multi_angle
            from kiln.threemf_parser import parse_colored_3mf

            mesh = parse_colored_3mf(file_path, placed=True)
            if mesh.colors_found and allow_stage:
                logger.debug(
                    "3MF has per-face colors (%d unique) — stage first, colored renderer after",
                    mesh.color_count,
                )
                colored_mesh = mesh
            elif mesh.colors_found:
                logger.debug(
                    "3MF has per-face colors (%d unique) — using colored renderer",
                    mesh.color_count,
                )
                colored_views = render_colored_mesh_multi_angle(
                    mesh.triangles,
                    output_dir=output_dir,
                    width=width,
                    height=height,
                    angles=angles,
                )
                _empty_pictures_unseated(colored_views)
                successful = [v for v in colored_views if v.get("path")]
                failed = [v for v in colored_views if not v.get("path")]
                return {
                    "success": len(successful) > 0,
                    "views": colored_views,
                    "output_dir": output_dir or _default_output_dir(),
                    "file_path": file_path,
                    "file_type": ext,
                    # The engine that drew the pixels.
                    "renderer": "colored_mesh",
                    "rendered": len(successful),
                    "failed": len(failed),
                    "message": (
                        f"Rendered {len(successful)}/{len(colored_views)} angles "
                        f"for {Path(file_path).name} with per-face colors. "
                        + (
                            "View ALL angles to check: shape, proportions, surface "
                            "features, bottom flatness, and color placement."
                            if len(successful) == len(colored_views)
                            else f"{len(failed)} angle(s) failed to render."
                        )
                    ),
                }
            # No colors — fall through to OpenSCAD for uniform gray render
            if colored_mesh is None:
                logger.debug("3MF has no per-face colors — falling through to OpenSCAD")
        except ImportError:
            logger.debug("Colored renderer not available — falling through to OpenSCAD")
        except Exception:  # noqa: BLE001
            logger.debug("Colored 3MF parse/render failed — falling through to OpenSCAD", exc_info=True)


    # Select angles
    if angles:
        angle_set = {a.lower() for a in angles}
        selected = [a for a in _CAMERA_ANGLES if a[0] in angle_set]
        if not selected:
            return {
                "success": False,
                "error": f"No valid angles in {angles}. Valid: {_listed([a[0] for a in _CAMERA_ANGLES])}",
                "code": "INVALID_ANGLES",
            }
    else:
        selected = _CAMERA_ANGLES

    # Output directory
    if output_dir is None:
        output_dir = _default_output_dir()
    os.makedirs(output_dir, mode=0o700, exist_ok=True)

    # Compute bounding box BEFORE creating the wrapper (needs the raw STL).
    # We use it both to center the model in the wrapper and to set camera distance.
    render_color = color if color else "#AAAAAA"

    copies = contextlib.ExitStack()
    if colored_mesh is not None:
        # The parsed triangles already say where the part is; no OpenSCAD
        # export is needed for a bbox, and no SCAD wrapper — the stage and
        # the colored renderer both read the file itself.
        bbox = _bbox_from_triangles(colored_mesh.triangles)
        scad_path = file_path
        is_wrapper = False
    else:
        # OpenSCAD imports STL, OBJ and 3MF only: a glTF or PLY goes in as
        # an STL copy, held until the last view is drawn.
        from kiln.drawable_mesh import stl_copy

        try:
            scad_source = copies.enter_context(stl_copy(file_path))
        except Exception as exc:  # noqa: BLE001 -- an unreadable file is said, not raised
            copies.close()
            return {
                "success": False,
                "error": f"Kiln could not read {Path(file_path).name}: {_plain_words.sentence(exc)}",
                "code": "UNREADABLE_MESH",
            }
        # Pre-compute bbox from raw file for centering.
        _raw_scad = _make_scad_wrapper(scad_source, color=render_color)
        bbox = _get_bounding_box(_raw_scad)
        if _raw_scad != scad_source:
            with contextlib.suppress(OSError):
                os.unlink(_raw_scad)

        # Create the centered wrapper using the bbox.
        scad_path = _make_scad_wrapper(scad_source, color=render_color, bbox=bbox)
        is_wrapper = scad_path != file_path

    # Aspect-ratio-adaptive angle selection: flat models tilt side views
    # up so the top decoration is visible; tall models steepen top/bottom.
    angle_rotations = _adapt_angles_to_bbox(bbox)

    logger.debug(
        "Camera: bbox_center=(%.1f,%.1f,%.1f) dims=(%.1fx%.1fx%.1f) "
        "distance=%.1f aspect_z=%.2f",
        bbox.center_x, bbox.center_y, bbox.center_z,
        bbox.dx, bbox.dy, bbox.dz,
        bbox.distance,
        bbox.dz / max(1e-6, max(bbox.dx, bbox.dy)),
    )

    # Supersample: render oversized, then Lanczos-downscale to the
    # requested size for crisp, anti-aliased edges (shared helper so one
    # knob governs every OpenSCAD preview surface). effective_supersample
    # degrades to 1 without Pillow, so output is always the requested size.
    ss = effective_supersample()
    img_w, img_h = width * ss, height * ss

    try:
        views: list[dict] = []
        stem = Path(file_path).stem

        # Stage-look backends, in order: the browser photograph of the shared stage
        # (kiln.stage_still), then the software painter (kiln.stage_paint).  A miss
        # falls through to the OpenSCAD loop.  One result never mixes looks.
        used_stage = False
        stage_renderer = None
        from kiln.stage_still import try_render_stage_views

        stage_views = try_render_stage_views(
            file_path,
            selected,
            angle_rotations,
            output_dir=output_dir,
            width=width,
            height=height,
            color=color,
            deadline=deadline,
            **({"patient": True} if patient else {}),
        ) if allow_stage and photograph else None
        if stage_views:
            stage_renderer = "stage"
        elif allow_stage:
            # For a part known to carry colors the painter paints them or declines, and
            # the colored renderer below draws it instead.
            from kiln.stage_paint import try_paint_stage_views

            stage_views = try_paint_stage_views(
                file_path,
                selected,
                angle_rotations,
                output_dir=output_dir,
                width=width,
                height=height,
                color=color,
                deadline=deadline,
                require_colors=colored_mesh is not None,
                face_colors=(
                    [t.color for t in colored_mesh.triangles] if mark_highlighted else None
                ),
            )
            if stage_views:
                stage_renderer = "stage_paint"

        def skip_view(label: str, description: str) -> dict:
            return _budget_skipped_view(
                label, description, budget_s=budget_s,
                done=sum(1 for v in views if v.get("path")), total=len(selected),
            )

        if stage_views:
            views = list(stage_views)
            used_stage = True
            # Angles a backend left under the deadline are reported as skipped.
            done = {v["angle"] for v in views}
            for label, description in selected:
                if label not in done:
                    views.append(skip_view(label, description))

        # Nothing left to draw when the stage already produced every view.
        openscad_views = [] if used_stage else selected

        # A painted part the stage declined: the colored renderer draws
        # the remaining angles.  OpenSCAD never sees a painted 3MF.
        used_colored = False
        if openscad_views and colored_mesh is not None:
            from kiln.colored_renderer import render_colored_mesh_multi_angle

            views.extend(render_colored_mesh_multi_angle(
                colored_mesh.triangles,
                output_dir=output_dir,
                width=width,
                height=height,
                angles=[label for label, _ in openscad_views],
            ))
            openscad_views = []
            used_colored = True

        # Out of budget before OpenSCAD is resolved: the remaining views are skipped.
        if openscad_views and deadline is not None and time.monotonic() >= deadline:
            for label, description in openscad_views:
                views.append(skip_view(label, description))
            openscad_views = []

        # OpenSCAD is resolved only when a view still needs it.
        openscad = None
        _use_manifold = False
        if openscad_views:
            try:
                openscad = _find_openscad()
            except FileNotFoundError as exc:
                return {"success": False, "error": _plain_words.sentence(exc), "code": "OPENSCAD_NOT_FOUND", **_plain_words.detail_field(exc)}
            # Detect version once for manifold flag — safe to fail
            try:
                _ver = get_openscad_version(openscad)
                _use_manifold = _openscad_version_year(_ver) >= 2024
            except Exception:  # noqa: BLE001
                pass

        for label, description in openscad_views:
            # The view in flight gets only what is left of the budget.
            view_timeout: float = timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    views.append(skip_view(label, description))
                    continue
                view_timeout = min(timeout, remaining)
            budget_cut = view_timeout < timeout
            rx, ry, rz = angle_rotations[label]
            # Model is now centered at origin via translate in the wrapper,
            # so camera targets 0,0,0 with the computed distance.
            camera = f"0,0,0,{rx},{ry},{rz},{bbox.distance:.0f}"
            png_path = os.path.join(output_dir, f"{stem}_{label}.png")

            cmd = [
                openscad,
                "--preview",
                "-o", png_path,
                f"--imgsize={img_w},{img_h}",
                f"--camera={camera}",
                "--viewall",
                "--colorscheme=DeepOcean",
            ]
            if _use_manifold:
                cmd.append("--backend=manifold")
            cmd.append(scad_path)

            logger.debug("Rendering %s view: %s", label, " ".join(cmd))

            try:
                result = run_openscad(
                    cmd, timeout=view_timeout, output_path=png_path,
                )
            except subprocess.TimeoutExpired:
                # Logged as well as returned.
                logger.error(
                    "OpenSCAD render timed out after %.0fs (view %s, %s)%s",
                    view_timeout, label, scad_path,
                    " — visualize_model budget spent" if budget_cut else "",
                )
                views.append({
                    "angle": label,
                    "description": description,
                    "path": None,
                    "timed_out": True,
                    "error": (
                        f"Render timed out after {view_timeout:.0f}s"
                        + (
                            f" — the call's {budget_s:.0f}s time budget ran out"
                            if budget_cut else ""
                        )
                    ),
                })
                continue

            if result.returncode != 0:
                stderr = (result.stderr or "").strip()[:200]
                logger.error(
                    "OpenSCAD render failed (exit %s, view %s, %s): %s",
                    result.returncode, label, scad_path, stderr,
                )
                views.append({
                    "angle": label,
                    "description": description,
                    "path": None,
                    "error": f"OpenSCAD failed (exit {result.returncode}): {stderr}",
                })
                continue

            if not os.path.isfile(png_path) or os.path.getsize(png_path) == 0:
                logger.error(
                    "OpenSCAD render produced empty output (view %s, %s)",
                    label, scad_path,
                )
                views.append({
                    "angle": label,
                    "description": description,
                    "path": None,
                    "error": "Render produced empty output",
                })
                continue

            # Downscale to the requested size; on failure the oversized image is kept.
            if ss > 1:
                downscale_png(png_path, width, height)

            views.append({
                "angle": label,
                "description": description,
                "path": png_path,
            })

        _empty_pictures_unseated(views)
        successful = [v for v in views if v.get("path")]
        failed = [v for v in views if not v.get("path")]
        # Skipped angles count as failed and are also reported apart.
        skipped = [v for v in failed if v.get("skipped")]
        broken = len(failed) - len(skipped)
        if skipped:
            spent = (
                "there was no time left in the call's budget when this render "
                "started"
                if budget_s < 1.0 else
                f"the call's {budget_s:.0f}s time budget ran out after "
                f"{len(successful)} angle(s)"
            )
            outcome = (
                f"{len(skipped)} angle(s) skipped "
                f"({', '.join(v['angle'] for v in skipped)}): {spent}.  Ask for "
                "fewer angles or a smaller size, or raise "
                "KILN_VISUALIZE_BUDGET_S if the client's request window allows it."
                + (f"  {broken} angle(s) failed to render." if broken else "")
            )
        elif failed:
            outcome = f"{len(failed)} angle(s) failed to render."
        else:
            outcome = (
                "View ALL angles to check: shape, proportions, surface features, "
                "bottom flatness, and any artifacts before printing."
            )

        # Every result that succeeds carries the turn-it-over stage link on its
        # envelope (not on the view dicts inside it); uploads are cached by content
        # in stage_link.
        result = {
            "success": len(successful) > 0,
            "views": views,
            "output_dir": output_dir,
            "file_path": file_path,
            "file_type": ext,
            # Which engine produced the pixels: "stage", "stage_paint", "colored_mesh" or "openscad".
            "renderer": stage_renderer if used_stage else ("colored_mesh" if used_colored else "openscad"),
            "rendered": len(successful),
            "failed": len(failed),
            "skipped": len(skipped),
            "budget_s": budget_s,
            "message": (
                f"Rendered {len(successful)}/{len(views)} angles for {Path(file_path).name}. "
                + outcome
            ),
        }
        if not successful:
            # Nothing was drawn: one plain sentence, a reason, and (out of
            # time) what the assistant changes on the next try.
            # The view in flight when the time ran out is out of time too, not
            # a drawing that failed.
            out_of_time = all(v.get("skipped") or v.get("timed_out") for v in failed)
            if out_of_time:
                why, said = "RENDER_TIMEOUT", NOT_DRAWN.format(name=Path(file_path).name)
                note = RETRY_WITH_ONE if len(selected) > 1 else RETRY_LIGHTER
            else:
                why, said, note = _why_not_drawn(file_path, views)
            # The count and what happened to each angle stay, as the detail.
            result.update(error=said, detail=result["message"], message=said, code=why)
            if note:
                result["retry_note"] = note
        if mark_highlighted and used_colored:
            result["mark_highlight"] = MARK_HIGHLIGHT_NOTE
        from kiln.openscad_setup import attach_set_up_note

        attach_set_up_note(result)
        if successful:
            # Record the render for the print gate: the look drawn, a hash of the pixels
            # shown, and the first picture.
            from kiln.preview_evidence import record as _record_evidence

            _record_evidence(
                "png", evidence_for or file_path, plate_number=plate_number, renderer=result["renderer"],
                views=len(successful),
                shown_sha=_sha_of_views(successful), picture=str(successful[0]["path"]),
            )

        if not share_link:
            # No link: attaching one uploads the mesh.
            result["shown"] = _shown_by_the_still_door(result, file_path)
            return result

        from kiln.stage_link import attach_stage_link

        result = attach_stage_link(result, file_path)
        # While the inline panel's fetches are not arriving, the result says the link is the stage.
        try:
            from kiln.local_stage import panel_fetch_fallback_note

            note = panel_fetch_fallback_note()
        except Exception:  # noqa: BLE001 — furniture, never a failed render
            note = None
        if note:
            result["stage_fallback"] = note
        result["shown"] = _shown_by_the_still_door(result, file_path)
        return result

    finally:
        if is_wrapper:
            with contextlib.suppress(OSError):
                os.unlink(scad_path)
        copies.close()


def _shown_by_the_still_door(result: dict, file_path: str) -> dict[str, str]:
    """The same ``shown`` field the stage's make results carry, from the
    still door's point of view: a link when one rode, else the still —
    and whether that still is the stage's own look (which signs off a
    print) or a raw render (which only inspects).  One vocabulary."""
    from pathlib import Path as _Path

    file = _Path(file_path).name
    if result.get("viewer_url"):
        return {
            "door": "link", "file": file,
            "reason": "a browser stage link was issued for these bytes: hand the user the viewer_url",
        }
    if not result.get("success"):
        return {"door": "none", "file": file, "reason": "no render succeeded"}
    from kiln.preview_evidence import STAGE_RENDERERS

    renderer = result.get("renderer") or "unknown"
    if renderer == "slicer_thumbnails":
        reason = "the slicer's own small pictures of the plate, not a view of the part: not a sign-off"
    elif renderer in STAGE_RENDERERS:
        reason = (
            f"static renders in the stage's own look ({renderer}); they sign "
            "off a print where no 3D panel can be shown to the person"
        )
    else:
        reason = (
            f"static renders from the raw {renderer} renderer — inspection "
            "only, not a sign-off"
        )
    return {"door": "still", "file": file, "reason": reason}


# ---------------------------------------------------------------------------
# Side-by-side comparison rendering
# ---------------------------------------------------------------------------

_LABEL_HEIGHT = 30
_LABEL_BG = (51, 51, 51)  # #333333
_LABEL_FG = (255, 255, 255)
_DEFAULT_LABELS = ["A", "B", "C", "D"]


def compare_renders(
    paths: list[str],
    *,
    labels: list[str] | None = None,
    angle: str = "isometric",
    width: int = 800,
    height: int = 600,
    colors: list[str] | None = None,
    output_path: str | None = None,
    timeout: int = 120,
    deadline: float | None = None,
) -> dict:
    """Render 2-4 models side by side in a single comparison image.

    Each model is rendered at the same camera angle using
    :func:`visualize_model`, then stitched into a single PNG with text
    labels beneath each render.  Useful for comparing texture variants,
    design iterations, before/after decoration, or material options.

    :param paths: 2-4 file paths (STL, 3MF, OBJ, or SCAD).
    :param labels: Custom labels for each model.  Defaults to A, B, C, D.
    :param angle: Camera angle for all renders.  One of ``isometric``,
        ``front``, ``right``, ``top``, ``bottom``, ``back``.
    :param width: Per-model image width in pixels.
    :param height: Per-model image height in pixels.
    :param colors: Optional hex color per model (e.g. ``["#F72323", "#2323F7"]``).
    :param output_path: Path for the final comparison PNG.  Defaults to a
        temp file.
    :param timeout: Max seconds per individual OpenSCAD render.
    :returns: Dict with ``success``, ``comparison_path``, ``models`` list,
        and metadata.
    """
    # --- Validate inputs ---------------------------------------------------
    if not isinstance(paths, list) or len(paths) < 2:
        return {
            "success": False,
            "error": "`compare_renders` requires 2-4 file paths.",
            "code": "INVALID_COUNT",
        }
    if len(paths) > 4:
        return {
            "success": False,
            "error": f"Too many paths ({len(paths)}). Maximum is 4.",
            "code": "INVALID_COUNT",
        }

    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        return {
            "success": False,
            "error": f"File(s) not found: {', '.join(missing)}",
            "code": "FILE_NOT_FOUND",
        }

    valid_angles = {a[0] for a in _CAMERA_ANGLES}
    if angle.lower() not in valid_angles:
        return {
            "success": False,
            "error": f"Invalid angle '{angle}'. Valid: {_listed(sorted(valid_angles))}",
            "code": "INVALID_ANGLE",
        }

    use_labels = list(labels) if labels else _DEFAULT_LABELS[: len(paths)]
    if len(use_labels) < len(paths):
        # Pad with defaults if caller provided fewer labels than paths
        use_labels.extend(_DEFAULT_LABELS[len(use_labels) : len(paths)])

    use_colors = list(colors) if colors else [""] * len(paths)
    if len(use_colors) < len(paths):
        use_colors.extend([""] * (len(paths) - len(use_colors)))

    # --- Render each model individually ------------------------------------
    models: list[dict] = []
    render_paths: list[str | None] = []

    for idx, fpath in enumerate(paths):
        color_kwarg: dict[str, str] = {}
        if use_colors[idx]:
            color_kwarg["color"] = use_colors[idx]

        # The same deadline instant for every model.
        result = visualize_model(
            fpath,
            angles=[angle.lower()],
            width=width,
            height=height,
            timeout=timeout,
            deadline=deadline,
            **color_kwarg,
        )

        model_info: dict = {
            "path": fpath,
            "label": use_labels[idx],
            "render_path": None,
            "error": None,
        }

        # A view entry says whether the angle broke or was skipped for time.
        views = result.get("views") or []
        if views:
            view = views[0]
            model_info["render_path"] = view.get("path")
            if not view.get("path"):
                model_info["error"] = view.get("error", "Render failed")
                if view.get("skipped"):
                    model_info["skipped"] = view["skipped"]
        else:
            model_info["error"] = result.get("error", "Render failed")

        models.append(model_info)
        render_paths.append(model_info["render_path"])

    successful_renders = [p for p in render_paths if p is not None]
    skipped_models = [m for m in models if m.get("skipped")]
    if not successful_renders:
        return {
            "success": False,
            "error": (
                "No model rendered: the call's time budget ran out before "
                "the first finished."
                if len(skipped_models) == len(models)
                else "All renders failed. Check that OpenSCAD is installed."
            ),
            "code": "RENDER_ERROR",
            "models": models,
        }

    # --- Stitch into a single comparison image -----------------------------
    try:
        from PIL import Image, ImageDraw  # noqa: I001
    except ImportError:
        # PIL not available — return individual paths as fallback
        return {
            "success": True,
            "comparison_path": None,
            "models": models,
            "angle": angle.lower(),
            "width": width,
            "height": height,
            "stitched": False,
            "note": (
                "Pillow is not installed — returning individual render paths. "
                "Install with: pip install Pillow"
            ),
            "message": (
                f"Rendered {len(successful_renders)}/{len(paths)} models at "
                f"'{angle}' angle. Install Pillow to get a single comparison image."
            ),
        }

    n = len(paths)
    # 2x2 grid for 4 models, otherwise single row
    if n == 4:
        cols, rows = 2, 2
    else:
        cols, rows = n, 1

    canvas_w = cols * width
    canvas_h = rows * (height + _LABEL_HEIGHT)
    canvas = Image.new("RGB", (canvas_w, canvas_h), color=(0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    # Labels must draw even on a host with no real face, so load_font,
    # which falls back to PIL's built-in one.
    font = _fonts.load_font(16)

    for idx in range(n):
        if n == 4:
            col = idx % 2
            row = idx // 2
        else:
            col = idx
            row = 0

        x_offset = col * width
        y_offset = row * (height + _LABEL_HEIGHT)

        # Paste render or draw placeholder
        rpath = render_paths[idx]
        if rpath and os.path.isfile(rpath):
            with Image.open(rpath) as img:
                img = img.convert("RGB")
                if img.size != (width, height):
                    resample = getattr(Image, "Resampling", Image).LANCZOS
                    img = img.resize((width, height), resample)
                canvas.paste(img, (x_offset, y_offset))
        else:
            # Dark placeholder for failed renders
            draw.rectangle(
                [x_offset, y_offset, x_offset + width, y_offset + height],
                fill=(30, 30, 30),
            )
            draw.text(
                (x_offset + width // 2, y_offset + height // 2),
                "render failed",
                fill=(100, 100, 100),
                font=font,
                anchor="mm",
            )

        # Draw label strip
        label_y = y_offset + height
        draw.rectangle(
            [x_offset, label_y, x_offset + width, label_y + _LABEL_HEIGHT],
            fill=_LABEL_BG,
        )
        label_text = use_labels[idx] if idx < len(use_labels) else _DEFAULT_LABELS[idx]
        draw.text(
            (x_offset + width // 2, label_y + _LABEL_HEIGHT // 2),
            label_text,
            fill=_LABEL_FG,
            font=font,
            anchor="mm",
        )

    # Save the comparison image
    if output_path is None:
        fd, output_path = tempfile.mkstemp(
            suffix=".png", prefix="kiln_compare_",
        )
        os.close(fd)

    canvas.save(output_path, "PNG")

    return {
        "success": True,
        "comparison_path": output_path,
        "models": models,
        "angle": angle.lower(),
        "width": canvas_w,
        "height": canvas_h,
        "stitched": True,
        "layout": f"{cols}x{rows}",
        "message": (
            f"Compared {len(paths)} models side by side at '{angle}' angle. "
            f"{len(successful_renders)}/{len(paths)} rendered successfully."
            + (
                f" {len(skipped_models)} model(s) skipped "
                f"({', '.join(m['label'] for m in skipped_models)}): "
                "the call's time budget ran out."
                if skipped_models else ""
            )
        ),
    }
