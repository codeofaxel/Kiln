"""Starting a print from the right side of a printer that keeps a rack of hotends there.

The printer is asked which hotend each filament prints from.  Covered: what a
sliced file says of its filaments, and that a file saying two things says
nothing; the question; that an answer which doesn't fit the file or the
printer is not used; the start itself; that it is made only on a person's yes
to that plate, its spools and its hotends, with the printer asked again; and
that a print from the left side, and every other printer, asks nothing.
"""

from __future__ import annotations

import copy
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from kiln import print_signoff, resume_provenance, server
from kiln.printers import print_gate
from kiln.printers.bambu_nozzle_plan import (
    HOTEND_CODE,
    LEFT,
    RIGHT,
    PrintedFilament,
    filaments_of_file,
    fitted_hotends,
    missing_nozzle,
    nozzles_answered,
    question,
)
from kiln.several_filaments import APPROVAL_CODE, PRINTER_HOLD_CODE
from kiln.spool_sides import OTHER_NOZZLE_CODE
from tests._h2c_report import ASK, FEEDS_BOTH, FEEDS_LEFT, FEEDS_RIGHT, Rack, report
from tests._tool_slot_prints import BLACK, RED, WHITE, plate
from tests.test_bambu_one_color_start_by_slot import _adapter

NAME = "part.gcode.3mf"
SLICE_INFO, ORDER = "Metadata/slice_info.config", "Metadata/filament_sequence.json"
GCODE = "Metadata/plate_1.gcode"
#: A start's list of nozzles is this long, with -1 for a filament the print doesn't use.
LONG = 32


@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    print_signoff._reset_for_tests()


def _right(tmp_path: Path) -> Path:
    """One filament, from the right."""
    return plate(tmp_path / NAME, [RED], sides=[RIGHT], groups=[1])


def _both(tmp_path: Path) -> Path:
    """Black from the left, red from the right."""
    return plate(tmp_path / NAME, [BLACK, RED], sides=[LEFT, RIGHT], groups=[0, 1])


def _rewritten(path: Path, member: str, old: str, new: str) -> Path:
    """The archive with *old* said as *new* in one of its files; with no *new*, without that file."""
    with zipfile.ZipFile(path) as zf:
        held = {name: zf.read(name) for name in zf.namelist()}
    assert old in held[member].decode()
    if new:
        held[member] = held[member].decode().replace(old, new).encode()
    else:
        del held[member]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in held.items():
            zf.writestr(name, body)
    return path


def _listed(*places: int) -> list[int]:
    return [*places, *[-1] * (LONG - len(places))]


# ---------------------------------------------------------------------------
# What the file says
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sides, groups, used", [
    ([RIGHT], [1], None), ([LEFT, RIGHT], [0, 1], None), ([RIGHT, RIGHT], [2, 1], None),
    ([RIGHT, RIGHT, LEFT], [1, 1, 0], None), ([LEFT, RIGHT, RIGHT], [0, 2, 1], [2]),
], ids=str)
def test_a_file_says_the_nozzle_of_each_filament(tmp_path, sides, groups, used):
    path = plate(tmp_path / NAME, [RED, BLACK, WHITE][: len(sides)], sides=sides, groups=groups, used=used)
    printed = used or list(range(len(sides)))
    assert filaments_of_file(str(path), 1) == {
        i: PrintedFilament(sides[i], groups[i], 0.4, "Standard", first) for first, i in enumerate(printed)
    }


@pytest.mark.parametrize("member, old, new", [
    (ORDER, "sequence", ""),
    (ORDER, "[1, 2]", "[1]"),
    (ORDER, "[1, 2]", "[1, 3]"),
    (ORDER, "sequence", "filament_sequence"),
    (SLICE_INFO, ' group_id="1"', ""),
    (SLICE_INFO, ' group_id="1"', ' group_id="0"'),
    (SLICE_INFO, 'nozzle_diameter="0.40"', 'nozzle_diameter="0.60"'),
    (SLICE_INFO, '<nozzle id="1" extruder_id="2"', '<nozzle id="1" extruder_id="1"'),
    (SLICE_INFO, '<nozzle id="1" extruder_id="2" nozzle_diameter="0.4"', '<nozzle id="1" extruder_id="2" nozzle_diameter="0.6"'),
    (SLICE_INFO, 'nozzle_diameter="0.4" volume_type="Standard"', 'nozzle_diameter="0.4" volume_type="High Flow"'),
    (SLICE_INFO, 'value="1 2"', 'value="1 0"'),
    (SLICE_INFO, '<filament id="2"', '<filament id="3"'),
    (SLICE_INFO, "<filament id", '<metadata key="enable_filament_dynamic_map" value="true"/><filament id'),
    (SLICE_INFO, 'nozzle_diameter="0.40" volume_type="Standard"', 'nozzle_diameter="0.40"'),
    (SLICE_INFO, '<filament id="2"',
     '<nozzle id="5" extruder_id="2" nozzle_diameter="0.4" volume_type="Standard"/>'
     '<filament id="2" group_id="5" nozzle_diameter="0.40" volume_type="Standard"/><filament id="2"'),
    (GCODE, "; nozzle_diameter = 0.4", "; nozzle_diameter = 0.4,0.6"),
], ids=str)
def test_a_file_that_says_two_things_says_nothing(tmp_path, member, old, new):
    assert filaments_of_file(str(_both(tmp_path)), 1)
    assert filaments_of_file(str(_rewritten(tmp_path / NAME, member, old, new)), 1) == {}


def test_a_file_that_lists_no_nozzles_says_it_by_its_filaments(tmp_path):
    """The groups still have to be one side's each."""
    path = _both(tmp_path)
    with zipfile.ZipFile(path) as zf:
        record = zf.read(SLICE_INFO).decode()
    listed = record[record.index("<nozzle"):record.index("</plate>")]
    whole = filaments_of_file(str(path), 1)
    assert whole and filaments_of_file(str(_rewritten(path, SLICE_INFO, listed, " ")), 1) == whole
    assert filaments_of_file(str(_rewritten(path, SLICE_INFO, 'group_id="1"', 'group_id="0"')), 1) == {}


def test_a_start_routine_that_gets_the_other_nozzle_ready_says_two_things(tmp_path):
    path = plate(tmp_path / NAME, [RED], sides=[LEFT], groups=[0])
    assert filaments_of_file(str(_rewritten(path, GCODE, "G28\n", "G28\nG151 P1 M\n")), 1)
    assert filaments_of_file(str(_rewritten(path, GCODE, "G151 P1", "G151 P0")), 1) == {}


def test_a_filament_past_the_end_of_a_starts_list_is_not_started(tmp_path):
    for count in (LONG, LONG + 1):
        path = plate(tmp_path / f"{count}.gcode.3mf", [RED] * count, sides=[RIGHT] * count, groups=[1] * count, used=[count - 1])
        assert bool(filaments_of_file(str(path), 1)) is (count == LONG)


def test_a_record_and_a_list_that_agree_on_another_filament_than_the_print_uses_say_nothing(tmp_path, monkeypatch):
    path = plate(tmp_path / NAME, [RED, BLACK], sides=[RIGHT, RIGHT], groups=[1, 1], used=[0])
    assert set(filaments_of_file(str(path), 1)) == {0}
    monkeypatch.setattr(print_gate, "_filaments_printed_with", lambda *_: {1})
    assert filaments_of_file(str(path), 1) == {}


@pytest.mark.parametrize("kind", ["", ' volume_type=" "'], ids=["left out", "empty"])
def test_a_filament_with_no_kind_of_nozzle_says_nothing_where_no_nozzles_are_listed(tmp_path, kind):
    path = _right(tmp_path)
    with zipfile.ZipFile(path) as zf:
        record = zf.read(SLICE_INFO).decode()
    path = _rewritten(path, SLICE_INFO, record[record.index("<nozzle"):record.index("</plate>")], " ")
    assert filaments_of_file(str(path), 1)
    assert filaments_of_file(str(_rewritten(path, SLICE_INFO, ' volume_type="Standard"', kind or " ")), 1) == {}


def test_no_yes_is_bound_to_a_file_that_says_too_little(tmp_path):
    path, rack = _rewritten(_right(tmp_path), ORDER, '"sequence"', '"another"'), Rack([17])
    assert rack.adapter.tool_slot_approval(str(path), 1, [0]) is None and not rack.asked


def test_a_record_that_names_another_filament_than_the_print_uses_says_nothing(tmp_path):
    """The record lists the first filament, and the plate prints with the second."""
    path = plate(tmp_path / NAME, [BLACK, RED], sides=[RIGHT, RIGHT], groups=[1, 1], used=[1])
    assert set(filaments_of_file(str(path), 1)) == {1}
    assert filaments_of_file(str(_rewritten(path, SLICE_INFO, '<filament id="2"', '<filament id="1"')), 1) == {}


# ---------------------------------------------------------------------------
# The question, and the answer
# ---------------------------------------------------------------------------


def test_the_printer_is_asked_with_its_own_nozzles_and_spools(tmp_path):
    rack = Rack([1, 17])
    tray = rack.says["ams"]["ams"][0]["tray"]
    tray[0]["tray_info_idx"], tray[1]["tray_info_idx"] = "GFA00", "GFL99"
    rack.push(rack.says)
    assert rack.adapter.rack_start_refusal(NAME, str(_both(tmp_path)), 1) is None
    [asked] = rack.asked
    assert isinstance(asked.pop("sequence_id"), str)
    slots = [65535, 1, 0, *[65535] * 30]
    kinds = {0.2: "0.20", 0.4: "0.40", 0.6: "0.60"}
    fitted = [(19, 0.6), (1, 0.4), (16, 0.2), (17, 0.4), (18, 0.4), (20, 0.4), (21, 0.4)]
    assert asked == {
        "command": ASK, "calibration": 0, "extrude_cali_manual_mode": 0, "filament_seq": [-1, 0, 1],
        "ams_mapping": slots,
        "fila_info": [
            {"id": 1, "direction": 1, "group": 0, "nozzle_d": "0.40", "nozzle_v": "Standard", "cate": "GFL99", "color": BLACK + "FF"},
            {"id": 2, "direction": 2, "group": 1, "nozzle_d": "0.40", "nozzle_v": "Standard", "cate": "GFA00", "color": RED + "FF"},
        ],
        "nozzle_info": [
            {"pos": place, "nozzle_d": kinds[size], "nozzle_v": "Standard", "wear": 0.0, "cate": "", "color": "00000000"}
            for place, size in fitted
        ],
    }


def test_a_filament_the_print_does_not_use_is_named_as_that(tmp_path):
    path = plate(tmp_path / NAME, [WHITE, BLACK, RED], sides=[LEFT, RIGHT, RIGHT], groups=[0, 2, 1], used=[2])
    status = report()
    asked = question(filaments_of_file(str(path), 1), fitted_hotends(status), [
        {"ams_id": 255, "slot_id": 255}, {"ams_id": 255, "slot_id": 255}, {"ams_id": 0, "slot_id": 0},
    ], status)
    assert asked["filament_seq"] == [-1, -1, -1, 0]
    assert asked["ams_mapping"][:4] == [65535, 65535, 65535, 0]
    assert [row["id"] for row in asked["fila_info"]] == [3]


@pytest.mark.parametrize("home, place", [(19, 19), (17, None), (255, None), ("19", None), (None, None)], ids=str)
def test_the_mounted_nozzle_goes_by_the_place_it_came_from(home, place):
    """One whose place is taken by another, or isn't said, is not one the printer is offered."""
    status = report()
    status["device"]["nozzle"]["tar_id"] = home
    mounted = fitted_hotends(status)[0]
    assert (mounted.size_mm, mounted.place) == (0.6, place)
    needs = {0: PrintedFilament(RIGHT, 0, 0.6, "Standard", 0)}
    assert bool(missing_nozzle(needs, [mounted])) is (place is None)


LEFT_ONE, RIGHT_ONE = PrintedFilament(LEFT, 0, 0.4, "Standard", 0), PrintedFilament(RIGHT, 1, 0.4, "Standard", 1)
SECOND_RIGHT = PrintedFilament(RIGHT, 2, 0.4, "Standard", 2)


@pytest.mark.parametrize("filaments, places", [
    ({0: LEFT_ONE, 1: RIGHT_ONE}, [1, 17]),
    ({0: LEFT_ONE, 1: RIGHT_ONE, 2: SECOND_RIGHT}, [1, 17, 21]),
    ({0: RIGHT_ONE, 1: RIGHT_ONE}, [20, 20]),
    ({2: RIGHT_ONE}, [-1, -1, 18]),
], ids=str)
@pytest.mark.parametrize("length", [8, 32, 33])
def test_an_answer_that_fits_is_kept_as_the_printer_gave_it(filaments, places, length):
    said = [*places, *[-1] * (length - len(places))]
    answer = {"result": "success", "errno": 0, "mapping": said}
    assert nozzles_answered(answer, filaments, fitted_hotends(report())) == (said[:LONG], "")


@pytest.mark.parametrize("answer", [
    None, {}, {"result": "fail"}, {"result": "failed"}, {"errno": 3}, {"version": 1}, {"mapping": None}, {"mapping": []},
    {"mapping": [1]}, {"mapping": [1, -1]}, {"mapping": [-1, 17]}, {"mapping": [1, 17, 21]}, {"mapping": [17, 1]},
    {"mapping": [1, 1]}, {"mapping": [17, 17]}, {"mapping": [1, 16]}, {"mapping": [1, 19]}, {"mapping": [1, 0]},
    {"mapping": [1, 22]}, {"mapping": [1, "17"]}, {"mapping": [True, 17]}, {"mapping": [1, 17.0]}, {"mapping": "1,17"},
], ids=str)
def test_an_answer_that_does_not_fit_is_not_used(answer):
    """Too short, for another filament, another side, another size, a nozzle that isn't there, or no answer."""
    fits = {"result": "success", "errno": 0, "mapping": [1, 17]}
    filaments, hotends = {0: LEFT_ONE, 1: RIGHT_ONE}, fitted_hotends(report())
    assert nozzles_answered(fits, filaments, hotends) == ([1, 17], "")
    places, why = nozzles_answered(None if answer is None else {**fits, **answer} if answer else {}, filaments, hotends)
    assert places == [] and why


def test_two_nozzles_for_one_group_and_one_for_two_are_not_used():
    hotends = fitted_hotends(report())
    shared, apart = {0: RIGHT_ONE, 1: RIGHT_ONE}, {0: RIGHT_ONE, 1: SECOND_RIGHT}
    for filaments, good, bad in ((shared, [17, 17], [17, 18]), (apart, [17, 18], [17, 17])):
        assert nozzles_answered({"result": "success", "mapping": good}, filaments, hotends)[0] == good
        assert nozzles_answered({"result": "success", "mapping": bad}, filaments, hotends)[0] == []


def test_a_nozzle_of_another_kind_is_not_used():
    status = report()
    next(row for row in status["device"]["nozzle"]["info"] if row["id"] == 17)["type"] = "HH01"
    needs = {0: PrintedFilament(RIGHT, 0, 0.4, "Standard", 0)}
    assert nozzles_answered({"result": "success", "mapping": [18]}, needs, fitted_hotends(status))[0] == [18]
    assert nozzles_answered({"result": "success", "mapping": [17]}, needs, fitted_hotends(status))[0] == []


# ---------------------------------------------------------------------------
# The start
# ---------------------------------------------------------------------------


def _yes(rack: Rack, path: Path, monkeypatch: Any, **terms: Any) -> dict[str, Any]:
    """A person said yes, now, to this sliced plate, its spools and its nozzles, and was shown it."""
    digest = resume_provenance.file_sha256(path)
    print_signoff.require_signoff(rack.adapter)
    binding = rack.adapter.tool_slot_approval(str(path), 1, None)
    assert binding
    print_signoff.grant("start_print", path.name, None, **{
        "source": print_signoff.SOURCE_ELICITED, "door": "png", "yes_sha256": digest, "preview_sha256": digest,
        "approval_id": print_signoff.new_approval_id(), "tool_slot_approval": binding, **terms,
    })
    monkeypatch.setattr(resume_provenance, "sent_sha256", lambda *_: digest)
    monkeypatch.setattr(print_gate, "run_adapter_gate", lambda *_a, **_kw: None)
    return binding


def _start(rack: Rack, path: Path, **arguments: Any) -> Any:
    return rack.adapter.start_print(path.name, local_file_path=str(path), **arguments)


def _nothing_started(rack: Rack, result: Any, *words: str) -> None:
    assert (result.success, result.refused_before_send, rack.started) == (False, True, []), result.message
    for said in words:
        assert said in result.message


@pytest.mark.parametrize("make, places, trays, switch, check", [
    (_right, [17], [0], False, 0),
    (_right, [17], [0], True, 2),
    (_both, [1, 17], [1, 0], False, 2),
], ids=["right", "right with a track switch", "both sides"])
def test_the_start_says_which_nozzle_each_filament_prints_from(tmp_path, monkeypatch, make, places, trays, switch, check):
    path, rack = make(tmp_path), Rack(places)
    if switch:
        rack.says["aux"] = "22001004"
        rack.push(rack.says)
    binding = _yes(rack, path, monkeypatch)
    assert binding["hotends"] == [[i, place] for i, place in enumerate(places)]
    result = _start(rack, path)
    assert result.success, result.message
    [sent] = rack.started
    assert sent["nozzle_mapping"] == _listed(*places)
    assert (sent["use_ams"], sent["ams_mapping"]) == (True, trays)
    assert sent["ams_mapping2"] == [{"ams_id": 0, "slot_id": tray} for tray in trays]
    assert sent["nozzle_offset_cali"] == check


def test_the_slots_of_filaments_a_print_does_not_use_are_named_as_unused(tmp_path, monkeypatch):
    path = plate(tmp_path / NAME, [WHITE, BLACK, RED], sides=[LEFT, RIGHT, RIGHT], groups=[0, 2, 1], used=[2])
    rack = Rack([-1, -1, 17])
    _yes(rack, path, monkeypatch)
    assert _start(rack, path).success
    [sent] = rack.started
    assert sent["ams_mapping"] == [-1, -1, 0]
    assert sent["ams_mapping2"] == [{"ams_id": 255, "slot_id": 255}] * 2 + [{"ams_id": 0, "slot_id": 0}]
    assert sent["nozzle_mapping"] == _listed(-1, -1, 17)


def _a_box_on_each_side(rack: Rack, *, right: bool = True) -> None:
    """AMS A feeds the left nozzle and AMS B the right one, with the same spools in both."""
    [box] = rack.says["ams"]["ams"]
    boxes = [{**box, "info": FEEDS_LEFT}, {**copy.deepcopy(box), "id": "1", "info": FEEDS_RIGHT}]
    rack.says["ams"]["ams"] = boxes if right else boxes[:1]
    rack.adapter._last_status = {}
    rack.push(rack.says)


@pytest.mark.parametrize("make, places, trays", [(_right, [17], [4]), (_both, [1, 17], [1, 4])], ids=["right", "both sides"])
def test_each_filament_is_drawn_from_a_box_that_feeds_its_nozzle(tmp_path, monkeypatch, make, places, trays):
    path, rack = make(tmp_path), Rack(places)
    _a_box_on_each_side(rack)
    _yes(rack, path, monkeypatch)
    result = _start(rack, path)
    assert result.success, result.message
    assert [sent["ams_mapping"] for sent in rack.started] == [trays]
    assert rack.asked[-1]["ams_mapping"][1:len(trays) + 1] == [tray // 4 << 8 | tray % 4 for tray in trays]


def test_a_color_loaded_on_the_other_side_only_is_printed_from_the_first_spool_on_its_own(tmp_path, monkeypatch):
    """Nobody picked the file's red: AMS B holds none, so its first spool prints it."""
    path, rack = _right(tmp_path), Rack([17])
    del rack.says["ams"]["ams"][0]["tray"][2:]
    _a_box_on_each_side(rack)
    del rack.says["ams"]["ams"][1]["tray"][0]
    rack.push(rack.says)
    _yes(rack, path, monkeypatch)
    result = _start(rack, path)
    assert result.success, result.message
    assert [sent["ams_mapping"] for sent in rack.started] == [[5]]


@pytest.mark.parametrize("right, trays, words, asked", [
    (True, [0], "its red PLA prints from the right nozzle, and slot A1 feeds the left one", "slot A1 feeds the left one"),
    (False, None, "every spool in the printer's AMS feeds the other nozzle", (
        "no AMS on this printer feeds the right nozzle. Connect one to it and I'll start this print, or slice the model "
        "again through Kiln, which slices it for the left nozzle."
    )),
], ids=["slot named", "none on its side"])
def test_a_spool_that_feeds_the_other_nozzle_is_not_printed_from(tmp_path, right, trays, words, asked):
    path, rack = _right(tmp_path), Rack([17])
    _a_box_on_each_side(rack, right=right)
    held = rack.adapter.rack_start_refusal(NAME, str(path), 1, trays=trays)
    assert held and words in held["reason"] and not rack.asked
    first = server._tool_slots_first(rack.adapter, str(path), ams_mapping=trays)
    assert first and first["code"] == OTHER_NOZZLE_CODE and asked in first["warnings"][0], first


def test_it_prints_from_the_slots_that_were_approved(tmp_path, monkeypatch):
    path, rack = _right(tmp_path), Rack([17])
    _yes(rack, path, monkeypatch, tool_slot_approval=rack.adapter.tool_slot_approval(str(path), 1, [2]))
    assert _start(rack, path, use_ams=True, ams_mapping=[0]).success
    assert rack.started[0]["ams_mapping"] == [2]


@pytest.mark.parametrize("model, serial, sides, extra", [
    ("bambu_h2c", "31B00A000000001", [LEFT, LEFT], {}),
    ("bambu_h2d", "09400A000000001", [LEFT, RIGHT], {}),
    ("bambu_x2d", "20P00A000000001", [LEFT, RIGHT], {}),
    ("bambu_p1s", "01P00A000000001", None, {}),
], ids=str)
def test_a_print_that_uses_no_rack_is_sent_as_it_always_was(tmp_path, model, serial, sides, extra):
    path = plate(tmp_path / NAME, [RED, BLACK], sides=sides)
    adapter = _adapter(report(box=FEEDS_BOTH if RIGHT in (sides or []) else FEEDS_LEFT), model=model, serial=serial)
    assert adapter.tool_slot_approval(str(path), 1, [0, 1]) is None
    assert adapter.rack_start_refusal(NAME, str(path), 1) is None
    result = adapter._start_print_impl(NAME, local_file_path=str(path), use_ams=True, ams_mapping=[0, 1])
    assert result.success, result.message
    [sent] = [json.loads(call.args[1])["print"] for call in adapter._mqtt_client.publish.call_args_list]
    assert {k: v for k, v in sent.items() if k not in ("sequence_id", "url", "file", "md5")} == {
        "command": "project_file", "param": "Metadata/plate_1.gcode", "subtask_name": "part.gcode", "bed_type": "auto",
        "timelapse": False, "bed_leveling": True, "flow_cali": False, "vibration_cali": False, "layer_inspect": False,
        "use_ams": True, "ams_mapping": [0, 1], "profile_id": "0", "project_id": "0", "subtask_id": "0", "task_id": "0",
        **extra,
    }


# ---------------------------------------------------------------------------
# What it is started on
# ---------------------------------------------------------------------------


def test_nobody_asked_starts_nothing(tmp_path, monkeypatch):
    path, rack = _right(tmp_path), Rack([17])
    _yes(rack, path, monkeypatch)
    print_signoff._reset_for_tests()
    result = _start(rack, path)
    _nothing_started(rack, result, "nobody has approved this sliced plate")


@pytest.mark.parametrize("terms, words", [
    ({"source": print_signoff.SOURCE_WINDOW, "tool_slot_approval": None},
     "a standing permission for this printer does not cover a print from the right nozzle"),
    ({"source": print_signoff.SOURCE_ALWAYS, "tool_slot_approval": None},
     "always allow for this printer does not cover a print from the right nozzle"),
    ({"source": print_signoff.SOURCE_QUEUED, "tool_slot_approval": None},
     "a print from the right nozzle cannot be started from the queue"),
    ({"source": print_signoff.SOURCE_QUEUED, "approval_id": ""},
     "a print from the right nozzle cannot be started from the queue or on a yes kept for a later start"),
    ({"source": print_signoff.SOURCE_ELICITED, "tool_slot_approval": None},
     "a print from the right nozzle starts only on a yes to the sliced plate"),
    ({"source": print_signoff.SOURCE_ELICITED, "preview_sha256": ""}, "without a picture of the sliced plate"),
], ids=["window", "always", "queue", "queued yes", "before slicing", "not shown"])
def test_only_a_yes_to_this_plate_now_starts_it(tmp_path, monkeypatch, terms, words):
    path, rack = _right(tmp_path), Rack([17])
    _yes(rack, path, monkeypatch, **terms)
    result = _start(rack, path)
    _nothing_started(rack, result, words)
    assert result.code == APPROVAL_CODE


def test_the_start_step_alone_starts_nothing(tmp_path):
    path, rack = _right(tmp_path), Rack([17])
    result = rack.adapter._start_print_impl(NAME, local_file_path=str(path), use_ams=True, ams_mapping=[0])
    _nothing_started(rack, result, "nobody has approved this sliced plate with the spools and the nozzles")
    assert result.code == APPROVAL_CODE and not rack.asked


@pytest.mark.parametrize("after, words", [
    ({"places": [18]}, "from another nozzle than was approved"),
    ({"places": None}, "didn't say in time which nozzle"),
    ({"places": [16]}, "not the ones it was sliced for"),
    ({"places": {"result": "fail", "errno": 2, "mapping": []}}, "couldn't work out which nozzle"),
], ids=["another nozzle", "no answer", "wrong nozzle", "no nozzle found"])
def test_the_printer_is_asked_again_and_has_to_say_the_same(tmp_path, monkeypatch, after, words):
    path, rack = _right(tmp_path), Rack([17])
    _yes(rack, path, monkeypatch)
    before = len(rack.asked)
    rack.places = after["places"]
    _nothing_started(rack, _start(rack, path), words)
    assert len(rack.asked) == before + 1


@pytest.mark.parametrize("said", [{"sequence_id": "999"}, {"command": "extrusion_cali_get"}], ids=["number", "command"])
def test_only_the_answer_to_this_question_counts(tmp_path, said):
    """Not the answer to an earlier one, and not another command's."""
    answer = {"result": "success", "errno": 0, "mapping": [17]}
    path, rack = _right(tmp_path), Rack({**answer, **said})
    held = rack.adapter.rack_start_refusal(NAME, str(path), 1)
    assert held and "didn't say in time which nozzle" in held["reason"]
    rack.places = answer
    assert rack.adapter.rack_start_refusal(NAME, str(path), 1) is None


def test_an_answer_that_comes_too_late_is_not_used(tmp_path):
    """Nothing kept from an earlier question answers a later one that gets the same number."""
    path, rack = _right(tmp_path), Rack([17])
    assert rack.adapter.rack_start_refusal(NAME, str(path), 1) is None
    rack.adapter._next_seq = lambda: rack.asked[0]["sequence_id"]
    rack.places = None
    assert "didn't say in time" in rack.adapter.rack_start_refusal(NAME, str(path), 1)["reason"]


def test_lists_that_grew_old_while_the_printer_was_asked_stop_the_start(tmp_path, monkeypatch):
    path, rack = _right(tmp_path), Rack([17])
    _yes(rack, path, monkeypatch)
    rack.before_answer = lambda: rack.adapter._field_seen_at.update(rack_tools=0.0)
    _nothing_started(rack, _start(rack, path), "the nozzles on the printer changed while Kiln was starting it")


@pytest.mark.parametrize("pressed", ["before", "while it is asked"])
def test_an_emergency_stop_holds_the_start_whenever_it_is_pressed(tmp_path, monkeypatch, pressed):
    """The stop is read again once the printer has said which nozzle it will use."""
    from kiln import emergency_start

    path, rack = _right(tmp_path), Rack([17])
    _yes(rack, path, monkeypatch)
    before, stopped = len(rack.asked), []
    monkeypatch.setattr(
        emergency_start, "start_refusal",
        lambda _adapter: {"reason": "stopped with the emergency stop", "code": "E_STOP_LATCHED"} if stopped else None,
    )
    if pressed == "before":
        stopped.append(True)
    else:
        rack.before_answer = lambda: stopped.append(True)
    result = _start(rack, path)
    _nothing_started(rack, result, "stopped with the emergency stop")
    assert result.code == "E_STOP_LATCHED"
    assert len(rack.asked) == before + (pressed != "before")


def _swap(rack: Rack) -> None:
    """Somebody puts another nozzle on the rack."""
    rack.says["device"]["nozzle"]["info"][3]["diameter"] = 0.8
    rack.push({"device": rack.says["device"]})


@pytest.mark.parametrize("change, words", [
    (_swap, "the nozzles on the printer changed"),
    (lambda rack: rack.push({"ams": {"ams": [{"id": "0", "info": "1003", "tray": [
        {"id": "0", "tray_type": "PLA", "tray_color": "00FF00FF", "remain": 80}]}]}}), "slots changed after approval"),
    (lambda rack: rack.push({"gcode_state": "RUNNING"}), "busy with another print"),
    (lambda rack: rack.push({"hms": [{"attr": 0x03009600, "code": 0x00010001}]}), "door"),
], ids=["nozzle", "spool", "busy", "door"])
def test_what_changes_while_the_printer_is_asked_stops_the_start(tmp_path, monkeypatch, change, words):
    path, rack = _right(tmp_path), Rack([17])
    _yes(rack, path, monkeypatch)
    rack.before_answer = lambda: change(rack)
    _nothing_started(rack, _start(rack, path), words)


@pytest.mark.parametrize("arguments, words", [
    ({"resume_from_paused": True}, "it goes on with a print from this printer's right side"),
    ({"use_ams": False}, "told not to use the printer's AMS"),
], ids=["resume", "no AMS"])
def test_a_resume_and_a_start_without_the_ams_are_held(tmp_path, monkeypatch, arguments, words):
    path, rack = _right(tmp_path), Rack([17])
    _yes(rack, path, monkeypatch)
    before = len(rack.asked)
    result = _start(rack, path, **arguments)
    _nothing_started(rack, result, words, "No start was sent to the printer.")
    assert result.code == HOTEND_CODE and len(rack.asked) == before


def test_a_filament_unit_kiln_does_not_know_beside_the_ams_changes_nothing(tmp_path, monkeypatch):
    path, rack = _right(tmp_path), Rack([17])
    other = {"id": "60", "info": "1100200F", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": "00FF00FF", "remain": 80}]}
    rack.says["ams"]["ams"].append(other)
    rack.push(rack.says)
    _yes(rack, path, monkeypatch)
    result = _start(rack, path)
    assert result.success, result.message
    assert [sent["ams_mapping"] for sent in rack.started] == [[0]]


def test_a_resume_the_checks_let_through_is_held_too(tmp_path):
    path, rack = _right(tmp_path), Rack([17])
    result = rack.adapter._start_print_impl(NAME, local_file_path=str(path), resume_from_paused=True)
    _nothing_started(rack, result, "it goes on with a print from this printer's right side")


# ---------------------------------------------------------------------------
# Before the person is asked
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("make, places, fitted, words", [
    (_right, None, {}, "didn't say in time which nozzle"),
    (_right, [16], {}, "not the ones it was sliced for"),
    (_right, [17], {"rack": {16: 0.2}}, "needs a Standard 0.4 mm nozzle for this printer's right side, and the printer reports none"),
    (_both, [1, 17], {"left": 0.6}, "needs a Standard 0.4 mm nozzle for this printer's left side, and the printer reports none"),
], ids=["no answer", "wrong nozzle", "none on the rack", "none on the left"])
def test_what_the_printer_cannot_do_is_said_before_the_question(tmp_path, make, places, fitted, words):
    rack = Rack(places, **fitted)
    held = server._tool_slots_first(rack.adapter, str(make(tmp_path)))
    assert held and held["code"] == HOTEND_CODE and words in held["reason"]
    assert held["warnings"] == [held["reason"]] and not rack.started
    assert "slice the model again through Kiln" in held["reason"] and held["options"] == [{"action": "slice_again"}]
    assert "Bambu Studio" not in held["reason"]
    assert rack.adapter.tool_slot_approval(str(tmp_path / NAME), 1, None) is None


def test_a_start_told_not_to_use_the_ams_is_held_before_the_question(tmp_path):
    rack = Rack([17])
    held = server._tool_slots_first(rack.adapter, str(_right(tmp_path)), use_ams=False)
    assert held and "told not to use the printer's AMS" in held["reason"] and not rack.asked
    assert held["reason"].endswith("Start it again without that.")


def test_a_plate_read_two_ways_is_not_started(tmp_path, monkeypatch):
    """The filament the slots were chosen for is not the one the nozzles are asked for."""
    from kiln import print_plate
    from kiln.ams_routing import Filament

    path = plate(tmp_path / NAME, [RED, BLACK], sides=[RIGHT, RIGHT], groups=[1, 1], used=[1])
    rack = Rack([-1, 17])
    monkeypatch.setattr(
        print_plate, "filaments_that_print", lambda *_: print_plate.PlateFilaments([Filament(RED, "PLA")], (0,), 2),
    )
    held = rack.adapter.rack_start_refusal(NAME, str(path), 1)
    assert held and "couldn't tell which loaded spool" in held["reason"] and not rack.asked


def test_nothing_holds_a_print_the_printer_can_make(tmp_path):
    rack = Rack([17])
    assert server._tool_slots_first(rack.adapter, str(_right(tmp_path))) is None
    assert len(rack.asked) == 1 and not rack.started


@pytest.mark.parametrize("mapping, words", [
    ([1, 254], "a slot the printer reports no spool in"), ([1], "prints with 2 filaments, and the start names one slot"),
    ([1, 3], "it is made for PLA, and slot A4 holds PETG"), ([1, 1], "two of its filaments would print from one slot"),
], ids=str)
def test_a_slot_the_print_cannot_come_from_is_said(tmp_path, mapping, words):
    rack = Rack([1, 17])
    rack.says["ams"]["ams"][0]["tray"][3]["tray_type"] = "PETG"
    rack.push(rack.says)
    held = rack.adapter.rack_start_refusal(NAME, str(_both(tmp_path)), 1, trays=mapping)
    assert held and words in held["reason"] and not rack.asked


def test_two_filaments_that_need_two_nozzles_need_two_on_the_rack(tmp_path):
    path = plate(tmp_path / NAME, [BLACK, RED], sides=[RIGHT, RIGHT], groups=[2, 1])
    held = Rack([17, 18], rack={17: 0.4}).adapter.rack_start_refusal(NAME, str(path), 1)
    assert held and "it needs 2 Standard 0.4 mm nozzles" in held["reason"] and "reports 1 there" in held["reason"]


@pytest.mark.parametrize("state, code, words", [
    ({"gcode_state": "RUNNING"}, PRINTER_HOLD_CODE, "busy with another print"),
    ({"ams": {"ams": []}}, HOTEND_CODE, "no spool in its AMS"),
], ids=["printing", "no spools"])
def test_a_printer_that_is_not_ready_is_not_asked(tmp_path, state, code, words):
    rack = Rack([17])
    rack.says.update(state)
    rack.adapter._last_status = {}
    rack.push(rack.says)
    held = rack.adapter.rack_start_refusal(NAME, str(_right(tmp_path)), 1)
    assert held and held["code"] == code and words in held["reason"] and not rack.asked


@pytest.mark.parametrize("answers", [True, False], ids=["reports", "silent"])
def test_an_old_list_of_nozzles_is_asked_for_again(tmp_path, answers):
    path, rack = _right(tmp_path), Rack([17])
    for key in ("ams_slots", "rack_tools"):
        rack.adapter._field_seen_at[key] -= 600
    if not answers:
        rack.push = lambda _status: None
        rack.adapter._timeout = 0.2
    held = rack.adapter.rack_start_refusal(NAME, str(path), 1)
    assert [b["pushing"]["command"] for b in rack.sent if "pushing" in b] == ["pushall"]
    assert (held is None, len(rack.asked)) == ((True, 1) if answers else (False, 0))
    if not answers:
        assert "hasn't said lately which nozzles and spools it has" in held["reason"]


def test_it_is_not_added_to_the_queue(tmp_path):
    from kiln.several_filaments import queue_refusal

    rack = Rack([17])
    right, left = _right(tmp_path), plate(tmp_path / "left.gcode.3mf", [RED], sides=[LEFT], groups=[0])
    refused = queue_refusal(rack.adapter, NAME, str(right))
    assert refused and "a print from the right nozzle cannot be started from the queue" in refused["reason"]
    assert queue_refusal(rack.adapter, left.name, str(left)) is None
    assert not rack.asked


def test_it_is_not_added_to_the_queue_for_whichever_printer_is_free(tmp_path, monkeypatch):
    from kiln.plugins.queue_tools import add_refusal

    path, rack = _right(tmp_path), Rack([17])
    registry = type("Registry", (), {"list_names": lambda _: ["h2c"], "get": lambda *_: rack.adapter})()
    monkeypatch.setattr(server, "_get_registry", lambda: registry)
    monkeypatch.setattr(server, "_local_copy_of", lambda _name: str(path))
    refused = add_refusal(NAME, None)
    assert refused and "it prints from the right nozzle and names no printer" in refused["reason"]


# ---------------------------------------------------------------------------
# Through the door a person meets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("then, started", [([1, 17], True), ([1, 18], False)], ids=["same nozzle", "another nozzle"])
def test_a_yes_in_the_dialog_starts_it_once_with_the_nozzle_it_was_given_for(tmp_path, monkeypatch, then, started):
    from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer
    from kiln.printers.base import PrinterFile
    from tests._approval_bench import PRINTER, open_shop, reset

    rack = Rack([1, 17])
    shop = open_shop(monkeypatch, tmp_path, **{PRINTER: rack.adapter})
    path = _both(tmp_path)
    resume_provenance.note_sent(rack.adapter, path.name, resume_provenance.file_sha256(path), path=str(path))
    monkeypatch.setattr(
        rack.adapter, "list_files",
        lambda: [PrinterFile(name=path.name, path=path.name, size_bytes=path.stat().st_size)],
    )
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_: True)
    monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *_: None)
    asked: list[str] = []

    async def person(_ctx, message, **_kwargs):
        asked.append(message)
        assert not rack.started
        rack.places = then
        return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

    monkeypatch.setattr(server, "ask_user_to_confirm", person)
    try:
        result = shop.call(
            "start_print", file_name=str(path), printer_name=PRINTER, preview_token=shop.token(str(path)),
        )
    finally:
        reset()
    [question_asked] = asked
    assert "Plate: 1" in question_asked
    assert "black PLA from slot A2" in question_asked and "red PLA from slot A1" in question_asked
    assert result["success"] is started, result
    assert [sent["nozzle_mapping"][:3] for sent in rack.started] == ([[1, 17, -1]] if started else [])
    if not started:
        assert "from another nozzle than was approved" in json.dumps(result)
