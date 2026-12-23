"""An H2C has one nozzle fixed on the left and a rack of hotends for the right.
A start of a print from the right side has to say which nozzle on the rack to
use, so one whose file doesn't tell Kiln enough to ask the printer is held.

Covered: a print from the right side whose file leaves that out, one that goes
on with another print, a file that doesn't say which side, and a file Kiln has
no copy of are not started, at the start step, at the shared gate and before
anyone is asked, with nothing sent; a print from the left side and Kiln's own
files start as before; and other models are not touched.
"""

from __future__ import annotations

import copy
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import pytest

from kiln import server
from kiln.printers import print_gate
from kiln.printers.bambu_nozzle_plan import HOTEND_CODE, LEFT, RIGHT, sides_of_file
from tests._tool_slot_prints import BLACK, RED, WHITE, gcode, plate, starts
from tests.test_bambu_one_color_start_by_slot import _adapter

H2C = {"model": "bambu_h2c", "serial": "31B00A000000001"}
NAME = "part.gcode.3mf"
#: An ordinary four-slot AMS that feeds the left nozzle, on a printer that is ready for a print.
REPORT = {
    "ams": {"ams": [{"id": "0", "info": "1103", "tray": [
        {"id": str(i), "tray_type": "PLA", "tray_color": c + "FF", "remain": 80}
        for i, c in enumerate([RED, BLACK, WHITE, "8E9089"])]}], "tray_now": "255"},
    "gcode_state": "IDLE", "print_error": 0, "nozzle_diameter": "0.4", "sdcard": False,
}


@pytest.fixture(autouse=True)
def _own_home(tmp_path, monkeypatch):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))


def _h2c(**changes: Any) -> Any:
    return _adapter({**copy.deepcopy(REPORT), **changes}, **H2C)


def _start(adapter: Any, path: Path | None, *, name: str = NAME, **arguments: Any) -> Any:
    copy_here = {"local_file_path": str(path)} if path is not None else {}
    return adapter._start_print_impl(name, **copy_here, **arguments)


def _held(adapter: Any, result: Any, *words: str) -> None:
    """The start was refused with its code, and the printer was told nothing."""
    assert (result.success, result.refused_before_send) == (False, True), result.message
    assert result.code == HOTEND_CODE, result.message
    assert adapter._mqtt_client.publish.call_count == 0
    for said in ("No start was sent to the printer.", "slice the model again through Kiln", *words):
        assert said in result.message
    assert "Bambu Studio" not in result.message


# ---------------------------------------------------------------------------
# The start step
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("resume", [False, True], ids=["fresh", "resume"])
@pytest.mark.parametrize("sides", [[RIGHT], [RIGHT, LEFT], [LEFT, RIGHT], [RIGHT, RIGHT]], ids=str)
def test_a_print_from_the_right_side_the_file_says_too_little_of_is_not_started(tmp_path, sides, resume):
    path = plate(tmp_path / NAME, [RED, BLACK][: len(sides)], sides=sides)
    adapter = _h2c()
    arguments = {"use_ams": True, "ams_mapping": list(range(len(sides)))}
    if resume:
        arguments["resume_from_paused"] = True
    _held(
        adapter, _start(adapter, path, **arguments),
        "right side", *(["it goes on with a print", "which nozzle on the rack"] if resume else
                        ["doesn't say enough", "which nozzle on the rack to use"]),
    )


@pytest.mark.parametrize("sides", [[LEFT], [LEFT, LEFT]], ids=str)
def test_a_print_from_the_left_side_starts_as_before(tmp_path, sides):
    path = plate(tmp_path / NAME, [RED, BLACK][: len(sides)], sides=sides)
    adapter = _h2c()
    mapping = list(range(len(sides)))
    result = _start(adapter, path, use_ams=True, ams_mapping=mapping)
    assert result.success, result.message
    [sent] = starts(adapter)
    assert (sent["command"], sent["use_ams"], sent["ams_mapping"]) == ("project_file", True, mapping)
    assert not {"nozzle_mapping", "ams_mapping2", "nozzle_offset_cali"} & set(sent)


def test_kilns_own_file_starts(tmp_path):
    """A file Kiln packages for an H2C names no side in its record; its start
    routine gets the left nozzle ready first, and that says it."""
    from tests._approval_bench import gcode as sliced

    adapter = _h2c()
    bare = tmp_path / "part.gcode"
    bare.write_text(sliced())
    path = Path(adapter.wrap_gcode_as_3mf(str(bare)))
    assert sides_of_file(str(path), 1) == {LEFT}
    result = _start(adapter, path, name=path.name, use_ams=True, ams_mapping=[0])
    assert result.success, result.message
    assert len(starts(adapter)) == 1


@pytest.mark.parametrize("colors", [[RED], [RED, BLACK]], ids=["one", "two"])
def test_a_file_that_does_not_say_which_side_is_not_started(tmp_path, colors):
    adapter = _h2c()
    result = _start(adapter, plate(tmp_path / NAME, colors), use_ams=True, ams_mapping=list(range(len(colors))))
    _held(adapter, result, "doesn't say which nozzle it prints from")


@pytest.mark.parametrize("feed", [{}, {"use_ams": False}, {"use_ams": True, "ams_mapping": [0]}], ids=str)
def test_a_file_kiln_has_no_copy_of_is_not_started(feed):
    adapter = _h2c()
    _held(
        adapter, _start(adapter, None, **feed), "Kiln has no copy of it on this computer",
        "Send the file again through Kiln and start it, or slice the model again through Kiln",
    )


@pytest.mark.parametrize("side, sent", [(LEFT, ["gcode_file"]), (RIGHT, [])], ids=["left", "right"])
def test_bare_gcode_is_judged_the_same_way(tmp_path, side, sent):
    path = tmp_path / "part.gcode"
    path.write_text(gcode([RED]).replace("; CONFIG_BLOCK_END", f"; filament_map = {side}\n; CONFIG_BLOCK_END"))
    adapter = _h2c()
    adapter._last_storage_path = "/sdcard"
    result = _start(adapter, path, name=path.name)
    assert [start["command"] for start in starts(adapter)] == sent, result.message
    if not sent:
        _held(adapter, result, "right side")


# ---------------------------------------------------------------------------
# Before the person is asked, and before anything is sent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sides, held", [([RIGHT], True), ([LEFT, RIGHT], True), ([LEFT], False), (None, True)], ids=str)
def test_the_shared_gate_holds_it(tmp_path, sides, held):
    adapter = _h2c()
    path = plate(tmp_path / NAME, [RED, BLACK][: len(sides or [0])], sides=sides)
    verdict = print_gate.run_adapter_gate(adapter, NAME, {"local_file_path": str(path)})
    assert ((verdict or {}).get("code") == HOTEND_CODE) is held, verdict


def test_the_shared_gate_holds_a_file_kiln_has_no_copy_of():
    verdict = print_gate.run_adapter_gate(_h2c(), NAME, {})
    assert verdict["blocked"] and verdict["code"] == HOTEND_CODE
    assert "no copy of it on this computer" in verdict["reason"]


def test_the_printers_own_copy_is_judged_in_the_same_words(tmp_path, monkeypatch):
    """The copy read back from the printer is no reason to call the file unsafe."""
    path = plate(tmp_path / NAME, [RED], sides=[RIGHT])
    read_back = tmp_path / "read-back.gcode.3mf"
    read_back.write_bytes(path.read_bytes())
    monkeypatch.setattr(print_gate, "_fetch_printer_copy", lambda *_: str(read_back))
    verdict = print_gate.run_adapter_gate(_h2c(), NAME, {})
    assert verdict["code"] == HOTEND_CODE and "it prints from this printer's right side" in verdict["reason"]
    assert "not safe to start" not in verdict["reason"]


@pytest.mark.parametrize("sides", [[RIGHT], [LEFT]], ids=["right", "left"])
def test_nobody_is_asked_about_a_print_that_will_not_start(tmp_path, monkeypatch, sides):
    from kiln import resume_provenance
    from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer
    from kiln.printers.base import PrinterFile
    from tests._approval_bench import PRINTER, open_shop, reset

    path = plate(tmp_path / NAME, [RED], sides=sides)
    adapter = _h2c()
    shop = open_shop(monkeypatch, tmp_path, **{PRINTER: adapter})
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
    try:
        result = shop.call("start_print", file_name=str(path), printer_name=PRINTER, preview_token=shop.token(str(path)))
    finally:
        reset()
    if sides == [LEFT]:
        assert len(asked) == 1
        return
    assert asked == [] and starts(adapter) == []
    assert result["error"]["code"] == HOTEND_CODE, result
    said = json.dumps(result)
    assert "slice the model again through Kiln" in said and "Bambu Studio" not in said


# ---------------------------------------------------------------------------
# What the file says
# ---------------------------------------------------------------------------


def _edit(path: Path, member: str, change: Any) -> Path:
    """*path* with one member rewritten by *change*."""
    with zipfile.ZipFile(path) as zf:
        held = {name: zf.read(name) for name in zf.namelist()}
    held[member] = change(held[member].decode()).encode()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in held.items():
            zf.writestr(name, body)
    return path


def _sides(path: Path) -> frozenset[int]:
    return sides_of_file(str(path), 1)


def test_each_plate_of_a_file_is_read_on_its_own(tmp_path):
    """The first plate prints from the left and the second from the right."""
    path = plate(tmp_path / NAME, [RED], sides=[LEFT])
    with zipfile.ZipFile(plate(tmp_path / "second.gcode.3mf", [RED], sides=[RIGHT])) as other:
        body, record = other.read("Metadata/plate_1.gcode"), other.read("Metadata/slice_info.config").decode()
    second = re.search(r"<plate>.*</plate>", record).group(0).replace('key="index" value="1"', 'key="index" value="2"')
    _edit(path, "Metadata/slice_info.config", lambda text: text.replace("</config>", f"{second}</config>"))
    with zipfile.ZipFile(path, "a") as zf:
        zf.writestr("Metadata/plate_2.gcode", body)
    assert [sides_of_file(str(path), number) for number in (1, 2, 3)] == [{LEFT}, {RIGHT}, frozenset()]
    adapter = _h2c()
    _held(adapter, _start(adapter, path, use_ams=True, ams_mapping=[0], plate_number=2), "right side")
    asked = {"local_file_path": str(path), "plate_number": 2}
    assert print_gate.run_adapter_gate(adapter, NAME, asked)["code"] == HOTEND_CODE


def test_the_filaments_that_print_decide_and_not_the_number_the_record_gives_them(tmp_path):
    """One filament of three prints, the third, whatever number a record gives it."""
    path = plate(tmp_path / NAME, [RED, BLACK, WHITE], sides=[LEFT, LEFT, RIGHT], used=[2])
    assert _sides(path) == {RIGHT}
    record = "Metadata/slice_info.config"
    _edit(path, record, lambda body: re.sub(r"<nozzle [^>]*/>", "", body.replace('id="3"', 'id="1"')))
    assert _sides(path) == {RIGHT}


def test_a_filament_that_does_not_print_does_not_count(tmp_path):
    assert _sides(plate(tmp_path / NAME, [RED, BLACK], sides=[LEFT, RIGHT], used=[0])) == {LEFT}


def test_a_start_routine_that_gets_the_right_nozzle_ready_is_believed(tmp_path):
    """The record says left and the routine warms the right one: not a print from the left alone."""
    path = plate(tmp_path / NAME, [RED], sides=[LEFT])
    body = "Metadata/plate_1.gcode"
    assert _sides(_edit(path, body, lambda text: text.replace("G28\n", "G28\nG151 P1 M ; first nozzle\n"))) == {LEFT}
    assert RIGHT in _sides(_edit(path, body, lambda text: text.replace("G151 P1", "G151 P0")))


def test_the_side_of_every_filament_has_to_be_said(tmp_path):
    path = plate(tmp_path / NAME, [RED, BLACK], sides=[LEFT, LEFT])
    record = "Metadata/slice_info.config"
    _edit(path, record, lambda body: re.sub(r"<nozzle [^>]*/>", "", body))
    assert _sides(path) == {LEFT}
    assert _sides(_edit(path, record, lambda body: body.replace('value="1 1"', 'value="1 0"'))) == frozenset()


def test_a_record_that_declares_a_document_type_is_not_read(tmp_path):
    path = plate(tmp_path / NAME, [RED], sides=[LEFT])
    declared = '<!DOCTYPE config [<!ENTITY side "1">]><config>'
    assert _sides(_edit(path, "Metadata/slice_info.config", lambda body: body.replace("<config>", declared))) == frozenset()


def test_a_file_that_is_not_an_archive_says_nothing(tmp_path):
    path = tmp_path / NAME
    path.write_text("not a sliced file")
    assert _sides(path) == frozenset()


# ---------------------------------------------------------------------------
# Other printers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model, serial", [
    ("bambu_h2d", "09400A000000001"), ("bambu_h2d_pro", "23900A000000001"), ("bambu_x2d", "20P00A000000001"),
    ("bambu_x1c", "00M00A000000001"),
])
def test_a_printer_without_a_rack_starts_as_before(tmp_path, model, serial):
    said = copy.deepcopy(REPORT)
    said["ams"]["ams"][0]["info"] = "10002E03"  # it feeds both nozzles
    adapter = _adapter(said, model=model, serial=serial)
    path = plate(tmp_path / NAME, [RED, BLACK], sides=[RIGHT, LEFT])
    assert _start(adapter, path, use_ams=True, ams_mapping=[0, 1]).success
    assert len(starts(adapter)) == 1


def test_the_serial_number_says_it_is_an_h2c_when_the_model_was_set_wrong(tmp_path):
    adapter = _adapter(copy.deepcopy(REPORT), model="bambu_h2d", serial=H2C["serial"])
    _held(adapter, _start(adapter, plate(tmp_path / NAME, [RED], sides=[RIGHT]), use_ams=True, ams_mapping=[0]))


def test_a_printer_that_cannot_say_is_not_asked(tmp_path):
    from tests._approval_bench import Machine

    path = plate(tmp_path / NAME, [RED], sides=[RIGHT])
    assert print_gate._rack_side_verdict(Machine(), str(path), NAME, 1) is None
