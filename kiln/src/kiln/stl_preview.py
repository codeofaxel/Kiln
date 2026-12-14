"""Preview pictures of an STL file, drawn on this computer.

Smooth-shaded by :mod:`kiln.colored_renderer`, the renderer ``visualize_model``
uses, from a dependency-free STL read: no OpenSCAD, no network, no key.  Each
function returns PNG paths the caller owns and deletes.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from kiln import plain_words as _plain_words
from kiln.generation.base import GenerationError

logger = logging.getLogger(__name__)

#: A neutral gray (#AAAAAA) for every triangle.
_DEFAULT_COLOR = (170, 170, 170)

#: The views :func:`render_views` draws, in the order it returns them; callers
#: read the list by position (isometric, front, right side, top, bottom).
_VIEW_ANGLES: tuple[str, ...] = ("isometric", "front", "right", "top", "bottom")


def _load_stl_as_colored_triangles(stl_path: str, color: tuple[int, int, int] = _DEFAULT_COLOR) -> list:
    """The STL's triangles, each in *color*, as the smooth renderer takes them.

    Read with :func:`kiln.generation.validation._parse_stl`, the STL reader
    ``preview.py`` uses, so no mesh library is needed.

    :raises GenerationError: ``STL_PARSE_ERROR`` or ``STL_EMPTY``.
    """
    from kiln.generation.validation import _parse_stl
    from kiln.threemf_parser import ColoredTriangle

    errors: list[str] = []
    raw_triangles, _vertices = _parse_stl(Path(stl_path), errors)
    if errors:
        raise GenerationError(
            f"Kiln couldn't read the STL for rendering: {'; '.join(errors)}",
            code="STL_PARSE_ERROR",
        )
    if not raw_triangles:
        raise GenerationError(
            f"STL file has no triangles: {stl_path}",
            code="STL_EMPTY",
        )
    return [ColoredTriangle(v0=tri[0], v1=tri[1], v2=tri[2], color=color) for tri in raw_triangles]


def _render(stl_path: str, angles: tuple[str, ...], failed: str) -> list[str]:
    """One PNG path per angle in *angles*, in that order.

    *failed* opens the sentence said when the renderer fails.

    :raises GenerationError: ``STL_NOT_FOUND``, ``STL_PARSE_ERROR``,
        ``STL_EMPTY``, ``RENDER_FAILED`` or ``RENDER_EMPTY``.
    """
    if not os.path.isfile(stl_path):
        raise GenerationError(
            f"STL file not found: {stl_path}",
            code="STL_NOT_FOUND",
        )

    from kiln.colored_renderer import render_colored_mesh_multi_angle

    triangles = _load_stl_as_colored_triangles(stl_path)
    try:
        results = render_colored_mesh_multi_angle(triangles, angles=list(angles))
    except Exception as exc:  # noqa: BLE001 — surface as GenerationError
        raise GenerationError(
            f"{failed}: {_plain_words.said(exc)}.",
            code="RENDER_FAILED",
        ) from exc

    png_paths: list[str] = []
    for result in results:
        path = result.get("path")
        if not path or not os.path.isfile(path) or os.path.getsize(path) == 0:
            raise GenerationError(
                f"Renderer produced no PNG output for {result.get('angle')} view.",
                code="RENDER_EMPTY",
            )
        logger.info("STL preview [%s]: %s", result.get("angle"), path)
        png_paths.append(path)
    return png_paths


def render_isometric(stl_path: str) -> str:
    """One isometric (three-quarter) PNG preview of the STL at *stl_path*.

    :raises GenerationError: when the STL is missing, unreadable or empty, or
        the renderer fails.
    """
    return _render(stl_path, ("isometric",), "Kiln couldn't draw the preview")[0]


def render_views(stl_path: str) -> list[str]:
    """Five PNG previews of the STL at *stl_path*: isometric, front, right
    side, top and bottom, in that order.  The bottom view shows the face that
    meets the bed.

    :raises GenerationError: when the STL is missing, unreadable or empty, or
        the renderer fails.
    """
    return _render(stl_path, _VIEW_ANGLES, "Kiln couldn't draw the previews from each side")


__all__ = ["render_isometric", "render_views"]
