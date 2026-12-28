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

For a print's first seconds a printer can go on showing the one before it:
its name, its progress, its last layer.  Kiln's record of the print it has
just started says which print that is, so a schedule asked for then begins
once the printer shows it, or is refused with the reason
(:func:`wait_for_its_print`).  A printer still getting ready is sent no
speed.

Nothing here decides a speed.  A segment's value is sent as it was given:
through the Bambu adapter's preset when the printer takes only presets,
otherwise as the standard feedrate command.  The adapter's own gates
(the engagement check, the command's own verdict) fire on every send.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from kiln import plain_words as _plain_words
from kiln.printers.base import PRINT_OVER_STATES, UNREACHABLE_STATES, PrinterError, PrinterStatus
from kiln.printers.job_identity import DIFFERENT, OUT_OF_SIGHT_S, SeenAs
from kiln.printers.progress_motion import normalize_job_label
from kiln.quoted_text import fence

logger = logging.getLogger(__name__)

#: How often the printer is asked which layer it is on.
POLL_INTERVAL_S = 5.0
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


def _state_word(adapter: Any) -> str:
    state = adapter.get_state()
    status = getattr(state, "effective_state", None) or getattr(state, "state", None)
    return str(getattr(status, "value", status) or "unknown")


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
    run.ended = "Kiln could not reach the printer for two hours, so a print still going keeps the last speed set"
    return True


def _lost_its_layer(run: RunState) -> bool:
    """Note a look that gave no layer: ``True``, with why, once a print that
    was on one has had none for :data:`LAYER_UNKNOWN_LIMIT_S`."""
    now = time.monotonic()
    if run.layer_unknown_since is None:
        run.layer_unknown_since = now
    if not run.layer_seen or now - run.layer_unknown_since < LAYER_UNKNOWN_LIMIT_S:
        return False
    run.ended = (
        "Kiln can no longer tell which layer the print is on, so it sets no more speeds and the printer keeps the "
        "last one"
    )
    return True


def _tick(run: RunState, adapter: Any) -> bool:
    """One poll -- one state read, one job read: ``False`` when the run is over."""
    word = _state_word(adapter)
    if word in _OUT_OF_REACH:
        run.layer_unknown_since = None  # counted over looks the printer answers
        return not _given_up(run)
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
        return False
    if run.watching.compare(job) == DIFFERENT:
        return True  # another name, and nothing yet to say whose: no speed is set on it
    if word == PrinterStatus.BUSY.value:
        return True  # still getting ready: the layer it shows can be the last print's
    layer = getattr(job, "current_layer", None)
    if layer is None:
        return not _lost_its_layer(run)
    run.layer_seen, run.layer_unknown_since = True, None
    index = segment_for(run.segments, int(layer))
    if index is None:
        return True
    segment = run.segments[index]
    if index == run.active_segment:
        if segment.speed_percent < 100:
            from kiln.report_clock import changed

            changed(adapter)  # noted for the next report
        return True
    percent = segment.speed_percent
    try:
        from kiln.live_speed_floor import judging_layers, past_the_melt_limit

        with judging_layers(segment.from_layer, segment.to_layer), past_the_melt_limit(run.past_the_melt_limit):
            verdict = set_speed(adapter, percent)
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


def ready(
    schedule: Any, resolve: Callable[[], Any], *, printer_name: str | None = None, past_the_melt_limit: bool = False,
) -> RunState:
    """*schedule* checked and pinned to the print the printer *resolve*
    returns shows at this moment, which for one Kiln has just started is that
    print (:func:`wait_for_its_print`).  Nothing is sent until it is begun
    (:func:`begin`).  Refuses (``ScheduleRefused``) a schedule that is not
    well formed, a printer that is not printing now, a print that is at its
    end and one no schedule can pace (:func:`on_its_layer`)."""
    segments = parse_segments(schedule)
    adapter = resolve()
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


def stop(run: RunState, *, timeout_s: float = 10.0) -> None:
    """Stop *run* and wait for its thread.  The printer stays at the last
    speed set; nothing is sent."""
    run.stop.set()
    if run.thread is not None and run.thread.is_alive():
        run.thread.join(timeout=timeout_s)


__all__ = [
    "Ask",
    "CALLED_OFF",
    "CATCH_UP_S",
    "CalledOff",
    "NOT_SHOWN_YET",
    "POLL_INTERVAL_S",
    "PRESET_PERCENT",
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
    "start",
    "stop",
    "takes_presets",
    "wait_for_its_print",
]
