"""Public-Kiln -> kiln-pro bridge for one question: how can a printer that
holds one spool print this file of several filaments?

The plan is Kiln Pro's (https://kiln3d.com), asked of Kiln's servers one
file at a time.  This module reads the file's facts
(:func:`kiln.multicolor_3mf.color_swap_facts`), sends them with the printer
model and what the printer reported, and hands back the plan as it came, or
a miss.  The request carries numbers, colors and the printer model only:
no file, no name, no path.

A call that gets no answer -- offline, signed out, the servers silent or
saying no -- is said in the shared voice (:mod:`kiln.served_answer`) and
never invents a plan: the person is told the plan could not be had and that
the file still prints in one color.  Nothing is kept on this computer.
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

#: The hosted door.
WIRE_TOOL = "plan_color_swaps"
REQUEST_SCHEMA = "color_swap_request/1"
PLAN_SCHEMA = "color_swap_plan/1"
#: A plan that could not be had.
UNAVAILABLE_CODE = "COLOR_SWAP_PLAN_UNAVAILABLE"
#: The kinds of plan the servers answer with.
KINDS = frozenset({"by_height", "separate_items", "side_by_side", "mixed", "one_filament"})

__all__ = ["KINDS", "PLAN_SCHEMA", "REQUEST_SCHEMA", "UNAVAILABLE_CODE", "WIRE_TOOL", "plan_for", "request_for"]

_HEX = re.compile(r"#[0-9A-Fa-f]{6}")
#: The longest sentence or choice taken from a plan.
_SAY_LIMIT = 600
_MAX_CHOICES = 6


def request_for(
    input_path: str,
    *,
    printer_model: str | None = None,
    one_feed: bool | None = None,
    connection: str | None = None,
    loaded_color: str | None = None,
    layer_height_mm: float | None = None,
) -> dict[str, Any] | None:
    """The request for *input_path*, or ``None`` when the file's facts
    cannot be read (one filament, or a file the reader will not open)."""
    from kiln.multicolor_3mf import color_swap_facts

    facts = color_swap_facts(input_path)
    if facts is None:
        return None
    return {
        "schema": REQUEST_SCHEMA,
        "printer": {
            "model": str(printer_model) if printer_model else None,
            "one_feed": one_feed if isinstance(one_feed, bool) else None,
            "connection": str(connection) if connection else None,
            "loaded_color": _color(loaded_color),
        },
        "file": {
            "height_mm": float(facts["height_mm"]),
            "painted": bool(facts["painted"]),
            "filaments": [
                {"slot": int(f["slot"]), "color": _color(f.get("color")), "pieces": list(f.get("pieces") or [])}
                for f in facts["filaments"]
            ],
        },
        "layer_height_mm": float(layer_height_mm) if isinstance(layer_height_mm, (int, float)) and
        not isinstance(layer_height_mm, bool) and layer_height_mm > 0 else None,
    }


def plan_for(request: dict[str, Any], *, asked_by_person: bool = False) -> dict[str, Any]:
    """The plan for *request*, as Kiln's servers gave it, or the miss.

    A plan is ``{"schema": "color_swap_plan/1", "success": True, "kind",
    "swap", "say", "choices", "stay_with_printer", "hides"}``.  A miss is
    ``{"success": False, "planned": False, "error": <sentence>, "code"}``
    with the shared ``why`` fields.  *asked_by_person* says the person asked
    for the swaps in this call.  Never raises."""
    from kiln import served_answer

    try:
        import kiln.server as _srv

        answer = _srv._pro_api_call(
            WIRE_TOOL, _asked_by_user=bool(asked_by_person), _feature="Kiln's spool swap plan", request=request,
        )
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("%s request failed", WIRE_TOOL, exc_info=True)
        import kiln.server as _srv

        host = getattr(_srv, "_HOSTED_KILN_API_URL", None)
        return _miss(served_answer.classify_transport_error(exc, host=host))
    plan = _read_plan(answer)
    if plan is not None:
        return plan
    miss = served_answer.classify_answer(answer) or served_answer.Miss("unanswered", detail="no plan in the answer")
    return _miss(miss)


def _read_plan(answer: Any) -> dict[str, Any] | None:
    """*answer* as a plan, or ``None`` when it is not one."""
    if not isinstance(answer, dict) or answer.get("success") is not True or answer.get("schema") != PLAN_SCHEMA:
        return None
    kind = answer.get("kind")
    say = answer.get("say")
    swap = answer.get("swap")
    if kind not in KINDS or not isinstance(say, str) or not say.strip() or not isinstance(swap, dict):
        return None
    choices = []
    for choice in answer.get("choices") or []:
        if isinstance(choice, dict) and isinstance(choice.get("id"), str) and isinstance(choice.get("say"), str):
            choices.append({"id": choice["id"][:40], "say": _words(choice["say"])})
    first = swap.get("first") if isinstance(swap.get("first"), dict) else None
    changes = [c for c in swap.get("changes") or [] if isinstance(c, dict)]
    return {
        "schema": PLAN_SCHEMA,
        "success": True,
        "kind": kind,
        "swap": {
            "ok": swap.get("ok") is True,
            "count": int(swap.get("count") or 0) if not isinstance(swap.get("count"), bool) else 0,
            "first": first,
            "changes": changes,
            "why_not": _words(swap["why_not"]) if isinstance(swap.get("why_not"), str) else None,
        },
        "say": _words(say),
        "choices": choices[:_MAX_CHOICES],
        "stay_with_printer": answer.get("stay_with_printer") is True,
        "hides": _words(answer["hides"]) if isinstance(answer.get("hides"), str) else None,
    }


def _miss(miss: Any) -> dict[str, Any]:
    """The answer when no plan came: what Kiln could not do, why, and that
    the file still prints in one color."""
    from kiln import served_answer

    text = served_answer.sentence(
        miss,
        feature="spool swap plan",
        on_the_line="The spool swap plan says where a printer with one spool can stop for you to change colors",
        cannot="get that plan",
        wont="won't add any stops to this file",
        safe_remedy="the file still prints in one color",
    )
    out: dict[str, Any] = {
        "success": False,
        "planned": False,
        "error": text,
        "code": UNAVAILABLE_CODE,
        "retryable": miss.no_answer,
    }
    out.update(served_answer.fields(miss))
    return out


def _color(value: Any) -> str | None:
    return value.upper() if isinstance(value, str) and _HEX.fullmatch(value) else None


def _words(text: str) -> str:
    return " ".join(str(text).split())[:_SAY_LIMIT]
