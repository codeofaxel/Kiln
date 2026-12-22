"""Supports a slice decides for itself, at the chokepoint every door shares.

Decided inside :func:`kiln.slicer.slice_file`, so every door gives the
same answer and the returned estimate is of the supported file.

* a profile Kiln did not write, or a ``support_material`` the caller
  stated, is the caller's and is never changed;
* a slicer project keeps the support settings it saved
  (:func:`kiln.project_plates.saved_supports`), and the answer says when
  the engine reads the part the other way;
* otherwise the printability verdict
  (:func:`kiln.printability.support_verdict`) decides, and the sliced file
  is read back so the answer says what the file really carries;
* a part the engine cannot read is sliced as it was, and the answer says
  the check was not made;
* parts that print in place apart get supports from the plate alone, and a
  sliced file read as carrying support between them is made again with none.

Every result carries the answer (:class:`SliceSupports`, on
``SliceResult.supports``) so a door's reply says whether supports are in
the file and in the estimate, and why.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import zipfile
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from kiln.gcode import feature_label
from kiln.plain_words import said

logger = logging.getLogger(__name__)

#: The PrusaSlicer key that turns supports on; :mod:`kiln.slicer_orca`
#: carries it, and the two :func:`support_settings` writes beside it, into
#: the Orca dialect.
SUPPORT_KEY = "support_material"

#: The key that keeps supports standing on the plate alone, never the model.
PLATE_ONLY_KEY = "support_material_buildplate_only"

#: The suffix a witnessed decision's reason carries when the file has none.
_PLACED_NONE = "; the slicer placed none"

#: The key that chooses how supports are built, and the value whose supports
#: stand off the model on their way down to the plate (PrusaSlicer's organic,
#: the Orca family's tree: :mod:`kiln.slicer_orca` carries it across).
STYLE_KEY = "support_material_style"
STAND_OFF_STYLE = "organic"

#: The key that sets the gap a slicer leaves between a support's top and
#: the face it holds; ``0`` joins the two.
CONTACT_KEY = "support_material_contact_distance"

#: The key that sets the gap a slicer leaves between a support's foot and a
#: face of the part under it (PrusaSlicer's; :mod:`kiln.slicer_orca` carries
#: it into the Orca dialect).
BOTTOM_CONTACT_KEY = "support_material_bottom_contact_distance"

#: How far a support asked for from the plate alone keeps clear of every
#: face of the part under it, in millimeters, written as the bottom gap.
#: The reach the sliced file is read with for a support standing on a part
#: (:data:`_ON_MM`) is the same value.
PLATE_ONLY_CLEARANCE_MM = 1.0

#: Who decided the answer.
DECIDED_STATED = "stated"        # the caller's own key, left alone
DECIDED_PROJECT = "project"      # the settings the project itself saved
DECIDED_ANALYSIS = "analysis"    # the printability engine read the part
DECIDED_NOT_CHECKED = "not_checked"  # the engine could not read it

@dataclass(frozen=True)
class SliceSupports:
    """What the slice did about supports, and why."""

    #: Whether the file the slicer makes carries supports.
    enabled: bool
    #: ``stated`` / ``project`` / ``analysis`` / ``not_checked``.
    decided_by: str
    #: The measurement or statement behind the answer, in a few words.
    reason: str
    #: The keys this layer wrote into the profile; empty when it wrote none.
    settings: dict[str, str] = field(default_factory=dict)
    #: The faces supports are kept off, by index into the triangles the
    #: verdict judged (:attr:`kiln.printability.SupportJudgement.support_kept_off_faces`).
    #: Bookkeeping for :func:`kept_off_input`; never served.
    kept_off: tuple[int, ...] = field(default=(), repr=False)
    #: How many faces of the file the slicer was handed carry a blocker.
    kept_off_painted: int = 0
    #: The faces supports are asked for under and nowhere else, by the same
    #: index (:attr:`kiln.printability.SupportJudgement.support_under_faces`):
    #: set when the one reason for supports is a piece that starts on
    #: nothing.  Bookkeeping for :func:`asked_under_input`; never served.
    under: tuple[int, ...] = field(default=(), repr=False)
    #: How many faces of the file the slicer was handed are painted to be
    #: supported; above zero, the slice supports nothing else.  Never served.
    under_painted: int = field(default=0, repr=False)
    #: Whether the support threshold was written from the plastic's own
    #: overhang figure.  The reply then states the decision and not the
    #: threshold, as the printability reply states its verdict and not the
    #: angle; the profile carries it.  Never served.
    own_angle: bool = field(default=False, repr=False)
    #: The kept-off faces where the slicer has them, as triangles in the
    #: bed's frame (:func:`placed_for_reading`).  Bookkeeping for
    #: :func:`witnessed`; never served.
    kept_clear: tuple = field(default=(), repr=False, compare=False)
    #: How much support the sliced file carries under the kept-off faces
    #: (:func:`_count_against`); ``None`` until a sliced file has been
    #: read.  Never served: the sentence says it.
    on_kept_off: int | None = field(default=None, repr=False)
    #: Whether the slice was made with no gap over its supports, because
    #: the piece they are for starts too low for one.  Never served: the
    #: sentence says it.
    joined: bool = field(default=False, repr=False)

    @property
    def placed_none(self) -> bool:
        """Whether the sliced file was read and carries no support that
        was asked for."""
        return self.reason.endswith(_PLACED_NONE)

    #: Whether the file's separate parts stand a clearance apart, printing
    #: in place together (:attr:`kiln.printability.SupportJudgement.parts_apart`).
    #: Never served: the sentence says it.
    parts_apart: bool = field(default=False, repr=False)
    #: The faces in the joints between parts that print in place apart, by
    #: the same index as :attr:`kept_off` (:func:`faces_in_joints`): kept
    #: clear of supports as those are.  Empty when the parts have none;
    #: ``None`` when the joints were not read.  Bookkeeping; never served.
    in_joints: tuple[int, ...] | None = field(default=None, repr=False)
    #: Those faces as triangles, in the frame :attr:`placed_box` is in
    #: (:func:`placed_for_reading`).  Bookkeeping for :func:`witnessed`.
    joints_clear: tuple = field(default=(), repr=False, compare=False)
    #: The part's box on the plate, ``(x0, y0, x1, y1)``, in the frame the
    #: faces read back are in; the sliced file's own footprint of the part
    #: says where the slicer put that frame.  ``None`` reads the faces where
    #: they were placed.  Bookkeeping for :func:`witnessed`.
    placed_box: tuple[float, float, float, float] | None = field(default=None, repr=False, compare=False)
    #: How much support the sliced file carries under the faces in the
    #: joints (:func:`_count_against`); ``None`` before a file is read or
    #: when it cannot be read for it.  Never served: the sentence says it.
    on_joints: int | None = field(default=None, repr=False)
    #: Whether a sliced file was read for support in the joints.
    joints_read: bool = field(default=False, repr=False)
    #: The part's faces that face up or down, as an array of triangles in
    #: the frame :attr:`placed_box` is in, with the part each belongs to
    #: (:func:`_parts_for_reading`): what the sliced file is read against
    #: for support standing on one part under another.  ``None`` when the
    #: parts were not placed.  Bookkeeping for :func:`witnessed`.
    parts_clear: Any = field(default=None, repr=False, compare=False)
    #: How much support the sliced file stands on one part under another,
    #: or on any part when the supports were asked for from the plate alone
    #: (:func:`_on_one_part_under_another`); ``None`` before a file is read
    #: or when it cannot be read for it.  Never served: the sentence says it.
    on_parts: int | None = field(default=None, repr=False)
    #: Whether a sliced file was read for support standing on one part
    #: under another: a slice of parts printed in place apart, placed.
    parts_read: bool = field(default=False, repr=False)
    #: For parts that print in place apart: whether supports from the plate
    #: alone serve everything that needs one
    #: (:attr:`kiln.printability.SupportJudgement.plate_reaches_supports`).
    #: Never served: the sentence says it.
    plate_reaches: bool = field(default=True, repr=False)
    #: Whether the slice was made again with no supports, because the first
    #: one carried some between parts that print in place apart.  Never
    #: served: the sentence says it.
    taken_out: bool = field(default=False, repr=False)
    #: How many support features the file made again with no supports
    #: still carries; ``None`` until that file has been read, or when it
    #: cannot be read.  Never served: the door refuses a file that has any.
    left_in: int | None = field(default=None, repr=False)

    @property
    def still_carries(self) -> bool:
        """Whether the file made again with no supports was read and is not
        shown to carry none: it still has support, or could not be read."""
        return self.taken_out and self.left_in != 0

    @property
    def said_first(self) -> str:
        """The sentence a reply opens with when what the slice did about
        supports changes what prints; ``""`` for every other slice."""
        if self.taken_out:
            asked = "the project has supports on" if self.decided_by == DECIDED_PROJECT else "the part needs supports"
            return (
                f"Kiln sliced this with no supports: {asked}, but the slicer put some between its parts, which "
                "print in place apart from each other, where they can join the parts. What they were for may "
                f"sag ({self.reason})."
            )
        if not self.parts_apart:
            return ""
        if self.decided_by == DECIDED_STATED:
            return (
                "You set supports on, and this file's parts print in place apart from each other: supports "
                "set this way can stand between the parts and join them. Kiln left your setting as it is."
            )
        if self.placed_none and self._plate_only:
            return (
                "This prints with no supports: its parts print in place apart from each other, so supports "
                "were asked for from the plate only, and the slicer placed none. What the plate cannot reach "
                "may sag."
            )
        if self.enabled and self._plate_only and not self.plate_reaches:
            return (
                "Supports come from the plate only, as this file's parts print in place apart from each "
                "other: what the plate cannot reach gets none and may sag."
            )
        return ""

    @property
    def between_parts(self) -> bool:
        """Whether the sliced file was read and carries support between
        parts that print in place apart: inside a joint, or on a part."""
        return self.enabled and self.parts_apart and bool(self.on_joints or self.on_parts)

    @property
    def _plate_only(self) -> bool:
        return self.settings.get(PLATE_ONLY_KEY) == "1"

    @property
    def _parts_clause(self) -> str:
        """What the answer adds for parts that print in place apart: that
        the supports were asked for from the plate alone, or what to do
        about one that stands between two parts, and what the sliced file
        shows in the joints between them."""
        if not self.parts_apart:
            return ""
        if self._plate_only:
            unheld = "" if self.plate_reaches else "; what the plate cannot reach gets none and may sag"
            return (
                "; asked for from the plate only, as its parts print in place apart from each other"
                f"{unheld}{self._joints_clause}"
            )
        return (
            "; its parts print in place apart from each other, so break out any support that stands on one "
            f"part to hold up another{self._joints_clause}"
        )

    @property
    def _joints_clause(self) -> str:
        """What the sliced file shows between the parts: inside the joints,
        and standing on one part under another.  Nothing is claimed before a
        file is read, and none is said only when the file was read for both
        and shows none."""
        if self.in_joints is None:
            return (
                "; where its parts meet was not checked for supports, so look at the joints in the slicer "
                "before printing"
            )
        if not self.joints_read:
            return ""
        if self.on_joints:
            return (
                "; the slicer still put some inside the joints between them, where it can join the parts, "
                "so look at the joints in the slicer and clear them before printing"
            )
        if self.on_parts and self._plate_only:
            return (
                "; the slicer still put some on the parts themselves instead of the plate, where one can join "
                "two of them, so look between the parts in the slicer and clear them before printing"
            )
        if self.on_parts:
            return (
                "; the slicer still put some standing on one part under another, where it joins the two, "
                "so look between the parts in the slicer and clear them before printing"
            )
        if (self.in_joints and self.on_joints is None) or (self.parts_read and self.on_parts is None):
            return (
                "; whether any stands inside the joints between them could not be read from the sliced file, "
                "so look at the joints in the slicer before printing"
            )
        if self.in_joints:
            return ", and none stands inside the joints between them"
        return ""

    @property
    def _kept_clear_clause(self) -> str:
        """What the answer says of the faces kept clear: only what the
        sliced file shows."""
        if self.on_kept_off is None:
            return "the slicer was asked to keep them off the parts that print on their own"
        if self.on_kept_off:
            return "the slicer still put some against parts that print on their own"
        return "none on the parts that print on their own"

    @property
    def note(self) -> str:
        """One sentence for a reply or a terminal."""
        placed_none = self.reason.endswith(_PLACED_NONE)
        asked_for = self.reason[: -len(_PLACED_NONE)] if placed_none else self.reason
        if self.decided_by == DECIDED_STATED:
            if placed_none:
                return f"supports asked for, but the slicer placed none ({asked_for})"
            state = "on" if self.enabled else "off"
            between = (
                "; its parts print in place apart from each other, and supports set this way can stand "
                "between them and join them"
            ) if self.enabled and self.parts_apart else ""
            return f"supports {state}, as stated ({self.reason}){between}"
        if self.taken_out:
            asked = "the project has supports on, but" if self.decided_by == DECIDED_PROJECT else "the part needs supports, but"
            return (
                f"no supports: {asked} the slicer put some between its parts, which print in place apart "
                "from each other, where they can join the parts, so this was sliced again with none; "
                f"what they were for may sag ({self.reason})"
            )
        if self.decided_by == DECIDED_PROJECT:
            if placed_none and self.kept_off_painted:
                return ("no supports placed: the project has them on, and Kiln kept them off the faces it "
                        "measured as printing on their own")
            if placed_none:
                return f"supports asked for, {asked_for}, but the slicer placed none"
            unheld = (
                "; what the plate cannot reach gets none and may sag"
                if self.enabled and self.parts_apart and not self.plate_reaches else ""
            )
            if self.enabled and self.kept_off_painted:
                return f"supports on, {self.reason}{unheld}; {self._kept_clear_clause}"
            return f"{'supports on' if self.enabled else 'no supports'}, {self.reason}{unheld}"
        if self.decided_by == DECIDED_NOT_CHECKED:
            return f"no supports; whether the part needs them was {self.reason}"
        if placed_none and self._plate_only and self.parts_apart:
            return (
                "no supports: its parts print in place apart from each other, so supports were asked for from "
                f"the plate only, and the slicer placed none; what the plate cannot reach may sag ({asked_for})"
            )
        if placed_none and self._plate_only:
            return f"the part needs supports but the slicer placed none: {asked_for}"
        if placed_none:
            # Supports were on everywhere and the slicer found nothing it
            # needed to hold up: its own read of each layer stands.
            sag = ", though a bridge that long may sag a little" if "bridges=" in asked_for else ""
            return f"supports were on and the slicer placed none: it prints these on its own{sag} ({asked_for})"
        if self.enabled and self.joined:
            return (f"supports on: {self.reason}; that is too close to the plate for a gap, "
                    f"so the support under it is joined to it{self._parts_clause}")
        if self.enabled and self.kept_off_painted and self.kept_off:
            return f"supports on: {self.reason}; {self._kept_clear_clause}{self._parts_clause}"
        # Asked for under one piece alone, the answer says what was asked:
        # the support under that piece stands against the faces beside it.
        if self.enabled and self.under_painted and self.kept_off:
            return f"supports on: {self.reason}; asked for only under what starts in mid-air"
        if self.enabled:
            return f"supports on: {self.reason}{self._parts_clause}"
        return f"no supports: {self.reason}"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for bookkeeping in (
            "kept_off", "under", "under_painted", "own_angle", "kept_clear", "on_kept_off", "joined", "parts_apart",
            "in_joints", "joints_clear", "placed_box", "on_joints", "joints_read", "parts_clear", "on_parts",
            "parts_read", "plate_reaches", "taken_out", "left_in",
        ):
            d.pop(bookkeeping)
        if self.said_first:
            d["said_first"] = self.said_first
        if self.own_angle:
            d["settings"] = {k: v for k, v in d["settings"].items() if k != "support_material_threshold"}
        d["note"] = self.note
        return d


def support_settings(overhang_threshold_deg: float, *, build_plate_only: bool = False) -> dict[str, str]:
    """The slicer keys that support every face Kiln counts as an overhang.

    *overhang_threshold_deg* is Kiln's angle from vertical
    (:func:`kiln.printability.overhang_threshold_deg`), written as its
    complement because both slicers measure from horizontal.  The file is
    read back after the slice (:func:`witnessed`), so a face left
    unsupported is said rather than reported as supported.

    *build_plate_only* is the caller's explicit choice (``kiln slice
    --support-mode minimal``) or the engine's (:func:`_decide_supports`);
    supports from the plate alone also keep :data:`PLATE_ONLY_CLEARANCE_MM`
    clear of the part under them (:data:`BOTTOM_CONTACT_KEY`).
    """
    slope = max(1.0, min(89.0, 90.0 - float(overhang_threshold_deg)))
    settings = {
        SUPPORT_KEY: "1",
        PLATE_ONLY_KEY: "1" if build_plate_only else "0",
        "support_material_threshold": f"{slope:g}",
        "dont_support_bridges": "0",
    }
    if build_plate_only:
        settings[BOTTOM_CONTACT_KEY] = f"{PLATE_ONLY_CLEARANCE_MM:g}"
    return settings


#: A support feature as each slicer Kiln drives labels it: ``Support
#: material`` (PrusaSlicer), ``Support`` (OrcaSlicer, Bambu Studio), and the
#: interface and transition labels each adds after the word.  A label that
#: only starts with the letters ("Supported ...") is not one.
_SUPPORT_LABEL = re.compile(r"support\b", re.IGNORECASE)


def gcode_support_lines(gcode_path: str) -> int:
    """Support features the file carries, in every driven slicer's spelling.

    The support body, its interface and its transition all count: a support
    a few layers tall is written as interface alone.
    """
    try:
        with open(gcode_path, encoding="utf-8", errors="replace") as fh:
            return sum(
                1 for line in fh
                if line.startswith(";") and _SUPPORT_LABEL.match(feature_label(line) or "")
            )
    except OSError:
        return 0


def _support_lines_read(gcode_path: str | None) -> int | None:
    """:func:`gcode_support_lines`, or ``None`` for a file that cannot be read."""
    if not gcode_path or not os.path.isfile(gcode_path):
        return None
    try:
        with open(gcode_path, "rb") as fh:
            fh.read(1)
    except OSError:
        return None
    return gcode_support_lines(gcode_path)


def opening_with(message: str, supports: SliceSupports | None) -> str:
    """*message* opening with what the slice did about supports
    (:attr:`SliceSupports.said_first`), said once; *message* as it is for a
    slice with nothing to say first."""
    first = supports.said_first if isinstance(supports, SliceSupports) else ""
    if not first or first in (message or ""):
        return message
    return f"{first} {message}".strip()


def witnessed(decision: SliceSupports, gcode_path: str | None) -> SliceSupports:
    """*decision* checked against the file the slicer wrote.

    A decision says what Kiln asked for; the file says what it got.  A
    slice that asked for supports and carries none is said -- a cap over
    its own base under plate-only supports, a bridge the slicer chose not
    to support -- rather than reported as supported because the key was
    set.  Without this check both shapes come back "supports on" with
    zero support lines.

    A slice with faces kept clear is read for support under those faces
    too, and so is one whose parts meet in joints, under the faces in the
    joints; one whose parts print in place apart is also read for support
    standing on one part under another (:attr:`SliceSupports.parts_clear`).
    The counts go on the answer, and the sentence says they carry none only
    when the file shows none.  Faces placed in a frame with a box
    (:attr:`SliceSupports.placed_box`) are read where the file's own
    footprint of the part puts them; a file whose footprint is not that
    box's size is not read for them.

    A slice made again with no supports is read for any support feature
    (:attr:`SliceSupports.left_in`).
    """
    if decision.taken_out:
        return replace(decision, left_in=_support_lines_read(gcode_path))
    if not decision.enabled or not gcode_path:
        return decision
    if gcode_support_lines(gcode_path) == 0:
        return replace(decision, enabled=False, reason=decision.reason + _PLACED_NONE)
    joints = bool(decision.in_joints)
    parts = decision.parts_apart and decision.placed_box is not None
    if not (decision.kept_clear or joints or parts):
        return decision
    shift: tuple[float, float] | None = (0.0, 0.0)
    if decision.placed_box is not None:
        shift = _shift_to_file(gcode_path, decision.placed_box)
    sets = [decision.kept_clear, decision.joints_clear if joints else ()]
    placed_parts = decision.parts_clear if parts else None
    if shift is None:
        counts: list[int | None] = [None, None, None]
    else:
        counts = _count_against(
            gcode_path, [_moved(s, shift) for s in sets],
            parts=None if placed_parts is None else _moved_parts(placed_parts, shift),
            on_any=decision._plate_only,
        )
    seen = decision
    if decision.kept_clear:
        seen = replace(seen, on_kept_off=counts[0])
    if joints:
        seen = replace(seen, on_joints=counts[1] if decision.joints_clear else None, joints_read=True)
    if parts:
        seen = replace(
            seen, on_parts=counts[2] if placed_parts is not None else None, parts_read=True, joints_read=True,
        )
    return seen


#: How far the sliced file's footprint of the part may differ from the box
#: the part was placed in, on each side, and still be the same part where
#: it stands: half a line width of shrink is the toolpath's centerline, and
#: a slicer's own first-layer squeeze is smaller than this.
_FOOTPRINT_SLACK_MM = 1.5


def _shift_to_file(gcode_path: str, box: tuple[float, float, float, float]) -> tuple[float, float] | None:
    """The move from *box* (a part's footprint as Kiln placed it) to where
    the sliced file prints the part, read from the file's own model lines;
    ``None`` when the file names no part, or its footprint is not *box*'s
    size (the slicer turned or scaled it)."""
    try:
        from kiln.slicer_geometry import parse_slicer_features

        parsed = parse_slicer_features(gcode_path)
    except (OSError, ValueError):
        return None
    return shift_to_footprint(parsed, box)


def shift_to_footprint(parsed: Any, box: tuple[float, float, float, float]) -> tuple[float, float] | None:
    """:func:`_shift_to_file` for a file already read
    (:func:`kiln.slicer_geometry.parse_slicer_features`)."""
    if not parsed.labelled or parsed.model_footprint is None:
        return None
    fx0, fy0, fx1, fy1 = parsed.model_footprint
    bx0, by0, bx1, by1 = box
    if abs((fx1 - fx0) - (bx1 - bx0)) > _FOOTPRINT_SLACK_MM or abs((fy1 - fy0) - (by1 - by0)) > _FOOTPRINT_SLACK_MM:
        return None
    return (fx0 + fx1 - bx0 - bx1) / 2.0, (fy0 + fy1 - by0 - by1) / 2.0


def _moved(triangles: tuple, shift: tuple[float, float]) -> tuple:
    """*triangles* moved by *shift* in X and Y."""
    if not triangles or shift == (0.0, 0.0):
        return triangles
    dx, dy = shift
    return tuple(tuple((x + dx, y + dy, z) for x, y, z in tri) for tri in triangles)


#: How far under a kept-off face a support line counts as against it: the
#: gap a slicer leaves under a face it supports, and a layer or two of the
#: support's own top.
_AGAINST_MM = 1.0
#: The spacing a support line is sampled at, and the cell the faces are
#: indexed by, in millimeters.
_SAMPLE_MM = 0.25
_CELL_MM = 1.0

_MOVE = re.compile(r"G0*[0-3](?=[ \t])")
_WORD = re.compile(r"([XYZE])(-?\d*\.?\d+)")


def _faces_by_cell(triangles: tuple) -> dict[tuple[int, int], list[tuple[float, ...]]]:
    """*triangles* as plane equations over their footprints, by the bed
    cells each footprint touches.  A face standing on edge has no
    footprint to be under and is left out."""
    cells: dict[tuple[int, int], list[tuple[float, ...]]] = {}
    for (ax, ay, az), (bx, by, bz), (cx, cy, cz) in triangles:
        det = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(det) < 1e-9:
            continue
        face = (ax, ay, az, bx, by, bz, cx, cy, cz, det)
        for i in range(int(min(ax, bx, cx) // _CELL_MM), int(max(ax, bx, cx) // _CELL_MM) + 1):
            for j in range(int(min(ay, by, cy) // _CELL_MM), int(max(ay, by, cy) // _CELL_MM) + 1):
                cells.setdefault((i, j), []).append(face)
    return cells


def _under_a_face(faces: list[tuple[float, ...]], x: float, y: float, z: float) -> bool:
    """Whether the point sits under one of *faces*, within reach of it."""
    for ax, ay, az, bx, by, bz, cx, cy, cz, det in faces:
        u = ((by - cy) * (x - cx) + (cx - bx) * (y - cy)) / det
        v = ((cy - ay) * (x - cx) + (ax - cx) * (y - cy)) / det
        if u < 0.0 or v < 0.0 or u + v > 1.0:
            continue
        if -0.05 <= u * az + v * bz + (1.0 - u - v) * cz - z <= _AGAINST_MM:
            return True
    return False


def _count_against(
    gcode_path: str, sets: list[tuple], *, parts: Any = None, on_any: bool = False,
) -> list[int | None]:
    """How much support the sliced file lays under each of *sets* (faces in
    the bed's frame), in one pass over the file; every count ``None`` when
    the file cannot be read.  With *parts* (:attr:`SliceSupports.parts_clear`,
    in the bed's frame), one count more at the end: how much of it stands
    on one part under another, or on any part with *on_any*
    (:func:`_on_one_part_under_another`)."""
    all_cells = [_faces_by_cell(triangles) for triangles in sets]
    if not any(all_cells) and parts is None:
        return [0 for _ in sets]
    found: list[int | None] = [0 for _ in sets]
    points: list[tuple[float, float, float]] | None = [] if parts is not None else None
    x = y = z = last_e = 0.0
    relative = True
    support = False
    try:
        with open(gcode_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith(";"):
                    label = feature_label(line)
                    if label is not None:
                        support = bool(_SUPPORT_LABEL.match(label))
                    continue
                if line.startswith("M82"):
                    relative = False
                elif line.startswith("M83"):
                    relative = True
                elif line.startswith("G92"):
                    words = dict(_WORD.findall(line.split(";")[0]))
                    last_e = float(words.get("E", last_e))
                if not _MOVE.match(line):
                    continue
                words = dict(_WORD.findall(line.split(";")[0]))
                nx, ny, nz = float(words.get("X", x)), float(words.get("Y", y)), float(words.get("Z", z))
                pushed = 0.0
                if "E" in words:
                    pushed = float(words["E"]) if relative else float(words["E"]) - last_e
                    last_e = last_e if relative else float(words["E"])
                if support and pushed > 0.0 and (nx, ny) != (x, y):
                    steps = max(1, int(((nx - x) ** 2 + (ny - y) ** 2) ** 0.5 / _SAMPLE_MM))
                    for step in range(steps + 1):
                        px, py = x + (nx - x) * step / steps, y + (ny - y) * step / steps
                        key = (int(px // _CELL_MM), int(py // _CELL_MM))
                        for n, cells in enumerate(all_cells):
                            faces = cells.get(key)
                            if faces and _under_a_face(faces, px, py, nz):
                                found[n] += 1
                        if points is not None:
                            points.append((px, py, nz))
                x, y, z = nx, ny, nz
    except (OSError, ValueError):
        return [None for _ in sets] + ([] if parts is None else [None])
    if points is None:
        return found
    return [*found, _on_one_part_under_another(points, parts, on_any=on_any)]


#: How far above a part's top a support line counts as standing on it: the
#: gap a slicer leaves over a face a support stands on, and a layer or two of
#: the support's own foot, as :data:`_AGAINST_MM` reaches under a face.
_ON_MM = PLATE_ONLY_CLEARANCE_MM
#: The most (support point, face) pairs read at once for support standing on
#: one part under another.
_PARTS_PAIRS_PER_PASS = 400_000


def _parts_for_reading(triangles: Any, move: tuple[float, float, float]) -> tuple[Any, Any] | None:
    """The faces of *triangles* that face up or down, moved by *move*, and
    the part (solid) each belongs to: ``(faces, part)``, arrays of shape
    ``(F, 3, 3)`` and ``(F,)``.  ``None`` when the pieces cannot be read or
    the file holds fewer than two parts."""
    import numpy as np

    from kiln.mesh_bodies import read_triangles

    try:
        tris = np.asarray(triangles, dtype=np.float64).reshape(-1, 3, 3)
        reading = read_triangles(tris)
    except (ValueError, MemoryError):
        logger.debug("parts not read for support between them", exc_info=True)
        return None
    piece = np.asarray(reading.face_piece, dtype=np.int64)
    solid_of = np.asarray(reading.solid_of or range(reading.piece_count), dtype=np.int64)
    if len(tris) == 0 or piece.shape[0] != len(tris) or solid_of.size == 0 or not np.isfinite(tris).all():
        return None
    solid = np.where(piece >= 0, solid_of[np.clip(piece, 0, None)], -1)
    if np.unique(solid[solid >= 0]).size < 2:
        return None
    up = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])[:, 2]
    keep = (up != 0.0) & (solid >= 0)
    return tris[keep] + np.asarray(move, dtype=np.float64), solid[keep]


def _moved_parts(parts: tuple[Any, Any], shift: tuple[float, float]) -> tuple[Any, Any]:
    """*parts* (:func:`_parts_for_reading`) moved by *shift* in X and Y."""
    if shift == (0.0, 0.0):
        return parts
    import numpy as np

    faces, part = parts
    return faces + np.asarray((shift[0], shift[1], 0.0)), part


def _on_one_part_under_another(
    points: list[tuple[float, float, float]], parts: tuple[Any, Any], *, on_any: bool = False,
) -> int | None:
    """How many of *points* (support line samples, x, y and the line's top
    z, in the bed's frame) stand on one part under another: the nearest face
    straight below faces up, lies within :data:`_ON_MM`, and belongs to one
    part, and the nearest face straight above belongs to another.  A support
    standing so joins the two parts it is between.  *on_any* counts every
    point standing on a part, whatever is above it: for supports asked for
    from the plate alone, which stand on no part.  ``None`` when reading it
    would take more than this reads."""
    import numpy as np

    faces, part = parts
    if not points or len(faces) == 0:
        return 0
    pts = np.asarray(points, dtype=np.float64)
    a, b, c = faces[:, 0], faces[:, 1], faces[:, 2]
    up = np.cross(b - a, c - a)[:, 2] > 0.0
    det = (b[:, 1] - c[:, 1]) * (a[:, 0] - c[:, 0]) + (c[:, 0] - b[:, 0]) * (a[:, 1] - c[:, 1])
    flat = np.flatnonzero(np.abs(det) > 1e-12)
    if flat.size == 0:
        return 0
    # The faces laid out by the bed cells their footprints touch.
    lo = np.floor(faces[flat, :, :2].min(axis=1) / _CELL_MM).astype(np.int64)
    span = np.floor(faces[flat, :, :2].max(axis=1) / _CELL_MM).astype(np.int64) - lo + 1
    count = span.prod(axis=1)
    total = int(count.sum())
    if total > _JOINT_CELL_PAIRS_MAX:
        return None
    which = np.repeat(np.arange(flat.size), count)
    step = np.arange(total) - np.repeat(np.cumsum(count) - count, count)
    cell = lo[which] + np.stack([step // span[which, 1], step % span[which, 1]], axis=1)
    p_cell = np.floor(pts[:, :2] / _CELL_MM).astype(np.int64)
    origin = np.minimum(cell.min(axis=0), p_cell.min(axis=0))
    width = int(max(cell[:, 1].max(), p_cell[:, 1].max()) - origin[1] + 1)
    keys = (cell[:, 0] - origin[0]) * width + (cell[:, 1] - origin[1])
    p_keys = (p_cell[:, 0] - origin[0]) * width + (p_cell[:, 1] - origin[1])
    order = np.argsort(keys, kind="stable")
    keys, by_key = keys[order], flat[which[order]]
    # Only a point over the top of some part can stand on one.
    todo = np.flatnonzero(np.isin(p_keys, keys[up[by_key]]))
    if todo.size == 0:
        return 0
    first = np.searchsorted(keys, p_keys[todo], side="left")
    many = np.searchsorted(keys, p_keys[todo], side="right") - first
    below = (np.full(todo.size, -np.inf), np.full(todo.size, -1, dtype=np.int64))
    above = (np.full(todo.size, np.inf), np.full(todo.size, -1, dtype=np.int64))
    at = 0
    while at < todo.size:
        stop = at + 1
        budget = int(many[at])
        while stop < todo.size and budget + int(many[stop]) <= _PARTS_PAIRS_PER_PASS:
            budget += int(many[stop])
            stop += 1
        chunk = np.arange(at, stop)
        at = stop
        local = np.repeat(chunk, many[chunk])
        offset = np.arange(local.size) - np.repeat(np.cumsum(many[chunk]) - many[chunk], many[chunk])
        face = by_key[first[local] + offset]
        p = pts[todo[local]]
        dx, dy = p[:, 0] - c[face, 0], p[:, 1] - c[face, 1]
        u = ((b[face, 1] - c[face, 1]) * dx + (c[face, 0] - b[face, 0]) * dy) / det[face]
        v = ((c[face, 1] - a[face, 1]) * dx + (a[face, 0] - c[face, 0]) * dy) / det[face]
        inside = (u >= 0.0) & (v >= 0.0) & (u + v <= 1.0)
        z_face = u * a[face, 2] + v * b[face, 2] + (1.0 - u - v) * c[face, 2]
        gap = p[:, 2] - z_face
        on = inside & up[face] & (gap >= -_LEVEL_MM) & (gap <= _ON_MM)
        over = inside & ~up[face] & (gap <= _LEVEL_MM)
        _keep_nearest(below, local[on], z_face[on], part[face[on]], highest=True)
        _keep_nearest(above, local[over], z_face[over], part[face[over]], highest=False)
    if on_any:
        return int((below[1] >= 0).sum())
    between = (below[1] >= 0) & (above[1] >= 0) & (below[1] != above[1])
    return int(between.sum())


#: How far a support line's top may sit below a face and still be level
#: with it, in millimeters: rounding in the file's numbers, not a gap.
_LEVEL_MM = 0.05


def _keep_nearest(best: tuple[Any, Any], at: Any, z: Any, owner: Any, *, highest: bool) -> None:
    """Keep in *best* (heights, parts by point) the face nearest each point
    among *at* / *z* / *owner*: the highest below it, or the lowest above."""
    import numpy as np

    if at.size == 0:
        return
    order = np.lexsort((z if highest else -z, at))
    at, z, owner = at[order], z[order], owner[order]
    last = np.r_[np.flatnonzero(np.diff(at)), at.size - 1]
    at, z, owner = at[last], z[last], owner[last]
    better = z > best[0][at] if highest else z < best[0][at]
    best[0][at[better]] = z[better]
    best[1][at[better]] = owner[better]


#: The inputs a slice can be handed with faces kept off supports: meshes
#: Kiln reads facet for facet, so a painted copy is the same part, and a
#: 3MF, which is handed over as its own file with the paint added.
_KEPT_OFF_INPUTS = (".stl", ".obj", ".3mf")

#: The paint state both slicer families read as "no supports here"
#: (EnforcerBlockerType::BLOCKER in PrusaSlicer and in the Bambu fork).
_BLOCKER_STATE = 2
#: The state both read as "supports here" (EnforcerBlockerType::ENFORCER).
_ENFORCER_STATE = 1

#: The slicer key that, off, leaves supports only where a face is painted to
#: be supported (:mod:`kiln.slicer_orca` carries it into the Orca dialect).
PAINTED_ONLY_KEY = "support_material_auto"


def _corners_key(tri: Any) -> tuple:
    """A triangle named by its corners, whatever order they are listed in."""
    return tuple(sorted(tuple(v) for v in tri))


def kept_off_input(
    input_path: str,
    decision: SliceSupports,
    out_dir: str,
    *,
    bed_center: tuple[float, float] | None,
) -> tuple[str, int] | None:
    """*input_path* as a 3MF with the faces *decision* keeps supports off
    painted as support blockers, ``(path, faces painted)``; ``None`` when
    nothing is kept off or the input is not one this paints.  A 3MF comes
    back as a copy of itself with the paint added (:func:`_kept_off_3mf`);
    the rest of this describes a mesh.

    Every facet of the file is written, in its order, so the slicer slices
    the caller's own part; a facet is painted when the verdict's mesh holds
    it among the kept-off faces.  The paint is written in both families'
    spellings, PrusaSlicer's ``slic3rpe:custom_supports`` and Bambu Studio's
    and OrcaSlicer's ``paint_supports``, as the color paint is
    (:func:`kiln.multicolor_3mf.painted_state_string`).

    A slicer arranges a loose mesh and takes a 3MF where it stands, so the
    part is placed where the mesh would have gone: centered on
    *bed_center*, or where the file has it when that is ``None`` (the
    caller asked the slicer not to arrange), and on the plate either way.

    The faces in the joints between parts that print in place apart
    (:attr:`SliceSupports.in_joints`) are painted with them.
    """
    faces = tuple(sorted(set(decision.kept_off) | set(decision.in_joints or ())))
    if not (decision.enabled and faces):
        return None
    return _painted_input(input_path, faces, _BLOCKER_STATE, out_dir, bed_center=bed_center, every=False)


def asked_under_input(
    input_path: str,
    decision: SliceSupports,
    out_dir: str,
    *,
    bed_center: tuple[float, float] | None,
) -> tuple[str, int] | None:
    """*input_path* as a 3MF with the faces *decision* asks for supports
    under painted to be supported, ``(path, faces painted)``, for a slice
    that supports only what is painted; ``None`` when it asks for none, the
    input is not one this paints, or any one of the faces could not be
    painted.  All or nothing: a slice that supports only painted faces and
    was handed a file with one missing would leave that piece on nothing,
    so the caller keeps supports on for the whole part instead.

    The file is written as :func:`kept_off_input` writes its own.
    """
    if not (decision.enabled and decision.under):
        return None
    return _painted_input(input_path, decision.under, _ENFORCER_STATE, out_dir, bed_center=bed_center, every=True)


def placed_for_reading(
    input_path: str, decision: SliceSupports, *, bed_center: tuple[float, float] | None,
) -> SliceSupports:
    """*decision* with the faces the sliced file is read against placed as
    :func:`kept_off_input` places the part, for a slicer handed the painted
    copy: the kept-off faces, the faces in the joints, the faces of parts
    that print in place apart with the part each belongs to
    (:attr:`SliceSupports.parts_clear`), and the part's box in the same
    frame (:attr:`SliceSupports.placed_box`), so a slicer that moved the
    part on the plate is still read where it printed it.
    *decision* as it was when nothing was painted, since a slicer handed the
    part loose may also turn it, or when the input is not one this reads.
    """
    suffix = Path(input_path).suffix.lower()
    if not (decision.kept_off_painted or decision.under_painted):
        return decision
    if suffix not in _KEPT_OFF_INPUTS:
        return decision
    from kiln.printability import _parse_mesh, _prepare_parsed

    try:
        facets, vertices = _parse_mesh(input_path)
        judged = _prepare_parsed(list(facets), vertices)[0]
    except (OSError, ValueError):
        return decision
    if not judged:
        return decision
    tx = ty = tz = 0.0
    if suffix != ".3mf":
        tx, ty, tz = _placement({tuple(v) for tri in facets for v in tri}, bed_center)

    def placed(faces: tuple[int, ...]) -> tuple:
        return tuple(
            tuple((x + tx, y + ty, z + tz) for x, y, z in judged[i]) for i in faces if 0 <= i < len(judged)
        )

    corners = [v for tri in judged for v in tri]
    xs = [x for x, _y, _z in corners]
    ys = [y for _x, y, _z in corners]
    return replace(
        decision,
        kept_clear=placed(decision.kept_off) if decision.kept_off_painted else decision.kept_clear,
        joints_clear=placed(decision.in_joints or ()),
        placed_box=(min(xs) + tx, min(ys) + ty, max(xs) + tx, max(ys) + ty),
        parts_clear=_parts_for_reading(judged, (tx, ty, tz)) if decision.parts_apart else None,
    )


def _placement(corners: Any, bed_center: tuple[float, float] | None) -> tuple[float, float, float]:
    """The move that stands a mesh with these *corners* on the plate,
    centered on *bed_center* (or where it is, with none)."""
    xs, ys, zs = zip(*corners, strict=True)
    tx = 0.0 if bed_center is None else bed_center[0] - (min(xs) + max(xs)) / 2.0
    ty = 0.0 if bed_center is None else bed_center[1] - (min(ys) + max(ys)) / 2.0
    return tx, ty, -min(zs)


def _painted_input(
    input_path: str,
    faces: tuple[int, ...],
    state: int,
    out_dir: str,
    *,
    bed_center: tuple[float, float] | None,
    every: bool,
) -> tuple[str, int] | None:
    """*input_path* as a 3MF with *faces* (indices into the triangles the
    verdict judged) painted with the support *state*; *every* asks for all
    of them or no file."""
    suffix = Path(input_path).suffix.lower()
    if suffix not in _KEPT_OFF_INPUTS:
        return None
    from kiln.multicolor_3mf import painted_state_string
    from kiln.printability import _parse_mesh, _prepare_parsed

    try:
        facets, vertices = _parse_mesh(input_path)
        judged = _prepare_parsed(list(facets), vertices)[0]
    except (OSError, ValueError):
        logger.debug("Kept-off faces not painted: %s could not be read", input_path, exc_info=True)
        return None
    if every and not all(0 <= i < len(judged) for i in faces):
        return None
    kept = {_corners_key(judged[i]) for i in faces if 0 <= i < len(judged)}
    paint = painted_state_string(state)
    if suffix == ".3mf":
        return _kept_off_3mf(input_path, kept, out_dir, paint, every=every)
    corner_ids: dict[tuple[float, ...], int] = {}
    rows: list[str] = []
    painted = 0
    found: set[tuple] = set()
    for tri in facets:
        a, b, c = (corner_ids.setdefault(tuple(v), len(corner_ids)) for v in tri)
        key = _corners_key(tri)
        if key in kept:
            painted += 1
            found.add(key)
            rows.append(
                f'<triangle v1="{a}" v2="{b}" v3="{c}" '
                f'slic3rpe:custom_supports="{paint}" paint_supports="{paint}"/>'
            )
        else:
            rows.append(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>')
    if not painted or (every and len(found) < len(kept)):
        return None
    tx, ty, tz = _placement(corner_ids, bed_center)
    model = "".join([
        '<?xml version="1.0" encoding="UTF-8"?>\n',
        '<model unit="millimeter" xml:lang="en-US" ',
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" ',
        'xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06">\n',
        '<metadata name="Application">Kiln</metadata>\n',
        '<metadata name="slic3rpe:Version3mf">1</metadata>\n',
        '<metadata name="BambuStudio:3mfVersion">1</metadata>\n',
        '<resources><object id="1" type="model"><mesh><vertices>\n',
        "\n".join(f'<vertex x="{x:.9g}" y="{y:.9g}" z="{z:.9g}"/>' for x, y, z in corner_ids),
        "\n</vertices><triangles>\n",
        "\n".join(rows),
        "\n</triangles></mesh></object></resources>\n",
        f'<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 {tx:.9g} {ty:.9g} {tz:.9g}"/></build>\n',
        "</model>\n",
    ])
    path = os.path.join(out_dir, f"{Path(input_path).stem}.3mf")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        archive.writestr("_rels/.rels", _ROOT_RELS)
        archive.writestr("3D/3dmodel.model", model)
    return path, painted


#: PrusaSlicer's namespace, which its support paint attribute is written in.
_SLIC3RPE_NS = "http://schemas.slic3r.org/3mf/2017/06"
_OBJECT_TAG = re.compile(r"<object\b[^>]*>")
_OBJECT_ID = re.compile(r"\bid\s*=\s*[\"'](\d+)[\"']")
_TRIANGLE_TAG = re.compile(r"<triangle\b[^>]*?/>")
_MODEL_TAG = re.compile(r"<model\b[^>]*>")
#: A core element written with a namespace prefix, or a triangle written as
#: an open and a close tag: shapes this reader does not rewrite.
_NOT_REWRITTEN = re.compile(r"<\w+:(?:model|object|mesh|triangles|triangle)\b|<triangle\b[^>]*[^/]>")
#: Support paint already on a triangle, in either family's spelling and
#: under whatever prefix the file binds PrusaSlicer's namespace to.
_OWN_SUPPORT_PAINT = re.compile(r"(?<![\w.\-])(?:[A-Za-z_][\w.\-]*:)?(?:custom_supports|paint_supports)\s*=\s*[\"'][^\"']")


def _kept_off_3mf(
    input_path: str, kept: set[tuple], out_dir: str, blocker: str, *, every: bool = False,
) -> tuple[str, int] | None:
    """A copy of the 3MF at *input_path* with the *kept* faces painted
    *blocker* (a support paint state, as the slicers write one),
    ``(path, triangles painted)``; ``None`` when none can be.

    The copy is the caller's own file: every member, every object, every
    placement and every attribute as it was (color paint included), with
    the two support attributes added to the triangles of the kept faces.  A
    triangle that already carries support paint is the person's own and is
    left as it is.  An object the build places more than once is painted
    only where every placement keeps the face off, so a blocker never lands
    under a copy that needs the support.  A file whose model is written in
    a shape this reader does not rewrite is handed over unpainted.

    *every* is for paint that asks for supports, where the careful side is
    the other one: the face is painted when any placement holds it, and
    there is no file unless every one of *kept* was found and painted.
    """
    from kiln.generation.validation import _placed_3mf_meshes
    from kiln.untrusted_zip import UntrustedZipFile

    errors: list[str] = []
    # (model part, object id) -> the ordinals every placement keeps off.
    wanted: dict[tuple[str, int], set[int]] = {}
    seen: set[tuple] = set()
    for placed, _verts, tris, ordinals in _placed_3mf_meshes(Path(input_path), errors, with_ordinals=True):
        here = {ordinal for ordinal, tri in zip(ordinals, tris, strict=True) if _corners_key(tri) in kept}
        seen.update(_corners_key(tri) for tri in tris if _corners_key(tri) in kept)
        key = (placed.part, int(placed.object_id))
        if key not in wanted:
            wanted[key] = here
        else:
            wanted[key] = wanted[key] | here if every else wanted[key] & here
    wanted = {key: ordinals for key, ordinals in wanted.items() if ordinals}
    if errors or not wanted or (every and len(seen) < len(kept)):
        return None

    attributes = f' slic3rpe:custom_supports="{blocker}" paint_supports="{blocker}"'
    path = os.path.join(out_dir, os.path.basename(input_path))
    painted = 0
    try:
        with UntrustedZipFile(input_path) as zin, zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zout:
            for info in zin.infolist():
                data = zin.read(info.filename)
                part = {ordinals_key[1]: ordinals for ordinals_key, ordinals in wanted.items()
                        if ordinals_key[0].lstrip("/") == info.filename.lstrip("/")}
                if part:
                    text, count = _paint_model_part(data.decode("utf-8"), part, attributes)
                    if text is None:
                        raise ValueError(f"{info.filename} is not written in a shape Kiln rewrites")
                    painted += count
                    data = text.encode("utf-8")
                zout.writestr(info, data)
    except (OSError, ValueError, KeyError, UnicodeDecodeError, zipfile.BadZipFile):
        logger.debug("Kept-off faces not painted in %s", input_path, exc_info=True)
        with contextlib.suppress(OSError):
            os.remove(path)
        return None
    if not painted or (every and painted < sum(len(ordinals) for ordinals in wanted.values())):
        with contextlib.suppress(OSError):
            os.remove(path)
        return None
    return path, painted


def _paint_model_part(text: str, wanted: dict[int, set[int]], attributes: str) -> tuple[str | None, int]:
    """*text* (one model part) with *attributes* added to the wanted
    triangles of each wanted object's mesh, and how many were painted;
    ``(None, 0)`` when the part is not written in a shape this rewrites."""
    if _NOT_REWRITTEN.search(text):
        return None, 0
    out: list[str] = []
    at = painted = 0
    for opening in _OBJECT_TAG.finditer(text):
        found = _OBJECT_ID.search(opening.group(0))
        ordinals = wanted.get(int(found.group(1))) if found else None
        if not ordinals or opening.start() < at:
            continue
        # The object's first mesh, as the reader that judged it read it.
        end = text.find("</object>", opening.end())
        start = text.find("<triangles", opening.end(), end if end >= 0 else len(text))
        stop = text.find("</triangles>", start) if start >= 0 else -1
        if start < 0 or stop < 0:
            return None, 0
        for ordinal, tag in enumerate(_TRIANGLE_TAG.finditer(text, start, stop)):
            if ordinal not in ordinals or _OWN_SUPPORT_PAINT.search(tag.group(0)):
                continue
            out.append(text[at:tag.end() - 2])
            out.append(attributes)
            at = tag.end() - 2
            painted += 1
    if not painted:
        return text, 0
    out.append(text[at:])
    text = "".join(out)
    # The prefix the PrusaSlicer attribute is written with has to be declared.
    root = _MODEL_TAG.search(text)
    if root is None:
        return None, 0
    if "xmlns:slic3rpe=" not in root.group(0):
        text = text[:root.end() - 1] + f' xmlns:slic3rpe="{_SLIC3RPE_NS}"' + text[root.end() - 1:]
    return text, painted


_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
    "</Types>"
)
_ROOT_RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Target="/3D/3dmodel.model" Id="rel0" '
    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
    "</Relationships>"
)


#: Clearance used to decide whether a downward face lies inside a joint
#: between parts that print in place.
_JOINT_REACH_MM = 1.5
#: How far over the plate a face may sit and still rest on it: a face there
#: has nothing under it for a support to stand in.
_ON_PLATE_MM = 0.01
#: The most (triangle, cell) pairs the joint reading lays out; a part that
#: needs more is not read for its joints, and the answer says so.
_JOINT_CELL_PAIRS_MAX = 4_000_000
#: The most (point, triangle) distances the joint reading measures at once.
_JOINT_PAIRS_PER_PASS = 400_000


def faces_in_joints(input_path: str, judged: Any) -> tuple[int, ...] | None:
    """The faces in the joints between the parts of *input_path* that print
    in place apart, by index into the triangles the verdict *judged* was
    read from (the index :attr:`SliceSupports.kept_off` uses).

    A face is in a joint when it faces down, does not rest on the plate,
    and lies within :data:`_JOINT_REACH_MM` of another part at each corner,
    the middle of each edge and its center: the relief at the foot of a pin
    and its bore, the waist of a captive pin, the roof of a slot over the
    part that slides in it.  A face the verdict says needs supports under it
    is never one of them: it keeps its supports.  A support under any of the
    rest stands in the gap between two parts that move, and can join them.

    Empty when the parts meet in no such face; ``None`` when the file or its
    parts cannot be read, or reading them would take more than this reads.
    """
    import numpy as np

    from kiln.mesh_bodies import read_triangles
    from kiln.printability import _parse_mesh, _prepare_parsed

    try:
        facets, vertices = _parse_mesh(input_path)
        triangles, _vertices, _bbox, z_min = _prepare_parsed(list(facets), vertices)
        tris = np.asarray(triangles, dtype=np.float64).reshape(-1, 3, 3)
        reading = read_triangles(tris)
    except (OSError, ValueError, MemoryError):
        logger.debug("joints not read for %s", input_path, exc_info=True)
        return None
    if len(tris) == 0 or not np.isfinite(tris).all():
        return None
    piece = np.asarray(reading.face_piece, dtype=np.int64)
    solid_of = np.asarray(reading.solid_of or range(reading.piece_count), dtype=np.int64)
    if piece.shape[0] != len(tris) or solid_of.size == 0:
        return None
    solid = np.where(piece >= 0, solid_of[np.clip(piece, 0, None)], -1)
    normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    candidate = (normals[:, 2] < 0) & ~(tris[:, :, 2] <= float(z_min) + _ON_PLATE_MM).all(axis=1) & (solid >= 0)
    held = [
        i for region in getattr(judged, "downward_regions", ()) or () if region.needs_supports
        for i in region.triangle_indices if 0 <= i < len(tris)
    ]
    candidate[np.asarray(held, dtype=np.int64)] = False
    faces = np.flatnonzero(candidate)
    if faces.size == 0:
        return ()
    t = tris[faces]
    points = np.concatenate([t, (t + t[:, [1, 2, 0]]) / 2.0, t.mean(axis=1, keepdims=True)], axis=1)
    near = _near_another_part(points.reshape(-1, 3), np.repeat(solid[faces], points.shape[1]), tris, solid)
    if near is None:
        return None
    return tuple(int(i) for i in faces[near.reshape(len(faces), -1).all(axis=1)])


def _near_another_part(points: Any, owner: Any, tris: Any, solid: Any) -> Any:
    """For each of *points* (rows of x, y, z), whether a triangle of *tris*
    belonging to a part other than the point's *owner* lies within
    :data:`_JOINT_REACH_MM` of it; ``None`` when that is more than this
    reads.  The triangles are laid out by the cells their reach covers, so
    each point is measured against the few that can reach it."""
    import numpy as np
    from trimesh.triangles import closest_point

    reach = _JOINT_REACH_MM
    cell = 2.0 * reach
    lo = np.minimum(points.min(axis=0), tris.reshape(-1, 3).min(axis=0)) - reach
    t_lo = np.floor((tris.min(axis=1) - reach - lo) / cell).astype(np.int64)
    t_hi = np.floor((tris.max(axis=1) + reach - lo) / cell).astype(np.int64)
    p_cell = np.floor((points - lo) / cell).astype(np.int64)
    within = (t_hi >= p_cell.min(axis=0)).all(axis=1) & (t_lo <= p_cell.max(axis=0)).all(axis=1) & (solid >= 0)
    kept = np.flatnonzero(within)
    near = np.zeros(len(points), dtype=bool)
    if kept.size == 0:
        return near
    span = t_hi[kept] - t_lo[kept] + 1
    count = span.prod(axis=1)
    total = int(count.sum())
    if total > _JOINT_CELL_PAIRS_MAX:
        return None
    which = np.repeat(np.arange(kept.size), count)
    step = np.arange(total) - np.repeat(np.cumsum(count) - count, count)
    sy, sz = span[which, 1], span[which, 2]
    cx = t_lo[kept[which], 0] + step // (sy * sz)
    cy = t_lo[kept[which], 1] + (step // sz) % sy
    cz = t_lo[kept[which], 2] + step % sz
    dims = np.maximum(np.maximum(t_hi.max(axis=0), p_cell.max(axis=0)) + 1, 1)
    keys = (cx * dims[1] + cy) * dims[2] + cz
    order = np.argsort(keys, kind="stable")
    keys, by_key = keys[order], kept[which[order]]
    p_keys = (p_cell[:, 0] * dims[1] + p_cell[:, 1]) * dims[2] + p_cell[:, 2]
    first = np.searchsorted(keys, p_keys, side="left")
    many = np.searchsorted(keys, p_keys, side="right") - first
    todo = np.flatnonzero(many > 0)
    at = 0
    while at < todo.size:
        stop = at + 1
        budget = int(many[todo[at]])
        while stop < todo.size and budget + int(many[todo[stop]]) <= _JOINT_PAIRS_PER_PASS:
            budget += int(many[todo[stop]])
            stop += 1
        chunk = todo[at:stop]
        at = stop
        point_of = np.repeat(chunk, many[chunk])
        offset = np.arange(point_of.size) - np.repeat(np.cumsum(many[chunk]) - many[chunk], many[chunk])
        tri_of = by_key[first[point_of] + offset]
        other = solid[tri_of] != owner[point_of]
        point_of, tri_of = point_of[other], tri_of[other]
        if point_of.size == 0:
            continue
        gap = np.linalg.norm(closest_point(tris[tri_of], points[point_of]) - points[point_of], axis=1)
        near[point_of[gap <= reach]] = True
    return near


def decide_supports(
    input_path: str,
    *,
    material: str | None = None,
    nozzle_diameter: float | None = None,
    layer_height: float | None = None,
    on_anyway: bool = False,
) -> SliceSupports:
    """Read *input_path* and decide whether its slice gets Kiln's supports.

    *on_anyway* says the slice carries supports whatever this reads (a
    project saved with them on): the faces to keep clear are then read
    even for a part that needs none.

    *material* chooses the overhang and bridge thresholds (PLA bridges
    farther than TPU); *nozzle_diameter* and *layer_height* are the size and
    layer the slice is for, so the check and the slice judge the same part
    the same way.  Never
    raises: a part the engine cannot read is ``not_checked``, said.

    Nothing is kept between calls: one process serves every customer on
    the hosted server, and a reading takes 0.1 s on an ordinary part.
    With no *material*, the plastic a check assumes
    (:func:`kiln.material_limits.assuming`).
    """
    from kiln.material_limits import assuming

    with assuming(material) as plastic:
        return _decide_supports(
            input_path, plastic.lower(), nozzle_diameter=nozzle_diameter, layer_height=layer_height,
            on_anyway=on_anyway,
        )


def _decide_supports(
    input_path: str, plastic: str, *, nozzle_diameter: float | None, layer_height: float | None, on_anyway: bool,
) -> SliceSupports:
    """:func:`decide_supports` for one plastic, already read."""
    from kiln.printability import judge_supports, material_overhangs, support_verdict

    try:
        judged = judge_supports(
            input_path, material=plastic, nozzle_diameter=nozzle_diameter, layer_height=layer_height,
            **({"clear_with_none_held": True} if on_anyway else {}),
        )
    except Exception as exc:  # noqa: BLE001 -- the slice stands without supports, and says so
        logger.debug("Support check could not read %s: %s", input_path, exc)
        return SliceSupports(
            enabled=False, decided_by=DECIDED_NOT_CHECKED,
            reason=f"not checked: {' '.join(said(exc).split())}",
        )
    reason = support_verdict(judged)
    if reason:
        # Parts that print in place apart get their supports from the plate
        # alone, so none stands on one part to hold up another, and none
        # inside the joints between them.
        parts_apart = bool(getattr(judged, "parts_apart", False))
        return SliceSupports(
            enabled=True, decided_by=DECIDED_ANALYSIS, reason=reason,
            settings=support_settings(judged.overhang_threshold_deg, build_plate_only=parts_apart),
            parts_apart=parts_apart,
            plate_reaches=not parts_apart or bool(getattr(judged, "plate_reaches_supports", False)),
            in_joints=faces_in_joints(input_path, judged) if parts_apart else (),
            kept_off=tuple(judged.support_kept_off_faces),
            under=tuple(getattr(judged, "support_under_faces", ())),
            own_angle=bool(
                material_overhangs(plastic, nozzle_mm=nozzle_diameter, layer_height_mm=layer_height)[
                    "overhangs"
                ]["material_limits_deg"]
            ),
        )
    return SliceSupports(
        enabled=False, decided_by=DECIDED_ANALYSIS, reason="no overhang or bridge needs them",
        kept_off=tuple(judged.support_kept_off_faces) if on_anyway else (),
        parts_apart=on_anyway and _stand_apart(input_path),
    )


def _stand_apart(input_path: str) -> bool:
    """Whether the separate parts of *input_path* print in place apart
    (:func:`kiln.printability._parts_stand_apart`); ``False`` unread."""
    from kiln.printability import _mesh_path_for_analysis, _parse_mesh, _parts_stand_apart

    try:
        return _parts_stand_apart(_parse_mesh(_mesh_path_for_analysis(input_path, None))[0])
    except (OSError, ValueError, MemoryError):
        logger.debug("parts not read for %s", input_path, exc_info=True)
        return False


def ensure_profile_supports(
    profile: str | None,
    input_path: str,
    *,
    material: str | None = None,
    stated: bool = False,
    project: dict[str, str] | None = None,
) -> tuple[str | None, SliceSupports]:
    """Return a profile path whose supports are DECIDED, and the decision.

    A caller's statement is read off the profile (:class:`ProfileOrigin`)
    and honored; otherwise :func:`decide_supports` reads the part and the
    keys it chose are written through
    :func:`kiln.slicer_profiles.profile_with_overrides` -- the door every
    Kiln-written ``.ini`` passes through.  *stated* ``True`` records them as
    the caller's (a door deciding once for every copy it slices), so the
    next layer leaves them alone; the default is Kiln's own layer, which the
    next slice of another part must be free to decide again.

    *project* is the support settings a slicer project saved
    (:func:`kiln.project_plates.saved_supports`).  They stand in for the
    engine's, after the caller's own: the project keeps its arrangement,
    and the engine's wider supports can leave the bed beside a part at its
    edge.

    A path that names no file is returned as given, with the check not
    made: the slicer runner raises "Profile file not found" where it always
    did.
    """
    from kiln.slicer_orca import ini_to_settings
    from kiln.slicer_profiles import profile_origin, profile_with_overrides

    if profile and not os.path.isfile(profile):
        return profile, SliceSupports(
            enabled=False, decided_by=DECIDED_NOT_CHECKED, reason="not checked, because the profile file wasn't found",
        )

    settings: dict[str, str] = {}
    origin = profile_origin(profile)
    if profile:
        try:
            settings = ini_to_settings(profile)
        except (OSError, UnicodeDecodeError):
            logger.debug("Profile %s could not be read; handed on untouched", profile, exc_info=True)
            return profile, SliceSupports(
                enabled=False, decided_by=DECIDED_NOT_CHECKED,
                reason="not checked, because the profile file couldn't be read",
            )

    if (profile and not origin.kiln) or SUPPORT_KEY in origin.stated:
        # The caller's own file or key: every value in it is theirs, and
        # the answer says when supports set this way may stand between
        # parts that print in place apart.
        on = settings.get(SUPPORT_KEY, "0").strip() == "1"
        return profile, SliceSupports(
            enabled=on, decided_by=DECIDED_STATED,
            reason="your own profile decides" if profile and not origin.kiln else "you set `support_material`",
            parts_apart=on and settings.get(PLATE_ONLY_KEY, "0").strip() != "1" and _stand_apart(input_path),
        )

    nozzle = _first_number(settings.get("nozzle_diameter"))
    decision = decide_supports(
        input_path, material=material, nozzle_diameter=nozzle,
        layer_height=_first_number(settings.get("layer_height")),
        **({"on_anyway": True} if project and project.get(SUPPORT_KEY) == "1" else {}),
    )
    if project and SUPPORT_KEY in project:
        decision = _as_the_project_saved(project, decision)
    # A key the caller stated beside support_material (their own threshold,
    # plate-only) is theirs and stays; the engine writes the rest.  Where
    # the supports stand is said from the value the slice carries.
    if PLATE_ONLY_KEY in origin.stated and PLATE_ONLY_KEY in decision.settings:
        decision = replace(
            decision, settings={**decision.settings, PLATE_ONLY_KEY: settings.get(PLATE_ONLY_KEY, "0").strip()},
        )
    # The foot's clearance goes with supports from the plate alone, however
    # that came to be: a support standing on the part keeps the slicer's own
    # gap under it.
    if decision.decided_by == DECIDED_ANALYSIS and SUPPORT_KEY in decision.settings:
        own = {key: value for key, value in decision.settings.items() if key != BOTTOM_CONTACT_KEY}
        if decision.settings.get(PLATE_ONLY_KEY) == "1":
            own[BOTTOM_CONTACT_KEY] = f"{PLATE_ONLY_CLEARANCE_MM:g}"
        decision = replace(decision, settings=own)
    to_write = {key: value for key, value in decision.settings.items() if key not in origin.stated}
    if not to_write:
        return profile, decision

    # Named for the printer profile it derives from, as the material layer
    # names its file, so the slice is still counted against that printer.
    prefix = f"{Path(profile).stem}_" if profile else None
    return profile_with_overrides(profile, to_write, prefix=prefix, stated=stated), decision


def _as_the_project_saved(project: dict[str, str], own: SliceSupports) -> SliceSupports:
    """The project's saved support settings as the decision; *own* is what
    the engine read of the same part.

    Whether supports are on, and how, is the project's.  The engine's
    reading is said when it differs.  Where the project has them on, the
    faces the engine measured as printing on their own are kept clear of
    them, whether or not the engine wants supports elsewhere.  An underside
    that starts in mid-air is never among those faces; it is left to the
    slicer.
    """
    enabled = project[SUPPORT_KEY] == "1"
    reason = "as the project saved them"
    kept_off: tuple[int, ...] = ()
    settings = dict(project)
    apart = False
    if own.decided_by == DECIDED_ANALYSIS:
        if enabled:
            kept_off = own.kept_off
            if not own.enabled:
                reason += "; Kiln's own check reads this plate as needing none"
            # Supports a project has on stand on the plate alone where its
            # parts print in place apart.
            apart = own.parts_apart
            if apart:
                settings[PLATE_ONLY_KEY] = "1"
                reason += "; from the plate only, as its parts print in place apart from each other"
        elif own.enabled:
            reason += f"; Kiln's own check reads this plate as needing them ({own.reason})"
    return SliceSupports(
        enabled=enabled, decided_by=DECIDED_PROJECT, reason=reason, settings=settings, kept_off=kept_off,
        parts_apart=apart, in_joints=own.in_joints if apart and own.enabled else (),
        plate_reaches=own.plate_reaches if apart and own.enabled else True,
    )


def without_supports(decision: SliceSupports) -> SliceSupports:
    """*decision* for the slice made again with no supports, after the first
    carried some between parts that print in place apart."""
    return replace(decision, enabled=False, settings={SUPPORT_KEY: "0"}, taken_out=True)


def _first_number(value: str | None) -> float | None:
    """The first number of a scalar or ``,``-joined vector setting."""
    if not value:
        return None
    try:
        return float(str(value).split(",")[0].strip())
    except ValueError:
        return None
