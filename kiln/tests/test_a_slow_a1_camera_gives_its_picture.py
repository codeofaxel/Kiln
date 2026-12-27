"""An A1 or P1 camera that is slow to send its first picture still gives it.

Covered through ``get_snapshot`` against a stand-in camera that speaks the
printer's own protocol: how long each kind of printer is waited on, and that
a camera the LAN Only Liveview switch does not gate never sends the person to
that switch.
"""

from __future__ import annotations

from unittest import mock

import pytest

from kiln.printers import bambu as bambu_mod
from kiln.printers.bambu import BambuAdapter
from kiln.printers.base import STREAM_FIRST_FRAME_WAIT, CameraStreamError
from tests._fake_bambu_camera import FakeBambuCamera

#: Longer than the wait a still used to be given, in seconds.
SLOW = 5.6
SWITCH = "LAN Only Liveview"


def _printer(server: FakeBambuCamera, model: str | None = "bambu_a1") -> BambuAdapter:
    return BambuAdapter(
        host="127.0.0.1", access_code=server.access_code, serial="ZZZ00A000000001", timeout=2, printer_model=model,
    )


def _snapshot(server: FakeBambuCamera, model: str | None = "bambu_a1") -> bytes | None:
    with mock.patch.object(bambu_mod, "_CAMERA_PORT", server.port):
        return _printer(server, model).get_snapshot()


def test_a_first_picture_that_takes_over_five_seconds_arrives():
    with FakeBambuCamera(first_after=SLOW) as server:
        assert _snapshot(server) == server.frames[0]
        assert server.connections == 1


def test_only_the_wait_for_a_picture_is_longer_not_the_wait_for_a_printer_that_is_off():
    with FakeBambuCamera() as server:
        waits: list[tuple[float, float]] = []
        real = bambu_mod.BambuPort6000Source.frames

        def frames(self, stop):
            waits.append((self._timeout, self._first_picture))
            return real(self, stop)

        with mock.patch.object(bambu_mod.BambuPort6000Source, "frames", frames):
            _snapshot(server)
            with mock.patch.object(BambuAdapter, "_capture_rtsps_frame", return_value=b"never needed"):
                _snapshot(server, model=None)
    # A model Kiln cannot place is still tried the other way after five seconds.
    assert waits == [(5.0, STREAM_FIRST_FRAME_WAIT), (5.0, 5.0)]


@pytest.mark.parametrize("model", ["bambu_a1", "bambu_a1_mini", "bambu_a2l", "bambu_p1p", "bambu_p1s"])
def test_no_picture_never_sends_the_person_to_a_switch_that_does_nothing_here(model, monkeypatch):
    monkeypatch.setattr(bambu_mod, "STREAM_FIRST_FRAME_WAIT", 0.3, raising=False)
    with FakeBambuCamera(first_after=30) as silent, pytest.raises(CameraStreamError) as no_picture:
        _snapshot(silent, model)
    with FakeBambuCamera(video_enabled=False) as busy, pytest.raises(CameraStreamError) as no_connection:
        _snapshot(busy, model)
    assert str(no_picture.value) == (
        "The printer's camera connected but sent no picture in time. "
        "Close any other app that is showing this camera, then try again in a minute."
    )
    assert str(no_connection.value) == (
        "The printer's camera answered but wouldn't finish connecting. "
        "Close any other app that is showing this camera, then try again in a minute."
    )


def test_a_camera_the_switch_does_gate_still_names_it():
    with FakeBambuCamera(video_enabled=False) as server, mock.patch.object(bambu_mod, "_RTSPS_PORT", server.port):
        said = _printer(server, "bambu_x1c")._own_camera_handshake().detail
    assert SWITCH in said
