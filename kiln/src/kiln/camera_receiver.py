"""A still picture from a printer camera that sends WebRTC video; needs the camera add-on's receiver part."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import inspect
import io
import ipaddress
import json
import threading
import time
import warnings
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import requests
from urllib3.exceptions import InsecureRequestWarning

from kiln import plain_words as _plain_words
from kiln.printers.base import PrinterError

#: Where an offer is posted.
OFFER_PATH = "/call/webrtc_local"
#: The camera port.
OFFER_PORT = 8000
#: The ports an offer with a pass code is tried on, in order.
PASS_CODE_WEB_PORT = 80
PASS_CODE_SECURE_PORT = 443
#: The status channel Kiln asks for the pass code.
STATUS_PORT = 9999
#: The feature flag for a camera that wants a pass code.
PASS_CODE_FEATURE = "videoInfo.videoEncryption"
_PASS_CODE_REQUEST = {"method": "get", "params": {"getToken": 1}}
_STATUS_READ_S = 3.0
_STATUS_FRAME_MAX_BYTES = 256 * 1024

#: Why no picture came back, as the code a door or a count reads.
UNREACHABLE = "CAMERA_UNREACHABLE"
TURNED_DOWN = "CAMERA_TURNED_DOWN"
NO_PICTURE = "CAMERA_NO_PICTURE"
UNREADABLE = "CAMERA_UNREADABLE"

#: The one video format offered: H.264, Constrained Baseline, in fragments.
_H264_PROFILE = "42e01f"
_H264_PACKETIZATION = "1"

# The encrypted offer place is the printer's own and is not checked (see post_offer)
warnings.filterwarnings("ignore", category=InsecureRequestWarning, module="urllib3")

#: The offer's content type.
_OFFER_CONTENT_TYPE = "plain/text"
#: The most of the printer's answer read, and how long a whole picture may take.
_ANSWER_MAX_BYTES = 64 * 1024
_STILL_TIMEOUT_S = 20.0
_CONNECT_S = 3.0
_ANSWER_READ_S = 10.0


def _shown(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def offer_url(host: str) -> str:
    """Where the printer at *host* takes an offer."""
    return f"http://{_shown(host)}:{OFFER_PORT}{OFFER_PATH}"


@dataclass(frozen=True)
class PassCode:
    """What the printer's status channel said about its camera's pass code."""

    #: The pass code itself, or ``None`` when the printer named none.
    code: str | None = None
    #: Whether the printer says its camera wants one.
    wanted: bool = False
    #: The encrypted port the printer names for its camera, if it names one.
    secure_port: int | None = None


def offer_urls(host: str, pass_code: PassCode) -> list[str]:
    """Where to send the offer, in order: the camera port alone, or the pass-code places first."""
    if not pass_code.wanted:
        return [offer_url(host)]
    shown = _shown(host)
    secure = pass_code.secure_port or PASS_CODE_SECURE_PORT
    return [
        f"http://{shown}:{PASS_CODE_WEB_PORT}{OFFER_PATH}",
        f"https://{shown}:{secure}{OFFER_PATH}",
        offer_url(host),
    ]


def pass_code_from(frames: Sequence[Any]) -> PassCode:
    """What the printer's status messages say about the camera's pass code."""
    code: str | None = None
    wanted = False
    secure_port: int | None = None
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        features = frame.get("features")
        if isinstance(features, list) and PASS_CODE_FEATURE in {str(item) for item in features}:
            wanted = True
        token = frame.get("videoToken")
        if isinstance(token, str) and token.strip():
            code = token.strip()
        port = frame.get("videoPort")
        if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536:
            secure_port = port
    return PassCode(code=code, wanted=wanted, secure_port=secure_port)


# ---------------------------------------------------------------------------
# The offer and the answer, as text
# ---------------------------------------------------------------------------


def _lines(sdp: str) -> list[str]:
    return [line for line in sdp.replace("\r\n", "\n").split("\n") if line.strip()]


def _crlf(lines: list[str]) -> str:
    return "\r\n".join(lines) + "\r\n"


def _usable_ipv4(text: str) -> bool:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return address.version == 4 and not (address.is_loopback or address.is_link_local or address.is_unspecified)


def shape_offer(sdp: str) -> str:
    """The offer Kiln sends; raises :class:`PrinterError` when this computer has no usable IPv4 address."""
    shaped: list[str] = []
    kept: list[tuple[str, str]] = []
    for line in _lines(sdp):
        if line.startswith("a=candidate:"):
            fields = line[len("a=candidate:"):].split()
            if (
                len(fields) >= 8
                and fields[2].lower() == "udp"
                and fields[6] == "typ"
                and fields[7] == "host"
                and _usable_ipv4(fields[4])
            ):
                kept.append((fields[4], fields[5]))
                shaped.append(f"a=candidate:{' '.join(fields[:8])} generation 0 network-id 1")
            continue
        if line == "a=end-of-candidates" or line.startswith("a=ice-options:"):
            continue
        if line.startswith("a=fingerprint:") and not line.lower().startswith("a=fingerprint:sha-256 "):
            continue
        shaped.append(line)
    if not kept:
        raise PrinterError(
            "Kiln couldn't reach the printer's camera: this computer has no network address "
            "the camera can answer. Check this computer is on the same network as the printer.",
            detail="no IPv4 UDP host candidate in the offer",
            code=UNREACHABLE,
        )
    address, port = kept[0]
    result: list[str] = []
    for line in shaped:
        if line.startswith("m=video "):
            fields = line.split()
            fields[1] = port
            line = " ".join(fields)
        elif line.startswith("c=IN "):
            line = f"c=IN IP4 {address}"
        result.append(line)
        if line.startswith("a=ice-pwd:"):
            result.append("a=ice-options:trickle")
    return _crlf(result)


def offered_payload_type(sdp: str) -> str:
    """The one video payload type an offer names."""
    for line in _lines(sdp):
        if line.startswith("m=video "):
            fields = line.split()
            if len(fields) == 4:
                return fields[3]
    raise PrinterError(
        "Kiln couldn't prepare a video request for the printer's camera.",
        detail="the offer does not name exactly one video format",
        code=UNREADABLE,
    )


#: The payload numbers a dynamic video format may carry.
_DYNAMIC_PAYLOAD_TYPES = tuple(str(number) for number in range(96, 128))


def _h264_lines(payload_type: str) -> list[str]:
    """The format lines for the one H.264 form Kiln offers, under *payload_type*."""
    return [
        f"a=rtpmap:{payload_type} H264/90000",
        f"a=rtcp-fb:{payload_type} nack pli",
        f"a=fmtp:{payload_type} packetization-mode={_H264_PACKETIZATION};profile-level-id={_H264_PROFILE}",
    ]


def received_under_any_number(sdp: str, payload_type: str) -> str:
    """Kiln's own copy of its offer, the H.264 form under every dynamic payload number.

    The printer is sent :func:`one_format` of it.
    """
    others = [number for number in _DYNAMIC_PAYLOAD_TYPES if number != payload_type]
    widened: list[str] = []
    for line in _lines(sdp):
        if line.startswith("m=video "):
            fields = line.split()
            line = " ".join([*fields[:3], payload_type, *others])
        widened.append(line)
        if line.startswith(f"a=rtpmap:{payload_type} "):
            widened += [extra for number in others for extra in _h264_lines(number)]
    return _crlf(widened)


def one_format(sdp: str, payload_type: str) -> str:
    """*sdp* naming *payload_type* alone: the offer the printer is sent."""
    kept: list[str] = []
    for line in _lines(sdp):
        if line.startswith("m=video "):
            fields = line.split()
            line = " ".join([*fields[:3], payload_type])
        else:
            kind = next((p for p in ("a=rtpmap:", "a=fmtp:", "a=rtcp-fb:") if line.startswith(p)), None)
            if kind is not None and line[len(kind):].partition(" ")[0] != payload_type:
                continue
        kept.append(line)
    return _crlf(kept)


def shape_answer(sdp: str, *, payload_type: str) -> str:
    """The printer's answer, kept to the one video format Kiln offered (*payload_type*)."""
    shaped: list[str] = []
    parameters: dict[str, str] = {}
    fmtp_at: int | None = None
    media_at: int | None = None
    carried = False
    for line in _lines(sdp):
        if line.startswith("m=video "):
            fields = line.split()
            carried = payload_type in fields[3:]
            media_at = len(shaped)
            shaped.append(" ".join([*fields[:3], payload_type]))
            continue
        kind = next((p for p in ("a=rtpmap:", "a=fmtp:", "a=rtcp-fb:") if line.startswith(p)), None)
        if kind is not None:
            named, _, rest = line[len(kind):].partition(" ")
            if named != payload_type:
                continue
            if kind == "a=fmtp:":
                for item in rest.split(";"):
                    key, _, value = item.strip().partition("=")
                    if key and not key.startswith("x-google"):
                        parameters.setdefault(key, value)
                if fmtp_at is None:
                    fmtp_at = len(shaped)
                    shaped.append("")
                continue
        if line.startswith("a=candidate:"):
            fields = line[len("a=candidate:"):].split()
            if len(fields) < 3 or fields[2].lower() != "udp":
                continue
        shaped.append(line)
    if media_at is None:
        raise PrinterError(
            "The printer's camera answered without any video.",
            detail="answer has no video line",
            code=UNREADABLE,
        )
    if not carried:
        shaped = [line for line in shaped if line]
        shaped[media_at + 1 : media_at + 1] = _h264_lines(payload_type)
        return _crlf(shaped)
    if fmtp_at is not None:
        joined = ";".join(f"{key}={value}" if value else key for key, value in parameters.items())
        shaped[fmtp_at] = f"a=fmtp:{payload_type} {joined}"
    return _crlf([line for line in shaped if line])


# ---------------------------------------------------------------------------
# The exchange with the printer
# ---------------------------------------------------------------------------


def post_offer(url: str, offer: str, *, pass_code: str | None = None) -> str:
    """The printer's answer to *offer* posted to *url*, with *pass_code* when given; certificates are not checked."""
    message: dict[str, Any] = {"type": "offer", "sdp": offer}
    if pass_code:
        message["token"] = pass_code
    envelope = base64.b64encode(json.dumps(message).encode("utf-8")).decode("ascii")
    deadline = time.monotonic() + _CONNECT_S + _ANSWER_READ_S
    try:
        response = requests.post(
            url,
            data=envelope,
            headers={"Content-Type": _OFFER_CONTENT_TYPE},
            timeout=(_CONNECT_S, _ANSWER_READ_S),
            allow_redirects=False,
            stream=True,
            verify=not url.lower().startswith("https://"),
        )
    except requests.RequestException as exc:
        raise PrinterError(
            "Kiln couldn't reach the printer's camera. Check the printer is on and on the same "
            "network as this computer.",
            detail=f"{url}: {exc.__class__.__name__}: {exc}",
            code=UNREACHABLE,
        ) from exc
    try:
        if response.status_code != 200:
            raise PrinterError(
                "The printer's camera turned down the video request. Check the camera on the "
                "printer's screen, then try again.",
                detail=f"{url} answered HTTP {response.status_code}",
                code=TURNED_DOWN,
            )
        body = bytearray()
        read_some = getattr(response.raw, "read1", None) or (lambda _size: response.raw.read(1))
        while chunk := read_some(4096):
            body += chunk
            if time.monotonic() > deadline:
                raise PrinterError(
                    "The printer's camera answered too slowly.",
                    detail=f"{url}: answer not whole after {_CONNECT_S + _ANSWER_READ_S:g}s",
                    code=NO_PICTURE,
                )
            if len(body) > _ANSWER_MAX_BYTES:
                raise PrinterError(
                    "The printer's camera answered in a form Kiln doesn't read.",
                    detail=f"{url}: answer longer than {_ANSWER_MAX_BYTES} bytes",
                    code=UNREADABLE,
                )
    finally:
        response.close()
    try:
        answer = json.loads(base64.b64decode(bytes(body).strip(), validate=True))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise PrinterError(
            "The printer's camera answered in a form Kiln doesn't read.",
            detail=f"{url}: answer is not the expected envelope ({exc.__class__.__name__})",
            code=UNREADABLE,
        ) from exc
    if not isinstance(answer, dict) or answer.get("type") != "answer" or not isinstance(answer.get("sdp"), str):
        raise PrinterError(
            "The printer's camera answered in a form Kiln doesn't read.",
            detail=f"{url}: answer envelope has no answer description",
            code=UNREADABLE,
        )
    return answer["sdp"]


def post_to_first(urls: Sequence[str], offer: str, *, pass_code: str | None = None) -> str:
    """The first answer from *urls*, tried in order; the last place's refusal when none answers."""
    refusal: PrinterError | None = None
    for url in urls:
        try:
            return post_offer(url, offer, pass_code=pass_code)
        except PrinterError as exc:
            refusal = exc
    raise refusal or PrinterError("Kiln couldn't reach the printer's camera.", code=UNREACHABLE)


async def _first_frame(urls: Sequence[str], pass_code: str | None = None) -> Any:
    from kiln import camera_addon

    rtc = camera_addon.receiver_modules()
    connection = rtc.RTCPeerConnection(rtc.RTCConfiguration(iceServers=[]))
    try:
        transceiver = connection.addTransceiver("video", direction="sendrecv")
        transceiver.setCodecPreferences(
            [
                codec
                for codec in rtc.RTCRtpReceiver.getCapabilities("video").codecs
                if codec.mimeType.lower() == "video/h264"
                and codec.parameters.get("profile-level-id") == _H264_PROFILE
                and codec.parameters.get("packetization-mode") == _H264_PACKETIZATION
            ]
        )
        tracks: asyncio.Queue[Any] = asyncio.Queue()
        connection.on("track", lambda track: tracks.put_nowait(track) if track.kind == "video" else None)
        draft = await connection.createOffer()
        payload_type = offered_payload_type(draft.sdp)
        await connection.setLocalDescription(
            rtc.RTCSessionDescription(sdp=received_under_any_number(draft.sdp, payload_type), type="offer")
        )
        offer = shape_offer(one_format(connection.localDescription.sdp, payload_type))
        answer = await asyncio.to_thread(post_to_first, list(urls), offer, pass_code=pass_code)
        await connection.setRemoteDescription(
            rtc.RTCSessionDescription(sdp=shape_answer(answer, payload_type=payload_type), type="answer")
        )
        track = await tracks.get()
        return await track.recv()
    finally:
        await connection.close()


async def _open_status_channel(host: str) -> Any | None:
    """The printer's status channel, opened; ``None`` when the printer has none Kiln can open."""
    from websockets import connect

    options: dict[str, Any] = {
        "open_timeout": _CONNECT_S,
        "close_timeout": 1.0,
        "max_size": _STATUS_FRAME_MAX_BYTES,
        "ping_interval": None,
    }
    if "proxy" in inspect.signature(connect).parameters:
        options["proxy"] = None  # the printer is on the home network, never behind a proxy
    try:
        return await connect(f"ws://{_shown(host)}:{STATUS_PORT}", **options)
    except Exception:  # noqa: BLE001 -- a printer with no status channel simply names no pass code
        return None


async def read_pass_code(channel: Any) -> PassCode:
    """Ask the printer's status channel for its camera's pass code and read what it says, briefly."""
    frames: list[Any] = []
    try:
        await channel.send(json.dumps(_PASS_CODE_REQUEST))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _STATUS_READ_S
        while (remaining := deadline - loop.time()) > 0:
            try:
                raw = await asyncio.wait_for(channel.recv(), remaining)
            except TimeoutError:
                break
            with contextlib.suppress(ValueError, TypeError):
                frames.append(json.loads(raw))
            found = pass_code_from(frames)
            if found.code and found.wanted:
                break
    except Exception:  # noqa: BLE001 -- a channel that goes quiet names what it named so far
        pass
    return pass_code_from(frames)


async def _first_frame_from_printer(host: str) -> Any:
    channel = await _open_status_channel(host)
    try:
        pass_code = await read_pass_code(channel) if channel is not None else PassCode()
        return await _first_frame(offer_urls(host, pass_code), pass_code.code)
    finally:
        if channel is not None:
            with contextlib.suppress(Exception):
                await channel.close()


def _jpeg(frame: Any) -> bytes:
    picture = io.BytesIO()
    frame.to_image().save(picture, format="JPEG", quality=85)
    return picture.getvalue()


def still(url: str, *, timeout: float = _STILL_TIMEOUT_S) -> bytes:
    """One JPEG from the camera that takes offers at *url*; raises :class:`PrinterError`."""
    return _take(lambda: _first_frame([url]), url, timeout)


def still_from_printer(host: str, *, timeout: float = _STILL_TIMEOUT_S + _STATUS_READ_S) -> bytes:
    """One JPEG from the camera of the printer at *host*, with the pass code it names; raises :class:`PrinterError`."""
    return _take(lambda: _first_frame_from_printer(host), offer_url(host), timeout)


def _take(session: Any, url: str, timeout: float) -> bytes:
    """Run *session* on its own thread and event loop; its first whole frame as a JPEG.

    The session is closed once the frame arrives or *timeout* seconds pass.
    """
    outcome: dict[str, Any] = {}

    def _run() -> None:
        try:
            outcome["frame"] = asyncio.run(asyncio.wait_for(session(), timeout))
        except BaseException as exc:  # noqa: BLE001 -- carried back to the caller's thread
            outcome["raised"] = exc

    worker = threading.Thread(target=_run, name="kiln-camera-receiver", daemon=True)
    worker.start()
    worker.join(timeout + _CONNECT_S + _ANSWER_READ_S)
    error = outcome.get("raised")
    if worker.is_alive() or isinstance(error, TimeoutError):
        raise PrinterError(
            "The printer's camera sent no picture in time. Check the camera on the printer's "
            "screen, then try again.",
            detail=f"{url}: no whole frame within {timeout:g}s",
            code=NO_PICTURE,
        )
    if isinstance(error, PrinterError):
        raise error
    if error is not None:
        raise PrinterError(
            f"Kiln couldn't get a picture from the printer's camera: {_plain_words.said(error)}.",
            detail=f"{url}: {error.__class__.__name__}: {error}",
            code=UNREADABLE,
        ) from error
    try:
        return _jpeg(outcome["frame"])
    except Exception as exc:  # noqa: BLE001 -- a frame that will not encode is no picture
        raise PrinterError(
            "The printer's camera sent a picture Kiln couldn't read.",
            detail=f"{url}: {exc.__class__.__name__}: {exc}",
            code=UNREADABLE,
        ) from exc
