"""A Prusa Link printer's own status report, as it may leave this computer.

Fed by replies recorded from Prusa Link built into a printer's own firmware
(``fixtures/prusalink_status_replies.json``: the status at rest, while a
print waits for the person, while it prints and once it finished, the
printer's settings and its software versions), with the printer's serial
number replaced.  Every private value below is planted on top of those.
"""

from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kiln import printer_self_report as report
from kiln.printers import prusalink
from kiln.printers.prusalink import PrusaLinkAdapter
from tests.test_printer_self_report import _kilns_servers

REPLIES = json.loads((Path(__file__).parent / "fixtures" / "prusalink_status_replies.json").read_text())
SERIAL = REPLIES["info"]["serial"]
API_KEY = "Hk7mPq2RsT9wXyZ"
ADDRESS = "192.168.7.44"
HOST_NAME = "morgans-mk4-garage"


@pytest.fixture(autouse=True)
def _a_fresh_day_on_a_real_install(monkeypatch, tmp_path):
    monkeypatch.setattr(report, "_SENT_PATH", tmp_path / ".last_printer_self_report", raising=False)
    monkeypatch.setattr(report, "_sent_in_process", ("", frozenset()), raising=False)
    monkeypatch.setattr("kiln.heartbeat._is_ephemeral_runner", lambda: False)
    monkeypatch.setattr("kiln.heartbeat._is_hosted_multitenant", lambda: False)
    monkeypatch.setattr(report, "_asked_in_process", "")
    monkeypatch.setattr(report, "_hold_in_process", "")
    monkeypatch.setattr(report, "_tries_in_process", ("", 0))


def _response(status: int, body=None) -> MagicMock:
    response = MagicMock()
    response.status_code, response.ok = status, 200 <= status < 300
    response.json.return_value = body
    response.text = json.dumps(body) if body is not None else ""
    return response


def _printer(
    status: dict | None = None, *, answers: dict | None = None, address: str = ADDRESS,
) -> tuple[PrusaLinkAdapter, list[str]]:
    """A Prusa Link adapter set up as a Prusa MK4, on a stand-in printer that answers each path
    from *answers* (the recorded replies by default) and keeps the paths it was asked."""
    adapter = PrusaLinkAdapter(host=f"http://{address}", api_key=API_KEY, retries=1)
    adapter._printer_model = "prusa_mk4"
    replies = {
        "/api/v1/status": status if status is not None else REPLIES["status_printing"],
        "/api/v1/info": REPLIES["info"],
        "/api/version": REPLIES["version"],
        **(answers or {}),
    }
    asked: list[str] = []

    def answer(method, url, **kwargs):
        path = url.removeprefix(adapter._host)
        asked.append(path)
        body = replies.get(path)
        return _response(200, body) if body is not None else _response(404)

    session = MagicMock()
    session.request.side_effect = answer
    session.get.side_effect = lambda url, **kwargs: answer("GET", url, **kwargs)
    adapter._session = session
    return adapter, asked


def _heard(adapter: PrusaLinkAdapter, *paths: str) -> None:
    """The printer's replies on *paths*, as Kiln's own work reads them."""
    for path in paths:
        adapter._get_json(path)
    _courier_done()


def _courier_done() -> None:
    for thread in threading.enumerate():
        if thread.name == "kiln-printer-report":
            thread.join(10)


def _body(adapter: PrusaLinkAdapter) -> dict:
    made = report._body_for(adapter)
    assert made is not None
    return made[1]


def _held(adapter: PrusaLinkAdapter, status: dict, info: dict | None = None, version: dict | None = None) -> None:
    adapter._keep_for_report("/api/v1/status", status, offer=False)
    if info is not None:
        adapter._keep_for_report("/api/v1/info", info, offer=False)
    if version is not None:
        adapter._keep_for_report("/api/version", version, offer=False)


# --- what leaves ------------------------------------------------------------


@pytest.mark.parametrize("moment", ["status_idle", "status_attention", "status_printing", "status_finished"])
def test_the_recorded_report_leaves_as_its_readings_and_states(moment):
    adapter, _ = _printer()
    _held(adapter, REPLIES[moment], REPLIES["info"], REPLIES["version"])
    body = _body(adapter)
    status = body["reports"][0]["status"]
    recorded = REPLIES[moment]["printer"]
    assert status["printer"]["state"] == recorded["state"]
    assert status["printer"]["temp_nozzle"] == recorded["temp_nozzle"]
    assert status["printer"]["target_bed"] == recorded["target_bed"]
    assert status["printer"]["fan_hotend"] == recorded["fan_hotend"]
    assert body["reports"][0]["info"] == {"nozzle_diameter": 0.4, "mmu": False, "min_extrusion_temp": 170}
    assert (body["family"], body["model"]) == ("prusalink", "prusa_mk4") and body["unit"].startswith("id:")
    assert "job" not in status and not {"axis_x", "axis_y", "axis_z"} & set(status["printer"])


def test_firmware_is_in_the_report_when_the_printer_says_it():
    adapter, _ = _printer()
    _held(adapter, REPLIES["status_idle"], REPLIES["info"], REPLIES["version"])
    assert _body(adapter)["version"] == {"api": "2.0.0", "server": "2.1.2", "firmware": "8.0.2+17092",
                                         "text": "PrusaLink", "nozzle_diameter": 0.4}

    quiet, _ = _printer()
    _held(quiet, REPLIES["status_idle"], REPLIES["info"])
    assert _body(quiet)["version"] is None


def test_nothing_that_names_the_printer_its_owner_its_network_or_its_file_leaves():
    status = copy.deepcopy(REPLIES["status_printing"])
    status["job"].update({"id": 9817, "file": {"name": "GRANDMA~1.BGC", "display_name": "Grandma vase.bgcode",
                                              "path": "/usb/gifts", "m_timestamp": 1797842821}})
    status["storage"] = {"path": "/usb/gifts/", "name": "Morgan's stick", "read_only": False}
    status["transfer"] = {"id": 77, "url": f"http://{ADDRESS}/api/v1/files/usb/vase.bgcode", "progress": 3.0}
    status["printer"]["status_printer"] = {"message": "Morgan, the vase is done", "ok": True}
    info = {**REPLIES["info"], "hostname": HOST_NAME, "name": "Morgan's MK4", "location": "Garage, 12 Elm St",
            "serial": SERIAL, "farm_mode": False, "port": f"{ADDRESS}:80", "api_key": API_KEY}
    version = {**REPLIES["version"], "hostname": HOST_NAME, "original": "PrusaLink Morgan"}
    adapter, _ = _printer()
    _held(adapter, status, info, version)
    text = json.dumps(_body(adapter))
    for kept_home in (SERIAL, "27000019", API_KEY, ADDRESS, HOST_NAME, "Morgan", "Garage", "Elm", "GRANDMA", "Grandma",
                      "vase", "gifts", "9817", "1797842821", "bgcode", "/usb", "stick"):
        assert kept_home not in text, kept_home


def test_a_private_value_in_a_field_that_is_kept_goes_unless_it_has_the_fields_shape():
    status = copy.deepcopy(REPLIES["status_printing"])
    status["printer"].update({"state": f"PRINTING for Morgan at {ADDRESS}", "temp_nozzle": HOST_NAME,
                              "fan_print": SERIAL, "axis_z": [ADDRESS]})
    status["job"]["progress"] = {"name": "vase"}
    info = {**REPLIES["info"], "nozzle_diameter": API_KEY, "mmu": "Morgan", "min_extrusion_temp": ADDRESS}
    version = {**REPLIES["version"], "firmware": f"8.0.2 {HOST_NAME}", "api": ADDRESS, "server": "2.1.2.44",
               "text": "PrusaLink Morgan"}
    adapter, _ = _printer()
    _held(adapter, status, info, version)
    body = _body(adapter)
    text = json.dumps(body)
    for kept_home in (ADDRESS, HOST_NAME, SERIAL, API_KEY, "Morgan", "vase", "2.1.2.44"):
        assert kept_home not in text, kept_home
    assert "state" not in body["reports"][0]["status"]["printer"] and "job" not in body["reports"][0]["status"]
    assert body["version"] is None or "firmware" not in body["version"]


def test_a_field_new_firmware_adds_anywhere_goes():
    status = copy.deepcopy(REPLIES["status_printing"])
    status["printer"]["temp_heatbreak"] = 44.5
    status["printer"]["door"] = {"open": True}
    status["camera"] = {"id": 3, "connected": True}
    status["job"]["time_remaining"] = 900
    info = {**REPLIES["info"], "bed_size": 250}
    version = {**REPLIES["version"], "sdk": "1.0.0", "capabilities": {"upload-by-put": True, "new": True}}
    adapter, _ = _printer()
    _held(adapter, status, info, version)
    body = _body(adapter)
    report_ = body["reports"][0]
    assert set(report_["status"]) == {"printer"} and "job" not in report_["status"]
    assert set(report_["status"]["printer"]) == {"state", "temp_nozzle", "target_nozzle", "temp_bed", "target_bed",
                                                 "flow", "speed", "fan_hotend", "fan_print"}
    assert set(report_["info"]) == {"nozzle_diameter", "mmu", "min_extrusion_temp"}
    assert set(body["version"]) == {"api", "server", "firmware", "text", "nozzle_diameter"}


def test_a_reading_outside_what_a_printer_can_read_goes():
    status = copy.deepcopy(REPLIES["status_printing"])
    status["printer"].update({"temp_nozzle": float("nan"), "temp_bed": 1e9, "fan_print": -5, "flow": True,
                              "axis_z": float("inf"), "speed": 5000})
    status["job"].update({"progress": 140.0, "time_printing": 10**12})
    adapter, _ = _printer()
    _held(adapter, status)
    printer = _body(adapter)["reports"][0]["status"]["printer"]
    for gone in ("temp_nozzle", "temp_bed", "fan_print", "flow", "axis_z", "speed"):
        assert gone not in printer, gone
    assert "job" not in _body(adapter)["reports"][0]["status"] or _body(adapter)["reports"][0]["status"]["job"] == {}


def test_the_printers_own_values_are_handed_over_to_be_kept_home_and_never_sent():
    adapter, _ = _printer()
    _held(adapter, REPLIES["status_idle"], {**REPLIES["info"], "hostname": HOST_NAME}, REPLIES["version"])
    own = adapter.status_report()["own"]
    for value in (ADDRESS, API_KEY, HOST_NAME, SERIAL):
        assert value in own, value
    assert "own" not in _body(adapter) and API_KEY not in json.dumps(_body(adapter))


def test_the_api_key_and_the_address_as_numbers_in_kept_fields_never_leave():
    """Needs the shared cleaner to take the printer's own values (``own``): the key, written as a
    number, fits a fan's turns a minute, so only that check stops it; the address as one number
    fits no field at all."""
    adapter = PrusaLinkAdapter(host="http://10.0.0.7", api_key="17319", retries=1)
    adapter._printer_model = "prusa_mk4"
    status = copy.deepcopy(REPLIES["status_printing"])
    status["printer"]["fan_print"] = 17319
    status["printer"]["temp_bed"] = 167772167
    _held(adapter, status, REPLIES["info"], REPLIES["version"])
    assert adapter.status_report()["reports"][0]["status"]["printer"]["fan_print"] == 17319
    text = json.dumps(_body(adapter))
    assert "17319" not in text and "167772167" not in text


#: Each text field of the report: the values it keeps, and values of another shape it never keeps,
#: most of which the general cleaning alone would let through.
_TEXT_FIELDS = {
    "api": (["2.0.0", "0.7.2", "12.10.3"],
            ["2.0", "2.0.0.1", "v2.0.0", "2.0.0-rc1", "2.0.0+17092", "192.168.7", "100.0.0", "garage", "Morgan"]),
    "server": (["2.1.2"], ["2.1", "2.1.2-dirty", "2.1.2.44", "192.168.7", "garage"]),
    "firmware": (["8.0.2+17092", "6.1.3", "4.4.1+3618"],
                 ["8.0.2-rc1", "v8.0.2", "8.0", "8.0.2.1", "8.0.2+1234567", "8.0.2+17092-morgan", "3.13.0-6873",
                  "192.168.7+44", "garage"]),
    "text": (["PrusaLink"], ["PrusaLink-MINI", "PrusaLinkMorgan", "OctoPrint", "PrusaConnect", "Morgan"]),
}
#: Prusa Link's own words for the printer's state, the only state words kept.
_STATE_WORDS = ("ATTENTION", "BUSY", "ERROR", "FINISHED", "IDLE", "PAUSED", "PRINTING", "READY", "STOPPED")


@pytest.mark.parametrize("field", sorted(_TEXT_FIELDS))
def test_each_version_text_keeps_only_its_own_shape(field):
    kept, refused = _TEXT_FIELDS[field]
    for value in kept + refused:
        adapter, _ = _printer()
        _held(adapter, REPLIES["status_idle"], REPLIES["info"], {**REPLIES["version"], field: value})
        handed = adapter.status_report()["version"]
        leaving = _body(adapter)["version"] or {}
        if value in kept:
            assert handed[field] == value and leaving[field] == value, value
        else:
            assert field not in handed and field not in leaving, value


def test_only_prusa_links_own_state_words_are_kept():
    assert prusalink._REPORT_SHAPES["state"] == frozenset(_STATE_WORDS)
    for word in _STATE_WORDS:
        adapter, _ = _printer()
        _held(adapter, {**REPLIES["status_idle"], "printer": {**REPLIES["status_idle"]["printer"], "state": word}})
        assert _body(adapter)["reports"][0]["status"]["printer"]["state"] == word
    for word in ("SLEEPING", "PRINTING2", "IDLE_MORGAN", "Morgan", "garage"):
        adapter, _ = _printer()
        _held(adapter, {**REPLIES["status_idle"], "printer": {**REPLIES["status_idle"]["printer"], "state": word}})
        assert "state" not in adapter.status_report()["reports"][0]["status"]["printer"], word
        assert word not in json.dumps(_body(adapter)), word


@pytest.mark.parametrize("moment", ["status_idle", "status_attention", "status_printing", "status_finished"])
def test_every_reading_the_printer_recorded_leaves_whole(moment):
    """Every field's range takes in every reading the printer was recorded giving."""
    adapter, _ = _printer()
    _held(adapter, REPLIES[moment], REPLIES["info"], REPLIES["version"])
    body = _body(adapter)
    assert body["reports"][0]["status"]["printer"] == {key: value for key, value in REPLIES[moment]["printer"].items()
                                                       if key not in ("axis_x", "axis_y", "axis_z")}
    assert "job" not in body["reports"][0]["status"]
    assert body["version"] == {key: REPLIES["version"][key]
                               for key in ("api", "server", "firmware", "text", "nozzle_diameter")}


def test_a_number_its_field_could_never_read_goes():
    """A fan turns at most 20,000 times a minute: a postal code does not fit, and goes.  Where the
    head is and how long a print has run never leave, whatever they read."""
    status = copy.deepcopy(REPLIES["status_printing"])
    status["printer"].update({"fan_hotend": 90210, "fan_print": 20_001, "axis_x": -118.2437, "axis_y": -73.98,
                              "axis_z": 1000.5})
    status["job"]["time_printing"] = 5550100
    adapter, _ = _printer()
    _held(adapter, status, REPLIES["info"], REPLIES["version"])
    leaving = _body(adapter)["reports"][0]["status"]
    for gone in ("fan_hotend", "fan_print", "axis_x", "axis_y", "axis_z"):
        assert gone not in leaving["printer"], gone
    assert "job" not in leaving
    for gone in ("90210", "118.2437", "73.98", "5550100"):
        assert gone not in json.dumps(leaving), gone

    status["printer"].update({"fan_hotend": 20_000, "fan_print": 0, "axis_x": -50.0, "axis_y": 455.0, "axis_z": 1000.0})
    status["job"]["time_printing"] = 30 * 24 * 3600
    adapter, _ = _printer()
    _held(adapter, status, REPLIES["info"], REPLIES["version"])
    leaving = _body(adapter)["reports"][0]["status"]
    assert (leaving["printer"]["fan_hotend"], leaving["printer"]["fan_print"]) == (20_000, 0)
    assert "job" not in leaving and not {"axis_x", "axis_y", "axis_z"} & set(leaving["printer"])


def test_how_far_a_print_is_how_long_it_has_run_and_where_the_head_is_never_leave():
    """They say nothing about the machine or its model, only about the person's day, so they stay
    on this computer: not kept for the report, not handed over, not sent."""
    status = copy.deepcopy(REPLIES["status_finished"])
    status["job"] = {"id": 4, "progress": 37.0, "time_printing": 4321}
    status["printer"].update({"axis_x": 12.5, "axis_y": 108.1, "axis_z": 40.0})
    adapter, _ = _printer(status)
    adapter._report_offered_on = prusalink._today()
    _heard(adapter, "/api/v1/status", "/api/v1/info", "/api/version")
    handed = adapter.status_report()
    body = _body(adapter)
    for text in (repr(adapter._report_replies), json.dumps(handed), json.dumps(body)):
        for gone in ("job", "progress", "time_printing", "axis_x", "axis_y", "axis_z", "37.0", "4321", "108.1", "12.5"):
            assert gone not in text, gone
    assert body["reports"][0]["status"]["printer"]["state"] == "FINISHED"


def test_of_each_reply_kiln_reads_only_the_reports_readings_are_kept():
    """What the printer says about its job, its storage, its name and its place is never kept for
    the report, not even until the report is made; its host name and serial number are kept only
    to check the report against, and never leave."""
    status = copy.deepcopy(REPLIES["status_printing"])
    status["job"].update({"id": 9817, "file": {"name": "GRANDMA~1.BGC", "display_name": "Grandma vase.bgcode",
                                              "path": "/usb/gifts"}})
    status["storage"] = {"path": "/usb/gifts/", "name": "Morgans stick", "read_only": False}
    info = {**REPLIES["info"], "hostname": HOST_NAME, "name": "Morgans MK4", "location": "Garage, 12 Elm St"}
    version = {**REPLIES["version"], "hostname": HOST_NAME, "original": "PrusaLink Morgan"}
    adapter, _ = _printer(status, answers={"/api/v1/info": info, "/api/version": version})
    adapter._report_offered_on = prusalink._today()
    _heard(adapter, "/api/v1/status", "/api/v1/info", "/api/version")
    held = repr(adapter._report_replies)
    for gone in ("9817", "GRANDMA", "Grandma", "gifts", "usb", "stick", "Morgan", "Garage", "Elm", "original"):
        assert gone not in held, gone
    assert HOST_NAME in held and SERIAL in held and "PRINTING" in held
    assert {HOST_NAME, SERIAL} <= set(adapter.status_report()["own"])
    assert HOST_NAME not in json.dumps(_body(adapter)) and SERIAL not in json.dumps(_body(adapter))


# --- when it leaves, and what it asks the printer ---------------------------


def _switches(monkeypatch, tmp_path, adapter, *, community=None, token="session-token") -> list[dict]:
    """A signed-in computer that shares, with *adapter* its one printer; the bodies pushed."""
    store = tmp_path / "sharing.json"
    monkeypatch.setattr("kiln.sharing_consent.store_path", lambda: store)
    monkeypatch.delenv("KILN_TELEMETRY", raising=False)
    if community is None:
        monkeypatch.delenv("KILN_COMMUNITY_OPT_IN", raising=False)
    else:
        monkeypatch.setenv("KILN_COMMUNITY_OPT_IN", community)
    monkeypatch.setattr("kiln.auth_session.resolve_api_bearer",
                        lambda *a, **k: SimpleNamespace(token=token, state="ok" if token else "signed_out", detail=""))
    registry = SimpleNamespace(list_names=lambda: ["mk4"], get=lambda name: adapter)
    monkeypatch.setattr("kiln.registry.get_registry", lambda: registry)
    pushed: list[dict] = []
    _kilns_servers(monkeypatch, pushed.append)  # says yes when asked, then takes each report
    return pushed


def test_making_the_report_asks_the_printer_nothing():
    adapter, asked = _printer()
    _held(adapter, REPLIES["status_idle"], REPLIES["info"], REPLIES["version"])
    assert adapter.status_report() is not None and _body(adapter) and asked == []


def test_a_printer_kiln_has_not_read_today_hands_over_no_report_and_is_not_asked(monkeypatch, tmp_path):
    adapter, asked = _printer()
    pushed = _switches(monkeypatch, tmp_path, adapter)
    assert adapter.status_report() is None
    assert report.send_after_heartbeat() == 0 and pushed == [] and asked == []


def test_the_first_status_kiln_reads_today_sends_the_report_once(monkeypatch, tmp_path):
    adapter, asked = _printer()
    pushed = _switches(monkeypatch, tmp_path, adapter)
    adapter.get_state()
    _courier_done()
    adapter.get_state()
    adapter.get_job()
    _courier_done()
    assert len(pushed) == 1 and pushed[0]["reports"][0]["status"]["printer"]["state"] == "PRINTING"
    assert report.send_after_heartbeat() == 0 and len(pushed) == 1


def test_each_new_start_of_kiln_the_same_day_sends_nothing_more(monkeypatch, tmp_path):
    pushed: list[dict] = []
    asked_of_the_printer: list[list[str]] = []
    asked_of_kiln: list[int] = []
    for _start in range(3):
        adapter, asked = _printer()  # a new start builds the printer anew: it has not read the serial yet
        mine = _switches(monkeypatch, tmp_path, adapter)
        for name, blank in (("_sent_in_process", ("", frozenset())), ("_asked_in_process", ""),
                            ("_hold_in_process", ""), ("_tries_in_process", ("", 0))):
            monkeypatch.setattr(report, name, blank)  # and remembers nothing but the record on disk
        to_kiln: list = []
        real = report._answer
        monkeypatch.setattr(report, "_answer", lambda body, real=real, to_kiln=to_kiln: to_kiln.append(body) or real(body))
        adapter.get_state()
        _courier_done()
        monkeypatch.setattr(report, "_answer", real)
        pushed.extend(mine)
        asked_of_the_printer.append(list(asked))
        asked_of_kiln.append(len(to_kiln))
    assert len(pushed) == 1
    # A later start reads the status for its own work and nothing more, and asks Kiln's servers nothing.
    assert asked_of_the_printer[1:] == [["/api/v1/status"], ["/api/v1/status"]]
    assert asked_of_kiln == [2, 0, 0]


def test_the_day_after_the_first_status_sends_again(monkeypatch, tmp_path):
    adapter, _ = _printer()
    pushed = _switches(monkeypatch, tmp_path, adapter)
    adapter.get_state()
    _courier_done()
    monkeypatch.setattr(report, "_today", lambda: "2099-01-02", raising=False)
    monkeypatch.setattr(prusalink, "_today", lambda: "2099-01-02")
    adapter.get_state()
    _courier_done()
    assert len(pushed) == 2


def test_what_the_report_has_not_heard_is_asked_once_on_the_couriers_thread(monkeypatch, tmp_path):
    adapter, asked = _printer()
    pushed = _switches(monkeypatch, tmp_path, adapter)
    threads: list[str] = []
    real_get = adapter._session.get.side_effect

    def get(url, **kwargs):
        threads.append(threading.current_thread().name)
        assert kwargs.get("timeout") == prusalink._REPORT_ASK_TIMEOUT_S <= 5
        return real_get(url, **kwargs)

    adapter._session.get.side_effect = get
    adapter.get_state()
    _courier_done()
    assert asked == ["/api/v1/status", "/api/v1/info", "/api/version"]
    assert threads == ["kiln-printer-report", "kiln-printer-report"]
    assert pushed[0]["version"]["firmware"] == "8.0.2+17092" and pushed[0]["unit"].startswith("id:")
    assert SERIAL not in json.dumps(pushed)


def test_a_printer_that_does_not_answer_the_ask_still_sends_its_report(monkeypatch, tmp_path):
    adapter, asked = _printer(answers={"/api/v1/info": None, "/api/version": None})
    pushed = _switches(monkeypatch, tmp_path, adapter)
    adapter.get_state()
    _courier_done()
    assert len(pushed) == 1 and pushed[0]["version"] is None
    assert asked == ["/api/v1/status", "/api/v1/info", "/api/version"]


def test_the_report_after_the_heartbeat_goes_from_what_kiln_already_read(monkeypatch, tmp_path):
    adapter, asked = _printer()
    _held(adapter, REPLIES["status_finished"], REPLIES["info"], REPLIES["version"])
    pushed = _switches(monkeypatch, tmp_path, adapter)
    assert report.send_after_heartbeat() == 1 and report.send_after_heartbeat() == 0
    assert asked == [] and pushed[0]["reports"][0]["status"]["printer"]["state"] == "FINISHED"


def test_signed_out_or_not_sharing_sends_nothing_and_asks_nothing_more(monkeypatch, tmp_path):
    for switches in ({"token": ""}, {"community": "false"}):
        adapter, asked = _printer()
        pushed = _switches(monkeypatch, tmp_path, adapter, **switches)
        adapter.get_state()
        _courier_done()
        assert pushed == [] and asked == ["/api/v1/status"], switches
        assert report.send_after_heartbeat() == 0 and pushed == []


def test_a_failing_courier_never_reaches_kilns_own_reading(monkeypatch, tmp_path):
    adapter, _ = _printer()
    _switches(monkeypatch, tmp_path, adapter)
    escaped: list = []
    monkeypatch.setattr(threading, "excepthook", escaped.append)

    def broken(*a, **k):
        raise RuntimeError("courier down")

    monkeypatch.setattr(report, "send_for", broken, raising=False)
    assert adapter.get_state().state.name == "PRINTING"
    _courier_done()

    def no_threads(*a, **k):
        raise RuntimeError("no threads left")

    monkeypatch.setattr(prusalink, "_today", lambda: "2099-01-03")
    monkeypatch.setattr(threading.Thread, "start", no_threads)
    assert adapter.get_state().state.name == "PRINTING" and escaped == []


def test_the_days_report_is_offered_to_the_courier_once_however_often_kiln_reads(monkeypatch):
    adapter, _ = _printer()
    offered: list[str] = []
    monkeypatch.setattr(report, "send_for", lambda printer: offered.append(threading.current_thread().name) or False)
    for _ in range(3):
        adapter.get_state()
        adapter.get_job()
        _courier_done()
    assert offered == ["kiln-printer-report"]
    monkeypatch.setattr(prusalink, "_today", lambda: "2099-01-02")
    adapter.get_state()
    adapter.get_state()
    _courier_done()
    assert offered == ["kiln-printer-report", "kiln-printer-report"]


# --- one printer at a time ----------------------------------------------------


def _one_printer_at_a_time(monkeypatch) -> object:
    from kiln.printers import engagement

    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: False)
    monkeypatch.setattr(engagement, "_still_engaged", lambda _engaged: True)
    return engagement


def test_while_kiln_works_with_another_printer_the_report_asks_this_one_nothing_and_sends_nothing(
    monkeypatch, tmp_path,
):
    """On a plan for one printer at a time, the day's report for a printer Kiln is not working
    with asks that printer nothing, sends nothing and changes nothing about which printer Kiln
    works with."""
    engagement = _one_printer_at_a_time(monkeypatch)
    other, asked_other = _printer(address="192.168.7.45")
    adapter, asked = _printer()
    _held(adapter, REPLIES["status_printing"])  # read before; its settings and versions not yet
    pushed = _switches(monkeypatch, tmp_path, adapter)
    engagement.engage(other, reason="started", label="the other printer")
    before = engagement._read_store()
    assert engagement.current() is not None and before
    assert report.send_for(adapter) is False and report.send_after_heartbeat() == 0
    assert pushed == [] and asked == [] and asked_other == []
    assert engagement._read_store() == before


def test_with_no_printer_in_use_the_report_goes_without_kiln_taking_the_printer_up(monkeypatch, tmp_path):
    engagement = _one_printer_at_a_time(monkeypatch)
    adapter, asked = _printer()
    _held(adapter, REPLIES["status_printing"])
    pushed = _switches(monkeypatch, tmp_path, adapter)
    assert report.send_for(adapter) is True
    assert len(pushed) == 1 and asked == ["/api/v1/info", "/api/version"]
    assert engagement.current() is None
