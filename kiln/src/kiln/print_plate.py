"""Which plate of a sliced print archive a start prints, and what it holds.

A slicer's project can hold several plates, and each is a print of its own.
A start names one (``plate_number``) or prints plate 1.  What a person is
shown and told before a start is about that plate and no other: the pictures,
the 3D stage and the browser page, what a look and a preview token cover, and
the filaments the question lists.  They all ask here.

    plate_that_prints("project.gcode.3mf", 2) -> 2
    plate_that_prints("one_plate.gcode.3mf")  -> None   (the file is the print)
    plate_file("project.gcode.3mf", 2)        -> that plate's G-code, as a file
    filaments_that_print("project.gcode.3mf", 2).filaments

Nothing here raises: a file that cannot be read holds no plates.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import mmap
import os
import re
import shutil
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

#: The plate a start prints when it names none.
FIRST_PLATE = 1
#: How many plates' G-code is kept unpacked, the newest first, once they are
#: older than a look at one counts for: a stage may still be asked for it.
_COPIES_KEPT = 8
_KEPT_AT_LEAST_S = 2 * 3600
_ENDINGS = (".gcode.3mf", ".3mf")

_lock = threading.Lock()
_plates: dict[tuple[Any, ...], tuple[int, ...]] = {}
_used: dict[tuple[Any, ...], frozenset[int] | None] = {}


def _key(path: str) -> tuple[Any, ...] | None:
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return os.path.realpath(path), stat.st_ino, stat.st_size, stat.st_mtime_ns


def _remember(store: dict[Any, Any], key: Any, value: Any) -> None:
    with _lock:
        while len(store) > 64:
            store.pop(next(iter(store)))
        store[key] = value


def plates_in(path: str | os.PathLike[str]) -> tuple[int, ...]:
    """The plates the archive at *path* holds sliced, in order; ``()`` for a
    file that is no such archive."""
    name = os.fspath(path)
    if not name.lower().endswith(".3mf"):
        return ()
    key = _key(name)
    if key is None:
        return ()
    with _lock:
        if key in _plates:
            return _plates[key]
    try:
        from kiln.gcode_metadata import plate_gcode_members
        from kiln.untrusted_zip import UntrustedZipFile

        with UntrustedZipFile(name) as zf:
            found = tuple(number for number, _member in plate_gcode_members(zf))
    except Exception:  # noqa: BLE001 -- an archive that cannot be read holds no plate
        logger.debug("plates not read from %s", name, exc_info=True)
        found = ()
    _remember(_plates, key, found)
    return found


def is_sliced(path: str | os.PathLike[str]) -> bool:
    """Whether the file at *path* is a print already, as G-code or an archive
    that holds some, and not a model still to be sliced."""
    from kiln.binary_gcode import is_binary_gcode
    from kiln.printers.print_file_scan import is_gcode

    name = os.fspath(path)
    return is_gcode(name) or is_binary_gcode(name) or bool(plates_in(name))


def plate_that_prints(path: str | os.PathLike[str] | None, plate_number: Any = None) -> int | None:
    """The plate a start of the file at *path* prints, when the file holds
    several: the one named, else plate 1.  ``None`` for a file that is one
    print, whatever plate is named."""
    if not path or len(plates_in(path)) < 2:
        return None
    named = isinstance(plate_number, int) and not isinstance(plate_number, bool) and plate_number >= 1
    return plate_number if named else FIRST_PLATE


def stem_of(name: str) -> str:
    """A print archive's name without the endings a slicer gives it."""
    for ending in _ENDINGS:
        if name.lower().endswith(ending):
            return name[: -len(ending)]
    return os.path.splitext(name)[0]


def plate_words(path: str | os.PathLike[str], plate_number: int) -> str:
    """``plate 2 of the 3 plates in project.gcode.3mf``."""
    return f"plate {plate_number} of the {len(plates_in(path))} plates in {os.path.basename(os.fspath(path))}"


def plate_file(path: str | os.PathLike[str], plate_number: int) -> str | None:
    """Plate *plate_number*'s G-code from the archive at *path*, as a file of
    its own named after both; ``None`` when the archive holds no such plate.
    The same bytes every time, so a look at the file is a look at the plate."""
    name = os.fspath(path)
    key = _key(name)
    if key is None or plate_number not in plates_in(name):
        return None
    try:
        from kiln.gcode_metadata import plate_gcode_member, unpacks_in_chunks
        from kiln.output_paths import kiln_output_dir
        from kiln.untrusted_zip import UntrustedZipFile

        root = kiln_output_dir("kiln_plates")
        folder = os.path.join(root, hashlib.sha256(repr((key, plate_number)).encode()).hexdigest()[:24])
        out = os.path.join(folder, f"{stem_of(os.path.basename(name))}_plate{plate_number}.gcode")
        if os.path.isfile(out):
            os.utime(folder)
            return out
        with UntrustedZipFile(name) as zf:
            member = plate_gcode_member(zf, plate_number)
            if member is None or not unpacks_in_chunks(zf.getinfo(member)):
                return None
            os.makedirs(folder, mode=0o700, exist_ok=True)
            part = f"{out}.{os.getpid()}.{threading.get_ident()}.part"
            with zf.open(member) as src, open(part, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(part, out)
        _keep_the_newest(root)
        return out
    except Exception:  # noqa: BLE001 -- a plate that cannot be unpacked is not there
        logger.debug("plate %s not read from %s", plate_number, name, exc_info=True)
        return None


def _keep_the_newest(root: str) -> None:
    """Drop old copies.  Several Kiln programs share the folder, so one that
    goes while it is looked at is somebody else's doing and no failure."""
    ages: list[tuple[float, str]] = []
    for entry in os.scandir(root):
        with contextlib.suppress(OSError):
            ages.append((time.time() - entry.stat().st_mtime, entry.path))
    for age, path in sorted(ages)[_COPIES_KEPT:]:
        if age > _KEPT_AT_LEAST_S:
            shutil.rmtree(path, ignore_errors=True)


# ---------------------------------------------------------------------------
# The filaments it prints with
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlateFilaments:
    """The filaments a plate prints with, out of the ones its file lists.

    A project's file lists every filament of the project, printed on this
    plate or not, and a tray is named for each in that order."""

    filaments: list[Any] = field(default_factory=list)
    #: Where each stands in the file's own list, from 0.
    at: tuple[int, ...] = ()
    #: How many the file lists.
    listed: int = 0

    def of_the_file(self, each: Sequence[Any]) -> list[Any]:
        """*each*, one per filament the file lists, for those that print."""
        return [each[i] for i in self.at] if len(each) >= self.listed else list(each)

    def for_the_file(self, each: Sequence[Any]) -> list[Any]:
        """*each*, one per filament that prints, as one per filament the file
        lists: one that lays nothing down is given the first's."""
        if len(self.at) == self.listed or not each:
            return list(each)
        out = [each[0]] * self.listed
        for place, value in zip(self.at, each, strict=False):
            out[place] = value
        return out


def filaments_that_print(path: str | os.PathLike[str] | None, plate_number: Any = None) -> PlateFilaments:
    """The filaments the plate that prints lays down, in the file's order.
    All the file lists when it does not say which it uses."""
    if not path:
        return PlateFilaments()
    from kiln.ams_routing import read_file_filaments

    name = os.fspath(path)
    plate = plate_that_prints(name, plate_number)
    listed = list(read_file_filaments(name, plate_number=plate).filaments)
    places = tuple(range(len(listed)))
    if len(listed) >= 2:
        used = _tools_that_print(name, plate)
        if used and max(used) < len(listed):
            places = tuple(sorted(used))
    return PlateFilaments([listed[i] for i in places], places, len(listed))


def names_its_filament(path: str | os.PathLike[str], plate_number: Any = None) -> bool:
    """Whether the plate that prints calls for its filament by number (``T0``).
    One that does not prints from the filament at the nozzle, whichever it is."""
    name = os.fspath(path)
    return bool(_tools_that_print(name, plate_that_prints(name, plate_number)))


_TOOL_LINE = re.compile(rb"(?m)^[ \t]*T(\d{1,3})(?!\d)")
_LAYS_PLASTIC = re.compile(rb"^\s*G0*[123]\b(?=[^;]*[XYIJ]-?[\d.])[^;]*E(?!-)(?!0*\.?0*(?:\s|;|$))[\d.]", re.I)


def _tools_that_print(path: str, plate: int | None) -> frozenset[int] | None:
    """The filaments, by number from 0, the print lays plastic with, or
    ``None`` when its G-code names none or cannot be read."""
    key = _key(path)
    if key is None:
        return None
    key = (*key, plate)
    with _lock:
        if key in _used:
            return _used[key]
    found: frozenset[int] | None = None
    try:
        from kiln import binary_gcode

        with binary_gcode.text_file(plate_file(path, plate) or path if plate is not None else path) as text_path:
            found = _tools_in(text_path) if text_path else None
    except Exception:  # noqa: BLE001 -- a file that breaks the reader names nothing
        logger.debug("filaments used not read from %s", path, exc_info=True)
    _remember(_used, key, found)
    return found


def _tools_in(text_path: str) -> frozenset[int] | None:
    from kiln.gcode import FIRST_PSEUDO_TOOL

    with open(text_path, "rb") as fh:
        if not os.fstat(fh.fileno()).st_size:
            return None
        with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as text:
            chosen = {int(m.group(1)) for m in _TOOL_LINE.finditer(text)}
        chosen = {tool for tool in chosen if tool < FIRST_PSEUDO_TOOL}
        if not chosen:
            return None
        # A filament that is chosen and lays nothing down is not on the part.
        laid: set[int] = set()
        tool = 0
        for line in fh:
            if (m := _TOOL_LINE.match(line)) is not None:
                tool = int(m.group(1)) if int(m.group(1)) < FIRST_PSEUDO_TOOL else tool
            elif tool not in laid and b"E" in line and _LAYS_PLASTIC.match(line):
                laid.add(tool)
                if laid >= chosen:
                    break
        return frozenset(laid) or None


def _reset_for_tests() -> None:
    with _lock:
        _plates.clear()
        _used.clear()
