"""Configuration management for the Kiln CLI.

Handles loading, saving, and validating printer configurations stored
in ``~/.kiln/config.yaml``.  Supports multiple named printers with a
configurable active default.

Precedence (highest first):
    1. CLI flags (``--printer``, ``--host``, etc.)
    2. Environment variables (``KILN_PRINTER_HOST``, etc.)
    3. Config file (``~/.kiln/config.yaml``)

So a printer named with ``--printer`` is that saved printer, whatever the
environment sets; the environment's printer is the one meant when no printer
is named.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import stat
import sys
import threading
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from kiln.printer_backends import (
    DEFAULT_SERIAL_BAUDRATE,
    PRINTER_TYPES,
    as_typed,
    format_printer_types,
    missing_needs,
    needs_sentence,
)

if TYPE_CHECKING:
    from kiln.printers.base import MachineIdentity

logger = logging.getLogger(__name__)


# Renamed printer-type aliases.  A saved config that still pins an old name
# keeps working — we normalize on read and warn once, so users update at
# their leisure instead of hitting "unsupported printer type".  Every door
# that reads a type from a user (env, config.yaml, the register_printer
# tool) runs it through _normalize_printer_type; an alias that only some
# doors honor is the same bug with extra steps.
_LEGACY_PRINTER_TYPE_ALIASES = {
    "prusaconnect": "prusalink",
    # "serial" named the wire protocol; users and the README call the
    # backend USB.  The identifier sense of the word is spoken for by
    # `--serial` (a Bambu serial number), which is what it should mean.
    "serial": "usb",
}
_warned_legacy_printer_types: set[str] = set()


def _normalize_printer_type(ptype: str) -> str:
    """Map a renamed/legacy printer-type string to its current name.

    Returns *ptype* unchanged when it isn't a known legacy alias.
    """
    canonical = _LEGACY_PRINTER_TYPE_ALIASES.get(ptype)
    if canonical is None:
        return ptype
    if ptype not in _warned_legacy_printer_types:
        _warned_legacy_printer_types.add(ptype)
        logger.warning(
            "Printer type %r is now called %r; using %r. "
            "Update your config's `type:` to silence this notice.",
            ptype,
            canonical,
            canonical,
        )
    return canonical

# Valid top-level keys in the config file.  Used for schema validation.
_KNOWN_KEYS: set[str] = {
    "printers",
    "active_printer",
    "settings",
    "billing",
    "licensing",
    "trusted_printers",
    "autonomy",
    "monitoring",
    "prints_dir",
}


def get_config_path() -> Path:
    """Return the default config file path (``~/.kiln/config.yaml``)."""
    return Path.home() / ".kiln" / "config.yaml"


def _normalize_host(host: str, printer_type: str = "octoprint") -> str:
    """Normalize *host* for the given printer type.

    HTTP-based backends (OctoPrint, Moonraker, Creality, Prusa Link) get an
    ``http://`` scheme prefix if missing.  MQTT/FTPS backends (Bambu)
    need a raw hostname/IP — no scheme is prepended.
    """
    host = host.strip()
    if printer_type in ("bambu", "elegoo"):
        # Strip any accidental scheme — MQTT/FTPS/WebSocket need raw host.
        host = re.sub(r"^https?://", "", host, flags=re.IGNORECASE)
        return host.rstrip("/")
    if printer_type == "usb":
        # Serial port paths (e.g. /dev/ttyUSB0, COM3) — return as-is.
        return host
    if host and not re.match(r"^https?://", host, re.IGNORECASE):
        host = "http://" + host
    return host.rstrip("/")


def _validate_printer_url(url: str, *, printer_type: str = "octoprint", probe: bool = True) -> tuple[str, list[str]]:
    """Validate and clean a printer host URL.

    Performs the following checks:

    1. Strips trailing slashes.
    2. Ensures URL has an ``http://`` or ``https://`` scheme (for HTTP
       backends).  Bambu printers use raw hostnames — no scheme is added.
    3. Ensures URL does not end with a path separator.
    4. When *probe* is on, attempts a basic HTTP HEAD request (5 s
       timeout) to verify reachability.  A failure produces a warning but
       does not refuse the URL; it does hold the caller for up to 5 s.
    5. Returns warnings for any malformed-looking URLs.

    :param url: Raw printer URL or hostname.
    :param printer_type: Backend type (``"octoprint"``, ``"moonraker"``,
        ``"creality"``, ``"bambu"``, ``"prusalink"``, ``"duet"``).
    :param probe: Ask the address over the network.  Off for a caller that
        has already asked (see :func:`_check_printer_url`).
    :returns: ``(cleaned_url, warnings)`` where *warnings* is a list of
        human-readable strings (empty if everything looks good).
    """
    cleaned, warnings, _answered = _check_printer_url(url, printer_type=printer_type, probe=probe)
    return cleaned, warnings


def _check_printer_url(
    url: str, *, printer_type: str = "octoprint", probe: bool = True
) -> tuple[str, list[str], bool | None]:
    """:func:`_validate_printer_url`, plus whether the address answered.

    The third value is ``True`` when the HEAD request got any answer,
    ``False`` when it failed, and ``None`` when nothing was asked: *probe*
    off, a backend that is not spoken to over HTTP (Bambu, Elegoo, USB),
    an address too malformed to clean, or ``requests`` not installed.  A
    caller that goes on to talk to the printer reads it, so an address
    that did not answer is not asked again at 30 s a try.
    """
    warnings: list[str] = []

    if not url or not url.strip():
        return "", ["URL is empty"], None

    cleaned = _normalize_host(url, printer_type)

    if not cleaned:
        return "", ["URL is empty after normalization"], None

    # Bambu and Elegoo printers use raw hostnames -- skip HTTP scheme checks.
    if printer_type in ("bambu", "elegoo"):
        # Basic hostname sanity check
        if " " in cleaned:
            warnings.append(f"Hostname contains spaces: {cleaned!r}")
        return cleaned, warnings, None

    # USB printers use port paths -- skip all HTTP/URL validation.
    if printer_type == "usb":
        return cleaned, warnings, None

    # Scheme check (already handled by _normalize_host, but be explicit)
    if not re.match(r"^https?://", cleaned, re.IGNORECASE):
        warnings.append(f"URL missing http:// or https:// scheme: {cleaned!r}. Prepending http://.")
        cleaned = "http://" + cleaned

    # Strip trailing path separators (beyond the authority)
    cleaned = cleaned.rstrip("/")

    # Check for double slashes after scheme (malformed)
    scheme_end = cleaned.index("://") + 3
    authority = cleaned[scheme_end:]
    if "//" in authority:
        warnings.append(f"URL contains double slashes in path: {cleaned!r}. This may indicate a malformed URL.")

    # Check for obviously bad patterns
    if " " in cleaned:
        warnings.append(f"URL contains spaces: {cleaned!r}")
    if ".." in authority:
        warnings.append(f"URL contains '..' traversal: {cleaned!r}")

    # Connectivity check (best-effort: a miss warns, never refuses)
    if not probe:
        return cleaned, warnings, None
    try:
        import requests
    except ImportError:
        return cleaned, warnings, None  # requests not available in this context
    try:
        requests.head(cleaned, timeout=5, allow_redirects=True)
    except Exception as exc:
        warnings.append(
            f"Could not reach {cleaned} (HEAD request failed: {exc}). "
            "The printer may be offline or the URL may be incorrect."
        )
        return cleaned, warnings, False

    return cleaned, warnings, True


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------


def _check_file_permissions(path: Path) -> None:
    """Warn if *path* is readable by group or others.

    Skipped on Windows where POSIX permission semantics do not apply.
    """
    if sys.platform == "win32":
        return
    try:
        mode = path.stat().st_mode
        if mode & (stat.S_IRGRP | stat.S_IWGRP | stat.S_IROTH | stat.S_IWOTH):
            logger.warning(
                "Config file %s has overly permissive permissions (mode %04o). Recommended: chmod 600 %s",
                path,
                stat.S_IMODE(mode),
                path,
            )
    except OSError:
        pass


def _check_dir_permissions(dir_path: Path) -> None:
    """Warn and fix if the config directory is accessible by others.

    Skipped on Windows where POSIX permission semantics do not apply.
    """
    if sys.platform == "win32":
        return
    try:
        dir_mode = stat.S_IMODE(dir_path.stat().st_mode)
        if dir_mode & 0o077:
            logger.warning(
                "~/.kiln/ directory has overly permissive permissions (mode %04o). Run 'chmod 700 ~/.kiln/' to fix.",
                dir_mode,
            )
        dir_path.chmod(0o700)
    except OSError:
        pass


def _validate_config_schema(data: dict[str, Any], path: Path) -> None:
    """Log warnings for unknown or missing keys in the config file."""
    if not data:
        return

    # Warn on unknown top-level keys
    unknown = set(data.keys()) - _KNOWN_KEYS
    for key in sorted(unknown):
        logger.warning(
            "Config file %s contains unknown key %r (expected one of: %s)",
            path,
            key,
            ", ".join(sorted(_KNOWN_KEYS)),
        )

    # Warn on missing recommended keys.  A file of settings alone is a person
    # who set one before adding a printer.
    if "printers" not in data and set(data) != {"settings"}:
        logger.warning(
            "Config file %s is missing 'printers' section -- "
            "run 'kiln setup' for guided setup or 'kiln auth' to add a printer",
            path,
        )


def _read_config_file(path: Path) -> dict[str, Any]:
    """Read and parse the YAML config file; return ``{}`` when it is missing,
    cannot be opened or is not valid YAML.  One not saved as UTF-8 raises
    :class:`ValueError`, saying so."""
    if not path.is_file():
        return {}
    _check_file_permissions(path)
    _check_dir_permissions(path.parent)
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        if not isinstance(data, dict):
            return {}
        _validate_config_schema(data, path)
        return data
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"Kiln can't read its saved printers: {path} is not saved as UTF-8 text. Open it in a text editor, "
            "save it as UTF-8, and try again."
        ) from exc
    except yaml.YAMLError as exc:
        logger.warning(
            "Config file %s has invalid YAML: %s — run 'kiln setup' to regenerate, or fix manually.",
            path,
            exc,
        )
        return {}
    except OSError as exc:
        logger.warning("Could not read config file %s: %s", path, exc)
        return {}


def _write_config_file(path: Path, data: dict[str, Any]) -> None:
    """Write *data* to the YAML config file, creating dirs as needed.

    Sets file permissions to ``0600`` (owner read/write only) since the
    config may contain API keys and access codes.  Also enforces ``0700``
    on the parent directory.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    _check_dir_permissions(path.parent)
    # All or nothing: written whole beside the file, then put in its place,
    # so a reader never meets half a file and a write that fails leaves the
    # saved one as it was.  A linked config keeps its link.
    target = path.resolve() if path.is_symlink() else path
    beside = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        # Private from the moment it exists: the file holds printer codes.
        opened = os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(opened, "w", encoding="utf-8") as fh:
            yaml.safe_dump(data, fh, default_flow_style=False, sort_keys=False)
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                beside.chmod(0o600)
        os.replace(beside, target)
    finally:
        with contextlib.suppress(OSError):
            beside.unlink()


def _resolve_printer_name(printer_name: str | None, raw: dict[str, Any], printers: dict[str, Any]) -> str:
    """The saved printer *printer_name* names (or the active one), as
    :func:`load_printer_config` resolves it.  Raises :class:`ValueError`
    when none can be resolved."""
    # A mention of one saved printer ("my bambu", "the a1") names it, the
    # way the registry resolves a mention for every tool door, so the CLI's
    # ``--printer`` resolves the same printer the tools do.  Exact names win;
    # a mention of nothing, or of several, is looked up as typed and refused.
    if printer_name and printer_name not in printers:
        from kiln.registry import resolve_saved_printer_mention

        printer_name = resolve_saved_printer_mention(printer_name, printers) or printer_name

    # Determine which printer to use
    name = printer_name or raw.get("active_printer")
    if not name:
        if len(printers) == 1:
            name = next(iter(printers))
        elif len(printers) == 0:
            raise ValueError(
                "No printers configured. Run 'kiln setup' for guided network discovery and setup, "
                "or add one manually with:\n"
                "  kiln auth --name my-printer --host <IP_OR_HOSTNAME> --type <TYPE> --api-key <KEY> "
                "--printer-model <MODEL>\n"
                f"Supported types: {format_printer_types(quote='')}"
            )
        else:
            raise ValueError(
                "Multiple printers configured but no active printer set.  "
                "Run 'kiln use <name>' to select one, or pass --printer."
            )

    if name not in printers:
        if os.environ.get("KILN_PRINTER_HOST", ""):
            others = f"Saved printers: {', '.join(printers)}. " if printers else ""
            raise ValueError(
                f"Printer {name!r} not found in config. {others}The printer set by `KILN_PRINTER_HOST` is called "
                "`default`; leave --printer off to use it."
            )
        raise ValueError(
            f"Printer {name!r} not found in config. "
            f"Available: {', '.join(printers.keys())}. "
            f"Run 'kiln printers' to list all, or 'kiln use <name>' to switch."
        )

    return name


def _means_the_environments_printer(printer_name: str | None, printers: dict[str, Any] | None = None) -> bool:
    """Whether a call naming *printer_name* is about the printer set by
    environment variables.

    It is when one is set and the call names no printer, or names it
    (``default``) and no saved printer in *printers* is called that.  Any
    other name is a saved printer's or nobody's, and never this one.
    """
    from kiln.registry import ACTIVE_ALIAS

    if not os.environ.get("KILN_PRINTER_HOST", ""):
        return False
    return not printer_name or (printer_name.strip().lower() == ACTIVE_ALIAS and printer_name not in (printers or {}))


def printer_is_set_up(*, config_path: Path | None = None) -> bool:
    """Whether :func:`load_printer_config` has any printer to look up: one set
    by environment variables, or one saved."""
    if os.environ.get("KILN_PRINTER_HOST", ""):
        return True
    printers = _read_config_file(config_path or get_config_path()).get("printers", {})
    return isinstance(printers, dict) and bool(printers)


def configured_printer_name(printer_name: str | None = None, *, config_path: Path | None = None) -> str | None:
    """The name the printer :func:`load_printer_config` resolves for
    *printer_name* is saved under, the same name the tools register it
    under: ``"default"`` for the printer set by environment variables,
    ``None`` when no saved printer can be resolved."""
    if _means_the_environments_printer(printer_name or None):
        return "default"
    raw = _read_config_file(config_path or get_config_path())
    printers = raw.get("printers", {})
    if not isinstance(printers, dict):
        return None
    try:
        return _resolve_printer_name(printer_name, raw, printers)
    except ValueError:
        return None


def _environments_printer() -> dict[str, Any]:
    """The configuration of the printer set by environment variables."""
    ptype = _normalize_printer_type(os.environ.get("KILN_PRINTER_TYPE", "octoprint"))
    return {
        "type": ptype,
        "host": _normalize_host(os.environ.get("KILN_PRINTER_HOST", ""), ptype),
        "api_key": os.environ.get("KILN_PRINTER_API_KEY", ""),
        "access_code": os.environ.get("KILN_PRINTER_ACCESS_CODE", ""),
        "serial": os.environ.get("KILN_PRINTER_SERIAL", ""),
        "printer_model": os.environ.get("KILN_PRINTER_MODEL", ""),
    }


def load_printer_config(
    printer_name: str | None = None,
    *,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Resolve the configuration for a single printer.

    Resolution order:
        1. A saved printer *printer_name* names.
        2. The printer set by environment variables (``KILN_PRINTER_HOST``),
           when no printer is named or it is named ``default``.
        3. The active printer in the config file.

    A name that is neither a saved printer's nor ``default`` is refused, so
    a command never reaches a printer it was not given.

    Returns a dict with at minimum ``type`` and ``host`` keys.  A printer
    read from the config file also carries ``name``: the saved name the
    lookup resolved to.

    Raises :class:`ValueError` if no usable config is found.
    """
    # --- Env var fast path ------------------------------------------------
    if not printer_name and _means_the_environments_printer(None):
        return _environments_printer()

    return saved_printer_config(printer_name, config_path=config_path)


def _the_one_that_was_default(printer_name: str | None, printers: dict[str, Any], path: Path) -> str | None:
    """*printer_name*, or, for the word a printer was once saved under, the
    name Kiln gave that printer since.  No other printer answers to the word."""
    from kiln.registry import ACTIVE_ALIAS

    if not printer_name or printer_name in printers or printer_name.strip().lower() != ACTIVE_ALIAS:
        return printer_name
    try:
        from kiln.saved_as_default import now_named

        given = now_named(path)
    except Exception:  # noqa: BLE001 -- unread, the word names nobody, as before
        return printer_name
    return given if given in printers else printer_name


def saved_printer_config(printer_name: str | None = None, *, config_path: Path | None = None) -> dict[str, Any]:
    """:func:`load_printer_config` read from the config file alone, for a
    door that means the printer saved under *printer_name* and not the one
    ``KILN_PRINTER_HOST`` names."""
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.get("printers", {})
    if not isinstance(printers, dict):
        printers = {}
    if _means_the_environments_printer(printer_name, printers):
        return _environments_printer()

    settings = raw.get("settings", {})
    if not isinstance(settings, dict):
        settings = {}

    printer_name = _the_one_that_was_default(printer_name, printers, path)
    name = _resolve_printer_name(printer_name, raw, printers)

    cfg = dict(printers[name])
    cfg.setdefault("timeout", settings.get("timeout", 30))
    cfg.setdefault("retries", settings.get("retries", 3))
    cfg["type"] = _normalize_printer_type(str(cfg.get("type", "octoprint")))
    cfg["host"] = _normalize_host(str(cfg.get("host", "")), str(cfg.get("type", "octoprint")))
    cfg["name"] = name
    return cfg


# ---------------------------------------------------------------------------
# Save / mutate
# ---------------------------------------------------------------------------

#: Entry keys that name ONE physical machine as the PERSON stated it: a
#: Bambu serial, an Elegoo mainboard id.  Both are also what the adapter
#: connects with, so they keep their own keys.
_STATED_IDENTITY_KEYS: tuple[str, ...] = ("serial", "mainboard_id")
#: The printer types those keys belong to.
_STATED_IDENTITY_TYPES: tuple[str, ...] = ("bambu", "elegoo")

#: The id Kiln READ off the machine at setup, for every other type
#: (:meth:`kiln.printers.base.PrinterAdapter.read_machine_identity`), and
#: the endpoint it came from.  Written together; compared only when the
#: source agrees.  A type whose backend reports none is known only by an
#: address, which legitimately changes when the router hands out a new lease.
_MACHINE_ID_KEYS: tuple[str, ...] = ("machine_id", "machine_id_source")

_IDENTITY_KEYS: tuple[str, ...] = (*_STATED_IDENTITY_KEYS, *_MACHINE_ID_KEYS)

#: Keys that describe one user-supplied camera.  Replaced together: a new
#: snapshot URL beside a kept stream URL could describe two cameras.
_CAMERA_KEYS: tuple[str, ...] = ("camera_snapshot_url", "camera_stream_url")

#: How a saved camera came to be kept, when Kiln found it and a person said
#: yes (:mod:`kiln.camera_find`).  It describes that one camera, so a save
#: that replaces the camera takes it away.
CAMERA_KEPT_FIELD = "camera_kept"


class PrinterNameReserved(ValueError):
    """A save would put a new printer under Kiln's own word for the active
    printer (:func:`kiln.printer_names.reserved_name_said`).  Raised before
    anything is written; ``code`` is the rename door's code for the same rule."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        from kiln.printer_names import RESERVED_CODE

        self.code = RESERVED_CODE


class PrinterNameTaken(ValueError):
    """A save would put a different machine under a name already saved.

    Raised before anything is written.  ``suggested_name`` is the first
    free ``<name>-<n>``, for a door that offers one.
    """

    def __init__(self, message: str, *, name: str, suggested_name: str) -> None:
        super().__init__(message)
        self.name = name
        self.suggested_name = suggested_name


@dataclass(frozen=True)
class PrinterSaveResult:
    """What :func:`save_printer` did to the config file.

    ``outcome`` is ``"added"`` (a new name), ``"updated"`` (the same
    machine, matched by the id it states or reported, or by an unchanged
    address) or ``"replaced"`` (a printer whose address changed and whose
    id neither the saved entry nor this save can show, so Kiln cannot tell
    whether it is the same machine).  ``kept`` names the saved fields the
    caller did not resend and that were carried over; ``dropped`` names the
    saved fields a ``"replaced"`` save left behind, because everything
    saved under the name -- its credential, serial, model, camera --
    describes the machine at the old address.  Names only, never values,
    and never Kiln's own id record.
    """

    path: Path
    name: str
    outcome: str
    previous_host: str | None = None
    host: str | None = None
    kept: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    #: The id the machine reported for itself and the entry now carries,
    #: whether passed in or read during this save; ``None`` when none was.
    machine_identity: MachineIdentity | None = None
    #: Whether the address answered the save's own probe: ``False`` when it
    #: was asked and did not, ``None`` when it was not asked (``probe=False``).
    answered: bool | None = None
    #: Whether this save put another code, key or password in an entry that
    #: was already saved.
    credential_changed: bool = False

    @property
    def notice(self) -> str | None:
        """One sentence for the person, or ``None`` for a new name."""
        if self.outcome == "added":
            return None
        kept = f" Kept {', '.join(self.kept)} from the saved entry." if self.kept else ""
        if self.outcome == "updated":
            moved = (
                f" Its address changed from {self.previous_host} to {self.host}."
                if self.previous_host and self.host and self.previous_host != self.host
                else ""
            )
            return f"Updated existing printer {self.name!r}.{moved}{kept}"
        was = f" (was at {self.previous_host})" if self.previous_host else ""
        dropped = (
            f" Nothing saved for it carried over: {', '.join(self.dropped)}. Enter them "
            "again if it is the same printer, or save this one under another name."
            if self.dropped
            else ""
        )
        return (
            f"Replaced the saved entry for {self.name!r}{was}. Kiln cannot tell from an "
            f"address alone whether this is the same machine.{dropped}"
        )


@dataclass(frozen=True)
class SavedPrinterMatch:
    """The saved entry a save under a name in use builds on, judged.

    ``outcome`` is ``"updated"`` (the same machine, by its id or by an
    unchanged address) or ``"replaced"`` (the address changed and no id
    shows it is the same machine).  ``entry`` is what the new entry
    inherits: a copy of the saved one when updated, nothing when replaced
    -- ``dropped`` then names what was left behind.
    """

    outcome: str
    entry: dict[str, Any]
    previous_host: str | None
    dropped: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Identity:
    """The id that names one machine, as a saved entry or a save carries it.

    Two ids name the same machine when both value and ``source`` agree, and
    different machines when the source agrees and the value does not.  Ids
    from different sources say nothing about each other.  ``stated`` is
    ``True`` for one the person typed (a Bambu serial, an Elegoo mainboard
    id) and ``False`` for one Kiln read off the machine.
    """

    value: str
    source: str
    stated: bool

    @property
    def tail(self) -> str:
        return self.value[-4:]

    @property
    def noun(self) -> str:
        return "serial" if self.stated else "machine id"


def _printer_identity(entry: dict[str, Any]) -> _Identity | None:
    """The id that names *entry*'s machine, or ``None``."""
    for key in _STATED_IDENTITY_KEYS:
        value = str(entry.get(key) or "").strip()
        if value:
            return _Identity(value.upper(), key, stated=True)
    value = str(entry.get("machine_id") or "").strip()
    if value:
        return _Identity(value.upper(), str(entry.get("machine_id_source") or ""), stated=False)
    return None


def _identity_from_args(
    printer_type: str,
    serial: str | None,
    machine_identity: MachineIdentity | None = None,
) -> _Identity | None:
    """The id a save of this type would store, or ``None``.

    Bambu and Elegoo store the serial the person states (``serial`` /
    ``mainboard_id``); every other type stores the id Kiln read off the
    machine, when the door could read one.
    """
    normalized = _normalize_printer_type(printer_type)
    if normalized in _STATED_IDENTITY_TYPES:
        value = str(serial or "").strip()
        key = "serial" if normalized == "bambu" else "mainboard_id"
        return _Identity(value.upper(), key, stated=True) if value else None
    if machine_identity is None:
        return None
    value = str(machine_identity.value or "").strip()
    if not value:
        return None
    return _Identity(value.upper(), str(machine_identity.source or ""), stated=False)


def _free_printer_name(name: str, printers: dict[str, Any]) -> str:
    n = 2
    while f"{name}-{n}" in printers:
        n += 1
    return f"{name}-{n}"


def _same_host(a: Any, b: Any) -> bool:
    return str(a or "").strip().rstrip("/").lower() == str(b or "").strip().rstrip("/").lower()


def _judge_existing_printer(
    name: str,
    printers: dict[str, Any],
    printer_type: str,
    identity: _Identity | None,
    host: str | None = None,
) -> dict[str, Any] | None:
    """The saved entry a save under *name* would update, or ``None`` for a new name.

    Raises :class:`PrinterNameTaken` when the saved entry is a different
    machine: another printer type, or another id from the same source
    (another serial; another id read off the machine).  The one decision
    every door reaches, through :func:`save_printer` or
    :func:`saved_printer_for_update`.
    """
    existing = printers.get(name)
    if not isinstance(existing, dict):
        return None
    suggestion = _free_printer_name(name, printers)
    old_type = _normalize_printer_type(str(existing.get("type") or ""))
    old_host = str(existing.get("host") or "?")
    remedy = (
        f"Save this one under another name (for example {suggestion!r}), or remove the "
        f"saved one first (kiln remove {name})."
    )
    if old_type != _normalize_printer_type(printer_type):
        raise PrinterNameTaken(
            f"{name!r} is already saved for a different kind of printer ({old_type or 'unknown'} "
            f"at {old_host}); this one is {printer_type}. {remedy}",
            name=name,
            suggested_name=suggestion,
        )
    old_identity = _printer_identity(existing)
    if identity and old_identity and identity.source == old_identity.source and identity != old_identity:
        if old_identity.stated:
            raise PrinterNameTaken(
                f"A different printer is already saved as {name!r}: serial ending "
                f"{old_identity.tail}, at {old_host}. {remedy} To change that printer, "
                f"register it again under {name!r} with its own serial.",
                name=name,
                suggested_name=suggestion,
            )
        raise PrinterNameTaken(
            f"A different machine answers as {name!r}: the printer saved under that name "
            f"reported a machine id ending {old_identity.tail} (at {old_host}); the one at "
            f"{host or '?'} reports one ending {identity.tail}. {remedy}",
            name=name,
            suggested_name=suggestion,
        )
    return existing


def _match_saved_printer(
    name: str,
    printers: dict[str, Any],
    existing: dict[str, Any],
    host: str,
    identity: _Identity | None,
) -> SavedPrinterMatch:
    """How a save at *host* relates to *existing*, already judged by type and id.

    Raises :class:`PrinterNameTaken` when the saved entry names a machine
    by a serial the person stated, this save names none, and the address
    changed: nothing shows it is that machine, so neither its serial nor
    its credential may be carried to the new address.  A saved id Kiln
    READ off the machine is held to the same standard without the
    refusal: a save that could not read one at the new address is
    ``"replaced"`` exactly as an id-less printer is -- the person never
    typed that id, so there is nothing to ask them to pass.  A replaced
    save inherits nothing: a credential, a model's temperature limits and
    bed size, a camera, an id -- each is a fact about the machine at the
    old address, and applying it to one that may be different is wrong
    quietly.
    """
    old_host = str(existing.get("host") or "") or None
    old_identity = _printer_identity(existing)
    same_machine = bool(identity and identity == old_identity)
    if same_machine or _same_host(old_host, host):
        return SavedPrinterMatch("updated", dict(existing), old_host)
    if old_identity and old_identity.stated:
        suggestion = _free_printer_name(name, printers)
        raise PrinterNameTaken(
            f"{name!r} is saved for a printer with serial ending {old_identity.tail}, at "
            f"{old_host or '?'}; this save names no serial and a different address, so Kiln "
            f"cannot tell whether it is that printer. Pass its serial to update it, or save "
            f"this one under another name (for example {suggestion!r}).",
            name=name,
            suggested_name=suggestion,
        )
    dropped = tuple(k for k in existing if k not in ("type", "host", *_MACHINE_ID_KEYS))
    return SavedPrinterMatch("replaced", {}, old_host, dropped)


def saved_printer_for_update(
    name: str,
    printer_type: str,
    host: str,
    *,
    serial: str | None = None,
    machine_identity: MachineIdentity | None = None,
    config_path: Path | None = None,
    session: dict[str, dict[str, Any]] | None = None,
) -> SavedPrinterMatch | None:
    """Ask, without writing, what saving *name* would build on.

    Returns the :class:`SavedPrinterMatch` a :func:`save_printer` call with
    these arguments would make, ``None`` for a new name, and raises
    :class:`PrinterNameTaken` exactly when that call would.  For a door
    that builds a live adapter before it saves: the adapter then carries
    the same model and camera the saved entry will, and nothing a
    ``"replaced"`` save leaves behind.  *host* is the address as the door
    will save it.

    *session* holds printers a door registered without saving, as entries
    shaped like the saved ones.  They are judged by the same rule and win
    over the file for the same name, because the session's printer is the
    one a registration under that name would replace.

    *machine_identity* is what the door read off the machine, when it has
    one; a door that reads it after this call asks again with it, since a
    printer that moved is matched by that id and nothing else.

    The id is read before any credential is proven at the new address, and
    an id match carries the saved credential there.  That is the same trust
    a stated serial has always carried, and the bound is accepted on
    purpose: a backend whose id endpoint needs the credential (Prusa Link,
    a Duet with a password) cannot report a saved id without it, and a
    check that "proves" a key on a new host would hand the key to that
    host just the same.  The alternative, asking for every credential
    again on every address change, was weighed and declined.
    """
    raw = _read_config_file(config_path or get_config_path())
    saved = raw.get("printers")
    printers: dict[str, Any] = dict(saved) if isinstance(saved, dict) else {}
    printers.update(session or {})
    if not printers:
        return None
    identity = _identity_from_args(printer_type, serial, machine_identity)
    existing = _judge_existing_printer(name, printers, printer_type, identity, host)
    if existing is None:
        return None
    return _match_saved_printer(name, printers, existing, host, identity)


def unsaved_printer_entry(
    printer_type: str,
    host: str,
    *,
    serial: str | None = None,
    machine_identity: MachineIdentity | None = None,
    printer_model: str | None = None,
    camera_snapshot_url: str | None = None,
    camera_stream_url: str | None = None,
) -> dict[str, Any]:
    """A printer registered without saving, in the shape :func:`save_printer` writes.

    For a door that keeps unsaved registrations beside the config file so
    a later save under the same name is judged by one rule.  Carries no
    credential: the judgement never needs one.
    """
    return _printer_entry(
        printer_type,
        host,
        serial=serial,
        machine_identity=machine_identity,
        printer_model=printer_model,
        camera_snapshot_url=camera_snapshot_url,
        camera_stream_url=camera_stream_url,
    )


def _printer_entry(
    printer_type: str,
    host: str,
    *,
    api_key: str | None = None,
    access_code: str | None = None,
    serial: str | None = None,
    machine_identity: MachineIdentity | None = None,
    printer_model: str | None = None,
    baudrate: int | None = None,
    camera_snapshot_url: str | None = None,
    camera_stream_url: str | None = None,
) -> dict[str, Any]:
    """The config entry these arguments describe -- only the fields given."""
    api_key, access_code, serial = as_typed(api_key), as_typed(access_code), as_typed(serial)
    entry: dict[str, Any] = {
        "type": printer_type,
        "host": host,
    }
    # Duet carries the machine password (M551) in the generic api_key slot.
    if printer_type in ("octoprint", "moonraker", "creality", "duet"):
        if api_key:
            entry["api_key"] = api_key
    elif printer_type == "bambu":
        if access_code:
            entry["access_code"] = access_code
        if serial:
            entry["serial"] = serial
    elif printer_type == "elegoo":
        # Elegoo SDCP uses no auth; optional mainboard_id for identification.
        if serial:
            entry["mainboard_id"] = serial
    elif printer_type == "prusalink":
        if api_key:
            entry["api_key"] = api_key
    elif printer_type == "usb":
        # For USB printers, 'host' stores the serial port path.
        pass

    # The id Kiln read off the machine, for the types whose id the person
    # does not state.  Bambu and Elegoo carry theirs above.
    if printer_type not in ("bambu", "elegoo") and machine_identity is not None:
        value = str(machine_identity.value or "").strip()
        if value:
            entry["machine_id"] = value
            entry["machine_id_source"] = str(machine_identity.source or "")

    if printer_model:
        entry["printer_model"] = printer_model

    # Record a baud rate only when it differs from the default, so changing
    # the default later stays an edit rather than a migration of every
    # config that pinned it.
    if printer_type == "usb" and baudrate and baudrate != DEFAULT_SERIAL_BAUDRATE:
        entry["baudrate"] = int(baudrate)

    if camera_snapshot_url:
        entry["camera_snapshot_url"] = camera_snapshot_url.strip()
    if camera_stream_url:
        entry["camera_stream_url"] = camera_stream_url.strip()
    return entry


def _drop_statement_it_no_longer_fits(base: dict[str, Any], entry: dict[str, Any]) -> None:
    """Take the owner's statement off *base* when *entry* rewrites its model or serial number to another.

    A statement is about one model on one machine
    (:data:`kiln.printer_model_check.STATEMENT_FIELD`); only the door that
    proved a person said it writes one, so a rewrite never carries it over.
    """
    from kiln.printer_model_check import STATEMENT_FIELD

    said = base.get(STATEMENT_FIELD)
    if not isinstance(said, dict):
        return
    for key, stated in (("printer_model", said.get("model")), ("serial", said.get("serial"))):
        if key in entry and str(entry[key]).strip().lower() != str(stated or "").strip().lower():
            base.pop(STATEMENT_FIELD, None)
            return


def save_printer(
    name: str,
    printer_type: str,
    host: str,
    *,
    api_key: str | None = None,
    access_code: str | None = None,
    serial: str | None = None,
    machine_identity: MachineIdentity | None = None,
    read_machine_identity: Callable[[], MachineIdentity | None] | None = None,
    printer_model: str | None = None,
    baudrate: int | None = None,
    camera_snapshot_url: str | None = None,
    camera_stream_url: str | None = None,
    set_active: bool = True,
    config_path: Path | None = None,
    probe: bool = True,
) -> PrinterSaveResult:
    """Add a printer to the config file, or update the one saved under *name*.

    A save under a name already in use builds on the saved entry: only the
    fields this call passes are changed, so a model or camera stated once
    survives a later save that changes the address.  It is refused with
    :class:`PrinterNameTaken`, before anything is written, when the saved
    entry is a different machine -- another printer type, another
    serial / mainboard id, or another *machine_identity* from the same
    source -- or a serial-bearing entry re-saved with no serial at a new
    address, which nothing shows to be the same machine.  A printer whose
    address changed and whose id neither side can show is ``"replaced"``:
    the new entry holds only what this call passes, and the result's
    ``notice`` names what the old one had.  Passing either camera URL
    replaces both saved camera URLs.

    *machine_identity* is the id the door read off the machine
    (:meth:`kiln.printers.base.PrinterAdapter.read_machine_identity`),
    stored as ``machine_id`` / ``machine_id_source`` for every type but
    Bambu and Elegoo, whose stated serial is their id.  A saved id matched
    by a later read is how a printer that moved address is known to be the
    same machine; a read that fails is simply not passed.  A door with no
    adapter of its own passes *read_machine_identity* instead: it is called
    once, only when the *probe* finds the address answering, so an address
    that does not answer is never asked twice, and whatever it raises or
    fails to return leaves the save without an id.

    *baudrate* applies to serial printers only; omit it to let the adapter
    fall back to :data:`DEFAULT_SERIAL_BAUDRATE`.

    *camera_snapshot_url* / *camera_stream_url* record a camera the user
    supplies (an http(s) still or MJPEG URL, or an rtsp(s) stream) for any
    printer type.  They are stored as given — a stream URL may embed a
    password, and this file already holds the printer's own secret in the
    same trust — and are read back through
    :func:`kiln.printers.base.apply_external_camera`.

    *probe* asks the address over the network before saving it (up to 5 s
    when nothing answers); a caller that has just asked passes ``False``.

    Returns a :class:`PrinterSaveResult`: the config file's path, and
    whether the printer was added, updated or replaced.
    """
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.setdefault("printers", {})
    if not isinstance(printers, dict):
        raw["printers"] = printers = {}
    if name not in printers:
        # A new name is never Kiln's word for the active printer; a printer
        # already saved under it is updated as any other.
        from kiln.printer_names import reserved_name_said

        reserved = reserved_name_said(name)
        if reserved:
            raise PrinterNameReserved(reserved)

    # The address is asked first, so a reader is handed an address that
    # answers; the name is judged after, by the id that read reports.
    # Nothing is written before the judgement either way.
    cleaned_host, url_warnings, answered = _check_printer_url(
        host, printer_type=printer_type, probe=probe
    )
    if machine_identity is None and read_machine_identity is not None and answered:
        try:
            machine_identity = read_machine_identity()
        except Exception:
            logger.debug("machine identity read for %r failed", name, exc_info=True)
            machine_identity = None

    identity = _identity_from_args(printer_type, serial, machine_identity)
    existing = _judge_existing_printer(name, printers, printer_type, identity, host)

    entry = _printer_entry(
        printer_type,
        cleaned_host,
        api_key=api_key,
        access_code=access_code,
        serial=serial,
        machine_identity=machine_identity,
        printer_model=printer_model,
        baudrate=baudrate,
        camera_snapshot_url=camera_snapshot_url,
        camera_stream_url=camera_stream_url,
    )

    outcome = "added"
    previous_host: str | None = None
    kept: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    if existing is not None:
        match = _match_saved_printer(name, printers, existing, cleaned_host, identity)
        base = match.entry
        if any(key in entry for key in _CAMERA_KEYS):
            for key in (*_CAMERA_KEYS, CAMERA_KEPT_FIELD):
                base.pop(key, None)
        if printer_type == "usb" and baudrate is not None:
            base.pop("baudrate", None)
        kept = tuple(
            k for k in base if k not in entry and k not in ("type", "host", *_MACHINE_ID_KEYS)
        )
        outcome, previous_host, dropped = match.outcome, match.previous_host, match.dropped
        _drop_statement_it_no_longer_fits(base, entry)
        entry = {**base, **entry}

    printers[name] = entry

    if set_active or "active_printer" not in raw:
        raw["active_printer"] = name

    raw.setdefault("settings", {"timeout": 30, "retries": 3})
    _write_config_file(path, raw)

    if url_warnings:
        for w in url_warnings:
            logger.warning("Printer %r URL: %s", name, w)

    return PrinterSaveResult(
        path=path,
        name=name,
        outcome=outcome,
        previous_host=previous_host,
        host=cleaned_host,
        kept=kept,
        dropped=dropped,
        machine_identity=machine_identity if "machine_id" in entry else None,
        answered=answered,
        credential_changed=existing is not None and saved_credential(existing) != saved_credential(entry),
    )


# ---------------------------------------------------------------------------
# One machine, one credential
# ---------------------------------------------------------------------------


def credential_key(printer_type: str) -> str:
    """The entry key a printer of *printer_type* keeps its code, key or
    password under."""
    return "access_code" if _normalize_printer_type(printer_type) == "bambu" else "api_key"


def _entry_type(entry: Mapping[str, Any]) -> str:
    return _normalize_printer_type(str(entry.get("type") or entry.get("printer_type") or ""))


def saved_credential(entry: Mapping[str, Any]) -> str:
    """The code, key or password a saved entry holds, or ``""``: under its
    own key, else under the one another kind of printer uses."""
    key = credential_key(_entry_type(entry))
    other = "api_key" if key == "access_code" else "access_code"
    return as_typed(entry.get(key)) or as_typed(entry.get(other)) or ""


def _is_one_machine(entry: dict[str, Any], other: dict[str, Any]) -> bool:
    """Whether two saved entries are one machine, by what each states.

    A printer whose serial the person states is told by that serial alone:
    another serial at the same address is another printer, and an entry with
    no serial proves nothing.  Any other printer is told by its kind and its
    address (:func:`kiln.registry.saved_machine_key`), unless the ids Kiln
    read off the two differ.
    """
    kind = _entry_type(entry)
    if not kind or kind != _entry_type(other):
        return False
    mine, theirs = _printer_identity(entry), _printer_identity(other)
    if kind in _STATED_IDENTITY_TYPES:
        return mine is not None and mine == theirs
    if mine and theirs and mine.source == theirs.source and mine != theirs:
        return False
    return _at_one_address(entry, other)


def _at_one_address(entry: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    from kiln.registry import saved_machine_key

    key = saved_machine_key(_entry_type(entry), str(entry.get("host") or ""))
    return bool(key) and key == saved_machine_key(_entry_type(other), str(other.get("host") or ""))


@dataclass(frozen=True)
class OtherName:
    """Another name one saved machine is also saved under."""

    name: str
    host: str
    #: Whether it is saved at the address the machine was just saved at.
    same_address: bool
    #: Whether its code, key or password was just replaced.
    changed: bool
    #: Whether it is left holding a different one.
    differs: bool


def share_credential(name: str, *, share: bool = True, config_path: Path | None = None) -> tuple[OtherName, ...]:
    """Give every other name of the machine saved under *name* the code, key
    or password *name* holds, and return those names.

    A machine has one credential, so a name left with an older one stops
    working.  Only the credential is written: an address, a model and a
    camera stay as they were saved, and no name is added or removed.  With
    *share* false nothing is written and the names are only reported.  An
    entry that holds no credential gives none.
    """
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.get("printers")
    entry = printers.get(name) if isinstance(printers, dict) else None
    if not isinstance(entry, dict):
        return ()
    credential, key = saved_credential(entry), credential_key(_entry_type(entry))
    found: list[OtherName] = []
    for other_name, other in printers.items():
        if other_name == name or not isinstance(other, dict) or not _is_one_machine(entry, other):
            continue
        differs = bool(credential) and saved_credential(other) != credential
        if differs and share:
            other[key] = credential
            if key != "api_key":
                other.pop("api_key", None)
        found.append(OtherName(
            name=str(other_name), host=str(other.get("host") or ""),
            same_address=_at_one_address(entry, other),
            changed=differs and share, differs=differs and not share,
        ))
    if any(other.changed for other in found):
        _write_config_file(path, raw)
    return tuple(found)


def saved_cameras(*, config_path: Path | None = None) -> dict[str, tuple[str, ...]]:
    """Each saved printer that has a camera of the person's, and that camera's addresses."""
    raw = _read_config_file(config_path or get_config_path())
    printers = raw.get("printers")
    out: dict[str, tuple[str, ...]] = {}
    for name, entry in (printers.items() if isinstance(printers, dict) else ()):
        if not isinstance(entry, dict):
            continue
        urls = tuple(str(entry[key]) for key in _CAMERA_KEYS if entry.get(key))
        if urls:
            out[str(name)] = urls
    return out


def set_printer_camera(
    name: str,
    *,
    stream_url: str,
    kept: dict[str, Any],
    config_path: Path | None = None,
) -> Path:
    """Save *stream_url* as the saved printer *name*'s camera, with how it came to be kept.

    Replaces that entry's camera addresses and writes *kept* under
    :data:`CAMERA_KEPT_FIELD`; nothing else in the entry changes.  Raises
    :class:`ValueError` when no printer of that name is saved or the address
    is not a camera address.  Returns the path to the config file.
    """
    from kiln.printers.base import validate_external_camera_url

    cleaned = validate_external_camera_url(stream_url, what="camera_stream_url")
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.get("printers")
    if not isinstance(printers, dict) or not isinstance(printers.get(name), dict):
        raise ValueError(f"Printer {name!r} is not saved, so Kiln has nowhere to keep its camera.")
    for key in _CAMERA_KEYS:
        printers[name].pop(key, None)
    printers[name]["camera_stream_url"] = cleaned
    printers[name][CAMERA_KEPT_FIELD] = dict(kept)
    _write_config_file(path, raw)
    return path


#: How often a print report gives the agent a camera picture; the first is what holds until the person chooses.
REPORT_PICTURES = ("every_report", "key_moments")


def saved_setting(name: str, *, config_path: Path | None = None) -> Any:
    """What the person saved for *name* under ``settings`` in the config file; ``None`` when nothing is saved
    or it cannot be read, and always on Kiln's hosted server (one file for every account)."""
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        return None
    try:
        settings = _read_config_file(config_path or get_config_path()).get("settings")
    except Exception:  # noqa: BLE001 -- a setting that cannot be read never fails what asked for it
        logger.debug("%s setting not read", name, exc_info=True)
        return None
    return settings.get(name) if isinstance(settings, dict) else None


def settings_unreadable(*, config_path: Path | None = None) -> bool:
    """Whether the config file is there and Kiln cannot read it: what the person saved in it is not known, and
    nothing may be written over it.  Never on Kiln's hosted server, where nobody's settings are kept in it."""
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        return False
    path = config_path or get_config_path()
    try:
        return path.exists() and not isinstance(yaml.safe_load(path.read_text(encoding="utf-8")) or {}, dict)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return True


def report_pictures(*, config_path: Path | None = None) -> str:
    """The person's choice in :data:`REPORT_PICTURES`; the first when none is saved or readable."""
    choice = saved_setting("report_pictures", config_path=config_path)
    return choice if choice in REPORT_PICTURES else REPORT_PICTURES[0]


def set_report_pictures(choice: str, *, config_path: Path | None = None) -> bool:
    """Save *choice* (:func:`save_setting`); ``False``, with nothing written, for an unknown choice."""
    return choice in REPORT_PICTURES and save_setting("report_pictures", choice, config_path=config_path)


def save_setting(name: str, value: Any, *, config_path: Path | None = None) -> bool:
    """Save *value* for *name* under ``settings`` and change nothing else; ``None`` takes the setting away.
    ``False``, with nothing written, on Kiln's hosted server (one file for every account), and when the file
    cannot be read or written."""
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        return False
    path = config_path or get_config_path()
    try:
        if settings_unreadable(config_path=path):
            # Writing now would lose what the file holds, the saved printers among it.
            return False
        raw = _read_config_file(path)
        settings = raw.get("settings")
        kept = {key: held for key, held in (settings if isinstance(settings, dict) else {}).items() if key != name}
        raw["settings"] = kept if value is None else {**kept, name: value}
        _write_config_file(path, raw)
    except (OSError, UnicodeDecodeError):
        logger.warning("Could not save the %s setting", name, exc_info=True)
        return False
    return True


def set_printer_model(
    name: str,
    printer_model: str,
    *,
    config_path: Path | None = None,
    statement: dict[str, Any] | None = None,
) -> Path:
    """Record which catalog model the saved printer *name* is.

    Changes that one field of that one entry, and its owner's statement
    (:data:`kiln.printer_model_check.STATEMENT_FIELD`): written when
    *statement* is given, taken away otherwise.  Raises :class:`ValueError`
    when no printer of that name is saved.  Returns the path to the config
    file.
    """
    from kiln.printer_model_check import STATEMENT_FIELD

    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.get("printers")
    if not isinstance(printers, dict) or not isinstance(printers.get(name), dict):
        raise ValueError(f"Printer {name!r} not found.")
    if printers[name].get("printer_model") != printer_model:
        # A size recorded for the model it was is no fact about the one it is now.
        for field in KIT_BED_FIELDS:
            printers[name].pop(field, None)
    printers[name]["printer_model"] = printer_model
    if statement is not None:
        printers[name][STATEMENT_FIELD] = dict(statement)
    else:
        printers[name].pop(STATEMENT_FIELD, None)
    _write_config_file(path, raw)
    return path


#: The fields a saved printer built in one of several sizes keeps its size
#: in: the bed, the kind of source (kiln.safety_profiles.BED_SOURCE_KINDS)
#: and where it was read or said.
KIT_BED_FIELDS = ("kit_bed_mm", "kit_bed_source", "kit_bed_where")


def set_printer_kit_bed(
    name: str,
    bed_mm: Any,
    *,
    source: str,
    where: str = "",
    config_path: Path | None = None,
) -> Path:
    """Record which of its maker's sizes the saved printer *name* is.

    Changes only the :data:`KIT_BED_FIELDS` of that one entry.  Raises
    :class:`ValueError` when no printer of that name is saved or the bed is
    not three positive numbers.  Returns the path to the config file.
    """
    try:
        bed = [float(side) for side in bed_mm]
    except (TypeError, ValueError):
        raise ValueError("bed_mm must be three positive numbers [x, y, z]") from None
    if len(bed) != 3 or min(bed) <= 0:
        raise ValueError("bed_mm must be three positive numbers [x, y, z]")
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.get("printers")
    if not isinstance(printers, dict) or not isinstance(printers.get(name), dict):
        raise ValueError(f"Printer {name!r} not found.")
    printers[name]["kit_bed_mm"] = bed
    printers[name]["kit_bed_source"] = str(source)
    printers[name]["kit_bed_where"] = str(where or "").strip()[:200]
    _write_config_file(path, raw)
    return path


def set_active_printer(
    name: str,
    *,
    config_path: Path | None = None,
) -> None:
    """Set the active printer in the config file.

    Raises :class:`ValueError` if the printer doesn't exist.
    """
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.get("printers", {})

    if name not in printers:
        raise ValueError(f"Printer {name!r} not found.  Available: {', '.join(printers.keys()) or '(none)'}")

    raw["active_printer"] = name
    _write_config_file(path, raw)


def list_printers(
    *,
    config_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Return a list of saved printers with name, type, host, active flag."""
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.get("printers", {})
    active = raw.get("active_printer", "")

    result: list[dict[str, Any]] = []
    for name, cfg in printers.items():
        if not isinstance(cfg, dict):
            continue
        result.append(
            {
                "name": name,
                "type": cfg.get("type", "unknown"),
                "host": cfg.get("host", ""),
                "active": name == active,
            }
        )
    return result


def remove_printer(
    name: str,
    *,
    config_path: Path | None = None,
) -> None:
    """Remove a printer from the config file."""
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.get("printers", {})

    if name not in printers:
        raise ValueError(f"Printer {name!r} not found.")

    del printers[name]

    if raw.get("active_printer") == name:
        if printers:
            raw["active_printer"] = next(iter(printers))
        else:
            raw.pop("active_printer", None)

    _write_config_file(path, raw)


def rename_printer(
    old_name: str,
    new_name: str,
    *,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Move the saved printer *old_name* to *new_name* in the config file,
    keeping its place in the list and its entry as it was; ``active_printer``
    follows it.  Returns the entry.

    The config half only: :func:`kiln.printer_rename.rename_printer` is the
    door that carries the printer's records with it.
    """
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    printers = raw.get("printers", {})
    if not isinstance(printers, dict) or old_name not in printers:
        raise ValueError(f"Printer {old_name!r} not found.")
    if new_name in printers:
        raise ValueError(f"A printer named {new_name!r} is already saved.")
    renamed: dict[str, Any] = {}
    for name, entry in printers.items():
        renamed[new_name if name == old_name else name] = entry
    raw["printers"] = renamed
    if raw.get("active_printer") == old_name:
        raw["active_printer"] = new_name
    _write_config_file(path, raw)
    entry = renamed[new_name]
    return entry if isinstance(entry, dict) else {}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def validate_printer_config(cfg: dict[str, Any]) -> tuple[bool, str | None]:
    """Check that a printer config dict has the required fields.

    Returns ``(True, None)`` or ``(False, error_message)``.
    """
    ptype = _normalize_printer_type(cfg.get("type", ""))
    if ptype not in PRINTER_TYPES:
        return False, f"Unknown printer type: {ptype!r}"

    host = cfg.get("host", "")
    if not host:
        return False, "host is required"

    gaps = missing_needs(ptype, cfg)
    if gaps:
        keys = " and ".join(need.key for need in gaps)
        return False, f"{needs_sentence(ptype, gaps)} In config.yaml it goes under {keys}."

    return True, None


# ---------------------------------------------------------------------------
# Billing configuration
# ---------------------------------------------------------------------------


def get_billing_config(
    *,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Return the ``billing`` section of the config file.

    Returns an empty dict if the section doesn't exist.  Environment
    variable overrides:

    - ``KILN_BILLING_MAX_PER_ORDER`` → ``spend_limits.max_per_order_usd``
    - ``KILN_BILLING_MONTHLY_CAP``  → ``spend_limits.monthly_cap_usd``
    """
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    billing = raw.get("billing", {})
    if not isinstance(billing, dict):
        billing = {}

    # Ensure user_id exists.
    if "user_id" not in billing:
        billing["user_id"] = str(uuid.uuid4())
        raw["billing"] = billing
        _write_config_file(path, raw)

    # Env var overrides for spend limits.
    limits = billing.setdefault("spend_limits", {})
    env_max = os.environ.get("KILN_BILLING_MAX_PER_ORDER")
    if env_max:
        with contextlib.suppress(ValueError):
            limits["max_per_order_usd"] = float(env_max)
    env_cap = os.environ.get("KILN_BILLING_MONTHLY_CAP")
    if env_cap:
        with contextlib.suppress(ValueError):
            limits["monthly_cap_usd"] = float(env_cap)

    return billing


def save_billing_config(
    data: dict[str, Any],
    *,
    config_path: Path | None = None,
) -> None:
    """Write the ``billing`` section to the config file.

    Merges *data* into the existing billing section (does not clobber
    other config sections).
    """
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    existing = raw.get("billing", {})
    if not isinstance(existing, dict):
        existing = {}
    existing.update(data)
    raw["billing"] = existing
    _write_config_file(path, raw)


def get_or_create_user_id(
    *,
    config_path: Path | None = None,
) -> str:
    """Return the user ID from billing config, creating one if needed."""
    billing = get_billing_config(config_path=config_path)
    return billing["user_id"]


# ---------------------------------------------------------------------------
# Trusted printers whitelist
# ---------------------------------------------------------------------------


def get_trusted_printers(
    *,
    config_path: Path | None = None,
) -> list[str]:
    """Return the list of trusted printer hostnames/IPs.

    Checks ``KILN_TRUSTED_PRINTERS`` env var first (comma-separated).
    Falls back to the ``trusted_printers`` list in the config file.
    """
    env_val = os.environ.get("KILN_TRUSTED_PRINTERS", "")
    if env_val:
        return [h.strip() for h in env_val.split(",") if h.strip()]

    path = config_path or get_config_path()
    raw = _read_config_file(path)
    trusted = raw.get("trusted_printers", [])
    if not isinstance(trusted, list):
        return []
    return [str(h) for h in trusted]


def add_trusted_printer(
    host: str,
    *,
    config_path: Path | None = None,
) -> None:
    """Add a hostname/IP to the trusted printers list."""
    host = host.strip()
    if not host:
        raise ValueError("host is required")

    path = config_path or get_config_path()
    raw = _read_config_file(path)
    trusted = raw.get("trusted_printers", [])
    if not isinstance(trusted, list):
        trusted = []

    if host not in trusted:
        trusted.append(host)
        raw["trusted_printers"] = trusted
        _write_config_file(path, raw)


def remove_trusted_printer(
    host: str,
    *,
    config_path: Path | None = None,
) -> None:
    """Remove a hostname/IP from the trusted printers list.

    Raises :class:`ValueError` if the host is not in the list.
    """
    host = host.strip()
    path = config_path or get_config_path()
    raw = _read_config_file(path)
    trusted = raw.get("trusted_printers", [])
    if not isinstance(trusted, list):
        trusted = []

    if host not in trusted:
        raise ValueError(f"Printer {host!r} is not in the trusted list.")

    trusted.remove(host)
    raw["trusted_printers"] = trusted
    _write_config_file(path, raw)


def is_trusted_printer(
    host: str,
    *,
    config_path: Path | None = None,
) -> bool:
    """Check whether a hostname/IP is in the trusted printers list."""
    trusted = get_trusted_printers(config_path=config_path)
    return host.strip() in trusted


# ---------------------------------------------------------------------------
# Prints directory
# ---------------------------------------------------------------------------

_DEFAULT_PRINTS_DIR = Path.home() / "Kiln" / "prints"


def get_prints_dir(
    *,
    config_path: Path | None = None,
) -> Path:
    """Return the base directory for saved print artifacts.

    Resolution order:
        1. ``KILN_PRINTS_DIR`` environment variable.
        2. ``prints_dir`` key in the config file.
        3. Default: ``~/Kiln/prints/``.

    The directory is created automatically if it does not exist.
    """
    # 1. Env var
    env_val = os.environ.get("KILN_PRINTS_DIR", "")
    if env_val:
        prints_dir = Path(env_val).expanduser()
    else:
        # 2. Config file
        path = config_path or get_config_path()
        raw = _read_config_file(path)
        cfg_val = raw.get("prints_dir", "")
        if cfg_val:
            prints_dir = Path(str(cfg_val)).expanduser()
        else:
            # 3. Default
            prints_dir = _DEFAULT_PRINTS_DIR

    prints_dir.mkdir(parents=True, exist_ok=True)
    return prints_dir


def get_project_prints_dir(
    project_name: str,
    *,
    config_path: Path | None = None,
) -> Path:
    """Create and return a project-specific prints directory.

    Creates ``<prints_dir>/<project_name>/`` with standard subdirectories:
    ``stl``, ``gcode``, ``3mf``, and ``previews``.

    Returns the project directory path (the parent of the subdirectories).
    """
    base = get_prints_dir(config_path=config_path)
    project_dir = base / project_name
    for subdir in ("stl", "gcode", "3mf", "previews"):
        (project_dir / subdir).mkdir(parents=True, exist_ok=True)
    return project_dir
