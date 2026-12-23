"""``plate_clear=true`` set by an assistant lets one motion through and is
kept as the assistant's say-so.  It is never recorded as the person's word,
and the next start still looks at the bed or asks the person.  The person's
own word, at a terminal or in a dialog, still is.

Through the registered tools and the command line; stood in are the
printer, its camera and the app's dialog.
"""

# ruff: noqa: F811 -- the shared fixture is imported by name
from __future__ import annotations

import pytest

from kiln import plate_state
from tests.test_the_bed_is_looked_at_before_anyone_is_asked import (  # noqa: F401 -- fixtures
    PRINTER,
    _an_app_with_a_dialog,
    _code,
    _look,
    _ready,
    _start_from_an_app,
    shop,
)


@pytest.mark.parametrize("motion", ["park_head", "home_axes"])
def test_a_flag_on_a_motion_does_not_stand_in_for_the_look(shop, monkeypatch, motion):
    asked = _an_app_with_a_dialog(monkeypatch)
    token = _ready(shop)
    shop.call(motion, printer_name=PRINTER, plate_clear=True)
    state = plate_state.read(shop.printer)
    assert state.source not in plate_state.PERSON_SOURCES, state.to_dict()
    kept = plate_state._read_store()[plate_state._ASSISTANT_SAID]
    assert kept[plate_state.machine_id(shop.printer)]["at"]

    out = _start_from_an_app(token)
    assert shop.printer.fetched == 1, "the start took its own picture"
    assert _code(out) == "BED_LOOK_FIRST" and asked == []
    assert _look(shop, seen="clear")["success"] is True
    out = _start_from_an_app(token)
    assert out.get("success") is True, out
    assert out["bed_check"]["judged_by"] == "agent"


def test_a_flag_over_a_part_on_record_leaves_the_part_there(shop):
    plate_state.mark_occupied(shop.printer, plate_state.PlateJob(file="jar_v2.gcode"))
    shop.call("park_head", printer_name=PRINTER, plate_clear=True)
    assert plate_state.read(shop.printer).occupied


def test_the_persons_own_answer_on_the_call_is_theirs(shop):
    plate_state.note_plate_word_answer(plate_state.WORD_CONFIRMED)
    try:
        assert plate_state.say_clear(shop.printer, note="a dialog") == plate_state.SAID_BY_PERSON
    finally:
        plate_state.note_plate_word_answer("")
    assert plate_state.read(shop.printer).source == plate_state.SAID_DIRECTLY


def test_their_answer_passed_on_is_recorded_as_passed_on(shop):
    assert plate_state.say_clear(shop.printer, words="yes", note="bench") == plate_state.PASSED_ON
    assert plate_state.read(shop.printer).source == plate_state.SAID_IN_CHAT


def test_kiln_plate_clear_with_nobody_at_the_terminal_records_nothing(shop, monkeypatch):
    from kiln.plugins.homing_tools import clear_plate

    plate_state.mark_occupied(shop.printer, plate_state.PlateJob(file="jar_v2.gcode"))
    out = clear_plate(printer_name=PRINTER)
    assert out["error"]["code"] == "PLATE_CLEAR_NEEDS_THE_PERSON"
    assert plate_state.read(shop.printer).occupied
