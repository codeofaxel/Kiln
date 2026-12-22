"""The watch plan: what the agent does after a print starts, said on every door.

Every print start hands the agent a plan: what the person is shown and when,
how to wait between, and how the person changes it.

Kiln follows each print until it ends.  Its whole report goes to the person
every :data:`REPORT_EVERY_S` or every :data:`REPORT_EVERY_PERCENT` of the
print, whichever comes first; at each checkpoint; and at once when the print
pauses or the printer names a new fault.  The person's own pace replaces the
rule the moment they give one.  The wait keeps that clock
(:mod:`kiln.report_clock`) and hands the report over, so the plan only says
to show it and wait again.

The loop is one blocking tool the agent calls again and again
(``await_print_completion`` on a local install, ``watch_printer`` on the
hosted connector): each call waits up to ``wait_s`` and returns when a report
is due, something changed or the time is up.  A host that runs tools in the
background (MCP tasks, see :mod:`kiln.mcp_tasks`) waits for as long as the
print takes (``background``).

Every report is a turn the person's AI plan pays for, and so is a wait that
returns with nothing new; ``cost`` and the plan's sentence state how many a
watch to the end takes.

This module is the FLOOR: the same looks for every part.  Kiln's servers can
serve a plan for the print itself (https://kiln3d.com); without it the floor
is the whole answer.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, NamedTuple

__all__ = [
    "END_ONLY_PHRASE",
    "LOCAL_WAIT_S",
    "LOCAL_WAIT_TOOL",
    "REPORT_EVERY_PERCENT",
    "REPORT_EVERY_S",
    "STOP_PHRASE",
    "after_a_report",
    "build_watch_plan",
    "call_of",
    "how_to_watch",
    "report_every_s",
    "short_wait_said",
    "wait_for_host",
    "waits_per_report",
    "waits_said",
]

#: The local install's waiting tool: blocks up to ``timeout`` seconds and
#: returns when a report is due, at a pause, a fault or a hardware stop, at
#: the end of the print, or at the timeout.
LOCAL_WAIT_TOOL = "await_print_completion"

#: The tool that opens the live monitor and writes the report.
MONITOR_TOOL = "monitor_print"

#: The words that end the watch.  Said in the plan's sentence so the person
#: knows them, and read by nothing but the agent: the loop is the agent's.
STOP_PHRASE = "stop watching"

#: How often the person is shown the whole report: this many seconds after
#: the last one, or this much more of the print, whichever comes first.
REPORT_EVERY_S = 600
REPORT_EVERY_PERCENT = 10

#: Seconds after the start for the first look, timed to land in the first
#: layer once the printer's start sequence is done.
FIRST_LAYER_AT_S = 180

#: The second look, once the early layers are down.
EARLY_LAYERS_AT_S = 600

#: How long one blocking wait may run in each app, by the name the app gives
#: at the handshake: the app's own limit on one tool call, read from its
#: maker's documentation or source, less a margin, and never past one
#: report's interval.  A row matches the whole name or the name up to a
#: ``-``; the first match wins.  A short wait costs the person turns; a wait
#: the app cuts off shows them an error, so an app nobody has read gets
#: :data:`UNREAD_APP_WAIT_S`.
HOST_WAIT_S: tuple[tuple[str, int], ...] = (
    ("claude-code", 600),
    ("opencode", 585),
    ("gemini-cli-mcp-client", 585),
    ("hermes-agent", 285),
    ("goose", 285),
    ("qwen-cli-mcp-client", 285),
    ("cursor-vscode", 105),
    ("claude-ai", 120),
    ("visual-studio-code", 120),
    ("code-oss", 120),
)
UNREAD_APP_WAIT_S = 45

#: Codex ends a tool call at 300 seconds from this version on, and at 60 before it.
_CODEX_NAME, _CODEX_LONG_FROM, _CODEX_LONG_S = "codex-mcp-client", (0, 150), 285

#: The setting that lifts an app's limit on one tool call, where its maker names one.
HOST_WAIT_SETTING: tuple[tuple[str, str], ...] = (
    (_CODEX_NAME, "tool_timeout_sec"),
    ("kimi-code", "tool_timeout_ms"),
    ("openclaw", "requestTimeoutMs"),
    ("cline", "timeout"),
    ("zed", "context_server_timeout"),
)

#: Claude Code may move a long call to the background by itself.
_MOVED_TO_BACKGROUND_NOTE = (
    " If your app moves this call to the background, do not call it again: carry on, and when its result arrives, "
    "show the report and start the next wait."
)


#: How long one wait may run on a local install.  The local blocking tools
#: suggest clients allow 120 s; a wait longer than the host's own tool-call
#: limit is cut off mid-wait and reads as a failure.
LOCAL_WAIT_S = 120

#: How long before a hardware stop the agent says to be at the printer, and
#: how long after the resume it looks at the layer laid over the parts.
STOP_APPROACH_S = 120
AFTER_RESUME_S = 120

MODE_TO_THE_END = "to_the_end"

#: The rule in the person's words, for the plan's sentence.
REPORT_RULE_SAID = (
    f"Kiln's full report here every {REPORT_EVERY_S // 60} minutes or every {REPORT_EVERY_PERCENT}% of the print, "
    "whichever comes first"
)

#: What the person says for reports at the end only; the wait takes it as ``report_every_minutes=0``.
END_ONLY_PHRASE = "only tell me when it's done"


def report_every_s(estimated_s: float | None) -> float:
    """Seconds between two reports of a print this long: the clock's, or a
    tenth of the print when that is sooner."""
    tenth = estimated_s * REPORT_EVERY_PERCENT / 100 if estimated_s else REPORT_EVERY_S
    return max(1.0, min(REPORT_EVERY_S, tenth))


def _minutes(seconds: float) -> int:
    return max(1, int(round(seconds / 60)))


def _span(seconds: float) -> str:
    """A wait's length as a person says it."""
    if seconds < 90:
        return f"{int(round(seconds))} seconds"
    count = _minutes(seconds)
    return "minute" if count == 1 else f"{count} minutes"


def _wakeups(window_s: float, wait_s: int) -> int:
    """How many waits a window costs, each returning after at most ``wait_s``."""
    return int(math.ceil(max(0.0, window_s) / max(1, wait_s)))


def waits_per_report(every_s: float, wait_s: int) -> int:
    """How many waits, each a turn, pass from one report to the next, the one
    that returns with the report included."""
    return max(1, _wakeups(every_s, wait_s))


def _named(name: str, row: str) -> bool:
    return name == row or name.startswith(f"{row}-")


class HostWait(NamedTuple):
    """How long one blocking wait may run in an app, and what is said of it."""

    seconds: int
    #: What the app's agent is told about its waits, ``""`` for most.
    note: str = ""
    #: The app's own setting that lifts its limit, where its maker names one.
    setting: str = ""


#: A limit the person has raised is one the agent may use: an explicit
#: timeout is honored, and every later wait offers it again.
_RAISED_LIMIT_NOTE = "pass that limit in seconds, less 15, as timeout from then on, up to 600."


def wait_for_host(host: Any) -> HostWait:
    """The wait that fits the app that said *host* of itself
    (:func:`kiln.agent_host.connected_host`).  No host is an app nobody has
    read."""
    name = "-".join(re.findall(r"[a-z0-9]+", str(getattr(host, "name", "") or "").lower()))
    if _named(name, _CODEX_NAME):
        version = tuple(int(n) for n in re.findall(r"\d+", str(getattr(host, "version", "") or ""))[:2])
        if len(version) == 2 and version >= _CODEX_LONG_FROM:
            return HostWait(_CODEX_LONG_S)
    seconds = next((s for row, s in HOST_WAIT_S if _named(name, row)), UNREAD_APP_WAIT_S)
    if _named(name, "claude-code"):
        return HostWait(seconds, _MOVED_TO_BACKGROUND_NOTE)
    if seconds != UNREAD_APP_WAIT_S:
        return HostWait(seconds)
    setting = next((word for row, word in HOST_WAIT_SETTING if _named(name, row)), "")
    if setting:
        return HostWait(seconds, (
            f" This app ends a tool call at 60 seconds unless its {setting} setting for Kiln is raised: tell the "
            f"person once that raising it means fewer turns, and once they have, {_RAISED_LIMIT_NOTE}"
        ), setting)
    return HostWait(seconds, f" If the person says this app lets one tool call run longer, {_RAISED_LIMIT_NOTE}")


def short_wait_said(wait_s: int, setting: str = "") -> str:
    """What the person is told where the short checks are most of the cost:
    asking for fewer reports leaves them, and what does remove them.  ``""``
    where one wait runs a minute or more."""
    if wait_s >= 60:
        return ""
    ways = f"Raising this app's {setting} setting for Kiln does, or say" if setting else "To end them, say"
    return (
        f" Kiln keeps each wait here to {wait_s} seconds so this app does not cut it off, and asking for fewer "
        f"reports does not remove those short checks. {ways} \"{STOP_PHRASE}\" and ask me for a report whenever you "
        "want one."
    )


def waits_said(wait_s: int, reports: int | None, wakeups: int | None, per_hour: int) -> str:
    """The clause that tells the person the waits between reports cost turns
    too, or ``""`` where they add none (a door that blocks on each wait
    wakes the agent between reports, and the person pays for those)."""
    if wakeups is not None and wakeups <= (reports or 0):
        return ""
    count = f"at most about {per_hour} turns an hour in all" if wakeups is None else f"at most about {wakeups} turns in all"
    return f", and a short check about every {_span(wait_s)} between them ({count})"


def call_of(tool: str, printer: str | None, **more: Any) -> str:
    """``tool(...)`` as the agent writes it, naming *printer* when there is one."""
    args = {"printer_name": printer, **more} if printer else more
    return f"{tool}({', '.join(f'{k}={json.dumps(v)}' for k, v in args.items())})"


def after_a_report(wait_call: str, monitor_call: str, *, panel_open: bool | None, picture: bool = True) -> str:
    """What the agent does with a report the wait just handed over.
    *panel_open* is whether the live panel is up in this app: ``False`` when
    this app draws it and it is not, ``None`` when this app draws none.
    *picture* is whether a still came with the report."""
    if not picture:
        return (
            "Show the person the whole `report` now, as written. Pictures are set to key moments, so add no camera "
            f"line for this one. Then call {wait_call} again."
        )
    show = (
        f"Call {monitor_call} now: it opens the live monitor again with this same report, so show the person the "
        "whole report from that answer"
        if panel_open is False
        else "Show the person the whole `report` now, as written"
    )
    return (
        f"{show}, then one line on what the camera shows, from the still in live_monitor.snapshot_file when there is "
        f"one. Then call {wait_call} again."
    )


def how_to_watch(
    *,
    wait_with: str = LOCAL_WAIT_TOOL,
    wait_s: int = LOCAL_WAIT_S,
    background: bool = False,
    printer: str | None = None,
    served: bool = False,
    wait_note: str = "",
) -> str:
    """What the agent does with the plan.  *served* is a plan that came from
    Kiln's servers: it may carry an ``upgrade_hint`` and ``notes``.
    *wait_note* is what :func:`wait_for_host` says of the app's waits."""
    if background:
        waiting = (
            f"call {call_of(wait_with, printer)} and carry on: your app runs it in the background and tells you when "
            "it returns."
        )
        staying = "After each return, start the wait again until the print ends."
        quiet = ""
    else:
        waiting = (
            f"keep calling {call_of(wait_with, printer, timeout=wait_s)} until the print ends.{wait_note}"
        )
        quiet = (
            " A slower pace does not stop the waits themselves: when the person picks one, say once that the watch "
            "still takes cost.wakeups_per_hour short check-ins an hour on their AI plan, and that "
            f"\"{STOP_PHRASE}\" ends those."
        )
        staying = (
            "Do not end your turn while the print is on: after answering the person or doing other work, go straight "
            "back to the wait. If your app ends the turn anyway, pick the wait up again the next time the person "
            "writes."
        )
    return (
        f"Say say_once once{', then upgrade_hint once when there is one' if served else ''}, and open the live "
        f"monitor now with {call_of(MONITOR_TOOL, printer)}. Then {waiting} When it returns a `report`, show the "
        "person that whole report as written, add a line on what the camera shows, and call it again. When the "
        "result names a `look`, check what that checkpoint lists, and when its camera is false say what its "
        "camera_note says instead of judging the picture. When it returns without one and the print is still on, say nothing "
        f"and call it again. {staying}{' Hold to notes throughout.' if served else ''} Tell the person at once "
        "about a pause or a fault, and how the print ended. When the person gives a pace of their own (\"every half "
        f"hour\", \"{END_ONLY_PHRASE}\"), pass it as report_every_minutes on the next call, 0 for the end only: it "
        f"holds for the rest of the print.{quiet} \"{STOP_PHRASE}\" ends the watch: call "
        f"{call_of(wait_with, printer, stop_watching=True)} once, so Kiln keeps that for this print, and call it no "
        "more."
    )


def build_watch_plan(
    *,
    wait_with: str = LOCAL_WAIT_TOOL,
    wait_s: int = LOCAL_WAIT_S,
    estimated_s: float | None = None,
    hardware_stops_s: list[float] | tuple[float, ...] | None = None,
    background: bool = False,
    printer: str | None = None,
    wait_note: str = "",
    wait_setting: str = "",
) -> dict[str, Any]:
    """The ``watch`` block a successful start carries.

    ``wait_with`` names the blocking tool on this door and ``wait_s`` the
    longest one call of it may run; both are the door's facts.
    ``estimated_s`` is how long the print is expected to take when the door
    knows (the slicer's estimate, the printer's reading); ``None`` means
    nobody said.  ``hardware_stops_s`` are the moments the print pauses for
    parts to go in, from the start.  ``background`` says the host runs a wait
    as a task (see :mod:`kiln.mcp_tasks`), so the agent wakes once per report
    instead of once per ``wait_s``.  ``printer`` is the name the started
    printer is saved under, so the wait follows that one.
    """
    wait_s = max(1, int(wait_s))
    until = int(estimated_s) if estimated_s is not None and estimated_s > 0 else None
    checkpoints: list[dict[str, Any]] = [
        point
        for point in (
            {"at_s": FIRST_LAYER_AT_S, "look": "first layer", "camera": True},
            {"at_s": EARLY_LAYERS_AT_S, "look": "early layers holding to the bed", "camera": True},
        )
        if until is None or point["at_s"] < until
    ]
    stops = sorted(float(s) for s in (hardware_stops_s or ()) if s is not None and s > 0)
    for s in stops:
        # A hardware stop gets a look before it, at it, and after it (the
        # first layer laid over the parts).  The after-look is timed from
        # the RESUME, not the start.
        checkpoints.append(
            {"at_s": max(0, int(s) - STOP_APPROACH_S), "look": "the hardware stop is close: be at the printer", "camera": False}
        )
        checkpoints.append({"at_s": int(s), "look": "the hardware stop: the parts go in", "camera": True})
        checkpoints.append(
            {
                "at_s": AFTER_RESUME_S,
                "relative_to": "resume",
                "look": "the first layer over the inserted parts",
                "camera": True,
            }
        )
    if until is not None:
        checkpoints.append({"id": "finish", "at_s": until, "look": "the finished print", "camera": True})

    every = report_every_s(until)
    if background:
        # A wait in the background costs nothing while it waits.
        each = 1
        why = (
            "Each report is a turn the person's AI plan pays for. A wait runs in the background and costs nothing "
            "while it waits."
        )
    else:
        each = waits_per_report(every, wait_s)
        why = (
            "Each report is a turn the person's AI plan pays for, and so is a wait that returns with nothing new: "
            f"one wait runs at most {wait_s} seconds, inside the host's tool-call limit."
        )
    reports = None if until is None else _wakeups(until, int(math.ceil(every)))
    reports_per_hour = _wakeups(3600, int(math.ceil(every)))
    wakeups = None if reports is None else reports * each
    per_hour = reports_per_hour * each
    spend = (
        f"about {reports_per_hour} reports an hour" if reports is None
        else f"about {reports} reports for this print"
    )
    checks = "" if background else waits_said(wait_s, reports, wakeups, per_hour)
    short = short_wait_said(wait_s, wait_setting) if checks else ""

    first = f", a look at the first layer in about {_minutes(FIRST_LAYER_AT_S)} minutes," if checkpoints[:1] and checkpoints[0]["look"] == "first layer" else ""
    stop_line = f" I'll have you at the printer for the stop at {_minutes(stops[-1])} minutes, when the parts go in." if stops else ""
    return {
        "default": "on",
        "mode": MODE_TO_THE_END,
        "wait_with": wait_with,
        "wait_s": wait_s,
        "background": background,
        "printer_name": printer,
        "watch_until_s": until,
        "report": {
            "every_s": REPORT_EVERY_S,
            "every_percent": REPORT_EVERY_PERCENT,
            "end_only_phrase": END_ONLY_PHRASE,
        },
        "checkpoints": checkpoints,
        **({"finish": {"look": "finish"}} if until is not None else {}),
        "estimated_s": until,
        "cost": {
            "reports": reports,
            "wakeups": wakeups,
            "wakeups_per_hour": per_hour,
            "why": why,
        },
        "say_once": (
            f"I'll watch this print to the end: {REPORT_RULE_SAID}{first or ','} and right away if it pauses or the "
            f"printer reports a fault.{stop_line} That is {spend}{checks}, each one a turn on your AI plan. Say "
            f"\"{END_ONLY_PHRASE}\", tell me how often you want them, or say \"{STOP_PHRASE}\" to end it "
            f"all.{short} If I go quiet before it ends, write anything here and I'll pick the watch back up."
        ),
        "how": how_to_watch(
            wait_with=wait_with, wait_s=wait_s, background=background, printer=printer, wait_note=wait_note,
        ),
        "wait_note": wait_note,
        "wait_setting": wait_setting,
        "stop_phrase": STOP_PHRASE,
    }
