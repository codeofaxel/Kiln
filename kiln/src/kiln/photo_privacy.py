"""A person's photo, without the details hidden inside it.

A photo from a phone carries more than its pixels: where it was taken
(latitude and longitude), when, the camera, sometimes the owner's name, and
often a small preview of the photo as it was before it was cropped.  None of
that is needed to carve, print or show a picture, so wherever a person's
picture is kept or sent, it is kept and sent without them.

The pixels are never decoded.  The details live in labelled sections of the
file, beside the image data, so they are removed by copying every section
except those: the picture itself is byte for byte what the person took, no
quality is lost, and a file of any size costs one pass over its bytes and
nothing more, so a hostile file cannot make this step spend memory.

What stays: the image data, the colour profile (so colours look the same),
and which way up the photo is (a phone often stores a photo sideways with
"turn it" among its details; that one detail is written back on its own).
Anything after the end of the image is dropped too: phones put second
pictures there (a depth map, a brightness map), each with its own details.

A picture with nothing hidden in it is returned exactly as it was, so its
fingerprint does not change.  Bytes this cannot read as a JPEG, PNG or WebP
are returned unchanged.  Never raises.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import stat
import struct
import tempfile
import zlib
from pathlib import Path

logger = logging.getLogger(__name__)

#: The picture kinds whose hidden details are removed.
PICTURE_KINDS = frozenset({".png", ".jpg", ".jpeg", ".webp"})

_ORIENTATION_TAG = 0x0112


# --- the one detail that is kept: which way up ---------------------------------


def _orientation(tiff: bytes) -> int:
    """The "which way up" value (1-8) in a block of camera details (TIFF
    layout), or 1 when it is absent or unreadable."""
    try:
        if tiff[:2] == b"II":
            order = "<"
        elif tiff[:2] == b"MM":
            order = ">"
        else:
            return 1
        (first,) = struct.unpack_from(order + "I", tiff, 4)
        (count,) = struct.unpack_from(order + "H", tiff, first)
        for i in range(min(count, 512)):
            at = first + 2 + 12 * i
            tag, kind = struct.unpack_from(order + "HH", tiff, at)
            if tag == _ORIENTATION_TAG and kind in (3, 4):
                (value,) = struct.unpack_from(order + ("H" if kind == 3 else "I"), tiff, at + 8)
                return value if 1 <= value <= 8 else 1
    except struct.error:
        pass
    return 1


def _only_orientation(value: int) -> bytes:
    """A block of camera details holding nothing but "which way up"."""
    return (
        b"MM\x00\x2a" + struct.pack(">I", 8)
        + struct.pack(">H", 1)
        + struct.pack(">HHIHH", _ORIENTATION_TAG, 3, 1, value, 0)
        + struct.pack(">I", 0)
    )


_EXIF_HEAD = b"Exif\x00\x00"


# --- JPEG ------------------------------------------------------------------------

def _jpeg_keeps(marker: int, payload: bytes) -> bool:
    """Whether a JPEG keeps a labelled section: only the JFIF header, the
    colour profile, and the Adobe colour-transform note a decoder needs to
    show the colours right."""
    if marker == 0xE0:
        return payload[:5] == b"JFIF\x00"
    if marker == 0xE2:
        return payload[:12] == b"ICC_PROFILE\x00"
    if marker == 0xEE:
        return payload[:5] == b"Adobe"
    return False


#: The first byte of the next marker after image data: an 0xFF followed by
#: anything but a stuffed zero, a restart marker or more fill.  A regular
#: expression, so a scan of any length is crossed at the speed of a search.
_NEXT_MARKER = re.compile(rb"\xff(?=[^\x00\xd0-\xd7\xff])")


def _jpeg(data: bytes) -> bytes | None:
    if data[:2] != b"\xff\xd8":
        return None
    out = [b"\xff\xd8"]
    turn = 1
    wrote_turn = False
    pos, end = 2, len(data)
    while pos < end:
        if data[pos] != 0xFF:
            return None
        while pos < end and data[pos] == 0xFF:  # fill bytes before a marker
            pos += 1
        if pos >= end:
            return None
        marker = data[pos]
        pos += 1
        if marker == 0xD9:  # end of image: whatever follows is dropped
            out.append(b"\xff\xd9")
            return b"".join(out)
        if 0xD0 <= marker <= 0xD7 or marker == 0x01:
            out.append(bytes((0xFF, marker)))
            continue
        if pos + 2 > end:
            return None
        (length,) = struct.unpack_from(">H", data, pos)
        if length < 2 or pos + length > end:
            return None
        payload = data[pos + 2:pos + length]
        segment = data[pos - 2:pos + length]
        pos += length
        if 0xE0 <= marker <= 0xEF or marker == 0xFE:
            if marker == 0xE1 and payload[:6] == _EXIF_HEAD:
                turn = _orientation(payload[6:]) if turn == 1 else turn
            if not _jpeg_keeps(marker, payload):
                continue
        elif turn != 1 and not wrote_turn:
            # The first section that is image data: "which way up" goes
            # before it, on its own.
            note = _EXIF_HEAD + _only_orientation(turn)
            out.append(b"\xff\xe1" + struct.pack(">H", len(note) + 2) + note)
            wrote_turn = True
        out.append(segment)
        if marker == 0xDA:  # start of scan: copy the image data to the next marker
            found = _NEXT_MARKER.search(data, pos)
            if found is None:
                return None
            out.append(data[pos:found.start()])
            pos = found.start()
    return None


# --- PNG -------------------------------------------------------------------------

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

#: Sections a PNG keeps: the image, its palette and transparency, its
#: colour description, its physical size, and the frames of an animation.
_PNG_KEEPS = frozenset({
    b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"cHRM", b"gAMA", b"iCCP",
    b"sBIT", b"sRGB", b"cICP", b"mDCv", b"cLLi", b"bKGD", b"hIST", b"pHYs",
    b"sPLT", b"acTL", b"fcTL", b"fdAT",
})


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload)) + kind + payload
        + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    )


def _png(data: bytes) -> bytes | None:
    if data[:8] != _PNG_SIGNATURE:
        return None
    out = [_PNG_SIGNATURE]
    pos, end = 8, len(data)
    while pos + 12 <= end:
        (length,) = struct.unpack_from(">I", data, pos)
        kind = data[pos + 4:pos + 8]
        stop = pos + 12 + length
        if stop > end:
            return None
        chunk = data[pos:stop]
        pos = stop
        if kind == b"eXIf":
            turn = _orientation(chunk[8:-4])
            if turn != 1:
                out.append(_png_chunk(b"eXIf", _only_orientation(turn)))
            continue
        if kind in _PNG_KEEPS or kind[:1].isupper():
            # A section every reader must understand (its name starts with
            # a capital) is the image's own; any other is a detail.
            out.append(chunk)
        if kind == b"IEND":
            return b"".join(out)
    return None


# --- WebP ------------------------------------------------------------------------

#: Sections a WebP keeps: the header, the colour profile, the image, its
#: transparency, and the frames of an animation.
_WEBP_KEEPS = frozenset({b"VP8X", b"ICCP", b"ANIM", b"ANMF", b"ALPH", b"VP8 ", b"VP8L"})
_WEBP_EXIF_FLAG, _WEBP_XMP_FLAG = 0x08, 0x04


def _webp_chunk(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("<I", len(payload)) + payload + (b"\x00" if len(payload) % 2 else b"")


def _webp(data: bytes) -> bytes | None:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    chunks: list[tuple[bytes, bytes]] = []
    turn = 1
    dropped = len(data) > 8 + struct.unpack_from("<I", data, 4)[0]
    pos, end = 12, min(len(data), 8 + struct.unpack_from("<I", data, 4)[0])
    while pos + 8 <= end:
        kind = data[pos:pos + 4]
        (length,) = struct.unpack_from("<I", data, pos + 4)
        stop = pos + 8 + length
        if stop > end:
            return None
        payload = data[pos + 8:stop]
        pos = stop + (length % 2)
        if kind == b"EXIF":
            body = payload[6:] if payload[:6] == _EXIF_HEAD else payload
            turn = _orientation(body)
        if kind in _WEBP_KEEPS:
            chunks.append((kind, payload))
        else:
            dropped = True
    if not dropped:
        return data
    out = []
    for kind, payload in chunks:
        if kind == b"VP8X" and payload:
            flags = payload[0] & ~(_WEBP_EXIF_FLAG | _WEBP_XMP_FLAG)
            if turn != 1:
                flags |= _WEBP_EXIF_FLAG
            payload = bytes((flags,)) + payload[1:]
        out.append(_webp_chunk(kind, payload))
    if turn != 1 and chunks and chunks[0][0] == b"VP8X":
        out.append(_webp_chunk(b"EXIF", _only_orientation(turn)))
    body = b"WEBP" + b"".join(out)
    return b"RIFF" + struct.pack("<I", len(body)) + body


# --- the doors -------------------------------------------------------------------


def without_hidden_details(data: bytes) -> bytes:
    """*data*, a picture's bytes, with its hidden details removed.

    Returns *data* itself when it holds nothing hidden, and when it is not a
    JPEG, PNG or WebP this can read.  The image data is copied, never
    decoded, so the cost is one pass over *data* whatever size the picture
    states.
    """
    if not data:
        return data
    try:
        for reader in (_jpeg, _png, _webp):
            clean = reader(data)
            if clean is not None:
                return data if clean == data else clean
    except Exception:  # noqa: BLE001 -- bytes this cannot read are not changed
        logger.debug("photo privacy: picture not read", exc_info=True)
    return data


def without_hidden_details_file(path: str | os.PathLike[str]) -> Path:
    """The path of *path*'s picture without its hidden details.

    *path* itself when nothing was removed (not a picture kind, nothing
    hidden, unreadable).  Otherwise a copy written once to the temporary
    folder, named by its own fingerprint; the person's file is never changed.
    """
    original = Path(path)
    if original.suffix.lower() not in PICTURE_KINDS:
        return original
    try:
        data = original.read_bytes()
    except OSError:
        return original
    clean = without_hidden_details(data)
    if clean is data:
        return original
    folder = _own_folder()
    # The suffix exactly as the person's file has it: a stored copy is found
    # again by the name it was kept under, and a case-sensitive disk tells
    # ``.JPG`` from ``.jpg``.
    copy = folder / f"{hashlib.sha256(clean).hexdigest()[:24]}{original.suffix}"
    # Always written, never trusted because a file of that name is there:
    # a new file only this user can read, then moved over the name.
    handle, tmp = tempfile.mkstemp(dir=folder, suffix=".part")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(clean)
        os.replace(tmp, copy)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return copy


def _own_folder() -> Path:
    """A folder only this user can write: Kiln's pictures folder when it is
    this user's own and no link, else a new private one."""
    from kiln.output_paths import kiln_output_dir

    folder = Path(kiln_output_dir("pictures"))
    try:
        st = os.lstat(folder)
        private = (
            stat.S_ISDIR(st.st_mode)
            and not (st.st_mode & 0o022)
            and (not hasattr(os, "getuid") or st.st_uid == os.getuid())
        )
    except OSError:
        private = False
    return folder if private else Path(tempfile.mkdtemp(prefix="kiln-pictures-"))


__all__ = ["PICTURE_KINDS", "without_hidden_details", "without_hidden_details_file"]
