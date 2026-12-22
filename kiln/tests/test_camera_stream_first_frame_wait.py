"""A camera stream that takes a few seconds to hand over its first frame still gives a picture.

The stand-in for the program that cuts the picture gives up when it is
allowed less time than the stream needs, as the real one does.  Covered: a
Bambu printer whose report names a stream camera, and a camera a person
registered by its stream address.
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from kiln.printers import base as base_mod
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import ExternalCamera, PrinterError, fetch_external_snapshot

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 300 + b"\xff\xd9"
#: Seconds a stream camera on a home network can need before its first frame.
FIRST_FRAME_SECONDS = 5.6


@pytest.fixture
def slow_stream(monkeypatch):
    """A stream whose first frame arrives after ``FIRST_FRAME_SECONDS``; returns the waits it was given."""
    waits: list[float] = []

    def run(argv, *, capture_output, timeout):
        waits.append(timeout)
        if timeout < FIRST_FRAME_SECONDS:
            raise subprocess.TimeoutExpired(argv, timeout)
        return SimpleNamespace(returncode=0, stdout=JPEG)

    monkeypatch.setattr(base_mod.run_program, "run", run)
    monkeypatch.setattr("kiln.camera_addon.ffmpeg_path", lambda: "cutter")
    return waits


def test_a_bambu_stream_camera_gives_its_picture(slow_stream):
    adapter = BambuAdapter(
        host="192.0.2.44", access_code="12345678", serial="ZZZ00A000000001", timeout=2, printer_model=None,
    )
    adapter._last_status["ipcam"] = {"rtsp_url": "rtsps://192.0.2.44:322/streaming/live/1"}
    assert adapter.get_snapshot() == JPEG
    assert len(slow_stream) == 1


def test_a_registered_stream_camera_gives_its_picture(slow_stream):
    camera = ExternalCamera(stream_url="rtsp://cam.local:554/live")
    assert fetch_external_snapshot(camera) == JPEG


def test_a_stream_that_never_hands_over_a_frame_is_still_given_up_on(monkeypatch):
    def run(argv, *, capture_output, timeout):
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(base_mod.run_program, "run", run)
    with pytest.raises(PrinterError) as failed:
        base_mod.capture_rtsp_frame("rtsp://cam.local:554/live", ffmpeg="cutter")
    assert "didn't send a picture in time" in str(failed.value)
    assert base_mod.STREAM_FIRST_FRAME_WAIT <= 30
