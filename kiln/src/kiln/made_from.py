"""Which file a model or print file Kiln wrote was made from.

A part is often printed from a file no save ever saw: centered on the plate,
turned, made smaller, joined with a second color.  Each of those is a new file
with new bytes, so by its bytes alone it is nobody's saved design.  This keeps
the step between them, by content hash, for every tool call: which files it
was handed, and which files it wrote.

* :func:`begin` and :func:`finish` stand either side of a tool call, where
  every tool call passes (``kiln.server._served_or_here``), and
  :func:`command` around a terminal command.
* :func:`note` records one step for code that writes a copy itself
  (:func:`kiln.print_signoff.note_copy`), and nothing inside the call of a
  tool marked read-only.
* :func:`note_built_here` records a file a tool built on its way to a slice
  and never answered with (:func:`kiln.print_lineage.record_slice`).
* :func:`handed_for` answers for a print file the call under way wrote and is
  about to print (:func:`kiln.print_lineage.resolve`).
* :func:`written_by_kiln` answers whether a Kiln call wrote a file at all; a
  call handed no file leaves a line too, with nothing it was made from.
* :func:`parents` answers for one file, and
  :func:`kiln.held_versions.traced` follows the steps back to a saved version.

Each step says whether the new file is the same part, only moved, turned or
written in another format; a pair that cannot be compared is not the same part.
It says too when the new file was written over the only one the call was
handed, which is no sign that it holds anything of it.

The steps are lines of the slice record (:mod:`kiln.print_lineage`): content
hashes and the tool's name, no path and no copy of a file, never sent
anywhere, and neither read nor written on Kiln's shared servers.  Nothing here
raises into a call.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from kiln import print_lineage
from kiln.held_versions import file_sha256, in_library, model_of

logger = logging.getLogger(__name__)

MODEL_SUFFIXES = (".stl", ".3mf", ".obj", ".step", ".stp", ".ply", ".glb", ".amf")
_FILE_SUFFIXES = (*MODEL_SUFFIXES, ".gcode")

#: Used by :func:`same_part`, in millimeters.
_SAME_WITHIN_MM = 0.01
#: The most files one call's arguments or answer are read for.
_MAX_FILES = 64


@dataclass
class _Handed:
    """The files one call was handed, by path, as they were when it began."""

    tool: str
    began: float
    files: dict[str, str] = field(default_factory=dict)

    @property
    def shas(self) -> list[str]:
        return list(dict.fromkeys(self.files.values()))


_handed: ContextVar[_Handed | None] = ContextVar("kiln_files_handed", default=None)
#: Whether the call under way is of a tool marked read-only.
_only_reads: ContextVar[bool] = ContextVar("kiln_call_only_reads", default=False)


def _files_in(value: Any) -> Iterator[str]:
    """Every existing model or print file *value* names, at any depth."""
    if isinstance(value, dict):
        for inner in value.values():
            yield from _files_in(inner)
    elif isinstance(value, (list, tuple)):
        for inner in value:
            yield from _files_in(inner)
    elif isinstance(value, os.PathLike) or (isinstance(value, str) and len(value) < 4096):
        path = os.path.expanduser(os.fspath(value))
        if isinstance(path, str) and path.lower().endswith(_FILE_SUFFIXES) and os.path.isfile(path):
            yield os.path.realpath(path)


def _hashed(value: Any, *, since: float | None = None) -> dict[str, str]:
    """The files *value* names, by path; only ones written after *since*,
    when given, and the others are not read."""
    found: dict[str, str] = {}
    for path in _files_in(value):
        if since is not None and os.stat(path).st_mtime < since:
            continue
        if path not in found:
            with contextlib.suppress(OSError):
                found[path] = file_sha256(path)
        if len(found) >= _MAX_FILES:
            break
    return found


def begin(tool: str, arguments: Any) -> _Handed | None:
    """What a call is handed, read before it may write over any of it."""
    try:
        if print_lineage._hosted():
            return None
        began = time.time()
        files = _hashed(arguments)
        return _Handed(tool=str(tool), began=began, files=files)
    except Exception:  # noqa: BLE001 -- the call runs whatever happens here
        logger.debug("files handed to %s not read", tool, exc_info=True)
        return None


def finish(handed: _Handed | None, answer: Any) -> None:
    """Record each file the call wrote and answered with as made from the
    files it was handed; a model written by a call handed none, as made from
    none."""
    if handed is None:
        return
    try:
        # A second of slack: some file systems keep whole seconds.
        for path, sha in _hashed(answer, since=handed.began - 1.0).items():
            if not handed.files and not path.lower().endswith(MODEL_SUFFIXES):
                continue
            if _wrote(handed, path, sha):
                _record(handed.files, path, sha, handed.tool, over=_over_the_only_one(handed, path))
    except Exception:  # noqa: BLE001
        logger.debug("files made by %s not recorded", handed.tool, exc_info=True)


def _wrote(handed: _Handed, path: str, sha: str | None) -> bool:
    """Whether the call *handed* belongs to wrote the file at *path*.  A file
    that was already there is only being named, not made."""
    # A second of slack: some file systems keep whole seconds.
    return sha not in handed.files.values() and os.stat(path).st_mtime >= handed.began - 1.0


def _over_the_only_one(handed: _Handed, path: str) -> bool:
    """Whether the file at *path* stands where the only file the call was
    handed stood.  A call may name a file just as the place to write, so
    nothing shows that the new one holds any of the old."""
    return list(handed.files) == [os.path.realpath(path)]


def handed_for(path: str, sha: str | None) -> list[str]:
    """The files, by content hash, the call under way was handed before it
    wrote the file at *path*; ``[]`` when it did not write it, or wrote it
    over the only one."""
    handed = _handed.get()
    if handed is None or not _wrote(handed, path, sha) or _over_the_only_one(handed, path):
        return []
    return handed.shas


@contextlib.contextmanager
def handed_to_this_call(handed: _Handed | None, *, only_reads: bool = False) -> Iterator[None]:
    """Let code inside the call see what it was handed (:func:`note_built_here`),
    and whether the tool called is marked read-only (:func:`note`)."""
    token, reads = _handed.set(handed), _only_reads.set(bool(only_reads))
    try:
        yield
    finally:
        _only_reads.reset(reads)
        _handed.reset(token)


@contextlib.contextmanager
def command(name: str, words: list[str]) -> Iterator[None]:
    """One terminal command: the files among the *words* typed that it wrote
    are made from the ones that were there before it ran."""
    handed = begin(name, words)
    with handed_to_this_call(handed):
        yield
    finish(handed, words)


def note_built_here(path: str, sha: str | None) -> None:
    """*path* is about to be sliced: when the call under way was handed other
    files and this one is none of them and not known already, it built it."""
    handed = _handed.get()
    if handed is None or not handed.files or not sha or sha in handed.files.values() or parents(sha) is not None:
        return
    try:
        _record(handed.files, path, sha, handed.tool)
    except Exception:  # noqa: BLE001
        logger.debug("built file not recorded", exc_info=True)


def note(part_path: str, copy_path: str, *, how: str, same: bool) -> None:
    """Record that Kiln just made *copy_path* from *part_path*, by code that
    knows whether it is the same part.  Nothing is recorded inside the call
    of a tool marked read-only: its copies are known to that call alone
    (:func:`kiln.print_signoff.note_copy`).  Never raises."""
    try:
        if print_lineage._hosted() or _only_reads.get():
            return
        part, copy = file_sha256(part_path), file_sha256(copy_path)
        if part != copy:
            _write({"sha": copy, "from": [part], "tool": how, "same": bool(same), "at": time.time()})
    except Exception:  # noqa: BLE001 -- bookkeeping never blocks a copy
        logger.debug("copy not recorded", exc_info=True)


def parents(sha: str | None) -> dict[str, Any] | None:
    """``{"from": [sha, ...], "same": bool, "tool": str}`` for the newest
    record of how a file with these bytes was made; ``None`` without one."""
    if not sha or print_lineage._hosted():
        return None
    try:
        with print_lineage._lock:
            data = print_lineage._load()
        for line in reversed(data["made"]):
            if line.get("sha") == sha:
                return {
                    "from": [s for s in line.get("from") or [] if isinstance(s, str)],
                    "same": line.get("same") is True, "tool": str(line.get("tool") or ""),
                }
    except Exception:  # noqa: BLE001 -- an unreadable record names nothing
        logger.debug("made-from record not read", exc_info=True)
    return None


def written_by_kiln(path: str, sha: str) -> bool | None:
    """Whether a Kiln call wrote the file at *path*, whose bytes are *sha*:
    ``True`` when it has a line, or the call under way wrote it; ``False``
    when it has none and was written since the record became whole
    (:data:`kiln.print_lineage.MADE_SINCE_KEY`); ``None`` when the record
    cannot say.  Never raises."""
    if print_lineage._hosted():
        return None
    try:
        written = os.stat(path).st_mtime
        with print_lineage._lock:
            data = print_lineage._load()
        if any(line.get("sha") == sha for line in data["made"]):
            return True
        handed = _handed.get()
        if handed is not None and _wrote(handed, path, sha):
            return True
        since = data.get(print_lineage.MADE_SINCE_KEY)
        return False if since is not None and written > since else None
    except Exception:  # noqa: BLE001 -- an unreadable record cannot say
        logger.debug("made-from record not read", exc_info=True)
        return None


def _write(line: dict[str, Any]) -> None:
    with print_lineage._lock:
        data = print_lineage._load()
        known = next((m for m in reversed(data["made"]) if m.get("sha") == line["sha"]), None)
        if known is not None and not line["from"]:
            return  # what is known of it says more
        if known is not None and known.get("from") == line["from"] and known.get("same") is True:
            return
        data["made"].append(line)
        print_lineage._save(data)


def _record(files: dict[str, str], path: str, sha: str, tool: str, *, over: bool = False) -> None:
    made_from = list(dict.fromkeys(files.values()))
    line = {"sha": sha, "from": made_from, "tool": tool, "same": None, "at": time.time()}
    _write({**line, "over": True} if over else line)
    if len(made_from) != 1 or not path.lower().endswith(MODEL_SUFFIXES):
        return
    source = next(iter(files))
    worker = threading.Thread(
        target=_compare, args=(source, made_from[0], path, sha), name="kiln-made-from", daemon=False,
    )
    print_lineage._workers.append(worker)
    worker.start()


def _compare(source: str, source_sha: str, path: str, sha: str) -> None:
    """Write whether *path* is *source*, only moved, onto its line."""
    try:
        if file_sha256(source) != source_sha:
            # Written over by the call itself: a saved version still has it.
            kept = next((m for h in in_library([source_sha]) if (m := model_of(h)) is not None), None)
            if kept is None:
                return
            source = str(kept)
        # Either file written again since is a different comparison.
        if not same_part(source, path) or file_sha256(source) != source_sha or file_sha256(path) != sha:
            return
        with print_lineage._lock:
            data = print_lineage._load()
            for line in reversed(data["made"]):
                if line.get("sha") == sha and line.get("from") == [source_sha]:
                    line["same"] = True
                    print_lineage._save(data)
                    return
    except Exception:  # noqa: BLE001 -- not compared is not the same part
        logger.debug("shapes not compared", exc_info=True)


def same_part(a: str, b: str) -> bool:
    """Whether *b* is *a* only moved or turned, and nothing else."""
    import numpy as np

    from kiln.mesh_frame import load_mesh

    one, two = (np.asarray(load_mesh(p, force="mesh").triangles, dtype=float).reshape(-1, 3) for p in (a, b))
    if one.shape != two.shape or not len(one):
        return False
    from_one, from_two = one - one.mean(axis=0), two - two.mean(axis=0)
    u, _s, vt = np.linalg.svd(from_one.T @ from_two)
    # A mirror image is not the same part.
    flip = np.diag([1.0, 1.0, np.sign(np.linalg.det(u @ vt)) or 1.0])
    return bool(np.abs(from_one @ (u @ flip @ vt) - from_two).max() <= _SAME_WITHIN_MM)
