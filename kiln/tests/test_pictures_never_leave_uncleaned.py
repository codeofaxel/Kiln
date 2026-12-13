"""A picture whose hidden details cannot be removed is never kept or sent as it is.

Kiln removes where a photo was taken (and the camera, and when) wherever a
person's picture is kept or sent (:mod:`kiln.photo_privacy`).  It can do that
for a JPEG, PNG, WebP or SVG.  Any other picture (an iPhone photo in HEIC,
often saved under a ``.jpg`` name, a TIFF, a JPEG cut short) is refused at
every door, in words that say what to do, rather than passed on with its
location inside.

The doors are found from the code, never listed by hand: every picture input
of every tool this install sends to Kiln's servers (the bundled manifest),
the note kept beside a carved part, the picture sent to Gemini, and a census
of every function here that sends a file's bytes off this computer.
"""

from __future__ import annotations

import ast
import base64
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import textwrap
import zlib
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

from kiln import carved_picture, photo_privacy, served_makes

#: A camera maker no real file holds: wherever these bytes are, the photo's
#: hidden details went with them.
MARKER = b"KilnTestPhoneCo"
_GPS = {1: "N", 2: (37.0, 46.0, 30.0), 3: "W", 4: (122.0, 25.0, 10.0)}
_GPS_IFD, _MAKE = 0x8825, 0x010F

SRC = Path(photo_privacy.__file__).resolve().parent


def _exif() -> Image.Exif:
    exif = Image.Exif()
    exif[_GPS_IFD] = _GPS
    exif[_MAKE] = MARKER.decode()
    return exif


def _jpeg_with_location() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 30, 30)).save(out, format="JPEG", exif=_exif().tobytes())
    data = out.getvalue()
    assert MARKER in data
    return data


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def _full_box(kind: bytes, version: int, payload: bytes) -> bytes:
    return _box(kind, bytes([version]) + b"\x00\x00\x00" + payload)


def _heic_with_location() -> bytes:
    """An iPhone-style HEIC file: its media brand, and an Exif item holding
    where it was taken, as a phone lays them out."""
    exif = b"\x00\x00\x00\x06" + b"Exif\x00\x00" + _exif().tobytes()[6:]
    ftyp = _box(b"ftyp", b"heic" + b"\x00\x00\x00\x00" + b"mif1heic")
    hdlr = _full_box(b"hdlr", 0, b"\x00\x00\x00\x00pict" + b"\x00" * 13)
    iinf = _full_box(b"iinf", 0, struct.pack(">H", 1) + _full_box(b"infe", 2, struct.pack(">HH", 1, 0) + b"Exif\x00"))

    def meta(offset: int) -> bytes:
        # One item (the Exif block), one extent: where it sits in mdat.
        iloc = _full_box(b"iloc", 0, bytes([0x44, 0x00]) + struct.pack(">HHHHII", 1, 1, 0, 1, offset, len(exif)))
        return _full_box(b"meta", 0, hdlr + iinf + iloc)

    offset = len(ftyp) + len(meta(0)) + 8
    data = ftyp + meta(offset) + _box(b"mdat", exif)
    assert MARKER in data and data[4:12] == b"ftypheic"
    return data


def _tiff_with_location() -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (16, 16), (10, 120, 200)).save(out, format="TIFF", exif=_exif().tobytes())
    data = out.getvalue()
    assert MARKER in data
    return data


def _svg_holding(picture: bytes, kind: str) -> bytes:
    return (
        b'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
        b'<image width="10" height="10" href="data:image/' + kind.encode() + b";base64,"
        + base64.b64encode(picture) + b'"/></svg>'
    )


#: Pictures this cannot clean, each under the name a person's file goes by.
_UNCLEANABLE = {
    "heic_named_jpg": ("photo_from_phone.jpg", _heic_with_location),
    "tiff_named_jpg": ("scan.jpg", _tiff_with_location),
    "jpeg_cut_short": ("cut.jpg", lambda: _jpeg_with_location()[:400]),
    "unknown_bytes_named_png": ("mystery.png", lambda: b"\x00\x13NOT-A-KNOWN-KIND" + _tiff_with_location()),
    "svg_holding_a_heic": ("logo.svg", lambda: _svg_holding(_heic_with_location(), "heic")),
}


def _sips_heic(tmp_path: Path) -> bytes:
    """A real HEIC from macOS's own converter, location and all."""
    source = tmp_path / "source.jpg"
    source.write_bytes(_jpeg_with_location())
    made = tmp_path / "made.heic"
    subprocess.run(["sips", "-s", "format", "heic", str(source), "--out", str(made)],
                   check=True, capture_output=True, timeout=60)
    data = made.read_bytes()
    if MARKER not in data:
        pytest.skip("this sips wrote no camera details into its HEIC")
    return data


@pytest.fixture(params=sorted(_UNCLEANABLE) + ["real_heic_from_sips"])
def uncleanable(request, tmp_path) -> Path:
    if request.param == "real_heic_from_sips":
        if shutil.which("sips") is None:
            pytest.skip("no sips on this computer")
        name, data = "IMG_0042.jpg", _sips_heic(tmp_path)
    else:
        name, make = _UNCLEANABLE[request.param]
        data = make()
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _leaked(sent: list[bytes]) -> bool:
    """Whether any of *sent* carries the marker, read as it is or as base64."""
    for data in sent:
        if MARKER in data:
            return True
        for chunk in data.split(b'"'):
            try:
                if MARKER in base64.b64decode(chunk, validate=True):
                    return True
            except ValueError:
                continue
    return False


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------


def test_the_cleaner_never_hands_back_a_picture_it_cannot_clean(uncleanable):
    data = uncleanable.read_bytes()
    with pytest.raises(photo_privacy.PictureNotCleaned) as refused:
        photo_privacy.without_hidden_details(data, name=uncleanable.name)
    assert refused.value.code == "PICTURE_NOT_CLEANED"
    words = str(refused.value)
    assert uncleanable.name in words and "JPEG or PNG" in words
    with pytest.raises(photo_privacy.PictureNotCleaned):
        photo_privacy.without_hidden_details_file(uncleanable)


def test_a_picture_it_can_clean_still_goes_through_cleaned(tmp_path):
    """JPEG, PNG, WebP and a drawing holding a photo: cleaned, never refused."""
    photo = _jpeg_with_location()
    for fmt in ("PNG", "WEBP"):
        out = io.BytesIO()
        Image.new("RGB", (8, 8)).save(out, format=fmt, exif=_exif().tobytes())
        assert MARKER not in photo_privacy.without_hidden_details(out.getvalue())
    assert MARKER not in photo_privacy.without_hidden_details(photo)
    drawing = _svg_holding(photo, "jpeg").replace(
        b"<image", b"<metadata><rdf:RDF><cc:Work>KilnTestPhoneCo</cc:Work></rdf:RDF></metadata><image",
    )
    clean = photo_privacy.without_hidden_details(drawing, name="logo.svg")
    assert not _leaked([clean]) and b"<image" in clean and b"<metadata" not in clean


def test_bytes_that_are_no_picture_pass_as_they_are():
    """A model or a G-code is never a picture: nothing to clean, nothing refused."""
    for name, data in (("part.stl", b"solid part\nendsolid part\n"), ("part.gcode", b"G28\nG1 X1\n")):
        assert photo_privacy.without_hidden_details(data, name=name) is data


# ---------------------------------------------------------------------------
# Nothing a picture could hide in is passed on without being read
# ---------------------------------------------------------------------------


def _drawing(inner: str) -> bytes:
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">' + inner + "</svg>").encode()


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def _webp_chunk(kind: bytes, data: bytes) -> bytes:
    return kind + struct.pack("<I", len(data)) + data + (b"\x00" if len(data) % 2 else b"")


def _riff(*chunks: bytes) -> bytes:
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _addresses_as_a_browser_reads_them(drawing: bytes) -> list[bytes]:
    """What every ``data:`` address in *drawing* holds, read the way a
    browser reads one: references written out, percent signs decoded, and
    base64 decoded whatever spaces or padding it carries."""
    import html
    from urllib.parse import unquote_to_bytes

    held = []
    for head, body in re.findall(r"(?i)data:([^,\"'()<>]*),([^\"'()<>]*)", drawing.decode("utf-8", "replace")):
        raw = unquote_to_bytes(html.unescape(body))
        if re.search(r"(?i);\s*base64\s*$", head):
            raw = re.sub(rb"\s", b"", raw).rstrip(b"=")
            try:
                raw = base64.b64decode(raw + b"=" * (-len(raw) % 4))
            except ValueError:
                continue
        held.append(raw)
    return held


_LOCATION = MARKER + b" 37.7749 -122.4194"
_UNKNOWN_PICTURE = b"\x00\x13NOT-A-KNOWN-KIND" + _LOCATION
_PERCENT_JPEG = "".join(f"%{b:02X}" for b in _jpeg_with_location())

#: Each place a picture's details could ride, in a file whose kind Kiln
#: cleans.  Kiln cannot read what is there, so each is refused.
_HIDING_PLACES = {
    "drawing_holds_an_unknown_kind_as_an_image": _drawing(
        '<image href="data:image/x-raw;base64,' + base64.b64encode(_UNKNOWN_PICTURE).decode() + '"/>'
    ),
    "drawing_holds_a_percent_written_photo_as_other_data": _drawing(
        '<image href="data:application/octet-stream,' + _PERCENT_JPEG + '"/>'
    ),
    "drawing_holds_base64_it_cannot_read": _drawing(
        '<image href="data:application/octet-stream;base64,'
        + base64.b64encode(_jpeg_with_location()).decode().replace("A", "!", 1) + '"/>'
    ),
    "drawing_holds_data_outside_any_address": _drawing(
        "<x:kept>" + base64.b64encode(_jpeg_with_location()).decode() + "</x:kept>"
    ),
    "drawing_names_a_character_only_its_document_type_knows": _drawing(
        '<image href="data:application/octet-stream;base64,'
        + base64.b64encode(_jpeg_with_location()).decode().replace("/", "&slash;", 1) + '"/>'
    ),
    "jpeg_with_a_section_kiln_does_not_know": (
        _jpeg_with_location()[:2] + b"\xff\xf0" + struct.pack(">H", 2 + len(_LOCATION)) + _LOCATION
        + _jpeg_with_location()[2:]
    ),
    "png_with_a_required_section_kiln_does_not_know": (
        b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0))
        + _png_chunk(b"Kiln", _LOCATION) + _png_chunk(b"IDAT", zlib.compress(b"\x00\x00"))
        + _png_chunk(b"IEND", b"")
    ),
    "animated_webp_frame_with_a_section_kiln_does_not_know": _riff(
        _webp_chunk(b"VP8X", bytes([0x02]) + b"\x00" * 9),
        _webp_chunk(b"ANIM", b"\x00" * 6),
        _webp_chunk(b"ANMF", b"\x00" * 16 + _webp_chunk(b"VP8L", b"\x2f" + b"\x00" * 4) + _webp_chunk(b"XTRA", _LOCATION)),
    ),
}


@pytest.mark.parametrize("case", sorted(_HIDING_PLACES))
def test_nothing_a_picture_could_hide_in_is_passed_on_unread(case):
    data = _HIDING_PLACES[case]
    name = "logo.svg" if data.startswith(b"<svg") else "photo.jpg"
    with pytest.raises(photo_privacy.PictureNotCleaned):
        photo_privacy.without_hidden_details(data, name=name)


@pytest.mark.parametrize("href", [
    "data:image/jpeg ; base64,{photo}",
    "data:application/octet-stream;base64,{photo_with_references}",
    "DATA:image/jpeg;base64,{photo_on_two_lines}",
])
def test_a_drawing_written_the_ways_a_browser_reads_it_is_still_cleaned(href):
    """Spaces in an address's kind, a character written as a reference, a
    picture filed under another kind: each is read, and the picture cleaned."""
    photo = base64.b64encode(_jpeg_with_location()).decode()
    drawing = _drawing('<image href="' + href.format(
        photo=photo, photo_with_references=photo.replace("/", "&#47;"),
        photo_on_two_lines=photo[:60] + "\n" + photo[60:],
    ) + '"/>')
    assert any(MARKER in held for held in _addresses_as_a_browser_reads_them(drawing))
    out = photo_privacy.without_hidden_details(drawing, name="logo.svg")
    held = _addresses_as_a_browser_reads_them(out)
    assert held and not any(MARKER in h for h in held) and b"<image" in out


def _wrapped(data: bytes, width: int) -> str:
    text = base64.b64encode(data).decode()
    return "\n".join(text[i:i + width] for i in range(0, len(text), width))


#: Encoded data a reader of base64 reads straight through: wrapped in short
#: lines, broken by spaces, or written with character references.
_SPLIT_DATA = {
    "wrapped_in_60_character_lines": _drawing("<x:blob>" + _wrapped(_jpeg_with_location(), 60) + "</x:blob>"),
    "broken_by_a_space_every_eight": _drawing(
        "<desc>" + " ".join(textwrap.wrap(base64.b64encode(_jpeg_with_location()).decode(), 8)) + "</desc>"
    ),
    "broken_by_character_references": _drawing(
        "<desc>" + "".join(
            f"&#x{ord(c):X};" if i % 40 == 39 else c
            for i, c in enumerate(base64.b64encode(_jpeg_with_location()).decode())
        ) + "</desc>"
    ),
    "in_an_attribute_wrapped_in_lines": _drawing('<g data-kept="' + _wrapped(zlib.compress(_jpeg_with_location()), 50) + '"/>'),
}


@pytest.mark.parametrize("case", sorted(_SPLIT_DATA))
def test_encoded_data_split_up_is_still_found(case):
    with pytest.raises(photo_privacy.PictureNotCleaned):
        photo_privacy.without_hidden_details(_SPLIT_DATA[case], name="logo.svg")


def test_a_drawing_programs_own_copy_of_the_work_is_left_out():
    """Illustrator keeps its own copy of the work (and any photo placed in it)
    in a private element; it is left out, and the drawing goes on."""
    pgf = _wrapped(zlib.compress(_jpeg_with_location()), 76)
    drawing = _drawing(
        '<rect width="5" height="5"/><switch><foreignObject requiredExtensions="http://ns.adobe.com/AdobeIllustrator/10.0/">'
        f'<i:pgf id="adobe_illustrator_pgf">{pgf}</i:pgf></foreignObject></switch>'
    )
    out = photo_privacy.without_hidden_details(drawing, name="logo.svg")
    assert b"pgf" not in out and b"<rect" in out


def test_where_a_drawing_program_kept_its_files_is_left_out():
    """Inkscape writes the person's folders and file names into a drawing
    (the photo a tracing came from, where it was last exported)."""
    drawing = _drawing(
        '<sodipodi:namedview inkscape:current-layer="layer1"/>'
        '<image sodipodi:absref="/Users/someone/Pictures/IMG_0042.jpg" xlink:href="IMG_0042.jpg"'
        ' inkscape:export-filename="/Users/someone/Desktop/logo.png" width="5" height="5"/>'
    )
    out = photo_privacy.without_hidden_details(drawing, name="logo.svg")
    assert b"/Users/someone" not in out and b"namedview" not in out and b"<image" in out


def test_geometry_and_words_are_never_taken_for_data():
    """A traced logo's long path (whole numbers and spaces) and a long line of
    words go through untouched."""
    path = "M " + " ".join(f"{1000 + (i * 37) % 900} {2000 + (i * 53) % 800} L" for i in range(60)) + " Z"
    words = "Kiln Logo Version 2 Designed By Someone For The Kiln Printing Platform Made In 2026 And Beyond"
    drawing = _drawing(f'<path d="{path}"/><text>{words}</text><desc>{words}</desc>')
    assert photo_privacy.without_hidden_details(drawing, name="logo.svg") is drawing


def test_bytes_after_a_webps_last_section_are_left_out():
    """A few bytes inside a WebP after its last section are never read, so
    they never leave with it."""
    out = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 120, 200)).save(out, format="WEBP")
    body = out.getvalue()[12:] + b"KILN!!"
    webp = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body
    clean = photo_privacy.without_hidden_details(webp, name="photo.webp")
    assert b"KILN!!" not in clean
    with Image.open(io.BytesIO(clean)) as image:
        assert image.size == (8, 8)


def test_a_drawing_with_a_font_and_nothing_hidden_is_kept_exactly():
    """A drawing's own data (an embedded font) is not a picture: it stays,
    byte for byte, and nothing is refused."""
    font = base64.b64encode(b"wOF2" + bytes(range(256)) * 4).decode()
    drawing = _drawing(
        f'<style>@font-face{{src:url(data:font/woff2;base64,{font})}}</style><rect width="5" height="5"/>'
    )
    assert photo_privacy.without_hidden_details(drawing, name="logo.svg") is drawing


#: Files built so that a reader that looks back over what it read spends
#: minutes on them; one pass reads each in a moment.
_HOSTILE = {
    "comments_that_close_before_no_drawing": ('<?xml version="1.0"?>' + "<!-- -->" * 40),
    "comments_that_never_close": ('<?xml version="1.0"?>' + "<!--" * 20_000),
    "packets_that_never_close": _drawing("<?xpacket " * 20_000).decode(),
    "addresses_with_no_comma": _drawing("data:" * 40_000).decode(),
    "metadata_that_never_closes": _drawing("<metadata>" * 20_000).decode(),
}


@pytest.mark.parametrize("case", sorted(_HOSTILE))
def test_a_hostile_drawing_is_read_in_one_pass(case, tmp_path):
    """Run apart, with a time limit: a reader that looks back can take
    minutes, and the servers read these files too."""
    hostile = tmp_path / "logo.svg"
    hostile.write_text(_HOSTILE[case], encoding="utf-8")
    code = (
        "import sys\nfrom kiln import photo_privacy as p\n"
        "try:\n    p.without_hidden_details(open(sys.argv[1], 'rb').read(), name='logo.svg')\n"
        "except p.PictureNotCleaned:\n    pass\n"
    )
    env = {**os.environ, "PYTHONPATH": str(SRC.parent), "KILN_SANDBOX": "1"}
    try:
        done = subprocess.run([sys.executable, "-c", code, str(hostile)], env=env, capture_output=True, timeout=20)
    except subprocess.TimeoutExpired:
        pytest.fail(f"{case}: still reading after 20 s")
    assert done.returncode == 0, done.stderr.decode()[-500:]


# ---------------------------------------------------------------------------
# Kept beside a carved part
# ---------------------------------------------------------------------------


def test_a_carved_part_never_keeps_a_picture_it_cannot_clean(uncleanable, tmp_path):
    part = tmp_path / "tray.stl"
    part.write_bytes(b"solid tray\nendsolid tray\n")
    known = carved_picture.identity(str(uncleanable))
    if uncleanable.suffix.lower() in carved_picture.PICTURE_KINDS:
        assert known is not None  # the carve still records which picture it was
    assert carved_picture.keep_beside(str(part), str(uncleanable)) is None
    note = Path(carved_picture.note_path_for(str(part)))
    assert not note.exists() or not _leaked([note.read_bytes()])
    said = carved_picture.why_not_kept(str(uncleanable))
    assert "not kept with the part" in said and "JPEG or PNG" in said


# ---------------------------------------------------------------------------
# Sent to Kiln's servers: every picture input of every served tool
# ---------------------------------------------------------------------------


def _served_picture_doors() -> list[tuple[str, str, str, str]]:
    """``(tool, route, parameter, how)`` for every input of every tool this
    install sends to Kiln's servers that can carry a picture file: the image
    door, and every file parameter (a file parameter takes any file)."""
    manifest = json.loads((SRC / "pro_tool_manifest.json").read_text(encoding="utf-8"))
    entries: list[tuple[str, dict]] = []
    tools = manifest.get("tools")
    entries += list(tools.items()) if isinstance(tools, dict) else [(t.get("name"), t) for t in tools or []]
    entries += list(((manifest.get("served_public") or {}).get("tools") or {}).items())
    doors = []
    for name, entry in entries:
        inputs = (entry or {}).get("inputs") or {}
        if isinstance(inputs.get("image"), str):
            doors.append((name, "image", inputs["image"], "one"))
        for param, how in (inputs.get("files") or {}).items():
            doors.append((name, "files", param, how))
    return sorted(set(doors))


_DOORS = _served_picture_doors()


def test_the_picture_doors_were_found():
    routes = {(route, how) for _t, route, _p, how in _DOORS}
    assert {("image", "one"), ("files", "one"), ("files", "many"), ("files", "inline")} <= routes
    assert len(_DOORS) > 50


@pytest.fixture
def servers(monkeypatch):
    """Kiln's servers, taking every upload; what each upload carried is kept."""
    import httpx

    sent: list[bytes] = []

    def post(url, **kwargs):
        _name, body, _type = kwargs["files"]["file"]
        sent.append(body if isinstance(body, bytes) else body.read())
        token = {"image_token": "i" * 32, "file_token": "f" * 32, "artifact_token": "a" * 32}
        return mock.Mock(status_code=200, json=lambda: {"status": "success", **token})

    monkeypatch.setattr(served_makes, "_bearer", lambda: "bearer-token")
    monkeypatch.setattr(httpx, "post", post)
    return sent


def _call_value(how: str, path: Path):
    if how == "many":
        return [str(path)]
    if how == "inline":
        return f"photo:{path}"
    return str(path)


@pytest.mark.parametrize("tool,route,param,how", _DOORS, ids=lambda v: str(v))
def test_no_served_tool_sends_a_heic_photo_with_its_location(tool, route, param, how, servers, tmp_path):
    photo = tmp_path / "IMG_0042.jpg"
    photo.write_bytes(_heic_with_location())
    inputs = {route: param} if route == "image" else {"files": {param: how}}
    _kwargs, refusal = served_makes.send_inputs(tool, {param: _call_value(how, photo)}, inputs)
    assert not _leaked(servers), f"{tool}.{param} sent the photo with where it was taken"
    assert refusal is not None and refusal["code"] == "PICTURE_NOT_CLEANED", refusal
    assert "IMG_0042.jpg" in refusal["error"] and "JPEG or PNG" in refusal["error"]


@pytest.mark.parametrize("route,how", [("image", "one"), ("files", "one"), ("files", "many"), ("files", "inline")])
def test_no_door_sends_any_picture_it_cannot_clean(route, how, uncleanable, servers):
    param = "picture"
    inputs = {route: param} if route == "image" else {"files": {param: how}}
    _kwargs, refusal = served_makes.send_inputs("a_served_tool", {param: _call_value(how, uncleanable)}, inputs)
    if route == "image" and uncleanable.suffix.lower() not in served_makes._SENDABLE_IMAGE_TYPES:
        pytest.skip("the image door takes no file of this name")
    assert not _leaked(servers)
    assert refusal is not None and refusal["code"] == "PICTURE_NOT_CLEANED", refusal


def test_a_picture_it_can_clean_still_reaches_the_servers_without_its_location(servers, tmp_path):
    photo = tmp_path / "dog.jpg"
    photo.write_bytes(_jpeg_with_location())
    for inputs, value in (({"image": "p"}, str(photo)), ({"files": {"p": "one"}}, str(photo))):
        _kwargs, refusal = served_makes.send_inputs("a_served_tool", {"p": value}, inputs)
        assert refusal is None
    assert len(servers) == 2 and not _leaked(servers)


def test_a_carve_sent_to_kilns_servers_is_refused_not_sent(servers, tmp_path, monkeypatch):
    """A signed-in decoration runs on Kiln's servers; a picture that cannot
    be cleaned is the answer's refusal, and the tool never runs there."""
    import kiln.server as srv
    from kiln import served_public

    manifest = json.loads((SRC / "pro_tool_manifest.json").read_text(encoding="utf-8"))
    entry = manifest["served_public"]["tools"]["decorate_surface"]
    model = tmp_path / "tray.stl"
    model.write_bytes(b"solid tray\nendsolid tray\n")
    photo = tmp_path / "IMG_0042.jpg"
    photo.write_bytes(_heic_with_location())
    monkeypatch.setattr(srv, "_served_bearer", lambda: ("bearer-token", None))
    ran = mock.Mock(side_effect=AssertionError("the tool ran on Kiln's servers"))
    monkeypatch.setattr(srv, "_pro_api_call", ran)
    answer, miss = served_public.ask(
        "decorate_surface", {"model_path": str(model), "content": str(photo), "face": "top"}, entry,
    )
    assert not _leaked(servers) and not ran.called
    assert miss is None and answer["code"] == "PICTURE_NOT_CLEANED" and answer["success"] is False


# ---------------------------------------------------------------------------
# Sent to Gemini, with the person's own key
# ---------------------------------------------------------------------------


def test_gemini_is_never_sent_a_picture_it_cannot_clean(uncleanable):
    from kiln.generation import GenerationError
    from kiln.generation.gemini import _encode_image_file

    with pytest.raises(GenerationError) as refused:
        _encode_image_file(str(uncleanable))
    assert refused.value.code == "PICTURE_NOT_CLEANED" and "JPEG or PNG" in str(refused.value)


def test_gemini_is_sent_a_photo_without_where_it_was_taken(tmp_path):
    from kiln.generation.gemini import _encode_image_file

    photo = tmp_path / "dog.jpg"
    photo.write_bytes(_jpeg_with_location())
    part = _encode_image_file(str(photo))
    assert MARKER not in base64.b64decode(part["inlineData"]["data"])


# ---------------------------------------------------------------------------
# The census: every function here that sends a file's bytes off this computer
# ---------------------------------------------------------------------------

#: Functions that send a file's bytes off this computer and never send a
#: person's picture, each with why.  Every other one goes through
#: :mod:`kiln.photo_privacy`.
NEVER_A_PERSONS_PICTURE = {
    "_pro_order_bridge.py::_ask": "passes on the one file quote hands it",
    "_pro_order_bridge.py::quote": "a model file for a print quote, refused unless it is a model kind",
    "cli/served_commands.py::_verify_file": "a released file checked byte for byte against its release, not kept",
    "generation/meshy.py::retexture": "a model sent to be textured",
    "generation/stability.py::generate": "a text prompt, no file",
    "generation/stability.py::_request": "what generate builds: a text prompt",
    "generation/visual_verify.py::_score_image": "Kiln's own render of a model",
    "history_courier.py::_carry_models": "the models of this computer's design history",
    "history_vault.py::bundle": "the models of this computer's design history",
    "history_vault.py::sync_from_library": "the models of this computer's design library",
    "history_vault.py::_with_art": "a preset's picture Kiln's servers sent this computer, cleaned there",
    "history_vault.py::_with_part": "a model a saved feature imports",
    "marketplaces/myminifactory.py::upload_model": "the model a person publishes on their own listing",
    "marketplaces/thingiverse.py::upload_model": "the model a person publishes on their own listing",
    "printers/elegoo.py::_upload_file_v3": "a print file sent to the person's own printer",
    "printers/moonraker.py::_request": "a print file sent to the person's own printer",
    "printers/moonraker.py::_post": "a print file sent to the person's own printer",
    "printers/octoprint.py::_request": "a print file sent to the person's own printer",
    "printers/octoprint.py::_post": "a print file sent to the person's own printer",
    "stage_link.py::_upload": "a model for the 3D view",
}

_SENDS = {"post", "put", "patch", "request", "_request", "_ask"}


def _reads_a_file(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in (
        "read", "read_bytes",
    )


_CLEANERS = {"without_hidden_details", "without_hidden_details_file"}


def _file_senders() -> dict[str, bool]:
    """``{"path::function": whether it calls the cleaner}`` for every function
    that posts a file or base64-encodes one it read."""
    found: dict[str, bool] = {}
    for path in sorted(SRC.rglob("*.py")):
        if "data" in path.relative_to(SRC).parts[:1]:
            continue
        text = path.read_text(encoding="utf-8")
        for fn in ast.walk(ast.parse(text)):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            read_names = {
                target.id
                for node in ast.walk(fn) if isinstance(node, ast.Assign) and _reads_a_file(node.value)
                for target in node.targets if isinstance(target, ast.Name)
            }
            sends = cleans = False
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name in _CLEANERS:
                    cleans = True
                if name in _SENDS and any(k.arg == "files" for k in node.keywords):
                    sends = True
                if name in ("b64encode", "standard_b64encode", "urlsafe_b64encode") and node.args and (
                    _reads_a_file(node.args[0])
                    or (isinstance(node.args[0], ast.Name) and node.args[0].id in read_names)
                ):
                    sends = True
            if sends:
                found[f"{path.relative_to(SRC).as_posix()}::{fn.name}"] = cleans
    return found


def test_every_function_that_sends_a_file_cleans_a_picture_or_says_why_not():
    senders = _file_senders()
    assert len(senders) >= 20, "the census found too few senders to be reading the code"
    unasked = sorted(k for k, cleans in senders.items() if not cleans and k not in NEVER_A_PERSONS_PICTURE)
    assert not unasked, (
        f"these send a file's bytes off this computer without kiln.photo_privacy: {unasked}. "
        "Clean a person's picture there, or add a row saying why no picture goes through it."
    )
    stale = sorted(set(NEVER_A_PERSONS_PICTURE) - set(senders))
    assert not stale, f"rows for functions that no longer send a file: {stale}"
    both = sorted(k for k in NEVER_A_PERSONS_PICTURE if senders.get(k))
    assert not both, f"these clean pictures now; take their rows out: {both}"
