"""A sliced plate is kept for its yes: one copy, one id, one use."""

from __future__ import annotations

import os
import time
from dataclasses import replace

import pytest

from kiln import waiting_plate
from kiln.resume_provenance import file_sha256

SLICED_PLATE = {
    "kind": "ams_3p", "sha256": "ef" * 32, "plate": 1,
    "slots": [[132, "FF8800", "PLA", "slot 1"], [134, None, "PLA", "slot 3"]], "first_here": False,
}


@pytest.fixture(autouse=True)
def _own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    yield
    waiting_plate._reset_for_tests()


def _id(**changed):
    facts = {"file_sha256": "ab" * 32, "picture_sha256": "cd" * 32, "printer_name": "Bench P3C", "sliced_plate": SLICED_PLATE}
    return waiting_plate.plate_id(**{**facts, **changed})


def _plate(tmp_path, *, model="ab" * 32, text="sliced", **more):
    made = tmp_path / "part.gcode.3mf"
    made.write_text(text)
    path = waiting_plate.copy_of(str(made))
    return waiting_plate.WaitingPlate(**{
        "id": "1" * 64, "path": path, "binding": {"sha256": file_sha256(path), "plate": 1, "slots": []},
        "mapping": [132, 134], "picture_sha256": "cd" * 32, "model_sha256": model, "printer_name": "garage",
        "choices": {}, "name": "part", "ask": {"id": "pa_1"}, "ends_at": time.time() + 600, **more,
    })


def test_the_id_is_the_one_kilns_servers_work_out():
    assert _id() == "3bdbdda5ffd6934b3cbaa857a3f8a72f290b883a38e8c12ec5c89ffc021c9efd"
    assert _id(sliced_plate={**SLICED_PLATE, "id": "anything"}) == _id()


@pytest.mark.parametrize("changed", [
    {"file_sha256": "ac" * 32}, {"picture_sha256": "ce" * 32}, {"printer_name": "another"},
    {"sliced_plate": {**SLICED_PLATE, "sha256": "ee" * 32}},
    {"sliced_plate": {**SLICED_PLATE, "slots": [[132, "00FF00", "PLA", "slot 1"], SLICED_PLATE["slots"][1]]}},
])
def test_anything_the_person_was_shown_changes_the_id(changed):
    assert _id(**changed) != _id()


def test_a_kept_plate_is_a_copy_that_starts_one_print(tmp_path):
    plate = _plate(tmp_path)
    waiting_plate.keep(plate)
    (tmp_path / "part.gcode.3mf").unlink()
    assert plate.intact() and os.path.basename(plate.path) == "part.gcode.3mf"
    assert waiting_plate.waiting("ab" * 32, " Garage ") is plate
    assert waiting_plate.take(plate) is True
    assert waiting_plate.take(plate) is False
    assert waiting_plate.waiting("ab" * 32, "garage") is None


def test_a_replaced_file_is_not_the_one_shown(tmp_path):
    plate = _plate(tmp_path)
    with open(plate.path, "a") as fh:
        fh.write("more")
    assert plate.intact() is False
    os.unlink(plate.path)
    assert plate.intact() is False


def test_another_plate_of_the_same_print_takes_its_place(tmp_path):
    first, second = _plate(tmp_path), _plate(tmp_path, text="sliced again", id="2" * 64)
    waiting_plate.keep(first)
    waiting_plate.keep(second)
    assert waiting_plate.take(first) is False and not os.path.exists(first.path)
    assert waiting_plate.waiting("ab" * 32, "garage") is second


def test_a_plate_that_ran_out_is_gone(tmp_path):
    plate = _plate(tmp_path, ends_at=time.time() - 1)
    waiting_plate.keep(plate)
    assert waiting_plate.waiting("ab" * 32, "garage") is None and not os.path.exists(plate.path)


def test_a_dropped_plate_leaves_no_file_and_only_a_few_are_kept(tmp_path):
    plates = [_plate(tmp_path, model=f"{n:02d}" * 32) for n in range(waiting_plate.MOST_KEPT + 1)]
    for plate in plates:
        waiting_plate.keep(plate)
    assert not os.path.exists(plates[0].path) and os.path.exists(plates[1].path)
    waiting_plate.drop(plates[1])
    assert not os.path.exists(plates[1].path)
    assert waiting_plate.waiting(plates[1].model_sha256, "garage") is None


@pytest.mark.parametrize("sign", ["the server says so", "a folder for each request"])
def test_a_server_for_many_people_keeps_no_plate_and_hands_none_out(tmp_path, monkeypatch, sign):
    from kiln.output_paths import REQUEST_OUTPUT_ROOT

    before, late = _plate(tmp_path), _plate(tmp_path, model="ba" * 32)
    waiting_plate.keep(before)
    token = None
    if sign == "the server says so":
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
    else:
        token = REQUEST_OUTPUT_ROOT.set(str(tmp_path / "one-request"))
    try:
        assert waiting_plate.keep(late) is False and not os.path.exists(late.path)
        assert waiting_plate.take(late) is False and waiting_plate.waiting(late.model_sha256, "garage") is None
        assert waiting_plate.take(before) is False and waiting_plate.waiting(before.model_sha256, "garage") is None
    finally:
        if token is not None:
            REQUEST_OUTPUT_ROOT.reset(token)


def test_only_kilns_own_copies_are_ever_deleted(tmp_path):
    mine = tmp_path / "mine.gcode.3mf"
    mine.write_text("mine")
    waiting_plate.remove(str(mine))
    assert mine.exists()
    waiting_plate.drop(replace(_plate(tmp_path), path=str(mine)))
    assert mine.exists()
