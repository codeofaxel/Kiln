"""A report Kiln gives the agent is not one the person saw, and a report read
any other way never takes the one the person is owed.

Everything here goes through the real ``await_print_completion``, the real
``monitor_print`` and the real clock, on one stand-in printer: the hand-over
and the read outside it, the reports kept for a surface to draw, a watch plan
that comes after the start, the looks of a print still getting ready, and what
the report's comment claims.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any
from unittest import mock

import pytest

from kiln import report_clock, server
from kiln.printers.base import JobProgress, PrinterCapabilities, PrinterState, PrinterStatus
from kiln.watch_plan import REPORT_EVERY_S

#: The longest a read outside the wait may put off a report that is owed.
RIDES_S = report_clock._RIDES_S
#: How long one wait here may run: far more than its first reading takes on a busy machine.
WAIT_S = 60
FIRST_LAYER = {"layer": 1, "look": "first layer", "camera": True}


class _Bench:
    """One print on one stand-in printer, and the two ways a report is read off it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.run = PrinterStatus.PRINTING
        self.state: dict[str, Any] = {
            "speed_profile": "standard", "speed_magnitude": 100, "tool_temp_actual": 220.0, "tool_temp_target": 220.0,
            "bed_temp_actual": 60.0, "bed_temp_target": 60.0, "cooling_fan_speed": 100,
        }
        self.job: dict[str, Any] = {"completion": 0.0, "current_layer": 0, "total_layers": 20}
        self.printer = mock.MagicMock()
        self.printer.name, self.printer.serial = "bench", "S-CLOCK"
        self.printer.capabilities = PrinterCapabilities(can_snapshot=False)
        self.printer.get_snapshot.return_value = None
        self.printer.get_state.side_effect = lambda: PrinterState(connected=True, state=self.run, **self.state)
        self.printer.get_job.side_effect = lambda: JobProgress(file_name="part.gcode", **self.job)

    def starts(self, *checkpoints: dict[str, Any]) -> None:
        report_clock.begin(self.printer, {"checkpoints": list(checkpoints)})

    def later(self, seconds: float, **reading: Any) -> None:
        """*seconds* on, the printer says *reading*: its percent, and its layer where it names one."""
        self.now += seconds
        self.job["completion"] = reading["percent"]
        if "layer" in reading:
            self.job["current_layer"] = reading["layer"]

    def waits(self, **kw: Any) -> dict[str, Any]:
        """The agent following the print calls the wait once."""
        return server.await_print_completion(timeout=WAIT_S, poll_interval=1, **kw)

    def is_asked_about(self) -> str:
        """Somebody else asks how the print is going."""
        said = server.monitor_print(include_snapshot=False)
        assert isinstance(said, str) and said.startswith("Print Status"), said
        return said

    def comment(self) -> str:
        return self.is_asked_about().split("\nComments: ", 1)[1]


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Bench]:
    b = _Bench()
    wall, passed = time.time, [0.0]

    def _pause(_seconds: float) -> bool:
        """The wait's time is up after one reading, with nothing slept."""
        passed[0] += WAIT_S
        return False  # nobody asked the wait to stop

    monkeypatch.setattr(time, "time", lambda: wall() + passed[0])
    monkeypatch.setattr(report_clock, "_now", lambda: b.now)
    monkeypatch.setattr(server._tool_limiter, "check", lambda *a, **kw: None)
    monkeypatch.setattr(server, "_get_adapter", lambda *a, **kw: b.printer)
    monkeypatch.setattr(server, "_resolve_adapter", lambda *a, **kw: b.printer)
    monkeypatch.setattr("kiln.hardware_stops.observe", lambda *a, **kw: None)
    monkeypatch.setattr("kiln.mcp_tasks.wait", _pause)
    yield b


class TestAReadOutsideTheWait:
    """It puts an owed report off by two minutes at most, and uses nothing up."""

    def test_the_next_tenth_is_told_when_it_was_due(self, bench: _Bench) -> None:
        bench.starts()
        bench.later(REPORT_EVERY_S, percent=42, layer=2)
        assert bench.waits()["outcome"] == "report_due"
        bench.later(120, percent=44, layer=3)
        bench.is_asked_about()
        bench.later(180, percent=51, layer=4)
        assert bench.waits()["outcome"] == "timeout"
        bench.later(15, percent=52, layer=4)
        told = bench.waits()
        assert told["outcome"] == "report_due" and "another 10%" in told["because"]

    def test_a_report_due_right_after_it_waits_two_minutes_and_no_more(self, bench: _Bench) -> None:
        """Two minutes from when it came due, however often somebody asks in between."""
        bench.starts()
        bench.later(REPORT_EVERY_S, percent=42, layer=2)
        bench.waits()
        bench.later(290, percent=51, layer=4)
        bench.is_asked_about()
        bench.later(10, percent=52, layer=4)
        assert bench.waits()["outcome"] == "timeout"
        bench.later(RIDES_S - 10, percent=54, layer=5)
        bench.is_asked_about()
        assert bench.waits()["outcome"] == "timeout"
        bench.later(10, percent=55, layer=5)
        assert bench.waits()["outcome"] == "report_due"

    def test_the_first_layer_look_is_still_owed(self, bench: _Bench) -> None:
        bench.starts(FIRST_LAYER)
        bench.later(300, percent=12, layer=1)
        bench.is_asked_about()
        bench.later(RIDES_S, percent=14, layer=1)
        assert [point["look"] for point in bench.waits()["look"]] == ["first layer"]
        bench.later(300, percent=15, layer=1)
        assert bench.waits()["outcome"] == "timeout"

    def test_a_new_fault_is_still_news_at_once(self, bench: _Bench) -> None:
        bench.starts()
        bench.later(60, percent=3, layer=1)
        bench.waits()
        bench.state["faults"] = [{"code": "0300-0100-0001-0001"}]
        bench.is_asked_about()
        told = bench.waits()
        assert told["outcome"] == "report_due" and "something new" in told["because"]

    def test_its_own_answer_never_asks_for_the_report_it_carries(self, bench: _Bench) -> None:
        """The late line rides other answers: not this one, and the next one two minutes on."""
        bench.starts()
        bench.later(60, percent=1, layer=1)
        bench.waits()
        bench.later(REPORT_EVERY_S + 61, percent=5, layer=1)
        bench.is_asked_about()
        assert report_clock.overdue() == []
        bench.later(RIDES_S, percent=6, layer=1)
        assert report_clock.overdue() == [None]
        # An agent that answers the line by reading the report goes on being told.
        for _ in range(report_clock._LATE_TIMES + 1):
            bench.is_asked_about()
            bench.later(REPORT_EVERY_S, percent=6, layer=1)
            assert report_clock.overdue() == [None]


class TestWhatTheWaitTold:
    def test_a_fault_it_told_of_is_not_news_once_the_print_goes_on(self, bench: _Bench) -> None:
        bench.starts()
        bench.later(60, percent=3, layer=1)
        bench.waits()
        bench.state["faults"], bench.run = [{"code": "0300-0100-0001-0001"}], PrinterStatus.PAUSED
        assert bench.waits()["outcome"] == "needs_person"
        bench.run = PrinterStatus.PRINTING
        bench.later(30, percent=4, layer=1)
        assert bench.waits()["outcome"] == "timeout"

    def test_a_look_whose_report_could_not_be_written_is_still_owed(self, bench: _Bench) -> None:
        bench.starts(FIRST_LAYER)
        bench.later(300, percent=2, layer=1)
        refused = {"success": False, "error": {"message": "Kiln could not reach the printer."}}
        with mock.patch("kiln.server.monitor_print", return_value=refused):
            assert "report" not in bench.waits()
        assert bench.waits()["outcome"] == "timeout"
        bench.later(RIDES_S, percent=3, layer=1)
        assert [point["look"] for point in bench.waits()["look"]] == ["first layer"]


class TestTheReportsKeptForAScreen:
    def _handed(self, bench: _Bench, *percents: int) -> list[dict[str, Any]]:
        for percent in percents:
            bench.later(130, percent=percent, layer=percent // 10)
            assert bench.waits()["outcome"] == "report_due"
        return report_clock.reports_for_screen(bench.printer)

    def test_a_busy_agent_leaves_every_report_there_and_none_is_called_seen(self, bench: _Bench) -> None:
        bench.starts()
        kept = self._handed(bench, 10, 20, 30, 40)
        assert [(r["percent"], r["layer"]) for r in kept] == [(10, 1), (20, 2), (30, 3), (40, 4)]
        assert [r["seconds_ago"] for r in kept] == [390, 260, 130, 0]
        assert all(r["text"].startswith("Print Status") and "\nComments: " in r["text"] for r in kept)
        assert "another 10%" in kept[1]["because"] and not any(r["on_screen"] for r in kept)
        assert set(kept[0]) == {"id", "because", "percent", "layer", "text", "seconds_ago", "on_screen"}

    def test_only_a_surface_says_which_ones_it_drew(self, bench: _Bench) -> None:
        bench.starts()
        kept = self._handed(bench, 10, 20, 30)
        assert report_clock.reached(bench.printer, [kept[1]["id"], "no such report"], "panel") == 1
        assert report_clock.reached(bench.printer, [kept[1]["id"]], "panel") == 0
        assert [r["on_screen"] for r in report_clock.reports_for_screen(bench.printer)] == [False, True, False]

    def test_a_report_read_outside_the_wait_is_not_among_them(self, bench: _Bench) -> None:
        bench.starts()
        self._handed(bench, 10)
        bench.is_asked_about()
        assert [r["percent"] for r in report_clock.reports_for_screen(bench.printer)] == [10]

    def test_the_newest_twelve_stay(self, bench: _Bench) -> None:
        bench.starts()
        for number in range(15):
            handed = report_clock.handed(bench.printer, bench.printer.get_state(), bench.printer.get_job(), f"report {number}")
            assert handed is not None and handed["text"] == f"report {number}"
        assert [r["text"] for r in report_clock.reports_for_screen(bench.printer)] == [f"report {n}" for n in range(3, 15)]
        assert [r["text"] for r in report_clock.reports_for_screen(bench.printer, limit=2)] == ["report 13", "report 14"]

    def test_they_outlast_the_print_and_go_when_another_begins(self, bench: _Bench) -> None:
        bench.starts()
        self._handed(bench, 90)
        bench.run = PrinterStatus.IDLE
        bench.later(60, percent=100, layer=20)
        assert bench.waits()["outcome"] == "completed"
        assert [r["percent"] for r in report_clock.reports_for_screen(bench.printer)] == [90]
        bench.starts()
        assert report_clock.reports_for_screen(bench.printer) == []


    def test_a_print_that_ends_while_its_last_report_is_written_keeps_the_earlier_ones(
        self, bench: _Bench, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        bench.starts()
        self._handed(bench, 80, 90)
        write = server.monitor_print

        def _ends_first(**kw: Any) -> Any:
            bench.run = PrinterStatus.IDLE
            return write(**kw)

        monkeypatch.setattr(server, "monitor_print", _ends_first)
        assert [r["percent"] for r in self._handed(bench, 100)] == [80, 90, 100]


class TestAPlanThatComesAfterTheStart:
    PLAN: dict[str, Any] = {
        "say_once": "I'll look at the first layer and at the bridge over the slot.",
        "finish": {"says": "One look at the finished part.", "look": "end"},
        "checkpoints": [
            {"id": "a", **FIRST_LAYER, "bad": ["plastic dragging behind the nozzle"]},
            {"id": "b", "layer": 6, "look": "the bridge over the slot", "camera": True},
            {"id": "end", "layer": 20, "look": "the finished part", "camera": True},
        ],
    }
    SAID = "The looks made for this part have arrived. I'll look at the first layer and at the bridge over the slot."
    BASIC: dict[str, Any] = {"layer": 3, "look": "early layers holding to the bed", "camera": True}

    def test_its_looks_take_the_place_of_the_basic_ones(self, bench: _Bench) -> None:
        bench.starts(self.BASIC)
        bench.later(30, percent=0, layer=0)
        assert report_clock.adopt(bench.printer, self.PLAN) is True
        bench.later(300, percent=4, layer=1)
        told = bench.waits()["look"]
        assert [point["id"] for point in told] == ["a"] and told[0]["bad"] == ["plastic dragging behind the nozzle"]
        bench.later(300, percent=8, layer=20)
        assert [point["id"] for point in bench.waits()["look"]] == ["b"]

    def test_a_look_at_a_layer_already_printed_is_left_out(self, bench: _Bench) -> None:
        bench.starts(self.BASIC)
        bench.later(300, percent=2, layer=4)
        bench.waits()
        assert report_clock.adopt(bench.printer, self.PLAN) is True
        bench.later(RIDES_S, percent=3, layer=5)
        assert bench.waits()["outcome"] == "timeout"
        bench.later(60, percent=4, layer=6)
        assert [point["id"] for point in bench.waits()["look"]] == ["b"]

    def test_the_layer_of_the_job_before_leaves_no_look_out(self, bench: _Bench) -> None:
        """Just after a start the printer can still name where the last print ended."""
        bench.starts(self.BASIC)
        bench.later(20, percent=100, layer=20)
        bench.waits()
        assert report_clock.adopt(bench.printer, self.PLAN) is True
        bench.later(20, percent=0, layer=0)
        bench.waits()
        bench.later(300, percent=1, layer=1)
        assert [point["id"] for point in bench.waits()["look"]] == ["a"]

    def test_the_next_wait_tells_its_opening_words_once(self, bench: _Bench) -> None:
        bench.starts(self.BASIC)
        report_clock.adopt(bench.printer, self.PLAN)
        bench.later(30, percent=0, layer=0)
        told = bench.waits()
        assert told["outcome"] == "timeout" and told["plan_arrived"] == self.SAID
        assert "Tell the person `plan_arrived` as written" in told["next"] and "await_print_completion(" in told["next"]
        after = bench.waits()
        assert "plan_arrived" not in after and after["next"].startswith("Say nothing")

    def test_a_report_that_is_due_brings_them_too(self, bench: _Bench) -> None:
        bench.starts(self.BASIC)
        report_clock.adopt(bench.printer, self.PLAN)
        bench.later(REPORT_EVERY_S, percent=1, layer=0)
        told = bench.waits()
        assert told["outcome"] == "report_due" and told["plan_arrived"] == self.SAID
        assert told["next"].startswith("First tell the person `plan_arrived` as written. ")
        assert "whole `report`" in told["next"]

    def test_a_person_who_asked_for_the_end_only_is_not_told(self, bench: _Bench) -> None:
        bench.starts(self.BASIC)
        assert report_clock.adopt(bench.printer, self.PLAN) is True
        bench.later(30, percent=0, layer=0)
        assert "plan_arrived" not in bench.waits(report_every_minutes=0)

    def test_a_person_who_said_to_stop_watching_is_not_told_and_gets_no_look_of_it(self, bench: _Bench) -> None:
        bench.starts(self.BASIC)
        bench.later(30, percent=0, layer=0)
        bench.waits()
        assert server.await_print_completion(stop_watching=True)["outcome"] == "stopped"
        assert report_clock.adopt(bench.printer, self.PLAN) is False
        bench.later(300, percent=4, layer=1)
        told = bench.waits()
        assert "look" not in told and "plan_arrived" not in told

    def test_it_changes_nothing_without_a_print_started_here_and_a_look_to_come(self, bench: _Bench) -> None:
        assert report_clock.adopt(bench.printer, self.PLAN) is False
        bench.later(30, percent=30, layer=1)
        bench.waits()
        assert report_clock.adopt(bench.printer, self.PLAN) is False
        bench.starts(self.BASIC)
        for nothing in (None, {}, {"say_once": "Nothing to look at.", "checkpoints": []}):
            assert report_clock.adopt(bench.printer, nothing) is False
        bench.later(300, percent=2, layer=3)
        told = bench.waits()
        assert [point["look"] for point in told["look"]] == [self.BASIC["look"]] and "plan_arrived" not in told


class TestAPrintStillGettingReady:
    def test_no_look_counts_from_a_percent_that_climbs_at_layer_0(self, bench: _Bench) -> None:
        """Nine minutes of a start routine with the printer's own percent climbing."""
        since_plastic = {"at_s": 60, "relative_to": "first_plastic", "camera": True}
        bench.starts({**since_plastic, "layer": 1, "look": "first layer"}, {**since_plastic, "look": "a minute in"})
        for minute in range(1, 10):
            bench.later(60, percent=minute, layer=0)
            assert "look" not in bench.waits(), minute
        bench.later(15, percent=9, layer=1)
        assert "look" not in bench.waits()
        bench.later(60, percent=9, layer=1)
        assert [point["look"] for point in bench.waits()["look"]] == ["first layer", "a minute in"]

    def test_a_printer_that_names_no_layer_counts_from_its_first_percent_with_its_heaters_up(self, bench: _Bench) -> None:
        bench.job = {"completion": 0.0}
        bench.starts({"at_s": 60, "relative_to": "first_plastic", **FIRST_LAYER})
        bench.state["tool_temp_actual"] = 90.0
        for percent in (1, 2, 3):
            bench.later(100, percent=percent)
            assert "look" not in bench.waits(), percent
        bench.state["tool_temp_actual"] = 220.0
        bench.later(15, percent=3)
        assert "look" not in bench.waits()
        bench.later(60, percent=4)
        assert [point["look"] for point in bench.waits()["look"]] == ["first layer"]

    def test_a_layer_of_0_beside_no_number_of_layers_holds_no_look_back(self, bench: _Bench) -> None:
        """A file that carries no layer numbers leaves the printer at layer 0 from end to end."""
        bench.job = {"completion": 0.0, "current_layer": 0, "total_layers": 0}
        bench.starts({"at_s": 60, "relative_to": "first_plastic", **FIRST_LAYER})
        bench.later(130, percent=2)
        assert "look" not in bench.waits()
        bench.later(60, percent=3)
        assert [point["look"] for point in bench.waits()["look"]] == ["first layer"]


class TestWhatTheCommentClaims:
    NO_FAULT_READ = "The printer reports no fault and its heaters are on target. Kiln has not judged the picture."

    def test_a_quiet_print_is_told_what_was_read_and_what_was_not(self, bench: _Bench, monkeypatch: pytest.MonkeyPatch) -> None:
        bench.later(60, percent=40, layer=8)
        assert bench.comment() == self.NO_FAULT_READ
        hot = "The bed is at 117°C, hotter than the 110°C this printer is made for."
        monkeypatch.setattr("kiln.safety_profiles.hotter_than_made_for", lambda *a: hot)
        assert bench.comment() == hot

    @pytest.mark.parametrize("percent", [10, 60, 95])
    def test_at_layer_0_the_print_has_only_started_whatever_the_percent_reads(self, bench: _Bench, percent: int) -> None:
        bench.later(60, percent=percent, layer=0)
        assert bench.comment() == "Print just started."

    @pytest.mark.parametrize("unread", [
        {"tool_temp_actual": None}, {"bed_temp_actual": None, "bed_temp_target": None},
        {"tool_temp_actual": 250.0, "tool_temp_target": 140.0, "reported_stage": {"number": 14, "plan": [2, 14]}},
    ], ids=["no_nozzle_reading", "no_bed_reading", "cooling_down_in_its_own_start_up"])
    def test_heaters_are_called_on_target_only_when_they_were_read_there(self, bench: _Bench, unread: dict[str, Any]) -> None:
        bench.state.update(unread)
        bench.job = {"completion": 40.0}
        assert bench.comment() == "The printer reports no fault. Kiln has not judged the picture."

    def test_a_printer_that_names_a_fault_is_never_said_to_report_none(self, bench: _Bench) -> None:
        bench.state["faults"] = [{"code": "0C00-0300-0002-0010"}]
        bench.later(60, percent=40, layer=8)
        assert bench.comment() == "The printer reports a fault: see Errors. Kiln has not judged the picture."
