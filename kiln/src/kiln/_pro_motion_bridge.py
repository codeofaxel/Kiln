"""Where a head-motion plan (home, park, wipe, purge) comes from.

Public Kiln owns the doors, the safety floor, the consent rule for a Z home
that presses the nozzle onto the plate, every refusal's wording, and the
executor that sends a plan's lines to the printer
(:mod:`kiln.printers.motion_plan`).  The plan for a given model is handed
over by kiln-pro one plan at a time.

A plan comes from one of three places, tried in order:

1. **kiln-pro importable**: ``kiln_pro.motion.build_plan``.
2. **served**: the signed-in user's Kiln asks the hosted service
   (``POST /api/tools/motion_plan``).  The service decides what it serves to
   each install and account; a refusal is relayed as it comes.
3. **cached**: the last served plan for that machine, kept on disk
   encrypted to the sign-in, used only when the service did not answer.  A
   refusal from the service clears that cached plan.

None of the three → ``None``, and the public floor answers with its own
refusal or in-place purge.  Never a stub that claims success.  Nothing here
gates a tier.

Why there is no plan is kept too (:func:`miss_for`, a
:class:`kiln.served_answer.Miss`): offline, signed out, no answer, or
refused.  :mod:`kiln.served_answer` decides which.

Plan document (``schema: "motion_plan/1"``), the contract both sides pin:

* ``printer_id``, ``verb`` (``home`` / ``park`` / ``wipe`` / ``purge``),
  ``ok``; when ``ok`` is false, ``refusal: {"code", "message"}`` carries the
  record's own reason and the executor wraps it in the public wording.
* ``steps``: list of ``{number, label, you_will_see, stops_when, gcode,
  leaves, touches_plate}`` -- the whole sequence; step mode is local.
* ``homed_axes``, ``heats_nozzle_to_c``, ``sequence_source``, ``summary``
  (the full-run sentence), ``resting_position``, ``homed_flag_bits``
  (axis → bit index, or ``None``), ``raise_clearance_mm``,
  ``z_home_on_plate`` (the Z step presses the plate: consent applies).
* purge / wipe: ``pre_gcode`` (sent before the heater), ``post_gcode``
  (sent after the extrude, before ``M82``), ``after`` (the sentence),
  ``placement`` (the ``purge_station`` dict), ``watch_seconds``,
  ``end_retract_mm``, ``details`` (``wipe_c``, ``done_below_c``, ...).
* ``finish``: ``{fan_on, handoff_c, timeout_s, fan_off, over_chute}`` --
  the cool-down the executor runs after the heater goes off.

Requests name the machine: ``printer_id`` (catalogue model), ``serial``,
``verb``, ``axes``, ``on_plate_ok`` (the person consented to a Z home onto
the plate); ``reported_model`` (:func:`kiln.printer_model_check.reported_row`)
when the machine names one; and ``upgrade`` when the owner recorded one
(:func:`kiln.printer_model_check.stated_upgrade`).  The serial leaves this
computer only as a one-way code (:mod:`kiln.outbound_guard`).  Every
function here returns ``None`` when nothing answers.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from kiln.served_answer import Miss, classify_answer, classify_transport_error

logger = logging.getLogger(__name__)

SCHEMA = "motion_plan/1"
VERBS = ("home", "park", "wipe", "purge")

#: Seconds the service is not asked again after it could not be reached.
SERVICE_BACKOFF_S: float = 60.0
_service_down_until: float = 0.0
#: The miss recorded when the backoff began, repeated to doors asked during it.
_service_down_miss: Miss | None = None
_UNREACHABLE_CODES = frozenset({"SERVER_UNREACHABLE", "KILN_API_HTTP_ERROR"})

#: Why the last ask for each request came back without a plan, keyed by
#: :func:`_key`.  Written by :func:`_served_plan`, cleared by a served
#: plan, read by :func:`miss_for`.
_misses: dict[tuple[str, str, str, str, bool], Miss] = {}


#: The service's word for "this install has not reported that printer".
_NOT_REPORTED_CODE = "MACHINE_NOT_PAIRED"


def _ask_service(model: str, **request: Any) -> Any:
    """One ask of the hosted door for *model*; asked once more after
    :func:`kiln.heartbeat.report_new_printer` when the service answers that
    the printer is not reported and the report goes out.  Otherwise the
    first answer stands.
    """
    from kiln.server import _pro_api_call

    answer = _pro_api_call("motion_plan", _asked_by_user=False, **request)
    miss = classify_answer(answer) if isinstance(answer, dict) else None
    if miss is None or miss.code != _NOT_REPORTED_CODE:
        return answer
    try:
        from kiln.heartbeat import report_new_printer

        reported = report_new_printer(model)
    except Exception:  # noqa: BLE001 -- the report is a courtesy; the refusal stands without it
        logger.debug("reporting a new printer failed", exc_info=True)
        reported = False
    if not reported:
        return answer
    return _pro_api_call("motion_plan", _asked_by_user=False, **request)


def _local_pro() -> Any | None:
    """``kiln_pro.motion`` when it is installed, else ``None``; checked on every call."""
    try:
        from kiln_pro import motion  # type: ignore[import-not-found]
    except ImportError:
        return None
    except Exception:  # noqa: BLE001 -- a broken pro install degrades to the floor
        logger.debug("kiln_pro.motion failed to import; serving the public floor", exc_info=True)
        return None
    return motion


def available() -> bool:
    """True when kiln-pro is importable here.  Not "a plan is obtainable":
    a served or cached plan needs no kiln-pro; ask :func:`plan_for`."""
    return _local_pro() is not None


def _is_plan(doc: Any) -> bool:
    return isinstance(doc, dict) and doc.get("schema") == SCHEMA and doc.get("verb") in VERBS


def _machine_request(adapter: Any, verb: str, axes: str, on_plate_ok: bool) -> dict[str, Any]:
    model = str(getattr(adapter, "_printer_model", "") or "").strip().lower()
    serial = str(getattr(adapter, "serial", "") or getattr(adapter, "_serial", "") or "").strip()
    request = {"printer_id": model, "serial": serial, "verb": verb, "axes": axes, "on_plate_ok": bool(on_plate_ok)}
    from kiln.printer_model_check import reported_row, stated_upgrade

    if reported := reported_row(adapter):
        request["reported_model"] = reported
    if upgrade := stated_upgrade(adapter):
        request["upgrade"] = upgrade
    return request


#: What the local plan builder takes; the rest of a request is for the service.
_BUILD_KEYS = ("printer_id", "serial", "verb", "axes", "on_plate_ok")


def _key(request: dict[str, Any]) -> tuple[str, str, str, str, bool]:
    return (
        str(request.get("printer_id") or ""), str(request.get("serial") or ""),
        str(request.get("verb") or ""), str(request.get("axes") or ""), bool(request.get("on_plate_ok")),
    )


def plan_for(adapter: Any, verb: str, *, axes: str = "XYZ", on_plate_ok: bool = False) -> dict[str, Any] | None:
    """The plan document for *verb* on *adapter*'s machine, or ``None``.

    Local kiln-pro first, then the service, then the cache.  A served plan
    is written to the cache; a cached plan is served only for the same
    machine, and carries ``from_cache`` and ``cache_because`` (why the
    service was not the source this time).  A plan that says ``ok: false`` is still a plan:
    the record's own refusal reason, handed back for the door to word.
    ``None`` leaves the reason in :func:`miss_for`.
    """
    request = _machine_request(adapter, verb, axes, on_plate_ok)
    if not request["printer_id"]:
        return None
    pro = _local_pro()
    if pro is not None and hasattr(pro, "build_plan"):
        try:
            doc = pro.build_plan(**{k: request[k] for k in _BUILD_KEYS})
            if _is_plan(doc):
                return doc
        except Exception:  # noqa: BLE001 -- a local builder fault falls through to the service
            logger.debug("kiln_pro.motion.build_plan raised; asking the service", exc_info=True)
    from kiln.printers import motion_plan_cache as _cache

    doc = _served_plan(request)
    if _is_plan(doc):
        _cache.store(request, doc)
        return doc
    miss = _misses.get(_key(request))
    if miss is not None and miss.cause == "refused":
        _cache.forget(request)
        return None
    doc = _cache.load(request)
    if _is_plan(doc):
        doc = dict(doc)
        doc["from_cache"] = True
        if miss is not None:
            doc["cache_because"] = miss.cause
        return doc
    return None


def miss_for(adapter: Any, verb: str, *, axes: str = "XYZ", on_plate_ok: bool = False) -> Miss | None:
    """Why the last :func:`plan_for` for this request came back without a
    served plan, or ``None`` when it was served (or never asked)."""
    return _misses.get(_key(_machine_request(adapter, verb, axes, on_plate_ok)))


def _back_off(miss: Miss) -> None:
    global _service_down_until, _service_down_miss
    _service_down_until = time.monotonic() + SERVICE_BACKOFF_S
    _service_down_miss = miss


def _served_plan(request: dict[str, Any]) -> dict[str, Any] | None:
    """Ask the hosted service for the plan; ``None`` when it does not answer
    or answers no, with why in :data:`_misses` either way.

    Goes through ``kiln.server._pro_api_call``.  The service's own message
    is kept on the miss; the public floor words the refusal the user sees.
    """
    key = _key(request)
    if time.monotonic() < _service_down_until:
        if _service_down_miss is not None:
            _misses[key] = _service_down_miss
        return None
    try:
        from kiln.server import _pro_api_call  # noqa: F401 -- the door must open before it is asked
    except Exception:  # noqa: BLE001
        _misses[key] = Miss("unanswered", detail="the served door could not be opened on this install")
        return None
    try:
        answer = _ask_service(str(request.get("printer_id") or ""), **request)
    except Exception as exc:  # noqa: BLE001 -- the network is a degrade, never a motion
        logger.debug("motion_plan request failed", exc_info=True)
        miss = classify_transport_error(exc)
        _back_off(miss)
        _misses[key] = miss
        return None
    if not isinstance(answer, dict):
        _misses[key] = Miss("unanswered", detail="not an answer")
        return None
    doc = answer.get("plan") if "plan" in answer else answer
    if _is_plan(doc):
        _misses.pop(key, None)
        return doc
    miss = classify_answer(answer) or Miss("unanswered", detail="an answer with no plan in it")
    if miss.code or miss.detail:
        logger.info("motion_plan not served (%s): %s", miss.cause, miss.detail or miss.code)
    if miss.code in _UNREACHABLE_CODES:
        _back_off(miss)
    _misses[key] = miss
    return None


def around_plate(
    record: dict[str, Any], *, printer_model: str, action: str, clearance_mm: float | None,
) -> list[dict[str, Any]] | None:
    """The served path around the part on the plate, for one home or park.

    Sends the plate's status and the part's footprint, height, file name
    and model.  Nothing is cached.  ``None`` when there is no path or no
    answer, with why in :data:`_misses`; the caller then refuses and asks
    the person.
    """
    model = str(printer_model or "").strip().lower()
    job = record.get("job") if isinstance(record, dict) else None
    if not model or not isinstance(job, dict):
        return None
    key = (model, "", f"around_plate:{action}", "", False)
    if time.monotonic() < _service_down_until:
        if _service_down_miss is not None:
            _misses[key] = _service_down_miss
        return None
    plate = {
        "status": record.get("status"),
        "job": {
            "file": str(job.get("file") or "").replace("\\", "/").rsplit("/", 1)[-1],
            "footprint_mm": job.get("footprint_mm"),
            "max_z_mm": job.get("max_z_mm"),
            "printer_id": job.get("printer_id"),
        },
    }
    try:
        answer = _ask_service(model, printer_id=model, verb=action, plate=plate, clearance_mm=clearance_mm)
    except Exception as exc:  # noqa: BLE001 -- the network is a degrade, never a motion
        logger.debug("around-the-plate request failed", exc_info=True)
        miss = classify_transport_error(exc)
        _back_off(miss)
        _misses[key] = miss
        return None
    if isinstance(answer, dict) and "around_plate" in answer:
        _misses.pop(key, None)
        steps = answer.get("around_plate")
        return steps if isinstance(steps, list) and steps else None
    miss = classify_answer(answer) or Miss("unanswered", detail="an answer with no path in it")
    if miss.code in _UNREACHABLE_CODES:
        _back_off(miss)
    _misses[key] = miss
    return None


def station_supports(adapter: Any, station: dict[str, Any] | None, capability: str) -> tuple[bool, str] | None:
    """``(ok, why)`` from local kiln-pro's gate, or ``None`` when it is not here.

    Used by the doors and ``kiln doctor`` to say in one sentence what this
    model can do; without local kiln-pro the answer comes from the plan
    document's ``ok`` / ``refusal`` instead (see :func:`plan_for`).
    """
    pro = _local_pro()
    if pro is None or not hasattr(pro, "station_supports"):
        return None
    try:
        answer = pro.station_supports(station, capability)
    except Exception:  # noqa: BLE001
        logger.debug("kiln_pro.motion.station_supports raised", exc_info=True)
        return None
    if answer is None:
        return None
    return bool(answer[0]), str(answer[1])
