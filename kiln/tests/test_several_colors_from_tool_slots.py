"""A print in several colors starts on a printer whose filament slots each feed
a tool of their own.

The report is one such printer's own, with five spools loaded
(a synthetic printer report), and
:data:`PRINTERS_ECHO` is what that printer answered when it took a five-color
start.  Everything here goes through the registered tools or the terminal: the
slots Kiln picks by itself, the start it sends, every refusal before anything
is sent, the words the person reads, and the starts nobody is there for.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from click.testing import CliRunner

from kiln import print_signoff, server, several_filaments
from kiln.printers.bambu import BambuAdapter
from kiln.several_filaments import ASK_CODE, ATTENDED_CODE, NOT_YET_CODE, SHORT_CODE, SLOT_CODE
from tests._tool_slot_prints import (
    BLACK,
    EMPTY_SLOT,
    EMPTY_TOOL,
    GRAY,
    ORANGE,
    RED,
    UNPICKED,
    WHITE,
    plate,
    report,
    starts,
)
from tests.test_bambu_one_color_start_by_slot import (  # noqa: F401 -- fixtures
    _adapter,
    _own_state,
    _Tools,
)
from tests.test_bambu_one_color_start_by_slot import (
    port as port,
)
from tests.test_bambu_one_color_start_by_slot import (
    tls as tls,
)

#: The colors of the five-color file, in its own filament order: not the slots' order, nor its reverse.
FIVE = [WHITE, BLACK, ORANGE, RED, GRAY]

#: What the printer echoed when it took that file's start.
PRINTERS_ECHO = {
    "ams_mapping": [133, 134, 132, 136, 135],
    "ams_mapping2": [
        {"ams_id": 33, "slot_id": 1}, {"ams_id": 33, "slot_id": 2}, {"ams_id": 33, "slot_id": 0},
        {"ams_id": 33, "slot_id": 4}, {"ams_id": 33, "slot_id": 3},
    ],
    "bed_leveling": True, "bed_type": "auto", "command": "project_file", "flow_cali": False,
    "layer_inspect": False, "nozzle_offset_cali": 2, "param": "Metadata/plate_1.gcode", "profile_id": "0",
    "project_id": "0", "subtask_id": "0", "task_id": "0", "timelapse": False, "use_ams": True,
    "vibration_cali": False,
}


def _start(path: Path, adapter: BambuAdapter, **arguments: Any) -> dict[str, Any]:
    """Upload the file and start it, both through the registered tools."""
    with _Tools(adapter):
        sent = server.upload_file(str(path))
        assert sent["success"], sent
        return server.start_print(path.name, **arguments)


def _message(result: dict[str, Any]) -> str:
    error = result.get("error")
    return error["message"] if isinstance(error, dict) else str(result.get("message") or "")


def _code(result: dict[str, Any]) -> str:
    return str((result.get("error") or {}).get("code") or "")


# ---------------------------------------------------------------------------
# The slots Kiln picks, and the start it sends
# ---------------------------------------------------------------------------


class TestTheStart:
    def test_the_five_color_start_is_the_one_the_printer_took(self, port, tmp_path: Path) -> None:
        adapter = _adapter(report())
        result = _start(plate(tmp_path / "test2.gcode.3mf", FIVE), adapter)
        assert result.get("success"), result
        [sent] = starts(adapter)
        assert {key: sent.get(key) for key in PRINTERS_ECHO} == PRINTERS_ECHO
        assert set(sent) - set(PRINTERS_ECHO) == {"sequence_id", "subtask_name", "file", "url", "md5"}
        assert sent["url"] == "brtc://emmc/test2.gcode.3mf" and sent["file"] == "test2.gcode.3mf"

    @pytest.mark.parametrize("colors, slots", [
        ([GRAY, ORANGE], [135, 132]),
        ([ORANGE, GRAY], [132, 135]),
        # Another shade of a loaded color, near and far, still names its one slot.
        (["F72323", BLACK], [136, 134]),
        (["FF0000", "000000"], [136, 134]),
        (["808080", "FAFAFA"], [135, 133]),
    ])
    def test_each_color_takes_the_slot_it_is_loaded_in(self, port, tmp_path, colors, slots) -> None:
        adapter = _adapter(report())
        result = _start(plate(tmp_path / "part.gcode.3mf", colors), adapter)
        assert result.get("success"), result
        [sent] = starts(adapter)
        assert sent["ams_mapping"] == slots
        assert sent["ams_mapping2"] == [{"ams_id": 33, "slot_id": s - 132} for s in slots]

    def test_a_filament_the_file_does_not_use_takes_no_slot(self, port, tmp_path) -> None:
        adapter = _adapter(report())
        result = _start(plate(tmp_path / "gap.gcode.3mf", [WHITE, "00AA00", RED], used=[0, 2]), adapter)
        assert result.get("success"), result
        [sent] = starts(adapter)
        assert sent["ams_mapping"] == [133, -1, 136]
        assert sent["ams_mapping2"][1] == {"ams_id": 255, "slot_id": 255}

    def test_the_answer_names_the_spools_and_the_long_start_up(self, port, tmp_path) -> None:
        said = _message(_start(plate(tmp_path / "two.gcode.3mf", [ORANGE, BLACK]), _adapter(report())))
        assert "orange PLA from slot 1, black PLA from slot 3" in said
        assert "two minutes a tool" in said and "0%" in said and "front door pauses" in said
        assert "WARNING" not in said and "expects" not in said

    def test_the_persons_own_slots_stand_and_a_different_color_is_said(self, port, tmp_path) -> None:
        adapter = _adapter(report())
        result = _start(plate(tmp_path / "own.gcode.3mf", [WHITE, BLACK]), adapter, ams_mapping=[136, 132])
        assert result.get("success"), result
        assert starts(adapter)[0]["ams_mapping"] == [136, 132]
        assert "white prints in the red PLA of slot 5" in _message(result)

    @pytest.mark.parametrize("model, serial", [("bambu_h3c", "32X00A000000001"), (None, "32X00A000000001")])
    def test_another_model_is_held_as_before(self, port, tmp_path, model, serial) -> None:
        adapter = _adapter(report(), model=model, serial=serial)
        result = _start(plate(tmp_path / "other.gcode.3mf", [WHITE, BLACK]), adapter, ams_mapping=[133, 134])
        assert not result.get("success") and not starts(adapter)
        assert "one filament only for now" in _message(result)


# ---------------------------------------------------------------------------
# What it asks, and what it refuses, before anything prints
# ---------------------------------------------------------------------------

_UNPICKED_SLOT = {"tray_color": UNPICKED + "FF"}

ASKS = {
    "nothing close": (["00AA00", BLACK], {}, "no loaded color is close to the file's green"),
    "two slots equally close": ([WHITE, GRAY], {"s3": {"tray_color": GRAY + "FF"}}, "slot 3 and slot 4 are equally close"),
    "two colors on one slot": ([BLACK, "101010"], {}, "both match only slot 3"),
    "a color nobody picked": ([WHITE, GRAY], {"s4": _UNPICKED_SLOT}, "Nobody has picked a color for slot 4"),
    "two colors nobody picked": (
        [WHITE, BLACK, GRAY], {"s3": _UNPICKED_SLOT, "s4": _UNPICKED_SLOT}, "Nobody has picked a color for slots 3 and 4",
    ),
    "an empty slot": ([WHITE, BLACK], {"s3": EMPTY_SLOT, "t3": EMPTY_TOOL}, "no loaded color is close to the file's black"),
}

REFUSALS = {
    "six colors": (NOT_YET_CODE, [WHITE, BLACK, ORANGE, RED, GRAY, "00AA00"], {}, {}, "up to five at once"),
    "two plastics": (NOT_YET_CODE, [WHITE, BLACK], {}, {"types": ["PLA", "PETG"]}, "mixes PLA with PETG"),
    "another plastic": (NOT_YET_CODE, [WHITE, BLACK], {}, {"types": ["PETG", "PETG"]}, "with PLA only"),
    "another nozzle size": (NOT_YET_CODE, [WHITE, BLACK], {}, {"nozzle": 0.6}, "0.4 mm nozzles only"),
    "no tool in that place": (SLOT_CODE, [WHITE, BLACK], {"t3": None}, {}, "no tool in the place that slot feeds"),
    "nothing pushed in": (SLOT_CODE, [WHITE, BLACK], {"t3": EMPTY_TOOL}, {}, "isn't in the tool yet"),
    "another nozzle in that tool": (SLOT_CODE, [WHITE, BLACK], {"t3": {"diameter": 0.6}}, {}, "has a 0.6 mm nozzle"),
    "not enough left": (
        SHORT_CODE, [WHITE, BLACK], {"s3": {"remain_g": 10}}, {"grams": [5.0, 14.0]}, "about 10 g left and its black needs 14 g",
    ),
}


class TestBeforeAnythingIsSent:
    @pytest.mark.parametrize("case", sorted(ASKS))
    def test_it_asks_and_names_what_is_loaded(self, port, tmp_path, case) -> None:
        colors, slots, said = ASKS[case]
        adapter = _adapter(report(**slots))
        result = _start(plate(tmp_path / "ask.gcode.3mf", colors), adapter)
        assert not result.get("success") and not starts(adapter), result
        assert _code(result) == ASK_CODE
        assert said in _message(result) and "Loaded now: slot 1 orange PLA, slot 2 white PLA" in _message(result)

    def test_one_open_color_offers_the_whole_start_for_each_slot(self, port, tmp_path) -> None:
        result = _start(plate(tmp_path / "ask.gcode.3mf", ["00AA00", BLACK]), _adapter(report()))
        calls = [o["call"] for o in result["options"] if o["action"] == "print_from_slot"]
        assert {"tool": "start_print", "arguments": {"file_name": "ask.gcode.3mf", "ams_mapping": [135, 134]}} in calls
        assert all(c["arguments"]["ams_mapping"][1] == 134 for c in calls)

    @pytest.mark.parametrize("case", sorted(REFUSALS))
    def test_it_refuses_in_plain_words(self, port, tmp_path, case) -> None:
        code, colors, slots, shape, said = REFUSALS[case]
        adapter = _adapter(report(**slots))
        result = _start(plate(tmp_path / "no.gcode.3mf", colors, **shape), adapter)
        assert not result.get("success") and not starts(adapter), result
        assert _code(result) == code, result
        assert said in _message(result)
        assert "screen, where you choose" not in _message(result) and "Bambu Studio" not in _message(result)

    @pytest.mark.parametrize("case", sorted(REFUSALS))
    def test_the_printers_own_start_step_refuses_the_same(self, tmp_path, case) -> None:
        """A door that named the slots itself, or judged nothing, still ends here."""
        code, colors, slots, shape, said = REFUSALS[case]
        if case == "not enough left":
            pytest.skip("slots the person named go ahead, and say so")
        adapter = _adapter(report(**slots))
        path = plate(tmp_path / "no.gcode.3mf", colors, **shape)
        mapping = [133, 134, 132, 136, 135, 137][: len(colors)]
        result = adapter._start_print_impl(path.name, local_file_path=str(path), use_ams=True, ams_mapping=mapping)
        assert not result.success and result.refused_before_send and not starts(adapter)
        assert result.code == code and said in result.message

    def test_a_short_slot_prints_when_the_person_says_so(self, port, tmp_path) -> None:
        adapter = _adapter(report(s3={"remain_g": 10}))
        path = plate(tmp_path / "short.gcode.3mf", [WHITE, BLACK], grams=[5.0, 14.0])
        held = _start(path, adapter)
        again = next(o["call"] for o in held["options"] if o["action"] == "print_from_slot")
        with _Tools(adapter):
            result = server.start_print(**again["arguments"])
        assert result.get("success"), result
        assert "about 10 g left and its black needs 14 g" in _message(result)

    @pytest.mark.parametrize("mapping, said", [
        ([136, 136], "both sent to slot 5"), ([0, 1], "tray 0, which is not a slot this printer reports"),
        ([133], "the start names one slot"),
    ])
    def test_slots_that_cannot_be_are_refused_with_the_right_numbers(self, port, tmp_path, mapping, said) -> None:
        adapter = _adapter(report())
        result = _start(plate(tmp_path / "bad.gcode.3mf", [WHITE, BLACK]), adapter, ams_mapping=mapping)
        assert not result.get("success") and not starts(adapter)
        assert said in _message(result) and "slot 3 is tray 134" in _message(result)

    def test_a_second_filament_unit_is_refused(self, port, tmp_path) -> None:
        raw = report()
        raw["ams"]["ams"].append({"id": "0", "info": "1001", "tray": [
            {"id": str(k), "tray_type": "PLA", "tray_color": "0000FFFF"} for k in range(4)
        ]})
        adapter = _adapter(raw)
        result = _start(plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), adapter)
        assert not result.get("success") and not starts(adapter)
        assert _code(result) == NOT_YET_CODE and "another filament unit" in _message(result)

    def test_a_file_kiln_cannot_read_is_never_started_on_a_guess(self) -> None:
        adapter = _adapter(report())
        result = adapter._start_print_impl("gone.gcode.3mf", use_ams=True, ams_mapping=[133, 134])
        assert not result.success and not starts(adapter) and "could not read" in result.message


class TestTheTerminal:
    def _print(self, path: Path, adapter: BambuAdapter, *more: str) -> Any:
        from kiln.cli import main as cli_main

        with mock.patch.object(cli_main, "_get_adapter_from_ctx", return_value=adapter), _Tools(adapter):
            return CliRunner().invoke(cli_main.cli, ["print", str(path), "--skip-preflight", *more], input="y\n")

    def test_kiln_print_picks_the_slots_itself(self, port, tmp_path) -> None:
        adapter = _adapter(report())
        said = self._print(plate(tmp_path / "test2.gcode.3mf", FIVE), adapter)
        assert said.exit_code == 0, said.output
        [sent] = starts(adapter)
        assert {key: sent.get(key) for key in PRINTERS_ECHO} == PRINTERS_ECHO

    def test_it_asks_before_it_sends_the_file(self, port, tmp_path) -> None:
        adapter = _adapter(report(s4=_UNPICKED_SLOT))
        with mock.patch.object(adapter, "upload_file") as upload:
            said = self._print(plate(tmp_path / "ask.gcode.3mf", [WHITE, GRAY]), adapter)
        assert said.exit_code == 1 and not upload.called and not starts(adapter)
        assert "Nobody has picked a color for slot 4" in said.output and "slot 4 is 135" in said.output


# ---------------------------------------------------------------------------
# A start with nobody there
# ---------------------------------------------------------------------------

#: Every yes that starts a print nobody is asked about at that moment.
UNASKED = (
    "standing_opt_in", "ci_bypass", "derived", "standing_window", "always_allow", "hosted_delegation",
    "queued_job", "prior_approval", "resume",
)


def _finished(adapter: BambuAdapter, *, grams: list[float], outcome: str = "success", by: str = "observed",
              machine: str | None = None, material: str = "PLA") -> None:
    """A print Kiln started on this machine, on record with how it ended."""
    from kiln.persistence import get_db
    from kiln.registry import stable_machine_fingerprint

    db = get_db()
    job = f"start:p3c:{os.urandom(4).hex()}"
    db.open_pending_outcome(job, "p3c", "x.gcode.3mf", material, {
        "machine_fingerprint": machine or stable_machine_fingerprint(adapter),
    })
    assert db.set_outcome_material(job, {
        "material_grams": sum(grams), "material_basis": "slicer", "material_label": material,
        "material_grams_by_extruder": grams if len(grams) > 1 else None,
    })
    db._conn.execute("UPDATE print_outcomes SET outcome = ?, determined_by = ? WHERE job_id = ?", (outcome, by, job))
    db._conn.commit()


class TestNobodyThere:
    @pytest.fixture
    def rack(self, port, monkeypatch) -> BambuAdapter:
        adapter = _adapter(report())
        adapter._kiln_registered_name = "p3c"  # type: ignore[attr-defined]
        print_signoff.require_signoff(adapter)
        return adapter

    def _go(self, adapter: BambuAdapter, path: Path, source: str) -> Any:
        assert adapter.upload_file(str(path)).success
        print_signoff.grant("test", path.name, "p3c", source=source, door="stage")
        try:
            return adapter.start_print(path.name, local_file_path=str(path))
        finally:
            print_signoff.clear()

    @pytest.mark.parametrize("source", UNASKED)
    def test_the_first_one_waits_for_a_person(self, rack, tmp_path, source) -> None:
        result = self._go(rack, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), source)
        assert not result.success and not starts(rack), result
        assert result.code == ATTENDED_CODE and "watch the first color change" in result.message

    @pytest.mark.parametrize("source", sorted(print_signoff.PERSON_NOW_SOURCES))
    def test_a_persons_own_yes_starts_it(self, rack, tmp_path, source) -> None:
        assert self._go(rack, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), source).success
        assert starts(rack)[0]["ams_mapping"] == [133, 134]

    def test_a_print_in_one_color_starts_as_it_did(self, rack, tmp_path) -> None:
        assert self._go(rack, plate(tmp_path / "one.gcode.3mf", [ORANGE]), "queued_job").success

    def test_once_one_has_come_out_the_next_can_start_by_itself(self, rack, tmp_path) -> None:
        _finished(rack, grams=[2.0, 3.0])
        assert self._go(rack, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), "queued_job").success

    @pytest.mark.parametrize("through", ["the tools", "the start step"])
    def test_the_print_a_person_started_is_the_one_that_counts(self, rack, tmp_path, through) -> None:
        """The row its own start opened, once its ending is seen."""
        from kiln.persistence import get_db

        first = plate(tmp_path / "first.gcode.3mf", [WHITE, BLACK], grams=[2.0, 3.0])
        if through == "the tools":
            setattr(rack, print_signoff._REQUIRED_ATTR, False)
            assert _start(first, rack).get("success")
            print_signoff.require_signoff(rack)
        else:
            assert self._go(rack, first, "user_elicited").success
        after = plate(tmp_path / "after.gcode.3mf", [WHITE, BLACK])
        assert self._go(rack, after, "always_allow").code == ATTENDED_CODE
        get_db()._conn.execute("UPDATE print_outcomes SET outcome = 'success', determined_by = 'observed'")
        get_db()._conn.commit()
        assert self._go(rack, after, "always_allow").success

    @pytest.mark.parametrize("record", [
        {"grams": [5.0]},
        {"grams": [5.0, 0.0]},
        {"grams": [2.0, 3.0], "outcome": "failed"},
        {"grams": [2.0, 3.0], "outcome": "unknown", "by": "inferred"},
        {"grams": [2.0, 3.0], "by": "inferred"},
        {"grams": [2.0, 3.0], "machine": "serial:another"},
    ])
    def test_only_a_print_in_several_colors_seen_to_finish_here_counts(self, rack, tmp_path, record) -> None:
        _finished(rack, **record)
        result = self._go(rack, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), "always_allow")
        assert not result.success and result.code == ATTENDED_CODE

    def test_the_queue_keeps_the_job_and_says_why(self) -> None:
        from kiln.scheduler import START_WAIT_CODES

        assert ATTENDED_CODE in START_WAIT_CODES


class TestAYesGivenInThisCall:
    """A door that slices and starts in one call hands the yes on inside it."""

    def _record(self) -> dict[str, Any]:
        print_signoff.grant("run_quick_print", "part.stl", "p3c", source="user_elicited", door="stage")
        record = print_signoff.record_for(print_signoff.current())
        assert record is not None
        return json.loads(json.dumps(record))

    def _asked(self, record: dict[str, Any] | None) -> bool:
        given = print_signoff.grant_from_record(record, tool="pipeline", file_name="part.gcode", printer_name="p3c")
        return print_signoff.a_person_asked_now(given)

    def test_it_is_that_persons_yes_now(self) -> None:
        watching = print_signoff.watch_for_a_start()
        try:
            assert self._asked(self._record())
        finally:
            print_signoff.stop_watching(watching)
            print_signoff.clear()

    def test_a_later_call_finds_only_a_stored_yes(self) -> None:
        watching = print_signoff.watch_for_a_start()
        record = self._record()
        print_signoff.stop_watching(watching)
        assert not self._asked(record)
        again = print_signoff.watch_for_a_start()
        try:
            assert not self._asked(record)
        finally:
            print_signoff.stop_watching(again)
            print_signoff.clear()

    def test_a_plate_this_call_built_from_the_approved_part_is_that_print(self) -> None:
        """Copies in several colors, or objects laid out on one plate."""
        watching = print_signoff.watch_for_a_start()
        try:
            print_signoff.grant("multi_color_copies", "part.stl", "p3c", source="user_elicited", door="stage")
            print_signoff.grant("multi_color_copies", "plate.3mf", "p3c", source="derived", door="stage")
            assert self._asked(print_signoff.record_for(print_signoff.current()))
        finally:
            print_signoff.stop_watching(watching)
            print_signoff.clear()

    @pytest.mark.parametrize("source", ["standing_window", "always_allow", "ci_bypass"])
    def test_a_plate_built_on_a_yes_nobody_gave_now_is_not(self, source) -> None:
        watching = print_signoff.watch_for_a_start()
        try:
            print_signoff.grant("multi_color_copies", "part.stl", "p3c", source=source, door="stage")
            plate_yes = print_signoff.grant("multi_color_copies", "plate.3mf", "p3c", source="derived", door="stage")
            assert not print_signoff.a_person_asked_now(plate_yes)
        finally:
            print_signoff.stop_watching(watching)
            print_signoff.clear()

    def test_the_queue_never_takes_it_as_asked_now(self) -> None:
        watching = print_signoff.watch_for_a_start()
        try:
            assert not self._asked(print_signoff.handed_to_the_queue(self._record()))
        finally:
            print_signoff.stop_watching(watching)
            print_signoff.clear()


def test_the_record_of_what_starts_is_one_place() -> None:
    assert {"bambu_p3c"} == several_filaments.MODELS and several_filaments.MOST_COLORS == 5


# ---------------------------------------------------------------------------
# The whole conversation: one yes, the real spools in the question
# ---------------------------------------------------------------------------


class TestThePersonIsAsked:
    @pytest.fixture
    def shop(self, port, monkeypatch, tmp_path):
        from tests._approval_bench import PRINTER, open_shop, reset

        self.adapter = _adapter(report())
        yield open_shop(monkeypatch, tmp_path, **{PRINTER: self.adapter})
        reset()

    def test_one_yes_names_every_spool_and_starts_the_print(self, shop, tmp_path, monkeypatch) -> None:
        from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer

        asked: list[str] = []

        async def _person(ctx, message, **_kw):
            asked.append(message)
            return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
        monkeypatch.setattr(server, "ask_user_to_confirm", _person)
        path = str(plate(tmp_path / "logo.gcode.3mf", FIVE, grams=[0.2, 0.8, 23.4, 0.2, 0.2]))
        shop.upload(path)
        started = shop.call("start_print", file_name=Path(path).name, preview_token=shop.token(path))
        assert started.get("success") is True, started
        [question] = asked
        for spool in ("white PLA from slot 2", "black PLA from slot 3", "orange PLA from slot 1",
                      "red PLA from slot 5", "gray PLA from slot 4"):
            assert spool in question, question
        assert "no loaded slot" not in question
        assert [s["ams_mapping"] for s in starts(self.adapter)] == [PRINTERS_ECHO["ams_mapping"]]

    def test_a_slot_nobody_picked_a_color_for_is_never_called_gray(self, port, tmp_path, monkeypatch) -> None:
        from kiln.print_consent import slice_facts_words

        adapter = _adapter(report(s4=_UNPICKED_SLOT))
        path = plate(tmp_path / "own.gcode.3mf", [WHITE, GRAY])
        with _Tools(adapter):
            facts = server._slice_facts("start_print", str(path), None, {"ams_mapping": [133, 135]})
        assert "PLA from slot 4" in slice_facts_words(facts) and "gray" not in slice_facts_words(facts)

    def test_nobody_is_asked_for_a_yes_to_a_print_kiln_has_a_question_about(self, shop, tmp_path) -> None:
        self.adapter._last_status = report(s4=_UNPICKED_SLOT)
        path = str(plate(tmp_path / "gray.gcode.3mf", [WHITE, GRAY]))
        shop.upload(path)
        held = shop.call("start_print", file_name=Path(path).name, preview_token=shop.token(path))
        assert not shop.codes and not starts(self.adapter)
        assert held["error"]["code"] == ASK_CODE and "Nobody has picked a color for slot 4" in held["error"]["message"]
        # The person says slot 4: now they are asked, once, and the start names it.
        mapping = [133, 135]
        shop.call("start_print", file_name=Path(path).name, preview_token=shop.token(path), ams_mapping=mapping)
        shop.type_the_code()
        started = shop.call("start_print", file_name=Path(path).name, preview_token=shop.token(path), ams_mapping=mapping)
        assert started.get("success") is True, started
        assert starts(self.adapter)[0]["ams_mapping"] == mapping


class TestWhatKilnSaysOfTheUnit:
    def test_the_unit_goes_by_its_own_name(self) -> None:
        from kiln.multi_material import multi_material_status

        unit = multi_material_status(_adapter(report()))
        assert unit.label == "Bambu AMS 3P" and unit.driven_by_kiln
        assert unit.describe() == "Kiln sees a 7-slot Bambu AMS 3P (5 loaded) and routes filament changes to it."

    def test_the_terminal_lists_the_slots_by_the_numbers_on_the_printer(self) -> None:
        from kiln.cli import main as cli_main

        adapter = _adapter(report(s4=_UNPICKED_SLOT))
        with mock.patch.object(cli_main, "_get_adapter_from_ctx", return_value=adapter):
            said = CliRunner().invoke(cli_main.cli, ["ams"]).output
        assert "AMS 3P:" in said and "Slot 1 (tray 132): PLA (#F99963)" in said, said
        assert "Slot 4 (tray 135): PLA (no color picked on the printer yet)" in said

    def test_an_estimate_no_longer_calls_its_tool_changes_unproven(self, monkeypatch) -> None:
        from kiln import pre_estimate

        row = {"tool_change": {"tool_change_seconds": 4, "tool_changer": "tool_changer"}}
        monkeypatch.setattr(pre_estimate, "_profile_row", lambda printer_id: row)
        assert pre_estimate._get_printer_tool_change("bambu_p3c")["hardware_unverified"] is False
        assert pre_estimate._get_printer_tool_change("prusa_xl")["hardware_unverified"] is True


# ---------------------------------------------------------------------------
# While it prints
# ---------------------------------------------------------------------------


class TestWhilePrinting:
    def _state(self, code: int, gcode_state: str = "PAUSE") -> Any:
        adapter = _adapter({**report(), "gcode_state": gcode_state, "print_error": code})
        return adapter, adapter.get_state()

    @pytest.mark.parametrize("code, slot", [(0x2A028011, 3), (0x2A008006, 1), (0x2A04801A, 5), (0x2A018005, 2)])
    def test_a_slot_that_ran_out_is_a_pause_that_names_it(self, code, slot) -> None:
        from kiln.printers.bambu import read_bambu_fault
        from kiln.printers.base import PrinterStatus

        _adapter_, state = self._state(code)
        assert state.state is PrinterStatus.PAUSED and state.pause_kind == "filament"
        said = read_bambu_fault(f"{code:08X}", kind="print_error", wait=False)
        assert f"slot {slot} ran out" in said.reading
        assert f"Load filament in slot {slot}" in f"{said.remedy} {state.fault_remedy}"

    @pytest.mark.parametrize("code, tool", [
        (0x2A028041, "tool 3"), (0x2A008046, "tool 1"), (0x2A038032, "tool 4"), (0x0300405A, "a tool"),
    ])
    def test_a_tool_it_could_not_pick_up_is_said_and_never_resumed_from_here(self, code, tool) -> None:
        from kiln.printers.bambu import read_bambu_fault

        adapter, state = self._state(code)
        assert f"couldn't pick up {tool}" in read_bambu_fault(f"{code:08X}", kind="print_error", wait=False).reading
        assert state.pause_kind is None
        answer = adapter._resume_print_impl()
        assert not answer.success and f"couldn't pick up {tool}" in answer.message
        sent = [json.loads(c.args[1]).get("print", {}).get("command") for c in adapter._mqtt_client.publish.call_args_list]
        assert "resume" not in sent

    def test_a_print_paused_for_filament_or_a_door_still_resumes(self) -> None:
        for code in (0x2A028011, 0x03008042, 0):
            adapter, _state = self._state(code)
            assert adapter._resume_print_impl().success, hex(code)

    def test_pause_and_cancel_are_sent_whatever_the_tools_are_doing(self) -> None:
        adapter, _state = self._state(0, "RUNNING")
        adapter._last_status["stg_cur"] = 4
        assert adapter.pause_print().success and adapter.cancel_print().success
        sent = [json.loads(c.args[1]).get("print", {}).get("command") for c in adapter._mqtt_client.publish.call_args_list]
        assert "pause" in sent and "stop" in sent
