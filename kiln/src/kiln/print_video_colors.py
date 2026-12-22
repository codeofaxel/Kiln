"""A part in the colors it prints in, for a print video's end card.

A 3MF knows its colors in more than one place: the file's own materials, the
slicer's paint, a color written against an object, or, in a project a slicer
saved or sliced, the filament slot each piece prints with and that slot's
color.  :func:`color_pieces` reads all of them and puts every piece where the
file places it; :func:`draw` makes Kiln's standard preview of the result, on
the flat background every preview has, so the card can cut the part out.
Given a shading table, :func:`draw` shows the part's colors as the table says.

Reads one local file and draws on this computer; nothing is sent anywhere.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import struct
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: A piece no color is known for.
UNKNOWN = "#AAAAAA"
#: The slicer's settings beside the model: each slot's color, and the slot
#: each piece prints with.
_SLOTS = "metadata/project_settings.config"
_PIECES = "metadata/model_settings.config"
_MOST_SETTINGS_BYTES = 32 * 1024 * 1024
_HEX = re.compile(r"#[0-9A-Fa-f]{6}")

#: The one plain color a part is drawn in for :func:`relit`.
LIT = "#802080"
_BESIDE = [(y, x) for y in (-1, 0, 1) for x in (-1, 0, 1) if (y, x) != (0, 0)]

__all__ = ["LIT", "UNKNOWN", "color_pieces", "dimmed", "draw", "relit"]


def _member(zf: Any, wanted: str) -> bytes:
    """A settings file in the archive, or nothing when it is absent or far
    larger than any slicer writes."""
    info = next((i for i in zf.infolist() if i.filename.lower() == wanted), None)
    if info is None or info.file_size > _MOST_SETTINGS_BYTES:
        return b""
    return zf.read(info)


def _slot_colors(zf: Any) -> list[str]:
    """Each filament slot's color, slot 1 first; empty when not said."""
    try:
        said = json.loads(_member(zf, _SLOTS) or b"{}")
    except ValueError:
        return []
    colors = said.get("filament_colour") if isinstance(said, dict) else None  # spelling-ok: the slicer's own key
    return [str(c)[:7].upper() for c in colors] if isinstance(colors, list) else []


def _piece_slots(zf: Any) -> dict[tuple[int, int | None], int]:
    """The slot each piece prints with, by ``(object id, piece id)``; an
    object's own slot is under ``(object id, None)``."""
    raw = _member(zf, _PIECES)
    if not raw or b"<!ENTITY" in raw or b"<!DOCTYPE" in raw:
        return {}
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return {}
    slots: dict[tuple[int, int | None], int] = {}

    def keep(el: Any, key: tuple[int, int | None]) -> None:
        for item in el.findall("metadata"):
            if item.get("key") == "extruder":
                with contextlib.suppress(TypeError, ValueError):
                    slots[key] = int(item.get("value"))

    for obj in root.iter("object"):
        with contextlib.suppress(TypeError, ValueError):
            object_id = int(obj.get("id"))
            keep(obj, (object_id, None))
            for part in obj.findall("part"):
                with contextlib.suppress(TypeError, ValueError):
                    keep(part, (object_id, int(part.get("id"))))
    return slots


def _hex(rgb: Any) -> str | None:
    return None if rgb is None else "#{:02X}{:02X}{:02X}".format(*rgb)


def color_pieces(model: Path) -> list[tuple[str | None, Any]]:
    """The printed pieces of a 3MF: ``(color, triangles)`` for each color,
    the triangles an ``(n, 3, 3)`` array where the file places them, the color
    ``None`` where the file says none.  Empty for any other file, and for one
    that cannot be read."""
    if model.suffix.lower() != ".3mf":
        return []
    try:
        import numpy as np

        from kiln.threemf_parser import (
            _build_color_lookup,
            _ModelArchive,
            _sidecar_color_for,
            _signature_color,
            _slicer_config_colors,
            _transform_columns,
        )
        from kiln.untrusted_zip import open_untrusted_zip

        found: dict[str | None, list[Any]] = {}
        with open_untrusted_zip(str(model)) as zf:
            colors, slots, written = _slot_colors(zf), _piece_slots(zf), _slicer_config_colors(zf)

            def slot_color(slot: int | None) -> str | None:
                known = colors[slot - 1] if slot and 0 < slot <= len(colors) else None
                return known if known and _HEX.fullmatch(known) else None

            archive = _ModelArchive(zf, [], keep_mesh=True)
            if archive.root is None:
                return []
            for placed in archive.placements():
                info = archive.mesh(placed)
                if info is None or not archive.prints(placed):
                    continue
                part = archive.part(placed.part)
                resources = part.resources_el if part is not None else None
                lookup = _build_color_lookup(resources) if resources is not None else {}
                slot = None
                for object_id in [placed.object_id, *(i for _, i in reversed(placed.ancestry))]:
                    slot = slots.get((object_id, placed.object_id)) or slots.get((object_id, None))
                    if slot:
                        break
                own = _hex(_sidecar_color_for(placed, written)) or slot_color(slot)
                own_rgb = tuple(int(own[i:i + 2], 16) for i in (1, 3, 5)) if own else None
                x, y, z = _transform_columns(placed.transform, info.vertices)
                points = np.stack((x, y, z), axis=1).astype(np.float32)
                good = ((info.tri_idx >= 0) & (info.tri_idx < len(points))).all(axis=1)
                for at, sig in enumerate(info.signatures):
                    faces = info.tri_idx[good & (info.tri_sig == at)]
                    if not len(faces):
                        continue
                    rgb, painted, _, _ = _signature_color(sig, lookup, own_rgb)
                    color = (slot_color(painted) if painted else None) or _hex(rgb)
                    found.setdefault(color, []).append(points[faces])
        return [(color, np.concatenate(some)) for color, some in found.items()]
    except Exception:  # noqa: BLE001 -- a file whose colors cannot be read is drawn as before
        logger.debug("print video: the part's colors were not read", exc_info=True)
        return []


def _write_stl(path: Path, triangles: Any) -> None:
    import numpy as np

    rows = np.zeros(len(triangles), dtype=[("normal", "<f4", 3), ("points", "<f4", (3, 3)), ("spare", "<u2")])
    rows["points"] = triangles
    path.write_bytes(b"\0" * 80 + struct.pack("<I", len(rows)) + rows.tobytes())


def dimmed(color: str) -> str:
    """*color* at half its brightness."""
    return "#{:02X}{:02X}{:02X}".format(*(int(color[i:i + 2], 16) // 2 for i in (1, 3, 5)))


def _share(lit: Any, ground: Any) -> Any:
    """How much of each pixel of the plain drawing is part, 0 to 1."""
    import numpy as np

    red, green = int(LIT[1:3], 16), int(LIT[3:5], 16)
    light = (lit[..., 0] - lit[..., 1]) * red / (red - green)
    return np.clip(1 - (lit[..., 0] - light) / max(float(ground[0]), 1.0), 0, 1)


def relit(own: Any, lit: Any, shading: list[list[float]]) -> Any:
    """The part alone, with each piece's own color shown as *shading* says.

    *own* is the part drawn with every color :func:`dimmed`; *lit* is the
    same view drawn all in :data:`LIT`, on the same flat background.
    *shading* is a table of ``[brightness, share]`` rows, 0 to 255 and 0 to
    1.  The background is see-through.  ``None`` when the two pictures are
    not the same view of one part."""
    import numpy as np
    from PIL import Image

    if own.size != lit.size:
        return None
    a = np.asarray(own.convert("RGB"), dtype=np.float32)
    b = np.asarray(lit.convert("RGB"), dtype=np.float32)
    ground = b[0, 0].copy()
    part = (b != ground).any(axis=-1)
    if not part.any():
        return None
    red, green = int(LIT[1:3], 16), int(LIT[3:5], 16)
    plain = part & (np.abs(b[..., 2] - b[..., 0]) <= 3) & (b[..., 1] <= b[..., 0] + 3)
    solid = plain & (np.abs(b[..., 1] - b[..., 0] * green / red) <= 3)
    missing = (part & (a == ground).all(axis=-1)).sum()
    if plain.sum() < 0.98 * part.sum() or not solid.any() or missing > 0.02 * part.sum():
        return None
    shown = np.interp(b[..., 0], [row[0] for row in shading], [row[1] for row in shading])
    color = np.minimum(a * 2 * red / np.maximum(b[..., :1], 1.0), 255.0) * shown[..., None]
    known, color = solid.astype(np.float32), color * solid[..., None]
    for _ in range(3):
        near = sum(np.roll(known, at, (0, 1)) for at in _BESIDE)
        beside = sum(np.roll(color, at, (0, 1)) for at in _BESIDE) / np.maximum(near, 1)[..., None]
        fill = (known == 0) & part & (near > 0)
        color[fill], known[fill] = beside[fill], 1
    share = np.where(solid, 1.0, np.where(part & (known > 0), _share(b, ground), 0.0))
    out = np.concatenate([color, share[..., None] * 255], axis=-1)
    return Image.fromarray(np.clip(out, 0, 255).round().astype(np.uint8), "RGBA")


def draw(pieces: list[tuple[str | None, Any]], width: int, height: int, folder: Path, color: str = "",
         shading: list[list[float]] | None = None) -> Any:
    """Kiln's standard preview of *pieces*, each in its color, drawn in
    *folder*.  *color*, the spool's as the printer read it, is used for a part
    of one color and for a piece the file gives none.  With *shading*, the
    part is shown as :func:`relit` makes it.  ``None`` when nothing is
    drawn."""
    from PIL import Image

    from kiln.model_visualizer import visualize_model

    low = [min(float(t[..., axis].min()) for _, t in pieces) for axis in range(3)]
    high = [max(float(t[..., axis].max()) for _, t in pieces) for axis in range(3)]
    middle = [(a + b) / 2 for a, b in zip(low, high, strict=True)]
    colors = []
    for n, (own, triangles) in enumerate(pieces):
        _write_stl(folder / f"piece{n}.stl", triangles - middle)
        colors.append((color or own if len(pieces) == 1 else own or color) or UNKNOWN)

    def drawn(name: str, shown: list[str]) -> Any:
        scene = folder / f"{name}.scad"
        scene.write_text(
            "".join(f'color("{one}") import("piece{n}.stl");\n' for n, one in enumerate(shown)), encoding="utf-8",
        )
        said = visualize_model(
            str(scene), output_dir=str(folder), width=int(width), height=int(height), angles=["isometric"],
            allow_stage=False, share_link=False,
        )
        for view in said.get("views") or []:
            path = view.get("path") if isinstance(view, dict) else None
            if path and Path(path).is_file():
                with Image.open(path) as picture:
                    return picture.convert("RGB").copy()
        return None

    if shading:
        own, lit = drawn("part", [dimmed(one) for one in colors]), drawn("lit", [LIT] * len(colors))
        if own is not None and lit is not None:
            shaded = relit(own, lit, shading)
            if shaded is not None:
                return shaded
    return drawn("part", colors)
