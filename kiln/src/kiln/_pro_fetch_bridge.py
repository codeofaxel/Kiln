"""Public-Kiln -> Kiln's servers: which of a printer's own files to copy.

``fetch_from_printer`` copies files from a person's printer onto their own
computer.  Which files, what each one is, and what to tell the person about
them are answered by Kiln's servers (https://kiln3d.com), in two asks:
``look`` (what to look at on the printer) and ``pick`` (which of what was
found to copy).  This module is the courier: it asks, and says why when no
answer came.  Nothing here decides which files matter.

What goes up is the printer's catalog model, its kind of connection, the
reason given for the copy, and, for ``pick``, what the look found: names,
sizes and a few short readings (``printer_reading``).  The reason, the
reading and the names and sizes of files the person handed over first lose
every address, serial and code this computer holds for its printers
(:func:`kiln.outbound_guard.scrub_relayed`); the reason and the handed names
then pass the general scrub (:func:`kiln.outbound_guard.scrub`), which takes
out addresses, home folders and labelled secrets.  A file's contents never
leave this computer.

Free on every plan for a signed-in account.  An ask comes back as the
servers' answer, or as a :class:`kiln.served_answer.Miss` (offline, signed
out, no answer, refused): the tool copies nothing and says why once, in
:func:`miss_sentence`.  Never raises.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from kiln import served_answer

logger = logging.getLogger(__name__)

#: The served door that answers which files to copy.
WIRE_TOOL = "printer_fetch_plan"
#: What the person reached for, in the sign-in sentence ("... is free to use").
SIGN_IN_NAME = "Kiln's pick of printer files to copy"
#: A person is waiting on each ask.
TIMEOUT_S: float = 30.0
#: After Kiln's servers leave an ask unanswered, how long they are left alone.
SERVICE_BACKOFF_S: float = 300.0
_service_down_until: float = 0.0
_service_down_miss: served_answer.Miss | None = None

__all__ = ["SERVICE_BACKOFF_S", "SIGN_IN_NAME", "TIMEOUT_S", "WIRE_TOOL", "ask", "miss_sentence"]


def ask(
    stage: str,
    *,
    printer_model: str,
    backend: str,
    purpose: str,
    printer_reading: dict[str, Any] | None = None,
    handed: list[dict[str, Any]] | None = None,
    batch: int | None = None,
) -> tuple[dict[str, Any] | None, served_answer.Miss | None]:
    """One ask: ``(answer, None)``, or ``(None, miss)`` when none came.

    *handed* (the names and sizes of files the person handed over) and
    *batch* (how many printers one call covers) are sent only when given.
    """
    global _service_down_until, _service_down_miss
    wait = _service_down_until - time.monotonic()
    if wait > 0:
        last = _service_down_miss or served_answer.Miss("unanswered", code="SERVER_UNREACHABLE")
        return None, served_answer.Miss(last.cause, last.code, last.detail, retry_after_s=wait)
    try:
        from kiln.server import _pro_api_call
    except Exception:  # noqa: BLE001 -- an install that cannot open the door has no answer
        return None, served_answer.Miss("unanswered", detail="the served door could not be opened on this install")
    from kiln.outbound_guard import scrub, scrub_relayed

    kwargs: dict[str, Any] = {
        "printer_model": printer_model, "backend": backend, "purpose": scrub(scrub_relayed(purpose)), "stage": stage,
    }
    if printer_reading is not None:
        kwargs["printer_reading"] = scrub_relayed(printer_reading)
    if handed:
        kwargs["handed"] = scrub(scrub_relayed(handed))
    if batch is not None:
        kwargs["batch"] = int(batch)
    try:
        answer = _pro_api_call(WIRE_TOOL, _timeout=TIMEOUT_S, _asked_by_user=True, _feature=SIGN_IN_NAME, **kwargs)
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("%s not served", WIRE_TOOL, exc_info=True)
        return None, _no_answer(served_answer.classify_transport_error(exc))
    if isinstance(answer, dict) and answer.get("success") is True and answer.get("stage", stage) == stage:
        return answer, None
    miss = served_answer.classify_answer(answer) or served_answer.Miss("unanswered", detail="an answer with no plan in it")
    if isinstance(answer, dict) and answer.get("code") == "SERVER_UNREACHABLE":
        miss = _no_answer(miss)
    return None, miss


def _no_answer(miss: served_answer.Miss) -> served_answer.Miss:
    """*miss*, after leaving Kiln's servers alone for a while when it is their silence."""
    global _service_down_until, _service_down_miss
    if miss.cause == "unanswered":
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        _service_down_miss = miss
    return miss


def miss_sentence(miss: served_answer.Miss, *, printer: str) -> str:
    """The one sentence for an ask with no answer: nothing was copied, why, and the fix."""
    return served_answer.sentence(
        miss,
        feature="servers",
        on_the_line=f"Kiln's servers choose which of {printer}'s files to copy",
        cannot="ask them",
        wont="copied nothing",
        then=f"try again{served_answer.free_account_note(miss)}",
    )


def _reset_for_tests() -> None:
    global _service_down_until, _service_down_miss
    _service_down_until = 0.0
    _service_down_miss = None
