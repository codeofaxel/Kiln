"""The reply for a printer that is set up and did not let Kiln talk to it.

Every printer door words this case through one helper
(``kiln.server._printer_failure``, which calls :func:`miss_of` and
:func:`reply`), so the reply names the printer, says why as far as Kiln can
tell, what to do next and what still works, whichever door it came through.
A reader branches on ``error.code`` and ``cause``, never on the sentence; the
failure's own technical text is under ``error.detail``.

``error.code``:

``PRINTER_DID_NOT_ANSWER``
    A printer is set up and Kiln got no answer it could use from it.
``PRINTER_REFUSED_ACCESS``
    A printer is set up, answered, and turned down the access code, API key
    or password Kiln has for it.
``PRINTER_SETUP_INCOMPLETE``
    A printer has an address in Kiln, and a setting Kiln needs to connect to
    it is missing.

``NO_PRINTER_CONFIGURED`` (no printer set up on this computer at all) is
answered by ``kiln.server._no_printer_refusal``, never here.

``cause`` is the same word a status reading carries in ``printer.cause``
(:data:`kiln.printers.base.CAUSE_POWERED_OFF` and its siblings), or
:data:`CAUSE_SETUP_INCOMPLETE`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from kiln.failure_kind import named_code, retryable
from kiln.plain_words import detail_of
from kiln.printer_backends import ConnectionNeed, backend_for
from kiln.printers.base import (
    CAUSE_CONNECTION_LIMIT,
    CAUSE_POWERED_OFF,
    CAUSE_SILENT,
    CAUSE_WRONG_ACCESS_CODE,
    CODE_DID_NOT_ANSWER,
    CODE_REFUSED_ACCESS,
    PrinterError,
    diagnose_read_failure,
    reads_as_credentials_refusal,
)

DID_NOT_ANSWER = CODE_DID_NOT_ANSWER
REFUSED_ACCESS = CODE_REFUSED_ACCESS
SETUP_INCOMPLETE = "PRINTER_SETUP_INCOMPLETE"
#: Every code this module answers with.
CODES = frozenset({DID_NOT_ANSWER, REFUSED_ACCESS, SETUP_INCOMPLETE})

#: ``cause`` for a printer whose setup in Kiln is missing a setting.
CAUSE_SETUP_INCOMPLETE = "setup_incomplete"

#: The keys a printer's credential is saved under (:mod:`kiln.printer_backends`).
_CREDENTIAL_KEYS = ("access_code", "api_key")

#: How each cause of a printer that did not answer reads after its name.
_NO_ANSWER_CLAUSE = {
    CAUSE_POWERED_OFF: "didn't answer",
    CAUSE_CONNECTION_LIMIT: "has no connection free for Kiln",
    CAUSE_SILENT: "is on the network but isn't reporting",
}


class PrinterSetupIncomplete(RuntimeError):
    """A printer has an address in Kiln, and a setting Kiln needs to connect
    to it is missing.

    *missing* is the setting in a person's words ("OctoPrint API key"),
    *backend* the printer type it belongs to, *setting* where Kiln looked for
    it (said under ``detail``, never in the sentence).
    """

    code = SETUP_INCOMPLETE

    def __init__(self, missing: str, *, backend: str = "", key: str = "", setting: str = "") -> None:
        self.missing = missing
        self.backend = backend
        self.key = key
        self.detail = f"{setting} is not set" if setting else ""
        super().__init__(
            f"This printer is set up in Kiln without its {missing}, so Kiln can't connect to it."
        )


@dataclass(frozen=True)
class Miss:
    """Which case a printer failure is, the reading's cause, and the next
    step for a printer that did not answer."""

    code: str
    cause: str
    remedy: str = ""


def miss_of(
    exc: BaseException | None,
    *,
    evidence: Callable[[], Mapping[str, Any]] | None = None,
) -> Miss | None:
    """The case *exc* is, or ``None`` for a failure that is not about
    reaching a printer that is set up.

    A printer failure that names its own code (other than one of
    :data:`CODES`) is ``None``: its own words stand.  *evidence* is asked
    only for a printer that did not answer, for the keyword arguments of
    :func:`kiln.printers.base.diagnose_read_failure` (its address, port and
    how many of this computer's Kiln servers hold one of its connections).
    """
    if isinstance(exc, PrinterSetupIncomplete):
        return Miss(SETUP_INCOMPLETE, CAUSE_SETUP_INCOMPLETE)
    if not isinstance(exc, PrinterError):
        return None
    named = named_code(exc)
    if named is not None and named not in CODES:
        return None
    if named == REFUSED_ACCESS or (named is None and reads_as_credentials_refusal(str(exc))):
        return Miss(REFUSED_ACCESS, CAUSE_WRONG_ACCESS_CODE)
    if named == DID_NOT_ANSWER or retryable(exc) is True:
        facts = dict(evidence() if evidence is not None else {})
        diagnosis = diagnose_read_failure(str(exc), **facts)
        if diagnosis.cause == CAUSE_WRONG_ACCESS_CODE:
            return Miss(REFUSED_ACCESS, CAUSE_WRONG_ACCESS_CODE)
        return Miss(DID_NOT_ANSWER, diagnosis.cause, diagnosis.remedy)
    return None


def _need(backend: str | None, key: str = "") -> ConnectionNeed | None:
    """The setting *backend* saves under *key*, else its credential."""
    found = backend_for(backend or "")
    if found is None:
        return None
    for need in found.needs:
        if (key and need.key == key) or (not key and need.key in _CREDENTIAL_KEYS):
            return need
    return None


def _where(need: ConnectionNeed | None) -> str:
    """Where *need* is found, as its own sentence, or ``""``."""
    if need is None or not need.where:
        return ""
    return f"The {need.name} is {need.where}. "


def _detail(exc: BaseException) -> str:
    """The failure's technical text, and the specifics it carries."""
    from kiln.redaction import redact_for_report

    own = getattr(exc, "detail", "")
    shown = detail_of(exc)
    if isinstance(own, str) and own.strip() and own.strip() not in shown:
        shown = f"{shown} ({redact_for_report(own.strip())})"
    return shown


def reply(
    exc: BaseException,
    miss: Miss,
    *,
    doing: str,
    printer: str | None = None,
    backend: str | None = None,
    always: str = "",
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The whole reply for *miss*: the sentence, the code, ``cause``, the
    printer's name and the technical text under ``error.detail``.

    *doing* is what the door was asked to do ("list the printer files"),
    *printer* the printer's saved name, *backend* its printer type, and
    *always* a line the door says whatever the cause, said right after the
    first sentence.  *extra* is merged beside ``error``.
    """
    name = printer or "the printer"
    lead = f"Kiln couldn't {doing}"
    hint = ""
    if miss.code == DID_NOT_ANSWER:
        clause = _NO_ANSWER_CLAUSE.get(miss.cause, "didn't answer")
        first = f"{lead}: {name} {clause}."
        then = miss.remedy
        retry = True
    elif miss.code == REFUSED_ACCESS:
        need = _need(backend)
        what = need.name if need is not None else "access code"
        first = f"{lead}: {name} turned down the {what} Kiln has for it."
        then = f"{_where(need)}Save the current one in Kiln, then try again."
        hint = f"Ask the person for {name}'s current {what} and save it for them in Kiln, then try again. Never show them tool names."
        retry = False
    else:
        missing = getattr(exc, "missing", "") or "settings"
        need = _need(getattr(exc, "backend", "") or backend, getattr(exc, "key", ""))
        first = f"{lead}: {name} is set up in Kiln without its {missing}, so Kiln can't connect to it."
        then = f"{_where(need)}Save it in Kiln, then try again."
        hint = f"Ask the person for {name}'s {missing} and save it for them in Kiln, then try again. Never show them tool names."
        retry = False
    still = f"Everything in Kiln that doesn't need {name} still works."
    message = " ".join(part.strip() for part in (first, always, then, still) if part and part.strip())
    payload: dict[str, Any] = {
        "success": False,
        "error": {"code": miss.code, "message": message, "retryable": retry, "detail": _detail(exc)},
        "cause": miss.cause,
    }
    if printer:
        payload["printer_name"] = printer
    if hint:
        payload["agent_hint"] = hint
    if extra:
        payload.update(extra)
    return payload


__all__ = [
    "CAUSE_SETUP_INCOMPLETE", "CODES", "DID_NOT_ANSWER", "Miss", "PrinterSetupIncomplete",
    "REFUSED_ACCESS", "SETUP_INCOMPLETE", "miss_of", "reply",
]
