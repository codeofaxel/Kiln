"""A real program reads a stand-in printer camera; nothing in the reading is stood in for.

The camera signs its own certificate, as a printer's does, so a program that
will not take one is caught here.  Two programs are tried: the one this
computer has, when it has one, and the add-on exactly as Kiln adds it for a
person, downloaded by Kiln's own installer.  The download runs only where
``KILN_TEST_REAL_CAMERA_ADDON=1`` is set; the ``camera-addon`` job in
``.github/workflows/ci.yml`` sets it on macOS, Windows and Linux, so a release
of the add-on that Kiln cannot read a camera with never reaches a person.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from kiln import camera_addon
from kiln.printers import bambu as bambu_mod
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import CAMERA_PROGRAM_REFUSED, CameraStreamError
from tests._camera_addon_fakes import bare_computer, forget_package
from tests._fake_stream_camera import FakeStreamCamera

_REAL_ADDON = os.environ.get("KILN_TEST_REAL_CAMERA_ADDON") == "1"
_PROGRAM = shutil.which("ffmpeg")

needs_a_program = pytest.mark.skipif(_PROGRAM is None, reason="this computer has no camera program of its own")
needs_the_download = pytest.mark.skipif(not _REAL_ADDON, reason="the real add-on is downloaded only in the camera-addon job")


@pytest.fixture
def camera(monkeypatch):
    with FakeStreamCamera() as running:
        monkeypatch.setattr(bambu_mod, "_RTSPS_PORT", running.port)
        yield running


def _printer(code: str = "12345678") -> BambuAdapter:
    return BambuAdapter(
        host="127.0.0.1", access_code=code, serial="ZZZ00A000000001", timeout=1, printer_model="bambu_x1c",
    )


@needs_a_program
def test_the_computers_own_program_reads_a_camera_that_signs_its_own_certificate(camera, monkeypatch):
    monkeypatch.setattr(bambu_mod, "_find_ffmpeg", lambda: _PROGRAM)
    assert _printer().get_snapshot()[:3] == b"\xff\xd8\xff"
    assert "PLAY" in camera.seen


@needs_a_program
def test_a_program_that_turns_the_certificate_away_is_named_not_the_printer(camera, monkeypatch):
    if not camera_addon.stream_options(_PROGRAM):
        pytest.skip("this computer's program never checks a camera's certificate")
    monkeypatch.setattr(bambu_mod, "_find_ffmpeg", lambda: _PROGRAM)
    monkeypatch.setattr(camera_addon, "stream_options", lambda _program: ["-tls_verify", "1"])
    with pytest.raises(CameraStreamError) as caught:
        _printer().get_snapshot()
    assert caught.value.code == CAMERA_PROGRAM_REFUSED
    assert "Nothing is wrong with the camera" in str(caught.value)
    assert set(camera.seen) == {"turned away"}


@needs_a_program
def test_the_programs_own_words_are_kept_for_the_agent_with_no_login_in_them(camera, monkeypatch):
    monkeypatch.setattr(bambu_mod, "_find_ffmpeg", lambda: _PROGRAM)
    with pytest.raises(CameraStreamError) as caught:
        _printer("00000000").get_snapshot()
    assert "401" in caught.value.detail
    assert "00000000" not in caught.value.detail and "00000000" not in str(caught.value)


def test_the_download_is_made_on_every_system_kiln_runs_on():
    """The test below is skipped wherever its switch is off, so the job that turns it on is checked for."""
    workflow = Path(__file__).parents[2] / ".github" / "workflows" / "ci.yml"
    if not workflow.is_file():
        pytest.skip("not a checkout of the repository")
    job = workflow.read_text(encoding="utf-8").split("\n  camera-addon:\n", 1)[1].split("\n  test:\n", 1)[0]
    assert 'KILN_TEST_REAL_CAMERA_ADDON: "1"' in job
    assert Path(__file__).name in job and "test_installers_own_words.py" in job
    for system in ("ubuntu", "macos", "windows"):
        assert f"{system}-latest" in job


@needs_the_download
def test_the_add_on_kiln_downloads_reads_a_camera_that_signs_its_own_certificate(camera, monkeypatch, tmp_path):
    bare_computer(monkeypatch, tmp_path)
    try:
        added = camera_addon.install(confirm=True)
        assert added["status"] == "installed", added
        program = camera_addon.ffmpeg_path()
        assert program and Path(program).is_relative_to(camera_addon.addon_dir())
        assert _printer().get_snapshot()[:3] == b"\xff\xd8\xff"
        assert "PLAY" in camera.seen
    finally:
        forget_package()
