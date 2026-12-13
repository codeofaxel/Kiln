"""Incident auto-recording: capture a full evidence envelope on dangerous print failures.

When a print fails in a way that matters for safety (a cancel before the
first significant layer, a suspected nozzle crash, a thermal anomaly, a
firmware HMS error), this module copies every artifact about the event into
one self-contained directory under ``~/.kiln/incidents/``.

* Recording never raises: a failure inside the recorder is logged and swallowed.
* Referenced files (STL, gcode, 3mf, camera JPG) are copied in, never linked.
* Every incident has ``incident.json`` (the full record) and ``report.md``
  (a short human summary).
* ``export_incident_for_sharing`` returns an anonymized copy with paths,
  addresses and serials removed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import threading
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words

# Serializes incident-id generation and directory creation.
_INCIDENT_ID_LOCK = threading.Lock()

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants

#: Default root for incident directories.  Overridable via ``root_dir`` param
#: on every public entry point so tests can redirect to ``tmp_path``.
DEFAULT_INCIDENTS_ROOT = Path.home() / ".kiln" / "incidents"

#: File names written inside each incident directory.  Centralized so tests
#: and exporters don't hard-code strings.
REPORT_FILENAME = "report.md"
STATUS_FILENAME = "printer_status.json"
INCIDENT_JSON_FILENAME = "incident.json"

#: Fields in the incident record that, if present, point at a file we must
#: copy in.  Value is the stem we use for the copied file.
_FILE_FIELDS: dict[str, str] = {
    "stl_path": "model.stl",
    "gcode_path": "job.gcode",
    "threemf_path": "job.3mf",
    "camera_snapshot_path": "camera.jpg",
}


# ---------------------------------------------------------------------------
# Public API


def record_incident(
    incident_type: str,
    printer_status: dict[str, Any],
    *,
    printer_id: str | None = None,
    stl_path: str | Path | None = None,
    gcode_path: str | Path | None = None,
    threemf_path: str | Path | None = None,
    camera_snapshot_path: str | Path | None = None,
    bbox_info: dict[str, Any] | None = None,
    user_description: str | None = None,
    tool_call_trace: list[dict[str, Any]] | None = None,
    tags: list[str] | None = None,
    root_dir: str | Path | None = None,
) -> str:
    """Create an incident envelope and return its absolute path.

    Parameters
    ----------
    incident_type
        Short slug identifying the failure class.  Examples:
        ``"user_cancel_pre_layer_5"``, ``"nozzle_crash_suspected"``,
        ``"thermal_anomaly"``, ``"hms_error"``.  Used in the directory name
        and for grouping in analytics.
    printer_status
        Dict of printer state at the moment the incident fired; serialized as given.
    printer_id
        Logical printer ID (e.g. ``"default"`` or ``"bambu_a1_shop_02"``).
    stl_path, gcode_path, threemf_path, camera_snapshot_path
        Optional paths to evidence files.  Each is copied into the incident
        directory.  Missing files are logged at WARNING and skipped — they
        don't fail the recording.
    bbox_info
        Optional bounding-box dict (output of the bed_fit / mesh analysis
        modules), recorded for crash diagnosis.
    user_description
        Free-form text from the user describing what they saw.  Shown
        prominently in ``report.md``.
    tool_call_trace
        Ordered list of tool-call dicts leading up to the incident, ideally
        ``{"tool": str, "args": dict}``; serialized as given.
    tags
        Free-form tags for filtering later (e.g. ``["bambu_a1", "A1-mini",
        "off_bed_geometry"]``).
    root_dir
        Override the incidents root.  Defaults to ``~/.kiln/incidents``.
        Tests pass a ``tmp_path`` so they never touch the real directory.

    Returns
    -------
    str
        Absolute path to the created incident directory, returned even when
        some artifact copies failed.
    """
    root = Path(root_dir) if root_dir is not None else DEFAULT_INCIDENTS_ROOT
    root.mkdir(parents=True, exist_ok=True)

    # Two incidents at once never share a directory.
    with _INCIDENT_ID_LOCK:
        incident_id = _generate_incident_id(incident_type)
        incident_dir = root / incident_id
        # One retry with a new id when the directory already exists.
        if incident_dir.exists():
            incident_id = _generate_incident_id(incident_type + "_r")
            incident_dir = root / incident_id
        incident_dir.mkdir(parents=True, exist_ok=True)

    # The structured record; artifact entries are added as files are copied.
    record: dict[str, Any] = {
        "incident_id": incident_id,
        "incident_type": incident_type,
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
        "printer_status": printer_status,
    }
    if printer_id is not None:
        record["printer_id"] = printer_id
    if bbox_info is not None:
        record["bbox_info"] = bbox_info
    if user_description is not None:
        record["user_description"] = user_description
    if tool_call_trace is not None:
        record["tool_call_trace"] = tool_call_trace
    if tags is not None:
        record["tags"] = list(tags)

    # Copy evidence files, recording the original path and the copied name.
    file_inputs = {
        "stl_path": stl_path,
        "gcode_path": gcode_path,
        "threemf_path": threemf_path,
        "camera_snapshot_path": camera_snapshot_path,
    }
    artifacts: dict[str, dict[str, str]] = {}
    for field, src in file_inputs.items():
        if src is None:
            continue
        copied = _copy_artifact(src, incident_dir, _FILE_FIELDS[field])
        entry: dict[str, str] = {"original_path": str(src)}
        if copied is not None:
            entry["copied_as"] = copied
        else:
            entry["copy_error"] = "source missing or unreadable; see log"
        artifacts[field] = entry
    if artifacts:
        record["artifacts"] = artifacts

    # printer_status.json, pretty-printed, as its own file.
    _write_json(incident_dir / STATUS_FILENAME, printer_status)

    # incident.json — full record in one place for machine readers.
    _write_json(incident_dir / INCIDENT_JSON_FILENAME, record)

    # report.md — human-readable summary of everything above.
    (incident_dir / REPORT_FILENAME).write_text(
        _render_report(record, artifacts), encoding="utf-8"
    )

    logger.info("incident recorded: %s", incident_dir)
    return str(incident_dir)


def list_incidents(
    limit: int = 20, *, root_dir: str | Path | None = None
) -> list[dict[str, Any]]:
    """Return metadata for the most recent incidents, newest first.

    Each returned dict has at least ``incident_id``, ``incident_type``,
    ``path``, and ``recorded_at_utc`` (if the underlying ``incident.json``
    is intact).  Incidents with a corrupt or missing ``incident.json`` are
    still listed by directory name.  Sorted by directory name, then mtime.
    """
    root = Path(root_dir) if root_dir is not None else DEFAULT_INCIDENTS_ROOT
    if not root.exists():
        return []

    entries: list[tuple[str, float, Path]] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        try:
            mtime = child.stat().st_mtime
        except OSError:
            mtime = 0.0
        entries.append((child.name, mtime, child))

    # Newest first: by name (it begins with the timestamp), then mtime.
    entries.sort(key=lambda e: (e[0], e[1]), reverse=True)

    results: list[dict[str, Any]] = []
    for name, _mtime, path in entries[:limit]:
        meta = _load_incident_meta(path)
        meta.setdefault("incident_id", name)
        meta["path"] = str(path)
        results.append(meta)
    return results


def export_incident_for_sharing(
    incident_id: str,
    strip_user_paths: bool = True,
    *,
    root_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Return an anonymized copy of an incident record.

    Keeps printer model, material, bbox, failure type and a gcode sample;
    removes home paths, hostnames, printer addresses and serials, and file
    names.  When ``strip_user_paths`` is False, original paths are kept
    (scrubbed); addresses, serials and MAC-like strings are always redacted.
    """
    root = Path(root_dir) if root_dir is not None else DEFAULT_INCIDENTS_ROOT
    incident_dir = root / incident_id
    incident_path = incident_dir / INCIDENT_JSON_FILENAME
    if not incident_path.exists():
        raise FileNotFoundError(f"incident not found: {incident_id}")

    raw = json.loads(incident_path.read_text(encoding="utf-8"))

    # A deep copy through a JSON round-trip.
    record = json.loads(json.dumps(raw))

    # Remove fields that are inherently user-identifying even after scrubbing.
    record.pop("user_description", None)
    record.pop("tool_call_trace", None)

    if "artifacts" in record:
        slim: dict[str, dict[str, str]] = {}
        for field, entry in record["artifacts"].items():
            slim_entry: dict[str, str] = {}
            if "copied_as" in entry:
                slim_entry["copied_as"] = entry["copied_as"]
            if strip_user_paths:
                # Drop original_path entirely — it's ``/Users/<name>/...``.
                pass
            else:
                slim_entry["original_path"] = _scrub_string(
                    entry.get("original_path", "")
                )
            slim[field] = slim_entry
        record["artifacts"] = slim

    # Scrub personal data from every string; ``artifacts`` is scrubbed
    # separately, keeping its already-slimmed entries.
    artifacts = record.pop("artifacts", None)
    record = _scrub_value(record, strip_user_paths)
    if artifacts is not None:
        record["artifacts"] = _scrub_value(
            artifacts, strip_user_paths=False
        )

    # Attach the scrubbed start of the gcode, when there is one.
    gcode_sample = _read_gcode_sample(incident_dir)
    if gcode_sample:
        record["gcode_sample"] = gcode_sample

    record["anonymized"] = True
    return record


# ---------------------------------------------------------------------------
# Internals


def _generate_incident_id(incident_type: str) -> str:
    """Build ``YYYY-MM-DD_HH-MM-SS_<type>_<hash>``.

    The hash keeps two incidents in the same second apart.
    """
    now = datetime.now()
    # Slug the type: letters, digits, underscore only.  Agents pass arbitrary
    # strings and a stray slash would break the directory.
    safe_type = re.sub(r"[^a-zA-Z0-9_]+", "_", incident_type).strip("_") or "unknown"
    short_hash = hashlib.sha1(
        f"{now.isoformat()}_{safe_type}_{time.perf_counter_ns()}".encode()
    ).hexdigest()[:8]
    return f"{now.strftime('%Y-%m-%d_%H-%M-%S')}_{safe_type}_{short_hash}"


def _copy_artifact(src: str | Path, dest_dir: Path, dest_name: str) -> str | None:
    """Copy ``src`` into ``dest_dir/dest_name``.  Return the filename or None.

    Failures are logged at WARNING and swallowed.
    """
    src_path = Path(src)
    if not src_path.exists():
        logger.warning("incident artifact missing, skipping: %s", src_path)
        return None
    try:
        # Keep the source file's extension.
        suffix = src_path.suffix
        if suffix and not dest_name.endswith(suffix):
            dest_name = f"{Path(dest_name).stem}{suffix}"
        dest = dest_dir / dest_name
        shutil.copy2(src_path, dest)
        return dest.name
    except OSError as exc:
        logger.warning("incident artifact copy failed %s: %s", src_path, exc)
        return None


def _write_json(path: Path, data: Any) -> None:
    """Write ``data`` as pretty JSON.  Swallow-and-log unserializable values."""
    try:
        path.write_text(
            json.dumps(data, indent=2, default=_json_default, sort_keys=False),
            encoding="utf-8",
        )
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("incident json write failed %s: %s", path, exc)


def _json_default(obj: Any) -> Any:
    """Fallback for non-JSON-native values (Path, datetime, sets, etc.)."""
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (datetime,)):
        return obj.isoformat()
    if isinstance(obj, (set, frozenset)):
        return sorted(obj, key=str)
    if hasattr(obj, "__dict__"):
        return {k: v for k, v in obj.__dict__.items() if not k.startswith("_")}
    return str(obj)


def _render_report(record: dict[str, Any], artifacts: dict[str, dict[str, str]]) -> str:
    """Render a short markdown report: what failed, on what printer, and what to know."""
    lines: list[str] = []
    lines.append(f"# Incident {record['incident_id']}")
    lines.append("")
    lines.append(f"- **type**: `{record['incident_type']}`")
    lines.append(f"- **recorded_at_utc**: {record['recorded_at_utc']}")
    if "printer_id" in record:
        lines.append(f"- **printer_id**: `{record['printer_id']}`")
    if "tags" in record:
        lines.append("- **tags**: " + ", ".join(f"`{t}`" for t in record["tags"]))
    lines.append("")

    if "user_description" in record:
        lines.append("## User description")
        lines.append("")
        lines.append(record["user_description"].strip())
        lines.append("")

    if "bbox_info" in record:
        lines.append("## Bounding box")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(record["bbox_info"], indent=2))
        lines.append("```")
        lines.append("")

    lines.append("## Printer status (see `printer_status.json`)")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(record.get("printer_status", {}), indent=2))
    lines.append("```")
    lines.append("")

    if artifacts:
        lines.append("## Artifacts")
        lines.append("")
        for field, entry in artifacts.items():
            copied = entry.get("copied_as", "(copy failed)")
            orig = entry.get("original_path", "")
            lines.append(f"- **{field}** → `{copied}`  (from `{orig}`)")
        lines.append("")

    if "tool_call_trace" in record:
        lines.append("## Tool call trace")
        lines.append("")
        for i, call in enumerate(record["tool_call_trace"], start=1):
            tool = call.get("tool", "?") if isinstance(call, dict) else str(call)
            lines.append(f"{i}. `{tool}`")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append("Full machine-readable record: `incident.json`.")
    lines.append("")
    return "\n".join(lines)


def _load_incident_meta(path: Path) -> dict[str, Any]:
    """Return a light metadata dict for ``list_incidents``."""
    meta_path = path / INCIDENT_JSON_FILENAME
    if not meta_path.exists():
        return {"incident_id": path.name, "warning": "incident.json missing"}
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"incident_id": path.name, "warning": f"Kiln couldn't read this record: {_plain_words.said(exc)}.", **_plain_words.detail_field(exc)}
    return {
        "incident_id": raw.get("incident_id", path.name),
        "incident_type": raw.get("incident_type"),
        "recorded_at_utc": raw.get("recorded_at_utc"),
        "printer_id": raw.get("printer_id"),
        "tags": raw.get("tags", []),
    }


# ---------------------------------------------------------------------------
# Anonymization

#: IPv4 like 10.0.1.23 — greedy enough for private-range addresses.
_IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")

#: MAC address, colon- or dash-separated.
_MAC_RE = re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b")

#: User home paths on macOS and Linux, replaced with ``<HOME>``.
_HOME_RE = re.compile(r"/(?:Users|home)/[^/\s\"']+")

#: Printer serial numbers.
_SERIAL_RE = re.compile(r"\b0[0-9A-Z]{2}[0-9A-Z]{11,}\b")


def _scrub_string(value: str) -> str:
    """Apply all PII regexes to a single string."""
    value = _HOME_RE.sub("<HOME>", value)
    value = _IPV4_RE.sub("<IP>", value)
    value = _MAC_RE.sub("<MAC>", value)
    value = _SERIAL_RE.sub("<SERIAL>", value)
    return value


def _scrub_value(value: Any, strip_user_paths: bool) -> Any:
    """Recursively walk a JSON-ish value, scrubbing strings in place.

    ``strip_user_paths`` decides whether keys that name filesystem paths
    are dropped; the regex scrub always runs.
    """
    if isinstance(value, str):
        scrubbed = _scrub_string(value)
        return scrubbed
    if isinstance(value, list):
        return [_scrub_value(v, strip_user_paths) for v in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if strip_user_paths and _is_pathy_key(k):
                # Keep the key but collapse the value to a marker so schema
                # consumers don't choke on a missing field.
                out[k] = "<REDACTED_PATH>"
                continue
            out[k] = _scrub_value(v, strip_user_paths)
        return out
    return value


def _is_pathy_key(key: str) -> bool:
    """Heuristic: does this key name a filesystem path?"""
    lk = key.lower()
    return lk.endswith("_path") or lk in {"path", "filename", "file_name", "file"}


def _read_gcode_sample(incident_dir: Path, max_lines: int = 100) -> str | None:
    """Return the first ``max_lines`` of any copied gcode file, scrubbed."""
    for candidate in incident_dir.glob("job.gcode*"):
        try:
            with candidate.open("r", encoding="utf-8", errors="replace") as fh:
                head = list(_take(fh, max_lines))
            return _scrub_string("".join(head))
        except OSError:
            continue
    return None


def _take(it: Iterable[str], n: int) -> Iterable[str]:
    for i, item in enumerate(it):
        if i >= n:
            return
        yield item
