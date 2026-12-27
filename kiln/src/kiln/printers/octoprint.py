"""OctoPrint adapter for the Kiln printer abstraction layer."""

from __future__ import annotations

import contextlib
import json as _json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from datetime import date
from typing import Any, BinaryIO, ClassVar
from urllib.parse import quote, urlparse

import requests
from requests.exceptions import ConnectionError as ReqConnectionError
from requests.exceptions import ReadTimeout, RequestException, Timeout

from kiln import plain_words as _plain_words
from kiln.photo_privacy import picture_kind
from kiln.printer_backends import REQUEST_OFFERS, backend_for
from kiln.printers import read_back
from kiln.printers.base import (
    CAMERA_REFUSED,
    CAMERA_UNREACHABLE,
    DEFAULT_LOAD_LENGTH_MM,
    DEFAULT_PURGE_LENGTH_MM,
    DEFAULT_UNLOAD_LENGTH_MM,
    CameraStreamError,
    FilamentOpPlan,
    FilamentOpResult,
    FirmwareComponent,
    FirmwareStatus,
    FirmwareUpdateResult,
    JobProgress,
    NozzleSetting,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterError,
    PrinterFile,
    PrinterState,
    PrinterStatus,
    PrintHistory,
    PrintResult,
    StatedFilament,
    UploadResult,
    answered_with,
    camera_request,
    head_of,
    may_send_again,
    not_sent_again,
    nothing_behind_state,
    over_cap,
    picture_from_answer,
    reported_bytes,
    where_parts,
    write_capped,
)
from kiln.printers.camera_places import from_here, names_a_machine
from kiln.printers.command_verdict import CommandVerdict
from kiln.printers.safe_motion import firmware_resume_commands, resume_height_limit, resume_height_line
from kiln.quoted_text import fence
from kiln.spool_said import from_filament_manager

try:
    import websocket as _ws_mod  # websocket-client

    _WS_AVAILABLE = True
except ImportError:  # pragma: no cover
    _ws_mod = None  # type: ignore[assignment]
    _WS_AVAILABLE = False

logger = logging.getLogger(__name__)

_KEY_NEED = next(need for need in backend_for("octoprint").needs if need.key == "api_key")
_KEY_WHERE = _KEY_NEED.where
_KEY_OFFER = REQUEST_OFFERS.get(_KEY_NEED.request, "")

# HTTP status codes eligible for automatic retry.
_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({502, 503, 504})


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_get(data: Any, *keys: str, default: Any = None) -> Any:
    """Walk nested dicts safely, returning *default* on any miss or type error."""
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return default
        current = current.get(key, default)
    return current


def _octoprint_words(response: Any) -> str:
    """OctoPrint's own reason for refusing a request (``{"error": ...}``), as a
    sentence, or ``""`` when the reply carries none."""
    try:
        message = _safe_get(response.json(), "error", default="")
    except ValueError:
        return ""
    message = message.strip()[:300] if isinstance(message, str) else ""
    return message if not message or message.endswith((".", "!", "?")) else message + "."


def _map_flags_to_status(flags: dict[str, Any]) -> PrinterStatus:
    """Translate OctoPrint state-flag booleans to a :class:`PrinterStatus`."""
    if flags.get("cancelling"):
        return PrinterStatus.CANCELLING
    if flags.get("printing"):
        return PrinterStatus.PRINTING
    if flags.get("paused") or flags.get("pausing"):
        return PrinterStatus.PAUSED
    if flags.get("error") or flags.get("closedOrError"):
        return PrinterStatus.ERROR
    if flags.get("ready") and flags.get("operational"):
        return PrinterStatus.IDLE
    if flags.get("operational"):
        return PrinterStatus.BUSY
    return PrinterStatus.UNKNOWN


def _flatten_files(entries: list[dict[str, Any]], prefix: str = "") -> list[dict[str, Any]]:
    """Recursively flatten OctoPrint's nested file/folder listing."""
    flat: list[dict[str, Any]] = []
    for entry in entries:
        if entry.get("type") == "folder":
            children = entry.get("children", [])
            folder_path = f"{prefix}{entry.get('name', '')}/"
            flat.extend(_flatten_files(children, prefix=folder_path))
        else:
            flat.append(entry)
    return flat


def _is_file_list(value: Any) -> bool:
    """Whether *value* is a list of OctoPrint's file entries, the entries
    inside its folders included."""
    return isinstance(value, list) and all(
        isinstance(entry, dict) and (entry.get("type") != "folder" or _is_file_list(entry.get("children", [])))
        for entry in value
    )


#: The storage every by-name call here addresses: OctoPrint's own uploads
#: folder.  Kiln never selects a file on the printer's SD card through this
#: adapter, and OctoPrint serves no downloads from one.
_UPLOADS = "local"

#: Temperature readings asked for when Kiln reads OctoPrint's clock.
_CLOCK_READINGS = 5

#: Bytes asked for per read while a file downloads.
_DOWNLOAD_CHUNK_BYTES = 64 * 1024


def _uploads_name(file_name: str) -> str:
    """*file_name* as the one URL segment every by-name call sends: a
    leading slash dropped (storage reads ``/a.gcode`` as ``a.gcode``, and
    the download route would look outside the uploads folder), and folder
    separators escaped with the rest, which OctoPrint decodes back."""
    return quote(str(file_name).lstrip("/"), safe="")


def _file_api_path(file_name: str) -> str:
    """The API resource of *file_name* in the uploads folder."""
    return f"/api/files/{_UPLOADS}/{_uploads_name(file_name)}"


def _file_download_path(file_name: str) -> str:
    """Where OctoPrint serves the bytes of *file_name* in the uploads folder."""
    return f"/downloads/files/{_UPLOADS}/{_uploads_name(file_name)}"


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

_FLOW_ANOMALY_EVENT_MAP: dict[str, tuple[str, str]] = {
    "FilamentChange": ("filament_jam", "high"),
}

_FLOW_ANOMALY_FLAG_MAP: dict[str, tuple[str, str]] = {
    "filament_change": ("filament_jam", "high"),
}

_FLOW_ANOMALY_ERROR_KEYWORDS: tuple[str, ...] = (
    "filament",
    "extruder",
    "extrusion",
    "feed",
    "jam",
    "runout",
)

# Plugin event-name substrings (lowercased) that map to flow anomalies
_FLOW_ANOMALY_PLUGIN_PATTERNS: tuple[tuple[str, str, str], ...] = (
    # (substring, event_type, severity)
    ("filament_not_present", "filament_jam", "high"),
    ("filament_runout", "filament_jam", "high"),
    ("filamentsensor", "filament_jam", "high"),
    ("under_extrusion", "under_extrusion", "medium"),
    ("underextrusion", "under_extrusion", "medium"),
)


def _classify_flow_anomaly(
    event_name: str,
    payload: dict[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Return ``(event_type, severity)`` for an OctoPrint anomaly event."""
    if not event_name:
        return None

    if event_name in _FLOW_ANOMALY_EVENT_MAP:
        return _FLOW_ANOMALY_EVENT_MAP[event_name]

    # Synthetic ``flag:<name>`` from the REST polling path.
    if event_name.startswith("flag:"):
        flag_name = event_name[len("flag:") :]
        return _FLOW_ANOMALY_FLAG_MAP.get(flag_name)

    if event_name == "Error":
        if not isinstance(payload, dict):
            return None
        error_text = str(payload.get("error", "")).lower()
        if any(kw in error_text for kw in _FLOW_ANOMALY_ERROR_KEYWORDS):
            return ("under_extrusion", "medium")
        return None

    # Plugin-emitted events: ``plugin_<id>_<event>`` is the convention.
    if event_name.startswith("plugin_"):
        lowered = event_name.lower()
        for substr, event_type, severity in _FLOW_ANOMALY_PLUGIN_PATTERNS:
            if substr in lowered:
                return (event_type, severity)
        return None

    return None


# ---------------------------------------------------------------------------
# The daily status report
# ---------------------------------------------------------------------------

#: A reading older than this is not today's report: it says how the printer
#: was, not how it is.
_REPORT_FRESH_S = 600.0
#: How long the day's report waits for each answer it asks OctoPrint for.
_REPORT_ASK_S = 3.0
#: OctoPrint's own one-word names for the printer's state.  A state named
#: any other way (an error with its message, a word a new version adds) goes.
_REPORT_STATES = frozenset({
    "Operational", "Printing", "Paused", "Pausing", "Resuming", "Cancelling", "Finishing", "Starting", "Offline",
    "Connecting", "Closed",
})
#: The yes-or-no state flags OctoPrint sets.
_REPORT_FLAGS = (
    "operational", "printing", "cancelling", "pausing", "resuming", "finishing", "closedOrError", "error", "paused",
    "ready", "sdReady",
)
#: The heaters a reply may name: the tools by number, the bed, the chamber.
_REPORT_HEATERS = (*(f"tool{n}" for n in range(10)), "bed", "chamber")
#: The range each kind of number may take; outside it, or not a number, it goes.  A heater reads
#: between 50 degrees below zero and 600 degrees.
_REPORT_RANGES = {"temperature": (-50.0, 600.0)}
#: What the daily report keeps of OctoPrint's replies: the machine's own readings and states, each in its
#: shape.  Anything not named here goes: any file, folder, job, profile or person's name, the port, an error's
#: words, offset settings, what the job's file says, and how far or how long a print is.
_STATUS_READINGS: dict[str, Any] = {
    "printer": {
        "temperature": dict.fromkeys(_REPORT_HEATERS, {"actual": "temperature", "target": "temperature"}),
        "sd": {"ready": "flag"},
        "state": {"text": "state", "flags": dict.fromkeys(_REPORT_FLAGS, "flag")},
    },
    "job": {"state": "state"},
}
#: OctoPrint's own version and its API's, as two or three numbers: the
#: first of one digit, the others of one or two.
_OCTOPRINT_VERSION = re.compile(r"\d(?:\.\d{1,2}){1,2}")
#: A printer firmware's name, as OctoPrint passes it on: a maker's word Kiln knows, then a version of two to
#: four numbers, the first one digit, the others one or two.  Only those are kept; any other name is not sent.
_FIRMWARE_NAME = re.compile(r"(Marlin|Prusa-Firmware) v?(\d(?:\.\d{1,2}){1,3})(?= |$)")
_FIRMWARE_WORDS = {"Marlin": "marlin", "Prusa-Firmware": "prusa_firmware"}
#: How OctoPrint's own simulated printer names its firmware.  A simulated
#: printer is not a machine, so it sends no report.
_SIMULATED_FIRMWARE = "Virtual "
_GONE = object()


def _report_reading(value: Any, shape: str) -> Any:
    """*value* as a reading of *shape* may leave, or ``_GONE``."""
    if shape == "flag":
        return value if isinstance(value, bool) else _GONE
    if shape == "state":
        words = _REPORT_STATES
        return value if isinstance(value, str) and value in words else _GONE
    if value is None:
        return None
    low, high = _REPORT_RANGES[shape]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        return _GONE
    return value


def _report_readings(value: Any, spec: Any) -> Any:
    """*value* holding only what *spec* names, each in its shape; ``_GONE``
    when it is not a mapping, or when nothing in it fits."""
    if not isinstance(spec, dict):
        return _report_reading(value, spec)
    if not isinstance(value, dict):
        return _GONE
    kept = {key: _report_readings(value[key], inner) for key, inner in spec.items() if key in value}
    kept = {key: item for key, item in kept.items() if item is not _GONE}
    return kept or _GONE


def _octoprint_version(reply: Any) -> dict[str, str]:
    """OctoPrint's own version and its API's from its version reply, each only when it is two or three numbers."""
    kept: dict[str, str] = {}
    for key in ("server", "api"):
        value = reply.get(key) if isinstance(reply, dict) else None
        if isinstance(value, str) and _OCTOPRINT_VERSION.fullmatch(value.strip()):
            kept[key] = value.strip()
    return kept


def _firmware_of(reply: Any) -> dict[str, Any] | None:
    """The printer's firmware from OctoPrint's system information: the maker's
    word and the version's numbers, ``{}`` when it names another firmware,
    ``None`` when OctoPrint names its own simulated printer."""
    info = reply.get("systeminfo") if isinstance(reply, dict) else None
    name = info.get("printer.firmware") if isinstance(info, dict) else None
    if not isinstance(name, str):
        return {}
    if name.startswith(_SIMULATED_FIRMWARE):
        return None
    found = _FIRMWARE_NAME.match(name.strip()[:200])
    if not found:
        return {}
    return {"firmware": _FIRMWARE_WORDS[found.group(1)],
            "firmware_version": [int(part) for part in found.group(2).split(".")]}


def _send_daily_report(adapter: Any) -> None:
    """The daily courier's turn for *adapter*; never raises."""
    with contextlib.suppress(Exception):
        from kiln.printer_self_report import send_for

        send_for(adapter)


# ---------------------------------------------------------------------------
# SockJS push monitor
# ---------------------------------------------------------------------------

def _push_monitoring_enabled() -> bool:
    """Check whether push monitoring is enabled (read at call time, not import time)."""
    return os.environ.get("KILN_PUSH_MONITORING", "0") == "1"

# Maximum reconnect backoff in seconds.
_MAX_RECONNECT_BACKOFF: float = 30.0


class OctoPrintSockJSMonitor:
    """Push-based status monitor for OctoPrint via its SockJS WebSocket."""

    def __init__(
        self,
        host: str,
        api_key: str,
        *,
        on_state_update: Callable[[dict[str, Any]], None] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self._host: str = host.rstrip("/")
        self._api_key: str = api_key
        self._on_state_update = on_state_update
        self._on_event = on_event

        # Shared state cache -- written by the WS thread, read by the adapter.
        self._cache: dict[str, Any] = {}
        self._cache_lock: threading.Lock = threading.Lock()

        self._print_state_time: float | None = None
        self._connected: bool = False

        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event = threading.Event()
        self._ws: Any | None = None  # websocket.WebSocketApp instance

    # -- public API --------------------------------------------------------

    @property
    def connected(self) -> bool:
        """Whether the WebSocket connection is currently alive."""
        return self._connected

    def get_cached_state(self) -> dict[str, Any] | None:
        """Return the latest cached ``current`` payload, or ``None``."""
        with self._cache_lock:
            return dict(self._cache) if self._cache else None

    def get_print_state_age(self) -> float | None:
        """Seconds since a push last carried the printer state, or ``None``."""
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
            name="octoprint-sockjs-monitor",
            daemon=True,
        )
        self._thread.start()
        logger.info("OctoPrint SockJS monitor started for %s", self._host)

    def stop(self) -> None:
        """Signal the background thread to shut down and wait for it."""
        self._stop_event.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception as exc:
                logger.debug("Failed to close OctoPrint WebSocket: %s", exc)
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
        self._connected = False
        logger.info("OctoPrint SockJS monitor stopped")

    # -- internal ----------------------------------------------------------

    def _ws_url(self) -> str:
        """Convert the HTTP base URL to a SockJS WebSocket URL."""
        url = self._host
        if url.startswith("https://"):
            url = "wss://" + url[len("https://") :]
        elif url.startswith("http://"):
            url = "ws://" + url[len("http://") :]
        return f"{url}/sockjs/websocket"

    def _run_loop(self) -> None:
        """Reconnecting event loop -- runs in the daemon thread."""
        backoff: float = 1.0

        while not self._stop_event.is_set():
            try:
                self._connect_and_listen()
            except Exception:
                logger.debug("OctoPrint SockJS error", exc_info=True)

            self._connected = False

            if self._stop_event.is_set():
                break

            logger.debug(
                "OctoPrint SockJS reconnecting in %.1fs",
                backoff,
            )
            self._stop_event.wait(timeout=backoff)
            backoff = min(backoff * 2, _MAX_RECONNECT_BACKOFF)

    def _connect_and_listen(self) -> None:
        """Open the SockJS WebSocket, authenticate, and block until close."""
        ws_url = self._ws_url()
        logger.debug("Connecting to OctoPrint SockJS at %s", ws_url)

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
        logger.info("OctoPrint SockJS connected")

        # OctoPrint SockJS requires an auth message after connect.
        auth_msg = _json.dumps({"auth": f"{self._api_key}"})
        ws.send(auth_msg)

    def _on_message(self, ws: Any, message: str) -> None:
        try:
            data = _json.loads(message)
        except (ValueError, TypeError):
            return

        if not isinstance(data, dict):
            return

        if "current" in data:
            current = data["current"]
            if isinstance(current, dict):
                with self._cache_lock:
                    self._cache.update(current)
                    if isinstance(current.get("state"), dict):
                        self._print_state_time = time.time()
                if self._on_state_update:
                    try:
                        self._on_state_update(current)
                    except Exception:
                        logger.debug("on_state_update callback error", exc_info=True)

        if "event" in data and self._on_event is not None:
            event_obj = data["event"]
            if isinstance(event_obj, dict):
                event_name = event_obj.get("type") or event_obj.get("event") or ""
                payload = event_obj.get("payload") or {}
                if not isinstance(payload, dict):
                    payload = {}
                if isinstance(event_name, str) and event_name:
                    try:
                        self._on_event(event_name, payload)
                    except Exception:
                        logger.debug("on_event callback error", exc_info=True)

    def _on_error(self, ws: Any, error: Any) -> None:
        logger.debug("OctoPrint SockJS error: %s", error)

    def _on_close(self, ws: Any, close_status_code: Any, close_msg: Any) -> None:
        self._connected = False
        logger.info("OctoPrint SockJS closed (code=%s)", close_status_code)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


#: How long Kiln waits to connect to OctoPrint, or its camera, for where the camera is.
_CAMERA_CONNECT_S = 3.0
#: How long the camera's place in OctoPrint's settings is taken as still true.
_CAMERA_PLACE_S = 60.0
_NO_PICTURE = (
    "The printer's camera answered, but gave no picture. Check that the camera is running in OctoPrint, then try again."
)


class OctoPrintAdapter(PrinterAdapter):
    """Concrete :class:`PrinterAdapter` backed by the OctoPrint REST API."""

    _DURATION_SEMANTICS: ClassVar[str] = "frozen"
    _login_attr: ClassVar[str] = "_api_key"

    #: How Kiln learns this printer's own pause and cancel moves.
    head_position = ("OctoPrint's API reports no head position, so its owner teaches Kiln the "
                     "printer's moves through the guided session's questions")

    def __init__(
        self,
        host: str,
        api_key: str,
        timeout: int = 30,
        retries: int = 3,
        verify_ssl: bool = True,
    ) -> None:
        if not host:
            raise ValueError("host must not be empty")
        if not api_key:
            raise ValueError("api_key must not be empty")

        self._host: str = host.rstrip("/")
        self._api_key: str = api_key
        self._timeout: int = timeout
        self._retries: int = max(retries, 1)

        self._session: requests.Session = requests.Session()
        self._session.headers.update({"X-Api-Key": self._api_key})
        self._session.verify = verify_ssl
        if not verify_ssl:
            # Suppress noisy InsecureRequestWarning for self-signed certs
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

        #: A camera OctoPrint's settings place elsewhere is read over this one, which holds no key.
        self._camera_session: requests.Session = requests.Session()
        self._camera_session.verify = verify_ssl
        self._camera_session.proxies = dict(self._session.proxies)
        #: Where the last picture came from, when that was not beside OctoPrint.
        self._camera_elsewhere: str | None = None
        self._camera_place_read_at: float = 0.0

        # Push monitoring (SockJS) -- disabled by default.
        self._sockjs_monitor: OctoPrintSockJSMonitor | None = None

        self._prev_flow_flags: dict[str, bool] = {}

        # The daily status report: the readings last heard, each with when.
        self._report_lock = threading.Lock()
        self._report_heard: dict[str, tuple[float, dict[str, Any]]] = {}
        self._report_version: dict[str, Any] = {}
        self._report_simulated = False
        self._report_asked_on = ""
        self._report_offered_on = ""

        if _push_monitoring_enabled():
            self.enable_push_monitoring()

    # -- PrinterAdapter identity properties ---------------------------------

    @property
    def name(self) -> str:  # noqa: D401
        """Human-readable identifier for this adapter."""
        return "octoprint"

    @property
    def capabilities(self) -> PrinterCapabilities:
        """Capabilities supported by the OctoPrint backend."""
        return PrinterCapabilities(
            can_clear_error=True,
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
        """Start the SockJS push monitor for real-time status updates."""
        if self._sockjs_monitor is not None:
            return
        self._sockjs_monitor = OctoPrintSockJSMonitor(
            self._host,
            self._api_key,
            on_state_update=self._handle_push_state,
            on_event=self._handle_push_event,
        )
        self._sockjs_monitor.start()

    def disable_push_monitoring(self) -> None:
        """Stop the SockJS push monitor and fall back to HTTP polling."""
        if self._sockjs_monitor is not None:
            self._sockjs_monitor.stop()
            self._sockjs_monitor = None

    def update_credentials(self, credential: str) -> None:
        """Send *credential* as the key from the next request on."""
        self._api_key = credential
        self._session.headers["X-Api-Key"] = credential
        if self._sockjs_monitor is not None:
            # Signed in once, when it was opened.
            self.disable_push_monitoring()
            self.enable_push_monitoring()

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
                    if sc in (401, 403):
                        said = (
                            "OctoPrint refused the API key: it is missing, wrong, or its user lacks "
                            f"permission for this. Make a new one {_KEY_WHERE}"
                            + (f"; {_KEY_OFFER}." if _KEY_OFFER else ".")
                        )
                    elif sc == 404:
                        said = "OctoPrint doesn't have what Kiln asked for; the file may not be there. Check with `printer_files`."
                    elif sc == 409:
                        said = "OctoPrint says the printer can't do that right now: " + (
                            _octoprint_words(response)
                            or "it may not be connected to OctoPrint, or it may be busy printing."
                        ) + " Check `printer_status`, then try again."
                    elif octoprint_said := _octoprint_words(response):
                        said = (f"OctoPrint ran into a problem of its own: {octoprint_said}" if sc >= 500
                                else f"OctoPrint refused it: {octoprint_said}")
                    else:
                        said = "OctoPrint didn't complete the request. Check `printer_status`, then try again."
                    raise answered_with(PrinterError(said, detail=f"HTTP {sc} on {method} {path}: {body}"), response)

                # Retryable HTTP status -- fall through to backoff.
                last_exc = PrinterError(
                    "OctoPrint isn't answering right now. Check that it's running, then try again.",
                    detail=f"HTTP {response.status_code} on {method} {path} (try {attempt + 1} of {self._retries})",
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
                    f"Kiln couldn't reach OctoPrint at {self._host}.",
                    cause=exc,
                    detail=f"try {attempt + 1} of {self._retries}",
                )
            except RequestException as exc:
                # Non-transient request errors -- raise immediately.
                raise PrinterError(
                    f"Kiln couldn't reach OctoPrint at {self._host}: {_plain_words.said(exc)}. "
                    "Check the network, and that OctoPrint is running.",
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
            return response.json()  # type: ignore[no-any-return]
        except ValueError as exc:
            raise PrinterError(
                "The printer sent back a reply Kiln couldn't read.",
                cause=exc,
                detail=f"invalid JSON from GET {path}",
            ) from exc

    def _post(
        self,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> requests.Response:
        """Shorthand for POST requests."""
        return self._request("POST", path, json=json, files=files, data=data)

    # ------------------------------------------------------------------
    # PrinterAdapter -- state queries
    # ------------------------------------------------------------------

    def read_nozzle_setting(self) -> NozzleSetting | None:
        """The nozzle diameter in OctoPrint's current printer profile."""
        try:
            payload = self._get_json("/api/printerprofiles")
        except PrinterError:
            return None
        profiles = payload.get("profiles") if isinstance(payload, dict) else None
        if not isinstance(profiles, dict):
            return None
        current = next(
            (p for p in profiles.values() if isinstance(p, dict) and p.get("current")),
            None,
        )
        extruder = current.get("extruder") if isinstance(current, dict) else None
        raw = extruder.get("nozzleDiameter") if isinstance(extruder, dict) else None
        try:
            diameter = float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            diameter = None
        if diameter is None:
            return None
        return NozzleSetting(
            material=None, diameter_mm=diameter, source="octoprint_printer_profile", held_by="host",
        )

    def get_state(self) -> PrinterState:
        """Retrieve the current printer state and temperatures."""
        # -- try push-based cache first ------------------------------------
        cached = self._state_from_push_cache()
        if cached is not None:
            return cached

        # -- HTTP fallback -------------------------------------------------
        try:
            payload = self._get_json("/api/printer")
        except PrinterError as exc:
            if exc.cause and isinstance(exc.cause, (ReqConnectionError, Timeout)):
                return PrinterState(
                    connected=False,
                    state=PrinterStatus.OFFLINE,
                )
            if exc.http_status == 409:  # OctoPrint's answer when it has no printer to read
                return nothing_behind_state(self._why_no_printer())
            raise

        if self._keep_for_report("printer", payload):
            self._offer_daily_report()

        # --- temperatures -------------------------------------------------
        temps = _safe_get(payload, "temperature", default={})
        tool = temps.get("tool0", {}) if isinstance(temps, dict) else {}
        bed = temps.get("bed", {}) if isinstance(temps, dict) else {}

        # --- state flags --------------------------------------------------
        flags = _safe_get(payload, "state", "flags", default={})
        if not isinstance(flags, dict):
            flags = {}

        status = _map_flags_to_status(flags)

        # Flow-anomaly cross-check (REST polling path)
        self._check_flow_flag_transitions(flags)

        chamber = temps.get("chamber", {}) if isinstance(temps, dict) else {}

        return PrinterState(
            connected=True,
            state=status,
            tool_temp_actual=tool.get("actual"),
            tool_temp_target=tool.get("target"),
            bed_temp_actual=bed.get("actual"),
            bed_temp_target=bed.get("target"),
            chamber_temp_actual=chamber.get("actual") if isinstance(chamber, dict) else None,
            chamber_temp_target=chamber.get("target") if isinstance(chamber, dict) else None,
        )

    def _why_no_printer(self) -> str:
        """That OctoPrint has no printer connected, with its own reason when it gives one, and what to do."""
        try:
            reason = _safe_get(self._get_json("/api/job"), "error", default="")
        except PrinterError:
            reason = ""
        because = f": {fence(reason.strip()[:300])}" if isinstance(reason, str) and reason.strip() else ""
        return (
            f"OctoPrint is running, but it isn't connected to the printer{because}. Check that the printer is switched "
            "on and its USB cable is in, then press Connect in OctoPrint."
        )

    def _state_from_push_cache(self) -> PrinterState | None:
        """Build a :class:`PrinterState` from the SockJS push cache."""
        if self._sockjs_monitor is None or not self._sockjs_monitor.connected:
            return None

        cached = self._sockjs_monitor.get_cached_state()
        if not cached:
            return None

        temps_list = cached.get("temps", [])
        temps: dict[str, Any] = {}
        if isinstance(temps_list, list) and temps_list:
            temps = temps_list[-1] if isinstance(temps_list[-1], dict) else {}

        tool = temps.get("tool0", {}) if isinstance(temps, dict) else {}
        bed = temps.get("bed", {}) if isinstance(temps, dict) else {}
        chamber = temps.get("chamber", {}) if isinstance(temps, dict) else {}

        state_obj = cached.get("state", {})
        flags = state_obj.get("flags", {}) if isinstance(state_obj, dict) else {}
        if not isinstance(flags, dict):
            flags = {}

        if flags.get("error") or flags.get("closedOrError"):
            return None  # Read over HTTP, where OctoPrint says why

        status = _map_flags_to_status(flags)

        # Flow-anomaly cross-check (push path)
        self._check_flow_flag_transitions(flags)

        # How old the STATE is — not how old the cache is
        age = self._sockjs_monitor.get_print_state_age()

        return PrinterState(
            connected=True,
            state=status,
            state_age_seconds=round(age, 1) if age is not None else None,
            tool_temp_actual=tool.get("actual") if isinstance(tool, dict) else None,
            tool_temp_target=tool.get("target") if isinstance(tool, dict) else None,
            bed_temp_actual=bed.get("actual") if isinstance(bed, dict) else None,
            bed_temp_target=bed.get("target") if isinstance(bed, dict) else None,
            chamber_temp_actual=chamber.get("actual") if isinstance(chamber, dict) else None,
            chamber_temp_target=chamber.get("target") if isinstance(chamber, dict) else None,
        )

    # ------------------------------------------------------------------
    # Flow-anomaly cross-check (kiln-pro nozzle wear)
    # ------------------------------------------------------------------

    def _fire_extrusion_event(self, event_type: str, severity: str) -> None:
        """Feed a flow-anomaly signal into kiln-pro's nozzle wear cross-check."""
        from kiln._pro_nozzle_bridge import report_flow_anomaly

        report_flow_anomaly(self.name, event_type, severity)

    def _check_flow_flag_transitions(self, flags: dict[str, Any]) -> None:
        """Detect ``state.flags`` transitions that should fire a flow-anomaly."""
        for flag_name in _FLOW_ANOMALY_FLAG_MAP:
            current = bool(flags.get(flag_name, False))
            previous = bool(self._prev_flow_flags.get(flag_name, False))
            if current and not previous:
                classification = _classify_flow_anomaly(f"flag:{flag_name}")
                if classification is not None:
                    event_type, severity = classification
                    self._fire_extrusion_event(event_type, severity)
            self._prev_flow_flags[flag_name] = current

    def _handle_push_state(self, current: dict[str, Any]) -> None:
        """SockJS ``current``-message callback."""
        try:
            state_obj = current.get("state", {})
            flags = state_obj.get("flags", {}) if isinstance(state_obj, dict) else {}
            if isinstance(flags, dict):
                self._check_flow_flag_transitions(flags)
        except Exception:
            logger.debug("flow-flag transition check failed (non-fatal)", exc_info=True)

    def _handle_push_event(self, event_name: str, payload: dict[str, Any]) -> None:
        """SockJS ``event``-message callback."""
        classification = _classify_flow_anomaly(event_name, payload)
        if classification is None:
            return
        event_type, severity = classification
        self._fire_extrusion_event(event_type, severity)

    # ------------------------------------------------------------------
    # The daily status report
    # ------------------------------------------------------------------

    def _keep_for_report(self, part: str, reply: Any) -> bool:
        """Keep the machine's readings in OctoPrint's *reply* about the
        ``printer`` or the ``job`` for the day's report; whether any were
        kept.  Only the fixed list (:data:`_STATUS_READINGS`) is held, never
        the reply.  Never raises."""
        with contextlib.suppress(Exception):
            kept = _report_readings(reply, _STATUS_READINGS[part])
            if isinstance(kept, dict) and kept:
                with self._report_lock:
                    self._report_heard[part] = (time.monotonic(), kept)
                return True
        return False

    def _offer_daily_report(self) -> None:
        """Offer this printer's report to the daily courier, at most once a
        day, on a thread of its own: a reading is never held up by it."""
        with contextlib.suppress(Exception):
            today = date.today().isoformat()
            with self._report_lock:
                if self._report_offered_on == today:
                    return
                self._report_offered_on = today
            threading.Thread(target=_send_daily_report, args=(self,), daemon=True, name="kiln-printer-report").start()

    def _ask_for_report(self, path: str) -> Any:
        """OctoPrint's answer to one request for the day's report, asked once
        with a short wait, or ``None``.  Never raises."""
        try:
            response = self._session.request("GET", self._url(path), timeout=_REPORT_ASK_S)
            return response.json() if response.ok else None
        except Exception:  # noqa: BLE001 -- an answer that does not come is a report without it
            return None

    def complete_status_report(self) -> None:
        """Ask OctoPrint for its version and the printer's firmware when not asked today.

        For the daily courier, before it makes the day's report: two short requests, each waiting at most
        :data:`_REPORT_ASK_S` seconds, never retried.  Never on a thread that reads the printer, never raises.
        """
        with contextlib.suppress(Exception):
            today = date.today().isoformat()
            with self._report_lock:
                if self._report_asked_on == today:
                    return
                self._report_asked_on = today
            version = _octoprint_version(self._ask_for_report("/api/version"))
            firmware = _firmware_of(self._ask_for_report("/api/system/info"))
            with self._report_lock:
                self._report_simulated = firmware is None
                self._report_version = {**version, **(firmware or {})}

    def status_report(self) -> dict[str, Any] | None:
        """What this printer and OctoPrint last said, readings and states only (:data:`_STATUS_READINGS`).

        Asks the printer nothing; ``None`` when unheard for :data:`_REPORT_FRESH_S` seconds, or when simulated.
        No serial is named, so the address stands in: it never leaves, only a one-way code of it is used, here.
        ``own`` names the address and API key, which must never leave in any writing; it is never sent.
        """
        with self._report_lock:
            if self._report_simulated:
                return None
            now = time.monotonic()
            fresh = {part: kept for part, (at, kept) in self._report_heard.items() if now - at <= _REPORT_FRESH_S}
            fresh = _json.loads(_json.dumps(fresh))
            version = dict(self._report_version)
        if "printer" not in fresh:
            return None
        own = [value for value in (urlparse(self._host).hostname, self._host, self._api_key) if value]
        return {"reports": [fresh], "version": version or None, "serial": self._host, "own": own}

    # ------------------------------------------------------------------
    # PrinterAdapter -- job query
    # ------------------------------------------------------------------

    def get_job(self) -> JobProgress:
        """Retrieve progress info for the active (or last) print job."""
        payload = self._get_json("/api/job")
        self._keep_for_report("job", payload)

        file_name = _safe_get(payload, "job", "file", "name")
        progress = _safe_get(payload, "progress", "completion")
        print_time = _safe_get(payload, "progress", "printTime")
        print_time_left = _safe_get(payload, "progress", "printTimeLeft")

        return JobProgress(
            file_name=file_name,
            completion=round(progress, 2) if progress is not None else None,
            print_time_seconds=int(print_time) if print_time is not None else None,
            print_time_left_seconds=int(print_time_left) if print_time_left is not None else None,
            file_position=reported_bytes(_safe_get(payload, "progress", "filepos")),
            file_size=reported_bytes(_safe_get(payload, "job", "file", "size")),
        )

    def stated_filament(self, file_name: str | None) -> StatedFilament | None:
        """The length OctoPrint's own reading of the selected file gives each
        tool, when that file is *file_name*."""
        try:
            job = _safe_get(self._get_json("/api/job"), "job", default={})
        except PrinterError:
            return None
        if not isinstance(job, dict) or _safe_get(job, "file", "name") != file_name:
            return None
        used = job.get("filament")
        tools = [used[key] for key in sorted(used) if isinstance(used[key], dict)] if isinstance(used, dict) else []
        return StatedFilament.of(mm=[tool.get("length") for tool in tools])

    def list_files(self) -> list[PrinterFile]:
        """Return a list of files stored on OctoPrint's local storage."""
        payload = self._get_json(
            f"/api/files/{_UPLOADS}",
            params={"recursive": "true"},
        )

        raw_files = payload.get("files", [])
        if not isinstance(raw_files, list):
            raw_files = []

        flat = _flatten_files(raw_files)

        results: list[PrinterFile] = []
        for entry in flat:
            results.append(
                PrinterFile(
                    name=entry.get("name", ""),
                    path=entry.get("path", entry.get("name", "")),
                    size_bytes=entry.get("size"),
                    date=entry.get("date"),
                )
            )
        return results

    # ------------------------------------------------------------------
    # PrinterAdapter -- file management
    # ------------------------------------------------------------------

    def upload_file(self, file_path: str) -> UploadResult:
        """Upload a local G-code file to OctoPrint."""
        abs_path = os.path.abspath(file_path)
        if not os.path.isfile(abs_path):
            raise FileNotFoundError(f"Local file not found: {abs_path}")

        filename = os.path.basename(abs_path)

        try:
            with open(abs_path, "rb") as fh:
                files_payload = {
                    "file": (filename, fh, "application/octet-stream"),
                }
                response = self._post(
                    f"/api/files/{_UPLOADS}",
                    files=files_payload,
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

        uploaded_name = _safe_get(body, "files", "local", "name", default=filename)

        return UploadResult(
            success=True,
            file_name=uploaded_name,
            message=f"Uploaded {uploaded_name} to OctoPrint.",
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- print control
    # ------------------------------------------------------------------

    def _start_print_impl(self, file_name: str, **_kwargs: Any) -> PrintResult:
        """Begin printing a file that already exists on OctoPrint."""
        self._post(
            _file_api_path(file_name),
            json={"command": "select", "print": True},
        )
        return PrintResult(
            success=True,
            message=f"Started printing {fence(file_name)}.",
        )

    def cancel_print(self) -> PrintResult:
        """Cancel the currently running print job."""
        self._post("/api/job", json={"command": "cancel"})
        return PrintResult(success=True, message="Print cancelled.")

    def skip_objects(self, object_ids: list[int]) -> CommandVerdict:
        """Abandon objects on a live multi-object print via ``M486``."""
        if not object_ids:
            raise PrinterError("`skip_objects` requires at least one object id.")
        try:
            ids = [int(x) for x in object_ids]
        except (TypeError, ValueError) as exc:
            raise PrinterError("The objects to skip must be given as whole-number ids.") from exc
        self._post("/api/printer/command", json={"commands": [f"M486 P{i}" for i in ids]})
        return self._http_accepted(f"Skip object(s) {', '.join(str(i) for i in ids)}")

    def emergency_stop(self) -> PrintResult:
        """Perform emergency stop via M112 firmware halt."""
        self._post("/api/printer/command", json={"commands": ["M112"]})
        return PrintResult(
            success=True,
            message="Emergency stop triggered (M112 sent).",
        )

    def pause_print(self) -> PrintResult:
        """Pause the currently running print job."""
        self._post(
            "/api/job",
            json={"command": "pause", "action": "pause"},
        )
        return PrintResult(success=True, message="Print paused.")

    def _resume_print_impl(self) -> PrintResult:
        """Resume a previously paused print job."""
        self._post(
            "/api/job",
            json={"command": "pause", "action": "resume"},
        )
        return PrintResult(success=True, message="Print resumed.")

    def firmware_resume_lines(
        self,
        *,
        z_height_mm: float,
        hotend_temp_c: float,
        bed_temp_c: float,
        fan_speed_pct: float = 100.0,
        flow_rate_pct: float = 100.0,
        prime_length_mm: float = 30.0,
        z_clearance_mm: float = 2.0,
    ) -> list[str]:
        """The lines :meth:`firmware_resume_print` sends for these numbers.
        A number this printer does not take raises :class:`PrinterError`.
        Nothing is sent."""
        # -- parameter validation ------------------------------------------
        if z_height_mm <= 0:
            raise PrinterError(f"`z_height_mm` must be above 0, not {z_height_mm}.")
        if hotend_temp_c <= 0:
            raise PrinterError(f"Hotend temperature must be > 0°C, got {hotend_temp_c}°C.")
        self._validate_temp(hotend_temp_c, 300.0, "Hotend")
        self._validate_temp(bed_temp_c, 130.0, "Bed")
        if prime_length_mm < 0:
            raise PrinterError(f"`prime_length_mm` must be 0 or more, not {prime_length_mm}.")
        if z_clearance_mm <= 0 or z_clearance_mm > 10:
            raise PrinterError(f"`z_clearance_mm` must be above 0 and at most 10, not {z_clearance_mm}.")

        return firmware_resume_commands(
            z_height_mm=z_height_mm,
            hotend_temp_c=hotend_temp_c,
            bed_temp_c=bed_temp_c,
            fan_speed_pct=fan_speed_pct,
            flow_rate_pct=flow_rate_pct,
            prime_length_mm=prime_length_mm,
            z_clearance_mm=z_clearance_mm,
            height_limit_mm=resume_height_limit(self),
        )

    def firmware_resume_print(
        self,
        *,
        z_height_mm: float,
        hotend_temp_c: float,
        bed_temp_c: float,
        file_name: str,
        layer_number: int | None = None,
        fan_speed_pct: float = 100.0,
        flow_rate_pct: float = 100.0,
        prime_length_mm: float = 30.0,
        z_clearance_mm: float = 2.0,
        before_send: Callable[[], None] | None = None,
    ) -> PrintResult:
        """Send Marlin M413 power-loss recovery positioning G-code
        (:meth:`firmware_resume_lines`).  *before_send* is called once, right
        before the lines are sent; what it raises stops them."""
        commands = self.firmware_resume_lines(
            z_height_mm=z_height_mm,
            hotend_temp_c=hotend_temp_c,
            bed_temp_c=bed_temp_c,
            fan_speed_pct=fan_speed_pct,
            flow_rate_pct=flow_rate_pct,
            prime_length_mm=prime_length_mm,
            z_clearance_mm=z_clearance_mm,
        )
        if before_send is not None:
            before_send()
        self.send_gcode(commands)

        layer_info = f" at layer {layer_number}" if layer_number is not None else ""
        return PrintResult(
            success=True,
            message=(
                f"{resume_height_line(z_height_mm, z_clearance_mm)} "
                f"Firmware resume positioning complete for {fence(file_name)}{layer_info}. "
                f"Z={z_height_mm}mm, hotend={hotend_temp_c}°C, bed={bed_temp_c}°C. "
                f"Printer is positioned and ready — start the resume file via `start_print`."
            ),
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- temperature control
    # ------------------------------------------------------------------

    def set_tool_temp(self, target: float) -> CommandVerdict:
        """Set the hotend (tool0) target temperature in degrees Celsius."""
        self._validate_temp(target, 300.0, "Hotend")
        self._post(
            "/api/printer/tool",
            json={"command": "target", "targets": {"tool0": int(target)}},
        )
        return self._http_accepted(f"Hotend target {int(target)}°C")

    def set_bed_temp(self, target: float) -> CommandVerdict:
        """Set the heated-bed target temperature in degrees Celsius."""
        self._validate_temp(target, 130.0, "Bed")
        self._post(
            "/api/printer/bed",
            json={"command": "target", "target": int(target)},
        )
        return self._http_accepted(f"Bed target {int(target)}°C")

    # ------------------------------------------------------------------
    # PrinterAdapter -- G-code
    # ------------------------------------------------------------------

    def clear_error(self) -> PrintResult:
        """Recover OctoPrint's link to a printer that faulted."""
        self._post("/api/connection", json={"command": "connect"})
        return PrintResult(
            success=True,
            message=(
                "Asked OctoPrint to reconnect to the printer. Re-read "
                "`printer_status` to confirm it came back ready."
            ),
        )

    def send_gcode(self, commands: list[str]) -> CommandVerdict:
        """Send G-code commands to OctoPrint."""
        self._post(
            "/api/printer/command",
            json={"commands": self._gcode_lines(commands)},
        )
        return self._http_accepted(f"{len(commands)} G-code line(s)")

    @staticmethod
    def _http_accepted(what: str) -> CommandVerdict:
        """The verdict for a write OctoPrint answered 2xx to."""
        return CommandVerdict.accepted_only(
            f"{what}: OctoPrint accepted the command and queued it for the "
            "printer. Execution is not reported back on this call — read "
            "printer_status to confirm.",
            corroboration="http_2xx",
        )

    # ------------------------------------------------------------------
    # Fan control
    # ------------------------------------------------------------------

    def set_fan(self, node: str, percent: int) -> CommandVerdict:
        """Set the part-cooling fan speed via ``M106``/``M107`` G-code."""
        speed = self._validate_part_fan(node, percent)
        return self.send_gcode([f"M106 S{speed}" if speed else "M107"])

    # ------------------------------------------------------------------
    # PrinterAdapter -- calibration
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Filament handling — the shared G-code sequence
    # ------------------------------------------------------------------

    def _load_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        """Heat, then feed ``length_mm`` — the manual-load the firmware's own Extrude button performs."""
        return self._gcode_filament_move(
            plan,
            signed_length_mm=float(plan.length_mm or DEFAULT_LOAD_LENGTH_MM),
            mechanism="octoprint_api_printer_command",
        )

    def _unload_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        """Heat, then retract ``length_mm`` to free the melt zone."""
        return self._gcode_filament_move(
            plan,
            signed_length_mm=-float(plan.length_mm or DEFAULT_UNLOAD_LENGTH_MM),
            mechanism="octoprint_api_printer_command",
        )

    def _purge_filament_impl(self, plan: FilamentOpPlan) -> FilamentOpResult:
        """Heat, then extrude ``length_mm`` — the clog test."""
        return self._gcode_filament_move(
            plan,
            signed_length_mm=float(plan.length_mm or DEFAULT_PURGE_LENGTH_MM),
            mechanism="octoprint_api_printer_command",
        )

    def run_calibration(self, *, options: list[str] | None = None) -> PrintResult:
        """Run calibration routines via G-code commands."""
        if options is None:
            options = ["bed_leveling"]

        supported = {"bed_leveling", "all"}
        unsupported = [opt for opt in options if opt not in supported]
        if unsupported:
            return PrintResult(
                success=False,
                message=(
                    f"Calibration option(s) {', '.join(repr(o) for o in unsupported)} "
                    "not supported on OctoPrint. Only `bed_leveling` is available."
                ),
            )

        from kiln.level_bed import level_bed

        outcome = level_bed(self, home_first=True)
        return PrintResult(success=outcome.leveled, message=outcome.message, verdict=outcome.verdict)

    def ask_printer(self, command: str) -> str | None:
        """The printer's reply to one command, or ``None`` when it cannot be read."""
        from kiln.printers.octoprint_terminal import ask_printer

        return ask_printer(
            host=self._host,
            post=self._post,
            command=command,
            verify_ssl=bool(self._session.verify),
        )

    # ------------------------------------------------------------------
    # PrinterAdapter -- file deletion
    # ------------------------------------------------------------------

    def delete_file(self, file_path: str) -> bool:
        """Delete a G-code file from OctoPrint's local storage."""
        self._request("DELETE", _file_api_path(file_path))
        return True

    # ------------------------------------------------------------------
    # PrinterAdapter -- reading a file back
    # ------------------------------------------------------------------

    def _uploads_get(self, path: str, file_name: str, *, stream: bool = False) -> requests.Response:
        """GET *path* about *file_name* through this adapter's session (its
        API key header, TLS setting and proxies) within its time limit.
        Anything but a successful answer raises :func:`read_back.read_failed`."""
        try:
            response = self._session.get(self._url(path), stream=stream, timeout=self._timeout)
        except Timeout as exc:
            raise read_back.read_failed(file_name, f"OctoPrint did not answer within {self._timeout:g}s") from exc
        except RequestException as exc:
            raise read_back.read_failed(file_name, "Kiln could not reach OctoPrint") from exc
        if response.ok:
            return response
        status = response.status_code
        response.close()
        if status in (401, 403):
            why = "OctoPrint refused the API key, or the key's user may not download files"
        elif status == 404:
            why = "OctoPrint has no file by that name"
        else:
            why = "OctoPrint did not send it"
        raise read_back.read_failed(file_name, PrinterError(why, detail=f"HTTP {status} on GET {path}"))

    def _file_entry(self, file_name: str) -> dict[str, Any]:
        """OctoPrint's record of *file_name* in its uploads folder."""
        response = self._uploads_get(_file_api_path(file_name), file_name)
        try:
            entry = response.json()
        except ValueError as exc:
            raise read_back.read_failed(file_name, "OctoPrint's answer about it could not be read") from exc
        if not isinstance(entry, dict):
            raise read_back.read_failed(file_name, "OctoPrint's answer about it could not be read")
        return entry

    def read_print_file(self, file_name: str) -> bytes | None:
        """The bytes of *file_name* in OctoPrint's uploads folder, the file
        ``start_print`` selects under that name; ``None`` when OctoPrint's
        record of it has no download link (a storage it cannot read from).
        The address is built from this adapter's own host, never the reply,
        so the API key only goes where every other call sends it."""
        entry = self._file_entry(file_name)
        if entry.get("type") == "folder":
            raise read_back.read_failed(file_name, "OctoPrint holds a folder under that name, not a print file")
        if not _safe_get(entry, "refs", "download"):
            return None
        cap = read_back.READ_BACK_CAP_BYTES
        response = self._uploads_get(_file_download_path(file_name), file_name, stream=True)
        try:
            declared = str(response.headers.get("Content-Length") or "")
            if declared.isdigit() and int(declared) > cap:
                raise read_back.too_big(file_name, cap)
            return read_back.collect_capped(
                response.iter_content(chunk_size=_DOWNLOAD_CHUNK_BYTES), file_name, cap,
            )
        except RequestException as exc:
            raise read_back.read_failed(file_name, "the download from OctoPrint broke off") from exc
        finally:
            response.close()

    def print_file_identity(self, file_name: str) -> tuple[int | None, int | None] | None:
        """``(size in bytes, Unix time stamp)`` from OctoPrint's record of
        *file_name* in its uploads folder, without sending the file; ``None``
        when the record gives neither or OctoPrint does not answer."""
        try:
            entry = self._file_entry(file_name)
        except PrinterError:
            return None
        if entry.get("type") == "folder":
            return None
        size = entry.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            size = None
        stamp = read_back.unix_time(entry.get("date"))
        return None if size is None and stamp is None else (size, stamp)

    def print_history(self, file_name: str) -> PrintHistory | None:
        """OctoPrint's history of *file_name* in its uploads folder, and of the
        last print it logged of any file there.  Times are on this computer's
        clock, at or after the moment they name.  ``held`` is ``False`` when
        OctoPrint holds no such file.  Raises :class:`PrinterError` when it
        does not answer, or its clock or file list cannot be read."""
        offset = self._clock_offset()
        payload = self._get_json(f"/api/files/{_UPLOADS}", params={"recursive": "true"})
        listed = payload.get("files") if isinstance(payload, dict) else None
        if not _is_file_list(listed):
            raise PrinterError(
                "OctoPrint's list of its files came back in a form Kiln can't read.",
                detail=f"no readable file list on GET /api/files/{_UPLOADS}",
            )
        entries = _flatten_files(listed)

        def here(stamp: int | None) -> float | None:
            return None if stamp is None else stamp - offset + 1.0

        def last_of(entry: dict[str, Any]) -> tuple[float | None, bool | None]:
            last = _safe_get(entry, "prints", "last")
            last = last if isinstance(last, dict) else {}
            finished = last.get("success")
            return here(read_back.unix_time(last.get("date"))), finished if isinstance(finished, bool) else None

        def printed(entry: dict[str, Any]) -> bool:
            prints = entry.get("prints")
            return any(prints.values()) if isinstance(prints, dict) else bool(prints)

        wanted = str(file_name or "").strip().lstrip("/")
        mine = [entry for entry in entries if wanted and wanted in (entry.get("path"), entry.get("name"))]
        ended = [(when, finished, entry) for entry in entries for when, finished in [last_of(entry)] if when is not None]
        latest = max(ended, key=lambda item: item[0], default=None)
        own = [(when, finished) for when, finished, entry in ended if entry in mine]
        own_last = max(own, key=lambda item: item[0], default=(None, None))
        changed = [when for entry in mine if (when := here(read_back.unix_time(entry.get("date")))) is not None]
        return PrintHistory(
            held=bool(mine),
            changed_at=max(changed, default=None),
            last_ended_at=own_last[0],
            last_finished=own_last[1],
            latest_ended_at=latest[0] if latest else None,
            latest_name=str(latest[2].get("path") or latest[2].get("name") or "") or None if latest else None,
            undated=len(changed) < len(mine) or any(printed(e) and last_of(e)[0] is None for e in entries),
        )

    def _clock_offset(self) -> float:
        """OctoPrint's clock less this computer's, in seconds, read from the
        newest temperature reading OctoPrint keeps.  Raises
        :class:`PrinterError` when it keeps none."""
        payload = self._get_json("/api/printer", params={"history": "true", "limit": _CLOCK_READINGS})
        now = time.time()
        history = _safe_get(payload, "temperature", "history")
        stamps = [
            read_back.unix_time(reading.get("time"))
            for reading in (history if isinstance(history, list) else [])
            if isinstance(reading, dict)
        ]
        known = [stamp for stamp in stamps if stamp is not None]
        if not known:
            raise PrinterError(
                "OctoPrint holds no temperature reading yet, so Kiln could not read its clock.",
                detail="no temperature history on GET /api/printer",
            )
        return max(known) - now

    # ------------------------------------------------------------------
    # PrinterAdapter -- copying the printer's own files (read-only)
    # ------------------------------------------------------------------

    def _download(self, where: dict[str, Any]) -> requests.Response:
        """The streamed answer to ``GET /downloads/<where["download"]>``; anything but the file raises."""
        parts = where_parts(where.get("download") if isinstance(where, dict) else None)
        if not parts:
            raise PrinterError("the place it names is not a file", code="FETCH_PATH_REFUSED")
        path = "/downloads/" + "/".join(quote(part, safe="") for part in parts)
        try:
            response = self._session.get(self._url(path), stream=True, timeout=self._timeout, allow_redirects=False)
        except RequestException as exc:
            raise PrinterError(f"Kiln couldn't reach OctoPrint: {_plain_words.said(exc)}.", cause=exc) from exc
        if response.status_code == 200:
            return response
        status = response.status_code
        response.close()
        if status in (401, 403):
            why = "OctoPrint refused the API key, or the key's user may not read that file"
        elif status == 404:
            why = "OctoPrint has no file there"
        else:
            why = "OctoPrint did not send it"
        raise PrinterError(f"Kiln couldn't read that file: {why}.", detail=f"HTTP {status} on GET {path}")

    def read_small_file(self, where: dict[str, Any], max_bytes: int) -> bytes | None:
        """The first *max_bytes* of a file OctoPrint serves for download."""
        response = self._download(where)
        try:
            return head_of(response.iter_content(chunk_size=max(1, min(max_bytes, _DOWNLOAD_CHUNK_BYTES))), max_bytes)
        except RequestException as exc:
            raise PrinterError("Kiln couldn't read that file: the download from OctoPrint broke off.", cause=exc) from exc
        finally:
            response.close()

    def fetch_file(self, where: dict[str, Any], out: BinaryIO, max_bytes: int) -> int | None:
        """Write a file OctoPrint serves for download to *out*."""
        response = self._download(where)
        try:
            declared = str(response.headers.get("Content-Length") or "")
            if declared.isdigit() and int(declared) > max_bytes:
                raise over_cap()
            return write_capped(response.iter_content(chunk_size=_DOWNLOAD_CHUNK_BYTES), out, max_bytes)
        except RequestException as exc:
            raise PrinterError("Kiln couldn't copy that file: the download from OctoPrint broke off.", cause=exc) from exc
        finally:
            response.close()

    # ------------------------------------------------------------------
    # PrinterAdapter -- webcam snapshot
    # ------------------------------------------------------------------

    def get_snapshot(self) -> bytes | None:
        """Capture a webcam snapshot: beside OctoPrint, else where OctoPrint's own settings place the camera."""
        if self._camera_elsewhere:
            if time.monotonic() - self._camera_place_read_at >= _CAMERA_PLACE_S:
                self._camera_elsewhere = self._camera_in_settings("snapshotUrl") or self._camera_elsewhere
                self._camera_place_read_at = time.monotonic()
            try:
                return self._picture_at(self._camera_elsewhere)
            except (PrinterError, RequestException):
                self._camera_elsewhere = None
        try:
            return self._picture_beside_octoprint()
        except CameraStreamError as exc:
            elsewhere = self._camera_in_settings("snapshotUrl") if exc.code == CAMERA_REFUSED else None
            if elsewhere is None:
                raise
            try:
                picture = self._picture_at(elsewhere)
            except (PrinterError, RequestException):
                logger.debug("No picture where OctoPrint's settings place the camera", exc_info=True)
                raise exc from None
            self._camera_elsewhere, self._camera_place_read_at = elsewhere, time.monotonic()
            return picture

    def _camera_in_settings(self, which: str) -> str | None:
        """Where OctoPrint's settings place its camera, as this computer reaches it; ``None`` when they don't say.

        *which* is ``snapshotUrl`` or ``streamUrl``.
        """
        try:
            answer = self._session.get(self._url("/api/settings"), timeout=(_CAMERA_CONNECT_S, 10))
            listed = str(((answer.json() if answer.ok else {}).get("webcam") or {}).get(which) or "").strip()
        except (RequestException, ValueError, AttributeError):
            return None
        if not listed:
            return None
        return from_here(listed, self._host) if names_a_machine(listed) else self._url(f"/{listed.lstrip('/')}")

    def _camera_get(self, address: str) -> requests.Response:
        """A streamed GET of a camera address, with no key and no redirect followed."""
        asked = camera_request(address, self._camera_session)
        return self._camera_session.send(
            asked.request, stream=True, timeout=(_CAMERA_CONNECT_S, 10), allow_redirects=False
        )

    def _picture_at(self, address: str) -> bytes:
        """The picture at a camera address: a still, or a video stream's first frame, read within a bound."""
        response = self._camera_get(address)
        try:
            kind = str(response.headers.get("Content-Type") or "")
            picture = picture_from_answer(response.iter_content(8192), kind) if response.ok else None
        finally:
            response.close()
        if not picture or picture_kind(picture) is None:
            raise CameraStreamError(_NO_PICTURE, code=CAMERA_REFUSED, detail=f"HTTP {response.status_code}, no picture")
        return picture

    def _is_video(self, address: str) -> bool:
        """Whether *address* answers as a video stream, read from how its answer starts."""
        try:
            response = self._camera_get(address)
        except (PrinterError, RequestException):
            return False
        try:
            return bool(response.ok) and str(response.headers.get("Content-Type") or "").lower().startswith("multipart/")
        finally:
            response.close()

    def _picture_beside_octoprint(self) -> bytes | None:
        """The picture at OctoPrint's own address.

        A connection that cannot be made is the printer not answering; an
        answer with no picture, or none in time, is the camera's own failure.
        """
        try:
            response = self._session.get(
                self._url("/webcam/?action=snapshot"),
                timeout=10,
            )
            if response.ok and not response.content.lstrip().startswith(b"<"):
                return response.content or None
            raise CameraStreamError(  # an error, or a web page
                _NO_PICTURE,
                code=CAMERA_REFUSED,
                detail=f"HTTP {response.status_code} on GET /webcam/?action=snapshot",
            )
        except PrinterError:
            raise
        except ReadTimeout as exc:
            raise CameraStreamError(
                "The printer's camera didn't answer in time. Check that the camera is connected, then try again.",
                code=CAMERA_UNREACHABLE,
                detail="no answer within 10s on GET /webcam/?action=snapshot",
            ) from exc
        except Timeout as exc:
            raise PrinterError(
                "Webcam snapshot timed out after 10s. Check that the webcam is connected and mjpg-streamer is running."
            ) from exc
        except ReqConnectionError as exc:
            raise PrinterError(
                "Kiln couldn't get a picture from the webcam: it couldn't connect. Check that the "
                "webcam is set up in OctoPrint and the printer is online."
            ) from exc
        except RequestException as exc:
            raise PrinterError(
                f"Kiln couldn't get a picture from the webcam: {_plain_words.said(exc)}. "
                "Check the webcam's setup in OctoPrint.",
            ) from exc
        except Exception as exc:
            raise PrinterError(
                f"Kiln couldn't get a picture from the webcam: {_plain_words.said(exc)}.",
            ) from exc

    # ------------------------------------------------------------------
    # PrinterAdapter -- webcam streaming
    # ------------------------------------------------------------------

    def get_stream_url(self) -> str | None:
        """The camera's video: beside OctoPrint, else where OctoPrint's own settings place it when video answers there."""
        beside = f"{self._host}/webcam/?action=stream"
        listed = self._camera_in_settings("streamUrl")
        if listed is None or listed == beside or self._is_video(beside) or not self._is_video(listed):
            return beside
        return listed

    camera_check_ids: ClassVar[tuple[str, ...]] = ("octoprint_webcam_stream",)

    def camera_probes(self) -> list[Any]:
        """The address this adapter opens for OctoPrint's webcam."""
        from kiln.camera_check import CameraProbe

        return [
            CameraProbe(
                "octoprint_webcam_stream",
                self.get_stream_url(),
                "OctoPrint's own configuration reference (config.yaml, webcam section) gives "
                "the stream as the MJPG-Streamer path ?action=stream on the stream host; this "
                "adapter has always opened it as /webcam/?action=stream on the printer's own "
                "host, the same address its snapshots and live video use. Source: the maker's "
                "documentation for the path, this adapter for the host.",
            )
        ]

    # -- filament sensor (optional) ----------------------------------------

    def get_filament_status(self) -> dict[str, Any] | None:
        """Query OctoPrint for filament sensor status via the Filament Manager plugin."""
        try:
            payload = self._get_json("/api/plugin/filamentmanager")
            selections = payload.get("selections", [])
            detected = len(selections) > 0 and any(s.get("spool") is not None for s in selections)
            return {
                "detected": detected,
                "sensor_enabled": True,
                "source": "filamentmanager_plugin",
                "selections": selections,
            }
        except Exception:
            logger.debug(
                "Filament sensor query failed (plugin may not be installed)",
                exc_info=True,
            )
            return None

    def spool_on_the_feed(self) -> dict[str, Any] | None:
        """The spool selected for the first tool in the Filament Manager plugin, when it is installed."""
        try:
            return from_filament_manager(self._get_json("/plugin/filamentmanager/selections").get("selections"))
        except Exception:  # noqa: BLE001 -- most OctoPrints have no such plugin
            logger.debug("no selected spool read from Filament Manager", exc_info=True)
            return None

    # -- bed mesh (optional) -----------------------------------------------

    def get_bed_mesh(self) -> dict[str, Any] | None:
        """Query OctoPrint for bed mesh data via the Bed Level Visualizer plugin."""
        try:
            payload = self._get_json("/api/plugin/bedlevelvisualizer")
            mesh_data = payload.get("mesh", payload.get("bed_level_visualizer"))
            if not mesh_data:
                return None
            return payload
        except Exception:
            logger.debug("Bed mesh query failed (plugin may not be installed)", exc_info=True)
            return None

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------

    def get_firmware_status(self) -> FirmwareStatus | None:
        """Check OctoPrint's Software Update plugin for available updates."""
        try:
            data = self._get_json("/plugin/softwareupdate/check")
        except Exception:
            logger.debug(
                "Software update check failed (plugin may not be installed)",
                exc_info=True,
            )
            return None

        information = data.get("information", {})
        busy = bool(data.get("busy", False))

        components: list[FirmwareComponent] = []
        updates_available = 0

        for comp_name, info in information.items():
            if not isinstance(info, dict):
                continue

            display = info.get("displayName", comp_name)
            current = info.get("information", {}).get("local", {}).get("value", "")
            remote = info.get("information", {}).get("remote", {}).get("value", "")
            has_update = bool(info.get("updateAvailable", False))

            if has_update:
                updates_available += 1

            components.append(
                FirmwareComponent(
                    name=display,
                    current_version=str(current),
                    remote_version=str(remote) if remote else None,
                    update_available=has_update,
                    component_type="octoprint_plugin",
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
        """Trigger an update via OctoPrint's Software Update plugin."""
        try:
            state = self.get_state()
            if state.effective_state == PrinterStatus.PRINTING:
                raise PrinterError("Kiln can't update the firmware while printing. Wait for the current print to finish.")
        except PrinterError:
            raise
        except Exception as exc:
            raise PrinterError(
                f"Kiln can't verify the printer is idle before firmware update: {_plain_words.said(exc)}. Aborting for safety.",
                cause=exc,
            ) from exc

        # Build the update targets
        if component:
            targets = [component]
        else:
            # Get all components with updates available
            status = self.get_firmware_status()
            if status is None:
                raise PrinterError("Software Update plugin not available on this OctoPrint instance.")
            targets = [c.name for c in status.components if c.update_available]
            if not targets:
                return FirmwareUpdateResult(
                    success=True,
                    message="All components are already up to date.",
                    component=None,
                )

        try:
            self._post(
                "/plugin/softwareupdate/update",
                json={"targets": targets, "force": False},
            )
        except PrinterError:
            raise
        except Exception as exc:
            raise PrinterError(
                f"The firmware update didn't finish: {_plain_words.said(exc)}. "
                "Check OctoPrint logs for details. Retry with `update_machine_firmware`.",
                cause=exc,
            ) from exc

        target_str = component or "all components"
        return FirmwareUpdateResult(
            success=True,
            message=f"Update started for {target_str}. OctoPrint may restart.",
            component=component,
        )

    # ------------------------------------------------------------------
    # Dunder helpers
    # ------------------------------------------------------------------

    def __repr__(self) -> str:
        return f"<OctoPrintAdapter host={self._host!r}>"
