"""A mechanism note beside a file plays only when its check read every pair.

A note keeps the block Kiln's servers answered for the composed file.  Every
reader of a note (the local stage's payload, the hosted stage page, a copy
of the note kept with a design, the parts' runs) is given a block that plays
only when the check of whether its parts meet read every pair of parts at
every pose.  A block whose own record says otherwise is read back as what
the mechanism is, not playable, with the reason, and with nothing of the
plan it was made on.  And a compose whose answer does not play takes away
the note an earlier compose kept beside the same file.

The sweep records here are the shapes Kiln's servers answer with: the full
one and the warning one, with and without the list of unfinished pairs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import struct
from pathlib import Path

import pytest

from kiln import _pro_mechanism_bridge as bridge
from kiln import mechanism_stage
from kiln.assembly import Assembly, AssemblyPart, compose_assembly

FRAME = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]
UNREAD = [{"parts": ["frame", "crank"], "stretches": [[0.0, 360.0]], "unit": "deg"}]
CUT = [{"parts": ["frame", "crank"], "why": "time"}]


def _full(**over) -> dict:
    """The full sweep record: every pair, the gap held to, the verdict."""
    sweep = {"frames_only": False, "threshold_mm": 0.0, "pairs_total": 1, "pairs_read": 1, "pairs_apart": 0,
             "seconds": 1.5, "clashes": [], "unread": [], "pairs": [], "proven": True,
             "tightest": {"parts": ["frame", "crank"], "gap_mm": 0.21, "pose": 40.0, "through": "free"}}
    sweep.update(over)
    return sweep


def _warning(**over) -> dict:
    """The warning sweep record: no pair's gap, no list of unfinished pairs."""
    sweep = {"detail": False, "clashes": [], "unread": [], "tight_pairs": 0, "tightest": None, "pairs": [],
             "proven": True, "frames_only": False}
    sweep.update(over)
    return sweep


def _block(sweep: dict | None, *, clashes: list | None = None) -> dict:
    return {
        "kind": mechanism_stage.KIND, "playable": True, "why_not": None, "check": "cycle",
        "summary": "One turn of the crank moves 1 part; the closest come within 0.21 mm at 40.0°.",
        "headline": "Runs clean.", "driver": {"part": "crank", "interface": 0, "continuous": True,
                                              "period": 360.0, "unit": "deg", "range": [0.0, 360.0]},
        "poses": [0.0, 360.0], "moving_parts": ["crank"], "close": [], "slides": [], "limits": [],
        "parts": {"frame": {"spans": [[0, 1]], "moves": False, "frames": [FRAME, FRAME], "color": "#ede6d6"},
                  "crank": {"spans": [[1, 1]], "moves": True, "frames": [FRAME, FRAME]}},
        "clashes": clashes or [], "sweep": sweep,
    }


def _stl(path: Path, triangles: int = 2) -> None:
    tri = (0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 10.0, 0.0, 0.0, 0.0, 10.0, 0.0)
    path.write_bytes(b"\0" * 80 + struct.pack("<I", triangles) + struct.pack("<12fH", *tri, 0) * triangles)


def _kept(tmp_path: Path, block: dict) -> Path:
    """A composed file with *block* kept beside it as a note."""
    composed = tmp_path / "composed.stl"
    _stl(composed)
    assert mechanism_stage.record(str(composed), copy.deepcopy(block))
    return composed


def _every_reader(composed: Path) -> list[dict]:
    """The block as each reader of the note is given it."""
    note = Path(mechanism_stage.note_path_for(str(composed))).read_bytes()
    sha = hashlib.sha256(composed.read_bytes()).hexdigest()
    payload = {"kind": "kiln.mesh.v1", "counts": {"triangles": 2}}
    mechanism_stage.attach_to_payload(payload, str(composed))
    return [mechanism_stage.block_for(str(composed)), mechanism_stage.block_from_note(note, sha),
            json.loads(mechanism_stage.sidecar_for_mesh(str(composed))), payload["mechanism"]]


@pytest.mark.parametrize("sweep", [
    pytest.param(_full(unread=UNREAD, proven=False), id="full-record-ran-out"),
    pytest.param(_warning(unread=UNREAD, proven=False), id="warning-record-ran-out"),
    pytest.param(_warning(unread=UNREAD, proven=False, frames_only=True), id="quick-check-ran-out"),
    pytest.param(_full(unread=UNREAD, unfinished=CUT, proven=False), id="full-record-lists-the-pair"),
    pytest.param(_full(unfinished=[{"parts": ["frame", "crank"], "why": "not_read"}], proven=False),
                 id="a-pair-not-read-at-all"),
])
def test_a_kept_block_whose_check_did_not_read_every_pair_does_not_play(tmp_path, sweep):
    composed = _kept(tmp_path, _block(sweep))
    for shown in _every_reader(composed):
        assert shown["playable"] is False
        assert shown["why_not"] == mechanism_stage.UNCHECKED_WHY
        # What the mechanism is stays: its driver, which triangles are which
        # part and which part moves.
        assert shown["driver"]["part"] == "crank" and shown["moving_parts"] == ["crank"]
        assert shown["parts"] == {"frame": {"spans": [[0, 1]], "moves": False, "color": "#ede6d6"},
                                  "crank": {"spans": [[1, 1]], "moves": True}}
        # Nothing that plays, and nothing of the plan it was made on.
        for gone in ("poses", "sweep", "summary", "headline", "close", "slides", "limits"):
            assert gone not in shown, gone
    assert mechanism_stage.runs_for(str(composed)) is None


def test_the_parts_found_to_meet_are_still_named(tmp_path):
    met = [{"parts": ["frame", "crank"], "pose": 40.0, "point_mm": [1.0, 2.0, 3.0], "overlap_mm3": 0.53}]
    composed = _kept(tmp_path, _block(_full(unread=UNREAD, proven=False, clashes=met), clashes=met))
    for shown in _every_reader(composed):
        assert shown["playable"] is False and shown["clashes"] == [{"parts": ["frame", "crank"]}]


@pytest.mark.parametrize("sweep", [
    pytest.param(_full(), id="full-record-read-it-all"),
    pytest.param(_full(unfinished=[]), id="full-record-lists-none-unfinished"),
    pytest.param(_warning(), id="warning-record-read-it-all"),
    pytest.param(_warning(frames_only=True, proven=False), id="quick-check-read-it-all"),
    pytest.param(None, id="no-check-of-whether-parts-meet"),
])
def test_a_kept_block_whose_check_read_every_pair_plays_as_written(tmp_path, sweep):
    block = _block(sweep)
    composed = _kept(tmp_path, block)
    assert mechanism_stage.block_for(str(composed)) == block
    note = Path(mechanism_stage.note_path_for(str(composed))).read_bytes()
    assert mechanism_stage.block_from_note(note, hashlib.sha256(composed.read_bytes()).hexdigest()) == block
    assert mechanism_stage.runs_for(str(composed)) == [(0, 1), (1, 1)]


def test_a_stretch_left_unread_after_every_pair_was_read_still_plays(tmp_path):
    """Every pair read at every pose, one close stretch not settled: the
    record lists no unfinished pair, and the block plays with its caution."""
    block = _block(_full(unread=UNREAD, unfinished=[], proven=False))
    assert mechanism_stage.block_for(str(_kept(tmp_path, block))) == block


def test_a_check_held_to_a_gap_plays_with_its_own_caution(tmp_path):
    for sweep in (_full(threshold_mm=30.0, unread=UNREAD, proven=False),
                  _full(threshold_mm=30.0, unread=UNREAD, unfinished=CUT, proven=False)):
        block = _block(sweep)
        assert mechanism_stage.block_for(str(_kept(tmp_path, block))) == block


@pytest.fixture
def assembly(tmp_path):
    for name in ("frame", "crank"):
        _stl(tmp_path / f"{name}.stl", triangles=1)
    parts = [AssemblyPart(part_id=name, file_path=str(tmp_path / f"{name}.stl")) for name in ("frame", "crank")]
    faces = [{"part_a_id": "frame", "part_b_id": "crank", "joint_type": "clearance_fit", "clearance_mm": 0.4,
              "motion": {"kind": "hinge", "axis_point_mm": [0, 0, 0], "axis_direction": [0, 0, 1],
                         "range_min": 0, "range_max": 360, "continuous": True}}]
    return Assembly.from_dict({"assembly_id": "a", "name": "a",
                               "parts": [p.to_dict() for p in parts], "interfaces": faces,
                               "mechanism": {"driver": {"interface": 0, "continuous": True}, "couplings": []}})


def _served(monkeypatch, block: dict) -> None:
    import kiln.server as server

    def door(tool, **_kwargs):
        if tool != bridge.MECHANISM_TOOL:
            raise ConnectionRefusedError()
        return {"schema": "mechanism_answer/1", "mechanism": copy.deepcopy(block)}

    monkeypatch.setattr(bridge, "_here", lambda: False)
    monkeypatch.setattr(server, "_pro_api_call", door)


def test_a_compose_that_does_not_play_takes_away_the_note_kept_before(assembly, tmp_path, monkeypatch):
    composed = str(tmp_path / "composed.stl")
    _served(monkeypatch, _block(_full()))
    first = compose_assembly(assembly, composed)["mechanism"]
    assert first["playable"] is True and mechanism_stage.block_for(composed)["playable"] is True
    refused = {"kind": mechanism_stage.KIND, "playable": False, "why_not": "Not every pair was read.",
               "unfinished": "not_read", "check": "frames", "clashes": []}
    _served(monkeypatch, refused)
    again = compose_assembly(assembly, composed)["mechanism"]
    assert again["playable"] is False and again["says"] == "Not every pair was read." and again["note"] is None
    assert mechanism_stage.block_for(composed) is None
    assert not Path(mechanism_stage.note_path_for(composed)).exists()
