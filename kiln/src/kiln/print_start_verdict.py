"""One verdict for "did the print start?", shared by every door that asks.

An adapter's ``start_print`` boolean cannot carry the state a printer is in
a moment after the command goes out (homing, loading filament,
calibrating), so every door publishes this one verdict instead.

An adapter that answers from a push cache reports the last thing the printer
said, which may predate the command being asked about.  This module keeps
one rule:

    A reading that predates the command is not a verdict on the command.

Three states, and every answer is exactly one of them
-----------------------------------------------------
``started``
    The printer, asked after the command went out, is printing.
``accepted``
    The command was sent and not refused, and the machine has not confirmed it
    is running.  This is the honest answer during the transient (homing, AMS
    load, calibration) and the honest answer when nothing has been heard back
    yet.  It is a real state, not a hedge: the caller's next move is to watch.
``failed``
    The printer, asked after the command went out, is idle or errored — it did
    not take the job.

``failed`` is also the answer, with no reading consulted at all, when Kiln
turned the start away itself before sending anything (its pre-print safety
gate, or the sign-off backstop: ``PrintResult.refused_before_send``).

The softening is one-directional: an uncorroborated failure becomes
``accepted``, and an ``accepted`` is never promoted to ``started`` on the
strength of a reading the adapter itself did not confirm.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

from kiln.quoted_text import fence

logger = logging.getLogger(__name__)

__all__ = [
    "ACCEPTED",
    "CODE_NOT_SENT",
    "CODE_PRINTER_DID_NOT_START",
    "CODE_START_NOT_CONFIRMED",
    "FAILED",
    "STARTED",
    "PrintStartVerdict",
    "resolve_print_start",
]

#: The printer, asked after the command, is printing.
STARTED = "started"
#: Sent and not refused; the machine has not confirmed it is running.
ACCEPTED = "accepted"
#: The printer, asked after the command, did not take the job.
FAILED = "failed"

#: The code a ``failed`` start carries when the printer was told to start
#: and did not take the job, and the adapter named no code of its own.
CODE_PRINTER_DID_NOT_START = "PRINTER_DID_NOT_START"
#: The code a ``failed`` start carries when Kiln held it back before
#: sending anything, and the step that held it named no code of its own.
CODE_NOT_SENT = "PRINT_NOT_SENT"
#: The code of a start that was sent and that the printer never answered: it
#: goes on showing what it showed before.  Never read as accepted.
CODE_START_NOT_CONFIRMED = "START_NOT_CONFIRMED"

#: Printer states that confirm a job is running right now.
_RUNNING = frozenset({"printing"})

#: Printer states that, seen AFTER the command, refute a start.  Deliberately
#: short: ``unknown`` and ``offline`` are absence of evidence, not evidence of
#: refusal, so they do not license a ``failed``.
_REFUTES_START = frozenset({"idle", "error"})

#: ``state_age_seconds`` is rounded to a tenth and is measured a hair after the
#: elapsed clock this compares it against.  This covers that arithmetic — not a
#: real second of staleness.
_AGE_TOLERANCE_S = 0.2


@dataclass(frozen=True)
class PrintStartVerdict:
    """A single answer to "did the print start?", with its reasoning attached."""

    state: str
    message: str
    job_id: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    #: What the next minutes at the machine look like, in order, for a printer
    #: whose own start routine makes moves that read as crashes (Bambu).
    #: ``None`` -- and absent from the envelope -- for every other printer and
    #: for a start the printer refused.  See :mod:`kiln.start_narrative`.
    what_you_will_see: tuple[str, ...] | None = None
    #: What the agent does next -- when to look, how to wait between looks,
    #: when to speak, how the person turns it off.  Attached to every start
    #: the printer took or may have taken, on every door; absent from a
    #: refusal, which leaves nothing to watch.  See :mod:`kiln.watch_plan`.
    watch: dict[str, Any] | None = None
    #: The stable code of a ``failed`` start: the adapter's own when it named
    #: one, else :data:`CODE_NOT_SENT` or :data:`CODE_PRINTER_DID_NOT_START`.
    #: On a start that was not refused, the adapter's own when it named one:
    #: the job went out and its message opens with something to decide now.
    code: str = ""
    #: One line on the spool a print in one filament is sent from, and whether
    #: it is the file's color; ``None`` where Kiln named no slot.
    spool: str | None = None
    #: The design the print's file was kept as (:mod:`kiln.kept_on_print`).
    kept_design: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        """``False`` only when the printer refused the job."""
        return self.state != FAILED

    @property
    def confirmed(self) -> bool:
        """``True`` only when the printer was seen printing after the command."""
        return self.state == STARTED

    @property
    def error(self) -> dict[str, Any] | None:
        """The ``error`` block a door's reply carries beside ``success: False``
        (``{"code", "message", "retryable"}``, the shape every refusal takes),
        or ``None`` for a start that was not refused."""
        if self.ok:
            return None
        return {"code": self.code or CODE_PRINTER_DID_NOT_START, "message": self.message, "retryable": False}

    def to_dict(self) -> dict[str, Any]:
        """The print half of a tool envelope.

        ``success`` and ``print_start`` here are the same two values the
        enclosing envelope publishes, so the two halves cannot disagree.  A
        refused start carries its ``error`` block too, so a door that spreads
        this dict into its reply answers with a code.
        """
        out: dict[str, Any] = {
            "success": self.ok,
            "print_start": self.state,
            "confirmed_running": self.confirmed,
            "message": self.message,
            "job_id": self.job_id,
            "evidence": dict(self.evidence),
        }
        if self.error is not None:
            out["error"] = self.error
        elif self.code:
            out["code"] = self.code
        # A field beside the message, never a paragraph inside it: an agent
        # can show the list as a list, and a printer these lines do not
        # describe carries no field at all rather than an empty one.
        if self.what_you_will_see is not None:
            out["what_you_will_see"] = list(self.what_you_will_see)
        if self.watch is not None:
            out["watch"] = dict(self.watch)
        if self.spool:
            out["spool"] = self.spool
        if self.kept_design:
            out["kept_design"] = dict(self.kept_design)
        return out


def _status_name(state: Any) -> str:
    """The printer status as a lowercase string.

    Reads ``PrinterStatus`` by value rather than importing it, so this module
    stays free of the adapter package and tolerates an adapter that answers
    with a plain string.
    """
    raw = getattr(state, "value", state)
    return str(raw or "").strip().lower()


def _reading_after_command(adapter: Any, sent_at: float) -> tuple[str | None, dict[str, Any]]:
    """The printer's state — but only if the printer said so after the command.

    Returns ``(status_name, evidence)``, where *status_name* is ``None`` when
    no reading postdates the command.  ``state_age_seconds`` is ``None`` for
    adapters that query the printer on every call, which are current by
    construction; it is a real age only for the push-cache adapters, and there
    a reading older than the command is about the previous job.
    """
    try:
        from kiln.printers.engagement import internal_read

        # Kiln corroborating the command it just sent, on the machine it just
        # sent it to.  Its own follow-up read, never a user command.
        with internal_read():
            state = adapter.get_state()
    except Exception as exc:  # noqa: BLE001 - any transport failure is "no reading"
        return None, {"corroboration": "unavailable", "detail": str(exc)}

    elapsed = max(0.0, time.monotonic() - sent_at)
    name = _status_name(getattr(state, "state", None))
    age = getattr(state, "state_age_seconds", None)

    if age is None:
        return name, {"corroboration": "live", "printer_state": name}
    if float(age) <= elapsed + _AGE_TOLERANCE_S:
        return name, {
            "corroboration": "after_command",
            "printer_state": name,
            "reading_age_seconds": float(age),
        }
    return None, {
        "corroboration": "predates_command",
        "printer_state": name,
        "reading_age_seconds": float(age),
        "seconds_since_command": round(elapsed, 1),
    }


def _what_you_will_see(adapter: Any) -> tuple[str, ...] | None:
    """The start narrative for *adapter*, or ``None`` -- never an exception.

    One more thing a verdict must not fail over: the verdict is the answer
    to "did it start", and a courtesy line that could not be composed is
    not evidence either way.
    """
    try:
        from kiln.start_narrative import start_narrative

        lines = start_narrative(adapter)
    except Exception:  # noqa: BLE001 -- the verdict stands without the courtesy line
        return None
    return tuple(lines) if lines else None


def _local_print_file(file_name: str, print_file: str | None) -> str | None:
    """The sliced file on this computer behind a start: the one the door
    named, the name itself when it is a file here, else the file Kiln
    sliced under that name.  ``None`` when there is none.  Never raises."""
    try:
        for candidate in (print_file, file_name):
            if isinstance(candidate, str) and candidate and os.path.isfile(candidate):
                return candidate
        from kiln.monitor_twin import printed_files_for

        files = printed_files_for(os.path.basename(str(file_name or ""))) or {}
        for candidate in (*(files.get("models") or ()), files.get("gcode")):
            if isinstance(candidate, str) and os.path.isfile(candidate):
                return candidate
    except Exception:  # noqa: BLE001 -- no file is no file
        logger.debug("print file not found for the watch plan", exc_info=True)
    return None


def _stated_length_s(local: str | None) -> float | None:
    """How long the sliced file itself says the print takes, or ``None``."""
    if not local:
        return None
    try:
        from kiln.slicer_estimate import read_estimate

        seconds = (read_estimate(local) or {}).get("seconds")
        return float(seconds) if isinstance(seconds, (int, float)) and seconds > 0 else None
    except Exception:  # noqa: BLE001 -- a file that states no time states none
        return None


def _watch_plan(adapter: Any, file_name: str, print_file: str | None = None) -> dict[str, Any] | None:
    """The watch plan this start carries, or ``None`` if none could be built.
    The clock of what the person is shown starts here (:mod:`kiln.report_clock`)."""
    from kiln import report_clock

    plan = _plan_for(adapter, file_name, print_file)
    report_clock.begin(adapter, plan)
    for used in ("wait_note", "wait_setting"):
        # Already said in the plan's own words.
        (plan or {}).pop(used, None)
    return plan


def _plan_for(adapter: Any, file_name: str, print_file: str | None) -> dict[str, Any] | None:
    """The plan :func:`_watch_plan` starts the clock of.

    Kiln's servers are asked for it (:mod:`kiln._pro_watch_plan_bridge`);
    when they do not answer, the plan is the one :mod:`kiln.watch_plan`
    builds on every install.  Its length is the time the sliced file itself
    states, when that file is on this computer; no length is read off the
    printer.  Optional, never a reason for a start to fail: the print is
    already running.
    """
    try:
        from kiln.mcp_tasks import host_runs_tasks
        from kiln.report_clock import name_to_call
        from kiln.watch_plan import build_watch_plan

        local = _local_print_file(file_name, print_file)
        length = _stated_length_s(local)
        from kiln.agent_host import connected_host
        from kiln.watch_plan import wait_for_host

        fits = wait_for_host(connected_host())
        floor = build_watch_plan(
            wait_s=fits.seconds, background=host_runs_tasks(), estimated_s=length,
            printer=name_to_call(adapter), wait_note=fits.note, wait_setting=fits.setting,
        )
    except Exception:  # noqa: BLE001 -- a plan nobody could build is no plan
        logger.debug("watch plan unavailable", exc_info=True)
        return None
    # Kiln's servers are asked when to look at this print; the plan built
    # here stands whenever they do not answer (kiln._pro_watch_plan_bridge).
    try:
        from kiln._pro_watch_plan_bridge import watch_plan_for

        return watch_plan_for(adapter, floor=floor, local_file=local, estimated_s=length)
    except Exception:  # noqa: BLE001 -- the plan built here stands
        logger.debug("watch plan not asked for", exc_info=True)
        return floor


def resolve_print_start(
    adapter: Any,
    result: Any,
    *,
    sent_at: float,
    file_name: str = "",
    vendor_start_block: bool = True,
    print_file: str | None = None,
) -> PrintStartVerdict:
    """Turn an adapter's ``PrintResult`` into the one verdict every door publishes.

    Args:
        adapter: The printer adapter the command was sent through.  Only
            ``get_state()`` is called, and only to corroborate.
        result: The ``PrintResult`` returned by ``adapter.start_print``.
        sent_at: ``time.monotonic()`` captured immediately BEFORE the
            ``start_print`` call.  This is what makes a reading's age mean
            something: it is the line between "about the previous job" and
            "about this one".
        file_name: The file being printed, for the message.
        vendor_start_block: Whether the file will run the printer's own
            start routine.  ``True`` for every fresh print; a door that
            starts a resume-mode 3MF (whose preamble is Kiln's own resume
            moves, not the vendor's start routine) passes ``False``
            so the verdict does not describe moves that file will not make.
        print_file: The sliced file on this computer that was sent, when the
            door has it; the watch plan is told the length it states.
    """
    adapter_ok = bool(getattr(result, "success", False))
    adapter_message = str(getattr(result, "message", "") or "")
    adapter_code = str(getattr(result, "code", "") or "")
    job_id = getattr(result, "job_id", None)
    # In a sentence the file's name is fenced: the name is the file's, not Kiln's.
    said = fence(file_name) if file_name else "the file"

    if not adapter_ok and getattr(result, "refused_before_send", False) is True:
        # Kiln refused before any command went out.  Nothing was sent, so
        # the printer has nothing to confirm or refute and is not asked.
        try:
            from kiln.print_signoff import note_refused_before_send

            note_refused_before_send()
        except Exception:  # noqa: BLE001 -- a mark never changes the verdict
            logger.debug("refusal not marked", exc_info=True)
        return PrintStartVerdict(
            state=FAILED,
            message=adapter_message or f"Kiln did not start {said}, and sent the printer nothing.",
            job_id=job_id,
            evidence={
                "corroboration": "not_needed",
                "refused_before_send": True,
                "adapter_reported_success": False,
                "adapter_message": adapter_message,
            },
            code=adapter_code or CODE_NOT_SENT,
        )

    if adapter_code == "TOOL_SLOT_START_UNCONFIRMED":
        return PrintStartVerdict(
            state=ACCEPTED, message=adapter_message, job_id=job_id,
            evidence={"corroboration": "unconfirmed", "resend": False},
            watch=_watch_plan(adapter, file_name, print_file),
        )

    if adapter_code == CODE_START_NOT_CONFIRMED:
        return PrintStartVerdict(
            state=FAILED, message=adapter_message, job_id=job_id,
            evidence={"corroboration": "unconfirmed", "resend": False}, code=adapter_code,
        )

    status, evidence = _reading_after_command(adapter, sent_at)
    evidence["adapter_reported_success"] = adapter_ok
    evidence["adapter_message"] = adapter_message

    if adapter_ok:
        # The adapter's own message carries detail this layer does not have —
        # the transient state it saw, and any pre-print warnings (AMS color
        # mismatch) it appended.  Keep it verbatim; only the state is ours.
        state = STARTED if status in _RUNNING else ACCEPTED
        return PrintStartVerdict(
            state=state,
            message=adapter_message or f"Print command accepted for {said}.",
            job_id=job_id,
            evidence=evidence,
            # The printer has the job, so its start routine is what happens
            # next -- the moment to say what that looks like.  Nothing is
            # attached to a refusal below: no start, nothing to watch.
            what_you_will_see=_what_you_will_see(adapter) if vendor_start_block else None,
            watch=_watch_plan(adapter, file_name, print_file),
            code=adapter_code,
            spool=spool if isinstance(spool := getattr(result, "spool_said", None), str) else None,
            kept_design=kept if isinstance(kept := getattr(result, "kept_design", None), dict) else None,
        )

    if status in _REFUTES_START:
        return PrintStartVerdict(
            state=FAILED,
            message=adapter_message or f"The printer did not start {said}.",
            job_id=job_id,
            evidence=evidence,
            code=adapter_code or CODE_PRINTER_DID_NOT_START,
        )

    # The adapter says it failed and the printer has not been heard from since
    # the command — or has, and is busy.  Either way the failure is not
    # supported, so it is not published.
    if status is None:
        detail = (
            "Nothing has been heard from the printer since the command went out, "
            "so whether it started is not yet known."
        )
    else:
        detail = f"The printer reports {status}."
    return PrintStartVerdict(
        state=ACCEPTED,
        message=(
            f"Print command accepted for {said}. {detail} The start check's "
            f"failure verdict came from a reading that does not postdate this "
            f"command, so it is not evidence about this job — call "
            f"`printer_status` to confirm."
        ),
        job_id=job_id,
        evidence=evidence,
        # Accepted is accepted: if the job did go through, the start routine
        # is running now and the reader is watching it -- exactly when the
        # list earns its place.
        what_you_will_see=_what_you_will_see(adapter) if vendor_start_block else None,
        watch=_watch_plan(adapter, file_name, print_file),
    )
