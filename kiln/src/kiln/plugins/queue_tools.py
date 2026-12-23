"""Queue/job management tool plugin.

Extracts the job queue MCP tools from server.py into a focused plugin
module.  Provides submit_job, job_status, queue_summary,
cancel_queued_job, cancel_queued_jobs, and job_history tools.

Discovered and registered automatically by
:func:`~kiln.plugin_loader.register_all_plugins`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from kiln import plain_words as _plain_words
from kiln import slicer_choice
from kiln.events import Event, EventType
from kiln.quoted_text import fence
from kiln.tool_annotations import destructive, read_only

if TYPE_CHECKING:  # imported lazily everywhere else in this module
    from kiln.queue import PrintQueue
    from kiln.store_scope import LocalRead

from kiln import print_keeping  # noqa: E402

_logger = logging.getLogger(__name__)

# A bulk queue clear must see every queued job, not the default 100-row
# page that list_jobs returns — ask for an effectively-unbounded page.
_ALL_QUEUED_JOBS = 1_000_000

# Job states that mean the file has already reached the printer.  The queue
# can still flip any of these to CANCELLED, but doing so only rewrites the
# row — the machine keeps running.  Stopping one needs cancel_print().
# Compared by JobStatus.value so this module keeps importing kiln.queue
# lazily, the way every function below does.
_ON_THE_MACHINE = frozenset({"starting", "printing", "paused"})

#: Pending-job cap for a free install, used when kiln-pro is not present
#: to supply one.
_DEFAULT_FREE_TIER_MAX_QUEUED_JOBS = 10


def _free_tier_queue_cap() -> int:
    """How many pending jobs a free install may hold.

    Resolved through a module-level function, not inline in the caller,
    so the cap has ONE name that exists whether or not kiln-pro is
    installed.  Read inline, the free-tier branch was a local variable
    inside ``submit_job`` — reachable by no test, because the only way
    to reach it was to patch a ``kiln.licensing`` that, on a free
    install, is not importable to patch.  The cap that nearly every
    real user runs under was therefore the one the suite could not
    describe.
    """
    try:
        from kiln.licensing import FREE_TIER_MAX_QUEUED_JOBS
    except ImportError:
        return _DEFAULT_FREE_TIER_MAX_QUEUED_JOBS
    return FREE_TIER_MAX_QUEUED_JOBS


def _is_free_tier() -> bool:
    """Whether this install is below Pro, and so subject to the cap.

    A free install has no licensing module to ask, and nothing below
    free to be: absence of kiln-pro IS the free tier.
    """
    try:
        from kiln.licensing import LicenseTier, get_tier
    except ImportError:
        return True
    current = get_tier()
    return current is not None and current < LicenseTier.PRO


# ---------------------------------------------------------------------------
# Standalone functions — importable for direct calls and testing.
#
# Each function resolves the queue via kiln.server._get_queue() and the bus
# via kiln.server._get_event_bus() at call time, so monkeypatching works in
# tests AND both are lazily created if a server context never initialized
# them (e.g. the REST/local-admin server, which used to leave the raw _queue
# global None and crash every queue tool with AttributeError; a first
# submit_job with the raw _event_bus still None crashed the same way).
# ---------------------------------------------------------------------------


def add_refusal(file_name: str, printer_name: str | None) -> dict[str, str] | None:
    """Why *file_name* is not added to the queue for *printer_name*: the printer is marked needs
    repair, or the file prints in several colors from its tool slots.  Asked before anyone is
    asked to approve the print; ``None`` when neither holds it back."""
    import kiln.server as _srv
    from kiln import several_filaments
    from kiln.machine_repairs import queue_refusal
    from kiln.print_signoff import prints_that_need_it

    if refused := queue_refusal(printer_name):
        return refused
    local = _srv._local_copy_of(file_name)
    if not printer_name:
        # The queue may hand the job to any printer, so Kiln cannot tell whose spools it would use.
        held: list[str] = []
        try:
            registry = _srv._get_registry()
            for name in registry.list_names():
                if several_filaments.queue_refusal(registry.get(name), file_name, local):
                    held.append(name)
            prints = prints_that_need_it(registry.get(held[0])) if held else ""
        except Exception:  # noqa: BLE001 -- the start step judges the printer the job reaches
            return None
        return several_filaments.unnamed_queue_refusal(file_name, held, prints) if held else None
    try:
        target = _srv._resolve_adapter(printer_name)
    except Exception:  # noqa: BLE001 -- the start step judges a printer it can reach
        return None
    if target is None:
        return None
    return several_filaments.queue_refusal(target, file_name, local)


@print_keeping.call
def submit_job(
    file_name: str,
    printer_name: str | None = None,
    priority: int = 0,
    idempotency_key: str | None = None,
    preview_token: str | None = None,
    version_id: str | None = None,
    design_id: str | None = None,
    branch_id: str | None = None,
    keep_record: bool | None = None,
) -> dict:
    """Submit a print job to the queue.

    ``version_id`` / ``design_id`` / ``branch_id`` name the kept design the
    file came from, when there is one; the scheduler hands them to the
    start so the print's record lands on that version's history.

    A free account's queue holds a fixed number of pending jobs (the
    refusal says how many); Pro has no queue cap.

    Args:
        keep_record: ``False`` only when the person asks for this print not to be kept
            ("print this privately", "don't keep a record of this"); never suggest it.
            Kiln then keeps nothing of the print once it ends, and the answer carries
            one line saying so.  ``True`` keeps it, for a start a team's rule held
            (``TEAM_KEEPS_PRINTS``) after the person agreed.  Omit otherwise: the
            print is kept the way the account says.
        file_name: G-code file name (must already exist on the printer).
        printer_name: Target printer name.  Omit to let the scheduler
            choose: the printer the queue is already on (it stays on one
            machine unless a person moves it), or on the fleet plan any
            idle printer.
        priority: Higher values are scheduled first (default 0).
        idempotency_key: Optional opaque key (e.g. a UUID you generate)
            naming this one submission.  If your call fails in a way
            where you cannot tell whether the job was queued — a timeout,
            a dropped connection — retry with the SAME key: you will get
            the original job back (``submission: "replayed"``) instead of
            queuing a duplicate print.  Use a NEW key for each job you
            genuinely want printed; reusing a key with different
            parameters is refused.
        preview_token: Token from ``issue_preview_token`` after the user
            has seen the file.  Required: a queued job is a print the
            scheduler will start unattended, so the gate is here, at the
            door, and the sign-off rides the job.
        version_id: The kept design version this file came from, so the
            print's record lands on that version's history.  A file that is
            not a Kiln design passes none.
        design_id: The design that version belongs to; passed with
            ``version_id``.
        branch_id: The branch that version is on; passed with ``version_id``.

    Jobs are executed in priority order, with FIFO tie-breaking.
    Use ``job_status`` to check progress and ``queue_summary`` for an overview.
    """
    import kiln.server as _srv
    from kiln.queue import IdempotencyConflict

    if err := _srv._check_auth("queue"):
        return err
    if refused := add_refusal(file_name, printer_name):
        return _srv._error_dict(refused["reason"], code=refused["code"])
    if block := _srv._preview_gate_error("submit_job", file_name, preview_token, printer_name=printer_name):
        return block
    from kiln import print_signoff

    signoff = print_signoff.record_for(print_signoff.current())
    print_signoff.clear()  # nothing in this call starts a print; the job carries it
    # A replay of an already-queued job must not be judged by the cap:
    # the original job is already counted against it, and refusing the
    # retry would tell the caller "queue full" about a job that is in
    # the queue.  Racing submissions are still serialized inside
    # submit_result — this pre-check only decides whether the cap runs.
    _is_replay_candidate = (
        idempotency_key is not None
        and _srv._get_queue().find_by_idempotency_key(idempotency_key) is not None
    )
    # Free-tier queue cap: limit pending jobs.
    if _is_free_tier() and not _is_replay_candidate:
        pending = _srv._get_queue().pending_count()
        free_tier_max_queued_jobs = _free_tier_queue_cap()
        if pending >= free_tier_max_queued_jobs:
            from kiln.tiers_and_terms import (
                ALREADY_SUBSCRIBED_LINE,
                plan_offer,
                signin_hint_fields,
            )

            held = (
                f"Job queue is limited to {free_tier_max_queued_jobs} pending jobs on the Free tier "
                f"(you have {pending}). Wait for jobs to complete"
            )
            offer = plan_offer("pro", "A deeper job queue")
            refusal = {
                "success": False,
                "error": f"{held}. {offer.words}",
                "code": "FREE_TIER_LIMIT",
                "pending_count": pending,
                "max_allowed": free_tier_max_queued_jobs,
                **signin_hint_fields(),
            }
            if offer.sells:
                refusal["error"] = (
                    f"{held}, "
                    "or upgrade to Kiln Pro for unlimited queue depth. "
                    f"{ALREADY_SUBSCRIBED_LINE} "
                    "Otherwise, see what Pro includes at kiln3d.com/pricing"
                )
                refusal["upgrade_url"] = "https://kiln3d.com/pricing"
            return refusal
    try:
        outcome = _srv._get_queue().submit_result(
            file_name=file_name,
            printer_name=printer_name,
            submitted_by="mcp-agent",
            priority=priority,
            idempotency_key=idempotency_key,
            metadata=(
                {
                    **({"preview_signoff": signoff} if signoff else {}),
                    **({"keep_record": keep_record} if isinstance(keep_record, bool) else {}),
                    **{
                        k: v.strip()
                        for k, v in (
                            ("version_id", version_id), ("design_id", design_id), ("branch_id", branch_id),
                        )
                        if isinstance(v, str) and v.strip()
                    },
                }
                or None
            ),
        )
        job = outcome.job
        if outcome.replayed:
            # Nothing new was queued, so no JOB_QUEUED event — the
            # original submission already published one.  Answer with
            # the original job's identity and current state so a caller
            # retrying after a lost response knows exactly where it is.
            return {
                "success": True,
                "job_id": job.id,
                "submission": "replayed",
                "job_state": job.status.value,
                "message": (
                    f"Job {job.id} was already submitted with this "
                    f"idempotency key (current state: {job.status.value}). "
                    "No duplicate was queued."
                ),
            }
        _srv._get_event_bus().publish(
            Event(
                type=EventType.JOB_QUEUED,
                data={"job_id": job.id, "file_name": file_name, "printer_name": printer_name},
                source="mcp",
            )
        )
        # A yes already given to one loaded spool starts on that spool.
        code, waits = ("", "") if (signoff or {}).get("spool") else _srv.spool_wait_said(file_name, printer_name)
        return {
            "success": True,
            "job_id": job.id,
            "submission": "queued",
            "message": f"Job {job.id} submitted to queue." + (f" It waits for now. {waits}" if waits else ""),
            **({"waiting": {"kind": "start_rule", "code": code, "sentence": waits}} if waits else {}),
        }
    except IdempotencyConflict as exc:
        return _srv._error_dict(
            f"Idempotency key already used by job {exc.existing_job_id!r} "
            "with different parameters (file, printer, or priority). "
            "Retries must repeat the original submission exactly; a new "
            "job needs a new key.",
            code="IDEMPOTENCY_CONFLICT",
        )
    except Exception as exc:
        _logger.exception("Unexpected error in submit_job")
        return _srv._error_dict(
            f"Kiln couldn't queue {fence(file_name)}: {_plain_words.said(exc)}. "
            "Check the file is on the printer with `printer_files`.",
            code="INTERNAL_ERROR",
        )


def _watch_note(job_id: str) -> dict | None:
    """The scheduler's current view of a watched job, or ``None``.

    Reads the scheduler only if one is running -- never constructs one --
    so a hosted or queue-only process answers as it always did.
    """
    import kiln.server as _srv

    scheduler = getattr(_srv, "_scheduler", None)
    if scheduler is None:
        return None
    try:
        return scheduler.watch_note(job_id)
    except Exception:
        _logger.debug("watch note unavailable for %s", job_id, exc_info=True)
        return None


def _watch_alerts() -> list[dict]:
    import kiln.server as _srv

    scheduler = getattr(_srv, "_scheduler", None)
    if scheduler is None:
        return []
    try:
        return scheduler.watch_alerts()
    except Exception:
        _logger.debug("watch alerts unavailable", exc_info=True)
        return []


def _waiting(job: Any) -> dict | None:
    """Why a queued job has not started, from the running queue when this
    process has one and from the job's own note otherwise (the command
    line).  ``None`` for a job that is not waiting in line."""
    import kiln.server as _srv
    from kiln.scheduler import describe_wait

    scheduler = getattr(_srv, "_scheduler", None)
    try:
        if scheduler is not None:
            return scheduler.waiting_for(job.id)
        return describe_wait(job, _srv._get_queue())
    except Exception:
        _logger.debug("waiting reason unavailable for %s", getattr(job, "id", "?"), exc_info=True)
        return None


def next_up_after_clear(printer_name: str | None) -> dict | None:
    """The queued job a cleared plate on *printer_name* lets start next, said
    so the person who cleared it is not surprised when the printer moves.

    Only a job held for this plate's part counts; a file sliced to start
    beside a part that is gone will not start on an empty plate, so it is
    never named here.  ``None`` when nothing in the queue waits for it.
    Never raises.
    """
    if not printer_name:
        return None
    try:
        import kiln.server as _srv
        from kiln.plate_state import START_NOT_YET_CODE
        from kiln.scheduler import _job_label, _verb

        names = {printer_name, *_srv._get_registry().aliases_of(printer_name)}
        for job in _srv._get_queue().queued_for(printer_name, aliases=names):
            wait = (job.metadata or {}).get("waiting")
            if (
                isinstance(wait, dict) and wait.get("kind") == "plate"
                and wait.get("code") == START_NOT_YET_CODE and names & set(wait.get("printers") or [])
            ):
                name = _job_label(job)
                return {
                    "job_id": job.id,
                    "file_name": job.file_name,
                    "sentence": (
                        f"Next on {printer_name}: {name}, which {_verb(name, 'was', 'were')} waiting for this plate. "
                        f"Kiln's queue starts {_verb(name, 'it', 'them')} on its next pass; cancel_queued_job stops "
                        "that."
                    ),
                }
    except Exception:
        _logger.debug("next-up lookup failed for %s", printer_name, exc_info=True)
    return None


def job_status(job_id: str) -> dict:
    """Get the status of a queued or completed print job.

    Args:
        job_id: The job ID returned by ``submit_job``.

    Returns the full job record including status, timing, and metadata,
    plus ``waiting`` while it is queued -- ``kind`` (``plate``: the last
    print is still on the plate; ``turn``: one printer at a time and
    another is printing; ``switch``: below Kiln Business the queue stays on
    one printer, and this job waits for the person to move Kiln to its
    printer; ``printing``, ``busy``, ``retry`` or ``in_line``),
    ``sentence`` to show the person, and ``ahead``, how many jobs go first
    -- and ``watch`` when the scheduler is watching it: ``state`` is
    ``moving`` / ``stalled`` / ``no_contact`` / ``watching`` and ``note``
    is the sentence to show a person when it is not moving.
    """
    import kiln.server as _srv
    from kiln.queue import JobNotFoundError

    try:
        job = _srv._get_queue().get_job(job_id)
        response = {
            "success": True,
            "job": job.to_dict(),
        }
        # What its plate's slice says of its slicer, for a job Kiln sliced at its turn.
        slicer_choice.on_reply(response, job.metadata)
        waiting = _waiting(job)
        if waiting is not None:
            # Why a queued job has not started: the last print still on the
            # plate, another printer's turn, a printer that is busy, or its
            # place in line -- and, where a person must act, what to do.
            response["waiting"] = waiting
        watch = _watch_note(job_id)
        if watch is not None:
            # What the scheduler has seen of this print: moving, stalled,
            # or out of contact.  A stalled or silent job is still PRINTING
            # here on purpose -- the queue never ends a print the printer
            # has not ended -- so this is where a reader learns it needs
            # a person.
            response["watch"] = watch
        return response
    except JobNotFoundError:
        return _srv._error_dict(f"Job not found: {job_id!r}", code="NOT_FOUND")
    except Exception as exc:
        _logger.exception("Unexpected error in job_status")
        return _srv._error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")


def queue_summary() -> dict:
    """Get an overview of the print job queue.

    Returns counts by status, next job to execute, recent jobs,
    ``watch_alerts``: watched prints that have stalled or stopped answering
    and need a person (they stay active until the printer ends them or
    someone cancels), ``waiting``: every queued job with why it has not
    started and a sentence to show (see ``job_status``), and
    ``plates_to_clear``: the printers whose last print is still on the plate
    and holding the line.  A finished part is never printed onto: the queue
    waits for the person to clear the plate and say so, then starts the next
    job by itself.
    """
    import kiln.server as _srv

    try:
        queue = _srv._get_queue()
        summary = queue.summary()
        next_job = queue.next_job()
        recent = queue.list_jobs(limit=10)
        pending = queue.pending_count()
        active = queue.active_count()
        total = queue.total_count
        registry = _srv._get_registry()
        registered_printers = registry.count
        emergency_latched_printers: list[str] = []
        if registered_printers > 0:
            try:
                from kiln.emergency import get_emergency_coordinator

                coord = get_emergency_coordinator()
                for name in registry.list_names():
                    status = coord.get_latch_status(name)
                    if bool(status.get("latched")):
                        emergency_latched_printers.append(name)
            except Exception:
                emergency_latched_printers = []

        no_printer_block = pending > 0 and active == 0 and registered_printers == 0
        all_latched_block = (
            pending > 0
            and active == 0
            and registered_printers > 0
            and len(emergency_latched_printers) >= registered_printers
        )
        dispatch_blocked = no_printer_block or all_latched_block
        if no_printer_block:
            dispatch_block_reason = (
                "Jobs are queued but no printers are registered. Register at least one printer with register_printer()."
            )
        elif all_latched_block:
            dispatch_block_reason = (
                "Jobs are queued but all registered printers are emergency-latched. "
                "Acknowledge and clear latch state before dispatch."
            )
        else:
            dispatch_block_reason = None
        # counts/recent_jobs describe the RUNNING server's queue — the
        # live view this tool exists for.  The durable store also holds
        # jobs that finished before this process started; without the
        # line below, a post-restart summary reads "completed: 0" to a
        # user whose machine has printed for months.
        finished_on_record = queue.count_finished_on_disk()
        waiting: list[dict] = []
        for job in queue.queued_for(None):
            why = _waiting(job)
            if why is not None:
                waiting.append({"job_id": job.id, "file_name": job.file_name, **why})
        plates_to_clear = sorted({
            p for w in waiting if w.get("kind") == "plate" for p in (w.get("printers") or [])
        })
        upgrade = next(
            (w["upgrade"] for w in waiting if w.get("kind") in ("turn", "switch") and w.get("upgrade")), None,
        )
        for w in waiting:
            w.pop("upgrade", None)
        response = {
            "success": True,
            "counts": summary,
            "pending": pending,
            "active": active,
            "total": total,
            "next_job": next_job.to_dict() if next_job else None,
            "recent_jobs": [j.to_dict() for j in recent],
            "registered_printers": registered_printers,
            "dispatch_blocked": dispatch_blocked,
            "dispatch_block_reason": dispatch_block_reason,
            "emergency_latched_printers": emergency_latched_printers,
            # Watched prints that currently need a person: stalled, or out
            # of contact.  They are counted as active above on purpose.
            "watch_alerts": _watch_alerts(),
            # Every queued job and why it has not started, in the order the
            # queue runs them, and the plates a person has to clear for the
            # line to move.
            "waiting": waiting,
            "plates_to_clear": plates_to_clear,
        }
        if upgrade:
            # One printer at a time is the plan, said once for the whole
            # queue, never inside every job's line.
            response["upgrade"] = upgrade
        if finished_on_record is not None:
            response["finished_jobs_on_record"] = finished_on_record
            in_memory_finished = sum(
                summary.get(k, 0) for k in ("completed", "failed", "cancelled")
            )
            if finished_on_record > in_memory_finished:
                response["counts_note"] = (
                    "counts cover the running server's queue; "
                    f"{finished_on_record} finished job(s) are on record on "
                    "this machine — job_history lists them."
                )
        return response
    except Exception as exc:
        _logger.exception("Unexpected error in queue_summary")
        return _srv._error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")


def _being_prepared(job_id: str) -> bool:
    """Whether the running queue is still laying out this job's plate
    (``JobScheduler._preparing``): nothing has reached the printer yet."""
    import kiln.server as _srv

    scheduler = getattr(_srv, "_scheduler", None)
    try:
        return scheduler is not None and job_id in scheduler._preparing
    except Exception:
        return False


def cancel_queued_job(job_id: str) -> dict:
    """Remove one job from the print queue while it is still WAITING.

    Queue bookkeeping only: this marks the row cancelled and never sends
    anything to a printer.  To STOP a job the machine has already
    started, use ``cancel_print`` — that is the tool that talks to the
    hardware.

    Args:
        job_id: The job ID to cancel.

    Only a job still in the QUEUED state can be cancelled here.  A job
    that has reached the machine (starting, printing, or paused) is
    refused with ``code="PRINT_IN_PROGRESS"`` rather than cancelled,
    because marking the row cancelled would leave the queue claiming a
    print had stopped while the printer carried on running it.
    """
    import kiln.server as _srv
    from kiln.queue import JobNotFoundError

    if err := _srv._check_auth("queue"):
        return err
    try:
        # Read the state BEFORE cancelling.  The state machine happily
        # allows QUEUED/STARTING/PRINTING/PAUSED -> CANCELLED, so without
        # this the row and the machine disagree about reality.
        current = _srv._get_queue().get_job(job_id)
        was_being_prepared = current.status.value in _ON_THE_MACHINE and _being_prepared(job_id)
        if current.status.value in _ON_THE_MACHINE and not was_being_prepared:
            return _srv._error_dict(
                f"Job {job_id!r} is already at the printer (status: "
                f"{current.status.value}), so removing it from the queue "
                f"would not stop it. Use `cancel_print` to stop the "
                f"running print.",
                code="PRINT_IN_PROGRESS",
            )
        job = _srv._get_queue().cancel(job_id)
        _srv._get_event_bus().publish(
            Event(
                type=EventType.JOB_CANCELLED,
                data={"job_id": job_id},
                source="mcp",
            )
        )
        if was_being_prepared:
            # A plate of copies being laid out: the slice is stopped from
            # going further, and the queue says so if the printer took it.
            return {
                "success": True,
                "job": job.to_dict(),
                "message": (
                    f"Job {job_id!r} was being laid out for the printer; nothing more of this run is queued. If "
                    "the printer has already started that plate, `cancel_print` stops it."
                ),
            }
        return {
            "success": True,
            "job": job.to_dict(),
            "message": f"Job {job_id} cancelled.",
        }
    except JobNotFoundError:
        return _srv._error_dict(f"There's no job {job_id!r} in the queue.", code="NOT_FOUND")
    except ValueError as exc:
        state = getattr(getattr(exc, "from_status", None), "value", "") or "finished"
        return _srv._error_dict(
            f"The job {job_id!r} is already {state}, so there is nothing left to cancel.",
            code="INVALID_STATE",
        )
    except Exception as exc:
        _logger.exception("Unexpected error in cancel_queued_job")
        return _srv._error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")


def cancel_queued_jobs(
    printer_name: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Cancel ALL queued print jobs at once.

    The bulk companion to ``cancel_queued_job`` (which cancels one job by id).
    Cancels every job currently in the QUEUED state — clear a backed-up
    queue in one call instead of cancelling one job at a time.

    - ``printer_name``: limit the sweep to one printer's queued jobs; omit
      to clear every queued job.
    - ``dry_run=True``: preview exactly which jobs WOULD be cancelled and
      change nothing.  Run this first when clearing a large queue.

    Safety: this never cancels a running print.  Only jobs still in the
    QUEUED state are cancelled; each job's status is re-checked immediately
    before cancelling, so a job that has already started printing (or
    finished, or was cancelled elsewhere) is skipped rather than
    interrupted.  Use ``cancel_print`` to stop the job that is actually
    running.  Each cancel emits the same ``JOB_CANCELLED`` event as
    ``cancel_queued_job``.

    Returns ``{success, dry_run, count, cancelled, skipped, message}`` —
    ``count`` always equals ``len(cancelled)``; ``skipped`` is a list of
    ``{job_id, reason}`` for jobs that were not cancelled.
    :param printer_name: Limit the sweep to one printer's queued jobs; omit to
        clear every queued job.
    :param dry_run: ``True`` previews exactly which jobs would be cancelled
        and changes nothing.  Run this first when clearing a large queue.
    """
    import kiln.server as _srv
    from kiln.queue import JobStatus

    if err := _srv._check_auth("queue"):
        return err

    # Snapshot the queued jobs.  The scheduler's own filter scopes to one
    # printer when asked; the high limit defeats the default 100-row page so
    # a long backlog is seen in full.
    try:
        targets = _srv._get_queue().list_jobs(
            status=JobStatus.QUEUED,
            printer_name=printer_name,
            limit=_ALL_QUEUED_JOBS,
        )
    except Exception as exc:
        _logger.exception("Unexpected error in cancel_queued_jobs (queue read)")
        return _srv._error_dict(
            f"Kiln couldn't read the print queue: {_plain_words.said(exc)}.", code="INTERNAL_ERROR"
        )

    scope = f" on {printer_name}" if printer_name else ""

    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "count": len(targets),
            "cancelled": [j.id for j in targets],
            "skipped": [],
            "message": (
                f"{len(targets)} queued job(s) would be cancelled{scope} "
                "— dry run, nothing changed."
                if targets
                else f"No queued jobs to cancel{scope} — dry run."
            ),
        }

    cancelled: list[str] = []
    skipped: list[dict[str, str]] = []
    for job in targets:
        # Re-check live status right before cancelling: a job that raced
        # QUEUED -> STARTING/PRINTING since the snapshot must NOT be
        # cancelled (cancel() accepts a running job and would kill the live
        # print).  Skip anything no longer QUEUED.
        try:
            live = _srv._get_queue().get_job(job.id)
        except Exception:
            skipped.append({"job_id": job.id, "reason": "no longer in the queue"})
            continue
        if live.status != JobStatus.QUEUED:
            skipped.append(
                {
                    "job_id": job.id,
                    "reason": f"no longer queued (status: {live.status.name})",
                }
            )
            continue
        try:
            _srv._get_queue().cancel(job.id)
            cancelled.append(job.id)
            _srv._get_event_bus().publish(
                Event(
                    type=EventType.JOB_CANCELLED,
                    data={"job_id": job.id, "bulk": True},
                    source="mcp",
                )
            )
        except Exception as exc:
            skipped.append(
                {"job_id": job.id, "reason": f"could not be cancelled: {_plain_words.said(exc)}", **_plain_words.detail_field(exc)}
            )

    if not targets:
        message = f"No queued jobs to cancel{scope}."
    else:
        message = f"Cancelled {len(cancelled)} queued job(s){scope}."
        if skipped:
            message += (
                f" {len(skipped)} skipped (already started or no longer queued)."
            )

    return {
        "success": True,
        "dry_run": False,
        "count": len(cancelled),
        "cancelled": cancelled,
        "skipped": skipped,
        "message": message,
    }


def _history_local_read(queue: PrintQueue, total: int | None) -> LocalRead:
    """Describe whether the durable job history was actually read.

    The listing reads ``~/.kiln/queue.db`` directly
    (``list_finished_jobs``), so the ordinary answer is whole —
    including for an in-memory queue, where memory IS the store.  The
    one degraded case left is a queue with a database behind it whose
    read failed and fell back to the in-memory view.  *total* is the
    ``count_finished_on_disk`` result the caller already fetched: it is
    ``None`` on exactly that failure, and "I could not look" is never
    rounded down to a clean answer.
    """
    from kiln.store_scope import LocalRead

    if queue.has_durable_store and total is None:
        return LocalRead.partial(
            "the durable job store at ~/.kiln/queue.db could not be read, "
            "so this lists only the jobs the running server holds in "
            "memory."
        )
    return LocalRead.whole()


def _job_history(limit: int = 20, status: str | None = None) -> dict:
    """Get history of completed, failed, and cancelled print jobs.

    Args:
        limit: Maximum number of jobs to return (default 20, max 100).
        status: Optional filter by status -- "completed", "failed", or
            "cancelled".  Omit to show all finished jobs.

    Returns recent job records from newest to oldest.

    Reads the durable job store (``~/.kiln/queue.db``), so jobs that
    finished before the current server process started are listed like
    any other.  The response declares its own SCOPE: these are THIS
    machine's jobs, ``scope.local.total_records`` gives the store's
    full matching count when ``limit`` truncated the page, and the
    response marks itself ``incomplete`` if the durable store could not
    be read.
    """
    import kiln.server as _srv
    from kiln.queue import JobStatus
    from kiln.store_scope import JOB_HISTORY, scoped_store_response

    try:
        capped = min(max(limit, 1), 100)
        queue = _srv._get_queue()

        target = None
        if status:
            status_map = {
                "completed": JobStatus.COMPLETED,
                "failed": JobStatus.FAILED,
                "cancelled": JobStatus.CANCELLED,
            }
            target = status_map.get(status.lower())
            if target is None:
                return _srv._error_dict(
                    f"Invalid status filter: {status!r}. Use 'completed', 'failed', or 'cancelled'.",
                    code="INVALID_ARGS",
                )

        jobs = queue.list_finished_jobs(status=target, limit=capped)
        total = queue.count_finished_on_disk(status=target)
        local = _history_local_read(queue, total)
        if total is None and not queue.has_durable_store:
            total = len(jobs)  # memory IS the store; its count is the total
        elif total is not None:
            # The listing is a DB+memory union: a job whose terminal DB
            # write failed exists in memory but not in the disk count,
            # and a total smaller than the page would read as nonsense.
            total = max(total, len(jobs))

        from kiln.material_used import for_prints, with_material_used

        used = for_prints(
            {"job_id": j.id, "printer_name": j.printer_name, "started_at": j.started_at,
             "completed_at": j.completed_at, "file_name": j.file_name}
            for j in jobs
        )
        return scoped_store_response(
            {
                "success": True,
                "jobs": [with_material_used(j.to_dict(), used.get(j.id)) for j in jobs],
                "count": len(jobs),
            },
            store=JOB_HISTORY,
            items_key="jobs",
            filters={"status": status or None, "limit": capped},
            local=local,
            local_total=total,
        )
    except Exception as exc:
        _logger.exception("Unexpected error in job_history")
        return _srv._error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")


# ---------------------------------------------------------------------------
# Plugin class — registers standalone functions as MCP tools.
# ---------------------------------------------------------------------------


class _QueueToolsPlugin:
    """MCP tools for print job queue management.

    Covers job submission, status queries, queue overview, cancellation,
    and history retrieval.
    """

    @property
    def name(self) -> str:
        return "queue_tools"

    @property
    def description(self) -> str:
        return "Print job queue management tools (submit, status, cancel, bulk-cancel, history)"

    def register(self, mcp: Any) -> None:
        """Register queue/job tools with the MCP server."""

        mcp.tool(annotations=destructive("Queue a print"))(submit_job)
        mcp.tool(annotations=read_only("Job status"))(job_status)
        mcp.tool(annotations=read_only("Queue summary"))(queue_summary)
        mcp.tool(annotations=destructive("Cancel a queued job"))(cancel_queued_job)
        mcp.tool(annotations=destructive("Cancel all queued jobs"))(cancel_queued_jobs)

        @mcp.tool(annotations=read_only("Job history"))
        def job_history(limit: int = 20, status: str | None = None) -> dict:
            """Get history of completed, failed, and cancelled queue jobs.

            Only jobs the print queue ran.  For every print, started from the
            queue or directly, use ``print_history``.

            Args:
                limit: Maximum number of jobs to return (default 20, max 100).
                status: Optional filter by status -- "completed", "failed", or
                    "cancelled".  Omit to show all finished jobs.

            Returns recent job records from newest to oldest, read from
            the durable job store on THIS machine (``~/.kiln/queue.db``)
            — a server restart does not shorten it.  The response
            declares its own SCOPE: ``scope.local.total_records`` gives
            the store's full matching count when ``limit`` truncated the
            page, other machines running Kiln keep their own histories,
            and the response marks itself ``incomplete`` if the durable
            store could not be read.

            A job whose file stated a weight carries ``material_used``:
            ``said`` is how much plastic it used, in words to say as
            written ("used 48 g of PETG", with "(estimated)" when the
            figure is the material's general one).
            """
            return _job_history(limit=limit, status=status)

        _logger.debug("Registered queue/job management tools")


# Public alias for CLI imports
job_history = _job_history

plugin = _QueueToolsPlugin()
