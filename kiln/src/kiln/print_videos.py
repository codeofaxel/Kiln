"""A video of each print on a printer the person said yes for, made on this computer.

As a print Kiln started begins, this module asks Kiln's servers once
(:mod:`kiln._pro_print_video_bridge`) whether to show the person a question and
whether to take pictures of the print; takes them on the schedule the reply
gives; and when the print ends starts the video maker
(:mod:`kiln.print_video_maker`) in a program of its own.  Every decision, and
every sentence but :data:`RECORDS_TOO`, comes from Kiln's servers: this module
sends readings, keeps what a reply says to keep and carries out what it says to
do.

Contract
--------
* Nothing happens, and nothing is written, on Kiln's shared server:
  :func:`work_root` and :func:`videos_root` refuse there.  Nothing happens
  under a test run or a sandbox unless a test asks for it, or with
  ``KILN_PRINT_VIDEOS=0`` on this computer.
* A print the person asked not to keep, a print whose record may not leave
  this computer, and a printer with no identity Kiln can keep are never asked
  about and never filmed.
* A capture reads the printer only while Kiln is working with that printer
  (or the person's plan runs several printers at once), through the same check
  every door to a printer passes, and never inside Kiln's own exempt reads; it
  never claims a printer.  It stops at a refusal, at the print's end, after
  :data:`MAX_CAPTURE_S`, and takes no more pictures once the disk's free space
  is below the served floor.
* Pictures live only in this computer's working folder (:func:`work_root`),
  one folder per print, each picture written whole before it is named.  The
  names of designs and files are read here and never sent.
* What a reply says to keep for one printer (the answer Kiln's servers last
  gave, the once-only lines already said, what to do when the servers cannot
  be reached, how to take pictures) is kept in ``print_videos.json`` beside
  Kiln's other records, readable by the person alone.  A served question or
  sentence is put on the person's next reply through
  :func:`kiln.bench.keep_for_next_reply`.
* Never raises into a print or a status read.
"""

from __future__ import annotations

import atexit
import contextlib
import glob
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from kiln.ending_watch import MAX_WATCH_S, STATE_POLL_S
from kiln.errors import HostedUnavailableError

logger = logging.getLogger(__name__)

#: ``KILN_PRINT_VIDEOS=0`` turns print videos off on this computer.
SWITCH_ENV = "KILN_PRINT_VIDEOS"
#: A test that wants the hooks to act sets this to ``1``.
TEST_OPT_IN_ENV = "KILN_PRINT_VIDEOS_IN_TESTS"
#: The longest one capture runs.
MAX_CAPTURE_S = MAX_WATCH_S
#: The file each picture folder keeps its record in, and the store of what
#: the servers said to keep.
RECORD_NAME = "capture.json"
#: A file in a picture folder that says its pictures are not wanted: the
#: capture filling the folder stops and the folder is deleted.
DISCARD_NAME = "discard"
#: The longest an answer waits for a capture of this program to stop.
DISCARD_WAIT_S = 20.0
STORE_NAME = "print_videos.json"
#: A picture's file name: its index, then the kind of image it is.
PICTURE_NAME = re.compile(r"\d{5,9}\.(?:jpg|png)")
#: Kiln's own files in a picture folder, besides the pictures.
OWN_FILES = frozenset({RECORD_NAME, "maker.log", "maker.pid"})
#: The folder inside a picture folder the part's own picture is drawn in.
PART_VIEW = "part_view"
#: The word Kiln adds to the name of a copy it moved, turned or repaired.
_KILNS_COPY = re.compile(r"_(?:bedcentered|oriented|repaired)$")
#: How a print's ending is sent, from the printer's own word for it.
_ENDINGS = {"completed": "finished", "success": "finished", "failed": "failed", "cancelled": "canceled"}  # spelling-ok: the printer's and the record's own words
#: Said once per printer when a yes also has the printer record its own video
#: and no question this person answered here said so.
RECORDS_TOO = (
    "Heads up: with print videos on, your printer also saves its own timelapse when it has space. "
    "You'll find it in the printer's app. "
    "To stop both, say you don't want print videos on this printer."
)
#: The word kept with a printer's said lines once that has been said.
_RECORDS_TOO_SAID = "own_recording"
#: Why a capture stopped, when that says its print is over.
_PRINT_OVER = ("ended", "too_long", "another_print")
#: What a reply carries to the next reply, by key; one of each kind is kept per printer.
NEXT_REPLY = ("start", "capture", "end")

_captures: dict[str, Capture] = {}
_captures_lock = threading.Lock()
_store_lock = threading.Lock()
_wait_registered = False

__all__ = [
    "MAX_CAPTURE_S",
    "RECORD_NAME",
    "STORE_NAME",
    "SWITCH_ENV",
    "Capture",
    "after_answer",
    "camera_word",
    "print_ended",
    "print_started",
    "read_record",
    "spawn_maker",
    "take_over",
    "videos_root",
    "work_root",
]


# ---------------------------------------------------------------------------
# Where things live, and whether this process acts at all
# ---------------------------------------------------------------------------


def _hosted() -> bool:
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- a posture that cannot be read acts as the shared server
        return True


def _enabled() -> bool:
    """Whether this process acts on a print: never on Kiln's shared server,
    never with the switch at ``0``, and quiet under a test run or a sandbox
    unless a test opts in."""
    if os.environ.get(SWITCH_ENV, "").strip().lower() in {"0", "off", "false", "no"}:
        return False
    if _hosted():
        return False
    if os.environ.get(TEST_OPT_IN_ENV, "").strip() == "1":
        return True
    try:
        from kiln.dev_home_guard import SANDBOX_ENV, _pytest_running

        return not (_pytest_running() or os.environ.get(SANDBOX_ENV, "").strip())
    except Exception:  # noqa: BLE001
        return False


def _refuse_on_the_shared_server() -> None:
    if _hosted():
        raise HostedUnavailableError(
            "Print videos are made on the computer next to the printer, from its camera, and are kept "
            "there. Kiln's shared server keeps no pictures or videos for anyone."
        )


def work_root() -> Path:
    """The working folder a print's pictures are kept in until its video is made."""
    _refuse_on_the_shared_server()
    from kiln.startup_failure import kiln_home

    return kiln_home() / "timelapses" / "print_videos"


#: The served start of every save folder, and what stands in for it when the
#: home folder's ``Kiln`` is a copy of Kiln's own source code.
SERVED_ROOT = ("Kiln", "Print videos")
BESIDE_SOURCE = "Kiln print videos"


def videos_root() -> Path:
    """The folder every print video is saved under: home, ``Kiln``, ``Print
    videos``.  Where ``Kiln`` in the home folder is a git checkout (the source
    code, cloned there), a video would land among its files, so the folder is
    ``Kiln print videos`` beside it."""
    _refuse_on_the_shared_server()
    home = Path(os.path.expanduser("~"))
    if (home / SERVED_ROOT[0] / ".git").exists():
        return home / BESIDE_SOURCE
    return home.joinpath(*SERVED_ROOT)


def save_folder(parts: list[str]) -> Path:
    """The folder a plan names, its *parts* under the home folder, with the
    served start read as :func:`videos_root`."""
    if tuple(parts[: len(SERVED_ROOT)]) == SERVED_ROOT:
        return videos_root().joinpath(*parts[len(SERVED_ROOT):])
    return Path(os.path.expanduser("~")).joinpath(*parts)


def _store_path() -> Path:
    from kiln.startup_failure import kiln_home

    return kiln_home() / STORE_NAME


def _write_json(path: Path, data: Any, *, private: bool = False) -> None:
    """Write *data* whole: a file beside it, then a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    if private:
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@contextlib.contextmanager
def _store():
    """The store of what the servers said to keep, read and written whole
    under one lock shared by every Kiln process on this computer."""
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    from kiln.file_lock import exclusive_file_lock

    with _store_lock, open(path.with_name(path.name + ".lock"), "a+b") as fh, exclusive_file_lock(fh, timeout=10.0):
        data = _read_json(path)
        before = json.dumps(data, sort_keys=True)
        yield data
        if json.dumps(data, sort_keys=True) != before:
            _write_json(path, data, private=True)


def printer_kept(unit: str) -> dict[str, Any]:
    """What the servers said to keep for the printer *unit*, as a copy.

    Read without the store's lock: the file is always written whole, and a
    printer's start reads this, so it never waits on another Kiln program."""
    try:
        kept = (_read_json(_store_path()).get("printers") or {}).get(unit)
        return dict(kept) if isinstance(kept, dict) else {}
    except Exception:  # noqa: BLE001 -- nothing readable is nothing kept
        logger.debug("print videos: store unreadable", exc_info=True)
        return {}


def _keep_for_printer(unit: str, **values: Any) -> None:
    try:
        with _store() as data:
            printers = data.setdefault("printers", {})
            kept = printers.setdefault(unit, {})
            for key, value in values.items():
                if key == "said":
                    said = set(kept.get("said") or []) | set(value)
                    kept["said"] = sorted(said)
                elif value is not None:
                    kept[key] = value
            kept["at"] = time.time()
    except Exception:  # noqa: BLE001 -- not kept costs one repeated line later
        logger.debug("print videos: store not written", exc_info=True)


def keep_for_next_reply(unit: str, kind: str, block: dict[str, Any]) -> None:
    """Put a served *block* on the person's next reply, one per printer and kind."""
    if kind not in NEXT_REPLY:
        return
    try:
        from kiln import bench

        bench.keep_for_next_reply(f"{unit}:print_video:{kind}", block)
    except Exception:  # noqa: BLE001
        logger.debug("print videos: block not kept for the next reply", exc_info=True)


def read_record(folder: Path) -> dict[str, Any]:
    """A picture folder's record, or ``{}``."""
    return _read_json(Path(folder) / RECORD_NAME)


def write_record(folder: Path, record: dict[str, Any]) -> None:
    _write_json(Path(folder) / RECORD_NAME, record, private=True)


# ---------------------------------------------------------------------------
# Readings
# ---------------------------------------------------------------------------


def camera_word(adapter: Any) -> str:
    """Which camera Kiln can get pictures from for this printer right now:
    ``own`` (a camera the person set up for Kiln) or ``built_in`` (the
    printer's own) when it answers; ``unreachable`` when the catalog word this
    computer keeps for the model says it ships with a camera and none
    answers; else ``none``."""
    from kiln import plate_state

    source = plate_state.camera_of(adapter)
    if source is not None:
        try:
            answered = adapter.camera_handshake().answered
        except Exception:  # noqa: BLE001 -- a camera that cannot be asked does not answer
            answered = None
        if answered is True:
            return "own" if source == "user_supplied" else "built_in"
    try:
        from kiln._pro_camera_bridge import kept_word
        from kiln.camera_words import FITTED

        if kept_word(adapter.camera_catalog_model()) == FITTED:
            return "unreachable"
    except Exception:  # noqa: BLE001 -- a model nobody can name has no camera on record
        logger.debug("print videos: camera on record unread", exc_info=True)
    return "none"


def _camera_needs_helper(adapter: Any) -> bool:
    try:
        return bool(adapter.camera_needs_addon())
    except Exception:  # noqa: BLE001
        return False


def helper_word() -> str:
    """``ready`` when this computer has a program that can write the video, else ``missing``."""
    from kiln import print_video_maker

    return "ready" if print_video_maker.encoder() is not None else "missing"


def _helper_added() -> bool:
    """Add a missing helper for a person who said yes to videos; whether that brought it."""
    from kiln import camera_addon

    return helper_word() == "missing" and camera_addon.add_and_wait() and helper_word() == "ready"


def _stem(file_name: str) -> str:
    """The printed file's name as the person knows it: without its kind, and
    without the word Kiln adds to a copy it moved, turned or repaired."""
    name = os.path.basename(str(file_name or "")).strip()
    for _ in range(2):
        root, ext = os.path.splitext(name)
        if ext.lower() not in (".3mf", ".gcode", ".bgcode", ".gco", ".g", ".stl"):
            break
        name = root
    while (shorter := _KILNS_COPY.sub("", name)) and shorter != name:
        name = shorter
    return name or "Print"


def spool_color(adapter: Any) -> str | None:
    """The color of the spool feeding the nozzle, ``#RRGGBB``, on a printer
    that reports its spools and which one feeds; ``None`` on any other."""
    reader = getattr(adapter, "get_ams_status", None)
    if not callable(reader):
        return None
    try:
        from kiln.ams_routing import loaded_trays

        report = reader()
        feeding = report.get("feeding") or {}
        for tray in loaded_trays(report):
            if (tray.unit, tray.slot) == (feeding.get("unit"), feeding.get("slot")) and tray.hex6:
                return f"#{tray.hex6}"
    except Exception:  # noqa: BLE001 -- a color that cannot be read is no color
        logger.debug("print videos: spool color unread", exc_info=True)
    return None


def _names(printer_name: str, file_name: str) -> dict[str, Any]:
    """The design printed (its id, version and name) when the print's record
    names one, read on this computer; else the printed file's name.  A
    design's id is often its name, so it stays here: ``send_design_id`` is
    never set."""
    out: dict[str, Any] = {
        "design_id": None, "version_id": None, "version": None, "design": _stem(file_name), "row_id": None,
        "send_design_id": False,
    }
    try:
        from kiln.persistence import get_db

        row = get_db().latest_outcome_row(printer_name)
    except Exception:  # noqa: BLE001 -- a record that cannot be read names nothing
        row = None
    if not isinstance(row, dict) or row.get("outcome") != "pending" or row.get("file_name") != file_name:
        return out
    out["row_id"] = row.get("id")
    design_id, version_id = row.get("design_id"), row.get("version_id")
    if isinstance(design_id, str) and design_id.strip():
        out["design_id"] = design_id.strip()
        out["design"] = design_id.strip()
    if isinstance(version_id, str) and version_id.strip():
        out["version_id"] = version_id.strip()
    recipe = _recipe(out["design_id"], out["version_id"])
    name, number = recipe.get("name"), recipe.get("version")
    if isinstance(name, str) and name.strip():
        out["design"] = name.strip()
    if out["version_id"] and isinstance(number, int) and not isinstance(number, bool) and number > 0:
        out["version"] = number
    return out


def _recipe(design_id: str | None, version_id: str | None) -> dict[str, Any]:
    """The kept recipe of exactly the version printed; when it is not kept
    here, only the design's name, never another version's number."""
    try:
        from kiln.print_video_version import design_name, kept_recipe

        recipe = kept_recipe(design_id, version_id)
        if recipe:
            return recipe
        name = design_name(design_id)
        return {"name": name} if name else {}
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- a design that cannot be read is named by its file
        logger.debug("print videos: design name unread", exc_info=True)
    return {}


def _ending_of(job: Any) -> str | None:
    ended = getattr(getattr(job, "ended_as", None), "value", None)
    return _ENDINGS.get(str(ended or "").lower())


def ending_on_record(row_id: Any) -> str | None:
    """How the print the record *row_id* is about ended, once it is settled."""
    if not isinstance(row_id, int) or isinstance(row_id, bool):
        return None
    try:
        from kiln.persistence import get_db

        row = get_db().print_outcome_row(row_id)
    except Exception:  # noqa: BLE001
        return None
    return _ENDINGS.get(str((row or {}).get("outcome") or "").lower())


# ---------------------------------------------------------------------------
# A print starting
# ---------------------------------------------------------------------------


def print_started(adapter: Any, file_name: str) -> None:
    """The print-started hook: returns at once; the work runs on its own thread."""
    try:
        if not _enabled():
            return
        threading.Thread(
            target=_begin_quietly, args=(adapter, file_name), name="kiln-print-video", daemon=True,
        ).start()
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- a video never touches the print
        logger.debug("print videos: start not noticed", exc_info=True)


def _begin_quietly(adapter: Any, file_name: str) -> None:
    try:
        _begin(adapter, file_name)
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001
        logger.debug("print videos: nothing done for this print", exc_info=True)
    try:
        _sweep(adapter)
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001
        logger.debug("print videos: earlier pictures not swept", exc_info=True)


def _begin(adapter: Any, file_name: str) -> dict[str, Any]:
    """Ask about this print and start filming it when the reply says so.
    Returns what was done, for a reader that wants to know."""
    from kiln import _pro_print_video_bridge as bridge
    from kiln import bench, print_keeping
    from kiln.printers.base import outcome_printer_name

    name = outcome_printer_name(adapter)
    if not print_keeping.keeps(name, file_name):
        return {"done": "not_kept"}
    if not print_keeping.may_leave(printer_name=name, file_name=file_name):
        return {"done": "stays_here"}
    unit = bench.unit_of(adapter)
    if not unit:
        return {"done": "no_identity"}
    names = _names(name, file_name)
    if names["row_id"] is not None:
        _keep_for_printer(unit, asked_row=names["row_id"])
    camera = camera_word(adapter)
    if camera == "none":
        return {"done": "no_camera"}
    kept = printer_kept(unit)
    try:
        model = str(adapter.declared_printer_model() or "")
    except Exception:  # noqa: BLE001
        model = ""
    cached = kept.get("answer") if kept.get("answer") in bridge.ANSWERS else ""

    def ask() -> dict[str, Any] | None:
        return bridge.ask(
            printer_unit=unit, camera=camera, printer_model=model, helper=helper_word(),
            camera_needs_helper=_camera_needs_helper(adapter), said=list(kept.get("said") or []),
            cached_answer=cached, own_recording=_can_record_too(adapter),
        )[0]

    reply = ask()
    if reply is not None and reply.get("answer") == "yes" and not reply["record"] and _helper_added():
        reply = ask()
    if reply is None:
        missed = bridge.kept_if_missed(kept.get("if_missed")) or {}
        capture = bridge.kept_capture(kept.get("capture"))
        if missed.get("record") is True and capture is not None and camera in bridge.FILMING:
            _say(unit, name, missed.get("at_start"), adapter)
            return _film(adapter, name, file_name, unit, camera, model, capture, names)
        return {"done": "no_answer"}
    _keep_for_printer(
        unit, answer=reply.get("answer"), if_missed=reply.get("if_missed"), capture=reply.get("capture"),
        own_recording=reply.get("own_recording"), said=[reply["keep"]] if reply.get("keep") else [],
        question_named_recording=bool(reply.get("question")) and reply.get("own_recording") is True,
    )
    _set_waiting(unit, None if reply["record"]
                 else {"printer_name": name, "file_name": file_name, "row_id": names["row_id"]})
    if reply.get("question"):
        question = dict(reply["question"])
        question["where"] = question["where"].replace("{folder}", str(videos_root()))
        keep_for_next_reply(unit, "start", {"print_video": "question", "printer_name": name, **question})
    else:
        _say(unit, name, reply.get("say"), adapter, **{k: reply[k] for k in ("say_rule", "then") if reply.get(k)})
    if reply["record"]:
        return _film(adapter, name, file_name, unit, camera, model, reply["capture"], names)
    return {"done": "asked" if reply.get("question") else "not_filmed"}


def _say(unit: str, name: str, served: Any, adapter: Any, **beside: Any) -> None:
    """Put a start's words on the person's next reply: the *served* line when
    there is one, then :data:`RECORDS_TOO` when it is owed."""
    owed = printer_records_too(adapter) and _RECORDS_TOO_SAID not in (printer_kept(unit).get("said") or [])
    lines = [line for line in (served, RECORDS_TOO if owed else None) if line]
    if not lines:
        return
    keep_for_next_reply(unit, "start", {"print_video": "said", "printer_name": name, "say": " ".join(lines), **beside})
    if owed:
        _keep_for_printer(unit, said=[_RECORDS_TOO_SAID])


def _film(
    adapter: Any, name: str, file_name: str, unit: str, camera: str, model: str, capture: dict[str, Any],
    names: dict[str, Any], *, first_job: Any = None, shot_name: str | None = None,
) -> dict[str, Any]:
    """Open a picture folder for this print and start its capture.  Given
    *first_job*, the first picture is taken before the capture starts and a
    copy is kept in the videos folder under *shot_name*; the copy's place is
    returned as ``shot`` and kept in the folder's record."""
    with _captures_lock:
        running = _captures.get(name)
        if running is not None and running.alive():
            running.finish()
    folder = work_root() / secrets.token_hex(8)
    folder.mkdir(parents=True, exist_ok=False)
    record = {
        "schema": 1, "state": "capturing", "printer_name": name, "unit": unit, "camera": camera,
        "printer_model": model, "file_name": file_name, "started_at": time.time(), "taker_pid": os.getpid(),
        "capture": capture, "stride": 1, "interval_s": float(capture["every_seconds_without_layers"]),
        "next_index": 1, "pictures": [], **names,
    }
    write_record(folder, record)
    capture_run = Capture(adapter, folder, record)
    done: dict[str, Any] = {"done": "filming", "folder": str(folder)}
    if first_job is not None:
        try:
            if capture_run.take(first_job) and shot_name:
                shot = _keep_first_shot(str(folder / record["pictures"][-1]["file"]), shot_name)
                if shot is not None:
                    done["shot"] = record["first_shot"] = str(shot)
                    write_record(folder, record)
        except HostedUnavailableError:
            raise
        except Exception:  # noqa: BLE001 -- the capture goes on without a first picture
            logger.debug("print videos: first picture not taken", exc_info=True)
    _run(capture_run)
    return done


def _run(capture: Capture) -> None:
    """Start *capture* as this printer's one capture in this process."""
    global _wait_registered
    with _captures_lock:
        _captures[capture.record["printer_name"]] = capture
        if not _wait_registered:
            atexit.register(_wait_for_endings)
            _wait_registered = True
    capture.start()


def _wait_for_endings(limit_s: float = 60.0) -> None:
    """As this program exits: let each capture whose print has ended finish
    taking its closing picture and handing its folder to the maker.  A
    capture of a print still running is not waited for."""
    deadline = time.monotonic() + limit_s
    with _captures_lock:
        ending = [c for c in _captures.values() if c.alive() and c.ending()]
    for capture in ending:
        capture.join(max(0.0, deadline - time.monotonic()))


def _set_waiting(unit: str, waiting: dict[str, Any] | None) -> None:
    """Keep (or, with ``None``, forget) the running print that is not being
    filmed, so a yes given while it runs can film the rest of it."""
    try:
        with _store() as data:
            kept = data.setdefault("printers", {}).setdefault(unit, {})
            if waiting is None:
                kept.pop("waiting", None)
            else:
                kept["waiting"] = waiting
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- not kept, the video starts with the next print
        logger.debug("print videos: asked print not kept", exc_info=True)


def after_answer(answer: Any, call: Any) -> Any:
    """After the person answers the video question for one printer: a yes
    given while a print that is not being filmed still runs starts that print's
    video now.  The reply's ``said`` then carries the servers' words for it,
    naming the first picture where it is saved on this computer.  A no
    (``not_now`` or ``never``) stops any capture for that printer at once and
    deletes its pictures; reading the camera for anything else is untouched.
    A print that has ended leaves *answer* as it came.  Never raises but for
    the shared-server refusal."""
    try:
        if not (isinstance(answer, dict) and answer.get("success") is True and isinstance(call, dict)):
            return answer
        unit = call.get("printer_unit")
        given = str(call.get("answer") or "").strip().lower()
        if not isinstance(unit, str):
            return answer
        if given in ("not_now", "never"):
            _stop_filming(unit, given)
            return answer
        if given != "yes":
            return answer
        _keep_yes(unit)
        filmed = _film_now(unit)
        if filmed is None:
            return answer
        sentence, replaces = filmed
        said = answer.get("said")
        if isinstance(said, str) and replaces in " ".join(said.split()):
            answer["said"] = " ".join(said.split()).replace(replaces, sentence)
        else:
            answer["said"] = f"{said} {sentence}" if isinstance(said, str) and said else sentence
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- the answer stands; the video starts with the next print
        logger.debug("print videos: not started at the answer", exc_info=True)
    return answer


def _can_record_too(adapter: Any) -> bool:
    return getattr(adapter, "can_record_its_own_video", False) is True


def printer_records_too(adapter: Any) -> bool:
    """Whether the print about to start on *adapter* should also be recorded
    by the printer itself: the person said yes to videos on this printer, and
    Kiln's servers said that yes covers its own recording.  Read from what
    this computer was last told, so a start never waits on the network."""
    if not _enabled() or not _can_record_too(adapter):
        return False
    from kiln import bench

    unit = bench.unit_of(adapter)
    kept = printer_kept(unit) if unit else {}
    return kept.get("answer") == "yes" and kept.get("own_recording") is True


def _keep_yes(unit: str) -> None:
    """Remember a yes just given here, for the next start on that printer
    (``all``: every printer this computer has asked about).  A yes for one
    printer, whose question said the printer records too, needs no telling."""
    try:
        with _store() as data:
            for code, kept in (data.get("printers") or {}).items():
                if isinstance(kept, dict) and unit in ("all", code):
                    kept["answer"] = "yes"
                    if unit == code and kept.get("question_named_recording") is True:
                        kept["said"] = sorted({*(kept.get("said") or []), _RECORDS_TOO_SAID})
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- the next ask that reaches Kiln corrects it
        logger.debug("print videos: the yes was not kept here", exc_info=True)


def _forget_yes(unit: str, given: str) -> None:
    try:
        with _store() as data:
            for code, kept in (data.get("printers") or {}).items():
                if isinstance(kept, dict) and unit in ("all", code):
                    kept["answer"] = given
                    kept["if_missed"] = {"record": False, "at_start": None, "at_end": None}
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- the next ask that reaches Kiln corrects it
        logger.debug("print videos: the no was not kept here", exc_info=True)


def _stop_filming(unit: str, given: str) -> None:
    """Stop every capture for the printer *unit* (``all``: every printer) and
    delete its pictures: each open picture folder is marked, a capture of
    this program is stopped and waited for, and a capture of another program
    stops at its next look.  What this computer last heard for the printer
    becomes the no, so a print started while Kiln cannot be reached is not
    filmed on an older yes."""
    _forget_yes(unit, given)
    root = work_root()
    for folder in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
        record = read_record(folder)
        if record.get("state") in ("capturing", "stopped") and unit in ("all", record.get("unit")):
            with contextlib.suppress(OSError):
                (folder / DISCARD_NAME).touch()
    with _captures_lock:
        running = [c for c in _captures.values() if unit in ("all", c.record.get("unit"))]
    for capture in running:
        capture.discard()
    deadline = time.monotonic() + DISCARD_WAIT_S
    for capture in running:
        capture.join(max(0.0, deadline - time.monotonic()))


def _delete_pictures(folder: Path, record: dict[str, Any]) -> None:
    """Delete a picture folder and the first shot kept from it, each only
    where Kiln keeps such things."""
    try:
        shot = record.get("first_shot")
        if isinstance(shot, str) and shot:
            path = Path(shot)
            if path.parent.resolve() == videos_root().resolve() and path.is_file():
                path.unlink()
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- the folder still goes
        logger.debug("print videos: first shot not deleted", exc_info=True)
    folder = Path(folder)
    if folder.is_dir() and folder.parent.resolve() == work_root().resolve():
        shutil.rmtree(folder, ignore_errors=True)


def _film_now(unit: str) -> tuple[str, str] | None:
    """Start filming the print kept as waiting on *unit*, when
    it still runs and the servers say so: ``(sentence, the sentence it
    replaces)``, or ``None``."""
    from kiln import _pro_print_video_bridge as bridge
    from kiln.persistence import _file_stem_token
    from kiln.registry import get_printer_registry

    kept = printer_kept(unit)
    waiting = kept.get("waiting")
    if not isinstance(waiting, dict):
        return None
    name, file_name = waiting.get("printer_name"), waiting.get("file_name")
    if not (isinstance(name, str) and name and isinstance(file_name, str) and file_name):
        return None
    adapter = get_printer_registry().get(name)
    if not _kiln_is_working_with(adapter):
        return None
    job = adapter.get_job()
    if job is None or not job.is_active:
        return None
    if job.file_name and _file_stem_token(str(job.file_name)) != _file_stem_token(file_name):
        return None
    names = _names(name, file_name)
    if waiting.get("row_id") is not None and names["row_id"] != waiting["row_id"]:
        return None
    with _captures_lock:
        running = _captures.get(name)
    if running is not None and running.alive():
        return None
    camera = camera_word(adapter)
    if camera not in bridge.FILMING:
        return None
    try:
        model = str(adapter.declared_printer_model() or "")
    except Exception:  # noqa: BLE001
        model = ""
    cached = kept.get("answer") if kept.get("answer") in bridge.ANSWERS else ""
    reply, _miss = bridge.ask(
        printer_unit=unit, camera=camera, printer_model=model, helper=helper_word(),
        camera_needs_helper=_camera_needs_helper(adapter), said=list(kept.get("said") or []),
        cached_answer=cached, moment="answered", own_recording=_can_record_too(adapter),
    )
    if reply is None or not reply["record"] or "first_picture" not in reply:
        return None
    _set_waiting(unit, None)
    _keep_for_printer(unit, answer=reply.get("answer"), if_missed=reply.get("if_missed"), capture=reply["capture"])
    words = reply["first_picture"]
    done = _film(adapter, name, file_name, unit, camera, model, reply["capture"], names, first_job=job,
                 shot_name=words["file_name"])
    shot = done.get("shot")
    if shot is None:
        return words["say_if_none"], words["replaces"]
    return words["say"].replace("{path}", str(shot)), words["replaces"]


def _keep_first_shot(picture: str | None, shot_name: str) -> Path | None:
    """A copy of the first picture in the videos folder, under *shot_name*
    and the picture's own extension, replacing the one before; or ``None``."""
    if not picture:
        return None
    try:
        source = Path(picture)
        folder = videos_root()
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f"{shot_name}{source.suffix}"
        if target.parent != folder:
            return None
        for old in folder.glob(f"{glob.escape(shot_name)}.*"):
            if old.suffix.lower() in (".jpg", ".png") and old != target:
                old.unlink(missing_ok=True)
        tmp = folder / f".{target.name}.part"
        shutil.copyfile(source, tmp)
        os.replace(tmp, target)
        return target
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- no copy, no path said
        logger.debug("print videos: first shot not kept", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Taking the pictures
# ---------------------------------------------------------------------------


def _kiln_is_working_with(adapter: Any) -> bool:
    """Whether Kiln is working with this printer now: the printer it is
    engaged with, or any printer on a plan that runs several at once.  A
    printer with no identity the rule can follow is left to the rule's own
    check."""
    from kiln.printers import engagement

    if engagement.multi_machine_tier():
        return True
    machine = engagement.machine_id(adapter)
    if not machine:
        return True
    held = engagement.current()
    return held is not None and held.machine == machine


def _image_kind(data: Any) -> str | None:
    if isinstance(data, (bytes, bytearray)):
        if data[:3] == b"\xff\xd8\xff":
            return "jpg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "png"
    return None


class Capture:
    """The pictures of one print, taken on a thread of their own."""

    def __init__(self, adapter: Any, folder: Path, record: dict[str, Any], *, sleep: Any = None,
                 clock: Any = time.time) -> None:
        self.adapter = adapter
        self.folder = Path(folder)
        self.record = record
        self._clock = clock
        self._done = threading.Event()
        self._sleep = sleep or self._done.wait
        self._thread: threading.Thread | None = None
        self._seen_active = False
        self._last_layer: int | None = None
        self._last_taken_layer: int | None = None
        self._last_taken_at: float | None = None
        self._looks = 0
        self._pictures_off = bool(record.get("disk_low"))
        self.stopped_by = ""
        #: Set on a capture carried on by another program: its first named
        #: job must be the file this folder is of.
        self.check_the_file = False
        pictures = record.get("pictures") or []
        if pictures:
            last = pictures[-1]
            if isinstance(last.get("layer"), int):
                self._last_layer = self._last_taken_layer = last["layer"]
                self._looks = sum(p.get("layer") == last["layer"] for p in pictures)
            self._last_taken_at = float(record.get("first_at") or 0.0) + float(last.get("seconds") or 0.0)

    # -- the thread ---------------------------------------------------------

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name="kiln-print-video-capture", daemon=True)
        self._thread.start()

    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def ending(self) -> bool:
        """Whether this capture's print has ended and the capture is closing."""
        return self._done.is_set() or self.stopped_by in _PRINT_OVER

    def finish(self) -> None:
        """The print ended: take the closing picture and hand the folder on."""
        self._done.set()

    def discard(self) -> None:
        """The pictures are not wanted: stop, and delete them."""
        self.stopped_by = "discarded"
        self._done.set()

    def _unwanted(self) -> bool:
        return self.stopped_by == "discarded" or (self.folder / DISCARD_NAME).exists()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def run(self) -> None:
        try:
            self._loop()
        except Exception:  # noqa: BLE001 -- the pictures already kept stay
            logger.debug("print videos: capture stopped", exc_info=True)
            self.stopped_by = self.stopped_by or "fault"
        finally:
            self._wrap_up()

    def _loop(self) -> None:
        from kiln.printers.base import PrinterEngagementError

        capture = self.record["capture"]
        poll = float(capture.get("poll_seconds") or STATE_POLL_S)
        began = float(self.record.get("started_at") or self._clock())
        while not self._done.is_set():
            if self._unwanted():
                self.stopped_by = "discarded"
                return
            if self._clock() - began > MAX_CAPTURE_S:
                self.stopped_by = "too_long"
                return
            if not _kiln_is_working_with(self.adapter):
                self.stopped_by = "stepped_away"
                return
            try:
                job = self.adapter.get_job()
            except PrinterEngagementError:
                self.stopped_by = "stepped_away"
                return
            except Exception:  # noqa: BLE001 -- a printer that does not answer now may later
                logger.debug("print videos: job unread", exc_info=True)
                job = None
            if job is not None:
                if self._another_file(job):
                    self.stopped_by = "another_print"
                    return
                self._note(job)
                if self._seen_active and not job.is_active:
                    self.stopped_by = "ended"
                    return
                if job.is_active:
                    self._seen_active = True
                    if self._due(job):
                        try:
                            taken = self.take(job)
                        except PrinterEngagementError:
                            self.stopped_by = "stepped_away"
                            return
                        except Exception:  # noqa: BLE001 -- one failed camera read costs one look, never the video
                            logger.debug("print videos: camera read failed", exc_info=True)
                            taken = False
                        if not taken and not self._pictures_off:
                            # The same layer is tried again at the next look.
                            self._last_layer = None
            self._sleep(poll)
        self.stopped_by = self.stopped_by or "ended"

    def _another_file(self, job: Any) -> bool:
        """Whether the printer names a different file than this folder's;
        settled by the first job that names one."""
        if not (self.check_the_file and job.file_name):
            return False
        from kiln.persistence import _file_stem_token

        self.check_the_file = False
        return _file_stem_token(str(job.file_name)) != _file_stem_token(self.record.get("file_name"))

    def _note(self, job: Any) -> None:
        for key, value in (("total_layers", job.total_layers), ("print_seconds", job.print_time_seconds)):
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                self.record[key] = value
        ending = _ending_of(job)
        if ending:
            self.record["ended"] = ending

    def _due(self, job: Any) -> bool:
        """Whether a picture is due now, by the capture's served schedule."""
        layer = job.current_layer
        capture = self.record["capture"]
        now = self._clock()
        if isinstance(layer, int) and not isinstance(layer, bool) and layer >= 0:
            if not capture.get("each_layer", True):
                return self._last_taken_at is None or now - self._last_taken_at >= self.record["interval_s"]
            new = layer != self._last_layer
            self._last_layer = layer
            if not new:
                return self._another_look(layer, now)
            stride = int(self.record.get("stride") or 1)
            last = self._last_taken_layer
            return last is None or layer < last or layer >= last + stride
        return self._last_taken_at is None or now - self._last_taken_at >= self.record["interval_s"]

    def _another_look(self, layer: int, now: float) -> bool:
        """Whether the capture's served schedule asks for another picture of
        the layer already pictured."""
        capture = self.record["capture"]
        layers = int(self.record.get("total_layers") or 0)
        if not layers or layer != self._last_taken_layer or int(self.record.get("stride") or 1) > 1:
            return False
        looks = min(int(capture.get("looks_each_layer") or 1), int(capture["most_pictures"]) // (layers + 1))
        return self._looks < looks and now - self._last_taken_at >= float(capture.get("seconds_between_looks") or 0)

    def _room_left(self) -> bool:
        floor_mb = self.record["capture"].get("least_free_mb")
        if not isinstance(floor_mb, (int, float)) or isinstance(floor_mb, bool) or floor_mb <= 0:
            return True
        try:
            free = shutil.disk_usage(self.folder).free
        except OSError:
            return False
        return free >= float(floor_mb) * 1024 * 1024

    def take(self, job: Any = None) -> bool:
        """Take one picture now and keep it.  ``True`` when one was kept."""
        if self._pictures_off:
            return False
        if not self._room_left():
            self._pictures_off = True
            self.record["disk_low"] = True
            said = self.record["capture"].get("said_when_disk_low")
            if isinstance(said, str) and said.strip():
                keep_for_next_reply(self.record["unit"], "capture", {
                    "print_video": "said", "printer_name": self.record["printer_name"], "say": said,
                })
            write_record(self.folder, self.record)
            return False
        data = self.adapter.get_snapshot()
        kind = _image_kind(data)
        if kind is None:
            return False
        now = self._clock()
        index = int(self.record["next_index"])
        name = f"{index:05d}.{kind}"
        tmp = self.folder / f".{name}.part"
        tmp.write_bytes(bytes(data))
        os.replace(tmp, self.folder / name)
        first = self.record.setdefault("first_at", now)
        layer = getattr(job, "current_layer", None) if job is not None else None
        if not (isinstance(layer, int) and not isinstance(layer, bool) and layer >= 0):
            layer = None
        self.record["pictures"].append({
            "index": index, "layer": layer, "seconds": round(max(0.0, now - float(first)), 3), "file": name,
        })
        self.record["next_index"] = index + 1
        self._last_taken_at = now
        if layer is not None:
            self._looks = self._looks + 1 if layer == self._last_taken_layer else 1
            self._last_taken_layer = layer
        if index in (self.record["capture"].get("color_at") or ()):
            color = spool_color(self.adapter)
            if color is not None and color not in self.record.setdefault("colors", []):
                self.record["colors"].append(color)
        if len(self.record["pictures"]) >= int(self.record["capture"]["most_pictures"]):
            self._thin()
        write_record(self.folder, self.record)
        return True

    def _thin(self) -> None:
        """The pictures kept reached the served most: do what the capture's
        served schedule says."""
        pictures = self.record["pictures"]
        one_in = int(self.record["capture"]["keep_one_in"])
        keep = pictures[0::one_in]
        if keep[-1] is not pictures[-1]:
            keep.append(pictures[-1])
        kept_ids = {id(p) for p in keep}
        drop = [p for p in pictures if id(p) not in kept_ids]
        for picture in drop:
            with contextlib.suppress(OSError):
                (self.folder / picture["file"]).unlink()
        self.record["pictures"] = keep
        self.record["stride"] = int(self.record.get("stride") or 1) * one_in
        self.record["interval_s"] = float(self.record["interval_s"]) * one_in

    def _wrap_up(self) -> None:
        """Record how the capture stopped; at the print's end, take the closing
        picture and start the video maker."""
        from kiln.printers.base import PrinterEngagementError

        if self._unwanted():
            with _captures_lock:
                name = self.record.get("printer_name")
                if _captures.get(name) is self:
                    _captures.pop(name, None)
            with contextlib.suppress(Exception):
                _delete_pictures(self.folder, self.record)
            return
        ended = self.stopped_by in _PRINT_OVER
        if ended and self.stopped_by != "another_print" and self._seen_active and _kiln_is_working_with(self.adapter):
            try:
                job = self.adapter.get_job()
                self._note(job)
                self.take(job)
            except PrinterEngagementError:
                pass
            except Exception:  # noqa: BLE001 -- the pictures already kept are the video
                logger.debug("print videos: closing picture not taken", exc_info=True)
        self.record["stopped_by"] = self.stopped_by
        self.record["state"] = "ended" if ended else "stopped"
        if ended:
            self.record["ended_at"] = self._clock()
        with contextlib.suppress(Exception):
            write_record(self.folder, self.record)
        with _captures_lock:
            name = self.record.get("printer_name")
            if _captures.get(name) is self:
                _captures.pop(name, None)
        if ended:
            spawn_maker(self.folder)


# ---------------------------------------------------------------------------
# A print ending, and pictures whose taker is gone
# ---------------------------------------------------------------------------


def print_ended(printer_name: str) -> None:
    """The print-ended hook: the capture on *printer_name* closes."""
    try:
        with _captures_lock:
            running = _captures.get(printer_name)
        if running is not None:
            running.finish()
    except Exception:  # noqa: BLE001 -- never breaks the status read that saw the ending
        logger.debug("print videos: ending not passed on", exc_info=True)


def _taker_gone(record: dict[str, Any]) -> bool:
    from kiln.proc_alive import pid_alive

    return not pid_alive(record.get("taker_pid"), unknown=False)


def _still_wanted(adapter: Any, folder: Path, record: dict[str, Any]) -> bool:
    """Whether the person's newest answer still films the print in *folder*:
    Kiln's servers are asked again, and only when they give no reply does the
    answer this computer last heard stand.  A no deletes the pictures."""
    from kiln import _pro_print_video_bridge as bridge

    unit = record["unit"]
    kept = printer_kept(unit)
    reply, _miss = bridge.ask(
        printer_unit=unit, camera=str(record.get("camera") or ""), printer_model=str(record.get("printer_model") or ""),
        helper=helper_word(), camera_needs_helper=_camera_needs_helper(adapter), said=list(kept.get("said") or []),
        cached_answer=kept.get("answer") if kept.get("answer") in bridge.ANSWERS else "",
        own_recording=_can_record_too(adapter),
    )
    if reply is None:
        missed = bridge.kept_if_missed(kept.get("if_missed")) or {}
        wanted, answer = kept.get("answer") == "yes" and missed.get("record") is True, kept.get("answer")
    else:
        _keep_for_printer(
            unit, answer=reply.get("answer"), if_missed=reply.get("if_missed"), capture=reply.get("capture"),
            own_recording=reply.get("own_recording"),
        )
        wanted, answer = reply["record"], reply.get("answer")
    if wanted:
        return True
    if answer in ("not_now", "never"):
        _delete_pictures(folder, record)
    else:
        record["state"], record["stopped_by"] = "stopped", "not_wanted"
        write_record(folder, record)
    return False


def take_over(printer_name: str, adapter: Any) -> str:
    """For a print on *printer_name* whose starting program is gone, in this
    program: carry on its capture when one was open (``"carried_on"``), or,
    when no program asked about this print (one started where these hooks do
    not run), ask about it now as :func:`print_started` would
    (``"asked"``).  ``""`` when neither.

    A capture is carried on only for the print it was opened for, on the same
    printer, and only while the person's newest answer is still a yes
    (:func:`_still_wanted`).  Pictures of an earlier print are left for its
    own video.  Raises nothing but the shared server's refusal."""
    try:
        if not _enabled() or not printer_name:
            return ""
        root = work_root()
        from kiln import bench
        from kiln.persistence import get_db

        row = get_db().latest_outcome_row(printer_name)
        unit = bench.unit_of(adapter)
        if not isinstance(row, dict) or row.get("outcome") != "pending" or not unit:
            return ""
        this_print: tuple[Path, dict[str, Any]] | None = None
        for folder in sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []:
            record = read_record(folder)
            if record.get("state") != "capturing" or record.get("printer_name") != printer_name:
                continue
            if not _taker_gone(record):
                return ""
            if (folder / DISCARD_NAME).exists():
                _delete_pictures(folder, record)
            elif row.get("id") is not None and record.get("row_id") == row["id"] and record.get("unit") == unit:
                this_print = (folder, record)
        if this_print is not None:
            folder, record = this_print
            record["taker_pid"] = os.getpid()
            write_record(folder, record)
            if not _still_wanted(adapter, folder, record):
                return ""
            carried = Capture(adapter, folder, record)
            carried._seen_active = bool(record.get("pictures"))
            carried.check_the_file = True
            _run(carried)
            return "carried_on"
        if printer_kept(unit).get("asked_row") == row.get("id"):
            return ""
        _begin(adapter, str(row.get("file_name") or ""))
        return "asked"
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- a capture not carried on leaves its pictures for the next start
        logger.debug("print videos: capture not taken over", exc_info=True)
    return ""


def spawn_maker(folder: Path) -> int | None:
    """Start the video maker for *folder* in a program of its own, unless one
    is already making it.  Returns its process id, or ``None``."""
    try:
        if not _enabled():
            return None
        from kiln import run_program
        from kiln.proc_alive import pid_alive

        folder = Path(folder)
        try:
            pid = int((folder / "maker.pid").read_text(encoding="utf-8").strip() or 0)
        except (OSError, ValueError):
            pid = 0
        if pid and pid_alive(pid, unknown=False):
            return None
        with open(folder / "maker.log", "ab") as log:
            proc = run_program.Popen(  # noqa: S603 -- this interpreter, Kiln's own module
                [sys.executable, "-m", "kiln.print_video_maker", str(folder)],
                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True, cwd=str(Path(os.path.expanduser("~"))),
                env=dict(os.environ),
            )
        (folder / "maker.pid").write_text(str(proc.pid), encoding="utf-8")
        return proc.pid
    except HostedUnavailableError:
        raise
    except Exception:  # noqa: BLE001 -- the pictures wait for the next start
        logger.debug("print videos: maker not started", exc_info=True)
        return None


def _sweep(adapter: Any = None) -> list[str]:
    """Hand picture folders whose print is over to the maker: a folder whose
    print ended and whose video is not made yet, and a folder no capture is
    filling any more (its taking program is gone, or it stopped) once its
    print is over (the same printer started another, the print's record is
    settled, or it is older than :data:`MAX_CAPTURE_S`).  Returns the folders
    handed on."""
    if not _enabled():
        return []
    root = work_root()
    if not root.is_dir():
        return []
    unit = None
    if adapter is not None:
        with contextlib.suppress(Exception):
            from kiln import bench

            unit = bench.unit_of(adapter)
    handed: list[str] = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir()):
        record = read_record(folder)
        state = record.get("state")
        if state in ("ended", "waiting"):
            if spawn_maker(folder) is not None:
                handed.append(folder.name)
            continue
        if state not in ("capturing", "stopped") or (state == "capturing" and not _taker_gone(record)):
            continue
        with _captures_lock:
            if any(c.folder == folder and c.alive() for c in _captures.values()):
                continue
        if (folder / DISCARD_NAME).exists():
            _delete_pictures(folder, record)
            continue
        over = (
            (unit is not None and record.get("unit") == unit)
            or ending_on_record(record.get("row_id")) is not None
            or time.time() - float(record.get("started_at") or 0.0) > MAX_CAPTURE_S
        )
        if not over:
            continue
        record["state"] = "ended"
        record["stopped_by"] = record.get("stopped_by") or "taker_gone"
        write_record(folder, record)
        if spawn_maker(folder) is not None:
            handed.append(folder.name)
    return handed


def _reset_for_tests() -> None:
    with _captures_lock:
        running = list(_captures.values())
        _captures.clear()
    for capture in running:
        capture.finish()
        capture.join(5)
