"""A part carved with a picture keeps that picture beside it."""

from __future__ import annotations

import hashlib
import json
import os

import pytest

from kiln import asset_store, carved_picture


@pytest.fixture
def part(tmp_path):
    path = tmp_path / "tray.stl"
    path.write_bytes(b"solid tray\nendsolid tray\n")
    return str(path)


@pytest.fixture
def photo(tmp_path):
    from PIL import Image

    path = tmp_path / "rex.png"
    Image.new("RGB", (8, 8), (10, 120, 200)).save(path)
    return str(path)


def test_the_picture_is_kept_by_its_fingerprint_and_name(part, photo):
    kept = carved_picture.keep_beside(part, photo)
    data = open(photo, "rb").read()
    assert kept == {"sha256": hashlib.sha256(data).hexdigest(), "name": "rex.png"}
    os.remove(photo)  # the original is gone: the part still has it
    known, held = carved_picture.read_beside(part)
    assert held == data and known == {**kept, "ext": ".png"}


def test_the_note_describes_only_the_part_it_was_written_for(part, photo, tmp_path):
    carved_picture.keep_beside(part, photo)
    other = tmp_path / "other.stl"
    other.write_bytes(b"solid other\nendsolid other\n")
    os.replace(carved_picture.note_path_for(part), carved_picture.note_path_for(str(other)))
    assert carved_picture.read_beside(str(other)) is None


def test_bytes_that_are_not_the_fingerprints_are_not_read(part, photo):
    carved_picture.keep_beside(part, photo)
    path = carved_picture.note_path_for(part)
    note = json.load(open(path))
    note["picture"]["sha256"] = "0" * 64
    json.dump(note, open(path, "w"))
    assert carved_picture.read_beside(part) is None


def test_a_file_that_is_no_picture_is_not_kept(part, tmp_path):
    text = tmp_path / "notes.txt"
    text.write_text("hello")
    assert carved_picture.identity(str(text)) is None
    assert carved_picture.keep_beside(part, str(text)) is None
    assert carved_picture.identity("Rex") is None  # words to carve, not a file


def test_a_picture_past_the_limit_is_named_but_not_kept(part, photo, monkeypatch):
    monkeypatch.setattr(carved_picture, "MAX_PICTURE_BYTES", 4)
    assert carved_picture.identity(photo) is not None
    assert carved_picture.keep_beside(part, photo) is None
    assert not os.path.exists(carved_picture.note_path_for(part))


def test_the_picture_follows_the_part_wherever_it_is_kept(part, photo, tmp_path):
    carved_picture.keep_beside(part, photo)
    assert carved_picture.SUFFIX in asset_store._COMPANION_SUFFIXES
    home = tmp_path / "kept" / "tray.stl"
    home.parent.mkdir()
    home.write_bytes(open(part, "rb").read())
    asset_store.carry_companions(part, str(home))
    assert carved_picture.read_beside(str(home)) is not None
