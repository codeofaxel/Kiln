"""A print in several colors starts on a printer whose filament slots each feed
a tool of their own.

The report has five spools loaded, and :data:`FIVE_SLOTS` is where the
five-color file's filaments come from.
Everything here goes through the registered tools or the terminal: the
slots Kiln picks by itself, the start it sends, every refusal before anything
is sent, the words the person reads, and the starts nobody is there for.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from click.testing import CliRunner

from kiln import print_signoff, server, several_filaments
from kiln.printers.bambu import BambuAdapter
from kiln.quoted_text import fence
from kiln.server import _ASKS_FOR_THIS_PLATE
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
from tests.test_bambu_one_color_start_by_slot import _adapter as _quiet_adapter
from tests.test_bambu_one_color_start_by_slot import (  # noqa: F401 -- fixtures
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

#: The slots that file's filaments are loaded in, as a start names them.
FIVE_SLOTS = {
    "ams_mapping": [133, 134, 132, 136, 135],
    "ams_mapping2": [
        {"ams_id": 33, "slot_id": 1}, {"ams_id": 33, "slot_id": 2}, {"ams_id": 33, "slot_id": 0},
        {"ams_id": 33, "slot_id": 4}, {"ams_id": 33, "slot_id": 3},
    ],
}
#: What names one job: a start's own number, and its file.
ONE_JOBS_OWN = {"sequence_id", "subtask_name", "file", "url", "md5"}


def _is_the_five_color_start(sent: dict[str, Any], folder: Path) -> None:
    """*sent* takes the five slots, carries Kiln's recorded start options, and
    is otherwise the start the same printer gets for one color."""
    from kiln.printers import bambu, print_gate

    assert {key: sent.get(key) for key in FIVE_SLOTS} == FIVE_SLOTS
    recorded = {name: on for name, on in print_gate._START_FLAG_DEFAULTS.items() if name in sent}
    assert recorded and {name: sent[name] for name in recorded} == recorded
    assert [v for v in sent.values() if v == bambu._NOZZLE_OFFSET_AUTO] == [bambu._NOZZLE_OFFSET_AUTO]
    adapter = _adapter(report())
    result = _start(plate(folder / "one.gcode.3mf", [WHITE]), adapter)
    assert result.get("success"), result
    [one] = starts(adapter)
    assert set(sent) == set(one)
    shared = set(sent) - set(FIVE_SLOTS) - ONE_JOBS_OWN
    assert {key: sent[key] for key in shared} == {key: one[key] for key in shared}
    assert sent["use_ams"] is True and sent["param"] == "Metadata/plate_1.gcode"


def _push(adapter: BambuAdapter, status: dict[str, Any]) -> None:
    """The printer sends *status* as a report."""
    message = mock.Mock(payload=json.dumps({"print": {"command": "push_status", **status}}).encode())
    adapter._on_message(None, None, message)


def _adapter(status: dict[str, Any], **identity: Any) -> BambuAdapter:
    """A printer that has just reported *status*."""
    adapter = _quiet_adapter({}, **identity)
    _push(adapter, status)
    return adapter


def _start(path: Path, adapter: BambuAdapter, **arguments: Any) -> dict[str, Any]:
    """Upload the file and start it through the registered tools; the person
    is shown the plate and its slots in the dialog and says yes."""
    from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer
    from tests._approval_bench import PRINTER, open_shop, reset

    async def _person(_ctx: Any, _message: str, **_kw: Any) -> DialogAnswer:
        return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

    with pytest.MonkeyPatch.context() as patch:
        shop = open_shop(patch, Path(tempfile.mkdtemp(dir=path.parent)), **{PRINTER: adapter})
        patch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        patch.setattr("kiln.screen_code.host_dialog_hook", lambda *_a, **_k: None)
        patch.setattr(server, "ask_user_to_confirm", _person)
        try:
            shop.upload(str(path))
            return shop.call("start_print", file_name=path.name, preview_token=shop.token(str(path)), **arguments)
        finally:
            reset()


def _message(result: dict[str, Any]) -> str:
    error = result.get("error")
    return error["message"] if isinstance(error, dict) else str(result.get("message") or "")


def _code(result: dict[str, Any]) -> str:
    return str((result.get("error") or {}).get("code") or "")


# ---------------------------------------------------------------------------
# The slots Kiln picks, and the start it sends
# ---------------------------------------------------------------------------


class TestTheStart:
    def test_the_five_color_start_is_a_one_color_start_with_five_slots(self, port, tmp_path: Path) -> None:
        adapter = _adapter(report())
        result = _start(plate(tmp_path / "test2.gcode.3mf", FIVE), adapter)
        assert result.get("success"), result
        [sent] = starts(adapter)
        _is_the_five_color_start(sent, tmp_path)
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

    @pytest.mark.parametrize("model, serial", [("bambu_h2c", "31B00A000000001"), (None, "31B00A000000001")])
    def test_another_model_is_held_as_before(self, port, tmp_path, model, serial) -> None:
        adapter = _adapter(report(), model=model, serial=serial)
        left_only = plate(tmp_path / "other.gcode.3mf", [WHITE, BLACK], sides=[1, 1])
        result = _start(left_only, adapter, ams_mapping=[133, 134])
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
        for call in calls:
            assert call["arguments"].pop("printer_name") == "workshop"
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
        result = _start(path, adapter, **{k: v for k, v in again["arguments"].items() if k != "file_name"})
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
        assert _code(result) == NOT_YET_CODE and "Unplug the other unit" in _message(result)

    def test_a_file_kiln_cannot_read_is_never_started_on_a_guess(self) -> None:
        adapter = _adapter(report())
        result = adapter._start_print_impl("gone.gcode.3mf", use_ams=True, ams_mapping=[133, 134])
        assert not result.success and not starts(adapter) and "could not read" in result.message


class TestTheTerminal:
    def _print(self, path: Path, adapter: BambuAdapter, *more: str) -> Any:
        from kiln.cli import main as cli_main

        with mock.patch.object(cli_main, "_get_adapter_from_ctx", return_value=adapter), _Tools(adapter):
            return CliRunner().invoke(cli_main.cli, ["print", str(path), "--skip-preflight", *more], input="y\n")

    @pytest.mark.parametrize(("material", "sent"), [("PETG", False), ("PLA", True)])
    def test_a_slice_in_a_plastic_no_slot_holds_is_not_sent(self, port, tmp_path, material, sent) -> None:
        """`kiln slice --material PETG --print-after` stops where every slot
        holds PLA, and the same command for PLA goes on."""
        from kiln.cli import main as cli_main

        adapter = _adapter(report())
        sliced = plate(tmp_path / "part.gcode.3mf", [""], types=[material])  # a slice nobody picked a color for
        model = tmp_path / "part.stl"
        model.write_text("solid part\nendsolid part\n")
        plan = {
            "profile_path": None, "extra_args": [], "material": material, "printer_id": None,
            "support_style": None, "support_reason": None,
        }
        made = mock.Mock(output_path=str(sliced), message="Sliced", filament=None, nozzle=None)
        with mock.patch.object(cli_main, "_get_adapter_from_ctx", return_value=adapter), \
             mock.patch.object(cli_main, "_resolve_slice_plan", return_value=plan), \
             mock.patch.object(cli_main, "_cli_placed_slice", return_value=(made, {"plate": "unknown"})), \
             mock.patch.object(adapter, "upload_file", side_effect=RuntimeError("the file was sent")) as upload:
            said = CliRunner().invoke(cli_main.cli, [
                "slice", str(model), "--material", material, "--print-after", "--skip-validation",
            ])
        assert upload.called is sent, said.output
        assert said.exit_code == 1 and ("PETG" in said.output or sent), said.output

    def test_kiln_print_picks_the_slots_itself(self, port, tmp_path, monkeypatch) -> None:
        """The person at the terminal is shown the plate and its slots and says yes."""
        from kiln.preview_gate import get_preview_gate

        monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE")
        monkeypatch.setattr("kiln.cli.print_gate._person_is_present", lambda: True)
        adapter = _adapter(report())
        path = plate(tmp_path / "test2.gcode.3mf", FIVE)
        token = get_preview_gate().issue(str(path), door="stage").token
        said = self._print(path, adapter, "--preview-token", token)
        assert said.exit_code == 0, said.output
        assert "Plate 1" in said.output
        [sent] = starts(adapter)
        _is_the_five_color_start(sent, tmp_path)

    def test_it_asks_before_it_sends_the_file(self, port, tmp_path) -> None:
        adapter = _adapter(report(s4=_UNPICKED_SLOT))
        with mock.patch.object(adapter, "upload_file") as upload:
            said = self._print(plate(tmp_path / "ask.gcode.3mf", [WHITE, GRAY]), adapter)
        assert said.exit_code == 1 and not upload.called and not starts(adapter)
        assert "Nobody has picked a color for slot 4" in said.output and "slot 4 is tray 135" in said.output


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

    def _go(self, adapter: BambuAdapter, path: Path, source: str, *, bound: bool = True) -> Any:
        """Upload, then start under a yes of *source* to this exact file, plate and slots."""
        from kiln.resume_provenance import file_sha256

        assert adapter.upload_file(str(path)).success
        digest = file_sha256(path)
        binding = adapter.tool_slot_approval(str(path), 1, None) if bound else None
        print_signoff.grant(
            "test", path.name, "p3c", source=source, door="stage", yes_sha256=digest, preview_sha256=digest,
            approval_id=print_signoff.new_approval_id(), tool_slot_approval=binding,
        )
        try:
            return adapter.start_print(path.name, local_file_path=str(path))
        finally:
            print_signoff.clear()

    @pytest.mark.parametrize("source", [s for s in UNASKED if s != "resume"])
    def test_the_first_one_waits_for_a_person(self, rack, tmp_path, source) -> None:
        result = self._go(rack, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), source)
        assert not result.success and not starts(rack), result
        assert result.code == ATTENDED_CODE and "Ask Kiln to start it: Kiln shows the sliced plate" in result.message

    @pytest.mark.parametrize("source", [*UNASKED, *sorted(print_signoff.PERSON_NOW_SOURCES)])
    def test_no_yes_to_this_plate_and_its_slots_sends_nothing(self, rack, tmp_path, source) -> None:
        """A yes that does not name this exact file, plate and slots starts nothing, and a resume is no such yes."""
        for bound in ((False, True) if source == "resume" else (False,)):
            result = self._go(rack, plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]), source, bound=bound)
            assert not result.success and result.refused_before_send and not starts(rack), result
            # A resume is no yes to a new start, bound to a plate or not.
            wanted = {several_filaments.APPROVAL_CODE} | ({print_signoff.CODE_NOT_CONFIRMED} if bound else set())
            assert result.code in wanted and ("ask kiln to start" in result.message.lower() or "preview_token" in result.message), result

    @pytest.mark.parametrize("missing", ["approval_id", "door", "described", "picture"])
    def test_a_bound_yes_missing_one_fact_starts_nothing_even_after_one_came_out(
        self, rack, tmp_path, missing,
    ) -> None:
        """With a print in several colors already seen to finish here, a yes
        bound to this exact plate and spools still starts nothing when it has
        no id of its own (the queue's stored copy), no door, a door that only
        described the plate, or no picture."""
        from kiln.resume_provenance import file_sha256

        _finished(rack, grams=[2.0, 3.0])
        path = plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK])
        assert rack.upload_file(str(path)).success
        digest = file_sha256(path)
        facts = {
            "door": "stage", "yes_sha256": digest, "preview_sha256": digest,
            "approval_id": print_signoff.new_approval_id(),
            "tool_slot_approval": rack.tool_slot_approval(str(path), 1, None),
        }
        assert facts["tool_slot_approval"]
        if missing == "described":
            facts["door"] = "described"
        else:
            facts[{"picture": "preview_sha256"}.get(missing, missing)] = ""
        print_signoff.grant("test", path.name, "p3c", source="queued_job", **facts)
        try:
            result = rack.start_print(path.name, local_file_path=str(path))
        finally:
            print_signoff.clear()
        assert not result.success and result.refused_before_send and not starts(rack), result
        assert result.code == several_filaments.APPROVAL_CODE

    def test_one_yes_starts_one_print(self, rack, tmp_path) -> None:
        from kiln.resume_provenance import file_sha256

        path = plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK])
        assert rack.upload_file(str(path)).success
        digest, approval_id = file_sha256(path), print_signoff.new_approval_id()
        binding = rack.tool_slot_approval(str(path), 1, None)
        results = []
        for _ in range(2):
            print_signoff.grant(
                "test", path.name, "p3c", source="user_elicited", door="stage", yes_sha256=digest,
                preview_sha256=digest, approval_id=approval_id, tool_slot_approval=binding,
            )
            try:
                results.append(rack.start_print(path.name, local_file_path=str(path)))
            finally:
                print_signoff.clear()
            _push(rack, report())
        assert results[0].success, results[0]
        assert not results[1].success and results[1].refused_before_send, results[1]
        assert [s["ams_mapping"] for s in starts(rack)] == [[133, 134]]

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
            rack._kiln_registered_name = "p3c"  # type: ignore[attr-defined]
        else:
            assert self._go(rack, first, "user_elicited").success
        _push(rack, report())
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

    def test_the_queue_waits_only_where_waiting_can_start_it(self) -> None:
        from kiln.scheduler import PERSON_NOW_CODES, START_WAIT_CODES

        assert {ATTENDED_CODE, several_filaments.PRINTER_HOLD_CODE} <= START_WAIT_CODES
        assert several_filaments.APPROVAL_CODE in PERSON_NOW_CODES
        assert not PERSON_NOW_CODES & START_WAIT_CODES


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
    most = {model: several_filaments.box_of(model).most_colors for model in several_filaments.MODELS}
    assert most == {"bambu_p3c": 5, "bambu_h3c": 8}


# ---------------------------------------------------------------------------
# The whole conversation: one yes, the real spools in the question
# ---------------------------------------------------------------------------


class TestThePersonIsAsked:
    @pytest.fixture
    def shop(self, port, monkeypatch, tmp_path):
        from tests._approval_bench import PRINTER, open_shop, reset

        self.adapter = _adapter(report())
        from kiln.queue import PrintQueue

        monkeypatch.setattr(server, "_queue", PrintQueue(db_path=str(tmp_path / "queue.db")))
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
        assert [s["ams_mapping"] for s in starts(self.adapter)] == [FIVE_SLOTS["ams_mapping"]]

    @pytest.mark.parametrize("colors", [[WHITE, BLACK], [WHITE]], ids=["two-colors", "one-color"])
    def test_a_standing_window_asks_about_a_plate_of_several_colors_only(
        self, shop, tmp_path, monkeypatch, colors,
    ) -> None:
        """A standing window answers for a print in one color.  On a printer
        that has not finished one yet, a print from several tool slots is
        asked about once, with the window named, and starts on that one yes: never a refusal that sends the
        person back to the call that was just refused."""
        from kiln import consent_windows
        from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer
        from tests._approval_bench import PRINTER

        asked: list[str] = []

        async def _person(ctx, message, **_kw):
            asked.append(message)
            return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
        monkeypatch.setattr(server, "ask_user_to_confirm", _person)
        with monkeypatch.context() as here:
            here.setattr(consent_windows, "person_at_terminal", lambda: True)
            consent_windows.open_window(seconds=3600, scope=(PRINTER,))
        path = str(plate(tmp_path / "window.gcode.3mf", colors))
        shop.upload(path)
        started = shop.call("start_print", file_name=Path(path).name, preview_token=shop.token(path))
        assert started.get("success") is True, started
        assert len(starts(self.adapter)) == 1
        if len(colors) == 1:
            assert asked == []
            return
        [question] = asked
        assert "this printer hasn't finished a print in several colors through Kiln yet" in question
        assert "white PLA from slot 2" in question and "black PLA from slot 3" in question

    @staticmethod
    def _permission(monkeypatch, kind: str) -> None:
        """A standing permission for the printer on this computer: a window, or always allow (its
        look at the bed stood in as clear)."""
        from kiln import consent_windows, plate_state
        from tests._approval_bench import PRINTER

        with monkeypatch.context() as here:
            here.setattr(consent_windows, "person_at_terminal", lambda: True)
            here.setattr(consent_windows, "always_allow_is_yours", lambda: True)
            if kind == "window":
                consent_windows.open_window(seconds=3600, scope=(PRINTER,))
            else:
                consent_windows.open_always(printer_name=PRINTER, typed_name=PRINTER, told_no_camera=True)
        monkeypatch.setattr(consent_windows, "always_allow_is_yours", lambda: True)
        monkeypatch.setattr(consent_windows, "look_at_bed", lambda name: plate_state.UnaskedStartLook("clear", "printer"))

    @staticmethod
    def _account(monkeypatch, path: str, kind: str) -> list[str]:
        """The signed-in account holds *kind* for this print (its answer stood in); returns the
        asks this computer puts to the account."""
        import time

        from kiln import bridge_client
        from kiln.resume_provenance import file_sha256

        answer = bridge_client.AccountAnswer(
            allowed=True, kind=kind, id="auth-1", grantor="account:someone", expires_at=time.time() + 3600,
            issued_at=time.time(),
        )
        digest = file_sha256(Path(path))
        monkeypatch.setattr(server, "_read_the_account", lambda _f, _a: (digest, answer))
        monkeypatch.setattr(bridge_client, "record_start", lambda **_kw: "event-1")
        from kiln import consent_windows, plate_state

        monkeypatch.setattr(consent_windows, "look_at_bed", lambda name: plate_state.UnaskedStartLook("clear", "printer"))
        posted: list[str] = []

        async def _ask(tool_name, file_value, *_a, **_k):
            posted.append(file_value)
            return ""

        monkeypatch.setattr(server, "_ask_the_account", _ask)
        return posted

    @pytest.mark.parametrize("colors", [[WHITE, BLACK], [WHITE]], ids=["two-colors", "one-color"])
    @pytest.mark.parametrize("kind", ["machine_always", "machine_window", "approval"])
    def test_a_yes_the_account_holds_asks_about_the_plate_and_starts_it(
        self, shop, tmp_path, monkeypatch, kind, colors,
    ) -> None:
        """Always allow, a window or an approval held by the signed-in account answers for a print
        in one color as before; a print from several tool slots is asked about once, on its plate
        and spools, with the account's yes named, and starts on that one yes."""
        from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer

        asked: list[str] = []

        async def _person(ctx, message, **_kw):
            asked.append(message)
            return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
        monkeypatch.setattr(server, "ask_user_to_confirm", _person)
        path = str(plate(tmp_path / "account.gcode.3mf", colors))
        shop.upload(path)
        self._account(monkeypatch, path, kind)
        started = shop.call("start_print", file_name=Path(path).name, preview_token=shop.token(path))
        assert started.get("success") is True, started
        if len(colors) == 1:
            assert asked == [] and len(starts(self.adapter)) == 1
            return
        [question] = asked
        why = "needs a permission given for this printer" if kind == "machine_window" else _ASKS_FOR_THIS_PLATE
        assert "Kiln account:" in question and why in question, question
        assert "white PLA from slot 2" in question and "black PLA from slot 3" in question
        assert [s["ams_mapping"] for s in starts(self.adapter)] == [[133, 134]]

    @pytest.mark.parametrize("kind", ["window", "always", "machine_always", "machine_window", "approval"])
    def test_with_no_dialog_the_code_on_the_screen_carries_the_plate_and_starts_it(
        self, shop, tmp_path, monkeypatch, kind,
    ) -> None:
        """An app that draws no dialog, with a standing permission on (this computer's or the
        account's): the code is shown beside the plate and spools, the reply says what is on the
        screen and what to do with it, nothing starts until the code is typed, and then it starts
        once on those spools.  Nothing is put to the account, whose yes cannot start it."""
        path = str(plate(tmp_path / "coded.gcode.3mf", [WHITE, BLACK]))
        shop.upload(path)
        if kind in ("window", "always"):
            self._permission(monkeypatch, kind)
            posted: list[str] = []
        else:
            posted = self._account(monkeypatch, path, kind)
        first = shop.call("start_print", file_name=Path(path).name, preview_token=shop.token(path))
        said = first["error"]["message"]
        assert first["error"]["code"] == "PREVIEW_NOT_CONFIRMED", first
        assert "code was just shown" in said and "give_print_code" in said, said
        assert "does not cover a print in several colors" in said and not said.startswith("Kiln did not start"), said
        assert "To stop being asked" not in said and "couldn't send this approval" not in said, said
        assert "consent window" not in said, said  # a window does not start this print either
        assert "2h or today" not in said, said
        assert starts(self.adapter) == [] and posted == []
        [banner] = shop.banners
        assert "Plate 1." in banner and "white PLA from slot 2" in banner and "black PLA from slot 3" in banner, banner
        assert "2h" not in banner and "without asking" not in banner, banner
        shop.type_the_code()
        started = shop.call("start_print", file_name=Path(path).name, preview_token=shop.token(path))
        assert started.get("success") is True, started
        assert [s["ams_mapping"] for s in starts(self.adapter)] == [[133, 134]]

    def _queue_two_jobs(
        self, shop, tmp_path, monkeypatch, first: list[str], *, named: bool, copy: bool = True, read_back: str = "always",
        then_one: bool = True, asked: list[str] | None = None,
    ):
        """Queue *first* and, with *then_one*, a print in one color after it through ``submit_job``,
        the person saying yes in the dialog, and run the queue.  *copy* false leaves this computer with no copy of the
        first file; the printer hands its own back ``always``, only ``at_turn`` (not while it is
        added) or ``never``.  Returns ``(first_add, jobs, tried)``."""
        from kiln.events import EventBus
        from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer
        from kiln.scheduler import JobScheduler
        from tests._approval_bench import PRINTER

        async def _person(ctx, message, **_kw):
            if asked is not None:
                asked.append(message)
            return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
        monkeypatch.setattr(server, "ask_user_to_confirm", _person)
        tried: list[str] = []
        real_start = self.adapter.start_print

        def _start(file_name, **kw):
            tried.append(os.path.basename(file_name))
            return real_start(file_name, **kw)

        monkeypatch.setattr(self.adapter, "start_print", _start)
        held: dict[str, bytes] = {}
        hands_back = {"now": read_back == "always"}
        monkeypatch.setattr(
            self.adapter, "read_print_file",
            lambda name: held.get(os.path.basename(name)) if hands_back["now"] else None,
        )
        target = {"printer_name": PRINTER} if named else {}
        adds = []
        for name, colors in (("first.gcode.3mf", first), ("next.gcode.3mf", [WHITE]))[: 2 if then_one else 1]:
            path = str(plate(tmp_path / name, colors))
            shop.upload(path)
            held[name] = Path(path).read_bytes()
            token = shop.token(path)
            if name == "first.gcode.3mf" and not copy:
                server._UPLOADED_FROM.pop(name, None)
                Path(path).unlink()
            adds.append(shop.call("submit_job", file_name=name, preview_token=token, **target))
        hands_back["now"] = read_back != "never"
        queue = server._get_queue()
        scheduler = JobScheduler(queue, server._get_registry(), EventBus(), poll_interval=0.01)
        for _ in range(4):
            scheduler.tick()
        return adds[0], [queue.get_job(a.get("job_id")) if a.get("job_id") else None for a in adds], tried

    @pytest.mark.parametrize("named", [True, False], ids=["printer-named", "no-printer-named"])
    def test_a_queued_print_in_several_colors_ends_once_and_the_next_job_prints(
        self, shop, tmp_path, monkeypatch, named,
    ) -> None:
        """A print in several colors that reaches the queue (a file whose copy could not be read
        while it was added, named for a printer or for none) ends at its turn, once: tried
        once, nothing sent for it, the sentence says how to start it, and the next job prints."""
        from kiln.queue import JobStatus

        added, (two, one), tried = self._queue_two_jobs(
            shop, tmp_path, monkeypatch, [WHITE, BLACK], named=named, copy=False, read_back="at_turn",
        )
        assert added.get("success") is True, added
        assert two.status is JobStatus.FAILED, two
        assert two.error.startswith("Kiln did not start first.gcode.3mf:"), two.error
        assert "needs a yes to this sliced plate" in two.error and "Nothing was sent to the printer" in two.error
        assert "ask kiln to start" in two.error.lower(), two.error
        assert tried.count("first.gcode.3mf") == 1, tried
        assert one.status in (JobStatus.PRINTING, JobStatus.COMPLETED), one  # the stand-in reports idle again
        assert [s["param"] for s in starts(self.adapter)] == ["Metadata/plate_1.gcode"]

    @pytest.mark.parametrize("read_back", ["always", "at_turn", "never"])
    def test_a_print_in_one_color_kiln_holds_no_copy_of_is_queued_as_before(
        self, shop, tmp_path, monkeypatch, read_back,
    ) -> None:
        """A file this computer holds no copy of is never called a print in several colors: it is
        queued as before.  At its turn the printer's own copy is read and it starts; when the
        printer cannot hand it back, Kiln says it has no copy of the file, and starts nothing."""
        from kiln.queue import JobStatus

        added, (first,), tried = self._queue_two_jobs(
            shop, tmp_path, monkeypatch, [WHITE], named=True, copy=False, read_back=read_back, then_one=False,
        )
        assert added.get("success") is True, added
        assert "several colors" not in json.dumps([first.error, first.metadata.get("waiting")], default=str)
        if read_back == "never":
            assert first.status is JobStatus.QUEUED and starts(self.adapter) == [], first
            return
        assert first.status in (JobStatus.PRINTING, JobStatus.COMPLETED), first
        assert tried.count("first.gcode.3mf") == 1, tried
        assert [s["param"] for s in starts(self.adapter)] == ["Metadata/plate_1.gcode"]

    @pytest.mark.parametrize("color", [WHITE, BLACK, ORANGE], ids=["white", "black", "orange"])
    def test_a_queued_print_in_one_color_is_sent_from_the_spool_its_question_named(
        self, shop, tmp_path, monkeypatch, color,
    ) -> None:
        """The slot the person is asked about for a queued print in one color is the slot the
        printer is sent."""
        import re

        from kiln.queue import JobStatus

        asked: list[str] = []
        added, (job,), _tried = self._queue_two_jobs(
            shop, tmp_path, monkeypatch, [color], named=True, then_one=False, asked=asked,
        )
        assert added.get("success") is True and job.status in (JobStatus.PRINTING, JobStatus.COMPLETED), job
        [question] = asked
        named = [int(n) for n in re.findall(r"from slot (\d)", question)]
        assert len(named) == 1 and [131 + named[0]] == starts(self.adapter)[0]["ams_mapping"], (
            question, starts(self.adapter),
        )

    @pytest.mark.parametrize("case", ["one-color", "two-colors", "no-copy", "unreadable"])
    def test_only_a_file_read_as_several_colors_is_held_back_when_it_is_added(self, shop, tmp_path, case) -> None:
        """What the queue and a watched folder ask when a file is added: a file Kiln has no copy of,
        or cannot read, is never called a print in several colors."""
        path = tmp_path / "added.gcode.3mf"
        if case == "unreadable":
            path.write_bytes(b"not a sliced plate")
        else:
            plate(path, [WHITE, BLACK] if case == "two-colors" else [WHITE])
        held = several_filaments.queue_refusal(self.adapter, path.name, None if case == "no-copy" else str(path))
        if case == "two-colors":
            assert held is not None and held["code"] == several_filaments.APPROVAL_CODE
            assert held["reason"].startswith("Kiln did not add added.gcode.3mf to the queue:"), held
            return
        assert held is None, held

    def test_a_plate_of_copies_in_several_colors_ends_once_naming_the_part(self, shop, tmp_path, monkeypatch) -> None:
        """A queued run of copies whose next plate slices to several colors ends at its first
        refusal: sliced once, nothing sent, and the sentence names the person's part, not the
        plate Kiln sliced, and the one thing to ask."""
        import shutil

        import trimesh

        from kiln.events import EventBus
        from kiln.monitor_twin import note_sliced
        from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer
        from kiln.queue import JobStatus
        from kiln.scheduler import JobScheduler
        from kiln.slicer import SliceResult
        from tests._approval_bench import PRINTER

        async def _person(ctx, message, **_kw):
            return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
        monkeypatch.setattr(server, "ask_user_to_confirm", _person)
        one = plate(tmp_path / "one.gcode.3mf", [WHITE])
        shop.upload(str(one))
        queued_one = shop.call("submit_job", file_name=one.name, printer_name=PRINTER, preview_token=shop.token(str(one)))
        queue = server._get_queue()
        signoff = (queue.get_job(queued_one["job_id"]).metadata or {}).get("preview_signoff")
        queue.cancel(queued_one["job_id"])
        made = plate(tmp_path / "made.gcode.3mf", [WHITE, BLACK])
        sliced: list[str] = []

        def _slice(path, **_kw):
            sliced.append(path)
            target = tmp_path / f"plate_{len(sliced)}.gcode.3mf"
            shutil.copyfile(made, target)
            note_sliced(path, str(target))
            return SliceResult(success=True, output_path=str(target), slicer="stand-in", message="sliced")

        monkeypatch.setattr("kiln.slicer.slice_file", _slice)
        monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *a, **k: None)
        monkeypatch.setattr(server, "_map_printer_hint_to_profile_id", lambda *a, **k: None)
        monkeypatch.setattr(server, "preflight_check", lambda *a, **k: {"ready": True, "summary": "ready"})
        model = tmp_path / "bracket.stl"
        trimesh.creation.box(extents=(20, 20, 5)).export(model)
        queued = server._queue_fill_rest(
            str(model), 2, printer_name=PRINTER, printer_id=None, overrides=None, slicer_path=None,
            spacing_mm=10.0, signoff=signoff,
        )
        scheduler = JobScheduler(queue, server._get_registry(), EventBus(), poll_interval=0.01, retry_backoff_base=0.0)
        scheduler._spawn = lambda work: work()
        for _ in range(10):
            scheduler.tick()
        job = queue.get_job(queued["job_id"])
        assert job.status is JobStatus.FAILED, job
        assert len(sliced) == 1, sliced
        assert starts(self.adapter) == []
        assert job.error.count(fence("bracket.stl")) == 2, "the part's own name is quoted, not read as words"
        assert "plate_" not in job.error, job.error
        assert "Nothing was sent to the printer" in job.error and "ask Kiln to print" in job.error, job.error

    @pytest.mark.parametrize("named", [True, False], ids=["printer-named", "no-printer-named"])
    def test_a_print_in_several_colors_is_refused_before_anyone_is_asked_to_queue_it(
        self, shop, tmp_path, monkeypatch, named,
    ) -> None:
        """Adding a print in several colors to the queue is refused before the person is asked
        anything, in the sentence that says how to start it; nothing is queued.  With no printer
        named, the sentence says Kiln cannot tell whose spools it would use, and to name one."""
        from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer
        from tests._approval_bench import PRINTER

        asked: list[str] = []

        async def _person(ctx, message, **_kw):
            asked.append(message)
            return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

        monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
        monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *a, **k: None)
        monkeypatch.setattr(server, "ask_user_to_confirm", _person)
        two_path = str(plate(tmp_path / "two.gcode.3mf", [WHITE, BLACK]))
        shop.upload(two_path)
        target = {"printer_name": PRINTER} if named else {}
        held = shop.call("submit_job", file_name="two.gcode.3mf", preview_token=shop.token(two_path), **target)
        said = held["error"]["message"]
        assert asked == [] and not shop.codes, asked
        assert held["error"]["code"] == several_filaments.APPROVAL_CODE
        assert said.startswith("Kiln did not add two.gcode.3mf to the queue:"), said
        assert "ask Kiln to start two.gcode.3mf" in said, said
        if named:
            assert "cannot be started from the queue" in said and "Nothing was sent to the printer" in said
            assert "The file is at " in said
        else:
            assert "names no printer" in said and f"on {PRINTER}" in said and "name that printer" in said, said
        assert server._get_queue().list_jobs() == []
        assert starts(self.adapter) == []

    def test_a_watched_folder_says_once_that_a_person_must_start_it_and_goes_on(
        self, shop, tmp_path, monkeypatch,
    ) -> None:
        """A file in several colors dropped in a watched folder is sent once,
        refused once with the sentence that says how to start it, never sent
        again, and the next dropped file for the printer still prints."""
        import time

        import kiln.cli.main as cli_main
        import kiln.cli.print_gate as cli_gate

        drop = tmp_path / "drop"
        drop.mkdir()
        plate(drop / "a_two.gcode.3mf", [WHITE, BLACK])
        plate(drop / "b_one.gcode.3mf", [WHITE])
        uploads: list[str] = []
        real_upload = self.adapter.upload_file

        def _upload(path):
            uploads.append(Path(path).name)
            return real_upload(path)

        monkeypatch.setattr(self.adapter, "upload_file", _upload)
        from tests._approval_bench import PRINTER

        monkeypatch.setattr(cli_main, "_load_fleet_adapters", lambda printer_filter=None: ({PRINTER: self.adapter}, []))
        monkeypatch.setattr(cli_main, "_route_printer_for_job", lambda **kw: (PRINTER, None, None))
        monkeypatch.setattr(cli_gate, "confirm_standing_auto_print_at_terminal", lambda **kw: None)
        done = {"n": 0}

        def _sleep(_seconds):
            done["n"] += 1
            if done["n"] >= 4:
                raise KeyboardInterrupt

        monkeypatch.setattr(time, "sleep", _sleep)
        result = CliRunner().invoke(
            cli_main.cli, ["ingest", "watch", "--dir", str(drop), "--auto-queue", "--printer", PRINTER],
        )
        assert result.exit_code == 0, result.output
        said = result.output
        assert said.count("Kiln did not add a_two.gcode.3mf to the queue") == 1, said
        assert "ask Kiln to start a_two.gcode.3mf" in said and "Waiting:" not in said
        assert uploads.count("a_two.gcode.3mf") == 0, uploads
        assert f"Dispatched: b_one.gcode.3mf -> {PRINTER}" in said, said
        assert [s["command"] for s in starts(self.adapter)] == ["project_file"]

    def test_a_slot_nobody_picked_a_color_for_is_never_called_gray(self, port, tmp_path, monkeypatch) -> None:
        from kiln.print_consent import slice_facts_words

        adapter = _adapter(report(s4=_UNPICKED_SLOT))
        path = plate(tmp_path / "own.gcode.3mf", [WHITE, GRAY])
        with _Tools(adapter):
            facts = server._slice_facts("start_print", str(path), None, {"ams_mapping": [133, 135]})
        assert "PLA from slot 4" in slice_facts_words(facts) and "gray" not in slice_facts_words(facts)

    def test_nobody_is_asked_for_a_yes_to_a_print_kiln_has_a_question_about(self, shop, tmp_path) -> None:
        _push(self.adapter, report(s4=_UNPICKED_SLOT))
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
