"""Filament loaded or unloaded at an idle Bambu is reported beside the job state.

The pushes below replay the field sequence a Bambu A1 with an AMS lite
reported while a person loaded slot A2 from the printer's screen and then
unloaded it: the target slot (``tray_tar``) moved first, the current slot
(``tray_now``) followed, and the nozzle heater had a setting throughout.
Each step is read through the real MQTT message handler, the adapter's
``get_state``, ``printer_status`` at both detail levels, ``ams_status`` and
the several-printer read.  The job state stays idle at every step, and no
progress figure is reported.
"""

from __future__ import annotations

import json
from typing import Any
from unittest import mock
from unittest.mock import patch

import paho.mqtt.client as mqtt
import pytest

from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import PrinterState, PrinterStatus

HOST = "192.0.2.10"
ACCESS_CODE = "12345678"
SERIAL = "03900A000000001"


@pytest.fixture
def adapter(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> BambuAdapter:
    """A Bambu adapter with a mocked-connected MQTT client."""
    monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(tmp_path / "pins.json"))
    a = BambuAdapter(host=HOST, access_code=ACCESS_CODE, serial=SERIAL, timeout=2)
    a._mqtt_connected.set()
    a._connected = True
    a._mqtt_client = mock.MagicMock()
    publish_result = mock.MagicMock()
    publish_result.wait_for_publish = mock.MagicMock()
    publish_result.rc = mqtt.MQTT_ERR_SUCCESS
    a._mqtt_client.publish.return_value = publish_result
    a._confirm_window_s = 0.0
    return a


def _push(adapter: BambuAdapter, **fields: Any) -> None:
    """Feed *fields* in as a real ``push_status`` message."""
    msg = mock.MagicMock()
    msg.payload = json.dumps({"print": {"command": "push_status", **fields}}).encode()
    adapter._on_message(adapter._mqtt_client, None, msg)


def _trays() -> list[dict[str, Any]]:
    return [
        {
            "id": "0",
            "tray": [
                {"id": str(i), "tray_type": "PLA", "tray_color": "FF8000FF"}
                for i in range(4)
            ],
        }
    ]


def _idle_full_report(adapter: BambuAdapter) -> None:
    _push(
        adapter,
        gcode_state="IDLE",
        print_error=0,
        nozzle_temper=27.0,
        nozzle_target_temper=0,
        bed_temper=25.0,
        bed_target_temper=0,
        mc_percent=0,
        ams={
            "ams": _trays(),
            "ams_exist_bits": "1",
            "tray_exist_bits": "f",
            "tray_now": "255",
            "tray_pre": "255",
            "tray_tar": "255",
        },
    )


#: (fields pushed, expected activity kind or None, expected slot)
LOAD_AND_UNLOAD: list[tuple[dict[str, Any], str | None, str | None]] = [
    # Load asked for: target A2, nothing feeding yet, nozzle heating.
    ({"ams": {"tray_tar": "1"}, "nozzle_target_temper": 250, "nozzle_temper": 186.7}, "loading", "A2"),
    ({"nozzle_temper": 206.3}, "loading", "A2"),
    ({"nozzle_temper": 248.6}, "loading", "A2"),
    # The printer now reports A2 feeding: nothing more to say.
    ({"ams": {"tray_now": "1"}, "nozzle_temper": 249.0}, None, None),
    # Unload asked for: target empty, A2 still reported feeding.
    ({"ams": {"tray_tar": "255"}, "nozzle_target_temper": 250}, "unloading", "A2"),
    ({"nozzle_temper": 250.0}, "unloading", "A2"),
    # The current slot clears and the heater setting goes to zero.
    ({"ams": {"tray_now": "255", "tray_pre": "255"}, "nozzle_target_temper": 0}, None, None),
]


def _assert_no_progress(block: dict[str, Any]) -> None:
    activity = block.get("filament_activity") or {}
    for key in ("progress", "percent", "completion", "eta", "seconds_left"):
        assert key not in activity
        assert key not in (activity.get("evidence") or {})


class TestReadThroughTheAdapter:
    def test_each_step_of_the_captured_sequence(self, adapter: BambuAdapter) -> None:
        _idle_full_report(adapter)
        assert adapter.get_state().filament_activity is None
        for fields, kind, slot in LOAD_AND_UNLOAD:
            _push(adapter, **fields)
            state = adapter.get_state()
            assert state.state is PrinterStatus.IDLE
            if kind is None:
                assert state.filament_activity is None, fields
                assert "filament_activity" not in state.to_dict()
                continue
            assert state.filament_activity is not None, fields
            assert state.filament_activity.kind == kind
            assert state.filament_activity.slot == slot
            out = state.to_dict()
            assert out["state"] == "idle"
            assert out["filament_activity"]["kind"] == kind
            assert out["filament_activity"]["evidence"]["nozzle_target_c"] == 250
            assert f"slot {slot}" in out["filament_activity"]["sentence"]
            _assert_no_progress(out)

    def test_loading_never_says_the_filament_arrived(self, adapter: BambuAdapter) -> None:
        _idle_full_report(adapter)
        _push(adapter, **LOAD_AND_UNLOAD[0][0])
        sentence = adapter.get_state().filament_activity.sentence.lower()
        assert "arrived" not in sentence and "reached" not in sentence
        assert "does not yet report" in sentence

    def test_target_alone_moving_to_empty_is_not_done(self, adapter: BambuAdapter) -> None:
        _idle_full_report(adapter)
        for fields, _kind, _slot in LOAD_AND_UNLOAD[:5]:
            _push(adapter, **fields)
        activity = adapter.get_state().filament_activity
        assert activity is not None and activity.kind == "unloading"

    def test_a_cold_idle_machine_with_trays_apart_says_nothing(self, adapter: BambuAdapter) -> None:
        _idle_full_report(adapter)
        _push(adapter, ams={"tray_tar": "255", "tray_now": "1"})
        assert adapter.get_state().filament_activity is None

    def test_a_running_print_is_not_filament_activity(self, adapter: BambuAdapter) -> None:
        _idle_full_report(adapter)
        _push(adapter, gcode_state="RUNNING", ams={"tray_tar": "2"}, nozzle_target_temper=220)
        state = adapter.get_state()
        assert state.state is PrinterStatus.PRINTING
        assert state.filament_activity is None

    def test_an_old_feeder_reading_is_not_reported(self, adapter: BambuAdapter) -> None:
        _idle_full_report(adapter)
        _push(adapter, **LOAD_AND_UNLOAD[0][0])
        with adapter._state_lock:
            adapter._field_seen_at["ams"] -= 10_000
        assert adapter.get_state().filament_activity is None

    def test_a_stale_headline_drops_the_activity(self) -> None:
        from kiln.printers.base import FilamentActivity

        state = PrinterState(
            connected=True,
            state=PrinterStatus.IDLE,
            state_age_seconds=900.0,
            state_stale_after_seconds=60.0,
            filament_activity=FilamentActivity(
                kind="loading", slot="A2", source="test", evidence={}
            ),
        )
        assert state.state is PrinterStatus.STALE
        assert state.filament_activity is None


class TestEveryDoor:
    def test_printer_status_full_and_lite(self, adapter: BambuAdapter) -> None:
        from kiln import server

        _idle_full_report(adapter)
        for fields, kind, slot in LOAD_AND_UNLOAD:
            _push(adapter, **fields)
            for detail in ("full", "lite"):
                with patch("kiln.server._get_adapter", return_value=adapter):
                    out = server.printer_status(detail=detail)
                assert out["success"] is True
                printer = out["printer"]
                assert printer["state"] == "idle"
                if kind is None:
                    assert "filament_activity" not in printer
                else:
                    assert printer["filament_activity"]["kind"] == kind
                    assert printer["filament_activity"]["slot"] == slot
                _assert_no_progress(printer)

    def test_ams_status(self, adapter: BambuAdapter) -> None:
        from kiln import server

        _idle_full_report(adapter)
        _push(adapter, **LOAD_AND_UNLOAD[0][0])
        with patch("kiln.server._get_adapter", return_value=adapter):
            out = server.ams_status()
        assert out["filament_activity"]["kind"] == "loading"
        assert out["filament_activity"]["slot"] == "A2"
        assert out["tray_tar"] == "1"

    def test_several_printer_row(self, adapter: BambuAdapter) -> None:
        from kiln.registry import PrinterRegistry

        _idle_full_report(adapter)
        _push(adapter, **LOAD_AND_UNLOAD[0][0])
        registry = PrinterRegistry()
        registry.register("a1", adapter)
        rows = registry.get_fleet_status()
        assert rows[0]["state"] == "idle"
        assert rows[0]["filament_activity"]["kind"] == "loading"
