"""What is known of a part goes with it into every file made from it.

Kiln keeps small notes beside a model: the color it was asked for
(:mod:`kiln.declared_color`), where it came from and the goal it was made for
(:mod:`kiln.arrival`), and the layer height a relief on it was designed in
(:mod:`kiln.slicer_layer`).  Each note names the bytes it describes, so a file
an edit has just written has none.

* :func:`begin` and :func:`finish` stand around every tool call
  (:func:`kiln.server._served_or_here`) and around a terminal edit
  (:func:`kiln.edit_lineage.around`): the file a tool answers with is given
  what was known of the part the tool was handed.
* :func:`copied` is a plain copy of a model, kept somewhere else.
* :func:`on_record` and :func:`from_record` are a saved version: its own record
  says what is known of it, and the model beside that record says it too.

What a file already says of itself is never replaced.  Which faces were
carved, which way a joint turns and every other note about the triangles
themselves stay with the file they describe.

Nothing here fails a call: a part is never lost for its notes.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from kiln import arrival, declared_color, slicer_layer

logger = logging.getLogger(__name__)

#: The files a note is laid beside.
_MODELS = (".stl", ".3mf", ".obj", ".ply", ".glb", ".step", ".stp")

#: Where a version's record says the color of the part, where the part came
#: from and who it is credited to.
COLOR_KEY, ARRIVAL_KEY, CREDIT_KEY = "part_color", "arrival", "source_attribution"

_HEX_RE = re.compile(r"#[0-9a-f]{6}")

#: What an arrival note says of the part (:mod:`kiln.arrival`): where it came
#: from, which way up it stands, and the goal it was made for.
_SAID = ("arrival", "pose", "goal")


def _color_kept_elsewhere() -> bool:
    """Whether kiln-pro is here, which hands a part's color on itself."""
    from kiln.edit_lineage import _kiln_pro_here

    return _kiln_pro_here()


def _came_from(noted: Any) -> dict[str, Any]:
    """The parts of an arrival note that are what they should be."""
    held = noted if isinstance(noted, dict) else {}
    return {name: dict(held[name]) for name in _SAID if isinstance(held.get(name), dict) and held[name]}


# ---------------------------------------------------------------------------
# What is known of one part
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Known:
    """What the notes beside a model say of the part in it."""

    color: declared_color.ShownColor | None = None
    #: A color for each filament, of a file that asks for several.
    filaments: tuple[str, ...] = ()
    #: The arrival note: where the part came from, its goal, how it stands.
    came_from: dict[str, Any] = field(default_factory=dict)
    layer: slicer_layer.DesignedLayer | None = None

    def __bool__(self) -> bool:
        return bool(self.color or self.filaments or self.came_from or self.layer)

    def to_dict(self) -> dict[str, Any]:
        return {
            "color": self.color.to_dict() if self.color else None,
            "filaments": list(self.filaments),
            "came_from": self.came_from,
            "layer": self.layer.to_dict() if self.layer else None,
        }


def of_dict(kept: Any) -> Known:
    """The :class:`Known` that :meth:`Known.to_dict` wrote; empty for anything else."""
    try:
        color, layer = kept.get("color"), kept.get("layer")
        return Known(
            color=declared_color.ShownColor(**color) if color else None,
            filaments=tuple(kept.get("filaments") or ()),
            came_from=_came_from(kept.get("came_from")),
            layer=slicer_layer.DesignedLayer(**layer) if layer else None,
        )
    except (AttributeError, TypeError, ValueError):
        return Known()


def of_file(path: str | None) -> Known:
    """What the notes beside the model at *path* say of it.  A note about
    other bytes than the file holds says nothing."""
    if not path or not os.path.isfile(path):
        return Known()
    try:
        return Known(
            color=declared_color.read(path),
            filaments=tuple(declared_color.read_several(path)),
            came_from=_came_from(arrival.hold(path).body),
            layer=slicer_layer.read(path),
        )
    except Exception:  # noqa: BLE001 -- a file that cannot be read says nothing
        logger.debug("notes beside %s not read", path, exc_info=True)
        return Known()


def lay(known: Known, path: str, *, first: bool = True) -> None:
    """Write beside the model at *path* what *known* says and the file does not.

    *first* is false for a file that already stood for an earlier make of the
    same shape: one file then stands for both, so it names a color only while
    every one of them was asked for that color.  Never raises.
    """
    try:
        if not known or not os.path.isfile(path):
            return
        _lay_color(known, path, first=first)
        said = arrival.hold(path).body or {}
        missing = {k: v for k, v in known.came_from.items() if k not in said}
        if missing:
            arrival.Held(missing).follow(path)
        if known.layer is not None and slicer_layer.read(path) is None:
            slicer_layer.record(path, known.layer)
    except Exception:  # noqa: BLE001 -- the file stands without its notes
        logger.debug("notes not laid beside %s", path, exc_info=True)


def _lay_color(known: Known, path: str, *, first: bool) -> None:
    if _color_kept_elsewhere():
        return
    here = declared_color.read(path)
    if not first:
        each = declared_color.read_several(path)
        other_color = known.color is not None and here is not None and here.hex6 != known.color.hex6
        # A color for each filament is one note too: two lists that differ are two colorings.
        other_list = bool(each) and bool(known.filaments) and list(each) != list(known.filaments)
        if other_color or other_list:
            declared_color.forget(path)
        return
    if here is not None or declared_color.read_several(path):
        return
    if path.lower().endswith(".3mf"):
        from kiln.multicolor_3mf import detect_3mf_multicolor, multicolor_filament_colors

        asks = detect_3mf_multicolor(path)
        if asks:
            # Several filaments: only a color for each of them fits, and the
            # file's own colors stand.
            slots = int(asks.get("filament_slots_needed") or 0)
            if len(known.filaments) == slots and not any(multicolor_filament_colors(asks, slots)):
                declared_color.record_several(path, list(known.filaments))
            return
    if known.color is not None:
        declared_color.record(path, known.color)


def copied(source: str, copy: str, *, first: bool = True) -> None:
    """*copy* holds the same bytes as the model at *source*, somewhere else.
    *first* as :func:`lay` reads it."""
    if os.path.abspath(source) != os.path.abspath(copy):
        lay(replace(of_file(source), layer=None), copy, first=first)


# ---------------------------------------------------------------------------
# A saved version
# ---------------------------------------------------------------------------


def on_record(
    provenance: dict[str, Any] | None, known: Known, *, record_first: bool = False
) -> dict[str, Any] | None:
    """*provenance* saying what is *known* of the part: its color, where it
    came from and who it is credited to.

    What the record already holds is the version's own, or the version's it
    was made from: it gives way to what the file says, except with
    *record_first* (the design's own copy of a model, which can stand for more
    than one version).  A credit somebody typed is never replaced.
    """
    out = dict(provenance or {})
    if known.color is not None and not (record_first and out.get(COLOR_KEY)) and not _color_kept_elsewhere():
        out[COLOR_KEY] = {
            "state": "named",
            "by": "code" if known.color.source == "scad" else "call",
            "colors": [{"hex": known.color.hex6, "word": known.color.shown}],
            "drawn": "whole",
        }
    source = _arrival(known.came_from.get("arrival"))
    if source is not None and not (record_first and out.get(ARRIVAL_KEY)):
        before = _arrival(out.get(ARRIVAL_KEY))
        if not out.get(CREDIT_KEY) or (before is not None and out[CREDIT_KEY] == before.line()):
            out[CREDIT_KEY] = source.line()
        if before is None or (before.kind, before.by) != (source.kind, source.by):
            out[ARRIVAL_KEY] = source.to_dict()
    return out if (out or provenance is not None) else None


def from_before(provenance: dict[str, Any] | None, before: Any) -> dict[str, Any] | None:
    """*provenance* with the color of the version it follows, *before*, and
    who that one is credited to, where it says neither itself."""
    held = before if isinstance(before, dict) else {}
    keys = (CREDIT_KEY,) if _color_kept_elsewhere() else (COLOR_KEY, CREDIT_KEY)
    missing = {key: held[key] for key in keys if held.get(key) and not (provenance or {}).get(key)}
    return {**(provenance or {}), **missing} if missing else provenance


def from_record(provenance: Any) -> Known:
    """What a version's record says of its part, for the model beside it."""
    held = provenance if isinstance(provenance, dict) else {}
    color = None
    said = held.get(COLOR_KEY)
    if isinstance(said, dict) and said.get("state") == "named" and said.get("drawn") == "whole":
        named = (said.get("colors") or [None])[0]
        code = str(named.get("hex") or "").strip().lower() if isinstance(named, dict) else ""
        if _HEX_RE.fullmatch(code):
            color = declared_color.ShownColor(
                shown=str(named.get("word") or code), hex6=code,
                source="scad" if said.get("by") == "code" else "caller",
            )
    source = _arrival(held.get(ARRIVAL_KEY))
    return Known(color=color, came_from={"arrival": source.to_dict()} if source else {})


def _arrival(said: Any) -> arrival.Arrival | None:
    """The arrival a note or a record holds, or ``None``."""
    if not isinstance(said, dict):
        return None
    known = arrival.Arrival.__dataclass_fields__
    try:
        source = arrival.Arrival(**{k: v for k, v in said.items() if k in known})
    except TypeError:
        return None
    return source if source.kind and source.by else None


# ---------------------------------------------------------------------------
# A tool that answers with the part it was handed
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Door:
    """A tool handed a part that answers with the same part in another file."""

    #: The arguments that name the part, and the answer's own names for the
    #: files beside the ones every edit uses (``a.b`` for one inside another).
    part: tuple[str, ...]
    files: tuple[str, ...] = ()
    #: The part may stand another way up.
    turns: bool = False
    #: Each file is one piece of the part.
    pieces: bool = False
    #: Every height on the part is as it was.
    heights: bool = False


#: The doors the bundled list of edits does not name.
_DOORS: dict[str, Door] = {
    "auto_orient_model": Door(("file_path",), ("oriented_file",), turns=True),
    "center_model_on_bed": Door(("file_path",), heights=True),
    "export_model_3mf": Door(("file_path",), heights=True),
    "extract_model_from_3mf": Door(("file_path",), heights=True),
    "import_step_file": Door(("file_path",), ("output_paths",)),
    "optimize_print_orientation": Door(("file_path",), turns=True),
    "split_mesh_by_component": Door(("file_path",), ("file_paths",), pieces=True, heights=True),
    "validate_and_prepare": Door(("input_path",), ("validated_path", "report.validated_path"), turns=True),
    "validate_and_prepare_mesh": Door(("file_path",), ("result.file_path", "result.output_path"), turns=True),
}
#: The edits that may stand the part another way up.
_TURN = frozenset({"make_printable", "prepare_ai_model_for_print", "rotate_model"})
#: The edits that leave every height on the part as it was.
_KEEP_HEIGHTS = frozenset({
    "auto_color_by_height", "auto_color_by_region", "hollow_mesh_model", "mirror_mesh_model",
    "paint_mesh_regions", "remove_mesh_floating_regions", "repair_mesh",
})


@functools.lru_cache(maxsize=1)
def _edits() -> dict[str, Any]:
    """The bundled list of tools that edit a part: what each is handed and
    answers with (the block :func:`kiln.edit_lineage.load` reads)."""
    from kiln.edit_lineage import SCHEMA_VERSION

    try:
        manifest = Path(__file__).with_name("pro_tool_manifest.json")
        block = json.loads(manifest.read_text(encoding="utf-8")).get("edit_lineage")
    except (OSError, ValueError, AttributeError):
        return {}
    return block if isinstance(block, dict) and block.get("schema_version") == SCHEMA_VERSION else {}


def door_of(tool: str, arguments: dict[str, Any] | None = None) -> Door | None:
    """The :class:`Door` *tool* is when it is called with *arguments*, or ``None``."""
    door = _DOORS.get(tool)
    if door is None:
        edit = (_edits().get("doors") or {}).get(tool)
        if not isinstance(edit, dict) or not edit.get("inputs"):
            return None
        # An edit made at the terminal is a repair, which leaves heights alone.
        at_terminal = tool in (_edits().get("people_doors") or ())
        door = Door(
            tuple(edit["inputs"]), tuple(edit.get("outputs") or ()),
            turns=tool in _TURN, heights=at_terminal or tool in _KEEP_HEIGHTS,
        )
    said = arguments or {}
    if tool == "import_step_file" and said.get("merge_bodies") is False and str(said.get("output_format")).lower() == "stl":
        # One STL for each part of the CAD file: each is a piece of it.
        return replace(door, pieces=True)
    if tool == "mirror_mesh_model" and str(said.get("axis") or "").strip().lower() == "z":
        return replace(door, turns=True, heights=False)
    if tool == "rotate_model" and not (said.get("rotation_x") or said.get("rotation_y")):
        return replace(door, turns=False, heights=True)
    return door


@dataclass(frozen=True)
class Call:
    """One call in progress: the door, and what was known of the part."""

    door: Door | None
    known: Known


def begin(tool: str, arguments: Any) -> Call | None:
    """What is known of the part *tool* is handed, read before the tool may
    write over it.  Never raises."""
    try:
        said = arguments if isinstance(arguments, dict) else {}
        door = door_of(tool, said)
        for name in door.part if door else ():
            value = said.get(name)
            if isinstance(value, str) and value.strip():
                return Call(door, _follows(_part(value.strip()), door))
        return Call(door, Known())
    except Exception:  # noqa: BLE001 -- the call runs whatever happens here
        logger.debug("notes of the part handed to %s not read", tool, exc_info=True)
        return None


def _part(named: str) -> Known:
    """What is known of the part an argument names: a file here, or a make
    still on Kiln's servers."""
    from kiln.print_lineage import _hosted
    from kiln.served_makes import part_noted

    hosted = _hosted()
    # On the shared server a home-folder path names the server's own home,
    # which is no caller's: the name is read as typed.
    path = named if hosted else os.path.expanduser(named)
    if os.path.isfile(path):
        return of_file(path)
    if hosted:
        return Known()

    return of_dict(part_noted(named))


def _follows(known: Known, door: Door) -> Known:
    """What of *known* still holds for the files *door* makes."""
    # A piece is not the whole part its goal is for.
    left = {name for name, gone in (("pose", door.turns), ("goal", door.pieces)) if gone}
    return replace(
        known,
        came_from={k: v for k, v in known.came_from.items() if k not in left},
        layer=known.layer if door.heights else None,
    )


def finish(call: Call | None, answer: Any) -> None:
    """Lay what is known of the part beside each file *answer* names.  A color
    the answer itself says it made the part in comes first.  Never raises."""
    if call is None:
        return
    try:
        from kiln.edit_lineage import _envelope_of, _succeeded

        envelope = _envelope_of(answer)
        if envelope is None or not _succeeded(envelope):
            return
        said = _color_said(envelope)
        known = replace(call.known, color=said, filaments=()) if said else call.known
        if not known:
            return
        for path in _files(call.door, envelope):
            lay(known, path)
        make = envelope.get("made_on_kiln_servers")
        token = make.get("artifact_token") if isinstance(make, dict) else None
        if isinstance(token, str) and token:
            from kiln.served_makes import note_part

            note_part(token, known.to_dict())
    except Exception:  # noqa: BLE001 -- the answer stands without the notes
        logger.debug("notes not laid beside what a call made", exc_info=True)


def _color_said(envelope: dict[str, Any]) -> declared_color.ShownColor | None:
    """The one color an answer says it made the part in
    (:func:`kiln.declared_color.attach_declared_color`'s block)."""
    said = envelope.get("color")
    if not isinstance(said, dict) or not said.get("source"):
        return None
    code = declared_color.hex_for(str(said.get("hex") or ""))
    if code is None:
        return None
    return declared_color.ShownColor(
        shown=str(said.get("shown") or code), hex6=code, source="scad" if said["source"] == "scad" else "caller",
    )


def _files(door: Door | None, envelope: dict[str, Any]) -> Iterator[str]:
    """The models on this computer an answer names as what it made."""
    seen: set[str] = set()
    for key in (*(door.files if door else ()), *(_edits().get("output_keys") or ())):
        value: Any = envelope
        for step in str(key).split("."):
            value = value.get(step) if isinstance(value, dict) else None
        for item in value if isinstance(value, list) else [value]:
            path = os.path.abspath(os.path.expanduser(item)) if isinstance(item, str) and item.strip() else ""
            if path and path not in seen and path.lower().endswith(_MODELS) and os.path.isfile(path):
                seen.add(path)
                yield path
