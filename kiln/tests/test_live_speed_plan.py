"""``run_speed_schedule("kiln")``: Kiln's speeds for a print that is already
running.  What is measured and sent, how the answer becomes the file's own
layers, which prints are refused, and what a person is told on a miss.

The answer itself is stood in for: choosing it is not this repo's part.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

trimesh = pytest.importorskip("trimesh")

from kiln import _pro_speed_plan_bridge as bridge  # noqa: E402
from kiln import server  # noqa: E402
from kiln import speed_schedule_runner as runner  # noqa: E402
from kiln.printers.base import CommandVerdict, JobProgress, PrinterState, PrinterStatus  # noqa: E402
from kiln.served_answer import Miss  # noqa: E402

from tests.test_speed_by_height_kinds import PLAIN, _gcode  # noqa: E402

#: The fixture file: 50 layers of 0.2 mm, a part 10 mm tall.
LAYERS = 50
GENTLE = {"from_mm": 4.0, "to_mm": 8.0, "speed_percent": 50, "why": "Gentle. It stands on a thin section."}


class _Printer:
    name = "fake"

    def __init__(self, layer: int | None = 3, state: PrinterStatus = PrinterStatus.PRINTING) -> None:
        self.layer, self.state = layer, state
        self.sent: list[str] = []
        self.presets: list[str] = []

    def get_state(self) -> PrinterState:
        return PrinterState(state=self.state, connected=True, tool_temp_actual=200.0,
                            tool_temp_target=200.0, bed_temp_actual=60.0, bed_temp_target=60.0)

    def get_job(self) -> JobProgress:
        return JobProgress(file_name="part.gcode", completion=10.0, current_layer=self.layer,
                           total_layers=LAYERS, job_id="j1")

    def send_gcode(self, commands):
        self.sent.extend(commands)
        return CommandVerdict.accepted_only("sent")


class BambuPrinter(_Printer):
    def set_speed_profile(self, profile):
        self.presets.append(profile)
        return CommandVerdict.accepted_only("set")


def _box(path: Path, height: float = 10.0) -> str:
    box = trimesh.creation.box(extents=(30, 30, height))
    box.apply_translation((15, 15, height / 2))
    box.export(path)
    return str(path)


def _plan(steps: list[dict[str, Any]], said: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"success": True, "status": "ok", "plans": [{
        "printer": "fake", "planned": bool(steps), "live": {"steps": steps, "said": list(said)},
    }]}


@pytest.fixture
def sliced_here(tmp_path, monkeypatch):
    """The running print is one Kiln sliced: its G-code and its model are on
    record.  Returns the two paths."""
    gcode = Path(_gcode(tmp_path / "part.gcode", PLAIN))
    gcode.write_text(gcode.read_text() + "; filament_type = PLA\n", encoding="utf-8")
    files = {"gcode": str(gcode), "models": [_box(tmp_path / "part.stl")]}
    monkeypatch.setattr("kiln.monitor_twin.printed_files_for", lambda name: files)
    monkeypatch.setattr(bridge, "_carried_on", lambda adapter: False)
    return files


@pytest.fixture
def asked(monkeypatch):
    """What was asked of Kiln's servers, answered with ``asked.answer``."""

    class _Asked(list):
        answer: Any = _plan([GENTLE], ("One line.",))

    seen = _Asked()

    def local(fields, several=False):
        seen.append(fields)
        return seen.answer

    monkeypatch.setattr(bridge, "_local", local)
    return seen


@pytest.fixture
def door(monkeypatch):
    """``door(printer)`` points the tool at *printer*."""

    def point(printer: _Printer) -> _Printer:
        monkeypatch.setattr(server, "_resolve_control_target", lambda name: (printer, name or "default"))
        monkeypatch.setattr(server, "_check_auth", lambda scope: None)
        monkeypatch.setattr(server, "_speed_schedule_runs", {})
        return printer

    yield point
    for run in list(server._speed_schedule_runs.values()):
        runner.stop(run)


class TestWhatIsAsked:
    def test_the_part_the_file_and_where_the_print_is_are_sent(self, sliced_here, asked):
        bridge.live_schedule(_Printer(layer=3))
        (sent,) = asked
        assert set(sent) == {"part", "printers", "live"}
        assert sent["live"] == {"from_mm": 0.6, "presets_only": False}
        (printer,) = sent["printers"]
        assert (printer["material"], printer["slicer"]) == ("PLA", "prusaslicer")
        assert len(printer["sliced"]["levels"]) == len(sent["part"]["levels"])

    def test_a_printer_that_takes_only_presets_says_so(self, sliced_here, asked):
        bridge.live_schedule(BambuPrinter(layer=3))
        assert asked[0]["live"]["presets_only"] is True


class TestTheLayers:
    def test_a_stretch_of_height_becomes_the_layers_whose_middle_is_in_it(self, sliced_here, asked):
        out = bridge.live_schedule(_Printer(layer=3))
        assert out["schedule"] == [
            {"from_layer": 21, "to_layer": 40, "speed_percent": 50},
            {"from_layer": 41, "to_layer": 50, "speed_percent": 100},
        ]
        gentle, back = out["steps"]
        assert (gentle["from_mm"], gentle["to_mm"], gentle["why"]) == (4.0, 8.0, GENTLE["why"])
        assert "why" not in back and out["said"] == ["One line."]

    def test_only_layers_not_printed_yet_are_covered(self, sliced_here, asked):
        out = bridge.live_schedule(_Printer(layer=30))
        assert out["schedule"][0] == {"from_layer": 31, "to_layer": 40, "speed_percent": 50}

    def test_a_stretch_that_runs_to_the_top_has_no_step_after_it(self):
        tops = [round(0.2 * n, 3) for n in range(1, 11)]
        laid = bridge.layer_steps(tops, 2, [{"from_mm": 1.0, "to_mm": None, "speed_percent": 30, "why": "w"}])
        assert laid == [{"from_layer": 6, "to_layer": 10, "speed_percent": 30, "why": "w"}]

    def test_an_answer_that_would_speed_a_running_print_up_is_not_run(self, sliced_here, asked):
        asked.answer = _plan([{**GENTLE, "speed_percent": 130}])
        with pytest.raises(bridge.LivePlanRefused) as refused:
            bridge.live_schedule(_Printer(layer=3))
        assert refused.value.code == bridge.LIVE_NO_PLAN

    def test_an_answer_with_no_live_plan_in_it_is_a_miss(self, sliced_here, asked):
        asked.answer = {"success": True, "status": "ok", "plans": [{"printer": "", "ranges": [], "said": []}]}
        with pytest.raises(bridge.LivePlanRefused) as refused:
            bridge.live_schedule(_Printer(layer=3))
        assert refused.value.code == bridge.LIVE_NO_PLAN and "started no schedule" in str(refused.value)


class TestTheTool:
    def test_kilns_schedule_runs_and_the_answer_says_each_step(self, sliced_here, asked, door):
        printer = door(_Printer(layer=3))
        out = server.run_speed_schedule("kiln", printer_name="voron")
        assert out["success"] is True and out["active"] is True
        assert out["segments"] == [
            {"from_layer": 21, "to_layer": 40, "speed_percent": 50},
            {"from_layer": 41, "to_layer": 50, "speed_percent": 100},
        ]
        assert [step["speed_percent"] for step in out["speed_plan"]["steps"]] == [50, 100]
        assert out["speed_plan"]["said"] == ["One line.", bridge.LIVE_COARSER]
        assert out["message"].startswith("Kiln chose this schedule")
        run = server._speed_schedule_runs["voron"]
        runner.stop(run)
        assert printer.sent == []
        printer.layer = 25
        runner._tick(run, printer)
        printer.layer = 45
        runner._tick(run, printer)
        assert printer.sent == ["M220 S50", "M220 S100"]

    def test_a_preset_printer_is_set_to_its_presets(self, sliced_here, asked, door):
        printer = door(BambuPrinter(layer=3))
        server.run_speed_schedule("kiln", printer_name="x1")
        run = server._speed_schedule_runs["x1"]
        runner.stop(run)
        printer.layer = 25
        runner._tick(run, printer)
        printer.layer = 45
        runner._tick(run, printer)
        assert printer.presets == ["silent", "standard"] and printer.sent == []

    def test_a_print_kiln_has_just_started_is_planned_for_never_the_one_still_shown(
        self, sliced_here, asked, door, tmp_path, monkeypatch,
    ):
        from kiln import monitor_twin

        last = {"gcode": sliced_here["gcode"], "models": [_box(tmp_path / "yesterday.stl", height=25.0)]}
        monkeypatch.setattr(
            "kiln.monitor_twin.printed_files_for", lambda name: last if "yesterday" in str(name) else sliced_here,
        )
        monkeypatch.setattr(runner, "CATCH_UP_LOOK_S", 0.001, raising=False)
        printer = door(_Printer(layer=1))
        own, left = printer.get_job, [JobProgress(file_name="yesterday.gcode", completion=100.0, current_layer=40)] * 3
        printer.get_job = lambda: left.pop() if left else own()
        monitor_twin.note_print_started("fake", "part.gcode")
        out = server.run_speed_schedule("kiln", printer_name="voron")
        assert out["success"] is True, out
        assert asked[0]["part"]["height_mm"] == pytest.approx(10.0) and asked[0]["live"]["from_mm"] == 0.2
        assert out["segments"][0] == {"from_layer": 21, "to_layer": 40, "speed_percent": 50}

    def test_a_stop_while_kiln_is_still_choosing_starts_nothing(self, sliced_here, asked, door, monkeypatch):
        from kiln import monitor_twin

        told = []

        def choosing(fields, several=False):
            told.extend(server.run_speed_schedule(action=action) for action in ("status", "stop"))
            return asked.answer

        monkeypatch.setattr(bridge, "_local", choosing)
        monkeypatch.setattr(runner, "CATCH_UP_LOOK_S", 0.001)
        printer = door(_Printer(layer=1))
        own, left = printer.get_job, [JobProgress(file_name="yesterday.gcode", completion=100.0, current_layer=40)]
        printer.get_job = lambda: left.pop() if left else own()
        monitor_twin.note_print_started("fake", "part.gcode")
        out = server.run_speed_schedule("kiln")
        status, stopped = told
        assert status["waiting"] is True and "being prepared" in status["message"]
        assert "being prepared is canceled" in stopped["message"]
        assert out["success"] is False and "stopped before it began" in out["error"]["message"]
        assert server._speed_schedule_runs == {} and printer.sent == []

    def test_nothing_left_to_slow_starts_nothing_and_says_so(self, sliced_here, asked, door):
        asked.answer = _plan([], ("What is left of this part to print is steady, so Kiln changed nothing.",))
        printer = door(_Printer(layer=3))
        out = server.run_speed_schedule("kiln")
        assert out["success"] is True and out["active"] is False and "started no schedule" in out["message"]
        assert out["speed_plan"]["steps"] == [] and server._speed_schedule_runs == {} and printer.sent == []

    def test_a_person_on_a_plan_without_it_is_told_once_and_shown_the_free_route(self, sliced_here, asked, door):
        asked.answer = {
            "success": False, "code": "TIER_REQUIRED", "required_tier": "pro",
            "error": "Speeds Kiln chooses by height requires Kiln Pro. Your own speeds are free at every plan.",
        }
        printer = door(_Printer(layer=3))
        out = server.run_speed_schedule("kiln")
        assert out["success"] is False and out["error"]["code"] == bridge.LIVE_NO_PLAN
        message = out["error"]["message"]
        assert message.count("Kiln Pro") == 1 and "your own steps" in message
        assert server._speed_schedule_runs == {} and printer.sent == []

    @pytest.mark.parametrize("cause", ["offline", "signed_out", "unanswered"])
    def test_a_miss_starts_nothing_and_says_which(self, sliced_here, door, monkeypatch, cause):
        monkeypatch.setattr(bridge, "_ask", lambda fields, several=False: (None, Miss(cause)))
        printer = door(_Printer(layer=3))
        out = server.run_speed_schedule("kiln")
        assert out["error"]["code"] == bridge.LIVE_NO_PLAN and "started no schedule" in out["error"]["message"]
        assert server._speed_schedule_runs == {} and printer.sent == []

    def test_any_other_word_is_not_a_schedule(self, sliced_here, asked, door):
        door(_Printer(layer=3))
        out = server.run_speed_schedule("fast")
        assert out["error"]["code"] == "VALIDATION_ERROR" and asked == []

    def test_a_persons_own_schedule_asks_kiln_nothing(self, sliced_here, asked, door):
        door(_Printer(layer=3))
        out = server.run_speed_schedule([{"from_layer": 1, "to_layer": 9, "speed_percent": 80}])
        assert out["success"] is True and "speed_plan" not in out and asked == []


class TestPrintsItRefuses:
    """Each is said in plain words with what still works, asks Kiln's servers
    nothing and starts nothing."""

    def _refused(self, door, printer: _Printer) -> str:
        door(printer)
        out = server.run_speed_schedule("kiln")
        assert out["success"] is False and out["error"]["code"] == bridge.LIVE_NOT_PLANNABLE
        assert bridge.LIVE_OWN_ROUTE in out["error"]["message"]
        assert server._speed_schedule_runs == {} and printer.sent == []
        return out["error"]["message"]

    def test_a_print_kiln_did_not_slice(self, sliced_here, asked, door, monkeypatch):
        monkeypatch.setattr("kiln.monitor_twin.printed_files_for", lambda name: None)
        assert "sliced itself" in self._refused(door, _Printer())
        assert asked == []

    def test_a_file_kiln_has_with_no_model_behind_it(self, sliced_here, asked, door, monkeypatch):
        only_gcode = {"gcode": sliced_here["gcode"], "models": [sliced_here["gcode"] + ".gcode.3mf"]}
        monkeypatch.setattr("kiln.monitor_twin.printed_files_for", lambda name: only_gcode)
        assert "sliced itself" in self._refused(door, _Printer())
        assert asked == []

    def test_a_print_that_carried_on_from_a_changed_file(self, sliced_here, asked, door, monkeypatch):
        monkeypatch.undo()
        monkeypatch.setattr("kiln.monitor_twin.printed_files_for", lambda name: sliced_here)
        printer = _Printer()
        from kiln import ran_as_sliced

        ran_as_sliced._noted(printer).add((ran_as_sliced.EDITED, ran_as_sliced.KILN))
        monkeypatch.setattr(bridge, "_local", lambda fields, several=False: pytest.fail("asked"))
        assert "changed after it started" in self._refused(door, printer)

    def test_a_printer_that_does_not_say_its_layer_is_not_pointed_at_steps_by_layer(
        self, sliced_here, asked, door, monkeypatch,
    ):
        monkeypatch.setattr(runner, "LAYER_WAIT_S", 0.0)
        printer = door(_Printer(layer=None))
        out = server.run_speed_schedule("kiln")
        assert out["success"] is False and out["error"]["code"] == bridge.LIVE_NOT_PLANNABLE
        message = out["error"]["message"]
        assert "can't tell which layer" in message and message.endswith(runner.INSTEAD)
        assert bridge.LIVE_OWN_ROUTE not in message
        assert asked == [] and server._speed_schedule_runs == {} and printer.sent == []

    def test_a_model_that_is_not_the_height_of_the_print(self, sliced_here, asked, door, tmp_path):
        sliced_here["models"] = [_box(tmp_path / "taller.stl", height=25.0)]
        message = self._refused(door, _Printer())
        assert "10 mm tall" in message and "25 mm" in message and asked == []

    def test_a_file_that_names_no_material(self, sliced_here, asked, door):
        gcode = Path(sliced_here["gcode"])
        gcode.write_text(gcode.read_text().replace("; filament_type = PLA\n", ""), encoding="utf-8")
        assert "which material" in self._refused(door, _Printer())
        assert asked == []

    def test_a_print_on_its_last_layer(self, sliced_here, asked, door):
        assert "last layer" in self._refused(door, _Printer(layer=LAYERS))
        assert asked == []

    def test_a_printer_that_is_not_printing(self, sliced_here, asked, door):
        assert "Nothing is printing" in self._refused(door, _Printer(state=PrinterStatus.IDLE))
        assert asked == []
