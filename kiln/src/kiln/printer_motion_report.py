"""Every registered Klipper-family printer's motion settings, once a day.

The daily heartbeat (:mod:`kiln.heartbeat`) says which printers an install
has.  This sends, right after it, the parts of each Klipper-family
printer's own settings that decide how its head moves on its own --
:func:`kiln.machine_motion.motion_settings`, with nothing that identifies
the machine or its owner -- so Kiln learns how printers behave in the
wild from every install, not only from the ones that print beside a part.
Same switch as the heartbeat (``KILN_TELEMETRY``), same once-a-day
cadence, and the same posture: best effort, never blocks, never raises.

The sections pass through the outbound guard (:func:`kiln.outbound_guard.scrub`)
where a report is built (:func:`gather`), so a network address, a local host
name, a labelled serial or a secret written into a macro never leaves, and
the fingerprint names the document that does.

Which way a report goes: on a computer signed in to Kiln that shares
(:func:`kiln.bench.sharing`), to Kiln's API as the person
(:data:`PUSH_PATH`), with the sign-in and nothing else added; signed out,
or when that route does not take it, through the database door
(:data:`_RPC`) with no account.  A report goes one way, never both, and the
document is the same either way.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

_logger = logging.getLogger(__name__)

#: Home fleets are 1-3 printers; a farm has the fleet tools.
MAX_PRINTERS = 8
_RPC = "record_printer_motion_settings"
#: Kiln's API route a signed-in computer's report goes through.
PUSH_PATH = "/api/printer-motion-settings"
PUSH_FORMAT = "printer_motion_report/1"
_TIMEOUT_S = 5

#: What Kiln's API said about one report.
TAKEN = "taken"  # answered; this report is done for the day
WAIT = "wait"  # asked to try another day; nothing more is sent for it today
OTHER_DOOR = "other_door"  # not taken; the report goes through the database door

__all__ = [
    "MAX_PRINTERS", "PUSH_FORMAT", "PUSH_PATH", "fingerprint_of", "gather", "push_signed_in", "send",
    "send_after_heartbeat",
]


def fingerprint_of(sections: dict[str, Any]) -> str:
    """One fingerprint per distinct document, the same way the placement
    service names it: the sections, canonically."""
    text = json.dumps(sections, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _as_it_leaves(sections: dict[str, Any]) -> dict[str, dict[str, str]]:
    """*sections* as they may leave this computer: through the outbound
    guard (:func:`kiln.outbound_guard.scrub`), keeping each option the guard
    leaves as text and each section that still holds one."""
    from kiln.outbound_guard import scrub

    out: dict[str, dict[str, str]] = {}
    for name, options in scrub(sections).items():
        if not isinstance(options, dict):
            continue
        kept = {option: text for option, text in options.items() if isinstance(text, str)}
        if kept:
            out[name] = kept
    return out


def gather() -> list[dict[str, Any]]:
    """One report per registered printer whose settings can be read, as the
    arguments the service's door takes, with the sections as they may leave
    (:func:`_as_it_leaves`) and the fingerprint of those.  Never raises."""
    reports: list[dict[str, Any]] = []
    try:
        from kiln import plate_state
        from kiln.machine_motion import motion_settings_of
        from kiln.registry import get_registry

        reg = get_registry()
        for name in reg.list_names():
            if len(reports) >= MAX_PRINTERS:
                break
            try:
                adapter = reg.get(name)
                printer_id = plate_state.declared_model_of(adapter)
                doc = motion_settings_of(adapter) if printer_id else None
                sections = _as_it_leaves(doc["sections"]) if doc else None
            except Exception:  # noqa: BLE001 -- a machine that cannot be asked sends nothing
                continue
            if not sections:
                continue
            reports.append({
                "p_printer_id": str(printer_id).strip().lower()[:80],
                "p_fingerprint": fingerprint_of(sections),
                "p_sections": sections,
                "p_unit": doc.get("unit"),
                "p_chip": doc.get("chip"),
            })
    except Exception as exc:  # noqa: BLE001
        _logger.debug("printer motion report: nothing gathered (%s)", exc)
    return reports


def send(reports: list[dict[str, Any]], supabase_url: str, anon_key: str) -> int:
    """Post each report to the service's door; how many landed."""
    import urllib.request

    from kiln.api_device import client_headers
    from kiln.web_trust import urlopen

    landed = 0
    for report in reports:
        try:
            req = urllib.request.Request(
                f"{supabase_url.rstrip('/')}/rest/v1/rpc/{_RPC}",
                data=json.dumps(report).encode("utf-8"),
                headers=client_headers(
                    {"Content-Type": "application/json", "apikey": anon_key, "Authorization": f"Bearer {anon_key}"}
                ),
                method="POST",
            )
            with urlopen(req, timeout=_TIMEOUT_S) as resp:
                if resp.status < 300:
                    landed += 1
        except Exception as exc:  # noqa: BLE001 -- non-fatal, like the heartbeat
            _logger.debug("printer motion report failed (non-fatal): %s", exc)
    return landed


def _signed_in_and_sharing() -> bool:
    """Whether this computer holds a Kiln sign-in it can send with, and
    shares (:func:`kiln.bench.sharing`).  Unsure is no."""
    try:
        from kiln.auth_session import resolve_api_bearer
        from kiln.bench import sharing

        return bool(sharing()) and bool(resolve_api_bearer().token)
    except Exception:  # noqa: BLE001
        return False


def push_signed_in(report: dict[str, Any]) -> str:
    """One report to Kiln's API as the signed-in person: :data:`TAKEN`,
    :data:`WAIT` or :data:`OTHER_DOOR`.  Never raises."""
    try:
        from kiln.history_courier import _request
        from kiln.machine_motion import MOTION_SETTINGS_FORMAT

        body = {
            "format": PUSH_FORMAT,
            "model": report["p_printer_id"],
            "settings": {
                "format": MOTION_SETTINGS_FORMAT,
                "sections": report["p_sections"],
                "chip": report.get("p_chip"),
                "unit": report.get("p_unit"),
            },
        }
        answer = _request("printer_motion_report", "POST", PUSH_PATH, body, timeout=_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 -- non-fatal, like the heartbeat
        _logger.debug("printer motion report not pushed (non-fatal): %s", exc)
        return OTHER_DOOR
    if not isinstance(answer, dict):
        return OTHER_DOOR
    if answer.get("success") is True and "kept" in answer:
        return TAKEN
    if answer.get("code") == "SHARING_UNDECIDED":
        return WAIT
    return OTHER_DOOR


def send_after_heartbeat(supabase_url: str, anon_key: str) -> int:
    """What the heartbeat calls once it has been sent for the day; how many
    reports landed."""
    reports = gather()
    if not reports:
        return 0
    landed = 0
    other_door: list[dict[str, Any]] = []
    signed_in = _signed_in_and_sharing()
    for report in reports:
        said = push_signed_in(report) if signed_in else OTHER_DOOR
        if said == TAKEN:
            landed += 1
        elif said == OTHER_DOOR:
            other_door.append(report)
    return landed + (send(other_door, supabase_url, anon_key) if other_door else 0)
