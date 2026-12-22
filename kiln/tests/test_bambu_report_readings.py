"""What a Bambu printer's report says, read where the report says it.

The report here is one idle status report of a printer with a tool rack and
its own AMS, trimmed, with made-up identifiers
(``tests/data/bambu_tool_rack_idle_report.json``).  Covered: the chamber
temperature, the temperature of the tool in use, an AMS unit's humidity and
temperature, the step the printer states it is on, and the note a file list
carries when it cannot show every file.
"""

from __future__ import annotations

import copy
import json
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from kiln.printers import bambu as bambu_mod
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import PrinterState, PrinterStatus

_REPORT = json.loads((Path(__file__).parent / "data" / "bambu_tool_rack_idle_report.json").read_text())
#: A made-up serial with the P3C's prefix.
_SERIAL = "33100A000000001"


def _report() -> dict[str, Any]:
    return copy.deepcopy(_REPORT)


def _adapter(report: dict[str, Any], *, model: str | None = "bambu_p3c", serial: str = _SERIAL) -> BambuAdapter:
    adapter = BambuAdapter(host="192.0.2.44", access_code="12345678", serial=serial, timeout=2, printer_model=model)
    adapter._mqtt_connected.set()
    adapter._connected = True
    adapter._mqtt_client = mock.MagicMock()
    adapter._fw_modules_requested = True
    adapter._last_status = report
    adapter._last_state_time = time.monotonic()
    return adapter


def _state(report: dict[str, Any], **kw: Any) -> PrinterState:
    return _adapter(report, **kw)._build_state_from_cache(report, age=1.0)


def _packed(reading: int, setting: int = 0) -> int:
    return (setting << 16) | reading


class TestChamberTemperature:
    @pytest.fixture
    def sensor(self, monkeypatch):
        """Set what the printer's record says about a chamber sensor: True, False or not known."""

        def say(answer):
            monkeypatch.setattr(bambu_mod, "chamber_sensor_for_model", lambda _model: answer)

        return say

    def test_a_report_without_the_older_field_is_read_from_its_chamber_record(self, sensor):
        sensor(True)
        report = _report()
        assert "chamber_temper" not in report
        state = _state(report)
        assert state.chamber_sensor is True and state.chamber_temp_actual == 29
        assert state.chamber_note is None

    def test_the_reading_shows_when_the_printers_record_is_not_at_hand(self, sensor):
        """A plain install with no record for the model still shows what the printer sends, and says the sensor was not looked up."""
        sensor(None)
        state = _state(_report())
        assert state.chamber_temp_actual == 29
        assert "could not look up" in state.chamber_note
        assert state.to_dict()["chamber_temp_actual"] == 29

    def test_a_model_known_to_have_no_sensor_shows_none(self, sensor):
        sensor(False)
        state = _state(_report())
        assert state.chamber_temp_actual is None and "chamber" in state.chamber_note.lower()

    def test_an_older_report_with_no_record_at_hand_shows_none_as_before(self, sensor):
        """The older field is sent by every model, sensor or not, so with no record it is not read; nor is the newer one beside it."""
        sensor(None)
        report = _report()
        report["chamber_temper"] = 5
        assert _state(report).chamber_temp_actual is None

    def test_a_setting_packed_beside_the_reading_is_not_read_as_the_temperature(self, sensor):
        sensor(True)
        report = _report()
        report["device"]["ctc"]["info"]["temp"] = _packed(31, 45)
        assert _state(report).chamber_temp_actual == 31

    def test_a_word_that_is_no_temperature_gives_no_reading(self, sensor):
        sensor(None)
        report = _report()
        report["device"]["ctc"]["info"]["temp"] = 0xFFFF
        assert _state(report).chamber_temp_actual is None

    def test_the_older_field_still_wins_where_a_report_carries_it(self, sensor):
        sensor(True)
        report = _report()
        report["chamber_temper"] = 36.5
        assert _state(report).chamber_temp_actual == 36.5

    def test_a_report_with_neither_gives_no_reading(self, sensor):
        sensor(True)
        report = _report()
        del report["device"]["ctc"]
        assert _state(report).chamber_temp_actual is None


def _two_extruders(report: dict[str, Any], words: list[Any], state: int | None) -> dict[str, Any]:
    extruder: dict[str, Any] = {"info": [{"id": i, "temp": w} for i, w in enumerate(words)]}
    if state is not None:
        extruder["state"] = state
    report["device"]["extruder"] = extruder
    return report


class TestToolInUse:
    def test_a_tool_rack_with_one_extruder_keeps_the_top_level_figure(self):
        """On a real rack printer the extruder's word and the top-level figure part for minutes at a time; the top-level one stands."""
        report = _report()
        report["device"]["extruder"]["info"][0]["temp"] = _packed(34, 140)
        report["nozzle_temper"], report["nozzle_target_temper"] = 31.0, 0.0
        state = _state(report)
        assert (state.tool_temp_actual, state.tool_temp_target) == (31.0, 0.0)
        assert state.tool_temp_note is None and state.reported_nozzle_temp_actual is None

    def test_a_printer_with_one_hotend_keeps_its_top_level_reading(self):
        report = _report()
        report["nozzle_temper"], report["nozzle_target_temper"] = 219.6, 220.0
        report["device"]["nozzle"]["info"] = report["device"]["nozzle"]["info"][:1]
        state = _state(report)
        assert (state.tool_temp_actual, state.tool_temp_target) == (219.6, 220.0)
        assert state.reported_nozzle_temp_actual is None and state.tool_temp_note is None

    def test_a_report_without_an_extruder_record_keeps_its_top_level_reading(self):
        report = _report()
        del report["device"]["extruder"]
        assert _state(report).tool_temp_actual == 33

    def test_the_second_of_two_extruders_is_read_when_it_is_the_one_in_use(self):
        report = _two_extruders(_report(), [40, _packed(248, 250)], 2 | (1 << 4))
        state = _state(report)
        assert (state.tool_temp_actual, state.tool_temp_target) == (248, 250)

    @pytest.mark.parametrize(
        "word",
        [0, 0xFFFF, _packed(0xFFFF, 0xFFFF), None, "250", 249.5, -1, True],
        ids=["zero", "65535", "all-ones", "absent", "text", "decimal", "negative", "yes"],
    )
    def test_a_word_that_is_no_temperature_falls_back_to_the_top_level_figure_and_says_so(self, word):
        report = _two_extruders(_report(), [40, word], 2 | (1 << 4))
        report["nozzle_temper"], report["nozzle_target_temper"] = 219.5, 220.0
        state = _state(report)
        assert (state.tool_temp_actual, state.tool_temp_target) == (219.5, 220.0)
        assert "no usable temperature for the nozzle in use" in state.tool_temp_note
        assert state.tool_temp_actual != 65535

    def test_an_extruder_the_report_does_not_name_is_said_as_not_known(self):
        report = _two_extruders(_report(), [_packed(31), _packed(250, 250)], None)
        report["nozzle_temper"], report["nozzle_target_temper"] = 219.5, 220.0
        state = _state(report)
        assert (state.tool_temp_actual, state.tool_temp_target) == (219.5, 220.0)
        assert "does not say which nozzle is in use" in state.tool_temp_note
        assert state.to_dict()["tool_temp_note"] == state.tool_temp_note

    def test_two_extruders_with_one_record_and_no_state_word_keep_the_top_level_figure(self):
        report = _report()
        del report["device"]["extruder"]["state"]
        state = _state(report)
        assert state.tool_temp_actual == 33 and state.tool_temp_note is None

    def test_a_stale_reading_blanks_the_note_and_the_overall_figure_with_the_temperatures(self):
        report = _two_extruders(_report(), [_packed(31), _packed(250, 250)], None)
        state = _adapter(report)._build_state_from_cache(report, age=10_000.0)
        assert state.tool_temp_actual is None and state.tool_temp_note is None
        assert state.reported_nozzle_temp_target is None

    def test_a_packed_word_on_two_extruders_is_unpacked_setting_high(self):
        """As a real report gives it: 14418062 is a setting of 220 above a reading of 142."""
        report = _two_extruders(_report(), [_packed(31), 14418062], 2 | (1 << 4))
        state = _state(report)
        assert (state.tool_temp_actual, state.tool_temp_target) == (142, 220)


class TestTheWatchesStillSeeTheOverallFigure:
    """Where the tool in use reads cold and the printer's overall figure shows a heater on, the idle-heat watch and the print watch still see it."""

    def _state(self) -> PrinterState:
        report = _two_extruders(_report(), [_packed(31, 0), _packed(32, 0)], 2)
        report["nozzle_temper"], report["nozzle_target_temper"] = 219.5, 220.0
        state = _state(report)
        assert state.tool_temp_target == 0 and state.reported_nozzle_temp_target == 220.0
        return state

    def test_the_idle_heat_watch_switches_it_off(self):
        from kiln.heater_watchdog import HeaterWatchdog

        state = self._state()
        adapter = mock.MagicMock()
        adapter.get_state.return_value = state
        watch = HeaterWatchdog(lambda: adapter, timeout_minutes=0.0001, poll_interval=0.01)
        watch.notify_heater_set()
        time.sleep(0.02)
        watch._tick()
        adapter.set_tool_temp.assert_called_once_with(0)

    def test_the_print_watch_judges_it(self):
        from kiln.print_watchdog import PrintWatchdog

        dog = PrintWatchdog(mock.MagicMock())
        state = self._state()
        state.state = PrinterStatus.PRINTING
        seen = []
        original = dog._reported_tool.evaluate
        dog._reported_tool.evaluate = lambda actual, target, now: seen.append((actual, target)) or original(actual, target, now)
        dog._evaluate_red_flags(state, None)
        assert seen == [(219.5, 220.0)]


class TestAmsClimate:
    def test_a_unit_that_states_it_by_zone_gives_its_humidity_and_temperature(self):
        unit = _adapter(_report()).get_ams_status()["units"][0]
        assert unit["humidity"] == 2
        assert unit["humidity_raw"] == 34
        assert unit["temp_c"] == pytest.approx(28.4)

    def test_a_unit_that_states_its_own_is_read_as_before(self):
        report = _report()
        report["ams"]["ams"][0].update({"humidity": "4", "humidity_raw": "51", "temp": "24.0"})
        unit = _adapter(report).get_ams_status()["units"][0]
        assert (unit["humidity"], unit["humidity_raw"], unit["temp_c"]) == (4, 51, 24.0)

    def test_a_unit_with_two_zones_is_not_given_one_zones_reading(self):
        report = _report()
        zones = report["ams"]["ams"][0]["zone_info"]
        zones.append(dict(zones[0], zone_id=1, humidity="5", humidity_raw="12"))
        unit = _adapter(report).get_ams_status()["units"][0]
        assert unit["humidity"] is None and "humidity_raw" not in unit and "temp_c" not in unit

    @pytest.mark.parametrize("zero", ["0.0", "0", 0])
    def test_a_unit_that_reports_zero_degrees_has_no_temperature_shown(self, zero):
        report = _report()
        report["ams"]["ams"][0].update({"humidity": "5", "temp": zero})
        unit = _adapter(report, model="bambu_a1", serial="03900A000000001").get_ams_status()["units"][0]
        assert "temp_c" not in unit


class TestReportedStage:
    #: A plan of steps and the step in hand, as a printer sends them at the start of a job.
    PLAN = [13, 29, 2, 74, 72, 4, 8, 14, 3, 82, 39, 1, 51]

    def test_the_step_and_the_plan_the_printer_sent_are_carried_as_numbers(self):
        report = _report()
        report.update(gcode_state="RUNNING", stg=self.PLAN, stg_cur=74)
        state = _state(report)
        assert state.reported_stage == {"number": 74, "plan": self.PLAN}
        assert state.to_dict()["reported_stage"] == {"number": 74, "plan": self.PLAN}

    def test_a_printer_that_states_no_step_gives_no_reading(self):
        report = _report()
        report.update(stg=[], stg_cur=-1)
        state = _state(report)
        assert state.reported_stage is None and "reported_stage" not in state.to_dict()
        assert _state(_report()).reported_stage is None

    def test_a_step_with_no_plan_is_carried_alone(self):
        report = _report()
        report.update(stg_cur=0)
        assert _state(report).reported_stage == {"number": 0}

    def test_the_short_status_read_keeps_it(self):
        from kiln import server

        assert "reported_stage" in server._LITE_PRINTER_KEYS
        assert "tool_temp_note" in server._LITE_PRINTER_KEYS


#: ``aux`` bits 12-13 say what storage stick is in: 0 none, 1 inserted.
_NO_STICK, _STICK_IN = "0", format(1 << 12, "X")


def _files_adapter(stick: str) -> BambuAdapter:
    report = _report()
    report["aux"] = stick
    adapter = _adapter(report)
    adapter._list_file_server = lambda: [
        bambu_mod.PrinterFile(name="on_the_stick.gcode.3mf", path="/on_the_stick.gcode.3mf", size_bytes=1, date=1)
    ]
    return adapter


class TestTheFileListSaysWhatItLeavesOut:
    def test_a_printer_with_no_stick_says_the_list_holds_only_kilns_jobs(self):
        from kiln.printers.base import file_list_note

        adapter = _files_adapter(_NO_STICK)
        assert adapter.list_files() == []
        assert "only the jobs Kiln sent there" in file_list_note(adapter)

    def test_a_printer_with_a_stick_in_gives_no_note(self):
        from kiln.printers.base import file_list_note

        adapter = _files_adapter(_STICK_IN)
        assert [f.name for f in adapter.list_files()] == ["on_the_stick.gcode.3mf"]
        assert file_list_note(adapter) is None

    def test_the_file_door_carries_the_note(self):
        from kiln import server

        with mock.patch("kiln.server._get_adapter", return_value=_files_adapter(_NO_STICK)):
            listed = server.printer_files()
        assert listed["count"] == 0 and "only the jobs Kiln sent there" in listed["not_listed"]

    def _preflight(self, stick: str, monkeypatch) -> dict[str, Any]:
        from kiln import server
        from kiln.registry import PrinterRegistry

        adapter = _files_adapter(stick)
        registry = PrinterRegistry()
        registry.register("rack", adapter)
        monkeypatch.setattr(server, "_registry", registry)
        found = server.preflight_check(remote_file="not_there.gcode.3mf", printer_name="rack")
        return next(c for c in found["checks"] if c["name"] == "file_on_printer")

    def test_with_no_stick_the_start_check_says_it_could_not_check(self, monkeypatch):
        check = self._preflight(_NO_STICK, monkeypatch)
        assert check["passed"] is True and check["checked"] is False
        assert "could not check" in check["message"]

    def test_with_a_stick_in_a_missing_file_is_still_an_error(self, monkeypatch):
        check = self._preflight(_STICK_IN, monkeypatch)
        assert check["passed"] is False and "not found on printer" in check["message"]


def test_a_chamber_word_of_zero_is_no_reading_whatever_the_record_says(monkeypatch):
    report = _report()
    report["device"]["ctc"]["info"]["temp"] = 0
    for said in (True, None):
        monkeypatch.setattr(bambu_mod, "chamber_sensor_for_model", lambda _model, said=said: said)
        assert _state(report).chamber_temp_actual is None
