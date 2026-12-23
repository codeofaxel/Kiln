"""Where each print has got to is kept per machine on this computer and
outlasts the process.

The store (:mod:`kiln.print_progress`): a record is kept for the MACHINE the
printer registry knows (its serial, else its address), so a registered name,
the ``default`` alias, a name it was renamed to and the adapter itself all
find one record, and no record answers for another machine.  A record written
in one process is read back in a fresh one, a write cut off before it lands
leaves the last record whole, a value no record can hold is never written, a
stop is vouched for only right after a reading that saw the print running,
and Kiln's shared servers keep and read nothing.  And the layers of a sliced
file: where each begins in the file and in a USB printer's card copy, and its
height.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from kiln import print_progress
from kiln.print_progress import StopPoint, clear, last, stopped
from kiln.print_progress import _record_for_tests as record
from kiln.registry import get_printer_registry
from kiln.runtime_env import hosted_multitenant


class _Machine:
    """A printer as the registry sees one: a family, and a serial or an address."""

    def __init__(self, family: str = "octoprint", *, host: str = "", serial: str = "") -> None:
        self.name = family
        self.host = host
        self.serial = serial

    def disconnect(self) -> None:
        pass


def _registered(name: str, machine: _Machine | None = None, **identity: str) -> _Machine:
    machine = machine or _Machine(**identity)
    get_printer_registry().register(name, machine)
    return machine


@pytest.fixture(autouse=True)
def _own_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "kiln_home"
    monkeypatch.setenv("KILN_HOME", str(home))
    print_progress._WRITTEN.clear()
    print_progress._LAST_SEEN.clear()
    print_progress._NAMES.clear()
    return home / "print_progress"


@pytest.fixture
def ender() -> _Machine:
    return _registered("ender", host="http://10.0.0.5")


def _in_a_fresh_process(*pieces: str) -> str:
    """Run the code *pieces* in a new Python process with this one's import
    path and environment, as Kiln after a restart would be, and return what
    it prints."""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    code = "\n".join(textwrap.dedent(piece) for piece in pieces)
    done = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


#: The same printer, registered again in a fresh process.
_FRESH_ENDER = """
    from kiln.registry import get_printer_registry

    class Machine:
        name, host, serial = "octoprint", "10.0.0.5", ""

        def disconnect(self):
            pass

    get_printer_registry().register("ender", Machine())
"""


class TestTheRecord:
    def test_a_record_reads_back_as_written(self, ender: _Machine) -> None:
        before = time.time()
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6, file="/tmp/cube.gcode")

        point = last("ender")

        assert point is not None
        assert (point.printer, point.job, point.file, point.layer, point.z_mm, point.seen_stop_at) == (
            "ender", "CUBE.GCO", "/tmp/cube.gcode", 12, 2.6, None,
        )
        assert before <= point.recorded_at <= time.time()
        assert last(ender) == point  # the adapter finds the same record
        assert last("ender", "CUBE.GCO") == point
        assert last("ender", "OTHER.GCO") is None

    def test_a_fresh_process_reads_the_record_a_power_cut_left(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=40, z_mm=8.2)

        said = _in_a_fresh_process(
            _FRESH_ENDER,
            """
            from kiln.print_progress import last
            point = last("ender")
            print(point.job, point.layer, point.z_mm, point.seen_stop_at)
            """
        )

        assert said == "CUBE.GCO 40 8.2 None"

    def test_a_newer_layer_replaces_the_older(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=3, z_mm=0.8)
        record("ender", "CUBE.GCO", layer=4, z_mm=1.0)

        assert last("ender").layer == 4

    def test_a_lower_layer_read_before_the_record_does_not_replace_it(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=51, z_mm=10.4)
        record("ender", "CUBE.GCO", layer=50, z_mm=10.2)

        assert last("ender").layer == 51

    def test_a_lower_layer_of_a_print_started_again_later_replaces_it(
        self, ender: _Machine, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        record("ender", "CUBE.GCO", layer=51, z_mm=10.4)
        later = time.time() + print_progress._LATE_READING_S + 1
        monkeypatch.setattr(print_progress.time, "time", lambda: later)

        record("ender", "CUBE.GCO", layer=2, z_mm=0.6)

        assert last("ender").layer == 2

    def test_a_print_that_stays_on_one_layer_has_its_record_written_again(
        self, ender: _Machine, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        record("ender", "CUBE.GCO", layer=1, z_mm=0.2)
        first = last("ender").recorded_at

        record("ender", "CUBE.GCO", layer=1, z_mm=0.2)
        assert last("ender").recorded_at == first  # not yet due

        later = first + print_progress.REFRESH_S + 1
        monkeypatch.setattr(print_progress.time, "time", lambda: later)
        record("ender", "CUBE.GCO", layer=1, z_mm=0.2)

        assert last("ender").recorded_at == later

    def test_clear_removes_the_record_and_only_for_the_print_it_names(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=7, z_mm=1.6)

        clear("ender", "OTHER.GCO")
        assert last("ender") is not None

        clear("ender", "CUBE.GCO")
        assert last("ender") is None
        clear("ender")  # nothing left: still no error

    @pytest.mark.parametrize(
        ("job", "layer", "z_mm"),
        [
            ("  ", 1, 0.2),
            ("CUBE.GCO", -1, 0.2),
            ("CUBE.GCO", True, 0.2),
            ("CUBE.GCO", 1.5, 0.2),
            ("CUBE.GCO", 1, float("nan")),
            ("CUBE.GCO", 1, float("inf")),
            ("CUBE.GCO", 1, -0.2),
            ("CUBE.GCO", 1, 1e9),
            ("CUBE.GCO", 1, "0.2"),
            ("x" * 600, 1, 0.2),
        ],
    )
    def test_a_value_no_record_can_hold_is_not_written(self, ender: _Machine, job, layer, z_mm, _own_folder: Path) -> None:
        record("ender", job, layer=layer, z_mm=z_mm)

        assert not (_own_folder.exists() and list(_own_folder.glob("*.json")))
        assert last("ender") is None

    def test_a_record_that_cannot_be_written_never_raises(
        self, ender: _Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        blocked = tmp_path / "a_file_not_a_folder"
        blocked.write_text("")
        monkeypatch.setenv("KILN_HOME", str(blocked))

        record("ender", "CUBE.GCO", layer=1, z_mm=0.2)
        clear("ender")
        stopped("ender")

        assert last("ender") is None

    def test_the_folder_keeps_at_most_its_limit_of_records(self, monkeypatch: pytest.MonkeyPatch, _own_folder: Path) -> None:
        monkeypatch.setattr(print_progress, "MAX_RECORDS", 3)
        machines = [_registered(f"printer{n}", host=f"10.0.1.{n}") for n in range(5)]
        for number, machine in enumerate(machines):
            record(machine, "CUBE.GCO", layer=1, z_mm=0.2)
            stamp = 1000 + number
            os.utime(print_progress._file_for(print_progress._machine_of(machine)[0]), (stamp, stamp))

        assert len(list(_own_folder.glob("*.json"))) == 3
        assert last("printer0") is None and last("printer4") is not None

    def test_a_partial_file_or_another_machines_record_reads_as_none(self, ender: _Machine) -> None:
        voron = _registered("voron", host="10.0.0.9")
        record("ender", "CUBE.GCO", layer=1, z_mm=0.2)
        record("voron", "PLATE.gcode", layer=9, z_mm=2.0)
        ender_file = print_progress._file_for(print_progress._machine_of(ender)[0])
        voron_file = print_progress._file_for(print_progress._machine_of(voron)[0])

        ender_file.write_text(voron_file.read_text())  # another machine's record in this one's place
        assert last("ender") is None
        ender_file.write_text('{"schema": 2, "machine": "octoprint:host:10.0.0.5", "job": "CUBE.GCO", "lay')
        assert last("ender") is None
        assert last("voron").layer == 9


class TestOneRecordPerMachine:
    def test_the_default_alias_and_the_printers_own_name_are_one_record(self) -> None:
        machine = _registered("voron", host="http://10.0.0.9:7125/")
        _registered("default", machine)

        record("default", "PLATE.gcode", layer=9, z_mm=2.0)

        assert last("voron").layer == 9
        assert last("default") == last("voron")
        assert last("default").printer == "voron"  # the person's name, never the alias
        clear("default")
        assert last("voron") is None

    def test_a_renamed_printer_keeps_its_record_under_its_new_name(self) -> None:
        _registered("voron", host="10.0.0.9")
        record("voron", "PLATE.gcode", layer=9, z_mm=2.0)

        get_printer_registry().rename("voron", "big-voron")

        point = last("big-voron")
        assert (point.printer, point.layer, point.z_mm) == ("big-voron", 9, 2.0)

    def test_two_printers_of_one_model_never_share_a_record(self) -> None:
        left = _registered("ender-left", host="10.0.0.5")
        right = _registered("ender-right", host="10.0.0.6")

        record(left, "cube.gcode", layer=3, z_mm=0.6)
        record(right, "cube.gcode", layer=7, z_mm=1.4)

        assert (last("ender-left").layer, last("ender-right").layer) == (3, 7)
        clear("ender-left")
        assert last("ender-left") is None and last("ender-right").layer == 7

    def test_a_printer_with_no_record_of_its_own_finds_none_while_others_have_one(self) -> None:
        _registered("voron", host="10.0.0.9")
        _registered("ender", host="10.0.0.5")
        _registered("bambu", serial="01P00A000000001", family="bambu")
        record("voron", "PLATE.gcode", layer=9, z_mm=2.0)
        record("bambu", "cube.3mf", layer=4, z_mm=0.8)

        assert last("ender") is None
        assert last("nobody-by-this-name") is None

    def test_one_address_spelled_two_ways_is_one_machine(self) -> None:
        _registered("ender", host="http://10.0.0.5:80/")
        record(_Machine(host="10.0.0.5:80"), "cube.gcode", layer=2, z_mm=0.4)

        assert last("ender").layer == 2

    def test_a_printer_with_neither_a_serial_nor_an_address_keeps_nothing(self, _own_folder: Path) -> None:
        nameless = _registered("mystery")
        record("mystery", "cube.gcode", layer=2, z_mm=0.4)

        assert last("mystery") is None and last(nameless) is None
        assert not _own_folder.exists() or not list(_own_folder.glob("*.json"))


class TestAStopKilnSaw:
    def test_a_stop_found_right_after_a_reading_of_the_running_print_is_vouched_for(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6)
        written = last("ender").recorded_at
        machine = print_progress._machine_of(ender)[0]
        print_progress._LAST_SEEN[machine] = ("CUBE.GCO", 12, time.time())

        stopped("ender")

        point = last("ender")
        assert point.seen_stop_at is not None and point.seen_stop_at >= written
        assert point.recorded_at == written  # the stop never moves when the record was written

    def test_a_stop_found_long_after_kiln_last_looked_is_not_vouched_for(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6)
        machine = print_progress._machine_of(ender)[0]
        asleep_since = time.time() - 3600  # Kiln last saw it running an hour ago
        print_progress._LAST_SEEN[machine] = ("CUBE.GCO", 12, asleep_since)

        stopped("ender")

        assert last("ender").seen_stop_at is None

    def test_a_stop_this_process_never_saw_running_is_not_vouched_for(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6)
        print_progress._LAST_SEEN.clear()  # a Kiln that started after the print did

        stopped("ender")

        assert last("ender").seen_stop_at is None

    def test_a_stop_at_another_layer_than_the_record_holds_is_not_vouched_for(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6)
        machine = print_progress._machine_of(ender)[0]
        print_progress._LAST_SEEN[machine] = ("CUBE.GCO", 13, time.time())  # the record did not keep up

        stopped("ender")

        assert last("ender").seen_stop_at is None

    def test_the_print_seen_running_again_takes_the_stop_off(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6)
        machine = print_progress._machine_of(ender)[0]
        print_progress._LAST_SEEN[machine] = ("CUBE.GCO", 12, time.time())
        stopped("ender")
        assert last("ender").seen_stop_at is not None

        record("ender", "CUBE.GCO", layer=12, z_mm=2.6)  # resumed on the printer's own screen

        assert last("ender").seen_stop_at is None


def _seen_stopping(ender: _Machine, *, layer: int = 12) -> None:
    """A record of CUBE.GCO at *layer*, and a stop Kiln saw right after it."""
    record("ender", "CUBE.GCO", layer=layer, z_mm=round(0.2 * layer + 0.2, 4),
           next_z_mm=round(0.2 * layer + 0.4, 4), layers=60, top_z_mm=12.2)
    print_progress._LAST_SEEN[print_progress._machine_of(ender)[0]] = ("CUBE.GCO", layer, time.time())
    stopped("ender")
    assert last("ender").seen_stop_at is not None


class TestWhatARecordKeepsForAResume:
    def test_the_next_and_last_layers_heights_and_the_files_layers_read_back(self, ender: _Machine) -> None:
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6, next_z_mm=2.8, layers=60, top_z_mm=12.2)

        point = last("ender")

        assert (point.next_z_mm, point.layers, point.top_z_mm, point.sending_at, point.sent_at) == (
            2.8, 60, 12.2, None, None,
        )

    @pytest.mark.parametrize(
        ("next_z_mm", "layers", "top_z_mm"),
        [(2.4, 60, 12.2), (float("nan"), 60, 12.2), (1e9, 60, 12.2), (2.8, 11, 12.2), (2.8, True, 12.2),
         (2.8, 2.5, 12.2), (2.8, 60, 2.4), (2.8, 60, float("inf"))],
        ids=["next_below", "next_nan", "next_absurd", "fewer_layers_than_reached", "layers_bool", "layers_fraction",
             "top_below", "top_infinite"],
    )
    def test_a_next_or_last_layer_below_this_one_or_a_count_below_the_layer_is_not_written(
        self, ender: _Machine, next_z_mm: float, layers: object, top_z_mm: float,
    ) -> None:
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6, next_z_mm=next_z_mm, layers=layers, top_z_mm=top_z_mm)  # type: ignore[arg-type]

        assert last("ender") is None

    def test_the_whole_parts_height_is_the_files_last_layer(self, tmp_path: Path) -> None:
        path = tmp_path / "cube.gcode"
        path.write_text("".join(f";LAYER_CHANGE\n;Z:{z}\nG1 Z{z}\nG1 X1 E1\n" for z in (0.3, 0.5, 0.7, 1.1)))

        assert print_progress.layers_of(str(path)).tops[-1] == 1.1

    def test_a_record_kept_in_an_older_layout_reads_as_none(self, ender: _Machine, _own_folder: Path) -> None:
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6, next_z_mm=2.8, layers=60)
        path = next(_own_folder.glob("*.json"))
        data = json.loads(path.read_text())
        data["schema"] = 2
        path.write_text(json.dumps(data))

        assert last("ender") is None


class TestMarksOnARecordKilnSawStop:
    def test_a_claim_is_on_the_disk_for_a_fresh_process(self, ender: _Machine) -> None:
        _seen_stopping(ender)

        assert print_progress.claim(ender, "CUBE.GCO", 12) is not None

        said = _in_a_fresh_process(
            _FRESH_ENDER,
            """
            from kiln.print_progress import last
            point = last("ender")
            print(point.layer, point.sending_at is not None, point.sent_at is not None)
            """
        )
        assert said == "12 True False"

    def test_one_claim_per_record_however_many_ask_at_once(self, ender: _Machine) -> None:
        _seen_stopping(ender)
        start = threading.Barrier(8)
        taken: list[float | None] = []

        def ask() -> None:
            start.wait(10)
            taken.append(print_progress.claim(ender, "CUBE.GCO", 12))

        askers = [threading.Thread(target=ask) for _ in range(8)]
        for asker in askers:
            asker.start()
        for asker in askers:
            asker.join(10)

        assert len(taken) == 8 and sum(moment is not None for moment in taken) == 1

    def test_a_claim_given_back_can_be_taken_again_and_only_by_its_own_moment(self, ender: _Machine) -> None:
        _seen_stopping(ender)
        first = print_progress.claim(ender, "CUBE.GCO", 12)
        assert first is not None and print_progress.claim(ender, "CUBE.GCO", 12) is None

        assert print_progress.release(ender, "CUBE.GCO", 12, first + 1.0) is False
        assert print_progress.release(ender, "CUBE.GCO", 12, first) is True

        assert print_progress.claim(ender, "CUBE.GCO", 12) is not None

    def test_lines_the_printer_took_are_noted_and_never_given_back(self, ender: _Machine) -> None:
        _seen_stopping(ender)
        taken = print_progress.claim(ender, "CUBE.GCO", 12)

        assert print_progress.sent(ender, "CUBE.GCO", 12, taken + 1.0) is False
        assert print_progress.sent(ender, "CUBE.GCO", 12, taken) is True
        point = last("ender")
        assert point.sending_at == taken and point.sent_at is not None

        assert print_progress.claim(ender, "CUBE.GCO", 12) is None

    def test_nothing_is_taken_on_a_record_kiln_did_not_see_stop_or_of_another_print_or_layer(
        self, ender: _Machine,
    ) -> None:
        record("ender", "CUBE.GCO", layer=12, z_mm=2.6, next_z_mm=2.8, layers=60)
        assert print_progress.claim(ender, "CUBE.GCO", 12) is None

        _seen_stopping(ender)
        assert print_progress.claim(ender, "OTHER.GCO", 12) is None
        assert print_progress.claim(ender, "CUBE.GCO", 13) is None
        assert (last("ender").sending_at, last("ender").sent_at) == (None, None)

    def test_the_print_seen_running_again_takes_the_marks_off(self, ender: _Machine) -> None:
        _seen_stopping(ender)
        taken = print_progress.claim(ender, "CUBE.GCO", 12)
        print_progress.sent(ender, "CUBE.GCO", 12, taken)

        record("ender", "CUBE.GCO", layer=13, z_mm=2.8, next_z_mm=3.0, layers=60)

        point = last("ender")
        assert (point.layer, point.seen_stop_at, point.sending_at, point.sent_at) == (13, None, None, None)


class TestAReadingIsTimedFromWhenItBegan:
    def test_a_lower_layer_from_a_reading_begun_before_the_record_does_not_replace_it(self, ender: _Machine) -> None:
        """Two readings at once: the one begun first is answered last."""
        record("ender", "CUBE.GCO", layer=51, z_mm=10.4, next_z_mm=10.6, layers=60)
        written = last("ender").recorded_at
        machine = print_progress._machine_of(ender)[0]

        print_progress._keep(machine, "ender", "CUBE.GCO", 50, 10.2, None, read_at=written - 5.0)

        assert last("ender").layer == 51

    def test_a_running_reading_begun_before_a_stop_kiln_saw_does_not_take_it_off(self, ender: _Machine) -> None:
        _seen_stopping(ender)
        seen = last("ender").seen_stop_at
        machine = print_progress._machine_of(ender)[0]

        print_progress._keep(machine, "ender", "CUBE.GCO", 12, 2.6, None, next_z_mm=2.8, layers=60, read_at=seen - 1.0)

        assert last("ender").seen_stop_at == seen


class TestAWriteCutOffBeforeItLands:
    def test_the_last_record_is_still_whole_when_the_move_never_happens(
        self, ender: _Machine, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        record("ender", "CUBE.GCO", layer=20, z_mm=4.2)

        def cut(*_args, **_kwargs):
            raise OSError("the power went before the move")

        with monkeypatch.context() as cutting:
            cutting.setattr(print_progress.os, "replace", cut)
            record("ender", "CUBE.GCO", layer=21, z_mm=4.4)

        point = last("ender")
        assert (point.layer, point.z_mm) == (20, 4.2)

    def test_a_process_that_dies_between_writing_and_moving_leaves_the_last_record(
        self, ender: _Machine, _own_folder: Path,
    ) -> None:
        record("ender", "CUBE.GCO", layer=20, z_mm=4.2)

        # The second process writes its new record to a file of its own and
        # dies at once, before moving it over the old one: a power cut there.
        _in_a_fresh_process(
            _FRESH_ENDER,
            """
            import os
            from kiln import print_progress

            def die(*_args, **_kwargs):
                os._exit(0)

            print_progress.os.replace = die
            print_progress._record_for_tests("ender", "CUBE.GCO", layer=21, z_mm=4.4)
            """
        )

        leftovers = [one for one in _own_folder.iterdir() if one.name.endswith(".tmp")]
        assert leftovers, "the cut-off write left its own file beside the record"
        assert json.loads(leftovers[0].read_text())["layer"] == 21
        said = _in_a_fresh_process(
            _FRESH_ENDER,
            """
            from kiln.print_progress import last
            point = last("ender")
            print(point.layer, point.z_mm)
            """
        )
        assert said == "20 4.2"


class TestKilnsSharedServers:
    def test_nothing_is_written_or_read_there(self, ender: _Machine) -> None:
        voron = _registered("voron", host="10.0.0.9")
        record("ender", "CUBE.GCO", layer=5, z_mm=1.2)
        with hosted_multitenant():
            assert last("ender") is None
            record("voron", "PLATE.gcode", layer=9, z_mm=2.0)
            print_progress._LAST_SEEN[print_progress._machine_of(ender)[0]] = ("CUBE.GCO", 5, time.time())
            stopped("ender")
            clear("ender")
        assert last("ender") is not None  # the shared server removed nothing either
        assert last("ender").seen_stop_at is None
        assert last(voron) is None


_PRUSA = """\
; generated by PrusaSlicer
M140 S60
G28 ; home all
G1 Z5 F3000
;LAYER_CHANGE
;Z:0.2
;HEIGHT:0.2
G1 Z.2 F720
G1 X10 Y10 E1.2 F1200 ; first line
;LAYER_CHANGE
;Z:0.4
;HEIGHT:0.2
G1 Z.4 F720

G1 X20 Y10 E1.2
;LAYER_CHANGE
;Z:0.6
;HEIGHT:0.2
G1 Z.6 F720
G1 X20 Y20 E1.2
M84
"""

_CURA = """\
;FLAVOR:Marlin
;LAYER_COUNT:2
G28
;LAYER:0
G0 F3000 X10 Y10 Z0.3
G1 X20 Y10 E1
;LAYER:1
G0 X20 Y20 Z0.5
G1 X10 Y20 E2
"""


class TestTheLayersOfAFile:
    def test_a_prusa_file_gives_each_layer_its_stated_height_and_its_starts(self, tmp_path: Path) -> None:
        path = tmp_path / "cube.gcode"
        path.write_text(_PRUSA)

        layers = print_progress.layers_of(str(path))

        assert layers.tops == (0.2, 0.4, 0.6)
        raw = _PRUSA.encode()
        assert layers.size == len(raw)
        assert [raw[start:].split(b"\n", 1)[0] for start in layers.starts] == [b";LAYER_CHANGE"] * 3
        commands = [print_progress.card_line(line) for line in _PRUSA.splitlines()]
        commands = [c for c in commands if c]
        for one, ending in ((0, b"\n"), (1, b"\r\n")):
            card = b"".join(c.encode() + ending for c in commands)
            assert layers.card_sizes[one] == len(card)
            firsts = [card[start:].split(ending, 1)[0] for start in layers.card_starts[one]]
            assert firsts == [b"G1 Z.2 F720", b"G1 Z.4 F720", b"G1 Z.6 F720"]

    def test_a_position_maps_to_the_layer_being_read_in_each_copy(self, tmp_path: Path) -> None:
        path = tmp_path / "cube.gcode"
        path.write_text(_PRUSA)
        layers = print_progress.layers_of(str(path))

        for size, starts in (
            (layers.size, layers.starts),
            (layers.card_sizes[0], layers.card_starts[0]),
            (layers.card_sizes[1], layers.card_starts[1]),
        ):
            assert layers.layer_at(0, size) is None
            assert layers.layer_at(starts[0], size) is None  # its first line not read yet
            assert layers.layer_at(starts[0] + 1, size) == 1
            assert layers.layer_at(starts[1] + 1, size) == 2
            assert layers.layer_at(size, size) == 3
        assert layers.layer_at(10, layers.size + 7) is None  # a copy of another size is not this file

    def test_a_cura_file_takes_each_layers_height_from_its_first_move(self, tmp_path: Path) -> None:
        path = tmp_path / "cube.gcode"
        path.write_text(_CURA)

        assert print_progress.layers_of(str(path)).tops == (0.3, 0.5)

    def test_a_large_file_is_read_on_a_thread_of_its_own_and_answers_once_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        path = tmp_path / "large.gcode"
        path.write_text(_PRUSA)
        monkeypatch.setattr(print_progress, "_READ_NOW_BYTES", 10)
        print_progress._TABLES.clear()

        assert print_progress._layers_for(str(path), None) is None  # not read yet: nothing to map
        deadline = time.time() + 10
        while time.time() < deadline and print_progress._layers_for(str(path), None) is None:
            time.sleep(0.01)

        assert print_progress._layers_for(str(path), None).tops == (0.2, 0.4, 0.6)

    @pytest.mark.parametrize(
        "text",
        [
            "G28\nG1 X1 Y1 E1\n",  # no layer lines
            ";LAYER_CHANGE\n;Z:0.4\nG1 X1 E1\n;LAYER_CHANGE\n;Z:0.2\nG1 X2 E1\n",  # heights come down
            ";LAYER:0\nG1 X1 E1\n",  # a layer with no height
            "G91\n;LAYER:0\nG1 Z0.2\n",  # a height given only as a step
        ],
        ids=["no_layers", "heights_come_down", "no_height", "relative_height"],
    )
    def test_a_file_kiln_cannot_read_heights_from_has_none(self, tmp_path: Path, text: str) -> None:
        path = tmp_path / "odd.gcode"
        path.write_text(text)

        assert print_progress.layers_of(str(path)) is None


def test_the_stop_point_is_the_interface_the_resume_doors_read() -> None:
    fields = [f.name for f in StopPoint.__dataclass_fields__.values()]
    assert fields == [
        "printer", "job", "file", "layer", "z_mm", "recorded_at", "seen_stop_at",
        "next_z_mm", "layers", "top_z_mm", "sending_at", "sent_at",
    ]
    point = StopPoint("ender", "CUBE.GCO", None, 1, 0.2, 1.0)  # built as before the stop proof
    assert point.seen_stop_at is None
    with pytest.raises(AttributeError):
        point.layer = 2  # type: ignore[misc]
