"""A person away from the printer can say its bed is empty, and only they can.

A print sent from the web or an AI app meets the record of what is on the
bed.  The computer says there is something to ask, the person answers on
their approval of that print, and the answer counts for the record they were
asked about and no other.  A window, a delegation, an argument, a yes that has
run out, a printer at work or an answer about an earlier record changes
nothing: the print is refused as before.
"""

from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from kiln import bridge_client, plate_state
from kiln.bridge_client import BED_IS_CLEAR, BED_QUESTION, BRIDGE_REFUSED_CODE, AskCard, handle_relay_request, with_bed_question
from kiln.outbound_guard import scrub_relayed
from kiln.plugins import slicer_tools
from kiln.printers.base import PrinterState, PrinterStatus

SERIAL = "01P00A000000001"
PART = "gear_ornament_v2.3mf"


def _reading(state: PrinterStatus, **more) -> PrinterState:
    return PrinterState(connected=True, state=state, tool_temp_actual=24.0, **more)


@pytest.fixture
def machine(tmp_path, monkeypatch):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    found = SimpleNamespace(name="bambu", serial=SERIAL, _printer_model="bambu_p1s", now=_reading(PrinterStatus.IDLE))

    def get_state():
        if isinstance(found.now, Exception):
            raise found.now
        return found.now

    found.get_state = get_state
    monkeypatch.setattr("kiln.server._resolve_adapter", lambda name=None: found)
    return found


@pytest.fixture
def make(tmp_path):
    """The saved make a relayed print is of: a 10 mm cube."""
    path = tmp_path / "cube.stl"
    top, low = 10.0, 0.0
    corners = [(x, y, z) for x in (low, top) for y in (low, top) for z in (low, top)]
    faces = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1), (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]
    lines = ["solid cube"]
    for face in faces:
        lines += ["facet normal 0 0 0", "outer loop"]
        lines += [f"vertex {corners[i][0]} {corners[i][1]} {corners[i][2]}" for i in face]
        lines += ["endloop", "endfacet"]
    path.write_text("\n".join([*lines, "endsolid cube", ""]))
    return str(path)


def _last_print_on_record(machine) -> dict:
    plate_state.mark_occupied(machine, plate_state.PlateJob(file=PART, footprint_mm=[10, 10, 90, 90], max_z_mm=9.0))
    asked = plate_state.question_for_away(machine)
    assert asked
    return asked


def _approval(make: str, **more) -> dict:
    with open(make, "rb") as fh:
        sha = hashlib.sha256(fh.read()).hexdigest()
    return {"kind": "approval", "id": "apv_1", "grantor": "account:1", "said_go_by": "agent:claude.ai/x#1",
            "file_sha256": sha, "until": time.time() + 600, **more}


def _relay_a_print(make: str, authority: dict | None, **args) -> tuple[dict, list]:
    """A relayed print, run as far as the plate's own gate before slicing."""
    reached: list = []

    def call_tool(name, given):
        _path, refused, info = slicer_tools._apply_plate_placement(
            given["input_path"], effective_printer_id="bambu_p1s", printer_name=given.get("printer_name"), placement=None,
        )
        reached.append(info.get("plate"))
        return with_bed_question(name, given, refused or {"success": True})

    block = {"print_authority": authority} if authority is not None else {}
    answer = handle_relay_request(
        {"request_id": "r1", "tool_name": "slice_and_print",
         "args": {"cloud_artifact_token": "tok-1", "printer_name": "garage", **block, **args}},
        call_tool=call_tool, fetch_artifact=lambda token: make,
    )
    return answer, reached


def _status_read() -> dict:
    return {"success": True, "printer_name": "garage"}


#: What a printer may say when what is on its bed may be a job in progress,
#: or when it says nothing at all.
NOT_AT_REST = {
    **{state.value: _reading(state) for state in (
        PrinterStatus.PRINTING, PrinterStatus.PAUSED, PrinterStatus.BUSY, PrinterStatus.CANCELLING, PrinterStatus.UNKNOWN,
    )},
    "a fault shown over a running job": _reading(PrinterStatus.PRINTING, print_error=0x03008014),
    "an idle reading that has expired": _reading(PrinterStatus.IDLE, state_age_seconds=900.0, state_stale_after_seconds=60.0),
    "connected, and nothing heard yet": PrinterState(connected=True, state=PrinterStatus.IDLE),
    "offline": PrinterState(connected=False, state=PrinterStatus.OFFLINE),
    "no answer": RuntimeError("no answer"),
}


class TestTheComputerSaysThereIsSomethingToAsk:
    def test_a_status_read_carries_the_question(self, machine):
        asked = _last_print_on_record(machine)
        said = with_bed_question("printer_status", {"printer_name": "garage"}, _status_read())
        assert said[BED_QUESTION]["ref"] == asked["ref"]
        assert isinstance(said[BED_QUESTION]["age_s"], int)

    def test_the_question_names_no_file_and_no_machine(self, machine):
        asked = json.dumps(_last_print_on_record(machine))
        assert PART not in asked and "gear" not in asked and SERIAL not in asked

    def test_the_question_leaves_this_computer_whole(self, machine):
        asked = _last_print_on_record(machine)
        assert scrub_relayed({BED_QUESTION: asked}) == {BED_QUESTION: asked}

    def test_nothing_is_asked_about_an_empty_or_unknown_bed(self, machine):
        assert BED_QUESTION not in with_bed_question("printer_status", {}, _status_read())
        plate_state.mark_clear(machine, plate_state.SAID_DIRECTLY)
        assert BED_QUESTION not in with_bed_question("printer_status", {}, _status_read())

    @pytest.mark.parametrize("now", NOT_AT_REST.values(), ids=NOT_AT_REST)
    def test_nothing_is_asked_by_any_door_unless_the_printer_says_it_is_at_rest(self, machine, now):
        _last_print_on_record(machine)
        machine.now = now
        refused = {"success": False, "error": {"code": "PLACEMENT_PLATE_OCCUPIED", "message": "a part is there"}}
        assert BED_QUESTION not in with_bed_question("printer_status", {}, _status_read())
        assert with_bed_question("slice_and_print", {"printer_name": "garage"}, refused) == refused
        assert bridge_client.bed_to_ask_about("garage") is None

    def test_a_printer_showing_its_last_print_failed_is_at_rest(self, machine):
        asked = _last_print_on_record(machine)
        machine.now = _reading(PrinterStatus.ERROR, print_error=0x0300400C)
        assert bridge_client.bed_to_ask_about("garage")["ref"] == asked["ref"]

    def test_a_print_refused_for_the_part_on_the_bed_carries_the_question(self, machine, make):
        asked = _last_print_on_record(machine)
        answer, _ = _relay_a_print(make, _approval(make))
        assert answer["result"]["error"]["code"] == "PLACEMENT_PLATE_OCCUPIED"
        assert answer["result"][BED_QUESTION]["ref"] == asked["ref"]

    def test_a_print_refused_for_anything_else_does_not(self, machine):
        _last_print_on_record(machine)
        refused = {"success": False, "error": {"code": "UNKNOWN_COLOR", "message": "no such color"}}
        assert with_bed_question("slice_and_print", {"printer_name": "garage"}, refused) == refused

    def test_the_bridge_adds_it_to_the_tools_own_answer(self, machine, monkeypatch):
        from kiln import server

        asked = _last_print_on_record(machine)
        monkeypatch.setattr(server, "ensure_runtime_config", lambda: None)
        monkeypatch.setattr(server, "register_configured_printers", lambda: None)
        monkeypatch.setattr(server, "run_relayed", lambda name, call: _status_read())
        said = bridge_client._default_tool_caller()("printer_status", {"printer_name": "garage"})
        assert said[BED_QUESTION]["ref"] == asked["ref"]


class TestTheirAnswerCounts:
    def test_the_print_goes_on_once_they_say_the_bed_is_empty(self, machine, make):
        asked = _last_print_on_record(machine)
        refused, _ = _relay_a_print(make, _approval(make))
        assert refused["result"]["success"] is False

        started, reached = _relay_a_print(make, _approval(make, **{BED_IS_CLEAR: asked["ref"]}))
        assert started["result"] == {"success": True} and reached == ["clear"]
        assert plate_state.read(machine).source == plate_state.SAID_DIRECTLY

    def test_it_takes_back_their_own_not_clear(self, machine, make):
        _last_print_on_record(machine)
        plate_state.mark_person_says_not_clear(machine)
        asked = plate_state.question_for_away(machine)
        started, _ = _relay_a_print(make, _approval(make, **{BED_IS_CLEAR: asked["ref"]}))
        assert started["result"] == {"success": True}


class TestNothingElseDoes:
    def _still_refused(self, machine, make, authority, **args):
        answer, _ = _relay_a_print(make, authority, **args)
        assert plate_state.read(machine).occupied
        return answer

    def test_not_an_answer_about_an_earlier_print(self, machine, make):
        asked = _last_print_on_record(machine)
        plate_state.mark_occupied(machine, plate_state.PlateJob(file="another.3mf"))
        self._still_refused(machine, make, _approval(make, **{BED_IS_CLEAR: asked["ref"]}))

    def test_not_an_answer_older_than_a_look_that_saw_a_part(self, machine, make, monkeypatch):
        monkeypatch.setattr(plate_state, "_now_iso", lambda: "2026-01-01T10:00:00-08:00")
        asked = _last_print_on_record(machine)
        monkeypatch.setattr(plate_state, "_now_iso", lambda: "2026-01-01T10:05:00-08:00")
        plate_state.mark_occupied(machine, None, source="camera:agent")
        self._still_refused(machine, make, _approval(make, **{BED_IS_CLEAR: asked["ref"]}))

    @pytest.mark.parametrize("ref", [True, "", None, "0123456789abcdef", 1])
    def test_not_an_answer_that_names_no_question(self, machine, make, ref):
        _last_print_on_record(machine)
        self._still_refused(machine, make, _approval(make, **{BED_IS_CLEAR: ref}))

    @pytest.mark.parametrize("now", NOT_AT_REST.values(), ids=NOT_AT_REST)
    def test_not_while_a_job_may_be_running_there(self, machine, make, now):
        """A job started at the printer itself leaves Kiln's record as it was,
        so the printer is asked before the answer is taken."""
        asked = _last_print_on_record(machine)
        machine.now = now
        self._still_refused(machine, make, _approval(make, **{BED_IS_CLEAR: asked["ref"]}))

    @pytest.mark.parametrize("until", [0, None, "soon"])
    def test_not_a_yes_that_has_run_out_or_names_no_end(self, machine, make, until):
        asked = _last_print_on_record(machine)
        self._still_refused(machine, make, _approval(make, until=until, **{BED_IS_CLEAR: asked["ref"]}))

    def test_not_a_window_or_a_delegation(self, machine, make):
        asked = _last_print_on_record(machine)
        block = {**_approval(make, **{BED_IS_CLEAR: asked["ref"]}), "kind": "delegation", "printers": "fleet"}
        self._still_refused(machine, make, block)

    def test_not_an_approval_of_other_bytes(self, machine, make):
        asked = _last_print_on_record(machine)
        block = {**_approval(make, **{BED_IS_CLEAR: asked["ref"]}), "file_sha256": "0" * 64}
        assert self._still_refused(machine, make, block)["ok"] is False

    def test_never_an_argument(self, machine, make):
        asked = _last_print_on_record(machine)
        answer = self._still_refused(machine, make, _approval(make), **{BED_IS_CLEAR: asked["ref"]})
        assert answer["error"]["code"] == BRIDGE_REFUSED_CODE


class TestTheQuestionThisComputerAsksItself:
    def test_the_card_carries_it(self, machine):
        asked = _last_print_on_record(machine)
        assert AskCard(bed=asked).fields()[BED_QUESTION] == asked
        assert BED_QUESTION not in AskCard().fields()

    def test_a_file_found_here_is_asked_about_with_it(self, machine, tmp_path, monkeypatch):
        from kiln import found_models

        asked = _last_print_on_record(machine)
        cards: list = []
        monkeypatch.setattr(bridge_client, "ask_the_account", lambda **sent: cards.append(sent["card"]))
        found = SimpleNamespace(path=str(tmp_path / "plug.3mf"), name="plug.3mf", size=found_models.PICTURE_MAX_BYTES + 1)
        found_models._ask_for_approval(found, "a" * 64, "garage")
        assert cards[0].fields()[BED_QUESTION]["ref"] == asked["ref"]
