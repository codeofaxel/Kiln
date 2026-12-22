"""A print paused by an open door is a paused print, at every door that says so.

A Bambu printer sends a code with every stop.  Where the code names a pause (a
door open, a person, the file) Kiln says the pause and how to go on; where it
names a fault, the maker's own sentence for the exact code comes before
anything Kiln can say about the group it belongs to; and a group is only ever
said as a group.  The replay is a real door opened during a start-up
(``tests/data/bambu_five_tool_start_up_reports.json``).
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

import kiln.server  # noqa: F401  (registers the tool plugins)
from kiln import auto_record_hook as hook
from kiln.printers import bambu as bambu_mod
from kiln.printers import bambu_hms_text
from kiln.printers.bambu import BambuAdapter, compose_bambu_faults, describe_bambu_filament_fault_public
from kiln.printers.bambu_pauses import pause_named_by
from kiln.printers.base import (
    JobProgress,
    PrinterState,
    PrinterStatus,
    describe_screen_faults,
    ending_on_evidence,
    fault_banner,
    format_error_code,
)

REPORTS: list[list[Any]] = json.loads(
    (Path(__file__).parent / "data" / "bambu_five_tool_start_up_reports.json").read_text()
)
SERIAL = "33100A000000001"
DOOR = 0x0300_8042
#: What the printer's own screen says for it, on this kind of printer.
SCREEN = "Front door is open; printing will pause after the current movement. Close the door and tap Resume to continue."
#: Words that would make a pause a fault, or point a person at the wrong thing.
WRONG = re.compile(r"toolhead|extruder|clear_printer_error|\bfault\b|faulted|error detected", re.IGNORECASE)


def _paused_report(code: int = DOOR) -> dict[str, Any]:
    """Everything the printer had sent when the door opened."""
    seen: dict[str, Any] = {"subtask_name": "keychain"}
    for _, changed in REPORTS:
        seen.update(changed)
        if changed.get("gcode_state") == "PAUSE":
            break
    return {**seen, "print_error": code}


@pytest.fixture
def screen_text():
    """The maker's sentences already on this computer."""
    def know(**sentences: str) -> None:
        table = {"device_type": SERIAL[:3], "fetched_at": time.time(), "device_error": {}, "device_hms": {}}
        for code, text in sentences.items():
            digits = code.lstrip("_")
            table["device_hms" if len(digits) == 16 else "device_error"][digits] = text
        bambu_hms_text._tables[SERIAL[:3]] = table

    return know


def _adapter(report: dict[str, Any]) -> BambuAdapter:
    adapter = BambuAdapter(
        host="192.0.2.44", access_code="12345678", serial=SERIAL, timeout=2, printer_model="bambu_p3c",
    )
    adapter._get_cached_status = lambda: report  # type: ignore[method-assign]
    adapter._gcode_state_age_locked = lambda: 1.0  # type: ignore[method-assign]
    adapter.get_snapshot = lambda: None  # type: ignore[method-assign]
    return adapter


@pytest.fixture(params=[False, True], ids=["without the maker's list", "with the maker's sentence"])
def door(request, screen_text) -> BambuAdapter:
    if request.param:
        screen_text(_03008042=SCREEN)
    return _adapter(_paused_report())


def _at_the_tools(adapter: BambuAdapter, monkeypatch) -> dict[str, str]:
    """What each door a person can ask says while the door is open."""
    from kiln import server
    from kiln.cli.output import format_status

    monkeypatch.setattr(server, "_get_adapter", lambda *a, **k: adapter)
    state, job = adapter.get_state(), adapter.get_job()

    def status(**kw: Any) -> str:
        # Without the standing descriptions of what Kiln's watchers do and what the printer can do.
        said = {k: v for k, v in server.printer_status(**kw).items() if k not in ("kiln_watch", "capabilities")}
        return json.dumps(said, default=str)

    return {
        "printer_status": status(),
        "printer_status lite": status(detail="lite"),
        "monitor_print": str(server.monitor_print(include_snapshot=False)),
        "terminal": format_status(state.to_dict(), job.to_dict()),
        "banner": json.dumps(fault_banner(state, printer_name="bench"), default=str),
    }


class TestTheOpenDoor:
    def test_the_printer_is_paused_not_in_error(self, door):
        state = door.get_state()
        assert (state.state, state.last_known_state, state.pause_kind) == (PrinterStatus.PAUSED, None, "door")
        assert "door is open" in state.fault_note.lower() or "cover is open" in state.fault_note
        assert "Close the front door" in state.fault_remedy and "resume_print" in state.fault_remedy

    def test_every_door_says_the_pause_and_none_a_fault(self, door, monkeypatch):
        for name, said in _at_the_tools(door, monkeypatch).items():
            told = re.sub(r'"?(fault_note|fault_remedy|fault_warning|printer_fault|faults)"?', "", said)
            assert "door" in told.lower(), name
            assert "resume_print" in told, name
            assert not WRONG.search(told), (name, WRONG.search(told), said)

    def test_a_waiting_agent_is_told_to_close_it(self, door, monkeypatch):
        from kiln import server
        from kiln.plugins.monitoring_tools import _PrintWatcher

        monkeypatch.setattr(server, "_get_adapter", lambda *a, **k: door)
        waited = server.await_print_completion(timeout=30, poll_interval=1)
        watcher = _PrintWatcher("w", door, "bench", poll_interval=1)
        watcher._start_time = time.time()
        watcher._run()
        for said in (waited, watcher._result):
            assert "Close the front door" in said["message"] and not WRONG.search(said["message"])

    def test_the_announcement_is_a_pause(self, door):
        published: list[Any] = []
        with mock.patch("kiln.server._get_event_bus", return_value=SimpleNamespace(publish=published.append)):
            door._publish_fault_event(DOOR, format_error_code(DOOR), "", "bench")
        assert [e.type.value for e in published] == ["print.paused"]
        assert published[0].data["pause_kind"] == "door" and "Close the front door" in published[0].data["remedy"]

    def test_nothing_is_recorded_as_a_failure(self, monkeypatch):
        """The whole replay through the live connection: door opened, closed, and the print goes on."""
        monkeypatch.setattr(BambuAdapter, "_ensure_mqtt", lambda self: None)
        adapter = BambuAdapter(host="192.0.2.44", access_code="12345678", serial=SERIAL, printer_model="bambu_p3c")
        recorded: list[Any] = []
        monkeypatch.setattr("kiln.plugins.learning_tools.record_print_outcome", lambda **kw: recorded.append(kw))
        states = []
        for _, changed in REPORTS:
            body = {"print": {"command": "push_status", "subtask_name": "keychain", **changed}}
            adapter._on_message(None, None, SimpleNamespace(payload=json.dumps(body).encode()))
            word = adapter._build_state_from_cache(dict(adapter._last_status), age=1.0).state.value
            if not states or states[-1] != word:
                states.append(word)
        assert states == ["busy", "printing", "paused", "printing"]
        assert recorded == []

    def test_a_print_stopped_behind_an_open_door_did_not_fail_because_of_it(self):
        state = PrinterState(connected=True, state=PrinterStatus.IDLE, print_error=DOOR)
        assert ending_on_evidence(state, JobProgress(completion=12.0)) == "unknown"
        assert hook._infer_outcome("idle", DOOR, "bench") == ("unknown", None)

    def test_the_watchdog_never_stops_a_print_for_it(self):
        from kiln.print_watchdog import PRINT_ERROR_PERSIST_S, PrintWatchdog

        now = {"at": 0.0}
        for code, stops in ((DOOR, False), (0x0300_8044, True)):
            adapter = _adapter({**_paused_report(code), "gcode_state": "RUNNING"})
            adapter.emergency_stop = lambda: True  # type: ignore[method-assign]
            dog = PrintWatchdog(adapter=adapter, time_fn=lambda: now["at"])
            assert dog.step() is None
            now["at"] += PRINT_ERROR_PERSIST_S + 1
            assert (dog.step() is not None) is stops, hex(code)

    def test_a_health_check_does_not_call_it_critical(self, door, monkeypatch):
        from kiln import server
        from kiln.plugins.material_tools import plugin

        tools: dict[str, Any] = {}
        capture = SimpleNamespace(tool=lambda **_kw: lambda fn: tools.setdefault(fn.__name__, fn))
        plugin.register(capture)
        monkeypatch.setattr(server, "_get_adapter", lambda *a, **k: door)
        out = tools["check_print_health"]()
        assert out["checks"]["error_state"]["status"] == "warning"
        assert "door" in out["message"].lower() and not WRONG.search(out["message"])


class TestTheOtherPausesACodeNames:
    @pytest.mark.parametrize(("code", "kind"), [(0x0300_800F, "door"), (0x0300_8001, "person"), (0x0300_8013, "file")])
    def test_each_is_a_pause_with_its_own_next_step(self, code, kind):
        state = _adapter(_paused_report(code)).get_state()
        assert (state.state, state.pause_kind) == (PrinterStatus.PAUSED, kind)
        assert "resume_print" in state.fault_remedy and not WRONG.search(f"{state.fault_note} {state.fault_remedy}")

    def test_a_code_left_showing_on_an_idle_printer_is_still_said(self):
        """Nothing is printing, so there is nothing to resume: the printer holds a message to clear."""
        state = _adapter({**_paused_report(), "gcode_state": "IDLE"}).get_state()
        assert (state.state, state.pause_kind) == (PrinterStatus.ERROR, None)
        assert "resume" not in state.fault_remedy.lower()


class TestARealFaultIsStillAFault:
    def test_a_cover_that_fell_off_still_takes_the_headline(self, monkeypatch):
        state = _adapter(_paused_report(0x0300_8005)).get_state()
        assert (state.state, state.last_known_state) == (PrinterStatus.ERROR, PrinterStatus.PAUSED)
        assert "cover on the front of the toolhead" in state.fault_note
        assert fault_banner(state)["note"].startswith("PRINTER FAULT")

    def test_a_fault_beside_the_open_door_is_not_hidden(self):
        report = {**_paused_report(), "hms": [{"attr": 0x0300_9600, "code": 0x0001_0001}, {"attr": 0x0700_7000, "code": 0x0002_0007}]}
        said = "\n".join(describe_screen_faults(_adapter(report).get_state().faults))
        assert "0700-7000-0002-0007" in said


#: Codes that share their first digits and nothing else, each with a word its real meaning turns on.
_SAME_FIRST_DIGITS = [
    ("0300-8044", "fire"), ("0300-4005", "fan"), ("0300-8062", "chamber"), ("0300-8009", "bed"),
    ("0500-4001", "cloud"), ("0500-8061", "plate"), ("0700-8023", "cooling"), ("0700-8030", "hotend"),
    ("1200-801C", "communication"),
]


class TestAGroupIsNeverACause:
    @pytest.mark.parametrize(("code", "_word"), _SAME_FIRST_DIGITS)
    def test_an_unknown_code_is_said_as_unknown(self, code, _word):
        said, _ = describe_bambu_filament_fault_public(code, kind="print_error")
        assert said.startswith("Kiln has no reading for this code.") and "doesn't say what happened" in said
        assert not re.search(r"\bthis is an?\b", said, re.IGNORECASE)

    @pytest.mark.parametrize("code", ["0700_7000_0002_000A", "0300_0900_0001_0001", "0300_1A00_0001_0010", "1200_2000_0003_0001"])
    def test_an_unknown_health_code_is_too(self, code):
        said, url = describe_bambu_filament_fault_public(code)
        assert "no reading for this exact code" in said and url == "https://wiki.bambulab.com/en/hms/home"

    @pytest.mark.parametrize(("code", "word"), _SAME_FIRST_DIGITS)
    def test_the_makers_own_sentence_is_said_instead_when_it_is_known(self, code, word, screen_text):
        sentence = f"The {word} needs a look."
        screen_text(**{"_" + code.replace("-", ""): sentence})
        raw = int(code.replace("-", ""), 16)
        entry = compose_bambu_faults({"print_error": raw}, device_type=SERIAL[:3])[0]
        assert entry["reading"] == entry["screen_text"] == sentence

    def test_a_line_that_only_points_at_the_screen_gives_way_to_it(self, screen_text):
        screen_text(_12008010="AMS lite filament spool or filament may be stuck.")
        entry = compose_bambu_faults({"print_error": 0x1200_8010}, device_type=SERIAL[:3])[0]
        assert entry["reading"] == "AMS lite filament spool or filament may be stuck."

    def test_a_start_the_printer_turned_down_is_said_in_its_words(self, screen_text):
        screen_text(_03008009="Heatbed temperature malfunction")
        said = bambu_mod._start_failure_sentence(0x0300_8009, device_type=SERIAL[:3])
        assert "Heatbed temperature malfunction" in said and "toolhead" not in said


def test_a_pause_is_read_from_any_spelling_and_nothing_else():
    for spelling in (DOOR, "0300-8042", "0300_8042", "03008042", "0300-9600-0001-0001"):
        assert pause_named_by(spelling).kind == "door"
    for other in (None, 0, True, "", "0300-8005", 0x0300_8044, "0300-9600-0001-0002", 8042):
        assert pause_named_by(other) is None
