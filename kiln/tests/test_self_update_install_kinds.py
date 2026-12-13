"""Updating Kiln works the way this copy was installed.

Kiln's installer puts Kiln in its own environment with ``uv tool install``,
pinned to the release it installed, and that environment has no pip: an
update that ran ``python -m pip install --upgrade kiln3d`` there could only
fail.  A pipx copy is updated by pipx, and a pip copy by pip.  Each ends with
one restart step, and a failure names the one line that does it by hand.

Through ``self_update.perform_upgrade`` (what ``upgrade_kiln`` runs) with the
environment's own marker files and a recording runner: nothing is installed.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from kiln import self_update


def _env(tmp_path: Path, marker: str | None) -> Path:
    prefix = tmp_path / "env"
    prefix.mkdir()
    if marker:
        (prefix / marker).write_text("")
    return prefix


def _runner(stdout: str = "", returncode: int = 0):
    ran: list[list[str]] = []

    def run(argv, **_kwargs):
        ran.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr="")

    return ran, run


@pytest.fixture(autouse=True)
def _plain(monkeypatch, tmp_path):
    monkeypatch.delenv(self_update.MANAGED_UPDATE_ENV, raising=False)
    monkeypatch.delenv(self_update.UV_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(self_update, "current_version", lambda: "1.6.0")
    monkeypatch.setattr("kiln.version_check.installed_version", lambda: "1.6.0", raising=False)


def test_an_installer_copy_is_updated_by_uv_not_pip(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(_env(tmp_path, "uv-receipt.toml")))
    monkeypatch.setattr("shutil.which", lambda name: "/opt/uv/bin/uv" if name == "uv" else None)
    ran, run = _runner(" - kiln3d==1.6.0\n + kiln3d==1.6.1\nInstalled 1 executable: kiln\n")

    result = self_update.perform_upgrade(runner=run)

    assert ran and ran[0][:3] == ["/opt/uv/bin/uv", "tool", "install"], ran
    assert "--upgrade" in ran[0] and ran[0][-1] == "kiln3d"
    assert "pip" not in ran[0]
    assert result["status"] == "updated" and result["installed"] == "1.6.1"
    assert result["restart_required"] is True
    assert self_update.RESTART_NOTE in result["message"]


def test_an_installer_copy_with_no_uv_names_the_installer(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(_env(tmp_path, "uv-receipt.toml")))
    monkeypatch.setattr("shutil.which", lambda name: None)
    ran, run = _runner()

    result = self_update.perform_upgrade(runner=run)

    assert ran == [] and result["status"] == "failed"
    assert result["command"] in (
        "curl -fsSL https://www.kiln3d.com/install.sh | sh",
        "irm https://www.kiln3d.com/install.ps1 | iex",
    )
    assert result["command"] in result["message"]


def test_a_pipx_copy_is_updated_by_pipx(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(_env(tmp_path, "pipx_metadata.json")))
    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/pipx" if name == "pipx" else None)
    ran, run = _runner("upgraded package kiln3d from 1.6.0 to 1.6.1 (location: /x)\n")

    result = self_update.perform_upgrade(runner=run)

    assert ran[0] == ["/usr/local/bin/pipx", "upgrade", "kiln3d"]
    assert result["status"] == "updated" and result["installed"] == "1.6.1"


def test_a_pip_copy_is_still_updated_by_pip(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(_env(tmp_path, None)))
    ran, run = _runner("Successfully installed kiln3d-1.6.1\n")

    result = self_update.perform_upgrade(runner=run)

    assert ran[0] == [sys.executable, "-m", "pip", "install", "--upgrade", "kiln3d"]
    assert result["status"] == "updated" and result["installed"] == "1.6.1"


def test_a_failed_update_names_the_line_for_this_install(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "prefix", str(_env(tmp_path, "pipx_metadata.json")))
    monkeypatch.setattr("shutil.which", lambda name: "/usr/local/bin/pipx" if name == "pipx" else None)
    monkeypatch.setattr(self_update.importlib.util, "find_spec", lambda name: None)
    _, run = _runner(returncode=1)

    result = self_update.perform_upgrade(runner=run)

    assert result["status"] == "failed" and result["command"] == "pipx upgrade kiln3d"
    assert "pipx upgrade kiln3d" in result["message"]


def test_a_reinstall_of_the_same_version_is_already_current(monkeypatch, tmp_path):
    """uv's forced reinstall names the version it put back, unchanged."""
    monkeypatch.setattr(sys, "prefix", str(_env(tmp_path, "uv-receipt.toml")))
    monkeypatch.setattr("shutil.which", lambda name: "/opt/uv/bin/uv" if name == "uv" else None)
    _, run = _runner("Installed 49 packages in 98ms\n + kiln3d==1.6.0\nInstalled 2 executables: kiln, kiln3d\n")

    result = self_update.perform_upgrade(runner=run)

    assert result["status"] == "already_latest" and result["restart_required"] is False
