"""Where each print has got to, kept on this computer so it outlasts a power cut.

One record per MACHINE, :class:`StopPoint`: the print (as the printer names
it), the layer it has reached, the height the sliced file lays that layer at,
the heights of the next layer and of the last one, the file's count of
layers, when Kiln last saw the print, when Kiln saw it stop, and whether a
resume began to set, or set, the printer's height from it.  :func:`record`
keeps it, :func:`last` reads it back (in this process or any later one),
:func:`clear` removes it.  Each machine's record is its own small file under Kiln's folder
(``~/.kiln/print_progress``, or ``$KILN_HOME/print_progress``).

Which machine: the printer registry's identity for it (its serial, else its
address; :func:`kiln.registry.stable_machine_fingerprint`), never a name.  A
printer can be named by its registered name, an alias such as ``default``, a
name it was renamed to, or its adapter: each finds the same record, two
printers of one model keep two records, and a record never answers for
another machine.  The person's current name for the printer is kept beside
the record and reported by :func:`last`.  A printer with neither a serial nor
an address keeps no record.

Where records come from (:func:`observe`): every job reading Kiln takes from
a printer is handed here.  A reading of a running print that Kiln can place
on a layer of the file it sent for that print records that layer and the
heights the file gives; any other reading records nothing.

What a record says, exactly, and the safety invariant:

* ``layer`` and ``z_mm`` are where Kiln last saw the print: the layer counted
  in the file named ``job`` and the height that file lays it at; the part
  stands at most one layer above it.  ``recorded_at`` is when the reading
  that wrote it began; while the print stays on one layer the record is
  written again at least every :data:`REFRESH_S` seconds.  While nobody is
  watching the print, nothing is written, and the part may have grown since
  ``recorded_at``.
* ``seen_stop_at`` is set only when this Kiln process found the print stopped
  in a reading that began within :data:`STOP_SEEN_WITHIN_S` seconds of the
  reading that last saw it running at the recorded layer; otherwise it stays
  ``None``.  Setting it never moves ``recorded_at``; the print seen running
  again removes it.
* ``sending_at`` and ``sent_at`` are set only on a record whose stop Kiln saw
  and go with it.  :func:`claim` sets the first right before the lines that
  set a printer's height from the record are sent, at most once at a time
  across every Kiln process; :func:`sent` sets the second once the printer's
  side has taken them; :func:`release` takes the first off when none of them
  was sent.  A record with only ``sending_at`` is one whose lines may have
  arrived.
* A record is written whole or not at all, so a power cut during a write
  leaves the previous record readable.
* A reading of a lower layer for the same print, begun within
  :data:`_LATE_READING_S` seconds of the reading on file, never replaces it.
* It is kept through every ending Kiln cannot tell from a power cut (a fault,
  an idle the printer explains no further, a lost connection).  It is removed
  when the printer says the print finished, when Kiln itself cancels it (a
  cancel that keeps the heaters on keeps it), and when Kiln starts another
  print on that machine.
* Nothing here raises into a print: a record that cannot be written is
  logged and the print goes on.  On Kiln's shared servers nothing is written
  or read.

Not the estimate of how long a print has left: that is :mod:`kiln.progress`.

Pinned by ``tests/test_print_progress.py`` and
``tests/test_print_progress_hooks.py``.
"""

from __future__ import annotations

import bisect
import contextlib
import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_FOLDER = "print_progress"
_LOCK_FILE = ".lock"
_SCHEMA = 3
#: Records kept at most, one per machine; writing a new machine's record
#: past it removes the one written longest ago.
MAX_RECORDS = 256
#: Longest printer name, print name and file path a record keeps.
_MAX_PRINTER = 256
_MAX_JOB = 512
_MAX_FILE = 1024
#: Highest layer number a record takes.
_MAX_LAYER = 1_000_000
#: A record file larger than this is not a record.
_MAX_RECORD_BYTES = 16_384
#: A reading of a lower layer for the same print that began within this many
#: seconds, either way, of the reading on file never replaces it.
_LATE_READING_S = 30.0
#: While a print stays on one layer, its record is written again this often,
#: so ``recorded_at`` says when Kiln last saw the print there.
REFRESH_S = 60.0
#: A stop is vouched for only when the reading that found it began within
#: this many seconds of the reading that last saw the print running at the
#: recorded layer (Kiln's watch on a print reads every 2.5 seconds).
STOP_SEEN_WITHIN_S = 6.0
#: A file up to this size is read for its layers inside the reading that
#: first needs it; a larger one is read on a thread of its own, and nothing is
#: recorded for it until that read is done.
_READ_NOW_BYTES = 4 * 1024 * 1024
#: The largest file read for its layers at all.
_MAX_FILE_BYTES = 512 * 1024 * 1024
#: Layer tables kept in memory, and how long the file matched to a print
#: name (or the lack of one) is used before it is looked up again.
_TABLES_KEPT = 8
_NAMES_KEPT = 64
_MATCH_KEPT_S = 60.0

#: Cura's layer line (``;LAYER:12``); the other slicers' layer line is
#: :data:`kiln.gcode.LAYER_CHANGE_LINE`.
_CURA_LAYER_LINE = re.compile(r"^;LAYER:-?\d+\s*$")


@dataclass(frozen=True)
class StopPoint:
    """Where a print had got to when Kiln last recorded it."""

    #: The printer's name: the person's current name for this machine.
    printer: str
    #: The print, as the printer names it (its file name on the printer).
    job: str
    #: The file on this computer the layer's height was read from, if any.
    file: str | None
    #: The layer reached: counted in the file being printed, or as the
    #: printer numbers it.
    layer: int
    #: The height, in millimeters, that the file lays that layer at.
    z_mm: float
    #: When the reading that wrote this record began (seconds since the epoch).
    recorded_at: float
    #: When Kiln saw this print stop, from a reading that came straight after
    #: one showing it running at this layer (seconds since the epoch);
    #: ``None`` when Kiln did not see it stop.
    seen_stop_at: float | None = None
    #: The height, in millimeters, the same file lays the next layer at;
    #: ``None`` when no layer follows, or none was recorded.
    next_z_mm: float | None = None
    #: How many layers the file has; ``None`` when not recorded.
    layers: int | None = None
    #: The height, in millimeters, the same file lays its last layer at;
    #: ``None`` when not recorded.
    top_z_mm: float | None = None
    #: When Kiln began to send the lines that set the printer's height from
    #: this record (seconds since the epoch); ``None`` until it did.
    sending_at: float | None = None
    #: When the printer's side took those lines (seconds since the epoch);
    #: ``None`` until it did.
    sent_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "printer": self.printer,
            "job": self.job,
            "file": self.file,
            "layer": self.layer,
            "z_mm": self.z_mm,
            "recorded_at": self.recorded_at,
            "seen_stop_at": self.seen_stop_at,
            "next_z_mm": self.next_z_mm,
            "layers": self.layers,
            "top_z_mm": self.top_z_mm,
            "sending_at": self.sending_at,
            "sent_at": self.sent_at,
        }


# ---------------------------------------------------------------------------
# Which machine
# ---------------------------------------------------------------------------


def _hosted() -> bool:
    """Whether this process is Kiln's shared server.  Unsure reads as yes."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- unsure is treated as hosted: keep and read nothing
        return True


def _text(value: Any, longest: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and len(value) <= longest else None


def _machine_of(printer: Any) -> tuple[str, str] | None:
    """``(machine, name)`` for *printer*: an adapter, or a name the printer
    registry resolves to one (a registered name, an alias such as
    ``default``, or a mention of one printer).  *machine* is the registry's
    identity for it, *name* the person's current name for it.  ``None`` for
    a printer the registry does not know, or one with neither a serial nor
    an address."""
    from kiln.printers.base import outcome_printer_name
    from kiln.registry import get_printer_registry, stable_machine_fingerprint

    adapter = printer
    if isinstance(printer, str):
        if not printer.strip():
            return None
        try:
            adapter = get_printer_registry().get(printer.strip())
        except Exception:  # noqa: BLE001 -- a name the registry cannot place names no machine
            return None
    machine = stable_machine_fingerprint(adapter)
    if not machine:
        return None
    name = _text(outcome_printer_name(adapter), _MAX_PRINTER) or _text(printer, _MAX_PRINTER) or "printer"
    return machine, name


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------

_LOCK = threading.Lock()
#: ``machine -> (job, layer, when)`` this process last wrote, so a reading
#: that changes nothing touches no disk until the record is due again.
_WRITTEN: dict[str, tuple[str, int, float]] = {}
#: ``machine -> (job, layer, when)``: the last reading in this process that
#: saw the print running, and at which layer.  Only a stop found right after
#: it is vouched for (:func:`stopped`).
_LAST_SEEN: dict[str, tuple[str, int, float]] = {}


def _folder() -> Path:
    home = Path(os.environ.get("KILN_HOME", "").strip() or (Path.home() / ".kiln"))
    return home / _FOLDER


def _file_for(machine: str) -> Path:
    """The record file for *machine*: a digest of its identity, so no two
    machines share a file and no identity leaves the folder."""
    return _folder() / f"{hashlib.sha256(machine.encode('utf-8')).hexdigest()[:32]}.json"


@contextlib.contextmanager
def _locked() -> Iterator[None]:
    """This process's lock, then the folder's lock every Kiln process takes."""
    from kiln.file_lock import exclusive_file_lock

    with _LOCK:
        folder = _folder()
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / _LOCK_FILE, "a+b") as handle, exclusive_file_lock(handle):
            yield


def _seconds(value: Any) -> float | None:
    """A moment in seconds since the epoch, or ``None`` for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None


class _Unfit(ValueError):
    """A value a record cannot hold."""


def _kept_height(value: Any) -> float | None:
    """A height a record can hold, rounded, or ``None`` for ``None``.  Raises
    :class:`_Unfit` for anything else, a height outside the span a resume
    takes (:data:`kiln.printers.safe_motion.RESUME_HEIGHT_MM`) included."""
    if value is None:
        return None
    from kiln.printers.safe_motion import RESUME_HEIGHT_MM

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Unfit
    height = float(value)
    low, high = RESUME_HEIGHT_MM
    if not math.isfinite(height) or not low <= height <= high:
        raise _Unfit
    return round(height, 4)


def _kept_moment(value: Any) -> float | None:
    """A moment a record can hold, or ``None`` for ``None``; raises :class:`_Unfit` otherwise."""
    if value is None:
        return None
    when = _seconds(value)
    if when is None:
        raise _Unfit
    return when


def _point(
    printer: Any, job: Any, layer: Any, z_mm: Any, file: Any, recorded_at: Any, seen_stop_at: Any = None,
    *, next_z_mm: Any = None, layers: Any = None, top_z_mm: Any = None, sending_at: Any = None, sent_at: Any = None,
) -> StopPoint | None:
    """A :class:`StopPoint` from these values, or ``None`` for any value a
    record cannot hold (a height outside the span a resume takes,
    :data:`kiln.printers.safe_motion.RESUME_HEIGHT_MM`, a next or last layer
    below this one, and a layer past the file's count included)."""
    name, print_name = _text(printer, _MAX_PRINTER), _text(job, _MAX_JOB)
    if name is None or print_name is None:
        return None
    if isinstance(layer, bool) or not isinstance(layer, int) or not 0 <= layer <= _MAX_LAYER:
        return None
    if layers is not None and (
        isinstance(layers, bool) or not isinstance(layers, int) or not layer <= layers <= _MAX_LAYER
    ):
        return None
    path = None
    if file is not None:
        path = _text(file, _MAX_FILE)
        if path is None:
            return None
    try:
        height, following, top = _kept_height(z_mm), _kept_height(next_z_mm), _kept_height(top_z_mm)
        when = _kept_moment(recorded_at)
        stop, began, taken = (_kept_moment(value) for value in (seen_stop_at, sending_at, sent_at))
    except (_Unfit, ImportError):
        return None
    if height is None or when is None or any(above is not None and above < height for above in (following, top)):
        return None
    return StopPoint(
        printer=name, job=print_name, file=path, layer=layer, z_mm=height, recorded_at=when,
        seen_stop_at=stop, next_z_mm=following, layers=layers, top_z_mm=top, sending_at=began, sent_at=taken,
    )


def _load(path: Path, machine: str) -> StopPoint | None:
    """The record in *path*, when it is *machine*'s; ``None`` for a missing,
    partial or foreign file.  Never raises."""
    try:
        if path.stat().st_size > _MAX_RECORD_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != _SCHEMA or data.get("machine") != machine:
        return None
    return _point(
        data.get("printer"), data.get("job"), data.get("layer"), data.get("z_mm"),
        data.get("file"), data.get("recorded_at"), data.get("seen_stop_at"),
        next_z_mm=data.get("next_z_mm"), layers=data.get("layers"), top_z_mm=data.get("top_z_mm"),
        sending_at=data.get("sending_at"), sent_at=data.get("sent_at"),
    )


def _sync_folder(folder: Path) -> None:
    """Flush the folder's entry for a moved file to the disk, where the
    system allows opening a folder."""
    with contextlib.suppress(OSError, AttributeError):
        fd = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write(path: Path, machine: str, point: StopPoint) -> bool:
    """Replace *path* with *point*: written to a file of its own, flushed to
    the disk, then moved over the old record.  ``False`` when it could not
    be written; the old record is then as it was."""
    payload = json.dumps({"schema": _SCHEMA, "machine": machine, **point.to_dict()}, sort_keys=True)
    tmp: str | None = None
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        tmp = None
        _sync_folder(path.parent)
        return True
    except OSError:
        logger.warning("The print's progress could not be written for %s", point.printer, exc_info=True)
        return False
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _make_room(keep: Path) -> None:
    """Remove the records written longest ago past :data:`MAX_RECORDS`, and
    any half-written file a cut left behind."""
    folder = keep.parent
    with contextlib.suppress(OSError):
        for stray in folder.glob(".*.tmp"):
            with contextlib.suppress(OSError):
                if time.time() - stray.stat().st_mtime > 60:
                    stray.unlink()
        records = [one for one in folder.glob("*.json") if one != keep]
        if len(records) < MAX_RECORDS:
            return
        records.sort(key=lambda one: one.stat().st_mtime)
        for old in records[: len(records) - MAX_RECORDS + 1]:
            with contextlib.suppress(OSError):
                old.unlink()


def _keep(
    machine: str, name: str, job: Any, layer: Any, z_mm: Any, file: Any,
    *, next_z_mm: Any = None, layers: Any = None, top_z_mm: Any = None, read_at: float | None = None,
) -> None:
    """Write where *job* on *machine* has got to, from a reading begun at
    *read_at* (now when not given); see :func:`record`."""
    point = _point(
        name, job, layer, z_mm, file, time.time() if read_at is None else read_at,
        next_z_mm=next_z_mm, layers=layers, top_z_mm=top_z_mm,
    )
    if point is None:
        logger.debug("A print's progress was not recorded: a value it carried cannot be kept")
        return
    try:
        path = _file_for(machine)
        with _locked():
            held = _load(path, machine)
            if held is not None and held.job == point.job:
                age = point.recorded_at - held.recorded_at
                same_place = (held.layer, held.z_mm, held.file) == (point.layer, point.z_mm, point.file)
                if held.seen_stop_at is not None and point.recorded_at < held.seen_stop_at:
                    return
                if same_place and age < REFRESH_S and held.seen_stop_at is None:
                    _WRITTEN[machine] = (point.job, point.layer, held.recorded_at)
                    return
                if point.layer < held.layer and abs(age) < _LATE_READING_S:
                    return
            if held is None:
                _make_room(path)
            if _write(path, machine, point):
                _WRITTEN[machine] = (point.job, point.layer, point.recorded_at)
    except Exception:  # noqa: BLE001 -- a record never stops a print
        logger.warning("The print's progress could not be recorded for %s", name, exc_info=True)


def _forget(machine: str, job: str | None = None) -> None:
    """Remove *machine*'s record (only when it is for *job*, when named)."""
    try:
        path = _file_for(machine)
        if not path.exists():
            _WRITTEN.pop(machine, None)
            _LAST_SEEN.pop(machine, None)
            return
        with _locked():
            if job is not None:
                held = _load(path, machine)
                if held is not None and held.job != job:
                    return
            _WRITTEN.pop(machine, None)
            _LAST_SEEN.pop(machine, None)
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            _sync_folder(path.parent)
    except Exception:  # noqa: BLE001 -- a record never stops a print
        logger.warning("A print's progress could not be removed", exc_info=True)


def record(
    printer: Any, job: str, *, layer: int, z_mm: float, file: str | None = None,
    next_z_mm: float | None = None, layers: int | None = None, top_z_mm: float | None = None,
) -> None:
    """Keep where *job* on *printer* (a name the printer registry knows, or
    an adapter) has got to: *layer*, laid at *z_mm* (millimeters), read from
    *file* on this computer when there is one, whose next layer is laid at
    *next_z_mm*, which has *layers* layers and lays its last one at
    *top_z_mm*, when known.

    Replaces the machine's record, unless it holds the same print at the
    same place, written less than :data:`REFRESH_S` ago, a higher layer of
    the same print written within :data:`_LATE_READING_S` seconds, or a
    stop Kiln saw after this reading began.  The print is running, so the
    new record says Kiln has not seen it stop.  A value a record cannot
    hold, and a printer that names no machine, write nothing.  Never raises."""
    if _hosted():
        return
    try:
        who = _machine_of(printer)
    except Exception:  # noqa: BLE001 -- a printer Kiln cannot place keeps nothing
        who = None
    if who is None:
        logger.debug("A print's progress was not recorded: the printer names no machine")
        return
    _keep(who[0], who[1], job, layer, z_mm, file, next_z_mm=next_z_mm, layers=layers, top_z_mm=top_z_mm)


def last(printer: Any, job: str | None = None) -> StopPoint | None:
    """The record kept for *printer*'s machine (only for *job*, when named),
    or ``None``.  *printer* is a name the printer registry knows (its own
    name, an alias such as ``default``, a name it was renamed to) or an
    adapter; the record reports the person's current name for it.  Reads the
    disk, so it answers in any process.  Never raises."""
    if _hosted():
        return None
    try:
        who = _machine_of(printer)
    except Exception:  # noqa: BLE001 -- a printer Kiln cannot place has no record
        return None
    if who is None:
        return None
    machine, name = who
    point = _load(_file_for(machine), machine)
    if point is None or (job is not None and point.job != job):
        return None
    return dataclasses.replace(point, printer=name)


def clear(printer: Any, job: str | None = None) -> None:
    """Remove the record kept for *printer*'s machine (only when it is for
    *job*, when named).  Never raises."""
    if _hosted():
        return
    try:
        who = _machine_of(printer)
    except Exception:  # noqa: BLE001 -- a printer Kiln cannot place has nothing to remove
        return
    if who is None:
        return
    _forget(who[0], job)


# ---------------------------------------------------------------------------
# The layers of a file
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Layers:
    """The layers of one sliced file: the height each is laid at, and where
    each begins in the file and in a printer's card copy of it
    (:func:`card_line`)."""

    tops: tuple[float, ...]
    starts: tuple[int, ...]
    card_starts: tuple[tuple[int, ...], tuple[int, ...]]
    size: int
    card_sizes: tuple[int, int]
    #: Whether the starts are known (a file read as bytes; not a plate
    #: read out of a 3MF).
    positions: bool = True

    def layer_at(self, position: int, size: int) -> int | None:
        """The layer holding byte *position* of the copy *size* bytes long
        (the file itself or a card copy), counted from 1; ``None`` before the
        first layer or for a copy of another size."""
        if not self.positions:
            return None
        if size == self.size:
            starts = self.starts
        elif size == self.card_sizes[0]:
            starts = self.card_starts[0]
        elif size == self.card_sizes[1]:
            starts = self.card_starts[1]
        else:
            return None
        if not 0 <= position <= size:
            return None
        found = bisect.bisect_left(starts, position)
        return found if found >= 1 else None


def card_line(line: str) -> str:
    """The command a printer's card keeps for *line*: the line without its
    comment and surrounding spaces (empty for a comment or blank line).
    The USB card upload writes each line through this."""
    return line.split(";", 1)[0].strip()


def _read_layers(lines: Iterable[tuple[str, int]], *, positions: bool) -> Layers | None:
    """:class:`Layers` from ``(line, bytes)`` pairs, or ``None`` for a file
    with no layer lines, a layer whose height the file does not give, or
    heights that come down."""
    from kiln.gcode import LAYER_CHANGE_LINE, LAYER_Z_LINE, axis_value

    tops: list[float | None] = []
    starts: list[int] = []
    card_starts: list[list[int | None]] = [[], []]
    style: str | None = None
    offset = 0
    card = [0, 0]
    waiting = False
    absolute = True
    for line, length in lines:
        text = line.strip()
        if text.startswith(";"):
            kind = (
                "change" if LAYER_CHANGE_LINE.match(text)
                else "cura" if _CURA_LAYER_LINE.match(text)
                else None
            )
            if kind is not None and style is None:
                style = kind
            if kind is not None and kind == style:
                for one in (0, 1):
                    if card_starts[one] and card_starts[one][-1] is None:
                        card_starts[one][-1] = card[one]
                    card_starts[one].append(None)
                tops.append(None)
                starts.append(offset)
                waiting = True
            elif waiting and (stated := LAYER_Z_LINE.match(text)) is not None:
                tops[-1] = float(stated.group(1))
                waiting = False
        else:
            command = card_line(text)
            if command:
                encoded = len(command.encode("utf-8"))
                for one in (0, 1):
                    if card_starts[one] and card_starts[one][-1] is None:
                        card_starts[one][-1] = card[one]
                    card[one] += encoded + 1 + one
                head = command.split(None, 1)[0].upper()
                if head == "G90":
                    absolute = True
                elif head == "G91":
                    absolute = False
                elif waiting and head in ("G0", "G1"):
                    height = axis_value(command, "Z")
                    if height is not None:
                        if not absolute:
                            return None
                        tops[-1] = height
                        waiting = False
        offset += length
    if not tops:
        return None
    for one in (0, 1):
        card_starts[one] = [card[one] if start is None else start for start in card_starts[one]]
    heights: list[float] = []
    for top in tops:
        if top is None or not math.isfinite(top) or top < 0:
            return None
        if heights and top < heights[-1] - 1e-6:
            return None
        heights.append(top)
    return Layers(
        tops=tuple(heights),
        starts=tuple(starts),
        card_starts=(tuple(card_starts[0]), tuple(card_starts[1])),  # type: ignore[arg-type]
        size=offset,
        card_sizes=(card[0], card[1]),
        positions=positions,
    )


def _byte_lines(path: str) -> Iterator[tuple[str, int]]:
    with open(path, "rb") as handle:
        for raw in handle:
            yield raw.decode("utf-8", errors="replace"), len(raw)


def layers_of(path: str, plate: int | None = None) -> Layers | None:
    """The layers of the sliced file at *path* (for a sliced 3MF, of the
    plate it prints, heights only), or ``None`` when Kiln cannot read them.
    Never raises."""
    try:
        if os.path.getsize(path) > _MAX_FILE_BYTES:
            return None
        if str(path).lower().endswith(".3mf"):
            from kiln.file_metadata import printed_gcode_lines

            lines = printed_gcode_lines(path, plate)
            if not lines:
                return None
            return _read_layers(((line, 0) for line in lines), positions=False)
        return _read_layers(_byte_lines(path), positions=True)
    except Exception:  # noqa: BLE001 -- a file Kiln cannot read records nothing
        logger.debug("The layers of a sent file could not be read", exc_info=True)
        return None


_TABLES_LOCK = threading.Lock()
#: ``(path, size, mtime, plate) -> Layers or None``, newest last.
_TABLES: dict[tuple[str, int, int, int | None], Layers | None] = {}
_READING: set[tuple[str, int, int, int | None]] = set()


def _layers_for(path: str, plate: int | None) -> Layers | None:
    """The layers of *path*, read once per version of the file.  A small
    file is read by whichever reading needs it, so several printers printing
    it at once each get it; a large file is read once, on a thread of its
    own, and answers ``None`` until it is."""
    try:
        stat = os.stat(path)
    except OSError:
        return None
    key = (path, stat.st_size, stat.st_mtime_ns, plate)
    small = stat.st_size <= _READ_NOW_BYTES
    with _TABLES_LOCK:
        if key in _TABLES:
            return _TABLES[key]
        if not small:
            if key in _READING:
                return None
            _READING.add(key)

    def read() -> Layers | None:
        table = layers_of(path, plate)
        with _TABLES_LOCK:
            _READING.discard(key)
            _TABLES[key] = table
            while len(_TABLES) > _TABLES_KEPT:
                _TABLES.pop(next(iter(_TABLES)))
        return table

    if small:
        return read()
    threading.Thread(target=read, name="kiln-print-progress-layers", daemon=True).start()
    return None


# ---------------------------------------------------------------------------
# The shared read
# ---------------------------------------------------------------------------

_NAMES_LOCK = threading.Lock()
#: ``(machine, job) -> (path or None, plate, when matched)``.
_NAMES: dict[tuple[str, str], tuple[str | None, int | None, float]] = {}


def _sent_file(machine: str, printer: str, job: str) -> tuple[str | None, int | None]:
    """The file Kiln sent for *job* on *machine* (named *printer*), and for a
    sliced 3MF the plate its start recorded.  Matched once a minute."""
    now = time.monotonic()
    with _NAMES_LOCK:
        held = _NAMES.get((machine, job))
        if held is not None and now - held[2] < _MATCH_KEPT_S:
            return held[0], held[1]
    from kiln.learned_print_time import sent_file_path

    path = sent_file_path(job)
    path = path if path and os.path.isfile(path) else None
    plate = None
    if path is not None and path.lower().endswith(".3mf"):
        plate = _started_plate(printer, job)
    with _NAMES_LOCK:
        _NAMES[(machine, job)] = (path, plate, now)
        while len(_NAMES) > _NAMES_KEPT:
            _NAMES.pop(next(iter(_NAMES)))
    return path, plate


def _started_plate(printer: str, job: str) -> int | None:
    """The plate the start of *job* on *printer* recorded, or ``None``."""
    with contextlib.suppress(Exception):
        from kiln.learned_print_time import _machine
        from kiln.persistence import get_db

        running = get_db().running_print(*_machine(printer))
        if running and os.path.basename(str(running.get("file_name") or "")) == os.path.basename(job):
            plate = running.get("plate_number")
            return plate if isinstance(plate, int) and not isinstance(plate, bool) else None
    return None


def _whole(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True)
class _Reading:
    machine: str
    printer: str
    job: str
    finished: bool = False
    layer: int = 0
    z_mm: float = 0.0
    file: str | None = None
    next_z_mm: float | None = None
    layers: int | None = None
    top_z_mm: float | None = None


def _reading(adapter: Any, job: Any) -> _Reading | None:
    """What one job reading says about where the print is, or ``None``.

    A printer's job reading can still name the last print after it ended,
    so a layer is taken only while the last state Kiln read from this
    printer shows a job on it (:func:`kiln.auto_record_hook.job_on_printer`)."""
    if getattr(adapter, "_kiln_outcome_delegated", False):
        return None
    name = _text(getattr(job, "file_name", None), _MAX_JOB)
    if name is None:
        return None
    who = _machine_of(adapter)
    if who is None:
        return None
    machine, printer = who
    from kiln.auto_record_hook import job_on_printer
    from kiln.printers.base import JobResult, outcome_printer_name

    if not getattr(job, "is_active", True) or not job_on_printer(outcome_printer_name(adapter)):
        completion = getattr(job, "completion", None)
        finished = getattr(job, "ended_as", None) is JobResult.COMPLETED or (
            isinstance(completion, (int, float)) and not isinstance(completion, bool) and completion >= 100
        )
        return _Reading(machine=machine, printer=printer, job=name, finished=True) if finished else None
    position, size = _whole(getattr(job, "file_position", None)), _whole(getattr(job, "file_size", None))
    reported = _whole(getattr(job, "current_layer", None))
    if (position is None or size is None) and (reported is None or reported < 1):
        return None
    path, plate = _sent_file(machine, printer, name)
    if path is None:
        return None
    table = _layers_for(path, plate)
    if table is None:
        return None
    layer = None
    if position is not None and size is not None:
        layer = table.layer_at(position, size)
    if layer is None and reported is not None and reported >= 1:
        total = _whole(getattr(job, "total_layers", None))
        if (total is None or total == len(table.tops)) and reported <= len(table.tops):
            layer = reported
    if layer is None:
        return None
    return _Reading(
        machine=machine, printer=printer, job=name, layer=layer, z_mm=table.tops[layer - 1], file=path,
        next_z_mm=table.tops[layer] if layer < len(table.tops) else None, layers=len(table.tops),
        top_z_mm=table.tops[-1],
    )


def observe(adapter: Any, job: Any, *, read_at: float | None = None) -> None:
    """Record what one job reading from *adapter*, begun at *read_at*
    (seconds since the epoch; now when not given), says: a new layer of the
    running print, or a print the printer says finished (its record is
    removed).  Every adapter's ``get_job`` hands its reading here.  Never
    raises."""
    if _hosted():
        return
    try:
        seen = _reading(adapter, job)
    except Exception:  # noqa: BLE001 -- a reading never stops a print
        logger.debug("A job reading was not read for its progress", exc_info=True)
        return
    if seen is None:
        return
    if seen.finished:
        _forget(seen.machine, seen.job)
        return
    began = _seconds(read_at) or time.time()
    last_seen = _LAST_SEEN.get(seen.machine)
    if last_seen is None or began >= last_seen[2]:
        _LAST_SEEN[seen.machine] = (seen.job, seen.layer, began)
    written = _WRITTEN.get(seen.machine)
    if written is not None and written[:2] == (seen.job, seen.layer) and time.time() - written[2] < REFRESH_S:
        return
    _keep(
        seen.machine, seen.printer, seen.job, seen.layer, seen.z_mm, seen.file,
        next_z_mm=seen.next_z_mm, layers=seen.layers, top_z_mm=seen.top_z_mm, read_at=began,
    )


# ---------------------------------------------------------------------------
# Endings
# ---------------------------------------------------------------------------


def stopped(printer: Any, *, read_at: float | None = None) -> None:
    """Kiln found *printer* (a name the registry knows, or an adapter) dark
    or stopped without a clean ending, in a reading taken at *read_at*
    (seconds since the epoch; now when not given).  Its record says so
    (``seen_stop_at``) when that reading began within
    :data:`STOP_SEEN_WITHIN_S` of the reading in this process that last saw
    the print running at the recorded layer; otherwise nothing changes.
    ``recorded_at`` is never moved.  Never raises."""
    if _hosted():
        return
    try:
        who = _machine_of(printer)
    except Exception:  # noqa: BLE001 -- a printer Kiln cannot place has nothing to vouch for
        return
    if who is None:
        return
    machine = who[0]
    seen = _LAST_SEEN.get(machine)
    when = time.time() if read_at is None else _seconds(read_at)
    if seen is None or when is None or abs(when - seen[2]) > STOP_SEEN_WITHIN_S:
        return
    try:
        path = _file_for(machine)
        with _locked():
            held = _load(path, machine)
            if held is None or (held.job, held.layer) != seen[:2] or held.seen_stop_at is not None:
                return
            if _write(path, machine, dataclasses.replace(held, seen_stop_at=when)):
                _LAST_SEEN.pop(machine, None)
                _WRITTEN.pop(machine, None)
    except Exception:  # noqa: BLE001 -- a record never stops a print
        logger.warning("A print's stop could not be recorded for %s", who[1], exc_info=True)


def _held_for(printer: Any) -> tuple[str, str] | None:
    """``(machine, name)`` for *printer*, or ``None``; never raises."""
    if _hosted():
        return None
    try:
        return _machine_of(printer)
    except Exception:  # noqa: BLE001 -- a printer Kiln cannot place has no record
        return None


def _seen_stopping(held: StopPoint | None, job: str, layer: int) -> bool:
    return held is not None and (held.job, held.layer) == (job, layer) and held.seen_stop_at is not None


def claim(printer: Any, job: str, layer: int) -> float | None:
    """Take *printer*'s record of *job*, stopped at *layer* in a stop Kiln
    saw, right before the lines that set a printer's height from it are sent:
    ``sending_at`` is set to now, under the lock every Kiln process takes, and
    the moment is returned once it is on the disk.  ``None`` when the record
    is already taken, is no longer that stop, or could not be written: one
    claim per record at a time.  Never raises."""
    who = _held_for(printer)
    if who is None:
        return None
    machine = who[0]
    try:
        path = _file_for(machine)
        with _locked():
            held = _load(path, machine)
            if not _seen_stopping(held, job, layer) or held.sending_at is not None or held.sent_at is not None:
                return None
            now = time.time()
            return now if _write(path, machine, dataclasses.replace(held, sending_at=now)) else None
    except Exception:  # noqa: BLE001 -- a claim that cannot be written is no claim
        logger.warning("A print's record could not be claimed for %s", who[1], exc_info=True)
        return None


def _settle_claim(printer: Any, job: str, layer: int, claimed_at: float, **marks: Any) -> bool:
    """Write *marks* on the record claimed at *claimed_at*; ``True`` once they
    are on the disk.  A record claimed at another moment, or no longer that
    stop, is left as it is.  Never raises."""
    who = _held_for(printer)
    if who is None:
        return False
    machine = who[0]
    try:
        path = _file_for(machine)
        with _locked():
            held = _load(path, machine)
            if not _seen_stopping(held, job, layer) or held.sending_at != claimed_at:
                return False
            return _write(path, machine, dataclasses.replace(held, **marks))
    except Exception:  # noqa: BLE001 -- a claim kept as it is reads as lines that may have arrived
        logger.warning("A print's record could not be settled for %s", who[1], exc_info=True)
        return False


def sent(printer: Any, job: str, layer: int, claimed_at: float) -> bool:
    """Note that the printer's side took the lines sent under the claim
    (:func:`claim`) made at *claimed_at* on *printer*'s record of *job* at
    *layer* (``sent_at``).  ``True`` once it is on the disk; never raises."""
    return _settle_claim(printer, job, layer, claimed_at, sent_at=time.time())


def release(printer: Any, job: str, layer: int, claimed_at: float) -> bool:
    """Give back the claim (:func:`claim`) made at *claimed_at* on
    *printer*'s record of *job* at *layer*, when nothing was sent under it.
    ``True`` once ``sending_at`` is clear on the disk; never raises."""
    return _settle_claim(printer, job, layer, claimed_at, sending_at=None)


#: Set while a cancel that keeps the heaters on runs: the first step of a
#: resume, which reads this record afterwards.
_KEPT_THROUGH_CANCEL: ContextVar[bool] = ContextVar("kiln_print_progress_kept_through_cancel", default=False)


@contextlib.contextmanager
def kept_through_cancel() -> Iterator[None]:
    """A cancel made inside this block keeps the printer's record."""
    token = _KEPT_THROUGH_CANCEL.set(True)
    try:
        yield
    finally:
        _KEPT_THROUGH_CANCEL.reset(token)


def forget_printer(adapter: Any) -> None:
    """Remove the record of *adapter*'s machine: another print is starting
    on it.  Never raises."""
    if _hosted():
        return
    try:
        who = _machine_of(adapter)
    except Exception:  # noqa: BLE001 -- a printer Kiln cannot place keeps nothing to remove
        return
    if who is None:
        return
    with _NAMES_LOCK:
        for key in [key for key in _NAMES if key[0] == who[0]]:
            del _NAMES[key]
    _forget(who[0])


def cancelled(adapter: Any) -> None:
    """Kiln cancelled the print on *adapter*: its record goes, unless the
    cancel was made inside :func:`kept_through_cancel`, where the cancel is
    a stop Kiln saw (:func:`stopped`).  An adapter another one reports for
    keeps nothing of its own.  Never raises."""
    if getattr(adapter, "_kiln_outcome_delegated", False):
        return
    if _KEPT_THROUGH_CANCEL.get():
        stopped(adapter)
        return
    forget_printer(adapter)
