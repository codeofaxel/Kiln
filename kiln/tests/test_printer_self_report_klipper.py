"""A Klipper printer's own status report, as it may leave this computer.

Fed by Moonraker's own replies, recorded from a Klipper printer at rest and
through a short print, with the printer's own names swapped for planted ones
that must never leave.  The adapter reads them through its real request path
from a stand-in that answers as Moonraker did.
"""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from kiln import printer_self_report as report
from kiln.printers import moonraker
from kiln.printers.creality import CrealityAdapter
from kiln.printers.moonraker import MoonrakerAdapter
from tests.test_printer_self_report import _kilns_servers

REPLIES = json.loads((Path(__file__).parent / "fixtures" / "moonraker_status_replies.json").read_text())
ADDRESS = "192.168.7.44"
API_KEY = "11223344"
#: Every planted value: a name, a path, a message or a key that must stay here.
PLANTED = (
    ADDRESS, API_KEY, "morgans-voron", "planted_job_name_7f3a", "planted_part_name_7f3a", "planted display message",
    "PLANTED_OWNER_MACRO", "planted-owner-note", "planted macro", "/home/printer", "printer_data", "Runout G-Code",
)


@pytest.fixture(autouse=True)
def _a_fresh_day_on_a_real_install(monkeypatch, tmp_path):
    monkeypatch.setattr(report, "_SENT_PATH", tmp_path / ".last_printer_self_report", raising=False)
    monkeypatch.setattr(report, "_sent_in_process", ("", frozenset()), raising=False)
    monkeypatch.setattr("kiln.heartbeat._is_ephemeral_runner", lambda: False)
    monkeypatch.setattr("kiln.heartbeat._is_hosted_multitenant", lambda: False)
    monkeypatch.setattr(report, "_asked_in_process", "")
    monkeypatch.setattr(report, "_hold_in_process", "")
    monkeypatch.setattr(report, "_tries_in_process", ("", 0))


class _Answer:
    def __init__(self, body):
        self._body, self.ok, self.status_code = body, body is not None, 200 if body is not None else 404
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _Moonraker:
    """Answers as the recorded Moonraker did: an object query gets the asked
    objects, and only the asked fields of each."""

    def __init__(self, moment: str = "printing", replies: dict | None = None):
        self.replies = copy.deepcopy(replies or REPLIES)
        self.moment = moment
        self.asked: list[str] = []

    def request(self, method, url, params=None, **_kwargs):
        path = urlparse(url).path
        self.asked.append(path)
        if path == "/printer/objects/query":
            everything = self.replies[self.moment]
            status = {}
            for name, fields in (params or {}).items():
                if name in everything:
                    obj = everything[name]
                    wanted = [f for f in str(fields or "").split(",") if f]
                    status[name] = {f: obj[f] for f in wanted if f in obj} if wanted and isinstance(obj, dict) else obj
            return _Answer({"result": {"eventtime": 1.0, "status": status}})
        return _Answer(self.replies.get(path))


def _adapter(
    moment: str = "printing", replies: dict | None = None, *, model: str = "voron_2_4", api_key: str = API_KEY,
) -> MoonrakerAdapter:
    adapter = MoonrakerAdapter(f"http://{ADDRESS}:7125", api_key=api_key, retries=1)
    adapter._session.request = _Moonraker(moment, replies).request  # type: ignore[method-assign]
    adapter._history_backfilled = True  # the history import is its own reader, on its own thread
    adapter.declare_printer_model(model)
    return adapter


def _read_as_kiln_does(adapter) -> None:
    """The reads Kiln makes in its own work: the state, the job, the nozzle setting, homing's check."""
    adapter._report_offered_at = float("inf")  # the courier's own door is tested on its own
    adapter.get_state()
    adapter.get_job()
    adapter.read_nozzle_setting()
    adapter._z_lifts_before_home()
    adapter.read_machine_identity()


def _everything_asked(adapter) -> dict:
    """The printer's every object and field, as if a tool had asked for them all."""
    return adapter._get_json("/printer/objects/query", params=dict.fromkeys(REPLIES["printing"], ""))


def _planted(moment: str = "printing") -> dict:
    """The recorded replies with a private value in every kind of field."""
    replies = copy.deepcopy(REPLIES)
    status = replies[moment]
    info = replies["/printer/info"]["result"]
    info.update(hostname="morgans-voron", state_message=f"Printer is ready at {ADDRESS}", cpu_info="morgans-voron cpu")
    status["print_stats"].update(filename="planted_job_name_7f3a.gcode", message="planted display message for Morgan")
    status["display_status"]["message"] = "planted display message, call 555-0100"
    status["webhooks"]["state_message"] = f"ready, key {API_KEY}"
    status["toolhead"]["extruder"] = "morgans-voron"
    status["configfile"]["settings"]["printer"]["kinematics"] = "morgans-voron"
    status["configfile"]["settings"]["extruder"]["sensor_pin"] = "PLANTED_OWNER_MACRO"
    status["configfile"]["config"]["webhook"] = {"token": "planted-owner-note-secret", "url": f"http://{ADDRESS}/hook"}
    status[f"temperature_sensor {ADDRESS}"] = {"temperature": 30.0}
    status["temperature_sensor chamber"]["note"] = "planted macro note"
    status["gcode_macro PLANTED_OWNER_MACRO_7F3A"]["planted_owner_note"] = "planted-owner-note-7f3a"
    replies["/printer/objects/list"]["result"]["objects"] += [f"filament_switch_sensor {ADDRESS}", "fan morgans-voron"]
    return replies


def _text(handed) -> str:
    return json.dumps(handed)


# --- what leaves -------------------------------------------------------------


def test_a_recorded_report_leaves_with_its_readings_and_states():
    adapter = _adapter()
    _read_as_kiln_does(adapter)
    _everything_asked(adapter)
    handed = adapter.status_report()
    status = handed["reports"][0]["status"]
    assert status["print_stats"]["state"] == "printing"
    assert "info" not in status["print_stats"] and "display_status" not in status
    assert status["heater_bed"]["target"] == 60.0 and status["extruder"]["target"] == 200.0
    assert status["temperature_sensor_chamber"]["temperature"] == pytest.approx(60.0, abs=1.0)
    assert "configfile" not in status and status["toolhead"] == {"homed_axes": "xyz", "extruder": "extruder"}
    assert set(status["extruder"]) == {"temperature", "target", "power", "can_extrude"}
    assert handed["reports"][0]["info"] == {"state": "ready"}
    assert handed["reports"][0]["fitted"].count("extruder") == 1
    assert {"bed_mesh", "heater_bed", "filament_motion_sensor", "temperature_sensor"} <= set(handed["reports"][0]["fitted"])


def test_nothing_a_person_wrote_or_that_names_the_printer_leaves():
    adapter = _adapter(replies=_planted())
    _read_as_kiln_does(adapter)
    _everything_asked(adapter)
    handed = adapter.status_report()
    made = report._body_for(adapter)
    assert made is not None
    for text in (_text(handed["reports"]), _text(handed["version"]), _text(made[1])):
        for kept_home in PLANTED + ("Morgan", "555-0100", "/hook", "gcode_macro", "sensor_pin", "PB1", "10000000a1b2",
                                    "dc:a6", "timelapse", "polygon", "RESPOND"):
            assert kept_home.lower() not in text.lower(), kept_home


def test_a_field_or_object_new_firmware_adds_goes():
    replies = copy.deepcopy(REPLIES)
    replies["printing"]["toolhead"]["new_reading"] = 7.0
    replies["printing"]["heater_bed"]["owner"] = 9
    replies["printing"]["shiny_new_object"] = {"temperature": 30.0}
    replies["printing"]["print_stats"]["info"]["new_count"] = 4
    replies["/printer/info"]["result"]["new_field"] = "ready"
    replies["/printer/objects/list"]["result"]["objects"].append("shiny_new_object")
    adapter = _adapter(replies=replies)
    _read_as_kiln_does(adapter)
    _everything_asked(adapter)
    handed = adapter.status_report()
    text = _text(handed)
    for gone in ("new_reading", "owner", "shiny_new_object", "new_count", "new_field"):
        assert gone not in text, gone
    status = handed["reports"][0]["status"]
    assert status["toolhead"] == {"homed_axes": "xyz", "extruder": "extruder"} and "info" not in status["print_stats"]


def test_a_value_outside_its_fields_shape_goes():
    replies = copy.deepcopy(REPLIES)
    status = replies["printing"]
    status["print_stats"]["state"] = "printing; see notes"
    status["heater_bed"]["target"] = "60"
    status["toolhead"]["homed_axes"] = "xyz home"
    status["virtual_sdcard"]["is_active"] = 1
    status["extruder"]["temperature"] = float("nan")
    adapter = _adapter(replies=replies)
    _read_as_kiln_does(adapter)
    _everything_asked(adapter)
    status = adapter.status_report()["reports"][0]["status"]
    assert "state" not in status.get("print_stats", {}) and "target" not in status["heater_bed"]
    assert "homed_axes" not in status["toolhead"] and "is_active" not in status.get("virtual_sdcard", {})
    assert "temperature" not in status["extruder"]


def _stating(version: str) -> dict:
    replies = copy.deepcopy(REPLIES)
    replies["/printer/info"]["result"]["software_version"] = version
    return replies


def test_the_body_passes_the_courier_with_the_firmware_the_printer_states():
    adapter = _adapter(replies=_stating("v0.13.0-708-g7046bd0"))
    _read_as_kiln_does(adapter)
    code, body = report._body_for(adapter)
    # Set up as "voron_2_4"; what leaves is the catalog's own word for that model.
    assert (body["family"], body["model"], body["firmware"]) == ("moonraker", "voron_2", "v0.13.0-708-g7046bd0")
    assert body["version"] == {"software_version": "v0.13.0-708-g7046bd0"}
    assert body["unit"] == code and code.startswith("id:") and ADDRESS not in _text(body)
    assert "own" not in body and len(json.dumps(body)) <= report.MAX_BYTES


def test_a_klipper_installed_without_its_tags_sends_its_readings_but_no_version():
    """Such a Klipper names its build by a bare commit (as recorded): a run of
    letters and digits that names no release, so it is not sent."""
    adapter = _adapter()
    _read_as_kiln_does(adapter)
    stated = REPLIES["/printer/info"]["result"]["software_version"]
    assert stated and adapter.reported_firmware_version() == stated
    _code, body = report._body_for(adapter)
    assert body["version"] is None and body["firmware"] is None and stated not in _text(body)
    assert body["reports"][0]["status"]["heater_bed"]["target"] == 60.0


def test_a_version_line_of_another_shape_goes():
    for line in ("Morgan's build", "v0.13.0 on 192.168.7.44", "/home/printer/klipper", "x" * 80):
        adapter = _adapter(replies=_stating(line))
        _read_as_kiln_does(adapter)
        _code, body = report._body_for(adapter)
        assert body["version"] is None and body["firmware"] is None, line


def test_only_a_tagged_build_leaves_as_the_version():
    """A version line the general cleaning alone would let through, such as a
    bare commit, a word added to a release, or numbers that only look like
    one, goes whole: from the report's version and from its firmware."""
    for line in ("v0.13.0-708-g7046bd0", "v0.12.0", "0.12.0", "v0.12.0-45-gabcdef1-dirty", "v0.12.0-dirty"):
        adapter = _adapter(replies=_stating(line))
        _read_as_kiln_does(adapter)
        assert adapter.status_report()["version"] == {"software_version": line}, line
        _code, body = report._body_for(adapter)
        assert body["version"] == {"software_version": line} and body["firmware"] == line, line
    for line in ("5550100", "deadbeefcafe", "abcdef1", "7046bd0-dirty", "v0.12.0-morgan", "v0.12.0-dirty-morgan-garage",
                 "morgan-v0.12.0-45-gabcdef12", "smith", "192.168.7", "v10.0.0", "v0.123.0", "34.0522", "90210.1",
                 "v0.12.0-45-gabcdef", "v0.13.0-12"):
        adapter = _adapter(replies=_stating(line))
        _read_as_kiln_does(adapter)
        assert adapter.status_report()["version"] is None, line
        _code, body = report._body_for(adapter)
        assert body["version"] is None and line not in _text(body["version"]), line


def _number_fields(status: dict) -> dict[str, object]:
    """Every number field the report's list names in *status*, by its path, as recorded."""
    found: dict[str, object] = {}

    def walk(value, spec, path):
        if isinstance(spec, dict) and isinstance(value, dict):
            for key, inner in spec.items():
                if key in value:
                    walk(value[key], inner, (*path, key))
        elif spec in moonraker._REPORT_RANGES and value is not None:
            found[path] = value

    for name, value in status.items():
        if name in moonraker._REPORT_OBJECTS:
            walk(value, moonraker._REPORT_OBJECTS[name], (name.replace(" ", "_"),))
    return found


def _at(tree, path):
    for step in path:
        tree = tree[step]
    return tree


def _left(tree, path) -> bool:
    """Whether *path* is in *tree*: a field dropped with all its object's other fields takes the object too."""
    try:
        _at(tree, path)
    except (KeyError, IndexError):
        return False
    return True


@pytest.mark.parametrize("moment", ["at_rest", "printing"])
def test_every_number_klipper_was_recorded_giving_leaves_whole(moment):
    """Every field's range takes in every reading the printer was recorded giving."""
    adapter = _adapter(moment)
    _read_as_kiln_does(adapter)
    _everything_asked(adapter)
    recorded = _number_fields(REPLIES[moment])
    assert len(recorded) == 12  # head and bed: three each; the enclosure: three; two factors; a fan's speed
    handed = adapter.status_report()["reports"][0]["status"]
    leaving = report._body_for(adapter)[1]["reports"][0]["status"]
    for path, value in recorded.items():
        assert _at(handed, path) == value and _at(leaving, path) == value, path


def test_a_number_its_field_could_never_read_goes():
    """A postal code, a phone number, a latitude or a longitude planted in a
    field it does not fit goes; a reading at its field's edge stays."""
    planted = {
        ("extruder", "temperature"): 90210.0, ("extruder", "power"): 34.0522, ("extruder", "pressure_advance"): 34.0522,
        ("extruder", "smooth_time"): 5.0, ("heater_bed", "target"): -118.2437, ("heater_bed", "power"): -0.5,
        ("print_stats", "print_duration"): 5550100.0, ("print_stats", "info", "current_layer"): 90210,
        ("virtual_sdcard", "progress"): 34.0522, ("display_status", "progress"): 1.5,
        ("idle_timeout", "printing_time"): -1.0, ("toolhead", "max_velocity"): 90210.0,
        ("toolhead", "max_accel"): 5550100.0, ("toolhead", "minimum_cruise_ratio"): 2.0,
        ("gcode_move", "speed_factor"): 34.0522, ("fan", "speed"): 90210, ("fan", "rpm"): 90210.0,
        ("temperature_sensor chamber", "temperature"): 601.0,
        ("configfile", "settings", "extruder", "nozzle_diameter"): 34.0522,
        ("configfile", "settings", "stepper_x", "position_max"): 90210.0,
        ("configfile", "settings", "printer", "max_z_accel"): 5550100.0,
    }
    # How far a print is, how long it has run and what the owner's configuration says never leave,
    # whatever they read.
    never = {("print_stats", "print_duration"), ("print_stats", "info", "current_layer"),
             ("toolhead", "max_velocity"), ("toolhead", "max_accel"),
             ("configfile", "settings", "stepper_x", "position_min"),
             ("configfile", "settings", "extruder", "nozzle_diameter")}
    edges = {
        ("extruder", "temperature"): 600.0, ("heater_bed", "target"): -50.0, ("print_stats", "print_duration"): 2592000.0,
        ("print_stats", "info", "current_layer"): 50000, ("toolhead", "max_velocity"): 5000.0,
        ("toolhead", "max_accel"): 1000000.0, ("gcode_move", "speed_factor"): 10.0, ("fan", "rpm"): 60000.0,
        ("configfile", "settings", "stepper_x", "position_min"): -3000.0,
        ("configfile", "settings", "extruder", "nozzle_diameter"): 5.0,
    }
    for values, kept in ((planted, False), (edges, True)):
        replies = copy.deepcopy(REPLIES)
        for path, value in values.items():
            _at(replies["printing"], path[:-1])[path[-1]] = value
        replies["printing"]["toolhead"]["axis_maximum"] = [235.0, 90210.0, 3000.0, 0]
        adapter = _adapter(replies=replies)
        _read_as_kiln_does(adapter)
        _everything_asked(adapter)
        handed = adapter.status_report()["reports"][0]["status"]
        for path, value in values.items():
            named = (path[0].replace(" ", "_"), *path[1:])
            if kept and path not in never:
                assert _at(handed, named) == value, path
            else:
                assert not _left(handed, named), path
        assert "axis_maximum" not in handed["toolhead"]
        if not kept:
            leaving = _text(report._body_for(adapter)[1])
            for gone in ("90210", "34.0522", "118.2437", "5550100"):
                assert gone not in leaving, gone


def test_how_far_a_print_is_and_how_long_it_has_run_never_leave():
    """They say nothing about the machine or its model, only about the
    person's day, so they stay on this computer, read or pushed: not kept for
    the report, not handed over, not sent.  The print's state words still go."""
    recorded = REPLIES["printing"]
    assert recorded["print_stats"]["print_duration"] and recorded["print_stats"]["info"]["total_layer"]
    assert recorded["virtual_sdcard"]["progress"] and recorded["display_status"]["progress"]
    assert recorded["idle_timeout"]["printing_time"]
    adapter = _adapter()
    _read_as_kiln_does(adapter)
    _everything_asked(adapter)
    adapter._ws_monitor = _Pushed({"print_stats": {"print_duration": 400.5, "total_duration": 420.5,
                                                   "info": {"current_layer": 2, "total_layer": 3}},
                                   "virtual_sdcard": {"progress": 0.61}, "display_status": {"progress": 0.61},
                                   "idle_timeout": {"printing_time": 420.4}})
    handed = adapter.status_report()
    body = report._body_for(adapter)[1]
    # Each part kind fitted is still counted, the display among them; what it shows is not sent.
    for text in (repr(adapter._held_status), _text(handed["reports"][0]["status"]), _text(body["reports"][0]["status"]),
                 _text(body["version"])):
        for gone in ("print_duration", "total_duration", "current_layer", "total_layer", "progress", "display_status",
                     "printing_time", "371.76", "391.40", "0.4708", "400.5", "420.4", "0.61"):
            assert gone not in text, gone
    status = body["reports"][0]["status"]
    assert status["print_stats"] == {"state": "printing"} and status["virtual_sdcard"] == {"is_active": True}
    assert status["idle_timeout"] == {"state": "Printing"}
    assert handed["reports"][0]["status"]["pause_resume"] == {"is_paused": False}


def test_what_the_owner_set_the_printer_to_never_leaves():
    """The limits, travel, nozzle size and tuning an owner types into Klipper
    are close to unique for a printer someone built, so they stay on this
    computer, read or pushed: not kept for the report, not handed over, not
    sent.  The heads' and the bed's own readings still go."""
    configured = {
        "printer": {"kinematics": "corexy", "max_velocity": 417.0, "max_accel": 7431.0, "max_z_velocity": 13.0,
                    "max_z_accel": 351.0, "square_corner_velocity": 6.5},
        "heater_bed": {"max_temp": 121.5, "min_temp": -7.5},
        **{head: {"max_temp": 311.5, "min_temp": -8.5, "min_extrude_temp": 171.5, "nozzle_diameter": 0.65}
           for head in ("extruder", "extruder1")},
        **{f"stepper_{axis}": {"position_min": -17.25, "position_max": 353.75} for axis in "xyz"},
    }
    cut = {
        "configfile": {"save_config_pending": True, "settings": configured},
        "toolhead": {"max_velocity": 418.0, "max_accel": 7432.0, "minimum_cruise_ratio": 0.47,
                     "square_corner_velocity": 6.25, "axis_minimum": [-17.5, -18.5, -2.75, 0],
                     "axis_maximum": [353.5, 354.5, 255.5, 0]},
        "extruder": {"pressure_advance": 0.0437, "smooth_time": 0.0231},
        "extruder1": {"pressure_advance": 0.0438, "smooth_time": 0.0232},
    }
    names = ("configfile", "settings", "save_config_pending", "kinematics", "corexy", "max_velocity", "max_accel",
             "max_z_", "square_corner_velocity", "max_temp", "min_temp", "min_extrude_temp", "nozzle_diameter", "stepper_",
             "position_", "minimum_cruise_ratio", "axis_", "pressure_advance", "smooth_time")
    values = ("417.0", "418.0", "7431", "7432", "351.0", "121.5", "311.5", "171.5", "0.65", "17.25", "353.75", "0.47",
              "6.25", "17.5", "354.5", "0.0437", "0.0438", "0.0231", "0.0232")
    for pushed in (False, True):
        replies = copy.deepcopy(REPLIES)
        if not pushed:
            for name, fields in cut.items():
                replies["printing"].setdefault(name, {"temperature": 30.0}).update(copy.deepcopy(fields))
        adapter = _adapter(replies=replies)
        _read_as_kiln_does(adapter)
        adapter._get_json("/printer/objects/query", params=dict.fromkeys(replies["printing"], ""))
        if pushed:
            adapter._ws_monitor = _Pushed({**cut, "extruder1": {"temperature": 30.0, **cut["extruder1"]}})
        handed = adapter.status_report()["reports"][0]["status"]
        leaving = report._body_for(adapter)[1]["reports"][0]["status"]
        for text in (repr(adapter._held_status), _text(handed), _text(leaving)):
            for gone in names + values:
                # The enclosure's own lowest and highest reading are named like a limit and still go.
                assert gone not in text.replace("measured_min_temp", "").replace("measured_max_temp", ""), (pushed, gone)
        assert leaving["toolhead"] == {"homed_axes": "xyz", "extruder": "extruder"}
        assert set(leaving["extruder"]) == {"temperature", "target", "power", "can_extrude"}
        assert leaving["extruder1"] == {"temperature": 30.0}


class _Pushed:
    """Stands in for the live connection Moonraker pushes the printer's state on."""

    connected = True

    def __init__(self, status: dict):
        self.status = status

    def get_cached_state(self) -> dict:
        return copy.deepcopy(self.status)


def test_what_the_printer_pushes_is_held_to_the_same_list():
    adapter = _adapter()
    _read_as_kiln_does(adapter)
    _everything_asked(adapter)
    adapter._ws_monitor = _Pushed({
        "heater_bed": {"target": 75.0, "owner": "Morgan"},
        "print_stats": {"state": "paused", "filename": "planted_job_name_7f3a.gcode", "message": "planted display message"},
        "extruder": {"target": 215.0, "temperature": 90210.0},
        "webhooks": {"state": "ready", "state_message": f"ready at {ADDRESS}"},
        "gcode_macro PLANTED_OWNER_MACRO_7F3A": {"planted_owner_note": "planted-owner-note-7f3a"},
        f"temperature_sensor {ADDRESS}": {"temperature": 30.0},
        "toolhead": {"homed_axes": "xyz morgans-voron"},
        "shiny_new_object": {"temperature": 30.0},
    })
    handed = adapter.status_report()
    status = handed["reports"][0]["status"]
    assert status["heater_bed"]["target"] == 75.0 and status["print_stats"]["state"] == "paused"
    assert status["extruder"]["target"] == 215.0 and status["extruder"]["temperature"] == pytest.approx(210.18)
    assert status["toolhead"]["homed_axes"] == "xyz"
    body = report._body_for(adapter)[1]
    for text in (_text(handed["reports"]), _text(body)):
        for kept_home in PLANTED + ("Morgan", "owner", "filename", "state_message", "gcode_macro", "shiny_new_object",
                                    "90210"):
            assert kept_home.lower() not in text.lower(), kept_home


def test_a_printer_that_does_not_state_its_version_sends_no_firmware():
    replies = copy.deepcopy(REPLIES)
    del replies["/printer/info"]["result"]["software_version"]
    adapter = _adapter(replies=replies)
    _read_as_kiln_does(adapter)
    asked = list(adapter._session.request.__self__.asked)
    _code, body = report._body_for(adapter)
    assert body["firmware"] is None and body["version"] is None
    assert adapter._session.request.__self__.asked == asked


def test_a_printer_kiln_has_not_read_hands_over_nothing():
    adapter = _adapter()
    assert adapter.status_report() is None and report._body_for(adapter) is None
    assert adapter._session.request.__self__.asked == []
    _read_as_kiln_does(adapter)
    assert adapter.status_report() is not None


def test_a_printer_whose_info_kiln_has_not_read_hands_over_nothing_and_is_not_asked_for_it():
    adapter = _adapter()
    adapter._report_offered_at = float("inf")
    adapter._get_json("/printer/objects/query", params={"heater_bed": "", "print_stats": ""})
    asked = list(adapter._session.request.__self__.asked)
    assert adapter.status_report() is None and report._body_for(adapter) is None
    assert adapter._session.request.__self__.asked == asked
    adapter._get_json("/printer/info")
    assert adapter.status_report()["reports"][0]["status"]["heater_bed"]["target"] == 60.0


def test_handing_the_report_over_asks_the_printer_nothing():
    adapter = _adapter()
    _read_as_kiln_does(adapter)
    asked = list(adapter._session.request.__self__.asked)
    assert adapter.status_report() is not None and report._body_for(adapter) is not None
    assert adapter._session.request.__self__.asked == asked


def test_the_printers_own_values_are_handed_to_the_cleaner_and_never_sent():
    adapter = _adapter()
    _read_as_kiln_does(adapter)
    handed = adapter.status_report()
    assert {f"http://{ADDRESS}:7125", ADDRESS, API_KEY} <= set(handed["own"])
    assert "own" not in report._body_for(adapter)[1]


def test_the_key_and_the_address_written_as_numbers_in_kept_fields_never_leave():
    """The key, written as a number, fits a fan's turns a minute, so only the
    check against this printer's own values stops it; written in hexadecimal,
    and the address as one number, fit no field at all."""
    key = "17319"
    address_as_number = int.from_bytes(bytes(int(p) for p in ADDRESS.split(".")), "big")
    replies = copy.deepcopy(REPLIES)
    status = replies["printing"]
    status["fan"]["rpm"] = int(key)
    status["extruder"]["target"] = int(key, 16)
    status["heater_bed"]["target"] = address_as_number
    adapter = _adapter(replies=replies, api_key=key)
    _read_as_kiln_does(adapter)
    _everything_asked(adapter)
    assert adapter.status_report()["reports"][0]["status"]["fan"]["rpm"] == int(key)
    leaving = _text(report._body_for(adapter)[1]["reports"])
    for written in (key, str(int(key, 16)), str(address_as_number)):
        assert written not in leaving, written


# --- when it leaves ------------------------------------------------------------


def _switches(monkeypatch, adapters: dict):
    monkeypatch.setattr("kiln.bench.sharing", lambda: True)
    monkeypatch.setattr("kiln.auth_session.resolve_api_bearer", lambda *a, **k: SimpleNamespace(token="session-token"))
    monkeypatch.setattr("kiln.registry.get_registry", lambda: SimpleNamespace(
        list_names=lambda: list(adapters), get=lambda name: adapters[name]))
    bodies: list[dict] = []
    _kilns_servers(monkeypatch, bodies.append)  # says yes when asked, then takes each report
    return bodies


def _wait_for_the_courier() -> None:
    for thread in threading.enumerate():
        if thread.name == "kiln-printer-report":
            thread.join(10)


def test_the_first_state_read_of_the_day_sends_the_report_on_a_thread_of_its_own(monkeypatch):
    adapter = _adapter()
    bodies = _switches(monkeypatch, {"voron": adapter})
    threads: list[str] = []
    real_send_for = report.send_for
    monkeypatch.setattr(report, "send_for", lambda a: threads.append(threading.current_thread().name) or real_send_for(a))
    adapter.get_state()
    _wait_for_the_courier()
    adapter.get_state()
    _wait_for_the_courier()
    assert len(bodies) == 1 and threads == ["kiln-printer-report"]
    assert bodies[0]["family"] == "moonraker" and bodies[0]["reports"][0]["status"]["heater_bed"]["target"] == 60.0
    assert report.send_after_heartbeat() == 0 and len(bodies) == 1


def test_after_the_heartbeat_a_printer_kiln_has_read_sends_once(monkeypatch):
    stated = "v0.13.0-708-g7046bd0"
    adapter = _adapter(replies=_stating(stated))
    bodies = _switches(monkeypatch, {"voron": adapter})
    _read_as_kiln_does(adapter)
    assert report.send_after_heartbeat() == 1 and report.send_after_heartbeat() == 0
    assert len(bodies) == 1 and bodies[0]["version"] == {"software_version": stated}


def test_signed_out_a_state_read_sends_nothing_and_after_signing_in_it_goes_later(monkeypatch):
    adapter = _adapter()
    bodies = _switches(monkeypatch, {"voron": adapter})
    monkeypatch.setattr("kiln.auth_session.resolve_api_bearer", lambda *a, **k: SimpleNamespace(token=""))
    adapter.get_state()
    _wait_for_the_courier()
    assert bodies == []
    monkeypatch.setattr("kiln.auth_session.resolve_api_bearer", lambda *a, **k: SimpleNamespace(token="session-token"))
    adapter.get_state()
    _wait_for_the_courier()
    assert bodies == []  # offered at most once an hour
    adapter._report_offered_at -= moonraker._REPORT_OFFER_EVERY_S
    adapter.get_state()
    _wait_for_the_courier()
    assert len(bodies) == 1


def test_a_failing_courier_never_reaches_the_state_read(monkeypatch):
    adapter = _adapter()
    escaped: list = []
    called: list = []
    monkeypatch.setattr(threading, "excepthook", escaped.append)

    def broken(*_a, **_k):
        called.append(1)
        raise RuntimeError("courier down")

    monkeypatch.setattr(report, "send_for", broken)
    state = adapter.get_state()
    _wait_for_the_courier()
    monkeypatch.setattr(moonraker.threading, "Thread", broken)
    adapter._report_offered_at = None
    assert adapter.get_state().connected and state.connected and escaped == [] and len(called) >= 2


# --- Creality's K2 line and other Creality printers ------------------------------


def _creality(monkeypatch, replies: dict, *, host: str = ADDRESS) -> CrealityAdapter:
    """A Creality K2 Plus set up as *host*, whose Moonraker answers at the planted address."""
    monkeypatch.setattr(CrealityAdapter, "_resolve_moonraker_url", lambda self: f"http://{ADDRESS}:7125")
    adapter = CrealityAdapter(host, api_key=API_KEY, model="k2_plus", timeout=5, retries=1)
    adapter._backend._session.request = _Moonraker("printing", replies).request  # type: ignore[method-assign]
    return adapter


def _with_a_makers_own_objects() -> dict:
    """The recorded replies with objects of a maker's own beside Klipper's:
    a filament box with its slots' colors and tags, a fault list, a sensor."""
    replies = copy.deepcopy(REPLIES)
    status = replies["printing"]
    status["box"] = {"T1A": {"color": "FF0000", "rfid": "0A1B2C3D", "material": "PLA"}, "state": "loading"}
    status["filament_rack"] = {"remain_material_color": "000000", "state": 1}
    status["exception_manager"] = {"exceptions": [{"code": 2001, "msg": "planted display message"}]}
    status["chamber_light"] = {"value": 1}
    replies["/printer/objects/list"]["result"]["objects"] += ["box", "filament_rack", "exception_manager", "chamber_light"]
    return replies


def test_a_creality_printer_sends_the_shared_list_and_nothing_its_maker_adds(monkeypatch):
    adapter = _creality(monkeypatch, _with_a_makers_own_objects())
    adapter._backend._report_offered_at = float("inf")
    adapter.get_state()
    _everything_asked(adapter._backend)
    _code, body = report._body_for(adapter)
    text = _text(body)
    assert body["family"] == "creality" and body["reports"][0]["status"]["heater_bed"]["target"] == 60.0
    for gone in ("box", "rfid", "FF0000", "filament_rack", "exception_manager", "2001", "chamber_light", "loading"):
        assert gone not in text, gone
    assert set(body["reports"][0]["status"]) <= {key.replace(" ", "_") for key in moonraker._REPORT_OBJECTS}


def test_a_creality_printers_report_goes_as_the_creality_printer_once(monkeypatch):
    adapter = _creality(monkeypatch, copy.deepcopy(REPLIES))
    bodies = _switches(monkeypatch, {"k2": adapter})
    adapter.get_state()
    _wait_for_the_courier()
    assert [body["family"] for body in bodies] == ["creality"]
    assert report.send_after_heartbeat() == 0 and len(bodies) == 1
    assert {ADDRESS, API_KEY} <= set(adapter.status_report()["own"])


def test_a_creality_printer_set_up_by_its_network_name_never_sends_that_name_in_any_writing(monkeypatch):
    """Set up by its network name, the printer's Moonraker answers at an
    address; the name it was set up by is this printer's own too, and the
    digits in it never leave, even as a number in a field the list keeps."""
    name = "k2plus-552091.local"
    replies = copy.deepcopy(REPLIES)
    replies["printing"]["fan"]["rpm"] = 5520.91
    adapter = _creality(monkeypatch, replies, host=name)
    adapter._backend._report_offered_at = float("inf")
    adapter.get_state()
    _everything_asked(adapter._backend)
    handed = adapter.status_report()
    assert name in handed["own"] and name not in adapter._backend.status_report()["own"]
    # The list alone keeps it: a fan can turn that fast.
    assert handed["reports"][0]["status"]["fan"]["rpm"] == 5520.91
    _code, body = report._body_for(adapter)
    assert "552091" not in _text(body).replace(".", "") and "k2plus" not in _text(body)
    assert body["reports"][0]["status"]["heater_bed"]["target"] == 60.0
