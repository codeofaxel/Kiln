"""Where a print stopped, as Kiln read it itself, and where a resume may start.

Kiln resumes only from a stopping point it read itself:

* :data:`PRINTER`: the printer's own report of the layer it is on, while it
  still holds the print;
* :data:`RECORD`: Kiln's own record of where a print it ran had got to
  (:mod:`kiln.print_progress`), for the same machine and the same print, and
  only when Kiln saw the print stop right after its last reading of it; the
  print then stopped in the recorded layer or the next one.

A layer handed to a resume must be within one layer of that point; otherwise
the resume is refused before anything moves.  From the printer's own report
the resume starts at the layer the printer is on; from a record at the layer
after it.  With nothing read, a record whose stop Kiln did not see, or a
record with no layer above it, the resume is refused the same way.

A firmware resume sets a printer's height to the recorded height, once per
record.  It goes ahead only when:

* it names one print (:func:`names_two_prints`);
* the printer says no print is on it (:func:`lost_its_print`), and the job it
  names, if any, is the record's own print, unfinished (:func:`moved_on`);
* a height or a layer handed to it does not clearly disagree with the record
  (:func:`judge_height`); neither ever sets the height;
* the printer's own history does not contradict the record
  (:func:`judge_history`); what that history leaves open is said in the
  question below;
* the person has looked at the part and said it matches the record
  (:mod:`kiln.look_first`).  Nobody is asked to measure anything.

A resume that names no printer, on a computer with several, is refused with
their names (:func:`printer_not_named`).

Pinned by ``tests/test_known_stop.py``.
"""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

#: The printer's own report of the layer it is on.
PRINTER = "printer"
#: Kiln's own record of where a print it ran had got to.
RECORD = "record"

#: A resume Kiln has no confirmed stopping point for.
STOP_NOT_KNOWN = "RESUME_STOP_NOT_KNOWN"
#: A resume asked for a point that is not the one Kiln read.
STOP_DISAGREES = "RESUME_STOP_DISAGREES"
#: A resume of a print the printer says finished.
PRINT_FINISHED = "RESUME_PRINT_FINISHED"
#: A resume from a record the printer says another print came after.
RECORD_OUTDATED = "RESUME_RECORD_OUTDATED"
#: A resume from a record a printer's height was already set from.
ALREADY_SET = "RESUME_ALREADY_SET"
#: A resume whose file name and job name two different prints.
PRINTS_DISAGREE = "RESUME_NAMES_TWO_PRINTS"
#: A resume that waits for the person to look at the part.
LOOK_FIRST = "RESUME_LOOK_FIRST"
#: A resume the person did not say the part matches.
NOT_CONFIRMED = "RESUME_NOT_CONFIRMED"
#: A positioning none of whose lines reached the printer.
NOT_SENT = "RESUME_NOT_SENT"
#: A positioning whose lines may have reached the printer, though Kiln cannot
#: tell that they did.
SEND_UNSURE = "RESUME_SEND_UNSURE"
#: A call that must name its printer and named none, while several are set up.
PRINTER_NOT_NAMED = "PRINTER_NOT_NAMED"
#: A printer that still reports a print on it.
PRINTER_BUSY = "PRINTER_BUSY"

#: How far apart two heights may be and still be the same height: well under
#: any layer, above the rounding a G-code height carries.
_SAME_HEIGHT_MM = 0.0005
#: A height handed to a firmware resume no further than this from the record's
#: is the record's: about what a ruler can tell apart.
RULER_MM = 2.0
#: A print the printer's own history logs ending no more than this many
#: seconds after Kiln saw a print stop is that print.
SAME_STOP_S = 30.0
#: The answers of a printer's web server that turn a request down without
#: acting on it: every 4xx but these.
_NOT_A_REFUSAL = frozenset({408, 429})

#: What the person is told when the printer's own history cannot say whether
#: something was printed after the stop (:func:`judge_history`).
NO_HISTORY = "The printer keeps no history Kiln can check, so Kiln can't tell."
HISTORY_UNREAD = "Kiln could not read the printer's own history, so Kiln can't tell."
HISTORY_UNDATED = "The printer's own history has a print with no date Kiln can read, so Kiln can't tell."
FILE_NOT_HELD = "The printer no longer holds this file or its history, so Kiln can't tell."
STOP_NOT_SHOWN = "The printer's own history does not show this stop, so Kiln can't tell."

#: What still works when Kiln will not resume, said after the refusal.
START_AGAIN = "Clear the bed and start the print again"


@dataclass(frozen=True)
class KnownStop:
    """A stopping point Kiln read itself.  *layer* counts the first layer
    as 1; *z_mm* is the height of that layer, when known.

    For a record: *seen_stop* says Kiln saw the print stop right after this
    reading; *job* names the file the layer counts in; *next_z_mm* is the
    height that file lays the next layer at, *layers* its count of layers and
    *top_z_mm* the height of its last one; *seen_at* and *stop_seen_at* are
    when Kiln last saw the print running and when it saw it stop;
    *sending_at* and *sent_at* are when Kiln began to send the lines that set
    a printer's height from it, and when the printer's side took them."""

    source: str
    layer: int | None = None
    z_mm: float | None = None
    seen_stop: bool = False
    job: str = ""
    next_z_mm: float | None = None
    layers: int | None = None
    top_z_mm: float | None = None
    seen_at: float | None = None
    stop_seen_at: float | None = None
    sending_at: float | None = None
    sent_at: float | None = None

    def whose(self) -> str:
        """Who said where the print stopped, for a sentence."""
        return "the printer's own report" if self.source == PRINTER else "Kiln's own record"

    def where(self) -> str:
        """The stopping point, for a sentence: ``layer 250 (50 mm)``, with the
        file it counts in for a record (``layer 250 of <file> (50 mm)``)."""
        of = f" of {_named(self.job)}" if self.job else ""
        if self.layer is not None and self.z_mm is not None:
            return f"layer {self.layer}{of} ({_mm(self.z_mm)} mm)"
        if self.layer is not None:
            return f"layer {self.layer}{of}"
        return f"{_mm(self.z_mm or 0.0)} mm"

    @property
    def confirmed(self) -> bool:
        """Whether this is where the print stopped: the printer's own report
        always; a record only when Kiln saw the print stop."""
        return self.source == PRINTER or self.seen_stop


@dataclass(frozen=True)
class Judged:
    """Where a resume may start, or why it may not.

    *layer* is the layer the resume starts from; *z_mm* the height a
    firmware resume sets on the printer; *note* says, in one sentence, which
    layer and height that is and why, when Kiln chose it, or what the
    printer's own history leaves open."""

    layer: int | None = None
    z_mm: float | None = None
    stop: KnownStop | None = None
    refusal: str = ""
    code: str = ""
    note: str = ""

    @property
    def refused(self) -> bool:
        return bool(self.refusal)


def _mm(value: float) -> str:
    return f"{round(float(value), 3):g}"


def _capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def _named(name: str) -> str:
    """A print file's name, as it enters a sentence."""
    from kiln.quoted_text import fence

    return fence(name)


def _whole(value: Any) -> int | None:
    """A layer number, or ``None``: a bool, a fraction or a text is not one."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _height(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


def _moment(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def stop_from(
    source: str, *, layer: Any = None, z_mm: Any = None, seen_stop: Any = False, job: Any = "",
    next_z_mm: Any = None, layers: Any = None, top_z_mm: Any = None, seen_at: Any = None, stop_seen_at: Any = None,
    sending_at: Any = None, sent_at: Any = None,
) -> KnownStop | None:
    """A :class:`KnownStop`, or ``None`` when the numbers read are not a
    stopping point (no layer of 1 or more and no height above the bed).  A
    record value that is not one of its kind is left out."""
    whole = _whole(layer)
    whole = whole if whole is not None and whole >= 1 else None
    height = _height(z_mm)
    if whole is None and height is None:
        return None
    count = _whole(layers)
    return KnownStop(
        source=source, layer=whole, z_mm=height, seen_stop=seen_stop is True,
        job=str(job).strip() if isinstance(job, str) else "",
        next_z_mm=_height(next_z_mm),
        layers=count if count is not None and count >= 1 else None, top_z_mm=_height(top_z_mm),
        seen_at=_moment(seen_at), stop_seen_at=_moment(stop_seen_at),
        sending_at=_moment(sending_at), sent_at=_moment(sent_at),
    )


def printer_stop(job: Any) -> KnownStop | None:
    """The layer a printer reports for the print it holds, from its job
    reading (a ``JobProgress`` or the ``job`` block of a status read), or
    ``None`` when it reports none."""
    layer = job.get("current_layer") if isinstance(job, dict) else getattr(job, "current_layer", None)
    return stop_from(PRINTER, layer=layer)


def _on_shared_servers() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- unknown: read nothing, which refuses
        return True


def _base(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    return text.rsplit("/", 1)[-1].lower()


def _same_file(kept: Any, asked: Any) -> bool:
    """Whether the file a record was kept from, *kept*, is the print file
    *asked* names: the same file name, or the same bytes when both are
    files on this computer."""
    if not _base(kept) or not _base(asked):
        return False
    if _base(kept) == _base(asked):
        return True
    kept_text, asked_text = str(kept).strip(), str(asked).strip()
    if os.path.isfile(kept_text) and os.path.isfile(asked_text):
        from kiln.resume_provenance import file_sha256

        kept_sha = file_sha256(kept_text)
        return kept_sha is not None and kept_sha == file_sha256(asked_text)
    return False


def _names_print(name: Any, *, file_name: Any, job: Any) -> bool:
    """Whether *name*, a print's name on the printer, is the print a resume
    names: the job *job* names, or the file *file_name* names."""
    kept = str(name or "").strip()
    if not kept:
        return False
    if job and kept == str(job).strip():
        return True
    return bool(file_name) and _base(kept) == _base(file_name)


def _is_this_print(point: Any, *, file_name: Any, job: Any) -> bool:
    """Whether the record *point* is of the print the resume names: its job
    (the print's name on the printer) is *job*, or names the same file as
    *file_name*, or the file the record was kept from is *file_name*.  A
    resume that names neither is never matched."""
    if _names_print(getattr(point, "job", ""), file_name=file_name, job=job):
        return True
    return bool(file_name) and _same_file(getattr(point, "file", None), file_name)


def _seen_stop(point: Any) -> bool:
    """Whether the record says Kiln saw the print stop right after the
    reading it holds."""
    seen = getattr(point, "seen_stop_at", None)
    return isinstance(seen, (int, float)) and not isinstance(seen, bool) and math.isfinite(seen)


def recorded_stop(adapter: Any, *, file_name: Any = None, job: Any = None) -> KnownStop | None:
    """Kiln's own record of where the print on *adapter*'s machine stopped,
    or ``None``.

    The record is kept for the machine (a rename or an alias reads the same
    one, and another machine's never answers), and answers only when it is
    of the print asked about: the one *file_name* names (by name, or byte for
    byte when both are files here), or the job *job* names.  A call naming
    neither gets ``None``, so the resume is refused.  Never read on Kiln's
    shared servers; never raises.
    """
    if adapter is None or not (file_name or job) or _on_shared_servers():
        return None
    try:
        from kiln import print_progress

        point = print_progress.last(adapter)
    except Exception:  # noqa: BLE001 -- a record that cannot be read is no record
        logger.debug("known_stop: no record read", exc_info=True)
        return None
    if point is None or not _is_this_print(point, file_name=file_name, job=job):
        return None
    return stop_from(
        RECORD, layer=getattr(point, "layer", None), z_mm=getattr(point, "z_mm", None),
        seen_stop=_seen_stop(point), job=getattr(point, "job", ""),
        next_z_mm=getattr(point, "next_z_mm", None), layers=getattr(point, "layers", None),
        top_z_mm=getattr(point, "top_z_mm", None),
        seen_at=getattr(point, "recorded_at", None), stop_seen_at=getattr(point, "seen_stop_at", None),
        sending_at=getattr(point, "sending_at", None), sent_at=getattr(point, "sent_at", None),
    )


def printer_not_named(asked: Any, names: Iterable[str] | None = None) -> str:
    """The refusal for a resume that names no printer while several are set
    up, or ``""`` when the printer is plain: it was named, or there is only
    one.  *names* are the printers Kiln knows of, one per machine; left out,
    :func:`kiln.which_printer.known_machines` (the caller's own, during a
    call Kiln's servers run for another computer).  A name one of them
    really has names it, even one that is also an alias."""
    from kiln.callers_printers import UNNAMED
    from kiln.which_printer import SEVERAL, PrinterChoice, known_machines

    listed = known_machines() if names is None else names
    machines = tuple(dict.fromkeys(str(n).strip() for n in listed if str(n or "").strip()))
    wanted = str(asked or "").strip()
    if len(machines) <= 1 or wanted in machines or wanted.lower() not in UNNAMED:
        return ""
    return f"{PrinterChoice(None, SEVERAL, machines).ask} Kiln did not move any printer."


def lost_its_print(state: Any) -> Judged | None:
    """``None`` when a printer's own reading, *state* (a ``PrinterState``),
    says no print is on it, so a resume may reset its height; otherwise the
    refusal: a printer that reports a print in flight (printing, paused,
    busy), and a printer Kiln cannot read."""
    from kiln.printers.base import CODE_DID_NOT_ANSWER, PrinterStatus

    unread = {PrinterStatus.OFFLINE, PrinterStatus.UNKNOWN, PrinterStatus.STALE,
              PrinterStatus.UNAUTHORIZED, PrinterStatus.CONNECTION_LIMIT}
    if getattr(state, "connected", False) is not True or getattr(state, "state", None) in unread:
        return Judged(
            code=CODE_DID_NOT_ANSWER,
            refusal=(
                "Kiln could not read the printer, so it could not check that the print has stopped, and it "
                "did not reset the printer's height. Check the printer is on and connected, then ask again."
            ),
        )
    if getattr(state, "is_occupied", True) is not False:
        doing = getattr(getattr(state, "effective_state", None), "value", "") or "busy"
        return Judged(
            code=PRINTER_BUSY,
            refusal=(
                f"The printer says it is still {doing}, so it has not lost its place, and Kiln did not reset "
                "its height. To carry on with a paused print, use `resume_print`."
            ),
        )
    return None


def _finished(reading: Any) -> bool:
    from kiln.printers.base import JobResult

    completion = getattr(reading, "completion", None)
    return getattr(reading, "ended_as", None) is JobResult.COMPLETED or (
        isinstance(completion, (int, float)) and not isinstance(completion, bool) and completion >= 100
    )


def _file_part(name: Any) -> str:
    """A print's name on the printer, without the folders before it."""
    return str(name or "").strip().replace("\\", "/").rsplit("/", 1)[-1]


def names_two_prints(file_name: Any, job: Any) -> Judged | None:
    """The refusal for a resume whose *file_name* and *job* name two
    different print files, or ``None``: one of them left out, the same file
    by name, or a *job* that is not a file name."""
    named, job_name = str(file_name or "").strip(), str(job or "").strip()
    if not named or not job_name or _base(named) == _base(job_name) or not os.path.splitext(_base(job_name))[1]:
        return None
    return Judged(
        code=PRINTS_DISAGREE,
        refusal=(
            f"This resume names two different prints, {_named(named)} and {_named(job_name)}, so Kiln did not "
            "move the printer. Name the one print it is for."
        ),
    )


def moved_on(reading: Any, stop: KnownStop, *, what_works: str = START_AGAIN) -> Judged | None:
    """The refusal when OctoPrint's own job reading (*reading*, a
    ``JobProgress``) names a print other than the one Kiln's record (*stop*)
    is of, or says that print finished; ``None`` when it names that print,
    unfinished, or no print at all."""
    name = _file_part(getattr(reading, "file_name", None))
    if not name:
        return None
    if name != _file_part(stop.job):
        own = _named(_file_part(stop.job))
        return Judged(
            stop=stop, code=RECORD_OUTDATED,
            refusal=(
                f"OctoPrint has {_named(name)} selected, not {own}, the print Kiln's own record is of, so Kiln did "
                f"not move the printer. If {_named(name)} was only selected and never printed, clear the selected "
                f"file in OctoPrint (load {own} there again, without printing it), then ask again. If it has "
                f"printed since, Kiln's record no longer says what stands on the plate: {_lower(what_works)}."
            ),
        )
    if not _finished(reading):
        return None
    return Judged(
        stop=stop, code=PRINT_FINISHED,
        refusal=(
            f"The printer says this print, {_named(name)}, finished, so there is nothing to resume, and Kiln did "
            f"not move the printer. If the part on the plate is not complete, {_lower(START_AGAIN)}."
        ),
    )


def sent_nothing(exc: BaseException) -> bool:
    """Whether a failed send, *exc* (a
    :class:`~kiln.printers.base.PrinterError`), is known to have reached
    nothing: its connection was never made
    (:func:`~kiln.printers.base.never_connected`), or the printer's web server
    answered that very request with a 4xx status other than 408 and 429
    (``http_status``, set where the request was made).  Anything else may
    have moved the printer."""
    from kiln.printers.base import PrinterError, never_connected

    if not isinstance(exc, PrinterError):
        return False
    status = getattr(exc, "http_status", None)
    if isinstance(status, int) and not isinstance(status, bool) and 400 <= status < 500:
        return status not in _NOT_A_REFUSAL
    return never_connected(getattr(exc, "cause", None))


#: What a positioning none of whose lines reached the printer leaves behind,
#: said after the failure.
NOTHING_REACHED_IT = (
    "Nothing reached the printer, so nothing moved, and Kiln kept its record of this print. Put that right, then ask "
    "again: Kiln asks the person to look once more."
)


def may_have_moved(stop: KnownStop) -> str:
    """What a positioning whose lines may have reached the printer leaves
    behind, said after the failure: that it may have moved, that Kiln sends
    nothing again, and what to look for."""
    return (
        "The lines that lift its nozzle and set its height from Kiln's own record of this print, "
        f"{stop.where()}, may have reached the printer, so it may already have moved, and Kiln will not send them "
        f"again. {_look_for_the_lift(stop)}."
    )


def send_unsure(stop: KnownStop) -> Judged:
    """The refusal for a record whose lines may have reached a printer."""
    return Judged(
        stop=stop, code=SEND_UNSURE,
        refusal=(
            "Kiln began to send this printer the lines that lift its nozzle and set its height from its own "
            f"record of this print, {stop.where()}, and never learned whether they arrived, so the printer may "
            f"already have moved, and Kiln will not send them again. {_look_for_the_lift(stop)}."
        ),
    )


def _already_sent(stop: KnownStop) -> Judged:
    """The refusal for a record whose lines a printer's side took."""
    return Judged(
        stop=stop, code=ALREADY_SET,
        refusal=(
            f"Kiln has already sent this printer the lines that set its height from its own record of this "
            f"print, {stop.where()}, so it did not send them again: a second lift would leave the nozzle "
            f"higher than the printer believes. {_look_for_the_lift(stop)}."
        ),
    )


def _look_for_the_lift(stop: KnownStop) -> str:
    """What to do about lines that arrived, or may have."""
    return (
        "Look at the printer: if its nozzle is raised above the part and its heaters are on, start the resume from "
        f"{_next_of(stop)}, about {_mm(stop.next_z_mm or 0.0)} mm; if not, or if the printer was switched off or "
        f"its nozzle was moved since, {_lower(START_AGAIN)}"
    )


def _lower(text: str) -> str:
    return text[:1].lower() + text[1:]


def not_known(what_works: str) -> Judged:
    """The refusal for a resume Kiln has no stopping point for."""
    return Judged(
        refusal=f"Kiln does not know where this print stopped, so it did not move the printer. {what_works}.",
        code=STOP_NOT_KNOWN,
    )


def _not_seen(stop: KnownStop, what_works: str) -> Judged:
    return Judged(
        stop=stop, code=STOP_NOT_KNOWN,
        refusal=(
            f"Kiln's own record has this print at {stop.where()}, but Kiln did not see it stop there, so the "
            f"part may already be taller than that, and Kiln did not move the printer. {what_works}."
        ),
    )


def _far(stop: KnownStop, asked: str, left_out: str, what_works: str) -> Judged:
    """The refusal for a point asked (*asked*) far from a record: *left_out*
    names what to ask again without."""
    return Judged(
        stop=stop, code=STOP_DISAGREES,
        refusal=(
            f"This resume says the print stopped at {asked}, but Kiln's own record has it stopping at "
            f"{stop.where()}, so one of the two is of another print, and Kiln did not move the printer. Ask again "
            f"without the {left_out} and Kiln asks the person at the printer which is right. {what_works}."
        ),
    )


def _printer_disagrees(stop: KnownStop, asked: int) -> Judged:
    return Judged(
        stop=stop, code=STOP_DISAGREES,
        refusal=(
            f"{_capital(stop.whose())} has this print stopping at {stop.where()}, and this resume asked "
            f"for layer {asked}, so Kiln did not move the printer. Ask again with layer {stop.layer}, or "
            "leave the layer out and Kiln works out where to start."
        ),
    )


def _one_up(stop: KnownStop) -> str:
    """The clause said after the layer a resume from a record starts at."""
    return (
        f"the print may have gone on into layer {(stop.layer or 0) + 1}, so starting any lower could bring "
        "the nozzle down onto it"
    )


def _next_of(stop: KnownStop) -> str:
    """The layer after a record's, for a sentence: ``layer 251 of <file>``."""
    of = f" of {_named(stop.job)}" if stop.job else ""
    return f"layer {(stop.layer or 0) + 1}{of}"


def judge_layer(asked: Any, stop: KnownStop | None, *, what_works: str = START_AGAIN) -> Judged:
    """Which layer a resume starts from, against the point Kiln read (*stop*).

    A layer asked must be within one of the point.  From the printer's own
    report the resume starts at the layer the printer is on; from a record,
    only one whose stop Kiln saw, at the layer after it.  No layer asked: the
    same start."""
    if stop is None or stop.layer is None:
        return not_known(what_works)
    if not stop.confirmed:
        return _not_seen(stop, what_works)
    record = stop.source == RECORD
    wanted = _whole(asked)
    if wanted is not None and wanted > 0 and abs(wanted - stop.layer) > 1:
        return _far(stop, f"layer {wanted}", "layer", what_works) if record else _printer_disagrees(stop, wanted)
    if record:
        start = stop.layer + 1
        return Judged(
            layer=start, stop=stop,
            note=f"Kiln resumes from {_next_of(stop)}, the layer after its own record of where the print stopped: {_one_up(stop)}.",
        )
    note = ""
    if wanted is not None and wanted > 0 and wanted != stop.layer:
        note = f"Kiln resumes from layer {stop.layer}, the layer the printer reports it is on, not layer {wanted}."
    return Judged(layer=stop.layer, stop=stop, note=note)


def judge_height(
    asked_mm: Any, stop: KnownStop | None, *, asked_layer: Any = None, what_works: str = START_AGAIN,
) -> Judged:
    """The height a firmware resume sets on the printer: that of Kiln's own
    record (*stop*) of a print the printer no longer holds.

    Refused: no record; a record whose stop Kiln did not see, that has no
    layer above it, or that does not say how tall the whole part is; a record
    whose lines a printer took, or may have; a height asked (*asked_mm*,
    optional) that is not a height above the bed; a height more than
    :data:`RULER_MM`, and more than a layer, from the record's, or a layer
    asked (*asked_layer*) that far from it; and a layer the record's file does
    not have.  Otherwise the height set is the recorded height, and the resume
    starts from the layer after the record (``layer``)."""
    if stop is None or stop.z_mm is None or stop.layer is None:
        return not_known(what_works)
    if not stop.confirmed:
        return _not_seen(stop, what_works)
    if stop.next_z_mm is None or stop.top_z_mm is None:
        lacks = "holds no layer above it, so Kiln has no layer to resume from" if stop.next_z_mm is None else (
            "does not say how tall the whole part is, so Kiln cannot ask whether the part on the printer matches it"
        )
        return Judged(
            stop=stop, code=STOP_NOT_KNOWN,
            refusal=(
                f"Kiln's own record has this print stopping at {stop.where()} and {lacks}, and it did not move the "
                f"printer. {what_works}."
            ),
        )
    if stop.sent_at is not None:
        return _already_sent(stop)
    if stop.sending_at is not None:
        return send_unsure(stop)
    step = stop.next_z_mm - stop.z_mm
    if asked_mm is not None:
        asked = _height(asked_mm)
        if asked is None:
            return Judged(
                stop=stop, code=STOP_DISAGREES,
                refusal=(
                    "A resume height must be a number of millimeters above the bed, so Kiln did not move the "
                    "printer. Leave the height out and Kiln uses its own record of where the print stopped."
                ),
            )
        if abs(asked - stop.z_mm) > max(RULER_MM, step) + _SAME_HEIGHT_MM:
            return _far(stop, f"{_mm(asked)} mm", "height", what_works)
    wanted = _whole(asked_layer)
    if wanted is not None and wanted > 0:
        if stop.layers is not None and wanted > stop.layers:
            return Judged(
                stop=stop, code=STOP_DISAGREES,
                refusal=(
                    f"Kiln's own record has this print stopping at {stop.where()}, and that file has "
                    f"{stop.layers} layers, so layer {wanted} is counted in another file and Kiln could not "
                    f"check it. Kiln did not move the printer. Ask again without the layer. {what_works}."
                ),
            )
        if abs(wanted - stop.layer) > (max(1, round(RULER_MM / step)) if step > 0 else 1):
            return _far(stop, f"layer {wanted}", "layer", what_works)
    return Judged(
        layer=stop.layer + 1, z_mm=stop.z_mm, stop=stop,
        note=(
            f"The resume height is Kiln's own record of where the print stopped, {stop.where()}; start the "
            f"resume from {_next_of(stop)}, about {_mm(stop.next_z_mm)} mm: {_one_up(stop)}."
        ),
    )


def judge_history(stop: KnownStop, history: Any, *, what_works: str = START_AGAIN) -> Judged:
    """Kiln's record (*stop*) against the printer's own history (*history*, a
    ``PrintHistory`` of the record's file and of every print it logged, or
    ``None`` for a printer that keeps none Kiln reads).

    Refused when the history contradicts the record: it says a print of the
    record's file finished at or after Kiln last saw this one running, any
    print it logged ended more than :data:`SAME_STOP_S` seconds after Kiln saw
    this one stop, or the record's file changed more than that after Kiln last
    saw this print; each comparison refuses when the record lacks the moment
    it needs.  Otherwise not refused, with a ``note`` that says what the
    history leaves open, unless it shows this very stop and nothing after it."""
    if history is None:
        return Judged(stop=stop, note=NO_HISTORY)
    name = _named(stop.job) if stop.job else "this file"
    ended = _moment(getattr(history, "last_ended_at", None))
    latest = _moment(getattr(history, "latest_ended_at", None))
    changed = _moment(getattr(history, "changed_at", None))
    seen_at, stop_at = stop.seen_at, stop.stop_seen_at
    if ended is not None and getattr(history, "last_finished", None) is True and (seen_at is None or ended >= seen_at):
        return Judged(
            stop=stop, code=PRINT_FINISHED,
            refusal=(
                f"The printer's own history says a print of {name} finished after Kiln last saw this one "
                f"printing, so Kiln's record no longer says where anything on the plate stopped, and Kiln did "
                f"not move the printer. If the part on the plate is not complete, {_lower(START_AGAIN)}."
            ),
        )
    if latest is not None and (stop_at is None or latest > stop_at + SAME_STOP_S):
        later = str(getattr(history, "latest_name", None) or "").strip()
        which = f"a print of {_named(later)}" if later else "a print"
        return Judged(
            stop=stop, code=RECORD_OUTDATED,
            refusal=(
                f"The printer's own history has {which} ending after Kiln saw this one stop, so Kiln's record "
                "may be of an earlier print, or the print ran on after Kiln lost sight of it, and Kiln did not "
                f"move the printer. {what_works}."
            ),
        )
    held = getattr(history, "held", False)
    if held and changed is not None and (seen_at is None or changed > seen_at + SAME_STOP_S):
        return Judged(
            stop=stop, code=RECORD_OUTDATED,
            refusal=(
                f"The printer holds a copy of {name} that changed after Kiln last saw this print, so Kiln's "
                f"record may be of the file before it changed, and Kiln did not move the printer. {what_works}."
            ),
        )
    if getattr(history, "undated", False):
        return Judged(stop=stop, note=HISTORY_UNDATED)
    if not held:
        return Judged(stop=stop, note=FILE_NOT_HELD)
    if ended is None or seen_at is None or ended < seen_at:
        return Judged(stop=stop, note=STOP_NOT_SHOWN)
    return Judged(stop=stop)


__all__ = [
    "ALREADY_SET",
    "HISTORY_UNREAD",
    "LOOK_FIRST",
    "NOTHING_REACHED_IT",
    "NOT_CONFIRMED",
    "NOT_SENT",
    "NO_HISTORY",
    "PRINTER",
    "PRINTER_BUSY",
    "PRINTER_NOT_NAMED",
    "PRINTS_DISAGREE",
    "PRINT_FINISHED",
    "RECORD",
    "RECORD_OUTDATED",
    "RULER_MM",
    "SAME_STOP_S",
    "SEND_UNSURE",
    "START_AGAIN",
    "STOP_DISAGREES",
    "STOP_NOT_KNOWN",
    "Judged",
    "KnownStop",
    "judge_height",
    "judge_history",
    "judge_layer",
    "lost_its_print",
    "moved_on",
    "names_two_prints",
    "may_have_moved",
    "not_known",
    "printer_not_named",
    "printer_stop",
    "recorded_stop",
    "send_unsure",
    "sent_nothing",
    "stop_from",
]
