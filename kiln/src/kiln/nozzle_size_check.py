"""Is the nozzle a print file was sliced for the nozzle the printer says it has?

Two numbers: the size the file states (:func:`kiln.gcode.slicer_nozzle_diameters`)
and the size the printer reports as its setting
(:meth:`kiln.printers.base.PrinterAdapter.read_nozzle_setting`).  When both
can be read and they differ, one of them is wrong.  When either cannot be
read, nothing is claimed: ``unchecked`` is never ``match``.

One helper for every door -- the start gate, the pre-flight -- so no door
grows its own idea of what "differs" means.  Sends nothing to the printer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

#: The code a refused start carries.
MISMATCH_CODE = "NOZZLE_SIZE_MISMATCH"

#: Two sizes closer than this are the same size.
_SAME_SIZE_MM = 0.005


@dataclass(frozen=True)
class NozzleSizeCheck:
    """One comparison.

    :param status: ``"match"``, ``"differs"``, or ``"unchecked"`` (one side
        could not say; *why* names which).
    :param file_mm: The one size the file states, when it states one.
    :param printer_mm: The size the printer reports as its setting.
    :param held_by: Whose record the printer's figure is
        (:attr:`kiln.printers.base.NozzleSetting.held_by`).
    """

    status: str
    file_mm: float | None = None
    printer_mm: float | None = None
    held_by: str | None = None
    why: str | None = None

    @property
    def refuses(self) -> bool:
        """Whether a start is refused: the sizes differ, and the printer's
        figure is the machine's own setting."""
        return self.status == "differs" and self.held_by == "machine"

    def sentence(self, file_name: str = "") -> str:
        """The comparison in words, for a refusal or a pre-flight row."""
        name = file_name or "This file"
        if self.status == "match":
            return f"{name} was sliced for the {self.file_mm:g} mm nozzle the printer says it has."
        if self.status != "differs":
            return (
                f"Kiln could not compare the nozzle {name} was sliced for with the printer's: "
                f"{self.why or 'one of the two could not be read'}."
            )
        if not self.refuses:
            return (
                f"{name} was sliced for a {self.file_mm:g} mm nozzle, and the printer profile kept by "
                f"the software driving this printer says {self.printer_mm:g} mm. That profile is not "
                "the printer's own setting, so Kiln does not refuse the start; check which is right."
            )
        return (
            f"{name} was sliced for a {self.file_mm:g} mm nozzle, and this printer's own setting says a "
            f"{self.printer_mm:g} mm nozzle is fitted. One of the two is wrong, and Kiln does not start a "
            "print while they disagree: plastic laid out for one nozzle size comes out the wrong width "
            f"through another. If a {self.printer_mm:g} mm nozzle is fitted, slice the part again for "
            f"{self.printer_mm:g} mm; if a {self.file_mm:g} mm one is, correct the nozzle setting on the printer."
        )

    def ways_on(self) -> list[str]:
        """What a person can do about sizes that differ."""
        return [
            f"Slice the part again for a {self.printer_mm:g} mm nozzle, if that is the one fitted.",
            f"Correct the nozzle setting on the printer, if a {self.file_mm:g} mm nozzle is the one fitted.",
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "file_mm": self.file_mm,
            "printer_mm": self.printer_mm,
            "held_by": self.held_by,
            "why": self.why,
        }


@dataclass(frozen=True)
class SideNozzleCheck(NozzleSizeCheck):
    """The comparison on a printer with a nozzle on its left and one, or a
    rack of them, on its right: what the file asks of each side it prints
    from against what that side has.

    :param side: The side that differs, ``"left"`` or ``"right"``.
    :param fitted_mm: Every size that side has.
    :param asked: ``(side, size)`` for each nozzle size the file prints with.
    :param rack: The side that differs is a rack of nozzles.
    """

    side: str | None = None
    fitted_mm: tuple[float, ...] = ()
    asked: tuple[tuple[str, float], ...] = ()
    rack: bool = False

    def sentence(self, file_name: str = "") -> str:
        name = file_name or "This file"
        if self.status == "match":
            has = " and ".join(f"{size:g} mm on the {side}" for side, size in self.asked)
            return f"{name} was sliced for nozzles the printer says it has: {has}."
        if self.status != "differs":
            return super().sentence(file_name)
        wrong = "plastic laid out for one nozzle size comes out the wrong width through another."
        if not self.rack:
            return (
                f"{name} prints from the {self.side} nozzle and was sliced for a {self.file_mm:g} mm one, and this "
                f"printer's own setting says its {self.side} nozzle is {self.printer_mm:g} mm. One of the two is wrong, and "
                f"Kiln does not start a print while they disagree: {wrong} If the {self.side} nozzle is "
                f"{self.printer_mm:g} mm, slice the part again for {self.printer_mm:g} mm; if it is "
                f"{self.file_mm:g} mm, correct the nozzle setting on the printer."
            )
        return (
            f"{name} prints from the right side and was sliced for a {self.file_mm:g} mm nozzle, and this printer "
            f"says it has none of that size there, only {self._has()}. Kiln does not start it: {wrong} Put a "
            f"{self.file_mm:g} mm nozzle on the rack, or slice the part again for a size the printer has."
        )

    def ways_on(self) -> list[str]:
        if not self.rack:
            return super().ways_on()
        return [
            f"Put a {self.file_mm:g} mm nozzle on the rack.",
            f"Slice the part again for a nozzle size the right side has: {self._has()}.",
        ]

    def _has(self) -> str:
        return " and ".join(f"{size:g} mm" for size in self.fitted_mm)

    def to_dict(self) -> dict[str, Any]:
        return {**super().to_dict(), "side": self.side, "fitted_mm": list(self.fitted_mm)}


def _sizes_in(lines: list[str] | None) -> set[float]:
    from kiln.gcode import slicer_nozzle_diameters

    if not lines:
        return set()
    return {round(size, 3) for statement in slicer_nozzle_diameters("\n".join(lines)) for size in statement}


def _plate_sizes(job_path: str, plate_number: int | None) -> list[set[float]]:
    """The nozzle sizes each plate that may print states, one set per plate.

    With *plate_number* named, that plate alone.  With none named, or one
    the file does not hold, every plate of a sliced 3MF: which one prints is
    not known, so each is checked."""
    from kiln.file_metadata import every_plate_gcode_lines, plate_of_print, printed_gcode_lines

    if plate_number is not None and plate_of_print(job_path, plate_number) is not None:
        return [_sizes_in(printed_gcode_lines(job_path, plate_number))]
    # No plate named, or the one named is not one the file holds by the
    # name the printer asks for: every plate is checked, never none.
    return [_sizes_in(lines) for lines in every_plate_gcode_lines(job_path) or []]


def _stated_sizes(job_path: str, plate_number: int | None = None) -> set[float]:
    """Every distinct nozzle size the plates of *job_path* that may print state."""
    return set().union(*_plate_sizes(job_path, plate_number))


def file_nozzle_mm(job_path: str, plate_number: int | None = None) -> float | None:
    """The one nozzle size the file at *job_path* was sliced for, or ``None``
    when it states none (a mesh, a slicer that writes no such line) or more
    than one (a multi-nozzle slice, or plates sliced for different sizes)."""
    sizes = _stated_sizes(job_path, plate_number)
    return next(iter(sizes)) if len(sizes) == 1 else None


def check_nozzle_size(adapter: Any, job_path: str, plate_number: int | None = None) -> NozzleSizeCheck:
    """Compare the plate of *job_path* that prints with *adapter*'s own
    nozzle setting.

    *plate_number* names the plate printed.  With none named, every plate
    of a sliced 3MF is compared and the first that differs answers, so a
    plate that would be refused is never passed because it was not the one
    read.

    ``unchecked`` whenever either side cannot say -- the plate states no one
    size, the backend has no nozzle setting, the read failed or ran past its
    deadline, or the printer's last report is older than its own freshness
    budget.  Never raises.
    """
    rack = _says_so(adapter, "keeps_a_hotend_rack")
    if rack or _says_so(adapter, "_has_a_nozzle_on_each_side"):
        each = _check_each_side(adapter, job_path, plate_number, rack=rack)
        if each is not None:
            return each
    try:
        plates = _plate_sizes(job_path, plate_number)
    except Exception:  # noqa: BLE001 -- a file that cannot be read states nothing
        logger.debug("nozzle size: file unreadable", exc_info=True)
        plates = []
    singles = [next(iter(sizes)) for sizes in plates if len(sizes) == 1]
    if not plates or len(singles) != len(plates):
        several = any(len(sizes) > 1 for sizes in plates)
        return NozzleSizeCheck(
            "unchecked",
            why="the file states more than one nozzle size" if several else "the file states no nozzle size",
        )
    file_mm = singles[0]

    setting, why = _own_setting(adapter)
    if setting is None:
        return NozzleSizeCheck("unchecked", file_mm=file_mm, why=why)
    printer_mm = float(setting.diameter_mm)
    # The file doesn't say which nozzle it prints from: with two, it is compared with both.
    sides = list(setting.by_side.values()) if setting.by_side else [(printer_mm,)]
    fitted = [mm for sizes in sides for mm in sizes]
    differing = next((size for size in singles if all(abs(mm - size) >= _SAME_SIZE_MM for mm in fitted)), None)
    if not all(sides) or (differing is None and any(abs(mm - fitted[0]) >= _SAME_SIZE_MM for mm in fitted)):
        return NozzleSizeCheck(
            "unchecked", file_mm=file_mm, why="the file doesn't say which of the printer's nozzles it prints from",
        )
    if differing is None:
        return NozzleSizeCheck("match", file_mm=file_mm, printer_mm=printer_mm, held_by=setting.held_by)
    return NozzleSizeCheck("differs", file_mm=differing, printer_mm=printer_mm, held_by=setting.held_by)


def _says_so(adapter: Any, name: str) -> bool:
    """Whether *adapter* has the method *name* and it answers ``True``."""
    said = getattr(adapter, name, None)
    return callable(said) and said() is True


def _own_setting(adapter: Any) -> tuple[Any, str | None]:
    """``(the printer's own nozzle setting, None)``, or ``(None, why)`` when
    it can't be read, names no size, or is too old to rely on."""
    from kiln.printers.base import NozzleSetting

    try:
        from kiln.printer_nozzle_reading import read_setting

        setting = read_setting(adapter)
    except Exception:  # noqa: BLE001 -- a read that fails is a read that did not happen
        logger.debug("nozzle size: printer read failed", exc_info=True)
        return None, "the printer could not be asked for its nozzle setting"
    if not isinstance(setting, NozzleSetting) or setting.diameter_mm is None:
        return None, "this printer reports no nozzle size"
    if (
        setting.age_seconds is not None
        and setting.stale_after_seconds is not None
        and setting.age_seconds > setting.stale_after_seconds
    ):
        return None, "the printer's last report is too old to rely on"
    return setting, None


def _check_each_side(adapter: Any, job_path: str, plate_number: int | None, *, rack: bool) -> SideNozzleCheck | None:
    """:func:`check_nozzle_size` on a printer with a nozzle on each side, or a
    *rack* of them on its right: every side each plate that may print lays
    plastic from, against that side.  ``None``, without a rack, when the file
    doesn't say a side or the printer lists no nozzle by side."""
    from kiln.file_metadata import plate_of_print
    from kiln.printers.bambu_nozzle_plan import RIGHT, SIDE_NAMES, sizes_of_file

    named = plate_number is not None and plate_of_print(job_path, plate_number) is not None
    plates = [plate_number] if named else _plate_numbers(job_path)
    asked = [sizes_of_file(job_path, plate) for plate in plates]
    if not asked or not all(asked):
        return SideNozzleCheck(
            "unchecked", why="the file doesn't say which side of the printer it prints from and for what nozzle size",
        ) if rack else None
    setting, why = _own_setting(adapter)
    if setting is None:
        return SideNozzleCheck("unchecked", why=why)
    if setting.by_side is None and not rack:
        return None
    pairs = sorted({(side, size) for sizes in asked for side, each in sizes.items() for size in each})
    one = pairs[0][1] if len({size for _side, size in pairs}) == 1 else None
    for side, size in pairs:
        fitted = (setting.by_side or {}).get(side) or ()
        if not fitted:
            return SideNozzleCheck(
                "unchecked", file_mm=one, why=f"the printer reports no nozzle size for its {SIDE_NAMES[side]} side",
            )
        if all(abs(has - size) >= _SAME_SIZE_MM for has in fitted):
            return SideNozzleCheck(
                "differs", file_mm=size, printer_mm=fitted[0] if len(fitted) == 1 else None, held_by=setting.held_by,
                side=SIDE_NAMES[side], fitted_mm=fitted, rack=rack and side == RIGHT,
            )
    return SideNozzleCheck(
        "match", file_mm=one, printer_mm=one, held_by=setting.held_by,
        asked=tuple((SIDE_NAMES[side], size) for side, size in pairs),
    )


def _plate_numbers(job_path: str) -> list[int]:
    """The plates of the sliced file at *job_path*; empty when it can't be read."""
    from kiln.gcode_metadata import plate_gcode_members
    from kiln.untrusted_zip import UntrustedZipFile

    if not str(job_path).lower().endswith(".3mf"):
        return [1]
    try:
        with UntrustedZipFile(job_path) as zf:
            return [number for number, _member in plate_gcode_members(zf)]
    except Exception:  # noqa: BLE001 -- a file that cannot be read has no plate
        logger.debug("nozzle size: plates not read", exc_info=True)
        return []


#: The code a start nobody asked for carries when its file was sliced for
#: another nozzle size than the one on record for the printer.
RECORDED_DIFFERS_CODE = "NOZZLE_ON_RECORD_DIFFERS"


def nozzle_of_job(file_name: str | None, local_copy: str | None = None) -> float | None:
    """The one nozzle size a print was sliced for: a copy of it on this
    computer, else the file itself when it is here, else the copy Kiln sliced
    under that name.  ``None`` when none of them states one size."""
    import os

    paths = [local_copy]
    if file_name and os.path.isfile(str(file_name)):
        paths.append(str(file_name))
    try:
        from kiln.monitor_twin import sliced_entry_for

        entry = sliced_entry_for(str(file_name or "")) or {}
    except Exception:  # noqa: BLE001
        entry = {}
    paths.extend(entry.get(key) for key in ("wrapped", "output"))
    for path in paths:
        if isinstance(path, str) and path and os.path.isfile(path):
            try:
                found = file_nozzle_mm(path)
            except Exception:  # noqa: BLE001 -- a file that cannot be read states nothing
                found = None
            if found is not None:
                return found
    return None


def recorded_size_refusal(
    adapter: Any, file_name: str, local_copy: str | None, a_person_asked: bool,
) -> dict[str, str] | None:
    """The refusal for a start no person asked for in the call making it, of
    a file sliced for another nozzle size than the one recorded for the
    printer; ``None`` otherwise.  A record that cannot be read, and a file
    that states no one size, refuse nothing."""
    if a_person_asked:
        return None
    try:
        name = getattr(adapter, "_kiln_registered_name", None) or None
        if not name:
            return None
        file_mm = nozzle_of_job(file_name, local_copy)
        if file_mm is None:
            return None
        from kiln._pro_nozzle_bridge import consult_recorded_nozzle

        record = consult_recorded_nozzle(name)
        recorded = record.get("diameter_mm") if isinstance(record, dict) else None
        if not isinstance(recorded, (int, float)) or recorded <= 0:
            return None
        if abs(float(recorded) - file_mm) < _SAME_SIZE_MM:
            return None
        from kiln.quoted_text import fence

        base = str(file_name or "").replace("\\", "/").rsplit("/", 1)[-1]
        shown = fence(base) if base else "this print"
        return {
            "reason": (
                f"{name} has a {float(recorded):g} mm nozzle on record, and {shown} was sliced for a "
                f"{file_mm:g} mm nozzle, so Kiln did not start it without you. Slice it again for the "
                f"{float(recorded):g} mm nozzle; if the nozzle was changed, record the new one with "
                "`set_nozzle_state`; or start the print yourself."
            ),
            "code": RECORDED_DIFFERS_CODE,
        }
    except Exception:  # noqa: BLE001 -- a check that cannot run refuses nothing
        logger.debug("recorded nozzle check not run", exc_info=True)
        return None


__all__ = [
    "MISMATCH_CODE",
    "RECORDED_DIFFERS_CODE",
    "NozzleSizeCheck",
    "SideNozzleCheck",
    "check_nozzle_size",
    "file_nozzle_mm",
    "nozzle_of_job",
    "recorded_size_refusal",
]
