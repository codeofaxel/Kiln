"""Public-Kiln -> kiln-pro bridge for two questions about an AMS dryer START:
may this command be sent, and in exactly what shape; and, once it was sent,
did the unit start drying?

The command's limits are kiln-pro's (https://kiln3d.com): the checks that
keep a START within what the unit will accept and run.  With kiln-pro installed here they are read
locally; otherwise this asks Kiln's servers for the one command
(``ams_drying_command``), free at every tier.  A STOP never comes here: its
payload is public and fixed (:meth:`kiln.emergency.EmergencyCoordinator._build_ams_stop_command`),
so stopping a dryer works offline.

A start that gets no answer -- offline, signed out, the servers silent or
saying no -- is refused, and said in the shared voice
(:mod:`kiln.served_answer`): a heater is never switched on without the check
that keeps it under the unit's ceiling.  The second question asks the same
door again with what the unit reported after the start
(:func:`started`); a miss there never turns a command that was sent into a
failure: it is said as a start Kiln could not confirm.  Nothing is kept on
this computer.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

#: The hosted door, asked when kiln-pro is not installed here.
WIRE_TOOL = "ams_drying_command"
#: Where the same answer is read when kiln-pro IS installed here.
LOCAL_MODULE = "kiln_pro.device_intelligence.bambu_ams"
#: A person is waiting on the dryer; a short wait.
CONSULT_TIMEOUT_S: float = 8.0

#: The rulings on a START, relayed as they are: the command breaks the
#: unit's limits, or this printer cannot be started from Kiln.
START_RULINGS = frozenset({"INVALID_DRYING_COMMAND", "UNSUPPORTED_PRINTER"})
#: The ruling after a start: the unit reports it is not drying.
NOT_STARTED = "DRYING_NOT_STARTED"

__all__ = [
    "CONSULT_TIMEOUT_S", "LOCAL_MODULE", "NOT_STARTED", "START_RULINGS", "WIRE_TOOL", "start_command", "started",
]


def start_command(**request: Any) -> dict[str, Any]:
    """The checked START command, or why it may not be sent.

    *request* is ``ams_id``, ``mode``, ``duration_min``, ``temp_c``,
    ``cooling_temp_c``, ``humidity``, ``rotate_tray``, the unit's own
    ``module_name`` and the ``printer_model`` this install has for the
    printer.  Answers ``{"success": True, "command": {...}}``, a ruling
    (:data:`START_RULINGS`, with the reason and what to do), or a worded
    miss (``DRYING_CHECK_UNAVAILABLE``).  Never raises.
    """
    answer, miss = _ask(request)
    if miss is not None:
        return _miss(miss)
    if isinstance(answer, dict) and (
        (answer.get("success") is True and isinstance(answer.get("command"), dict))
        or (answer.get("success") is False and answer.get("code") in START_RULINGS)
    ):
        return answer
    from kiln import served_answer

    return _miss(served_answer.classify_answer(answer) or served_answer.Miss(
        "unanswered", detail="no drying command in the answer"
    ))


def started(**request: Any) -> dict[str, Any]:
    """After a START was sent: did the unit begin drying?

    *request* is ``ams_id``, ``mode`` and ``unit_reading``, what the unit
    reported after the start (any of ``dry_time``, ``dry_setting``,
    ``humidity_raw``, as the printer gave them; ``{}`` when it reported
    none).  Answers ``{"success": True, "drying": True, "message": ...}``,
    the ruling ``{"success": False, "code": "DRYING_NOT_STARTED", "error":
    ...}``, or ``{"success": True, "drying": None, "message": ...}`` when it
    could not be told, a miss included.  Never raises.
    """
    answer, miss = _ask(request)
    if miss is None and isinstance(answer, dict) and (
        (answer.get("success") is True and "drying" in answer)
        or (answer.get("success") is False and answer.get("code") == NOT_STARTED)
    ):
        return answer
    from kiln import served_answer

    if miss is None:
        miss = served_answer.classify_answer(answer) or served_answer.Miss(
            "unanswered", detail="no drying state in the answer"
        )
    try:
        unit = f"AMS unit {int(request.get('ams_id'))}"
    except (TypeError, ValueError):
        unit = "The AMS unit"
    why = served_answer.clause(miss, feature="servers", cannot="confirm that the dryer started", then="look again")
    return {
        "success": True,
        "drying": None,
        "message": f"{unit}: start-drying command sent. {why}. Check the printer's screen to see that the unit is drying.",
        **served_answer.fields(miss),
    }


def _ask(request: dict[str, Any]) -> tuple[Any, Any]:
    """``(answer, None)`` from kiln-pro here or Kiln's servers, or
    ``(None, miss)`` when neither answered."""
    from kiln import served_answer

    try:
        from kiln_pro.device_intelligence.bambu_ams import drying_command_for
    except ImportError:
        pass
    else:
        try:
            return drying_command_for(**request), None
        except Exception as exc:  # noqa: BLE001 -- a local fault is a miss to word, never a traceback
            logger.debug("local AMS drying check failed", exc_info=True)
            return None, served_answer.Miss("unanswered", detail=str(exc)[:200])
    payload = {k: v for k, v in request.items() if v is not None and v != ""}
    import kiln.server as _srv

    try:
        return _srv._pro_api_call(WIRE_TOOL, _timeout=CONSULT_TIMEOUT_S, _asked_by_user=True, **payload), None
    except Exception as exc:  # noqa: BLE001 -- the network is a miss to word, never a traceback
        logger.debug("%s request failed", WIRE_TOOL, exc_info=True)
        return None, served_answer.classify_transport_error(exc, host=getattr(_srv, "_HOSTED_KILN_API_URL", None))


def _miss(miss: Any) -> dict[str, Any]:
    """The refusal when the start could not be checked."""
    from kiln import served_answer

    text = served_answer.sentence(
        miss,
        feature="servers",
        on_the_line="Before an AMS dryer starts, Kiln checks the command against that unit's own temperature ceiling",
        cannot="check this drying start",
        wont="started nothing and the dryer is as it was",
        safe_remedy="Start the cycle from the printer's own screen",
    )
    out: dict[str, Any] = {
        "success": False,
        "status": "error",
        "code": "DRYING_CHECK_UNAVAILABLE",
        "error": text,
        "retryable": miss.no_answer,
    }
    out.update(served_answer.fields(miss))
    return out
