"""The way to a mark on a part, and to a part in more than one color.

A logo, an image, text or an engraving on a part, and a part printed in more
than one color, each have a Kiln tool path that keeps what was asked: the
decoration door carves the mark and records which faces it made, and the
paint door turns those faces into a multi-color print file.  A make that
asks for either is told so under ``next_step``, the key every Kiln reply
uses for the call to make next.

A compiled OpenSCAD file is one solid.  When its source names more than one
color, the reply says the part prints in one color and names the path
that keeps the colors.
"""

from __future__ import annotations

import re
from typing import Any

#: The reply key for the call to make next.
NEXT_STEP_KEY = "next_step"

#: How a part will be printed, as ``decorate_surface``'s ``printed_by``
#: takes it: ``auto`` reads the person's own printers.
PRINTED_BY = ("auto", "my_printer", "print_service", "shared_file", "cad_file")

#: The longest color a person names for a mark or a part that is kept.
COLOR_WORDS_LIMIT = 40
#: The most of a call's color-per-word setting that is kept.
WORD_COLORS_LIMIT = 240

#: The ways to keep a mark on the face that prints against the bed, best first.
BED_FACE_CHOICES = (
    "set it flush into that face in a second color (mode='inlay'): one "
    "print file in two colors, the mark printing first and showing on that "
    "face, underneath the part or on top of a part printed upside down, like "
    "a lid; or cut it in, in one color (mode='deboss'); or raise it on a "
    "face that does not print on the bed (face='top')"
)

#: The path for a mark (logo, image, text, engraving) and its colors.
MARK_NEXT_STEP = (
    "For a logo, image or text on the part, call decorate_surface with the "
    "part and the mark: it cuts the mark in or raises it on the face you "
    "name, and records which faces it made. To print the mark in its own "
    "color, then call paint_decoration_faces on the decorated part: it "
    "writes one print file with the mark in a second color. For a mark on "
    "the face that prints against the bed, such as the top of a lid printed "
    f"upside down, {BED_FACE_CHOICES}. Kiln's own path keeps the colors; a "
    "mark drawn into the part's own OpenSCAD prints in the same color as "
    "the part."
)

#: The path for a part made of differently colored pieces.
COLOR_NEXT_STEP = (
    "To keep the colors, make each color its own part, in the same "
    "position, and put them in one print file with compose_multicolor_3mf. "
    "For a logo, image or text, call decorate_surface, then "
    "paint_decoration_faces on the decorated part."
)

#: Said when a compiled source names more than one color.
ONE_COLOR_SENTENCE = (
    "This OpenSCAD names {n} colors, but the file Kiln made from it is one "
    "solid, so it prints in one color, in whatever filament is loaded."
)

#: After a carve that recorded its faces.
PAINT_NEXT_STEP = (
    "To print the mark in its own color, call paint_decoration_faces with "
    "model_path set to this result's output_stl: it writes one print file "
    "with the mark in a second color."
)

#: A raised mark on the face that prints against the bed.
RAISED_ON_BED = (
    "The mark is raised on the bottom face, which prints against the bed, so "
    "the part would stand on the mark instead of on its own base. Instead, "
    f"{BED_FACE_CHOICES}."
)

RAISED_ON_BED_NEXT_STEP = (
    "Call decorate_surface again on the original part with mode='inlay' to "
    "set the mark flush into the bottom face in a second color, with "
    "mode='deboss' to cut it into the bottom face in one color, or with "
    "face='top' to raise it on top."
)

#: How to act on a style Kiln picked, in the tool's own settings.
STYLE_CHANGE = (
    "To change the style, call decorate_surface again on the part as it was "
    "before this mark, with mode='emboss' (raised), mode='deboss' (cut in) "
    "or mode='inlay' (flush in a second color, on the face that prints "
    "against the bed: face='bottom'). If the person's printer prints two "
    "colors in one print, pass two_color='yes'; if it prints one, "
    "two_color='no'. Pass the colors they named as mark_color and "
    "part_color, and printed_by when they said how it will be printed."
)

#: How to act on the size and font Kiln used for words, in the tool's own settings.
LETTERING_CHANGE = (
    "To change the lettering, call decorate_surface again on the part as it "
    "was, naming a font (font=) or the width of the words in mm (absolute_size_mm=)."
)

#: An inlay asked on a face that does not print against the bed.
INLAY_FACE_SENTENCE = (
    "A flush color inlay goes in the face that prints against the bed "
    "(face='bottom'), where it prints first. On a face that does not touch "
    "the bed, raise the mark (mode='emboss') and print it in its own color "
    "with paint_decoration_faces."
)

#: An inlay asked for a photo, which is carved in depth, not in one layer.
INLAY_CONTENT_SENTENCE = (
    "A flush color inlay takes a logo, text, an SVG or a QR code: a photo is "
    "carved in depth, so cut it in instead (mode='deboss')."
)

# A person's words asking for a mark on the part.
_MARK_WORDS = re.compile(
    r"\b(logos?|emblems?|badges?|crests?|monograms?|decals?|insignia|watermarks?|"
    r"engrav\w*|emboss\w*|deboss\w*|etch\w*|imprint\w*|"
    r"(?:an?|the|our|my|their|his|her) (?:image|picture|photo|drawing|artwork)|"
    r"text on|lettering|wording)\b",
    re.IGNORECASE,
)

# A person's words asking for more than one color.
_COLOR_WORDS = re.compile(
    r"\b(multi[- ]?colou?r\w*|multi[- ]?material|"
    r"(?:two|three|four|five|six|several|many|multiple|different|\d+)[- ]?colou?rs?|"
    r"(?:two|three|four|five|six|\d+)[- ]tone|in colou?rs?)\b",
    re.IGNORECASE,
)

# The same asks as they show in OpenSCAD source: a name or comment saying
# so, or a picture read in from a file.
_SOURCE_MARK = re.compile(
    r"(\b|_)(logo|emblem|badge|crest|monogram|decal|insignia|engrav\w*)(\b|_)|"
    r"\b(import|surface)\s*\([^)]*\.(svg|png|jpe?g|dxf)\b",
    re.IGNORECASE,
)

# ``color("name")`` / ``color('#hex')`` and ``color([r, g, b])``.
_COLOR_STRING = re.compile(r"""\bcolor\s*\(\s*(["'])([^"']+)\1""")
_COLOR_VECTOR = re.compile(r"\bcolor\s*\(\s*(\[[^\]]*\])")


def asks_for_a_mark(text: str | None) -> bool:
    """Whether *text* asks for a logo, image, text or engraving on a part."""
    return bool(text and _MARK_WORDS.search(text))


def asks_for_colors(text: str | None) -> bool:
    """Whether *text* asks for a part in more than one color."""
    return bool(text and _COLOR_WORDS.search(text))


def next_step_for_words(text: str | None) -> str | None:
    """The ``next_step`` sentence for a person's words, or ``None``."""
    if asks_for_a_mark(text) or asks_for_colors(text):
        return MARK_NEXT_STEP
    return None


def scad_color_count(scad_code: str | None) -> int:
    """How many different colors the OpenSCAD source names."""
    if not scad_code:
        return 0
    names = {m.group(2).strip().lower() for m in _COLOR_STRING.finditer(scad_code)}
    names |= {re.sub(r"\s+", "", m.group(1)) for m in _COLOR_VECTOR.finditer(scad_code)}
    names.discard("")
    return len(names)


def scad_asks_for_a_mark(scad_code: str | None) -> bool:
    """Whether the OpenSCAD source names a logo or reads a picture in."""
    return bool(scad_code and _SOURCE_MARK.search(scad_code))


def steer_compile(response: dict[str, Any], scad_code: str | None) -> dict[str, Any]:
    """Say, on a compile's reply, what the source's colors and marks need.

    A source naming more than one color gets the one-color sentence (in
    ``warnings``) and the path that keeps the colors; a source drawing a
    logo or reading a picture gets the decoration path.  A ``next_step``
    already on the reply is kept.  Never raises.
    """
    try:
        colors = scad_color_count(scad_code)
        if colors > 1:
            response.setdefault("warnings", []).append(ONE_COLOR_SENTENCE.format(n=colors))
            response.setdefault(NEXT_STEP_KEY, COLOR_NEXT_STEP)
        elif scad_asks_for_a_mark(scad_code):
            response.setdefault(NEXT_STEP_KEY, MARK_NEXT_STEP)
    except Exception:  # noqa: BLE001 -- a hint never costs a make
        pass
    return response


# Old names, still importable.  spelling-ok: old names
ONE_COLOUR_SENTENCE = ONE_COLOR_SENTENCE  # spelling-ok: old name
