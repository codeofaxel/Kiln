"""A person can have print reports come with a camera picture only at key moments.

Until they ask, every report names its still for the agent, as before.  Once
they do, a report with nothing new since the last one comes without it, its
words unchanged.  The first layer, every other checkpoint, a fault, a pause, a
resume, a change of speed, an edit, anything else Kiln does to the print, the
end and any look they ask for keep theirs, and so does every report where Kiln
cannot tell whether something changed.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml
from mcp.types import CallToolResult, TextContent

from kiln import local_monitor, report_clock, watch_plan
from kiln.cli import config
from kiln.printers.base import JobProgress, PrinterCapabilities, PrinterState, PrinterStatus

STILL = "/tmp/kiln_monitor_abc123def456.jpg"
REPORT = f"Print Status — 12% complete\n- Layer: 5 / 40\nCamera: {STILL}\nComments: none."
SAVED = {"active_printer": "a1", "printers": {"a1": {"type": "bambu", "host": "10.0.0.2"}}, "settings": {"timeout": 45}}


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    from kiln.server import _tool_limiter

    c = _Clock()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(report_clock, "_now", c)
    monkeypatch.setattr(_tool_limiter, "check", lambda *a, **kw: None)
    config._write_config_file(config.get_config_path(), SAVED)
    report_clock._reset_for_tests()
    yield c
    report_clock._reset_for_tests()


def _state(run: PrinterStatus = PrinterStatus.PRINTING, **kw: Any) -> PrinterState:
    """A printer that says how it is set, unless *kw* says otherwise."""
    return PrinterState(connected=True, state=run, **{**SET, **kw})


SET = {
    "speed_profile": "standard", "speed_magnitude": 100, "tool_temp_actual": 220.0, "tool_temp_target": 220.0,
    "bed_temp_actual": 60.0, "bed_temp_target": 60.0, "cooling_fan_speed": 100,
}


NO_SPEED = {"speed_profile": None, "speed_magnitude": None}


def _adapter(*readings: tuple[PrinterState, float | None], serial: str = "W1") -> mock.MagicMock:
    a = mock.MagicMock()
    a.name, a.serial, a.capabilities = "bench", serial, PrinterCapabilities(can_snapshot=True)
    a.get_snapshot.return_value = b"\xff\xd8" + b"0" * 200
    left = list(readings)
    seen = [left[0]]

    def _next() -> PrinterState:
        seen[0] = left.pop(0) if len(left) > 1 else left[0]
        return seen[0][0]

    a.get_state.side_effect = _next
    a.get_job.side_effect = lambda: JobProgress(file_name="part.gcode", completion=seen[0][1])
    return a


def _call(adapter: Any, **kw: Any) -> dict[str, Any]:
    from kiln import server

    with (
        mock.patch("kiln.server._get_adapter", return_value=adapter),
        mock.patch("kiln.hardware_stops.observe", return_value=None),
        mock.patch("kiln.server.monitor_print", return_value=REPORT),
    ):
        return server.await_print_completion(**{"timeout": 3, "poll_interval": 1, **kw})


def _followed(first: PrinterState | None = None, adapter: Any = None) -> Any:
    """A print whose report at 14% was handed over on the reading *first*."""
    a = adapter or _adapter((first or _state(), 14))
    report_clock.handed(a, first or _state(), JobProgress(file_name="part.gcode", completion=14))
    return a


def _steady(a: Any, clock: _Clock, seconds: float) -> None:
    """*seconds* of the same print, read every minute."""
    end = clock.now + seconds
    while clock.now < end:
        clock.now = min(end, clock.now + 60)
        report_clock.look(a, _state(), JobProgress(file_name="part.gcode", completion=14))


def _next_report(a: Any, now: PrinterState | None = None, *before: PrinterState, **kw: Any) -> dict[str, Any]:
    """The report at 25%, after the readings *before* it."""
    for state in before:
        report_clock.look(a, state, JobProgress(file_name="part.gcode", completion=15))
    b = _adapter((now or _state(), 25), serial=a.serial)
    return _call(b, **kw)


def _in_between() -> dict[str, Any]:
    return _next_report(_followed())


def _at_the_first_layer(clock: _Clock) -> dict[str, Any]:
    a = _adapter((_state(), 1), serial="W2")
    report_clock.begin(a, watch_plan.build_watch_plan())
    report_clock.look(a, _state(), JobProgress(completion=1))
    clock.now += 120
    return _call(a)


def _on_a_fault() -> dict[str, Any]:
    fault = _state(faults=[{"code": "0300_0100"}])
    return _call(_adapter((_state(), 5), (_state(), 5), (fault, 5), serial="W3"))


def _has_its_picture(out: dict[str, Any]) -> None:
    assert out["outcome"] == "report_due"
    assert out["live_monitor"]["snapshot_file"] == STILL
    assert out["live_monitor"]["snapshot_note"] == local_monitor.AGENT_STILL_LINE.format(path=STILL)
    assert "pictures_note" not in out["live_monitor"] and "what the camera shows" in out["next"]


def _choose(choice: str) -> dict[str, Any]:
    return _call(_adapter((_state(), 5), serial="ASK"), pictures=choice)


class TestUntilThePersonAsks:
    def test_every_report_has_its_picture(self, clock: _Clock) -> None:
        for out in (_in_between(), _at_the_first_layer(clock), _on_a_fault()):
            _has_its_picture(out)

    def test_a_report_is_this_and_nothing_else(self) -> None:
        out = _in_between()
        assert out.pop("elapsed_seconds") >= 0
        assert out == {
            "success": True,
            "outcome": "report_due",
            "because": "another 11% of the print is done",
            "state": "printing",
            "completion": 25,
            "report": (
                f"Print Status — 12% complete\n- Layer: 5 / 40\n{local_monitor.CAMERA_LINES['none']}\n"
                f"Comments: none.\n{local_monitor.LIVE_MONITOR_LINES['none']}"
            ),
            "live_monitor": {
                **local_monitor._live_monitor_block("none"),
                "snapshot_file": STILL,
                "snapshot_note": local_monitor.AGENT_STILL_LINE.format(path=STILL),
            },
            "next": (
                "Show the person the whole `report` now, as written, then one line on what the camera shows, from the "
                "still in live_monitor.snapshot_file when there is one. Then call await_print_completion(timeout=3) again."
            ),
        }

    def test_an_ending_names_the_call_that_brings_its_picture(self) -> None:
        """Not "an ending needs no next step": with none, whether the last look happens is left to the agent."""
        out = _call(_adapter((_state(PrinterStatus.IDLE), 100)))
        assert out["outcome"] == "completed"
        assert "monitor_print()" in out["next"] and "still" in out["next"]


class TestOnlyAtKeyMoments:
    def test_a_report_in_between_has_no_picture_and_the_same_words(self) -> None:
        before = _in_between()
        _choose("key_moments")
        report_clock._reset_for_tests()
        after = _in_between()
        assert after["report"] == before["report"]
        assert "snapshot_file" not in after["live_monitor"] and "snapshot_note" not in after["live_monitor"]
        assert after["live_monitor"]["pictures_note"] == local_monitor.NO_STILL_LINE
        assert STILL not in str(after) and "add no camera line" in after["next"]
        assert "await_print_completion(timeout=" in after["next"]

    def test_the_first_layer_keeps_its_picture(self, clock: _Clock) -> None:
        _choose("key_moments")
        out = _at_the_first_layer(clock)
        assert [c["look"] for c in out["look"]] == ["first layer"]
        _has_its_picture(out)

    def test_a_fault_while_it_prints_keeps_its_picture(self) -> None:
        _choose("key_moments")
        out = _on_a_fault()
        assert "something new" in out["because"]
        _has_its_picture(out)

    def test_a_queued_jobs_pause_keeps_its_picture(self) -> None:
        from kiln.queue import JobStatus

        _choose("key_moments")
        a = _adapter((_state(), 5), (_state(PrinterStatus.PAUSED), 5), serial="W4")
        queue = mock.MagicMock()
        queue.get_job.return_value = mock.MagicMock(status=JobStatus.PRINTING, printer_name=None)
        with (
            mock.patch("kiln.server._get_queue", return_value=queue),
            mock.patch("kiln.server._resolve_adapter", return_value=a),
        ):
            report_clock.look(a, _state(), JobProgress(completion=5))
            out = _call(a, job_id="j1")
        assert out["because"] == "the print paused"
        _has_its_picture(out)

    def test_a_pause_sends_the_agent_to_a_report_that_has_one(self) -> None:
        _choose("key_moments")
        out = _call(_adapter((_state(), 5), (_state(), 5), (_state(PrinterStatus.PAUSED), 5)))
        assert out["outcome"] == "paused" and "monitor_print()" in out["next"]

    def test_the_end_names_the_call_that_brings_its_picture(self) -> None:
        _choose("key_moments")
        out = _call(_adapter((_state(PrinterStatus.IDLE), 100)))
        assert out["outcome"] == "completed"
        assert "monitor_print()" in out["next"] and "still" in out["next"]

    def test_a_printer_out_of_reach_is_offered_no_picture(self) -> None:
        _choose("key_moments")
        gone = PrinterState(connected=False, state=PrinterStatus.OFFLINE)
        said = _call(_adapter((gone, 5)))
        assert "monitor_print" not in said["next"] and "still" not in said["next"]

    def test_a_look_kilns_servers_chose_keeps_its_picture(self, clock: _Clock) -> None:
        from kiln._pro_watch_plan_bridge import _checkpoint

        _choose("key_moments")
        for sees in (True, False):
            point = _checkpoint({
                "id": "a", "why": "the bridge over the slot", "when": {"seconds": 900, "layer": 60},
                "camera_can_see": {"answer": sees, "why": "x"},
            })
            assert point is not None and point["camera"] is sees
            a = _adapter((_state(), 14), serial=f"S{sees}")
            report_clock.begin(a, {"checkpoints": [point]})
            report_clock.handed(a, _state(), JobProgress(file_name="part.gcode", completion=14))
            _steady(a, clock, 901)
            a.get_job.side_effect = lambda: JobProgress(file_name="part.gcode", completion=15, current_layer=61)
            out = _call(a)
            assert len(out["look"]) == 1
            _has_its_picture(out)

    def test_a_look_the_person_asks_for_has_its_picture(self) -> None:
        from kiln import server

        _choose("key_moments")
        a = _adapter((_state(), 40))
        with mock.patch("kiln.server._get_adapter", return_value=a):
            said = server.monitor_print()
        assert isinstance(said, str)
        inner, sc = CallToolResult(content=[TextContent(type="text", text=said)]), {}
        local_monitor._say_live_monitor(inner, sc, "none")
        path = sc["live_monitor"]["snapshot_file"]
        assert Path(path).is_file()
        assert local_monitor.AGENT_STILL_LINE.format(path=path) in inner.content[0].text


def _speed(name: str, percent: int, **kw: Any) -> PrinterState:
    return _state(speed_profile=name, speed_magnitude=percent, **kw)


class TestAChangeSinceTheLastReport:
    """Each of these is a report with no checkpoint and no fault to say."""

    @pytest.fixture(autouse=True)
    def _key_moments(self) -> None:
        _choose("key_moments")

    def test_the_same_speed_is_no_change(self) -> None:
        out = _next_report(_followed(_speed("standard", 100)), _speed("standard", 100), _speed("standard", 100))
        assert out["live_monitor"]["pictures_note"] == local_monitor.NO_STILL_LINE

    @pytest.mark.parametrize("now", [_speed("sport", 124), _speed("standard", 80), _state(**NO_SPEED)])
    def test_another_speed_however_it_was_set(self, now: PrinterState) -> None:
        _has_its_picture(_next_report(_followed(_speed("standard", 100)), now))

    def test_a_speed_that_changed_and_came_back(self) -> None:
        steady = _speed("standard", 100)
        _has_its_picture(_next_report(_followed(steady), steady, _speed("silent", 50), steady))

    def test_a_pause_and_a_resume(self) -> None:
        _has_its_picture(_next_report(_followed(), None, _state(PrinterStatus.PAUSED), _state()))

    def test_a_fault_that_cleared(self) -> None:
        _has_its_picture(_next_report(_followed(_state(faults=[{"code": "0300_0100"}]))))

    def test_a_note_the_printer_added(self) -> None:
        _has_its_picture(_next_report(_followed(), _state(fault_note="The door is open.")))

    def test_a_time_kiln_heard_nothing(self) -> None:
        _has_its_picture(_next_report(_followed(), None, _state(PrinterStatus.STALE)))

    def test_the_first_report_kiln_gives_of_a_print(self) -> None:
        a = _adapter((_state(), 3))
        report_clock.look(a, _state(), JobProgress(completion=3))
        _has_its_picture(_next_report(a))

    @pytest.mark.parametrize("now", [
        {"tool_temp_target": 225.0}, {"bed_temp_target": 0.0}, {"chamber_temp_target": 40.0}, {"cooling_fan_speed": 0},
        {"aux_fan_speed": 50}, {"chamber_fan_speed": 50},
    ])
    def test_a_setting_another_kiln_or_a_person_changed(self, now: dict[str, Any]) -> None:
        """Nothing was sent from here: only what the printer reports is different."""
        a = _followed()
        _has_its_picture(_next_report(a, _state(**now)))
        assert "snapshot_file" not in _call(_adapter((_state(**now), 40), serial=a.serial))["live_monitor"]

    @pytest.mark.parametrize("name", ["tool_temp_target", "bed_temp_target", "cooling_fan_speed"])
    def test_a_printer_that_leaves_a_setting_out(self, name: str) -> None:
        a = _followed(_state(**{name: None}))
        for percent in (25, 40):
            _has_its_picture(_call(_adapter((_state(**{name: None}), percent), serial=a.serial)))

    @pytest.mark.parametrize("now", [
        {"temperature_note": "x"}, {"tool_temp_note": "x"}, {"chamber_note": "x"}, {"cause": "x"}, {"remedy": "x"},
        {"fault_remedy": "x"}, {"active_tool": 1}, {"changing_tool": True}, {"reported_stage": {"number": 4, "plan": None}},
    ])
    def test_something_new_the_printer_says(self, now: dict[str, Any]) -> None:
        _has_its_picture(_next_report(_followed(), _state(**now)))

    @pytest.mark.parametrize("cold", [{"tool_temp_actual": 150.0}, {"bed_temp_actual": 30.0}])
    def test_a_heater_far_under_its_setting_every_time(self, cold: dict[str, Any]) -> None:
        a = _followed(_state(**cold))
        for percent in (25, 40):
            _has_its_picture(_call(_adapter((_state(**cold), percent), serial=a.serial)))

    def test_a_heater_near_its_setting(self) -> None:
        out = _next_report(_followed(), _state(tool_temp_actual=214.0, bed_temp_actual=57.0))
        assert "snapshot_file" not in out["live_monitor"]

    def test_every_report_of_a_print_that_stays_paused(self) -> None:
        held = _state(PrinterStatus.PAUSED)
        a = _followed(held)
        for percent in (25, 40):
            _has_its_picture(_call(_adapter((held, percent), serial=a.serial)))

    def test_words_the_last_report_did_not_have(self) -> None:
        """The report's own words count, whoever they came from."""
        from kiln import server

        a = _adapter((_state(), 14))

        def _waited(percent: int, note: str | None) -> dict[str, Any]:
            b = _adapter((_state(), percent), serial=a.serial)
            with (
                mock.patch("kiln.server._get_adapter", return_value=b),
                mock.patch("kiln.hardware_stops.observe", return_value=None),
                mock.patch("kiln.server.progress_stall_note", return_value=note),
            ):
                return server.await_print_completion(timeout=3, poll_interval=1)

        report_clock.handed(a, _state(), JobProgress(file_name="part.gcode", completion=14))
        _waited(25, None)
        same, new = _waited(40, None), _waited(55, "It has not moved for 12 minutes.")
        assert "snapshot_file" not in same["live_monitor"], same["report"]
        assert "It has not moved" in new["report"] and "snapshot_file" in new["live_monitor"]
        still = _waited(70, "It has not moved for 24 minutes.")
        assert "snapshot_file" not in still["live_monitor"]

    def test_a_printer_that_never_says_its_speed(self) -> None:
        a = _followed(_state(**NO_SPEED))
        for percent in (25, 40):
            _has_its_picture(_call(_adapter((_state(**NO_SPEED), percent), serial=a.serial)))

    @pytest.mark.parametrize("said", [{"speed_profile": None}, {"speed_magnitude": None}])
    def test_a_printer_that_says_its_speed_one_way(self, said: dict[str, Any]) -> None:
        out = _next_report(_followed(_state(**said)), _state(**said))
        assert "snapshot_file" not in out["live_monitor"]

    def test_a_time_nobody_read_the_printer(self, clock: _Clock) -> None:
        a = _followed()
        clock.now += 300
        _has_its_picture(_next_report(a))

    def test_a_time_it_was_read_all_along(self, clock: _Clock) -> None:
        a = _followed()
        _steady(a, clock, 300)
        assert "snapshot_file" not in _next_report(a)["live_monitor"]

    def test_the_print_carries_on_from_another_file(self) -> None:
        a = _followed()
        a.get_job.side_effect = lambda: JobProgress(file_name="part_edited.gcode", completion=25)
        _has_its_picture(_call(a))

    def test_the_print_carries_on_as_another_job(self) -> None:
        a = _adapter((_state(), 14))
        report_clock.begin(a, watch_plan.build_watch_plan())
        report_clock.handed(a, _state(), JobProgress(file_name="part.gcode", completion=14, job_id="one"))
        a.get_job.side_effect = lambda: JobProgress(file_name="part.gcode", completion=25, job_id="two")
        _has_its_picture(_call(a))

    def test_a_checkpoint_the_report_itself_is_first_to_reach(self) -> None:
        from kiln import server

        a = _adapter((_state(), 14))
        at = {"layer": 60, "look": "the bridge over the slot", "camera": True}
        report_clock.begin(a, {"checkpoints": [at]})
        on = {"file_name": "part.gcode"}
        clock = report_clock._now
        clock.now += 130
        report_clock.handed(a, _state(), JobProgress(completion=14, current_layer=30, **on))
        a.get_job.side_effect = lambda: JobProgress(completion=25, current_layer=59, **on)

        def _written(**_: Any) -> str:
            report_clock.fetched(a, _state(), JobProgress(completion=25, current_layer=60, **on), REPORT)
            return REPORT

        with (
            mock.patch("kiln.server._get_adapter", return_value=a),
            mock.patch("kiln.hardware_stops.observe", return_value=None),
            mock.patch("kiln.server.monitor_print", side_effect=_written),
        ):
            _has_its_picture(server.await_print_completion(timeout=3, poll_interval=1))

    def test_only_the_next_report_has_it(self) -> None:
        a = _followed(_speed("standard", 100))
        _has_its_picture(_next_report(a, _speed("sport", 124)))
        b = _adapter((_speed("sport", 124), 40), serial=a.serial)
        assert "snapshot_file" not in _call(b)["live_monitor"]

    def test_a_change_the_report_itself_is_first_to_read(self) -> None:
        from kiln import server

        a = _followed(_speed("standard", 100))
        b = _adapter((_speed("standard", 100), 25), serial=a.serial)

        def _written(**_: Any) -> str:
            report_clock.fetched(b, _speed("sport", 124), JobProgress(completion=25), REPORT)
            return REPORT

        with (
            mock.patch("kiln.server._get_adapter", return_value=b),
            mock.patch("kiln.hardware_stops.observe", return_value=None),
            mock.patch("kiln.server.monitor_print", side_effect=_written),
        ):
            _has_its_picture(server.await_print_completion(timeout=3, poll_interval=1))


class TestAChangeKilnMakes:
    """Through a real adapter: every command to a printer goes by one place."""

    @pytest.fixture()
    def printer(self, monkeypatch: pytest.MonkeyPatch) -> Any:
        from kiln.printers.octoprint import OctoPrintAdapter

        _choose("key_moments")
        a = OctoPrintAdapter(host="http://10.0.0.7", api_key="k")
        monkeypatch.setattr(a, "_post", mock.MagicMock())
        monkeypatch.setattr("kiln.printers.engagement.check_command", lambda *_: None)
        monkeypatch.setattr("kiln.printer_lock.check", lambda *_: None)
        return _followed(adapter=a)

    def _judged(self, a: Any) -> bool:
        return report_clock.look(a, _state(), JobProgress(file_name="part.gcode", completion=25)).key_moment

    def test_nothing_sent_is_no_change(self, printer: Any) -> None:
        assert not self._judged(printer)

    def test_a_command_that_acts_on_the_print(self, printer: Any) -> None:
        printer.send_gcode(["M220 S80"])
        assert self._judged(printer)

    @pytest.mark.parametrize("action", [
        "set_speed_profile", "skip_objects", "pause_print", "resume_print", "start_print", "firmware_resume_print",
        "load_filament", "unload_filament", "set_tool_temp", "set_bed_temp", "set_fan", "clear_error", "send_gcode",
    ])
    def test_each_command_whether_or_not_the_printer_took_it(self, printer: Any, action: str) -> None:
        from kiln.printers.base import PrinterError, _make_engagement_gated

        def _fails(self: Any) -> None:
            raise PrinterError("no answer")

        with pytest.raises(PrinterError):
            _make_engagement_gated(action, _fails)(printer)
        assert self._judged(printer)

    @pytest.mark.parametrize("action", ["get_state", "get_snapshot", "set_light", "upload_file", "ask_printer"])
    def test_looking_and_lighting_are_not_changes(self, printer: Any, action: str) -> None:
        from kiln.printers.base import _make_engagement_gated

        _make_engagement_gated(action, lambda self: None)(printer)
        assert not self._judged(printer)

    @pytest.mark.parametrize("name", [
        "bambu.BambuAdapter", "creality.CrealityAdapter", "duet.DuetAdapter", "elegoo.ElegooAdapter",
        "moonraker.MoonrakerAdapter", "octoprint.OctoPrintAdapter", "prusalink.PrusaLinkAdapter",
        "serial_adapter.SerialPrinterAdapter",
    ])
    def test_every_kind_of_printer_goes_by_it(self, name: str) -> None:
        import importlib

        module, cls = name.split(".")
        kind = getattr(importlib.import_module(f"kiln.printers.{module}"), cls)
        for action in ("start_print", "send_gcode", "set_speed_profile", "skip_objects", "pause_print", "resume_print"):
            if hasattr(kind, action):
                assert getattr(getattr(kind, action), "_kiln_engagement_wrapped", False), action

    def test_a_print_carried_on_from_an_edited_file(self, printer: Any) -> None:
        """The edit a person asks for mid-print ends in a start of the edited file."""
        from kiln.printers.base import _make_engagement_gated

        _make_engagement_gated("start_print", lambda self, name: None)(printer, "part.gcode")
        assert self._judged(printer)


class TestSpeedsKilnRunsByHeight:
    """The real schedule runner on a printer that keeps saying the same speed."""

    @pytest.fixture()
    def paced(self) -> Any:
        from kiln import speed_schedule_runner as runner

        _choose("key_moments")
        a = _followed()
        a.set_speed_profile = None
        layer, percent = [5], [14]
        a.get_job.side_effect = lambda: JobProgress(file_name="part.gcode", completion=15, current_layer=layer[0])
        steps = [
            {"from_layer": 10, "to_layer": 19, "speed_percent": 50}, {"from_layer": 20, "to_layer": 90, "speed_percent": 100},
        ]
        run = runner.RunState(segments=runner.parse_segments(steps), printer_name=None)

        def _at(number: int) -> bool:
            """Whether the next report, after a tick at this layer, comes with a picture."""
            layer[0] = number
            with mock.patch.object(runner, "set_speed", side_effect=lambda *_: report_clock.changed(a)):
                assert runner._tick(run, a) and run.error is None
            percent[0] += 11
            on = JobProgress(file_name="part.gcode", completion=percent[0])
            told = report_clock.look(a, _state(), on)
            assert told.because
            report_clock.handed(a, _state(), on)
            return told.key_moment

        return _at

    def test_the_whole_gentle_stretch_and_the_way_back(self, paced: Any) -> None:
        assert [paced(n) for n in (0, 10, 19)] == [False, True, True]
        assert [paced(n) for n in (30, 45)] == [True, False]


class TestThePersonCanSeeIt:
    LINE = "Pictures: only at key moments. To get one with every report again, just ask."

    def _said(self) -> str:
        from kiln import server

        with mock.patch("kiln.server._get_adapter", return_value=_adapter((_state(), 40))):
            said = server.monitor_print(include_snapshot=False)
        assert isinstance(said, str)
        return said

    def test_every_report_says_so_until_it_is_turned_back(self) -> None:
        before = self._said()
        assert "Pictures:" not in before
        _choose("key_moments")
        assert self._said().splitlines() == [*before.splitlines(), self.LINE]
        assert self._said().count(self.LINE) == 1
        _choose("every_report")
        assert self._said() == before

    def test_a_report_the_wait_hands_over_says_so_too(self) -> None:
        from kiln import server

        _choose("key_moments")
        with (
            mock.patch("kiln.server._get_adapter", return_value=_adapter((_state(), 40))),
            mock.patch("kiln.hardware_stops.observe", return_value=None),
        ):
            report_clock.handed(_adapter((_state(), 14)), _state(), JobProgress(file_name="part.gcode", completion=14))
            out = server.await_print_completion(timeout=3, poll_interval=1)
        assert out["outcome"] == "report_due" and out["report"].count(self.LINE) == 1

    def test_the_answer_says_how_to_turn_it_back(self) -> None:
        said = _choose("key_moments")
        assert "To get a picture with every report again, just ask" in said["message"]
        assert "Tell the person" in said["next"]


class TestTheSetting:
    def test_asking_saves_it_at_once_and_touches_nothing_else(self) -> None:
        a = _adapter((_state(PrinterStatus.IDLE), 100))
        out = _call(a, pictures="key_moments", printer_name="a1", report_every_minutes=30)
        assert out["outcome"] == "setting_saved" and "key moments" in out["message"]
        assert "hosted connector" in out["message"] and "change of speed" in out["message"]
        assert "doesn't tell Kiln its speed" in out["message"]
        assert 'await_print_completion(printer_name="a1", timeout=3, report_every_minutes=30)' in out["next"]
        a.get_state.assert_not_called()
        kept = yaml.safe_load(config.get_config_path().read_text())
        assert kept == {**SAVED, "settings": {"timeout": 45, "report_pictures": "key_moments"}}

    def test_asked_with_stop_watching_both_are_done_and_said(self) -> None:
        out = _call(_adapter((_state(), 5), serial="BOTH"), pictures="key_moments", stop_watching=True)
        assert out["outcome"] == "stopped" and "stopped following" in out["message"]
        assert "now set to key moments" in out["message"] and config.report_pictures() == "key_moments"

    def test_it_can_be_turned_back(self) -> None:
        _choose("key_moments")
        _choose("every_report")
        _has_its_picture(_in_between())

    def test_it_survives_a_restart(self) -> None:
        _choose("key_moments")
        said = subprocess.run(
            [sys.executable, "-c", "from kiln.cli.config import report_pictures; print(report_pictures())"],
            capture_output=True, text=True, check=True, env=dict(os.environ),
        )
        assert said.stdout.strip() == "key_moments"

    def test_a_printer_saved_later_keeps_it(self) -> None:
        _choose("key_moments")
        config.save_printer("mk4", "octoprint", "http://10.0.0.9", api_key="k")
        assert config.report_pictures() == "key_moments"

    def test_another_word_changes_nothing(self) -> None:
        before = config.get_config_path().read_bytes()
        out = _choose("sometimes")
        assert out["success"] is False and out["error"]["code"] == "VALIDATION_ERROR"
        assert config.get_config_path().read_bytes() == before

    def test_a_settings_file_kiln_cannot_read_is_never_written_over(self) -> None:
        path = config.get_config_path()
        path.write_text("printers: [unclosed\n  a1: {host: 1", encoding="utf-8")
        before = path.read_bytes()
        out = _choose("key_moments")
        assert out["success"] is False and out["error"]["code"] == "NOT_SAVED"
        assert path.read_bytes() == before and config.report_pictures() == "every_report"

    def test_kilns_hosted_server_neither_keeps_nor_reads_one(self) -> None:
        from kiln.runtime_env import hosted_multitenant

        _choose("key_moments")
        before = config.get_config_path().read_bytes()
        with hosted_multitenant():
            assert config.report_pictures() == "every_report"
            assert not config.set_report_pictures("every_report")
            assert _choose("every_report")["success"] is False
        assert config.get_config_path().read_bytes() == before
