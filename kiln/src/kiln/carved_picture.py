"""The picture a carve put on a part, kept beside the part.

A part carved with a picture file keeps that picture in a note beside it,
``<part>.picture.json``: the picture's fingerprint, the name it was handed
over under, and its bytes.  The note names the part's own bytes
(``mesh_sha256``), so it describes only the part it sits beside, and it
travels wherever the part is kept (:data:`kiln.asset_store._COMPANION_SUFFIXES`).
The original file can then be moved or deleted: the part still has its
picture.  What is kept is the picture without the details hidden in its file
(where it was taken, the camera): :mod:`kiln.photo_privacy`.  A picture whose
details cannot be removed is never kept; the carve's reply says so
(:func:`why_not_kept`).

Best effort throughout: a picture that could not be kept never costs a
carve that already succeeded.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

#: The note's file name, after the part's own.
SUFFIX = ".picture.json"
SCHEMA = "kiln.carved_picture"
#: The largest picture kept in a note.  A larger one is still recorded by
#: fingerprint and name in the carve's own record; only its bytes are left.
MAX_PICTURE_BYTES = 8 * 1024 * 1024
#: The file kinds read as a picture.
PICTURE_KINDS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})


def note_path_for(part_path: str) -> str:
    """The note's path for a part (``<part>.picture.json``)."""
    return part_path + SUFFIX


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _kept_bytes(path: str) -> bytes:
    """The picture's bytes as they are kept: without the details hidden in
    the file (where it was taken, the camera), :mod:`kiln.photo_privacy`.
    Raises :class:`kiln.photo_privacy.PictureNotCleaned` for a picture whose
    details cannot be removed."""
    from kiln.photo_privacy import without_hidden_details

    with open(path, "rb") as handle:
        return without_hidden_details(handle.read(), name=os.path.basename(path))


def identity(picture_path: Any) -> dict[str, Any] | None:
    """``{"sha256", "name"}`` for a picture file as it is kept, or ``None``
    when *picture_path* is not a readable picture file.  A picture that is
    never kept (too large, or its details cannot be removed) is named by the
    fingerprint of the file as it is."""
    from kiln.photo_privacy import PictureNotCleaned

    try:
        path = str(picture_path or "")
        if os.path.splitext(path)[1].lower() not in PICTURE_KINDS or not os.path.isfile(path):
            return None
        if os.path.getsize(path) > MAX_PICTURE_BYTES:
            # Never kept, so never read whole: its fingerprint as it is.
            return {"sha256": _sha256_file(path), "name": os.path.basename(path)}
        try:
            kept = _kept_bytes(path)
        except PictureNotCleaned:
            return {"sha256": _sha256_file(path), "name": os.path.basename(path)}
        return {"sha256": hashlib.sha256(kept).hexdigest(), "name": os.path.basename(path)}
    except OSError:
        return None


def keep_beside(part_path: str, picture_path: Any) -> dict[str, Any] | None:
    """Keep *picture_path* in a note beside *part_path*.

    Returns the picture's :func:`identity`, or ``None`` when there is no
    picture to keep, it is larger than :data:`MAX_PICTURE_BYTES`, its
    hidden details cannot be removed, or the note could not be written
    (:func:`why_not_kept` words which).
    """
    from kiln.photo_privacy import PictureNotCleaned

    known = identity(picture_path)
    if known is None or not os.path.isfile(part_path):
        return None
    try:
        path = str(picture_path)
        if os.path.getsize(path) > MAX_PICTURE_BYTES:
            return None
        try:
            data = _kept_bytes(path)
        except PictureNotCleaned:
            return None
        note = {
            "_meta": {"schema": SCHEMA, "version": 1},
            "mesh_sha256": _sha256_file(part_path),
            "picture": {
                **known,
                "ext": os.path.splitext(path)[1].lower(),
                "bytes_b64": base64.b64encode(data).decode("ascii"),
            },
        }
        target = note_path_for(part_path)
        tmp = f"{target}.{os.getpid()}.part"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(note, handle)
        os.replace(tmp, target)
        return known
    except OSError:
        logger.debug("carved picture not kept beside %s", part_path, exc_info=True)
        return None


def why_not_kept(picture_path: Any) -> str:
    """The sentence a carve's reply says when :func:`keep_beside` kept no
    picture for *picture_path*: what was not kept, why, that the carve is
    done, and what to do to keep it."""
    from kiln.photo_privacy import PictureNotCleaned, not_cleaned_sentence

    path = str(picture_path or "")
    name = os.path.basename(path) or "The picture"
    done = "The carve itself is done"
    try:
        if os.path.getsize(path) > MAX_PICTURE_BYTES:
            return (
                f"{name} is larger than the {MAX_PICTURE_BYTES // (1024 * 1024)} MB Kiln keeps beside a "
                f"part, so it was not kept with the part. {done}; to keep the picture with it, carve "
                "with a smaller copy of the picture."
            )
        _kept_bytes(path)
    except PictureNotCleaned:
        return not_cleaned_sentence(
            name, so="it was not kept with the part",
            then=f"{done}; to keep the picture with it, save the picture as a JPEG or PNG and carve with that file.",
        )
    except OSError:
        pass
    return f"Kiln couldn't keep {name} with the part. {done}, and the picture file is where it was."


def read_note(raw: bytes | str, part_sha256: str) -> tuple[dict[str, Any], bytes] | None:
    """The picture a note holds: ``({"sha256", "name", "ext"}, bytes)``.

    ``None`` unless the note names the part *part_sha256* and its bytes are
    the ones its fingerprint says.
    """
    try:
        note = json.loads(raw)
        picture = note["picture"]
        if note.get("mesh_sha256") != part_sha256:
            return None
        data = base64.b64decode(picture["bytes_b64"], validate=True)
        if hashlib.sha256(data).hexdigest() != picture["sha256"]:
            return None
        return {k: str(picture.get(k) or "") for k in ("sha256", "name", "ext")}, data
    except (ValueError, KeyError, TypeError):
        return None


def read_beside(part_path: str) -> tuple[dict[str, Any], bytes] | None:
    """The picture kept beside *part_path* (:func:`read_note`), or ``None``."""
    try:
        with open(note_path_for(part_path), "rb") as handle:
            raw = handle.read()
        return read_note(raw, _sha256_file(part_path))
    except OSError:
        return None


__all__ = [
    "MAX_PICTURE_BYTES", "PICTURE_KINDS", "SCHEMA", "SUFFIX",
    "identity", "keep_beside", "note_path_for", "read_beside", "read_note", "why_not_kept",
]
