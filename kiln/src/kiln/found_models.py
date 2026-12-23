"""A model file on this computer, found by what the person calls it.

Asked from the web or an AI app to print something again that is not in the
person's Kiln account, Kiln on their own computer looks for the file here,
says what it found, and, once the person picks one, sends that one file to
their own account so it can print the usual way.

Where it looks: Kiln's own folders (the model library, kept makes, saved
designs) and, when the person names one, their Downloads, Desktop or
Documents folder.  Nowhere else, and only model files.

What leaves this computer for a match: its file name, size, when it was last
changed, a picture, and a handle that means something only here and stops
working after a few minutes.  Never a folder.  The file itself leaves only
after the person has approved printing that exact file on that printer, on
their phone or in the Kiln Monitor; this computer asks their account itself
and takes nobody else's word for the answer.  A search that finds nothing answers the same way whatever the
reason, so the answer says nothing about what else is on this computer.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: The kinds of file found: the models the account takes.
MODEL_TYPES = frozenset({".stl", ".3mf", ".obj"})

#: The folders a person may name, and the folder of theirs each one is.
NAMED_FOLDERS = {"downloads": "Downloads", "desktop": "Desktop", "documents": "Documents"}

#: The most matches shown.
MOST_SHOWN = 4
#: How many folders deep a named folder is read.
DEEPEST = 3
#: The most entries read in one search.
MOST_READ = 20000
#: The shortest word that can name a file.
SHORTEST_WORD = 3
#: How long a handle works.
HANDLE_LIFE_S = 15 * 60
#: The most searches in an hour.
MOST_SEARCHES_PER_HOUR = 12
#: How long the pictures of one search may take, all together.
PICTURES_WAIT_S = 30.0
#: The largest file a picture is made of.
PICTURE_MAX_BYTES = 20 * 1024 * 1024

NOTHING_FOUND_CODE = "NOTHING_FOUND"
NAME_NEEDED_CODE = "NAME_NEEDED"
FOLDER_NOT_OFFERED_CODE = "FOLDER_NOT_OFFERED"
TOO_MANY_SEARCHES_CODE = "TOO_MANY_SEARCHES"
PICK_NOT_FOUND_CODE = "PICK_NOT_FOUND"
NOT_SENT_CODE = "MODEL_NOT_SENT"
PRINTER_NAME_NEEDED_CODE = "PRINTER_NAME_NEEDED"
APPROVAL_NEEDED_CODE = "APPROVAL_NEEDED"
APPROVAL_NOT_READ_CODE = "APPROVAL_NOT_READ"
#: How long past an ask's own life its pick keeps working.
_ASK_MARGIN_S = 120.0

_FILLER = frozenset({
    "a", "again", "an", "another", "file", "model", "my", "our", "print", "reprint", "that", "the", "this",
})

#: What a browser adds to the name of a file downloaded again.
_COPY_MARK = re.compile(r"[ _]?\(\d+\)$")

_NOTHING_FOUND = (
    "Kiln found no model file by that name in the places it may look on this computer. "
    "Add the file to the chat and it can print from there."
)


@dataclass(frozen=True)
class _Found:
    path: str
    name: str
    size: int
    changed: float


_lock = threading.Lock()
_painting = threading.Lock()
_handles: dict[str, tuple[_Found, float]] = {}
_searches: deque[float] = deque()


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"[^0-9a-z]+", (text or "").lower()) if w and w not in _FILLER]


def _matches(asked: list[str], file_name: str) -> bool:
    named = _words(Path(file_name).stem)
    return bool(asked) and all(any(n.startswith(w) for n in named) for w in asked)


def _kiln_home() -> Path:
    return Path(os.environ.get("KILN_HOME") or str(Path.home() / ".kiln"))


def _own_folders() -> list[Path]:
    """Kiln's own folders of models on this computer."""
    from kiln.served_makes import kept_dir

    return [kept_dir(), _kiln_home() / "designs"]


def _named_folder(folder: str) -> Path | None:
    """The person's folder *folder* names, or ``None`` when it is not one offered."""
    key = re.sub(r"[^a-z]", "", (folder or "").lower())
    leaf = NAMED_FOLDERS.get(key)
    return Path.home() / leaf if leaf else None


def _inside(path: str, root: Path) -> bool:
    try:
        real, top = os.path.realpath(path), os.path.realpath(root)
    except OSError:
        return False
    return real == top or real.startswith(top + os.sep)


def _walk(root: Path, deepest: int, budget: list[int], kinds: frozenset[str] = MODEL_TYPES):
    """Every file of *kinds* under *root*: no hidden folder, no link followed."""
    stack = [(str(root), 0)]
    while stack and budget[0] > 0:
        here, depth = stack.pop()
        try:
            entries = list(os.scandir(here))
        except OSError:
            continue
        for entry in entries:
            budget[0] -= 1
            if budget[0] <= 0:
                return
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < deepest:
                        stack.append((entry.path, depth + 1))
                elif entry.is_file(follow_symlinks=False) and Path(entry.name).suffix.lower() in kinds:
                    yield entry.path, entry.name
            except OSError:
                continue


def _same_name(asked: str, held: str) -> bool:
    """Whether *held* is *asked*, in any case, or a browser's numbered copy."""
    a, h = Path(asked.lower()), Path(held.lower())
    return a.suffix == h.suffix and _COPY_MARK.sub("", a.stem) == _COPY_MARK.sub("", h.stem)


def files_called(file_name: str) -> tuple[list[str], list[str]]:
    """The files called *file_name* in the person's Downloads, Desktop and
    Documents, newest first, and the folders this computer did not let Kiln
    read.  Names only: no folder inside those three is read and no file is
    opened."""
    kinds = frozenset({Path(file_name).suffix.lower()})
    budget = [MOST_READ]
    found: list[tuple[float, str]] = []
    unread: list[str] = []
    for leaf in NAMED_FOLDERS.values():
        root = Path.home() / leaf
        if not root.is_dir():
            continue
        if not _can_list(root):
            unread.append(leaf)
            continue
        for path, name in _walk(root, 0, budget, kinds):
            if _same_name(file_name, name):
                with contextlib.suppress(OSError):
                    found.append((os.stat(path).st_mtime, path))
    return [path for _, path in sorted(found, reverse=True)][:MOST_SHOWN], unread


#: The kinds of model file a reprint starts from.
REPRINT_TYPES = frozenset({".stl", ".3mf", ".step", ".stp", ".obj"})


def models_named(name: str, folders: list[str]) -> tuple[list[str], list[str], list[str]]:
    """The model files in *folders* that *name* could mean, each list newest
    first and whole: the ones called exactly *name* (with or without its
    ending, in any case, or a browser's numbered copy unless *name* carries
    such a number itself), the ones whose name only holds it, and the folders
    Kiln did not read to the end.  Names only: no folder inside *folders* is
    read and no file is opened."""

    def plain(text: str) -> str:
        return unicodedata.normalize("NFC", text).strip().lower()

    asked = Path(plain(name))
    kinds = frozenset({asked.suffix}) if asked.suffix in REPRINT_TYPES else REPRINT_TYPES
    stem = asked.stem if asked.suffix in REPRINT_TYPES else asked.name
    numbered = bool(_COPY_MARK.search(stem))
    budget = [MOST_READ]
    exact: dict[str, float] = {}
    near: dict[str, float] = {}
    unread: list[str] = []
    for folder in dict.fromkeys(os.path.realpath(f) for f in folders):
        root = Path(folder)
        if not stem or not root.is_dir():
            continue
        if budget[0] <= 0 or not _can_list(root):
            unread.append(root.name)
            continue
        for path, held in _walk(root, 0, budget, kinds):
            held_stem = Path(plain(held)).stem
            if not numbered:
                held_stem = _COPY_MARK.sub("", held_stem)
            which = exact if held_stem == stem else near if stem in held_stem else None
            if which is not None:
                with contextlib.suppress(OSError):
                    which[path] = os.stat(path).st_mtime
        if budget[0] <= 0:
            unread.append(root.name)

    def newest(found: dict[str, float]) -> list[str]:
        return sorted(found, key=lambda path: found[path], reverse=True)

    return newest(exact), newest(near), unread


def _can_list(folder: Path) -> bool:
    try:
        with os.scandir(folder):
            return True
    except OSError:
        return False


def _library() -> list[tuple[str, str]]:
    """The model library's files, each under the name it was saved with."""
    try:
        from kiln.model_cache import get_model_cache

        cache = get_model_cache()
        top = Path(cache.cache_dir)
        return [
            (e.file_path, e.file_name) for e in cache.list_all(limit=500)
            if Path(e.file_name).suffix.lower() in MODEL_TYPES and _inside(e.file_path, top)
        ]
    except Exception:  # noqa: BLE001 -- a library that cannot be read holds no match
        logger.debug("found models: the model library was not read", exc_info=True)
        return []


def _search(asked: list[str], named: Path | None) -> list[_Found]:
    budget = [MOST_READ]
    candidates: list[tuple[str, str]] = list(_library())
    for root in _own_folders():
        candidates.extend(_walk(root, DEEPEST, budget))
    if named is not None:
        candidates.extend(_walk(named, DEEPEST, budget))
    found: dict[str, _Found] = {}
    for path, name in candidates:
        if not _matches(asked, name):
            continue
        try:
            real = os.path.realpath(path)
            stat = os.stat(real)
        except OSError:
            continue
        if not os.path.isfile(real) or stat.st_size <= 0:
            continue
        found.setdefault(real, _Found(real, os.path.basename(name), stat.st_size, stat.st_mtime))
    return sorted(found.values(), key=lambda f: f.changed, reverse=True)


def _library_dir() -> Path | None:
    try:
        from kiln.model_cache import get_model_cache

        return Path(get_model_cache().cache_dir)
    except Exception:  # noqa: BLE001 -- no library, nothing of its own to allow
        return None


def _allowed_now(path: str) -> bool:
    """Whether *path* is still a model file in a place this module may look."""
    library = _library_dir()
    if library is not None and _inside(path, library):
        return True
    if Path(path).suffix.lower() not in MODEL_TYPES:
        return False
    roots = [*_own_folders(), *(Path.home() / leaf for leaf in NAMED_FOLDERS.values())]
    return any(_inside(path, root) for root in roots)


def _picture(path: str, out_dir: str) -> bytes | None:
    """A picture of the model, or ``None`` when one cannot be made here."""
    try:
        from kiln import stage_paint
        from kiln.model_visualizer import _ANGLE_ROTATIONS, _CAMERA_ANGLES

        if os.environ.get(stage_paint._OPT_OUT_ENV, "").strip() or stage_paint._deps() is None:
            return None
        iso = next(a for a in _CAMERA_ANGLES if a[0] == "isometric")
        views = stage_paint.try_paint_stage_views(
            path, [iso], {"isometric": _ANGLE_ROTATIONS["isometric"]},
            output_dir=out_dir, width=480, height=360,
        )
        png = next((str(v["path"]) for v in views or [] if v.get("path")), None)
        return Path(png).read_bytes() if png else None
    except Exception:  # noqa: BLE001 -- a match goes out without its picture rather than not at all
        logger.debug("found models: picture not made", exc_info=True)
        return None


def _pictures(found: list[_Found]) -> list[bytes | None]:
    """A picture of each match, made within :data:`PICTURES_WAIT_S` in all."""
    out: list[bytes | None] = [None] * len(found)
    # One painter at a time: a search that arrives while an earlier one is
    # still painting goes out without pictures, so searches cannot pile up
    # work on this computer.
    if not _painting.acquire(blocking=False):
        return out
    scratch = tempfile.mkdtemp(prefix="kiln-found-")
    done = threading.Event()

    def paint() -> None:
        try:
            for n, f in enumerate(found):
                if done.is_set():
                    return
                if f.size > PICTURE_MAX_BYTES:
                    continue
                sub = os.path.join(scratch, str(n))
                os.makedirs(sub, exist_ok=True)
                out[n] = _picture(f.path, sub)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
            _painting.release()

    worker = threading.Thread(target=paint, name="kiln-found-pictures", daemon=True)
    worker.start()
    worker.join(PICTURES_WAIT_S)
    done.set()
    return list(out)


PICK_NOT_FOUND = "That choice is no longer open on this computer. Ask Kiln to look for the file again, then pick one."


def _refusal(code: str, message: str) -> dict[str, Any]:
    return {"success": False, "code": code, "message": message}


def _search_allowed() -> bool:
    now = time.time()
    with _lock:
        while _searches and _searches[0] < now - 3600:
            _searches.popleft()
        if len(_searches) >= MOST_SEARCHES_PER_HOUR:
            return False
        _searches.append(now)
        return True


def find(name: str, folder: str = "") -> dict[str, Any]:
    """The model files on this computer that *name* names, newest first."""
    asked = _words(name)
    if not any(len(w) >= SHORTEST_WORD for w in asked):
        return _refusal(
            NAME_NEEDED_CODE,
            "Say what the file is called, with at least one word of three letters or more. Nothing was looked for.",
        )
    named = None
    if (folder or "").strip():
        named = _named_folder(folder)
        if named is None:
            return _refusal(
                FOLDER_NOT_OFFERED_CODE,
                "Kiln can look in Downloads, Desktop or Documents when asked, and in its own folders. "
                "Say one of those, or add the file to the chat.",
            )
    if not _search_allowed():
        return _refusal(
            TOO_MANY_SEARCHES_CODE,
            "Kiln has looked for files on this computer many times in the last hour and is pausing. "
            "Try again later, or add the file to the chat.",
        )
    found = _search(asked, named)
    if not found:
        return _refusal(NOTHING_FOUND_CODE, _NOTHING_FOUND)
    shown = found[:MOST_SHOWN]
    pictures = _pictures(shown)
    expires = time.time() + HANDLE_LIFE_S
    matches: list[dict[str, Any]] = []
    with _lock:
        for stale in [h for h, (_f, until) in _handles.items() if until < time.time()]:
            _handles.pop(stale, None)
        for n, (f, png) in enumerate(zip(shown, pictures, strict=True), 1):
            handle = secrets.token_urlsafe(18)
            _handles[handle] = (f, expires)
            match: dict[str, Any] = {
                "choice": n,
                "pick": handle,
                "name": f.name,
                "size_bytes": f.size,
                "changed_at": f.changed,
                "picture": "attached" if png else "none",
            }
            if png:
                match["picture_png"] = base64.b64encode(png).decode("ascii")
            matches.append(match)
    return {
        "success": True,
        "matches": matches,
        "more": max(0, len(found) - len(shown)),
        "pick_expires_in_s": HANDLE_LIFE_S,
    }


def _ask_for_approval(f: _Found, sha: str, printer: str) -> Any:
    """Put the print of *f* on *printer* to the person, on their account,
    with a picture of it.  The account's answer to the ask, or ``None``."""
    from kiln import bridge_client

    scratch = tempfile.mkdtemp(prefix="kiln-found-ask-")
    try:
        picture_path = None
        if f.size <= PICTURE_MAX_BYTES and _painting.acquire(blocking=False):
            try:
                png = _picture(f.path, scratch)
            finally:
                _painting.release()
            if png:
                picture_path = os.path.join(scratch, "picture.png")
                Path(picture_path).write_bytes(png)
        return bridge_client.ask_the_account(
            file_sha256=sha, file_name=f.name, printer_name=printer,
            picture_path=picture_path, shown_door="", local_path=f.path,
            card=bridge_client.AskCard(bed=bridge_client.bed_to_ask_about(printer)),
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _held(pick: str) -> _Found | None:
    """The file *pick* names, while the choice is open and the file is as it
    was when it was shown; else ``None``."""
    with _lock:
        held = _handles.get(str(pick or ""))
    if held is None or held[1] < time.time():
        return None
    try:
        stat = os.stat(held[0].path)
    except OSError:
        return None
    same = stat.st_size == held[0].size and stat.st_mtime == held[0].changed
    return held[0] if same and _allowed_now(held[0].path) else None


def keep_open(pick: str, until: float) -> None:
    """Keep the choice *pick* open until *until*, while the person is asked."""
    with _lock:
        held = _handles.get(str(pick or ""))
        if held is not None:
            _handles[str(pick)] = (held[0], max(held[1], until))


def hand_over(pick: str, printer_name: str = "") -> dict[str, Any]:
    """Send the one file *pick* names to the person's own Kiln account, once
    they have approved printing it on *printer_name*.  Until then nothing is
    sent: they are asked on their account, and the answer says so."""
    gone = _refusal(PICK_NOT_FOUND_CODE, PICK_NOT_FOUND)
    f = _held(pick)
    if f is None:
        return gone
    from kiln import bridge_client, served_makes

    if f.size > served_makes.MAX_MODEL_BYTES:
        return _refusal(
            NOT_SENT_CODE,
            f"{f.name} is over {served_makes.MAX_MODEL_BYTES // (1024 * 1024)} MB, more than Kiln's servers take.",
        )
    printer = str(printer_name or "").strip()
    if not printer:
        return _refusal(
            PRINTER_NAME_NEEDED_CODE,
            "Say which printer this is for: an approval is for one named printer. The file has not left this computer.",
        )
    sha = bridge_client._sha256_of(f.path)
    said = bridge_client.read_the_account(file_sha256=sha, printer_name=printer)
    if said is None:
        return _refusal(
            APPROVAL_NOT_READ_CODE,
            "Kiln on this computer couldn't check with your Kiln account whether you approved this print, "
            "so the file has not left this computer. Check that Kiln is signed in here, then try again.",
        )
    if not said.allowed:
        ask = _ask_for_approval(f, sha, printer)
        if ask is None or ask.refused or not ask.id:
            return _refusal(
                APPROVAL_NOT_READ_CODE,
                "Kiln on this computer couldn't ask your Kiln account for a go-ahead just now, "
                "so the file has not left this computer. Try again in a moment.",
            )
        # The pick lasts as long as the ask does.
        keep_open(pick, (ask.expires_at or time.time() + bridge_client.ASK_LIFETIME_S) + _ASK_MARGIN_S)
        answer = _refusal(
            APPROVAL_NEEDED_CODE,
            f"You have been asked to approve printing {f.name} on {printer}, on your phone or in the Kiln "
            "Monitor. The file stays on this computer until you approve.",
        )
        answer.update({
            "name": f.name,
            "printer_name": printer,
            "pending": {"id": ask.id, "expires_at": ask.expires_at, "alert_devices": ask.alert_devices},
        })
        return answer
    local = Path(f.path)
    send = local
    scratch = None
    if local.suffix.lower() not in MODEL_TYPES:
        # A library file is stored without its ending: sent under the name it was saved with.
        scratch = tempfile.mkdtemp(prefix="kiln-found-send-")
        send = Path(scratch) / f.name
        shutil.copyfile(local, send)
    missed: list[Any] = []
    try:
        token, why_not = served_makes._upload(
            "/api/view/mesh", send, {"source": "1"}, "artifact_token", on_miss=missed.append,
        )
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
    if not token:
        answer = _refusal(NOT_SENT_CODE, f"Kiln couldn't send {f.name} to your account: {why_not}")
        why = getattr(missed[-1], "cause", "") if missed else ""
        if why:
            answer["why"] = why
        return answer
    return {"success": True, "artifact_token": token, "name": f.name, "size_bytes": f.size, "printer_name": printer}


def _reset_for_tests() -> None:
    with _lock:
        _handles.clear()
        _searches.clear()


__all__ = [
    "APPROVAL_NEEDED_CODE",
    "APPROVAL_NOT_READ_CODE",
    "FOLDER_NOT_OFFERED_CODE",
    "HANDLE_LIFE_S",
    "MODEL_TYPES",
    "REPRINT_TYPES",
    "models_named",
    "MOST_SHOWN",
    "NAMED_FOLDERS",
    "NAME_NEEDED_CODE",
    "NOTHING_FOUND_CODE",
    "NOT_SENT_CODE",
    "PICK_NOT_FOUND_CODE",
    "PRINTER_NAME_NEEDED_CODE",
    "TOO_MANY_SEARCHES_CODE",
    "find",
    "hand_over",
]
