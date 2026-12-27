"""The person's own answer about sharing, and the switches that defer to it.

Two things an install can send on its own: the anonymous daily usage report
(:mod:`kiln.heartbeat`, ``KILN_TELEMETRY``) and anonymous print outcomes for
the shared learning loop (:mod:`kiln.community_sync`, ``KILN_COMMUNITY_OPT_IN``).
Each switch reads one of three settings:

* off (``false``, ``0``, ``no``, ``off``): nothing is sent, whatever the
  person said, because whoever set the environment decided.
* ``ask``: nothing is sent until the person turns sharing on
  (``kiln sharing on``).  A program that installs Kiln under rules requiring
  opt-in sets this, and :mod:`kiln.sharing_nudge` asks the person once.
* anything else, or unset: on, unless the person turned it off.

The answer is one choice covering both, kept in ``~/.kiln/sharing.json``.

One more choice lives in the same file, asked once on its own: whether to
share the printer routines Kiln reads from print files sliced for this
computer's printers (:mod:`kiln.sliced_routines`).  It is off until the
person says yes (``kiln sharing routines on``); no answer is no.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

TELEMETRY_ENV = "KILN_TELEMETRY"
COMMUNITY_ENV = "KILN_COMMUNITY_OPT_IN"
ASK = "ask"
_OFF = ("false", "0", "no", "off")


def store_path() -> Path:
    # Resolved at call time so HOME overrides (tests, sandboxes) work.
    return Path.home() / ".kiln" / "sharing.json"


def _read() -> dict:
    try:
        data = json.loads(store_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data: dict) -> None:
    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # The person's own answers, and their teams' keys: readable by them alone.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def keep(change: Callable[[dict], None]) -> None:
    """Have *change* change what is kept here, and write it, with no other
    writer in between: what one writer keeps is never undone by another that
    read the file a moment earlier, in this process or in another."""
    from kiln.file_lock import DEFAULT_WINDOWS_WAIT_S, exclusive_file_lock

    path = store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        with exclusive_file_lock(fd, timeout=DEFAULT_WINDOWS_WAIT_S):
            data = _read()
            change(data)
            _write(data)
    finally:
        os.close(fd)


def stored_answer() -> bool | None:
    """``True`` / ``False`` once the person has answered, else ``None``."""
    share = _read().get("share")
    return share if isinstance(share, bool) else None


def record_answer(share: bool, *, via: str) -> None:
    keep(lambda data: data.update({"share": bool(share), "answered_at": time.time(), "via": via}))


def setting(env: str) -> str:
    return os.environ.get(env, "").strip().lower()


def resolve(env: str) -> bool:
    """Whether the sender behind ``env`` may send, by the rules above."""
    value = setting(env)
    if value in _OFF:
        return False
    answer = stored_answer()
    if value == ASK:
        return answer is True
    return answer is not False


def waiting_for_an_answer() -> bool:
    """An ``ask`` install the person has not answered yet."""
    asks = any(setting(env) == ASK for env in (TELEMETRY_ENV, COMMUNITY_ENV))
    return asks and stored_answer() is None


def was_asked() -> bool:
    return bool(_read().get("asked_at"))


def mark_asked() -> None:
    keep(lambda data: data.update({"asked_at": time.time()}))


def routines_answer() -> bool | None:
    """The person's answer about sharing printer routines: ``True`` /
    ``False``, or ``None`` before they answer (which shares nothing)."""
    share = _read().get("routines")
    return share if isinstance(share, bool) else None


def record_routines_answer(share: bool, *, via: str) -> None:
    keep(lambda data: data.update({"routines": bool(share), "routines_answered_at": time.time(), "routines_via": via}))


def routines_asked() -> bool:
    return bool(_read().get("routines_asked_at"))


def mark_routines_asked() -> None:
    keep(lambda data: data.update({"routines_asked_at": time.time()}))
