"""Kiln's frame: Z is up, the way a part stands on the printer bed.

STL and OBJ carry no up axis of their own and 3MF names Z, which is already
Kiln's, so those are read as written (3MF in millimeters, whatever unit the
file names).  glTF (``.glb`` / ``.gltf``), the
format AI model generators and most model sites hand back, is different:
the glTF 2.0 specification defines +Y as up and says the front of an asset
faces +Z.  Read as written, every such model lies on its side.  The letter
a prompt asked for on top lands on a wall, and the height Kiln reports is
really the depth.

:func:`load_mesh` is the door every mesh read in Kiln goes through.  For
glTF it places each part where the file's scene graph puts it, then stands
the whole model up with one rigid turn, (x, y, z) -> (x, -z, y): up becomes
+Z and the front faces -Y, the side Kiln's front view looks at.  A 3MF is
read by Kiln's own standard-library reader, never trimesh's, which needs
packages a plain install does not have.  A PLY keeps its vertex
colors.  Every other format comes back exactly as ``trimesh.load`` returns
it.
"""

from __future__ import annotations

import ast
import contextlib
import os
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import unquote

import numpy as np
import trimesh

from kiln import plain_words as _plain_words
from kiln.mesh_errors import MeshFileMissing, UnreadableMeshError

#: File types whose own specification puts up on +Y.
Y_UP_TYPES = frozenset({"glb", "gltf"})

#: glTF measures in meters (glTF 2.0, "Coordinate System and Units": "The
#: units for all linear distances are meters"); Kiln measures in millimeters.
GLTF_METERS_TO_MM = 1000.0

#: What :func:`load_mesh` multiplied a glTF's numbers by, kept on the scene
#: and the mesh it returns (``metadata[GLTF_SCALE_KEY]``), so a reader that
#: must agree with it -- the arrival note, a face map -- reads the decision
#: rather than making its own.
GLTF_SCALE_KEY = "kiln_gltf_scale"

#: The color each vertex of a glTF part is SHOWN in, as 0-255 RGBA, kept on
#: that part (``vertex_attributes[DISPLAY_COLORS]``) by :func:`load_mesh`.
#: A glTF states its colors in linear light; these are the screen values.
DISPLAY_COLORS = "kiln_display_rgba"

#: glTF -> Kiln: a +90 degree turn about X.  A rotation, never a mirror,
#: so a part's handedness and its threads survive the turn.
GLTF_TO_KILN = (
    (1.0, 0.0, 0.0, 0.0),
    (0.0, 0.0, -1.0, 0.0),
    (0.0, 1.0, 0.0, 0.0),
    (0.0, 0.0, 0.0, 1.0),
)

#: The most one companion file may be.  A mesh file names its own companion
#: files, so every read of one is bounded.
MAX_ASSET_BYTES = 16 * 1024 * 1024

#: The most every companion file of one mesh may add up to, a file named
#: twice counted twice.
MAX_ASSET_BYTES_TOTAL = 512 * 1024 * 1024


#: Mesh entries -- vertices and triangles together -- one read may hold.
#: Read from ``threemf_parser``'s limit, never copied.
try:
    from kiln.threemf_parser import _MAX_KEPT_MESH_ENTRIES as MAX_MESH_ENTRIES
except ImportError:  # pragma: no cover - the parser is part of this package
    MAX_MESH_ENTRIES = 6_000_000

#: Bytes the census reads at a time.  It only counts, so what it holds is
#: this, not the file.
_CENSUS_CHUNK = 1 << 20

#: How much of a 3MF's model part the census reads before it stops counting.
#: Past the budget the answer is already "too large".
_CENSUS_MAX_MODEL_BYTES = 512 * 1024 * 1024


class MeshTooLargeError(UnreadableMeshError):
    """A mesh file declares more mesh than one read may hold.

    A :class:`ValueError`, like every other "this file cannot be read"
    answer in Kiln, so a caller that already declines an unreadable mesh
    declines this one in the same place, with the same wording.
    """


#: A 3MF's vertex or triangle element, whatever namespace prefix it carries.
#: Anchored on the character immediately BEFORE the element's own name --
#: ``<`` when it has no prefix, ``:`` when it has one -- so a prefix of any
#: length is matched and the match stays ten bytes.
_MESH_ELEMENT_RE = re.compile(rb"[<:](?:vertex|triangle)[\s/>]")

#: Longest run :data:`_MESH_ELEMENT_RE` can match, so a chunk boundary
#: cannot hide one.
_MESH_ELEMENT_MAX = 1 + len("triangle") + 1


#: How much of an XML part is read to see what it is written in.
_ENCODING_WINDOW = 256

#: Byte orders a BOM announces that this census cannot read.
_WIDE_BOMS = (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")

#: The ``encoding="..."`` of an XML declaration.
_XML_ENCODING_RE = re.compile(rb"""encoding\s*=\s*["']([\w.\-]+)["']""", re.I)

#: What the byte census can read: ASCII's own spellings, where an element
#: name is the same bytes as its text.
_BYTE_ENCODINGS = frozenset({"utf-8", "utf8", "us-ascii", "ascii"})


def _counts_as_utf8(opening: bytes) -> bool:
    """Whether *opening* is XML this census can count by its bytes.

    A part in UTF-16 spells ``<vertex`` as ``<\\x00v\\x00e\\x00...``, which a
    byte pattern cannot match while the reader decodes it and reads every
    element -- so the census has to know it cannot count, rather than
    counting nothing and calling that none.
    """
    if opening.startswith(_WIDE_BOMS):
        return False
    if opening.startswith(b"\xef\xbb\xbf"):  # a UTF-8 BOM is still UTF-8
        return True
    body = opening[3:] if opening.startswith(b"\xef\xbb\xbf") else opening
    found = _XML_ENCODING_RE.search(body)
    if found is not None:
        return found.group(1).decode("ascii", "ignore").lower() in _BYTE_ENCODINGS
    # No declaration, so XML's own default is UTF-8 -- but only say so when
    # the opening positively reads as ASCII-compatible XML: it starts with
    # "<" and holds no NUL.
    return b"\x00" not in body and body.lstrip()[:1] == b"<"


def _count_matches(fh: Any, pattern: re.Pattern[bytes], ceiling: int,
                   overlap: int, opening: bytes = b"") -> int:
    """How many times *pattern* matches in the rest of *fh*, counted a chunk
    at a time and stopped once *ceiling* is passed.

    Chunks overlap by *overlap* bytes so a match split across a boundary is
    found, and the overlap is excluded from the next count so it is found
    exactly once.
    """
    total = 0
    tail = b""
    first = opening
    while True:
        chunk, first = (first, b"") if first else (fh.read(_CENSUS_CHUNK), b"")
        if not chunk:
            return total
        window = tail + chunk
        # Matches wholly inside the carried-over tail were counted last
        # round; count only those reaching into the new bytes.
        start = max(0, len(tail) - overlap)
        total += sum(1 for _ in pattern.finditer(window, start))
        if total > ceiling:
            return total
        tail = window[-overlap:] if overlap else b""


#: Bytes the OBJ census reads at a time, smaller than :data:`_CENSUS_CHUNK`
#: because the census splits each chunk into words.
_LINE_CHUNK = 1 << 16

#: Letters that make a longer OBJ keyword out of a leading ``v`` or ``f``
#: (``vn``, ``vt``, ``vp``).  Anything else after them is a separator to
#: some reader, so the census counts the line.
_OBJ_WORD_TAIL = re.compile(rb"[A-Za-z]")


def _obj_line_kind(head: bytes) -> bytes:
    """What an OBJ line beginning with *head* declares: ``b"v"`` a vertex,
    ``b"f"`` a face, ``b"?"`` neither.

    A leading ``v`` or ``f`` followed by anything that is not a letter is
    the keyword itself however it is separated -- a space, a tab, a form
    feed.
    """
    first = head[:1]
    if first not in (b"v", b"f"):
        return b"?"
    if _OBJ_WORD_TAIL.match(head[1:2] or b" "):
        return b"?"  # vn, vt, vp -- not a geometric vertex
    return first


def _entries_for_line(kind: bytes, corners: int) -> int:
    """What one finished OBJ line adds to the census."""
    if kind == b"v":
        return 1
    if kind == b"f" and corners:
        # A reader fans an n-corner face into n-2 triangles.
        return max(1, corners - 2)
    return 0


def _census_obj(fh: Any, ceiling: int) -> int:
    """Vertices and triangles an OBJ declares, counted as it streams.

    Never holds a whole line, so memory stays flat even when an OBJ puts
    its whole mesh on one face line; a face already past the ceiling stops
    the count mid-line.
    """
    total = 0
    kind: bytes | None = None   # the line in progress
    head = b""                  # its first bytes, when a chunk split them
    corners = 0                 # words seen so far on a face line
    mid_word = False            # the last chunk ended inside a word
    line_last = b""             # last byte of the line in progress

    while True:
        chunk = fh.read(_LINE_CHUNK)
        if not chunk:
            break
        pieces = chunk.split(b"\n")
        for index, piece in enumerate(pieces):
            if index:
                # A newline ended the line before this one -- unless that
                # line ended in a backslash, which continues it, so a face
                # spread over many lines is counted whole.  Decided from the
                # last byte of the line wherever it fell, including across a
                # chunk boundary.
                if line_last == b"\\":
                    mid_word = False  # the mark separates the two halves
                else:
                    total += _entries_for_line(kind or b"?", corners)
                    if total > ceiling:
                        return total
                    kind, head, corners, mid_word = None, b"", 0, False
                line_last = b""
            stripped = piece.rstrip(b"\r")
            line_last = stripped[-1:] or line_last
            if kind is None:
                probe = head + piece
                if len(probe) < 2 and index == len(pieces) - 1:
                    head = probe  # not enough yet to tell; carry it
                    continue
                kind, head, piece = _obj_line_kind(probe), b"", probe[1:]
                if kind != b"f":
                    continue
            elif kind != b"f":
                continue
            # What is left of this piece after the keyword, without the
            # trailing backslash, which is the continuation mark and not a
            # corner.  Taken from ``piece`` and not ``stripped``, because a
            # face's FIRST piece has had its keyword removed above.
            counted = piece.rstrip(b"\r")
            if counted.endswith(b"\\"):
                counted = counted[:-1]
            words = len(counted.split())
            if mid_word and counted[:1] and not counted[:1].isspace():
                words -= 1  # one word straddled the chunk boundary
            corners += max(0, words)
            mid_word = bool(counted) and not counted[-1:].isspace()
            if corners - 2 > ceiling:
                return corners
    return total + _entries_for_line(kind or b"?", corners)


def _census_3mf(path: str, ceiling: int) -> int | None:
    """Vertices and triangles a 3MF's model parts declare, read through the
    archive guard without holding the mesh."""
    try:
        from kiln.threemf_parser import open_untrusted_zip
        from kiln.untrusted_zip import UntrustedArchiveError
    except ImportError:  # pragma: no cover - part of this package
        return None
    try:
        with open_untrusted_zip(path) as zf:
            members = [
                info for info in zf.infolist()
                if info.filename.lower().endswith(".model")
            ]
            if not members:
                return None
            total = 0
            for info in members:
                if info.file_size > _CENSUS_MAX_MODEL_BYTES:
                    # It declares more than the census will read, so it
                    # declares more than the budget either way.
                    return ceiling + 1
                with zf.open(info) as fh:
                    opening = fh.read(_ENCODING_WINDOW)
                    if not _counts_as_utf8(opening):
                        # A part in an encoding the byte census cannot
                        # read (``<\x00v\x00`` in UTF-16) is refused rather
                        # than counted as nothing.
                        return ceiling + 1
                    total += _count_matches(
                        fh, _MESH_ELEMENT_RE, ceiling, _MESH_ELEMENT_MAX,
                        opening=opening,
                    )
                if total > ceiling:
                    return total
            return total
    except UntrustedArchiveError:
        # Kiln's archive guard will not open it at all -- too many members,
        # or it declares more than the guard unpacks -- so it is refused
        # here too, never passed on as "not counted".
        return ceiling + 1
    except Exception:  # noqa: BLE001 - an unreadable archive is the reader's to report
        return None


#: A facet of an ASCII STL, followed by any whitespace.
_STL_FACET_RE = re.compile(rb"facet\s")


#: How much of a PLY is read for its header.
_PLY_HEADER_BYTES = 1 << 16


def _ply_header(path: str | os.PathLike[str]) -> list[list[str]]:
    """A PLY's header, each line as its words, up to the line that ends it
    (the reader's own reading of it, so what is counted is what it loads)."""
    with open(path, "rb") as fh:
        head = fh.read(_PLY_HEADER_BYTES)
    lines: list[list[str]] = []
    for raw in head.split(b"\n")[:-1]:
        words = raw.decode("utf-8", "replace").split()
        if "end_header" in words:
            return lines
        lines.append(words)
    raise UnreadableMeshError("This PLY file is damaged: its description has no end Kiln can find.")


def _census_ply(path: str) -> int:
    """Vertices, faces and anything else a PLY's header says it holds."""
    total = 0
    for words in _ply_header(path):
        if not words or "element" not in words[0]:
            continue
        try:
            count = int(words[2])
        except (IndexError, ValueError):
            count = -1
        if count < 0:
            raise UnreadableMeshError("This PLY file is damaged: one of its counts isn't a whole number.")
        total += count
    return total


def declared_mesh_entries(path: str, file_type: str | None = None) -> int | None:
    """How many vertices and triangles the mesh file at *path* declares, or
    ``None`` when this format has no cheap census.

    *file_type* wins when given, as it does for ``trimesh.load``; otherwise
    the path's suffix decides.

    ``None`` means "not counted", never "none": a format the census cannot
    read cheaply is read as written.  The counts are what the FILE claims,
    read from a header or a byte count rather than the mesh.

    :raises UnreadableMeshError: a glTF or PLY whose own description is
        damaged, or a glTF that asks a reader for more than it can finish
        (:mod:`kiln.untrusted_gltf`).
    """
    if file_type is None:
        try:
            kind = os.path.splitext(path)[1]
        except (AttributeError, TypeError):
            return None
    else:
        kind = file_type
    kind = str(kind).lower().lstrip(".")
    ceiling = MAX_MESH_ENTRIES
    try:
        if kind == "stl":
            with open(path, "rb") as fh:
                head = fh.read(84)
                if len(head) == 84 and not head.lstrip()[:5].lower().startswith(b"solid"):
                    # Binary: the triangle count is in the header, so this
                    # costs 84 bytes however large the claim.
                    return int.from_bytes(head[80:84], "little", signed=False)
                fh.seek(0)
                return _count_matches(fh, _STL_FACET_RE, ceiling, len("facet") + 1)
        if kind == "obj":
            with open(path, "rb") as fh:
                return _census_obj(fh, ceiling)
        if kind == "3mf":
            return _census_3mf(path, ceiling)
        if kind == "ply":
            return _census_ply(path)
        if kind in Y_UP_TYPES:
            from kiln.untrusted_gltf import declared_entries

            return declared_entries(path, ceiling)
    except OSError:
        return None
    return None


def refuse_an_oversized_mesh(path: Any, file_type: str | None = None) -> None:
    """Refuse *path* when it declares more mesh than one read may hold.

    :raises MeshTooLargeError: past :data:`MAX_MESH_ENTRIES`.
    :raises UnreadableMeshError: a glTF or PLY refused by :func:`declared_mesh_entries`.
    """
    try:
        text = os.fspath(path)
    except TypeError:
        return
    if not isinstance(text, str):
        return
    declared = declared_mesh_entries(text, file_type)
    if declared is not None and declared > MAX_MESH_ENTRIES:
        raise MeshTooLargeError(
            f"{os.path.basename(text)} declares {declared} vertices and "
            f"triangles, more than the {MAX_MESH_ENTRIES} Kiln reads at once. "
            "Simplify it, or split it into parts, in the program that made it."
        )


class BesideTheFileResolver(trimesh.resolvers.FilePathResolver):
    """Reads a mesh's companion files from the mesh's OWN folder, and no
    further.

    A mesh file names the files it needs: an OBJ names its MTL
    (``mtllib``), an MTL names its texture (``map_Kd``), a ``.gltf`` names
    its buffers.  Those names are written inside the file by whoever made
    it, and the reader opens them while it reads the mesh.  When the mesh
    came up an upload door, the names are a stranger's: ``mtllib
    /etc/passwd``, a walk up out of the folder, a device that never ends.
    trimesh's own resolver joins the name onto the folder, and
    :func:`os.path.join` with an absolute right-hand side returns that
    absolute path -- so the name decides what is read.

    This resolver answers a name only with a real file inside the folder
    the mesh was read from, at most :data:`MAX_ASSET_BYTES`.  Anything else
    raises :class:`OSError`, which is what every reader already treats as
    "that companion file is not there": the mesh still loads, with its
    triangles and its shape, and only the decoration that pointed outside
    is missing.

    Real files keep working, which is the other half of the job.  A name
    may point into a subfolder of the mesh's folder (``materials/part.mtl``).
    And where the name does not resolve as written, its last component is
    tried inside the folder, split on BOTH separators -- a real exporter
    writes the path the file had on its own machine
    (``mtllib C:\\Users\\sam\\part.obj.mtl``) while the file itself arrives
    beside the mesh.

    No name is answered with another model: a mesh's files are its points and
    its pictures, and a reader that cannot parse a ``.gltf`` asks for a
    ``model.gltf`` in its place.
    """

    def __init__(self, source: str) -> None:
        super().__init__(source)
        #: Bytes handed out so far, shared with every resolver made from this one.
        self._handed_out = [0]

    def _confined(self, candidate: str) -> str | None:
        """*candidate* resolved inside this resolver's folder, or ``None``.

        Resolved with :func:`os.path.realpath` before the comparison, so a
        link that sits inside the folder and lands outside it is outside.
        """
        root = os.path.realpath(self.parent)
        full = os.path.realpath(os.path.join(root, candidate))
        if full != root and not full.startswith(root + os.sep):
            return None
        return full

    def _candidates(self, name: str) -> list[str]:
        text = str(name).strip()
        if not text:
            return []
        out: list[str] = []
        # A glTF writes a name as a web address does ("my%20part.bin").
        for spelled in dict.fromkeys((text, unquote(text))):
            out += [spelled, spelled.lstrip("/\\")]
            last = spelled.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
            if last:
                out.append(last)
        return out

    def get(self, name: str) -> bytes:
        """The bytes of the companion file *name*, read from this folder.

        :raises OSError: when *name* names nothing in this folder, lands
            outside it, is not a regular file, is another model, is larger than
            :data:`MAX_ASSET_BYTES`, or takes the mesh's files past
            :data:`MAX_ASSET_BYTES_TOTAL`.
        """
        for candidate in self._candidates(name):
            if os.path.splitext(candidate)[1].lower().lstrip(".") in Y_UP_TYPES:
                break
            # A candidate that is absolute, or walks up, resolves outside
            # the folder and is simply not a candidate.
            full = self._confined(candidate)
            if full is None or not os.path.isfile(full):
                continue
            if os.path.getsize(full) > MAX_ASSET_BYTES:
                raise OSError(
                    f"{os.path.basename(full)} is larger than the "
                    f"{MAX_ASSET_BYTES // (1024 * 1024)} MB Kiln reads for a "
                    "file a model names"
                )
            if self._handed_out[0] + os.path.getsize(full) > MAX_ASSET_BYTES_TOTAL:
                raise OSError(
                    f"the files this model names add up to more than the "
                    f"{MAX_ASSET_BYTES_TOTAL // (1024 * 1024)} MB Kiln reads for one model"
                )
            with open(full, "rb") as fh:
                # Bounded even though the size was just checked: the size
                # and the read are two moments, and this one is the one
                # that spends the memory.
                data = fh.read(MAX_ASSET_BYTES)
                self._handed_out[0] += len(data)
                return data
        raise FileNotFoundError(
            f"the model names {str(name)[:120]!r}, which is not beside it"
        )

    def namespaced(self, namespace: str) -> BesideTheFileResolver:
        """A resolver for a subfolder of this one -- confined in its turn,
        so the guard does not end one level down."""
        inner = self._confined(str(namespace)) if str(namespace).strip() else None
        if inner is None or not os.path.isdir(inner):
            # Nothing to descend into: a resolver on this folder answers
            # every name the same way, which is the honest fallback.
            inner = self.parent
        below = BesideTheFileResolver(inner)
        below._handed_out = self._handed_out
        return below


def _confined_resolver(source: Any) -> BesideTheFileResolver | None:
    """A :class:`BesideTheFileResolver` for *source*, or ``None`` when
    *source* is not a path on this disk (a file object carries no folder, so
    there is nothing for a reader to open beside it)."""
    try:
        path = os.fspath(source)
    except TypeError:
        return None
    if not isinstance(path, str) or not os.path.exists(path):
        return None
    try:
        return BesideTheFileResolver(path)
    except (OSError, ValueError):
        return None


#: File types :func:`load_mesh` reads with Kiln's own reader.
OWN_READER_TYPES = frozenset({"3mf"})


def _kind(source: Any, file_type: str | None) -> str:
    """*file_type* when given, else the suffix of *source*; lower case, no dot.
    A file object with no *file_type* has no kind."""
    if file_type is None:
        try:
            file_type = os.path.splitext(os.fspath(source))[1]
        except TypeError:
            return ""
    return str(file_type).lower().lstrip(".")


def is_y_up(source: Any, file_type: str | None = None) -> bool:
    """Whether *source* is a format that puts up on +Y.

    *file_type* wins when given, as it does for ``trimesh.load``; otherwise
    the path's suffix decides.  A file object with no *file_type* is not one.
    """
    return _kind(source, file_type) in Y_UP_TYPES


def is_3mf(source: Any, file_type: str | None = None) -> bool:
    """Whether *source* is read as a 3MF: *file_type* when given, as for
    ``trimesh.load``, otherwise the path's suffix."""
    return _kind(source, file_type) in OWN_READER_TYPES


def _load_3mf(source: Any, kwargs: dict[str, Any]) -> Any:
    """A 3MF read with Kiln's own reader, in the shape ``trimesh.load``
    returns for one: a Scene (``force="mesh"``: one Trimesh with every
    placement applied), one geometry per object under its name, one node
    per build item and component, in millimeters.  ``process`` and
    ``validate`` reach each geometry as they would through trimesh; the
    other loader arguments (a resolver, materials) have nothing to act on
    in a 3MF's geometry.

    A file object is copied to a temporary file first, so the archive
    guard and the size census see it as they see a path.  The build is
    expanded under the limits Kiln's 3MF readers share: placements, how
    deep components nest, and the mesh every copy adds together.

    :raises MeshTooLargeError: past those limits, or a component that
        contains itself.
    :raises ValueError: an archive that is not a readable 3MF.
    """
    import shutil
    import tempfile
    from pathlib import Path

    from kiln.mesh_payload import _load_3mf_stdlib
    from kiln.threemf_parser import _3MF_UNIT_TO_MM, ModelBudgetExceeded

    mesh_args = {key: kwargs[key] for key in ("process", "validate") if key in kwargs}
    try:
        path = os.fspath(source)
    except TypeError:
        path = None
    try:
        if isinstance(path, str):
            scene = _load_3mf_stdlib(Path(path), **mesh_args)
        else:
            with tempfile.TemporaryDirectory(prefix="kiln_3mf_") as folder:
                spooled = os.path.join(folder, "model.3mf")
                with open(spooled, "wb") as out:
                    shutil.copyfileobj(source, out)
                refuse_an_oversized_mesh(spooled, "3mf")
                scene = _load_3mf_stdlib(Path(spooled), **mesh_args)
    except ValueError as exc:
        if isinstance(exc.__cause__, ModelBudgetExceeded):
            # More than one read may hold once every copy the build places
            # is counted: the same refusal as a file too large as written.
            raise MeshTooLargeError(_plain_words.sentence(exc)) from exc
        raise
    unit = str(scene.metadata.get("units") or "millimeter").strip().lower()
    to_mm = _3MF_UNIT_TO_MM.get(unit)
    if to_mm is not None:
        if to_mm != 1.0:
            scene = scene.scaled(to_mm)
        unit = "millimeter"
    scene.metadata["units"] = unit
    for geometry in scene.geometry.values():
        geometry.metadata["units"] = unit
    if kwargs.get("force") == "mesh":
        return scene.to_mesh()
    return scene


def gltf_unit_scale(largest_as_written: float) -> float:
    """What a glTF's numbers are multiplied by to be millimeters: ``1000``
    when, read in meters as its format says, the file is a printable part,
    else ``1``.

    A glTF's numbers are meters by its own specification, so a 50 mm part
    saved to it arrives as 0.05, and a stage that draws those numbers as
    millimeters shows a speck.  Read as meters,
    such a file is a part between the sizes Kiln prints
    (``_PRINTABLE_MIN_MM`` to ``_PRINTABLE_MAX_MM``, 1 mm to 1000 mm), and
    that is the reading.  A glTF whose numbers already make a printable
    part as written -- or make a building read as meters -- was saved in
    millimeters whatever its format says, and is read as written.  The
    arrival note says when a file was read in meters, and when a small file
    could have been meant in meters (:mod:`kiln.arrival`).  Pure, so the
    rule is tested on numbers alone; :func:`load_mesh` applies it, except to
    a file whose arrival note says its numbers are no real size (a
    generator asked for a shape, not a size), which has no unit to read it
    in and is read as written.
    """
    from kiln.generation.validation import _PRINTABLE_MAX_MM, _PRINTABLE_MIN_MM

    in_mm = largest_as_written * GLTF_METERS_TO_MM
    return GLTF_METERS_TO_MM if _PRINTABLE_MIN_MM <= in_mm <= _PRINTABLE_MAX_MM else 1.0


def gltf_read_scale(source: Any) -> float:
    """The scale :func:`load_mesh` applies to the glTF at *source*, from the
    file alone (``1.0`` for a file that is not glTF, or holds no mesh).
    For a door that has the file but not the scene it was read into; it
    reads the scene the same way :func:`load_mesh` does, so the two cannot
    disagree."""
    if not is_y_up(source, None):
        return 1.0
    refuse_an_oversized_mesh(source, None)
    kwargs: dict[str, Any] = {}
    resolver = _confined_resolver(source)
    if resolver is not None:
        kwargs["resolver"] = resolver
    return _gltf_scale_for(source, _read_gltf_scene(source, kwargs))


def _gltf_scale_for(source: Any, scene: Any) -> float:
    """The scale :func:`load_mesh` reads the glTF *scene* from *source* at:
    :func:`gltf_unit_scale` of its extent as written, or 1 for a file whose
    arrival note says its numbers are no real size (a generator asked for a
    shape, not a size: such numbers are in no unit, meters included)."""
    if isinstance(source, (str, os.PathLike)):
        from kiln.arrival import read

        note = read(os.fspath(source))
        if note is not None and note.real_size is False:
            return 1.0
    return _gltf_scene_scale(scene)


def _read_gltf_scene(source: Any, kwargs: dict[str, Any]) -> Any:
    """A glTF's scene as written, before Kiln's frame: its meshes where its
    scene graph places them, and, for a file whose scene places none of them
    (some minimal writers leave the node list out), each mesh where it is
    written rather than none at all."""
    scene = trimesh.load_scene(source, **kwargs)
    if scene.geometry and not scene.graph.nodes_geometry:
        for name in scene.geometry:
            scene.graph.update(frame_to=name, geometry=name)
    return scene


def _gltf_scene_scale(scene: Any) -> float:
    """:func:`gltf_unit_scale` of a loaded glTF scene's largest extent, as written."""
    if not scene.geometry:
        return 1.0
    extents = scene.extents
    if extents is None or not len(extents):
        return 1.0
    return gltf_unit_scale(float(max(extents)))


def load_mesh(source: Any, **kwargs: Any) -> Any:
    """``trimesh.load`` in Kiln's frame: same arguments, same return types.

    A glTF file comes back with its parts where its scene graph places them,
    turned Z-up, and in millimeters: its numbers are meters by its format,
    and are read so when that makes a printable part
    (:func:`gltf_unit_scale`); the scale applied is on the result's
    ``metadata[GLTF_SCALE_KEY]``.  A glTF file whose scene places none of its meshes (some
    minimal writers leave the node list out) has them read where they are
    written, rather than coming back as an empty model.

    The companion files the mesh names -- its MTL, its textures, its
    buffers -- are read from the mesh's own folder and nowhere else, because
    those names were written by whoever made the file
    (:class:`BesideTheFileResolver`).  A caller that passes its own
    ``resolver`` keeps it.

    A 3MF is read by Kiln's own reader on every install, never by
    trimesh's, which needs packages a plain install does not have
    (:func:`_load_3mf`): the Scene trimesh would return, each object under
    its name and each build item and component where the file places it,
    in millimeters whatever unit the file was written in.

    A file declaring more mesh than one read may hold is refused before any
    of that memory is spent (:func:`refuse_an_oversized_mesh`), at the limit
    Kiln's own 3MF reader already uses.

    :raises MeshTooLargeError: past :data:`MAX_MESH_ENTRIES`.
    :raises MeshFileMissing: a path with no file at it.
    :raises ValueError: a 3MF that is not a readable archive.
    """
    if isinstance(source, (str, os.PathLike)) and not os.path.exists(source):
        raise MeshFileMissing(f"No file at {os.fspath(source)}")
    refuse_an_oversized_mesh(source, kwargs.get("file_type"))
    if is_3mf(source, kwargs.get("file_type")):
        return _load_3mf(source, kwargs)
    if isinstance(source, (str, os.PathLike)):
        # A file that carries material colors: the reply of whichever door
        # read it says they were seen (:mod:`kiln.colored_model`).
        from kiln.colored_model import note_colors

        note_colors(source)
    if "resolver" not in kwargs:
        resolver = _confined_resolver(source)
        if resolver is not None:
            kwargs["resolver"] = resolver
    if _kind(source, kwargs.get("file_type")) == "ply":
        return _load_ply(source, kwargs)
    if not is_y_up(source, kwargs.get("file_type")):
        return trimesh.load(source, **kwargs)
    force = kwargs.pop("force", None)
    with _reading("gltf"):
        scene = _read_gltf_scene(source, kwargs)
        _refuse_missing_points(scene)
        _note_display_colors(scene, source)
    scale = _gltf_scale_for(source, scene)
    frame = [[v * (scale if column < 3 else 1.0) for column, v in enumerate(row)] for row in GLTF_TO_KILN]
    with _reading("gltf"):
        scene.apply_transform(frame)  # raises for a scene that placed nothing the reader builds
    scene.metadata[GLTF_SCALE_KEY] = scale
    if force != "mesh":
        return scene
    mesh = scene.to_mesh()
    mesh.metadata[GLTF_SCALE_KEY] = scale
    return mesh


def linear_to_display(channels: Any) -> Any:
    """Linear-light color channels (0..1) as the 0..255 values a screen
    shows (the sRGB transfer function)."""
    c = np.clip(np.nan_to_num(np.asarray(channels, dtype=np.float64), posinf=1.0, neginf=0.0), 0.0, 1.0)
    shown = np.where(c <= 0.0031308, 12.92 * c, 1.055 * c ** (1 / 2.4) - 0.055)
    return np.round(shown * 255).astype(np.uint8)


def _shown_rgba(linear: Any) -> Any:
    """Linear RGB or RGBA colors, one row each, as 0-255 RGBA on a screen
    (glTF's alpha is not a light value and is only scaled)."""
    linear = np.atleast_2d(np.asarray(linear, dtype=np.float64))
    shown = np.full((len(linear), 4), 255, dtype=np.uint8)
    shown[:, :3] = linear_to_display(linear[:, :3])
    if linear.shape[1] > 3:
        shown[:, 3] = np.round(np.clip(np.nan_to_num(linear[:, 3], nan=1.0), 0.0, 1.0) * 255)
    return shown


#: A material written the older way, which trimesh turns into today's.
_OLDER_SURFACE = "KHR_materials_pbrSpecularGlossiness"


def _linear_factor(material: Any, stated: dict[str, Any] | None) -> list[float] | None:
    """A glTF material's flat color in linear light, or ``None`` when its
    color comes from an image (a texture is not one color).

    *stated* is the material as the file writes it; its numbers are read
    unrounded.  Without it, trimesh's copy, rounded to steps of 255, is.  A
    material that states no color is white (glTF 2.0).
    """
    if any(getattr(material, name, None) is not None for name in ("baseColorTexture", "image")):
        return None
    if stated is not None and _OLDER_SURFACE not in (stated.get("extensions") or {}):
        surface = stated.get("pbrMetallicRoughness") or {}
        if "baseColorTexture" in surface:
            return None
        return [float(v) for v in surface.get("baseColorFactor") or (1.0, 1.0, 1.0, 1.0)]
    rounded = getattr(material, "baseColorFactor", None)
    return [1.0] * 4 if rounded is None else [float(v) / 255.0 for v in rounded]


def _linear_vertex_colors(geometry: Any) -> Any | None:
    """The colors a glTF part states per vertex, in linear light, or ``None``."""
    colors = geometry.visual.vertex_colors if geometry.visual.kind == "vertex" else None
    for held in (getattr(geometry.visual, "vertex_attributes", None), geometry.vertex_attributes):
        if colors is None and held is not None:
            colors = held.get("color")
    if colors is None:
        return None
    colors = np.asarray(colors)
    if colors.ndim != 2 or colors.shape[0] != len(geometry.vertices) or colors.shape[1] not in (3, 4):
        return None
    if colors.dtype.kind in "iu":
        return colors / float(np.iinfo(colors.dtype).max)
    return colors


def _note_display_colors(scene: Any, source: Any = None) -> None:
    """Keep the color each vertex of a glTF is shown in on its geometry
    (:data:`DISPLAY_COLORS`): the part's material color, times the colors it
    states per vertex.  A part colored by an image has none."""
    from kiln.untrusted_gltf import part_materials, read_document

    stated: list[dict[str, Any] | None] = []
    if isinstance(source, (str, os.PathLike)):
        stated = part_materials(read_document(source))
    parts = list(scene.geometry.values())
    if len(stated) != len(parts):
        stated = [None] * len(parts)
    for part, written in zip(parts, stated, strict=True):
        if not isinstance(part, trimesh.Trimesh) or not len(part.vertices):
            continue
        part.vertex_attributes.pop(DISPLAY_COLORS, None)  # a file may carry one of its own
        material = getattr(part.visual, "material", None)
        vertex = _linear_vertex_colors(part)
        if material is None and written is None and vertex is None:
            continue
        factor = _linear_factor(material, written)
        if factor is None or len(factor) not in (3, 4):
            continue
        linear = np.tile(np.asarray(factor + [1.0] * (4 - len(factor))), (len(part.vertices), 1))
        if vertex is not None:
            linear[:, : vertex.shape[1]] *= vertex
        part.vertex_attributes[DISPLAY_COLORS] = _shown_rgba(linear)


def _refuse_missing_points(loaded: Any) -> None:
    """Refuse a mesh whose triangles name points it does not hold."""
    for part in loaded.geometry.values() if isinstance(loaded, trimesh.Scene) else (loaded,):
        faces = getattr(part, "faces", None)
        if faces is not None and len(faces) and int(np.max(faces)) >= len(part.vertices):
            raise UnreadableMeshError("This file is damaged: its triangles name points it doesn't hold.")


#: What reading a file that is not what its name says can raise.
_READER_ERRORS = (
    ValueError, TypeError, KeyError, IndexError, AttributeError, AssertionError, OverflowError,
    RecursionError, NotImplementedError,
)


@contextlib.contextmanager
def _reading(kind: str) -> Iterator[None]:
    """One plain refusal for whatever a reader raises on a damaged file."""
    try:
        yield
    except UnreadableMeshError:
        raise
    except _READER_ERRORS as exc:
        if kind == "ply" and "unexpected length" in str(exc):
            raise UnreadableMeshError(
                "Kiln can't read this PLY: its faces don't all have the same number of corners, or "
                "it is cut short. Export it again made of triangles only (in Blender, tick "
                "Triangulated Mesh), or as GLB or STL."
            ) from exc
        raise UnreadableMeshError(
            f"This {'PLY' if kind == 'ply' else 'glTF'} file is damaged or incomplete, so Kiln can't read it."
        ) from exc


def _load_ply(source: Any, kwargs: dict[str, Any]) -> Any:
    """A PLY as trimesh reads it, its vertex colors kept when the file also
    maps a picture it does not name (Blender writes both)."""
    with _reading("ply"):
        mesh = trimesh.load(source, **kwargs)
        if isinstance(mesh, trimesh.Trimesh):
            _refuse_missing_points(mesh)
            colors = mesh.vertex_attributes.get("color")
            mapped = mesh.visual.kind == "texture" and np.shape(colors)[:1] == (len(mesh.vertices),)
            if mapped and isinstance(source, (str, os.PathLike)) and not any("texturefile" in word.lower() for line in _ply_header(source) for word in line):
                mesh.visual = trimesh.visual.ColorVisuals(mesh=mesh, vertex_colors=colors)
        return mesh


def stand_up_gltf_frame_obj(path: str) -> None:
    """Rewrite, in place, an OBJ written in glTF's frame into Kiln's.

    An OBJ names no up axis, so :func:`load_mesh` reads it as written.  Some
    makers write theirs in glTF's frame anyway (+Y up, front toward +Z), and
    read as written such a model lies on its back.  A door that knows its OBJ
    came from one of them calls this as the file lands, so every later read
    gets the part standing.  The same turn as :data:`GLTF_TO_KILN`, applied
    to positions (``v``) and normals (``vn``) only: faces, texture
    coordinates, groups and the MTL reference are copied untouched, so the
    textures still map.
    """
    tmp = f"{path}.turning"
    with open(path, "rb") as src, open(tmp, "wb") as dst:
        for line in src:
            parts = line.split()
            if len(parts) >= 4 and parts[0] in (b"v", b"vn"):
                try:
                    x, y, z = (float(p) for p in parts[1:4])
                except ValueError:
                    dst.write(line)
                    continue
                # (x, y, z) -> (x, -z, y); any trailing values (vertex
                # colors) ride along unchanged.
                turned = [parts[0], repr(x).encode(), repr(-z).encode(), repr(y).encode()]
                dst.write(b" ".join(turned + parts[4:]) + b"\n")
            else:
                dst.write(line)
    os.replace(tmp, path)


#: trimesh's file readers.  Calling one directly skips the turn above.
_READERS = frozenset({"load", "load_mesh", "load_scene"})


def unrouted_loads(source: str) -> list[int]:
    """Lines in *source* that open a mesh with trimesh directly.

    Each one reads a glTF file lying on its side unless it goes through
    :func:`load_mesh`.  A line that must see the file exactly as written (a
    fingerprint of its bytes, say) says why with a ``raw frame:`` comment
    and is not listed.  Both repositories' tests run this over their trees.
    """
    tree = ast.parse(source)
    lines = source.splitlines()
    aliases = {"trimesh"} | {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "trimesh" and alias.asname
    }
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            hit = node.module == "trimesh" and any(a.name in _READERS for a in node.names)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            root = node.func.value
            while isinstance(root, ast.Attribute):
                root = root.value
            hit = node.func.attr in _READERS and isinstance(root, ast.Name) and root.id in aliases
        else:
            continue
        if hit and "raw frame:" not in lines[node.lineno - 1]:
            found.append(node.lineno)
    return sorted(found)


#: Names that reach trimesh's own 3MF reader: its module, its function, and
#: the table trimesh picks a reader from.
_THREEMF_READER_NAMES = frozenset({"threemf", "load_3MF", "mesh_loaders", "_three_loaders"})


def _names_a_non_3mf_type(call: ast.Call) -> bool:
    """Whether *call* passes a literal ``file_type`` that is not a 3MF."""
    return any(
        keyword.arg == "file_type"
        and isinstance(keyword.value, ast.Constant)
        and isinstance(keyword.value.value, str)
        and keyword.value.value.lower().lstrip(".") not in OWN_READER_TYPES
        for keyword in call.keywords
    )


def threemf_reads_around_the_door(source: str) -> list[int]:
    """Lines in *source* that could hand a 3MF to trimesh's own reader.

    That reader needs packages a plain install does not have, so a 3MF is
    read only by :func:`load_mesh`.  Listed: any reference to trimesh's 3MF
    reader or its reader table, an import of trimesh's readers, and any
    direct trimesh read -- a ``raw frame:`` line included -- unless it names
    a ``file_type`` that is not 3MF.  Nothing exempts a line.  Both
    repositories' tests run this over their trees.
    """
    tree = ast.parse(source)
    aliases = {"trimesh"} | {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.name == "trimesh" and alias.asname
    }
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            parts = (node.module or "").split(".")
            hit = parts[0] == "trimesh" and (
                bool(_THREEMF_READER_NAMES & set(parts))
                or any(a.name in _READERS | _THREEMF_READER_NAMES for a in node.names)
            )
        elif isinstance(node, ast.Import):
            hit = any(
                alias.name.split(".")[0] == "trimesh"
                and bool(_THREEMF_READER_NAMES & set(alias.name.split(".")))
                for alias in node.names
            )
        elif isinstance(node, ast.Attribute):
            hit = node.attr in _THREEMF_READER_NAMES
        elif isinstance(node, ast.Name):
            hit = node.id in _THREEMF_READER_NAMES - {"threemf"}
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            root = node.func.value
            while isinstance(root, ast.Attribute):
                root = root.value
            hit = (
                node.func.attr in _READERS
                and isinstance(root, ast.Name)
                and root.id in aliases
                and not _names_a_non_3mf_type(node)
            )
        else:
            continue
        if hit:
            found.add(node.lineno)
    return sorted(found)


#: The source checks that keep every mesh read on :func:`load_mesh`, each a
#: function of one file's source returning the lines it refuses.  Both
#: repositories' tests run every one over their trees.
DOOR_CHECKS = (unrouted_loads, threemf_reads_around_the_door)


# Old names, still importable.  spelling-ok: old names
GLTF_METRES_TO_MM = GLTF_METERS_TO_MM  # spelling-ok: old name
