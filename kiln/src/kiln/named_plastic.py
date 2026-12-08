"""A door whose answer is about one plastic asks which, when none is named.

A weight, a cost, a print time, a warping risk and a set of print settings
are each true of one plastic only.  A door that gives one takes the plastic
the caller names; called with none, it answers with :func:`ask_when_unnamed`
instead of a figure for a plastic nobody chose.
"""

from __future__ import annotations

from typing import Any

#: The code a door answers with when no plastic was named.
MATERIAL_NEEDED = "MATERIAL_NEEDED"

ASK = (
    "Which plastic is this for? Kiln's answer here is different for each plastic, "
    "so it gives none until one is named. Pass `material` (for example `PETG`) and run this again."
)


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


__all__ = ["ASK", "MATERIAL_NEEDED", "ask_when_unnamed", "named"]
