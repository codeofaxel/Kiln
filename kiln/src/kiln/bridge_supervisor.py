"""Keep the bridge process alive for as long as the run that started it.

When the bridge process dies, this supervisor starts it again, so the web app
can reach the printer without anyone typing ``kiln bridge start``; a print
already running carries on at the printer either way.

It supervises a manual ``kiln bridge start`` on any platform and
``kiln bridge enable`` on Windows.  On macOS and Linux ``enable`` hands the
bridge to launchd or systemd instead, so one bridge never has two supervisors.

After :data:`_MAX_RAPID_RESTARTS` consecutive short-lived runs the supervisor
stops and leaves its state file saying why, which ``kiln bridge status``
reports.  A run that lasted long enough to be healthy resets the count.

The loop itself (:func:`supervise`) takes its spawn, sleep and clock as
arguments, so tests run the restart policy without a real process or a real
second.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

from kiln import run_program

logger = logging.getLogger(__name__)

#: Where the supervisor records its state: a file of its own, apart from the
#: bridge's ``bridge.state``.
_SUPERVISOR_STATE = "~/.kiln/bridge.supervisor"

_FIRST_RETRY_S = 1.0
_MAX_RETRY_S = 60.0

#: A run at least this long counts as healthy; anything shorter counts against
#: the crash-loop budget.
_HEALTHY_RUN_S = 60.0

#: Consecutive short-lived runs restarted through before the supervisor stops
#: and records why.
_MAX_RAPID_RESTARTS = 5

# Verdicts from :func:`supervise` — why the loop returned.
STOPPED = "stopped"          # asked to stop (SIGTERM / `kiln bridge stop`)
CLEAN_EXIT = "clean-exit"    # the bridge exited 0; respect it, don't restart
GAVE_UP = "gave-up"          # crash loop; stopped and recorded the reason


# ---------------------------------------------------------------------------
# Supervisor state — read by `kiln bridge status`, written only here
# ---------------------------------------------------------------------------


def _state_path() -> str:
    return os.path.expanduser(_SUPERVISOR_STATE)


def read_supervisor_state() -> dict[str, Any]:
    """The supervisor's last-written state, or ``{}``.

    Never raises: a missing or truncated file reads as ``{}``.
    """
    try:
        with open(_state_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def update_supervisor_state(**fields: Any) -> None:
    """Merge *fields* into the supervisor state file (best-effort, never raises).

    Fields not named are kept.
    """
    try:
        state = read_supervisor_state()
        state.update(fields)
        path = _state_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh)
        os.replace(tmp, path)
    except OSError:
        pass


def clear_supervisor_state() -> None:
    """Remove the supervisor state file (best-effort).

    Called on a deliberate stop, never after a give-up, whose record stays for
    the next ``kiln bridge status``.
    """
    with contextlib.suppress(OSError):
        os.unlink(_state_path())


def supervisor_pid() -> int | None:
    """The pid recorded by a supervisor, or ``None``; whether it is alive is
    the caller's check."""
    pid = read_supervisor_state().get("pid")
    return pid if isinstance(pid, int) else None


# ---------------------------------------------------------------------------
# The restart policy
# ---------------------------------------------------------------------------


def supervise(
    *,
    spawn: Callable[[], Any],
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    should_continue: Callable[[], bool] = lambda: True,
    on_child: Callable[[Any], None] = lambda _child: None,
    record: Callable[..., None] = update_supervisor_state,
    max_rapid_restarts: int = _MAX_RAPID_RESTARTS,
    healthy_run_s: float = _HEALTHY_RUN_S,
) -> str:
    """Run the bridge, restarting it when it dies.  Returns a verdict constant.

    *spawn* returns a process handle exposing ``.pid`` and a blocking
    ``.wait()`` that yields the exit code — :class:`subprocess.Popen` in
    production, a fake in tests.  *on_child* is handed each new handle so the
    caller's signal handler can reach the live child and terminate it.

    Every dependency that touches the clock or the OS is an argument, so tests
    run the policy without a real process or a real second.
    """
    rapid_failures = 0
    delay = _FIRST_RETRY_S
    restarts = 0

    while should_continue():
        started = clock()
        child = spawn()
        on_child(child)
        logger.info("bridge supervisor: bridge running (pid %s)", getattr(child, "pid", "?"))
        code = child.wait()
        ran_for = clock() - started

        if not should_continue():
            # Asked to stop while the child was running; its exit is ours.
            return STOPPED
        if code == 0:
            # The bridge exited cleanly: it is not restarted.
            logger.info("bridge supervisor: bridge exited cleanly; not restarting")
            return CLEAN_EXIT

        if ran_for >= healthy_run_s:
            rapid_failures = 0
            delay = _FIRST_RETRY_S
        else:
            rapid_failures += 1

        if rapid_failures > max_rapid_restarts:
            logger.error(
                "bridge supervisor: bridge died %d times in a row within %.0fs "
                "of starting (last exit %s); not restarting again",
                rapid_failures, healthy_run_s, code,
            )
            record(gave_up=True, last_exit={"code": code, "at": time.time()},
                   restarts=restarts)
            return GAVE_UP

        restarts += 1
        logger.warning(
            "bridge supervisor: bridge exited %s after %.0fs; restarting in %.0fs",
            code, ran_for, delay,
        )
        record(restarts=restarts, last_exit={"code": code, "at": time.time()},
               gave_up=False)
        sleep(delay)
        delay = min(delay * 2, _MAX_RETRY_S)

    return STOPPED


# ---------------------------------------------------------------------------
# Production wiring
# ---------------------------------------------------------------------------


class _Runner:
    """Holds the live child so a signal handler can terminate it while
    ``child.wait()`` blocks."""

    def __init__(self) -> None:
        self._stop = False
        self._child: Any = None

    def keep_going(self) -> bool:
        return not self._stop

    def track(self, child: Any) -> None:
        self._child = child
        if self._stop:  # stop arrived between the check and the spawn
            self.terminate_child()

    def terminate_child(self) -> None:
        child = self._child
        if child is not None:
            with contextlib.suppress(Exception):
                child.terminate()

    def request_stop(self, *_signal_args: Any) -> None:
        self._stop = True
        self.terminate_child()


def _spawn_child() -> subprocess.Popen:
    """Start one bridge process, sharing our stdout/stderr.

    The caller (``kiln bridge start`` / the Windows login entry) already points
    those at ``~/.kiln/bridge.log``, so the bridge's log lines and the
    supervisor's restart lines land in one file in the order they happened.
    """
    return run_program.Popen([sys.executable, "-m", "kiln.bridge_client"])


def run_supervisor() -> None:
    """Blocking entry point: ``python -m kiln.bridge_supervisor``."""
    logging.basicConfig(level=logging.INFO)
    runner = _Runner()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError, OSError, AttributeError):
            signal.signal(sig, runner.request_stop)

    # A fresh run clears the last run's record, a give-up record included.
    clear_supervisor_state()
    update_supervisor_state(pid=os.getpid(), started=time.time(), restarts=0,
                            gave_up=False)
    verdict = STOPPED
    try:
        verdict = supervise(
            spawn=_spawn_child,
            should_continue=runner.keep_going,
            on_child=runner.track,
        )
    finally:
        # Only a give-up leaves its record behind, for the next
        # `kiln bridge status`; every other ending removes it.
        if verdict != GAVE_UP:
            clear_supervisor_state()


if __name__ == "__main__":
    run_supervisor()
