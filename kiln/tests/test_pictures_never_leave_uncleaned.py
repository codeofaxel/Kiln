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
import shutil
import struct
import subprocess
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
