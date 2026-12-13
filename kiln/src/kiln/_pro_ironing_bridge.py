"""Public-Kiln -> kiln-pro bridge for one question: what is there to say
about ironing this sliced file?

Kiln's notes on ironing come from Kiln's servers (https://kiln3d.com) for a
signed-in Kiln account; some of them are part of Kiln Pro, and the reply
names it once.  For a slice that irons, this sends the filament's
material, the surfaces ironed and the file's own ironing passes
(:mod:`kiln.ironing_passes`), and puts the sentences it gets back on the
slice's reply.  The slicer's ironing settings are never changed.

A call with no notes -- offline, signed out, the servers silent or saying
no -- leaves the slice as it is and says why in one line.  Nothing is
refused for it, and nothing is kept on this computer.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from kiln.cli_command import kiln_command

logger = logging.getLogger(__name__)

#: The hosted door.
WIRE_TOOL = "ironing_advice"
#: How long a slice waits for the notes, in seconds.
TIMEOUT_S = 3.0
#: After Kiln's servers did not answer, how long slices go without asking.
SERVICE_BACKOFF_S = 300.0
#: The most ironed layers sent in one ask.
MAX_PASSES = 5000

_service_down_until = 0.0

#: Said to an install that has never signed in.
FREE_ACCOUNT_ADDS = (
    "A free Kiln account adds Kiln's notes on ironing this part "
    f"(sign in with the `kiln_signin` tool, or `{kiln_command('signin')}` in a terminal)"
)

__all__ = ["FREE_ACCOUNT_ADDS", "WIRE_TOOL", "note_ironing", "notes_for"]


def _sentences(value: Any) -> list[str]:
    return [s.strip() for s in value if isinstance(s, str) and s.strip()] if isinstance(value, list) else []


def notes_for(material: str, ironing_type: str, passes: list[tuple[float, float, float]]) -> dict[str, Any]:
    """Kiln's notes on one slice that irons: ``says`` (sentences, possibly
    none), ``upgrade_hint`` when the servers name a plan, and ``not_read``
    (one line) when no notes came back.  Never raises."""
    global _service_down_until
    from kiln import served_answer

    if time.monotonic() < _service_down_until:
        return _missed(served_answer.Miss("unanswered", "SERVER_UNREACHABLE", retry_after_s=_service_down_until - time.monotonic()))
    try:
        import kiln.server as _srv

        answer = _srv._pro_api_call(
            WIRE_TOOL, _timeout=TIMEOUT_S, _asked_by_user=False,
            material=material, ironing_type=ironing_type, passes=[list(p) for p in passes],
        )
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("%s request failed", WIRE_TOOL, exc_info=True)
        import kiln.server as _srv

        miss = served_answer.classify_transport_error(exc, host=getattr(_srv, "_HOSTED_KILN_API_URL", None))
        if miss.no_answer:
            _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
        return _missed(miss)
    if isinstance(answer, dict) and answer.get("success") is True:
        notes: dict[str, Any] = {"says": _sentences(answer.get("cautions")) + _sentences(answer.get("advice"))}
        gated = answer.get("advice_gated")
        if isinstance(gated, dict) and isinstance(gated.get("says"), str):
            link = gated.get("upgrade_url")
            notes["upgrade_hint"] = f"{gated['says']} {link}" if isinstance(link, str) and link else gated["says"]
        return notes
    miss = served_answer.classify_answer(answer) or served_answer.Miss("unanswered", detail="no notes in the answer")
    if miss.no_answer:
        _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
    return _missed(miss)


def _missed(miss: Any) -> dict[str, Any]:
    from kiln import served_answer

    if served_answer.free_account_note(miss):
        return {"says": [], "not_read": FREE_ACCOUNT_ADDS}
    return {"says": [], "not_read": "Kiln's notes on ironing this part were left out. " + served_answer.clause(
        miss, feature="notes on ironing", cannot="say what ironing adds to this print", then="slice again",
    )}


def note_ironing(result: Any) -> None:
    """Put Kiln's notes on *result* (a slice that succeeded) when its file
    irons: ``result.ironing`` gets the surfaces ironed and the notes.  A file
    that does not iron, or cannot be read, is left alone.  Never raises."""
    try:
        path = getattr(result, "output_path", None)
        if not path or not str(path).lower().endswith((".gcode", ".gco", ".g")):
            return
        from pathlib import Path

        from kiln.ironing_passes import ironing_passes, ironing_type_of
        from kiln.slicer_receipt import _settings_in

        text = Path(path).read_text(encoding="utf-8", errors="replace")
        kind = ironing_type_of(_settings_in(text))
        passes = ironing_passes(text) if kind else []
        if not (kind and 0 < len(passes) <= MAX_PASSES):
            return
        filament = getattr(result, "filament", None)
        material = str(getattr(filament, "material", "") or "")
        result.ironing = {"surfaces": kind, **notes_for(material, kind, passes)}
    except Exception:  # noqa: BLE001 -- a note never fails a slice
        logger.debug("ironing notes not added", exc_info=True)
