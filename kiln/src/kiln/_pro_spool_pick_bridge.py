"""Public Kiln -> Kiln's servers: which loaded spool each color of a print
takes, when a permission lets it start with nobody asked.

Kiln's servers (https://kiln3d.com) answer it, free at every plan with a Kiln
account.  This module is the courier: it sends the colors and plastics the
sliced file names and the ones loaded, and brings back a slot for each
filament, or one sentence saying why the person should be asked.  Nothing
here chooses a spool.

What is sent: the printer's model, each filament's color, where the file says
that color came from and its plastic, and each loaded slot's number, color and
plastic.  Never a file name, a path, a serial number or an address.

An answer is only a proposal: the caller holds it to
:func:`kiln.several_filaments.pick_refusal` and the start step reads the
slots again before sending.  With no answer (this computer is offline, Kiln
is signed out, the servers did not answer, or they said no) there is no pick,
and the person is asked about the print as they would be with no permission.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from kiln.ams_routing import loaded_trays

logger = logging.getLogger(__name__)

WIRE_TOOL = "unasked_spool_pick"
_LONGEST_REASON = 240

__all__ = ["WIRE_TOOL", "pick"]


def _facts(job: Any, sources: Sequence[str], model: str, trays: Sequence[Any]) -> dict[str, Any]:
    return {
        "printer": model,
        "filaments": [
            {
                "used": i in job.used,
                "color": f.hex6,
                "color_from": sources[i] if i < len(sources) else "file",
                "plastic": f.material,
            }
            for i, f in enumerate(job.filaments)
        ],
        "slots": [
            {"slot": t.slot + 1, "color": None if t.unlabeled else t.hex6, "plastic": t.material}
            for t in trays if t.prints_from
        ],
    }


def pick(job: Any, sources: Sequence[str], model: str, reading: Any) -> tuple[list[int] | None, str]:
    """``(tray ids, "")``, one for each filament of *job* and ``-1`` for one
    it does not use, or ``(None, why)`` with a clause for the person.
    *sources* is where the file says each color came from.  Never raises."""
    import kiln.server as _srv
    from kiln import served_answer

    unread = served_answer.Miss("unanswered", detail="no answer to read")
    try:
        trays = loaded_trays(reading)
        facts = _facts(job, sources, model, trays)
        answer, miss = served_answer.ask_briefly(
            lambda wait: _srv._pro_api_call(WIRE_TOOL, _timeout=wait, _asked_by_user=False, **facts),
            host=getattr(_srv, "_HOSTED_KILN_API_URL", None),
        )
        if miss is None and isinstance(answer, dict) and answer.get("success") is True:
            why = answer.get("why")
            if isinstance(why, str) and why.strip():
                return None, " ".join(why.split())[:_LONGEST_REASON].rstrip(". ")
            chosen, ids = answer.get("slots"), {t.slot + 1: t.tray_id for t in trays if t.prints_from}
            if (
                isinstance(chosen, list) and len(chosen) == len(job.filaments)
                and all((type(n) is int and n in ids) if i in job.used else n is None for i, n in enumerate(chosen))
            ):
                return [-1 if n is None else ids[n] for n in chosen], ""
            miss = unread
        elif miss is None:
            miss = served_answer.classify_answer(answer) or unread
    except Exception:  # noqa: BLE001 -- no pick: the person is asked
        logger.debug("no spool pick", exc_info=True)
        miss = unread
    return None, served_answer.clause(
        miss, feature="color matching", cannot="match its colors to the loaded spools without you", then="start it again",
    )
