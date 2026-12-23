"""Offline start decisions for a printer with separately numbered tool slots."""

import copy
import json
import os
import shutil
import time
from pathlib import Path

import pytest

from tests._tool_slot_prints import BLACK, EMPTY_SLOT, RED, plate, report, starts
from tests.test_bambu_one_color_start_by_slot import _adapter


def _push(adapter, status):
    message = type("Message", (), {"payload": json.dumps({"print": {"command": "push_status", **status}}).encode()})
    adapter._on_message(None, None, message)


@pytest.mark.parametrize(
    "case, model, words",
    [
        ("missing", "bambu_p3c", "has not supplied a fresh report"),
        ("old", "bambu_p3c", "has not supplied a fresh report"),
        ("partial", "bambu_p3c", "complete"),
        ("empty", "bambu_p3c", "nothing loaded"),
        ("wrong", "bambu_p3c", "PETG"),
        ("correct", "bambu_h2c", "one filament only"),
    ],
)
def test_separate_tool_slots_never_guess(tmp_path, monkeypatch, case, model, words):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    path = plate(tmp_path / "red-black.gcode.3mf", [RED, BLACK], sides=[1, 1] if model == "bambu_h2c" else None)
    serial = "31B00A000000001" if model == "bambu_h2c" else "33100A000000001"
    adapter = _adapter({}, model=model, serial=serial)
    status = report(s3=EMPTY_SLOT) if case == "empty" else report(s3={"tray_type": "PETG"}) if case == "wrong" else report()
    if case == "missing":
        status.pop("ams")
    if case == "partial":
        status["ams"]["ams"][0]["tray"].pop(0)
    if case == "old":
        past = time.monotonic() - 300
        with monkeypatch.context() as old_clock:
            old_clock.setattr(time, "monotonic", lambda: past)
            _push(adapter, status)
        # New unrelated AMS telemetry must not make the list of slots fresh.
        _push(adapter, {"ams": {"tray_now": "255"}})
    else:
        _push(adapter, status)

    arguments = {"ams_mapping": [136, 134]} if case in ("empty", "wrong") else {}
    result = adapter._start_print_impl(path.name, local_file_path=str(path), **arguments)
    assert (result.success, result.refused_before_send, starts(adapter)) == (False, True, [])
    assert words in result.message


@pytest.mark.parametrize(
    "case, words",
    [
        ("approval_crash", "approval"),
        ("file_check_crash", "approval"),
        ("gate_crash", "safety"),
        ("file_changed", "file"),
        ("plate_changed", "plate"),
        ("slots_changed", "slots"),
        ("door", "door"),
        ("fault", "fault"),
        ("silent", "unconfirmed"),
        ("correct", "Started"),
    ],
)
def test_final_tool_slot_start_checks(tmp_path, monkeypatch, case, words):
    from kiln import approved_bytes, print_signoff, resume_provenance
    from kiln.printers import print_gate

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    path = plate(tmp_path / "red-black.gcode.3mf", [RED, BLACK])
    digest = resume_provenance.file_sha256(path)
    adapter = _adapter({})
    _push(adapter, {**report(), "hms": []})
    print_signoff.require_signoff(adapter)
    binding = adapter.tool_slot_approval(str(path), 1, None)
    assert binding
    if case == "plate_changed":
        binding["plate"] = 2
    approval_id = print_signoff.new_approval_id()

    def approve():
        print_signoff.grant(
            "start_print", path.name, None, source=print_signoff.SOURCE_ELICITED,
            door="png", yes_sha256=digest, preview_sha256=digest,
            approval_id=approval_id, tool_slot_approval=binding,
        )

    def crash(*args, **kwargs):
        raise RuntimeError("verification unavailable")

    approve()
    monkeypatch.setattr(resume_provenance, "sent_sha256", lambda *_: digest)
    monkeypatch.setattr(print_gate, "run_adapter_gate", crash if case == "gate_crash" else lambda *_a, **_kw: None)
    if case == "approval_crash":
        monkeypatch.setattr(print_signoff, "adapter_verdict", crash)
    if case == "file_check_crash":
        monkeypatch.setattr(approved_bytes, "refusal", crash)
    if case == "file_changed":
        with path.open("ab") as archive:
            archive.write(b"replaced")
    if case == "slots_changed":
        _push(adapter, report(s3={"tray_color": "121212FF"}))
    if case == "door":
        _push(adapter, {"hms": [{"attr": 0x03009600, "code": 0x00010001}]})
    if case == "fault":
        _push(adapter, {"hms": [{"attr": 0x03000000, "code": 0x00010004}]})
    if case == "silent":
        monkeypatch.setattr(adapter, "_wait_for_print_start", lambda **_: ("timeout", None))

    result = adapter.start_print(path.name, local_file_path=str(path))
    assert words in result.message
    if case == "correct":
        assert result.success
        [sent] = starts(adapter)
        assert sent["param"] == "Metadata/plate_1.gcode"
        assert sent["ams_mapping"] == [136, 134]
        assert sent["ams_mapping2"] == [{"ams_id": 33, "slot_id": 4}, {"ams_id": 33, "slot_id": 2}]
    elif case == "silent":
        assert not result.refused_before_send
        assert len(starts(adapter)) == 1
        assert print_signoff.approval_spent(approval_id)
        approve()
        again = adapter.start_print(path.name, local_file_path=str(path))
        assert not again.success
        assert len(starts(adapter)) == 1
        approval_id = print_signoff.new_approval_id()
        approve()
        again = adapter.start_print(path.name, local_file_path=str(path))
        assert not again.success and "previous start is unconfirmed" in again.message
        assert len(starts(adapter)) == 1
    else:
        assert (result.success, result.refused_before_send, starts(adapter)) == (False, True, [])


@pytest.mark.parametrize("change", [False, True])
def test_dialog_binds_the_shown_file_plate_and_slots(tmp_path, monkeypatch, change):
    from kiln import resume_provenance, server
    from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer
    from kiln.printers.base import PrinterFile
    from tests._approval_bench import PRINTER, open_shop, reset

    adapter = _adapter({})
    _push(adapter, report())
    shop = open_shop(monkeypatch, tmp_path, **{PRINTER: adapter})
    path = tmp_path / "red-black.gcode.3mf"
    if package := os.environ.get("KILN_P3C_PROOF_PACKAGE"):
        shutil.copyfile(Path(package), path)
    else:
        plate(path, [RED, BLACK])
    digest = resume_provenance.file_sha256(path)
    adapter._internal_jobs[path.name] = (path.stat().st_size, time.time())
    resume_provenance.note_sent(adapter, path.name, digest, path=str(path))
    monkeypatch.setattr(
        adapter, "list_files", lambda: [PrinterFile(name=path.name, path=path.name, size_bytes=path.stat().st_size)],
    )
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_: True)
    monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *_: None)
    asked = []

    async def person(_ctx, message, **_kwargs):
        asked.append(message)
        if change:
            _push(adapter, report(s3={"tray_color": "121212FF"}))
        return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

    monkeypatch.setattr(server, "ask_user_to_confirm", person)
    try:
        result = shop.call("start_print", file_name=path.name, printer_name=PRINTER, preview_token=shop.token(str(path)))
        [question] = asked
        assert "Plate: 1" in question
        assert "red PLA from slot 5" in question and "black PLA from slot 3" in question
        assert result["success"] is (not change), result
        assert len(starts(adapter)) == (0 if change else 1), result
    finally:
        reset()


def test_other_printers_keep_the_existing_approval_error_policy(tmp_path, monkeypatch):
    from kiln import print_signoff
    from kiln.printers import print_gate
    from tests._approval_bench import Machine

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    adapter = Machine()

    def unavailable(*args, **kwargs):
        raise RuntimeError("verification unavailable")

    monkeypatch.setattr(print_gate, "run_adapter_gate", unavailable)
    monkeypatch.setattr(print_signoff, "adapter_verdict", unavailable)
    assert adapter.start_print("test.gcode").success
    assert [name for name, _ in adapter.started] == ["test.gcode"]


def _approved_start(tmp_path, monkeypatch, *, status=None):
    """A printer that reported its slots, a two-color plate, and a person's yes bound to the plate and slots."""
    from kiln import print_signoff, resume_provenance
    from kiln.printers import print_gate

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    path = plate(tmp_path / "red-black.gcode.3mf", [RED, BLACK])
    digest = resume_provenance.file_sha256(path)
    adapter = _adapter({})
    _push(adapter, {**report(), "hms": []})
    print_signoff.require_signoff(adapter)
    binding = adapter.tool_slot_approval(str(path), 1, None)
    assert binding
    print_signoff.grant(
        "start_print", path.name, None, source=print_signoff.SOURCE_ELICITED, door="png", yes_sha256=digest,
        preview_sha256=digest, approval_id=print_signoff.new_approval_id(), tool_slot_approval=binding,
    )
    monkeypatch.setattr(resume_provenance, "sent_sha256", lambda *_: digest)
    monkeypatch.setattr(print_gate, "run_adapter_gate", lambda *_a, **_kw: None)
    if status is not None:
        _push(adapter, status)
    return adapter, path


def test_a_stale_slot_list_starts_nothing_even_with_a_yes(tmp_path, monkeypatch):
    from kiln.several_filaments import SLOT_CODE

    adapter, path = _approved_start(tmp_path, monkeypatch)
    adapter._field_seen_at["ams_slots"] -= 300
    _push(adapter, {"gcode_state": "IDLE", "print_error": 0})
    result = adapter.start_print(path.name, local_file_path=str(path))
    assert (result.success, result.refused_before_send, starts(adapter)) == (False, True, [])
    assert result.code == SLOT_CODE and "has not supplied a fresh report of its filament slots" in result.message


@pytest.mark.parametrize(
    "status, code, says, remedy",
    [
        ({"hms": [{"attr": 0x03009600, "code": 0x00010001}]}, "SEVERAL_COLORS_PRINTER_NOT_READY",
         "front door or top cover is open", "Close the front door"),
        ({"hms": [{"attr": 0x03000000, "code": 0x00010004}]}, "SEVERAL_COLORS_PRINTER_NOT_READY",
         "fault that stops printing", "clear the error"),
        ({"gcode_state": "RUNNING"}, "SEVERAL_COLORS_PRINTER_NOT_READY", "busy with another print",
         "Wait until that print finishes or is stopped"),
        ({"gcode_state": "PREPARE"}, "SEVERAL_COLORS_PRINTER_NOT_READY", "busy with another print",
         "Wait until that print finishes or is stopped"),
        ({"gcode_state": "PAUSE"}, "SEVERAL_COLORS_PRINTER_NOT_READY", "has a paused print",
         "Resume or stop that print on the printer's screen"),
        ({"gcode_state": "SOMETHING_NEW"}, "SEVERAL_COLORS_PRINTER_NOT_READY",
         "does not say that it is ready for a new print", "Look at the printer's screen"),
        ({"gcode_state": "FAILED", "print_error": 0x0500C011}, "SEVERAL_COLORS_PRINTER_NOT_READY",
         "error 0500-C011", "clear the error"),
        # A code that is not a fault (slot 1 ran out) on a print that failed: still showing, so still held.
        ({"gcode_state": "FAILED", "print_error": 0x2A008006}, "SEVERAL_COLORS_PRINTER_NOT_READY",
         "last print stopped with error 2A00-8006", "clear the error"),
        ({"gcode_state": "FAILED", "print_error": 0x0300400C, "hms": [{"attr": 0x03000000, "code": 0x00010004}]},
         "SEVERAL_COLORS_PRINTER_NOT_READY", "fault that stops printing", "clear the error"),
        ({"print_error": None}, "SEVERAL_COLORS_PRINTER_NOT_READY",
         "does not say whether it has a fault", "Look at the printer's screen"),
    ],
)
def test_the_printer_holding_the_start_is_named_with_its_own_remedy(tmp_path, monkeypatch, status, code, says, remedy):
    adapter, path = _approved_start(tmp_path, monkeypatch, status=status)
    result = adapter.start_print(path.name, local_file_path=str(path))
    assert (result.success, result.refused_before_send, starts(adapter)) == (False, True, [])
    assert result.code == code and says in result.message and remedy in result.message
    assert "loaded spools" not in result.message


@pytest.mark.parametrize("error", [0, 0x0300400C, 0x0500400E], ids=["no-code", "canceled-0300400C", "canceled-0500400E"])
def test_a_printer_resting_after_a_canceled_print_starts_the_next(tmp_path, monkeypatch, error):
    adapter, path = _approved_start(tmp_path, monkeypatch, status={"gcode_state": "FAILED", "print_error": error})
    result = adapter.start_print(path.name, local_file_path=str(path))
    assert result.success, result.message
    assert len(starts(adapter)) == 1


def test_a_specific_refusal_comes_before_the_approval(tmp_path, monkeypatch):
    """With no yes at all, a plate the slots cannot print says why, not that nobody approved it."""
    from kiln import print_signoff
    from kiln.several_filaments import NOT_YET_CODE

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    path = plate(tmp_path / "red-black.gcode.3mf", [RED, BLACK], types=["PLA", "PETG"])
    adapter = _adapter({})
    _push(adapter, {**report(), "hms": []})
    print_signoff.require_signoff(adapter)
    result = adapter.start_print(path.name, local_file_path=str(path))
    assert (result.success, result.refused_before_send, starts(adapter)) == (False, True, [])
    assert result.code == NOT_YET_CODE and "PETG" in result.message


@pytest.mark.parametrize("source", ["derived", "queued_job", "standing_window"])
def test_a_yes_not_given_to_the_sliced_plate_says_how_to_get_one(tmp_path, monkeypatch, source):
    """A door that asked before it sliced, the queue, or a standing permission: nothing sent, and the way on."""
    from kiln import print_signoff
    from kiln.printers import print_gate
    from kiln.several_filaments import APPROVAL_CODE

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    path = plate(tmp_path / "red-black.gcode.3mf", [RED, BLACK])
    adapter = _adapter({})
    _push(adapter, {**report(), "hms": []})
    print_signoff.require_signoff(adapter)
    monkeypatch.setattr(print_gate, "run_adapter_gate", lambda *_a, **_kw: None)
    print_signoff.grant("slice_and_print", path.name, None, source=source, door="stage")
    result = adapter.start_print(path.name, local_file_path=str(path))
    assert (result.success, result.refused_before_send, starts(adapter)) == (False, True, [])
    assert result.code == APPROVAL_CODE
    said = {
        "derived": "the yes was given before it was sliced",
        "queued_job": "cannot be started from the queue",
        "standing_window": "a standing permission for this printer does not cover a print in several colors",
    }[source]
    assert said in result.message and "sliced plate and the spools it prints from" in result.message, result.message
    assert "ask kiln to start" in result.message.lower()
    if source == "derived":
        # What was made, where it is, and the one thing to say to start it.
        assert f"Kiln sliced {path.name} and did not start it" in result.message
        assert f"at {path}" in result.message and f"ask Kiln to start {path.name}" in result.message


@pytest.mark.parametrize("named, answered", [("red-black.gcode.3mf", "running"), ("other.gcode.3mf", "timeout")])
def test_the_start_is_confirmed_only_by_a_report_naming_this_file(named, answered):
    adapter = _adapter({})
    del adapter._wait_for_print_start  # the printer's own wait, not the stand-in
    sent_at = time.monotonic()
    _push(adapter, {"gcode_state": "RUNNING", "print_error": 0, "subtask_name": named, "gcode_file": named})
    state, _error = adapter._wait_for_print_start(
        timeout=0.3, poll_interval=0.05, sent_at=sent_at, expected_job="red-black.gcode.3mf",
    )
    assert state == answered


def test_a_door_that_sliced_says_the_start_sentence_whole():
    """A slice-then-start door hands the person the start step's own sentence,
    not wrapped in which step stopped; other refusals keep their wrapper."""
    from types import SimpleNamespace

    from kiln.pipelines import _start_print_step_message
    from kiln.several_filaments import APPROVAL_CODE

    said = "Kiln sliced two.gcode.3mf and did not start it: ... To start it, ask Kiln to start two.gcode.3mf: ..."
    whole = SimpleNamespace(confirmed=False, ok=False, code=APPROVAL_CODE, message=said)
    assert _start_print_step_message(whole, "two.gcode.3mf") == said
    other = SimpleNamespace(confirmed=False, ok=False, code="SOMETHING_ELSE", message="It said no.")
    assert _start_print_step_message(other, "two.gcode.3mf").startswith("Printer did not start")


_ORDINARY_AMS = {
    "ams": {"ams": [{"id": "0", "info": "1001", "tray": [
        {"id": str(i), "tray_type": "PLA", "tray_color": c + "FF", "remain": 80}
        for i, c in enumerate([RED, BLACK, "FFFFFF", "8E9089"])]}], "tray_now": "255"},
    "gcode_state": "IDLE", "print_error": 0, "nozzle_diameter": "0.4", "sdcard": False,
}


@pytest.mark.parametrize("resume", [False, True], ids=["fresh", "resume"])
@pytest.mark.parametrize("model, serial, starts_it", [
    ("bambu_h2c", "31B00A000000001", True),
    ("bambu_x1c", "00M00A000000001", True),
    ("bambu_p3c", "33100A000000001", False),
])
def test_a_two_color_start_from_an_ordinary_ams_is_judged_by_model(tmp_path, monkeypatch, model, serial, starts_it, resume):
    """An H2C with an ordinary AMS starts and resumes a two-color print from its
    left nozzle with the trays it was given, as other models do; a P3C still
    needs its own checks."""
    from tests.test_bambu_one_color_start_by_slot import _adapter as _plain

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    path = plate(tmp_path / "two.gcode.3mf", [RED, BLACK], sides=[1, 1] if model == "bambu_h2c" else None)
    status = copy.deepcopy(_ORDINARY_AMS)
    if model == "bambu_h2c":
        status["ams"]["ams"][0]["info"] = "1101"  # an AMS that feeds the left nozzle
    adapter = _plain(status, model=model, serial=serial)
    extra = {"resume_from_paused": True} if resume else {}
    result = adapter._start_print_impl(
        path.name, local_file_path=str(path), ams_mapping=[0, 1], use_ams=True, **extra,
    )
    sent = starts(adapter)
    if starts_it:
        assert result.success, result.message
        assert [s["ams_mapping"] for s in sent] == [[0, 1]]
    else:
        assert not result.success and result.refused_before_send and sent == [], result.message


def test_an_h2c_that_reports_no_filament_unit_starts_as_it_did_before():
    """An H2C whose report names no filament unit starts a two-color file for
    its left nozzle: the start succeeds and one start is sent."""
    import tempfile

    path = plate(Path(tempfile.mkdtemp()) / "red-black.gcode.3mf", [RED, BLACK], sides=[1, 1])
    adapter = _adapter({}, model="bambu_h2c", serial="31B00A000000001")
    status = report()
    status.pop("ams")
    _push(adapter, status)
    result = adapter._start_print_impl(path.name, local_file_path=str(path))
    assert result.success and len(starts(adapter)) == 1, result.message


def _dialog_shop(tmp_path, monkeypatch, path):
    """The registered start tool with the person's dialog answering yes."""
    from kiln import resume_provenance, server
    from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer
    from kiln.printers.base import PrinterFile
    from tests._approval_bench import PRINTER, open_shop

    adapter = _adapter({})
    _push(adapter, report())
    shop = open_shop(monkeypatch, tmp_path, **{PRINTER: adapter})
    adapter._internal_jobs[path.name] = (path.stat().st_size, time.time())
    resume_provenance.note_sent(adapter, path.name, resume_provenance.file_sha256(path), path=str(path))
    monkeypatch.setattr(
        adapter, "list_files", lambda: [PrinterFile(name=path.name, path=path.name, size_bytes=path.stat().st_size)],
    )
    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_: True)
    monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *_: None)
    asked: list[str] = []

    async def person(_ctx, message, **_kwargs):
        asked.append(message)
        return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

    monkeypatch.setattr(server, "ask_user_to_confirm", person)
    return shop, adapter, asked, PRINTER


def test_the_second_plate_is_approved_and_sent_as_the_second(tmp_path, monkeypatch):
    import zipfile

    from kiln.preview_gate import get_preview_gate
    from tests._approval_bench import reset
    from tests._tool_slot_prints import gcode

    path = plate(tmp_path / "two-plates.gcode.3mf", [RED, BLACK])
    with zipfile.ZipFile(path, "a") as zf:
        zf.writestr("Metadata/plate_2.gcode", gcode([RED, BLACK], used=[1, 0]))
        zf.writestr("Metadata/plate_2.json", json.dumps({
            "filament_colors": [f"#{BLACK}", f"#{RED}"], "filament_ids": [1, 0], "version": 2,
        }))
    shop, adapter, asked, printer = _dialog_shop(tmp_path, monkeypatch, path)
    try:
        token = get_preview_gate().issue(str(path), door="stage", plate_number=2).token
        result = shop.call(
            "start_print", file_name=path.name, printer_name=printer, preview_token=token, plate_number=2,
        )
        [question] = asked
        assert "Plate: 2" in question
        assert result["success"] is True, result
        [sent] = starts(adapter)
        assert sent["param"] == "Metadata/plate_2.gcode"
    finally:
        reset()


def test_a_token_that_names_no_file_bytes_is_refused_at_the_gate(tmp_path, monkeypatch):
    from kiln.preview_gate import get_preview_gate
    from tests._approval_bench import reset

    path = plate(tmp_path / "red-black.gcode.3mf", [RED, BLACK])
    shop, adapter, asked, printer = _dialog_shop(tmp_path, monkeypatch, path)
    try:
        token = get_preview_gate().issue(path.name, door="stage").token
        result = shop.call("start_print", file_name=path.name, printer_name=printer, preview_token=token)
        assert result["success"] is False, result
        assert result["error"]["code"] == "PREVIEW_TOKEN_INVALID", result
        assert starts(adapter) == []
    finally:
        reset()
