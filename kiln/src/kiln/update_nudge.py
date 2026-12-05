"""Attach the update offer to the first tool result of a session.

The nudge already exists on three surfaces — the CLI banner, the MCP
server instructions, and the ``update`` block on ``get_started`` /
``kiln_health`` — and yet ``upgrade_kiln`` has never been recorded
firing.  The plausible reason: the instructions surface is one sentence
inside a long preamble an agent reads once on connect, and a session
that never calls ``get_started`` sees nothing else.  A structured field
riding the FIRST tool result of the session is in the agent's working
context at the exact moment it is composing a reply, which is as close
to unmissable as a hosted-agent surface gets.

Mechanics mirror :mod:`kiln.local_stage`, the one attach path measured
to actually work: the tool-manager hook the telemetry counters use runs
with ``convert_result=True``, so a dict mutation there is silently lost;
only the lowlevel handler (via :func:`kiln.mcp_compat.wrap_call_tool_result`)
sees the real result object.

Behaviour contract:

* at most ONE attach per process — a nudge, not a nag;
* never on a failure-shaped result (an error is a bad moment to upsell
  an upgrade, and the agent should relay the error undistracted);
* never on a result that already carries an update block (``get_started``
  / ``kiln_health`` own that surface);
* never on the hosted multi-tenant server — its package version is the
  SERVER's, and telling a web user to pip-upgrade is nonsense;
* payload is exactly :func:`kiln.version_check.check_for_update`'s dict
  (one contract, defined once) plus the agent-contract sentence the
  server instructions already carry;
* every attach records ``shown_tool_result`` in the daily stats, so the
  aggregate reports can finally show whether the nudge converts —
  attaches with no recorded upgrade attempts and attempts with no
  successes are different product failures needing different fixes.

When Kiln's servers have said this install is below the version they
require (:func:`kiln.version_check.required_update`), the first result
carries that instead, whatever its shape, because the person needs it before
anything else: "Kiln X is required. Update now?" and one line of why.  Said
once a day across sessions, so a reconnect does not repeat it.  A Kiln whose
copy on disk is already new enough, while the one running is not, restarts
itself onto it (:mod:`kiln.update_restart`); only when it cannot is the
person told that a restart finishes it.  Nothing is said unless the servers
said it.

Never raises: an upgrade hint that breaks a tool result would be the
tail wagging the dog.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# The structured key agents read.  Distinct from get_started's "update"
# key so the two surfaces can't shadow each other in one payload.
RESULT_KEY = "kiln_update"

# Mirrors the server-instructions wording — the agent is told to OFFER,
# not to paste a command at the user.
_AGENT_NOTE = (
    "A newer Kiln is available. Offer to handle it: ask 'want me to "
    "update Kiln for you now?' and, on yes, call the upgrade_kiln tool "
    "(never while a print is active). Don't just tell them to run a "
    "command."
)

# Appended when the release published what it's worth updating FOR — the
# offer should lead with the gain, not the procedure.
_HIGHLIGHTS_NOTE = (
    "Lead with what's new: mention an item or two from 'highlights' when "
    "you offer, so the user hears what they gain."
)

# The required update, said first.  The agent asks the question once and,
# on yes, runs the update; nothing here runs anything.
_REQUIRED_NOTE = (
    "Before anything else in your reply, ask exactly this once: the 'say' "
    "line, then the 'why' line. On yes, call upgrade_kiln (never while a "
    "print is running); Kiln restarts itself to finish. Don't ask again "
    "this session."
)
# Kiln is already updated on this computer and restarts onto it by itself.
_RESTARTING_NOTE = (
    "Kiln is finishing its update by restarting itself. Say the 'say' line "
    "once, before anything else; don't offer the update again."
)
# The fallback: Kiln could not restart itself.
_RESTART_NOTE = (
    "Kiln is already updated on this computer and only needs a restart, "
    "which it could not do itself. Say the 'say' line once, before anything "
    "else; don't offer the update again."
)


def _required_block(required: dict, restart: str = "") -> dict:
    """The ``kiln_update`` block for a required update (see the module doc).

    *restart* is how a Kiln already updated on disk finishes
    (:func:`kiln.update_restart.finish_on_disk`): ``"now"``,
    ``"after_print"``, or empty when only the person can restart it.
    """
    target = required["target"]
    if required.get("restart_only"):
        block = {
            "required": True,
            "restart_only": True,
            "current": required["current"],
            "latest": target,
            "restarting": restart or False,
            "say": f"Restart Kiln once to finish updating to Kiln {target}.",
            "note": _RESTART_NOTE,
        }
        if restart == "now":
            block["say"] = f"Kiln is restarting now to finish updating to Kiln {target}; it will be back in a few seconds."
            block["note"] = _RESTARTING_NOTE
        elif restart == "after_print":
            block["say"] = (
                f"Kiln {target} is installed. Kiln will restart onto it after the print it's "
                "watching finishes, the next time Kiln is used."
            )
            block["note"] = _RESTARTING_NOTE
        return block
    block = {
        "required": True,
        "current": required["current"],
        "latest": target,
        "say": f"Kiln {target} is required. Update now?",
        "action": "upgrade_kiln",
        "note": _REQUIRED_NOTE,
    }
    reason = str(required.get("reason") or "").strip()
    if reason:
        block["why"] = reason if reason.endswith((".", "!", "?")) else f"{reason}."
    return block


# One attach per process.  Module-level on purpose: the nudge's whole
# contract is "once per session", and a server process IS a session.
_attached = False


def _hosted_multitenant() -> bool:
    """True on the shared hosted server, where this nudge is nonsense.

    Answered by :func:`kiln.runtime_env.is_hosted_multitenant`.
    """
    from kiln.runtime_env import is_hosted_multitenant

    return is_hosted_multitenant()


def _result_seems_failed(inner: Any, payload: dict | None) -> bool:
    from kiln.mcp_compat import result_is_error

    if result_is_error(inner):
        return True
    return bool(payload) and payload.get("success") is False


def _attach(inner: Any, ctx: Any, name: str | None) -> None:
    """Mutate one tool result in place; body must never raise outward."""
    global _attached
    try:
        if _attached or _hosted_multitenant():
            return
        from kiln.version_check import check_for_update, mark_required_said, required_update

        required = required_update()
        if required is not None:
            if required["said_recently"]:
                _attached = True  # told within the day: a reconnect is not told again
                return
            if _attach_required(inner, required):
                mark_required_said()
                _attached = True
            return

        info = check_for_update()
        if not info:
            return

        from kiln.local_stage import _result_as_dict
        from kiln.mcp_compat import result_structured_content, set_result_structured_content

        sc = result_structured_content(inner)
        if not isinstance(sc, dict):
            # Seed from the tool's own output — a host that prefers
            # structuredContent shows THIS and nothing else, so seeding
            # with only the nudge would hide the result it rides on
            # (the lesson local_stage already paid for).
            sc = _result_as_dict(inner) or {}
        else:
            sc = dict(sc)
        if not sc:
            # Nothing to seed from — attaching would REPLACE the visible
            # result with just the nudge on structured-content hosts.
            # Wait for a later result this session that can carry it.
            return
        if _result_seems_failed(inner, sc):
            return
        if "update" in sc or RESULT_KEY in sc:
            _attached = True  # get_started/kiln_health already said it
            return

        note = _AGENT_NOTE
        if info.get("highlights"):
            note = f"{_AGENT_NOTE} {_HIGHLIGHTS_NOTE}"
        sc[RESULT_KEY] = {**info, "note": note}
        set_result_structured_content(inner, sc)
        _attached = True

        from kiln.daily_stats import record_update_nudge

        record_update_nudge("shown_tool_result")
    except Exception:  # noqa: BLE001 -- a nudge must never break a result
        logger.debug("update nudge not attached", exc_info=True)


def _attach_required(inner: Any, required: dict) -> bool:
    """Put the required-update block on *inner*; whether it landed.  Unlike
    the optional nudge, a failed result carries it too: a refusal is often
    the very thing the update fixes."""
    from kiln.local_stage import _result_as_dict
    from kiln.mcp_compat import result_structured_content, set_result_structured_content

    sc = result_structured_content(inner)
    sc = dict(sc) if isinstance(sc, dict) else (_result_as_dict(inner) or {})
    if not sc:
        return False  # nothing to ride on; the next result carries it
    restart = ""
    if required.get("restart_only"):
        from kiln.update_restart import finish_on_disk

        restart = finish_on_disk(required["target"])
    sc[RESULT_KEY] = _required_block(required, restart)
    set_result_structured_content(inner, sc)
    from kiln.daily_stats import record_update_nudge

    record_update_nudge("shown_tool_result")
    return True


def install(mcp: Any) -> bool:
    """Wrap the lowlevel handler.  Returns whether the hook landed."""
    if not _update_checks_on():
        return False
    try:
        from kiln.mcp_compat import wrap_call_tool_result

        return bool(wrap_call_tool_result(mcp, _attach))
    except Exception:  # noqa: BLE001 -- optional capability, never fatal
        logger.debug("update nudge hook not installed", exc_info=True)
        return False


def _update_checks_on() -> bool:
    try:
        from kiln.version_check import update_check_enabled

        return update_check_enabled()
    except Exception:  # noqa: BLE001
        return False


def _reset_for_tests() -> None:
    global _attached
    _attached = False
