"""When a running print's next report is owed, and what to look at in it.

A person watching a print through an agent is shown Kiln's whole report every
ten minutes or every tenth of the print, whichever comes first; at each
checkpoint of the start's watch plan (one reached within two minutes of a
report rides the next report); and at once when the print pauses or
the printer names a fault it was not naming before.  The person's own pace,
once given, replaces the ten minutes and the tenth for the rest of the print.
The numbers are :mod:`kiln.watch_plan`'s.

The wait (``await_print_completion``) asks :func:`look` on every reading and
comes back when something is owed.  Only the report it gives the agent
(:func:`handed`) starts the next interval and uses up the checkpoints the
print has reached; a report read any other way (:func:`fetched`) puts an owed
one off by two minutes at most.  Neither says the person saw it.  Each report
handed over is kept for a surface that draws for the person
(:func:`reports_for_screen`), and only such a surface says it was drawn
(:func:`reached`).  :func:`overdue` names the prints whose report is late, for
the line that rides other tools' results.

A plan that comes after its print started takes the place of the one the
start answered with (:func:`adopt`).

One record per machine, in this process only: a restart forgets it, and the
first reading after that owes a report to a print already ten minutes in.
Nothing here reads a printer.
"""

from __future__ import annotations

import logging
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from kiln.watch_plan import REPORT_EVERY_PERCENT, REPORT_EVERY_S

logger = logging.getLogger(__name__)

__all__ = [
    "PLAN_ARRIVED", "Look", "Wait", "adopt", "begin", "changed", "changes", "enter_wait", "faults_told", "fetched",
    "handed", "leave_wait", "longest_wait", "look", "name_to_call", "overdue", "plan_arrived", "reached",
    "reports_for_screen", "stop", "superseded", "wait_key",
]

#: What a person is told, before the plan's own opening words, when the plan made for their part comes after the start.
PLAN_ARRIVED = "The looks made for this part have arrived."

#: How long after a start command the printer may still describe the job
#: before it, so a changed job is the one that was started.
_SETTLE_S = 600.0
#: How long after it no checkpoint has been reached, whatever layer the
#: printer still names.
_NO_LAYER_YET_S = 120.0
#: How far progress falls before it is another print's.
_ANOTHER_PRINT_PERCENT = 5.0
#: A checkpoint reached this soon after a report rides the next report, and a
#: report read outside a wait puts an owed one off by this long at most.
_RIDES_S = 120.0
#: How many of a print's reports are kept for a surface to draw.
_KEPT_REPORTS = 12
#: How late a report is before :func:`overdue` names it, and how many times
#: one print's is named: an agent told this often has been told to stop.
_LATE_S = 60.0
_LATE_TIMES = 3
#: Longer than this between two readings, and what the print did in between is not known.
_UNWATCHED_S = 120.0
#: A heater this far under what it is set to is one the report says is not there yet.
_FAR_BELOW_C = 10.0


@dataclass
class _Print:
    """What has been shown of one machine's print."""

    began_at: float
    started_here: bool = False
    #: The plan's checkpoints no report has been handed over for yet.
    looks: list[dict[str, Any]] = field(default_factory=list)
    #: What to tell the person of a plan that came after the start, until a wait does.
    arrived: str = ""
    #: The person's own cadence in seconds: 0 is none, ``None`` is Kiln's.
    every_s: float | None = None
    name: str | None = None
    job_id: str | None = None
    percent: float | None = None
    #: The layer the printer last said it was on, where it counts them.
    layer: float | None = None
    paused: bool | None = None
    resumed_at: float | None = None
    #: When the first layer was seen; on a printer that counts none, the first percent with its heaters up.
    laying_at: float | None = None
    codes: frozenset[str] | None = None
    #: What the printer last said of how it runs: its file, its settings, and its faults and notes.
    running: tuple[Any, ...] | None = None
    #: The fans at the last reading and at the last report, and the words of that report.
    fans: tuple[Any, ...] | None = None
    fans_shown: tuple[Any, ...] | None = None
    said: tuple[str, ...] | None = None
    read_at: float | None = None
    #: How many changes Kiln has made or seen, or could not rule out, and how many of them a report has followed.
    changes: int = 0
    changes_shown: int = 0
    #: When a wait last handed a report over, and at what percent.
    shown_at: float | None = None
    shown_percent: float = 0.0
    #: When a report was last read outside a wait, and when the one now owed was first found owed.
    fetched_at: float | None = None
    owed_at: float | None = None
    named_late_at: float | None = None
    named_late: int = 0
    #: Somebody is following this print: it was started here, or a wait was called on it.
    followed: bool = False
    #: The person said to stop watching this print.
    stopped: bool = False

    @property
    def last_at(self) -> float:
        return self.began_at if self.shown_at is None else self.shown_at

    @property
    def changed(self) -> bool:
        """Something changed since the last report; with no report yet there is nothing to compare with."""
        return self.shown_at is None or self.changes != self.changes_shown or self.fans != self.fans_shown


@dataclass(frozen=True)
class Look:
    """One reading, judged.  ``because`` is empty when nothing is owed."""

    because: str = ""
    checkpoints: tuple[dict[str, Any], ...] = ()
    #: The print was running when Kiln last read it.
    was_running: bool = False
    #: A print is on, as far as Kiln has heard.
    on: bool = False
    #: The print or how it runs changed since the last report, or Kiln cannot tell that it did not.
    changed: bool = False

    @property
    def key_moment(self) -> bool:
        """A checkpoint of the watch plan, or a change since the last report."""
        return self.changed or bool(self.checkpoints)


_lock = threading.Lock()
_prints: dict[str, _Print] = {}
#: The reports handed over for each machine's print, kept past its end until another begins.
_reports: dict[str, list[dict[str, Any]]] = {}


def _now() -> float:
    return time.monotonic()


def _key(adapter: Any) -> str:
    from kiln.registry import machine_fingerprint

    try:
        return machine_fingerprint(adapter)
    except Exception:  # noqa: BLE001 -- a machine with no identity is its own object
        return f"object:{id(adapter):x}"


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _layer(job: Any) -> float | None:
    """The layer the printer says it is on; ``None`` where it counts none, which a 0 with no number of layers
    beside it also says."""
    layer = _number(getattr(job, "current_layer", None))
    return layer if layer or _number(getattr(job, "total_layers", None)) else None


def _codes(state: Any) -> frozenset[str]:
    faults = getattr(state, "faults", None)
    codes = {str(f["code"]) for f in faults if isinstance(f, dict) and f.get("code")} if isinstance(faults, list) else set()
    error = getattr(state, "print_error", None)
    if isinstance(error, int) and error:
        codes.add(str(error))
    return frozenset(codes)


#: What the printer reports of its settings, its step and its notes.
_SAYS = (
    "speed_profile", "speed_magnitude", "tool_temp_target", "bed_temp_target", "chamber_temp_target", "active_tool",
    "changing_tool", "pause_kind", "fault_note", "fault_remedy", "cause", "remedy", "temperature_note", "tool_temp_note",
    "chamber_note",
)
_FANS = ("cooling_fan_speed", "aux_fan_speed", "chamber_fan_speed")


def _plain(state: Any, names: tuple[str, ...]) -> tuple[Any, ...]:
    said = (getattr(state, name, None) for name in names)
    return tuple(s if isinstance(s, (str, int, float)) else None for s in said)


def _running(state: Any, job: Any) -> tuple[Any, ...]:
    """How the printer says it is running: file, settings, tool, step, faults and notes."""
    stage = getattr(state, "reported_stage", None)
    step = stage.get("number") if isinstance(stage, dict) else None
    return (*_plain(job, ("file_name",)), *_plain(state, _SAYS), step, _codes(state))


def _says_its_settings(state: Any) -> bool:
    """Whether this reading names the speed, both heaters' settings and the part fan, so a change to one would show."""
    speed = _plain(state, ("speed_magnitude", "speed_profile"))
    return speed != (None, None) and None not in _plain(state, ("tool_temp_target", "bed_temp_target", "cooling_fan_speed"))


def _far_below(state: Any) -> bool:
    """Whether the nozzle or the bed is far under what it is set to."""
    for heater in ("tool", "bed"):
        actual, target = (_number(getattr(state, f"{heater}_temp_{which}", None)) for which in ("actual", "target"))
        if actual is not None and target and actual < target - _FAR_BELOW_C:
            return True
    return False


#: Lines of a report that only count along with the print, or name its picture's file.
_COUNTS_ALONG = ("- Time elapsed:", "- Kiln expects:", "Camera:")


def _words(report: str) -> tuple[str, ...]:
    """What *report* says, its figures aside."""
    return tuple(re.sub(r"\d+(?:\.\d+)?", "", line) for line in report.splitlines() if not line.startswith(_COUNTS_ALONG))


def changed(adapter: Any) -> None:
    """Kiln sent the printer a command that acts on its print, or is holding it at a gentler speed.  Never raises."""
    if not _prints:
        return
    try:
        key = _key(adapter)
        with _lock:
            if (record := _prints.get(key)) is not None:
                record.changes += 1
    except Exception:  # noqa: BLE001 -- bookkeeping never touches a command
        logger.debug("change not noted", exc_info=True)


def changes(adapter: Any) -> int:
    """How many changes this machine's print has had: more than before means one happened in between, or may have."""
    key = _key(adapter)
    with _lock:
        record = _prints.get(key)
        return 0 if record is None else record.changes


def _looks_of(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The plan's checkpoints without its finish, which the end of the print brings."""
    finish = (plan.get("finish") or {}).get("look")
    return [dict(c) for c in plan.get("checkpoints") or () if isinstance(c, dict) and (finish is None or c.get("id") != finish)]


def begin(adapter: Any, plan: dict[str, Any] | None) -> None:
    """The printer took a print started here; *plan* is its watch plan.  Never raises."""
    if adapter is None:
        return
    try:
        looks, key = _looks_of(plan or {}), _key(adapter)
        with _lock:
            _prints[key] = _Print(
                began_at=_now(), started_here=True, followed=True, looks=looks, name=name_to_call(adapter),
            )
            _reports.pop(key, None)
    except Exception:  # noqa: BLE001 -- bookkeeping never touches a start
        logger.debug("report clock not started", exc_info=True)


def adopt(adapter: Any, plan: dict[str, Any] | None) -> bool:
    """The watch plan made for the print started on *adapter* came after the start.  Never raises.

    Its checkpoints replace the ones not reached yet, without those whose
    layer the print has passed, and the next wait hands over its opening
    words once (:func:`plan_arrived`).  ``False``, with nothing changed, when
    no print started here is on, the person said to stop watching it, or the
    plan has no checkpoint still to come.
    """
    try:
        key = _key(adapter)
        with _lock:
            record = _prints.get(key)
            if record is None or not record.started_here or record.stopped or not isinstance(plan, dict):
                return False
            # Just after a start the printer may still name the last layer of the job before it.
            layer = None if _now() - record.began_at < _NO_LAYER_YET_S else record.layer
            ahead = [p for p in _looks_of(plan) if layer is None or (_number(p.get("layer")) or layer) >= layer]
            if not ahead:
                return False
            record.looks = ahead
            opening = plan.get("say_once")
            record.arrived = f"{PLAN_ARRIVED} {opening if isinstance(opening, str) else ''}".strip()
            return True
    except Exception:  # noqa: BLE001 -- the plan the start answered with stands
        logger.debug("late watch plan not taken in", exc_info=True)
        return False


def plan_arrived(adapter: Any) -> str:
    """What to tell the person of a plan :func:`adopt` took in, once; ``""`` with nothing to tell, and for a
    person who asked to hear only at the end.  Never raises."""
    try:
        key = _key(adapter)
        with _lock:
            record = _prints.get(key)
            if record is None or record.every_s == 0:
                return ""
            said, record.arrived = record.arrived, ""
            return said
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks a wait
        logger.debug("late watch plan not said", exc_info=True)
        return ""


def name_to_call(adapter: Any) -> str | None:
    """The name a tool has to be given to reach *adapter*, or ``None`` when a
    call that names no printer reaches it."""
    server = sys.modules.get("kiln.server")
    name = getattr(adapter, "_kiln_registered_name", None)
    if server is None or not isinstance(name, str) or not name or server._adapter is adapter:
        return None
    try:
        unnamed = server._get_registry().get(server._resolve_effective_printer_name(None))
    except Exception:  # noqa: BLE001 -- no printer an unnamed call reaches
        return name
    return None if unnamed is adapter else name


def _read(adapter: Any, state: Any, job: Any, now: float) -> tuple[_Print | None, bool]:
    """The record of the print this reading is about, brought up to date, and
    whether it was running at the reading before.  ``None`` with no print on."""
    from kiln.printers.base import PrinterStatus, confirmed_state_of

    run, key = confirmed_state_of(state), _key(adapter)
    record = _prints.get(key)
    if run in (PrinterStatus.IDLE, PrinterStatus.ERROR):
        # A printer that has not begun the job it just took still reads idle.
        if record is not None and (record.paused is not None or now - record.began_at > _SETTLE_S):
            del _prints[key]
        return None, False
    if run not in (PrinterStatus.PRINTING, PrinterStatus.PAUSED):
        # No fresh word on it: the print last seen is still the one on, and what happened since is not known.
        if record is not None:
            record.changes += 1
        return (record if record is not None and record.paused is not None else None), False

    percent, job_id = _number(getattr(job, "completion", None)), getattr(job, "job_id", None)
    job_id = job_id if isinstance(job_id, str) and job_id else None
    if record is not None and (
        (job_id and record.job_id and job_id != record.job_id)
        or (percent is not None and record.percent is not None and percent < record.percent - _ANOTHER_PRINT_PERCENT)
    ):
        if record.started_here and now - record.began_at < _SETTLE_S:
            record.job_id = record.percent = record.layer = record.laying_at = None
            record.shown_percent = 0.0
            record.changes += 1
        else:
            record = None
    if record is None:
        elapsed = _number(getattr(job, "print_time_seconds", None)) or 0.0
        # A print found running owes its first report by the clock: what it had printed before is not news.
        record = _prints[key] = _Print(
            began_at=now - min(max(elapsed, 0.0), REPORT_EVERY_S), name=name_to_call(adapter), shown_percent=percent or 0.0,
        )
        _reports.pop(key, None)

    paused = run == PrinterStatus.PAUSED
    was_running = record.paused is False
    if record.paused and not paused:
        record.resumed_at = now
    running = _running(state, job)
    if record.running is not None and (record.paused != paused or record.running != running):
        record.changes += 1
    elif paused or _far_below(state):
        record.changes += 1  # waiting, or not running as set: each report of it has its picture
    elif not _says_its_settings(state) or (record.read_at is not None and now - record.read_at > _UNWATCHED_S):
        # Something may have changed that no reading shows.
        record.changes += 1
    record.running, record.read_at = running, now
    record.fans = _plain(state, _FANS)
    record.paused = paused
    record.job_id = job_id or record.job_id
    record.percent = percent if percent is not None else record.percent
    layer = _layer(job)
    record.layer = layer if layer is not None else record.layer
    if layer is not None and layer < 1:
        record.laying_at = None  # its own count says no layer is down, whatever its percent reads
    elif record.laying_at is None and (layer or (percent and not _far_below(state))):
        record.laying_at = now
    if record.codes is None:
        record.codes = _codes(state)
    return record, was_running


def _reached(record: _Print, job: Any, now: float) -> list[dict[str, Any]]:
    """The plan's unseen checkpoints this reading has come to: by the
    printer's own layer where the checkpoint names one, else by the clock,
    counted from the start, the resume, or the first plastic laid."""
    if record.started_here and now - record.began_at < _NO_LAYER_YET_S:
        return []
    layer = _layer(job)
    counted_from = {"start": record.began_at, "resume": record.resumed_at}
    out = []
    for point in record.looks:
        at_s, at_layer = _number(point.get("at_s")), _number(point.get("layer"))
        since = counted_from.get(str(point.get("relative_to") or "start"), record.laying_at)
        on_time = at_s is not None and since is not None and now - since >= at_s
        if at_layer is None or layer is None:
            here = on_time
        else:
            here = layer > at_layer or (layer == at_layer and (on_time or at_s is None or bool(point.get("approximate"))))
        if here:
            out.append(point)
    return out


def _owed(record: _Print, job: Any, now: float) -> tuple[str, tuple[dict[str, Any], ...]]:
    """Why the plan, the clock or the print's progress owes a report, ``""`` when none does, and the checkpoints
    it comes to."""
    # A checkpoint brings a report of its own at Kiln's pace; just after a report, and at
    # the person's pace, it rides the next one.
    points = tuple(_reached(record, job, now))
    since = now - record.last_at
    if points and record.every_s is None and since >= _RIDES_S:
        return "the print came to a checkpoint of its watch plan", points
    every = REPORT_EVERY_S if record.every_s is None else record.every_s
    if since >= every:
        return f"{_minutes(every)} since the last report", points
    if record.every_s is None and record.percent is not None:
        gained = record.percent - record.shown_percent
        if gained >= REPORT_EVERY_PERCENT:
            return f"another {gained:.0f}% of the print is done", points
    return "", ()


def _just_read(record: _Print, now: float) -> bool:
    """A report was read outside a wait less than :data:`_RIDES_S` ago."""
    return record.fetched_at is not None and now - record.fetched_at < _RIDES_S


def look(adapter: Any, state: Any, job: Any, *, every_s: float | None = None) -> Look:
    """Whether this reading owes the person a report, and why.

    *every_s* is the person's own cadence and holds for the rest of the
    print: it replaces the clock and the tenth, and 0 leaves only a pause, a
    new fault and the ending.  Asking marks nothing as handed over.
    """
    now = _now()
    with _lock:
        record, was_running = _read(adapter, state, job, now)
        if record is None:
            return Look()
        record.followed, record.stopped = True, False
        if every_s is not None:
            record.every_s = max(0.0, float(every_s))
        if was_running and record.paused:
            return Look("the print paused", was_running=True, on=True, changed=True)
        if _codes(state) - (record.codes or frozenset()):
            return Look("the printer is reporting something new", was_running=was_running, on=True, changed=True)
        if record.every_s == 0:
            return Look(was_running=was_running, on=True)
        because, points = _owed(record, job, now)
        if not because:
            record.owed_at = None
            return Look(was_running=was_running, on=True)
        record.owed_at = now if record.owed_at is None else record.owed_at
        if _just_read(record, now) and now - record.owed_at < _RIDES_S:
            return Look(was_running=was_running, on=True)
        return Look(because, points, was_running, True, record.changed)


def _minutes(seconds: float) -> str:
    count = max(1, round(seconds / 60))
    return "1 minute" if count == 1 else f"{count} minutes"


def handed(adapter: Any, state: Any, job: Any, report: str | None = None, because: str = "") -> dict[str, Any] | None:
    """A wait gave the agent the report this reading owed.  Never raises.

    The next interval starts and the checkpoints the print has reached are
    used up.  The report is kept for a surface to draw, and returned as it is
    kept: ``{"id", "because", "percent", "layer", "text"}``.  With no
    *report* (none could be written) the interval starts all the same, the
    checkpoints stay owed, and ``None`` is returned.
    """
    try:
        from kiln.printers.base import unread_note

        now, key = _now(), _key(adapter)
        with _lock:
            # Held from before the reading: a print that ended while its report was written keeps its earlier ones.
            kept = _reports.get(key, [])
            record, _ = _read(adapter, state, job, now)
            if record is None:
                return None
            record.shown_at, record.shown_percent = now, record.percent or 0.0
            record.fetched_at = record.owed_at = None
            record.fans_shown, record.changes_shown = record.fans, record.changes
            record.codes = (record.codes or frozenset()) | _codes(state)
            record.named_late = 0
            if report is None:
                return None
            done = _reached(record, job, now)
            record.looks, record.said = [p for p in record.looks if p not in done], _words(report)
            # A reading too old to vouch for passes on neither figure as today's.
            current = unread_note(state) is None
            layer = _layer(job) if current else None
            entry = {
                "id": uuid.uuid4().hex[:12], "because": because,
                "percent": _number(getattr(job, "completion", None)) if current else None,
                "layer": None if layer is None else int(layer), "text": report,
            }
            _reports[key] = [*kept, {**entry, "at": now, "drawn_on": None}][-_KEPT_REPORTS:]
            return entry
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks a report
        logger.debug("handed report not noted", exc_info=True)
        return None


def fetched(adapter: Any, state: Any, job: Any, report: str | None = None) -> None:
    """A report was read outside a wait's hand-over.  Never raises.

    It starts no interval, uses up no checkpoint and makes no fault old news.
    A report the clock, the print's progress or a checkpoint owes is put off
    by :data:`_RIDES_S` seconds at most; a pause or a new fault never is.
    """
    try:
        now = _now()
        with _lock:
            record, _ = _read(adapter, state, job, now)
            if record is None:
                return
            record.fetched_at, record.named_late = now, 0
            words = record.said if report is None else _words(report)
            if record.fans != record.fans_shown or words != record.said or _reached(record, job, now):
                record.changes += 1  # the report came to something the wait may not have seen
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks a report
        logger.debug("fetched report not noted", exc_info=True)


def faults_told(adapter: Any, state: Any) -> None:
    """A wait told the agent of the faults this reading names, so the same ones are not news again.  Never raises."""
    try:
        key = _key(adapter)
        with _lock:
            if (record := _prints.get(key)) is not None:
                record.codes = (record.codes or frozenset()) | _codes(state)
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks an answer
        logger.debug("told faults not noted", exc_info=True)


def reports_for_screen(adapter: Any, limit: int = _KEPT_REPORTS) -> list[dict[str, Any]]:
    """The newest *limit* reports handed over for this machine's print, or for its last one until another
    begins, oldest first: ``{"id", "because", "percent", "layer", "text", "seconds_ago", "on_screen"}``.
    ``on_screen`` is whether a surface has said it drew that report.  Never raises."""
    try:
        now, key = _now(), _key(adapter)
        with _lock:
            kept = _reports.get(key, [])[-limit:] if limit > 0 else []
            return [
                {
                    **{name: r[name] for name in ("id", "because", "percent", "layer", "text")},
                    "seconds_ago": max(0, round(now - r["at"])), "on_screen": r["drawn_on"] is not None,
                }
                for r in kept
            ]
    except Exception:  # noqa: BLE001 -- a surface with no reports draws the rest
        logger.debug("kept reports not read", exc_info=True)
        return []


def reached(adapter: Any, ids: Any, where: str) -> int:
    """The surface *where*, which draws for the person, drew the reports *ids*: how many were not known to be
    drawn before.  Only such a surface calls this, never an agent.  Never raises."""
    try:
        key = _key(adapter)
        drawn = {ids} if isinstance(ids, str) else {str(i) for i in ids or ()}
        with _lock:
            fresh = [r for r in _reports.get(key, ()) if r["id"] in drawn and r["drawn_on"] is None]
            for r in fresh:
                r["drawn_on"] = str(where)
            return len(fresh)
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks a surface
        logger.debug("drawn reports not noted", exc_info=True)
        return 0


def overdue() -> list[str | None]:
    """The printers whose print is owed a report that is late, each by the name
    a call reaches it with (:func:`name_to_call`), once per interval and
    :data:`_LATE_TIMES` times at most between two reports.

    Only a print somebody was following is named (one started here, or one a
    wait was called on) and has not been told to stop: a look at a printer's status enrolls nobody, and a
    fleet's queue never fills a conversation with reports nobody asked for.
    A print whose report was read a moment ago is left for
    :data:`_RIDES_S` seconds, so the report's own answer never asks for it.
    """
    now = _now()
    late: list[str | None] = []
    with _lock:
        for record in _prints.values():
            every = REPORT_EVERY_S if record.every_s is None else record.every_s
            if not every or not record.followed or record.stopped:
                continue
            if now - record.last_at < every + _LATE_S or _just_read(record, now):
                continue
            if record.named_late >= _LATE_TIMES or (
                record.named_late_at is not None and now - record.named_late_at < every
            ):
                continue
            record.named_late_at, record.named_late = now, record.named_late + 1
            late.append(record.name)
    return late


@dataclass
class Wait:
    """One call of the wait on a print."""

    key: str
    began: float
    timeout: float


_waits: dict[str, Wait] = {}


def wait_key(adapter: Any, job_id: str | None) -> str:
    """What the waits on one print share: its job, else its machine."""
    return f"job:{job_id}" if job_id else _key(adapter)


def enter_wait(key: str, timeout: float) -> Wait:
    """A wait on *key* (:func:`wait_key`) begins.  The newest wait on a print
    is the one that reports; an older one still running was given up on."""
    with _lock:
        mine = _waits[key] = Wait(key, _now(), float(timeout))
    return mine


def superseded(mine: Wait) -> bool:
    """A newer wait on the same print has begun since *mine* did."""
    with _lock:
        return _waits.get(mine.key) is not mine


def leave_wait(mine: Wait) -> None:
    with _lock:
        if _waits.get(mine.key) is mine:
            del _waits[mine.key]


def longest_wait(asked: float) -> int:
    """The timeout to offer an app that just waited *asked* seconds: its own,
    never past one report's interval."""
    return max(1, int(min(asked, REPORT_EVERY_S)))


def stop(adapter: Any) -> bool:
    """The person said to stop watching the print on *adapter*: kept for that
    print, so no later tool result asks for its report.  ``False`` when Kiln
    holds no print there.  Never raises."""
    try:
        with _lock:
            record = _prints.get(_key(adapter))
            if record is None:
                return False
            record.stopped = True
            return True
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks an answer
        logger.debug("stop not noted", exc_info=True)
        return False


def _reset_for_tests() -> None:
    """Forget every print, every kept report and every wait."""
    with _lock:
        _prints.clear()
        _reports.clear()
        _waits.clear()
