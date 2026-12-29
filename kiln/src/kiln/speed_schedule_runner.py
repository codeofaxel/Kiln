"""Run a layer-based speed schedule on this computer, on a print that is
still the print the schedule was made for.

A schedule says which speed each range of layers prints at.  Deciding one
is a judgement -- the printer's own range, which layers a speed is unsafe
on, how a request maps onto a machine that only takes presets -- and that
judgement is made elsewhere and handed here checked.  What this module does
is the part only the computer attached to the printer can do: poll the
printer every few seconds, and when its layer crosses into a segment, set
that segment's speed, once.  It stops on its own when the print ends,
when it is asked to, or the moment the printer is found running a
different job from the one it started watching -- a schedule written for
one part must never pace another.  A printer that stops answering is asked
again: its print may still be going.

A printer that takes no speed while it prints, and a print Kiln cannot tell
the layer of, are refused before anything is said to run
(:func:`on_its_layer`).  A print whose layer is lost on the way has its
schedule ended, with the reason.  A printer that counts its layers itself has
none to say before the first one begins, and is waited for.

A step's speed is for its own layers.  After the last of them, and when the
schedule or its print ends, however it ends, the printer goes back to the
speed it was at before (:class:`PrinterSpeed`).  A speed that something else
sets in between is left as it is and ends the schedule, and nothing is sent
to a printer that is on another print, or after an emergency stop
(:func:`_kept_from`).

A schedule asked for just after Kiln starts a print begins once the printer
shows that print, as Kiln's record of the start names it, or is refused with
the reason (:func:`wait_for_its_print`).  A printer still getting ready is
sent no speed.

Nothing here decides a speed.  A segment's value is sent as it was given:
through the Bambu adapter's preset when the printer takes only presets,
otherwise as the standard feedrate command.  The adapter's own gates
(the engagement check, the command's own verdict) fire on every send.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from kiln import plain_words as _plain_words
from kiln.auto_record_hook import cancel_intent_pending
from kiln.printers.base import (
    PRINT_OVER_STATES,
    UNREACHABLE_STATES,
    JobResult,
    PrinterError,
    PrinterStatus,
    emergency_stopped,
    ending_the_printer_said,
    outcome_printer_name,
)
from kiln.printers.job_identity import DIFFERENT, OUT_OF_SIGHT_S, SeenAs
from kiln.printers.progress_motion import normalize_job_label
from kiln.quoted_text import fence

logger = logging.getLogger(__name__)

#: How often the printer is asked which layer it is on.
POLL_INTERVAL_S = 5.0
#: How long a printer is given to say it is back at the speed it was at.
PUT_BACK_LOOK_S = 5.0
#: How long an emergency stop sent by another Kiln process may take to be on
#: record once the print it ended is over.
STOP_ON_RECORD_S = 10.0
#: The sliced speed, as a percentage.
SLICED = 100
#: Presets a Bambu printer takes, by the percentage each stands for.
_BAMBU_PRESETS = ((50, "silent"), (100, "standard"), (124, "sport"), (166, "ludicrous"))
PRESET_PERCENT = {name: pct for pct, name in _BAMBU_PRESETS}
#: States in which there is no print to pace.
_ENDED = frozenset(status.value for status in PRINT_OVER_STATES)
#: States in which Kiln can't see the print, which may still be going.
_OUT_OF_REACH = frozenset(status.value for status in UNREACHABLE_STATES)
#: How long a printer may stay out of reach before the schedule is given up.
OUT_OF_REACH_LIMIT_S = 2 * 3600.0
#: How long a request waits for the printer to show the print Kiln has just
#: started on it, and how often it looks.
CATCH_UP_S = 20.0
CATCH_UP_LOOK_S = 1.0
#: How long a print is given to be on a layer Kiln knows when its schedule is
#: asked for, and how long it may go without one once the schedule runs.
LAYER_WAIT_S = 3.0
LAYER_UNKNOWN_LIMIT_S = 300.0
#: The code of the refusal when it does not, and of a schedule called off
#: before it began.
NOT_SHOWN_YET = "PRINT_NOT_SHOWN_YET"
CALLED_OFF = "SPEED_SCHEDULE_CALLED_OFF"


class ScheduleRefused(ValueError):
    """The schedule is not one this runner will run."""

    code = "VALIDATION_ERROR"


class CannotBePaced(ScheduleRefused):
    """No schedule can set the speed of this print's layers; the message says
    why, and what works instead."""

    code = "PRINT_CANNOT_BE_PACED"


#: What works on every printer, said beside that refusal.
INSTEAD = (
    "To print some layers slower or faster, choose the speeds before the part is sliced, which works on every "
    "printer, or change the speed at the printer itself."
)


class CalledOff(Exception):
    """A schedule asked for will not begin; the message says why."""


@dataclass
class Ask:
    """A schedule asked for that has not begun, readable while it waits."""

    waiting_for: str | None = None  # the file of the print the printer does not show yet
    called_off: str | None = None  # why it will not begin, once it is stopped or a newer one is asked for

    def doing(self) -> str:
        """What it is doing, to follow "it is" in a sentence."""
        file = self.waiting_for
        return f"waiting for the printer to show {fence(file)}" if file else "being prepared"

    def raise_if_called_off(self) -> None:
        if self.called_off is not None:
            raise CalledOff(self.called_off)


@dataclass(frozen=True)
class Segment:
    from_layer: int
    to_layer: int
    speed_percent: int


@dataclass
class PrinterSpeed:
    """The printer's speed as a schedule found it, sets it and gives it back."""

    before: int | None = None  # what the printer said it was at before the schedule changed it
    on_it: int | None = None  # the schedule's own speed, on the printer as far as Kiln knows
    shown: bool = False  # the printer has said it is at that speed
    own: set[int] = field(default_factory=set)  # every speed the schedule has set
    theirs: bool = False  # something else has set the speed since
    let_go: bool = False  # nobody waits for the schedule any more: it sends nothing
    since: float = field(default_factory=time.monotonic)  # an emergency stop sent after this ends the schedule
    said: str | None = None  # what became of the speed after the last step

    @property
    def to(self) -> int:
        """The speed to go back to: the sliced one when the printer never said."""
        return self.before or SLICED

    def set(self, adapter: Any, percent: int) -> Any:
        """Set a step's speed and return the printer's verdict."""
        from kiln.live_speed_floor import collect

        if self.on_it is None:
            self.before = speed_now(adapter)
        _keep_from_a_stopped_printer(adapter, self.since)
        actual = PRESET_PERCENT[nearest_preset(percent)] if takes_presets(adapter) else percent
        verdict = None  # as it stays when the answer is lost: the printer may have taken it
        try:
            with collect() as judged:
                verdict = set_speed(adapter, percent)
            actual = next((judgement.allowed for judgement in judged if judgement.lowered), actual)
        finally:
            if getattr(verdict, "ok", True) is not False:
                self.on_it, self.shown, self.said = actual, speed_now(adapter) == actual, None
                self.own.add(actual)
        return verdict

    def look(self, adapter: Any) -> None:
        """Note, once, that the printer says it is at the speed set."""
        if self.on_it is not None and not self.shown:
            self.shown = speed_now(adapter) == self.on_it

    def is_theirs(self, adapter: Any, now: int | None) -> bool:
        """Whether *now*, what the printer says it is at, was set by something
        else; it is left at that."""
        if self.on_it is None or now is None or now == self.on_it:
            return False
        if not self.shown and now in self.own | {self.to}:
            return False  # the last speed set has yet to show
        self.on_it, self.theirs = None, True
        self.said = (
            "The printer's speed was changed while the schedule ran, by a person or by the file it is printing, so Kiln "
            f"left it at {_called(adapter, now)}."
        )
        return True

    def give_back(self, adapter: Any) -> bool:
        """Put the printer back to the speed it was at, unless something else
        has set one since.  ``True`` when nothing is left to do."""
        now, why = speed_now(adapter) if self.on_it is not None else None, None
        if self.on_it is None or (now is None and self.on_it == self.to):
            self.on_it = None
            return True
        if now != self.to or not (self.shown or self.on_it == self.to):
            if self.is_theirs(adapter, now):
                return True
            if self.let_go:
                return False
            why = _not_taken(adapter, self.to, self.since)
            now = _once_it_shows(adapter, self.to)
        if now == self.to:
            self.said = f"The printer's speed is back at {_called(adapter, now)}, " + (
                "what it was before the schedule." if self.before else "the normal speed."
            )
        elif why is None and now is None:
            self.said = (
                f"Kiln told the printer to go back to {_called(adapter, self.to)}, but can't confirm that it did, "
                f"because this printer doesn't say its speed. {_by_hand(adapter, self.to)}"
            )
        else:
            self.not_given_back(adapter, why or f"it still says {_called(adapter, now)}")
            return False
        self.on_it = None
        return True

    def not_given_back(self, adapter: Any, why: str) -> None:
        """Say that the schedule's speed may still be on the printer, and *why*."""
        self.said = (
            f"Kiln couldn't put the printer's speed back to {_called(adapter, self.to)}: {why}. It may still be at "
            f"{_called(adapter, self.on_it or self.to)}. {_by_hand(adapter, self.to)}"
        )

    def leave_to_another_print(self, adapter: Any) -> None:
        """Send nothing, and say what the print now on the printer may run at."""
        if self.on_it is None:
            return
        self.said = "The printer is on another print now, so Kiln changed nothing on it."
        if self.on_it != self.to and speed_now(adapter) in (None, self.on_it):
            self.said += (
                f" The last speed the schedule set, {_called(adapter, self.on_it)}, may still be on. "
                f"{_by_hand(adapter, self.to)}"
            )
        self.on_it = None

    def follow(self, earlier: PrinterSpeed, adapter: Any) -> None:
        """Take on the speed an *earlier* schedule could not give back, while
        the printer is still at it."""
        if earlier.on_it is not None and speed_now(adapter) in (None, earlier.on_it):
            self.before, self.on_it, self.own = earlier.before, earlier.on_it, set(earlier.own)


@dataclass
class RunState:
    """What a running schedule has done so far, readable while it runs."""

    segments: tuple[Segment, ...]
    printer_name: str | None
    print_name: str | None = None  # what the print it was started on is called; the printer's words, fenced where said
    watching: SeenAs = field(default_factory=lambda: SeenAs(under_way=True))  # the print the run was started on
    #: Each segment is set as asked even past the melt limit: the person
    #: chose to when starting this run.  Never carried to another run.
    past_the_melt_limit: bool = False
    applied: list[tuple[int, int]] = field(default_factory=list)  # (layer, percent)
    active_segment: int | None = None
    speed: PrinterSpeed = field(default_factory=PrinterSpeed)
    stop_asked_before: bool = False  # a stop asked for before this run was made may still read as on its way
    error: str | None = None
    out_of_reach_since: float | None = None  # monotonic time the printer stopped answering
    layer_seen: bool = False  # the print has been on a layer Kiln knew
    layer_unknown_since: float | None = None  # monotonic time a printer that answers stopped giving one
    ended: str | None = None  # why the run stopped
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "printer_name": self.printer_name,
            "segments": [s.__dict__ for s in self.segments],
            "applied": [{"layer": layer, "speed_percent": pct} for layer, pct in self.applied],
            "active_segment": self.active_segment,
            "speed_after": self.speed.said,
            "error": self.error,
            "ended": self.ended,
            "running": self.thread is not None and self.thread.is_alive(),
        }


def parse_segments(schedule: Any) -> tuple[Segment, ...]:
    """*schedule* as segments, or :class:`ScheduleRefused`: integers,
    non-negative, ordered, not overlapping, at most 64 of them, and every
    speed a percentage a printer can be asked for (10-300)."""
    if not isinstance(schedule, list) or not schedule or len(schedule) > 64:
        raise ScheduleRefused("a schedule is a list of 1 to 64 segments")
    out: list[Segment] = []
    for index, entry in enumerate(schedule):
        if not isinstance(entry, dict):
            raise ScheduleRefused(
                f"Step {index + 1} of the schedule needs `from_layer`, `to_layer` and `speed_percent`."
            )
        try:
            seg = Segment(int(entry["from_layer"]), int(entry["to_layer"]), int(entry["speed_percent"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise ScheduleRefused(
                f"Step {index + 1} needs whole numbers for `from_layer`, `to_layer` and `speed_percent`."
            ) from exc
        if isinstance(entry.get("speed_percent"), bool) or seg.from_layer < 0 or seg.to_layer < seg.from_layer:
            raise ScheduleRefused(
                f"In step {index + 1}, the layers can't be negative and `from_layer` can't be above `to_layer`."
            )
        if not 10 <= seg.speed_percent <= 300:
            raise ScheduleRefused(
                f"Step {index + 1} asks for {seg.speed_percent}% speed; Kiln allows 10% to 300%."
            )
        out.append(seg)
    out.sort(key=lambda s: s.from_layer)
    for a, b in zip(out, out[1:], strict=False):
        if b.from_layer <= a.to_layer:
            raise ScheduleRefused(
                f"Two steps both cover layer {b.from_layer}. Each layer can belong to only one step."
            )
    return tuple(out)


def segment_for(segments: tuple[Segment, ...], layer: int) -> int | None:
    for index, seg in enumerate(segments):
        if seg.from_layer <= layer <= seg.to_layer:
            return index
    return None


def nearest_preset(percent: int) -> str:
    """The Bambu preset nearest *percent*."""
    return min(_BAMBU_PRESETS, key=lambda p: abs(p[0] - percent))[1]


def takes_presets(adapter: Any) -> bool:
    """Whether *adapter* takes a speed only as one of its presets (a Bambu:
    its firmware ignores the feedrate command)."""
    if not hasattr(adapter, "set_speed_profile"):
        return False
    if not getattr(getattr(adapter, "capabilities", None), "can_send_gcode", True):
        return True
    return type(adapter).__name__.lower().startswith("bambu")


def takes_a_speed(adapter: Any) -> bool:
    """Whether *adapter* has a way to change the speed of a running print."""
    capabilities = getattr(adapter, "capabilities", None)
    return takes_presets(adapter) or bool(getattr(capabilities, "can_send_gcode", True))


def counts_its_layers(adapter: Any) -> bool:
    """Whether *adapter*'s printer says itself which layer it is on: from its
    first layer on, so none before that means it has not begun one."""
    return type(adapter).__name__.lower().startswith(("bambu", "duet"))


def on_its_layer(adapter: Any, job: Any) -> Any:
    """*job*, a reading of the print on *adapter*, once it says which layer
    the print is on, waited for up to :data:`LAYER_WAIT_S`; as it is from a
    printer that counts its layers (:func:`counts_its_layers`).  Raises
    :class:`CannotBePaced` when it never does, and for a printer that takes
    no speed from Kiln while it prints."""
    if not takes_a_speed(adapter):
        raise CannotBePaced(
            "Kiln can't change this printer's speed while it prints, because the printer gives Kiln no way to ask for "
            f"it, so it started no speed schedule and changed no speed. {INSTEAD}"
        )
    asked = time.time()
    while getattr(job, "current_layer", None) is None and not counts_its_layers(adapter):
        if not 0 <= time.time() - asked < LAYER_WAIT_S:
            raise CannotBePaced(
                "Kiln can't tell which layer this print is on, because it can't read that from this printer, so it "
                f"started no speed schedule and changed no speed. {INSTEAD}"
            )
        time.sleep(CATCH_UP_LOOK_S)
        job = adapter.get_job()
    return job


def set_speed(adapter: Any, percent: int) -> Any:
    """Send *percent* to the printer the one way it takes a speed: a preset
    on a printer that only has presets, else the standard feedrate command.
    Returns the adapter's own verdict."""
    if takes_presets(adapter):
        return adapter.set_speed_profile(nearest_preset(percent))
    return adapter.send_gcode([f"M220 S{percent}"])


def speed_now(adapter: Any) -> int | None:
    """The speed *adapter*'s printer says it is at, as a percentage of the
    sliced speed, or ``None`` when it does not say."""
    make = type(adapter).__name__.lower()
    try:
        if make.startswith("bambu"):
            return PRESET_PERCENT.get(adapter.get_speed_profile()["name"])
        if make.startswith("duet"):
            return round(float(adapter.read_status_value({"key": "move.speedFactor"})) * 100) or None
    except Exception:  # noqa: BLE001 -- a speed that cannot be read is not known
        logger.debug("the printer's speed was not read", exc_info=True)
    return None


def _once_it_shows(adapter: Any, percent: int) -> int | None:
    """The speed the printer says it is at, looked at until that is *percent*
    or :data:`PUT_BACK_LOOK_S` have gone by."""
    asked = time.monotonic()
    while (now := speed_now(adapter)) not in (None, percent) and time.monotonic() - asked < PUT_BACK_LOOK_S:
        time.sleep(0.25)
    return now


def _cut_short(adapter: Any, state: Any) -> bool:
    """Whether *state* shows a print that is over and did not finish, on a
    printer that never says an emergency stop ended it (a Bambu)."""
    return (
        takes_presets(adapter) and _word(state) in _ENDED
        and ending_the_printer_said(state, None) != JobResult.COMPLETED.value
    )


def _kept_from(adapter: Any, since: float, state: Any) -> str | None:
    """Why nothing may be sent to the printer, whose reading is *state*, to
    follow a colon in a sentence: it was sent an emergency stop, confirmed or
    not, by this process after *since* or by any Kiln process that has one on
    record, or its reading shows one halted it.  ``None`` when it may be."""
    from kiln.emergency import StopReading, get_emergency_coordinator
    from kiln.emergency_start import start_refusal as _stopped

    coordinator = get_emergency_coordinator()
    try:
        on_record = coordinator.read_stop(outcome_printer_name(adapter))
    except Exception:  # noqa: BLE001 -- a record that cannot be asked is one that cannot be read
        on_record = StopReading.UNREADABLE
    sent = getattr(adapter, "_emergency_sent_at", None)
    stopped = (isinstance(sent, float) and sent > since) or emergency_stopped(state) or on_record is StopReading.STOPPED
    if stopped or _stopped(adapter) is not None:
        return "the printer was stopped with the emergency stop, so Kiln sends it nothing"
    no_record = on_record is StopReading.UNREADABLE or not getattr(coordinator, "_persist_enabled", True)
    if _cut_short(adapter, state) and no_record:
        return "the print was cut short and Kiln can't tell whether an emergency stop did it, so it sends nothing"
    return None


def _being_stopped(run: RunState, adapter: Any) -> bool:
    """Whether a stop some Kiln process asked for since *run* was made is on
    its way to the printer: a cancel, or an emergency stop that is not on
    record yet."""
    return not run.stop_asked_before and cancel_intent_pending(outcome_printer_name(adapter))


def _keep_from_a_stopped_printer(adapter: Any, since: float) -> None:
    """Raise :class:`~kiln.printers.base.PrinterError`, with why, when nothing
    may be sent to the printer (:func:`_kept_from`).  Called right before a
    speed is sent."""
    why = _kept_from(adapter, since, adapter.get_state())
    if why is not None:
        raise PrinterError(why)


def _not_taken(adapter: Any, percent: int, since: float) -> str | None:
    """Send *percent*, which the printer was at before, exactly as it was:
    ``None``, or why it was not taken, to follow a colon in a sentence."""
    from kiln.live_speed_floor import past_the_melt_limit

    try:
        _keep_from_a_stopped_printer(adapter, since)
        with past_the_melt_limit():
            verdict = set_speed(adapter, percent)
    except Exception as exc:  # noqa: BLE001 -- said to the person
        return _plain_words.said(exc)
    return "the printer refused it" if getattr(verdict, "ok", True) is False else None


def _called(adapter: Any, percent: int) -> str:
    """*percent* as a person finds it on this printer."""
    return f"{nearest_preset(percent).capitalize()} ({percent}%)" if takes_presets(adapter) else f"{percent}%"


def _by_hand(adapter: Any, percent: int) -> str:
    """How a person sets *percent* at this printer."""
    if takes_presets(adapter):
        name = nearest_preset(percent).capitalize()
        return f"To set it yourself, choose {name} as the print speed on the printer's screen or in its app."
    return f"To set it yourself, set the print speed to {percent}% on the printer's screen or web page."


def floor_schedule(
    adapter: Any, schedule: Any, *, past_the_melt_limit: bool = False,
) -> tuple[list[dict[str, int]], list[Any]]:
    """*schedule* with each segment's speed-up lowered to what the running
    print's file lets the nozzle melt on that segment's own layers
    (:func:`kiln.live_speed_floor.judge`), and the judgements made; with
    *past_the_melt_limit* each is kept as asked and judged only to say what
    it costs.  Raises :class:`ScheduleRefused` for a schedule that is not
    well formed.  The running print is the one
    :func:`wait_for_its_print` waits for."""
    from kiln.live_speed_floor import judge, judging_layers
    from kiln.live_speed_floor import past_the_melt_limit as past

    segments = parse_segments(schedule)
    wait_for_its_print(adapter)
    presets = takes_presets(adapter)
    out: list[dict[str, int]] = []
    judgements: list[Any] = []
    for segment in segments:
        percent = segment.speed_percent
        if percent > 100:
            preset = nearest_preset(percent) if presets else None
            asked = PRESET_PERCENT[preset] if preset else percent
            with judging_layers(segment.from_layer, segment.to_layer), past(past_the_melt_limit):
                verdict = judge(adapter, asked, preset=preset)
            judgements.append(verdict)
            if verdict.lowered:
                percent = verdict.allowed
        out.append({"from_layer": segment.from_layer, "to_layer": segment.to_layer, "speed_percent": percent})
    return out, judgements


def _word(state: Any) -> str:
    status = getattr(state, "effective_state", None) or getattr(state, "state", None)
    return str(getattr(status, "value", status) or "unknown")


def _state_word(adapter: Any) -> str:
    return _word(adapter.get_state())


def _just_started(adapter: Any) -> tuple[str, float] | None:
    """``(file, when)`` of the print Kiln started on this printer less than
    :data:`~kiln.printers.job_identity.OUT_OF_SIGHT_S` ago, from the record
    its start left, or ``None``."""
    try:
        from kiln.monitor_twin import _epoch, active_twin
        from kiln.printers.base import outcome_printer_name

        record = active_twin(outcome_printer_name(adapter)) or {}
        file, began = record.get("file_name"), _epoch(record.get("started_at"))
    except Exception:  # noqa: BLE001 -- a record that cannot be read names no print
        logger.debug("the last start's record was not read", exc_info=True)
        return None
    if not file or began is None or abs(time.time() - began) >= OUT_OF_SIGHT_S:
        return None
    return str(file), began


def _not_its_own(job: Any, file: str, began: float) -> str | None:
    """How *job* shows it is not a reading of the print started from *file*
    at *began*: another name, a finished print, a layer that print has had no
    time to reach, or nothing at all.  ``None`` when it can be that print's."""
    names = getattr(job, "print_names", None) or ()
    percent, layer = getattr(job, "completion", None), getattr(job, "current_layer", None)
    if names and normalize_job_label(file) not in {normalize_job_label(name) for name in names}:
        return f"is still showing {fence(names[0])}"
    if (percent or 0) >= 100:
        return "is still showing a finished print"
    if (layer or 0) > 1 and time.time() - began < OUT_OF_SIGHT_S:
        return f"already shows layer {layer}, which may be the last print's"
    if not names and percent is None and layer is None:
        return "doesn't say yet what it is printing"
    return None


def wait_for_its_print(adapter: Any, ask: Ask | None = None) -> tuple[Any, str] | None:
    """The printer's first job reading of the print Kiln has just started on
    it, and that print's file, waited for up to :data:`CATCH_UP_S`.
    ``None``, at once, when Kiln has just started none there.

    No speed is chosen, judged or sent by a reading of the print before, and
    a printer that says nothing is printing has not shown its print yet.
    Raises :class:`~kiln.printers.base.PrinterError` (:data:`NOT_SHOWN_YET`),
    saying what the printer shows, when the wait brings none of its own, and
    :class:`CalledOff` once *ask* is called off."""
    started = _just_started(adapter)
    if started is None:
        return None
    file, began = started
    ask, asked = ask or Ask(), time.time()
    try:
        while True:
            word = _state_word(adapter)
            if word in _OUT_OF_REACH:
                so_far: str | None = "isn't answering"
            elif word in _ENDED:
                so_far, began = "says it isn't printing", time.time()  # its print begins after this
            else:
                job = adapter.get_job()
                so_far = _not_its_own(job, file, began)
                if so_far is None:
                    return job, file
            ask.waiting_for = file
            time.sleep(CATCH_UP_LOOK_S)
            ask.raise_if_called_off()
            if not 0 <= time.time() - asked < CATCH_UP_S:
                raise PrinterError(
                    f"the printer {so_far}, so Kiln can't tell which layer {fence(file)} is on yet, and it "
                    "changed no speed. Ask again in a minute.",
                    code=NOT_SHOWN_YET,
                )
    finally:
        ask.waiting_for = None


def _given_up(run: RunState) -> bool:
    """Note a look that did not reach the printer: ``True``, with why, once it
    has been out of reach for :data:`OUT_OF_REACH_LIMIT_S`."""
    now = time.monotonic()
    if run.out_of_reach_since is None:
        run.out_of_reach_since = now
    if now - run.out_of_reach_since < OUT_OF_REACH_LIMIT_S:
        return False
    run.ended = "Kiln could not reach the printer for two hours"
    return True


def _lost_its_layer(run: RunState) -> bool:
    """Note a look that gave no layer: ``True``, with why, once a print that
    was on one has had none for :data:`LAYER_UNKNOWN_LIMIT_S`."""
    now = time.monotonic()
    if run.layer_unknown_since is None:
        run.layer_unknown_since = now
    if not run.layer_seen or now - run.layer_unknown_since < LAYER_UNKNOWN_LIMIT_S:
        return False
    run.ended = "Kiln can no longer tell which layer the print is on, so it sets no more speeds"
    return True


def _taken_over(run: RunState) -> bool:
    """``True``, with why, once something else has set the printer's speed."""
    if run.speed.theirs:
        run.ended = (
            "the printer's speed was changed by something other than this schedule, so Kiln sets no more speeds; to "
            "set speeds on this print again, start a schedule again"
        )
    return run.speed.theirs


def _tick(run: RunState, adapter: Any) -> bool:
    """One poll -- one state read, one job read: ``False`` when the run is over."""
    state = adapter.get_state()
    word = _word(state)
    if word in _OUT_OF_REACH:
        run.layer_unknown_since = None  # counted over looks the printer answers
        return not _given_up(run)
    run.ended = _kept_from(adapter, run.speed.since, state)
    if run.ended is not None:
        return False
    if word in _ENDED:
        run.ended = "the print ended"
        return False
    job = adapter.get_job()
    run.out_of_reach_since = None
    if run.watching.moved_on(job):
        run.ended = (
            "the printer shows a different print from the one this schedule was started on, so Kiln sets no more "
            "speeds; to set speeds on the print it shows now, start a schedule again"
        )
        run.speed.leave_to_another_print(adapter)
        return False
    if run.watching.compare(job) == DIFFERENT:
        return True  # another name, and nothing yet to say whose: no speed is set on it
    if word == PrinterStatus.BUSY.value or _being_stopped(run, adapter):
        return True  # still getting ready, or being stopped: no speed is sent
    layer = getattr(job, "current_layer", None)
    if layer is None:
        return not _lost_its_layer(run)
    run.layer_seen, run.layer_unknown_since = True, None
    index = segment_for(run.segments, int(layer))
    if index is None:
        run.active_segment = None
        run.speed.give_back(adapter)
        return not _taken_over(run)
    segment = run.segments[index]
    if index == run.active_segment:
        run.speed.look(adapter)
        if segment.speed_percent < 100:
            from kiln.report_clock import changed

            changed(adapter)  # noted for the next report
        return True
    if run.speed.on_it is not None and run.speed.is_theirs(adapter, speed_now(adapter)):
        return not _taken_over(run)
    if run.speed.let_go:
        return False
    percent = segment.speed_percent
    try:
        from kiln.live_speed_floor import judging_layers, past_the_melt_limit

        with judging_layers(segment.from_layer, segment.to_layer), past_the_melt_limit(run.past_the_melt_limit):
            verdict = run.speed.set(adapter, percent)
    except Exception as exc:  # noqa: BLE001 — said, and the next poll tries the next segment
        run.error = f"Kiln couldn't set the speed to {percent}% at layer {layer}: {_plain_words.said(exc)}."
        return True
    if getattr(verdict, "ok", True) is False:
        run.error = f"The printer refused {percent}% at layer {layer}."
        return True
    run.active_segment = index
    run.applied.append((int(layer), percent))
    return True


def _loop(run: RunState, resolve: Callable[[], Any], poll_s: float) -> None:
    while not run.stop.is_set():
        try:
            adapter = resolve()
            if not _tick(run, adapter):
                break
        except Exception as exc:  # noqa: BLE001 — the printer is asked again next time
            run.error = _plain_words.sentence(exc)
            if _given_up(run):
                break
        run.stop.wait(poll_s)
    if run.ended is None:
        run.ended = "stopped" if run.stop.is_set() else run.error or "stopped"
    _wait_for_a_stop_on_record(run, resolve)
    _give_back(run, resolve)


def _wait_for_a_stop_on_record(run: RunState, resolve: Callable[[], Any]) -> None:
    """While the printer is :func:`_being_stopped`, and after a print that was
    :func:`_cut_short`, wait up to :data:`STOP_ON_RECORD_S` for the emergency
    stop that may be behind it to be on record: another Kiln process puts it
    there once it has been sent."""
    until = time.monotonic() + STOP_ON_RECORD_S
    with contextlib.suppress(Exception):  # read again, and said, as the speed is given back
        while run.speed.on_it is not None and time.monotonic() < until:
            adapter = resolve()
            state = adapter.get_state()
            if _kept_from(adapter, run.speed.since, state) is not None:
                return
            if not _being_stopped(run, adapter) and not _cut_short(adapter, state):
                return
            time.sleep(0.25)


def _give_back(run: RunState, resolve: Callable[[], Any]) -> None:
    """The end of *run*: the printer goes back to the speed it was at, unless
    it was sent an emergency stop, is on another print or can't be reached,
    and that is said.  Which print is on it is read again before each of the
    two tries."""
    adapter = None
    for _try in range(2):
        if run.speed.on_it is None:
            return
        try:
            adapter = resolve()
            state = adapter.get_state()
            word = _word(state)
            if word in _OUT_OF_REACH:
                run.speed.not_given_back(adapter, "the printer isn't answering")
                return
            why = _kept_from(adapter, run.speed.since, state)
            if why is not None and speed_now(adapter) != run.speed.to:
                run.speed.not_given_back(adapter, why)
                return
            if _on_another_print(run, adapter.get_job(), over=word in _ENDED):
                run.speed.leave_to_another_print(adapter)
            else:
                run.speed.give_back(adapter)
        except Exception as exc:  # noqa: BLE001 -- said to the person
            run.speed.not_given_back(adapter, _plain_words.said(exc))


def _on_another_print(run: RunState, job: Any, *, over: bool) -> bool:
    """Whether *job* is not the print *run* was started on: another name or
    number, or, on a printer that is not done, the same file well behind."""
    watching = run.watching
    return watching.compare(job) == DIFFERENT or (not over and watching.moved_on(job, unseen_for=OUT_OF_SIGHT_S))


def ready(
    schedule: Any, resolve: Callable[[], Any], *, printer_name: str | None = None, past_the_melt_limit: bool = False,
) -> RunState:
    """*schedule* checked and pinned to the print the printer *resolve*
    returns shows at this moment, which for one Kiln has just started is that
    print (:func:`wait_for_its_print`).  Nothing is sent until it is begun
    (:func:`begin`).  Refuses (``ScheduleRefused``) a schedule that is not
    well formed, a printer whose emergency stop has not been cleared, one that
    is not printing now, a print that is at its end and one no schedule can
    pace (:func:`on_its_layer`)."""
    from kiln.emergency_start import start_refusal as _stopped

    segments = parse_segments(schedule)
    adapter = resolve()
    if _stopped(adapter) is not None:
        raise ScheduleRefused(
            "The printer was stopped with the emergency stop and the stop has not been cleared, so Kiln sends it no "
            "speed. Check the printer, clear the stop with `clear_emergency_stop`, then ask again."
        )
    shown = wait_for_its_print(adapter)
    if shown is None:
        if _state_word(adapter) in _ENDED | _OUT_OF_REACH:
            raise ScheduleRefused("the printer is not printing, so there is nothing to pace")
        shown = adapter.get_job(), None
    job, file = shown
    if (getattr(job, "completion", None) or 0) >= 100:
        raise ScheduleRefused(
            "The printer says this print is at 100%, so there is nothing left to pace. If a new print has just "
            "begun, ask again in a minute."
        )
    job = on_its_layer(adapter, job)
    run = RunState(
        segments=segments, printer_name=printer_name, past_the_melt_limit=bool(past_the_melt_limit),
        print_name=next(iter(getattr(job, "print_names", None) or ()), file),
        stop_asked_before=cancel_intent_pending(outcome_printer_name(adapter)),
    )
    run.watching.remember(job)
    return run


def begin(run: RunState, resolve: Callable[[], Any], *, poll_s: float = POLL_INTERVAL_S) -> RunState:
    """Start *run*, made :func:`ready`, in a daemon thread.  Asks the printer
    nothing itself."""
    if any(segment.speed_percent != 100 for segment in run.segments):
        from kiln.ran_as_sliced import SPEED_CHANGED, note

        note(resolve(), SPEED_CHANGED)
    run.thread = threading.Thread(
        target=_loop, args=(run, resolve, poll_s), daemon=True, name="kiln-speed-schedule",
    )
    run.thread.start()
    return run


def start(
    schedule: Any,
    resolve: Callable[[], Any],
    *,
    printer_name: str | None = None,
    poll_s: float = POLL_INTERVAL_S,
    past_the_melt_limit: bool = False,
) -> RunState:
    """Make *schedule* :func:`ready` and :func:`begin` it."""
    run = ready(schedule, resolve, printer_name=printer_name, past_the_melt_limit=past_the_melt_limit)
    return begin(run, resolve, poll_s=poll_s)


def stop(run: RunState, *, timeout_s: float = 30.0) -> None:
    """Stop *run* and wait for its thread, which gives the printer's speed
    back first.  ``run.speed.said`` says what became of it."""
    run.stop.set()
    if run.thread is not None and run.thread.is_alive():
        run.thread.join(timeout=timeout_s)
        if run.thread.is_alive():
            run.speed.let_go = True
            run.speed.said = (
                "The printer is taking too long to answer, so Kiln can't confirm that its speed is back to what it "
                "was. Check the print speed at the printer."
            )


__all__ = [
    "Ask",
    "CALLED_OFF",
    "CATCH_UP_S",
    "CalledOff",
    "NOT_SHOWN_YET",
    "POLL_INTERVAL_S",
    "PRESET_PERCENT",
    "PrinterSpeed",
    "RunState",
    "ScheduleRefused",
    "Segment",
    "begin",
    "floor_schedule",
    "nearest_preset",
    "parse_segments",
    "ready",
    "segment_for",
    "set_speed",
    "speed_now",
    "start",
    "stop",
    "takes_presets",
    "wait_for_its_print",
]
