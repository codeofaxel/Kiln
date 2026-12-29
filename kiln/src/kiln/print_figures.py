"""What a report of a print says about its material, its cost and its time.

One answer for every door that reports on the print a printer is running, or
ran last (:func:`report_of`): the text report, its command-line twin, the
camera report, a watch, a wait, a status read.  Three lines, always there,
each saying a figure Kiln knows or :data:`NOT_KNOWN`:

* ``Material``: the grams the whole print takes while it prints, and what it
  used once the printer says it finished.  A print that stopped short is
  never given the whole print's grams as used: it gets an estimate, said to
  be one, or :data:`NOT_KNOWN`.
* ``Cost``: the same grams at the material's price, with the electricity when
  that is known.
* ``Time elapsed``: how long the print has been going, or took.

A record that is not of the print the printer shows is never used.

A person's prints on their own computer: on Kiln's shared servers no record
and no file is read.  Nothing here raises into a report, and nothing here
writes.

Pinned by ``tests/test_a_print_report_says_what_the_print_takes.py``.
"""

from __future__ import annotations

import functools
import logging
import math
import os
import re
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from kiln.cost_estimator import PRINTER_WATTS, USD_PER_KWH
from kiln.ran_as_sliced import EDITED, FLOW_CHANGED, OBJECTS_SKIPPED, RESUMED, START_FILE_EDITED, reasons_of

logger = logging.getLogger(__name__)

#: What a line says in place of a figure Kiln does not have.
NOT_KNOWN = "not known"
#: The key a structured reply carries :meth:`PrintReport.to_dict` under.
REPLY_KEY = "print_figures"
#: What every report says of the picture it carries.
PICTURE_NOT_JUDGED = "Kiln has not judged the picture."
#: What a report says of a running print whose printer reports no fault and
#: whose heaters are on target: what was read, and that no picture was judged.
NO_FAULT_READ = f"The printer reports no fault and its heaters are on target. {PICTURE_NOT_JUDGED}"
#: How far a heater may be from its setting and still be on it, in degrees C.
_HEATER_ON_TARGET_C = 10.0

#: The largest G-code file read whole for a weight its slicer did not state.
_COUNT_MOVES_BYTES = 4 * 1024 * 1024
#: Tolerance for one file's grams: a share, and grams.
_SAME_GRAMS = (0.02, 0.2)
#: Tolerance for one print's start, in seconds.
_SAME_START_S = 120.0
#: Materials as slicers write them: one short word, or several joined by ``+``.
_MATERIAL_WORDS = re.compile(r"[A-Za-z0-9.\-]{1,14}\+?(?: \+ [A-Za-z0-9.\-]{1,14}\+?){0,15}")


#: Read by :func:`progress_words`, in points.
_COUNTER_OFF_THE_LAYERS = 20.0


def progress_words(
    completion: Any, current_layer: Any = None, total_layers: Any = None, *, at_work: bool = True,
) -> str:
    """The printer's progress as a report says it: ``56% complete``,
    ``layer 7 of 45, and the printer's own counter reads 56%``, or
    ``progress not known``.

    At layer 0 of a known layer count nothing is called complete, whatever
    the printer's counter reads: ``getting ready, layer 0 of 20``, with the
    counter beside it once it is above zero.  *at_work* is whether the
    printer is working on the print; when it is not, the same words without
    ``getting ready``."""
    known = isinstance(completion, (int, float)) and not isinstance(completion, bool) and 0 <= completion <= 100
    counter = f"{float(completion):.0f}%" if known else None
    try:
        layer, layers = int(current_layer), int(total_layers)
    except (TypeError, ValueError):
        layer, layers = -1, 0
    where = f"layer {layer} of {layers}"
    if layers > 0 and layer == 0:
        where = f"getting ready, {where}" if at_work else where
        return where if counter in (None, "0%") else f"{where}, and the printer's own counter reads {counter}"
    if counter is None:
        return "progress not known"
    if layers > 0 and 0 <= layer <= layers and abs(completion - 100.0 * layer / layers) > _COUNTER_OFF_THE_LAYERS:
        return f"{where}, and the printer's own counter reads {counter}"
    return f"{counter} complete"


def headline(state: Any, job_block: dict[str, Any], report: PrintReport | None = None) -> str:
    """What a report's first line says of the print: how far along it is;
    how far it was, and how long ago, when Kiln has not heard from the printer
    since; or that nothing is printing."""
    layer, layers = job_block.get("current_layer"), job_block.get("total_layers")
    if job_block.get("progress_pending"):
        at = f"{layer} / {layers}" if layer is not None and layers is not None else "N/A"
        words = f"layer {at}, the printer's own progress counter reads 0 and has not started counting yet"
    else:
        words = progress_words(job_block.get("completion"), layer, layers, at_work=_at_work(state))
    silent = _silent_for(state)
    if silent is not None:
        then = "how far along it was is not known" if words.startswith("progress not") else f"{words} then"
        return f"last heard {silent} ago: {then}"
    if _out_of_reach(state):
        then = "" if words.startswith("progress not") else f"; when last heard: {words}"
        return f"the printer cannot be reached{then}"
    return "nothing is printing" if report is not None and report.nothing_printing else words


def _at_work(state: Any) -> bool:
    """Whether the printer is working on its print, as far as *state* says:
    not when it is paused, stopping, stopped, at fault or not heard from."""
    from kiln.printers.base import PrinterStatus, as_status

    now = as_status(getattr(state, "state", None))
    return now is None or now in (PrinterStatus.PRINTING, PrinterStatus.BUSY)


def current_reading(state: Any) -> bool:
    """Whether *state* is a reading of the printer as it is now."""
    return _no_reading_because(state) is None


def unread_words(state: Any, job: Any) -> str | None:
    """What a report says of a printer Kiln has not heard from lately, or whose
    own program says it has no printer; ``None`` for a current reading."""
    from kiln.printers.base import nothing_behind, stuck_job_note, unread_note

    if nothing_behind(state):
        return state.remedy
    if _silent_for(state) is None:
        return None
    held = stuck_job_note(state, job)
    if held:
        return held
    last = getattr(getattr(state, "last_known_state", None), "value", None)
    return unread_note(state, last_heard=f"When Kiln last heard, it was {last}. " if last else "")


def _silent_for(state: Any) -> str | None:
    """How long ago the printer was last heard, in words, for a reading that
    is no longer current; ``None`` for any other."""
    from kiln.printers.base import PrinterState, PrinterStatus, silence_in_words

    if not isinstance(state, PrinterState) or state.state is not PrinterStatus.STALE:
        return None
    age = _positive(state.state_age_seconds)
    return silence_in_words(age) if age is not None else "some time"


def _out_of_reach(state: Any) -> bool:
    """Whether this reading says the printer itself could not be reached."""
    from kiln.printers.base import PrinterState, PrinterStatus

    return isinstance(state, PrinterState) and state.state is PrinterStatus.OFFLINE


def _no_reading_because(state: Any) -> str | None:
    """Why Kiln has no current reading of the printer; ``None`` when it has."""
    silent = _silent_for(state)
    if silent is not None:
        return f"Kiln has not heard from the printer for {silent}"
    return "Kiln cannot reach the printer" if _out_of_reach(state) else None


@dataclass(frozen=True)
class FaultsNamed:
    """What a reading says is wrong, as a report says it.

    ``pause`` is the sentence for a pause, or for a hand the printer asks
    for, that its own code names (``""`` for none), and ``line`` the report's
    ``Errors`` line, which then carries only what else the printer reports.
    ``beside_the_pause`` is whether it reports anything else."""

    pause: str
    line: str
    beside_the_pause: bool


def faults_named(state: dict[str, Any]) -> FaultsNamed:
    """What the reading *state* (a printer state as a dict) says is wrong:
    each code as the printer's own screen shows it, with Kiln's reading of it
    beside it when there is one."""
    from kiln.printers.bambu_pauses import pause_kind_of, pause_named_by
    from kiln.printers.bambu_tool_slots import load_ask_of, load_ask_said
    from kiln.printers.base import describe_screen_faults, format_error_code

    code, note, faults = state.get("print_error") or 0, state.get("fault_note"), state.get("faults")
    pause = ""
    if pause_kind_of(state):
        pause = " ".join(t for t in (note, state.get("fault_remedy")) if t)
        faults = [f for f in faults or [] if pause_named_by(f.get("code")) is None]
    elif asked := load_ask_said(code):
        pause = asked
        faults = [f for f in faults or [] if load_ask_of(f.get("code")) is None]
    shown = 0 if pause else code
    pretty = format_error_code(shown)
    line = f"Code {pretty} (raw {shown})" if pretty else f"Code {shown}" if shown else "None"
    if note and not pause:
        line = note if line == "None" else f"{line} — {note}"
    on_screen = describe_screen_faults(faults)
    if on_screen:
        line = f"{line} — Screen: " + "; ".join(on_screen)
    return FaultsNamed(pause, line, bool(faults or note))


def comment(
    state_str: str,
    *,
    last_known: str | None = None,
    completion: float | None,
    tool_actual: float | None,
    tool_target: float | None,
    bed_actual: float | None,
    bed_target: float | None,
    print_error: int | None,
    pause: str | None = None,
    changing_tool: bool = False,
    starting_up: bool = False,
    current_layer: int | None = None,
    total_layers: int | None = None,
    faults: Any = None,
    too_hot: bool = False,
) -> str:
    """The comment a report closes with.

    *pause* is the sentence for a pause or an ask the printer's own code
    names, which is said in place of an error.  *changing_tool* is whether
    the printer is changing tools.  *starting_up* is whether the printer
    states it is on a step of its own start-up.  *faults* is what else the
    printer names as wrong, and *too_hot* whether the caller says a heater is
    past its limit.  With nothing of its own to say, the comment claims only
    what this reading shows, and ``""`` beside a heater past its limit."""
    if pause:
        return pause
    if print_error and print_error > 0:
        # The form the printer's own screen and Bambu's HMS pages use, so
        # the number in the report is one a user can actually look up; the
        # raw decimal stays beside it.
        from kiln.printers.base import format_error_code

        pretty = format_error_code(print_error)
        shown = f"{pretty}, raw {print_error}" if pretty else str(print_error)
        return f"Error detected (code {shown}). Check printer."
    if state_str == "paused":
        return "Print is paused."
    if state_str not in ("printing", "preparing"):
        # What the printer was last seen doing decides what to do next.
        if state_str == "stale" and last_known:
            return f"Printer state: stale — last seen {last_known}."
        return f"Printer state: {state_str}."

    comments: list[str] = []
    if changing_tool:
        comments.append("Changing tools.")
    elif _off_target(tool_actual, tool_target):
        if tool_actual < tool_target:
            comments.append("Nozzle still heating up.")
        elif not starting_up:
            comments.append("Nozzle temperature deviation detected.")
    if _off_target(bed_actual, bed_target):
        if bed_actual < bed_target:
            comments.append("Bed still heating up.")
        elif not starting_up:
            comments.append("Bed temperature deviation detected.")

    if total_layers and current_layer == 0:
        comments.append("Print just started.")
    elif completion is not None and completion >= 90:
        comments.append("Almost done!")
    elif completion is not None and completion < 5 and state_str == "printing":
        comments.append("Print just started.")

    if not comments and not too_hot:
        both_read = None not in (tool_actual, tool_target, bed_actual, bed_target)
        on_target = both_read and tool_target > 0 and not (
            _off_target(tool_actual, tool_target) or _off_target(bed_actual, bed_target)
        )
        comments.append(_nothing_wrong_read(bool(faults), on_target))
    return " ".join(comments)


def _off_target(actual: float | None, target: float | None) -> bool:
    """Whether a heater that is on was read away from its setting."""
    return actual is not None and target is not None and target > 0 and abs(actual - target) > _HEATER_ON_TARGET_C


def _nothing_wrong_read(faults: bool, on_target: bool) -> str:
    """What a report says of a running print it has nothing else to say of:
    only what this reading showed, and that no picture was judged."""
    if faults:
        return f"The printer reports a fault: see Errors. {PICTURE_NOT_JUDGED}"
    if on_target:
        return NO_FAULT_READ
    return f"The printer reports no fault. {PICTURE_NOT_JUDGED}"


def duration(seconds: Any) -> str:
    """*seconds* in words (``~1h 3min``, ``~36 min``, ``~45s``), or
    :data:`NOT_KNOWN`."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
        return NOT_KNOWN
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"~{hours}h {minutes}min"
    return f"~{minutes} min" if minutes else f"~{secs}s"


def electricity_usd(seconds: float) -> float:
    """What printing for *seconds* costs in electricity."""
    return PRINTER_WATTS / 1000.0 * seconds / 3600.0 * USD_PER_KWH


def _positive(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


# ---------------------------------------------------------------------------
# What the whole print takes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Filament:
    """One filament of a print: its place in the file's list, its grams, and
    the type and color the file gives it, when it gives them."""

    number: int
    grams: float
    material: str | None = None
    color: str | None = None


@dataclass(frozen=True)
class WholePrint:
    """What a print takes from its first layer to its last."""

    grams: float
    #: The material as one label, or ``None`` when nothing names it.
    material: str | None = None
    #: Weighed from a general figure for the material, not its maker's own.
    estimated: bool = False
    #: Each filament, for a print of several whose grams are stated apart.
    filaments: tuple[Filament, ...] = ()
    #: What the grams cost, and the material they are priced as when the
    #: print names none that has a price.
    usd: float | None = None
    priced_as: str | None = None


@dataclass(frozen=True)
class _File:
    """What the sliced file behind a print states of it."""

    whole: WholePrint | None = None
    seconds: float | None = None
    #: Whether the file carries on a print that stopped, whose grams are not
    #: this file's own.
    carries_on: bool = False


def _price(filaments: Sequence[Filament], fallback: str | None) -> tuple[float, str | None]:
    """What *filaments* cost by the one material table, and the material a
    filament with no price of its own is priced as (*fallback*, else the
    table's default), when there is one."""
    from kiln.cost_estimator import BUILTIN_MATERIALS, DEFAULT_MATERIAL, resolve_material

    total, stood_in = 0.0, None
    for filament in filaments:
        row = resolve_material(filament.material)
        if row is None:
            row = resolve_material(fallback) or BUILTIN_MATERIALS[DEFAULT_MATERIAL]
            stood_in = row.name
        total += filament.grams / 1000.0 * row.cost_per_kg_usd
    return total, stood_in


def _known(word: str | None) -> str | None:
    """*word* as the material table names it, or ``None`` when the table has
    no row for it (:func:`kiln.cost_estimator.resolve_material`)."""
    from kiln.cost_estimator import resolve_material

    row = resolve_material(word) if isinstance(word, str) else None
    return row.name if row is not None else None


def _known_label(label: str | None) -> str | None:
    """A ``" + "``-joined *label* with each material as the table names it,
    or ``None`` when any part of it is not a material the table has."""
    if not label:
        return None
    parts = [_known(part) for part in str(label).split(" + ")]
    if not all(parts):
        return None
    return " + ".join(dict.fromkeys(p for p in parts if p))


def _whole(
    grams: float, *, label: str | None, estimated: bool, per: Sequence[float] = (),
    types: Sequence[str | None] = (), colors: Sequence[str | None] = (), fallback: str | None = None,
) -> WholePrint:
    """A :class:`WholePrint` from what a record, a file or a printer states.
    *per* is one figure per filament; *types* and *colors* name them only
    when they list the same filaments, slot for slot.  A material is named
    only as the material table names it; any other word names nothing."""
    label = _known_label(label)
    types = tuple(_known(t) for t in types)
    single = label if label and " + " not in label else None
    named, colored = len(types) == len(per), len(colors) == len(per)
    apart = tuple(
        Filament(i + 1, float(g), (types[i] if named else None) or single, (colors[i] if colored else None) or None)
        for i, g in enumerate(per) if g > 0
    )
    if len(apart) > 1:
        told_apart = label is None or all(f.material for f in apart)
    else:
        apart = (Filament(1, grams, label),)
        told_apart = label is None or single is not None
    # Several materials whose shares are not told apart have no one price.
    usd, stood_in = _price(apart, fallback) if told_apart else (None, None)
    return WholePrint(grams, label, estimated, apart if len(apart) > 1 else (), usd, stood_in)


def _read_file(path: str, plate: int | None, fallback: str | None) -> _File:
    """What the sliced file at *path* states of plate *plate*: its grams (or
    the length it states, weighed), its materials and colors, and its time.
    A file Kiln cannot read states nothing."""
    try:
        seen = os.stat(path)
        return _read_file_as_it_is(path, plate, fallback, (seen.st_mtime_ns, seen.st_size))
    except Exception:  # noqa: BLE001 -- an unreadable file states nothing
        logger.debug("the print's file was not read", exc_info=True)
        return _File()


@functools.lru_cache(maxsize=16)
def _read_file_as_it_is(path: str, plate: int | None, fallback: str | None, _as_it_is: tuple[int, int]) -> _File:
    from kiln.file_metadata import plate_of_print, printed_gcode_lines
    from kiln.gcode import continues_a_print, slicer_filament_totals, slicer_filament_types, slicer_print_time
    from kiln.material_used import GENERAL, read

    plate = plate_of_print(path, plate)
    lines = printed_gcode_lines(path, plate) if plate is not None else None
    if not lines:
        return _File()
    if continues_a_print(lines):
        return _File(carries_on=True)
    text = "\n".join(lines)
    printed = slicer_print_time(text)
    seconds = _positive(printed.seconds) if printed is not None else None
    types = slicer_filament_types(text)
    facts = read(lines, material=fallback)
    if facts["material_grams"] is not None:
        per = facts["material_grams_by_extruder"] or ()
        whole: WholePrint | None = _whole(
            facts["material_grams"], label=facts["material_label"], estimated=facts["material_basis"] == GENERAL,
            per=per, types=types, colors=_colors(path, plate) if per else (), fallback=fallback,
        )
    else:
        lengths = slicer_filament_totals(text).mm
        whole = _weighed(lengths, types, fallback) if any(lengths) else _counted(path, plate, fallback)
    return _File(whole, seconds)


def _colors(path: str, plate: int | None) -> tuple[str | None, ...]:
    """The color word of each filament the file lists, ``None`` where it
    gives none."""
    from kiln.ams_routing import _color_name, read_file_filaments

    listed = read_file_filaments(path, plate_number=plate).filaments
    return tuple(_color_name(f.hex6) if f.hex6 else None for f in listed)


def _weighed(lengths: Sequence[float], types: Sequence[str | None], fallback: str | None) -> WholePrint:
    """What *lengths* (millimeters of filament, one per extruder) weigh: an
    estimate at each material's own density, the *fallback*'s where nothing
    names one."""
    from kiln.cost_estimator import DEFAULT_MATERIAL, CostEstimator, resolve_material
    from kiln.gcode import slicer_material_label

    one = types[0] if len({str(t).upper() for t in types}) == 1 else None
    named = [types[i] if len(types) == len(lengths) else one for i in range(len(lengths))]
    stand_in = fallback if resolve_material(fallback) else DEFAULT_MATERIAL
    estimator = CostEstimator()
    grams = [
        estimator.estimate_from_length(mm, word if resolve_material(word) else stand_in).filament_weight_grams
        if mm > 0 else 0.0
        for mm, word in zip(lengths, named, strict=True)
    ]
    label = slicer_material_label([word for word, g in zip(named, grams, strict=True) if word and g > 0])
    return _whole(sum(grams), label=label, estimated=True, per=grams, types=named, fallback=stand_in)


def _counted(path: str, plate: int | None, fallback: str | None) -> WholePrint | None:
    """The grams of a small file that states neither a weight nor a length,
    counted from its moves; ``None`` for a larger one."""
    if os.path.getsize(path) > _COUNT_MOVES_BYTES:
        return None
    from kiln.cost_estimator import CostEstimator

    pricing = CostEstimator().filament_pricing(path, plate_number=plate)
    if pricing is None or pricing.weight_g <= 0:
        return None
    named = pricing.material if pricing.material_source == "file" else None
    return _whole(pricing.weight_g, label=named, estimated=True, fallback=fallback)


def _from_printer(adapter: Any, job_block: dict[str, Any], fallback: str | None) -> WholePrint | None:
    """What the printer states its file takes."""
    try:
        from kiln.gcode import slicer_material_label
        from kiln.printers.base import StatedFilament

        stated = adapter.stated_filament(job_block.get("file_name"))
        if not isinstance(stated, StatedFilament):
            return None
        if not stated.grams:
            return _weighed(stated.mm, stated.materials, fallback)
        return _whole(
            sum(stated.grams), label=slicer_material_label(stated.materials), estimated=False,
            per=stated.grams, types=stated.materials, fallback=fallback,
        )
    except Exception:  # noqa: BLE001 -- a printer that does not say states nothing
        logger.debug("the printer's own figure was not read", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Which print it is
# ---------------------------------------------------------------------------


def _stem(name: Any) -> str:
    from kiln.persistence import _file_stem_token

    return _file_stem_token(name) if isinstance(name, str) else ""


def names_print(job: Any, file_name: str | None) -> bool:
    """Whether *file_name* is the print the printer names in *job*, one job
    reading."""
    return bool(_stem(file_name)) and _stem(file_name) in {_stem(n) for n in job.print_names}


def _hosted() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- unsure is treated as hosted: read nothing
        return True


def _own_seconds(job_block: dict[str, Any]) -> int | None:
    """The printer's own figure for how long the print has been going."""
    own = job_block.get("print_time_seconds")
    return int(own) if isinstance(own, (int, float)) and not isinstance(own, bool) and own >= 0 else None


@dataclass(frozen=True)
class _Reading:
    """One status read of a printer: its job as every door serializes it, the
    names it gives the print, and where the print stands."""

    job: dict[str, Any]
    names: tuple[str, ...]
    #: ``True`` while a print is on the printer, ``False`` once it is over,
    #: ``None`` when the reading cannot say (offline, unread).
    printing: bool | None
    #: How the printer shows the print ended; ``None`` while it runs, and on
    #: a printer that shows no print at all.
    ending: str | None


def _read(state: Any, job: Any) -> _Reading:
    from kiln.printers.base import (
        BUSY_STATES,
        JobProgress,
        PrinterStatus,
        as_status,
        ending_on_evidence,
        ending_the_printer_said,
        reconcile_job_with_state,
        row_run_state,
    )

    job = reconcile_job_with_state(state, job)
    state_block, job_block = state.to_dict(), job.to_dict()
    if not isinstance(state_block, dict) or not isinstance(job_block, dict) or not isinstance(job, JobProgress):
        return _Reading({}, (), None, None)
    now = as_status(row_run_state(state_block))
    over = now in (PrinterStatus.IDLE, PrinterStatus.ERROR)
    a_print = job.print_names or job.completion or ending_the_printer_said(state, job)
    return _Reading(
        job=job_block, names=job.print_names, printing=True if now in BUSY_STATES else (False if over else None),
        ending=ending_on_evidence(state, job) if over and a_print else None,
    )


def _ended_as(row: dict[str, Any]) -> str | None:
    """How the print on *row* ended, in the printer's words (``completed``,
    ``failed``, ``cancelled``), as the ending rule reads the record; ``None``
    when the record holds no ending the rule gives a verdict on."""
    from kiln.failure_vocabulary import ending_verdict
    from kiln.printers.base import JobResult

    outcome = str(row.get("outcome") or "")
    if outcome == JobResult.CANCELLED.value:
        return outcome
    verdict = ending_verdict(outcome, row.get("failure_mode"), row.get("determined_by"))
    if verdict == "success":
        return JobResult.COMPLETED.value
    return JobResult.FAILED.value if verdict is not None and outcome == JobResult.FAILED.value else None


def _is_of(row: Any, reading: _Reading) -> bool:
    """Whether *row*, the record of a start, is of the print in *reading*."""
    if not isinstance(row, dict):
        return False
    if reading.printing and row.get("outcome") != "pending":
        return False
    if not reading.names:
        from kiln.printers.job_identity import _START_TOLERANCE_S

        own, began = _own_seconds(reading.job), _positive(row.get("created_at"))
        return bool(reading.printing) and own is not None and began is not None and (
            abs(time.time() - own - began) <= _START_TOLERANCE_S
        )
    if _stem(row.get("file_name")) not in {_stem(n) for n in reading.names}:
        return False
    if reading.printing:
        return True
    from kiln.printers.base import JobResult

    ended = None if row.get("determined_by") == "user_reported" else _ended_as(row)
    if ended is not None and reading.ending in {r.value for r in JobResult} and ended != reading.ending:
        return False
    kept, shown = row.get("layer_at_end"), reading.job.get("current_layer")
    return not (isinstance(kept, int) and isinstance(shown, int) and abs(kept - shown) > 1)


def _record_of(adapter: Any, reading: _Reading) -> dict[str, Any] | None:
    """The row Kiln opened when it started the print in *reading*, or
    ``None``.  A print the person asked not to keep has no row: its start
    record stands in for one."""
    if _hosted():
        return None
    try:
        from kiln.monitor_twin import _epoch, active_twin
        from kiln.persistence import get_db
        from kiln.print_keeping import NONE
        from kiln.printers.base import outcome_printer_name, outcome_printer_names
        from kiln.registry import stable_machine_fingerprint

        machine = stable_machine_fingerprint(adapter)
        row = get_db().newest_print(outcome_printer_names(adapter), machine)
        if row and (row.get("outcome") == "pending" or reasons_of(row) is not None) and _is_of(row, reading):
            return row
        start = active_twin(outcome_printer_name(adapter))
        if not isinstance(start, dict) or start.get("kept") != NONE or start.get("machine") not in (machine, "", None):
            return None
        began = _epoch(start.get("started_at"))
        if row and _positive(row.get("created_at")) and (began is None or began < row["created_at"]):
            return None
        unkept = {"file_name": start.get("file_name"), "created_at": began, "outcome": "pending"}
        return unkept if _is_of(unkept, reading) else None
    except Exception:  # noqa: BLE001 -- no record is no figure
        logger.debug("the print's record was not read", exc_info=True)
        return None


def _file_of(adapter: Any, row: dict[str, Any] | None, names: Sequence[str]) -> str | None:
    """The sliced file on this computer behind the print: the copy kept when
    it started, else the file Kiln sent under one of its names, as long as
    it was not written again since."""
    if _hosted():
        return None
    try:
        from kiln.learned_print_time import sent_file_path
        from kiln.monitor_twin import _epoch, _written_after, active_twin, printed_files_for
        from kiln.printers.base import outcome_printer_name

        began = _positive((row or {}).get("created_at"))
        own = str((row or {}).get("file_name") or "")
        if own and began is not None:
            start = active_twin(outcome_printer_name(adapter)) or {}
            kept, at = start.get("gcode"), _epoch(start.get("started_at"))
            if (
                isinstance(kept, str) and os.path.isfile(kept) and _stem(start.get("file_name")) == _stem(own)
                and at is not None and abs(at - began) <= _SAME_START_S
            ):
                return kept
        for name in dict.fromkeys([*([own] if own else []), *names]):
            for path in ((printed_files_for(name) or {}).get("gcode"), sent_file_path(name)):
                if path and os.path.isfile(path) and not _written_after(path, began):
                    return path
    except Exception:  # noqa: BLE001 -- no file is no figure
        logger.debug("the print's file was not found", exc_info=True)
    return None


def _from_record(row: dict[str, Any] | None, file: _File, fallback: str | None) -> WholePrint | None:
    """The grams on the print's record, with each filament as its file names
    them when that is the file the record was made from."""
    from kiln.material_used import GENERAL, fields_of

    facts = fields_of(row)
    grams = facts.get("material_grams")
    if grams is None:
        return None
    share, gap = _SAME_GRAMS
    if file.whole is not None and abs(file.whole.grams - grams) <= max(gap, share * grams):
        return file.whole
    return _whole(
        grams, label=facts.get("material_label"), estimated=facts.get("material_basis") == GENERAL,
        per=facts.get("material_grams_by_extruder") or (), fallback=fallback,
    )


# ---------------------------------------------------------------------------
# How it stands
# ---------------------------------------------------------------------------

#: Why a print does not use the grams its file takes, by the reasons kept on
#: its record (:mod:`kiln.ran_as_sliced`).
_NOT_AS_SLICED = {
    OBJECTS_SKIPPED: "parts were skipped",
    FLOW_CHANGED: "the flow was changed",
    EDITED: "the print was changed while it ran",
}


def _reasons(row: dict[str, Any] | None) -> set[Any]:
    return {reason.get("kind") for reason in reasons_of(row or {}) or ()}


def _left(job_block: dict[str, Any]) -> str:
    """The printer's own countdown, in words."""
    left = job_block.get("print_time_left_seconds")
    if left == 0:
        return "under a minute" if job_block.get("completion") else NOT_KNOWN
    return duration(left)


def _going_for(job_block: dict[str, Any], row: dict[str, Any] | None) -> int | None:
    """How long the print that is running has been going, in seconds: the
    printer's own figure, or Kiln's record of the start while the printer
    gives none, or a clock that has not begun."""
    own, began = _own_seconds(job_block), _positive((row or {}).get("created_at"))
    return own if own or began is None else max(0, int(time.time() - began))


def _took(adapter: Any, job_block: dict[str, Any], row: dict[str, Any] | None) -> int | None:
    """How long the print that ended took, in seconds; ``None`` when not known."""
    own = _own_seconds(job_block)
    if own is not None and getattr(adapter, "_DURATION_SEMANTICS", None) != "stopwatch":
        return own
    return row_took(row)


def row_took(row: dict[str, Any] | None) -> int | None:
    """How long the ended print on *row* took, in seconds: its own timing,
    else start to end when Kiln was there for the end; ``None`` when not
    known."""
    if not row:
        return None
    timed = _positive(row.get("print_seconds"))
    if timed is not None:
        return int(timed)
    began, ended = _positive(row.get("created_at")), _positive(row.get("ended_at"))
    seen = row.get("determined_by") == "observed" or row.get("outcome") == "unknown"
    return int(ended - began) if seen and began is not None and ended is not None and ended >= began else None


def _reached(job_block: dict[str, Any], row: dict[str, Any] | None) -> tuple[float | None, str | None]:
    """Where a print stopped: the share of it printed (``None`` when not
    known, ``0`` when no layer was) and the words for it."""
    row = row or {}
    layer, layers = job_block.get("current_layer"), _positive(job_block.get("total_layers"))
    if not isinstance(layer, int):
        layer = row.get("layer_at_end")
    if isinstance(layer, int) and layers is not None and 0 <= layer <= layers:
        if layer == 0:
            return 0.0, "before its first layer"
        return (layer - 0.5) / layers, f"on layer {layer} of {int(layers)}"
    percent = job_block.get("completion")
    if percent is None and row.get("progress_at_end") is not None:
        percent = float(row["progress_at_end"]) * 100.0
    if isinstance(percent, (int, float)) and not isinstance(percent, bool) and 0 <= percent < 100:
        return percent / 100.0, f"at {percent:.0f}%"
    return None, None


# ---------------------------------------------------------------------------
# The words
# ---------------------------------------------------------------------------


def _g(grams: float) -> str:
    """*grams* to a tenth, a half rounded up, so the parts of a print read as
    their whole."""
    shown = math.floor(round(grams * 10.0, 6) + 0.5) / 10.0
    return f"{shown:g} g" if shown >= 0.1 else "under 0.1 g"


def _usd(dollars: float) -> str:
    return f"~${dollars:.2f}" if dollars >= 0.01 else "under $0.01"


def _words(material: str | None) -> str | None:
    """*material* as a sentence names it; anything longer than the words
    slicers write is the file author's, and is quoted."""
    if not material:
        return None
    if _MATERIAL_WORDS.fullmatch(material):
        return material
    from kiln.quoted_text import fence

    return fence(material)


def _listed(whole: WholePrint) -> str:
    """Each filament's grams, for a print of several: by its color, and its
    material when they differ; by its number in the file where those do not
    tell it from the others."""
    if not whole.filaments:
        return ""
    mixed = len({f.material for f in whole.filaments}) > 1
    called = [" ".join(w for w in (f.color, _words(f.material) if mixed else None) if w) for f in whole.filaments]
    shared = Counter(called)
    named = [
        f"filament {f.number}" if not word else (f"{word} (filament {f.number})" if shared[word] > 1 else word)
        for f, word in zip(whole.filaments, called, strict=True)
    ]
    return ": " + ", ".join(f"{word} {_g(f.grams)}" for word, f in zip(named, whole.filaments, strict=True))


def _about(whole: WholePrint) -> str:
    """What the figure is of: the material, whether it is an estimate, and
    that the filament purged between several is in it."""
    said = [_words(whole.material), "estimated" if whole.estimated else None, "purge included" if whole.filaments else None]
    said = [word for word in said if word]
    return f" ({', '.join(said)})" if said else ""


def _cost_words(
    whole: WholePrint, seconds: float | None, covers: str, *, share: float = 1.0,
) -> tuple[str, float | None, float | None]:
    """What *share* of *whole* costs, printed for *seconds*, in words, and
    the filament and the electricity in dollars.  *covers* says what the
    figure is for."""
    if whole.usd is None:
        return NOT_KNOWN, None, None
    filament = round(whole.usd * share, 2)
    said = f"{_usd(filament)} material"
    power = round(electricity_usd(seconds), 2) if seconds else None
    if power is not None:
        said += f" + {_usd(power)} electricity = {_usd(filament + power)}"
    said += covers or (" total" if power is not None else "")
    said += f", priced as {whole.priced_as}" if whole.priced_as else ""
    if power is not None:
        said += f" (electricity at the US average, about ${USD_PER_KWH:.2f} per kWh; yours may differ)"
    return said, filament, power


@dataclass(frozen=True)
class PrintReport:
    """The three lines of a print report, and the figures behind them."""

    #: How the print ended; ``None`` while it runs, or when there is none.
    ended: str | None = None
    elapsed_seconds: int | None = None
    elapsed: str = NOT_KNOWN
    remaining: str = NOT_KNOWN
    material_heading: str = "Material"
    material: str = NOT_KNOWN
    cost: str = NOT_KNOWN
    whole: WholePrint | None = None
    #: What the print used: all of it once it finished, an estimate when it
    #: stopped short, ``None`` while it runs or when it is not known.
    used_grams: float | None = None
    filament_usd: float | None = None
    electricity_usd: float | None = None
    #: Whether the reading shows a printer with no print on it.
    nothing_printing: bool = False
    lines: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """For a structured reply: ``say`` holds the lines as they are said;
        beside it only the figures that are known."""
        out: dict[str, Any] = {"say": list(self.lines)}
        if self.ended:
            out["ended"] = self.ended
        if self.elapsed_seconds is not None:
            out["time_elapsed_seconds"] = self.elapsed_seconds
        if self.whole is not None:
            out["whole_print_grams"] = round(self.whole.grams, 2)
            out["grams_are_estimated"] = self.whole.estimated
            if self.whole.material:
                out["material"] = self.whole.material
            if self.whole.filaments:
                out["filaments"] = [
                    {"number": f.number, "grams": round(f.grams, 2), "material": f.material, "color": f.color}
                    for f in self.whole.filaments
                ]
        if self.used_grams is not None:
            out["used_grams" if self.ended == "completed" else "used_grams_estimate"] = round(self.used_grams, 2)
        if self.filament_usd is not None:
            out["material_cost_usd"] = self.filament_usd
            if self.electricity_usd is not None:
                out["electricity_cost_usd"] = self.electricity_usd
            out["total_cost_usd"] = round(self.filament_usd + (self.electricity_usd or 0.0), 2)
        return out


def _as_last_heard(report: PrintReport, why: str) -> PrintReport:
    """*report* from a reading that is not current (*why*): what was true
    when it was taken is not said as true now."""
    if report.nothing_printing:
        unknown = _not_known(why)
        return PrintReport(elapsed=unknown, remaining=NOT_KNOWN, material=unknown, cost=NOT_KNOWN)
    if report.ended:
        return report
    return replace(report, elapsed_seconds=None, elapsed=_not_known(why), remaining=NOT_KNOWN)


def _said(report: PrintReport) -> PrintReport:
    """*report* with its three lines written."""
    return replace(report, lines=[
        f"Time elapsed: {report.elapsed} | Remaining: {report.remaining}",
        f"{report.material_heading}: {report.material}",
        f"Cost: {report.cost}",
    ])


def report_of(adapter: Any, state: Any, job: Any, *, material: str | None = None) -> PrintReport:
    """The material, cost and time of the print *state* and *job* (one status
    read, :func:`kiln.printers.base.read_status`) show on *adapter*'s
    printer.  *material* is what the print is known to be made in when
    neither its record nor its file names it.  Never raises."""
    try:
        report = _report(adapter, _read(state, job), material)
        why = _no_reading_because(state)
        return _said(report if why is None else _as_last_heard(report, why))
    except Exception:  # noqa: BLE001 -- a report is never lost to these lines
        logger.debug("print figures not worked out", exc_info=True)
        return _said(PrintReport())


def _report(adapter: Any, reading: _Reading, material: str | None) -> PrintReport:
    from kiln.printers.base import ENDING_UNKNOWN

    job = reading.job
    if reading.printing is None:
        own = _own_seconds(job)
        return PrintReport(elapsed_seconds=own, elapsed=duration(own), remaining=_left(job))
    if not reading.printing and reading.ending is None:
        none = "none, nothing is printing"
        return PrintReport(elapsed=none, remaining="none", material=none, cost="none", nothing_printing=True)

    whole = None if reading.names else _from_printer(adapter, job, material)
    row = _record_of(adapter, reading)
    material = (row or {}).get("material_type") or material
    path = _file_of(adapter, row, reading.names)
    plate = (row or {}).get("plate_number")
    file = _read_file(path, plate if isinstance(plate, int) else None, material) if path else _File()
    whole = whole or _from_record(row, file, material)
    if whole is not None and file.whole is not whole:
        file = replace(file, seconds=None)  # another file's time is not this print's
    carries_on = file.carries_on or bool(_reasons(row) & {RESUMED, START_FILE_EDITED})
    if whole is None and not carries_on:
        whole = file.whole or (_from_printer(adapter, job, material) if reading.names else None)
    seconds = _positive((row or {}).get("estimated_seconds")) or file.seconds

    if carries_on:
        unknown = _not_known("this print carries on one that had stopped")
    elif path:
        unknown = _not_known("neither the print's file nor the printer says")
    else:
        unknown = _not_known("Kiln has no copy of this print's file and the printer does not say")
    changed = _and([words for kind, words in _NOT_AS_SLICED.items() if kind in _reasons(row)])

    if reading.printing:
        going = _going_for(job, row)
        report = PrintReport(
            elapsed_seconds=going, elapsed=duration(going), remaining=_left(job), material=unknown, whole=whole,
        )
        return _while_printing(report, whole, seconds, changed) if whole is not None else report
    took = _took(adapter, job, row)
    ending = reading.ending or ENDING_UNKNOWN
    if ending == ENDING_UNKNOWN and row:
        ending = _ended_as(row) or ending
    report = PrintReport(
        ended=ending, elapsed_seconds=took, remaining="none", material_heading="Material used", material=unknown,
        whole=whole,
        elapsed=NOT_KNOWN if took is None
        else f"{'it took' if ending == 'completed' else 'it stopped after'} {duration(took)}",
    )
    if whole is None:
        return report
    if ending == "completed":
        return _once_finished(report, whole, took if took is not None else seconds, changed)
    return _once_stopped(report, whole, took, changed, _reached(job, row))


def _and(items: Sequence[str]) -> str:
    return f"{', '.join(items[:-1])} and {items[-1]}" if len(items) > 1 else "".join(items)


def _not_known(why: str, whole: WholePrint | None = None) -> str:
    takes = f" (the whole print takes {_g(whole.grams)})" if whole is not None else ""
    return f"{NOT_KNOWN}, because {why}{takes}"


def _while_printing(report: PrintReport, whole: WholePrint, seconds: float | None, changed: str) -> PrintReport:
    covers = " for the whole print" + (" as it was sliced" if changed else "")
    said = f"{_g(whole.grams)}{covers}{_about(whole)}{_listed(whole)}"
    cost, filament, power = _cost_words(whole, seconds, covers)
    return replace(
        report, material=f"{said}; {changed}, so it will not use exactly that" if changed else said,
        cost=cost, filament_usd=filament, electricity_usd=power,
    )


def _once_finished(report: PrintReport, whole: WholePrint, seconds: float | None, changed: str) -> PrintReport:
    if changed:
        return replace(report, material=_not_known(f"{changed} (it was sliced for {_g(whole.grams)})"))
    cost, filament, power = _cost_words(whole, seconds, "")
    return replace(
        report, material=f"{_g(whole.grams)}{_about(whole)}{_listed(whole)}", used_grams=whole.grams,
        cost=cost, filament_usd=filament, electricity_usd=power,
    )


def _once_stopped(
    report: PrintReport, whole: WholePrint, took: float | None, changed: str, reached: tuple[float | None, str | None],
) -> PrintReport:
    from kiln.printers.base import ENDING_UNKNOWN

    if report.ended == ENDING_UNKNOWN:
        return replace(report, material=_not_known("the printer did not say whether the print finished", whole))
    share, where = reached
    if where is None:
        return replace(report, material=_not_known("the printer does not say how far it got", whole))
    stopped = f"it stopped {where}"
    if changed or not share:
        return replace(report, material=_not_known(_and([stopped, *([changed] if changed else [])]), whole))
    cost, filament, power = _cost_words(whole, took, " for what it printed, an estimate", share=share)
    used = whole.grams * share
    return replace(
        report, material=f"about {_g(used)}, an estimate: {stopped} (the whole print takes {_g(whole.grams)})",
        used_grams=used, cost=cost, filament_usd=filament, electricity_usd=power,
    )


def fill_elapsed(job_block: dict[str, Any], adapter: Any, state: Any, job: Any) -> None:
    """Put how long the print has been going, or took, on a status reply's
    *job_block* as ``print_time_seconds`` when the printer gave no figure and
    Kiln's record of this very print has one; ``print_time_from`` then says
    ``kiln``.  Never raises."""
    try:
        if _own_seconds(job_block) is not None or not job_block.get("file_name"):
            return
        reading = _read(state, job)
        if reading.printing is None or (reading.printing and _no_reading_because(state) is not None):
            return
        row = _record_of(adapter, reading)
        seconds = _going_for(reading.job, row) if reading.printing else _took(adapter, reading.job, row)
        if seconds is not None:
            job_block["print_time_seconds"] = seconds
            job_block["print_time_from"] = "kiln"
    except Exception:  # noqa: BLE001 -- a status read never fails on this
        logger.debug("elapsed time not filled in", exc_info=True)
