"""Region maps — the one door for "here is how this mesh is divided up".

A region map answers a question about STRUCTURE: which stretches of
surface the segmenter considers one piece.  The colors on it are ID
labels, chosen by counting, and they mean nothing about filament.

That is the whole reason this module exists.  Rendered through the plain
product path, a region map comes out as a red mug with a magenta handle
sitting in studio light — pixel-for-pixel the language Kiln uses for
"here is what your object will look like when it prints".  A user who
sees one reads a color proposal, checks it against the spools in the AMS,
and finds it wrong, because it was never about filament.  The JSON beside
it says so, but the JSON does not travel: the image gets pasted into a
chat, a message, a doc, and arrives with no caption at all.

So the disambiguation has to be in the pixels, and every caller has to
get it.  :func:`render_region_map` is that shared door — palette,
shading, chrome, callouts and legend in one place — and the treatment it
applies is deliberately un-product-like:

* matte, quantized shading with no rim or highlight (:mod:`kiln.colored_renderer`
  ``shading="matte"``),
* a flat field in Kiln's warm black with no background gradient, so nothing implies a
  ground plane or a print bed,
* a muted drafting palette no one would mistake for a spool of filament,
* header and footer strips that say what the colors mean, burned into
  the image at both ends so a crop of either half still carries it,
* numbered callouts on the object plus a numbered legend, so the image
  identifies its own regions when it is all that is left,
* callouts that never sit on top of each other: crowded discs are pushed
  apart and tied back to their region with a leader line, so a cluster
  of small regions (a thread, a rim) still reads as N distinct numbers,
* Kiln's brand rail across the top — the same chrome the inline stage
  and the /view page wear — so the diagram is recognisably a Kiln
  document and not a screenshot out of a slicer.

Callers pass a triangle soup and a face-to-region mapping and get a PNG
back.  They must NOT re-derive the palette: :func:`region_palette` is the
same function this renderer uses, so a legend built from it always names
the color that is actually on screen.
"""

from __future__ import annotations

import colorsys
import contextlib
import math
import os
import tempfile
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from kiln import _fonts

if TYPE_CHECKING:
    from collections.abc import Sequence

    from kiln._vec import Vec3

__all__ = [
    "REGION_MAP_DISCLAIMER",
    "RegionMapResult",
    "region_palette",
    "render_region_map",
]

# ---------------------------------------------------------------------------
# The sentence this whole module exists to put on the image
# ---------------------------------------------------------------------------

#: Burned into the header of every region map.  Short enough to survive a
#: thumbnail, explicit enough that nobody checks it against their spools.
REGION_MAP_DISCLAIMER = "Colors are region ID labels, not filament colors."

#: Burned into the footer, so a crop that loses the header still carries
#: the correction.
_FOOTER_DISCLAIMER = (
    "Diagram of how the surface divides. Filament colors are chosen separately."
)

_DEFAULT_TITLE = "REGION MAP"

# ---------------------------------------------------------------------------
# Document palette — a diagram in Kiln's warm blacks, not a studio
# ---------------------------------------------------------------------------

#: The sheet is the web app's page (#0B0908): flat, with no gradient and no
#: print bed, so nothing implies a ground plane.  Everything on it is ink
#: from the same palette: warm white (#F4F2EF), its quiet line (#97918A).
_PAPER = (11, 9, 8)
_INK = (244, 242, 239)
_INK_QUIET = (151, 145, 138)
#: The dark of a number set on a light mark (a callout, a swatch).
_INK_ON_LIGHT = (11, 9, 8)

#: The brand rail, in Kiln's warm blacks: the top bar's surface (#141110),
#: its hairline (#2E2A27), its text (#F4F2EF) and its quiet line (#97918A),
#: the values the web app's top bar and the inline stage's ``#brand`` rail
#: draw with, so a region map and the 3D panel it was cut from share one
#: header.  Copied by value because a PNG cannot import a stylesheet; if the
#: rail changes, this changes with it.
_HEADER_BG = (20, 17, 16)
_HEADER_FG = (244, 242, 239)
_HEADER_SUB = (151, 145, 138)
_HEADER_RULE = (46, 42, 39)
#: Brand orange — the ember line in the mark and the I in the wordmark.
#: The signature, not the chrome: nothing else on the sheet is this color.
_EMBER = (255, 107, 43)
_BRAND_URL = "kiln3d.com"
#: The legend is a panel on the sheet, as a side panel is in the web app:
#: the top bar's surface with its hairline.
_LEGEND_BG = _HEADER_BG
_LEGEND_FG = _HEADER_FG
_RULE = _HEADER_RULE

_HEADER_H = 66

#: The mark as the rail draws it: a 26 px glyph whose shell is stroked at
#: the logo's own small-size weight (1.26 units of its 32-unit box), with a
#: 17 px bold wordmark tracked 0.15 em, 10 px after it.  The mark is drawn
#: this many times larger and scaled down, so its edges are smooth.
_MARK_PX = 26
_MARK_STROKE_UNITS = 1.26
_MARK_SUPERSAMPLE = 8
_WORDMARK_PX = 17
_WORDMARK_GAP = 10
_FOOTER_H = 38
_LEGEND_W = 244

#: Callout disc fill: the warm white, so the disc is findable as its own
#: mark on any region and on the sheet.
_CALLOUT_FILL = (244, 242, 239)

#: A region smaller than this many rendered pixels gets no callout disc —
#: a number floating on a three-pixel sliver identifies nothing and
#: covers the sliver up.  It still appears in the legend.
_MIN_CALLOUT_PX = 130

#: Legend rows.  Past this the map says how many it left out rather than
#: growing a column nobody can read.
_MAX_LEGEND_ROWS = 12

#: Clear space kept between two callout discs once they have been pushed
#: apart, and how far a disc may drift from its region before it gets a
#: leader line back to the point it labels.
_CALLOUT_GAP_PX = 4
_LEADER_AFTER_PX = 6

# ---------------------------------------------------------------------------
# Region palette
# ---------------------------------------------------------------------------


def region_palette(count: int) -> list[tuple[int, int, int]]:
    """Muted drafting colors, one per region id.

    A golden-ratio hue walk keeps sequential ids far apart on the wheel,
    but saturation and value stay in a deliberately washed-out band: a
    region map should not be able to pass for a photograph of a printed
    object, and high-chroma fills are most of what makes one look like
    it.  Nothing here is a filament color, so nothing here should look
    like one.

    Identification does not rest on telling these apart by eye — the
    numbered callouts and the legend do that — so the palette can afford
    to stay quiet.

    :param count: Number of regions.  Values below 1 yield one entry.
    :returns: RGB tuples indexed by region id.
    """
    palette: list[tuple[int, int, int]] = []
    for i in range(max(count, 1)):
        hue = (0.58 + i * 0.618033988749895) % 1.0
        sat = 0.20 if i % 2 == 0 else 0.30
        val = 0.80 if i % 3 != 2 else 0.63
        r, g, b = colorsys.hsv_to_rgb(hue, sat, val)
        palette.append((int(r * 255), int(g * 255), int(b * 255)))
    return palette


def _hex_of(rgb: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb)


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass
class RegionMapResult:
    """A rendered region map and what it says about itself."""

    path: str
    width: int
    height: int
    region_count: int
    #: RGB per region id — the same list the pixels were painted from.
    #: A caller building a legend outside the image reads it from here
    #: rather than calling :func:`region_palette` again, so the two can
    #: never drift into naming different colors for the same region.
    palette: list[tuple[int, int, int]] = field(default_factory=list)
    #: Region ids that got a numbered callout on the image.
    labeled_ids: list[int] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "width": self.width,
            "height": self.height,
            "region_count": self.region_count,
            "labeled_ids": list(self.labeled_ids),
            "legend_note": REGION_MAP_DISCLAIMER,
        }


# ---------------------------------------------------------------------------
# Renderer
# ---------------------------------------------------------------------------


def render_region_map(
    triangles: Sequence[tuple[Vec3, Vec3, Vec3]],
    face_region: Sequence[int],
    *,
    output_path: str | None = None,
    width: int = 1200,
    height: int = 900,
    elevation: float = 35.0,
    azimuth: float = 45.0,
    supersample: int = 2,
    region_count: int | None = None,
    region_area_fractions: Sequence[float] | None = None,
    title: str = _DEFAULT_TITLE,
    subject: str = "",
    note: str = "",
) -> RegionMapResult:
    """Render a mesh's segmentation as a labelled diagram.

    Every caller that shows a user how a mesh divides into regions goes
    through here, so the "these are labels, not filament" treatment is
    applied once rather than remembered per caller.

    :param triangles: Triangle soup — one ``(v0, v1, v2)`` per face, in
        the same order as ``face_region``.
    :param face_region: Region id per triangle.
    :param output_path: Where to write the PNG.  Defaults to a temp file.
    :param width: Output image width, chrome included.
    :param height: Output image height, chrome included.
    :param elevation: Camera elevation in degrees.
    :param azimuth: Camera azimuth in degrees.
    :param supersample: Supersampling factor for the 3D pass.
    :param region_count: Total regions, when it exceeds the highest id
        present in ``face_region`` (regions can exist off-camera).
    :param region_area_fractions: Optional 0-1 surface-area share per
        region id, for the legend.  Omitted rather than guessed when the
        caller does not have it — the segmenter owns that number.
    :param title: Heading text.
    :param subject: What was mapped — usually the mesh's file name.  Drawn
        beside the title so the sheet names its own object.
    :param note: Extra footer sentence appended after the disclaimer.
        The disclaimer itself is not overridable; it is the point.
    :returns: :class:`RegionMapResult`.
    :raises ValueError: on an empty mesh or a ``face_region`` whose
        length does not match ``triangles``.
    """
    from PIL import Image, ImageDraw

    from kiln.colored_renderer import render_colored_mesh
    from kiln.threemf_parser import ColoredTriangle

    if not triangles:
        raise ValueError("No triangles to render")
    if len(face_region) != len(triangles):
        raise ValueError(
            f"face_region has {len(face_region)} entries for "
            f"{len(triangles)} triangles"
        )

    total_regions = max(region_count or 0, max(face_region) + 1)
    palette = region_palette(total_regions)

    if output_path is None:
        from kiln.output_paths import kiln_output_dir

        out_dir = kiln_output_dir("kiln_region_maps")
        fd, output_path = tempfile.mkstemp(suffix=".png", dir=out_dir)
        os.close(fd)

    map_w = max(120, width - _LEGEND_W)
    map_h = max(120, height - _HEADER_H - _FOOTER_H)

    shaded = [
        ColoredTriangle(
            v0=tri[0], v1=tri[1], v2=tri[2], color=palette[face_region[i]]
        )
        for i, tri in enumerate(triangles)
    ]

    render = render_colored_mesh(
        shaded,
        output_path=os.path.join(
            os.path.dirname(output_path) or ".", "_region_map_field.png"
        ),
        width=map_w,
        height=map_h,
        elevation=elevation,
        azimuth=azimuth,
        background=_PAPER,
        supersample=supersample,
        # The two lines that stop this being a product render.
        shading="matte",
        background_gradient=False,
        # Ask the renderer where things landed instead of re-projecting.
        face_labels=list(face_region),
    )

    anchors = render.label_anchors or {}
    pixels = render.label_pixels or {}

    canvas = Image.new("RGB", (width, height), _PAPER)
    with Image.open(render.path) as field_img:
        canvas.paste(field_img.convert("RGB"), (0, _HEADER_H))
    with contextlib.suppress(OSError):
        os.unlink(render.path)

    draw = ImageDraw.Draw(canvas)

    # Which regions the image will identify by number: biggest first, by
    # the segmenter's area when it gave us one, else by what is actually
    # visible from this angle.
    ordered = sorted(
        range(total_regions),
        key=lambda rid: (
            -(region_area_fractions[rid] if region_area_fractions else 0.0),
            -pixels.get(rid, 0),
            rid,
        ),
    )
    # Chosen by area so the rows that matter survive the cap, but SHOWN
    # in id order: the ids are what a caller types into a paint request,
    # and a column someone can scan is one that counts upward.
    legend_ids = sorted(ordered[:_MAX_LEGEND_ROWS])
    # Every region the eye can find gets a number, legend row or not: a
    # colored patch with no callout is a region the reader cannot name,
    # and its id is its name.  The legend cap bounds the column, not the
    # picture.
    labeled_ids = [
        rid
        for rid in ordered
        if rid in anchors and pixels.get(rid, 0) >= _MIN_CALLOUT_PX
    ]

    # Why a legend row has no disc on the object.  A row the reader
    # cannot find in the picture and cannot be told why is worse than no
    # row, and "hidden" for a region that is on screen but three pixels
    # wide would be a plain untruth.
    statuses = {
        rid: (
            ""
            if rid in labeled_ids
            else ("not in this view" if rid not in anchors else "too small to label")
        )
        for rid in legend_ids
    }

    _draw_callouts(
        draw,
        labeled_ids,
        anchors,
        offset_y=_HEADER_H,
        field=(0, _HEADER_H, map_w, _HEADER_H + map_h),
    )
    _draw_header(
        canvas, draw, width, title=title, subject=subject, region_count=total_regions
    )
    _draw_legend(
        draw,
        canvas_w=width,
        canvas_h=height,
        palette=palette,
        legend_ids=legend_ids,
        statuses=statuses,
        total_regions=total_regions,
        area_fractions=region_area_fractions,
    )
    _draw_footer(draw, width, height, note=note)

    canvas.save(output_path, "PNG")
    return RegionMapResult(
        path=output_path,
        width=width,
        height=height,
        region_count=total_regions,
        palette=palette,
        labeled_ids=labeled_ids,
    )


# ---------------------------------------------------------------------------
# Chrome
# ---------------------------------------------------------------------------


def _draw_mark(canvas: Any, x: int, y: int) -> None:
    """Kiln's mark (``KilnLogo.tsx``: the kiln shell as one path, the ember
    line in brand orange) in a :data:`_MARK_PX` box at ``(x, y)``, drawn
    large on the rail's own color and scaled down, so its edges are smooth
    and blend into the rail rather than into black."""
    from PIL import Image, ImageDraw

    box = _MARK_PX * _MARK_SUPERSAMPLE
    unit = box / 32
    layer = Image.new("RGB", (box, box), _HEADER_BG)
    pen = ImageDraw.Draw(layer)
    pen.polygon(
        [(3.72 * unit, 17.94 * unit), (3.26 * unit, 19.46 * unit),
         (28.74 * unit, 19.46 * unit), (28.28 * unit, 17.94 * unit)],
        fill=_EMBER,
    )
    shell = [(12.76, 7), (7, 7), (1.6, 25), (30.4, 25), (25, 7), (19.24, 7)]
    pen.line(
        [(u * unit, v * unit) for u, v in shell],
        fill=_HEADER_FG,
        width=max(1, round(_MARK_STROKE_UNITS * unit)),
        joint="curve",
    )
    resample = getattr(Image, "Resampling", Image).LANCZOS
    glyph = layer.resize((_MARK_PX, _MARK_PX), resample)
    canvas.paste(glyph, (x, y))


def _draw_brand(canvas: Any, draw: Any, x: int, middle: int) -> int:
    """Kiln's mark and wordmark, as the inline stage's rail draws them,
    centered on the line at *middle*.  The wordmark is K·I·LN with the I in
    ember.  Returns the x just past the wordmark."""
    _draw_mark(canvas, x, middle - _MARK_PX // 2)
    font = _fonts.load_font(_WORDMARK_PX, bold=True)
    tracking = _WORDMARK_PX * 0.15
    # Capitals sit centered when the baseline is half a cap height below.
    baseline = middle + round(_WORDMARK_PX * 0.36)
    cx = x + _MARK_PX + _WORDMARK_GAP
    for ch, color in (("K", _HEADER_FG), ("I", _EMBER), ("L", _HEADER_FG),
                      ("N", _HEADER_FG)):
        draw.text((cx, baseline), ch, fill=color, font=font, anchor="ls")
        cx += draw.textlength(ch, font=font) + tracking
    return int(cx - tracking)


def _draw_header(
    canvas: Any, draw: Any, width: int, *, title: str, subject: str, region_count: int
) -> None:
    """The brand rail: who made this, what it is, and what its colors are not."""
    draw.rectangle([0, 0, width, _HEADER_H - 1], fill=_HEADER_BG)
    draw.line([(0, _HEADER_H - 1), (width, _HEADER_H - 1)], fill=_HEADER_RULE, width=1)

    end = _draw_brand(canvas, draw, 18, _HEADER_H // 2)
    divider = end + 18
    draw.line([(divider, 16), (divider, _HEADER_H - 16)], fill=_HEADER_RULE, width=1)

    tx = divider + 18
    title_font = _fonts.load_font(19, bold=True)
    # The title and the file name share one baseline.
    title_baseline = 30
    draw.text((tx, title_baseline), title.upper(), fill=_HEADER_FG, font=title_font, anchor="ls")
    if subject:
        sx = tx + draw.textlength(title.upper(), font=title_font) + 12
        draw.text((sx, title_baseline), subject, fill=_HEADER_SUB, font=_fonts.load_font(13), anchor="ls")
    draw.text((tx, 40), REGION_MAP_DISCLAIMER, fill=_HEADER_SUB, font=_fonts.load_font(13))

    right_font = _fonts.load_font(13)
    count_text = f"{region_count} region{'s' if region_count != 1 else ''}"
    tw = draw.textlength(count_text, font=right_font)
    draw.text((width - 18 - tw, 14), count_text, fill=_HEADER_FG, font=right_font)
    url_font = _fonts.load_font(12)
    uw = draw.textlength(_BRAND_URL, font=url_font)
    draw.text((width - 18 - uw, 40), _BRAND_URL, fill=_HEADER_SUB, font=url_font)


def _draw_footer(draw: Any, width: int, height: int, *, note: str) -> None:
    """The same correction again, at the other end of the image, on a bar
    that matches the top one: its surface, its hairline, its quiet line."""
    top = height - _FOOTER_H
    draw.rectangle([0, top, width, height], fill=_HEADER_BG)
    draw.line([(0, top), (width, top)], fill=_HEADER_RULE, width=1)
    text = _FOOTER_DISCLAIMER
    if note:
        text = f"{text}  {note}"
    font = _fonts.load_font(12)
    draw.text((18, top + 12), text, fill=_HEADER_SUB, font=font)
    made = f"Made with Kiln \u00b7 {_BRAND_URL}"
    mw = draw.textlength(made, font=font)
    # Never over the disclaimer: on a narrow sheet the brand line yields.
    if 18 + draw.textlength(text, font=font) + 24 + mw < width:
        draw.text((width - 18 - mw, top + 12), made, fill=_HEADER_SUB, font=font)


def _spread_callouts(
    anchors: dict[int, tuple[float, float]],
    radii: dict[int, int],
    field: tuple[int, int, int, int],
) -> dict[int, tuple[int, int]]:
    """Push overlapping discs apart until every number is legible.

    A thread ring or a rim segments into several thin regions whose
    visible centers land within a few pixels of each other; drawn where
    they fall, the discs stack and the top one hides the rest — a map that
    labels three regions with one readable number.  Pairwise repulsion,
    clamped to the field, separates them; the caller ties each moved disc
    back to its anchor with a leader so the number still points somewhere.
    """
    ids = list(anchors)
    pos = {rid: [float(anchors[rid][0]), float(anchors[rid][1])] for rid in ids}
    fx0, fy0, fx1, fy1 = field

    def _clamp(rid: int) -> None:
        r = radii[rid]
        pos[rid][0] = max(fx0 + r + 1, min(fx1 - r - 1, pos[rid][0]))
        pos[rid][1] = max(fy0 + r + 1, min(fy1 - r - 1, pos[rid][1]))

    for rid in ids:
        _clamp(rid)
    for _ in range(80):
        moved = False
        for i, a in enumerate(ids):
            for b in ids[i + 1 :]:
                dx = pos[b][0] - pos[a][0]
                dy = pos[b][1] - pos[a][1]
                dist = math.hypot(dx, dy)
                need = radii[a] + radii[b] + _CALLOUT_GAP_PX
                if dist >= need:
                    continue
                if dist < 1e-6:
                    # Coincident centers: separate along a fixed axis so
                    # the outcome is the same picture every run.
                    dx, dy, dist = 1.0, 0.0, 1.0
                push = (need - dist) / 2.0
                ux, uy = dx / dist, dy / dist
                pos[a][0] -= ux * push
                pos[a][1] -= uy * push
                pos[b][0] += ux * push
                pos[b][1] += uy * push
                _clamp(a)
                _clamp(b)
                moved = True
        if not moved:
            break
    return {rid: (int(round(p[0])), int(round(p[1]))) for rid, p in pos.items()}


def _draw_callouts(
    draw: Any,
    labeled_ids: Sequence[int],
    anchors: dict[int, tuple[int, int]],
    *,
    offset_y: int,
    field: tuple[int, int, int, int],
) -> None:
    """Numbered discs on the object — the identification that survives a crop."""
    font = _fonts.load_font(13, bold=True)
    radii: dict[int, int] = {}
    widths: dict[int, float] = {}
    origin: dict[int, tuple[float, float]] = {}
    for rid in labeled_ids:
        text = str(rid)
        widths[rid] = draw.textlength(text, font=font)
        radii[rid] = max(11, int(widths[rid] / 2) + 8)
        x, y = anchors[rid]
        origin[rid] = (float(x), float(y + offset_y))

    placed = _spread_callouts(origin, radii, field)

    # Leaders first so every disc sits on top of every line.
    for rid in labeled_ids:
        ox, oy = origin[rid]
        x, y = placed[rid]
        drift = math.hypot(x - ox, y - oy)
        if drift <= _LEADER_AFTER_PX:
            continue
        # From the anchor to the disc's rim, not its center: a line that
        # runs under the number is a line that crosses it out.
        r = radii[rid]
        ux, uy = (ox - x) / drift, (oy - y) / drift
        # A light line in a dark halo reads on a pale region and on the
        # dark sheet alike.
        end = (x + ux * r, y + uy * r)
        draw.line([(ox, oy), end], fill=_INK_ON_LIGHT, width=3)
        draw.line([(ox, oy), end], fill=_INK, width=1)
        draw.ellipse([ox - 3.5, oy - 3.5, ox + 3.5, oy + 3.5], fill=_INK_ON_LIGHT)
        draw.ellipse([ox - 2, oy - 2, ox + 2, oy + 2], fill=_INK)

    for rid in labeled_ids:
        x, y = placed[rid]
        r = radii[rid]
        draw.ellipse(
            [x - r, y - r, x + r, y + r], fill=_CALLOUT_FILL, outline=_INK_ON_LIGHT, width=2
        )
        draw.text((x - widths[rid] / 2, y - 8), str(rid), fill=_INK_ON_LIGHT, font=font)


def _draw_legend(
    draw: Any,
    *,
    canvas_w: int,
    canvas_h: int,
    palette: Sequence[tuple[int, int, int]],
    legend_ids: Sequence[int],
    statuses: dict[int, str],
    total_regions: int,
    area_fractions: Sequence[float] | None,
) -> None:
    """Swatch + number + share, so the image names its own regions."""
    x0 = canvas_w - _LEGEND_W
    y0 = _HEADER_H
    y1 = canvas_h - _FOOTER_H
    draw.rectangle([x0, y0, canvas_w, y1], fill=_LEGEND_BG)
    draw.line([(x0, y0), (x0, y1)], fill=_RULE, width=1)

    pad = 16
    draw.text(
        (x0 + pad, y0 + 14), "REGIONS", fill=_LEGEND_FG, font=_fonts.load_font(12, bold=True)
    )
    draw.text(
        (x0 + pad, y0 + 32),
        "label colors, not filament",
        fill=_INK_QUIET,
        font=_fonts.load_font(11),
    )

    row_font = _fonts.load_font(13)
    small_font = _fonts.load_font(11)
    num_font = _fonts.load_font(11, bold=True)
    y = y0 + 58
    row_h = 30
    swatch = 20

    for rid in legend_ids:
        if y + row_h > y1 - 20:
            break
        color = palette[rid] if rid < len(palette) else (160, 160, 160)
        draw.rectangle(
            [x0 + pad, y, x0 + pad + swatch, y + swatch], fill=color
        )
        num = str(rid)
        nw = draw.textlength(num, font=num_font)
        draw.text(
            (x0 + pad + swatch / 2 - nw / 2, y + 4), num, fill=_INK_ON_LIGHT, font=num_font
        )

        label = f"Region {rid}"
        status = statuses.get(rid, "")
        if status:
            # Say why there is no disc on the object rather than leaving a
            # legend row the reader cannot find anywhere in the picture.
            label += f"  ({status})"
        draw.text((x0 + pad + swatch + 10, y + 2), label, fill=_INK, font=row_font)

        if area_fractions is not None and rid < len(area_fractions):
            share = f"{area_fractions[rid] * 100:.0f}% of surface"
            draw.text(
                (x0 + pad + swatch + 10, y + 17),
                share,
                fill=_INK_QUIET,
                font=small_font,
            )
        y += row_h + (6 if area_fractions is not None else 0)

    remaining = total_regions - len(legend_ids)
    if remaining > 0:
        draw.text(
            (x0 + pad, min(y + 6, y1 - 24)),
            f"+{remaining} smaller region{'s' if remaining != 1 else ''}",
            fill=_INK_QUIET,
            font=small_font,
        )
