"""After a print from the right side starts: which nozzle the printer prints it with.

From the first layer the printer's report is held against the hotends the
start named.  Covered: a print from the other nozzle and one from another
place on the rack are said at once, once, with what the person can do, and
nothing more is sent; a report that is about the last job, about a change
under way, or that doesn't say, is not read as either.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest

from kiln import print_signoff
from kiln.printers.bambu_tool_slots import NOZZLE_LEFT
from tests._h2c_report import Rack
from tests._tool_slot_prints import RED, WHITE, plate
from tests.test_bambu_right_side_rack_start import LEFT, NAME, RIGHT, _both, _right, _start, _yes

#: The nozzle in use and the one it is going to, as the printer says them: both right, both left, on its way.
ON_RIGHT, ON_LEFT, CHANGING = 0x8002, 0x8112, 0x8012
FROM_LEFT = "The printer is printing from its left nozzle, and Kiln asked for the right one."


@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    print_signoff._reset_for_tests()


class _Printing:
    """A print from the rack that has just been started, and what the printer says while it runs."""

    def __init__(self, tmp_path: Any, monkeypatch: Any, make: Any = _right, places: Any = (17,), layer_before: int = 0) -> None:
        self.rack = Rack(list(places))
        self.rack.says["layer_num"] = layer_before
        self.rack.push(self.rack.says)
        self.heard: list[tuple[str, str]] = []
        monkeypatch.setattr(self.rack.adapter, "_notice_slots", lambda *said: self.heard.append(said))
        path = make(tmp_path)
        _yes(self.rack, path, monkeypatch)
        assert _start(self.rack, path).success
        self.sent = len(self.rack.sent)

    def says(self, layer: int, state: int = ON_RIGHT, place: Any = 17, job: str = NAME, now: str = "RUNNING") -> None:
        """One report: the *layer*, the nozzle in use, and the rack place the mounted hotend came from."""
        status = copy.deepcopy(self.rack.says)
        nozzle, extruder = status["device"]["nozzle"], status["device"].setdefault("extruder", {})
        nozzle["info"] = [one for one in nozzle["info"] if one["id"] != place]
        nozzle["tar_id"], extruder["state"] = place, state
        self.rack.push({**status, "gcode_state": now, "subtask_name": job, "gcode_file": job, "layer_num": layer})


def test_the_nozzle_it_was_started_with_says_nothing(tmp_path, monkeypatch):
    printing = _Printing(tmp_path, monkeypatch)
    for layer in (0, 1, 2):
        printing.says(layer)
    assert not printing.heard and not printing.rack.adapter.get_state().notices


@pytest.mark.parametrize("state, place, words", [
    (ON_LEFT, 17, FROM_LEFT),
    (ON_RIGHT, 19, "The printer is printing with the hotend from place 4 of its rack, "
                   "and Kiln asked for the one from place 2."),
], ids=["the left nozzle", "another place"])
def test_another_nozzle_is_said_once_with_what_to_do(tmp_path, monkeypatch, state, place, words):
    printing = _Printing(tmp_path, monkeypatch)
    printing.says(0, state, place)
    assert not printing.heard
    for layer in (1, 1, 2):
        printing.says(layer, state, place)
    assert printing.heard == [(words, NOZZLE_LEFT)]
    [notice] = printing.rack.adapter.get_state().notices
    assert notice["text"] == f"{words} {NOZZLE_LEFT}" and "tell Kiln to cancel it" in notice["text"]
    # Kiln decides nothing for the person: it sends nothing more.
    assert not [body for body in printing.rack.sent[printing.sent:] if "print" in body]


def test_one_of_several_hotends_is_enough(tmp_path, monkeypatch):
    def two(folder):
        return plate(folder / NAME, [RED, WHITE], sides=[RIGHT, RIGHT], groups=[1, 2])

    printing = _Printing(tmp_path, monkeypatch, two, (17, 21))
    printing.says(1, place=21)
    assert not printing.heard
    printing.says(2, place=19)
    [(said, _left)] = printing.heard
    assert said.endswith("and Kiln asked for the ones from places 2 and 6.")


@pytest.mark.parametrize("state, place", [
    (CHANGING, 17), (None, 17), ("0x8112", 17), (0x8001, 19), (ON_RIGHT, None), (ON_RIGHT, 255), (ON_RIGHT, 0),
], ids=str)
def test_a_report_that_does_not_say_is_not_read_as_another_nozzle(tmp_path, monkeypatch, state, place):
    printing = _Printing(tmp_path, monkeypatch)
    printing.says(1, state, place)
    assert not printing.heard


def test_the_last_jobs_layer_is_not_this_ones(tmp_path, monkeypatch):
    """The printer can name the new job while it still repeats the last one's layer and hotend."""
    printing = _Printing(tmp_path, monkeypatch, layer_before=54)
    printing.says(54, ON_LEFT, 19)
    printing.says(54, ON_RIGHT, 19)
    assert not printing.heard
    printing.says(0, ON_RIGHT, 19)
    printing.says(1)
    assert not printing.heard
    printing.says(1, ON_LEFT)
    assert [said for said, _ in printing.heard] == [FROM_LEFT]


def test_a_print_from_both_sides_and_another_job_are_not_compared(tmp_path, monkeypatch):
    both = _Printing(tmp_path, monkeypatch, _both, (LEFT, 17))
    both.says(1, ON_LEFT, 19)
    both.says(2, ON_RIGHT, 19)
    assert not both.heard
    print_signoff._reset_for_tests()
    right = _Printing(tmp_path, monkeypatch)
    right.says(1, ON_LEFT, job="another.gcode.3mf")
    assert not right.heard
