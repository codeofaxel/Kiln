"""A test or a sandboxed run opens nothing on the screen; a person's run opens as before."""

from __future__ import annotations

import webbrowser

import click
import pytest
from click.testing import CliRunner

from kiln import dev_home_guard, run_program
from kiln.cli.main import cli


@pytest.fixture
def as_run(monkeypatch):
    """``as_run(sandbox=True)``: a sandboxed run; ``sandbox=False``: a person's own run."""
    monkeypatch.setattr(dev_home_guard, "_pytest_running", lambda: False)
    monkeypatch.delenv(dev_home_guard.MOVED_ENV, raising=False)

    def _set(*, sandbox: bool) -> None:
        if sandbox:
            monkeypatch.setenv(dev_home_guard.SANDBOX_ENV, "1")
        else:
            monkeypatch.delenv(dev_home_guard.SANDBOX_ENV, raising=False)

    return _set


@pytest.fixture
def previewed(monkeypatch, tmp_path):
    """``kiln preview`` on a model whose render is one picture; the programs it starts are recorded."""
    model = tmp_path / "openscad-0123456789ab.stl"
    model.write_text("solid x\nendsolid x\n", encoding="utf-8")
    image = str(tmp_path / "openscad-0123456789ab_iso.png")

    import kiln.model_visualizer as visualizer

    monkeypatch.setattr(
        visualizer, "visualize_model",
        lambda _path, **_k: {"success": True, "views": [{"path": image}], "rendered": 1, "failed": 0},
    )
    started: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(run_program, "run", lambda args, **kw: started.append((list(args), kw)))
    return str(model), image, started


def test_kiln_preview_in_a_sandbox_opens_nothing_and_says_where_the_picture_is(as_run, previewed):
    as_run(sandbox=True)
    model, image, started = previewed
    result = CliRunner().invoke(cli, ["preview", model])
    assert result.exit_code == 0, result.output
    assert started == []
    assert f"It is here: {image}" in result.stderr


def test_kiln_preview_at_a_persons_terminal_opens_the_picture_as_before(as_run, previewed):
    as_run(sandbox=False)
    model, image, started = previewed
    result = CliRunner().invoke(cli, ["preview", model])
    assert result.exit_code == 0, result.output
    assert started == [(["open", image], {"check": False})]
    assert "It is here" not in result.stderr


def test_a_test_run_opens_nothing_even_without_the_sandbox_setting(monkeypatch):
    monkeypatch.delenv(dev_home_guard.SANDBOX_ENV, raising=False)
    monkeypatch.delenv(dev_home_guard.MOVED_ENV, raising=False)
    opened: list[str] = []
    assert run_program.show("/x/y.png", opened.append) is None
    assert opened == []


@pytest.mark.parametrize("sandbox, expected", [(True, []), (False, ["https://kiln3d.com"])])
def test_a_web_address_is_handed_to_the_browser_only_outside_a_sandbox(as_run, monkeypatch, capsys, sandbox, expected):
    as_run(sandbox=sandbox)
    monkeypatch.setattr(run_program, "_avoids_fork", lambda: False)
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url, **_k: opened.append(url) or True)
    assert run_program.open_url("https://kiln3d.com") is (not sandbox)
    assert opened == expected
    said = capsys.readouterr().err
    assert ("It is here: https://kiln3d.com" in said) is sandbox


@pytest.mark.parametrize("sandbox, expected", [(True, []), (False, ["/plate/now.jpg"])])
def test_a_file_handed_to_click_launch_is_opened_only_outside_a_sandbox(as_run, monkeypatch, sandbox, expected):
    as_run(sandbox=sandbox)
    opened: list[str] = []
    monkeypatch.setattr(click, "launch", lambda target, **_k: opened.append(target) or 0)
    run_program.show("/plate/now.jpg", click.launch)
    assert opened == expected
