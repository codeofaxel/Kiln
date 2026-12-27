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
from kiln.printers.base import PRINT_OVER_STATES, UNREACHABLE_STATES
from kiln.printers.job_identity import DIFFERENT, SeenAs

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


class ScheduleRefused(ValueError):
    """The schedule is not one this runner will run."""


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
    watching: SeenAs = field(default_factory=SeenAs)  # the print the run was started on
    #: Each segment is set as asked even past the melt limit: the person
    #: chose to when starting this run.  Never carried to another run.
    past_the_melt_limit: bool = False
    applied: list[tuple[int, int]] = field(default_factory=list)  # (layer, percent)
    active_segment: int | None = None
    error: str | None = None
    out_of_reach_since: float | None = None  # monotonic time the printer stopped answering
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
    well formed."""
    from kiln.live_speed_floor import judge, judging_layers
    from kiln.live_speed_floor import past_the_melt_limit as past

    presets = takes_presets(adapter)
    out: list[dict[str, int]] = []
    judgements: list[Any] = []
    for segment in parse_segments(schedule):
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


def _tick(run: RunState, adapter: Any) -> bool:
    """One poll -- one state read, one job read: ``False`` when the run is over."""
    word = _state_word(adapter)
    if word in _OUT_OF_REACH:
        return not _given_up(run)
    if word in _ENDED:
        run.ended = "the print ended"
        return False
    job = adapter.get_job()
    run.out_of_reach_since = None
    # A DIFFERENT verdict is positive evidence of another print; an
    # UNKNOWN one (a backend that names no job) is not a reason to stop.
    if run.watching.compare(job) == DIFFERENT:
        run.ended = "the printer is running a different print from the one this schedule was made for"
        return False
    run.watching.remember(job)
    layer = getattr(job, "current_layer", None)
    if layer is None:
        return True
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


def start(
    schedule: Any,
    resolve: Callable[[], Any],
    *,
    printer_name: str | None = None,
    poll_s: float = POLL_INTERVAL_S,
    past_the_melt_limit: bool = False,
) -> RunState:
    """Start running *schedule* against the printer *resolve* returns, in a
    daemon thread.  Refuses (``ScheduleRefused``) a schedule that is not
    well formed or a printer that is not printing now; the run is pinned to
    the job the printer reports at this moment."""
    segments = parse_segments(schedule)
    adapter = resolve()
    if _state_word(adapter) in _ENDED | _OUT_OF_REACH:
        raise ScheduleRefused("the printer is not printing, so there is nothing to pace")
    run = RunState(
        segments=segments, printer_name=printer_name, past_the_melt_limit=bool(past_the_melt_limit),
    )
    run.watching.remember(adapter.get_job())
    if any(segment.speed_percent != 100 for segment in segments):
        from kiln.ran_as_sliced import SPEED_CHANGED, note

        note(adapter, SPEED_CHANGED)
    run.thread = threading.Thread(
        target=_loop, args=(run, resolve, poll_s), daemon=True, name="kiln-speed-schedule",
    )
    run.thread.start()
    return run


def stop(run: RunState, *, timeout_s: float = 10.0) -> None:
    """Stop *run* and wait for its thread.  The printer stays at the last
    speed set; nothing is sent."""
    run.stop.set()
    if run.thread is not None and run.thread.is_alive():
        run.thread.join(timeout=timeout_s)


__all__ = [
    "POLL_INTERVAL_S",
    "PRESET_PERCENT",
    "RunState",
    "ScheduleRefused",
    "Segment",
    "floor_schedule",
    "nearest_preset",
    "parse_segments",
    "segment_for",
    "set_speed",
    "start",
    "stop",
    "takes_presets",
]
