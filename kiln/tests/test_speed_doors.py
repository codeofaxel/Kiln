"""The two speed doors a served tool may ask this computer to run.

``set_speed_profile(percent=)`` is the feedrate override every FDM firmware
has, with a Bambu's presets standing in where that is all the firmware
takes; ``set_speed_profile(profile=)`` names a preset outright.
``run_speed_schedule`` starts, reports and stops the layer-speed runner for
one printer.  Neither judges a speed: that is the served tools' part.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

import pytest

from kiln import server
from kiln.printers.base import CommandVerdict, JobProgress, PrinterState, PrinterStatus


class _Printer:
    name = "fake"

    def __init__(self, state=PrinterStatus.PRINTING):
        self.state = state
        self.sent: list[str] = []
        self.presets: list[str] = []

    def get_state(self):
        return PrinterState(state=self.state, connected=True, tool_temp_actual=200.0,
                            tool_temp_target=200.0, bed_temp_actual=60.0, bed_temp_target=60.0)

    def get_job(self):
        return JobProgress(file_name="part.gcode", completion=10.0, current_layer=3, total_layers=50, job_id="j1")

    def send_gcode(self, commands):
        self.sent.extend(commands)
        return CommandVerdict.accepted_only("sent")


class BambuPrinter(_Printer):
    def set_speed_profile(self, profile):
        self.presets.append(profile)
        return CommandVerdict.accepted_only("set")


@pytest.fixture
def printer(monkeypatch):
    p = _Printer()
    monkeypatch.setattr(server, "_resolve_control_target", lambda name: (p, name or "default"))
    monkeypatch.setattr(server, "_check_auth", lambda scope: None)
    monkeypatch.setattr(server, "_check_rate_limit", lambda name: None)
    monkeypatch.setattr(server, "_speed_schedule_runs", {})
    return p


def _until(done: Callable[[], object]) -> None:
    """Return once *done*, which another thread brings about, holds."""
    by = time.monotonic() + 30.0
    while not done():
        assert time.monotonic() < by, "it never happened"
        time.sleep(0.005)


class TestSetSpeedProfile:
    def test_a_percentage_goes_out_as_the_feedrate_command(self, printer):
        answer = server.set_speed_profile(percent=115, printer_name="voron")
        assert answer["success"] is True and answer["percent"] == 115
        assert printer.sent == ["M220 S115"] and "preset" not in answer

    def test_a_bambu_takes_the_nearest_preset_and_says_so(self, monkeypatch):
        p = BambuPrinter()
        monkeypatch.setattr(server, "_resolve_control_target", lambda name: (p, "default"))
        monkeypatch.setattr(server, "_check_auth", lambda scope: None)
        monkeypatch.setattr(server, "_check_rate_limit", lambda name: None)
        answer = server.set_speed_profile(percent=115)
        assert p.presets == ["sport"] and p.sent == []
        assert answer["preset"] == "sport" and answer["percent_actual"] == 124

    @pytest.mark.parametrize("percent", [5, 400, "fast", True])
    def test_out_of_bounds_is_refused_before_the_printer_is_reached(self, printer, percent):
        answer = server.set_speed_profile(percent=percent)
        assert answer["success"] is False and answer["error"]["code"] == "VALIDATION_ERROR"
        assert printer.sent == []

    def test_a_preset_by_name_still_works(self, monkeypatch):
        p = BambuPrinter()
        monkeypatch.setattr(server, "_resolve_adapter", lambda name: p)
        monkeypatch.setattr(server, "_check_auth", lambda scope: None)
        monkeypatch.setattr(server, "_check_rate_limit", lambda name: None)
        answer = server.set_speed_profile(profile="sport")
        assert p.presets == ["sport"] and answer["profile"] == "sport" and "percent" not in answer

    def test_a_preset_on_a_printer_without_presets_points_at_percent(self, printer, monkeypatch):
        monkeypatch.setattr(server, "_resolve_adapter", lambda name: printer)
        answer = server.set_speed_profile(profile="sport")
        assert answer["error"]["code"] == "UNSUPPORTED" and "percent" in answer["error"]["message"]

    @pytest.mark.parametrize("kwargs", [{}, {"profile": "sport", "percent": 115}, {"profile": ""}])
    def test_exactly_one_of_profile_or_percent(self, printer, kwargs):
        answer = server.set_speed_profile(**kwargs)
        assert answer["error"]["code"] == "VALIDATION_ERROR" and printer.sent == []


class TestRunSpeedSchedule:
    SCHEDULE = [{"from_layer": 1, "to_layer": 5, "speed_percent": 100}, {"from_layer": 6, "to_layer": 9, "speed_percent": 140}]

    def test_run_status_stop(self, printer):
        started = server.run_speed_schedule(self.SCHEDULE, printer_name="voron")
        assert started["success"] is True and started["active"] is True
        _until(lambda: server.run_speed_schedule(printer_name="voron", action="status")["applied"])
        status = server.run_speed_schedule(printer_name="voron", action="status")
        assert status["active"] is True and status["applied"] == [{"layer": 3, "speed_percent": 100}]
        stopped = server.run_speed_schedule(printer_name="voron", action="stop")
        assert stopped["active"] is False and "left the speed as it was" in stopped["message"]
        assert server.run_speed_schedule(printer_name="voron", action="status")["active"] is False
        assert printer.sent == ["M220 S100"]

    def test_a_new_schedule_replaces_the_running_one(self, printer):
        server.run_speed_schedule(self.SCHEDULE, printer_name="voron")
        first = server._speed_schedule_runs["voron"]
        server.run_speed_schedule([{"from_layer": 1, "to_layer": 9, "speed_percent": 80}], printer_name="voron")
        assert not first.thread.is_alive() and server._speed_schedule_runs["voron"] is not first
        server.run_speed_schedule(printer_name="voron", action="stop")

    @pytest.mark.parametrize(("name", "said"), [("part.gcode", "part.gcode"), (None, "gives it no name")])
    def test_the_reply_names_the_print_it_is_for_as_the_printer_does(self, name, said, printer, monkeypatch):
        monkeypatch.setattr(printer, "get_job", lambda: JobProgress(file_name=name, completion=10.0, current_layer=3))
        assert said in server.run_speed_schedule(self.SCHEDULE)["message"]
        server.run_speed_schedule(action="stop")

    def test_a_malformed_schedule_or_an_idle_printer_is_refused(self, printer):
        bad = server.run_speed_schedule([{"from_layer": 5, "to_layer": 1, "speed_percent": 100}])
        assert bad["error"]["code"] == "VALIDATION_ERROR"
        printer.state = PrinterStatus.IDLE
        answer = server.run_speed_schedule(self.SCHEDULE)
        assert answer["error"]["code"] == "VALIDATION_ERROR" and "not printing" in answer["error"]["message"]
        assert server.run_speed_schedule(action="dance")["error"]["code"] == "VALIDATION_ERROR"


class TestAScheduleAskedForRightAfterAStart:
    """The tool's own reply while the printer still shows the print before."""

    @pytest.fixture
    def just_started(self, printer, monkeypatch):
        """``just_started(shows)``: Kiln has just started bracket.gcode, and the printer shows each of *shows* in turn.
        One that is called is something that happens before the next is shown."""
        from kiln import monitor_twin, speed_schedule_runner

        monkeypatch.setattr(speed_schedule_runner, "CATCH_UP_LOOK_S", 0.001, raising=False)

        def go(*shows: JobProgress | Callable[[], object]) -> _Printer:
            left = list(shows)

            def get_job() -> JobProgress:
                shown = left.pop(0) if len(left) > 1 else left[0]
                if callable(shown):
                    shown()
                    return get_job()
                return shown

            monkeypatch.setattr(printer, "get_job", get_job)
            monitor_twin.note_print_started("fake", "bracket.gcode")
            return printer

        yield go
        server.run_speed_schedule(action="stop")

    LAST = JobProgress(file_name="yesterday.gcode", completion=100.0, current_layer=100, total_layers=100, job_id="1")
    THIS = JobProgress(file_name="bracket.gcode", completion=3.0, current_layer=1, total_layers=50, job_id="2")
    WHOLE = [{"from_layer": 1, "to_layer": 5, "speed_percent": 80}, {"from_layer": 6, "to_layer": 100, "speed_percent": 140}]

    def test_it_runs_on_the_print_that_was_started(self, just_started):
        printer = just_started(self.LAST, self.LAST, self.THIS)
        answer = server.run_speed_schedule(self.WHOLE)
        assert answer["success"] is True and answer["active"] is True
        _until(lambda: printer.sent)
        assert printer.sent == ["M220 S80"]
        assert server.run_speed_schedule(action="status")["active"] is True

    def test_a_print_that_is_not_shown_starts_nothing_and_the_reply_says_why_and_what_to_do(self, just_started, monkeypatch):
        from kiln import speed_schedule_runner

        monkeypatch.setattr(speed_schedule_runner, "CATCH_UP_S", 0.05, raising=False)
        printer = just_started(self.LAST)
        answer = server.run_speed_schedule(self.WHOLE)
        error = answer["error"]
        assert answer["success"] is False and error["code"] == "PRINT_NOT_SHOWN_YET" and error["retryable"] is True
        assert "still showing" in error["message"] and "yesterday.gcode" in error["message"]
        assert "bracket.gcode" in error["message"] and error["message"].endswith("Ask again in a minute.")
        assert printer.sent == [] and server._speed_schedule_runs == {}
        assert "No speed schedule is running" in server.run_speed_schedule(action="status")["message"]

    def test_a_malformed_schedule_is_said_without_a_wait(self, just_started, monkeypatch):
        from kiln import speed_schedule_runner

        just_started(self.LAST)
        monkeypatch.setattr(speed_schedule_runner.time, "sleep", lambda _s: pytest.fail("waited"))
        answer = server.run_speed_schedule([{"from_layer": 5, "to_layer": 1, "speed_percent": 100}])
        assert answer["error"]["code"] == "VALIDATION_ERROR"

    @pytest.mark.parametrize("afterwards", [THIS, LAST], ids=["the print is shown", "it never is"])
    def test_a_stop_while_it_waits_calls_it_off_and_both_replies_say_so(self, afterwards, just_started):
        stopped = []
        printer = just_started(
            self.LAST, lambda: stopped.append(server.run_speed_schedule(action="stop")), afterwards,
        )
        answer = server.run_speed_schedule(self.WHOLE)
        assert "bracket.gcode" in stopped[0]["message"] and "is canceled" in stopped[0]["message"]
        assert answer["success"] is False and "stopped before it began" in answer["error"]["message"]
        assert answer["error"]["code"] == "SPEED_SCHEDULE_CALLED_OFF" and answer["error"]["retryable"] is False
        assert printer.sent == [] and server._speed_schedule_runs == {}
        assert "No speed schedule is running" in server.run_speed_schedule(action="status")["message"]

    def test_asked_again_while_it_waits_only_the_newer_one_runs_and_stop_ends_it(self, just_started):
        def running() -> list[threading.Thread]:
            return [t for t in threading.enumerate() if t.name == "kiln-speed-schedule" and t not in others]

        newer, others = [], threading.enumerate()
        printer = just_started(
            self.LAST, lambda: newer.append(server.run_speed_schedule([{"from_layer": 1, "to_layer": 50, "speed_percent": 90}])),
            self.LAST, self.THIS,
        )
        older = server.run_speed_schedule(self.WHOLE)
        assert newer[0]["active"] is True and len(running()) == 1
        assert older["success"] is False and "newer speed schedule" in older["error"]["message"]
        assert older["error"]["code"] == "SPEED_SCHEDULE_CALLED_OFF" and older["error"]["retryable"] is False
        _until(lambda: printer.sent)
        assert "stopped" in server.run_speed_schedule(action="stop")["message"]
        assert running() == [] and server._speed_schedule_runs == {} and printer.sent == ["M220 S90", "M220 S100"]

    def test_asked_how_it_is_going_while_it_waits_the_reply_says_what_for(self, just_started):
        told, malformed = [], [{"from_layer": 5, "to_layer": 1, "speed_percent": 100}]
        just_started(
            self.LAST, lambda: told.append(server.run_speed_schedule(malformed)),
            self.LAST, lambda: told.append(server.run_speed_schedule(action="status")), self.THIS,
        )
        answer = server.run_speed_schedule(self.WHOLE)
        refused, status = told
        assert refused["error"]["code"] == "VALIDATION_ERROR"
        assert status["active"] is False and status["waiting"] is True
        assert "waiting for the printer to show" in status["message"] and "bracket.gcode" in status["message"]
        assert answer["success"] is True and answer["active"] is True, "a malformed one took its place"
        assert "waiting" not in server.run_speed_schedule(action="status")

    @pytest.mark.parametrize(
        "shown", [THIS, JobProgress(completion=3.0, current_layer=1, total_layers=50)],
        ids=["the printer names it", "the printer gives it no name"],
    )
    def test_the_reply_names_the_print_kiln_started(self, shown, just_started):
        just_started(shown)
        assert "bracket.gcode" in server.run_speed_schedule(self.WHOLE)["message"]
