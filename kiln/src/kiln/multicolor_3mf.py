"""Multi-color / multi-material 3MF composer."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import struct
import tempfile
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln.preview_render import downscale_png, effective_supersample
from kiln.untrusted_zip import UntrustedZipFile

logger = logging.getLogger(__name__)

MULTI_EXTRUDER_SLICER_NOTE = (
    "This only matters if you hand-load the 3MF into Bambu Studio: it "
    "imports third-party files as geometry and color only (its stated "
    "policy), and its default prime-tower spot can sit off the plate — "
    "not a defect in this file. Drag the prime tower onto the plate "
    "there and it slices clean with all colors intact."
)

JOINED_PARTS_PRUSA_NOTE = (
    "Opened by hand in PrusaSlicer, the touching parts arrive as separate "
    "objects; merge them into one object there before slicing. Kiln's own "
    "slice keeps them one object."
)

# ---------------------------------------------------------------------------
# Thumbnail generation
# ---------------------------------------------------------------------------

_THUMBNAIL_SIZE = 512

_COLORED_THUMBNAIL_MAX_TRIANGLES = 200_000


def _part_rgb_hex(color: str | None) -> str | None:
    """Normalize a part's color hint to ``#RRGGBB``, or ``None``."""
    if not color:
        return None
    value = color.strip().lstrip("#")
    if len(value) == 4:
        value = value[:3]
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) == 8:
        value = value[:6]
    if len(value) != 6:
        return None
    try:
        int(value, 16)
    except ValueError:
        return None
    return "#" + value.upper()


def _part_rgb(color: str | None) -> tuple[int, int, int] | None:
    """The part's color hint as an RGB tuple, or ``None``."""
    hex_color = _part_rgb_hex(color)
    if hex_color is None:
        return None
    return (
        int(hex_color[1:3], 16),
        int(hex_color[3:5], 16),
        int(hex_color[5:7], 16),
    )


def _generate_thumbnail(
    parsed: list[_ParsedPart],
    width: int = _THUMBNAIL_SIZE,
    height: int = _THUMBNAIL_SIZE,
) -> bytes | None:
    """Render the ``Metadata/plate_1.png`` thumbnail for the composed 3MF."""
    if not parsed:
        return None
    total_triangles = sum(len(t) for _, _, t in parsed)
    if total_triangles <= _COLORED_THUMBNAIL_MAX_TRIANGLES:
        try:
            data = _render_colored_thumbnail(parsed, width=width, height=height)
            if data:
                return data
        except Exception:  # noqa: BLE001 — enrichment, never a compose failure
            logger.debug(
                "colored thumbnail failed — falling back to OpenSCAD",
                exc_info=True,
            )
    return _generate_thumbnail_openscad(
        [p.stl_path for p, _, _ in parsed],
        [(p.x, p.y, p.z) for p, _, _ in parsed],
        width=width,
        height=height,
    )


def _render_colored_thumbnail(
    parsed: list[_ParsedPart],
    width: int = _THUMBNAIL_SIZE,
    height: int = _THUMBNAIL_SIZE,
) -> bytes | None:
    """PNG bytes from the colored renderer, honoring per-part placement."""
    from kiln.colored_renderer import render_colored_mesh
    from kiln.threemf_parser import _DEFAULT_COLOR, ColoredTriangle

    triangles: list[ColoredTriangle] = []
    for part, vertices, faces in parsed:
        rgb = _part_rgb(part.color) or _DEFAULT_COLOR
        dx, dy, dz = part.x, part.y, part.z
        for a, b, c in faces:
            triangles.append(
                ColoredTriangle(
                    v0=(vertices[a][0] + dx, vertices[a][1] + dy, vertices[a][2] + dz),
                    v1=(vertices[b][0] + dx, vertices[b][1] + dy, vertices[b][2] + dz),
                    v2=(vertices[c][0] + dx, vertices[c][1] + dy, vertices[c][2] + dz),
                    color=rgb,
                )
            )
    if not triangles:
        return None
    result = render_colored_mesh(triangles, width=width, height=height)
    path = result.path
    try:
        with open(path, "rb") as fh:
            return fh.read()
    finally:
        with contextlib.suppress(OSError):
            os.remove(path)


def _generate_thumbnail_openscad(
    stl_paths: list[str],
    offsets: list[tuple[float, float, float]] | None = None,
    width: int = _THUMBNAIL_SIZE,
    height: int = _THUMBNAIL_SIZE,
) -> bytes | None:
    """Render a plate thumbnail PNG from STL files via OpenSCAD."""
    if not stl_paths:
        return None
    try:
        from kiln.generation.openscad import OpenSCADProvider
        from kiln.openscad_runner import run_openscad

        provider = OpenSCADProvider()
        binary = provider._binary
        if not binary:
            return None

        if offsets is None:
            offsets = [(0.0, 0.0, 0.0)] * len(stl_paths)
        imports = "\n".join(
            f'  translate([{ox:.4f}, {oy:.4f}, {oz:.4f}]) '
            f'import("{Path(p).resolve()}");'
            for p, (ox, oy, oz) in zip(stl_paths, offsets, strict=True)
            if os.path.isfile(p)
        )
        if not imports:
            return None

        scad_code = f"color([0.75, 0.75, 0.80]) {{\n{imports}\n}}\n"
        fd, scad_path = tempfile.mkstemp(suffix=".scad", prefix="kiln_thumb_")
        fd2, png_path = tempfile.mkstemp(suffix=".png", prefix="kiln_thumb_")
        os.close(fd2)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(scad_code)

            # Export in preview mode (no --render)
            ss = effective_supersample()
            cmd = [
                binary,
                "-o", png_path,
                f"--imgsize={width * ss},{height * ss}",
                "--autocenter",
                "--viewall",
                "--colorscheme", "DeepOcean",
                scad_path,
            ]
            run_openscad(cmd, timeout=30, output_path=png_path)
            if os.path.isfile(png_path) and os.path.getsize(png_path) > 0:
                if ss > 1:
                    downscale_png(png_path, width, height)
                return Path(png_path).read_bytes()
            return None
        finally:
            for p in (scad_path, png_path):
                with contextlib.suppress(OSError):
                    os.unlink(p)
    except Exception:
        logger.debug("Thumbnail generation skipped (OpenSCAD unavailable or render failed)")
        return None


def _colors_for_parts(
    stl_paths: list[str],
    declared: list[str] | None,
) -> list[str | None]:
    """Map a file's DECLARED filament colors onto its parts, or refuse to."""
    usable = [c for c in (declared or []) if c]
    if not usable:
        return [None] * len(stl_paths)
    distinct = set(usable)
    if len(distinct) == 1:
        return [usable[0]] * len(stl_paths)
    if len(usable) == len(stl_paths):
        return list(usable)
    logger.info(
        "Thumbnail rendered neutral: %d declared filament colors cannot be "
        "mapped onto %d part(s) without guessing which prints in which.",
        len(usable), len(stl_paths),
    )
    return [None] * len(stl_paths)


def render_plate_thumbnail(
    stl_paths: list[str],
    colors: list[str] | None = None,
    width: int = _THUMBNAIL_SIZE,
    height: int = _THUMBNAIL_SIZE,
) -> bytes | None:
    """Render a plate thumbnail from bare mesh PATHS, in its declared colors."""
    part_colors = _colors_for_parts(stl_paths, colors)
    parsed: list[_ParsedPart] = []
    for index, path in enumerate(stl_paths):
        try:
            vertices, triangles = _parse_mesh_file(path)
        except Exception:  # noqa: BLE001 — one bad part must not blank the plate
            logger.warning("Could not parse %s for thumbnail", path, exc_info=True)
            continue
        kept = [t for t in triangles if len(set(t)) == 3]
        if not kept:
            logger.warning("No usable triangles in %s for thumbnail", path)
            continue
        parsed.append(
            (
                ColorPart(
                    stl_path=path,
                    extruder=index + 1,
                    name=Path(path).stem,
                    color=part_colors[index],
                ),
                vertices,
                kept,
            )
        )
    if not parsed:
        return None
    return _generate_thumbnail(parsed, width=width, height=height)


def render_plate_preview(
    stl_paths: list[str],
    colors: list[str] | None = None,
    width: int = _THUMBNAIL_SIZE,
    height: int = _THUMBNAIL_SIZE,
) -> bytes | None:
    """The canonical picture of a plate, for embedding in an emitted file."""
    color = ""
    if colors and len(set(colors)) == 1:
        color = colors[0]

    if len(stl_paths) == 1:
        tmp_dir = tempfile.mkdtemp(prefix="kiln_thumb_")
        try:
            from kiln.model_visualizer import visualize_model

            result = visualize_model(
                stl_paths[0],
                output_dir=tmp_dir,
                width=width,
                height=height,
                angles=["isometric"],
                color=color,
                allow_stage=False,
                share_link=False,
            )
            for view in result.get("views", []):
                path = view.get("path")
                if path and os.path.isfile(path):
                    return Path(path).read_bytes()
            logger.warning(
                "visualize_model returned no image for %s — falling back.",
                stl_paths[0],
            )
        except Exception:  # noqa: BLE001 — a preview never blocks the emit
            logger.warning(
                "visualize_model failed for %s — falling back.",
                stl_paths[0],
                exc_info=True,
            )
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return render_plate_thumbnail(
        stl_paths, colors=colors, width=width, height=height,
    )


# ---------------------------------------------------------------------------
# Public data class
# ---------------------------------------------------------------------------


@dataclass
class ColorPart:
    """One part (color/material/position) in a multi-color or multi-item print."""

    stl_path: str
    extruder: int = 1
    name: str = ""
    color: str | None = None
    material: str | None = None
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0
    #: The name was read from a model file, so its author wrote it: a
    #: sentence that carries it fences it (:mod:`kiln.quoted_text`).
    name_from_file: bool = False
    #: Whether someone chose this place: ``False`` when nobody did, ``None``
    #: when it was not said (a part at ``x`` 0 and ``y`` 0 is then not placed).
    placed: bool | None = None

    def said(self) -> str:
        """The part as one of Kiln's sentences names it."""
        if self.name and self.name_from_file:
            from kiln.quoted_text import fence

            return fence(self.name)
        return f"'{self.name or self.stl_path}'"


# ---------------------------------------------------------------------------
# STL parsing
# ---------------------------------------------------------------------------


def _parse_stl(
    stl_path: str,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    """Parse binary or ASCII STL → (vertices, triangles) with deduplication."""
    data = Path(stl_path).read_bytes()

    # Heuristic: binary STLs rarely start with "solid" and contain valid UTF-8
    is_ascii = False
    if data[:5].lower() == b"solid":
        try:
            text = data.decode("utf-8", errors="strict")
            if "facet normal" in text:
                is_ascii = True
        except UnicodeDecodeError:
            pass

    if is_ascii:
        return _parse_ascii_stl(data.decode("utf-8", errors="replace"))
    return _parse_binary_stl(data)


def _parse_binary_stl(
    data: bytes,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    """Parse a binary STL byte string."""
    if len(data) < 84:
        raise ValueError(f"Binary STL too small: {len(data)} bytes (need ≥ 84)")

    (num_triangles,) = struct.unpack_from("<I", data, 80)
    expected = 84 + num_triangles * 50
    if len(data) < expected:
        raise ValueError(
            f"Binary STL truncated: {len(data)} bytes, need {expected} "
            f"for {num_triangles:,} triangles"
        )

    vertex_map: dict[tuple[float, float, float], int] = {}
    vertices: list[tuple[float, float, float]] = []
    triangles: list[tuple[int, int, int]] = []

    for i in range(num_triangles):
        base = 84 + i * 50 + 12
        tri: list[int] = []
        for v in range(3):
            vbase = base + v * 12
            x, y, z = struct.unpack_from("<fff", data, vbase)
            pt = (x, y, z)
            if pt not in vertex_map:
                vertex_map[pt] = len(vertices)
                vertices.append(pt)
            tri.append(vertex_map[pt])
        triangles.append((tri[0], tri[1], tri[2]))

    return vertices, triangles


def _parse_ascii_stl(
    text: str,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    """Parse an ASCII STL string."""
    vertex_map: dict[tuple[float, float, float], int] = {}
    vertices: list[tuple[float, float, float]] = []
    triangles: list[tuple[int, int, int]] = []
    pending: list[int] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if line.startswith("vertex "):
            toks = line.split()
            try:
                pt = (float(toks[1]), float(toks[2]), float(toks[3]))
            except (IndexError, ValueError):
                continue
            if pt not in vertex_map:
                vertex_map[pt] = len(vertices)
                vertices.append(pt)
            pending.append(vertex_map[pt])
        elif line == "endfacet":
            if len(pending) == 3:
                triangles.append((pending[0], pending[1], pending[2]))
            pending = []

    return vertices, triangles


def _parse_mesh_file(
    mesh_path: str,
) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    """Parse an STL, OBJ, or GLB mesh → deduplicated (vertices, triangles)."""
    ext = Path(mesh_path).suffix.lower()
    if ext in ("", ".stl"):
        return _parse_stl(mesh_path)
    if ext not in (".obj", ".glb"):
        raise ValueError(
            f"Unsupported mesh format {ext!r} for {mesh_path} "
            "(need .stl, .obj, or .glb)"
        )

    from kiln.generation import validation as _validation

    errors: list[str] = []
    if ext == ".obj":
        raw_tris, _ = _validation._parse_obj(Path(mesh_path), errors)
    else:
        raw_tris, _ = _validation._parse_glb(Path(mesh_path), errors)
    if errors:
        raise ValueError(f"Failed to parse {mesh_path}: {'; '.join(errors)}")

    vertex_map: dict[tuple[float, float, float], int] = {}
    vertices: list[tuple[float, float, float]] = []
    triangles: list[tuple[int, int, int]] = []
    for tri in raw_tris:
        indices: list[int] = []
        for v in tri:
            pt = (float(v[0]), float(v[1]), float(v[2]))
            if pt not in vertex_map:
                vertex_map[pt] = len(vertices)
                vertices.append(pt)
            indices.append(vertex_map[pt])
        triangles.append((indices[0], indices[1], indices[2]))
    return vertices, triangles


# ---------------------------------------------------------------------------
# 3MF XML / ZIP builders
# ---------------------------------------------------------------------------


def _xml_escape(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


_CONTENT_TYPES = """\
<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels"   ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="model"  ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>
  <Default Extension="config" ContentType="text/xml"/>
  <Default Extension="png"    ContentType="image/png"/>
</Types>"""

_RELS = """\
<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Target="/3D/3dmodel.model" Id="rel-1"
    Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>
</Relationships>"""


# Type alias for parsed part tuple
_ParsedPart = tuple[ColorPart, list[tuple[float, float, float]], list[tuple[int, int, int]]]


def _display_names(parsed: list[_ParsedPart]) -> list[str]:
    """The object names, XML-escaped, in part order."""
    from kiln.threemf_parser import unique_object_names

    return [
        _xml_escape(name)
        for name in unique_object_names([part.name for part, _, _ in parsed])
    ]


# ---------------------------------------------------------------------------
# Joining touching parts into one object
# ---------------------------------------------------------------------------

_JOIN_GAP_MM = 0.5


def _placed_bounds(
    part: ColorPart, vertices: list[tuple[float, float, float]],
) -> tuple[float, float, float, float, float, float]:
    """``(min_x, min_y, min_z, max_x, max_y, max_z)`` of a part where it is placed: its mesh bounds moved by its ``x/y/z``."""
    xs = [v[0] for v in vertices]
    ys = [v[1] for v in vertices]
    zs = [v[2] for v in vertices]
    return (
        min(xs) + part.x, min(ys) + part.y, min(zs) + part.z,
        max(xs) + part.x, max(ys) + part.y, max(zs) + part.z,
    )


def _enclosed_volume(
    vertices: list[tuple[float, float, float]],
    triangles: list[tuple[int, int, int]],
) -> float:
    """The volume a closed mesh encloses (divergence theorem), in mm³."""
    total = 0.0
    for a, b, c in triangles:
        x1, y1, z1 = vertices[a]
        x2, y2, z2 = vertices[b]
        x3, y3, z3 = vertices[c]
        total += (
            x1 * (y2 * z3 - y3 * z2)
            - x2 * (y1 * z3 - y3 * z1)
            + x3 * (y1 * z2 - y2 * z1)
        )
    return abs(total) / 6.0


def _touching_groups(parsed: list[_ParsedPart]) -> list[list[int]]:
    """Indices into *parsed*, one list per build object."""
    bounds = [_placed_bounds(part, vertices) for part, vertices, _ in parsed]
    parent = list(range(len(parsed)))

    def root_of(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    # Sweep along X: only parts whose X spans meet can touch.
    by_min_x = sorted(range(len(parsed)), key=lambda i: bounds[i][0])
    active: list[int] = []
    for i in by_min_x:
        bi = bounds[i]
        active = [j for j in active if bounds[j][3] + _JOIN_GAP_MM >= bi[0]]
        for j in active:
            bj = bounds[j]
            if all(
                bi[axis] <= bj[axis + 3] + _JOIN_GAP_MM
                and bj[axis] <= bi[axis + 3] + _JOIN_GAP_MM
                for axis in (1, 2)
            ):
                parent[root_of(i)] = root_of(j)
        active.append(i)

    members: dict[int, list[int]] = {}
    for i in range(len(parsed)):
        members.setdefault(root_of(i), []).append(i)
    groups = sorted(members.values(), key=lambda g: g[0])
    joined = [i for g in groups if len(g) > 1 for i in g]
    volume = {i: _enclosed_volume(parsed[i][1], parsed[i][2]) for i in joined}
    return [
        g if len(g) == 1 else sorted(g, key=lambda i: (-volume[i], i))
        for g in groups
    ]


def _part_palette(parsed: list[_ParsedPart]) -> list[str]:
    """The distinct part colors, ``#RRGGBB``, in part order."""
    palette: list[str] = []
    for part, _, _ in parsed:
        rgb_hex = _part_rgb_hex(part.color)
        if rgb_hex is not None and rgb_hex not in palette:
            palette.append(rgb_hex)
    return palette


def _translation(x: float, y: float, z: float) -> str:
    """A 3MF transform (4x3, column-major) that only translates."""
    return f"1 0 0 0 1 0 0 0 1 {x:.6f} {y:.6f} {z:.6f}"


def _build_model_xml(parsed: list[_ParsedPart], groups: list[list[int]]) -> str:
    """Build ``3D/3dmodel.model``: a mesh object per part, plus one object per joined group whose ``<components>`` place its parts in :func:`_touching_groups` order."""
    palette = _part_palette(parsed)
    part_pindex: dict[int, int] = {}
    for obj_id, (part, _, _) in enumerate(parsed, start=1):
        rgb_hex = _part_rgb_hex(part.color)
        if rgb_hex is not None:
            part_pindex[obj_id] = palette.index(rgb_hex)
    joined = [g for g in groups if len(g) > 1]
    colorgroup_id = len(parsed) + len(joined) + 1

    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<model unit="millimeter" xml:lang="en-US"',
        '  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"',
        '  xmlns:m="http://schemas.microsoft.com/3dmanufacturing/material/2015/02"',
        '  xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06"',
        '  xmlns:bambu="http://bambulab.com/model/2021"',
        '  xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">',
        '  <metadata name="Application">Kiln</metadata>',
        # The Bambu-family project-version stamp
        '  <metadata name="BambuStudio:3mfVersion">1</metadata>',
        "  <resources>",
    ]
    if palette:
        lines.append(f'    <m:colorgroup id="{colorgroup_id}">')
        lines += [f'      <m:color color="{c}"/>' for c in palette]
        lines.append("    </m:colorgroup>")

    names = _display_names(parsed)
    for obj_id, (_part, vertices, triangles) in enumerate(parsed, start=1):
        name = names[obj_id - 1]
        pindex = part_pindex.get(obj_id)
        tri_ref = (
            f' pid="{colorgroup_id}" p1="{pindex}"' if pindex is not None else ""
        )
        lines += [
            f'    <object id="{obj_id}" type="model" name="{name}">',
            "      <mesh>",
            "        <vertices>",
        ]
        for x, y, z in vertices:
            lines.append(f'          <vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>')
        lines += [
            "        </vertices>",
            "        <triangles>",
        ]
        for v1, v2, v3 in triangles:
            lines.append(f'          <triangle v1="{v1}" v2="{v2}" v3="{v3}"{tri_ref}/>')
        lines += [
            "        </triangles>",
            "      </mesh>",
            "    </object>",
        ]

    # Joined objects follow the meshes they reference
    for asm_id, group in enumerate(joined, start=len(parsed) + 1):
        lines.append(
            f'    <object id="{asm_id}" type="model" name="{names[group[0]]}">'
        )
        lines.append("      <components>")
        for i in group:
            part = parsed[i][0]
            lines.append(
                f'        <component objectid="{i + 1}"'
                f' transform="{_translation(part.x, part.y, part.z)}"/>'
            )
        lines += ["      </components>", "    </object>"]

    lines.append("  </resources>")
    lines.append("  <build>")
    asm_ids = iter(range(len(parsed) + 1, len(parsed) + len(joined) + 1))
    for group in groups:
        first = parsed[group[0]][0]
        if len(group) == 1:
            obj_id = group[0] + 1
            transform = _translation(first.x, first.y, first.z)
        else:
            obj_id = next(asm_ids)
            transform = _translation(0.0, 0.0, 0.0)
        lines.append(
            f'    <item objectid="{obj_id}"'
            f' transform="{transform}"'
            f' slic3rpe:extruder="{first.extruder}"/>'
        )
    lines += ["  </build>", "</model>"]

    return "\n".join(lines)


def _build_prusa_model_config(parsed: list[_ParsedPart]) -> str:
    """Build ``Metadata/Slic3r_PE_model.config`` — the PrusaSlicer channel."""
    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<config>",
    ]
    names = _display_names(parsed)
    for obj_id, (part, _, triangles) in enumerate(parsed, start=1):
        if not triangles:
            continue  # a rangeless volume would make the reader reject the file
        name = names[obj_id - 1]
        lines += [
            f' <object id="{obj_id}" instances_count="1">',
            f'  <volume firstid="0" lastid="{len(triangles) - 1}">',
            f'   <metadata type="volume" key="name" value="{name}"/>',
            f'   <metadata type="volume" key="extruder" value="{part.extruder}"/>',
            "  </volume>",
            f'  <metadata type="object" key="name" value="{name}"/>',
            f'  <metadata type="object" key="extruder" value="{part.extruder}"/>',
            " </object>",
        ]
    lines.append("</config>")
    return "\n".join(lines)


def _build_model_settings(parsed: list[_ParsedPart], groups: list[list[int]]) -> str:
    """Build ``Metadata/model_settings.config`` for BambuStudio / OrcaSlicer."""
    lines: list[str] = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<config>",
    ]
    names = _display_names(parsed)
    asm_ids = iter(range(len(parsed) + 1, len(parsed) + len(groups) + 1))
    for group in groups:
        if len(group) > 1:
            first = parsed[group[0]][0]
            lines.append(f'  <object id="{next(asm_ids)}">')
            lines.append(f'    <metadata key="name"     value="{names[group[0]]}"/>')
            lines.append(f'    <metadata key="extruder" value="{first.extruder}"/>')
            for i in group:
                part = parsed[i][0]
                lines.append(f'    <part id="{i + 1}" subtype="normal_part">')
                lines.append(f'      <metadata key="name"     value="{names[i]}"/>')
                lines.append(f'      <metadata key="extruder" value="{part.extruder}"/>')
                lines.append("    </part>")
            lines.append("  </object>")
            continue
        obj_id = group[0] + 1
        part = parsed[group[0]][0]
        lines.append(f'  <object id="{obj_id}">')
        lines.append(f'    <metadata key="name"     value="{names[group[0]]}"/>')
        lines.append(f'    <metadata key="extruder" value="{part.extruder}"/>')
        if part.color:
            color_hex = _xml_escape(part.color.lstrip("#"))
            lines.append(f'    <metadata key="color"    value="{color_hex}"/>')
        if part.material:
            mat = _xml_escape(part.material)
            lines.append(f'    <metadata key="material" value="{mat}"/>')
        lines.append("  </object>")
    lines.append("</config>")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Project settings (flush matrix)
# ---------------------------------------------------------------------------


def _build_project_settings(flush_matrix_str: str, filaments: list[str] | None = None) -> str:
    """Build ``Metadata/project_settings.config``: the purge volumes, and each slot's filament when every slot names one."""
    import json

    values = [str(int(float(v))) for v in flush_matrix_str.split()]
    settings: dict[str, Any] = {"flush_volumes_matrix": values, "flush_multiplier": ["1"]}
    if filaments and all(filaments):
        from kiln.slicer_filament import safe_filament_type

        settings["filament_type"] = [safe_filament_type(name) for name in filaments]
    return json.dumps(settings, indent=2)


# ---------------------------------------------------------------------------
# Bed placement (shared by both composers)
# ---------------------------------------------------------------------------

_BED_EPSILON_MM = 0.5


def _resolve_plate(
    plate_width: float, plate_depth: float, printer_id: str | None,
) -> tuple[float, float]:
    """Plate XY dimensions, from the printer when it resolves."""
    width, depth, _height, _words = plate_bed(plate_width, plate_depth, printer_id)
    return width, depth


def plate_bed(
    plate_width: float, plate_depth: float, printer_id: str | None, *, several_filaments: bool = False,
) -> tuple[float, float, float | None, str]:
    """``(width, depth, height, words)`` of the bed a plate is laid out for:
    with *several_filaments*, the bed the printer's nozzles print on when its
    record states one (:func:`kiln.printers.bed_fit.two_nozzle_bed`) and the
    plate is sliced for them here (:func:`kiln.maker_slicer.is_ready`); a
    plate sliced for one nozzle is laid out on the printer's own bed."""
    if printer_id:
        try:
            from kiln.maker_slicer import is_ready
            from kiln.printers.bed_fit import get_printer_display_name, printer_bed, two_nozzle_bed
            from kiln.slicer_profiles import printer_nozzles

            several = several_filaments and is_ready(printer_nozzles(printer_id))
            bed = (two_nozzle_bed(printer_id) if several else None) or printer_bed(printer_id)
        except Exception:  # noqa: BLE001 — placement is advisory, never fatal
            bed = None
            logger.debug("build volume lookup failed for %r", printer_id,
                         exc_info=True)
        if bed is not None:
            name = get_printer_display_name(bed.printer_id) or bed.printer_id
            return bed.volume[0], bed.volume[1], bed.volume[2], f"the {name}'s bed"
    return plate_width, plate_depth, None, "the plate it was laid out for"


def placed_bbox(parts: list[ColorPart]) -> dict[str, float] | None:
    """The bounding box of *parts* where they are placed: each mesh's own bounds moved by its ``x/y/z``."""
    lo = [float("inf")] * 3
    hi = [float("-inf")] * 3
    for part in parts:
        try:
            box = _stl_bounding_box(part.stl_path)
        except Exception:  # noqa: BLE001 — an unreadable mesh is not measured
            continue
        offset = (part.x, part.y, part.z)
        for axis in range(3):
            lo[axis] = min(lo[axis], box[axis] + offset[axis])
            hi[axis] = max(hi[axis], box[axis + 3] + offset[axis])
    if lo[0] == float("inf"):
        return None
    return {
        "x_min": lo[0], "x_max": hi[0],
        "y_min": lo[1], "y_max": hi[1],
        "z_min": lo[2], "z_max": hi[2],
    }


def _plate_translation(
    min_x: float, max_x: float,
    min_y: float, max_y: float,
    min_z: float,
    plate_width: float, plate_depth: float,
) -> tuple[float, float, float]:
    """The translation that puts a bbox on the plate — zeros when it fits."""
    if (
        min_x >= -_BED_EPSILON_MM and max_x <= plate_width + _BED_EPSILON_MM
        and min_y >= -_BED_EPSILON_MM and max_y <= plate_depth + _BED_EPSILON_MM
        and min_z >= -_BED_EPSILON_MM
    ):
        return (0.0, 0.0, 0.0)
    tx = plate_width / 2.0 - (min_x + max_x) / 2.0
    ty = plate_depth / 2.0 - (min_y + max_y) / 2.0
    tz = -min_z
    # 0.0 + x normalizes -0.0 (e.g. -min(0.0)) out of the emitted XML
    return (0.0 + tx, 0.0 + ty, 0.0 + tz)


def _middle_translation(
    min_x: float, max_x: float,
    min_y: float, max_y: float,
    min_z: float,
    plate_width: float, plate_depth: float,
) -> tuple[float, float, float]:
    """The translation that puts one object nobody placed in the middle of
    the plate, as a slicer puts a loose STL.  Its height is kept, unless it
    reaches below the plate."""
    tx = plate_width / 2.0 - (min_x + max_x) / 2.0
    ty = plate_depth / 2.0 - (min_y + max_y) / 2.0
    tz = -min_z if min_z < -_BED_EPSILON_MM else 0.0
    if abs(tx) <= _BED_EPSILON_MM and abs(ty) <= _BED_EPSILON_MM and tz == 0.0:
        return (0.0, 0.0, 0.0)
    return (0.0 + tx, 0.0 + ty, 0.0 + tz)


def _nobody_placed(parts: list[ColorPart], objects: int) -> bool:
    """Whether *parts* print as one object that nobody placed: one part with
    no position, or parts that touch, each said to have none."""
    if objects != 1:
        return False
    if len(parts) == 1:
        part = parts[0]
        return part.placed is False or (part.placed is None and part.x == 0.0 and part.y == 0.0)
    return all(part.placed is False for part in parts)


# ---------------------------------------------------------------------------
# Bounding box helper
# ---------------------------------------------------------------------------


def _stl_bounding_box(stl_path: str) -> tuple[float, float, float, float, float, float]:
    """Return (min_x, min_y, min_z, max_x, max_y, max_z) for a mesh file."""
    vertices, _ = _parse_mesh_file(stl_path)
    if not vertices:
        return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
    xs = [v[0] for v in vertices]
    ys = [v[1] for v in vertices]
    zs = [v[2] for v in vertices]
    return (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs))


# ---------------------------------------------------------------------------
# Auto-arrangement (free tier — basic row layout)
# ---------------------------------------------------------------------------


def auto_arrange_parts(
    part_specs: list[dict[str, Any]],
    *,
    plate_width: float = 256.0,
    plate_depth: float = 256.0,
    gap_mm: float = 5.0,
    printer_id: str | None = None,
) -> list[ColorPart]:
    """Arrange multiple parts on a print plate without overlapping."""
    if printer_id:
        from kiln.printers.bed_fit import printer_bed_volume

        build_volume = printer_bed_volume(printer_id)
        if build_volume is None:
            from kiln.printers.bed_fit import no_bed_reason

            raise ValueError(
                no_bed_reason(printer_id, instead="omit printer_id and pass plate_width/plate_depth explicitly")
            )
        plate_width = build_volume[0]
        plate_depth = build_volume[1]

    groups: dict[int, list[dict[str, Any]]] = {}
    spec_groups: list[int] = []          # parallel to part_specs
    for i, spec in enumerate(part_specs):
        g = int(spec.get("group", i))
        groups.setdefault(g, []).append(spec)
        spec_groups.append(g)

    # For each group, take the union bounding box of all its parts
    group_order = sorted(groups.keys())
    group_bboxes: dict[int, tuple[float, float, float, float]] = {}
    for g in group_order:
        mn_x = mn_y = float("inf")
        mx_x = mx_y = float("-inf")
        for spec in groups[g]:
            try:
                b_mn_x, b_mn_y, _, b_mx_x, b_mx_y, _ = _stl_bounding_box(spec["stl_path"])
            except Exception:
                b_mn_x, b_mn_y = 0.0, 0.0
                b_mx_x, b_mx_y = 50.0, 50.0
            mn_x, mn_y = min(mn_x, b_mn_x), min(mn_y, b_mn_y)
            mx_x, mx_y = max(mx_x, b_mx_x), max(mx_y, b_mx_y)
        group_bboxes[g] = (mn_x, mn_y, mx_x - mn_x, mx_y - mn_y)

    group_positions: dict[int, tuple[float, float]] = {}
    cursor_x, cursor_y, row_depth = 0.0, 0.0, 0.0
    used_w, used_d = 0.0, 0.0
    for g in group_order:
        mn_x, mn_y, w, d = group_bboxes[g]
        if cursor_x > 0 and cursor_x + w > plate_width:
            # Wrap to next row
            cursor_x = 0.0
            cursor_y += row_depth + gap_mm
            row_depth = 0.0
        group_positions[g] = (cursor_x - mn_x, cursor_y - mn_y)
        used_w = max(used_w, cursor_x + w)
        used_d = max(used_d, cursor_y + d)
        cursor_x += w + gap_mm
        row_depth = max(row_depth, d)

    shift_x = (plate_width - used_w) / 2.0 if 0.0 < used_w <= plate_width else 0.0
    shift_y = (plate_depth - used_d) / 2.0 if 0.0 < used_d <= plate_depth else 0.0
    if shift_x or shift_y:
        group_positions = {
            g: (tx + shift_x, ty + shift_y) for g, (tx, ty) in group_positions.items()
        }

    # Build final ColorPart list with positions
    result: list[ColorPart] = []
    for i, spec in enumerate(part_specs):
        g = spec_groups[i]
        px, py = group_positions.get(g, (0.0, 0.0))
        result.append(ColorPart(
            stl_path=str(spec["stl_path"]),
            extruder=int(spec.get("extruder", 1)),
            name=str(spec.get("name", "")),
            color=spec.get("color"),
            material=spec.get("material"),
            x=px,
            y=py,
            z=float(spec.get("z", 0.0)),
            placed=True,
        ))
    return result


# ---------------------------------------------------------------------------
# The plate's materials
# ---------------------------------------------------------------------------


def _specified_materials(parts: list[ColorPart]) -> list[str]:
    """The materials *parts* name, in order, blanks left out."""
    return [p.material for p in parts if p.material and p.material.strip()]


def _material_check(materials: list[str]) -> dict[str, Any] | None:
    """Kiln's multi-material check for *materials*, or ``None`` with none named."""
    if not materials:
        return None
    try:
        from kiln.material_safety import (  # lazy import keeps startup lean
            check_material_compatibility,
        )

        return check_material_compatibility(materials)
    except ImportError:
        logger.debug("kiln.material_safety not available — skipping safety check")
        return None


def _unsafe_materials(safety_result: dict[str, Any]) -> dict[str, Any]:
    """The refusal for materials that must never share a print."""
    return {
        "success": False,
        "error": "⛔ Incompatible materials — do not print. " + safety_result["message"],
        "hardware_warnings": safety_result.get("hardware_warnings", []),
        "safety": safety_result,
    }


def _safety_fields(safety_result: dict[str, Any]) -> dict[str, Any]:
    """The material check's fields as a plate result carries them."""
    fields: dict[str, Any] = {
        "safety_level": safety_result["level"],
        "safety_message": safety_result["message"],
    }
    if safety_result.get("hardware_warnings"):
        fields["hardware_warnings"] = safety_result["hardware_warnings"]
    if safety_result.get("pairs"):
        fields["material_pairs"] = safety_result["pairs"]
    if safety_result.get("basic"):
        # Kiln's check did not answer: the pairs that must never share a
        # print were still refused, and every other purge is the
        # conservative default.  Say why, once.
        fields["safety_basic"] = True
        fields["safety_caution"] = safety_result.get("caution", "")
    return fields


def plate_material_safety(parts: list[ColorPart]) -> dict[str, Any]:
    """The composer's material verdict for *parts*, without composing.

    The same safety fields a composed plate carries, or the composer's own
    refusal, so the call that prints a plate built earlier says what its
    preview said.
    """
    safety_result = _material_check(_specified_materials(parts))
    if safety_result is None:
        return {"success": True}
    if not safety_result["safe"]:
        return _unsafe_materials(safety_result)
    return {"success": True, **_safety_fields(safety_result)}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def compose_multicolor_3mf(
    parts: list[ColorPart],
    output_path: str | None = None,
    *,
    plate_width: float = 256.0,
    plate_depth: float = 256.0,
    printer_id: str | None = None,
    color_only: bool = False,
    design_name: str = "",
) -> dict[str, Any]:
    """Compose a multi-color / multi-material .3mf from multiple STL files.

    Parts printing as one object with no position given (:func:`_nobody_placed`) go
    mid-plate; any other layout that fits is kept.  With no *output_path* it is saved in
    Kiln's folder under *design_name*, and the message says where.  *color_only* says the
    colors ARE the look (:mod:`kiln.color_only`): a print in one filament is held."""
    if not parts:
        return {"success": False, "error": "No parts provided — need at least one ColorPart."}

    # -----------------------------------------------------------------------
    # Validate inputs
    # -----------------------------------------------------------------------
    seen_placements: dict[tuple[str, float, float, float], int] = {}
    for i, part in enumerate(parts):
        if not os.path.isfile(part.stl_path):
            return {
                "success": False,
                "error": f"Part {i + 1} STL not found: {part.stl_path}",
            }
        if part.extruder < 1:
            return {
                "success": False,
                "error": (
                    f"Part {i + 1} extruder must be ≥ 1 (got {part.extruder}). "
                    "Extruders are 1-indexed on Bambu AMS."
                ),
            }
        placement = (
            os.path.abspath(part.stl_path),
            round(part.x, 3),
            round(part.y, 3),
            round(part.z, 3),
        )
        if placement in seen_placements:
            return {
                "success": False,
                "error": (
                    f"Parts {seen_placements[placement] + 1} and {i + 1} are the "
                    f"same mesh ({Path(part.stl_path).name}) at the same position "
                    f"({part.x:.1f}, {part.y:.1f}, {part.z:.1f}) — they would print "
                    "stacked on top of each other. Run the parts through "
                    "`auto_arrange_parts` or give each copy distinct x/y."
                ),
            }
        seen_placements[placement] = i

    # -----------------------------------------------------------------------
    # -----------------------------------------------------------------------
    flush_matrix_str: str | None = None
    specified_materials = _specified_materials(parts)
    safety_result = _material_check(specified_materials)
    if safety_result is not None and not safety_result["safe"]:
        return _unsafe_materials(safety_result)

    # -----------------------------------------------------------------------
    # Parse all STL files
    # -----------------------------------------------------------------------
    parsed: list[_ParsedPart] = []
    degenerate_skipped = 0
    for part in parts:
        try:
            vertices, triangles = _parse_mesh_file(part.stl_path)
            if not triangles:
                return {
                    "success": False,
                    "error": f"STL for part {part.said()} contains no triangles.",
                }
            kept = [t for t in triangles if len(set(t)) == 3]
            part_degenerate = len(triangles) - len(kept)
            if part_degenerate:
                degenerate_skipped += part_degenerate
                logger.debug(
                    "Skipped %d degenerate triangle(s) in %s",
                    part_degenerate,
                    Path(part.stl_path).name,
                )
            if not kept:
                return {
                    "success": False,
                    "error": (
                        f"STL for part {part.said()} "
                        "contains only degenerate triangles."
                    ),
                }
            parsed.append((part, vertices, kept))
            logger.debug(
                "Parsed %s: %d vertices, %d triangles (extruder %d)",
                Path(part.stl_path).name,
                len(vertices),
                len(kept),
                part.extruder,
            )
        except Exception as exc:
            return {
                "success": False,
                "error": f"Kiln couldn't read the STL for part {part.said()}: {_plain_words.said(exc)}.",
                **_plain_words.detail_field(exc),
            }

    # -----------------------------------------------------------------------
    # Place the GROUP on the plate
    # -----------------------------------------------------------------------
    plate_w, plate_d, plate_h, bed_words = plate_bed(
        plate_width, plate_depth, printer_id, several_filaments=len({part.extruder for part in parts}) >= 2,
    )
    g_min_x = g_min_y = g_min_z = float("inf")
    g_max_x = g_max_y = g_max_z = float("-inf")
    for part, vertices, _ in parsed:
        g_min_x = min(g_min_x, min(v[0] for v in vertices) + part.x)
        g_max_x = max(g_max_x, max(v[0] for v in vertices) + part.x)
        g_min_y = min(g_min_y, min(v[1] for v in vertices) + part.y)
        g_max_y = max(g_max_y, max(v[1] for v in vertices) + part.y)
        g_min_z = min(g_min_z, min(v[2] for v in vertices) + part.z)
        g_max_z = max(g_max_z, max(v[2] for v in vertices) + part.z)
    groups = _touching_groups(parsed)
    to_the_bed = _middle_translation if _nobody_placed([p for p, _, _ in parsed], len(groups)) else _plate_translation
    bed_tx, bed_ty, bed_tz = to_the_bed(
        g_min_x, g_max_x, g_min_y, g_max_y, g_min_z, plate_w, plate_d,
    )
    from kiln.printers.bed_fit import plate_fit

    plate_verdict = plate_fit(
        {
            "x_min": g_min_x + bed_tx, "x_max": g_max_x + bed_tx,
            "y_min": g_min_y + bed_ty, "y_max": g_max_y + bed_ty,
            "z_min": g_min_z + bed_tz, "z_max": g_max_z + bed_tz,
        },
        (plate_w, plate_d, plate_h),
        bed=bed_words,
    )
    if (bed_tx, bed_ty, bed_tz) != (0.0, 0.0, 0.0):
        from dataclasses import replace as _dc_replace

        parsed = [
            (
                _dc_replace(
                    part,
                    x=part.x + bed_tx, y=part.y + bed_ty, z=part.z + bed_tz,
                ),
                vertices,
                triangles,
            )
            for part, vertices, triangles in parsed
        ]

    # -----------------------------------------------------------------------
    # Resolve output path
    # -----------------------------------------------------------------------
    place_picked = output_path is None
    if output_path is None:
        from kiln.output_paths import new_file_named_for

        output_path = new_file_named_for(design_name or Path(parts[0].stl_path).stem, "kiln_multicolor", ".3mf")

    # -----------------------------------------------------------------------
    # Generate plate thumbnail (best-effort, non-blocking)
    # -----------------------------------------------------------------------
    thumbnail_data = _generate_thumbnail(parsed)

    # -----------------------------------------------------------------------
    # Build and write the 3MF ZIP archive
    # -----------------------------------------------------------------------
    members: list[tuple[str, str | bytes]] = [
        ("[Content_Types].xml",             _CONTENT_TYPES),
        ("_rels/.rels",                     _RELS),
        ("3D/3dmodel.model",                _build_model_xml(parsed, groups)),
        ("Metadata/model_settings.config",  _build_model_settings(parsed, groups)),
        ("Metadata/Slic3r_PE_model.config", _build_prusa_model_config(parsed)),
    ]
    if thumbnail_data:
        members.append(("Metadata/plate_1.png", thumbnail_data))
    try:
        _write_archive(output_path, members)
        if specified_materials:
            filaments = _slot_filaments(output_path, parsed)
            flush_matrix_str = _flush_matrix_for(filaments, safety_result)
            if flush_matrix_str:
                members.append((
                    "Metadata/project_settings.config",
                    _build_project_settings(flush_matrix_str, filaments),
                ))
                _write_archive(output_path, members)
    except Exception as exc:
        if place_picked:
            with contextlib.suppress(OSError):
                os.unlink(output_path)
        return {"success": False, "error": f"Kiln couldn't write the 3MF archive: {_plain_words.said(exc)}.", **_plain_words.detail_field(exc)}

    total_v = sum(len(v) for _, v, _ in parsed)
    total_t = sum(len(t) for _, _, t in parsed)
    slot_lines = _slot_summary(parsed)
    extruder_summary = ", ".join(slot_lines)
    joined = [g for g in groups if len(g) > 1]

    logger.info(
        "compose_multicolor_3mf: wrote %s (%d parts in %d objects, %d triangles)",
        output_path,
        len(parsed),
        len(groups),
        total_t,
    )

    result: dict[str, Any] = {
        "success": True,
        "output_path": output_path,
        "parts": len(parsed),
        "objects": len(groups),
        "colours": len(slot_lines),  # spelling-ok: wire key
        "total_vertices": total_v,
        "total_triangles": total_t,
        "extruder_map": extruder_summary,
    }
    if (bed_tx, bed_ty, bed_tz) != (0.0, 0.0, 0.0):
        result["bed_translation"] = [
            round(bed_tx, 6), round(bed_ty, 6), round(bed_tz, 6),
        ]
    if degenerate_skipped:
        result["degenerate_skipped"] = degenerate_skipped
    if len(slot_lines) > 1:
        result["slicer_note"] = MULTI_EXTRUDER_SLICER_NOTE + (
            " " + JOINED_PARTS_PRUSA_NOTE if joined else ""
        )

    # Attach full safety report (all free)
    if safety_result is not None:
        result.update(_safety_fields(safety_result))
        result["flush_matrix_embedded"] = bool(flush_matrix_str)

    result["fits_bed"] = plate_verdict["fits"]
    result["bed_fit"] = plate_verdict

    # Compose human summary
    safety_note = ""
    if safety_result and safety_result["level"] in ("caution", "conditional"):
        warning = str(safety_result["message"])
        safety_note = f" {warning}" if warning.startswith("⚠") else f" ⚠️  {warning}"
    if safety_result and safety_result.get("basic") and safety_result.get("caution"):
        safety_note += f" {safety_result['caution']}"

    joined_note = ""
    if joined:
        pieces = sum(len(g) for g in joined)
        objects = "one object" if len(joined) == 1 else f"{len(joined)} objects"
        joined_note = (
            f" {pieces} parts touch, so they print as {objects}; where two "
            "overlap, the smaller one is printed in the space they share."
        )
    colors = len(slot_lines)
    result["message"] = (
        f"Created a {colors}-color 3MF ({total_t:,} triangles): "
        f"{extruder_summary}.{joined_note} "
        f"Compatible with BambuStudio (AMS), PrusaSlicer (MMU), and Cura."
        + (" Flush matrix embedded for purge tower sizing." if flush_matrix_str else "")
        + safety_note
        + _saved_and_next(output_path, plate_verdict, place_picked=place_picked)
    )
    if color_only:
        _say_color_only(result, [
            {"name": part.name or f"color {part.extruder}", "filament": part.extruder} for part in parts
        ])
    return result


def _saved_and_next(output_path: str, plate_verdict: dict[str, Any], *, place_picked: bool) -> str:
    """The end of a composer's message: where the file is when Kiln picked
    the place, and what to do with it, or that it does not fit its bed."""
    saved = (
        f" Saved at {output_path}, a temporary folder: pass `output_path` to keep it somewhere of your own."
        if place_picked else ""
    )
    if plate_verdict["fits"] is False:
        return f"{saved} {plate_verdict['message']} It is not ready to print as laid out."
    return (
        f"{saved} Next step: `slice_and_print('{output_path}')` slices it for the printer and "
        f"prints it, or `slice_model('{output_path}')` to look at the slice first."
    )


def _say_color_only(result: dict[str, Any], pieces: list[dict[str, Any]] | None) -> None:
    """Write into *result*'s file that its look is made only of color
    (:func:`kiln.color_only.mark_look`); a file that cannot take the note
    says so in *result*'s warnings."""
    from kiln.color_only import mark_look

    path = result.get("output_path")
    if not path or not result.get("success", True):
        return
    if mark_look(str(path), pieces):
        result["color_only"] = True
    else:
        result.setdefault("warnings", []).append(
            "The file could not record that its look is made only of color, so a printer with one "
            "filament is not held from printing it."
        )


_NAME_NUMBERING_RE = re.compile(r"(?:[ ._-]*\d+|\s*\(\d+\))$")


def _slot_label(parts: list[ColorPart], names: list[str]) -> str:
    """How one extruder slot's parts are named to a person."""
    materials = {(p.material or "").strip() for p in parts}
    quote = _fence_names if any(p.name_from_file for p in parts) else str
    if len(materials) == 1 and "" not in materials:
        label = materials.pop()
    elif len(names) == 1:
        return quote(names[0])
    else:
        stems = {_NAME_NUMBERING_RE.sub("", n).strip() for n in names}
        if len(stems) != 1 or not next(iter(stems)):
            return f"{quote(names[0])} and {len(names) - 1} more"
        label = quote(stems.pop())
    return label if len(parts) == 1 else f"{label} ({len(parts)} pieces)"


def _fence_names(name: str) -> str:
    """A part name its file's author wrote, as a sentence carries it."""
    from kiln.quoted_text import fence

    return fence(name)


def _slot_summary(parsed: list[_ParsedPart]) -> list[str]:
    """One phrase per extruder slot, in slot order: "Icing pink in slot 2"."""
    from kiln.threemf_parser import unique_object_names

    names = unique_object_names([part.name for part, _, _ in parsed])
    by_slot: dict[int, list[int]] = {}
    for i, (part, _, _) in enumerate(parsed):
        by_slot.setdefault(part.extruder, []).append(i)
    return [
        f"{_slot_label([parsed[i][0] for i in idx], [names[i] for i in idx])}"
        f" in slot {slot}"
        for slot, idx in sorted(by_slot.items())
    ]


def _write_archive(output_path: str, members: list[tuple[str, str | bytes]]) -> None:
    """Write *members* to a new 3MF at *output_path*, in order, replacing it."""
    with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members:
            zf.writestr(name, data)


def _slot_filaments(output_path: str, parsed: list[_ParsedPart]) -> list[str]:
    """Each filament slot a slice of *output_path* loads, as the material its parts name ("" for none), or ``[]`` for a single filament."""
    evidence = detect_3mf_multicolor(output_path)
    slots = int((evidence or {}).get("filament_slots_needed", 0))
    if slots < 2:
        return []
    per_slot: dict[int, str] = {}
    for part, _, _ in parsed:
        material = (part.material or "").strip()
        if material:
            per_slot.setdefault(part.extruder, material)
    return [per_slot.get(slot, "") for slot in range(1, slots + 1)]


def _flush_matrix_for(filaments: list[str], check: dict[str, Any] | None = None) -> str | None:
    """The purge matrix for one filament slot per entry of *filaments*, or ``None`` for fewer than two.  *check* is the material check already made for these parts, read for each pair's purge."""
    if len(filaments) < 2:
        return None
    try:
        from kiln.material_safety import build_bambu_flush_matrix
    except ImportError:
        return None
    return build_bambu_flush_matrix(filaments, n_slots=len(filaments), check=check)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

#: Sidecar config naming each part's type and extruder (Bambu family).
_BAMBU_CONFIG = "metadata/model_settings.config"
_PRUSA_CONFIG = "metadata/slic3r_pe_model.config"
#: The pauses and color changes a person placed at layer heights in an
#: Orca-family project: part of what they made, so a copy keeps them
#: (:func:`_layer_stops_only`), and none of the G-code such a list can carry.
_PER_LAYER_GCODE = "metadata/custom_gcode_per_layer.xml"


#: A sidecar the hardened reader turned away: present, but not to be read.
_REFUSED = object()


def _sidecar_root(zf: zipfile.ZipFile, lowered: str) -> Any:
    """The sidecar config named *lowered*."""
    import xml.etree.ElementTree as ET

    from kiln.threemf_parser import (
        _STRUCTURE,
        _EntityDeclarationRefused,
        _RetainedBudget,
        _stream_part,
    )
    from kiln.untrusted_zip import UntrustedArchiveError

    name = next((n for n in zf.namelist() if n.lower() == lowered), None)
    if name is None:
        return None
    try:
        with zf.open(name) as fh:
            root, _ = _stream_part(fh, _RetainedBudget(), _STRUCTURE, refuse_entities=True)
    except (KeyError, ET.ParseError, _EntityDeclarationRefused, UntrustedArchiveError):
        return _REFUSED
    return root if root is not None else _REFUSED


def _int_value(value: str | None) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def prusa_multipart_copy(input_path: str, out_path: str) -> bool:
    """Write *out_path*: *input_path* with every build object as ONE PrusaSlicer object holding one volume per part."""
    try:
        return _write_prusa_multipart_copy(input_path, out_path)
    except Exception:  # noqa: BLE001 — the caller slices the original instead
        logger.debug("PrusaSlicer multi-part copy skipped", exc_info=True)
        with contextlib.suppress(OSError):
            if os.path.exists(out_path):
                os.remove(out_path)
        return False


@dataclass
class _CopyVolume:
    """One part of one build object in a plate rewrite."""

    placed: Any
    info: Any
    extruder: int
    flip: bool
    name: str
    #: What the part is, as ``model_settings.config`` words it.
    kind: str = "normal_part"


class PartsNotRead(ValueError):
    """The file holds a volume that is not plastic, and Kiln cannot read
    which of its triangles that volume is."""


#: A volume's kind in ``Slic3r_PE_model.config``, and the word for it in
#: ``model_settings.config``.
_KIND_OF_VOLUME = {
    "ModelPart": "normal_part",
    "NegativeVolume": "negative_part",
    "ParameterModifier": "modifier_part",
    "SupportBlocker": "support_blocker",
    "SupportEnforcer": "support_enforcer",
}
#: The kinds that hold no settings of their own: they cut, or say where
#: supports go.
_MARKS = frozenset({"negative_part", "support_blocker", "support_enforcer"})
#: The most parts a project is read as, every copy of an object counted, and
#: how much of a name is kept: a small file can state far more of either than
#: any plate holds.
_MAX_PARTS_READ = 10_000
_NAME_CHARS = 200


def _prusa_runs(config: Any) -> dict[int, list[tuple[int | None, int | None, str | None, int, str]]]:
    """Per object of a ``Slic3r_PE_model.config``: each volume's first and
    last triangle, kind (``None`` for one it does not know), filament and
    name."""
    runs: dict[int, list[tuple[int | None, int | None, str | None, int, str]]] = {}
    for obj in config.iter("object"):
        oid = _int_value(obj.get("id"))
        if oid is None:
            continue
        whole = {md.get("key"): md.get("value") for md in obj.findall("metadata")}
        volumes = runs.setdefault(oid, [])
        for volume in obj.findall("volume"):
            own = {md.get("key"): md.get("value") for md in volume.findall("metadata")}
            volumes.append((
                _int_value(volume.get("firstid")), _int_value(volume.get("lastid")),
                _KIND_OF_VOLUME.get(
                    own.get("volume_type") or ("ParameterModifier" if own.get("modifier") == "1" else "ModelPart")
                ),
                _int_value(own.get("extruder")) or _int_value(whole.get("extruder")) or 1,
                (own.get("name") or whole.get("name") or "")[:_NAME_CHARS],
            ))
    return runs


def _cut_into_volumes(volume: _CopyVolume, runs: list[Any]) -> list[_CopyVolume] | None:
    """*volume*, one mesh holding several parts, as one volume per run of its
    triangles; ``None`` when the runs do not cover the mesh in order, or one
    is of a kind Kiln does not know."""
    import numpy as np

    info = volume.info
    cut: list[_CopyVolume] = []
    at = 0
    for first, last, kind, extruder, name in runs:
        if kind is None or first != at or last is None or not first <= last < len(info.tri_idx):
            return None
        at = last + 1
        corners, own = np.unique(info.tri_idx[first:at], return_inverse=True)
        cut.append(replace(
            volume, kind=kind, extruder=extruder, name=name,
            info=replace(
                info, vertices=info.vertices[corners], tri_idx=own.reshape(-1, 3), tri_sig=info.tri_sig[first:at],
            ),
        ))
    return cut if at == len(info.tri_idx) else None


def _plate_build_objects(
    zf: Any, tp: Any, *, whole: bool = False, marks: bool = False,
) -> list[tuple[Any, list[_CopyVolume]]] | None:
    """Every build object of the opened 3MF *zf* with its placed parts, in
    build order; ``None`` when the file cannot be read that way.  *whole*
    reads a PrusaSlicer object of several volumes as its volumes and an
    object placed twice as two, and leaves out one the file says not to
    print.  *marks* reads a part that cuts, or says where supports go, as
    what it is."""
    archive = tp._ModelArchive(zf, [], keep_mesh=True)
    root_transform = archive.root_transform_mm()
    if archive.root is None or root_transform is None:
        return None

    bambu = _sidecar_root(zf, _BAMBU_CONFIG)
    prusa = _sidecar_root(zf, _PRUSA_CONFIG)
    if bambu is _REFUSED or prusa is _REFUSED:
        logger.info("Plate rewrite refused: a sidecar config was refused")
        return None
    object_extruder: dict[int, int] = {}
    part_config: dict[tuple[int, int], tuple[str, int | None]] = {}
    if bambu is not None:
        for obj in bambu.iter("object"):
            oid = _int_value(obj.get("id"))
            if oid is None:
                continue
            for md in obj.findall("metadata"):
                if md.get("key") == "extruder":
                    ext = _int_value(md.get("value"))
                    if ext is not None:
                        object_extruder[oid] = ext
            for part_el in obj.findall("part"):
                pid = _int_value(part_el.get("id"))
                if pid is None:
                    continue
                ext = None
                for md in part_el.findall("metadata"):
                    if md.get("key") == "extruder":
                        ext = _int_value(md.get("value"))
                part_config[(oid, pid)] = (
                    part_el.get("subtype") or "normal_part", ext,
                )
    prusa_extruder: dict[int, int] = {}
    runs = _prusa_runs(prusa) if whole and prusa is not None else {}
    named = {
        _int_value(obj.get("id")): md.get("value")
        for obj in (prusa.iter("object") if runs else ()) for md in obj.findall("metadata") if md.get("key") == "name"
    }
    if prusa is not None:
        for obj in prusa.iter("object"):
            if len(obj.findall("volume")) > 1 and not whole:
                return None
            oid = _int_value(obj.get("id"))
            for md in obj.iter("metadata"):
                if md.get("key") == "extruder" and oid is not None:
                    ext = _int_value(md.get("value"))
                    if ext is not None:
                        prusa_extruder.setdefault(oid, ext)

    placement_budget = tp._MAX_RETAINED_ELEMENTS
    entry_budget = tp._MAX_KEPT_MESH_ENTRIES
    placements = entries = parts = 0
    items: list[tuple[Any, list[_CopyVolume]]] = []
    prints = [
        item.get("printable") != "0"
        for item in archive.root.model_el.iterfind(f"{{{tp._CORE_NS}}}build/{{{tp._CORE_NS}}}item")
    ]
    for placed in archive.placements(
        root_transform=root_transform, keep=(lambda n: n >= len(prints) or prints[n]) if whole else None,
    ):
        placements += 1
        if placements > placement_budget:
            logger.info(
                "Plate rewrite refused: more than %d placements",
                placement_budget,
            )
            return None
        if not placed.ancestry:
            items.append((replace(placed, name=(placed.name or named.get(placed.object_id) or "")[:_NAME_CHARS]), []))
        info = archive.mesh(placed)
        if info is None or not items:
            continue
        root = items[-1][0]
        n_vertices = len(info.vertices)
        tri = info.tri_idx
        entries += n_vertices + len(tri)
        if entries > entry_budget:
            logger.info(
                "Plate rewrite refused: more than %d vertices "
                "and triangles across placements", entry_budget,
            )
            return None
        if len(tri) == 0 or (tri < 0).any() or (tri >= n_vertices).any():
            return None
        subtype, part_ext = part_config.get(
            (root.object_id, placed.object_id), ("normal_part", None),
        )
        if subtype != "normal_part" and not (marks and subtype in _MARKS):
            return None
        m = placed.transform
        determinant = (
            m[0] * (m[4] * m[8] - m[5] * m[7])
            - m[1] * (m[3] * m[8] - m[5] * m[6])
            + m[2] * (m[3] * m[7] - m[4] * m[6])
        )
        items[-1][1].append(_CopyVolume(
            placed=placed,
            info=info,
            extruder=(
                part_ext
                or prusa_extruder.get(placed.object_id)
                or object_extruder.get(root.object_id)
                or object_extruder.get(placed.object_id)
                or 1
            ),
            # A mirror turns every triangle inside out.
            flip=determinant < 0,
            name=(placed.name or "")[:_NAME_CHARS],
            kind=subtype,
        ))
        if runs.get(placed.object_id):
            parts += len(runs[placed.object_id])
            if parts > _MAX_PARTS_READ:
                logger.info("Plate rewrite refused: more than %d parts", _MAX_PARTS_READ)
                return None
            cut = _cut_into_volumes(items[-1][1].pop(), runs[placed.object_id])
            if cut is None:
                return None
            items[-1][1].extend(cut)
    roots = [(root.part, root.object_id) for root, _ in items]
    if len(set(roots)) != len(roots) and not whole:
        return None
    return items


def _write_prusa_multipart_copy(input_path: str, out_path: str) -> bool:
    import io

    from kiln import threemf_parser as tp

    with UntrustedZipFile(input_path) as zf:
        items = _plate_build_objects(zf, tp)
        if items is None or not any(len(volumes) > 1 for _, volumes in items):
            return False

        config: list[str] = ['<?xml version="1.0" encoding="UTF-8"?>', "<config>"]
        dropped = {_BAMBU_CONFIG, _PRUSA_CONFIG, "[content_types].xml", "_rels/.rels"}
        with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as out:
            out.writestr("[Content_Types].xml", _CONTENT_TYPES)
            out.writestr("_rels/.rels", _RELS)
            with out.open("3D/3dmodel.model", "w") as raw, io.TextIOWrapper(
                raw, encoding="utf-8", newline="\n",
            ) as model:
                model.write(
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<model unit="millimeter" xml:lang="en-US"'
                    ' xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
                    ' xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06">\n'
                    ' <metadata name="Application">Kiln</metadata>\n'
                    " <resources>\n"
                )
                for k, (root, volumes) in enumerate(items, start=1):
                    obj_name = _xml_escape(root.name or f"Object {k}")
                    model.write(
                        f' <object id="{k}" type="model" name="{obj_name}">\n'
                        "  <mesh>\n   <vertices>\n"
                    )
                    for volume in volumes:
                        xs, ys, zs = tp._transform_columns(
                            volume.placed.transform, volume.info.vertices,
                        )
                        for x, y, z in zip(xs.tolist(), ys.tolist(), zs.tolist(), strict=True):
                            model.write(f'    <vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>\n')
                    model.write("   </vertices>\n   <triangles>\n")
                    config += [
                        f' <object id="{k}" instances_count="1">',
                        f'  <metadata type="object" key="name" value="{obj_name}"/>',
                    ]
                    base = first = 0
                    for volume in volumes:
                        info = volume.info
                        tri = info.tri_idx[:, [0, 2, 1]] if volume.flip else info.tri_idx
                        paint = [info.signatures[i][2] for i in info.tri_sig.tolist()]
                        for (a, b, c), state in zip(
                            (tri + base).tolist(), paint, strict=True,
                        ):
                            mmu = (
                                f' slic3rpe:mmu_segmentation="{_xml_escape(state)}"'
                                if state else ""
                            )
                            model.write(f'    <triangle v1="{a}" v2="{b}" v3="{c}"{mmu}/>\n')
                        last = first + len(tri) - 1
                        volume_name = _xml_escape(volume.name) or obj_name
                        config += [
                            f'  <volume firstid="{first}" lastid="{last}">',
                            f'   <metadata type="volume" key="name" value="{volume_name}"/>',
                            '   <metadata type="volume" key="volume_type" value="ModelPart"/>',
                            f'   <metadata type="volume" key="extruder" value="{volume.extruder}"/>',
                            "  </volume>",
                        ]
                        base += len(info.vertices)
                        first = last + 1
                    model.write("   </triangles>\n  </mesh>\n </object>\n")
                    config.append(" </object>")
                model.write(" </resources>\n <build>\n")
                for k in range(1, len(items) + 1):
                    model.write(
                        f'  <item objectid="{k}" transform="{_translation(0.0, 0.0, 0.0)}"/>\n'
                    )
                model.write(" </build>\n</model>\n")
            config.append("</config>")
            out.writestr("Metadata/Slic3r_PE_model.config", "\n".join(config))
            for member in zf.namelist():
                low = member.lower()
                if (
                    low in dropped
                    or low.endswith((".model", ".model.rels"))
                    or member.endswith("/")
                ):
                    continue
                out.writestr(member, zf.read(member))
    return True


def one_object_copy(
    input_path: str, out_path: str, *, as_kiln_plate: bool = False, marks: bool = False, one_filament: bool = False,
) -> bool:
    """Write *out_path*: *input_path* with every build object joined into ONE
    object of parts, each keeping its place, filament and painting.
    *as_kiln_plate* writes a single-object plate with the source's pictures
    and layer stops and none of another slicer's settings.  *marks* keeps a
    part that cuts or places supports.  *one_filament* states every part on
    the first filament, with no painting.  ``False``, nothing written, with
    fewer than two objects or parts it cannot read; slice the original."""
    try:
        return _write_one_object_copy(
            input_path, out_path, as_kiln_plate=as_kiln_plate, marks=marks, one_filament=one_filament,
        )
    except Exception:  # noqa: BLE001 — the caller slices the original instead
        logger.debug("one-object copy skipped", exc_info=True)
        with contextlib.suppress(OSError):
            if os.path.exists(out_path):
                os.remove(out_path)
        return False


def volumes_stated_copy(input_path: str, out_path: str, *, one_filament: bool = False) -> dict[str, int] | None:
    """Write *out_path*: the 3MF PrusaSlicer saved at *input_path*, with each
    object's parts, filaments, kinds and painting stated and its modifiers
    left out; *one_filament* states every part on the first filament.
    Returns how many volumes were left out, by kind, or ``None``, nothing
    written, when there is nothing to state; slice the original.  Raises
    :class:`PartsNotRead` for a file it cannot read that holds a volume that is not plastic."""
    kinds: list[str | None] = []
    try:
        with UntrustedZipFile(input_path) as zf:
            config = None if _sidecar_root(zf, _BAMBU_CONFIG) is not None else _sidecar_root(zf, _PRUSA_CONFIG)
        if config is None or config is _REFUSED:
            return None
        kinds = [kind for runs in _prusa_runs(config).values() for _, _, kind, _, _ in runs]
        if one_filament and all(kind == "normal_part" for kind in kinds):
            return None
        written = _write_one_object_copy(input_path, out_path, as_kiln_plate=True, apart=True, one_filament=one_filament)
    except Exception:  # noqa: BLE001 — the caller slices the original instead
        logger.debug("volumes not stated for %s", input_path, exc_info=True)
        written = False
        with contextlib.suppress(OSError):
            if os.path.exists(out_path):
                os.remove(out_path)
    if not written:
        if any(kind not in (None, "normal_part") for kind in kinds):
            raise PartsNotRead(input_path)
        return None
    modifiers = kinds.count("modifier_part")
    return {"modifier_part": modifiers} if modifiers else {}


def cuts_a_shape(path: str) -> bool:
    """Whether the 3MF at *path* states a part that cuts a shape out of
    another, so what prints is smaller than its parts."""
    try:
        with UntrustedZipFile(path) as zf:
            config = _sidecar_root(zf, _BAMBU_CONFIG)
        return config not in (None, _REFUSED) and any(p.get("subtype") == "negative_part" for p in config.iter("part"))
    except Exception:  # noqa: BLE001 — a file that cannot be read states nothing
        return False


def plate_parts_readable(input_path: str) -> bool:
    """Whether the 3MF at *input_path* can be read part by part
    (:func:`_plate_build_objects`), so :func:`one_object_copy` can rewrite it."""
    from kiln import threemf_parser as tp

    try:
        with UntrustedZipFile(input_path) as zf:
            items = _plate_build_objects(zf, tp)
    except Exception:  # noqa: BLE001 -- unreadable is not readable
        logger.debug("plate parts not read from %s", input_path, exc_info=True)
        return False
    return bool(items) and any(volumes for _, volumes in items)


def _write_one_object_copy(
    input_path: str, out_path: str, *, as_kiln_plate: bool = False, apart: bool = False,
    one_filament: bool = False, marks: bool = False,
) -> bool:
    """*apart* keeps every build object an object of its own, and its parts
    but the modifiers."""
    import io

    from kiln import threemf_parser as tp

    with UntrustedZipFile(input_path) as zf:
        items = _plate_build_objects(zf, tp, whole=apart, marks=marks)
        if items is None or len(items) < (1 if as_kiln_plate else 2):
            return False
        kept = [(root, [v for v in part_volumes if v.kind != "modifier_part"]) for root, part_volumes in items]
        if apart:
            groups = [(_xml_escape(root.name or f"Object {n}"), own) for n, (root, own) in enumerate(kept, start=1) if own]
        else:
            groups = [("Plate", [volume for _, own in kept for volume in own])]
        # Each object written: its name, its parts placed, and its own id.
        objects: list[tuple[str, list[tuple[_CopyVolume, Any]], int, float, float]] = []
        parts_written = sum(len(own) for _, own in groups)
        if not parts_written:
            return False
        for n, (object_name, own) in enumerate(groups, start=1):
            placed = [(volume, tp._transform_columns(volume.placed.transform, volume.info.vertices)) for volume in own]
            # The object stands where its parts stand: its build transform
            # carries the center of their footprint, and each part's
            # vertices are written relative to that center.
            x_lo = min(float(xs.min()) for _, (xs, _, _) in placed)
            x_hi = max(float(xs.max()) for _, (xs, _, _) in placed)
            y_lo = min(float(ys.min()) for _, (_, ys, _) in placed)
            y_hi = max(float(ys.max()) for _, (_, ys, _) in placed)
            objects.append((object_name, placed, parts_written + n, (x_lo + x_hi) / 2.0, (y_lo + y_hi) / 2.0))

        dropped = {_BAMBU_CONFIG, _PRUSA_CONFIG, "[content_types].xml", "_rels/.rels"}
        with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as out:
            out.writestr("[Content_Types].xml", _CONTENT_TYPES)
            out.writestr("_rels/.rels", _RELS)
            with out.open("3D/3dmodel.model", "w") as raw, io.TextIOWrapper(
                raw, encoding="utf-8", newline="\n",
            ) as model:
                model.write(
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<model unit="millimeter" xml:lang="en-US"'
                    ' xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
                    ' <metadata name="Application">Kiln</metadata>\n'
                    ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
                    " <resources>\n"
                )
                settings = ['<?xml version="1.0" encoding="utf-8"?>', "<config>"]
                build: list[str] = []
                k = 0
                for object_name, placed, object_id, cx, cy in objects:
                    first = k + 1
                    settings += [
                        f'  <object id="{object_id}">',
                        f'    <metadata key="name"     value="{object_name}"/>',
                        f'    <metadata key="extruder" value="{1 if one_filament else placed[0][0].extruder}"/>',
                    ]
                    for volume, (xs, ys, zs) in placed:
                        k += 1
                        info = volume.info
                        xml_name = _xml_escape(volume.name) or f"Part {k}"
                        model.write(
                            f' <object id="{k}" type="model" name="{xml_name}">\n'
                            "  <mesh>\n   <vertices>\n"
                        )
                        for x, y, z in zip((xs - cx).tolist(), (ys - cy).tolist(), zs.tolist(), strict=True):
                            model.write(f'    <vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>\n')
                        model.write("   </vertices>\n   <triangles>\n")
                        tri = info.tri_idx[:, [0, 2, 1]] if volume.flip else info.tri_idx
                        paint = [None if one_filament else info.signatures[i][2] for i in info.tri_sig.tolist()]
                        for (a, b, c), state in zip(tri.tolist(), paint, strict=True):
                            painted = f' paint_color="{_xml_escape(state)}"' if state else ""
                            model.write(f'    <triangle v1="{a}" v2="{b}" v3="{c}"{painted}/>\n')
                        model.write("   </triangles>\n  </mesh>\n </object>\n")
                        settings += [
                            f'    <part id="{k}" subtype="{volume.kind}">',
                            f'      <metadata key="name"     value="{xml_name}"/>',
                            f'      <metadata key="extruder" value="{1 if one_filament else volume.extruder}"/>',
                            "    </part>",
                        ]
                    settings.append("  </object>")
                    model.write(f' <object id="{object_id}" type="model" name="{object_name}">\n  <components>\n')
                    for part in range(first, k + 1):
                        model.write(f'   <component objectid="{part}" transform="{_translation(0.0, 0.0, 0.0)}"/>\n')
                    model.write("  </components>\n </object>\n")
                    build.append(f'  <item objectid="{object_id}" transform="{_translation(cx, cy, 0.0)}"/>\n')
                model.write(f" </resources>\n <build>\n{''.join(build)} </build>\n</model>\n")
            settings.append("</config>")
            out.writestr("Metadata/model_settings.config", "\n".join(settings))
            for member in zf.namelist():
                low = member.lower()
                if low in dropped or low.endswith((".model", ".model.rels")) or member.endswith("/"):
                    continue
                if as_kiln_plate and low == _PER_LAYER_GCODE:
                    stops = _layer_stops_only(zf.read(member))
                    if stops:
                        out.writestr(member, stops)
                    continue
                if as_kiln_plate and not low.endswith((".png", ".jpg", ".jpeg")):
                    continue
                out.writestr(member, zf.read(member))
    return True


#: What a per-layer list holds, read as text: no XML reader is handed the
#: file's own bytes.
_PLATE_ID = re.compile(r'<plate_info\s+id="(\d{1,3})"\s*/>')
_LAYER_ENTRY = re.compile(r"<layer\s+([^<>]*?)/>")
_ENTRY_FIELD = re.compile(r'([a-z_]+)="([^"<>&]*)"')
_LAYER_MODE = re.compile(r'<mode\s+value="(SingleExtruder|MultiAsSingle|MultiExtruder)"\s*/>')
#: The entries a copy keeps, by the slicers' own numbering: a color change,
#: a pause, a change of tool.  An entry that carries G-code of the file's own
#: is not one of them.
_STOP_ENTRY_TYPES = frozenset({"0", "1", "2"})
_STOP_NOTE = re.compile(r"[A-Za-z0-9 .,'()#:+-]{0,40}")
_STOP_COLOR = re.compile(r"(?:#[0-9A-Fa-f]{6,8})?")
#: The most stops one copy keeps, over every plate, and the most plates read.
_MOST_STOPS = 200
_MOST_STOP_PLATES = 64
#: The largest per-layer list read; a longer one is not copied.
_MOST_STOP_LIST_BYTES = 256 * 1024


def _plate_blocks(text: str) -> list[str]:
    """What sits between each plate's opening and closing tag in *text*, in
    order, read in one pass; at most :data:`_MOST_STOP_PLATES`."""
    blocks: list[str] = []
    at = 0
    while len(blocks) < _MOST_STOP_PLATES:
        start = text.find("<plate>", at)
        if start < 0:
            break
        end = text.find("</plate>", start)
        if end < 0:
            break
        blocks.append(text[start + len("<plate>"):end])
        at = end + len("</plate>")
    return blocks


def _layer_stops_only(data: bytes) -> str | None:
    """The per-layer list in *data* rewritten to hold only the pauses, color
    changes and tool changes placed at layer heights: each entry's height,
    kind, extruder, color and a short plain note, in Kiln's own writing.
    G-code an entry carries, and an entry of any other kind, is left out.
    ``None`` when nothing is kept."""
    if len(data) > _MOST_STOP_LIST_BYTES:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    plates: list[str] = []
    kept = 0
    for block in _plate_blocks(text):
        if kept >= _MOST_STOPS:
            break
        plate_id = _PLATE_ID.search(block)
        entries: list[str] = []
        for raw in _LAYER_ENTRY.findall(block):
            fields = dict(_ENTRY_FIELD.findall(raw))
            try:
                top_z = float(fields.get("top_z", ""))
                extruder = int(fields.get("extruder", "1"))
            except ValueError:
                continue
            if fields.get("type") not in _STOP_ENTRY_TYPES or not 0.0 < top_z < 2000.0 or not 1 <= extruder <= 64:
                continue
            color = fields.get("color", "")
            note = fields.get("extra", "")
            entries.append(
                f'<layer top_z="{top_z:g}" type="{fields["type"]}" extruder="{extruder}" '
                f'color="{color if _STOP_COLOR.fullmatch(color) else ""}" '
                f'extra="{note if _STOP_NOTE.fullmatch(note) else ""}" gcode=""/>'
            )
            kept += 1
            if kept >= _MOST_STOPS:
                break
        if not entries:
            continue
        mode = _LAYER_MODE.search(block)
        plates.append("\n".join([
            "<plate>", f'<plate_info id="{plate_id.group(1) if plate_id else 1}"/>', *entries,
            f'<mode value="{mode.group(1) if mode else "SingleExtruder"}"/>', "</plate>",
        ]))
    if not plates:
        return None
    return "\n".join(['<?xml version="1.0" encoding="utf-8"?>', "<custom_gcodes_per_layer>", *plates, "</custom_gcodes_per_layer>", ""])


# ---------------------------------------------------------------------------
# Painted single-object composer
# ---------------------------------------------------------------------------

PAINTED_STATE_MAX = 16


def painted_state_string(state: int) -> str:
    """The slicers' native serialized paint state for a WHOLE triangle."""
    if not 1 <= state <= PAINTED_STATE_MAX:
        raise ValueError(
            f"paint state must be 1..{PAINTED_STATE_MAX} (got {state}): "
            "state 0 is 'unpainted' (omit the attribute), and both slicer "
            "families agree on the wire format only up to state 16"
        )
    if state <= 2:
        return format(state << 2, "X")
    return format(state - 3, "X") + "C"


def compose_painted_3mf(
    triangles: list[tuple[
        tuple[float, float, float],
        tuple[float, float, float],
        tuple[float, float, float],
    ]],
    triangle_colors: list[str | None],
    *,
    output_path: str | None = None,
    name: str = "painted",
    plate_width: float = 256.0,
    plate_depth: float = 256.0,
    printer_id: str | None = None,
    color_only: bool = False,
) -> dict[str, Any]:
    """Compose a 3MF of ONE object whose colors vary per triangle, in the
    middle of the plate.

    *color_only* is the caller's word that the colors ARE the look (a
    picture or regions painted on, not a carved mark's faces): the file then
    says so (:mod:`kiln.color_only`), its first color as the part."""
    if not triangles:
        return {"success": False, "error": "No triangles to compose"}
    if len(triangle_colors) != len(triangles):
        return {
            "success": False,
            "error": (
                f"`triangle_colors` has {len(triangle_colors)} colors for "
                f"{len(triangles)} triangles; it needs one color per triangle."
            ),
        }

    vert_index: dict[tuple[float, float, float], int] = {}
    vertices: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    kept_colors: list[str | None] = []
    degenerate_skipped = 0
    for tri, color in zip(triangles, triangle_colors, strict=True):
        idx = []
        for v in tri:
            key = (float(v[0]), float(v[1]), float(v[2]))
            i = vert_index.get(key)
            if i is None:
                i = len(vertices)
                vert_index[key] = i
                vertices.append(key)
            idx.append(i)
        if len(set(idx)) < 3:
            degenerate_skipped += 1
            continue
        faces.append((idx[0], idx[1], idx[2]))
        kept_colors.append(color)
    if not faces:
        return {"success": False, "error": "Every triangle was degenerate"}

    palette: list[str] = []
    tri_pindex: list[int | None] = []
    for color in kept_colors:
        rgb_hex = _part_rgb_hex(color)
        if rgb_hex is None:
            tri_pindex.append(None)
            continue
        if rgb_hex not in palette:
            palette.append(rgb_hex)
        tri_pindex.append(palette.index(rgb_hex))

    # Place the object in the middle of the plate
    plate_width, plate_depth = _resolve_plate(plate_width, plate_depth, printer_id)
    xs = [v[0] for v in vertices]
    ys = [v[1] for v in vertices]
    zs = [v[2] for v in vertices]
    tx, ty, tz = _middle_translation(
        min(xs), max(xs), min(ys), max(ys), min(zs), plate_width, plate_depth,
    )

    colorgroup_id = 2  # the single object is id 1
    obj_name = _xml_escape(name)
    lines: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<model unit="millimeter" xml:lang="en-US"',
        '  xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"',
        '  xmlns:m="http://schemas.microsoft.com/3dmanufacturing/material/2015/02"',
        '  xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06"',
        '  xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">',
        '  <metadata name="Application">Kiln</metadata>',
        '  <metadata name="BambuStudio:3mfVersion">1</metadata>',
        "  <resources>",
    ]
    if palette:
        lines.append(f'    <m:colorgroup id="{colorgroup_id}">')
        lines += [f'      <m:color color="{c}"/>' for c in palette]
        lines.append("    </m:colorgroup>")
    lines += [
        f'    <object id="1" type="model" name="{obj_name}">',
        "      <mesh>",
        "        <vertices>",
    ]
    for x, y, z in vertices:
        lines.append(f'          <vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>')
    lines += [
        "        </vertices>",
        "        <triangles>",
    ]
    native_paint_truncated = 0
    for (a, b, c), pindex in zip(faces, tri_pindex, strict=True):
        ref = ""
        if pindex is not None:
            ref = f' pid="{colorgroup_id}" p1="{pindex}"'
            if pindex < PAINTED_STATE_MAX:
                state = painted_state_string(pindex + 1)
                ref += (
                    f' slic3rpe:mmu_segmentation="{state}"'
                    f' paint_color="{state}"'
                )
            else:
                native_paint_truncated += 1
        lines.append(f'          <triangle v1="{a}" v2="{b}" v3="{c}"{ref}/>')
    lines += [
        "        </triangles>",
        "      </mesh>",
        "    </object>",
        "  </resources>",
        "  <build>",
        f'    <item objectid="1" transform="1 0 0 0 1 0 0 0 1 '
        f'{tx:.6f} {ty:.6f} {tz:.6f}"/>',
        "  </build>",
        "</model>",
    ]
    model_xml = "\n".join(lines)

    settings = "\n".join([
        '<?xml version="1.0" encoding="utf-8"?>',
        "<config>",
        '  <object id="1">',
        f'    <metadata key="name"     value="{obj_name}"/>',
        "  </object>",
        "</config>",
    ])
    prusa_config = "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<config>",
        ' <object id="1" instances_count="1">',
        f'  <volume firstid="0" lastid="{len(faces) - 1}">',
        f'   <metadata type="volume" key="name" value="{obj_name}"/>',
        "  </volume>",
        f'  <metadata type="object" key="name" value="{obj_name}"/>',
        " </object>",
        "</config>",
    ])

    thumbnail = None
    if len(faces) <= _COLORED_THUMBNAIL_MAX_TRIANGLES:
        try:
            from kiln.threemf_parser import _DEFAULT_COLOR, ColoredTriangle

            colored = [
                ColoredTriangle(
                    v0=tri[0], v1=tri[1], v2=tri[2],
                    color=(
                        _part_rgb(triangle_colors[i]) or _DEFAULT_COLOR
                    ),
                )
                for i, tri in enumerate(triangles)
            ]
            from kiln.colored_renderer import render_colored_mesh

            result = render_colored_mesh(
                colored, width=_THUMBNAIL_SIZE, height=_THUMBNAIL_SIZE,
            )
            with open(result.path, "rb") as fh:
                thumbnail = fh.read()
            with contextlib.suppress(OSError):
                os.remove(result.path)
        except Exception:  # noqa: BLE001 — enrichment, never a compose failure
            logger.debug("painted thumbnail failed", exc_info=True)

    if output_path is None:
        fd, output_path = tempfile.mkstemp(suffix=".3mf", prefix="kiln_painted_")
        os.close(fd)
    try:
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
            zf.writestr("_rels/.rels", _RELS)
            zf.writestr("3D/3dmodel.model", model_xml)
            zf.writestr("Metadata/model_settings.config", settings)
            zf.writestr("Metadata/Slic3r_PE_model.config", prusa_config)
            if thumbnail:
                zf.writestr("Metadata/plate_1.png", thumbnail)
    except Exception as exc:  # noqa: BLE001 — mirror compose_multicolor_3mf
        return {"success": False, "error": f"Kiln couldn't write the 3MF archive: {_plain_words.said(exc)}.", **_plain_words.detail_field(exc)}

    logger.info(
        "compose_painted_3mf: wrote %s (1 object, %d triangles, %d colors)",
        output_path, len(faces), len(palette),
    )
    # Whether the object is closed, as every door reads it (kiln.mesh_closure):
    # said only when measured, and what is wrong said when it is not.
    import numpy as np

    from kiln.mesh_bodies import read_bodies
    from kiln.mesh_closure import surface_closure

    closure = surface_closure(read_bodies(np.asarray(vertices, dtype=np.float64), np.asarray(faces)))
    surface = "one watertight object" if closure.manifold else "one object"
    unclosed = "" if closure.manifold else f"{closure.sentence()}  "
    result: dict[str, Any] = {
        "success": True,
        "output_path": output_path,
        "form": "painted_single_object",
        "colors": palette,
        "total_vertices": len(vertices),
        "total_triangles": len(faces),
        "closure": closure.to_dict(),
        "message": (
            f"Created painted multicolor 3MF: {surface}, "
            f"{len(faces):,} triangles across {len(palette)} colors.  "
            f"{unclosed}"
            "Slicers that support color import (BambuStudio, OrcaSlicer) "
            "will offer to map each color to a filament on open."
            if palette
            else (
                f"Created single-object 3MF with {len(faces):,} triangles "
                "and no color hints."
            )
        ),
    }
    if (tx, ty, tz) != (0.0, 0.0, 0.0):
        result["bed_translation"] = [round(tx, 6), round(ty, 6), round(tz, 6)]
    if degenerate_skipped:
        result["degenerate_skipped"] = degenerate_skipped
    if native_paint_truncated:
        result["native_paint_truncated"] = native_paint_truncated
        result["message"] += (
            f"  {native_paint_truncated:,} triangle(s) use colors beyond "
            f"the {PAINTED_STATE_MAX}-filament native painting limit; they "
            "keep their spec colors but slicers will not auto-paint them."
        )
    if color_only:
        # Numbered as the print step reads the file's colors.
        _say_color_only(result, None)
    return result


def compose_one_surface_3mf(
    parts: list[ColorPart],
    output_path: str | None = None,
    *,
    plate_width: float = 256.0,
    plate_depth: float = 256.0,
    printer_id: str | None = None,
    design_name: str = "",
) -> dict[str, Any]:
    """:func:`compose_multicolor_3mf` for *parts* that are the faces of ONE
    surface, a color to an STL: one object painted in those colors.  Filaments
    are numbered from 1 with none skipped, one color each, at most
    :data:`PAINTED_STATE_MAX`; anything else is refused with what to change."""
    slots: dict[int, str | None] = {}
    for part in parts:
        slots.setdefault(part.extruder, _part_rgb_hex(part.color))
    colors = [slots[slot] for slot in sorted(slots)]
    if len(slots) > PAINTED_STATE_MAX:
        return {"success": False, "error": (
            f"Its {len(slots)} colors are faces of one surface, and at most {PAINTED_STATE_MAX} can be put on one. "
            "Give faces that can print alike the same color."
        )}
    if sorted(slots) != list(range(1, len(slots) + 1)) or None in colors or len(set(colors)) != len(colors):
        return {"success": False, "error": (
            "Its colors are faces of one surface, so each is one filament and the filaments are numbered from 1 "
            "with none skipped. Say which materials share a filament that way, or leave the numbers out."
        )}
    triangles: list[Any] = []
    triangle_colors: list[str | None] = []
    parsed: list[_ParsedPart] = []
    try:
        for part in sorted(parts, key=lambda p: p.extruder):
            vertices, faces = _parse_mesh_file(part.stl_path)
            parsed.append((part, vertices, faces))
            triangles += [(vertices[a], vertices[b], vertices[c]) for a, b, c in faces]
            triangle_colors += [slots[part.extruder]] * len(faces)
    except Exception as exc:  # noqa: BLE001 -- said, as the other composer says it
        return {
            "success": False,
            "error": f"Kiln couldn't read the STL for part {part.said()}: {_plain_words.said(exc)}.",
            **_plain_words.detail_field(exc),
        }
    place_picked = output_path is None
    if output_path is None:
        from kiln.output_paths import new_file_named_for

        output_path = new_file_named_for(design_name or Path(parts[0].stl_path).stem, "kiln_multicolor", ".3mf")
    painted = compose_painted_3mf(
        triangles, triangle_colors, output_path=output_path, name=design_name or "painted",
        plate_width=plate_width, plate_depth=plate_depth, printer_id=printer_id,
    )
    if not painted.get("success"):
        if place_picked:
            with contextlib.suppress(OSError):
                os.unlink(output_path)
        return painted
    from kiln.printers.bed_fit import plate_fit

    width, depth, height, bed_words = plate_bed(
        plate_width, plate_depth, printer_id, several_filaments=len(slots) >= 2,
    )
    tx, ty, tz = painted.get("bed_translation") or (0.0, 0.0, 0.0)
    box = placed_bbox(parts) or {}
    verdict = plate_fit(
        {key: value + {"x": tx, "y": ty, "z": tz}[key[0]] for key, value in box.items()},
        (width, depth, height), bed=bed_words,
    )
    slot_lines = _slot_summary(parsed)
    result: dict[str, Any] = {
        "success": True,
        "output_path": output_path,
        "form": painted["form"],
        "parts": len(parts),
        "objects": 1,
        "colours": len(slots),  # spelling-ok: wire key
        "total_vertices": painted["total_vertices"],
        "total_triangles": painted["total_triangles"],
        "extruder_map": ", ".join(slot_lines),
        "fits_bed": verdict["fits"],
        "bed_fit": verdict,
        "message": (
            f"Created a {len(slots)}-color 3MF ({painted['total_triangles']:,} triangles): {', '.join(slot_lines)}. "
            "The colors are faces of one surface, so it prints as one object painted in them. "
            "Compatible with BambuStudio (AMS), PrusaSlicer (MMU), and Cura."
            + _saved_and_next(output_path, verdict, place_picked=place_picked)
        ),
    }
    if len(slot_lines) > 1:
        result["slicer_note"] = MULTI_EXTRUDER_SLICER_NOTE
    for key in ("bed_translation", "degenerate_skipped"):
        if key in painted:
            result[key] = painted[key]
    return result


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

_PAINT_ATTRIBUTE_MARKERS = (b"paint_color", b"mmu_segmentation")

_TRIANGLE_RE = re.compile(rb"<(?:[A-Za-z_][\w.\-]{0,63}:)?triangle\s")

_SIDECAR_EXTRUDER_RE = re.compile(rb'key="extruder"\s+value="(\d+)"')

#: The 3MF materials extension's namespace: its ``colorgroup`` holds a
#: file's palette.
_MATERIAL_NS_URI = b"http://schemas.microsoft.com/3dmanufacturing/material/2015/02"

#: The namespace PrusaSlicer's 3MF attributes live in (``extruder`` on a
#: build item among them).
_SLIC3RPE_NS_URI = b"http://schemas.slic3r.org/3mf/2017/06"

_NS_PREFIX = rb"[A-Za-z_][\w.\-]{0,63}"

#: Most prefixes read for one namespace: a real file binds one, and a file
#: binding hundreds would only make every later pattern longer.
_MOST_PREFIXES = 8


def namespace_prefixes(raw: bytes, uri: bytes) -> list[bytes]:
    """Every prefix *raw* binds to the namespace *uri* (``b""`` for the
    default namespace), in order.  A prefix is only a name its writer chose:
    ``m:``, ``ns1:`` and a default namespace bound to one address are one
    namespace, so a reader matching names as bytes asks this how to spell
    them."""
    prefixes: list[bytes] = []
    binding = re.compile(
        rb"\bxmlns(?::(" + _NS_PREFIX + rb"))?\s*=\s*[\"']" + re.escape(uri) + rb"[\"']"
    )
    for match in binding.finditer(raw):
        prefix = match.group(1) or b""
        if prefix not in prefixes:
            prefixes.append(prefix)
            if len(prefixes) >= _MOST_PREFIXES:
                break
    return prefixes


def _prefixes_or_conventional(raw: bytes, uri: bytes, conventional: bytes) -> list[bytes]:
    """The prefixes *raw* binds to *uri*; with none bound, the prefix files
    conventionally write it with, which a file that never declares it still
    means (every slicer reads such a file)."""
    return namespace_prefixes(raw, uri) or [conventional]


def _qualified(prefixes: list[bytes], local: bytes) -> bytes:
    """A pattern matching *local* under any of *prefixes*."""
    names = [re.escape(p + b":" + local) if p else re.escape(local) for p in prefixes]
    return b"(?:" + b"|".join(names) + b")"


def _palette_of(raw: bytes) -> tuple[int, list[str]]:
    """``(entries, colors)`` of the materials palette in one model member:
    how many ``color`` entries its color groups hold, and each one's
    ``#RRGGBB`` in file order."""
    prefixes = _prefixes_or_conventional(raw, _MATERIAL_NS_URI, b"m")
    tag = _qualified(prefixes, b"color")
    entries = len(re.findall(rb"<" + tag + rb"\s", raw))
    values = re.findall(
        rb"<" + tag + rb"""\s[^<>]{0,4096}?\bcolor=["'](\#?[0-9A-Fa-f]{6,8})["']""", raw,
    )
    return entries, ["#" + v.decode("ascii").lstrip("#")[:6].upper() for v in values]


def _item_extruders(raw: bytes) -> set[int]:
    """The extruder each build item of one model member names."""
    prefixes = _prefixes_or_conventional(raw, _SLIC3RPE_NS_URI, b"slic3rpe")
    return {
        int(m)
        for m in re.findall(_qualified(prefixes, b"extruder") + rb'="(\d+)"', raw)
    }


_HEX_COLOR_RE = re.compile(r"#?([0-9A-Fa-f]{6})(?:[0-9A-Fa-f]{2})?")


def _hex_list(value: str | None) -> list[str | None]:
    """One ``#RRGGBB`` (or ``None`` for an entry that is no color) per
    entry of a per-filament setting, written ``;``- or ``,``-separated."""
    out: list[str | None] = []
    for word in re.split(r"[;,]", str(value or "")):
        match = _HEX_COLOR_RE.fullmatch(word.strip().strip("\"'"))
        out.append("#" + match.group(1).upper() if match else None)
    return out


def stated_slot_colors(input_path: str) -> list[str | None]:
    """The color a 3MF's own saved settings give each filament slot, in
    slot order, ``None`` for a slot they give none; empty for a file with no
    saved settings.  PrusaSlicer's ``extruder_colour`` wins where it is set,
    then ``filament_colour`` (PrusaSlicer, Bambu Studio, OrcaSlicer).  Never
    raises."""
    try:
        from kiln.file_metadata import slicer_settings

        settings = slicer_settings(input_path)
    except Exception:  # noqa: BLE001 -- a file that cannot be read states no color
        logger.debug("slot colors of %s not read", input_path, exc_info=True)
        return []
    extruder = _hex_list(settings.get("extruder_colour"))  # spelling-ok: slicer key
    filament = _hex_list(settings.get("filament_colour"))  # spelling-ok: slicer key
    slots = max(len(extruder), len(filament)) if (any(extruder) or any(filament)) else 0
    return [
        (extruder[i] if i < len(extruder) else None) or (filament[i] if i < len(filament) else None)
        for i in range(slots)
    ]


#: Where a sliced print archive keeps a plate's G-code (Bambu Studio,
#: OrcaSlicer): an archive holding one is a print file, not a project.
_PLATE_GCODE_RE = re.compile(r"metadata/plate_\d+\.gcode", re.IGNORECASE)


#: What is said of a file nobody sliced that numbers its parts by filament
#: and has no color for them, in the file or kept beside it.
NAMES_NO_COLORS = "it names {count} filaments and no colors, so it is shown in one color"
#: What is said when such a file is drawn in the colors kept for its filaments.
DRAWN_AS_STATED = "each part is drawn in the color stated for the filament that prints it"


@dataclass(frozen=True)
class PrintFileColors:
    """The color each printed part of a sliced print archive is shown in.
    ``colors`` is keyed by part as the stage keys it, and is empty for a file
    that is no print file, prints in one filament, or leaves a part's color
    unstated; ``said`` says so when several filaments are shown in one, or
    are shown in colors stated for them and not by the file."""

    colors: dict[str, tuple[int, int, int]]
    said: str | None = None


def print_file_part_colors(input_path: str) -> PrintFileColors:
    """The filament color each part of the sliced print archive at
    *input_path* prints in, as the file states it.  Only a file whose parts
    print in two or more filaments, each with a stated color, is answered.
    A file nobody sliced, which numbers its parts by filament and states no
    colors, is answered in the colors kept for its filaments
    (:func:`kiln.declared_color.read_several`).  Never raises."""
    try:
        return _print_file_part_colors(input_path)
    except Exception:  # noqa: BLE001 -- a file that cannot be read states no color
        logger.debug("print file colors of %s not read", input_path, exc_info=True)
        return PrintFileColors({})


def _print_file_part_colors(input_path: str) -> PrintFileColors:
    from kiln import threemf_parser as tp
    from kiln.untrusted_zip import open_untrusted_zip

    with open_untrusted_zip(input_path) as zf:
        sliced = any(_PLATE_GCODE_RE.fullmatch(n) for n in zf.namelist())
        # A file nobody sliced is answered only when it states no colors of
        # its own: then the colors kept for its filaments are its colors.
        if not sliced and any(stated_slot_colors(input_path)):
            return PrintFileColors({})
        settings = _sidecar_root(zf, _BAMBU_CONFIG)
        if settings is None or settings is _REFUSED:
            return PrintFileColors({})
        # A slot of 0, or none, is the object's own (a part) or none at all.
        object_slot: dict[int, int] = {}
        part_slot: dict[tuple[int, int], int] = {}
        for obj in settings.iter("object"):
            oid = _int_value(obj.get("id"))
            if oid is None:
                continue
            for md in obj.findall("metadata"):
                slot = _int_value(md.get("value")) if md.get("key") == "extruder" else None
                if slot:
                    object_slot[oid] = slot
            for part_el in obj.findall("part"):
                pid = _int_value(part_el.get("id"))
                for md in part_el.findall("metadata"):
                    slot = _int_value(md.get("value")) if md.get("key") == "extruder" else None
                    if slot and pid is not None:
                        part_slot[(oid, pid)] = slot
        slots = set(object_slot.values()) | set(part_slot.values())
        if len(slots) < 2:
            return PrintFileColors({})
        if sliced:
            stated = stated_slot_colors(input_path)
        else:
            # Colors the file states on its own parts stand, and are drawn
            # from the file.
            own = _filament_evidence(input_path) or {}
            if own.get("slot_colors_by_part") or own.get("palette"):
                return PrintFileColors({})
            from kiln.declared_color import read_several

            stated = list(read_several(input_path))
            if not stated:
                return PrintFileColors({}, said=NAMES_NO_COLORS.format(count=len(slots)))
        unsaid = PrintFileColors(
            {}, said=(
                f"it prints in {len(slots)} filaments, but the file does not say "
                "the color of every part, so it is shown in one color"
            ),
        )
        archive = tp._ModelArchive(zf, [])
        colors: dict[str, tuple[int, int, int]] = {}
        for placed in archive.placements():
            if archive.mesh(placed) is None or not archive.prints(placed):
                continue
            # Object settings name a part by its own id under the object the
            # build places (the convention :meth:`_ModelArchive.prints` reads).
            root_id = placed.ancestry[0][1] if placed.ancestry else placed.object_id
            slot = part_slot.get((root_id, placed.object_id)) or object_slot.get(root_id)
            hex_color = stated[slot - 1] if slot and 1 <= slot <= len(stated) else None
            rgb = tp._parse_hex_color(hex_color, fallback=None)
            if rgb is None or colors.get(placed.key, rgb) != rgb:
                return unsaid
            colors[placed.key] = rgb
        if colors and not sliced:
            return PrintFileColors(colors, said=DRAWN_AS_STATED)
        return PrintFileColors(colors) if colors else unsaid


def print_file_colors_sentence(input_path: str) -> str | None:
    """What a picture of the print file at *input_path* says about its
    colors: each part in its filament's color, or why it is in one color.
    ``None`` for a file that prints in one filament or is not a print file."""
    printed = print_file_part_colors(input_path)
    if printed.colors:
        return printed.said or "each part is drawn in the color of the filament that prints it"
    return printed.said


#: Most triangles of one object read for its color: enough to tell its main
#: color, and a bound on the scan for a very large mesh.
_OBJECT_TRIANGLES_READ = 50_000

_CORE = rb"(?:" + _NS_PREFIX + rb":)?"
_OBJECT_OPEN_RE = re.compile(rb"<" + _CORE + rb"object\b([^<>]{0,4096})>")
_TRIANGLE_RE = re.compile(rb"<" + _CORE + rb"triangle\b([^<>]{0,4096})>")
_COMPONENT_RE = re.compile(rb"<" + _CORE + rb"""component\b[^<>]{0,4096}\bobjectid=["'](\d+)["']""")
_BASEMATERIALS_OPEN_RE = re.compile(rb"<(" + _CORE + rb"basematerials)\b([^<>]{0,4096})>")
_BASE_COLOR_RE = re.compile(rb"""<""" + _CORE + rb"""base\b[^<>]{0,4096}\bdisplaycolor=["'](\#?[0-9A-Fa-f]{6,8})["']""")
_ATTR_ID_RE = re.compile(rb"""(?:^|\s)id=["'](\d+)["']""")
_ATTR_PID_RE = re.compile(rb"""\bpid=["'](\d+)["']""")
_ATTR_P1_RE = re.compile(rb"""\bp1=["'](\d+)["']""")
_ATTR_PINDEX_RE = re.compile(rb"""\bpindex=["'](\d+)["']""")
_SETTINGS_OBJECT_OPEN_RE = re.compile(rb"<(object)\b([^<>]{0,4096})>")
_SETTINGS_PART_OPEN_RE = re.compile(rb"<(part)\b([^<>]{0,4096})>")
_BUILD_ITEM_RE = re.compile(rb"<" + _CORE + rb"item\b([^<>]{0,4096})>")


def _elements(raw: bytes, opening: re.Pattern[bytes]) -> list[tuple[int | None, bytes]]:
    """``(id, body)`` of each element *opening* finds in *raw*: its ``id``
    attribute and the bytes up to its own closing tag.  *opening* captures
    the element's name as written and then its attributes.  One pass: each
    closing tag is looked for once, from its opening, and an element left
    unclosed ends the scan."""
    found: list[tuple[int | None, bytes]] = []
    at = 0
    while True:
        opened = opening.search(raw, at)
        if opened is None:
            return found
        if opened.group(0).endswith(b"/>"):
            at = opened.end()
            continue
        close = raw.find(b"</" + opened.group(1) + b">", opened.end())
        if close < 0:
            return found
        own_id = _ATTR_ID_RE.search(opened.group(2))
        found.append((int(own_id.group(1)) if own_id else None, raw[opened.end():close]))
        at = close


def _hex6(value: bytes) -> str:
    return "#" + value.decode("ascii").lstrip("#")[:6].upper()


def _color_groups(raw: bytes) -> dict[int, list[str]]:
    """Every group of colors one model member defines, by its id: the
    materials extension's color groups and the core base materials."""
    groups: dict[int, list[str]] = {}
    prefixes = _prefixes_or_conventional(raw, _MATERIAL_NS_URI, b"m")
    if prefixes:
        group = re.compile(rb"<(" + _qualified(prefixes, b"colorgroup") + rb")\b([^<>]{0,4096})>")
        color = re.compile(
            rb"<" + _qualified(prefixes, b"color") + rb"""\s[^<>]{0,4096}?\bcolor=["'](\#?[0-9A-Fa-f]{6,8})["']"""
        )
        for gid, body in _elements(raw, group):
            if gid is not None:
                groups[gid] = [_hex6(v) for v in color.findall(body)]
    for gid, body in _elements(raw, _BASEMATERIALS_OPEN_RE):
        if gid is not None:
            groups[gid] = [_hex6(v) for v in _BASE_COLOR_RE.findall(body)]
    return groups


def _object_colors(raw: bytes) -> tuple[dict[int, dict[str, int]], dict[int, list[int]]]:
    """``(colors, components)`` of one model member: per object id, how many
    of its triangles (up to :data:`_OBJECT_TRIANGLES_READ`) carry each color;
    and per object id, the objects it places as components."""
    groups = _color_groups(raw)
    colors: dict[int, dict[str, int]] = {}
    components: dict[int, list[int]] = {}
    opens = list(_OBJECT_OPEN_RE.finditer(raw))
    for i, opened in enumerate(opens):
        own_id = _ATTR_ID_RE.search(opened.group(1))
        if own_id is None:
            continue
        oid = int(own_id.group(1))
        body = raw[opened.end(): opens[i + 1].start() if i + 1 < len(opens) else len(raw)]
        parts = [int(m) for m in _COMPONENT_RE.findall(body)]
        if parts:
            components[oid] = parts
        default_pid = _ATTR_PID_RE.search(opened.group(1))
        default_index = _ATTR_PINDEX_RE.search(opened.group(1))
        counts: dict[str, int] = {}
        for n, triangle in enumerate(_TRIANGLE_RE.finditer(body)):
            if n >= _OBJECT_TRIANGLES_READ:
                break
            attrs = triangle.group(1)
            pid = _ATTR_PID_RE.search(attrs) or default_pid
            index = _ATTR_P1_RE.search(attrs) or (default_index if pid is default_pid else None)
            if pid is None or index is None:
                continue
            group = groups.get(int(pid.group(1))) or []
            k = int(index.group(1))
            if k < len(group):
                counts[group[k]] = counts.get(group[k], 0) + 1
        if counts:
            colors[oid] = counts
    return colors, components


def _item_slots(raw: bytes) -> dict[int, int]:
    """The filament slot each build item of one model member names, by the
    id of the object it places."""
    prefixes = _prefixes_or_conventional(raw, _SLIC3RPE_NS_URI, b"slic3rpe")
    extruder = re.compile(_qualified(prefixes, b"extruder") + rb"""=["'](\d+)["']""")
    slots: dict[int, int] = {}
    for item in _BUILD_ITEM_RE.finditer(raw):
        target = re.search(rb"""\bobjectid=["'](\d+)["']""", item.group(1))
        named = extruder.search(item.group(1))
        if target is not None and named is not None:
            slots.setdefault(int(target.group(1)), int(named.group(1)))
    return slots


def _object_slots(settings_raw: bytes) -> dict[int, int]:
    """The filament slot each object id is assigned in the file's object
    settings (``Metadata/model_settings.config``): a part's own setting
    first, then its object's."""
    slots: dict[int, int] = {}
    for oid, body in _elements(settings_raw, _SETTINGS_OBJECT_OPEN_RE):
        first_part = body.find(b"<part")
        own = _SIDECAR_EXTRUDER_RE.search(body[: first_part if first_part >= 0 else len(body)])
        if oid is not None and own is not None:
            slots.setdefault(oid, int(own.group(1)))
        for pid, part in _elements(body, _SETTINGS_PART_OPEN_RE):
            stated = _SIDECAR_EXTRUDER_RE.search(part) or own
            if pid is not None and stated is not None:
                slots.setdefault(pid, int(stated.group(1)))
    return slots


_SETTINGS_COLOR_RE = re.compile(rb"""key=["']color["']\s+value=["']\#?([0-9A-Fa-f]{6})(?:[0-9A-Fa-f]{2})?["']""")


def _settings_colors(settings_raw: bytes) -> dict[int, str]:
    """The color the file's object settings give each object or part id
    (``<metadata key="color">``, written by Kiln and by Bambu Studio)."""
    colors: dict[int, str] = {}
    for oid, body in _elements(settings_raw, _SETTINGS_OBJECT_OPEN_RE):
        first_part = body.find(b"<part")
        own = _SETTINGS_COLOR_RE.search(body[: first_part if first_part >= 0 else len(body)])
        if oid is not None and own is not None:
            colors.setdefault(oid, "#" + own.group(1).decode("ascii").upper())
        for pid, part in _elements(body, _SETTINGS_PART_OPEN_RE):
            stated = _SETTINGS_COLOR_RE.search(part) or own
            if pid is not None and stated is not None:
                colors.setdefault(pid, "#" + stated.group(1).decode("ascii").upper())
    return colors


def _model_slot_colors(
    slots: dict[int, int],
    members: list[tuple[dict[int, dict[str, int]], dict[int, list[int]]]],
    settings_colors: dict[int, str] | None = None,
) -> dict[int, str]:
    """Per filament slot, the color the file's own geometry gives it: the
    color most triangles of the objects on that slot carry.  *slots* maps
    object ids to slots; *members* is :func:`_object_colors` of each model
    member.  A component with no slot of its own is on the slot of the
    object placing it."""
    per_slot: dict[int, dict[str, int]] = {}
    for colors, components in members:
        placed = dict(slots)
        for parent, children in components.items():
            for child in children:
                if parent in slots:
                    placed.setdefault(child, slots[parent])
        for oid, counts in colors.items():
            slot = placed.get(oid)
            if slot is None:
                continue
            tally = per_slot.setdefault(slot, {})
            for color, count in counts.items():
                tally[color] = tally.get(color, 0) + count
    by_settings: dict[int, dict[str, int]] = {}
    for oid, color in (settings_colors or {}).items():
        slot = slots.get(oid)
        if slot is not None:
            tally = by_settings.setdefault(slot, {})
            tally[color] = tally.get(color, 0) + 1
    for slot, tally in by_settings.items():
        if not per_slot.get(slot):
            per_slot[slot] = tally
    return {slot: max(tally, key=lambda c: tally[c]) for slot, tally in per_slot.items() if tally}


_SIDECAR_CONFIG_NAMES = frozenset({
    "metadata/model_settings.config",
    "metadata/slic3r_pe_model.config",
})

# : Most filament slots a detected file is reported as needing
_MAX_FILAMENT_SLOTS = PAINTED_STATE_MAX


def detect_3mf_multicolor(input_path: str) -> dict[str, Any] | None:
    """Cheap structural scan: does this 3MF ask for more than one filament?"""
    return _filament_evidence(input_path)


def one_filament_color(input_path: str) -> str | None:
    """The ``#RRGGBB`` a 3MF printed in one filament states for it, or
    ``None`` when it states none.  Never raises."""
    evidence = _filament_evidence(input_path, one_filament=True)
    if evidence is None:
        return None
    slot = min(evidence.get("filament_numbers") or [1])
    colors = multicolor_filament_colors(evidence, max(slot, 1))
    return colors[-1] if colors else None


def _filament_evidence(input_path: str, *, one_filament: bool = False) -> dict[str, Any] | None:
    """What a 3MF says of its filaments; ``None`` for a file of one filament
    unless *one_filament* asks for that too."""
    try:
        from kiln.threemf_parser import _decode_paint_states

        extruders: set[int] = set()
        paint_attribute: str | None = None
        paint_states: set[int] = set()
        some_unpainted = False
        palette: list[str] = []
        palette_colors = 0
        object_slots: dict[int, int] = {}
        settings_colors: dict[int, str] = {}
        item_slots: dict[int, int] = {}
        member_colors: list[tuple[dict[int, dict[str, int]], dict[int, list[int]]]] = []
        with UntrustedZipFile(input_path) as zf:
            for member in zf.namelist():
                low = member.lower()
                if low in _SIDECAR_CONFIG_NAMES:
                    raw = zf.read(member)
                    extruders.update(
                        int(m) for m in _SIDECAR_EXTRUDER_RE.findall(raw)
                    )
                    if low == "metadata/model_settings.config":
                        object_slots = _object_slots(raw)
                        settings_colors = _settings_colors(raw)
                elif low.endswith(".model"):
                    raw = zf.read(member)
                    extruders.update(_item_extruders(raw))
                    for oid, slot in _item_slots(raw).items():
                        item_slots.setdefault(oid, slot)
                    member_colors.append(_object_colors(raw))
                    triangles = len(_TRIANGLE_RE.findall(raw))
                    painted = 0
                    for marker in _PAINT_ATTRIBUTE_MARKERS:
                        found = re.findall(marker + b'="([^"]*)"', raw)
                        values = set(found)
                        values.discard(b"")
                        if not values:
                            continue
                        for value in values:
                            decoded = _decode_paint_states(
                                value.decode("ascii", errors="replace")
                            )
                            if decoded is None:
                                continue  # malformed string = no evidence
                            paint_states.update(decoded[0])
                        if paint_states:
                            paint_attribute = marker.decode()
                        painted = sum(1 for value in found if value)
                        break
                    some_unpainted = some_unpainted or painted < triangles
                    entries, palette_values = _palette_of(raw)
                    palette_colors = max(palette_colors, entries)
                    if len(palette_values) > len(palette):
                        palette = palette_values

        # A face with no paint prints in its part's own filament: the first,
        # where the file names none.
        body = (extruders or {1}) if some_unpainted or 0 in paint_states else set()
        paint_filaments = len({state for state in paint_states if state > 0} | body)

        evidence: dict[str, Any] = {}
        if len(extruders) >= 2:
            evidence["extruders"] = sorted(extruders)
        if paint_attribute is not None and paint_filaments >= 2:
            evidence["paint_attribute"] = paint_attribute
            evidence["paint_filaments"] = paint_filaments
        if palette_colors >= 2:
            evidence["palette_colors"] = palette_colors
        if not evidence and not one_filament:
            return None

        if palette:
            evidence["palette"] = palette
        by_geometry = _model_slot_colors({**item_slots, **object_slots}, member_colors, settings_colors)
        if by_geometry:
            evidence["slot_colors_by_part"] = {str(k): v for k, v in sorted(by_geometry.items())}
        stated = stated_slot_colors(input_path)
        if not any(stated) and not by_geometry and not palette:
            from kiln.declared_color import read_several

            stated = list(read_several(input_path))
        if any(stated):
            evidence["slot_colors"] = stated
        slots = max(
            max(extruders, default=0),
            max(paint_states, default=0),
            1 if 0 in paint_states else 0,
            palette_colors,
        )
        evidence["filament_slots_needed"] = min(slots, _MAX_FILAMENT_SLOTS)
        # The filaments the parts and the painting print in, counted once each.
        used = extruders | {state for state in paint_states if state > 0} | (body if paint_states else set())
        if one_filament:
            evidence["filament_numbers"] = sorted(used)
        elif len(used) >= 2:
            evidence["filaments_used"] = len(used)
            evidence["filament_numbers"] = sorted(used)
        return evidence
    except Exception:  # noqa: BLE001 — advisory only, never break slicing
        return None


#: Where a slot's color came from (:func:`slot_colors`).
FROM_FILE, FROM_LOADED, NOT_STATED = "file", "loaded", "not_stated"


def multicolor_filament_colors(evidence: dict[str, Any], slots: int) -> list[str | None]:
    """The color the file states for each filament slot, ``None`` for a slot
    it states none for.  In this order: the file's own saved settings for
    the slot; the color of the parts the file puts on the slot; an entry of
    the file's palette no part claims, in palette order."""
    stated = list(evidence.get("slot_colors") or [])
    by_part = {int(k): v for k, v in dict(evidence.get("slot_colors_by_part") or {}).items() if v}
    palette = [c for c in (evidence.get("palette") or []) if c]
    unclaimed = [c for c in palette if c not in by_part.values()] if by_part else palette
    colors: list[str | None] = []
    for i in range(max(slots, 0)):
        if i < len(stated) and stated[i]:
            colors.append(stated[i])
        elif by_part.get(i + 1):
            colors.append(by_part[i + 1])
        elif not by_part and i < len(palette):
            colors.append(palette[i])
        elif by_part and unclaimed:
            colors.append(unclaimed.pop(0))
        else:
            colors.append(None)
    return colors


def slot_colors(evidence: dict[str, Any], slots: int) -> list[tuple[str | None, str]]:
    """``(color, where it came from)`` per filament slot: the file's color
    (:data:`FROM_FILE`); else what the printer has loaded in that slot, when
    the slice was told (``evidence["loaded_colors"]``, :data:`FROM_LOADED`);
    else ``None`` and :data:`NOT_STATED`.  Never a color nobody stated.
    ``evidence["loaded_colors"]`` may be a reading to make only when a slot
    needs it (a callable)."""
    stated = multicolor_filament_colors(evidence, slots)
    loaded: list[str | None] = []
    if not all(stated):
        found = evidence.get("loaded_colors")
        if callable(found):
            found = found()
        loaded = list(found or [])
    out: list[tuple[str | None, str]] = []
    for i, color in enumerate(stated):
        if color:
            out.append((color, FROM_FILE))
        elif i < len(loaded) and loaded[i]:
            out.append((loaded[i], FROM_LOADED))
        else:
            out.append((None, NOT_STATED))
    return out


def color_swap_facts(input_path: str) -> dict[str, Any] | None:
    """Per filament slot of a 3MF of several filaments: its stated color (or
    ``None``) and its pieces (place in the build, Z range, plate box in mm),
    with the file's height; a file painted face by face says ``painted`` and
    lists no pieces.  ``None`` for one filament, or a file not read within
    the reader's limits.  Never raises."""
    try:
        evidence = detect_3mf_multicolor(input_path)
        if evidence is None:
            return None
        slots = int(evidence.get("filament_slots_needed") or 0)
        if slots < 2:
            return None
        from kiln import threemf_parser as tp

        with UntrustedZipFile(input_path) as zf:
            items = _plate_build_objects(zf, tp)
        if not items:
            return None
        painted = "paint_attribute" in evidence
        pieces: dict[int, list[dict[str, Any]]] = {}
        top = 0.0
        for number, (_root, volumes) in enumerate(items, start=1):
            by_slot: dict[int, list[float]] = {}
            for volume in volumes:
                xs, ys, zs = tp._transform_columns(volume.placed.transform, volume.info.vertices)
                if not len(zs):
                    continue
                box = [float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max()),
                       float(zs.min()), float(zs.max())]
                top = max(top, box[5])
                held = by_slot.get(volume.extruder)
                by_slot[volume.extruder] = box if held is None else [
                    min(held[0], box[0]), min(held[1], box[1]), max(held[2], box[2]),
                    max(held[3], box[3]), min(held[4], box[4]), max(held[5], box[5]),
                ]
            for slot, box in by_slot.items():
                pieces.setdefault(slot, []).append({
                    "object": str(number),
                    "z_mm": [round(box[4], 3), round(box[5], 3)],
                    "box_mm": [round(box[0], 3), round(box[1], 3), round(box[2], 3), round(box[3], 3)],
                })
        if top <= 0:
            return None
        colors = multicolor_filament_colors(evidence, slots)
        return {
            "height_mm": round(top, 3),
            "painted": painted,
            "filaments": [
                {
                    "slot": slot,
                    "color": colors[slot - 1] if slot - 1 < len(colors) else None,
                    "pieces": [] if painted else pieces.get(slot, []),
                }
                for slot in range(1, slots + 1)
            ],
        }
    except Exception:  # noqa: BLE001 -- a file that cannot be read says nothing
        logger.debug("color swap facts not read from %s", input_path, exc_info=True)
        return None
