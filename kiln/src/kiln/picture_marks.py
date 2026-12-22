"""Draw the marks a picture carries onto the picture.

A picture for the person may come with marks: a lettered box around a part,
or a note on a number the picture's owner already drew on it, each with a
line of plain words.  :func:`draw` puts the boxes and their letters on the
picture and the words in a band under it, with the credit under the words,
and returns the result as a JPEG.  No words are drawn over the picture.

The marks are drawn only on the exact picture they were placed on:
:func:`matches` compares the picture's fingerprint with the one the marks
came with, and a picture that differs is shown as it is.

A mark is ``{"tag": "A", "box": [x0, y0, x1, y1], "says": "..."}`` with the
box as fractions of the picture's width and height, and optionally
``"tag_at"`` (``left``, ``right``, ``above``, ``below``); or
``{"maker": "1", "says": "..."}`` for a number already on the picture, with an
optional ``"color"`` naming the color of that number.
"""

from __future__ import annotations

import hashlib
import io
import logging
import textwrap
from typing import Any

logger = logging.getLogger(__name__)

#: The most marks one picture carries.
MAX_MARKS = 12
#: The longest line of words one mark carries.
MAX_WORDS = 400
#: The width a marked picture is drawn at.
WIDTH = 1200

_YELLOW = (255, 214, 10)
_RED = (240, 78, 35)
_BAND = (24, 24, 26)
_WHITE = (255, 255, 255)
_GRAY = (160, 160, 165)
_BLACK = (0, 0, 0)
_NUMBER_COLORS = {
    "red": _RED,
    "green": (34, 160, 80),
    "blue": (30, 110, 220),
    "orange": (235, 130, 20),
    "teal": (0, 150, 160),
    "violet": (150, 80, 200),
    "yellow": _YELLOW,
}
_TAG_PLACES = ("left", "right", "above", "below")


def fingerprint(data: bytes) -> str:
    """The fingerprint of a picture's bytes."""
    return hashlib.sha256(data).hexdigest()


def matches(data: bytes, expected: Any) -> bool:
    """Whether *data* is the exact picture a set of marks was placed on."""
    return isinstance(expected, str) and len(expected) == 64 and fingerprint(data) == expected.lower()


def well_formed(marks: Any) -> list[dict[str, Any]]:
    """*marks* when every one of them can be drawn, else ``[]``."""
    if not isinstance(marks, list) or not 0 < len(marks) <= MAX_MARKS:
        return []
    for mark in marks:
        if not isinstance(mark, dict):
            return []
        says = mark.get("says")
        if not isinstance(says, str) or not says.strip() or len(says) > MAX_WORDS:
            return []
        if "box" in mark:
            box, tag = mark.get("box"), mark.get("tag")
            if not isinstance(tag, str) or not 0 < len(tag) <= 2:
                return []
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                return []
            if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 1 for v in box):
                return []
            if not (box[0] < box[2] and box[1] < box[3]):
                return []
            if mark.get("tag_at") not in (None, *_TAG_PLACES):
                return []
        else:
            number = mark.get("maker")
            if not isinstance(number, str) or not 0 < len(number) <= 3:
                return []
    return marks


def _chip(d: Any, x: float, y: float, size: int, text: str, font: Any, *, round_: bool, fill: tuple[int, int, int]) -> None:
    box = (x, y, x + size, y + size)
    (d.ellipse if round_ else d.rectangle)(box, fill=fill, outline=_BLACK, width=2)
    bb = d.textbbox((0, 0), text, font=font)
    d.text(
        (x + (size - (bb[2] - bb[0])) / 2 - bb[0], y + (size - (bb[3] - bb[1])) / 2 - bb[1]),
        text, font=font, fill=_BLACK if fill == _YELLOW else _WHITE,
    )


def draw(data: bytes, marks: Any, *, credit: str = "") -> bytes | None:
    """*data* with *marks* drawn on it, as JPEG bytes; ``None`` when the
    marks are malformed or the picture cannot be read.  Never raises."""
    marks = well_formed(marks)
    if not marks:
        return None
    try:
        from PIL import Image, ImageDraw, ImageFont

        im = Image.open(io.BytesIO(data))
        im.seek(0)
        im = im.convert("RGB")
        im = im.resize((WIDTH, max(1, round(im.height * WIDTH / im.width))), Image.LANCZOS)
        w, h = im.size
        d = ImageDraw.Draw(im)
        line_w, tag_s = 7, 58
        tag_font = ImageFont.load_default(size=44)
        for mark in marks:
            if "box" not in mark:
                continue
            x0, y0, x1, y1 = (round(v * s) for v, s in zip(mark["box"], (w, h, w, h), strict=False))
            d.rectangle((x0 - 3, y0 - 3, x1 + 3, y1 + 3), outline=_BLACK, width=line_w + 6)
            d.rectangle((x0, y0, x1, y1), outline=_YELLOW, width=line_w)
            at = mark.get("tag_at") or ("left" if x0 - tag_s - 4 >= 0 else "right")
            tx, ty = {
                "left": (x0 - tag_s - 4, y0), "right": (x1 + 4, y0),
                "above": (x0, y0 - tag_s - 4), "below": (x0, y1 + 4),
            }[at]
            _chip(d, min(max(0, tx), w - tag_s), min(max(0, ty), h - tag_s), tag_s, mark["tag"], tag_font,
                  round_=False, fill=_YELLOW)
        key_font = ImageFont.load_default(size=36)
        small = ImageFont.load_default(size=22)
        chip_s, pad, gap, line_h = 48, 26, 16, 46
        rows = [(mark, textwrap.wrap(mark["says"], 58)) for mark in marks]
        credit_lines = textwrap.wrap(f"{credit.rstrip('. ')}.  Marks and words: Kiln, kiln3d.com" if credit.strip()
                                     else "Marks and words: Kiln, kiln3d.com", 100)
        band_h = pad + sum(max(chip_s, line_h * len(lines)) + gap for _, lines in rows) + 30 * len(credit_lines) + pad // 2
        out = Image.new("RGB", (w, h + band_h), _BAND)
        out.paste(im, (0, 0))
        d = ImageDraw.Draw(out)
        y = h + pad
        for mark, lines in rows:
            numbered = "box" not in mark
            _chip(d, pad, y, chip_s, mark["maker"] if numbered else mark["tag"], key_font, round_=numbered,
                  fill=_NUMBER_COLORS.get(str(mark.get("color") or ""), _RED) if numbered else _YELLOW)
            for i, line in enumerate(lines):
                d.text((pad + chip_s + 22, y + 4 + i * line_h), line, font=key_font, fill=_WHITE)
            y += max(chip_s, line_h * len(lines)) + gap
        for i, line in enumerate(credit_lines):
            d.text((pad, y + 2 + 30 * i), line, font=small, fill=_GRAY)
        buffer = io.BytesIO()
        out.save(buffer, format="JPEG", quality=88)
        return buffer.getvalue()
    except Exception:  # noqa: BLE001 -- a picture that cannot be marked is shown as it is
        logger.debug("marks not drawn", exc_info=True)
        return None
