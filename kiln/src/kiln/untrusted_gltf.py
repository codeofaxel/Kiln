"""Reads what a glTF declares before anything is loaded from it.

A glTF (``.gltf``, or packed as ``.glb``) is a JSON document that says how
much mesh, how many copies and which other files a reader should take.  All
of it was written by whoever made the file, so it is counted here first.

Contract
--------
* :func:`read_document` -- the file's JSON, or
  :class:`kiln.mesh_errors.UnreadableMeshError`.  Never opens another file.
* :func:`declared_entries` -- vertices, triangles and loose points, with every
  copy the scene places counted.  Raises the same error for a document that
  is damaged or that a reader could not finish.
* :func:`part_materials` -- the material of each part, in the order
  ``trimesh`` returns them.
* :func:`add_companions` -- the other files a ``.gltf`` names, added to a hash
  of it: the shape is in them.
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
from typing import Any

from kiln.mesh_errors import UnreadableMeshError

#: The most bytes a glTF's JSON may be, and the most its arrays may add up
#: to once unpacked.
MAX_BYTES = 512 * 1024 * 1024

#: The most values a glTF's JSON may hold (its commas and opening brackets).
MAX_DOCUMENT_ITEMS = 2_000_000

#: How deep a glTF may nest one part inside another.
MAX_NESTING = 512

#: The most steps from the scene down to its parts, added over every part.
MAX_NESTING_STEPS = 2_000_000

_GLB_MAGIC = b"glTF"
_JSON_CHUNK = 0x4E4F534A

#: Numbers per item, by an accessor's ``type``.
_NUMBERS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9, "MAT4": 16}
#: Bytes per number, by an accessor's ``componentType``.
_BYTES = {5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4}

#: Primitive modes that become a part: points, lines, triangles, strips.
_POINTS, _LINES, _TRIANGLES, _STRIP = 0, 1, 4, 5
_BUILT = (_POINTS, _LINES, _TRIANGLES, _STRIP)

#: Packings that hide a part's points from a reader without their decoder.
_PACKINGS = {
    "KHR_draco_mesh_compression": "Draco mesh compression",
    "EXT_meshopt_compression": "meshopt compression",
    "KHR_meshopt_compression": "meshopt compression",
}


def _damaged(what: str) -> UnreadableMeshError:
    return UnreadableMeshError(f"This glTF file is damaged or incomplete: {what}.")


def _too_much(what: str) -> UnreadableMeshError:
    return UnreadableMeshError(
        f"This glTF file {what}, more than Kiln reads. Simplify it, or split it into "
        "parts, in the program that made it."
    )


def read_document(path: str | os.PathLike[str]) -> dict[str, Any]:
    """The JSON document of the glTF at *path*."""
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(20)
        if head[:4] == _GLB_MAGIC:
            if len(head) < 20:
                raise _damaged("it ends inside its own header")
            length, kind = struct.unpack("<II", head[12:20])
            if kind != _JSON_CHUNK or length > size - 20:
                raise _damaged("its description is missing or cut short")
            head = b""
        else:
            length = size - len(head)
        if length > MAX_BYTES:
            raise _too_much("describes itself in over 512 MB of text")
        text = head + fh.read(length)
    if sum(text.count(mark) for mark in (b",", b"[", b"{")) > MAX_DOCUMENT_ITEMS:
        raise _too_much(f"lists over {MAX_DOCUMENT_ITEMS} values in its description")
    try:
        # As text, the way the mesh reader parses it: given the bytes, json
        # takes encodings the reader takes apart differently.
        document = json.loads(text.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise _damaged("its description can't be read") from exc
    if not isinstance(document, dict):
        raise _damaged("its description isn't a glTF's")
    return document


def _dicts(holder: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The list of objects under *key*; empty when the document has none."""
    found = holder.get(key)
    if found is None:
        return []
    if not isinstance(found, list) or not all(isinstance(item, dict) for item in found):
        raise _damaged(f"its list of {key} isn't one")
    return found


def _whole(value: Any, what: str) -> int:
    """*value* as a count, an offset or a place in a list: never negative."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise _damaged(f"{what} isn't a whole number")
    return value


def _at(items: list[Any], place: Any, what: str) -> Any:
    """*items* at the place the document names."""
    index = _whole(place, f"the place of {what}")
    if index >= len(items):
        raise _damaged(f"it names {what} it doesn't hold")
    return items[index]


def _refuse_a_packing_no_decoder_reads(document: dict[str, Any]) -> None:
    required = document.get("extensionsRequired")
    for name in required if isinstance(required, list) else ():
        words = _PACKINGS.get(name) if isinstance(name, str) else None
        if words is None:
            continue
        if name == "KHR_draco_mesh_compression":
            from importlib.util import find_spec

            if find_spec("DracoPy") is not None:
                continue
        raise UnreadableMeshError(
            f"This glTF file is packed with {words}, which Kiln can't open. "
            "Export it again with compression turned off."
        )


def _unpacked(accessor: dict[str, Any]) -> int:
    """Bytes one array takes once unpacked."""
    return accessor["count"] * _NUMBERS[accessor["type"]] * _BYTES[accessor["componentType"]]


def _array_bytes(document: dict[str, Any]) -> int:
    """Bytes the document's views and arrays take once unpacked."""
    views = _dicts(document, "bufferViews")
    total = 0
    for view in views:
        _whole(view.get("byteOffset", 0), "a view's offset")
        _whole(view.get("byteStride", 0), "a view's stride")
        total += _whole(view.get("byteLength"), "a view's length")
    unpacked = 0
    for accessor in _dicts(document, "accessors"):
        kind, component = accessor.get("type"), accessor.get("componentType")
        if not isinstance(kind, str) or kind not in _NUMBERS or not isinstance(component, int) \
                or component not in _BYTES:
            raise _damaged("one of its arrays is of no kind a glTF has")
        _whole(accessor.get("byteOffset", 0), "an array's offset")
        if "bufferView" in accessor:
            _at(views, accessor["bufferView"], "a view")
        _whole(accessor.get("count"), "an array's length")
        unpacked += _unpacked(accessor)
    return max(total, unpacked)


def _length(accessor: dict[str, Any], kind: str, what: str) -> int:
    """How many items the array holds, each of the one *kind* a glTF allows there."""
    if accessor["type"] != kind:
        raise _damaged(f"{what} are stored as something else")
    return accessor["count"]


def _mesh_entries(document: dict[str, Any]) -> tuple[list[int], list[int]]:
    """Vertices and triangles of each mesh, as written, with the points of
    its lines and loose points: the reader builds those too.  Beside them,
    the bytes of the arrays each mesh's parts name, once per use."""
    accessors = _dicts(document, "accessors")
    found, sizes = [], []
    for mesh in _dicts(document, "meshes"):
        entries = size = 0
        for primitive in _dicts(mesh, "primitives"):
            attributes = primitive.get("attributes")
            if not isinstance(attributes, dict):
                raise _damaged("a part has no list of points")
            mode = primitive.get("mode", _TRIANGLES)
            if mode not in _BUILT:
                continue
            if document.get("bufferViews") is None:
                raise _damaged("the data its parts are made of is missing")
            points = _length(_at(accessors, attributes.get("POSITION"), "a part's points"), "VEC3", "a part's points")
            arrays = [_at(accessors, place, "a part's array") for place in attributes.values()]
            if any(array["count"] != points for array in arrays):
                raise _damaged("one of a part's arrays is not as long as its points")
            entries += points
            size += sum(_unpacked(array) for array in arrays)
            if mode in (_POINTS, _LINES):
                continue
            corners = points
            if "indices" in primitive:
                triangles = _at(accessors, primitive["indices"], "a part's triangles")
                corners = _length(triangles, "SCALAR", "a part's triangles")
                size += _unpacked(triangles)
            entries += max(0, corners - 2) if mode == _STRIP else corners // 3
        found.append(entries)
        sizes.append(size)
    return found, sizes


def _placed(document: dict[str, Any], meshes: list[int], ceiling: int) -> int:
    """The sum of what *meshes* states for each mesh the scene places, each
    copy counted, stopped once past *ceiling*."""
    from kiln.threemf_parser import _MAX_PLACEMENTS

    nodes, scenes = _dicts(document, "nodes"), _dicts(document, "scenes")
    if not scenes:
        return 0
    roots = _at(scenes, document.get("scene", 0), "a scene").get("nodes") or []
    if not isinstance(roots, list):
        raise _damaged("its scene isn't a list of parts")
    total = steps = 0
    placed: set[tuple[int, int]] = set()  # (parent, child), each placed once
    above: list[int] = []  # the parts the walk is inside of
    inside: set[int] = set()
    walk: list[tuple[int, Any, int]] = [(-1, root, 0) for root in roots]
    while walk:
        parent, child, depth = walk.pop()
        while len(above) > depth:
            inside.discard(above.pop())
        node = _at(nodes, child, "a part")
        if child in inside:
            raise _damaged("it places a part inside itself")
        if (parent, child) in placed:
            continue
        placed.add((parent, child))
        if len(placed) > _MAX_PLACEMENTS:
            raise _too_much(f"places over {_MAX_PLACEMENTS} parts")
        steps += depth + 1
        if depth >= MAX_NESTING or steps > MAX_NESTING_STEPS:
            raise _too_much(f"nests its parts over {MAX_NESTING} deep")
        if "mesh" in node:
            total += _at(meshes, node["mesh"], "a mesh")
            if total > ceiling:
                return total
        children = node.get("children") or []
        if not isinstance(children, list):
            raise _damaged("a part's list of parts isn't one")
        above.append(child)
        inside.add(child)
        walk.extend((child, grandchild, depth + 1) for grandchild in children)
    return total


def declared_entries(path: str | os.PathLike[str], ceiling: int) -> int:
    """How many vertices and triangles the glTF at *path* declares, with
    every copy its scene places counted; past *ceiling* the count stops.

    :raises UnreadableMeshError: a document that is damaged, that nests or
        lists more than a reader can finish, that is packed in a way no
        reader here opens, or a GLB that names another file.
    """
    document = read_document(path)
    if _names(document) and _is_packed(path):
        raise UnreadableMeshError(
            "This GLB file names another file for part of what it holds, and Kiln reads a GLB "
            "only when it is whole. Export it again as one GLB, or as a glTF with its files beside it."
        )
    _refuse_a_packing_no_decoder_reads(document)
    if _array_bytes(document) > MAX_BYTES:
        raise _too_much("unpacks to over 512 MB")
    meshes, sizes = _mesh_entries(document)
    entries = max(sum(meshes), _placed(document, meshes, ceiling))
    if entries <= ceiling and max(sum(sizes), _placed(document, sizes, MAX_BYTES)) > MAX_BYTES:
        raise _too_much("unpacks to over 512 MB")
    return entries


def part_materials(document: dict[str, Any]) -> list[dict[str, Any] | None]:
    """The material the file gives each part, in the order ``trimesh``
    returns the parts; ``None`` for a part with none."""
    materials = _dicts(document, "materials")
    return [
        _at(materials, primitive["material"], "a material") if "material" in primitive else None
        for mesh in _dicts(document, "meshes")
        for primitive in _dicts(mesh, "primitives")
        if primitive.get("mode", _TRIANGLES) in _BUILT
    ]


def _is_packed(path: str | os.PathLike[str]) -> bool:
    with open(path, "rb") as fh:
        return fh.read(4) == _GLB_MAGIC


def _names(document: dict[str, Any]) -> list[str]:
    """The other files a document names, as written."""
    return [
        item["uri"]
        for key in ("buffers", "images")
        for item in _dicts(document, key)
        if isinstance(item.get("uri"), str) and "base64," not in item["uri"]
    ]


def companion_names(path: str | os.PathLike[str]) -> list[str]:
    """The other files the glTF at *path* names (its points, its images), as
    written; empty for a file that carries everything itself or cannot be
    read."""
    try:
        return _names(read_document(path))
    except (OSError, ValueError):
        return []


def add_companions(digest: Any, path: str | os.PathLike[str]) -> None:
    """Add to *digest* the content of each file the ``.gltf`` at *path* names,
    found where its reader would find it
    (:class:`kiln.mesh_frame.BesideTheFileResolver`)."""
    from kiln.mesh_frame import BesideTheFileResolver

    beside = BesideTheFileResolver(os.fspath(path))
    for name in companion_names(path):
        try:
            held = beside.get(name)
        except (OSError, ValueError):
            held = b"not here"
        digest.update(hashlib.sha256(held).digest())
