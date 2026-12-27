"""A picture from a printer camera that sends video the way a video call does.

The offer and answer shaping and the HTTP envelope are checked as text,
with no add-on present.  The add-on's receiver part is checked against an
installer that installs nothing real.  One end-to-end run, against a stand-in
camera on this computer, needs the receiver part installed and is skipped
without it.
"""

from __future__ import annotations

import asyncio
import base64
import importlib.machinery
import importlib.util
import io
import json
import sys
import threading
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import requests

from kiln import camera_addon, camera_receiver
from kiln.printers.base import CameraStreamError, PrinterError
from tests._camera_addon_fakes import PIP_PASSED_OVER, _Proc, bare_computer, forget_package

# An offer as the receiver's library writes one: two IPv6 addresses before the
# IPv4 one, three fingerprints, and the end-of-candidates line.
LIBRARY_OFFER = "\r\n".join(
    [
        "v=0",
        "o=- 4006658944 4006658944 IN IP4 0.0.0.0",
        "s=-",
        "t=0 0",
        "a=group:BUNDLE 0",
        "a=msid-semantic:WMS *",
        "m=video 64692 UDP/TLS/RTP/SAVPF 101",
        "c=IN IP6 2001:db8::1",
        "a=sendrecv",
        "a=mid:0",
        "a=rtcp-mux",
        "a=rtpmap:101 H264/90000",
        "a=rtcp-fb:101 nack pli",
        "a=fmtp:101 level-asymmetry-allowed=1;packetization-mode=1;profile-level-id=42e01f",
        "a=candidate:aa 1 udp 2130706431 2001:db8::1 64692 typ host",
        "a=candidate:bb 1 udp 2130706431 127.0.0.1 50001 typ host",
        "a=candidate:cc 1 udp 2130706431 192.0.2.10 64633 typ host",
        "a=candidate:dd 1 udp 2130706431 169.254.3.4 50002 typ host",
        "a=end-of-candidates",
        "a=ice-ufrag:BR5b",
        "a=ice-pwd:C8cTlmorod7Ta42izPVL6j",
        "a=fingerprint:sha-256 DE:15:54",
        "a=fingerprint:sha-384 E0:9F:91",
        "a=fingerprint:sha-512 CF:18:2F",
        "a=setup:actpass",
    ]
) + "\r\n"

# An answer with a second video format, the offered format repeated with extra parameters, and a TCP address
PRINTER_ANSWER = "\r\n".join(
    [
        "v=0",
        "o=- 1 1 IN IP4 0.0.0.0",
        "s=-",
        "t=0 0",
        "m=video 9 UDP/TLS/RTP/SAVPF 96 101",
        "c=IN IP4 0.0.0.0",
        "a=sendonly",
        "a=mid:0",
        "a=rtpmap:96 H264/90000",
        "a=fmtp:96 profile-level-id=42e01f",
        "a=rtpmap:101 H264/90000",
        "a=rtcp-fb:96 nack",
        "a=rtcp-fb:101 nack pli",
        "a=fmtp:101 packetization-mode=1;profile-level-id=42e01f",
        "a=fmtp:101 x-google-max-bitrate=2000;x-google-min-bitrate=500",
        "a=candidate:1 1 udp 2130706431 192.0.2.50 40000 typ host",
        "a=candidate:2 1 tcp 1518280447 192.0.2.50 9 typ host tcptype passive",
        "a=setup:passive",
    ]
) + "\r\n"


class TestTheOffer:
    def test_only_this_computers_ipv4_addresses_go_in_the_browsers_own_form(self) -> None:
        offer = camera_receiver.shape_offer(LIBRARY_OFFER)
        candidates = [line for line in offer.split("\r\n") if line.startswith("a=candidate:")]
        assert candidates == ["a=candidate:cc 1 udp 2130706431 192.0.2.10 64633 typ host generation 0 network-id 1"]

    def test_the_media_and_connection_lines_name_that_address(self) -> None:
        lines = camera_receiver.shape_offer(LIBRARY_OFFER).split("\r\n")
        assert "m=video 64633 UDP/TLS/RTP/SAVPF 101" in lines
        assert "c=IN IP4 192.0.2.10" in lines

    def test_one_fingerprint_no_end_of_candidates_and_the_trickle_option(self) -> None:
        lines = camera_receiver.shape_offer(LIBRARY_OFFER).split("\r\n")
        assert [line for line in lines if line.startswith("a=fingerprint:")] == ["a=fingerprint:sha-256 DE:15:54"]
        assert "a=end-of-candidates" not in lines
        assert lines.index("a=ice-options:trickle") == lines.index("a=ice-pwd:C8cTlmorod7Ta42izPVL6j") + 1

    def test_every_line_ends_in_crlf(self) -> None:
        offer = camera_receiver.shape_offer(LIBRARY_OFFER.replace("\r\n", "\n"))
        assert offer.endswith("\r\n") and "\n" not in offer.replace("\r\n", "")

    def test_a_computer_with_no_ipv4_address_is_said(self) -> None:
        only_v6 = "\r\n".join(line for line in LIBRARY_OFFER.split("\r\n") if "192.0.2.10" not in line)
        with pytest.raises(PrinterError, match="no network address the camera can answer"):
            camera_receiver.shape_offer(only_v6)

    def test_the_offer_names_one_video_format(self) -> None:
        assert camera_receiver.offered_payload_type(camera_receiver.shape_offer(LIBRARY_OFFER)) == "101"


class TestTheAnswer:
    def test_only_the_offered_format_is_kept_with_its_lines_merged(self) -> None:
        lines = camera_receiver.shape_answer(PRINTER_ANSWER, payload_type="101").split("\r\n")
        assert "m=video 9 UDP/TLS/RTP/SAVPF 101" in lines
        assert [line for line in lines if line.startswith(("a=rtpmap:", "a=fmtp:", "a=rtcp-fb:"))] == [
            "a=rtpmap:101 H264/90000",
            "a=rtcp-fb:101 nack pli",
            "a=fmtp:101 packetization-mode=1;profile-level-id=42e01f",
        ]

    def test_tcp_addresses_are_left_out(self) -> None:
        answer = camera_receiver.shape_answer(PRINTER_ANSWER, payload_type="101")
        assert "tcptype" not in answer and "192.0.2.50 40000 typ host" in answer

    def test_an_answer_without_the_offered_format_is_read_as_carrying_it(self) -> None:
        lines = camera_receiver.shape_answer(PRINTER_ANSWER, payload_type="102").split("\r\n")
        assert "m=video 9 UDP/TLS/RTP/SAVPF 102" in lines
        assert [line for line in lines if line.startswith(("a=rtpmap:", "a=fmtp:", "a=rtcp-fb:"))] == [
            "a=rtpmap:102 H264/90000",
            "a=rtcp-fb:102 nack pli",
            "a=fmtp:102 packetization-mode=1;profile-level-id=42e01f",
        ]

    def test_an_answer_with_no_video_is_said(self) -> None:
        no_video = "\r\n".join(line for line in PRINTER_ANSWER.split("\r\n") if not line.startswith("m=video"))
        with pytest.raises(PrinterError, match="without any video"):
            camera_receiver.shape_answer(no_video, payload_type="101")


class TestKilnsOwnCopyOfTheOffer:
    def test_kiln_hears_its_one_format_under_any_dynamic_number(self) -> None:
        lines = camera_receiver.received_under_any_number(LIBRARY_OFFER, "101").split("\r\n")
        media = next(line for line in lines if line.startswith("m=video "))
        assert media.split()[3:] == ["101", *[str(n) for n in range(96, 128) if n != 101]]
        assert "a=rtpmap:98 H264/90000" in lines
        assert "a=fmtp:98 packetization-mode=1;profile-level-id=42e01f" in lines

    def test_the_printer_is_sent_the_one_format(self) -> None:
        widened = camera_receiver.received_under_any_number(LIBRARY_OFFER, "101")
        assert camera_receiver.one_format(widened, "101") == camera_receiver._crlf(camera_receiver._lines(LIBRARY_OFFER))


class _Camera(BaseHTTPRequestHandler):
    """The printer's camera port, answering offers with whatever the test sets."""

    reply: tuple[int, bytes] = (200, b"")
    seen: list[tuple[str, bytes]] = []

    def log_message(self, *_args: Any) -> None:
        return None

    def do_POST(self) -> None:  # noqa: N802 -- the handler's name is the protocol's
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        type(self).seen.append((str(self.headers.get("Content-Type")), body))
        status, payload = type(self).reply
        self.send_response(status)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def camera_port():
    _Camera.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Camera)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}{camera_receiver.OFFER_PATH}"
    finally:
        server.shutdown()
        server.server_close()


def _envelope(payload: dict[str, Any]) -> bytes:
    return base64.b64encode(json.dumps(payload).encode("utf-8"))


class TestTheExchange:
    def test_the_offer_goes_in_the_envelope_the_printer_reads(self, camera_port: str) -> None:
        _Camera.reply = (200, _envelope({"type": "answer", "sdp": PRINTER_ANSWER}))
        assert camera_receiver.post_offer(camera_port, "v=0\r\n") == PRINTER_ANSWER
        ((content_type, body),) = _Camera.seen
        assert content_type == "plain/text"
        assert json.loads(base64.b64decode(body)) == {"type": "offer", "sdp": "v=0\r\n"}

    def test_a_turned_down_request_is_said(self, camera_port: str) -> None:
        _Camera.reply = (400, b'{"code": 400}')
        with pytest.raises(PrinterError, match="turned down the video request"):
            camera_receiver.post_offer(camera_port, "v=0\r\n")

    def test_an_answer_out_of_its_envelope_is_said(self, camera_port: str) -> None:
        _Camera.reply = (200, b"{}")
        with pytest.raises(PrinterError, match="a form Kiln doesn't read"):
            camera_receiver.post_offer(camera_port, "v=0\r\n")

    def test_an_answer_that_is_not_an_answer_is_said(self, camera_port: str) -> None:
        _Camera.reply = (200, _envelope({"type": "offer", "sdp": "v=0"}))
        with pytest.raises(PrinterError, match="a form Kiln doesn't read"):
            camera_receiver.post_offer(camera_port, "v=0\r\n")

    def test_an_endless_answer_is_not_read_to_its_end(self, camera_port: str) -> None:
        _Camera.reply = (200, b"A" * (camera_receiver._ANSWER_MAX_BYTES + 10))
        with pytest.raises(PrinterError, match="a form Kiln doesn't read"):
            camera_receiver.post_offer(camera_port, "v=0\r\n")

    def test_a_printer_that_is_not_there_is_said(self) -> None:
        with pytest.raises(PrinterError, match="couldn't reach the printer's camera"):
            camera_receiver.post_offer("http://127.0.0.1:9/call/webrtc_local", "v=0\r\n")


# ---------------------------------------------------------------------------
# The add-on's receiver part
# ---------------------------------------------------------------------------

_RECEIVER_NAMES = ("aiortc", "av")


class _HideReceiverCopy:
    """Hides a real receiver in the test environment, and nothing else."""

    def __init__(self, hidden: set[str]) -> None:
        self._hidden = hidden

    def find_spec(self, name: str, path: Any = None, target: Any = None) -> Any:
        if name not in _RECEIVER_NAMES:
            return None
        allowed = [entry for entry in sys.path if entry not in self._hidden]
        spec = importlib.machinery.PathFinder.find_spec(name, allowed)
        if spec is None:
            raise ModuleNotFoundError(name)
        return spec


@pytest.fixture
def home(monkeypatch, tmp_path):
    root = bare_computer(monkeypatch, tmp_path)
    hidden = set()
    for name in _RECEIVER_NAMES:
        real = importlib.util.find_spec(name)
        if real is not None and real.origin:
            hidden.add(str(Path(real.origin).parent.parent))
    if hidden:
        sys.meta_path.insert(0, _HideReceiverCopy(hidden))
    # A copy an earlier test already loaded is hidden too
    for name in [n for n in sys.modules if n.split(".")[0] in _RECEIVER_NAMES]:
        monkeypatch.delitem(sys.modules, name)
    yield root
    forget_package()


class _ReceiverInstaller:
    """A runner that answers the installer and the load check without running either."""

    def __init__(self, *, returncode: int = 0, stderr: str = "", loads: bool = True) -> None:
        self.returncode, self.stderr, self.loads = returncode, stderr, loads
        self.account = PIP_PASSED_OVER if stderr else ""
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> _Proc:
        self.calls.append(list(argv))
        if "--target" not in argv:
            return _Proc(0 if self.loads else 1)
        if self.returncode == 0:
            target = Path(argv[argv.index("--target") + 1])
            for name in _RECEIVER_NAMES:
                (target / name).mkdir(parents=True, exist_ok=True)
                (target / name / "__init__.py").write_text("", encoding="utf-8")
        return _Proc(self.returncode, self.account if "-vv" in argv else "", self.stderr)


def _has_pip(name: str) -> object | None:
    return object() if name == "pip" else None


class _Camera_Needs:
    def __init__(self, *parts: str) -> None:
        self._parts = parts

    def camera_needs_addon(self) -> bool:
        return True

    def camera_addon_parts(self) -> tuple[str, ...]:
        return self._parts


class _NoNeed:
    def camera_needs_addon(self) -> bool:
        return False


class TestWhichPartsAreNeeded:
    def test_a_camera_that_names_no_part_needs_the_stills_part(self) -> None:
        class _Old:
            def camera_needs_addon(self) -> bool:
                return True

        assert camera_addon.parts_needed(_Old()) == (camera_addon.STILLS,)
        assert camera_addon.parts_needed(_NoNeed()) == ()
        assert camera_addon.parts_needed(_Camera_Needs(camera_addon.RECEIVER)) == (camera_addon.RECEIVER,)

    def test_a_printer_waits_on_the_receiver_until_it_is_here(self, home) -> None:
        video_call = _Camera_Needs(camera_addon.RECEIVER)
        assert camera_addon.needed_by(video_call) is True
        assert camera_addon.printers_needing({"k2": video_call, "mk4": _NoNeed()}) == ["k2"]
        assert camera_addon.parts_wanted({"k2": video_call, "mk4": _NoNeed()}) == (camera_addon.RECEIVER,)
        assert camera_addon.parts_wanted({"mk4": _NoNeed()}) == (camera_addon.STILLS,)

    def test_saved_printer_types_name_the_parts(self) -> None:
        assert camera_addon.parts_for_printer_types(["bambu"]) == (camera_addon.STILLS,)
        assert camera_addon.parts_for_printer_types(["bambu", "Creality"]) == camera_addon.PARTS


class TestAddingTheReceiver:
    def test_it_goes_into_its_own_folder_and_is_checked_before_it_is_placed(self, home) -> None:
        runner = _ReceiverInstaller()
        result = camera_addon.install(
            confirm=True, parts=(camera_addon.RECEIVER,), runner=runner, find_spec=_has_pip, which=lambda _n: None
        )
        assert (result["ok"], result["status"]) == (True, "installed")
        install, check = runner.calls
        assert install[install.index("--target") + 2 :] == list(camera_addon.RECEIVER_REQUIREMENTS)
        assert "--no-deps" in install and "--only-binary" in install
        assert check[:2] == [sys.executable, "-c"] and "import aiortc, av" in check[2]
        assert camera_addon.receiver_dir().is_dir() and camera_addon.receiver_ready() is True
        assert not camera_addon.addon_dir().exists()

    def test_without_a_yes_nothing_runs(self, home) -> None:
        runner = _ReceiverInstaller()
        result = camera_addon.install(confirm=False, parts=(camera_addon.RECEIVER,), runner=runner)
        assert result["status"] == "needs_confirmation" and runner.calls == []

    def test_a_receiver_that_does_not_load_is_not_placed(self, home) -> None:
        runner = _ReceiverInstaller(loads=False)
        result = camera_addon.install(
            confirm=True, parts=(camera_addon.RECEIVER,), runner=runner, find_spec=_has_pip, which=lambda _n: None
        )
        assert result["status"] == "failed"
        assert not camera_addon.receiver_dir().exists()
        assert list(camera_addon.receiver_dir().parent.glob("*staging*")) == []

    def test_no_build_for_this_computer_is_said_once_and_the_offer_stops(self, home) -> None:
        runner = _ReceiverInstaller(
            returncode=1,
            stderr=(
                "ERROR: Could not find a version that satisfies the requirement av<20,>=14 (from versions: none)\n"
                "ERROR: No matching distribution found for av<20,>=14"
            ),
        )
        result = camera_addon.install(
            confirm=True, parts=(camera_addon.RECEIVER,), runner=runner, find_spec=_has_pip, which=lambda _n: None
        )
        assert (result["status"], result["message"]) == ("no_build", camera_addon.WORDS["receiver_no_build"])
        assert "command" not in result
        assert camera_addon.needed_by(_Camera_Needs(camera_addon.RECEIVER)) is False
        assert str(camera_addon.refusal(part=camera_addon.RECEIVER)) == camera_addon.WORDS["receiver_no_build"]

    def test_the_refusal_for_a_missing_receiver_offers_the_add_on(self, home) -> None:
        refusal = camera_addon.refusal(part=camera_addon.RECEIVER)
        assert isinstance(refusal, CameraStreamError)
        assert refusal.code == camera_addon.REFUSAL_CODE and str(refusal) == camera_addon.WORDS["needed"]


# ---------------------------------------------------------------------------
# A Creality printer whose camera takes video calls
# ---------------------------------------------------------------------------


def _creality() -> Any:
    from kiln.printers.creality import CrealityAdapter

    ok = mock.MagicMock(ok=True, status_code=200)
    ok.json.return_value = {"result": {"klippy_state": "ready"}}
    with mock.patch("kiln.printers.creality.requests.get", return_value=ok):
        adapter = CrealityAdapter("192.0.2.9", timeout=5, retries=1)
    backend = adapter._backend

    def _get_json(path: str, **_kw: Any) -> dict[str, Any]:
        if path == "/server/webcams/list":
            return {"result": {"webcams": []}}
        raise PrinterError("not served here")

    backend._get_json = _get_json
    backend._camera_session.send = mock.MagicMock(side_effect=requests.ConnectionError("refused"))
    return adapter


def _takes_video_calls(answer: int = 200) -> Any:
    reply = mock.MagicMock(status_code=answer)
    reply.__enter__.return_value = reply
    return mock.patch("kiln.printers.creality.requests.get", return_value=reply)


class TestACrealityVideoCallCamera:
    def test_without_the_receiver_the_add_on_is_offered(self, home) -> None:
        adapter = _creality()
        with _takes_video_calls(), pytest.raises(CameraStreamError) as caught:
            adapter.get_snapshot()
        assert caught.value.code == camera_addon.REFUSAL_CODE
        assert adapter.camera_needs_addon() is True
        assert adapter.camera_addon_parts() == (camera_addon.RECEIVER,)
        assert camera_addon.needed_by(adapter) is True
        capability = adapter.stream_capability()
        assert (capability.available, capability.channel) == (False, "webrtc")

    def test_with_the_receiver_the_picture_comes_from_the_camera_port(self) -> None:
        adapter = _creality()
        with (
            _takes_video_calls(),
            mock.patch.object(camera_addon, "receiver_ready", return_value=True),
            mock.patch.object(
                camera_receiver, "still_from_printer", return_value=b"\xff\xd8\xff\xe0picture\xff\xd9"
            ) as still,
        ):
            assert adapter.get_snapshot().startswith(b"\xff\xd8")
            assert adapter.stream_capability().reason == camera_addon.WORDS["pictures_only"]
        assert still.call_args.args[0] == "192.0.2.9"

    def test_a_printer_with_no_video_call_camera_keeps_its_own_answer(self) -> None:
        adapter = _creality()
        with _takes_video_calls(answer=404), pytest.raises(PrinterError, match="No webcams configured"):
            adapter.get_snapshot()
        assert adapter.camera_needs_addon() is False

    def test_asking_whether_it_needs_the_add_on_asks_no_printer(self) -> None:
        adapter = _creality()
        with mock.patch("kiln.printers.creality.requests.get", side_effect=AssertionError("a printer was asked")):
            assert adapter.camera_needs_addon() is False
            assert adapter.stream_capability().channel != "webrtc"

    def test_the_printers_answer_is_kept_for_a_while(self) -> None:
        adapter = _creality()
        with _takes_video_calls() as asked:
            assert adapter._video_call_camera() is True
            assert adapter._video_call_camera() is True
        assert asked.call_count == 1


# ---------------------------------------------------------------------------
# End to end, with the receiver installed
# ---------------------------------------------------------------------------

_HAS_RECEIVER = importlib.util.find_spec("aiortc") is not None and importlib.util.find_spec("av") is not None


@pytest.mark.skipif(not _HAS_RECEIVER, reason="the camera add-on's receiver part is not installed here")
def test_a_picture_arrives_from_a_stand_in_video_call_camera(camera_port: str) -> None:
    """A stand-in camera on this computer answers with extra formats and sends a pattern."""
    import asyncio

    import numpy as np
    from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
    from av import VideoFrame
    from PIL import Image

    class _Pattern(VideoStreamTrack):
        async def recv(self) -> VideoFrame:
            pts, time_base = await self.next_timestamp()
            image = np.zeros((360, 640, 3), dtype=np.uint8)
            image[:, :, 1] = 200  # green everywhere
            image[120:240, 200:440] = (0, 0, 220)  # a red block, in blue-green-red order
            frame = VideoFrame.from_ndarray(image, format="bgr24")
            frame.pts, frame.time_base = pts, time_base
            return frame

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    connections: list[Any] = []

    async def _answer(offer: str) -> str:
        connection = RTCPeerConnection(RTCConfiguration(iceServers=[]))
        connections.append(connection)
        connection.addTrack(_Pattern())
        await connection.setRemoteDescription(RTCSessionDescription(sdp=offer, type="offer"))
        await connection.setLocalDescription(await connection.createAnswer())
        offered = camera_receiver.offered_payload_type(offer)
        extras = []
        for line in connection.localDescription.sdp.split("\r\n"):
            if line.startswith("m=video "):
                fields = line.split()
                line = " ".join([*fields[:3], "96", offered])
            elif line.startswith(f"a=fmtp:{offered} "):
                extras += [line, f"a=fmtp:{offered} x-google-max-bitrate=2000"]
                continue
            elif line.startswith(f"a=rtpmap:{offered} "):
                extras += ["a=rtpmap:96 H264/90000", "a=fmtp:96 profile-level-id=42e01f"]
            extras.append(line)
        return "\r\n".join(extras)

    class _Answering(_Camera):
        def do_POST(self) -> None:  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            offer = json.loads(base64.b64decode(body))["sdp"]
            answer = asyncio.run_coroutine_threadsafe(_answer(offer), loop).result(10)
            type(self).reply = (200, _envelope({"type": "answer", "sdp": answer}))
            super_reply = type(self).reply
            self.send_response(super_reply[0])
            self.end_headers()
            self.wfile.write(super_reply[1])

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Answering)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}{camera_receiver.OFFER_PATH}"
        picture = camera_receiver._take(lambda: camera_receiver._first_frame([url]), url, 20)
    finally:
        server.shutdown()
        server.server_close()
        for connection in connections:
            asyncio.run_coroutine_threadsafe(connection.close(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)
    image = Image.open(io.BytesIO(picture)).convert("RGB")
    assert image.size == (640, 360)
    red, green, _blue = image.getpixel((20, 20))
    assert green > 150 and red < 80
    red, green, _blue = image.getpixel((320, 180))
    assert red > 150 and green < 80


# ---------------------------------------------------------------------------
# The two doors that add the add-on name the parts it adds
# ---------------------------------------------------------------------------


class _Registry:
    def __init__(self, adapters: dict[str, Any]) -> None:
        self._adapters = adapters

    def list_all(self) -> dict[str, Any]:
        return dict(self._adapters)

    def list_machines(self) -> list[str]:
        return list(self._adapters)


def test_the_agents_install_adds_the_receiver_a_registered_printer_needs(monkeypatch) -> None:
    import kiln.server as server
    from kiln.plugins import utility_tools

    asked: list[Any] = []
    monkeypatch.setattr(
        server, "_get_registry", lambda: _Registry({"k2": _Camera_Needs(camera_addon.RECEIVER), "mk4": _NoNeed()})
    )
    monkeypatch.setattr(
        camera_addon, "install", lambda *, confirm, parts=None: asked.append(parts) or {"ok": True, "status": "installed"}
    )
    utility_tools._add_addon("camera", confirm=True)
    assert asked == [(camera_addon.RECEIVER,)]


def test_the_terminal_install_adds_the_receiver_for_a_saved_creality(monkeypatch) -> None:
    from click.testing import CliRunner

    from kiln.cli import config as cli_config
    from kiln.cli.install_camera import install_camera

    asked: list[Any] = []
    monkeypatch.setattr(cli_config, "list_printers", lambda: [{"name": "k2", "type": "creality"}])
    monkeypatch.setattr(
        camera_addon, "install", lambda *, confirm, parts=None: asked.append(parts) or {"ok": True, "status": "installed", "message": "ok"}
    )
    CliRunner().invoke(install_camera, [])
    assert asked == [camera_addon.PARTS]


# ---------------------------------------------------------------------------
# A camera that wants a pass code
# ---------------------------------------------------------------------------


class TestThePassCode:
    def test_the_status_messages_name_it_whether_it_is_wanted_and_the_secure_port(self) -> None:
        found = camera_receiver.pass_code_from(
            [
                {"webrtcSupport": 1, "features": ["other", camera_receiver.PASS_CODE_FEATURE]},
                "not a message",
                {"videoToken": " abc123 ", "videoPort": 8443},
            ]
        )
        assert found == camera_receiver.PassCode(code="abc123", wanted=True, secure_port=8443)

    def test_odd_values_are_not_taken_for_a_pass_code_or_a_port(self) -> None:
        found = camera_receiver.pass_code_from([{"videoToken": "", "videoPort": True}, {"videoPort": 70000}])
        assert found == camera_receiver.PassCode()

    def test_a_camera_that_wants_none_is_asked_at_its_camera_port_alone(self) -> None:
        assert camera_receiver.offer_urls("192.0.2.9", camera_receiver.PassCode(code="x")) == [
            "http://192.0.2.9:8000/call/webrtc_local"
        ]

    def test_a_camera_that_wants_one_is_asked_at_the_pass_code_places_first(self) -> None:
        assert camera_receiver.offer_urls("192.0.2.9", camera_receiver.PassCode(code="x", wanted=True)) == [
            "http://192.0.2.9:80/call/webrtc_local",
            "https://192.0.2.9:443/call/webrtc_local",
            "http://192.0.2.9:8000/call/webrtc_local",
        ]
        named = camera_receiver.PassCode(code="x", wanted=True, secure_port=8443)
        assert camera_receiver.offer_urls("192.0.2.9", named)[1] == "https://192.0.2.9:8443/call/webrtc_local"

    def test_the_pass_code_rides_inside_the_envelope(self, camera_port: str) -> None:
        _Camera.reply = (200, _envelope({"type": "answer", "sdp": PRINTER_ANSWER}))
        camera_receiver.post_offer(camera_port, "v=0\r\n", pass_code="abc123")
        ((_content_type, body),) = _Camera.seen
        assert json.loads(base64.b64decode(body)) == {"type": "offer", "sdp": "v=0\r\n", "token": "abc123"}

    def test_the_first_place_that_answers_is_taken(self, camera_port: str) -> None:
        _Camera.reply = (200, _envelope({"type": "answer", "sdp": PRINTER_ANSWER}))
        answer = camera_receiver.post_to_first(["http://127.0.0.1:9/call/webrtc_local", camera_port], "v=0\r\n")
        assert answer == PRINTER_ANSWER

    def test_when_no_place_answers_the_last_refusal_is_said(self, camera_port: str) -> None:
        _Camera.reply = (400, b'{"code": 400, "message": "token error"}')
        with pytest.raises(PrinterError, match="turned down the video request"):
            camera_receiver.post_to_first(["http://127.0.0.1:9/call/webrtc_local", camera_port], "v=0\r\n")

    def test_only_the_encrypted_place_goes_unchecked(self) -> None:
        with mock.patch.object(camera_receiver.requests, "post", side_effect=requests.ConnectionError("no")) as post:
            for url in ("https://192.0.2.9:443/call/webrtc_local", "http://192.0.2.9:80/call/webrtc_local"):
                with pytest.raises(PrinterError):
                    camera_receiver.post_offer(url, "v=0\r\n")
        assert [call.kwargs["verify"] for call in post.call_args_list] == [False, True]


class _StatusChannel:
    """The printer's status channel: answers the pass-code request and sends its features."""

    def __init__(self, *, code: str | None = "abc123", features: Sequence[str] = ()) -> None:
        self.code, self.features = code, list(features)
        self.asked: list[Any] = []
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.server = asyncio.run_coroutine_threadsafe(self._start(), self.loop).result(10)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _start(self) -> Any:
        from websockets.asyncio.server import serve

        return await serve(self._talk, "127.0.0.1", 0)

    async def _talk(self, channel: Any) -> None:
        await channel.send(json.dumps({"features": self.features, "webrtcSupport": 1}))
        async for message in channel:
            self.asked.append(json.loads(message))
            if self.code is not None:
                await channel.send(json.dumps({"videoToken": self.code}))

    async def _shut(self) -> None:
        self.server.close()
        await self.server.wait_closed()

    def close(self) -> None:
        asyncio.run_coroutine_threadsafe(self._shut(), self.loop).result(10)
        self.loop.call_soon_threadsafe(self.loop.stop)


@pytest.fixture
def status_channel(monkeypatch):
    channels: list[_StatusChannel] = []

    def _make(**kwargs: Any) -> _StatusChannel:
        channel = _StatusChannel(**kwargs)
        channels.append(channel)
        monkeypatch.setattr(camera_receiver, "STATUS_PORT", channel.port)
        return channel

    yield _make
    for channel in channels:
        channel.close()


def _read(host: str = "127.0.0.1") -> camera_receiver.PassCode:
    async def _go() -> camera_receiver.PassCode:
        channel = await camera_receiver._open_status_channel(host)
        if channel is None:
            return camera_receiver.PassCode(code="no channel")
        try:
            return await camera_receiver.read_pass_code(channel)
        finally:
            await channel.close()

    return asyncio.run(_go())


class TestTheStatusChannel:
    def test_it_is_asked_for_the_pass_code_and_its_answer_is_read(self, status_channel) -> None:
        channel = status_channel(features=[camera_receiver.PASS_CODE_FEATURE])
        assert _read() == camera_receiver.PassCode(code="abc123", wanted=True)
        assert channel.asked == [{"method": "get", "params": {"getToken": 1}}]

    def test_a_printer_that_names_no_pass_code_is_read_as_wanting_none(self, status_channel) -> None:
        status_channel(code=None)
        assert _read() == camera_receiver.PassCode()

    def test_a_printer_with_no_status_channel_is_not_an_error(self, monkeypatch) -> None:
        monkeypatch.setattr(camera_receiver, "STATUS_PORT", 9)
        assert _read() == camera_receiver.PassCode(code="no channel")


# ---------------------------------------------------------------------------
# How each picture through the receiver went is counted, by model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "event"),
    [
        (b"\xff\xd8\xff\xe0picture\xff\xd9", "still_ok"),
        (PrinterError("no", code=camera_receiver.UNREACHABLE), "refused_unreachable"),
        (PrinterError("no", code=camera_receiver.TURNED_DOWN), "refused_access"),
        (PrinterError("no", code=camera_receiver.NO_PICTURE), "refused_no_stream"),
        (PrinterError("no", code=camera_receiver.UNREADABLE), "refused_other"),
    ],
)
def test_each_picture_through_the_receiver_is_counted_by_model(outcome: Any, event: str) -> None:
    from kiln import streaming

    adapter = _creality()
    adapter.declare_printer_model("K2 Plus")
    still = mock.patch.object(
        camera_receiver,
        "still_from_printer",
        **({"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}),
    )
    with (
        _takes_video_calls(),
        mock.patch.object(camera_addon, "receiver_ready", return_value=True),
        still,
        mock.patch.object(streaming, "_record_camera_fact") as counted,
    ):
        if isinstance(outcome, Exception):
            with pytest.raises(PrinterError):
                adapter.get_snapshot()
        else:
            adapter.get_snapshot()
    model = counted.call_args.args[0]
    assert counted.call_args.args == (model, "webrtc", "printer", event)
    assert event in streaming.VIDEO_EVENTS and "webrtc" in streaming.VIDEO_CHANNELS


def test_a_missing_add_on_is_not_counted_as_a_camera_result(home) -> None:
    from kiln import streaming

    adapter = _creality()
    with (
        _takes_video_calls(),
        mock.patch.object(streaming, "_record_camera_fact") as counted,
        pytest.raises(CameraStreamError),
    ):
        adapter.get_snapshot()
    counted.assert_not_called()


def test_the_terminal_install_keeps_the_stills_part_when_only_the_receiver_has_no_build(home, monkeypatch) -> None:
    from click.testing import CliRunner

    from kiln.cli import config as cli_config
    from kiln.cli.install_camera import install_camera
    from tests._camera_addon_fakes import NO_BUILD_ANSWERS, PROTOCOLS_OK, write_package

    def runner(argv: list[str], **_kwargs: Any) -> _Proc:
        if "--target" not in argv:
            return _Proc(0, PROTOCOLS_OK)
        if camera_addon.RECEIVER_REQUIREMENT in argv:
            return _Proc(1, PIP_PASSED_OVER if "-vv" in argv else "", NO_BUILD_ANSWERS["pip"])
        write_package(Path(argv[argv.index("--target") + 1]))
        return _Proc(0)

    real = camera_addon.install
    monkeypatch.setattr(
        camera_addon,
        "install",
        lambda *, confirm, parts=None: real(confirm=confirm, parts=parts, runner=runner, find_spec=_has_pip, which=lambda _n: None),
    )
    monkeypatch.setattr(cli_config, "list_printers", lambda: [{"name": "k1c", "type": "creality"}])
    out = CliRunner().invoke(install_camera, [])
    assert out.exit_code == 0, out.output
    assert camera_addon.WORDS["added"] in out.output
    assert camera_addon.WORDS["receiver_no_build"] in out.output
    assert camera_addon.addon_dir().is_dir()
