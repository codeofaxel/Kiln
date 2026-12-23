"""Reads a binary G-code file (``.bgcode``) back into G-code text.

A binary G-code file is a ten-byte header followed by blocks: metadata,
thumbnails and G-code.  Each block states its compression (none, deflate,
or heatshrink with an 11- or 12-bit window) and each G-code block states
its encoding (plain text, or one of the two MeatPack packings).

The contract is all or nothing: :func:`write_as_text` writes every G-code
block's text, in file order, or raises :class:`UnreadBinaryGcode` and the
caller treats the file as unread.  A block whose checksum, stated sizes,
compression or encoding does not hold up raises; nothing is skipped.
"""

from __future__ import annotations

import atexit
import contextlib
import logging
import os
import struct
import tempfile
import threading
import zlib
from bisect import bisect_left
from collections.abc import Iterator
from typing import Any, BinaryIO

import numpy as np

__all__ = [
    "BINARY_GCODE_SUFFIX",
    "UnreadBinaryGcode",
    "is_binary_gcode",
    "text_file",
    "write_as_text",
]

logger = logging.getLogger(__name__)

BINARY_GCODE_SUFFIX = ".bgcode"

_MAGIC = b"GCDE"
_VERSION = 1
_CHECKSUM_NONE, _CHECKSUM_CRC32 = 0, 1

_BLOCK_FILE, _BLOCK_GCODE, _BLOCK_SLICER, _BLOCK_PRINTER, _BLOCK_PRINT, _BLOCK_THUMBNAIL = 0, 1, 2, 3, 4, 5
_BLOCK_KINDS = frozenset({0, 1, 2, 3, 4, 5})

_PLAIN, _DEFLATE, _HEATSHRINK_11, _HEATSHRINK_12 = 0, 1, 2, 3
_HEATSHRINK_WINDOW_BITS = {_HEATSHRINK_11: 11, _HEATSHRINK_12: 12}
_HEATSHRINK_COUNT_BITS = 4

_TEXT, _MEATPACK, _MEATPACK_WITH_COMMENTS = 0, 1, 2
_INI = 0

#: The largest block, stored or unpacked, that is read.
_MAX_BLOCK_BYTES = 4 * 1024 * 1024
#: The most G-code text one file is unpacked into: what a plain G-code file
#: is scanned to.
MAX_TEXT_BYTES = 500 * 1024 * 1024
#: How many times its own size a file may unpack to (a slicer's file unpacks
#: to about three), over a small allowance for a short file.
_MAX_GROWTH = 32
_GROWTH_ALLOWANCE = 1024 * 1024

_SIGNAL = 0xFF
_ENABLE_PACKING, _DISABLE_PACKING, _RESET_ALL = 251, 250, 249
_QUERY_CONFIG, _ENABLE_NO_SPACES, _DISABLE_NO_SPACES = 248, 247, 246
_NEWLINE, _SPACE = 10, 32
_NEWLINE_NIBBLE = 0x0C

#: The character each packed nibble stands for; the last entry is never read.
_NIBBLE_TEXT = np.frombuffer(b"0123456789. \nGX\x00", dtype=np.uint8)
_NIBBLE_TEXT_NO_SPACES = np.frombuffer(b"0123456789.E\nGX\x00", dtype=np.uint8)

#: The parameter letters a packed move line has a space put back in front of.
_SPACED_LETTERS = np.zeros(256, dtype=bool)
_SPACED_LETTERS[list(b"XYZEFIJRSGPWHCA")] = True


class UnreadBinaryGcode(ValueError):
    """The file is not a binary G-code file this reader can unpack in full."""


def is_binary_gcode(path: str | os.PathLike[str]) -> bool:
    """Whether *path* is named as a binary G-code file."""
    return str(path).lower().endswith(BINARY_GCODE_SUFFIX)


def holds_binary_gcode(path: str | os.PathLike[str]) -> bool:
    """Whether the file at *path* is binary G-code by its own header, whatever
    it is named (a slicer asked for binary output writes it to the name it
    was given).  ``False`` for a file that cannot be read."""
    try:
        with open(path, "rb") as fh:
            return fh.read(len(_MAGIC)) == _MAGIC
    except OSError:
        return False


class _TextCopy:
    """One binary file's text, unpacked to a file of its own."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.readers = 0
        self.replaced = False


#: The text of the last binary file read, keyed by the file itself (place,
#: identity, size, change times) and where its text was written: the doors
#: that judge one file each read the same copy.
_text_copies: dict[tuple[Any, ...], _TextCopy] = {}
_text_copies_lock = threading.Lock()


def _remove(path: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


def _remove_text_copies() -> None:
    with _text_copies_lock:
        copies = list(_text_copies.values())
        _text_copies.clear()
    for copy in copies:
        _remove(copy.path)


atexit.register(_remove_text_copies)


def _is_print_archive(path: str) -> bool:
    """Whether *path* is a sliced print archive (``.gcode.3mf``) rather than G-code."""
    return path.lower().endswith(".3mf")


def _write_plate_gcode(path: str, out: BinaryIO) -> None:
    """Write the one plate a print archive prints, unpacked a chunk at a time.

    :raises UnreadBinaryGcode: no single plate's G-code (none, or several and
        which one prints is not known), a member that cannot be unpacked in
        chunks, or one that unpacks past :data:`MAX_TEXT_BYTES`.
    """
    from kiln.gcode_metadata import _MEMBER_CHUNK_BYTES, plate_gcode_member, unpacks_in_chunks
    from kiln.untrusted_zip import UntrustedZipFile

    with UntrustedZipFile(path) as zf:
        member = plate_gcode_member(zf, None)
        if member is None:
            raise UnreadBinaryGcode("the archive holds no single plate's G-code")
        info = zf.getinfo(member)
        if not unpacks_in_chunks(info):
            raise UnreadBinaryGcode("the plate's G-code is packed in a way Kiln does not unpack")
        ceiling = min(MAX_TEXT_BYTES, info.compress_size * _MAX_GROWTH + _GROWTH_ALLOWANCE)
        total = 0
        with zf.open(info) as fh:
            while chunk := fh.read(_MEMBER_CHUNK_BYTES):
                total += len(chunk)
                if total > ceiling:
                    raise UnreadBinaryGcode("the plate's G-code unpacks past what Kiln reads")
                out.write(chunk)


def _unpacked_copy(path: str, folder: str) -> str | None:
    """A new text file holding all of *path*'s G-code, or ``None`` when it cannot be read in full."""
    handle, text_path = tempfile.mkstemp(prefix="kiln-print-gcode-", suffix=".gcode", dir=folder)
    try:
        with os.fdopen(handle, "wb") as out:
            if _is_print_archive(path):
                _write_plate_gcode(path, out)
            else:
                write_as_text(path, out)
    except UnreadBinaryGcode as unread:
        logger.info("Print file %s was not read: %s", os.path.basename(path), unread)
        _remove(text_path)
        return None
    except Exception:  # noqa: BLE001 -- a file that breaks the reader is unread, never judged
        logger.warning("Print file %s was not read", os.path.basename(path), exc_info=True)
        _remove(text_path)
        return None
    except BaseException:
        _remove(text_path)
        raise
    return text_path


@contextlib.contextmanager
def text_file(path: str | os.PathLike[str]) -> Iterator[str | None]:
    """The G-code text file to read for the print file at *path*.

    *path* itself unless it is named as binary G-code or a sliced print
    archive; for those, a text copy (of the archive's one plate) that is
    there for as long as the block runs, or ``None`` when the file cannot be
    read in full.
    """
    given = os.fspath(path)
    if not is_binary_gcode(given) and not _is_print_archive(given):
        yield given
        return
    from kiln.output_paths import kiln_temp_dir

    folder = kiln_temp_dir()
    try:
        stat = os.stat(given)
    except OSError:
        yield None
        return
    key = (os.path.realpath(given), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, folder)
    with _text_copies_lock:
        copy = _text_copies.get(key)
        if copy is not None and not os.path.isfile(copy.path):
            del _text_copies[key]
            copy = None
        if copy is not None:
            copy.readers += 1
    if copy is None:
        text_path = _unpacked_copy(given, folder)
        if text_path is None:
            yield None
            return
        stale: list[str] = []
        with _text_copies_lock:
            copy = _text_copies.get(key)
            if copy is None:
                for other in _text_copies.values():
                    other.replaced = True
                    if not other.readers:
                        stale.append(other.path)
                _text_copies.clear()
                copy = _text_copies[key] = _TextCopy(text_path)
            else:
                stale.append(text_path)
            copy.readers += 1
        for old in stale:
            _remove(old)
    try:
        yield copy.path
    finally:
        with _text_copies_lock:
            copy.readers -= 1
            unused = copy.replaced and not copy.readers
        if unused:
            _remove(copy.path)


def write_as_text(path: str | os.PathLike[str], out: BinaryIO, *, max_text_bytes: int = MAX_TEXT_BYTES) -> int:
    """Write the G-code text of the binary file at *path* to *out*.

    The text is the file's G-code blocks in order, with what its metadata
    blocks state written as comment lines around them the way a slicer
    writes them in plain G-code: who made the file first, then the G-code,
    then the print's figures and the slicer's settings.  Thumbnails are
    left out.

    Returns the number of bytes written.  Raises :class:`UnreadBinaryGcode`
    when any part of the file cannot be read exactly, when it holds no
    G-code, or when its text is longer than *max_text_bytes*; what was
    written to *out* before the raise is not a whole file.
    """
    written = 0
    blocks = 0
    stated: dict[int, list[bytes]] = {_BLOCK_PRINTER: [], _BLOCK_PRINT: [], _BLOCK_SLICER: []}
    try:
        grown = os.path.getsize(path) * _MAX_GROWTH + _GROWTH_ALLOWANCE
    except OSError as exc:
        raise UnreadBinaryGcode("the file could not be opened or read") from exc
    most = min(max_text_bytes, grown)

    def write(text: bytes) -> None:
        nonlocal written
        written += len(text)
        if written > most:
            raise UnreadBinaryGcode("the file holds more G-code than is read")
        out.write(text)

    try:
        with open(path, "rb") as fh:
            checksum = _read_file_header(fh)
            while True:
                block = _read_block(fh, checksum)
                if block is None:
                    break
                kind, compression, encoding, size, stored = block
                if kind == _BLOCK_THUMBNAIL:
                    continue
                data = _unpack(stored, compression, size)
                if kind == _BLOCK_GCODE:
                    write(_decode(data, encoding))
                    blocks += 1
                    continue
                if encoding != _INI:
                    raise UnreadBinaryGcode("a block is written in a way that is not known")
                pairs = _stated_pairs(data)
                if kind != _BLOCK_FILE:
                    stated[kind].append(_as_comments(pairs))
                elif not blocks:
                    producer = dict(pairs).get(b"Producer")
                    if producer:
                        write(b"; generated by " + producer + b"\n\n")
    except OSError as exc:
        raise UnreadBinaryGcode("the file could not be opened or read") from exc
    if not blocks:
        raise UnreadBinaryGcode("the file holds no G-code")
    write(b"\n" + b"".join(stated[_BLOCK_PRINTER]) + b"".join(stated[_BLOCK_PRINT]))
    if stated[_BLOCK_SLICER]:
        write(b"\n; prusaslicer_config = begin\n" + b"".join(stated[_BLOCK_SLICER]) + b"; prusaslicer_config = end\n")
    return written


def _stated_pairs(data: bytes) -> list[tuple[bytes, bytes]]:
    """The ``key=value`` lines of a metadata block."""
    pairs = []
    for line in data.splitlines():
        key, found, value = line.partition(b"=")
        if found and key.strip():
            pairs.append((key.strip(), value.strip()))
    return pairs


def _as_comments(pairs: list[tuple[bytes, bytes]]) -> bytes:
    return b"".join(b"; " + key + b" = " + value + b"\n" for key, value in pairs)


def _take(fh: BinaryIO, count: int) -> bytes:
    data = fh.read(count)
    if len(data) != count:
        raise UnreadBinaryGcode("the file ends in the middle of a block")
    return data


def _read_file_header(fh: BinaryIO) -> int:
    """The file's checksum kind, after its magic and version are checked."""
    head = fh.read(10)
    if len(head) != 10 or head[:4] != _MAGIC:
        raise UnreadBinaryGcode("the file does not start as a binary G-code file")
    version, checksum = struct.unpack("<IH", head[4:])
    if version != _VERSION:
        raise UnreadBinaryGcode("the file is a newer binary G-code version")
    if checksum not in (_CHECKSUM_NONE, _CHECKSUM_CRC32):
        raise UnreadBinaryGcode("the file names a checksum that is not known")
    return checksum


def _read_block(fh: BinaryIO, checksum: int) -> tuple[int, int, int, int, bytes] | None:
    """The next block as ``(kind, compression, encoding, size, stored bytes)``, or ``None`` at the end of the file."""
    head = fh.read(8)
    if not head:
        return None
    if len(head) != 8:
        raise UnreadBinaryGcode("the file ends in the middle of a block")
    kind, compression, size = struct.unpack("<HHI", head)
    if kind not in _BLOCK_KINDS or compression not in (_PLAIN, _DEFLATE, _HEATSHRINK_11, _HEATSHRINK_12):
        raise UnreadBinaryGcode("the file holds a block that is not known")
    stored_size = size
    if compression != _PLAIN:
        extra = _take(fh, 4)
        head += extra
        stored_size = struct.unpack("<I", extra)[0]
    if size > _MAX_BLOCK_BYTES or stored_size > _MAX_BLOCK_BYTES:
        raise UnreadBinaryGcode("the file holds a block larger than is read")
    params = _take(fh, 6 if kind == _BLOCK_THUMBNAIL else 2)
    stored = _take(fh, stored_size)
    if checksum == _CHECKSUM_CRC32:
        stated = struct.unpack("<I", _take(fh, 4))[0]
        if zlib.crc32(stored, zlib.crc32(params, zlib.crc32(head))) & 0xFFFFFFFF != stated:
            raise UnreadBinaryGcode("a block's checksum does not match its bytes")
    return kind, compression, struct.unpack("<H", params[:2])[0], size, stored


def _unpack(stored: bytes, compression: int, size: int) -> bytes:
    """*stored* with its compression undone: exactly *size* bytes, or a raise."""
    if compression == _PLAIN:
        return stored
    if compression == _DEFLATE:
        inflater = zlib.decompressobj()
        try:
            data = inflater.decompress(stored, size + 1)
        except zlib.error as exc:
            raise UnreadBinaryGcode("a block does not inflate") from exc
        if len(data) != size or not inflater.eof or inflater.unused_data:
            raise UnreadBinaryGcode("a block is not the size it states")
        return data
    return _heatshrink(stored, _HEATSHRINK_WINDOW_BITS[compression], size)


def _heatshrink(stored: bytes, window_bits: int, size: int) -> bytes:
    """A heatshrink stream unpacked to exactly *size* bytes, or a raise.

    The stream is a run of tokens read most significant bit first: a set
    bit and eight bits of one byte, or a clear bit, a distance back
    (*window_bits* bits, less one) and a length (four bits, less one).
    """
    if size == 0:
        if stored:
            raise UnreadBinaryGcode("a block is not the size it states")
        return b""
    if not stored:
        raise UnreadBinaryGcode("a block is not the size it states")
    data = np.frombuffer(stored, dtype=np.uint8)
    bit_count = data.size * 8
    copy_bits = 1 + window_bits + _HEATSHRINK_COUNT_BITS
    tags = np.unpackbits(data).tobytes()
    starts: list[int] = []
    add = starts.append
    at = 0
    last_byte_token = bit_count - 9
    last_copy_token = bit_count - copy_bits
    while at <= last_byte_token:
        if tags[at]:
            add(at)
            at += 9
        elif at <= last_copy_token:
            add(at)
            at += copy_bits
        else:
            break
    if bit_count - at >= 8:
        raise UnreadBinaryGcode("a block's packed bytes do not end where they should")
    token = np.asarray(starts, dtype=np.int64)
    if not token.size:
        raise UnreadBinaryGcode("a block is not the size it states")
    padded = np.concatenate([data, np.zeros(4, dtype=np.uint8)]).astype(np.uint32)
    field_at = token + 1
    byte_at = field_at >> 3
    window = (
        (padded[byte_at] << 24) | (padded[byte_at + 1] << 16) | (padded[byte_at + 2] << 8) | padded[byte_at + 3]
    ).astype(np.int64)
    window = (window << (field_at & 7)) & 0xFFFFFFFF
    is_byte = data[token >> 3] & (0x80 >> (token & 7)) != 0
    literal = window >> 24
    distance = (window >> (32 - window_bits)) + 1
    count = ((window >> (32 - window_bits - _HEATSHRINK_COUNT_BITS)) & 0x0F) + 1
    length = np.where(is_byte, 1, count)
    ends = np.cumsum(length)
    if int(ends[-1]) != size:
        raise UnreadBinaryGcode("a block is not the size it states")
    begins = ends - length
    out = np.zeros(size, dtype=np.uint8)
    out[begins[is_byte]] = literal[is_byte]
    is_copy = ~is_byte
    if is_copy.any():
        copy_length = length[is_copy]
        first = np.repeat(begins[is_copy], copy_length)
        offset = np.arange(first.size, dtype=np.int64) - np.repeat(np.cumsum(copy_length) - copy_length, copy_length)
        target = first + offset
        source = target - np.repeat(distance[is_copy], copy_length)
        if int(source.min()) < 0:
            raise UnreadBinaryGcode("a block copies from before its own start")
        origin = np.arange(size, dtype=np.int64)
        origin[target] = source
        copied = np.zeros(size, dtype=bool)
        copied[target] = True
        # Every copied byte is followed back to the plain byte it repeats.
        while True:
            pending = copied[origin]
            if not pending.any():
                break
            origin = origin[origin]
        out = out[origin]
    return out.tobytes()


def _decode(data: bytes, encoding: int) -> bytes:
    """A G-code block's bytes as text."""
    if encoding == _TEXT:
        return data
    if encoding in (_MEATPACK, _MEATPACK_WITH_COMMENTS):
        return _meatpack(data)
    raise UnreadBinaryGcode("a block is packed in a way that is not known")


def _meatpack(data: bytes) -> bytes:
    """MeatPack bytes as G-code text.

    A packed byte holds two characters, one in each half; a half of all
    ones says that character follows as a whole byte.  Two ``0xFF`` bytes
    and a command byte switch packing, and the space-free table, on or off.
    Bytes met while packing is off are text as they stand.  A move line
    stored without spaces has them put back before each parameter letter.
    """
    count = len(data)
    if not count:
        return b""
    packed = np.frombuffer(data, dtype=np.uint8)
    low = packed & 0x0F
    high = packed >> 4
    takes_more = (low == 0x0F) | ((high == 0x0F) & (low != _NEWLINE_NIBBLE))
    waypoints = np.flatnonzero(takes_more).tolist()
    waypoint_count = len(waypoints)

    whole: list[int] = []       # bytes that are one character of a packed pair
    dropped: list[int] = []     # command bytes
    as_text: list[tuple[int, int]] = []    # spans met with packing off
    no_spaces: list[tuple[int, bool]] = [(0, False)]
    packing = False
    at = 0          # the first byte not yet accounted for
    index = 0       # the next waypoint at or after `at`
    while at < count:
        if not packing:
            signal = data.find(b"\xff\xff", at)
            end = count if signal < 0 else signal
            if data.find(b"\xff", at, end) >= 0:
                raise UnreadBinaryGcode("a block holds a byte that is not text")
            if end > at:
                as_text.append((at, end))
            if signal < 0:
                break
            at = signal
        else:
            index = bisect_left(waypoints, at, index)
            while index < waypoint_count:
                here = waypoints[index]
                if here < at:
                    index += 1
                    continue
                if data[here] != _SIGNAL:
                    if here + 1 >= count or data[here + 1] == _SIGNAL:
                        raise UnreadBinaryGcode("a block ends in the middle of a packed pair")
                    whole.append(here + 1)
                    at = here + 2
                elif here + 1 < count and data[here + 1] == _SIGNAL:
                    at = here
                    break
                else:
                    if here + 2 >= count or data[here + 2] == _SIGNAL:
                        raise UnreadBinaryGcode("a block ends in the middle of a packed pair")
                    whole.append(here + 1)
                    whole.append(here + 2)
                    at = here + 3
                index += 1
            else:
                break
        if at + 2 >= count:
            raise UnreadBinaryGcode("a block ends in the middle of a command")
        command = data[at + 2]
        dropped.extend((at, at + 1, at + 2))
        if command == _ENABLE_PACKING:
            packing = True
        elif command in (_DISABLE_PACKING, _RESET_ALL):
            packing = False
        elif command == _ENABLE_NO_SPACES:
            no_spaces.append((at, True))
        elif command == _DISABLE_NO_SPACES:
            no_spaces.append((at, False))
        elif command != _QUERY_CONFIG:
            raise UnreadBinaryGcode("a block holds a command that is not known")
        at += 3

    table_choice = np.zeros(count, dtype=bool)
    for position, (begin, flag) in enumerate(no_spaces):
        if flag:
            end = no_spaces[position + 1][0] if position + 1 < len(no_spaces) else count
            table_choice[begin:end] = True
    following = np.concatenate([packed[1:], np.zeros(2, dtype=np.uint8)])
    after = following[1:]
    following = following[:-1]
    low_text = np.where(table_choice, _NIBBLE_TEXT_NO_SPACES[low], _NIBBLE_TEXT[low])
    high_text = np.where(table_choice, _NIBBLE_TEXT_NO_SPACES[high], _NIBBLE_TEXT[high])
    low_whole = low == 0x0F
    high_whole = high == 0x0F
    first = np.where(low_whole, following, low_text)
    second = np.where(high_whole, np.where(low_whole, after, following), high_text)
    emits = np.where(low == _NEWLINE_NIBBLE, 1, 2).astype(np.int64)
    if whole:
        emits[whole] = 0
    if dropped:
        emits[dropped] = 0
    for begin, end in as_text:
        emits[begin:end] = 1
        first[begin:end] = packed[begin:end]
    ends = np.cumsum(emits)
    begins = ends - emits
    text = np.zeros(int(ends[-1]), dtype=np.uint8)
    one = emits >= 1
    two = emits == 2
    text[begins[one]] = first[one]
    text[begins[two] + 1] = second[two]
    return _respaced(text).tobytes()


def _respaced(text: np.ndarray) -> np.ndarray:
    """*text* with repeated line ends dropped and, on each line that starts with ``G``, a space put before every parameter letter that comes ahead of the line's first space."""
    if not text.size:
        return text
    is_newline = text == _NEWLINE
    repeated = is_newline.copy()
    repeated[1:] &= is_newline[:-1]
    repeated[0] = False
    if repeated.any():
        text = text[~repeated]
        is_newline = text == _NEWLINE
    line_start = np.empty(text.size, dtype=bool)
    line_start[0] = True
    line_start[1:] = is_newline[:-1]
    line = np.cumsum(line_start) - 1
    starts_at = np.flatnonzero(line_start)
    spaces = np.cumsum(text == _SPACE)
    spaces_before_line = spaces[starts_at] - (text[starts_at] == _SPACE)
    packed_move = text[starts_at] == ord("G")
    wants_space = (
        _SPACED_LETTERS[text] & ~line_start & packed_move[line] & (spaces == spaces_before_line[line])
    )
    where = np.flatnonzero(wants_space)
    if not where.size:
        return text
    return np.insert(text, where, _SPACE)
