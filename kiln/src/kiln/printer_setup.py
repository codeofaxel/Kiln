"""Which catalog model a saved printer is, and the one door that sets it.

Kiln checks a print against the bed it will land on and the temperatures the
machine can take, and both checks are read from the catalog row named by
the printer's ``printer_model``.  With no model set the checks are skipped.
Until this module the only way to set one was to edit ``config.yaml`` by
hand, knowing the catalog's spelling.

Two ways to say the model, one writer:

* by name -- any spelling the catalog recognizes (``"Bambu Lab A1"``,
  ``"bambu_a1"``, ``"MK4"``);
* by slicer file -- a project saved from Bambu Studio, OrcaSlicer or
  PrusaSlicer, or a settings file exported from one, already names the
  printer it was set up for, with its bed and nozzle.

A NAME the catalog does not hold is never written: an unrecognised model
skips the same checks a missing one does, while looking like an answer.  A
printer that already has a different model is not overwritten unless the
caller says to.  What the file says about the bed and the nozzle is reported
beside what Kiln holds, and changes nothing.

A FILE for a printer outside the catalog can still set it up, because the
file states the one fact Kiln cannot do without: the bed.  The printer is
saved on this machine under its own key (:data:`LOCAL_PREFIX`) with the
file's bed and Kiln's generic limits -- the most cautious it has, the ones
an unidentified printer already runs on.  Nothing in the file raises a
limit; the bed lets Kiln measure a design against the bed that is really
there and lay a slice out on it.  The motion planner and the print-start
bounds still read the catalog alone.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words

logger = logging.getLogger(__name__)

#: A bed in a slicer file and in the catalog are one bed within this.
_BED_SAME_MM = 2.0

#: Two nozzle sizes closer than this are one size.
_NOZZLE_SAME_MM = 0.005
#: The sizes a bed given by hand may have: no printer is smaller or larger
#: (the same bounds the found-bed report's database door holds).
_BED_MIN_MM = 10.0
_BED_MAX_MM = 5000.0

#: Where a slicer names the printer, most specific first.  A project saved
#: with no printer preset chosen leaves all of them blank.
_PRINTER_NAME_KEYS: tuple[str, ...] = ("printer_model", "printer_settings_id", "inherits")

#: ``(outline, height)`` -- the bed as each slicer family writes it.
_BED_KEYS: tuple[tuple[str, str], ...] = (
    ("printable_area", "printable_height"),
    ("bed_shape", "max_print_height"),
)

_POINT = re.compile(r"(-?\d+(?:\.\d+)?)x(-?\d+(?:\.\d+)?)")

#: The tag on a setup this module wrote from a slicer file -- the only kind
#: it will write over, and only when asked.
_FROM_FILE = "slicer_file"

#: What a printer outside the catalog is saved under.  No catalog key,
#: bundled profile or vendor spelling starts with it, so the loose prefix
#: matching those lookups use can never hand it another machine's row.
LOCAL_PREFIX = "custom_"


#: How an agent sets a missing model -- the one sentence every hint that
#: reports a missing model ends with, so none of them teaches another way.
AGENT_REMEDY = (
    "Ask the user which printer model they have -- or for a project saved from their slicer, "
    "which already names it -- and call `set_printer_model`."
)

#: The same, for a person at the command line.
CLI_REMEDY = (
    'Fix: kiln set-model "<your printer>"  (for example "Bambu Lab A1"), or '
    "kiln set-model --from-file <a project saved from your slicer>."
)


def names_no_printer(model: object) -> bool:
    """Whether a saved ``printer_model`` names no particular printer: unset,
    or a generic catalog row ("klipper_generic", "default"), which a setup
    from before make and model were asked for could leave behind.  Every
    door that asks the person which printer it is reads this, so a printer
    set up as "Generic Klipper" is asked the same as one with no model."""
    text = str(model or "").strip()
    if not text:
        return True
    from kiln.catalog_keys import GENERIC_ROWS
    from kiln.printer_declaration import CONNECTION_WORDS

    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return slug in GENERIC_ROWS or slug in CONNECTION_WORDS


class SetupFileError(ValueError):
    """The file cannot say which printer it was set up for; the message is
    the sentence to show."""


@dataclass(frozen=True)
class SlicerSetup:
    """What a slicer file says about the printer it was set up for.

    :param printer: The printer as the slicer names it, or ``None`` when
        the file names none.
    :param nozzle_mm: The nozzle size, when every extruder states the same.
    :param nozzle_material: The nozzle material, when the slicer records it.
    :param bed_mm: ``(x, y, z)`` of the printable volume.
    :param material: The filament type of the first extruder.
    """

    path: str
    printer: str | None = None
    nozzle_mm: float | None = None
    nozzle_material: str | None = None
    bed_mm: tuple[float, float, float] | None = None
    material: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "printer": self.printer,
            "nozzle_mm": self.nozzle_mm,
            "nozzle_material": self.nozzle_material,
            "bed_mm": list(self.bed_mm) if self.bed_mm else None,
            "material": self.material,
        }


def _numbers(raw: str | None) -> list[float]:
    out: list[float] = []
    for part in str(raw or "").replace(";", ",").split(","):
        try:
            out.append(float(part))
        except ValueError:
            continue
    return out


def _first_item(raw: str | None) -> str | None:
    """The first entry of a per-extruder value, or ``None`` when it is blank."""
    value = str(raw or "").replace(";", ",").split(",")[0].strip().strip('"')
    return value or None


def _bed_of(settings: dict[str, str]) -> tuple[float, float, float] | None:
    for outline_key, height_key in _BED_KEYS:
        points = [(float(x), float(y)) for x, y in _POINT.findall(settings.get(outline_key, ""))]
        height = _numbers(settings.get(height_key))
        if len(points) >= 3 and height and height[0] > 0:
            xs, ys = [x for x, _ in points], [y for _, y in points]
            return (max(xs) - min(xs), max(ys) - min(ys), height[0])
    return None


def read_slicer_setup(file_path: str) -> SlicerSetup:
    """What the slicer file at *file_path* says about its printer.

    Raises :class:`SetupFileError` for a file that is missing or states no
    slicer settings at all.  A file with settings and no printer chosen is
    read, and its ``printer`` is ``None``.
    """
    from kiln.file_metadata import slicer_settings

    path = os.path.expanduser(str(file_path or "").strip())
    if not path or not os.path.isfile(path):
        raise SetupFileError(f"No file at {file_path!r}.")
    try:
        settings = slicer_settings(path)
    except OSError as exc:
        raise SetupFileError(f"{os.path.basename(path)} could not be read: {_plain_words.said(exc)}.") from exc
    if not settings:
        raise SetupFileError(
            f"{os.path.basename(path)} holds no slicer settings.  Kiln reads a project saved from "
            "Bambu Studio, OrcaSlicer or PrusaSlicer (File > Save Project), or a printer settings "
            "file exported from one of them; a bare model states none."
        )
    sizes = _numbers(settings.get("nozzle_diameter"))
    uniform = bool(sizes) and max(sizes) - min(sizes) <= _NOZZLE_SAME_MM
    return SlicerSetup(
        path=path,
        printer=next((name for key in _PRINTER_NAME_KEYS if (name := _first_item(settings.get(key)))), None),
        nozzle_mm=sizes[0] if uniform else None,
        nozzle_material=_first_item(settings.get("nozzle_type")),
        bed_mm=_bed_of(settings),
        material=_first_item(settings.get("filament_type")),
    )


def _saved_printers(config_path: Path | None) -> tuple[dict[str, dict[str, Any]], str | None, str | None]:
    """``(saved printers by name, the active one's name, the legacy
    top-level model)`` from the config file."""
    from kiln.cli.config import _read_config_file, get_config_path

    raw = _read_config_file(config_path or get_config_path())
    printers = raw.get("printers")
    saved = {str(k): v for k, v in printers.items() if isinstance(v, dict)} if isinstance(printers, dict) else {}
    active = str(raw.get("active_printer") or "").strip() or None
    if active not in saved:
        active = next(iter(saved)) if len(saved) == 1 else None
    return saved, active, str(raw.get("printer_model") or "").strip() or None


def _mm(volume: tuple[float, float, float]) -> str:
    return " x ".join(f"{side:g}" for side in volume) + " mm"


def _held_bed(key: str | None) -> tuple[float, float, float] | None:
    """The bed Kiln holds for *key*: the catalog's, else the one its owner
    stated on this machine."""
    if not key:
        return None
    from kiln.printers.bed_fit import printer_bed_volume

    return printer_bed_volume(key)


def _kit_size_held(key: str | None, printer: str | None) -> tuple[float, float, float] | None:
    """The size recorded for the saved printer *printer* of the catalog
    model *key*, when it is built in several sizes; ``None`` otherwise."""
    from kiln.printers.bed_fit import kit_beds
    from kiln.printers.kit_bed import bed_of

    if not key or not kit_beds(key):
        return None
    kept = bed_of(printer or key, key)
    return kept[0] if kept is not None else None


def _kit_size_note(key: str, printer: str) -> str:
    """For a printer built in several sizes with none recorded: its size read
    off its own configuration now, if it answers, else the one question."""
    from kiln.printers.bed_fit import kit_beds, kit_size_question

    if not kit_beds(key) or _kit_size_held(key, printer) is not None:
        return ""
    try:
        import kiln.server as server
        from kiln.printers.kit_bed import learn_from_printer

        learned = learn_from_printer(server._get_registry().get(printer), key)
    except Exception:  # noqa: BLE001 -- a printer that does not answer is asked about instead
        learned = None
    if learned is not None:
        return f"Its own configuration says it is the {learned[0][0]:g} mm size."
    return kit_size_question(key, printer_name=printer)


def _bed_differs(setup: SlicerSetup, key: str | None) -> bool:
    held = _held_bed(key)
    return bool(setup.bed_mm and held and _bed_differs_from(setup.bed_mm, held))


def _bed_differs_from(bed: Any, held: Any) -> bool:
    return any(abs(a - b) > _BED_SAME_MM for a, b in zip(bed, held, strict=True))


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name or "").lower()).strip("_")


def _file_notes(setup: SlicerSetup, key: str | None, target: str | None, *, bed_taken: bool) -> list[str]:
    """What the file says beside what Kiln holds: the bed against the one
    Kiln works to, the nozzle against the one it slices and checks for.
    *bed_taken* is set when this call takes the file's bed, so there is
    nothing left to say about it."""
    said: list[str] = []
    if not bed_taken and _bed_differs(setup, key):
        said.append(
            f"The file gives a {_mm(setup.bed_mm)} printable volume; Kiln holds "
            f"{_mm(_held_bed(key))} for {key}, and works to that."
        )
        if _written_from_a_file(key):
            said.append("That bed came from an earlier slicer file; pass replace=True to take this file's instead.")
    if setup.nozzle_mm is not None:
        from kiln.assumed_nozzle import assumed_nozzle

        held = assumed_nozzle(target or key, or_only_printer=target is None and key is None)
        if abs(held.diameter_mm - setup.nozzle_mm) > _NOZZLE_SAME_MM:
            material = f" {setup.nozzle_material.replace('_', ' ')}" if setup.nozzle_material else ""
            said.append(
                f"The file is set up for a {setup.nozzle_mm:g} mm{material} nozzle; Kiln has "
                f"{held.diameter_mm:g} mm ({held.sentence('Slices and checks').split(': ', 1)[1].rstrip('.')}). "
                "If the file's size is the one fitted, record it with set_nozzle_state "
                "(https://kiln3d.com) or set it on the printer."
            )
    return said


def _local_key(name: str) -> str:
    """The key a printer outside the catalog is saved under on this machine."""
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return slug if slug.startswith(LOCAL_PREFIX) else f"{LOCAL_PREFIX}{slug}"


def _known_locally(name: str) -> str | None:
    """The key of a printer already set up on this machine that *name*
    spells, or ``None``."""
    from kiln.printers.bed_fit import owner_stated_build_volume

    for key in (re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_"), _local_key(name)):
        if key and owner_stated_build_volume(key) is not None:
            return key
    return None


def _written_from_a_file(key: str) -> bool:
    """Whether the setup saved under *key* is one this module wrote from a
    slicer file, rather than limits its owner typed."""
    from kiln.safety_profiles import get_profile

    try:
        return f"[source: {_FROM_FILE}]" in (get_profile(key).notes or "")
    except KeyError:
        return False


def _set_up_locally(setup: SlicerSetup, key: str | None = None) -> tuple[str, str]:
    """Save the printer *setup* names on this machine, and return ``(its
    key, the sentence that says what was saved)``.

    The bed is the file's.  Every limit is the generic profile's -- read
    from :func:`kiln.safety_profiles.get_profile`, never from the file.
    *key* is the key to save under when the printer is already set up.
    """
    from kiln.safety_profiles import get_profile, set_local_printer_override

    if not (setup.printer and setup.bed_mm):
        raise ValueError("the file names no printer or states no bed")
    key = key or _local_key(setup.printer)
    generic = get_profile("default")
    set_local_printer_override(
        key,
        {
            "display_name": setup.printer,
            "max_hotend_temp": generic.max_hotend_temp,
            "max_bed_temp": generic.max_bed_temp,
            "max_feedrate": generic.max_feedrate,
            "build_volume": [float(side) for side in setup.bed_mm],
            "notes": (
                f"Set up from the slicer file {os.path.basename(setup.path)}: the bed is the file's, "
                "the temperature and speed limits are Kiln's generic ones."
            ),
        },
        source=_FROM_FILE,
    )
    return key, (
        f"{setup.printer} is not in Kiln's catalog, so it was set up on this machine from the file: "
        f"a {_mm(setup.bed_mm)} bed, and Kiln's generic limits ({generic.max_hotend_temp:g} C nozzle, "
        f"{generic.max_bed_temp:g} C bed).  Kiln lays slices out on that bed and measures designs against "
        "it; it has no tuned profile or motion record for this printer."
    )


def _bed_given(bed_mm: Any, bed_source: str | None, bed_confirmed: bool) -> tuple[tuple[float, float, float] | None, dict[str, Any] | None]:
    """``(the bed, None)`` from a caller's ``bed_mm``, or ``(None, the refusal)``.

    A bed is recorded only with where it came from and the person's yes:
    the agent finds the size the maker publishes, shows it with its page,
    and the person confirms it.  Never a size the person was asked to know.
    """
    try:
        bed = tuple(float(side) for side in bed_mm)
    except (TypeError, ValueError, OverflowError):
        bed = ()
    # Each side inside the range, so one that is no number at all is refused.
    if len(bed) != 3 or not all(_BED_MIN_MM <= side <= _BED_MAX_MM for side in bed):
        return None, _refused(
            "INVALID_BED",
            f"bed_mm is the bed's size in mm, [x, y, z], each between {_BED_MIN_MM:g} and {_BED_MAX_MM:g}.",
        )
    if not str(bed_source or "").strip():
        return None, _refused(
            "BED_SOURCE_REQUIRED",
            "Say where the bed size came from in bed_source: the maker's spec page or manual. Nothing was "
            "changed.  Never a guessed size.",
        )
    if not bed_confirmed:
        return None, _refused(
            "BED_NEEDS_A_YES",
            f"Show the person the bed size ({_mm(bed)}) and where it came from ({str(bed_source).strip()}), "
            "and call again with bed_confirmed=True once they say it is right.  Nothing was changed.",
        )
    return bed, None  # type: ignore[return-value]


def _record_bed(key: str, bed: tuple[float, float, float], bed_source: str, *, printer: str | None = None) -> str:
    """Save *bed* as the bed of *key*, a printer outside the catalog (or
    the size of one built in several sizes), and say so.  A web page is the maker's published spec; anything else (a
    manual, the person's own measurement) is recorded as the owner's word."""
    from kiln.printers.bed_fit import kit_beds
    from kiln.safety_profiles import BED_FROM_MAKER_SPEC, BED_FROM_OWNER, set_local_printer_bed

    where = str(bed_source).strip()
    kind = BED_FROM_MAKER_SPEC if re.match(r"https?://", where, re.IGNORECASE) else BED_FROM_OWNER
    if kit_beds(key) and printer:
        # One of its maker's sizes, kept on this printer's own entry: its limits stay its own.
        from kiln.printers.kit_bed import remember

        remember(printer, bed, kind=kind, where=where)
        return f"Kiln checks {printer}'s prints against the {_mm(bed)} bed of the size its owner built."
    set_local_printer_bed(key, bed, kind=kind, where=where)
    return f"Kiln checks its prints against the {_mm(bed)} bed from {where}, confirmed by its owner."


def set_printer_model(
    printer_model: str | None = None,
    *,
    printer_make: str | None = None,
    slicer_file: str | None = None,
    printer_name: str | None = None,
    replace: bool = False,
    bed_mm: Any = None,
    bed_source: str | None = None,
    bed_confirmed: bool = False,
    owner_says_so: bool = False,
    said_by: dict[str, str] | None = None,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """Set which model a saved printer is, from a name or a slicer file.

    Exactly one of *printer_model* and *slicer_file*.  The printer is
    *printer_name*, else the active one.  Returns a dict every door hands
    back as it is: ``success``; ``applied`` (the config was changed);
    ``code`` on a refusal; ``printer``, ``printer_model``, ``previous``;
    ``recognised``, ``in_catalogue`` and ``close_matches``; ``file`` (what
    a slicer file said) and ``notes`` (its bed and nozzle beside Kiln's);
    ``message``.

    The config gets one field of one entry, and only when the model is
    known -- in the catalog, set up on this machine, or declared with its
    make (:mod:`kiln.printer_declaration`) -- suits the printer's
    connection, and replaces no other model unasked.  A declared printer
    outside the catalog is recorded as ``<make>_<model>`` under the
    generic limits; one given by a file that states its bed is set up on
    this machine, and *replace* also lets a newer file correct that bed.
    A catalog model is refused for a saved Bambu Lab printer whose own
    serial number names another catalog model
    (``MODEL_DISAGREES_WITH_PRINTER``); nothing is written.  Its owner can
    say the model is right for that machine (*owner_says_so*): the answer is
    then ``OWNER_MUST_SAY_SO`` with the ``statement`` and the ``question`` a
    person confirms, and a door that has proven a person answered calls
    again with *said_by* (:func:`person_said`), which writes the model and
    the statement on the printer's record
    (:data:`kiln.printer_model_check.STATEMENT_FIELD`).  Any later change of
    its model takes the statement back.
    A printer outside the catalog with no file gets its bed from
    *bed_mm*: the size its maker publishes, *bed_source* saying where, and
    *bed_confirmed* the person's yes (:func:`_bed_given`); only *replace*
    lets it correct a bed already recorded.  A catalog printer's bed is
    the catalog's, and is never taken from a caller, except for a printer
    built in several sizes, where *bed_mm* is the one of its maker's sizes
    its owner built (``NOT_ONE_OF_ITS_SIZES`` otherwise).
    Refused outright on the hosted server, before any file is opened.
    """
    from kiln.printer_profile_ids import resolve_declared_model
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        # One config file serves every account there, and a path names a
        # file on the server: neither is the caller's.
        return _refused(
            "LOCAL_ONLY",
            "Setting a printer's model changes the printers saved on your own computer, so it runs "
            "where Kiln is installed, not on Kiln's servers (https://kiln3d.com/install).",
        )

    named = str(printer_model or "").strip()
    file_given = str(slicer_file or "").strip()
    if bool(named) == bool(file_given):
        return _refused("INVALID_ARGS", "Give either printer_model or slicer_file, not both and not neither.")
    bed: tuple[float, float, float] | None = None
    if bed_mm is not None:
        if file_given:
            return _refused("INVALID_ARGS", "A slicer file states its own bed; give bed_mm only with printer_model.")
        bed, refusal = _bed_given(bed_mm, bed_source, bed_confirmed)
        if refusal is not None:
            return refusal

    setup: SlicerSetup | None = None
    if file_given:
        try:
            setup = read_slicer_setup(file_given)
        except SetupFileError as exc:
            return _refused("SETUP_FILE_UNREADABLE", str(exc))
        if setup.printer is None:
            return _refused(
                "NO_PRINTER_IN_FILE",
                f"{os.path.basename(setup.path)} was saved with no printer chosen, so it cannot say "
                "which printer it is for.  Pick the printer in the slicer and save the project again, "
                "or name the model directly.",
                file=setup.to_dict(),
            )
        named = setup.printer

    # Which model this is: the catalog's, else one already set up on this
    # machine, else -- from a file that states its bed -- one to set up now.
    key, close = resolve_declared_model(named)
    in_catalog = key is not None
    key = key or _known_locally(named)
    has_bed = setup is not None and setup.bed_mm is not None
    create = key is None and has_bed
    # A setup this module wrote from an earlier file is a newer file's to
    # correct, when asked.  Limits an owner typed are never written over.
    refresh = (
        replace and not in_catalog and key is not None and setup is not None
        and _bed_differs(setup, key) and _written_from_a_file(key)
    )
    if create:
        key = _local_key(named)

    saved, active, legacy_model = _saved_printers(config_path)
    wanted = str(printer_name or "").strip()
    target = wanted or active
    if key is None and bed is not None and target in saved:
        # A bed for the model this printer is already set up as, written the
        # way Kiln saved it ("prusa_mk2_5s"): no make is needed to say it.
        current = str(saved[target].get("printer_model") or "").strip()
        if current and _slug(current) == _slug(named):
            key = current
    if bed is not None and in_catalog:
        from kiln.printers.bed_fit import get_build_volume, kit_bed_named, kit_beds

        if kit_beds(key):
            built = kit_bed_named(key, bed)
            if built is None:
                sizes = ", ".join("[" + ", ".join(f"{v:g}" for v in size) + "]" for size in kit_beds(key))
                return _refused(
                    "NOT_ONE_OF_ITS_SIZES",
                    f"{key} is built in these sizes: {sizes}. The bed given is none of them, so nothing was "
                    "changed; give the one its owner built.",
                )
            bed = built
        else:
            held = get_build_volume(key)
            return _refused(
                "BED_IS_THE_CATALOGUES",  # spelling-ok: wire key
                f"{key} is in Kiln's catalog, and Kiln checks its prints against the catalog's bed"
                f"{f' ({_mm(held)})' if held else ''}, never one given here.  Nothing was changed; set the "
                "model without bed_mm.",
            )

    # A model the catalog does not know, named with no file: recorded as
    # the printer its make and model say, under the generic limits.
    declared = None
    undeclared: Any = None
    if key is None and setup is None:
        from kiln.printer_declaration import PrinterDeclarationError, declare_printer

        kind_of_target = str((saved.get(target) or {}).get("type") or "") if target else ""
        try:
            declared = declare_printer(printer_make, named, printer_type=kind_of_target)
        except PrinterDeclarationError as exc:
            undeclared = exc
            close = close or exc.close_matches
        else:
            key = declared.model_key

    out: dict[str, Any] = {
        "success": True,
        "applied": False,
        "printer": target,
        "printer_model": key,
        "previous": None,
        "recognised": key is not None and declared is None,  # spelling-ok: wire key
        "in_catalogue": in_catalog,  # spelling-ok: wire key
        "close_matches": close,
    }
    if declared is not None:
        out["declared"] = {"make": declared.make, "label": declared.model_key}
    notes: list[str] = []
    if setup is not None:
        out["file"] = setup.to_dict()
        notes = out["notes"] = _file_notes(
            setup, None if create else key, target if target in saved else None, bed_taken=create or refresh,
        )

    def refused(code: str, message: str) -> dict[str, Any]:
        return _refused(code, message, **{k: v for k, v in out.items() if k not in ("success", "applied")})

    if key is None:
        nearest = f"  Closest in the catalog: {', '.join(close)}." if close else ""
        if setup is not None:
            return refused(
                "UNKNOWN_MODEL",
                f"{named!r} is not a printer in Kiln's catalog, so nothing was changed.{nearest}  If one "
                "of those is the same machine, name it.  This file names the printer and not its bed; a "
                "project saved with the printer chosen states both, and the bed is what Kiln needs to set "
                "it up.",
            )
        if getattr(undeclared, "code", "") == "INVALID_PRINTER_MODEL":
            return refused("INVALID_PRINTER_MODEL", f"{undeclared.message}  Nothing was changed.")
        return refused(
            "UNKNOWN_MODEL",
            f"{named!r} is not a printer in Kiln's catalog, so nothing was changed.{nearest}  If one of "
            "those is the same machine, name it.  Otherwise say who makes it (printer_make, or --make) and Kiln records "
            "it as that printer under generic safe limits; or hand Kiln a project saved from your slicer with "
            "this printer chosen, whose bed size lets Kiln set it up fully.",
        )
    if wanted and wanted not in saved:
        return refused(
            "PRINTER_NOT_FOUND", f"No saved printer is named {wanted!r}.  Saved: {', '.join(saved) or 'none'}.",
        )
    if target is None:
        if create:
            how = "name which one with printer_name" if saved else "add the printer with register_printer"
            out["printer_model"] = None
            said = (
                f"{named} is not in Kiln's catalog, and the file gives its bed, so Kiln can set it up.  "
                f"Nothing was changed yet: {how}, then run this again."
            )
        else:
            how = (
                "name which one with printer_name" if saved
                else f'add one with register_printer(printer_model="{key}")'
            )
            where = (
                "in Kiln's catalog" if in_catalog
                else "a printer Kiln has no record for yet" if declared is not None
                else "set up on this machine"
            )
            said = f"This is {key}, {where}.  No printer was changed: {how}."
        out["message"] = " ".join([said, *notes])
        return out

    entry = saved[target]
    previous = str(entry.get("printer_model") or "").strip() or (legacy_model if target == active else None)
    out["previous"] = previous
    # A previous value Kiln does not recognize was never doing anything.
    previous_key = (resolve_declared_model(previous)[0] or _known_locally(previous)) if previous else None
    stated = _kit_size_held(key, target) if in_catalog else _held_bed(key)
    if bed is not None and stated is not None and not replace:
        if _bed_differs_from(bed, stated):
            return refused(
                "BED_ALREADY_SET",
                f"Kiln already holds a {_mm(stated)} bed for {key}, and this says {_mm(bed)}.  Nothing was "
                "changed; pass replace=True if the new size is right.",
            )
        # The same size again: the one on record stays as it was written.
        bed = None
        notes = [f"Kiln already holds its {_mm(stated)} bed.", *notes]
    disagreement = _serial_check(entry, key) if in_catalog else None
    statement: dict[str, Any] | None = None
    if disagreement is not None and (owner_says_so or said_by is not None):
        statement, question = _statement(entry, key, disagreement, target)
        if said_by is None or said_by.get("how") not in _PERSON_PROOFS:
            return {**refused(
                "OWNER_MUST_SAY_SO",
                f"Only the printer's owner can say this, and only after reading it: {question}.  Nothing "
                "was changed yet.",
            ), "statement": statement, "question": question}
        statement = {**statement, **said_by}
        replace = True
    if previous == key and not refresh and statement is None:
        said = [_record_bed(key, bed, str(bed_source), printer=target)] if bed is not None else []
        out["applied"] = bool(said)
        out["message"] = " ".join([f"{target} is already set up as {key}.", *said, *notes])
        return out

    kind = str(entry.get("type") or "").strip().lower()
    if kind and in_catalog and (key.startswith("bambu_") != (kind == "bambu")):
        return refused(
            "MODEL_DOES_NOT_SUIT_PRINTER",
            f"{target} is saved as a {kind} connection, and {key} is not a printer that connection "
            "reaches.  Nothing was changed; name the printer this model belongs to.",
        )
    if disagreement is not None and statement is None:
        return refused("MODEL_DISAGREES_WITH_PRINTER", _disagreement_sentence(disagreement, target))
    if previous_key and previous_key != key and not replace:
        return refused(
            "MODEL_ALREADY_SET",
            f"{target} is set up as {previous_key}, and this says {key}.  Nothing was changed: the "
            "model decides the bed and temperature limits Kiln checks against.  Pass replace=True if "
            f"{key} is right, or name the printer it belongs to.",
        )

    from kiln.cli.config import set_printer_model as _write
    from kiln.printer_model_resolver import invalidate_cache

    if create or refresh:
        try:
            key, said = _set_up_locally(setup, key)
        except ValueError as exc:
            return refused("LOCAL_SETUP_REFUSED", f"{named} could not be set up on this machine: {_plain_words.said(exc)}")
    elif in_catalog:
        said = "Kiln checks its prints against that model's bed and temperature limits and slices with its profile."
    elif declared is not None:
        said = declared.note
    else:
        said = "Kiln lays its slices out on the bed saved for it on this machine, under its generic limits."
    if previous != key or statement is not None:
        _write(target, key, config_path=config_path, statement=statement)
        invalidate_cache()
    if bed is not None:
        said = f"{said} {_record_bed(key, bed, str(bed_source), printer=target)}"
    elif in_catalog and (size_note := _kit_size_note(key, target)):
        said = f"{said} {size_note}"
    out["applied"] = True
    # The model is set: fetch its record now, and say once what an install
    # that could not get it is held to (the same engine every setup door
    # reaches through PrinterAdapter.set_safety_profile).
    # A printer Kiln lists and cannot drive, or has not tried on hardware,
    # is told so here, in the sentence every door shares.  Warming the record
    # queues that sentence for the start-up door too; this door says it
    # itself, so it takes it back out and the limits note stays a limits note.
    try:
        from kiln.printer_support import support_for, support_sentence

        support = support_for(key)
        said_support = support_sentence(key) if support is not None else None
    except Exception:  # noqa: BLE001 -- a setup never fails over the sentence
        support, said_support = None, None
    try:
        from kiln.safety_profiles import pending_limits_nudge, take_pending_sentence, warm_profile

        warm_profile(key)
        take_pending_sentence(said_support)
        limits_note = pending_limits_nudge(key)
    except Exception:  # noqa: BLE001 -- a setup never fails over the record
        limits_note = None
    if limits_note:
        out["limits_note"] = limits_note
        notes = [*notes, limits_note]
    if support is not None and said_support:
        out["support"] = support.state
        notes = [*notes, said_support]
    # A model sliced for more than one nozzle whose maker's slicer is missing
    # or too old here: said once per printer, at every door that sets one up.
    from kiln.maker_slicer_notes import setup_line

    two_nozzles = setup_line(key)
    if two_nozzles:
        out["two_nozzles"] = two_nozzles
        notes = [*notes, two_nozzles]
    was = f" (was {previous})" if previous and previous != key else ""
    if statement is not None:
        from kiln.printer_model_check import statement_text

        out["statement"] = statement
        notes = [
            f"Kiln has recorded its owner's word that {statement_text(statement, target)}; setting its model "
            "to what it reports takes that back.",
            *notes,
        ]
    out["message"] = " ".join([f"{target} is now set up as {key}{was}.", said, *notes])
    return out


#: The proofs a person's statement may rest on: a person at a terminal, or a
#: code shown on this computer's screen and typed back.
_PERSON_PROOFS = ("user_terminal", "user_code")


def person_said(how: str) -> dict[str, str]:
    """``said_by`` for a door that has proven a person answered, *how* naming the proof."""
    from datetime import datetime, timezone

    from kiln.consent_windows import local_identity

    return {"how": how, "by": local_identity(), "said_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def _serial_check(entry: dict[str, Any], key: str) -> Any:
    """The disagreement between *key* and the model a saved Bambu Lab printer's serial number names, or ``None``.

    Only a serial number whose prefix Kiln knows says anything, only when it
    names a catalog model other than *key*, and not when the printer's
    owner has said *key* is right for this machine.
    """
    if str(entry.get("type") or "").strip().lower() != "bambu":
        return None
    try:
        from kiln.printer_model_check import ModelCheck, _row, entry_statement, statement_covers
        from kiln.printers.bambu import model_of_serial

        named = _row(model_of_serial(entry.get("serial")))
        if named is None or named == key or statement_covers(entry_statement(entry), key, named):
            return None
        return ModelCheck("differs", key, key, named)
    except Exception:  # noqa: BLE001 -- a serial number Kiln cannot read says nothing
        return None


def _disagreement_sentence(check: Any, target: str) -> str:
    from kiln.printer_model_check import settle

    return (
        f"{target}'s serial number is {check.reported_name}'s, and this says {check.declared_name}.  "
        "Nothing was changed: the model decides the moves Kiln sends and the limits it checks prints "
        f"against, and another printer's are wrong for this one.  " + settle(check, target)
    )


def _statement(entry: dict[str, Any], key: str, check: Any, target: str) -> tuple[dict[str, Any], str]:
    """The statement a person confirms for *key* on this printer, and its words."""
    from kiln.printer_model_check import statement_text, upgrade_between

    statement: dict[str, Any] = {"serial": str(entry.get("serial") or "").strip(), "model": key}
    upgrade = upgrade_between(check.reported_row, key)
    if upgrade is not None:
        statement["upgrade"] = upgrade
    return statement, statement_text(statement, target)


def _refused(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"success": False, "applied": False, "code": code, "error": message, **extra}


__all__ = [
    "AGENT_REMEDY",
    "CLI_REMEDY",
    "LOCAL_PREFIX",
    "SetupFileError",
    "SlicerSetup",
    "read_slicer_setup",
    "set_printer_model",
]
