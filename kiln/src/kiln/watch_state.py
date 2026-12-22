"""What Kiln itself is watching on this printer, right now.

The coverage statement has two layers.  Layer 1 is what the PRINTER's own
detectors watch, from the makers' pages (kiln-pro).  This module is the
input for layer 2 — what KILN adds on this machine — and it reports FACTS
read from the watchers actually running in this process: the live
connection itself, which surfaces a printer's own faults on every read
whoever started the job, the print watchdog a running Kiln server attaches
to each print it starts and retires when it sees that print end or can tell it is gone, an opt-in health session, a background watch, whether a camera
Kiln can read exists, and whether the kiln-pro vision detector is armed to
read the frames.  Never what a
watcher could do in principle: an unattached watchdog is reported
unattached, a print Kiln did not start has no watchdog, and a camera
nobody registered is not readable.

Each watcher's rules are described here in plain words, beside the code
that runs them, and travel WITH the state — a reader off this machine (the
hosted monitor door) then renders what THIS Kiln actually runs, not what
its own copy of Kiln would.  Which failure classes those rules cover, and
how to say it, is kiln-pro's judgement; public Kiln states the facts.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: The wire's own version, so a reader can tell a state it does not know
#: how to read from one it does.
WATCH_STATE_KIND = "kiln.watch.v1"


def _watcher_words() -> dict[str, dict[str, Any]]:
    """Every Kiln watcher's rules in plain words, derived from the code that
    runs them — the thresholds are read, never retyped."""
    from kiln.print_health_monitor import MonitorPolicy
    from kiln.print_watchdog import (
        DEFAULT_BED_DROP_C,
        DEFAULT_NEVER_ACTIVE_TIMEOUT_S,
        DEFAULT_POLL_INTERVAL,
        DEFAULT_TOOL_DROP_C,
        MAX_ESTOP_ATTEMPTS,
    )
    from kiln.printers.progress_motion import stall_threshold_seconds

    health = MonitorPolicy()
    return {
        # First, because it is the only one that needs no print — and its
        # absence from this list is what makes the report read as "nothing is
        # watching" while Kiln's open connection is parsing the very fault
        # the user has to point out.
        "connection": {
            "title": "the live connection",
            "attached": (
                "whenever Kiln can reach the printer, whether or not Kiln "
                "started what it is doing"
            ),
            "checks": {
                "printer_fault": (
                    "a fault the printer itself reports, which becomes the "
                    "machine's state on every read rather than a field under "
                    "it, and is noticed once when it appears"
                ),
            },
            "acts": (
                "reports only; it never stops or commands a printer, because "
                "the job may be one a person started by hand"
            ),
        },
        "watchdog": {
            "title": "the print watchdog",
            "attached": (
                "to every print a running Kiln server starts, from the moment "
                "the printer accepts it until Kiln sees that print end -- or, "
                "stopping nothing, until the printer has taken up no job for "
                f"{DEFAULT_NEVER_ACTIVE_TIMEOUT_S / 60:.0f} minutes, or is running a "
                "print Kiln can tell is a different one after Kiln lost sight of "
                "this one; a print Kiln cannot tell apart keeps it"
            ),
            "poll_seconds": DEFAULT_POLL_INTERVAL,
            "acts": (
                "emergency-stops the printer on a red flag, reads back whether the "
                f"stop landed, and commands it again up to {MAX_ESTOP_ATTEMPTS} "
                "times when it did not"
            ),
            "red": {
                "print_error": "an error the printer reports while it keeps printing",
                "hms_blocklist": "a printer fault code on the block list",
                "tool_drop": f"the hotend dropping {DEFAULT_TOOL_DROP_C:.0f} °C below its target",
                "bed_drop": f"the bed dropping {DEFAULT_BED_DROP_C:.0f} °C below its target",
                "tool_warmup_timeout": "the hotend never reaching its target",
                "bed_warmup_timeout": "the bed never reaching its target",
            },
            "yellow": {
                # Each entry is a short noun phrase: the inline monitor and the
                # web Monitor say the latest flag's words as the one status
                # sentence ("Watchdog: a weak Wi-Fi signal."), so a rule's
                # mechanics -- once per code, judged against the printer's own
                # countdown, reported and never acted on -- belong in the
                # watchdog's docstring, not on that line.
                "fault_needs_person": "a fault the printer has stopped for",
                "stalled": f"no progress for {stall_threshold_seconds() / 60:.0f} minutes while printing",
                "wifi_weak": "a weak Wi-Fi signal",
                "chamber_fan_stalled": "a stalled chamber fan",
                "tool_warmup_slow": "the hotend warming slowly",
                "bed_warmup_slow": "the bed warming slowly",
            },
        },
        "health": {
            "title": "a health session",
            "started_by": "start_printer_health_monitoring",
            "checks": {
                "thermal_drift": (
                    f"the hotend or bed moving more than {health.temp_drift_threshold:.0f} °C away from "
                    f"its setting after reaching it ({health.temp_drift_threshold * 2:.0f} °C is critical), "
                    "or not warming up or cooling down when it should, or heating up while switched off"
                ),
                "progress_stall": f"no progress for {health.stall_timeout} s",
                "filament_sensor": "the printer's own filament sensor, when it reports one",
                "power_draw": "an unusual power draw, when the printer reports it",
                "webcam_quality": "the camera feed going dark or frozen",
                "connection": "the printer dropping off the network",
            },
            "acts": "pauses the print on a confident failure; cancels only on a sustained thermal critical and only when told to",
        },
        "watch": {
            "title": "a background watch",
            "started_by": "watch_print",
            "checks": {
                "camera_vs_progress": "the camera showing the bed changing while progress stands still",
                "progress_stall": "no progress past its stall timeout",
                "terminal_state": "the print ending, failing, or the printer going offline",
            },
            "acts": "collects snapshots for your agent's eyes; cancels at a chosen percent when asked",
        },
        "first_layer": {
            "title": "first-layer snapshots",
            "started_by": "start_monitored_print",
            "checks": {
                "first_layer_frames": "snapshots of the first layers for your agent's eyes",
            },
            "acts": "pauses the print when your agent reports a failure",
        },
        "vision": {
            "title": "the vision detector",
            "needs": "a background watch or first-layer snapshots, and a camera Kiln can read",
            "checks": {
                "telemetry_camera_mismatch": "the spaghetti or tangle signature: the bed changing on camera while progress is stuck",
                "camera_stale": "a camera feed frozen while the print advances",
            },
            "acts": "raises an alert the recovery engine reads",
        },
    }


def _connection_state(adapter: Any) -> dict[str, Any]:
    """Whether Kiln holds a live connection to this printer.

    The watcher that needs no print, and the answer to the question the
    other blocks quietly get wrong.  When a filament load started at the
    printer's own touchscreen fails while the watchdog is unattached and no
    health session or watch is running, every other block in this state
    reads false and the report says, in effect, that nothing is watching —
    while Kiln is connected the whole time and has already parsed the
    code.  What is missing is not a watcher; it is this fact.

    ``live`` is about the connection, not about the printer being healthy:
    an adapter the caller could resolve is one Kiln can read, and a read is
    what surfaces a fault.
    """
    return {"live": adapter is not None}


def _camera_state(adapter: Any) -> dict[str, Any]:
    from kiln.printers.base import adapter_has_camera

    if adapter is None:
        return {"readable": False, "source": None}
    registered = getattr(adapter, "external_camera", None)
    if registered is not None:
        return {"readable": True, "source": "registered"}
    # No camera of the person's is registered, so a camera Kiln can read is the printer's own.
    readable = adapter_has_camera(adapter)
    return {"readable": readable, "source": "printer" if readable else None}


def _stall_threshold_seconds() -> float:
    from kiln.printers.progress_motion import stall_threshold_seconds

    return stall_threshold_seconds()


def _watchdog_state(printer_name: str) -> dict[str, Any]:
    from kiln import server as _srv

    with _srv._print_watchdogs_lock:
        watchdog = _srv._print_watchdogs.get(printer_name)
    if watchdog is None:
        return {"attached": False, "running": False}
    try:
        status = watchdog.status()
    except Exception as exc:  # noqa: BLE001 — a watchdog that cannot report is not running
        logger.debug("watchdog status unreadable for %r: %s", printer_name, exc)
        return {"attached": True, "running": False}
    block = {
        "attached": True,
        "running": bool(status.get("running")),
        "poll_seconds": getattr(watchdog, "_poll_interval", None),
        # The stall rule's number is the shared detector's, not the watchdog's.
        "stall_seconds": _stall_threshold_seconds(),
        "red_flags": len(status.get("red_flags") or []),
        "yellow_flags": len(status.get("yellow_flags") or []),
        # The latest flags themselves, so a surface can say WHICH rule was
        # raised ("a weak Wi-Fi signal", from the rule words above) rather
        # than only how many.  Bounded: a stall re-reported every poll must
        # not grow the wire.
        "flags": [
            {"kind": f.get("kind"), "rule": f.get("rule"), "message": f.get("message")}
            for f in (status.get("flags") or [])[-_FLAGS_CARRIED:]
            if isinstance(f, dict)
        ],
    }
    # The fault on the watchdog's latest reading, in the shared banner's
    # words, so a poller reading only this block sees the code and what
    # to do -- a count of one yellow flag says neither.
    fault = _current_fault(watchdog, printer_name)
    if fault is not None:
        block["fault"] = fault
    return block


def _current_fault(watchdog: Any, printer_name: str) -> dict[str, Any] | None:
    """A watchdog's fault banner, or ``None``; a double without one has none."""
    read = getattr(watchdog, "current_fault", None)
    if not callable(read):
        return None
    try:
        return read(printer_name)
    except Exception as exc:  # noqa: BLE001 — an unreadable fault is no banner, never a broken block
        logger.debug("watchdog fault unreadable for %r: %s", printer_name, exc)
        return None


#: The key the fault banner rides under on every tool result, and inside
#: the ``kiln_watch`` watchdog block.
RESULT_FAULT_KEY = "printer_fault"


def watched_printer_faults() -> list[dict[str, Any]]:
    """Every fault standing on a printer a RUNNING watchdog is watching.

    One banner per faulted printer, each naming its machine.  A watchdog
    that has stopped or retired holds a reading from before it left, so
    its fault is not a fact about the machine now and is not reported.
    Never raises; a registry it cannot read is an empty list.
    """
    from kiln import server as _srv

    try:
        with _srv._print_watchdogs_lock:
            watchdogs = list(_srv._print_watchdogs.items())
    except Exception:  # noqa: BLE001 — no registry, no faults to report
        return []
    faults: list[dict[str, Any]] = []
    for name, watchdog in watchdogs:
        try:
            if not watchdog.status().get("running"):
                continue
        except Exception:  # noqa: BLE001 — a watchdog that cannot report is not running
            continue
        fault = _current_fault(watchdog, name)
        if fault is not None:
            faults.append(fault)
    return faults


def _ride(inner: Any, key: str, payload: Any, note: str) -> None:
    """Put *payload* on a tool result under *key*, and *note* as a text block.
    A result that already carries the key is left alone."""
    from kiln.local_stage import _result_as_dict
    from kiln.mcp_compat import result_structured_content, set_result_structured_content

    sc = result_structured_content(inner)
    if not isinstance(sc, dict):
        # Seed from the tool's own output: a host that prefers
        # structuredContent shows THIS and nothing else, so seeding
        # with only the banner would hide the result it rides on.
        sc = _result_as_dict(inner) or {}
    else:
        sc = dict(sc)
    if key in sc:
        return
    if sc:
        sc[key] = payload
        set_result_structured_content(inner, sc)
    content = getattr(inner, "content", None)
    if note and isinstance(content, list):
        try:
            from mcp.types import TextContent

            content.append(TextContent(type="text", text=note))
        except Exception:  # noqa: BLE001 — the structured key still carries it
            logger.debug("banner text block not appended", exc_info=True)


#: The key a late print report rides under (:func:`_attach_late_report`).
RESULT_LATE_REPORT_KEY = "print_report_due"


def _attach_late_report(inner: Any, ctx: Any, name: str | None) -> None:
    """Say on this tool result that the person is owed a print report, when
    the agent stopped waiting on a running print and none has been shown for
    longer than the rule allows (:func:`kiln.report_clock.overdue`): an agent
    doing other work with Kiln is told on the call it is making.  The live
    panel's own polls are read by no agent and never use the line up.  Never
    raises.
    """
    try:
        from kiln.mcp_compat import result_is_error
        from kiln.runtime_env import is_hosted_multitenant

        if (name or "").startswith("kiln_monitor") or result_is_error(inner) or is_hosted_multitenant():
            return
        from kiln.report_clock import overdue
        from kiln.watch_plan import LOCAL_WAIT_TOOL, MONITOR_TOOL, STOP_PHRASE, call_of

        for printer in overdue():
            said = (
                f"The person is owed a report on the print that is on{f' {printer}' if printer else ''}: call "
                f"{call_of(MONITOR_TOOL, printer)} now and show them the whole report, then go back to "
                f"{call_of(LOCAL_WAIT_TOOL, printer)}. If they said \"{STOP_PHRASE}\", leave it."
            )
            _ride(inner, RESULT_LATE_REPORT_KEY, said, said)
    except Exception:  # noqa: BLE001 — a reminder must never break a tool result
        logger.debug("late report line not attached", exc_info=True)


def _attach_fault_banner(inner: Any, ctx: Any, name: str | None) -> None:
    """Put the standing fault on this tool result, whatever the tool was.

    MCP gives a server no way to push a message into the model's context;
    the only channel is the results of the calls the agent makes.  So the
    banner rides EVERY result while a watched printer is faulted -- the
    agent polling ``ams_status`` for a color change sees it there, on the
    call it is actually making, instead of on the one it did not think to
    make.  It rides twice: as ``printer_fault`` in the structured content
    for a host that renders that, and as a text block for a host that
    shows the text.  One shared builder (:func:`fault_banner`), no per-tool
    branch; a result that already carries the key is left alone.  Never
    raises -- a banner must never break the result it rides on.
    """
    try:
        from kiln.mcp_compat import result_is_error

        if result_is_error(inner):
            return
        # The hosted server runs one process for every tenant, and its
        # watchdog registry is nobody's printer: said here, the way the
        # update nudge says it, never left to the registry being empty.
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return
        faults = watched_printer_faults()
        if not faults:
            return
        note = "\n".join(str(f.get("note") or "") for f in faults).strip()
        _ride(inner, RESULT_FAULT_KEY, faults[0] if len(faults) == 1 else faults, note)
    except Exception:  # noqa: BLE001 — a banner must never break a tool result
        logger.debug("printer fault banner not attached", exc_info=True)


def install_fault_banner(mcp: Any) -> bool:
    """Wrap the lowlevel handler so every result can carry the banner."""
    try:
        from kiln.mcp_compat import wrap_call_tool_result

        return bool(wrap_call_tool_result(mcp, _attach_fault_banner)) and bool(wrap_call_tool_result(mcp, _attach_late_report))
    except Exception:  # noqa: BLE001 — optional surface, never fatal
        logger.debug("printer fault banner hook not installed", exc_info=True)
        return False


#: How many of the watchdog's most recent flags ride the watch state.
_FLAGS_CARRIED = 5


def _first_layer_state(printer_name: str) -> dict[str, Any]:
    """Whether a first-layer session is running on *printer_name*.

    ``start_monitored_print`` files each session in the server's own
    registry, so this is a fact read off this process -- which is what lets
    the coverage statement say the first layers are WATCHED.  Without this
    reader the block carries no such fact, and a print with a live
    first-layer session reads "not watched: the first layer" while Kiln is
    looking at its first layers.
    """
    from kiln import server as _srv

    live = 0
    for monitor in list(getattr(_srv, "_first_layer_monitors", {}).values()):
        if getattr(monitor, "_printer_name", None) != printer_name:
            continue
        if getattr(monitor, "running", False):
            live += 1
    if not live:
        return {"active": False, "count": 0}
    return {"active": True, "count": live}


def _health_state(printer_name: str) -> dict[str, Any]:
    from kiln.print_health_monitor import get_print_health_monitor

    monitor = get_print_health_monitor()
    sessions = monitor.list_sessions(printer_name=printer_name, watching=True)
    if not sessions:
        return {"active": False}
    policy = sessions[-1].policy
    background = getattr(monitor, "_background_monitors", {}).get(printer_name)
    return {
        "active": True,
        "interval_seconds": getattr(background, "interval_seconds", None)
        or policy.check_interval_seconds,
        "stall_seconds": policy.stall_timeout,
        "temp_drift_c": policy.temp_drift_threshold,
        "auto_pause": bool(policy.auto_pause_on_failure),
        "auto_cancel_on_emergency": bool(policy.auto_cancel_on_emergency),
    }


def _watch_state(printer_name: str) -> dict[str, Any]:
    from kiln import server as _srv

    live = []
    for watcher in list(getattr(_srv, "_watchers", {}).values()):
        if getattr(watcher, "_printer_name", None) != printer_name:
            continue
        thread = getattr(watcher, "_thread", None)
        if thread is not None and thread.is_alive():
            live.append(watcher)
    if not live:
        return {"active": False, "count": 0}
    return {
        "active": True,
        "count": len(live),
        "snapshot_interval": min(
            int(getattr(w, "_snapshot_interval", 0) or 0) for w in live
        ) or None,
        "stall_seconds": min(int(getattr(w, "_stall_timeout", 0) or 0) for w in live) or None,
    }


def still_watching(printer_name: str, *, adapter: Any = None, besides: Any = None) -> list[str]:
    """What in this process is watching *printer_name* right now, in words,
    leaving out the background watch *besides*.

    A printer goes by more than one name (its own, and ``default``), so every
    name this one answers to is read, and any watchdog holding *adapter*.
    Only what is seen running is named; a reader that fails names nothing.
    """
    from kiln import server as _srv

    names = {printer_name}
    try:
        names.add(_srv._resolve_effective_printer_name(printer_name))
        with _srv._print_watchdogs_lock:
            names.update(
                name for name, dog in _srv._print_watchdogs.items()
                if adapter is not None and getattr(dog, "_adapter", None) is adapter
            )
    except Exception:  # noqa: BLE001 — the name as given still gets an answer
        logger.debug("names for %r not resolved", printer_name, exc_info=True)

    def _another_watch() -> bool:
        return any(
            watcher is not besides
            and getattr(watcher, "_printer_name", None) in names
            and getattr(watcher, "_result", None) is None
            and getattr(watcher, "_thread", None) is not None
            and watcher._thread.is_alive()
            for watcher in list(getattr(_srv, "_watchers", {}).values())
        )

    readers = (
        ("its print watchdog", lambda: any(_watchdog_state(n).get("running") for n in names)),
        ("a health session", lambda: any(_health_state(n).get("active") for n in names)),
        ("another background watch", _another_watch),
        ("its first-layer check", lambda: any(_first_layer_state(n).get("active") for n in names)),
    )
    seen = []
    for words, read in readers:
        try:
            if read():
                seen.append(words)
        except Exception:  # noqa: BLE001 — what cannot be read is not claimed
            logger.debug("watch reader failed for %r", printer_name, exc_info=True)
    return seen


def printers_watched_here() -> list[str]:
    """The printers this process is watching a print on right now.

    Read from the same registries the watch state reports: a running print
    watchdog, a live background watch, a running first-layer session or an
    active health session.  A process that never loaded Kiln's server (the
    terminal, the bridge supervisor) watches nothing.  Never raises; a reader
    that fails counts its printer as watched, so anything waiting for the
    watching to end waits rather than guessing it is over.
    """
    import sys

    srv = sys.modules.get("kiln.server")
    if srv is None:
        return []
    names: set[str] = set()
    try:
        with srv._print_watchdogs_lock:
            names.update(srv._print_watchdogs)
        for registry in ("_watchers", "_first_layer_monitors"):
            for item in list(getattr(srv, registry, {}).values()):
                name = getattr(item, "_printer_name", None)
                if isinstance(name, str) and name:
                    names.add(name)
        health = sys.modules.get("kiln.print_health_monitor")
        if health is not None:
            for session in health.get_print_health_monitor().list_sessions():
                names.add(session.printer_name)
    except Exception:  # noqa: BLE001 — what could not be listed is not watched
        logger.debug("watched printers not listed", exc_info=True)
    readers = (
        (_watchdog_state, "running"),
        (_watch_state, "active"),
        (_first_layer_state, "active"),
        (_health_state, "active"),
    )
    watched = []
    for name in sorted(names):
        for read, key in readers:
            try:
                seen = bool(read(name).get(key))
            except Exception:  # noqa: BLE001 — unreadable is not proof it stopped
                logger.debug("watch reader failed for %r", name, exc_info=True)
                seen = True
            if seen:
                watched.append(name)
                break
    return watched


def _vision_state() -> dict[str, Any]:
    from kiln.server import _pro_bridge

    pro = _pro_bridge()
    armed = False
    if pro is not None:
        try:
            armed = bool(pro.is_available("vision"))
        except Exception:  # noqa: BLE001 — an unreadable bridge is an unarmed detector
            armed = False
    return {"armed": armed}


def _names_of(name: str, adapter: Any) -> list[str]:
    """Every name this process holds *adapter*'s printer under, *name* first.

    A printer goes by more than one name (its saved name, and ``default``
    while it is the active one), and a watch is filed under the name the call
    that started it used, which may be a mention of the printer as a person
    typed it.
    """
    names = [name]
    if adapter is None:
        return names
    from kiln import server as _srv

    try:
        registry = _srv._get_registry()
        held = [other for other, one in registry.list_all().items() if one is adapter]
        with _srv._print_watchdogs_lock:
            held += [
                other for other, dog in _srv._print_watchdogs.items()
                if getattr(dog, "_adapter", None) is adapter
            ]
    except Exception:  # noqa: BLE001 — the name as given still gets an answer
        logger.debug("names for %r not resolved", name, exc_info=True)
        return names
    names.extend(other for other in dict.fromkeys(held) if other not in names)
    # A watch filed under a mention of this printer is a watch on it.
    for typed in _names_watches_are_filed_under():
        if typed in names:
            continue
        try:
            if registry.resolve_name(typed) in names:
                names.append(typed)
        except Exception:  # noqa: BLE001 — a name that reaches no printer is not this one's
            continue
    return names


def _names_watches_are_filed_under() -> list[str]:
    """Every name a background watch, a first-layer check or a health
    session in this process is filed under."""
    from kiln import server as _srv

    filed: list[Any] = []
    for store in ("_watchers", "_first_layer_monitors"):
        filed += [getattr(item, "_printer_name", None) for item in list(getattr(_srv, store, {}).values())]
    try:
        from kiln.print_health_monitor import get_print_health_monitor

        filed += [session.printer_name for session in get_print_health_monitor().list_sessions()]
    except Exception:  # noqa: BLE001 — sessions that cannot be listed add no name
        logger.debug("health sessions not listed", exc_info=True)
    return list(dict.fromkeys(n for n in filed if isinstance(n, str) and n))


def _across(read: Any, names: list[str], *on: str) -> dict[str, Any]:
    """*read*'s block for the printer that goes by *names*.

    The block of the first name with something on (each key of *on* in
    turn), its ``count`` the total over the names; the first name's block
    when nothing is on under any of them.
    """
    blocks = [read(names[0])]
    for name in names[1:]:
        try:
            blocks.append(read(name))
        except Exception:  # noqa: BLE001 — one name's failure costs that name only
            logger.debug("watch reader failed for %r", name, exc_info=True)
    for key in on:
        found = [block for block in blocks if block.get(key)]
        if found:
            block = dict(found[0])
            if "count" in block:
                block["count"] = sum(int(b.get("count") or 0) for b in found)
            return block
    return blocks[0]


def kiln_watch_state(
    printer_name: str | None, *, adapter: Any = None, state_word: str | None = None
) -> dict[str, Any]:
    """The live facts about what Kiln is watching on *printer_name*.

    Reads this process's registries — never a promise.  Every part is
    read on its own, so one failing reader costs its own block and never
    the others; the block is then reported in its "nothing" shape rather
    than dropped, because a missing block is indistinguishable from a
    watcher that is off.

    *adapter* is the printer's adapter when the caller holds one (no
    adapter means no camera can be read); *state_word* is the machine
    state the caller has already read, so ``printing`` says whether a
    print is on the machine without a second network read — ``None``
    when the caller did not have one.
    """
    from kiln import server as _srv
    from kiln.monitor_payload import is_active_print_state

    try:
        name = _srv._resolve_effective_printer_name(printer_name)
    except Exception:  # noqa: BLE001 — an unresolvable name still gets a state, keyed as given
        name = printer_name or ""

    names = _names_of(name, adapter)
    state: dict[str, Any] = {
        "kind": WATCH_STATE_KIND,
        "printer_name": name,
        "printing": is_active_print_state(state_word) if isinstance(state_word, str) else None,
    }
    readers = (
        ("connection", lambda: _connection_state(adapter), {"live": False}),
        ("camera", lambda: _camera_state(adapter), {"readable": False, "source": None}),
        (
            "watchdog",
            lambda: _across(_watchdog_state, names, "running", "attached"),
            {"attached": False, "running": False},
        ),
        ("health", lambda: _across(_health_state, names, "active"), {"active": False}),
        ("watch", lambda: _across(_watch_state, names, "active"), {"active": False, "count": 0}),
        ("first_layer", lambda: _across(_first_layer_state, names, "active"), {"active": False, "count": 0}),
        ("vision", _vision_state, {"armed": False}),
        ("watchers", _watcher_words, {}),
    )
    for key, read, fallback in readers:
        try:
            state[key] = read()
        except Exception as exc:  # noqa: BLE001 — one reader's failure is its own block only
            logger.debug("watch state reader %s failed for %r: %s", key, name, exc)
            state[key] = dict(fallback)
    return state
