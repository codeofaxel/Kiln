"""A file made again plays what this make's record states, not what an earlier one did.

Compose keeps how a design moves in notes beside the file it writes, bound to
the file's bytes.  The same parts composed again into the same file write the
same bytes, so a note an earlier record's statement wrote would still be read
as this file's.  A record that states otherwise takes that note back; a note
written any other way stays unless the record joins the same parts without
motion.  These tests run with no kiln-pro and Kiln's servers offline, except
where a mechanism's answer is stood in for.
"""

from __future__ import annotations

import pytest
import trimesh

from kiln import joint_stage, mechanism_stage
from kiln.assembly import Assembly, AssemblyPart, JointMotion, MatingInterface, Mechanism, compose_assembly

PLAYS = {"kind": mechanism_stage.KIND, "playable": True, "summary": "It moves 1 part.", "check": "cycle",
         "parts": {"base": {"moves": False}, "lid": {"moves": True}}}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_kiln_pro(name, *args, **kwargs):
        if name.startswith("kiln_pro"):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_kiln_pro)

    def call(_tool, **_kwargs):
        raise ConnectionError("offline")

    import kiln.server

    monkeypatch.setattr(kiln.server, "_pro_api_call", call)


@pytest.fixture()
def mechanism_answer(monkeypatch):
    """What the servers answer when a mechanism is played: the test's."""
    import kiln._pro_mechanism_bridge as bridge

    state = {"block": dict(PLAYS)}
    monkeypatch.setattr(bridge, "play", lambda *_a, **_k: (state["block"], None if state["block"] else "offline"))
    return state


def _record(tmp_path, *, joint="hinge", mechanism=False, hinge_to=90.0) -> Assembly:
    for name in ("base", "lid"):
        trimesh.creation.box(extents=(10, 10, 10)).export(tmp_path / f"{name}.stl")
    asm = Assembly(assembly_id="demo", name="demo")
    asm.parts.append(AssemblyPart(part_id="base", file_path=str(tmp_path / "base.stl")))
    asm.parts.append(AssemblyPart(part_id="lid", file_path=str(tmp_path / "lid.stl"), position_mm=(10.4, 0.0, 0.0)))
    if joint == "hinge":
        motion = JointMotion(kind="hinge", axis_point_mm=(10.2, 0.0, 5.0), axis_direction=(0.0, 1.0, 0.0),
                             range_min=0.0, range_max=hinge_to)
        asm.interfaces.append(MatingInterface("base", "lid", "clearance_fit", motion=motion))
    elif joint == "glued":
        asm.interfaces.append(MatingInterface("base", "lid", "glued"))
    if mechanism:
        asm.mechanism = Mechanism(driver=0, driver_range=(0.0, hinge_to))
    return asm


def _joints_play(out: str) -> bool:
    return joint_stage.stage_block(out) is not None


class TestAJointsNoteARecordWrote:
    def test_the_joint_glued_in_the_next_make_no_longer_plays(self, tmp_path):
        out = str(tmp_path / "out.stl")
        compose_assembly(_record(tmp_path), out)
        assert _joints_play(out)

        compose_assembly(_record(tmp_path, joint="glued"), out)

        assert not _joints_play(out)
        assert joint_stage.sidecar_for_mesh(out) is None

    def test_the_joint_left_out_of_the_next_record_no_longer_plays(self, tmp_path):
        out = str(tmp_path / "out.stl")
        compose_assembly(_record(tmp_path), out)

        compose_assembly(_record(tmp_path, joint=None), out)

        assert not _joints_play(out)

    def test_the_same_record_made_again_still_plays(self, tmp_path):
        out = str(tmp_path / "out.stl")
        compose_assembly(_record(tmp_path), out)

        compose_assembly(_record(tmp_path), out)

        assert _joints_play(out)


class TestAMechanismNoteARecordWrote:
    def test_the_mechanism_left_out_of_the_next_record_no_longer_plays(self, tmp_path, mechanism_answer):
        out = str(tmp_path / "out.stl")
        compose_assembly(_record(tmp_path, mechanism=True), out)
        assert mechanism_stage.block_for(out)

        compose_assembly(_record(tmp_path), out)

        assert mechanism_stage.block_for(out) is None
        assert mechanism_stage.sidecar_for_mesh(out) is None

    def test_a_changed_mechanism_with_no_answer_does_not_play_the_earlier_one(self, tmp_path, mechanism_answer):
        out = str(tmp_path / "out.stl")
        compose_assembly(_record(tmp_path, mechanism=True), out)
        mechanism_answer["block"] = None

        compose_assembly(_record(tmp_path, mechanism=True, hinge_to=45.0), out)

        assert mechanism_stage.block_for(out) is None

    def test_the_same_mechanism_with_no_answer_keeps_its_note(self, tmp_path, mechanism_answer):
        out = str(tmp_path / "out.stl")
        compose_assembly(_record(tmp_path, mechanism=True), out)
        mechanism_answer["block"] = None

        compose_assembly(_record(tmp_path, mechanism=True), out)

        assert mechanism_stage.block_for(out)


class TestANoteWrittenAnyOtherWay:
    """A note beside the file that no record's statement wrote (what a make
    kept through :func:`kiln._pro_goal_bridge._keep_motion_note`)."""

    def _kept_by_a_make(self, tmp_path, out: str, note: dict) -> None:
        from kiln._pro_goal_bridge import _keep_motion_note

        compose_assembly(_record(tmp_path, joint=None), out)
        assert _keep_motion_note(out, note)

    def _joints(self, tmp_path, out: str) -> dict:
        compose_assembly(_record(tmp_path), out)
        import json

        with open(joint_stage.note_path_for(out), encoding="utf-8") as fh:
            body = json.load(fh)
        return {"joints": body["joints"], "total_triangles": body["total_triangles"]}

    def test_a_make_that_says_nothing_leaves_the_joints_playing(self, tmp_path):
        out = str(tmp_path / "out.stl")
        self._kept_by_a_make(tmp_path, out, self._joints(tmp_path, out))

        compose_assembly(_record(tmp_path, joint=None), out)

        assert _joints_play(out)

    def test_a_make_that_glues_the_pair_takes_the_joints_back(self, tmp_path):
        out = str(tmp_path / "out.stl")
        self._kept_by_a_make(tmp_path, out, self._joints(tmp_path, out))

        compose_assembly(_record(tmp_path, joint="glued"), out)

        assert not _joints_play(out)

    def test_a_make_that_says_nothing_leaves_the_mechanism_playing(self, tmp_path):
        out = str(tmp_path / "out.stl")
        self._kept_by_a_make(tmp_path, out, dict(PLAYS))

        compose_assembly(_record(tmp_path, joint=None), out)

        assert mechanism_stage.block_for(out)

    def test_a_make_that_glues_a_moving_part_takes_the_mechanism_back(self, tmp_path):
        out = str(tmp_path / "out.stl")
        self._kept_by_a_make(tmp_path, out, dict(PLAYS))

        compose_assembly(_record(tmp_path, joint="glued"), out)

        assert mechanism_stage.block_for(out) is None


def test_a_whole_answer_that_arrives_after_the_file_was_made_again_is_not_kept(tmp_path, monkeypatch):
    """A mechanism's whole answer is asked for in the background.  When it
    arrives after the same parts were composed again into the same file
    with the mechanism left out, it is not written beside that file."""
    import threading

    import kiln._pro_mechanism_bridge as bridge

    release, done = threading.Event(), threading.Event()

    def play(*_a, check=None, **_k):
        if check == "frames":
            return {**PLAYS, "check": "frames"}, None
        release.wait(10)
        try:
            return dict(PLAYS), None
        finally:
            threading.Timer(0.2, done.set).start()

    monkeypatch.setattr(bridge, "play", play)
    out = str(tmp_path / "out.stl")
    compose_assembly(_record(tmp_path, mechanism=True), out)
    assert mechanism_stage.block_for(out)

    monkeypatch.setattr(bridge, "play", lambda *_a, **_k: (None, "offline"))
    compose_assembly(_record(tmp_path), out)
    assert mechanism_stage.block_for(out) is None
    release.set()
    assert done.wait(10)

    assert mechanism_stage.block_for(out) is None
