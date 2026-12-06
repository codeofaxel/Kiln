"""A note beside a file that does not play does not count as the file moving.

When a file with separate parts joins a goal, Kiln asks its servers to work
out how it moves unless something already plays beside it.  "Plays" is read
through the notes' own readers: a mechanism note whose block does not play
(held back, or kept from a check that did not read every pair) and a joints
note whose joints are all gears are not motion that plays, so the file is
still read.  A note that plays is left as it is.

Walked with kiln-pro removed from the import system and Kiln's servers
stood in for, as a plain install meets it.
"""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

trimesh = pytest.importorskip("trimesh")

import kiln.server as srv  # noqa: E402
from kiln import import_motion, joint_stage, mechanism_stage, served_makes  # noqa: E402
from kiln.account_plan import LicenseTier  # noqa: E402
from kiln.front_door import join_goal  # noqa: E402
from tests.test_imported_parts_move_on_a_plain_install import (  # noqa: E402
    _NOTE,
    _answer,
    _downloaded,
    _Servers,
)

FRAME = [0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0]


@pytest.fixture(autouse=True)
def plain_install_on_free(monkeypatch):
    """No kiln-pro, a Free account, and no choice made about sending copies."""
    from kiln.persistence import get_db

    for name in [n for n in sys.modules if n == "kiln_pro" or n.startswith("kiln_pro.")]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    monkeypatch.setattr("kiln.account_plan.get_tier", lambda: LicenseTier.FREE)
    db = get_db()
    for key in (import_motion.SETTING_KEY, import_motion.TOLD_SENT_KEY, import_motion.TOLD_OFF_KEY):
        db.set_setting(key, "")


@pytest.fixture
def servers(monkeypatch):
    s = _Servers(_answer())
    monkeypatch.setattr(srv, "_served_bearer", lambda: ("bearer", None))
    monkeypatch.setattr(srv, "_pro_api_call", s.call)
    monkeypatch.setattr(served_makes, "_upload", s.upload)
    return s


def _mechanism(**over) -> dict:
    count = 12  # each cube of a download is twelve triangles
    block = {"kind": mechanism_stage.KIND, "playable": True, "why_not": None, "check": "cycle",
             "summary": "One turn moves 2 parts.", "poses": [0.0, 360.0], "moving_parts": ["b", "c"],
             "driver": {"part": "b"}, "clashes": [],
             "parts": {name: {"spans": [[n * count, count]], "moves": name != "a", "frames": [FRAME, FRAME]}
                       for n, name in enumerate("abc")},
             "sweep": {"detail": False, "clashes": [], "unread": [], "proven": True, "frames_only": False}}
    block.update(over)
    return block


def _held_back(path: str) -> None:
    mechanism_stage.record(path, _mechanism(playable=False, why_not="the stage shows a size card"))


def _kept_from_a_check_that_ran_out(path: str) -> None:
    unread = [{"parts": ["a", "b"], "stretches": [[0.0, 360.0]], "unit": "deg"}]
    mechanism_stage.record(path, _mechanism(sweep={"detail": False, "clashes": [], "unread": unread,
                                                   "proven": False, "frames_only": False}))


def _gears_only(path: str) -> None:
    gear = {"part_a": "a", "part_b": "b", "motion": {"kind": "gear"}, "moving": None, "sweep": None,
            "sweep_why_not": None}
    joint_stage.record(path, [gear], total_triangles=36)


@pytest.mark.parametrize("lay", [_held_back, _kept_from_a_check_that_ran_out, _gears_only])
def test_a_note_that_does_not_play_does_not_stop_the_file_being_read(servers, tmp_path, lay):
    path = _downloaded(tmp_path, "gearbox.stl", pieces=3)
    lay(path)
    assert mechanism_stage.block_for(path) is not None or joint_stage.stage_block(path) is not None
    env = {"success": True, "local_path": path}
    join_goal("", env, path)
    assert servers.uploads == [path]
    assert env["motion"]["plays"] is True
    assert mechanism_stage.block_for(path) == _NOTE


def test_a_note_that_plays_is_left_as_it_is(servers, tmp_path):
    path = _downloaded(tmp_path, "gearbox.stl", pieces=3)
    playing = _mechanism()
    mechanism_stage.record(path, copy.deepcopy(playing))
    env = {"success": True, "local_path": path}
    join_goal("", env, path)
    assert servers.uploads == []
    assert mechanism_stage.block_for(path) == playing


def test_the_downloads_hold_the_triangles_the_notes_name(tmp_path):
    """The notes above name three runs of twelve triangles: the download's."""
    path = Path(_downloaded(tmp_path, "gearbox.stl", pieces=3))
    assert len(trimesh.load(str(path), force="mesh").faces) == 36
