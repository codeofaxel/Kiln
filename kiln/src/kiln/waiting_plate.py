"""A sliced plate kept on this computer while a person decides about it.

A print that needs a yes to its sliced plate and its spools is sliced once,
shown to the person on their account, and started from the very file they were
shown.  Between the two it waits here: Kiln's own copy of the sliced file, the
spools that were on the card, and the hash of the picture that was sent.

A yes is for one kept plate, named by its id (:func:`plate_id`), and starts it
once.  A plate that is gone, used, replaced or run out is asked about again:
nothing is started on a yes to it, and no other file takes its place.

Only on a person's own computer (:func:`keeps_here`): a server that runs Kiln
for many people keeps no plate and hands none out, so nobody's plate can
answer for another's.  In this process's memory only, with the file in a
private folder of Kiln's own.  A Kiln that starts again holds none.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

#: The most plates kept at once; the oldest goes first.
MOST_KEPT = 4
#: The folder the copies are kept in, inside Kiln's own temporary space.
_FOLDER = "kiln-waiting-plates"


def plate_id(*, file_sha256: str, picture_sha256: str, printer_name: str, sliced_plate: Mapping[str, Any]) -> str:
    """The name of one ask about one sliced plate: a hash over the model, the
    picture sent, the printer and *sliced_plate* (its file, plate and spools),
    so none of them can change under a yes that names it."""
    body = {
        "file_sha256": file_sha256,
        "picture_sha256": picture_sha256,
        "printer_name": str(printer_name or "").strip().lower(),
        "sliced_plate": {key: value for key, value in sliced_plate.items() if key != "id"},
    }
    said = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(said.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class WaitingPlate:
    """One sliced plate and what the person was shown of it."""

    id: str
    #: Kiln's own copy of the sliced file.
    path: str
    #: The approval's binding exactly as it was sent: file hash, plate, spools.
    binding: dict[str, Any]
    #: The tray each filament of the file prints from.
    mapping: list[int]
    #: The sha256 of the picture bytes this computer sent.
    picture_sha256: str
    #: The sha256 of the model the plate was sliced from.
    model_sha256: str
    printer_name: str
    #: The words of the call the plate was sliced with.
    choices: dict[str, Any]
    #: What the print is called to the person.
    name: str
    #: The ask on the account, and when it closes.
    ask: dict[str, Any]
    #: When the plate can no longer be started.
    ends_at: float
    #: The printer itself, whatever it is called
    #: (:func:`kiln.registry.stable_machine_fingerprint`).
    machine: str = ""
    #: What the slice said, for the answer of the start.
    reply: dict[str, Any] = field(default_factory=dict)

    @property
    def sha256(self) -> str:
        return str(self.binding.get("sha256") or "")

    def intact(self) -> bool:
        """Whether the kept file is still the one the person was shown."""
        from kiln.resume_provenance import file_sha256

        return bool(self.sha256) and file_sha256(self.path) == self.sha256


_lock = threading.Lock()
_kept: dict[tuple[str, str], WaitingPlate] = {}


def _key(model_sha256: str, printer_name: Any) -> tuple[str, str]:
    return str(model_sha256 or "").strip().lower(), str(printer_name or "").strip().lower()


def keeps_here() -> bool:
    """Whether this process may keep a plate: never one that serves many
    people, by either sign of it."""
    from kiln.output_paths import REQUEST_OUTPUT_ROOT
    from kiln.runtime_env import is_hosted_multitenant

    return not is_hosted_multitenant() and REQUEST_OUTPUT_ROOT.get() is None


def copy_of(path: str) -> str:
    """A private copy of the sliced file at *path*, under the same name in a
    folder of its own."""
    from kiln.output_paths import kiln_output_dir

    folder = tempfile.mkdtemp(prefix="plate-", dir=kiln_output_dir(_FOLDER))
    return shutil.copyfile(path, os.path.join(folder, os.path.basename(path)))


def remove(path: str) -> None:
    """Delete a copy :func:`copy_of` made, with its folder; nothing else."""
    folder = os.path.dirname(os.path.abspath(path))
    if os.path.basename(folder).startswith("plate-") and os.path.basename(os.path.dirname(folder)) == _FOLDER:
        shutil.rmtree(folder, ignore_errors=True)


def keep(plate: WaitingPlate) -> bool:
    """Keep *plate* for its yes, in place of any other of the same model on
    the same printer.  ``False``, with its file deleted, where no plate is
    kept (:func:`keeps_here`)."""
    if not keeps_here():
        remove(plate.path)
        return False
    now = time.time()
    with _lock:
        gone = [_kept.pop(key) for key in [k for k, p in _kept.items() if p.ends_at <= now]]
        before = _kept.pop(_key(plate.model_sha256, plate.printer_name), None)
        if before is not None and before.path != plate.path:
            gone.append(before)
        _kept[_key(plate.model_sha256, plate.printer_name)] = plate
        while len(_kept) > MOST_KEPT:
            gone.append(_kept.pop(next(iter(_kept))))
    for old in gone:
        remove(old.path)
    return True


def waiting(model_sha256: str, printer_name: Any) -> WaitingPlate | None:
    """The plate kept for this model on this printer, or ``None``."""
    if not keeps_here():
        return None
    key = _key(model_sha256, printer_name)
    with _lock:
        plate = _kept.get(key)
        if plate is None or plate.ends_at > time.time():
            return plate
        del _kept[key]
    remove(plate.path)
    return None


def take(plate: WaitingPlate) -> bool:
    """Hand *plate* to one start.  ``False`` when another start took it, or
    it was replaced or dropped meanwhile.  Its file is the caller's to
    :func:`remove`, or to :func:`keep` again when nothing was sent."""
    if not keeps_here():
        return False
    key = _key(plate.model_sha256, plate.printer_name)
    with _lock:
        if _kept.get(key) is not plate or plate.ends_at <= time.time():
            return False
        del _kept[key]
    return True


def drop(plate: WaitingPlate) -> None:
    """Forget *plate* and delete its file: it can start nothing any more.
    A plate a start has taken is that start's, and is left alone."""
    key = _key(plate.model_sha256, plate.printer_name)
    with _lock:
        if _kept.get(key) is not plate:
            return
        del _kept[key]
    remove(plate.path)


def _reset_for_tests() -> None:
    with _lock:
        plates = list(_kept.values())
        _kept.clear()
    for plate in plates:
        remove(plate.path)
