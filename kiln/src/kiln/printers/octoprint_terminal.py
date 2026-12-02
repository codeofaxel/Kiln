"""Ask a printer behind OctoPrint one question and read its answer.

``None`` whenever the answer could not be read: it is never guessed at.
"""

from __future__ import annotations

import json
import logging
import re
import ssl
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

__all__ = ["ask_printer"]

FEED_OPEN_S = 10.0
RECEIVE_S = 2.0
QUEUE_QUIET_S = 120.0
REPLY_QUIET_S = 20.0
MAX_WAIT_S = 30 * 60.0


def _feed_url(host: str) -> str:
    url = host.rstrip("/")
    if url.startswith("https://"):
        url = "wss://" + url[len("https://") :]
    elif url.startswith("http://"):
        url = "ws://" + url[len("http://") :]
    return f"{url}/sockjs/websocket"


def _open_feed(url: str, verify_ssl: bool) -> Any:
    from websockets.sync.client import connect

    context = None
    if url.startswith("wss://") and not verify_ssl:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return connect(url, ssl=context, open_timeout=FEED_OPEN_S)


def _message(raw: Any) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _wait_until_live(feed: Any, clock: Callable[[], float]) -> bool:
    """Whether the feed is ready."""
    deadline = clock() + FEED_OPEN_S
    while clock() < deadline:
        try:
            raw = feed.recv(timeout=RECEIVE_S)
        except TimeoutError:
            continue
        if "history" in _message(raw):
            return True
    return False


def _collect_reply(feed: Any, command: str, clock: Callable[[], float]) -> str | None:
    """The printer's answer to *command*, or ``None``."""
    went_out = re.compile(r"^Send:\s*(?:N\d+\s+)?" + re.escape(command) + r"\s*(?:\*\d+)?\s*$")
    asked = False
    reply: list[str] = []
    last_line = clock()
    give_up = clock() + MAX_WAIT_S
    while clock() < give_up:
        if clock() - last_line > (REPLY_QUIET_S if asked else QUEUE_QUIET_S):
            return None
        try:
            raw = feed.recv(timeout=RECEIVE_S)
        except TimeoutError:
            continue
        current = _message(raw).get("current")
        logs = current.get("logs") if isinstance(current, dict) else None
        for line in logs if isinstance(logs, list) else []:
            if not isinstance(line, str):
                continue
            last_line = clock()
            if not asked:
                asked = bool(went_out.match(line))
            elif line.startswith("Recv:"):
                said = line[len("Recv:") :].strip()
                if said.lower().startswith("ok"):
                    return "\n".join(reply)
                reply.append(said)
    return None


def ask_printer(
    *,
    host: str,
    post: Callable[..., Any],
    command: str,
    verify_ssl: bool = True,
    open_feed: Callable[[str, bool], Any] | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> str | None:
    """What the printer answered to *command*, or ``None`` when it could not be read."""
    try:
        login = post("/api/login", json={"passive": True}).json()
        who = f"{login['name']}:{login['session']}"
    except Exception as exc:  # noqa: BLE001 -- no sign-in, no feed, no answer
        logger.debug("OctoPrint feed sign-in not made: %s", exc)
        return None
    try:
        feed = (open_feed or _open_feed)(_feed_url(host), verify_ssl)
    except Exception as exc:  # noqa: BLE001
        logger.debug("OctoPrint feed not opened: %s", exc)
        return None
    try:
        feed.send(json.dumps({"auth": who}))
        if not _wait_until_live(feed, clock):
            return None
        post("/api/printer/command", json={"commands": [command]})
        return _collect_reply(feed, command, clock)
    except Exception as exc:  # noqa: BLE001
        logger.debug("OctoPrint feed lost before the answer: %s", exc)
        return None
    finally:
        try:
            feed.close()
        except Exception:  # noqa: BLE001
            logger.debug("OctoPrint feed did not close cleanly", exc_info=True)
