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
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from kiln import plain_words as _plain_words
from kiln.errors import HostedUnavailableError
from kiln.printers.base import FetchCapReached, FolderEntry, PrinterEngagementError, PrinterError, write_capped
from kiln.registry import PrinterNotFoundError

_logger = logging.getLogger(__name__)

#: The most of one file a reading sends to Kiln's servers.
READ_CEILING_BYTES = 4096
#: The most one call copies, across every printer it covers, whatever an answer allows.
FETCH_CEILING_BYTES = 2 * 1024**3
#: The most entries of one listing sent to Kiln's servers.
MAX_LISTED = 2000
#: A rule whose pattern is longer than this is not applied.
MAX_PATTERN_CHARS = 500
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


def _look_step(adapter: Any, op: Any, where: Any, max_bytes: Any) -> Any:
    """One step of a look on the printer; ``None`` when the printer has no way to do it."""
    if op == "list":
        return adapter.list_folder(where)
    if op == "read":
        data = adapter.read_small_file(where, _read_cap(max_bytes))
        return None if data is None else bytes(data[:READ_CEILING_BYTES]).decode("utf-8", errors="replace")
    if op == "value":
        text = adapter.read_status_value(where)
        return None if text is None else str(text)[:READ_CEILING_BYTES]
    return None


def _look(adapter: Any, items: Any) -> tuple[dict[Any, list[FolderEntry]], dict[str, list[dict[str, Any]]]]:
    """Carry out a look: each listing, by its id, and the reading for Kiln's servers."""
    listed: dict[Any, list[FolderEntry]] = {}
    reading: dict[str, list[dict[str, Any]]] = {"found": [], "read": [], "value": [], "failed": []}
    for item in items if isinstance(items, list) else []:
        ident = item.get("id") if isinstance(item, dict) else None
        if not isinstance(ident, (int, str)) or isinstance(ident, bool):
            continue
        op = item.get("op")
        try:
            outcome = _look_step(adapter, op, item.get("where"), item.get("max_bytes"))
        except PrinterEngagementError:
            raise
        except Exception as exc:  # noqa: BLE001 -- one step that fails is said; the others go on
            reading["failed"].append({"id": ident, "why": _why(exc)})
            continue
        if outcome is None:
            reading["failed"].append({"id": ident, "why": _CANNOT_LOOK.get(op, _UNKNOWN_STEP) if isinstance(op, str) else _UNKNOWN_STEP})
        elif op == "list":
            listed[ident] = list(outcome)
            entries = [{"name": e.name, "size": e.size_bytes, "dir": e.is_dir} for e in listed[ident][:MAX_LISTED]]
            reading["found"].append({"id": ident, "entries": entries})
        else:
            reading["read" if op == "read" else "value"].append({"id": ident, "text": outcome})
    return listed, reading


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


def _rules_for(rules: list[dict[str, Any]], notes: list[str]) -> list[list[Any]]:
    """The rules that can be applied, as ``[pattern, text, about, lines changed]``; why each other one was not."""
    usable: list[list[Any]] = []
    for rule in rules:
        about = rule.get("about") if isinstance(rule.get("about"), str) and rule.get("about").strip() else "A rule"
        named = about.strip().rstrip(".")
        pattern = rule.get("pattern")
        if not isinstance(pattern, str) or not pattern or len(pattern) > MAX_PATTERN_CHARS:
            notes.append(f"{named}: not applied, because its pattern is missing or longer than {MAX_PATTERN_CHARS} characters")
            continue
        try:
            compiled = re.compile(pattern)
        except re.error:
            notes.append(f"{named}: not applied, because its pattern could not be read")
            continue
        text = rule.get("replace") if isinstance(rule.get("replace"), str) else ""
        usable.append([compiled, text, about.strip(), 0])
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
                    changed = rule[0].sub(lambda _m, _text=rule[1]: _text, line)
                    if changed != line:
                        rule[3] += 1
                        line = changed
                out.write(line.encode("utf-8", errors="surrogateescape") + raw[len(body):])
        os.replace(rewritten, path)
    finally:
        with contextlib.suppress(OSError):
            rewritten.unlink()
    if long_lines:
        notes.append(f"{long_lines} line(s) longer than {MAX_SCRUB_LINE_BYTES // 1024} KB were left as they are")
    return {"scrubbed": [{"about": r[2], "lines_changed": r[3]} for r in usable], "scrub_notes": notes}


def _scrub_copies(answer: dict[str, Any], landed: dict[int, Path], files: list[dict[str, Any]]) -> None:
    """Apply the answer's rules to each copy they name, and say what they did beside it."""
    rules: dict[int, list[dict[str, Any]]] = {}
    for rule in answer.get("scrub") if isinstance(answer.get("scrub"), list) else []:
        index = rule.get("fetch") if isinstance(rule, dict) else None
        if isinstance(index, int) and not isinstance(index, bool) and index in landed:
            rules.setdefault(index, []).append(rule)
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
            return _missed(miss, label), None, None
        nothing = look.get("nothing")
        if isinstance(nothing, str) and nothing.strip():
            return _with_say({"success": True, "printer": label, "files": [], "message": nothing.strip()}, _sentences(look)), None, None
        listed, reading = _look(adapter, look.get("look"))
        pick, miss = bridge.ask("pick", printer_reading=reading, **asked)
        if miss is not None:
            return _with_say(_missed(miss, label), _sentences(look)), None, None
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
    return _answer(label, copied, picks, reading, say), _keep_days(pick), copied.folder


def _missed(miss: Any, label: str) -> dict[str, Any]:
    import kiln.server as _srv
    from kiln import _pro_fetch_bridge as bridge
    from kiln.served_answer import fields

    return _srv._error_dict(bridge.miss_sentence(miss, printer=label), code="FETCH_NOT_PLANNED", extra={"printer": label, **fields(miss)})


def _answer(label: str, copied: _Copied, picks: list[Any], reading: dict[str, list[Any]], say: list[str]) -> dict[str, Any]:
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
    readings = len(reading.get("read", [])) + len(reading.get("value", []))
    seen = f", and {readings} short piece{'' if readings == 1 else 's'} of text read off the printer" if readings else ""
    reply = {
        "success": True,
        "printer": label,
        "folder": str(copied.folder),
        "files": copied.files,
        "skipped": copied.skipped,
        "message": message,
        "note": f"To choose them, Kiln's servers saw only file names and sizes{seen}.",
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
    runs = [
        _run_one(name, purpose=purpose, handed=handed, batch=batch, root=root, budget=budget)
        for name in (names if names is not None else [printer_name or None])
    ]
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
    choose them, Kiln's servers see only file names, sizes and a few short
    pieces of text read off the printer, never a file.  Where the servers ask
    for it, details are taken out of a copy before the answer comes back, and
    the answer says what each rule changed.  Nothing on the printer is changed.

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
