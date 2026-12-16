"""A binary G-code file is read back into the same moves its text twin holds,
and a file that cannot be read in full is reported unread, never as fitting.

``tests/data/binary_gcode/cube_20mm.bgcode`` is PrusaSlicer 2.9.4's own
output for a 20 mm cube; the numbers it is held to below were read from the
plain G-code the same slicer wrote for the same cube.
"""

from __future__ import annotations

import hashlib
import io
import struct
import zlib
from pathlib import Path

import pytest

from kiln import binary_gcode
from kiln.binary_gcode import UnreadBinaryGcode, write_as_text
from kiln.printers import bed_fit
from kiln.printers.base import _preflight_upload_or_raise
from kiln.printers.print_gate import evaluate_pre_print_gate
from tests._binary_gcode import (
    DEFLATE,
    HEATSHRINK_11,
    HEATSHRINK_12,
    MEATPACK,
    MEATPACK_WITH_COMMENTS,
    PLAIN,
    TEXT,
    block,
    write_binary_gcode,
)
from tests._binary_gcode import (
    binary_gcode as make,
)

REAL = Path(__file__).parent / "data" / "binary_gcode" / "cube_20mm.bgcode"

#: What the slicer's plain G-code for the same cube reads as.
REAL_TWIN_BBOX = {"x_min": 83.688, "x_max": 116.312, "y_min": 83.688, "y_max": 116.312, "z_max": 19.85}
REAL_TWIN_CODE_LINES = 4564
REAL_TWIN_CODE_SHA256 = "a9021699667da172e23ecec2d6189a79186000b01083f21e2fb4fd45dd15aeeb"

#: A synthetic printer from the test catalog: 120 x 120 x 120 mm.
SMALL = "kilntest_small"


def _text(height: float = 150.0, width: float = 20.0) -> str:
    """Layers of a rectangle, with the kinds of line a sliced file holds."""
    lines = ["; made for a test", "M104 S200 ; heat", "G28", "G90", "M83", "G92 E0", "G1 Z0 F600"]
    z = 0.0
    while z + 7.5 <= height + 1e-9:
        z += 7.5
        lines += [";LAYER_CHANGE", f";Z:{z:g}", f"G1 Z{z:.3f} F600", "G1 E-.8 F2100"]
        for x, y in ((10, 10), (10 + width, 10), (10 + width, 30), (10, 30), (10, 10)):
            lines.append(f"G1 X{x:.3f} Y{y:.3f} E0.5 F1800 ; wall")
        lines.append("G2 X12 Y12 I1 J1 E.02")
    lines += ["M104 S0", "M84"]
    return "\n".join(lines) + "\n"


def _code_lines(text: bytes) -> list[bytes]:
    """The lines that are G-code, without comments, each spaced one way."""
    out = []
    for line in text.splitlines():
        code = line.split(b";", 1)[0].strip()
        if code:
            out.append(b" ".join(code.split()))
    return out


def _read(path: Path) -> bytes:
    out = io.BytesIO()
    write_as_text(path, out)
    return out.getvalue()


def _lowered(data: bytes) -> bytes:
    """A stored-as-text file with its top layer's height rewritten lower and its checksums left as they were."""
    at = data.rindex(b"Z150.000")
    return data[:at] + b"Z050.000" + data[at + 8:]


def _unread(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "damaged.bgcode"
    path.write_bytes(data)
    with pytest.raises(UnreadBinaryGcode):
        _read(path)


# ---------------------------------------------------------------------------
# The slicer's own file
# ---------------------------------------------------------------------------


class TestTheSlicersOwnFile:
    def test_every_line_of_g_code_is_the_text_twins(self):
        lines = _code_lines(_read(REAL))
        assert len(lines) == REAL_TWIN_CODE_LINES
        assert hashlib.sha256(b"".join(line + b"\n" for line in lines)).hexdigest() == REAL_TWIN_CODE_SHA256

    def test_its_size_is_the_text_twins(self):
        with binary_gcode.text_file(REAL) as text_path:
            box = bed_fit.compute_gcode_bbox(text_path)
        assert {k: box[k] for k in REAL_TWIN_BBOX} == REAL_TWIN_BBOX
        assert box["height_read"] is True

    def test_the_start_gate_reads_its_size_and_lets_it_start(self):
        verdict = evaluate_pre_print_gate(str(REAL), SMALL)
        assert verdict["blocked"] is False, verdict
        assert verdict["fit"]["error_code"] is None
        assert verdict["fit"]["bbox"]["z_max"] == REAL_TWIN_BBOX["z_max"]


# ---------------------------------------------------------------------------
# Every way a block can be stored
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("compression", [PLAIN, DEFLATE, HEATSHRINK_11, HEATSHRINK_12])
@pytest.mark.parametrize("encoding", [TEXT, MEATPACK, MEATPACK_WITH_COMMENTS])
@pytest.mark.parametrize("checksum", [True, False])
def test_every_storage_reads_back_the_same_g_code(tmp_path, compression, encoding, checksum):
    text = _text()
    path = tmp_path / "part.bgcode"
    path.write_bytes(make(text, compression=compression, encoding=encoding, checksum=checksum))
    read = _read(path)
    assert _code_lines(read) == _code_lines(text.encode())
    if encoding == TEXT:
        assert text.encode() in read
    if encoding == MEATPACK_WITH_COMMENTS:
        assert b";LAYER_CHANGE\n" in read and b"; made for a test\n" in read
    if encoding == MEATPACK:
        assert b";LAYER_CHANGE" not in read and b"wall" not in read
    assert b"; printer_model = test\n" in read and b"; layer_height = 0.2\n" in read


def test_a_long_run_of_one_byte_reads_back(tmp_path):
    text = "; " + "=" * 5000 + "\n" + _text()
    path = tmp_path / "part.bgcode"
    path.write_bytes(make(text, compression=HEATSHRINK_11, encoding=TEXT, lines_per_block=10_000))
    assert text.encode() in _read(path)


# ---------------------------------------------------------------------------
# A file that cannot be read in full is unread
# ---------------------------------------------------------------------------


class TestADamagedFileIsUnread:
    def test_a_changed_byte_under_a_checksum(self, tmp_path):
        _unread(tmp_path, _lowered(make(_text(), compression=PLAIN, encoding=TEXT)))

    def test_a_file_cut_short(self, tmp_path):
        data = make(_text(), checksum=False)
        _unread(tmp_path, data[: len(data) - 30])

    def test_a_packed_stream_shorter_than_its_stated_size(self, tmp_path):
        head = make("", checksum=False)
        body = b"G1 X10 Y10 E1\n" * 50
        good = block(1, body, compression=HEATSHRINK_12, param=TEXT, checksum=False)
        stated, stored = struct.unpack("<II", good[4:12])
        cut = good[:8] + struct.pack("<I", stored - 6) + good[12:-6]
        assert stated == len(body)
        _unread(tmp_path, head + cut)

    def test_a_packed_stream_longer_than_its_stated_size(self, tmp_path):
        head = make("", checksum=False)
        good = block(1, b"G1 X10 Y10 E1\n" * 50, compression=HEATSHRINK_12, param=TEXT, checksum=False)
        short = good[:4] + struct.pack("<I", 100) + good[8:]
        _unread(tmp_path, head + short)

    def test_a_deflate_block_larger_than_its_stated_size(self, tmp_path):
        head = make("", checksum=False)
        good = block(1, b"G1 X10 Y10 E1\n" * 50, compression=DEFLATE, param=TEXT, checksum=False)
        _unread(tmp_path, head + good[:4] + struct.pack("<I", 100) + good[8:])

    def test_a_compression_that_is_not_known(self, tmp_path):
        head = make("", checksum=False)
        _unread(tmp_path, head + struct.pack("<HHII", 1, 9, 4, 4) + struct.pack("<H", 0) + b"G28\n")

    def test_an_encoding_that_is_not_known(self, tmp_path):
        head = make("", checksum=False)
        _unread(tmp_path, head + block(1, b"G28\n", compression=PLAIN, param=7, checksum=False))

    def test_a_packed_pair_cut_off_at_the_end_of_its_block(self, tmp_path):
        head = make("", checksum=False)
        body = b"\xff\xff\xfb\xff\xff\xf7" + bytes((0x1F,))
        _unread(tmp_path, head + block(1, body, compression=PLAIN, param=MEATPACK, checksum=False))

    def test_a_newer_version_of_the_format(self, tmp_path):
        data = make(_text())
        _unread(tmp_path, data[:4] + struct.pack("<I", 2) + data[8:])

    def test_a_file_with_no_g_code_in_it(self, tmp_path):
        _unread(tmp_path, make(""))

    def test_a_file_that_is_not_binary_g_code(self, tmp_path):
        _unread(tmp_path, b"\x00" * 64)

    def test_more_text_than_is_read(self, tmp_path):
        path = tmp_path / "part.bgcode"
        path.write_bytes(make(_text()))
        with pytest.raises(UnreadBinaryGcode):
            write_as_text(path, io.BytesIO(), max_text_bytes=200)

    def test_a_small_file_that_unpacks_to_many_times_its_size(self, tmp_path):
        path = tmp_path / "swollen.bgcode"
        path.write_bytes(make("G1 X10 Y10 E1\n" * 400_000, compression=DEFLATE, encoding=TEXT, lines_per_block=20_000))
        assert path.stat().st_size < 100_000
        with pytest.raises(UnreadBinaryGcode):
            write_as_text(path, io.BytesIO())


# ---------------------------------------------------------------------------
# The doors
# ---------------------------------------------------------------------------


class _Printer:
    name = "octoprint"

    def declared_printer_model(self) -> str:
        return SMALL


def _damaged_too_tall(tmp_path: Path) -> str:
    path = tmp_path / "tall_damaged.bgcode"
    path.write_bytes(_lowered(make(_text(height=150.0), compression=PLAIN, encoding=TEXT)))
    return str(path)


class TestTheDoors:
    def test_a_too_tall_file_is_refused_however_it_is_stored(self, tmp_path):
        for number, (compression, encoding) in enumerate(
            [(PLAIN, TEXT), (DEFLATE, MEATPACK_WITH_COMMENTS), (HEATSHRINK_11, MEATPACK), (HEATSHRINK_12, MEATPACK_WITH_COMMENTS)]
        ):
            path = write_binary_gcode(
                tmp_path / f"tall_{number}.bgcode", _text(height=150.0), compression=compression, encoding=encoding,
            )
            verdict = evaluate_pre_print_gate(path, SMALL)
            assert verdict["blocked"] is True and verdict["code"] == "EXCEEDS_BED", (compression, encoding, verdict)
            assert verdict["fit"]["bbox"]["z_max"] == 150.0

    def test_a_file_that_fits_is_let_through_with_its_size_read(self, tmp_path):
        path = write_binary_gcode(tmp_path / "small.bgcode", _text(height=30.0))
        verdict = evaluate_pre_print_gate(path, SMALL)
        assert verdict["blocked"] is False, verdict
        assert verdict["fit"]["error_code"] is None and verdict["fit"]["bbox"]["z_max"] == 30.0

    def test_the_start_gate_reports_a_damaged_file_unread_in_plain_words(self, tmp_path):
        verdict = evaluate_pre_print_gate(_damaged_too_tall(tmp_path), SMALL)
        fit = verdict["fit"]
        assert fit["error_code"] == "BBOX_UNKNOWN" and fit["bbox"] is None, verdict
        assert fit["error_message"] == bed_fit.BINARY_GCODE_UNREAD

    def test_the_upload_scan_does_not_call_a_damaged_file_fitting_or_refuse_it(self, tmp_path):
        path = _damaged_too_tall(tmp_path)
        assert str(_preflight_upload_or_raise(_Printer(), path)) == path
        assert bed_fit.validate_gcode_for_printer(path, SMALL)["error_code"] == "BBOX_UNKNOWN"

    def test_pre_flight_refuses_a_too_tall_file_and_says_a_damaged_one_was_not_checked(self, tmp_path):
        from kiln.server import _preflight_fit_check

        tall = write_binary_gcode(tmp_path / "tall.bgcode", _text(height=150.0))
        row = _preflight_fit_check(tall, SMALL)
        assert row["passed"] is False and "150" in row["message"], row
        row = _preflight_fit_check(_damaged_too_tall(tmp_path), SMALL)
        assert row["passed"] is True and row.get("advisory") is True
        assert row["message"] == bed_fit.BINARY_GCODE_UNREAD

    def test_the_doors_share_one_reading_of_a_file(self, tmp_path, monkeypatch):
        path = write_binary_gcode(tmp_path / "tall.bgcode", _text(height=150.0))
        reads: list[str] = []
        real = binary_gcode.write_as_text

        def counted(source, out, **how):
            reads.append(str(source))
            return real(source, out, **how)

        monkeypatch.setattr(binary_gcode, "write_as_text", counted)
        assert evaluate_pre_print_gate(path, SMALL)["blocked"] is True
        assert bed_fit.validate_gcode_for_printer(path, SMALL)["error_code"] == "EXCEEDS_BED"
        assert len(reads) == 1

    def test_a_text_copy_is_removed_when_the_next_file_replaces_it(self, tmp_path):
        first = write_binary_gcode(tmp_path / "one.bgcode", _text(height=30.0))
        second = write_binary_gcode(tmp_path / "two.bgcode", _text(height=45.0))
        with binary_gcode.text_file(first) as one:
            assert b"; made for a test\n" in Path(one).read_bytes()
            with binary_gcode.text_file(second) as two:
                assert Path(one).is_file() and Path(two).is_file()
        assert not Path(one).exists() and Path(two).is_file()

    def test_a_plain_g_code_file_is_read_where_it_is(self, tmp_path):
        path = tmp_path / "part.gcode"
        path.write_text(_text(), encoding="utf-8")
        with binary_gcode.text_file(path) as text_path:
            assert text_path == str(path)


def test_the_checksum_covers_the_whole_block():
    """The helper's blocks carry the checksum the format states, so a changed byte anywhere in one is caught."""
    made = block(1, b"G28\n", compression=PLAIN, param=TEXT, checksum=True)
    assert struct.unpack("<I", made[-4:])[0] == zlib.crc32(made[:-4]) & 0xFFFFFFFF


def test_a_print_archive_that_unpacks_far_past_its_size_is_not_read(tmp_path):
    """A plate whose G-code unpacks to many times its packed size is not
    written out: the text copy is refused, never a file of any size."""
    import zipfile

    from kiln import binary_gcode

    archive = tmp_path / "bomb.gcode.3mf"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_1.gcode", "G1 X0 Y0\n" * 1_000_000)
    assert zipfile.ZipFile(archive).getinfo("Metadata/plate_1.gcode").compress_size < 100_000
    with binary_gcode.text_file(archive) as text_path:
        assert text_path is None


def test_a_print_archives_one_plate_is_read_as_text(tmp_path):
    import zipfile

    from kiln import binary_gcode

    lines = "".join(f"G1 X{i % 200} Y{(i * 7) % 200} E{i * 0.01:.2f}\n" for i in range(20_000))
    archive = tmp_path / "part.gcode.3mf"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_1.gcode", lines)
    with binary_gcode.text_file(archive) as text_path:
        assert text_path and Path(text_path).read_text(encoding="utf-8") == lines
