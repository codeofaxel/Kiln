"""A person can have print reports come with a camera picture only at key moments.

Until they ask, every report names its still for the agent.  Once they do, a
report in between comes without it, its words unchanged; one at a key moment,
the end and any look they ask for keep theirs.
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


def _in_between() -> dict[str, Any]:
    """The report at 25% of a print whose report at 14% was handed over."""
    a = _adapter((_state(), 14))
    report_clock.handed(a, _state(), JobProgress(file_name="part.gcode", completion=14))
    return _call(_adapter((_state(), 25), serial=a.serial))


def _at_the_first_layer(clock: _Clock) -> dict[str, Any]:
    a = _adapter((_state(), 1), serial="W2")
    report_clock.begin(a, watch_plan.build_watch_plan())
    report_clock.look(a, _state(), JobProgress(completion=1))
    clock.now += 120
    return _call(a)


def _has_its_picture(out: dict[str, Any]) -> None:
    assert out["outcome"] == "report_due"
    assert out["live_monitor"]["snapshot_file"] == STILL
    assert out["live_monitor"]["snapshot_note"] == local_monitor.AGENT_STILL_LINE.format(path=STILL)
    assert "pictures_note" not in out["live_monitor"] and "what the camera shows" in out["next"]


def _choose(choice: str) -> dict[str, Any]:
    return _call(_adapter((_state(), 5), serial="ASK"), pictures=choice)


class TestUntilThePersonAsks:
    def test_every_report_has_its_picture(self, clock: _Clock) -> None:
        for out in (_in_between(), _at_the_first_layer(clock)):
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
