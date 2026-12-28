"""The sentence a Bambu printer's own screen shows for a fault code.

The list kept on disk is used however old it is.  Bambu's list is asked for
only when the printer reports a code the list has no sentence for, at most
once a day per printer line, counted on disk; a failed ask counts too.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

# : The source class named beside every sentence this module hands back
BAMBU_HMS_TEXT_SOURCE = "bambu_hms_service"

_QUERY_URL = "https://e.bambulab.com/query.php?lang=en&d={device_type}"

_ASK_EVERY_SECONDS = 24 * 3600
_FETCH_TIMEOUT = 8.0

_SECTIONS: tuple[str, ...] = ("device_error", "device_hms")

_lock = threading.Lock()
_tables: dict[str, dict[str, Any]] = {}
_in_flight: set[str] = set()
_finished: dict[str, threading.Event] = {}
_asked_at: dict[str, float] = {}


def _now() -> float:
    return time.time()


def text_lookup_enabled() -> bool:
    """Whether this install may ask the vendor for its fault sentences."""
    truthy = ("1", "true", "yes", "on")
    disabled = (
        os.environ.get("KILN_NO_BAMBU_HMS_TEXT", "").strip().lower() in truthy
        or os.environ.get("KILN_OFFLINE", "").strip().lower() in truthy
    )
    return not disabled


def device_type_from_serial(serial: str | None) -> str:
    """The device type the vendor keys its tables by: the serial's first three."""
    text = str(serial or "").strip()
    if len(text) < 3:
        return ""
    return text[:3].upper()


def _cache_dir() -> Path:
    # Resolved at call time so ``HOME`` overrides (tests, sandboxes) work.
    return Path.home() / ".kiln" / "bambu_hms"


def _cache_path(device_type: str, folder: Path | None = None) -> Path:
    return (folder or _cache_dir()) / f"hms_en_{device_type}.json"


def _asked_path(device_type: str, folder: Path) -> Path:
    return folder / f"hms_en_{device_type}.asked.json"


def _load_cache(device_type: str, folder: Path | None = None) -> dict[str, Any] | None:
    try:
        with _cache_path(device_type, folder).open(encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError, OSError, RuntimeError):
        return None
    if not isinstance(data, dict):
        return None
    for section in _SECTIONS:
        if not isinstance(data.get(section), dict):
            return None
    return data


def _write_cache(path: Path, data: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as exc:
        _logger.debug("Bambu HMS text cache write failed: %s", exc)


def _read_asked_at(device_type: str, folder: Path) -> float | None:
    try:
        with _asked_path(device_type, folder).open(encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, ValueError, OSError):
        return None
    value = data.get("asked_at") if isinstance(data, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _asked_today(asked_at: float | None) -> bool:
    """Whether *asked_at* is within the last day; a time ahead of the clock is not."""
    if asked_at is None:
        return False
    return 0 <= _now() - asked_at < _ASK_EVERY_SECONDS


def _compact(payload: Any, device_type: str) -> dict[str, Any] | None:
    """The vendor's answer as ``{section: {ECODE: intro}}``, or ``None``."""
    if not isinstance(payload, dict) or payload.get("result") != 0:
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    table: dict[str, Any] = {
        "device_type": device_type,
        "ver": payload.get("ver"),
        "fetched_at": time.time(),
    }
    for section in _SECTIONS:
        rows = (data.get(section) or {}).get("en")
        if not isinstance(rows, list):
            return None
        mapping: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            ecode = row.get("ecode")
            intro = row.get("intro")
            if isinstance(ecode, str) and isinstance(intro, str) and intro.strip():
                mapping[ecode.strip().upper()] = intro.strip()
        table[section] = mapping
    return table


def _fetch_table(device_type: str) -> dict[str, Any] | None:
    """One request to the vendor -> a compact table, or ``None``."""
    try:
        import urllib.request

        from kiln.version_check import PACKAGE_NAME, _current_version
        from kiln.web_trust import urlopen

        req = urllib.request.Request(
            _QUERY_URL.format(device_type=device_type),
            headers={
                "Accept": "application/json",
                "User-Agent": f"{PACKAGE_NAME}/{_current_version()}",
            },
            method="GET",
        )
        with urlopen(req, timeout=_FETCH_TIMEOUT) as resp:
            if resp.status >= 300:
                _logger.debug("Bambu HMS text fetch status: %s", resp.status)
                return None
            payload = json.loads(resp.read().decode())
    except Exception as exc:  # noqa: BLE001 -- network/JSON errors are non-fatal
        _logger.debug("Bambu HMS text fetch failed (non-fatal): %s", exc)
        return None
    return _compact(payload, device_type)


def _refresh_runner(device_type: str, folder: Path) -> None:
    """Ask once, unless this computer already asked today; note the ask first."""
    try:
        on_disk = _read_asked_at(device_type, folder)
        if on_disk is not None and _asked_today(on_disk):
            # Another Kiln here asked today: use the list it kept
            table = _load_cache(device_type, folder)
            with _lock:
                _asked_at[device_type] = on_disk
                if table is not None:
                    _tables[device_type] = table
            return
        now = _now()
        with _lock:
            _asked_at[device_type] = now
        _write_cache(_asked_path(device_type, folder), {"asked_at": now})
        table = _fetch_table(device_type)
        if table is not None:
            with _lock:
                _tables[device_type] = table
            _write_cache(_cache_path(device_type, folder), table)
    except Exception as exc:  # noqa: BLE001 -- a background ask never raises
        _logger.debug("Bambu HMS text ask failed (non-fatal): %s", exc)
    finally:
        with _lock:
            _in_flight.discard(device_type)
            done = _finished.pop(device_type, None)
        if done is not None:
            done.set()


def _ask_once_today(device_type: str) -> bool:
    """Start one background ask for *device_type* unless today's is used."""
    if not device_type or not text_lookup_enabled():
        return False
    with _lock:
        if device_type in _in_flight or _asked_today(_asked_at.get(device_type)):
            return False
        _in_flight.add(device_type)
        _finished[device_type] = threading.Event()
    try:
        threading.Thread(
            target=_refresh_runner,
            args=(device_type, _cache_dir()),
            name=f"kiln-bambu-hms-text-{device_type}",
            daemon=True,
        ).start()
    except Exception as exc:  # noqa: BLE001 -- no thread means no ask, never a raise
        with _lock:
            _in_flight.discard(device_type)
            done = _finished.pop(device_type, None)
        if done is not None:
            done.set()
        _logger.debug("Bambu HMS text ask not started: %s", exc)
        return False
    return True


def ask_in_flight(device_type: str) -> bool:
    """Whether an ask for *device_type*'s list is running now."""
    with _lock:
        return device_type in _in_flight


def wait_for_ask(device_type: str, timeout: float | None = None) -> bool:
    """Wait for a running ask, at most the ask's own limit; whether it ended."""
    with _lock:
        done = _finished.get(device_type)
    if done is None:
        return True
    return done.wait(_FETCH_TIMEOUT if timeout is None else timeout)


def _table_for(device_type: str) -> dict[str, Any] | None:
    """The table on record for *device_type*: memory first, then disk."""
    with _lock:
        table = _tables.get(device_type)
        if table is None:
            table = _load_cache(device_type)
            if table is not None:
                _tables[device_type] = table
    return table


def lookup_screen_text(
    code: str | None, *, device_type: str, kind: str
) -> tuple[str, str] | None:
    """``(sentence, source)`` the vendor publishes for *code*, or ``None``.

    A code with no sentence on record asks in the background, at most once a
    day; the answer shows on a later read.
    """
    if not code or not device_type:
        return None
    section = {"print_error": "device_error", "hms": "device_hms"}.get(kind)
    if section is None:
        return None
    hex_only = "".join(c for c in str(code).upper() if c in "0123456789ABCDEF")
    want = {"device_error": 8, "device_hms": 16}[section]
    if len(hex_only) != want:
        return None
    table = _table_for(device_type)
    sentence = table.get(section, {}).get(hex_only) if table is not None else None
    if not isinstance(sentence, str) or not sentence:
        _ask_once_today(device_type)
        return None
    return sentence, BAMBU_HMS_TEXT_SOURCE


def _reset_for_tests() -> None:
    """Forget every table, in-flight marker and remembered ask."""
    with _lock:
        _tables.clear()
        _in_flight.clear()
        _asked_at.clear()
        waiting = list(_finished.values())
        _finished.clear()
    for done in waiting:
        done.set()
