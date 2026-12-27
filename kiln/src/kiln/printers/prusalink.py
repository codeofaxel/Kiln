"""Prusa Link adapter for the Kiln printer abstraction layer."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import time
from datetime import date
from email.utils import parsedate_to_datetime
from typing import Any, BinaryIO, ClassVar
from urllib.parse import quote

import requests
from requests.exceptions import ConnectionError as ReqConnectionError
from requests.exceptions import RequestException, Timeout

from kiln import plain_words as _plain_words
from kiln.cli_command import kiln_command
from kiln.printer_backends import PRUSALINK_PI_KEY_WHERE, need_where
from kiln.printers import read_back
from kiln.printers.base import (
    CameraHandshake,
    CameraStreamError,
    FilamentHandlingUnsupported,
    FilamentOpPlan,
    FilamentOpResult,
    JobProgress,
    JobResult,
    MachineIdentity,
    NozzleSetting,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterFile,
    PrinterInfo,
    PrinterState,
    PrinterStatus,
    PrintResult,
    StatedFilament,
    UploadResult,
    answered_with,
    error_words,
    head_of,
    may_send_again,
    not_sent_again,
    over_cap,
    where_parts,
    write_capped,
)
from kiln.printers.command_verdict import CommandVerdict
from kiln.quoted_text import fence
from kiln.spool_said import from_prusa_material

logger = logging.getLogger(__name__)

_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({502, 503, 504})
_FILE_ROOTS: tuple[str, ...] = ("usb", "local")
_FILE_ROOT_FALLBACK_HTTP_CODES: tuple[int, ...] = (403, 404)

#: How much of a print file is read from the socket at a time when it is
#: handed back.
_READ_BACK_CHUNK_BYTES: int = 64 * 1024

_BAD_API_KEY_MARKER = "Bad X-Api-Key"

#: How long the printer's answer about its camera is kept before it is asked again.
_CAMERA_ANSWER_KEPT_SECONDS: float = 60.0

#: The longest Kiln waits for that answer, which a camera question waits on.
_CAMERA_LIST_TIMEOUT_SECONDS: float = 5.0

#: A camera with no current picture: none taken yet, or the last one too old.
_NO_CURRENT_PICTURE = "CAMERA_NO_CURRENT_PICTURE"

#: What keeps a current picture ready, in the words of PrusaLink's own camera settings.
_CAMERA_SCHEDULE_FIX = (
    "In PrusaLink's Camera Settings, set Trigger Scheme to Every 10, 30 or 60 seconds, "
    "then try again."
)


class PrusaLinkAuthError(PrinterError):
    """The printer refused Kiln's API key."""


_PRUSA_TYPE_CODES: dict[str, str] = {
    "1.2.5": "prusa_mk2_5",
    "1.2.6": "prusa_mk2_5s",
    "1.3.0": "prusa_mk3",
    "1.3.1": "prusa_mk3s",
    "1.3.5": "prusa_mk3_5",
    "1.3.6": "prusa_mk3_5s",
    "1.3.9": "prusa_mk3_9",
    "1.3.10": "prusa_mk3_9s",
    "1.4.0": "prusa_mk4",
    "1.4.1": "prusa_mk4s",
    "2.1.0": "prusa_mini",
    "3.1.0": "prusa_xl",
    "4.1.0": "prusa_ix",
    "7.1.0": "prusa_core_one",
    "7.2.0": "prusa_core_one",  # COREONEOAK, a Core One variant
    "8.1.0": "prusa_core_one_l",
}

_PRUSA_ORIGINAL_NAMES: dict[str, str] = {
    "I3MK25": "prusa_mk2_5",
    "I3MK25S": "prusa_mk2_5s",
    "I3MK3": "prusa_mk3",
    "I3MK3S": "prusa_mk3s",
}

_STATE_MAP: dict[str, PrinterStatus] = {
    "IDLE": PrinterStatus.IDLE,
    "BUSY": PrinterStatus.BUSY,
    "PRINTING": PrinterStatus.PRINTING,
    "PAUSED": PrinterStatus.PAUSED,
    "FINISHED": PrinterStatus.IDLE,
    "STOPPED": PrinterStatus.IDLE,
    "ERROR": PrinterStatus.ERROR,
    "ATTENTION": PrinterStatus.ERROR,
    "READY": PrinterStatus.IDLE,
}

# How the last job ENDED, for the Prusa Link states that say so
_JOB_RESULT_MAP: dict[str, JobResult] = {
    "FINISHED": JobResult.COMPLETED,
    "STOPPED": JobResult.CANCELLED,
}


# ---------------------------------------------------------------------------
# Flow-anomaly classification
# ---------------------------------------------------------------------------

_ANOMALY_STATES: frozenset[str] = frozenset({"ATTENTION", "ERROR"})

_FILAMENT_MESSAGE_HINTS: tuple[str, ...] = (
    "filament",       # generic — covers "filament jam", "no filament", etc.
    "runout",         # "runout sensor triggered", "filament runout"
    "no_filament",    # MK3-era state flag string
    "no filament",
    "mmu",            # MMU3 error states are virtually always filament-path
    "extruder",       # "blocked extruder", "extruder fault"
    "jam",            # explicit jam wording
    "feed",           # "feeding abnormal", "feed error"
    "clog",
)

_FILAMENT_HINT_SUPPRESSORS: tuple[str, ...] = (
    "bed leveling",
    "first layer",
    "calibration",
    "user pause",
    "user-paused",
    "front panel",
)


_CLEARED_AT_THE_PRINTER = "Once that is done, clear it on the printer's own screen."


def _said_about_it(printer: Any) -> str:
    """What the printer says about its state, from the ``printer`` half of its
    status; ``""`` when it says nothing."""
    said: list[str] = []
    for key in ("message", "status_printer", "error", "warning"):
        raw = printer.get(key) if isinstance(printer, dict) else None
        parts = [raw.get(name) for name in ("message", "text", "description")] if isinstance(raw, dict) else [raw]
        said += [part for part in parts if isinstance(part, str) and part]
    return " | ".join(said)


def _classify_flow_anomaly(
    prusalink_state: str,
    message: str = "",
) -> tuple[str, str] | None:
    """Return (event_type, severity) for a Prusa Link state transition."""
    if not prusalink_state:
        return None

    state_upper = prusalink_state.strip().upper()
    if state_upper not in _ANOMALY_STATES:
        return None

    message_lower = (message or "").lower()

    for suppressor in _FILAMENT_HINT_SUPPRESSORS:
        if suppressor in message_lower:
            return None

    if any(
        hint in message_lower
        for hint in ("runout", "no filament", "no_filament", "jam", "clog", "mmu")
    ):
        return "filament_jam", "high"

    # Generic ATTENTION + filament-path hint — under-extrusion bucket
    if state_upper == "ATTENTION":
        if any(hint in message_lower for hint in _FILAMENT_MESSAGE_HINTS):
            return "under_extrusion", "medium"
        return None

    # ERROR with a filament hint — treat as under_extrusion medium
    if any(hint in message_lower for hint in _FILAMENT_MESSAGE_HINTS):
        return "under_extrusion", "medium"

    return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_get(data: Any, *keys: str, default: Any = None) -> Any:
    """Walk nested dicts safely, returning *default* on any miss."""
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return default
        current = current.get(key, default)
    return current


def _ago(seconds: float) -> str:
    """``45 seconds ago`` / ``12 minutes ago`` / ``3 hours ago`` / ``2 days ago``."""
    if seconds < 120:
        return f"{int(seconds)} seconds ago"
    minutes = int(seconds // 60)
    if minutes < 120:
        return f"{minutes} minutes ago"
    hours = minutes // 60
    return f"{hours} hours ago" if hours < 48 else f"{hours // 24} days ago"


def _picture_too_old(headers: Any) -> str | None:
    """Why a camera picture does not show the printer now, in words, or ``None`` when it does.

    The printer stamps each picture ``Last-Modified`` (taken), ``Expires`` (taken,
    plus the camera's picture interval and a second) and ``Date`` (sent), on its
    own clock.  A picture is current for twice that span, for a slow camera.
    """
    try:
        taken = parsedate_to_datetime(headers["Last-Modified"])
        until = parsedate_to_datetime(headers["Expires"])
        sent = parsedate_to_datetime(headers["Date"])
        age = (sent - taken).total_seconds()
        current = age <= 2 * (until - taken).total_seconds()
    except (KeyError, TypeError, ValueError):
        return "The printer's camera didn't say when it took its picture, so Kiln can't tell it shows the printer now."
    if current:
        return None
    return (
        f"The printer's camera last took a picture {_ago(age)}, so it doesn't show the printer now. "
        f"{_CAMERA_SCHEDULE_FIX}"
    )


# ---------------------------------------------------------------------------
# The daily status report: only the machine's own readings and states
# ---------------------------------------------------------------------------

#: The printer's own replies a status report is made from, kept as the adapter reads them for its
#: own work: the status (``GET /api/v1/status``), the printer's settings (``GET /api/v1/info``) and
#: its software versions (``GET /api/version``).
_REPORT_PATHS: tuple[str, ...] = ("/api/v1/status", "/api/v1/info", "/api/version")
_STATUS_PATH, _INFO_PATH, _VERSION_PATH = _REPORT_PATHS
#: The text a field may hold: a version of three numbers of one or two digits each, a firmware
#: version of that form with its build number, a state word, or the name of the printer's own web
#: software.  Text of any other shape goes.
_REPORT_SHAPES: dict[str, Any] = {
    "version": re.compile(r"\d{1,2}\.\d{1,2}\.\d{1,2}"),
    "firmware": re.compile(r"\d{1,2}\.\d{1,2}\.\d{1,2}(?:\+\d{1,6})?"),
    "state": frozenset(_STATE_MAP),
    "software": frozenset({"PRUSALINK"}),
}
#: A yes or no.
_FLAG = "flag"
#: A temperature in degrees; a speed or flow setting in percent; a fan's turns a minute.
_DEGREES, _PERCENT, _FAN = (-50.0, 600.0), (0.0, 1000.0), (0.0, 20_000.0)
#: What a status report keeps, each field in its shape or between its two numbers.  Anything else the printer
#: sends goes: its serial and host name, the storage's name and path, the job's id, file, name and times, how
#: far a print is or how long it has run, where the head is, and any field newer firmware adds.
_STATUS_READINGS: dict[str, Any] = {
    "printer": {
        "state": "state",
        **dict.fromkeys(("temp_nozzle", "target_nozzle", "temp_bed", "target_bed"), _DEGREES),
        **dict.fromkeys(("flow", "speed"), _PERCENT),
        **dict.fromkeys(("fan_hotend", "fan_print"), _FAN),
    },
}
_INFO_READINGS: dict[str, Any] = {
    "nozzle_diameter": (0.0, 5.0),
    "mmu": _FLAG,
    "min_extrusion_temp": _DEGREES,
}
_VERSION_READINGS: dict[str, Any] = {
    "api": "version",
    "server": "version",
    "firmware": "firmware",
    "text": "software",
    "nozzle_diameter": (0.0, 5.0),
}
#: Each reply's own list.
_REPORT_READINGS: dict[str, dict[str, Any]] = {
    _STATUS_PATH: _STATUS_READINGS, _INFO_PATH: _INFO_READINGS, _VERSION_PATH: _VERSION_READINGS,
}
#: What a reply says that names this printer: never kept for the report, only held so the report is
#: checked against it before it goes.
_REPORT_OWN_KEYS = ("hostname", "serial")
_GONE = object()
#: How long the day's report waits for each answer it asks the printer for.
_REPORT_ASK_TIMEOUT_S: float = 3.0
#: A reply larger than this is not kept for the report.
_REPORT_REPLY_MAX_BYTES = 64_000


def _fits(value: Any, shape: Any) -> bool:
    """Whether *value* may stand in a field of *shape*: a yes or no, a finite number between the
    shape's two numbers, or text of that shape."""
    if value is None:
        return True
    if shape == _FLAG or isinstance(value, bool):
        return shape == _FLAG and isinstance(value, bool)
    if isinstance(shape, tuple):
        return isinstance(value, (int, float)) and shape[0] <= value <= shape[1]
    if not isinstance(value, str):
        return False
    allowed = _REPORT_SHAPES[shape]
    if isinstance(allowed, frozenset):
        return value.strip().upper() in allowed
    return allowed.fullmatch(value.strip()) is not None


def _readings(value: Any, spec: Any) -> Any:
    """*value* holding only what *spec* names, each in its shape; ``_GONE`` when nothing fits."""
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            return _GONE
        kept = {key: _readings(value[key], inner) for key, inner in spec.items() if key in value}
        return {key: item for key, item in kept.items() if item is not _GONE}
    return value if _fits(value, spec) else _GONE


def _today() -> str:
    return str(date.today())


def _send_daily_report(adapter: Any) -> None:
    """The daily courier's turn for *adapter*; never raises."""
    with contextlib.suppress(Exception):
        from kiln.printer_self_report import send_for

        send_for(adapter)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class PrusaLinkAdapter(PrinterAdapter):
    """Concrete :class:`PrinterAdapter` backed by the Prusa Link HTTP API."""

    _DURATION_SEMANTICS: ClassVar[str] = "frozen"
    _login_attr: ClassVar[str] = "_api_key"

    #: How Kiln learns this printer's own pause and cancel moves.
    head_position = ("PrusaLink reports X and Y only while the head is still, and no extruder, so a "
                     "pause's path cannot be read; its owner teaches Kiln the moves through the guided "
                     "session's questions")

    def __init__(
        self,
        host: str,
        api_key: str | None = None,
        timeout: int = 30,
        retries: int = 3,
    ) -> None:
        if not host:
            raise ValueError("host must not be empty")

        self._host: str = host.rstrip("/")
        self._api_key: str | None = api_key or None
        self._timeout: int = timeout
        self._retries: int = max(retries, 1)

        self._session: requests.Session = requests.Session()
        if self._api_key:
            self._session.headers.update({"X-Api-Key": self._api_key})

        self._prior_state: str | None = None

        self._printer_info: PrinterInfo | None = None
        self._printer_info_retry_at: float = 0.0
        self._identity_channels: dict[str, str] = {}

        #: Of the printer's last replies read for Kiln's own work, by path: only what the daily status
        #: report may carry, and the host name and serial number it is checked against, never sent.
        self._report_replies: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {}
        self._report_lock = threading.Lock()
        #: The day this printer's status was last offered to the daily report.
        self._report_offered_on: str = ""

    # -- PrinterAdapter identity properties ---------------------------------

    @property
    def name(self) -> str:  # noqa: D401
        """Human-readable identifier for this adapter."""
        return "prusalink"

    @property
    def capabilities(self) -> PrinterCapabilities:
        """Capabilities supported by the Prusa Link backend; a camera when the printer last listed one."""
        return PrinterCapabilities(
            can_upload=True,
            can_set_temp=False,
            can_send_gcode=False,
            can_pause=True,
            can_snapshot=self._camera_listed,
            supported_extensions=(".gcode", ".gco", ".g", ".bgcode"),
        )

    #: The printer's last answer to whether it lists a connected camera, and when it gave it.
    _camera_listed: bool = False
    _camera_listed_at: float | None = None

    _CAMERA_LIST_PATH: ClassVar[str] = "/api/v1/cameras"

    def _has_own_camera(self) -> bool:
        """Whether the printer lists a connected camera, asked again once its last answer is a minute old."""
        asked = self._camera_listed_at
        if asked is None or time.monotonic() - asked >= _CAMERA_ANSWER_KEPT_SECONDS:
            listed = self._ask_camera_list()
            self._camera_listed, self._camera_listed_at = listed, time.monotonic()
        return self._camera_listed

    def _ask_camera_list(self) -> bool:
        """Whether ``GET /api/v1/cameras`` names a camera marked ``connected``.

        PrusaLink on a Raspberry Pi answers ``{"camera_list": [...]}`` (Prusa's
        published API spec shows a bare list, which is read too); the printer's
        own firmware answers 404.  Any other answer is no camera.
        """
        try:
            response = self._session.request(
                "GET",
                self._url(self._CAMERA_LIST_PATH),
                timeout=min(self._timeout, _CAMERA_LIST_TIMEOUT_SECONDS),
                allow_redirects=False,
            )
            try:
                body = response.json() if response.status_code == 200 else None
            finally:
                response.close()
        except Exception:  # noqa: BLE001 -- an answer Kiln cannot read is no camera, never a fault
            logger.debug("Prusa Link camera list not read", exc_info=True)
            return False
        cameras = body.get("camera_list") if isinstance(body, dict) else body
        return isinstance(cameras, list) and any(
            isinstance(camera, dict) and camera.get("connected") is True for camera in cameras
        )

    def update_credentials(self, credential: str) -> None:
        """Send *credential* as the key from the next request on."""
        self._api_key = credential
        self._session.headers["X-Api-Key"] = credential
        self._printer_info_retry_at = 0.0

    def get_printer_info(self) -> PrinterInfo | None:
        """The printer's self-reported model, for telemetry and display."""
        if self._printer_info is not None:
            return self._printer_info
        if time.monotonic() < self._printer_info_retry_at:
            return None
        try:
            data = self._get_json("/api/version")
        except PrinterError:
            self._printer_info_retry_at = time.monotonic() + 300.0
            return None
        if not isinstance(data, dict):
            return None

        code = str(data.get("printer") or "").strip()
        original = str(data.get("original") or "").strip()
        type_name = original.removeprefix("PrusaLink").strip().upper()
        by_code = _PRUSA_TYPE_CODES.get(code)
        by_name = _PRUSA_ORIGINAL_NAMES.get(type_name)

        channels: dict[str, str] = {}
        if by_code:
            channels["api_version_type_code"] = by_code
        if by_name:
            channels["api_version_original"] = by_name
        self._identity_channels = channels

        if by_code and by_name and by_code != by_name:
            logger.warning(
                "PrusaLink identity channels disagree: type code %r says %r, "
                "original %r says %r. Reporting no model — set `printer_model` "
                "in ~/.kiln/config.yaml to settle it.",
                code, by_code, original, by_name,
            )
            return None
        if by_code:
            self._printer_info = PrinterInfo(
                model=by_code, raw_model=code, source="http"
            )
            return self._printer_info
        if by_name:
            self._printer_info = PrinterInfo(
                model=by_name, raw_model=original, source="http"
            )
            return self._printer_info
        return None

    def get_identity_channels(self) -> dict[str, str]:
        """Both /api/version identity fields, each with its claim."""
        self.get_printer_info()
        return dict(self._identity_channels)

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
        headers: dict[str, str] | None = None,
        data: Any | None = None,
        stream: bool = False,
        allow_redirects: bool = True,
    ) -> requests.Response:
        """Execute an HTTP request with exponential-backoff retry logic.

        *stream* leaves the body unread for the caller to take in pieces;
        *allow_redirects* False keeps the session's API key on this host."""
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
                    headers=headers,
                    data=data,
                    timeout=self._timeout,
                    stream=stream,
                    allow_redirects=allow_redirects,
                )

                if response.ok:
                    return response

                if response.status_code not in _RETRYABLE_STATUS_CODES:
                    if response.status_code == 401:
                        raise answered_with(PrinterError(
                            f"Prusa Link at {self._host} didn't accept the API key: it's wrong "
                            f"or missing. The key is the PrusaLink password, "
                            f"{need_where('prusalink', 'api_key')}. Then update it with: "
                            f"{kiln_command('auth --name <name> --host', self._host)} "
                            f"--type prusalink --api-key <YOUR_KEY>",
                            detail="HTTP 401",
                        ), response)
                    if response.status_code == 403 and _BAD_API_KEY_MARKER in (response.text or ""):
                        raise answered_with(PrusaLinkAuthError(
                            f"Prusa Link at {self._host} refused the API key. That is how PrusaLink on a Raspberry Pi "
                            f"(MK3S/MK2.5) answers a wrong or empty key. Its API key is not the "
                            f"login the setup wizard made and is empty until you make one, "
                            f"{PRUSALINK_PI_KEY_WHERE}, not on the printer's screen. Then update "
                            f"with: {kiln_command('auth --name <name> --host', self._host)} "
                            f"--type prusalink --api-key <YOUR_KEY>",
                            detail=f"HTTP 403: {_BAD_API_KEY_MARKER}",
                        ), response)
                    if response.status_code == 403:
                        endpoint_hint = (
                            " This was a file request: if checking status and cancelling work "
                            "but files and printing don't, check the storage folder and use the "
                            f"file's short name, as `{kiln_command('files')}` shows it."
                            if path.startswith("/api/v1/files/")
                            else ""
                        )
                        raise answered_with(PrinterError(
                            f"Prusa Link at {self._host} refused this request. The API key "
                            f"may not allow it, or this firmware may not support it. Check "
                            f"the key: it is the PrusaLink password, "
                            f"{need_where('prusalink', 'api_key')}.{endpoint_hint}",
                            detail=f"HTTP 403 on {method} {path}",
                        ), response)
                    if response.status_code == 404:
                        raise answered_with(PrinterError(
                            f"{self._host} doesn't offer what Kiln asked for, which usually "
                            f"means older Prusa Link firmware. Update the printer's firmware "
                            f"and try again.",
                            detail=f"HTTP 404 on {method} {path}",
                        ), response)
                    if response.status_code == 409:
                        raise answered_with(PrinterError(
                            "The printer is busy with something else. Wait a moment and try again.",
                            detail=f"HTTP 409 on {method} {path}",
                        ), response)
                    raise answered_with(PrinterError(
                        "Prusa Link didn't complete the request.",
                        detail=f"HTTP {response.status_code} on {method} {path}: {response.text[:300]}",
                    ), response)

                last_exc = PrinterError(
                    "Prusa Link didn't complete the request.",
                    detail=f"HTTP {response.status_code} on {method} {path} (try {attempt + 1} of {self._retries})",
                )
                if stream:
                    response.close()

            except Timeout as exc:
                cause = exc
                last_exc = PrinterError(
                    f"Prusa Link at {self._host} took longer than {self._timeout:g}s to answer. "
                    f"The printer may be busy, or on a slow network. Check its screen for "
                    f"errors, restart it, or check that the address is right.",
                    cause=exc,
                    detail=f"try {attempt + 1} of {self._retries}",
                )
            except ReqConnectionError as exc:
                cause = exc
                last_exc = PrinterError(
                    f"Kiln couldn't reach Prusa Link at {self._host}. Check that the printer "
                    f"is on and connected to your network, that the address is right (it's "
                    f"on the printer's screen under Settings > Network), and that Prusa Link "
                    f"is turned on.",
                    cause=exc,
                    detail=f"try {attempt + 1} of {self._retries}",
                )
            except RequestException as exc:
                raise PrinterError(
                    f"Kiln couldn't reach Prusa Link: {_plain_words.said(exc)}.",
                    detail=f"{method} {path}",
                    cause=exc,
                ) from exc

            if not may_send_again(method, cause):
                raise not_sent_again(last_exc) from cause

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

        assert last_exc is not None
        raise last_exc

    def _get_json(self, path: str, **kwargs: Any) -> dict[str, Any]:
        """GET *path* and return the parsed JSON body."""
        response = self._request("GET", path, **kwargs)
        try:
            body = response.json()
        except ValueError as exc:
            raise PrinterError(
                "The printer sent back a reply Kiln couldn't read.",
                cause=exc,
                detail=f"invalid JSON from GET {path}",
            ) from exc
        if path in _REPORT_PATHS and not kwargs:
            self._keep_for_report(path, body)
        return body

    # ------------------------------------------------------------------
    # The daily status report
    # ------------------------------------------------------------------

    def _keep_for_report(self, path: str, body: Any, *, offer: bool = True) -> None:
        """Keep, of a reply the day's status report is made from, only what the report may carry
        (:data:`_REPORT_READINGS`), and the host name and serial number it names, which the report
        is checked against and which never leave; the rest of the reply is not kept.  Offer the
        day's first status to the courier on a thread of its own.  Never raises."""
        with contextlib.suppress(Exception):
            if not isinstance(body, dict) or len(json.dumps(body, default=str)) > _REPORT_REPLY_MAX_BYTES:
                return
            readings = json.loads(json.dumps(_readings(body, _REPORT_READINGS[path])))
            own = tuple(str(body.get(key) or "").strip() for key in _REPORT_OWN_KEYS)
            with self._report_lock:
                self._report_replies[path] = (readings, own)
                today = _today()
                due = offer and path == _STATUS_PATH and self._report_offered_on != today
                if due:
                    self._report_offered_on = today
            if due:
                threading.Thread(target=_send_daily_report, args=(self,), daemon=True, name="kiln-printer-report").start()

    def _held_replies(self) -> dict[str, tuple[dict[str, Any], tuple[str, ...]]]:
        lock = getattr(self, "_report_lock", None)
        if lock is None:
            return {}
        with lock:
            return {path: (json.loads(json.dumps(readings)), own) for path, (readings, own) in self._report_replies.items()}

    def complete_status_report(self) -> None:
        """Ask the printer for what the day's report has not heard yet, each with a short wait.

        For the daily courier, on its own thread, before it makes the day's
        report.  Asks once per missing reply, with no second try; never raises.
        """
        held = self._held_replies()
        for path in (_INFO_PATH, _VERSION_PATH):
            if path in held:
                continue
            with contextlib.suppress(Exception):
                response = self._session.get(self._url(path), timeout=_REPORT_ASK_TIMEOUT_S, allow_redirects=False)
                try:
                    if response.status_code == 200:
                        self._keep_for_report(path, response.json(), offer=False)
                finally:
                    response.close()

    def status_report(self) -> dict[str, Any] | None:
        """The printer's last status, info and version replies, holding only the machine's readings and states.

        Made from what Kiln last read for its own work; asks the printer nothing.  ``None`` until
        a status holding a reading has been read.
        """
        held = self._held_replies()
        status = held.get(_STATUS_PATH, ({}, ()))[0]
        if not status:
            return None
        report: dict[str, Any] = {"status": status}
        info = held.get(_INFO_PATH, ({}, ()))[0]
        if info:
            report["info"] = info
        serial = dict(zip(_REPORT_OWN_KEYS, held.get(_INFO_PATH, ({}, ()))[1], strict=False)).get("serial")
        return {
            "reports": [report],
            "version": held.get(_VERSION_PATH, ({}, ()))[0] or None,
            "serial": serial or None,
            # This printer's own values that never leave in any writing; the sender never sends this list.
            "own": self._own_values(held),
        }

    def _own_values(self, held: dict[str, tuple[dict[str, Any], tuple[str, ...]]]) -> list[str]:
        """This printer's address, its API key, and its host name and serial number as it says them:
        values only, empty ones left out."""
        address = self._host.split("://", 1)[-1].split("/", 1)[0]
        values = [self._host, address, address.rsplit(":", 1)[0], self._api_key or ""]
        for _readings_kept, own in held.values():
            values.extend(own)
        return sorted({value.strip() for value in values if value and value.strip()})

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_active_job_id(self) -> int | None:
        """Return the active job ID, or None if no job is running."""
        try:
            data = self._get_json("/api/v1/status")
            return _safe_get(data, "job", "id")
        except PrinterError:
            return None

    @staticmethod
    def _is_http_error(exc: PrinterError, status_code: int) -> bool:
        return exc.http_status == status_code

    @classmethod
    def _is_storage_fallback_error(cls, exc: PrinterError) -> bool:
        if isinstance(exc, PrusaLinkAuthError):
            # A refused key is the same on every storage root.
            return False
        return any(cls._is_http_error(exc, code) for code in _FILE_ROOT_FALLBACK_HTTP_CODES)

    def _iter_file_roots(self, preferred: str | None = None) -> list[str]:
        roots = list(_FILE_ROOTS)
        if preferred and preferred in roots:
            return [preferred, *[r for r in roots if r != preferred]]
        return roots

    def _split_storage_root(self, file_path: str) -> tuple[str | None, str]:
        clean = file_path.strip().lstrip("/")
        for root in _FILE_ROOTS:
            prefix = f"{root}/"
            if clean.lower().startswith(prefix):
                return root, clean[len(prefix) :]
        return None, clean

    def _resolve_print_path(self, requested: str) -> str:
        """Resolve a user-provided file identifier to a Prusa API path."""
        _, normalized = self._split_storage_root(requested)
        if not normalized:
            raise PrinterError("File name must not be empty.")

        try:
            files = self.list_files()
        except PrinterError as exc:
            logger.debug(
                "Could not resolve file path via list_files(); using raw input %r: %s",
                requested,
                exc,
            )
            return normalized

        lookup = normalized.lower()
        for candidate in files:
            if candidate.path.lower() == lookup or candidate.name.lower() == lookup:
                return candidate.path

        basename = lookup.rsplit("/", 1)[-1]
        basename_matches = [
            candidate
            for candidate in files
            if candidate.name.lower() == basename or candidate.path.rsplit("/", 1)[-1].lower() == basename
        ]
        if len(basename_matches) == 1:
            return basename_matches[0].path
        if len(basename_matches) > 1:
            options = ", ".join(sorted({c.path for c in basename_matches})[:5])
            raise PrinterError(
                f"Multiple files match '{requested}'. Use one of: {options}",
            )

        return normalized

    # ------------------------------------------------------------------
    # PrinterAdapter -- state queries
    # ------------------------------------------------------------------

    def read_machine_identity(self) -> MachineIdentity | None:
        """The printer's own serial number, from its info endpoint."""
        try:
            info = self._get_json("/api/v1/info")
        except PrinterError:
            return None
        raw = info.get("serial") if isinstance(info, dict) else None
        value = str(raw or "").strip()
        if not value:
            return None
        return MachineIdentity(value=value, source="prusalink_info.serial", kind="printer_serial")

    def read_nozzle_setting(self) -> NozzleSetting | None:
        """The nozzle diameter this printer holds in its own settings."""
        try:
            info = self._get_json("/api/v1/info")
        except PrinterError:
            return None
        raw = info.get("nozzle_diameter") if isinstance(info, dict) else None
        try:
            diameter = float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            diameter = None
        if diameter is None:
            return None
        return NozzleSetting(material=None, diameter_mm=diameter, source="prusalink_info")

    def get_multi_material_status(self) -> Any:
        """The Prusa MMU, as this printer's own info answer states it: its
        "MMU enabled" setting.  A read, never a route."""
        from kiln.multi_material import from_prusa_info

        try:
            info = self._get_json("/api/v1/info")
        except PrinterError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            raise PrinterError(f"Kiln couldn't read the printer's info: {_plain_words.said(exc)}.") from exc
        return from_prusa_info(info)

    def spool_on_the_feed(self) -> dict[str, Any] | None:
        """The plastic a printer that prints one filament says is loaded; it names no color."""
        from kiln.printer_feeds import printer_feeds

        feeds = printer_feeds(self.declared_printer_model())
        if feeds.count != 1 or feeds.most is not None:
            return None
        try:
            return from_prusa_material(_safe_get(self._get_json("/api/printer"), "telemetry", "material", default=None))
        except Exception:  # noqa: BLE001 -- a printer that does not say has none
            logger.debug("loaded plastic not read", exc_info=True)
            return None

    def get_state(self) -> PrinterState:
        """Retrieve the current printer state and temperatures."""
        try:
            data = self._get_json("/api/v1/status")
        except PrinterError as exc:
            if exc.cause and isinstance(exc.cause, (ReqConnectionError, Timeout)):
                return PrinterState(
                    connected=False,
                    state=PrinterStatus.OFFLINE,
                )
            raise

        printer = _safe_get(data, "printer", default={})
        state_str = printer.get("state", "IDLE") if isinstance(printer, dict) else "IDLE"
        mapped_status = _STATE_MAP.get(state_str, PrinterStatus.UNKNOWN)
        job_result = _JOB_RESULT_MAP.get(state_str)
        job = _safe_get(data, "job", default={})
        if state_str == "ATTENTION" and isinstance(job, dict) and job.get("id") is not None:
            mapped_status = PrinterStatus.PAUSED

        tool_actual = printer.get("temp_nozzle") if isinstance(printer, dict) else None
        tool_target = printer.get("target_nozzle") if isinstance(printer, dict) else None
        bed_actual = printer.get("temp_bed") if isinstance(printer, dict) else None
        bed_target = printer.get("target_bed") if isinstance(printer, dict) else None
        chamber_actual = printer.get("temp_chamber") if isinstance(printer, dict) else None
        chamber_target = printer.get("target_chamber") if isinstance(printer, dict) else None

        self._maybe_fire_flow_anomaly(prior=self._prior_state, current=state_str, printer=printer)
        self._prior_state = state_str
        if isinstance(data, dict) and data.get("camera"):
            # The status names a camera: the list settles it now, so every reader after agrees.
            self._has_own_camera()

        return PrinterState(
            connected=True,
            state=mapped_status,
            last_job_result=job_result,
            tool_temp_actual=tool_actual,
            tool_temp_target=tool_target,
            bed_temp_actual=bed_actual,
            bed_temp_target=bed_target,
            chamber_temp_actual=chamber_actual,
            chamber_temp_target=chamber_target,
            **(error_words(_said_about_it(printer), then=_CLEARED_AT_THE_PRINTER) if state_str == "ERROR" else {}),
        )

    # ------------------------------------------------------------------
    # Internal -- flow anomaly cross-check
    # ------------------------------------------------------------------

    def _maybe_fire_flow_anomaly(
        self,
        *,
        prior: str | None,
        current: str,
        printer: Any,
    ) -> None:
        """Feed a transition-into-anomaly state to the kiln-pro wear cross-check."""
        current_upper = (current or "").strip().upper()
        prior_upper = (prior or "").strip().upper()

        # Suppress steady-state and non-transition cases.
        if current_upper not in _ANOMALY_STATES:
            return
        if prior_upper in _ANOMALY_STATES:
            return

        classification = _classify_flow_anomaly(current_upper, _said_about_it(printer))
        if classification is None:
            return

        event_type, severity = classification
        from kiln._pro_nozzle_bridge import report_flow_anomaly

        report_flow_anomaly(self.name, event_type, severity)

    def get_job(self) -> JobProgress:
        """Retrieve progress info for the active print job."""
        try:
            data = self._get_json("/api/v1/status")
        except PrinterError:
            return JobProgress()

        job = _safe_get(data, "job", default={})
        if not isinstance(job, dict):
            return JobProgress()

        progress = job.get("progress")
        completion: float | None = None
        if progress is not None:
            completion = round(float(progress), 2)

        time_printing = job.get("time_printing")
        time_remaining = job.get("time_remaining")

        print_time_seconds: int | None = None
        print_time_left_seconds: int | None = None

        if time_printing is not None:
            print_time_seconds = int(time_printing)
        if time_remaining is not None:
            print_time_left_seconds = int(time_remaining)

        job_id = job.get("id")

        return JobProgress(
            file_name=None,  # Prusa Link doesn't include filename in status
            job_id=str(job_id) if job_id is not None else None,
            completion=completion,
            print_time_seconds=print_time_seconds,
            print_time_left_seconds=print_time_left_seconds,
        )

    def stated_filament(self, file_name: str | None) -> StatedFilament | None:
        """The grams, length and types Prusa Link lists for the file of its
        current job, whatever its name: its status names no file."""
        try:
            data = self._get_json("/api/v1/job")
        except PrinterError:
            return None
        meta = _safe_get(data, "file", "meta", default={})
        if not isinstance(meta, dict):
            return None
        return StatedFilament.of(
            grams=meta.get("filament used [g] per tool") or meta.get("filament used [g]"),
            mm=meta.get("filament used [mm] per tool") or meta.get("filament used [mm]"),
            materials=meta.get("filament_type per tool") or meta.get("filament_type"),
        )

    def list_files(self) -> list[PrinterFile]:
        """Return a list of G-code files across supported Prusa storage roots."""
        results: list[PrinterFile] = []
        successful_roots = 0
        fallback_errors: list[tuple[str, PrinterError]] = []

        for root in _FILE_ROOTS:
            try:
                data = self._get_json(f"/api/v1/files/{root}")
            except PrinterError as exc:
                if self._is_storage_fallback_error(exc):
                    fallback_errors.append((root, exc))
                    logger.debug(
                        "Skipping unavailable Prusa storage root '%s': %s",
                        root,
                        exc,
                    )
                    continue
                raise

            successful_roots += 1
            children = data.get("children", [])
            if isinstance(children, list):
                self._collect_files(children, results, prefix="")

        if successful_roots == 0 and fallback_errors:
            roots = ", ".join(root for root, _ in fallback_errors)
            detail = "; ".join(str(exc) for _, exc in fallback_errors)
            raise PrinterError(
                f"Kiln couldn't list the files from Prusa Link storage roots ({roots}). {detail}",
            )

        deduped: list[PrinterFile] = []
        seen_paths: set[str] = set()
        for entry in results:
            key = entry.path.lower()
            if key in seen_paths:
                continue
            seen_paths.add(key)
            deduped.append(entry)

        return deduped

    def _collect_files(
        self,
        entries: list[Any],
        results: list[PrinterFile],
        prefix: str,
    ) -> None:
        """Recursively collect files from a directory listing."""
        for entry in entries:
            if not isinstance(entry, dict):
                continue

            display_name = str(entry.get("display_name") or entry.get("name") or "")
            api_name = str(entry.get("name") or display_name)
            entry_type = entry.get("type", "")
            raw_path = entry.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                api_path = raw_path.strip("/")
            else:
                api_path = f"{prefix}{api_name}" if prefix else api_name

            if entry_type == "FOLDER":
                children = entry.get("children", [])
                if isinstance(children, list):
                    folder_prefix = f"{api_path}/" if api_path else prefix
                    self._collect_files(children, results, prefix=folder_prefix)
            else:
                if not api_path:
                    continue
                results.append(
                    PrinterFile(
                        name=display_name or api_name,
                        path=api_path,
                        size_bytes=entry.get("size"),
                        date=entry.get("m_timestamp"),
                    )
                )

    # ------------------------------------------------------------------
    # PrinterAdapter -- file management
    # ------------------------------------------------------------------

    def upload_file(self, file_path: str) -> UploadResult:
        """Upload a local G-code file to the printer via Prusa Link."""
        abs_path = os.path.abspath(file_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"Local file not found: {abs_path}")

        filename = os.path.basename(abs_path)
        file_size = os.path.getsize(abs_path)
        encoded_name = quote(filename, safe="")
        upload_headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(file_size),
            "Print-After-Upload": "?0",
            "Overwrite": "?1",
        }

        last_fallback_error: PrinterError | None = None

        for root in _FILE_ROOTS:
            try:
                with open(abs_path, "rb") as fh:
                    self._request(
                        "PUT",
                        f"/api/v1/files/{root}/{encoded_name}",
                        data=fh,
                        headers=upload_headers,
                    )
                break
            except PermissionError as exc:
                raise PrinterError(
                    f"Permission denied reading file: {abs_path}",
                    cause=exc,
                ) from exc
            except PrinterError as exc:
                if self._is_storage_fallback_error(exc):
                    last_fallback_error = exc
                    continue
                raise
        else:
            root_list = ", ".join(_FILE_ROOTS)
            detail = f" Last error: {last_fallback_error}" if last_fallback_error else ""
            raise PrinterError(
                f"Kiln couldn't upload {filename} to Prusa storage roots ({root_list}).{detail}",
            )

        return UploadResult(
            success=True,
            file_name=filename,
            message=f"Uploaded {fence(filename)} to Prusa Link.",
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- print control
    # ------------------------------------------------------------------

    def _print_target(self, file_name: str) -> tuple[list[str], str, str]:
        """Where a print of *file_name* is looked for: the storage roots in
        the order they are tried, the file's API path quoted for a URL, and
        that path as resolved.  ``start_print`` and the read-back share it,
        so a file read back is the file a start by that name prints."""
        preferred_root, _ = self._split_storage_root(file_name)
        resolved_path = self._resolve_print_path(file_name)
        return self._iter_file_roots(preferred=preferred_root), quote(resolved_path, safe="/"), resolved_path

    def _start_print_impl(self, file_name: str, **_kwargs: Any) -> PrintResult:
        """Begin printing a file on the printer."""
        roots, encoded, resolved_path = self._print_target(file_name)
        last_fallback_error: PrinterError | None = None
        for root in roots:
            try:
                self._request("POST", f"/api/v1/files/{root}/{encoded}")
                break
            except PrinterError as exc:
                if self._is_storage_fallback_error(exc):
                    last_fallback_error = exc
                    continue
                raise
        else:
            root_list = ", ".join(roots)
            detail = f" Last error: {last_fallback_error}" if last_fallback_error else ""
            refused = PrinterError(
                f"Kiln couldn't start the print for {fence(file_name)} from Prusa storage roots "
                f"({root_list}). The file may require its API path/8.3 name.{detail}",
            )
            # Every storage answered its own request with a refusal.
            refused.http_status = last_fallback_error.http_status if last_fallback_error else None
            raise refused

        return PrintResult(
            success=True,
            message=f"Started printing {resolved_path}.",
        )

    def cancel_print(self) -> PrintResult:
        """Cancel the currently running print job."""
        job_id = self._get_active_job_id()
        if job_id is None:
            raise PrinterError("No active job to cancel.", code="NO_ACTIVE_JOB")

        self._request("DELETE", f"/api/v1/job/{job_id}")
        return PrintResult(success=True, message="Print cancelled.")

    def emergency_stop(self) -> PrintResult:
        """Stop the active print by cancelling its job: Prusa Link has no
        command that halts the machine itself.  When the cancel cannot be
        confirmed, the printer is read: no job running is a stop; anything
        else is said, with what to do at the printer."""
        try:
            return self.cancel_print()
        except PrinterError as exc:
            if exc.code == "NO_ACTIVE_JOB":
                raise PrinterError(
                    "No print is running on this printer, so there was no print to stop. Prusa Link has no "
                    "command that turns the heaters or motors off: if the printer is heating or moving, turn "
                    "it off at its power switch.",
                    code="NOTHING_TO_STOP",
                ) from None
            if self._get_active_job_id() is None and self._printer_answers():
                return PrintResult(
                    success=True,
                    message=(
                        "Print stopped. Prusa Link was slow to answer, so Kiln read the printer: "
                        "no print is running now."
                    ),
                )
            raise PrinterError(
                f"Kiln could not confirm the stop: {_plain_words.said(exc)} Look at the printer now. If it is "
                "still printing, moving or heating, turn it off at its power switch.",
                cause=exc, detail=getattr(exc, "detail", ""), code="STOP_NOT_CONFIRMED",
            ) from None

    def _printer_answers(self) -> bool:
        """Whether Prusa Link answers a status read right now."""
        try:
            self._get_json("/api/v1/status")
            return True
        except PrinterError:
            return False

    def pause_print(self) -> PrintResult:
        """Pause the currently running print job."""
        job_id = self._get_active_job_id()
        if job_id is None:
            raise PrinterError("No active job to pause.")

        self._request("PUT", f"/api/v1/job/{job_id}/pause")
        return PrintResult(success=True, message="Print paused.")

    def _resume_print_impl(self) -> PrintResult:
        """Resume a previously paused print job."""
        job_id = self._get_active_job_id()
        if job_id is None:
            raise PrinterError("No active job to resume.")

        self._request("PUT", f"/api/v1/job/{job_id}/resume")
        return PrintResult(success=True, message="Print resumed.")

    # ------------------------------------------------------------------
    # PrinterAdapter -- temperature control
    # ------------------------------------------------------------------

    def set_tool_temp(self, target: float) -> CommandVerdict:
        """Not natively supported by Prusa Link."""
        raise PrinterError(
            "Prusa Link does not support direct temperature control. "
            "Temperature is managed through G-code in print files."
        )

    def set_bed_temp(self, target: float) -> CommandVerdict:
        """Not natively supported by Prusa Link."""
        raise PrinterError(
            "Prusa Link does not support direct temperature control. "
            "Temperature is managed through G-code in print files."
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- G-code
    # ------------------------------------------------------------------

    def send_gcode(self, commands: list[str]) -> CommandVerdict:
        """Not supported by Prusa Link."""
        raise PrinterError(
            "Prusa Link does not support sending raw G-code commands. "
            "See: https://github.com/prusa3d/Prusa-Link/issues/832"
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- file deletion
    # ------------------------------------------------------------------

    def delete_file(self, file_path: str) -> bool:
        """Delete a G-code file from the printer's local storage."""
        preferred_root, normalized_path = self._split_storage_root(file_path)
        if not normalized_path:
            raise PrinterError("File path must not be empty.")

        encoded = quote(normalized_path, safe="/")
        roots = self._iter_file_roots(preferred=preferred_root)
        last_fallback_error: PrinterError | None = None
        for root in roots:
            try:
                self._request("DELETE", f"/api/v1/files/{root}/{encoded}")
                return True
            except PrinterError as exc:
                if self._is_storage_fallback_error(exc):
                    last_fallback_error = exc
                    continue
                raise

        root_list = ", ".join(roots)
        detail = f" Last error: {last_fallback_error}" if last_fallback_error else ""
        raise PrinterError(
            f"Kiln couldn't delete '{file_path}' from Prusa storage roots ({root_list}).{detail}",
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- reading a print file back
    # ------------------------------------------------------------------

    def _print_file_info(self, file_name: str) -> dict[str, Any]:
        """The printer's own record of *file_name* (``GET
        /api/v1/files/{storage}/{path}``), from the first storage root a
        start by that name would print it from."""
        roots, encoded, _ = self._print_target(file_name)
        for root in roots:
            try:
                info = self._get_json(f"/api/v1/files/{root}/{encoded}")
            except PrinterError as exc:
                if self._is_storage_fallback_error(exc):
                    continue
                raise
            if not isinstance(info, dict):
                raise PrinterError(
                    "The printer sent back a reply Kiln couldn't read.",
                    detail=f"file record for {root}/{encoded} is not an object",
                )
            return info
        raise PrinterError(
            f"the printer has no file by that name in its {' or '.join(roots)} storage",
        )

    @staticmethod
    def _is_folder(info: dict[str, Any]) -> bool:
        return str(info.get("type") or "").strip().upper() == "FOLDER"

    @staticmethod
    def _reported_size(info: dict[str, Any]) -> int | None:
        size = info.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            return None
        return size

    @staticmethod
    def _download_path(info: dict[str, Any]) -> str | None:
        """The download address the printer's record names for the file
        (``refs.download``), quoted for a URL on this printer, or ``None``
        when it names none.  Only an address on this printer is followed,
        so the API key never goes to another host."""
        refs = info.get("refs")
        href = refs.get("download") if isinstance(refs, dict) else None
        if not isinstance(href, str):
            return None
        href = href.strip()
        if not href.startswith("/") or href.startswith("//"):
            return None
        return quote(href, safe="/")

    def read_print_file(self, file_name: str) -> bytes | None:
        """The printer's own copy of *file_name*: the file a start by that
        name prints, fetched from the download address the printer's record
        of it names.  ``None`` when the printer names no download for it."""
        cap = read_back.READ_BACK_CAP_BYTES
        try:
            info = self._print_file_info(file_name)
        except PrinterError as exc:
            raise read_back.read_failed(file_name, exc) from exc
        if self._is_folder(info):
            raise read_back.read_failed(file_name, "that name is a folder on the printer, not a print file")
        href = self._download_path(info)
        if href is None:
            logger.debug("Prusa Link names no download for %s", file_name)
            return None
        size = self._reported_size(info)
        if size is not None and size > cap:
            raise read_back.too_big(file_name, cap)
        try:
            response = self._request("GET", href, stream=True, allow_redirects=False)
        except PrinterError as exc:
            raise read_back.read_failed(file_name, exc) from exc
        try:
            if response.status_code != 200:
                raise read_back.read_failed(
                    file_name, "the printer sent the download somewhere else instead of the file"
                )
            return read_back.collect_capped(
                response.iter_content(chunk_size=_READ_BACK_CHUNK_BYTES), file_name, cap
            )
        except RequestException as exc:
            raise read_back.read_failed(file_name, exc) from exc
        finally:
            response.close()

    def print_file_identity(self, file_name: str) -> tuple[int | None, int | None] | None:
        """``(size, time stamp)`` from the printer's record of *file_name*
        (``size`` and ``m_timestamp``), without sending the file; ``None``
        when the record is unreadable or carries neither."""
        try:
            info = self._print_file_info(file_name)
        except Exception:  # noqa: BLE001 -- an unknown identity is no identity
            logger.debug("Prusa Link record of %s not read", file_name, exc_info=True)
            return None
        if self._is_folder(info):
            return None
        size = self._reported_size(info)
        stamp = read_back.unix_time(info.get("m_timestamp"))
        if size is None and stamp is None:
            return None
        return size, stamp

    # ------------------------------------------------------------------
    # PrinterAdapter -- copying the printer's own files (read-only)
    # ------------------------------------------------------------------

    def _download(self, where: dict[str, Any]) -> requests.Response:
        """The streamed answer to a GET of the file *where* names on this printer; anything but the file raises."""
        parts = where_parts(where.get("path") if isinstance(where, dict) else None)
        if not parts:
            raise PrinterError("the place it names is not a file", code="FETCH_PATH_REFUSED")
        path = "/" + "/".join(quote(part, safe="") for part in parts)
        try:
            response = self._session.get(self._url(path), stream=True, timeout=self._timeout, allow_redirects=False)
        except RequestException as exc:
            raise PrinterError(f"Kiln couldn't reach Prusa Link: {_plain_words.said(exc)}.", cause=exc) from exc
        if response.status_code == 200:
            return response
        status = response.status_code
        response.close()
        if status in (401, 403):
            why = "Prusa Link refused the API key"
        elif status == 404:
            why = "the printer has no file there"
        else:
            why = "Prusa Link did not send it"
        raise PrinterError(f"Kiln couldn't read that file: {why}.", detail=f"HTTP {status} on GET {path}")

    def read_small_file(self, where: dict[str, Any], max_bytes: int) -> bytes | None:
        """The first *max_bytes* of a file on the printer's storage."""
        response = self._download(where)
        try:
            return head_of(response.iter_content(chunk_size=max(1, min(max_bytes, _READ_BACK_CHUNK_BYTES))), max_bytes)
        except RequestException as exc:
            raise PrinterError("Kiln couldn't read that file: the download from Prusa Link broke off.", cause=exc) from exc
        finally:
            response.close()

    def fetch_file(self, where: dict[str, Any], out: BinaryIO, max_bytes: int) -> int | None:
        """Write a file on the printer's storage to *out*."""
        response = self._download(where)
        try:
            declared = str(response.headers.get("Content-Length") or "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise over_cap()
            return write_capped(response.iter_content(chunk_size=_READ_BACK_CHUNK_BYTES), out, max_bytes)
        except RequestException as exc:
            raise PrinterError("Kiln couldn't copy that file: the download from Prusa Link broke off.", cause=exc) from exc
        finally:
            response.close()

    # ------------------------------------------------------------------
    # PrinterAdapter -- webcam snapshot
    # ------------------------------------------------------------------

    _CAMERA_SNAP_PATH: ClassVar[str] = "/api/v1/cameras/snap"

    def get_snapshot(self) -> bytes | None:
        """The printer's current camera picture, or ``None`` when it lists no camera."""
        if not self._has_own_camera():
            return None
        try:
            response = self._request("GET", self._CAMERA_SNAP_PATH)
        except PrinterError as exc:
            if self._is_http_error(exc, 404):
                # The printer says it has no camera now, whatever its list said before.
                self._camera_listed, self._camera_listed_at = False, time.monotonic()
                return None
            unreached = isinstance(exc.cause, (ReqConnectionError, Timeout))
            raise CameraStreamError(
                _plain_words.sentence(exc),
                code="CAMERA_UNREACHABLE" if unreached else "CAMERA_REFUSED",
                detail=exc.detail,
            ) from exc
        if response.status_code == 204 or not response.content:
            raise CameraStreamError(
                f"The printer's camera hasn't taken a picture yet. {_CAMERA_SCHEDULE_FIX}",
                code=_NO_CURRENT_PICTURE,
                detail=f"HTTP {response.status_code} from {self._CAMERA_SNAP_PATH}",
            )
        too_old = _picture_too_old(response.headers)
        if too_old:
            stamps = ", ".join(f"{name} {response.headers.get(name)}" for name in ("Last-Modified", "Expires", "Date"))
            raise CameraStreamError(too_old, code=_NO_CURRENT_PICTURE, detail=f"{self._CAMERA_SNAP_PATH}: {stamps}")
        return response.content

    def _own_camera_handshake(self) -> CameraHandshake:
        """Headers only, through the authenticated session: no picture is read."""
        from kiln.camera_check import handshake_address
        from kiln.printers.base import CAMERA_HANDSHAKE_ADDRESS_TIMEOUT

        answered, what = handshake_address(
            self._url(self._CAMERA_SNAP_PATH),
            timeout=CAMERA_HANDSHAKE_ADDRESS_TIMEOUT,
            session=self._session,
        )
        if answered:
            return CameraHandshake(True, "prusalink_cameras_snap", f"The printer's camera answered with {what}.")
        return CameraHandshake(
            False, "prusalink_cameras_snap", f"The printer's camera endpoint gave {what}."
        )

    # ------------------------------------------------------------------
    # Dunder helpers
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Filament handling — not available on this backend, said plainly
    # ------------------------------------------------------------------

    _FILAMENT_UNSUPPORTED_REASON = (
        "Prusa Link exposes no raw G-code endpoint, so there is no way to "
        "heat and drive the extruder (github.com/prusa3d/Prusa-Link/issues/832). "
        "Use the printer's own screen: Filament → Load / Unload / Purge."
    )

    def _load_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        raise FilamentHandlingUnsupported(
            f"{self.name} cannot load filament through Kiln: " + self._FILAMENT_UNSUPPORTED_REASON
        )

    def _unload_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        raise FilamentHandlingUnsupported(
            f"{self.name} cannot unload filament through Kiln: " + self._FILAMENT_UNSUPPORTED_REASON
        )

    def _purge_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        raise FilamentHandlingUnsupported(
            f"{self.name} cannot purge filament through Kiln: " + self._FILAMENT_UNSUPPORTED_REASON
        )

    def __repr__(self) -> str:
        return f"<PrusaLinkAdapter host={self._host!r}>"
