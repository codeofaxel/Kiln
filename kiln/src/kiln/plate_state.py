"""What is on the build plate, as far as Kiln can honestly say.

The printer cannot report whether a part is on the plate, and a travel or
a Z home can strike one without any error.  This module is the record
that answers it: written when Kiln starts a print and when it sees one
end (a part is on the plate), when a person says the plate is empty
(``plate_clear=True`` on ``home_axes`` or ``park_head``, or ``kiln plate
clear``), and by a LOOK through the machine's camera (:func:`look`,
:func:`mark_from_camera`).

**The camera is a source.**  A machine with a camera, its own or one
registered against it (``camera_snapshot_url``), can answer without
anyone walking to it.  Kiln fetches and screens the frame; the looking is
done by the agent or the person, recorded in ``source``.  A camera with
nobody to look through it leaves the record ``unknown``.

A look that says "something is there" is acted on at once (it can only
stop a motion) and overrides a ``clear`` record.  A look that says
"empty" is recorded as ``clear`` with the camera as its source.  The Z
home asks on its own call every time, whatever the record (see
:meth:`~kiln.printers.base.PrinterAdapter._plate_gate`).  Read by every
door that moves the head (:meth:`~kiln.printers.base.PrinterAdapter.home_axes`,
:meth:`~kiln.printers.base.PrinterAdapter.park_head`, the ``plate_status``
tool, ``kiln plate``, ``kiln doctor``), every door that starts a print
(:func:`start_refusal`) and every door that slices for one
(:func:`kiln.plugins.slicer_tools._apply_plate_placement`).

**The default is "unknown", and unknown refuses.**  A missing or
malformed file, a future schema, and a machine with no record all read
as ``unknown``, and the gates ask.

The record is per machine, keyed by :func:`kiln.registry.machine_fingerprint`
(serial, else address), so two printers never share a plate.  Nothing
here raises into a caller.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln.cli_command import kiln_command
from kiln.untrusted_zip import UntrustedZipFile

logger = logging.getLogger(__name__)

_STORE_NAME = "plate_state.json"
_SCHEMA_VERSION = 1

#: The three things the record can say.  ``unknown`` is what every reader
#: gets when nothing trustworthy is on file.
STATUSES = ("unknown", "occupied", "clear")

#: What wrote a record that came from a look, and who did the looking.
#: ``source`` carries ``camera:<judged_by>`` so a reader can tell a person
#: at the machine from an agent reading a frame, and weigh it accordingly.
CAMERA_SOURCE_PREFIX = "camera:"
#: Who may be recorded as having looked.  An unknown judge is refused
#: rather than written as an anonymous look.
CAMERA_JUDGES = ("agent", "human")
#: What eyes may say about a frame of the plate.  ``as_recorded``: only the
#: parts the record already names are on it.  ``cannot_tell``: the picture
#: does not show whether the plate is empty.  It changes no record; the next
#: start asks the person.
SEEN_CLEAR = "clear"
SEEN_OCCUPIED = "occupied"
SEEN_AS_RECORDED = "as_recorded"
SEEN_CANNOT_TELL = "cannot_tell"
SEEN_VERDICTS = (SEEN_CLEAR, SEEN_OCCUPIED, SEEN_AS_RECORDED, SEEN_CANNOT_TELL)

#: Why a picture could not tell, by the word an agent passes
#: (``look_at_plate(seen="cannot_tell", because=...)``), as the person who is
#: asked instead reads it.
CANNOT_TELL_WHY = {
    "dark": "the picture is too dark",
    "blurred": "the picture is blurred",
    "blocked": "something is in the way of the camera",
    "out_of_frame": "the whole bed is not in the picture",
    "other_printer": "the picture is not of this printer",
    "old": "the picture does not look like the bed as it is now",
    "no_eyes": "it cannot see pictures here",
    "unsure": "the picture does not show whether it is empty",
}

#: How long a recorded part has to have sat before a refusal says it has
#: most likely been taken off: a finished print is rarely left on a plate
#: for a day.  This changes the sentence a refusal speaks, never the gate --
#: an old record is weaker evidence, not a different record, and only a look
#: or a person's word clears it (:func:`offer_look`).
LIKELY_GONE_AFTER_HOURS = 24.0

#: A person's own word that the plate is empty, and how it reached Kiln.
#: ``human``: said where the assistant does not hold the pen -- at this
#: computer's terminal, or in a dialog the person's app drew.
#: ``human_relayed``: typed in a chat and passed on by the assistant
#: (``look_at_plate(person_says=...)``), kept with the words typed.  Both
#: read as clear; the record says which, so nobody mistakes one for the
#: other afterwards.
SAID_DIRECTLY = "human"
SAID_IN_CHAT = "human_relayed"
PERSON_SOURCES = (SAID_DIRECTLY, SAID_IN_CHAT)

#: What the person answered when their app asked them about the plate
#: directly, for the call being served: set by the tool-call wrapper, read
#: by ``look_at_plate``.  Empty when nobody could be asked.
WORD_CONFIRMED = "confirmed"
WORD_DECLINED = "declined"

#: How long a frame of the plate stays good as the picture a start rests
#: on.  A look taken for a print that starts minutes later is about this
#: plate; one from this morning is about a plate that may have changed.
LOOK_GOOD_FOR_SECONDS = 10 * 60.0
#: Judged frames are kept, on this computer only, so a person can see what
#: a "clear" rested on.  This many, newest first; older ones are removed.
KEPT_LOOKS = 50
_LOOKS_DIR = "plate_looks"
#: How long a start asked about again uses the picture already handed over
#: for it, and how long it goes by a camera that gave nothing.
SAME_LOOK_FOR_SECONDS = 5 * 60.0
BLIND_FOR_SECONDS = 2 * 60.0
#: A camera that gives the very same picture, byte for byte, this long after
#: the first time is showing an old one.
STUCK_CAMERA_AFTER_SECONDS = 60.0

#: The block the 3D stage draws an occupied plate from, and the shape the
#: placement verdict's ``occupancy`` carries (:mod:`kiln._pro_placement_bridge`).
OCCUPANCY_KIND = "kiln.plate_occupancy.v1"

#: The code every door that starts a print refuses with while the plate
#: still holds the last one (:func:`start_refusal`).
START_NOT_YET_CODE = "PLATE_OCCUPIED_START_NOT_YET"
#: A quiet-start file planned for a plate that is not this one any more:
#: something was printed, cleared or moved since the plan was made.
PLATE_CHANGED_CODE = "PLATE_CHANGED_SINCE_PLAN"
#: A recovery file Kiln made for the print still on the plate, started
#: without a person's yes to this print itself (a standing window, always
#: allow, a queued job): a part can lift off the bed as it cools, so the
#: person looks first.
RECOVERY_NEEDS_A_YES_CODE = "RECOVERY_NEEDS_A_YES"
#: A recovery file Kiln made, started while the plate record does not hold
#: the part it picks up again: seen or said empty, another print in its
#: place, or no record at all.  It never starts, on any yes: on an empty
#: plate it would print in the air, and a part there now is not the one it
#: was made for.
RECOVERY_PART_GONE_CODE = "RECOVERY_PART_NOT_ON_PLATE"
#: What a person is told when the plate holds a part and the file has no
#: quiet-start plan to open with.  The wrap says it when it refuses to write
#: a printer file (a file with the printer's own start would home Z onto the
#: part).  It names no tier: the plan can be missing because the caller's
#: tier does not include it, or because no tier would start this print (a
#: printer Kiln has not seen start quietly, a lift its travel cannot reach),
#: and the wrap cannot tell which.  The verdict's own start sentence, on the
#: same response, says which (``kiln.plugins.slicer_tools._attach_placement``).
PRINT_AROUND_SENTENCE = (
    "Kiln won't write a printer file while the plate still holds the last print: clear the plate and say so to "
    "print again."
)

#: What a sentence strips before it names the part on the plate.  The one
#: prettifier in public Kiln; its list matches kiln-pro's own, so the two
#: halves name the same part the same way.
_MODEL_EXTENSIONS = (".gcode.3mf", ".3mf", ".gcode", ".stl", ".obj", ".step")


def pretty_job_name(file_name: str | None) -> str:
    """``jar_v2.gcode.3mf`` -> ``jar v2``: what a sentence calls the part on the plate."""
    base = os.path.basename(str(file_name or ""))
    for ext in _MODEL_EXTENSIONS:
        if base.lower().endswith(ext):
            base = base[: -len(ext)]
            break
    return " ".join(base.replace("_", " ").replace("-", " ").split()) or "the last part"

#: A G-code body longer than this is not scanned for its height and
#: reports no height at all.
_MAX_SCAN_BYTES = 256 * 1024 * 1024
_SCAN_CHUNK = 4 * 1024 * 1024

#: A ``;Z:<height>`` layer comment in the body; the largest one is the
#: part's top.
_Z_COMMENT_RE = re.compile(rb";Z:(\d+(?:\.\d+)?)")
#: The height stated once, in the header block.
_MAX_Z_HEADER_RE = re.compile(r"^;\s*max_z_height:\s*(\d+(?:\.\d+)?)", re.MULTILINE)


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


def _kiln_dir() -> Path:
    """``~/.kiln`` (override with ``KILN_HOME``), created on demand."""
    d = Path(os.environ.get("KILN_HOME", "").strip() or (Path.home() / ".kiln"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _store_path() -> Path:
    return _kiln_dir() / _STORE_NAME


def _read_store() -> dict[str, Any]:
    """The record file, or an empty one.  Never raises.

    Empty is what makes every machine read as ``unknown``: a truncated,
    hand-edited or future-version file must not read as "clear" (see the
    module docstring), and an empty store is the reading that asks.
    """
    try:
        raw = _store_path().read_text(encoding="utf-8")
    except (OSError, ValueError):
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        logger.debug("plate-state store unreadable; every plate reads as unknown", exc_info=True)
        return {}
    if not isinstance(data, dict) or data.get("version") != _SCHEMA_VERSION:
        return {}
    if not isinstance(data.get("machines"), dict):
        return {}
    return data


def _write_store(data: dict[str, Any]) -> None:
    """Replace the record atomically.  Never raises into a caller.

    Each write gets a temp file of its own, exactly as the engagement store
    does: two writers at once must not move a half-written file into place,
    and a torn record here would read as ``unknown`` -- safe, but a person
    asked again for no reason.
    """
    data["version"] = _SCHEMA_VERSION
    data.setdefault("machines", {})
    tmp: str | None = None
    try:
        path = _store_path()
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
        with os.fdopen(fd, "w") as handle:
            handle.write(json.dumps(data, indent=2, sort_keys=True))
        os.replace(tmp, path)
        tmp = None
    except (OSError, ValueError, TypeError):
        logger.debug("plate-state store could not be written", exc_info=True)
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _seconds_since(stamp: str) -> float | None:
    """Seconds since an ISO *stamp*; ``None`` when it cannot be read."""
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.astimezone()
    return (datetime.now().astimezone() - when).total_seconds()


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlateJob:
    """The print that put a part on the plate, and its geometry when Kiln had it.

    ``footprint_mm`` is ``[x0, y0, x1, y1]`` in plate coordinates and
    ``max_z_mm`` the part's top, both ``None`` when Kiln could not derive
    them from the file -- a part of unknown size is still a part.
    """

    file: str
    footprint_mm: list[float] | None = None
    max_z_mm: float | None = None
    printer_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "footprint_mm": list(self.footprint_mm) if self.footprint_mm else None,
            "max_z_mm": self.max_z_mm,
            "printer_id": self.printer_id,
        }

    @classmethod
    def from_dict(cls, data: Any) -> PlateJob | None:
        if not isinstance(data, dict) or not isinstance(data.get("file"), str):
            return None
        footprint = data.get("footprint_mm")
        try:
            fp = [float(v) for v in footprint] if isinstance(footprint, list) and len(footprint) == 4 else None
        except (TypeError, ValueError):
            fp = None
        max_z = data.get("max_z_mm")
        try:
            mz = float(max_z) if max_z is not None else None
        except (TypeError, ValueError):
            mz = None
        pid = data.get("printer_id")
        return cls(file=data["file"], footprint_mm=fp, max_z_mm=mz, printer_id=pid if isinstance(pid, str) else None)


@dataclass(frozen=True)
class PlateState:
    """What the record says about one machine's plate."""

    machine: str
    status: str = "unknown"
    source: str = "no_record"
    since: str | None = None
    #: The print that put the LAST part there; ``jobs`` holds every part,
    #: first to last, when a second one was started the quiet way beside
    #: the first.  ``job`` is always ``jobs[-1]``.
    job: PlateJob | None = None
    note: str = ""
    details: dict[str, Any] = field(default_factory=dict)
    jobs: tuple[PlateJob, ...] = ()
    #: The frame a camera-sourced record was judged from, when one had
    #: just been handed over: ``{"frame": path, "frame_at": iso}``.  Empty
    #: for a record nobody looked at a picture for.
    look: dict[str, Any] = field(default_factory=dict)
    #: When a person last said this plate is NOT clear.  It stands until a
    #: person says it is, directly (:func:`_write_state`): no look, no flag
    #: on a call and no words passed on take it off, and nothing starts onto
    #: the plate meanwhile (:func:`not_clear_hold`).
    person_not_clear: str | None = None
    #: While that stands: when an assistant passed on the person's word that
    #: the plate is clear now.  The question about the next print confirms it.
    clear_passed_on: str | None = None

    def __post_init__(self) -> None:
        if not self.jobs and self.job is not None:
            object.__setattr__(self, "jobs", (self.job,))
        elif self.jobs and self.job is None:
            object.__setattr__(self, "job", self.jobs[-1])

    @property
    def occupied(self) -> bool:
        return self.status == "occupied"

    @property
    def tallest_mm(self) -> float | None:
        """The tallest recorded part, or ``None`` when no height is known."""
        heights = [j.max_z_mm for j in self.jobs if j.max_z_mm is not None]
        return max(heights) if heights else None

    @property
    def clear(self) -> bool:
        return self.status == "clear"

    @property
    def from_camera(self) -> bool:
        """True when a look through the machine's camera wrote this record."""
        return self.source.startswith(CAMERA_SOURCE_PREFIX)

    @property
    def looked_by(self) -> str | None:
        """Who did the looking (``agent`` / ``human``), or ``None`` if nobody did."""
        if not self.from_camera:
            return None
        return self.source[len(CAMERA_SOURCE_PREFIX):] or None

    def fresh_look(self) -> dict[str, Any] | None:
        """The look this record rests on, when it is one a start may rest
        on: the plate was SEEN clear, in a frame Kiln still holds, taken
        within :data:`LOOK_GOOD_FOR_SECONDS`.  ``None`` for anything less
        -- a clear nobody looked for, a look with no frame, an old one.  A
        picture not kept because the person asked for no record is a look
        too; its ``frame`` is ``None``."""
        if not (self.clear and self.from_camera):
            return None
        judged = self._judged_frame()
        return None if judged is None else {**judged, "judged_by": self.looked_by}

    def _judged_frame(self) -> dict[str, Any] | None:
        """``{"frame", "frame_at"}`` of the picture this record was judged
        from, while it is one a start may rest on; ``None`` otherwise."""
        frame, taken = self.look.get("frame"), self.look.get("frame_at")
        unkept = frame is None and self.look.get("not_kept") is True
        if not isinstance(taken, str) or not (unkept or (isinstance(frame, str) and frame and os.path.isfile(frame))):
            return None
        age = _seconds_since(taken)
        if age is None or age > LOOK_GOOD_FOR_SECONDS:
            return None
        return {"frame": None if unkept else frame, "frame_at": taken}

    def fresh_judgement(self) -> dict[str, Any] | None:
        """For an occupied record: the look it rests on, when eyes judged a
        frame Kiln still holds within :data:`LOOK_GOOD_FOR_SECONDS` --
        ``{"seen", "frame", "frame_at", "judged_by"}``, ``seen`` being
        :data:`SEEN_AS_RECORDED` or :data:`SEEN_OCCUPIED`.  ``None`` for
        anything less."""
        if not (self.occupied and self.from_camera):
            return None
        judged = self._judged_frame()
        if judged is None:
            return None
        seen = SEEN_AS_RECORDED if self.look.get("seen") == SEEN_AS_RECORDED and self.jobs else SEEN_OCCUPIED
        return {"seen": seen, **judged, "judged_by": self.looked_by}

    def parts_named(self) -> str:
        """``jar v2`` / ``jar v2 and coaster``: the parts on record, as a sentence names them."""
        names = [pretty_job_name(j.file) for j in self.jobs]
        if not names:
            return "a part"
        return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"

    def fresh_say_so(self) -> dict[str, Any] | None:
        """A person's own word that the plate is empty, given within
        :data:`LOOK_GOOD_FOR_SECONDS`; ``None`` otherwise.  What settles a
        plate the camera showed and eyes could not judge: the person at
        the machine outranks a picture, for as long as their word is
        about the plate as it is now."""
        if not (self.clear and self.source in PERSON_SOURCES and self.since):
            return None
        age = _seconds_since(self.since)
        if age is None or age > LOOK_GOOD_FOR_SECONDS:
            return None
        who = "person" if self.source == SAID_DIRECTLY else "person_via_assistant"
        return {"frame": None, "frame_at": self.since, "judged_by": who}

    def since_clock(self) -> str:
        """``18:12`` for today, ``Sep 15 18:12`` otherwise, the raw stamp when unparsable."""
        if not self.since:
            return "an unknown time"
        try:
            when = datetime.fromisoformat(self.since)
        except ValueError:
            return self.since
        if when.date() == datetime.now().astimezone().date():
            return when.strftime("%H:%M")
        return when.strftime("%b %d %H:%M")

    def not_clear_sentence(self) -> str:
        """Why nothing starts while a person's "not clear" stands."""
        return (
            f"The person did not say the bed is clear at {self.not_clear_clock()}, so nothing starts on it until they "
            "say it is."
        )

    @property
    def waits_for_their_answer(self) -> bool:
        """A word that the plate is clear, passed on within
        :data:`LOOK_GOOD_FOR_SECONDS`, over the person's own "not clear":
        theirs to confirm."""
        age = _seconds_since(self.clear_passed_on) if self.person_not_clear and self.clear_passed_on else None
        return age is not None and age <= LOOK_GOOD_FOR_SECONDS

    def not_clear_clock(self) -> str:
        """When a person last said this plate is not clear, as :meth:`since_clock` says a time."""
        return replace(self, since=self.person_not_clear).since_clock()

    def age_hours(self) -> float | None:
        """Hours since this record was written, or ``None`` when it cannot say."""
        if not self.since:
            return None
        try:
            when = datetime.fromisoformat(self.since)
        except ValueError:
            return None
        if when.tzinfo is None:
            when = when.astimezone()
        return max(0.0, (datetime.now().astimezone() - when).total_seconds() / 3600.0)

    def recorded_ago(self) -> str:
        """``3 days ago`` / ``5 hours ago`` / ``12 minutes ago``; ``""`` when unknown."""
        hours = self.age_hours()
        if hours is None:
            return ""
        if hours >= 48:
            return f"{int(hours // 24)} days ago"
        if hours >= 24:
            return "a day ago"
        if hours >= 2:
            return f"{int(hours)} hours ago"
        if hours >= 1:
            return "an hour ago"
        minutes = int(hours * 60)
        return f"{minutes} minutes ago" if minutes >= 2 else "a moment ago"

    @property
    def likely_gone(self) -> bool:
        """A recorded part old enough that it has most likely been taken off."""
        hours = self.age_hours()
        return self.occupied and hours is not None and hours >= LIKELY_GONE_AFTER_HOURS

    def describe(self) -> str:
        """One clause a refusal can quote: what is there, since when, how tall."""
        if self.status == "occupied":
            what = f"the plate still holds {self.job.file}" if self.job else "the plate still holds a part"
            if self.job and self.job.max_z_mm is not None:
                height = f"up to {self.job.max_z_mm:g} mm tall"
            else:
                height = "height unknown"
            return f"{what} since {self.since_clock()}, {height}"
        if self.status == "clear":
            if self.source == SAID_DIRECTLY:
                who = "a person said so"
            elif self.source == SAID_IN_CHAT:
                who = "a person said so, passed on by their assistant"
            elif self.from_camera:
                who = f"seen empty through the camera by {'a person' if self.looked_by == 'human' else 'an agent'}"
            else:
                who = self.source
            return f"the plate was cleared at {self.since_clock()} ({who})"
        return "Kiln has no record of what is on the plate"

    def holds_sentence(self) -> str:
        """``The last print, jar v2, is still on the plate (since 18:12, about 42 mm tall).``

        The one opening every refusal about an occupied plate shares.  The
        height clause is dropped, never printed as ``None``, when the record
        could not read the file's height.
        """
        if len(self.jobs) > 1:
            names = [pretty_job_name(j.file) for j in self.jobs]
            listed = ", ".join(names[:-1]) + f" and {names[-1]}"
            tallest = self.tallest_mm
            tall = f", the tallest about {tallest:g} mm" if tallest is not None else ""
            return f"The last prints, {listed}, are still on the plate (since {self.since_clock()}{tall})."
        job = self.job
        tall = f", about {job.max_z_mm:g} mm tall" if job is not None and job.max_z_mm is not None else ""
        name = pretty_job_name(job.file if job is not None else "")
        return f"The last print, {name}, is still on the plate (since {self.since_clock()}{tall})."

    def plate_changed_sentence(self) -> str:
        """Why a quiet-start file planned for another plate does not start."""
        return (
            f"{self.holds_sentence()} This file was planned for a different plate than the one Kiln has on "
            "record now, so it won't start it. Slice it again beside what is there, or clear the plate and say so."
        )

    def recovery_needs_a_yes_sentence(self, file_name: str | None, look: str = "") -> str:
        """Why a recovery of the print on the plate waits for the person."""
        shown = os.path.basename(str(file_name or "")) or "This file"
        job = pretty_job_name(self.job.file) if self.job is not None else "the print"
        return (
            f"{shown} picks {job} up again on the part still on the plate. Kiln starts it onto that "
            "part only when you say yes to this print itself, not through a standing window, always "
            "allow or a queued job: a part can lift off the bed as it cools. Check the part is still "
            f"stuck down, then start it again and say yes. {look}"
        ).strip()

    def recovery_part_gone_sentence(self, file_name: str | None, job: str) -> str:
        """Why a recovery whose part the plate record no longer holds never starts."""
        shown = os.path.basename(str(file_name or "")) or "This file"
        return (
            f"{shown} picks {job} up again on the part the print stopped on, and Kiln's record does not "
            f"have that part on the plate now: {self.describe()}. Kiln won't start it: on an empty plate "
            f"it would print in the air. Print {job} again from the start."
        )

    def start_refusal_sentence(self) -> str:
        """Why no print starts while the plate holds the last one."""
        return (
            f"{self.holds_sentence()} Kiln can't start a print onto an occupied plate yet — the "
            "printer's own start sequence drives the head across it — so it won't start this one. "
            "Clear the plate and say so."
        )

    def occupancy(self, bed_mm: Any = None) -> dict[str, Any] | None:
        """The :data:`OCCUPANCY_KIND` block from the record's own box, or ``None``
        when the plate is not occupied.

        Same shape the placement verdict carries, built from the record
        alone: one occupant -- the job's file, its footprint box and its
        height as recorded, each ``None`` when Kiln could not derive it from
        the file (a part of unknown size is still a part) -- no proposal,
        ``source: "record_box"``.  *bed_mm* is the plate's ``[x, y]`` when
        the caller knows it.
        """
        if not self.occupied:
            return None
        try:
            bed = [float(bed_mm[0]), float(bed_mm[1])] if bed_mm else None
        except (TypeError, ValueError, IndexError):
            bed = None
        occupied = [
            {
                "name": pretty_job_name(job.file),
                "rect_mm": list(job.footprint_mm) if job.footprint_mm else None,
                "top_mm": job.max_z_mm,
            }
            for job in self.jobs
        ] or [{"name": "a part", "rect_mm": None, "top_mm": None}]
        return {
            "kind": OCCUPANCY_KIND,
            "bed_mm": bed,
            "occupied": occupied,
            "proposed": None,
            "source": "record_box",
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "machine": self.machine,
            "status": self.status,
            "source": self.source,
            "since": self.since,
            "job": self.job.to_dict() if self.job else None,
            "jobs": [j.to_dict() for j in self.jobs],
            "fingerprint": fingerprint(self) if self.occupied else None,
            "note": self.note,
            "description": self.describe(),
            # How old the record is, in words.  A part recorded days ago is
            # weaker evidence than one recorded an hour ago, and a reader
            # should not have to do date arithmetic to notice.
            "recorded_ago": self.recorded_ago() or None,
            # Whether a look wrote this, and whose eyes.  A reader that
            # weighs a camera answer differently from a person at the
            # machine needs both, and neither is derivable from `source`
            # without knowing this module's spelling.
            "from_camera": self.from_camera,
            "looked_by": self.looked_by,
            # The picture a camera-sourced record was judged from, kept on
            # this computer; ``None`` when no picture stands behind it.
            "look": dict(self.look) or None,
            **({"person_said_not_clear": self.person_not_clear} if self.person_not_clear else {}),
        }

    @classmethod
    def from_dict(cls, machine: str, data: Any) -> PlateState:
        """A record row, or ``unknown`` for anything that is not a well-formed one."""
        if not isinstance(data, dict) or data.get("status") not in STATUSES:
            return cls(machine=machine)
        since = data.get("since")
        listed = data.get("jobs")
        jobs: list[PlateJob] = []
        if isinstance(listed, list):
            jobs = [j for j in (PlateJob.from_dict(entry) for entry in listed) if j is not None]
        if not jobs:
            job = PlateJob.from_dict(data.get("job"))
            jobs = [job] if job is not None else []
        return cls(
            machine=machine,
            status=str(data["status"]),
            source=str(data.get("source") or "unknown"),
            since=since if isinstance(since, str) else None,
            job=jobs[-1] if jobs else None,
            jobs=tuple(jobs),
            note=str(data.get("note") or ""),
            look=dict(data["look"]) if isinstance(data.get("look"), dict) else {},
            **{
                key: data[key] for key in ("person_not_clear", "clear_passed_on")
                if data["status"] == "occupied" and isinstance(data.get(key), str)
            },
        )


def machine_id(adapter: Any) -> str:
    """Durable identity for *adapter*'s machine, or ``""`` when it has none.

    The engagement record already answers this (serial, else address, and
    ``""`` for an adapter whose only identity is its object id -- a record
    that outlives the process cannot be keyed by that).  One answer, asked
    there.
    """
    try:
        from kiln.printers.engagement import machine_id as _engagement_machine_id

        return _engagement_machine_id(adapter)
    except Exception:  # noqa: BLE001
        return ""


def read(adapter: Any) -> PlateState:
    """The record for *adapter*'s machine; ``unknown`` when there is none."""
    machine = machine_id(adapter)
    if not machine:
        return PlateState(machine="", note="this printer reports neither a serial nor an address, so nothing can be recorded for it")
    try:
        return PlateState.from_dict(machine, _read_store().get("machines", {}).get(machine))
    except Exception:  # noqa: BLE001
        logger.debug("plate-state read failed", exc_info=True)
        return PlateState(machine=machine)


def not_clear_hold(adapter: Any, *, resume: bool = False, file_name: str | None = None) -> PlateState | None:
    """The plate, while a person's "it is not clear" holds this start;
    ``None`` otherwise.

    Whatever the start rests on -- a yes, a standing window, always allow, a
    queued job, a file planned beside the part, an assistant's look -- it
    waits for the person to say the plate is clear.  A *resume* of the job
    paused there goes on, and a recovery of the part on it keeps its own rule
    (:func:`start_hold`: only the person's yes to that recovery).  Reads the
    record only; an unreadable one holds nothing.  Never raises."""
    if resume:
        return None
    try:
        state = read(adapter)
        if not state.person_not_clear or (file_name and _recovery_of_this_plate(adapter, file_name)):
            return None
        return state
    except Exception:  # noqa: BLE001 -- an unreadable record holds nothing, as every other plate rule
        return None


def start_hold(
    adapter: Any, *, resume: bool = False, file_name: str | None = None, local_path: str | None = None,
) -> tuple[str, PlateState] | None:
    """Whether the plate as recorded stops a start: ``(code, state)``, or ``None``.

    The decision :func:`start_refusal` makes, without the look it hands a
    person: :data:`START_NOT_YET_CODE` when the plate holds a part, or
    :data:`PLATE_CHANGED_CODE` when the file was planned to start beside a
    plate that has changed since.  For a caller that asks again and again
    -- the queue, every few seconds while a job waits -- and must not take a
    camera frame each time.  Reads the record and the file's header only;
    never raises.

    A RECOVERY passes too: a resume file Kiln built from its own copy of
    the print still recorded on this plate, and nothing else on it
    (:func:`kiln.resume_provenance.recovery_on_plate`), started with the
    person's yes to this print itself
    (:func:`kiln.resume_provenance.yes_for_this_print`).  Started on any
    other yes it is held with :data:`RECOVERY_NEEDS_A_YES_CODE`.  Any other
    file, or a recovery of a different job, is held as before.

    A resume file Kiln made never starts onto a plate the record does not
    say is occupied: held with :data:`RECOVERY_PART_GONE_CODE`, whoever says
    yes.  So a look at the plate, or any other write of the record, can
    only hold a recovery or drop it; only the person's yes, with its part on
    record, starts one.
    """
    if resume:
        return None
    try:
        state = read(adapter)
    except Exception:  # noqa: BLE001 -- an unreadable record reads as unknown, which passes
        return None
    if not state.occupied:
        if file_name and _resume_kiln_made(adapter, file_name) is not None:
            return RECOVERY_PART_GONE_CODE, state
        return None
    if not_clear_hold(adapter, file_name=file_name) is not None:
        return START_NOT_YET_CODE, state
    contract = quiet_start_contract_for(file_name, local_path=local_path)
    if contract is not None:
        planned_plate = str(contract.get("planned_for_plate") or "")
        planned_machine = str(contract.get("planned_for_machine") or "")
        if planned_plate == fingerprint(state) and planned_machine and planned_machine == _machine_contract_id(adapter):
            return None
        return PLATE_CHANGED_CODE, state
    if file_name and _recovery_of_this_plate(adapter, file_name):
        from kiln.resume_provenance import yes_for_this_print

        if yes_for_this_print(file_name, getattr(adapter, "_kiln_registered_name", None) or None):
            return None
        return RECOVERY_NEEDS_A_YES_CODE, state
    return START_NOT_YET_CODE, state


def _recovery_of_this_plate(adapter: Any, file_name: str) -> bool:
    """Whether *file_name* is a recovery Kiln made for the print still on
    this plate (:func:`kiln.resume_provenance.recovery_on_plate`)."""
    try:
        from kiln.resume_provenance import recovery_on_plate

        return recovery_on_plate(file_name, adapter=adapter) is not None
    except Exception:  # noqa: BLE001 -- unreadable is not a recovery
        return False


def _resume_kiln_made(adapter: Any, file_name: str) -> Any:
    """The record of a resume file Kiln made on this machine, when
    *file_name* is one (:func:`kiln.resume_provenance.made_here`), else
    ``None``."""
    try:
        from kiln.resume_provenance import made_here

        return made_here(file_name, adapter=adapter)
    except Exception:  # noqa: BLE001 -- unreadable is not a resume file
        return None


def start_refusal(
    adapter: Any, *, resume: bool = False, file_name: str | None = None, local_path: str | None = None,
) -> dict[str, Any] | None:
    """The one gate every door that starts a print calls, before the start.

    ``None`` when the plate is clear or unrecorded; otherwise the refusal
    every start door returns, in the standard error envelope
    (``{"success": False, "error": {"code", "message", "retryable"}}`` --
    the same shape :func:`kiln.server._error_dict` builds -- with the
    record and its occupancy block beside it, and a look at the plate:
    how old the record is and, where the machine has a camera, a frame
    saved to ``snapshot_path`` for eyes to judge; see :func:`offer_look`).
    The reason is physical: the file a print starts from carries the
    maker's own start sequence, which drives the head across the plate at
    a few millimeters, so a part left there is hit before the first layer.  A *resume* is that same job,
    still on the plate where it paused, and passes.

    A QUIET-START file passes too, when its contract names this plate as
    it stands now: *file_name* (the printer-side name, joined to Kiln's
    own copy through the slice ledger) or *local_path* (the file itself)
    is read for Kiln's quiet-start header, and a header whose plate
    fingerprint and machine match the record hands the decision to the
    live judge every start passes through
    (:func:`kiln.printers.print_gate.evaluate_quiet_start`), which asks
    the printer itself.  A header for a plate that has changed since the
    plan refuses with :data:`PLATE_CHANGED_CODE`.  Never raises.
    """
    held = start_hold(adapter, resume=resume, file_name=file_name, local_path=local_path)
    if held is None:
        return None
    code, state = held
    if code == RECOVERY_NEEDS_A_YES_CODE:
        # The part is meant to be there; whether it is still stuck down is
        # what the person checks, from the picture, before saying yes.
        found = recovery_look(file_name or "", adapter=adapter)
        if found is None:
            found = RecoveryLook(job=state.parts_named(), offer=offer_look(adapter, state))
        return {
            "success": False,
            "error": {
                "code": RECOVERY_NEEDS_A_YES_CODE,
                "message": state.recovery_needs_a_yes_sentence(file_name, found.for_the_agent()),
                "retryable": False,
            },
            "plate": state.to_dict(),
            "occupancy": state.occupancy(None),
            **found.fields(),
        }
    if code == RECOVERY_PART_GONE_CODE:
        # Nothing to look at: no answer about this plate starts the file.
        made = _resume_kiln_made(adapter, file_name or "")
        job = pretty_job_name(made.job) if made is not None else "the print"
        return {
            "success": False,
            "error": {
                "code": RECOVERY_PART_GONE_CODE,
                "message": state.recovery_part_gone_sentence(file_name, job),
                "retryable": False,
            },
            "plate": state.to_dict(),
        }
    if code == PLATE_CHANGED_CODE:
        # Planned beside a part and the plate has changed since: the remedy
        # is the plan's, not a look.
        return {
            "success": False,
            "error": {"code": PLATE_CHANGED_CODE, "message": state.plate_changed_sentence(), "retryable": False},
            "plate": state.to_dict(),
            "occupancy": state.occupancy(None),
        }
    # The record says a part is there; it does not say the part is STILL
    # there.  So the refusal hands over a look, where the machine has a
    # camera, and says how old the record is -- rather than asking a person
    # to vouch for a plate Kiln could have looked at.
    offer = offer_look(adapter, state)
    return {
        "success": False,
        "error": {
            "code": START_NOT_YET_CODE,
            "message": f"{state.start_refusal_sentence()} {offer.sentence}",
            "retryable": False,
        },
        "plate": state.to_dict(),
        "occupancy": state.occupancy(None),
        **offer.fields(),
    }


def fingerprint(state: PlateState) -> str:
    """What the record says is on this plate, as one short hash: the
    machine and every part's file, footprint and top.  A quiet-start file
    carries the fingerprint of the plate it was planned for, and starts
    only while the record still reads the same.  ``since`` is left out on
    purpose: a print seen ending re-stamps the moment, not the parts.
    """
    import hashlib

    parts: list[str] = [state.machine]
    for job in state.jobs:
        rect = ",".join(f"{v:.1f}" for v in job.footprint_mm) if job.footprint_mm else "-"
        top = f"{job.max_z_mm:.1f}" if job.max_z_mm is not None else "-"
        parts.append(f"{os.path.basename(job.file)}|{rect}|{top}")
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:16]


def question_ref(state: PlateState) -> str:
    """Which record a question about the bed was asked about, as one short
    code: the parts on it and the moment it was written.  An answer given
    about one record never stands for another: a print started since, or a
    look that saw a part there, writes a new record with its own code."""
    import hashlib

    return hashlib.sha256(f"{fingerprint(state)}|{state.status}|{state.since or ''}".encode()).hexdigest()[:16]


def question_for_away(adapter: Any) -> dict[str, Any] | None:
    """What a person away from this computer is asked about the bed before a
    print starts on it; ``None`` when no part is on record there.

    ``ref`` names the record their answer is about (:func:`question_ref`) and
    ``age_s`` how long ago it was written, left out when that cannot be read.
    Names no file and no machine.  Reads the record only; never raises."""
    try:
        state = read(adapter)
        if not state.occupied:
            return None
        asked: dict[str, Any] = {"ref": question_ref(state)}
        age = _seconds_since(state.since) if state.since else None
        if age is not None and age >= 0:
            asked["age_s"] = int(age)
        return asked
    except Exception:  # noqa: BLE001 -- an unreadable record asks nothing; the start gate still holds
        logger.debug("no bed question for a person away", exc_info=True)
        return None


def take_answer_from_away(adapter: Any, ref: str, *, note: str = "") -> bool:
    """Record a person's own answer that the bed is empty, given away from
    this computer to the question *ref* names (:func:`question_for_away`).

    Taken only while the record is still the one they were asked about, and
    then as said directly: it also takes back their own "not clear".  ``False``,
    with nothing written, for a record written since, a plate with no part on
    record, or no *ref*."""
    state = read(adapter)
    if not ref or not state.occupied or question_ref(state) != ref:
        return False
    mark_clear(adapter, SAID_DIRECTLY, note=note, confirmed=True)
    return read(adapter).clear


def _machine_contract_id(adapter: Any) -> str:
    """The identity a quiet-start file is bound to -- the same one the
    same-bed retry binds to, so one gate reads both."""
    try:
        from kiln.printers.print_gate import same_bed_machine_id

        return same_bed_machine_id(adapter)
    except Exception:  # noqa: BLE001
        return ""


def quiet_start_contract_for(file_name: str | None, *, local_path: str | None = None) -> dict[str, str] | None:
    """Kiln's quiet-start header from the file behind *file_name*, or ``None``.

    *local_path* wins when given; else the slice ledger joins the
    printer-side name to the wrap Kiln wrote, and a bare path that exists
    is read as itself.  Never raises.
    """
    try:
        from kiln.printers.print_gate import read_quiet_start_contract

        for candidate in _local_candidates(file_name, local_path):
            contract = read_quiet_start_contract(candidate)
            if contract is not None:
                return contract
    except Exception:  # noqa: BLE001 -- an unreadable file carries no contract
        logger.debug("quiet-start contract lookup failed", exc_info=True)
    return None


def _local_candidates(file_name: str | None, local_path: str | None) -> list[str]:
    out: list[str] = []
    if isinstance(local_path, str) and local_path and os.path.isfile(local_path):
        out.append(local_path)
    if isinstance(file_name, str) and file_name:
        if os.path.isfile(file_name):
            out.append(file_name)
        try:
            from kiln.monitor_twin import sliced_entry_for

            entry = sliced_entry_for(file_name)
            for key in ("wrapped", "output"):
                path = entry.get(key) if isinstance(entry, dict) else None
                if isinstance(path, str) and os.path.isfile(path):
                    out.append(path)
        except Exception:  # noqa: BLE001
            logger.debug("slice ledger lookup failed", exc_info=True)
    return out


def quiet_start_flags(contract: dict[str, str]) -> dict[str, bool]:
    """The start-command switches the contract says are off, as the kwargs
    every start door hands the adapter."""
    names = [n.strip() for n in str(contract.get("switched_off") or "").split(",") if n.strip()]
    return {name: False for name in names}


def plate_occupancy(adapter: Any) -> PlateState:
    """The one door every motion gate calls.

    Today it is the record and nothing else.  Kept as its own name so the
    gates in ``home_axes`` / ``park_head`` / the doors never grow a second
    way of asking, and so anything that later enriches the answer (a
    device record learned from the printer's own prints) lands here once.
    """
    return read(adapter)


def _write_state(
    adapter: Any, *, status: str, source: str, job: PlateJob | None, note: str,
    jobs: tuple[PlateJob, ...] | list[PlateJob] | None = None,
    look: dict[str, Any] | None = None, replaces: bool = False, person_not_clear: str | None = None,
    clear_passed_on: str | None = None, confirmed: bool = False,
) -> None:
    """Write this machine's plate row.  *replaces*: the parts written are a
    new print in place of every part on record, whatever their names.
    *person_not_clear*: when a person said the plate is not clear.  One on
    record is carried along by every write, and no write takes the plate off
    ``occupied`` over it unless the person answered themselves: *confirmed*,
    or :data:`WORD_CONFIRMED` for the call being served."""
    machine = machine_id(adapter)
    if not machine:
        return
    all_jobs = list(jobs) if jobs else ([job] if job is not None else [])
    try:
        store = _read_store() or {"machines": {}}
        before = PlateState.from_dict(machine, store.get("machines", {}).get(machine))
        if before.person_not_clear and status != "occupied" and not (confirmed or plate_word_answer() == WORD_CONFIRMED):
            logger.info("the plate stays as it was: a person said it is not clear, and only they can say it is")
            return
        row: dict[str, Any] = {
            "status": status,
            "source": source,
            "since": _now_iso(),
            "job": all_jobs[-1].to_dict() if all_jobs else None,
            "jobs": [j.to_dict() for j in all_jobs],
            "note": note,
        }
        if look:
            row["look"] = look
        if status == "occupied" and (told := person_not_clear or before.person_not_clear):
            row["person_not_clear"] = told
            if clear_passed_on:
                row["clear_passed_on"] = clear_passed_on
        store.setdefault("machines", {})[machine] = row
        # Any record written is about the plate as it is now; a frame
        # handed over before it belongs to no later look.
        frames = store.get("frames")
        if isinstance(frames, dict):
            frames.pop(machine, None)
        _write_store(store)
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks the motion it describes
        logger.debug("plate-state write failed", exc_info=True)
        return
    # A part the record no longer holds takes every recovery of it along:
    # the file stays Kiln's, and never picks that part up again.
    staying = {j.file for j in all_jobs} if status == "occupied" and not replaces else set()
    gone = [j.file for j in before.jobs if j.file not in staying] if before.occupied else []
    if gone:
        try:
            from kiln.resume_provenance import drop_recoveries

            drop_recoveries(adapter, gone)
        except Exception:  # noqa: BLE001 -- a recovery not dropped is still held: its part is off the record
            logger.debug("recoveries of parts off the plate not dropped", exc_info=True)


def forget_file(file_names: set[str] | list[str]) -> int:
    """Keep only that something is on the plate: every record naming one of
    *file_names* (base names) loses the name and keeps the part's size, so
    the next start still knows the plate is not clear.  For a print the
    person asked not to keep, once it ends (:mod:`kiln.print_keeping`).
    Returns how many parts were unnamed.  Never raises."""
    names = {os.path.basename(str(n)) for n in file_names if n}
    if not names:
        return 0
    try:
        store = _read_store()
        machines = store.get("machines") if isinstance(store.get("machines"), dict) else {}
        unnamed = 0
        for machine, row in machines.items():
            if not isinstance(row, dict):
                continue
            for job in [row.get("job"), *(row.get("jobs") or [])]:
                if isinstance(job, dict) and os.path.basename(str(job.get("file") or "")) in names:
                    job["file"] = ""
                    unnamed += 1
                    # A part the record cannot name is no recovery's part.
                    from kiln.resume_provenance import drop_recoveries

                    drop_recoveries(None, names, machine=machine)
            if isinstance(row.get("note"), str) and any(n in row["note"] for n in names):
                row["note"] = ""
        if unnamed:
            # The plate's pictures while it held the part are pictures of it.
            for machine, row in machines.items():
                if not isinstance(row, dict) or not any(
                    isinstance(j, dict) and j.get("file") == "" for j in [row.get("job"), *(row.get("jobs") or [])]
                ):
                    continue
                from kiln.print_keeping import PLATE_PICTURE_PREFIX, picture_roots, remove_kilns_own

                look = row.get("look")
                if isinstance(look, dict) and isinstance(look.get("frame"), str):
                    remove_kilns_own(look["frame"], (str(_kiln_dir() / _LOOKS_DIR),))
                    row["look"] = {k: v for k, v in look.items() if k not in ("frame", "frame_at")}
                handed = (store.get("frames") or {}).pop(machine, None) if isinstance(store.get("frames"), dict) else None
                if isinstance(handed, dict) and isinstance(handed.get("path"), str):
                    remove_kilns_own(handed["path"], picture_roots(), prefix=PLATE_PICTURE_PREFIX)
            _write_store(store)
        return unnamed
    except Exception:  # noqa: BLE001
        logger.debug("plate record not unnamed", exc_info=True)
        return 0


def mark_occupied(
    adapter: Any, job: PlateJob | dict[str, Any] | None, *, source: str = "kiln_started_print", note: str = "",
    keep_previous: bool = False,
) -> None:
    """The plate holds a part.

    *job* may be ``None`` when the caller knows only that something is there
    (a print seen ending that Kiln did not start); then the jobs already on
    record, if any, are kept -- the parts have not changed, only the moment.
    *keep_previous* is a print started the quiet way BESIDE what was there:
    the earlier parts stay on record and this one joins them.
    """
    try:
        if isinstance(job, dict):
            job = PlateJob.from_dict(job)
        previous = read(adapter)
        replaces = job is not None and not (keep_previous and previous.occupied)
        if job is None:
            jobs = list(previous.jobs) if previous.occupied else []
        elif not replaces:
            jobs = [*previous.jobs, job]
        else:
            jobs = [job]
        _write_state(
            adapter, status="occupied", source=source, job=jobs[-1] if jobs else None, jobs=jobs, note=note,
            replaces=replaces,
        )
    except Exception:  # noqa: BLE001
        logger.debug("mark_occupied failed", exc_info=True)


_plate_word_answer: ContextVar[str] = ContextVar("kiln_plate_word_answer", default="")


def note_plate_word_answer(answer: str) -> None:
    """Record, for the call being served, what the person answered when
    their app asked them about the plate; ``""`` forgets it."""
    _plate_word_answer.set(str(answer or ""))


def plate_word_answer() -> str:
    """:data:`WORD_CONFIRMED`, :data:`WORD_DECLINED`, or ``""`` when nobody
    could be asked on this call."""
    return _plate_word_answer.get()


#: Words that turn "clear" into something else.  A person who is not sure
#: has not said the plate is empty -- and neither has one who says they
#: WILL empty it ("I'll clear it later", "once it's clear") or asks for it
#: to be emptied ("clear the bed for me"): "clear" and "empty" are verbs
#: too, and only the statement that it IS so counts.
_NOT_A_CLEAR = re.compile(
    r"\?|\b(not|isn'?t|ain'?t|wasn'?t|never|unsure|maybe|probably|think|guess|should|might|almost|"
    r"don'?t|doesn'?t|can'?t|cannot|if|"
    r"will|won'?t|(i|we|it|that|you)'?ll|gonna|later|tomorrow|soon|once|when|until|unless|before|after|"
    r"need|needs|must|please|let|wait|(can|could|would) (you|u|we|i)|"
    r"(to|and|then) (clear|empty)|(clear|empty) (the|my|it|off|out|this|that))\b"
)
_A_CLEAR = re.compile(r"\b(clear|cleared|empty|emptied|nothing on)\b")
#: The longest message read as a person's word about a plate.
_LONGEST_WORD = 200
#: The marks a phone or a word processor types for an apostrophe.
_APOSTROPHES = str.maketrans(dict.fromkeys("\u2018\u2019\u02bc\u2032\u00b4`", "'"))


def _typed(words: str | None) -> str:
    """A person's words as every reader here reads them: lower case, single
    spaces, and one apostrophe, so "isn\u2019t" says what "isn't" says."""
    return " ".join(str(words or "").lower().translate(_APOSTROPHES).split())


def says_plate_is_clear(words: str | None) -> bool:
    """Whether a person's typed words say, flatly, that the plate is empty.

    Read narrowly on purpose: "bed clear", "printbed clear", "the plate is
    empty", "nothing on it".  A question, a hedge ("should be clear", "I
    think so") or a negation is not a statement that it is empty, and
    neither is a bare "yes" -- the words have to carry it themselves,
    because they are what is kept on the record.
    """
    text = _typed(words)
    if not text or len(text) > _LONGEST_WORD:
        return False
    return bool(_A_CLEAR.search(text)) and not _NOT_A_CLEAR.search(text)


#: "I took it off", piece by piece.  The print or the part, as the one that
#: was printed: never a support, the plate itself, or one of several.
_THE = r"(?:(?:the|that|this|my) )?(?:last |finished |old )?"
_PART = rf"{_THE}(?:print|part)"
_PRINT = rf"(?:it|{_PART})"
#: The bed or the printer it came off, and no other place.
_BED = r"(?:the |my |its )?(?:(?:(?:print|printer|build|heat|heated|hot) ?)?(?:bed|plate|platform)|printer|machine)"
_WE = r"(?:(?:i|we)(?:'?ve| have)? )?(?:just |already |now |finally )?"
_BEEN = r"(?:(?: is| was)|(?: has|'?s)(?: just| already| now)? been)(?: just| already| now)?"
_TAKEN_OFF = (
    # "took it off", "popped the part off the plate", "took off the print"
    rf"(?:{_WE}(?:took|taken|popped|peeled|lifted|pried|picked|grabbed|got) (?:{_PRINT}|{_THE}model)(?: up)? off"
    rf"(?: (?:of |from )?{_BED})?|{_WE}(?:took|taken) off {_PART}(?: from {_BED})?"
    # "pulled the part off", "pulled it off the bed"
    rf"|{_WE}pulled (?:{_PART} off(?: {_BED})?|it off {_BED})"
    # "took it out of the printer"
    rf"|{_WE}(?:took|taken|pulled|lifted|grabbed|got) {_PRINT} out of {_BED}"
    # "removed it", "removed the print from the bed"
    rf"|{_WE}removed {_PRINT}(?: (?:from|off) {_BED})?"
    # "it's off the printer"
    rf"|(?:{_PRINT}|{_THE}model)(?:'?s| is)(?: already| now)? (?:off|out)(?: of)? {_BED}"
    # "print removed", "it's been removed from the bed", "the print was taken off"
    rf"|(?:{_PART}|{_PRINT}(?:{_BEEN}|'?s)) removed(?: (?:from|off) {_BED})?"
    rf"|(?:{_PART}|{_PRINT}{_BEEN}) taken off(?: {_BED})?"
    r")(?: already| just now| now)?"
)
#: What may stand beside it and changes nothing: a yes, a thanks, how the
#: print came out, a go-ahead.  "another print it looks good" has one reading:
#: another, print it, looks good.
_ITS_OWN = r"(?! it (?:looks|came out|turned out))"
_BESIDE_IT = (
    r"(?:yes|yep|yeah|yup|ok|okay|alright|sure|(?:all )?done|i did|hey|hi|btw|by the way|thanks|thank you"
    r"|(?:i )?(?:just )?(?:grabbed|got) it"
    r"|(?:it )?(?:looks|came out|turned out) (?:really |so )?(?:good|great|nice|perfect|fine|clean|amazing|awesome)"
    rf"|all (?:good|set)|(?:good|ready)(?: to go| for the next(?: one| print{_ITS_OWN})?)?|go(?: ahead)?"
    rf"|(?:you can )?(?:start|print|run|do) (?:it|another(?: one| print{_ITS_OWN})?|one more|the next(?: one| print| part)))"
)
_BETWEEN = r"(?:[\s.,;:!()\"\u201c\u201d\u2013\u2014-]|\b(?:and|then|so)\b)"
_SAYS_TAKEN_OFF = re.compile(
    rf"\A{_BETWEEN}*(?:(?:no|nope|nah){_BETWEEN}+)?(?:{_BESIDE_IT}{_BETWEEN}+)*{_TAKEN_OFF}"
    rf"(?:{_BETWEEN}+(?:{_BESIDE_IT}|{_TAKEN_OFF}))*{_BETWEEN}*"
)


def says_print_was_taken_off(words: str | None) -> bool:
    """Whether a person's typed words say, flatly, that they took the print
    off the plate: "I took it off", "removed the print", "it's off the
    printer".

    Read whole: the message says the print is already off the bed or the
    printer, and holds nothing else but what changes nothing beside it (a
    yes, a thanks, a go-ahead).  Anything more and it says nothing here: a
    support, the plate or a spool, "it came off", one of several, a time
    gone by, and all that :func:`says_plate_is_clear` takes for a question,
    a hedge, a request or a plan.  Whether the bed is empty then is settled
    with the record (:func:`their_words_on`).
    """
    text = _typed(words)
    if len(text) > _LONGEST_WORD or _NOT_A_CLEAR.search(text):
        return False
    return _SAYS_TAKEN_OFF.fullmatch(text) is not None


#: Words that say, flatly, that the plate is NOT empty.
_SAYS_NOT_CLEAR = re.compile(
    r"\b(not|isn'?t|ain'?t|aren'?t) (yet |quite |really |all )?(clear|cleared|empty)\b"
    r"|\b(still|something|part|parts|print|piece) (is |are |'?s )?(still )?(on|there|stuck)\b"
)


def says_plate_is_not_clear(words: str | None) -> bool:
    """Whether a person's typed words say the plate is NOT empty: "not
    clear", "the last part is still on it".  A question says nothing."""
    text = _typed(words)
    return bool(text) and len(text) <= _LONGEST_WORD and "?" not in text and bool(_SAYS_NOT_CLEAR.search(text))


#: What a person's typed words say about a plate, read with its record
#: (:func:`their_words_on`).
SAYS_CLEAR = "clear"
#: A print was taken off, and the record cannot say that was all.
SAYS_TAKEN_OFF = "taken_off"
#: A print was taken off, and a job is in progress there: it is another print.
SAYS_TAKEN_OFF_MID_PRINT = "taken_off_mid_print"
#: A print was taken off, and the printer did not say whether a job is on it.
SAYS_TAKEN_OFF_UNCHECKED = "taken_off_unchecked"
#: How long a printer is given to say whether a job is in progress on it.
PRINTING_ANSWER_WAIT_S = 3.0


def their_words_on(adapter: Any, words: str | None) -> str:
    """What a person's typed words say about *adapter*'s plate: the one
    reading every door that takes them goes by.

    :data:`SAYS_CLEAR` when they say it is empty (:func:`says_plate_is_clear`),
    whatever the printer says.  Words that say the print was taken off
    (:func:`says_print_was_taken_off`) are that only over a record that
    holds exactly one part, on a printer that says it is at rest: the record
    holds a print from its start.  With a job in progress they mean another
    print (:data:`SAYS_TAKEN_OFF_MID_PRINT`).  With several parts on record,
    or none (:data:`SAYS_TAKEN_OFF`), or a printer that does not say
    (:data:`SAYS_TAKEN_OFF_UNCHECKED`), the person is asked.  ``""`` when
    they say neither.  Writes nothing."""
    if says_plate_is_clear(words):
        return SAYS_CLEAR
    if not says_print_was_taken_off(words):
        return ""
    # Asked before the record is read: a status read is what notes a print
    # that has ended.
    at_rest = _says_it_is_at_rest(adapter)
    if at_rest is False:
        return SAYS_TAKEN_OFF_MID_PRINT
    state = read(adapter)
    if not state.occupied or len(state.jobs) != 1:
        return SAYS_TAKEN_OFF
    return SAYS_CLEAR if at_rest else SAYS_TAKEN_OFF_UNCHECKED


def _says_it_is_at_rest(adapter: Any) -> bool | None:
    """Whether the printer says, within :data:`PRINTING_ANSWER_WAIT_S`, that
    no job is on it (:func:`kiln.printers.base.reading_is_at_rest`).
    ``False`` when it says one is, paused or not; ``None`` for no answer, or
    one that says neither.  Kiln's own read.  Never raises."""
    said: list[bool] = []

    def _ask() -> None:
        with contextlib.suppress(Exception):
            from kiln.printers.base import BUSY_STATES, confirmed_state_of, reading_is_at_rest
            from kiln.printers.engagement import internal_read

            with internal_read():
                reading = adapter.get_state()
            if reading_is_at_rest(reading):
                said.append(True)
            elif confirmed_state_of(reading) in BUSY_STATES:
                said.append(False)

    asking = threading.Thread(target=_ask, name="kiln-plate-at-rest", daemon=True)
    asking.start()
    asking.join(PRINTING_ANSWER_WAIT_S)
    return said[0] if said else None


def mark_person_says_not_clear(adapter: Any, *, note: str = "") -> None:
    """A person says the plate is not empty, or was asked and did not say it
    is.  The parts on record stay on it.  Nothing starts onto it after this
    (:func:`not_clear_hold`) and no look settles it (:func:`why_not_taken`):
    only a person's word does."""
    previous = read(adapter)
    jobs = list(previous.jobs) if previous.occupied else []
    _write_state(
        adapter, status="occupied", source=SAID_DIRECTLY, job=jobs[-1] if jobs else None, jobs=jobs, note=note,
        person_not_clear=_now_iso(),
    )


def mark_clear_passed_on(adapter: Any, *, note: str = "") -> None:
    """An assistant passes on that the person now says the plate is clear,
    over their own "not clear".  That word stands; the next question about a
    print here asks them (:data:`LOOK_CONFIRM`), and nothing starts unasked."""
    previous = read(adapter)
    jobs = list(previous.jobs)
    _write_state(
        adapter, status="occupied", source=previous.source, job=jobs[-1] if jobs else None, jobs=jobs, note=note,
        clear_passed_on=_now_iso(),
    )


#: Who said, on a call, that the plate is empty (:func:`say_clear`).
SAID_BY_PERSON = "person"
PASSED_ON = "passed_on"
ASSISTANT_ONLY = "assistant"
_ASSISTANT_SAID = "assistant_said_clear"


def say_clear(adapter: Any, *, words: str | None = None, note: str = "") -> str:
    """Record a "the plate is empty" given on a call, as who gave it.

    The person's own word when they gave it on this call
    (:data:`WORD_CONFIRMED`: a terminal they are at, a dialog they
    answered): recorded as said directly.  The person's answer to a question
    the assistant put to them, passed on as *words*: recorded as passed on
    (:data:`SAID_IN_CHAT`).  A flag the assistant set with no words of the
    person's: kept as the assistant's say-so beside the record, which it does
    not change, so it stands in for no look and no answer.  Returns
    :data:`SAID_BY_PERSON`, :data:`PASSED_ON` or :data:`ASSISTANT_ONLY`."""
    if plate_word_answer() == WORD_CONFIRMED:
        mark_clear(adapter, SAID_DIRECTLY, note=note)
        return SAID_BY_PERSON
    if words:
        mark_clear(adapter, SAID_IN_CHAT, note=f'{note}; the person answered: "{words}"' if note else str(words))
        return PASSED_ON
    machine = machine_id(adapter)
    if machine:
        try:
            store = _read_store() or {"machines": {}}
            store.setdefault(_ASSISTANT_SAID, {})[machine] = {"at": _now_iso(), "note": note}
            _write_store(store)
        except Exception:  # noqa: BLE001 -- bookkeeping never breaks the motion it describes
            logger.debug("an assistant's say-so was not kept", exc_info=True)
    return ASSISTANT_ONLY


def only_the_person_can(adapter: Any) -> str:
    """Why this call's claim that the plate is clear is not taken: a person
    said it is not, and this call does not carry their own answer.  ``""``
    when nothing stands in the way."""
    state = read(adapter)
    if not state.person_not_clear or plate_word_answer() == WORD_CONFIRMED:
        return ""
    return f"The person did not say the bed is clear at {state.not_clear_clock()}, so only they can say it is: {THEY_SAY_SO}."


def mark_clear(adapter: Any, source: str, *, note: str = "", confirmed: bool = False) -> None:
    """A person says the plate is empty.  It stays clear until the next print starts.

    After a person said it is NOT clear, this is taken only with their own
    answer (*confirmed*, or :data:`WORD_CONFIRMED`: a dialog they answered, a
    terminal they are at).  A claim that they said so is not that.

    The record answers the row question for home X and park.  It never
    answers for a Z home that presses the nozzle onto the plate: that
    motion reads ``plate_clear`` on its own call, every time (see
    :meth:`~kiln.printers.base.PrinterAdapter._plate_gate`).
    """
    _write_state(adapter, status="clear", source=source, job=None, note=note, confirmed=confirmed)


# ---------------------------------------------------------------------------
# The look: what the machine's camera can settle
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlateLook:
    """What Kiln can offer of a look at one machine's plate, right now.

    ``available`` is whether a frame was obtained and is worth looking at.
    ``camera`` is where it came from (``user_supplied`` for a camera the
    person registered against this printer, ``printer`` for the machine's
    own, ``None`` for a machine with neither).  ``image_b64`` is the frame
    for eyes that can see it; ``why`` says, in one sentence, what stopped a
    look when one could not be offered.  Kiln judges nothing here.
    """

    available: bool
    camera: str | None = None
    image_b64: str | None = None
    media_type: str | None = None
    why: str = ""
    #: When Kiln asked the camera for this picture.
    taken_at: str = ""

    @property
    def possible(self) -> bool:
        """Whether this machine could answer the question if someone looked."""
        return self.camera is not None

    def to_dict(self) -> dict[str, Any]:
        # The frame is deliberately NOT in here: this dict rides answers and
        # logs, and a base64 JPEG in either is noise at best.  A caller that
        # wants the frame takes `image_b64` off the object.
        return {
            "available": self.available,
            "possible": self.possible,
            "camera": self.camera,
            "media_type": self.media_type,
            "why": self.why,
        }


def camera_of(adapter: Any) -> str | None:
    """Which camera this machine has (``user_supplied`` / ``printer``), or ``None``.

    Asked before a refusal is worded, so a machine that COULD answer the
    question is never told to go and look by hand.  Never raises.

    Read the way every adapter states it:
    :attr:`~kiln.printers.base.PrinterAdapter.snapshot_source` is a
    property, read and never called.  Only the two values an adapter can
    state count; anything else is no camera.
    """
    try:
        source = adapter.snapshot_source
    except Exception:  # noqa: BLE001 -- a machine that cannot say has no camera Kiln can use
        return None
    return source if source in ("user_supplied", "printer") else None


#: How Kiln came to know a machine has a camera.
CAMERA_SEEN = "seen"                # it gave Kiln a picture
CAMERA_PERSON_SAID = "person_said"  # the person said so, at their own terminal
_CAMERA_SOURCES = ("printer", "user_supplied")


def remember_camera(adapter: Any, source: str | None, how: str = CAMERA_SEEN) -> None:
    """Keep, for this machine, that a camera exists and whose it is.

    *source* is the adapter's own word for where the picture came from:
    ``"printer"`` (through the printer's own connection) or
    ``"user_supplied"`` (a camera the person registered beside it).  The
    two are kept apart, so a camera on a tripod is never remembered as the
    printer's own.  A camera once seen is never unlearned by a failed
    look: a camera that does not answer today is a camera that is not
    answering, not a printer that never had one.  Written once per source;
    a look that only confirms what is known writes nothing, and neither
    does the printer's own camera on a model whose make or catalog
    already says it ships with one: there is nothing to learn.  Never
    raises.
    """
    machine = machine_id(adapter)
    if not machine or source not in _CAMERA_SOURCES:
        return
    if source == "printer" and _fitted_by_make_or_model(adapter):
        return
    try:
        store = _read_store() or {"machines": {}}
        known = store.setdefault("cameras", {}).setdefault(machine, {})
        had = known.get(source) if isinstance(known.get(source), dict) else None
        if had is not None and (had.get("how") == CAMERA_SEEN or how != CAMERA_SEEN):
            return  # nothing new: already seen, or already said and only said again
        known[source] = {"how": how, "first_at": (had or {}).get("first_at") or _now_iso()}
        _write_store(store)
    except Exception:  # noqa: BLE001 -- forgetting costs one question later; it never breaks a look
        logger.debug("camera not remembered", exc_info=True)


def cameras_on_record(adapter: Any) -> dict[str, dict[str, Any]]:
    """What :func:`remember_camera` has kept for this machine, by source.
    Empty when nothing is known.  Never raises."""
    machine = machine_id(adapter)
    if not machine:
        return {}
    try:
        known = (_read_store().get("cameras") or {}).get(machine)
        return {k: dict(v) for k, v in known.items() if k in _CAMERA_SOURCES and isinstance(v, dict)} if isinstance(known, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def knows_a_camera(adapter: Any) -> str | None:
    """Which camera Kiln knows this machine has -- whether or not it is
    answering right now -- or ``None`` when it knows of none.

    ``"user_supplied"``: a camera the person registered, for as long as it
    is registered.  Taking it away takes the knowledge with it; having
    once seen through it says nothing about the printer itself.
    ``"printer"``: the machine's own, known one of four ways -- its
    backend says every machine it drives leaves the factory with one
    (``camera_fitted_at_factory``), Kiln has had a picture through the
    printer's own connection before, the person said it has one, or
    Kiln's catalog says its model ships with one (the word kept on this
    computer; nothing is asked here, see :mod:`kiln._pro_camera_bridge`).
    ``None`` also for a backend that cannot read a camera at all.
    """
    source = camera_of(adapter)
    if source != "printer":
        return source  # a registered camera, or no way to read one
    if _fitted_by_make_or_model(adapter) or "printer" in cameras_on_record(adapter):
        return "printer"
    return None


def _fitted_by_make_or_model(adapter: Any) -> bool:
    """True when this machine's own camera is known without anything Kiln
    kept for it: its backend says every machine it drives leaves the
    factory with one, or the catalog's word kept for its model is that
    the model ships with one.  Never raises."""
    try:
        if adapter.camera_fitted_at_factory is True:
            return True
    except Exception:  # noqa: BLE001 -- an adapter that cannot say has not said yes
        pass
    try:
        from kiln import _pro_camera_bridge
        from kiln.camera_words import FITTED

        return _pro_camera_bridge.kept_word(adapter.camera_catalog_model()) == FITTED
    except Exception:  # noqa: BLE001 -- no word kept is no knowledge
        return False


def keep_catalog_word(model: str, word: str, *, find: Any = False) -> None:
    """Keep the catalog's word about a printer MODEL on this computer,
    with when it was told (:mod:`kiln._pro_camera_bridge` is the one
    writer).  About a model, not a machine, so it is keyed by the model
    as the person spelled it.  *find*, when given, is what the catalog said
    about where the model's camera answers on the network: a mapping, or
    ``None`` for "nowhere of its own".  Never raises."""
    key = str(model or "").strip().lower()
    if not key or not word:
        return
    try:
        store = _read_store() or {"machines": {}}
        row: dict[str, Any] = {"word": str(word), "at": _now_iso()}
        if find is None or isinstance(find, dict):
            row["find"] = dict(find) if find else None
        store.setdefault("camera_words", {})[key] = row
        _write_store(store)
    except Exception:  # noqa: BLE001 -- not kept costs one more ask later
        logger.debug("catalog camera word not kept", exc_info=True)


def catalog_word_on_record(model: str) -> tuple[str, float] | None:
    """``(word, seconds since it was told)`` for *model*, or ``None`` when
    this computer has never been told.  Never raises."""
    key = str(model or "").strip().lower()
    if not key:
        return None
    try:
        row = (_read_store().get("camera_words") or {}).get(key)
        if not isinstance(row, dict) or not isinstance(row.get("word"), str):
            return None
        age = _seconds_since(str(row.get("at") or ""))
        return row["word"], (float("inf") if age is None else max(0.0, age))
    except Exception:  # noqa: BLE001
        return None


def catalog_find_on_record(model: str) -> tuple[dict[str, Any] | None, float] | None:
    """``(where the model's camera answers or None, seconds since told)``
    for *model*, or ``None`` when this computer was never told either way.
    Never raises."""
    key = str(model or "").strip().lower()
    if not key:
        return None
    try:
        row = (_read_store().get("camera_words") or {}).get(key)
        if not isinstance(row, dict) or "find" not in row:
            return None
        find = row["find"] if isinstance(row["find"], dict) else None
        age = _seconds_since(str(row.get("at") or ""))
        return (dict(find) if find else None), (float("inf") if age is None else max(0.0, age))
    except Exception:  # noqa: BLE001
        return None


def _note_still(adapter: Any) -> None:
    """Count, for Kiln's own learning, that this printer model gave a still
    picture and through whose camera -- so a model the catalog has
    wrong, or does not know, shows up.  Once a day; never raises."""
    try:
        from kiln.streaming import note_still

        note_still(adapter)
    except Exception:  # noqa: BLE001 -- counting never breaks a look
        logger.debug("still not counted", exc_info=True)


def look(adapter: Any) -> PlateLook:
    """Fetch a frame of this machine's plate for someone to look at.

    Kiln's whole part in a look: get the frame, screen it for whether it is
    worth looking at, hand it over.  The judging is done by eyes -- the
    agent's or the person's -- and their answer comes back through
    :func:`mark_from_camera`.  Never raises, never moves a head, never
    writes the plate's record.  (A camera that answers with a real picture
    is remembered as one this machine has: :func:`remember_camera`.)
    """
    camera = camera_of(adapter)
    if camera is None:
        why = "this printer has no camera Kiln can read, and none is registered for it"
        try:
            from kiln import camera_find

            found_how = camera_find.pointer(adapter, door="tool")
        except Exception:  # noqa: BLE001 -- the reason stands without the pointer
            found_how = ""
        return PlateLook(False, None, why=f"{why}. {found_how}".rstrip(". ") if found_how else why)
    taken_at = _now_iso()
    try:
        frame = adapter.get_snapshot()
    except Exception as exc:  # noqa: BLE001
        logger.debug("plate look: snapshot failed", exc_info=True)
        from kiln.camera_addon import GETTING_READY_CODE

        if getattr(exc, "code", None) == GETTING_READY_CODE:
            return PlateLook(False, camera, why="Kiln is still getting the camera ready, which takes about a minute")
        return PlateLook(False, camera, why=f"the camera did not answer ({_plain_words.said(exc)})")
    if not frame or not isinstance(frame, (bytes, bytearray)):
        return PlateLook(False, camera, why="the camera answered with no image")
    try:
        from kiln.snapshot_analysis import analyze_snapshot, image_dimensions

        size = image_dimensions(frame)
        # The dimensions matter here specifically: a thumbnail cannot show
        # whether a part is on the bed, and the screen skips that check
        # when it is not told the size.
        verdict = analyze_snapshot(frame, width=size[0] if size else None, height=size[1] if size else None)
        if verdict.valid:
            # A real picture came back, usable or not (a capped lens is
            # still a camera): this machine has one.
            remember_camera(adapter, camera)
            _note_still(adapter)
        if not verdict.valid or not verdict.usable_quality:
            # The camera is there and answering, but the frame cannot settle
            # anything -- lens capped, light off, too small to read.  Saying
            # which is the difference between "fix your camera" and "go look".
            why = "; ".join(verdict.warnings) if verdict.warnings else "the picture is not clear enough to judge"
            return PlateLook(False, camera, why=why)
    except Exception:  # noqa: BLE001 -- the screen is a courtesy; a frame still beats none
        logger.debug("plate look: snapshot screening failed", exc_info=True)
    import base64 as _base64

    image_b64 = _base64.b64encode(frame).decode("ascii")
    stuck = _same_picture_ago(adapter, image_b64)
    if stuck:
        return PlateLook(False, camera, why=f"the camera gave the same picture it gave {stuck}, so it may be stuck")
    return PlateLook(
        True, camera, image_b64=image_b64,
        media_type="image/png" if frame[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg", taken_at=taken_at,
    )


def _in_words_ago(seconds: float) -> str:
    """``3 minutes ago`` / ``2 hours ago`` / ``4 days ago``."""
    minutes = int(seconds // 60)
    if minutes < 120:
        return "a minute ago" if minutes < 2 else f"{minutes} minutes ago"
    return f"{minutes // 60} hours ago" if minutes < 48 * 60 else f"{minutes // (24 * 60)} days ago"


def _picture_digest(image_b64: str | None) -> str:
    return hashlib.sha256(str(image_b64 or "").encode("ascii", "replace")).hexdigest()


def _same_picture_ago(adapter: Any, image_b64: str) -> str:
    """How long ago this machine's camera first gave this very picture, when
    that is too long ago for it to be a picture of now; ``""`` otherwise.
    Compared with the last picture handed over (:func:`hand_over_frame`), of
    which only a digest is kept.  Never raises, writes nothing."""
    try:
        last = (_read_store().get("last_pictures") or {}).get(machine_id(adapter))
        if not isinstance(last, dict) or last.get("digest") != _picture_digest(image_b64):
            return ""
        age = _seconds_since(str(last.get("at") or ""))
        return _in_words_ago(age) if age is not None and age >= STUCK_CAMERA_AFTER_SECONDS else ""
    except Exception:  # noqa: BLE001 -- a picture that cannot be compared is taken as it is
        logger.debug("plate look: picture not compared", exc_info=True)
        return ""


def mark_from_camera(
    adapter: Any, *, seen: str, judged_by: str, note: str = "", job: PlateJob | None = None, because: str = "",
) -> str | None:
    """Record what a look saw.  Returns the new status, or ``None`` when refused.

    *seen* is ``"clear"`` (the plate is empty), ``"occupied"`` (something is
    on it), ``"as_recorded"`` (only the parts the record names, which is
    written as ``occupied`` and refused when the record names none) or
    ``"cannot_tell"`` (the record stands as it is, *because* is a word of
    :data:`CANNOT_TELL_WHY`, and the next start asks the person);
    *judged_by* is ``"agent"`` or ``"human"`` -- who actually looked.
    An unrecognised value for either is refused rather than written, because
    a record nobody can attribute is worse than no record.

    The asymmetry this module's docstring states lives here.  ``occupied``
    is written whatever the record said before: a look that sees a part can
    only stop a motion, and a stale ``clear`` is exactly what it exists to
    catch.  ``clear`` is written as a camera-sourced record, which reads as
    clear to every door that weighs the record -- and the Z home that
    presses the nozzle onto the plate asks on its own call regardless, so
    the one motion that must not act on a look does not.
    """
    if seen not in SEEN_VERDICTS or judged_by not in CAMERA_JUDGES:
        logger.debug("plate look refused: seen=%r judged_by=%r", seen, judged_by)
        return None
    source = f"{CAMERA_SOURCE_PREFIX}{judged_by}"
    try:
        previous = read(adapter)
        if seen == SEEN_CANNOT_TELL:
            return previous.status if _note_cannot_tell(adapter, judged_by=judged_by, because=because) else None
        if seen == SEEN_AS_RECORDED and not (previous.occupied and previous.jobs):
            logger.debug("plate look refused: as_recorded with no part on record")
            return None
        if previous.person_not_clear and seen != SEEN_OCCUPIED:
            # After a person's "not clear", a look can only agree with it or
            # say it could not tell.
            logger.debug("plate look refused: a person said it is not clear")
            return None
        # The picture this verdict is about: the frame last handed over for
        # this machine, kept so a person can see what the verdict rested on.
        judged = _keep_judged_frame(adapter)
        if judged is not None:
            judged = {**judged, "seen": seen}
        if seen in (SEEN_OCCUPIED, SEEN_AS_RECORDED):
            # A look cannot say WHICH part is there or how tall it is.  When
            # the record already names parts, they are kept -- the look
            # confirms them, it does not replace them with a blank.
            keep = seen == SEEN_AS_RECORDED or (previous.occupied and job is None)
            jobs = list(previous.jobs) if keep else ([job] if job is not None else [])
            _write_state(
                adapter, status="occupied", source=source, job=jobs[-1] if jobs else None, jobs=jobs, note=note,
                look=judged, replaces=not keep,
            )
            return "occupied"
        _write_state(adapter, status="clear", source=source, job=None, note=note, look=judged)
        return "clear"
    except Exception:  # noqa: BLE001 -- bookkeeping never breaks the door that called it
        logger.debug("mark_from_camera failed", exc_info=True)
        return None


def camera_could_settle(adapter: Any) -> str | None:
    """One clause a refusal can append when a camera could answer instead.

    ``None`` when the machine has no camera, so a refusal that has nothing
    to offer does not offer it.  Reads the declared camera only and never
    fetches a frame -- a survey of many machines words its rows with this;
    a refusal about one machine hands over the frame itself
    (:func:`offer_look`).
    """
    camera = camera_of(adapter)
    if camera is None:
        return None
    whose = "the camera you registered for it" if camera == "user_supplied" else "this printer's own camera"
    return f"or look through {whose} and tell Kiln what you see"


#: What a person says when they have looked themselves -- the fallback every
#: offer ends on, and the default for a door that names no verb of its own.
SAY_SO = (
    f"`{kiln_command('plate clear')}`; or, in a chat, the person's own words that it "
    "is clear, passed exactly as typed to look_at_plate(person_says=...)"
)


#: The same, after the person said it is NOT clear: what only they can do.
THEY_SAY_SO = (
    f"`{kiln_command('plate clear')}`, typed by them at a terminal; or, in a chat, their own words that it is clear, "
    "passed exactly as typed to look_at_plate(person_says=...)"
)


@dataclass(frozen=True)
class LookOffer:
    """What a refusal about a recorded part hands over instead of assuming.

    ``sentence`` is appended to the refusal; ``snapshot_path`` is the frame
    on disk for eyes to judge (``None`` without a usable one); ``look`` says
    which camera and, when there is no frame, why.
    """

    sentence: str
    look: PlateLook
    snapshot_path: str | None = None
    recorded_ago: str = ""
    likely_gone: bool = False

    def fields(self) -> dict[str, Any]:
        """The keys a refusal carries beside its sentence."""
        return {
            "snapshot_path": self.snapshot_path,
            "look": {
                **self.look.to_dict(),
                "recorded_ago": self.recorded_ago or None,
                "likely_gone": self.likely_gone,
                "settle_with": "look_at_plate" if self.snapshot_path else None,
            },
        }


def save_frame(found: PlateLook) -> str | None:
    """Write a look's frame where eyes can open it; ``None`` when it cannot be."""
    if not found.available or not found.image_b64:
        return None
    try:
        import base64 as _base64
        import time as _time

        suffix = "png" if found.media_type == "image/png" else "jpg"
        from kiln.output_paths import kiln_temp_dir

        path = Path(kiln_temp_dir()) / f"kiln_plate_{int(_time.time() * 1000)}.{suffix}"
        path.write_bytes(_base64.b64decode(found.image_b64))
        return str(path)
    except Exception:  # noqa: BLE001 -- a frame that cannot be saved is reported as no frame
        logger.debug("plate look: frame could not be saved", exc_info=True)
        return None


def hand_over_frame(adapter: Any, found: PlateLook) -> str | None:
    """Save a look's frame for eyes to judge, and remember that THIS frame
    is the one now in front of them -- so the verdict that follows
    (:func:`mark_from_camera`) is recorded against the picture it was
    about.  The path, or ``None`` when there is no frame to hand over.  A
    frame taken before the record was last written is about an older plate:
    it is handed over and no verdict is recorded against it."""
    path = save_frame(found)
    machine = machine_id(adapter)
    if not path or not machine:
        _note_picture(adapter, path)
        return path
    taken = found.taken_at or _now_iso()
    # A print not kept: the picture goes to eyes, and only the time it was
    # taken is remembered.
    not_kept = _note_picture(adapter, path)
    try:
        store = _read_store() or {"machines": {}}
        since = read(adapter).since
        if not since or (_seconds_since(taken) or 0.0) <= (_seconds_since(since) or 0.0) + 1.0:
            store.setdefault("frames", {})[machine] = (
                {"path": None, "at": taken, "not_kept": True} if not_kept else {"path": path, "at": taken}
            )
        pictures = store.setdefault("last_pictures", {})
        digest = _picture_digest(found.image_b64)
        if not not_kept and (pictures.get(machine) or {}).get("digest") != digest:
            pictures[machine] = {"digest": digest, "at": taken}
        _write_store(store)
    except Exception:  # noqa: BLE001 -- the frame is still handed over; only the link to a verdict is lost
        logger.debug("plate look: handed-over frame not remembered", exc_info=True)
    return path


def _remember_frame(machine: str, row: dict[str, Any]) -> None:
    """Keep *row* as the last look at this machine's plate.  Never raises."""
    try:
        store = _read_store() or {"machines": {}}
        store.setdefault("frames", {})[machine] = row
        _write_store(store)
    except Exception:  # noqa: BLE001 -- not remembered costs one more look
        logger.debug("plate look: last look not remembered", exc_info=True)


def _last_look(adapter: Any, *, within: float) -> dict[str, Any] | None:
    """The last look at this machine's plate, when it was taken within
    *within* seconds and no record has been written since (a write forgets
    it): ``{"path", "at"}`` for a frame handed over, with ``not_kept`` for a
    print not kept, ``cannot_tell`` once eyes said so, or ``blind`` with the
    reason a camera gave nothing.  ``None`` otherwise.  Never raises."""
    machine = machine_id(adapter)
    if not machine:
        return None
    try:
        row = (_read_store().get("frames") or {}).get(machine)
        if not isinstance(row, dict) or not isinstance(row.get("at"), str):
            return None
        age = _seconds_since(row["at"])
        return dict(row) if age is not None and age <= within else None
    except Exception:  # noqa: BLE001
        return None


def _note_cannot_tell(adapter: Any, *, judged_by: str, because: str) -> bool:
    """Record that eyes could not tell from the frame last handed over.
    ``False`` when there is no such frame."""
    if not picture_in_hand(adapter):
        return False
    row = _last_look(adapter, within=LOOK_GOOD_FOR_SECONDS) or {}
    why = because if because in CANNOT_TELL_WHY else "unsure"
    _remember_frame(machine_id(adapter), {**row, "cannot_tell": {"by": judged_by, "because": why}})
    return True


def cannot_tell_why(row: dict[str, Any] | None) -> str:
    """The reason eyes could not tell from *row* (:func:`_last_look`), as a
    sentence names it; ``""`` when they did not say so."""
    told = (row or {}).get("cannot_tell")
    return CANNOT_TELL_WHY.get(str(told.get("because")), CANNOT_TELL_WHY["unsure"]) if isinstance(told, dict) else ""


def why_not_taken(adapter: Any, seen: str) -> tuple[str, str] | None:
    """Why an assistant's *seen* is not taken now, or ``None`` when it is.

    ``("person_said_not", when)``: a person said the plate is not clear, so
    ``clear`` and ``as_recorded`` are not an assistant's to say.
    ``("no_picture", "")``: ``clear`` and ``cannot_tell`` are about a picture
    of this plate handed over within :data:`LOOK_GOOD_FOR_SECONDS` and since
    the record was last written (a print that started or ended since
    included), and there is none.  ``occupied`` is always taken."""
    state = read(adapter)
    if state.person_not_clear and seen in (SEEN_CLEAR, SEEN_AS_RECORDED):
        return "person_said_not", state.not_clear_clock()
    if seen in (SEEN_CLEAR, SEEN_CANNOT_TELL) and not picture_in_hand(adapter):
        return "no_picture", ""
    return None


def picture_in_hand(adapter: Any) -> bool:
    """Whether eyes hold a picture of this plate a verdict can be about."""
    row = _last_look(adapter, within=LOOK_GOOD_FOR_SECONDS)
    return row is not None and not row.get("blind")


def _note_picture(adapter: Any, path: str | None) -> bool:
    """Tell :mod:`kiln.print_keeping` a picture of *adapter*'s plate was
    saved; ``True`` when its print is one not kept (the picture is then kept
    nowhere and deleted when the print ends)."""
    try:
        from kiln.print_keeping import note_picture
        from kiln.printers.base import outcome_printer_name

        return note_picture(outcome_printer_name(adapter), path)
    except Exception:  # noqa: BLE001
        return False


def _not_kept_here(adapter: Any) -> bool:
    try:
        from kiln.print_keeping import keeps
        from kiln.printers.base import outcome_printer_name

        return not keeps(outcome_printer_name(adapter))
    except Exception:  # noqa: BLE001
        return False


def _keep_judged_frame(adapter: Any) -> dict[str, Any] | None:
    """The frame last handed over for this machine, moved to where it is
    kept: ``{"frame": path, "frame_at": iso}``.  ``None`` when no frame
    was handed over within :data:`LOOK_GOOD_FOR_SECONDS` -- a verdict with
    no recent picture behind it is recorded as before, with no look.  While
    the machine's print is one not kept, no picture is kept: only when it was
    taken, with ``not_kept``."""
    handed = _last_look(adapter, within=LOOK_GOOD_FOR_SECONDS)
    if handed is None or handed.get("blind"):
        return None
    if handed.get("not_kept") or _not_kept_here(adapter):
        return {"frame": None, "frame_at": handed["at"], "not_kept": True}
    try:
        path, taken = handed.get("path"), handed["at"]
        if not (isinstance(path, str) and os.path.isfile(path)):
            return None
        import shutil

        kept_dir = _kiln_dir() / _LOOKS_DIR
        kept_dir.mkdir(parents=True, exist_ok=True)
        kept = kept_dir / os.path.basename(path)
        shutil.copyfile(path, kept)
        os.chmod(kept, 0o600)
        for old in sorted(kept_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[KEPT_LOOKS:]:
            with contextlib.suppress(OSError):
                old.unlink()
        return {"frame": str(kept), "frame_at": taken}
    except Exception:  # noqa: BLE001 -- the verdict is still recorded, without a picture
        logger.debug("plate look: judged frame not kept", exc_info=True)
        return None


#: What a look can vouch for, for a start nobody is being asked about.
LOOK_NO_CAMERA = "no_camera"   # nothing to look through; the plate is not checked
LOOK_CLEAR = "clear"           # seen clear, in a fresh frame Kiln holds
LOOK_AS_RECORDED = "as_recorded"  # seen holding only the parts on record, in a fresh frame
LOOK_OCCUPIED = "occupied"     # a part is there that no record names; the start gate refuses
LOOK_MORE = "more_than_recorded"  # seen holding more than the parts on record, or eyes could not tell
LOOK_NEEDED = "needed"         # a frame is ready; eyes have not judged it yet
LOOK_BLIND = "blind"           # there is a camera, and it gave nothing usable
LOOK_UNSURE = "cannot_tell"    # eyes judged the frame, and it does not show whether the plate is empty
LOOK_CONFIRM = "confirm"       # the person said it is not clear, and is said to say now that it is
#: The verdicts on which nobody's eyes vouch for the plate: the person is asked.
LOOK_ASKS_THE_PERSON = (LOOK_BLIND, LOOK_MORE, LOOK_UNSURE, LOOK_CONFIRM)
LOOK_VERDICTS = (
    LOOK_NO_CAMERA, LOOK_CLEAR, LOOK_AS_RECORDED, LOOK_OCCUPIED, LOOK_MORE, LOOK_NEEDED, LOOK_BLIND, LOOK_UNSURE,
    LOOK_CONFIRM,
)


def unvouched(look: Any) -> bool:
    """Whether no eyes vouch for the plate on *look* (a verdict, or a look
    carrying one): :data:`LOOK_ASKS_THE_PERSON`, or a verdict this module
    does not know.  Every start nobody is asked about reads it."""
    verdict = getattr(look, "verdict", look)
    return verdict in LOOK_ASKS_THE_PERSON or verdict not in LOOK_VERDICTS


@dataclass(frozen=True)
class UnaskedStartLook:
    """The plate, for a print about to start: with no person asked
    (:func:`look_for_unasked_start`), or before one is
    (:func:`look_before_asking`).

    ``beside`` names the parts on record when the plate holds some."""

    verdict: str
    camera: str | None = None
    frame: str | None = None
    frame_at: str | None = None
    judged_by: str | None = None
    why: str = ""
    beside: str = ""

    def evidence(self) -> dict[str, Any]:
        """What the start rested on, for its audit line and its result."""
        if self.verdict in (LOOK_CLEAR, LOOK_AS_RECORDED):
            # ``frame`` is None when a person's word, not a picture, is
            # what the start rested on; ``judged_by`` says which.
            seen = {
                "checked": True, "camera": self.camera, "frame": self.frame,
                "frame_at": self.frame_at, "judged_by": self.judged_by,
            }
            return {**seen, "beside": self.beside} if self.verdict == LOOK_AS_RECORDED else seen
        unseen = {"checked": False, "camera": self.camera, "why": self.why or self.verdict}
        # The picture eyes could not tell from, and whose eyes.
        return {**unseen, "frame": self.frame, "judged_by": self.judged_by} if self.verdict == LOOK_UNSURE else unseen


def look_for_unasked_start(adapter: Any) -> UnaskedStartLook:
    """What stands between a standing permission and the motors, when
    nobody is being asked: a look at the plate.

    A person saying yes to a print can see their own printer.  A print
    started under a standing permission has nobody looking, so where the
    machine has a camera Kiln can read, the plate has to have been SEEN
    clear -- in a frame taken within :data:`LOOK_GOOD_FOR_SECONDS` and
    still on this computer.  The record alone is not enough: ``clear``
    from this morning says nothing about a print sent since from the
    maker's own app.

    No camera: nothing to check with, said as such.  A fresh look on
    record: clear, with its frame -- or a person's own word that the
    plate is empty, given as recently, which is how a picture eyes could
    not judge gets settled.  A record that says a part is there and names
    none: the start gate's own refusal handles it.  A record that names
    parts (a start there is a start beside them): a fresh look judged
    ``as_recorded`` (only those parts), or one judged ``occupied`` (more,
    or eyes could not tell), the parts named in ``beside``.  Otherwise a
    frame is fetched now: usable, it is handed over to be judged
    (:func:`hand_over_frame`); not usable, the camera is blind and the
    reason is given.  Never raises, never moves a head, never writes the
    plate record.
    """
    try:
        camera = camera_of(adapter)
        state = read(adapter)
        if state.person_not_clear:
            return _said_not_clear(state, camera)
        if camera is None:
            return UnaskedStartLook(LOOK_NO_CAMERA, why="this printer has no camera Kiln can use")
        if state.occupied and not state.jobs:
            return UnaskedStartLook(LOOK_OCCUPIED, camera)
        beside = state.parts_named() if state.occupied else ""
        if state.occupied:
            judged = state.fresh_judgement()
            if judged is not None:
                seen = judged.pop("seen")
                if seen == SEEN_AS_RECORDED:
                    return UnaskedStartLook(LOOK_AS_RECORDED, camera, beside=beside, **judged)
                why = f"the bed was seen with something on it besides {beside}, or it could not be told"
                return UnaskedStartLook(LOOK_MORE, camera, why=why, beside=beside)
        elif (settled := _settled_clear(adapter, state, camera)) is not None:
            return settled
        return (
            _could_not_tell(adapter, camera, beside) or _blind_just_now(adapter, camera, beside)
            or _look_now(adapter, camera, beside)
        )
    except Exception as exc:  # noqa: BLE001 -- a look that failed has seen nothing
        logger.debug("look for an unasked start failed", exc_info=True)
        return UnaskedStartLook(LOOK_BLIND, None, why=f"Kiln could not look ({_plain_words.said(exc)})")


def _said_not_clear(state: PlateState, camera: str | None) -> UnaskedStartLook:
    """The plate while a person's "not clear" stands: no picture is taken,
    and the start gate refuses (:func:`not_clear_hold`).  With their word that
    it is clear passed on since, they are asked."""
    if state.waits_for_their_answer:
        return ask_them_to_confirm(state, camera)
    return UnaskedStartLook(LOOK_OCCUPIED, camera, why=state.not_clear_sentence().rstrip("."))


def ask_them_to_confirm(state: PlateState, camera: str | None = None) -> UnaskedStartLook:
    """The look of a start whose question is where the person takes back
    their own "not clear": their yes to it is that word.  ``frame_at`` says
    which "not clear", so a yes given before it never answers for it."""
    since = ", and your assistant says you told it that it is now" if state.waits_for_their_answer else ""
    return UnaskedStartLook(
        LOOK_CONFIRM, camera, frame_at=state.clear_passed_on or state.person_not_clear,
        why=f"you said at {state.not_clear_clock()} that it is not clear{since}",
    )


def _settled_clear(adapter: Any, state: PlateState, camera: str | None) -> UnaskedStartLook | None:
    """The plate as clear on a person's word or a look, each just given;
    ``None`` otherwise.  A later picture that could not tell stands over an
    earlier look that could, and never over a person's word."""
    fresh = state.fresh_say_so()
    if fresh is None and _could_not_tell(adapter, camera or "", "") is None:
        fresh = state.fresh_look()
    return None if fresh is None else UnaskedStartLook(LOOK_CLEAR, camera, **fresh)


def _could_not_tell(adapter: Any, camera: str, beside: str) -> UnaskedStartLook | None:
    """The look eyes judged and could not tell from, while it stands."""
    last = _last_look(adapter, within=LOOK_GOOD_FOR_SECONDS)
    why = cannot_tell_why(last)
    if not why:
        return None
    return UnaskedStartLook(
        LOOK_UNSURE, camera, frame=last.get("path"), frame_at=last["at"], judged_by=last["cannot_tell"].get("by"),
        why=f"your assistant looked at the bed and could not tell whether it is empty ({why})", beside=beside,
    )


def _blind_just_now(adapter: Any, camera: str, beside: str) -> UnaskedStartLook | None:
    """The camera's failure to give a picture, while a start asked about
    again goes by it instead of waiting for the camera once more."""
    last = _last_look(adapter, within=BLIND_FOR_SECONDS)
    if last is None or not last.get("blind"):
        return None
    return UnaskedStartLook(LOOK_BLIND, camera, why=str(last["blind"]), beside=beside)


def _look_now(adapter: Any, camera: str, beside: str) -> UnaskedStartLook:
    """A frame fetched now and handed over to be judged, or a blind camera
    and why."""
    found = look(adapter)
    path = hand_over_frame(adapter, found)
    if not found.available or not path:
        why = (found.why or "it gave no picture").rstrip(". ")
        return UnaskedStartLook(LOOK_BLIND, camera, why=why, beside=beside)
    return UnaskedStartLook(LOOK_NEEDED, camera, frame=path, frame_at=found.taken_at or _now_iso(), beside=beside)


def look_before_asking(adapter: Any, *, before_the_camera: Callable[[], None] | None = None) -> UnaskedStartLook:
    """The plate, for a start a person is about to be asked about.
    *before_the_camera* is called when the camera is about to be asked for a
    picture, and not when no picture is needed.

    What :func:`look_for_unasked_start` answers, with three differences.  A
    person's own word that the plate is empty, given within
    :data:`LOOK_GOOD_FOR_SECONDS`, settles it with no picture, camera or
    not.  A plate recorded as holding something nobody named is looked at
    too, unless eyes have just seen it or a person said it is not clear.
    And a start asked about again within :data:`SAME_LOOK_FOR_SECONDS` uses
    the picture already handed over, or the camera's failure to give one
    (:data:`BLIND_FOR_SECONDS`), instead of asking the camera again.  Never
    raises, never moves a head, never writes the plate record.
    """
    try:
        camera = camera_of(adapter)
        state = read(adapter)
        if state.person_not_clear:
            return _said_not_clear(state, camera)
        beside = state.parts_named() if state.occupied else ""
        if state.occupied:
            judged = state.fresh_judgement()
            if judged is not None:
                if judged.pop("seen") == SEEN_AS_RECORDED:
                    return UnaskedStartLook(LOOK_AS_RECORDED, camera, beside=beside, **judged)
                if not state.jobs:
                    return UnaskedStartLook(LOOK_OCCUPIED, camera)
                why = f"the bed was seen with something on it besides {beside}"
                return UnaskedStartLook(LOOK_MORE, camera, why=why, beside=beside)
        elif (settled := _settled_clear(adapter, state, camera)) is not None:
            return settled
        if camera is None:
            return UnaskedStartLook(LOOK_NO_CAMERA, why="Kiln has no camera to look at it with", beside=beside)
        unsure = _could_not_tell(adapter, camera, beside)
        if unsure is not None:
            return unsure
        last = _last_look(adapter, within=SAME_LOOK_FOR_SECONDS)
        if last is not None and isinstance(last.get("path"), str) and os.path.isfile(last["path"]):
            return UnaskedStartLook(LOOK_NEEDED, camera, frame=last["path"], frame_at=last["at"], beside=beside)
        found = _blind_just_now(adapter, camera, beside)
        if found is None:
            if before_the_camera is not None:
                before_the_camera()
            found = _look_now(adapter, camera, beside)
            if found.verdict == LOOK_BLIND and (machine := machine_id(adapter)):
                _remember_frame(machine, {"path": None, "at": _now_iso(), "blind": found.why})
        if found.verdict == LOOK_BLIND and knows_a_camera(adapter) is None:
            # No picture and no known camera: answered as a printer with none.
            return UnaskedStartLook(LOOK_NO_CAMERA, why="Kiln has no picture of it", beside=beside)
        return found
    except Exception as exc:  # noqa: BLE001 -- a look that failed has seen nothing
        logger.debug("look before asking failed", exc_info=True)
        return UnaskedStartLook(LOOK_BLIND, None, why=f"Kiln could not look ({_plain_words.said(exc)})")


def bed_row(look: UnaskedStartLook | None, *, why_said: bool = False) -> str | None:
    """The line a person reads about the bed before they say yes to a print,
    or ``None`` when nothing is left for them to check.

    Asked for only when no eyes could settle it: no camera, a camera that
    gave nothing, or a picture that does not show it.  Also said, and not
    asked, when the assistant passed on the person's own word.  *why_said*:
    another line already says why."""
    if look is None:
        return None
    if look.verdict == LOOK_CLEAR and look.judged_by == "person_via_assistant":
        return "your assistant says you told it the bed is clear. Say no if you did not"
    if not left_to_the_person(look):
        return None
    why = f"Kiln could not see it: {look.why}" if look.verdict == LOOK_BLIND else look.why
    if look.verdict == LOOK_CONFIRM:
        return f"{why[:1].upper()}{why[1:]}. Say yes only if it is empty"
    said = [] if why_said or not why else [why]
    if look.beside:
        # Only a print planned beside that part starts while it is on record.
        said.append(f"Kiln's record says {look.beside} is still on it")
        said.append("Check that nothing else is before you say yes")
    else:
        said.append("Check that it is empty before you say yes")
    return ". ".join(f"{line[:1].upper()}{line[1:]}" for line in said)


def left_to_the_person(look: UnaskedStartLook | None) -> bool:
    """Whether a start on *look* asks the person to check the bed themselves."""
    return look is not None and (look.verdict == LOOK_NO_CAMERA or unvouched(look))


def offer_look(adapter: Any, state: PlateState | None = None, *, say_so: str = SAY_SO) -> LookOffer:
    """Look instead of assume: what every refusal about a recorded part offers.

    A record says a part was there when it was written.  Whether it is
    still there is a question the machine's camera can usually answer and
    the record cannot -- and a record days old most likely describes a
    part someone took off long ago.  So a door that refuses over a
    recorded part calls this, and its refusal then carries:

    * how old the record is, and -- past :data:`LIKELY_GONE_AFTER_HOURS`
      -- that the part has most likely been taken off;
    * where the machine has a camera, a frame of the plate saved to disk,
      and the one call that records what the frame shows
      (``look_at_plate``, with ``seen``);
    * where it has none, or the camera gave nothing usable, the reason
      and the person's own doors (*say_so*).

    Kiln judges nothing here and clears nothing: the record changes only
    when eyes -- an agent's on the frame, or a person's on the plate --
    say what they saw.  A stale ``occupied`` costs one look; a wrong
    ``clear`` drives a head into a part, so age alone never clears it.
    The Z home that presses the nozzle onto the plate does not use this:
    that motion asks a person on every call (see
    :meth:`~kiln.printers.base.PrinterAdapter._plate_gate`).  Never
    raises, never moves a head, never writes the record.
    """
    try:
        if state is None:
            state = read(adapter)
        ago = state.recorded_ago() if state.occupied else ""
        likely_gone = state.likely_gone
        age = ""
        if ago:
            age = f"Kiln recorded that {ago} and has not looked since"
            age += (
                " -- a finished part is rarely left on a plate that long, so it has most likely been taken off. "
                if likely_gone else ". "
            )
        if state.person_not_clear:
            return LookOffer(
                sentence=only_the_person_can(adapter) or f"{THEY_SAY_SO}.",
                look=PlateLook(False, camera_of(adapter), why="the person said the bed is not clear"),
                recorded_ago=ago, likely_gone=False,
            )
        if why := cannot_tell_why(_last_look(adapter, within=LOOK_GOOD_FOR_SECONDS)):
            return LookOffer(
                sentence=(
                    f"{age}The picture could not settle it ({why}). Ask the person whether the bed is empty, and say "
                    f"what you could not see: {say_so}."
                ),
                look=PlateLook(False, camera_of(adapter), why=why), recorded_ago=ago, likely_gone=likely_gone,
            )
        found = look(adapter)
        path = hand_over_frame(adapter, found)
        if found.camera is None:
            sentence = (
                f"{age}This printer has no camera Kiln can read, so look at the plate yourself, "
                f"then say so: {say_so}."
            )
        else:
            whose = "the camera you registered for it" if found.camera == "user_supplied" else "this printer's own camera"
            if path:
                # The frame is a file here; an agent whose host cannot open
                # files sees it by calling look_at_plate, which hands the
                # picture over as an image.
                sentence = (
                    f"{age}Here is the plate now, through {whose}: {path} (or call look_at_plate to see it). "
                    'Look at the picture, then call look_at_plate with seen="clear" if the plate is empty, or '
                    'seen="occupied" if anything is on it, or seen="cannot_tell" if the picture does not show it -- '
                    'and ask again. '
                    f"(Standing at the machine? Say so yourself: {say_so}.)"
                )
            else:
                why = (found.why or "it gave no picture").rstrip(". ")
                sentence = (
                    f"{age}{whose[0].upper()}{whose[1:]} could settle it, but {why}. Look at the plate "
                    f"yourself, then say so: {say_so}."
                )
        return LookOffer(sentence=sentence, look=found, snapshot_path=path, recorded_ago=ago, likely_gone=likely_gone)
    except Exception:  # noqa: BLE001 -- the offer is a courtesy; the refusal stands without it
        logger.debug("offer_look failed", exc_info=True)
        return LookOffer(
            sentence=f"Look at the plate, then say so: {say_so}.",
            look=PlateLook(False, None, why="Kiln could not look"),
        )


def _whose_camera(camera: str | None) -> str:
    return "the camera you registered for it" if camera == "user_supplied" else "this printer's own camera"


@dataclass(frozen=True)
class RecoveryLook:
    """A look at the plate for a recovery onto the part still on it.

    The picture is for the person: whether the part is still stuck down is
    theirs to say, by saying yes to the print itself.  The same look, taken
    once (:func:`offer_look`), is what every door shows before that yes --
    the approval dialog, the terminal, the code on this computer's screen --
    and what a start held for want of it hands an agent to show them.  No
    answer about the picture starts the print (:func:`start_hold`).
    ``job`` names the print it picks up again, as a sentence names it.
    """

    job: str
    offer: LookOffer
    machine: str = ""
    file_name: str = ""

    def check_line(self) -> str:
        """What the person checks before they say yes."""
        return (
            f"This picks {self.job} up again on the part still on the plate. A part can lift off the bed as it "
            "cools: check it is still stuck down before you say yes."
        )

    def picture_line(self) -> str:
        """Where the person sees the plate now, or why Kiln has no picture of it."""
        camera = self.offer.look.camera
        if self.offer.snapshot_path:
            return f"Here is the plate now, through {_whose_camera(camera)}: {self.offer.snapshot_path}."
        if camera is None:
            return "This printer has no camera Kiln can read, so look at the plate yourself."
        why = (self.offer.look.why or "it gave no picture").rstrip(". ")
        whose = _whose_camera(camera)
        return f"{whose[0].upper()}{whose[1:]} could show it, but {why}, so look at the plate yourself."

    def for_the_person(self) -> str:
        """The line a person reads before they say yes: the check, and the picture."""
        return f"{self.check_line()} {self.picture_line()}"

    def for_the_agent(self) -> str:
        """What an agent is told beside the picture: it is for the person."""
        if self.offer.snapshot_path:
            shown = (
                f"Here is the plate now, through {_whose_camera(self.offer.look.camera)}: "
                f"{self.offer.snapshot_path} (or call look_at_plate to see it). Show it to the person before "
                "they answer."
            )
        else:
            shown = "Kiln has no picture of the plate, so the person looks at it themselves before they answer."
        return (
            f"{shown} Only their own yes to this print starts it onto the part; a look at the picture does not. "
            f"If the part has come off, print {self.job} again from the start: this file will not start on an "
            "empty plate."
        )

    def fields(self) -> dict[str, Any]:
        """The look's own keys (:meth:`LookOffer.fields`), settled by the person's yes."""
        fields = self.offer.fields()
        fields["look"]["settle_with"] = "persons_yes"
        return fields


#: The recovery look taken for the call being served:
#: ``(machine, file, taken_at_monotonic, look)``.  One frame per call: the
#: question to the person takes it, the refusal that follows reads it.
_recovery_look_noted: ContextVar[tuple[str, str, float, RecoveryLook] | None] = ContextVar(
    "kiln_plate_recovery_look", default=None,
)
_RECOVERY_LOOK_READ_WITHIN_S = 30.0


def note_recovery_look(found: RecoveryLook | None) -> None:
    """Record the recovery look taken for this call; ``None`` forgets it."""
    _recovery_look_noted.set(None if found is None else (found.machine, found.file_name, time.monotonic(), found))


def recovery_look(file_name: str, *, adapter: Any = None, printer_name: str | None = None) -> RecoveryLook | None:
    """For a recovery Kiln made for the print still on this plate
    (:func:`kiln.resume_provenance.recovery_on_plate`): the look the person
    is shown before they say yes to it, or ``None`` for any other file.

    One frame per call: a look noted for this call, this machine and this
    file (:func:`note_recovery_look`) is used again; otherwise one is taken
    (:func:`offer_look`).  *adapter*, else the printer *printer_name* names.
    Never raises, never moves a head, never writes the record.
    """
    try:
        if adapter is None:
            from kiln.print_signoff import find_printer

            adapter = find_printer(printer_name)
        from kiln.resume_provenance import recovery_on_plate

        record = recovery_on_plate(file_name, adapter=adapter)
        if record is None:
            return None
        machine, name = machine_id(adapter), os.path.basename(str(file_name))
        noted = _recovery_look_noted.get()
        if noted is not None and noted[:2] == (machine, name) and time.monotonic() - noted[2] <= _RECOVERY_LOOK_READ_WITHIN_S:
            return noted[3]
        return RecoveryLook(
            job=pretty_job_name(record.job), offer=offer_look(adapter), machine=machine, file_name=name,
        )
    except Exception:  # noqa: BLE001 -- unreadable is not a recovery
        logger.debug("recovery look failed", exc_info=True)
        return None


def recoveries_waiting(adapter: Any, state: PlateState | None = None) -> list[str]:
    """The printer-side names of the recovery files Kiln made that wait to
    pick a part on this plate up again, as the record stands (*state*, else
    read now).  A write that takes the part off the record drops them
    (:func:`kiln.resume_provenance.drop_recoveries`).  Never raises."""
    try:
        state = state if state is not None else read(adapter)
        if not state.occupied:
            return []
        from kiln.resume_provenance import records_for

        on_plate = {os.path.basename(j.file).lower() for j in state.jobs}
        return sorted({
            name for record in records_for(adapter) if record.job in on_plate and not record.part_gone
            for name in record.uploaded_as
        })
    except Exception:  # noqa: BLE001 -- unreadable is none waiting
        return []


def recoveries_dropped_sentence(names: list[str], state: PlateState) -> str:
    """What an agent is told when a write takes off the record the part
    *names* (recovery files) were made to pick up again."""
    files = ", ".join(names)
    job = state.parts_named()
    return (
        f"The plate is on record as clear, so {files} will not start: {'it picks' if len(names) == 1 else 'they pick'} "
        f"{job} up again on a part that is not there. Print {job} again from the start."
    )


def mark_unknown(adapter: Any, why: str) -> None:
    """Forget what was known; the next motion asks again.  A person's "not
    clear" is not forgotten this way (:func:`_write_state`)."""
    _write_state(adapter, status="unknown", source="reset", job=None, note=why)


# ---------------------------------------------------------------------------
# Geometry of the file a print was started from
# ---------------------------------------------------------------------------


def _scan_max_z(stream: Any, size_hint: int | None) -> float | None:
    """The largest ``;Z:`` comment in a G-code body, or ``None``.

    Chunked on bytes so a big file costs a fraction of a second, with an
    overlap so a comment split across chunks is still seen.  Over the cap
    the answer is ``None``, never a partial maximum.
    """
    if size_hint is not None and size_hint > _MAX_SCAN_BYTES:
        return None
    best: float | None = None
    seen = 0
    tail = b""
    while True:
        chunk = stream.read(_SCAN_CHUNK)
        if not chunk:
            break
        seen += len(chunk)
        if seen > _MAX_SCAN_BYTES:
            return None
        buf = tail + chunk
        for match in _Z_COMMENT_RE.finditer(buf):
            z = float(match.group(1))
            if best is None or z > best:
                best = z
        tail = buf[-32:]
    return best


def _header_max_z(head: str) -> float | None:
    m = _MAX_Z_HEADER_RE.search(head)
    return float(m.group(1)) if m else None


def _union_bbox(objects: Any) -> list[float] | None:
    boxes: list[list[float]] = []
    for obj in objects if isinstance(objects, list) else []:
        bbox = obj.get("bbox") if isinstance(obj, dict) else None
        if isinstance(bbox, list) and len(bbox) == 4:
            try:
                boxes.append([float(v) for v in bbox])
            except (TypeError, ValueError):
                continue
    if not boxes:
        return None
    return [
        min(b[0] for b in boxes), min(b[1] for b in boxes),
        max(b[2] for b in boxes), max(b[3] for b in boxes),
    ]


def geometry_of(path: str, *, plate_number: int = 1) -> tuple[list[float] | None, float | None]:
    """``(footprint_mm, max_z_mm)`` for a local G-code or 3MF, each ``None`` when not derivable.

    Height: the largest ``;Z:`` layer comment in the body; the header's
    ``max_z_height`` only where it is a slicer's own (a standalone G-code,
    or a 3MF whose plate JSON lists objects).

    Footprint: the union of the plate JSON's object boxes.  A file that
    yields nothing is still a part on the plate; the caller records it with
    no size.
    """
    try:
        if zipfile.is_zipfile(path):
            with UntrustedZipFile(path) as zf:
                names = set(zf.namelist())
                footprint: list[float] | None = None
                objects_listed = False
                for candidate in (f"Metadata/plate_{plate_number}.json", f"metadata/plate_{plate_number}.json"):
                    if candidate in names:
                        plate = json.loads(zf.read(candidate).decode("utf-8", errors="replace"))
                        objects = plate.get("bbox_objects") if isinstance(plate, dict) else None
                        objects_listed = bool(objects)
                        footprint = _union_bbox(objects)
                        break
                max_z: float | None = None
                for candidate in (f"Metadata/plate_{plate_number}.gcode", f"metadata/plate_{plate_number}.gcode"):
                    if candidate in names:
                        info = zf.getinfo(candidate)
                        with zf.open(candidate) as member:
                            max_z = _scan_max_z(member, info.file_size)
                        if max_z is None and objects_listed:
                            with zf.open(candidate) as member:
                                max_z = _header_max_z(member.read(8192).decode("utf-8", errors="replace"))
                        break
                return footprint, max_z
        with open(path, "rb") as handle:
            max_z = _scan_max_z(handle, os.path.getsize(path))
        if max_z is None:
            with open(path, "rb") as handle:
                max_z = _header_max_z(handle.read(8192).decode("utf-8", errors="replace"))
        return None, max_z
    except Exception:  # noqa: BLE001 -- geometry is a courtesy; its absence is recorded, never invented
        logger.debug("plate geometry of %s not derivable", path, exc_info=True)
        return None, None


def _local_files_for(file_name: str) -> list[str]:
    """Local files that ARE the printer-side *file_name*, most useful first.

    A path that exists is itself.  Otherwise the slice ledger
    (``kiln.monitor_twin``) joins the printer-side name to the G-code Kiln
    sliced and the 3MF it wrapped -- the same join the Monitor's twin uses.
    """
    found: list[str] = []
    if file_name and os.path.isfile(file_name):
        found.append(file_name)
    try:
        from kiln.monitor_twin import sliced_entry_for

        entry = sliced_entry_for(file_name)
    except Exception:  # noqa: BLE001
        entry = None
    if entry:
        for key in ("output", "wrapped"):
            candidate = entry.get(key)
            if isinstance(candidate, str) and os.path.isfile(candidate) and candidate not in found:
                found.append(candidate)
    return found


def job_for_start(adapter: Any, file_name: str, *, plate_number: int | None = None) -> PlateJob:
    """The :class:`PlateJob` a print of *file_name* puts on the plate.

    Geometry from the first local file that yields it; ``None`` fields when
    none does.  Never raises.
    """
    footprint: list[float] | None = None
    max_z: float | None = None
    try:
        for path in _local_files_for(file_name):
            fp, mz = geometry_of(path, plate_number=int(plate_number or 1))
            footprint = footprint if footprint is not None else fp
            max_z = max_z if max_z is not None else mz
            if footprint is not None and max_z is not None:
                break
    except Exception:  # noqa: BLE001
        logger.debug("plate job geometry lookup failed", exc_info=True)
    return PlateJob(
        file=os.path.basename(str(file_name or "")) or str(file_name),
        footprint_mm=footprint,
        max_z_mm=max_z,
        printer_id=declared_model_of(adapter),
    )


def declared_model_of(adapter: Any) -> str | None:
    """The model *adapter* was declared with, lower-cased, or ``None``.

    The one accessor every motion door reads,
    :meth:`~kiln.printers.base.PrinterAdapter.declared_printer_model`, for
    every adapter alike; never the default printer's model.  A duck-typed
    object without the accessor is read by the same function, unbound.
    """
    try:
        accessor = getattr(adapter, "declared_printer_model", None)
        if callable(accessor):
            declared = accessor()
        else:
            from kiln.printers.base import PrinterAdapter

            declared = PrinterAdapter.declared_printer_model(adapter)
    except Exception:  # noqa: BLE001 -- a model Kiln cannot read is a model it does not record
        return None
    return str(declared or "").strip().lower() or None


def mark_occupied_by_start(
    adapter: Any, file_name: str, *, plate_number: int | None = None, beside: bool = False,
) -> None:
    """A print Kiln started: the plate now holds *file_name*.  Never raises.

    *beside* is a quiet start: the part joins what the record already holds
    instead of replacing it.
    """
    try:
        mark_occupied(
            adapter, job_for_start(adapter, file_name, plate_number=plate_number),
            source="kiln_started_print", keep_previous=beside,
        )
    except Exception:  # noqa: BLE001
        logger.debug("plate-state start note failed", exc_info=True)


# ---------------------------------------------------------------------------
# Clearance and the kiln-pro planner's door
# ---------------------------------------------------------------------------


def raise_clearance_mm(station: dict[str, Any] | None) -> float | None:
    """How high the vendor's own first raise lifts the head before it travels,
    read from the model's station record; ``None`` without a record.  A part
    on the plate at least this tall stands in the path of the very next move.
    """
    try:
        r = (station or {}).get("raise_before_travel")
        if not isinstance(r, dict):
            return None
        return float(r["probe_up_mm"]) - float(r["back_down_mm"])
    except (KeyError, TypeError, ValueError):
        return None


def plan_motion_around_plate(
    state: PlateState,
    station: dict[str, Any] | None,
    *,
    action: str,
    clearance_mm: float | None,
    printer_model: str | None = None,
) -> list[dict[str, Any]] | None:
    """kiln-pro's motion planner: in-process when it is installed, otherwise
    served by Kiln's servers for a machine this install has reported
    (:func:`kiln._pro_motion_bridge.around_plate`, free, the same door and
    allowance as a home or park plan); ``None`` when neither answers.

    The hook, not the planner.  Public Kiln refuses to move a head across a
    recorded part; kiln-pro (https://kiln3d.com) may know a path around it.
    Contract of ``kiln_pro.bridge.plan_motion_around_plate``:

    * inputs: ``record`` (this :class:`PlateState` as a dict -- status, the
      job's file / footprint / height, and the ``printer_id`` the print was
      STARTED on), ``station`` (the model's verified position record, or
      ``None``; its ``printer_id`` names the machine as it is declared NOW),
      ``action`` (``"home"`` or ``"park"``), ``clearance_mm`` (the vendor
      raise the part would have to clear);
    * output: a list of steps, each a dict with ``label``, ``you_will_see``,
      ``stops_when`` and ``gcode`` (a list of lines; ``leaves`` optional),
      run INSTEAD of Kiln's own sequence and reported as
      ``sequence_source: "kiln_pro_motion_plan"`` -- or ``None``, meaning
      no plan, and public Kiln refuses and asks the person as it would have.

    *printer_model* is the model the adapter is declared as now, resolved
    by the door that asks (the catalog key its own motion facts came
    from).  It travels to the planner as the station record's
    ``printer_id`` -- a station of its own when the door has none -- so
    the planner plans for the connected machine and refuses when the
    record's ``job.printer_id`` names another: a printer re-declared since
    the print started must not be moved by a plan for the old model.
    Without it the planner has only the record's word.

    What comes back is a plan, not a permission: the door reads every line
    against the part (:meth:`~kiln.printers.base.PrinterAdapter._detour_around_part`)
    before anything is sent.  Anything malformed, and anything raised,
    reads as ``None``.
    """
    try:
        from kiln_pro.bridge import plan_motion_around_plate as _pro_plan
    except ImportError:
        _pro_plan = None
    model = str(printer_model or "").strip()
    if model:
        station = {**(station if isinstance(station, dict) else {}), "printer_id": model}
    try:
        if _pro_plan is not None:
            plan = _pro_plan(record=state.to_dict(), station=station, action=action, clearance_mm=clearance_mm)
        else:
            from kiln._pro_motion_bridge import around_plate

            served_model = model or str((station or {}).get("printer_id") or "")
            plan = around_plate(state.to_dict(), printer_model=served_model, action=action, clearance_mm=clearance_mm)
    except Exception:  # noqa: BLE001 -- a planner fault is "no plan", never a motion
        logger.debug("the motion planner raised; refusing as without it", exc_info=True)
        return None
    if not isinstance(plan, list) or not plan:
        return None
    steps: list[dict[str, Any]] = []
    for raw in plan:
        if not isinstance(raw, dict):
            return None
        gcode = raw.get("gcode")
        if not all(isinstance(raw.get(k), str) and raw.get(k) for k in ("label", "you_will_see", "stops_when")):
            return None
        if not isinstance(gcode, list) or not all(isinstance(line, str) for line in gcode):
            return None
        leaves = raw.get("leaves") or []
        if not isinstance(leaves, list) or not all(isinstance(line, str) for line in leaves):
            return None
        steps.append({
            "label": raw["label"], "you_will_see": raw["you_will_see"], "stops_when": raw["stops_when"],
            "gcode": list(gcode), "leaves": list(leaves),
        })
    return steps
