"""Public-Kiln -> kiln-pro bridge for one question: what is there to say
about ironing this sliced file?

Kiln's notes on ironing come from Kiln's servers (https://kiln3d.com) for a
signed-in Kiln account; some of them are part of Kiln Pro, and the reply
names it once.  The fleet report asks the same of a whole print queue
(:func:`queue_ironing`), which is part of Kiln Business.  For a slice that
irons, this sends the filament's material, the surfaces ironed and the
file's own ironing passes (:mod:`kiln.ironing_passes`), and puts the
sentences it gets back on the slice's reply.  The slicer's ironing settings
are never changed.

A call with no notes -- offline, signed out, the servers silent or saying
no -- leaves the slice as it is and says why in one line.  Nothing is
refused for it, and nothing is kept on this computer.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from kiln.cli_command import kiln_command

logger = logging.getLogger(__name__)

#: The hosted door for one slice, and the one for a whole print queue.
WIRE_TOOL = "ironing_advice"
QUEUE_WIRE_TOOL = "ironing_queue_report"
#: How long a slice waits for the notes, in seconds.
TIMEOUT_S = 3.0
#: After Kiln's servers did not answer, how long slices go without asking.
SERVICE_BACKOFF_S = 300.0
#: The most ironed layers sent in one ask.
MAX_PASSES = 5000

_service_down_until = 0.0

#: Said to an install that has never signed in.
FREE_ACCOUNT_ADDS = (
    "A free Kiln account adds Kiln's notes on ironing this part "
    f"(sign in with the `kiln_signin` tool, or `{kiln_command('signin')}` in a terminal)"
)

__all__ = ["FREE_ACCOUNT_ADDS", "WIRE_TOOL", "note_ironing", "notes_for", "queue_ironing"]


def _sentences(value: Any) -> list[str]:
    return [s.strip() for s in value if isinstance(s, str) and s.strip()] if isinstance(value, list) else []


def _ask(tool: str = WIRE_TOOL, timeout_s: float = TIMEOUT_S, **payload: Any) -> Any:
    """Kiln's servers' answer to one ironing question (a dict that
    succeeded), or the :class:`kiln.served_answer.Miss` that says why there
    is none.  Never raises."""
    global _service_down_until
    from kiln import served_answer

    if time.monotonic() < _service_down_until:
        return served_answer.Miss("unanswered", "SERVER_UNREACHABLE", retry_after_s=_service_down_until - time.monotonic())
    try:
        import kiln.server as _srv

        answer = _srv._pro_api_call(tool, _timeout=timeout_s, _asked_by_user=False, **payload)
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("%s request failed", tool, exc_info=True)
        import kiln.server as _srv

        miss = served_answer.classify_transport_error(exc, host=getattr(_srv, "_HOSTED_KILN_API_URL", None))
        if miss.no_answer:
            _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        return miss
    if isinstance(answer, dict) and answer.get("success") is True:
        return answer
    miss = served_answer.classify_answer(answer) or served_answer.Miss("unanswered", detail="no notes in the answer")
    if miss.no_answer:
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
    return miss


def _plan_named(gated: Any) -> str:
    """The one line a reply names a plan with, its link after it; ``""``
    when the servers named none."""
    if not (isinstance(gated, dict) and isinstance(gated.get("says"), str)):
        return ""
    link = gated.get("upgrade_url")
    return f"{gated['says']} {link}" if isinstance(link, str) and link else gated["says"]


def notes_for(material: str, ironing_type: str, passes: list[tuple[float, float, float]]) -> dict[str, Any]:
    """Kiln's notes on one slice that irons: ``says`` (sentences, possibly
    none), ``upgrade_hint`` when the servers name a plan, and ``not_read``
    (one line) when no notes came back.  Never raises."""
    answer = _ask(material=material, ironing_type=ironing_type, passes=[list(p) for p in passes])
    if not isinstance(answer, dict):
        return _missed(answer)
    notes: dict[str, Any] = {"says": _sentences(answer.get("cautions")) + _sentences(answer.get("advice"))}
    hint = _plan_named(answer.get("advice_gated"))
    if hint:
        from kiln.tiers_and_terms import plan_offer

        hint = plan_offer("pro", "What to do about ironing on this part").nudge(hint)
    if hint:
        notes["upgrade_hint"] = hint
    return notes


def _missed(miss: Any) -> dict[str, Any]:
    from kiln import served_answer

    if served_answer.free_account_note(miss):
        return {"says": [], "not_read": FREE_ACCOUNT_ADDS}
    return {"says": [], "not_read": "Kiln's notes on ironing this part were left out. " + served_answer.clause(
        miss, feature="notes on ironing", cannot="say what ironing adds to this print", then="slice again",
    )}


#: Said when a file irons more layers than one ask carries.
TOO_MANY_LAYERS = "Kiln's notes on ironing this part were left out: it irons more layers than Kiln reads in one go."

#: The files a slice writes, and every print file a queued job may name.
_SLICE_OUTPUTS = (".gcode", ".gco", ".g", ".bgcode")
_PRINT_FILES = (*_SLICE_OUTPUTS, ".3mf")

#: How much of each end of a sliced file is read for its settings: the
#: slicers write their settings block at the start or the end.
_SETTINGS_WINDOW = 1024 * 1024


def _head_and_tail(path: str) -> str:
    """The start and end of the file at *path*, where its settings are, as
    text: the whole file when it is small."""
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(0)
        if size <= 2 * _SETTINGS_WINDOW:
            return fh.read().decode("utf-8", errors="replace")
        head = fh.read(_SETTINGS_WINDOW)
        fh.seek(size - _SETTINGS_WINDOW)
        return (head + b"\n" + fh.read(_SETTINGS_WINDOW)).decode("utf-8", errors="replace")


def _ironing_in(path: str) -> tuple[str, list[tuple[float, float, float]]] | None:
    """The surfaces the print file at *path* irons and its ironing passes;
    ``None`` for a file that does not iron.

    :raises ValueError: the file's printed lines cannot be read.
    """
    from pathlib import Path

    from kiln import binary_gcode
    from kiln.ironing_passes import ironing_passes, ironing_type_of
    from kiln.slicer_receipt import _settings_in

    if not str(path).lower().endswith(_PRINT_FILES):
        raise ValueError("not a print file")
    with binary_gcode.text_file(path) as text_path:
        if not text_path:
            raise ValueError("the printed lines cannot be read")
        kind = ironing_type_of(_settings_in(_head_and_tail(text_path)))
        if not kind:
            return None
        passes = ironing_passes(Path(text_path).read_text(encoding="utf-8", errors="replace"))
    return (kind, passes) if passes else None


def note_ironing(result: Any) -> None:
    """Put Kiln's notes on *result* (a slice that succeeded) when its file
    irons: ``result.ironing`` gets the surfaces ironed and the notes.  A file
    that does not iron, or cannot be read, is left alone.  Never raises."""
    try:
        path = getattr(result, "output_path", None)
        if not path or not str(path).lower().endswith(_SLICE_OUTPUTS):
            return
        found = _ironing_in(str(path))
        if found is None:
            return
        kind, passes = found
        if len(passes) > MAX_PASSES:
            result.ironing = {"surfaces": kind, "says": [], "not_read": TOO_MANY_LAYERS}
            return
        filament = getattr(result, "filament", None)
        # The filament as the person or the printer named it ("Wood PLA"),
        # never only the density table's row it was weighed by ("PLA").
        material = str(
            getattr(filament, "as_named", "") or getattr(filament, "filament_type", "")
            or getattr(filament, "material", "") or ""
        )
        result.ironing = {"surfaces": kind, **notes_for(material, kind, passes)}
    except Exception:  # noqa: BLE001 -- a note never fails a slice
        logger.debug("ironing notes not added", exc_info=True)


#: The most queued jobs' files one fleet report reads, how long it spends
#: reading them (seconds), the most ironed layers it sends for the whole
#: queue, and how long it waits for the answer (seconds).
MAX_QUEUE_FILES = 40
QUEUE_READ_BUDGET_S = 20.0
MAX_QUEUE_PASSES = 20_000
QUEUE_TIMEOUT_S = 8.0

NO_COPY_HERE = "Kiln has no copy of this file on this computer, so its ironing was not read."
LINES_UNREAD = "Kiln could not read this file's printed lines, so its ironing was not read."
TOO_MANY_LAYERS_IN_JOB = "This job irons more layers than Kiln reads in one go, so it was left out."
QUEUE_ASK_FULL = "This report had already read as much ironing as it sends in one go, so this job was left out."


def _now() -> float:
    return time.monotonic()


def _copy_on_this_computer(file_name: str) -> str | None:
    """The print file behind a queued job's *file_name* on this computer:
    the file itself, else the copy Kiln sliced under that name."""
    import os

    if file_name and os.path.isfile(file_name):
        return file_name
    from kiln.monitor_twin import sliced_entry_for

    entry = sliced_entry_for(file_name) or {}
    for key in ("output", "wrapped"):
        path = entry.get(key)
        if isinstance(path, str) and path and os.path.isfile(path):
            return path
    return None


def queue_ironing(jobs: list[Any]) -> dict[str, Any] | None:
    """What ironing adds across *jobs* (the queued print jobs), for the fleet
    report; ``None`` for an empty queue.

    Each job's file is read on this computer for its own ironing passes, and
    Kiln's servers are asked once for the jobs that iron; file names stay
    here.  The block: ``jobs_queued``, ``jobs_read`` (jobs whose ironing was
    read, ironing or not), ``says`` (sentences for the whole queue), ``jobs``
    (each ironing job's own notes, with the printer it is queued for),
    ``not_read`` (jobs whose ironing was not read or was left out, and why),
    ``left_unread`` when the queue is longer than one report reads or takes
    too long to read, and ``not_answered`` (one line) when no answer came
    back.  The queue is never changed.
    """
    import os

    from kiln.loaded_plastic import plastic_of_job

    queued = list(jobs or [])
    if not queued:
        return None
    block: dict[str, Any] = {"jobs_queued": len(queued), "jobs_read": 0, "says": []}
    not_read: list[dict[str, str]] = []
    sent: list[dict[str, Any]] = []
    named: list[dict[str, str]] = []
    found_in: dict[str, Any] = {}
    read_until = _now() + QUEUE_READ_BUDGET_S
    passes_sent = 0
    looked_at = 0
    for job in queued[:MAX_QUEUE_FILES]:
        if looked_at and _now() > read_until:
            break
        looked_at += 1
        file_name = str(getattr(job, "file_name", "") or "")
        who = {"job_id": str(getattr(job, "id", "") or ""), "file_name": os.path.basename(file_name)}
        printer = getattr(job, "printer_name", None)
        if isinstance(printer, str) and printer.strip():
            who["printer"] = printer.strip()
        try:
            path = _copy_on_this_computer(file_name)
            if not path:
                not_read.append({**who, "why": NO_COPY_HERE})
                continue
            if path not in found_in:
                found_in[path] = _ironing_in(path)
            found = found_in[path]
        except Exception:  # noqa: BLE001 -- a file that cannot be read is named, never guessed
            logger.debug("queued file not read for ironing", exc_info=True)
            not_read.append({**who, "why": LINES_UNREAD})
            continue
        if found is None:
            block["jobs_read"] += 1
            continue
        kind, passes = found
        if len(passes) > MAX_PASSES:
            not_read.append({**who, "why": TOO_MANY_LAYERS_IN_JOB})
            continue
        if passes_sent + len(passes) > MAX_QUEUE_PASSES:
            not_read.append({**who, "why": QUEUE_ASK_FULL})
            continue
        passes_sent += len(passes)
        block["jobs_read"] += 1
        try:
            material = plastic_of_job(file_name, getattr(job, "metadata", None)) or ""
        except Exception:  # noqa: BLE001 -- a filament not on record is sent as unknown
            material = ""
        sent.append({"job": len(sent), "material": material, "ironing_type": kind, "passes": [list(p) for p in passes]})
        named.append(who)
    if len(queued) > looked_at:
        block["left_unread"] = f"This report read the first {looked_at} of the {len(queued)} queued jobs."
    if not_read:
        block["not_read"] = not_read
    if not sent:
        if block["jobs_read"] == 1:
            block["says"] = ["The one queued job Kiln read does not iron."]
        elif block["jobs_read"]:
            block["says"] = [f"None of the {block['jobs_read']} queued jobs Kiln read irons."]
        return block
    answer = _ask(QUEUE_WIRE_TOOL, QUEUE_TIMEOUT_S, queue=sent)
    if not isinstance(answer, dict):
        block["not_answered"] = _queue_missed(answer)
        return block
    told = answer.get("queue")
    if not isinstance(told, dict):
        from kiln import served_answer

        block["not_answered"] = _queue_missed(served_answer.Miss("unanswered", detail="no report in the answer"))
        return block
    block["says"] = _sentences(told.get("says"))
    notes = {
        row["job"]: _sentences(row.get("says"))
        for row in told.get("jobs") or []
        if isinstance(row, dict) and isinstance(row.get("job"), int) and not isinstance(row.get("job"), bool)
    }
    block["jobs"] = [{**who, "says": notes.get(number, [])} for number, who in enumerate(named)]
    return block


def _queue_missed(miss: Any) -> str:
    from kiln import served_answer

    return "Kiln's ironing report for the queue was left out. " + served_answer.clause(
        miss, feature="ironing report", cannot="say what ironing adds across the queue",
        then="ask for the fleet report again",
    )
