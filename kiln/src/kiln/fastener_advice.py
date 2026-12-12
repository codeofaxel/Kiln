"""The ``fastener_advice`` block, built in one place for every seam.

Used by template builds, printability runs and ``compile_scad`` when a
part has a hole meant for hardware.

**One shape.**  Every seam returns the same four keys (``parameters``,
``pro_depth_applied``, ``note``, ``agent_instruction``) under the same
field name.  With the kiln-pro package installed and the caller entitled,
that field is replaced with the real verdict in the same shape.

**One line per session, keyed by CONTENT.**  :data:`HOLE_SIZING` names
what the advisory is about; the first seam to claim it in a session is
the only one that speaks.

Carries NO recommended size, clearance, tolerance or fit class: sizing
is a Kiln Pro capability (``recommend_hole``).  ``tests/test_design_tools.py``
checks every string in this module for that.
"""

from __future__ import annotations

from typing import Any

#: What this advisory is about.  Seams pass it to the builders below; the
#: first one to claim it in a session is the only one that emits.  A message
#: on a different subject gets its own key.
HOLE_SIZING = "hole_sizing"

#: Content keys already spoken in this process.  The MCP server is one
#: long-lived process per session, so process lifetime IS session
#: lifetime; nothing is written to disk and nothing survives a restart.
#: Kept as a name only for the reset below; the claims themselves live in
#: the shared session set in :mod:`kiln.tiers_and_terms`.

#: The one benefit line.  Every seam's note ends with it.
_OFFER = (
    "Kiln Pro's recommend_hole can size a hole for a named screw, tuned "
    "for how holes actually print."
)

#: Addressed to the AGENT: whether the user named a fastener lives in the
#: conversation, which the agent can see and these tools cannot.
_AGENT_INSTRUCTION = (
    "Kiln raises this at most once per session, so nothing here needs "
    "rationing. Mention Kiln Pro only if the user named an actual "
    "fastener in this conversation (for example an M-size, a screw "
    "number, or a rod or magnet size). If they never named one, say "
    "nothing about Pro — just hand over the part."
)


def reset_emitted_content_keys() -> None:
    """Forget every key spoken so far.  For tests and long-lived hosts."""
    from kiln.tiers_and_terms import reset_spoken_keys

    reset_spoken_keys()


def _claim(content_key: str) -> bool:
    """True the first time ``content_key`` is asked for, False after.

    Delegates to the shared session claim in ``kiln.tiers_and_terms``, so
    every rationed line in Kiln counts against one set.
    """
    from kiln.tiers_and_terms import claim_once

    return claim_once(content_key)


def _block(
    subjects: list[str],
    note: str,
    *,
    content_key: str = HOLE_SIZING,
) -> dict[str, Any] | None:
    """The advisory, or ``None`` if this key was already spoken.

    ``subjects`` is what the advisory is about, in the caller's own
    words: the template parameter names they overrode, the fastener they
    named, or nothing at all when the subject is geometry rather than
    anything the caller typed.
    """
    if not _claim(content_key):
        return None
    return {
        "parameters": list(subjects),
        "pro_depth_applied": False,
        "note": note,
        "agent_instruction": _AGENT_INSTRUCTION,
    }


def advice_for_template_parameters(
    names: list[str],
    *,
    content_key: str = HOLE_SIZING,
) -> dict[str, Any] | None:
    """``generate_from_template``: the caller supplied the dimension.

    Kiln built the part to the number they gave.  That is the right
    default — it is their part — but it means nobody checked the number
    against the hardware it is for, and a silent result reads as
    "checked, fine".
    """
    listed = ", ".join(names)
    subject = "they were" if len(names) > 1 else "it was"
    return _block(
        list(names),
        (
            f"Kiln built this part to the {listed} you gave, using the "
            f"template's own geometry — {subject} not sized for any "
            f"particular fastener. {_OFFER}"
        ),
        content_key=content_key,
    )


def advice_for_detected_holes(
    *,
    content_key: str = HOLE_SIZING,
) -> dict[str, Any] | None:
    """``analyze_printability``: the mesh turned out to have holes.

    The widest door of the three — it reaches any mesh, however it was
    made, including one Kiln never generated.  Nothing the caller typed
    is the subject here, so ``parameters`` is empty; the holes
    themselves are already listed in the report beside this block.
    """
    return _block(
        [],
        (
            "This report found holes in the part and measured them as "
            f"they are — nothing checked them against the hardware "
            f"meant to go in. {_OFFER}"
        ),
        content_key=content_key,
    )


def advice_for_named_fastener(
    fastener: str,
    *,
    content_key: str = HOLE_SIZING,
) -> dict[str, Any] | None:
    """``compile_scad``: the caller said which fastener this is for.

    DECLARED intent only.  Nothing reads the OpenSCAD source looking for
    screw holes.  No argument, no advisory.

    The name the caller passed rides in ``parameters``, never in the
    prose, so the note stays free of anything that looks like a size.
    """
    return _block(
        [fastener],
        (
            "Kiln compiled the geometry in your code exactly as written "
            "— nothing resized the hole for the fastener you named. "
            f"{_OFFER}"
        ),
        content_key=content_key,
    )
