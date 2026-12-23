"""One colored model file, read as the colors it prints in.

A modelling program saves a multi-color object as ONE file whose surfaces
carry materials: a glTF (``.glb`` / ``.gltf``) names each material's base
color, an OBJ names its materials and a MTL file beside it gives their
colors.  A color printer wants one body per filament.  This module is the
one reading of such a file's colors in Kiln:

* :func:`file_colors` says which materials the file's surfaces use and the
  color of each, without loading its geometry;
* :func:`split_by_material` writes one STL per material, in millimeters and
  standing Z-up, and says which filament each prints from, and
  :meth:`SplitModel.compose` makes the print file of them: a body per color,
  or one object painted in its colors when the materials are faces of one
  surface;
* :func:`file_to_slice` is what every slicing door does with a glTF: the file
  the slicer is handed for it, in the file's colors, or as one shape when it
  has one color or colors no filament can be;
* :func:`note_colors` is what a mesh reader calls so that a door handed such
  a file for anything else says the colors were seen and how to print them
  (:mod:`kiln.reading_notes`), and :func:`colors_sentence` is that sentence.

What this reading does and does not take as a color:

* A material's one base color is a filament color.  Two materials of the
  same color print from the same filament and stay two named parts.
* A material colored by a picture wrapped on the surface (an image texture)
  is not one color.  Such a file is refused here, by name, and never printed
  from a guessed average.
* Colors stored per vertex are not read.  A glTF that carries them is
  refused rather than printed from its materials alone.

Colors are written the way a person reads them on a screen (``#RRGGBB``,
sRGB), whichever way the file stores them.

Size and frame come from the doors every other mesh read uses: a glTF through
:func:`kiln.mesh_frame.load_mesh` (meters by its format, +Y up), an OBJ
through the one units judgement
(:func:`kiln.generation.validation.unit_verdict`), since an OBJ names no unit
and no up axis.
"""

from __future__ import annotations

import math
import os
import tempfile
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from itertools import product
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln.quoted_text import fence

#: The reply key a door's note about a file's colors goes under.
REPLY_KEY = "file_colors"

#: The reply key the composer's own account goes under: which material of
#: the file prints from which filament (:meth:`SplitModel.to_dict`).
COMPOSED_KEY = "model_colors"

#: The tool that makes the color print file; named in the note.
_COMPOSE_TOOL = "compose_multicolor_3mf"

#: The tool for a picture-mapped model; named when a file is one.
_TEXTURE_TOOL = "auto_multicolor_from_texture"

#: The glTF file types: a slicer opens neither, so Kiln hands it the file
#: :func:`file_to_slice` makes of one.
GLTF_TYPES = frozenset({".glb", ".gltf"})
_OBJ_TYPES = frozenset({".obj"})

#: The file types whose materials this module reads.
COLORED_TYPES = GLTF_TYPES | _OBJ_TYPES

#: How many colors a note names before it counts the rest.
_NAMED_IN_NOTE = 8

#: What a person may answer the size question with, and what an OBJ's
#: numbers are then multiplied by to be millimeters.  Millimeters are
#: Kiln's own unit; the rest are read from the units judgement's table.
_MM_WORDS = frozenset({"mm", "millimeter", "millimeters", "millimetre", "millimetres"})  # spelling-ok: words a person may type
_UNIT_WORDS = {
    "m": "meters", "meter": "meters", "meters": "meters", "metre": "meters", "metres": "meters",  # spelling-ok: words a person may type
    "cm": "centimeters", "centimeter": "centimeters", "centimeters": "centimeters",
    "centimetre": "centimeters", "centimetres": "centimeters",  # spelling-ok: words a person may type
    "in": "inches", "inch": "inches", "inches": "inches",
}


#: The most different colors, and the most materials, one file is split into.
MAX_COLORS = 64
MAX_MATERIALS = 256

#: Two points closer than this many decimals of a millimeter are one point.
_SAME_POINT_DIGITS = 5

#: Past this many filaments the reply says that most printers feed fewer.
_MOST_PRINTERS_FEED = 4

#: A model smaller than this in every direction is refused: about the width
#: of one printed line.
_SMALLEST_PRINTED_MM = 0.4

#: How far outside 0 to 1 a color's red, green or blue may be and still be
#: read as the nearest color.
_COLOR_SLACK = 0.05


#: The most of a material's name that is kept: as a part's name in the print
#: file, and in anything said about it.
MAX_NAME_CHARS = 64


def shown_name(raw: Any) -> str:
    """A name a file gives (a material, the file itself) as Kiln keeps and
    shows it: one line, no control or invisible characters, at most
    :data:`MAX_NAME_CHARS`.  The file's author wrote it, so every sentence
    that carries it fences it (:func:`kiln.quoted_text.fence`)."""
    import unicodedata

    text = "".join(" " if ch.isspace() else ch for ch in str(raw or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    text = " ".join(text.split())
    return text[:MAX_NAME_CHARS].rstrip()


def _quoted(raw: Any, *, unnamed: str = "unnamed") -> str:
    """A file-given name as it enters one of Kiln's sentences: fenced, or
    Kiln's own word for a name the file left blank."""
    shown = shown_name(raw)
    return fence(shown) if shown else unnamed


class ColoredModelError(ValueError):
    """A colored model file this module will not turn into print colors.
    Its message is the sentence for the person: what the file is, and what
    to do instead.  *detail* is the technical text behind it, when a reader's
    own words were not for a person."""

    detail: str = ""


@dataclass(frozen=True)
class FileMaterial:
    """One material a file's surfaces use.

    ``color`` is ``#RRGGBB`` as displayed, or ``None`` when the file states
    no single color for it (*textured*, or an OBJ material no MTL defines)
    or what it states is not a color (*not_a_color*).  *nudged* is a color
    stated a little outside the range, read as the nearest one in it.
    """

    name: str
    color: str | None
    textured: bool = False
    not_a_color: bool = False
    nudged: bool = False

    @property
    def shown(self) -> str:
        """The name as Kiln keeps and shows it (:func:`shown_name`)."""
        return shown_name(self.name)

    def label(self) -> str:
        """The material in a sentence: its name fenced, then its color."""
        if not self.shown:
            return self.color or "unnamed"
        return f"{fence(self.shown)} {self.color}" if self.color else fence(self.shown)


@dataclass(frozen=True)
class FileColors:
    """The materials a file's surfaces use, in the file's own order."""

    materials: tuple[FileMaterial, ...]
    vertex_colored: bool = False
    #: The program that wrote the file, when the file names one.
    written_by: str = ""
    #: An OBJ names an MTL file that is not in its own folder.
    mtl_missing: bool = False

    @property
    def colors(self) -> list[str]:
        """The distinct stated colors, in material order."""
        return list(dict.fromkeys(m.color for m in self.materials if m.color))

    @property
    def textured(self) -> list[FileMaterial]:
        return [m for m in self.materials if m.textured]


@dataclass
class MaterialPart:
    """One material of a split file: its STL and the filament it prints from."""

    name: str
    color: str
    filament: int
    triangles: int
    stl_path: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "color": self.color, "filament": self.filament, "triangles": self.triangles}


@dataclass
class SplitModel:
    """A colored file split by material (:func:`split_by_material`)."""

    source: str
    parts: list[MaterialPart]
    #: What the file's numbers were multiplied by to be millimeters.
    scale: float = 1.0
    #: Sentences about how the file was read (its unit, its up axis).
    read_notes: list[str] = field(default_factory=list)
    #: True when the materials are faces of one surface: no color is a body
    #: of its own, so the colors are painted on one object.
    one_surface: bool = False

    @property
    def filaments(self) -> int:
        return len({p.filament for p in self.parts})

    def compose_parts(self, *, material: str | None = None) -> list[dict[str, Any]]:
        """The ``parts`` list the multicolor composer takes."""
        out: list[dict[str, Any]] = []
        for part in self.parts:
            entry: dict[str, Any] = {
                "stl_path": part.stl_path, "extruder": part.filament, "name": part.name, "color": part.color,
            }
            if material:
                entry["material"] = material
            out.append(entry)
        return out

    def compose(self, parts: list[Any], **where: Any) -> dict[str, Any]:
        """*parts* (this file's, as :class:`kiln.multicolor_3mf.ColorPart`) as
        one print file: a body per color, or one object painted in its colors
        when they are faces of one surface.  *where* is the composer's own
        (:func:`kiln.multicolor_3mf.compose_multicolor_3mf`)."""
        from kiln.multicolor_3mf import compose_multicolor_3mf, compose_one_surface_3mf

        make = compose_one_surface_3mf if self.one_surface else compose_multicolor_3mf
        return make(parts, design_name=Path(self.source).stem, **where)

    def say(self) -> str:
        """One sentence: which color prints from which filament."""
        name = _quoted(os.path.basename(self.source), unnamed="the file")
        listed = ", ".join(
            f"{_quoted(p.name)} {p.color} from filament {p.filament}" for p in self.parts
        )
        count = self.filaments
        return (
            f"Read {len(self.parts)} material{'s' if len(self.parts) != 1 else ''} from {name}: {listed}.  "
            f"It needs {count} filament{'s' if count != 1 else ''}."
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": shown_name(os.path.basename(self.source)),
            "materials": [p.to_dict() for p in self.parts],
            "filaments": self.filaments,
            "scale": self.scale,
            "read_notes": list(self.read_notes),
            "say": " ".join([self.say(), *self.read_notes]),
        }


# ---------------------------------------------------------------------------
# Colors
# ---------------------------------------------------------------------------


def _stated_color(name: str, values: Any, *, linear: bool) -> FileMaterial:
    """The material *name* in the color a file states for it as red, green
    and blue from 0 to 1, *linear* or as displayed.  Values that are no color
    give a material marked so, never a color made up for them."""
    from kiln.mesh_frame import linear_to_display

    wrong = FileMaterial(name, None, not_a_color=True)
    if not isinstance(values, list) or len(values) < 3:
        return wrong
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in values[:3]):
        return wrong
    if not all(-_COLOR_SLACK <= v <= 1 + _COLOR_SLACK for v in values[:3]):
        return wrong
    inside = [min(1.0, max(0.0, float(v))) for v in values[:3]]
    shown = linear_to_display(inside) if linear else [round(v * 255) for v in inside]
    return FileMaterial(name, "#" + "".join(f"{int(c):02X}" for c in shown), nudged=inside != values[:3])


# ---------------------------------------------------------------------------
# glTF: the materials its primitives use
# ---------------------------------------------------------------------------


def _gltf_material(entry: Any) -> FileMaterial:
    entry = entry if isinstance(entry, dict) else {}
    name = str(entry.get("name") or "")
    pbr = entry.get("pbrMetallicRoughness")
    pbr = pbr if isinstance(pbr, dict) else {}
    if isinstance(pbr.get("baseColorTexture"), dict):
        return FileMaterial(name, None, textured=True)
    # A material that states no color is white, the format's own default.
    return _stated_color(name, pbr.get("baseColorFactor", [1.0, 1.0, 1.0]), linear=True)


def _gltf_colors(path: Path) -> FileColors:
    """The colors a glTF states, from the description
    :func:`kiln.untrusted_gltf.read_document` hands back: the one reader of
    it, and the one that holds it to its limits."""
    from kiln.untrusted_gltf import part_materials, read_document

    document = read_document(path)
    worn = part_materials(document)
    worn_ids = {id(material) for material in worn if material is not None}
    materials = [_gltf_material(m) for m in document.get("materials") or [] if id(m) in worn_ids]
    if any(material is None for material in worn):
        materials.append(_gltf_material(None))
    vertex_colored = any(
        "COLOR_0" in (primitive.get("attributes") or {})
        for mesh in document.get("meshes") or []
        for primitive in mesh.get("primitives") or []
    )
    asset = document.get("asset")
    return FileColors(
        tuple(materials), vertex_colored,
        written_by=str(asset.get("generator") or "") if isinstance(asset, dict) else "",
    )


# ---------------------------------------------------------------------------
# OBJ: the materials its faces use, and the MTL beside it
# ---------------------------------------------------------------------------

#: How many leading comment lines are read for the program that wrote a file.
_HEADER_LINES = 8


def _written_by_blender(first_lines: list[str]) -> bool:
    return any(line.startswith("#") and "blender" in line.lower() for line in first_lines[:_HEADER_LINES])


def _obj_usage(path: Path) -> tuple[list[str], list[str], bool, list[str]]:
    """``(material names in first-use order, mtllib names, faces before any
    material, the file's first lines)``: read a line at a time, so the
    file is never held."""
    names: dict[str, None] = {}
    libraries: list[str] = []
    bare_faces = False
    current: str | None = None
    head: list[str] = []
    with open(path, "rb") as fh:
        for raw in fh:
            if len(head) < _HEADER_LINES:
                head.append(raw.decode("utf-8", "replace").strip())
            if raw.startswith(b"usemtl"):
                current = raw[6:].decode("utf-8", "replace").strip()
                continue
            if raw.startswith(b"f "):
                if current is None:
                    bare_faces = True
                elif current not in names:
                    names[current] = None
                continue
            if raw.startswith(b"mtllib"):
                libraries.append(raw[6:].decode("utf-8", "replace").strip())
    return list(names), libraries, bare_faces, head


def _mtl_materials(path: Path, libraries: list[str]) -> tuple[dict[str, FileMaterial], bool]:
    """Every material the OBJ's MTL files define, read from the OBJ's own
    folder and nowhere else, and whether one it names is not there."""
    from kiln.mesh_frame import BesideTheFileResolver

    resolver = BesideTheFileResolver(str(path))
    defined: dict[str, FileMaterial] = {}
    missing = False
    for library in libraries or [path.with_suffix(".mtl").name]:
        try:
            text = resolver.get(library).decode("utf-8", "replace")
        except OSError:
            missing = missing or bool(libraries)
            continue
        lines = [line.strip() for line in text.splitlines()]
        linear = _written_by_blender(lines)
        blocks: list[dict[str, Any]] = []
        for line in lines:
            if line.startswith("newmtl"):
                blocks.append({"name": line[6:].strip(), "kd": None, "textured": False})
            elif not blocks:
                continue
            elif line.startswith("Kd "):
                blocks[-1]["kd"] = [_number(v) for v in line.split()[1:4]]
            elif line.startswith("map_Kd"):
                blocks[-1]["textured"] = True
        for block in blocks:
            if block["name"] in defined:
                continue
            if block["textured"] or block["kd"] is None:
                defined[block["name"]] = FileMaterial(block["name"], None, block["textured"])
            else:
                defined[block["name"]] = _stated_color(block["name"], block["kd"], linear=linear)
    return defined, missing


def _number(word: str) -> float | None:
    try:
        return float(word)
    except ValueError:
        return None


def _obj_colors(path: Path) -> FileColors:
    used, libraries, bare_faces, head = _obj_usage(path)
    defined, missing = _mtl_materials(path, libraries) if used else ({}, False)
    # In the order the MTL lists them, as a glTF's materials are in its own
    # list's order; a material no MTL defines follows, in first-use order.
    listed = [name for name in defined if name in used]
    materials = [defined.get(name) or FileMaterial(name, None) for name in listed + [n for n in used if n not in defined]]
    if bare_faces and used:
        materials.append(FileMaterial("", None))
    return FileColors(tuple(materials), written_by="Blender" if _written_by_blender(head) else "",
                      mtl_missing=missing)


# ---------------------------------------------------------------------------
# The reading every door shares
# ---------------------------------------------------------------------------


def _read_colors(source: Path) -> FileColors | None:
    """The materials the file's surfaces use; ``None`` for a type that
    carries none this module reads.  Raises what its reader raises."""
    suffix = source.suffix.lower()
    if suffix in GLTF_TYPES:
        return _gltf_colors(source)
    if suffix in _OBJ_TYPES:
        return _obj_colors(source)
    return None


def file_colors(path: Any) -> FileColors | None:
    """The materials *path*'s surfaces use and the color of each.

    ``None`` for a file type that carries no material colors this module
    reads, and for a file that cannot be read (the mesh reader says why).
    """
    try:
        return _read_colors(Path(os.fspath(path)))
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None


def colors_sentence(path: Any) -> str:
    """What a door that reads *path* as one shape says about its colors, or
    ``""`` when the file has one color or none."""
    seen = file_colors(path)
    if seen is None:
        return ""
    name = _quoted(os.path.basename(str(path)), unnamed="This file")
    if seen.textured:
        return (
            f"{name} is colored by a picture wrapped on its surface, which a slice of the file "
            f"does not print: it prints in one color.  `{_TEXTURE_TOOL}` turns a picture-mapped "
            "OBJ into print colors."
        )
    colors = seen.colors
    if len(colors) < 2:
        return ""
    named = [m.label() for m in seen.materials if m.color][:_NAMED_IN_NOTE]
    more = len([m for m in seen.materials if m.color]) - len(named)
    listed = ", ".join(named) + (f" and {more} more" if more > 0 else "")
    if Path(os.fspath(path)).suffix.lower() in GLTF_TYPES:
        return (
            f"{name} has {len(colors)} material colors ({listed}).  Slice the file as it is: it prints in "
            "those colors, one filament for each, and the reply says so if it cannot."
        )
    return (
        f"{name} has {len(colors)} material colors ({listed}).  A slice of the file itself prints "
        f"in one color; to print it in those colors, make its print file with "
        f"`{_COMPOSE_TOOL}(model_path=...)` and slice that."
    )


def _said(seen: FileColors) -> tuple[Any, ...]:
    """The mark in a call's memo that these materials have been spoken of."""
    return (REPLY_KEY, "said", seen.materials)


def note_colors(path: Any) -> None:
    """Note, for the reply of the tool call that read *path*, the colors the
    file carries (:func:`colors_sentence`).  Free outside a tool call, and
    silent on the door that prints them."""
    try:
        from kiln.reading_notes import note_said
        from kiln.tool_context import call_memo, current_tool_name

        memo = call_memo()
        if memo is None or current_tool_name() == _COMPOSE_TOOL:
            return
        if os.path.splitext(str(path))[1].lower() not in COLORED_TYPES:
            return
        key = (REPLY_KEY, os.path.abspath(str(path)))
        if key in memo:
            return
        memo[key] = True
        # A door may read the person's file and then its own copy of it under
        # another name: the same materials are said once, for the first.
        seen = file_colors(path)
        if seen is None or _said(seen) in memo:
            return
        sentence = colors_sentence(path)
        if sentence:
            memo[_said(seen)] = True
            note_said(REPLY_KEY, sentence)
    except Exception:  # noqa: BLE001 -- a note is never why a read fails
        return


# ---------------------------------------------------------------------------
# Splitting a file into one body per material
# ---------------------------------------------------------------------------


def _refuse_unprintable_colors(name: str, seen: FileColors | None, suffix: str) -> FileColors:
    if seen is None or not seen.materials:
        beside = " and no MTL file beside it gives any" if suffix in _OBJ_TYPES else ""
        raise ColoredModelError(
            f"{name} names no material colors{beside}, so there is nothing to print in color from it.  "
            "Give each colored surface its own material in the modelling program and save it again"
            + (" with its MTL file next to it." if suffix in _OBJ_TYPES else ".")
        )
    if len(seen.colors) > MAX_COLORS:
        raise ColoredModelError(
            f"{name} has {len(seen.colors)} different colors, and one filament prints each.  Kiln splits a file "
            f"into at most {MAX_COLORS}.  Give surfaces that can print alike the same color and save it again."
        )
    if len(seen.materials) > MAX_MATERIALS:
        raise ColoredModelError(
            f"{name} has {len(seen.materials)} materials, and Kiln splits a file into at most {MAX_MATERIALS}.  "
            "Give surfaces of one color the same material and save it again."
        )
    wrong = [m for m in seen.materials if m.not_a_color]
    if wrong:
        which = ", ".join(_quoted(m.name) for m in wrong)
        raise ColoredModelError(
            f"What {name} gives as the color of {which} is not a color: red, green and blue each run from 0 to 1.  "
            "Pick a plain color for it in the modelling program and save the file again."
        )
    textured = seen.textured
    if textured:
        which = ", ".join(_quoted(m.name) for m in textured)
        raise ColoredModelError(
            f"{name} colors {len(textured)} of its materials ({which}) with a picture wrapped on the "
            "surface, not one color each.  This tool prints one filament per material color and does "
            f"not print a picture.  `{_TEXTURE_TOOL}` turns a picture-mapped OBJ into print colors; or "
            "give those surfaces plain colors and save the file again."
        )
    if seen.vertex_colored:
        raise ColoredModelError(
            f"{name} carries colors stored on its points (vertex colors), which this tool does not "
            "read: it prints one filament per material color.  Give each colored surface its own "
            "material and save the file again without vertex colors."
        )
    uncolored = [m for m in seen.materials if m.color is None]
    if uncolored:
        which = ", ".join(_quoted(m.name, unnamed="surfaces with no material") for m in uncolored)
        raise ColoredModelError(
            f"{name} does not say what color these are: {which}.  "
            + ("The MTL file it names was not found beside it.  " if seen.mtl_missing else "")
            + ("Put its MTL file next to it, with a color for each material." if suffix in _OBJ_TYPES
               else "Give every surface a material with a color and save it again.")
        )
    return seen


def _obj_scale(name: str, largest_as_written: float, units: str) -> tuple[float, str]:
    """What an OBJ's numbers are multiplied by to be millimeters, and the
    sentence that says so: the person's stated unit, else the one units
    judgement every door uses."""
    from kiln.generation.validation import _UNIT_CONVERSIONS, unit_verdict

    stated = units.strip().lower()
    if stated:
        if stated in _MM_WORDS:
            return 1.0, ""
        unit = _UNIT_WORDS.get(stated)
        factor = dict(_UNIT_CONVERSIONS).get(unit or "")
        if factor is None:
            raise ColoredModelError(
                f"'{units}' is not a unit Kiln reads an OBJ in.  Say millimeters, centimeters, meters or inches."
            )
        return factor, f"Read in {unit}, as you said: {largest_as_written * factor:g}mm at its largest."
    verdict = unit_verdict(largest_as_written)
    if verdict.status in ("plausible", "small"):
        return 1.0, verdict.describe() if verdict.status == "small" else ""
    if verdict.corrected:
        return verdict.factor, (
            f"Read in {verdict.unit} ({verdict.max_dim_mm:g} → {verdict.max_dim_mm * verdict.factor:g}mm): "
            "an OBJ names no unit, and that is the only one that makes it a printable size."
        )
    raise ColoredModelError(
        f"An OBJ names no unit.  {verdict.describe()}  Pass `units` "
        "(millimeters, centimeters, meters or inches) to say which it was saved in."
    )


def _gltf_size_note(largest_mm: float, scale: float) -> str:
    """How a glTF's size was read, and the size it came out."""
    if scale != 1.0:
        return f"Read in meters, the unit a glTF is saved in: {largest_mm:.4g}mm at its largest."
    return (
        f"Read as millimeters, {largest_mm:.4g}mm at its largest: in meters, the unit a glTF is saved in, it would be "
        f"{largest_mm * 1000:.6g}mm.  If {largest_mm:.4g}mm is wrong, set its real size in the modelling program and "
        "save it again."
    )


def _refuse_a_speck(name: str, largest_mm: float) -> None:
    """Refuse a model no printer could draw, whatever unit made it so."""
    if math.isfinite(largest_mm) and largest_mm >= _SMALLEST_PRINTED_MM:
        return
    size = f"{largest_mm:.3g}mm at its largest" if math.isfinite(largest_mm) else "no size Kiln can measure"
    raise ColoredModelError(
        f"{name} came out {size}, too small to print, so its units look wrong.  Set its real size in the "
        "modelling program and save it again."
    )


def _unreadable(name: str, exc: BaseException) -> ColoredModelError:
    """The refusal for a file its reader could not read: Kiln's own words
    for why, or what to do when the reader's are not for a person."""
    from kiln.mesh_errors import UnreadableMeshError

    if isinstance(exc, UnreadableMeshError):
        return ColoredModelError(_plain_words.one_full_stop(f"Kiln couldn't read {name}: {exc}."))
    refusal = ColoredModelError(
        f"Kiln couldn't read {name}: something in it is damaged or not what its file type allows.  "
        "Open it in the modelling program and save it again."
    )
    refusal.detail = _plain_words.detail_of(exc)
    return refusal


def _obj_frame(seen: FileColors, up_axis: str) -> tuple[bool, str]:
    """Whether an OBJ is turned from +Y up to Kiln's +Z up, and the sentence
    that says how it was read."""
    stated = up_axis.strip().lower()
    if stated not in ("", "y", "z"):
        raise ColoredModelError(f"'{up_axis}' is not an up axis.  Say y or z.")
    if stated:
        return stated == "y", ""
    if seen.written_by == "Blender":
        return True, (
            "Stood up from +Y, the up axis Blender writes an OBJ with unless told otherwise; "
            "pass up_axis='z' if it was saved Z-up."
        )
    return False, "Read as written, with +Z up: an OBJ names no up axis.  Pass up_axis='y' if it lies on its side."


def _placed_geometry(loaded: Any) -> list[tuple[Any, Any, Any]]:
    """``(material, vertices, faces)`` for every mesh a loaded file places,
    with each mesh where the file puts it."""
    import numpy as np
    import trimesh

    if isinstance(loaded, trimesh.Trimesh):
        return [(getattr(loaded.visual, "material", None), np.asarray(loaded.vertices), np.asarray(loaded.faces))]
    out: list[tuple[Any, Any, Any]] = []
    for node in loaded.graph.nodes_geometry:
        matrix, geometry_name = loaded.graph[node]
        mesh = loaded.geometry.get(geometry_name)
        if not isinstance(mesh, trimesh.Trimesh) or not len(mesh.faces):
            continue
        vertices = trimesh.transform_points(np.asarray(mesh.vertices, dtype=np.float64), matrix)
        faces = np.asarray(mesh.faces)
        if np.linalg.det(np.asarray(matrix)[:3, :3]) < 0:
            faces = faces[:, ::-1]  # a mirrored placement keeps its outside out
        out.append((getattr(mesh.visual, "material", None), vertices, faces))
    return out


def _colors_or_refuse(source: Path, name: str) -> FileColors | None:
    """:func:`_read_colors`, with a file it cannot read refused in words."""
    from kiln.mesh_frame import refuse_an_oversized_mesh

    try:
        refuse_an_oversized_mesh(source)
        return _read_colors(source)
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        raise _unreadable(name, exc) from exc


def _geometry_or_refuse(source: Path, name: str) -> tuple[Any, list[tuple[Any, Any, Any]]]:
    """The loaded file and every mesh it places (:func:`_placed_geometry`)."""
    from kiln.mesh_frame import load_mesh

    try:
        loaded = load_mesh(str(source), process=False)
    except Exception as exc:  # noqa: BLE001 -- an unreadable file is said, never raised raw
        raise _unreadable(name, exc) from exc
    placed = _placed_geometry(loaded)
    if not placed:
        raise ColoredModelError(f"{name} holds no surfaces to print.")
    return loaded, placed


def _linear_bytes(material: Any) -> tuple[int, int, int] | None:
    """A loaded glTF material's base color as the reader holds it."""
    factor = getattr(material, "baseColorFactor", None)
    if factor is None:
        return (255, 255, 255)
    try:
        return (int(factor[0]), int(factor[1]), int(factor[2]))
    except (TypeError, ValueError, IndexError):
        return None


def _hex_bytes_linear(color: str) -> tuple[int, int, int]:
    """A displayed ``#RRGGBB`` back as linear 0..255, for matching a loaded
    material to the file's own entry."""
    out = []
    for i in (1, 3, 5):
        c = int(color[i:i + 2], 16) / 255
        linear = c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
        out.append(int(round(linear * 255)))
    return (out[0], out[1], out[2])


class _Worn:
    """Which of the file's materials a loaded mesh wears: every material is
    looked at once, however many meshes are asked about."""

    def __init__(self, seen: FileColors, *, gltf: bool) -> None:
        self._gltf = gltf
        self._named: dict[str, list[int]] = {}
        self._colored: dict[tuple[int, ...], list[int]] = {}
        for i, material in enumerate(seen.materials):
            self._named.setdefault(material.name, []).append(i)
            if gltf and material.color:
                self._colored.setdefault(_hex_bytes_linear(material.color), []).append(i)

    def _close_to(self, held: tuple[int, int, int] | None) -> list[int]:
        """The materials whose color is *held*, give or take a rounding."""
        if held is None:
            return []
        near = product(*((c - 1, c, c + 1) for c in held))
        return sorted(i for color in near for i in self._colored.get(color, ()))

    def index(self, material: Any) -> int:
        name = str(getattr(material, "name", None) or "")
        named = self._named.get(name, [])
        if not self._gltf:
            found = named or self._named.get("", [])
            if found:
                return found[0]
            raise ColoredModelError(f"A surface wears a material ({_quoted(name)}) the file does not list.")
        close = self._close_to(_linear_bytes(material))
        both = [i for i in named if i in close]
        if both or close:
            return (both or close)[0]
        if len(named) == 1:
            return named[0]
        raise ColoredModelError(
            f"A surface wears a material ({_quoted(name)}) that does not match any the file lists, "
            "so its color is not known."
        )


def _filaments(
    name: str,
    seen: FileColors,
    *,
    max_filaments: int | None,
    material_filaments: dict[str, int] | None,
) -> list[int]:
    """The filament each of the file's materials prints from: the person's
    own assignment, else one per distinct color in the file's order."""
    materials = seen.materials
    if material_filaments:
        # A key names a material as the file writes it, or as Kiln showed it.
        asked = {str(k): v for k, v in material_filaments.items()}
        keys = [m.name if m.name in asked else m.shown for m in materials]
        missing = [_quoted(m.name) for m, key in zip(materials, keys, strict=True) if key not in asked]
        unknown = [k for k in asked if k not in keys]
        if missing or unknown:
            raise ColoredModelError(
                f"`material_filaments` must name every material in {name} and no other"
                + (f"; missing: {', '.join(missing)}" if missing else "")
                + (f"; not in the file: {', '.join(_quoted(k) for k in unknown)}" if unknown else "")
                + f".  The file's materials: {', '.join(_quoted(m.name) for m in materials)}."
            )
        try:
            chosen = [int(asked[key]) for key in keys]
        except (TypeError, ValueError):
            chosen = [0]
        if any(slot < 1 for slot in chosen):
            raise ColoredModelError("`material_filaments` gives each material a filament number, 1 or more.")
    else:
        order = seen.colors
        chosen = [order.index(m.color) + 1 for m in materials if m.color]
    needed = len(set(chosen))
    if max_filaments is not None and needed > max_filaments:
        listed = ", ".join(m.label() for m in materials)
        raise ColoredModelError(
            f"{name} needs {needed} filaments, one per color ({listed}), and {max_filaments} "
            f"{'is' if max_filaments == 1 else 'are'} available.  Nothing was merged.  Say which "
            "materials share a filament with `material_filaments` (material name to filament number), "
            "or recolor them in the file."
        )
    return chosen


def _not_a_colored_type(path: str, name: str, suffix: str) -> str:
    """The sentence for a file type whose materials this module does not
    read: what it is, and what does print it in color."""
    reads = "Pass a GLB, a glTF, or an OBJ with its MTL file beside it."
    if suffix == ".3mf":
        from kiln.multicolor_3mf import detect_3mf_multicolor

        try:
            colored = detect_3mf_multicolor(path) is not None
        except Exception:  # noqa: BLE001 -- an unreadable 3MF is simply not seen as colored
            colored = False
        if colored:
            return (
                f"{name} is already a 3MF that states its colors: slice it as it is with `slice_model`, "
                "which keeps them.  This tool makes that file from a model that is not one yet."
            )
        return f"{name} is a 3MF with no colors stated in it.  {reads}"
    from kiln.step_import import is_step_file

    if is_step_file(path):
        return (
            f"{name} is a CAD file, which carries no material colors this tool reads.  "
            "`import_step_file` turns it into a mesh, which `auto_color_by_region` or "
            f"`auto_color_by_height` can color; or save it from the modelling program as a GLB.  {reads}"
        )
    return f"{name} is not a colored model file this tool reads.  {reads}"


def split_by_material(
    path: str,
    out_dir: str,
    *,
    units: str = "",
    up_axis: str = "",
    max_filaments: int | None = None,
    material_filaments: dict[str, int] | None = None,
) -> SplitModel:
    """Write one STL per material of the colored file at *path* into
    *out_dir*, in millimeters and standing Z-up, each where the file places
    it, and say which filament each prints from.

    *units* and *up_axis* answer what an OBJ cannot say about itself; a glTF
    states both and takes neither.  *max_filaments* is how many filaments
    the print may use, when the caller knows; *material_filaments* is the
    person's own assignment of materials to filaments.

    :raises ColoredModelError: the file's colors are not ones this reading
        prints (a picture, vertex colors, none at all), it needs more
        filaments than allowed, or its size or frame needs an answer.
    """
    import numpy as np
    import trimesh

    from kiln.mesh_frame import GLTF_SCALE_KEY, GLTF_TO_KILN

    source = Path(path)
    name = _quoted(source.name, unnamed="This file")
    suffix = source.suffix.lower()
    if suffix not in COLORED_TYPES:
        raise ColoredModelError(_not_a_colored_type(str(source), name, suffix))
    if not source.is_file():
        raise ColoredModelError(f"No file at {_quoted(path)}.")
    gltf = suffix in GLTF_TYPES
    seen = _refuse_unprintable_colors(name, _colors_or_refuse(source, name), suffix)
    if gltf and (units.strip() or up_axis.strip()):
        raise ColoredModelError(
            f"{name} is a glTF file, which states its own unit (meters) and up axis (+Y); "
            "`units` and `up_axis` are for an OBJ.  Leave them out."
        )
    filaments = _filaments(name, seen, max_filaments=max_filaments, material_filaments=material_filaments)

    loaded, placed = _geometry_or_refuse(source, name)
    every = np.vstack([vertices for _m, vertices, _f in placed])
    largest = float((every.max(axis=0) - every.min(axis=0)).max())
    notes = [
        f"{_quoted(m.name)} is a little outside the colors a screen shows and was read as {m.color}."
        for m in seen.materials if m.nudged
    ]
    turn = None
    if gltf:
        scale = float(loaded.metadata.get(GLTF_SCALE_KEY, 1.0))
        _refuse_a_speck(name, largest)
        notes.append(_gltf_size_note(largest, scale))
    else:
        scale, unit_note = _obj_scale(name, largest, units)
        _refuse_a_speck(name, largest * scale)
        stand, frame_note = _obj_frame(seen, up_axis)
        notes += [n for n in (unit_note, frame_note) if n]
        if stand:
            turn = np.asarray(GLTF_TO_KILN, dtype=np.float64)[:3, :3]
    needed = len(set(filaments))
    if max_filaments is None and needed > _MOST_PRINTERS_FEED:
        notes.append(
            f"Most printers feed fewer than {needed}: pass `max_filaments` with how many yours feeds, and "
            "`material_filaments` to say which materials share one."
        )

    worn = _Worn(seen, gltf=gltf)
    bodies: dict[int, list[tuple[Any, Any]]] = {}
    for material, vertices, faces in placed:
        index = worn.index(material)
        if not gltf:
            vertices = (vertices @ turn.T if turn is not None else vertices) * scale
        bodies.setdefault(index, []).append((vertices, faces))

    os.makedirs(out_dir, exist_ok=True)
    parts: list[MaterialPart] = []
    surfaces: list[tuple[Any, Any]] = []
    for index, material in enumerate(seen.materials):
        pieces = bodies.get(index)
        if not pieces:
            continue
        surfaces.append(_joined(pieces))
        body = trimesh.Trimesh(*surfaces[-1], process=False)
        stl_path = os.path.join(out_dir, f"material_{index + 1}.stl")
        body.export(stl_path, file_type="stl")
        parts.append(MaterialPart(
            name=material.shown, color=str(material.color), filament=filaments[index],
            triangles=int(len(body.faces)), stl_path=stl_path,
        ))
    return SplitModel(
        source=str(source), parts=parts, scale=scale, read_notes=notes, one_surface=_faces_of_one_surface(surfaces),
    )


def _why_one_color(name: str, seen: FileColors) -> str:
    """Why the colors *seen* in a file are not ones filaments print, or
    ``""`` when they are, or when there is only one."""
    if seen.textured:
        some = "Some of " if len(seen.textured) < len(seen.materials) else ""
        return (
            f"{some}{name} is colored by a picture wrapped on its surface, and a filament prints one plain color.  "
            f"`{_TEXTURE_TOOL}` turns a picture-mapped OBJ into print colors; or give each part a plain color in "
            "the modelling program and save it again."
        )
    if seen.vertex_colored:
        return (
            f"{name} carries colors stored on its points, which Kiln does not print.  Give each colored part its "
            "own material in the modelling program and save it again."
        )
    if len(seen.colors) < 2:
        return ""
    try:
        _refuse_unprintable_colors(name, seen, ".glb")
    except ColoredModelError as exc:
        return str(exc)
    return ""


def _color_print_file(
    split: SplitModel, folder: str, *, printer_id: str | None, bed: tuple[float, float] | None,
) -> str:
    """The color print file of *split* in *folder*, in the middle of the bed,
    where a slicer puts a model that came with no plate of its own.

    :raises ColoredModelError: its colors are not ones one print file holds.
    """
    from kiln.multicolor_3mf import ColorPart, placed_bbox, plate_bed

    parts = [
        ColorPart(stl_path=p.stl_path, extruder=p.filament, name=p.name, color=p.color, placed=False, name_from_file=True)
        for p in split.parts
    ]
    width, depth, _height, _words = plate_bed(*(bed or (256.0, 256.0)), printer_id, several_filaments=True)
    box = placed_bbox(parts)
    if box is not None and not split.one_surface:
        x, y = (width - box["x_min"] - box["x_max"]) / 2, (depth - box["y_min"] - box["y_max"]) / 2
        parts = [replace(part, x=x, y=y, z=-box["z_min"], placed=True) for part in parts]
    composed = split.compose(
        parts, output_path=os.path.join(folder, "in_color.3mf"),
        plate_width=width, plate_depth=depth, printer_id=printer_id,
    )
    if not composed.get("success"):
        raise ColoredModelError(str(composed.get("error") or "Kiln couldn't write its color print file."))
    return str(composed["output_path"])


def _one_shape(source: str, name: str, folder: str) -> tuple[str, str]:
    """The glTF at *source* as one STL in *folder*, and how its size was read."""
    import trimesh

    from kiln.mesh_frame import GLTF_SCALE_KEY

    loaded, placed = _geometry_or_refuse(Path(source), name)
    vertices, faces = _joined([(points, triangles) for _material, points, triangles in placed])
    largest = float((vertices.max(axis=0) - vertices.min(axis=0)).max())
    _refuse_a_speck(name, largest)
    out = os.path.join(folder, "one_shape.stl")
    trimesh.Trimesh(vertices, faces, process=False).export(out, file_type="stl")
    return out, _gltf_size_note(largest, float(loaded.metadata.get(GLTF_SCALE_KEY, 1.0)))


def _joined(pieces: list[tuple[Any, Any]]) -> tuple[Any, Any]:
    """``(vertices, faces)`` of several meshes as one."""
    import numpy as np

    offset, vertices, faces = 0, [], []
    for points, triangles in pieces:
        vertices.append(points)
        faces.append(np.asarray(triangles) + offset)
        offset += len(points)
    return np.vstack(vertices), np.vstack(faces)


def _faces_of_one_surface(surfaces: list[tuple[Any, Any]]) -> bool:
    """Whether materials meet along an edge that neither closes on its own:
    they are then faces of one surface, not a body each.  Two closed bodies
    that touch, and a body with a hole in it that no other material fills,
    are not."""
    import numpy as np
    from trimesh.grouping import unique_rows

    if len(surfaces) < 2:
        return False
    _first, place = unique_rows(np.vstack([vertices for vertices, _faces in surfaces]), digits=_SAME_POINT_DIGITS)
    offset, open_edges = 0, []
    for vertices, faces in surfaces:
        corners = place[np.asarray(faces) + offset]
        offset += len(vertices)
        edges = np.sort(np.vstack([corners[:, [0, 1]], corners[:, [1, 2]], corners[:, [2, 0]]]), axis=1)
        edges = edges[edges[:, 0] != edges[:, 1]].astype(np.int64)
        found, times = np.unique(edges[:, 0] * (len(place) + 1) + edges[:, 1], return_counts=True)
        open_edges.append(found[times % 2 == 1])
    every = np.concatenate(open_edges)
    return len(np.unique(every)) < len(every)


# ---------------------------------------------------------------------------
# What a slicing door hands the slicer for a glTF
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FileToSlice:
    """The file a slicer is handed for a glTF (:func:`file_to_slice`)."""

    source: str
    #: A 3MF in the file's colors, or an STL of it as one shape.
    path: str
    #: The file split into its colors; ``None`` when it slices as one shape.
    split: SplitModel | None = None
    #: What a reply says about how the file was read: its size, and for a
    #: file whose colors no filament can be, that it prints in one color and
    #: why.
    note: str = ""
    #: How many plain colors the file has that this one shape does not carry.
    colors_lost: int = 0
    #: The bed it was laid out for, and the source's own size and time then.
    laid_out_for: Any = None
    source_was: tuple[int, int] = (0, 0)

    def say(self, *, in_color: bool = True) -> str:
        """The sentences a slice of it starts with; *in_color* false for a
        slice that folded its colors into fewer filaments, which says so
        itself."""
        return f"{self.split.say()}  {self.note}".strip() if self.split is not None and in_color else self.note


#: The glTF files the running call has made into files to slice, newest last.
#: A ContextVar, so it lives as long as the call and no call sees another's.
_made: ContextVar[tuple[FileToSlice, ...]] = ContextVar("kiln_files_to_slice", default=())


def file_to_slice(path: str, *, printer_id: str | None = None, bed: tuple[float, float] | None = None) -> FileToSlice | None:
    """What a slicing door does with the glTF at *path*: a file a slicer
    opens, named as *path* is, in millimeters and standing up.

    A file of two or more material colors becomes the color print file
    :meth:`SplitModel.compose` makes, laid out for *printer_id*'s bed (else a
    *bed* of that width and depth).  A file of one color, and one whose
    colors no filament can be (a picture wrapped on it, colors stored on its
    points, more colors than Kiln prints), becomes one shape, and ``note``
    says why it prints in one color.  The copy is recorded as the same part,
    so a yes for the file and its place in a design's history cover it.

    ``None`` for any other file.  A file this call has already made, and a
    copy of it only moved on the bed, is answered for by its own path, so a
    door that hands one on still says what it was read from.

    :raises ColoredModelError: the file cannot be read, holds nothing, or is
        too small to print.
    """
    source = os.path.abspath(path)
    gltf = Path(source).suffix.lower() in GLTF_TYPES and os.path.isfile(source)
    now = (os.stat(source).st_size, os.stat(source).st_mtime_ns) if gltf else (0, 0)
    laid_out_for = printer_id or bed
    from kiln.print_signoff import COPY_CONVERTED, approved_part, note_copy

    if not gltf:
        part = approved_part(source) if _made.get() else ""
        made = next((m for m in reversed(_made.get()) if part and os.path.realpath(m.source) == part), None)
        return replace(made, path=source) if made is not None else None
    for made in reversed(_made.get()):
        if (made.source, made.source_was, made.laid_out_for) == (source, now, laid_out_for) and os.path.isfile(made.path):
            return made
    from kiln.output_paths import kiln_output_dir
    from kiln.project_plates import _folder_of_its_own
    from kiln.tool_context import call_memo

    name = _quoted(os.path.basename(source), unnamed="This file")
    seen = _colors_or_refuse(Path(source), name) or FileColors(())
    memo = call_memo()
    if memo is not None:
        memo[_said(seen)] = True  # the slice's own message says how the file prints
    folder = _folder_of_its_own(source, f"to slice for {laid_out_for or 'any bed'}", kiln_output_dir("kiln_to_slice"))
    split, why = None, _why_one_color(name, seen)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".making_") as scratch:
        if not why and len(seen.colors) > 1:
            try:
                split = split_by_material(source, scratch)
                written = _color_print_file(split, scratch, printer_id=printer_id, bed=bed)
            except ColoredModelError as exc:
                split, why = None, str(exc)
        if split is not None:
            note = " ".join(split.read_notes)
        else:
            written, note = _one_shape(source, name, scratch)
            if why:
                note = f"{_plain_words.one_full_stop(why)}  As it is, it prints in one color.  {note}"
        path = os.path.join(folder, Path(source).stem + Path(written).suffix)
        os.replace(written, path)
    lost = len(seen.colors) if split is None and len(seen.colors) > 1 else 0
    made = FileToSlice(source, path, split, note, lost, laid_out_for, now)
    note_copy(source, made.path, how=COPY_CONVERTED)
    try:
        from kiln import arrival, declared_color

        declared_color.carry(source, made.path)
        arrival.carry(source, made.path)
    except Exception:  # noqa: BLE001 -- the file is sliced without its notes
        pass
    _made.set((*_made.get(), made)[-16:])
    return made
