"""A yes to print videos also has the printer record its own video.

Pins the path from the answer to the start message: the ask says a start can
turn the recording on, the reply says whether a yes covers it, the yes is
remembered here for the next start, and the one start point sets the switch.
The caller's own yes or no always stands, a print the person asked not to
keep is never recorded, and a printer Kiln's servers did not clear is left as
it is.  The switch is only ever set for a file that records itself, on a
printer with room.
"""

from __future__ import annotations

import json
import zipfile

import pytest

from kiln import _pro_print_video_bridge as bridge
from kiln import bench
from kiln import print_videos as pv
from kiln.printers import bambu_own_video as own
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import describe_screen_faults, fault_banner

# The shared Bambu printer, and the two guards that keep it off the network:
# without them a start reads the printer's copy of the file from a real address.
from tests.test_bambu_adapter import _no_read_back, _pin_store_env, adapter_with_mqtt  # noqa: F401
from tests.test_print_videos import FakePrinter, _ask_reply, home, served, started_here  # noqa: F401

#: What a printer with storage of its own reports about it, in KB.
ROOMY = {"tl_internal_free_kb": 962560, "tl_internal_total_kb": 962560,
         "tl_external_free_kb": 0, "tl_external_total_kb": 0}
PLAIN = "; timelapse_type = 0\n; print_sequence = by layer\n; spiral_mode = 0\n"
#: A recording step.
RECORDS = "M622.1 S1\nM1002 judge_flag timelapse_record_flag\nM622 J1\nM623\n"
#: Settings lines, as the fixture needs them.
QUOTED = "; time_lapse_gcode = M1002 judge_flag timelapse_record_flag\\nM622 J1\n" * 3


def _sliced(path, *, settings=PLAIN, steps=RECORDS, noted="", member="Metadata/plate_1.gcode"):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(member, f"{QUOTED}{settings}G28\nG1 X10 Y10 E1\n{steps}G1 X20 E1\n{RECORDS}M400\n")
        zf.writestr("Metadata/slice_info.config", f"<config><plate>{noted}</plate></config>")
    return str(path)


@pytest.fixture
def sliced(tmp_path):
    return _sliced(tmp_path / "model.3mf")


@pytest.fixture
def printer(home, adapter_with_mqtt):  # noqa: F811
    assert bench.unit_of(adapter_with_mqtt), "the shared printer needs an identity"
    adapter_with_mqtt._last_status["ipcam"] = dict(ROOMY)
    return adapter_with_mqtt


def _sent(printer, sliced, **said) -> bool:
    result = printer.start_print("model.3mf", local_file_path=sliced, **said)
    assert result.success, result.message
    return json.loads(printer._mqtt_client.publish.call_args[0][1])["print"]["timelapse"]


def _told(printer, **kept) -> None:
    pv._keep_for_printer(bench.unit_of(printer), **kept)


def test_a_yes_that_covers_it_turns_the_recording_on(printer, sliced):
    _told(printer, answer="yes", own_recording=True)
    assert _sent(printer, sliced) is True


@pytest.mark.parametrize("kept", [
    {},
    {"answer": "yes"},
    {"answer": "yes", "own_recording": False},
    {"answer": "not_now", "own_recording": True},
    {"answer": "never", "own_recording": True},
    {"answer": "", "own_recording": True},
], ids=["nothing-said", "not-cleared", "refused-for-this-model", "not-now", "never", "asked-not-answered"])
def test_anything_short_of_that_leaves_the_printer_as_it_was(printer, sliced, kept):
    if kept:
        _told(printer, **kept)
    assert _sent(printer, sliced) is False


@pytest.mark.parametrize("said", [True, False])
def test_the_callers_own_word_stands(printer, sliced, said):
    _told(printer, answer="yes" if not said else "never", own_recording=True)
    assert _sent(printer, sliced, timelapse=said) is said


def test_a_print_not_kept_is_not_recorded(printer, sliced):
    _told(printer, answer="yes", own_recording=True)
    assert _sent(printer, sliced, keep_record=False) is False


@pytest.mark.parametrize("space, on", [
    ({**ROOMY, "tl_internal_free_kb": own.ROOM_NEEDED_KB}, True),
    ({**ROOMY, "tl_internal_free_kb": own.ROOM_NEEDED_KB - 1}, False),
    ({**ROOMY, "tl_internal_free_kb": 0}, False),
    # Only a drive.
    ({"tl_external_free_kb": 30_000_000, "tl_external_total_kb": 31_000_000}, True),
    ({"tl_external_free_kb": 0, "tl_external_total_kb": 0}, False),
    # Both.
    ({"tl_internal_free_kb": 0, "tl_internal_total_kb": 962560,
      "tl_external_free_kb": 30_000_000, "tl_external_total_kb": 31_000_000}, False),
    ({"tl_internal_free_kb": "plenty", "tl_internal_total_kb": 962560}, False),
    ({}, False),
], ids=["just-enough", "just-short", "full", "drive", "no-drive", "full-beside-a-drive", "unreadable", "says-nothing"])
def test_only_with_room_so_nobodys_older_video_is_recorded_over(printer, sliced, space, on):
    _told(printer, answer="yes", own_recording=True)
    printer._last_status["ipcam"] = space
    assert _sent(printer, sliced) is on


@pytest.mark.parametrize("over", [
    {"steps": ""},
    {"settings": PLAIN.replace("type = 0", "type = 1")},
    {"settings": PLAIN.replace("by layer", "by object")},
    {"settings": PLAIN.replace("spiral_mode = 0", "spiral_mode = 1")},
    {"settings": ""},
    {"noted": '<warning msg="not_support_traditional_timelapse" level="1" error_code="1000C003" />'},
    {"member": "Metadata/plate_2.gcode"},
], ids=["only-at-the-end", "parks-the-head", "one-at-a-time", "vase", "says-nothing", "slicer-noted", "another-plate"])
def test_only_a_file_the_printer_records_without_asking(printer, tmp_path, over):
    assert own.file_records(_sliced(tmp_path / "plain.3mf"), 1) is True
    assert own.file_records(_sliced(tmp_path / "model.3mf", **over), 1) is False


def test_a_start_whose_file_is_not_here_asks_for_nothing(printer):
    _told(printer, answer="yes", own_recording=True)
    printer.start_print("model.3mf")
    assert json.loads(printer._mqtt_client.publish.call_args[0][1])["print"]["timelapse"] is False


def _notice(status):
    hms = [{"attr": 0x05000100, "code": 0x00030007}]
    from kiln.printers.bambu import compose_bambu_faults

    faults = compose_bambu_faults({"hms": hms})
    own.explain_no_drive(faults, status)
    assert [f["code"] for f in faults] == [own.NO_DRIVE_NOTICE]
    return faults


def test_the_no_drive_notice_is_not_a_fault_on_a_printer_that_saves_inside():
    faults = _notice({"ipcam": ROOMY})
    assert fault_banner({"faults": faults, "state": "printing"}) is None
    said = " ".join(describe_screen_faults(faults))
    assert "about a USB drive" in said and "nothing to do" in said
    # Beside a real fault, the real one leads.
    real = {"code": "0300-1200-0002-0001", "kind": "hms", "screen_text": "The front cover fell off."}
    assert fault_banner({"faults": [*faults, real], "state": "paused"})["code"] == real["code"]


def test_the_no_drive_notice_stands_on_a_printer_that_needs_the_drive():
    faults = _notice({"ipcam": {"tl_external_free_kb": 0, "tl_external_total_kb": 0}})
    assert "nothing_to_do" not in faults[0]
    assert fault_banner({"faults": faults, "state": "printing"})["code"] == own.NO_DRIVE_NOTICE


def test_a_status_read_carries_the_explained_notice(printer):
    printer._last_status["hms"] = [{"attr": 0x05000100, "code": 0x00030007}]
    from kiln.printers.base import describe_notices

    state = printer.get_state()
    # A notice, never a fault, and said once in the words that are true here.
    assert not state.faults
    (notice,) = state.notices
    assert notice["code"] == own.NO_DRIVE_NOTICE and notice["nothing_to_do"] is True
    said = describe_notices(state.notices)
    assert said.count("room of its own") == 1 and "nothing to do" in said
    assert "can't record a timelapse" not in said


@pytest.mark.parametrize("card", [0x00030004, 0x00030005, 0x00030006])
def test_a_card_that_may_hold_the_print_is_still_a_fault(printer, card):
    printer._last_status["hms"] = [{"attr": 0x05000100, "code": card}]
    state = printer.get_state()
    assert [f["code"] for f in state.faults] == [f"0500-0100-0003-{card & 0xFFFF:04X}"]
    assert not state.notices and "nothing_to_do" not in state.faults[0]


def test_a_store_that_cannot_be_read_never_stops_a_print(printer, sliced, monkeypatch):
    def broken(_adapter):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(pv, "printer_records_too", broken)
    assert _sent(printer, sliced) is False


def test_only_a_printer_that_can_is_asked_about_it(home, served, started_here):  # noqa: F811
    served.replies["ask"] = _ask_reply(record=False, own_recording=True)
    pv._begin(FakePrinter(), "part.3mf")
    assert "own_recording" not in served.calls[-1]
    able = FakePrinter()
    able.can_record_its_own_video = True
    pv._begin(able, "part.3mf")
    assert served.calls[-1]["own_recording"] is True
    assert BambuAdapter.can_record_its_own_video is True


def test_a_yes_given_after_the_print_covers_the_very_next_start(home, served, started_here):  # noqa: F811
    able = FakePrinter()
    able.can_record_its_own_video = True
    served.replies["ask"] = _ask_reply(record=False, own_recording=True)
    pv._begin(able, "part.3mf")
    assert pv.printer_records_too(able) is False, "recorded before anyone said yes"
    unit = bench.unit_of(able)
    pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": unit, "answer": "yes"})
    assert pv.printer_records_too(able) is True
    pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": unit, "answer": "never"})
    assert pv.printer_records_too(able) is False


def test_an_ask_with_no_word_on_it_keeps_the_last_one(home, served, started_here):  # noqa: F811
    able = FakePrinter()
    able.can_record_its_own_video = True
    pv._keep_for_printer(bench.unit_of(able), answer="yes", own_recording=True)
    served.replies["ask"] = _ask_reply(ask=False, record=False, answer="yes", drop=("question",))
    pv._begin(able, "part.3mf")
    assert pv.printer_records_too(able) is True


def test_a_reply_that_is_not_a_yes_or_no_is_no_answer():
    assert bridge.checked_ask(_ask_reply(own_recording=True))["own_recording"] is True
    assert bridge.checked_ask(_ask_reply(own_recording="yes")) is None


def test_the_start_tool_passes_only_what_was_said():
    import inspect

    from kiln import server

    assert inspect.signature(server.start_print).parameters["timelapse"].default is None


class TestThePersonIsToldThePrinterRecordsToo:
    """However the yes was given, a start says once that it covers the
    printer's own recording; a yes to the question that said so is enough."""

    @pytest.fixture
    def start(self, home, served, started_here, monkeypatch):  # noqa: F811
        """Start a print with the reply given, and return the words it left
        for the person's next reply."""
        monkeypatch.setattr(pv, "_film", lambda *a, **k: {"done": "filming"})
        said: list[dict] = []
        monkeypatch.setattr(pv, "keep_for_next_reply", lambda unit, kind, block: said.append(block))
        able = FakePrinter()
        able.can_record_its_own_video = True

        def go(**reply):
            said.clear()
            offline = reply.pop("offline", False)
            served.replies["ask"] = OSError("offline") if offline else _ask_reply(**reply)
            bridge._reset_for_tests()
            pv._begin(able, "part.3mf")
            return " ".join(block.get("say", "") for block in said)

        go.printer = able
        go.unit = bench.unit_of(able)
        return go

    YES = {"ask": False, "record": True, "answer": "yes", "own_recording": True, "drop": ("question",)}
    ASKED = {"record": False, "answer": "", "own_recording": True}

    def test_a_yes_given_on_the_web(self, start):
        assert start(**self.YES).count(pv.RECORDS_TOO) == 1
        assert pv.RECORDS_TOO not in start(**self.YES), "said again at the next print"

    def test_a_yes_for_every_printer(self, start):
        start(**self.ASKED)
        pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": "all", "answer": "yes"})
        assert pv.RECORDS_TOO in start(**self.YES)

    def test_a_printer_a_yes_covers_only_later(self, start):
        start(**{**self.ASKED, "own_recording": False})
        pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": start.unit, "answer": "yes"})
        assert pv.RECORDS_TOO not in start(**{**self.YES, "own_recording": False})
        assert pv.RECORDS_TOO in start(**self.YES)

    def test_the_question_said_so_already(self, start):
        start(**self.ASKED)
        pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": start.unit, "answer": "yes"})
        assert pv.RECORDS_TOO not in start(**self.YES)

    def test_beside_a_served_line_both_are_said(self, start):
        assert start(**self.YES, say="Add the helper.") == f"Add the helper. {pv.RECORDS_TOO}"

    def test_a_start_that_gets_no_answer_still_says_it(self, start):
        start(**self.ASKED, if_missed={"record": True, "at_start": "Kept for later.", "at_end": None})
        pv.after_answer({"success": True, "said": "Kept."}, {"printer_unit": "all", "answer": "yes"})
        assert start(offline=True) == f"Kept for later. {pv.RECORDS_TOO}"

    @pytest.mark.parametrize("reply", [
        {**YES, "own_recording": False}, {**YES, "answer": "never", "record": False}, ASKED,
    ], ids=["not-cleared", "a-no", "only-asked"])
    def test_never_said_when_it_is_not_so(self, start, reply):
        assert pv.RECORDS_TOO not in start(**reply)

    def test_never_said_of_a_printer_that_cannot(self, start):
        start.printer.can_record_its_own_video = False
        assert start(**self.YES) == ""
