"""A Kiln older than Kiln's servers accept updates itself.

Only Kiln's servers say an install must update
(:func:`kiln.version_check.required_update`).  When they have, this module
does the update without asking: it puts the required Kiln on this computer
(:func:`kiln.self_update.perform_upgrade`), then restarts Kiln and its bridge
onto it (:mod:`kiln.update_restart`), and the reply the person is reading
says so in one line.

It waits only for a print.  While any printer this computer knows is in a
job, or cannot be read, nothing is installed and nothing restarts; the reply
says the update will happen when the print ends, and a later reply does it.

Two processes run it:

* the MCP server an AI app started: :func:`kick` at its start, and
  :func:`install` so each reply can carry the line and finish the restart;
* Kiln's bridge on this computer, which has no reply to ride:
  :func:`bridge_tick`, called from its own loop, updates and then asks the
  bridge to start again.

It never runs on the shared hosted server, in a copy of Kiln another program
keeps up to date (``KILN_UPDATE_COMMAND``), in a copy that was not installed
as a package (a source checkout), or with ``KILN_OFFLINE`` set.  When an
update cannot be made here, the reply carries the one line that makes it by
hand.  Never raises.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: The structured key a reply carries the notice in, the key every update
#: notice uses (:data:`kiln.update_nudge.RESULT_KEY`).
RESULT_KEY = "kiln_update"

#: Where the update stands in this process.
IDLE = "idle"
WAITING = "waiting"  # a printer is in a job, or cannot be read
INSTALLING = "installing"
INSTALLED = "installed"  # on disk; the restart is the next reply's
DONE = "done"  # said, and restarting or owed (kiln.update_restart)
FAILED = "failed"
NOT_PUBLISHED = "not_published"  # required, and not available to download yet
ANOTHER_KILN = "another_kiln"  # another Kiln process on this computer is updating it
NOT_HERE = "not_here"  # this copy does not update itself

#: How often a reply asks the printers again while one holds the update.
_RECHECK_S = 60.0
#: How long after a failed update a reply may try once more.
_RETRY_S = 30 * 60.0
#: How often the bridge looks (:func:`bridge_tick`).
BRIDGE_TICK_S = 15 * 60.0

_SAY_NOTE = "Kiln is updating itself. Say the 'say' line once, before anything else; nothing needs a yes."
_WAIT_NOTE = (
    "Kiln will update itself when the print ends. Say the 'say' line once; do not call "
    "upgrade_kiln while a print is running."
)
_FAILED_NOTE = "Kiln could not update itself. Say the 'say' line once, before anything else."

_lock = threading.Lock()
_state = IDLE
_target = ""
_result: dict[str, Any] | None = None
_holding_names: list[str] = []
_checked_at = 0.0
_failed_at = 0.0
#: What this process has already said, so each line is said once.
_said: set[str] = set()


def _hosted() -> bool:
    from kiln.runtime_env import is_hosted_multitenant

    return is_hosted_multitenant()


def _offline() -> bool:
    return os.environ.get("KILN_OFFLINE", "").strip().lower() in ("1", "true", "yes", "on")


#: The folders an installer puts a package in.  A Kiln running from anywhere
#: else is a source folder, and an installer does not replace it.
_PACKAGE_FOLDERS = frozenset({"site-packages", "dist-packages"})


def installed_as_a_package() -> bool:
    """Whether the Kiln running here is an installed package that an
    installer can replace: it has package metadata, was not installed as an
    editable copy of a source folder, and runs from an installer's package
    folder."""
    try:
        import json
        from importlib import metadata

        import kiln
        from kiln.self_update import PACKAGE_NAME

        dist = metadata.distribution(PACKAGE_NAME)
        direct = ""
        for entry in dist.files or ():
            if entry.name == "direct_url.json":
                direct = Path(str(entry.locate())).read_text(encoding="utf-8")
                break
        if direct and (json.loads(direct).get("dir_info") or {}).get("editable"):
            return False
        running = Path(kiln.__file__).resolve().parent
        if not _PACKAGE_FOLDERS.intersection(running.parts):
            return False  # a source folder, even one with package metadata beside it
        installed = Path(str(dist.locate_file("kiln"))).resolve()
        return running == installed
    except Exception:  # noqa: BLE001 — a copy Kiln cannot place is not replaced
        return False


def updates_itself_here() -> bool:
    """Whether this copy of Kiln updates itself when its servers require it
    (see the module text for where it does not)."""
    try:
        from kiln.self_update import managed_update_command

        if _hosted() or _offline() or managed_update_command():
            return False
        return installed_as_a_package()
    except Exception:  # noqa: BLE001
        return False


def _required() -> dict[str, Any] | None:
    """The update Kiln's servers require that is not on this computer yet."""
    from kiln.version_check import required_update

    required = required_update()
    if required is None or required.get("restart_only"):
        return None
    return required


def owns(required: dict[str, Any] | None) -> bool:
    """Whether this module is handling *required*, so no other notice asks
    the person about it."""
    with _lock:
        if _state in (WAITING, INSTALLING, INSTALLED, DONE):
            return True  # this process's own update, the restart included
        state = _state
    if not required or required.get("restart_only"):
        # A copy on disk that is already the required one (another Kiln on
        # this computer installed it) is finished by the restart notice.
        return False
    if state in (NOT_PUBLISHED, ANOTHER_KILN):
        return True
    return updates_itself_here()


def _holding() -> tuple[list[str], list[str]]:
    """``(printing, not readable)`` on this computer now, with the prints
    Kiln started here that nobody has seen end."""
    from kiln import update_restart

    printing, unread = update_restart._holding()
    for name in update_restart.open_prints():
        if name not in printing:
            printing.append(name)
    return printing, unread


def _install(target: str) -> None:
    """Put the required Kiln on this computer.  Runs on its own thread."""
    global _state, _result, _failed_at, _checked_at  # noqa: PLW0603
    try:
        from kiln.self_update import perform_upgrade

        def _printing_now() -> bool:
            printing, unread = _holding()
            return bool(printing or unread)

        result = perform_upgrade(print_active=_printing_now)
    except Exception as exc:  # noqa: BLE001 — said as a line the person can run
        from kiln import plain_words

        logger.info("Kiln did not update itself: %s", plain_words.said(exc))
        result = {"ok": False, "status": "failed"}
    try:
        from kiln.daily_stats import record_update_nudge

        record_update_nudge("upgrade_attempted")
        if result.get("status") == "updated":
            record_update_nudge("upgrade_ok")
        elif result.get("status") == "deferred_active_print":
            record_update_nudge("upgrade_deferred")
        else:
            record_update_nudge("upgrade_failed")
    except Exception:  # noqa: BLE001 — a count never changes an update
        logger.debug("auto-update count skipped", exc_info=True)
    with _lock:
        _result = result
        status = result.get("status")
        if status == "updated":
            _state = INSTALLED
        elif status == "deferred_active_print":
            _state = WAITING
        elif status == "managed":
            _state = NOT_HERE
        elif status == "already_latest":
            # The servers require a version the installer could not find:
            # it is not available to download yet.  Said once, tried again later.
            _state = NOT_PUBLISHED
            _failed_at = time.monotonic()
        elif status == "busy":
            # Another Kiln on this computer is running the installer; looked
            # at again shortly, and its finished update is picked up then.
            _state = ANOTHER_KILN
            _checked_at = time.monotonic()
        else:
            _state = FAILED
            _failed_at = time.monotonic()


def begin(*, background: bool = True) -> str:
    """Start the required update unless a print holds it; the state reached.

    Safe to call again and again: one install runs at a time, a held update
    is looked at again no more than once a minute, and a failed one is tried
    again after half an hour.
    """
    global _state, _target, _holding_names, _checked_at  # noqa: PLW0603
    try:
        required = _required()
        if required is None:
            return _state
        if not updates_itself_here():
            with _lock:
                _state = NOT_HERE
            return NOT_HERE
        now = time.monotonic()
        with _lock:
            if _state in (INSTALLING, INSTALLED, DONE):
                return _state
            if _state in (WAITING, ANOTHER_KILN) and now - _checked_at < _RECHECK_S:
                return _state
            if _state in (FAILED, NOT_PUBLISHED) and now - _failed_at < _RETRY_S:
                return _state
            _checked_at = now
        printing, unread = _holding()
        with _lock:
            _target = str(required["target"])
            if printing or unread:
                _holding_names = printing or unread
                _state = WAITING
                return WAITING
            if _state == INSTALLING:
                return _state
            _state = INSTALLING
        if background:
            threading.Thread(target=_install, args=(_target,), name="kiln-auto-update", daemon=True).start()
        else:
            _install(_target)
        return _state
    except Exception:  # noqa: BLE001 — an update never breaks a call
        logger.debug("auto-update not started", exc_info=True)
        return _state


def kick() -> None:
    """For a server starting up: in the background, hear what Kiln's servers
    require of this install, then :func:`begin`.  Returns at once."""
    if _hosted() or _offline():
        return

    def _run() -> None:
        try:
            from kiln.version_check import required_heard_recently

            if not required_heard_recently():
                from kiln.account_plan import refresh_plan

                refresh_plan()
        except Exception:  # noqa: BLE001 — signed out or unanswered: nothing is required
            logger.debug("auto-update: the servers were not asked", exc_info=True)
        begin(background=False)

    try:
        threading.Thread(target=_run, name="kiln-auto-update-kick", daemon=True).start()
    except Exception:  # noqa: BLE001
        logger.debug("auto-update kick not started", exc_info=True)


def _why(required: dict[str, Any] | None) -> str:
    reason = str((required or {}).get("reason") or "").strip()
    if not reason:
        return ""
    return reason if reason.endswith((".", "!", "?")) else f"{reason}."


def _ride(inner: Any, block: dict[str, Any]) -> bool:
    from kiln.update_restart import _ride as ride

    return ride(inner, block)


def _say_once(inner: Any, key: str, block: dict[str, Any]) -> bool:
    if key in _said:
        return False
    if _ride(inner, block):
        _said.add(key)
        return True
    return False


def _at_reply(inner: Any, ctx: Any, name: str | None) -> None:
    """With each reply: start or continue the required update, say where it
    stands once, and finish an installed one with a restart."""
    global _state  # noqa: PLW0603
    try:
        if _hosted():
            return
        required = _required()
        with _lock:
            state, result, target = _state, _result, _target
        if required is None and state not in (INSTALLED,):
            return
        if state in (IDLE, WAITING, FAILED, NOT_PUBLISHED, ANOTHER_KILN):
            state = begin()
            with _lock:
                result, target = _result, _target
        base = {"required": True, "automatic": True, "latest": target}
        if required is not None:
            base["current"] = required["current"]
        if state == INSTALLING:
            why = _why(required)
            block = {
                **base,
                "say": f"Kiln {target} is required, so Kiln is updating itself now.",
                "note": _SAY_NOTE,
            }
            if why:
                block["why"] = why
            _say_once(inner, f"installing:{target}", block)
            return
        if state == WAITING:
            with _lock:
                names = list(_holding_names)
            where = f" on {', '.join(names)}" if names else ""
            _say_once(
                inner,
                f"waiting:{target}",
                {
                    **base,
                    "waiting_for_print": names,
                    "say": (
                        f"Kiln {target} is required. A print is running{where}, so Kiln will update "
                        "itself when it ends."
                    ),
                    "note": _WAIT_NOTE,
                },
            )
            return
        if state == INSTALLED and result is not None:
            from kiln.update_restart import after_update

            finished = after_update(result)
            block = {
                **base,
                "restart": finished.get("restart"),
                "restarting": finished.get("restart") == "now",
                "say": str(finished.get("message") or ""),
                "note": _SAY_NOTE,
            }
            # The restart is already scheduled or owed, whether or not this
            # reply could carry the line.
            _ride(inner, block)
            with _lock:
                _state = DONE
            return
        if state == NOT_PUBLISHED:
            _say_once(
                inner,
                f"not_published:{target}",
                {
                    **base,
                    "say": (
                        f"Kiln {target} is required, but it isn't available to download yet, so Kiln "
                        "can't update to it right now. Kiln tries again later by itself."
                    ),
                    "note": _SAY_NOTE,
                },
            )
            return
        if state == ANOTHER_KILN:
            _say_once(
                inner,
                f"another_kiln:{target}",
                {
                    **base,
                    "say": f"Kiln {target} is required, and another Kiln on this computer is updating it now.",
                    "note": _SAY_NOTE,
                },
            )
            return
        if state == FAILED:
            from kiln.self_update import update_line

            line = str((result or {}).get("command") or update_line())
            _say_once(
                inner,
                f"failed:{target}",
                {
                    **base,
                    "say": (
                        f"Kiln {target} is required, and Kiln could not update itself on this "
                        f"computer. Update it with `{line}`, then restart Kiln."
                    ),
                    "command": line,
                    "note": _FAILED_NOTE,
                },
            )
    except Exception:  # noqa: BLE001 — an update never breaks a reply
        logger.debug("auto-update notice not attached", exc_info=True)


def install(mcp: Any) -> bool:
    """Wrap the lowlevel handler so each reply can carry the update."""
    try:
        from kiln.mcp_compat import wrap_call_tool_result

        return bool(wrap_call_tool_result(mcp, _at_reply))
    except Exception:  # noqa: BLE001 — optional surface, never fatal
        logger.debug("auto-update hook not installed", exc_info=True)
        return False


def bridge_tick(*, restart: Any = None) -> str:
    """For Kiln's bridge, from its own loop: hear what the servers require,
    update when nothing is printing, then start the bridge again on the new
    Kiln.  Returns the state reached.

    *restart* starts the bridge again (the bridge passes its own way of
    doing that); without one the bridge is left running and the next Kiln
    start catches it up (:func:`kiln.update_restart.catch_up_bridge`).
    """
    global _state  # noqa: PLW0603
    try:
        if _hosted() or _offline():
            return _state
        from kiln.version_check import required_heard_recently

        if not required_heard_recently():
            try:
                from kiln.account_plan import refresh_plan

                refresh_plan()
            except Exception:  # noqa: BLE001 — unanswered: nothing is required
                logger.debug("bridge: the servers were not asked about this version", exc_info=True)
        state = begin(background=False)
        if state != INSTALLED:
            return state
        printing, unread = _holding()
        if printing or unread:
            return state  # installed; the restart waits for the print
        with _lock:
            _state = DONE
        logger.info("Kiln updated itself to %s; the bridge is starting again on it.", _target)
        if restart is not None:
            restart()
        return DONE
    except Exception:  # noqa: BLE001 — the bridge keeps running
        logger.debug("bridge auto-update skipped", exc_info=True)
        return _state


def _reset_for_tests() -> None:
    global _state, _target, _result, _holding_names, _checked_at, _failed_at  # noqa: PLW0603
    _state = IDLE
    _target = ""
    _result = None
    _holding_names = []
    _checked_at = 0.0
    _failed_at = 0.0
    _said.clear()
