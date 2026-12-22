"""At a terminal, a start refused after the person said yes tells them the
refusal's own reason.  Only a preview that no longer covers the start is
answered with "run the same command again to see it"; and nothing is sent."""

from __future__ import annotations

import pytest

from kiln import server
from kiln.cli.main import cli
from kiln.cli.print_gate import _refused_after_a_yes
from kiln.several_filaments import ANOTHER_UNIT, ANOTHER_UNIT_REMEDY
from tests.test_a_sliced_file_is_shown_like_everything import (  # noqa: F401 -- fixtures, taken by name
    _isolated,
    _signed_out,
    sliced_archive,
    stage_pictures,
    terminal,
)

# ruff: noqa: F811 -- the terminal and picture fixtures are taken by name

SEE_IT_AGAIN = "Run the same command again to see"
OWN_YES = "This print is one Kiln has not tried before, so it needs a yes of its own. Use --experimental."


@pytest.mark.parametrize(
    ("refusal", "said"),
    [
        ({"code": "PRINT_NEEDS_ITS_OWN_YES", "message": OWN_YES}, OWN_YES),
        ({"code": "PREVIEW_NOT_CONFIRMED", "message": "The part changed after it was shown."}, "The part changed"),
        ({"code": "PREVIEW_TOKEN_INVALID", "message": "call issue_preview_token"}, SEE_IT_AGAIN),
    ],
)
def test_the_refusals_own_reason_reaches_the_person(terminal, tmp_path, monkeypatch, stage_pictures, refusal, said):
    runner, printer, _opened = terminal
    _signed_out(monkeypatch)
    asks = {"code": "PREVIEW_NOT_CONFIRMED", "message": "nobody said go yet"}
    answers = iter([asks, refusal])  # before the person is asked, then after their yes
    monkeypatch.setattr(server, "_preview_gate_error", lambda *_a, **_k: {"success": False, "error": next(answers)})
    result = runner.invoke(cli, ["print", sliced_archive(tmp_path / "keychain.gcode.3mf")], input="y\n")
    assert result.exit_code != 0 and printer.started == []
    flat = " ".join(result.output.split())
    assert said in flat and "Nothing was sent to the printer" in flat
    assert (SEE_IT_AGAIN in flat) is (said == SEE_IT_AGAIN)
    assert "issue_preview_token" not in flat


def test_a_plate_whose_spools_were_not_known_is_asked_about_again():
    refusal = {"code": "PREVIEW_NOT_CONFIRMED", "message": "nobody said go"}
    said = _refused_after_a_yes(refusal, "two.3mf", plate_missed=True)
    assert "needs a yes to its sliced plate" in said and "nobody said go" not in said
    changed = {**refusal, "changed_part": {"now": "x"}}
    assert "nobody said go" in _refused_after_a_yes(changed, "two.3mf", plate_missed=True)


def test_one_wording_for_a_second_filament_unit():
    from kiln.printers.bambu import BambuAdapter

    said = BambuAdapter._tool_slots_report_refusal("two.3mf", ANOTHER_UNIT).message
    assert ANOTHER_UNIT in said and said.endswith(ANOTHER_UNIT_REMEDY)


def test_plain_pictures_are_not_asked_about_as_a_look(terminal, tmp_path, monkeypatch):
    """Pictures that are no preview are said to be none, whether or not they
    opened; the person has the one start question."""
    runner, printer, _opened = terminal
    _signed_out(monkeypatch)
    monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: True)
    monkeypatch.setattr("kiln.preview_evidence.stage_draws_sliced_files", lambda: False)
    path = sliced_archive(tmp_path / "other.gcode.3mf", model_height=1.0, printed_to=10.0)
    result = runner.invoke(cli, ["print", path], input="y\n")
    assert result.exit_code == 0, result.output
    assert "so they do not count as its preview" in result.output and "Have you opened" not in result.output
    assert printer.started == ["other.gcode.3mf"]
