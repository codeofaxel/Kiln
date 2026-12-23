"""The person at the printer, for tests of the firmware resume.

Kiln shows its question's code on this computer's screen; the person reads
it there and types it, and the agent passes their words to
``give_print_code``.  Nothing here reaches Kiln any other way.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from kiln import screen_code

#: What the resume answers while it waits for the person's look.
LOOK_FIRST = "RESUME_LOOK_FIRST"


def the_screen(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """This computer's screen: every code shown on it, in order, and no
    banner a person would see."""
    shown: list[Any] = []
    screen_code._reset_for_tests()
    monkeypatch.setattr(screen_code, "screen_available", lambda: True)
    monkeypatch.setattr(screen_code, "MIN_READ_S", 0.0)
    monkeypatch.setattr(screen_code, "_show_hook", lambda issued: shown.append(issued) or True)
    return shown


def code_of(out: dict[str, Any]) -> str | None:
    """A reply's refusal code."""
    error = out.get("error")
    return error.get("code") if isinstance(error, dict) else out.get("code")


def give(words: str) -> dict[str, Any]:
    """The person's words, passed on the way an agent passes them."""
    import kiln.server as srv

    return srv.mcp._tool_manager._tools["give_print_code"].fn(words=words)


def says_yes() -> dict[str, Any]:
    """The person types the code their screen shows for the resume's question."""
    live = [issued for issued in screen_code._live.values() if issued.tool == "firmware_resume_print"]
    assert len(live) == 1, live
    return give(live[0].code)


def after_a_yes(call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """*call* made; when it waits for the person's look, they say yes and the
    same call is made again."""
    out = call()
    if out.get("success") is False and code_of(out) == LOOK_FIRST:
        assert says_yes()["success"] is True
        out = call()
    return out
