"""A printer reached through OctoPrint: its daily status report, as it leaves this computer.

Fed by OctoPrint's own replies, recorded from OctoPrint with its virtual
printer (``fixtures/octoprint_status_replies.json``).  That shows how
OctoPrint lays its replies out, not anything about a real printer; the
values a real person would have typed are planted here.
"""

from __future__ import annotations

import copy
import json
import re
import threading
from pathlib import Path

import pytest

from kiln import printer_self_report as report
from kiln.printers import octoprint
from kiln.printers.octoprint import OctoPrintAdapter
from tests.test_printer_self_report import _kilns_servers

REPLIES = json.loads((Path(__file__).parent / "fixtures" / "octoprint_status_replies.json").read_text())["replies"]
HOST = "http://192.168.7.44:5000"
API_KEY = "E7F3A9C2B1D4E5F60718293A4B5C6D7E"
PERSON = "Morgan"
#: A real Marlin's firmware name as a printer states it, planted where
#: OctoPrint passes it on.
MARLIN = "Marlin 2.1.2.1 (Jun  1 2023 12:00:00)"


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
    def __init__(self, status: int, body):
        self.status_code, self._body = status, body
        self.ok = status == 200
        self.text = json.dumps(body)

    def json(self):
        return self._body


class _OctoPrint:
    """Stands in for OctoPrint: answers each request with its recorded reply
    for one moment, and keeps what it was asked."""

    def __init__(self, moment: str, **changed):
        self.replies = copy.deepcopy({**REPLIES["at_rest"], **REPLIES[moment]})
        for path, body in changed.items():
            self.replies["/api/" + path.replace("__", "/")] = {"status": 200 if body is not None else 403,
                                                                "body": body}
        self.headers: dict = {}
        self.verify, self.proxies = True, {}
        self.asked: list[tuple[str, str, float]] = []
        self.threads: list[str] = []

    def request(self, method, url, timeout=None, **_kw):
        path = url[url.index("/api/"):]
        self.asked.append((method, path, timeout))
        self.threads.append(threading.current_thread().name)
        reply = self.replies.get(path, {"status": 404, "body": {"error": "Not found"}})
        return _Answer(reply["status"], reply["body"])


def _printer(moment: str = "printing", **changed) -> OctoPrintAdapter:
    adapter = OctoPrintAdapter(HOST, API_KEY, retries=1)
    adapter._session = _OctoPrint(moment, **changed)
    adapter._printer_model = "prusa_mk3s"
    adapter._offer_daily_report = lambda: None  # a test of the hand-off puts it back
    return adapter


def _read(adapter: OctoPrintAdapter) -> OctoPrintAdapter:
    adapter.get_state()
    adapter.get_job()
    return adapter


def _planted() -> dict:
    """The printing moment's replies with a person's text, a file, a port,
    an address and numbers that are not readings planted in every kind of
    field: text, number, yes-or-no, a key of its own, a new block."""
    printer = copy.deepcopy(REPLIES["printing"]["/api/printer"]["body"])
    printer["state"]["error"] = f"{PERSON}'s printer halted"
    printer["state"]["flags"]["printing"] = PERSON
    printer["state"]["flags"][f"{PERSON}_flag"] = True
    printer["temperature"]["tool0"]["offset"] = 7.5
    printer["temperature"]["bed"]["target"] = 3232237356  # an address written as a number
    printer["temperature"][f"{PERSON}s_enclosure"] = {"actual": 31.5, "target": 0.0}
    printer["temperature"]["tool1"]["sensor"] = PERSON
    printer["sd"] = {"ready": "yes", "path": "/media/morgan_sd"}
    printer["plugins"] = {"filamentmanager": {"spool": f"{PERSON}s PLA", "weight": 917}}
    printer["port"] = "/dev/serial/by-id/usb-Prusa_MK3S_CZPX1234X004XK12345-if00"
    job = copy.deepcopy(REPLIES["printing"]["/api/job"]["body"])
    job["job"]["file"].update({"name": "morgans_vase_v3.gcode", "display": f"{PERSON}'s vase",
                               "path": "Morgans Stuff/morgans_vase_v3.gcode", "size": 4194301})
    job["job"]["user"] = PERSON
    job["progress"]["filepos"] = 2718281
    job["progress"]["printTimeLeftOrigin"] = f"{PERSON}sGarage"
    job["state"] = f"Error: {PERSON}'s thermistor"
    return {
        "printer": printer, "job": job,
        "version": {"api": "0.1", "server": "2.0.2-morgan", "text": f"OctoPrint 2.0.2 on {PERSON}s Pi"},
        "system__info": {"systeminfo": {"printer.firmware": MARLIN, "env.os.platform": f"Linux-{PERSON}-pi",
                                        "connectivity.connection_check": "1.1.1.1:53", "env.hardware.ram": 8330686464,
                                        "octoprint.version": "2.0.2"}},
    }


_KEPT_HOME = (PERSON, "vase", "gcode", "garage", "thermistor", "halted", "media", "dev/", "czpx", "1.1.1.1", "spool",
              "917", "3232237356", "4194301", "2718281", "8330686464", "7.5", "192.168", API_KEY.lower(), '"sensor"',
              '"offset"', '"filepos"', '"user"', '"plugins"', '"port"', '"sd"', "2.0.2-")


def _sent_by_the_courier(monkeypatch, adapter) -> list[dict]:
    sent: list[dict] = []
    monkeypatch.setattr(report, "_signed_in_and_sharing", lambda: True)
    _kilns_servers(monkeypatch, sent.append)  # says yes when asked, then takes each report
    assert report.send_for(adapter) is True
    return sent


def test_private_values_planted_in_every_kind_of_field_never_leave(monkeypatch):
    adapter = _read(_printer(**_planted()))
    [body] = _sent_by_the_courier(monkeypatch, adapter)
    text = json.dumps(body).lower()
    for kept_home in _KEPT_HOME:
        assert kept_home.lower() not in text, kept_home
    printer, job = body["reports"][0]["printer"], body["reports"][0].get("job")
    assert printer["temperature"] == {"tool0": {"actual": 205.0, "target": 205.0},
                                      "tool1": {"actual": 21.3, "target": 0.0}, "bed": {"actual": 60.0}}
    assert "printing" not in printer["state"]["flags"] and printer["state"]["flags"]["operational"] is True
    assert printer["state"]["text"] == "Printing" and "sd" not in printer
    assert job is None  # its state was an error's words, and how far it is never leaves
    assert body["version"] == {"api": "0.1", "firmware": "marlin", "firmware_version": [2, 1, 2, 1]}


def test_the_fixed_list_alone_leaves_nothing_for_the_general_cleaning_to_take():
    handed = _read(_printer(**_planted())).status_report()
    assert [report.as_it_leaves(r) for r in handed["reports"]] == handed["reports"]
    assert report.as_it_leaves(handed["version"]) == (handed["version"] or {})
    _read(adapter := _printer(**_planted())).complete_status_report()
    handed = adapter.status_report()
    assert report.as_it_leaves(handed["version"]) == handed["version"]


def test_a_field_octoprint_or_a_plugin_adds_anywhere_goes():
    printer = copy.deepcopy(REPLIES["printing"]["/api/printer"]["body"])
    job = copy.deepcopy(REPLIES["printing"]["/api/job"]["body"])
    printer["new_reading"] = 7
    printer["temperature"]["tool0"]["new_reading"] = 7
    printer["temperature"]["tool10"] = {"actual": 30.0, "target": 0.0}
    printer["temperature"]["W1"] = {"actual": 30.0, "target": 0.0}
    printer["state"]["new_reading"] = 7
    printer["state"]["flags"]["new_flag"] = True
    printer["sd"]["new_reading"] = 7
    job["new_reading"] = 7
    job["progress"]["new_reading"] = 7
    job["job"]["estimatedPrintTime"] = 2400.0
    handed = _read(_printer(printer=printer, job=job)).status_report()["reports"][0]
    text = json.dumps(handed)
    assert "new_" not in text and "W1" not in text and "tool10" not in text and "estimated" not in text.lower()
    assert set(handed) == {"printer", "job"}
    assert set(handed["printer"]["temperature"]) == {"tool0", "tool1", "bed"}
    assert set(handed["printer"]["temperature"]["tool0"]) == {"actual", "target"}


def test_the_body_passes_the_sender_at_every_recorded_moment():
    for moment in ("at_rest", "printing", "paused", "finishing", "after_print", "chamber_in_profile"):
        adapter = _read(_printer(moment, system__info={"systeminfo": {"printer.firmware": MARLIN}}))
        adapter.complete_status_report()
        made = report._body_for(adapter)
        assert made is not None, moment
        code, body = made
        assert code.startswith("id:") and body["unit"] == code and body["family"] == "octoprint"
        assert "192.168" not in json.dumps(body)
        assert (body["format"], body["model"]) == (report.PUSH_FORMAT, "prusa_mk3s")
        assert body["reports"][0]["printer"]["state"]["text"] == REPLIES[moment]["/api/printer"]["body"]["state"]["text"]
        assert len(json.dumps(body)) < 2_000, moment
    chamber = _read(_printer("chamber_in_profile")).status_report()["reports"][0]["printer"]["temperature"]
    assert chamber["chamber"] == {"actual": None, "target": None}


def test_a_printer_octoprint_cannot_reach_hands_over_nothing():
    assert _read(_printer("after_print")).status_report() is not None
    adapter = _printer("disconnected")
    with pytest.raises(Exception):  # noqa: B017 -- OctoPrint refuses: the printer is not connected
        adapter.get_state()
    adapter.get_job()
    assert adapter.status_report() is None and report._body_for(adapter) is None


def test_firmware_is_present_when_octoprint_says_it():
    for said, firmware in ((MARLIN, ("marlin", [2, 1, 2, 1])),
                           ("Prusa-Firmware 3.12.2 based on Marlin", ("prusa_firmware", [3, 12, 2])),
                           ("Marlin 2.0.9.3", ("marlin", [2, 0, 9, 3]))):
        adapter = _read(_printer(system__info={"systeminfo": {"printer.firmware": said}}))
        adapter.complete_status_report()
        _code, body = report._body_for(adapter)
        assert (body["version"]["firmware"], body["version"]["firmware_version"]) == firmware, said
        assert body["version"]["server"] == "2.0.2"


def test_a_firmware_name_kiln_does_not_know_or_cannot_read_is_not_sent():
    for said in (f"{PERSON} 1.0", "Marlin bugfix-2.1.x", "Klipper", "MarlinCustom 2.1", "Marlin", 2, None):
        adapter = _read(_printer(system__info={"systeminfo": {"printer.firmware": said}}))
        adapter.complete_status_report()
        _code, body = report._body_for(adapter)
        assert "firmware" not in json.dumps(body["version"]), said
    refused = _read(_printer(system__info=None))  # a key without the right to read the system
    refused.complete_status_report()
    assert report._body_for(refused)[1]["version"] == {"api": "0.1", "server": "2.0.2"}


def test_octoprints_own_simulated_printer_sends_no_report():
    adapter = _read(_printer())  # as recorded: OctoPrint names its virtual printer's firmware
    assert adapter.status_report() is not None
    adapter.complete_status_report()
    assert adapter.status_report() is None and report._body_for(adapter) is None


def test_building_the_report_asks_the_printer_nothing():
    adapter = _read(_printer())
    asked = list(adapter._session.asked)
    for _ in range(3):
        assert adapter.status_report() is not None and report._body_for(adapter) is not None
    assert adapter._session.asked == asked


def test_what_is_asked_for_the_report_is_two_short_requests_once_a_day():
    adapter = _read(_printer(system__info={"systeminfo": {"printer.firmware": MARLIN}}))
    before = len(adapter._session.asked)
    adapter.complete_status_report()
    adapter.complete_status_report()
    assert adapter._session.asked[before:] == [("GET", "/api/version", octoprint._REPORT_ASK_S),
                                               ("GET", "/api/system/info", octoprint._REPORT_ASK_S)]
    assert octoprint._REPORT_ASK_S <= 3.0


def test_an_old_reading_is_not_todays_report(monkeypatch):
    adapter = _read(_printer())
    now = octoprint.time.monotonic()
    monkeypatch.setattr(octoprint.time, "monotonic", lambda: now + 9 * 60)
    assert adapter.status_report() is not None
    monkeypatch.setattr(octoprint.time, "monotonic", lambda: now + 11 * 60)
    assert adapter.status_report() is None


def test_a_reading_hands_the_report_to_the_courier_once_a_day_on_its_own_thread(monkeypatch):
    adapter = OctoPrintAdapter(HOST, API_KEY, retries=1)
    adapter._session = _OctoPrint("printing", system__info={"systeminfo": {"printer.firmware": MARLIN}})
    adapter._printer_model = "prusa_mk3s"
    reader = threading.current_thread().name
    done = threading.Event()
    sent: list[tuple[str, dict]] = []
    monkeypatch.setattr(report, "_signed_in_and_sharing", lambda: True)

    def courier(body):
        sent.append((threading.current_thread().name, body))
        done.set()

    _kilns_servers(monkeypatch, courier)  # says yes when asked, then takes each report
    handed: list[str] = []
    hand_over = octoprint._send_daily_report
    monkeypatch.setattr(octoprint, "_send_daily_report",
                        lambda printer: handed.append(threading.current_thread().name) or hand_over(printer))
    adapter.get_state()
    assert done.wait(10)
    adapter.get_state()
    adapter.get_state()
    assert len(handed) == 1 and handed[0] != reader
    [(thread, body)] = sent
    assert thread != reader and body["family"] == "octoprint" and body["version"]["firmware"] == "marlin"
    asked_by = dict(zip(adapter._session.asked, adapter._session.threads, strict=True))
    assert asked_by[("GET", "/api/system/info", octoprint._REPORT_ASK_S)] != reader
    assert json.dumps(body).count("192.168") == 0 and API_KEY not in json.dumps(body)


def test_the_heartbeat_sends_a_report_only_for_a_printer_read_lately(monkeypatch):
    class _Registry:
        def __init__(self, printers):
            self.printers = printers

        def list_names(self):
            return list(self.printers)

        def get(self, name):
            return self.printers[name]

    read = _read(_printer(system__info={"systeminfo": {"printer.firmware": MARLIN}}))
    never_read = _printer()
    monkeypatch.setattr("kiln.registry.get_registry", lambda: _Registry({"read": read, "never": never_read}))
    sent: list[dict] = []
    monkeypatch.setattr(report, "_signed_in_and_sharing", lambda: True)
    _kilns_servers(monkeypatch, sent.append)  # says yes when asked, then takes each report
    assert report.send_after_heartbeat() == 1
    assert never_read._session.asked == [] and sent[0]["version"]["firmware"] == "marlin"
    assert report.send_after_heartbeat() == 0


def test_the_printers_own_address_and_key_never_leave_written_as_numbers(monkeypatch):
    """This printer's own address and API key are handed to the sender as its
    own values and never leave, even written as numbers.  No field the list
    keeps now takes a number that large: a heater reads at most 600, and how
    long a print has run or has left never leaves at all."""
    key, host = "1357924", "192.168.1.2"
    # The address as one number, lowest byte first: small enough that the size
    # limit alone would not stop it.
    address_as_number = int.from_bytes(bytes(int(part) for part in host.split(".")), "little")
    assert address_as_number < report._MAX_WHOLE
    job = copy.deepcopy(REPLIES["printing"]["/api/job"]["body"])
    job["progress"].update({"printTime": int(key), "printTimeLeft": address_as_number})
    adapter = OctoPrintAdapter(f"http://{host}:5000", key, retries=1)
    adapter._session = _OctoPrint("printing", job=job, system__info={"systeminfo": {"printer.firmware": MARLIN}})
    adapter._printer_model = "prusa_mk3s"
    adapter._offer_daily_report = lambda: None
    _read(adapter)
    handed = adapter.status_report()
    assert key in handed["own"] and host in handed["own"]
    assert "progress" not in handed["reports"][0]["job"]
    [body] = _sent_by_the_courier(monkeypatch, adapter)
    text = json.dumps(body)
    assert key not in text and str(address_as_number) not in text and "own" not in body
    assert body["reports"][0]["job"] == {"state": "Printing"}


def test_each_printer_is_told_apart_by_a_one_way_code_of_its_address_which_never_leaves(monkeypatch):
    """OctoPrint names no serial, so the address the printer was set up with
    stands in for one: the report carries only a one-way code of it."""
    units = []
    for host in (HOST, "http://192.168.7.45:5000", "http://octopi-garage.local"):
        adapter = OctoPrintAdapter(host, API_KEY, retries=1)
        adapter._session = _OctoPrint("printing", system__info={"systeminfo": {"printer.firmware": MARLIN}})
        adapter._printer_model = "prusa_mk3s"
        adapter._offer_daily_report = lambda: None
        _read(adapter)
        [body] = _sent_by_the_courier(monkeypatch, adapter)
        monkeypatch.setattr(report, "_sent_in_process", ("", frozenset()), raising=False)
        report._SENT_PATH.unlink(missing_ok=True)
        assert re.fullmatch(r"id:[0-9a-f]{24}", body["unit"] or ""), body["unit"]
        text = json.dumps(body).lower()
        for written in (host, host.split("://", 1)[1], host.split("://", 1)[1].rsplit(":", 1)[0], "octopi", "garage"):
            assert written.lower() not in text, written
        units.append(body["unit"])
    assert len(set(units)) == 3
    again = OctoPrintAdapter(HOST, API_KEY, retries=1)
    again._session = _OctoPrint("printing")
    again._offer_daily_report = lambda: None
    assert _read(again).status_report()["serial"] == HOST
    assert report._body_for(_read(_printer()))[0] == units[0]


def test_octoprints_own_simulated_printer_sends_nothing_through_the_courier(monkeypatch):
    """Built before OctoPrint is asked, the report looks like a printer's; once
    OctoPrint names its own simulated printer, nothing is sent at all."""
    adapter = _read(_printer())  # as recorded: OctoPrint names its virtual printer's firmware
    assert report._body_for(adapter) is not None
    sent: list[dict] = []
    monkeypatch.setattr(report, "_signed_in_and_sharing", lambda: True)
    _kilns_servers(monkeypatch, sent.append)  # says yes when asked, then takes each report
    assert report.send_for(adapter) is False and report.send_for(adapter) is False
    assert sent == []
    assert [path for _method, path, _wait in adapter._session.asked].count("/api/system/info") == 1


def test_every_reading_recorded_from_octoprint_leaves_whole():
    """Every field's range takes in every reading OctoPrint was recorded giving."""
    for moment in ("at_rest", "printing", "paused", "finishing", "after_print", "chamber_in_profile"):
        adapter = _read(_printer(moment, system__info={"systeminfo": {"printer.firmware": MARLIN}}))
        recorded = REPLIES[moment]
        printer = recorded["/api/printer"]["body"]
        handed = adapter.status_report()["reports"][0]
        for heater, reading in printer["temperature"].items():
            assert handed["printer"]["temperature"][heater] == {"actual": reading["actual"], "target": reading["target"]}
        assert handed.get("job", {}) == {"state": recorded["/api/job"]["body"]["state"]}, moment


def test_a_number_a_heater_or_a_print_could_never_read_goes():
    """A heater reads between 50 degrees below zero and 600: a longitude or a
    postal code does not fit, and goes.  How long a print has run or has
    left never leaves, whatever it reads."""
    printer = copy.deepcopy(REPLIES["printing"]["/api/printer"]["body"])
    printer["temperature"]["tool0"].update({"actual": -118.2437, "target": 601.0})
    printer["temperature"]["bed"].update({"actual": -73.98, "target": 1500.0})
    job = copy.deepcopy(REPLIES["printing"]["/api/job"]["body"])
    job["progress"].update({"printTime": 5550100, "printTimeLeft": 30 * 24 * 3600 + 1})
    handed = _read(_printer(printer=printer, job=job)).status_report()["reports"][0]
    assert "tool0" not in handed["printer"]["temperature"] and "bed" not in handed["printer"]["temperature"]
    assert "progress" not in handed["job"]
    for gone in ("118.2437", "73.98", "601", "1500", "5550100"):
        assert gone not in json.dumps(handed), gone

    printer["temperature"]["tool0"].update({"actual": -50.0, "target": 600.0})
    job["progress"].update({"printTime": 30 * 24 * 3600, "printTimeLeft": 0})
    handed = _read(_printer(printer=printer, job=job)).status_report()["reports"][0]
    assert handed["printer"]["temperature"]["tool0"] == {"actual": -50.0, "target": 600.0}
    assert handed["job"] == {"state": "Printing"}


def test_how_far_a_print_is_and_how_long_it_has_run_or_has_left_never_leave(monkeypatch):
    """They say nothing about the machine or its model, only about the
    person's day, so they stay on this computer: not kept for the report,
    not handed over, not sent.  The job's state word still goes."""
    adapter = _read(_printer("printing", system__info={"systeminfo": {"printer.firmware": MARLIN}}))
    recorded = REPLIES["printing"]["/api/job"]["body"]["progress"]
    assert recorded["completion"] and recorded["printTime"] and recorded["printTimeLeftOrigin"] == "linear"
    held = repr(adapter._report_heard)
    handed = adapter.status_report()
    [body] = _sent_by_the_courier(monkeypatch, adapter)
    for text in (held, json.dumps(handed), json.dumps(body)):
        for gone in ("progress", "completion", "printTime", "printTimeLeft", "linear", "48.0456"):
            assert gone not in text, gone
    assert body["reports"][0]["job"] == {"state": "Printing"}


def test_versions_are_kept_only_in_the_shape_a_version_has():
    for said, kept in (("Marlin 2.1.2.1 (Jun  1 2023 12:00:00)", ("marlin", [2, 1, 2, 1])),
                       ("Prusa-Firmware 3.13.3 based on Marlin", ("prusa_firmware", [3, 13, 3])),
                       ("Marlin 1.1.9", ("marlin", [1, 1, 9])),
                       ("Marlin 192.168.7.44", None), ("Marlin 10.0.0.7", None), ("Marlin 2.100.1", None),
                       ("Marlin 2.1.2.1.4", None)):
        adapter = _read(_printer(system__info={"systeminfo": {"printer.firmware": said}}))
        adapter.complete_status_report()
        version = report._body_for(adapter)[1]["version"]
        if kept is None:
            assert "firmware" not in version and "firmware_version" not in version, said
        else:
            assert (version["firmware"], version["firmware_version"]) == kept, said
    for server, api, left in (("1.11.2", "0.1", {"server": "1.11.2", "api": "0.1"}),
                              ("192.168.7", "10.0.7", {}), ("2.0.2.44", "0.100", {}), ("v2.0.2", "1", {})):
        adapter = _read(_printer(version={"server": server, "api": api, "text": f"OctoPrint {server}"},
                                 system__info={"systeminfo": {"printer.firmware": MARLIN}}))
        adapter.complete_status_report()
        version = report._body_for(adapter)[1]["version"]
        assert {key: version[key] for key in ("server", "api") if key in version} == left, server
