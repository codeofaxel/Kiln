"""The 3D stage moves only a joint Kiln checked.

A joints note can hold a joint with no sweep beside one with a sweep.  Every
door that builds the stage block from the note (the block beside a file, the
block from a kept note's bytes, the copy sent beside a served file, and the
payload the inline panel draws) marks the joint with no sweep as not playable
and says why, while the swept joint still plays and a gear keeps its own
reason.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from kiln import joint_stage

_TOTAL = 24


def _joint(part_b: str, kind: str, first: int, *, sweep: dict | None, why: str | None) -> dict:
    span = [0.0, 360.0] if kind == "gear" else [0.0, 90.0]
    return {
        "part_a": "frame",
        "part_b": part_b,
        "motion": {
            "kind": kind,
            "axis_point_mm": [0.0, 0.0, 0.0],
            "axis_direction": [1.0, 0.0, 0.0],
            "range": span,
            "unit": "deg",
            "swing_axis": None,
        },
        "moving": {"spans": [[first, 6]], "parts": [part_b]},
        "sweep": sweep,
        "sweep_why_not": why,
    }


_SWEEP = {
    "summary": "Turns freely through its whole range.",
    "free_range": [0.0, 90.0],
    "profile": [[0.0, 0.4, False], [90.0, 0.4, False]],
}


def _noted_file(tmp_path: Path) -> Path:
    path = tmp_path / "pair.stl"
    path.write_bytes(b"the bytes the note is bound to")
    joints = [
        _joint("lid", "hinge", 0, sweep=_SWEEP, why=None),
        _joint("flap", "hinge", 6, sweep=None, why="Kiln's servers gave no sweep for it"),
        _joint("tab", "slider", 12, sweep=None, why=None),
        _joint("cog", "gear", 18, sweep=None, why="a gear turns together with its mate"),
    ]
    joints[2]["motion"]["unit"] = "mm"
    assert joint_stage.record(str(path), joints, total_triangles=_TOTAL) is not None
    return path


def _by_part(block: dict) -> dict[str, dict]:
    return {joint["part_b"]: joint for joint in block["joints"]}


def _assert_only_checked_play(block: dict) -> None:
    joints = _by_part(block)
    assert joints["lid"]["playable"] is True
    assert joints["lid"]["why_not"] is None
    for part in ("flap", "tab"):
        assert joints[part]["playable"] is False, part
        assert isinstance(joints[part]["why_not"], str) and joints[part]["why_not"].strip(), part
    assert joints["cog"]["playable"] is False
    assert joints["cog"]["why_not"] == joint_stage.GEAR_NOT_PLAYED


def test_the_block_beside_the_file_plays_only_the_swept_joint(tmp_path):
    block = joint_stage.stage_block(str(_noted_file(tmp_path)))

    assert block is not None
    _assert_only_checked_play(block)


def test_a_kept_notes_bytes_play_only_the_swept_joint(tmp_path):
    path = _noted_file(tmp_path)
    raw = Path(joint_stage.note_path_for(str(path))).read_bytes()
    sha = hashlib.sha256(path.read_bytes()).hexdigest()

    block = joint_stage.block_from_note(raw, sha)

    assert block is not None
    _assert_only_checked_play(block)


def test_the_served_copy_and_the_panel_play_only_the_swept_joint(tmp_path):
    path = _noted_file(tmp_path)

    sent = json.loads(joint_stage.sidecar_for_mesh(str(path)))
    _assert_only_checked_play(sent)

    payload = joint_stage.attach_to_payload({"counts": {"triangles": _TOTAL}}, str(path))
    _assert_only_checked_play(payload["joints"])
