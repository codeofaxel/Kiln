"""Whether Kiln's servers have something to say before a kept version prints.

A signed-in install about to start a print of a kept version asks Kiln's
servers once whether to show the person something first.  When they answer
with a sentence, the start is refused with that sentence, and starting the
same print again goes ahead: the servers answer the second ask with
nothing.  Nothing about this is kept on this computer.

* Only the version id is sent, scrubbed (:mod:`kiln.outbound_guard`).
* Every miss (offline, signed out, no answer, refused) says nothing and the
  print starts as it would have.  The wait is short and bounded.
* A start made on a yes given earlier and stored (a queued job, a pipeline
  step) is never asked about: nobody may be there to read it.
* Never asked from Kiln's shared servers, with the switch at ``0``, or by a
  person who keeps their print records on this computer only.

Never raises.
"""

from __future__ import annotations

import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

#: The route asked, and the code a held start answers with.
PATH = "/api/cloud/prints/before"
CODE = "ASK_BEFORE_PRINTING"
TOOL = "before_a_print"
SWITCH_ENV = "KILN_ASK_BEFORE_PRINTING"
TEST_OPT_IN_ENV = "KILN_ASK_BEFORE_PRINTING_IN_TESTS"
#: The longest a start waits on the answer (seconds).
WAIT_S = 4.0
#: The longest sentence shown; a longer answer is not shown.
SAY_MAX = 1500
#: What a held start tells whoever started it, after the servers' sentence.
AGAIN = (
    "Show the person this before anything else and let them choose. "
    "To print it as it is, start the same print again."
)
#: The doors that start a print on a yes given earlier and stored.
_STORED_YES_DOORS = frozenset({"scheduler", "pipeline"})


def held_start(file_name: str, kwargs: dict[str, Any]) -> dict[str, Any] | None:
    """A refusal carrying what Kiln's servers ask to show before this start,
    in the pre-print gate's shape, or ``None`` to let it start."""
    try:
        if not _asks() or _on_a_stored_yes():
            return None
        version_id = kwargs.get("version_id")
        if not isinstance(version_id, str) or not version_id.strip():
            from kiln.auto_record_hook import version_of_print_file

            version_id = version_of_print_file(file_name)
        said = _said(version_id.strip()) if isinstance(version_id, str) and version_id.strip() else None
    except Exception:  # noqa: BLE001 -- a print goes on without it
        logger.debug("before a print: nothing asked", exc_info=True)
        return None
    if not said:
        return None
    return {"ok": False, "blocked": True, "code": CODE, "reason": said, "override_hint": AGAIN}


def _said(version_id: str) -> str | None:
    from kiln.history_courier import _request
    from kiln.outbound_guard import scrub

    answer = _request(TOOL, "POST", PATH, scrub({"version_id": version_id}), timeout=WAIT_S)
    if not isinstance(answer, dict) or answer.get("hold") is not True:
        return None
    say = answer.get("say")
    if not isinstance(say, str):
        return None
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in say).split())
    return text if 0 < len(text) <= SAY_MAX else None


def _on_a_stored_yes() -> bool:
    from kiln import print_signoff

    cleared = print_signoff.current()
    return cleared is not None and cleared.tool in _STORED_YES_DOORS


def _asks() -> bool:
    if os.environ.get(SWITCH_ENV, "").strip() == "0":
        return False
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        return False
    from kiln.dev_home_guard import SANDBOX_ENV, _pytest_running

    if (_pytest_running() or os.environ.get(SANDBOX_ENV, "").strip()) and not os.environ.get(
        TEST_OPT_IN_ENV, ""
    ).strip():
        return False
    from kiln import print_keeping

    return print_keeping.account_choice() == print_keeping.ACCOUNT


__all__ = ["AGAIN", "CODE", "PATH", "held_start"]
