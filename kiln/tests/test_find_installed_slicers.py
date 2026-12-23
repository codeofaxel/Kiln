"""Kiln finds a slicer where each maker's installer puts it, and can run it.

A slicer installed the usual way on Linux (from Flathub, or as an AppImage)
or on Windows (under Program Files) is not on the command path.  Kiln looks
where each installer puts it, through one list every door reads, and starts
a Flatpak or an AppImage so it can run and read the files Kiln hands it.
With none installed, the person is told how to get one in plain sentences
for their kind of computer, once.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from kiln import run_program
from kiln import slicer as sl
from kiln.slicer import SlicerNotFoundError, find_slicer


def _program(path, text: str = "#!/bin/sh\nexit 0\n", *, runnable: bool = True):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755 if runnable else 0o644)
    return path


@pytest.fixture
def linux(monkeypatch, tmp_path):
    """A Linux computer with no slicer on the command path, whose Flatpak and
    AppImage folders are in *tmp_path*."""
    monkeypatch.setattr(sl.shutil, "which", lambda _name, **_kw: None)
    monkeypatch.setattr(sl, "_MACOS_PATHS", [])
    monkeypatch.delenv("KILN_SLICER_PATH", raising=False)
    monkeypatch.setattr(sl, "_get_version", lambda _path: None)
    monkeypatch.setattr(sl, "_on", lambda platform: platform == "linux", raising=False)
    monkeypatch.setattr(
        sl, "_FLATPAK_LAUNCHER_DIRS", (str(tmp_path / "user-flatpak"), str(tmp_path / "flatpak")), raising=False,
    )
    monkeypatch.setattr(sl, "_APPIMAGE_DIRS", (str(tmp_path / "Applications"), str(tmp_path / "bin")), raising=False)
    monkeypatch.setattr(sl, "_APPIMAGE_PARENT_DIRS", (str(tmp_path / "Applications"),), raising=False)
    return tmp_path


def test_prusaslicer_from_flathub_is_found(linux):
    launcher = _program(linux / "flatpak" / "com.prusa3d.PrusaSlicer")
    info = find_slicer()
    assert info.path == str(launcher)
    assert info.name == "prusaslicer"


@pytest.mark.parametrize("app_id", ["com.orcaslicer.OrcaSlicer", "io.github.softfever.OrcaSlicer"])
def test_orcaslicer_from_flathub_is_found_under_either_id(linux, app_id):
    _program(linux / "user-flatpak" / app_id)
    assert find_slicer().name == "orcaslicer"


def test_the_newest_appimage_is_found(linux):
    older = _program(linux / "bin" / "OrcaSlicer_Linux_V2.2.0.AppImage")
    newer = _program(linux / "Applications" / "OrcaSlicer" / "OrcaSlicer_Linux_AppImage_Ubuntu2404_V2.3.1.AppImage")
    os.utime(older, (1_000_000, 1_000_000))
    info = find_slicer()
    assert info.path == str(newer)
    assert info.name == "orcaslicer"


def test_an_appimage_not_allowed_to_run_is_named_and_left_to_the_person(linux):
    """Kiln names it and leaves allowing it to the person: no command an
    agent reading the reply could run on a file Kiln did not install."""
    waiting = _program(linux / "Applications" / "Bambu_Studio_linux_ubuntu_v02.04.AppImage", runnable=False)
    with pytest.raises(SlicerNotFoundError) as caught:
        find_slicer()
    said = str(caught.value)
    assert str(waiting) in said
    assert "allow it to run" in said
    assert "chmod" not in said


def test_a_download_nobody_installed_is_never_started(monkeypatch, tmp_path):
    """Kiln starts what it finds to read its version, so it looks only where
    a slicer is installed: a file in Downloads or on the Desktop is passed
    over however it is named."""
    monkeypatch.setattr(sl.shutil, "which", lambda _name, **_kw: None)
    monkeypatch.setattr(sl, "_MACOS_PATHS", [])
    monkeypatch.delenv("KILN_SLICER_PATH", raising=False)
    monkeypatch.setattr(sl, "_on", lambda platform: platform == "linux", raising=False)
    monkeypatch.setattr(sl, "_FLATPAK_LAUNCHER_DIRS", (), raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    for folder in ("Downloads", "Desktop"):
        _program(tmp_path / folder / "OrcaSlicer_Linux_V2.3.1.AppImage")
    assert not [path for path in sl.installed_slicer_paths() if path.startswith(str(tmp_path))]


def test_a_file_someone_else_could_change_is_passed_over(linux):
    shared = _program(linux / "Applications" / "OrcaSlicer_Linux_V2.3.1.AppImage")
    shared.chmod(0o777)
    with pytest.raises(SlicerNotFoundError):
        find_slicer()


def test_with_no_slicer_the_advice_is_for_this_computer_only(linux):
    with pytest.raises(SlicerNotFoundError) as caught:
        find_slicer()
    said = str(caught.value)
    assert "flatpak install flathub com.prusa3d.PrusaSlicer" in said
    assert "\n" not in said
    assert "brew" not in said and "Windows" not in said
    assert "KILN_SLICER_PATH" in said


@pytest.mark.parametrize(("platform", "words"), [("darwin", "brew install --cask prusaslicer"), ("win32", "installer")])
def test_each_kind_of_computer_gets_its_own_advice(platform, words):
    advice = sl.install_advice(platform)
    assert words in advice
    assert "\n" not in advice and "flatpak" not in advice


def test_the_named_slicer_comes_first_then_the_command_path(linux, monkeypatch):
    _program(linux / "flatpak" / "com.prusa3d.PrusaSlicer")
    named = _program(linux / "mine" / "my-slicer")
    monkeypatch.setenv("KILN_SLICER_PATH", str(named))
    assert find_slicer().path == str(named)
    monkeypatch.setattr(sl.shutil, "which", lambda name, **_kw: "/usr/bin/prusa-slicer" if name == "prusa-slicer" else None)
    assert find_slicer().path == str(named)
    monkeypatch.delenv("KILN_SLICER_PATH")
    assert find_slicer().path == "/usr/bin/prusa-slicer"


def test_a_windows_install_under_program_files_is_found(monkeypatch, tmp_path):
    monkeypatch.setattr(sl.shutil, "which", lambda _name, **_kw: None)
    monkeypatch.setattr(sl, "_MACOS_PATHS", [])
    monkeypatch.delenv("KILN_SLICER_PATH", raising=False)
    monkeypatch.setattr(sl, "_get_version", lambda _path: None)
    monkeypatch.setattr(sl, "_on", lambda platform: platform == "win32", raising=False)
    for variable in ("ProgramW6432", "ProgramFiles(x86)", "LOCALAPPDATA"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Program Files"))
    console = _program(tmp_path / "Program Files" / "Prusa3D" / "PrusaSlicer" / "prusa-slicer-console.exe")
    info = find_slicer()
    assert info.path == str(console)
    assert info.name == "prusa-slicer"


def test_every_door_that_looks_for_a_slicer_reads_the_one_list(linux, monkeypatch):
    """The maker's-slicer door kept its own copy of the search, so it could
    not see a slicer the main search found."""
    from kiln import maker_slicer

    _program(linux / "flatpak" / "com.prusa3d.PrusaSlicer")
    orca = _program(linux / "flatpak" / "com.orcaslicer.OrcaSlicer")
    assert maker_slicer._find("prusaslicer") is not None
    monkeypatch.setattr(sl, "_get_version", lambda path: "OrcaSlicer 2.3.1" if path == str(orca) else "PrusaSlicer-2.9.2")
    assert sl._find_bambu_dialect_slicer().path == str(orca)


def test_the_door_says_the_advice_once(monkeypatch, tmp_path):
    """The reply a person reads carries the not-found sentence once, with no
    second install line added after it."""
    from kiln.server import reslice_with_overrides

    stl = tmp_path / "model.stl"
    stl.write_bytes(b"solid t\nendsolid t\n")
    monkeypatch.setattr("kiln.server._check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr("kiln.server._map_printer_hint_to_profile_id", lambda *_a, **_k: None)
    sentence = "No slicer is installed where Kiln can find it. Install PrusaSlicer."

    def missing(*_a, **_k):
        raise SlicerNotFoundError(sentence)

    monkeypatch.setattr("kiln.slicer.slice_file", missing)
    message = reslice_with_overrides(input_path=str(stl))["error"]["message"]
    assert message.count("Install") == 1, message
    assert ".." not in message


# --- the runner starts a packaged program so it can run here ---


@pytest.fixture
def on_linux(monkeypatch):
    monkeypatch.setattr(run_program, "_on_linux", lambda: True, raising=False)


def _launcher(tmp_path, app_id="com.prusa3d.PrusaSlicer"):
    return _program(
        tmp_path / "flatpak" / "exports" / "bin" / app_id,
        "#!/bin/sh\nexec /usr/bin/flatpak run --branch=stable --arch=aarch64 --command=prusa-slicer "
        f'--file-forwarding {app_id} @@ "$@"\n',
    )


def test_a_flatpak_app_runs_with_the_folders_its_files_are_in_shared(on_linux, tmp_path):
    launcher = _launcher(tmp_path)
    model = tmp_path / "work" / "model.stl"
    model.parent.mkdir()
    model.write_text("solid\n")
    (tmp_path / "out").mkdir()
    args = [str(launcher), "--export-gcode", str(model), "--output", str(tmp_path / "out" / "x.gcode")]
    launched, _ = run_program._packaged(args, {})
    assert launched[:5] == ["flatpak", "run", "--branch=stable", "--arch=aarch64", "--command=prusa-slicer"]
    assert f"--filesystem={tmp_path / 'work'}" in launched
    assert f"--filesystem={tmp_path / 'out'}" in launched
    assert "--file-forwarding" not in launched
    assert launched[launched.index("com.prusa3d.PrusaSlicer") + 1:] == args[1:]


def test_paths_flatpak_keeps_for_itself_are_never_shared(on_linux, tmp_path):
    launched, _ = run_program._packaged([str(_launcher(tmp_path)), "--load", "/usr/share/kiln/profile.ini", "/"], {})
    assert not [word for word in launched if word.startswith("--filesystem=/usr") or word == "--filesystem=/"]


def test_an_appimage_without_fuse_unpacks_itself(on_linux, monkeypatch, tmp_path):
    image = str(_program(tmp_path / "OrcaSlicer.AppImage"))
    monkeypatch.setattr(run_program, "_fuse_ready", lambda: False, raising=False)
    _, given = run_program._packaged([image, "--help"], {"env": {"HOME": "/home/x"}})
    assert given["env"] == {"HOME": "/home/x", "APPIMAGE_EXTRACT_AND_RUN": "1"}
    monkeypatch.setattr(run_program, "_fuse_ready", lambda: True, raising=False)
    assert run_program._packaged([image, "--help"], {})[1] == {}


def test_every_other_program_and_platform_starts_as_given(monkeypatch, tmp_path):
    args = [str(_launcher(tmp_path)), "--version"]
    monkeypatch.setattr(run_program, "_on_linux", lambda: False, raising=False)
    assert run_program._packaged(args, {}) == (args, {})
    monkeypatch.setattr(run_program, "_on_linux", lambda: True, raising=False)
    assert run_program._packaged(["/usr/bin/prusa-slicer", "--version"], {}) == (["/usr/bin/prusa-slicer", "--version"], {})


def test_the_result_names_the_command_as_the_caller_gave_it(on_linux, monkeypatch, tmp_path):
    seen: dict = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(run_program, "_avoids_fork", lambda: False)
    monkeypatch.setattr(run_program.subprocess, "run", fake_run)
    args = [str(_launcher(tmp_path)), "--version"]
    result = run_program.run(args, capture_output=True, text=True)
    assert seen["argv"][:2] == ["flatpak", "run"]
    assert result.args == args


def test_the_version_is_read_past_a_launcher_s_own_lines(monkeypatch):
    """Flathub's PrusaSlicer launcher prints a rule of dashes and a start
    message before PrusaSlicer's own banner; the version is the banner."""
    printed = (
        "-" * 74 + "\nMessage: 22:06:46: Starting PrusaSlicer flatpak with entrypoint script\n" + "-" * 74
        + "\nPrusaSlicer-2.9.8+flathub.org based on Slic3r (with GUI support)\nhttps://github.com/prusa3d/PrusaSlicer\n"
    )
    monkeypatch.setattr(sl, "_app_bundle_version", lambda _path: None)
    monkeypatch.setattr(
        sl.run_program, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, printed, ""),
    )
    assert sl._get_version("/var/lib/flatpak/exports/bin/com.prusa3d.PrusaSlicer") == (
        "PrusaSlicer-2.9.8+flathub.org based on Slic3r (with GUI support)"
    )
    monkeypatch.setattr(sl.run_program, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "OrcaSlicer 2.3.1\n", ""))
    assert sl._get_version("/opt/orca/OrcaSlicer.AppImage") == "OrcaSlicer 2.3.1"
