"""Bed-fit safety checks for FDM printers."""
from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from kiln import binary_gcode, step_import
from kiln.gcode import _MAX_SCAN_BYTES, GCODE_NUMBER, PRINT_START_LINE, axis_value, axis_word_pattern
from kiln.gcode_metadata import read_member_text, sliced_gcode_member
from kiln.printers.start_macros import CANNOT_TELL, HOMES, NEVER_HOME, called_word, macro_homing, printer_macros
from kiln.untrusted_zip import UntrustedZipFile

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Printer intelligence lookup
# ---------------------------------------------------------------------------

_PRINTER_INTELLIGENCE_PATH = (
    Path(__file__).resolve().parent.parent / "data" / "printer_intelligence.json"
)
_printer_intelligence_cache: dict[str, Any] | None = None


_BUILD_VOLUME_OVERRIDES: dict[str, tuple[float, float, float]] = {
    "bambu_x1": (256.0, 256.0, 256.0),
}

#: A size written at the end of a printer's name ("voron_2_4_350").
_SIZE_SPELLED = re.compile(r"^(?P<base>.+?)[_\s-]*(?P<size>\d{3})(?:mm)?$")


def _load_printer_intelligence() -> dict[str, Any]:
    """Load printer_intelligence.json (cached)."""
    global _printer_intelligence_cache  # noqa: PLW0603
    if _printer_intelligence_cache is None:
        with open(_PRINTER_INTELLIGENCE_PATH, encoding="utf-8") as f:
            _printer_intelligence_cache = json.load(f)
    return _printer_intelligence_cache


def _normalize_printer_id(printer_id: str) -> str:
    value = printer_id.lower().strip()
    value = re.sub(r"[^a-z0-9]+", "_", value)
    value = re.sub(r"_+", "_", value).strip("_")
    return value


def _printer_id_candidates(printer_id: str | None, *, typos: bool = True) -> list[str]:
    """Spellings to try for *printer_id*; ``typos`` as :func:`kiln.catalog_keys.printer_key_candidates` takes it."""
    if not printer_id:
        return []
    normalized = _normalize_printer_id(printer_id)
    if not normalized:
        return []

    candidates = [normalized]
    if normalized.startswith("creality_"):
        candidates.insert(0, normalized.removeprefix("creality_"))

    vendor_stripped = normalized
    for token in (
        "bambu_lab_",
        "original_prusa_",
        "prusa_research_",
        "creality_",
    ):
        if vendor_stripped.startswith(token):
            vendor_stripped = vendor_stripped.removeprefix(token)
            if token == "bambu_lab_":
                vendor_stripped = "bambu_" + vendor_stripped
            elif token in ("original_prusa_", "prusa_research_"):
                vendor_stripped = "prusa_" + vendor_stripped
            candidates.append(vendor_stripped)

    for candidate in list(candidates):
        candidates.append(re.sub(r"([a-z])_(\d)", r"\1\2", candidate))

    aliases = {
        "x1": "bambu_x1",
        "x1c": "bambu_x1c",
        "a1": "bambu_a1",
        "a1_mini": "bambu_a1_mini",
        "p1s": "bambu_p1s",
        "p1p": "bambu_p1p",
        "mk3s": "prusa_mk3s",
        "mk4": "prusa_mk4",
        "mini": "prusa_mini",
        "xl": "prusa_xl",
    }
    for candidate in list(candidates):
        if candidate in aliases:
            candidates.append(aliases[candidate])

    from kiln.catalog_keys import printer_key_candidates

    candidates.extend(printer_key_candidates(printer_id, typos=typos))

    seen: set[str] = set()
    ordered: list[str] = []
    for candidate in candidates:
        if candidate and candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return ordered


def _lookup_build_volume_exact(
    candidate: str,
) -> tuple[float, float, float] | None:
    from kiln.catalog_keys import GENERIC_ROWS

    if candidate in GENERIC_ROWS:
        return None
    if candidate in _BUILD_VOLUME_OVERRIDES:
        return _BUILD_VOLUME_OVERRIDES[candidate]
    roster = _load_printer_intelligence()
    if candidate not in roster:
        sized = _kit_size_spelled(candidate)
        return sized[1] if sized is not None else None
    if kit_beds(candidate):
        return _kit_size(candidate, candidate)
    from kiln.printer_intelligence import build_volume_for

    resolved = build_volume_for(candidate)
    if resolved is not None:
        return resolved[1]
    return _rated_build_volume(roster.get(candidate))


def _rated_build_volume(row: Any) -> tuple[float, float, float] | None:
    """The roster row's ``rated_build_volume_mm`` as a tuple, or ``None``."""
    volume = row.get("rated_build_volume_mm") if isinstance(row, dict) else None
    if not isinstance(volume, (list, tuple)) or len(volume) != 3:
        return None
    try:
        x, y, z = (float(v) for v in volume)
    except (TypeError, ValueError):
        return None
    return (x, y, z) if min(x, y, z) > 0 else None


def kit_beds(printer_id: str | None) -> tuple[tuple[float, float, float], ...]:
    """Every size the maker builds the catalog row *printer_id* in, when it
    builds more than one (``kit_beds_mm``); ``()`` for a printer of one size.
    Which one a printer is comes from its own configuration or its owner
    (:mod:`kiln.printers.kit_bed`); until then it is held to the smallest."""
    row = _load_printer_intelligence().get(printer_id or "")
    sizes = row.get("kit_beds_mm") if isinstance(row, dict) else None
    found = tuple(bed for bed in (_rated_build_volume({"rated_build_volume_mm": s}) for s in sizes or ()) if bed)
    return found if len(found) > 1 else ()


def _kit_size_spelled(candidate: str) -> tuple[str, tuple[float, float, float]] | None:
    """``(kit row, bed)`` when *candidate* is a kit printer's name with one of
    its maker's sizes written at the end ("voron_2_4_350"), else ``None``."""
    match = _SIZE_SPELLED.match(candidate)
    if match is None:
        return None
    row = catalog_printer_id(match.group("base"), typos=False)
    size = float(match.group("size"))
    return next(((row, bed) for bed in kit_beds(row) if bed[0] == size), None) if row else None


def _kit_size(row: str, asked: str | None) -> tuple[float, float, float]:
    """The size the printer *asked* names is, for the kit *row*: its own,
    else the smallest the maker builds."""
    from kiln.printers.kit_bed import bed_of

    kept = bed_of(asked or row, row)
    return kept[0] if kept is not None else min(kit_beds(row))


def kit_bed_named(printer_id: str | None, bed: Any) -> tuple[float, float, float] | None:
    """*bed* when it is one of the sizes the maker builds *printer_id*'s
    catalog row in (each side within a millimeter), else ``None``."""
    row = catalog_printer_id(printer_id, typos=False) if printer_id else None
    try:
        wanted = tuple(float(side) for side in bed)
    except (TypeError, ValueError):
        return None
    return next((size for size in kit_beds(row) if len(wanted) == 3
                 and all(abs(a - b) <= 1.0 for a, b in zip(size, wanted, strict=True))), None)


def kit_size_question(row: str, *, printer_name: str | None = None) -> str:
    """The one question for a printer built in several sizes whose size Kiln
    does not know: which of the maker's sizes it is, and how to record it."""
    sizes = kit_beds(row)
    name = get_printer_display_name(row) or row
    listed = ", ".join(f"{bed[0]:g} mm ({_bed_words(bed)})" for bed in sizes)
    named = f'printer_name="{printer_name}", ' if printer_name else ""
    return (
        f"The {name} is built in {_joined([f'{bed[0]:g}' for bed in sizes])} mm sizes, and Kiln does not know "
        f"which one this is, so it checked against the smallest. Kiln reads the size from the printer's own "
        f"configuration when it is set up or starts a print; to settle it now, ask the person which size they "
        f"built: {listed}. Record their answer with set_printer_model({named}printer_model=\"{row}\", "
        'bed_mm=[x, y, z], bed_source="the size its owner built", bed_confirmed=True). Never pick a size for them.'
    )


def _bed_words(bed: tuple[float, float, float]) -> str:
    return "[" + ", ".join(f"{side:g}" for side in bed) + "]"


def build_volume_exact(printer_id: str | None) -> tuple[float, float, float] | None:
    """The bed for EXACTLY the roster id *printer_id* spells (normalized, never a prefix match and never ``default``): the record's, else the roster's rated bed."""
    key = _normalize_printer_id(printer_id or "") if printer_id else ""
    return _lookup_build_volume_exact(key) if key else None


def catalog_printer_id(printer_id: str | None, *, typos: bool = True) -> str | None:
    """The roster id *printer_id* spells, or ``None`` -- never ``default``.

    ``typos=False`` accepts a spelling of a row (its id, its name, its name
    with the maker's) and never a one-letter guess, for a reader of a fact
    that belongs to one model only.
    """
    from kiln.catalog_keys import GENERIC_ROWS

    roster = _load_printer_intelligence()
    for candidate in _printer_id_candidates(printer_id, typos=typos):
        if candidate not in GENERIC_ROWS and not candidate.startswith("_") and candidate in roster:
            return candidate
        if candidate in _BUILD_VOLUME_OVERRIDES:
            return candidate
        if candidate not in roster and (sized := _kit_size_spelled(candidate)) is not None:
            return sized[0]
    return None


def no_bed_reason(
    printer_id: str | None, *, instead: str | None, needed_for: str = "lay the part out on",
) -> str:
    """Why *printer_id* has no bed to lay a part out on, as a sentence that names the fix."""
    label = str(printer_id or "").strip()
    listed = catalog_printer_id(label) if label else None
    if listed is None:
        tail = f"; {instead}, or use a supported printer model id" if instead else ""
        return (
            f"Unknown printer_id {label!r}: it is not a printer model Kiln supports, "
            "and no printer you registered by that name has its model on record "
            f"(set_printer_model records it){tail}."
        )
    try:
        from kiln._pro_catalog_bridge import unanswered

        why = unanswered(listed)
    except Exception:  # noqa: BLE001
        why = None
    why = why or "sign in free and Kiln fetches it the next time this printer is set up"
    tail = f"; {instead} to go on without it" if instead else ""
    return (
        f"Kiln knows the {listed} but this install holds no record for it, so it has no "
        f"bed to {needed_for}: {why.rstrip('.')}. Nothing is guessed{tail}."
    )


def get_build_volume(printer_id: str | None) -> tuple[float, float, float] | None:
    """Return (x, y, z) build volume in mm for a known printer_id."""
    resolved = resolve_build_volume(printer_id)
    return resolved[1] if resolved else None


def resolve_build_volume_printer_id(printer_id: str | None) -> str | None:
    """Return the canonical id that provided a known build volume."""
    resolved = resolve_build_volume(printer_id)
    return resolved[0] if resolved else None


def resolve_build_volume(
    printer_id: str | None,
) -> tuple[str, tuple[float, float, float]] | None:
    """Return ``(canonical_printer_id, build_volume_mm)`` if known."""
    for candidate in _printer_id_candidates(printer_id):
        looked_up = _lookup_build_volume_exact(candidate)
        if looked_up is not None and kit_beds(candidate):
            looked_up = _kit_size(candidate, printer_id)
        if looked_up is not None:
            sized = _kit_size_spelled(candidate) if candidate not in _load_printer_intelligence() else None
            return (sized[0] if sized else candidate), looked_up
    model = _model_of_named_printer(printer_id)
    if model and _normalize_printer_id(model) != _normalize_printer_id(printer_id):
        for candidate in _printer_id_candidates(model):
            looked_up = _lookup_build_volume_exact(candidate)
            if looked_up is not None and kit_beds(candidate):
                looked_up = _kit_size(candidate, printer_id)
            if looked_up is not None:
                return candidate, looked_up
    return None


def _model_of_named_printer(printer_id: str | None) -> str | None:
    """The model recorded for the printer its owner named *printer_id*, or ``None``."""
    if not printer_id:
        return None
    try:
        from kiln.printer_model_resolver import resolve_printer_model_for

        return resolve_printer_model_for(str(printer_id))
    except Exception:  # noqa: BLE001 - an unreadable config is no printer
        logger.debug("printer name lookup failed for %r", printer_id, exc_info=True)
        return None


class UnknownPrinterError(ValueError):
    """A ``printer_id`` that names neither a printer model Kiln supports nor a printer of the caller's with its model on record."""


def require_build_volume(
    printer_id: str, *, instead: str,
) -> tuple[str, tuple[float, float, float]]:
    """:func:`resolve_build_volume`, or :class:`UnknownPrinterError` naming both readings of *printer_id* and what to do *instead*."""
    resolved = resolve_build_volume(printer_id)
    if resolved is None:
        raise UnknownPrinterError(no_bed_reason(printer_id, instead=instead))
    return resolved


def owner_stated_build_volume(printer_id: str | None) -> tuple[float, float, float] | None:
    """The bed its owner stated on this machine for a printer the catalog has no row for, or ``None``."""
    stated = _owner_stated(printer_id)
    return stated[1] if stated is not None else None


def _owner_stated(printer_id: str | None) -> tuple[str, tuple[float, float, float]] | None:
    """``(the key it is saved under, the bed)`` for :func:`owner_stated_build_volume`."""
    if catalog_printer_id(printer_id) is not None:
        return None
    from kiln.catalog_keys import GENERIC_ROWS
    from kiln.safety_profiles import local_printer_build_volume

    for candidate in _printer_id_candidates(printer_id):
        stated = local_printer_build_volume(candidate) if candidate not in GENERIC_ROWS else None
        if stated is not None:
            return candidate, stated
    return None


# : The bed came from Kiln's catalog
BED_FROM_CATALOG = "catalogue"  # spelling-ok: wire key
#: A printer built in several sizes whose size Kiln does not know yet: held
#: to the smallest its maker builds.
BED_FROM_KIT_SMALLEST = "kit_smallest"
#: A sliced file held to the height the nozzles it prints with reach.
BED_FROM_NOZZLES = "nozzles"
#: The slicers whose files are trusted to raise a printer's height by the
#: nozzles they name: each places a part only on a nozzle that reaches it.
_KEEPS_NOZZLE_HEIGHTS = frozenset({"BambuStudio"})


@dataclass(frozen=True)
class PrinterBed:
    """A bed a part is checked against."""

    volume: tuple[float, float, float]
    printer_id: str
    source: str
    where: str = ""

    @property
    def said(self) -> str:
        """Whose bed it is, as a clause: "the bed this printer's own configuration states"."""
        from kiln import safety_profiles as sp

        if self.source in (BED_FROM_CATALOG, sp.BED_FROM_OWNER, sp.BED_FROM_MAKER_SPEC) and kit_beds(self.printer_id):
            name = get_printer_display_name(self.printer_id) or self.printer_id
            return (f"the {self.volume[0]:g} mm {name}'s limits as its maker ships it; if this printer was set up "
                    "to reach further, Kiln reads its own settings when it is set up or starts a print")
        if self.source == BED_FROM_CATALOG:
            return "the bed in Kiln's catalog"
        if self.source == BED_FROM_NOZZLES:
            return "the height the nozzles this file prints with reach"
        if self.source == BED_FROM_KIT_SMALLEST:
            name = get_printer_display_name(self.printer_id) or self.printer_id
            return f"the smallest size the {name} is built in, since Kiln does not know which size this one is"
        if self.source == sp.BED_FROM_PRINTER:
            return "the bed this printer's own configuration states"
        if self.source == sp.BED_FROM_MAKER_SPEC:
            where = f" ({self.where})" if self.where else ""
            return f"the bed its maker publishes{where}, confirmed by its owner"
        if self.source == sp.BED_FROM_SLICER_FILE:
            return "the bed from the slicer project it was set up from"
        return "the bed its owner stated"

    def to_dict(self) -> dict[str, Any]:
        out = {
            "bed_mm": list(self.volume), "printer_id": self.printer_id, "source": self.source,
            "from": self.where or None, "said": self.said,
        }
        if self.source == BED_FROM_KIT_SMALLEST:
            out["question"] = kit_size_question(self.printer_id)
        return out


def printer_bed(printer_id: str | None) -> PrinterBed | None:
    """The bed every fit check holds a part to, or ``None`` when Kiln has none."""
    if not printer_id:
        return None
    for spelling in dict.fromkeys(s for s in (printer_id, _model_of_named_printer(printer_id)) if s):
        row = catalog_printer_id(spelling)
        if row is not None and kit_beds(row):
            # Built in several sizes: the size this one is, and where that was said.
            sized = _kit_size_spelled(_normalize_printer_id(spelling))
            if sized is not None:
                return PrinterBed(sized[1], row, BED_FROM_CATALOG)
            from kiln.printers.kit_bed import bed_of

            kept = bed_of(str(printer_id), row)
            if kept is not None:
                return PrinterBed(kept[0], row, kept[1], kept[2])
            return PrinterBed(min(kit_beds(row)), row, BED_FROM_KIT_SMALLEST)
    cataloged = get_build_volume(printer_id)
    if cataloged is not None:
        return PrinterBed(cataloged, str(printer_id), BED_FROM_CATALOG)
    for spelling in dict.fromkeys(s for s in (printer_id, _model_of_named_printer(printer_id)) if s):
        stated = _owner_stated(spelling)
        if stated is None:
            continue
        from kiln.safety_profiles import BED_FROM_OWNER, local_printer_bed_source

        kind, where = local_printer_bed_source(stated[0]) or (BED_FROM_OWNER, "")
        return PrinterBed(stated[1], stated[0], kind, where)
    return None


def two_nozzle_bed(printer_id: str | None) -> PrinterBed | None:
    """The bed *printer_id*'s record states for slicing with more than one
    nozzle, as tall as its own bed; ``None`` when it states none."""
    from kiln.slicer_profiles import nozzle_bed, printer_nozzles

    rect = nozzle_bed(printer_nozzles(printer_id, with_map=True))
    own = printer_bed(printer_id) if rect is not None else None
    if rect is None or own is None or rect[0] != 0 or rect[1] != 0:
        return None
    return PrinterBed((rect[2], rect[3], own.volume[2]), own.printer_id, BED_FROM_CATALOG)


def sliced_file_bed(gcode_path: str | None, printer_id: str | None) -> PrinterBed | None:
    """The bed the sliced file at *gcode_path* is held to: the printer's bed
    for more than one nozzle (:func:`two_nozzle_bed`) when the file was
    sliced for more than one, else :func:`printer_bed`; as tall as the
    nozzles it states it prints with reach, when their heights are known."""
    from kiln.slicer_profiles import nozzle_heights

    bed = printer_bed(printer_id)
    two = two_nozzle_bed(printer_id)
    heights = nozzle_heights(printer_id) if bed is not None else None
    if not gcode_path or (two is None and not heights):
        return bed
    from kiln.file_metadata import sliced_gcode_lines
    from kiln.gcode import slicer_nozzle_diameters, stated_filament_map, states_several_nozzles

    # Read where a slicer writes its own figures, never the whole file.
    lines = sliced_gcode_lines(gcode_path) or []
    text = "\n".join(lines)
    stated = slicer_nozzle_diameters(text)
    if two is not None and (states_several_nozzles(text) or (stated and len(stated[-1]) >= 2)):
        bed = two
    used, _mode = stated_filament_map(lines)
    if bed is None or not heights or not used or any(n not in heights for n in used):
        return bed
    top = min(heights[n] for n in used)
    if top > bed.volume[2] and not _vouches_for_its_nozzles(lines):
        return bed
    if top == bed.volume[2] and len(set(heights.values())) == 1:
        return bed
    return replace(bed, volume=(*bed.volume[:2], top), source=BED_FROM_NOZZLES)


def _vouches_for_its_nozzles(lines: list[str]) -> bool:
    """Whether a sliced file's own lines can raise its printer's height:
    written by a slicer in :data:`_KEEPS_NOZZLE_HEIGHTS`, every nozzle line
    it carries naming the same nozzles."""
    from kiln.gcode import slicer_made_by, stated_filament_map

    made = slicer_made_by(lines)
    stated = {tuple(m) for line in lines if (m := stated_filament_map([line])[0])}
    return made is not None and made.name in _KEEPS_NOZZLE_HEIGHTS and len(stated) == 1


def printer_bed_volume(printer_id: str | None) -> tuple[float, float, float] | None:
    """:func:`printer_bed`'s size alone."""
    bed = printer_bed(printer_id)
    return bed.volume if bed is not None else None


BED_UNKNOWN_CODE = "PRINTER_BED_UNKNOWN"


def bed_unknown_sentence(printer_id: str | None, *, what: str = "this part", printer_name: str | None = None) -> str:
    """What every fit door says when it has no bed to check *what* against."""
    label = str(printer_id or "").strip()
    if not label:
        return (
            f"Kiln does not know which printer {what} is for, so it was not checked against a bed. "
            "Name the printer's model (set_printer_model) and Kiln checks it against that model's bed."
        )
    from kiln.catalog_keys import GENERIC_ROWS, printer_key_candidates

    if set(printer_key_candidates(label)) & GENERIC_ROWS:
        named = f'printer_name="{printer_name}", ' if printer_name else ""
        return (
            f"This printer is set up as {label!r}, which names no particular printer, so {what} was "
            f"not checked against its bed. Ask the person which printer it is (its "
            f"make and model) and record it with set_printer_model({named}printer_model=\"<model>\", "
            'printer_make="<make>"). A Klipper printer\'s bed is read from its own configuration when a '
            "print starts."
        )
    if catalog_printer_id(label) is not None:
        return no_bed_reason(label, instead=None, needed_for=f"check {what} against")
    from kiln.runtime_env import is_hosted_multitenant

    if is_hosted_multitenant():
        return (
            f"Kiln does not know the bed size of {label!r}, so {what} was not checked against it. "
            "The bed is recorded once on the computer the printer is set up on, where its first "
            "print waits for it."
        )
    named = f'printer_name="{printer_name}", ' if printer_name else ""
    return (
        f"Kiln does not know the bed size of {label!r}, so {what} was not checked against it, and "
        "this printer's first print waits for it, once. Look up the bed size its maker publishes "
        "(their spec page or manual), show the person the size and where it came from, and when "
        f'they say yes record it with set_printer_model({named}printer_model="{label}", bed_mm=[x, y, z], '
        'bed_source="<that page>", bed_confirmed=True). Kiln remembers it. Never guess the size, '
        "and never ask the person to know it."
    )


def get_printer_display_name(printer_id: str | None) -> str | None:
    """Catalog display name for a CANONICAL printer id, or ``None``."""
    if not printer_id:
        return None
    entry = _load_printer_intelligence().get(printer_id)
    name = (entry or {}).get("display_name")
    return str(name) if name else None


# ---------------------------------------------------------------------------
# Bounding-box extraction
# ---------------------------------------------------------------------------

def compute_mesh_bbox(mesh_path: str) -> dict[str, float] | None:
    """Compute bounding box of a mesh file (STL/OBJ/3MF-geometry)."""
    path = Path(mesh_path)
    if not path.is_file():
        return None
    if step_import.is_step_file(str(path)):
        return _step_bbox(str(path))
    ext = path.suffix.lower()
    try:
        if ext == ".stl":
            from kiln.generation.validation import read_stl_triangles
            try:
                corners = read_stl_triangles(path).reshape(-1, 3)
            except ValueError:
                return None
            if not len(corners):
                return None
            lo, hi = corners.min(axis=0), corners.max(axis=0)
            return {
                "x_min": float(lo[0]), "x_max": float(hi[0]),
                "y_min": float(lo[1]), "y_max": float(hi[1]),
                "z_min": float(lo[2]), "z_max": float(hi[2]),
            }
        if ext == ".3mf":
            bbox = compute_3mf_geometry_bbox(str(path))
            if bbox is not None:
                return bbox
        from kiln.mesh_frame import load_mesh
        mesh = load_mesh(str(path), force="mesh")
        if mesh is None or not hasattr(mesh, "bounds"):
            return None
        bounds = mesh.bounds
        return {
            "x_min": float(bounds[0][0]), "x_max": float(bounds[1][0]),
            "y_min": float(bounds[0][1]), "y_max": float(bounds[1][1]),
            "z_min": float(bounds[0][2]), "z_max": float(bounds[1][2]),
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("compute_mesh_bbox failed for %s: %s", mesh_path, exc)
        return None


_GCODE_MOVE_RE = re.compile(
    rf"^G[01]\s+(?:.*(?<![A-Za-z])X(?P<x>{GCODE_NUMBER}))?(?:.*(?<![A-Za-z])Y(?P<y>{GCODE_NUMBER}))?",
    re.MULTILINE,
)


def _step_bbox(step_path: str) -> dict[str, float] | None:
    """A STEP file's exact size, resting at the origin -- or ``None`` when this machine cannot read it (no CAD kernel, a file the kernel refuses)."""
    exact = step_import.read_exact_geometry(step_path)
    if not exact.available or not exact.size_mm:
        logger.info("No size for %s: %s", os.path.basename(step_path), exact.reason)
        return None
    sx, sy, sz = (float(v) for v in exact.size_mm)
    return {"x_min": 0.0, "x_max": sx, "y_min": 0.0, "y_max": sy, "z_min": 0.0, "z_max": sz}


#: A move word: ``G0``-``G3``, with an optional line number.  ``G10`` and
#: ``G28`` are other words, never moves.
_MOVE_WORD = re.compile(r"^(?:N\d+\s*)?G0?([0-3])(?![\d.])", re.IGNORECASE)

#: The words that change how the moves after them read: positioning
#: (``G90``/``G91``), set position (``G92``), home (``G28``) and the
#: extruder's mode (``M82``/``M83``).
_MODE_WORD = re.compile(r"^(?:N\d+\s*)?(G9[012]|G28|M8[23])(?![\d.])", re.IGNORECASE)

#: The move words nearly every line of a sliced file starts with, checked
#: before the pattern: a height read walks the whole file.
_PLAIN_MOVES = ("G1 ", "G0 ")

_Z_WORD = axis_word_pattern("Z")
_E_WORD = axis_word_pattern("E")
_XY_WORD = axis_word_pattern("XY")
_XYE_WORD = axis_word_pattern("XYE")
_ARC_WORDS = axis_word_pattern("XYEIJRP")
#: The plane an arc turns in (``G17`` XY, ``G18`` XZ, ``G19`` YZ).
_PLANE_WORD = re.compile(r"^(?:N\d+\s*)?G1([789])(?![\d.])", re.IGNORECASE)
#: Inches (``G20``) or millimeters (``G21``).
_UNITS_WORD = re.compile(r"^(?:N\d+\s*)?G2([01])(?![\d.])", re.IGNORECASE)
#: Arc centers as places (``G90.1``) or as offsets from the arc's start (``G91.1``).
_CENTERS_WORD = re.compile(r"^(?:N\d+\s*)?G9([01])\.1(?![\d.])", re.IGNORECASE)


def _where(said: float | str | None, axis: str) -> float | None:
    """A position kept as a number, or as the line that last said it."""
    return axis_value(said, axis) if isinstance(said, str) else said


def _arc_extent(
    start: tuple[float, float], end: tuple[float, float], words: dict[str, str], clockwise: bool,
) -> list[tuple[float, float]] | None:
    """The points that bound an arc in the XY plane: its ends and every
    point where it turns past an axis, from its center (``I``/``J``, offsets
    from *start*) or its radius (``R``); a ``P`` of extra turns makes it a
    whole circle.  ``None`` when the words do not describe one arc."""
    sx, sy = start
    ex, ey = end
    try:
        if "I" in words or "J" in words:
            cx, cy = sx + float(words.get("I", 0.0)), sy + float(words.get("J", 0.0))
        elif "R" in words:
            r = float(words["R"])
            dx, dy = ex - sx, ey - sy
            chord = math.hypot(dx, dy)
            if chord == 0.0 or abs(r) * 2.0 < chord - 1e-9:
                return None
            h = math.sqrt(max(r * r - (chord / 2.0) ** 2, 0.0))
            side = (-1.0 if clockwise else 1.0) * (1.0 if r > 0 else -1.0)
            cx, cy = (sx + ex) / 2.0 - side * h * dy / chord, (sy + ey) / 2.0 + side * h * dx / chord
        else:
            return None
        radius = math.hypot(sx - cx, sy - cy)
        if not math.isfinite(radius) or radius == 0.0:
            return None
        a0, a1 = math.atan2(sy - cy, sx - cx), math.atan2(ey - cy, ex - cx)
        sweep = (a0 - a1) if clockwise else (a1 - a0)
        sweep %= 2.0 * math.pi
        whole = (sweep < 1e-12 and (sx, sy) == (ex, ey)) or float(words.get("P", 0.0) or 0.0) >= 1.0
    except (TypeError, ValueError):
        return None
    points = [start, end]
    for quarter in range(4):
        turn = quarter * math.pi / 2.0
        past = ((a0 - turn) if clockwise else (turn - a0)) % (2.0 * math.pi)
        if whole or past <= sweep:
            points.append((cx + radius * math.cos(turn), cy + radius * math.sin(turn)))
    return points

#: How many lines the height is followed through, past the footprint's own
#: window: the top of a print is at the end of its file.
_HEIGHT_SCAN_LINES = 20_000_000


class _LaidHeight:
    """The highest point a G-code file lays plastic at, read line by line.

    A move lays plastic when it goes somewhere in X or Y while the extruder
    pushes material forward; a travel, a hop, a retract and the park after
    the last layer lay none.  The file's modes are followed as it sets them.
    """

    def __init__(self) -> None:
        self.z: float | None = None
        self.relative = False
        self.e_relative: bool | None = None
        self.e = 0.0
        self.top: float | None = None

    def read(self, code: str, *, counts: bool) -> None:
        line = code.lstrip()
        if not line or line[0] not in "GgMmNn":
            return
        if not line.startswith(_PLAIN_MOVES) and _MOVE_WORD.match(line) is None:
            self._mode(line)
            return
        if "Z" in line or "z" in line:
            found = _Z_WORD.search(line)
            if found is not None:
                z = float(found.group(2))
                if not self.relative:
                    self.z = z
                elif self.z is not None:
                    self.z += z
        e_relative = self.relative if self.e_relative is None else self.e_relative
        # Each move says its own push, so only one that could raise the top is read.
        if e_relative and (not counts or self.z is None or (self.top is not None and self.z <= self.top)):
            return
        found = _E_WORD.search(line)
        if found is None:
            return
        e = float(found.group(2))
        pushed = e if e_relative else e - self.e
        if not e_relative:
            self.e = e
        if counts and pushed > 0 and self.z is not None and _XY_WORD.search(line) is not None:
            self.top = self.z if self.top is None else max(self.top, self.z)

    def _mode(self, line: str) -> None:
        found = _MODE_WORD.match(line)
        if found is None:
            return
        word = found.group(1).upper()
        if word == "G90":
            self.relative = False
        elif word == "G91":
            self.relative = True
        elif word == "M82":
            self.e_relative = False
        elif word == "M83":
            self.e_relative = True
        elif word == "G28":
            axes = line[found.end():].upper()
            if "Z" in axes or not any(axis in axes for axis in "XY"):
                self.z = None  # where Z homes is the machine's; the next absolute Z says
        else:
            z, e = axis_value(line, "Z"), axis_value(line, "E")
            if z is not None:
                self.z = z
            if e is not None:
                self.e = e


def _stated_height(gcode_path: str) -> float | None:
    """The height the slicer wrote into the file (its layer lines, else its
    header), read where the plate record reads it, or ``None``."""
    try:
        from kiln.plate_state import geometry_of

        return geometry_of(gcode_path)[1]
    except Exception:  # noqa: BLE001 -- the moves still answer
        logger.debug("No stated height read from %s", gcode_path, exc_info=True)
        return None


#: The last few files read, keyed by the file itself (place, identity, size,
#: change times): pre-flight, the start gate and the upload scan judge the
#: same file, and one read of it serves all three.
_BBOX_READS: dict[tuple[Any, ...], dict[str, Any]] = {}
_BBOX_READS_KEPT = 8


def compute_gcode_bbox(
    gcode_path: str, *, skip_initial_lines: int = 0, max_lines: int | None = None, partial: bool = False,
) -> dict[str, Any] | None:
    """A gcode file's print region: the X/Y range of its extruding moves
    (``truncated`` when the read stopped early) and the highest point it lays
    plastic (``z_max``; ``height_read``, ``height_truncated``).  A file with a
    move that cannot be measured exactly is ``None``, unless *partial*: then
    the moves that were measured, marked ``unread``, so a size check still
    refuses a measured move past the bed's edge."""
    path = Path(gcode_path)
    try:
        stat = path.stat()
        key = (
            os.path.realpath(path), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns,
            skip_initial_lines, max_lines,
        )
    except OSError:
        return None
    read = _BBOX_READS.get(key)
    if read is None:
        read = _read_gcode_bbox(path, skip_initial_lines=skip_initial_lines, max_lines=max_lines)
        if read is None:
            return None  # a read that failed is tried again, never remembered
        while len(_BBOX_READS) >= _BBOX_READS_KEPT:
            _BBOX_READS.pop(next(iter(_BBOX_READS)))
        _BBOX_READS[key] = read
    if read.get("unread") and not partial:
        return None
    return dict(read)


def _read_gcode_bbox(path: Path, *, skip_initial_lines: int, max_lines: int | None) -> dict[str, Any] | None:
    """:func:`compute_gcode_bbox`'s read of the file at *path*."""
    gcode_path = str(path)
    if not path.is_file():
        return None
    x_min = y_min = float("inf")
    x_max = y_max = float("-inf")
    found = False
    truncated = False
    height_truncated = False
    in_print_region = False
    has_layer_marker = False
    laid = _LaidHeight()
    # Where the head is: a number, the line that last said it, or None.  A
    # move laying plastic that cannot be measured exactly makes the size unread.
    at_x: float | str | None = None
    at_y: float | str | None = None
    xy_plane, inches, centers_placed, unread = True, False, False, False

    def lay(x: float, y: float) -> None:
        nonlocal x_min, x_max, y_min, y_max, found
        found = True
        x_min, x_max, y_min, y_max = min(x_min, x), max(x_max, x), min(y_min, y), max(y_max, y)
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            head = f.read(65536)
            if PRINT_START_LINE.search(head):
                has_layer_marker = True
    except Exception:
        pass
    if not has_layer_marker:
        # Conservative fallback — scan from skip_initial_lines
        in_print_region = True
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > _HEIGHT_SCAN_LINES:
                    height_truncated = truncated = True
                    break
                if not in_print_region and PRINT_START_LINE.match(line.strip()):
                    in_print_region = True
                    continue
                code = line.split(";", 1)[0]
                counts = in_print_region and i >= skip_initial_lines
                laid.read(code, counts=counts)
                if line.startswith(_PLAIN_MOVES):
                    kind, body = "1", code
                else:
                    body = code.strip()
                    if not body or body[0] not in "GgNn":
                        continue
                    move = _MOVE_WORD.match(body)
                    if move is None:
                        if (plane := _PLANE_WORD.match(body)) is not None:
                            xy_plane = plane.group(1) == "7"
                        elif (units := _UNITS_WORD.match(body)) is not None:
                            inches = units.group(1) == "0"
                        elif (centers := _CENTERS_WORD.match(body)) is not None:
                            centers_placed = centers.group(1) == "0"
                        elif (mode := _MODE_WORD.match(body)) is not None:
                            word = mode.group(1).upper()
                            if word == "G92":
                                at_x = _where(at_x, "X") if axis_value(body, "X") is None else axis_value(body, "X")
                                at_y = _where(at_y, "Y") if axis_value(body, "Y") is None else axis_value(body, "Y")
                            elif word == "G28":
                                axes = body[mode.end():].upper()
                                every = not any(a in axes for a in "XY")
                                at_x = None if every or "X" in axes else at_x
                                at_y = None if every or "Y" in axes else at_y
                        continue
                    kind = move.group(1)
                if kind in "01" and not laid.relative:
                    # The common move: where X and Y were said is kept as the
                    # line, read only if an arc or a relative move needs it.
                    if "X" in body or "x" in body:
                        at_x = body
                    if "Y" in body or "y" in body:
                        at_y = body
                    if not counts or ("E" not in body and "e" not in body):
                        continue
                    words = {letter.upper(): number for letter, number in _XYE_WORD.findall(body)}
                    if "E" not in words:
                        continue
                    if max_lines is not None and i > max_lines:
                        truncated = True
                        continue
                    if inches:
                        unread = True
                        continue
                    if "X" in words:
                        found = True
                        x_min, x_max = min(x_min, float(words["X"])), max(x_max, float(words["X"]))
                    if "Y" in words:
                        found = True
                        y_min, y_max = min(y_min, float(words["Y"])), max(y_max, float(words["Y"]))
                    continue
                # An arc, or a move in relative positioning: where it starts counts.
                start = (_where(at_x, "X"), _where(at_y, "Y"))
                words = {letter.upper(): number for letter, number in _ARC_WORDS.findall(body)}
                if laid.relative:
                    at_x = None if start[0] is None else start[0] + float(words.get("X", 0.0))
                    at_y = None if start[1] is None else start[1] + float(words.get("Y", 0.0))
                else:
                    at_x = float(words["X"]) if "X" in words else start[0]
                    at_y = float(words["Y"]) if "Y" in words else start[1]
                if not counts or "E" not in words:
                    continue
                if max_lines is not None and i > max_lines:
                    truncated = True
                    continue
                points = None
                if kind in "23":
                    if xy_plane and not centers_placed and None not in start and None not in (at_x, at_y):
                        points = _arc_extent(start, (at_x, at_y), words, clockwise=kind == "2")
                elif "X" not in words and "Y" not in words:
                    continue
                elif None not in (at_x, at_y):
                    points = [(at_x, at_y)]
                if points is None or inches:
                    unread = True
                    continue
                for px, py in points:
                    lay(px, py)
    except Exception as exc:  # noqa: BLE001
        logger.warning("compute_gcode_bbox failed for %s: %s", gcode_path, exc)
        return None
    if not found:
        return None
    heights = [h for h in (laid.top, _stated_height(gcode_path)) if h is not None]
    return {
        "x_min": x_min, "x_max": x_max,
        "y_min": y_min, "y_max": y_max,
        "z_min": 0.0, "z_max": max(heights) if heights else 0.0,
        "height_read": bool(heights),
        "height_truncated": height_truncated,
        "truncated": truncated,
        **({"unread": True} if unread else {}),
    }


def compute_3mf_bbox(
    threemf_path: str, *, max_lines: int | None = None, plate_number: int | None = None
) -> dict[str, Any] | None:
    """Extract embedded gcode from a Bambu .gcode.3mf and compute its XY bounding box from the G0/G1 moves (plate *plate_number*'s when named)."""
    with _plate_gcode_file(threemf_path, plate_number) as gcode_path:
        return compute_gcode_bbox(gcode_path, max_lines=max_lines) if gcode_path else None


@contextlib.contextmanager
def _plate_gcode_file(threemf_path: str, plate_number: int | None = None) -> Any:
    """The plate a .gcode.3mf prints, unpacked to a temp G-code file for the readers that take a path -- ``None`` when the archive has none."""
    gcode_bytes: bytes | None = None
    if Path(threemf_path).is_file():
        try:
            with UntrustedZipFile(threemf_path) as zf:
                if plate_number is None:
                    member = sliced_gcode_member(zf)
                else:
                    from kiln.gcode_metadata import plate_gcode_member

                    member = plate_gcode_member(zf, plate_number)
                if member is not None:
                    gcode_bytes = read_member_text(zf, member, _MAX_SCAN_BYTES).encode("utf-8")
        except (zipfile.BadZipFile, KeyError, ValueError) as exc:
            logger.warning("No plate read from %s: %s", threemf_path, exc)
    if gcode_bytes is None:
        yield None
        return
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".gcode", delete=False, mode="wb") as tf:
        tf.write(gcode_bytes)
        tmp_path = tf.name
    try:
        yield tmp_path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


def compute_3mf_geometry_bbox(threemf_path: str) -> dict[str, float] | None:
    """Bbox of a model 3MF's geometry AS THE SLICER WILL PLACE IT."""
    from kiln.threemf_parser import (
        _ModelArchive,
        _placed_vertex_bounds,
        open_untrusted_zip,
    )

    errors: list[str] = []
    try:
        with open_untrusted_zip(threemf_path) as zf:
            archive = _ModelArchive(zf, errors)
            to_mm = archive.root_transform_mm()
            if to_mm is None:
                logger.warning(
                    "compute_3mf_geometry_bbox skipped %s: %s",
                    threemf_path, "; ".join(errors),
                )
                return None
            bounds = _placed_vertex_bounds(archive, to_mm)
    except (zipfile.BadZipFile, ValueError, KeyError, OSError) as exc:
        logger.warning("compute_3mf_geometry_bbox failed for %s: %s",
                       threemf_path, exc)
        return None
    if errors:
        logger.warning(
            "compute_3mf_geometry_bbox read %s with trouble: %s",
            threemf_path, "; ".join(errors),
        )

    if bounds is None:
        return None
    (x_min, y_min, z_min), (x_max, y_max, z_max) = bounds
    return {
        "x_min": x_min, "x_max": x_max,
        "y_min": y_min, "y_max": y_max,
        "z_min": z_min, "z_max": z_max,
    }


# ---------------------------------------------------------------------------
# The fit check
# ---------------------------------------------------------------------------

_FIT_EPSILON_MM = 0.5


def _height_words(height: float, bed_z: float, source: str) -> str:
    """The sentence a part too tall for the printer is told, or ``""``."""
    if height <= bed_z + _FIT_EPSILON_MM:
        return ""
    tall = f"{round(height, 1):g}"
    if source in ("gcode", "3mf"):
        return f"The file prints up to {tall} mm high, and this printer builds up to {bed_z:g} mm. "
    return f"It is {tall} mm tall, and this printer builds up to {bed_z:g} mm. "


#: What a person is told when Kiln could not read where a print file's moves
#: go, or a model's size: the size was not checked, never that it fits.
MOVES_UNREAD = (
    "Kiln could not read where all of this file's moves go, so its size was not checked against the "
    "printer. Check the size in your slicer before you leave it to print."
)
MODEL_SIZE_UNREAD = "Kiln could not read this model's size, so it was not checked against the printer."


def check_bed_fit(
    bbox: dict[str, float] | None,
    build_volume: tuple[float, float, float] | None,
    *,
    source: str = "mesh",
) -> dict[str, Any]:
    """Evaluate whether a bbox fits inside a build volume."""
    result: dict[str, Any] = {
        "ok": True,
        "error_code": None,
        "error_message": None,
        "bbox": bbox,
        "build_volume": build_volume,
        "suggested_translate": None,
    }
    if bbox is None:
        result["ok"] = True  # don't block on parse failure
        result["error_code"] = "BBOX_UNKNOWN"
        result["error_message"] = MOVES_UNREAD if source in ("gcode", "3mf", "plate") else MODEL_SIZE_UNREAD
        return result
    if build_volume is None:
        result["ok"] = True  # unknown printer — allow
        result["error_code"] = "VOLUME_UNKNOWN"
        result["error_message"] = (
            "Printer build volume unknown — bed-fit check skipped."
        )
        return result

    bed_x, bed_y, bed_z = build_volume
    dx = bbox["x_max"] - bbox["x_min"]
    dy = bbox["y_max"] - bbox["y_min"]
    dz = bbox["z_max"] - bbox["z_min"]

    # Check 1: fundamentally too big (cannot be fixed by translation)
    if dx > bed_x + _FIT_EPSILON_MM or dy > bed_y + _FIT_EPSILON_MM \
            or dz > bed_z + _FIT_EPSILON_MM:
        result["ok"] = False
        result["error_code"] = "EXCEEDS_BED"
        result["error_message"] = (
            f"Geometry ({dx:.1f}×{dy:.1f}×{dz:.1f}mm) exceeds the printer's "
            f"build volume ({bed_x:g}×{bed_y:g}×{bed_z:g}mm). "
            f"{_height_words(dz, bed_z, source)}"
            f"Rescale with rescale_model() or cut it into pieces that fit with split_mesh_to_fit()."
        )
        return result

    # Check 2: mis-positioned (negative X/Y or past the far edge)
    on_bed = (
        bbox["x_min"] >= -_FIT_EPSILON_MM
        and bbox["x_max"] <= bed_x + _FIT_EPSILON_MM
        and bbox["y_min"] >= -_FIT_EPSILON_MM
        and bbox["y_max"] <= bed_y + _FIT_EPSILON_MM
        and bbox["z_min"] >= -_FIT_EPSILON_MM
        and bbox["z_max"] <= bed_z + _FIT_EPSILON_MM
    )
    if on_bed:
        if bbox.get("unread"):
            # What was measured is on the bed; the rest of the file was not read.
            result["error_code"] = "BBOX_UNKNOWN"
            result["error_message"] = MOVES_UNREAD
        return result  # ok=True

    # Off-bed.  Compute the suggested translation.
    cx = (bbox["x_min"] + bbox["x_max"]) / 2.0
    cy = (bbox["y_min"] + bbox["y_max"]) / 2.0
    tx = (bed_x / 2.0) - cx
    ty = (bed_y / 2.0) - cy
    tz = -bbox["z_min"]  # lift so z_min becomes 0
    result["ok"] = False
    result["error_code"] = "OFF_BED_GEOMETRY"
    result["error_message"] = (
        f"{source.capitalize()} bbox "
        f"X[{bbox['x_min']:.1f}..{bbox['x_max']:.1f}] "
        f"Y[{bbox['y_min']:.1f}..{bbox['y_max']:.1f}] "
        f"Z[{bbox['z_min']:.1f}..{bbox['z_max']:.1f}] "
        f"falls outside the printer's bed "
        f"({bed_x:g}×{bed_y:g}×{bed_z:g}mm, origin at corner). "
        f"Call center_model_on_bed(bed_x_mm={bed_x:g}, bed_y_mm={bed_y:g}) "
        f"first, or pass auto_center=True to the slicer. "
        f"Without this, the nozzle will drive to negative coordinates "
        f"and may crash into the printer frame."
    )
    result["suggested_translate"] = [tx, ty, tz]
    return result


# ---------------------------------------------------------------------------
# Does a laid-out plate fit?
# ---------------------------------------------------------------------------

PLATE_TOO_BIG_REMEDY = (
    "Use fewer parts or copies, split them across plates, or print on a "
    "printer with a bigger bed."
)


def plate_fit(
    bbox: dict[str, float] | None,
    build_volume: tuple[float, float, float | None] | None,
    *,
    bed: str = "the bed",
) -> dict[str, Any]:
    """Whether a laid-out plate fits the bed it was laid out for."""
    if bbox is None or build_volume is None:
        return {"fits": None, "error_code": "BBOX_UNKNOWN" if bbox is None else "VOLUME_UNKNOWN"}
    bed_x, bed_y, bed_z = build_volume
    fit = check_bed_fit(bbox, (bed_x, bed_y, float("inf") if bed_z is None else bed_z), source="plate")
    extent = [round(bbox[f"{axis}_max"] - bbox[f"{axis}_min"], 1) for axis in "xyz"]
    bed_mm = [float(bed_x), float(bed_y), None if bed_z is None else float(bed_z)]
    verdict: dict[str, Any] = {
        "fits": fit["error_code"] != "EXCEEDS_BED",
        "error_code": fit["error_code"],
        "extent_mm": extent,
        "bed_mm": bed_mm,
    }
    if verdict["fits"]:
        return verdict
    wide = extent[0] > bed_mm[0] + _FIT_EPSILON_MM or extent[1] > bed_mm[1] + _FIT_EPSILON_MM
    tall = bed_mm[2] is not None and extent[2] > bed_mm[2] + _FIT_EPSILON_MM
    sizes = []
    if wide:
        sizes.append(
            f"is {extent[0]:g} × {extent[1]:g} mm laid out, and {bed} is {bed_mm[0]:g} × {bed_mm[1]:g} mm"
        )
    if tall:
        sizes.append(f"stands {extent[2]:g} mm tall, and {bed} takes parts up to {bed_mm[2]:g} mm")
    verdict["message"] = f"This plate {' and '.join(sizes)}, so it does not fit. {PLATE_TOO_BIG_REMEDY}"
    verdict["remedy"] = PLATE_TOO_BIG_REMEDY
    return verdict


# ---------------------------------------------------------------------------
# What prints past the bed
# ---------------------------------------------------------------------------

_PAST_THE_BED_REMEDIES: dict[str, str] = {
    "skirt": "no skirt (skirts=0)",
    "brim": "a narrower brim (brim_width)",
    "raft": "a raft that spreads less (raft_first_layer_expansion)",
    "prime_tower": "the prime tower placed on the bed (wipe_tower_x, wipe_tower_y)",
}


def print_past_the_bed(gcode_path: str | None, build_volume: Any) -> dict[str, Any] | None:
    """Whether a sliced file prints past the edge of the bed, and whose moves do."""
    if not build_volume or not isinstance(gcode_path, (str, os.PathLike)):
        return None
    printed = compute_gcode_bbox(gcode_path, partial=True)
    if not printed:
        return None
    bed_x, bed_y = float(build_volume[0]), float(build_volume[1])
    footprint = {**printed, "z_min": 0.0, "z_max": 0.0}  # the edge of the bed is the question here
    if check_bed_fit(footprint, tuple(build_volume), source="gcode")["ok"]:
        return None if printed.get("unread") else {"on_bed": True}
    past = max(
        -float(printed["x_min"]), float(printed["x_max"]) - bed_x,
        -float(printed["y_min"]), float(printed["y_max"]) - bed_y,
    )
    edge: dict[str, Any] = {
        "on_bed": False, "past_mm": round(past, 1), "part_fits": None, "part": None, "room_mm": None, "added": [],
    }
    from kiln.slicer_geometry import EXTRA_CLASSES, parse_slicer_features

    try:
        parsed = parse_slicer_features(gcode_path)
    except Exception:  # noqa: BLE001 -- an unreadable file says only how far
        logger.debug("No features read from %s", gcode_path, exc_info=True)
        return edge
    if not parsed.labelled or parsed.model_footprint is None:
        return edge

    def _on_bed(x0: float, y0: float, x1: float, y1: float) -> bool:
        return (
            x0 >= -_FIT_EPSILON_MM and y0 >= -_FIT_EPSILON_MM
            and x1 <= bed_x + _FIT_EPSILON_MM and y1 <= bed_y + _FIT_EPSILON_MM
        )

    x0, y0, x1, y1 = parsed.model_footprint
    edge["part"] = {"x_min": x0, "y_min": y0, "x_max": x1, "y_max": y1}
    edge["part_fits"] = _on_bed(x0, y0, x1, y1)
    edge["room_mm"] = round(min(x0, y0, bed_x - x1, bed_y - y1), 1)
    for cls in EXTRA_CLASSES:
        seg = parsed.buckets[cls].segments if cls in parsed.buckets else []
        if not seg:
            continue
        xs, ys = seg[0::6] + seg[3::6], seg[1::6] + seg[4::6]
        if not _on_bed(min(xs), min(ys), max(xs), max(ys)):
            edge["added"].append(cls)
    return edge


def _joined(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def past_the_bed_sentence(edge: dict[str, Any]) -> str:
    """What prints past the edge of the bed and what brings it back, for an *edge* from :func:`print_past_the_bed` that is not on the bed."""
    past = f"{float(edge['past_mm']):.1f} mm"
    if edge.get("part_fits") is None:
        return (
            f"The file prints {past} past the edge of the bed, and it labels none of its features, so the part "
            "cannot be told from what the slicer drew around it. Slice it again with less around the part "
            "(skirts=0, a narrower brim_width) or with the part further from the edge."
        )
    if not edge["part_fits"]:
        return (
            f"The part itself prints {past} past the edge of the bed. Move it onto the bed (center_model_on_bed, "
            "or slice with auto_center=True), or rescale or split it if it is bigger than the bed."
        )
    from kiln.slicer_geometry import CLASS_LABELS

    names: list[str] = []
    remedies: list[str] = []
    for cls in edge.get("added") or []:
        name = f"the {CLASS_LABELS.get(cls, cls.replace('_', ' ')).lower()}"
        if name not in names:
            names.append(name)
        remedy = _PAST_THE_BED_REMEDIES.get(cls)
        if remedy and remedy not in remedies:
            remedies.append(remedy)
    what = _joined(names) if names else "something the slicer drew around it"
    fix = _joined(remedies) if remedies else "the part further from the edge"
    return (
        f"The file prints {past} past the edge of the bed, and the part itself fits; what leaves the bed is "
        f"{what}. Slice it again with {fix}."
    )


#: A part closer than this to a side of the bed is said to be at its edge.
EDGE_MARGIN_MM = 2.0


def at_the_edge_sentence(gcode_path: str | None, build_volume: Any, *, skirt_dropped: bool = False) -> str | None:
    """A caution for a sliced part that is on the bed and at its edge
    (closer than :data:`EDGE_MARGIN_MM`, or left with no room for its skirt):
    which sides, how close, and what to do.  ``None`` for any other file."""
    if not build_volume or not isinstance(gcode_path, (str, os.PathLike)):
        return None
    bed_x, bed_y = float(build_volume[0]), float(build_volume[1])

    def rooms(x0: float, y0: float, x1: float, y1: float) -> dict[str, float]:
        return {"left side": x0, "right side": bed_x - x1, "front": y0, "back": bed_y - y1}

    if not skirt_dropped:
        printed = compute_gcode_bbox(gcode_path, partial=True)
        if not printed or min(
            rooms(*(float(printed[k]) for k in ("x_min", "y_min", "x_max", "y_max"))).values()
        ) >= EDGE_MARGIN_MM:
            return None
    from kiln.slicer_geometry import parse_slicer_features

    parsed = parse_slicer_features(gcode_path)
    if not parsed.labelled or parsed.model_footprint is None:
        return None
    x0, y0, x1, y1 = parsed.model_footprint
    room = rooms(x0, y0, x1, y1)
    nearest = min(room.values())
    if nearest < -_FIT_EPSILON_MM:
        return None  # past the bed: said as that
    if nearest >= EDGE_MARGIN_MM and not skirt_dropped:
        return None
    close = [side for side, mm in room.items() if mm < max(EDGE_MARGIN_MM, nearest + 0.05)]
    where = _joined([f"{max(room[side], 0.0):.1f} mm from the {side}" for side in close])
    in_the_middle = min((bed_x - (x1 - x0)) / 2.0, (bed_y - (y1 - y0)) / 2.0)
    if in_the_middle > nearest + 1.0:
        return (
            f"The part sits at the edge of the bed, {where}. It fits, but there is room to move it in: "
            "place it nearer the middle of the bed and slice it again."
        )
    return (
        f"The part nearly fills the bed: it prints {where}. It fits, so check that the plate is clean right to "
        "its edges, or make the part smaller for more room around it."
    )


def _say_what_prints_past_the_bed(fit: dict[str, Any], gcode_path: str | None, build_volume: Any) -> None:
    """Word a refusal by its cause, in place."""
    if fit.get("ok") or fit.get("error_code") not in ("EXCEEDS_BED", "OFF_BED_GEOMETRY"):
        return
    try:
        edge = print_past_the_bed(gcode_path, build_volume)
    except Exception:  # noqa: BLE001 -- the check's own words stand
        logger.debug("What prints past the bed was not read", exc_info=True)
        return
    if not edge or edge.get("on_bed") or edge.get("part_fits") is not True:
        return
    fit["part_fits_the_bed"] = True
    fit["printed_past_the_bed"] = list(edge["added"])
    box = fit.get("bbox") or {}
    tall = _height_words(float(box.get("z_max") or 0.0) - float(box.get("z_min") or 0.0), float(build_volume[2]), "gcode")
    fit["error_message"] = f"{tall}{past_the_bed_sentence(edge)} Kiln won't send extrusion off the plate."


# ---------------------------------------------------------------------------
# High-level validators (use these from MCP tools)
# ---------------------------------------------------------------------------

def validate_mesh_for_printer(
    mesh_path: str, printer_id: str | None, *, bed: PrinterBed | None = None,
) -> dict[str, Any]:
    """Validate a mesh (STL/OBJ/3MF geometry) against a printer's bed."""
    bbox = compute_mesh_bbox(mesh_path)
    bed = bed or printer_bed(printer_id)
    volume = bed.volume if bed is not None else None
    fit = _fit_on(bbox, bed, printer_id, source="mesh")
    if (
        fit["error_code"] == "EXCEEDS_BED"
        and step_import.is_step_file(mesh_path)
        and _fits_on_another_face(bbox, volume)
    ):
        fit.update(ok=True, error_code=None, error_message=None, fits_on_another_face=True)
        fit["note"] = (
            "Too big for the bed as modelled, small enough lying on another face. "
            "The slicer gets the file as modelled; turn the part in its CAD file, "
            "or import it (`import_step_file`) so Kiln can lay it down."
        )
    return fit


def _fit_on(
    bbox: dict[str, float] | None, bed: PrinterBed | None, printer_id: str | None, *, source: str,
) -> dict[str, Any]:
    """:func:`check_bed_fit` against *bed*."""
    fit = check_bed_fit(bbox, bed.volume if bed is not None else None, source=source)
    if bed is None:
        if fit["error_code"] == "VOLUME_UNKNOWN":
            fit["bed_checked"] = False
            fit["error_message"] = bed_unknown_sentence(printer_id)
        return fit
    if bed.source != BED_FROM_CATALOG:
        fit["bed"] = bed.to_dict()
        if fit["error_code"] in ("EXCEEDS_BED", "OFF_BED_GEOMETRY"):
            fit["error_message"] = f"{fit['error_message']} (Checked against {bed.said}.)"
    return fit


def _fits_on_another_face(bbox: dict[str, float], build_volume: tuple[float, float, float]) -> bool:
    """Whether some axis-aligned orientation of *bbox* fits *build_volume*."""
    extents = sorted(bbox[f"{a}_max"] - bbox[f"{a}_min"] for a in "xyz")
    sides = sorted(float(v) for v in build_volume)
    return all(e <= s + _FIT_EPSILON_MM for e, s in zip(extents, sides, strict=True))


def validate_gcode_for_printer(
    gcode_path: str, printer_id: str | None, *, bed: PrinterBed | None = None,
) -> dict[str, Any]:
    """Validate a gcode file's X/Y move range and height against a printer's
    bed; a binary G-code file is judged by its unpacked text, and reported
    unread (``BBOX_UNKNOWN``) when that text cannot be read in full."""
    with binary_gcode.text_file(gcode_path) as text_path:
        if text_path is None:
            fit = _fit_on(None, bed, printer_id, source="gcode")
            fit["error_message"] = BINARY_GCODE_UNREAD
            return fit
        return _validate_gcode_text(text_path, printer_id, bed)


#: What a person is told when a binary G-code file's moves cannot be read.
BINARY_GCODE_UNREAD = (
    "Kiln could not read the moves in this binary G-code file, so its size was not checked against "
    "the printer. Check the size in your slicer, or export plain G-code (.gcode) and Kiln checks it."
)


def _validate_gcode_text(gcode_path: str, printer_id: str | None, bed: PrinterBed | None) -> dict[str, Any]:
    """:func:`validate_gcode_for_printer` for a G-code text file."""
    bbox = compute_gcode_bbox(gcode_path, partial=True)
    bed = bed or sliced_file_bed(gcode_path, printer_id)
    fit = _fit_on(bbox, bed, printer_id, source="gcode")
    _say_what_prints_past_the_bed(fit, gcode_path, bed.volume if bed is not None else None)
    if fit["ok"]:
        homing = check_gcode_has_homing(gcode_path, source="gcode")
        if not homing["ok"]:
            return homing
    return fit


def _check_3mf_plate(
    threemf_path: str, printer_id: str | None, bed: PrinterBed | None = None, plate_number: int | None = None,
) -> dict[str, Any]:
    """:func:`check_bed_fit` on a .gcode.3mf's plate (plate *plate_number*'s when named) against *bed*, else :func:`printer_bed`, its refusal worded by its cause (:func:`_say_what_prints_past_the_bed`)."""
    with _plate_gcode_file(threemf_path, plate_number) as gcode_path:
        bed = bed or sliced_file_bed(gcode_path, printer_id)
        bbox = compute_gcode_bbox(gcode_path, partial=True) if gcode_path else _model_size(threemf_path)
        fit = _fit_on(bbox, bed, printer_id, source="3mf" if gcode_path else "mesh")
        _say_what_prints_past_the_bed(fit, gcode_path, bed.volume if bed is not None else None)
    return fit


def _model_size(threemf_path: str) -> dict[str, float] | None:
    """A model 3MF's size, resting at the origin: with no plate to print,
    where it sits is the slicer's to decide, how big it is is not."""
    box = compute_3mf_geometry_bbox(threemf_path)
    if box is None:
        return None
    return {f"{a}_{end}": (box[f"{a}_max"] - box[f"{a}_min"]) if end == "max" else 0.0
            for a in "xyz" for end in ("min", "max")}


#: Fit answers that say the size could not be read, not that the part fails.
_UNREAD_FIT_CODES = frozenset({"BBOX_UNKNOWN", "VOLUME_UNKNOWN", "UNKNOWN_FILE"})


def _plates_to_judge(threemf_path: str, plate_number: int | None) -> list[int | None]:
    """The plates a safety check of *threemf_path* reads: the one named, else
    every plate of a 3MF of several (which one prints is not known), else
    the archive's one plate."""
    if plate_number is not None:
        return [plate_number]
    try:
        from kiln.gcode_metadata import plate_gcode_members

        with UntrustedZipFile(threemf_path) as zf:
            numbers = [number for number, _ in plate_gcode_members(zf)]
    except (OSError, ValueError, zipfile.BadZipFile):
        numbers = []
    return list(numbers) if len(numbers) > 1 else [None]


def _worst(results: list[dict[str, Any]]) -> dict[str, Any]:
    """The answer that refuses, when any does: a failure first, then one that
    could not read the plate, then the first."""
    failed = [r for r in results if not r.get("ok") and r.get("error_code") not in _UNREAD_FIT_CODES]
    unread = [r for r in results if not r.get("ok")]
    return (failed or unread or results)[0]


def _judge_3mf_plates(
    threemf_path: str, printer_id: str | None, bed: PrinterBed | None, plate_number: int | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(fit, homing)`` for the plate printed, or the worst over every plate."""
    plates = _plates_to_judge(threemf_path, plate_number)
    fits = [_check_3mf_plate(threemf_path, printer_id, bed, plate) for plate in plates]
    homings = [check_gcode_has_homing(threemf_path, source="3mf", plate_number=plate) for plate in plates]
    return _worst(fits), _worst(homings)


def validate_3mf_for_printer(
    threemf_path: str, printer_id: str | None, *, bed: PrinterBed | None = None,
    plate_number: int | None = None,
) -> dict[str, Any]:
    """Validate a .gcode.3mf file's embedded gcode against a printer's bed:
    plate *plate_number*, or with none named every plate, the first that
    fails answering."""
    fit, homing = _judge_3mf_plates(threemf_path, printer_id, bed, plate_number)
    # Also run the homing-sequence check — separate bug class from bbox.
    if fit["ok"] and not homing["ok"]:
        return homing  # promote homing failure to the top-level error
    return fit


def verify_3mf_is_safe_to_print(
    threemf_path: str, printer_id: str | None, *, plate_number: int | None = None,
) -> dict[str, Any]:
    """Comprehensive safety verification for a 3MF about to be sent to a
    printer: plate *plate_number*, or with none named every plate."""
    fit, homing = _judge_3mf_plates(threemf_path, printer_id, None, plate_number)
    checks: list[dict[str, Any]] = []
    checks.append({
        "name": "bed_fit",
        "ok": fit["ok"] or fit["error_code"] in ("BBOX_UNKNOWN", "VOLUME_UNKNOWN"),
        "checked": fit["error_code"] not in ("BBOX_UNKNOWN", "VOLUME_UNKNOWN"),
        "detail": fit,
    })
    checks.append({
        "name": "homing_sequence",
        "ok": homing["ok"] or homing["error_code"] == "UNKNOWN_FILE",
        "checked": homing["error_code"] != "UNKNOWN_FILE",
        "detail": homing,
    })
    failed = [c for c in checks if not c["ok"]]
    verdict: dict[str, Any] = {
        "ok": len(failed) == 0,
        "checks": checks,
        "failed": [c["name"] for c in failed],
        "error_code": failed[0]["detail"]["error_code"] if failed else None,
        "error_message": failed[0]["detail"]["error_message"] if failed else None,
    }
    unchecked = [c for c in checks if c["ok"] and not c["checked"]]
    if unchecked:
        verdict["unchecked"] = [c["name"] for c in unchecked]
        verdict["warnings"] = [c["detail"]["error_message"] for c in unchecked if c["detail"].get("error_message")]
    return verdict


# ---------------------------------------------------------------------------
# Homing-sequence safety check
# ---------------------------------------------------------------------------

def check_gcode_has_homing(
    path: str, *, source: str = "gcode", plate_number: int | None = None,
) -> dict[str, Any]:
    """Verify that a gcode / .3mf file contains a homing sequence (G28) BEFORE its first print move
    (a .3mf's plate *plate_number* when named)."""
    from pathlib import Path
    p = Path(path)
    if not p.is_file():
        return {
            "ok": True, "error_code": "UNKNOWN_FILE", "error_message": None,
        }
    # Extract gcode text (from .gcode directly, or from .3mf zip)
    gcode_text: str | None = None
    if p.suffix.lower() == ".3mf" or str(p).lower().endswith(".gcode.3mf"):
        try:
            with UntrustedZipFile(p) as zf:
                if plate_number is None:
                    member = sliced_gcode_member(zf)
                else:
                    from kiln.gcode_metadata import plate_gcode_member

                    member = plate_gcode_member(zf, plate_number)
                if member is not None:
                    gcode_text = read_member_text(zf, member, _MAX_SCAN_BYTES)
        except (zipfile.BadZipFile, KeyError, ValueError):
            pass
    else:
        with contextlib.suppress(OSError):
            gcode_text = p.read_text(encoding="utf-8", errors="replace")
    if gcode_text is None:
        return {
            "ok": True, "error_code": "UNKNOWN_FILE", "error_message": None,
        }

    first_home = -1
    first_print_move = -1
    in_print_region = False
    calls: list[str] = []
    lines = gcode_text.split("\n")
    has_layer_marker = any(
        PRINT_START_LINE.match(line)
        for line in lines[:min(len(lines), 5000)]
    )
    if not has_layer_marker:
        in_print_region = True  # scan everything
    for i, line in enumerate(lines):
        stripped_raw = line.strip()
        stripped = line.split(";", 1)[0].strip()
        if first_home < 0 and (word := called_word(stripped)) is not None and word not in calls:
            calls.append(word)
        if not in_print_region:
            if PRINT_START_LINE.match(stripped_raw):
                in_print_region = True
            # Still track homing that happens in the start-gcode region
            if stripped.startswith("G28") and first_home < 0:
                first_home = i
            continue
        if stripped.startswith("G28") and first_home < 0:
            first_home = i
            continue
        if (
            stripped.startswith("G1 ")
            and " E" in stripped
            and (" X" in stripped or " Y" in stripped)
            and first_print_move < 0
        ):
            first_print_move = i
            break
    if first_print_move < 0:
        return {"ok": True, "error_code": None, "error_message": None}
    if 0 <= first_home < first_print_move:
        return {"ok": True, "error_code": None, "error_message": None}
    return _homed_by_a_macro(calls, source, first_print_move + 1)


def _homed_by_a_macro(calls: list[str], source: str, line_number: int) -> dict[str, Any]:
    """The homing answer for a file with no ``G28`` before it prints at
    *line_number*: passed when one of the printer's own macros it *calls*
    first homes (:mod:`kiln.printers.start_macros`), else refused, in words
    that say whether those macros were read."""
    macros = printer_macros()
    answers = {word: macro_homing(word, macros) for word in calls if word in macros} if macros else {}
    homing = next((word for word, answer in answers.items() if answer == HOMES), None)
    if homing is not None:
        return {"ok": True, "error_code": None, "error_message": None, "homed_by_macro": homing}
    remedy = (
        "Slice it again through slice_and_print, which adds the printer's own start "
        "sequence, or wrap the G-code with wrap_gcode_as_3mf for this printer."
    )
    named = [word for word in calls if word not in NEVER_HOME]
    unclear = [word for word, answer in answers.items() if answer == CANNOT_TELL]
    if unclear:
        said = " and ".join(f"`{word}`" for word in unclear[:3])
        message = (
            f"{source.capitalize()} file starts printing at line {line_number} with no G28 of its own, "
            f"after calling {said} on the printer.  Kiln read the printer's own {said} but could not "
            f"tell whether {'it homes' if len(unclear) == 1 else 'they home'} every axis each time, so "
            f"it cannot confirm the printer is homed before it moves.  Add G28 to the file's start."
        )
    elif macros is None and named:
        said = " and ".join(f"`{word}`" for word in named[:3])
        message = (
            f"{source.capitalize()} file starts printing at line {line_number} with no G28 of its own, "
            f"after calling {said} on the printer.  Kiln could not read the printer's macros, so it "
            f"cannot confirm the printer is homed before it moves.  Add G28 to the file's start, or "
            f"send it to the Klipper printer whose macros those are so Kiln can read them."
        )
    else:
        read = [word for word in named if macros and word in macros]
        either = ""
        if read:
            said = " and ".join(f"`{word}`" for word in read[:3])
            either = f", and the printer's own {said} {'does' if len(read) == 1 else 'do'} not home either"
        message = (
            f"{source.capitalize()} file starts printing at line {line_number} without homing the "
            f"printer first (no G28{either}), so the printer does not know where the nozzle is and "
            f"could drive it into the bed or frame.  {remedy}"
        )
    return {"ok": False, "error_code": "NO_HOMING_SEQUENCE", "error_message": message}


def apply_translation_to_stl(
    stl_path: str, translate: list[float], output_path: str | None = None,
) -> str:
    """Apply a translation to an STL file in-place (or to output_path)."""
    from kiln.generation.validation import _parse_stl, _write_binary_stl

    path = Path(stl_path)
    errors: list[str] = []
    triangles, _vertices = _parse_stl(path, errors)
    if errors:
        raise ValueError(f"Failed to parse STL: {'; '.join(errors)}")
    tx, ty, tz = translate
    translated = [
        tuple((v[0] + tx, v[1] + ty, v[2] + tz) for v in tri)
        for tri in triangles
    ]
    out = output_path or str(path)
    _write_binary_stl(translated, out)
    return out


# Old names, still importable.  spelling-ok: old names
catalogue_printer_id = catalog_printer_id  # spelling-ok: old name
