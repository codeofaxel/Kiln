"""Public-Kiln -> Kiln's servers: the next step of a bed leveling.

Kiln's servers (kiln-pro, https://kiln3d.com) say which command a leveling
sends next and whether the bed was leveled; this module carries what the
printer answered up and that answer down.  Free on every plan for a
signed-in account, and nothing sent is kept.  With kiln-pro on this
computer the same answer is read in process.

A miss (offline, signed out, no answer, refused) comes back as a
:class:`kiln.served_answer.Miss` and never as an answer; the leveling doors
then send the one command they always sent and say the result is
unconfirmed (:mod:`kiln.level_bed`).  Nothing here raises.
"""

from __future__ import annotations

import logging
from typing import Any

from kiln.served_answer import Miss, classify_answer, classify_transport_error, local_fault, read_refusal

logger = logging.getLogger(__name__)

#: The served tool that answers one step.
WIRE_TOOL = "bed_leveling_step"
#: Where the same answer is read when kiln-pro IS installed here.
LOCAL_MODULE = "kiln_pro.device_intelligence.bed_leveling_method"
#: What the sign-in sentence calls the answer asked for.
SIGN_IN_NAME = "Kiln's bed leveling check"
#: A printer is waiting between two commands; a short wait.
CONSULT_TIMEOUT_S: float = 8.0
#: The code of a request the servers could not read.
REFUSED_CODE = "INVALID_LEVELING_REQUEST"
#: The answers a leveling may end with.
VERDICTS = ("leveled", "not_leveled", "unconfirmed")
#: What a step may ask this computer to do.
DO_ASK = "ask"
DO_SEND = "send"
DO_MESH = "mesh"
DOS = (DO_ASK, DO_SEND, DO_MESH)
#: The longest command and sentence relayed.
MAX_COMMAND_CHARS = 120
MAX_SENTENCE_CHARS = 1200

#: ``_local``'s answer when kiln-pro is not on this computer.
_NOT_HERE = object()

__all__ = [
    "CONSULT_TIMEOUT_S",
    "DOS",
    "DO_ASK",
    "DO_MESH",
    "DO_SEND",
    "LOCAL_MODULE",
    "MAX_COMMAND_CHARS",
    "MAX_SENTENCE_CHARS",
    "REFUSED_CODE",
    "VERDICTS",
    "WIRE_TOOL",
    "next_step",
]


def next_step(
    *, adapter_kind: str, owner_command: str, home_first: bool, steps: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, Miss | None]:
    """``(answer, None)`` for the leveling so far, or ``(None, miss)``.

    *steps* is everything done so far, oldest first.  An answer carries
    either ``next`` (``do`` and, for a question or a command, ``command``)
    with ``if_lost``, or ``verdict`` with ``message``.  Never raises.
    """
    request = {
        "adapter_kind": adapter_kind,
        "owner_command": owner_command,
        "home_first": bool(home_first),
        "steps": steps,
    }
    local = _local(request)
    if local is not _NOT_HERE:
        return local  # type: ignore[return-value]
    return _served(request)


def _whole_number(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _read(answer: Any) -> tuple[dict[str, Any] | None, Miss | None]:
    """An answer the leveling may act on, or the miss it is instead."""
    if isinstance(answer, dict) and answer.get("success") is True:
        step = answer.get("next")
        if isinstance(step, dict) and step.get("do") in DOS:
            do = step["do"]
            command = step.get("command")
            if do == DO_MESH:
                kept = {"do": do}
            elif isinstance(command, str) and command.strip() and len(command) <= MAX_COMMAND_CHARS:
                kept = {"do": do, "command": command}
            else:
                return None, Miss("unanswered", detail="a step with no command in it")
            said = answer.get("if_lost")
            return {"next": kept, "if_lost": said[:MAX_SENTENCE_CHARS] if isinstance(said, str) else ""}, None
        message = answer.get("message")
        if answer.get("verdict") in VERDICTS and isinstance(message, str) and message.strip():
            mesh = answer.get("mesh_data")
            return {
                "verdict": answer["verdict"],
                "message": message[:MAX_SENTENCE_CHARS],
                "mesh_data": mesh if isinstance(mesh, dict) else None,
                "probed_points": _whole_number(answer.get("probed_points")),
                "estimated_points": _whole_number(answer.get("estimated_points")),
            }, None
        return None, Miss("unanswered", detail="an answer with no step and no verdict in it")
    refused = read_refusal(answer)
    if isinstance(answer, dict) and answer.get("success") is False and refused.code == REFUSED_CODE:
        return None, Miss("refused", code=REFUSED_CODE, detail=refused.words())
    miss = classify_answer(answer) if isinstance(answer, dict) else None
    return None, miss or Miss("unanswered", detail="an answer that did not say it succeeded")


def _local(request: dict[str, Any]) -> Any:
    """kiln-pro's answer, asked here exactly as the wire asks it."""
    try:
        from kiln_pro.device_intelligence.bed_leveling_method import next_step as answer_for
    except ImportError:
        return _NOT_HERE
    try:
        answer = answer_for(**request)
    except Exception as exc:  # noqa: BLE001 -- a local fault is a miss to word, never a traceback
        return None, local_fault(exc, where="Kiln's bed leveling check")
    return _read(answer)


def _served(request: dict[str, Any]) -> tuple[dict[str, Any] | None, Miss | None]:
    try:
        import kiln.server as _srv
    except Exception as exc:  # noqa: BLE001 -- no served door here is a miss, never a traceback
        return None, local_fault(exc, where="the served door on this computer")
    try:
        answer = _srv._pro_api_call(
            WIRE_TOOL,
            _timeout=CONSULT_TIMEOUT_S,
            # The person asked to level the bed, not for this check.
            _asked_by_user=False,
            _feature=SIGN_IN_NAME,
            adapter_kind=request["adapter_kind"],
            owner_command=request["owner_command"],
            home_first=request["home_first"],
            printer_reading=request["steps"],
        )
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("%s request failed", WIRE_TOOL, exc_info=True)
        return None, classify_transport_error(exc, host=getattr(_srv, "_HOSTED_KILN_API_URL", None))
    return _read(answer)
