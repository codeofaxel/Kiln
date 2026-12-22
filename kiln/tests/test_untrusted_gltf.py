"""A glTF or PLY from a stranger is refused or bounded before it is loaded.

Every file here is data built in the test.  Each is read through the doors
that show a mesh, with the network cut and every file opened written down.
"""

from __future__ import annotations

import builtins
import json
import os
import socket
import struct
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest

pytest.importorskip("trimesh")

from kiln.mesh_errors import UnreadableMeshError  # noqa: E402

POINTS = np.array([[0, 0, 0], [0.02, 0, 0], [0, 0.02, 0]], dtype="<f4").tobytes()
CORNERS = np.array([0, 1, 2], dtype="<u2").tobytes() + b"\0\0"
SOLID = POINTS + CORNERS


def _document() -> dict[str, Any]:
    """One triangle, the smallest whole glTF."""
    return {
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
        "buffers": [{"byteLength": len(SOLID)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": 36}, {"buffer": 0, "byteOffset": 36, "byteLength": 6},
        ],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
            {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
        ],
    }


def _glb(document: Any, binary: bytes = SOLID, *, text: bytes | None = None, length: int | None = None) -> bytes:
    text = json.dumps(document).encode() if text is None else text
    text += b" " * (-len(text) % 4)
    body = struct.pack("<II", len(text) if length is None else length, 0x4E4F534A) + text
    body += struct.pack("<II", len(binary), 0x004E4942) + binary
    return b"glTF" + struct.pack("<II", 2, 12 + len(body)) + body


@pytest.fixture
def watched(monkeypatch, tmp_path):
    """The model's folder, a secret beside that folder, and a list of what
    was opened outside it or asked of the network."""
    folder = tmp_path / "models"
    folder.mkdir()
    (tmp_path / "secret.bin").write_bytes(SOLID)
    reached: list[str] = []
    real_open = builtins.open

    def _open(file, *args, **kwargs):
        if isinstance(file, (str, os.PathLike)):
            where = os.path.realpath(os.fspath(file))
            if where.endswith("secret.bin") or where.startswith(("/etc/", "/dev/zero")):
                reached.append(where)
        return real_open(file, *args, **kwargs)

    def _no_network(*args, **_kwargs):
        reached.append(f"network {args[-1]!r}")
        raise OSError("no network here")

    monkeypatch.setattr(builtins, "open", _open)
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    return folder, reached


def _refused_at_every_door(path: Path) -> None:
    """The stage, the drawable copy and the link each say no, in time, and
    the picture door answers rather than raising."""
    from kiln.drawable_mesh import colored_mesh, stl_copy
    from kiln.local_stage import _payload_for_mesh
    from kiln.model_visualizer import visualize_model
    from kiln.stage_link import _bytes_to_send

    began = time.process_time()
    with pytest.raises((UnreadableMeshError, OSError)):
        _payload_for_mesh(str(path), plate_printer="")
    with pytest.raises((UnreadableMeshError, OSError)), stl_copy(path):
        pass
    assert colored_mesh(path) is None
    with _bytes_to_send(path) as sent:
        assert sent is None
    shown = visualize_model(str(path), output_dir=str(path.parent / "out"), angles=["front"], share_link=False)
    assert shown["success"] is False
    assert shown["code"] == "UNREADABLE_MESH", shown
    assert "inside Kiln" not in shown["error"], "a damaged file is called Kiln's own fault"
    assert time.process_time() - began < 20, "refused, but only after the work was done"


def _set(*path: Any, to: Any) -> Callable[[dict], None]:
    def change(document: dict) -> None:
        for step in path[:-1]:
            document = document[step]
        document[path[-1]] = to
    return change


def _add(key: str, *items: dict) -> Callable[[dict], None]:
    return lambda document: document[key].extend(items)


DAMAGED = {
    "a count with nothing behind it": _add("accessors", {"componentType": 5126, "count": 2_000_000_000, "type": "MAT4"}),
    "a count past the file's end": _set("accessors", 0, "count", to=1_000_000_000),
    "a negative count": _set("accessors", 0, "count", to=-3),
    "a count that is text": _set("accessors", 0, "count", to="3"),
    "a kind of array no glTF has": _set("accessors", 0, "type", to="VEC9"),
    "an offset past the end": _set("bufferViews", 0, "byteOffset", to=10**12),
    "a negative offset": _set("bufferViews", 0, "byteOffset", to=-36),
    "a view longer than the file": _set("bufferViews", 0, "byteLength", to=10**15),
    "triangles naming points that are not there": _set("accessors", 0, "count", to=1),
    "a part inside itself": _set("nodes", to=[{"mesh": 0, "children": [1]}, {"mesh": 0, "children": [0]}]),
    "parts nested without end": _set("nodes", to=[{"children": [i + 1]} for i in range(5000)] + [{"mesh": 0}]),
    "a mesh it does not hold": _set("nodes", 0, "mesh", to=7),
    "a scene it does not hold": _set("scene", to=9),
    "one mesh placed a million times": _set("scenes", 0, "nodes", to=[0] * 10 + list(range(1, 60_000))),
    "materials that are not materials": _set("materials", to=[1, 2, 3]),
    "a list of materials that is not one": _set("materials", to={"a": 1}),
    "an empty scene": _set("meshes", to=[]),
}


@pytest.mark.parametrize("what", DAMAGED)
def test_a_damaged_or_hostile_description_is_refused(what, watched):
    folder, reached = watched
    document = _document()
    DAMAGED[what](document)
    if what.startswith("one mesh placed"):
        document["nodes"] = [{"mesh": 0}] * 60_000
    path = folder / "model.glb"
    path.write_bytes(_glb(document))
    _refused_at_every_door(path)
    assert reached == []


def test_copies_are_counted_before_any_is_made(watched):
    """One heavy mesh placed by many nodes: a small file, a huge model."""
    from kiln.mesh_frame import MeshTooLargeError, load_mesh

    folder, _ = watched
    points = np.zeros((60_000, 3), dtype="<f4").tobytes()
    document = _document()
    document.update(
        scenes=[{"nodes": list(range(3000))}], nodes=[{"mesh": 0}] * 3000,
        meshes=[{"primitives": [{"attributes": {"POSITION": 0}}]}], buffers=[{"byteLength": len(points)}],
        bufferViews=[{"buffer": 0, "byteLength": len(points)}],
        accessors=[{"bufferView": 0, "componentType": 5126, "count": 60_000, "type": "VEC3"}],
    )
    path = folder / "copies.glb"
    path.write_bytes(_glb(document, points))
    with pytest.raises(MeshTooLargeError):
        load_mesh(str(path))
    _refused_at_every_door(path)


@pytest.mark.parametrize("text, length", [
    (b'{"asset":{"version":"2.0"},"x":' + b"[" * 200_000 + b"]" * 200_000 + b"}", None),  # nested past reading
    (b"[" + b"1," * 2_100_000 + b"1]", None),  # more values than a description has
    (b"[1, 2, 3]", None),  # not a glTF's description
    (b'{"asset":', None),  # cut short
    (None, 0xFFFFFFF0),  # says it is longer than the file
    (None, 8),
    (None, 0),
])
def test_a_description_that_cannot_be_read_is_refused(text, length, watched):
    folder, _ = watched
    path = folder / "model.glb"
    path.write_bytes(_glb(_document(), text=text, length=length))
    _refused_at_every_door(path)


@pytest.mark.parametrize("name", [
    "../secret.bin", "{secret}", "file://{secret}", "%2e%2e/secret.bin", "..\\secret.bin", "link.bin",
    "/etc/passwd", "/dev/zero", "http://127.0.0.1:9/a.bin", "https://example.com/a.bin", "//127.0.0.1/share/a.bin",
])
def test_a_gltf_reads_nothing_outside_its_folder_and_nothing_online(name, watched):
    folder, reached = watched
    secret = folder.parent / "secret.bin"
    os.symlink(secret, folder / "link.bin")
    document = _document()
    document["buffers"] = [{"byteLength": len(SOLID), "uri": name.format(secret=secret)}]
    path = folder / "model.gltf"
    path.write_text(json.dumps(document))
    _refused_at_every_door(path)
    # The same name as a picture on a part that is whole: the part is shown,
    # the picture is not fetched.
    (folder / "own.bin").write_bytes(SOLID)
    document["buffers"][0]["uri"] = "own.bin"
    document["images"] = [{"uri": name.format(secret=secret)}]
    document["textures"] = [{"source": 0}]
    document["materials"] = [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}]
    document["meshes"][0]["primitives"][0]["material"] = 0
    path.write_text(json.dumps(document))
    from kiln.local_stage import _payload_for_mesh

    assert _payload_for_mesh(str(path), plate_printer="")["counts"]["triangles"] == 1
    assert reached == []


@pytest.mark.parametrize("holds", ["buffers", "images"])
def test_a_glb_that_names_another_file_is_refused(holds, watched):
    """A GLB is one whole file: what is looked at is all there is to change."""
    folder, _ = watched
    (folder / "own.bin").write_bytes(SOLID)
    document = _document()
    if holds == "buffers":
        document["buffers"] = [{"byteLength": len(SOLID), "uri": "own.bin"}]
    else:
        document["images"] = [{"uri": "own.bin"}]
    path = folder / "model.glb"
    path.write_bytes(_glb(document))
    _refused_at_every_door(path)
    from kiln.mesh_frame import load_mesh

    with pytest.raises(UnreadableMeshError, match="names another file"):
        load_mesh(str(path))


def test_a_gltf_that_carries_its_points_inside_itself_is_read(watched):
    """An embedded data URI is the file's own content: no other file is opened."""
    import base64

    from kiln.local_stage import _payload_for_mesh

    folder, reached = watched
    document = _document()
    inside = "data:application/octet-stream;base64," + base64.b64encode(SOLID).decode()
    document["buffers"] = [{"byteLength": len(SOLID), "uri": inside}]
    path = folder / "model.gltf"
    path.write_text(json.dumps(document))
    assert _payload_for_mesh(str(path), plate_printer="")["counts"]["triangles"] == 1
    assert reached == []


#: Bytes one text decoder refuses and another drops: ``"uri" + ODD`` is a
#: key nobody knows to the first and ``"uri"`` to the second.
ODD = b"\xed\xa0\x80"


def _whole_gltf(size: float) -> bytes:
    """A ``.gltf`` that carries its own points, *size* across."""
    import base64

    held = (np.frombuffer(POINTS, dtype="<f4") * size).tobytes() + CORNERS
    document = _document()
    document["buffers"][0]["uri"] = "data:application/octet-stream;base64," + base64.b64encode(held).decode()
    return json.dumps(document).encode()


def _odd_key(document: dict[str, Any], stand_in: bytes, key: bytes) -> bytes:
    """*document* as text, the key *stand_in* written as *key* and the odd
    bytes, far enough in that a guess at the text's encoding never sees them."""
    text = json.dumps({"extras": "x" * 1200, **document}).encode()
    assert text.count(b'"' + stand_in + b'"') == 1
    return text.replace(b'"' + stand_in + b'"', b'"' + key + ODD + b'"')


@pytest.mark.parametrize("what", ["a mark before its first letter", "another format under its name"])
def test_a_gltf_that_cannot_be_read_is_not_answered_with_another_model(what, watched):
    """The reader looks for a "model.gltf" when a file does not parse: a
    model nobody counted, that can change with this one's bytes unchanged."""
    folder, _ = watched
    (folder / "model.gltf").write_bytes(_whole_gltf(2.0))
    path = folder / "part.gltf"
    path.write_bytes(b"\xef\xbb\xbf" + _whole_gltf(1.0) if what.startswith("a mark") else _glb(_document()))
    _refused_at_every_door(path)


@pytest.mark.parametrize("kind", ["gltf", "glb"])
def test_a_file_named_under_a_key_read_two_ways_is_never_opened(kind, watched):
    """The name Kiln misses is one it neither counts, hashes nor refuses."""
    from kiln.untrusted_gltf import read_document

    folder, _ = watched
    (folder / "pts.bin").write_bytes(SOLID)
    document = _document()
    document["buffers"][0]["NAME"] = "pts.bin"
    text = _odd_key(document, b"NAME", b"uri")
    path = folder / f"model.{kind}"
    path.write_bytes(_glb(None, b"", text=text) if kind == "glb" else text)
    with pytest.raises(UnreadableMeshError):
        read_document(path)
    _refused_at_every_door(path)


def test_a_count_read_two_ways_is_never_made(watched):
    """Three points to Kiln, seven million to the reader."""
    folder, _ = watched
    document = _document()
    document["accessors"][0] = {"componentType": 5126, "count": 3, "type": "VEC3", "MORE": 7_000_000}
    path = folder / "model.glb"
    path.write_bytes(_glb(None, text=_odd_key(document, b"MORE", b"count")))
    _refused_at_every_door(path)


@pytest.mark.parametrize("mode", [0, 1])
def test_loose_points_and_lines_are_counted(mode, watched):
    """The reader builds them too, from an array the file need not carry."""
    from kiln.mesh_frame import MeshTooLargeError, declared_mesh_entries, refuse_an_oversized_mesh

    folder, _ = watched
    document = _document()
    document["accessors"] = [{"componentType": 5126, "count": 500, "type": "VEC3"}]
    document["meshes"] = [{"primitives": [{"mode": mode, "attributes": {"POSITION": 0}}]}]
    path = folder / "loose.glb"
    path.write_bytes(_glb(document))
    assert declared_mesh_entries(str(path)) == 500
    document["accessors"][0]["count"] = 7_000_000
    path.write_bytes(_glb(document))
    with pytest.raises(MeshTooLargeError):
        refuse_an_oversized_mesh(str(path))


@pytest.mark.parametrize("name", ["NORMAL", "COLOR_0", "TEXCOORD_0", "_OWN"])
@pytest.mark.parametrize("mode", [0, 1, 4])
def test_an_array_longer_than_its_parts_points_is_refused(mode, name, watched):
    """Many three-point parts sharing one long array copy it once each."""
    folder, _ = watched
    document = _document()
    document["accessors"].append({"componentType": 5126, "count": 100_000, "type": "VEC3"})
    part = {"mode": mode, "attributes": {"POSITION": 0, name: 2}}
    document["meshes"] = [{"primitives": [part] * 24}]
    path = folder / "shared.glb"
    path.write_bytes(_glb(document))
    from kiln.mesh_frame import refuse_an_oversized_mesh

    with pytest.raises(UnreadableMeshError, match="not as long as its points"):
        refuse_an_oversized_mesh(str(path))


def _refused_when_read(path: Path, said: str) -> None:
    from kiln.mesh_frame import load_mesh

    for force in ({}, {"force": "mesh"}):
        with pytest.raises(UnreadableMeshError, match=said):
            load_mesh(str(path), **force)
    _refused_at_every_door(path)


@pytest.mark.parametrize("mode", [4, 5])
@pytest.mark.parametrize("kind", ["VEC2", "VEC3", "VEC4", "MAT4"])
def test_triangles_stored_as_anything_but_single_numbers_are_refused(kind, mode, watched):
    """A small file never opens as more triangles than it says it holds."""
    folder, _ = watched
    document = _document()
    document["accessors"][1] = {"componentType": 5121, "count": 3000, "type": kind}
    document["meshes"][0]["primitives"][0]["mode"] = mode
    path = folder / "model.glb"
    path.write_bytes(_glb(document))
    _refused_when_read(path, "a part's triangles are stored as something else")


@pytest.mark.parametrize("mode", [0, 1, 4, 5])
@pytest.mark.parametrize("kind", ["SCALAR", "VEC2", "VEC4", "MAT4"])
def test_points_that_are_not_three_numbers_each_are_refused(kind, mode, watched):
    folder, _ = watched
    document = _document()
    document["accessors"] = [{"componentType": 5126, "count": 300, "type": kind}]
    document["meshes"] = [{"primitives": [{"mode": mode, "attributes": {"POSITION": 0}}]}]
    path = folder / "model.glb"
    path.write_bytes(_glb(document))
    _refused_when_read(path, "a part's points are stored as something else")


@pytest.mark.parametrize("repeated", ["arrays", "parts", "copies"])
def test_one_array_used_over_and_over_is_counted_each_time(repeated, watched, monkeypatch):
    """A part may carry any number of arrays of its own, all naming one."""
    from kiln import untrusted_gltf
    from kiln.mesh_frame import refuse_an_oversized_mesh

    folder, _ = watched
    monkeypatch.setattr(untrusted_gltf, "MAX_BYTES", 1_000_000)
    document = _document()
    document["accessors"] = [
        {"componentType": 5126, "count": 300, "type": "VEC3"}, {"componentType": 5126, "count": 300, "type": "MAT4"},
    ]
    times = {"arrays": 1, "parts": 1, "copies": 1}
    path = folder / "model.glb"
    for count, refused in ((2, False), (60, True)):
        times[repeated] = count
        part = {"attributes": {"POSITION": 0, **{f"_OWN{i}": 1 for i in range(times["arrays"])}}}
        document["meshes"] = [{"primitives": [part] * times["parts"]}]
        document["nodes"] = [{"mesh": 0}] * times["copies"]
        document["scenes"] = [{"nodes": list(range(times["copies"]))}]
        path.write_bytes(_glb(document))
        if not refused:
            refuse_an_oversized_mesh(str(path))
            continue
        with pytest.raises(UnreadableMeshError, match="unpacks to over 512 MB"):
            refuse_an_oversized_mesh(str(path))


@pytest.mark.parametrize("mode", [2, 3, 6])
def test_a_file_whose_only_part_is_drawn_a_way_kiln_does_not_read_is_refused(mode, watched):
    folder, _ = watched
    document = _document()
    document["meshes"][0]["primitives"][0]["mode"] = mode
    path = folder / "model.glb"
    path.write_bytes(_glb(document))
    _refused_when_read(path, "Kiln can't read it")


def test_parts_with_no_data_behind_them_are_refused(watched):
    folder, _ = watched
    document = _document()
    del document["bufferViews"]
    for accessor in document["accessors"]:
        del accessor["bufferView"]
    path = folder / "model.glb"
    path.write_bytes(_glb(document))
    _refused_when_read(path, "the data its parts are made of is missing")


def test_one_file_named_over_and_over_is_not_read_over_and_over(watched, monkeypatch):
    from kiln import mesh_frame

    folder, _ = watched
    monkeypatch.setattr(mesh_frame, "MAX_ASSET_BYTES_TOTAL", 4 * len(SOLID), raising=False)
    (folder / "own.bin").write_bytes(SOLID)
    document = _document()
    document["buffers"] = [{"byteLength": len(SOLID), "uri": "own.bin"}] * 5
    path = folder / "model.gltf"
    path.write_text(json.dumps(document))
    _refused_at_every_door(path)


def test_views_that_copy_the_same_bytes_are_counted(watched):
    """400 views of one 2 MB buffer unpack to 800 MB from a 2 MB file."""
    folder, _ = watched
    document = _document()
    fat = SOLID + b"\0" * 2_000_000
    document["buffers"] = [{"byteLength": len(fat)}]
    document["bufferViews"] += [{"buffer": 0, "byteOffset": 0, "byteLength": 2_000_000}] * 400
    path = folder / "views.glb"
    path.write_bytes(_glb(document, fat))
    _refused_at_every_door(path)


def test_a_picture_kiln_does_not_draw_is_never_unpacked(watched, monkeypatch):
    """A picture of millions of dots packs into a few KB, and unpacked it is
    held once for every place its part is put."""
    import io

    from PIL import Image, ImageFile

    from kiln.drawable_mesh import stl_copy
    from kiln.local_stage import _payload_for_mesh

    folder, _ = watched
    packed = io.BytesIO()
    Image.new("1", (4000, 4000)).save(packed, "PNG")
    picture = packed.getvalue()
    document = _document()
    document["buffers"] = [{"byteLength": len(SOLID) + len(picture)}]
    document["bufferViews"].append({"buffer": 0, "byteOffset": len(SOLID), "byteLength": len(picture)})
    document["images"] = [{"bufferView": 2, "mimeType": "image/png"}]
    document["textures"] = [{"source": 0}]
    document["materials"] = [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}]
    document["meshes"][0]["primitives"][0]["material"] = 0
    document["nodes"] = [{"mesh": 0, "translation": [i / 50, 0, 0]} for i in range(5)]
    document["scenes"] = [{"nodes": list(range(5))}]
    path = folder / "pictured.glb"
    path.write_bytes(_glb(document, SOLID + picture))
    unpacked: list[int] = []
    real = ImageFile.ImageFile.load
    monkeypatch.setattr(ImageFile.ImageFile, "load", lambda self: (unpacked.append(1), real(self))[1])
    assert _payload_for_mesh(str(path), plate_printer="")["counts"]["triangles"] == 5
    with stl_copy(path):
        pass
    assert unpacked == []


def test_a_packing_kiln_cannot_open_is_named_with_the_way_out(watched):
    from kiln.mesh_frame import load_mesh

    folder, _ = watched
    document = _document()
    document["extensionsRequired"] = document["extensionsUsed"] = ["EXT_meshopt_compression"]
    path = folder / "packed.glb"
    path.write_bytes(_glb(document))
    with pytest.raises(UnreadableMeshError, match="compression turned off"):
        load_mesh(str(path))


_XYZ = b"property float x\nproperty float y\nproperty float z\n"
_LIST = b"property list uchar uint vertex_indices\n"
_TRIANGLE = POINTS + struct.pack("<BIII", 3, 0, 1, 2)


@pytest.mark.parametrize("header, body", [
    (b"element vertex 4000000000\n" + _XYZ + b"element face 1\n" + _LIST, POINTS),
    (b"element vertex 3\n" + _XYZ + b"element face 4000000000\n" + _LIST, POINTS),
    (b"element vertex -3\n" + _XYZ + b"element face 1\n" + _LIST, POINTS),
    (b"element vertex 3\n" + _XYZ + b"element face 2\n" + _LIST, _TRIANGLE),
    (b"element vertex 3\n" + _XYZ + b"element face 1\nproperty list uint uint vertex_indices\n",
     POINTS + struct.pack("<I", 0xFFFFFFFF)),
    (b"element vertex 3\n" + _XYZ + b"element face 1\n" + _LIST, POINTS + struct.pack("<BIII", 3, 0, 1, 99)),
])
def test_a_damaged_or_hostile_ply_is_refused(header, body, watched):
    folder, _ = watched
    path = folder / "model.ply"
    path.write_bytes(b"ply\nformat binary_little_endian 1.0\n" + header + b"end_header\n" + body)
    _refused_at_every_door(path)


_PAD = b"comment " + b"x" * 90 + b"\n"


@pytest.mark.parametrize("header", [
    # its counts lie past any header a person's program writes
    _PAD * 800 + b"element vertex 3\n" + _XYZ + b"element face 1\n" + _LIST,
    # words that look like its end, before the counts
    b"comment not_end_header\n" + b"element vertex 7000000\n" + _XYZ + b"element face 1\n" + _LIST,
    # counts written the other ways a reader takes them
    b"  element vertex 7000000\n" + _XYZ + b"element face 1\n" + _LIST,
    b"element vertex 7_000_000\n" + _XYZ + b"element face 1\n" + _LIST,
    b"element vertex +7000000\n" + _XYZ + b"element face 1\n" + _LIST,
    b"myelement vertex 7000000\n" + _XYZ + b"element face 1\n" + _LIST,
    b"element other 7000000\n" + _XYZ + b"element vertex 3\n" + _XYZ + b"element face 1\n" + _LIST,
])
def test_a_ply_is_counted_on_the_header_its_reader_reads(header, watched, monkeypatch):
    """Refused on the count, before the reader that would build it is called."""
    from kiln import mesh_frame

    def _reader(*_a, **_k):
        raise AssertionError("handed to the reader uncounted")

    folder, _ = watched
    path = folder / "model.ply"
    path.write_bytes(b"ply\nformat binary_little_endian 1.0\n" + header + b"end_header\n" + _TRIANGLE)
    monkeypatch.setattr(mesh_frame.trimesh, "load", _reader)
    with pytest.raises(UnreadableMeshError):
        mesh_frame.refuse_an_oversized_mesh(str(path))


def test_a_ply_with_no_end_to_its_header_is_refused(watched):
    folder, _ = watched
    path = folder / "model.ply"
    path.write_bytes(b"ply\nformat binary_little_endian 1.0\nelement vertex 3\n" + _XYZ)
    _refused_at_every_door(path)


def test_a_ply_of_mixed_faces_is_refused_with_the_way_out(watched):
    """Blender writes a face with as many corners as it was modeled with."""
    from kiln.mesh_frame import load_mesh

    folder, _ = watched
    path = folder / "mixed.ply"
    path.write_bytes(
        b"ply\nformat binary_little_endian 1.0\nelement vertex 3\n" + _XYZ + b"element face 2\n" + _LIST
        + b"end_header\n" + _TRIANGLE + struct.pack("<BIIII", 4, 0, 1, 2, 0)
    )
    with pytest.raises(UnreadableMeshError, match="Triangulated Mesh"):
        load_mesh(str(path))
    _refused_at_every_door(path)
