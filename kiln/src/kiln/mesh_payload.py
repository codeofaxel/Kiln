"""``kiln.mesh.v1`` — the wire format Kiln's 3D stage reads.

A mesh on disk is not something a conversation can render.  This module is
the one place that turns one into something a viewer can: base64 typed
arrays, a bounding box, and enough honesty about size that an enormous mesh
degrades to a still image instead of wedging the transport.

It is a serialization contract, not a renderer and not a judgement about
geometry — every consumer of Kiln's stage (the inline MCP-App panel, the
hosted viewer link, the web app) decodes exactly this shape, so it lives
here where all of them can reach it.  Two copies of a wire format is two
wire formats.

THE PAYLOAD
-----------
A JSON-safe dict.  Binary buffers are base64-encoded **little-endian**
typed arrays (JS ``Float32Array`` / ``Uint32Array`` / ``Uint8Array`` read
platform-endian, which is LE on every client Kiln targets)::

    {
      "kind": "kiln.mesh.v1",
      "units": "mm",
      "up": "y",                       # positions are ALREADY viewer-space
      "positions": "<b64 Float32Array, xyz per vertex>",
      "indices":   "<b64 Uint32Array, 3 per triangle>",
      "normals":   "<b64 Float32Array, xyz per vertex>",     # optional
      "vertex_colors": "<b64 Uint8Array, RGBA per vertex>",  # optional
      "counts": {"vertices": V, "triangles": T},
      "bbox": {"min": [x,y,z], "max": [x,y,z], "size": [x,y,z]},  # MESH space
      "downgraded": false,
      "decimated_from": N,             # only when a decimation backend ran
      "kept_runs": [[f, n, f2, n2]],   # only when simplified run by run: the
                                       # file's triangles f..f+n are now f2..f2+n2
      "bodies": [{"body_id": 0, "name": "lid", "start": f, "count": n}],
                                       # optional: a file of several objects,
                                       # each one's run of the triangles here
      "source": {"filename": "<basename only>", "format": "stl"},
      "plate": {...},                  # optional — see THE PLATE below
      "cad": {...},                    # optional — see THE CAD BLOCK below
      "slicer": {...},                 # optional — see THE SLICER BLOCK below
      "pose": {"rotation_deg": 90, "about": "z", "source": "slice", "note": "…"}
                                       # optional — see THE SLICER BLOCK below
    }

THE SLICER BLOCK
----------------
Optional, and produced by :mod:`kiln.slicer_geometry` rather than here —
present when a sliced G-code of THIS mesh exists on the machine building the
payload.  It carries what the printer prints that the model never
contained: skirt, brim, prime tower, supports, raft, each as the real
extrusion segments from the slice, classified, in the SAME viewer-space
frame as ``positions`` and moved by the same plate-centering offset
(:func:`kiln.stage_plate.stand_on_plate` shifts both).  A stage draws them
only behind a toggle that is off by default, so the model-only view is
unchanged; a stage that predates the block ignores an unknown key.  The
block is ``kiln.slicer_features.v1`` — shape, frames and budget are
documented on that module.  When the slice shows the slicer TURNED the
part (a quarter turn under auto-arrange), the payload's part is turned the
same way about its own center before the block is laid around it
(:func:`kiln.slicer_geometry.apply_pose_to_payload`), so ``positions``,
``normals`` and ``bbox`` already describe the part as it will print, and
``pose`` records the turn; an unturned part carries no ``pose`` key.

THE CAD BLOCK
-------------
Optional, and attached by :func:`attach_cad_facts` rather than built here —
present when the mesh is a DISPLAY TESSELLATION of a real B-rep source (a
STEP file) and the analytic truth rides alongside.  The block is a
``kiln.step_facts.v1`` dict: solid/face census by surface type, exact radii,
tight analytic bbox, and the ISO header's stamp.  A stage that sees it labels
the model as CAD and shows the facts readout; a stage that doesn't renders
the mesh as before.  When the source was a STEP but the facts could not be
measured, the block still rides with ``available: false`` and a reason — the
stage says "CAD facts unavailable" instead of silently passing triangles off
as CAD.

This module owns the CARRIER, not the census.  The measuring engine lives in
kiln-pro, so an install without it never attaches a ``cad`` block and every
stage renders the mesh alone.  The block's shape is defined here.

THE PLATE
---------
Optional, and produced by :mod:`kiln.stage_plate` rather than here — the bed
is a fact about the install, not about the mesh, and this module reads no
disk.  A door that knows the bed stamps it on; a door that does not (the
hosted server, where one process serves every customer) omits it, and the
stage falls back to its own reference plate::

    "plate": {"x_mm": 256.0, "y_mm": 256.0, "z_mm": 256.0,
              "printer_id": "bambu_a1", "label": "Bambu Lab A1",
              "source": "printer"}      # or "default" — see below

``source`` is what a consumer keys off, never the numbers alone.
``"printer"`` means these really are a known machine's dimensions, so the
stage may etch the name on the plate and outline the build envelope around an
oversize part.  ``"default"`` means a reference plate standing in for a bed
nobody named: draw it, claim nothing about it.  Dimensions are the machine's
RATED build volume (the physical plate the part sits on), not the smaller
usable envelope a calibrated install may know.

AXIS CONVENTION
---------------
Mesh files are z-up; three.js is y-up.  The **rotation is baked here** —
``positions`` / ``normals`` arrive in viewer space via the pure rotation
``(x, y, z)_viewer = (x, z, -y)_mesh`` (Rx(-90°), det +1), so the viewer
applies zero geometry transforms.  ``bbox`` deliberately stays in MESH
space (z = height, mm): it is the display truth for dimensions
("42 × 42 × 18 mm") and matches ``trimesh.bounds`` exactly.

Shading: ``normals`` are OMITTED by default — the viewer flat-shades via
derivative normals, matching the faceted look of Kiln's OpenSCAD previews.
Pass ``include_normals=True`` for organic meshes that want smooth shading.

SIZE CAPPING — HONEST, NEVER A SECRET MUTILATION
------------------------------------------------
Defaults: ``max_triangles=80_000``, ``max_bytes=8_000_000``.

Over the cap, exactly one decimation attempt is made IF a backend is
importable (``fast_simplification``, via trimesh's
``simplify_quadric_decimation``) — probed at call time, never assumed.  No
backend, or still over budget after the one attempt, and the payload ships
with the mesh OMITTED and ``{"downgraded": true, "reason": ..., counts,
bbox}`` so the caller falls back to the still image.  A decimated payload
is labeled ``decimated_from`` — never passed off as the original.

VERTEX COLORS
-------------
``vertex_colors`` rides when the mesh explicitly claims colors — a single
mesh whose visual carries them (PLY/OBJ), or a multi-part Scene whose parts
do.  A multicolor 3MF is the Scene case, and trimesh does not carry its part
colors, so the Scene is flattened HERE, with per-part colors baked to
per-vertex RGBA (3MF part colors via :func:`kiln.threemf_parser.object_display_colors`,
and for a sliced print file in several filaments, the filament each part
prints from, :func:`kiln.multicolor_3mf.print_file_part_colors`).
A PAINTED 3MF — objects whose color varies per triangle, whether written
as core-spec per-triangle references (``compose_painted_3mf``) or as the
slicer ``paint_color`` / ``slic3rpe:mmu_segmentation`` attribute — has
no honest per-part color, so it is rebuilt as a per-face-colored
triangle soup from :func:`kiln.threemf_parser.parse_colored_3mf`
instead, guarded to the files whose soup provably matches the loaded
mesh: whole-mesh count+bbox agreement for a single object, per-object
name-matched ``ColoredMesh.segments`` for several.

A file of two or more colors keeps them sharp when it is simplified: every
triangle sent is one of the file's own in its own color, so none has corners
of two colors, and the edge between two colors stays closed and where the
file has it (:func:`_simplify_in_color`).  A file whose own triangles blend
colors has them carried by nearest-original-vertex transfer, or dropped when
scipy is missing, never guessed.

READING 3MF
-----------
A 3MF is read by :func:`_load_3mf_stdlib`, Kiln's own standard-library
reader, on every install.  trimesh's 3MF loader needs lxml and networkx,
which a plain install does not have; it is never used here, so the path
the tests exercise is the path a user runs.  The reader returns the same
Scene shape the loader would, so the color handling above is one code
path.

Stateless: path in, dict out.  No disk writes, no caches, no network.
"""

from __future__ import annotations

import base64
import math
from pathlib import Path
from typing import Any

#: Versioned discriminator — a viewer accepts only the kind it was built for.
VIEWER_PAYLOAD_KIND = "kiln.mesh.v1"

#: Where the payload rides inside a tool result:
#: ``result["structuredContent"][VIEWER_STRUCTURED_CONTENT_KEY]``.
VIEWER_STRUCTURED_CONTENT_KEY = "kiln_viewer"

#: Size-cap defaults.
MAX_VIEWER_TRIANGLES = 80_000
MAX_VIEWER_PAYLOAD_BYTES = 8_000_000


def _decimation_backend() -> str | None:
    """Name of the available decimation backend, or ``None``.

    Probed at call time — not every install ships one.  Tests monkeypatch
    this to ``None`` to pin the downgrade branch regardless of environment.
    """
    try:
        import fast_simplification  # noqa: F401

        return "fast_simplification"
    except ImportError:
        return None


def _b64(arr: Any) -> str:
    """Base64 of the array's little-endian bytes (the wire contract)."""
    return base64.b64encode(arr.tobytes()).decode("ascii")


def _b64_len(raw_bytes: int) -> int:
    return 4 * math.ceil(raw_bytes / 3)


def _estimate_payload_bytes(
    vertices: int, triangles: int, *, with_normals: bool, with_colors: bool
) -> int:
    """Encoded-size estimate: b64 of each buffer + ~2 KB JSON envelope."""
    total = _b64_len(vertices * 12) + _b64_len(triangles * 12)
    if with_normals:
        total += _b64_len(vertices * 12)
    if with_colors:
        total += _b64_len(vertices * 4)
    return total + 2048


def _bbox_dict(bounds: Any) -> dict[str, list[float]]:
    """Mesh-space bbox (mm, z = height) — matches ``trimesh.bounds``."""
    lo = [float(round(v, 4)) for v in bounds[0]]
    hi = [float(round(v, 4)) for v in bounds[1]]
    return {
        "min": lo,
        "max": hi,
        "size": [
            float(round(high - low, 4))
            for low, high in zip(lo, hi, strict=True)
        ],
    }


def _to_viewer_space(xyz: Any) -> Any:
    """Bake the z-up → y-up rotation: (x, y, z)_mesh → (x, z, -y)_viewer.

    A pure rotation (Rx(-90°), det +1), so positions and normals transform
    identically.
    """
    import numpy as np

    out = np.empty_like(xyz, dtype=np.float32)
    out[:, 0] = xyz[:, 0]
    out[:, 1] = xyz[:, 2]
    out[:, 2] = -xyz[:, 1]
    return out


#: The neutral part color for Scene parts that claim nothing — Kiln's
#: canonical model gray (#AAAAAA), only ever shipped when SOME part in the
#: scene carries a real color (the buffer is all-or-nothing per payload).
_NEUTRAL_RGBA = (170, 170, 170, 255)


def _part_rgba(part: Any, sidecar_rgb: tuple[int, int, int] | None) -> tuple[Any, bool]:
    """``(N, 4)`` uint8 RGBA for one Scene part, and whether it is explicit.

    Strongest claim first: colors the part's own visual carries (vertex or
    face kind), then the 3MF sidecar color for this part, then a material's
    stated color.  A part claiming nothing gets the neutral gray and
    ``explicit=False`` — never a guess dressed as a color.
    """
    import numpy as np

    n = len(part.vertices)
    # A glTF part's colors as shown, which its reader worked out from the
    # file's linear-light ones (kiln.mesh_frame).
    from kiln.mesh_frame import DISPLAY_COLORS

    shown = part.vertex_attributes.get(DISPLAY_COLORS)
    if shown is not None and np.shape(shown) == (n, 4):
        return np.asarray(shown, dtype=np.uint8), True
    kind = getattr(part.visual, "kind", None)
    if kind in ("vertex", "face"):
        rgba = np.asarray(part.visual.vertex_colors, dtype=np.uint8)
        if rgba.shape == (n, 4):
            return rgba, True
    if sidecar_rgb is not None:
        r, g, b = sidecar_rgb
        return np.tile(np.array([[r, g, b, 255]], np.uint8), (n, 1)), True
    # A material's main_color, unless it is trimesh's own default — that
    # gray means "nobody said", not "somebody chose gray".  An
    # image-textured material is skipped outright: its main_color is the
    # tint FACTOR (usually pure white), and painting the whole part with
    # it would claim a color the file never stated.
    from trimesh.visual.color import DEFAULT_COLOR

    material = getattr(part.visual, "material", None)
    main = getattr(material, "main_color", None)
    textured = any(
        getattr(material, attr, None) is not None
        for attr in ("image", "baseColorTexture")
    )
    if (
        not textured
        and main is not None
        and tuple(np.asarray(main)[:4]) != tuple(DEFAULT_COLOR)
    ):
        rgba_row = np.asarray(main, dtype=np.uint8).reshape(1, 4)
        return np.tile(rgba_row, (n, 1)), True
    return np.tile(np.array([_NEUTRAL_RGBA], np.uint8), (n, 1)), False


def _scene_to_single_mesh(scene: Any, path: Path) -> Any:
    """Concatenate a multi-part Scene into one Trimesh, colors included.

    ``trimesh.load(force="mesh")`` flattens a Scene without each part's
    color.  A multicolor 3MF is exactly the artifact where the color IS the
    payoff, so the flattening happens here instead, baking
    each part's color into per-vertex RGBA as it goes.  3MF part colors come
    from :func:`kiln.threemf_parser.object_display_colors`, keyed by the
    same names trimesh keys the Scene's geometry with.

    Vertices are deliberately NOT merged across parts (``process=False``):
    two color zones meet at shared coordinates, and merging would hand one
    zone's vertices to the other's color.

    Returns ``None`` for a Scene with no triangle geometry — the caller
    already owns that refusal.
    """
    import numpy as np
    import trimesh

    sidecar: dict[str, tuple[int, int, int]] = {}
    if path.suffix.lower() == ".3mf":
        from kiln.multicolor_3mf import print_file_part_colors
        from kiln.threemf_parser import object_display_colors

        # A print file a slicer re-wrote states its colors only as the
        # filament each part prints from.
        sidecar = object_display_colors(str(path)) or print_file_part_colors(str(path)).colors

    parts: list[Any] = []
    part_rgba: list[Any] = []
    any_explicit = False
    for node_name in scene.graph.nodes_geometry:
        transform, geom_name = scene.graph[node_name]
        geom = scene.geometry.get(geom_name)
        if not isinstance(geom, trimesh.Trimesh) or len(geom.faces) == 0:
            continue
        rgba, explicit = _part_rgba(geom, sidecar.get(geom_name))
        # The shape alone: a copy of the whole part would unpack its picture,
        # once for every place the scene puts it.
        part = trimesh.Trimesh(vertices=geom.vertices.copy(), faces=geom.faces.copy(), process=False)
        if transform is not None:
            part.apply_transform(transform)
        parts.append(part)
        part_rgba.append(rgba)
        any_explicit = any_explicit or explicit

    if not parts:
        return None
    offsets = np.cumsum([0] + [len(p.vertices) for p in parts])
    combined = trimesh.Trimesh(
        vertices=np.vstack([np.asarray(p.vertices, dtype=np.float64) for p in parts]),
        faces=np.vstack(
            [
                np.asarray(p.faces, dtype=np.int64) + off
                for p, off in zip(parts, offsets[:-1], strict=True)
            ]
        ),
        process=False,
    )
    if any_explicit:
        combined.visual = trimesh.visual.ColorVisuals(
            mesh=combined, vertex_colors=np.vstack(part_rgba)
        )
    return combined


#: A file of more objects than this is shown without naming them.
_MOST_BODIES = 256
#: An object's name is sent no longer than this.
_BODY_NAME_MAX = 120


def _scene_body_runs(scene: Any) -> list[tuple[int, int, str]] | None:
    """Each object of a multi-object file as ``(first, count, name)`` over the
    triangles :func:`_scene_to_single_mesh` makes of it, in that order; or
    ``None`` for a file of one object, or of more than the stage names."""
    import trimesh

    runs: list[tuple[int, int, str]] = []
    at = 0
    for node_name in scene.graph.nodes_geometry:
        _transform, geom_name = scene.graph[node_name]
        geom = scene.geometry.get(geom_name)
        if not isinstance(geom, trimesh.Trimesh) or len(geom.faces) == 0:
            continue
        count = int(len(geom.faces))
        name = " ".join(str(geom_name).split())[:_BODY_NAME_MAX] or f"Part {len(runs) + 1}"
        runs.append((at, count, name))
        at += count
    if not 2 <= len(runs) <= _MOST_BODIES:
        return None
    return runs


def _transfer_vertex_colors(
    src_vertices: Any, src_rgba: Any, dst_vertices: Any, *, src_faces: Any = None
) -> Any:
    """Carry vertex colors across a decimation.

    Decimation rebuilds the vertex set, so colors cannot ride through it.
    An indexed mesh transfers by nearest ORIGINAL VERTEX — zone colors are
    piecewise-constant, which makes that exact everywhere but the zone
    borders.  A painted SOUP cannot: every boundary vertex exists as 2–3
    coincident copies with DIFFERENT face colors, and "nearest" among
    exact ties is an arbitrary pick — boundary speckle.  So when
    *src_faces* is given (the painted-soup source, where color is
    per-face by construction), the transfer keys on nearest source FACE
    CENTROID instead: centroids are never coincident across a paint
    boundary, so the split stays spatially clean.  Returns ``None`` when
    scipy is unavailable — colors are then dropped, never guessed.
    """
    try:
        from scipy.spatial import cKDTree
    except ImportError:
        return None
    if src_faces is not None:
        centroids = src_vertices[src_faces].mean(axis=1)
        nearest_face = cKDTree(centroids).query(dst_vertices, k=1)[1]
        # Soup faces carry one color on all three vertices — read the first.
        return src_rgba[src_faces[nearest_face, 0]]
    return src_rgba[cKDTree(src_vertices).query(dst_vertices, k=1)[1]]


def _painted_3mf_mesh(
    path: Path, flattened: Any, *, scene: Any, baked_colors: bool
) -> Any:
    """Per-triangle colors of a painted 3MF, as a colored triangle soup.

    A painted file — an object whose color varies per triangle, whether
    written as core-spec per-triangle references (``compose_painted_3mf``)
    or as the slicer painting attribute every BambuStudio / OrcaSlicer /
    PrusaSlicer-painted model carries — defeats the per-part bake: no
    single color tells the truth about the object, so
    ``object_display_colors`` rightly refuses it and the stage would show
    gray.  The per-triangle truth is what
    ``threemf_parser.parse_colored_3mf`` already extracts; this rebuilds
    the mesh from that soup, each face's three vertices carrying its color
    (vertices are deliberately NOT shared across faces — sharing would
    blend colors across the paint boundary).

    Trusted narrowly, because a wrong color is worse than none:

    * ONE object (*scene* ``None`` or single-geometry): the soup follows
      the file's object order and the flattened mesh follows the scene
      graph's; with one object the two cannot disagree, so the whole-mesh
      guard suffices — triangle count must agree and the bounding boxes
      must differ by at most a uniform TRANSLATION
      (``parse_colored_3mf`` ignores build-item transforms, and a pure
      translation — e.g. the bed-centering transform
      ``compose_painted_3mf`` bakes into every off-plate paint — is
      provably recoverable by shifting the soup; a rotated or scaled
      item still fails the check and keeps the honest uncolored mesh).
    * SEVERAL objects: ordering is proven per part instead of assumed —
      each Scene geometry is matched to its ``ColoredMesh.segments`` entry
      BY NAME (the same name-else-id convention ``object_display_colors``
      keys by), refusing on duplicate names, on any count disagreement,
      on a node transform with a non-identity rotation block (the
      segment's soup sits in file coordinates), and on any segment whose
      soup bounds disagree with that geometry's.  A translation-only node
      transform is applied to the segment's soup instead of refused.  The
      soup is then assembled in scene-graph order, so every face's color
      lands on the part that owns it.

    A file whose archive carries no color construct at all — core-spec,
    sidecar, or painting attribute — is turned away by a byte scan before
    the full parse; and when the per-part bake already produced colors
    (*baked_colors*), only a painting attribute justifies second-guessing
    it with a soup.
    """
    import zipfile

    import numpy as np
    import trimesh

    from kiln.threemf_parser import (
        _scan_color_constructs,
        open_untrusted_zip,
        parse_colored_3mf,
    )

    try:
        with open_untrusted_zip(str(path)) as zf:
            has_palette, has_paint = _scan_color_constructs(zf)
    except (ValueError, OSError, KeyError, zipfile.BadZipFile):
        return None
    if not has_palette and not has_paint:
        return None
    if baked_colors and not has_paint:
        # The per-part bake already carried every color this file states.
        return None
    try:
        colored = parse_colored_3mf(str(path))
    except (ValueError, OSError, zipfile.BadZipFile):
        return None
    if not colored.colors_found or not colored.triangles:
        return None

    if scene is None or len(scene.geometry) == 1:
        if len(colored.triangles) != len(flattened.faces):
            return None
        tris = colored.triangles
        soup = np.array(
            [[t.v0, t.v1, t.v2] for t in tris], dtype=np.float64,
        ).reshape(-1, 3)
        delta_min = flattened.bounds[0] - soup.min(axis=0)
        delta_max = flattened.bounds[1] - soup.max(axis=0)
        if not np.allclose(delta_min, delta_max, atol=1e-4):
            return None  # rotated/scaled/instanced — alignment unprovable
        if not np.allclose(delta_min, 0.0, atol=1e-4):
            # The build item's translation (compose_painted_3mf bakes one
            # to put an off-plate mesh on the bed) — recover it by shift.
            soup = soup + delta_min
    else:
        by_key: dict[str, Any] = {}
        for seg in colored.segments:
            if seg.key in by_key:
                return None  # duplicate names — cannot prove which part is which
            by_key[seg.key] = seg
        if sum(seg.count for seg in colored.segments) != len(colored.triangles):
            return None
        tris = []
        soup_parts = []
        for node_name in scene.graph.nodes_geometry:
            transform, geom_name = scene.graph[node_name]
            geom = scene.geometry.get(geom_name)
            if not isinstance(geom, trimesh.Trimesh) or len(geom.faces) == 0:
                continue
            shift = None
            if transform is not None:
                if not np.allclose(
                    np.asarray(transform)[:3, :3], np.eye(3), atol=1e-9
                ):
                    return None  # rotated/scaled instance — alignment unprovable
                shift = np.asarray(transform, dtype=np.float64)[:3, 3]
            seg = by_key.get(geom_name)
            if seg is None or seg.count != len(geom.faces):
                return None
            seg_tris = colored.triangles[seg.start:seg.start + seg.count]
            seg_soup = np.array(
                [[t.v0, t.v1, t.v2] for t in seg_tris], dtype=np.float64,
            ).reshape(-1, 3)
            if not (
                np.allclose(seg_soup.min(axis=0), geom.bounds[0], atol=1e-4)
                and np.allclose(seg_soup.max(axis=0), geom.bounds[1], atol=1e-4)
            ):
                return None
            if shift is not None and not np.allclose(shift, 0.0, atol=1e-9):
                seg_soup = seg_soup + shift  # translation-only build item
            tris.extend(seg_tris)
            soup_parts.append(seg_soup)
        if not soup_parts or len(tris) != len(flattened.faces):
            return None
        soup = np.vstack(soup_parts)

    mesh = trimesh.Trimesh(
        vertices=soup,
        faces=np.arange(len(soup), dtype=np.int64).reshape(-1, 3),
        process=False,
    )
    rgb = np.asarray([t.color for t in tris], dtype=np.uint8)
    rgba = np.concatenate(
        [np.repeat(rgb, 3, axis=0), np.full((len(soup), 1), 255, np.uint8)],
        axis=1,
    )
    mesh.visual = trimesh.visual.ColorVisuals(mesh=mesh, vertex_colors=rgba)
    return mesh


def _3mf_transform(attr: str | None) -> Any:
    """A 3MF ``transform`` attribute as a 4x4 matrix — identity when absent.

    Twelve numbers, row-major over a 3x4 ``[R | t]`` written column by
    column: ``m00 m01 m02 m10 m11 m12 m20 m21 m22 tx ty tz``.  Same
    unpacking trimesh's loader does, so a file lands in the same place
    whichever reader opened it.
    """
    import numpy as np

    matrix = np.eye(4)
    if attr:
        values = np.array(attr.split(), dtype=np.float64)
        if values.shape == (12,):
            matrix[:3, :4] = values.reshape((4, 3)).T
    return matrix


def _load_3mf_stdlib(path: Path, *, process: bool = True, validate: bool = False) -> Any:
    """A 3MF read into a trimesh ``Scene`` with the standard library alone.

    trimesh's own 3MF loader needs ``lxml`` and ``networkx``, which a plain
    ``pip install kiln3d`` does not bring in.  This reader needs neither, so
    a colored 3MF Kiln makes opens on the stage on a plain install.

    Kiln already parses 3MF XML with ``xml.etree`` for colors
    (:mod:`kiln.threemf_parser`); this is the geometry half, built to the
    same shape trimesh's loader returns so everything downstream — the
    per-part color bake, the painted-soup rebuild, sidecar name matching —
    stays one code path:

    * one geometry per ``<object>`` carrying a ``<mesh>``, keyed by the
      object's ``name`` else its id, made unique the way trimesh does;
    * one scene node per build path — a ``<build><item>`` transform
      composed with each ``<components><component>`` transform beneath
      it — so an assembly lands where the file places it and an object
      instanced twice appears twice;
    * geometry constructed with trimesh's defaults, as the loader's is.

    Components and build items that reference another model part of the
    archive (``p:path``, where every BambuStudio / OrcaSlicer project keeps
    its meshes) are followed into it; a part that is missing or will not
    parse costs the objects that point into it.  Parts are streamed into
    compact arrays, never into an element per vertex or triangle.  This is
    THE 3MF path, on every install — not a fallback for the ones missing
    trimesh's extras — so the path the tests exercise is the path a user
    runs.

    *process* and *validate* reach each geometry's constructor, as they do
    through trimesh's loader.  The scene's ``metadata["units"]`` is the
    model's ``unit`` attribute as written (the specification's default,
    ``millimeter``, when absent); the numbers are left in that unit.

    The build is expanded under the limits Kiln's 3MF readers share
    (:class:`kiln.threemf_parser._PlacementBudget`): a component that
    contains itself, components nested too deep, too many placements, or
    more mesh than one read holds once every copy is counted is refused
    before the copy that would pass it is made.

    Raises ``ValueError`` for an archive with no model XML or unparsable
    XML — the same refusals the loader makes — and for a build past those
    limits.
    """
    import xml.etree.ElementTree as ET
    import zipfile

    import numpy as np
    import trimesh
    from trimesh.util import unique_name

    from kiln.threemf_parser import (
        _CORE_NS,
        _KEEP,
        _PATH_ATTR,
        _EntityDeclarationRefused,
        _find_model_xml,
        _PlacementBudget,
        _RetainedBudget,
        _stream_part,
        open_untrusted_zip,
    )
    from kiln.untrusted_zip import UntrustedArchiveError

    ns = f"{{{_CORE_NS}}}"
    budget = _RetainedBudget()
    # Bounds the build's expansion before any of it is made: every object a
    # build item or component reaches, how deep they nest, and the mesh each
    # copy adds, the same limits Kiln's other 3MF readers walk under.
    placing = _PlacementBudget(count_entries=True)

    def _mesh(info: Any) -> Any:
        """A Trimesh of one object's kept mesh, or None without a valid face."""
        if info is None or not info.has_mesh:
            return None
        tri = info.tri_idx
        faces = tri[((tri >= 0) & (tri < info.n_vertices)).all(axis=1)] if len(tri) else tri
        if not len(faces):
            return None
        return trimesh.Trimesh(
            vertices=np.array(info.vertices, dtype=np.float64),
            faces=np.asarray(faces, dtype=np.int64),
            process=process,
            validate=validate,
        )

    try:
        with open_untrusted_zip(str(path)) as zf:
            root_name = _find_model_xml(zf)
            names = {n.lower(): n for n in zf.namelist()}
            with zf.open(root_name) as fh:
                # Same hardening the color parser applies to the slicer
                # sidecar: the stdlib parser refuses external entities, and
                # entity expansion needs a declaration no legitimate model
                # file carries.
                root, root_meshes = _stream_part(fh, budget, _KEEP, refuse_entities=True)

            def _part_of(el: Any, current: str) -> str:
                ref = el.get(_PATH_ATTR)
                if not ref:
                    return current
                stripped = ref.lstrip("/")
                return names.get(stripped.lower(), stripped)

            # The root part: names, geometry and components exactly as a
            # whole-tree read gave them.
            geometry: dict[str, Any] = {}
            id_name: dict[str, str] = {}
            consumed: set[str] = set()
            counts: dict[str, int] = {}
            #: (part, object id) -> geometry key, None when it has no face.
            geom_of: dict[tuple[str, str], str | None] = {}
            #: (part, object id) -> [(child id, matrix, child part)].
            components: dict[tuple[str, str], list[tuple[str, Any, str]]] = {}
            #: (part, object id) -> the object element.
            objects: dict[tuple[str, str], Any] = {}
            #: Other parts, loaded when a ``p:path`` first reaches them: object
            #: id -> (element, mesh), or None for a part that cannot be read.
            parts: dict[str, dict[str, tuple[Any, Any]] | None] = {}
            resources = root.find(f"{ns}resources")
            for obj in [] if resources is None else resources.findall(f"{ns}object"):
                oid = obj.get("id")
                if oid is None:
                    continue
                name = unique_name(obj.get("name") or oid, consumed, counts)
                consumed.add(name)
                id_name[oid] = name
                objects[(root_name, oid)] = obj
                mesh = _mesh(root_meshes.get(obj))
                if mesh is not None:
                    geometry[name] = mesh
                geom_of[(root_name, oid)] = name if mesh is not None else None
                comps_el = obj.find(f"{ns}components")
                if comps_el is not None:
                    components[(root_name, oid)] = [
                        (comp.get("objectid"), _3mf_transform(comp.get("transform")), _part_of(comp, root_name))
                        for comp in comps_el.findall(f"{ns}component")
                        if comp.get("objectid")
                    ]

            def _load(part: str) -> dict[str, tuple[Any, Any]] | None:
                """Another model part, reached through ``p:path``.  A part that
                is missing, malformed or declares entities costs the objects
                that point into it, not the file."""
                if part not in parts:
                    parts[part] = None
                    try:
                        with zf.open(part) as fh:
                            part_root, metas = _stream_part(fh, budget, _KEEP, refuse_entities=True)
                    except (KeyError, ET.ParseError, _EntityDeclarationRefused):
                        return None
                    found: dict[str, tuple[Any, Any]] = {}
                    res = part_root.find(f"{ns}resources")
                    for obj in [] if res is None else res.findall(f"{ns}object"):
                        oid = obj.get("id")
                        if oid is None:
                            continue
                        found[oid] = (obj, metas.get(obj))
                        objects[(part, oid)] = obj
                        comps_el = obj.find(f"{ns}components")
                        if comps_el is not None:
                            components[(part, oid)] = [
                                (comp.get("objectid"), _3mf_transform(comp.get("transform")), _part_of(comp, part))
                                for comp in comps_el.findall(f"{ns}component")
                                if comp.get("objectid")
                            ]
                    parts[part] = found
                return parts[part]

            def _geometry_key(part: str, oid: str, holder: str | None) -> str | None:
                if (part, oid) in geom_of:
                    return geom_of[(part, oid)]
                if part == root_name:
                    return None
                entry = (_load(part) or {}).get(oid)
                mesh = _mesh(entry[1]) if entry is not None else None
                key = None
                if mesh is not None:
                    # Named the way Kiln's color readers key an object reached
                    # through p:path — after the object holding the component,
                    # else its own name, else its id — so a painted part's
                    # colors find their geometry.
                    key = unique_name(holder or entry[0].get("name") or oid, consumed, counts)
                    consumed.add(key)
                    geometry[key] = mesh
                    scene.geometry[key] = mesh
                geom_of[(part, oid)] = key
                return key

            scene = trimesh.Scene()
            scene.metadata["units"] = (root.get("unit") or "millimeter").strip()
            for name, mesh in geometry.items():
                scene.geometry[name] = mesh
            base = scene.graph.base_frame
            used: set[str] = set()
            used_counts: dict[str, int] = {}

            def _place(
                part: str,
                oid: str,
                matrix: Any,
                partnumber: str | None,
                seen: frozenset[tuple[str, str]],
                holder: str | None,
            ) -> None:
                # The visit was charged by the caller, before any of this.
                if (part, oid) in seen:
                    placing.refuse_cycle()
                if (part, oid) not in objects and part != root_name:
                    _load(part)
                if (part, oid) not in objects:
                    return  # names an object the file does not define
                name = _geometry_key(part, oid, holder)
                if name is not None:
                    placed = scene.geometry[name]
                    placing.place(len(placed.vertices) + len(placed.faces))
                    node = unique_name(partnumber or name, used, used_counts)
                    used.add(node)
                    scene.graph.update(
                        frame_from=base, frame_to=node, matrix=matrix, geometry=name
                    )
                obj = objects.get((part, oid))
                for child, child_matrix, child_part in components.get((part, oid), ()):
                    placing.visit(len(seen) + 1)
                    _place(
                        child_part,
                        child,
                        matrix @ child_matrix,
                        None,
                        seen | {(part, oid)},
                        (obj.get("name") or None) if obj is not None and child_part != part else None,
                    )

            build = root.find(f"{ns}build")
            if build is None:
                # No build section: nothing is placed by the spec, so place every
                # mesh object at identity — the convention Kiln's color parser
                # already uses for the same file, so colors and geometry agree.
                for oid in id_name:
                    if geom_of.get((root_name, oid)) is not None:
                        placing.visit(0)
                        _place(root_name, oid, np.eye(4), None, frozenset(), None)
            else:
                for item in build.findall(f"{ns}item"):
                    placing.visit(0)
                    oid = item.get("objectid")
                    if oid:
                        _place(
                            _part_of(item, root_name),
                            oid,
                            _3mf_transform(item.get("transform")),
                            item.get("partnumber"),
                            frozenset(),
                            None,
                        )
    except _EntityDeclarationRefused as exc:
        raise ValueError(f"refusing 3MF model XML with entity declarations: {path.name}") from exc
    except ET.ParseError as exc:
        raise ValueError(f"unparsable 3MF model XML in {path.name}: {exc}") from exc
    except UntrustedArchiveError as exc:
        # Its own words: an honest model too large to hold whole is not
        # "unreadable".
        raise ValueError(f"{path.name}: {exc}") from exc
    except (zipfile.BadZipFile, KeyError, OSError) as exc:
        raise ValueError(f"not a readable 3MF archive: {path.name}") from exc
    return scene


def mesh_to_viewer_payload(
    mesh_path: str | Path,
    *,
    max_triangles: int = MAX_VIEWER_TRIANGLES,
    max_bytes: int = MAX_VIEWER_PAYLOAD_BYTES,
    include_normals: bool = False,
    keep_runs: list[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Convert a mesh file (STL / 3MF / OBJ path) into the viewer payload.

    Returns the ``kiln.mesh.v1`` dict documented in the module docstring —
    either the full geometry payload or the honest ``downgraded`` shape when
    the mesh cannot fit the caps.

    *keep_runs* names runs of the file's triangles (``(first, count)``, in
    the file's order, covering every triangle once) that must stay apart: a
    mesh too large to send whole is then simplified one run at a time, and
    the payload's ``kept_runs`` says where each run's triangles are now, so
    a record that names parts by their triangles still finds them.  Runs
    that do not cover the mesh exactly are ignored.

    Raises (callers wrap this into their own fail-closed envelope; the
    helper stays honest instead of guessing):
      * ``FileNotFoundError`` — path doesn't exist.
      * ``ValueError`` — no triangle geometry in the file.
      * ``ImportError`` — trimesh missing.  It is a core dependency, so this
        means a damaged or vendored install, not a normal one; the message
        says how to fix it rather than leaving the caller to report "could
        not read that mesh" about a mesh that is perfectly fine.  A 3MF
        never raises for trimesh's OWN optional reader dependencies (lxml,
        networkx): :func:`_load_3mf_stdlib` reads it on every install.
    """
    import numpy as np

    try:
        import trimesh

        from kiln.mesh_frame import load_mesh
    except ImportError:
        raise ImportError(
            "Kiln's 3D stage needs trimesh to read the mesh, and it is "
            "missing from this install.  Reinstall Kiln, or: pip install trimesh"
        ) from None

    path = Path(mesh_path)
    if not path.exists():
        raise FileNotFoundError(f"mesh not found: {path}")

    if path.suffix.lower() == ".3mf":
        # Kiln's own reader, on every install — never trimesh's loader,
        # which wants lxml + networkx that a plain install does not have.
        # One path everywhere, so what the tests read is what a user reads.
        loaded = _load_3mf_stdlib(path)
    else:
        loaded = load_mesh(str(path))
    if isinstance(loaded, trimesh.Scene):
        # The Scene path bakes per-part colors (a multicolor 3MF's whole
        # point) into vertex colors while flattening — force="mesh" loses
        # them.
        mesh = _scene_to_single_mesh(loaded, path)
    else:
        mesh = loaded
    if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
        raise ValueError(f"no triangle geometry in {path.name}")

    orig_tris = int(len(mesh.faces))
    orig_verts = int(len(mesh.vertices))
    bbox = _bbox_dict(mesh.bounds)
    # A file of several objects names them, so the stage can tell them apart.
    body_runs = _scene_body_runs(loaded) if isinstance(loaded, trimesh.Scene) else None
    source = {
        "filename": path.name,  # basename only — never leak the full path
        "format": path.suffix.lstrip(".").lower(),
    }

    # A 3MF may be PAINTED — objects whose color varies per triangle,
    # which the per-part bake rightly refuses (and which the bake cannot
    # even see when the painting rides the slicer paint attribute).  The
    # per-triangle soup carries that truth when it provably matches the
    # loaded mesh — whole-mesh agreement for a single object, per-object
    # name-matched segments for several.
    painted_soup = False
    if path.suffix.lower() == ".3mf":
        painted = _painted_3mf_mesh(
            path,
            mesh,
            scene=loaded if isinstance(loaded, trimesh.Scene) else None,
            baked_colors=getattr(mesh.visual, "kind", None) == "vertex",
        )
        if painted is not None:
            mesh = painted
            painted_soup = True
            orig_tris = int(len(mesh.faces))
            orig_verts = int(len(mesh.vertices))
    if body_runs and not _runs_cover([(first, count) for first, count, _name in body_runs], orig_tris):
        body_runs = None

    # Vertex colors ride along only when the visual explicitly carries them
    # (trimesh reports kind == "vertex") — read straight from a single mesh's
    # file, baked from a Scene's per-part colors above, or rebuilt from a
    # painted file's per-triangle soup.
    has_colors = getattr(mesh.visual, "kind", None) == "vertex"

    # ---- Cap check: triangles AND encoded bytes, one decimation try ----
    estimate = _estimate_payload_bytes(
        orig_verts, orig_tris, with_normals=include_normals, with_colors=has_colors
    )
    decimated_from: int | None = None
    kept_runs: list[list[int]] | None = None
    if orig_tris > max_triangles or estimate > max_bytes:
        backend = _decimation_backend()
        if backend is None:
            return {
                "kind": VIEWER_PAYLOAD_KIND,
                "units": "mm",
                "downgraded": True,
                "reason": (
                    f"{orig_tris:,} triangles / ~{estimate / 1e6:.1f} MB exceeds the "
                    f"inline viewer budget ({max_triangles:,} triangles / "
                    f"{max_bytes / 1e6:.0f} MB) and no decimation backend is installed"
                ),
                "counts": {"vertices": orig_verts, "triangles": orig_tris},
                "bbox": bbox,
                "source": source,
            }
        # Solve the triangle budget from BOTH caps using the mesh's own
        # vertex/triangle ratio, then decimate exactly once.
        ratio = orig_verts / orig_tris  # ~0.5 for closed manifolds
        per_tri_raw = 12.0 + ratio * (
            12.0
            + (12.0 if include_normals else 0.0)
            + (4.0 if has_colors else 0.0)
        )
        bytes_budget_tris = int(((max_bytes - 2048) * 3 / 4) / per_tri_raw)
        target = max(512, min(max_triangles, bytes_budget_tris))
        pre_vertices = pre_rgba = pre_faces = None
        if has_colors:
            pre_vertices = np.asarray(mesh.vertices, dtype=np.float32)
            pre_rgba = np.asarray(mesh.visual.vertex_colors, dtype=np.uint8)
            if painted_soup:
                # Soup colors are per-face; they transfer by face centroid.
                pre_faces = np.asarray(mesh.faces, dtype=np.int64)
        by_run = None
        by_body = None
        callers_runs = bool(keep_runs) and _runs_cover(keep_runs, orig_tris)
        bodies = [(first, count, "") for first, count in sorted(keep_runs)] if callers_runs else body_runs
        if callers_runs and not has_colors:
            by_run = _simplify_by_runs(mesh, sorted(keep_runs), target)
        else:
            if has_colors:
                by_body = _simplify_in_color(mesh, bodies, target, pre_rgba)
            if by_body is None and bodies:
                by_body = _simplify_bodies(
                    mesh, bodies, target, rgba=pre_rgba, painted_soup=painted_soup
                )
                if by_body is None and has_colors:
                    # Too many small objects to simplify one at a time.
                    by_body = _simplify_in_color(mesh, None, target, pre_rgba)
        body_runs = None
        if by_run is not None:
            mesh, kept_runs = by_run
        elif by_body is not None:
            mesh, now, has_colors = by_body
            if not callers_runs:
                body_runs = [run for run in now or () if run[1]]
            elif now:
                kept_runs = [
                    [int(first), int(count), at, n]
                    for (first, count, _name), (at, n, _same) in zip(bodies, now, strict=True)
                ]
        else:
            mesh = _corners_shared(mesh).simplify_quadric_decimation(face_count=target)
        decimated_from = orig_tris
        if has_colors and by_body is None:
            # The backend rebuilds the vertex set without attributes, so the
            # colors are carried across by nearest-original-vertex transfer
            # (nearest face centroid for a painted soup) — or dropped when
            # scipy is absent, never guessed.
            rgba = _transfer_vertex_colors(
                pre_vertices,
                pre_rgba,
                np.asarray(mesh.vertices, dtype=np.float32),
                src_faces=pre_faces,
            )
            if rgba is None:
                has_colors = False
            else:
                mesh.visual = trimesh.visual.ColorVisuals(
                    mesh=mesh, vertex_colors=rgba
                )

    verts = np.asarray(mesh.vertices, dtype=np.float32)
    faces = np.asarray(mesh.faces, dtype=np.uint32)
    n_verts, n_tris = int(len(verts)), int(len(faces))

    final_estimate = _estimate_payload_bytes(
        n_verts, n_tris, with_normals=include_normals, with_colors=has_colors
    )
    if final_estimate > max_bytes:
        # Decimation undershot (pathological vertex/triangle ratio) — ship the
        # honest downgrade, never a blown budget.
        return {
            "kind": VIEWER_PAYLOAD_KIND,
            "units": "mm",
            "downgraded": True,
            "reason": (
                f"still ~{final_estimate / 1e6:.1f} MB after decimation to "
                f"{n_tris:,} triangles (budget {max_bytes / 1e6:.0f} MB)"
            ),
            "counts": {"vertices": orig_verts, "triangles": orig_tris},
            "bbox": bbox,
            "source": source,
        }

    payload: dict[str, Any] = {
        "kind": VIEWER_PAYLOAD_KIND,
        "units": "mm",
        "up": "y",
        "positions": _b64(_to_viewer_space(verts)),
        "indices": _b64(faces.astype("<u4", copy=False)),
        "counts": {"vertices": n_verts, "triangles": n_tris},
        "bbox": bbox,
        "downgraded": False,
        "source": source,
    }
    if include_normals:
        normals = np.asarray(mesh.vertex_normals, dtype=np.float32)
        payload["normals"] = _b64(_to_viewer_space(normals))
    if has_colors:
        rgba = np.asarray(mesh.visual.vertex_colors, dtype=np.uint8)
        if rgba.shape == (n_verts, 4):
            payload["vertex_colors"] = _b64(rgba)
    if decimated_from is not None:
        payload["decimated_from"] = decimated_from
        if kept_runs is not None:
            payload["kept_runs"] = kept_runs
    if body_runs:
        payload["bodies"] = [
            {"body_id": i, "name": name, "start": int(first), "count": int(count)}
            for i, (first, count, name) in enumerate(body_runs)
        ]
    return payload


#: A run is not simplified below this many triangles (a small part keeps its
#: shape while the large ones give up theirs).
_RUN_FLOOR_TRIANGLES = 200
#: Simplified run by run, the runs are asked for this share of the target
#: together, since a simplifier lands near the count it is asked for, not on
#: it; a result still over the target is not used.
_RUN_AIM = 0.97


def _runs_cover(runs: list[tuple[int, int]], triangles: int) -> bool:
    """*runs* name every triangle of the mesh exactly once."""
    at = 0
    try:
        for first, count in sorted(runs):
            if int(first) != at or int(count) < 1:
                return False
            at += int(count)
    except (TypeError, ValueError):
        return False
    return at == triangles


def _simplify_by_runs(mesh: Any, runs: list[tuple[int, int]], target: int) -> tuple[Any, list[list[int]]] | None:
    """*mesh* simplified one run of triangles at a time, each run given its
    share of *target*, and where each run now sits (``[first, count,
    new_first, new_count]``); ``None`` when that cannot be done within the
    target, so the caller simplifies the mesh whole."""
    import trimesh

    out = _simplify_runs_apart(mesh, runs, target)
    if out is None:
        return None
    parts, moved = out
    try:
        return trimesh.util.concatenate(parts), moved
    except Exception:  # noqa: BLE001 -- the whole-mesh path still stands
        return None


def _simplify_bodies(
    mesh: Any, bodies: list[tuple[int, int, str]], target: int, *, rgba: Any, painted_soup: bool
) -> tuple[Any, list[tuple[int, int, str]], bool] | None:
    """*mesh* simplified one object at a time, so each stays its own run of
    triangles and keeps its own colors.  Returns the mesh, the objects' runs
    over it, and whether the colors came through; ``None`` when it cannot be
    done within *target*, so the caller simplifies the mesh whole."""
    import numpy as np
    import trimesh

    out = _simplify_runs_apart(mesh, [(first, count) for first, count, _name in bodies], target)
    if out is None:
        return None
    parts, moved = out
    try:
        colors: list[Any] | None = [] if rgba is not None else None
        if colors is not None:
            vertices = np.asarray(mesh.vertices, dtype=np.float32)
            faces = np.asarray(mesh.faces, dtype=np.int64)
            for part, (first, count, _at, _n) in zip(parts, moved, strict=True):
                run = faces[first:first + count]
                to = np.asarray(part.vertices, dtype=np.float32)
                if painted_soup:
                    got = _transfer_vertex_colors(vertices, rgba, to, src_faces=run)
                else:
                    own = np.unique(run)
                    got = _transfer_vertex_colors(vertices[own], rgba[own], to)
                if got is None:
                    colors = None
                    break
                colors.append(got)
        combined = trimesh.Trimesh(
            vertices=np.vstack([np.asarray(p.vertices, dtype=np.float64) for p in parts]),
            faces=np.vstack(
                [
                    np.asarray(p.faces, dtype=np.int64) + off
                    for p, off in zip(parts, np.cumsum([0] + [len(p.vertices) for p in parts])[:-1], strict=True)
                ]
            ),
            process=False,
        )
        if colors is not None:
            combined.visual = trimesh.visual.ColorVisuals(mesh=combined, vertex_colors=np.vstack(colors))
        now = [(int(at), int(n), name) for (_f, _c, at, n), (_first, _count, name) in zip(moved, bodies, strict=True)]
        return combined, now, colors is not None
    except Exception:  # noqa: BLE001 -- the whole-mesh path still stands
        return None


def _simplify_runs_apart(mesh: Any, runs: list[tuple[int, int]], target: int) -> tuple[list[Any], list[list[int]]] | None:
    """Each run of *mesh* as its own mesh, simplified to its share of
    *target*, and where each run sits once they are put end to end."""
    import numpy as np
    import trimesh

    # Small runs keep every triangle (up to the floor); the rest of the
    # target is shared among the large ones by their size.
    kept_whole = sum(min(count, _RUN_FLOOR_TRIANGLES) for _first, count in runs)
    large = sum(count for _first, count in runs if count > _RUN_FLOOR_TRIANGLES)
    spare = target * _RUN_AIM - kept_whole
    if spare < 0:
        return None
    faces = np.asarray(mesh.faces)
    parts = []
    moved: list[list[int]] = []
    at = 0
    try:
        for first, count in runs:
            share = _RUN_FLOOR_TRIANGLES + int(spare * (count - _RUN_FLOOR_TRIANGLES) / large) if large else count
            part = trimesh.Trimesh(vertices=mesh.vertices, faces=faces[first:first + count], process=False)
            part.remove_unreferenced_vertices()
            if count > share:
                smaller = _corners_shared(part).simplify_quadric_decimation(face_count=share)
                if len(smaller.faces) > 0:
                    part = smaller
            parts.append(part)
            moved.append([int(first), int(count), at, int(len(part.faces))])
            at += int(len(part.faces))
        if at > target or any(len(part.faces) == 0 for part in parts):
            return None
        return parts, moved
    except Exception:  # noqa: BLE001 -- the whole-mesh path still stands
        return None


def _corners_shared(mesh: Any) -> Any:
    """*mesh* with triangles that meet at a point sharing it, as a simplifier
    needs: handed loose triangles, it can only leave some of them out."""
    import trimesh

    return trimesh.Trimesh(vertices=mesh.vertices, faces=mesh.faces, process=True)


def _sides(corners: Any, points: int) -> tuple[Any, Any]:
    """Every side of every triangle: a number naming its two corners, the same
    from either end, and the triangle it belongs to."""
    import numpy as np

    ends = np.sort(corners[:, [0, 1, 1, 2, 2, 0]].reshape(-1, 2), axis=1)
    return ends[:, 0] * points + ends[:, 1], np.repeat(np.arange(len(corners)), 3)


def _simplify_in_color(
    mesh: Any, bodies: list[tuple[int, int, str]] | None, target: int, rgba: Any
) -> tuple[Any, list[tuple[int, int, str]] | None, bool] | None:
    """*mesh* simplified with every edge where two colors meet kept closed and
    in place.

    Every triangle of the result is one of the file's own, in the file's
    order and in its own color.  The objects of *bodies* stay their own runs,
    and two of them that are open sheets sharing a border are kept closed
    along it too.  Returns the mesh, the objects' runs over it, and ``True``
    for its colors.  ``None`` for a file of one color, for one whose own
    triangles blend colors, and for *bodies* of one color each that share no
    border: those are simplified one at a time.
    """
    import numpy as np
    import trimesh

    try:
        import fast_simplification

        faces = np.asarray(mesh.faces, dtype=np.int64)
        color = np.ascontiguousarray(rgba).view("<u4").reshape(-1)[faces]
        if (color != color[:, :1]).any() or (color == color[0, 0]).all():
            return None
        runs = bodies or [(0, len(faces), "")]
        body = np.repeat(np.arange(len(runs)), [count for _first, count, _name in runs])
        shades, shade = np.unique(body * (1 << 32) + color[:, 0].astype(np.int64), return_inverse=True)

        # Corners at one spot are one corner: within an object, and between
        # objects that are open sheets sharing a border.
        points = np.asarray(mesh.vertices, dtype=np.float64)
        spot = np.asarray(trimesh.grouping.unique_rows(points, digits=4)[1]).reshape(-1)[faces]
        if len(runs) > 1:
            side, of = _sides(spot, len(points))
            owned, times = np.unique(side * len(runs) + body[of], return_counts=True)
            rim, whose = np.divmod(owned[times % 2 == 1], len(runs))
            both = np.flatnonzero(rim[1:] == rim[:-1])
            sheets = whose[np.r_[both, both + 1]]
            if not len(sheets) and len(shades) == len(runs):
                return None  # one color each, and no border shared
            spot = spot * (len(runs) + 1) + np.where(np.isin(body, sheets), 0, body + 1)[:, None]
        _, at, spot = np.unique(spot, return_index=True, return_inverse=True)
        points, spot = points[faces.reshape(-1)[at]], spot.reshape(-1, 3)
        whole = (spot != np.roll(spot, 1, axis=1)).all(axis=1)
        spot, body, shade = spot[whole], body[whole], shade.reshape(-1)[whole]

        side, of = _sides(spot, len(points))
        order = np.argsort(side, kind="stable")
        side, of = side[order], of[order]
        meet = np.flatnonzero((side[1:] == side[:-1]) & (shade[of[1:]] != shade[of[:-1]]))
        for held in (meet, meet[:0]):
            # A triangle standing on an edge is what holds it there.
            a, b = np.divmod(side[held], len(points))
            p, q, r = points[spot[of[held]]].transpose(1, 0, 2)
            up = np.cross(q - p, r - p)
            size = np.linalg.norm(up, axis=1)
            a, b, up = a[size > 0], b[size > 0], up[size > 0] / size[size > 0, None]
            tips = (points[a] + points[b]) / 2 + up * np.linalg.norm(points[a] - points[b], axis=1)[:, None]
            stands = np.stack([len(points) + np.arange(len(a)), a, b], axis=1)
            given = np.vstack([stands, spot])
            left, triangles, joined = fast_simplification.simplify(
                np.vstack([points, tips]), given, target_count=min(target, len(given)), return_collapses=True
            )
            joined = np.asarray(joined).reshape(-1, 2)
            # Which corner each one was joined into, so which triangles stay.
            into = np.arange(len(points) + len(tips))
            into[joined[:, 1]] = joined[:, 0]
            for _ in range(int(len(into)).bit_length()):
                into = into[into]
            given = into[given]
            stays = (given != np.roll(given, 1, axis=1)).all(axis=1)
            used = np.unique(given[stays])
            if len(used) != len(left) or int(stays.sum()) != len(triangles):
                return None  # not the simplifier this reads
            stays[:len(stands)] = False
            kept = np.flatnonzero(stays) - len(stands)
            if len(kept) <= target:
                break
        if not len(kept):
            return None

        # A corner on a color edge is sent once for each color it belongs to.
        corner = np.searchsorted(used, given[stays]) * len(shades) + shade[kept][:, None]
        each, corner = np.unique(corner, return_inverse=True)
        at, shade = np.divmod(each, len(shades))
        colors = (shades[shade] & 0xFFFFFFFF).astype("<u4").view(np.uint8).reshape(-1, 4)
        out = trimesh.Trimesh(vertices=left[at], faces=corner.reshape(-1, 3), process=False)
        out.visual = trimesh.visual.ColorVisuals(mesh=out, vertex_colors=colors)
        counts = np.bincount(body[kept], minlength=len(runs))
        starts = np.cumsum(counts) - counts
        now = [(int(f), int(n), name) for f, n, (_f, _c, name) in zip(starts, counts, runs, strict=True)]
        return out, now if bodies else None, True
    except Exception:  # noqa: BLE001 -- the other ways to simplify still stand
        return None


def attach_cad_facts(
    payload: dict[str, Any], facts: dict[str, Any] | None
) -> dict[str, Any]:
    """Stamp a ``kiln.step_facts.v1`` dict onto a viewer payload, in place.

    The one place the ``cad`` block is attached, so every door labels a STEP
    tessellation the same way.  Also corrects ``source.format`` to ``"step"``
    — the geometry arrays came from a display tessellation file, but the
    thing on the stage is the STEP, and the format tag is what a viewer
    prints next to the filename.

    ``facts`` of ``None`` or a non-dict attaches nothing (the caller had no
    STEP source); an ``available: false`` facts dict IS attached — honest
    unavailability is part of the contract, silence is not.
    """
    if not isinstance(payload, dict) or not isinstance(facts, dict):
        return payload
    payload["cad"] = facts
    source = payload.get("source")
    if isinstance(source, dict):
        source["format"] = "step"
    return payload
