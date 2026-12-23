"""The part a sliced file prints, as a solid drawn from its own printed lines.

A sliced file holds lines, not a model.  The outer walls it labels say what
the part is on every layer, so the part can be shown as the solid it will be:
each layer's outline, as tall as the layer, closed on top and underneath
wherever nothing covers it.  Layers that say the same thing are one step.

    solid_of("part.gcode") -> PrintedSolid(parts=[...], layers=..., ...)

What is not drawn: infill, supports, the skirt, the brim and a prime tower.
A file whose lines are not labelled, or that is too large to draw closely,
gives ``None`` and the caller draws the lines themselves.  Never raises.
"""

from __future__ import annotations

import logging
import math
import os
import re
import struct
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

#: The most triangles a solid is drawn with; past it the part is drawn in
#: less detail (:data:`_DETAIL`).
MAX_TRIANGLES = 150_000
#: How the part is drawn, finest first: how closely its outlines follow the
#: printed lines, and how tall a step is drawn where the outline only leans,
#: both in millimeters.  A ledge is a step of its own at any of them.
_DETAIL = (
    (0.04, 0.0), (0.06, 0.15), (0.08, 0.2), (0.08, 0.3), (0.1, 0.45), (0.12, 0.7), (0.15, 1.0), (0.2, 1.6),
)
#: Two layers further apart than this are a ledge, not a lean.
_LEDGE_MM = 1.0

#: A line's width when the file states none.
_LINE_MM = 0.42

_OUTER, _INNER, _OVERHANG, _FILL, _OTHER = range(5)
_LABEL = re.compile(r"^;\s*(?:FEATURE|TYPE)\s*:\s*(.+?)\s*$", re.IGNORECASE)
_WIDTH = re.compile(r"^;\s*(?:LINE_)?WIDTH\s*:\s*([\d.]+)", re.IGNORECASE)
_LAYER_Z = re.compile(r"^;\s*(?:Z|Z_HEIGHT)\s*:\s*([\d.]+)", re.IGNORECASE)
_LAYER = re.compile(r"^;\s*(?:LAYER_CHANGE|CHANGE_LAYER|LAYER\s*:\s*-?\d+)\b", re.IGNORECASE)
_MOVE = re.compile(r"G0*([0123])(?![\d.])")
_WORD = re.compile(r"([XYZEIJR])\s*([-+]?\d*\.?\d+)")


def _kind(label: str) -> int:
    said = label.lower().replace("_", " ").replace("-", " ")
    if "support" in said or "tower" in said or "skirt" in said or "brim" in said:
        return _OTHER
    if "overhang" in said:
        return _OVERHANG
    if "outer" in said or "external" in said:
        return _OUTER
    if "inner" in said or "perimeter" in said or "wall" in said:
        return _INNER
    if any(word in said for word in ("infill", "surface", "skin", "bridge", "fill", "solid")):
        return _FILL
    return _OTHER


@dataclass
class _Layer:
    """What one layer prints, by tool: outer-wall runs, runs only an overhang
    label names, and whether anything fills it."""

    z: float
    outer: dict[int, list[tuple[list[tuple[float, float]], float]]] = field(default_factory=dict)
    unsure: dict[int, list[tuple[list[tuple[float, float]], float]]] = field(default_factory=dict)
    outer_mm: float = 0.0
    inner_mm: float = 0.0
    filled: bool = False


@dataclass(frozen=True)
class PrintedSolid:
    """The solid: per tool ``(tool, triangles)`` with triangles an
    ``(N, 3, 3)`` array in the file's own coordinates."""

    parts: list[tuple[int, Any]]
    #: Layers the file prints the part in.
    layers: int
    #: How closely the outlines follow the file, in millimeters.
    closeness_mm: float

    @property
    def triangles(self) -> int:
        return sum(len(t) for _tool, t in self.parts)

    def bounds(self) -> tuple[list[float], list[float]]:
        import numpy as np

        pts = np.concatenate([t.reshape(-1, 3) for _tool, t in self.parts])
        return pts.min(axis=0).tolist(), pts.max(axis=0).tolist()


def _arc_points(
    x0: float, y0: float, x1: float, y1: float, words: dict[str, float], clockwise: bool,
) -> list[tuple[float, float]]:
    """The points of an arc move after its start, within a few hundredths of
    a millimeter of it; its end alone when the move names no center."""
    if "I" not in words and "J" not in words:
        return [(x1, y1)]
    cx, cy = x0 + words.get("I", 0.0), y0 + words.get("J", 0.0)
    radius = math.hypot(x0 - cx, y0 - cy)
    if radius < 1e-6:
        return [(x1, y1)]
    a0, a1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
    sweep = (a0 - a1) if clockwise else (a1 - a0)
    sweep %= 2 * math.pi
    if sweep < 1e-9:
        sweep = 2 * math.pi
    per = 2 * math.acos(max(-1.0, 1 - 0.02 / max(radius, 0.02)))
    steps = max(1, math.ceil(sweep / max(per, 0.02)))
    way = -1.0 if clockwise else 1.0
    out = [
        (cx + radius * math.cos(a0 + way * sweep * i / steps), cy + radius * math.sin(a0 + way * sweep * i / steps))
        for i in range(1, steps)
    ]
    out.append((x1, y1))
    return out


def _read(text_path: str) -> list[_Layer]:
    """Every layer's labelled outline, in file coordinates, bottom up."""
    layers: dict[float, _Layer] = {}
    marked = False
    layer: _Layer | None = None
    pending_z: float | None = None
    x = y = z = e = 0.0
    relative = relative_e = False
    kind, width, tool = _OTHER, _LINE_MM, 0
    run: list[tuple[float, float]] = []
    run_kind = _OVERHANG

    def close_run() -> None:
        nonlocal run, run_kind
        if layer is not None and len(run) >= 3:
            if run_kind == _OUTER:
                layer.outer.setdefault(tool, []).append((run, width))
            elif run_kind == _OVERHANG:
                layer.unsure.setdefault(tool, []).append((run, width))
        run, run_kind = [], _OVERHANG

    with open(text_path, encoding="utf-8", errors="ignore") as fh:
        for raw in fh:
            first = raw[:1]
            if first == ";":
                found = _LABEL.match(raw)
                if found:
                    now = _kind(found.group(1))
                    if now != kind and not (run and _OVERHANG in (now, kind) and now not in (_FILL, _OTHER)):
                        close_run()
                    kind = now
                    continue
                if _LAYER.match(raw):
                    close_run()
                    marked, layer, pending_z = True, None, None
                    continue
                found = _LAYER_Z.match(raw)
                if found and marked and layer is None:
                    pending_z = float(found.group(1))
                    continue
                found = _WIDTH.match(raw)
                if found:
                    said = float(found.group(1))
                    if 0.05 < said < 3.0 and not run:
                        width = said
                continue
            line = raw.lstrip()
            if not line:
                continue
            if line[0] == "T" and line[1:2].isdigit():
                number = int(re.match(r"T(\d+)", line).group(1))  # type: ignore[union-attr]
                if number < 100 and number != tool:
                    close_run()
                    tool = number
                continue
            move = _MOVE.match(line)
            if not move:
                if line.startswith(("G90", "G91")):
                    relative = line[2] == "1"
                elif line.startswith(("M82", "M83")):
                    relative_e = line[2] == "3"
                elif line.startswith("G92"):
                    words = dict(_WORD.findall(line.split(";", 1)[0]))
                    if "E" in words:
                        e = float(words["E"])
                elif line.startswith("G20"):
                    raise ValueError("an inch file")
                continue
            words = {k: float(v) for k, v in _WORD.findall(line.split(";", 1)[0])}
            x0, y0 = x, y
            if relative:
                x, y, z = x + words.get("X", 0.0), y + words.get("Y", 0.0), z + words.get("Z", 0.0)
            else:
                x, y, z = words.get("X", x), words.get("Y", y), words.get("Z", z)
            laid = 0.0
            if "E" in words:
                laid = words["E"] if relative_e else words["E"] - e
                e = words["E"] if not relative_e else e
            moved = x != x0 or y != y0 or "I" in words or "J" in words
            if laid <= 0 or not moved:
                if moved or laid < 0:
                    close_run()
                continue
            if kind == _OTHER:
                close_run()
                continue
            if layer is None or (not marked and abs(layer.z - z) > 0.005):
                close_run()
                key = round(pending_z if pending_z is not None else z, 3)
                layer = layers.setdefault(key, _Layer(z=key))
                pending_z = None
            if kind == _FILL:
                layer.filled = True
                continue
            length = math.hypot(x - x0, y - y0)
            if kind == _INNER:
                layer.inner_mm += length
            elif kind == _OUTER:
                layer.outer_mm += length
            if not run:
                run = [(x0, y0)]
                run_kind = kind
            elif kind != _OVERHANG:
                run_kind = kind
            if move.group(1) in "23":
                run.extend(_arc_points(x0, y0, x, y, words, move.group(1) == "2"))
            else:
                run.append((x, y))
        close_run()
    return [layers[k] for k in sorted(layers) if layers[k].outer or layers[k].unsure]


def _loop(run: list[tuple[float, float]], width: float) -> list[tuple[float, float]] | None:
    """*run* as a closed outline, cut where it first comes back to its start
    (a seam that overlaps itself), or ``None`` for a wall that never does."""
    sx, sy = run[0]
    total = 0.0
    lengths = [0.0]
    for (ax, ay), (bx, by) in zip(run, run[1:], strict=False):
        total += math.hypot(bx - ax, by - ay)
        lengths.append(total)
    near = max(1.6 * width, 0.8)
    if total < 3 * near:
        return run if math.hypot(run[-1][0] - sx, run[-1][1] - sy) <= near else None
    best = None
    for i in range(len(run) - 1, 0, -1):
        if lengths[i] < total * 0.5:
            break
        gap = math.hypot(run[i][0] - sx, run[i][1] - sy)
        if best is None or gap < best[0]:
            best = (gap, i)
    if best is None or best[0] > near:
        return None
    return run[: best[1] + 1]


def _stroke(mf: Any, run: list[tuple[float, float]], width: float) -> Any:
    """An open wall as the strip of plastic it is."""
    half = width / 2
    strips = []
    for (ax, ay), (bx, by) in zip(run, run[1:], strict=False):
        length = math.hypot(bx - ax, by - ay)
        if length < 1e-6:
            continue
        ux, uy = (bx - ax) / length * half, (by - ay) / length * half
        strips.append(mf.CrossSection([[
            (ax - ux + uy, ay - uy - ux), (bx + ux + uy, by + uy - ux),
            (bx + ux - uy, by + uy + ux), (ax - ux - uy, ay - uy + ux),
        ]]))
    return mf.CrossSection.batch_boolean(strips, mf.OpType.Add) if strips else mf.CrossSection()


def _region(mf: Any, layer: _Layer, tool: int, closeness: float) -> Any:
    """What *tool* covers of *layer*, as a flat shape."""
    loops: list[list[tuple[float, float]]] = []
    strips = []
    widths = []
    for run, width in layer.outer.get(tool, []):
        loop = _loop(run, width)
        widths.append(width)
        if loop is not None:
            loops.append(loop)
        else:
            strips.append(_stroke(mf, run, width))
    width = sorted(widths)[len(widths) // 2] if widths else _LINE_MM
    shape = _outline(mf, loops)
    for run, run_width in layer.unsure.get(tool, []):
        loop = _loop(run, run_width)
        if loop is None:
            continue
        # A loop that is overhang all the way round: an outline of its own,
        # unless it only follows one already drawn from the inside.
        other = _outline(mf, [loop])
        beyond = (other - shape).area()
        if beyond < 0.2 * other.area():
            ring = shape - other
            if ring.offset(-0.8 * run_width).is_empty():
                continue
        shape = (shape - other) + (other - shape)
    if not shape.is_empty():
        shape = shape.offset(width / 2, mf.JoinType.Miter, 2.0)
        if not layer.filled:
            # Nothing fills it: hollow past its walls, where that leaves more
            # room than the walls themselves close.
            walls = 1 + (math.ceil(layer.inner_mm / layer.outer_mm) if layer.outer_mm else 0)
            room = shape.offset(-((walls + 1) * width), mf.JoinType.Miter, 2.0)
            if not room.is_empty():
                shape = shape - room.offset(width, mf.JoinType.Miter, 2.0)
    for strip in strips:
        shape = shape + strip
    return shape.simplify(closeness)


def _outline(mf: Any, loops: list[Any]) -> Any:
    """*loops* as one outline, a loop inside another being a hole in it, by
    the name this version of the library gives that."""
    if not loops:
        return mf.CrossSection()
    named = getattr(mf.CrossSection, "even_odd", None)
    return named(loops) if named is not None else mf.CrossSection(loops, mf.FillRule.EvenOdd)


def _same(a: Any, b: Any, closeness: float) -> bool:
    """Whether two layers say the same thing, within *closeness*."""
    if a.is_empty() or b.is_empty():
        return a.is_empty() and b.is_empty()
    if any(abs(p - q) > 1.5 * closeness for p, q in zip(a.bounds(), b.bounds(), strict=True)):
        return False
    return (a - b).offset(-closeness / 2).is_empty() and (b - a).offset(-closeness / 2).is_empty()


#: Two outlines of one wall differ by less than this, in millimeters.
_HAIR_MM = 0.05


def _open_to_view(mf: Any, shape: Any, other: Any) -> Any:
    """The part of *shape* that *other* leaves uncovered, without the slivers
    two outlines of one wall leave between them."""
    bare = shape - other
    if bare.is_empty() or other.is_empty():
        return bare
    kept = [piece for piece in bare.decompose() if not piece.offset(-_HAIR_MM / 2).is_empty()]
    return mf.CrossSection.batch_boolean(kept, mf.OpType.Add) if kept else mf.CrossSection()


def _flat(np: Any, mf: Any, shape: Any, z: float, up: bool) -> Any | None:
    polygons = shape.to_polygons()
    if not polygons:
        return None
    faces = np.asarray(mf.triangulate(polygons))
    if not len(faces):
        return None
    points = np.concatenate([np.asarray(p) for p in polygons])
    corners = np.empty((len(points), 3))
    corners[:, :2] = points
    corners[:, 2] = z
    return corners[faces if up else faces[:, ::-1]]


#: How far a wall reaches past the step it stands on, so two steps whose
#: edges do not share corners leave no hairline between them.
_LAP_MM = 0.02


def _sides(np: Any, shape: Any, low: float, high: float) -> list[Any]:
    out = []
    low, high = (low - _LAP_MM if low > 0 else low), high + _LAP_MM
    for polygon in shape.to_polygons():
        a = np.asarray(polygon)
        b = np.roll(a, -1, axis=0)
        n = len(a)
        quad = np.empty((n, 2, 3, 3))
        for corner, (points, height) in enumerate(((a, low), (b, low), (b, high))):
            quad[:, 0, corner, :2], quad[:, 0, corner, 2] = points, height
        for corner, (points, height) in enumerate(((a, low), (b, high), (a, high))):
            quad[:, 1, corner, :2], quad[:, 1, corner, 2] = points, height
        out.append(quad.reshape(-1, 3, 3))
    return out


def _build(
    np: Any, mf: Any, layers: list[_Layer], tool: int, closeness: float, step: float, most: int,
) -> Any | None:
    """The solid *tool* prints, or ``None`` past *most* triangles."""
    pieces: list[Any] = []
    count = 0
    empty = mf.CrossSection()
    held, low, high = empty, 0.0, 0.0
    below = 0.0
    lost = 0

    def add(piece: Any | None) -> None:
        nonlocal count
        if piece is not None and len(piece):
            pieces.append(piece)
            count += len(piece)

    for layer in [*layers, None]:
        shape = _region(mf, layer, tool, closeness) if layer is not None else empty
        if layer is not None and layer.outer.get(tool) and shape.is_empty():
            lost += 1
            if lost > 1 + 0.02 * len(layers):
                raise ValueError("walls that make no outline")
        if layer is not None and (
            _same(held, shape, closeness)
            or (layer.z - low <= step + 1e-6 and not held.is_empty() and _same(held, shape, _LEDGE_MM))
        ):
            high = below = layer.z
            continue
        if not held.is_empty():
            for side in _sides(np, held, low, high):
                add(side)
        add(_flat(np, mf, _open_to_view(mf, held, shape), high if not held.is_empty() else below, True))
        add(_flat(np, mf, _open_to_view(mf, shape, held), below, False))
        if count > most:
            return None
        held, low = shape, below
        if layer is not None:
            high = below = layer.z
    return np.concatenate(pieces) if pieces else np.empty((0, 3, 3))


def solid_of(text_path: str, *, max_triangles: int = MAX_TRIANGLES) -> PrintedSolid | None:
    """The part the G-code text at *text_path* prints (see the module)."""
    try:
        import manifold3d as mf
        import numpy as np

        layers = _read(text_path)
        if not layers:
            return None
        tools = sorted({t for layer in layers for t in (*layer.outer, *layer.unsure)})
        for closeness, step in _DETAIL:
            parts: list[tuple[int, Any]] = []
            left = max_triangles
            for tool in tools:
                solid = _build(np, mf, layers, tool, closeness, step, left)
                if solid is None:
                    break
                left -= len(solid)
                if len(solid):
                    parts.append((tool, solid))
            else:
                return PrintedSolid(parts=parts, layers=len(layers), closeness_mm=closeness) if parts else None
        return None
    except Exception:  # noqa: BLE001 -- the lines themselves are drawn instead
        logger.debug("no solid from the printed lines of %s", text_path, exc_info=True)
        return None


#: What the solid is, for the words beside it.
SOLID_SAID = "the part {name} prints, drawn as a solid from its printed lines (infill and supports aren't shown)"


@dataclass(frozen=True)
class SolidFile:
    """A printed solid written as a model file, and its size in millimeters."""

    path: str
    extents: tuple[float, float, float]
    layers: int
    triangles: int

    def is_the_size_of(self, mesh_path: str) -> bool:
        """Whether the model at *mesh_path* is this print's size, whichever
        way up it lies: the same part, printed once."""
        try:
            from kiln.mesh_frame import load_mesh

            model = sorted(float(v) for v in load_mesh(mesh_path, force="mesh", process=False).extents)
        except Exception:  # noqa: BLE001 -- a model that can't be measured is not vouched for
            return False
        return all(abs(a - b) <= max(1.0, 0.02 * b) for a, b in zip(model, sorted(self.extents), strict=True))


def solid_file(
    path: str | os.PathLike[str], folder: str, *, colors: tuple[str, ...] = (), max_triangles: int = MAX_TRIANGLES,
) -> SolidFile | None:
    """The part the sliced file at *path* prints, written into *folder* as a
    model file named after it: an STL, or a 3MF in *colors* (one per
    filament, in the file's order) when several filaments print it.
    ``None`` when no solid can be drawn from it.  Never raises."""
    from kiln import binary_gcode

    try:
        with binary_gcode.text_file(path) as text_path:
            solid = solid_of(text_path, max_triangles=max_triangles) if text_path else None
        if solid is None:
            return None
        low, high = solid.bounds()
        extents = (high[0] - low[0], high[1] - low[1], high[2] - low[2])
        stem = os.path.splitext(os.path.basename(os.fspath(path)))[0]
        if len(solid.parts) == 1 or not colors:
            import numpy as np

            out = os.path.join(folder, f"{stem}.stl")
            write_stl(np.concatenate([t for _tool, t in solid.parts]), out)
            return SolidFile(out, extents, solid.layers, solid.triangles)
        from kiln.step_import import _write_3mf

        rows = []
        for tool, triangles in solid.parts:
            one = os.path.join(folder, f"{stem}_filament{tool + 1}.stl")
            write_stl(triangles, one)
            rows.append({
                "stl_path": one, "name": f"filament {tool + 1}",
                "color": colors[tool] if tool < len(colors) else None,
            })
        out = os.path.join(folder, f"{stem}.3mf")
        _write_3mf(rows, out)
        return SolidFile(out, extents, solid.layers, solid.triangles)
    except Exception:  # noqa: BLE001 -- the lines themselves are drawn instead
        logger.debug("no solid file for %s", path, exc_info=True)
        return None


#: The most triangles handed to the inline stage beside a file's lines, and
#: beside lines that already fill most of what a payload may carry.
_PANEL_TRIANGLES = 100_000
_PANEL_TRIANGLES_BESIDE_MANY_LINES = 25_000
_MANY_LINES_BYTES = 6 * 1024 * 1024


def attach_to_payload(payload: Any, path: str) -> Any:
    """Lay the part the sliced file at *path* prints on its stage *payload*:
    ``solid``, the part as geometry in the file's own coordinates (in the
    stage's frame) with the ``layers`` it prints in, and ``tint``, the color
    it is shown in.  A stage opens on the part, with the lines behind its
    layer view, and on the part alone where the lines are too many to hand
    over; one that knows neither draws the lines as before.  In place;
    never raises."""
    if not isinstance(payload, dict):
        return payload
    import shutil
    import tempfile

    work = tempfile.mkdtemp(prefix="kiln_printed_solid_")
    try:
        from kiln.mesh_payload import mesh_to_viewer_payload
        from kiln.shown_color import current, for_print

        shown = current() or for_print(path, read_printer=False)
        if shown.color:
            payload["tint"] = shown.color
        many = len(payload.get("gcode_gz_base64") or "") > _MANY_LINES_BYTES
        most = _PANEL_TRIANGLES_BESIDE_MANY_LINES if many else _PANEL_TRIANGLES
        solid = solid_file(path, work, colors=shown.filaments, max_triangles=most)
        if solid is None:
            return payload
        made = mesh_to_viewer_payload(solid.path, max_triangles=most)
        if made.get("positions") and not made.get("downgraded"):
            payload["solid"] = {
                "layers": solid.layers,
                **{k: made[k] for k in ("positions", "indices", "normals", "vertex_colors") if made.get(k)},
            }
    except Exception:  # noqa: BLE001 -- the lines are drawn without it
        logger.debug("no solid beside the printed lines of %s", path, exc_info=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return payload


def write_stl(triangles: Any, path: str | os.PathLike[str]) -> None:
    """*triangles* as a binary STL."""
    import numpy as np

    record = np.zeros(len(triangles), dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])
    record["v"] = triangles
    with open(path, "wb") as fh:
        fh.write(b"\0" * 80 + struct.pack("<I", len(record)))
        fh.write(record.tobytes())
