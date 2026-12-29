"""A schedule's speed is for its own layers and its own print.

After a step's last layer, and when the schedule or the print ends, the
printer goes back to the speed it was at before.  A speed something else sets
is left as it is, another print is sent nothing, and what could not be done or
confirmed is said, with how to do it at the printer.

Kiln's own Duet and Bambu adapters, each on a printer that takes the speed it
is sent and says the speed it is at.
"""

from __future__ import annotations

import functools
import ssl
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from kiln import emergency, server
from kiln import speed_schedule_runner as runner
from kiln.auto_record_hook import clear_cancel_intent, note_cancel_requested
from kiln.printers.base import name_printer_for_outcomes

from ._printers_with_a_fault import BambuPrinter as BambuDoor
from ._printers_with_a_fault import DuetBoard, kiln_set_up_on
from .test_speed_schedule_runner import _Printer

SLOW = [{"from_layer": 3, "to_layer": 5, "speed_percent": 50}]
PRESETS = {1: 50, 2: 100, 3: 124, 4: 166}


def _until(true: Callable[[], Any], what: str, within: float = 30.0) -> None:
    by = time.monotonic() + within
    while not true():
        assert time.monotonic() < by, f"never came: {what}"
        time.sleep(0.005)


class _Duet(DuetBoard):
    """A Duet board with a print on it, which keeps its speed as a fraction."""

    make = "DuetAdapter"

    def __init__(self) -> None:
        self.fraction, self.status, self.file, self.layer = 1.0, "processing", "part.gcode", 1
        self.sent: list[int] = []
        self.takes_none = self.says_none = self.takes_no_stop = False
        super().__init__()

    speed = property(lambda self: round(self.fraction * 100))

    def set_at_the_printer(self, percent: int) -> None:
        self.fraction = percent / 100

    def shows(self, *, layer: int | None = None, file: str | None = None) -> None:
        self.layer, self.file = layer or self.layer, file or self.file

    def begins_again(self) -> None:
        self.shows(layer=1)

    def ends(self, how: str) -> None:
        self.status = "idle"  # however it ends: only an emergency stop leaves the board halted

    def answer(self, target: str, sent: dict[str, str]) -> tuple[int, dict]:
        url = urlparse(target)
        asked = parse_qs(url.query)
        key = asked.get("key", [""])[0]
        if url.path == "/rr_gcode":
            line = asked["gcode"][0]
            if line == "M112":
                if self.takes_no_stop:
                    return 500, {}
                self.status = "halted"
            if line.startswith("M220 S"):
                self.sent.append(int(line[6:]))
                if not self.takes_none:
                    self.set_at_the_printer(self.sent[-1])
            return 200, {"buff": 250}
        if key == "job":
            going = self.status == "processing"
            return 200, {"key": key, "flags": "", "result": {
                "file": {"fileName": f"0:/gcodes/{self.file}" if going else None, "size": 100000, "numLayers": 40},
                "lastFileName": f"0:/gcodes/{self.file}", "layer": self.layer if going else None,
                "filePosition": 2000 * self.layer if going else 0, "duration": 60 * self.layer if going else None,
            }}
        if key in ("state.status", "move.speedFactor"):
            speed = None if self.says_none else self.fraction
            return 200, {"key": key, "flags": "", "result": self.status if key == "state.status" else speed}
        return super().answer(target, sent)


class _Bambu(BambuDoor):
    """A Bambu printer with a print on it, which reports each thing that changes."""

    make = "BambuAdapter"

    def __init__(self, folder: Any, **settings: Any) -> None:
        self._saying = threading.Lock()
        self.takes_none = self.takes_no_stop = False
        super().__init__(folder, **settings)
        self.status |= {
            "gcode_state": "RUNNING", "mc_percent": 2, "layer_num": 1, "total_layer_num": 40, "subtask_id": "71",
            "subtask_name": "part", "gcode_file": "part.3mf", "spd_lvl": 2, "spd_mag": 100,
        }

    speed = property(lambda self: PRESETS[self.status["spd_lvl"]])
    sent = property(lambda self: [
        PRESETS[int(command["param"])] for command in self.asked if command.get("command") == "print_speed"
    ])

    def set_at_the_printer(self, percent: int) -> None:
        level = next(level for level, pct in PRESETS.items() if pct == percent)
        self._reports(spd_lvl=level, spd_mag=percent)

    def shows(self, *, layer: int | None = None, file: str | None = None) -> None:
        changed: dict[str, Any] = {}
        if layer is not None:
            changed |= {"layer_num": layer, "mc_percent": 2 * layer}
        if file is not None:
            changed |= {"subtask_id": "72", "subtask_name": file.split(".")[0], "gcode_file": file}
        self._reports(**changed)

    def begins_again(self) -> None:
        self._reports(layer_num=1, mc_percent=1, subtask_id="73")

    def ends(self, how: str) -> None:
        self._reports(gcode_state="FINISH" if how == "finished" else "FAILED")

    def _asked(self, conn: ssl.SSLSocket, message: dict[str, Any]) -> None:
        super()._asked(conn, message)
        command = message.get("print") or {}
        if command.get("command") == "print_speed" and not self.takes_none:
            self.set_at_the_printer(PRESETS[int(command["param"])])
        if command.get("command") == "stop" and not self.takes_no_stop:
            self.ends("failed")

    def _say(self, conn: ssl.SSLSocket, message: dict[str, Any]) -> None:
        with self._saying:
            super()._say(conn, message)

    def _reports(self, **changed: Any) -> None:
        self.status |= changed
        for conn in list(self._held):
            if isinstance(conn, ssl.SSLSocket):
                self._say(conn, {"print": {"command": "push_status", "msg": 1, "sequence_id": "2", **changed}})


class _Printing:
    """Kiln's own adapter on a printer in the middle of a print, and what each of its layers ran at."""

    def __init__(self, machine: Any) -> None:
        self.machine, self.looks, self.ran = machine, 0, {}
        self.adapter = self.connected("workshop")
        asks = self.adapter.get_job

        def get_job() -> Any:
            job = asks()
            self.looks += 1
            return job

        self.adapter.get_job = get_job

    def connected(self, name: str) -> Any:
        """Kiln's own adapter on this printer, known as *name*."""
        adapter = kiln_set_up_on(self.machine.make, self.machine)
        adapter._confirm_window_s = 0.3  # how long a Bambu is given to show a command took effect
        name_printer_for_outcomes(adapter, name)
        return adapter

    def start(self, schedule: list[dict[str, int]] = SLOW) -> Any:
        self.run = runner.start(schedule, lambda: self.adapter, poll_s=0.01)
        return self.run

    def prints(self, *layers: int) -> None:
        """Go through *layers*, each until the schedule has had a whole look at it."""
        for layer in layers:
            self.machine.shows(layer=layer)
            self.sees(layer)
            self.looked()
            self.ran[layer] = self.machine.speed

    def sees(self, layer: int) -> None:
        """Return once Kiln holds the printer's own report of *layer*."""
        _until(
            lambda: self.adapter.get_state() and type(self.adapter).get_job(self.adapter).current_layer == layer,
            f"layer {layer}",
        )

    def says(self, percent: int) -> None:
        """Return once Kiln can read that the printer is at *percent*."""
        def said() -> int | None:
            if self.machine.make == "BambuAdapter":
                return PRESETS.get(self.adapter.get_speed_profile()["level"])
            return round(float(self.adapter.read_status_value({"key": "move.speedFactor"})) * 100)

        _until(lambda: said() == percent, f"the printer saying {percent}%")

    def looked(self) -> None:
        since = self.looks
        _until(lambda: self.looks >= since + 3 or not self.run.thread.is_alive(), "the schedule's next looks")

    def looks_on_its_own(self) -> None:
        """Return once the schedule asks the printer nothing any more: its own look is replaced."""
        looks = -1
        while looks != self.looks:
            looks = self.looks
            time.sleep(0.2)

    def over(self) -> Any:
        self.run.thread.join(timeout=60)
        assert not self.run.thread.is_alive(), "the schedule never ended"
        return self.run


@pytest.fixture
def door(printing, monkeypatch) -> None:
    """The tool a person asks through, on that printer."""
    monkeypatch.setattr(server, "_resolve_control_target", lambda name: (printing.adapter, name or "default"))
    monkeypatch.setattr(server, "_check_auth", lambda scope: None)
    monkeypatch.setattr(server, "_speed_schedule_runs", {})
    monkeypatch.setattr(runner, "begin", functools.partial(runner.begin, poll_s=0.01))


@pytest.fixture(params=["DuetAdapter", "BambuAdapter"])
def printing(request, monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "PUT_BACK_LOOK_S", 0.5, raising=False)
    monkeypatch.setattr(runner, "STOP_ON_RECORD_S", 0.5, raising=False)
    if request.param == "DuetAdapter":
        machine: Any = _Duet()
    else:
        machine = _Bambu(tmp_path / "bambu")
        monkeypatch.setattr("kiln.printers.bambu._MQTT_PORT", machine.port)
        monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(tmp_path / "pins.json"))
    made = _Printing(machine)
    yield made
    run = getattr(made, "run", None)
    if run is not None:
        runner.stop(run)
    getattr(made.adapter, "disconnect", lambda: None)()
    machine.close()


def _called(printing: _Printing, percent: int) -> str:
    names = {50: "Silent", 100: "Standard", 124: "Sport", 166: "Ludicrous"}
    return f"{names[percent]} ({percent}%)" if printing.machine.make == "BambuAdapter" else f"{percent}%"


class TestTheSpeedGoesBack:
    def test_after_a_steps_last_layer(self, printing) -> None:
        printing.start()
        printing.prints(1, 2, 3, 4, 5, 6, 7, 8)

        assert printing.ran == {1: 100, 2: 100, 3: 50, 4: 50, 5: 50, 6: 100, 7: 100, 8: 100}
        assert printing.machine.sent == [50, 100]
        assert printing.run.speed.said == (
            f"The printer's speed is back at {_called(printing, 100)}, what it was before the schedule."
        )

    @pytest.mark.parametrize("how", ["finished", "canceled", "failed"])
    def test_when_the_print_ends_inside_a_step(self, printing, how) -> None:
        printing.start()
        printing.prints(2, 3, 4)
        printing.machine.ends(how)

        run = printing.over()

        assert run.ended == "the print ended"
        assert printing.machine.speed == 100, "the printer was left at the step's speed"
        assert "is back at" in run.to_dict()["speed_after"]

    def test_when_the_person_stops_it_and_the_answer_says_so(self, printing, door) -> None:
        said = server.run_speed_schedule(SLOW)["message"]
        assert "Kiln puts the speed back to what it was before" in said
        printing.run = server._speed_schedule_runs["default"]
        printing.machine.shows(layer=3)
        _until(lambda: printing.machine.speed == 50, "the step's speed")

        out = server.run_speed_schedule(action="stop")

        assert printing.machine.speed == 100
        assert out["message"] == (
            f"Speed schedule stopped. The printer's speed is back at {_called(printing, 100)}, what it was before the "
            "schedule."
        )

    def test_to_the_speed_the_person_had_chosen_before(self, printing) -> None:
        printing.machine.set_at_the_printer(124)
        printing.says(124)
        printing.start()
        printing.prints(2, 3, 6)

        assert printing.ran == {2: 124, 3: 50, 6: 124}

    def test_and_a_step_begun_again_is_set_again(self, printing) -> None:
        printing.start()
        printing.prints(3, 6, 3)  # one part after another: the layers begin again

        assert printing.ran == {3: 50, 6: 100} and printing.machine.sent == [50, 100, 50]

    def test_between_a_schedule_and_the_one_that_replaces_it(self, printing, door) -> None:
        printing.machine.shows(layer=3)
        server.run_speed_schedule(SLOW)
        _until(lambda: printing.machine.speed == 50, "the step's speed")

        server.run_speed_schedule([{"from_layer": 8, "to_layer": 9, "speed_percent": 50}])
        printing.run = server._speed_schedule_runs["default"]
        printing.prints(4, 8, 10)

        assert printing.ran == {4: 100, 8: 50, 10: 100}


class TestASpeedSomethingElseSet:
    def test_is_left_when_the_step_ends_and_ends_the_schedule(self, printing) -> None:
        printing.start([*SLOW, {"from_layer": 8, "to_layer": 9, "speed_percent": 50}])
        printing.prints(2, 3)
        printing.machine.set_at_the_printer(124)
        printing.says(124)
        printing.machine.shows(layer=6)

        run = printing.over()

        assert printing.machine.speed == 124 and printing.machine.sent == [50]
        assert run.speed.said == (
            "The printer's speed was changed while the schedule ran, by a person or by the file it is printing, so Kiln "
            f"left it at {_called(printing, 124)}."
        )
        assert "changed by something other than this schedule" in run.ended

    def test_is_left_when_the_next_step_begins(self, printing) -> None:
        printing.start([*SLOW, {"from_layer": 6, "to_layer": 9, "speed_percent": 166}])
        printing.prints(2, 3)
        printing.machine.set_at_the_printer(100)
        printing.says(100)
        printing.machine.shows(layer=6)

        run = printing.over()

        assert printing.machine.speed == 100 and printing.machine.sent == [50]
        assert "so Kiln left it at" in run.speed.said

    def test_is_left_when_the_schedule_is_stopped(self, printing) -> None:
        printing.start()
        printing.prints(2, 3)
        printing.machine.set_at_the_printer(124)
        printing.says(124)

        runner.stop(printing.run)

        assert printing.machine.speed == 124 and printing.machine.sent == [50]
        assert "so Kiln left it at" in printing.run.speed.said

    def test_nobody_is_named_when_the_printer_went_back_by_itself(self, printing) -> None:
        printing.start()
        printing.prints(2, 3, 4)
        printing.machine.set_at_the_printer(100)
        printing.says(100)
        printing.machine.ends("finished")

        run = printing.over()

        assert printing.machine.sent == [50] and run.ended == "the print ended"
        assert run.speed.said.startswith(f"The printer's speed is back at {_called(printing, 100)}")


class TestAPrinterOnAnotherPrint:
    @pytest.mark.parametrize("stopped", [False, True], ids=["seen by the schedule", "seen as it is stopped"])
    def test_is_sent_nothing_and_told_how(self, printing, stopped, monkeypatch) -> None:
        printing.start()
        printing.prints(2, 3)
        if stopped:
            monkeypatch.setattr(runner, "_tick", lambda run, adapter: True)
            printing.looks_on_its_own()
        # One print ends and the next begins out of Kiln's sight.
        printing.run.watching._seen_at -= 120.0
        printing.machine.shows(file="other.gcode", layer=1)
        printing.sees(1)
        if stopped:
            _until(lambda: runner.stop(printing.run) or not printing.run.thread.is_alive(), "the stop")

        run = printing.over()

        assert printing.machine.sent == [50], "a speed was sent to a print the schedule was not made for"
        assert run.speed.said.startswith("The printer is on another print now, so Kiln changed nothing on it.")
        assert f"{_called(printing, 50)}, may still be on. To set it yourself, " in run.speed.said

    def test_is_what_the_same_file_begun_again_is_as_the_schedule_is_stopped(self, printing, monkeypatch) -> None:
        printing.start([{"from_layer": 3, "to_layer": 9, "speed_percent": 50}])
        printing.prints(2, 3, 9)
        monkeypatch.setattr(runner, "_tick", lambda run, adapter: True)
        printing.looks_on_its_own()
        printing.machine.begins_again()
        printing.sees(1)

        runner.stop(printing.run)

        assert printing.machine.sent == [50] and "is on another print now" in printing.run.speed.said


class _AnotherKiln:
    """A second Kiln process on the same printer, stopping it: a connection and a
    stop record of its own, and the first one's saved record."""

    def __init__(self, printing: _Printing, name: str, monkeypatch) -> None:
        self.name, self.adapter = name, printing.connected(name)
        name_printer_for_outcomes(printing.adapter, name)
        monkeypatch.setattr(emergency, "_printer_registry", lambda: {name: self.adapter})
        self.coordinator = emergency.EmergencyCoordinator()

    def stops_the_printer(self) -> Any:
        return self.coordinator.emergency_stop(self.name)

    def close(self) -> None:
        self.coordinator.clear_stop_with_ack(self.name, acknowledged_by="the test")
        getattr(self.adapter, "disconnect", lambda: None)()


class TestAfterAnEmergencyStop:
    """Nothing is sent: not the return, and not another step."""

    BOTH = [*SLOW, {"from_layer": 8, "to_layer": 9, "speed_percent": 50}]

    @pytest.fixture
    def another_kiln(self, printing, request, monkeypatch):
        # Long enough for the stop to be on record on a slow computer: it is waited for no longer than it takes.
        monkeypatch.setattr(runner, "STOP_ON_RECORD_S", 60.0, raising=False)
        monkeypatch.setattr(emergency, "_coordinator", None)
        made = _AnotherKiln(printing, request.node.name, monkeypatch)
        yield made
        made.close()

    def _is_left_alone(self, printing) -> None:
        run = printing.over()
        assert printing.machine.sent == [50], "a speed was sent after the emergency stop"
        assert run.speed.said == (
            f"Kiln couldn't put the printer's speed back to {_called(printing, 100)}: the printer was stopped with the "
            f"emergency stop, so Kiln sends it nothing. It may still be at {_called(printing, 50)}. "
            f"{runner._by_hand(printing.adapter, 100)}"
        )

    def test_sent_by_this_kiln_through_the_printers_own_adapter(self, printing) -> None:
        """The door of a safety stop, which keeps no stop record."""
        printing.start()
        printing.prints(2, 3)

        assert printing.adapter.emergency_stop().success

        self._is_left_alone(printing)

    def test_sent_by_another_kiln(self, printing, another_kiln) -> None:
        printing.start()
        printing.prints(2, 3)

        assert another_kiln.stops_the_printer().success

        self._is_left_alone(printing)

    def test_as_the_schedule_is_stopped(self, printing, another_kiln, monkeypatch) -> None:
        printing.start()
        printing.prints(2, 3)
        monkeypatch.setattr(runner, "_tick", lambda run, adapter: True)
        another_kiln.stops_the_printer()

        runner.stop(printing.run)

        self._is_left_alone(printing)

    def test_that_was_not_confirmed(self, printing, another_kiln) -> None:
        printing.start()
        printing.prints(2, 3)
        printing.machine.takes_no_stop = True

        assert not another_kiln.stops_the_printer().success
        printing.machine.shows(layer=6)

        self._is_left_alone(printing)
        assert "emergency stop" in printing.run.ended

    def test_that_was_not_confirmed_and_another_step_comes(self, printing, another_kiln) -> None:
        printing.start(self.BOTH)
        printing.prints(2, 3, 6)
        printing.machine.takes_no_stop = True

        another_kiln.stops_the_printer()
        printing.machine.shows(layer=8)

        run = printing.over()
        assert printing.machine.sent == [50, 100], "a step's speed was sent after the emergency stop"
        assert run.ended == "the printer was stopped with the emergency stop, so Kiln sends it nothing"

    def test_that_is_not_on_record_yet_holds_the_next_step(self, printing, another_kiln) -> None:
        printing.start(self.BOTH)
        printing.prints(2, 3, 6)

        note_cancel_requested(another_kiln.adapter)  # as every stop Kiln sends is noted, before it is on record
        printing.prints(8)

        assert printing.machine.sent == [50, 100] and printing.run.thread.is_alive()
        clear_cancel_intent(another_kiln.name)
        _until(lambda: printing.machine.sent == [50, 100, 50], "the step, once no stop is on its way")

    @pytest.mark.parametrize("by", ["this Kiln", "another Kiln"])
    def test_with_the_stop_record_switched_off(self, printing, request, monkeypatch, by) -> None:
        monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
        monkeypatch.setattr(emergency, "_coordinator", None)
        another = _AnotherKiln(printing, request.node.name, monkeypatch)
        printing.start()
        printing.prints(2, 3)

        if by == "another Kiln":
            another.stops_the_printer()
        else:
            monkeypatch.setattr(emergency, "_printer_registry", lambda: {another.name: printing.adapter})
            emergency.emergency_stop(another.name)

        run = printing.over()
        another.close()
        assert printing.machine.sent == [50], "a speed was sent after the emergency stop"
        assert "emergency stop" in run.speed.said and "To set it yourself, " in run.speed.said

    def test_with_a_stop_record_that_cannot_be_read(self, printing, another_kiln, monkeypatch) -> None:
        printing.start()
        printing.prints(2, 3)
        monkeypatch.setattr(emergency.EmergencyCoordinator, "_read_saved", lambda self: ({}, False))
        another_kiln.stops_the_printer()

        run = printing.over()
        assert printing.machine.sent == [50], "a speed was sent after the emergency stop"
        assert "emergency stop" in run.speed.said

    def test_sent_as_a_speed_is_about_to_be(self, printing, monkeypatch) -> None:
        """The last look before a speed goes out is at the stop."""
        printing.start()
        printing.prints(2, 3)
        reads, stopping = runner.speed_now, threading.Event()

        def stopped_as_it_is_read(adapter: Any) -> int | None:
            now = reads(adapter)
            if not stopping.is_set():
                stopping.set()
                adapter.emergency_stop()
            return now

        monkeypatch.setattr(runner, "speed_now", stopped_as_it_is_read)
        printing.machine.shows(layer=6)

        run = printing.over()
        assert printing.machine.sent == [50] and "emergency stop" in run.speed.said

    def test_no_schedule_begins_until_it_is_cleared(self, printing, another_kiln) -> None:
        printing.machine.takes_no_stop = True
        another_kiln.stops_the_printer()
        with pytest.raises(runner.ScheduleRefused, match="has not been cleared, so Kiln sends it no speed"):
            runner.ready(SLOW, lambda: printing.adapter)

        another_kiln.coordinator.clear_stop_with_ack(another_kiln.name, acknowledged_by="the person")
        printing.start()
        printing.prints(2, 3, 6)

        assert printing.ran == {2: 100, 3: 50, 6: 100}


class TestAReturnThatIsNotConfirmed:
    def test_is_said_with_how_to_do_it_at_the_printer(self, printing) -> None:
        printing.start()
        printing.prints(2, 3)
        printing.machine.takes_none = True

        runner.stop(printing.run)

        said = printing.run.speed.said
        assert said.startswith(f"Kiln couldn't put the printer's speed back to {_called(printing, 100)}: ")
        assert f"It may still be at {_called(printing, 50)}. To set it yourself, " in said
        assert said.endswith((
            "set the print speed to 100% on the printer's screen or web page.",
            "choose Standard as the print speed on the printer's screen or in its app.",
        ))

    def test_is_tried_again_while_the_print_goes_on(self, printing) -> None:
        printing.start()
        printing.prints(2, 3)
        printing.machine.takes_none = True
        printing.machine.shows(layer=6)
        _until(lambda: "couldn't put" in (printing.run.speed.said or ""), "the return that was not taken")
        printing.machine.takes_none = False
        _until(lambda: printing.machine.speed == 100, "the return")
        _until(lambda: "is back at" in printing.run.speed.said, "what is said of it")

        assert printing.run.thread.is_alive() and not printing.run.speed.theirs

    def test_on_a_printer_that_is_out_of_reach(self, printing) -> None:
        printing.start()
        printing.prints(2, 3)
        printing.machine.becomes("off")
        _until(lambda: printing.adapter.get_state().state.value == "offline", "the printer out of reach", within=90.0)

        runner.stop(printing.run)

        assert printing.run.speed.said.startswith("Kiln couldn't put the printer's speed back to ")
        assert "the printer isn't answering" in printing.run.speed.said
        assert "To set it yourself, " in printing.run.speed.said

    def test_the_next_schedule_takes_it_on(self, printing) -> None:
        printing.start()
        printing.prints(2, 3)
        printing.machine.takes_none = True
        first = printing.run
        runner.stop(first)
        printing.machine.takes_none = False
        run = runner.ready([{"from_layer": 8, "to_layer": 9, "speed_percent": 50}], lambda: printing.adapter)
        run.speed.follow(first.speed, printing.adapter)
        printing.run = runner.begin(run, lambda: printing.adapter, poll_s=0.01)
        printing.prints(6)

        assert printing.ran[6] == 100


class _Silent(_Printer):
    """A printer that says its layer and never the speed it is at."""


class TestAPrinterThatNeverSaysItsSpeed:
    def test_goes_back_to_the_sliced_speed_and_that_is_said_to_be_unconfirmed(self) -> None:
        printer = _Silent([3, 3, 3, 6, 6])
        run = runner.start(SLOW, lambda: printer, poll_s=0.005)
        _until(lambda: printer.sent == ["M220 S50", "M220 S100"], "the return")
        looks = printer.looks
        _until(lambda: printer.looks > looks + 5, "more looks")
        runner.stop(run)

        assert printer.sent == ["M220 S50", "M220 S100"], "sent once"
        assert run.speed.said == (
            "Kiln told the printer to go back to 100%, but can't confirm that it did, because this printer doesn't "
            "say its speed. To set it yourself, set the print speed to 100% on the printer's screen or web page."
        )

    def test_an_older_duet_board_is_one(self) -> None:
        board = _Duet()
        try:
            duet = kiln_set_up_on("DuetAdapter", board)
            assert runner.speed_now(duet) == 100
            duet._rrf_generation = 2
            assert runner.speed_now(duet) is None
        finally:
            board.close()


def test_a_stop_nobody_waits_for_any_more_sends_nothing_later() -> None:
    held, reading = threading.Event(), threading.Event()

    class Slow(_Printer):
        def get_job(self):
            job = super().get_job()
            if self.sent:
                reading.set()
                held.wait(30)
            return job

    printer = Slow([3, 3, 3])
    run = runner.start(SLOW, lambda: printer, poll_s=0.005)
    assert reading.wait(30)
    runner.stop(run, timeout_s=0.05)
    assert "can't confirm that its speed is back" in run.speed.said
    held.set()
    run.thread.join(30)

    assert printer.sent == ["M220 S50"]
