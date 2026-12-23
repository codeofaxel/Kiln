"""After an update lands, Kiln restarts itself and its bridge, never mid-print.

``upgrade_kiln`` puts the new Kiln on disk, but the running Kiln keeps the
code it started with, and so does Kiln's bridge on this computer.  This module
finishes the update without anyone running a command:

* the MCP server an AI app started restarts itself the way ``restart_server``
  does (:func:`kiln.server._schedule_restart`), so the app keeps its
  connection;
* a running bridge is restarted the way ``kiln bridge restart`` does it
  (:func:`kiln.cli.bridge_commands.cycle_running_bridge`).

Never during a print.  While this process is watching a print
(:func:`kiln.watch_state.printers_watched_here`), or any printer it knows is
in a job, whoever started it (:func:`printers_in_a_job`, the check the
sibling-server cleanup makes), its restart waits and happens with a reply
after the printing ends.  A printer that cannot be read holds the restart
too, and the reply names it.  The bridge waits for all of that, and also
while a print Kiln started on this computer has not been seen ending in
Kiln's print records (:func:`open_prints`).  A bridge found behind the Kiln
on disk is caught up when the MCP server starts and on later replies, once
nothing is printing.

Nothing restarts on the shared hosted server, which is nobody's install, or
in a process other than the MCP server an AI app started (the bridge, the
terminal, a local web server).  When a restart cannot happen, or fails, the
reply carries the one line that finishes it by hand.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words

logger = logging.getLogger(__name__)

#: The structured key a reply carries the restart in, the same key the
#: update offer uses (:data:`kiln.update_nudge.RESULT_KEY`).
RESULT_KEY = "kiln_update"

#: How long after its start a print with no time estimate counts as open.
_OPEN_UNTIMED_S = 24 * 3600
#: A timed print counts as open until its estimate, times this, plus the
#: grace below: estimates run short, and a print ending unseen is not proof
#: the bridge is idle.
_OPEN_ESTIMATE_SLACK = 1.5
_OPEN_GRACE_S = 2 * 3600
#: How often a reply looks again at a bridge left waiting for a print.
_BRIDGE_RECHECK_S = 60.0
#: How often a reply asks the printers again while one of them holds a restart.
_PRINTERS_RECHECK_S = 60.0

#: How a bridge restart came out (:func:`restart_bridge`).
NOT_RUNNING = "not_running"
CURRENT = "current"
WAITING = "waiting"
RESTARTED = "restarted"
FAILED = "failed"

_BY_HAND = "Restart Kiln once (or your AI app) to finish, at a moment nothing is printing; it takes about ten seconds."
_RESTARTING_NOTE = (
    "Kiln is restarting itself to finish an update. Say the 'say' line once; the next "
    "Kiln call waits a few seconds while it starts, and this chat keeps its connection."
)
_BY_HAND_NOTE = "Kiln could not restart itself. Say the 'say' line once, before anything else."

_lock = threading.Lock()
#: Set by :func:`mark_serving` in the MCP server's own start.
_serving = False
#: A restart this process owes once nothing it watches is printing:
#: ``{"version": ..., "bridge": bool}``.
_owed: dict[str, Any] | None = None
#: The version a scheduled restart was to finish, when the restart failed.
_failed: str | None = None
#: When a reply last looked at a bridge left waiting, and whether one is.
_bridge_waiting = False
_bridge_checked_at = 0.0
#: When the printers last held a restart (one in a job, or not readable).
_printers_held_at = 0.0


def mark_serving() -> None:
    """Declare this process the MCP server an AI app started.  Called by
    :func:`kiln.server.main` just before it serves."""
    global _serving  # noqa: PLW0603
    _serving = True


def _hosted() -> bool:
    from kiln.runtime_env import is_hosted_multitenant

    return is_hosted_multitenant()


def watched_prints() -> list[str]:
    """The printers this process is watching a print on now."""
    from kiln.watch_state import printers_watched_here

    return printers_watched_here()


def printers_in_a_job() -> tuple[list[str], list[str]]:
    """``(in a job, not readable)``: every printer this process knows that is
    printing, paused or otherwise in a job now, whoever started it, asked one
    by one (:func:`kiln.serve_siblings.printing_now`), and those it could not
    read.  A printer list that cannot be read is one entry in the second."""
    from kiln.serve_siblings import printing_now

    found = printing_now()
    unread = [str(n) for n in found.get("unknown_names") or []]
    if found.get("unknown") and not unread:
        unread = ["Kiln's printers"]
    return [str(n) for n in found.get("active_names") or []], unread


def _holding() -> tuple[list[str], list[str]]:
    """What holds a restart now: ``(printing, not readable)``, the prints
    this process watches first."""
    global _printers_held_at  # noqa: PLW0603
    watching = watched_prints()
    printing, unread = printers_in_a_job()
    if unread or any(p not in watching for p in printing):
        _printers_held_at = time.monotonic()
    return watching + [p for p in printing if p not in watching], unread


def _waiting_words(version: str, printing: list[str], unread: list[str], who: str) -> str:
    """The reply's sentence for a restart that waits for the printers."""
    if printing:
        return (
            f"Kiln is updated to {version}. A print is running on {', '.join(printing)}, so "
            f"{who} will restart after it finishes, the next time Kiln is used; that takes "
            "a few seconds."
        )
    return (
        f"Kiln is updated to {version}. Kiln could not check that {', '.join(unread)} is not "
        f"printing, so {who} will restart once it can, the next time Kiln is used. To finish "
        "sooner, restart Kiln yourself at a moment nothing is printing."
    )


def open_prints(now: float | None = None) -> list[str]:
    """Printers with a print Kiln started on this computer that no Kiln
    process has yet seen end, read from Kiln's print records (never from the
    printers).  A record past its time is not counted: see
    :data:`_OPEN_UNTIMED_S`."""
    stamp = time.time() if now is None else now
    try:
        from kiln.persistence import get_db

        rows = get_db().list_unresolved_outcomes(limit=50)
    except Exception:  # noqa: BLE001 — unreadable records name no print
        logger.debug("print records unreadable", exc_info=True)
        return []
    names: list[str] = []
    for row in rows:
        if row.get("outcome") != "pending":
            continue
        try:
            started = float(row.get("created_at") or 0.0)
            estimate = float(row.get("estimated_seconds") or 0.0)
        except (TypeError, ValueError):
            continue
        horizon = (
            started + estimate * _OPEN_ESTIMATE_SLACK + _OPEN_GRACE_S
            if estimate > 0
            else started + _OPEN_UNTIMED_S
        )
        name = str(row.get("printer_name") or "")
        if stamp < horizon and name and name not in names:
            names.append(name)
    return names


def _bridge_state() -> dict[str, Any]:
    from kiln.bridge_client import read_bridge_state

    return read_bridge_state()


def bridge_running() -> bool:
    """Whether Kiln's bridge runs on this computer now."""
    try:
        from kiln.proc_alive import pid_alive

        return pid_alive(_bridge_state().get("pid"), unknown=False)
    except Exception:  # noqa: BLE001 — a bridge Kiln cannot see is not restarted
        return False


def _bridge_behind(installed: str, *, strict: bool) -> bool:
    """Whether the running bridge is on an older Kiln than *installed*.  A
    bridge that never wrote its version is behind only when not *strict*:
    right after an update every running bridge started before it."""
    from kiln.version_check import is_newer

    running = str(_bridge_state().get("version") or "").strip()
    if not running:
        return not strict
    return is_newer(installed, running)


def restart_bridge(
    installed: str, *, strict: bool, holding: tuple[list[str], list[str]] | None = None,
) -> str:
    """Restart a running bridge onto *installed* unless something is printing.

    Returns :data:`RESTARTED`, :data:`WAITING` (a print is running or open,
    or a printer could not be read), :data:`CURRENT`, :data:`NOT_RUNNING` or
    :data:`FAILED`.  *strict*: see :func:`_bridge_behind`.  *holding* is what
    :func:`_holding` just answered, when the caller asked.  Never raises.
    """
    global _bridge_waiting  # noqa: PLW0603
    if _hosted() or not installed:
        return NOT_RUNNING
    try:
        from kiln.file_lock import exclusive_file_lock

        lock_path = Path.home() / ".kiln" / "bridge_restart.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        # Several Kiln servers can start at once; the first restarts the
        # bridge, and the rest find it restarted (its old process gone).
        with open(lock_path, "a+b") as fh, exclusive_file_lock(fh, timeout=30.0):
            if not bridge_running():
                return NOT_RUNNING
            if not _bridge_behind(installed, strict=strict):
                return CURRENT
            printing, unread = holding if holding is not None else _holding()
            if printing or unread or open_prints():
                _bridge_waiting = True
                return WAITING
            from kiln.cli.bridge_commands import cycle_running_bridge

            restarted = cycle_running_bridge()
        _bridge_waiting = False
        return RESTARTED if restarted else NOT_RUNNING
    except Exception as exc:  # noqa: BLE001 — said as a line the person can run
        logger.info("Kiln's bridge was not restarted: %s", _plain_words.said(exc))
        return FAILED


def _can_restart_self() -> bool:
    """Whether this process can restart itself: the MCP server an AI app
    started, off the hosted server, with a program to restart into."""
    if not _serving or _hosted():
        return False
    srv = sys.modules.get("kiln.server")
    if srv is None:
        return False
    try:
        argv, _relaunch, _note = srv._restart_exec_target(dict(os.environ))
    except Exception:  # noqa: BLE001
        return False
    return bool(argv) and os.path.isfile(argv[0]) and os.access(argv[0], os.X_OK)


def _note_failed(version: str) -> None:
    global _failed  # noqa: PLW0603
    with _lock:
        _failed = version


def _restart_self(version: str) -> None:
    srv = sys.modules["kiln.server"]
    srv._schedule_restart(on_failure=lambda _exc: _note_failed(version))


def _bridge_words(bridge: str) -> str:
    """What to add about the bridge when Kiln's own sentence does not say it."""
    if bridge == FAILED:
        from kiln.cli_command import kiln_command

        return (
            " Kiln's bridge on this computer didn't restart, so it's still on the older "
            f"version; restart it once with `{kiln_command('bridge restart')}`."
        )
    if bridge == WAITING:
        return " Kiln's bridge on this computer restarts onto it once nothing is printing."
    return ""


def after_update(result: dict[str, Any]) -> dict[str, Any]:
    """Finish an update ``upgrade_kiln`` just made: restart now, after the
    print this process is watching, or say the line that does it by hand.

    *result* is :func:`kiln.self_update.perform_upgrade`'s; only an
    ``updated`` one changes.  Adds ``restart`` (``"now"``,
    ``"after_print"`` or ``"by_hand"``) and rewrites ``message``, which still
    names anything the update left behind.
    """
    out = _finish_update(result)
    lost = str(result.get("left_behind") or "")
    if lost and out is not result:
        out["message"] = f"{out['message']} {lost}"
    return out


def _finish_update(result: dict[str, Any]) -> dict[str, Any]:
    version = str(result.get("installed") or "")
    if result.get("status") != "updated" or not version or _hosted():
        return result
    global _owed  # noqa: PLW0603
    out = dict(result)
    printing, unread = _holding()
    bridge = restart_bridge(version, strict=False, holding=(printing, unread))
    if (printing or unread) and _can_restart_self():
        with _lock:
            _owed = {"version": version}
        who = "Kiln and its bridge on this computer" if bridge == WAITING else "Kiln"
        out.update(
            restart="after_print",
            restart_required=False,
            message=_waiting_words(version, printing, unread, who),
        )
        return out
    if _can_restart_self():
        _restart_self(version)
        along = ", along with its bridge on this computer" if bridge == RESTARTED else ""
        out.update(
            restart="now",
            restart_required=False,
            message=(
                f"Kiln is updated to {version} and restarting now{along}; it will be back in a "
                f"few seconds.{_bridge_words(bridge)}"
            ),
        )
        return out
    bridge_said = " Kiln's bridge on this computer has restarted onto it." if bridge == RESTARTED else ""
    out.update(
        restart="by_hand",
        restart_required=True,
        message=f"Kiln is updated to {version}. {_BY_HAND}{bridge_said}{_bridge_words(bridge)}",
    )
    return out


def finish_on_disk(version: str) -> str:
    """Restart this process onto *version*, already on disk.

    For a Kiln the servers require that was updated but not restarted.
    Returns ``"now"`` (scheduled), ``"after_print"`` (owed until no printer
    is printing and every printer can be read) or ``""`` when it cannot
    restart itself.
    """
    global _owed  # noqa: PLW0603
    if not version or not _can_restart_self():
        return ""
    printing, unread = _holding()
    if printing or unread:
        with _lock:
            _owed = {"version": version}
        return "after_print"
    restart_bridge(version, strict=False, holding=(printing, unread))
    _restart_self(version)
    return "now"


def _ride(inner: Any, block: dict[str, Any]) -> bool:
    """Put *block* on the reply *inner*; whether it landed."""
    from kiln.local_stage import _result_as_dict
    from kiln.mcp_compat import result_structured_content, set_result_structured_content

    sc = result_structured_content(inner)
    sc = dict(sc) if isinstance(sc, dict) else (_result_as_dict(inner) or {})
    if not sc or RESULT_KEY in sc:
        return False  # nothing to ride on, or already carrying a notice
    sc[RESULT_KEY] = block
    set_result_structured_content(inner, sc)
    return True


def _at_reply(inner: Any, ctx: Any, name: str | None) -> None:
    """With each reply: say a restart that failed, carry out a restart owed
    once nothing is printing, or catch up a bridge left waiting."""
    global _owed, _failed, _bridge_checked_at  # noqa: PLW0603
    try:
        if _hosted():
            return
        with _lock:
            failed, owed = _failed, _owed
        if failed:
            said = f"Kiln is updated to {failed} but couldn't restart itself. {_BY_HAND}"
            if _ride(inner, {"restarting": False, "say": said, "note": _BY_HAND_NOTE}):
                with _lock:
                    _failed = None
            return
        if owed is not None:
            if watched_prints():
                return
            if time.monotonic() - _printers_held_at < _PRINTERS_RECHECK_S:
                return
            printing, unread = _holding()
            if printing or unread:
                return
            version = owed["version"]
            if not _can_restart_self():
                said = f"Kiln is updated to {version}. {_BY_HAND}"
                if _ride(inner, {"restarting": False, "say": said, "note": _BY_HAND_NOTE}):
                    with _lock:
                        _owed = None
                return
            bridge = restart_bridge(version, strict=False, holding=(printing, unread))
            along = ", along with its bridge on this computer" if bridge == RESTARTED else ""
            said = (
                f"The print has finished, so Kiln is restarting now to finish updating to "
                f"{version}{along}; it will be back in a few seconds."
                f"{_bridge_words(bridge)}"
            )
            if _ride(inner, {"restarting": True, "say": said, "note": _RESTARTING_NOTE}):
                with _lock:
                    _owed = None
                _restart_self(version)
            return
        if _bridge_waiting and time.monotonic() - _bridge_checked_at >= _BRIDGE_RECHECK_S:
            _bridge_checked_at = time.monotonic()
            catch_up_bridge()
    except Exception:  # noqa: BLE001 — a restart never breaks a reply
        logger.debug("update restart not attached", exc_info=True)


def catch_up_bridge() -> str:
    """Restart a running bridge that is on an older Kiln than this one on
    disk, unless something is printing (:func:`restart_bridge`)."""
    try:
        from kiln.version_check import installed_version

        installed = installed_version()
    except Exception:  # noqa: BLE001
        installed = None
    return restart_bridge(installed or "", strict=True)


def kick_bridge_catch_up() -> None:
    """:func:`catch_up_bridge` in the background, for a server starting up."""
    if _hosted():
        return
    threading.Thread(target=catch_up_bridge, name="kiln-bridge-catch-up", daemon=True).start()


def install(mcp: Any) -> bool:
    """Wrap the lowlevel handler so each reply can carry a restart."""
    try:
        from kiln.mcp_compat import wrap_call_tool_result

        return bool(wrap_call_tool_result(mcp, _at_reply))
    except Exception:  # noqa: BLE001 — optional surface, never fatal
        logger.debug("update restart hook not installed", exc_info=True)
        return False


def _reset_for_tests() -> None:
    global _serving, _owed, _failed, _bridge_waiting, _bridge_checked_at, _printers_held_at  # noqa: PLW0603
    _serving = False
    _owed = None
    _failed = None
    _bridge_waiting = False
    _bridge_checked_at = 0.0
    _printers_held_at = 0.0
