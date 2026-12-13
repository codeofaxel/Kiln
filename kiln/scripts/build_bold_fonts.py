"""Build the bold Fredoka and Oswald files Kiln ships from their variable fonts.

    python kiln/scripts/build_bold_fonts.py SRC_DIR OUT_DIR

SRC_DIR holds the upstream variable fonts, Fredoka.ttf and Oswald.ttf (both
SIL Open Font License 1.1, no reserved names).  Needs fontTools and
skia-pathops; neither is a dependency of Kiln.

Each file is the font's Bold instance, fixed at weight 700, overlaps merged, overlaps merged, then two kinds of debris the merge leaves
removed: a point repeated in a row (a zero-length edge), a spur where an
outline runs out and back to a point it already passed (a loop enclosing
under MIN_AREA square font units), a tiny loop where an outline crosses
itself (under MAX_CROSS_LOOP), a hair-thin spike (a point whose two
edges meet at under SPIKE_DEG and enclose under MIN_AREA), and a speck
contour under MIN_AREA.
"""
import os
import sys

from fontTools.ttLib import TTFont
from fontTools.ttLib.tables._g_l_y_f import GlyphCoordinates
from fontTools.ttLib.tables.ttProgram import Program
from fontTools.varLib.instancer import OverlapMode, instantiateVariableFont

MIN_AREA = 10.0  # square font units, at 1000 units per em
MAX_CROSS_LOOP = 60.0  # square font units: 0.006 mm2 on a 10 mm letter
SPIKE_DEG = 60.0


def area(pts):
    return 0.5 * sum(pts[i][0] * pts[(i + 1) % len(pts)][1] - pts[(i + 1) % len(pts)][0] * pts[i][1] for i in range(len(pts)))


def cut_spurs(kept):
    """Remove every loop between two visits to one point that encloses
    under MIN_AREA, keeping the first visit; repeat until none is left."""
    cut = 0
    changed = True
    while changed:
        changed = False
        seen = {}
        for i, (p, _on) in enumerate(kept):
            if p in seen:
                j = seen[p]
                loop = [q for q, _ in kept[j:i + 1]]
                if abs(area(loop)) < MIN_AREA:
                    on = kept[j][1] | kept[i][1]
                    kept = kept[:j] + [(p, on)] + kept[i + 1:]
                    cut += i - j
                    changed = True
                    break
            seen[p] = i
    return kept, cut


def _cross(a, b, c, d):
    """Where segment a-b properly crosses segment c-d, else None."""
    (x1, y1), (x2, y2), (x3, y3), (x4, y4) = a, b, c, d
    den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if den == 0:
        return None
    t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den
    u = -((x1 - x2) * (y1 - y3) - (y1 - y2) * (x1 - x3)) / den
    if 0 < t < 1 and 0 < u < 1:
        return (round(x1 + t * (x2 - x1)), round(y1 + t * (y2 - y1)))
    return None


def cut_crossings(kept):
    """Where the outline's control polygon crosses itself and the loop
    between the two crossing edges encloses under MAX_CROSS_LOOP, replace
    the loop with an on-curve point at the crossing; repeat until none."""
    cut = 0
    changed = True
    while changed:
        changed = False
        n = len(kept)
        for i in range(n):
            a, b = kept[i][0], kept[(i + 1) % n][0]
            for j in range(i + 2, min(n, i + 12)):
                if (j + 1) % n == i:
                    continue
                c, d = kept[j][0], kept[(j + 1) % n][0]
                x = _cross(a, b, c, d)
                if x is None:
                    continue
                loop = [x] + [q for q, _ in kept[i + 1:j + 1]]
                if abs(area(loop)) < MAX_CROSS_LOOP:
                    kept = kept[:i + 1] + [(x, 1)] + kept[j + 1:]
                    cut += j - i
                    changed = True
                    break
            if changed:
                break
    return kept, cut


def cut_spikes(kept):
    """Drop each point where the outline turns back on itself: its two
    edges meet at under SPIKE_DEG and the triangle they make encloses under
    MIN_AREA.  Repeat until none is left."""
    import math

    cut = 0
    changed = True
    while changed and len(kept) > 3:
        changed = False
        n = len(kept)
        for i in range(n):
            a, p, b = kept[i - 1][0], kept[i][0], kept[(i + 1) % n][0]
            u = (a[0] - p[0], a[1] - p[1])
            v = (b[0] - p[0], b[1] - p[1])
            lu, lv = math.hypot(*u), math.hypot(*v)
            if lu == 0 or lv == 0:
                continue
            cos = max(-1.0, min(1.0, (u[0] * v[0] + u[1] * v[1]) / (lu * lv)))
            if math.degrees(math.acos(cos)) < SPIKE_DEG and abs(area([a, p, b])) < MIN_AREA:
                kept = kept[:i] + kept[i + 1:]
                cut += 1
                changed = True
                break
    return kept, cut


def clean(font):
    glyf = font["glyf"]
    changed = {}
    for name in font.getGlyphOrder():
        g = glyf[name]
        if g.isComposite() or g.numberOfContours <= 0:
            continue
        coords, ends, flags = g.getCoordinates(glyf)
        new_c, new_f, new_e = [], [], []
        start = 0
        dropped = merged = 0
        for end in ends:
            pts = [(tuple(coords[i]), flags[i] & 1) for i in range(start, end + 1)]
            start = end + 1
            kept = []
            for p, on in pts:
                if kept and kept[-1][0] == p:
                    kept[-1] = (p, kept[-1][1] | on)
                    merged += 1
                else:
                    kept.append((p, on))
            while len(kept) > 1 and kept[0][0] == kept[-1][0]:
                kept[0] = (kept[0][0], kept[0][1] | kept[-1][1])
                kept.pop()
                merged += 1
            kept, cut = cut_spurs(kept)
            merged += cut
            kept, cut = cut_crossings(kept)
            merged += cut
            kept, cut = cut_spikes(kept)
            merged += cut
            kept, cut = cut_spurs(kept)
            merged += cut
            if len(kept) < 3 or abs(area([p for p, _ in kept])) < MIN_AREA:
                dropped += 1
                continue
            new_c.extend(p for p, _ in kept)
            new_f.extend(on for _, on in kept)
            new_e.append(len(new_c) - 1)
        if dropped or merged:
            g.coordinates = GlyphCoordinates(new_c)
            g.flags = bytearray(new_f)
            g.endPtsOfContours = new_e
            g.numberOfContours = len(new_e)
            if getattr(g, "program", None) is None:
                g.program = Program()
            g.recalcBounds(glyf)
            changed[name] = (merged, dropped)
    return changed


def main(src_dir: str, out: str) -> None:
    for src, axes, name in [("Fredoka.ttf", {"wght": 700, "wdth": 100}, "Fredoka-Bold.ttf"), ("Oswald.ttf", {"wght": 700}, "Oswald-Bold.ttf")]:
        font = TTFont(os.path.join(src_dir, src), recalcTimestamp=False)
        fixed = instantiateVariableFont(font, axes, updateFontNames=True, overlap=OverlapMode.REMOVE)
        changed = clean(fixed)
        path = os.path.join(out, name)
        fixed.save(path)
        print(name, os.path.getsize(path), "bytes;", len(changed), "glyphs cleaned; e.g.", dict(list(changed.items())[:6]))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
