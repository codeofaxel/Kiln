"""Klipper/Moonraker adapter for the Kiln printer abstraction layer."""

from __future__ import annotations

import contextlib
import inspect
import json as _json
import logging
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any, BinaryIO, ClassVar
from urllib.parse import quote, urljoin, urlparse, urlsplit

import requests
from requests.exceptions import ConnectionError as ReqConnectionError
from requests.exceptions import ConnectTimeout, RequestException, Timeout

from kiln import plain_words as _plain_words
from kiln.photo_privacy import picture_kind
from kiln.printers import read_back as _read_back
from kiln.printers.base import (
    CAMERA_REFUSED,
    CAMERA_UNREACHABLE,
    CAUSE_SILENT,
    DEFAULT_LOAD_LENGTH_MM,
    DEFAULT_PURGE_LENGTH_MM,
    DEFAULT_UNLOAD_LENGTH_MM,
    NO_WEBCAM,
    ActiveSlotReading,
    CameraStreamError,
    FilamentHandlingUnsupported,
    FilamentOpPlan,
    FilamentOpResult,
    FirmwareComponent,
    FirmwareStatus,
    FirmwareUpdateResult,
    FolderEntry,
    JobProgress,
    JobResult,
    MachineIdentity,
    NozzleSetting,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterFile,
    PrinterState,
    PrinterStatus,
    PrintResult,
    StatedFilament,
    UploadResult,
    answered_with,
    camera_request,
    emergency_stop_words,
    error_words,
    halted_state,
    head_of,
    may_send_again,
    not_sent_again,
    nothing_behind_state,
    over_cap,
    picture_from_answer,
    redact_url_credentials,
    refuse_on_a_print,
    reported_bytes,
    settle_unanswered,
    where_parts,
    write_capped,
)
from kiln.printers.camera_places import from_here, in_an_address, names_a_machine
from kiln.printers.command_verdict import CommandVerdict
from kiln.quoted_text import fence
from kiln.spool_said import from_spoolman

try:
    import websocket as _ws_mod  # websocket-client

    _WS_AVAILABLE = True
except ImportError:  # pragma: no cover
    _ws_mod = None  # type: ignore[assignment]
    _WS_AVAILABLE = False

logger = logging.getLogger(__name__)

# HTTP status codes eligible for automatic retry.
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({502, 503, 504})
#: Lines that leave the printer the same when sent twice: absolute setpoints and messages.
_HARMLESS_TWICE = re.compile(r"(M104|M109|M140|M190|M106|M220|M221) S\d+(\.\d+)?|M107|M117( .*)?|M118( .*)?|; .*")
#: How much of Moonraker's record of received G-code Kiln reads (Moonraker keeps 1000 rows by default).
_STORE_ROWS = 1000

_STATE_MAP: dict[str, PrinterStatus] = {
    "ready": PrinterStatus.IDLE,
    "printing": PrinterStatus.PRINTING,
    "paused": PrinterStatus.PAUSED,
    "error": PrinterStatus.ERROR,
    "shutdown": PrinterStatus.ERROR,
    "startup": PrinterStatus.BUSY,
    "standby": PrinterStatus.IDLE,
    "complete": PrinterStatus.IDLE,
    "cancelled": PrinterStatus.IDLE,
}

# How the last job ENDED, for the ``print_stats.state`` values that say so
_JOB_RESULT_MAP: dict[str, JobResult] = {
    "complete": JobResult.COMPLETED,
    "cancelled": JobResult.CANCELLED,
}


#: Moonraker answered, and the program it passes everything to is not running.
_KLIPPER_NOT_RUNNING = (
    "Klipper, the program that runs the printer, isn't running, so the printer can't print. Restart the printer, or "
    "restart Klipper from the printer's own web page."
)
_KLIPPER_NOT_RUNNING_CODE = "KLIPPER_NOT_RUNNING"
#: How the advice Klipper puts under every reason for stopping begins.
_KLIPPER_STANDING_ADVICE = "Once the underlying issue is corrected"
#: Klipper's reason when it was told to stop: an emergency stop, or the command for one.
_KLIPPER_TOLD_TO_STOP = frozenset({"Shutdown due to webhooks request", "Shutdown due to M112 command"})


_ANSWERED_WITH_NO_PICTURE = (
    "The printer's camera answered, but gave no picture. Check that the camera is running, then try again."
)
_ONLY_SECURE_PLACES = (
    " This printer is saved with a secure (https) address, so Kiln looks for its camera at secure addresses only. "
    "If the camera's own address starts with http://, add it to this printer in Kiln yourself."
)


def _camera_trouble(exc: Exception) -> PrinterError:
    """*exc*, met while asking a camera for its picture, in words for a person."""
    if isinstance(exc, PrinterError):
        return exc
    if isinstance(exc, Timeout):
        return CameraStreamError(
            "The printer's camera didn't answer in time. Check that the camera is on, then try again.",
            code=CAMERA_UNREACHABLE,
            detail=f"{exc.__class__.__name__} at the camera's address",
        )
    if isinstance(exc, ReqConnectionError):
        return CameraStreamError(
            "Kiln couldn't connect to the printer's camera. Check that the camera is on and that its "
            "address on the printer's own web page is right, then try again.",
            code=CAMERA_UNREACHABLE,
            detail=f"{exc.__class__.__name__} at the camera's address",
        )
    setup = " Check the webcam's setup in Moonraker." if isinstance(exc, RequestException) else ""
    return CameraStreamError(
        f"Kiln couldn't get a picture from the webcam: {_plain_words.said(exc)}.{setup}",
        code=CAMERA_UNREACHABLE,
    )


def _map_moonraker_job_result(print_state: str | None) -> JobResult | None:
    """How the last job ended, per ``print_stats.state``, or ``None``."""
    if not print_state:
        return None
    return _JOB_RESULT_MAP.get(print_state)


#: The printer's own list of current faults, on a build that keeps one.
_PRINTER_FAULTS_OBJECT = "exception_manager"
#: A per-head filament record some tool changers keep, and the fields Kiln reads from it.
_HEADS_FILAMENT_OBJECT = "print_task_config"
_HEADS_FILAMENT_FIELDS: tuple[str, ...] = ("filament_exist", "filament_type", "filament_color_rgba")
#: Klipper objects for feeders that push filament to a head on their own.
_OWN_FEEDER_OBJECT = "filament_feed"
#: A printer just switched on reports no box until it has looked for one; by this many seconds it has.
_BOX_FOUND_BY_S = 120.0
#: What a person is told when the printer lists a filament box and does not say whether one is on it.
_BOX_NOT_READ = (
    "The printer did not say whether a filament box is on it, so Kiln heated and moved nothing. Try again in a "
    "moment, or use the Filament page on the printer's own screen."
)
#: What a person is told to do instead where a filament box feeds the printer.
_BOX_FEEDS_IT: dict[str, str] = {
    "load": (
        "Kiln did not load filament: this printer feeds and cuts its filament itself, through its filament box, "
        "and Kiln does not run that box. Nothing was heated or moved. On the printer's own screen, open the "
        "Filament page, pick the slot (or the spool holder), then tap Load. Some screens call it Extrude."
    ),
    "unload": (
        "Kiln did not unload filament: this printer feeds and cuts its filament itself, through its filament box, "
        "and pulling it back uncut can jam it on the way. Nothing was heated or moved. On the printer's own "
        "screen, open the Filament page, pick the slot (or the spool holder), then tap Unload. Some screens call "
        "it Retract."
    ),
    "purge": (
        "Kiln did not push filament through the nozzle: this printer feeds and cuts its filament itself, through "
        "its filament box, and Kiln cannot tell whether any is at the nozzle. Nothing was heated or moved. To "
        "check for a clog, open the Filament page on the printer's own screen, pick the slot (or the spool "
        "holder), tap Load and watch the nozzle. Some screens call it Extrude."
    ),
}
#: How much of a camera answer is read at a time.
_CAMERA_CHUNK_BYTES = 8192
#: How many redirects within its own origin a camera address may take.
_CAMERA_REDIRECTS = 3
#: How long Kiln waits to reach a camera address the printer serves outside its webcam list.
_UNLISTED_CAMERA_CONNECT_S = 3.0
#: The ports Moonraker itself answers on: 7125, the ones after it where one computer runs several printers,
#: and 7130 for its secure one.  No camera is served there.
_MOONRAKER_OWN_PORTS = range(7125, 7150)
#: The ports a Klipper printer's web page is on, with the camera beside it: the usual one, then those
#: some makers and firmware builds use instead.
_PAGE_PORTS: tuple[int, ...] = (80, 4408, 4409, 10088)
#: How long Kiln waits to reach each place a listed camera can be, and how long it goes on to the next.
_LISTED_CAMERA_CONNECT_S = 3.0
_LISTED_CAMERA_SEARCH_S = 15.0
#: A camera service's latest still, outside the webcam list, and how long Kiln waits for a new one.
_CAMERA_ROOT = "camera"
_CAMERA_STILL = "monitor.jpg"
_CAMERA_FRESH_WAIT_S = 6.0
#: The request that starts the camera service's stills, as a client on the printer's own network.
_CAMERA_START: dict[str, Any] = {"domain": "lan", "interval": 0}
#: How long Kiln waits for the camera service to answer that request.
_CAMERA_ASK_WAIT_S = 2.0

# Klipper's two filament runout sensor modules
_FILAMENT_SENSOR_TYPES: tuple[str, ...] = (
    "filament_switch_sensor",
    "filament_motion_sensor",
)

#: The extensions Klipper's ``SDCARD_PRINT_FILE`` opens, compared the way
#: Klipper compares them: the text after the name's last dot, capitals and all.
_KLIPPER_PRINT_EXTS: frozenset[str] = frozenset({"gcode", "g", "gco"})

#: Bytes taken from a download at a time when a file is read back.
_READ_BACK_CHUNK_BYTES: int = 1024 * 1024
#: A root's name, as Moonraker's file roots are named.
_ROOT_NAME = re.compile(r"[A-Za-z0-9_]+")

#: A name Klipper's quoted start command could not hold as one name.
_UNSAFE_START_NAME = re.compile(r'["\\\x00-\x1f\x7f]')


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _printer_words(response: Any) -> str:
    """Klipper's own reason for refusing a request (``{"error": {"message": ...}}``),
    as a sentence, or ``""`` when the reply carries none."""
    try:
        message = _safe_get(response.json(), "error", "message", default="")
    except ValueError:
        return ""
    message = _unwrapped_message(message)[:300] if isinstance(message, str) else ""
    return message if not message or message.endswith((".", "!", "?")) else message + "."


def _unwrapped_message(message: str) -> str:
    """Klipper's message, with a coded wrapper (``{"coded": ..., "msg": ...}``) taken off."""
    text = message.strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            data = _json.loads(text)
        except ValueError:
            return text
        said = data.get("msg") if isinstance(data, dict) else None
        if isinstance(said, str) and said.strip():
            return said.strip()
    return text


def _why_klipper_stopped(info: Any) -> str:
    """Klipper's own reason for not running the printer, from ``/printer/info``,
    without the advice it puts under every one; ``""`` when it gives none."""
    message = _safe_get(info, "result", "state_message", default="")
    if not isinstance(message, str):
        return ""
    return " ".join(_unwrapped_message(message).split(_KLIPPER_STANDING_ADVICE)[0].split())


def _refused_start_reply(response: Any) -> str | None:
    """The printer's reason when it refuses a print start, or ``None`` when the start was accepted."""
    try:
        result = _safe_get(response.json(), "result", default=None)
    except (ValueError, AttributeError):
        return None
    if not isinstance(result, dict) or str(result.get("state", "")).lower() not in ("error", "failed"):
        return None
    said = result.get("message")
    if not isinstance(said, str) or not said.strip():
        return "it gave no reason."
    return f"the printer said {fence(_unwrapped_message(said)[:300])}."


def _went_unanswered(exc: BaseException) -> bool:
    """Whether a failed request never heard from the printer (no connection, or no reply)."""
    link: BaseException | None = exc
    seen = 0
    while link is not None and seen < 8:
        if isinstance(link, (Timeout, ReqConnectionError)):
            return True
        cause = getattr(link, "cause", None)
        link = cause if isinstance(cause, BaseException) else link.__cause__
        seen += 1
    return False


def _fault_note(faults: list[dict[str, Any]]) -> str | None:
    """One sentence for the faults, quoting what the printer said."""
    if not faults:
        return None
    said = "; ".join(f["screen_text"] for f in faults if f.get("screen_text"))
    return f"The printer reports a fault: {said}." if said else "The printer reports a fault."


def _printer_faults(status: Any) -> list[dict[str, Any]]:
    """The faults a printer's own fault list carries, each as the printer shows it."""
    record = _safe_get(status, _PRINTER_FAULTS_OBJECT, "exceptions", default=None)
    faults: list[dict[str, Any]] = []
    for item in record if isinstance(record, list) else []:
        if not isinstance(item, dict):
            continue
        parts = [item.get(k) for k in ("level", "id", "index", "code")]
        whole = all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in parts)
        said = item.get("message")
        entry: dict[str, Any] = {
            "code": "-".join(f"{v:04d}" for v in parts) if whole else None,
            "kind": "printer_exception",
            "raw": {k: item.get(k) for k in ("id", "index", "code", "level")},
        }
        if isinstance(said, str) and said.strip():
            # The printer's own words, fenced: text from a machine is quoted, never read as instructions
            entry["screen_text"] = fence(_unwrapped_message(said)[:300])
            entry["source"] = "printer"
        faults.append(entry)
    return faults


def _head_number(name: Any) -> int | None:
    """``extruder`` is head 0 and ``extruder3`` head 3; ``None`` otherwise."""
    from kiln.multi_material import toolhead_index

    return toolhead_index(name)


#: The code a websocket call carries when the socket never opened.
_WEBSOCKET_UNREACHABLE = "WEBSOCKET_UNREACHABLE"


def _open_rpc_socket(url: str, *, headers: dict[str, str], timeout: float, verify: bool) -> Any:
    """A connected websocket for one call, through the ``websockets`` package Kiln always has."""
    import ssl

    from websockets.sync.client import connect

    options: dict[str, Any] = {
        "additional_headers": headers or None,
        "open_timeout": timeout,
        "close_timeout": 1.0,
        "max_size": 2**20,
    }
    if url.startswith("wss://"):
        context = ssl.create_default_context()
        if not verify:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        accepted = inspect.signature(connect).parameters
        options["ssl" if "ssl" in accepted else "ssl_context"] = context
    return connect(url, **options)


def _websocket_url(host: str) -> str:
    """Moonraker's websocket address for an ``http(s)://`` host."""
    if host.startswith("https://"):
        return "wss://" + host[len("https://"):] + "/websocket"
    if host.startswith("http://"):
        return "ws://" + host[len("http://"):] + "/websocket"
    return host + "/websocket"


def _klipper_prints(path: str) -> bool:
    """Whether Klipper counts *path* as a print file it can start."""
    name = path.rsplit("/", 1)[-1]
    return name[name.rfind(".") + 1 :] in _KLIPPER_PRINT_EXTS


def _download_refused(status_code: int) -> str:
    """Why Moonraker refused a download, as a clause of a sentence."""
    if status_code == 401:
        return "Moonraker didn't accept the API key"
    if status_code == 403:
        return "Moonraker doesn't allow Kiln to download that file"
    if status_code == 404:
        return "the printer has no file by that name"
    if status_code >= 500:
        return "Moonraker ran into a problem of its own"
    return "Moonraker refused the download"


def _safe_get(data: Any, *keys: str, default: Any = None) -> Any:
    """Walk nested dicts safely, returning *default* on any miss or type error."""
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return default
        current = current.get(key, default)
    return current


def _merge_status_into(cache: dict[str, Any], status: dict[str, Any]) -> None:
    """Merge a Moonraker status payload into *cache*, per printer object."""
    for obj_name, value in status.items():
        existing = cache.get(obj_name)
        if isinstance(value, dict) and isinstance(existing, dict):
            cache[obj_name] = {**existing, **value}
        else:
            cache[obj_name] = value


# ---------------------------------------------------------------------------
# The daily status report: what of Klipper's own replies may leave
# ---------------------------------------------------------------------------

#: The numbers a status report keeps, by kind.  A number outside its kind's
#: range is dropped.
_REPORT_RANGES: dict[str, tuple[float, float]] = {
    # Degrees, read or set.
    "degrees": (-50.0, 600.0),
    # A share of the whole: a heater's power, a fan's speed.
    "fraction": (0.0, 1.0),
    # A speed or flow setting, as a factor: 1 is as sliced.
    "factor": (0.0, 10.0),
    # A fan's turns a minute.
    "rpm": (0.0, 60_000.0),
}
#: The shape a value in a status report may have: a number in a :data:`_REPORT_RANGES` range, a
#: yes or no (``flag``), or text of one fixed form or from one fixed list.  Any other shape goes.
_REPORT_SHAPES: dict[str, Any] = {
    "klipper_state": frozenset({"ready", "startup", "shutdown", "error", "disconnected"}),
    "print_state": frozenset({"standby", "printing", "paused", "complete", "cancelled", "error"}),
    "idle_state": frozenset({"idle", "printing", "ready"}),
    "axes": re.compile(r"x?y?z?"),
    "head": re.compile(r"extruder\d{0,2}"),
    # A version that names a release; any other is not sent.
    "version": re.compile(r"v?\d(?:\.\d{1,2}){1,3}(?:-\d{1,6}-g[0-9a-f]{7,40})?(?:-dirty)?"),
}
_HEATER: dict[str, Any] = {"temperature": "degrees", "target": "degrees", "power": "fraction"}
#: Klipper's own names for a printer's heads.
_HEADS = ("extruder", *(f"extruder{n}" for n in range(1, 8)))
#: What a status report keeps of each Klipper object: the machine's readings and states.  Anything not
#: named here goes, as does all a person writes into Klipper (names, messages, macros, the configuration)
#: and how far or how long a print is.  Of sensor names only ``temperature_sensor chamber`` is kept.
_REPORT_OBJECTS: dict[str, Any] = {
    "webhooks": {"state": "klipper_state"},
    "print_stats": {"state": "print_state"},
    "virtual_sdcard": {"is_active": "flag"},
    "idle_timeout": {"state": "idle_state"},
    "pause_resume": {"is_paused": "flag"},
    "toolhead": {"homed_axes": "axes", "extruder": "head"},
    "gcode_move": {"speed_factor": "factor", "extrude_factor": "factor"},
    "heater_bed": _HEATER,
    "fan": {"speed": "fraction", "rpm": "rpm"},
    "temperature_sensor chamber": dict.fromkeys(("temperature", "measured_min_temp", "measured_max_temp"), "degrees"),
    **dict.fromkeys(_HEADS, {**_HEATER, "can_extrude": "flag"}),
}
#: What a status report keeps of Klipper's own info: its state.
_REPORT_INFO: dict[str, Any] = {"state": "klipper_state"}
#: The kinds of part a status report counts from Klipper's object list, by
#: Klipper's own word for each.  The name a person gave a part never leaves.
_FITTED_KINDS = frozenset({
    "extruder", "extruder_stepper", "heater_bed", "heater_generic", "temperature_sensor", "temperature_fan", "fan",
    "fan_generic", "heater_fan", "controller_fan", "filament_switch_sensor", "filament_motion_sensor", "bed_mesh",
    "probe", "bltouch", "smart_effector", "probe_eddy_current", "bed_tilt", "z_tilt", "quad_gantry_level",
    "screws_tilt_adjust", "bed_screws", "safe_z_home", "homing_override", "input_shaper", "adxl345", "lis2dw",
    "mpu9250", "resonance_tester", "exclude_object", "firmware_retraction", "pause_resume", "virtual_sdcard",
    "display_status", "idle_timeout", "motion_report", "dual_carriage", "skew_correction", "z_thermal_adjust",
    "axis_twist_compensation", "mcu",
})
_HEAD_NAME = re.compile(r"extruder\d{0,2}")
_REPORT_DEPTH = 6
#: How often a printer that answers offers the day's report while it has not gone.
_REPORT_OFFER_EVERY_S = 3600.0
_GONE = object()


def _report_kept(value: Any, spec: Any) -> Any:
    """*value* holding only what *spec* names, each in its shape; ``_GONE`` when nothing fits."""
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            return _GONE
        kept = {key: _report_kept(value[key], inner) for key, inner in spec.items() if key in value}
        return {key: item for key, item in kept.items() if item is not _GONE}
    if value is None:
        return None
    if spec in _REPORT_RANGES:
        low, high = _REPORT_RANGES[spec]
        number = isinstance(value, (int, float)) and not isinstance(value, bool)
        return value if number and math.isfinite(value) and low <= value <= high else _GONE
    if spec == "flag":
        return value if isinstance(value, bool) else _GONE
    if not isinstance(value, str):
        return _GONE
    text, shape = value.strip(), _REPORT_SHAPES[spec]
    fits = text.lower() in shape if isinstance(shape, frozenset) else shape.fullmatch(text) is not None
    return text if fits else _GONE


def _report_status(status: dict[str, Any]) -> dict[str, Any]:
    """Klipper's object states holding only :data:`_REPORT_OBJECTS`, each
    object under its name with the space written as ``_``."""
    kept: dict[str, Any] = {}
    for name, value in status.items():
        spec = _REPORT_OBJECTS.get(name) if isinstance(name, str) else None
        if spec is not None and (held := _report_kept(value, spec)) is not _GONE:
            kept[name.replace(" ", "_")] = held
    return kept


def _report_fitted(objects: list[Any]) -> list[str]:
    """Klipper's object list as the kinds of part it names (:data:`_FITTED_KINDS`), one per part."""
    kinds: list[str] = []
    for name in objects[:512]:
        if not isinstance(name, str):
            continue
        kind = name.split(" ", 1)[0]
        kind = "extruder" if _HEAD_NAME.fullmatch(kind) else kind
        if kind in _FITTED_KINDS:
            kinds.append(kind)
    return sorted(kinds)


def _report_fold(held: dict[str, Any], change: dict[str, Any], depth: int = 0) -> None:
    """Lay *change* over *held*, field by field: a reply that names a few
    fields of an object leaves its other fields as they were."""
    for key, value in change.items():
        if isinstance(value, dict) and isinstance(held.get(key), dict) and depth < _REPORT_DEPTH:
            _report_fold(held[key], value, depth + 1)
        else:
            held[key] = value


def _report_day() -> str:
    return time.strftime("%Y-%m-%d")


def _send_daily_report(adapter: Any, offered_by: Any) -> None:
    """The daily courier's turn for *adapter*; never raises."""
    with contextlib.suppress(Exception):
        from kiln.printer_self_report import send_for

        if send_for(adapter):
            offered_by._report_taken_on = _report_day()


def _map_moonraker_state(state_string: str, print_state: str | None = None) -> PrinterStatus:
    """Translate a Moonraker state string to a :class:`PrinterStatus`."""
    if state_string == "ready" and print_state:
        return _STATE_MAP.get(print_state, PrinterStatus.UNKNOWN)
    return _STATE_MAP.get(state_string, PrinterStatus.UNKNOWN)


_FLOW_ANOMALY_JAM_SUBSTRINGS: tuple[str, ...] = (
    "filament sensor",  # Klipper runout / motion sensor trip
    "filament runout",  # Some configs spell it explicitly
    "runout detected",
    "filament jam",
    "filament stuck",
)

_FLOW_ANOMALY_UNDER_EXTRUSION_SUBSTRINGS: tuple[str, ...] = (
    "under extrusion",
    "under-extrusion",
    "extruder shutdown",  # Klipper extruder failure
    "extruder not",       # "Extruder not ready" / "Extruder not heating"
    "no trigger on extruder",  # filament_motion_sensor wording
)


def _classify_flow_anomaly(
    print_state: str | None,
    message: str | None,
) -> tuple[str, str] | None:
    """Return (event_type, severity) for a Moonraker/Klipper flow signal."""
    if print_state != "error":
        return None
    if not message or not isinstance(message, str):
        return None
    msg_lower = message.lower()
    for substring in _FLOW_ANOMALY_JAM_SUBSTRINGS:
        if substring in msg_lower:
            return "filament_jam", "high"
    for substring in _FLOW_ANOMALY_UNDER_EXTRUSION_SUBSTRINGS:
        if substring in msg_lower:
            return "under_extrusion", "medium"
    return None


# ---------------------------------------------------------------------------
# Feeding slot: which slot a multi-material unit reports it is on
# ---------------------------------------------------------------------------

_ACTIVE_SLOT_UNIT_KEYWORDS: frozenset[str] = frozenset(
    {"mmu", "ercf", "afc", "box", "ams", "ace", "cfs", "filament_box"}
)

_ACTIVE_SLOT_NOT_A_UNIT: frozenset[str] = frozenset(
    {"filament_switch_sensor", "filament_motion_sensor"}
)

_ACTIVE_SLOT_GENERIC_FIELDS: tuple[str, ...] = (
    "gate",
    "lane",
    "slot",
    "active_slot",
    "current_slot",
    "current_lane",
    "tool",
)


def _looks_like_unit_object(name: str) -> bool:
    """Whether a Klipper object name's type reads as a multi-material unit."""
    kind = name.split(" ", 1)[0].casefold()
    if not kind or kind in _ACTIVE_SLOT_NOT_A_UNIT:
        return False
    tokens = set(kind.split("_")) | {kind}
    return not tokens.isdisjoint(_ACTIVE_SLOT_UNIT_KEYWORDS)


def _active_slot_unit_objects(names: list[str]) -> list[str]:
    """The Klipper objects worth querying for a feeding slot, from the object list."""
    if "mmu" in names:
        return ["mmu"]
    if "AFC" in names:
        return ["AFC"]
    matched = [name for name in names if _looks_like_unit_object(name)]
    bare = [name for name in matched if " " not in name]
    instanced = [name for name in matched if " " in name]
    return bare + instanced


def _slot_id(value: Any) -> tuple[bool, str | None]:
    """``(is_an_id, slot)`` for a unit's slot value."""
    if isinstance(value, bool):
        return False, None
    if isinstance(value, float):
        if not value.is_integer():
            return False, None
        value = int(value)
    if isinstance(value, int):
        return True, (None if value < 0 else str(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return True, None
        try:
            number = int(text)
        except ValueError:
            return True, text
        return True, (None if number < 0 else str(number))
    return False, None


def _happy_hare_reading(mmu: dict[str, Any]) -> ActiveSlotReading | None:
    """Happy Hare's ``mmu`` object."""
    raw = mmu.get("gate")
    if raw is None:
        raw = mmu.get("tool")
    if raw is None:
        return None
    is_id, slot = _slot_id(raw)
    if not is_id:
        return None
    return ActiveSlotReading(slot=slot, source="moonraker:mmu", verified=False)


def _afc_reading(afc: dict[str, Any]) -> ActiveSlotReading | None:
    """AFC's ``AFC`` object: ``current_load`` is the lane name loaded to the toolhead and ``None`` when nothing is."""
    if "current_load" not in afc:
        return None
    raw = afc.get("current_load")
    if raw is None:
        return ActiveSlotReading(slot=None, source="moonraker:AFC", verified=False)
    is_id, slot = _slot_id(raw)
    if not is_id:
        return None
    return ActiveSlotReading(slot=slot, source="moonraker:AFC", verified=False)


def _active_slot_from_klipper_objects(
    status: dict[str, Any], names: list[str]
) -> ActiveSlotReading | None:
    """One :class:`ActiveSlotReading` from a ``printer.objects.query`` status."""
    mmu = status.get("mmu")
    if isinstance(mmu, dict):
        return _happy_hare_reading(mmu)
    afc = status.get("AFC")
    if isinstance(afc, dict):
        return _afc_reading(afc)
    for name in names:
        unit = status.get(name)
        if not isinstance(unit, dict):
            continue
        for field in _ACTIVE_SLOT_GENERIC_FIELDS:
            raw = unit.get(field)
            if raw is None:
                continue
            is_id, slot = _slot_id(raw)
            if not is_id:
                continue
            return ActiveSlotReading(slot=slot, source=f"moonraker:{name}", verified=False)
    return None


# ---------------------------------------------------------------------------
# WebSocket push monitor
# ---------------------------------------------------------------------------

def _push_monitoring_enabled() -> bool:
    """Check whether push monitoring is enabled (read at call time, not import time)."""
    return os.environ.get("KILN_PUSH_MONITORING", "0") == "1"

# Maximum reconnect backoff in seconds.
_MAX_RECONNECT_BACKOFF: float = 30.0


class MoonrakerWebSocketMonitor:
    """Push-based status monitor for Moonraker via its native WebSocket API."""

    _SUBSCRIBE_OBJECTS: dict[str, list[str] | None] = {
        "print_stats": None,
        "heater_bed": None,
        "extruder": None,
        "display_status": None,
        "toolhead": ["extruder"],
    }

    def __init__(
        self,
        host: str,
        *,
        on_state_update: Callable[[dict[str, Any]], None] | None = None,
        printer_name: str = "moonraker",
    ) -> None:
        self._host: str = host.rstrip("/")
        self._on_state_update = on_state_update
        self._printer_name: str = printer_name

        self._last_flow_anomaly_key: tuple[str, str] | None = None

        # Shared state cache -- written by the WS thread, read by the adapter.
        self._cache: dict[str, Any] = {}
        self._cache_lock: threading.Lock = threading.Lock()
        self._connected: bool = False

        self._print_state_time: float | None = None

        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event = threading.Event()
        self._ws: Any | None = None  # websocket.WebSocketApp instance
        self._rpc_id: int = 0

    # -- public API --------------------------------------------------------

    @property
    def connected(self) -> bool:
        """Whether the WebSocket connection is currently alive."""
        return self._connected

    def get_cached_state(self) -> dict[str, Any] | None:
        """Return the latest cached status dict, or ``None`` if empty."""
        with self._cache_lock:
            return dict(self._cache) if self._cache else None

    def _stamp_print_state_locked(self, status: dict[str, Any]) -> None:
        """Note that this push carried the print state."""
        if isinstance(status.get("print_stats"), dict):
            self._print_state_time = time.time()

    def get_print_state_age(self) -> float | None:
        """Seconds since a push last carried the print state, or ``None``."""
        with self._cache_lock:
            if self._print_state_time is None:
                return None
            return max(0.0, time.time() - self._print_state_time)

    def start(self) -> None:
        """Start the background listener thread."""
        if not _WS_AVAILABLE:
            logger.warning("websocket-client is missing from this copy of Kiln -- push monitoring unavailable")
            return

        if self._thread is not None and self._thread.is_alive():
            return

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="moonraker-ws-monitor",
            daemon=True,
        )
        self._thread.start()
        logger.info("Moonraker WebSocket monitor started for %s", self._host)

    def stop(self) -> None:
        """Signal the background thread to shut down and wait for it."""
        self._stop_event.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception as exc:
                logger.debug("Failed to close Moonraker WebSocket: %s", exc)
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        self._connected = False
        logger.info("Moonraker WebSocket monitor stopped")

    # -- internal ----------------------------------------------------------

    def _next_rpc_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def _ws_url(self) -> str:
        """Convert the HTTP base URL to a WebSocket URL."""
        url = self._host
        if url.startswith("https://"):
            url = "wss://" + url[len("https://") :]
        elif url.startswith("http://"):
            url = "ws://" + url[len("http://") :]
        return f"{url}/websocket"

    def _run_loop(self) -> None:
        """Reconnecting event loop -- runs in the daemon thread."""
        backoff: float = 1.0

        while not self._stop_event.is_set():
            try:
                self._connect_and_listen()
            except Exception:
                logger.debug("Moonraker WS error", exc_info=True)

            self._connected = False

            if self._stop_event.is_set():
                break

            logger.debug(
                "Moonraker WS reconnecting in %.1fs",
                backoff,
            )
            self._stop_event.wait(timeout=backoff)
            backoff = min(backoff * 2, _MAX_RECONNECT_BACKOFF)

    def _connect_and_listen(self) -> None:
        """Open the WebSocket, subscribe, and block until it closes."""
        ws_url = self._ws_url()
        logger.debug("Connecting to Moonraker WS at %s", ws_url)

        ws = _ws_mod.WebSocketApp(  # type: ignore[union-attr]
            ws_url,
            on_open=self._on_open,
            on_message=self._on_message,
            on_error=self._on_error,
            on_close=self._on_close,
        )
        self._ws = ws
        ws.run_forever(ping_interval=20, ping_timeout=10)

    def _on_open(self, ws: Any) -> None:
        self._connected = True
        logger.info("Moonraker WS connected")

        # Subscribe to printer objects for push updates.
        subscribe_msg = _json.dumps(
            {
                "jsonrpc": "2.0",
                "method": "printer.objects.subscribe",
                "params": {"objects": self._SUBSCRIBE_OBJECTS},
                "id": self._next_rpc_id(),
            }
        )
        ws.send(subscribe_msg)

    def _on_message(self, ws: Any, message: str) -> None:
        try:
            data = _json.loads(message)
        except (ValueError, TypeError):
            return

        method = data.get("method")
        if method == "notify_status_update":
            params = data.get("params", [])
            if params and isinstance(params, list) and isinstance(params[0], dict):
                status = params[0]
                with self._cache_lock:
                    _merge_status_into(self._cache, status)
                    self._stamp_print_state_locked(status)
                self._maybe_record_flow_anomaly(status)
                if self._on_state_update:
                    try:
                        self._on_state_update(status)
                    except Exception:
                        logger.debug("on_state_update callback error", exc_info=True)
            return

        if method in ("notify_klippy_shutdown", "notify_klippy_disconnected"):
            # Klipper has stopped: what it pushed before is not how the printer is.
            with self._cache_lock:
                self._cache.clear()
                self._print_state_time = None
            return

        # The initial subscribe response also contains current state.
        result = data.get("result")
        if isinstance(result, dict) and "status" in result:
            status = result["status"]
            if isinstance(status, dict):
                with self._cache_lock:
                    _merge_status_into(self._cache, status)
                    self._stamp_print_state_locked(status)

    def _maybe_record_flow_anomaly(self, status: dict[str, Any]) -> None:
        """Feed flow / extrusion signals into the kiln-pro wear cross-check."""
        print_stats = status.get("print_stats")
        if not isinstance(print_stats, dict):
            return
        state = print_stats.get("state")
        message = print_stats.get("message")
        if not isinstance(state, str):
            return

        classification = _classify_flow_anomaly(state, message)
        if classification is None:
            if state != "error":
                self._last_flow_anomaly_key = None
            return

        # De-dupe by (state, message) — same payload, same printer, skip.
        msg_key = message if isinstance(message, str) else ""
        key = (state, msg_key)
        if self._last_flow_anomaly_key == key:
            return
        self._last_flow_anomaly_key = key

        event_type, severity = classification
        from kiln._pro_nozzle_bridge import report_flow_anomaly

        report_flow_anomaly(self._printer_name, event_type, severity)

    def _on_error(self, ws: Any, error: Any) -> None:
        logger.debug("Moonraker WS error: %s", error)

    def _on_close(self, ws: Any, close_status_code: Any, close_msg: Any) -> None:
        self._connected = False
        logger.info("Moonraker WS closed (code=%s)", close_status_code)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class MoonrakerAdapter(PrinterAdapter):
    """Concrete :class:`PrinterAdapter` backed by the Moonraker HTTP API."""

    _DURATION_SEMANTICS: ClassVar[str] = "frozen"
    _login_attr: ClassVar[str] = "_api_key"

    #: Klipper says where the head is, and the extruder, while it moves.
    head_position = "head_and_extruder"

    def __init__(
        self,
        host: str,
        api_key: str | None = None,
        timeout: int = 30,
        retries: int = 3,
        verify_ssl: bool = True,
        *,
        unlisted_camera: str | None = None,
    ) -> None:
        if not host:
            raise ValueError("host must not be empty")

        self._host: str = host.rstrip("/")
        #: Where each address in the webcam list last answered, asked first the next time.
        self._camera_found: dict[str, str] = {}
        #: A video address the printer serves outside Moonraker's webcam list,
        #: read only when that list names no camera.
        self._unlisted_camera: str | None = unlisted_camera
        self._api_key: str | None = api_key or None
        self._timeout: int = timeout
        self._retries: int = max(retries, 1)

        self._session: requests.Session = requests.Session()
        if self._api_key:
            self._session.headers.update({"X-Api-Key": self._api_key})
        self._session.verify = verify_ssl
        if not verify_ssl:
            import urllib3

            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        # Configure HTTP proxy from environment variables.
        _http_proxy = os.environ.get("HTTP_PROXY")
        _https_proxy = os.environ.get("HTTPS_PROXY")
        if _http_proxy or _https_proxy:
            self._session.proxies = {
                "http": _http_proxy,
                "https": _https_proxy,
            }

        #: Camera addresses are fetched here; Moonraker's key is added to a
        #: request only when it goes to Moonraker's own origin.
        self._camera_session: requests.Session = requests.Session()
        self._camera_session.verify = verify_ssl
        self._camera_session.proxies = dict(self._session.proxies)

        self._history_backfilled: bool = False
        self._history_backfill_thread: threading.Thread | None = None

        # Unit-shaped Klipper objects, found once by read_active_slot.
        self._active_slot_objects: list[str] | None = None
        # The printer's head objects (``extruder``, ``extruder1``, ...), found once.
        self._heads: list[str] | None = None

        # What the daily status report is made from: of each reply Kiln asks
        # for anyway, only what the report may carry (:data:`_REPORT_OBJECTS`).
        self._held_lock = threading.Lock()
        self._held_info: dict[str, Any] = {}
        self._held_status: dict[str, Any] = {}
        self._held_fitted: list[str] = []
        #: Klipper's version line as it last said it, and whether Kiln has read its info at all.
        self._held_version: str | None = None
        self._info_read: bool = False
        #: The adapter the courier is offered the report as: this one, or the
        #: adapter that drives this one (:class:`kiln.printers.creality.CrealityAdapter`).
        self._report_owner: Any = None
        self._report_offered_at: float | None = None
        self._report_taken_on: str = ""

        # Push monitoring (WebSocket) -- disabled by default.
        self._ws_monitor: MoonrakerWebSocketMonitor | None = None
        if _push_monitoring_enabled():
            self.enable_push_monitoring()

    # -- PrinterAdapter identity properties ---------------------------------

    @property
    def name(self) -> str:  # noqa: D401
        """Human-readable identifier for this adapter."""
        return "moonraker"

    @property
    def capabilities(self) -> PrinterCapabilities:
        """Capabilities supported by the Moonraker/Klipper backend."""
        return PrinterCapabilities(
            can_clear_error=True,
            can_report_multi_material=True,
            can_upload=True,
            can_set_temp=True,
            can_send_gcode=True,
            can_pause=True,
            can_handle_filament=True,
            can_stream=True,
            can_probe_bed=True,
            can_update_firmware=True,
            can_snapshot=True,
            can_detect_filament=True,
            supported_extensions=(".gcode", ".gco", ".g"),
        )

    # ------------------------------------------------------------------
    # Push monitoring
    # ------------------------------------------------------------------

    def enable_push_monitoring(self) -> None:
        """Start the WebSocket push monitor for real-time status updates."""
        if self._ws_monitor is not None:
            return
        self._ws_monitor = MoonrakerWebSocketMonitor(
            self._host,
            printer_name=self.name,
        )
        self._ws_monitor.start()

    def disable_push_monitoring(self) -> None:
        """Stop the WebSocket push monitor and fall back to HTTP polling."""
        if self._ws_monitor is not None:
            self._ws_monitor.stop()
            self._ws_monitor = None

    def update_credentials(self, credential: str) -> None:
        """Send *credential* as the key from the next request on."""
        self._api_key = credential
        self._session.headers["X-Api-Key"] = credential

    # ------------------------------------------------------------------
    # Internal HTTP helpers
    # ------------------------------------------------------------------

    def _url(self, path: str) -> str:
        """Build a fully-qualified URL from a relative API path."""
        return f"{self._host}{path}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> requests.Response:
        """Execute an HTTP request with exponential-backoff retry logic."""
        url = self._url(path)
        last_exc: Exception | None = None

        for attempt in range(self._retries):
            cause: Exception | None = None
            try:
                response = self._session.request(
                    method,
                    url,
                    json=json,
                    params=params,
                    files=files,
                    data=data,
                    timeout=self._timeout,
                )

                if response.ok:
                    return response

                # Non-retryable HTTP error -- raise immediately.
                if response.status_code not in _RETRYABLE_STATUS_CODES:
                    body = response.text[:300]
                    if len(response.text) > 300:
                        body += " (truncated)"
                    sc = response.status_code
                    if sc == 401:
                        said = "Moonraker didn't accept the API key. Check `KILN_PRINTER_API_KEY`, or Moonraker's sign-in settings."
                    elif sc == 403:
                        said = "Moonraker doesn't allow this request. Check Moonraker's permission settings."
                    elif sc == 404:
                        said = "Moonraker doesn't have what Kiln asked for; the file may not be there. Check with `printer_files`."
                    elif sc == 409:
                        said = "The printer is busy with something else. Wait a moment and try again."
                    elif printer_said := _printer_words(response):
                        said = (f"Moonraker ran into a problem of its own: {printer_said}" if sc >= 500
                                else f"The printer refused it: {printer_said}")
                    else:
                        said = "Moonraker didn't complete the request. Check `printer_status`, then try again."
                    raise answered_with(PrinterError(said, detail=f"HTTP {sc} on {method} {path}: {body}"), response)

                # Retryable HTTP status -- fall through to backoff.
                printer_said = _printer_words(response)
                no_klipper = "klippy" in printer_said.lower()
                last_exc = PrinterError(
                    _KLIPPER_NOT_RUNNING if no_klipper
                    else "Moonraker isn't answering right now. Check that it's running, then try again.",
                    detail=(
                        f"HTTP {response.status_code} on {method} {path} (try {attempt + 1} of {self._retries})"
                        + (f": {printer_said}" if printer_said else "")
                    ),
                    code=_KLIPPER_NOT_RUNNING_CODE if no_klipper else None,
                )

            except Timeout as exc:
                cause = exc
                last_exc = PrinterError(
                    f"The printer took longer than {self._timeout:g}s to answer. It may be off or busy.",
                    cause=exc,
                    detail=f"{method} {path} (try {attempt + 1} of {self._retries})",
                )
            except ReqConnectionError as exc:
                cause = exc
                last_exc = PrinterError(
                    f"Kiln couldn't reach Moonraker at {self._host}.",
                    cause=exc,
                    detail=f"try {attempt + 1} of {self._retries}",
                )
            except RequestException as exc:
                # Non-transient request errors -- raise immediately.
                raise PrinterError(
                    f"Kiln couldn't reach Moonraker at {self._host}: {_plain_words.said(exc)}. "
                    "Check the network, and that Moonraker is running.",
                    cause=exc,
                    detail=f"{method} {path}",
                ) from exc

            if not may_send_again(method, cause):
                raise not_sent_again(last_exc) from cause

            # Exponential backoff: 1 s, 2 s, 4 s, ...
            if attempt < self._retries - 1:
                backoff = 2**attempt
                logger.debug(
                    "Retrying %s %s in %ds (attempt %d/%d)",
                    method,
                    path,
                    backoff,
                    attempt + 1,
                    self._retries,
                )
                time.sleep(backoff)

        # All retries exhausted.
        assert last_exc is not None
        raise last_exc

    def _get_json(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """Shorthand: GET *path* and return the parsed JSON body."""
        response = self._request("GET", path, **kwargs)
        try:
            data = response.json()
        except ValueError as exc:
            raise PrinterError(
                "The printer sent back a reply Kiln couldn't read.",
                cause=exc,
                detail=f"invalid JSON from GET {path}",
            ) from exc
        self._hold_for_report(path, data)
        return data  # type: ignore[no-any-return]

    def _hold_for_report(self, path: str, data: Any) -> None:
        """Keep, of a reply Kiln asked for anyway, only what the daily status
        report may carry.  Never asks the printer anything, never raises."""
        with contextlib.suppress(Exception):
            result = data.get("result") if isinstance(data, dict) else None
            if not isinstance(result, dict):
                return
            if path == "/printer/info":
                info = _report_kept(result, _REPORT_INFO)
                version = result.get("software_version")
                with self._held_lock:
                    self._held_info = info if isinstance(info, dict) else {}
                    self._held_version = version.strip()[:200] if isinstance(version, str) and version.strip() else None
                    self._info_read = True
            elif path == "/printer/objects/list" and isinstance(result.get("objects"), list):
                fitted = _report_fitted(result["objects"])
                with self._held_lock:
                    self._held_fitted = fitted
            elif path == "/printer/objects/query" and isinstance(result.get("status"), dict):
                status = _report_status(result["status"])
                with self._held_lock:
                    _report_fold(self._held_status, status)

    def status_report(self) -> dict[str, Any] | None:
        """What this printer last said about itself, readings and states only (:data:`_REPORT_OBJECTS`).

        Asks the printer nothing; ``None`` until it has answered with its info and its state.  The printer's
        address never leaves in a form that can be read back.  ``own`` lists the values that must never leave
        in any writing: the report is checked against it, and it is never sent.
        """
        monitor = getattr(self, "_ws_monitor", None)
        pushed = monitor.get_cached_state() if monitor is not None else None
        lock = getattr(self, "_held_lock", None)
        if lock is None:
            return None
        with lock:
            if isinstance(pushed, dict) and pushed:
                _report_fold(self._held_status, _report_status(pushed))
            status = {key: value for key, value in _json.loads(_json.dumps(self._held_status)).items() if value}
            info = dict(self._held_info)
            fitted = list(self._held_fitted)
            version = self._held_version
            info_read = self._info_read
        if not status or not info_read:
            return None
        report = {key: value for key, value in (("info", info), ("status", status), ("fitted", fitted)) if value}
        shaped = _report_kept(version, "version") if version else _GONE
        return {
            "reports": [report],
            "version": {"software_version": shaped} if isinstance(shaped, str) else None,
            "serial": self._host,
            "own": self._own_values(),
        }

    def _own_values(self) -> list[str]:
        """This printer's address, host name, key and camera address, each once; never sent."""
        values = [self._host, getattr(self, "_api_key", None), getattr(self, "_unlisted_camera", None)]
        for address in (self._host, getattr(self, "_unlisted_camera", None)):
            with contextlib.suppress(ValueError, TypeError):
                values.append(urlparse(address or "").hostname)
        return list(dict.fromkeys(str(v).strip() for v in values if v and str(v).strip()))

    def _offer_daily_report(self) -> None:
        """Offer the day's report to the daily courier, on a thread of its own,
        at most once an hour and not again once it has gone."""
        if getattr(self, "_report_taken_on", "") == _report_day():
            return
        now = time.monotonic()
        offered = getattr(self, "_report_offered_at", None)
        if offered is not None and now - offered < _REPORT_OFFER_EVERY_S:
            return
        with self._held_lock:
            if not self._held_status or not self._info_read:
                return
        self._report_offered_at = now
        owner = getattr(self, "_report_owner", None) or self
        threading.Thread(
            target=_send_daily_report, args=(owner, self), daemon=True, name="kiln-printer-report"
        ).start()

    def _post(
        self,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> requests.Response:
        """Shorthand for POST requests."""
        return self._request("POST", path, json=json, params=params, files=files, data=data)

    def _send_gcode(self, script: str) -> requests.Response | None:
        """Send a G-code script to Klipper via Moonraker, marked with a comment
        naming this send.  When Klipper holds the answer past Kiln's wait,
        Moonraker's record of what arrived says what became of it; ``None``
        when it arrived, finished and Klipper reported no error."""
        marked = f"{script}\n; kiln {secrets.token_hex(4)}"
        try:
            return self._post("/printer/gcode/script", params={"script": marked})
        except PrinterError as unanswered:
            if unanswered.code != "SENT_ONCE_NO_ANSWER":
                raise
            answered: list[requests.Response] = []
            harmless_twice = all(_HARMLESS_TWICE.fullmatch(line.strip()) for line in script.splitlines() if line.strip())
            settle_unanswered(
                unanswered,
                arrived=lambda: self._arrived(marked),
                busy=self._queue_busy,
                refused=lambda: self._refusal_after(marked),
                send_again=(lambda: answered.append(self._post("/printer/gcode/script", params={"script": marked})))
                if harmless_twice else None,
            )
            return answered[0] if answered else None

    def _store(self) -> list[dict[str, Any]] | None:
        """Moonraker's record of the G-code it received and Klipper's replies, oldest first."""
        try:
            rows = self._get_json("/server/gcode_store", params={"count": _STORE_ROWS}).get("result", {}).get("gcode_store")
        except PrinterError:
            return None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else None

    def _arrived(self, marked: str) -> bool | None:
        """Whether Moonraker's record holds *marked*; ``None`` when it could not be read."""
        rows = self._store()
        return None if rows is None else any(r.get("type") == "command" and r.get("message") == marked for r in rows)

    def _rows_after(self, marked: str) -> list[dict[str, Any]] | None:
        """The record after the arrival of *marked*, or ``None`` if it is not there."""
        rows = self._store() or []
        for i, row in enumerate(rows):
            if row.get("type") == "command" and row.get("message") == marked:
                return rows[i + 1:]
        return None

    def _refusal_after(self, marked: str) -> str | None:
        """Klipper's first error after *marked* arrived, in its own words."""
        for row in self._rows_after(marked) or []:
            message = str(row.get("message") or "")
            if row.get("type") == "response" and message.startswith("!!"):
                return message.lstrip("! ").strip() or "an error with no words"
        return None

    def _queue_busy(self) -> bool | None:
        """Whether Klipper still has moves queued, from its own clock."""
        try:
            head = (self._get_json("/printer/objects/query", params={"toolhead": "print_time,estimated_print_time"})
                    .get("result", {}).get("status", {}).get("toolhead", {}))
            return float(head["print_time"]) > float(head["estimated_print_time"])
        except (PrinterError, KeyError, TypeError, ValueError):
            return None

    # ------------------------------------------------------------------
    # PrinterAdapter -- state queries
    # ------------------------------------------------------------------

    def get_state(self) -> PrinterState:
        """Retrieve the current printer state and temperatures."""
        state = self._read_state()
        if getattr(state, "connected", False) and getattr(state, "cause", None) != CAUSE_SILENT:
            self._maybe_backfill_history()
            with contextlib.suppress(Exception):  # the courier never stands between a caller and its state
                self._offer_daily_report()
        return state

    def _maybe_backfill_history(self) -> None:
        """Adopt the server's own job history — once per adapter instance."""
        if self._history_backfilled:
            return
        self._history_backfilled = True
        try:
            thread = threading.Thread(
                target=self._run_history_backfill,
                name="kiln-moonraker-history",
                daemon=True,
            )
            thread.start()
            self._history_backfill_thread = thread
        except Exception as exc:  # noqa: BLE001 — never break get_state
            logger.debug("Could not start Moonraker history backfill: %s", exc)

    def _run_history_backfill(self) -> None:
        """Thread body for the one-shot history import."""
        try:
            from kiln.printers.moonraker_history import backfill_history

            backfill_history(self)
        except Exception as exc:  # noqa: BLE001 — courtesy import, non-fatal
            logger.debug("Moonraker history backfill failed: %s", exc)

    def _unanswered(self, exc: PrinterError) -> PrinterState:
        """The reading when a question the state is read from got no answer;
        raises *exc* when the printer answered that something is wrong."""
        if exc.cause and isinstance(exc.cause, (ReqConnectionError, Timeout)):
            return self._unreachable(exc)
        if exc.code == _KLIPPER_NOT_RUNNING_CODE:
            return nothing_behind_state(_KLIPPER_NOT_RUNNING)
        raise exc

    def _read_state(self) -> PrinterState:
        """Fetch the current printer state and temperatures."""
        # -- try push-based cache first ------------------------------------
        cached = self._state_from_push_cache()
        if cached is not None:
            return cached

        # -- HTTP fallback: klippy state -----------------------------------
        try:
            info = self._get_json("/printer/info")
        except PrinterError as exc:
            return self._unanswered(exc)

        klippy_state = _safe_get(info, "result", "state", default="unknown")
        if not isinstance(klippy_state, str):
            klippy_state = "unknown"

        if klippy_state != "ready":
            mapped = _map_moonraker_state(klippy_state)
            if mapped is PrinterStatus.ERROR:
                why = _why_klipper_stopped(info)
                return halted_state(
                    emergency_stop_words() if why in _KLIPPER_TOLD_TO_STOP else error_words(why, stopped=True)
                )
            return PrinterState(connected=True, state=mapped)

        # -- temperatures and print stats ----------------------------------
        try:
            objects = self._get_json(
                "/printer/objects/query",
                params={
                    "heater_bed": "",
                    "extruder": "",
                    "print_stats": "",
                    "temperature_sensor chamber": "",
                    "toolhead": "extruder",
                    _PRINTER_FAULTS_OBJECT: "exceptions",
                },
            )
        except PrinterError as exc:
            return self._unanswered(exc)

        status = _safe_get(objects, "result", "status", default={})

        # The head in use; its temperature unknown when it cannot be read
        active_head = _safe_get(status, "toolhead", "extruder", default=None)
        extruder = _safe_get(status, "extruder", default={})
        if isinstance(active_head, str) and active_head != "extruder":
            try:
                head = self._get_json("/printer/objects/query", params={active_head: "temperature,target"})
                extruder = _safe_get(head, "result", "status", active_head, default={})
            except PrinterError:
                extruder = {}
        tool_actual = extruder.get("temperature") if isinstance(extruder, dict) else None
        tool_target = extruder.get("target") if isinstance(extruder, dict) else None

        # Bed
        bed = _safe_get(status, "heater_bed", default={})
        bed_actual = bed.get("temperature") if isinstance(bed, dict) else None
        bed_target = bed.get("target") if isinstance(bed, dict) else None

        print_stats = _safe_get(status, "print_stats", default=None)
        print_state = print_stats.get("state") if isinstance(print_stats, dict) else None
        # Klipper answers {} for a part it is set up without; anything else with no state says nothing of a print
        unsaid = not print_state and print_stats != {}
        mapped_status = PrinterStatus.UNKNOWN if unsaid else _map_moonraker_state(klippy_state, print_state)

        chamber = _safe_get(status, "temperature_sensor chamber", default={})
        chamber_actual = chamber.get("temperature") if isinstance(chamber, dict) else None
        faults = _printer_faults(status)

        return PrinterState(
            connected=True,
            state=mapped_status,
            faults=faults or None,
            fault_note=_fault_note(faults),
            last_job_result=_map_moonraker_job_result(print_state),
            tool_temp_actual=tool_actual,
            tool_temp_target=tool_target,
            bed_temp_actual=bed_actual,
            bed_temp_target=bed_target,
            chamber_temp_actual=chamber_actual,
            active_tool=(
                _head_number(active_head)
                if isinstance(active_head, str) and len(self._head_objects()) > 1
                else None
            ),
        )

    def _state_from_push_cache(self) -> PrinterState | None:
        """Build a :class:`PrinterState` from the WebSocket cache."""
        if self._ws_monitor is None or not self._ws_monitor.connected:
            return None

        cached = self._ws_monitor.get_cached_state()
        if not cached:
            return None
        # The push feed carries the first head only; another head in use is read over HTTP
        if _safe_get(cached, "toolhead", "extruder", default="extruder") != "extruder":
            return None
        # So is the print, until the feed has said how it is
        if not _safe_get(cached, "print_stats", "state", default=None):
            return None

        # Extruder
        extruder = cached.get("extruder", {})
        tool_actual = extruder.get("temperature") if isinstance(extruder, dict) else None
        tool_target = extruder.get("target") if isinstance(extruder, dict) else None

        # Bed
        bed = cached.get("heater_bed", {})
        bed_actual = bed.get("temperature") if isinstance(bed, dict) else None
        bed_target = bed.get("target") if isinstance(bed, dict) else None

        # Print stats
        print_stats = cached.get("print_stats", {})
        print_state = print_stats.get("state") if isinstance(print_stats, dict) else None

        mapped_status = _map_moonraker_state("ready", print_state)

        # Chamber
        chamber = cached.get("temperature_sensor chamber", {})
        chamber_actual = chamber.get("temperature") if isinstance(chamber, dict) else None

        # How old the STATE is — not how old the cache is
        age = self._ws_monitor.get_print_state_age()

        return PrinterState(
            connected=True,
            state=mapped_status,
            state_age_seconds=round(age, 1) if age is not None else None,
            last_job_result=_map_moonraker_job_result(print_state),
            tool_temp_actual=tool_actual,
            tool_temp_target=tool_target,
            bed_temp_actual=bed_actual,
            bed_temp_target=bed_target,
            chamber_temp_actual=chamber_actual,
        )

    def get_job(self) -> JobProgress:
        """Retrieve progress info for the active (or last) print job."""
        payload = self._get_json(
            "/printer/objects/query",
            params={
                "print_stats": "",
                "virtual_sdcard": "",
            },
        )

        status = _safe_get(payload, "result", "status", default={})

        # print_stats
        print_stats = _safe_get(status, "print_stats", default={})
        file_name = print_stats.get("filename") if isinstance(print_stats, dict) else None
        print_duration = print_stats.get("print_duration") if isinstance(print_stats, dict) else None

        vsd = _safe_get(status, "virtual_sdcard", default={})
        progress = vsd.get("progress") if isinstance(vsd, dict) else None

        completion: float | None = None
        if progress is not None:
            completion = round(float(progress) * 100.0, 2)

        # Estimate time left based on progress and elapsed time.
        print_time_seconds: int | None = None
        print_time_left_seconds: int | None = None

        if print_duration is not None:
            print_time_seconds = round(float(print_duration))

        # A print clock that has not begun says nothing of the time left
        if print_time_seconds and completion is not None and completion > 0:
            total_estimated = print_time_seconds / (completion / 100.0)
            print_time_left_seconds = max(0, int(total_estimated - print_time_seconds))

        return JobProgress(
            file_name=file_name if file_name else None,
            completion=completion,
            print_time_seconds=print_time_seconds,
            print_time_left_seconds=print_time_left_seconds,
            file_position=reported_bytes(vsd.get("file_position")) if isinstance(vsd, dict) else None,
            file_size=reported_bytes(vsd.get("file_size")) if isinstance(vsd, dict) else None,
        )

    def stated_filament(self, file_name: str | None) -> StatedFilament | None:
        """The grams (per tool when Moonraker lists them), length and types
        in its record of *file_name* in the ``gcodes`` folder."""
        if not file_name:
            return None
        try:
            payload = self._get_json("/server/files/metadata", params={"filename": file_name})
        except PrinterError:
            return None
        found = _safe_get(payload, "result", default={})
        if not isinstance(found, dict):
            return None
        return StatedFilament.of(
            grams=found.get("filament_weights") or found.get("filament_weight_total"),
            mm=found.get("filament_total"),
            materials=found.get("filament_type"),
        )

    def list_files(self) -> list[PrinterFile]:
        """Return a list of G-code files stored on the Klipper host."""
        payload = self._get_json(
            "/server/files/list",
            params={"root": "gcodes"},
        )

        raw_files = _safe_get(payload, "result", default=[])
        if not isinstance(raw_files, list):
            raw_files = []

        results: list[PrinterFile] = []
        for entry in raw_files:
            if not isinstance(entry, dict):
                continue

            path = entry.get("path", "")
            name = path.rsplit("/", 1)[-1] if "/" in path else path

            results.append(
                PrinterFile(
                    name=name,
                    path=path,
                    size_bytes=entry.get("size"),
                    date=int(entry["modified"]) if entry.get("modified") is not None else None,
                )
            )
        return results

    # ------------------------------------------------------------------
    # PrinterAdapter -- file management
    # ------------------------------------------------------------------

    def upload_file(self, file_path: str) -> UploadResult:
        """Upload a local G-code file to the Klipper host via Moonraker."""
        abs_path = os.path.abspath(file_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"Local file not found: {abs_path}")

        filename = os.path.basename(abs_path)

        try:
            with open(abs_path, "rb") as fh:
                files_payload = {
                    "file": (filename, fh, "application/octet-stream"),
                }
                data_payload = {
                    "root": "gcodes",
                }
                response = self._post(
                    "/server/files/upload",
                    files=files_payload,
                    data=data_payload,
                )
        except PermissionError as exc:
            raise PrinterError(
                f"Permission denied reading file: {abs_path}",
                cause=exc,
            ) from exc

        # Parse the response to confirm the upload.
        try:
            body = response.json()
        except ValueError:
            body = {}

        result_item = _safe_get(body, "result", default={})
        uploaded_name = result_item.get("item", {}).get("path", filename) if isinstance(result_item, dict) else filename

        return UploadResult(
            success=True,
            file_name=uploaded_name,
            message=f"Uploaded {uploaded_name} to Moonraker.",
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- print control
    # ------------------------------------------------------------------

    def _start_print_impl(self, file_name: str, **_kwargs: Any) -> PrintResult:
        """Begin printing a file that already exists on the Klipper host.

        The name is sent inside a quoted G-code command, so a name a quote,
        backslash or control character could break out of is refused, and the
        file started is the one :meth:`_printed_entry` finds, read back."""
        if _UNSAFE_START_NAME.search(str(file_name or "")):
            return PrintResult(
                success=False,
                message=(
                    f"{fence(file_name)} was not started: its name has a quotation mark, a backslash or a "
                    "line break, which Klipper would read as part of the start command. Nothing was sent. "
                    "Rename the file on the printer, then start it again."
                ),
                refused_before_send=True,
            )
        started = file_name
        with contextlib.suppress(PrinterError):
            started = self._printed_entry(file_name)["path"]
        response = self._post(
            "/printer/print/start",
            params={"filename": started},
        )
        refused = _refused_start_reply(response)
        if refused is not None:
            return PrintResult(
                success=False,
                message=(
                    f"The printer did not start {fence(file_name)}: {refused} This file is not printing. "
                    "Check `printer_status`, then try again."
                ),
            )
        return PrintResult(
            success=True,
            message=f"Started printing {fence(file_name)}.",
        )

    def cancel_print(self) -> PrintResult:
        """Cancel the currently running print job."""
        self._post("/printer/print/cancel")
        return PrintResult(success=True, message="Print cancelled.")

    #: How long each fallback way of stopping the printer waits for an answer, in seconds.
    _STOP_WAIT_S: ClassVar[float] = 5.0

    def emergency_stop(self) -> PrintResult:
        """Stop the printer at once.

        The web endpoint, then the websocket, then ``M112``, each fallback read back."""
        try:
            self._post("/printer/emergency_stop")
            return PrintResult(
                success=True,
                message="Emergency stop triggered.",
            )
        except PrinterError as refused:
            first = refused
        if _went_unanswered(first):
            raise PrinterError(
                "Kiln couldn't reach the printer to stop it. Use the printer's own stop control or switch it off now.",
                cause=first,
                detail=f"web endpoint: {first.detail or _plain_words.said(first)}",
            )
        tried = [f"web endpoint: {first.detail or _plain_words.said(first)}"]
        for how, send in (
            ("over the printer's websocket", lambda: self._rpc("printer.emergency_stop", timeout=self._STOP_WAIT_S)),
            ("with M112", self._send_m112),
        ):
            try:
                send()
            except PrinterError as exc:
                tried.append(f"{how}: {exc.detail or _plain_words.said(exc)}")
                continue
            if self._shut_down_within(self._STOP_WAIT_S):
                return PrintResult(success=True, message=f"Emergency stop triggered {how}; Klipper reports it is shut down.")
            # Not read back as stopped: the next way is tried, and only all of them failing is a failure
            tried.append(f"{how}: sent, Klipper not read back as shut down")
        raise PrinterError(
            "Kiln could not confirm the printer stopped: it tried every way of stopping it Kiln knows. "
            "Use the printer's own stop control or switch it off now.",
            cause=first,
            code="STOP_NOT_CONFIRMED",
            detail="; ".join(tried),
        )

    def _shut_down_within(self, seconds: float) -> bool:
        """Whether Klipper reads back as ``shutdown`` within *seconds*."""
        deadline = time.monotonic() + seconds
        while True:
            if self._klippy_state() == "shutdown":
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def _send_m112(self) -> None:
        """``M112`` through Moonraker's G-code endpoint; an unanswered send counts as sent."""
        try:
            self._session.post(
                self._url("/printer/gcode/script"), params={"script": "M112"}, timeout=self._STOP_WAIT_S,
            )
        except ConnectTimeout as exc:
            raise PrinterError("M112 could not be sent.", cause=exc, detail="M112: no connection") from exc
        except Timeout:
            return
        except RequestException as exc:
            raise PrinterError("M112 could not be sent.", cause=exc, detail=f"M112: {_plain_words.said(exc)}") from exc

    def _klippy_state(self) -> str | None:
        """Klipper's state from ``/printer/info``, or ``None`` when it cannot be read."""
        try:
            response = self._session.get(self._url("/printer/info"), timeout=self._STOP_WAIT_S)
            state = _safe_get(response.json(), "result", "state", default=None)
        except (RequestException, ValueError):
            return None
        return state if isinstance(state, str) else None

    def _rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout: float = 5.0) -> Any:
        """One JSON-RPC call over Moonraker's websocket, for what it serves there only.
        Returns the call's ``result``; raises :class:`PrinterError` when the call
        cannot be made, errors, or gets no answer within *timeout* seconds."""
        url = _websocket_url(self._host)
        headers = {"X-Api-Key": self._api_key} if self._api_key else {}
        call_id = secrets.randbelow(2**31)
        try:
            ws = _open_rpc_socket(url, headers=headers, timeout=timeout, verify=bool(self._session.verify))
        except Exception as exc:  # noqa: BLE001 -- any failure to connect is a call not made
            raise PrinterError(
                "Kiln couldn't open the printer's websocket.",
                cause=exc,
                detail=f"{method}: {_plain_words.said(exc)}",
                code=_WEBSOCKET_UNREACHABLE,
            ) from exc
        try:
            ws.send(_json.dumps({"jsonrpc": "2.0", "method": method, "params": params or {}, "id": call_id}))
            deadline = time.monotonic() + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                try:
                    reply = _json.loads(ws.recv(timeout=remaining))
                except TimeoutError:
                    break
                except ValueError:
                    continue
                if not isinstance(reply, dict) or reply.get("id") != call_id:
                    continue
                if "error" in reply:
                    error = reply.get("error")
                    said = _safe_get(reply, "error", "message", default="") if isinstance(error, dict) else str(error)
                    said = _unwrapped_message(str(said))[:300]
                    raise PrinterError(
                        f"The printer refused it: {fence(said) if said else 'it gave no reason'}.",
                        detail=f"{method}: {str(error)[:300]}",
                    )
                return reply.get("result")
            raise PrinterError("The printer did not answer over its websocket.", detail=f"{method}: no reply in {timeout:g}s")
        except PrinterError:
            raise
        except Exception as exc:  # noqa: BLE001 -- a dropped socket is a call with no answer
            raise PrinterError(
                "The printer's websocket closed before it answered.", cause=exc, detail=f"{method}: {_plain_words.said(exc)}",
            ) from exc
        finally:
            with contextlib.suppress(Exception):
                ws.close()

    def pause_print(self) -> PrintResult:
        """Pause the currently running print job."""
        self._post("/printer/print/pause")
        return PrintResult(success=True, message="Print paused.")

    def _resume_print_impl(self) -> PrintResult:
        """Resume a previously paused print job."""
        self._post("/printer/print/resume")
        return PrintResult(success=True, message="Print resumed.")

    # ------------------------------------------------------------------
    # PrinterAdapter -- temperature control
    # ------------------------------------------------------------------

    def set_tool_temp(self, target: float) -> CommandVerdict:
        """Set the hotend (extruder) target temperature in degrees Celsius."""
        self._validate_temp(target, 300.0, "Hotend")
        self._send_gcode(f"M104 S{int(target)}")
        return self._script_accepted(f"Hotend target {int(target)}°C")

    def set_bed_temp(self, target: float) -> CommandVerdict:
        """Set the heated-bed target temperature in degrees Celsius."""
        self._validate_temp(target, 130.0, "Bed")
        self._send_gcode(f"M140 S{int(target)}")
        return self._script_accepted(f"Bed target {int(target)}°C")

    # ------------------------------------------------------------------
    # PrinterAdapter -- G-code
    # ------------------------------------------------------------------

    def clear_error(self) -> PrintResult:
        """Clear a Klipper shutdown/error state with ``FIRMWARE_RESTART``."""
        self._post("/printer/firmware_restart")
        return PrintResult(
            success=True,
            message=(
                "Sent FIRMWARE_RESTART. Re-read `printer_status` to confirm "
                "Klipper came back ready."
            ),
        )

    #: Where Klipper states which axes are homed.
    _homed_axes_field = "toolhead.homed_axes"

    def _query_homed_axes(self) -> set[str] | None:
        """Klipper's own word: ``toolhead.homed_axes`` (``"xyz"``, or fewer)."""
        payload = self._get_json("/printer/objects/query", params={"toolhead": "homed_axes"})
        raw = payload.get("result", {}).get("status", {}).get("toolhead", {}).get("homed_axes")
        if not isinstance(raw, str):
            return None
        return {c.upper() for c in raw if c.upper() in "XYZ"}

    def _read_homed_axes(self) -> set[str] | None:
        """The confirm-after-homing read: a failed query reads as "not confirmed"."""
        try:
            return self._query_homed_axes()
        except PrinterError:
            return None

    def homed_axes_now(self) -> set[str] | None:
        """A fresh ``toolhead.homed_axes`` read, lowercase; raises on a failed read."""
        axes = self._query_homed_axes()
        return None if axes is None else {c.lower() for c in axes}

    #: Where a maker's own factory settings state the bed size, as Klipper
    #: serves them: the variables of this macro, read live.
    _FACTORY_BED_MACRO = "gcode_macro product_param"
    _FACTORY_BED_FIELDS = ("bed_size_x", "bed_size_y", "bed_size_z")

    def factory_bed_size_mm(self) -> tuple[float, float, float] | None:
        """The bed size the printer's own factory settings state, in mm, or ``None``.

        Read live from the printer every call.  ``None`` when the printer
        states none, a value is not a plain positive number, or the read
        fails.  Never raises.
        """
        try:
            payload = self._get_json(
                "/printer/objects/query",
                params={self._FACTORY_BED_MACRO: ",".join(self._FACTORY_BED_FIELDS)},
            )
        except PrinterError:
            return None
        block = _safe_get(payload, "result", "status", self._FACTORY_BED_MACRO, default=None)
        if not isinstance(block, dict):
            return None
        sizes: list[float] = []
        for field in self._FACTORY_BED_FIELDS:
            value = block.get(field)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < float(value) <= 2000:
                return None
            sizes.append(float(value))
        return (sizes[0], sizes[1], sizes[2])

    def _z_lifts_before_home(self) -> bool | None:
        """Whether the owner configured ``[safe_z_home]`` -- read off the printer."""
        try:
            payload = self._get_json("/printer/objects/query", params={"configfile": "settings"})
        except PrinterError:
            return None
        settings = payload.get("result", {}).get("status", {}).get("configfile", {}).get("settings")
        if not isinstance(settings, dict):
            return None
        return "safe_z_home" in settings

    def send_gcode(self, commands: list[str]) -> CommandVerdict:
        """Send G-code commands to Klipper via Moonraker."""
        script = "\n".join(self._gcode_lines(commands))
        self._send_gcode(script)
        return self._script_accepted(f"{len(commands)} G-code line(s)")

    @staticmethod
    def _script_accepted(what: str) -> CommandVerdict:
        """The verdict for a script Moonraker answered ``ok`` to."""
        return CommandVerdict.accepted_only(
            f"{what}: Moonraker accepted the script and Klipper did not "
            "report an error. The resulting state is not read back on this "
            "call — read printer_status to confirm.",
            corroboration="moonraker_ok",
        )

    # ------------------------------------------------------------------
    # Fan control
    # ------------------------------------------------------------------

    def set_fan(self, node: str, percent: int) -> CommandVerdict:
        """Set the part-cooling fan speed via ``M106``/``M107`` G-code."""
        speed = self._validate_part_fan(node, percent)
        self._send_gcode(f"M106 S{speed}" if speed else "M107")
        return self._script_accepted(f"part fan {int(percent)}%")

    def skip_objects(self, object_names: list[str]) -> CommandVerdict:
        """Abandon named objects on a live Klipper multi-object print."""
        names = [str(n).strip() for n in (object_names or []) if str(n).strip()]
        if not names:
            raise PrinterError("`skip_objects` requires at least one object name.")
        return self.send_gcode([f"EXCLUDE_OBJECT NAME={n}" for n in names])

    # ------------------------------------------------------------------
    # PrinterAdapter -- calibration
    # ------------------------------------------------------------------

    _CALIBRATION_MACROS: dict[str, str] = {
        "bed_leveling": "BED_MESH_CALIBRATE",
        "vibration": "SHAPER_CALIBRATE",
    }


    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    # : Macro names a Klipper config commonly defines for filament work
    _FILAMENT_MACROS: dict[str, tuple[str, ...]] = {
        "load": ("LOAD_FILAMENT", "M701"),
        "unload": ("UNLOAD_FILAMENT", "M702"),
    }

    def _done_by_the_printer(self, action: str) -> str | None:
        """What a person is told where a filament box is on the printer; raises where it lists one and does not say."""
        from kiln.printers.creality import _box_slots

        try:
            objects = _safe_get(self._get_json("/printer/objects/list"), "result", "objects", default=None)
        except PrinterError:
            if action == "purge":
                raise
            return None  # A load or unload asks again before anything is sent
        if not isinstance(objects, list) or "box" not in objects:
            return None
        try:
            status = _safe_get(
                self._get_json("/printer/objects/query", params={"box": "", "toolhead": "estimated_print_time"}),
                "result", "status", default={},
            )
        except PrinterError as exc:
            raise PrinterError(_BOX_NOT_READ, cause=exc, detail=exc.detail) from exc
        if not isinstance(_safe_get(status, "box", default=None), dict):
            raise PrinterError(_BOX_NOT_READ)
        if _box_slots(status):
            return _BOX_FEEDS_IT[action]
        running_s = _safe_get(status, "toolhead", "estimated_print_time", default=None)
        if isinstance(running_s, (int, float)) and running_s < _BOX_FOUND_BY_S:
            raise PrinterError(_BOX_NOT_READ)
        return None

    def _refuse_if_multi_material(self, action: str) -> None:
        """Refuse when a unit owns the filament path, or when Kiln cannot tell."""
        from kiln.multi_material import (
            KIND_AFC,
            KIND_QIDI_BOX,
            KIND_TOOL_CHANGER,
            KIND_UNKNOWN,
            multi_material_status,
        )

        status = multi_material_status(self)
        if status.kind == KIND_TOOL_CHANGER:
            # Heads with their own feeders: the filament path is left to the printer
            if self._has_own_feeders():
                raise FilamentHandlingUnsupported(
                    f"This printer feeds each of its {status.num_slots} heads with its own feeders, so Kiln "
                    f"won't {action} filament by turning the head's motor: it would fight them. "
                    f"Use the printer's screen to {action} filament."
                )
            return
        if status.kind == KIND_QIDI_BOX:
            raise FilamentHandlingUnsupported(
                f"Kiln did not {action} filament: this printer feeds and cuts its filament itself, through its "
                f"QIDI Box. Nothing was heated or moved. Use the printer's own screen to {action} filament."
            )
        if status.kind == KIND_AFC:
            raise FilamentHandlingUnsupported(
                f"AFC owns the filament path on this printer, so Kiln did not {action} filament: turning the "
                "extruder from here would fight it. Nothing was heated or moved. Use AFC's own commands from the "
                "printer's console: `TOOL_LOAD LANE=lane1`, with your lane's name, or `TOOL_UNLOAD`."
            )
        if status.detected:
            raise FilamentHandlingUnsupported(
                f"{status.label} owns the filament path on this printer, so an "
                f"extruder-driven {action} from Kiln would fight it. Use the "
                "unit's own commands (Happy-Hare: MMU_LOAD / MMU_UNLOAD, "
                "MMU_EJECT to eject fully, MMU_SELECT_TOOL / MMU_CHANGE_TOOL) "
                "from the printer's console for now; Kiln's MMU-aware routing "
                "is a separate change."
            )
        if status.kind == KIND_UNKNOWN:
            raise FilamentHandlingUnsupported(
                "Kiln could not read whether a multi-material unit owns the "
                f"filament path on this printer, so it is refusing the {action} "
                "rather than risk driving the extruder against a unit mid-move. "
                "Check that Moonraker is reachable and try again."
            )
        if self._done_by_the_printer("purge"):  # Asked as a purge asks: a missed answer stops it here
            raise FilamentHandlingUnsupported(_BOX_FEEDS_IT[action])

    def _has_own_feeders(self) -> bool:
        """Whether Klipper configures feeders of the printer's own (``filament_feed`` objects)."""
        try:
            listing = self._get_json("/printer/objects/list")
        except PrinterError:
            return True  # Cannot tell: refuse rather than risk fighting a feeder
        objects = _safe_get(listing, "result", "objects", default=[])
        return isinstance(objects, list) and any(
            isinstance(o, str) and (o == _OWN_FEEDER_OBJECT or o.startswith(f"{_OWN_FEEDER_OBJECT} "))
            for o in objects
        )

    def _klipper_commands(self) -> set[str]:
        """Every command / macro name Klipper reports it knows."""
        try:
            data = self._get_json("/printer/gcode/help")
        except PrinterError:
            return set()
        result = data.get("result", data)
        return {str(k).upper() for k in result} if isinstance(result, dict) else set()

    def read_nozzle_setting(self) -> NozzleSetting | None:
        """Klipper's own nozzle setting, from the configuration it is running."""
        try:
            payload = self._get_json("/printer/objects/query", params={"configfile": "settings"})
        except PrinterError:
            return None
        settings = _safe_get(payload, "result", "status", "configfile", "settings", default={}) or {}
        extruder = settings.get("extruder") if isinstance(settings, dict) else None
        diameter: float | None = None
        if isinstance(extruder, dict):
            try:
                diameter = float(extruder.get("nozzle_diameter"))
            except (TypeError, ValueError):
                diameter = None
        material: str | None = None
        for section, body in settings.items():
            if str(section).casefold() == "gcode_macro kiln_nozzle" and isinstance(body, dict):
                word = str(body.get("variable_material") or "").strip().strip("'\"")
                material = word or None
                break
        if diameter is None and material is None:
            return None
        return NozzleSetting(
            material=material,
            diameter_mm=diameter,
            source="klipper_configfile",
            firmware_version=self._software_version(),
        )

    def read_machine_identity(self) -> MachineIdentity | None:
        """The serial of the computer running Klipper, from Moonraker's host info."""
        try:
            payload = self._get_json("/machine/system_info")
        except PrinterError:
            return None
        raw = _safe_get(payload, "result", "system_info", "cpu_info", "serial_number", default="")
        value = str(raw or "").strip()
        if not value:
            return None
        return MachineIdentity(
            value=value,
            source="moonraker_system_info.cpu_info.serial_number",
            kind="host_board_serial",
        )

    def _software_version(self) -> str | None:
        """Klipper's ``software_version`` from ``/printer/info``, or ``None``."""
        try:
            info = self._get_json("/printer/info")
        except PrinterError:
            return None
        version = str(_safe_get(info, "result", "software_version", default="") or "").strip()
        return version or None

    def reported_firmware_version(self) -> str | None:
        """Klipper's own version line (``/printer/info`` software_version).

        The line Klipper gave the last time Kiln read its info, which Kiln does
        each time it reads the printer's state; asked for only when Kiln has
        not read its info yet.
        """
        if getattr(self, "_info_read", False):
            return getattr(self, "_held_version", None)
        return self._software_version()

    def get_tool_position(self) -> dict[str, float] | None:
        """Where the head is now."""
        try:
            data = self._get_json("/printer/objects/query", params={"motion_report": "live_position"})
        except PrinterError:
            return None
        raw = _safe_get(data, "result", "status", "motion_report", "live_position", default=None)
        if not isinstance(raw, (list, tuple)) or len(raw) < 3:
            return None
        try:
            out = {"x": float(raw[0]), "y": float(raw[1]), "z": float(raw[2])}
            if len(raw) >= 4 and raw[3] is not None:
                out["e"] = float(raw[3])
        except (TypeError, ValueError):
            return None
        return out

    def _klipper_can_extrude(self) -> tuple[str, str] | None:
        """Klipper's own ``extruder.can_extrude`` — a real signal, read after heating."""
        try:
            data = self._get_json("/printer/objects/query", params={"extruder": ""})
        except PrinterError as exc:
            cause = f"{exc} {getattr(exc, 'detail', '') or ''}"
            if "404" in cause:
                return None
            return f"could not read the extruder object ({_plain_words.said(exc)})", "moonraker_query_failed"
        ext = _safe_get(data, "result", "status", "extruder", default={}) or {}
        if ext.get("can_extrude") is False:
            temp = ext.get("temperature")
            return (
                "Klipper reports extruder.can_extrude=false"
                + (f" at {temp:g}°C" if isinstance(temp, (int, float)) else "")
                + " — below its min_extrude_temp, so it would drop the move.",
                "klipper_can_extrude",
            )
        return None

    def _macro_filament_op(self, plan: FilamentOpPlan, macro: str) -> FilamentOpResult:
        """Heat, wait for the thermistor, run the config's own macro."""
        try:
            self.set_tool_temp(plan.temperature)
        except PrinterError as exc:
            return FilamentOpResult(
                success=False, action=plan.action,
                message=f"Kiln couldn't set the hotend to {plan.temperature:g}°C: {_plain_words.said(exc)}.",
                extrusion_verified=False, verification_source="heater_command_rejected",
                error_hint=str(exc), slot=plan.slot, material=plan.material,
                temperature=plan.temperature,
            )
        reached, reading = self._wait_for_hotend(plan.temperature)
        if not reached:
            return FilamentOpResult(
                success=False, action=plan.action,
                message=(
                    f"The hotend did not reach {plan.temperature:g}°C before the "
                    f"{macro} macro would have run (last reading {reading!r}). "
                    "Nothing was moved."
                ),
                extrusion_verified=False, verification_source="thermistor",
                slot=plan.slot, material=plan.material, temperature=plan.temperature,
                details={"last_hotend_reading": reading},
            )
        try:
            self._send_gcode(macro)
        except PrinterError as exc:
            return FilamentOpResult(
                success=False, action=plan.action,
                message=f"Klipper rejected {macro}: {_plain_words.said(exc)}.",
                extrusion_verified=False, verification_source="firmware_rejected_move",
                error_hint=str(exc), slot=plan.slot, material=plan.material,
                temperature=plan.temperature, details={"macro": macro},
            )
        return FilamentOpResult(
            success=True, action=plan.action,
            message=(
                f"Hotend at {reading:g}°C; Klipper accepted the {macro} macro from "
                "this printer's own config. Klipper reports no flow sensor, so "
                "whether filament actually moved is not something Kiln can "
                "confirm — check the extruder."
            ),
            extrusion_verified=None, verification_source="command_accepted_only",
            slot=plan.slot, material=plan.material, temperature=plan.temperature,
            details={"macro": macro, "hotend_reading": reading, "mechanism": "klipper_macro"},
        )

    def _load_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        self._refuse_if_multi_material("load")
        known = self._klipper_commands()
        for macro in self._FILAMENT_MACROS["load"]:
            if macro in known:
                return self._macro_filament_op(plan, macro)
        return self._gcode_filament_move(
            plan,
            signed_length_mm=float(plan.length_mm or DEFAULT_LOAD_LENGTH_MM),
            mechanism="moonraker_gcode_script",
            pre_move_check=self._klipper_can_extrude,
        )

    def _unload_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        self._refuse_if_multi_material("unload")
        known = self._klipper_commands()
        for macro in self._FILAMENT_MACROS["unload"]:
            if macro in known:
                return self._macro_filament_op(plan, macro)
        return self._gcode_filament_move(
            plan,
            signed_length_mm=-float(plan.length_mm or DEFAULT_UNLOAD_LENGTH_MM),
            mechanism="moonraker_gcode_script",
            pre_move_check=self._klipper_can_extrude,
        )

    def _purge_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        return self._gcode_filament_move(
            plan,
            signed_length_mm=float(plan.length_mm or DEFAULT_PURGE_LENGTH_MM),
            mechanism="moonraker_gcode_script",
            pre_move_check=self._klipper_can_extrude,
        )

    def run_calibration(self, *, options: list[str] | None = None) -> PrintResult:
        """Run calibration routines via Klipper G-code macros."""
        if options is None:
            options = ["bed_leveling"]

        # Resolve "all" shortcut.
        if "all" in options:
            macros = list(self._CALIBRATION_MACROS.values())
            description = "full calibration (bed leveling + vibration)"
        else:
            macros = []
            parts: list[str] = []
            for opt in options:
                macro = self._CALIBRATION_MACROS.get(opt)
                if macro is None:
                    valid = ", ".join(sorted(self._CALIBRATION_MACROS))
                    return PrintResult(
                        success=False,
                        message=(
                            f"Unknown calibration option {opt!r}. "
                            f"Valid options: {valid}, all"
                        ),
                    )
                macros.append(macro)
                parts.append(opt)
            description = " + ".join(parts) + " calibration"

        script = "\n".join(macros)
        self._send_gcode(script)
        return PrintResult(
            success=True,
            message=f"Started {description}. The printer will calibrate and return to idle.",
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- file deletion
    # ------------------------------------------------------------------

    def delete_file(self, file_path: str) -> bool:
        """Delete a G-code file from the Klipper host via Moonraker."""
        encoded = quote(file_path, safe="")
        self._request("DELETE", f"/server/files/gcodes/{encoded}")
        return True

    # ------------------------------------------------------------------
    # PrinterAdapter -- reading a print file back
    # ------------------------------------------------------------------

    def _printed_entry(self, file_name: str) -> dict[str, Any]:
        """The ``gcodes`` listing entry a start of *file_name* prints, found
        as Klipper finds it: two leading slashes dropped, then the exact
        path, else the one match apart from capital letters.  Raises
        :class:`PrinterError` when the listing fails or no single file
        matches."""
        wanted = str(file_name or "")
        for _ in range(2):
            if wanted.startswith("/"):
                wanted = wanted[1:]
        try:
            payload = self._get_json("/server/files/list", params={"root": "gcodes"})
        except PrinterError as exc:
            raise _read_back.read_failed(file_name, exc) from exc
        raw = _safe_get(payload, "result", default=[])
        printable = [
            entry
            for entry in (raw if isinstance(raw, list) else [])
            if isinstance(entry, dict) and isinstance(entry.get("path"), str) and _klipper_prints(entry["path"])
        ]
        for entry in printable:
            if entry["path"] == wanted:
                return entry
        folded = [entry for entry in printable if entry["path"].lower() == wanted.lower()]
        if len(folded) == 1:
            return folded[0]
        if folded:
            raise _read_back.read_failed(
                file_name,
                "more than one file on the printer has that name in different capital letters, "
                "so Kiln can't tell which one would print",
            )
        raise _read_back.read_failed(file_name, "the printer has no print file by that name")

    def read_print_file(self, file_name: str) -> bytes | None:
        """The bytes a start of *file_name* prints, downloaded from
        Moonraker's ``gcodes`` root with this session's API key.  Moonraker
        serves every file in that root, so this never answers ``None``."""
        path = self._printed_entry(file_name)["path"]
        cap = _read_back.READ_BACK_CAP_BYTES
        url = self._url(f"/server/files/gcodes/{quote(path, safe='/')}")
        try:
            response = self._session.get(url, stream=True, timeout=self._timeout)
        except RequestException as exc:
            raise _read_back.read_failed(file_name, exc) from exc
        try:
            if not response.ok:
                raise _read_back.read_failed(file_name, _download_refused(response.status_code))
            declared = str(response.headers.get("Content-Length") or "")
            if declared.isdigit() and int(declared) > cap:
                raise _read_back.too_big(file_name, cap)
            return _read_back.collect_capped(
                response.iter_content(chunk_size=_READ_BACK_CHUNK_BYTES), file_name, cap,
            )
        except RequestException as exc:
            raise _read_back.read_failed(file_name, exc) from exc
        finally:
            response.close()

    def print_file_identity(self, file_name: str) -> tuple[int | None, int | None] | None:
        """``(size, time stamp)`` of the file a start of *file_name* prints,
        from Moonraker's ``gcodes`` listing, which reads them off the disk at
        each call (the per-file metadata is the record of the last scan, and
        has none for a file not scanned yet).  ``None`` when the listing does
        not come through or no single file matches."""
        try:
            entry = self._printed_entry(file_name)
        except Exception:  # noqa: BLE001 -- an identity the printer did not give is none
            return None
        size = entry.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            size = None
        stamp = _read_back.unix_time(entry.get("modified"))
        if size is None and stamp is None:
            return None
        return size, stamp

    # ------------------------------------------------------------------
    # PrinterAdapter -- copying the printer's own files (read-only)
    # ------------------------------------------------------------------

    @staticmethod
    def _fetch_place(where: dict[str, Any]) -> tuple[str, str]:
        """``(root, path)`` *where* names, made plain."""
        root = where.get("root") if isinstance(where, dict) else None
        if not isinstance(root, str) or not _ROOT_NAME.fullmatch(root):
            raise PrinterError("the place it names on the printer is not a plain path", code="FETCH_PATH_REFUSED")
        return root, "/".join(where_parts(where.get("path") or ""))

    def list_folder(self, where: dict[str, Any]) -> list[FolderEntry] | None:
        """The files Moonraker lists under a root, inside ``where["path"]`` when it names a folder."""
        root, folder = self._fetch_place(where)
        found = _safe_get(self._get_json("/server/files/list", params={"root": root}), "result", default=[])
        prefix = f"{folder}/" if folder else ""
        entries: list[FolderEntry] = []
        for item in found if isinstance(found, list) else []:
            path = item.get("path") if isinstance(item, dict) else None
            if not isinstance(path, str) or not path.startswith(prefix) or path == prefix:
                continue
            size = item.get("size")
            size = size if isinstance(size, int) and not isinstance(size, bool) else None
            entries.append(FolderEntry(path[len(prefix):], size, False, {"root": root, "path": path}))
        return entries

    def _download(self, where: dict[str, Any]) -> requests.Response:
        """The streamed answer to a download of the file *where* names; anything but the file raises."""
        root, path = self._fetch_place(where)
        if not path:
            raise PrinterError("the place it names is a folder, not a file", code="FETCH_PATH_REFUSED")
        url = self._url(f"/server/files/{root}/{quote(path, safe='/')}")
        try:
            response = self._session.get(url, stream=True, timeout=self._timeout)
        except RequestException as exc:
            raise PrinterError(f"Kiln couldn't reach Moonraker: {_plain_words.said(exc)}.", cause=exc) from exc
        if not response.ok:
            response.close()
            raise PrinterError(f"Kiln couldn't read that file: {_download_refused(response.status_code)}.")
        return response

    def read_small_file(self, where: dict[str, Any], max_bytes: int) -> bytes | None:
        """The first *max_bytes* of a file under one of Moonraker's roots."""
        response = self._download(where)
        try:
            return head_of(response.iter_content(chunk_size=max(1, min(max_bytes, 64 * 1024))), max_bytes)
        except RequestException as exc:
            raise PrinterError("Kiln couldn't read that file: the download from Moonraker broke off.", cause=exc) from exc
        finally:
            response.close()

    def fetch_file(self, where: dict[str, Any], out: BinaryIO, max_bytes: int) -> int | None:
        """Write a file under one of Moonraker's roots to *out*."""
        response = self._download(where)
        try:
            declared = str(response.headers.get("Content-Length") or "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise over_cap()
            return write_capped(response.iter_content(chunk_size=_READ_BACK_CHUNK_BYTES), out, max_bytes)
        except RequestException as exc:
            raise PrinterError("Kiln couldn't copy that file: the download from Moonraker broke off.", cause=exc) from exc
        finally:
            response.close()

    # ------------------------------------------------------------------
    # PrinterAdapter -- webcam snapshot
    # ------------------------------------------------------------------

    def _listed_webcams(self) -> list[Any]:
        """The cameras in Moonraker's webcam list; none when this Moonraker keeps no such list."""
        try:
            payload = self._get_json("/server/webcams/list")
        except PrinterError as exc:
            if getattr(exc, "http_status", None) != 404:
                raise
            return []
        webcams = _safe_get(payload, "result", "webcams", default=[])
        return webcams if isinstance(webcams, list) else []

    def get_snapshot(self) -> bytes | None:
        """A picture from the first camera in Moonraker's webcam list: its still
        address, else the first frame of its video.  With none listed: the
        printer's own camera folder, then the video address it serves outside
        the list.  Only reading the list asks the printer; a failure after it
        is a :class:`CameraStreamError`.
        """
        try:
            webcams = self._listed_webcams()
            if not webcams:
                still = self._camera_folder_still()
                if still is not None:
                    return still
                still = self._unlisted_camera_still()
                if still is not None:
                    return still
                raise CameraStreamError(
                    "No webcams configured in Moonraker. Add a webcam via Moonraker's webcam configuration.",
                    code=NO_WEBCAM,
                )

            cam = webcams[0] if isinstance(webcams[0], dict) else {}
            address = (
                cam.get("snapshot_url")
                or cam.get("urlSnapshot")
                or cam.get("stream_url")
                or cam.get("urlStream")
            )
            if not address:
                raise CameraStreamError(
                    "The printer's camera is set up without an address, so Kiln can't get its picture. "
                    "Add the camera's address on the printer's own web page, then try again.",
                    code=CAMERA_UNREACHABLE,
                    detail="the first entry of Moonraker's webcam list has no snapshot or stream address",
                )
            listed = str(address)
            places = self._camera_places(listed)
            if len(places) == 1:
                return self._picture_at(places[0], timeout=10)
            return self._picture_at_one_of(places, listed)
        except PrinterError:
            raise
        except Exception as exc:
            raise _camera_trouble(exc) from exc

    def _camera_places(self, listed: str) -> list[str]:
        """Every address the camera listed as *listed* can answer at, the likeliest first.

        One that names no machine is on the printer, at its web page's port and
        not at Moonraker's own; one that names ``localhost`` is on it too.  A
        printer saved with an ``https`` address is asked over ``https`` only.
        """
        if names_a_machine(listed):
            return [from_here(listed, self._host)]
        try:
            home = urlsplit(self._host)
            home_port = home.port
        except ValueError:  # an address nothing can read: asked as it is, and said by whoever reads it
            return [f"{self._host}/{listed.lstrip('/')}"]
        printer = in_an_address(home.hostname)
        path = f"/{listed.lstrip('/')}"
        beside_moonraker = f"{self._host}{path}"
        if home_port in (None, 443, *_PAGE_PORTS):
            return [beside_moonraker]  # saved by its web page's address, with the camera and Moonraker both behind it
        if home.scheme == "https":
            pages = [f"https://{printer}{path}"]
        else:
            pages = [f"http://{printer}{path}" if port == 80 else f"http://{printer}:{port}{path}" for port in _PAGE_PORTS]
        places = [*pages, beside_moonraker] if home_port in _MOONRAKER_OWN_PORTS else [beside_moonraker, *pages]
        if (found := self._camera_found.get(listed)) in places:
            places.insert(0, found)
        return list(dict.fromkeys(places))

    @staticmethod
    def _in_turn(places: list[str]) -> Iterator[str]:
        """*places* one after another, until looking has taken long enough."""
        began = time.monotonic()
        for place in places:
            yield place
            if time.monotonic() - began > _LISTED_CAMERA_SEARCH_S:
                return

    def _picture_at_one_of(self, places: list[str], listed: str) -> bytes:
        """The picture from the first of *places* that has one; with none, the first one's reason."""
        first: PrinterError | None = None
        asked: list[str] = []
        for address in self._in_turn(places):
            try:
                picture = self._picture_at(address, timeout=(_LISTED_CAMERA_CONNECT_S, 10))
                if not picture or picture_kind(picture) is None:
                    raise CameraStreamError(_ANSWERED_WITH_NO_PICTURE, code=CAMERA_REFUSED, detail="what it sent is no picture")
            except (PrinterError, RequestException) as exc:
                trouble = _camera_trouble(exc)
                asked.append(f"{urlsplit(address).netloc.rpartition('@')[2]}: {trouble.detail}")
                first = first or trouble
            else:
                self._camera_found[listed] = address
                return picture
        self._camera_found.pop(listed, None)
        assert first is not None
        reason = f"{first}{_ONLY_SECURE_PLACES}" if places[0].startswith("https://") else str(first)
        raise CameraStreamError(reason, code=first.code or CAMERA_UNREACHABLE, detail="; ".join(asked))

    def _camera_get(self, address: str, *, timeout: float | tuple[float, float]) -> requests.Response:
        """A streamed GET of a camera address, its key and redirects kept to Moonraker's own origin."""
        home = camera_request(self._host).origin
        first: tuple[str, str, int | None] | None = None
        for _hop in range(_CAMERA_REDIRECTS + 1):
            asked = camera_request(address, self._camera_session)
            if first is None:
                first = asked.origin
            elif asked.origin != first:
                raise CameraStreamError(
                    "The webcam's address sent Kiln to another machine, so Kiln did not follow it. "
                    "Check the webcam's address in Moonraker's webcam configuration.",
                    code=CAMERA_REFUSED,
                    detail=f"{redact_url_credentials(address)} is off the first address's origin",
                )
            if self._api_key and asked.origin == home and not asked.has_login:
                asked.request.headers["X-Api-Key"] = self._api_key
            response = self._camera_session.send(
                asked.request, stream=True, timeout=timeout, allow_redirects=False
            )
            if getattr(response, "is_redirect", False) is not True:
                return response
            location = str(response.headers.get("Location") or "")
            response.close()
            address = urljoin(asked.request.url, location)
        raise CameraStreamError(
            "The webcam's address kept sending Kiln elsewhere, so Kiln stopped. "
            "Check the webcam's address in Moonraker's webcam configuration.",
            code=CAMERA_REFUSED,
            detail=f"more than {_CAMERA_REDIRECTS} redirects, last {redact_url_credentials(address)}",
        )

    def _picture_at(self, address: str, *, timeout: float | tuple[float, float]) -> bytes | None:
        """The picture at a camera address: a still, or a video stream's first frame, read within a bound."""
        response = self._camera_get(address, timeout=timeout)
        try:
            if not response.ok:
                raise CameraStreamError(
                    _ANSWERED_WITH_NO_PICTURE,
                    code=CAMERA_REFUSED,
                    detail=f"HTTP {response.status_code} at the camera's address",
                )
            content_type = str(response.headers.get("Content-Type") or "")
            picture = picture_from_answer(response.iter_content(_CAMERA_CHUNK_BYTES), content_type)
        finally:
            response.close()
        if picture is None:
            raise CameraStreamError(
                "The webcam's video sent no picture in time. Check that the webcam service is running.",
                code=CAMERA_UNREACHABLE,
                detail=f"{redact_url_credentials(address)}: no whole picture within the read bound ({content_type})",
            )
        return picture or None

    def _unlisted_camera_still(self) -> bytes | None:
        """A picture from the video address the printer serves outside the webcam list; ``None`` when it does not answer."""
        if not self._unlisted_camera:
            return None
        try:
            return self._picture_at(self._unlisted_camera, timeout=(_UNLISTED_CAMERA_CONNECT_S, 10))
        except (PrinterError, RequestException):
            logger.debug("No picture at the unlisted camera address", exc_info=True)
            return None

    def _unlisted_stream_url(self) -> str | None:
        """The video address the printer serves outside the webcam list, when it answers as a video stream."""
        return self._unlisted_camera if self._unlisted_camera and self._is_video(self._unlisted_camera) else None

    def _is_video(self, address: str) -> bool:
        """Whether *address* answers as a video stream, read from how its answer starts."""
        try:
            response = self._camera_get(address, timeout=(_UNLISTED_CAMERA_CONNECT_S, 5))
        except (PrinterError, RequestException):
            return False
        try:
            content_type = str(response.headers.get("Content-Type") or "").lower()
            return bool(response.ok) and content_type.startswith("multipart/")
        finally:
            response.close()

    def _camera_still_modified(self) -> float | None:
        """When the camera folder's still was last written; ``0.0`` with no still yet, ``None`` with no folder."""
        try:
            listing = self._get_json("/server/files/list", params={"root": _CAMERA_ROOT})
        except PrinterError:
            return None
        entries = _safe_get(listing, "result", default=None)
        if not isinstance(entries, list):
            return None
        for entry in entries:
            if isinstance(entry, dict) and entry.get("path") == _CAMERA_STILL:
                modified = entry.get("modified")
                return float(modified) if isinstance(modified, (int, float)) and not isinstance(modified, bool) else 0.0
        return 0.0

    def _camera_folder_still(self) -> bytes | None:
        """The camera folder's still, only once it is rewritten after Kiln asks; ``None`` with no such still."""
        before = self._camera_still_modified()
        if before is None:
            return None
        asked = "camera service answered"
        try:
            self._rpc("camera.start_monitor", dict(_CAMERA_START), timeout=_CAMERA_ASK_WAIT_S)
        except PrinterError as exc:
            if exc.code == _WEBSOCKET_UNREACHABLE:
                raise PrinterError(
                    "Kiln couldn't ask the printer's camera for a new picture, so it won't show an old one "
                    "as the plate now. Check the printer is on and on this network, then try again.",
                    detail=exc.detail,
                ) from exc
            # Answered or not, the still is watched
            asked = f"camera service: {exc.detail or _plain_words.said(exc)}"
        deadline = time.monotonic() + _CAMERA_FRESH_WAIT_S
        after = before
        while after <= before and time.monotonic() < deadline:
            time.sleep(0.5)
            after = self._camera_still_modified() or before
        if after <= before:
            raise PrinterError(
                "The printer's camera picture did not update when Kiln asked for a new one, so Kiln "
                "won't show it as the plate as it is now. Check the camera on the printer's screen, then try again.",
                detail=f"{_CAMERA_ROOT}/{_CAMERA_STILL} modified {before} unchanged after {_CAMERA_FRESH_WAIT_S:g}s; {asked}",
            )
        picture = self._picture_at(self._url(f"/server/files/{_CAMERA_ROOT}/{_CAMERA_STILL}?t={after}"), timeout=10)
        if not picture or not picture.startswith(b"\xff\xd8"):
            raise PrinterError(
                "The printer's camera picture could not be read.",
                detail=f"{len(picture or b'')} bytes, not a JPEG",
            )
        return picture

    # ------------------------------------------------------------------
    # PrinterAdapter -- webcam streaming
    # ------------------------------------------------------------------

    def get_stream_url(self) -> str | None:
        """Discover and return the MJPEG stream URL from Moonraker."""
        try:
            webcams = self._listed_webcams()
            if not webcams:
                return self._unlisted_stream_url()

            cam = webcams[0]
            stream_url = cam.get("stream_url") or cam.get("urlStream")
            if not stream_url:
                return None

            listed = str(stream_url)
            places = self._camera_places(listed)
            if len(places) == 1:
                return places[0]
            answers = next((place for place in self._in_turn(places) if self._is_video(place)), None)
            if answers is not None:
                self._camera_found[listed] = answers
            return answers or places[0]
        except Exception:
            logger.debug("Webcam stream URL discovery failed", exc_info=True)
            return None

    camera_check_ids: ClassVar[tuple[str, ...]] = ("moonraker_webcam_list",)

    def camera_probes(self) -> list[Any]:
        """The stream address Moonraker's own webcam list names, to check."""
        from kiln.camera_check import CameraProbe

        ask = type(self).get_stream_url
        while getattr(ask, "_kiln_camera_wrapped", False) and hasattr(ask, "__wrapped__"):
            ask = ask.__wrapped__
        url = ask(self)
        if not url:
            return []
        return [
            CameraProbe(
                "moonraker_webcam_list",
                url,
                "The stream address the printer's own Moonraker webcam list reports "
                "(GET /server/webcams/list, stream_url), as configured on the printer. "
                "Source: the printer's own API.",
            )
        ]

    # ------------------------------------------------------------------
    # PrinterAdapter -- filament sensor
    # ------------------------------------------------------------------

    def get_filament_status(self) -> dict[str, Any] | None:
        """Query Klipper for filament runout sensor status via Moonraker."""
        try:
            listing = self._get_json("/printer/objects/list")
            objects = _safe_get(listing, "result", "objects", default=[])
            if not isinstance(objects, list):
                return None

            names = [
                obj
                for obj in objects
                if isinstance(obj, str)
                and any(obj == t or obj.startswith(f"{t} ") for t in _FILAMENT_SENSOR_TYPES)
            ]
            if not names:
                return None

            payload = self._get_json(
                "/printer/objects/query",
                params=dict.fromkeys(names, ""),
            )
            status = _safe_get(payload, "result", "status", default={})
            if not isinstance(status, dict):
                return None

            # Klipper reports per sensor: enabled (bool), filament_detected (bool)
            sensors: list[dict[str, Any]] = []
            for name in names:
                data = status.get(name)
                if isinstance(data, dict) and data:
                    sensors.append(
                        {
                            "name": name,
                            "detected": bool(data.get("filament_detected", False)),
                            "enabled": bool(data.get("enabled", False)),
                        }
                    )
            if not sensors:
                return None

            considered = [s for s in sensors if s["enabled"]] or sensors

            detected = all(s["detected"] for s in considered)
            primary = next((s for s in considered if not s["detected"]), considered[0])

            return {
                "detected": detected,
                "sensor_enabled": any(s["enabled"] for s in sensors),
                "sensor_name": primary["name"],
                "source": f"klipper_{primary['name'].split()[0]}",
                "sensors": sensors,
            }
        except Exception:
            logger.debug("Filament sensor query failed", exc_info=True)
            return None

    # ------------------------------------------------------------------
    # PrinterAdapter -- multi-material (read-only)
    # ------------------------------------------------------------------

    def spool_on_the_feed(self) -> dict[str, Any] | None:
        """The spool active in Spoolman, on a Moonraker connected to one."""
        try:
            active = _safe_get(self._get_json("/server/spoolman/spool_id"), "result", "spool_id", default=None)
            if isinstance(active, bool) or not isinstance(active, int):
                return None
            answer = self._post("/server/spoolman/proxy", json={
                "request_method": "GET", "path": f"/v1/spool/{active}", "use_v2_response": True,
            }).json()
        except Exception:  # noqa: BLE001 -- most printers have no Spoolman beside them
            logger.debug("no active spool read from Spoolman", exc_info=True)
            return None
        return from_spoolman(_safe_get(answer, "result", "response", default=None))

    _MULTI_MATERIAL_OBJECTS: ClassVar[tuple[str, ...]] = ("mmu", "AFC")

    def get_multi_material_status(self) -> Any:
        """Read the MMU this Klipper carries, if any — a read, never a route."""
        from kiln.multi_material import from_afc, from_happy_hare, from_klipper_toolheads, from_qidi_box, none_status

        try:
            listing = self._get_json("/printer/objects/list")
        except PrinterError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            raise PrinterError(f"objects/list failed: {_plain_words.said(exc)}.") from exc
        objects = _safe_get(listing, "result", "objects", default=None)
        if not isinstance(objects, list):
            # Moonraker answered in a shape this probe does not understand
            raise PrinterError(
                "Klipper's object list came back in an unexpected shape, so "
                "Kiln cannot tell what this printer has"
            )
        names = {o for o in objects if isinstance(o, str)}

        if "mmu" in names:
            payload = self._get_json(
                "/printer/objects/query",
                params={"mmu": "", "mmu_machine": ""},
            )
            status = _safe_get(payload, "result", "status", default={}) or {}
            mmu = status.get("mmu") if isinstance(status, dict) else None
            if not isinstance(mmu, dict):
                raise PrinterError("Klipper lists an mmu object but returned no status for it")
            machine = status.get("mmu_machine") if isinstance(status, dict) else None
            return from_happy_hare(mmu, machine if isinstance(machine, dict) else None)

        if "AFC" in names:
            payload = self._get_json("/printer/objects/query", params={"AFC": ""})
            status = _safe_get(payload, "result", "status", default={}) or {}
            afc = status.get("AFC") if isinstance(status, dict) else None
            if not isinstance(afc, dict):
                raise PrinterError("Klipper lists an AFC object but returned no status for it")
            return from_afc(afc)

        box = from_qidi_box(sorted(names))
        if box is not None:
            return box
        heads = sorted(name for name in names if _head_number(name) is not None)
        if len(heads) > 1:
            query: dict[str, str] = {"toolhead": "extruder"}
            if _HEADS_FILAMENT_OBJECT in names:
                query[_HEADS_FILAMENT_OBJECT] = ",".join(_HEADS_FILAMENT_FIELDS)
            payload = self._get_json("/printer/objects/query", params=query)
            status = _safe_get(payload, "result", "status", default={}) or {}
            record = status.get(_HEADS_FILAMENT_OBJECT) if isinstance(status, dict) else None
            return from_klipper_toolheads(
                heads,
                _safe_get(status, "toolhead", "extruder", default=None),
                record if isinstance(record, dict) else None,
            ) or none_status("moonraker:no_mmu_object")
        return none_status("moonraker:no_mmu_object")

    def _head_objects(self) -> list[str]:
        """The printer's head objects, read once from Klipper's object list;
        empty when the list cannot be read (and read again next time)."""
        heads = getattr(self, "_heads", None)
        if heads is not None:
            return heads
        try:
            listing = self._get_json("/printer/objects/list")
        except PrinterError:
            return []
        objects = _safe_get(listing, "result", "objects", default=None)
        if not isinstance(objects, list):
            return []
        self._heads = [o for o in objects if _head_number(o) is not None]
        return self._heads

    def _active_slot_object_names_cached(self) -> list[str]:
        """Unit objects worth querying for a feeding slot, found once per adapter."""
        cached = getattr(self, "_active_slot_objects", None)
        if cached is not None:
            return cached
        listing = self._get_json("/printer/objects/list")
        objects = _safe_get(listing, "result", "objects", default=None)
        if not isinstance(objects, list):
            raise PrinterError("Klipper's object list came back in an unexpected shape")
        names = _active_slot_unit_objects([o for o in objects if isinstance(o, str)])
        self._active_slot_objects = names
        return names

    def read_active_slot(self) -> ActiveSlotReading | None:
        """Which slot this Klipper machine's multi-material unit reports, or ``None``."""
        try:
            names = self._active_slot_object_names_cached()
            if not names:
                return None
            payload = self._get_json("/printer/objects/query", params=dict.fromkeys(names, ""))
            status = _safe_get(payload, "result", "status", default=None)
            if not isinstance(status, dict):
                return None
            return _active_slot_from_klipper_objects(status, names)
        except Exception:  # noqa: BLE001 - PrinterError included; a reading never raises
            return None

    # ------------------------------------------------------------------
    # Klipper configuration
    # ------------------------------------------------------------------

    def get_printer_config(self) -> dict[str, Any] | None:
        """Return the printer's parsed Klipper configuration sections."""
        payload = self._get_json(
            "/printer/objects/query",
            params={"configfile": ""},
        )
        config = _safe_get(payload, "result", "status", "configfile", "config", default=None)
        if not isinstance(config, dict):
            return None
        return config

    # ------------------------------------------------------------------
    # PrinterAdapter -- bed mesh
    # ------------------------------------------------------------------

    def get_bed_mesh(self) -> dict[str, Any] | None:
        """Query Moonraker for the current bed mesh data."""
        try:
            payload = self._get_json(
                "/printer/objects/query",
                params={"bed_mesh": ""},
            )
            mesh = _safe_get(payload, "result", "status", "bed_mesh", default=None)
            if not mesh or not isinstance(mesh, dict):
                return None
            return mesh
        except Exception:
            logger.debug("Bed mesh query failed", exc_info=True)
            return None

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    def get_firmware_status(self) -> FirmwareStatus | None:
        """Check Moonraker update manager for available updates."""
        try:
            data = self._get_json("/machine/update/status")
        except Exception:
            logger.debug("Firmware status query failed", exc_info=True)
            return None

        result = data.get("result", data)
        version_info = result.get("version_info", {})
        busy = bool(result.get("busy", False))

        components: list[FirmwareComponent] = []
        updates_available = 0

        for comp_name, info in version_info.items():
            if not isinstance(info, dict):
                continue

            current = info.get("version", info.get("full_version_string", ""))
            remote = info.get("remote_version", "")
            rollback = info.get("rollback_version")
            comp_type = info.get("configured_type", "")
            channel = info.get("channel", "")

            has_update = False
            if comp_name == "system":
                has_update = int(info.get("package_count", 0)) > 0
            elif current and remote and current != remote or int(info.get("commits_behind_count", 0)) > 0:
                has_update = True

            if has_update:
                updates_available += 1

            components.append(
                FirmwareComponent(
                    name=comp_name,
                    current_version=str(current),
                    remote_version=str(remote) if remote else None,
                    update_available=has_update,
                    rollback_version=str(rollback) if rollback else None,
                    component_type=comp_type,
                    channel=channel,
                )
            )

        return FirmwareStatus(
            busy=busy,
            components=components,
            updates_available=updates_available,
        )

    def update_firmware(
        self,
        component: str | None = None,
    ) -> FirmwareUpdateResult:
        """Trigger an update via Moonraker's update manager."""
        refuse_on_a_print(self.get_state(), "update the firmware")

        payload = {}
        if component:
            payload["name"] = component

        try:
            self._post("/machine/update/upgrade", json=payload)
            self._info_read = False  # the version changes; it is read again, not remembered
        except PrinterError:
            raise
        except Exception as exc:
            raise PrinterError(
                f"The firmware update didn't finish: {_plain_words.said(exc)}. "
                "Check Moonraker logs for details. Retry with `update_machine_firmware`.",
                cause=exc,
            ) from exc

        target = component or "all components"
        return FirmwareUpdateResult(
            success=True,
            message=f"Update started for {target}. The printer services may restart.",
            component=component,
        )

    def rollback_firmware(self, component: str) -> FirmwareUpdateResult:
        """Roll back a component to its previous version."""
        if not component:
            raise PrinterError("Component name is required for rollback.")
        refuse_on_a_print(self.get_state(), "roll back the firmware")

        try:
            self._post(
                "/machine/update/rollback",
                json={"name": component},
            )
            self._info_read = False  # the version changes; it is read again, not remembered
        except PrinterError:
            raise
        except Exception as exc:
            raise PrinterError(
                f"The firmware rollback didn't finish: {_plain_words.said(exc)}. "
                "Check Moonraker logs for details. Retry with `roll_back_machine_firmware`.",
                cause=exc,
            ) from exc

        return FirmwareUpdateResult(
            success=True,
            message=f"Rollback started for {component}.",
            component=component,
        )

    # ------------------------------------------------------------------
    # Dunder helpers
    # ------------------------------------------------------------------

    def __repr__(self) -> str:
        return f"<MoonrakerAdapter host={self._host!r}>"
