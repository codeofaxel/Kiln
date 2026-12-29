"""A speed schedule is said to run only on a print Kiln can set the speeds of.

A schedule sets a speed when the print reaches a layer.  A printer that never
says its layer, or that takes no speed while it prints, would be told nothing
for the whole print, so it is refused before anything is said to run: the
reason in plain words, and what works on that printer too.  The real adapters,
against each make answering as it does in the middle of a print.
"""

from __future__ import annotations

import sys
import types
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from kiln import server
from kiln import speed_schedule_runner as runner
from kiln.printers.base import JobProgress, name_printer_for_outcomes

from ._marlin_stand_in import MarlinStandIn, port_factory
from ._printers_with_a_fault import DuetBoard, OverHttp, kiln_set_up_on
from .test_speed_schedule_runner import SCHEDULE, BambuPrinter, _Printer

HEAT = {"actual": 210.0, "target": 210.0}
#: What each make on the network answers in the middle of a print, by address.
MID_PRINT: dict[str, dict[str, Any]] = {
    "MoonrakerAdapter": {
        "/server/info": {"result": {"klippy_state": "ready", "klippy_connected": True, "components": []}},
        "/printer/info": {"result": {"state": "ready", "software_version": "v0.12.0"}},
        "/printer/objects/query": {"result": {"status": {
            "print_stats": {"state": "printing", "filename": "part.gcode", "print_duration": 60.0, "info": {
                "total_layer": None, "current_layer": None,
            }},
            "virtual_sdcard": {"progress": 0.4, "is_active": True, "file_position": 4000, "file_size": 10000},
            "extruder": {"temperature": 210.0, "target": 210.0}, "heater_bed": {"temperature": 60.0, "target": 60.0},
        }}},
    },
    "OctoPrintAdapter": {
        "/api/printer": {
            "state": {"text": "Printing", "flags": {"operational": True, "printing": True}},
            "temperature": {"tool0": HEAT, "bed": HEAT},
        },
        "/api/job": {
            "job": {"file": {"name": "part.gcode", "size": 10000}},
            "progress": {"completion": 40.0, "filepos": 4000, "printTime": 60},
        },
    },
    "PrusaLinkAdapter": {
        "/api/v1/status": {
            "printer": {"state": "PRINTING", "temp_nozzle": 210.0, "target_nozzle": 210.0, "axis_z": 1.2, "speed": 100},
            "job": {"id": 7, "progress": 40, "time_printing": 60},
        },
    },
}
MID_PRINT["CrealityAdapter"] = MID_PRINT["MoonrakerAdapter"]
NO_LAYER = "Kiln can't tell which layer this print is on, because it can't read that from this printer"
NO_SPEED = "Kiln can't change this printer's speed while it prints"


@pytest.fixture
def mid_print(monkeypatch):
    """``mid_print(make)``: Kiln's own adapter on a printer of *make* in the middle of a print, and every address
    it was asked at or line it was sent."""
    machines: list[Any] = []

    def on(make: str) -> tuple[Any, list[str]]:
        asked: list[str] = []
        if make == "SerialPrinterAdapter":
            printer = MarlinStandIn(printing="PART.GCO")
            port = types.ModuleType("serial")
            port.Serial = port_factory(printer)  # type: ignore[attr-defined]
            port.SerialException = type("SerialException", (OSError,), {})  # type: ignore[attr-defined]
            monkeypatch.setitem(sys.modules, "serial", port)
            return _named(kiln_set_up_on(make, types.SimpleNamespace(host="/dev/stand-in", mood="well"))), printer.received
        if make == "ElegooAdapter":
            return _named(_a_centauri(monkeypatch, asked)), asked
        machine = OverHttp(lambda path: asked.append(path) or MID_PRINT[make].get(path, {}), 401)
        machines.append(machine)
        return _named(kiln_set_up_on(make, machine)), asked

    yield on
    for machine in machines:
        machine.close()


def _named(adapter: Any) -> Any:
    name_printer_for_outcomes(adapter, "workshop")
    return adapter


def _a_centauri(monkeypatch, sent: list[str]) -> Any:
    """An Elegoo Centauri Carbon that has sent its own status message, as its maker's protocol writes it."""
    from kiln.printers.elegoo import ElegooAdapter

    adapter = ElegooAdapter("192.0.2.7", mainboard_id="m", timeout=1)
    monkeypatch.setattr(adapter, "_ensure_ws", lambda: None)
    monkeypatch.setattr(adapter, "_send_command", lambda *said, **_kw: sent.append(str(said)))
    monkeypatch.setattr("kiln.printers.elegoo.time.sleep", lambda _seconds: None)
    adapter._handle_message({"Topic": "sdcp/status/m", "MainboardID": "m", "Status": {
        "CurrentStatus": [1], "TempOfNozzle": 215.0, "TempTargetNozzle": 215.0, "TempOfHotbed": 60.0,
        "PrintInfo": {"Status": 13, "CurrentLayer": 4, "TotalLayer": 120, "Filename": "part.gcode", "Progress": 9},
    }})
    return adapter


@pytest.fixture
def door(monkeypatch):
    """``door(adapter)`` points the tool at *adapter*."""

    def point(adapter: Any) -> None:
        monkeypatch.setattr(server, "_resolve_control_target", lambda name: (adapter, name or "default"))
        monkeypatch.setattr(server, "_check_auth", lambda scope: None)
        monkeypatch.setattr(server, "_speed_schedule_runs", {})

    monkeypatch.setattr(runner, "LAYER_WAIT_S", 0.0, raising=False)
    return point


#: Every make that never gives Kiln a layer or takes no speed, and what the person is told is why.
CANNOT = {
    "MoonrakerAdapter": NO_LAYER, "CrealityAdapter": NO_LAYER, "OctoPrintAdapter": NO_LAYER,
    "SerialPrinterAdapter": NO_LAYER, "ElegooAdapter": NO_LAYER, "PrusaLinkAdapter": NO_SPEED,
}


class TestAPrintNoScheduleCanPace:
    @pytest.mark.parametrize("make", list(CANNOT))
    @pytest.mark.parametrize("schedule", [SCHEDULE, "kiln"], ids=["the person's own steps", "Kiln's choice"])
    def test_it_is_refused_with_the_reason_and_what_works(self, make, schedule, mid_print, door, monkeypatch) -> None:
        from kiln import _pro_speed_plan_bridge as bridge

        monkeypatch.setattr(bridge, "_ask", lambda *a, **k: pytest.fail("Kiln's servers were asked"))
        adapter, asked = mid_print(make)
        if schedule == "kiln" and make == "ElegooAdapter":
            pytest.skip("Kiln does not read what this printer is doing, and says so first")
        door(adapter)

        out = server.run_speed_schedule(schedule)

        assert out["success"] is False, out
        said = out["error"]["message"]
        assert said.startswith(CANNOT[make]) and "changed no speed" in said
        assert said.count(runner.INSTEAD) == 1 and bridge.LIVE_OWN_ROUTE not in said
        assert "running" not in said and server._speed_schedule_runs == {}
        assert not [line for line in asked if "gcode/script" in line or "printer/command" in line or "M220" in line]

    def test_what_works_instead_works_on_every_printer(self) -> None:
        assert "before the part is sliced, which works on every printer" in runner.INSTEAD
        assert "at the printer itself" in runner.INSTEAD

    def test_the_answer_is_not_a_fault_in_what_was_asked(self, mid_print, door) -> None:
        door(mid_print("OctoPrintAdapter")[0])
        error = server.run_speed_schedule(SCHEDULE)["error"]
        assert error["code"] == "PRINT_CANNOT_BE_PACED" and error["retryable"] is False
        assert server.run_speed_schedule([{"from_layer": 5, "to_layer": 1, "speed_percent": 100}])["error"]["code"] == (
            "VALIDATION_ERROR"
        )


class _HeatingDuet(DuetBoard):
    """A Duet that has its print and is still heating: it gives no layer until its first one begins."""

    def __init__(self) -> None:
        self.layers: list[int | None] = [None, None, None, None, 1, 1, 6, 6, 11, 11]
        self.sent: list[str] = []
        super().__init__()

    def answer(self, target: str, sent: dict[str, str]) -> tuple[int, dict]:
        url = urlparse(target)
        asked = parse_qs(url.query)
        key = asked.get("key", [""])[0]
        if url.path == "/rr_gcode":
            self.sent.append(asked["gcode"][0])
            return 200, {"buff": 250}
        if key == "job":
            layer = self.layers[0] if len(self.layers) == 1 else self.layers.pop(0)
            return 200, {"key": key, "flags": "", "result": {
                "file": {"fileName": "0:/gcodes/part.gcode", "size": 10000, "numLayers": 40}, "layer": layer,
                "filePosition": 200, "duration": 30,
            }}
        if key == "state.status":
            return 200, {"key": key, "flags": "", "result": "processing"}
        return super().answer(target, sent)


class TestAPrinterThatCountsItsLayersAndHasBegunNone:
    @pytest.fixture
    def heating(self):
        board = _HeatingDuet()
        yield board, _named(kiln_set_up_on("DuetAdapter", board))
        board.close()

    def test_the_persons_own_steps_wait_for_the_first_layer(self, heating) -> None:
        board, duet = heating

        run = runner.start(SCHEDULE, lambda: duet, poll_s=0.001)
        limit = 30.0
        while len(run.applied) < 3 and limit > 0:
            run.stop.wait(0.01)
            limit -= 0.01
        runner.stop(run)

        assert run.applied == [(1, 100), (6, 140), (11, 80)]
        assert [line for line in board.sent if line.startswith("M220")][:3] == ["M220 S100", "M220 S140", "M220 S80"]

    def test_kiln_chooses_none_yet_and_says_when_to_ask_again(self, heating, door, monkeypatch) -> None:
        from kiln import _pro_speed_plan_bridge as bridge

        board, duet = heating
        board.layers = [None]
        monkeypatch.setattr(bridge, "_printed_files", lambda names: ("part.gcode", "part.stl"))
        door(duet)

        error = server.run_speed_schedule("kiln")["error"]

        assert "once its first layer begins" in error["message"] and "Ask again then" in error["message"]
        assert error["message"].endswith(bridge.LIVE_OWN_ROUTE)  # the person's own steps do work here
        assert board.sent == []


class TestAPrinterThatSaysItsLayer:
    @pytest.mark.parametrize("make", [_Printer, BambuPrinter])
    def test_one_that_has_not_said_it_yet_is_waited_for(self, make, monkeypatch) -> None:
        monkeypatch.setattr(runner, "LAYER_WAIT_S", 30.0)
        monkeypatch.setattr(runner, "CATCH_UP_LOOK_S", 0.001)
        printer = make([None, None, 1, 1])

        run = runner.start(SCHEDULE, lambda: printer, poll_s=0.001)
        runner.stop(run)

        assert run.ended == "stopped" and run.error is None

    def test_a_layer_lost_for_good_ends_the_schedule_and_is_said(self, monkeypatch) -> None:
        monkeypatch.setattr(runner, "LAYER_UNKNOWN_LIMIT_S", 0.05)
        printer = _Printer([1, 2, 6, None])

        run = runner.start(SCHEDULE, lambda: printer, poll_s=0.001)
        run.thread.join(timeout=30)

        assert not run.thread.is_alive()
        assert "can no longer tell which layer" in run.ended and "sets no more speeds" in run.ended
        assert printer.sent == ["M220 S100", "M220 S140", "M220 S100"] and "go back to 100%" in run.speed.said

    def test_a_layer_missing_for_a_moment_ends_nothing(self) -> None:
        printer = _Printer([1, 1, None, None, 6, None, 11, 11])  # the first read is the start's own

        run = runner.start(SCHEDULE, lambda: printer, poll_s=0.001)
        limit = 30.0
        while len(printer.sent) < 3 and limit > 0:
            run.stop.wait(0.01)
            limit -= 0.01
        runner.stop(run)

        assert printer.sent[:3] == ["M220 S100", "M220 S140", "M220 S80"] and run.ended == "stopped"


def test_a_printer_with_neither_presets_nor_gcode_takes_no_speed() -> None:
    watched_only = types.SimpleNamespace(capabilities=types.SimpleNamespace(can_send_gcode=False))
    assert runner.takes_a_speed(watched_only) is False
    assert runner.takes_a_speed(_Printer([1])) and runner.takes_a_speed(BambuPrinter([1]))
    with pytest.raises(runner.CannotBePaced, match="can't change this printer's speed"):
        runner.on_its_layer(watched_only, JobProgress(current_layer=3))
