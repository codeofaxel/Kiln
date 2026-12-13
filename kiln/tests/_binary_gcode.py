"""Writes small, valid binary G-code files for tests.

The writer follows the format's published layout: a ten-byte header, then
blocks with their stated sizes, compression, encoding and checksum.  It is
a test helper and is slow on purpose: it favors being easy to check over
being fast.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

PLAIN, DEFLATE, HEATSHRINK_11, HEATSHRINK_12 = 0, 1, 2, 3
TEXT, MEATPACK, MEATPACK_WITH_COMMENTS = 0, 1, 2

_PACKED = {c: i for i, c in enumerate("0123456789.E\nGX")}


def _pack_line(line: str) -> bytes:
    """One line of G-code (its line end included) as packed pairs."""
    out = bytearray()
    for at in range(0, len(line), 2):
        first = line[at]
        second = line[at + 1] if at + 1 < len(line) else "\n"
        low, high = _PACKED.get(first), _PACKED.get(second)
        if low is not None and high is not None:
            out.append(high << 4 | low)
        elif low is not None:
            out += bytes((0xF0 | low, ord(second)))
        elif high is not None:
            out += bytes((high << 4 | 0x0F, ord(first)))
        else:
            out += bytes((0xFF, ord(first), ord(second)))
    return bytes(out)


def meatpack(text: str, *, keep_comments: bool) -> bytes:
    """*text* packed the way a slicer packs a block of G-code."""
    out = bytearray(b"\xff\xff\xfb\xff\xff\xf7")  # packing on, space-free table on
    packing = True
    for raw in text.splitlines():
        if raw.lstrip().startswith(";"):
            if keep_comments:
                if packing:
                    out += b"\xff\xff\xfa"
                    packing = False
                out += raw.encode() + b"\n"
            continue
        code = raw.split(";", 1)[0].strip()
        if not code:
            continue
        head = code.split()[0]
        if head[0] == "G" and head[1:].isdigit() and int(head[1:]) <= 3:
            code = code.replace(" ", "")
        if not packing:
            out += b"\xff\xff\xfb"
            packing = True
        out += _pack_line(code + "\n")
    if not keep_comments:
        out += b"\xff\xff\xf9"
    return bytes(out)


def heatshrink(data: bytes, window_bits: int) -> bytes:
    """*data* as a heatshrink stream: single bytes, and copies of up to sixteen bytes from the window behind."""
    bits: list[str] = []
    at = 0
    while at < len(data):
        start = max(0, at - (1 << window_bits))
        best_length, best_distance = 0, 0
        for length in range(min(16, len(data) - at), 2, -1):
            found = data.rfind(data[at:at + length], start, at + length - 1)
            if found >= 0:
                best_length, best_distance = length, at - found
                break
        if best_length:
            bits.append("0" + format(best_distance - 1, f"0{window_bits}b") + format(best_length - 1, "04b"))
            at += best_length
        else:
            bits.append("1" + format(data[at], "08b"))
            at += 1
    stream = "".join(bits)
    stream += "0" * (-len(stream) % 8)
    return int(stream, 2).to_bytes(len(stream) // 8, "big") if stream else b""


def block(kind: int, body: bytes, *, compression: int, param: int, checksum: bool) -> bytes:
    """One block holding *body*."""
    if compression == DEFLATE:
        stored = zlib.compress(body)
    elif compression in (HEATSHRINK_11, HEATSHRINK_12):
        stored = heatshrink(body, 11 if compression == HEATSHRINK_11 else 12)
    else:
        stored = body
    out = struct.pack("<HHI", kind, compression, len(body))
    if compression != PLAIN:
        out += struct.pack("<I", len(stored))
    out += struct.pack("<H", param) + stored
    if checksum:
        out += struct.pack("<I", zlib.crc32(out) & 0xFFFFFFFF)
    return out


def binary_gcode(
    text: str,
    *,
    compression: int = HEATSHRINK_12,
    encoding: int = MEATPACK_WITH_COMMENTS,
    checksum: bool = True,
    lines_per_block: int = 40,
) -> bytes:
    """A whole binary G-code file holding *text*, cut into blocks at line ends."""
    out = b"GCDE" + struct.pack("<IH", 1, 1 if checksum else 0)
    out += block(0, b"Producer=test\n", compression=PLAIN, param=0, checksum=checksum)
    out += block(3, b"printer_model=test\n", compression=PLAIN, param=0, checksum=checksum)
    out += block(4, b"filament used [mm]=1\n", compression=DEFLATE, param=0, checksum=checksum)
    out += block(2, b"layer_height=0.2\n", compression=DEFLATE, param=0, checksum=checksum)
    lines = text.splitlines(keepends=True)
    for at in range(0, len(lines), lines_per_block):
        part = "".join(lines[at:at + lines_per_block])
        if encoding == TEXT:
            body = part.encode()
        else:
            body = meatpack(part, keep_comments=encoding == MEATPACK_WITH_COMMENTS)
        out += block(1, body, compression=compression, param=encoding, checksum=checksum)
    return out


def write_binary_gcode(path: Path, text: str, **how: object) -> str:
    path.write_bytes(binary_gcode(text, **how))  # type: ignore[arg-type]
    return str(path)
