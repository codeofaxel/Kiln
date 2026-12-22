"""Whether a Bambu printer will really record its own video of one print.

Three things are read, never assumed: whether the sliced file records, whether
the printer has room, and whether the file is one the printer records without
asking or refusing.  Anything unread is a no: the print starts the same either
way.
"""

from __future__ import annotations

import logging
import re
import zipfile
from typing import Any

from kiln.untrusted_zip import UntrustedZipFile

logger = logging.getLogger(__name__)

#: The free space a printer must report before Kiln asks it to record.
ROOM_NEEDED_KB = 100 * 1024

#: The notice a printer with no USB drive in it shows about its live camera.
#: It comes and goes all through a print that is going well.
NO_DRIVE_NOTICE = "0500-0100-0003-0007"

#: How much of the G-code is read: the settings are at the top and the first
#: layer change follows the start-up steps.
_READ_BYTES = 32 * 1024 * 1024
#: The step that records.
_RECORDING_STEP = re.compile(rb"^M1002 judge_flag timelapse_record_flag\b", re.M)
_IN_SHUTDOWN = 1
_NOTED_AGAINST = re.compile(rb"<warning\b[^>]*timelapse", re.I)
_SETTING = re.compile(
    rb"^; (timelapse_type|spiral_mode|print_sequence) = ([^\r\n]*)", re.M,
)
_AS_NEEDED = {b"timelapse_type": b"0", b"spiral_mode": b"0", b"print_sequence": b"by layer"}


def file_records(path: str | None, plate_number: int | None = None) -> bool:
    """Whether the sliced file at *path* records itself on the plate printed."""
    from kiln.gcode_metadata import plate_gcode_member

    if not path or not str(path).lower().endswith(".3mf"):
        return False
    try:
        with UntrustedZipFile(path) as zf:
            member = plate_gcode_member(zf, plate_number)
            if member is None:
                return False
            if "Metadata/slice_info.config" in zf.namelist() and _NOTED_AGAINST.search(
                zf.read("Metadata/slice_info.config")
            ):
                return False
            with zf.open(member) as gcode:
                text = gcode.read(_READ_BYTES)
    except (OSError, ValueError, zipfile.BadZipFile, KeyError):
        logger.debug("the sliced file could not be read for its recording steps", exc_info=True)
        return False
    said = dict(_SETTING.findall(text))
    if len(_RECORDING_STEP.findall(text)) <= _IN_SHUTDOWN:
        return False
    return {key: said.get(key, b"").strip() for key in _AS_NEEDED} == _AS_NEEDED


def _space(status: dict[str, Any], where: str) -> tuple[int, int] | None:
    """``(free, total)`` in KB for the ``internal`` or ``external`` store."""
    camera = status.get("ipcam")
    if not isinstance(camera, dict):
        return None
    free, total = camera.get(f"tl_{where}_free_kb"), camera.get(f"tl_{where}_total_kb")
    if type(free) is not int or type(total) is not int or total <= 0:
        return None
    return free, total


def saves_inside(status: dict[str, Any]) -> bool:
    """Whether the printer keeps its videos in storage of its own."""
    return _space(status, "internal") is not None


def has_room(status: dict[str, Any]) -> bool:
    """Whether the printer reports enough free space for another video, in
    the store it uses: its own when it has one, else the drive in it."""
    space = _space(status, "internal") or _space(status, "external")
    return space is not None and space[0] >= ROOM_NEEDED_KB


def explain_no_drive(faults: list[dict[str, Any]], status: dict[str, Any]) -> None:
    """Say what the no-drive notice means on a printer that keeps its videos
    inside, and mark it as nothing to act on."""
    if not saves_inside(status):
        return
    for entry in faults:
        if entry.get("code") == NO_DRIVE_NOTICE:
            entry["reading"] = "That is about a USB drive. This printer has room of its own for videos."
            entry["remedy"] = "It is not a problem with the print, and there is nothing to do."
            entry["nothing_to_do"] = True


__all__ = ["NO_DRIVE_NOTICE", "ROOM_NEEDED_KB", "explain_no_drive", "file_records", "has_room", "saves_inside"]
