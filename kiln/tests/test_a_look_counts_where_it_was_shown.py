"""A look counts only where it was shown, and for the person it was shown to.

Kiln keeps one record on this computer of what was shown of a file, and
both an AI app and the terminal read it.  A still an AI app made of a part
(signed out, on an app with no 3D panel, or through ``visualize_model``) is
the app's look; ``kiln print`` at a terminal counts only what it shows the
person there.  When the terminal could draw nothing itself, it opens the
app's still before it asks, and a person who did not look starts nothing.
A look at a terminal is likewise no look in an app, and one terminal
command's look is no look for the next.
"""
# ruff: noqa: F811 -- the terminal and picture fixtures are taken by name

from __future__ import annotations

import pytest

from kiln import preview_evidence, server
from kiln.cli import print_gate
from kiln.cli.main import cli
from tests.test_a_sliced_file_is_shown_like_everything import (  # noqa: F401 -- fixtures, taken by name
    _isolated,
    _signed_out,
    sliced_archive,
    stage_pictures,
    terminal,
)

LOOK_QUESTION = "Have you opened the preview of keychain.gcode.3mf and looked at it?"


@pytest.fixture(autouse=True)
def _stage_cached(monkeypatch, tmp_path):
    """The stage document is on this computer, as in an app that has drawn it."""
    from tests import _stage_stub
    from tests import test_an_existing_file_on_the_stage as door

    monkeypatch.setattr(door, "_cache_the_stage", lambda: _stage_stub.install(monkeypatch, tmp_path / "stagehome"))


def _app_still(path: str, how: str) -> str:
    """An AI app shows *path* as still pictures, signed out; returns the still on record."""
    if how == "show_on_stage":
        from tests.test_a_look_without_a_sign_in import _no_panel
        from tests.test_an_existing_file_on_the_stage import _show

        sc = _show(path, host=_no_panel())
        assert sc["shown"]["door"] == "still", sc.get("shown")
    else:
        made = server.visualize_model(path)
        assert made["success"], made
    still = preview_evidence.evidence_for(path).get("png") or {}
    assert still.get("picture"), still
    return str(still["picture"])


def _terminal_draws_nothing(monkeypatch) -> None:
    monkeypatch.setattr(
        "kiln.model_visualizer.visualize_model", lambda *a, **k: {"success": False, "error": "The drawing timed out."},
    )


@pytest.mark.parametrize("earlier", ["show_on_stage", "visualize_model"])
@pytest.mark.parametrize(
    ("how", "answers", "starts"),
    [("held_back", "n\n", False), ("held_back", "y\ny\n", True), ("opened", "y\n", True)],
)
def test_an_apps_still_is_opened_at_the_terminal_before_anything_starts(
    terminal, tmp_path, monkeypatch, stage_pictures, earlier, how, answers, starts,
):
    runner, printer, opened = terminal
    _signed_out(monkeypatch)
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")
    still = _app_still(path, earlier)
    _terminal_draws_nothing(monkeypatch)
    monkeypatch.setattr("kiln.run_program._held_off_screen", lambda: how == "held_back")
    recorded: list = []
    real = print_gate.set_consent
    monkeypatch.setattr(print_gate, "set_consent", lambda consent: recorded.append(consent) or real(consent))

    result = runner.invoke(cli, ["print", path], input=answers)

    assert "made earlier on this computer" in result.output, result.output
    assert (LOOK_QUESTION in result.output) is (how == "held_back"), result.output
    assert opened == ([] if how == "held_back" else [still])
    if how == "held_back":
        assert f"It is here: {still}" in result.output
    if starts:
        assert result.exit_code == 0, result.output
        assert result.output.count("Start printing") == 1
        assert printer.started == ["keychain.gcode.3mf"] and len(recorded) == 1
    else:
        assert result.exit_code != 0
        assert printer.started == [] and recorded == []
        assert "Start printing" not in result.output


def test_with_nothing_shown_anywhere_the_terminal_describes_the_job(terminal, tmp_path, monkeypatch, stage_pictures):
    runner, printer, opened = terminal
    _signed_out(monkeypatch)
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")
    _terminal_draws_nothing(monkeypatch)

    result = runner.invoke(cli, ["print", path], input="y\n")

    assert "Kiln is describing this job, not showing it" in result.output, result.output
    assert opened == [] and LOOK_QUESTION not in result.output


def test_the_terminals_own_look_is_what_it_opens(terminal, tmp_path, monkeypatch, stage_pictures):
    runner, printer, opened = terminal
    _signed_out(monkeypatch)
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")
    still = _app_still(path, "visualize_model")

    result = runner.invoke(cli, ["print", path], input="y\n")

    assert result.exit_code == 0, result.output
    assert result.output.count("Start printing") == 1 and LOOK_QUESTION not in result.output
    assert len(opened) == 1 and opened[0] != still and opened[0].endswith(".png")
    assert "made earlier" not in result.output and "as Kiln's 3D stage draws it" in result.output
    assert printer.started == ["keychain.gcode.3mf"]


def test_the_apps_own_start_counts_its_own_still(tmp_path, monkeypatch, stage_pictures):
    _signed_out(monkeypatch)
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")
    _app_still(path, "show_on_stage")

    issued = server.issue_preview_token(path, door="png")

    assert issued.get("success") is True, issued


def test_a_look_at_a_terminal_is_no_look_in_an_app(tmp_path, monkeypatch, stage_pictures):
    from click.testing import CliRunner

    _signed_out(monkeypatch)
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")
    shown = CliRunner().invoke(cli, ["preview", path, "--no-open"])
    assert shown.exit_code == 0, shown.output

    issued = server.issue_preview_token(path, door="png")

    assert issued.get("success") is False, issued


def test_one_terminal_commands_look_is_no_look_for_the_next(tmp_path, monkeypatch, stage_pictures):
    _signed_out(monkeypatch)
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")
    assert print_gate.render_for_terminal(path)[0]
    monkeypatch.setattr(preview_evidence, "_THIS_PROGRAM", "the next terminal command", raising=False)
    _terminal_draws_nothing(monkeypatch)

    shown = print_gate.show_at_terminal(path)

    assert shown.token is None and shown.door == "described", (shown.door, shown.lines)
    with preview_evidence.shown_at_the_terminal():
        refusal, _verdict = preview_evidence.judge(path, "png", host_renders=False)
    assert refusal is not None


def test_a_link_opened_at_a_terminal_is_no_look_in_an_app(terminal, tmp_path, monkeypatch, stage_pictures):
    import time

    from tests.test_a_sliced_file_is_shown_like_everything import _signed_in

    runner, printer, opened = terminal
    url = "https://kiln3d.com/view/abc"
    _signed_in(monkeypatch, answer=({"viewer_url": url, "expires_at": time.time() + 1800, "cached": False}, ""))
    path = sliced_archive(tmp_path / "keychain.gcode.3mf")
    result = runner.invoke(cli, ["print", path], input="y\n")
    assert result.exit_code == 0 and opened == [url], result.output

    issued = server.issue_preview_token(path, door="url")

    assert issued.get("success") is False, issued
