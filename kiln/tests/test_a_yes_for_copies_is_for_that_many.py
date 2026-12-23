"""A yes to several copies is for that many of that part, on a plate Kiln laid out.

The question says how many, first.  The yes starts a plate holding that many
of the part and no other: not one more, not one fewer, not another part, not a
part or a plate changed since, and not a file somebody made under the same
name.  A yes to one print covers one, as it always has.
``tests/test_a_yes_starts_its_print.py`` walks it from the question to the
printer at every tool; here is each thing the yes must not reach.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kiln import approved_bytes, monitor_twin, print_consent, print_signoff, server
from kiln.auto_orient import duplicate_stl_on_plate
from kiln.preview_gate import hash_file
from kiln.print_consent import ONE_COPY, PrintConsent
from tests.test_a_yes_covers_the_bytes_that_print import (  # noqa: F401 -- _isolated is a fixture
    _APPROVED,
    _isolated,
    _Printer,
)
from tests.test_plate_placement_doors import _cube

ASKED = "slice_and_print"


@pytest.fixture
def part(tmp_path) -> str:
    return _cube(tmp_path / "bracket.stl", off=(100.0, 100.0, 0.0))


def _sliced(model: str, tmp_path: Path) -> _Printer:
    """A printer holding the slice Kiln made of *model*."""
    gcode = tmp_path / "plate.gcode"
    gcode.write_bytes(_APPROVED)
    monitor_twin.note_sliced(model, str(gcode))
    return _Printer({gcode.name: _APPROVED})


def _starts(printer: _Printer, part: str, copies: tuple[int, int], *, seen: str = "") -> Any:
    """What the printer says to starting its file on a yes to *copies* of *part*."""
    print_signoff.grant(
        ASKED, part, "garage", source="user_elicited", door="stage", copies=copies,
        yes_sha256=seen or hash_file(part), preview_sha256=seen or hash_file(part),
    )
    result = printer.start_print("plate.gcode")
    assert result.success == bool(printer.started), result.message
    return result


# ---------------------------------------------------------------------------
# How many
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("said", "laid", "starts"), [
    ((2, 2), 2, True),
    ((3, 3), 3, True),
    ((1, 6), 4, True),  # as many as fit, of six
    ((1, 6), 6, True),
    (ONE_COPY, 2, False),  # a yes to one never starts two
    ((2, 2), 3, False),
    ((3, 3), 2, False),
    ((1, 6), 7, False),
], ids=lambda v: str(v).replace(" ", ""))
def test_a_plate_starts_on_a_yes_to_that_many(part, tmp_path, said, laid, starts):
    plate = duplicate_stl_on_plate(part, laid)
    result = _starts(_sliced(plate, tmp_path), part, said)
    assert result.success is starts, result.message
    if not starts:
        assert result.code in (approved_bytes.CODE_NOT_APPROVED, "PREVIEW_NOT_CONFIRMED"), result.code


@pytest.mark.parametrize(("said", "starts"), [(ONE_COPY, True), ((1, 6), True), ((2, 2), False)])
def test_the_part_itself_is_one_of_it(part, tmp_path, said, starts):
    assert _starts(_sliced(part, tmp_path), part, said).success is starts


@pytest.mark.parametrize("only", ["the name", "the bytes"])
def test_each_half_of_the_check_counts_the_copies_by_itself(part, tmp_path, monkeypatch, only):
    """The yes is held to the number by the file it names and by the bytes
    that print: with either one alone, two copies do not start on a yes to one."""
    if only == "the name":
        monkeypatch.setattr(approved_bytes, "refusal", lambda *_a, **_k: None)
    else:
        monkeypatch.setattr(print_signoff.Clearance, "covers", lambda *_a, **_k: True)
    plate = duplicate_stl_on_plate(part, 2)
    assert _starts(_sliced(plate, tmp_path), part, ONE_COPY).success is False
    assert _starts(_sliced(plate, tmp_path), part, (2, 2)).success is True


# ---------------------------------------------------------------------------
# Of that part, as Kiln laid it out
# ---------------------------------------------------------------------------


def _another_part(part: str, tmp_path: Path) -> str:
    return duplicate_stl_on_plate(_cube(tmp_path / "hook.stl", 25.0), 2)


def _the_part_changed_since(part: str, tmp_path: Path) -> str:
    plate = duplicate_stl_on_plate(part, 2)
    _cube(Path(part), 25.0)
    return plate


def _the_plate_changed_since(part: str, tmp_path: Path) -> str:
    plate = duplicate_stl_on_plate(part, 2)
    _cube(Path(plate), 25.0)
    return plate


def _made_by_hand_under_its_name(part: str, tmp_path: Path) -> str:
    """The very plate Kiln would lay out, put there by somebody."""
    by_hand = tmp_path / "by_hand"
    by_hand.mkdir()
    laid = duplicate_stl_on_plate(part, 2)
    copied = str(by_hand / Path(laid).name)
    shutil.copyfile(laid, copied)
    return copied


def _laid_out_by_another_call(part: str, tmp_path: Path) -> str:
    plate = duplicate_stl_on_plate(part, 2)
    print_signoff._copies.set(())
    return plate


def _of_a_changed_part(how: str) -> Any:
    def made(part: str, tmp_path: Path) -> str:
        changed = _cube(tmp_path / "changed.stl", 21.0)
        print_signoff.note_copy(part, changed, how=how)
        plate = duplicate_stl_on_plate(changed, 2)
        assert print_signoff.changed_from(plate) == (os.path.realpath(part), how)
        return plate
    made.__name__ = f"_of_a_{how}_part"
    return made


@pytest.mark.parametrize("plate_of", [
    _another_part, _the_part_changed_since, _the_plate_changed_since, _made_by_hand_under_its_name,
    _laid_out_by_another_call, _of_a_changed_part(print_signoff.COPY_REPAIRED),
    _of_a_changed_part(print_signoff.COPY_RESCALED),
], ids=lambda f: f.__name__.strip("_"))
def test_a_plate_that_is_not_that_many_of_that_part_does_not_start(part, tmp_path, plate_of):
    shown = hash_file(part)
    printer = _sliced(plate_of(part, tmp_path), tmp_path)
    assert _starts(printer, part, (2, 2), seen=shown).success is False


def test_the_plate_moved_on_the_bed_is_still_that_many(part, tmp_path):
    plate, moved = duplicate_stl_on_plate(part, 2), str(tmp_path / "moved.stl")
    shutil.copyfile(plate, moved)
    with open(moved, "r+b") as fh:
        fh.write(b"moved")  # another file, the same plate
    print_signoff.note_copy(plate, moved, how=print_signoff.COPY_MOVED)
    printer = _sliced(moved, tmp_path)
    assert _starts(printer, part, ONE_COPY).success is False
    assert _starts(printer, part, (2, 2)).success is True


def test_another_printer_does_not_start_it(part, tmp_path):
    printer = _sliced(duplicate_stl_on_plate(part, 2), tmp_path)
    printer._kiln_registered_name = "workshop"
    assert _starts(printer, part, (2, 2)).success is False


# ---------------------------------------------------------------------------
# A yes that waits in the queue
# ---------------------------------------------------------------------------


def _kept(copies: tuple[int, int]) -> dict[str, Any]:
    clearance = print_signoff.grant(ASKED, "bracket.stl", "garage", source="user_elicited", door="stage", copies=copies)
    return print_signoff.record_for(clearance) or {}


def _given_back(record: dict[str, Any] | None) -> tuple[int, int]:
    again = print_signoff.grant_from_record(record, tool=ASKED, file_name="bracket.stl", printer_name="garage")
    assert again is not None
    return again.copies


def test_a_stored_yes_keeps_its_number():
    assert _given_back(json.loads(json.dumps(_kept((1, 6))))) == (1, 6)
    assert "copies" not in _kept(ONE_COPY)


@pytest.mark.parametrize("unread", [None, "6", 6, [], [6], [1, "6"], [True, 6], [0, 6], [6, 1], [1, 6, 6], {"most": 6}])
def test_a_number_that_cannot_be_read_is_one(unread):
    assert _given_back({**_kept((1, 6)), "copies": unread}) == ONE_COPY


@pytest.mark.parametrize(("said", "left", "covers"), [
    ((1, 6), 2, (1, 2)), ((1, 6), 6, (1, 6)), ((1, 6), 9, (1, 6)), ((1, 6), 0, ONE_COPY), (ONE_COPY, 4, ONE_COPY),
])
def test_the_next_plate_is_never_given_more_than_is_left(said, left, covers):
    assert _given_back(print_signoff.for_what_is_left(_kept(said), left)) == covers


# ---------------------------------------------------------------------------
# The number the question said is the number the start is asked for
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("tool", "asked", "copies"), [
    ("multi_copy_print", {"copies": 2}, (2, 2)),
    ("multi_copy_print", {"copies": "3"}, (3, 3)),
    ("multi_copy_print", {"copies": 6, "fill": True}, (1, 6)),
    ("multi_copy_print", {"copies": 6, "fill": "true"}, (1, 6)),
    ("multi_copy_print", {"copies": 6, "fill": "false"}, (6, 6)),
    ("multi_copy_print", {"copies": 1}, ONE_COPY),
    ("multi_copy_print", {"copies": "several"}, ONE_COPY),
    ("multi_copy_print", {}, ONE_COPY),
    ("slice_and_print", {}, ONE_COPY),
    ("plan_multi_copy_split", {"copies": 6}, ONE_COPY),  # a plan, not its go
    ("slice_model", {"copies": 6}, ONE_COPY),  # starts nothing
])
def test_how_many_a_call_asks_for(tool, asked, copies):
    assert server._copies_asked(tool, asked) == copies


@pytest.fixture
def judged(monkeypatch, part) -> Any:
    """Whether a call for *printing* so many of the part may go on, on *yes*."""
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)

    def judge(printing: tuple[int, int], **yes: Any) -> bool:
        from kiln.preview_gate import get_preview_gate

        token = get_preview_gate().issue(part, door="stage").token
        given = print_consent.set_consent(PrintConsent(
            tool="multi_copy_print", file_name=part, printer_name="garage", file_sha256=hash_file(part), **yes,
        ))
        try:
            block = server._preview_gate_error("multi_copy_print", part, token, printer_name="garage", copies=printing)
        finally:
            print_consent.reset_consent(given)
        if block is None:
            assert print_signoff.current().copies == printing
        else:
            assert block["error"]["code"] == "PREVIEW_NOT_CONFIRMED", block
        return block is None

    return judge


def test_the_tool_goes_on_only_with_a_yes_to_the_number_it_prints(judged):
    assert judged((2, 2), copies=(2, 2)) and judged(ONE_COPY)
    assert not judged((2, 2))
    assert not judged((3, 3), copies=(2, 2))
    assert not judged(ONE_COPY, copies=(2, 2))
    assert not judged((1, 6), copies=(6, 6)), "as many as fit is not all six at once"


def test_a_window_they_opened_covers_the_copies_a_call_asks_for(judged):
    """It names a printer and a time, never a part or a number."""
    assert judged((2, 2), source=print_consent.SOURCE_WINDOW)


# ---------------------------------------------------------------------------
# What the person is told
# ---------------------------------------------------------------------------


def test_the_dialog_says_how_many_first():
    def asked(**more: Any) -> str:
        return print_consent.describe_print_request(
            "multi_copy_print", file_name="bracket.stl", printer_name="workshop", **more,
        )

    assert asked().splitlines()[0] == "Start printing “bracket” on workshop?"
    assert asked(copies=(2, 2)).splitlines()[0] == "Start printing 2 copies of “bracket” on workshop?"
    assert print_consent.start_question("", " on workshop", (2, 2)) == "Start printing 2 copies of this file on workshop?"
    assert print_consent.start_question("") == "Start printing this file?"


def test_as_many_as_fit_says_the_rest_wait():
    assert print_consent.copies_row(ONE_COPY) is None and print_consent.copies_row((6, 6)) is None
    assert "the rest wait" in print_consent.copies_row((1, 6))
    assert "the rest" not in print_consent.copies_row((1, 6), one_plate=True), "a terminal queues nothing after it"


@pytest.fixture
def account(monkeypatch) -> list[dict[str, Any]]:
    """What the account page is sent."""
    from kiln import bridge_client

    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(bridge_client, "account_bearer", lambda: "bearer")
    monkeypatch.setattr("kiln.device.get_device_fingerprint", lambda: "machine")
    monkeypatch.setattr(bridge_client, "_observe_in_background", lambda *_a: None)
    monkeypatch.setattr(
        bridge_client, "_account_call", lambda _verb, _path, _bearer, *, json: (sent.append(json), (503, {}))[1],
    )
    return sent


def test_the_accounts_card_says_how_many(account, part):
    from kiln import bridge_client

    about = {"file_name": part, "local_path": part, "printer_name": "garage", "picture_path": None, "shown_door": ""}
    bridge_client.ask_the_account(file_sha256="a" * 64, **about)
    bridge_client.ask_the_account(file_sha256="b" * 64, copies=(2, 2), **about)
    assert [body["display_name"] for body in account] == ["bracket", "2 copies of bracket"]


def test_an_answer_on_the_account_is_about_that_many(part):
    """One question's answer is found by what it was about: never read as an
    answer about another number."""
    def known_by(copies: tuple[int, int]) -> str:
        server._this_calls_copies.set(copies)
        return server._print_id_for_the_account(part)

    try:
        ids = [known_by(copies) for copies in (ONE_COPY, (2, 2), (3, 3), (1, 3))]
    finally:
        server._this_calls_copies.set(ONE_COPY)
    assert ids[0] == server._sha256_if_local(part) and len(set(ids)) == 4


# ---------------------------------------------------------------------------
# "Don't keep a record of this"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("keep_record", [False, True, None])
@pytest.mark.parametrize("way", ["PrusaSlicer", "OrcaSlicer", "as many as fit"])
def test_what_they_said_about_the_record_reaches_the_start_however_they_are_laid_out(
    monkeypatch, part, way, keep_record,
):
    started: list[dict[str, Any]] = []

    def _start(**how: Any) -> Any:
        started.append(how)
        return SimpleNamespace(success=False, steps=[], to_dict=lambda: {"message": "stood in"})

    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_preview_gate_error", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "_pipeline_reslice_and_print", _start)
    monkeypatch.setattr("kiln.slicer.find_slicer", lambda *_a, **_k: SimpleNamespace(path=way, name=way.lower(), version=way))
    server.multi_copy_print(
        model_path=part, copies=2, fill=way == "as many as fit", printer_id="prusa_mk4",
        **({} if keep_record is None else {"keep_record": keep_record}),
    )
    assert [how.get("keep_record") for how in started] == [keep_record]
