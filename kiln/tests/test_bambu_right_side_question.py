"""What a person is told before they say yes to a print from the right side of a printer with a rack of hotends.

Covered: the sentence that names the nozzles; that the dialog, the code on
the screen and the terminal each say it before anything starts; and that the
reason a standing permission doesn't answer names this print, not one in
several colors.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from kiln import print_signoff, resume_provenance, server
from kiln.print_consent import CHOICE_THIS_PRINT, DialogAnswer, SliceFacts, slice_facts_words
from kiln.printers.bambu_nozzle_plan import LEFT, RIGHT, nozzles_said
from kiln.printers.base import PrinterFile, UploadResult
from tests._approval_bench import PRINTER, open_shop, reset
from tests._h2c_report import Rack
from tests._tool_slot_prints import RED, plate

NAME = "part.gcode.3mf"
UNTRIED = "Kiln has not tried this on a real H2C, so stay with it for the first layer."
ONE = f"It prints from the right nozzle, with the hotend from place 2 of the rack on the right. {UNTRIED}"
WHY = "a print from the right nozzle on this printer needs a yes to this plate, its spools and its nozzles"


def _right(tmp_path: Path) -> Path:
    return plate(tmp_path / NAME, [RED], sides=[RIGHT], groups=[1])


@pytest.fixture
def shop(tmp_path, monkeypatch):
    """The start door with the rack printer on it, and a file already on the printer."""
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    print_signoff._reset_for_tests()
    rack = Rack([17])
    opened = open_shop(monkeypatch, tmp_path, **{PRINTER: rack.adapter})
    opened.rack, opened.path = rack, _right(tmp_path)
    digest = resume_provenance.file_sha256(opened.path)
    resume_provenance.note_sent(rack.adapter, NAME, digest, path=str(opened.path))
    listed = PrinterFile(name=NAME, path=NAME, size_bytes=opened.path.stat().st_size)
    monkeypatch.setattr(rack.adapter, "list_files", lambda: [listed])
    monkeypatch.setattr("kiln.screen_code.host_dialog_hook", lambda *_: None)
    yield opened
    reset()


def _start(shop: Any) -> dict[str, Any]:
    return shop.call(
        "start_print", file_name=str(shop.path), printer_name=PRINTER, preview_token=shop.token(str(shop.path)),
    )


def _with_a_dialog(monkeypatch: Any, shop: Any) -> list[str]:
    asked: list[str] = []

    async def person(_ctx, message, **_kwargs):
        assert not shop.rack.started
        asked.append(message)
        return DialogAnswer("accept", "", choice=CHOICE_THIS_PRINT)

    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_: True)
    monkeypatch.setattr(server, "ask_user_to_confirm", person)
    return asked


def _standing(monkeypatch: Any, kind: str) -> None:
    from kiln import consent_windows, plate_state

    with monkeypatch.context() as here:
        here.setattr(consent_windows, "person_at_terminal", lambda: True)
        here.setattr(consent_windows, "always_allow_is_yours", lambda: True)
        if kind == "window":
            consent_windows.open_window(seconds=3600, scope=(PRINTER,))
        else:
            consent_windows.open_always(printer_name=PRINTER, typed_name=PRINTER, told_no_camera=True)
    monkeypatch.setattr(consent_windows, "always_allow_is_yours", lambda: True)
    monkeypatch.setattr(consent_windows, "look_at_bed", lambda name: plate_state.UnaskedStartLook("clear", "printer"))


@pytest.mark.parametrize("hotends, words", [
    ([[0, 16]], "from the right nozzle, with the hotend from place 1 of the rack"),
    ([[0, 21], [3, 21]], "from the right nozzle, with the hotend from place 6 of the rack"),
    ([[0, 18], [1, 16]], "from the right nozzle, with the hotends from places 1 and 3 of the rack"),
    ([[0, 17], [1, LEFT], [2, 20]], "from the left nozzle and the right one, with the hotends from places 2 and 5 of the rack"),
    ([[0, 16], [1, 17], [2, 18]], "from the right nozzle, with the hotends from places 1, 2 and 3 of the rack"),
], ids=str)
def test_the_nozzles_are_named_as_a_person_counts_them(hotends, words):
    said = nozzles_said(hotends)
    assert f"It prints {words} on the right." in said
    assert said.count(UNTRIED) == 1


def test_a_print_that_needs_no_such_yes_says_nothing_of_it():
    assert nozzles_said([[0, LEFT]]) == ""
    one = (("red", "PLA", "slot A1"),)
    plain = slice_facts_words(SliceFacts(grams=12, filaments=one))
    assert plain == "12 g of red PLA from slot A1."
    slots = {"sha256": "a", "plate": 1, "slots": []}
    assert slice_facts_words(SliceFacts(grams=12, filaments=one, tool_slot_approval=slots)) == plain


def test_the_dialog_says_it_before_the_start(shop, monkeypatch):
    asked = _with_a_dialog(monkeypatch, shop)
    result = _start(shop)
    assert result["success"], result
    [question] = asked
    assert question.count(ONE) == 1 and "red PLA from slot A1" in question, question
    assert [sent["nozzle_mapping"][0] for sent in shop.rack.started] == [17]


def test_the_code_on_the_screen_says_it_before_the_start(shop):
    first = _start(shop)
    assert first["error"]["code"] == "PREVIEW_NOT_CONFIRMED", first
    assert not shop.rack.started
    [banner] = shop.banners
    assert ONE in banner and "Plate 1." in banner, banner
    shop.type_the_code()
    result = _start(shop)
    assert result["success"], result
    assert [sent["nozzle_mapping"][0] for sent in shop.rack.started] == [17]


@pytest.mark.parametrize("answer, started", [("y\n", 1), ("n\n", 0)], ids=["yes", "no"])
def test_the_terminal_says_it_before_the_start(shop, monkeypatch, answer, started):
    from kiln.cli import main as cli_main

    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    monkeypatch.setattr("kiln.cli.print_gate._person_is_present", lambda: True)
    monkeypatch.setattr(cli_main, "_get_adapter_from_ctx", lambda *_a, **_k: shop.rack.adapter)
    sent = UploadResult(success=True, file_name=NAME, message="Uploaded")
    monkeypatch.setattr(shop.rack.adapter, "upload_file", lambda *_a, **_k: sent)
    said = CliRunner().invoke(cli_main.cli, [
        "print", str(shop.path), "--skip-preflight", "--preview-token", shop.token(str(shop.path)),
    ], input=answer)
    assert said.output.count(ONE) == 1, said.output
    assert len(shop.rack.started) == started, said.output


@pytest.mark.parametrize("kind, row", [("window", "Standing window: open"), ("always", "Always allow: on")])
def test_a_standing_permission_says_why_it_does_not_answer(shop, monkeypatch, kind, row):
    _standing(monkeypatch, kind)
    asked = _with_a_dialog(monkeypatch, shop)
    result = _start(shop)
    assert result["success"], result
    [question] = asked
    assert f"{row}, but {WHY}, so Kiln is asking you" in question, question
    assert "several colors" not in question


def test_a_print_in_several_colors_keeps_its_own_reason():
    assert server._asks_for_this_plate(SliceFacts(tool_slot_approval={"plate": 1})) == server._ASKS_FOR_THIS_PLATE
