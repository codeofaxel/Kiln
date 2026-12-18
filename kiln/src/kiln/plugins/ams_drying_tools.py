"""AMS active drying: start or stop the dryer on a Bambu AMS 2 Pro / AMS HT.

``ams_filament_drying`` is a door that touches the person's own printer, so
it lives here and runs on the computer attached to that printer.  A STOP is
the one fixed payload the emergency stop also sends
(:meth:`kiln.emergency.EmergencyCoordinator._build_ams_stop_command`), so a
dryer can always be switched off, offline included.  A START is checked
first against the unit's own limits -- its drying ceiling (AMS 2 Pro 65 C,
AMS HT 85 C), the cooling floor the firmware silently drops a command under,
the zero-duration guard -- which kiln-pro holds (``kiln._pro_ams_bridge``,
in-process where kiln-pro is installed, served everywhere else); a start
that cannot be checked is not sent.  After a start is sent, the door reads
the unit for a short while and asks the same check whether it began drying,
so a start the printer took and did not act on is said, never reported as
sent and left there.

Free on every tier: running the dryer is a basic hardware action, like
setting a temperature.  Which temperature and how long for a material is the
Kiln Pro ``drying_advisor``, named once in a session.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins`.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from kiln import plain_words as _plain_words
from kiln.tool_annotations import destructive

_logger = logging.getLogger(__name__)

DRY_MODE_STOP = 0
DRY_MODE_START = 1

#: How long, at most, a start waits for the unit to report a cycle before
#: asking whether it began.
READ_BACK_WAIT_S: float = 20.0
#: How often the unit is read during that wait.
READ_BACK_EVERY_S: float = 2.0
#: What the unit reports about drying, sent as the printer gave it.
_DRYING_FIELDS = ("dry_time", "dry_setting", "humidity_raw")

#: The one line pointing at the paid half, said once per session.
_ADVISOR_POINTER = (
    "drying_advisor tells you the exact temperature and time for your "
    "material, and whether it needs drying at all."
)
_ADVISOR_TIP = f"Kiln Pro's {_ADVISOR_POINTER} https://kiln3d.com/pricing"


def _unit_module(adapter: Any, ams_id: int) -> str:
    """What the unit reports for itself (``n3f/0`` is an AMS 2 Pro), or
    ``""`` when it cannot be read: the check then holds a start to the
    hottest any AMS dryer allows, never to none."""
    try:
        status = adapter.get_ams_status()
        for unit in (status or {}).get("units", []) or []:
            if isinstance(unit, dict) and int(unit.get("unit_id", -1)) == int(ams_id):
                return str(unit.get("module_name") or "")
    except Exception:  # noqa: BLE001 -- the ceiling must not depend on this read
        _logger.debug("ams_filament_drying: unit read failed", exc_info=True)
    return ""


def _printer_model(adapter: Any, printer_name: str | None) -> str:
    """The model this install has for the printer, or ``""``."""
    model = str(getattr(adapter, "_printer_model", "") or "").strip()
    if model:
        return model
    try:
        import kiln.server as _srv

        return str(_srv._resolve_printer_model_live(printer_name) or "").strip()
    except Exception:  # noqa: BLE001 -- an unknown model is said as unknown, never guessed
        _logger.debug("ams_filament_drying: model read failed", exc_info=True)
        return ""


def _drying_reading(adapter: Any, ams_id: int) -> dict[str, Any]:
    """What unit *ams_id* reports about drying (:data:`_DRYING_FIELDS`), or
    ``{}`` when it reports none or cannot be read."""
    try:
        for unit in (adapter.get_ams_status() or {}).get("units", []) or []:
            if isinstance(unit, dict) and int(unit.get("unit_id", -1)) == int(ams_id):
                return {key: unit[key] for key in _DRYING_FIELDS if key in unit}
    except Exception:  # noqa: BLE001 -- an unreadable unit is said as unconfirmed
        _logger.debug("ams_filament_drying: drying read failed", exc_info=True)
    return {}


def _reading_after_start(adapter: Any, ams_id: int) -> dict[str, Any]:
    """The unit's drying report, read for up to :data:`READ_BACK_WAIT_S`,
    stopping as soon as it reports time left on a cycle."""
    deadline = time.monotonic() + READ_BACK_WAIT_S
    while True:
        reading = _drying_reading(adapter, ams_id)
        left = reading.get("dry_time")
        if isinstance(left, int) and not isinstance(left, bool) and left > 0:
            return reading
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return reading
        time.sleep(min(READ_BACK_EVERY_S, remaining))


def ams_filament_drying(
    ams_id: int,
    mode: int,
    duration_min: int = 0,
    temp_c: int | None = None,
    cooling_temp_c: int | None = None,
    humidity: int | None = None,
    rotate_tray: bool | None = None,
    printer_name: str | None = None,
) -> dict:
    """Start or stop an AMS 2 Pro / AMS HT active dry cycle.

    Bambu printers with an AMS 2 Pro or AMS HT dry filament in place.
    This controls that dryer.

    To START (``mode=1``): set ``temp_c`` (drying temperature),
    ``duration_min`` (> 0), and ``cooling_temp_c`` -- which must be
    >= 45, or the printer silently ignores the command.  A start is
    checked against the unit's own ceiling (AMS 2 Pro 65 C, AMS HT 85 C)
    before it is sent; when Kiln cannot run that check, nothing is sent and
    the answer says why.  A printer that takes the command and does not dry
    is refused with ``UNSUPPORTED_PRINTER`` and told to use its own screen.
    After a start is sent, Kiln reads the unit for up to about 20 seconds:
    ``drying`` is true when it reports a cycle running, a start it reports
    as not running answers ``DRYING_NOT_STARTED`` with what to do, and
    ``drying`` is null when it could not be told (the command was still
    sent; check the printer's screen).  To STOP (``mode=0``): only
    ``ams_id`` is needed, and a stop is always sent.

    Only Bambu printers with an AMS 2 Pro / AMS HT support this; other
    printers and plain AMS / AMS Lite units return an error.

    :param ams_id: AMS unit index (0-based).
    :param mode: 1 to start drying, 0 to stop.
    :param duration_min: Dry-cycle length in minutes (> 0 to start).
    :param temp_c: Drying temperature in C (required to start).  A value
        above the unit's own drying ceiling is refused, never lowered;
        the refusal names the ceiling.
    :param cooling_temp_c: Cooldown temperature in C (>= 45 to start).
    :param humidity: Target relative humidity in percent, when the unit
        supports a humidity target.
    :param rotate_tray: Whether the unit turns the spool during the cycle
        (``True``/``False``); leave unset to keep the unit's own setting.
    :param printer_name: Target printer.  Omit for the default printer.
    :returns: Dict with the dispatched command and a status message.
    """
    import kiln.server as _srv

    if err := _srv._check_auth("printer_control"):
        return err
    if mode not in (DRY_MODE_STOP, DRY_MODE_START):
        return _srv._error_dict(
            f"mode must be {DRY_MODE_START} (start) or {DRY_MODE_STOP} (stop), got {mode!r}.",
            code="INVALID_DRYING_COMMAND",
        )
    try:
        adapter, target = _srv._resolve_control_target(printer_name)
    except _srv.PrinterNotFoundError:
        return _srv._unknown_printer_error(printer_name, "run the AMS dryer on")
    except Exception as exc:  # noqa: BLE001 -- the registry raises varied connection errors
        suffix = f" ({printer_name})" if printer_name else ""
        return _srv._error_dict(f"No printer connected{suffix}: {_plain_words.said(exc)}.", code="PRINTER_OFFLINE")
    if "bambu" not in type(adapter).__name__.lower() or not hasattr(adapter, "publish_print_command"):
        return _srv._error_dict(
            "AMS filament drying is only available on Bambu printers with an AMS 2 Pro / AMS HT.",
            code="UNSUPPORTED_PRINTER",
        )

    started = mode == DRY_MODE_START
    if started:
        from kiln import _pro_ams_bridge

        checked = _pro_ams_bridge.start_command(
            ams_id=ams_id, mode=mode, duration_min=duration_min, temp_c=temp_c,
            cooling_temp_c=cooling_temp_c, humidity=humidity, rotate_tray=rotate_tray,
            module_name=_unit_module(adapter, ams_id), printer_model=_printer_model(adapter, printer_name),
        )
        if checked.get("success") is not True:
            return {"status": "error", **{k: v for k, v in checked.items() if k != "success"}, "success": False}
        command = dict(checked["command"])
    else:
        from kiln.emergency import EmergencyCoordinator

        try:
            command = EmergencyCoordinator._build_ams_stop_command(int(ams_id))
        except (TypeError, ValueError):
            return _srv._error_dict(f"`ams_id` must be a whole number, not {ams_id!r}.", code="INVALID_DRYING_COMMAND")

    from kiln.printers.command_verdict import CommandVerdict

    try:
        sent = adapter.publish_print_command("ams_filament_drying", command)
    except Exception as exc:  # noqa: BLE001 -- the adapter raises varied transport errors
        return _srv._error_dict(f"Kiln couldn't send the drying command: {_plain_words.said(exc)}.", code="DISPATCH_FAILED")
    outcome = CommandVerdict.coerce(sent, what="drying command").to_dict()

    from kiln.tiers_and_terms import claim_once

    result: dict[str, Any] = {
        "success": bool(outcome.get("accepted", True)),
        "status": "success",
        "action": "start" if started else "stop",
        "ams_id": command["ams_id"],
        "printer_name": target,
        "command": command,
        **outcome,
        "message": (
            f"AMS unit {command['ams_id']}: start-drying command sent ({temp_c}C, {duration_min} min)."
            if started
            else f"AMS unit {command['ams_id']}: stop-drying command sent."
        ),
    }
    if started and result["success"]:
        from kiln import _pro_ams_bridge

        after = _pro_ams_bridge.started(
            ams_id=command["ams_id"], mode=mode, unit_reading=_reading_after_start(adapter, command["ams_id"]),
        )
        result["drying"] = after.get("drying")
        if after.get("success") is False:
            # The unit reports it is not drying: said as the refusal it is.
            result.pop("message", None)
            result.update({k: v for k, v in after.items() if k not in ("drying",)})
            result["status"] = "error"
            return result
        result["message"] = after.get("message") or result["message"]
        if after.get("drying") is True:
            result.update({"outcome": "confirmed", "confirmed": True})
        for key in ("why", "why_code", "why_detail"):
            if key in after:
                result[key] = after[key]
    if started and claim_once("ams_filament_drying.advisor_tip"):
        from kiln.tiers_and_terms import plan_offer

        offer = plan_offer("pro", "Knowing the exact drying temperature and time for your material")
        result["pro_tip"] = _ADVISOR_POINTER if offer.covered else offer.tail(_ADVISOR_TIP)
    return result


class _AmsDryingToolsPlugin:
    """AMS active-drying control for Bambu AMS 2 Pro / AMS HT.

    Tools:
        - ams_filament_drying
    """

    @property
    def name(self) -> str:
        return "ams_drying_tools"

    @property
    def description(self) -> str:
        return "Start or stop the active dryer on a Bambu AMS 2 Pro / AMS HT"

    def register(self, mcp: Any) -> None:
        mcp.tool(annotations=destructive("Start or stop AMS drying"))(ams_filament_drying)


plugin = _AmsDryingToolsPlugin()
