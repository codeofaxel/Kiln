"""A resume starts only from a stopping point Kiln read itself, on the printer meant.

The firmware resume sets the printer's height to a number, and a believable
wrong one (60 mm when the print stopped at 50) drives the nozzle into the
part.  So the height set is Kiln's own record of where the print stopped on
that printer's machine, and only when Kiln saw the print stop there and the
printer itself says no print is on it; a height or layer handed in must agree
with the record to within a layer, and the resume starts from the layer after
it, since the print may have gone on into that layer.  Anything else is
refused before a line reaches the printer.  With several printers set up, a
resume that names none is refused with their names, and the one-printer rule
below the fleet plan still holds.

The door cases run through the tool an agent calls, with real OctoPrint
adapters in a real registry, and watch the lines OctoPrint is asked to send.
"""

from __future__ import annotations

import json
import re
import time
from types import SimpleNamespace
from typing import Any

import pytest
import responses

import kiln.server as srv
from kiln import known_stop, screen_code
from kiln.printers import engagement
from kiln.printers.base import PrinterState, PrinterStatus
from kiln.printers.octoprint import OctoPrintAdapter
from kiln.registry import PrinterRegistry
from tests._stop_records import stop_records
from tests._the_persons_look import after_a_yes, code_of, the_screen

_ARGS = {"job_id": "", "hotend_temp_c": 210.0, "bed_temp_c": 60.0, "file_name": "part.gcode"}

#: What OctoPrint says of a printer: back on with no print, mid-print, paused.
_FLAGS = {
    "idle": {"operational": True, "ready": True, "printing": False, "paused": False},
    "printing": {"operational": True, "ready": False, "printing": True, "paused": False},
    "paused": {"operational": True, "ready": False, "printing": False, "paused": True},
}


def _back_on_with_no_print(wire: responses.RequestsMock, host: str) -> None:
    """What OctoPrint at *host* (a pattern) answers besides its printer state:
    no print selected, its clock read from its temperature readings, and no
    file with any history."""
    wire.add(responses.GET, re.compile(rf"{host}/api/job$"),
             json={"job": {"file": {"name": None}}, "progress": {"completion": None}, "state": "Operational"})
    wire.add_callback(
        responses.GET, re.compile(rf"{host}/api/printer\?.*history="),
        callback=lambda _request: (200, {}, json.dumps({
            "state": {"flags": _FLAGS["idle"]}, "temperature": {"history": [{"time": int(time.time()) - 2}]},
        })),
    )
    wire.add(responses.GET, re.compile(rf"{host}/api/files/local\?"), json={"files": []})


def _refused(out: dict[str, Any]) -> tuple[str, str]:
    """A refusal's code and sentence."""
    assert out["success"] is False, out
    error = out["error"]
    return (error["code"], error["message"]) if isinstance(error, dict) else (out.get("code"), error)


@pytest.fixture
def records(monkeypatch):
    return stop_records(monkeypatch)


def _shop(monkeypatch, names: tuple[str, ...]) -> Any:
    printers = {name: OctoPrintAdapter(host=f"http://{name}.local", api_key="k", retries=1) for name in names}
    registry = PrinterRegistry()
    for name, adapter in printers.items():
        registry.register(name, adapter)
    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: registry)
    monkeypatch.setattr("kiln.registry.get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_check_auth", lambda _scope: None)
    monkeypatch.setattr(srv, "_emergency_latch_error", lambda *_a, **_k: None)
    monkeypatch.setattr("kiln.licensing.check_tier", lambda *_a, **_k: (True, None))
    monkeypatch.setattr("kiln.account_plan._covers", lambda _required: True)
    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: False)
    the_screen(monkeypatch)
    return registry, printers


@pytest.fixture
def shop(monkeypatch, records):
    """Three Marlin printers behind OctoPrint, two of them the same model, in
    a real registry, on a Pro plan, each back on with no print unless a test
    says otherwise; every line each is sent is kept."""
    registry, printers = _shop(monkeypatch, ("ender-a", "ender-b", "mk3"))
    states = dict.fromkeys(printers, "idle")

    def printer_reading(request):
        name = re.match(r"http://([a-z0-9-]+)\.local/", request.url).group(1)
        if states[name] == "off":
            return 409, {}, "Printer is not operational"
        return 200, {}, json.dumps({"state": {"text": states[name], "flags": _FLAGS[states[name]]}, "temperature": {}})

    with responses.RequestsMock(assert_all_requests_are_fired=False) as wire:
        wire.add(responses.POST, re.compile(r"http://[a-z0-9-]+\.local/api/printer/command"), status=204)
        wire.add_callback(responses.GET, re.compile(r"http://[a-z0-9-]+\.local/api/printer$"), callback=printer_reading)
        _back_on_with_no_print(wire, r"http://[a-z0-9-]+\.local")

        def sent(name: str) -> list[str]:
            return [
                line for call in wire.calls
                if call.request.method == "POST" and call.request.url.startswith(f"http://{name}.local/")
                for line in json.loads(call.request.body)["commands"]
            ]

        yield SimpleNamespace(registry=registry, printers=printers, sent=sent, states=states, records=records)
    screen_code._reset_for_tests()


def _resume(printer: str, z: float, **more: Any) -> dict[str, Any]:
    """The resume an agent asks for, with the person's yes when it waits for their look."""
    return after_a_yes(lambda: srv.firmware_resume_print(printer_name=printer, **{**_ARGS, **more}, z_height_mm=z))


def _stopped(shop, name: str = "ender-a", **more: Any) -> None:
    """Kiln's record of a print on *name* at layer 250 (50 mm), stop seen."""
    shop.records.stopped(shop.printers[name], "part.gcode", **{"layer": 250, "z_mm": 50.0, "file": "part.gcode", **more})


class TestTheFirmwareResumeDoor:
    def test_with_no_record_the_resume_is_refused_and_nothing_is_sent(self, shop):
        code, said = _refused(_resume("ender-a", 50.0))
        assert code == known_stop.STOP_NOT_KNOWN
        assert said.startswith("Kiln does not know where this print stopped, so it did not move the printer.")
        assert "start the print again" in said and "measure" not in said
        assert shop.sent("ender-a") == []

    def test_the_recorded_height_is_set_and_the_resume_starts_one_layer_up(self, shop):
        _stopped(shop)
        out = _resume("ender-a", 50.0)
        assert out["success"] is True and out["resumed_at_z"] == 50.0 and out["resume_from_layer"] == 251
        assert "G92 Z52.0" in shop.sent("ender-a")
        assert out["stopped_at"] == {
            "layer": 250, "layers": 300, "z_mm": 50.0, "part_height_mm": 60.0, "file": "part.gcode",
            "read_from": "Kiln's own record",
        }
        assert "start the resume from layer 251 of " in out["message"]
        assert "about 50.2 mm: the print may have gone on into layer 251" in out["message"]

    def test_a_believable_wrong_height_is_refused_and_nothing_is_sent(self, shop):
        """The case that drives a nozzle into the part: 60 mm handed in for a
        print Kiln's record has stopping at 50 mm.  The refusal names no
        height to ask again with: a height that far off says the record may
        be of another print."""
        _stopped(shop)
        code, said = _refused(_resume("ender-a", 60.0))
        assert code == known_stop.STOP_DISAGREES
        assert said.startswith(
            "This resume says the print stopped at 60 mm, but Kiln's own record has it stopping at layer 250 of "
        )
        assert "(50 mm), so one of the two is of another print, and Kiln did not move the printer" in said
        assert "Ask again with " not in said
        assert shop.sent("ender-a") == []

    @pytest.mark.parametrize("asked", [48.1, 49.6, 49.8, 50.2, 51.9])
    def test_a_height_a_ruler_gives_sets_the_recorded_height(self, shop, asked):
        """A height read off a ruler, a few tenths off, is the record's."""
        _stopped(shop)
        assert _resume("ender-a", asked)["resumed_at_z"] == 50.0
        assert shop.sent("ender-a").count("G92 Z52.0") == 1

    @pytest.mark.parametrize("asked", [47.9, 52.1, 25.0])
    def test_a_height_further_off_is_refused_and_leaves_the_record_as_it_was(self, shop, asked):
        _stopped(shop)
        assert code_of(_resume("ender-a", asked)) == known_stop.STOP_DISAGREES
        assert shop.records.recorder.last(shop.printers["ender-a"]).sending_at is None
        assert shop.sent("ender-a") == []

    def test_a_record_whose_stop_kiln_did_not_see_is_refused_however_fresh(self, shop):
        """Kiln stopped watching while the printer printed on: the part may be
        far taller than the record, however recent the record is."""
        _stopped(shop, seen=False, age_s=1.0)
        code, said = _refused(_resume("ender-a", 50.0))
        assert code == known_stop.STOP_NOT_KNOWN and "did not see it stop" in said
        assert shop.sent("ender-a") == []

    def test_a_layer_that_disagrees_is_refused_even_with_the_right_height(self, shop):
        _stopped(shop, layers=400)
        code, _said = _refused(_resume("ender-a", 50.0, layer_number=300))
        assert code == known_stop.STOP_DISAGREES and shop.sent("ender-a") == []

    @pytest.mark.parametrize("doing", ["printing", "paused"])
    def test_a_printer_that_still_has_the_print_is_not_reset(self, shop, doing):
        """The stop Kiln saw was the printer going quiet, as a lost connection
        looks; the printer itself says the print is still on it."""
        _stopped(shop)
        shop.states["ender-a"] = doing
        code, said = _refused(_resume("ender-a", 50.0))
        assert code == known_stop.PRINTER_BUSY
        assert said.startswith(f"The printer says it is still {doing}, so it has not lost its place")
        assert shop.sent("ender-a") == []

    def test_a_printer_kiln_cannot_read_is_not_reset(self, shop):
        _stopped(shop)
        shop.states["ender-a"] = "off"
        code, said = _refused(_resume("ender-a", 50.0))
        assert code == "PRINTER_DID_NOT_ANSWER"
        assert said.startswith("Kiln couldn't resume the print: ")
        assert "Kiln could not check that the print has stopped, so it did not move the printer" in said
        assert shop.sent("ender-a") == []

    def test_an_absurd_height_is_refused_with_or_without_a_record(self, shop):
        for z in (1e9, -1e9, float("nan"), 0.0):
            assert _resume("ender-a", z)["success"] is False
        _stopped(shop)
        for z in (1e9, -1e9, float("nan"), 0.0):
            assert _resume("ender-a", z)["success"] is False
        assert shop.sent("ender-a") == []


class TestTheRightPrinter:
    def test_several_printers_and_none_named_is_refused_with_their_names(self, shop):
        _stopped(shop)
        for unnamed in ("", "default"):
            code, said = _refused(_resume(unnamed, 50.0))
            assert code == known_stop.PRINTER_NOT_NAMED
            assert said == (
                "Kiln knows of 3 printers (ender-a, ender-b, mk3) and none was named: name the one this is "
                "for. Kiln did not move any printer."
            )
        assert all(shop.sent(name) == [] for name in shop.printers)

    def test_two_printers_and_none_named_is_refused_too(self, shop):
        shop.registry.unregister("mk3")
        code, said = _refused(_resume("", 50.0))
        assert code == known_stop.PRINTER_NOT_NAMED and "(ender-a, ender-b)" in said

    def test_one_printer_set_up_still_works_unnamed(self, records, monkeypatch):
        _registry, printers = _shop(monkeypatch, ("solo",))
        monkeypatch.setattr(srv, "_get_adapter", lambda: printers["solo"])
        records.stopped(printers["solo"], "part.gcode", layer=250, z_mm=50.0, file="part.gcode")
        with responses.RequestsMock(assert_all_requests_are_fired=False) as wire:
            wire.add(responses.GET, re.compile(r"http://solo\.local/api/printer$"), json={"state": {"flags": _FLAGS["idle"]}})
            wire.add(responses.POST, "http://solo.local/api/printer/command", status=204)
            _back_on_with_no_print(wire, r"http://solo\.local")
            assert _resume("", 50.0)["success"] is True
            reads = [("GET", "/api/printer"), ("GET", "/api/job"), ("GET", "/api/printer"), ("GET", "/api/files/local")]
            assert [(call.request.method, call.request.path_url.split("?")[0]) for call in wire.calls] == [
                *reads, *reads, ("POST", "/api/printer/command"),
            ]

    def test_a_record_of_the_other_printer_of_the_same_model_never_counts(self, shop):
        _stopped(shop, "ender-a")
        code, _said = _refused(_resume("ender-b", 50.0))
        assert code == known_stop.STOP_NOT_KNOWN
        assert shop.sent("ender-b") == [] and shop.sent("ender-a") == []

    def test_the_record_follows_the_machine_through_a_rename(self, shop):
        """The record is the machine's: renamed, ender-a still finds it, and
        no other printer ever does."""
        _stopped(shop, "ender-a")
        ender_a = shop.printers["ender-a"]
        shop.registry.unregister("ender-a")
        shop.registry.register("workshop", ender_a)
        assert _resume("workshop", 50.0)["success"] is True
        assert "G92 Z52.0" in shop.sent("ender-a")
        code, _said = _refused(_resume("ender-b", 50.0))
        assert code == known_stop.STOP_NOT_KNOWN and shop.sent("ender-b") == []

    def test_a_resume_naming_no_print_is_refused(self, shop):
        shop.records.stopped(shop.printers["ender-a"], "part_a.gcode", layer=250, z_mm=50.0, file="part_a.gcode")
        code, _said = _refused(_resume("ender-a", 50.0, file_name="", job_id=""))
        assert code == known_stop.STOP_NOT_KNOWN
        assert _resume("ender-a", 50.0, file_name="part_a.gcode")["success"] is True
        shop.records.recorder.clear(shop.printers["ender-a"])
        shop.records.stopped(shop.printers["ender-a"], "part_a.gcode", layer=250, z_mm=50.0, file="part_a.gcode")
        assert _resume("ender-a", 50.0, file_name="", job_id="part_a.gcode")["success"] is True
        code, _said = _refused(_resume("ender-a", 50.0, file_name="part_b.gcode", job_id="part_b.gcode"))
        assert code == known_stop.STOP_NOT_KNOWN


class TestOnePrinterAtATime:
    """A resume reads and commands a printer: below the fleet plan, Kiln
    works with one printer at a time, and the rule refuses the other one
    before a line is sent.  The fleet plan resumes on either."""

    @pytest.fixture
    def driving_ender_a(self, shop, monkeypatch):
        _stopped(shop, "ender-a")
        shop.records.stopped(shop.printers["ender-b"], "part.gcode", layer=120, z_mm=24.0, file="part.gcode")
        engagement.engage(shop.printers["ender-a"], None, reason="started", label="ender-a")
        # Kiln's print on ender-a is still running, on a Pro plan.
        monkeypatch.setattr(engagement, "_still_engaged", lambda _engaged, **_k: True)
        monkeypatch.setattr(engagement, "_tier_name", lambda: "pro")
        return shop

    def test_pro_resumes_on_the_printer_kiln_is_driving(self, driving_ender_a):
        assert _resume("ender-a", 50.0)["success"] is True
        assert "G92 Z52.0" in driving_ender_a.sent("ender-a")

    def test_pro_is_refused_on_the_other_printer_and_nothing_reaches_it(self, driving_ender_a):
        code, said = _refused(_resume("ender-b", 24.0))
        assert code == "TIER_SINGLE_PRINTER_LIMIT"
        assert said.startswith("Kiln is working with ender-a right now, and with one printer at a time on Kiln Pro.")
        assert driving_ender_a.sent("ender-b") == []

    def test_the_fleet_plan_resumes_on_the_other_printer(self, driving_ender_a, monkeypatch):
        monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: True)
        out = _resume("ender-b", 24.0)
        assert out["success"] is True and "G92 Z26.0" in driving_ender_a.sent("ender-b")

    def test_free_is_told_the_resume_is_kiln_pro(self, driving_ender_a, monkeypatch):
        monkeypatch.setattr("kiln.licensing.check_tier", lambda *_a, **_k: (False, "needs Kiln Pro"))
        monkeypatch.setattr("kiln.account_plan._covers", lambda _required: False)
        out = srv.firmware_resume_print(printer_name="ender-a", **_ARGS, z_height_mm=50.0)
        assert out["success"] is False and out["code"] == "TIER_REQUIRED"
        assert driving_ender_a.sent("ender-a") == []


class TestTheRule:
    point = known_stop.stop_from(
        known_stop.RECORD, layer=250, z_mm=50.0, seen_stop=True, next_z_mm=50.2, layers=300, top_z_mm=60.0,
    )

    @pytest.mark.parametrize("asked", [249, 250, 251, 0, None])
    def test_from_a_record_the_resume_starts_the_layer_after_it(self, asked):
        judged = known_stop.judge_layer(asked, self.point)
        assert not judged.refused and judged.layer == 251 and "layer 251" in judged.note

    @pytest.mark.parametrize("asked", [248, 252, 300, 1])
    def test_a_layer_further_off_is_refused(self, asked):
        assert known_stop.judge_layer(asked, self.point).code == known_stop.STOP_DISAGREES

    def test_from_the_printer_s_own_report_the_resume_starts_at_its_layer(self):
        point = known_stop.printer_stop({"current_layer": 9})
        assert point is not None and point.source == known_stop.PRINTER
        assert [known_stop.judge_layer(asked, point).layer for asked in (8, 9, 10, None)] == [9, 9, 9, 9]
        assert known_stop.judge_layer(30, point).code == known_stop.STOP_DISAGREES
        for unread in ({}, {"current_layer": 0}, {"current_layer": True}, {"current_layer": "9"}):
            assert known_stop.printer_stop(unread) is None

    def test_nothing_read_refuses_every_layer(self):
        for asked in (None, 0, 5, 250):
            assert known_stop.judge_layer(asked, None).code == known_stop.STOP_NOT_KNOWN

    def test_a_record_counts_only_when_kiln_saw_the_print_stop(self):
        unseen = known_stop.stop_from(known_stop.RECORD, layer=250, z_mm=50.0, seen_stop=False)
        assert known_stop.judge_layer(250, unseen).code == known_stop.STOP_NOT_KNOWN
        assert known_stop.judge_height(50.0, unseen).code == known_stop.STOP_NOT_KNOWN
        assert known_stop.judge_height(50.0, self.point).z_mm == 50.0

    def test_a_resume_naming_neither_file_nor_job_reads_no_record(self, shop):
        _stopped(shop)
        adapter = shop.printers["ender-a"]
        assert known_stop.recorded_stop(adapter) is None
        assert known_stop.recorded_stop(adapter, file_name="part.gcode").seen_stop is True
        assert known_stop.recorded_stop(adapter, job="part.gcode") is not None

    def test_no_record_is_read_on_kiln_s_shared_servers(self, shop, monkeypatch):
        _stopped(shop)
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        assert known_stop.recorded_stop(shop.printers["ender-a"], file_name="part.gcode") is None

    def test_one_printer_or_a_named_one_needs_no_list(self):
        assert known_stop.printer_not_named("", ["solo"]) == ""
        assert known_stop.printer_not_named("ender-b", ["ender-a", "ender-b"]) == ""
        assert "(ender-a, ender-b)" in known_stop.printer_not_named("default", ["ender-a", "ender-b"])
        # A printer whose only name is "default" is named by it.
        assert known_stop.printer_not_named("default", ["default", "garage"]) == ""

    def test_only_a_printer_that_says_no_print_is_on_it_is_reset(self):
        idle = PrinterState(connected=True, state=PrinterStatus.IDLE)
        assert known_stop.lost_its_print(idle) is None
        for busy in (PrinterStatus.PRINTING, PrinterStatus.PAUSED, PrinterStatus.BUSY, PrinterStatus.CANCELLING):
            assert known_stop.lost_its_print(PrinterState(connected=True, state=busy)).code == known_stop.PRINTER_BUSY
        for unread in (PrinterStatus.OFFLINE, PrinterStatus.UNKNOWN, PrinterStatus.STALE):
            assert known_stop.lost_its_print(PrinterState(connected=True, state=unread)).code == "PRINTER_DID_NOT_ANSWER"
        assert known_stop.lost_its_print(PrinterState(connected=False, state=PrinterStatus.IDLE)).code == "PRINTER_DID_NOT_ANSWER"
        assert known_stop.lost_its_print(None).code == "PRINTER_DID_NOT_ANSWER"
