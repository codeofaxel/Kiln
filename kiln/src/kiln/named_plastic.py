"""What a door does when no plastic is named.

A weight, a cost, a print time, a warping risk and a set of print settings
are each true of one plastic only.  A door that gives one takes the plastic
the caller names; called with none, it answers with :func:`ask_when_unnamed`
instead of a figure for a plastic nobody chose.

A check of a part's shape still has an answer with no plastic named: it
judges inside :func:`judged_for_any_plastic`, with general figures that are
no one plastic's, leaves out warping, weight and cost, and its reply says so
(:func:`say_when_unnamed`).

A door that has to work in some plastic works in :func:`or_assumed`, and its
reply says Kiln assumed it (:func:`say_when_assumed`).
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

from kiln.material_limits import ASSUMED_PLASTIC

#: The code a door answers with when no plastic was named.
MATERIAL_NEEDED = "MATERIAL_NEEDED"

ASK = (
    "Which plastic is this for? Kiln's answer here is different for each plastic, "
    "so it gives none until one is named. Pass `material` (for example `PETG`) and run this again."
)


#: The reply key a shape check's general answer is flagged under.
NOT_NAMED_KEY = "no_plastic_named"

JUDGED_FOR_ANY = (
    "No plastic was named, so Kiln checked the shape with general figures, not any one plastic's, "
    "and left out warping, weight and cost. Pass `material` (for example `PETG`) "
    "for that plastic's own answer."
)


#: What a door that has to work in some plastic works in when none is named.
ASSUMED = ASSUMED_PLASTIC.upper()
#: The reply key that says so, and the sentence.
ASSUMED_KEY = "plastic"
KILN_ASSUMED = f"No plastic was named, so Kiln assumed {ASSUMED}."


def named(material: Any) -> bool:
    """Whether *material* names a plastic at all."""
    return isinstance(material, str) and bool(material.strip())


def ask_when_unnamed(material: Any) -> dict[str, Any] | None:
    """``None`` when *material* names a plastic, else the reply that asks for
    one: nothing was worked out and nothing was changed."""
    if named(material):
        return None
    from kiln.server import _error_dict

    return _error_dict(ASK, code=MATERIAL_NEEDED)


@contextlib.contextmanager
def judged_for_any_plastic(material: Any) -> Iterator[str]:
    """The plastic a shape check judges for: *material* when it names one,
    else none at all, and inside the block every limit read for a plastic
    nobody named is the general one (:func:`kiln.material_limits.for_any_plastic`)."""
    if named(material):
        yield str(material)
        return
    from kiln.material_limits import for_any_plastic

    with for_any_plastic():
        yield ""


def say_when_unnamed(material: Any, reply: dict[str, Any], *, judged: bool = True) -> dict[str, Any]:
    """*reply*, saying no plastic was named when *material* names none.
    Pass ``judged=False`` when the door judged nothing (no model was read)."""
    if judged and not named(material) and isinstance(reply, dict) and reply.get("success") is not False:
        reply[NOT_NAMED_KEY] = JUDGED_FOR_ANY
    return reply


def or_assumed(material: Any) -> str:
    """The plastic to work in: *material* when it names one, else
    :data:`ASSUMED`."""
    return material if named(material) else ASSUMED


def say_when_assumed(material: Any, reply: Any, *, sentence: str = KILN_ASSUMED) -> Any:
    """*reply*, saying Kiln assumed :data:`ASSUMED` when *material* names no
    plastic.  A refusal, and a reply that already says it, are left as they
    came."""
    if named(material) or not isinstance(reply, dict):
        return reply
    if reply.get("success") is not False and reply.get("status") != "error":
        reply.setdefault(ASSUMED_KEY, {"material": ASSUMED, "source": "assumed", "sentence": sentence})
    return reply


__all__ = [
    "ASK", "ASSUMED", "ASSUMED_KEY", "JUDGED_FOR_ANY", "KILN_ASSUMED", "MATERIAL_NEEDED", "NOT_NAMED_KEY",
    "ask_when_unnamed", "judged_for_any_plastic", "named", "or_assumed", "say_when_assumed", "say_when_unnamed",
]
