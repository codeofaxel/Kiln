"""A firmware resume sets a printer's height only from Kiln's record of this
very print, once the person has looked at the part, once, and says which file
its layers count in.

Kiln watches an OctoPrint print through the real adapter and the real
recorder hooks, with only OctoPrint's side of the wire stood in, the print
stops, and then the resume door is called as an agent calls it, while every
line OctoPrint is asked to send is watched.  The door refuses, and sends
nothing, when:

* the height asked is clearly not the record's (one of the two is of another
  print); the person is asked about the record all the same, and nothing
  moves without their yes;
* the printer says the print finished, or its own history shows a print of
  the file ending after Kiln saw this one stop;
* the record's height was already set on the printer, or may have been;
* Kiln's last look at the running print was too long before the stop.

A real power cut still resumes, with OctoPrint's clock set apart from this
computer's, and the reply names the layer and file to resume from once.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import requests
import responses

import kiln.server as srv
from kiln import auto_record_hook, monitor_twin, print_progress, screen_code
from kiln.printers import engagement
from kiln.printers.base import name_printer_for_outcomes
from kiln.printers.octoprint import OctoPrintAdapter
from kiln.registry import PrinterRegistry
from tests._the_persons_look import after_a_yes, code_of, the_screen

_HOST = "http://octopi.local"
_ARGS = {"printer_name": "ender", "job_id": "", "hotend_temp_c": 210.0, "bed_temp_c": 60.0}

#: What OctoPrint says of its printer.
_PRINTING = {"printing": True, "operational": True}
_LOST = {"error": True, "closedOrError": True}
_IDLE = {"operational": True, "ready": True, "printing": False, "paused": False}


def _gcode(first: int, last: int) -> str:
    """A sliced file holding layers *first* to *last* of a print whose
    layers are 0.2 mm apart, each at its own height above the bed."""
    lines = ["; sliced for a test", "M140 S60", "M104 S200", "G28 X Y"]
    for number in range(first, last + 1):
        z = round(0.2 * number, 2)
        lines += [";LAYER_CHANGE", f";Z:{z}", ";HEIGHT:0.2", f"G1 Z{z} F720", f"G1 X{10 + number % 50} Y10 E1.2 F1200"]
    lines += ["G1 Z70 F600", "M84"]
    return "\n".join(lines) + "\n"


class OctoPrint:
    """OctoPrint on the wire for one printer: its printer, its job, its
    clock, its own record of each file, and every line it is asked to send."""

    def __init__(self, raw: bytes, job: str) -> None:
        self.raw, self.job = raw, job
        self.flags = dict(_PRINTING)
        self.reachable = True
        self.position = 0
        self.completion: float | None = 40.0
        self.selected: str | None = job
        self.clock_s = 0.0  # OctoPrint's clock less this computer's
        self.entries: dict[str, dict[str, Any]] = {}
        self.sent: list[str] = []
        self.answer = (204, "")  # what OctoPrint answers a command
        self.takes_lines = True  # whether it takes a command's lines before it answers
        self.command_raises: BaseException | None = None  # what sending a command raises instead
        self.files_answer: tuple[int, str] | None = None  # its file list, when not its own
        self.keeps_clock = True  # whether it keeps temperature readings to read its clock from
        self.while_sending: Any = None  # run once OctoPrint has taken a command's lines

    def at_layer(self, number: int) -> None:
        self.position = self.raw.index(f"G1 Z{round(0.2 * number, 2)} F720".encode()) + 3

    def holds(self, name: str, *, changed_s_ago: float = 86400.0) -> None:
        """OctoPrint holds *name*, changed that long ago, never printed since."""
        self.entries[name] = {
            "name": name, "path": name, "type": "machinecode", "date": int(time.time() + self.clock_s - changed_s_ago),
        }

    def logged(self, name: str, *, ended_s_ago: float, finished: bool) -> None:
        """OctoPrint's record of *name*: its last print ended that long ago."""
        self.holds(name)
        self.entries[name]["prints"] = {
            "success": int(finished), "failure": int(not finished),
            "last": {"date": int(time.time() + self.clock_s - ended_s_ago), "success": finished, "printTime": 600.0},
        }

    def install(self, wire: responses.RequestsMock) -> None:
        def reached() -> None:
            if not self.reachable:
                raise requests.exceptions.ConnectionError("network unreachable")

        def printer(request: Any) -> tuple[int, dict, str]:
            reached()
            if "history=" in request.url:
                now = int(time.time() + self.clock_s)
                history = [{"time": now - 4, "tool0": {"actual": 25.0}}, {"time": now - 2, "tool0": {"actual": 25.0}}]
                history = history if self.keeps_clock else []
                return 200, {}, json.dumps({"state": {"flags": self.flags}, "temperature": {"history": history}})
            return 200, {}, json.dumps({"state": {"flags": self.flags}, "temperature": {}})

        def job(_request: Any) -> tuple[int, dict, str]:
            reached()
            size = len(self.raw) if self.selected == self.job else 1000
            return 200, {}, json.dumps({
                "job": {"file": {"name": self.selected, "size": size if self.selected else None}},
                "progress": {"completion": self.completion, "filepos": self.position, "printTime": 600},
            })

        def files(_request: Any) -> tuple[int, dict, str]:
            reached()
            if self.files_answer is not None:
                return self.files_answer[0], {}, self.files_answer[1]
            return 200, {}, json.dumps({"files": list(self.entries.values()), "free": 1_000_000})

        def one_file(request: Any) -> tuple[int, dict, str]:
            reached()
            held = self.entries.get(request.url.rsplit("/", 1)[-1])
            return (200, {}, json.dumps(held)) if held is not None else (404, {}, "Not found")

        def command(request: Any) -> tuple[int, dict, str]:
            reached()
            if self.command_raises is not None:
                raise self.command_raises
            if self.takes_lines:
                self.sent.extend(json.loads(request.body)["commands"])
            if self.while_sending is not None:
                self.while_sending()
            return self.answer[0], {}, self.answer[1]

        wire.add_callback(responses.GET, f"{_HOST}/api/printer", callback=printer)
        wire.add_callback(responses.GET, f"{_HOST}/api/job", callback=job)
        wire.add_callback(responses.GET, f"{_HOST}/api/files/local", callback=files)
        wire.add_callback(responses.GET, re.compile(rf"{_HOST}/api/files/local/.+"), callback=one_file)
        wire.add_callback(responses.POST, f"{_HOST}/api/printer/command", callback=command)

    def heights_set(self) -> list[str]:
        return [line for line in self.sent if line.startswith("G92 Z")]


@pytest.fixture
def shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """One Marlin printer behind OctoPrint, ``ender``, in a real registry, on
    a Pro plan, with Kiln's records in a folder of this test's own."""
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln_home"))
    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", tmp_path / "slices.json")
    monkeypatch.setattr(print_progress, "_WRITTEN", {})
    monkeypatch.setattr(print_progress, "_LAST_SEEN", {})
    monkeypatch.setattr(print_progress, "_NAMES", {})
    monkeypatch.setattr(auto_record_hook, "_HOOK_STATE", auto_record_hook._HookState())
    registry = PrinterRegistry()
    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: registry)
    monkeypatch.setattr("kiln.registry.get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_check_auth", lambda _scope: None)
    monkeypatch.setattr(srv, "_emergency_latch_error", lambda *_a, **_k: None)
    monkeypatch.setattr("kiln.licensing.check_tier", lambda *_a, **_k: (True, None))
    monkeypatch.setattr("kiln.account_plan._covers", lambda _required: True)
    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: False)
    shown = the_screen(monkeypatch)

    def sliced(name: str, text: str) -> bytes:
        model, gcode = tmp_path / f"{Path(name).stem}.stl", tmp_path / name
        model.write_text("solid t\nendsolid t\n")
        gcode.write_text(text)
        monitor_twin.note_sliced(str(model), str(gcode))
        return gcode.read_bytes()

    def printer() -> OctoPrintAdapter:
        adapter = OctoPrintAdapter(host=_HOST, api_key="k", retries=1)
        if "ender" in registry.list_names():
            registry.unregister("ender")
        registry.register("ender", adapter)
        name_printer_for_outcomes(adapter, "ender")
        return adapter

    def restart() -> OctoPrintAdapter:
        """Kiln closed and opened again: only what is on the disk is left."""
        print_progress._WRITTEN.clear()
        print_progress._LAST_SEEN.clear()
        print_progress._NAMES.clear()
        monkeypatch.setattr(auto_record_hook, "_HOOK_STATE", auto_record_hook._HookState())
        return printer()

    with responses.RequestsMock(assert_all_requests_are_fired=False) as wire:
        yield type("Shop", (), {"wire": wire, "sliced": staticmethod(sliced), "printer": staticmethod(printer),
                                "restart": staticmethod(restart), "home": tmp_path / "kiln_home", "screen": shown})
    screen_code._reset_for_tests()


def _watched_to(shop: Any, *, job: str = "cube.gcode", first: int = 1, last: int = 300,
                layers: tuple[int, ...] = (248, 249, 250), cut: str = "power") -> tuple[OctoPrint, OctoPrintAdapter]:
    """Kiln watches *job* (layers *first* to *last*) through the real adapter
    up to the last of *layers*, then the stop: OctoPrint says it lost the
    printer (``power``), or this computer loses OctoPrint (``drop``)."""
    octoprint = OctoPrint(shop.sliced(job, _gcode(first, last)), job)
    octoprint.install(shop.wire)
    adapter = shop.printer()
    for number in layers:
        octoprint.at_layer(number)
        adapter.get_state()
        adapter.get_job()
    if cut == "power":
        octoprint.flags = dict(_LOST)
    else:
        octoprint.reachable = False
    adapter.get_state()
    point = print_progress.last(adapter)
    assert point is not None and point.seen_stop_at is not None, point
    return octoprint, adapter


def _back_on(octoprint: OctoPrint, *, selected: str | None = None, completion: float | None = None) -> None:
    """The printer is on again with no print on it; OctoPrint answers, its
    job naming *selected* at *completion*."""
    octoprint.reachable = True
    octoprint.flags = dict(_IDLE)
    octoprint.selected, octoprint.completion = selected, completion


def _ask(**asked: Any) -> dict[str, Any]:
    """One call, as an agent makes it."""
    return srv.firmware_resume_print(**{**_ARGS, "file_name": "cube.gcode", **asked})


def _resume(**asked: Any) -> dict[str, Any]:
    """The call, the person's yes when it waits for their look, and the call again."""
    return after_a_yes(lambda: _ask(**asked))


def _refused(out: dict[str, Any]) -> tuple[str, str]:
    assert out["success"] is False, out
    error = out["error"]
    return (error["code"], error["message"]) if isinstance(error, dict) else (out.get("code"), error)


class TestARecordOfAnEarlierPrint:
    """Kiln saw print 1 of ``cube.gcode`` stop at layer 250 (50 mm); print 2
    of the same file was started from OctoPrint's own page and stopped at
    20 mm, and Kiln never read it."""

    def test_a_height_clearly_not_the_records_is_refused_without_naming_one_to_ask_for(self, shop):
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()

        code, said = _refused(_ask(z_height_mm=20.0))

        assert code == "RESUME_STOP_DISAGREES"
        assert "one of the two is of another print" in said and "50 mm" not in said.split("record has")[0]
        assert "Kiln did not move the printer" in said and "start the print again" in said
        assert "Ask again without the height and Kiln asks the person" in said
        assert octoprint.sent == [] and shop.screen == []

    def test_after_that_the_person_decides_and_nothing_moves_without_their_yes(self, shop):
        """The record is not given up on a number; the person looks."""
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()
        _refused(_ask(z_height_mm=20.0))

        for asked in ({}, {"z_height_mm": 50.0}, {"z_height_mm": 50.0, "layer_number": 250}):
            code, said = _refused(_ask(**asked))
            assert code == "RESUME_LOOK_FIRST" and "look at the part" in said
        assert octoprint.sent == [] and print_progress.last(shop.printer()).sending_at is None

    def test_the_printers_own_history_of_a_later_print_refuses_the_record(self, shop):
        """OctoPrint logged print 2 failing twenty minutes after Kiln saw
        print 1 stop: even the record's own height is refused."""
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        octoprint.logged("cube.gcode", ended_s_ago=60.0, finished=False)
        _earlier(shop.restart(), 1200.0)

        code, said = _refused(_resume(z_height_mm=50.0))

        assert code == "RESUME_RECORD_OUTDATED" and "own history" in said and "earlier print" in said
        assert octoprint.sent == []

    def test_a_file_changed_on_the_printer_after_the_record_refuses_it(self, shop):
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        octoprint.holds("cube.gcode", changed_s_ago=0.0)  # uploaded again: OctoPrint keeps no history over it
        _earlier(shop.restart(), 600.0)

        code, said = _refused(_resume(z_height_mm=50.0))

        assert code == "RESUME_RECORD_OUTDATED" and "changed after" in said
        assert octoprint.sent == []


def _earlier(adapter: OctoPrintAdapter, seconds: float) -> None:
    """Kiln's record on the disk, as if the watch and the stop it holds came
    *seconds* earlier than this test ran them."""
    path = print_progress._file_for(print_progress._machine_of(adapter)[0])
    data = json.loads(path.read_text())
    data.update(recorded_at=data["recorded_at"] - seconds, seen_stop_at=data["seen_stop_at"] - seconds)
    path.write_text(json.dumps(data))


class TestAPrintThatFinishedUnwatched:
    """This computer lost OctoPrint (stop marked seen), the printer printed
    on and finished, and Kiln was closed before it read the printer again."""

    def test_the_printers_job_saying_it_finished_refuses_the_resume(self, shop):
        octoprint, _adapter = _watched_to(shop, cut="drop")
        _back_on(octoprint, selected="cube.gcode", completion=100.0)
        octoprint.position = len(octoprint.raw)
        shop.restart()

        code, said = _refused(_resume(z_height_mm=50.0))

        assert code == "RESUME_PRINT_FINISHED" and "finished" in said and "Kiln did not move the printer" in said
        assert octoprint.sent == []

    def test_the_printers_history_saying_it_finished_refuses_it_with_no_job_selected(self, shop):
        octoprint, _adapter = _watched_to(shop, cut="drop")
        _back_on(octoprint)  # OctoPrint restarted since: no job selected
        octoprint.logged("cube.gcode", ended_s_ago=0.0, finished=True)
        shop.restart()

        code, said = _refused(_resume(z_height_mm=50.0))

        assert code == "RESUME_PRINT_FINISHED" and "history" in said
        assert octoprint.sent == []

    def test_another_print_on_the_printer_since_refuses_the_record(self, shop):
        octoprint, _adapter = _watched_to(shop, cut="drop")
        _back_on(octoprint, selected="bracket.gcode", completion=100.0)
        shop.restart()

        code, said = _refused(_resume(z_height_mm=50.0))

        assert code == "RESUME_RECORD_OUTDATED" and "bracket.gcode" in said
        assert octoprint.sent == []


class TestARealPowerCutStillResumes:
    @pytest.mark.parametrize("octoprint_clock_s", [0.0, 3600.0, -3600.0])
    def test_octoprint_kept_running_and_logged_the_cut(self, shop, octoprint_clock_s):
        octoprint, _adapter = _watched_to(shop)
        octoprint.clock_s = octoprint_clock_s
        _back_on(octoprint, selected="cube.gcode", completion=83.3)
        octoprint.logged("cube.gcode", ended_s_ago=0.0, finished=False)
        shop.restart()

        out = _resume(z_height_mm=50.0)

        assert out["success"] is True, out
        assert octoprint.heights_set() == ["G92 Z52.0"]

    def test_octoprint_restarted_too_and_kiln_uses_its_own_record_with_no_height_asked(self, shop):
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()

        asked = _ask()
        out = after_a_yes(_ask)

        assert code_of(asked) == "RESUME_LOOK_FIRST"
        assert "no longer holds this file or its history, so Kiln can't tell" in asked["question"]
        assert out["success"] is True, out
        assert octoprint.heights_set() == ["G92 Z52.0"]


class TestTheReplyNamesOneLayerAndItsFile:
    def test_the_reply_names_the_stop_and_the_layer_to_resume_from_in_one_way(self, shop):
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()

        out = _resume(z_height_mm=50.0)

        assert out["success"] is True, out
        assert "resumed_at_layer" not in out
        assert out["stopped_at"] == {
            "layer": 250, "layers": 300, "z_mm": 50.0, "part_height_mm": 60.0, "file": "cube.gcode",
            "read_from": "Kiln's own record",
        }
        assert out["resume_from_layer"] == 251
        message = out["message"]
        assert "at layer 250." not in message
        assert "start the resume from layer 251 of" in message and "about 50.2 mm" in message


class TestAResumeFileItsOwnLayersCount:
    """The resume file holds the original's layers 251 to 300 at their real
    heights; Kiln watched it to its own 10th layer (52 mm) and saw the cut."""

    def _cut(self, shop: Any) -> OctoPrint:
        octoprint, _adapter = _watched_to(
            shop, job="cube_from_251.gcode", first=251, last=300, layers=(259, 260),
        )
        _back_on(octoprint)
        shop.restart()
        return octoprint

    def test_a_height_25_layers_off_is_refused(self, shop):
        octoprint = self._cut(shop)

        code, _said = _refused(_resume(file_name="cube_from_251.gcode", z_height_mm=47.0))

        assert code == "RESUME_STOP_DISAGREES"
        assert octoprint.sent == []

    def test_the_next_layer_and_its_height_come_from_the_file(self, shop):
        octoprint = self._cut(shop)

        out = _resume(file_name="cube_from_251.gcode", z_height_mm=52.0)

        assert out["success"] is True, out
        assert octoprint.heights_set() == ["G92 Z54.0"]
        assert "about 52.2 mm" in out["message"] and "about 57.2" not in out["message"]
        assert "start the resume from layer 11 of" in out["message"]
        assert out["stopped_at"]["file"] == "cube_from_251.gcode" and out["resume_from_layer"] == 11

    def test_a_layer_counted_in_the_original_file_is_refused_and_leaves_the_record_usable(self, shop):
        octoprint = self._cut(shop)

        code, said = _refused(_resume(file_name="cube_from_251.gcode", z_height_mm=52.0, layer_number=260))

        assert code == "RESUME_STOP_DISAGREES" and "counted in another file" in said
        assert "Ask again with " not in said and "Ask again without the layer" in said
        assert octoprint.sent == []
        assert _resume(file_name="cube_from_251.gcode", z_height_mm=52.0)["success"] is True


class TestOnePositioningPerRecord:
    def test_a_second_call_lifts_nothing(self, shop):
        """A retry after a lost reply: the nozzle was lifted once already."""
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()

        first = _resume(z_height_mm=50.0)
        code, said = _refused(_resume(z_height_mm=50.0))

        assert first["success"] is True
        assert code == "RESUME_ALREADY_SET" and "start the resume from layer 251 of" in said.lower()
        z_lines = [line for line in octoprint.sent if " Z" in line or line in ("G91", "G90")]
        assert z_lines == ["G91", "G1 Z2.0 F300", "G90", "G92 Z52.0"]

    def test_the_mark_is_on_the_disk_for_the_next_kiln(self, shop):
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()
        assert _resume(z_height_mm=50.0)["success"] is True

        read = textwrap.dedent(f"""
            from kiln import print_progress

            class Machine:
                name, host, serial = "octoprint", {_HOST!r}, ""

            point = print_progress.last(Machine())
            print(point.layer, "set" if point.sent_at else "not set")
        """)
        env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
        done = subprocess.run([sys.executable, "-c", read], env=env, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr
        assert done.stdout.split() == ["250", "set"]

        shop.restart()
        code, _said = _refused(_resume(z_height_mm=50.0))
        assert code == "RESUME_ALREADY_SET" and octoprint.heights_set() == ["G92 Z52.0"]


class TestALookAtTheRunningPrintIsTimedFromWhenItBegan:
    def test_a_job_reading_answered_late_does_not_vouch_for_the_stop(self, shop, monkeypatch):
        """The job reading began ten seconds before Kiln had its answer (a slow
        read, or a laptop asleep mid-read); then the printer went dark."""
        clock = [time.time()]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        octoprint = OctoPrint(shop.sliced("cube.gcode", _gcode(1, 300)), "cube.gcode")
        octoprint.install(shop.wire)
        adapter = shop.printer()
        octoprint.at_layer(250)
        adapter.get_state()
        adapter.get_job()

        stall = adapter._get_json

        def slow(path: str, **kwargs: Any) -> Any:
            answer = stall(path, **kwargs)
            if path == "/api/job":
                clock[0] += 10.0
            return answer

        monkeypatch.setattr(adapter, "_get_json", slow)
        adapter.get_job()
        octoprint.flags = dict(_LOST)
        adapter.get_state()
        monkeypatch.setattr(adapter, "_get_json", stall)

        assert print_progress.last(adapter).seen_stop_at is None
        _back_on(octoprint)
        code, said = _refused(_resume(z_height_mm=50.0))
        assert code == "RESUME_STOP_NOT_KNOWN" and "did not see it stop" in said
        assert octoprint.sent == []


class TestTheRecordIsJudgedByItsOwnPrint:
    """The printer's own job is judged against the print Kiln's record is of,
    whatever names the resume was handed."""

    def test_a_file_name_and_a_job_naming_two_prints_are_refused(self, shop):
        """The printer holds bracket.gcode, cut at 40%; the resume names it as
        its file and names Kiln's record of cube.gcode as its job."""
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint, selected="bracket.gcode", completion=40.0)
        shop.restart()

        code, said = _refused(_resume(file_name="bracket.gcode", job_id="cube.gcode", z_height_mm=50.0))

        assert code == "RESUME_NAMES_TWO_PRINTS" and "bracket.gcode" in said and "cube.gcode" in said
        assert octoprint.sent == []

    def test_a_job_id_that_is_not_a_file_name_names_no_second_print(self, shop):
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()

        assert _resume(job_id="job-17", z_height_mm=50.0)["success"] is True
        assert octoprint.heights_set() == ["G92 Z52.0"]

    def test_another_file_the_printer_holds_with_no_progress_refuses_the_record(self, shop):
        """A print cancelled on OctoPrint's own page shows no progress, so a
        file the printer holds with none may still have printed."""
        octoprint, _adapter = _watched_to(shop, cut="drop")
        _back_on(octoprint, selected="bracket.gcode", completion=None)
        shop.restart()

        code, said = _refused(_resume(z_height_mm=50.0))

        assert code == "RESUME_RECORD_OUTDATED" and "bracket.gcode" in said
        assert octoprint.sent == []

    def test_a_copy_of_the_file_on_this_computer_is_judged_by_the_records_own_print(self, shop, tmp_path):
        """The resume names a copy of the print file under another name: the
        record is found by its bytes, and the printer still naming the
        record's print at 83% is a real power cut."""
        octoprint, _adapter = _watched_to(shop)
        copy = tmp_path / "my copy.gcode"
        copy.write_bytes(octoprint.raw)
        _back_on(octoprint, selected="cube.gcode", completion=83.3)
        shop.restart()

        out = _resume(file_name=str(copy), z_height_mm=50.0)

        assert out["success"] is True, out
        assert octoprint.heights_set() == ["G92 Z52.0"]

    def test_another_files_print_ending_after_the_stop_refuses_it_from_the_history(self, shop):
        """OctoPrint restarted since (no job selected); its history logged a
        print of another file ending after Kiln saw this one stop."""
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        octoprint.logged("bracket.gcode", ended_s_ago=60.0, finished=True)
        _earlier(shop.restart(), 1200.0)

        code, said = _refused(_resume(z_height_mm=50.0))

        assert code == "RESUME_RECORD_OUTDATED" and "bracket.gcode" in said
        assert octoprint.sent == []


class TestTheRecordIsTakenBeforeALineIsSent:
    def test_two_calls_at_once_lift_once(self, shop):
        """A second call while the first is still waiting on OctoPrint's
        answer: one positioning, the other refused."""
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()
        inside, go_on = threading.Event(), threading.Event()
        holds = [True]

        def hold_the_first() -> None:
            if holds.pop() if holds else False:
                inside.set()
                go_on.wait(10)

        octoprint.while_sending = hold_the_first
        outs: list[dict[str, Any]] = []
        first = threading.Thread(target=lambda: outs.append(_resume(z_height_mm=50.0)))
        first.start()
        assert inside.wait(10)
        second = _resume(z_height_mm=50.0)
        go_on.set()
        first.join(10)

        assert outs and outs[0]["success"] is True, outs
        assert _refused(second)[0] == "RESUME_SEND_UNSURE"
        assert _refused(_ask(z_height_mm=50.0))[0] == "RESUME_ALREADY_SET"
        assert octoprint.heights_set() == ["G92 Z52.0"]

    def test_a_send_octoprint_took_and_did_not_finish_cleanly_keeps_the_record_taken(self, shop):
        """OctoPrint took the lines and answered with an error: the printer may
        have moved, so the refusal says so and a retry sends nothing."""
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()
        octoprint.answer = (500, "Internal Server Error")

        out = _resume(z_height_mm=50.0)
        code, said = _refused(out)

        assert code == "RESUME_SEND_UNSURE" and "may already have moved" in said
        assert "start the resume from layer 251 of" in said and "Look at the printer" in said
        assert "HTTP 500" in out["detail"]
        octoprint.answer = (204, "")
        sent = list(octoprint.sent)
        code, said = _refused(_ask(z_height_mm=50.0))
        assert code == "RESUME_SEND_UNSURE" and "never learned whether they arrived" in said
        assert octoprint.sent == sent

    def test_a_number_the_printer_does_not_take_is_refused_before_anyone_is_asked(self, shop):
        octoprint, _adapter = _watched_to(shop)
        _back_on(octoprint)
        shop.restart()

        out = _ask(z_height_mm=50.0, hotend_temp_c=999.0)

        assert out["success"] is False and octoprint.sent == [] and shop.screen == []
        assert "Kiln did not move the printer" in out["error"]["message"]
        assert _resume(z_height_mm=50.0)["success"] is True
        assert octoprint.heights_set() == ["G92 Z52.0"]
