"""On a printer with one nozzle fixed on each side, a start takes each filament
from a unit that feeds the nozzle it prints from.

Covered, on each such model: a file for the left nozzle, the right one and
both, beside units that feed one nozzle, one each, both, or don't say which;
exactly what the printer is sent, and what is refused before anything is; a
resume and a queued job; and which nozzle a file says it prints from, Kiln's
own files included.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from kiln import server
from kiln.printers.bambu_nozzle_plan import LEFT, RIGHT, sides_by_filament, sides_of_file
from kiln.quoted_text import fence
from kiln.spool_sides import OTHER_NOZZLE_CODE
from tests import test_the_approved_spool_is_the_one_sent as doors
from tests._tool_slot_prints import plate
from tests.test_a_print_draws_from_the_side_it_prints_from import FEEDS_BOTH, FEEDS_LEFT, FEEDS_RIGHT, _printer
from tests.test_bambu_nozzle_size_by_side import _kilns_own
from tests.test_bambu_one_color_start_by_slot import _adapter, _own_state  # noqa: F401 -- fixture
from tests.test_bambu_right_side_start import _edit

WHITE, BLACK = doors.WHITE, doors.BLACK
NAME = "part.gcode.3mf"
RECORD = "Metadata/slice_info.config"
MODELS = {"bambu_h2d": "09400A000000001", "bambu_h2d_pro": "23900A000000001", "bambu_x2d": "20P00A000000001"}
#: The nozzles each file prints from, one for each of its filaments.
FILES = {"left": [LEFT], "right": [RIGHT], "both": [LEFT, RIGHT]}


def _unit(number: int, info: str | None) -> dict[str, Any]:
    unit = doors._unit(WHITE, BLACK, id=str(number), info=info or "")
    if info is None:
        del unit["info"]
    return unit


#: The units on the printer, white and black in each: AMS A, and AMS B where there are two.
WIRED = {
    "right": [_unit(0, FEEDS_RIGHT)],
    "left": [_unit(0, FEEDS_LEFT)],
    "one each": [_unit(0, FEEDS_RIGHT), _unit(1, FEEDS_LEFT)],
    "both": [_unit(0, FEEDS_BOTH)],
    "unsaid": [_unit(0, None)],
}


def _machine(model: str, wired: str, serial: str | None = None) -> Any:
    return _adapter(doors._report(*copy.deepcopy(WIRED[wired])), model=model, serial=serial or MODELS[model])


def _file(tmp_path: Path, prints: str) -> Path:
    return plate(tmp_path / NAME, [WHITE, BLACK][: len(FILES[prints])], sides=FILES[prints])


def _sent(adapter: Any) -> list[dict[str, Any]]:
    published = [json.loads(call.args[1]).get("print", {}) for call in adapter._mqtt_client.publish.call_args_list]
    return [said for said in published if said.get("command") == "project_file"]


def _start_of(mapping: list[int], **extra: Any) -> dict[str, Any]:
    """The whole start from those slots, but for what names the file and the message."""
    return {
        "command": "project_file", "param": "Metadata/plate_1.gcode", "subtask_name": "part.gcode", "bed_type": "auto",
        "timelapse": False, "bed_leveling": True, "flow_cali": False, "vibration_cali": False, "layer_inspect": False,
        "use_ams": True, "ams_mapping": mapping, "profile_id": "0", "project_id": "0", "subtask_id": "0", "task_id": "0",
        **extra,
    }


def _by_unit(*slots: tuple[int, int], check: int) -> dict[str, Any]:
    return {"ams_mapping2": [{"ams_id": unit, "slot_id": slot} for unit, slot in slots], "nozzle_offset_cali": check}


def _is(sent: dict[str, Any], start: dict[str, Any]) -> None:
    assert {k: v for k, v in sent.items() if k not in ("sequence_id", "url", "file", "md5")} == start


# ---------------------------------------------------------------------------
# A start that names its slots
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("prints, wired, mapping, extra", [
    ("right", "right", [0], _by_unit((0, 0), check=0)),
    ("right", "one each", [1], _by_unit((0, 1), check=0)),
    ("both", "one each", [4, 1], _by_unit((1, 0), (0, 1), check=2)),
], ids=lambda value: value if isinstance(value, str) else None)
def test_a_print_from_the_right_nozzle_names_the_unit_each_filament_comes_from(
    tmp_path, model, prints, wired, mapping, extra,
):
    adapter = _machine(model, wired)
    path = _file(tmp_path, prints)
    result = adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=mapping)
    assert result.success, result.message
    [sent] = _sent(adapter)
    _is(sent, _start_of(mapping, **extra))


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("prints, wired, mapping, nozzle, slot, feeds, way", [
    ("right", "left", [0], "right", "A1", "left", "No AMS on this printer feeds the right nozzle."),
    ("right", "one each", [4], "right", "B1", "left", "Name slot A1 or slot A2, then start it again."),
    ("left", "right", [0], "left", "A1", "right", "No AMS on this printer feeds the left nozzle."),
    ("left", "one each", [1], "left", "A2", "right", "Name slot B1 or slot B2, then start it again."),
    ("both", "right", [0, 1], "left", "A1", "right", "No AMS on this printer feeds the left nozzle."),
    ("both", "left", [0, 1], "right", "A2", "left", "No AMS on this printer feeds the right nozzle."),
    ("both", "one each", [0, 5], "left", "A1", "right", "Name slot B1 or slot B2, then start it again."),
    ("both", "one each", [4, 5], "right", "B2", "left", "Name slot A1 or slot A2, then start it again."),
], ids=lambda value: value if isinstance(value, str) and len(value) < 9 else None)
def test_a_slot_that_feeds_the_other_nozzle_is_refused_before_anything_is_sent(
    tmp_path, model, prints, wired, mapping, nozzle, slot, feeds, way,
):
    adapter = _machine(model, wired)
    path = _file(tmp_path, prints)
    result = adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=mapping)
    assert (result.success, result.refused_before_send, result.code) == (False, True, OTHER_NOZZLE_CODE), result.message
    assert not adapter._mqtt_client.publish.called
    assert result.message.startswith(
        f"Kiln did not start {fence(NAME)}: it prints from the {nozzle} nozzle, and slot {slot} feeds the {feeds} one. "
        f"Nothing was sent to the printer. {way}"
    ), result.message


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("prints, wired, mapping", [
    ("left", "left", [0]), ("left", "one each", [4]), ("left", "both", [0]), ("left", "unsaid", [0]),
    ("right", "both", [0]), ("right", "unsaid", [0]), ("both", "both", [0, 1]), ("both", "unsaid", [0, 1]),
], ids=lambda value: value if isinstance(value, str) else None)
def test_a_print_from_the_left_nozzle_and_a_unit_that_says_no_side_are_started_as_on_any_printer(
    tmp_path, model, prints, wired, mapping,
):
    adapter = _machine(model, wired)
    path = _file(tmp_path, prints)
    result = adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=mapping)
    assert result.success, result.message
    [sent] = _sent(adapter)
    _is(sent, _start_of(mapping))


def test_a_printer_with_one_nozzle_is_started_as_it_was(tmp_path):
    for wired in WIRED:
        adapter = _machine("bambu_x1c", wired, "00M00A000000001")
        assert not any("feeds_nozzle" in unit for unit in adapter.get_ams_status()["units"])
        path = _file(tmp_path, "both")
        assert adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=[0, 1]).success
        [sent] = _sent(adapter)
        _is(sent, _start_of([0, 1]))


def test_a_spool_in_a_single_slot_unit_is_named_by_that_unit(tmp_path):
    adapter = _adapter(
        doors._report(doors._unit(WHITE, id="128", info="1004")), model="bambu_x2d", serial=MODELS["bambu_x2d"],
    )
    path = _file(tmp_path, "right")
    assert adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=[128]).success
    [sent] = _sent(adapter)
    _is(sent, _start_of([128], **_by_unit((128, 0), check=0)))


# ---------------------------------------------------------------------------
# A start that names none
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("prints, wired, mapping", [
    ("right", "one each", [0]), ("left", "one each", [4]), ("right", "right", [0]), ("left", "left", [0]),
    ("right", "both", [0]), ("left", "unsaid", [0]), ("right", "left", None), ("left", "right", None),
], ids=lambda value: value if isinstance(value, str) else None)
def test_a_resume_draws_from_the_first_spool_on_its_own_side(tmp_path, model, prints, wired, mapping):
    adapter = _machine(model, wired)
    path = _file(tmp_path, prints)
    result = adapter._start_print_impl(path.name, local_file_path=str(path), resume_from_paused=True)
    assert [sent["ams_mapping"] for sent in _sent(adapter)] == ([mapping] if mapping else []), result.message
    assert result.success is (mapping is not None)
    if mapping is None:
        assert result.refused_before_send and result.code == OTHER_NOZZLE_CODE


@pytest.mark.parametrize("model", MODELS)
def test_a_resume_of_a_file_kiln_has_no_copy_of_draws_from_the_first_spool(model):
    adapter = _machine(model, "one each")
    assert adapter._start_print_impl(NAME, resume_from_paused=True).success
    [sent] = _sent(adapter)
    _is(sent, _start_of([0]))


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("prints, waits_on, mapping", [("right", 0, [0]), ("left", 1, [4])], ids=["right", "left"])
def test_a_queued_job_waits_until_a_spool_is_on_its_side(monkeypatch, tmp_path, model, prints, waits_on, mapping):
    from tests._approval_bench import reset

    units = copy.deepcopy(WIRED["one each"])
    units[waits_on]["tray"] = []
    monkeypatch.setitem(doors.PRINTERS, model, _printer(*units, model=model, serial=MODELS[model]))
    here = doors._Bench(monkeypatch, tmp_path, model)
    try:
        path = _file(tmp_path, prints)
        doors._window(here)
        here.shop.upload(str(path))
        added = here.shop.call(
            "submit_job", file_name=path.name, printer_name=here.printer, preview_token=here.shop.token(str(path)),
        )
        assert added["waiting"]["code"] == OTHER_NOZZLE_CODE, added
        assert f"This print comes out of the {prints} nozzle" in added["message"]
        here.run_the_queue()
        assert here.sent == []
        here.adapter._last_status["ams"]["ams"][waits_on]["tray"] = copy.deepcopy(WIRED["one each"][waits_on]["tray"])
        here.run_the_queue()
        assert here.sent == [mapping], server._get_queue().get_job(added["job_id"]).error
    finally:
        reset()


# ---------------------------------------------------------------------------
# Which nozzle a file prints from
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", MODELS)
def test_kilns_own_file_prints_from_the_left_nozzle_and_says_so(tmp_path, model):
    adapter = _machine(model, "one each")
    path = _kilns_own(adapter, tmp_path)
    assert (sides_of_file(str(path), 1), sides_by_filament(str(path), 1)) == ({LEFT}, {0: LEFT})
    refused = adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=[0])
    assert refused.code == OTHER_NOZZLE_CODE and not _sent(adapter), refused.message
    assert adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=[4]).success


@pytest.mark.parametrize("line, side", [
    ("M104 S220 T1 ; rise temp in advance", LEFT), ("M104 S250 T0 ; rise temp in advance", RIGHT),
    ("G151 P1 M ; plug the heat nozzle", LEFT), ("G151 P0 M ; plug the heat nozzle", RIGHT),
])
def test_the_nozzle_a_start_routine_gets_ready_first_is_the_one_a_one_filament_file_prints_from(tmp_path, line, side):
    path = plate(tmp_path / NAME, [WHITE])
    assert sides_of_file(str(path), 1) == frozenset()
    _edit(path, "Metadata/plate_1.gcode", lambda text: text.replace("G28\n", f"  {line}\nG28\n", 1))
    assert sides_of_file(str(path), 1) == {side}


@pytest.mark.parametrize("change, sides", [
    # The nozzle the record gives a filament, whatever the file lists for it.
    (lambda text: text.replace('"filament_maps" value="1 2"', '"filament_maps" value="1 1"'), {0: LEFT, 1: RIGHT}),
    # A filament that prints from either nozzle.
    (lambda text: text.replace('group_id="0"', 'group_id="0,1"').replace('group_id="1"', 'group_id="0,1"'), {}),
    # A list that leaves out a side the file prints from.
    (lambda text: text.replace(' group_id="0"', "").replace(' group_id="1"', "").replace('value="1 2"', 'value="1 1"'), {}),
], ids=["by its nozzle", "either nozzle", "a side left out"])
def test_a_filament_is_held_to_a_side_only_where_the_file_settles_it(tmp_path, change, sides):
    path = _file(tmp_path, "both")
    _edit(path, RECORD, change)
    assert (sides_of_file(str(path), 1), sides_by_filament(str(path), 1)) == ({LEFT, RIGHT}, sides)
    adapter = _machine("bambu_h2d", "right")
    result = adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=[0, 1])
    assert result.success is (not sides), result.message
