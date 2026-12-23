"""A slicer that is a real program, for a computer that has none.

Kiln starts it the way it starts PrusaSlicer or the OrcaSlicer family, reads
what it wrote, and never knows the difference: the settings, the plate Kiln
lays out, the command line and every record of what was made from what are the
real ones.  Only the slicing is not.  It reads the file it is handed, and the
G-code it writes says how many parts were in it, so a test can count what
really reached the printer.

:func:`put` writes it over a program already standing at a slicer's path.
Every part a test slices with it is a cube, twelve triangles.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

#: What the sliced file says of the parts in it, and of each one's width.
_COUNT = "; parts sliced: "
_WIDTH = "; part width: "

_PROGRAM = r'''
import re, struct, sys, zipfile
from pathlib import Path
from xml.etree import ElementTree

args = sys.argv[1:]
body = Path(sys.argv[0]).with_name("body.gcode").read_text()


def named(tag):
    return tag.rsplit("}", 1)[-1]


def corners(path):
    """Every part in the file, as its corners where it stands."""
    if path.lower().endswith(".3mf"):
        return in_a_3mf(path)
    raw = Path(path).read_bytes()
    count = struct.unpack_from("<I", raw, 80)[0]
    points = [struct.unpack_from("<9f", raw, 96 + 50 * i) for i in range(count)]
    points = [[p[0:3], p[3:6], p[6:9]] for p in points]
    return [[v for tri in points[i:i + 12] for v in tri] for i in range(0, count, 12)]


def in_a_3mf(path):
    with zipfile.ZipFile(path) as held:
        models = {n: ElementTree.fromstring(held.read(n)) for n in held.namelist() if n.endswith(".model")}
    objects = {
        (name, found.get("id")): found
        for name, root in models.items() for found in root.iter() if named(found.tag) == "object"
    }

    def moved(points, how):
        t = [float(n) for n in (how or "1 0 0 0 1 0 0 0 1 0 0 0").split()]
        return [tuple(sum(p[r] * t[3 * r + c] for r in range(3)) + t[9 + c] for c in range(3)) for p in points]

    def parts(name, key):
        found = objects[(name, key)]
        out = []
        for piece in found.iter():
            if named(piece.tag) == "component":
                there = next((v for k, v in piece.attrib.items() if named(k) == "path"), "/" + name).lstrip("/")
                out += [moved(p, piece.get("transform")) for p in parts(there, piece.get("objectid"))]
        points = [
            tuple(float(v.get(a)) for a in "xyz") for v in found.iter() if named(v.tag) == "vertex"
        ]
        faces = [
            [int(t.get(a)) for a in ("v1", "v2", "v3")] for t in found.iter() if named(t.tag) == "triangle"
        ]
        return out + [[points[n] for face in faces[i:i + 12] for n in face] for i in range(0, len(faces), 12)]

    return [
        moved(part, item.get("transform"))
        for name, root in models.items() for item in root.iter() if named(item.tag) == "item"
        for part in parts(name, item.get("objectid"))
    ]


def width(part):
    return max(p[0] for p in part) - min(p[0] for p in part)


def sliced(path, filaments):
    found = corners(path)
    said = "; parts sliced: %d\n; part width: %g\n" % (len(found), max(width(p) for p in found))
    colors = "".join("T%d\nG1 X120 Y120 E1.5\n" % n for n in range(filaments)) if filaments > 1 else ""
    printed, off, ended = body.partition("M104 S0")
    return printed + colors + off + ended.replace("; filament used [g]", said + "; filament used [g]", 1)


def after(flag):
    return args[args.index(flag) + 1]


if "--duplicate" in args and "--export-3mf" in args:
    part = corners(args[-1])[0]
    x, y, z = (min(p[a] for p in part) for a in range(3))
    many, step = int(after("--duplicate")), width(part) + 5
    points = "".join('<vertex x="%g" y="%g" z="%g"/>' % (p[0] - x, p[1] - y, p[2] - z) for p in part)
    faces = "".join('<triangle v1="%d" v2="%d" v3="%d"/>' % (n, n + 1, n + 2) for n in range(0, len(part), 3))
    items = "".join(
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 %g 90 0"/>' % (10 + n * step) for n in range(many)
    )
    with zipfile.ZipFile(after("--output"), "w") as plate:
        plate.writestr("3D/3dmodel.model", (
            '<?xml version="1.0"?><model unit="millimeter" '
            'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources><object id="1" type="model">'
            "<mesh><vertices>%s</vertices><triangles>%s</triangles></mesh></object></resources>"
            "<build>%s</build></model>"
        ) % (points, faces, items))
elif "--export-gcode" in args:
    Path(after("--output")).write_text(sliced(after("--export-gcode"), 1))
elif "--slice" in args:
    many = len(after("--load-filaments").split(";")) if "--load-filaments" in args else 1
    Path(after("--outputdir"), "plate_1.gcode").write_text(sliced(args[-1], many))
'''


def put(path: str, body: str) -> None:
    """Make the program at *path* this one, writing *body* as its G-code."""
    folder = Path(path).with_name(f"{Path(path).name}-inside")
    folder.mkdir(exist_ok=True)
    (folder / "slicer.py").write_text(_PROGRAM)
    (folder / "body.gcode").write_text(body)
    Path(path).write_text(f'#!/bin/sh\nexec "{sys.executable}" -IS "{folder / "slicer.py"}" "$@"\n')
    Path(path).chmod(0o755)


def said(parts: int, width: float) -> str:
    """What the program writes of the parts it sliced."""
    return f"{_COUNT}{parts}\n{_WIDTH}{width:g}\n"


def parts_in(sliced: bytes) -> int:
    """How many parts the program sliced into this file."""
    found = re.findall(re.escape(_COUNT) + r"(\d+)", sliced.decode())
    return sum(int(n) for n in found)


def width_in(sliced: bytes) -> float:
    """How wide the parts in this file are."""
    return max(float(n) for n in re.findall(re.escape(_WIDTH) + r"([\d.]+)", sliced.decode()))
