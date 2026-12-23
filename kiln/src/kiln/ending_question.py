"""The one question a print's ending can owe the person, and how each answer
is recorded.

Two endings are asked about, once each:

* a **stop**: the printer stopped the print and named no cause;
* a **cancel**: someone stopped the print.

A third is asked of a print that was an experiment
(:mod:`kiln.experimental_print`), however it ended:

* an **experiment**: how the part came out.

Only the person knows whether the part was coming out bad.  A row carries the
question until it is answered or the person has nothing to add
(``KilnDB.mark_ending_asked``).  Every door that tells an agent a print ended
reads :func:`for_row` or :func:`for_printer`; none words the question itself.

The slot holds one question.  An ending that owes none of its own carries the
question its print owes once it came out
(:func:`kiln.after_print_question.for_the_ending`), when there is one, and
otherwise the question waiting about its printer
(:func:`kiln._pro_printer_checkin_bridge.for_the_ending`), when there is one.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from kiln.failure_vocabulary import ending_verdict, ending_wants_a_question

_logger = logging.getLogger(__name__)

#: How long after an ending the question rides the tool that reported it.
AT_THE_ENDING_S = 15 * 60

QUESTIONS: dict[str, str] = {
    "stop": (
        "Your print stopped and the printer gave no reason. Did it come out "
        "bad, or did something stop it?"
    ),
    "cancel": "That print was stopped before it finished. Was it going wrong, or did you just stop it?",
    "experiment": (
        "That print used nozzles of different sizes at once, which Kiln has not proven on a "
        "printer. How did it come out?"
    ),
}

#: What to send for each thing the person can say.  ``{job_id}`` is the row's.
ANSWERS: dict[str, dict[str, str]] = {
    "stop": {
        "it came out bad": (
            'record_print_outcome(job_id="{job_id}", outcome="failed", determined_by="user_reported") '
            "(add failure_mode when they name the defect)"
        ),
        "the power went out": (
            'record_print_outcome(job_id="{job_id}", outcome="failed", '
            'failure_mode="power_loss", determined_by="user_reported")'
        ),
        "the filament ran out": (
            'record_print_outcome(job_id="{job_id}", outcome="failed", '
            'failure_mode="filament_runout", determined_by="user_reported")'
        ),
        "the printer faulted": (
            'record_print_outcome(job_id="{job_id}", outcome="failed", '
            'failure_mode="mechanical", determined_by="user_reported")'
        ),
        "the nozzle clogged": (
            'record_print_outcome(job_id="{job_id}", outcome="failed", '
            'failure_mode="clog", determined_by="user_reported")'
        ),
        "they cannot say": 'record_print_outcome(job_id="{job_id}", outcome="{outcome}", ending_asked=True)',
    },
    "cancel": {
        "it was going wrong": (
            'record_print_outcome(job_id="{job_id}", outcome="failed", determined_by="user_reported") '
            "(add failure_mode when they name the defect)"
        ),
        "they just stopped it": 'record_print_outcome(job_id="{job_id}", outcome="cancelled", ending_asked=True)',
    },
    "experiment": {
        "it came out well": (
            'record_print_outcome(job_id="{job_id}", outcome="success", quality_grade="good", '
            'determined_by="user_reported") (add notes in their words)'
        ),
        "it came out, with flaws": (
            'record_print_outcome(job_id="{job_id}", outcome="success", quality_grade="poor", '
            'determined_by="user_reported") (add notes in their words: what looked wrong, and on which part)'
        ),
        "it came out bad": (
            'record_print_outcome(job_id="{job_id}", outcome="failed", determined_by="user_reported") '
            "(add failure_mode when they name the defect)"
        ),
        "they cannot say": 'record_print_outcome(job_id="{job_id}", outcome="{outcome}", ending_asked=True)',
    },
}


def experiment_owes(row: dict[str, Any] | None) -> bool:
    """Whether *row* is an experimental print whose ending the person has
    not yet spoken to: it carries an experiment's word, it has ended, and
    nobody has reported on it or been asked."""
    if not isinstance(row, dict) or row.get("stop_reason_asked"):
        return False
    from kiln.experimental_print import read_recorded

    return (
        read_recorded(row.get("experiment")) is not None
        and ending_verdict(row.get("outcome")) is not None
        and row.get("determined_by") != "user_reported"
    )

RULE = (
    "Ask once, in your own words, at a natural moment. Record what they say "
    "and never pick an answer for them. If they do not answer, leave it."
)


def for_row(row: dict[str, Any] | None, *, about: str | None = None) -> dict[str, Any] | None:
    """The question *row* owes, or ``None``.  *about* forces the kind for a
    row whose ending is not written yet (a cancel Kiln just sent)."""
    if not isinstance(row, dict) or row.get("stop_reason_asked"):
        return None
    kind = about or ending_wants_a_question(
        row.get("outcome"), row.get("failure_mode"), row.get("determined_by")
    )
    if kind not in QUESTIONS and experiment_owes(row):
        kind = "experiment"
    if kind not in QUESTIONS:
        return None
    job_id = str(row.get("job_id") or "")
    if not job_id:
        return None
    outcome = "cancelled" if kind == "cancel" else str(row.get("outcome") or "failed")
    return {
        "about": kind,
        "job_id": job_id,
        "question": QUESTIONS[kind],
        "record": {said: call.format(job_id=job_id, outcome=outcome) for said, call in ANSWERS[kind].items()},
        "rule": RULE,
    }


def _filed_name(printer_name: str | None) -> str | None:
    """*printer_name*, or the name the active printer's rows are filed under."""
    if printer_name:
        return printer_name
    import kiln.server as server
    from kiln.printers.base import outcome_printer_name

    return outcome_printer_name(server._get_adapter()) or None


def _with_its_cause(row: dict[str, Any], db: Any) -> dict[str, Any]:
    """*row*, once the reading of the code its print stopped on has had a
    moment to arrive (:func:`kiln.auto_record_hook.name_failure`): a stop
    whose cause is known owes no question."""
    from kiln.failure_vocabulary import UNNAMED_CAUSE

    if row.get("failure_mode") != UNNAMED_CAUSE or not row.get("print_error"):
        return row
    from kiln.auto_record_hook import name_failure

    name_failure(db, row["id"], row["print_error"])
    return db.get_print_outcome(row["job_id"]) or row


def for_printer(
    printer_name: str | None, *, cancelling: bool = False, db: Any = None, experiment_only: bool = False,
) -> dict[str, Any] | None:
    """The question the print that just ended on *printer_name* owes, or
    ``None``.  *cancelling* is the cancel tool's own call: the newest row is
    asked about as a cancel even while its ending is still being written.
    *experiment_only* asks only about an experiment (a print that finished
    owes no other question).
    Never raises: a question is never worth failing the tool that carries it.
    """
    try:
        if db is None:
            from kiln.persistence import get_db

            db = get_db()
        printer_name = _filed_name(printer_name)
        if not printer_name:
            return None
        row = db.latest_outcome_row(printer_name)
        if row is None:
            return None
        if cancelling and row.get("outcome") in ("pending", "cancelled"):
            return for_row(row, about="cancel")
        when = row.get("ended_at") or row.get("created_at") or 0
        if time.time() - float(when) > AT_THE_ENDING_S:
            return None
        if experiment_only and not experiment_owes(row):
            return None
        return for_row(_with_its_cause(row, db))
    except Exception:  # noqa: BLE001
        _logger.debug("ending question not read", exc_info=True)
        return None


def about_the_printer(printer_name: str | None) -> dict[str, Any] | None:
    """The question waiting about the printer whose print just ended, or
    ``None``.  Never raises."""
    try:
        from kiln._pro_printer_checkin_bridge import for_the_ending

        return for_the_ending(_filed_name(printer_name))
    except Exception:  # noqa: BLE001
        _logger.debug("printer question not read", exc_info=True)
        return None


def about_the_print(printer_name: str | None) -> dict[str, Any] | None:
    """The question the print that just came out on *printer_name* owes the
    person, as Kiln's servers sent it, or ``None``.  Never raises."""
    try:
        from kiln.after_print_question import for_the_ending

        return for_the_ending(_filed_name(printer_name))
    except Exception:  # noqa: BLE001
        _logger.debug("after-print question not read", exc_info=True)
        return None


def attach(
    result: dict[str, Any], printer_name: str | None = None, *, cancelling: bool = False,
    ending_can_owe: bool = True,
) -> dict[str, Any]:
    """*result* with ``ask_the_person``: the question the ending owes, else
    the one its print owes now it came out, else the one waiting about its
    printer.  Never two.  *ending_can_owe* is false for an ending that owes
    no question of its own (a print that finished), which is still asked
    about when it was an experiment."""
    if isinstance(result, dict) and result.get("success") is not False:
        ask = (
            for_printer(printer_name, cancelling=cancelling) if ending_can_owe
            else for_printer(printer_name, experiment_only=True)
        )
        if not ask:
            ask = about_the_print(printer_name)
        if not ask:
            ask = about_the_printer(printer_name)
        if ask:
            result["ask_the_person"] = ask
    return result
