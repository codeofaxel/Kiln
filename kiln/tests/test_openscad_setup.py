"""The one OpenSCAD finder every door uses, and Kiln setting up its own copy.

The cases are the setups people really have: an old Intel-only OpenSCAD first
on PATH with a current one elsewhere, only the old one, a copy the person
named, a copy that crashes, and nothing at all.  Programs are stand-in files
carrying real Mac program headers; versions are stood in per path.
"""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from unittest import mock

import pytest

import kiln.openscad_setup as setup
from kiln.openscad_setup import OpenSCADNotFound, SetUpResult, ensure_openscad, find_openscad

_ARM64 = 0x0100000C
_X86_64 = 0x01000007


def _program(path: Path, *cpus: int) -> str:
    """A stand-in Mac program built for *cpus* (one: a thin file; more: Universal)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if len(cpus) == 1:
        head = (0xFEEDFACF).to_bytes(4, "little") + cpus[0].to_bytes(4, "little")
    else:
        head = (0xCAFEBABE).to_bytes(4, "big") + len(cpus).to_bytes(4, "big")
        for cpu in cpus:
            head += cpu.to_bytes(4, "big") + bytes(16)
    path.write_bytes(head + bytes(64))
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def mac(monkeypatch):
    """An Apple silicon Mac whose OpenSCAD copies say the versions in ``versions``."""
    versions: dict[str, str] = {}
    monkeypatch.setattr("kiln.emboss_generator._openscad_version_cache", None)
    monkeypatch.setattr(setup, "on_apple_silicon", lambda: True)
    monkeypatch.setattr("kiln.emboss_generator._detect_openscad_version",
                        lambda path: versions.get(path, ""))
    return versions


@pytest.fixture
def old_intel(tmp_path, mac):
    path = _program(tmp_path / "old" / "openscad", _X86_64)
    mac[path] = "2021.01"
    return path


@pytest.fixture
def current_universal(tmp_path, mac):
    path = _program(tmp_path / "new" / "OpenSCAD.app" / "Contents" / "MacOS" / "OpenSCAD", _X86_64, _ARM64)
    mac[path] = "2026.10.11"
    return path


# ---------------------------------------------------------------------------
# Choosing a copy
# ---------------------------------------------------------------------------


def test_mixed_install_prefers_the_current_apple_silicon_copy(old_intel, current_universal):
    """An old Intel-only copy first on PATH never shadows a good one elsewhere."""
    with mock.patch.object(setup, "_candidates", return_value=[old_intel, current_universal]):
        copy = find_openscad()
    assert copy.path == current_universal
    assert copy.apple_silicon_ready is True and copy.will_do
    assert any(path == old_intel for path, _why in copy.others)


def test_an_old_apple_silicon_copy_first_on_path_does_not_shadow_a_current_one(tmp_path, mac, current_universal):
    old_native = _program(tmp_path / "older" / "openscad", _ARM64)
    mac[old_native] = "2023.05.01"
    with mock.patch.object(setup, "_candidates", return_value=[old_native, current_universal]):
        assert find_openscad().path == current_universal


def test_old_intel_copy_alone_is_used_but_flagged(old_intel):
    with mock.patch.object(setup, "_candidates", return_value=[old_intel]):
        copy = find_openscad()
    assert copy.path == old_intel
    assert copy.needs_rosetta and copy.outdated and not copy.will_do
    assert "Rosetta" in copy.problem()


def test_reads_mac_program_headers():
    assert setup._cpu_types(os.devnull) is None
    assert setup._cpu_types("/nowhere/at/all") is None


def test_a_program_that_wont_run_and_needs_rosetta_says_so(old_intel):
    with mock.patch.object(setup, "_candidates", return_value=[old_intel]), \
         mock.patch("kiln.emboss_generator._probe_openscad_runs", return_value=(False, "Bad CPU type in executable")), \
         pytest.raises(OpenSCADNotFound) as raised:
        find_openscad()
    assert "Intel" in raised.value.tried[0][1]


def test_explicit_path_is_strict(tmp_path):
    with pytest.raises(OpenSCADNotFound) as raised:
        find_openscad(str(tmp_path / "missing"))
    assert raised.value.named and raised.value.why == "missing"


# ---------------------------------------------------------------------------
# Setting up Kiln's own copy
# ---------------------------------------------------------------------------


def _kilns_copy_appears(app: Path, mac: dict[str, str]):
    """A stand-in set-up: Kiln's own copy appears, current and Universal."""

    def _set_up(*, reason: str = "", force: bool = False) -> SetUpResult:
        program = _program(app / "Contents" / "MacOS" / "OpenSCAD", _X86_64, _ARM64)
        mac[program] = setup.PINNED_VERSION
        return SetUpResult(True, "set up", program)

    return _set_up


def test_old_copy_only_sets_up_kilns_own_and_uses_it(tmp_path, monkeypatch, old_intel, mac):
    app = tmp_path / "home" / "tools" / "OpenSCAD.app"
    monkeypatch.setattr(setup, "kilns_copy_app", lambda: app)
    places = lambda: [old_intel, str(app / "Contents" / "MacOS" / "OpenSCAD")]  # noqa: E731
    with mock.patch.object(setup, "_candidates", side_effect=places), \
         mock.patch.object(setup, "auto_install_allowed", return_value=True), \
         mock.patch.object(setup, "set_up_kilns_copy", side_effect=_kilns_copy_appears(app, mac)) as set_up:
        copy = ensure_openscad()
    set_up.assert_called_once()
    assert "Rosetta" in set_up.call_args.kwargs["reason"]
    assert copy.kilns_own and copy.will_do


def test_an_intel_only_copy_is_never_started_when_kiln_can_set_up_its_own(tmp_path, monkeypatch, old_intel, mac):
    """Starting an Intel-only program is what brings up macOS's Rosetta notice;
    when Kiln can set up a native copy instead, the Intel one is never started."""
    app = tmp_path / "home" / "tools" / "OpenSCAD.app"
    monkeypatch.setattr(setup, "kilns_copy_app", lambda: app)
    started: list[str] = []
    monkeypatch.setattr("kiln.emboss_generator._probe_openscad_runs",
                        lambda path: started.append(path) or (True, None))
    places = lambda: [old_intel, str(app / "Contents" / "MacOS" / "OpenSCAD")]  # noqa: E731
    with mock.patch.object(setup, "_candidates", side_effect=places), \
         mock.patch.object(setup, "auto_install_allowed", return_value=True), \
         mock.patch.object(setup, "set_up_kilns_copy", side_effect=_kilns_copy_appears(app, mac)):
        copy = ensure_openscad()
    assert copy.kilns_own
    assert old_intel not in started


def test_with_a_native_copy_present_an_intel_one_is_never_started(monkeypatch, old_intel, current_universal):
    started: list[str] = []
    monkeypatch.setattr("kiln.emboss_generator._probe_openscad_runs",
                        lambda path: started.append(path) or (True, None))
    with mock.patch.object(setup, "_candidates", return_value=[old_intel, current_universal]):
        assert find_openscad().path == current_universal
    assert started == [current_universal]


def test_nothing_installed_sets_up_kilns_own(tmp_path, monkeypatch, mac):
    app = tmp_path / "home" / "tools" / "OpenSCAD.app"
    monkeypatch.setattr(setup, "kilns_copy_app", lambda: app)
    places = lambda: ["/nowhere/openscad", str(app / "Contents" / "MacOS" / "OpenSCAD")]  # noqa: E731
    with mock.patch.object(setup, "_candidates", side_effect=places), \
         mock.patch.object(setup, "auto_install_allowed", return_value=True), \
         mock.patch.object(setup, "set_up_kilns_copy", side_effect=_kilns_copy_appears(app, mac)) as set_up:
        copy = ensure_openscad()
    set_up.assert_called_once()
    assert copy.kilns_own


def test_a_copy_the_person_named_is_never_replaced(old_intel, monkeypatch):
    monkeypatch.setenv("KILN_OPENSCAD_PATH", old_intel)
    with mock.patch.object(setup, "_candidates", return_value=[]), \
         mock.patch.object(setup, "auto_install_allowed", return_value=True), \
         mock.patch.object(setup, "set_up_kilns_copy") as set_up:
        copy = ensure_openscad()
    assert copy.path == old_intel and copy.named
    set_up.assert_not_called()


def test_a_copy_that_crashes_is_not_answered_with_a_download(current_universal):
    """A copy that is there but refused by the app that started Kiln (or that
    crashes) is not fixed by a second copy, so nothing is downloaded."""
    with mock.patch.object(setup, "_candidates", return_value=[current_universal]), \
         mock.patch("kiln.emboss_generator._probe_openscad_runs",
                    return_value=(False, "This Qt build requires the following features: neon")), \
         mock.patch.object(setup, "auto_install_allowed", return_value=True), \
         mock.patch.object(setup, "set_up_kilns_copy") as set_up, \
         pytest.raises(OpenSCADNotFound):
        ensure_openscad()
    set_up.assert_not_called()


def test_set_up_that_fails_falls_back_to_the_old_copy(old_intel):
    with mock.patch.object(setup, "_candidates", return_value=[old_intel]), \
         mock.patch.object(setup, "auto_install_allowed", return_value=True), \
         mock.patch.object(setup, "set_up_kilns_copy", return_value=SetUpResult(False, "offline")):
        copy = ensure_openscad()
    assert copy.path == old_intel


def test_looking_never_sets_anything_up(old_intel):
    with mock.patch.object(setup, "_candidates", return_value=[old_intel]), \
         mock.patch.object(setup, "auto_install_allowed", return_value=True), \
         mock.patch.object(setup, "set_up_kilns_copy") as set_up:
        find_openscad()
        from kiln.emboss_generator import get_openscad_version

        assert get_openscad_version() == "2021.01"
    set_up.assert_not_called()


def test_tests_never_download():
    assert os.environ.get(setup.AUTO_INSTALL_ENV) == "0"
    assert setup.auto_install_allowed() is False


# ---------------------------------------------------------------------------
# Every door uses the same copy
# ---------------------------------------------------------------------------


def test_every_door_picks_the_same_copy(old_intel, current_universal):
    from kiln.decoration_helpers import _resolve_openscad_binary
    from kiln.emboss_generator import _find_openscad as emboss_find
    from kiln.emboss_generator import get_openscad_version
    from kiln.generation.gemini import _find_openscad as gemini_find
    from kiln.generation.openscad import _find_openscad as make_find
    from kiln.model_visualizer import _find_openscad as preview_find

    with mock.patch.object(setup, "_candidates", return_value=[old_intel, current_universal]):
        picks = {
            "make": make_find(),
            "gemini": gemini_find(),
            "emboss": emboss_find(),
            "preview": preview_find(),
            "decoration preview": _resolve_openscad_binary(),
        }
        version = get_openscad_version()
    assert set(picks.values()) == {current_universal}, picks
    assert version == "2026.10.11"


def test_doctor_reports_the_copy_makes_use(old_intel, current_universal):
    from click.testing import CliRunner

    from kiln.cli.main import cli

    with mock.patch.object(setup, "_candidates", return_value=[old_intel, current_universal]):
        res = CliRunner().invoke(cli, ["doctor", "--json"])
    assert current_universal in res.output
    assert "Passed over" in res.output


# ---------------------------------------------------------------------------
# The set-up itself, with the download and the Mac's tools stood in
# ---------------------------------------------------------------------------


class _FakeMacTools:
    """Stands in curl, hdiutil, ditto and codesign; records every call."""

    def __init__(self, payload: bytes, team: str = setup.SIGNING_TEAM) -> None:
        self.payload = payload
        self.team = team
        self.calls: list[str] = []

    def __call__(self, cmd: list[str], *, timeout: int) -> str:
        self.calls.append(cmd[0])
        if cmd[0] == "curl":
            Path(cmd[cmd.index("-o") + 1]).write_bytes(self.payload)
        elif cmd[:2] == ["hdiutil", "attach"]:
            mount = Path(cmd[cmd.index("-mountpoint") + 1])
            _program(mount / "OpenSCAD.app" / "Contents" / "MacOS" / "OpenSCAD", _X86_64, _ARM64)
        elif cmd[0] == "ditto":
            shutil.copytree(cmd[1], cmd[2])
        elif cmd[:2] == ["codesign", "-dv"]:
            return f"Authority=Developer ID Application\nTeamIdentifier={self.team}\n"
        return ""


@pytest.fixture
def set_up_here(tmp_path, monkeypatch):
    app = tmp_path / "home" / "tools" / "OpenSCAD.app"
    monkeypatch.setattr(setup, "kilns_copy_app", lambda: app)
    monkeypatch.setattr(setup, "macos_supported", lambda: True)
    monkeypatch.setattr(setup.sys, "platform", "darwin")
    monkeypatch.setattr(setup, "_kilns_copy_is_current", lambda: False)
    return app


def test_set_up_places_a_checked_copy_and_says_so_once(set_up_here, monkeypatch):
    payload = b"openscad disk image"
    monkeypatch.setattr(setup, "PINNED_SHA256", hashlib.sha256(payload).hexdigest())
    tools = _FakeMacTools(payload)
    with mock.patch.object(setup, "_run", side_effect=tools):
        result = setup.set_up_kilns_copy(reason="this computer has no OpenSCAD that runs")
    assert result.ok
    assert (set_up_here / "Contents" / "MacOS" / "OpenSCAD").is_file()
    assert "codesign" in tools.calls
    reply: dict = {}
    setup.attach_set_up_note(reply)
    assert "one-time download" in reply["openscad_set_up"]["message"]
    setup.attach_set_up_note(reply := {})
    assert "openscad_set_up" not in reply


def test_set_up_refuses_a_download_that_fails_its_checksum(set_up_here):
    with mock.patch.object(setup, "_run", side_effect=_FakeMacTools(b"something else")):
        result = setup.set_up_kilns_copy()
    assert not result.ok and "checksum" in result.message
    assert not set_up_here.exists()


def test_set_up_refuses_a_copy_signed_by_someone_else(set_up_here, monkeypatch):
    payload = b"openscad disk image"
    monkeypatch.setattr(setup, "PINNED_SHA256", hashlib.sha256(payload).hexdigest())
    with mock.patch.object(setup, "_run", side_effect=_FakeMacTools(payload, team="SOMEONEELSE")):
        result = setup.set_up_kilns_copy()
    assert not result.ok and "signed" in result.message
    assert not set_up_here.exists()


def test_set_up_is_tried_once_per_process(set_up_here):
    tools = _FakeMacTools(b"bad")
    with mock.patch.object(setup, "_run", side_effect=tools):
        setup.set_up_kilns_copy()
        again = setup.set_up_kilns_copy()
    assert not again.ok
    assert tools.calls.count("curl") == 1


def test_set_up_is_mac_only(monkeypatch):
    monkeypatch.setattr(setup.sys, "platform", "linux")
    assert not setup.set_up_kilns_copy(force=True).ok
