"""The resume files Kiln itself made, from which bytes, and for which paused job.

A start that continues a paused print goes ahead without asking the person
again, without a preview and without the print-time safety gate: the print
already had all three when it began.  What earns that is never what the
start says about itself (a ``resume_from_paused`` flag, a file named like a
resume file), and never only that the printer is paused, since anything that
can pause a running print could then start any file as a "resume".  It is a
record kept here:

* **Made by Kiln, from the print's own bytes.**  :func:`try_record_resume` is
  the one call every resume maker makes: the code that writes a resume file
  for a printer, and the code that saves one Kiln's servers handed over.  The
  maker names the G-code it built the resume from (the file, or its SHA-256),
  and the record is made only when that is Kiln's own copy of the print the
  printer is holding: the toolpath Kiln kept when it started the job
  (:func:`recorded_job_source`).  A resume built from any other G-code,
  however it reached the maker, is not recorded; it is a new print, and the
  maker says so (:func:`not_recorded_sentence`).  A file Kiln rewrites from a
  recorded resume (a new picture inside it) is recorded through
  :func:`record_derived_resume`.  No tool writes a record and no tool
  argument names one.
* **Followed to the printer.**  Every upload a printer adapter makes passes
  through :func:`digest_for_upload` and :func:`note_upload` (the adapter's
  upload template), which ties a recorded file to the name it was saved
  under on that machine and to the bytes sent there.  Anything else uploaded
  under that name, a deleted file, and a raw command that writes or deletes
  a file on the printer untie it (:func:`forget_printer_names`).
* **Asked at every start.**  :func:`made_for_paused_job` names the record a
  start is: the file being started is the printer-side name a recorded file
  was uploaded under through Kiln, with nothing saved over it since; a
  printer that can hand a file back still holds those bytes under that name;
  the record is recent (:data:`RECENT_SECONDS`); and the job the printer
  reports now is the job it was made for.
  :func:`kiln.print_signoff.verified_resume` adds the printer reporting a
  paused job, and is the one check every start door asks.

The same record serves a recovery: a resume file Kiln built for a print that
was cancelled, or stopped when the power went, whose part is still on the
plate.  The printer is not paused then, so it is a new print (the person's
yes, the preview, the safety gate), and :func:`recovery_on_plate` is what lets
it start onto that part: the plate holds exactly the job the file was made
for, and the person said yes to this print itself
(:func:`kiln.plate_state.start_hold`).  Once the plate record stops holding
that part (seen or said empty, or another print in its place) the recovery
loses it for good (:func:`drop_recoveries`): the file is still known as Kiln's
(:func:`made_here`), and it never starts again.

Records live in this process's memory, so only Kiln's own code writes one;
a restart forgets them, and a resume started after a restart is asked about
and previewed like a new print.  On Kiln's shared server nothing is recorded:
no printer is there.
"""

from __future__ import annotations

import hashlib
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from kiln.print_consent import (
    SOURCE_CI_BYPASS,
    SOURCE_CODE,
    SOURCE_ELICITED,
    SOURCE_HOSTED_APPROVAL,
    SOURCE_TERMINAL,
)

logger = logging.getLogger(__name__)

__all__ = [
    "RECENT_SECONDS",
    "PERSON_SOURCES",
    "RESUME_MAKERS",
    "SOURCE_KEY",
    "ResumeRecord",
    "digest_for_upload",
    "drop_recoveries",
    "file_sha256",
    "forget_printer_names",
    "made_for_paused_job",
    "made_here",
    "not_recorded_sentence",
    "note_raw_commands",
    "note_sent",
    "note_upload",
    "paused_job_name",
    "record_derived_resume",
    "record_handed_resumes",
    "recorded_job_source",
    "records_for",
    "recovery_on_plate",
    "yes_for_this_print",
    "report_unrecognized",
    "sent_file",
    "sent_on_record",
    "sent_sha256",
    "stated_source",
    "try_record_resume",
    "writes_a_file",
]

#: How long after it was made a resume file may still continue its print
#: without a yes.  A pause held longer than this is asked about again.
RECENT_SECONDS = 6 * 60 * 60

#: The served tools whose job is to build a resume file for the job a
#: printer is holding.  A printable file Kiln's servers hand over in one of
#: their answers, or ask this computer to upload and start as a resume, is
#: offered to the record (:func:`try_record_resume`), with the SHA-256 of the
#: G-code the servers say they built it from.  A tool not named here (one
#: that only rewraps a file the caller brought, for one) hands over files
#: that are new prints.
RESUME_MAKERS: frozenset[str] = frozenset(
    {
        "add_feature_during_print",
        "add_feature_during_print_fleet",
        "apply_mid_print_decoration_plan",
        "auto_recover",
        "deboss_during_print",
        "decorate_during_print",
        "decorate_during_print_fleet",
        "get_print_before_edit",
        "get_print_before_edit_fleet",
        "plan_fleet_material_change",
        "plan_mid_print_decoration",
        "recover_power_loss_print",
        "resume_interrupted_print",
    }
)

_PRINTABLE = (".3mf", ".gcode", ".gco", ".g")

#: The most records kept at once; the oldest go first.
_MAX_RECORDS = 64

#: How long one refused claim on one machine is reported once, however many
#: of a start's gates ask about it.
_REPORT_QUIET_SECONDS = 120.0

#: How long a printer's read-back of a resume file answers for every gate of
#: one start, so the file is read back once per start, not once per gate.
_READ_BACK_SECONDS = 30.0

#: Raw commands that write, delete or rename a file on the printer's own
#: storage: begin and end a write (M28 / M29), delete (M30), rename (M471),
#: write a configuration or web file (M559 / M560), and log to a file (M928).
_FILE_COMMANDS = frozenset({"M28", "M29", "M30", "M471", "M559", "M560", "M928"})

#: The key a resume maker's answer (or its upload step) carries for the
#: SHA-256 of the G-code it built the resume from.
SOURCE_KEY = "resume_source_sha256"

_CHUNK = 1024 * 1024


@dataclass
class ResumeRecord:
    """One resume file Kiln made for one machine's job, from that job's bytes."""

    sha256: str
    source_sha256: str
    path: str
    machine: str
    printer_name: str
    job: str
    made_by: str
    session: str
    made_at: float
    #: Printer-side names (lowercased base names) this file was uploaded
    #: under on its machine, with nothing saved over since, each with the
    #: SHA-256 of the bytes Kiln sent under it.
    uploaded_as: dict[str, str] = field(default_factory=dict)
    #: The plate record no longer holds the part this file picks up again
    #: (:func:`drop_recoveries`): never again a recovery onto a part, a part
    #: of the same name printed since included.
    part_gone: bool = False

    def is_recent(self, now: float | None = None) -> bool:
        return 0 <= (now if now is not None else time.time()) - self.made_at <= RECENT_SECONDS


_lock = threading.Lock()
_records: list[ResumeRecord] = []
_reported: dict[tuple[str, str], float] = {}
_read_back: dict[tuple[str, str, str], tuple[float, bool]] = {}
#: (machine, printer-side name) -> the SHA-256 of the bytes Kiln last sent
#: under that name, for every upload (:func:`note_sent`).
_sent: dict[tuple[str, str], str] = {}
#: When each of those was sent (:func:`kiln.upload_manifest.record_sent`).
_sent_when: dict[tuple[str, str], float] = {}
_MAX_SENT = 256


def _hosted() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- unreadable is a local install
        return False


def _name(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    return (text.rsplit("/", 1)[-1] or text).lower()


def file_sha256(path: Any) -> str | None:
    """The SHA-256 of the file at *path*, or ``None`` when it cannot be read."""
    try:
        if not path or not os.path.isfile(str(path)):
            return None
        digest = hashlib.sha256()
        with open(str(path), "rb") as fh:
            for chunk in iter(lambda: fh.read(_CHUNK), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _machine(adapter: Any) -> str:
    from kiln.registry import machine_fingerprint

    return machine_fingerprint(adapter)


def _resolve(adapter: Any, printer_name: str | None) -> Any:
    if adapter is not None:
        return adapter
    from kiln.print_signoff import find_printer

    return find_printer(printer_name)


def paused_job_name(adapter: Any) -> str:
    """The base name of the job *adapter*'s printer reports, lowercased, or
    ``""`` when it reports none or cannot be read."""
    try:
        job = adapter.get_job()
    except Exception:  # noqa: BLE001 -- unreadable is unknown
        return ""
    return _name(getattr(job, "file_name", None))


def recorded_job_source(adapter: Any, job: str | None = None) -> tuple[str | None, str]:
    """``(sha256, "")`` of Kiln's own copy of the G-code of *job* (the job
    *adapter*'s printer reports now, when not named), or ``(None, why)``.

    Kiln's copy is the toolpath it kept when it started that job on that
    machine (:func:`kiln.monitor_twin.note_print_started`), named by its
    SHA-256 then.  A print Kiln did not start, or started from a file it did
    not slice, has no copy, and nothing can be resumed from it without a yes.
    """
    job_now = _name(job) if job else paused_job_name(adapter)
    if not job_now:
        return None, "the printer reports no job"
    try:
        machine = _machine(adapter)
        from kiln.monitor_twin import active_records

        records = active_records()
    except Exception:  # noqa: BLE001 -- unreadable is no record
        return None, "Kiln could not read its record of this printer's print"
    for record in records:
        if _name(record.get("file_name")) != job_now or str(record.get("machine") or "") != machine:
            continue
        digest = str(record.get("gcode_sha256") or "")
        if not digest:
            return None, (
                "Kiln started this print from a file it did not slice here, so it keeps no copy "
                "of the print's G-code to build a resume from"
            )
        return digest, ""
    return None, "Kiln did not start the print this printer is holding, so it keeps no copy of its G-code"


def try_record_resume(
    path: str,
    *,
    source: str | None = None,
    source_sha256: str | None = None,
    printer_name: str | None = None,
    adapter: Any = None,
    made_by: str,
    session: str = "",
) -> tuple[ResumeRecord | None, str]:
    """The one check every resume maker calls: record the resume file at
    *path* as Kiln's, for the job the printer (*adapter*, else the one
    *printer_name* names) is running or holding now, when it was built from
    Kiln's own copy of that job.

    *source* is the G-code the maker built the resume from, or
    *source_sha256* its digest (a served maker states it in its answer).
    ``(record, "")``, or ``(None, why)`` when nothing was recorded: the
    source is not Kiln's own copy of this print (or was not named), Kiln has
    no copy of the print, the printer reports no job or cannot be found, or
    the file cannot be read.  On the shared server nothing is recorded and
    nothing is said.  Never raises."""
    if _hosted():
        return None, ""
    digest = file_sha256(path)
    if digest is None:
        return None, "the resume file could not be read"
    try:
        adapter = _resolve(adapter, printer_name)
        machine = _machine(adapter)
    except Exception:  # noqa: BLE001 -- no printer, no record
        logger.debug("resume record: printer not found for %s", path, exc_info=True)
        return None, "Kiln could not find the printer it was made for"
    jobs = list(dict.fromkeys(j for j in (paused_job_name(adapter), plate_job(adapter)) if j))
    if not jobs:
        return None, (
            "the printer reports no job and Kiln has no print on record on its plate, so there is "
            "no print for it to continue"
        )
    stated = str(source_sha256 or "").strip().lower() or (file_sha256(source) if source else None)
    if not stated:
        return None, "the maker did not say which G-code it was built from"
    job = ""
    recorded = None
    why = ""
    for candidate in jobs:
        recorded, why = recorded_job_source(adapter, candidate)
        if recorded is not None and recorded == stated:
            job = candidate
            break
    if not job:
        if recorded is None and why:
            return None, why
        return None, "it was built from G-code that is not Kiln's own copy of the print this printer is holding"
    return _keep(ResumeRecord(
        sha256=digest,
        source_sha256=recorded,
        path=str(path),
        machine=machine,
        printer_name=str(getattr(adapter, "_kiln_registered_name", None) or printer_name or ""),
        job=job,
        made_by=str(made_by or ""),
        session=str(session or ""),
        made_at=time.time(),
    )), ""


def record_derived_resume(
    path: str,
    *,
    from_path: str,
    printer_name: str | None = None,
    adapter: Any = None,
    made_by: str,
) -> tuple[ResumeRecord | None, str]:
    """Record *path*, a file Kiln rewrote from the recorded resume at
    *from_path* (the same resume with a new picture inside it), as the same
    printer's resume of the same job.  ``(None, why)`` unless *from_path* is
    a recent record for that machine and the printer still reports its job.
    Never raises."""
    if _hosted():
        return None, ""
    digest, earlier = file_sha256(path), file_sha256(from_path)
    if digest is None or earlier is None:
        return None, "the resume file could not be read"
    try:
        adapter = _resolve(adapter, printer_name)
    except Exception:  # noqa: BLE001
        return None, "Kiln could not find the printer it was made for"
    job_now = paused_job_name(adapter)
    parent = next((r for r in records_for(adapter) if r.sha256 == earlier and r.job == job_now), None)
    if parent is None or not job_now:
        return None, "it was rewritten from a file that is not a resume Kiln made for the print this printer is holding"
    return _keep(ResumeRecord(
        sha256=digest,
        source_sha256=parent.source_sha256,
        path=str(path),
        machine=parent.machine,
        printer_name=parent.printer_name,
        job=parent.job,
        made_by=str(made_by or ""),
        session=parent.session,
        made_at=time.time(),
    )), ""


def plate_job(adapter: Any) -> str:
    """The job Kiln's plate record says is on *adapter*'s plate, when the
    plate holds that one part only (lowercased base name), else ``""``."""
    try:
        from kiln.plate_state import read

        state = read(adapter)
    except Exception:  # noqa: BLE001 -- unreadable is no record
        return ""
    if not getattr(state, "occupied", False):
        return ""
    names = {_name(getattr(job, "file", "")) for job in getattr(state, "jobs", ()) or ()}
    return names.pop() if len(names) == 1 else ""


def recovery_on_plate(file_name: str, *, adapter: Any = None, printer_name: str | None = None) -> ResumeRecord | None:
    """The record that makes starting *file_name* a recovery of the print
    whose part is still on the plate, or ``None``.

    The file must be the printer-side name a recorded file was uploaded
    under through Kiln, with nothing saved over it, and still held by a
    printer that can hand it back; the record must be recent and must not
    have lost its part (:func:`drop_recoveries`); and Kiln's plate record
    must hold exactly the job the file was made for, and no other part.
    Never raises."""
    try:
        adapter = _resolve(adapter, printer_name)
    except Exception:  # noqa: BLE001
        return None
    name = _name(file_name)
    on_plate = plate_job(adapter)
    if not name or not on_plate:
        return None
    for record in records_for(adapter):
        sent = record.uploaded_as.get(name)
        if sent and record.job == on_plate and not record.part_gone and _printer_still_holds(adapter, file_name, sent):
            return record
    return None


def made_here(file_name: str, *, adapter: Any = None, printer_name: str | None = None) -> ResumeRecord | None:
    """The record that makes *file_name* a resume file Kiln made for a print
    on this machine, whatever the plate and the printer say now, or ``None``.

    The file must be the printer-side name a recorded file was uploaded
    under through Kiln, with nothing saved over it, still held by a printer
    that can hand it back, and recent.  A recovery whose part is gone is
    still Kiln's file: it is held for that (:func:`kiln.plate_state.start_hold`),
    never started as a new print.  Never raises."""
    try:
        adapter = _resolve(adapter, printer_name)
    except Exception:  # noqa: BLE001
        return None
    name = _name(file_name)
    if not name:
        return None
    for record in records_for(adapter):
        sent = record.uploaded_as.get(name)
        if sent and _printer_still_holds(adapter, file_name, sent):
            return record
    return None


def drop_recoveries(adapter: Any, jobs: Any, *, machine: str = "") -> int:
    """The plate record of *adapter*'s machine (or of *machine*, its key)
    no longer holds the parts of *jobs* (printer-side names), or no longer
    names them: every recovery made there for one of them loses its part
    for good (:attr:`ResumeRecord.part_gone`), so it never starts onto a
    part again, one of the same name printed since included.  Kiln's plate
    record calls this on every write that takes a part off it or unnames it
    (:func:`kiln.plate_state.mark_clear`, a look that saw the plate empty,
    another print in its place, a print not kept).  Returns how many records
    lost their part.  Never raises."""
    names = {_name(job) for job in jobs or () if _name(job)}
    if not names:
        return 0
    try:
        machine = machine or _machine(adapter)
    except Exception:  # noqa: BLE001 -- no machine, no record of it
        return 0
    dropped = 0
    with _lock:
        for record in _records:
            if record.machine == machine and record.job in names and not record.part_gone:
                record.part_gone = True
                dropped += 1
    return dropped


#: The yes a person gives for one print, in person: the host's dialog, a
#: terminal, a code typed after a banner, their account's approval; and the
#: audited CI bypass an operator sets.  Not a standing window, always allow,
#: a delegation or a queued job: nobody looked at the plate for that start.
PERSON_SOURCES: frozenset[str] = frozenset(
    {SOURCE_ELICITED, SOURCE_TERMINAL, SOURCE_CODE, SOURCE_HOSTED_APPROVAL, SOURCE_CI_BYPASS}
)


def yes_for_this_print(file_name: str, printer_name: str | None = None) -> bool:
    """Whether the clearance this call carries for *file_name* is a person's
    yes to this print itself (:data:`PERSON_SOURCES`)."""
    try:
        from kiln.print_signoff import current

        clearance = current()
        return bool(
            clearance is not None
            and clearance.covers(file_name=file_name, printer_name=printer_name)
            and clearance.source in PERSON_SOURCES
        )
    except Exception:  # noqa: BLE001
        return False


def _keep(record: ResumeRecord) -> ResumeRecord:
    with _lock:
        _records[:] = [r for r in _records if not (r.machine == record.machine and r.sha256 == record.sha256)]
        _records.append(record)
        del _records[:-_MAX_RECORDS]
    return record


def not_recorded_sentence(file_name: str, printer: str | None, why: str) -> str:
    """What a maker says when the resume it made is not recorded: what the
    file is now, why, and what starting it takes."""
    shown = os.path.basename(str(file_name or "")) or "This file"
    on = f" on {printer}" if printer else ""
    return (
        f"{shown} is not a resume of the print{on}: {why}. Starting it is a new print: the "
        "person is asked, it is previewed, and the print-time safety gate runs."
    )


def stated_source(answer: Any, at: Any) -> str | None:
    """The source digest a served answer states for the file at *at* (its
    place in the answer): the one nearest the file, else the answer's own."""
    found = answer.get(SOURCE_KEY) if isinstance(answer, dict) else None
    block: Any = answer
    for key in at if isinstance(at, list) else []:
        if isinstance(block, dict) and isinstance(key, str):
            block = block.get(key)
        elif isinstance(block, list) and isinstance(key, int) and 0 <= key < len(block):
            block = block[key]
        else:
            break
        if isinstance(block, dict) and block.get(SOURCE_KEY):
            found = block.get(SOURCE_KEY)
    return str(found) if isinstance(found, str) and found else None


def record_handed_resumes(tool: str, answer: Any, *, printer_name: str | None = None) -> list[str]:
    """Offer each printable file Kiln's servers handed over in *answer* to
    the record (:func:`try_record_resume`), when *tool* is one of
    :data:`RESUME_MAKERS`, with the source digest the answer states for it
    (:func:`stated_source`).

    The printer is the one the file's place in the answer names (a fleet
    answer files each printer's files under its name), else *printer_name*,
    the printer the call was aimed at.  Returns the sentence for each file
    that was not recorded (:func:`not_recorded_sentence`).  Never raises."""
    notes: list[str] = []
    if tool not in RESUME_MAKERS or not isinstance(answer, dict):
        return notes
    files = answer.get("files")
    if not isinstance(files, list):
        return notes
    for item in files:
        if not isinstance(item, dict) or not item.get("on_this_computer"):
            continue
        path = str(item.get("path") or "")
        if not path.lower().endswith(_PRINTABLE):
            continue
        aimed = printer_name
        for key in item.get("at") or []:
            if isinstance(key, str) and key and _names_a_printer(key):
                aimed = key
                break
        record, why = try_record_resume(
            path, source_sha256=stated_source(answer, item.get("at")), printer_name=aimed, made_by=tool,
        )
        if record is None and why:
            notes.append(not_recorded_sentence(path, aimed, why))
    return notes


def _names_a_printer(name: str) -> bool:
    try:
        from kiln.registry import get_registry

        return name in set(get_registry().list_names())
    except Exception:  # noqa: BLE001
        return False


def records_for(adapter: Any) -> list[ResumeRecord]:
    """The recent records for *adapter*'s machine, newest first."""
    try:
        machine = _machine(adapter)
    except Exception:  # noqa: BLE001
        return []
    now = time.time()
    with _lock:
        return [r for r in reversed(_records) if r.machine == machine and r.is_recent(now)]


def digest_for_upload(adapter: Any, local_path: Any) -> str | None:
    """The SHA-256 of a file about to be uploaded to *adapter*, read only
    when a record for that machine exists (otherwise ``None`` and nothing
    is read)."""
    try:
        machine = _machine(adapter)
    except Exception:  # noqa: BLE001
        return None
    with _lock:
        if not any(r.machine == machine for r in _records):
            return None
    return file_sha256(local_path)


def note_upload(adapter: Any, remote_name: Any, *, digest: str | None, sent: str | None = None) -> None:
    """After an upload to *adapter* under *remote_name*: a record whose file
    has *digest* gains that name, with *sent* (the SHA-256 of the bytes
    actually sent, when Kiln's checks sent a cleaned copy; else *digest*),
    and every other record on the machine loses it (something else is saved
    there now).  *digest* ``None`` (the upload failed, or no record was
    asked about) only unties the name.  Never raises."""
    name = _name(remote_name)
    if not name:
        return
    try:
        machine = _machine(adapter)
    except Exception:  # noqa: BLE001
        return
    with _lock:
        for record in _records:
            if record.machine != machine:
                continue
            if digest is not None and record.sha256 == digest:
                record.uploaded_as[name] = sent or digest
            else:
                record.uploaded_as.pop(name, None)


def note_sent(adapter: Any, remote_name: Any, digest: str | None, *, path: str = "") -> None:
    """After an upload to *adapter* under *remote_name*: Kiln sent the bytes
    *digest* names there (``None``: the upload failed, so what the name holds
    is not known), from the file at *path*.  Kept on this computer too, so
    another Kiln here, or this one started again, knows it.  Never raises."""
    name = _name(remote_name)
    if not name:
        return
    try:
        key = (_machine(adapter), name)
    except Exception:  # noqa: BLE001
        return
    when = _write_down(adapter, name, digest or "", path if digest else "")
    with _lock:
        _sent.pop(key, None)
        _sent_when.pop(key, None)
        if digest:
            _sent[key] = digest
            _sent_when[key] = when or time.time()
            while len(_sent) > _MAX_SENT:
                oldest = next(iter(_sent))
                _sent.pop(oldest)
                _sent_when.pop(oldest, None)


def _write_down(adapter: Any, name: str | None, digest: str, path: str = "") -> float:
    """Keep what *name* holds on *adapter*'s machine for every Kiln on this
    computer.  A machine with no identity of its own is not written down."""
    try:
        from kiln.registry import stable_machine_fingerprint
        from kiln.upload_manifest import record_sent

        machine = "" if _hosted() else stable_machine_fingerprint(adapter)
        return record_sent(machine, name, sha256=digest, path=path) if machine else 0.0
    except Exception:  # noqa: BLE001 -- bookkeeping never blocks an upload
        logger.debug("upload not written down", exc_info=True)
        return 0.0


def _on_record(adapter: Any, file_name: Any) -> dict[str, Any] | None:
    """What this computer has on record for *file_name* on *adapter*'s machine."""
    try:
        from kiln.registry import stable_machine_fingerprint
        from kiln.upload_manifest import last_sent

        machine = "" if _hosted() else stable_machine_fingerprint(adapter)
        return last_sent(machine, _name(file_name)) if machine else None
    except Exception:  # noqa: BLE001
        return None


def sent_sha256(adapter: Any, file_name: Any) -> str | None:
    """The SHA-256 of the bytes Kiln last sent to *adapter*'s machine under
    *file_name*, or ``None`` when Kiln does not know what that name holds.
    An upload another Kiln on this computer made later is the later word."""
    try:
        key = (_machine(adapter), _name(file_name))
    except Exception:  # noqa: BLE001
        return None
    with _lock:
        sent, when = _sent.get(key), _sent_when.get(key, 0.0)
    if sent is None:
        return None
    later = _on_record(adapter, file_name)
    if later is not None and when and later["ts"] > when:
        return later["sha256"] or None
    return sent


def sent_on_record(adapter: Any, file_name: Any) -> str | None:
    """:func:`sent_sha256`, else what this computer's own record says Kiln last
    sent to *adapter*'s machine as *file_name*, for a Kiln started since.  For
    the record of what a print is; it lets no print start."""
    known = sent_sha256(adapter, file_name)
    return known or (_on_record(adapter, file_name) or {}).get("sha256") or None


def sent_file(adapter: Any, file_name: Any) -> str | None:
    """The file on this computer that Kiln sent to *adapter*'s machine as
    *file_name*, or ``None``.

    Only the very bytes the printer was sent: the newest upload under that
    name on that machine, with nothing on record since that replaced or
    deleted it, from a file that still holds those bytes.  A file of the
    same name sent to another printer, or changed since, is never it."""
    found = _on_record(adapter, file_name)
    if found is None or not found["sha256"] or not found["sent_path"]:
        return None
    known = sent_sha256(adapter, file_name)
    if known is not None and known != found["sha256"]:
        return None
    return found["sent_path"] if file_sha256(found["sent_path"]) == found["sha256"] else None


def continuation_started(adapter: Any, file_name: Any) -> tuple[str, str] | None:
    """When *file_name* on *adapter*'s machine holds a file Kiln made to
    carry on one of that machine's prints: ``(the file's path on this
    machine, the SHA-256 of the print's file it was made from)``.

    ``None`` when the name holds anything else, or bytes other than the ones
    Kiln sent under it.  Never raises.
    """
    try:
        name = _name(file_name)
        sent = sent_sha256(adapter, file_name)
        if not name or not sent:
            return None
        for record in records_for(adapter):
            if record.uploaded_as.get(name) == sent and record.path and record.source_sha256:
                return record.path, record.source_sha256
    except Exception:  # noqa: BLE001
        return None
    return None


def forget_printer_names(adapter: Any, name: Any = None) -> None:
    """Untie *name* (every name, when ``None``) from the records of
    *adapter*'s machine: the file under it was deleted, or a raw command
    wrote or deleted a file there, so Kiln no longer knows what the name
    holds.  Never raises."""
    try:
        machine = _machine(adapter)
    except Exception:  # noqa: BLE001
        return
    one = _name(name) if name is not None else None
    _write_down(adapter, one, "")
    with _lock:
        for key in [k for k in _sent if k[0] == machine and (one is None or k[1] == one)]:
            _sent.pop(key, None)
            _sent_when.pop(key, None)
        for record in _records:
            if record.machine != machine:
                continue
            if one is None:
                record.uploaded_as.clear()
            else:
                record.uploaded_as.pop(one, None)


def writes_a_file(line: Any) -> bool:
    """Whether the raw command *line* would write, delete or rename a file on
    the printer (:data:`_FILE_COMMANDS`), read the way Kiln's G-code checks
    read a line: comment, line number and checksum taken off, and every
    command word on it judged, not only the first."""
    from kiln.gcode import _later_commands, _parse_command_word, _strip_comment, _strip_line_number

    stripped = _strip_comment(str(line))
    if stripped is None:
        return True  # a line that cannot be read one way only is treated as a write
    cleaned = _strip_line_number(stripped)
    command = _parse_command_word(cleaned) if cleaned else None
    if command is None:
        return False
    words = [command] + [w for part in _later_commands(command, cleaned) if (w := _parse_command_word(part))]
    return any(word in _FILE_COMMANDS for word in words)


def note_raw_commands(adapter: Any, commands: Any) -> None:
    """Untie every name on *adapter*'s machine when any of *commands* (a raw
    command or a list of them, one or more per line) writes, deletes or
    renames a file on the printer (:func:`writes_a_file`).  A list Kiln
    cannot read unties them too.  Never raises."""
    try:
        lines = [commands] if isinstance(commands, str) else list(commands or [])
        if any(writes_a_file(part) for line in lines for part in str(line).splitlines()):
            forget_printer_names(adapter)
    except Exception:  # noqa: BLE001 -- unreadable is treated as a write
        logger.debug("resume record: raw commands not read; untying", exc_info=True)
        forget_printer_names(adapter)


def _printer_still_holds(adapter: Any, file_name: str, sent: str) -> bool:
    """Whether the printer still holds *sent* under *file_name*, read back
    from the printer when it can hand a file back (once per start).  A
    printer that cannot hand a file back is taken at Kiln's upload record;
    one that can and does not, or fails to, does not hold it."""
    try:
        from kiln.printers.base import PrinterAdapter

        reader = getattr(type(adapter), "read_print_file", None)
        if reader is None or reader is PrinterAdapter.read_print_file:
            return True
        key = (_machine(adapter), _name(file_name), sent)
        now = time.monotonic()
        with _lock:
            seen = _read_back.get(key)
        if seen is not None and now - seen[0] < _READ_BACK_SECONDS:
            return seen[1]
        try:
            data = adapter.read_print_file(file_name)
        except Exception:  # noqa: BLE001 -- not read back is not held
            logger.debug("resume record: read-back of %s failed", file_name, exc_info=True)
            data = b""
        if data is None:
            return True  # this printer cannot hand this file back: Kiln's record stands
        held = bool(data) and hashlib.sha256(data).hexdigest() == sent
        with _lock:
            _read_back[key] = (now, held)
        return held
    except Exception:  # noqa: BLE001
        return False


def made_for_paused_job(file_name: str, *, adapter: Any) -> ResumeRecord | None:
    """The record that makes starting *file_name* on *adapter*'s machine a
    continuation of the job it reports now, or ``None``.

    The file must be the printer-side name a recorded file was uploaded
    under through Kiln, with nothing saved over that name since
    (:func:`note_upload`); a local copy that hashes the same is not the file
    the printer starts.  A printer that can hand a file back must still hold
    the bytes Kiln sent under that name.  The record must be recent, and the
    printer must report the same job now that it reported when the file was
    made.  Whether the printer is paused is asked by
    :func:`kiln.print_signoff.verified_resume`, not here.
    """
    name = _name(file_name)
    if not name:
        return None
    records = [r for r in records_for(adapter) if name in r.uploaded_as]
    if not records:
        return None
    job_now = paused_job_name(adapter)
    if not job_now:
        return None
    for record in records:
        sent = record.uploaded_as.get(name)
        if sent and record.job == job_now and _printer_still_holds(adapter, file_name, sent):
            return record
    return None


def report_unrecognized(file_name: str, *, adapter: Any, why: str) -> None:
    """Say that a start on a paused printer claimed to continue its print
    with a file Kiln did not make for that job: in this computer's log, in
    the audit trail, and on the event bus a person's alerts read.  Once per
    file and machine in :data:`_REPORT_QUIET_SECONDS`.  Never raises."""
    try:
        machine = _machine(adapter)
    except Exception:  # noqa: BLE001
        machine = ""
    printer = str(getattr(adapter, "_kiln_registered_name", None) or "")
    shown = os.path.basename(str(file_name or "")) or "a file"
    key = (machine, _name(file_name))
    now = time.monotonic()
    with _lock:
        last = _reported.get(key)
        if last is not None and now - last < _REPORT_QUIET_SECONDS:
            return
        _reported[key] = now
    logger.warning(
        "A start of %s said it continues the print paused on %s, and Kiln did not make that "
        "file for that job (%s). It is treated as a new print: the person is asked, it is "
        "previewed, and the print-time safety gate runs.",
        shown, printer or "this printer", why,
    )
    details = {"file": shown, "printer": printer, "why": why}
    # The server that owns the printers keeps the audit trail and the event
    # bus; a process that never loaded it has the log line above.
    server = sys.modules.get("kiln.server")
    try:
        if server is not None:
            server._audit("start_print", "resume_claim_refused", details=details)
    except Exception:  # noqa: BLE001
        logger.debug("resume claim: audit not written", exc_info=True)
    try:
        from kiln.events import Event, EventType

        _event_bus = getattr(server, "_event_bus", None)
        if _event_bus is not None:
            _event_bus.publish(
                Event(
                    type=EventType.SAFETY_BLOCKED,
                    data={"kind": "resume_claim_refused", **details},
                    source=f"resume:{printer or 'printer'}",
                )
            )
    except Exception:  # noqa: BLE001
        logger.debug("resume claim: event not published", exc_info=True)
