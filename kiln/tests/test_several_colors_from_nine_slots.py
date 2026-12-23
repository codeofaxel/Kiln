"""A print in several colors starts on a printer with an AMS 3H: nine slots,
each feeding a tool of its own, one of them for 2.85 mm filament.

The report is shaped as the printer gives it: a slot with nothing in it names
no plastic and no color.  Everything goes through the registered tools or the
printer's own start step: the slots read, the start sent, every refusal before
anything is sent, and the slots the printer says it took held against it.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from click.testing import CliRunner

from kiln import bambu_trays, server, several_filaments
from kiln.events import EventType
from kiln.printers.bambu import BambuAdapter
from kiln.printers.bambu_tool_slots import SLOTS_DIFFER_CODE
from kiln.several_filaments import NOT_YET_CODE, SLOT_CODE
from tests._tool_slot_prints import (
    BLACK,
    EMPTY_TOOL,
    ORANGE,
    RED,
    WHITE,
    nine_slot_report,
    plate,
    report,
    starts,
)
from tests.test_bambu_one_color_start_by_slot import _own_state as _own_state
from tests.test_bambu_one_color_start_by_slot import port as port
from tests.test_bambu_one_color_start_by_slot import tls as tls
from tests.test_several_colors_from_tool_slots import _adapter, _code, _message, _push, _start

SERIAL = "32X00A000000001"
P3C_SERIAL = "33100A000000001"
#: What a start of eight filaments from slots 1 to 5, 9 and 7, the last one unused, names them by.
EIGHT_LISTED = ["CA2525", "FFFFFF", "8C8C8C", "000000", "1976F9", "60F52A", "CA9625", "123456"]
EIGHT_SLOTS = [28, 29, 30, 31, 32, 36, 34, -1]
GREEN = "60F52A"
#: Slot 9's color, and the tool shipped in place 8.
THICK = {"type": "HT01"}
#: A tool with no filament in it, as the printer reports one.
NO_FILAMENT = {**EMPTY_TOOL, "snow": 65023, "stat": 1}


def _printer(status: dict[str, Any] | None = None, **identity: Any) -> BambuAdapter:
    return _adapter(status or nine_slot_report(), **{"model": "bambu_h3c", "serial": SERIAL, **identity})


def _own_step(adapter: BambuAdapter, path: Path, mapping: list[int] | None = None) -> Any:
    """The printer's own start step, with the slots named by the caller and a
    person's yes to that plate and those slots, where the slots can be printed from."""
    from kiln import print_signoff, resume_provenance

    digest = resume_provenance.file_sha256(path)
    print_signoff.require_signoff(adapter)
    print_signoff.grant(
        "start_print", path.name, None, source=print_signoff.SOURCE_ELICITED, door="png", yes_sha256=digest,
        preview_sha256=digest, approval_id=print_signoff.new_approval_id(),
        tool_slot_approval=adapter.tool_slot_approval(str(path), 1, mapping),
    )
    with mock.patch.object(resume_provenance, "sent_sha256", lambda *_: digest), \
            mock.patch("kiln.printers.print_gate.run_adapter_gate", lambda *_a, **_kw: None):
        try:
            return adapter.start_print(path.name, local_file_path=str(path), use_ams=True, ams_mapping=mapping)
        finally:
            print_signoff.clear()


def _active_material(adapter: BambuAdapter) -> dict[str, Any]:
    """``get_active_material`` through the registered tools."""
    from kiln.plugins.material_tools import plugin

    tools: dict[str, Any] = {}

    class _Registry:
        def tool(self, *_a: Any, **_kw: Any) -> Any:
            return lambda fn: tools.setdefault(fn.__name__, fn)

    plugin.register(_Registry())
    with mock.patch.object(server, "_resolve_adapter", return_value=adapter):
        return tools["get_active_material"]()


# ---------------------------------------------------------------------------
# The slots, as the printer reports them
# ---------------------------------------------------------------------------


class TestTheReport:
    def test_it_reads_as_nine_slots_of_an_ams_3h(self) -> None:
        reading = _printer().get_ams_status()
        slots = bambu_trays.reading_slots(reading)
        assert [(s.kind, s.unit, s.slot, s.tray_id, s.name) for s in slots] == [
            ("ams_3h", 32, i, 28 + i, str(i + 1)) for i in range(9)
        ]
        assert [s.loaded for s in slots] == [True] * 7 + [False, True]
        assert [s.tray.get("tool_kind") for s in slots] == ["Standard"] * 7 + ["TPU285", "Standard"]
        assert [s.tray.get("loaded_in_tool") for s in slots] == [True] * 7 + [False, True]
        assert not any("tool_holds_another" in s.tray for s in slots)
        assert reading["units"][0]["name"] == "AMS 3H"

    def test_the_other_unit_of_this_kind_reads_as_before(self) -> None:
        slots = bambu_trays.reading_slots(_adapter(report()).get_ams_status())
        assert [(s.kind, s.unit, s.slot, s.tray_id, s.name) for s in slots] == [
            ("ams_3p", 33, i, 132 + i, str(i + 1)) for i in range(7)
        ]

    @pytest.mark.parametrize("unit, name", [(128, "HT-A"), (132, "HT-E"), (135, "HT-H")])
    def test_an_ams_ht_is_still_one(self, unit, name) -> None:
        one = {"id": str(unit), "info": "2103", "tray": [{"id": "0", "tray_type": "PLA", "tray_color": WHITE + "FF"}]}
        status = {"ams": {"ams": [one], "tray_now": "255"}, "gcode_state": "IDLE", "print_error": 0}
        [slot] = bambu_trays.reading_slots(_adapter(status, model="bambu_h2d", serial="09400A000000001").get_ams_status())
        assert (slot.kind, slot.tray_id, slot.name) == (None, unit, name)

    def test_a_number_is_read_by_the_unit_the_printer_has(self) -> None:
        reading = _printer().get_ams_status()
        assert bambu_trays.describe_tray_id(28, reading=reading) == "tray 28 (slot 1)"
        assert bambu_trays.describe_tray_id(28) == "tray 28 (slot H1)"
        kinds = {32: bambu_trays.KIND_AMS_3H}
        assert bambu_trays.read_tray_id(36, kinds=kinds) == bambu_trays.TrayRef(36, 32, 8, "9")
        # The report's older fields count a slot within its unit: no number of these.
        assert bambu_trays.read_tray_id("1", kinds=kinds) is None
        assert bambu_trays.read_tray_id("1").name == "A2"

    def test_the_slot_feeding_the_tool_in_use_is_named_by_its_own_number(self) -> None:
        status = nine_slot_report()
        status["device"]["nozzle"]["info"][1]["id"] = 0
        status["device"]["extruder"] = {"info": [{"id": 0, "snow": 32 << 8 | 1}], "state": 1}
        status["ams"].update(tray_now="1", tray_pre="1", tray_tar="1")
        feeding = _printer(status).get_ams_status()["feeding"]
        assert (feeding["tray_id"], feeding["unit"], feeding["slot"], feeding["name"]) == (29, 32, 1, "2")

    def test_the_active_material_is_the_one_in_that_slot(self) -> None:
        status = nine_slot_report()
        status["device"]["nozzle"]["info"][1]["id"] = 0
        status["device"]["extruder"] = {"info": [{"id": 0, "snow": 32 << 8 | 1}], "state": 1}
        said = _active_material(_printer(status))
        assert (said["active_slot"], said["active_slot_name"], said["color"][:6]) == (29, "2", WHITE)

    def test_with_nothing_feeding_the_loaded_slots_are_the_ones_a_start_names(self) -> None:
        said = _active_material(_printer())
        assert said["loaded_slots"] == [28, 29, 30, 31, 32, 33, 34, 36]
        assert said["loaded_slot_names"] == ["1", "2", "3", "4", "5", "6", "7", "9"]

    def test_a_tray_named_by_its_number_alone_is_placed_by_the_reading(self) -> None:
        from kiln.plugins.material_tools import _feeding_tray

        reading = _printer().get_ams_status()
        assert _feeding_tray(29, reading) == (32, 1)
        assert _feeding_tray("5", reading) is None  # no unit of this printer has a tray 5

    def test_the_terminal_lists_the_slots_by_the_numbers_on_the_printer(self) -> None:
        from kiln.cli import main as cli_main

        status = nine_slot_report()
        status["ams"].update(tray_pre="1", tray_tar="1")
        with mock.patch.object(cli_main, "_get_adapter_from_ctx", return_value=_printer(status)):
            said = CliRunner().invoke(cli_main.cli, ["ams"]).output
        assert "AMS 3H:" in said and "Slot 1 (tray 28): PLA (#CA2525)" in said and "Slot 9 (tray 36): PLA" in said, said
        assert "slot A2" not in said and "slot H1" not in said and "Selected" not in said


# ---------------------------------------------------------------------------
# The start it sends
# ---------------------------------------------------------------------------


class TestTheStart:
    def test_two_colors_start_from_their_own_slots(self, port, tmp_path) -> None:
        adapter = _printer()
        result = _start(plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), adapter)
        assert result.get("success"), result
        [sent] = starts(adapter)
        assert sent["ams_mapping"] == [29, 31]
        assert sent["ams_mapping2"] == [{"ams_id": 32, "slot_id": 1}, {"ams_id": 32, "slot_id": 3}]
        assert sent["use_ams"] is True and sent["nozzle_offset_cali"] == 2 and "nozzle_mapping" not in sent
        assert "white PLA from slot 2, black PLA from slot 4" in _message(result)

    def test_the_start_differs_from_the_five_slot_printers_only_in_its_slots(self, port, tmp_path) -> None:
        mine, other = _printer(), _adapter(report())
        for adapter in (mine, other):
            assert _start(plate(tmp_path / f"{id(adapter)}.gcode.3mf", [WHITE, BLACK]), adapter).get("success")
        [here], [there] = starts(mine), starts(other)
        own = {"ams_mapping", "ams_mapping2", "sequence_id", "subtask_name", "file", "url", "md5"}
        assert set(here) == set(there)
        assert {k: here[k] for k in set(here) - own} == {k: there[k] for k in set(there) - own}

    def test_eight_listed_filaments_are_named_as_the_maker_s_app_names_them(self, port, tmp_path) -> None:
        adapter = _printer()
        path = plate(tmp_path / "eight.gcode.3mf", EIGHT_LISTED, used=list(range(7)))
        result = _start(path, adapter)
        assert result.get("success"), result
        [sent] = starts(adapter)
        assert sent["ams_mapping"] == EIGHT_SLOTS
        assert sent["ams_mapping2"] == [
            {"ams_id": 32, "slot_id": s} for s in (0, 1, 2, 3, 4, 8, 6)
        ] + [{"ams_id": 255, "slot_id": 255}]

    def test_eight_colors_start_and_nine_do_not(self, port, tmp_path) -> None:
        eight = [c for c in EIGHT_LISTED if c != "123456"] + ["5C0242"]
        adapter = _printer()
        assert _start(plate(tmp_path / "eight.gcode.3mf", eight), adapter).get("success")
        assert sorted(starts(adapter)[0]["ams_mapping"]) == [28, 29, 30, 31, 32, 33, 34, 36]
        adapter = _printer()
        result = _start(plate(tmp_path / "nine.gcode.3mf", [*eight, "123456"]), adapter)
        assert _code(result) == NOT_YET_CODE and not starts(adapter)
        assert "nine colors" in _message(result) and "up to eight at once" in _message(result)
        assert "slots 1 to 7 and 9" in _message(result)

    def test_one_color_starts_from_its_slot_too(self, port, tmp_path) -> None:
        adapter = _printer()
        result = _start(plate(tmp_path / "one.gcode.3mf", [GREEN]), adapter)
        assert result.get("success"), result
        [sent] = starts(adapter)
        assert sent["ams_mapping"] == [36] and sent["ams_mapping2"] == [{"ams_id": 32, "slot_id": 8}]

    def test_a_tool_with_nothing_in_it_yet_is_said_and_starts(self, port, tmp_path) -> None:
        """This unit pushes a slot's filament into its tool by itself."""
        for colors in ([WHITE, BLACK], [BLACK]):
            adapter = _printer(nine_slot_report(t4=NO_FILAMENT))
            result = _start(plate(tmp_path / f"{len(colors)}.gcode.3mf", colors), adapter)
            assert result.get("success"), result
            assert "tool" in _message(result) and "slot 4" in _message(result) and "feeds it" in _message(result)

    def test_a_file_for_high_flow_tools_starts_on_them(self, port, tmp_path) -> None:
        adapter = _printer(nine_slot_report(t2={"type": "HH01"}, t4={"type": "HH01"}))
        path = plate(tmp_path / "flow.gcode.3mf", [WHITE, BLACK], tools=["High Flow", "High Flow"])
        result = _start(path, adapter)
        assert result.get("success"), result
        assert starts(adapter)[0]["ams_mapping"] == [29, 31]

    def test_the_first_ones_say_to_stay_with_it_and_state_no_time_nobody_measured(self, port, tmp_path) -> None:
        said = _message(_start(plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), _printer()))
        assert "stay with this one through its first color changes" in said
        assert "0%" in said and "two minutes" not in said and "front door" not in said


# ---------------------------------------------------------------------------
# What it refuses, before anything is sent
# ---------------------------------------------------------------------------

REFUSED = {
    "slot 8": ([WHITE, ORANGE], [29, 35], {"s8": {"tray_type": "PLA", "tray_color": ORANGE + "FF"}}, {},
               "Kiln prints several colors from slots 1 to 7 and 9 only"),
    "a tool for 2.85 mm filament in slot 9's place": (
        [WHITE, GREEN], [29, 36], {"t9": THICK}, {}, "the tool slot 9 feeds takes 2.85 mm filament only"),
    "a high-flow tool under a file for an ordinary one": (
        [WHITE, BLACK], [29, 31], {"t4": {"type": "HH01"}}, {},
        "sliced for an ordinary tool, and the one slot 4 feeds is a high-flow tool"),
    "an ordinary tool under a file for a high-flow one": (
        [WHITE, BLACK], [29, 31], {}, {"tools": ["Standard", "High Flow"]},
        "sliced for a high-flow tool, and the one slot 4 feeds is an ordinary tool"),
    "a tool whose kind the printer does not say": (
        [WHITE, BLACK], [29, 31], {"t4": {"type": ""}}, {}, "doesn't say what kind of tool slot 4 feeds"),
    "a tool that holds another slot's filament": (
        [WHITE, BLACK], [29, 31], {"t4": {"snow": 32 << 8 | 1}}, {}, "Pull it out at the printer"),
    "another nozzle size": ([WHITE, BLACK], [29, 31], {"t4": {"diameter": 0.6}}, {}, "has a 0.6 mm nozzle"),
}


class TestRefusedBeforeAnythingIsSent:
    @pytest.mark.parametrize("case", sorted(REFUSED))
    def test_in_several_colors(self, tmp_path, case) -> None:
        colors, mapping, slots, shape, said = REFUSED[case]
        adapter = _printer(nine_slot_report(**slots))
        result = _own_step(adapter, plate(tmp_path / "no.gcode.3mf", colors, **shape), mapping)
        assert not result.success and result.refused_before_send and not starts(adapter), result
        assert said in result.message and result.code == SLOT_CODE

    @pytest.mark.parametrize("case", [
        "a tool for 2.85 mm filament in slot 9's place", "a high-flow tool under a file for an ordinary one",
        "a tool that holds another slot's filament",
    ])
    def test_in_one_color(self, tmp_path, case) -> None:
        colors, mapping, slots, _shape, said = REFUSED[case]
        adapter = _printer(nine_slot_report(**slots))
        result = _own_step(adapter, plate(tmp_path / "no.gcode.3mf", colors[1:]), mapping[1:])
        assert not result.success and result.refused_before_send and not starts(adapter), result
        assert said in result.message and result.message.startswith("Kiln did not start no.gcode.3mf")

    def test_slot_8_in_one_color(self, tmp_path) -> None:
        adapter = _printer(nine_slot_report(s8={"tray_type": "PLA", "tray_color": ORANGE + "FF"}))
        result = _own_step(adapter, plate(tmp_path / "no.gcode.3mf", [ORANGE]), [35])
        assert not result.success and not starts(adapter)
        assert "slot 8 of the AMS 3H" in result.message and "only proven slots 1 to 7 and 9" in result.message

    def test_slot_9_with_an_ordinary_tool_prints(self, tmp_path) -> None:
        adapter = _printer()
        assert _own_step(adapter, plate(tmp_path / "ok.gcode.3mf", [WHITE, GREEN]), [29, 36]).success
        assert starts(adapter)[0]["ams_mapping"] == [29, 36]

    @pytest.mark.parametrize("filled, starts_it", [(False, True), (True, False)])
    def test_a_slot_that_names_no_plastic_is_empty_only_when_the_printer_says_so(
        self, tmp_path, filled, starts_it,
    ) -> None:
        status = nine_slot_report(s6=None)
        if filled:
            status["ams"]["tray_exist_bits"] = f"{int(status['ams']['tray_exist_bits'], 16) | 1 << 33:x}"
        adapter = _printer(status)
        result = _own_step(adapter, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), [29, 31])
        assert result.success is starts_it and bool(starts(adapter)) is starts_it, result.message
        assert starts_it or "did not report a complete list of its AMS 3H slots" in result.message

    def test_a_second_filament_unit(self, port, tmp_path) -> None:
        status = nine_slot_report()
        status["ams"]["ams"].append({"id": "0", "info": "1001", "tray": [
            {"id": "0", "tray_type": "PLA", "tray_color": RED + "FF", "remain": 80}]})
        adapter = _printer(status)
        result = _start(plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), adapter)
        assert not result.get("success") and not starts(adapter)
        assert "another filament unit beside its AMS 3H" in _message(result) and "Unplug the other unit" in _message(result)

    @pytest.mark.parametrize("colors, mapping", [([WHITE, BLACK], [29, 31]), ([WHITE], [29])])
    def test_this_unit_on_a_model_it_was_not_made_for(self, tmp_path, colors, mapping) -> None:
        adapter = _printer(model="bambu_p3c", serial=P3C_SERIAL)
        result = _own_step(adapter, plate(tmp_path / "no.gcode.3mf", colors), mapping)
        assert not result.success and result.refused_before_send and not starts(adapter)
        assert "own screen" in result.message

    @pytest.mark.parametrize("source", ["queued_job", "standing_window"])
    def test_a_start_nobody_is_there_for(self, tmp_path, monkeypatch, source) -> None:
        from kiln import print_signoff
        from kiln.printers import print_gate

        monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
        path = plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK])
        adapter = _printer({**nine_slot_report(), "hms": []})
        print_signoff.require_signoff(adapter)
        monkeypatch.setattr(print_gate, "run_adapter_gate", lambda *_a, **_kw: None)
        print_signoff.grant("start_print", path.name, None, source=source, door="stage")
        try:
            result = adapter.start_print(path.name, local_file_path=str(path))
        finally:
            print_signoff.clear()
        assert (result.success, result.refused_before_send, starts(adapter)) == (False, True, [])
        assert result.code == several_filaments.APPROVAL_CODE
        assert "sliced plate and the spools it prints from" in result.message

    def test_it_is_not_added_to_the_queue(self, tmp_path) -> None:
        path = plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK])
        assert several_filaments.queue_refusal(_printer(), path.name, str(path))


# ---------------------------------------------------------------------------
# The slots the printer says it took
# ---------------------------------------------------------------------------


class _Answering:
    """A printer that reports the job it was sent, and the slots it took for it."""

    def __init__(self, adapter: BambuAdapter, took: Any = None, *, states: tuple[str, ...] = ("PREPARE", "RUNNING"),
                 later: Any = None) -> None:
        self.adapter, self.took, self.states, self.later, self.job = adapter, took, states, later, ""
        self.events: list[Any] = []
        self.answer: threading.Thread | None = None
        del adapter._wait_for_print_start  # the printer's own wait, not the stand-in
        adapter._SLOTS_TAKEN_WAIT_S = 0.6
        adapter._mqtt_client.publish.side_effect = self._sent

    def _sent(self, _topic: str, payload: str, **_kw: Any) -> Any:
        command = json.loads(payload).get("print", {})
        if command.get("command") == "project_file":
            self.job = command["subtask_name"]
            # A report comes in on the connection's own thread, never inside the send.
            self.answer = threading.Thread(target=self._answers, daemon=True)
            self.answer.start()
        return mock.MagicMock(rc=0)

    def _answers(self) -> None:
        for state in self.states:
            self.says(state, **({} if self.took is None else {"mapping": self.took}))

    def says(self, state: str, layer: int = 0, **fields: Any) -> None:
        _push(self.adapter, {
            "gcode_state": state, "subtask_name": self.job, "gcode_file": self.job, "layer_num": layer,
            "print_error": 0, **fields,
        })

    def heard(self) -> list[str]:
        """What was announced of other slots; waits for the announcing thread."""
        if self.answer is not None:
            self.answer.join(5)
        for thread in threading.enumerate():
            if thread.name == "kiln-slot-notice":
                thread.join(5)
        return [event.data["reading"] for event in self.events if event.type is EventType.MATERIAL_MISMATCH]


def _answering(adapter: BambuAdapter, monkeypatch: pytest.MonkeyPatch, took: Any = None, **how: Any) -> _Answering:
    printer = _Answering(adapter, took, **how)
    monkeypatch.setattr(server, "_get_event_bus", lambda: mock.Mock(publish=printer.events.append))
    return printer


#: Two colors from slots 2 and 4: asked for, and as the printer lists them, on each printer.
BOTH = {
    "nine slots": (lambda: _printer(), [29, 31], 32),
    "seven slots": (lambda: _adapter(report()), [133, 135], 33),
}


class TestTheSlotsThePrinterTook:
    @pytest.fixture(params=sorted(BOTH))
    def printer(self, request) -> Any:
        make, mapping, unit = BOTH[request.param]
        return make(), mapping, unit

    @staticmethod
    def _two(tmp_path: Path, unit: int) -> Path:
        return plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK if unit == 32 else "8E9089"])

    def _start_it(self, adapter: BambuAdapter, tmp_path: Path, mapping: list[int], unit: int) -> Any:
        return _own_step(adapter, self._two(tmp_path, unit), mapping)

    def test_the_ones_asked_for_are_confirmed(self, printer, tmp_path, monkeypatch) -> None:
        adapter, mapping, unit = printer
        live = _answering(adapter, monkeypatch, [unit << 8 | 1, unit << 8 | 3])
        result = self._start_it(adapter, tmp_path, mapping, unit)
        assert result.success and "The printer confirms it took the slots Kiln asked for" in result.message
        assert not live.heard() and not adapter.get_state().notices

    def test_another_slot_is_said_first_with_what_to_do(self, printer, tmp_path, monkeypatch) -> None:
        adapter, mapping, unit = printer
        live = _answering(adapter, monkeypatch, [unit << 8 | 1, unit << 8 | 0])
        result = self._start_it(adapter, tmp_path, mapping, unit)
        assert result.success and result.code == SLOTS_DIFFER_CODE
        assert result.message.startswith(
            "The printer took another filament slot than Kiln asked for: slot 1 in place of slot 4 for the "
        ), result.message
        assert "has not printed anything yet" in result.message and "Tell Kiln to cancel it" in result.message
        # Kiln decides nothing for the person: the one command sent is the start.
        assert [s["command"] for s in starts(adapter)] == ["project_file"]
        sent = [json.loads(c.args[1]).get("print", {}).get("command") for c in adapter._mqtt_client.publish.call_args_list]
        assert "stop" not in sent and "pause" not in sent
        assert live.heard() == [adapter._slots_asked.said]
        [notice] = adapter.get_state().notices
        assert "slot 1 in place of slot 4" in notice["text"] and "cancel" in notice["text"]

    def test_two_other_slots_are_both_named(self, tmp_path, monkeypatch) -> None:
        adapter = _printer()
        _answering(adapter, monkeypatch, [32 << 8 | 3, 32 << 8 | 1])
        said = _own_step(adapter, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), [29, 31]).message
        assert "other filament slots than Kiln asked for: slot 4 in place of slot 2 for the white PLA and " \
               "slot 2 in place of slot 4 for the black PLA" in said, said

    def test_one_color_is_held_to_its_slot_too(self, printer, tmp_path, monkeypatch) -> None:
        adapter, mapping, unit = printer
        _answering(adapter, monkeypatch, [unit << 8 | 2])
        result = _own_step(adapter, plate(tmp_path / "one.gcode.3mf", [WHITE]), mapping[:1])
        assert result.code == SLOTS_DIFFER_CODE and "slot 3 in place of slot 2 for the white PLA" in result.message

    def test_one_that_says_so_later_is_announced_once(self, printer, tmp_path, monkeypatch) -> None:
        adapter, mapping, unit = printer
        live = _answering(adapter, monkeypatch)
        result = self._start_it(adapter, tmp_path, mapping, unit)
        assert result.success and "hasn't said yet which slots it took" in result.message
        assert not adapter.get_state().notices
        for _ in range(3):
            live.says("RUNNING", mapping=[unit << 8 | 1, unit << 8 | 2])
        assert len(live.heard()) == 1 and "slot 3 in place of slot 4" in live.heard()[0]
        assert "slot 3 in place of slot 4" in adapter.get_state().notices[0]["text"]
        live.says("FINISH", layer=2)
        assert not adapter.get_state().notices

    def test_what_changes_after_the_first_layer_is_the_printers_own_business(self, printer, tmp_path, monkeypatch) -> None:
        adapter, mapping, unit = printer
        live = _answering(adapter, monkeypatch, [unit << 8 | 1, unit << 8 | 3])
        self._start_it(adapter, tmp_path, mapping, unit)
        live.says("RUNNING", layer=1)
        live.says("RUNNING", layer=2, mapping=[unit << 8 | 1, unit << 8 | 2])
        assert not live.heard() and not adapter.get_state().notices

    @pytest.mark.parametrize("took", [[], [65535, 65535], "8193", [None, None], [True, False]])
    def test_a_list_that_says_nothing_decides_nothing(self, tmp_path, monkeypatch, took) -> None:
        adapter = _printer()
        live = _answering(adapter, monkeypatch, took)
        result = _own_step(adapter, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), [29, 31])
        assert result.success and "hasn't said yet which slots it took" in result.message and not live.heard()

    def test_a_filament_the_print_does_not_use_is_not_compared(self, tmp_path, monkeypatch) -> None:
        adapter = _printer()
        live = _answering(adapter, monkeypatch, [32 << 8 | 1, 65535, 32 << 8 | 3])
        path = plate(tmp_path / "gap.gcode.3mf", [WHITE, "123456", BLACK], used=[0, 2])
        result = _own_step(adapter, path, [29, -1, 31])
        assert "confirms it took the slots" in result.message and not live.heard()

    def test_the_list_of_another_job_is_not_held_against_this_one(self, tmp_path, monkeypatch) -> None:
        adapter = _printer()
        live = _answering(adapter, monkeypatch, [32 << 8 | 1, 32 << 8 | 0])
        _own_step(adapter, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), [29, 31])
        assert adapter.get_state().notices
        live.job = "someone-elses.gcode.3mf"
        live.says("RUNNING", mapping=[32 << 8 | 5])
        assert not adapter.get_state().notices and len(live.heard()) == 1

    def test_a_print_the_printer_drops_at_once_is_not_called_started(self, tmp_path, monkeypatch) -> None:
        """A file a printer accepts and cannot run fails seconds after the start."""
        adapter = _printer()
        live = _answering(adapter, monkeypatch, [32 << 8 | 1, 32 << 8 | 3], states=("PREPARE",))

        def _fails(*said, **how):
            live.says("FAILED", print_error=0x05024014)
            return real(*said, **how)

        real = adapter._wait_for_slots_taken
        monkeypatch.setattr(adapter, "_wait_for_slots_taken", _fails)
        result = _own_step(adapter, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), [29, 31])
        assert not result.success and "0502-4014" in result.message, result.message

    def test_the_door_carries_the_code_and_keeps_the_sentence_first(self, port, tmp_path, monkeypatch) -> None:
        adapter = _printer()
        _answering(adapter, monkeypatch, [32 << 8 | 1, 32 << 8 | 0])
        result = _start(plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), adapter)
        assert result["success"] is True and result.get("code") == SLOTS_DIFFER_CODE, result
        assert _message(result).startswith("The printer took another filament slot")

    def test_the_notice_reads_as_a_sentence_in_the_text_report(self) -> None:
        from kiln.printers.base import describe_notices

        said = "The printer took another filament slot than Kiln asked for."
        assert describe_notices([{"kind": "filament_slots", "text": said}]) == said


# ---------------------------------------------------------------------------
# What Kiln says it has proven
# ---------------------------------------------------------------------------


def test_a_model_it_has_not_finished_a_print_on_is_not_called_proven(monkeypatch) -> None:
    from kiln import pre_estimate

    row = {"tool_change": {"tool_change_seconds": 4, "tool_changer": "tool_changer"}}
    monkeypatch.setattr(pre_estimate, "_profile_row", lambda printer_id: row)
    assert pre_estimate._get_printer_tool_change("bambu_h3c")["hardware_unverified"] is True
    assert pre_estimate._get_printer_tool_change("bambu_p3c")["hardware_unverified"] is False
    assert set(several_filaments.MODELS) > several_filaments.FINISHED_ON


def test_the_slot_check_adds_no_wait_once_the_printer_has_answered(tmp_path, monkeypatch) -> None:
    adapter = _printer()
    _answering(adapter, monkeypatch, [32 << 8 | 1, 32 << 8 | 3])
    adapter._SLOTS_TAKEN_WAIT_S = 30.0
    began = time.monotonic()
    assert _own_step(adapter, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), [29, 31]).success
    assert time.monotonic() - began < 10
