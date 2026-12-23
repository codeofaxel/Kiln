"""At a terminal, a start refused after the person said yes tells them the
refusal's own reason.  Only a preview that no longer covers the start is
answered with "run the same command again to see it"; and nothing is sent."""

from __future__ import annotations

import re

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

    assert set(ANOTHER_UNIT) == {"ams_3p", "ams_3h"}
    for why in ANOTHER_UNIT.values():
        said = BambuAdapter._tool_slots_report_refusal("two.3mf", why).message
        assert why in said and said.endswith(ANOTHER_UNIT_REMEDY)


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


def _worded_for_an_ai_app():
    from kiln import print_signoff

    changed = {"was": "/parts/two.stl", "now": "/parts/two_repaired.stl", "how": "repaired"}
    return {
        "nothing shown": ({"code": "PREVIEW_NOT_CONFIRMED", "message": print_signoff.not_confirmed_message("kiln print")},
                          SEE_IT),
        "a yes and no preview": (server._unseen_error("kiln print", "/parts/two.3mf")["error"], SEE_IT),
        "a plate that was not shown": (
            {"code": "PREVIEW_NOT_CONFIRMED", "message": print_signoff.token_rejected_message("token_plate_mismatch")},
            "the preview was of another plate of this file. " + SEE_IT),
        "a part Kiln changed": (
            {"code": "PREVIEW_NOT_CONFIRMED", "changed_part": changed,
             "message": 'start "/parts/two_repaired.stl" again with a preview token issued for that file'},
            "Run your command again with the changed part, /parts/two_repaired.stl"),
        "anything else": (
            {"code": "HELD", "message": "The bed is 3.5 mm low. Call `look_at_plate` and start again."},
            "The bed is 3.5 mm low. Look at the plate and start again."),
    }


SEE_IT = "Run the same command again to see it and answer again."


@pytest.mark.parametrize("case", ["nothing shown", "a yes and no preview", "a plate that was not shown",
                                  "a part Kiln changed", "anything else"])
def test_a_refusal_worded_for_an_ai_app_is_said_for_a_person(case):
    refusal, way_on = _worded_for_an_ai_app()[case]
    said = _refused_after_a_yes(refusal, "two.3mf")
    assert said.startswith("Nothing was sent to the printer") and way_on in said
    assert not re.search(r"[a-z]+_[a-z_]+\(|`|preview.token|KILN_SKIP", said), said


def test_a_file_name_is_not_taken_for_a_tool():
    refusal = {"code": "HELD", "message": "gear_box(1).3mf is sliced for another nozzle."}
    assert _refused_after_a_yes(refusal, "gear_box(1).3mf").endswith(refusal["message"])


@pytest.mark.parametrize(("message", "said"), [
    ("Printer needs repair: use `set_machine_repair` once it is fixed. Do not print.",
     "Printer needs repair: use your AI app once it is fixed. Do not print."),
    ("The bed is not clear, so call look_at_plate(seen=\"clear\") first.",
     "The bed is not clear, so look at the plate first."),
    ("The file changed; show it again with `show_on_stage`.",
     "The file changed; show it again by running the same command again."),
])
def test_a_reason_in_the_same_sentence_as_a_tool_is_kept(message, said):
    assert said in _refused_after_a_yes({"code": "HELD", "message": message}, "two.3mf")


@pytest.mark.parametrize("message", [
    "The start line sets bed_temp(60), and this plate takes 55.",
    "`first_layer_height` is 0.4, and this nozzle prints 0.3 at most.",
    "start_print.gcode is sliced for another nozzle.",
])
def test_a_setting_or_a_file_that_only_looks_like_a_tool_is_left_alone(message):
    assert _refused_after_a_yes({"code": "HELD", "message": message}, "two.3mf") == (
        f"Nothing was sent to the printer. {message}"
    )


def test_every_refusal_the_start_gate_words_names_no_tool_here():
    from kiln import preview_gate, print_signoff
    from kiln.plate_state import LOOK_NEEDED, UnaskedStartLook

    look = UnaskedStartLook(verdict=LOOK_NEEDED, frame="/pictures/bed.jpg")
    texts = [
        print_signoff.not_confirmed_message("kiln print"),
        server._unseen_error("kiln print", "/parts/two.3mf")["error"]["message"],
        server._look_first_error("kiln print", "garage", look)["error"]["message"],
        *(print_signoff.token_rejected_message(reason) for reason in preview_gate._REASON_WORDS),
    ]
    tools = set(server.mcp._tool_manager._tools)
    assert {"show_on_stage", "issue_preview_token", "look_at_plate"} <= tools
    for text in texts:
        for code in ("PREVIEW_NOT_CONFIRMED", "HELD"):
            said = _refused_after_a_yes({"code": code, "message": text}, "two.3mf")
            assert not {w for w in re.findall(r"[a-z]+(?:_[a-z0-9]+)+", said) if w in tools}, said
            assert code == "HELD" or ("same command again" in said and "token" not in said), said


def test_the_bed_row_beside_a_missing_preview_is_kept():
    from kiln import print_signoff

    text = f"{print_signoff.not_confirmed_message('kiln print')} Tell the person about the bed before they say yes: B is on it."
    assert "B is on it." in _refused_after_a_yes({"code": "PREVIEW_NOT_CONFIRMED", "message": text}, "two.3mf")
