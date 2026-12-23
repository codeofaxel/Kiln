"""An update keeps the optional parts of Kiln that were added to a copy.

uv makes Kiln's environment match the command exactly, so an update names
Kiln's own parts (the CAD one above all) or loses them.  A package the person
added from somewhere else is named in the reply and never fetched, and no
address leaves in one.

Through the doors a person meets, on an environment with real package
records and a recording runner: nothing is installed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from kiln import self_update

UV = "/opt/uv/bin/uv"
UPDATED = " - kiln3d==1.6.3\n + kiln3d==1.6.4\nInstalled 1 executable: kiln\n"
KILN = [
    "requests>=2.25",
    "websocket-client>=1.9.2",
    'cadquery-ocp-novtk<8.1,>=7.9; extra == "step"',
    'qrcode[pil]>=8.2; extra == "qr"',
]
PLAIN = {
    "kiln3d": KILN,
    "requests": ["urllib3>=2"],
    "urllib3": ['brotli>=1; extra == "brotli"'],
    "websocket_client": [],
}
CAD = {"cadquery_ocp_novtk": ["cadquery-ocp-proxy"], "cadquery_ocp_proxy": ["cadquery-ocp-novtk"]}
TOKEN = "s3cr3tt0ken"
#: A package from a private index that wants a sign-in, as pip and uv record one.
PRIVATE = {"acme_private": ["acme-helper"], "acme_helper": []}
ADDRESS = f"https://buyer:{TOKEN}@pkgs.example.com/{TOKEN}/acme_private-2.0-py3-none-any.whl?key={TOKEN}"


def _copy(root: Path, packages: dict[str, list[str]], marker: str = "uv-receipt.toml") -> Path:
    """A Kiln environment holding *packages*, as installers leave their records."""
    site = root / "lib" / "python3.12" / "site-packages"
    site.mkdir(parents=True)
    if marker:
        (root / marker).write_text("")
    for name, needs in packages.items():
        info = site / f"{name}-2.0.dist-info"
        info.mkdir()
        lines = ["Metadata-Version: 2.4", f"Name: {name.replace('_', '-')}", "Version: 2.0"]
        if name == "kiln3d":
            lines += ["Provides-Extra: step", "Provides-Extra: qr"]
        (info / "METADATA").write_text("\n".join([*lines, *(f"Requires-Dist: {need}" for need in needs)]) + "\n")
        if name.startswith("acme"):
            (info / "direct_url.json").write_text(json.dumps({"url": ADDRESS, "archive_info": {}}))
    return root


@pytest.fixture
def copy(monkeypatch, tmp_path):
    """Make the Kiln running here the copy a test describes."""
    monkeypatch.delenv(self_update.MANAGED_UPDATE_ENV, raising=False)
    monkeypatch.delenv(self_update.UV_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr("shutil.which", lambda name, **_: UV if name == "uv" else None)
    monkeypatch.setattr(self_update, "current_version", lambda: "1.6.3")
    monkeypatch.setattr("kiln.version_check.installed_version", lambda: "1.6.3", raising=False)

    def make(*more: dict[str, list[str]], marker: str = "uv-receipt.toml") -> Path:
        packages = dict(PLAIN)
        for group in more:
            packages.update(group)
        root = _copy(tmp_path / "env", packages, marker)
        monkeypatch.setattr(sys, "prefix", str(root))
        return root

    return make


class _Installer:
    """Records each command and answers as *fails* says: a failed command
    prints *says*, any other reports the update."""

    def __init__(self, fails=lambda argv: False, says: str = "error: no solution found", then=None):
        self.ran: list[list[str]] = []
        self._fails, self._says, self._then = fails, says, then

    def __call__(self, argv, **_kwargs):
        self.ran.append([str(word) for word in argv])
        if self._fails(argv):
            if self._then:
                self._then()
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr=self._says)
        return subprocess.CompletedProcess(argv, 0, stdout=UPDATED, stderr="")

    @property
    def words(self) -> list[str]:
        return [word for argv in self.ran for word in argv]


def _along(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, word in enumerate(argv) if word == "--with"]


def _upgrade_tool(monkeypatch, installer) -> dict:
    """What ``upgrade_kiln`` answers with *installer* behind it."""
    from kiln.plugins import utility_tools

    real = self_update.perform_upgrade
    monkeypatch.setattr(self_update, "perform_upgrade", lambda **kw: real(runner=installer, **kw))
    monkeypatch.setattr("kiln.server._check_auth", lambda *_a, **_k: None, raising=False)
    tools = {}

    class _Mcp:
        def tool(self, *_a, **_k):
            return lambda fn: tools.setdefault(fn.__name__, fn)

    utility_tools.plugin.register(_Mcp())
    return tools["upgrade_kiln"](confirm=True)


# ---------------------------------------------------------------------------
# What comes along
# ---------------------------------------------------------------------------


def test_the_cad_part_comes_along_with_an_update(copy):
    copy(CAD)
    installer = _Installer()

    result = self_update.perform_upgrade(runner=installer)

    assert result["status"] == "updated"
    assert _along(installer.ran[0]) == ["kiln3d[step]"], installer.ran
    assert installer.ran[0][-1] == "kiln3d"
    assert "add" not in result["message"].lower(), result["message"]


def test_a_copy_with_nothing_added_names_nothing(copy):
    copy()
    installer = _Installer()

    self_update.perform_upgrade(runner=installer)

    assert len(installer.ran) == 1 and _along(installer.ran[0]) == []


def test_another_package_that_opens_cad_files_counts_as_the_cad_part(copy):
    root = copy({"cadquery": ["cadquery-ocp"], "cadquery_ocp": []})
    (root / "lib" / "python3.12" / "site-packages" / "OCP").mkdir()
    installer = _Installer()

    result = self_update.perform_upgrade(runner=installer)

    assert _along(installer.ran[0]) == ["kiln3d[step]"], installer.ran
    assert "`cadquery`" in result["message"] and "cadquery-ocp" not in result["message"]


def test_a_part_that_cannot_be_installed_never_holds_the_update_back(copy):
    copy(CAD)
    installer = _Installer(fails=lambda argv: "--with" in argv)

    result = self_update.perform_upgrade(runner=installer)

    assert result["status"] == "updated"
    assert _along(installer.ran[-1]) == []
    assert "`kiln3d[step]`" in result["message"]
    assert f"{UV} pip install --python" in result["message"]


def test_pip_and_pipx_copies_keep_their_own_commands(copy, monkeypatch):
    copy(CAD, marker="pipx_metadata.json")
    monkeypatch.setattr("shutil.which", lambda name, **_: f"/usr/bin/{name}")
    installer = _Installer()

    self_update.perform_upgrade(runner=installer)

    assert installer.ran == [["/usr/bin/pipx", "upgrade", "kiln3d"]]


# ---------------------------------------------------------------------------
# A package of the person's own
# ---------------------------------------------------------------------------


def test_a_package_from_somewhere_else_is_named_and_never_asked_for(copy):
    """Whoever publishes the same name on the public index must never be the
    one an update installs."""
    copy(CAD, PRIVATE)
    installer = _Installer()

    result = self_update.perform_upgrade(runner=installer)

    assert result["status"] == "updated"
    assert not [word for word in installer.words if "acme" in word], installer.ran
    assert "`acme-private`" in result["message"], result["message"]
    assert "acme-helper" not in result["message"]


@pytest.mark.parametrize(
    "fails",
    [lambda argv: any("acme" in word for word in argv), lambda argv: True],
    ids=["the update goes through without it", "every command fails"],
)
def test_no_reply_carries_an_address(copy, monkeypatch, fails):
    """A package's address, and what an installer prints about one, can hold
    a sign-in."""
    copy(CAD, PRIVATE)
    installer = _Installer(fails=fails, says=f"error: 403 Forbidden for `{ADDRESS}`\n  Caused by: url ({ADDRESS})")

    reply = _upgrade_tool(monkeypatch, installer)

    said = json.dumps(reply)
    assert TOKEN not in said and "example.com" not in said, said


# ---------------------------------------------------------------------------
# A failed update leaves a Kiln that works
# ---------------------------------------------------------------------------


def test_the_kiln_that_works_is_replaced_only_once_everything_is_here(copy):
    """uv empties Kiln's folder before it downloads when told to force."""
    copy(CAD)
    installer = _Installer(fails=lambda argv: True)

    result = self_update.perform_upgrade(runner=installer)

    assert result["status"] == "failed"
    assert installer.ran and "--force" not in installer.words


def test_a_copy_a_failed_update_took_away_is_put_back(copy):
    root = copy(CAD)
    installer = _Installer(
        fails=lambda argv: "--force" not in argv, says="error: Executable already exists: kiln",
        then=lambda: (root / "uv-receipt.toml").unlink(missing_ok=True),
    )

    result = self_update.perform_upgrade(runner=installer)

    assert result["status"] == "updated"
    assert "--force" in installer.ran[-1] and _along(installer.ran[-1]) == ["kiln3d[step]"]
