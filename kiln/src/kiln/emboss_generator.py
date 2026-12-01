"""OpenSCAD code generation for embossing/debossing images onto 3D models.

Core engine for the ``decorate_surface`` MCP tool.  Generates ``.scad``
files that apply SVG, heightmap (PGM), or OpenSCAD ``text()`` content to
a specified face of an STL/OBJ model, then optionally compiles the result
to STL via the OpenSCAD CLI.

Only Python stdlib is used.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kiln import _vec
from kiln import plain_words as _plain_words
from kiln.openscad_runner import crashed_on_startup, run_openscad
from kiln.quoted_text import fence

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# OpenSCAD version cache — checked once per session
# ---------------------------------------------------------------------------

#: Cached detected OpenSCAD version string, e.g. ``"2024.12.19"``.
#: ``None`` means not yet checked; ``""`` means check failed / not found.
_openscad_version_cache: str | None = None

#: Set to True after the first successful Manifold compile so the benchmark
#: message is only logged once per process lifetime.
_manifold_benchmarked: bool = False

#: Set to True after the first outdated-version warning so it only fires once
#: per process lifetime.
_upgrade_warned: bool = False

#: Per-process OpenSCAD executable probe cache. Values are ``(ok, reason)``.
_openscad_probe_cache: dict[str, tuple[bool, str | None]] = {}

_OPENSCAD_MIN_VERSION_YEAR = 2024
_OPENSCAD_UPGRADE_INSTRUCTIONS = (
    "  macOS: brew install --cask openscad@snapshot\n"
    "  Linux: sudo snap install openscad --edge\n"
    "  Windows: Download from https://openscad.org/downloads#snapshots"
)
_OPENSCAD_UPGRADE_MSG = (
    "This OpenSCAD build is outdated: it is far slower (no Manifold backend) and "
    "silently fails SVG booleans (an SVG logo in difference() produces no "
    "geometry). Upgrade to a current build: "
    "brew install --cask openscad@snapshot  (macOS) "
    "or https://openscad.org/downloads#snapshots"
)


def _detect_openscad_version(binary: str) -> str:
    """Run ``openscad --version`` and return the version string.

    Returns the raw version token (e.g. ``"2024.12.19"``) or ``""`` on
    failure.  Result is not cached here — callers manage the cache.
    """
    try:
        result = run_openscad([binary, "--version"], timeout=10)
        # OpenSCAD prints e.g. "OpenSCAD version 2024.12.19" to stderr
        output = result.stderr.strip() or result.stdout.strip()
        match = re.search(r"(\d{4}\.\d+(?:\.\d+)?)", output)
        if match:
            return match.group(1)
    except Exception:  # noqa: BLE001
        pass
    return ""


def _probe_openscad_runs(path: str) -> tuple[bool, str | None]:
    """Return whether an OpenSCAD binary can execute on this host."""
    cached = _openscad_probe_cache.get(path)
    if cached is not None:
        return cached

    try:
        # The retry matters more here than anywhere else, because this
        # verdict is CACHED for the life of the process.  A startup
        # segfault on --version would be filed as "this binary cannot
        # execute", and from then on Kiln tells the user OpenSCAD is
        # broken or missing — one unlucky launch poisoning every emboss
        # for the rest of the session.
        result = run_openscad([path, "--version"], timeout=5)
    except subprocess.TimeoutExpired:
        probed = (False, "openscad --version timed out after 5s")
        _openscad_probe_cache[path] = probed
        return probed
    except OSError as exc:
        probed = (False, str(exc) or exc.__class__.__name__)
        _openscad_probe_cache[path] = probed
        return probed
    except subprocess.SubprocessError as exc:
        probed = (False, str(exc) or exc.__class__.__name__)
        _openscad_probe_cache[path] = probed
        return probed

    output = (result.stderr or "").strip() or (result.stdout or "").strip()
    if result.returncode != 0:
        reason = output or f"openscad --version exited with status {result.returncode}"
        probed = (False, reason)
        _openscad_probe_cache[path] = probed
        return probed
    if not output:
        probed = (False, "openscad --version produced no output")
        _openscad_probe_cache[path] = probed
        return probed
    if not re.search(r"\bOpenSCAD\b", output, re.IGNORECASE):
        probed = (False, f"unexpected openscad --version output: {output[:200]}")
        _openscad_probe_cache[path] = probed
        return probed

    probed = (True, None)
    _openscad_probe_cache[path] = probed
    return probed


def _openscad_sandbox_hint(reasons: list[str]) -> str:
    """Return a Codex/sandbox hint for Qt CPU-feature probe failures."""
    joined = "\n".join(reasons).lower()
    cpu_probe_markers = [
        "neon",
        "bad cpu type",
        "incompatible processor",
        "qdetectcpufeatures",
        "qt build requires",
    ]
    if not any(marker in joined for marker in cpu_probe_markers):
        return ""
    return (
        "OpenSCAD is installed but Qt could not verify required CPU features "
        "from this launch environment. In Codex, approve running the Kiln "
        "generation command outside the sandbox, or run the generation step "
        "from a normal terminal.\n"
    )


def get_openscad_version(binary: str | None = None) -> str:
    """Return the cached OpenSCAD version string, detecting it if needed.

    Checks the version once per process lifetime and caches the result.
    Returns ``""`` if detection fails.
    """
    global _openscad_version_cache  # noqa: PLW0603
    if _openscad_version_cache is not None:
        return _openscad_version_cache
    if binary is None:
        try:
            binary = _find_openscad()
        except FileNotFoundError:
            _openscad_version_cache = ""
            return ""
    _openscad_version_cache = _detect_openscad_version(binary)
    return _openscad_version_cache


def _openscad_version_year(version: str) -> int:
    """Extract the year component from a version string like ``"2024.12.19"``."""
    if not version:
        return 0
    try:
        return int(version.split(".")[0])
    except (ValueError, IndexError):
        return 0


# ---------------------------------------------------------------------------
# Material-aware depth defaults (mm)
# ---------------------------------------------------------------------------

MATERIAL_DEPTHS: dict[str, float] = {
    "PLA": 0.6,
    "PETG": 0.8,
    "ABS": 0.7,
    "TPU": 1.2,
    "Nylon": 0.8,
    "Resin": 0.3,
}

_DEFAULT_DEPTH_MM = 0.8


def get_default_depth(material: str) -> float:
    """Return the recommended emboss/deboss depth for *material*.

    The name is matched whatever its case and surrounding spaces ("tpu",
    " Nylon ").  Falls back to 0.8 mm if the material is not in
    :data:`MATERIAL_DEPTHS`.
    """
    wanted = str(material or "").strip().lower()
    for name, depth in MATERIAL_DEPTHS.items():
        if name.lower() == wanted:
            return depth
    return _DEFAULT_DEPTH_MM


# ---------------------------------------------------------------------------
# Internal helpers — face orientation
# ---------------------------------------------------------------------------

_vec_length = _vec.length
_normalize = _vec.normalize  # type: ignore[assignment]
_dot = _vec.dot  # type: ignore[assignment]
_cross = _vec.cross  # type: ignore[assignment]


#: cos(2.5 degrees): a face this close to an axis is that axis.  Beyond it
#: the carve follows the face's real normal.
_CARDINAL_SNAP = 0.999


def _rotation_for_normal(normal: list[float]) -> str:
    """Return the OpenSCAD ``rotate(...)`` clause that maps [0,0,1] to *normal*.

    For cardinal faces (top, bottom, front, back, left, right) this returns
    clean degree rotations.  For arbitrary normals it falls back to an
    axis-angle rotation.

    The cardinal shortcut is cosmetic and only for faces that ARE cardinal.
    A looser snap would carve a tilted face as if it stood upright: the
    carve slab crosses the tilted plate along one band, and of a whole
    logo only the stroke on that band is cut.  Any real tilt takes the
    exact axis-angle path.
    """
    n = _normalize(normal)

    # Cardinal-direction shortcuts (within ~2.5 degrees of the axis)
    if n[2] > _CARDINAL_SNAP:
        return ""  # TOP — no rotation needed
    if n[2] < -_CARDINAL_SNAP:
        return "rotate([180, 0, 0])\n        "
    if n[1] < -_CARDINAL_SNAP:
        return "rotate([90, 0, 0])\n        "  # FRONT
    if n[1] > _CARDINAL_SNAP:
        return "rotate([-90, 0, 0])\n        "  # BACK
    # A rotation of +90 about Y sends the prism's local +Z to world +X,
    # so it belongs to the face whose normal IS +X (right); -90 sends it
    # to -X (left).  Swapping the pair points the prism INTO the body on
    # both side faces, which swaps the roles of the cut depth and the
    # 1.0mm outward overshoot — a side deboss then carves exactly the
    # overshoot, 1.0mm, whatever depth was requested.
    if n[0] < -_CARDINAL_SNAP:
        return "rotate([0, -90, 0])\n        "  # LEFT  (+Z -> -X)
    if n[0] > _CARDINAL_SNAP:
        return "rotate([0, 90, 0])\n        "  # RIGHT (+Z -> +X)

    # General axis-angle: rotate [0,0,1] → n
    z_axis = [0.0, 0.0, 1.0]
    axis = _cross(z_axis, n)
    axis_len = _vec_length(axis)
    if axis_len < 1e-12:
        # Vectors are (anti-)parallel — already handled above
        return ""
    axis = [c / axis_len for c in axis]
    angle_deg = math.degrees(math.acos(max(-1.0, min(1.0, _dot(z_axis, n)))))
    return f"rotate(a={angle_deg:.4f}, v=[{axis[0]:.6f}, {axis[1]:.6f}, {axis[2]:.6f}])\n        "


def _rotation_matrix_for_normal(normal: list[float]) -> list[list[float]]:
    """The 3x3 matrix of the rotation :func:`_rotation_for_normal` emits.

    Kept as a MIRROR of that function, branch for branch and threshold
    for threshold, so a footprint predicted here lands where the SCAD
    actually puts it.  If the clause ever changes, this changes with it —
    ``test_emboss_placement_on_material`` pins the two together on every
    cardinal face.

    Row-major; ``_apply_rotation`` multiplies ``M @ v``.
    """
    n = _vec.normalize(normal)
    if n[2] > _CARDINAL_SNAP:
        return [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    if n[2] < -_CARDINAL_SNAP:  # rotate([180, 0, 0])
        return [[1, 0, 0], [0, -1, 0], [0, 0, -1]]
    if n[1] < -_CARDINAL_SNAP:  # rotate([90, 0, 0]) — FRONT
        return [[1, 0, 0], [0, 0, -1], [0, 1, 0]]
    if n[1] > _CARDINAL_SNAP:  # rotate([-90, 0, 0]) — BACK
        return [[1, 0, 0], [0, 0, 1], [0, -1, 0]]
    if n[0] < -_CARDINAL_SNAP:  # rotate([0, -90, 0]) — LEFT
        return [[0, 0, -1], [0, 1, 0], [1, 0, 0]]
    if n[0] > _CARDINAL_SNAP:  # rotate([0, 90, 0]) — RIGHT
        return [[0, 0, 1], [0, 1, 0], [-1, 0, 0]]
    # General axis-angle (Rodrigues), same axis and angle as the clause.
    z_axis = (0.0, 0.0, 1.0)
    axis = _vec.cross(z_axis, n)
    axis_len = _vec.length(axis)
    if axis_len < 1e-12:
        return [[1, 0, 0], [0, 1, 0], [0, 0, 1]]
    ux, uy, uz = (c / axis_len for c in axis)
    ang = math.acos(max(-1.0, min(1.0, _vec.dot(z_axis, n))))
    c, sn = math.cos(ang), math.sin(ang)
    t = 1.0 - c
    return [
        [c + ux * ux * t, ux * uy * t - uz * sn, ux * uz * t + uy * sn],
        [uy * ux * t + uz * sn, c + uy * uy * t, uy * uz * t - ux * sn],
        [uz * ux * t - uy * sn, uz * uy * t + ux * sn, c + uz * uz * t],
    ]


def _apply_rotation(m: list[list[float]], v: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    )


#: How far inside its own edge the footprint is sampled.  Absorbs the
#: float noise between a measured glyph run and the tessellated face it
#: was fitted to, so content sized edge-to-edge on purpose (rail text
#: at margin 0) is not refused for a hair it never had.
_FOOTPRINT_EDGE_EPS_MM = 0.05

#: Grid pitch for footprint samples.  Fine enough that a hole narrower
#: than a rail cannot hide between samples; capped so a poster-sized
#: decoration does not turn into tens of thousands of ray casts.
_FOOTPRINT_SAMPLE_PITCH_MM = 2.0
_FOOTPRINT_MAX_SAMPLES_PER_AXIS = 15


def _footprint_samples(extent: float) -> list[float]:
    """Sample positions across one axis of a footprint, centred on 0."""
    inner = extent - 2 * _FOOTPRINT_EDGE_EPS_MM
    n = int(math.ceil(inner / _FOOTPRINT_SAMPLE_PITCH_MM)) + 1
    n = max(3, min(_FOOTPRINT_MAX_SAMPLES_PER_AXIS, n))
    return [-inner / 2.0 + inner * i / (n - 1) for i in range(n)]


def _footprint_grid(
    content_w: float,
    content_h: float,
    carves: Callable[[float, float], bool] | None = None,
) -> list[tuple[float, float]]:
    """The sample points every footprint check walks, in the content's own
    frame.  *carves* says whether the content touches the surface at a
    point: a relief inside a round mask leaves the corners of its box
    untouched, and a check that walked the whole box would call a solid
    coaster's corners "an opening".  ``None`` is the box."""
    return [
        (sx, sy)
        for sx in _footprint_samples(content_w)
        for sy in _footprint_samples(content_h)
        if carves is None or carves(sx, sy)
    ]


def _heightmap_carves(
    heightmap_info: dict, content_w: float, content_h: float
) -> Callable[[float, float], bool] | None:
    """Where a heightmap actually touches the surface, from its own rows
    (after inversion: a value above zero carves, zero leaves the face
    alone).  ``None`` when it touches its whole box, or cannot be read."""
    path = heightmap_info.get("dat_path", "")
    if not path or not os.path.isfile(path):
        return None
    try:
        import numpy as np

        carved = np.loadtxt(path, ndmin=2) > 1e-6
    except Exception:  # noqa: BLE001 -- an unreadable map keeps the box
        _logger.debug("heightmap footprint unread: %s", path, exc_info=True)
        return None
    if carved.all() or not carved.any():
        return None
    rows, cols = carved.shape

    # surface(center=true) lays row 0 at the content's -y edge and the
    # last row at +y; columns run with +x.
    def carves(sx: float, sy: float) -> bool:
        col = min(max(int(round((sx / content_w + 0.5) * (cols - 1))), 0), cols - 1)
        row = min(max(int(round((sy / content_h + 0.5) * (rows - 1))), 0), rows - 1)
        return bool(carved[row, col])

    return carves


def _ray_hits_mesh(
    origin: tuple[float, float, float],
    direction: tuple[float, float, float],
    triangles: list[Any],
    max_t: float,
) -> bool:
    """Möller–Trumbore against every triangle; first hit wins.

    Inclusive on edges (a hair of negative barycentric tolerance), so a
    sample that lands exactly on a shared edge of two coplanar triangles
    counts as covered rather than falling through the seam.
    """
    eps = 1e-9
    tol = -1e-6
    for tri in triangles:
        v0, v1, v2 = tri
        e1 = _vec.sub(v1, v0)
        e2 = _vec.sub(v2, v0)
        h = _vec.cross(direction, e2)
        a = _vec.dot(e1, h)
        if -eps < a < eps:
            continue
        f = 1.0 / a
        sv = _vec.sub(origin, v0)
        u = f * _vec.dot(sv, h)
        if u < tol or u > 1.0 - tol:
            continue
        q = _vec.cross(sv, e1)
        v = f * _vec.dot(direction, q)
        if v < tol or u + v > 1.0 - tol:
            continue
        t = f * _vec.dot(e2, q)
        if -1e-6 <= t <= max_t:
            return True
    return False


#: How far the part may stand above a face under a mark before the mark is
#: moved up to meet it: below this the face is the surface.
_SURFACE_RISE_EPS_MM = 0.05


def _nearest_hits(
    origins: Any, direction: Any, v0: Any, e1: Any, e2: Any
) -> Any:
    """Distance along *direction* to the first triangle each origin's ray meets.

    Möller–Trumbore over every triangle at once, one ray at a time; ``inf``
    where a ray meets nothing.  The same edge tolerance as
    :func:`_ray_hits_mesh`, so a ray down a shared edge counts as a hit.
    """
    import numpy as np

    tol = -1e-6
    h = np.cross(direction, e2)
    a = np.einsum("ij,ij->i", e1, h)
    ok = np.abs(a) > 1e-12
    f = np.where(ok, 1.0 / np.where(ok, a, 1.0), 0.0)
    out = np.full(len(origins), np.inf)
    for k, origin in enumerate(origins):
        s = origin - v0
        u = f * np.einsum("ij,ij->i", s, h)
        q = np.cross(s, e1)
        v = f * (q @ direction)
        t = f * np.einsum("ij,ij->i", e2, q)
        hit = ok & (u >= tol) & (u <= 1.0 - tol) & (v >= tol) & (u + v <= 1.0 - tol) & (t >= -1e-6)
        if hit.any():
            out[k] = float(t[hit].min())
    return out


def footprint_surface_rise(
    model_path: str,
    face: dict[str, Any],
    anchor: tuple[float, float, float],
    content_w: float,
    content_h: float,
    offset_x: float,
    offset_y: float,
    carves: Callable[[float, float], bool] | None = None,
) -> dict[str, Any]:
    """How far the part stands ABOVE the face across the placed content.

    The twin of :func:`footprint_material_coverage`, which asks whether
    there is part beneath the content.  This asks whether there is part
    on top of it: the face a mark is placed on can be covered where the
    mark lands (a dome rising out of a flat plate, a photo relief standing
    on a slab), and a mark cut at the face there is sealed inside the part
    or buried under it, invisible.  Each sample point is cast from far
    outside, along the face normal, into the part; the first surface it
    meets is the outside the person sees, and its height above the face
    plane is that point's rise.

    :returns: ``checked`` (False when the geometry could not be read:
        every other field is then neutral); ``rise``, the highest point
        of the surface above the face plane (0.0 when nothing stands above
        it); ``dip``, the lowest, counting the face itself as 0.0; and
        ``covered``, the share of samples with part above the face.
    """
    blank = {"checked": False, "rise": 0.0, "dip": 0.0, "covered": 0.0}
    if content_w <= 2 * _FOOTPRINT_EDGE_EPS_MM or content_h <= 2 * _FOOTPRINT_EDGE_EPS_MM:
        return blank
    from kiln.surface_intelligence import _parse_mesh

    try:
        import numpy as np

        parsed = _parse_mesh(str(model_path))
    except Exception as exc:  # noqa: BLE001 — logged, deliberately non-fatal
        _logger.warning("surface-rise check skipped — could not read %s: %s", model_path, exc)
        return blank
    if not parsed:
        return blank
    tris = np.array([tri["vertices"] for tri in parsed], dtype=float)
    v0 = tris[:, 0]
    e1 = tris[:, 1] - v0
    e2 = tris[:, 2] - v0

    normal = _vec.normalize(face["normal"])
    rot = _rotation_matrix_for_normal(list(normal))
    span = float(np.ptp(tris.reshape(-1, 3), axis=0).max()) + 1.0
    direction = -np.array(normal, dtype=float)

    grid = _footprint_grid(content_w, content_h, carves)
    if not grid:
        return {**blank, "checked": True}
    origins = np.array([
        _vec.add(anchor, _apply_rotation(rot, (offset_x + sx, offset_y + sy, span)))
        for sx, sy in grid
    ])
    t = _nearest_hits(origins, direction, v0, e1, e2)
    met = np.isfinite(t)
    if not met.any():
        return {**blank, "checked": True}
    heights = np.maximum(span - t[met], 0.0)
    return {
        "checked": True,
        "rise": float(heights.max()),
        "dip": float(heights.min()),
        "covered": float((heights > _SURFACE_RISE_EPS_MM).sum()) / len(t),
    }


def footprint_material_coverage(
    model_path: str,
    face: dict[str, Any],
    anchor: tuple[float, float, float],
    content_w: float,
    content_h: float,
    offset_x: float,
    offset_y: float,
    carves: Callable[[float, float], bool] | None = None,
) -> dict[str, Any]:
    """How much of the placed content has part beneath it.

    Reproduces the SCAD transform exactly — outer translate to *anchor*,
    the face rotation, inner translate by the offsets — for a grid of
    points over the content's footprint, then casts each along the face
    normal INTO the body.  A hit means material: the face itself, or a
    floor below it left by an earlier deboss, which is why this is a ray
    cast against the whole mesh and not a containment test against the
    face's own triangles.  Chained decorations (a second line of text
    beside a first) must not be refused for landing on a carved floor.
    No hit means the point is over a hole or past an edge.

    :returns: ``checked`` — False when the geometry could not be
        sampled, in which case every other field is neutral and the
        caller must not read a verdict into it; ``total`` and ``missed``
        sample counts; ``coverage`` in 0.0-1.0; and ``worst``, the
        missing sample furthest from the content's centre (or None), in
        the content's own (x, y) frame.

    A check that cannot run must not masquerade as one that passed, so
    an unreadable mesh returns ``checked=False`` and logs why.
    """
    blank = {
        "checked": False, "total": 0, "missed": [],
        "coverage": 1.0, "worst": None,
    }
    if content_w <= 2 * _FOOTPRINT_EDGE_EPS_MM or content_h <= 2 * _FOOTPRINT_EDGE_EPS_MM:
        return blank
    from kiln.surface_intelligence import _parse_mesh

    # The same reader that resolved the face.  If it cannot read the
    # file now, the face could not have come from it; say so and stand
    # aside rather than pretend the check ran.
    try:
        parsed = _parse_mesh(str(model_path))
    except Exception as exc:  # noqa: BLE001 — logged, deliberately non-fatal
        _logger.warning(
            "footprint check skipped — could not read %s: %s", model_path, exc
        )
        return blank
    triangles = [tuple(tuple(v) for v in tri["vertices"]) for tri in parsed]
    if not triangles:
        return blank

    normal = _vec.normalize(face["normal"])
    rot = _rotation_matrix_for_normal(list(normal))
    # Cast from just above the surface, into the body, far enough to
    # cross any part — a window has no floor at ANY depth.
    lift = 0.5
    max_t = 1e4
    direction = (-normal[0], -normal[1], -normal[2])

    missed: list[tuple[float, float]] = []
    total = 0
    for sx, sy in _footprint_grid(content_w, content_h, carves):
        total += 1
        local = (offset_x + sx, offset_y + sy, lift)
        world = _vec.add(anchor, _apply_rotation(rot, local))
        if not _ray_hits_mesh(tuple(world), direction, triangles, max_t):
            missed.append((round(sx, 3), round(sy, 3)))
    worst = (
        max(missed, key=lambda q: abs(q[0]) + abs(q[1])) if missed else None
    )
    return {
        "checked": True,
        "total": total,
        "missed": missed,
        "coverage": (total - len(missed)) / total if total else 1.0,
        "worst": worst,
    }


#: Two crossings of one line closer than this along it are one crossing:
#: the line passed through an edge two triangles share.
_CROSSING_MERGE_MM = 1e-6

#: Stretches of material along a line separated by less than this are one
#: stretch: two solids sitting flush on each other print as one part.
_MATERIAL_GAP_MM = 1e-3


def material_under_footprint(
    model_path: str,
    face: dict[str, Any],
    anchor: tuple[float, float, float],
    content_w: float,
    content_h: float,
    offset_x: float,
    offset_y: float,
    carves: Callable[[float, float], bool] | None = None,
) -> dict[str, Any]:
    """Where the part under the placed content ends, along the face normal.

    The same footprint grid and transform as
    :func:`footprint_material_coverage`.  At each sample it follows the
    line through the part along the face normal and lists the stretches of
    material the line crosses, as ``(top, bottom)`` heights above the face
    plane: positive is outside the part, negative is into it, so a cut of
    depth *d* that meets a stretch leaves ``-d - bottom`` of it standing.

    In the content's own frame every such line is the vertical line
    ``x = sx, y = sy``, so each triangle is a 2-D containment test plus an
    interpolated height, not a 3-D ray cast.  Which way a triangle faces
    says whether the line enters or leaves material there, and a running
    count of the two is what lets overlapping shells read as one part.

    :returns: ``checked`` — False when the mesh could not be read or the
        footprint is too small to sample, in which case ``columns`` is
        empty and no verdict may be read from it; ``columns``, a list of
        ``(sx, sy, stretches)`` for every sample whose line meets the part,
        stretches top first.  A sample over a hole has no column (the
        coverage check owns that case), and neither does one whose line
        reads inconsistently (an open or inside-out mesh there).
    """
    blank: dict[str, Any] = {"checked": False, "columns": []}
    if content_w <= 2 * _FOOTPRINT_EDGE_EPS_MM or content_h <= 2 * _FOOTPRINT_EDGE_EPS_MM:
        return blank
    from kiln.surface_intelligence import _parse_mesh

    try:
        parsed = _parse_mesh(str(model_path))
    except Exception as exc:  # noqa: BLE001 — logged, deliberately non-fatal
        _logger.warning(
            "floor check skipped — could not read %s: %s", model_path, exc
        )
        return blank
    if not parsed:
        return blank

    rot = _rotation_matrix_for_normal(list(_vec.normalize(face["normal"])))
    ax, ay, az = anchor

    def _local(v: Any) -> tuple[float, float, float]:
        # Inverse of world = anchor + R @ (local + offset): R is a
        # rotation, so its transpose undoes it.
        dx, dy, dz = v[0] - ax, v[1] - ay, v[2] - az
        return (
            rot[0][0] * dx + rot[1][0] * dy + rot[2][0] * dz - offset_x,
            rot[0][1] * dx + rot[1][1] * dy + rot[2][1] * dz - offset_y,
            rot[0][2] * dx + rot[1][2] * dy + rot[2][2] * dz,
        )

    xs = _footprint_samples(content_w)
    ys = _footprint_samples(content_h)
    window = (xs[0], xs[-1], ys[0], ys[-1])

    # Only triangles a footprint line can cross: not edge-on to the lines,
    # and overlapping the footprint once seen along them.
    kept: list[_FlatTriangle] = []
    for tri in parsed:
        flat = _FlatTriangle.of(*(_local(v) for v in tri["vertices"]))
        if flat is not None and flat.overlaps(*window):
            kept.append(flat)

    columns: list[tuple[float, float, tuple[tuple[float, float], ...]]] = []
    for sx, sy in _footprint_grid(content_w, content_h, carves):
        crossings = [hit for tri in kept if (hit := tri.crossing(sx, sy)) is not None]
        stretches = _stretches_of(crossings)
        if stretches:
            columns.append((round(sx, 3), round(sy, 3), stretches))
    return {"checked": True, "columns": columns}


#: Finest grid :func:`fit_box_clear_of_openings` reads a face on, and the
#: most samples it takes along either axis (a big face gets a coarser grid
#: rather than an unbounded one).
_CLEAR_FIT_PITCH_MM = 0.25
_CLEAR_FIT_MAX_SAMPLES_PER_AXIS = 241

#: Height above the face plane a point's material is read from: the same
#: lift :func:`footprint_material_coverage` casts its rays from, so the two
#: agree about what counts as part under the face.
_CLEAR_FIT_LIFT_MM = 0.5


def _face_material_grid(
    model_path: str,
    face: dict[str, Any],
    anchor: tuple[float, float, float],
    face_w: float,
    face_h: float,
) -> tuple[Any, Any, Any] | None:
    """Where the part lies under the face's outline, on a regular grid.

    The grid spans the outline (``±face_w/2`` by ``±face_h/2`` about
    *anchor*) in the content's own frame, the frame offsets are measured
    in.  A sample is material when the part reaches up to the face there,
    which is what :func:`footprint_material_coverage` asks of one point,
    answered for the whole outline at once by laying every triangle flat
    in that frame.

    :returns: ``(xs, ys, material)``, with ``material[j, i]`` for the
        sample at ``(xs[i], ys[j])``; ``None`` when the mesh cannot be read.
    """
    if face_w <= 0 or face_h <= 0:
        return None
    from kiln.surface_intelligence import _parse_mesh

    try:
        import numpy as np

        parsed = _parse_mesh(str(model_path))
    except Exception as exc:  # noqa: BLE001 — logged, deliberately non-fatal
        _logger.warning("clear-fit skipped — could not read %s: %s", model_path, exc)
        return None
    if not parsed:
        return None

    pitch = max(_CLEAR_FIT_PITCH_MM, max(face_w, face_h) / (_CLEAR_FIT_MAX_SAMPLES_PER_AXIS - 1))
    nx = max(2, int(math.ceil(face_w / pitch)) + 1)
    ny = max(2, int(math.ceil(face_h / pitch)) + 1)
    xs = np.linspace(-face_w / 2.0, face_w / 2.0, nx)
    ys = np.linspace(-face_h / 2.0, face_h / 2.0, ny)
    material = np.zeros((ny, nx), dtype=bool)

    rot = np.array(_rotation_matrix_for_normal(list(_vec.normalize(face["normal"]))), dtype=float)
    tris = np.array([tri["vertices"] for tri in parsed], dtype=float)
    # world = anchor + R @ local, so local = (world - anchor) @ R.
    local = (tris - np.array(anchor, dtype=float)) @ rot
    px, py, pz = local[:, :, 0], local[:, :, 1], local[:, :, 2]
    det = (py[:, 1] - py[:, 2]) * (px[:, 0] - px[:, 2]) + (px[:, 2] - px[:, 1]) * (py[:, 0] - py[:, 2])
    keep = (
        (np.abs(det) > 1e-12)  # edge-on triangles cover no area
        & (pz.min(axis=1) <= _CLEAR_FIT_LIFT_MM)
        & (px.max(axis=1) >= xs[0]) & (px.min(axis=1) <= xs[-1])
        & (py.max(axis=1) >= ys[0]) & (py.min(axis=1) <= ys[-1])
    )
    tol = -1e-9
    for k in np.nonzero(keep)[0]:
        i0, i1 = np.searchsorted(xs, [px[k].min() - 1e-9, px[k].max() + 1e-9])
        j0, j1 = np.searchsorted(ys, [py[k].min() - 1e-9, py[k].max() + 1e-9])
        if i0 >= i1 or j0 >= j1:
            continue
        gx, gy = np.meshgrid(xs[i0:i1], ys[j0:j1])
        dx, dy = gx - px[k, 2], gy - py[k, 2]
        l1 = ((py[k, 1] - py[k, 2]) * dx + (px[k, 2] - px[k, 1]) * dy) / det[k]
        l2 = ((py[k, 2] - py[k, 0]) * dx + (px[k, 0] - px[k, 2]) * dy) / det[k]
        l3 = 1.0 - l1 - l2
        z = l1 * pz[k, 0] + l2 * pz[k, 1] + l3 * pz[k, 2]
        hit = (l1 >= tol) & (l2 >= tol) & (l3 >= tol) & (z <= _CLEAR_FIT_LIFT_MM + 1e-6)
        material[j0:j1, i0:i1] |= hit
    return xs, ys, material


def fit_box_clear_of_openings(
    model_path: str,
    face: dict[str, Any],
    anchor: tuple[float, float, float],
    face_w: float,
    face_h: float,
    *,
    aspect: float,
    max_h: float,
    margin_mm: float,
    prefer: tuple[float, float] = (0.0, 0.0),
) -> tuple[float, float, float] | None:
    """The largest box of one shape that lies on the part, clear of openings.

    The box is *aspect* times as wide as it is tall and no taller than
    *max_h*.  It keeps *margin_mm* from the face's outline and from the
    edge of every opening inside it (a lanyard hole, a window, a slot):
    the box grown by the margin on every side lies wholly on material.
    Of the places the largest such box fits, the one nearest *prefer*
    (an offset in the content's frame) is taken.

    :returns: ``(height, offset_x, offset_y)`` for the box, or ``None``
        when the face cannot be read or no box of any size fits.
    """
    if aspect <= 0 or max_h <= 0:
        return None
    grid = _face_material_grid(model_path, face, anchor, face_w, face_h)
    if grid is None:
        return None
    import numpy as np

    xs, ys, material = grid
    ny, nx = material.shape
    step_x = float(xs[1] - xs[0])
    step_y = float(ys[1] - ys[0])
    # Summed-area table of the samples that are NOT material: a window of
    # samples is clear when its sum is zero.
    blocked = np.zeros((ny + 1, nx + 1), dtype=np.int64)
    blocked[1:, 1:] = (~material).astype(np.int64).cumsum(axis=0).cumsum(axis=1)

    def _clear_windows(h: float) -> tuple[int, int, Any] | None:
        # Samples a window must span so the box plus its margin lies
        # between its outermost samples.
        kx = int(math.ceil((aspect * h + 2.0 * margin_mm) / step_x - 1e-9)) + 1
        ky = int(math.ceil((h + 2.0 * margin_mm) / step_y - 1e-9)) + 1
        if kx > nx or ky > ny:
            return None
        sums = blocked[ky:, kx:] - blocked[:-ky, kx:] - blocked[ky:, :-kx] + blocked[:-ky, :-kx]
        clear = sums == 0
        return (kx, ky, clear) if clear.any() else None

    best = _clear_windows(max_h)
    height = max_h
    if best is None:
        lo, hi = 0.0, max_h
        for _ in range(30):
            mid = (lo + hi) / 2.0
            found = _clear_windows(mid)
            if found is None:
                hi = mid
            else:
                lo, best = mid, found
        height = lo
    if best is None or height <= 0:
        return None
    kx, ky, clear = best
    jj, ii = np.nonzero(clear)
    cx = (xs[ii] + xs[ii + kx - 1]) / 2.0
    cy = (ys[jj] + ys[jj + ky - 1]) / 2.0
    pick = int(np.argmin((cx - prefer[0]) ** 2 + (cy - prefer[1]) ** 2))
    return float(height), float(cx[pick]), float(cy[pick])


class _FlatTriangle:
    """A triangle in a frame where the lines it is tested against are
    vertical: what remains is a 2-D containment test and a height."""

    __slots__ = ("a", "b", "c", "twice_area", "box")

    #: Inclusive on edges, so a line through an edge two triangles share
    #: is seen by both (and merged by :func:`_stretches_of`), never by none.
    _EDGE_TOL = 1e-9
    _BOX_SLACK = 1e-6

    def __init__(self, a: tuple[float, float, float], b: tuple[float, float, float],
                 c: tuple[float, float, float], twice_area: float) -> None:
        self.a, self.b, self.c = a, b, c
        self.twice_area = twice_area
        self.box = (
            min(a[0], b[0], c[0]) - self._BOX_SLACK, max(a[0], b[0], c[0]) + self._BOX_SLACK,
            min(a[1], b[1], c[1]) - self._BOX_SLACK, max(a[1], b[1], c[1]) + self._BOX_SLACK,
        )

    @classmethod
    def of(cls, a: tuple[float, float, float], b: tuple[float, float, float],
           c: tuple[float, float, float]) -> _FlatTriangle | None:
        """The triangle, or None when it is edge-on to vertical lines (a
        wall a vertical line can only graze)."""
        twice_area = (b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])
        if abs(twice_area) < 1e-12:
            return None
        return cls(a, b, c, twice_area)

    def overlaps(self, x0: float, x1: float, y0: float, y1: float) -> bool:
        bx0, bx1, by0, by1 = self.box
        return not (bx1 < x0 or bx0 > x1 or by1 < y0 or by0 > y1)

    def crossing(self, x: float, y: float) -> tuple[float, int] | None:
        """Where the vertical line at (x, y) crosses this triangle, as
        ``(height, +1 entering material | -1 leaving it)``, or None.

        Wound to face +z (outward, toward the content) means the line,
        coming down from outside, enters material here.
        """
        bx0, bx1, by0, by1 = self.box
        if x < bx0 or x > bx1 or y < by0 or y > by1:
            return None
        a, b, c = self.a, self.b, self.c
        w0 = ((b[0] - x) * (c[1] - y) - (c[0] - x) * (b[1] - y)) / self.twice_area
        w1 = ((c[0] - x) * (a[1] - y) - (a[0] - x) * (c[1] - y)) / self.twice_area
        w2 = 1.0 - w0 - w1
        if min(w0, w1, w2) < -self._EDGE_TOL:
            return None
        return w0 * a[2] + w1 * b[2] + w2 * c[2], (1 if self.twice_area > 0 else -1)


def _stretches_of(crossings: list[tuple[float, int]]) -> tuple[tuple[float, float], ...]:
    """The stretches of material one line crosses, ``(top, bottom)``, top first.

    A running count of entries and exits, so overlapping shells read as the
    one part they print as.  Empty when the line reads inconsistently (it
    leaves material it never entered, or never leaves): an open or
    inside-out mesh there, which is no place to judge a floor.
    """
    crossings = sorted(crossings, key=lambda h: -h[0])
    stretches: list[list[float]] = []
    inside = 0
    previous: tuple[float, int] | None = None
    for height, sign in crossings:
        if previous is not None and previous[1] == sign and previous[0] - height < _CROSSING_MERGE_MM:
            continue  # the same crossing, seen by both triangles of an edge
        previous = (height, sign)
        was_inside = inside > 0
        inside += sign
        if inside < 0:
            return ()
        if not was_inside and inside > 0:
            if stretches and stretches[-1][1] - height < _MATERIAL_GAP_MM:
                continue  # flush with the stretch above: one solid
            stretches.append([height, height])
        elif was_inside and inside == 0:
            stretches[-1][1] = height
    if inside != 0:
        return ()
    return tuple(
        (top, bottom) for top, bottom in stretches if top - bottom >= _MATERIAL_GAP_MM
    )


#: The thinnest floor a deboss may leave under its cut, in nozzle widths.
#: One width is the line the printability check draws under every wall,
#: whichever way it faces: thinner than the nozzle "won't print as it is"
#: (:func:`kiln.printability._hard_stops`).  A deboss that left less would
#: hand back a part Kiln's own check then refuses — and on a side face,
#: where the floor is a wall the slicer lays in extrusion widths, one the
#: slicer really does drop.
_DEBOSS_FLOOR_NOZZLE_WIDTHS = 1.0

#: How far a heightmap deboss reaches past its depth: its darkest pixel
#: cuts ``(depth + 0.1) * 1.0`` (see :func:`_heightmap_content_block`).
_HEIGHTMAP_REACH_MM = 0.1

#: The top of the cut region, above the face plane: the deboss prism
#: stands at most this far proud of the face (1 mm on side faces, 0.1 mm
#: on flat ones).  Material above it is never cut.
_CUT_TOP_MM = 1.0


def deboss_floor_mm(nozzle_diameter_mm: float) -> float:
    """The thinnest floor a deboss may leave under itself, in mm.

    One nozzle width (:data:`_DEBOSS_FLOOR_NOZZLE_WIDTHS`): the thinnest
    wall the printability check lets print.
    """
    return nozzle_diameter_mm * _DEBOSS_FLOOR_NOZZLE_WIDTHS


class DebossTooDeepError(ValueError):
    """A deboss would cut through the part, or leave too little floor.

    Raised by :func:`generate_emboss_scad` before any geometry is written,
    when the cut would come closer than :func:`deboss_floor_mm` to where the
    part under the content ends.  A deboss is a recess: cutting through
    turns it into a hole, and the middle of every closed letter or shape it
    encloses (an O, the bowl of an R, the ring of a logo) is left standing
    on its own and comes loose as a separate piece.  A floor thinner than
    one nozzle width is one Kiln's printability check refuses as a wall too
    thin to print.

    Carries ``.depth_mm`` (the cut asked for), ``.thickness_mm`` (how far
    below the face the part ends at the worst sample), ``.floor_left_mm``
    (what the cut would leave there; 0 or less is through), ``.floor_mm``
    (the floor it must leave), ``.max_depth_mm`` (the deepest cut that
    leaves that floor everywhere under the content, 0 when none does) and
    ``.nozzle_diameter_mm``, so a caller can choose what to do instead — cut
    shallower, raise the content, or make the part thicker — without
    measuring the part again.  The engine does not choose: each of those
    changes what the product is.
    """

    def __init__(
        self,
        *,
        depth_mm: float,
        thickness_mm: float,
        floor_left_mm: float,
        floor_mm: float,
        max_depth_mm: float,
        nozzle_diameter_mm: float,
        face_name: str = "",
        content_type: str = "",
    ) -> None:
        self.depth_mm = depth_mm
        self.thickness_mm = thickness_mm
        self.floor_left_mm = floor_left_mm
        self.floor_mm = floor_mm
        self.max_depth_mm = max_depth_mm
        self.nozzle_diameter_mm = nozzle_diameter_mm
        self.face_name = face_name
        self.content_type = content_type
        where = f"the {face_name} face" if face_name else "this face"
        if content_type == "openscad_text":
            what, closed = "the text", "every closed letter (an O, the bowl of an R)"
        else:
            what, closed = "the decoration", "every closed shape in it"
        if floor_left_mm <= 1e-6:
            outcome = (
                f"would cut straight through the part: it is "
                f"{thickness_mm:.2f} mm thick under {what}, so the middle of "
                f"{closed} would come loose as a separate piece"
            )
        else:
            outcome = (
                f"would leave only {floor_left_mm:.2f} mm of floor under "
                f"the cut, where the part is {thickness_mm:.2f} mm thick: "
                f"less than one {nozzle_diameter_mm:g} mm nozzle width, "
                f"which Kiln's printability check refuses as a wall too thin "
                f"to print"
            )
        fits = (
            f"{max_depth_mm:.2f} mm is the deepest cut that leaves it here"
            if max_depth_mm > 0
            else "the part is too thin here for any deboss to leave it"
        )
        super().__init__(
            f"A {depth_mm:.2f} mm deboss on {where} {outcome}.  A deboss "
            f"must leave at least {floor_mm:.2f} mm of floor (one "
            f"{nozzle_diameter_mm:g} mm nozzle width); {fits}."
        )


def floor_under_cut(
    columns: list[tuple[float, float, tuple[tuple[float, float], ...]]],
    cut_mm: float,
) -> dict[str, Any] | None:
    """What a cut *cut_mm* deep leaves under itself, from
    :func:`material_under_footprint` columns.

    :returns: None when the cut meets no material; otherwise
        ``floor_left_mm`` (the least floor any column keeps; 0 or less is
        through), ``thickness_mm`` (how far below the face the part ends at
        that column), ``at`` (its sample point) and ``reach_mm``, the least
        distance below the face plane at which the part ends in any column:
        a cut keeps a floor F everywhere when it is no deeper than
        ``reach_mm - F``.
    """
    worst: tuple[float, float, tuple[float, float]] | None = None
    reach: list[float] = []
    for sx, sy, stretches in columns:
        met = [(top, bottom) for top, bottom in stretches if bottom < _CUT_TOP_MM]
        if not met:
            continue
        # The deepest the topmost reachable stretch lets a cut go is set by
        # its bottom; a cut that never reaches it keeps all of it.
        reach.append(-met[0][1])
        for top, bottom in met:
            if top <= -cut_mm:
                break  # the cut stops above this stretch and every lower one
            left = -cut_mm - bottom
            if worst is None or left < worst[0]:
                worst = (left, -bottom, (sx, sy))
    if worst is None:
        return None
    return {
        "floor_left_mm": worst[0],
        "thickness_mm": worst[1],
        "at": worst[2],
        "reach_mm": min(reach),
    }


def _escape_scad_string(s: str) -> str:
    """Escape a string for embedding inside an OpenSCAD double-quoted literal."""
    return s.replace("\\", "\\\\").replace('"', '\\"')


# ---------------------------------------------------------------------------
# OpenSCAD code templates
# ---------------------------------------------------------------------------

def _invert_dat_heightmap(content_info: dict, output_dir: Path) -> dict:
    """Create an inverted copy of a DAT heightmap for emboss/deboss.

    In the raw heightmap, dark pixels (the pattern) have low values (near 0)
    and background has high values (near 1).  Both ``difference()`` (deboss)
    and ``union()`` (emboss) need the *pattern* to be tall so it either gets
    subtracted into or protrudes from the surface.  This writes a new DAT
    file with values flipped (1-v).

    Returns a new content_info dict pointing to the inverted DAT file.
    """
    dat_path = content_info.get("dat_path", "")
    if not dat_path or not os.path.isfile(dat_path):
        return content_info

    inv_path = output_dir / (Path(dat_path).stem + "_inv.dat")
    with open(dat_path, encoding="utf-8") as f_in, open(inv_path, "w", encoding="utf-8") as f_out:
        for line in f_in:
            vals = line.strip().split()
            inv_vals = [f"{1.0 - float(v):.4f}" for v in vals]
            f_out.write(" ".join(inv_vals) + "\n")

    result = dict(content_info)
    result["dat_path"] = str(inv_path)
    return result


def _svg_content_block(
    content_info: dict,
    scale_x: float,
    scale_y: float,
    content_cx: float | None = None,
    content_cy: float | None = None,
    *,
    svg_id: str = "",
    svg_layer: str = "",
) -> str:
    """Return the OpenSCAD fragment that produces the SVG extrusion shape.

    Uses native OpenSCAD polygon() geometry extracted from the SVG
    (via ``openscad_polygons`` in content_info).  This is the primary
    path because OpenSCAD 2021's SVG ``import()`` silently fails in
    ``difference()`` operations — the boolean produces no geometry
    change against both inline and imported STL meshes.  Native
    polygon() calls work reliably in all OpenSCAD versions.

    Falls back to SVG ``import()`` only when no extractable polygon
    geometry was found in the SVG.

    When *content_cx*/*content_cy* are provided (from content-bounds
    analysis), the translate centers the actual geometry instead of the
    viewBox, so logos with whitespace padding scale correctly.
    """
    # Fall back to viewBox center when content center is not provided
    if content_cx is None:
        content_cx = content_info.get("width", 100) / 2
    if content_cy is None:
        content_cy = content_info.get("height", 100) / 2

    # Use native OpenSCAD polygons when available (reliable boolean path)
    native_code = content_info.get("openscad_polygons", "")
    if native_code:
        # On OpenSCAD 2024+, wrap the union() in fill() so that tiny gaps
        # between adjacent hull() endpoints are closed automatically.
        # fill() is a stable module (added in 2021.01) — no --enable flag needed.
        #
        # EXCEPT for mark_geometry output: fill() erases holes, and that
        # geometry carries real even-odd holes (letter counters, outline
        # bands).  Such content_info sets openscad_polygons_fill_safe=False.
        fill_safe = content_info.get("openscad_polygons_fill_safe", True)
        try:
            use_fill = (
                fill_safe
                and _openscad_version_year(get_openscad_version()) >= 2024
            )
        except Exception:  # noqa: BLE001
            use_fill = False

        if use_fill:
            inner = (
                f'fill()\n'
                f'                        {native_code}'
            )
        else:
            inner = native_code

        return (
            f'scale([{scale_x:.6f}, {scale_y:.6f}, 1])\n'
            f'                translate([-{content_cx:.6f}, -{content_cy:.6f}, 0])\n'
            f'                    {inner}'
        )

    # Fallback: SVG import (unreliable on complex meshes)
    svg_path = content_info["svg_path"]
    extra_args = ""
    if svg_id:
        extra_args += f', id="{_escape_scad_string(svg_id)}"'
    if svg_layer:
        extra_args += f', layer="{_escape_scad_string(svg_layer)}"'
    return (
        f'scale([{scale_x:.6f}, {scale_y:.6f}, 1])\n'
        f'                translate([-{content_cx:.6f}, -{content_cy:.6f}, 0])\n'
        f'                    import("{_escape_scad_string(svg_path)}"{extra_args});'
    )


def _heightmap_content_block(
    content_info: dict,
    x_scale: float,
    y_scale: float,
    depth: float,
    mode: str = "emboss",
) -> str:
    """Return the OpenSCAD fragment for a PGM heightmap surface.

    OpenSCAD's ``surface()`` builds a flat-bottomed, varying-top prism.
    For *emboss*, we want that prism to sit ON the face and protrude
    upward — positive Z scale, flat bottom flush with the face.  For
    *deboss*, we want a flat-TOPPED, varying-BOTTOM prism so the flat
    top sits flush with the face and the varying bottom extends INTO
    the material by (depth + 0.1) * hmap — this gives a proportional
    cut depth across all heightmap values, not a step function.  Flip
    achieved with a negative Z scale.
    """
    dat_path = content_info.get("dat_path") or content_info.get("pgm_path", "")
    # DAT files use 0.0–1.0 range, so z_scale = full depth (+0.1 for overlap)
    z_scale = depth + 0.1
    signed_z = -z_scale if mode == "deboss" else z_scale
    return (
        f'scale([{x_scale:.6f}, {y_scale:.6f}, {signed_z:.6f}])\n'
        f'                surface(file="{_escape_scad_string(dat_path)}", center=true, convexity=5);'
    )


def _text_content_block(content_info: dict) -> str:
    """Return the OpenSCAD fragment for a text() shape.

    Centering: when the caller measured the rendered text
    (``_measured_center`` — see :func:`measure_text_block_mm`), translate
    by the MEASURED bbox center.  That is exact for any font and any
    glyphs, and works on every OpenSCAD build.  ``textmetrics()`` is NOT
    used: it is an experimental builtin that ships feature-flagged (e.g.
    2026.04 builds return ``undef`` unless ``--enable=textmetrics``), and
    an undef metric silently broke the centering translate — text drew
    left-aligned from the face center and ran off the edge.  Without a
    measurement, ``halign/valign="center"`` is the safe fallback.
    """
    text_str = content_info.get("text", "KILN")
    font_size = content_info.get("font_size", 10)
    font = content_info.get("font", "Liberation Sans:style=Bold")

    escaped_text = _escape_scad_string(text_str)
    escaped_font = _escape_scad_string(font)

    measured = content_info.get("_measured_center")
    if measured is not None:
        tx, ty = measured
        return (
            f'translate([{tx:.4f}, {ty:.4f}, 0])\n'
            f'    text("{escaped_text}", size={font_size}, '
            f'font="{escaped_font}");'
        )
    return (
        f'text("{escaped_text}", '
        f'size={font_size}, '
        f'halign="center", valign="center", '
        f'font="{escaped_font}");'
    )


# ---------------------------------------------------------------------------
# Measured text metrics — the exact rendered size of a text() block
# ---------------------------------------------------------------------------

# Normalized (per-unit-of-font-size) metrics per (text, font): one tiny probe
# compile EVER per string+font — metrics scale linearly with font size.
_TEXT_METRICS_CACHE: dict[tuple[str, str], tuple[float, float, float, float]] = {}


class ContentBuriedError(ValueError):
    """The decoration would be sealed inside the part or buried under it.

    Raised by :func:`generate_emboss_scad` when the part stands above the
    face where the content lands by more than the mark is deep: the face
    is covered there by other geometry (a photo relief, a boss, a rim),
    so a mark cut at the face is hidden and a mark cut at the covering
    surface would carve through a feature.  A gently curved cover (a
    shallow dome over a flat plate) is not refused: the mark is moved up
    to meet it instead.
    """


class ContentOffFaceError(ValueError):
    """The decoration would carve nothing: no part under any of it.

    Raised by :func:`generate_emboss_scad` after every clamp has run,
    when NONE of the content's footprint has material beneath it — it
    sits entirely over a hole in the face.  A frame's window is inside
    the face's bounding box, so the offset clamp is happy and, without
    this check, the carve reports success while producing an untouched
    part (text landed in the window).

    Why only at zero, when partial misses merely warn: measured on real
    geometry, a decoration crossing a legitimate vent grille (40% open)
    and one bridging a frame's window score identically — 26.7% of the
    footprint supported in both.  No threshold above zero separates a
    defect from a vented product, so anything above zero is disclosed as
    a warning rather than refused, and only "carves literally nothing"
    is treated as broken.

    Content leaving the face's OUTER edge is a different failure and is
    already impossible here: ``_clamp_offsets`` bounds every offset
    inside the face's bbox, and that bbox is anchored on ``bbox_center``
    so it is the right box.
    """


class TextMeasureError(RuntimeError):
    """The text probe compile failed — measured fitting unavailable."""


def measure_text_block_mm(
    text: str,
    font: str = "Liberation Sans:style=Bold",
    font_size: float = 48.0,
) -> tuple[float, float, float, float]:
    """Measure the EXACT rendered mm bbox of an OpenSCAD ``text()`` block.

    Compiles the text alone (a paper-thin extrude — sub-second under
    Manifold) and reads the geometry's true bounding box, so the answer
    is right for any font, any glyphs, any kerning — no ``char_aspect``
    heuristics, no ``textmetrics()`` (an experimental builtin that ships
    feature-flagged and returns ``undef`` on stock builds).  The text is
    rendered in its DEFAULT frame (halign left, valign baseline), which
    is the same frame the final decoration uses, so the returned offsets
    center it exactly.

    :returns: ``(width_mm, height_mm, min_x_mm, min_y_mm)`` at *font_size*.
    :raises TextMeasureError: when OpenSCAD is unavailable or the probe
        produces no geometry (caller falls back to heuristic centering).
    """
    key = (text, font)
    if key not in _TEXT_METRICS_CACHE:
        probe_size = 48.0
        escaped_text = _escape_scad_string(text)
        escaped_font = _escape_scad_string(font)
        with tempfile.TemporaryDirectory(prefix="kiln_text_probe_") as d:
            scad = os.path.join(d, "probe.scad")
            with open(scad, "w", encoding="utf-8") as f:
                f.write(
                    f'linear_extrude(height=0.5) text("{escaped_text}", '
                    f'size={probe_size}, font="{escaped_font}");\n'
                )
            stl = os.path.join(d, "probe.stl")
            # _find_openscad() RAISES FileNotFoundError when the binary is
            # missing — it never returns falsy.  Translate every way the
            # probe can fail to run into TextMeasureError, the exception
            # this function's contract promises and its callers catch to
            # fall back to heuristic fitting.
            try:
                openscad = _find_openscad()
            except FileNotFoundError as exc:
                raise TextMeasureError(
                    "OpenSCAD isn't installed, so Kiln can't measure the text."
                ) from exc
            try:
                proc = run_openscad(
                    [openscad, "-o", stl, scad],
                    timeout=60,
                    output_path=stl,
                )
            except (subprocess.TimeoutExpired, OSError) as exc:
                raise TextMeasureError(
                    f"Kiln couldn't measure the text: {_plain_words.said(exc)}."
                ) from exc
            if proc.returncode != 0 or not os.path.exists(stl):
                raise TextMeasureError(
                    f"text probe compile failed: {proc.stderr[-200:] if proc.stderr else 'no output'}"
                )
            from kiln.surface_intelligence import _parse_stl

            triangles = _parse_stl(stl)
            if not triangles:
                raise TextMeasureError("text probe produced no geometry")
            xs = [v[0] for t in triangles for v in t["vertices"]]
            ys = [v[1] for t in triangles for v in t["vertices"]]
        _TEXT_METRICS_CACHE[key] = (
            (max(xs) - min(xs)) / probe_size,
            (max(ys) - min(ys)) / probe_size,
            min(xs) / probe_size,
            min(ys) / probe_size,
        )
    nw, nh, nx, ny = _TEXT_METRICS_CACHE[key]
    return nw * font_size, nh * font_size, nx * font_size, ny * font_size


# ---------------------------------------------------------------------------
# Inscribed-width fitting for elliptical faces
#
# A face dict carries only its bounding box + area, never the outline, so a
# coaster top and a square plate look identical to bbox math — a monogram
# auto-fit to a disc's bbox lands its corners past the rim, silently.  A full
# ellipse is the one shape the dict CAN identify: it covers exactly pi/4 of
# its bbox, so a face whose area sits at that signature is fitted against the
# real inscribed width at the text's band instead of the square bbox.
# ---------------------------------------------------------------------------

#: Area/bbox ratio of a full ellipse (disc, oval): pi/4 ~= 0.785.
_ELLIPSE_AREA_RATIO = math.pi / 4.0
#: Tolerance on the signature.  Wide enough to absorb tessellation loss on
#: a 64-segment disc, narrow enough that a rectangle (1.0) or a ring face
#: (well below pi/4 — it has LESS material than the ellipse model assumes,
#: so pretending would lie in the unsafe direction) is never matched.
_ELLIPSE_AREA_TOL = 0.06


def face_inscribed_profile(face: dict) -> tuple[float, float] | None:
    """Return ``(semi_axis_u, semi_axis_v)`` when *face* is elliptical.

    Returns ``None`` for every other shape — rectangles keep bbox fitting,
    and hollow/ring faces (area ratio far below pi/4) are deliberately NOT
    modelled: the ellipse would claim material where the hole is.  Callers
    treat ``None`` as "fit to the bounding box".
    """
    w = face.get("width_mm") or 0.0
    h = face.get("height_mm") or 0.0
    area = face.get("area_mm2") or 0.0
    if w <= 0.0 or h <= 0.0 or area <= 0.0:
        return None
    if abs(area / (w * h) - _ELLIPSE_AREA_RATIO) <= _ELLIPSE_AREA_TOL:
        return (w / 2.0, h / 2.0)
    return None


def ellipse_fit_scale(
    semi_u: float,
    semi_v: float,
    half_w: float,
    half_h: float,
    off_u: float = 0.0,
    off_v: float = 0.0,
) -> float:
    """Largest ``k`` in [0, 1] keeping a content rect inside an ellipse.

    The rect is axis-aligned, ``2*half_w*k`` by ``2*half_h*k``, centred at
    ``(off_u, off_v)`` in the ellipse's frame.  An axis-aligned rect sits
    inside an ellipse iff its worst corner does, so this solves the corner
    quadratic ``((|off_u| + k*half_w)/a)^2 + ((|off_v| + k*half_h)/b)^2 = 1``
    for the positive root.  Returns 0.0 when the centre itself is outside
    (no size fits there) and never returns more than 1.0 (fitting only
    shrinks — growing is the caller's decision).
    """
    if semi_u <= 0.0 or semi_v <= 0.0:
        return 1.0
    au = abs(off_u)
    av = abs(off_v)
    p = (half_w / semi_u) ** 2 + (half_h / semi_v) ** 2
    q = au * half_w / semi_u**2 + av * half_h / semi_v**2
    r = (au / semi_u) ** 2 + (av / semi_v) ** 2 - 1.0
    if r >= 0.0:
        return 0.0
    if p <= 0.0:
        return 1.0
    k = (-q + math.sqrt(q * q - p * r)) / p
    return max(0.0, min(1.0, k))


# ---------------------------------------------------------------------------
# Main generation function
# ---------------------------------------------------------------------------

def _resolve_placement_offsets(
    placement: str,
    face: dict,
    scale: float,
    offset_x_mm: float,
    offset_y_mm: float,
) -> tuple[float, float]:
    """Convert a named placement preset into concrete X/Y offsets.

    Presets position content relative to the face dimensions so callers
    don't have to guess offsets manually.

    Supported presets:
        - ``"center"`` — no offset (default)
        - ``"top"`` — upper third of the face
        - ``"bottom"`` — lower third of the face
        - ``"top-rim"`` — near the top edge (10% from edge)
        - ``"bottom-rim"`` — near the bottom edge (10% from edge)

    Any explicit ``offset_x_mm`` / ``offset_y_mm`` are added on top of
    the preset, allowing fine-tuning.

    Presets resolve in the FACE-LOCAL frame (like the offsets they
    feed): "top" means toward the content's top on whichever face is
    being decorated, not world +y.
    """
    face_h = face.get("height_mm", 0)
    usable_h = face_h * scale

    preset_offsets: dict[str, tuple[float, float]] = {
        "center": (0.0, 0.0),
        "top": (0.0, usable_h * 0.30),
        "bottom": (0.0, -usable_h * 0.30),
        "top-rim": (0.0, usable_h * 0.40),
        "bottom-rim": (0.0, -usable_h * 0.40),
    }
    px, py = preset_offsets.get(placement, (0.0, 0.0))
    return (offset_x_mm + px, offset_y_mm + py)


def generate_emboss_scad(
    *,
    model_path: str,
    content_info: dict,
    face: dict,
    output_dir: str,
    depth_mm: float = 0.8,
    mode: str = "deboss",
    scale: float = 0.7,
    absolute_size_mm: float = 0.0,
    offset_x_mm: float = 0.0,
    offset_y_mm: float = 0.0,
    placement: str = "center",
    svg_id: str = "",
    svg_layer: str = "",
    min_edge_margin_mm: float = 4.0,
    additional_pre_text_transform: str = "",
    nozzle_diameter_mm: float | None = None,
) -> dict[str, Any]:
    """Generate an OpenSCAD ``.scad`` file for an emboss/deboss operation.

    Parameters
    ----------
    model_path:
        Path to the base STL or OBJ model file.
    content_info:
        Dict describing the content to apply.  Must contain a ``type`` key
        with one of ``"svg"``, ``"heightmap"``, or ``"openscad_text"``.

        * ``svg`` — requires ``svg_path``, ``width``, ``height``,
          ``aspect_ratio``.
        * ``heightmap`` — requires ``pgm_path``, ``width_px``,
          ``height_px``, ``aspect_ratio``.
        * ``openscad_text`` — requires ``text``; optional ``font_size``,
          ``font``.
    face:
        Dict from the surface-intelligence module.  Must contain
        ``normal`` (3-element list), ``center`` (3-element list),
        ``width_mm``, ``height_mm``, and ``face_name``.
    output_dir:
        Directory in which to write the generated ``.scad`` file.
    depth_mm:
        Depth of the emboss/deboss in millimetres (positive = into surface).
    mode:
        ``"deboss"`` (cut into surface) or ``"emboss"`` (raised above).
    scale:
        Fraction of the face to cover (0.0 – 1.0).  Ignored when
        *absolute_size_mm* is provided.

        SIZING CONTRACT (text): the engine EXECUTES, the layout layer
        DECIDES.  Auto mode (no ``font_size`` in *content_info*) fills
        the target box exactly — *scale* / *absolute_size_mm* are span
        directives, and visual margins belong to the caller
        (``decoration_helpers.emboss_text_lines_on_face`` bakes its 0.85
        professional margin into the sizes it sends; ``decorate_surface``
        pre-fits its own box).  An explicit ``font_size`` whose measured
        run fits is honoured VERBATIM; it is clamped down — always with a
        warning in ``result["warnings"]`` — only when it would overflow
        the face or cross an elliptical face's rim (see
        :func:`face_inscribed_profile`).  The clamp is an overflow guard,
        never a stylist: it must not fire for layout layers that size
        with the same measured metrics.
    absolute_size_mm:
        Exact width of the decoration in millimetres.  When > 0, overrides
        *scale* so the decoration is always this width regardless of the
        product size.  Use for brand specs that require a fixed logo size
        across different products.  Clamped to 95% of face width if too
        large; warns if below 5mm (near FDM detail limits).
    offset_x_mm:
        Placement offset from the face centre along the face's own
        WIDTH axis, in mm — positive slides the content toward the
        content's right.  Face-local on every face (cardinal or
        arbitrary): the offset rides inside the face-aligning
        rotation, so it always moves the art in the face plane.
    offset_y_mm:
        Same, along the face's HEIGHT axis — positive slides the
        content toward the content's top.  Measured world-axis
        mapping per face: top +y, bottom −y, front +z, back −z.
    nozzle_diameter_mm:
        The nozzle a deboss's floor is judged for.  A deboss never cuts
        through the part: under every point of the content's footprint it
        must leave at least :func:`deboss_floor_mm` of the material it
        cuts into, measured along the face normal through the real mesh
        (so a floor an earlier carve left, or a pocket on the other side,
        counts).  Left unsaid, the only printer Kiln knows of answers
        (:func:`kiln.assumed_nozzle.assumed_nozzle`), else 0.4.

    Returns
    -------
    dict
        ``scad_path`` — absolute path to the generated ``.scad`` file.
        ``output_stl_path`` — where the compiled STL will be written.
        ``openscad_command`` — the full shell command to compile it.

    Raises
    ------
    ContentOffFaceError
        No material under any of the content: it would carve nothing.
    DebossTooDeepError
        A deboss would cut through the part, or leave less floor than
        :func:`deboss_floor_mm`.  Nothing is written.
    """
    if mode not in ("deboss", "emboss"):
        raise ValueError(f"mode must be 'deboss' or 'emboss', got {mode!r}")

    content_type = content_info.get("type")
    if content_type not in ("svg", "heightmap", "openscad_text"):
        raise ValueError(
            f"content_info['type'] must be 'svg', 'heightmap', or "
            f"'openscad_text', got {content_type!r}"
        )

    # Ensure output directory exists
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    model_name = Path(model_path).stem
    scad_filename = f"{model_name}_{mode}.scad"
    scad_path = out / scad_filename
    output_stl_path = out / f"{model_name}_{mode}.stl"

    # Face geometry.  The placement anchor is the middle of the face's
    # OUTLINE, because that is what the offset clamp below reasons about
    # (±width/2, ±height/2) and what every caller means by "offset from
    # the face centre".  ``center`` is the area centroid — the same point
    # on a solid disc or rectangle, but on a frame, a ring with one deep
    # rail, or any face with a hole it sits off the outline's middle by
    # the whole asymmetry, and an offset applied from there lands off the
    # part while the clamp reports it fine.  Older face dicts (and the
    # hand-built ones in tests) carry only ``center``; fall back to it.
    cx, cy, cz = face.get("bbox_center") or face["center"]
    face_w = face["width_mm"]
    face_h = face["height_mm"]
    normal = face["normal"]

    # Scale content to fit within the target area.
    # absolute_size_mm overrides scale — exact width in mm.
    warnings: list[str] = []
    if absolute_size_mm > 0:
        max_allowed = face_w * 0.95
        if absolute_size_mm > max_allowed:
            warnings.append(
                f"absolute_size_mm={absolute_size_mm:.1f} exceeds 95% of "
                f"face width ({face_w:.1f}mm). Clamped to {max_allowed:.1f}mm."
            )
            absolute_size_mm = max_allowed
        if absolute_size_mm < 5.0:
            warnings.append(
                f"absolute_size_mm={absolute_size_mm:.1f}mm is very small — "
                f"near FDM detail limits. Features may not be visible."
            )
        # Compute effective scale from absolute size
        scale = absolute_size_mm / face_w if face_w > 0 else 0.5
        target_w = absolute_size_mm
        target_h = absolute_size_mm * (face_h / face_w) if face_w > 0 else absolute_size_mm
    else:
        target_w = face_w * scale
        target_h = face_h * scale

    # Enforce an absolute minimum edge margin so text doesn't kiss the
    # sides of the face on either small or large products.  The
    # proportional ``scale`` alone produces inconsistent visual padding
    # — a 100mm face at scale=0.85 has 7.5mm/side, which looks tight,
    # while a 30mm pet tag at the same scale has 2.25mm/side, which
    # looks broken.  Clamping ``target_w`` to ``face_w - 2 ×
    # min_edge_margin_mm`` guarantees a comfortable margin regardless
    # of face size.  Same for the vertical dimension.  Callers who
    # explicitly want hug-the-wall text override
    # ``min_edge_margin_mm=0`` (e.g. for license-plate frame band text
    # where the design intent is edge-to-edge).
    margin_clamped_w = max(face_w - 2.0 * min_edge_margin_mm, 1.0)
    margin_clamped_h = max(face_h - 2.0 * min_edge_margin_mm, 1.0)
    if target_w > margin_clamped_w:
        # A width the caller named, cut to keep the margin, is a warning:
        # they asked for that number.  A share of the face (``scale``)
        # meeting the margin is the margin doing its job on a small face,
        # so it is not said.
        if absolute_size_mm > 0:
            warnings.append(
                f"text width clamped from {target_w:.1f}mm to "
                f"{margin_clamped_w:.1f}mm to preserve "
                f"{min_edge_margin_mm:.1f}mm edge margin on a {face_w:.0f}mm-wide face"
            )
        target_w = margin_clamped_w
    if target_h > margin_clamped_h:
        target_h = margin_clamped_h

    # Compute the translation along the face normal for positioning
    # For deboss: start slightly above the surface, extrude inward
    # For emboss: start at the surface, extrude outward
    _normalize(normal)  # validate normal is non-zero
    # Resolve placement preset + manual offsets
    final_offset_x, final_offset_y = _resolve_placement_offsets(
        placement, face, scale, offset_x_mm, offset_y_mm,
    )

    # Keep the content ON the face.  The named placements above are
    # face-relative and safe by construction, but MANUAL offsets arrive
    # in raw mm — from a numeric field, an agent, or an API caller — and
    # nothing else between here and the carve checks them against the
    # face.  Unclamped, an offset can slide the art partly (or wholly)
    # off the face and the carve still reports success; the drag UI never
    # hits this only because dragging is bounded by the visible face.
    #
    # The clamp runs AFTER the content branch below, against the content's
    # REAL dimensions: text is clamped by its measured glyph run, not the
    # target box, so a multi-line layout keeps its line offsets.
    def _clamp_offsets(content_w: float, content_h: float) -> None:
        nonlocal final_offset_x, final_offset_y
        max_off_x = max((face_w - content_w) / 2.0, 0.0)
        max_off_y = max((face_h - content_h) / 2.0, 0.0)
        if abs(final_offset_x) > max_off_x or abs(final_offset_y) > max_off_y:
            clamped_x = max(-max_off_x, min(max_off_x, final_offset_x))
            clamped_y = max(-max_off_y, min(max_off_y, final_offset_y))
            warnings.append(
                f"placement offset ({final_offset_x:.1f}, {final_offset_y:.1f})mm "
                f"would push the content off the {face_w:.0f}x{face_h:.0f}mm face — "
                f"clamped to ({clamped_x:.1f}, {clamped_y:.1f})mm"
            )
            final_offset_x, final_offset_y = clamped_x, clamped_y

    # The clamp above keeps content inside the face's BOUNDING BOX, which
    # since the bbox_center anchor is the right box — so leaving the
    # face's outer edge is already impossible.  What a bbox cannot see is
    # a HOLE inside it: a frame's window is inside its bbox, and rail
    # text clamped to ±height/2 still landed there and carved nothing.
    # This asks the question a bbox cannot — is there material under
    # this footprint? — and grades the answer rather than failing it,
    # because a vented part legitimately has none under some of it.
    # Where the content touches the face: its whole box, or for a relief
    # only the rows that carve (set in the heightmap branch below).
    carve_footprint: Callable[[float, float], bool] | None = None
    # The size the words end up at, once fitted and moved clear of openings.
    final_text_size: tuple[float, float] | None = None

    def _material_coverage(content_w: float, content_h: float) -> dict[str, Any]:
        return footprint_material_coverage(
            model_path, face, (cx, cy, cz),
            content_w, content_h, final_offset_x, final_offset_y,
            carves=carve_footprint,
        )

    def _check_content_on_material(
        content_w: float, content_h: float, cov: dict[str, Any] | None = None,
    ) -> None:
        if cov is None:
            cov = _material_coverage(content_w, content_h)
        if not cov["checked"] or not cov["missed"]:
            return
        where = cov["worst"]
        placed = (
            f"{content_type} content {content_w:.1f}x{content_h:.1f}mm at "
            f"offset ({final_offset_x:.1f}, {final_offset_y:.1f})mm on the "
            f"{face.get('face_name', 'target')} face"
        )
        if cov["coverage"] <= 0.0:
            raise ContentOffFaceError(
                f"{placed} would carve nothing — no material under any of "
                f"it.  The {face_w:.0f}x{face_h:.0f}mm face outline says it "
                f"fits; every one of the {cov['total']} points sampled "
                f"across the content sits over a hole in that outline.  "
                f"Move it onto solid face or shrink it."
            )
        warnings.append(
            f"{placed} crosses an opening — "
            f"{cov['coverage'] * 100:.0f}% of it has material beneath, so "
            f"the rest carves nothing (furthest unsupported point "
            f"{where[0]:+.1f}, {where[1]:+.1f}mm from the content centre). "
            f"Expected on a vented or perforated part; on a solid one it "
            f"means the content is over a hole."
        )

    # A deboss is a recess, never a hole: under every point of the content
    # the cut must leave a floor of the material it cuts into.  Nothing
    # else between here and the carve knows how thick the part is — the
    # depth arrives from a legibility rule or a caller, and a 1.2 mm cut
    # into a 1.2 mm bookmark carves straight through and hands back every
    # closed letter's middle as a loose piece.
    # Judged where the cut really lands: once _meet_the_surface has moved
    # the mark up to a cover over the face, its top stands surface_lift_mm
    # above the face and it reaches surface_deepen_mm further down, so the
    # part's heights are read from the mark's top, not from the face.
    def _check_floor_under_cut(content_w: float, content_h: float) -> None:
        if mode != "deboss":
            return
        reach_extra = _HEIGHTMAP_REACH_MM if content_type == "heightmap" else 0.0
        cut = depth_mm + reach_extra
        under = material_under_footprint(
            model_path, face, (cx, cy, cz),
            content_w, content_h, final_offset_x, final_offset_y,
            carves=carve_footprint,
        )
        columns = under["columns"]
        if surface_lift_mm:
            columns = [
                (sx, sy, tuple(
                    (top - surface_lift_mm, bottom - surface_lift_mm)
                    for top, bottom in stretches
                ))
                for sx, sy, stretches in columns
            ]
        left = floor_under_cut(columns, cut)
        if left is None:
            return
        from kiln.assumed_nozzle import assumed_nozzle

        nozzle = assumed_nozzle(
            None, stated=nozzle_diameter_mm, or_only_printer=True,
        ).diameter_mm
        floor = deboss_floor_mm(nozzle)
        if left["floor_left_mm"] >= floor - 1e-6:
            return
        raise DebossTooDeepError(
            depth_mm=depth_mm - surface_deepen_mm,
            thickness_mm=left["thickness_mm"],
            floor_left_mm=left["floor_left_mm"],
            floor_mm=floor,
            max_depth_mm=max(
                0.0, left["reach_mm"] - floor - reach_extra - surface_deepen_mm,
            ),
            nozzle_diameter_mm=nozzle,
            face_name=str(face.get("face_name") or ""),
            content_type=str(content_type),
        )

    # Offsets are FACE-LOCAL on every face: they ride an INNER translate
    # (post-rotation), so the face-aligning rotation itself defines the
    # in-plane axes and +offset_x/+offset_y always slide the content
    # along its own width/height — never along the face normal.
    # Measured through the real pipeline (image → SCAD → OpenSCAD →
    # STL readback) the world-axis mapping per cardinal face is:
    #
    #   top    → +x moves world +x, +y moves world +y
    #   bottom → +x moves world +x, +y moves world −y
    #   front  → +x moves world +x, +y moves world +z
    #   back   → +x moves world +x, +y moves world −z
    #
    # The old cardinal path added offsets to the OUTER translate in
    # world x/y instead — right for top/bottom (both world axes lie in
    # the face plane), silently wrong for front/back (world-y is the
    # face NORMAL there: offset_y_mm changed carve depth instead of
    # sliding the art) and left/right (world-x is the normal).
    #
    # DEPTH handling splits by whether world-Z IS the face normal, not by
    # cardinal-ness: only FLAT cardinal faces (normal ±world-Z: top/bottom)
    # keep the tuned world-Z z_offset shift below.  Side cardinal faces
    # (front/back/left/right) and arbitrary normals (tilted nameplate
    # canvas, sloped trophy face) shift along the face normal via the inner
    # translate's z component — a world-Z shift on a face whose normal
    # isn't world-Z leaves the prism off the material, a silent no-op cut.
    is_cardinal = (
        abs(normal[2]) > 0.9
        or abs(normal[1]) > 0.9
        or abs(normal[0]) > 0.9
    )

    if mode == "deboss":
        boolean_op = "difference"
    else:
        boolean_op = "union"

    # Outer translate always goes to the bare face centre; placement
    # offsets are applied after the rotation (see above).
    tx = cx
    ty = cy
    tz = cz
    surface_lift_mm = 0.0
    surface_deepen_mm = 0.0

    rotation_clause = _rotation_for_normal(normal)

    # The face is not always the surface.  A dome can rise out of a flat
    # plate, a relief can stand on a slab, and a mark cut at the face
    # there is sealed inside the part (a frisbee's text, a plaque's
    # caption).  Where the part stands above the face under the content,
    # a gentle rise moves the mark up to meet the surface and deepens it,
    # so every point is cut its full depth (or a raised mark reaches down
    # to the lowest point); a rise that varies by more than the mark is
    # deep is other geometry, and the mark is refused.
    def _meet_the_surface(content_w: float, content_h: float) -> None:
        nonlocal tx, ty, tz, depth_mm, surface_lift_mm, surface_deepen_mm
        found = footprint_surface_rise(
            model_path, face, (cx, cy, cz),
            content_w, content_h, final_offset_x, final_offset_y,
            carves=carve_footprint,
        )
        if not found["checked"] or found["rise"] <= _SURFACE_RISE_EPS_MM:
            return
        spread = found["rise"] - found["dip"]
        placed = (
            f"{content_type} content {content_w:.1f}x{content_h:.1f}mm on the "
            f"{face.get('face_name', 'target')} face"
        )
        # Moved up only when the whole content sits under one gentle cover.
        # Part on the face and part under something is the edge of another
        # feature (a relief, a boss, a rim), and a cover that varies by more
        # than the mark is deep is a feature too: cut at the face it is
        # sealed in, cut at the cover it carves through the feature.
        straddles = found["dip"] <= _SURFACE_RISE_EPS_MM
        if content_type == "heightmap" or straddles or spread > depth_mm:
            why = (
                "part of it lands on that face and part under something "
                "standing on it"
                if straddles
                else f"the surface there varies by {spread:.1f}mm, more than "
                f"the {depth_mm:.1f}mm mark is deep"
            )
            raise ContentBuriedError(
                f"{placed} would be hidden: the part stands up to "
                f"{found['rise']:.1f}mm above that face where the content "
                f"lands, and {why}.  Cut at the face it would be sealed "
                f"inside the part.  Place it where the face is the outside "
                f"of the part, or on another face."
            )
        lift = found["rise"] if mode == "deboss" else found["dip"]
        unit = _vec.normalize(normal)
        tx, ty, tz = tx + unit[0] * lift, ty + unit[1] * lift, tz + unit[2] * lift
        depth_mm += spread
        surface_lift_mm, surface_deepen_mm = lift, spread
        warnings.append(
            f"{placed}: the part's surface stands {found['dip']:.1f}-"
            f"{found['rise']:.1f}mm above that face there, so the mark was "
            f"moved up to meet the surface"
            + (f" and deepened by {spread:.1f}mm to keep its full depth" if spread > 0.01 else "")
            + "."
        )

    # Build the content-specific extrusion block
    if content_type == "svg":
        # Use content bounds if available, otherwise fall back to viewBox
        svg_w = content_info.get("content_width") or content_info.get("width", 100)
        svg_h = content_info.get("content_height") or content_info.get("height", 100)
        content_cx = content_info.get("content_x_min", 0) + svg_w / 2
        content_cy = content_info.get("content_y_min", 0) + svg_h / 2

        scale_x = target_w / svg_w if svg_w else 1.0
        scale_y = target_h / svg_h if svg_h else 1.0
        # Use uniform scale to preserve aspect ratio
        uniform_scale = min(scale_x, scale_y)
        inner = _svg_content_block(
            content_info, uniform_scale, uniform_scale, content_cx, content_cy,
            svg_id=svg_id, svg_layer=svg_layer,
        )
        # SVG/heightmap content fills the target box by construction, so
        # the box IS the content extent for offset clamping.
        _clamp_offsets(target_w, target_h)
        _check_content_on_material(target_w, target_h)
        _meet_the_surface(target_w, target_h)
        _check_floor_under_cut(target_w, target_h)
        extrude_height = depth_mm + 0.1
        content_block = (
            f"linear_extrude(height={extrude_height:.4f})\n"
            f"            {inner}"
        )
    elif content_type == "heightmap":
        x_scale = target_w / content_info.get("width_px", 100)
        y_scale = target_h / content_info.get("height_px", 100)
        # The raw heightmap has dark=0 / light=1.  For both deboss
        # (difference — pattern must be tall to get subtracted) and
        # emboss (union — pattern must be tall to protrude), we need
        # dark areas to be tall.  Invert the DAT so pattern=1, bg=0.
        heightmap_info = _invert_dat_heightmap(content_info, out)
        content_block = _heightmap_content_block(
            heightmap_info, x_scale, y_scale, depth_mm, mode=mode,
        )
        carve_footprint = _heightmap_carves(heightmap_info, target_w, target_h)
        _clamp_offsets(target_w, target_h)
        _check_content_on_material(target_w, target_h)
        _meet_the_surface(target_w, target_h)
        _check_floor_under_cut(target_w, target_h)
    else:
        # openscad_text — caller can pre-set ``font_size`` in
        # content_info to bypass auto-sizing.  Layout owners (the
        # multi-line helper, brand-spec callers) compute their sizes from
        # the same measured metrics, so an explicit size that fits is
        # honoured VERBATIM — what the caller requested is what ships.
        #
        # Sizing + centering are MEASURED, not estimated: a probe compile
        # gives the text's exact rendered mm bbox (see
        # ``measure_text_block_mm``), so the font is scaled to truly fit
        # the target box and the block is centered by its real bounds.
        # An explicit caller size is clamped DOWN — with a warning — only
        # when its measured bbox would overflow the face or, on an
        # elliptical face, cross the rim: a guard against overflow, never
        # a stylist.  Visual margins are the LAYOUT layer's job
        # (``decoration_helpers.emboss_text_lines_on_face`` /
        # ``decorate_surface``'s pre-fit); the engine fills exactly the
        # box it was asked to fill.
        text_str = content_info.get("text", "")
        text_font = content_info.get("font", "Liberation Sans:style=Bold")
        explicit_font_size = content_info.get("font_size", 0)
        measured_fit = True
        try:
            chosen = float(explicit_font_size) if explicit_font_size else 48.0
            t_w, t_h, _, _ = measure_text_block_mm(text_str, text_font, chosen)
            fit_ratio = min(target_w / t_w, target_h / t_h) if t_w > 0 and t_h > 0 else 1.0
            if not explicit_font_size:
                # Auto: use the target box exactly.
                chosen *= fit_ratio
            elif fit_ratio < 1.0:
                # Explicit but overflowing: shrink to fit, and say so.
                warnings.append(
                    f"text font_size={explicit_font_size} would render "
                    f"{t_w:.0f}mm wide on a {target_w:.0f}mm target — "
                    f"clamped to {chosen * fit_ratio:.1f} to keep the text "
                    f"on the face"
                )
                chosen *= fit_ratio
            text_w_mm, text_h_mm, _, _ = measure_text_block_mm(
                text_str, text_font, chosen
            )
        except TextMeasureError as exc:
            _logger.warning("text probe unavailable (%s) — heuristic fit", exc)
            measured_fit = False
            if explicit_font_size:
                chosen = float(explicit_font_size)
            else:
                # Fallback: the legacy char-aspect estimate.
                char_count = max(1, len(text_str))
                max_font_from_w = target_w / (char_count * 0.6)
                max_font_from_h = target_h * 0.8  # leave vertical margin
                chosen = min(max_font_from_w, max_font_from_h)
            # Estimated extents keep the offset clamp and rim guard alive
            # in the degraded (no-OpenSCAD) path — coarse beats blind.
            text_w_mm = max(1, len(text_str)) * 0.6 * chosen
            text_h_mm = chosen

        # Offsets clamp against the REAL text extents (measured, or
        # estimated on the degraded path) — never the target box.
        _clamp_offsets(text_w_mm, text_h_mm)

        # Rim guard: on an elliptical face (coaster, oval tray) the bbox
        # lies about available width — a run that fits the box can still
        # hang past the rim at its band.  Fit the run's corners inside
        # the inscribed ellipse at its FINAL offsets.  Auto mode absorbs
        # this silently (auto means "fit for me"); an explicit size that
        # had to shrink is a changed promise, so it warns.
        profile = face_inscribed_profile(face)
        if profile is not None and text_w_mm > 0 and text_h_mm > 0:
            rim_k = ellipse_fit_scale(
                profile[0], profile[1],
                text_w_mm / 2.0, text_h_mm / 2.0,
                final_offset_x, final_offset_y,
            )
            # 0.1% dead-band: a layout layer that fitted with the same
            # math re-arrives here through rounded font sizes; a sub-0.1%
            # "shrink" is float noise, not a rim crossing.
            if rim_k < 0.999:
                if explicit_font_size:
                    warnings.append(
                        f"text font_size={explicit_font_size} would cross "
                        f"the rim of the round {face_w:.0f}x{face_h:.0f}mm "
                        f"face at offset ({final_offset_x:.1f}, "
                        f"{final_offset_y:.1f})mm — clamped to "
                        f"{chosen * rim_k:.1f} to keep the text on the face"
                    )
                chosen *= rim_k
                text_w_mm *= rim_k
                text_h_mm *= rim_k

        # Openings: the fit above reads the face's OUTLINE, which cannot
        # see a hole inside it (a tag's lanyard hole, a keychain's ring).
        # When an auto-sized run at the face's centre lands over one, it
        # is re-fitted into the largest part of the face clear of every
        # opening, keeping the same margin from an opening's edge as from
        # the outer edge.  It only moves and shrinks: never larger than
        # the fit above.  A size or position the caller named is kept,
        # and so is the fitted run when no clear part holds text at the
        # legibility floor; the material check below then says it crosses.
        text_cov = _material_coverage(text_w_mm, text_h_mm)
        if (
            text_cov["checked"]
            and text_cov["missed"]
            and not explicit_font_size
            and placement == "center"
            and not offset_x_mm
            and not offset_y_mm
            and text_w_mm > 0
            and text_h_mm > 0
        ):
            from kiln.decoration_helpers import _FDM_TEXT_LEGIBILITY_FLOOR_MM

            clear = fit_box_clear_of_openings(
                model_path, face, (cx, cy, cz), face_w, face_h,
                aspect=text_w_mm / text_h_mm,
                max_h=text_h_mm,
                margin_mm=min_edge_margin_mm,
                prefer=(final_offset_x, final_offset_y),
            )
            if clear is not None:
                fit_h, fit_x, fit_y = clear
                k = fit_h / text_h_mm
                if chosen * k >= _FDM_TEXT_LEGIBILITY_FLOOR_MM:
                    chosen *= k
                    text_w_mm *= k
                    text_h_mm *= k
                    final_offset_x, final_offset_y = fit_x, fit_y
                    text_cov = _material_coverage(text_w_mm, text_h_mm)
                    warnings.append(
                        f"the text was placed clear of an opening in the "
                        f"{fence(face.get('face_name', 'target'))} face: "
                        f"{text_w_mm:.1f}x{text_h_mm:.1f}mm at offset "
                        f"({final_offset_x:.1f}, {final_offset_y:.1f})mm, "
                        f"{min_edge_margin_mm:.1f}mm from the opening's edge"
                    )

        # After the rim guard and the opening fit, so it judges the run
        # that will be cut.
        final_text_size = (float(text_w_mm), float(text_h_mm))
        _check_content_on_material(text_w_mm, text_h_mm, text_cov)
        _meet_the_surface(text_w_mm, text_h_mm)
        _check_floor_under_cut(text_w_mm, text_h_mm)

        if measured_fit:
            f_w, f_h, f_minx, f_miny = measure_text_block_mm(
                text_str, text_font, chosen
            )
            content_info = {
                **content_info,
                "font_size": round(chosen, 2),
                # Center by the MEASURED bbox — exact for any glyphs, on
                # any OpenSCAD build (textmetrics ships feature-flagged
                # and returns undef on stock builds, which silently broke
                # the old centering translate).
                "_measured_center": (-(f_minx + f_w / 2), -(f_miny + f_h / 2)),
            }
        else:
            content_info = {**content_info, "font_size": round(chosen, 1)}
        inner = _text_content_block(content_info)
        extrude_height = depth_mm + 0.1
        content_block = (
            f"linear_extrude(height={extrude_height:.4f})\n"
            f"            {inner}"
        )

    # Compute translate Z component depending on mode and face orientation.
    #
    # The content prism is created as linear_extrude(height=depth_mm + 0.1)
    # pointing in +Z in the content's local frame.  _rotation_for_normal()
    # then aligns the prism's +Z with the face normal direction.  This means
    # for a FLIPPED face (normal has a strong -Z component), the prism ends
    # up pointing in -Z in world coordinates — the OPPOSITE side of the
    # material it should be cutting.  Previously `z_offset = -depth_mm`
    # shifted the prism even further away from material for bottom faces,
    # leaving it entirely outside the model (Z=[-1.7, -0.8] vs tray Z=[0,18])
    # and producing a silent no-op subtraction.
    #
    # Fix: when the face normal points downward, the prism (post-rotate) lives
    # at Z=[-h, 0] relative to the face center.  Shift it by +depth_mm so the
    # prism's near end penetrates the material by exactly depth_mm and its far
    # end stays 0.1mm proud of the surface.  This mirrors the top-face
    # behavior, which shifts by -depth_mm for the same result.
    #
    # The shift is depth_mm, never the full extrude_height (depth_mm +
    # 0.1): shifting by the extrude height pushes the whole 0.1mm overlap
    # INSIDE the material, so the cut runs 0.1mm too deep and the overlap
    # whose entire job is to stop the prism ending exactly ON the surface
    # ends up exactly on it, leaving the bottom face zero tolerance
    # against face-centroid drift while the top face keeps 0.1mm.
    extrude_height = depth_mm + 0.1
    # A cardinal face is "flat" only when its normal is ±world-Z (top /
    # bottom).  There, and ONLY there, is world-Z the face normal, so the
    # deboss prism can be pushed into the body by a world-Z shift on the
    # outer translate.  On the SIDE cardinal faces (front/back/left/right)
    # world-Z lies IN the face plane — a world-Z shift slides the prism
    # sideways, never into the body, so a text/SVG deboss silently no-ops
    # (a word on a front face carves nothing).  Those faces therefore
    # take the same face-local inner-translate depth shift the
    # non-cardinal path uses: the prism moves along local +Z, which the
    # rotation has already aligned with the outward face normal, so depth
    # penetrates the body for ANY orientation.  Heightmap keeps its own
    # z-scale contract (flat-topped at the surface) on every face.
    cardinal_flat = is_cardinal and abs(normal[2]) > 0.9
    if cardinal_flat:
        # Flat cardinal face (top/bottom): world-Z shift on the outer
        # translate (unchanged — the face's local Z aligns with ±world-Z).
        if mode == "deboss":
            if content_type == "heightmap":
                # Heightmap deboss uses a negative Z scale (see
                # _heightmap_content_block) so the prism is flat-TOPPED and
                # varying-BOTTOMED.  Translating to cz puts the flat top
                # exactly on the face surface; the varying bottom extends
                # INTO the material by (depth + 0.1) * hmap.  Cut depth is
                # proportional across all hmap values, not a step function.
                z_offset = 0.0
            elif normal[2] < -0.9:
                # SVG/text deboss on a bottom face: prism was flipped by
                # rotate([180,0,0]), so it spans [-extrude_height, 0]
                # relative to the face.  Shift up by depth_mm — NOT by
                # extrude_height — so it penetrates depth_mm into the body
                # above and leaves the 0.1mm overlap proud of the surface.
                z_offset = depth_mm
            else:
                # SVG/text deboss on a top face: prism already points toward
                # the body after (no) rotation; shift by -depth_mm so far
                # end penetrates depth.
                z_offset = -depth_mm
        else:
            # Emboss — protrude outward from the surface.  Rotation already
            # orients the prism outward; no additional Z shift needed for top
            # faces.  For bottom faces the prism (post-flip) sits at Z=[-h, 0]
            # in world frame, which is already OUTSIDE the material above —
            # correct for a raised emboss on the tray underside.
            z_offset = 0.0

        translate_line = f"translate([{tx:.6f}, {ty:.6f}, {tz + z_offset:.6f}])"
        # Placement offsets compose post-rotation so they stay in the
        # face plane.  Depth stays on the outer world-Z shift, inner z = 0.
        if final_offset_x or final_offset_y:
            inner_translate_line = (
                f"translate([{final_offset_x:.6f}, "
                f"{final_offset_y:.6f}, 0])\n        "
            )
        else:
            inner_translate_line = ""
    else:
        # Side cardinal faces (front/back/left/right) AND non-cardinal
        # (arbitrary) normals: outer translate goes to bare face center;
        # offsets and deboss-shift are applied AFTER rotation in face-local
        # space so they compose along the face's u/v/normal axes regardless
        # of world orientation.
        if mode == "deboss":
            if content_type == "heightmap":
                local_z_shift = 0.0
                local_extrude_override = None
            else:
                # Shift the prism INTO the body by depth_mm along the
                # face normal (which is local +Z post-rotation), then
                # extrude back out by (depth_mm + 1.0) so the prism
                # robustly straddles the face surface — 1mm OUTSIDE
                # the body, full depth_mm INSIDE.  The 1mm outward
                # overlap (vs the cardinal-face 0.1mm) absorbs face-
                # centroid jitter from chained deboss operations:
                # each deboss carving subtly shifts the centroid off
                # the actual face plane (deboss-floor pulls it
                # inward), and a chained CEO-after-name deboss with
                # only 0.1mm overlap silently no-ops because the
                # prism never crosses the surface.
                local_z_shift = -depth_mm
                local_extrude_override = depth_mm + 1.0
        else:
            local_z_shift = 0.0
            local_extrude_override = None

        translate_line = f"translate([{tx:.6f}, {ty:.6f}, {tz:.6f}])"
        inner_translate_line = (
            f"translate([{final_offset_x:.6f}, "
            f"{final_offset_y:.6f}, {local_z_shift:.6f}])\n        "
        )

        # If the local-frame deboss path needs a different extrude
        # height to straddle the surface robustly, rebuild the
        # content_block with the override.
        if local_extrude_override is not None and content_type == "openscad_text":
            inner_text = _text_content_block(content_info)
            content_block = (
                f"linear_extrude(height={local_extrude_override:.4f})\n"
                f"            {inner_text}"
            )
        elif local_extrude_override is not None and content_type == "svg":
            # Same idea for SVG content — rebuild with override height.
            # _svg_content_block was already called above; we need the
            # raw inner.  Recompute it here for the override case.
            svg_w_o = content_info.get("content_width") or content_info.get("width", 100)
            svg_h_o = content_info.get("content_height") or content_info.get("height", 100)
            content_cx_o = content_info.get("content_x_min", 0) + svg_w_o / 2
            content_cy_o = content_info.get("content_y_min", 0) + svg_h_o / 2
            scale_x_o = target_w / svg_w_o if svg_w_o else 1.0
            scale_y_o = target_h / svg_h_o if svg_h_o else 1.0
            uniform_scale_o = min(scale_x_o, scale_y_o)
            inner_svg = _svg_content_block(
                content_info, uniform_scale_o, uniform_scale_o,
                content_cx_o, content_cy_o,
                svg_id=svg_id, svg_layer=svg_layer,
            )
            content_block = (
                f"linear_extrude(height={local_extrude_override:.4f})\n"
                f"            {inner_svg}"
            )

    # ``additional_pre_text_transform`` is the smart-flip injection point.
    # Callers (decoration_helpers.emboss_text_on_face) consult
    # ``select_bottom_face_flip`` for bottom faces; if the helper picks
    # the ``mirror`` alternative for a tall-narrow face, the caller
    # passes ``additional_pre_text_transform='mirror([1, 0, 0])\n
    # '`` so the SCAD chain becomes ``rotate-align → mirror → text``.
    # Wide-shallow faces (and non-bottom faces) leave this empty so
    # only the standard rotation runs.
    pre_text_clause = additional_pre_text_transform
    if pre_text_clause and not pre_text_clause.endswith(("\n", "\n        ")):
        # Normalise indentation so the injected clause aligns with
        # rotation_clause / inner_translate_line.
        pre_text_clause = pre_text_clause.rstrip() + "\n            "

    # The mark alone: the statement that draws it in the model's frame.
    mark_scad = (
        f'{translate_line}\n'
        f'    {rotation_clause}{inner_translate_line}{pre_text_clause}{content_block}'
    )
    scad_code = (
        f'// Generated by Kiln emboss_generator\n'
        f'// Mode: {mode} | Depth: {depth_mm} mm | Face: {face.get("face_name", "unknown")}\n'
        f'// Content type: {content_type}\n'
        f'\n'
        f'{boolean_op}() {{\n'
        f'    import("{_escape_scad_string(str(model_path))}");\n'
        f'    {translate_line}\n'
        f'        {rotation_clause}{inner_translate_line}{pre_text_clause}{content_block}\n'
        f'}}\n'
    )

    scad_path.write_text(scad_code, encoding="utf-8")
    mark = {
        "op": boolean_op,
        "scad": mark_scad,
        "kind": "text" if content_type == "openscad_text" else content_type,
    }
    _write_mark_handoff(scad_path, scad_code, model_path, mark)

    openscad_cmd = f'openscad -o "{output_stl_path}" "{scad_path}"'

    result = {
        "scad_path": str(scad_path),
        "output_stl_path": str(output_stl_path),
        "openscad_command": openscad_cmd,
        "mark": mark,
    }
    if final_text_size is not None:
        result["text_size_mm"] = {
            "width": round(final_text_size[0], 1), "height": round(final_text_size[1], 1),
        }
    if warnings:
        result["warnings"] = warnings
    return result


#: Beside a generated ``.scad``: the mark it applies, for the compile step.
_MARK_HANDOFF_SUFFIX = ".mark.json"


def _write_mark_handoff(scad_path: Path, scad_code: str, model_path: str, mark: dict) -> None:
    """Leave *mark* beside *scad_path* for :func:`compile_embossed_model`.

    Generating and compiling are two calls, so the mark travels in a file,
    keyed by the text it was generated with: a ``.scad`` rewritten since by
    anything else carries a stale hand-off, and the compile ignores it.
    """
    handoff = {
        **mark,
        "input": str(model_path),
        "scad_sha256": hashlib.sha256(scad_code.encode("utf-8")).hexdigest(),
    }
    try:
        Path(f"{scad_path}{_MARK_HANDOFF_SUFFIX}").write_text(json.dumps(handoff), encoding="utf-8")
    except OSError:
        _logger.debug("emboss: mark hand-off not written for %s", scad_path, exc_info=True)


def _sealed_hollows(mesh_path: str) -> int | None:
    """Closed pieces of *mesh_path* that enclose negative volume: hollows.

    A file the triangle arrays leave aside (not an STL, or an STL with a
    piece that is not closed) is read as every door reads pieces
    (:mod:`kiln.mesh_bodies`), so the answer is the same on any install."""
    mesh = None
    try:
        from kiln.mesh_closure import inside_out_pieces
        from kiln.mesh_frame import load_mesh

        counted = inside_out_pieces(mesh_path)
        if counted is not None:
            return counted
        mesh = load_mesh(mesh_path, force="mesh")
        return _inside_out_sealed_pieces(mesh)
    except Exception:  # noqa: BLE001 — a check that cannot read stands aside
        _logger.debug("hollow check could not read %s", mesh_path, exc_info=True)
        return None
    finally:
        if mesh is not None:
            from kiln.openscad_runner import release_checked_mesh

            mesh = None  # the last reference, dropped so the collection can free it
            release_checked_mesh()


def _inside_out_sealed_pieces(mesh: Any) -> int:
    """How many sealed pieces of the loaded *mesh* enclose negative volume."""
    import numpy as np

    from kiln.mesh_bodies import read_mesh
    from kiln.mesh_closure import _INSIDE_OUT_VOLUME

    reading = read_mesh(mesh)
    corners = np.asarray(mesh.vertices, dtype=np.float64)[np.asarray(mesh.faces, dtype=np.int64)]
    signed = np.einsum("ij,ij->i", corners[:, 0], np.cross(corners[:, 1], corners[:, 2])) / 6.0
    piece = np.asarray(reading.face_piece)
    own = piece >= 0
    volume = np.bincount(piece[own], weights=signed[own], minlength=reading.piece_count)
    return sum(
        1 for i, found in enumerate(reading.pieces) if found.sealed and volume[i] < _INSIDE_OUT_VOLUME
    )


def _new_sealed_hollows(scad_text: str, output_path: str) -> int:
    """Hollows the compile of *scad_text* added to the mesh it imported."""
    match = _SCAD_MESH_IMPORT_RE.search(scad_text or "")
    if not match or not output_path.lower().endswith(".stl"):
        return 0
    before = _sealed_hollows(match.group(1))
    after = _sealed_hollows(output_path)
    if before is None or after is None:
        return 0
    return max(0, after - before)


def _record_mark(scad_path: str, scad_text: str, output_path: str) -> None:
    """Record the mark *scad_path* applied beside the mesh it compiled to."""
    from kiln import mesh_marks

    try:
        handoff = json.loads(Path(f"{scad_path}{_MARK_HANDOFF_SUFFIX}").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if handoff.get("scad_sha256") != hashlib.sha256(scad_text.encode("utf-8")).hexdigest():
        return
    mesh_marks.note_mark(handoff["input"], output_path, handoff)


# ---------------------------------------------------------------------------
# Compilation
# ---------------------------------------------------------------------------

def _find_openscad(openscad_path: str | None = None) -> str:
    """Locate the OpenSCAD binary.

    Search order:
    1. *openscad_path* if provided.
    2. macOS application bundle path.
    3. ``openscad`` on ``$PATH``.
    4. Homebrew fallback paths.

    Raises :class:`FileNotFoundError` if no executable is found.

    .. note::
        This function also caches the detected OpenSCAD version so callers
        can warn about outdated builds without paying the subprocess cost
        twice.  SVG-based operations should call
        :func:`_find_openscad_for_svg` instead, which hard-fails on
        OpenSCAD < 2024.
    """
    attempted: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _try_candidate(candidate: str) -> str | None:
        if not candidate or candidate in seen:
            return None
        seen.add(candidate)
        if not os.path.isfile(candidate):
            attempted.append((candidate, "not found"))
            return None
        if not os.access(candidate, os.X_OK):
            attempted.append((candidate, "not executable"))
            return None

        ok, reason = _probe_openscad_runs(candidate)
        if not ok:
            attempted.append((candidate, reason or "openscad --version failed"))
            return None

        _detect_and_cache_version(candidate)
        _warn_if_outdated()
        return candidate

    # Check env var fast path first (CLAUDE.md rule: env vars > config > defaults)
    if not openscad_path:
        openscad_path = os.environ.get("KILN_OPENSCAD_PATH")

    if openscad_path:
        found = _try_candidate(openscad_path)
        if found:
            return found

    # macOS bundle — handle versioned app names (e.g. OpenSCAD-2021.01.app)
    if platform.system() == "Darwin":
        import glob as _glob

        for pattern in [
            "/Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD",
            "/Applications/OpenSCAD-*.app/Contents/MacOS/OpenSCAD",
        ]:
            for mac_path in sorted(_glob.glob(pattern)):
                found = _try_candidate(mac_path)
                if found:
                    return found

    # $PATH
    on_path = shutil.which("openscad")
    if on_path:
        found = _try_candidate(on_path)
        if found:
            return found

    # Homebrew fallback (MCP servers may not inherit full $PATH)
    for brew_path in ["/opt/homebrew/bin/openscad", "/usr/local/bin/openscad"]:
        found = _try_candidate(brew_path)
        if found:
            return found

    attempted_msg = "\n".join(
        f"  - {path} -> {reason}"
        for path, reason in attempted
    )
    if attempted_msg:
        attempted_msg = "Tried OpenSCAD candidates:\n" + attempted_msg + "\n"
    hint = _openscad_sandbox_hint([reason for _path, reason in attempted])

    raise FileNotFoundError(
        "OpenSCAD not found or not usable on this machine.\n"
        + attempted_msg
        + hint
        + "Install it for 3D model generation:\n"
        + _OPENSCAD_UPGRADE_INSTRUCTIONS
    )


def _detect_and_cache_version(binary: str) -> None:
    """Detect and cache the OpenSCAD version if not already cached."""
    global _openscad_version_cache  # noqa: PLW0603
    if _openscad_version_cache is None:
        _openscad_version_cache = _detect_openscad_version(binary)


def _warn_if_outdated() -> None:
    """Log a one-time WARNING when the cached OpenSCAD version is < 2024."""
    global _upgrade_warned  # noqa: PLW0603
    if _upgrade_warned:
        return
    version = _openscad_version_cache or ""
    year = _openscad_version_year(version)
    if year and year < _OPENSCAD_MIN_VERSION_YEAR:
        _upgrade_warned = True
        _logger.warning(
            "OpenSCAD %s is outdated. Upgrade for 20-100x faster compiles "
            "and reliable SVG support:\n%s",
            version,
            _OPENSCAD_UPGRADE_INSTRUCTIONS,
        )


def _openscad_install_command() -> str:
    """The platform-appropriate command to install the modern OpenSCAD build."""
    system = platform.system()
    if system == "Darwin":
        return "brew install --cask openscad@snapshot"
    if system == "Linux":
        return "sudo snap install openscad --edge"
    return "Download the latest from https://openscad.org/downloads#snapshots"


def openscad_version_warning() -> dict | None:
    """A user-facing upgrade notice when the installed OpenSCAD is older than the
    minimum recommended year, else ``None``.

    An old build is ~20-100x slower (no Manifold backend) and silently fails SVG
    booleans, so a maker deserves to know — the buried ``_warn_if_outdated`` log
    isn't enough.  Callers (e.g. ``compile_scad``) attach this to their result so
    the warning shows up at the moment someone actually makes something, not only
    at the ``get_started`` front door.  Reuses the cached version detection, so it
    costs no extra subprocess.  A *missing* OpenSCAD returns ``None`` here — that
    case is handled prominently by ``get_started``.
    """
    version = get_openscad_version()
    if not version:
        return None
    year = _openscad_version_year(version)
    if not year or year >= _OPENSCAD_MIN_VERSION_YEAR:
        return None
    return {
        "version": version,
        "status": "outdated",
        "message": _OPENSCAD_UPGRADE_MSG,
        "install_command": _openscad_install_command(),
    }


def _find_openscad_for_svg(openscad_path: str | None = None) -> str:
    """Locate the OpenSCAD binary and hard-fail if version < 2024.

    SVG ``import()`` inside ``difference()`` silently fails on OpenSCAD
    2021, producing no geometry change.  This function rejects outdated
    builds with an actionable upgrade message so users don't waste time
    debugging phantom failures.

    For operations that do not use SVG import (pure geometry, text,
    heightmaps), use :func:`_find_openscad` instead.

    Raises :class:`FileNotFoundError` if binary is not found.
    Raises :class:`RuntimeError` if binary is OpenSCAD < 2024.
    """
    binary = _find_openscad(openscad_path)
    version = _openscad_version_cache or ""
    year = _openscad_version_year(version)
    if year and year < _OPENSCAD_MIN_VERSION_YEAR:
        raise RuntimeError(
            f"OpenSCAD {version} detected. {_OPENSCAD_UPGRADE_MSG}"
        )
    return binary


def compile_embossed_model(
    scad_path: str,
    output_stl_path: str,
    *,
    openscad_path: str | None = None,
    timeout: int = 120,
    export_format: str = "stl",
    decoration_meta: dict[str, Any] | None = None,
    face_normal: list[float] | tuple[float, float, float] | None = None,
) -> dict[str, Any]:
    """Compile a ``.scad`` file to STL or 3MF using the OpenSCAD CLI.

    Parameters
    ----------
    scad_path:
        Path to the ``.scad`` file (as generated by
        :func:`generate_emboss_scad`).
    output_stl_path:
        Destination path for the compiled output.  When *export_format* is
        ``"3mf"`` the caller should supply a ``.3mf`` path here; if a
        ``.stl`` path is given it is rewritten to ``.3mf`` automatically.
    openscad_path:
        Explicit path to the OpenSCAD binary.  If ``None``, the function
        searches common locations.
    timeout:
        Maximum compilation time in seconds.
    export_format:
        Output format — ``"stl"`` (default, backwards-compatible) or
        ``"3mf"`` (preserves ``color()`` information, requires OpenSCAD
        2024+).  Falls back to STL silently if the installed OpenSCAD
        version is older than 2024.
    decoration_meta:
        Optional free-form metadata about the decoration being carved
        (mode, depth, content type…), stored verbatim in the face-
        provenance sidecar (see below).
    face_normal:
        Optional normal of the decorated face; enables the sidecar's
        floors/walls split.

    Returns
    -------
    dict
        ``stl_path`` — path to the output file (kept for backwards
        compatibility; identical to *output_path*).
        ``output_path`` — path to the output file (STL or 3MF).
        ``export_format`` — the format actually used (``"stl"`` or
        ``"3mf"``).
        ``file_size`` — size of the output file in bytes.
        ``compile_time_seconds`` — wall-clock compilation time.
        ``success`` — boolean indicating whether compilation succeeded.
        ``error`` — error message string (only present when *success* is
        ``False``).
        ``decoration_faces`` — present when face provenance was recorded
        (see below): dict with ``sidecar_path``, ``count``, and the
        floors/walls split counts when available.

    Face provenance
    ---------------
    On a successful compile whose ``.scad`` imports a mesh (the
    deboss/emboss pattern: ``difference()``/``union()`` against an
    imported STL/OBJ), the output is diffed against that imported mesh
    and the triangles the boolean CREATED — recess floors and walls, or
    raised emboss geometry — are recorded in a
    ``<output>.decoration_faces.json`` sidecar via
    :func:`kiln.decoration_faces.record_decoration_faces`.  This runs
    here, at the one chokepoint every decoration door funnels through,
    so no door needs its own recording branch.  Best-effort: a recording
    failure never fails the compile.
    """
    # Detect whether the .scad file uses SVG import() — if so we need
    # OpenSCAD 2024+ because 2021 silently fails SVG booleans.
    _uses_svg = False
    _scad_text = ""
    try:
        _scad_text = Path(scad_path).read_text(encoding="utf-8")
        _uses_svg = ".svg" in _scad_text and "import(" in _scad_text
    except OSError:
        pass

    try:
        exe = _find_openscad_for_svg(openscad_path) if _uses_svg else _find_openscad(openscad_path)
    except (FileNotFoundError, RuntimeError) as exc:
        return {
            "stl_path": output_stl_path,
            "output_path": output_stl_path,
            "export_format": export_format,
            "file_size": 0,
            "compile_time_seconds": 0.0,
            "success": False,
            "error": _plain_words.sentence(exc),
            **_plain_words.detail_field(exc),
        }

    import os as _os

    backend = _os.environ.get("KILN_OPENSCAD_BACKEND", "manifold")
    version = get_openscad_version(exe)
    version_year = _openscad_version_year(version)
    use_manifold = version_year >= 2024 and backend == "manifold"

    # 3MF export requires OpenSCAD 2024+; fall back to STL on older versions.
    use_3mf = export_format == "3mf" and version_year >= 2024
    if export_format == "3mf" and not use_3mf:
        _logger.warning(
            "OpenSCAD %s does not support 3MF export (need 2024+); falling back to STL",
            version or "unknown",
        )

    # Resolve the actual output path — rewrite extension when needed.
    if use_3mf:
        output_path = str(Path(output_stl_path).with_suffix(".3mf"))
    else:
        output_path = str(Path(output_stl_path).with_suffix(".stl"))
    actual_format = "3mf" if use_3mf else "stl"

    def _build_cmd(*, with_manifold: bool) -> list[str]:
        c = [exe, "-o", output_path]
        if not use_3mf:
            # Binary STL, as a make's compile already writes
            # (kiln.generation.openscad): OpenSCAD's text STL is about 3.5x
            # the size, and a photo relief's text file can pass the hosted
            # store's size limit, so the carve is made and cannot be handed
            # back.  Kiln's stamp and receipt id fit a binary header; the
            # license is told to the person in the reply, the 3MF and
            # LICENSE.txt.
            c += ["--export-format", "binstl"]
        # Use Manifold backend on OpenSCAD 2024+ for 20-100x faster boolean ops.
        # Manifold uses multithreaded double-precision FP instead of CGAL's
        # exact arithmetic. Opt-out via KILN_OPENSCAD_BACKEND=cgal env var.
        if with_manifold:
            c.append("--backend=manifold")
        elif version_year >= 2024:
            # 2024+ runs Manifold unless told otherwise, so CGAL is named.
            c.append("--backend=cgal")
        # Enable textmetrics() on 2024+ for improved font metrics in text().
        if version_year >= 2024:
            c.append("--enable=textmetrics")
        c.append(scad_path)
        return c

    cmd = _build_cmd(with_manifold=use_manifold)
    start = time.monotonic()
    try:
        result = run_openscad(cmd, timeout=timeout, output_path=output_path)
        elapsed = time.monotonic() - start
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - start
        return {
            "stl_path": output_path,
            "output_path": output_path,
            "export_format": actual_format,
            "file_size": 0,
            "compile_time_seconds": round(elapsed, 2),
            "success": False,
            "error": f"OpenSCAD compilation timed out after {timeout}s",
        }

    # Auto-fallback: if Manifold compile failed, retry with CGAL backend.
    # Not when the source left a part out: a missing library or module is
    # missing for CGAL too, and the retry would only double the wait.
    if result.returncode != 0 and use_manifold and not getattr(result, "left_out_parts", None):
        global _manifold_benchmarked  # noqa: PLW0603
        # Don't blame Manifold for a crash that happened before OpenSCAD
        # chose a backend: run_openscad has already exhausted its retries
        # by this point, so a still-crashed process reached here without
        # Manifold having done anything.  CGAL is still worth a try — it
        # is one more launch, and one more roll of the startup dice.
        if crashed_on_startup(result):
            _logger.warning(
                "OpenSCAD crashed during startup, not in Manifold — trying the "
                "CGAL backend as one more attempt."
            )
        else:
            _logger.warning("Manifold compile failed, retrying with CGAL backend")
        cgal_cmd = _build_cmd(with_manifold=False)
        start = time.monotonic()
        try:
            result = run_openscad(cgal_cmd, timeout=timeout, output_path=output_path)
            elapsed = time.monotonic() - start
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - start
            return {
                "stl_path": output_path,
                "output_path": output_path,
                "export_format": actual_format,
                "file_size": 0,
                "compile_time_seconds": round(elapsed, 2),
                "success": False,
                "error": f"OpenSCAD CGAL compilation timed out after {timeout}s",
            }

    if result.returncode != 0:
        return {
            "stl_path": output_path,
            "output_path": output_path,
            "export_format": actual_format,
            "file_size": 0,
            "compile_time_seconds": round(elapsed, 2),
            "success": False,
            "error": result.stderr.strip() or result.stdout.strip(),
        }

    # Log Manifold benchmark once per session on first successful compile.
    if use_manifold:
        global _manifold_benchmarked  # noqa: PLW0603
        if not _manifold_benchmarked:
            _manifold_benchmarked = True
            _logger.info(
                "Manifold backend: %.2fs compile. "
                "OpenSCAD 2026 with Manifold enables 20-100x faster boolean operations.",
                elapsed,
            )

    out = Path(output_path)
    file_size = out.stat().st_size if out.exists() else 0

    result_dict: dict[str, Any] = {
        "stl_path": output_path,
        "output_path": output_path,
        "export_format": actual_format,
        "file_size": file_size,
        "compile_time_seconds": round(elapsed, 2),
        "success": True,
    }

    # A mark never leaves a hollow sealed inside the part: that is a mark
    # nobody can see, cut where the face was covered.  The placement check
    # in generate_emboss_scad prevents it; this catches what it missed.
    sealed = _new_sealed_hollows(_scad_text, output_path)
    if sealed:
        result_dict.update(
            success=False,
            error=(
                f"The decoration left {sealed} hollow(s) sealed inside the "
                f"part: it was cut where the face is covered, so it would not "
                f"be seen.  Place it where the face is the outside of the part."
            ),
        )
        return result_dict

    # The mark this compile applied, beside the mesh, so the decorated mesh
    # can be traced back to its source plus every mark since.
    _record_mark(scad_path, _scad_text, output_path)

    # Face provenance: the scad's imported mesh is the pre-carve model, so
    # this is the one moment both sides of the boolean are known.  Every
    # decoration door funnels through this compile, which is what makes
    # recording here the ONE shared helper instead of a per-door branch.
    faces_record = _record_face_provenance(
        _scad_text,
        output_path,
        decoration_meta=decoration_meta,
        face_normal=face_normal,
    )
    if faces_record is not None:
        summary: dict[str, Any] = {
            "sidecar_path": faces_record.get("sidecar_path"),
            "count": len(faces_record.get("face_indices", [])),
        }
        if "floor_indices" in faces_record:
            summary["floors"] = len(faces_record["floor_indices"])
            summary["walls"] = len(faces_record["wall_indices"])
        result_dict["decoration_faces"] = summary

    return result_dict


#: Mesh import inside a generated .scad — the pre-carve model the boolean
#: consumed.  SVG imports (2D content) deliberately do not match.
_SCAD_MESH_IMPORT_RE = re.compile(
    r'import\s*\(\s*(?:file\s*=\s*)?"([^"]+\.(?:stl|obj|3mf))"',
    re.IGNORECASE,
)


def _record_face_provenance(
    scad_text: str,
    output_path: str,
    *,
    decoration_meta: dict[str, Any] | None,
    face_normal: list[float] | tuple[float, float, float] | None,
) -> dict[str, Any] | None:
    """Diff the compiled output against the scad's imported mesh and record
    the carve-created faces in a sidecar.  Best-effort; ``None`` when the
    scad imports no mesh, the source is gone, or recording fails."""
    match = _SCAD_MESH_IMPORT_RE.search(scad_text)
    if not match:
        return None
    source_mesh = match.group(1)
    if not os.path.isfile(source_mesh):
        return None
    from kiln.decoration_faces import record_decoration_faces

    return record_decoration_faces(
        source_mesh,
        output_path,
        decoration=decoration_meta,
        face_normal=face_normal,
    )


# ---------------------------------------------------------------------------
# Boolean success heuristic
# ---------------------------------------------------------------------------

#: Two meshes whose enclosed volumes differ by less than this are the same
#: volume: a carve smaller than this changed nothing a printer can lay down.
_NOOP_VOLUME_EPS_MM3 = 0.01


def check_boolean_success(input_stl: str, output_stl: str, *, tolerance: float = 0.05) -> bool:
    """Check if a boolean operation produced meaningful geometry change.

    Compares the two meshes' geometry (triangle count and enclosed volume,
    :func:`mesh_signature`): an unchanged mesh means the boolean did nothing
    -- for example, OpenSCAD's ``import()`` of thin SVG polygons can produce
    degenerate geometry that ``difference()`` silently ignores.  File sizes
    are compared only when a mesh cannot be read, and only between files of
    one STL format: a binary file is about a third of a text one's size, so a
    size compared across formats says nothing about the geometry.

    Returns ``True`` when the boolean appears to have succeeded (i.e.
    the output differs meaningfully from the input).
    """
    sig_in = mesh_signature(input_stl)
    sig_out = mesh_signature(output_stl)
    if sig_in is not None and sig_out is not None:
        return sig_in[0] != sig_out[0] or abs(sig_in[1] - sig_out[1]) > _NOOP_VOLUME_EPS_MM3
    try:
        input_size = os.path.getsize(input_stl)
        output_size = os.path.getsize(output_stl)
    except OSError:
        # If we can't stat either file, assume success (don't block).
        return True
    if input_size == 0 or _stl_is_text(input_stl) != _stl_is_text(output_stl):
        return True
    return abs(output_size - input_size) > input_size * tolerance


def _stl_is_text(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(5).lower() == b"solid"
    except OSError:
        return False


def mesh_signature(stl_path: str) -> tuple[int, float] | None:
    """Return ``(triangle_count, signed_volume_mm3)`` for an STL mesh.

    The signed volume is the divergence-theorem tetrahedron sum — exact
    for a closed mesh, and equally deterministic for an open one, which
    is all identity comparison needs.  Returns ``None`` when the file
    cannot be parsed (callers must then skip the comparison, never
    guess).
    """
    try:
        from kiln.surface_intelligence import _parse_stl

        tris = _parse_stl(stl_path)
    except Exception:
        return None
    volume = 0.0
    for tri in tris:
        (x1, y1, z1), (x2, y2, z2), (x3, y3, z3) = tri["vertices"]
        volume += (
            x1 * (y2 * z3 - y3 * z2)
            - y1 * (x2 * z3 - x3 * z2)
            + z1 * (x2 * y3 - x3 * y2)
        ) / 6.0
    return len(tris), volume


def meshes_geometrically_identical(input_stl: str, output_stl: str) -> bool:
    """True when two meshes have the same triangle count AND volume.

    This is the honest post-carve check :func:`check_boolean_success`'s
    file-size heuristic cannot give: a boolean whose cutter never touched
    the body re-emits the input geometry, possibly re-tessellated into a
    different file size, so byte deltas pass while nothing was carved.
    Identical triangle count plus identical enclosed volume (within
    0.01mm³) means the carve was a no-op.  Parse failures return False —
    an unreadable mesh must not be branded a no-op.
    """
    sig_in = mesh_signature(input_stl)
    sig_out = mesh_signature(output_stl)
    if sig_in is None or sig_out is None:
        return False
    return sig_in[0] == sig_out[0] and abs(sig_in[1] - sig_out[1]) < _NOOP_VOLUME_EPS_MM3


# ---------------------------------------------------------------------------
# QR code OpenSCAD module — Business feature, lives in kiln-pro
# ---------------------------------------------------------------------------

def generate_qr_openscad_module(
    url: str,
    module_name: str = "qr_code",
    target_size_mm: float = 38.0,
    border: int = 1,
) -> tuple[str, dict]:
    """Generate an OpenSCAD module for a QR code (Business feature).

    QR codes are drawn on Kiln's servers.  Where this module cannot draw one
    it raises :class:`ImportError` with a sentence true for the caller's
    plan: an account whose plan includes QR codes is pointed at the tool that
    makes them, and nobody already on the plan is told to upgrade.
    """
    try:
        from kiln_pro.decoration.qr_openscad import generate_qr_openscad_module as _impl
    except ImportError:
        raise ImportError(_qr_unavailable_message()) from None
    return _impl(url, module_name=module_name, target_size_mm=target_size_mm, border=border)


def _qr_unavailable_message() -> str:
    """Why no QR code was drawn here, worded for the caller's plan."""
    from kiln.tiers_and_terms import plan_offer

    offer = plan_offer("pro", "A QR code on a part")
    if offer.covered:
        return (
            "QR codes are made on Kiln's servers, not in this install. Your plan "
            "includes them: use decorate_surface with content='qr:https://...'."
        )
    return offer.words or "A QR code on a part is part of Kiln Pro: https://kiln3d.com/pricing"
