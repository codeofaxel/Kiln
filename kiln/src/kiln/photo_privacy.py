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

A drawing (SVG) keeps its text, without its metadata section (where a
drawing program writes the author and the details of any photo placed in
it), and each picture embedded in it is cleaned like any other.

A picture with nothing hidden in it is returned exactly as it was, so its
fingerprint does not change.

The safety rule: nothing in a picture is handed back unless it was read.
A file is a picture when its first bytes say so, or when its name does; one
of a kind this cannot read (an iPhone photo in HEIC, often saved under a
``.jpg`` name, a TIFF, a GIF), one whose sections cannot be followed, one
holding a section every reader must understand that this does not know, or
a drawing holding anything this cannot read raises
:class:`PictureNotCleaned`, whose words tell the person what to do.  A
section this does not know that readers may skip is left out.  Bytes that
are no picture at all (a model, a G-code) are returned as they are.
"""

from __future__ import annotations

import base64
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

#: Names a picture goes by.  A file named like one is a picture whatever its
#: bytes turn out to be, so bytes nothing here recognizes under such a name
#: are refused rather than passed on.
PICTURE_NAMES = frozenset({
    ".png", ".jpg", ".jpeg", ".jpe", ".jfif", ".webp", ".svg", ".svgz",
    ".gif", ".bmp", ".dib", ".tif", ".tiff", ".heic", ".heif", ".hif",
    ".avif", ".jxl", ".jp2", ".j2k", ".jpf", ".psd", ".ico", ".dng",
    ".cr2", ".cr3", ".nef", ".arw", ".orf", ".rw2", ".raf",
})

#: The code a refusal for a picture this cannot clean carries.
NOT_CLEANED_CODE = "PICTURE_NOT_CLEANED"

#: How far into a file its kind is read.
_SNIFF_BYTES = 64 * 1024


def not_cleaned_sentence(name: str = "", *, so: str = "Kiln did not use it as it is",
                         then: str = "Save it as a JPEG or PNG and use that file instead.") -> str:
    """The words for a picture this cannot clean: what it is, what Kiln did
    not do (*so*), and what to do (*then*)."""
    shown = name or "That picture"
    return (
        f"{shown} is a kind of picture Kiln can't remove hidden details from, "
        f"such as where it was taken, so {so}. {then}"
    )


class PictureNotCleaned(ValueError):
    """A picture whose hidden details this cannot remove.

    Such a picture is never kept or sent as it is.  ``str()`` is the
    sentence a person reads; :attr:`name` is the file's own name, so a door
    can word what it did not do (:func:`not_cleaned_sentence`).
    """

    code = NOT_CLEANED_CODE

    def __init__(self, name: str = "") -> None:
        self.name = name
        super().__init__(not_cleaned_sentence(name))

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

#: The sections that are a JPEG's image: its frame header (every kind but
#: the one reserved for extensions), its Huffman, arithmetic and
#: quantization tables, the restart interval, the scan, the line count, and
#: the hierarchical markers.  A section of any other kind is one this cannot
#: vouch for.
_JPEG_IMAGE_MARKERS = frozenset((set(range(0xC0, 0xD0)) - {0xC8}) | {0xDA, 0xDB, 0xDC, 0xDD, 0xDE, 0xDF})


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
        labelled = 0xE0 <= marker <= 0xEF or marker == 0xFE
        if not labelled and marker not in _JPEG_IMAGE_MARKERS:
            return None
        if labelled:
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
        if kind in _PNG_KEEPS:
            out.append(chunk)
        elif kind[:1].isupper():
            # A section every reader must understand (its name starts with
            # a capital) that this does not know: it cannot be vouched for.
            return None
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


#: What one frame of an animated WebP holds besides its 16-byte header.
_WEBP_FRAME_PARTS = frozenset({b"ALPH", b"VP8 ", b"VP8L"})


def _webp_frame_is_image(payload: bytes) -> bool:
    """Whether an animation frame holds nothing but its header, its
    transparency and its image."""
    pos, end = 16, len(payload)
    if end < pos:
        return False
    while pos + 8 <= end:
        (length,) = struct.unpack_from("<I", payload, pos + 4)
        stop = pos + 8 + length
        if stop > end or payload[pos:pos + 4] not in _WEBP_FRAME_PARTS:
            return False
        pos = stop + (length % 2)
    return end <= pos <= end + 1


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
        if kind == b"ANMF" and not _webp_frame_is_image(payload):
            return None
        if kind in _WEBP_KEEPS:
            chunks.append((kind, payload))
        else:
            dropped = True
    if pos < end:
        dropped = True  # bytes after the last section, never read: left out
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


# --- SVG -------------------------------------------------------------------------

#: Where a drawing keeps its details: its metadata section, the RDF and XMP
#: blocks a drawing program writes there or beside it, Illustrator's own copy
#: of the work (with any photo placed in it), and Inkscape's view settings.
#: An element with none of these names inside it, so the innermost goes first.
_DETAIL_NAMES = r"(?:metadata|xmpmeta|RDF|pgf|aipgfRef|namedview)"
_SVG_DETAILS = re.compile(
    rf"<(?P<tag>(?:[\w.-]+:)?{_DETAIL_NAMES})\b[^>]*?"
    rf"(?:/>|>(?:(?!<(?:[\w.-]+:)?{_DETAIL_NAMES}\b).)*?</(?P=tag)\s*>)",
    re.IGNORECASE | re.DOTALL,
)
_SVG_DETAIL_LEFT = re.compile(rf"<(?:[\w.-]+:)?{_DETAIL_NAMES}\b", re.IGNORECASE)
#: What Inkscape writes about the person's own files and folders on the
#: elements themselves (where a traced photo was, where it last exported).
_EDITOR_NOTES = re.compile(r"\s(?:sodipodi|inkscape):[\w.-]+\s*=\s*(?:\"[^\"]*\"|'[^']*')")
#: A ``data:`` address: what it says it holds, up to its comma, and what it
#: holds, up to the quote, bracket or parenthesis that ends it.
_DATA_URI = re.compile(r"data:(?P<head>[^,\"'()<>]{0,256}),(?P<body>[^\"'()<>]*)", re.IGNORECASE)
_BASE64_FLAG = re.compile(r";\s*base64\s*\Z", re.IGNORECASE)
#: A character written as an XML reference: by number, or by one of XML's
#: own five names.
_XML_REF = re.compile(r"&(?:#([0-9]{1,8})|#[xX]([0-9a-fA-F]{1,8})|([A-Za-z][\w.-]{0,63}));")
_XML_NAMED = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
#: Text a base64 reader reads as one run: base64 letters, with spaces, line
#: breaks and character references by number anywhere among them.
_ENCODED_RUN = re.compile(r"(?:[A-Za-z0-9+/=]|\s|&#(?:[xX][0-9a-fA-F]{1,8}|[0-9]{1,8});)+")
_NUMBER_REF = re.compile(r"&#(?:[xX]([0-9a-fA-F]{1,8})|([0-9]{1,8}));")
_NOT_BASE64 = re.compile(r"[^A-Za-z0-9+/=\s]")
#: The shortest run of base64 that is judged: shorter cannot hold a
#: picture's details.
_RUN_JUDGED = 64
#: Letters path data and numbers are written with: a run of these and digits
#: is a shape, never data.
_SHAPE_LETTERS = frozenset("MmLlHhVvCcSsQqTtAaZzEe")
#: How data that can hold a picture's details begins, besides a picture.
_CARRIER_STARTS = (
    b"Exif\x00\x00", b"<?xpacket", b"<x:xmpmeta", b"\x1f\x8b", b"PK\x03\x04", b"%PDF", b"BZh",
    b"\xfd7zXZ\x00", b"7z\xbc\xaf\x27\x1c",
)
_HELD = re.compile(r"\x00(\d+)\x00")
#: How many drawings deep a picture inside a drawing is followed.
_SVG_DEPTH = 2


def _without_packets(text: str) -> str:
    """*text* without its XMP packet markers; one never closed is not read."""
    out: list[str] = []
    pos = 0
    while (at := text.find("<?xpacket", pos)) >= 0:
        close = text.find("?>", at)
        if close < 0:
            raise PictureNotCleaned()
        out.append(text[pos:at])
        pos = close + 2
    out.append(text[pos:])
    return "".join(out)


def _xml_text(value: str) -> str:
    """*value* with its character references written out.  A reference by a
    name only the drawing's document type defines is not read."""

    def one(match: re.Match[str]) -> str:
        number, hexadecimal, name = match.groups()
        if name is not None:
            if name not in _XML_NAMED:
                raise PictureNotCleaned()
            return _XML_NAMED[name]
        code = int(number) if number is not None else int(hexadecimal, 16)
        if code > 0x10FFFF:
            raise PictureNotCleaned()
        return chr(code)

    return _XML_REF.sub(one, value)


def _base64(raw: bytes) -> bytes:
    """Base64 read as a browser reads a ``data:`` address: spaces dropped and
    padding optional.  Raises ``ValueError`` for anything else."""
    text = re.sub(rb"[\t\n\f\r ]", b"", raw)
    if len(text) % 4 == 0 and text.endswith(b"="):
        text = text[:-2] if text.endswith(b"==") else text[:-1]
    if len(text) % 4 == 1:
        raise ValueError("not base64")
    return base64.b64decode(text + b"=" * (-len(text) % 4), validate=True)


def _carries_details(encoded: str) -> bool:
    """Whether base64 *encoded* decodes to a picture or to data that can
    hold one (a picture's details block, a compressed stream, an archive)."""
    text = encoded.split("=", 1)[0]
    text = text[: len(text) - len(text) % 4]
    try:
        head = base64.b64decode(text[:4096], validate=True)
    except ValueError:
        return False
    if picture_kind(head) is not None or head.startswith(_CARRIER_STARTS):
        return True
    # A zlib stream: its two-byte header names the method and checks itself.
    return len(head) >= 2 and head[0] & 0x0F == 8 and (head[0] * 256 + head[1]) % 31 == 0


def _hides_data(run: str) -> bool:
    """Whether a run of base64 letters, read the way a base64 reader reads
    it (spaces, line breaks and character references never break it), is
    data rather than a shape or words: written in long lines, or decoding to
    something that can hold a picture's details."""
    if len(run) < _RUN_JUDGED:
        return False

    def char(match: re.Match[str]) -> str:
        hexadecimal, number = match.groups()
        code = int(hexadecimal, 16) if hexadecimal is not None else int(number)
        return chr(code) if code <= 0x10FFFF else "\x00"

    for piece in _NOT_BASE64.split(_NUMBER_REF.sub(char, run)):
        words = piece.split()
        squeezed = "".join(words)
        if len(squeezed) < _RUN_JUDGED or {c for c in squeezed if c.isalpha()} <= _SHAPE_LETTERS:
            continue
        if len(squeezed) / len(words) >= 16 or _carries_details(squeezed):
            return True
    return False


def _svg(data: bytes, depth: int) -> bytes:
    """A drawing without its metadata, each picture embedded in it cleaned.

    Raises :class:`PictureNotCleaned` for anything in it that is not read:
    a picture of a kind this cannot clean, an address whose content cannot be
    decoded, a picture written in an address as anything but base64, or
    encoded data outside any address (:func:`_hides_data`)."""
    from urllib.parse import unquote_to_bytes

    bom = b"\xef\xbb\xbf" if data.startswith(b"\xef\xbb\xbf") else b""
    try:
        text = data[len(bom):].decode("utf-8")
    except UnicodeDecodeError:
        raise PictureNotCleaned() from None
    if "\x00" in text:
        raise PictureNotCleaned()
    cleaned = _without_packets(text)
    for _ in range(64):
        cleaned, count = _SVG_DETAILS.subn("", cleaned)
        if not count:
            break
    if _SVG_DETAIL_LEFT.search(cleaned):
        raise PictureNotCleaned()
    cleaned = _EDITOR_NOTES.sub("", cleaned)

    held: list[str] = []

    def embedded(match: re.Match[str]) -> str:
        head = match.group("head")
        media = head.split(";", 1)[0].strip().lower()
        content = unquote_to_bytes(_xml_text(match.group("body")))
        as_base64 = bool(_BASE64_FLAG.search(head))
        if as_base64:
            try:
                content = _base64(content)
            except ValueError:
                raise PictureNotCleaned() from None
        kind = picture_kind(content)
        if kind is None and not media.startswith("image/"):
            held.append(match.group(0))  # no picture: a font, a style
        elif kind is None or not as_base64 or depth >= _SVG_DEPTH:
            raise PictureNotCleaned()
        else:
            clean = _clean(content, "", depth + 1)
            held.append(
                match.group(0) if clean is content
                else f"data:{head},{base64.b64encode(clean).decode('ascii')}"
            )
        return f"\x00{len(held) - 1}\x00"

    marked = _DATA_URI.sub(embedded, cleaned)
    if any(_hides_data(run.group(0)) for run in _ENCODED_RUN.finditer(marked)):
        raise PictureNotCleaned()
    cleaned = _HELD.sub(lambda m: held[int(m.group(1))], marked)
    if cleaned == text:
        return data
    return bom + cleaned.encode("utf-8")


# --- telling what a picture is -----------------------------------------------------

#: ISO media brands of the HEIF family: iPhone photos (HEIC) and AVIF.
_HEIF_BRANDS = frozenset({
    b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"hevm", b"hevs",
    b"mif1", b"mif2", b"msf1", b"avif", b"avis", b"avio",
})
#: How camera raw files begin, besides those laid out as a TIFF.
_RAW_STARTS = (b"IIRO", b"IIRS", b"MMOR", b"IIU\x00", b"FUJIFILMCCD-RAW", b"FOVb", b"II\x1a\x00\x00\x00HEAPCCDR")
_SVG_ROOT = re.compile(rb"<(?:[\w.-]+:)?svg\b", re.IGNORECASE)


def _starts_as_a_drawing(head: bytes) -> bool:
    """Whether *head* is an SVG: its first element, after any declaration,
    comment or document type, is ``<svg>``.  One pass over *head*."""
    text = head[3:] if head[:3] == b"\xef\xbb\xbf" else head
    pos, end = 0, len(text)
    while pos < end:
        if text[pos:pos + 1].isspace():
            pos += 1
        elif text.startswith(b"<?", pos):
            close = text.find(b"?>", pos + 2)
            if close < 0:
                return False
            pos = close + 2
        elif text.startswith(b"<!--", pos):
            close = text.find(b"-->", pos + 4)
            if close < 0:
                return False
            pos = close + 3
        elif text[pos:pos + 9].upper() == b"<!DOCTYPE":
            close = text.find(b">", pos)
            subset = text.find(b"[", pos, close if close >= 0 else end)
            if subset >= 0:
                subset_end = text.find(b"]", subset)
                close = text.find(b">", subset_end) if subset_end >= 0 else -1
            if close < 0:
                return False
            pos = close + 1
        else:
            return _SVG_ROOT.match(text, pos) is not None
    return False


def picture_kind(data: bytes) -> str | None:
    """The kind of picture *data* is, read from its first bytes, or ``None``
    when they are no picture this recognizes.

    ``"jpeg"``, ``"png"``, ``"webp"`` and ``"svg"`` are cleaned here; any
    other kind named (``"heif"`` and other ISO media such as a video,
    ``"tiff"`` and camera ``"raw"`` files, ``"gif"``, ``"bmp"``, ``"jxl"``,
    ``"jxr"``, ``"jp2"``, ``"psd"``, ``"ico"``) is a picture this cannot
    clean.
    """
    head = data[:_SNIFF_BYTES]
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:8] == _PNG_SIGNATURE:
        return "png"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[4:8] == b"ftyp":
        brands = {head[8:12]} | {head[i:i + 4] for i in range(16, min(len(head), 8 + _box_size(head)), 4)}
        return "heif" if brands & _HEIF_BRANDS else "media"
    if head[:4] in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+"):
        return "tiff"
    if head.startswith(_RAW_STARTS):
        return "raw"
    if head[:3] == b"II\xbc":
        return "jxr"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:2] == b"BM" and len(head) >= 14:
        return "bmp"
    if head[:2] == b"\xff\x0a" or head[:12] == b"\x00\x00\x00\x0cJXL \r\n\x87\n":
        return "jxl"
    if head[:12] == b"\x00\x00\x00\x0cjP  \r\n\x87\n" or head[:4] == b"\xff\x4f\xff\x51":
        return "jp2"
    if head[:4] == b"8BPS":
        return "psd"
    if head[:4] == b"\x00\x00\x01\x00" and len(head) >= 6 and head[4:6] != b"\x00\x00":
        return "ico"
    if _starts_as_a_drawing(head):
        return "svg"
    return None


def _box_size(head: bytes) -> int:
    """The stated size of the ISO media box *head* starts with (its ``ftyp``)."""
    if len(head) < 4:
        return 0
    return min(struct.unpack_from(">I", head, 0)[0], 256)


_READERS = {"jpeg": _jpeg, "png": _png, "webp": _webp}


def _clean(data: bytes, name: str, depth: int = 0) -> bytes:
    """*data* without its hidden details, or *data* itself when nothing was
    hidden or it is no picture; raises :class:`PictureNotCleaned` for a
    picture that cannot be cleaned."""
    kind = picture_kind(data)
    if kind is None:
        if Path(name).suffix.lower() in PICTURE_NAMES:
            raise PictureNotCleaned(name)
        return data
    try:
        if kind == "svg":
            clean: bytes | None = _svg(data, depth)
        else:
            reader = _READERS.get(kind)
            clean = reader(data) if reader is not None else None
    except PictureNotCleaned:
        raise PictureNotCleaned(name) from None
    except Exception:  # noqa: BLE001 -- sections that cannot be followed cannot be cleaned
        logger.debug("photo privacy: picture not read", exc_info=True)
        clean = None
    if clean is None:
        raise PictureNotCleaned(name)
    return data if clean == data else clean


# --- the doors -------------------------------------------------------------------


def without_hidden_details(data: bytes, *, name: str = "") -> bytes:
    """*data*, a picture's bytes, with its hidden details removed.

    Returns *data* itself when it holds nothing hidden, and when it is no
    picture at all: neither its bytes nor *name* (the file's name, when
    known) say it is one.  Raises :class:`PictureNotCleaned` for a picture
    this cannot clean, so such bytes are never handed back.  The image data
    is copied, never decoded, so the cost is one pass over *data* whatever
    size the picture states.
    """
    if not data:
        return data
    return _clean(data, name)


def without_hidden_details_file(path: str | os.PathLike[str]) -> Path:
    """The path of *path*'s picture without its hidden details.

    *path* itself when nothing was removed (no picture, nothing hidden, or
    a file that cannot be read).  Otherwise a copy written once to the
    temporary folder, named by its own fingerprint; the person's file is
    never changed.  Raises :class:`PictureNotCleaned` for a picture this
    cannot clean.
    """
    original = Path(path)
    try:
        with original.open("rb") as handle:
            head = handle.read(_SNIFF_BYTES)
    except OSError:
        return original
    if picture_kind(head) is None and original.suffix.lower() not in PICTURE_NAMES:
        return original
    try:
        data = original.read_bytes()
    except OSError:
        return original
    clean = without_hidden_details(data, name=original.name)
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


__all__ = [
    "NOT_CLEANED_CODE", "PICTURE_KINDS", "PICTURE_NAMES", "PictureNotCleaned", "not_cleaned_sentence",
    "picture_kind", "without_hidden_details", "without_hidden_details_file",
]
