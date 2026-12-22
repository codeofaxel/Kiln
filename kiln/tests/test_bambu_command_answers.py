"""A command the printer answered, whose effect shows in a later report, is not read as a mismatch.

A Bambu printer answers a command with its own result word, then shows the
change in a status report a moment later.  The stand-in printer here answers
and reports on a clock: the gaps between an answer and the report that shows
the change (1.53 s and 2.49 s) and between reports (1.41 s) are ones a real
printer gave, run at a tenth of their length.  Covered: a change that lands
past the usual wait, a change that passes through a half-way report, an
answer with no report behind it, a report since the command that shows
another value, no answer at all, an answer that says no, an answer to some
other command under the same number, a value the printer already holds, and
a heater switched off.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any
from unittest import mock

import paho.mqtt.client as mqtt
import pytest

from kiln.printers import bambu as bambu_mod
from kiln.printers.bambu import BambuAdapter

#: The clock runs at a tenth of the printer's.
SCALE = 0.1
REPORT_GAP = 1.41 * SCALE
USUAL_WAIT = 3.0 * SCALE


class _Printer:
    """Feeds the adapter the printer's messages, timed from the moment a command is published."""

    def __init__(self, adapter: BambuAdapter, script: list[tuple[float, dict[str, Any]]]) -> None:
        self._adapter = adapter
        self._script = script
        self._threads: list[threading.Thread] = []

    def published(self, _topic: str, body: str, **_kw: Any) -> Any:
        number = next(iter(json.loads(body).values()))["sequence_id"]
        for after, message in self._script:
            text = json.dumps(message).replace('"<number>"', json.dumps(str(number)))
            timer = threading.Timer(after * SCALE, self._deliver, args=(text,))
            timer.daemon = True
            timer.start()
            self._threads.append(timer)
        return mock.MagicMock(rc=mqtt.MQTT_ERR_SUCCESS)

    def _deliver(self, text: str) -> None:
        self._adapter._on_message(self._adapter._mqtt_client, None, mock.MagicMock(payload=text.encode()))

    def join(self) -> None:
        for thread in self._threads:
            thread.join(2)


def _report(level: int, percent: int) -> dict[str, Any]:
    return {"print": {"command": "push_status", "gcode_state": "RUNNING", "spd_lvl": level, "spd_mag": percent}}


def _answer(param: str, result: str = "SUCCESS", reason: str = "SUCCESS") -> dict[str, Any]:
    return {"print": {"command": "print_speed", "err_code": 0, "is_from_mqtt": True, "param": param,
                      "reason": reason, "result": result, "sequence_id": "<number>"}}


@pytest.fixture
def run(monkeypatch):
    """Send one speed change to a printer that follows *script*; returns the verdict as a tool carries it."""
    monkeypatch.setattr(bambu_mod, "_COMMAND_CONFIRM_WINDOW_S", USUAL_WAIT)
    printers: list[_Printer] = []

    def _run(profile: str, start: tuple[int, int], script: list[tuple[float, dict[str, Any]]]) -> dict[str, Any]:
        adapter = BambuAdapter(host="192.0.2.44", access_code="12345678", serial="33100A000000001", timeout=10)
        adapter._mqtt_connected.set()
        adapter._connected = True
        adapter._mqtt_client = mock.MagicMock()
        adapter._last_status = _report(*start)["print"]
        adapter._last_state_time = time.monotonic()
        adapter._field_seen_at["spd_lvl"] = adapter._last_state_time
        printer = _Printer(adapter, script)
        printers.append(printer)
        adapter._mqtt_client.publish.side_effect = printer.published
        return adapter.set_speed_profile(profile).to_dict()

    yield _run
    for printer in printers:
        printer.join()


def test_a_change_that_lands_past_the_usual_wait_is_confirmed(run) -> None:
    answered = 2.5
    verdict = run("sport", (2, 100), [
        (REPORT_GAP / SCALE, _report(2, 100)),
        (answered, _answer("3")),
        (2 * REPORT_GAP / SCALE, _report(2, 100)),
        (answered + 1.53, _report(3, 124)),
    ])
    assert verdict["outcome"] == "confirmed", verdict
    assert verdict["evidence"]["observed"] == 3
    assert verdict["evidence"]["confirm_latency_seconds"] > USUAL_WAIT


def test_a_change_that_passes_through_a_half_way_report_is_confirmed(run) -> None:
    verdict = run("standard", (3, 124), [
        (0.06, _answer("2")),
        (1.07, _report(3, 100)),
        (2.49, _report(2, 100)),
    ])
    assert verdict["outcome"] == "confirmed", verdict


def test_an_answer_with_no_report_behind_it_says_the_reading_has_not_caught_up(run, monkeypatch) -> None:
    monkeypatch.setattr(bambu_mod, "_ANSWER_SETTLE_S", 4.0 * SCALE)
    verdict = run("sport", (2, 100), [(0.06, _answer("3"))])
    assert verdict["outcome"] == "accepted" and verdict["confirmed"] is False
    said = verdict["message"]
    assert "the printer answered that it took the command" in said
    assert "has not shown the change yet" in said and "NOT confirmed" not in said
    assert verdict["evidence"]["corroboration"] == "printer_answered"
    assert verdict["evidence"]["printer_answer"] == "SUCCESS"


def test_a_report_since_the_command_that_shows_another_value_stays_a_mismatch(run, monkeypatch) -> None:
    """The printer said it took the command, then reported a different value: that is not "not shown yet"."""
    monkeypatch.setattr(bambu_mod, "_ANSWER_SETTLE_S", 4.0 * SCALE)
    verdict = run("sport", (2, 100), [
        (0.06, _answer("3")),
        (REPORT_GAP / SCALE, _report(4, 166)),
    ])
    assert verdict["confirmed"] is False
    assert "NOT confirmed" in verdict["message"] and "spd_lvl=4" in verdict["message"]
    assert "has not shown the change yet" not in verdict["message"]
    assert verdict["evidence"]["corroboration"] == "read_back_mismatch"
    assert verdict["evidence"]["printer_answer"] == "SUCCESS"


def test_an_answer_to_another_command_under_the_same_number_earns_no_longer_wait(run) -> None:
    other = _answer("1")
    other["print"]["command"] = "gcode_line"
    verdict = run("sport", (2, 100), [(0.06, other)])
    assert "printer_answer" not in verdict["evidence"]
    assert verdict["evidence"]["window_seconds"] == pytest.approx(USUAL_WAIT)
    assert "NOT confirmed" in verdict["message"]


def test_a_value_the_printer_already_holds_returns_at_once(run) -> None:
    began = time.monotonic()
    verdict = run("sport", (3, 124), [(0.06, _answer("3"))])
    assert time.monotonic() - began < USUAL_WAIT
    assert verdict["evidence"]["already_at_requested_value"] is True
    assert verdict["evidence"]["window_seconds"] == 0.0
    assert "already reported" in verdict["message"]


def _heater_adapter(target: float) -> BambuAdapter:
    adapter = BambuAdapter(host="192.0.2.44", access_code="12345678", serial="33100A000000001", timeout=10)
    adapter._mqtt_connected.set()
    adapter._connected = True
    adapter._mqtt_client = mock.MagicMock()
    adapter._last_status = {"gcode_state": "IDLE", "bed_target_temper": target, "nozzle_target_temper": target}
    adapter._last_state_time = time.monotonic()
    adapter._field_seen_at["bed_target_temper"] = adapter._field_seen_at["nozzle_target_temper"] = adapter._last_state_time
    return adapter


def test_a_heater_switched_off_waits_no_longer_than_the_usual_window(monkeypatch) -> None:
    """The idle-heat watch switches the hotend off, then the bed: an answered hotend-off must not hold the bed-off back."""
    monkeypatch.setattr(bambu_mod, "_COMMAND_CONFIRM_WINDOW_S", USUAL_WAIT)
    adapter = _heater_adapter(60.0)
    printer = _Printer(adapter, [(0.06, {"print": {"command": "gcode_line", "result": "SUCCESS", "sequence_id": "<number>"}})])
    adapter._mqtt_client.publish.side_effect = printer.published
    began = time.monotonic()
    verdict = adapter.set_bed_temp(0).to_dict()
    printer.join()
    assert time.monotonic() - began < USUAL_WAIT + 0.25
    assert verdict["evidence"]["window_seconds"] == pytest.approx(USUAL_WAIT, abs=0.11)


def test_no_answer_and_an_unchanged_report_is_still_a_mismatch(run) -> None:
    verdict = run("sport", (2, 100), [(REPORT_GAP / SCALE, _report(2, 100))])
    assert verdict["outcome"] == "accepted"
    assert verdict["evidence"]["corroboration"] == "read_back_mismatch"
    assert "NOT confirmed" in verdict["message"]
    assert verdict["evidence"]["window_seconds"] == pytest.approx(USUAL_WAIT)


def test_an_answer_that_says_no_earns_no_longer_wait_and_no_kinder_words(run) -> None:
    verdict = run("sport", (2, 100), [
        (0.06, _answer("3", result="fail", reason="not allowed now")),
        (REPORT_GAP / SCALE, _report(2, 100)),
    ])
    assert verdict["evidence"]["window_seconds"] == pytest.approx(USUAL_WAIT, abs=0.11)
    assert verdict["outcome"] == "accepted" and "NOT confirmed" in verdict["message"]
    assert verdict["evidence"]["printer_answer"] == "fail"
    assert verdict["evidence"]["printer_answer_reason"] == "not allowed now"


def test_a_change_is_never_confirmed_on_the_answer_alone(run, monkeypatch) -> None:
    monkeypatch.setattr(bambu_mod, "_ANSWER_SETTLE_S", 1.0 * SCALE)
    verdict = run("sport", (2, 100), [(0.06, _answer("3"))])
    assert verdict["confirmed"] is False


def test_an_answer_in_the_system_section_is_kept_too() -> None:
    adapter = BambuAdapter(host="192.0.2.44", access_code="12345678", serial="33100A000000001", timeout=10)
    before = time.monotonic()
    message = {"system": {"command": "ledctrl", "led_node": "chamber_light", "reason": "", "result": "success",
                          "sequence_id": "2301"}}
    adapter._on_message(None, None, mock.MagicMock(payload=json.dumps(message).encode()))
    assert adapter._answer_since("2301", before)[1] == "success"
    assert adapter._answer_since("2301", time.monotonic() + 1) is None
    assert adapter._answer_since("9", before) is None
