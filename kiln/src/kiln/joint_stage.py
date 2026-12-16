"""The moving joints a composed mesh carries to Kiln's 3D stage.

``compose_assembly`` merges an assembly's parts into one file, and a joint
declared with a motion (:class:`kiln.assembly.JointMotion`) would be lost in
it: the file is triangles.  This module keeps the joints beside the file, the
way :mod:`kiln.arrival` keeps where a file came from:

* :func:`record` writes ``<file>.joints.json`` beside the composed mesh,
  bound to the file's bytes, so a different file later saved under the same
  name is never played as this one;
* :func:`stage_block` gives the stage a ``kiln.joints.v1`` block: for each
  joint, the part that moves (its run of triangles in the file, in the file's
  own order), the motion, and the sweep of it (the joint posed through its
  range by Kiln's servers, :mod:`kiln._pro_assembly_bridge`), so the stage
  can play the joint and show the pose where its parts meet;
* :func:`shift_block` moves the block with the geometry when the stage
  centers it on the plate (:func:`kiln.stage_plate.stand_on_plate`), and
  :func:`withhold` keeps the record while saying why it cannot be played.

THE BLOCK (``kiln.joints.v1``)
------------------------------
Coordinates are millimeters, Z up, in the frame of the geometry the block
travels with: on the stage payload, the frame of ``bbox`` (the plate step
moves both by one offset); beside a served file, that file's own frame.  A
renderer turns an axis point exactly as it turns a vertex of that geometry,
and an axis direction by the rotation alone.  Each joint::

    {
      "part_a": "frame", "part_b": "leaf",
      "motion": {"kind": "hinge", "axis_point_mm": [x, y, z],
                 "axis_direction": [x, y, z], "range": [lo, hi],
                 "unit": "deg", "swing_axis": null},
      "moving": {"spans": [[i, n], ...], "parts": ["leaf", ...]},
      "sweep": {...},            # the served sweep, its readings thinned
                                 # to "profile": [[pose, gap_mm, meets]...]
      "sweep_why_not": null,     # why there is no sweep, when there is none
      "playable": true,
      "why_not": null            # why the stage cannot play it, when it cannot
    }

Part B moves, and with it every part joined to it (``moving.parts``; each
one's run of triangles in ``moving.spans``, ``[first, count]`` in the file's
own triangle order); every other part stays.  A hinge or gear turns ``pose``
degrees about the line through ``axis_point_mm`` along ``axis_direction``,
right-handed; a
slider moves ``pose`` millimeters along it; a ball swings ``pose`` degrees
about the line through ``axis_point_mm`` along ``swing_axis`` (the direction
its sweep found the parts meet first, otherwise the direction read first).
A renderer copies the spans' triangles out rather than moving shared
vertices.  The parts meet outside ``sweep.free_range``.

The block may also carry one ``upgrade``, as Kiln's servers gave it beside
the sweeps::

    "upgrade": {"line": "...", "url": "https://kiln3d.com/...",
                "tier": "pro", "owned": false}

``line`` is the one sentence the stage shows, once; ``url`` (when present)
is a page on Kiln's own site; ``owned`` marks a line for someone whose plan
has ended, telling them how to get back in.  It is absent when the servers
sent none.  It never changes a joint's verdict.

A block crosses machines, so every reader takes it as data:
:func:`checked_block` is the shape and the sizes Kiln writes, and Kiln's
servers keep no block that fails it.  An ``upgrade`` that fails
:func:`checked_upgrade` is dropped and the joints kept.
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

logger = logging.getLogger(__name__)

#: Bumped on a breaking change to the note's layout; an older note reads as
#: no note, never as a wrong one.
SCHEMA_VERSION = 1

#: Appended to the file's own path: ``lid.stl`` -> ``lid.stl.joints.json``.
NOTE_SUFFIX = ".joints.json"

#: The stage's name for the block.  A renderer reads only a kind it knows.
STAGE_KIND = "kiln.joints.v1"

#: Readings a stage block carries per joint, evenly thinned; the edges of
#: the free range and the tightest reading are always kept.
MAX_PROFILE = 256

#: The largest block sent beside a served file, bytes; Kiln's servers hold
#: the same ceiling.  A block over it is not sent, and the file is still.
MAX_SIDECAR_BYTES = 262_144

#: The most joints one block names, and the most runs of triangles (or
#: parts) one joint moves: far past any assembly Kiln composes, so a block
#: over either was not written by Kiln.
MAX_JOINTS = 64
MAX_SPANS = 1024

#: The longest name or sentence a block carries, characters.
MAX_TEXT = 4000

#: The farthest a slide's range may reach from where it was modelled, mm.
MAX_SLIDE_MM = 100_000.0

#: The largest note read from beside a file, bytes.
_MAX_NOTE_BYTES = 8 * 1024 * 1024

#: The longest ``upgrade`` line and link a block carries, characters.
MAX_UPGRADE_LINE = 600
MAX_UPGRADE_URL = 300

#: The only place an ``upgrade`` link may point.
_OWN_SITE = "https://kiln3d.com/"

GEAR_NOT_PLAYED = (
    "a gear turns together with its mate, and the stage moves one part"
)

#: Why the stage leaves a joint with no sweep still.  Its ``sweep_why_not``
#: already says why there is no sweep, so this names the stage's own rule.
NOT_CHECKED_NOT_PLAYED = (
    "the stage moves only a joint Kiln has checked, and this one was not"
)

#: Why the stage leaves a joint still when its sweep names stretches of its
#: range that were left unread.
PART_UNCHECKED_NOT_PLAYED = (
    "the stage moves only a joint Kiln has checked through its whole range,"
    " and part of this one's range was not checked"
)


def note_path_for(file_path: str) -> str:
    return f"{file_path}{NOTE_SUFFIX}"


def _identity(file_path: str) -> str | None:
    """The file's content hash, as the print gate and the arrival note
    identify a file."""
    from kiln.preview_gate import hash_file

    digest = hash_file(file_path)
    return None if digest.startswith("NO_FILE:") else digest


# ---------------------------------------------------------------------------
# Building the record at compose time
# ---------------------------------------------------------------------------


def _profile(sweep: dict[str, Any]) -> list[list[Any]]:
    """A served sweep's readings as ``[pose, gap_mm, meets]``, thinned to
    :data:`MAX_PROFILE` with the poses that carry the verdict kept."""
    readings = [r for r in sweep.get("readings") or [] if isinstance(r, dict)]
    if len(readings) > MAX_PROFILE:
        keep_poses = {sweep.get("tightest_pose"), sweep.get("binding_pose"),
                      (sweep.get("stop") or {}).get("pose")}
        if sweep.get("free_range"):
            keep_poses.update(sweep["free_range"])
        stride = len(readings) / float(MAX_PROFILE)
        picked = {int(i * stride) for i in range(MAX_PROFILE)}
        readings = [
            r for i, r in enumerate(readings) if i in picked or r.get("pose") in keep_poses
        ]
    return [[r.get("pose"), r.get("gap_mm"), r.get("meets")] for r in readings]


def joint_entry(
    interface: Any,
    spans: dict[str, tuple[int, int]],
    parts: Any,
    interfaces: Any,
    *,
    swept: tuple[dict[str, Any] | None, str | None] = (None, None),
) -> dict[str, Any]:
    """One joint's record: the motion, where everything that moves with it
    sits in the composed file (``spans``, each part's run of triangles), and
    *swept*, the sweep Kiln's servers gave for it (or why there is none)."""
    from kiln.joint_record import moving_group, pose_transform

    motion = interface.motion
    swing_axis = None
    sweep, why = swept
    if isinstance(sweep, dict) and sweep.get("moving_parts"):
        moving = [str(name) for name in sweep["moving_parts"]]
    else:
        order = [p.part_id for p in parts] if not isinstance(parts, dict) else list(parts)
        moving = moving_group(interface, interfaces or [interface], order)[0] or [interface.part_b_id]
    runs = [[int(spans[pid][0]), int(spans[pid][1])] for pid in moving if pid in spans]
    sweep_dict: dict[str, Any] | None = None
    if isinstance(sweep, dict):
        sweep_dict = {key: value for key, value in sweep.items() if key != "readings"}
        sweep_dict["profile"] = _profile(sweep)
    if motion.kind == "ball":
        azimuth = (sweep_dict or {}).get("binding_azimuth") or 0.0
        turn = pose_transform(motion, 1.0, azimuth_deg=float(azimuth))[:3, :3]
        swing_axis = _rotation_axis(turn)
    return {
        "part_a": interface.part_a_id,
        "part_b": interface.part_b_id,
        "motion": {
            "kind": motion.kind,
            "axis_point_mm": [float(c) for c in motion.axis_point_mm],
            "axis_direction": [float(c) for c in motion.axis_direction],
            "range": [float(motion.range_min), float(motion.range_max)],
            "unit": motion.range_unit,
            "swing_axis": swing_axis,
        },
        "moving": {"spans": runs, "parts": moving},
        "sweep": sweep_dict,
        "sweep_why_not": why,
    }


def _rotation_axis(rotation: Any) -> list[float]:
    """The unit axis of a small rotation matrix (the swing direction)."""
    import numpy as np

    r = np.asarray(rotation, dtype=float)
    axis = np.array([r[2, 1] - r[1, 2], r[0, 2] - r[2, 0], r[1, 0] - r[0, 1]])
    return [float(c) for c in axis / np.linalg.norm(axis)]


def record(
    file_path: str, joints: list[dict[str, Any]], *, total_triangles: int, upgrade: Any = None,
    stated: str | None = None,
) -> str | None:
    """Write the joints note beside *file_path*.  Returns its path, or
    ``None`` when there is nothing to write or it could not be written.
    *upgrade* is the servers' upgrade block for these joints, kept when it
    passes :func:`checked_upgrade`.  *stated* marks a note written from an
    assembly record's own statement (:func:`stated_by`).  Never raises: a
    composed file is never lost for the sake of its note."""
    try:
        if not joints:
            return None
        identity = _identity(file_path)
        if identity is None:
            return None
        note = note_path_for(file_path)
        body = {
            "schema": SCHEMA_VERSION,
            "file": identity,
            "total_triangles": int(total_triangles),
            "joints": joints,
        }
        kept = checked_upgrade(upgrade)
        if kept is not None:
            body["upgrade"] = kept
        if stated:
            body["stated"] = stated
        with open(note, "w", encoding="utf-8") as fh:
            json.dump(body, fh, indent=2)
        return note
    except Exception:  # noqa: BLE001
        logger.debug("joints note not written for %s", file_path, exc_info=True)
        return None


def _body(file_path: str) -> dict[str, Any] | None:
    """The note's body, or ``None``: no note, unreadable, another layout, or
    written for different bytes than the file now holds."""
    try:
        path = note_path_for(file_path)
        import os

        if os.path.getsize(path) > _MAX_NOTE_BYTES:
            return None
        with open(path, encoding="utf-8") as fh:
            body = json.load(fh)
        if not isinstance(body, dict) or body.get("schema") != SCHEMA_VERSION:
            return None
        if body.get("file") != _identity(file_path):
            return None
        if not isinstance(body.get("joints"), list):
            return None
        return body
    except Exception:  # noqa: BLE001 -- no note reads as no joints
        return None


def stated_by(file_path: str) -> tuple[bool, str | None, set[frozenset[str]]]:
    """``(there, stated, pairs)`` for the note bound to *file_path*'s present
    bytes: whether there is one, the mark of the record statement it was
    written from (``None`` for a note written any other way), and the pairs
    of parts its joints join.  Never raises."""
    body = _body(file_path)
    if body is None:
        return False, None, set()
    mark = body.get("stated")
    pairs = {frozenset((str(j.get("part_a")), str(j.get("part_b")))) for j in body["joints"] if isinstance(j, dict)}
    return True, (mark if isinstance(mark, str) else None), pairs


def forget(file_path: str) -> None:
    """Take the joints note away from beside *file_path*, when there is
    one.  Never raises."""
    import os

    try:
        os.remove(note_path_for(file_path))
    except FileNotFoundError:
        pass
    except OSError:
        logger.debug("joints note not removed for %s", file_path, exc_info=True)


# ---------------------------------------------------------------------------
# The stage block
# ---------------------------------------------------------------------------


def stage_block(file_path: str) -> dict[str, Any] | None:
    """The ``kiln.joints.v1`` block for *file_path*, in the file's own frame,
    or ``None`` when the file carries no joints."""
    body = _body(file_path)
    return None if body is None else _block_of(body)


def block_from_note(raw: bytes, sha256_hex: str) -> dict[str, Any] | None:
    """The ``kiln.joints.v1`` block out of a note's own bytes, for a file
    whose SHA-256 is *sha256_hex*: what a copy of the file kept away from
    its folder (a design in an account) is shown with.  ``None`` for
    anything that is not this file's note."""
    from kiln.mechanism_stage import names_file

    try:
        if len(raw) > _MAX_NOTE_BYTES:
            return None
        body = json.loads(raw)
        if not isinstance(body, dict) or body.get("schema") != SCHEMA_VERSION:
            return None
        if not names_file(body.get("file"), sha256_hex) or not isinstance(body.get("joints"), list):
            return None
        return _block_of(body)
    except Exception:  # noqa: BLE001 -- not a note reads as no joints
        return None


def _block_of(body: dict[str, Any]) -> dict[str, Any] | None:
    """The stage's block from a note's body.  A joint plays only when it
    carries its sweep and that sweep leaves none of its range unread; a gear,
    a joint with no sweep, or one with part of its range unread is kept and
    said with ``playable`` false and the reason in ``why_not``."""
    joints = []
    for entry in body["joints"]:
        if not isinstance(entry, dict):
            continue
        joint = dict(entry)
        kind = (joint.get("motion") or {}).get("kind")
        if kind == "gear":
            joint["playable"], joint["why_not"] = False, GEAR_NOT_PLAYED
        elif not isinstance(joint.get("sweep"), dict):
            joint["playable"], joint["why_not"] = False, NOT_CHECKED_NOT_PLAYED
        elif joint["sweep"].get("unread"):
            joint["playable"], joint["why_not"] = False, PART_UNCHECKED_NOT_PLAYED
        else:
            joint["playable"], joint["why_not"] = True, None
        joints.append(joint)
    if not joints:
        return None
    block: dict[str, Any] = {
        "kind": STAGE_KIND,
        "frame": "mesh",
        "total_triangles": body.get("total_triangles"),
        "joints": joints,
    }
    if "upgrade" in body:
        block["upgrade"] = body["upgrade"]
    return checked_block(block)


# ---------------------------------------------------------------------------
# The block as data
# ---------------------------------------------------------------------------


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _point(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 3 and all(_finite(c) for c in value)


def _text(value: Any) -> bool:
    return value is None or (isinstance(value, str) and len(value) <= MAX_TEXT)


def _names(value: Any) -> bool:
    return (isinstance(value, list) and len(value) <= MAX_SPANS
            and all(isinstance(n, str) and len(n) <= MAX_TEXT for n in value))


def _motion_ok(motion: Any, playable: bool) -> bool:
    """The motion a joint record carries: the kind, and when the joint plays,
    an axis and a range :class:`kiln.assembly.JointMotion` itself accepts."""
    from kiln.assembly import JointMotion

    if not isinstance(motion, dict) or motion.get("kind") not in ("hinge", "slider", "ball", "gear"):
        return False
    if not playable and set(motion) <= {"kind"}:
        return True
    point, direction, span = motion.get("axis_point_mm"), motion.get("axis_direction"), motion.get("range")
    if not (_point(point) and _point(direction) and isinstance(span, list) and len(span) == 2
            and all(_finite(v) for v in span)):
        return False
    try:
        declared = JointMotion(kind=motion["kind"], axis_point_mm=tuple(point),
                               axis_direction=tuple(direction), range_min=span[0], range_max=span[1])
    except (TypeError, ValueError):
        return False
    if motion.get("unit") != declared.range_unit:
        return False
    if declared.kind == "slider" and max(abs(span[0]), abs(span[1])) > MAX_SLIDE_MM:
        return False
    swing = motion.get("swing_axis")
    return swing is None or (_point(swing) and any(swing))


def _moving_ok(moving: Any, total: int) -> bool:
    """Runs of triangles inside the file, no more of them than it holds."""
    if not isinstance(moving, dict) or not _names(moving.get("parts", [])):
        return False
    spans = moving.get("spans")
    if not (isinstance(spans, list) and 1 <= len(spans) <= MAX_SPANS):
        return False
    held = 0
    for run in spans:
        if not (isinstance(run, list) and len(run) == 2 and all(_count(v) for v in run)):
            return False
        first, count = run
        if count == 0 or first + count > total:
            return False
        held += count
    return held <= total


_SWEEP_NUMBERS = (
    "binding_pose", "binding_azimuth", "rest_gap_mm", "min_gap_mm", "tightest_pose",
    "gap_floor_mm", "start_pose", "printed_gap_mm", "contact_pose",
)


def _pairs(value: Any) -> bool:
    return (isinstance(value, list) and len(value) <= MAX_PROFILE
            and all(isinstance(p, list) and len(p) == 2 and all(_finite(v) for v in p) for p in value))


def _hold_ok(hold: Any) -> bool:
    """What a joint's weight does where it is left, as Kiln's servers say it:
    stretches of poses, where each falling stretch comes to rest, a sentence."""
    if hold is None:
        return True
    if not isinstance(hold, dict) or hold.get("axis") not in ("horizontal", "vertical", "tilted"):
        return False
    if not (_text(hold.get("summary")) and _text(hold.get("pair"))
            and hold.get("measured_pair") in (True, False)):
        return False
    if not all(_pairs(hold.get(key, [])) for key in ("stays", "may_stay")):
        return False
    falls = hold.get("falls", [])
    return isinstance(falls, list) and len(falls) <= MAX_PROFILE and all(
        isinstance(fall, dict) and _pairs([fall.get("from")]) and _finite(fall.get("to"))
        and fall.get("rests") in ("stop", "range_end", "hanging")
        for fall in falls
    )


def _stop_ok(stop: Any) -> bool:
    """The designed stop as Kiln's servers write it: the pose the parts meet
    at, which end of the declared range it sits at, and that end."""
    if stop is None:
        return True
    return (isinstance(stop, dict) and _finite(stop.get("pose")) and _finite(stop.get("declared"))
            and stop.get("end") in ("min", "max"))


def _sweep_ok(sweep: Any) -> bool:
    if sweep is None:
        return True
    if not isinstance(sweep, dict) or not _text(sweep.get("summary")) or not _hold_ok(sweep.get("hold")):
        return False
    if any(sweep.get(key) is not None and not _finite(sweep[key]) for key in _SWEEP_NUMBERS):
        return False
    free, contact = sweep.get("free_range"), sweep.get("contact_point_mm")
    if free is not None and not _pairs([free]):
        return False
    if contact is not None and not _point(contact):
        return False
    hitting = sweep.get("hitting")
    if hitting is not None and not (_names(hitting) and len(hitting) == 2):
        return False
    if not _stop_ok(sweep.get("stop")) or sweep.get("drawn_too_close") not in (None, True, False):
        return False
    if not (_pairs(sweep.get("unread", [])) and _names(sweep.get("moving_parts", []))
            and _names(sweep.get("fixed_parts", []))):
        return False
    profile = sweep.get("profile", [])
    return isinstance(profile, list) and len(profile) <= MAX_PROFILE and all(
        isinstance(row, list) and len(row) == 3 and _finite(row[0])
        and (row[1] is None or _finite(row[1])) and row[2] in (True, False, None)
        for row in profile
    )


def _own_link(url: Any) -> bool:
    """A page on Kiln's own site, short, with nothing a line could break on."""
    return (isinstance(url, str) and len(url) <= MAX_UPGRADE_URL and url.startswith(_OWN_SITE)
            and not any(c.isspace() or not c.isprintable() for c in url))


def checked_upgrade(upgrade: Any) -> dict[str, Any] | None:
    """*upgrade* as the stage may show it, or ``None``.

    Only ``line`` (a non-empty sentence), ``url`` (a page on Kiln's own
    site), ``tier`` (a plan's name) and ``owned`` (true or false) are kept,
    each bounded; any of them in the wrong shape, a link anywhere else, or
    no line, and there is no upgrade.  Never raises."""
    if not isinstance(upgrade, dict):
        return None
    line = upgrade.get("line")
    if not (isinstance(line, str) and line.strip() and len(line) <= MAX_UPGRADE_LINE):
        return None
    kept: dict[str, Any] = {"line": line}
    if "url" in upgrade:
        if not _own_link(upgrade["url"]):
            return None
        kept["url"] = upgrade["url"]
    if "tier" in upgrade:
        tier = upgrade["tier"]
        if not (isinstance(tier, str) and 0 < len(tier) <= 32 and tier.isidentifier()):
            return None
        kept["tier"] = tier
    if "owned" in upgrade:
        if not isinstance(upgrade["owned"], bool):
            return None
        kept["owned"] = upgrade["owned"]
    return kept


def checked_block(block: Any) -> dict[str, Any] | None:
    """*block* when it has the shape and the sizes Kiln writes, else ``None``.

    A number that is not finite, a range :class:`kiln.assembly.JointMotion`
    refuses, a run of triangles past the file's end, or more joints, runs,
    readings or text than Kiln writes, and the whole block is refused: it was
    not written by Kiln, or not for this file.  Fields Kiln does not write are
    left alone (a newer writer's), bounded by the size the block travels at.
    An ``upgrade`` is returned as :func:`checked_upgrade` keeps it, on a copy
    of the block, or left off: it is never a reason to refuse the joints.
    """
    if not isinstance(block, dict) or block.get("kind") != STAGE_KIND or not _text(block.get("frame")):
        return None
    total = block.get("total_triangles")
    if total is not None and not _count(total):
        return None
    joints = block.get("joints")
    if not (isinstance(joints, list) and 1 <= len(joints) <= MAX_JOINTS):
        return None
    for joint in joints:
        if not isinstance(joint, dict) or joint.get("playable") not in (True, False):
            return None
        playable = joint["playable"]
        if not all(_text(joint.get(key)) for key in ("part_a", "part_b", "why_not", "sweep_why_not")):
            return None
        if not _motion_ok(joint.get("motion"), playable) or not _sweep_ok(joint.get("sweep")):
            return None
        if (playable or joint.get("moving") is not None) and not (
            total is not None and _moving_ok(joint.get("moving"), total)
        ):
            return None
    if "upgrade" in block:
        kept = checked_upgrade(block["upgrade"])
        block = {key: value for key, value in block.items() if key != "upgrade"}
        if kept is not None:
            block["upgrade"] = kept
    return block


TOO_LARGE_TO_SEND = (
    "the joint record is too large to send beside the file, so this stage cannot play it"
)


def sidecar_for_mesh(file_path: str) -> bytes | None:
    """The block for *file_path* as the JSON a served copy of the file
    carries beside it, in the file's own frame, or ``None`` when the file
    carries no joints.

    Within :data:`MAX_SIDECAR_BYTES` it is the whole block.  Over it, the
    gap profiles go first (the joint still plays, without a gap readout);
    then each joint is sent unplayable with its sentence and the reason, so
    the page says a joint was recorded rather than nothing.  ``None`` only
    when not even that fits.
    """
    block = stage_block(file_path)
    if block is None:
        return None

    def fits(candidate: dict[str, Any]) -> bytes | None:
        data = json.dumps(candidate, sort_keys=True).encode("utf-8")
        return data if len(data) <= MAX_SIDECAR_BYTES else None

    whole = fits(block)
    if whole is not None:
        return whole
    for joint in block["joints"]:
        if isinstance(joint.get("sweep"), dict):
            joint["sweep"]["profile"] = []
    lighter = fits(block)
    if lighter is not None:
        return lighter
    said = {
        "kind": STAGE_KIND,
        "frame": block.get("frame"),
        "joints": [
            {
                "part_a": joint.get("part_a"),
                "part_b": joint.get("part_b"),
                "motion": {"kind": (joint.get("motion") or {}).get("kind")},
                "sweep": {"summary": (joint.get("sweep") or {}).get("summary")},
                "sweep_why_not": joint.get("sweep_why_not"),
                "playable": False,
                "why_not": TOO_LARGE_TO_SEND,
            }
            for joint in block["joints"]
        ],
    }
    if "upgrade" in block:
        said["upgrade"] = block["upgrade"]
    return fits(said)


def withhold(block: dict[str, Any] | None, why: str) -> None:
    """Keep the joints on the block but mark none playable, saying why (the
    stage shows a simplified mesh, or the part turned as the slicer placed
    it).  The sweep's sentence still reaches the person."""
    if not isinstance(block, dict):
        return
    for joint in block.get("joints") or []:
        if isinstance(joint, dict) and joint.get("playable"):
            joint["playable"] = False
            joint["why_not"] = why


def shift_block(block: dict[str, Any] | None, dx: float, dy: float) -> None:
    """Move every point the block holds (each axis point, each contact point)
    by the plate step's offset (mesh X and Y), in place, the same slide the
    geometry and its ``bbox`` take.  The block then says so: ``frame`` becomes
    ``"plate"`` and ``plate_offset_mm`` records the slide (summed over
    repeated moves).  A reader drawing the file's own vertices refuses a
    ``"plate"`` block, since its points no longer match that geometry; a
    reader drawing the slid payload accepts either stamp."""
    if not isinstance(block, dict):
        return
    if dx == 0.0 and dy == 0.0:
        return
    block["frame"] = "plate"
    prior = block.get("plate_offset_mm")
    px, py = (prior if isinstance(prior, list) and len(prior) == 2 else (0.0, 0.0))
    block["plate_offset_mm"] = [round(float(px) + dx, 6), round(float(py) + dy, 6)]

    def slid(point: Any) -> Any:
        if isinstance(point, list) and len(point) == 3:
            return [round(float(point[0]) + dx, 6), round(float(point[1]) + dy, 6), point[2]]
        return point

    for joint in block.get("joints") or []:
        if not isinstance(joint, dict):
            continue
        motion = joint.get("motion")
        if isinstance(motion, dict):
            motion["axis_point_mm"] = slid(motion.get("axis_point_mm"))
        sweep = joint.get("sweep")
        if isinstance(sweep, dict) and sweep.get("contact_point_mm") is not None:
            sweep["contact_point_mm"] = slid(sweep["contact_point_mm"])


def attach_to_payload(payload: dict[str, Any] | None, file_path: str) -> dict[str, Any] | None:
    """Put the block for *file_path* on a ``kiln.mesh.v1`` payload, in place,
    before the plate step moves it.  A payload whose triangles are not the
    file's own (simplified, or only a size card) keeps the record and plays
    nothing.  Never raises."""
    try:
        if not isinstance(payload, dict):
            return payload
        block = stage_block(file_path)
        if block is None:
            return payload
        payload["joints"] = block
        counts = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
        if payload.get("downgraded"):
            withhold(block, "the stage shows a size card, not the mesh")
        elif payload.get("decimated_from"):
            withhold(block, "the stage shows a simplified mesh, so the moving part's "
                            "triangles are not where the record says")
        elif counts.get("triangles") != block.get("total_triangles"):
            withhold(block, "the stage's mesh does not have the triangles the "
                            "record was made from")
    except Exception:  # noqa: BLE001 -- the stage draws the part either way
        logger.debug("joints not attached for %s", file_path, exc_info=True)
    return payload
