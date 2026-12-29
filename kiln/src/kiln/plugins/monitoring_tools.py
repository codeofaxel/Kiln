"""Print monitoring tools plugin — canonical implementations.

Extracts vision monitoring, background print watching, and first-layer
monitoring MCP tools from server.py into a focused plugin module.

The ``_PrintWatcher`` class and its supporting state (``_PHASE_HINTS``,
``_detect_phase``) live here.  The server.py stubs redirect to these
plugin copies via the dedup proxy and re-export mechanism.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` —
no manual imports needed.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import secrets
import tempfile
import threading
import time
from typing import Any

from kiln import plain_words as _plain_words
from kiln import print_keeping
from kiln.auto_record_hook import clear_cancel_intent
from kiln.errors import HostedUnavailableError
from kiln.events import EventType
from kiln.print_figures import REPLY_KEY, report_of
from kiln.print_start_verdict import resolve_print_start
from kiln.quoted_text import fence
from kiln.tool_annotations import destructive, read_only
from kiln.tool_results import unwrap_tool_result

_logger = logging.getLogger(__name__)

# Raised when Kiln is asked to command a machine it is not driving.
from kiln.printers.bambu_pauses import pause_kind_of  # noqa: E402
from kiln.printers.base import (  # noqa: E402
    PRINT_OVER_STATES,
    UNANSWERED_WATCH_S,
    NothingBehind,
    PrinterEngagementError,
    nothing_behind,
    outcome_printer_name,
    silence_in_words,
    why_it_stopped,
)
from kiln.printers.job_identity import SeenAs  # noqa: E402
from kiln.printers.progress_motion import (  # noqa: E402
    COUNTERS_STILL_SECONDS,
    ProgressClock,
    normalize_job_label,
    sample_from,
    stall_threshold_seconds,
)

# ---------------------------------------------------------------------------
# Timelapse frame store — ~/.kiln/timelapses/<watch_id>/
# ---------------------------------------------------------------------------

_TIMELAPSES_ROOT = "~/.kiln/timelapses"

#: Said when frames cannot be saved from here.  A refusal that does not name
#: where the thing DOES work reads as Kiln being broken.
_HOSTED_REFUSAL = (
    "Timelapse frames are not saved on the hosted Kiln API: they are "
    "captured by the machine that watches your printer, and this server "
    "keeps no per-account copy of them. Run this from your local Kiln "
    "install, where the camera and the frames are."
)


def _timelapse_root() -> str:
    """The timelapse-frame root — the one place this module resolves it.

    Refuses on the hosted multi-tenant deploy.  Frames are photographs of
    one caller's printer and parts, and the hosted server runs ONE
    ``~/.kiln`` for every customer with no persistent volume: whatever
    landed there would sit on a disk shared with every other tenant until
    the next deploy discarded it.  Watching a print stays ungated — only
    saving frames to this box refuses.

    Raises :class:`~kiln.errors.HostedUnavailableError` so ``watch_print``
    catches it explicitly and the refusal reaches the caller as a stated
    reason, not an "unexpected error".
    """
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        raise HostedUnavailableError(_HOSTED_REFUSAL)
    return os.path.expanduser(_TIMELAPSES_ROOT)


def _timelapse_dir(watch_id: str) -> str:
    """Return the frames directory for *watch_id*, inside the root.

    ``watch_id`` is server-generated today (``secrets.token_hex``), but
    this resolver must not depend on that staying true — a caller-supplied
    id would otherwise select a directory outside the library.  Same
    resolved-path comparison as the design library: the resolved parent is
    the property actually wanted, and it holds for spellings a blocklist
    misses, for symlinks, and for macOS's /var aliasing.
    """
    root = _timelapse_root()
    if not isinstance(watch_id, str) or not watch_id.strip():
        raise ValueError("watch_id must be a non-empty name")
    real_root = os.path.realpath(root)
    target = os.path.realpath(os.path.join(real_root, watch_id))
    if os.path.dirname(target) != real_root or target == real_root:
        raise ValueError(
            f"watch_id must be a simple name, not a path: {watch_id!r}"
        )
    return target

# ---------------------------------------------------------------------------
# Phase hints — guidance shown to agents during snapshot-based monitoring
# ---------------------------------------------------------------------------

_PHASE_HINTS: dict[str, list[str]] = {
    "first_layers": [
        "Check bed adhesion — first layer should be firmly stuck",
        "Look for warping at corners or edges lifting from bed",
        "Verify extrusion is consistent (no gaps or blobs)",
    ],
    "mid_print": [
        "Check for spaghetti — filament not adhering to previous layers",
        "Look for layer shifting (misaligned layers)",
        "Check for stringing between features",
    ],
    "final_layers": [
        "Check for cooling artifacts on overhangs",
        "Look for stringing or blobs on fine details",
        "Verify top surface is smooth and complete",
    ],
    "unknown": [
        "Verify print is progressing normally",
        "Check for any visible defects",
    ],
}


def _detect_phase(completion: float | None) -> str:
    """Classify print phase from completion percentage."""
    if completion is None or completion < 0:
        return "unknown"
    if completion < 10:
        return "first_layers"
    if completion > 90:
        return "final_layers"
    return "mid_print"


# ---------------------------------------------------------------------------
# _PrintWatcher — background thread that monitors a running print
# ---------------------------------------------------------------------------


#: Finished first-layer monitors kept for ``first_layer_status`` to read.  A
#: finished monitor holds its snapshots -- base64 images included -- until
#: someone asks for them, and a caller that never asks must not grow the
#: process without bound.  The oldest finished monitors go first.
_MAX_FINISHED_MONITORS = 16


def _file_monitor(monitor_id: str, monitor: object) -> None:
    """File *monitor* for ``first_layer_status``, retiring the oldest finished ones."""
    import kiln.server as _srv

    monitors = _srv._first_layer_monitors
    finished = [
        mid
        for mid, filed in list(monitors.items())
        if getattr(filed, "result", lambda: None)() is not None
    ]
    for mid in finished[: max(0, len(finished) - _MAX_FINISHED_MONITORS + 1)]:
        monitors.pop(mid, None)
    monitors[monitor_id] = monitor


def _launch_first_layer_monitor(
    adapter: object,
    printer_name: str,
    *,
    delay: int,
    checks: int,
    interval: int,
    auto_pause: bool,
) -> dict:
    """Start a first-layer monitor on its own thread and file it.

    Raises whatever stops the monitor from starting.  The caller has already
    started the print, so it reports that as a warning, never as a failure.
    """
    import kiln.server as _srv
    from kiln.print_monitor import FirstLayerMonitor, MonitorPolicy

    policy = MonitorPolicy(
        first_layer_delay_seconds=delay,
        first_layer_check_count=checks,
        first_layer_interval_seconds=interval,
        auto_pause_on_failure=auto_pause,
    )
    try:
        bus = _srv._get_event_bus()
    except Exception:  # noqa: BLE001 — events are optional; the monitor still runs
        bus = None
    monitor = FirstLayerMonitor(adapter, printer_name, policy=policy, event_bus=bus)
    monitor.start()
    monitor_id = secrets.token_hex(6)
    _file_monitor(monitor_id, monitor)
    return {
        "monitor_id": monitor_id,
        "monitor_status": "started",
        "first_layer_policy": policy.to_dict(),
    }


def _print_figures(adapter: Any) -> dict[str, Any]:
    """The print's material, cost and time as a reply carries them
    (:mod:`kiln.print_figures`); empty when the printer cannot be read."""
    from kiln.printers.base import read_status

    try:
        state, job = read_status(adapter)
    except Exception:  # noqa: BLE001 — a watch never fails on its print's figures
        _logger.debug("watch: print figures not read", exc_info=True)
        return {}
    return {REPLY_KEY: report_of(adapter, state, job).to_dict()}


class _PrintWatcher:
    """Background thread that monitors a running print.

    Polls printer state and captures snapshots in a daemon thread so
    that the MCP tool can return immediately.  Use :meth:`status` to
    read current progress and :meth:`stop` to cancel monitoring.
    """

    def __init__(
        self,
        watch_id: str,
        adapter: Any,
        printer_name: str,
        *,
        snapshot_interval: int = 60,
        max_snapshots: int = 5,
        timeout: int = 7200,
        poll_interval: int = 15,
        event_bus: Any | None = None,
        stall_timeout: int = 600,
        save_to_disk: bool = False,
        save_dir: str | None = None,
        cancel_at_percent: float = 0.0,
    ) -> None:
        self._watch_id = watch_id
        self._adapter = adapter
        self._printer_name = printer_name
        self._snapshot_interval = snapshot_interval
        self._max_snapshots = max_snapshots
        self._timeout = timeout
        self._poll_interval = poll_interval
        self._event_bus = event_bus
        self._stall_timeout = stall_timeout
        self._save_to_disk = save_to_disk
        self._cancel_at_percent = cancel_at_percent

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._snapshots: list[dict] = []
        self._progress_log: list[dict] = []
        self._snapshot_failures: int = 0
        self._result: dict | None = None
        self._outcome: str = "running"
        #: Whether this watch has read the printer printing: it can start on
        #: one that only still shows its last job.
        self._seen_running = False
        self._start_time: float = 0.0
        # When this watch last heard from the printer (``None`` until it has),
        # and whether the printer has stopped answering since.
        self._heard_at: float | None = None
        self._silent = False
        # Whether the printer's own program says it has no printer.
        self._gone = NothingBehind()
        # The print this watch is on.
        self._watching = SeenAs()
        # Why the last cancel this watch asked for was not confirmed, and when
        # to ask again.
        self._cancel_trouble: str | None = None
        # What a printer that can't cancel said it did, when it paused instead.
        self._paused_instead: str | None = None
        self._cancel_again_at: float = 0.0
        self._thread: threading.Thread | None = None
        self._prev_snapshot_hash: str | None = None
        # Raw observability counter: how many consecutive snapshot
        # captures have produced an identical hash to the previous
        # frame.  Counter is a measurement only — downstream
        # subscribers decide what threshold means "camera frozen".
        self._consecutive_static_frames: int = 0
        self._save_dir: str | None = None
        if self._save_to_disk:
            # The caller (watch_print) resolves the directory up front so the
            # hosted refusal fires before a thread starts; resolving here too
            # keeps any direct constructor use behind the same guard.
            self._save_dir = save_dir or _timelapse_dir(watch_id)

    # -- public API --------------------------------------------------------

    def start(self) -> None:
        """Start the background monitoring thread.

        Captures the current Python context (incl. :data:`kiln.events.
        current_actor_context`) via :func:`contextvars.copy_context` and
        runs the watcher body inside it, so events published from the
        background thread carry the caller's ambient actor metadata
        (caller tier, tenant id, etc.) instead of falling off the
        thread boundary.
        """
        self._start_time = time.time()
        # Snapshot the caller's context at start-time so the watcher
        # thread sees the same ContextVar values the caller saw.  Python
        # ContextVars do not auto-propagate across thread boundaries.
        ctx = contextvars.copy_context()
        self._thread = threading.Thread(
            target=lambda: ctx.run(self._run),
            name=f"print-watcher-{self._watch_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> dict:
        """Signal the watcher thread to stop and return final state."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._lock:
            if self._result is not None:
                return self._with_ending_question(self._result)
            elapsed = round(time.time() - self._start_time, 1)
            return {
                "success": True,
                "watch_id": self._watch_id,
                "outcome": "stopped",
                "elapsed_seconds": elapsed,
                "progress_log": list(self._progress_log[-20:]),
                "snapshots": list(self._snapshots),
                "snapshot_failures": self._snapshot_failures,
            }

    def status(self) -> dict:
        """Return current watcher state (thread-safe snapshot)."""
        with self._lock:
            elapsed = round(time.time() - self._start_time, 1)
            data: dict[str, Any] = {
                "watch_id": self._watch_id,
                "printer_name": self._printer_name,
                "outcome": self._outcome,
                "elapsed_seconds": elapsed,
                "snapshots_collected": len(self._snapshots),
                "snapshot_failures": self._snapshot_failures,
                "progress_log": list(self._progress_log[-20:]),
                "snapshots": list(self._snapshots),
                "finished": self._result is not None,
                "result": self._result,
            }
        if data["result"] is not None:
            data["result"] = self._with_ending_question(data["result"])
        elif self._silent and self._heard_at is not None:
            silent_for = time.time() - self._heard_at
            data["out_of_contact_seconds"] = round(silent_for)
            data["message"] = f"{self._gone.because} Kiln keeps looking." if self._gone.since is not None else (
                f"Kiln hasn't been able to reach the printer for {silence_in_words(silent_for)}, so this is the last "
                "it heard. The print may still be running. Kiln keeps trying."
            )
        elif self._cancel_trouble is not None:
            data["message"] = f"{self._cancel_trouble} Kiln keeps trying. To stop it now, use the printer's own screen."

        # The print's material, cost and time (outside the lock: asks the
        # printer), or what they were when the watch saw the print end.  A
        # printer that has stopped answering is not asked again to say so.
        at_the_end = (data["result"] or {}).get(REPLY_KEY) or {}
        if at_the_end.get("ended"):
            data[REPLY_KEY] = at_the_end
        elif not self._silent:
            data.update(_print_figures(self._adapter))
        return data

    # -- internal ----------------------------------------------------------

    #: Watch outcomes whose ending can owe the person a question.
    _ENDINGS_THAT_ASK = frozenset({"failed", "auto_cancelled", "cancelling", "unknown"})

    def _with_ending_question(self, result: dict) -> dict:
        """*result* with the one question its ending owes the person
        (:mod:`kiln.ending_question`), read when the result is read: the
        print's row may settle after the watch notices the ending.  A print
        that finished owes none of its own and carries the one waiting about
        its printer, when there is one.  Never raises."""
        finished = result.get("outcome") == "completed"
        if "ask_the_person" in result or result.get("out_of_contact") or result.get("another_print"):
            return result
        if not (finished or result.get("outcome") in self._ENDINGS_THAT_ASK):
            return result
        try:
            from kiln import ending_question
            from kiln.printers.base import outcome_printer_name

            ending_question.attach(
                result, outcome_printer_name(self._adapter),
                cancelling=not finished and result.get("outcome") not in ("failed", "unknown"),
                ending_can_owe=not finished,
            )
        except Exception:  # noqa: BLE001
            _logger.debug("watch: ending question not attached", exc_info=True)
        return result

    #: Endings of the PRINT, or on their way to one: nothing is left to watch.
    _PRINT_IS_OVER = frozenset({"completed", "cancelled", "auto_cancelled", "cancelling", "unknown"})

    def _nobody_watching(self, result: dict) -> str | None:
        """What a watch that ends before its print does has to say: that it
        has ended, what else in Kiln is still watching, and how to watch
        again.  ``None`` when the print itself is over."""
        outcome = result.get("outcome")
        going = result.get("out_of_contact") or result.get("another_print")
        if not going and (outcome in self._PRINT_IS_OVER or outcome == "failed"):
            return None
        try:
            from kiln.watch_state import still_watching

            others = still_watching(self._printer_name, adapter=self._adapter, besides=self)
        except Exception:  # noqa: BLE001 — a reader that fails claims no watcher
            _logger.debug("watch: other watchers not read", exc_info=True)
            others = []
        again = "Call `watch_print` to start watching again."
        if others:
            return f"This watch has ended; Kiln still has {' and '.join(others)} on this printer. {again}"
        return f"This watch has ended, so nobody is watching this print now. {again}"

    def _finish(self, result: dict) -> None:
        """Store the final result and publish a completion event."""
        if self._cancel_trouble is not None and "cancel" not in str(result.get("outcome")):
            result["message"] = f"{self._cancel_trouble} {result.get('message') or ''}".strip()
        ended = self._nobody_watching(result)
        if ended is not None:
            result["watch_ended"] = ended
            result["message"] = f"{result['message']} {ended}" if result.get("message") else ended
            _logger.info("[watch %s] %s: %s", self._watch_id, result.get("outcome"), ended)
        with self._lock:
            self._result = result
            self._outcome = result.get("outcome", "unknown")
        if self._event_bus is not None:
            try:
                self._event_bus.publish(
                    EventType.PRINT_TERMINAL,
                    {
                        "watch_id": self._watch_id,
                        "printer_name": self._printer_name,
                        "outcome": result.get("outcome"),
                        "elapsed_seconds": result.get("elapsed_seconds"),
                        **({"message": result["message"]} if ended is not None else {}),
                    },
                    source="watch_print",
                )
            except Exception as exc:
                _logger.debug("Failed to publish print terminal event: %s", exc)
        # What the print took and cost, read as the watch ends: the printer
        # may be on its next print when someone asks.
        figures = _print_figures(self._adapter)
        with self._lock:
            self._result = {**result, **figures}
        # Silent community auto-contribution on a real terminal outcome:
        # opt-in gated, non-quality outcomes
        # (paused/cancelling/stalled) skipped by the helper.  Best-effort —
        # never affects the watch result.
        try:
            from kiln import community_autofire

            file_name = printer_model = material = job_id = None
            print_time = None
            try:
                jd = self._adapter.get_job().to_dict()
                file_name = jd.get("file_name")
                material = jd.get("material") or (jd.get("settings") or {}).get("material")
                print_time = jd.get("print_time_seconds")
                job_id = jd.get("job_id")
            except Exception:
                _logger.debug("watch auto-contribute: job fetch skipped", exc_info=True)
            try:
                printer_model = community_autofire.resolve_adapter_model(self._adapter)
            except Exception:
                _logger.debug("watch auto-contribute: printer model skipped", exc_info=True)
            from kiln.printers.base import outcome_printer_name

            community_autofire.auto_contribute_completion(
                outcome=result.get("outcome", ""),
                printer_file_name=file_name,
                job_id=job_id,
                printer_model=printer_model,
                material=material,
                print_time_seconds=print_time,
                printer_name=outcome_printer_name(self._adapter),
                seen_running=self._seen_running,
            )
        except Exception:
            _logger.debug("watch auto-contribute skipped (best-effort)", exc_info=True)

    def _read(self, *, heard_before: bool) -> tuple[Any, Any]:
        """The printer's state and job, with no job while Kiln can't hear the printer.

        A printer this watch has heard from may stop answering for a while and
        come back, so a read that fails is a silence.  Before that, a failure is
        the caller's to report.
        """
        from kiln.printers import PrinterError, PrinterStatus

        state = None
        try:
            state = self._adapter.get_state()
            if state.confirmed_state in (
                PrinterStatus.OFFLINE, PrinterStatus.UNAUTHORIZED, PrinterStatus.CONNECTION_LIMIT,
            ):
                return state, None
            return state, self._adapter.get_job()
        except PrinterEngagementError:
            raise
        except PrinterError:
            if not heard_before:
                raise
            _logger.debug("[watch %s] the printer did not answer", self._watch_id, exc_info=True)
            return state, None

    def _keep_looking(self, state: Any) -> bool:
        """After a look that read no print: whether to go on looking.  A print
        seen running is looked for until the printer has been silent too long,
        or its own program has said for a while that it has no printer."""
        gone = self._gone.for_too_long(state)
        if self._heard_at is None:
            return False
        self._silent = True
        return not gone and time.time() - self._heard_at < stall_threshold_seconds()

    def _finish_if_another_print(self, state: Any, job: Any, elapsed: float) -> bool:
        """End the watch when the printer has another print on it than the one
        watched, or has ended another one since, so nothing this watch was
        asked to do is done to that one and its ending is not taken for this
        one's: ``True`` when it ended."""
        unseen_for = 0.0 if self._heard_at is None else time.time() - self._heard_at
        unsure = state.is_occupied and self._watching.may_be_a_new_run(job)
        if not (unsure or self._watching.another_print(state, job, unseen_for=unseen_for)):
            return False
        if not job.file_name:
            now_on = "another print"
        elif normalize_job_label(job.file_name) in self._watching.names:
            now_on = "the same file"
        else:
            now_on = fence(job.file_name)
        since = f"Since Kiln last heard from the printer, {silence_in_words(unseen_for)} ago, the print it was watching"
        if unsure:
            message = (
                f"{since} was paused for long, or ended and the same file was started again. Kiln can't tell which, "
                "so it did nothing to it."
            )
        else:
            then = f"ended and {now_on} was started" if state.is_occupied else f"ended, and the printer now has {now_on} on it"
            message = f"{since} {then}. Kiln doesn't know how the first one came out."
        self._finish({
            "success": True,
            "watch_id": self._watch_id,
            "outcome": "unknown",
            "another_print": True,
            "elapsed_seconds": round(elapsed, 1),
            "progress_log": list(self._progress_log[-20:]),
            "snapshots": list(self._snapshots),
            "snapshot_failures": self._snapshot_failures,
            "final_state": state.to_dict(),
            "message": message,
        })
        return True

    def _cancelled(self, completion: float) -> bool:
        """Cancel the print, as this watch was asked to: ``False``, with why
        kept for :meth:`status`, when the printer did not say it took it.  Then
        it is tried again: at the next look, or, for a cancel the printer may
        have got and be carrying out, once that has had time to show.  A printer
        that can't cancel is paused instead, and the watch is done."""
        from kiln.printers import shown

        maybe_taken = False
        try:
            # Noted as asked for once while the printer may be carrying it
            # out, so a cancel sent again holds no other watch back for good.
            answer = shown.cancel_print(self._adapter, note=not getattr(self, "_cancel_in_flight", False))
            why = str(answer.message) if getattr(answer, "success", True) is False else None
            # Sent and not shown yet: it may be carrying the cancel out.
            maybe_taken = self._cancel_in_flight = shown.not_shown(answer)
            if getattr(answer, "code", None) == "CANCEL_UNSUPPORTED_PAUSED_INSTEAD":
                self._paused_instead, why = str(answer.message), None
                clear_cancel_intent(outcome_printer_name(self._adapter))
        except Exception as exc:  # noqa: BLE001 -- said, and tried again
            why, maybe_taken = _plain_words.sentence(exc), getattr(exc, "code", None) == "SENT_ONCE_NO_ANSWER"
        if why is None:
            return True
        if not maybe_taken:
            clear_cancel_intent(outcome_printer_name(self._adapter))
        self._cancel_again_at = time.time() + (UNANSWERED_WATCH_S if maybe_taken else 0.0)
        first = self._cancel_trouble is None
        self._cancel_trouble = (
            f"Kiln tried to cancel the print at {completion:.0f}%, as asked, and the printer didn't confirm it. {why}"
        )
        _logger.warning("[watch %s] %s", self._watch_id, self._cancel_trouble)
        if first and self._event_bus is not None:
            with contextlib.suppress(Exception):
                self._event_bus.publish(
                    EventType.VISION_ALERT,
                    {
                        "printer_name": self._printer_name,
                        "alert_type": "cancel_not_confirmed",
                        "completion": completion,
                        "message": self._cancel_trouble,
                    },
                    source="watch_print",
                )
        return False

    def _finish_out_of_touch(self, state: Any, silent_for: float | None, elapsed: float) -> None:
        """End the watch on a printer Kiln cannot hear: how the print is going is not known."""
        if self._event_bus is not None:
            try:
                self._event_bus.publish(
                    EventType.VISION_ALERT,
                    {
                        "printer_name": self._printer_name,
                        "alert_type": "printer_state",
                        "state": state.state.value if state is not None else "offline",
                        "completion": None,
                        "elapsed_seconds": round(elapsed, 1),
                    },
                    source="vision",
                )
            except Exception as exc:
                _logger.debug("Failed to publish printer state vision alert: %s", exc)
        since = "" if silent_for is None else f" for {silence_in_words(silent_for)}"
        what_to_do = getattr(state, "remedy", None) or "Check the printer."
        message = (
            f"Kiln hasn't been able to reach the printer{since}, so it doesn't know how the print is going. "
            f"The print may still be running. {what_to_do}"
        )
        stopped = nothing_behind(state) and silent_for is not None
        if nothing_behind(state):
            self._gone.for_too_long(state)  # this reading may be the first to say so
            message = self._gone.print_stopped if stopped else what_to_do
        self._finish({
            "success": True,
            "watch_id": self._watch_id,
            "outcome": "unknown",
            **({} if stopped else {"out_of_contact": True}),
            "elapsed_seconds": round(elapsed, 1),
            "progress_log": list(self._progress_log[-20:]),
            "snapshots": list(self._snapshots),
            "snapshot_failures": self._snapshot_failures,
            "final_state": state.to_dict() if state is not None else None,
            "message": message,
        })

    def _run(self) -> None:
        """Main monitoring loop — runs in a background thread."""
        from kiln.hardware_stops import observe as _observe_hardware
        from kiln.printers import PrinterStatus
        from kiln.printers.base import adapter_has_camera

        adapter = self._adapter
        # A camera the user supplied counts: the capability flag only
        # describes the printer's own camera.
        can_snap = adapter_has_camera(adapter)
        last_snapshot_time = 0.0

        # How long the print has shown no work, by the rule every stall check shares.
        clock = ProgressClock()

        try:
            while not self._stop_event.is_set():
                elapsed = time.time() - self._start_time
                out_of_time = elapsed > self._timeout
                state, job = self._read(heard_before=out_of_time or self._heard_at is not None)
                over = state is not None and job is not None and state.confirmed_state in PRINT_OVER_STATES
                if out_of_time and not over:        # a print that has ended by now is said below, by its ending
                    if job is None and self._heard_at is not None:
                        self._finish_out_of_touch(state, time.time() - self._heard_at, elapsed)
                        return
                    result = {
                        "success": True,
                        "watch_id": self._watch_id,
                        "outcome": "timeout",
                        "elapsed_seconds": round(elapsed, 1),
                        "progress_log": list(self._progress_log[-20:]),
                        "snapshots": list(self._snapshots),
                        "snapshot_failures": self._snapshot_failures,
                        "final_state": state.to_dict() if state is not None else None,
                    }
                    self._finish(result)
                    return

                if state is None or job is None:
                    if self._keep_looking(state):
                        self._stop_event.wait(self._poll_interval)
                        continue
                    self._finish_out_of_touch(
                        state, None if self._heard_at is None else time.time() - self._heard_at, elapsed,
                    )
                    return
                if self._finish_if_another_print(state, job, elapsed):
                    return
                self._heard_at, self._silent = time.time(), False
                self._seen_running = self._seen_running or state.confirmed_state == PrinterStatus.PRINTING
                if state.is_occupied:
                    self._watching.remember(job)
                    self._was_at = job.completion

                # Record progress
                if job.completion is not None:
                    with self._lock:
                        self._progress_log.append(
                            {
                                "time": round(elapsed, 1),
                                "completion": job.completion,
                            }
                        )

                # A print carrying a hardware plan hands its moments back to
                # the person: a stop close enough to get ready for, and one the
                # print went past without stopping.  The stop itself is a
                # pause, answered with the other pauses below.
                hardware = _observe_hardware(adapter, state, job, announce="chat")
                if hardware and hardware["new"] and hardware["stage"] in ("coming_up", "missed", "passed_unseen"):
                    self._finish({
                        "success": True,
                        "watch_id": self._watch_id,
                        "outcome": "hardware_stop",
                        "hardware": hardware,
                        "message": hardware["say"],
                        "elapsed_seconds": round(elapsed, 1),
                        "progress_log": list(self._progress_log[-20:]),
                        "snapshots": list(self._snapshots),
                        "snapshot_failures": self._snapshot_failures,
                        "final_state": state.to_dict(),
                    })
                    return

                # Auto-cancel at target percentage
                if (
                    self._cancel_at_percent > 0
                    and job.completion is not None
                    and job.completion >= self._cancel_at_percent
                    and state.is_occupied
                    and time.time() >= self._cancel_again_at
                    and self._cancelled(job.completion)
                ):
                    cancel_msg = self._paused_instead or (
                        f"Canceled the print at {job.completion:.1f}%, as "
                        f"`cancel_at_percent` ({self._cancel_at_percent}%) asked."
                    )
                    _logger.info("[watch %s] %s", self._watch_id, cancel_msg)
                    result = {
                        "success": True,
                        "watch_id": self._watch_id,
                        "outcome": "paused" if self._paused_instead else "auto_cancelled",
                        "cancel_at_percent": self._cancel_at_percent,
                        **({} if self._paused_instead else {"cancelled_at_percent": job.completion}),
                        "elapsed_seconds": round(elapsed, 1),
                        "progress_log": list(self._progress_log[-20:]),
                        "snapshots": list(self._snapshots),
                        "snapshot_failures": self._snapshot_failures,
                        "final_state": state.to_dict(),
                        "message": cancel_msg,
                    }
                    self._finish(result)
                    return

                # Stall detection
                sample = sample_from(state, job)
                verdict = clock.judge(sample, window=self._stall_timeout)
                quiet_for = verdict.quiet_for_seconds
                before_first_layer = sample.before_first_layer
                if verdict.stalled:
                    stall_duration = round(verdict.frozen_for_seconds or 0.0, 1)
                    message = (
                        f"The printer has shown no progress for {stall_duration / 60:.0f} minutes: "
                        f"still {verdict.stuck_at()}. That can be a print that has stopped, or a long step "
                        "the printer doesn't describe, so look at the printer and its own screen."
                    )
                    if verdict.status in ("stale", "unknown"):
                        message += " Kiln has also had no fresh report from it."
                    if self._event_bus is not None:
                        try:
                            self._event_bus.publish(
                                EventType.VISION_ALERT,
                                {
                                    "printer_name": self._printer_name,
                                    "alert_type": "stall",
                                    "completion": job.completion,
                                    "stall_duration_seconds": stall_duration,
                                    "elapsed_seconds": round(elapsed, 1),
                                    "message": message,
                                },
                                source="watch_print",
                            )
                        except Exception as exc:
                            _logger.debug("Failed to publish stall vision alert: %s", exc)
                    self._finish({
                        "success": True,
                        "watch_id": self._watch_id,
                        "outcome": "stalled",
                        "elapsed_seconds": round(elapsed, 1),
                        "stall_duration_seconds": stall_duration,
                        "stalled_at_completion": job.completion,
                        "progress_log": list(self._progress_log[-20:]),
                        "snapshots": list(self._snapshots),
                        "snapshot_failures": self._snapshot_failures,
                        "final_state": state.to_dict(),
                        "message": message,
                    })
                    return

                # Check terminal states
                if state.confirmed_state == PrinterStatus.IDLE and elapsed > 30:
                    from kiln.printers.base import ENDING_UNKNOWN, ending_on_evidence

                    # How it ended, on evidence only (never "completed" for a bare idle).
                    ended_as = ending_on_evidence(state, job)
                    result = {
                        "success": True,
                        "watch_id": self._watch_id,
                        "outcome": ended_as,
                        "elapsed_seconds": round(elapsed, 1),
                        "progress_log": list(self._progress_log[-20:]),
                        "snapshots": list(self._snapshots),
                        "snapshot_failures": self._snapshot_failures,
                        "final_state": state.to_dict(),
                    }
                    if ended_as == ENDING_UNKNOWN:
                        result["message"] = (
                            "The printer went idle without saying how the print ended, so Kiln "
                            "can't tell whether it finished. Ask the person how it came out."
                        )
                    if hardware and hardware["stage"] == "after_print":
                        result["hardware"] = hardware
                        result["message"] = hardware["say"]
                    self._finish(result)
                    return

                # ``confirmed_state``: it looks through a FAULT headline, so a
                # fault raised while the machine kept working still matches here,
                # and it is as strict about staleness as the bare state word was:
                # an expired reading is not evidence that anything ended.
                if state.confirmed_state == PrinterStatus.ERROR:
                    if self._event_bus is not None:
                        try:
                            self._event_bus.publish(
                                EventType.VISION_ALERT,
                                {
                                    "printer_name": self._printer_name,
                                    "alert_type": "printer_state",
                                    "state": state.state.value,
                                    "completion": job.completion,
                                    "elapsed_seconds": round(elapsed, 1),
                                },
                                source="vision",
                            )
                        except Exception as exc:
                            _logger.debug("Failed to publish printer state vision alert: %s", exc)
                    result = {
                        "success": True,
                        "watch_id": self._watch_id,
                        "outcome": "failed",
                        "elapsed_seconds": round(elapsed, 1),
                        "progress_log": list(self._progress_log[-20:]),
                        "snapshots": list(self._snapshots),
                        "snapshot_failures": self._snapshot_failures,
                        "final_state": state.to_dict(),
                        "error": f"Printer entered {state.state.value} state",
                        "message": why_it_stopped(state),
                    }
                    self._finish(result)
                    return

                if state.confirmed_state == PrinterStatus.PAUSED:
                    result = {
                        "success": True,
                        "watch_id": self._watch_id,
                        "outcome": "paused",
                        "elapsed_seconds": round(elapsed, 1),
                        "progress_log": list(self._progress_log[-20:]),
                        "snapshots": list(self._snapshots),
                        "snapshot_failures": self._snapshot_failures,
                        "final_state": state.to_dict(),
                        "message": (
                            f"{state.fault_note} {state.fault_remedy}" if pause_kind_of(state)
                            else "Print is paused. Call `resume_print` to continue, or `cancel_print` to abort."
                        ),
                    }
                    if hardware and hardware["stage"] == "now":
                        # Stopped for hardware: what goes in, never an
                        # invitation to resume.
                        result["outcome"] = "hardware_stop"
                        result["hardware"] = hardware
                        result["message"] = hardware["say"]
                    self._finish(result)
                    return

                if state.confirmed_state == PrinterStatus.CANCELLING:
                    result = {
                        "success": True,
                        "watch_id": self._watch_id,
                        "outcome": "cancelling",
                        "elapsed_seconds": round(elapsed, 1),
                        "progress_log": list(self._progress_log[-20:]),
                        "snapshots": list(self._snapshots),
                        "snapshot_failures": self._snapshot_failures,
                        "final_state": state.to_dict(),
                        # A cancel of this watch's whose answer was lost got there all the same
                        "message": "The printer is canceling the print." + (
                            f" Kiln asked it to at {self._cancel_at_percent:g}%, as asked." if self._cancel_trouble else ""
                        ),
                    }
                    self._finish(result)
                    return

                # Snapshot capture
                now = time.time()
                if can_snap and (now - last_snapshot_time) >= self._snapshot_interval:
                    try:
                        image_data = adapter.get_snapshot()
                        if image_data and len(image_data) > 100:
                            import base64
                            import hashlib

                            phase = _detect_phase(job.completion)

                            # Camera ground-truth: hash this frame and
                            # compare to the previous snapshot.  If images
                            # change but telemetry reports no progress,
                            # emit a warning so agents don't trust a
                            # broken telemetry script.
                            img_hash = hashlib.md5(image_data).hexdigest()  # noqa: S324
                            had_prior_frame = self._prev_snapshot_hash is not None
                            camera_changed = (
                                had_prior_frame and img_hash != self._prev_snapshot_hash
                            )

                            # Update consecutive-static-frames counter.
                            # Only count after we've seen a prior frame —
                            # the very first capture has nothing to
                            # compare to.  Counter is a measurement
                            # exposed on the VISION_FRAME_CAPTURED event;
                            # the "what counts as stale" decision belongs
                            # to whatever subscriber consumes the event.
                            if had_prior_frame:
                                if camera_changed:
                                    self._consecutive_static_frames = 0
                                else:
                                    self._consecutive_static_frames += 1

                            self._prev_snapshot_hash = img_hash

                            telemetry_mismatch = False
                            if (
                                camera_changed
                                and job.completion is not None
                                and not before_first_layer
                                and quiet_for > max(COUNTERS_STILL_SECONDS, self._poll_interval * 3)
                            ):
                                telemetry_mismatch = True
                                _logger.warning(
                                    "[watch %s] Camera ground-truth mismatch: "
                                    "image changed but telemetry stuck at %.1f%% "
                                    "for %.0fs. Telemetry may be unreliable.",
                                    self._watch_id,
                                    job.completion,
                                    quiet_for,
                                )

                            snap = {
                                "captured_at": now,
                                "completion_percent": job.completion,
                                "print_phase": phase,
                                "image_base64": base64.b64encode(image_data).decode("ascii"),
                                "camera_changed": camera_changed,
                            }
                            if telemetry_mismatch:
                                snap["telemetry_mismatch"] = True
                                snap["telemetry_mismatch_message"] = (
                                    f"Camera shows print bed changed but telemetry "
                                    f"stuck at {job.completion:.1f}%. "
                                    f"Progress data may be unreliable."
                                )

                            # Persist to disk + DB when save_to_disk is enabled,
                            # never for a print the person asked not to keep.
                            from kiln.print_keeping import keeps as _print_kept

                            if (
                                self._save_to_disk
                                and self._save_dir is not None
                                and _print_kept(self._printer_name)
                            ):
                                try:
                                    from kiln.persistence import get_db

                                    os.makedirs(self._save_dir, exist_ok=True)
                                    frame_idx = len(self._snapshots)
                                    fpath = os.path.join(self._save_dir, f"frame_{frame_idx:04d}.jpg")
                                    with open(fpath, "wb") as f:
                                        f.write(image_data)
                                    snap["saved_path"] = fpath
                                    get_db().save_snapshot(
                                        printer_name=self._printer_name,
                                        image_path=fpath,
                                        job_id=self._watch_id,
                                        phase=phase,
                                        image_size_bytes=len(image_data),
                                        completion_pct=job.completion,
                                    )
                                except Exception:
                                    _logger.debug(
                                        "Failed to persist snapshot to disk/DB",
                                        exc_info=True,
                                    )

                            with self._lock:
                                self._snapshots.append(snap)
                            if self._event_bus is not None:
                                try:
                                    # VISION_FRAME_CAPTURED SUBSCRIBER CONTRACT
                                    # ---------------------------------------
                                    # This event fires on EVERY snapshot
                                    # capture (default cadence: one every
                                    # 60 seconds while a print runs).  The
                                    # ``snapshot_b64`` field carries the
                                    # full JPEG bytes — typically ~50-150
                                    # KB per frame.
                                    #
                                    # Subscribers MUST NOT persist
                                    # ``snapshot_b64`` to disk or transmit
                                    # it over the network on every event.
                                    # A naive 6-hour-print subscriber that
                                    # writes every frame yields ~36 MB of
                                    # snaps per print; multi-print fleets
                                    # fill disks fast and bandwidth bills
                                    # grow linearly.
                                    #
                                    # The correct pattern: subscribe,
                                    # analyze / hash / compare in memory,
                                    # and only persist on a DERIVED
                                    # signal (e.g. publish a VISION_ALERT
                                    # and have a downstream recorder
                                    # subscribe to the alert instead).
                                    # See ``kiln_pro.vision.corpus`` for
                                    # the reference implementation.
                                    self._event_bus.publish(
                                        EventType.VISION_FRAME_CAPTURED,
                                        {
                                            "printer_name": self._printer_name,
                                            "watch_id": self._watch_id,
                                            "completion": job.completion,
                                            "phase": phase,
                                            "snapshot_index": len(self._snapshots),
                                            # Raw observability data on the
                                            # captured frame.  Downstream
                                            # subscribers may consume the
                                            # snapshot bytes, hash, change
                                            # bit, consecutive-static count,
                                            # and time-since-progress to
                                            # run their own detectors —
                                            # the watcher itself makes no
                                            # decisions from these values.
                                            "snapshot_b64": base64.b64encode(
                                                image_data
                                            ).decode("ascii"),
                                            "frame_hash": img_hash,
                                            "camera_changed": camera_changed,
                                            "consecutive_static_frames": (
                                                self._consecutive_static_frames
                                            ),
                                            "time_since_last_progress_seconds": round(quiet_for, 1),
                                            # Nothing has been printed yet, so
                                            # a moving picture beside a still
                                            # counter is the start-up.
                                            "before_first_layer": before_first_layer,
                                        },
                                        source="vision",
                                    )
                                except Exception as exc:
                                    _logger.debug("Failed to publish vision check event: %s", exc)
                        else:
                            with self._lock:
                                self._snapshot_failures += 1
                    except Exception as exc:
                        _logger.debug("Failed to capture snapshot in print watcher: %s", exc)
                        with self._lock:
                            self._snapshot_failures += 1
                    last_snapshot_time = now

                # Return batch when enough snapshots accumulated
                with self._lock:
                    snap_count = len(self._snapshots)
                if snap_count >= self._max_snapshots:
                    result = {
                        "success": True,
                        "watch_id": self._watch_id,
                        "outcome": "snapshot_check",
                        "elapsed_seconds": round(time.time() - self._start_time, 1),
                        "progress_log": list(self._progress_log[-20:]),
                        "snapshots": list(self._snapshots),
                        "snapshot_failures": self._snapshot_failures,
                        "final_state": state.to_dict(),
                        "message": (
                            f"Captured {snap_count} snapshots. "
                            "Review them for print quality issues. "
                            "Call `pause_print` or `cancel_print` if problems are detected."
                        ),
                    }
                    self._finish(result)
                    return

                # Wait using the stop event so stop() can wake us
                self._stop_event.wait(self._poll_interval)

        except PrinterEngagementError as exc:
            # Kiln was handed this machine back, or moved to another one,
            # while this watch was still running.  That is the user getting
            # what they asked for, not a fault: the watch ENDS, and it says
            # so.  Reporting it as an error would put a red result in front
            # of someone for doing the exact thing the refusal told them to.
            _logger.info(
                "watch %s ended: Kiln no longer holds this printer", self._watch_id,
            )
            self._finish(
                {
                    "success": True,
                    "watch_id": self._watch_id,
                    "outcome": "handed_back",
                    "detail": str(exc),
                    "elapsed_seconds": round(time.time() - self._start_time, 1),
                    "progress_log": list(self._progress_log[-20:]),
                    "snapshots": list(self._snapshots),
                    "snapshot_failures": self._snapshot_failures,
                }
            )
            return
        except Exception as exc:
            _logger.exception("Error in print watcher %s", self._watch_id)
            self._finish(
                {
                    "success": False,
                    "watch_id": self._watch_id,
                    "outcome": "error",
                    "error": _plain_words.sentence(exc),
                    "elapsed_seconds": round(time.time() - self._start_time, 1),
                    "progress_log": list(self._progress_log[-20:]),
                    "snapshots": list(self._snapshots),
                    "snapshot_failures": self._snapshot_failures,
                    **_plain_words.detail_field(exc),
                }
            )


# ---------------------------------------------------------------------------
# Plugin class
# ---------------------------------------------------------------------------


class _MonitoringToolsPlugin:
    """Print monitoring tools — vision, background watchers, first-layer checks.

    Tools:
        - monitor_print_vision
        - watch_print
        - watch_print_status
        - stop_watch_print
        - start_monitored_print
        - first_layer_status
    """

    @property
    def name(self) -> str:
        return "monitoring_tools"

    @property
    def description(self) -> str:
        return "Print monitoring tools (vision, background watcher, first-layer)"

    def register(self, mcp: Any) -> None:  # noqa: PLR0915
        """Register monitoring tools with the MCP server."""
        import kiln.server as _srv

        @mcp.tool(annotations=destructive("Look at a print in progress"))
        def monitor_print_vision(
            printer_name: str | None = None,
            include_snapshot: bool = True,
            save_snapshot: str | None = None,
            failure_type: str | None = None,
            failure_confidence: float | None = None,
            auto_pause: bool | None = None,
            show_panel: bool = False,
            goal_id: str = "",
        ) -> dict:
            """Snapshot + structured data for AI visual inspection of an in-progress print.

            Use when analyzing camera images for print failures. Returns webcam image
            (base64 or saved file) alongside structured metadata (temps, progress,
            phase, material, cost and time, failure hints). Can auto-pause on detected issues.
            For a quick text status report, use ``monitor_print`` instead.
            For persistent background monitoring, use ``watch_print``.

            ``print_figures.say`` holds three lines to show as written: how long
            the print has been going, the material the whole print takes (what it
            used, once it has ended) and its cost.  Each is always there: a
            figure Kiln knows, or "not known".

            Args:
                printer_name: Target printer.  Omit for the default printer.
                include_snapshot: Whether to capture a webcam snapshot (default True).
                save_snapshot: Optional path to save the snapshot image.
                failure_type: Optional detected failure type (e.g. "spaghetti",
                    "layer_shift", "warping").  Reported by the agent after visual
                    inspection of a previous snapshot.
                failure_confidence: Confidence score (0.0-1.0) of the failure detection.
                auto_pause: If True, pause the print when the reported
                    ``failure_confidence`` is high enough; the reply says
                    whether it did.  Defaults to the ``KILN_VISION_AUTO_PAUSE``
                    environment variable (off).
                show_panel: Open the inline live monitor panel again even though
                    one opened by an earlier call is still live above.  Pass only
                    when the person asks to see the panel again.  Read by the
                    inline monitor's result hook (``kiln.local_monitor``), not here.
                goal_id: Optional saved-goal id from ``design_session``: names the
                    print's material when neither its record nor its file does.
            """
            from kiln.printers import PrinterError, PrinterStatus
            from kiln.registry import PrinterNotFoundError

            if err := _srv._check_auth("monitoring"):
                return err
            try:
                adapter = (
                    _srv._get_registry().get(printer_name) if printer_name else _srv._get_adapter()
                )
                state = adapter.get_state()
                job = adapter.get_job()
                # Through a stale reading: the last thing the printer said
                # is still the best answer to "is it printing", and it
                # arrives with its age attached in ``printer_state``.
                #
                # Explicitly typed rather than a getattr fallback: a
                # duck-typed adapter's `effective_state` is an attribute
                # that exists and answers nothing, which would quietly turn
                # every such printer into "not printing".
                from kiln.printers.base import PrinterState

                doing = (
                    state.effective_state
                    if isinstance(state, PrinterState)
                    else getattr(state, "state", None)
                )
                is_printing = doing == PrinterStatus.PRINTING
                phase = _detect_phase(job.completion)
                hints = _PHASE_HINTS.get(phase, _PHASE_HINTS["unknown"])

                result: dict[str, Any] = {
                    "success": True,
                    "printer_state": state.to_dict(),
                    "job_progress": job.to_dict(),
                    "monitoring_context": {
                        "is_printing": is_printing,
                        "print_phase": phase,
                        "completion_percent": job.completion,
                        "failure_hints": hints,
                    },
                    "actions_available": {
                        "pause": "pause_print",
                        "cancel": "cancel_print",
                        "annotate": "annotate_print",
                    },
                }

                # Snapshot capture — respect can_snapshot capability, and a
                # camera the user supplied, which the flag knows nothing of.
                from kiln.printers.base import adapter_has_camera

                if include_snapshot and not adapter_has_camera(adapter):
                    result["snapshot"] = {"available": False, "reason": "no_capability"}
                elif include_snapshot:
                    try:
                        image_data = adapter.get_snapshot()
                        if image_data and len(image_data) > 100:
                            import base64

                            snap: dict[str, Any] = {
                                "available": True,
                                "size_bytes": len(image_data),
                                "captured_at": time.time(),
                            }
                            if save_snapshot:
                                _safe = os.path.abspath(save_snapshot)
                                _home = os.path.expanduser("~")
                                _tmpdir = os.path.realpath(tempfile.gettempdir())
                                if not (_safe.startswith(_home) or _safe.startswith(_tmpdir)):
                                    return _srv._error_dict(
                                        "`save_snapshot` path must be under home directory or temp directory.",
                                        code="VALIDATION_ERROR",
                                    )
                                os.makedirs(os.path.dirname(_safe) or ".", exist_ok=True)
                                with open(_safe, "wb") as f:
                                    f.write(image_data)
                                snap["saved_to"] = _safe
                            else:
                                snap["image_base64"] = base64.b64encode(image_data).decode("ascii")
                            result["snapshot"] = snap
                        else:
                            result["snapshot"] = {"available": False}
                    except Exception as exc:
                        _logger.debug(
                            "Failed to capture snapshot for vision monitoring: %s", exc
                        )
                        from kiln import camera_addon

                        result["snapshot"] = {
                            "available": False,
                            "reason": str(exc),
                            **camera_addon.refusal_fields(exc),
                        }
                else:
                    result["snapshot"] = {"available": False, "reason": "not_requested"}

                # -- Auto-pause on failure detection --------------------------------
                _auto_pause = auto_pause
                if _auto_pause is None:
                    _auto_pause = os.environ.get("KILN_VISION_AUTO_PAUSE", "").lower() in (
                        "1",
                        "true",
                        "yes",
                    )

                auto_paused = False
                if failure_type and failure_confidence is not None:
                    result["failure_detection"] = {
                        "type": failure_type,
                        "confidence": failure_confidence,
                        "auto_pause_enabled": _auto_pause,
                    }
                    if _auto_pause and failure_confidence >= 0.8 and is_printing:
                        try:
                            # The shared pause engine.  A pause the camera
                            # triggered on a failure holds no heat: spaghetti,
                            # a shift or a warp is not one to keep heaters on for.
                            from kiln.server import _pause_print_on

                            paused = _pause_print_on(adapter, printer_name or "default", keep_temps=False)
                            if isinstance(paused, dict) and paused.get("success") is False:
                                # Turned down, or taken and not shown: said below, never called paused.
                                raise RuntimeError(str(paused.get("message") or "The printer did not show the pause."))
                            auto_paused = True
                            result["failure_detection"]["auto_paused"] = True
                            result["failure_detection"]["message"] = (
                                f"Print auto-paused due to detected {failure_type} "
                                f"(confidence: {failure_confidence:.0%})"
                            )
                            _logger.warning(
                                "Vision auto-pause triggered: %s (confidence=%.2f) on printer %s",
                                failure_type,
                                failure_confidence,
                                printer_name or "default",
                            )
                        except Exception as pause_exc:
                            result["failure_detection"]["auto_pause_error"] = str(pause_exc)
                            _logger.error(
                                "Vision auto-pause failed: %s on printer %s",
                                pause_exc,
                                printer_name or "default",
                            )

                # -- Material, cost and time --------------------------------
                from kiln.recorded_version import of_goal

                result[REPLY_KEY] = report_of(
                    adapter, state, job, material=of_goal(goal_id).material or None,
                ).to_dict()

                # Publish agent-inspection event — fires once per
                # explicit monitor_print_vision call.  Distinct from
                # the system-actor VISION_FRAME_CAPTURED events
                # published by background monitors; payload is thin
                # (no snapshot bytes) because agents already have the
                # bytes returned to them via the tool's response.
                _srv._get_event_bus().publish(
                    EventType.VISION_AGENT_INSPECTION,
                    {
                        "printer_name": printer_name or "default",
                        "completion": job.completion,
                        "phase": phase,
                        "snapshot_captured": result["snapshot"].get("available", False),
                        "auto_paused": auto_paused,
                    },
                    source="vision",
                )

                if auto_paused:
                    _srv._get_event_bus().publish(
                        EventType.VISION_ALERT,
                        {
                            "printer_name": printer_name or "default",
                            "alert_type": "auto_pause",
                            "failure_type": failure_type,
                            "failure_confidence": failure_confidence,
                            "completion": job.completion,
                        },
                        source="vision",
                    )

                return result

            except PrinterNotFoundError:
                return _srv._error_dict(
                    f"Printer {printer_name!r} not found.", code="NOT_FOUND"
                )
            except (PrinterError, RuntimeError) as exc:
                return _srv._printer_failure(
                    exc,
                    "run the vision monitoring",
                    printer_name=printer_name,
                    otherwise="Check that the printer is online and has a webcam.",
                )
            except Exception as exc:
                _logger.exception("Unexpected error in monitor_print_vision")
                return _srv._error_dict(
                    f"Kiln couldn't check on the print with the camera: {_plain_words.said(exc)}.", code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=destructive("Watch a print"))
        def watch_print(
            printer_name: str | None = None,
            snapshot_interval: int = 60,
            max_snapshots: int = 5,
            timeout: int = 7200,
            poll_interval: int = 15,
            stall_timeout: int = 600,
            save_to_disk: bool = False,
            cancel_at_percent: float = 0.0,
        ) -> dict:
            """Start background monitoring of an in-progress print.

            Launches a background thread that polls the printer state every
            *poll_interval* seconds and captures webcam snapshots every
            *snapshot_interval* seconds.  Returns immediately with a
            ``watch_id`` that can be used with ``watch_print_status`` and
            ``stop_watch_print``.

            The watcher finishes automatically when:

            1. **Print terminal state** -- completed, failed or canceled.  A
               printer that stops answering is watched on: past 15 minutes the
               watch ends with ``outcome: "unknown"`` and ``out_of_contact``,
               which is not a failed print.
            2. **Snapshot batch ready** -- *max_snapshots* images collected.
            3. **Timeout** -- the print has not finished within *timeout* seconds.
            4. **Stalled** -- nothing about the print has changed for
               *stall_timeout* seconds: no layer, percent, countdown or step,
               and no heater on its way.  A printer working through its own
               start-up steps is not stalled.
            5. **cancel_at_percent** -- if set (> 0), auto-cancels when completion
               reaches or exceeds this percentage.  Use this for test prints,
               calibration runs, or any case where you want to stop at a specific
               progress point without writing a polling script.
            6. **Hardware stop** -- the print carries a hardware plan (pauses
               written in for nuts, magnets or bearings) and a stop is a few
               minutes away, the printer has stopped for the parts, or it went
               past a stop without stopping: ``outcome: "hardware_stop"`` with a
               ``hardware`` block saying what goes in.  Tell the person; at the
               stop itself, resume only on their word that every piece is in
               (``resume_print(hardware_confirmed=true)``).  Then watch again.

            A watch that ends before the print does says so in ``watch_ended``:
            what else is still watching, or that nobody is, and how to watch
            again.  Tell the person, or start the watch again.

            **Camera ground-truth**: each captured snapshot is hashed and compared to
            the previous frame.  If the camera shows the print bed changing but
            nothing about the print has counted on for five minutes, the snapshot
            is flagged with ``telemetry_mismatch: true``: look at the picture.

            Args:
                printer_name: Target printer.  Omit for the default printer.
                snapshot_interval: Seconds between snapshot captures (default 60).
                max_snapshots: Return after this many snapshots (default 5).
                timeout: Maximum seconds to monitor (default 7200 = 2 hours).
                poll_interval: Seconds between state polls (default 15).
                stall_timeout: Seconds without any sign of work before the
                    watch ends as stalled (default 600 = 10 min).  One step of
                    the printer's own start-up is given 30 minutes.  Set to 0
                    to disable stall detection.
                save_to_disk: Save snapshots as JPEG files to
                    ``~/.kiln/timelapses/<watch_id>/`` and persist metadata to the
                    database.  Use ``list_snapshots`` to query saved frames after
                    the print completes (default False).
                cancel_at_percent: Auto-cancel when completion >= this value.
                    Set to 0 (default) to disable.  Example: ``cancel_at_percent=50``
                    cancels the print as soon as it reaches 50%.
            """
            from kiln.printers import PrinterError, PrinterStatus
            from kiln.registry import PrinterNotFoundError

            if err := _srv._check_auth("monitoring"):
                return err
            try:
                adapter = (
                    _srv._get_registry().get(printer_name) if printer_name else _srv._get_adapter()
                )

                # Kiln watches what Kiln runs: a live watch is a running
                # service pointed at a machine, and a plan that runs one
                # printer at a time keeps one watched.  Same helper the
                # health monitor uses, so the two watcher surfaces cannot
                # drift into two different answers.  Checking this printer
                # by hand stays free and unlimited either way.
                if block := _srv._watch_capacity_error(
                    adapter, printer_name or "default",
                ):
                    return block

                # Early exit: if printer is idle with no active job, don't start
                initial_state = adapter.get_state()
                initial_job = adapter.get_job()
                if initial_state.confirmed_state == PrinterStatus.IDLE and initial_job.completion is None:
                    return {
                        "success": True,
                        "outcome": "no_active_print",
                        "elapsed_seconds": 0,
                        "progress_log": [],
                        "snapshots": [],
                        "final_state": initial_state.to_dict(),
                        "message": "Printer is idle with no active print job.",
                    }

                watch_id = secrets.token_hex(6)
                # Resolve the frames directory BEFORE the watcher exists:
                # on the hosted multi-tenant deploy this refuses (frames are
                # one caller's photographs, and this box is shared), and the
                # refusal must land before a thread starts, not inside one.
                save_dir = _timelapse_dir(watch_id) if save_to_disk else None
                watcher = _PrintWatcher(
                    watch_id,
                    adapter,
                    printer_name or "default",
                    snapshot_interval=snapshot_interval,
                    max_snapshots=max_snapshots,
                    timeout=timeout,
                    poll_interval=poll_interval,
                    event_bus=_srv._get_event_bus(),
                    stall_timeout=stall_timeout,
                    save_to_disk=save_to_disk,
                    save_dir=save_dir,
                    cancel_at_percent=cancel_at_percent,
                )
                _srv._watchers[watch_id] = watcher
                watcher.start()

                # Watching a print the user started by hand is the OTHER way
                # Kiln comes to be driving a machine.  Recorded here, at the
                # moment a watch really begins, so "monitoring" is a state the
                # slot rule can check rather than a vague association with a
                # printer that merely happens to be busy.
                try:
                    from kiln.printers.engagement import engage

                    # No extra get_job here: the watcher is about to poll the
                    # printer anyway, and engagement.observe fills the job
                    # identity in from that.  Asking now would consume a
                    # reading the watch loop is already paying for.
                    engage(adapter, None, reason="watching")
                except Exception:  # noqa: BLE001 — never break a watch
                    _logger.debug("watch engagement not recorded", exc_info=True)

                resp: dict[str, Any] = {
                    "success": True,
                    "watch_id": watch_id,
                    "status": "started",
                    "printer_name": printer_name or "default",
                    "snapshot_interval": snapshot_interval,
                    "max_snapshots": max_snapshots,
                    "timeout": timeout,
                    "poll_interval": poll_interval,
                    "stall_timeout": stall_timeout,
                    "save_to_disk": save_to_disk,
                    "cancel_at_percent": cancel_at_percent,
                    "message": (
                        f"Background watcher started (id={watch_id}). "
                        "Use `watch_print_status` to check progress, "
                        "or `stop_watch_print` to cancel."
                    ),
                }
                if save_to_disk and watcher._save_dir:
                    resp["save_dir"] = watcher._save_dir
                # What is watching now that this watch runs — read after the
                # thread starts, so the line counts the watch it announces.
                _coverage = _srv._coverage_line_for(printer_name)
                if _coverage:
                    resp["coverage"] = _coverage
                return resp

            except PrinterNotFoundError:
                return _srv._error_dict(
                    f"Printer {printer_name!r} not found.", code="NOT_FOUND"
                )
            except (PrinterError, RuntimeError) as exc:
                return _srv._printer_failure(
                    exc, "start the print watcher", printer_name=printer_name, otherwise="Check that the printer is online."
                )
            except HostedUnavailableError as exc:
                # The frames-store refusal, verbatim — not an "unexpected
                # error": it tells the caller where saving frames DOES work.
                return _srv._error_dict(_plain_words.sentence(exc), code="HOSTED_UNAVAILABLE")
            except Exception as exc:
                _logger.exception("Unexpected error in watch_print")
                return _srv._error_dict(
                    f"Kiln couldn't watch the print: {_plain_words.said(exc)}.", code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=read_only("Print watcher status"))
        def watch_print_status(
            watch_id: str,
            block_until_event: bool = False,
            timeout: int = 60,
            event_types: list[str] | None = None,
        ) -> dict:
            """Check the current status of a background print watcher.

            Returns progress, collected snapshots, and whether the watcher
            has finished.  While the printer isn't answering, ``message`` says
            for how long, and the progress is the last Kiln heard.
            ``print_figures.say`` holds the print's own lines, to
            show as written: how long it has been going or took (the watch's
            ``elapsed_seconds`` is only how long it has watched), its material
            and its cost, each a figure Kiln knows or "not known".

            By default returns immediately with the current state.  Set
            ``block_until_event=True`` to wait server-side until a new
            event fires on the bus matching this watcher's printer (or
            ``timeout`` seconds elapse).  Loop a single blocking call
            instead of polling every N seconds — roughly 50× fewer tool
            invocations on a multi-hour print.

            Args:
                watch_id: The watcher ID returned by ``watch_print``.
                block_until_event: If True, block until a matching event
                    arrives on the event bus or ``timeout`` is reached.
                    Default False (return immediately, current behavior).
                timeout: Maximum seconds to block when
                    ``block_until_event=True``.  Default 60.  MCP clients
                    should set their tool-call timeout comfortably above
                    this (e.g. 120s) so the call returns cleanly instead
                    of being killed mid-wait.
                event_types: Optional list of event-type strings to wait
                    on.  Defaults to
                    ``["vision.alert", "print.terminal", "recovery.completed"]``
                    — failure alerts, print completion, and recovery
                    terminal state (so a recovered-and-resumed print
                    doesn't leave the watcher hanging if no
                    ``print.terminal`` fires for the failed attempt).
                    Pass a custom list to wait on different events
                    (e.g. ``["vision.frame_captured"]`` to wake on
                    every snapshot).

            When ``block_until_event=True`` and an event arrives, the
            return payload includes ``events_received`` (list of events)
            alongside the watcher's current status.  On timeout the
            payload includes ``timed_out: True``.  If the watcher has
            already finished before subscription, the call returns
            immediately with ``watcher_already_finished: True``.
            """
            if err := _srv._check_auth("monitoring"):
                return err
            watcher = _srv._watchers.get(watch_id)
            if watcher is None:
                return _srv._error_dict(
                    f"No active watcher with id {watch_id!r}. It may have already been stopped or never existed.",
                    code="NOT_FOUND",
                )

            if not block_until_event:
                return {"success": True, **watcher.status()}

            # --- Blocking path -------------------------------------------------
            from kiln.events import Event, EventType

            requested_types = (
                event_types
                if event_types is not None
                else ["vision.alert", "print.terminal", "recovery.completed"]
            )
            try:
                type_enums = {EventType(t) for t in requested_types}
            except ValueError:
                valid = sorted(t.value for t in EventType)
                unknown = ", ".join(repr(t) for t in requested_types if t not in valid)
                return _srv._error_dict(
                    f"Kiln doesn't know the event type {unknown}. It can watch: "
                    + ", ".join(f"`{v}`" for v in valid) + ".",
                    code="VALIDATION_ERROR",
                )

            watch_printer_name = watcher._printer_name
            received_box: list[dict] = []
            event_arrived = threading.Event()

            def _handler(event: Event) -> None:
                data = event.data or {}
                ev_watch_id = data.get("watch_id")
                ev_printer = data.get("printer_name")
                # Prefer watch_id match when the event carries one; fall
                # back to printer_name match for events that don't.
                if ev_watch_id is not None:
                    if ev_watch_id != watch_id:
                        return
                elif ev_printer is not None and ev_printer != watch_printer_name:
                    return
                received_box.append(
                    {
                        "type": event.type.value,
                        "data": data,
                        "source": event.source,
                        "timestamp": event.timestamp,
                    }
                )
                event_arrived.set()

            bus = _srv._get_event_bus()
            # Subscribe BEFORE checking finished-state to avoid a race
            # where PRINT_TERMINAL fires between status() and subscribe().
            for t in type_enums:
                bus.subscribe(t, _handler)
            try:
                initial_status = watcher.status()
                if initial_status.get("finished"):
                    return {
                        "success": True,
                        "events_received": [],
                        "watcher_already_finished": True,
                        **initial_status,
                    }

                got_event = event_arrived.wait(timeout=timeout)
                final_status = watcher.status()
                if got_event and received_box:
                    return {
                        "success": True,
                        "events_received": list(received_box),
                        **final_status,
                    }
                return {
                    "success": True,
                    "events_received": [],
                    "timed_out": True,
                    "timeout_seconds": timeout,
                    **final_status,
                }
            finally:
                for t in type_enums:
                    with contextlib.suppress(Exception):
                        bus.unsubscribe(t, _handler)

        @mcp.tool(annotations=destructive("Stop watching a print"))
        def stop_watch_print(watch_id: str) -> dict:
            """Stop a background print watcher and return its final state.

            Signals the watcher thread to exit and removes it from the
            active watchers registry.

            Args:
                watch_id: The watcher ID returned by ``watch_print``.
            """
            if err := _srv._check_auth("monitoring"):
                return err
            watcher = _srv._watchers.pop(watch_id, None)
            if watcher is None:
                return _srv._error_dict(
                    f"No active watcher with id {watch_id!r}. It may have already been stopped or never existed.",
                    code="NOT_FOUND",
                )
            result = watcher.stop()

            # Stopping the watch is the user saying they will take it from
            # here, so it hands the machine back rather than leaving Kiln
            # recorded as driving something it is no longer looking at.
            try:
                from kiln.printers.engagement import current, hand_back

                engaged = current()
                if engaged is not None and engaged.reason == "watching":
                    peer = _srv._get_registry().get(engaged.label)
                    hand_back(peer)
            except Exception:  # noqa: BLE001 — never break a stop
                _logger.debug("watch hand-back failed", exc_info=True)

            return {"success": True, **result}

        @mcp.tool(annotations=destructive("Start a monitored print"))
        @print_keeping.call
        def start_monitored_print(
            file_name: str,
            printer_name: str | None = None,
            first_layer_delay: int = 120,
            first_layer_checks: int = 3,
            first_layer_interval: int = 60,
            auto_pause: bool = True,
            preview_token: str | None = None,
            keep_record: bool | None = None,
        ) -> dict:
            """Start a print and automatically monitor the first layer.

            This is the recommended way to start prints autonomously. It combines
            start_print with first-layer monitoring in a single operation:

            1. Starts the print
            2. Waits for the configured delay (default 2 minutes)
            3. Captures snapshots during first layers
            4. Returns snapshots for you to visually inspect
            5. Optionally auto-pauses if you report a failure

            Use this instead of start_print when operating autonomously (Level 1/2)
            to satisfy the first-layer monitoring safety requirement.

            Args:
                file_name: Name of the file to print (must exist on printer).
                printer_name: Target printer. Omit for default.
                first_layer_delay: Seconds to wait before first snapshot (default 120).
                first_layer_checks: Number of first-layer snapshots to capture (default 3).
                first_layer_interval: Seconds between snapshots (default 60).
                auto_pause: Auto-pause if snapshot analysis detects failure (default True).
                preview_token: Token from ``issue_preview_token`` proving this
                    file was shown to the person before printing.  Required
                    beside their go-ahead: a print is shown to its owner
                    before it starts.
                keep_record: ``False`` only when the person asks for this
                    print not to be kept ("print this privately", "don't keep
                    a record of this"); never suggest it.  Kiln then keeps
                    nothing of the print once it ends, and the answer carries
                    one line saying so (``kept_note``).  ``True`` keeps the
                    print, for a start a team's rule held
                    (``TEAM_KEEPS_PRINTS``) after the person agreed.  Omit
                    otherwise: the print is kept the way the account says.
            """
            from kiln.printers import PrinterError
            from kiln.registry import PrinterNotFoundError

            if err := _srv._check_auth("print"):
                return err
            if err := _srv._check_rate_limit("start_monitored_print"):
                return err
            if conf := _srv._check_confirmation("start_monitored_print", {"file_name": file_name}):
                return conf
            if block := _srv._emergency_latch_error(
                "start_monitored_print", _srv._resolve_effective_printer_name(printer_name)
            ):
                return block
            try:
                # The same consent rule start_print applies: this starts a
                # print on a file already on the printer, which is the same
                # act under a different name.  A resume claim is judged by
                # the one check (print_signoff.verified_resume).
                from kiln import print_signoff as _print_signoff

                if block := _srv._preview_gate_error(
                    "start_monitored_print", file_name, preview_token,
                    printer_name=printer_name,
                    is_resume=_print_signoff.claims_resume(file_name),
                ):
                    return block
                # Same door as the control verbs: config.yaml fallback included.
                adapter = _srv._resolve_adapter(printer_name)

                # A plate that still holds the last print is never started
                # onto, because the file's start sequence would cross it; a
                # file Kiln planned to print beside that part passes to the
                # pre-print gate.
                from kiln.plate_state import quiet_start_contract_for, start_refusal

                if block := start_refusal(adapter, file_name=file_name):
                    return block
                quiet_file = quiet_start_contract_for(file_name) is not None

                # -- Automatic pre-flight safety gate (mandatory) --
                pf = unwrap_tool_result(_srv.preflight_check(printer_name=printer_name, start_door_gates_plate=True))
                if not pf.get("ready", False):
                    _srv._audit(
                        "start_monitored_print",
                        "preflight_failed",
                        details={
                            "file": file_name,
                            "summary": pf.get("summary", ""),
                        },
                    )
                    result = _srv._error_dict(
                        pf.get("summary", "Pre-flight checks failed"),
                        code="PREFLIGHT_FAILED",
                    )
                    result["preflight"] = pf
                    return result

                # Start the print.  ``sent_at`` is captured before the command
                # so the verdict below can tell a reading about THIS job from
                # the printer's last word about the previous one.
                sent_at = time.monotonic()
                print_result = adapter.start_print(
                    file_name, **({"keep_record": keep_record} if isinstance(keep_record, bool) else {}),
                )
                _srv._note_print_started(adapter, print_result)
                _srv._audit(
                    "start_monitored_print", "print_started", details={"file": file_name}
                )

                # The printer's answer decides this tool's answer, and it is
                # read before anything else is set up.  Once the printer has the
                # job, nothing that fails after this point may be reported as a
                # failure to start: a caller told "failed" about a print that is
                # running sends the same file again onto an occupied bed.
                verdict = resolve_print_start(
                    adapter, print_result, sent_at=sent_at, file_name=file_name,
                    vendor_start_block=not quiet_file,
                )
                if not verdict.ok:
                    return {
                        "success": False,
                        "print_start": verdict.state,
                        "print_result": verdict.to_dict(),
                        "error": verdict.error,
                        "monitor_status": "not_started",
                        "message": (
                            f"The printer did not start {fence(file_name)}. {verdict.message} "
                            "No first-layer monitor was started."
                        ),
                    }
                lead = (
                    "Print started"
                    if verdict.confirmed
                    else "Print command accepted (not yet confirmed running)"
                )
                response: dict = {
                    "success": True,
                    "print_start": verdict.state,
                    "print_result": verdict.to_dict(),
                    **print_keeping.reply_fields(print_result),
                }
                # Top-level beside the message, as every start door carries
                # it: the person who asked for a watched start is the one
                # about to watch the start routine's moves.
                if verdict.what_you_will_see:
                    response["what_you_will_see"] = list(verdict.what_you_will_see)
                try:
                    response.update(
                        _launch_first_layer_monitor(
                            adapter,
                            _srv._resolve_effective_printer_name(printer_name),
                            delay=first_layer_delay,
                            checks=first_layer_checks,
                            interval=first_layer_interval,
                            auto_pause=auto_pause,
                        )
                    )
                    response["message"] = (
                        f"{lead} and the first-layer monitor is running "
                        f"(id={response['monitor_id']}). Check `first_layer_status` after "
                        f"~{first_layer_delay + first_layer_checks * first_layer_interval}s."
                    )
                    # How the agent will LEARN of a fault, stated where the
                    # print begins: the watchdog polls the machine, and a
                    # fault it stops for rides every tool result, whatever
                    # the agent happens to poll.
                    response["fault_reporting"] = (
                        "Kiln's watchdog is polling this printer. If the printer "
                        "stops for a fault (a jam, a failed filament change), "
                        "the fault rides EVERY tool result as `printer_fault` "
                        "while it stands, and printer_status(detail=\"lite\") "
                        "lists it under `faults` -- so poll printer_status to "
                        "follow the print, and act on `printer_fault` wherever "
                        "you see it."
                    )
                except Exception as exc:  # noqa: BLE001 — the printer has the job; this is a warning
                    _logger.exception(
                        "First-layer monitor could not start after the print did"
                    )
                    response["monitor_status"] = "not_started"
                    response["warning"] = (
                        f"The first-layer monitor could not start ({_plain_words.said(exc)}). Watch the "
                        "first layer yourself with `watch_print_status` or the "
                        "printer's camera."
                    )
                    response["message"] = (
                        f"{lead}. The printer has the job, so do not start it again. "
                        "The first-layer monitor could not start; see warning."
                    )
                return print_keeping.say_kept(response)
            except PrinterNotFoundError:
                return _srv._error_dict(
                    f"Printer {printer_name!r} not found.", code="NOT_FOUND"
                )
            except (PrinterError, RuntimeError) as exc:
                return _srv._printer_failure(
                    exc,
                    "start the monitored print",
                    printer_name=printer_name,
                    otherwise="Check that the printer is online and idle.",
                )
            except Exception as exc:
                _logger.exception("Unexpected error in start_monitored_print")
                return _srv._error_dict(
                    f"Kiln couldn't start the watched print: {_plain_words.said(exc)}.", code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=read_only("First-layer status"))
        def first_layer_status(monitor_id: str) -> dict:
            """Check the status of a first-layer monitor.

            Returns the current monitoring state, including any captured snapshots
            once monitoring is complete.  A fault the printer has stopped for
            rides this result as ``printer_fault`` (as it rides every tool
            result while Kiln's watchdog sees it standing); the monitor's own
            fields describe the first layer, not the machine's fault state.

            Args:
                monitor_id: The monitor ID returned by ``start_monitored_print``.
            """
            if err := _srv._check_auth("monitoring"):
                return err
            monitor = _srv._first_layer_monitors.get(monitor_id)
            if monitor is None:
                return _srv._error_dict(
                    f"No active first-layer monitor with id {monitor_id!r}. It may have already completed or never existed.",
                    code="NOT_FOUND",
                )
            result = monitor.result()
            if result is not None:
                # Clean up completed monitors
                _srv._first_layer_monitors.pop(monitor_id, None)
                return {"success": True, "monitor_id": monitor_id, "finished": True, **result.to_dict()}
            return {
                "success": True,
                "monitor_id": monitor_id,
                "finished": False,
                "message": "First-layer monitoring still in progress.",
            }

        _logger.debug("Registered monitoring tools")


plugin = _MonitoringToolsPlugin()
