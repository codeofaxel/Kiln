"""Public Kiln -> Kiln's servers: will this part stay put on the plate?

Whether a part stays standing while it prints, or is tall enough for what it
stands on to get knocked over, is answered by Kiln's servers
(https://kiln3d.com), free with a Kiln account.  Kiln Pro has the answer
tuned to the printer named (https://kiln3d.com/pricing).  This module is the
courier every door in this package uses for that one question: it sends the
part, brings the answer back as it was given, and says why when none came.
Nothing here works the answer out, and no door words one of its own.

An ask comes back as one :class:`OnThePlate`:

* ``checked`` with the answer: whether it stays put, the level, and the one
  sentence to say (:attr:`OnThePlate.said`), which already carries what to do;
* ``refused``: Kiln's servers read the file and it cannot be judged (a flat
  file, an empty one).  Their sentence is said as written.  Never a pass;
* not checked: this computer is offline, Kiln is signed out, the servers did
  not answer, or they said no.  A rough look at the part's outer size
  (:mod:`kiln.stays_put_rough`) stands in: a tall, thin part is answered
  "may get knocked over" and told how to get the exact check; any other
  part is left unflagged (``quiet``), with nothing said about it in a
  report and never called stable.  A file the rough look cannot read is
  said as not checked, with why and the fix.

With kiln-pro on this computer the same answer is made here, by the same
function that answers the wire.  Never raises.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

from kiln import served_answer
from kiln.served_answer import Miss

logger = logging.getLogger(__name__)

#: The served tool that answers, and how it is asked this question.
WIRE_TOOL = "check_assembly_stands"
WHERE = "on_the_plate"
#: The parameter the part travels under: a list of one file.
FILE_PARAM = "part_paths"
#: The three answers, as the reply's ``level`` names them.
HOLDS = "holds"
MAY = "may_get_knocked_over"
LIKELY = "likely_knocked_over"
LEVELS = (HOLDS, MAY, LIKELY)
#: A person asking waits this long for the answer; a step on the way to a
#: print waits :data:`BRIEF_TIMEOUT_S`.
TIMEOUT_S: float = 60.0
BRIEF_TIMEOUT_S: float = 15.0
#: After the servers leave an ask unanswered, how long a step on the way to a
#: print is answered "not checked" at once instead of waiting again.
SERVICE_BACKOFF_S: float = 300.0

_service_down_until: float = 0.0

__all__ = ["HOLDS", "LEVELS", "LIKELY", "MAY", "OnThePlate", "WIRE_TOOL", "on_the_plate"]


@dataclass(frozen=True)
class OnThePlate:
    """One answer to "does this part stay put on the plate"."""

    #: Kiln's servers gave an answer about this part.
    checked: bool
    #: Whether it stays put; ``None`` whenever ``checked`` is false.
    stays: bool | None = None
    #: One of :data:`LEVELS`; empty whenever ``checked`` is false.
    level: str = ""
    #: The one sentence to say, whichever of the three this is.
    said: str = ""
    #: The answer's reason alone, without what to do about it, for a door
    #: that says its own brim or raft after it.  Empty when not checked.
    reason: str = ""
    #: A flat base this many mm across under the part would hold it, when
    #: the servers said so.
    base_across_mm: float | None = None
    #: The servers read the file and it cannot be judged.
    refused: bool = False
    #: Which printer the answer was tuned to, in words.
    tuned_to: str = ""
    #: Why no answer came: offline, signed_out, unanswered or refused.
    cause: str = ""
    #: What the next plan adds, when the servers said so.
    upgrade: dict[str, Any] | None = None
    #: The servers gave no answer and this is a rough look at the part's
    #: outer size instead.
    rough: bool = False

    @property
    def quiet(self) -> bool:
        """No answer came, and a rough look found nothing to flag: a report
        says nothing about it, and nothing calls the part stable."""
        return self.rough and not self.checked and not self.refused

    @property
    def at_risk(self) -> bool:
        """Checked, and it does not stay put."""
        return self.checked and self.stays is False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "checked": self.checked,
            "stays_on_plate": self.stays,
            "level": self.level,
            "message": self.said,
        }
        if self.refused:
            out["refused"] = True
        if self.tuned_to:
            out["tuned_to"] = self.tuned_to
        if self.rough:
            out["rough"] = True
        if self.cause:
            out["why_not_checked"] = self.cause
        if self.upgrade:
            out["upgrade"] = self.upgrade
        return out


def on_the_plate(
    model_path: str,
    *,
    material: str = "",
    printer: str = "",
    layer_height_mm: float | None = None,
    brief: bool = False,
) -> OnThePlate:
    """Ask whether the part at *model_path* stays put while it prints.

    *material* and *printer* are sent when known.  A printer is sent with
    its model when this computer knows it; with none named, the printer Kiln
    would choose for a check (the only one it knows of, for one) is sent,
    and the answer names it.  *brief* is for a step on the way to a print: a
    shorter wait, and no second wait while the servers are not answering.
    Never raises.
    """
    if not model_path or not os.path.isfile(str(model_path)):
        return OnThePlate(checked=False, cause="refused", said=_NO_FILE)
    kwargs: dict[str, Any] = {FILE_PARAM: [str(model_path)], "where": WHERE}
    if material and material.strip():
        kwargs["materials"] = material.strip()
    named = _the_printer(printer)
    if named is not None:
        kwargs["printers"] = [named]
    if layer_height_mm and layer_height_mm > 0:
        kwargs["layer_height_mm"] = float(layer_height_mm)
    local = _local(kwargs)
    if local is not _NOT_HERE:
        return _rough_instead(str(model_path), _read(local))
    key = _asked_key(kwargs)
    kept = _answers.get(key) if key is not None else None
    if kept is not None:
        return kept
    got = _rough_instead(str(model_path), _read(_served(kwargs, brief=brief)))
    if key is not None and got.checked and not got.rough:
        if len(_answers) >= _KEPT_ANSWERS:
            _answers.pop(next(iter(_answers)))
        _answers[key] = got
    return got


#: Answers from Kiln's servers kept for this run of Kiln, so one file asked
#: about by several doors on the way to one print is sent up once.  Keyed by
#: the file as it is on disk, the plan and everything else asked; only an
#: answer is kept, never a miss.  An install is one person's, so nothing here is
#: another account's.
_KEPT_ANSWERS = 64
_answers: dict[tuple, OnThePlate] = {}


def _asked_key(kwargs: dict[str, Any]) -> tuple | None:
    try:
        path = str(kwargs[FILE_PARAM][0])
        stat = os.stat(path)
    except (OSError, KeyError, IndexError):
        return None
    signed_in = ""
    try:
        import kiln.server as _srv

        bearer, _expired = _srv._served_bearer()
        signed_in = str(hash(bearer)) if bearer else ""
    except Exception:  # noqa: BLE001 -- no sign-in to tell answers apart by
        signed_in = ""
    plan = ""
    try:
        from kiln.licensing import get_tier

        plan = str(get_tier().value)
    except Exception:  # noqa: BLE001 -- an unreadable plan keys as none
        plan = ""
    return (
        os.path.abspath(path), stat.st_mtime_ns, stat.st_size, signed_in, plan,
        kwargs.get("materials", ""),
        tuple(tuple(sorted(p.items())) if isinstance(p, dict) else p for p in kwargs.get("printers") or ()),
        kwargs.get("layer_height_mm", 0.0),
    )


#: Said for a path that is not a file here: nothing was sent, so nothing
#: is said about Kiln's servers.
_NO_FILE = (
    "That file is not on this computer, so Kiln has not checked whether it stays put on the plate. "
    "That is not a pass."
)

#: ``_local``'s answer when kiln-pro is not on this computer.
_NOT_HERE = object()


def _local(kwargs: dict[str, Any]) -> Any:
    """kiln-pro's answer, asked here exactly as the wire asks it."""
    try:
        from kiln_pro.assembly_stands import check_assembly_stands
    except ImportError:
        return _NOT_HERE
    try:
        return check_assembly_stands(
            list(kwargs[FILE_PARAM]),
            materials=kwargs.get("materials"),
            where=WHERE,
            printers=kwargs.get("printers"),
            layer_height_mm=kwargs.get("layer_height_mm", 0.2),
        )
    except Exception as exc:  # noqa: BLE001 -- said as not checked, never a traceback
        logger.warning("the on-the-plate check failed here: %s", exc)
        return served_answer.local_fault(exc)


def _served(kwargs: dict[str, Any], *, brief: bool) -> Any:
    """The servers' answer, or the :class:`Miss` that says why none came."""
    global _service_down_until
    wait = _service_down_until - time.monotonic()
    if brief and wait > 0:
        return Miss("unanswered", code="SERVER_UNREACHABLE", retry_after_s=wait)
    host = None
    try:
        import kiln.server as _srv
        from kiln import served_makes

        host = getattr(_srv, "_HOSTED_KILN_API_URL", None)
        bearer, expired = _srv._served_bearer()
        if not bearer:
            code = served_answer.SESSION_EXPIRED_CODE if expired is not None else "KILN_ACCOUNT_NOT_PAIRED"
            return Miss("signed_out", code)
        kwargs, refusal = served_makes.send_inputs(WIRE_TOOL, kwargs, {"files": {FILE_PARAM: "many"}})
        if refusal is not None:
            return served_answer.classify_answer(refusal) or Miss("unanswered")
        # A door asked directly is the person's ask; a step on the way to a print is not.
        asked_by_user = not brief
        answer = _srv._pro_api_call(
            WIRE_TOOL,
            _timeout=BRIEF_TIMEOUT_S if brief else TIMEOUT_S,
            _asked_by_user=asked_by_user,
            _feature="Kiln's check that a part stays put while it prints",
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("%s request failed", WIRE_TOOL, exc_info=True)
        miss = served_answer.classify_transport_error(exc, host=host)
        if miss.cause == "unanswered":
            _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        return miss
    if isinstance(answer, dict) and answer.get("code") == "SERVER_UNREACHABLE":
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
    return answer


def _read(answer: Any) -> OnThePlate:
    """*answer* as one :class:`OnThePlate`.  Only an answer to THIS question
    counts: anything else is said as not checked."""
    if isinstance(answer, Miss):
        return _not_checked(answer)
    if not isinstance(answer, dict):
        return _not_checked(Miss("unanswered", detail="not an answer"))
    mine = answer.get("where") == WHERE
    if mine and answer.get("success") is True:
        level = str(answer.get("level") or "")
        said = str(answer.get("verdict") or "").strip()
        stays = answer.get("stays_on_plate")
        if level in LEVELS and said and isinstance(stays, bool) and stays == (level == HOLDS):
            tuned = answer.get("tuned_to")
            upgrade = answer.get("upgrade")
            base = answer.get("wider_base")
            across = base.get("across_mm") if isinstance(base, dict) else None
            return OnThePlate(
                checked=True, stays=stays, level=level, said=said,
                reason=str(answer.get("reason") or "").strip(),
                base_across_mm=float(across) if isinstance(across, (int, float)) and not isinstance(across, bool) and across > 0 else None,
                tuned_to=str(tuned.get("said") or "") if isinstance(tuned, dict) else "",
                upgrade=upgrade if isinstance(upgrade, dict) else None,
            )
        return _not_checked(Miss("unanswered", detail="an answer that does not say"))
    refusal = served_answer.read_refusal(answer)
    if mine and answer.get("success") is False and refusal.said:
        return OnThePlate(checked=False, said=refusal.said, refused=True, cause="refused")
    miss = served_answer.classify_answer(answer)
    return _not_checked(miss or Miss("unanswered", detail="an answer to another question"))


def _the_printer(printer: str) -> dict[str, str] | None:
    """The printer to ask about, with its model when this computer knows
    it; ``None`` when there is none to name.  Never raises."""
    name = (printer or "").strip()
    try:
        if not name:
            from kiln.which_printer import which_printer

            name = (which_printer(None).printer or "").strip()
        if not name:
            return None
        from kiln.printer_model_resolver import resolve_printer_model_for

        model = (resolve_printer_model_for(name) or "").strip()
    except Exception:  # noqa: BLE001 -- the printer is a detail; the question still goes
        logger.debug("on the plate: the printer was not read", exc_info=True)
        return {"printer": name} if name else None
    return {"printer": name, "model": model} if model else {"printer": name}


#: How to get the exact check, by why it could not be had.
_EXACT_CHECK = {
    "signed_out": "Sign in to Kiln (free) for the exact check.",
    "offline": "The exact check runs on Kiln's servers when this computer is online.",
}
_EXACT_CHECK_LATER = "Kiln's servers gave no exact answer just now; try again in a minute for the exact check."
_ROUGH_TALL = "It is tall and thin, so it may get knocked over while it prints"


def _rough_instead(model_path: str, got: OnThePlate) -> OnThePlate:
    """*got*, or a rough look at the part when *got* is no answer at all.

    An answer, and a file the servers read and could not judge, are handed
    on as they are.
    """
    if got.checked or got.refused or not got.cause:
        return got
    from kiln.stays_put_rough import looks_tall_and_thin

    tall = looks_tall_and_thin(model_path)
    if tall is None:
        return got
    exact = "This is a rough look at its shape. " + _EXACT_CHECK.get(got.cause, _EXACT_CHECK_LATER)
    if tall:
        return OnThePlate(
            checked=True, stays=False, level=MAY, rough=True, cause=got.cause, reason=_ROUGH_TALL,
            said=f"{_ROUGH_TALL}. Print it with a brim, or turn it to lie on a longer side. {exact}",
        )
    return OnThePlate(
        checked=False, rough=True, cause=got.cause,
        said=f"Nothing about its outer size says tall and thin. {exact}",
    )


def _not_checked(miss: Miss) -> OnThePlate:
    return OnThePlate(
        checked=False,
        cause=miss.cause,
        said=served_answer.sentence(
            miss,
            feature="servers",
            on_the_line="Whether this part stays put on the plate while it prints is checked on Kiln's servers",
            cannot="check it",
            wont="has not checked it, and that is not a pass",
        ),
    )
