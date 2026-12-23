"""A one-color print starts from the slot it is loaded in, on a printer with a tool rack.

The reports here are two status reports of a printer with a tool rack and its
own AMS, trimmed, with made-up identifiers: filament loaded in slot 1 with no
tool on the head (``tests/data/bambu_tool_rack_loaded_report.json``), and the
same printer printing from that slot
(``tests/data/bambu_tool_rack_printing_report.json``).  :data:`PRINTERS_OWN_START`
is the start such a printer takes for a print from slot 1.

Covered: what ``ams_status`` says of the unit, its slots and what feeds; the
start the ``start_print`` tool sends after ``upload_file``; the refusals in
words; and the start message of printers with other filament units, which
stays as it was.

The file port is a real TLS server on loopback
(``tests/_loopback_bambu_file_port.py``).
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import socket
import ssl
import zipfile
from pathlib import Path
from typing import Any
from unittest import mock

import paho.mqtt.client as mqtt
import pytest

from kiln import ams_routing, bambu_trays, server
from kiln.multi_material import from_bambu_ams
from kiln.printers import bambu_3mf
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import PrinterError
from tests._loopback_bambu_file_port import SERVER_TIMEOUT_S, PrinterFilePort
from tests._loopback_bambu_ftps import server_tls_context

_DATA = Path(__file__).parent / "data"
_LOADED = json.loads((_DATA / "bambu_tool_rack_loaded_report.json").read_text())
_PRINTING = json.loads((_DATA / "bambu_tool_rack_printing_report.json").read_text())

#: A made-up serial with the P3C's prefix.
SERIAL = "33100A000000001"
CODE = "12345678"
NAME = "tag.gcode.3mf"
#: "No storage stick in", so a job goes into internal storage.
NO_STICK = {"sdcard": False}

#: The fields of the printer's own start message, for slot 1, that say where the filament comes from.
PRINTERS_OWN_START = {
    "ams_mapping": [132],
    "ams_mapping2": [{"ams_id": 33, "slot_id": 0}],
    "nozzle_offset_cali": 2,
}


@pytest.fixture(scope="module")
def tls(tmp_path_factory: pytest.TempPathFactory) -> ssl.SSLContext:
    return server_tls_context(tmp_path_factory.mktemp("printer_cert"))


@pytest.fixture
def port(tls: ssl.SSLContext):
    file_port = PrinterFilePort(tls, access_code=CODE)
    file_port.start()
    real = socket.create_connection

    def _connect(address: tuple[str, int], *args: Any, **kw: Any) -> socket.socket:
        if address[1] == 6000:
            return real(("127.0.0.1", file_port.port), *args, **kw)
        return real(address, *args, **kw)

    with mock.patch.object(socket, "create_connection", _connect):
        yield file_port
    file_port.close()
    file_port.join(SERVER_TIMEOUT_S)


@pytest.fixture(autouse=True)
def _own_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(tmp_path / "pins.json"))
    monkeypatch.delenv("KILN_BAMBU_TLS_MODE", raising=False)
    monkeypatch.delenv("KILN_BAMBU_TLS_FINGERPRINT", raising=False)
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    with mock.patch.object(server, "_check_rate_limit", return_value=None):
        yield


def _plate(path: Path, colors: list[str] | None = None) -> Path:
    """A sliced plate archive the upload door accepts."""
    from PIL import Image

    def png(w: int, h: int) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (w, h), (40, 120, 200)).save(buf, format="PNG")
        return buf.getvalue()

    colors = colors or ["#F99963"]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("Metadata/plate_1.gcode", "; sliced\nG28\n")
        zf.writestr(
            "Metadata/plate_1.json",
            json.dumps({"filament_colors": colors, "filament_ids": list(range(len(colors))), "version": 2}),
        )
        for slot, (w, h) in bambu_3mf._BAMBU_THUMBNAIL_SPECS.items():
            zf.writestr(slot, png(w, h))
        zf.writestr("Metadata/plate_no_light_1.png", png(512, 512))
    assert bambu_3mf.bambu_archive_problems(path) == []
    return path


@pytest.fixture
def plate(tmp_path: Path) -> Path:
    return _plate(tmp_path / NAME)


def _adapter(report: dict[str, Any], *, serial: str = SERIAL, model: str | None = "bambu_p3c") -> BambuAdapter:
    """An adapter holding *report*, whose MQTT is a recorder and whose file server refuses."""
    adapter = BambuAdapter(host="127.0.0.1", access_code=CODE, serial=serial, timeout=3, printer_model=model)

    def _ftp() -> Any:
        raise PrinterError("the file server was asked")

    adapter._ftp_connect = _ftp  # type: ignore[method-assign]
    adapter._mqtt_connected.set()
    adapter._connected = True
    adapter._mqtt_client = mock.MagicMock()
    adapter._mqtt_client.publish.return_value = mock.MagicMock(rc=mqtt.MQTT_ERR_SUCCESS)
    adapter._confirm_window_s = 0.0
    adapter._SLOTS_TAKEN_WAIT_S = 0.0
    adapter._fw_modules_requested = True
    adapter._last_status = copy.deepcopy(report)
    adapter._last_state_time = float("inf")
    adapter._wait_for_print_start = lambda **_kw: ("running", None)  # type: ignore[method-assign]
    return adapter


def _rack(report: dict[str, Any] = _LOADED) -> BambuAdapter:
    return _adapter({**copy.deepcopy(report), **NO_STICK})


def _starts(adapter: BambuAdapter) -> list[dict[str, Any]]:
    published = [json.loads(c.args[1]).get("print", {}) for c in adapter._mqtt_client.publish.call_args_list]
    return [p for p in published if p.get("command") in ("project_file", "gcode_file")]


class _Tools:
    """The registered tools, pointed at one adapter."""

    def __init__(self, adapter: BambuAdapter) -> None:
        self.adapter = adapter
        registry = mock.MagicMock()
        registry.count = 1
        registry.list_names.return_value = ["p3c"]
        self._patches = [
            mock.patch.object(server, "_get_adapter", return_value=adapter),
            mock.patch.object(server, "_resolve_adapter", return_value=adapter),
            mock.patch.object(server, "_get_registry", return_value=registry),
            mock.patch.dict("os.environ", {"KILN_SKIP_PREFLIGHT": "1"}),
        ]

    def __enter__(self) -> _Tools:
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        for patch in reversed(self._patches):
            patch.stop()


def _said(result: dict[str, Any]) -> str:
    return json.dumps(result)


# ---------------------------------------------------------------------------
# What the report says
# ---------------------------------------------------------------------------


class TestWhatTheUnitHolds:
    def test_the_tool_names_the_unit_its_slots_and_each_slots_tray_id(self) -> None:
        with _Tools(_rack()):
            status = server.ams_status()
        assert status["success"], status
        [unit] = status["ams"]["units"] if "ams" in status else status["units"]
        assert unit["kind"] == "ams_3p" and unit["name"] == "AMS 3P"
        assert [(t["slot"], t["tray_id"], t["name"]) for t in unit["trays"]] == [
            (str(k), 132 + k, str(k + 1)) for k in range(7)
        ]
        first = unit["trays"][0]
        assert first["tray_type"] == "PLA" and first["tray_color"] == "F99963FF"
        assert first["loaded_in_tool"] is True
        assert unit["trays"][1]["loaded_in_tool"] is False

    def test_nothing_feeds_while_no_tool_is_on_the_head(self) -> None:
        reading = _rack().get_ams_status()
        assert reading["tray_now"] == "255"
        assert reading["feeding"] is None

    def test_a_print_from_slot_1_is_fed_from_slot_1(self) -> None:
        reading = _rack(_PRINTING).get_ams_status()
        assert reading["feeding"] == {
            "tray_id": 132, "unit": 33, "slot": 0, "name": "1", "source": "extruder",
        }
        status = from_bambu_ams(reading, printer_model="bambu_p3c")
        assert status.feeding == (33, 0)

    def test_the_loaded_slot_is_a_tray_a_start_can_plan_with(self) -> None:
        [tray] = ams_routing.loaded_trays(_rack().get_ams_status())
        assert (tray.tray_id, tray.unit, tray.slot, tray.where) == (132, 33, 0, "slot 1")
        assert ams_routing.empty_slots(_rack().get_ams_status()) == ["2", "3", "4", "5", "6", "7"]

    def test_a_tray_id_is_read_against_the_printers_own_reading(self) -> None:
        reading = _rack().get_ams_status()
        assert bambu_trays.describe_tray_id(132, reading=reading) == "tray 132 (slot 1)"
        assert bambu_trays.read_tray_id(0, reading=reading) is None
        # With no reading the number alone is read as before.
        assert bambu_trays.describe_tray_id(132) == "tray 132 (slot HT-E)"

    def test_a_unit_of_a_kind_kiln_does_not_know_is_listed_and_named_as_that(self) -> None:
        report = copy.deepcopy(_LOADED)
        report["ams"]["ams"][0]["info"] = "140001008"
        reading = _rack(report).get_ams_status()
        [unit] = reading["units"]
        assert unit["kind"] == "unknown" and "name" not in unit
        assert len(unit["trays"]) == 7
        assert unit["trays"][0]["name"] == "1 of unit 33" and "tray_id" not in unit["trays"][0]
        assert unit["trays"][0]["tray_type"] == "PLA"
        assert ams_routing.loaded_trays(reading) == []


# ---------------------------------------------------------------------------
# The start
# ---------------------------------------------------------------------------


class TestTheStartNamesTheLoadedSlot:
    def test_the_start_tool_sends_the_printers_own_slot_fields(self, port, plate: Path) -> None:
        adapter = _rack()
        with _Tools(adapter):
            sent = server.upload_file(str(plate))
            assert sent["success"], sent
            assert port.files == {NAME: plate.read_bytes()}
            started = server.start_print(str(plate))
        assert started["success"], started
        [command] = _starts(adapter)
        assert command["command"] == "project_file"
        assert command["use_ams"] is True
        assert {key: command[key] for key in PRINTERS_OWN_START} == PRINTERS_OWN_START
        assert command["param"] == "Metadata/plate_1.gcode"
        assert command["url"] == f"brtc://emmc/{NAME}" and command["file"] == NAME
        assert command["md5"] == hashlib.md5(plate.read_bytes()).hexdigest()

    def test_a_tray_the_caller_names_is_the_tray_sent(self, port, plate: Path) -> None:
        adapter = _rack()
        with _Tools(adapter):
            assert server.upload_file(str(plate))["success"]
            started = server.start_print(str(plate), use_ams="true", ams_mapping=[132])
        assert started["success"], started
        [command] = _starts(adapter)
        assert {key: command[key] for key in PRINTERS_OWN_START} == PRINTERS_OWN_START

    def test_the_routing_every_one_step_door_asks_names_the_loaded_slot(self, plate: Path) -> None:
        """``slice_and_print``, ``run_quick_print`` and ``run_reslice_and_print`` ask this one helper."""
        decision = server._resolve_use_ams("auto", None, _rack(), file_path=str(plate))
        assert decision["use_ams"] is True and not decision.get("blocked"), decision
        assert decision["ams_mapping"] == [132]
        assert decision["selection"]["name"] == "1" and decision["selection"]["slot"] == 132

    def test_the_adapters_own_start_picks_the_loaded_slot(self, port, plate: Path) -> None:
        adapter = _rack()
        assert adapter.upload_file(str(plate)).success
        assert adapter.start_print(NAME, local_file_path=str(plate)).success
        [command] = _starts(adapter)
        assert command["use_ams"] is True
        assert {key: command[key] for key in PRINTERS_OWN_START} == PRINTERS_OWN_START



class TestRefusalsSayWhy:
    def test_a_tray_the_printer_does_not_list_is_named_with_the_slots_it_does(self, port, plate: Path) -> None:
        adapter = _rack()
        assert adapter.upload_file(str(plate)).success
        result = adapter.start_print(NAME, local_file_path=str(plate), use_ams=True, ams_mapping=[0])
        assert not result.success and result.refused_before_send
        assert _starts(adapter) == []
        assert "names tray 0" in result.message and "tray 132 (slot 1)" in result.message

    def test_a_print_in_more_than_one_filament_is_not_started(self, port, tmp_path: Path) -> None:
        two = _plate(tmp_path / NAME, colors=["#F99963", "#000000"])
        adapter = _rack()
        with _Tools(adapter):
            assert server.upload_file(str(two))["success"]
            by_tool = server.start_print(str(two))
        assert not by_tool.get("success"), by_tool
        for asked in ({}, {"use_ams": True, "ams_mapping": [132, 133]}, {"use_ams": True, "ams_mapping": [132]}):
            by_adapter = adapter.start_print(NAME, local_file_path=str(two), **asked)
            assert not by_adapter.success and by_adapter.refused_before_send, asked
            assert "prints in several colors, and Kiln could not read which ones" in by_adapter.message, asked
        assert _starts(adapter) == []

    def test_filament_in_a_unit_of_unknown_kind_is_not_started_on_a_guess(self, port, plate: Path) -> None:
        report = copy.deepcopy(_LOADED)
        report["ams"]["ams"][0]["info"] = "140001008"
        adapter = _rack(report)
        assert adapter.upload_file(str(plate)).success
        result = adapter.start_print(NAME, local_file_path=str(plate))
        assert not result.success and result.refused_before_send
        assert "a kind Kiln does not know" in result.message
        assert _starts(adapter) == []


# ---------------------------------------------------------------------------
# Every other filament unit: the start message is as it was
# ---------------------------------------------------------------------------


def _tray(slot: int, material: str = "", color: str = "00000000") -> dict[str, Any]:
    return {"id": str(slot), "tray_type": material, "tray_color": color, "remain": 80, "tag_uid": "0" * 16}


def _unit(unit_id: int, trays: list[dict[str, Any]], info: str = "1001") -> dict[str, Any]:
    return {"id": str(unit_id), "info": info, "humidity": "3", "temp": "25.0", "tray": trays}


_FOUR = [_tray(0), _tray(1, "PLA", "F99963FF"), _tray(2, "PETG", "000000FF"), _tray(3)]

#: ``(serial, model, report, the mapping a default start sends)``.
OTHER_PRINTERS = {
    "a1": (
        "03900A000000001", "bambu_a1",
        {"gcode_state": "IDLE", "ams": {"ams": [_unit(0, _FOUR, "2002")], "tray_now": "255"}},
        [1],
    ),
    "p1s": (
        "01P00A000000001", "bambu_p1s",
        {"gcode_state": "IDLE", "ams": {"ams": [_unit(0, _FOUR), _unit(1, [_tray(0, "PLA", "FFFFFFFF")])], "tray_now": "255"}},
        [1],
    ),
    "x1c": (
        "00M00A000000001", "bambu_x1c",
        {"gcode_state": "IDLE", "ams": {"ams": [_unit(1, [_tray(k, "ABS", "112233FF") for k in range(4)])], "tray_now": "5"}},
        [4],
    ),
    "h2d": (
        "09400A000000001", "bambu_h2d",
        {
            "gcode_state": "IDLE",
            "ams": {"ams": [_unit(128, [_tray(0, "PA", "333333FF")], "2104"), _unit(0, _FOUR, "1003")], "tray_now": "255"},
            "device": {
                "extruder": {"state": 2, "info": [{"id": 0, "snow": 0xFEFF}, {"id": 1, "snow": 0xFFFF}]},
                "nozzle": {"info": [{"id": 0, "diameter": 0.4}, {"id": 1, "diameter": 0.4}]},
            },
        },
        [1],  # the orange PLA the file names, not the nylon its other unit reports first
    ),
}


class TestOtherPrintersStartAsBefore:
    @pytest.mark.parametrize("which", sorted(OTHER_PRINTERS))
    def test_the_whole_start_message(self, which: str, plate: Path) -> None:
        serial, model, report, mapping = OTHER_PRINTERS[which]
        adapter = _adapter(report, serial=serial, model=model)
        result = adapter.start_print(NAME, local_file_path=str(plate))
        assert result.success, result.message
        [command] = _starts(adapter)
        sequence_id = command.pop("sequence_id")
        assert str(sequence_id).isdigit()
        assert command == {
            "command": "project_file",
            "param": "Metadata/plate_1.gcode",
            "subtask_name": "tag.gcode",
            "file": "",
            "url": command["url"],
            "md5": hashlib.md5(plate.read_bytes()).hexdigest(),
            "bed_type": "auto",
            "timelapse": False,
            "bed_leveling": True,
            "flow_cali": False,
            "vibration_cali": False,
            "layer_inspect": False,
            "use_ams": True,
            "ams_mapping": mapping,
            "profile_id": "0",
            "project_id": "0",
            "subtask_id": "0",
            "task_id": "0",
        }
        assert list(command) == [
            "command", "param", "subtask_name", "file", "url", "md5", "bed_type", "timelapse", "bed_leveling",
            "flow_cali", "vibration_cali", "layer_inspect", "use_ams", "ams_mapping", "profile_id", "project_id",
            "subtask_id", "task_id",
        ]

    @pytest.mark.parametrize("which", sorted(OTHER_PRINTERS))
    def test_a_named_tray_and_the_slots_read_the_same(self, which: str, plate: Path) -> None:
        serial, model, report, _mapping = OTHER_PRINTERS[which]
        adapter = _adapter(report, serial=serial, model=model)
        reading = adapter.get_ams_status()
        assert all("kind" not in unit for unit in reading["units"])
        for unit in reading["units"]:
            for tray in unit["trays"]:
                assert tray["tray_id"] == bambu_trays.tray_id(int(unit["unit_id"]), int(tray["slot"]))
                assert tray["name"] == bambu_trays.tray_name(int(unit["unit_id"]), int(tray["slot"]))
                assert "loaded_in_tool" not in tray
        assert adapter.start_print(NAME, local_file_path=str(plate), use_ams=True, ams_mapping=[2]).success
        [command] = _starts(adapter)
        assert command["ams_mapping"] == [2] and "ams_mapping2" not in command and "nozzle_offset_cali" not in command


# ---------------------------------------------------------------------------
# Only the slot proven on the printer is named; every refusal says what works
# ---------------------------------------------------------------------------


def _loaded_in(slot: int) -> dict[str, Any]:
    """The loaded report with the spool moved from slot 1 to *slot* (counted from 0)."""
    report = copy.deepcopy(_LOADED)
    trays = report["ams"]["ams"][0]["tray"]
    first, other = dict(trays[0]), dict(trays[slot])
    trays[slot] = {**first, "id": other["id"]}
    trays[0] = {**other, "id": first["id"]}
    return report


class TestOnlyTheProvenSlotIsNamed:
    @pytest.mark.parametrize("slot", [1, 2, 3, 4])
    def test_a_spool_in_a_proven_slot_is_started_on_its_tray_id(self, port, plate: Path, slot: int) -> None:
        adapter = _rack(_loaded_in(slot))
        assert adapter.upload_file(str(plate)).success
        result = adapter.start_print(NAME, local_file_path=str(plate))
        assert not result.refused_before_send, result.message
        (start,) = _starts(adapter)
        assert start["ams_mapping"] == [132 + slot]
        assert start["ams_mapping2"] == [{"ams_id": 33, "slot_id": slot}]

    @pytest.mark.parametrize("slot", [5, 6])
    def test_a_spool_in_another_slot_is_not_started_on_its_tray_id(self, port, plate: Path, slot: int) -> None:
        adapter = _rack(_loaded_in(slot))
        assert adapter.upload_file(str(plate)).success
        result = adapter.start_print(NAME, local_file_path=str(plate))
        assert not result.success and result.refused_before_send
        assert f"slot {slot + 1}" in result.message and "only proven slots 1 to 5" in result.message
        assert "Move the spool to one of those slots" in result.message and "own screen" in result.message
        assert _starts(adapter) == []

    def test_a_tray_the_caller_names_in_another_slot_is_refused_the_same_way(self, port, plate: Path) -> None:
        adapter = _rack(_loaded_in(5))
        assert adapter.upload_file(str(plate)).success
        result = adapter.start_print(NAME, local_file_path=str(plate), use_ams=True, ams_mapping=[137])
        assert not result.success and "only proven slots 1 to 5" in result.message
        assert _starts(adapter) == []

    def test_the_proven_slots_are_held_in_one_place(self) -> None:
        assert bambu_trays.TOOL_BOXES[bambu_trays.KIND_AMS_3P].prints_from == frozenset(range(5))


class TestRefusalsSayWhatWorks:
    def test_a_file_whose_plate_record_cannot_be_read_is_not_said_to_be_missing(self, port, tmp_path: Path) -> None:
        bare = tmp_path / NAME
        with zipfile.ZipFile(bare, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", "; sliced\nG28\n")
        adapter = _rack()
        result = adapter.start_print(NAME, local_file_path=str(bare), use_ams=True)
        assert not result.success and result.refused_before_send
        assert "record could not be read" in result.message
        assert "no copy of the file" not in result.message

    def _unknown_kind(self) -> BambuAdapter:
        report = copy.deepcopy(_LOADED)
        report["ams"]["ams"][0]["info"] = "140001008"
        return _rack(report)

    def test_on_a_unit_of_unknown_kind_no_door_is_offered_that_is_shut(self, port, plate: Path, tmp_path: Path) -> None:
        adapter = self._unknown_kind()
        assert adapter.upload_file(str(plate)).success
        named = adapter.start_print(NAME, local_file_path=str(plate), use_ams=True, ams_mapping=[132])
        assert not named.success and "ams_status" not in named.message and "own screen" in named.message
        (tmp_path / "two").mkdir()
        two = _plate(tmp_path / "two" / NAME, colors=["#F99963", "#000000"])
        both = adapter.start_print(NAME, local_file_path=str(two), use_ams=True, ams_mapping=[132, 133])
        assert not both.success and "more than one filament" in both.message
        assert "one-filament version through Kiln" not in both.message

    def test_on_the_ams_3p_the_one_filament_door_is_still_offered(self, port, tmp_path: Path) -> None:
        two = _plate(tmp_path / NAME, colors=["#F99963", "#000000"])
        result = _rack().start_print(NAME, local_file_path=str(two))
        assert "Slice it again through Kiln" in result.message


def test_a_units_info_word_reads_the_same_as_a_number_or_as_text() -> None:
    assert bambu_trays.unit_kind(33, "140001007") == bambu_trays.KIND_AMS_3P
    assert bambu_trays.unit_kind(33, 140001007) == bambu_trays.KIND_AMS_3P
    assert bambu_trays.unit_kind(33, 140001008) == bambu_trays.KIND_UNKNOWN


# ---------------------------------------------------------------------------
# How much is left: the spool's tag, or the amount entered at the printer
# ---------------------------------------------------------------------------


class TestTheAmountLeft:
    def test_an_amount_entered_at_the_printer_is_read_and_said_as_that(self) -> None:
        reading = _rack().get_ams_status()
        first = reading["units"][0]["trays"][0]
        assert first["tag_uid"] == "0" * 16
        assert first["remaining_known"] is True and first["remain"] == 99
        assert first["remaining_grams"] == 990.0 and first["remaining_source"] == "entered_at_printer"

    def test_an_amount_of_minus_one_stays_unknown(self) -> None:
        report = copy.deepcopy(_LOADED)
        report["ams"]["ams"][0]["tray"][0].update(remain=-1, remain_g=-1)
        first = _rack(report).get_ams_status()["units"][0]["trays"][0]
        assert first["remaining_known"] is False and "remaining_grams" not in first

    def test_a_report_without_the_grams_field_reads_as_before(self) -> None:
        report = copy.deepcopy(_LOADED)
        del report["ams"]["ams"][0]["tray"][0]["remain_g"]
        first = _rack(report).get_ams_status()["units"][0]["trays"][0]
        assert first["remaining_known"] is False and "remaining_grams" not in first

    def test_a_tagged_spool_counts_its_percentage_of_the_spool_weight(self) -> None:
        report = copy.deepcopy(_LOADED)
        tray = report["ams"]["ams"][0]["tray"][0]
        del tray["remain_g"]
        tray.update(tag_uid="A1B2C3D4E5F60708", remain=80, tray_weight="1000")
        first = _rack(report).get_ams_status()["units"][0]["trays"][0]
        assert first["remaining_grams"] == 800.0 and first["remaining_source"] == "spool_tag"

    def test_the_active_material_reply_says_the_amount_and_where_it_came_from(self) -> None:
        from kiln.plugins import material_tools

        tools: dict[str, Any] = {}

        class _MCP:
            def tool(self, *_a: Any, **_k: Any):
                def keep(fn):
                    tools[fn.__name__] = fn
                    return fn

                return keep

        material_tools.plugin.register(_MCP())
        with _Tools(_rack(_PRINTING)):
            said = tools["get_active_material"]()
        assert said.get("remaining_grams") is not None, said
        assert said["remaining_source"] == "entered_at_printer"
        assert "entered at the printer" in said["message"]
        assert said["active_slot_name"] == "1" and "HT-E" not in said["message"]

    @pytest.mark.parametrize("asked", ["PLA+", "Silk PLA", "pla"])
    def test_a_spool_is_counted_under_every_name_its_plastic_goes_by(self, asked: str) -> None:
        """A PLA+ or silk PLA spool is loaded as PLA, so the amount the
        printer reports for it answers a job asking by either name."""
        from kiln import material_inventory as inventory

        reported = inventory.printer_reported_grams(_rack(), asked)
        assert reported is not None and reported[0] == 990.0
        assert inventory.printer_reported_grams(_rack(), "PLA-CF") is None

    def test_the_amount_entered_at_the_printer_counts_in_the_check_before_a_print(self, tmp_path: Path) -> None:
        from kiln import material_inventory as inventory

        db = mock.MagicMock()
        db.list_materials.return_value = []
        reported = inventory.printer_reported_grams(_rack(), "PLA")
        assert reported is not None and reported[0] == 990.0
        enough = inventory.check_material_sufficiency(
            db, printer_name="p3c", required_grams=150, printer_reported=reported
        )
        assert enough.sufficient is True and enough.loaded_grams == 990.0
        assert "entered at the printer" in enough.to_dict()["weight_from"]
        short = inventory.check_material_sufficiency(
            db, printer_name="p3c", required_grams=1200, printer_reported=reported
        )
        assert short.sufficient is False and short.shortfall_grams == 210.0
