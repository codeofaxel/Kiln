"""Tests for ``kiln install-openscad`` — the OpenSCAD-snapshot helper."""
from unittest import mock

import click
from click.testing import CliRunner

from kiln.cli.install_openscad import (
    install_openscad,
    register_install_openscad_cli,
)
from kiln.openscad_setup import SetUpResult

_MOD = "kiln.cli.install_openscad"
_SET_UP = "kiln.openscad_setup.set_up_kilns_copy"
_OLD_INTEL = "OpenSCAD 2021.01 at /Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD is built only for Intel Macs"


def test_registers_command():
    group = click.Group()
    register_install_openscad_cli(group)
    assert "install-openscad" in group.commands


def test_already_current_skips_install():
    """A current snapshot already present -> no install attempted."""
    with mock.patch(f"{_MOD}._current_openscad", return_value=("/usr/bin/openscad", "2024.12.19", 2024, "")), \
         mock.patch(f"{_MOD}._min_year", return_value=2024), \
         mock.patch(_SET_UP) as set_up, \
         mock.patch(f"{_MOD}._run") as run:
        res = CliRunner().invoke(install_openscad, [])
    assert res.exit_code == 0
    assert "already current" in res.output
    run.assert_not_called()
    set_up.assert_not_called()


def test_force_reinstalls_even_when_current(monkeypatch):
    monkeypatch.setattr(f"{_MOD}.sys.platform", "darwin")
    with mock.patch(f"{_MOD}._current_openscad", return_value=("/x/openscad", "2024.1.1", 2024, "")), \
         mock.patch(f"{_MOD}._min_year", return_value=2024), \
         mock.patch(_SET_UP, return_value=SetUpResult(True, "set up")) as set_up:
        res = CliRunner().invoke(install_openscad, ["--force"])
    assert res.exit_code == 0
    set_up.assert_called_once()  # --force runs the install despite being current


def test_macos_sets_up_kilns_own_copy_without_homebrew(monkeypatch):
    """A Mac with no Homebrew still gets a current OpenSCAD: Kiln's own copy."""
    monkeypatch.setattr(f"{_MOD}.sys.platform", "darwin")
    states = [(None, "", 0, ""), ("/Users/x/.kiln/tools/OpenSCAD.app/Contents/MacOS/OpenSCAD", "2026.10.11", 2026, "")]
    with mock.patch(f"{_MOD}._current_openscad", side_effect=states), \
         mock.patch(f"{_MOD}._min_year", return_value=2024), \
         mock.patch(f"{_MOD}.shutil.which", return_value=None), \
         mock.patch(_SET_UP, return_value=SetUpResult(True, "set up")) as set_up, \
         mock.patch(f"{_MOD}._run") as run:
        res = CliRunner().invoke(install_openscad, [])
    assert res.exit_code == 0
    set_up.assert_called_once()
    run.assert_not_called()  # no brew, no package manager
    assert "installed and current" in res.output


def test_macos_replaces_an_intel_only_copy(monkeypatch):
    """An Intel-only OpenSCAD counts as not current: it says why and sets up Kiln's copy."""
    monkeypatch.setattr(f"{_MOD}.sys.platform", "darwin")
    states = [("/Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD", "2021.01", 2021, _OLD_INTEL),
              ("/Users/x/.kiln/tools/OpenSCAD.app/Contents/MacOS/OpenSCAD", "2026.10.11", 2026, "")]
    with mock.patch(f"{_MOD}._current_openscad", side_effect=states), \
         mock.patch(f"{_MOD}._min_year", return_value=2024), \
         mock.patch(_SET_UP, return_value=SetUpResult(True, "set up")) as set_up:
        res = CliRunner().invoke(install_openscad, [])
    assert "built only for Intel Macs" in res.output
    set_up.assert_called_once()
    assert "installed and current" in res.output


def test_check_fails_for_an_intel_only_copy():
    with mock.patch(f"{_MOD}._current_openscad",
                    return_value=("/Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD", "2026.1.1", 2026, _OLD_INTEL)), \
         mock.patch(f"{_MOD}._min_year", return_value=2024):
        res = CliRunner().invoke(install_openscad, ["--check"])
    assert res.exit_code == 1


def test_linux_without_snap_shows_manual(monkeypatch):
    monkeypatch.setattr(f"{_MOD}.sys.platform", "linux")
    with mock.patch(f"{_MOD}._current_openscad", return_value=(None, "", 0, "")), \
         mock.patch(f"{_MOD}._min_year", return_value=2024), \
         mock.patch(f"{_MOD}.shutil.which", return_value=None), \
         mock.patch(f"{_MOD}._run") as run:
        res = CliRunner().invoke(install_openscad, [])
    assert res.exit_code == 0
    assert "openscad.org/downloads#snapshots" in res.output
    run.assert_not_called()


def test_install_failure_is_reported_honestly(monkeypatch):
    """Set-up runs but OpenSCAD still isn't current -> honest fail, manual step shown."""
    monkeypatch.setattr(f"{_MOD}.sys.platform", "darwin")
    with mock.patch(f"{_MOD}._current_openscad", return_value=(None, "", 0, "")), \
         mock.patch(f"{_MOD}._min_year", return_value=2024), \
         mock.patch(_SET_UP, return_value=SetUpResult(False, "OpenSCAD couldn't be downloaded.")):
        res = CliRunner().invoke(install_openscad, [])
    assert res.exit_code == 0
    assert "didn't complete" in res.output
    assert "couldn't be downloaded" in res.output
    assert "openscad.org/downloads#snapshots" in res.output  # manual fallback shown
