"""Stand-in answers to "does this part stay put on the plate", in the shape
Kiln's servers give them, for tests of the doors that hand the answer on."""

from __future__ import annotations

from typing import Any

import kiln._pro_stands_bridge as bridge
from kiln.served_answer import Miss

_GENERAL = {"level": "general", "said": "a general starting point, not tuned to a printer", "measured_on_this_printer": False}

HOLDS: dict[str, Any] = {
    "success": True, "where": "on_the_plate", "stays_on_plate": True, "level": "holds",
    "verdict": "It stays put on the plate while it prints: what it stands on is wide enough for how tall it is.",
    "tuned_to": _GENERAL,
}
MAY: dict[str, Any] = {
    "success": True, "where": "on_the_plate", "stays_on_plate": False, "level": "may_get_knocked_over",
    "verdict": "It is tall for what it stands on, so it may get knocked over while it prints. Print it with a brim.",
    "tuned_to": _GENERAL,
}
LIKELY: dict[str, Any] = {
    "success": True, "where": "on_the_plate", "stays_on_plate": False, "level": "likely_knocked_over",
    "verdict": (
        "It is tall for what it stands on: expect it to get knocked over before it finishes. "
        "Print it with a wide brim, or turn it to lie on a longer side."
    ),
    "tuned_to": _GENERAL,
}
FLAT: dict[str, Any] = {
    "success": False, "where": "on_the_plate",
    "error": "This file is flat: it has no thickness, so there is nothing to stand on the plate.",
}
#: The four ways no answer comes.
MISSES = {
    "offline": Miss("offline"),
    "signed_out": Miss("signed_out", "KILN_ACCOUNT_NOT_PAIRED"),
    "unanswered": Miss("unanswered", "SERVER_UNREACHABLE"),
    "refused": Miss("refused", detail="Kiln's servers are busy."),
}


def servers_say(monkeypatch: Any, answer: Any) -> list[dict[str, Any]]:
    """Make this install a plain one whose ask of Kiln's servers comes back
    as *answer* (a reply, or a :class:`Miss`).  Returns the asks made."""
    asked: list[dict[str, Any]] = []

    def served(kwargs: dict[str, Any], *, brief: bool) -> Any:
        asked.append({**kwargs, "brief": brief})
        return answer

    monkeypatch.setattr(bridge, "_local", lambda kwargs: bridge._NOT_HERE)
    monkeypatch.setattr(bridge, "_served", served)
    return asked
