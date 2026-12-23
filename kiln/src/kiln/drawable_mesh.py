"""Which mesh files Kiln can show, and the drawable copy of the ones it reads itself.

One list, read by every door that shows a mesh: the still pictures
(:func:`kiln.model_visualizer.visualize_model`), the interactive stage
(:mod:`kiln.local_stage`), the browser link (:mod:`kiln.stage_link`) and the
print gate's record of what was shown (:mod:`kiln.preview_evidence`).

Two kinds of file are on it:

* :data:`NATIVE_MESH_SUFFIXES` -- STL, 3MF and OBJ, which every reader Kiln
  hands a mesh to (OpenSCAD, the hosted viewer) opens as it is.
* :data:`READ_MESH_SUFFIXES` -- glTF (``.glb`` / ``.gltf``) and PLY, the
  files Blender and most model sites write.  Kiln reads them itself
  (:func:`kiln.mesh_frame.load_mesh`: standing up, in millimeters), and a
  reader that cannot open them is handed a drawable copy instead
  (:func:`stl_copy`), written once per call.

The colors the file states -- a glTF's materials, colors painted on a glTF or
a PLY -- are kept for the pictures and the stage (:func:`colored_mesh`); the
STL copy, like any STL, carries none.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from kiln.mesh_errors import UnreadableMeshError

logger = logging.getLogger(__name__)

#: Files every reader Kiln hands a mesh to opens as they are.
NATIVE_MESH_SUFFIXES = frozenset({".stl", ".3mf", ".obj"})

#: Files Kiln reads itself and hands on as a drawable copy where a reader
#: needs one.
READ_MESH_SUFFIXES = frozenset({".glb", ".gltf", ".ply"})

#: Every mesh file Kiln can show.
DRAWABLE_MESH_SUFFIXES = NATIVE_MESH_SUFFIXES | READ_MESH_SUFFIXES


def needs_copy(path: str | os.PathLike[str]) -> bool:
    """Whether the file at *path* is shown through a drawable copy."""
    return Path(os.fspath(path)).suffix.lower() in READ_MESH_SUFFIXES


def _flat_mesh(path: str) -> Any:
    """The file at *path* as one mesh in Kiln's frame, part colors kept as
    vertex colors where the file states them (the stage's own reading)."""
    import trimesh

    from kiln.mesh_frame import load_mesh
    from kiln.mesh_payload import _scene_to_single_mesh

    loaded = load_mesh(path)
    if isinstance(loaded, trimesh.Scene):
        loaded = _scene_to_single_mesh(loaded, Path(path))
    if not isinstance(loaded, trimesh.Trimesh) or len(loaded.faces) == 0:
        raise UnreadableMeshError(f"{Path(path).name} holds no shape to show.")
    return loaded


@contextlib.contextmanager
def stl_copy(path: str | os.PathLike[str]) -> Iterator[str]:
    """An STL of the file at *path*, standing and in millimeters, for the
    length of the ``with`` block; *path* itself for a file every reader
    opens.  Raises :class:`kiln.mesh_errors.UnreadableMeshError` for a file
    that cannot be read, :class:`OSError` for one it names that is not there."""
    source = os.fspath(path)
    if not needs_copy(source):
        yield source
        return
    mesh = _flat_mesh(source)
    folder = tempfile.mkdtemp(prefix="kiln_drawable_")
    try:
        out = os.path.join(folder, f"{Path(source).stem}.stl")
        mesh.export(out, file_type="stl")
        yield out
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def colored_mesh(path: str | os.PathLike[str]) -> Any | None:
    """The file at *path* as colored triangles
    (:class:`kiln.threemf_parser.ColoredMesh`), when it is one Kiln reads
    itself and states colors; ``None`` otherwise.  Never raises."""
    source = os.fspath(path)
    if not needs_copy(source):
        return None
    try:
        import numpy as np

        from kiln.threemf_parser import ColoredMesh, ColoredTriangle

        mesh = _flat_mesh(source)
        kind = getattr(mesh.visual, "kind", None)
        faces = np.asarray(mesh.faces, dtype=np.int64)
        if kind == "face":
            face_rgb = np.asarray(mesh.visual.face_colors, dtype=np.uint8)[:, :3]
        elif kind == "vertex":
            # One color a face: its corners' average, which is the part's own
            # color wherever the corners agree.
            rgb = np.asarray(mesh.visual.vertex_colors, dtype=np.uint8)[:, :3]
            face_rgb = np.round(rgb[faces].mean(axis=1)).astype(np.uint8)
        else:
            return None
        corners = np.asarray(mesh.vertices, dtype=np.float64)[faces]
        triangles = [
            ColoredTriangle(tuple(c[0]), tuple(c[1]), tuple(c[2]), tuple(int(x) for x in col))
            for c, col in zip(corners.tolist(), face_rgb.tolist(), strict=True)
        ]
        count = len({tuple(col) for col in face_rgb.tolist()})
        return ColoredMesh(triangles=triangles, colors_found=True, color_count=count)
    except Exception:  # noqa: BLE001 -- no colors is the one-color picture
        logger.debug("no colors read from %s", source, exc_info=True)
        return None
