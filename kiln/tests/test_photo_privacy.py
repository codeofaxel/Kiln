"""A person's photo is kept and sent without the details hidden in it.

A phone photo carries where it was taken (latitude and longitude), the
camera and when.  None of it is needed to carve, print or show a picture.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import struct
import zlib
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image, ImageOps

from kiln import carved_picture, photo_privacy

#: Where a photo was taken, as a phone writes it (a house's coordinates).
GPS = {1: "N", 2: (37.0, 46.0, 30.0), 3: "W", 4: (122.0, 25.0, 10.0)}
_GPS_IFD, _ORIENTATION, _MAKE = 0x8825, 0x0112, 0x010F


def _phone_photo(fmt: str = "JPEG", *, sideways: bool = False, details: bool = True) -> bytes:
    """A small photo as a phone saves one: a wide red block on the left,
    stored sideways with "turn it" among its details when *sideways*."""
    image = Image.new("RGB", (40, 20), (255, 255, 255))
    for x in range(10):
        for y in range(20):
            image.putpixel((x, y), (200, 0, 0))
    exif = Image.Exif()
    if details:
        exif[_GPS_IFD] = GPS
        exif[_MAKE] = "PhoneCo"
    if sideways:
        image = image.rotate(90, expand=True)   # stored turned...
        exif[_ORIENTATION] = 6                   # ...with "turn it back" in its details
    out = io.BytesIO()
    image.save(out, format=fmt, **({"exif": exif.tobytes()} if len(exif) else {}))
    return out.getvalue()


def _details(data: bytes) -> dict:
    with Image.open(io.BytesIO(data)) as image:
        exif = image.getexif()
        return {"gps": dict(exif.get_ifd(_GPS_IFD)), "make": exif.get(_MAKE), "size": image.size}


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_where_it_was_taken_and_the_camera_are_gone(fmt):
    photo = _phone_photo(fmt)
    assert _details(photo)["gps"]  # the fixture really carries a location
    clean = photo_privacy.without_hidden_details(photo)
    assert _details(clean) == {"gps": {}, "make": None, "size": (40, 20)}


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_a_photo_stored_sideways_still_shows_the_way_the_person_saw_it(fmt):
    clean = photo_privacy.without_hidden_details(_phone_photo(fmt, sideways=True))
    with Image.open(io.BytesIO(clean)) as image:
        exif = image.getexif()
        assert dict(exif) == {_ORIENTATION: 6}  # "which way up", and nothing else
        upright = ImageOps.exif_transpose(image)
        assert upright.size == (40, 20)
        assert upright.getpixel((2, 10))[0] > 150 and upright.getpixel((35, 10))[1] > 150


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP"])
def test_the_picture_itself_is_untouched(fmt):
    """Not one pixel changes: the details are removed beside the image, never
    by decoding it and saving it again."""
    photo = _phone_photo(fmt, sideways=True)
    clean = photo_privacy.without_hidden_details(photo)
    with Image.open(io.BytesIO(photo)) as before, Image.open(io.BytesIO(clean)) as after:
        assert before.tobytes() == after.tobytes()


def test_the_picture_is_never_decoded(monkeypatch):
    """A file can state any size in a few bytes; a picture that is never
    decoded cannot make this step spend memory on it.  This PNG claims
    100,000 x 100,000 pixels and carries a location."""
    ihdr = struct.pack(">IIBBBBB", 100_000, 100_000, 8, 2, 0, 0, 0)
    exif = Image.Exif()
    exif[_GPS_IFD] = GPS
    giant = (
        b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"eXIf", exif.tobytes()[6:])
        + _chunk(b"IDAT", zlib.compress(b"\x00" * 64)) + _chunk(b"IEND", b"")
    )
    monkeypatch.setattr(Image, "open", mock.Mock(side_effect=AssertionError("decoded")))
    clean = photo_privacy.without_hidden_details(giant)
    assert b"eXIf" not in clean and clean.startswith(giant[:33])


def test_text_notes_and_a_second_picture_after_the_end_are_gone():
    """A phone can keep notes in text sections and a second picture (a depth
    map) after the end of the first, with its own location."""
    jpeg = _phone_photo("JPEG")
    with_comment = jpeg[:2] + b"\xff\xfe" + struct.pack(">H", 2 + 13) + b"home address!" + jpeg[2:]
    trailer = _phone_photo("JPEG")  # a whole second photo, location and all
    clean = photo_privacy.without_hidden_details(with_comment + trailer)
    assert b"home address!" not in clean and clean.endswith(b"\xff\xd9")
    assert clean.count(b"\xff\xd8") == 1 and _details(clean)["gps"] == {}

    png = _phone_photo("PNG", details=False)
    note = _chunk(b"tEXt", b"Location\x0037.7749,-122.4194")
    noted = png[:33] + note + png[33:]
    clean = photo_privacy.without_hidden_details(noted)
    assert b"37.7749" not in clean
    assert clean == png


def test_a_broken_picture_is_never_handed_back():
    """A picture whose sections cannot be followed may hold a location
    nobody can find, so it is refused, never passed on as it is."""
    jpeg = _phone_photo("JPEG")
    with pytest.raises(photo_privacy.PictureNotCleaned):
        photo_privacy.without_hidden_details(jpeg[:40])
    # A WebP header with nothing after it holds nothing hidden.
    assert photo_privacy.without_hidden_details(b"RIFF\x04\x00\x00\x00WEBP") == b"RIFF\x04\x00\x00\x00WEBP"


def _chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def test_a_picture_with_nothing_hidden_keeps_its_exact_bytes():
    plain = _phone_photo("PNG", details=False)
    assert photo_privacy.without_hidden_details(plain) is plain


def test_bytes_that_are_no_picture_are_left_alone():
    assert photo_privacy.without_hidden_details(b"solid part\nendsolid\n") == b"solid part\nendsolid\n"


def test_the_persons_own_file_is_never_changed(tmp_path):
    original = tmp_path / "dog.jpg"
    original.write_bytes(_phone_photo())
    before = original.read_bytes()
    copy = photo_privacy.without_hidden_details_file(original)
    assert copy != original and _details(copy.read_bytes())["gps"] == {}
    assert original.read_bytes() == before
    shouting = tmp_path / "BULL.JPG"
    shouting.write_bytes(_phone_photo())
    assert photo_privacy.without_hidden_details_file(shouting).suffix == ".JPG"
    plain = tmp_path / "plain.png"
    plain.write_bytes(_phone_photo("PNG", details=False))
    assert photo_privacy.without_hidden_details_file(plain) == plain


def test_a_carved_picture_is_kept_beside_its_part_without_where_it_was_taken(tmp_path):
    part = tmp_path / "tray.stl"
    part.write_bytes(b"solid tray\nendsolid tray\n")
    photo = tmp_path / "dog.jpg"
    photo.write_bytes(_phone_photo())
    known = carved_picture.keep_beside(str(part), str(photo))
    kept, data = carved_picture.read_beside(str(part))
    assert _details(data)["gps"] == {}
    assert known["sha256"] == kept["sha256"] == hashlib.sha256(data).hexdigest()
    assert carved_picture.identity(str(photo))["sha256"] == known["sha256"]
    raw = json.loads(Path(carved_picture.note_path_for(str(part))).read_text())
    assert _details(base64.b64decode(raw["picture"]["bytes_b64"]))["gps"] == {}


def test_a_picture_a_plain_install_sends_leaves_without_where_it_was_taken(tmp_path, monkeypatch):
    from kiln import served_makes

    photo = tmp_path / "dog.jpg"
    photo.write_bytes(_phone_photo())
    sent: dict = {}

    def post(url, **kw):
        name, handle, _type = kw["files"]["file"]
        sent["name"], sent["bytes"] = name, handle.read()
        return mock.Mock(status_code=200, json=lambda: {"image_token": "t" * 32})

    monkeypatch.setattr(served_makes, "_bearer", lambda: "bearer")
    monkeypatch.setattr("httpx.post", post)
    token, _said = served_makes._upload("/api/images/upload", Path(photo), None, "image_token")
    assert token == "t" * 32
    assert sent["name"] == "dog.jpg" and _details(sent["bytes"])["gps"] == {}


def test_a_file_already_at_the_copys_name_is_never_sent_in_its_place(tmp_path, monkeypatch):
    """Another program may have put a file where the cleaned copy goes; the
    copy is written fresh every time, so what leaves is this photo's."""
    from kiln import output_paths

    monkeypatch.setattr(output_paths, "kiln_temp_dir", lambda: str(tmp_path))
    photo = tmp_path / "dog.jpg"
    photo.write_bytes(_phone_photo())
    first = photo_privacy.without_hidden_details_file(photo)
    first.write_bytes(b"someone else's picture")
    again = photo_privacy.without_hidden_details_file(photo)
    assert again == first and _details(again.read_bytes())["size"] == (40, 20)
    assert oct(os.stat(first.parent).st_mode & 0o777) == "0o700"


def test_a_picture_too_large_to_keep_is_never_read_whole(tmp_path, monkeypatch):
    big = tmp_path / "huge.png"
    big.write_bytes(_phone_photo("PNG") + b"\0" * (carved_picture.MAX_PICTURE_BYTES + 1))
    monkeypatch.setattr(carved_picture, "_kept_bytes", mock.Mock(side_effect=AssertionError("read whole")))
    known = carved_picture.identity(str(big))
    assert known["sha256"] == hashlib.sha256(big.read_bytes()).hexdigest()
