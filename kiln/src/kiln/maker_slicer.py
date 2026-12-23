"""The slicer a slice for more than one nozzle is made with, and the
printer's own routines a slice carries.

A printer's nozzle record names its maker's slicer (``maker_slicer``).  For
one slice this module answers which installed slicer makes it
(:func:`slicer_for_several_nozzles`, whose :class:`SeveralNozzleSlicer` names
the slicer and its version for the slice's record), or why none can, in one
sentence; whether that slicer is ready on this computer, without slicing
(:func:`ready_for`); and where a person gets it (:func:`install_words`).  It
also writes the settings file and the plate a slicer of PrusaSlicer's kind is
handed (:func:`several_nozzle_profile`, :func:`with_tower_position`).

A slice for one nozzle is printed in Kiln's own print package.  It carries
the routines the record names for such a print when the maker's slicer is
the one making it, read by the same reader (:func:`slicer_for_layer_routines`);
Kiln never changes slicer for them.

Every slice door reaches this through :func:`kiln.slicer.slice_file`.  What a
slice does when the maker's slicer cannot make it -- one nozzle instead, or a
refusal -- is decided in :func:`_miss` alone.  A record that names no slicer
Kiln knows is refused (:func:`named_slicer`).  Kiln never installs a slicer:
it names the maker's page and, on a Mac with Homebrew, the command.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import sys
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from kiln.slicer_choice import ask_again_with, said_name
from kiln.untrusted_zip import open_untrusted_zip

logger = logging.getLogger(__name__)

#: The refusal's code at every door.
NEEDS_MAKER_SLICER = "MULTI_NOZZLE_NEEDS_MAKER_SLICER"
#: The code of a print that uses more filaments than the printer has tools.
MORE_FILAMENTS_THAN_TOOLS = "MORE_FILAMENTS_THAN_NOZZLES"


@dataclass(frozen=True)
class _Known:
    """A slicer a record can name: what people call it, the words its binary
    or version banner carries, where it is downloaded, its Homebrew cask,
    when it has one, and how it keeps its makers' settings: the kind of file
    (``ini`` or ``json``) and the folder of the person's own settings it
    keeps newer copies in (``(application, folder)``).  ``version``, when
    set, is the one Kiln asks the person to install, and ``download`` is
    then that version's page."""

    said: str
    marks: tuple[str, ...]
    download: str
    cask: str | None
    bundle: str
    own_copies: tuple[str, str]
    version: str | None = None

    @property
    def to_get(self) -> str:
        """What a person installs, by name."""
        return f"{self.said} {self.version}" if self.version else self.said


_KNOWN: dict[str, _Known] = {
    "bambu_studio": _Known(
        "Bambu Studio", ("bambu",), "bambulab.com/download/studio", "bambu-studio", "json", ("BambuStudio", "system"),
    ),
    "prusaslicer": _Known(
        "PrusaSlicer", ("prusaslicer", "prusa-slicer"), "prusa3d.com/p/prusaslicer", "prusaslicer", "ini",
        ("PrusaSlicer", "vendor"),
    ),
    "orcaslicer": _Known(
        "OrcaSlicer", ("orca",), "github.com/OrcaSlicer/OrcaSlicer/releases/tag/v2.3.2", None, "json",
        ("OrcaSlicer", "system"), version="2.3.2",
    ),
}

#: What a person does about a :class:`Miss`.
INSTALL = "install"
UPDATE = "update"
#: The maker's slicer is installed and another slicer made the slice.
USE = "use"


@dataclass(frozen=True)
class Miss:
    """Why the maker's slicer cannot make a slice on this computer, or did
    not: ``slicer`` is the record's word for it, ``need`` :data:`INSTALL`,
    :data:`UPDATE` or :data:`USE` (slicing with it, at ``path``, is the
    fix), or ``None`` when nothing the person does fixes it; ``have`` the
    version installed and ``floor`` the oldest Kiln accepts, when known;
    ``why`` the clause saying what is wrong, when there is one, and ``fix``
    what the person does about it when that is not getting the slicer."""

    slicer: str
    need: str | None
    have: str | None = None
    floor: str | None = None
    why: str | None = None
    path: str | None = None
    fix: str | None = None

    @property
    def said(self) -> str:
        """The slicer's name, as people call it."""
        return _KNOWN[self.slicer].said

    @property
    def to_get(self) -> str:
        """What a person installs, by name: the slicer, or one version of it."""
        return _KNOWN[self.slicer].to_get

    @property
    def updates(self) -> bool:
        """Whether updating the slicer is the fix.  One whose newest version
        Kiln cannot read is installed in the version it can."""
        return self.need == UPDATE and _KNOWN[self.slicer].version is None

_VERSION = re.compile(r"\d+(?:\.\d+)+")
#: A routine's setting name: lowercase words ending in ``gcode``.
_ROUTINE_KEY = re.compile(r"[a-z][a-z0-9_]*_gcode")
_SECTION = re.compile(r"^\[(.+)\]\s*$")

#: The member of a 3MF PrusaSlicer reads the purge tower's place from.
_TOWER_MEMBER = "Metadata/Prusa_Slicer_wipe_tower_information.xml"
#: The side of the square kept clear for the purge tower when the settings
#: state no width, in mm: the slicer's own default width.
TOWER_SQUARE_MM = 60.0


@dataclass(frozen=True)
class SeveralNozzleSlicer:
    """The maker's slicer chosen for a slice for more than one nozzle, or
    making a slice for one nozzle with the printer's own routines.

    ``sliced_with`` names it for the slice's result and the sliced file's
    record: ``slicer`` (the record's own word for it), ``name``, ``version``,
    and, when routines were read from its files, ``profile`` and
    ``profile_version``.  ``routines`` maps each routine's setting name to
    its text as the slicer's file gives it.
    """

    info: Any
    sliced_with: dict[str, Any]
    routines: dict[str, str] = field(default_factory=dict)


def _numbers(version: Any) -> tuple[int, ...] | None:
    """*version* as numbers to compare (``"PrusaSlicer-2.9.4"`` is
    ``(2, 9, 4)``), or ``None`` when it holds none."""
    found = _VERSION.search(str(version or ""))
    return tuple(int(part) for part in found.group(0).split(".")) if found else None


def _older(version: Any, floor: Any) -> bool:
    """Whether *version* is known to be older than *floor*.  A version or a
    floor that cannot be read is not known to be older."""
    have, need = _numbers(version), _numbers(floor)
    if have is None or need is None:
        return False
    width = max(len(have), len(need))
    return have + (0,) * (width - len(have)) < need + (0,) * (width - len(need))


def named_slicer(nozzles: Any) -> dict[str, Any]:
    """What the nozzle record *nozzles* says of its maker's slicer:
    ``{"name", "min_version", "routines"}``.

    Raises :class:`kiln.slicer.NozzleMapError` (:data:`NEEDS_MAKER_SLICER`)
    when the record names no slicer, or one Kiln does not know: no slice for
    more than one nozzle is made with a slicer the record does not name."""
    raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
    if not isinstance(raw, Mapping) or raw.get("name") not in _KNOWN:
        from kiln.slicer import NozzleMapError

        raise NozzleMapError(
            "This print is for more than one nozzle, and this printer's record does not name "
            "the slicer that makes such a print, so nothing was sliced.",
            code=NEEDS_MAKER_SLICER,
        )
    routines = raw.get("routines")
    return {
        "name": raw["name"],
        "min_version": raw.get("min_version") if isinstance(raw.get("min_version"), str) else None,
        "routines": dict(routines) if isinstance(routines, Mapping) else None,
    }


def is_slicer(slicer_id: str, info: Any) -> bool:
    """Whether the installed slicer *info* is the one called *slicer_id*,
    by its name or its version banner."""
    seen = f"{getattr(info, 'name', '') or ''} {os.path.basename(getattr(info, 'path', '') or '')}".lower()
    banner = str(getattr(info, "version", "") or "").lower()
    return any(mark in seen or mark in banner for mark in _KNOWN[slicer_id].marks)


def named_by(nozzles: Any, info: Any) -> bool:
    """Whether the installed slicer *info* is the maker's slicer the nozzle
    record *nozzles* names."""
    raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
    slicer_id = raw.get("name") if isinstance(raw, Mapping) else None
    return slicer_id in _KNOWN and is_slicer(slicer_id, info)


def changes_filament_by_itself(nozzles: Any) -> bool:
    """Whether the nozzle record *nozzles* names what a print of several
    filaments takes (:data:`SEVERAL_FILAMENTS`): a printer that changes
    filament by itself when its filament changer is fitted."""
    raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
    routines = raw.get("routines") if isinstance(raw, Mapping) else None
    return isinstance(routines, Mapping) and isinstance(routines.get(SEVERAL_FILAMENTS), Mapping)


def _find(slicer_id: str) -> Any | None:
    """The installed slicer called *slicer_id*, from the places
    :func:`kiln.slicer.find_slicer` looks; ``None`` quietly.  Its version is
    read only where one is needed (:func:`_version_miss`), never by starting
    it here."""
    from kiln import slicer as _slicer

    for path in _slicer.installed_slicer_paths():
        info = _slicer.SlicerInfo(path=path, name=_slicer.slicer_name(path))
        if is_slicer(slicer_id, info):
            return info
    return None


def _miss(slicer_id: str, why: str, *, need: str | None = None, have: str | None = None,
          floor: str | None = None, fix: str | None = None) -> Exception:
    """What a slice for more than one nozzle does when the slicer *slicer_id*
    cannot make it here.  The one place that decides.

    With *need* (:data:`INSTALL` or :data:`UPDATE`: the maker's slicer is
    missing, or older than Kiln needs) the answer is
    :class:`kiln.slicer.OneNozzleInstead`: :func:`kiln.slicer.slice_file`
    slices the print for one nozzle and says so, and anywhere else it is the
    refusal its message says.  With none, the slice is refused: the sentence
    says *why*, names the slicer this printer's maker publishes, and says
    what to do (*fix*, or install or update it).
    """
    from kiln.slicer import NozzleMapError, OneNozzleInstead

    known = _KNOWN[slicer_id]
    get_it = f"install {known.to_get}" if known.version else "install or update it"
    remedy = fix or (
        f"{get_it} from {known.download} and slice again (kept somewhere else, name its program in "
        "`KILN_SLICER_PATH`)"
    )
    said = (
        f"This print is for more than one nozzle, and {why}, so nothing was sliced. "
        f"Kiln slices this printer for more than one nozzle with {known.said}: {remedy}."
    )
    if need is None:
        return NozzleMapError(said, code=NEEDS_MAKER_SLICER)
    return OneNozzleInstead(
        said, code=NEEDS_MAKER_SLICER, miss=Miss(slicer=slicer_id, need=need, have=have, floor=floor),
    )


def _version_miss(slicer_id: str, info: Any, floor: str | None) -> tuple[str | None, Miss | None]:
    """The version of the installed slicer *info*, as numbers joined by
    dots (``None`` when it cannot be read), and the :class:`Miss` when it
    is older than *floor*."""
    from kiln import slicer as _slicer

    version = getattr(info, "version", None) or _slicer._get_version(info.path)
    read = _numbers(version)
    shown = ".".join(str(part) for part in read) if read else None
    if floor and _older(version, floor):
        return shown, Miss(slicer=slicer_id, need=UPDATE, have=shown, floor=floor)
    return shown, None


def ready_for(nozzles: Any) -> Miss | None:
    """Whether the slicer the nozzle record *nozzles* names is installed on
    this computer and new enough to slice for more than one nozzle:
    ``None`` when it is, else the :class:`Miss`.  Reads no settings bundle
    and slices nothing.  A record that names no slicer raises as
    :func:`named_slicer` does."""
    named = named_slicer(nozzles)
    slicer_id, floor = named["name"], named["min_version"]
    info = _find(slicer_id)
    if info is None:
        return Miss(slicer=slicer_id, need=INSTALL, floor=floor)
    return _version_miss(slicer_id, info, floor)[1] if floor else None


def is_ready(nozzles: Any) -> bool:
    """Whether a slice for more than one nozzle of the record *nozzles* is
    made on this computer: :func:`ready_for` finds no miss.  A record that
    names no slicer Kiln knows, or a slicer that cannot be judged, is not
    ready.  Never raises."""
    try:
        return ready_for(nozzles) is None
    except Exception:  # noqa: BLE001 -- a slicer that cannot be judged is not ready
        return False


def install_words(miss: Miss) -> dict[str, str]:
    """Where a person gets the slicer *miss* names: ``download``, the
    maker's own page, on every computer; and on a Mac with Homebrew,
    ``command``, the line that installs it (or updates it, when Homebrew
    installed it).  Kiln runs neither: an agent may offer the command and
    runs it only on the person's yes."""
    known = _KNOWN[miss.slicer]
    words = {"download": known.download}
    command = _brew_command(known.cask, update=miss.need == UPDATE)
    if command:
        words["command"] = command
    return words


def _brew_command(cask: str | None, *, update: bool) -> str | None:
    """The Homebrew line for *cask* on this Mac, or ``None``: not a Mac, no
    Homebrew, no cask, or an update of a copy Homebrew did not install."""
    if not cask or sys.platform != "darwin":
        return None
    brew = shutil.which("brew")
    if not brew:
        return None
    if not update:
        return f"brew install --cask {cask}"
    caskroom = Path(brew).parent.parent / "Caskroom" / cask
    return f"brew upgrade --cask {cask}" if caskroom.is_dir() else None


def _nozzle_size(profile: str | None) -> str:
    """The first nozzle size the settings file *profile* states, as written
    there; empty when it states none."""
    if not profile or not os.path.isfile(profile):
        return ""
    from kiln.slicer import ini_to_settings

    try:
        return str(ini_to_settings(profile).get("nozzle_diameter", "")).split(",")[0].strip()
    except OSError:
        return ""


def slicer_for_several_nozzles(
    nozzles: Any, current: Any, *, chosen: bool, profile: str | None = None,
) -> SeveralNozzleSlicer:
    """The slicer that makes a slice for more than one nozzle of the printer
    whose record is *nozzles*.

    *current* is the slicer the slice would otherwise use, and *chosen* says
    the caller named it: a named slicer is never swapped for another.
    *profile* is the slice's settings file: its nozzle size picks the
    routines of a record that keeps them per size.

    Raises :class:`kiln.slicer.OneNozzleInstead` (:data:`NEEDS_MAKER_SLICER`)
    when the record's slicer is not installed or is older than the record
    accepts, or its settings bundle is; and
    :class:`kiln.slicer.NozzleMapError` (the same code) when the record
    names no slicer Kiln knows, the caller named another slicer while the
    record's is installed, or the record's slicer does not hold the
    printer's routines.
    """
    named = named_slicer(nozzles)
    slicer_id = named["name"]
    said = _KNOWN[slicer_id].said
    in_hand = said_name(current)
    info = current if is_slicer(slicer_id, current) else _find(slicer_id)
    if info is None:
        raise _miss(slicer_id, f"{in_hand} cannot slice that through Kiln and {said} is not installed", need=INSTALL)
    if info is not current and chosen:
        raise _miss(
            slicer_id, f"{in_hand} was named for it",
            fix=f"it is on this computer, so ask for this slice again with {said}",
        )
    shown, old = _version_miss(slicer_id, info, named["min_version"])
    if old is not None:
        raise _miss(
            slicer_id, f"the {said} installed is {shown}, older than the {old.floor} Kiln needs for it",
            need=UPDATE, have=shown, floor=old.floor,
        )
    sliced_with: dict[str, Any] = {"slicer": slicer_id, "name": said, "version": shown}
    routines: dict[str, str] = {}
    if named["routines"] is not None:
        try:
            routines, bundle, bundle_version = _maker_routines(
                info.path, named["routines"], slicer_id, _nozzle_size(profile), "keys",
            )
        except _Unready as unready:
            raise _miss(slicer_id, unready.why, need=unready.need) from None
        sliced_with.update({"profile": bundle, "profile_version": bundle_version})
    return SeveralNozzleSlicer(info=info, sliced_with=sliced_with, routines=routines)


def _one_nozzle_routines(
    nozzles: Any, current: Any, profile: str | None, which: str, *, filaments: int = 1,
) -> SeveralNozzleSlicer | Miss | None:
    """The routines the record *nozzles* lists under *which* for a slice for
    one nozzle, read from its maker's slicer when *current* is that slicer:
    what :func:`slicer_for_layer_routines` returns.  *filaments* is how many
    filaments the slice prints (:func:`_whole_file_asked`).  Never raises."""
    try:
        raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
        asked = _whole_file_asked(nozzles, filaments)
        if not isinstance(asked, Mapping) or asked.get(which) is None or raw.get("name") not in _KNOWN:
            return None
        slicer_id = raw["name"]
        if not is_slicer(slicer_id, current):
            installed = _find(slicer_id)
            if installed is None:
                return Miss(slicer=slicer_id, need=INSTALL)
            return Miss(slicer=slicer_id, need=USE, path=getattr(installed, "path", None))
        floor = raw.get("min_version") if isinstance(raw.get("min_version"), str) else None
        shown, old = _version_miss(slicer_id, current, floor)
        if old is not None:
            return old
        try:
            size = _nozzle_size(profile)
            routines, bundle, bundle_version = _maker_routines(current.path, asked, slicer_id, size, which)
            if which == "layer_keys" and asked.get(FILE_KEYS) is None:
                # Only the maker's routines this slice can carry are kept.
                named = {key for key in asked.get(MACHINE_KEYS) or () if isinstance(key, str)}
                if not named <= set(_machine_facts(current.path, asked, slicer_id, size)):
                    raise _Unready(
                        f"the {_KNOWN[slicer_id].said} installed does not state every setting this printer's routines read"
                    )
        except _Unready as unready:
            return Miss(slicer=slicer_id, need=unready.need, why=unready.why, fix=unready.fix)
        sliced_with = {
            "slicer": slicer_id, "name": _KNOWN[slicer_id].said, "version": shown,
            "profile": bundle, "profile_version": bundle_version,
        }
        return SeveralNozzleSlicer(info=current, sliced_with=sliced_with, routines=routines)
    except Exception:  # noqa: BLE001 -- a routine that cannot be judged is never worth a slice
        logger.debug("printer's own routines not judged", exc_info=True)
        return None

def slicer_for_layer_routines(
    nozzles: Any, current: Any, *, profile: str | None = None,
) -> SeveralNozzleSlicer | Miss | None:
    """The routines a slice for one nozzle of the printer whose record is
    *nozzles* carries, read from its maker's slicer.

    Such a slice is printed in Kiln's own print package, which writes its
    start, end and filament changes; the record's ``layer_keys`` name the
    maker's routines that run within the print.  They are read only when
    *current*, the slicer making the slice, is the maker's: Kiln never
    changes slicer for them.  *profile* is the slice's settings file, whose
    nozzle size picks the maker's preset.

    Returns the :class:`SeveralNozzleSlicer` carrying them; a :class:`Miss`
    when the slice is made without them (``need`` :data:`USE` when the
    maker's slicer is installed and another made the slice, :data:`INSTALL`
    when it is not installed, :data:`UPDATE` when it is older than the
    record accepts, else ``None`` with ``why``); ``None`` when the record
    names no such routines.  Never raises.
    """
    return _one_nozzle_routines(nozzles, current, profile, "layer_keys")


def layer_routine_machine_facts(nozzles: Any, slicer: Any, *, profile: str | None = None) -> dict[str, Any]:
    """The settings of the printer that the maker's routines within the
    print read (:func:`slicer_for_layer_routines`): what the record
    *nozzles* names for them (:data:`MACHINE_KEYS`), each as the maker's
    slicer *slicer* states it.  Empty when another slicer makes the slice,
    the record names none, or they cannot be read.  Never raises."""
    try:
        asked = _whole_file_asked(nozzles)
        if asked is None or asked.get("layer_keys") is None:
            return {}
        slicer_id = nozzles["maker_slicer"].get("name")
        if slicer_id not in _KNOWN or not is_slicer(slicer_id, slicer):
            return {}
        return _machine_facts(slicer.path, asked, slicer_id, _nozzle_size(profile))
    except Exception:  # noqa: BLE001 -- facts that cannot be read are facts not handed over
        logger.debug("maker's printer settings for its layer routines not read", exc_info=True)
        return {}


#: The record's list of the routines a print for one nozzle and one filament
#: carries when its maker's slicer writes the whole file.
FILE_KEYS = "file_keys"

#: The same list under a second key of the record
#: (:func:`maker_slicer_for_own_start`).
OWN_FILE_KEYS = "own_file_keys"

#: The record's key for the filament settings the maker's routines read: a
#: file the maker's slicer writes whole is handed them as the maker states
#: them for that filament on that printer.
FILAMENT_KEYS = "filament_keys"

#: The record's key for the settings of the printer itself that a file the
#: maker's slicer writes whole, or one that carries the maker's routines
#: within the print, is handed as the maker states them.
MACHINE_KEYS = "machine_keys"

#: The record's key for what a file the maker's slicer writes whole takes
#: when it prints more than one filament: lists under the record's own names
#: (:data:`FILE_KEYS`, :data:`FILAMENT_KEYS`, :data:`MACHINE_KEYS`), each read
#: along with the list of that name.
SEVERAL_FILAMENTS = "several_filaments"

#: The record's keys, under :data:`SEVERAL_FILAMENTS`, for the settings of
#: the print itself such a file is handed as the maker states them: their
#: names, and the maker's print preset they are read from.
PROCESS_KEYS = "process_keys"
PROCESS_PRESET = "process_preset"

#: The record's key for the settings a slice for more than one nozzle is
#: handed as the maker states them: lists under the record's own names
#: (:data:`FILAMENT_KEYS`, :data:`MACHINE_KEYS`).
SEVERAL_NOZZLES = "several_nozzles"

#: The filament setting that says which nozzles the maker lets a filament be
#: printed from: 1 for the first, 2 for the second, added up.
PRINTED_FROM = "filament_printable"

#: The record's names for the settings that list what a maker's preset keeps
#: a value for each of: one in a filament's, one or more side by side in a
#: printer's.  The served extras state the same settings for this printer.
FILAMENT_VARIANTS = "filament_variants"
MACHINE_VARIANTS = "machine_variants"

_SETTING_NAME = re.compile(r"[a-z][a-z0-9_]*")


def _whole_file_asked(nozzles: Any, filaments: int = 1) -> Mapping[str, Any] | None:
    """What the record *nozzles* names for a slice that prints *filaments*
    filaments; ``None`` when the record names no routines, or none for that
    many filaments."""
    raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
    asked = raw.get("routines") if isinstance(raw, Mapping) else None
    if isinstance(asked, Mapping) and asked.get(FILE_KEYS) is None and asked.get(OWN_FILE_KEYS) is not None:
        asked = {**asked, FILE_KEYS: asked[OWN_FILE_KEYS]}
    if not isinstance(asked, Mapping) or filaments < 2:
        return asked if isinstance(asked, Mapping) else None
    more = asked.get(SEVERAL_FILAMENTS)
    if not isinstance(more, Mapping) or asked.get(FILE_KEYS) is None and more.get(FILE_KEYS) is None:
        return None
    merged = dict(asked)
    for name in (FILE_KEYS, FILAMENT_KEYS, MACHINE_KEYS):
        base, added = asked.get(name), more.get(name)
        if isinstance(added, (list, tuple)):
            # A name both lists hold is asked for once.
            merged[name] = list(dict.fromkeys([*(base if isinstance(base, (list, tuple)) else ()), *added]))
    return merged


def slicer_for_file_routines(
    nozzles: Any, current: Any, *, profile: str | None = None, filaments: int = 1,
) -> SeveralNozzleSlicer | Miss | None:
    """The routines a slice for one nozzle carries when the slicer making it
    writes the whole file, read from the maker's slicer.

    The record's :data:`FILE_KEYS` name them: the routine the print opens
    with, the routine it ends with, or both; for a slice of more than one
    filament (*filaments*), those and the ones the record names for such a
    file (:data:`SEVERAL_FILAMENTS`).  They are read only when *current*,
    the slicer making the slice, is the maker's: Kiln never changes slicer
    for them, and a slice any other slicer makes keeps the start Kiln writes
    (:func:`kiln.slicer_profiles.start_floor`) and that slicer's own ending.
    Returns what :func:`slicer_for_layer_routines` does; ``None`` when the
    record names no such routines.  Never raises.
    """
    return _one_nozzle_routines(nozzles, current, profile, FILE_KEYS, filaments=filaments)


def maker_writes_whole_file(nozzles: Any, slicer_id: str, *, filaments: int = 1) -> bool:
    """Whether the record *nozzles* says a slice of *filaments* filaments
    made with the slicer *slicer_id* is one that slicer writes whole: it is
    the maker's slicer the record names, and the record names the routines
    the file opens or ends with (:data:`FILE_KEYS`; for more than one
    filament, :data:`SEVERAL_FILAMENTS` too).  Never raises."""
    raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
    asked = _whole_file_asked(nozzles, filaments)
    return isinstance(asked, Mapping) and asked.get(FILE_KEYS) is not None and raw.get("name") == slicer_id


def whole_file_filament_keys(nozzles: Any, slicer_id: str, *, filaments: int = 1) -> tuple[str, ...]:
    """The filament settings the record *nozzles* names for a file of
    *filaments* filaments the slicer *slicer_id* writes whole
    (:data:`FILAMENT_KEYS`); none when it writes no such file or the record
    names none.  Never raises."""
    if not maker_writes_whole_file(nozzles, slicer_id, filaments=filaments):
        return ()
    named = (_whole_file_asked(nozzles, filaments) or {}).get(FILAMENT_KEYS)
    return tuple(key for key in named if isinstance(key, str)) if isinstance(named, (list, tuple)) else ()


def whole_file_machine_facts(
    nozzles: Any, slicer: Any, *, profile: str | None = None, filaments: int = 1,
) -> dict[str, Any]:
    """The settings of the printer the record *nozzles* names for a file of
    *filaments* filaments the slicer *slicer* writes whole
    (:data:`MACHINE_KEYS`), each as that slicer's own settings for the
    printer state it.  Empty when it writes no such file, the record names
    none, or they cannot be read.  Never raises."""
    try:
        slicer_id = next((sid for sid in _KNOWN if is_slicer(sid, slicer)), None)
        if slicer_id is None or not maker_writes_whole_file(nozzles, slicer_id, filaments=filaments):
            return {}
        asked = _whole_file_asked(nozzles, filaments) or {}
        return _machine_facts(slicer.path, asked, slicer_id, _nozzle_size(profile))
    except Exception:  # noqa: BLE001 -- facts that cannot be read are facts not handed over
        logger.debug("maker's printer settings for the whole file not read", exc_info=True)
        return {}


def _several_nozzles_asked(nozzles: Any, slicer_id: str | None) -> dict[str, Any]:
    """What the record *nozzles* names for a slice for more than one nozzle
    that the slicer *slicer_id* makes (:data:`SEVERAL_NOZZLES`), with where
    that slicer keeps the printer's settings.  Empty for any other slicer,
    or a record that names nothing."""
    raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
    routines = raw.get("routines") if isinstance(raw, Mapping) else None
    named = routines.get(SEVERAL_NOZZLES) if isinstance(routines, Mapping) else None
    if slicer_id is None or not isinstance(named, Mapping) or raw.get("name") != slicer_id:
        return {}
    kept_at = {key: routines.get(key) for key in ("vendor", "preset", "min_profile_version")}
    names = (FILAMENT_KEYS, MACHINE_KEYS, FILAMENT_VARIANTS, MACHINE_VARIANTS)
    lists = {name: [key for key in named[name] if isinstance(key, str)] for name in names
             if isinstance(named.get(name), (list, tuple))}
    # With no word of what its values are kept for, none can be placed.
    if not (lists.get(FILAMENT_VARIANTS) and lists.get(MACHINE_VARIANTS)):
        return {}
    return {**kept_at, **lists}


def several_nozzle_filament_keys(nozzles: Any, slicer_id: str) -> tuple[str, ...]:
    """The filament settings to read of the maker's preset for a slice for
    more than one nozzle of the printer whose record is *nozzles*, made by
    the slicer *slicer_id* (:func:`at_nozzles` places them); none when the
    record names none.  Never raises."""
    asked = _several_nozzles_asked(nozzles, slicer_id)
    return (*asked[FILAMENT_KEYS], *asked[FILAMENT_VARIANTS]) if asked.get(FILAMENT_KEYS) else ()


def several_nozzle_machine_facts(nozzles: Any, slicer: Any, *, profile: str | None = None) -> dict[str, Any]:
    """The settings of the printer the record *nozzles* names for a slice for
    more than one nozzle the slicer *slicer* makes, each as that slicer's own
    settings for the printer state it, one kept per hotend variant as the
    values at the record's nozzles.  Empty when the record names none or they
    cannot be read.  Never raises."""
    try:
        slicer_id = next((sid for sid in _KNOWN if is_slicer(sid, slicer)), None)
        asked = _several_nozzles_asked(nozzles, slicer_id)
        if not asked.get(MACHINE_KEYS):
            return {}
        kept_for = asked[MACHINE_VARIANTS]
        asked[MACHINE_KEYS] = [*asked[MACHINE_KEYS], *kept_for]
        facts = _machine_facts(slicer.path, asked, slicer_id, _nozzle_size(profile))
        return _placed(facts, kept_for, nozzles, "machine")
    except Exception:  # noqa: BLE001 -- facts that cannot be read are facts not handed over
        logger.debug("maker's printer settings for several nozzles not read", exc_info=True)
        return {}


def at_nozzles(facts: Mapping[str, Any], nozzles: Any) -> dict[str, Any]:
    """A filament's *facts* (:attr:`MakerFilament.facts`) for a slice with the
    nozzle record *nozzles*: a setting its maker keeps per hotend variant as
    the values of the variants at the record's nozzles, in their order.  One
    with no value for a nozzle's variant is left out."""
    slicer_id = (nozzles.get("maker_slicer") or {}).get("name") if isinstance(nozzles, Mapping) else None
    kept_for = _several_nozzles_asked(nozzles, slicer_id).get(FILAMENT_VARIANTS)
    return _placed(facts, kept_for, nozzles, "filament") if kept_for else {}


def _placed(facts: Mapping[str, Any], kept_for: Sequence[str], nozzles: Any, preset: str) -> dict[str, Any]:
    """*facts* with each setting kept per variant cut to the values for the
    record *nozzles*' own: the settings *kept_for* say which is which, in the
    maker's facts and in the record's served extras for *preset*, and are not
    facts themselves."""
    extras = nozzles.get("preset_extras") if isinstance(nozzles, Mapping) else None
    served = extras.get(preset) if isinstance(extras, Mapping) else None
    theirs, ours = (
        list(zip(*lists, strict=False)) if all(isinstance(one, list) for one in lists) else None
        for lists in ([(where or {}).get(key) for key in kept_for] for where in (facts, served))
    )
    return _per_variant({key: value for key, value in facts.items() if key not in kept_for}, theirs, ours)


def _per_variant(settings: Mapping[str, Any], theirs: Any, ours: Any) -> dict[str, Any]:
    """*settings* with each list as long as *theirs*, the variants a maker
    keeps a value for, cut to its values for *ours*, the variants asked for.
    A list with no value for one of them is left out."""
    if not isinstance(theirs, list) or len(theirs) < 2:
        return dict(settings)
    at = [theirs.index(one) if one in theirs else None for one in ours or ()]
    out: dict[str, Any] = {}
    for key, value in settings.items():
        if not isinstance(value, list) or len(value) != len(theirs):
            out[key] = value
        elif at and None not in at:
            out[key] = [value[index] for index in at]
    return out


def sides_that_print(
    filament: str | None, printer: str | None, *, nozzle: Any = None, slicer: Any = None,
) -> tuple[str, ...]:
    """The nozzles of *printer* (Kiln's id for it, or its name) that its maker
    lets *filament* be printed from: ``"left"``, ``"right"`` or both.
    *filament* is a type (``TPU``) or a product's name (``Bambu TPU 95A HF``),
    whose own settings are read where the maker keeps some.

    Read from the settings the maker's slicer on this computer holds
    (:func:`maker_filament`), so it is empty when they do not say, for a
    printer with one nozzle, and with no such slicer here.  Never raises."""
    try:
        from kiln.printers.bambu_nozzle_plan import SIDE_NAMES
        from kiln.slicer_filament import slicer_type_name
        from kiln.slicer_profiles import roster_display_name

        named = " ".join(str(filament or "").split())
        name = roster_display_name(str(printer or "")) or printer
        maker = maker_filament(slicer_type_name(named) or named, name, nozzle=nozzle, slicer=slicer,
                               keys=(PRINTED_FROM,), product=named)
        if maker is None or maker.nozzles != len(SIDE_NAMES):
            return ()
        return tuple(SIDE_NAMES[one] for one in nozzles_allowed(maker, maker.nozzles))
    except Exception:  # noqa: BLE001 -- sides that cannot be read are sides not known
        logger.debug("the nozzles a filament may be printed from were not read", exc_info=True)
        return ()


def nozzles_allowed(maker: MakerFilament | None, positions: int) -> tuple[int, ...]:
    """Which of *positions* nozzles, numbered from 1, the maker lets its
    filament *maker* be printed from (:data:`PRINTED_FROM` among its facts);
    empty when that is not known."""
    stated = _number((maker.facts if maker is not None else {}).get(PRINTED_FROM))
    if stated is None or stated != int(stated):
        return ()
    return tuple(one for one in range(1, positions + 1) if int(stated) >> (one - 1) & 1)


def _machine_facts(slicer_path: str, asked: Mapping[str, Any], slicer_id: str, nozzle_size: str) -> dict[str, Any]:
    """The settings of the printer *asked* names (:data:`MACHINE_KEYS`) that
    the maker's preset states, and what it states.  Raises :class:`_Unready`."""
    keys = asked.get(MACHINE_KEYS)
    if not isinstance(keys, (list, tuple)):
        return {}
    resolved, _vendor, _shown = _maker_printer_preset(slicer_path, asked, slicer_id, nozzle_size)
    return {
        key: resolved[key] for key in keys
        if isinstance(key, str) and _SETTING_NAME.fullmatch(key) and not key.endswith("_gcode")
        and (isinstance(resolved.get(key), str)
             or isinstance(resolved.get(key), list) and all(isinstance(v, str) for v in resolved[key]))
    }


def whole_file_process_facts(nozzles: Any, slicer: Any, *, filaments: int = 1) -> dict[str, Any]:
    """The settings of the print the record *nozzles* names for a file of
    more than one filament the slicer *slicer* writes whole
    (:data:`PROCESS_KEYS`), each as that slicer's own print preset
    (:data:`PROCESS_PRESET`) states it.  Empty for any other slice, when the
    record names none, or when they cannot be read.  Never raises."""
    try:
        slicer_id = next((sid for sid in _KNOWN if is_slicer(sid, slicer)), None)
        if filaments < 2 or slicer_id is None or not maker_writes_whole_file(nozzles, slicer_id, filaments=filaments):
            return {}
        asked = nozzles["maker_slicer"]["routines"]
        more = asked[SEVERAL_FILAMENTS]
        keys, preset, vendor = more.get(PROCESS_KEYS), more.get(PROCESS_PRESET), asked.get("vendor")
        if not (isinstance(keys, (list, tuple)) and isinstance(preset, str) and isinstance(vendor, str)):
            return {}
        bundle = _maker_bundles(slicer.path, slicer_id).get(vendor)
        if bundle is None:
            return {}
        resolved = _resolve_in([bundle], "processes", preset)
        return {
            key: resolved[key] for key in keys
            if isinstance(key, str) and _SETTING_NAME.fullmatch(key) and not key.endswith("_gcode")
            and isinstance(resolved.get(key), str)
        }
    except Exception:  # noqa: BLE001 -- facts that cannot be read are facts not handed over
        logger.debug("maker's print settings for the whole file not read", exc_info=True)
        return {}


def _states_every_setting(nozzles: Any, slicer: Any, profile: str | None, filaments: int) -> bool:
    """Whether the maker's slicer *slicer* states every setting of the
    printer and of the print the record *nozzles* names for a file of
    *filaments* filaments."""
    asked = _whole_file_asked(nozzles, filaments) or {}
    more = asked.get(SEVERAL_FILAMENTS)
    machine = [key for key in asked.get(MACHINE_KEYS) or () if isinstance(key, str)]
    process = [key for key in (more.get(PROCESS_KEYS) if isinstance(more, Mapping) else None) or () if isinstance(key, str)]
    return (
        set(machine) <= set(whole_file_machine_facts(nozzles, slicer, profile=profile, filaments=filaments))
        and set(process) <= set(whole_file_process_facts(nozzles, slicer, filaments=filaments))
    )


def own_start_from_maker(nozzles: Any, printer: str | None) -> bool:
    """Whether a slice for *printer* has to be one its maker's slicer writes
    whole: Kiln holds no start of that printer's own, and its record names
    the routines its maker's slicer writes the file with.  Never raises."""
    try:
        from kiln.printers.bambu_3mf import holds_own_sequences

        raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
        name = raw.get("name") if isinstance(raw, Mapping) else None
        if name not in _KNOWN or not maker_writes_whole_file(nozzles, name):
            return False
        return holds_own_sequences(printer) is False
    except Exception:  # noqa: BLE001 -- a record that cannot be judged is not the maker's whole file
        logger.debug("maker's whole file for the printer not judged", exc_info=True)
        return False


#: The setting a caller states a start or an end of their own under, by the
#: maker's name for that routine.
_STATED_AS = {"machine_start_gcode": "start_gcode", "machine_end_gcode": "end_gcode"}


def routines_stated(profile: str | None) -> frozenset[str]:
    """The maker's names for the routines the settings file *profile* carries
    a caller's own of."""
    from kiln.slicer import ini_to_settings
    from kiln.slicer_profiles import profile_origin

    stated = profile_origin(profile).stated & set(_STATED_AS.values())
    if not stated or not profile:
        return frozenset()
    settings = ini_to_settings(profile)
    return frozenset(key for key, name in _STATED_AS.items() if name in stated and str(settings.get(name) or "").strip())


def keeping_stated(
    named: SeveralNozzleSlicer, *, printer: str | None, profile: str | None, filaments: int = 1,
) -> SeveralNozzleSlicer | None:
    """*named* without the routines the caller stated their own of in the
    settings file *profile*: a routine somebody chose is theirs.  ``None``
    when none of the maker's are carried."""
    from kiln.printers.bambu_3mf import holds_own_sequences

    if holds_own_sequences(printer) is not None or not (stated := routines_stated(profile)):
        return named
    if filaments < 2:
        return None
    return replace(named, routines={key: text for key, text in named.routines.items() if key not in stated})


def maker_slicer_for_own_start(
    nozzles: Any, current: Any, *, printer: str | None, profile: str | None = None, theirs: bool = False,
) -> Any | None:
    """The installed maker's slicer a slice for *printer* is made with in
    place of *current*, when the printer's record calls for it.  *profile* is
    the slice's settings file, and *theirs* says *current* is the person's
    own default.  ``None`` when *current* already is that slicer, it is not
    installed, or none is called for.  Never raises."""
    try:
        raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
        name = raw.get("name") if isinstance(raw, Mapping) else None
        if name not in _KNOWN or is_slicer(name, current):
            return None
        if own_start_from_maker(nozzles, printer):
            return _find(name)
        routines = raw.get("routines")
        if theirs or not isinstance(routines, Mapping) or routines.get(OWN_FILE_KEYS) is None or routines_stated(profile):
            return None
        found = _find(name)
        read = slicer_for_file_routines(nozzles, found, profile=profile) if found is not None else None
        return None if read is None or isinstance(read, Miss) else found
    except Exception:  # noqa: BLE001 -- a slicer that cannot be judged is never swapped in
        logger.debug("maker's slicer for the printer's own start not judged", exc_info=True)
        return None


#: A start that calls for the print's first filament by number (``T[initial_tool]``).
_CALLS_FOR_ITS_FILAMENT = re.compile(r"(?m)^[ \t]*T[\[{\d]")


def will_name_its_filament(
    printer: str | None, slicer_path: str | None = None, *, printer_name: str | None = None,
) -> bool | None:
    """Whether the file of a print in one filament for the model *printer*,
    not sliced yet, will call for that filament by number.  The slicer
    *slicer_path* names makes it, else the one a slice naming none takes, for
    the printer Kiln calls *printer_name*.  ``None`` when it could not be told
    without starting an unknown slicer.  Never raises."""
    try:
        from kiln import slicer_choice
        from kiln.printer_profile_ids import map_printer_hint_to_profile_id
        from kiln.slicer import find_slicer
        from kiln.slicer_profiles import nozzle_record_of, resolve_slicer_profile

        if slicer_path is not None:
            # One Kiln does not find on this computer raises, and is not started.
            slicer_path = slicer_choice.look_up(str(slicer_path)).path
        printer = map_printer_hint_to_profile_id(printer) or printer
        profile = resolve_slicer_profile(printer, printer_name=printer_name)
        record, current = nozzle_record_of(profile), find_slicer(slicer_path)
        choice = slicer_choice.why(slicer_path, current)
        if choice.why != slicer_choice.NAMED:
            current = maker_slicer_for_own_start(
                record, current, printer=printer, profile=profile, theirs=choice.theirs,
            ) or current
        read = slicer_for_file_routines(record, current, profile=profile)
        if read is None or isinstance(read, Miss):
            return False
        return bool(_CALLS_FOR_ITS_FILAMENT.search(read.routines.get("machine_start_gcode", "")))
    except Exception:  # noqa: BLE001 -- a slice that cannot be foreseen is not spoken of
        logger.debug("whether a print names its filament was not read", exc_info=True)
        return None


def slicer_for_several_filaments(
    nozzles: Any, current: Any, *, chosen: bool, profile: str | None = None, filaments: int = 2,
    printer: str | None = None, colors: int | None = None,
) -> SeveralNozzleSlicer | None:
    """The maker's slicer that writes, whole, a print of *filaments*
    filaments for the printer whose record is *nozzles*, with the routines
    the record names for such a file (:data:`SEVERAL_FILAMENTS`).

    ``None`` when the record names none and Kiln holds a start of the
    printer's own: the slice is made as any other.  *current* is the slicer
    the slice would otherwise use, and *chosen* says the caller named it: a
    named slicer is never swapped for another.  *profile* is the slice's
    settings file, whose nozzle size picks the maker's preset.  *colors* is
    how many filaments the print uses (*filaments* when not given).

    Raises :class:`kiln.slicer.NozzleMapError` (``MORE_FILAMENTS_THAN_NOZZLES``),
    before anything is sliced, when the print uses more filaments than the
    tools the record says the printer holds (:func:`tools_held`).

    Raises :class:`kiln.slicer.NozzleMapError` (:data:`NEEDS_MAKER_SLICER`),
    before anything is sliced, when the maker's slicer is not installed, is
    older than the record accepts, does not state the routines and settings
    the record names, or another slicer was named; and when the record names
    no routines for such
    a file while only the maker's slicer writes this printer's print file
    (:func:`own_start_from_maker`).
    """
    raw = nozzles.get("maker_slicer") if isinstance(nozzles, Mapping) else None
    slicer_id = raw.get("name") if isinstance(raw, Mapping) else None
    if slicer_id not in _KNOWN:
        return None
    only_maker = own_start_from_maker(nozzles, printer)
    if not maker_writes_whole_file(nozzles, slicer_id, filaments=filaments):
        if only_maker:
            raise _several_filaments_refusal(
                "Kiln can't make a print file in more than one color for this printer yet",
                fix="Print each color as a print of its own for now",
            )
        return None
    held, used = tools_held(nozzles), colors or filaments
    if held is not None and used > held:
        raise _several_filaments_refusal(
            f"this printer's rack holds {held} tools and this print uses {used} colors",
            still=f"; a print of {held} colors or fewer still slices",
            fix=f"Use {held} colors or fewer and slice again",
            code=MORE_FILAMENTS_THAN_TOOLS,
        )
    said, to_get, where = _KNOWN[slicer_id].said, _KNOWN[slicer_id].to_get, _KNOWN[slicer_id].download
    # Said of a printer Kiln holds a start for: what still slices without the maker's slicer.
    still = "" if only_maker else f"; a print in one color still slices without {said}"
    info = current if is_slicer(slicer_id, current) else _find(slicer_id)
    if info is not None and info is not current and chosen:
        raise _several_filaments_refusal(
            f"{said_name(current)} was named for this print, and {said} is the slicer that writes this "
            "printer's print file in more than one color",
            fix=ask_again_with(info),
        )
    if info is None:
        miss: Miss = Miss(slicer=slicer_id, need=INSTALL)
    else:
        found = slicer_for_file_routines(nozzles, info, profile=profile, filaments=filaments)
        if isinstance(found, SeveralNozzleSlicer) and _states_every_setting(nozzles, info, profile, filaments):
            return found
        miss = found if isinstance(found, Miss) else Miss(
            slicer=slicer_id, need=None, why=f"the {said} installed does not state every setting this printer needs",
        )
    if _on_shared_server():
        raise _several_filaments_refusal(
            f"{said} writes this printer's print file in more than one color, and it runs on a person's own computer",
            fix=f"Slice this print with Kiln on your own computer, with {said} installed there",
        )
    if miss.need == INSTALL:
        why = f"{said} writes this printer's print file in more than one color, and it isn't installed on this computer"
        fix = f"Install {to_get} (free) from {where} and slice again"
    elif miss.need == UPDATE:
        floor = f" to {miss.floor} or newer" if miss.floor else ""
        why = miss.why or f"the {said} on this computer is {miss.have or 'an older one'}, older than Kiln needs for this printer"
        fix = f"{f'Update {said}{floor}' if miss.updates else f'Install {to_get}'} (free) from {where} and slice again"
    else:
        why = miss.why or f"the {said} on this computer does not hold this printer's settings where Kiln can read them"
        again = f"{said} again" if to_get == said else f"{to_get} (free)"
        fix = miss.fix or f"Install {again} from {where} and slice again"
    raise _several_filaments_refusal(why, fix=fix, still=still)


def _on_shared_server() -> bool:
    """Whether this is Kiln's shared server, where no slicer is the
    person's to install.  An unknown posture is the person's own computer."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return bool(is_hosted_multitenant())
    except Exception:  # noqa: BLE001 -- an unknown posture names the slicer to install
        return False


def tools_held(nozzles: Any) -> int | None:
    """How many tools the printer whose record is *nozzles* holds, or
    ``None`` when the record does not say."""
    positions = nozzles.get("positions") if isinstance(nozzles, Mapping) else None
    counts = [p.get("hotends") for p in positions or () if isinstance(p, Mapping)]
    counts = [c for c in counts if isinstance(c, int) and not isinstance(c, bool) and c > 0]
    return sum(counts) if counts else None


def _several_filaments_refusal(
    why: str, *, fix: str, still: str = "", code: str = NEEDS_MAKER_SLICER,
) -> Exception:
    """The refusal of a print in more than one color that the maker's slicer
    cannot write here: what happened (*why*), what still works (*still*),
    and what to do (*fix*)."""
    from kiln.slicer import NozzleMapError

    return NozzleMapError(
        f"{why[:1].upper()}{why[1:]}, so nothing was sliced{still}. {fix}.", code=code,
    )


def with_file_routines(profile: str | None, routines: Mapping[str, str]) -> str | None:
    """The settings file *profile* carrying *routines* (the printer's own,
    from :func:`slicer_for_file_routines`) in place of Kiln's.

    *profile* is returned as it was when a routine among them is one the
    caller stated, or one the settings already carry: a routine somebody
    chose is theirs.  The one routine that gives way is the start Kiln
    writes.  Each routine reads the print's temperatures, filament and
    height from the settings the slicer is handed.
    """
    from kiln.slicer import ini_to_settings
    from kiln.slicer_profiles import profile_origin, profile_with_overrides, split_file_checks, start_floor

    if not profile or not routines or not os.path.isfile(profile):
        return profile
    try:
        settings = ini_to_settings(profile)
    except OSError:
        return profile
    if set(routines) & set(profile_origin(profile).stated):
        return profile
    for key in routines:
        carried = settings.get(key)
        if carried is None:
            continue
        if key == "start_gcode" and split_file_checks(carried)[1] == start_floor(settings):
            continue
        return profile
    return profile_with_overrides(profile, dict(routines), prefix=f"{Path(profile).stem}_", stated=False)



# ---------------------------------------------------------------------------
# The maker's routines, read from the slicer's own files
# ---------------------------------------------------------------------------


def _profile_dirs(slicer_path: str, slicer_id: str) -> list[Path]:
    """Every folder the slicer *slicer_id* may keep its makers' settings in:
    beside the program, and in the person's own settings folder, where the
    slicer keeps the newer copies it fetches between releases.  Folders that
    do not exist are listed too; a caller looks inside each."""
    known = _KNOWN[slicer_id]
    real = Path(os.path.realpath(slicer_path))
    places: list[Path] = []
    at = str(real).find(".app/Contents/MacOS/")
    if at >= 0:
        places.append(Path(str(real)[: at + len(".app")]) / "Contents" / "Resources" / "profiles")
    places.extend([real.parent / "resources" / "profiles", real.parent.parent / "resources" / "profiles"])
    application, folder = known.own_copies
    places.append(Path("/usr/share") / application / "profiles")
    home = Path.home()
    if sys.platform == "darwin":
        own = home / "Library" / "Application Support"
    elif sys.platform == "win32":
        own = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    else:
        own = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    places.append(own / application / folder)
    return places


#: The file a maker's slicer lists, beside its program, the printers it has
#: settings for when their nozzles are of different sizes.
TWO_SIZE_RULES = Path("info") / "multi_nozzle_rules.json"


def two_size_printers(slicer_path: str) -> frozenset[str] | None:
    """The printers, by the slicer's own names, that the slicer at
    *slicer_path* has settings for when their nozzles are of different
    sizes; ``None`` when it keeps no such list Kiln can read, so nothing is
    known either way.  Never raises."""
    try:
        real = Path(os.path.realpath(slicer_path))
        places = [real.parent / "resources", real.parent.parent / "resources"]
        at = str(real).find(".app/Contents/MacOS/")
        if at >= 0:
            places.insert(0, Path(str(real)[: at + len(".app")]) / "Contents" / "Resources")
        for place in places:
            rules = place / TWO_SIZE_RULES
            if rules.is_file():
                listed = json.loads(rules.read_text(encoding="utf-8")).get("printer_models")
                return frozenset(str(name) for name in listed) if isinstance(listed, dict) else None
    except (OSError, ValueError, AttributeError):
        logger.debug("the slicer's two-size list was not read", exc_info=True)
    return None


def _vendor_files(slicer_path: str, vendor: str, slicer_id: str) -> list[Path]:
    """Where the slicer *slicer_id* keeps the settings of *vendor*
    (:func:`_profile_dirs`), the ones that exist."""
    name = f"{vendor}.{_KNOWN[slicer_id].bundle}"
    return [place / name for place in _profile_dirs(slicer_path, slicer_id) if (place / name).is_file()]


@dataclass(frozen=True)
class _Bundle:
    """One copy of a maker's settings: its version (as numbers) and its
    printer presets, each as it is written there, by name (``KeyError`` for
    a name it does not hold)."""

    version: tuple[int, ...]
    preset: Callable[[str], Mapping[str, Any]]


def _sections(path: Path) -> dict[str, dict[str, str]]:
    """A slicer settings file of PrusaSlicer's kind as its sections, each a
    mapping of setting name to its text."""
    sections: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        head = _SECTION.match(line)
        if head:
            current = sections.setdefault(head.group(1), {})
            continue
        if current is None or not line.strip() or line.lstrip().startswith(("#", ";")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        current[key.strip()] = value.strip()
    return sections


def _ini_bundle(path: Path, _vendor: str) -> _Bundle:
    """A maker's settings kept as one file of sections: its printer presets
    are its ``[printer:<name>]`` sections, its version the ``[vendor]``
    section's ``config_version``."""
    sections = _sections(path)
    return _Bundle(
        version=_numbers(sections.get("vendor", {}).get("config_version")) or (),
        preset=lambda name: sections[f"printer:{name}"],
    )


def _json_bundle(path: Path, vendor: str) -> _Bundle:
    """A maker's settings kept as an index and a folder of presets: the
    index names each printer preset's file under the folder *vendor* beside
    it (``machine_list``) and states the version.  A preset is read when it
    is asked for, and only from inside that folder."""
    index = json.loads(path.read_text(encoding="utf-8"))
    folder = (path.parent / vendor).resolve()
    files = {
        entry["name"]: entry["sub_path"]
        for entry in index.get("machine_list") or ()
        if isinstance(entry, Mapping) and isinstance(entry.get("name"), str) and isinstance(entry.get("sub_path"), str)
    }

    def preset(name: str) -> Mapping[str, Any]:
        file = (folder / files[name]).resolve()
        if not file.is_relative_to(folder):
            raise KeyError(name)
        body = json.loads(file.read_text(encoding="utf-8"))
        if not isinstance(body, Mapping):
            raise KeyError(name)
        return body

    return _Bundle(version=_numbers(index.get("version")) or (), preset=preset)


_BUNDLE_READERS: dict[str, Callable[[Path, str], _Bundle]] = {"ini": _ini_bundle, "json": _json_bundle}


def _resolved(bundle: _Bundle, name: str, depth: int = 0) -> dict[str, Any]:
    """The printer preset *name* with everything it takes from elsewhere in
    *bundle*: first its parents (``inherits``), then the presets it includes
    (``include``), then its own settings, each later one winning.  A preset
    the bundle lacks raises ``KeyError``."""
    if depth > 16:
        raise KeyError(name)
    preset = bundle.preset(name)
    out: dict[str, Any] = {}
    for parent in (part.strip() for part in str(preset.get("inherits") or "").split(";")):
        if parent:
            out.update(_resolved(bundle, parent, depth + 1))
    included = preset.get("include")
    for template in [included] if isinstance(included, str) else included if isinstance(included, list) else ():
        out.update(_resolved(bundle, str(template), depth + 1))
    out.update({key: value for key, value in preset.items() if key not in ("inherits", "include")})
    return out


class _Unready(Exception):
    """Why the routines a record asks for cannot be read here: ``why``, a
    clause, ``need``, :data:`UPDATE` when updating the slicer is the fix, and
    ``fix``, what to do when no version of the slicer is."""

    def __init__(self, why: str, *, need: str | None = None, fix: str | None = None) -> None:
        super().__init__(why)
        self.why = why
        self.need = need
        self.fix = fix


#: A start that homes by itself.  A whole file whose start leaves homing to a
#: macro of the printer's own is opened with a home, so it homes the printer
#: whatever that macro does
#: (:func:`kiln.printers.bed_fit.check_gcode_has_homing`).
_OWN_HOME = re.compile(r"(?m)^\s*G28(?!\d)")


def _maker_routines(
    slicer_path: str, asked: Mapping[str, Any], slicer_id: str, nozzle_size: str, which: str,
) -> tuple[dict[str, str], str, str | None]:
    """The routines the record asks for, read from the installed slicer's
    newest copy of its maker's settings: ``(routines, profile, version)``.

    *asked* names the bundle (``vendor``), the printer preset in it
    (``preset``, where ``{nozzle}`` stands for the nozzle size), the lists
    of routines to read (*which* names the list: ``keys`` for a slice for
    more than one nozzle, ``layer_keys`` for one printed in Kiln's own
    package) and the lowest bundle version accepted
    (``min_profile_version``).  Each routine is its text as the bundle
    writes it, ready for a settings file of the same kind.  Raises
    :class:`_Unready`.
    """
    keys = asked.get(which)
    if not (isinstance(keys, list) and keys and all(isinstance(key, str) and _ROUTINE_KEY.fullmatch(key) for key in keys)):
        raise _Unready("this printer's record does not say where its routines are kept")
    resolved, vendor, shown = _maker_printer_preset(slicer_path, asked, slicer_id, nozzle_size)
    routines = {key: resolved[key] for key in keys if isinstance(resolved.get(key), str)}
    if len(routines) != len(keys):
        raise _Unready(f"the {_KNOWN[slicer_id].said} installed does not state every routine this printer needs")
    start = routines.get("machine_start_gcode")
    if which == FILE_KEYS and start is not None and not _OWN_HOME.search(start):
        routines["machine_start_gcode"] = f"G28\n{start}"
    return routines, vendor, shown


def _maker_printer_preset(
    slicer_path: str, asked: Mapping[str, Any], slicer_id: str, nozzle_size: str,
) -> tuple[dict[str, Any], str, str | None]:
    """The printer preset the record names, read whole from the installed
    slicer's newest copy of its maker's settings and resolved through what
    it builds on: ``(settings, profile, version)``.  Raises :class:`_Unready`."""
    said = _KNOWN[slicer_id].said
    vendor, preset = asked.get("vendor"), asked.get("preset")
    usable = (
        isinstance(vendor, str) and re.fullmatch(r"[A-Za-z0-9_]+", vendor)
        and isinstance(preset, str) and preset
    )
    if not usable:
        raise _Unready("this printer's record does not say where its routines are kept")
    wanted = preset.replace("{nozzle}", nozzle_size)
    read = _BUNDLE_READERS[_KNOWN[slicer_id].bundle]
    newest: _Bundle | None = None
    for place in _vendor_files(slicer_path, vendor, slicer_id):
        with contextlib.suppress(OSError, ValueError):
            bundle = read(place, vendor)
            if newest is None or bundle.version > newest.version:
                newest = bundle
    if newest is None:
        raise _Unready(f"the {said} installed does not hold its maker's printer settings where Kiln can read them")
    shown = ".".join(str(part) for part in newest.version) or None
    floor = asked.get("min_profile_version")
    if isinstance(floor, str) and _older(shown, floor):
        raise _Unready(
            f"the printer settings in the {said} installed are version {shown}, older than the {floor} Kiln needs",
            need=UPDATE,
        )
    try:
        resolved = _resolved(newest, wanted)
    except (KeyError, OSError, ValueError):
        # Every maker has settings for the usual size: another size is one it may have none for.
        other = nozzle_size not in ("", "0.4")
        raise _Unready(
            f"the {said} installed has no settings for this printer with that nozzle",
            fix="Fit a 0.4 mm nozzle, or print it in one color, and slice again" if other else None,
        ) from None
    return resolved, vendor, shown


# ---------------------------------------------------------------------------
# A filament on a printer, as its maker's slicer states it
# ---------------------------------------------------------------------------

#: The build plates the makers' slicers keep a bed temperature for, each by
#: the start of its temperature settings' names (``cool_plate_temp``,
#: ``cool_plate_temp_initial_layer``).
PLATES: tuple[str, ...] = (
    "cool_plate", "eng_plate", "hot_plate", "textured_plate", "supertack_plate", "textured_cool_plate",
)

#: Each plate as people call it.
PLATE_SAID: dict[str, str] = {
    "cool_plate": "Cool Plate",
    "eng_plate": "Engineering Plate",
    "hot_plate": "High Temp Plate",
    "textured_plate": "Textured PEI Plate",
    "supertack_plate": "Supertack Plate",
    "textured_cool_plate": "Textured Cool Plate",
}

#: What each slicer calls a plate in its ``curr_bed_type`` setting; a plate is
#: listed only under a name that slicer reads back as the same plate.
PLATE_SETTING_NAMES: dict[str, dict[str, str]] = {
    "bambu_studio": {
        "cool_plate": "Cool Plate",
        "eng_plate": "Engineering Plate",
        "hot_plate": "High Temp Plate",
        "textured_plate": "Textured PEI Plate",
        "supertack_plate": "Supertack Plate",
    },
    "orcaslicer": {
        "cool_plate": "Cool Plate",
        "eng_plate": "Engineering Plate",
        "hot_plate": "High Temp Plate",
        "textured_plate": "Textured PEI Plate",
        "textured_cool_plate": "Textured Cool Plate",
    },
}

def plate_named(value: Any) -> str | None:
    """Kiln's name for the plate *value* names: one of :data:`PLATES`, as
    written, as people call it, or as a maker's slicer writes it in
    ``curr_bed_type`` (``Textured PEI Plate``).  ``None`` for anything else."""
    said = str(value or "").strip().lower()
    if not said:
        return None
    if said in PLATES:
        return said
    for names in (PLATE_SAID, *PLATE_SETTING_NAMES.values()):
        for plate, name in names.items():
            if name.lower() == said:
                return plate
    return None


#: A plate a print names for no plate of its own: the first of these every
#: filament of the print may be printed on.  Each is a plate both slicers
#: can be told.
_PLATE_ORDER: tuple[str, ...] = ("textured_plate", "hot_plate", "cool_plate", "eng_plate")

#: The code a print refused for its plate carries at every door.
FILAMENT_NOT_FOR_PLATE = "FILAMENT_NOT_FOR_PLATE"
#: The code of a plate Kiln does not know.
UNKNOWN_PLATE = "UNKNOWN_BED_TYPE"

#: The library of filament presets OrcaSlicer's makers' presets may build on.
_SHARED_FILAMENTS = "OrcaFilamentLibrary"


@dataclass(frozen=True)
class MakerFilament:
    """One filament on one printer, as its maker's slicer states it.

    ``plates`` maps each plate of :data:`PLATES` the maker's preset states to
    its ``(bed, first_layer_bed)`` temperatures in degrees C, either ``None``
    when that one is not stated; a 0 marks a plate the maker says the
    filament must not be printed on (:meth:`supports`).
    ``required_nozzle_hrc`` is the nozzle hardness the preset asks for and
    ``default_plate`` the plate the maker's slicer picks for the printer,
    each ``None`` when not stated.  ``facts`` holds the settings asked for by
    name, as the preset states them, and ``nozzles`` how many nozzles the
    maker's settings for the printer state.  ``slicer``, ``vendor``,
    ``preset`` and ``version`` say where it was read.
    """

    slicer: str
    vendor: str
    preset: str
    version: str | None
    filament_type: str
    plates: Mapping[str, tuple[float | None, float | None]]
    required_nozzle_hrc: float | None = None
    default_plate: str | None = None
    facts: Mapping[str, Any] = field(default_factory=dict)
    nozzles: int = 1

    def supports(self, plate: str) -> bool:
        """Whether the maker lets this filament be printed on *plate*:
        ``False`` only when a temperature it states for that plate is 0."""
        return 0.0 not in self.plates.get(plate, (None, None))

    @property
    def unsupported(self) -> tuple[str, ...]:
        """The plates the maker says this filament must not be printed on."""
        return tuple(plate for plate in PLATES if not self.supports(plate))

    @property
    def said(self) -> str:
        """The slicer the facts were read from, as people call it."""
        return _KNOWN[self.slicer].said


def _first(value: Any) -> Any:
    """A preset value's first entry: presets write one value or a list."""
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _number(value: Any) -> float | None:
    """A preset value as a number, ``None`` when it is not one."""
    try:
        return float(str(_first(value)).strip())
    except (TypeError, ValueError):
        return None


def _squashed(name: Any) -> str:
    """*name* with case, spaces and hyphens taken out, for comparing printer
    names written differently (``Ender 3 S1`` and ``Ender-3 S1``)."""
    return re.sub(r"[\s\-_]+", "", str(name or "")).casefold()


@dataclass
class _Presets:
    """One copy of a maker's settings kept as an index and a folder of
    presets: its version, and the names of its printer models, printer
    presets and filament presets, each read from inside the folder when it is
    asked for and kept once read."""

    vendor: str
    version: tuple[int, ...]
    folder: Path
    models: dict[str, str]
    machines: dict[str, str]
    filaments: dict[str, str]
    processes: dict[str, str] = field(default_factory=dict)
    _read: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    _by_type: dict[str, list[tuple[str, dict[str, Any]]]] | None = None
    _printers: dict[tuple[str, str | None], tuple[set[str], str | None]] = field(default_factory=dict)

    def body(self, sub_path: str) -> Mapping[str, Any]:
        """The preset at *sub_path*; ``KeyError`` for one outside the folder
        or that is not a settings object."""
        if sub_path not in self._read:
            file = (self.folder / sub_path).resolve()
            if not file.is_relative_to(self.folder):
                raise KeyError(sub_path)
            body = json.loads(file.read_text(encoding="utf-8"))
            if not isinstance(body, Mapping):
                raise KeyError(sub_path)
            self._read[sub_path] = body
        return self._read[sub_path]


def _presets_index(path: Path) -> _Presets:
    """A maker's settings index file *path* and the folder beside it."""
    index = json.loads(path.read_text(encoding="utf-8"))

    def listed(key: str) -> dict[str, str]:
        return {
            entry["name"]: entry["sub_path"]
            for entry in index.get(key) or ()
            if isinstance(entry, Mapping) and isinstance(entry.get("name"), str)
            and isinstance(entry.get("sub_path"), str)
        }

    return _Presets(
        vendor=path.stem,
        version=_numbers(index.get("version")) or (),
        folder=(path.parent / path.stem).resolve(),
        models=listed("machine_model_list"),
        machines=listed("machine_list"),
        filaments=listed("filament_list"),
        processes=listed("process_list"),
    )


#: Each slicer's makers' settings, newest copy of each maker, once per
#: process and slicer.
_BUNDLES: dict[tuple[str, str], dict[str, _Presets]] = {}


def _maker_bundles(slicer_path: str, slicer_id: str) -> dict[str, _Presets]:
    """Every maker's settings the slicer at *slicer_path* holds, by maker,
    each the newest copy found (:func:`_profile_dirs`).  Empty for a slicer
    that keeps its makers' settings some other way."""
    key = (os.path.realpath(slicer_path), slicer_id)
    if key in _BUNDLES:
        return _BUNDLES[key]
    found: dict[str, _Presets] = {}
    if _KNOWN[slicer_id].bundle == "json":
        for place in _profile_dirs(slicer_path, slicer_id):
            if not place.is_dir():
                continue
            for index in sorted(place.glob("*.json")):
                if not (place / index.stem).is_dir():
                    continue
                with contextlib.suppress(OSError, ValueError, AttributeError):
                    bundle = _presets_index(index)
                    held = found.get(bundle.vendor)
                    if held is None or bundle.version > held.version:
                        found[bundle.vendor] = bundle
    _BUNDLES[key] = found
    return found


def _resolve_in(bundles: list[_Presets], kind: str, name: str) -> dict[str, Any]:
    """The preset *name* of *kind* (``machines``, ``filaments``, ``processes``) with what it
    inherits, looked for in *bundles* in order (:func:`_resolved`)."""

    def preset(wanted: str) -> Mapping[str, Any]:
        for bundle in bundles:
            sub_path = getattr(bundle, kind).get(wanted)
            if sub_path is not None:
                return bundle.body(sub_path)
        raise KeyError(wanted)

    return _resolved(_Bundle(version=(), preset=preset), name)


def _nozzles_on(bundle: _Presets, printers: set[str]) -> int:
    """How many nozzles *bundle*'s printer presets *printers* state."""
    with contextlib.suppress(KeyError, OSError, ValueError):
        sizes = _resolve_in([bundle], "machines", min(printers)).get("nozzle_diameter")
        return len(sizes) if isinstance(sizes, list) and sizes else 1
    return 1


def _printer_presets(bundle: _Presets, model: str, nozzle: str | None) -> tuple[set[str], str | None]:
    """The names of *bundle*'s printer presets for the printer model *model*
    (for nozzle size *nozzle* when one is known and the maker has presets for
    it), and the plate the maker's slicer picks for that printer."""
    if (model, nozzle) not in bundle._printers:
        bundle._printers[(model, nozzle)] = _read_printer_presets(bundle, model, nozzle)
    return bundle._printers[(model, nozzle)]


def _read_printer_presets(bundle: _Presets, model: str, nozzle: str | None) -> tuple[set[str], str | None]:
    """:func:`_printer_presets`, read from the files."""
    wanted = _squashed(model)
    names: dict[str, str] = {}
    default = None
    for name in bundle.machines:
        if not _squashed(name).startswith(wanted):
            continue
        with contextlib.suppress(KeyError, OSError, ValueError):
            machine = _resolve_in([bundle], "machines", name)
            if _squashed(machine.get("printer_model")) != wanted or str(machine.get("instantiation")) != "true":
                continue
            names[name] = str(machine.get("printer_variant") or "")
            default = default or machine.get("default_bed_type")
    for name, sub_path in bundle.models.items():
        if _squashed(name) == wanted:
            with contextlib.suppress(KeyError, OSError, ValueError):
                default = default or bundle.body(sub_path).get("default_bed_type")
    sized = {name for name, variant in names.items() if nozzle and _number(variant) == _number(nozzle)}
    plate = next((key for key, said in PLATE_SAID.items() if str(default or "").strip() == said), None)
    return (sized or set(names)), plate


def _filaments_by_type(bundle: _Presets, shared: _Presets | None) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    """*bundle*'s filament presets that can be chosen (``instantiation``),
    each with what it inherits, by filament type: read once per copy of the
    maker's settings."""
    if bundle._by_type is None:
        chain = [bundle] + ([shared] if shared is not None else [])
        found: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for name in bundle.filaments:
            with contextlib.suppress(KeyError, OSError, ValueError):
                preset = _resolve_in(chain, "filaments", name)
                if str(preset.get("instantiation")) != "true":
                    continue
                kind = str(_first(preset.get("filament_type")) or "").strip().casefold()
                found.setdefault(kind, []).append((name, preset))
        bundle._by_type = found
    return bundle._by_type


def _filament_facts(
    slicer_id: str, bundle: _Presets, shared: _Presets | None, printers: set[str], filament_type: str,
    keys: Sequence[str] = (), product: str | None = None,
) -> MakerFilament | None:
    """*bundle*'s preset for *filament_type* on one of the printer presets
    *printers*: the one of *product*'s own name first when it has it, then its
    maker's generic preset for the type, then the maker's own named for the
    type alone (``Snapmaker PLA @U1``), then any named for the type alone,
    then the others, by name."""
    wanted = filament_type.strip().casefold()
    maker = bundle.vendor.casefold()
    asked = str(product or "").strip().casefold()

    def rank(name: str) -> tuple[int, str]:
        plain = name.split("@", 1)[0].strip().casefold()
        if asked and asked != wanted and (plain == asked or plain.endswith(f" {asked}")):
            return -1, name
        if "generic" in plain:
            return 0, name
        if plain == f"{maker} {wanted}":
            return 1, name
        return (2 if len(plain.split()) == 2 and plain.endswith(f" {wanted}") else 3), name

    for name, preset in sorted(_filaments_by_type(bundle, shared).get(wanted, ()), key=lambda item: rank(item[0])):
        if printers.intersection(preset.get("compatible_printers") or ()):
            plates = {
                plate: (_number(preset.get(f"{plate}_temp")), _number(preset.get(f"{plate}_temp_initial_layer")))
                for plate in PLATES
                if f"{plate}_temp" in preset or f"{plate}_temp_initial_layer" in preset
            }
            return MakerFilament(
                slicer=slicer_id,
                vendor=bundle.vendor,
                preset=name,
                version=".".join(str(part) for part in bundle.version) or None,
                filament_type=filament_type,
                plates=plates,
                required_nozzle_hrc=_number(preset.get("required_nozzle_HRC")),
                facts={key: preset[key] for key in keys if key in preset},
            )
    return None


def _model_names(printer_name: str) -> list[str]:
    """The printer model names a Kiln printer name may be written as by its
    maker: the whole name, and its first part when it names several
    (``Creality Ender 3 / Ender 3 Pro``)."""
    whole = str(printer_name or "").strip()
    first = whole.split(" / ", 1)[0].strip()
    return [name for name in dict.fromkeys((whole, first)) if name]


def maker_filament(
    filament_type: str, printer_name: str | None, *, nozzle: str | float | None = None, slicer: Any = None,
    keys: Sequence[str] = (), product: str | None = None,
) -> MakerFilament | None:
    """The maker's own facts about *filament_type* on the printer called
    *printer_name*, read from the settings the maker's slicer installed on
    this computer holds (Bambu Studio's and OrcaSlicer's), following each
    preset's ``inherits``.

    *slicer*, the installed slicer a slice is made with, is read first when
    it is one of those; *nozzle* picks the maker's presets for that nozzle
    size when it has them; *keys* names further settings of the preset to
    read (:attr:`MakerFilament.facts`); *product* is the filament's own name
    when it is known, whose preset is read where the maker keeps one.
    ``None`` when no installed slicer holds this printer and filament.
    Never raises.
    """
    if not filament_type or not printer_name:
        return None
    try:
        tried: list[tuple[str, str]] = []
        for slicer_id in ("bambu_studio", "orcaslicer"):
            if slicer is not None and is_slicer(slicer_id, slicer):
                tried.insert(0, (slicer_id, slicer.path))
        for slicer_id in ("bambu_studio", "orcaslicer"):
            info = _find(slicer_id)
            if info is not None and (slicer_id, info.path) not in tried:
                tried.append((slicer_id, info.path))
        size = f"{_number(nozzle):g}" if _number(nozzle) is not None else None
        for slicer_id, path in tried:
            bundles = _maker_bundles(path, slicer_id)
            shared = bundles.get(_SHARED_FILAMENTS)
            for bundle in bundles.values():
                for model in _model_names(printer_name):
                    printers, default = _printer_presets(bundle, model, size)
                    if not printers:
                        continue
                    facts = _filament_facts(slicer_id, bundle, shared, printers, filament_type, keys, product)
                    if facts is not None:
                        return replace(facts, default_plate=default, nozzles=_nozzles_on(bundle, printers))
    except Exception:  # noqa: BLE001 -- facts that cannot be read are facts not known
        logger.debug("maker's filament settings not read", exc_info=True)
    return None


# ---------------------------------------------------------------------------
# A filament's printing temperatures, as a slicer's own preset states them
# ---------------------------------------------------------------------------

#: What a slicer's own preset states about a filament's printing
#: temperatures, read from the presets it keeps for its makers.
_NOZZLE_KEYS = (
    "nozzle_temperature", "nozzle_temperature_initial_layer",
    "nozzle_temperature_range_low", "nozzle_temperature_range_high",
)
#: PrusaSlicer's own generic presets are named for a filament type, with a
#: few written under another word.
_PRUSA_GENERIC_WORDS: dict[str, tuple[str, ...]] = {"TPU": ("FLEX",), "FLEX": ("FLEX",)}


def prusa_generic_words() -> tuple[str, ...]:
    """The filament words PrusaSlicer's own generic presets are named under."""
    return tuple(sorted({*_PRUSA_GENERIC_WORDS, *(w for words in _PRUSA_GENERIC_WORDS.values() for w in words)}))


@dataclass(frozen=True)
class MakerTemperatures:
    """One filament's printing temperatures in degrees C, as the slicer
    ``slicer`` states them in its own preset ``preset``: the nozzle and the
    bed, each for the first layer and the rest, either ``None`` when the
    preset states none, and the nozzle window when it states one."""

    slicer: str
    preset: str
    filament_type: str
    nozzle: float | None
    nozzle_first: float | None
    bed: float | None
    bed_first: float | None
    nozzle_window: tuple[float, float] | None = None

    @property
    def said(self) -> str:
        """The slicer, as people call it."""
        return _KNOWN[self.slicer].said

    @property
    def preset_said(self) -> str:
        """The preset as the slicer lists it, without the printer it is for."""
        return self.preset.split("@", 1)[0].strip() or self.preset


def _ini_preset(sections: Mapping[str, Mapping[str, str]], key: str, depth: int = 0) -> dict[str, str]:
    """The section *key* with what it inherits (``inherits`` names other
    sections of the same kind, each later one winning)."""
    if depth > 16 or key not in sections:
        return {}
    own = sections[key]
    kind = key.split(":", 1)[0]
    out: dict[str, str] = {}
    for parent in (part.strip() for part in str(own.get("inherits") or "").split(";")):
        if parent:
            out.update(_ini_preset(sections, f"{kind}:{parent}", depth + 1))
    out.update({name: value for name, value in own.items() if name != "inherits"})
    return out


def _prusa_generic(slicer_path: str, filament_type: str) -> MakerTemperatures | None:
    """PrusaSlicer's own generic preset for *filament_type*
    (``[filament:Generic <type>]``), read from the newest copy of its own
    bundle on this computer; ``None`` when it keeps none for the type."""
    newest: tuple[tuple[int, ...], dict[str, dict[str, str]]] | None = None
    for path in _vendor_files(slicer_path, "PrusaResearch", "prusaslicer"):
        with contextlib.suppress(OSError, ValueError):
            sections = _sections(path)
            version = _numbers(sections.get("vendor", {}).get("config_version")) or ()
            if newest is None or version > newest[0]:
                newest = (version, sections)
    if newest is None:
        return None
    wanted = filament_type.strip().upper()
    for word in (*_PRUSA_GENERIC_WORDS.get(wanted, ()), wanted):
        name = f"Generic {word}"
        preset = _ini_preset(newest[1], f"filament:{name}")
        if preset:
            return MakerTemperatures(
                slicer="prusaslicer",
                preset=name,
                filament_type=filament_type,
                nozzle=_number(preset.get("temperature")),
                nozzle_first=_number(preset.get("first_layer_temperature")),
                bed=_number(preset.get("bed_temperature")),
                bed_first=_number(preset.get("first_layer_bed_temperature")),
            )
    return None


def _json_generic(
    filament_type: str, printer_name: str, *, nozzle: Any, slicer: Any, plate: str | None,
) -> MakerTemperatures | None:
    """The preset Bambu Studio or OrcaSlicer keeps for *filament_type* on
    the printer *printer_name* (:func:`maker_filament`), its bed for *plate*,
    else the plate its maker picks, else the first plate it states."""
    facts = maker_filament(filament_type, printer_name, nozzle=nozzle, slicer=slicer, keys=_NOZZLE_KEYS)
    if facts is None or (slicer is not None and not is_slicer(facts.slicer, slicer)):
        return None
    stated = facts.facts
    low = _number(stated.get("nozzle_temperature_range_low"))
    high = _number(stated.get("nozzle_temperature_range_high"))
    order = [p for p in (plate, facts.default_plate) if p] + list(_PLATE_ORDER) + list(facts.plates)
    bed = bed_first = None
    for where in order:
        if where in facts.plates and facts.supports(where):
            bed, bed_first = facts.plates[where]
            if bed or bed_first:
                break
    return MakerTemperatures(
        slicer=facts.slicer,
        preset=facts.preset,
        filament_type=filament_type,
        nozzle=_number(stated.get("nozzle_temperature")),
        nozzle_first=_number(stated.get("nozzle_temperature_initial_layer")),
        bed=bed,
        bed_first=bed_first,
        nozzle_window=(low, high) if low and high and high >= low else None,
    )


def maker_temperatures(
    filament_type: str, *, slicer: Any = None, printer_name: str | None = None,
    nozzle: Any = None, plate: str | None = None,
) -> MakerTemperatures | None:
    """*filament_type*'s printing temperatures as a slicer's own preset on
    this computer states them, or ``None``.

    With *slicer* (the installed slicer a slice is made with), that slicer's
    own preset only: PrusaSlicer's generic preset for the type, or the
    preset Bambu Studio or OrcaSlicer keeps for the type on *printer_name*.
    With no *slicer*, the preset Bambu Studio or OrcaSlicer keeps for the
    type on *printer_name*, whichever is installed.  Never raises.
    """
    if not filament_type or not str(filament_type).strip():
        return None
    try:
        if slicer is not None and is_slicer("prusaslicer", slicer):
            return _prusa_generic(str(getattr(slicer, "path", "") or ""), str(filament_type))
        if slicer is not None and not (is_slicer("bambu_studio", slicer) or is_slicer("orcaslicer", slicer)):
            return None
        if not printer_name:
            return None
        return _json_generic(str(filament_type), printer_name, nozzle=nozzle, slicer=slicer, plate=plate)
    except Exception:  # noqa: BLE001 -- a preset that cannot be read is a preset not found
        logger.debug("slicer's own filament preset not read", exc_info=True)
        return None


class PlateRefused(ValueError):
    """A print for a plate its filament's maker says it must not be printed
    on, or for a plate Kiln does not know.  ``code`` is
    :data:`FILAMENT_NOT_FOR_PLATE` or :data:`UNKNOWN_PLATE`."""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class PlateChoice:
    """The plate a print is for, and its filaments' makers' facts.

    ``plate`` is a plate of :data:`PLATES`, ``None`` when no maker's facts
    were read and none was named; ``stated`` says the caller named it;
    ``makers`` holds one :class:`MakerFilament` (or ``None``) per filament,
    in filament order.
    """

    plate: str | None
    stated: bool = False
    makers: tuple[MakerFilament | None, ...] = ()

    def setting_name(self, slicer_id: str) -> str | None:
        """The plate as the slicer *slicer_id* is told it (``curr_bed_type``).
        A plate that slicer has no name for is told as the first plate of
        :data:`_PLATE_ORDER` every filament here may be printed on."""
        if self.plate is None:
            return None
        names = PLATE_SETTING_NAMES.get(slicer_id, {})
        if self.plate in names:
            return names[self.plate]
        stand_in = next((p for p in _PLATE_ORDER if all(m is None or m.supports(p) for m in self.makers)), None)
        return names.get(stand_in) if stand_in else None


def _plates_said(plates: list[str]) -> str:
    """Plates as a phrase people read: ``the Cool Plate or the Textured PEI Plate``."""
    said = [f"the {PLATE_SAID[plate]}" for plate in plates]
    return said[0] if len(said) == 1 else ", ".join(said[:-1]) + f" or {said[-1]}"


def plate_for_print(
    filament_types: list[str],
    printer_name: str | None,
    *,
    plate: str | None = None,
    nozzle: str | float | None = None,
    slicer: Any = None,
    refused: str = "nothing was sliced",
    keys: Sequence[str] = (),
) -> PlateChoice:
    """The plate a print of *filament_types* (one per filament, in order) on
    the printer *printer_name* is for: *plate* when the caller names it,
    else the plate the maker's slicer picks for this printer, else the first
    of :data:`_PLATE_ORDER`, each only when every filament's maker lets it be
    printed there (:func:`maker_filament`).

    Raises :class:`PlateRefused` when a named plate is one Kiln does not know
    or one a filament's maker says that filament must not be printed on, and
    when no plate here is one every filament may be printed on.  *refused*
    is the clause the refusal says happened.  With no maker's facts readable
    a named plate is kept as named and none is chosen.  *keys* names
    further settings read with each filament's facts.
    """
    stated = plate is not None and str(plate).strip() != ""
    asked = str(plate or "").strip().lower()
    if stated and asked not in PLATES:
        known = ", ".join(PLATES)
        raise PlateRefused(
            f"Kiln doesn't know the plate {plate!r}, so {refused}. Name one of: {known}.", code=UNKNOWN_PLATE,
        )
    makers = tuple(
        maker_filament(kind, printer_name, nozzle=nozzle, slicer=slicer, keys=keys) for kind in filament_types
    )
    read = [maker for maker in makers if maker is not None]
    if not read:
        return PlateChoice(plate=asked if stated else None, stated=stated, makers=makers)

    def allowed(where: str) -> bool:
        return all(maker.supports(where) for maker in read)

    if stated:
        refusing = [maker for maker in read if not maker.supports(asked)]
        if refusing:
            maker = refusing[0]
            others = [p for p in _PLATE_ORDER if allowed(p)]
            then = (
                f"Print it on {_plates_said(others)}, which it may be printed on, and say so, or choose a "
                f"filament made for the {PLATE_SAID[asked]}."
                if others else f"Choose a filament made for the {PLATE_SAID[asked]}."
            )
            raise PlateRefused(
                f"{maker.said}'s settings for this printer say {maker.filament_type} must not be printed on the "
                f"{PLATE_SAID[asked]}, so {refused}. {then}",
                code=FILAMENT_NOT_FOR_PLATE,
            )
        return PlateChoice(plate=asked, stated=True, makers=makers)
    default = next((maker.default_plate for maker in read if maker.default_plate), None)
    for candidate in ((default,) if default else ()) + _PLATE_ORDER:
        if allowed(candidate):
            return PlateChoice(plate=candidate, stated=False, makers=makers)
    kinds = ", ".join(dict.fromkeys(maker.filament_type for maker in read))
    raise PlateRefused(
        f"{read[0].said}'s settings for this printer allow {kinds} on none of the plates Kiln can name, so "
        f"{refused}. Choose a filament made for this printer's plates.",
        code=FILAMENT_NOT_FOR_PLATE,
    )


def refuse_package_plate(printer_model: str | None, filament_types: list[str], bed_type: str | None) -> None:
    """Refuse a print file for the plate *bed_type* when a filament of
    *filament_types* is one its maker says must not be printed on it
    (:func:`plate_for_print`).  *printer_model* is Kiln's id for the printer.

    :raises PlateRefused: as :func:`plate_for_print` does.
    """
    if not (printer_model and filament_types and bed_type):
        return
    from kiln.slicer_profiles import roster_display_name

    name = roster_display_name(printer_model)
    if name:
        plate_for_print(list(filament_types), name, plate=bed_type, refused="the print file was not made")


# ---------------------------------------------------------------------------
# The settings file and the plate, for a slicer that reads PrusaSlicer's
# ---------------------------------------------------------------------------


def several_nozzle_profile(profile: str | None, nozzles: Mapping[str, Any], positions: int, routines: Mapping[str, str]) -> str | None:
    """The settings file for a slice of *positions* nozzles: *profile* with
    the record's ``preset_extras`` laid over it as given, one nozzle size
    for each nozzle, and *routines*.

    The extras are held to the rules every extra is
    (:func:`kiln.slicer_orca._preset_extras`); a list among them is written
    as its entries joined by commas.
    """
    from kiln.slicer_orca import _preset_extras
    from kiln.slicer_profiles import profile_with_overrides

    overrides: dict[str, str] = {}
    for body in _preset_extras(dict(nozzles)).values():
        for key, value in body.items():
            overrides[key] = ",".join(value) if isinstance(value, list) else value
    size = _nozzle_size(profile)
    if size:
        overrides["nozzle_diameter"] = ",".join([size] * positions)
    overrides.update(routines)
    return profile_with_overrides(
        profile, overrides, prefix=f"{Path(profile).stem}_" if profile else None, stated=False,
    )


def with_tower_position(input_3mf: str, out_3mf: str, xy: tuple[float, float]) -> bool:
    """Write *out_3mf*: *input_3mf* saying the purge tower stands with its
    corner at *xy*.  ``False``, and nothing written, when the file cannot be
    read as a 3MF."""
    try:
        with open_untrusted_zip(input_3mf) as source, zipfile.ZipFile(out_3mf, "w", zipfile.ZIP_DEFLATED) as out:
            for item in source.infolist():
                if item.filename != _TOWER_MEMBER:
                    out.writestr(item, source.read(item.filename))
            out.writestr(
                _TOWER_MEMBER,
                '<?xml version="1.0" encoding="utf-8"?>\n'
                f'<wipe_tower_information bed_idx="0" position_x="{xy[0]:.3f}" position_y="{xy[1]:.3f}" '
                'rotation_deg="0"/>\n',
            )
        return True
    except (OSError, zipfile.BadZipFile, KeyError):
        with contextlib.suppress(OSError):
            os.remove(out_3mf)
        return False
