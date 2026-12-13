"""Public-Kiln -> Kiln's servers: whether one material suits where a part
will live.

``check_material_environment`` asks this for one material and one sentence
about the part's surroundings.  The answer is kiln-pro's
(https://kiln3d.com), free on every plan for a signed-in account, and
nothing sent is kept.  Two ways in, in order:

1. **kiln-pro on this computer** (Kiln's servers): asked in process of the
   same function that answers the wire, imported by name in :func:`_local`,
   never by a string, so a static reader of the call graph sees the crossing.
2. **served**: Kiln's servers answer through :data:`WIRE_TOOL`, asked through
   the door every served tool uses (:func:`kiln.server._pro_api_call`).

The answer carries a rating for each thing the sentence names, the warnings
that go with them and one overall word.  Every caller gets every warning; a
verdict that a chemical is fine is part of Kiln Business
(https://kiln3d.com/pricing), and an answer without it says so once and is
never ``recommended`` on that chemical's account.

A miss (offline, signed out, no answer, refused) comes back as a
:class:`kiln.served_answer.Miss` and never as an answer: the door says the
part is unchecked for where it will live, and why.  Nothing here raises.
"""

from __future__ import annotations

import logging
from typing import Any

from kiln.served_answer import Miss, classify_answer, classify_transport_error, local_fault, read_refusal

logger = logging.getLogger(__name__)

#: The served tool that answers one material and one sentence.
WIRE_TOOL = "environment_check"
#: Where the same answer is read from when kiln-pro IS installed here.
LOCAL_MODULE = "kiln_pro.environment_check.engine"
#: What the sign-in sentence calls the answer asked for.
SIGN_IN_NAME = "Kiln's environment check"
#: The longest material name and sentence the check reads; Kiln's servers
#: refuse the same.
MAX_MATERIAL_CHARS = 64
MAX_ENVIRONMENT_CHARS = 2000
#: The code of a request the check cannot read.
REFUSED_CODE = "INVALID_INPUT"
#: The keys of an answer the door relays, in order.
REPLY_KEYS = (
    "material",
    "environment",
    "per_category_ratings",
    "warnings",
    "overall_verdict",
    "upgrade_hint",
    "chemical_verdicts_gated",
)
#: The overall words an answer may carry.
VERDICTS = ("recommended", "conditional", "not_recommended")

#: ``_local``'s answer when kiln-pro is not on this computer.
_NOT_HERE = object()


def refusal_for(material: Any, environment: Any) -> str | None:
    """Why the check cannot read this request, or ``None``.  The sentence
    says what each must be and repeats nothing that was sent."""
    if not isinstance(material, str) or not material.strip():
        return "Name the material as text, such as `petg`."
    if len(material) > MAX_MATERIAL_CHARS:
        return f"A material name is at most {MAX_MATERIAL_CHARS} characters."
    if not isinstance(environment, str):
        return "Describe where the part will live as text, such as `outdoors, wiped down with bleach`."
    if len(environment) > MAX_ENVIRONMENT_CHARS:
        return f"The description of where the part will live is at most {MAX_ENVIRONMENT_CHARS} characters."
    return None


def check(material: str, environment: str) -> tuple[dict[str, Any] | None, Miss | None]:
    """``(answer, None)`` for the material in that environment, or ``(None,
    miss)`` when no answer came.

    The answer carries ``known``; for a material Kiln rates it also carries
    :data:`REPLY_KEYS` (``chemical_verdicts_gated`` only when a chemical
    verdict is part of a plan above the caller's).  ``known: False`` is a
    settled answer: Kiln does not rate that material.  A request the check
    cannot read (:func:`refusal_for`) is refused here, before anything is
    asked.  Never raises.
    """
    problem = refusal_for(material, environment)
    if problem is not None:
        return None, Miss("refused", code=REFUSED_CODE, detail=problem)
    local = _local(material, environment)
    if local is not _NOT_HERE:
        return local  # type: ignore[return-value]
    return _served(material, environment)


def _read(answer: Any) -> tuple[dict[str, Any] | None, Miss | None]:
    """An answer the door may relay, or the miss it is instead."""
    if isinstance(answer, dict) and answer.get("success") is True:
        if answer.get("known") is False:
            return {"known": False}, None
        if (
            answer.get("known") is True
            and isinstance(answer.get("per_category_ratings"), dict)
            and isinstance(answer.get("warnings"), list)
            and answer.get("overall_verdict") in VERDICTS
        ):
            kept = {key: answer[key] for key in REPLY_KEYS if key in answer}
            kept["known"] = True
            return kept, None
        return None, Miss("unanswered", detail="an answer with no verdict in it")
    refused = read_refusal(answer)
    if isinstance(answer, dict) and answer.get("success") is False and refused.code == REFUSED_CODE:
        # The servers' own ruling on a request they could not read.
        return None, Miss("refused", code=REFUSED_CODE, detail=refused.words())
    miss = classify_answer(answer) if isinstance(answer, dict) else None
    return None, miss or Miss("unanswered", detail="an answer that did not say it succeeded")


def _local(material: str, environment: str) -> Any:
    """kiln-pro's answer, asked here exactly as the wire asks it."""
    try:
        from kiln_pro.environment_check.engine import for_the_wire
    except ImportError:
        return _NOT_HERE
    try:
        answer = for_the_wire(material, environment)
    except Exception as exc:  # noqa: BLE001 -- a local fault is a miss to word, never a traceback
        return None, local_fault(exc, where="Kiln's environment check")
    return _read(answer)


def _served(material: str, environment: str) -> tuple[dict[str, Any] | None, Miss | None]:
    try:
        import kiln.server as _srv
    except Exception as exc:  # noqa: BLE001 -- no served door here is a miss, never a traceback
        return None, local_fault(exc, where="the served door on this computer")
    try:
        answer = _srv._pro_api_call(
            WIRE_TOOL,
            # The person asked whether this material suits this environment;
            # the answer is the feature they reached for.
            _asked_by_user=True,
            _feature=SIGN_IN_NAME,
            material=material,
            environment=environment,
        )
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("%s request failed", WIRE_TOOL, exc_info=True)
        return None, classify_transport_error(exc, host=getattr(_srv, "_HOSTED_KILN_API_URL", None))
    return _read(answer)


__all__ = [
    "LOCAL_MODULE",
    "MAX_ENVIRONMENT_CHARS",
    "MAX_MATERIAL_CHARS",
    "REFUSED_CODE",
    "REPLY_KEYS",
    "VERDICTS",
    "WIRE_TOOL",
    "check",
    "refusal_for",
]
