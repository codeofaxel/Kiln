"""The AMS dryer door runs beside the printer; a start is checked first.

A dryer door that exists only where kiln-pro is installed, and that Kiln's
servers refuse (it needs the printer), is one no customer can run at any
tier.  So the door is public Kiln's: a STOP sends the one fixed payload the
emergency stop sends,
offline included; a START is checked against the unit's own limits, in
kiln-pro, before it is sent -- in-process where kiln-pro is installed,
through the served ``ams_drying_command`` everywhere else -- and a start
that cannot be checked is not sent.  Pinned here against a stand-in for the
servers; the real check at every tier is pinned on the kiln-pro side
(``tests/test_ams_control_tool.py``).
"""

from __future__ import annotations

import builtins
from typing import Any

import pytest

import kiln.server as srv
from kiln import served_answer as sa
from kiln.plugins import ams_drying_tools as door


class BambuAdapter:
    """A Bambu with an AMS 2 Pro on unit 0, recording what it is sent.

    ``after_start`` is what the unit reports about drying once a start was
    sent (nothing, by default)."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []
        self._printer_model = "bambu_h2d"
        self.after_start: dict[str, Any] = {}
        self.reads = 0

    def get_ams_status(self) -> dict[str, Any]:
        self.reads += 1
        unit = {"unit_id": 0, "module_name": "n3f/0"}
        if any(params and params.get("mode") == 1 for _, params in self.sent):
            unit.update(self.after_start)
        return {"units": [unit]}

    def publish_print_command(self, command: str, params: Any = None) -> Any:
        self.sent.append((command, params))
        return True


class PrusaLinkAdapter:
    def send_gcode(self, commands: Any) -> bool:
        return True


class _Servers:
    """Kiln's servers, answering as scripted: ``start_ruling`` for a start,
    ``after`` for the ask after one (a stand-in, never the real judgment)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.offline = False
        self.signed_out = False
        self.offline_after_start = False
        self.start_ruling: dict[str, Any] | None = None
        self.after: dict[str, Any] = {"success": True, "drying": None, "message": "Couldn't tell."}

    def __call__(self, tool_name: str, _timeout: float | None = None, _asked_by_user: bool = True, **kw: Any):
        self.calls.append((tool_name, dict(kw)))
        if self.offline or (self.offline_after_start and "unit_reading" in kw):
            return {"status": "error", "success": False, "code": "SERVER_UNREACHABLE", "error": "x", "why": "offline"}
        if self.signed_out:
            return {"status": "error", "code": "KILN_ACCOUNT_NOT_PAIRED", "error": "sign in", "why": "signed_out"}
        assert tool_name == "ams_drying_command"
        if "unit_reading" in kw:
            return dict(self.after)
        if self.start_ruling is not None:
            return dict(self.start_ruling)
        if kw.get("temp_c", 0) > 65 and kw.get("module_name") == "n3f/0":
            return {"success": False, "code": "INVALID_DRYING_COMMAND",
                    "error": "temp_c 70 C exceeds the AMS 2 Pro drying ceiling of 65 C."}
        return {"success": True, "unit_type": "AMS 2 Pro", "command": {
            "ams_id": kw["ams_id"], "mode": 1, "duration": kw["duration_min"], "temp": kw["temp_c"],
            "cooling_temp": kw["cooling_temp_c"],
        }}


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    """A start reads the unit once here, not for the real wait."""
    monkeypatch.setattr(door, "READ_BACK_WAIT_S", 0.0)


@pytest.fixture
def printer(monkeypatch) -> BambuAdapter:
    adapter = BambuAdapter()
    monkeypatch.setattr(srv, "_check_auth", lambda *a, **k: None)
    monkeypatch.setattr(srv, "_resolve_control_target", lambda name: (adapter, name or "default"))
    return adapter


@pytest.fixture
def servers(monkeypatch) -> _Servers:
    """A plain install: kiln-pro unimportable, the served door answered here."""
    real_import = builtins.__import__

    def _no_pro(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "kiln_pro" or name.startswith("kiln_pro."):
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    fake = _Servers()
    monkeypatch.setattr(builtins, "__import__", _no_pro)
    monkeypatch.setattr(srv, "_pro_api_call", fake)
    return fake


START = {"ams_id": 0, "mode": 1, "duration_min": 480, "temp_c": 60, "cooling_temp_c": 50}


class TestAStart:
    def test_the_checked_command_is_what_the_printer_is_sent(self, printer, servers):
        out = door.ams_filament_drying(**START)
        assert out["status"] == "success" and out["action"] == "start" and out["outcome"] == "accepted"
        assert out["confirmed"] is False, "the AMS reports no drying state Kiln can read back"
        assert printer.sent == [("ams_filament_drying", {"ams_id": 0, "mode": 1, "duration": 480, "temp": 60, "cooling_temp": 50})]
        assert servers.calls[0][1]["module_name"] == "n3f/0", "the unit's own report sets its ceiling"

    def test_a_start_over_the_units_ceiling_is_never_sent(self, printer, servers):
        out = door.ams_filament_drying(**{**START, "temp_c": 70})
        assert out["code"] == "INVALID_DRYING_COMMAND" and "65 C" in out["error"]
        assert printer.sent == []

    @pytest.mark.parametrize("cause, words", [("offline", "this computer is offline"), ("signed_out", "Kiln is signed out")])
    def test_a_start_that_cannot_be_checked_is_not_sent_and_says_why(self, printer, servers, cause, words):
        setattr(servers, cause, True)
        out = door.ams_filament_drying(**START)
        assert out["code"] == "DRYING_CHECK_UNAVAILABLE" and out["why"] == cause
        assert f"Kiln can't check this drying start right now because {words}" in out["error"]
        assert "started nothing and the dryer is as it was" in out["error"]
        assert printer.sent == []

    def test_the_advisor_is_named_once(self, printer, servers):
        first = door.ams_filament_drying(**START)
        second = door.ams_filament_drying(**START)
        assert "drying_advisor" in first["pro_tip"] and "pro_tip" not in second


class TestThePrinterModel:
    def test_the_printers_model_goes_with_the_start(self, printer, servers):
        printer._printer_model = "bambu_p1s"
        door.ams_filament_drying(**START)
        assert servers.calls[0][1]["printer_model"] == "bambu_p1s"

    def test_a_printer_the_servers_rule_out_is_never_sent_a_start(self, printer, servers):
        servers.start_ruling = {"success": False, "code": "UNSUPPORTED_PRINTER", "retryable": False,
                                "error": "Kiln can't start the AMS dryer on this printer. Use its own screen."}
        out = door.ams_filament_drying(**START)
        assert out["success"] is False and out["code"] == "UNSUPPORTED_PRINTER"
        assert out["error"] == servers.start_ruling["error"], "the servers' own sentence, as it is"
        assert printer.sent == [] and len(servers.calls) == 1


class TestAfterAStart:
    def test_the_units_own_report_is_what_is_asked_about(self, printer, servers):
        printer.after_start = {"dry_time": 470, "humidity_raw": 31, "dry_setting": {"t": 60}, "tray_now": "1"}
        door.ams_filament_drying(**START)
        name, asked = servers.calls[1]
        assert name == "ams_drying_command"
        assert asked == {"ams_id": 0, "mode": 1,
                         "unit_reading": {"dry_time": 470, "humidity_raw": 31, "dry_setting": {"t": 60}}}

    def test_a_unit_reporting_nothing_is_still_asked_about(self, printer, servers):
        door.ams_filament_drying(**START)
        assert servers.calls[1][1]["unit_reading"] == {}

    def test_drying_is_said_as_confirmed(self, printer, servers):
        servers.after = {"success": True, "drying": True, "minutes_left": 470, "message": "AMS unit 0 is drying."}
        out = door.ams_filament_drying(**START)
        assert out["success"] is True and out["drying"] is True
        assert out["confirmed"] is True and out["outcome"] == "confirmed"
        assert out["message"] == "AMS unit 0 is drying."

    def test_not_drying_is_said_as_the_refusal_it_is(self, printer, servers):
        servers.after = {"success": False, "status": "error", "code": "DRYING_NOT_STARTED", "drying": False,
                         "error": "The unit is not drying. Start it from the printer's own screen.", "retryable": False}
        out = door.ams_filament_drying(**START)
        assert out["success"] is False and out["status"] == "error" and out["code"] == "DRYING_NOT_STARTED"
        assert out["drying"] is False and out["error"] == servers.after["error"] and "message" not in out
        assert len(printer.sent) == 1, "the command itself went out"

    def test_cannot_tell_is_said_as_sent_and_unconfirmed(self, printer, servers):
        out = door.ams_filament_drying(**START)
        assert out["success"] is True and out["drying"] is None and out["confirmed"] is False
        assert out["message"] == "Couldn't tell."

    def test_a_miss_after_the_start_never_turns_it_into_a_failure(self, printer, servers):
        servers.offline_after_start = True
        out = door.ams_filament_drying(**START)
        assert out["success"] is True and out["status"] == "success" and out["drying"] is None
        assert out["why"] == "offline" and len(printer.sent) == 1
        assert out["message"].startswith(
            "AMS unit 0: start-drying command sent. Kiln can't confirm that the dryer started right now "
            "(this computer is offline)"
        )
        assert out["message"].endswith("Check the printer's screen to see that the unit is drying.")

    def test_a_stop_is_not_read_back(self, printer, servers):
        out = door.ams_filament_drying(ams_id=0, mode=0)
        assert "drying" not in out and servers.calls == []

    def test_the_wait_ends_once_the_unit_reports_a_cycle(self, printer, servers, monkeypatch):
        clock = {"now": 0.0}
        monkeypatch.setattr(door, "READ_BACK_WAIT_S", 20.0)
        monkeypatch.setattr(door.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(door.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))
        printer.after_start = {"dry_time": 470}
        door.ams_filament_drying(**START)
        assert clock["now"] == 0.0, "a unit already drying is not waited on"

    def test_the_wait_is_bounded_when_the_unit_reports_nothing(self, printer, servers, monkeypatch):
        clock = {"now": 0.0}
        monkeypatch.setattr(door, "READ_BACK_WAIT_S", 20.0)
        monkeypatch.setattr(door.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(door.time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s))
        door.ams_filament_drying(**START)
        assert clock["now"] == 20.0 and servers.calls[1][1]["unit_reading"] == {}

    def test_what_the_unit_reported_leaves_this_computer_scrubbed(self):
        sent = srv._guarded_for_the_wire(
            {"ams_id": 0, "unit_reading": {"dry_time": 5, "host": "10.0.0.5", "serial": "01P00A000000001"}},
            asked_by_user=True,
        )
        assert sent["unit_reading"]["dry_time"] == 5 and "host" not in sent["unit_reading"]
        assert sent["unit_reading"]["serial"] != "01P00A000000001"


class TestAStop:
    def test_a_stop_goes_out_offline_and_asks_nothing(self, printer, servers):
        servers.offline = True
        out = door.ams_filament_drying(ams_id=0, mode=0)
        assert out["status"] == "success" and out["action"] == "stop"
        assert printer.sent == [("ams_filament_drying", {"ams_id": 0, "mode": 0, "duration": 0})]
        assert servers.calls == []

    def test_the_stop_is_the_emergency_stops_own_payload(self, printer, servers):
        from kiln.emergency import EmergencyCoordinator

        door.ams_filament_drying(ams_id=1, mode=0)
        assert printer.sent == [("ams_filament_drying", EmergencyCoordinator._build_ams_stop_command(1))]


class TestTheDoor:
    def test_another_maker_is_told_plainly(self, monkeypatch, servers):
        monkeypatch.setattr(srv, "_check_auth", lambda *a, **k: None)
        monkeypatch.setattr(srv, "_resolve_control_target", lambda name: (PrusaLinkAdapter(), "mk4"))
        out = door.ams_filament_drying(**START)
        assert out["error"]["code"] == "UNSUPPORTED_PRINTER"

    def test_a_mode_that_is_neither_is_refused(self, printer, servers):
        assert door.ams_filament_drying(ams_id=0, mode=3)["error"]["code"] == "INVALID_DRYING_COMMAND"

    def test_classified_as_a_command_to_confirm(self):
        import json
        from pathlib import Path

        data = json.loads((Path(door.__file__).parent.parent / "data" / "tool_safety.json").read_text())
        assert data["classifications"]["ams_filament_drying"] == {"level": "confirm", "physical_effect": True}

    @pytest.mark.parametrize("cause", sa.CAUSES)
    def test_the_miss_reads_in_the_shared_shape(self, cause):
        from kiln import _pro_ams_bridge

        text = _pro_ams_bridge._miss(sa.Miss(cause, "X_CODE", "The servers said no." if cause == "refused" else ""))["error"]
        assert "Kiln can't" in text and "right now because" in text and ", so it" in text
        assert "X_CODE" not in text and text.endswith(".")
