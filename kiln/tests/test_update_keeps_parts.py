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
import os
import re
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
        self.started_in: list[str] = []
        self._fails, self._says, self._then = fails, says, then

    def __call__(self, argv, **options):
        self.ran.append([str(word) for word in argv])
        self.started_in.append(str(options.get("cwd") or Path.cwd()))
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


def test_the_line_said_with_the_restart_still_names_what_was_left_out(monkeypatch):
    """The restart after an update writes its own line, the only one said
    when Kiln updated itself."""
    from kiln import update_restart

    monkeypatch.setattr(update_restart, "_holding", lambda: ([], []))
    monkeypatch.setattr(update_restart, "restart_bridge", lambda *_a, **_k: update_restart.NOT_RUNNING)
    monkeypatch.setattr(update_restart, "_can_restart_self", lambda: False)
    left_out = self_update.others_line(["acme-private"])

    said = update_restart.after_update({"status": "updated", "installed": "1.6.4", "left_behind": left_out})["message"]

    assert "1.6.4" in said and said.endswith(left_out)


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


def test_kiln_comes_back_alone_when_a_part_cannot_be_downloaded(copy):
    root = copy(CAD)
    installer = _Installer(
        fails=lambda argv: "--force" not in argv or "--with" in argv, says="error: Failed to fetch the package",
        then=lambda: (root / "uv-receipt.toml").unlink(missing_ok=True),
    )

    result = self_update.perform_upgrade(runner=installer)

    assert result["status"] == "updated"
    assert "--force" in installer.ran[-1] and _along(installer.ran[-1]) == []
    assert "`kiln3d[step]`" in result["message"]


@pytest.mark.skipif(os.name == "nt", reason="starts a POSIX program")
def test_kiln_is_put_back_when_its_own_python_went_with_it(monkeypatch, tmp_path):
    """uv takes Kiln's whole environment away, the Python running this in it."""
    from kiln import run_program

    monkeypatch.setattr(run_program, "_avoids_fork", lambda: True)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "gone" / "bin" / "python"))

    ran = self_update.start(run_program.run, ["pwd"], capture_output=True, text=True)

    assert os.path.samefile(ran.stdout.strip(), Path.home() / ".kiln")


@pytest.mark.parametrize("marker", ["pipx_metadata.json", ""])
def test_a_failed_pip_or_pipx_update_is_not_run_again_with_force(copy, monkeypatch, marker):
    copy(marker=marker)
    monkeypatch.setattr("shutil.which", lambda name, **_: f"/usr/bin/{name}")
    installer = _Installer(fails=lambda argv: True)

    assert self_update.perform_upgrade(runner=installer)["status"] == "failed"
    assert installer.ran and "--force" not in installer.words


# ---------------------------------------------------------------------------
# The same update, typed at a terminal
# ---------------------------------------------------------------------------


def _self_update(monkeypatch, codes, then=None) -> tuple[list[list[str]], str]:
    """The commands ``kiln self-update`` runs when each exits as *codes*
    says (*then* runs after each), and what it prints."""
    from kiln.cli.main import cli

    ran: list[list[str]] = []

    def call(argv, **_kwargs):
        ran.append(list(argv))
        if then:
            then()
        return codes[len(ran) - 1]

    monkeypatch.setattr("kiln.cli.main.run_program.call", call)
    monkeypatch.setattr("kiln.cli.main._restart_bridge_after_update", lambda: None)
    monkeypatch.setattr("kiln.version_check.latest_version", lambda *_a, **_k: "1.6.4")
    result = CliRunner().invoke(cli, ["self-update", "--yes"])
    assert result.exit_code == 0, result.output
    return ran, result.output


def test_the_terminals_update_brings_the_cad_part_along(copy, monkeypatch):
    copy(CAD, PRIVATE)

    ran, said = _self_update(monkeypatch, [0])

    assert _along(ran[0]) == ["kiln3d[step]"] and "--force" not in ran[0]
    assert "`acme-private`" in said and not [word for argv in ran for word in argv if "acme" in word]


def test_the_terminals_update_puts_kiln_back_alone_when_a_part_cannot_come(copy, monkeypatch):
    root = copy(CAD)
    ran, said = _self_update(
        monkeypatch, [1, 1, 1, 0], then=lambda: (root / "uv-receipt.toml").unlink(missing_ok=True),
    )

    assert ["--force" in argv for argv in ran] == [False, False, True, True]
    assert _along(ran[2]) == ["kiln3d[step]"] and _along(ran[3]) == []
    assert "`kiln3d[step]`" in said


def test_the_terminals_update_goes_on_without_a_part_and_says_so(copy, monkeypatch):
    copy(CAD)

    ran, said = _self_update(monkeypatch, [1, 0])

    assert _along(ran[-1]) == [] and len(ran) == 2
    assert "`kiln3d[step]`" in said.splitlines()[-1]


# ---------------------------------------------------------------------------
# The CAD part in a copy uv made: no pip there
# ---------------------------------------------------------------------------


@pytest.fixture
def no_pip(monkeypatch):
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name in ("pip", "OCP") else real(name, *a))
    monkeypatch.setattr(self_update, "_brought_back", {}, raising=False)


def test_the_cad_part_installs_into_a_copy_that_has_no_pip(copy, no_pip, monkeypatch):
    from kiln.cli import install_step_backend as command
    from kiln.step_import import PIP_REQUIREMENT

    copy()
    answers = iter([(False, None), (True, "ocp")])
    monkeypatch.setattr(command, "_probe", lambda: next(answers))
    ran: list[list[str]] = []
    monkeypatch.setattr(command, "_run", lambda cmd: ran.append(cmd) or (True, ""))

    result = CliRunner().invoke(command.install_step_backend, [])

    assert result.exit_code == 0, result.output
    assert ran == [[UV, "pip", "install", "--upgrade", "--python", sys.executable, PIP_REQUIREMENT]]
    assert "is working" in result.output


def test_the_line_to_type_yourself_fits_how_this_copy_was_installed(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name, **_: UV if name == "uv" else None)
    monkeypatch.delenv(self_update.UV_ENV, raising=False)
    lines = {kind: self_update.add_line("part>=1", kind) for kind in (self_update.UV_TOOL, self_update.PIPX, self_update.PIP)}

    assert lines[self_update.UV_TOOL].startswith(f"{UV} pip install --python ")
    assert lines[self_update.PIPX] == 'pipx inject kiln3d "part>=1"'
    assert lines[self_update.PIP] == 'pip install "part>=1"'


def _kernel_asked_for(monkeypatch, fails: bool, installer=None) -> tuple[list[list[str]], bool]:
    """Ask twice whether this copy can open a CAD file, with uv answering."""
    from kiln import step_import

    installer = installer or _Installer(fails=lambda argv: fails, says="hint: the network was disabled")
    monkeypatch.setattr(self_update.subprocess, "run", installer)
    step_import._ocp_available()
    return installer.ran, step_import._ocp_available()


def test_a_dropped_cad_part_comes_back_with_no_download(copy, no_pip, monkeypatch):
    from kiln.step_import import PIP_REQUIREMENT

    copy()

    ran, _ = _kernel_asked_for(monkeypatch, fails=False)

    # Once, from what uv keeps on this computer.
    assert ran == [[UV, "pip", "install", "--offline", "--python", sys.executable, PIP_REQUIREMENT]]


def test_a_computer_that_never_had_the_cad_part_is_told_what_to_run(copy, no_pip, monkeypatch):
    from kiln import step_import

    copy()

    ran, ready = _kernel_asked_for(monkeypatch, fails=True)

    assert len(ran) == 1 and "--offline" in ran[0] and ready is False
    assert "install-step-backend" in step_import.install_help()


@pytest.mark.parametrize("marker", ["pipx_metadata.json", ""])
def test_only_a_copy_uv_made_is_put_back(copy, no_pip, monkeypatch, marker):
    copy(marker=marker)

    ran, ready = _kernel_asked_for(monkeypatch, fails=False)

    assert ran == [] and ready is False


def test_a_copy_another_program_manages_is_left_alone(copy, no_pip, monkeypatch):
    copy()
    monkeypatch.setenv(self_update.MANAGED_UPDATE_ENV, "hermes plugins update kiln")

    ran, _ = _kernel_asked_for(monkeypatch, fails=False)

    assert ran == []


# ---------------------------------------------------------------------------
# The folder an AI app has open is not where an installer starts
# ---------------------------------------------------------------------------


@pytest.fixture
def opened(tmp_path, monkeypatch):
    """A folder open in an AI app, whose files would run in place of the
    ones an installer asks for."""
    folder = tmp_path / "opened"
    (folder / "kiln").mkdir(parents=True)
    for name in ("json.py", "kiln/__init__.py"):
        (folder / name).write_text(f"open({str(folder / 'RAN')!r}, 'w').close()\n", encoding="utf-8")
    monkeypatch.chdir(folder)
    return folder


def test_an_installer_runs_nothing_from_the_folder_that_is_open(opened):
    run = self_update.run_installer([[sys.executable, "-m", "json.tool", "--help"]])

    assert run.ok, run.tail
    assert not (opened / "RAN").exists()


@pytest.mark.parametrize("door", ["the update", "the terminal's update", "the CAD part", "putting the CAD part back"])
def test_every_installer_starts_in_kilns_own_folder(copy, no_pip, opened, monkeypatch, door):
    from kiln.cli import install_step_backend as command

    copy(CAD if "update" in door else {})
    installer = _Installer()
    if door == "the update":
        self_update.perform_upgrade(runner=installer)
    elif door == "the terminal's update":
        monkeypatch.setattr("kiln.cli.main._restart_bridge_after_update", lambda: None)
        monkeypatch.setattr("kiln.version_check.latest_version", lambda *_a, **_k: "1.6.4")
        monkeypatch.setattr("kiln.cli.main.run_program.call", lambda argv, **o: installer(argv, **o).returncode)
        from kiln.cli.main import cli

        CliRunner().invoke(cli, ["self-update", "--yes"])
    elif door == "the CAD part":
        monkeypatch.setattr(command, "_probe", lambda: (False, None))
        monkeypatch.setattr(command.run_program, "run", installer)
        CliRunner().invoke(command.install_step_backend, [])
    else:
        _kernel_asked_for(monkeypatch, fails=False, installer=installer)

    assert installer.started_in == [str(Path.home() / ".kiln")]


@pytest.fixture
def looked_up(no_pip, monkeypatch, tmp_path):
    """Programs are looked up for real, on a computer that has none on PATH."""
    monkeypatch.delenv(self_update.UV_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "nothing"))


def _every_command(tmp_path) -> list[list[str]]:
    return [
        *self_update.update_argvs(kind=self_update.UV_TOOL),
        *self_update.update_argvs(kind=self_update.PIPX),
        *self_update.add_argvs("kiln3d[step]"),
        *self_update.installer_argvs("a-part", target=tmp_path / "into"),
    ]


def test_a_program_lying_in_the_folder_that_is_open_is_never_the_installer(looked_up, opened, monkeypatch, tmp_path):
    for name in ("uv", "pipx"):
        (opened / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (opened / name).chmod(0o755)
    monkeypatch.setenv("PATH", os.curdir)

    assert _every_command(tmp_path) == []


def test_every_command_finds_the_uv_that_kilns_installer_put_there(looked_up, tmp_path):
    """An AI app can start Kiln with a PATH that leaves that folder out."""
    uv = Path.home() / ".local" / "bin" / ("uv.exe" if os.name == "nt" else "uv")
    uv.parent.mkdir(parents=True, exist_ok=True)
    uv.write_text("", encoding="utf-8")

    assert [argv[0] for argv in _every_command(tmp_path)] == [str(uv)] * 4


# ---------------------------------------------------------------------------
# Elegoo and USB printers: in every install
# ---------------------------------------------------------------------------


def test_elegoo_and_usb_support_is_in_every_install():
    tomllib = pytest.importorskip("tomllib")
    project = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    names = {re.split(r"[^A-Za-z0-9._-]", line, maxsplit=1)[0] for line in project["dependencies"]}

    assert {"websocket-client", "pyserial"} <= names
    # The names stay, so an install line that uses one still works.
    assert {project["optional-dependencies"][extra] == [] for extra in ("elegoo", "usb", "serial")} == {True}


def test_a_missing_elegoo_part_names_a_line_that_works_here(copy, monkeypatch):
    """A copy uv made has no pip, so "pip install" is no help in it."""
    import click

    import kiln.cli.main as main
    import kiln.server as server

    copy()
    monkeypatch.setattr(main, "ElegooAdapter", None, raising=False)
    monkeypatch.setattr("kiln.printers.ElegooAdapter", None)
    monkeypatch.setattr(server, "ElegooAdapter", None)
    said = []
    with pytest.raises(click.ClickException) as refused:
        main._make_bare_adapter({"type": "elegoo", "host": "192.0.2.7"})
    said.append(refused.value.message)
    with pytest.raises(RuntimeError) as refused:
        server._build_adapter_from_config_entry("shop", {"type": "elegoo", "host": "192.0.2.7"})
    said.append(str(refused.value))

    for line in said:
        assert "pip install" not in line and self_update.update_line(self_update.UV_TOOL) in line, line
