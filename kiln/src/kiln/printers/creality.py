"""Creality FDM adapter backed by Moonraker/Klipper when available."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, BinaryIO, ClassVar
from urllib.parse import urlparse, urlunparse

import requests

from kiln.printers.base import (
    CAMERA_UNREACHABLE,
    ActiveSlotReading,
    CameraStreamError,
    FilamentOpPlan,
    FilamentOpResult,
    FirmwareStatus,
    FirmwareUpdateResult,
    FolderEntry,
    JobProgress,
    MachineIdentity,
    NozzleSetting,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterFile,
    PrinterState,
    PrintResult,
    StatedFilament,
    StreamCapability,
    UploadResult,
    delegate_outcome_lifecycle,
)
from kiln.printers.command_verdict import CommandVerdict
from kiln.printers.moonraker import _BOX_FEEDS_IT, _BOX_NOT_READ, MoonrakerAdapter

_MOONRAKER_PROBE_PATH = "/server/info"
_DEFAULT_CREALITY_MOONRAKER_PORTS: tuple[int, ...] = (7125, 80, 4408)
_MODEL_ALIASES: dict[str, str] = {
    "creality_k1_max": "k1_max",
    "k1 max": "k1_max",
    "k1-max": "k1_max",
    "creality_k1c": "k1c",
    "k1 c": "k1c",
    "creality_k1_se": "k1_se",
    "k1 se": "k1_se",
    "k1-se": "k1_se",
    "creality_k2": "k2",
    "creality_k2_pro": "k2_pro",
    "k2 pro": "k2_pro",
    "k2-pro": "k2_pro",
    "creality_k2_plus": "k2_plus",
    "k2 plus": "k2_plus",
    "k2-plus": "k2_plus",
    "creality_k2_se": "k2_se",
    "k2 se": "k2_se",
    "k2-se": "k2_se",
    "creality hi": "creality_hi",
    "creality-hi": "creality_hi",
    "ender 3 v3": "ender3_v3",
    "ender-3 v3": "ender3_v3",
    "ender-3-v3": "ender3_v3",
    "ender 3 v3 ke": "ender3_v3_ke",
    "ender-3 v3 ke": "ender3_v3_ke",
    "ender-3-v3-ke": "ender3_v3_ke",
    "ender 3 v3 plus": "ender3_v3_plus",
    "ender-3 v3 plus": "ender3_v3_plus",
    "ender-3-v3-plus": "ender3_v3_plus",
    "ender 3 v4": "ender3_v4",
    "ender-3 v4": "ender3_v4",
    "ender-3-v4": "ender3_v4",
    "ender 5 max": "ender5_max",
    "ender-5 max": "ender5_max",
    "ender-5-max": "ender5_max",
    "cr-10 se": "cr10_se",
    "cr10 se": "cr10_se",
    "sparkx i7": "sparkx_i7",
    "sparkx-i7": "sparkx_i7",
}
_OFFICIAL_ROOT_SERVICE_MODELS: frozenset[str] = frozenset(
    {"k1", "k1_max", "k1c", "ender3_v3_ke", "cr10_se"}
)
_UNROOTABLE_2025_REVISIONS: frozenset[str] = frozenset({"k1c", "k1_max"})
_OFFICIAL_STOCK_FLUIDD_MODELS: frozenset[str] = frozenset(
    {"ender3_v3", "ender3_v3_plus", "k2", "k2_pro", "k2_plus"}
)
_COMMUNITY_FLUIDD_MODELS: frozenset[str] = frozenset({"creality_hi"})
_UNKNOWN_STOCK_MOONRAKER_MODELS: frozenset[str] = frozenset(
    {"k1_se", "k2_se", "ender3_v4", "ender5_max"}
)
_LEGACY_SERIAL_MODELS: frozenset[str] = frozenset(
    {"ender3", "ender3_v2", "ender3_s1", "ender3_s1_pro", "ender5", "cr10",
     "ender3_v3_se"}
)
_CFS_OBJECT_KEYWORDS: tuple[str, ...] = (
    "cfs",
    "box",
    "filament_box",
    "filament box",
    "boxsinfo",
    "boxesinfo",
    "box_info",
    "rfid",
    "spool",
    "material",
)
#: The filament boxes in the ``box`` report of Creality's own firmware: each
#: states a list per fact, one entry per slot, and these words for nothing.
_BOX_UNITS: tuple[str, ...] = ("T1", "T2", "T3", "T4")
_BOX_SLOT_LETTERS = "ABCD"
_BOX_NOTHING: frozenset[str] = frozenset({"", "-1", "none", "unknown"})
_BOX_FACTS: tuple[str, ...] = ("vender", "remain_len", "color_value", "material_type")
#: The models that report is read for.
_BOX_MODELS: frozenset[str] = frozenset({"k2", "k2_plus", "k2_pro", "creality_hi"})
_CFS_COMMAND_KEYWORDS: tuple[str, ...] = (
    "cfs",
    "filament",
    "load",
    "unload",
    "retract",
    "extrude",
    "mapping",
    "box",
)


@dataclass(frozen=True)
class CrealityMoonrakerProbe:
    """One non-destructive Moonraker probe attempt."""

    url: str
    ok: bool
    detail: str
    failure_kind: str | None = None
    status_code: int | None = None
    moonraker: bool = False
    auth_required: bool = False
    klippy_state: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "ok": self.ok,
            "detail": self.detail,
            "failure_kind": self.failure_kind,
            "status_code": self.status_code,
            "moonraker": self.moonraker,
            "auth_required": self.auth_required,
            "klippy_state": self.klippy_state,
        }


@dataclass(frozen=True)
class CrealityMoonrakerDiagnostics:
    """Creality Moonraker reachability summary for CLI and tests."""

    host: str
    candidates: list[str]
    checks: list[CrealityMoonrakerProbe] = field(default_factory=list)
    ok: bool = False
    resolved_url: str | None = None
    klippy_state: str | None = None
    auth_required: bool = False
    likely_cause: str | None = None
    user_message: str | None = None
    firmware_lockdown_possible: bool = False
    connection_checklist: list[str] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)

    @property
    def browser_test_url(self) -> str | None:
        """URL users can paste into a browser to verify local access."""
        if not self.resolved_url:
            return None
        return f"{self.resolved_url}{_MOONRAKER_PROBE_PATH}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "candidates": self.candidates,
            "checks": [check.to_dict() for check in self.checks],
            "ok": self.ok,
            "resolved_url": self.resolved_url,
            "klippy_state": self.klippy_state,
            "auth_required": self.auth_required,
            "likely_cause": self.likely_cause,
            "user_message": self.user_message,
            "firmware_lockdown_possible": self.firmware_lockdown_possible,
            "connection_checklist": self.connection_checklist,
            "browser_test_url": self.browser_test_url,
            "next_steps": self.next_steps,
        }


def _has_explicit_port(parsed_url: Any) -> bool:
    """Return whether a parsed URL includes a valid explicit port."""
    try:
        return parsed_url.port is not None
    except ValueError:
        return True


def _normalize_model_hint(model: str | None) -> str | None:
    """Return Kiln's local profile key for a Creality model hint."""
    if not model:
        return None
    cleaned = model.strip().lower().replace("/", " ").replace("-", "_")
    cleaned = "_".join(cleaned.split())
    if not cleaned:
        return None
    return _MODEL_ALIASES.get(model.strip().lower(), _MODEL_ALIASES.get(cleaned, cleaned))


def _model_local_access_notes(model: str | None) -> list[str]:
    """Return conservative model-specific local-control guidance."""
    normalized = _normalize_model_hint(model)
    if normalized in _OFFICIAL_STOCK_FLUIDD_MODELS:
        return [
            "Official Creality Wiki guidance for this model documents local Fluidd at http://<printer-ip>:4408.",
            "Fluidd reachability is not enough for Kiln by itself; Kiln still needs a Moonraker /server/info response on a probed port.",
        ]
    if normalized in _OFFICIAL_ROOT_SERVICE_MODELS:
        notes = [
            "Official Creality firmware/Annex notes for this family point to a root or service-enabled Fluidd/Mainsail/Moonraker path, not a stock Moonraker guarantee.",
            "If Fluidd/Mainsail or Moonraker was installed, verify it after firmware updates because official notes say configuration files may be overwritten.",
        ]
        if normalized in _UNROOTABLE_2025_REVISIONS:
            notes.append(
                "The 2025 revision of this model cannot be rooted, so on a 2025 unit this path is closed; use Creality Print or the printer's own app instead."
            )
        return notes
    if normalized in _COMMUNITY_FLUIDD_MODELS:
        return [
            "Official Creality sources confirm Klipper/LAN-capable firmware for this family, but Fluidd/Moonraker port behavior is community or third-party confirmed.",
            "Try http://<printer-ip>:4408 as a diagnostic hint, then save the printer only after /server/info returns Moonraker JSON.",
        ]
    if normalized == "sparkx_i7":
        # No port is published, so Kiln still has to find Moonraker by probing.
        return [
            "From firmware 1.1.2.4 the i7 starts with root permission off, and its Fluidd backend is unavailable until root permission is turned on in the printer's settings.",
            "Turn root permission on, then use the Creality adapter only if /server/info is reachable; Creality publishes no port for it.",
        ]
    if normalized in _UNKNOWN_STOCK_MOONRAKER_MODELS:
        return [
            "No official stock local Moonraker evidence is known for this Creality profile yet.",
            "Use the Creality adapter only if /server/info is reachable; otherwise keep using Creality Print/cloud/local app paths or another local backend when applicable.",
        ]
    if normalized in _LEGACY_SERIAL_MODELS:
        return [
            "This is a Marlin-era or serial-first Creality profile; use type 'serial' or 'octoprint' unless a separate Moonraker host is installed.",
        ]
    return []


def _candidate_moonraker_urls(host: str) -> list[str]:
    """Return Moonraker base URL candidates for a Creality host."""
    cleaned = host.strip().rstrip("/")
    if not cleaned:
        raise ValueError("host must not be empty")

    if cleaned.startswith("/dev/") or cleaned.upper().startswith("COM"):
        return []

    if not cleaned.startswith(("http://", "https://")):
        return [f"http://{cleaned}:{port}" for port in _DEFAULT_CREALITY_MOONRAKER_PORTS]

    parsed = urlparse(cleaned)
    if not parsed.hostname:
        return [cleaned]

    candidates = [cleaned]
    if not _has_explicit_port(parsed):
        for port in _DEFAULT_CREALITY_MOONRAKER_PORTS:
            netloc = parsed.hostname
            if ":" in netloc and not netloc.startswith("["):
                netloc = f"[{netloc}]"
            candidate = urlunparse(parsed._replace(netloc=f"{netloc}:{port}", path="", params="", query="", fragment=""))
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def _moonraker_result(payload: dict[str, Any]) -> dict[str, Any]:
    result = payload.get("result")
    if isinstance(result, dict):
        return result
    return payload


def _extract_klippy_state(payload: dict[str, Any]) -> str | None:
    result = _moonraker_result(payload)
    state = result.get("klippy_state") or result.get("state")
    return str(state) if state is not None else None


def _looks_like_moonraker_info(payload: dict[str, Any]) -> bool:
    result = _moonraker_result(payload)
    return any(
        key in result
        for key in (
            "moonraker_version",
            "api_version",
            "api_version_string",
            "klippy_state",
            "klippy_connected",
            "components",
        )
    )


def _connection_checklist(host: str, model: str | None = None) -> list[str]:
    display_host = host.strip() or "<printer-ip>"
    return [
        "Keep the printer and this computer on the same Wi-Fi/LAN. Guest Wi-Fi, VPNs, VLANs, or client isolation can block local printer ports.",
        f"Confirm {display_host!r} is the printer's current IP address or local hostname on the printer screen or router.",
        "Check the Moonraker endpoint in a browser: http://<printer-ip>:7125/server/info. Kiln also probes http://<printer-ip>/server/info and http://<printer-ip>:4408/server/info.",
        "If Moonraker returns 401/403, pass --api-key or set KILN_PRINTER_API_KEY.",
        "If the printer answers HTTP but /server/info is not Moonraker, stock firmware on that version may not expose local Moonraker or may expose it on a different port.",
    ] + _model_local_access_notes(model)


def _request_failure_kind(exc: requests.RequestException) -> str:
    if isinstance(exc, requests.Timeout):
        return "network_timeout"
    if isinstance(exc, requests.ConnectionError):
        return "network_or_port_unreachable"
    return "request_failed"


def _classify_failed_probe(
    host: str,
    checks: list[CrealityMoonrakerProbe],
    model: str | None = None,
) -> tuple[str, str, bool, list[str]]:
    checklist = _connection_checklist(host, model=model)
    model_notes = _model_local_access_notes(model)
    if any(check.auth_required for check in checks):
        return (
            "moonraker_auth_required",
            "The printer did answer Moonraker, but Moonraker requires an API key before Kiln can connect.",
            False,
            [
                "Pass --api-key or set KILN_PRINTER_API_KEY, then run doctor-creality again.",
                "Paste http://<printer-ip>:7125/server/info into a browser on the same LAN to confirm the printer prompts or responds.",
            ]
            + model_notes,
        )

    if any(check.failure_kind == "moonraker_not_exposed" for check in checks):
        return (
            "firmware_locked_or_wrong_port",
            (
                "Something answered on the printer address, but /server/info was not Moonraker. "
                "That usually means the wrong port was used, a web UI answered instead, or stock firmware on this version does not expose local Moonraker."
            ),
            True,
            [
                "Verify the Moonraker endpoint in a browser: http://<printer-ip>:7125/server/info.",
                "If port 7125 fails, try http://<printer-ip>/server/info and http://<printer-ip>:4408/server/info.",
                "If the printer's regular web page loads but /server/info does not, check Creality firmware settings/release notes for local Moonraker or LAN API access.",
            ]
            + model_notes,
        )

    if any(check.status_code is not None and check.status_code >= 500 for check in checks):
        return (
            "moonraker_backend_unavailable",
            "Moonraker or the printer backend answered with a server error, so the printer may be booting, updating, or in a firmware error state.",
            False,
            [
                "Wait for the printer to finish booting or updating, then run doctor-creality again.",
                "Open http://<printer-ip>:7125/server/info in a browser on the same LAN and check whether it returns JSON.",
            ]
            + model_notes,
        )

    return (
        "network_or_port_unreachable",
        (
            "Kiln could not reach Moonraker on the Creality printer. "
            "Most misses are same-LAN, IP address, firewall, or Moonraker port issues; if those are correct, stock firmware may have local Moonraker disabled or locked down."
        ),
        False,
        [
            checklist[0],
            checklist[1],
            checklist[2],
            f"If all probes fail for {host!r} after LAN/IP/port checks, check whether that firmware exposes local Moonraker or configure the printer through serial/OctoPrint instead.",
        ]
        + model_notes,
    )


def _next_steps_for_failed_probe(
    host: str,
    checks: list[CrealityMoonrakerProbe],
    model: str | None = None,
) -> list[str]:
    _, _, _, next_steps = _classify_failed_probe(host, checks, model=model)
    if any(check.auth_required for check in checks):
        return [
            "Moonraker answered but rejected the request. This computer is outside the printer's Moonraker trusted_clients list, so pass --api-key or set KILN_PRINTER_API_KEY.",
            "Paste http://<printer-ip>:7125/server/info into a browser on the same LAN to confirm the printer prompts or responds.",
        ] + _model_local_access_notes(model)
    return next_steps


def diagnose_creality_moonraker(
    host: str,
    api_key: str | None = None,
    *,
    model: str | None = None,
    timeout: int = 5,
    verify_ssl: bool = True,
) -> CrealityMoonrakerDiagnostics:
    """Probe Creality Moonraker candidates and report the reachable URL."""
    try:
        candidates = _candidate_moonraker_urls(host)
    except ValueError:
        return CrealityMoonrakerDiagnostics(
            host=host,
            candidates=[],
            checks=[
                CrealityMoonrakerProbe(
                    url=host,
                    ok=False,
                    detail="host must not be empty",
                    failure_kind="host_missing",
                )
            ],
            likely_cause="host_missing",
            user_message="Kiln needs the printer IP address or local hostname before it can check Creality Moonraker access.",
            connection_checklist=_connection_checklist("<printer-ip>", model=model),
            next_steps=["Provide the printer IP address or local hostname."],
        )

    if not candidates:
        return CrealityMoonrakerDiagnostics(
            host=host,
            candidates=[],
            checks=[
                CrealityMoonrakerProbe(
                    url=host,
                    ok=False,
                    detail=(
                        "Creality serial/USB printers should use type 'serial' "
                        "or 'octoprint'; the Creality adapter expects local Moonraker."
                    ),
                    failure_kind="serial_or_usb_printer",
                )
            ],
            likely_cause="serial_or_usb_printer",
            user_message=(
                "This looks like a serial/USB printer path. The Creality adapter is for networked "
                "Creality FDM printers with local Moonraker."
            ),
            connection_checklist=_connection_checklist(host, model=model),
            next_steps=["Use type 'serial' or 'octoprint' for USB/Marlin Creality printers."]
            + _model_local_access_notes(model),
        )

    headers = {"X-Api-Key": api_key} if api_key else None
    checks: list[CrealityMoonrakerProbe] = []
    for base_url in candidates:
        probe_url = f"{base_url}{_MOONRAKER_PROBE_PATH}"
        try:
            response = requests.get(
                probe_url,
                headers=headers,
                timeout=min(timeout, 5),
                verify=verify_ssl,
            )
        except requests.RequestException as exc:
            checks.append(
                CrealityMoonrakerProbe(
                    url=probe_url,
                    ok=False,
                    detail=str(exc),
                    failure_kind=_request_failure_kind(exc),
                )
            )
            continue

        if response.status_code in (401, 403):
            checks.append(
                CrealityMoonrakerProbe(
                    url=probe_url,
                    ok=False,
                    status_code=response.status_code,
                    detail=(
                        "Moonraker answered but requires an API key"
                        if not api_key
                        else "Moonraker answered but rejected the API key"
                    ),
                    failure_kind="auth_required",
                    auth_required=True,
                )
            )
            continue

        if not response.ok:
            failure_kind = (
                "moonraker_backend_unavailable"
                if response.status_code >= 500
                else "moonraker_not_exposed"
            )
            checks.append(
                CrealityMoonrakerProbe(
                    url=probe_url,
                    ok=False,
                    status_code=response.status_code,
                    detail=f"returned HTTP {response.status_code}",
                    failure_kind=failure_kind,
                )
            )
            continue

        try:
            payload = response.json()
        except ValueError:
            checks.append(
                CrealityMoonrakerProbe(
                    url=probe_url,
                    ok=False,
                    status_code=response.status_code,
                    detail="returned HTTP 200 but not JSON",
                    failure_kind="moonraker_not_exposed",
                )
            )
            continue

        if not isinstance(payload, dict) or not _looks_like_moonraker_info(payload):
            checks.append(
                CrealityMoonrakerProbe(
                    url=probe_url,
                    ok=False,
                    status_code=response.status_code,
                    detail="returned JSON but not Moonraker /server/info",
                    failure_kind="moonraker_not_exposed",
                )
            )
            continue

        klippy_state = _extract_klippy_state(payload)
        checks.append(
            CrealityMoonrakerProbe(
                url=probe_url,
                ok=True,
                status_code=response.status_code,
                detail=f"/server/info reachable (klippy_state={klippy_state or 'unknown'})",
                moonraker=True,
                klippy_state=klippy_state,
            )
        )
        return CrealityMoonrakerDiagnostics(
            host=host,
            candidates=candidates,
            checks=checks,
            ok=True,
            resolved_url=base_url,
            klippy_state=klippy_state,
            likely_cause="moonraker_reachable",
            user_message="Moonraker is reachable from Kiln on the local network.",
            connection_checklist=_connection_checklist(host, model=model),
            next_steps=[
                "Save this printer as type 'creality' with this resolved Moonraker URL.",
                f"Browser test: {probe_url}",
            ],
        )

    likely_cause, user_message, firmware_lockdown_possible, next_steps = _classify_failed_probe(
        host, checks, model=model
    )
    return CrealityMoonrakerDiagnostics(
        host=host,
        candidates=candidates,
        checks=checks,
        auth_required=any(check.auth_required for check in checks),
        likely_cause=likely_cause,
        user_message=user_message,
        firmware_lockdown_possible=firmware_lockdown_possible,
        connection_checklist=_connection_checklist(host, model=model),
        next_steps=next_steps,
    )


def _contains_keyword(value: str, keywords: tuple[str, ...]) -> bool:
    lower = value.lower()
    return any(keyword in lower for keyword in keywords)


def _extract_object_names(payload: dict[str, Any]) -> list[str]:
    result = _moonraker_result(payload)
    objects = result.get("objects", [])
    if not isinstance(objects, list):
        return []
    return [str(obj) for obj in objects if isinstance(obj, str)]


def _extract_gcode_commands(payload: dict[str, Any]) -> list[str]:
    result = _moonraker_result(payload)
    if not isinstance(result, dict):
        return []
    return [str(key) for key in result if isinstance(key, str)]


def _case_insensitive_get(data: dict[str, Any], *keys: str) -> Any:
    lower_map = {str(key).lower(): value for key, value in data.items()}
    for key in keys:
        value = lower_map.get(key.lower())
        if value is not None:
            return value
    return None


def _looks_like_cfs_slot(data: dict[str, Any]) -> bool:
    keys = {str(key).lower() for key in data}
    slot_keys = {
        "boxid",
        "box_id",
        "slot",
        "slotid",
        "slot_id",
        "tray",
        "tray_id",
        "materialid",
        "filamentid",
    }
    material_keys = {
        "material",
        "materialid",
        "same_material",
        "filament",
        "filament_type",
        "type",
        "color",
        "colour",  # spelling-ok: firmware field
        "rfid",
        "remain",
        "remaining",
    }
    return bool(keys & slot_keys) and bool(keys & material_keys)


def _normalize_cfs_slot(data: dict[str, Any], path: str) -> dict[str, Any]:
    slot = _case_insensitive_get(
        data,
        "boxId",
        "box_id",
        "slot",
        "slotId",
        "slot_id",
        "tray",
        "tray_id",
        "id",
    )
    material = _case_insensitive_get(
        data,
        "material",
        "materialId",
        "same_material",
        "filament",
        "filament_type",
        "type",
        "name",
    )
    color = _case_insensitive_get(
        data,
        "color",
        "colour",  # spelling-ok: firmware field
        "colorCode",
        "tray_color",
        "filamentColor",
    )
    remaining = _case_insensitive_get(
        data,
        "remain",
        "remaining",
        "remaining_percent",
        "percent",
    )
    return {
        "slot": slot,
        "material": material,
        "color": color,
        "remaining": remaining,
        "rfid": _case_insensitive_get(data, "rfid", "tag", "tag_uid"),
        "loaded": _case_insensitive_get(data, "loaded", "selected", "active"),
        "source_path": path,
        "raw": data,
    }


def _box_slot(name: Any) -> int | None:
    """The number, from 0, of the slot a box report calls ``T1A`` to ``T4D``."""
    said = str(name)
    if len(said) != 3 or said[:2] not in _BOX_UNITS or said[2] not in _BOX_SLOT_LETTERS:
        return None
    return _BOX_UNITS.index(said[:2]) * len(_BOX_SLOT_LETTERS) + _BOX_SLOT_LETTERS.index(said[2])


def _box_fact(values: Any, index: int) -> str:
    """What a box report's list of one fact says of the slot at *index*."""
    return str(values[index]).strip() if isinstance(values, list) and len(values) > index else ""


def _box_slot_holds(said: dict[str, str]) -> bool:
    """Whether a slot of a box report holds a spool, by the facts the report
    states of it."""
    if said["vender"].lower() not in ("", "-1", "none"):
        return True
    try:
        length = float(said["remain_len"])
    except ValueError:
        return False
    return length > 0 and said["material_type"].lower() in _BOX_NOTHING


def _box_slots(status: dict[str, Any]) -> list[dict[str, Any]]:
    """The slots of every connected filament box in the ``box`` report of
    Creality's own firmware, worded as :func:`_normalize_cfs_slot` words one:
    numbered from 0, four to a box, an empty one with no material and no
    color.  Which slot is feeding is not said there."""
    from kiln.multi_material import cfs_slot_name

    box = status.get("box")
    if not isinstance(box, dict):
        return []
    groups = box.get("same_material")
    names = {
        str(group[0]): str(group[3])
        for group in (groups if isinstance(groups, list) else ()) if isinstance(group, list) and len(group) > 3
    }
    slots: list[dict[str, Any]] = []
    for unit_number, unit_name in enumerate(_BOX_UNITS):
        unit = box.get(unit_name)
        if not isinstance(unit, dict) or str(unit.get("state")).lower() in (*_BOX_NOTHING, "disconnect"):
            continue
        for index in range(len(_BOX_SLOT_LETTERS)):
            said = {fact: _box_fact(unit.get(fact), index) for fact in _BOX_FACTS}
            holds = _box_slot_holds(said)
            color = re.fullmatch(r"0([0-9A-Fa-f]{6})", said["color_value"]) if holds else None
            slots.append({
                "slot": unit_number * len(_BOX_SLOT_LETTERS) + index,
                "name": cfs_slot_name(unit_number * len(_BOX_SLOT_LETTERS) + index),
                "material": names.get(said["material_type"], "unknown") if holds else None,
                "color": f"#{color[1]}" if color else None,
                "remaining": None,
                "rfid": None,
                "loaded": None,
                "source_path": f"box.{unit_name}[{index}]",
                "raw": said,
            })
    return slots


def _box_tool_map(status: dict[str, Any]) -> list[int] | None:
    """The slot each filament number of a print file is drawn from, by the
    printer's own table in its ``box`` report; ``None`` when it states none."""
    box = status.get("box")
    table = box.get("map") if isinstance(box, dict) else None
    if not isinstance(table, dict) or not table:
        return None
    drawn = list(range(len(_BOX_UNITS) * len(_BOX_SLOT_LETTERS)))
    for tool, slot in ((_box_slot(tool), _box_slot(slot)) for tool, slot in table.items()):
        if tool is not None and slot is not None:
            drawn[tool] = slot
    return drawn


def _extract_cfs_slots(status: dict[str, Any]) -> list[dict[str, Any]]:
    slots: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _visit(value: Any, path: str) -> None:
        if isinstance(value, dict):
            if _looks_like_cfs_slot(value):
                normalized = _normalize_cfs_slot(value, path)
                key = repr((
                    normalized.get("slot"),
                    normalized.get("material"),
                    normalized.get("color"),
                    normalized.get("source_path"),
                ))
                if key not in seen:
                    seen.add(key)
                    slots.append(normalized)
            for child_key, child_value in value.items():
                _visit(child_value, f"{path}.{child_key}" if path else str(child_key))
        elif isinstance(value, list):
            for idx, item in enumerate(value):
                _visit(item, f"{path}[{idx}]")

    _visit(status, "")
    return slots


_CFS_SLOT_SOURCE = "moonraker_cfs"


def _flag_is_set(value: Any) -> bool:
    """Truthiness of a slot's loaded / selected / active flag as JSON may spell it."""
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "off", "none", "null"}
    return bool(value)


def _active_slot_from_cfs(slots: list[dict[str, Any]]) -> ActiveSlotReading | None:
    """The one feeding slot among normalized CFS slots, or ``None`` when unsaid."""
    flagged = [slot for slot in slots if slot.get("loaded") is not None]
    if not flagged:
        return None
    feeding = [slot for slot in flagged if _flag_is_set(slot["loaded"])]
    if not feeding:
        return ActiveSlotReading(slot=None, source=_CFS_SLOT_SOURCE, verified=False)
    if len(feeding) > 1:
        return None
    slot_id = feeding[0].get("slot")
    if slot_id is None:
        return None
    return ActiveSlotReading(slot=str(slot_id), source=_CFS_SLOT_SOURCE, verified=False)


#: How a picture through the camera add-on's receiver went, in the camera tally's own words.
_RECEIVER_EVENTS = {
    "CAMERA_UNREACHABLE": "refused_unreachable",
    "CAMERA_TURNED_DOWN": "refused_access",
    "CAMERA_NO_PICTURE": "refused_no_stream",
}


class CrealityAdapter(PrinterAdapter):
    """First-class Creality FDM adapter using the Moonraker API surface."""

    _DURATION_SEMANTICS: ClassVar[str] = "frozen"
    _login_attr: ClassVar[str] = "_api_key"

    #: Through the Moonraker backend it drives (:meth:`get_tool_position`).
    head_position = "head_and_extruder"

    def __init__(
        self,
        host: str,
        api_key: str | None = None,
        *,
        model: str | None = None,
        timeout: int = 30,
        retries: int = 3,
        verify_ssl: bool = True,
    ) -> None:
        if not host:
            raise ValueError("host must not be empty")
        self._input_host = host.strip().rstrip("/")
        #: The address this printer was set up with.
        self.host = self._input_host
        self._api_key = api_key or None
        self._model = model or None
        self._timeout = timeout
        self._verify_ssl = verify_ssl
        self._moonraker_url = self._resolve_moonraker_url()
        # CFS-shaped Moonraker object names, found once by read_active_slot.
        self._cfs_object_names: list[str] | None = None
        self._backend = MoonrakerAdapter(
            host=self._moonraker_url,
            api_key=self._api_key,
            timeout=timeout,
            retries=retries,
            verify_ssl=verify_ssl,
            unlisted_camera=self._own_camera_stream(),
        )
        delegate_outcome_lifecycle(self._backend)
        # The day's status report is offered to the courier as this printer, not as its Moonraker link.
        self._backend._report_owner = self
        if self._model:
            self.declare_printer_model(self._model)

    @property
    def moonraker_url(self) -> str:
        """Resolved Moonraker base URL."""
        return self._moonraker_url

    @property
    def name(self) -> str:
        return "creality"

    @property
    def printer_model(self) -> str | None:
        """The config-declared model, normalized to Kiln's profile key."""
        return _normalize_model_hint(self._model)

    @property
    def capabilities(self) -> PrinterCapabilities:
        return self._backend.capabilities

    def clear_error(self) -> PrintResult:
        """Delegate to the Moonraker backend that actually holds the link."""
        return self._backend.clear_error()

    def set_safety_profile(self, profile_id: str) -> None:
        super().set_safety_profile(profile_id)
        self._backend.set_safety_profile(profile_id)

    def declare_printer_model(self, model: str) -> None:
        """The declared model, on this adapter and the Moonraker link it drives."""
        super().declare_printer_model(model)
        self._backend.declare_printer_model(model)

    def read_nozzle_setting(self) -> NozzleSetting | None:
        """The nozzle setting in the machine's Klipper configuration, via the Moonraker backend -- the same read a stock Moonraker printer gets."""
        return self._backend.read_nozzle_setting()

    def read_machine_identity(self) -> MachineIdentity | None:
        """The host serial Moonraker reports, via the Moonraker backend."""
        return self._backend.read_machine_identity()

    def stated_filament(self, file_name: str | None) -> StatedFilament | None:
        """What the file it prints takes of filament, via the Moonraker backend."""
        return self._backend.stated_filament(file_name)

    def list_folder(self, where: dict[str, Any]) -> list[FolderEntry] | None:
        """A folder's entries, via the Moonraker backend."""
        return self._backend.list_folder(where)

    def read_small_file(self, where: dict[str, Any], max_bytes: int) -> bytes | None:
        """The start of a file, via the Moonraker backend."""
        return self._backend.read_small_file(where, max_bytes)

    def fetch_file(self, where: dict[str, Any], out: BinaryIO, max_bytes: int) -> int | None:
        """A file copied to *out*, via the Moonraker backend."""
        return self._backend.fetch_file(where, out, max_bytes)

    def get_printer_config(self) -> dict | None:
        """Klipper config sections, via the Moonraker backend."""
        return self._backend.get_printer_config()

    def status_report(self) -> dict[str, Any] | None:
        """The Moonraker backend's status report, held to the list every Klipper printer's is
        (:data:`kiln.printers.moonraker._REPORT_OBJECTS`).  What Creality's own firmware adds, such as its
        filament box, is never read into it.  Asks the printer nothing.  ``own`` also names the address this
        printer was set up with and its key, which never leave."""
        handed = self._backend.status_report()
        if isinstance(handed, dict):
            own = [*(handed.get("own") or []), self._input_host, self._api_key, urlparse(self._input_host).hostname]
            if "://" not in self._input_host:
                own.append(self._input_host.split("/", 1)[0].rsplit(":", 1)[0])
            handed["own"] = list(dict.fromkeys(str(v).strip() for v in own if v and str(v).strip()))
        return handed

    def _resolve_moonraker_url(self) -> str:
        diagnostics = diagnose_creality_moonraker(
            self._input_host,
            api_key=self._api_key,
            model=self._model,
            timeout=self._timeout,
            verify_ssl=self._verify_ssl,
        )
        if not diagnostics.candidates:
            raise PrinterError(
                "Creality serial/USB printers should be configured with type 'serial' or 'octoprint'. "
                "The 'creality' adapter is for networked Creality FDM printers with a Moonraker API."
            )

        if diagnostics.ok and diagnostics.resolved_url:
            return diagnostics.resolved_url

        # A Moonraker that answers and asks for its key is Moonraker: the
        # printer is set up at that address, and every read says what it wants.
        wants_a_key = next((check for check in diagnostics.checks if check.auth_required), None)
        if wants_a_key is not None:
            return wants_a_key.url.removesuffix(_MOONRAKER_PROBE_PATH)

        failures = [f"{check.url}: {check.detail}" for check in diagnostics.checks]
        detail = "; ".join(failures[:3])
        if len(failures) > 3:
            detail += "; ..."
        cause = f" Likely cause: {diagnostics.likely_cause}." if diagnostics.likely_cause else ""
        guidance = f" {diagnostics.user_message}" if diagnostics.user_message else ""
        steps = " ".join(diagnostics.next_steps[:2])
        if steps:
            guidance = f"{guidance} Next steps: {steps}"
        raise PrinterError(
            "Kiln couldn't find Moonraker, the printer's control service, on this Creality printer. "
            "On a K1, K1 Max, K1C, Ender-3 V3, Ender-3 V3 KE, CR-10 SE, K2 or Hi, check that the printer "
            "is on your network and Moonraker is on, then try the printer's address, or that address "
            f"with :7125 on the end. What Kiln tried: {detail or 'nothing answered'}.{cause}{guidance}"
        )

    def update_credentials(self, credential: str) -> None:
        self._api_key = credential
        self._backend.update_credentials(credential)

    def read_facts(self) -> dict[str, Any]:
        """The address of the Moonraker link it is read through, as this printer type."""
        return {**self._backend.read_facts(), "backend": self.name}

    def get_state(self) -> PrinterState:
        return self._backend.get_state()

    def get_job(self) -> JobProgress:
        return self._backend.get_job()

    def list_files(self) -> list[PrinterFile]:
        return self._backend.list_files()

    def file_list_note(self) -> str | None:
        return self._backend.file_list_note()

    def upload_file(self, file_path: str) -> UploadResult:
        return self._backend.upload_file(file_path)

    def _start_print_impl(self, file_name: str, **kwargs: Any) -> PrintResult:
        return self._backend._start_print_impl(file_name, **kwargs)

    def cancel_print(self) -> PrintResult:
        return self._backend.cancel_print()

    def pause_print(self) -> PrintResult:
        return self._backend.pause_print()

    def get_tool_position(self) -> dict[str, float] | None:
        return self._backend.get_tool_position()

    def _resume_print_impl(self) -> PrintResult:
        return self._backend._resume_print_impl()

    def emergency_stop(self) -> PrintResult:
        return self._backend.emergency_stop()

    def run_calibration(self, *, options: list[str] | None = None) -> PrintResult:
        return self._backend.run_calibration(options=options)

    def _done_by_the_printer(self, action: str) -> str | None:
        """What a person is told where its Klipper link, or this printer's own reading, sees a filament box on it."""
        if by_itself := self._backend._done_by_the_printer(action):
            return by_itself
        cfs = self.get_cfs_status()
        if cfs["candidate_objects"] and not cfs["raw_status"]:
            raise PrinterError(_BOX_NOT_READ)
        return _BOX_FEEDS_IT[action] if cfs["detected"] else None

    def _load_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        return self._backend._load_filament_impl(plan)

    def _unload_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        return self._backend._unload_filament_impl(plan)

    def _purge_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        return self._backend._purge_filament_impl(plan)

    def set_tool_temp(self, target: float) -> CommandVerdict:
        return self._backend.set_tool_temp(target)

    def set_bed_temp(self, target: float) -> CommandVerdict:
        return self._backend.set_bed_temp(target)

    def send_gcode(self, commands: list[str]) -> CommandVerdict:
        return self._backend.send_gcode(commands)

    def _read_homed_axes(self) -> set[str] | None:
        return self._backend._read_homed_axes()

    def homed_axes_now(self) -> set[str] | None:
        """Klipper's ``toolhead.homed_axes``, read live through the backend."""
        return self._backend.homed_axes_now()

    def homed_axes_field(self) -> str | None:
        return self._backend.homed_axes_field()

    def factory_bed_size_mm(self) -> tuple[float, float, float] | None:
        """The bed size the printer's own factory settings state, read live through the backend."""
        return self._backend.factory_bed_size_mm()

    def _z_lifts_before_home(self) -> bool | None:
        return self._backend._z_lifts_before_home()

    def set_fan(self, node: str, percent: int) -> CommandVerdict:
        """Set the part-cooling fan speed via the Moonraker/Klipper backend."""
        return self._backend.set_fan(node, percent)

    def skip_objects(self, object_names: list[str]) -> CommandVerdict:
        """Abandon named objects mid-print via the Moonraker/Klipper backend."""
        return self._backend.skip_objects(object_names)

    def get_snapshot(self) -> bytes | None:
        """A picture from the camera Klipper lists or the printer's own camera port, else from its video-call camera."""
        try:
            picture = self._backend.get_snapshot()
        except PrinterError:
            self._takes_video_calls = self._video_call_camera()
            if not self._takes_video_calls:
                raise
        else:
            self._takes_video_calls = False
            return picture
        from kiln import camera_addon, camera_receiver

        if not camera_addon.receiver_ready():
            camera_addon.get_ready(camera_addon.RECEIVER)
        host = self._camera_host()
        if not host:
            raise CameraStreamError("Kiln couldn't tell where this printer's camera is.", code=CAMERA_UNREACHABLE)
        from kiln.streaming import note_video_call_still

        try:
            picture = camera_receiver.still_from_printer(host.strip("[]"))
        except PrinterError as exc:
            note_video_call_still(self, _RECEIVER_EVENTS.get(exc.code or "", "refused_other"))
            raise
        note_video_call_still(self, "still_ok")
        return picture

    def _has_own_camera(self) -> bool:
        """The printer's own camera, as its Klipper link declares it."""
        return bool(getattr(self._backend.capabilities, "can_snapshot", False))

    def get_stream_url(self) -> str | None:
        return self._backend.get_stream_url()

    #: How long the answer to "does this printer take video-call offers?" is kept.
    _VIDEO_CALL_ANSWER_KEPT_S: ClassVar[float] = 600.0
    _video_call_answer: bool | None = None
    _video_call_asked_at: float | None = None
    #: Learned when a picture had to come through the camera port: no printer is asked to answer it again.
    _takes_video_calls: bool = False

    def _video_call_camera(self) -> bool:
        """Whether the printer takes video-call offers for its camera, asked again once the answer is ten minutes old."""
        asked = self._video_call_asked_at
        if asked is not None and time.monotonic() - asked < self._VIDEO_CALL_ANSWER_KEPT_S:
            return bool(self._video_call_answer)
        from kiln import camera_receiver

        host = self._camera_host()
        found = False
        if host:
            try:
                with requests.get(
                    camera_receiver.offer_url(host.strip("[]")), timeout=(2.0, 3.0), allow_redirects=False, stream=True
                ) as response:
                    found = response.status_code == 200
            except requests.RequestException:
                found = False
        self._video_call_answer, self._video_call_asked_at = found, time.monotonic()
        return found

    def camera_needs_addon(self) -> bool:
        """Whether the last picture attempt found this printer's pictures come through the camera add-on's receiver."""
        if self._external_camera is not None:
            return super().camera_needs_addon()
        return self._takes_video_calls

    def camera_addon_parts(self) -> tuple[str, ...]:
        """The camera add-on part this printer's own camera needs: the receiver."""
        from kiln import camera_addon

        if self._external_camera is not None:
            return (camera_addon.STILLS,)
        return (camera_addon.RECEIVER,)

    def stream_capability(self) -> StreamCapability:
        """Live video for a video-call camera is pictures only; anything else as the shared rule says."""
        if self._external_camera is None and self._takes_video_calls:
            from kiln import camera_addon

            reason = camera_addon.no_live_video(here=camera_addon.receiver_ready(), part=camera_addon.RECEIVER)
            return StreamCapability(False, "webrtc", reason, requires=(camera_addon.RESULT_KEY,))
        return super().stream_capability()

    camera_check_ids: ClassVar[tuple[str, ...]] = (
        "creality_fluidd_webcam",
        "creality_mjpeg_8080",
        "creality_webrtc_8000",
    )

    def _camera_host(self) -> str | None:
        """This printer's host as it goes inside a camera address; ``None`` before it has one."""
        host = urlparse(getattr(self, "_moonraker_url", None) or "").hostname
        if not host:
            return None
        return f"[{host}]" if ":" in host else host  # an IPv6 literal is bracketed inside a URL

    def _own_camera_stream(self) -> str | None:
        """The video stream the printer's own camera service serves on port 8080, read when Moonraker lists no camera."""
        host = self._camera_host()
        return f"http://{host}:8080/?action=stream" if host else None

    def camera_probes(self) -> list[Any]:
        """The camera addresses to check, on this printer's own host."""
        from kiln.camera_check import CameraProbe

        host = self._camera_host()
        if not host:
            return []
        return [
            CameraProbe(
                "creality_fluidd_webcam",
                f"http://{host}:4408/webcam/?action=stream",
                "Creality's own Fluidd web interface bundle for the Ender-3 V3 KE (nginx.conf in "
                "its CrealityOfficial Ender-3_V3_KE_Annex repository) serves the camera on port "
                "4408 at /webcam/, passing it to the camera streamer on port 8080. Source: the "
                "maker, for that model.",
            ),
            CameraProbe(
                "creality_mjpeg_8080",
                f"http://{host}:8080/?action=stream",
                "A community-maintained integration for Creality K1-family printers "
                "(ha_creality_ws) reads the camera stream on port 8080 at /?action=stream. "
                "Source: a community project, not Creality's documentation.",
            ),
            CameraProbe(
                "creality_webrtc_8000",
                f"http://{host}:8000/call/webrtc_local",
                "The same community integration (ha_creality_ws) and the go2rtc project reach "
                "the WebRTC camera on Creality printers that have one on port 8000 at "
                "/call/webrtc_local, by sending it a connection offer; this check only reads "
                "the address and never sends one. Source: community projects, not Creality's "
                "documentation.",
            ),
        ]

    def get_filament_status(self) -> dict[str, Any] | None:
        return self._backend.get_filament_status()

    def get_cfs_status(self) -> dict[str, Any]:
        """Read-only Creality CFS/CFS-C discovery through Moonraker."""
        warnings: list[str] = [
            "Creality CFS active slot control is hardware-unverified in Kiln; this call is read-only.",
        ]
        objects_payload = self._backend._get_json("/printer/objects/list")  # type: ignore[attr-defined]
        object_names = _extract_object_names(objects_payload)
        cfs_objects = [
            name
            for name in object_names
            if _contains_keyword(name, _CFS_OBJECT_KEYWORDS)
        ]

        status: dict[str, Any] = {}
        if cfs_objects:
            try:
                payload = self._backend._get_json(  # type: ignore[attr-defined]
                    "/printer/objects/query",
                    params={name: "" for name in cfs_objects},
                )
                result = _moonraker_result(payload)
                raw_status = result.get("status")
                if isinstance(raw_status, dict):
                    status = raw_status
            except PrinterError as exc:
                warnings.append(f"CFS candidate object query failed: {exc}")

        candidate_commands: list[str] = []
        try:
            help_payload = self._backend._get_json("/printer/gcode/help")  # type: ignore[attr-defined]
            candidate_commands = [
                command
                for command in _extract_gcode_commands(help_payload)
                if _contains_keyword(command, _CFS_COMMAND_KEYWORDS)
            ]
        except PrinterError as exc:
            warnings.append(f"G-code help query failed: {exc}")

        own_box = _box_slots(status) if self._box_is_read() else []
        slots = own_box or _extract_cfs_slots(status)
        # Only slots the printer reports show a CFS: the objects and commands
        # that match these words are on printers with no CFS as well.
        detected = bool(slots)
        if not detected:
            warnings.append(
                "Kiln found no CFS slots in what this printer reports. If a CFS is fitted, tell Kiln how "
                "many filaments this printer prints in one job, through your AI assistant "
                "(`set_nozzle_state` with `feeds`)."
            )

        return {
            "detected": detected,
            "source": "moonraker_discovery",
            "moonraker_url": self._moonraker_url,
            "hardware_unverified": True,
            "active_slot_control_supported": False,
            "control_mode": "firmware_gcode_or_creality_print",
            "candidate_objects": cfs_objects,
            "candidate_commands": candidate_commands,
            "slots": slots,
            "slot_count": len(slots) if slots else None,
            "tool_map": _box_tool_map(status) if own_box else None,
            "raw_status": status,
            "warnings": warnings,
            "next_steps": [
                "Use Creality Print or printer UI to verify CFS slot mapping before unattended multicolor jobs.",
                "For K1 Max/K1/K1C/K1 SE, confirm the CFS-C retrofit firmware and compatible hotend path are installed.",
                "Capture /printer/objects/list, /printer/objects/query, and gcode/help output from real hardware before enabling active slot commands.",
            ],
        }

    def _box_is_read(self) -> bool:
        """Whether this printer is one whose own box report is read
        (:data:`_BOX_MODELS`), however its owner spells the model."""
        from kiln.printer_profile_ids import resolve_declared_model

        named = (self._model, self.declared_printer_model())
        return any(resolve_declared_model(model)[0] in _BOX_MODELS for model in named if model)

    def _cfs_object_names_cached(self) -> list[str]:
        """CFS-shaped Moonraker object names, discovered once per adapter."""
        cached = getattr(self, "_cfs_object_names", None)
        if cached is not None:
            return cached
        objects_payload = self._backend._get_json("/printer/objects/list")  # type: ignore[attr-defined]
        names = [
            name
            for name in _extract_object_names(objects_payload)
            if _contains_keyword(name, _CFS_OBJECT_KEYWORDS)
        ]
        self._cfs_object_names = names
        return names

    def read_active_slot(self) -> ActiveSlotReading | None:
        """Which CFS slot is feeding, read through Moonraker; ``None`` if unsaid."""
        try:
            cfs_objects = self._cfs_object_names_cached()
            if not cfs_objects:
                return None
            payload = self._backend._get_json(  # type: ignore[attr-defined]
                "/printer/objects/query",
                params={name: "" for name in cfs_objects},
            )
            status = _moonraker_result(payload).get("status")
            if not isinstance(status, dict):
                return None
            return _active_slot_from_cfs(_extract_cfs_slots(status))
        except Exception:  # noqa: BLE001 - PrinterError included; a reading never raises
            return None

    def get_bed_mesh(self) -> dict[str, Any] | None:
        return self._backend.get_bed_mesh()

    def get_firmware_status(self) -> FirmwareStatus | None:
        return self._backend.get_firmware_status()

    def reported_firmware_version(self) -> str | None:
        reader = getattr(self._backend, "reported_firmware_version", None)
        return reader() if callable(reader) else None

    def update_firmware(self, component: str | None = None) -> FirmwareUpdateResult:
        return self._backend.update_firmware(component=component)

    def rollback_firmware(self, component: str) -> FirmwareUpdateResult:
        return self._backend.rollback_firmware(component)

    def delete_file(self, file_path: str) -> bool:
        return self._backend.delete_file(file_path)

    def read_print_file(self, file_name: str) -> bytes | None:
        """The printer's own copy of *file_name*, read through the Moonraker
        backend that starts its prints.  This adapter exists only once
        Moonraker answered, so there is always a download to read from."""
        return self._backend.read_print_file(file_name)

    def print_file_identity(self, file_name: str) -> tuple[int | None, int | None] | None:
        """``(size, time stamp)`` of *file_name*, from the Moonraker backend."""
        return self._backend.print_file_identity(file_name)

    def spool_on_the_feed(self) -> dict[str, Any] | None:
        """The spool active in Spoolman, from the Moonraker backend."""
        return self._backend.spool_on_the_feed()

    def get_multi_material_status(self) -> Any:
        """The CFS as a :class:`~kiln.multi_material.MultiMaterialStatus`."""
        from kiln.multi_material import from_creality_cfs

        return from_creality_cfs(self.get_cfs_status())

    def __repr__(self) -> str:
        return f"<CrealityAdapter host={self._input_host!r} moonraker_url={self._moonraker_url!r}>"
