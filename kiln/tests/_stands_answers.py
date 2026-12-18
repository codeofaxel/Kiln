"""Stand-in answers to "does this part stay put on the plate", in the shape
Kiln's servers give them, for tests of the doors that hand the answer on."""

from __future__ import annotations

from typing import Any

import kiln._pro_stands_bridge as bridge
from kiln.served_answer import Miss

_GENERAL = {"level": "general", "said": "a general starting point, not tuned to a printer", "measured_on_this_printer": False}

HOLDS: dict[str, Any] = {
    "success": True, "where": "on_the_plate", "stays_on_plate": True, "level": "holds",
    "verdict": "It should stay put on the plate while it prints: what it stands on is wide enough for how tall it is.",
    "reason": "It should stay put on the plate while it prints",
    "tuned_to": _GENERAL,
}
MAY: dict[str, Any] = {
    "success": True, "where": "on_the_plate", "stays_on_plate": False, "level": "may_get_knocked_over",
    "verdict": "It is tall for what it stands on, so it may get knocked over while it prints. Print it with a brim.",
    "reason": "It is tall for what it stands on and may get knocked over while it prints",
    "tuned_to": _GENERAL,
}
LIKELY: dict[str, Any] = {
    "success": True, "where": "on_the_plate", "stays_on_plate": False, "level": "likely_knocked_over",
    "verdict": (
        "It is tall for what it stands on and is likely to get knocked over before it finishes. "
        "Print it with a wide brim, or turn it to lie on a longer side."
    ),
    "reason": "It is tall for what it stands on and is likely to get knocked over before it finishes",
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


def servers_say(monkeypatch: Any, answer: Any, *, rough_look: bool = False) -> list[dict[str, Any]]:
    """Make this install a plain one whose ask of Kiln's servers comes back
    as *answer* (a reply, a :class:`Miss`, or a function of what was asked
    that returns either).  Returns the asks made.

    With no answer, a rough look at the part's size stands in.  It is left
    out here unless *rough_look* is set, so a test of a miss sees the miss
    itself: the part not checked.
    """
    if not rough_look:
        import kiln.stays_put_rough as rough

        monkeypatch.setattr(rough, "looks_tall_and_thin", lambda path: None)
    asked: list[dict[str, Any]] = []

    def served(kwargs: dict[str, Any], *, brief: bool) -> Any:
        asked.append({**kwargs, "brief": brief})
        return answer(kwargs) if callable(answer) else answer

    monkeypatch.setattr(bridge, "_local", lambda kwargs: bridge._NOT_HERE)
    monkeypatch.setattr(bridge, "_served", served)
    return asked


def at_risk_until_changed(original: str, answer: dict[str, Any], across_mm: float = 15.0):
    """An answer for :func:`servers_say`: *answer* with a base named for the
    file at *original*, and "stays put" for any other file (the part once it
    has been given that base)."""
    risky = {**answer, "wider_base": {"across_mm": across_mm, "said": f"A flat base at least {across_mm:.0f} mm across under it would hold it."}}

    def same_part(path: str) -> bool:
        """Whether the file at *path* is the original part: the same file,
        or the same triangles written out again."""
        if path == original:
            return True
        try:
            import trimesh

            a, b = trimesh.load(original, force="mesh"), trimesh.load(path, force="mesh")
            return a.faces.shape == b.faces.shape and bool(abs(a.bounds - b.bounds).max() < 1e-6)
        except Exception:  # noqa: BLE001 -- a file that cannot be compared is another part
            return False

    return lambda asked: risky if same_part(asked["part_paths"][0]) else HOLDS


class ByFile:
    """Kiln's servers standing in for a whole test: every file stays put
    unless the test says otherwise for that file (:meth:`say`)."""

    def __init__(self, monkeypatch: Any) -> None:
        self._said: dict[str, Any] = {}
        self._named: list[tuple[str, Any]] = []
        self.asked = servers_say(monkeypatch, self._answer)

    def say(self, path: Any, answer: Any) -> str:
        """Answer *answer* (a reply or a :class:`Miss`) for the file at
        *path*; returns the path."""
        import os

        self._said[os.path.abspath(str(path))] = answer
        return str(path)

    def say_named(self, fragment: str, answer: Any) -> None:
        """Answer *answer* for every file whose name holds *fragment*: for a
        test whose parts are written by a helper under a name it chose."""
        self._named.append((fragment, answer))

    def _answer(self, asked: dict[str, Any]) -> Any:
        import os

        path = os.path.abspath(asked["part_paths"][0])
        if path in self._said:
            return self._said[path]
        name = os.path.basename(path)
        for fragment, answer in self._named:
            if fragment in name:
                return answer
        return HOLDS
