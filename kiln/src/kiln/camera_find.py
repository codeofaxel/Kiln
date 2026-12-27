"""Looking for a camera that is its own device beside a printer.

Some printers' cameras join the network by themselves and are not reached
through the printer.  Kiln's servers say, for one model, where such a camera
answers and what its owner turns on first
(:func:`kiln._pro_camera_bridge.stream_route`).  This module asks the
addresses beside the printer's own, from this computer, which of them
answers there.

The contract every door relies on:

* It runs only when someone asks for the camera check, never at a print
  start, a poll or a monitor.
* It asks only addresses that share the printer's saved address's first
  three numbers, and only when that address is a private one.  Each address
  gets a short wait and the whole search a bounded one.
* It reads how an address describes its stream and never a frame.
* It saves nothing.  :func:`keep` saves one address, after a person has seen
  a picture from it and said yes, and writes down who said so and how the
  camera was found (:data:`KEPT_FIELD`).
* On Kiln's servers it refuses: they are not on anyone's network.
* An address it finds stays on this computer.
"""

from __future__ import annotations

import concurrent.futures
import ipaddress
import logging
import socket
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from kiln.cli.config import CAMERA_KEPT_FIELD
from kiln.cli_command import kiln_command

logger = logging.getLogger(__name__)

#: The key on a saved printer that says how its camera came to be kept.
KEPT_FIELD = CAMERA_KEPT_FIELD
#: ``how`` for a camera this search found and a person then kept.
HOW_FOUND = "found_near_printer"
#: Who relayed the person's yes: they typed it themselves, or their agent did.
BY_PERSON = "person_at_terminal"
BY_AGENT = "agent_for_person"

#: One address's wait to accept a connection, and to answer once it has.
CONNECT_TIMEOUT_S = 0.6
ANSWER_TIMEOUT_S = 2.0
#: The whole search, however many addresses are left.
SEARCH_BUDGET_S = 8.0
_WORKERS = 48
_MAX_ANSWER_BYTES = 8192
#: Pictures handed back by one search, at most.
MAX_PICTURES = 3

#: What one address said: a stream with video in it, a stream behind a login,
#: something else, or nothing.
VIDEO, LOCKED, OTHER, SILENT = "video", "locked", "other", "silent"

_DEFAULT_PORTS = {"rtsp": 554}

#: The address ranges a home or office network hands out; nothing else is searched.
_HOME_NETWORKS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"))

LOCAL_ONLY = (
    "Kiln looks for a camera from the computer that is on the printer's network. "
    "Kiln's servers are not on it, so run this in Kiln on that computer."
)

__all__ = [
    "BY_AGENT",
    "BY_PERSON",
    "HOW_FOUND",
    "KEPT_FIELD",
    "LOCAL_ONLY",
    "Found",
    "NotKept",
    "Route",
    "Search",
    "addresses_near",
    "describe",
    "find_near",
    "keep",
    "keep_for",
    "look_beside",
    "picture_of",
    "pointer",
    "route_for",
    "stream_answers",
]


@dataclass(frozen=True)
class Route:
    """Where one model's camera answers, and the sentence about switching it on."""

    scheme: str
    port: int
    path: str
    switch_on: str

    @classmethod
    def read(cls, find: Any) -> Route | None:
        """A route from a served ``find`` mapping, or ``None`` when it is not one Kiln can ask."""
        if not isinstance(find, dict):
            return None
        scheme, port, path, said = (find.get(k) for k in ("scheme", "port", "path", "switch_on"))
        if scheme not in _DEFAULT_PORTS or isinstance(port, bool) or not isinstance(port, int):
            return None
        if not 1 <= port <= 65535 or not isinstance(path, str) or not path.startswith("/"):
            return None
        if any(c in path for c in "@?# \r\n") or not isinstance(said, str) or not said.strip():
            return None
        return cls(scheme, port, path, said.strip())

    def url(self, host: str) -> str:
        """The stream's address on *host*."""
        port = "" if _DEFAULT_PORTS.get(self.scheme) == self.port else f":{self.port}"
        return f"{self.scheme}://{host}{port}{self.path}"


@dataclass(frozen=True)
class Found:
    """One address that answered as a camera; ``saved_for`` names a printer that already uses it."""

    address: str
    url: str
    saved_for: str | None = None


@dataclass(frozen=True)
class Search:
    """What one search met: ``why`` is ``""``, or ``"not_local"`` when nothing was asked."""

    found: tuple[Found, ...] = ()
    asked: int = 0
    locked: int = 0
    why: str = ""


class NotKept(ValueError):
    """A camera was not kept; the message says why, in words for the person."""


def route_for(adapter: Any) -> Route | None:
    """Where this printer's model's camera answers, asked of Kiln's servers; ``None`` when it has no such camera or no answer came."""
    from kiln import _pro_camera_bridge

    try:
        model = adapter.camera_catalog_model()
    except Exception:  # noqa: BLE001 -- a printer that cannot name its model has no route
        return None
    return Route.read(_pro_camera_bridge.stream_route(model))


def addresses_near(printer_host: str) -> list[str]:
    """The addresses beside *printer_host* a search may ask, or ``[]`` when it is not a private address."""
    host = (urlsplit(printer_host).hostname if "://" in (printer_host or "") else printer_host) or ""
    host = host.strip().strip("[]").split("/")[0]
    if ":" in host and host.count(":") == 1:
        host = host.split(":")[0]
    if not host:
        return []
    try:
        own = ipaddress.ip_address(host)
    except ValueError:
        try:
            own = ipaddress.ip_address(socket.gethostbyname(host))
        except (OSError, ValueError):
            return []
    if own.version != 4 or not any(own in network for network in _HOME_NETWORKS):
        return []
    network = ipaddress.ip_network(f"{own}/24", strict=False)
    return [str(address) for address in network.hosts() if address != own]


def _exchange(sock: socket.socket, request: str, deadline: float) -> tuple[int, str]:
    """Send one request; ``(status, everything read)`` or ``(0, "")`` for an answer that is not a stream server's."""
    sock.sendall(request.encode("ascii"))
    data = b""
    while b"\r\n\r\n" not in data and len(data) < _MAX_ANSWER_BYTES:
        sock.settimeout(max(0.05, deadline - time.monotonic()))
        chunk = sock.recv(2048)
        if not chunk:
            break
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1", "replace").split("\r\n")
    first = lines[0].split()
    if len(first) < 2 or not first[0].startswith("RTSP/") or not first[1].isdigit():
        return 0, ""
    length = 0
    for line in lines[1:]:
        name, _, value = line.partition(":")
        if name.strip().lower() == "content-length" and value.strip().isdigit():
            length = min(int(value.strip()), _MAX_ANSWER_BYTES)
    while len(body) < length:
        sock.settimeout(max(0.05, deadline - time.monotonic()))
        chunk = sock.recv(2048)
        if not chunk:
            break
        body += chunk
    return int(first[1]), body.decode("latin-1", "replace")


def stream_answers(host: str, route: Route, *, connect_timeout: float = CONNECT_TIMEOUT_S, answer_timeout: float = ANSWER_TIMEOUT_S) -> str:
    """What *host* says at *route*: :data:`VIDEO`, :data:`LOCKED`, :data:`OTHER` or :data:`SILENT`.  Reads no frame."""
    url = f"{route.scheme}://{host}:{route.port}{route.path}"
    try:
        with socket.create_connection((host, route.port), timeout=connect_timeout) as sock:
            deadline = time.monotonic() + answer_timeout
            status, _ = _exchange(sock, f"OPTIONS {url} RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: Kiln\r\n\r\n", deadline)
            if status == 0:
                return OTHER
            status, said = _exchange(
                sock, f"DESCRIBE {url} RTSP/1.0\r\nCSeq: 2\r\nUser-Agent: Kiln\r\nAccept: application/sdp\r\n\r\n", deadline
            )
    except OSError:
        return SILENT
    if status == 401:
        return LOCKED
    if status == 200 and any(line.startswith("m=video") for line in said.splitlines()):
        return VIDEO
    return OTHER


def find_near(printer_host: str, route: Route, *, budget: float = SEARCH_BUDGET_S) -> Search:
    """Ask every address beside *printer_host* whether it answers at *route*, within *budget* seconds."""
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        raise RuntimeError(LOCAL_ONLY)
    addresses = addresses_near(printer_host)
    if not addresses:
        return Search(why="not_local")
    saved = _saved_cameras()
    found: list[Found] = []
    locked = asked = 0
    deadline = time.monotonic() + budget
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=_WORKERS)
    try:
        asking = {pool.submit(stream_answers, address, route): address for address in addresses}
        try:
            for done in concurrent.futures.as_completed(asking, timeout=max(0.1, budget)):
                asked += 1
                said = done.result()
                if said == VIDEO:
                    address = asking[done]
                    found.append(Found(address, route.url(address), saved.get(address)))
                elif said == LOCKED:
                    locked += 1
                if time.monotonic() > deadline:
                    break
        except concurrent.futures.TimeoutError:
            logger.debug("camera search stopped at its time limit")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    found.sort(key=lambda f: tuple(int(part) for part in f.address.split(".")))
    return Search(tuple(found), asked, locked)


def _saved_cameras() -> dict[str, str]:
    """Each saved camera's address, and the printer it is saved for."""
    try:
        from kiln.cli.config import saved_cameras

        saved = saved_cameras()
    except Exception:  # noqa: BLE001 -- an unreadable config names no camera
        return {}
    out: dict[str, str] = {}
    for name, urls in saved.items():
        for url in urls:
            host = urlsplit(url).hostname
            if host:
                out.setdefault(host, name)
    return out


def picture_of(found: Found, *, label: str = "camera") -> str | None:
    """One picture cut from *found*, saved where Kiln saves results; its path, or ``None`` when none could be cut."""
    import os

    from kiln import camera_addon
    from kiln.output_paths import kiln_temp_dir
    from kiln.printers.base import capture_rtsp_frame, find_ffmpeg

    try:
        program = find_ffmpeg()
        if not program:
            camera_addon.get_ready(yours=True)
            program = find_ffmpeg()
        if not program:
            return None
        frame = capture_rtsp_frame(found.url, ffmpeg=program, who="the camera Kiln found")
    except Exception:  # noqa: BLE001 -- a camera that gives no picture is shown without one
        logger.debug("no picture from a found camera", exc_info=True)
        return None
    safe = "".join(c if c.isalnum() else "-" for c in f"{label}-{found.address}")
    path = os.path.join(kiln_temp_dir(), f"kiln-found-{safe}.jpg")
    with open(path, "wb") as out:
        out.write(frame)
    return path


def _pictures(cameras: list[Found], *, label: str) -> dict[str, str | None]:
    """One picture from each of *cameras*, taken at the same time, by address."""
    if not cameras:
        return {}
    import contextvars

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(cameras)) as pool:
        taking = {c.address: pool.submit(contextvars.copy_context().run, picture_of, c, label=label) for c in cameras}
    return {address: future.result() for address, future in taking.items()}


def _again(door: str) -> str:
    if door == "cli":
        return f"run `{kiln_command('stream --check')}` again"
    return 'call `webcam_stream` with action "check" again'


def _by_hand(door: str) -> str:
    if door == "cli":
        return f"If you know the camera's address, `{kiln_command('auth')}` with --camera-stream-url adds it."
    return "If you know the camera's address, `register_printer` with `camera_stream_url` adds it."


_KEEP_STEP = {
    "tool": (
        "Show the person each picture and ask whether it shows this printer's plate. Only after they say yes, "
        'call `webcam_stream` with action "keep" and `camera_address` set to that address. Kiln has saved nothing.'
    ),
    "cli": "Kiln has saved nothing yet.",
}


def describe(search: Search, route: Route, *, door: str, own: str = "") -> tuple[str, str]:
    """A search's ``summary`` and ``next_step``, in the words of *door* (``"tool"`` or ``"cli"``); *own* is the printer searched for."""
    if search.why == "not_local":
        return (
            "This printer's saved address is not one on a home or office network, so Kiln did not look beside it for a camera.",
            _by_hand(door),
        )
    fresh = [f for f in search.found if not f.saved_for]
    taken = [f for f in search.found if f.saved_for]
    asked = f"Kiln asked {search.asked} address{'' if search.asked == 1 else 'es'} beside this printer"
    locked = (
        f" {search.locked} camera{' there asks' if search.locked == 1 else 's there ask'} for a login, so Kiln could not look through {'it' if search.locked == 1 else 'them'}."
        if search.locked
        else ""
    )
    if fresh:
        where = ", ".join(f.address for f in fresh)
        many = len(fresh) > 1
        summary = (
            f"{asked} and found {'cameras' if many else 'a camera'} at {where}. "
            f"Kiln cannot tell whose {'they are' if many else 'it is'}: a person has to look."
        )
        return summary + locked, _KEEP_STEP[door]
    mine = [f for f in taken if own and f.saved_for == own]
    if mine:
        return f"{asked} and its saved camera answered at {mine[0].address}. Nothing needs changing.{locked}", ""
    if taken:
        said = "; ".join(f"{f.address} is already saved as {f.saved_for}'s camera" for f in taken)
        summary = f"{asked} and found no camera that is not already saved ({said})."
    else:
        summary = f"{asked} and none answered as this printer's camera."
    turn_on = f"{route.switch_on} Then {_again(door)}. {_by_hand(door)}"
    if search.locked and not taken:
        return summary + locked, f"Kiln can't look through a camera that asks for a login. If this printer's own camera is not on yet: {turn_on}"
    return summary + locked, turn_on


def keep(printer_name: str, adapter: Any, address: str, route: Route, *, printer_host: str, by: str) -> dict[str, Any]:
    """Save *address* as *printer_name*'s camera and write down how it was found and who said yes.

    Refused (:class:`NotKept`) for an address that is not beside the
    printer, is another printer's saved camera, asks for a login, or does
    not answer as a camera right now.  Changes the plate's record in no way.
    """
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        raise RuntimeError(LOCAL_ONLY)
    if by not in (BY_PERSON, BY_AGENT):
        raise ValueError(f"Not a way a yes reaches Kiln: {by!r}")
    wanted = (address or "").strip()
    if wanted not in addresses_near(printer_host):
        raise NotKept(
            "That address is not beside this printer on its network, so Kiln did not save it as the printer's camera. "
            "Run the camera check and pick an address it found."
        )
    owner = _saved_cameras().get(wanted)
    if owner and owner != printer_name:
        raise NotKept(f"That camera is already saved as {owner}'s camera, so Kiln did not save it for this printer too.")
    answer = stream_answers(wanted, route)
    if answer == LOCKED:
        raise NotKept("That camera asks for a login, so Kiln could not look through it and saved nothing.")
    if answer != VIDEO:
        raise NotKept("That address is not answering as a camera right now, so Kiln saved nothing. Run the camera check again.")
    from datetime import datetime, timezone

    from kiln.cli.config import set_printer_camera

    url = route.url(wanted)
    kept = {"how": HOW_FOUND, "by": by, "said_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    set_printer_camera(printer_name, stream_url=url, kept=kept)
    try:
        adapter.set_external_camera(stream_url=url)
    except Exception:  # noqa: BLE001 -- saved either way; the next start reads the saved entry
        logger.debug("found camera not applied to the live printer", exc_info=True)
    try:
        from kiln import plate_state

        plate_state.remember_camera(adapter, "user_supplied", plate_state.CAMERA_PERSON_SAID)
    except Exception:  # noqa: BLE001 -- the saved entry is the record
        logger.debug("kept camera not remembered", exc_info=True)
    return {"printer": printer_name, "camera_stream_url": url, KEPT_FIELD: kept}


def _saved(printer_name: str | None, adapter: Any) -> tuple[str, str]:
    """``(saved name, saved address)`` of the printer a door was aimed at; ``""`` for what is not saved."""
    try:
        from kiln.cli.config import load_printer_config

        entry = load_printer_config(printer_name)
        return str(entry.get("name") or printer_name or ""), str(entry.get("host") or "")
    except Exception:  # noqa: BLE001 -- a printer this session added without saving
        return "", str(getattr(adapter, "_host", "") or "")


def _model_of(adapter: Any) -> str:
    try:
        return str(adapter.camera_catalog_model() or "")
    except Exception:  # noqa: BLE001
        return ""


def look_beside(adapter: Any, printer_name: str | None, *, door: str) -> dict[str, Any] | None:
    """The camera check for a printer whose camera is its own device: what was found beside it, with a picture each.

    ``None`` when the printer's model has no such camera.  When Kiln's
    servers gave no answer about the model, the block says so and nothing
    is asked on the network.
    """
    from kiln import _pro_camera_bridge, served_answer

    route = route_for(adapter)
    if route is None:
        miss = _pro_camera_bridge.last_miss(_model_of(adapter))
        if miss is None:
            return None
        why = served_answer.clause(
            miss,
            feature="servers",
            cannot="look up where this printer's camera answers",
            then=f"{_again(door)}{served_answer.free_account_note(miss)}",
        )
        return {"asked": 0, "found": [], "summary": f"{why}.", "next_step": _by_hand(door), **served_answer.fields(miss)}
    name, host = _saved(printer_name, adapter)
    search = find_near(host, route)
    summary, next_step = describe(search, route, door=door, own=name)
    shown = [c for c in search.found if not c.saved_for or c.saved_for == name][:MAX_PICTURES]
    pictures = _pictures(shown, label=name or "printer")
    found = [
        {"address": c.address, "url": c.url, "saved_for": c.saved_for, "picture": pictures.get(c.address)}
        for c in search.found
    ]
    block: dict[str, Any] = {"asked": search.asked, "found": found, "summary": summary, "next_step": next_step}
    if found and not any(row["picture"] for row in found):
        from kiln.printers.base import find_ffmpeg

        if not find_ffmpeg():
            from kiln import camera_addon

            block[camera_addon.RESULT_KEY] = camera_addon.block(printer_name=printer_name, moment="snapshot", yours=True)
    return block


def keep_for(adapter: Any, printer_name: str | None, address: str, *, by: str) -> dict[str, Any]:
    """:func:`keep` for the printer a door was aimed at.  Raises :class:`NotKept` in words for the person."""
    route = route_for(adapter)
    if route is None:
        raise NotKept("Kiln has no camera to look for beside this printer, so there is nothing to keep. Run the camera check first.")
    name, host = _saved(printer_name, adapter)
    if not name:
        raise NotKept("This printer is not saved on this computer, so Kiln has nowhere to keep its camera. Save the printer first.")
    return keep(name, adapter, address, route, printer_host=host, by=by)


def pointer(adapter: Any, *, door: str = "tool") -> str:
    """One sentence for a printer with no camera Kiln can read whose model's camera is its own device, else ``""``.

    Reads only what this computer was already told about the model; asks
    nothing.
    """
    try:
        from kiln import _pro_camera_bridge

        route = Route.read(_pro_camera_bridge.kept_route(_model_of(adapter)))
    except Exception:  # noqa: BLE001 -- a pointer is a courtesy
        return ""
    if route is None or getattr(adapter, "external_camera", None) is not None:
        return ""
    said = route.switch_on.rstrip(". ")
    if door == "cli":
        return f"{said}, then run `{kiln_command('stream --check')}` and Kiln looks for it."
    return f'{said}, then call `webcam_stream` with action "check" and Kiln looks for it.'
