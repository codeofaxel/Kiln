"""Copying a printer's own files onto this computer.

``fetch_from_printer`` copies files from one or more of the person's
printers, and files the person hands over, into a new folder under
``~/Downloads/Kiln``, for a purpose the person names.  Which files, what each
one is, which details to take out of a copy, how long a copy is worth
keeping, and what to tell the person are answered by Kiln's servers
(:mod:`kiln._pro_fetch_bridge`); this module carries the answer out on this
computer and says what happened.  Every step on a printer is a read: nothing
on a printer is changed, a file the person handed over is copied and never
changed, and no copied file is sent anywhere.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins`.  The
tool body is a module-level function so it can be called directly.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from kiln import plain_words as _plain_words
from kiln import redaction as _redaction
from kiln.errors import HostedUnavailableError
from kiln.printers.base import FetchCapReached, FolderEntry, PrinterEngagementError, PrinterError, write_capped
from kiln.registry import PrinterNotFoundError

_logger = logging.getLogger(__name__)

#: The most bytes of one file a look reads, and the most characters of a value it reads.
READ_CEILING_BYTES = 32
VALUE_CEILING_CHARS = 64
#: The most read steps, and the most value steps, one look carries out.
MAX_READS = 4
MAX_VALUES = 4
#: Words that keep a file or a value from being read at all, wherever they sit in its name.
SECRET_WORDS = ("secret", "token", "key", "password", "passwd", "credential", ".env")
#: The most one call copies, across every printer it covers, whatever an answer allows.
FETCH_CEILING_BYTES = 2 * 1024**3
#: The most entries of one listing sent to Kiln's servers.
MAX_LISTED = 2000
#: The most rules one answer applies, and the longest marker a rule may name.
MAX_RULES = 32
MAX_MARKER_CHARS = 64
#: What a marker rule writes in place of the rest of the line.
REMOVED = "[removed by Kiln]"
#: Kiln's own redactions a rule may name, by kind (:mod:`kiln.redaction`).
REDACTION_KINDS: dict[str, Callable[[str], str]] = {
    "secrets": _redaction.redact_secrets,
    "serials": _redaction.redact_serials,
    "places": _redaction.redact_places,
    "local_network": _redaction.redact_local_network,
    "private_addresses": _redaction.redact_private_ips,
    "home_folders": _redaction.redact_home_paths,
    "everything": _redaction.redact_machine_text,
}
#: A line longer than this is left as it is.
MAX_SCRUB_LINE_BYTES = 64 * 1024
#: The file in every folder this tool makes, naming the tool and when.
MARKER_NAME = ".kiln-fetch"
MARKER_MAKER = "fetch_from_printer"
#: A keep period outside these days is not used.
KEEP_DAYS_RANGE = (1, 3650)

_PURPOSE_CHARS = 200
_COPY_CHUNK_BYTES = 1024 * 1024
_UNSAFE_NAME = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
#: The only text a read or a value may send: one short run of these.
_PLAIN_TOKEN = re.compile(r"[A-Za-z0-9._-]+")
_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
)
_ARCHIVE_SUFFIXES = frozenset({".zip", ".gz", ".tgz", ".tar", ".7z", ".rar", ".bz2", ".xz", ".zst", ".lz4"})
_ARCHIVE_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"\x1f\x8b", b"7z\xbc\xaf\x27\x1c", b"Rar!", b"BZh", b"\xfd7zXZ", b"\x28\xb5\x2f\xfd")

_HOSTED_REFUSAL = (
    "Copying a printer's files runs on the computer the printer is connected to, not on Kiln's "
    "servers, so nothing was copied. Ask again from Kiln on that computer."
)
#: Why a look step was not done, when the printer has no way to do it.
_CANNOT_LOOK = {
    "list": "this printer has no way for Kiln to list a folder",
    "read": "this printer has no way for Kiln to read a file",
    "value": "this printer doesn't report that value to Kiln",
}
_CANNOT_COPY = "this printer has no way for Kiln to copy a file"
_UNKNOWN_STEP = "this Kiln doesn't know that step; updating Kiln may help"
_NOT_PLAIN = "not a plain value, kept on this computer"
_SECRET_NAME = "Kiln does not read a file or a value whose name suggests a secret"
_TOO_MANY = {
    "read": f"Kiln reads at most {MAX_READS} files in one look",
    "value": f"Kiln reads at most {MAX_VALUES} values in one look",
}
_OVER_LIMIT = "it is larger than what is left of the size limit for this copy"
_AFTER_LIMIT = "Kiln stopped at the size limit before this one"


class _HandedFileMissing(ValueError):
    """A file the person handed over is not there."""


@dataclass
class _Source:
    """Where one file to copy comes from: the printer, or a file the person handed over."""

    name: str
    size: int | None
    where: dict[str, Any] | None = None
    path: Path | None = None


@dataclass
class _Copied:
    """What copying one printer's files did."""

    folder: Path | None = None
    files: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Where copies go
# ---------------------------------------------------------------------------


def downloads_root() -> Path:
    """``~/Downloads/Kiln``, where copies go; refused on Kiln's own servers."""
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        raise HostedUnavailableError(_HOSTED_REFUSAL)
    return Path.home() / "Downloads" / "Kiln"


def safe_name(raw: Any, fallback: str) -> str:
    """*raw* as one plain file name: no folders, not hidden, nothing a desktop refuses in a name."""
    text = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = _UNSAFE_NAME.sub("_", text).strip().lstrip(".").rstrip(". ").strip()
    if not text:
        text = fallback
    if text.split(".", 1)[0].lower() in _RESERVED_NAMES:
        text = f"_{text}"
    if len(text) > 120:
        stem, dot, ext = text.rpartition(".")
        text = f"{stem[: 119 - len(ext)]}.{ext}" if dot and stem and len(ext) <= 16 else text[:120]
    return text


def _new_folder(root: Path, printer: str) -> Path:
    """A new dated folder for *printer*'s copies, with this tool's marker in it."""
    parent = root / safe_name(printer, "printer")
    parent.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d %H.%M.%S")
    for n in range(1, 1000):
        folder = parent / (stamp if n == 1 else f"{stamp} ({n})")
        try:
            folder.mkdir()
        except FileExistsError:
            continue
        marker = {"made_by": MARKER_MAKER, "made_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        (folder / MARKER_NAME).write_text(json.dumps(marker), encoding="utf-8")
        return folder
    raise OSError(f"every folder name for {stamp} is taken in {parent}")


def _unique(folder: Path, name: str) -> Path:
    """*name* in *folder*, numbered when a file of that name is already there."""
    target = folder / name
    stem, dot, ext = name.rpartition(".")
    n = 2
    while target.exists():
        target = folder / (f"{stem} ({n}).{ext}" if dot and stem else f"{name} ({n})")
        n += 1
    return target


# ---------------------------------------------------------------------------
# Looking at the printer
# ---------------------------------------------------------------------------


def _why(exc: BaseException) -> str:
    """What *exc* says, as one plain clause."""
    return " ".join(_plain_words.said(exc).split()).rstrip(".")


def _read_cap(raw: Any) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return min(raw, READ_CEILING_BYTES)
    return READ_CEILING_BYTES


def _place(where: Any) -> str:
    """Where a look step reads, in words a person can match to the printer."""
    if not isinstance(where, dict):
        return str(where)
    parts = [str(where[k]) for k in ("root", "path", "download", "key") if isinstance(where.get(k), str) and where.get(k)]
    return " ".join(parts) or json.dumps(where, default=str)[:200]


def _names_a_secret(where: Any) -> bool:
    """Whether any name in *where* holds one of :data:`SECRET_WORDS`, in any case."""
    names = [where] if isinstance(where, str) else list(where.values()) if isinstance(where, dict) else []
    return any(word in str(name).lower() for name in names for word in SECRET_WORDS)


def _plain(data: bytes | str, *, chars: int, cut_at: int | None = None) -> str | None:
    """*data* as one plain token of at most *chars* characters, or ``None``.

    A read that filled *cut_at* bytes and ends in no space may be the start of
    something longer, so it is never one.
    """
    raw = data if isinstance(data, str) else bytes(data).decode("utf-8", errors="replace")
    token = raw.strip()
    if cut_at is not None and len(data) >= cut_at and raw == raw.rstrip():
        return None
    return token if len(token) <= chars and _PLAIN_TOKEN.fullmatch(token) else None


def _look(adapter: Any, items: Any) -> tuple[dict[Any, list[FolderEntry]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Carry out a look: each listing, by its id; the reading for Kiln's servers; and, for the
    person, every file and value read on the printer and whether its text went with the ask."""
    listed: dict[Any, list[FolderEntry]] = {}
    reading: dict[str, list[dict[str, Any]]] = {"found": [], "read": [], "value": [], "failed": []}
    told: list[dict[str, Any]] = []
    counted = {"read": 0, "value": 0}
    for item in items if isinstance(items, list) else []:
        ident = item.get("id") if isinstance(item, dict) else None
        if not isinstance(ident, (int, str)) or isinstance(ident, bool):
            continue
        op, where = item.get("op"), item.get("where")
        reads = op in counted
        if reads:
            counted[op] += 1
            refused = _TOO_MANY[op] if counted[op] > (MAX_READS if op == "read" else MAX_VALUES) else ""
            refused = refused or (_SECRET_NAME if _names_a_secret(where) else "")
            if refused:
                reading["failed"].append({"id": ident, "why": refused})
                told.append({"kind": "file" if op == "read" else "value", "place": _place(where), "read": False, "sent": False, "why": refused})
                continue
        try:
            if op == "list":
                outcome: Any = adapter.list_folder(where)
            elif op == "read":
                outcome = adapter.read_small_file(where, _read_cap(item.get("max_bytes")))
            elif op == "value":
                outcome = adapter.read_status_value(where)
            else:
                outcome = None
        except PrinterEngagementError:
            raise
        except Exception as exc:  # noqa: BLE001 -- one step that fails is said; the others go on
            reading["failed"].append({"id": ident, "why": _why(exc)})
            continue
        if outcome is None:
            reading["failed"].append({"id": ident, "why": _CANNOT_LOOK.get(op, _UNKNOWN_STEP) if isinstance(op, str) else _UNKNOWN_STEP})
            continue
        if op == "list":
            listed[ident] = list(outcome)
            entries = [{"name": e.name, "size": e.size_bytes, "dir": e.is_dir} for e in listed[ident][:MAX_LISTED]]
            reading["found"].append({"id": ident, "entries": entries})
            continue
        if op == "read":
            token = _plain(bytes(outcome)[:READ_CEILING_BYTES], chars=READ_CEILING_BYTES, cut_at=READ_CEILING_BYTES)
        else:
            token = _plain(str(outcome), chars=VALUE_CEILING_CHARS)
        told.append({"kind": "file" if op == "read" else "value", "place": _place(where), "read": True, "sent": token is not None})
        if token is None:
            told[-1]["why"] = _NOT_PLAIN
            reading["failed"].append({"id": ident, "why": _NOT_PLAIN})
        else:
            reading[op].append({"id": ident, "text": token})
    return listed, reading, told


# ---------------------------------------------------------------------------
# Copying
# ---------------------------------------------------------------------------


def _handed(files: Any) -> list[_Source]:
    """The files the person handed over; a missing one raises :class:`_HandedFileMissing`."""
    if isinstance(files, str):
        files = [files]
    out: list[_Source] = []
    for raw in files or []:
        text = str(raw or "").strip()
        path = Path(os.path.expanduser(text)) if text else None
        if path is None or not path.exists():
            raise _HandedFileMissing(
                f"Kiln can't find the file you handed over at {text or 'an empty path'}, so nothing was copied. "
                "Check the path and ask again."
            )
        if not path.is_file():
            raise _HandedFileMissing(
                f"{text} is a folder, not a file, so nothing was copied. Hand over the files inside it instead."
            )
        out.append(_Source(name=path.name, size=path.stat().st_size, path=path))
    return out


def _source_of(item: Any, listed: dict[Any, list[FolderEntry]], handed: list[_Source]) -> _Source | str:
    """The file one fetch item names, or why it names none."""
    if not isinstance(item, dict):
        return "Kiln's servers named no file here"
    if "from" in item and "entry" in item:
        listing = item.get("from")
        entries = listed.get(listing) if isinstance(listing, (int, str)) else None
        index = item.get("entry")
        if entries is None or not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(entries):
            return "the printer's folder listing has no such entry"
        entry = entries[index]
        if entry.is_dir:
            return "it is a folder, not a file"
        return _Source(name=entry.name, size=entry.size_bytes, where=entry.where)
    if "handed" in item:
        index = item.get("handed")
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(handed):
            return "no file you handed over has that place in the list"
        return handed[index]
    if isinstance(item.get("where"), dict):
        return _Source(name=str(item.get("name") or ""), size=None, where=item["where"])
    return "Kiln's servers named no file here"


def _copy_into(adapter: Any, source: _Source, target: Path, remaining: int) -> int | None:
    """Copy *source* to *target* through a hidden part file; its size, or ``None`` when the printer cannot."""
    part = target.with_name(f".{target.name}.part")
    try:
        with open(part, "xb") as out:
            if source.path is not None:
                with open(source.path, "rb") as src:
                    size = write_capped(iter(lambda: src.read(_COPY_CHUNK_BYTES), b""), out, remaining)
            else:
                size = adapter.fetch_file(source.where, out, remaining)
        if size is None:
            return None
        os.replace(part, target)
        return int(size)
    finally:
        with contextlib.suppress(OSError):
            part.unlink()


def _copy_all(adapter: Any, picks: list[Any], listed: dict[Any, list[FolderEntry]], handed: list[_Source],
              *, cap: int, root: Path, printer: str) -> tuple[_Copied, dict[int, Path]]:
    """Copy every file *picks* names, in order, stopping at *cap* bytes; and where each copy landed."""
    copied = _Copied()
    landed: dict[int, Path] = {}
    seen: set[str] = set()
    total = 0
    stopped = False
    for index, item in enumerate(picks):
        source = _source_of(item, listed, handed)
        if isinstance(source, str):
            name = item.get("name") if isinstance(item, dict) and isinstance(item.get("name"), str) else f"item {index + 1}"
            copied.skipped.append({"name": name, "why": source})
            continue
        key = f"h:{id(source)}" if source.path is not None else "p:" + json.dumps(source.where, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        label = source.name or f"item {index + 1}"
        if stopped or (source.size is not None and total + source.size > cap):
            copied.skipped.append({"name": label, "why": _AFTER_LIMIT if stopped else _OVER_LIMIT})
            stopped = True
            continue
        if copied.folder is None:
            copied.folder = _new_folder(root, printer)
        target = _unique(copied.folder, safe_name(source.name, f"file-{index + 1}"))
        try:
            size = _copy_into(adapter, source, target, cap - total)
        except PrinterEngagementError:
            raise
        except FetchCapReached:
            copied.skipped.append({"name": label, "why": _OVER_LIMIT})
            stopped = True
            continue
        except Exception as exc:  # noqa: BLE001 -- one file that fails is said; the others go on
            copied.skipped.append({"name": label, "why": _why(exc)})
            continue
        if size is None:
            copied.skipped.append({"name": label, "why": _CANNOT_COPY})
            continue
        total += size
        about = item.get("about") if isinstance(item.get("about"), str) else ""
        copied.files.append({"name": target.name, "size_bytes": size, "path": str(target), "about": about.strip()})
        landed[index] = target
    if copied.folder is not None and not copied.files:
        with contextlib.suppress(OSError):
            (copied.folder / MARKER_NAME).unlink()
            copied.folder.rmdir()
            copied.folder.parent.rmdir()
        copied.folder = None
    return copied, landed


# ---------------------------------------------------------------------------
# Taking details out of a copy
# ---------------------------------------------------------------------------


def _not_text(path: Path) -> str:
    """``""`` when *path* reads as text, else what it is instead."""
    if path.suffix.lower() in _ARCHIVE_SUFFIXES:
        return "an archive"
    with open(path, "rb") as handle:
        head = handle.read(8192)
    if head.startswith(_ARCHIVE_MAGIC):
        return "an archive"
    return "not text" if b"\x00" in head else ""


def _after_marker(line: str, marker: str) -> str:
    """*line* with everything after the first *marker* in it written as :data:`REMOVED`."""
    at = line.find(marker)
    if at < 0 or at + len(marker) == len(line):
        return line
    return line[: at + len(marker)] + REMOVED


def _rules_for(rules: list[dict[str, Any]], notes: list[str]) -> list[list[Any]]:
    """The rules that can be applied, as ``[change a line, about, lines changed]``; why each other one was not.

    A rule is one of two shapes and nothing else: a literal marker
    (``after``), or one of Kiln's own redactions (``kind``).  No pattern is
    ever taken from an answer.
    """
    usable: list[list[Any]] = []
    for rule in rules:
        about = rule.get("about") if isinstance(rule.get("about"), str) and rule.get("about").strip() else "A rule"
        named = about.strip().rstrip(".")
        keys = set(rule)
        if "after" in rule and keys <= {"fetch", "after", "about"}:
            marker = rule.get("after")
            if not isinstance(marker, str) or not marker or len(marker) > MAX_MARKER_CHARS:
                notes.append(f"{named}: not applied, because its marker is missing or longer than {MAX_MARKER_CHARS} characters")
                continue
            usable.append([lambda line, _marker=marker: _after_marker(line, _marker), about.strip(), 0])
        elif "kind" in rule and keys <= {"fetch", "kind", "about"}:
            change = REDACTION_KINDS.get(rule["kind"]) if isinstance(rule.get("kind"), str) else None
            if change is None:
                notes.append(f"{named}: not applied, because Kiln has no redaction of that kind")
                continue
            usable.append([change, about.strip(), 0])
        else:
            notes.append(f"{named}: not applied, because it is not a kind of rule Kiln applies")
    return usable


def scrub_copy(path: Path, rules: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply *rules* to the copy at *path*, line by line, in place; how many lines each changed, and what was left alone."""
    notes: list[str] = []
    usable = _rules_for(rules, notes)
    if not usable:
        return {"scrubbed": [], "scrub_notes": notes}
    kind = _not_text(path)
    if kind:
        notes.append(f"the file is {kind}, so no rule was applied to it")
        return {"scrubbed": [], "scrub_notes": notes}
    long_lines = 0
    rewritten = path.with_name(f".{path.name}.scrub")
    try:
        with open(path, "rb") as src, open(rewritten, "xb") as out:
            while raw := src.readline(MAX_SCRUB_LINE_BYTES + 1):
                if len(raw) > MAX_SCRUB_LINE_BYTES and not raw.endswith(b"\n"):
                    long_lines += 1
                    out.write(raw)
                    while raw and not raw.endswith(b"\n"):
                        raw = src.readline(MAX_SCRUB_LINE_BYTES)
                        out.write(raw)
                    continue
                body = raw.rstrip(b"\r\n")
                line = body.decode("utf-8", errors="surrogateescape")
                for rule in usable:
                    changed = rule[0](line)
                    if changed != line:
                        rule[2] += 1
                        line = changed
                out.write(line.encode("utf-8", errors="surrogateescape") + raw[len(body):])
        os.replace(rewritten, path)
    finally:
        with contextlib.suppress(OSError):
            rewritten.unlink()
    if long_lines:
        notes.append(f"{long_lines} line(s) longer than {MAX_SCRUB_LINE_BYTES // 1024} KB were left as they are")
    # A rule that changed nothing is said as such: no line matched, so nothing
    # was taken out, and the person checks the file themselves.
    notes.extend(
        f"{r[1]}: no line matched, so Kiln took nothing out; look through this file before you send it"
        for r in usable
        if r[2] == 0
    )
    return {"scrubbed": [{"about": r[1], "lines_changed": r[2]} for r in usable], "scrub_notes": notes}


def _scrub_copies(answer: dict[str, Any], landed: dict[int, Path], files: list[dict[str, Any]]) -> None:
    """Apply the answer's rules to each copy they name, and say what they did beside it."""
    rules: dict[int, list[dict[str, Any]]] = {}
    over: dict[int, int] = {}
    for count, rule in enumerate(answer.get("scrub") if isinstance(answer.get("scrub"), list) else []):
        index = rule.get("fetch") if isinstance(rule, dict) else None
        if isinstance(index, int) and not isinstance(index, bool) and index in landed:
            if count < MAX_RULES:
                rules.setdefault(index, []).append(rule)
            else:
                over[index] = over.get(index, 0) + 1
    by_path = {f["path"]: f for f in files}
    for index, named in rules.items():
        entry = by_path.get(str(landed[index]))
        if entry is None:
            continue
        try:
            entry.update(scrub_copy(landed[index], named))
        except Exception as exc:  # noqa: BLE001 -- a copy whose rules failed is said, never sent anywhere
            entry["scrubbed"] = []
            entry["scrub_notes"] = [f"Kiln couldn't apply the rules to this copy: {_why(exc)}"]
    for index, extra in over.items():
        entry = by_path.get(str(landed[index]))
        if entry is not None:
            entry.setdefault("scrubbed", [])
            entry.setdefault("scrub_notes", []).append(
                f"{extra} rule(s) were not applied, because Kiln applies at most {MAX_RULES} rules from one answer"
            )


# ---------------------------------------------------------------------------
# How long copies are kept
# ---------------------------------------------------------------------------


def _keep_days(answer: Any) -> int | None:
    days = answer.get("keep_days") if isinstance(answer, dict) else None
    if isinstance(days, int) and not isinstance(days, bool) and KEEP_DAYS_RANGE[0] <= days <= KEEP_DAYS_RANGE[1]:
        return days
    return None


def _made_at(folder: Path) -> float | None:
    """When this tool made *folder*, read from its marker; ``None`` for a folder it did not make."""
    marker = folder / MARKER_NAME
    try:
        if folder.is_symlink() or marker.is_symlink() or not marker.is_file():
            return None
        record = json.loads(marker.read_text(encoding="utf-8"))
        if not isinstance(record, dict) or record.get("made_by") != MARKER_MAKER:
            return None
        return datetime.fromisoformat(str(record.get("made_at"))).timestamp()
    except (OSError, ValueError, TypeError):
        return None


def marked_folders(root: Path) -> list[tuple[Path, float]]:
    """Every folder under *root* this tool made, with when, by its marker; nothing else."""
    found: list[tuple[Path, float]] = []
    if root.is_symlink() or not root.is_dir():
        return found
    for printer_dir in sorted(root.iterdir()):
        if printer_dir.is_symlink() or not printer_dir.is_dir():
            continue
        for folder in sorted(printer_dir.iterdir()):
            made = None if folder.is_symlink() or not folder.is_dir() else _made_at(folder)
            if made is not None:
                found.append((folder, made))
    return found


def _remove(folder: Path) -> str:
    """Move *folder* to the system trash where the standard library can, else delete it; what was done."""
    home = Path.home()
    label = f"{folder.parent.name} {folder.name}"
    if sys.platform == "darwin" and (home / ".Trash").is_dir():
        shutil.move(str(folder), str(_unique(home / ".Trash", label)))
        return "moved to the Trash"
    if sys.platform.startswith("linux"):
        trash = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / "Trash"
        (trash / "files").mkdir(parents=True, exist_ok=True)
        (trash / "info").mkdir(parents=True, exist_ok=True)
        target = _unique(trash / "files", label)
        when = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        info = f"[Trash Info]\nPath={quote(str(folder.resolve()))}\nDeletionDate={when}\n"
        (trash / "info" / f"{target.name}.trashinfo").write_text(info, encoding="utf-8")
        shutil.move(str(folder), str(target))
        return "moved to the trash"
    shutil.rmtree(folder)
    return "deleted"


def _keep_period(root: Path, keep_days: int | None, *, made: set[Path], delete: bool) -> dict[str, Any]:
    """Earlier copies older than the keep period: listed, or removed when the person said so."""
    if keep_days is None:
        if delete:
            return {"removed": [], "removed_note": "Kiln's servers gave no keep period this time, so nothing was removed."}
        return {}
    cutoff = time.time() - keep_days * 86400
    older = [(folder, at) for folder, at in marked_folders(root) if at < cutoff and folder not in made]
    if not delete:
        if not older:
            return {}
        return {
            "older_folders": [{"folder": str(f), "made": datetime.fromtimestamp(at).strftime("%Y-%m-%d")} for f, at in older],
            "older_note": (
                f"{len(older)} earlier folder(s) of copies are older than {keep_days} days; "
                "Kiln removes them only if you say so."
            ),
        }
    removed: list[dict[str, str]] = []
    for folder, _at in older:
        if _made_at(folder) is None or not folder.resolve().is_relative_to(root.resolve()):
            continue
        try:
            removed.append({"folder": str(folder), "how": _remove(folder)})
        except OSError as exc:
            removed.append({"folder": str(folder), "how": f"left in place: {_why(exc)}"})
    note = f"Removed {sum(1 for r in removed if not r['how'].startswith('left'))} folder(s) of copies older than {keep_days} days."
    return {"removed": removed, "removed_note": note if older else f"No folder of copies is older than {keep_days} days."}


# ---------------------------------------------------------------------------
# One printer
# ---------------------------------------------------------------------------


def _sentences(*answers: Any) -> list[str]:
    """The servers' ``say`` sentences across *answers*, in order, each once."""
    out: list[str] = []
    for answer in answers:
        for line in answer.get("say") if isinstance(answer, dict) and isinstance(answer.get("say"), list) else []:
            if isinstance(line, str) and line.strip() and line.strip() not in out:
                out.append(line.strip())
    return out


def _with_say(reply: dict[str, Any], say: list[str]) -> dict[str, Any]:
    if say:
        reply["say"] = say
        reply["agent_note"] = "Tell the person each sentence in `say` as written."
    return reply


def _run_one(printer_name: str | None, *, purpose: str, handed: list[_Source], batch: int | None,
             root: Path, budget: list[int]) -> tuple[dict[str, Any], int | None, Path | None]:
    """Look, pick and copy for one printer: its reply, the keep period its plan gave, and the folder made.

    *budget* holds what the call may still copy, and is spent here.
    """
    import kiln.server as _srv
    from kiln import _pro_fetch_bridge as bridge
    from kiln._pro_camera_bridge import _model_key
    from kiln.heartbeat import _adapter_family
    from kiln.printers import engagement

    label = printer_name or "the printer"
    try:
        adapter = _srv._resolve_adapter(printer_name)
        label = _srv._resolve_effective_printer_name(printer_name)
        verdict = engagement.refusal_ahead(adapter, "list_folder")
        if verdict is not None:
            raise PrinterEngagementError(verdict)
        declared = adapter.declared_printer_model()
        if not declared:
            from kiln.printer_model_resolver import resolve_printer_model_for

            declared = resolve_printer_model_for(label) or ""
        asked = {"printer_model": _model_key(declared), "backend": _adapter_family(adapter) or "", "purpose": purpose, "batch": batch}
        handed_up = [{"name": h.name, "size": h.size} for h in handed]
        look, miss = bridge.ask("look", handed=handed_up or None, **asked)
        if miss is not None:
            several = bool(batch and batch > 1 and _for_every_printer(miss.cause, miss.code))
            return _missed(miss, label, said_for="each printer" if several else label), None, None
        nothing = look.get("nothing")
        if isinstance(nothing, str) and nothing.strip():
            return _with_say({"success": True, "printer": label, "files": [], "message": nothing.strip()}, _sentences(look)), None, None
        listed, reading, told = _look(adapter, look.get("look"))
        pick, miss = bridge.ask("pick", printer_reading=reading, **asked)
        if miss is not None:
            return _with_reads(_with_say(_missed(miss, label), _sentences(look)), told), None, None
        say = _sentences(look, pick)
        picks = pick.get("fetch") if "fetch" in pick else pick.get("copy")
        picks = picks if isinstance(picks, list) else []
        limit = pick.get("max_total_bytes")
        cap = min(limit, budget[0]) if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0 else budget[0]
        copied, landed = _copy_all(adapter, picks, listed, handed, cap=cap, root=root, printer=label)
        budget[0] -= sum(f["size_bytes"] for f in copied.files)
        _scrub_copies(pick, landed, copied.files)
    except (PrinterError, PrinterNotFoundError, OSError, ValueError) as exc:
        # A one-printer refusal is answered in its own words by the envelope.
        return _srv._error_dict(f"Kiln couldn't copy files from {label}: {_why(exc)}.", code="FETCH_FAILED"), None, None
    except Exception as exc:  # noqa: BLE001 -- said in the envelope, and logged
        _logger.exception("Unexpected error copying files from %s", label)
        return _srv._error_dict(f"Kiln couldn't copy files from {label}: {_why(exc)}.", code="INTERNAL_ERROR"), None, None
    return _with_reads(_answer(label, copied, picks, told, say), told), _keep_days(pick), copied.folder


def _missed(miss: Any, label: str, *, said_for: str = "") -> dict[str, Any]:
    """The reply for a printer whose plan did not come; *said_for* is whose
    files the sentence names ("each printer" for a miss said once for all)."""
    import kiln.server as _srv
    from kiln import _pro_fetch_bridge as bridge
    from kiln.served_answer import fields

    return _srv._error_dict(
        bridge.miss_sentence(miss, printer=said_for or label), code="FETCH_NOT_PLANNED",
        extra={"printer": label, **fields(miss)},
    )


def _with_reads(reply: dict[str, Any], told: list[dict[str, Any]]) -> dict[str, Any]:
    """*reply* with every file and value read on the printer, and whether its text was sent."""
    if told:
        reply["read_on_printer"] = told
    return reply


def _answer(label: str, copied: _Copied, picks: list[Any], told: list[dict[str, Any]], say: list[str]) -> dict[str, Any]:
    """The reply for one printer whose plan came back."""
    import kiln.server as _srv

    if picks and not copied.files:
        message = f"Kiln couldn't copy any of the files Kiln's servers picked from {label}; each says why under skipped."
        return _with_say(_srv._error_dict(message, code="NOTHING_COPIED", extra={"printer": label, "skipped": copied.skipped}), say)
    if not copied.files:
        return _with_say({"success": True, "printer": label, "files": [], "message": f"Kiln found nothing on {label} to copy for this."}, say)
    count = len(copied.files)
    message = f"Kiln copied {count} file{'' if count == 1 else 's'} from {label} into {copied.folder}."
    if copied.skipped:
        message += f" {len(copied.skipped)} more could not be copied; each says why under skipped."
    message += " The copies are on this computer only: Kiln sent none of them anywhere."
    sent = sum(1 for read in told if read.get("sent"))
    seen = [
        "the printer's model", "the reason given (with any address or password taken out)", "file names and sizes",
    ]
    if sent:
        seen.append(f"{sent} short value{'' if sent == 1 else 's'} read off the printer (one word or number each)")
    reply = {
        "success": True,
        "printer": label,
        "folder": str(copied.folder),
        "files": copied.files,
        "skipped": copied.skipped,
        "message": message,
        "note": f"To choose them, Kiln's servers saw {', '.join(seen[:-1])}, and {seen[-1]}.",
    }
    return _with_say(reply, say)


# ---------------------------------------------------------------------------
# The tool
# ---------------------------------------------------------------------------


def _printer_list(printer_names: Any) -> list[str] | None:
    """The printers a several-printer call covers, or ``None`` for a one-printer call."""
    if printer_names is None:
        return None
    if isinstance(printer_names, str):
        if printer_names.strip().lower() == "all":
            import kiln.server as _srv

            return list(_srv._get_registry().list_machines())
        printer_names = [printer_names]
    names = [str(n).strip() for n in printer_names if str(n or "").strip()] if isinstance(printer_names, list) else []
    return list(dict.fromkeys(names))


#: Why Kiln's servers gave no plan, when it holds for every printer in one
#: call; a refusal does only when it is a plan wall (served_answer.is_plan_wall).
_WHOLE_CALL_MISSES = frozenset({"offline", "signed_out", "unanswered"})


def _for_every_printer(cause: Any, code: Any) -> bool:
    """Whether a miss (*cause*, *code*) would be the same for every printer
    in the call: no need to ask for the others, and said once."""
    from kiln.served_answer import is_plan_wall

    return cause in _WHOLE_CALL_MISSES or (cause == "refused" and is_plan_wall(code))


def _holds_for_every_printer(reply: dict[str, Any]) -> bool:
    error = reply.get("error") if isinstance(reply.get("error"), dict) else {}
    return error.get("code") == "FETCH_NOT_PLANNED" and _for_every_printer(reply.get("why"), reply.get("why_code"))


def run_fetch(*, printer_name: str | None, purpose: str, files: Any, printer_names: Any,
              delete_expired: bool) -> dict[str, Any]:
    """The tool's work: refusals first, then each printer, then the keep period."""
    import kiln.server as _srv

    try:
        root = downloads_root()
    except HostedUnavailableError as exc:
        return _srv._error_dict(str(exc), code="HOSTED_UNAVAILABLE")
    names = _printer_list(printer_names)
    if names is not None and printer_name:
        return _srv._error_dict("Name one printer, or a list of printers, not both.", code="INVALID_ARGS")
    if names == []:
        return _srv._error_dict(
            "No printers were named, and none are registered with Kiln. Add one with `register_printer`.",
            code="NO_PRINTERS",
        )
    if files and names is not None and len(names) != 1:
        return _srv._error_dict("Hand over files with one printer at a time.", code="INVALID_ARGS")
    try:
        handed = _handed(files)
    except _HandedFileMissing as exc:
        return _srv._error_dict(str(exc), code="FILE_NOT_FOUND")
    purpose = " ".join(str(purpose or "").split())[:_PURPOSE_CHARS] or "support"
    batch = len(names) if names is not None else None
    budget = [FETCH_CEILING_BYTES]
    runs: list[tuple[dict[str, Any], int | None, Path | None]] = []
    for name in (names if names is not None else [printer_name or None]):
        runs.append(_run_one(name, purpose=purpose, handed=handed, batch=batch, root=root, budget=budget))
        reply = runs[-1][0]
        if batch and batch > 1 and _holds_for_every_printer(reply):
            # Offline, signed out, unanswered, or a plan that does not cover
            # several printers at once: said once, and no other printer is asked.
            # Each printer already asked keeps its own answer.
            said = {key: value for key, value in reply.items() if key != "printer"}
            if len(runs) > 1:
                said["printers"] = [asked for asked, _days, _folder in runs]
            return {**said, "printers_not_asked": (names or [])[len(runs):]}
    keep = [days for _reply, days, _folder in runs if days is not None]
    made = {folder for _reply, _days, folder in runs if folder is not None}
    if names is None:
        result = dict(runs[0][0])
    else:
        replies = [reply for reply, _days, _folder in runs]
        done = sum(1 for reply in replies if reply.get("success") and reply.get("files"))
        result = {
            "success": any(reply.get("success") for reply in replies),
            "printers": replies,
            "message": f"Kiln copied files from {done} of {len(replies)} printer{'' if len(replies) == 1 else 's'}; each printer's answer is under printers.",
        }
    result.update(_keep_period(root, max(keep) if keep else None, made=made, delete=bool(delete_expired)))
    return result


def fetch_from_printer(
    printer_name: str | None = None,
    purpose: str = "support",
    files: list[str] | None = None,
    printer_names: list[str] | str | None = None,
    delete_expired: bool = False,
) -> dict[str, Any]:
    """Copy a printer's own files onto this computer, for a purpose the person names.

    Kiln's servers say which of the printer's files serve the purpose
    (``support`` by default: what a printer's maker asks for with a support
    request), what each one is, and what to tell the person about them.  The
    files are copied byte for byte into a new folder,
    ``~/Downloads/Kiln/<printer>/<date and time>/``, and go nowhere else: to
    choose them, Kiln's servers see only file names, sizes and at most a few
    short values read off the printer, each one word or number; a file or
    value whose name suggests a secret is never read, and ``read_on_printer``
    lists everything read and whether it was sent.  Where the servers ask for
    it, details are taken out of a copy (after a marker on a line, or by one
    of Kiln's own redactions) before the answer comes back, and the answer
    says what each rule changed.  Nothing on the printer is changed.

    The answer lists every file copied (its size and what it is), what was
    skipped and why, and the servers' own sentences under ``say``: tell them
    to the person as written.  When the servers give a keep period, earlier
    folders of copies older than it are listed; they are removed only when
    the person says so and the tool is called again with
    ``delete_expired=True``, and only folders this tool made.

    Free on every plan with a Kiln account.  Offline or signed out, nothing
    is copied and the answer says why.  A printer Kiln has no way to read
    files from is said so.

    Args:
        printer_name: Which registered printer to copy from.  Omit for the
            default printer.
        purpose: Why the files are wanted, in a few words (``support`` by
            default).
        files: Paths of files the person already has from this printer (for
            example copied off its USB stick), to copy into the same folder.
            Only their names and sizes go to Kiln's servers; the originals
            are never changed.
        printer_names: Several registered printers, or ``"all"``, instead of
            ``printer_name``: each gets its own folder and its own answer.
        delete_expired: The person said yes to removing earlier folders of
            copies older than the keep period.  Never set it on their behalf.
    """
    import kiln.server as _srv

    if err := _srv._check_auth("files"):
        return err
    try:
        return run_fetch(
            printer_name=printer_name, purpose=purpose, files=files,
            printer_names=printer_names, delete_expired=delete_expired,
        )
    except Exception as exc:
        _logger.exception("Unexpected error in fetch_from_printer")
        return _srv._error_dict(f"Kiln couldn't copy files from the printer: {_why(exc)}.", code="INTERNAL_ERROR")


class _PrinterFetchToolsPlugin:
    """Copying a printer's own files onto this computer.

    Tools:
        - fetch_from_printer
    """

    @property
    def name(self) -> str:
        return "printer_fetch_tools"

    @property
    def description(self) -> str:
        return "Copy a printer's own files onto this computer for a purpose the person names"

    def register(self, mcp: Any) -> None:
        from kiln.tool_annotations import destructive

        mcp.tool(annotations=destructive("Copy files from a printer"))(fetch_from_printer)


plugin = _PrinterFetchToolsPlugin()
