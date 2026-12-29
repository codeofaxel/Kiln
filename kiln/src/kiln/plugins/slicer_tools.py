"""Slicer tools plugin.

Extracts slicer-domain MCP tools from server.py into a focused plugin
module.  All tools delegate to helpers and singletons defined in
server.py via lazy ``import kiln.server as _srv``.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` --
no manual imports needed.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln import plate_state as _plate_state
from kiln import plate_yes, print_keeping, slicer_choice
from kiln.plate_state import pretty_job_name as _pretty_job_name
from kiln.preview_evidence import name_stage_file
from kiln.print_start_verdict import CODE_START_NOT_CONFIRMED, resolve_print_start
from kiln.tool_annotations import creates, destructive, read_only
from kiln.tool_args import parse_json_object
from kiln.tool_results import unwrap_tool_result

_logger = logging.getLogger(__name__)


# Every quarter turn that changes which of a part's extents lies along which
# axis of the bed, gentlest first: turned where it stands (the face the
# designer put down stays down), then laid on a side face, then both.  With
# the part as modelled these are all six ways a box can sit on a bed, which
# is what ``bed_fit._fits_on_another_face`` promises when it says a part fits.
_FIT_TURNS_DEG: tuple[tuple[float, float, float], ...] = (
    (0.0, 0.0, 90.0),
    (90.0, 0.0, 0.0),
    (0.0, 90.0, 0.0),
    (90.0, 0.0, 90.0),
    (0.0, 90.0, 90.0),
)


def _turn_cannot_fit(
    bbox: dict[str, float] | None, turn: tuple[float, float, float], printer_id: str,
) -> bool:
    """True when arithmetic alone says *turn* leaves the part too big.

    The box's corners are turned with the same matrix the mesh would be.
    Anything unknown (no box, no bed size) answers False, and the turn is
    tried for real.
    """
    try:
        from kiln.auto_orient import _apply_rotation, _build_rotation_matrix
        from kiln.printers.bed_fit import _FIT_EPSILON_MM, printer_bed_volume

        volume = printer_bed_volume(printer_id)
        if not bbox or not volume:
            return False
        matrix = _build_rotation_matrix(*turn)
        corners = [
            _apply_rotation((x, y, z), matrix)
            for x in (bbox["x_min"], bbox["x_max"])
            for y in (bbox["y_min"], bbox["y_max"])
            for z in (bbox["z_min"], bbox["z_max"])
        ]
        return any(
            max(c[axis] for c in corners) - min(c[axis] for c in corners) > float(side) + _FIT_EPSILON_MM
            for axis, side in enumerate(volume)
        )
    except Exception:  # noqa: BLE001 -- when in doubt, try the turn
        return False


def _try_orient_to_fit(
    input_path: str,
    printer_id: str,
    *,
    recenter: bool = True,
    bbox: dict[str, float] | None = None,
) -> tuple[str, tuple[float, float, float], dict] | None:
    """Turn an oversized STL a quarter turn at a time until it fits the bed.

    Returns ``(path, (rx, ry, rz), fit)`` -- a turned temp copy that fits,
    the turn in degrees and the copy's own bed-fit measurement -- or
    ``None`` if no quarter turn fits.  Free and local: the public
    orientation helper and the printer's datasheet bed size.
    *bbox* is the part's box when the caller has measured it (only its
    extents are read), and spares the turns that cannot fit.

    A turn is judged by SIZE.  The helper turns a part about the origin, so
    a part that fits once turned usually lands off the bed; with *recenter*
    the copy is moved back onto it, and without (the caller forbade moving
    the part) a turn counts only if it lands on the bed by itself.
    """
    try:
        from kiln.auto_orient import apply_orientation
        from kiln.printers.bed_fit import apply_translation_to_stl, validate_mesh_for_printer
    except Exception:  # noqa: BLE001
        return None
    import tempfile

    stem = os.path.splitext(os.path.basename(input_path))[0]
    tmp_dir = tempfile.mkdtemp(prefix="kiln_orient_")
    oriented = os.path.join(tmp_dir, f"{stem}_oriented.stl")
    for turn in _FIT_TURNS_DEG:
        if _turn_cannot_fit(bbox, turn, printer_id):
            continue
        try:
            apply_orientation(input_path, *turn, output_path=oriented)
            fit = validate_mesh_for_printer(oriented, printer_id)
            if recenter and fit.get("error_code") == "OFF_BED_GEOMETRY" and fit.get("suggested_translate"):
                apply_translation_to_stl(oriented, fit["suggested_translate"])
                fit = validate_mesh_for_printer(oriented, printer_id)
            if fit.get("ok") and not fit.get("error_code"):
                _logger.info(
                    "Auto-oriented %s (rot %g/%g/%g) to fit the %s bed.",
                    os.path.basename(input_path), *turn, printer_id,
                )
                return oriented, turn, fit
        except Exception:  # noqa: BLE001
            _logger.debug("orient-to-fit candidate failed", exc_info=True)
    import shutil

    shutil.rmtree(tmp_dir, ignore_errors=True)
    return None


_ROTATED_APPROVAL_NOTE = (
    "rotated to fit the bed, so a yes given on the design mesh "
    "does not carry; the stage on this result shows the plate as "
    "it will print — approve from here"
)


def _oriented_fit(oriented: tuple[str, tuple[float, float, float], dict]) -> dict:
    """The bed-fit block for a part the gate turned to fit: the turned copy's
    own measurement, the turn, and why the design's approval does not carry."""
    path, turn, ofit = oriented
    ofit["auto_oriented"] = True
    ofit["oriented_input_path"] = path
    ofit["turned_deg"] = list(turn)
    ofit["approval_carries"] = False
    ofit["approval_note"] = _ROTATED_APPROVAL_NOTE
    return ofit


def _lay_step_down_to_fit(
    step_path: str, printer_id: str, bbox: dict[str, float] | None = None,
) -> tuple[str, dict] | None:
    """Turn a STEP part that fits the bed only on another face.

    Kiln cannot turn the STEP file itself, so it turns its own mesh of it
    (:func:`kiln.step_import.ensure_mesh_path`, cached by content) with the
    STL machinery and slices that.  Returns ``(path, bed_fit_block)``, or
    ``None`` when this machine cannot convert the file or no turn fits --
    the caller then hands the slicer the file as modelled, as before.
    """
    import shutil
    import tempfile

    # The mesh as modelled is only the turn's input; its copy goes when the
    # turn is done, whichever way that went.
    scratch = tempfile.mkdtemp(prefix="kiln_step_fit_")
    try:
        from kiln import step_import

        mesh_path, _note = step_import.ensure_mesh_path(step_path, output_dir=scratch)
        oriented = _try_orient_to_fit(mesh_path, printer_id, bbox=bbox)
    except Exception:  # noqa: BLE001 -- no converter here, or a file it refuses
        _logger.debug("STEP not converted for orient-to-fit", exc_info=True)
        return None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if oriented is None:
        return None
    ofit = _oriented_fit(oriented)
    ofit["sliced_mesh"] = "kiln_step_mesh"
    ofit["note"] = (
        "Kiln turned this STEP part to fit the bed, so what was sliced is Kiln's own mesh "
        "of the file, not the slicer's reading of it."
    )
    return oriented[0], ofit


def _material_temp_block(
    printer_id: str | None, material_id: str | None, input_path: str | None = None,
) -> dict | None:
    """Bed-fit-gate-shaped temp-ceiling block dict, or None.

    Delegates to the print_gate single-source-of-truth check (which reads only
    PUBLIC datasheet/safety-floor data — printer rated max-temp + material
    safety-floor range, never the curated SME) and maps the verdict to this
    gate's ``{error_code, error_message}`` shape.
    """
    if not material_id:
        return None
    try:
        from kiln.printers.print_gate import check_material_temp

        v = check_material_temp(printer_id, material_id, job_path=input_path)
    except Exception:  # noqa: BLE001
        return None
    if v is None:
        return None
    block = {
        "error_code": v["code"],
        "error_message": (v["reason"] + " " + v.get("override_hint", "")).strip(),
        # Carry the Pro+ enrichment (material swap) the gate attached, so the
        # slice-layer block surfaces "here's what to print it in instead".
        "enrichment": v.get("enrichment"),
    }
    # And the rest of the fix the gate attached (print_gate._material_help):
    # what this printer runs, and what Kiln Pro adds or why it was not asked.
    for key in ("runs_here", "pro_adds", "pro_fix_missed"):
        if v.get(key):
            block[key] = v[key]
    return block


def _attach_fit_enrichment(
    fit: dict,
    input_path: str,
    printer_id: str | None,
    material_id: str | None,
) -> dict:
    """Attach Pro+ enrichment to an EXCEEDS_BED bed-fit block, in place.

    No-op for any other error code (OFF_BED is auto-centerable, not a split
    case).  The enrichment (real usable envelope + split plan) lives in
    kiln-pro; this just hands the gate's enricher the bbox the bed-fit
    validator already computed.  Never raises.
    """
    if not isinstance(fit, dict) or fit.get("error_code") != "EXCEEDS_BED":
        return fit
    try:
        from kiln.printers.print_gate import _maybe_enrich_block

        enrichment = _maybe_enrich_block(
            {"blocked": True, "code": "EXCEEDS_BED", "fit": fit},
            job_path=input_path,
            printer_id=printer_id,
            material_id=material_id,
        )
        if enrichment is not None:
            fit["enrichment"] = enrichment
    except Exception:  # noqa: BLE001 — enrichment must never break slicing
        pass
    return fit


def _gate_error_response(gate_err: dict) -> dict:
    """Build the slice tool's error response, carrying any Pro+ enrichment.

    Single chokepoint for the three slice-tool bed-fit-gate callsites so the
    enrichment block (when present) rides out alongside the standard error,
    without each callsite re-implementing the merge.
    """
    from kiln.server import _error_dict

    resp = _error_dict(
        gate_err.get("error_message", "Bed-fit check failed."),
        code=gate_err.get("error_code", "BED_FIT_ERROR"),
    )
    enrichment = gate_err.get("enrichment")
    if enrichment:
        resp["enrichment"] = enrichment
    # The rest of a refused filament's fix (print_gate._material_help).
    for key in ("runs_here", "pro_adds", "pro_fix_missed"):
        if gate_err.get(key):
            resp[key] = gate_err[key]
    return resp


def _attach_bed_fit(response: dict, gate_info: dict | None) -> None:
    """Put the bed-fit block on a slice door's success response.

    One helper for every door that runs the bed-fit gate, because the gate
    may hand the slicer a COPY -- centered, turned, or Kiln's mesh of a STEP
    turned -- and a result that does not carry the block cannot say so.
    A slice with no printer to check against has no block,
    and neither does a gate that reported nothing.  A sliced file that
    prints past the edge of the bed is said in ``warnings`` as well, and so
    is a part that was not checked because Kiln knows no bed for the
    printer (``VOLUME_UNKNOWN``), and a part that prints at the very edge
    of the bed.
    """
    if isinstance(gate_info, dict) and gate_info and gate_info.get("gate") != "skipped_no_printer":
        response["bed_fit"] = gate_info
        said = [gate_info["prints_past_bed"]] if gate_info.get("prints_past_bed") else []
        if gate_info.get("error_code") == "VOLUME_UNKNOWN" and gate_info.get("error_message"):
            said.append(gate_info["error_message"])
        if gate_info.get("at_the_edge"):
            said.append(gate_info["at_the_edge"])
        if said:
            # A new list: a door's own warnings may be shared with another block.
            response["warnings"] = [*response.get("warnings", []), *said]


def _auto_center_off_bed(
    input_path: str, fit: dict, effective_printer_id: str, auto_center: bool,
    bed: Any | None = None,
) -> tuple[str, dict | None, dict]:
    """Move an off-bed STL or 3MF onto the bed center in a temp copy.

    *fit* is the file's own ``OFF_BED_GEOMETRY`` verdict.  Returns the bed
    gate's ``(effective_input_path, error_dict_or_None, bed_fit_info)``: the
    copy and the copy's own verdict, or the refusal when ``auto_center`` is
    off, no move is suggested, or the moved copy still does not fit.  The
    original file is never touched.
    """
    from kiln.printers.bed_fit import validate_mesh_for_printer

    if not (auto_center and fit.get("suggested_translate")):
        # auto_center disabled or translation path unavailable — block.
        return input_path, fit, fit
    import tempfile

    stem, ext = os.path.splitext(os.path.basename(input_path))
    tmp_dir = tempfile.mkdtemp(prefix="kiln_bedfit_")
    centered_path = os.path.join(tmp_dir, f"{stem}_bedcentered{ext.lower()}")
    try:
        _write_translated_copy(input_path, fit["suggested_translate"], centered_path)
        _logger.info(
            "Auto-centered off-bed mesh for %s: translate %s -> %s",
            effective_printer_id, fit["suggested_translate"],
            centered_path,
        )
        # The same part, only moved onto the bed: a yes and a preview for
        # the design cover this copy, and the bed is checked on the copy.
        from kiln.print_signoff import COPY_MOVED, note_copy

        note_copy(input_path, centered_path, how=COPY_MOVED)
        _carry_part_notes(input_path, centered_path)
        fit["auto_centered"] = True
        fit["centered_input_path"] = centered_path
        fit["approval_carries"] = True
        _dx, _dy = (list(fit["suggested_translate"]) + [0.0, 0.0])[:2]
        fit["approval_note"] = (
            f"moved {math.hypot(float(_dx), float(_dy)):.0f} mm onto the bed; it is the same part, so a yes "
            "given for the design carries to this file, and the stage on this result shows the plate as it "
            "will print"
        )
        # The verdict is of the copy that is sliced, measured as a
        # turned copy is, never of where the design stood.
        fit.update(validate_mesh_for_printer(centered_path, effective_printer_id, bed=bed))
        if not fit["ok"] and fit["error_code"] in ("OFF_BED_GEOMETRY", "EXCEEDS_BED"):
            return input_path, fit, fit
        return centered_path, None, fit
    except Exception as exc:  # noqa: BLE001
        _logger.warning("Auto-center failed: %s", exc)
        fit["error_message"] = (
            f"{fit['error_message']} "
            f"(auto-center also failed: {_plain_words.said(exc)})"
        )
        return input_path, fit, fit


def _carry_part_notes(part_path: str, copy_path: str) -> None:
    """A moved copy is the same part: the color it was asked for, where it
    came from and what the person calls it go with it, so the slice and the
    stage of the copy say what they say of the part.  Never raises."""
    try:
        from kiln import arrival, declared_color

        declared_color.carry(part_path, copy_path)
        arrival.carry(part_path, copy_path)
    except Exception:  # noqa: BLE001 -- a copy is sliced without its notes
        _logger.debug("notes not carried to %s", copy_path, exc_info=True)


def _write_translated_copy(input_path: str, translate: list[float], dst: str) -> None:
    """Write *dst*: the STL or 3MF at *input_path* moved by ``(x, y, z)`` mm."""
    tx, ty, tz = (list(translate) + [0.0, 0.0, 0.0])[:3]
    if input_path.lower().endswith(".3mf"):
        from kiln.threemf_placement import translate_3mf

        translate_3mf(input_path, float(tx), float(ty), dst, dz_mm=float(tz))
        return
    from kiln.printers.bed_fit import apply_translation_to_stl

    apply_translation_to_stl(input_path, [tx, ty, tz], dst)


def _cannot_move_sentence(input_path: str, fit: dict) -> str:
    """The off-bed refusal for a file Kiln does not move itself.

    The bed check's own sentence offers ``auto_center``, which is already on
    here and moves only STL and 3MF files, so this says what does work.
    """
    ext = os.path.splitext(input_path)[1].lower() or "this"
    bed = fit.get("build_volume") or (256, 256)
    return (
        f"This {ext} file sits off the printer's bed, and Kiln moves only STL and 3MF files onto "
        f"the bed itself. Center it first with center_model_on_bed(file_path=..., "
        f"bed_x_mm={float(bed[0]):g}, bed_y_mm={float(bed[1]):g}), which writes an STL beside "
        "it, then slice that file."
    )


def _apply_bed_fit_gate(
    input_path: str,
    effective_printer_id: str | None,
    auto_center: bool,
    material_id: str | None = None,
    bed: Any | None = None,
) -> tuple[str, dict | None, dict]:
    """Pre-slice safety gate: verify the mesh fits within the printer's
    build volume and hasn't been placed off-bed (origin-centered
    geometry can drive the nozzle into the purge tool).

    When ``auto_center=True`` (default) and the mesh is off-bed but
    physically fits, we translate it to a bed-centered copy in a temp
    directory and return that path.  The original file is not modified.

    When the mesh exceeds the build volume as modelled, a quarter turn
    that fits is tried first (an STL directly, a STEP as Kiln's mesh of it)
    and the turned copy is the effective input.  When no turn fits we
    return an error dict — translation can't fix that.

    Returns ``(effective_input_path, error_dict_or_None, bed_fit_info)``.
    The caller uses ``effective_input_path`` for slicing.  If
    ``error_dict_or_None`` is not None, the caller should return it
    immediately instead of slicing.
    """
    from kiln.printers.bed_fit import validate_mesh_for_printer

    if not effective_printer_id:
        # No printer context — skip the gate.  The caller probably knows
        # what they're doing (e.g. generic slice without a target printer).
        return input_path, None, {"gate": "skipped_no_printer"}

    # Material temperature ceiling — independent of fit.  Refuse a material the
    # printer's hotend physically cannot reach (a plastic whose lowest printing
    # temperature is above the hotend's rating).  Authoritative here because
    # the material is resolved at slice time.
    temp_block = _material_temp_block(effective_printer_id, material_id, input_path)
    if temp_block is not None:
        return input_path, temp_block, temp_block

    if not input_path.lower().endswith(".stl"):
        # An STL and a 3MF are moved onto the bed in a copy (the 3MF by its
        # build-item transforms, so its parts, colors and settings stay as
        # they are); other formats are measured and never moved.  A STEP the
        # slicer places itself, with one exception -- a part that fits only
        # lying on another face is turned as Kiln's mesh of it.
        fit = validate_mesh_for_printer(input_path, effective_printer_id, bed=bed)
        fit["approval_carries"] = True  # nothing below moves the mesh but the turn or the centering
        if fit.get("fits_on_another_face") and auto_center:
            laid = _lay_step_down_to_fit(input_path, effective_printer_id, fit.get("bbox"))
            if laid is not None:
                return laid[0], None, laid[1]
        if (
            not fit["ok"] and fit["error_code"] == "OFF_BED_GEOMETRY"
            and input_path.lower().endswith(".3mf")
        ):
            return _auto_center_off_bed(input_path, fit, effective_printer_id, auto_center, bed=bed)
        if not fit["ok"] and fit["error_code"] in ("OFF_BED_GEOMETRY", "EXCEEDS_BED"):
            if fit["error_code"] == "OFF_BED_GEOMETRY" and auto_center:
                fit["error_message"] = _cannot_move_sentence(input_path, fit)
            _attach_fit_enrichment(fit, input_path, effective_printer_id, material_id)
            return input_path, fit, fit
        return input_path, None, fit

    fit = validate_mesh_for_printer(input_path, effective_printer_id)
    # Whether a yes given on the DESIGN mesh still describes what will print.
    # The gate slices a moved or rotated COPY when it has to; the two
    # transforms below say so, and by how much, and the stage on the slice
    # result shows the plate as it will print so that is what gets approved.
    fit["approval_carries"] = True
    if fit["ok"]:
        return input_path, None, fit
    if fit["error_code"] == "EXCEEDS_BED":
        # Auto-orient before giving up: a part too tall/wide as-modelled often
        # fits once rotated. (Free: public orientation helper + datasheet bed.)
        oriented = _try_orient_to_fit(
            input_path, effective_printer_id, recenter=auto_center, bbox=fit.get("bbox"),
        )
        if oriented is not None:
            return oriented[0], None, _oriented_fit(oriented)
        _attach_fit_enrichment(fit, input_path, effective_printer_id, material_id)
        return input_path, fit, fit
    if fit["error_code"] == "OFF_BED_GEOMETRY":
        return _auto_center_off_bed(input_path, fit, effective_printer_id, auto_center)
    # Unknown warn-only states (BBOX_UNKNOWN, VOLUME_UNKNOWN) — pass through.
    return input_path, None, fit


# ---------------------------------------------------------------------------
# Placement on an occupied plate
# ---------------------------------------------------------------------------
#
# A slice must not move the new part to the center of the plate whatever is
# already there -- onto the part the last print left behind.  The plate
# record (kiln.plate_state) says when that part is still there; from here
# every slice door takes a ``placement``.  On an occupied plate with no spot
# named, a door that goes on to print refuses, and a door that starts nothing
# slices for an empty bed and says what the record holds.  A named spot is
# asked of kiln-pro (kiln._pro_placement_bridge): when it is safe the part is
# moved there in a temp copy and sliced, and the sliced file is looked at
# once more before it is handed on.  Nothing
# here computes clearance: the verdict is the engine's; the doors, the
# translation and every refusal's wording are public Kiln's.
#
# Two failure directions, on purpose.  An OCCUPIED plate with no verdict
# fails CLOSED: nothing is sliced onto it.  An UNRECORDED plate (status
# ``unknown``) fails OPEN at the door: it slices exactly as it always did.
# That is defensible because the record is written only by Kiln's own starts
# and its print-ended hook -- "no record" means Kiln never put a part there,
# not that a part might be there -- and a person's own manual print is
# theirs to clear.

_PLACEMENT_TIER_NOTE = (
    "The clearance verdict is free; placing and starting a second print on an "
    "occupied plate is part of Kiln Pro (https://kiln3d.com/pricing)."
)
#: The note where the verdict does not say a quiet start would stand on this
#: plate: no tier is named on a plate where paying would start nothing.
_PLACEMENT_FREE_NOTE = "The clearance verdict is free on every tier."


def _quiet_start_would_stand(verdict: Any) -> bool:
    """Whether the verdict says a print could start beside what is on this
    plate on the plan's tier (``record.quiet_start``).  A verdict that does
    not say -- no verdict, no record, a service older than the field --
    reads as no: a tier is named only where it would start the print."""
    record = verdict.get("record") if isinstance(verdict, dict) else None
    return isinstance(record, dict) and record.get("quiet_start") is True


def _places_withheld(verdict: Any) -> bool:
    """Whether the verdict counted spots beside the part but did not say
    where (below the plan's tier ``spots`` is emptied and ``spots_found``
    still counts).  A region is resolved from the places, so without them
    it cannot be -- and "no room" would be false."""
    if not isinstance(verdict, dict) or verdict.get("spots"):
        return False
    found = verdict.get("spots_found")
    return isinstance(found, int) and found > 0


#: The nine regions a person can name: thirds of the bed in X and Y.  Front
#: is low Y and left is low X, the way the printer's own screen draws the
#: plate.  ``centre`` spellings are accepted too (spelling-ok: typed word).
_REGION_ROWS = ("front", "middle", "back")
_REGION_COLUMNS = ("left", "center", "right")
PLACEMENT_REGIONS = tuple(
    "center" if (r, c) == (1, 1) else f"{_REGION_ROWS[r]}-{_REGION_COLUMNS[c]}"
    for r in range(3)
    for c in range(3)
)
_PROFILE_NUMBER_KEYS = ("layer_height", "skirts", "skirt_distance", "brim_width")
_PLACEABLE_EXTENSIONS = (".stl", ".3mf")


def _plate_holds_sentence(state: Any) -> str:
    """The record's own opening (:meth:`kiln.plate_state.PlateState.holds_sentence`)."""
    return state.holds_sentence()


def _no_verdict_sentence(state: Any, miss: Any) -> str:
    """The fail-closed refusal, in the shared voice of every served door.

    What is on the line is the plate record's own opening; the cause and
    the fix are :func:`kiln.served_answer.sentence`'s, so this door says
    "this computer is offline" in exactly the words the motion and blade
    doors say it, and a refusal in the server's own words is appended
    whole.  *miss* is the bridge's :class:`~kiln.served_answer.Miss`; a
    bare cause string or nothing at all reads as "didn't answer".
    """
    from kiln import served_answer

    if not isinstance(miss, served_answer.Miss):
        cause = miss if isinstance(miss, str) and miss in served_answer.CAUSES else "unanswered"
        miss = served_answer.Miss(cause)
    return served_answer.sentence(
        miss,
        feature="clearance check",
        on_the_line=_plate_holds_sentence(state),
        cannot="check whether a second part fits safely beside it",
        wont="won't slice onto this plate",
        safe_remedy="clear the plate and say so",
    )


def _region_cell(name: str) -> tuple[int, int] | None:
    """``"back-left"`` -> ``(2, 0)``; ``None`` for anything that is not a region."""
    n = name.strip().lower().replace("_", "-").replace(" ", "-").replace("centre", "center")  # spelling-ok: typed word
    if n in ("center", "middle", "middle-center", "center-center"):
        return (1, 1)
    parts = n.split("-")
    if len(parts) != 2 or parts[0] not in _REGION_ROWS or parts[1] not in _REGION_COLUMNS:
        return None
    return (_REGION_ROWS.index(parts[0]), _REGION_COLUMNS.index(parts[1]))


def _region_name(cell: tuple[int, int]) -> str:
    return PLACEMENT_REGIONS[cell[0] * 3 + cell[1]]


def _cell_of(x: float, y: float, bed: list[float]) -> tuple[int, int]:
    """Which third-by-third region of *bed* the point ``(x, y)`` falls in."""
    col = min(2, max(0, int(x // (float(bed[0]) / 3.0))))
    row = min(2, max(0, int(y // (float(bed[1]) / 3.0))))
    return (row, col)


def _spot_center(spot: dict[str, Any], part: dict[str, Any] | None) -> tuple[float, float] | None:
    """The footprint center of a verdict spot: its rect when it names one,
    else its origin plus half the part's size (``at_mm`` is the min corner)."""
    rect = spot.get("footprint_mm")
    if isinstance(rect, (list, tuple)) and len(rect) == 4:
        return ((float(rect[0]) + float(rect[2])) / 2.0, (float(rect[1]) + float(rect[3])) / 2.0)
    at = spot.get("at_mm")
    if not (isinstance(at, (list, tuple)) and len(at) == 2):
        return None
    size = (part or {}).get("size_mm") or [0.0, 0.0]
    return (float(at[0]) + float(size[0]) / 2.0, float(at[1]) + float(size[1]) / 2.0)


def _regions_with_room(spots: list[dict[str, Any]], part: dict[str, Any] | None, bed: list[float]) -> list[str]:
    cells: set[tuple[int, int]] = set()
    for spot in spots:
        center = _spot_center(spot, part)
        if center is not None:
            cells.add(_cell_of(center[0], center[1], bed))
    return [_region_name(cell) for cell in sorted(cells)]


def _parse_placement(placement: Any) -> tuple[str, Any, str | None]:
    """``(kind, value, problem)`` -- kind is ``auto`` / ``keep`` / ``spot`` / ``region``.

    A JSON-encoded ``"[x, y]"`` is read as a spot, since a host may hand a
    list through as its text.  *problem* is the sentence for anything else.
    """
    accepted = ", ".join(PLACEMENT_REGIONS)
    if placement is None:
        return "auto", "auto", None
    if isinstance(placement, str):
        text = placement.strip()
        if text.startswith("["):
            try:
                placement = json.loads(text)
            except ValueError:
                return "auto", None, f"placement {placement!r} is not a spot; give [x, y] in mm"
        else:
            low = text.lower()
            if low in ("", "auto"):
                return "auto", "auto", None
            if low == "keep":
                return "keep", "keep", None
            cell = _region_cell(low)
            if cell is not None:
                return "region", cell, None
            return "auto", None, f'placement {placement!r} is not a spot ([x, y] in mm), "keep", or a region ({accepted})'
    if isinstance(placement, (list, tuple)) and len(placement) == 2:
        try:
            return "spot", [float(placement[0]), float(placement[1])], None
        except (TypeError, ValueError):
            pass
    return "auto", None, f'placement {placement!r} is not a spot ([x, y] in mm), "keep", or a region ({accepted})'


def _profile_settings(profile_path: str | None, keys: tuple[str, ...]) -> dict[str, str]:
    """*keys* as a slicer profile states them, as text, when they are
    trivially readable; ``{}`` otherwise.  An ``.ini`` line or a ``.json``
    entry (its first value when it is a list)."""
    out: dict[str, str] = {}
    if not profile_path:
        return out
    try:
        text = Path(profile_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    if str(profile_path).lower().endswith(".json"):
        try:
            data = json.loads(text)
        except ValueError:
            return out
        for key in keys:
            value = data.get(key) if isinstance(data, dict) else None
            if isinstance(value, list) and value:
                value = value[0]
            if value is not None:
                out[key] = str(value).strip()
        return out
    for key in keys:
        m = re.search(rf"^\s*{re.escape(key)}\s*=\s*(.*?)\s*$", text, re.MULTILINE)
        if m:
            out[key] = m.group(1)
    return out


def _leading_number(text: str | None) -> float | None:
    m = re.match(r"\s*([-+]?\d+(?:\.\d+)?)", text or "")
    return float(m.group(1)) if m else None


def _profile_numbers(profile_path: str | None) -> dict[str, float]:
    """``layer_height`` / ``skirts`` / ``skirt_distance`` / ``brim_width`` from a
    slicer profile, when they are trivially readable; ``{}`` otherwise."""
    out: dict[str, float] = {}
    for key, text in _profile_settings(profile_path, _PROFILE_NUMBER_KEYS).items():
        number = _leading_number(text)
        if number is not None:
            out[key] = number
    return out


def _part_envelope(input_path: str, profile_path: str | None) -> tuple[dict[str, Any] | None, dict[str, float] | None]:
    """``(part, bbox)`` for the request: the part's size from its bbox, the
    layer height and the widest thing the slicer draws around it (skirt or
    brim) from the profile -- the slicer's own defaults when the profile is
    silent -- and a tower when the 3MF asks for more than one filament.
    Color changes are unknown before slicing.  ``(None, None)`` when the
    geometry cannot be read."""
    from kiln.printers.bed_fit import compute_mesh_bbox

    try:
        bbox = compute_mesh_bbox(input_path)
    except Exception:  # noqa: BLE001 -- unreadable geometry is "no envelope"
        bbox = None
    if not bbox:
        return None, None
    numbers = _profile_numbers(profile_path)
    skirts = numbers.get("skirts", 1.0)
    skirt_distance = numbers.get("skirt_distance", 6.0)
    skirt = max(numbers.get("brim_width", 0.0), skirt_distance if skirts > 0 else 0.0)
    tower: list[float] | None = None
    if input_path.lower().endswith(".3mf"):
        try:
            tower = [30.0, 30.0] if _detect_3mf_multicolor(input_path) else None
        except Exception:  # noqa: BLE001
            tower = None
    part = {
        "size_mm": [
            round(bbox["x_max"] - bbox["x_min"], 3),
            round(bbox["y_max"] - bbox["y_min"], 3),
            round(bbox["z_max"] - bbox["z_min"], 3),
        ],
        "layer_height_mm": numbers.get("layer_height", 0.2),
        "tower_mm": tower,
        "colour_changes_at_mm": [],  # spelling-ok: wire key
        "skirt_mm": skirt,
    }
    return part, bbox


def _place_copy(input_path: str, bbox: dict[str, float], target_min: list[float]) -> tuple[str | None, str | None]:
    """A temp copy of *input_path* with its footprint origin at *target_min*,
    or ``(None, sentence)`` for a format Kiln cannot move without re-exporting."""
    import tempfile

    ext = os.path.splitext(input_path)[1].lower()
    if ext not in _PLACEABLE_EXTENSIONS:
        return None, (
            f"Kiln can place an STL or a 3MF beside a part on the plate, not {ext or 'this format'}; "
            "convert it first (import_external_mesh) or clear the plate and say so."
        )
    dx = float(target_min[0]) - float(bbox["x_min"])
    dy = float(target_min[1]) - float(bbox["y_min"])
    stem = os.path.splitext(os.path.basename(input_path))[0]
    dst = os.path.join(tempfile.mkdtemp(prefix="kiln_placement_"), f"{stem}_placed{ext}")
    if ext == ".stl":
        from kiln.printers.bed_fit import apply_translation_to_stl

        apply_translation_to_stl(input_path, [dx, dy, 0.0], dst)
    else:
        from kiln.threemf_placement import translate_3mf

        translate_3mf(input_path, dx, dy, dst)
    from kiln.print_signoff import COPY_MOVED, note_copy

    note_copy(input_path, dst, how=COPY_MOVED)
    _carry_part_notes(input_path, dst)
    return dst, None


def _spots_clause(verdict: dict[str, Any] | list[dict[str, Any]] | None) -> str:
    """What the refusal says about room beside the part.

    With the places in hand (the plan's own tier), the best few are named.
    Without them, the COUNT still is -- the verdict carries ``spots_found``
    on every tier -- so a person is told room exists, rather than being
    handed a list they cannot print at.  The plan's tier is named beside
    the count only where the verdict says a print could start there on it
    (:func:`_quiet_start_would_stand`); elsewhere the count is said plainly,
    because paying would buy no start on that plate.
    """
    if isinstance(verdict, list):
        verdict = {"spots": verdict, "spots_found": len(verdict)}
    if not isinstance(verdict, dict):
        return ""
    spots = verdict.get("spots") or []
    named: list[str] = []
    for spot in spots[:3]:
        at = spot.get("at_mm") if isinstance(spot, dict) else None
        if isinstance(at, (list, tuple)) and len(at) == 2:
            clear = spot.get("clearance_mm")
            named.append(
                f"[{float(at[0]):g}, {float(at[1]):g}]"
                + (f" ({float(clear):g} mm clear)" if isinstance(clear, (int, float)) else "")
            )
    if named:
        return f" Spots with room: {', '.join(named)}."
    found = verdict.get("spots_found")
    if isinstance(found, int) and found > 0:
        count = f" {found} spot{'s' if found != 1 else ''} beside it would fit"
        if _quiet_start_would_stand(verdict):
            from kiln.tiers_and_terms import plan_offer

            offer = plan_offer("pro", "Printing beside what is on the plate")
            if not offer.sells:
                return f"{count}. {offer.words}"
            return count + "; printing around what is on the plate is part of Kiln Pro (https://kiln3d.com/pricing)."
        return count + "."
    return ""


def _refusal_sentences(verdict: dict[str, Any]) -> str:
    sentences = [
        str(r.get("sentence") or "").strip()
        for r in (verdict.get("refusals") or [])
        if isinstance(r, dict) and r.get("sentence")
    ]
    return " ".join(s if s.endswith(".") else s + "." for s in sentences) or "the engine named no safe way to place it there."


def _placement_refusal(
    message: str, code: str, *, state: Any, bed: list[float] | None, verdict: dict[str, Any] | None = None,
    miss: Any = None,
) -> dict[str, Any]:
    """The error dict every placement refusal shares: the record, the spots
    that would work, the plate as the engine (or the record) sees it, and
    -- when the refusal is a miss -- the shared voice's ``why`` fields
    beside the sentence (never inside it)."""
    from kiln import served_answer
    from kiln.server import _error_dict

    resp = _error_dict(message, code=code)
    if isinstance(miss, served_answer.Miss):
        resp.update(served_answer.fields(miss))
    resp["plate"] = state.to_dict()
    resp["spots"] = list(verdict.get("spots") or []) if isinstance(verdict, dict) else []
    resp["occupancy"] = (verdict.get("occupancy") if isinstance(verdict, dict) else None) or state.occupancy(bed)
    if isinstance(verdict, dict):
        resp["placement"] = verdict
    # The names a region may be given -- none where the places, and so any
    # region, cannot be resolved.
    resp["regions"] = [] if _places_withheld(verdict) else list(PLACEMENT_REGIONS)
    if _quiet_start_would_stand(verdict):
        from kiln.tiers_and_terms import plan_offer

        resp["tier_note"] = plan_offer(
            "pro", "Starting a second print beside one on the plate"
        ).tail(_PLACEMENT_TIER_NOTE)
    else:
        resp["tier_note"] = _PLACEMENT_FREE_NOTE
    offer = _bench_offer(state, verdict)
    if offer is not None:
        resp["bench_offer"] = offer
    return resp


def _bench_offer(state: Any, verdict: dict[str, Any] | None) -> dict[str, Any] | None:
    """The point-of-need door: a refusal that rests on a block a lesson can
    teach offers that lesson (:func:`kiln.bench.offer`), instead of a dead
    end."""
    try:
        from kiln import bench

        record = verdict.get("record") if isinstance(verdict, dict) else None
        printer_id = str(record.get("printer_id") or "") if isinstance(record, dict) else ""
        return bench.offer(
            bench.unit_from_machine(getattr(state, "machine", None)), bench.refusal_blanks(verdict), "print_beside",
            model_name=bench._display_name(printer_id) if printer_id else "printer",
        )
    except Exception:  # noqa: BLE001 -- an offer is a courtesy; the refusal stands without it
        _logger.debug("bench offer skipped", exc_info=True)
        return None


#: What the note of a slice that starts nothing says after the record's own
#: sentence.
_SLICED_FOR_AN_EMPTY_BED = (
    "This file is sliced for an empty bed, and Kiln checks the bed before any print starts. "
    "Name a spot and Kiln checks a place beside what is there instead."
)

#: What an assistant passes to slice beside what the record holds: beside the
#: note, never in it.
_NAME_A_SPOT = {"tool": "slice_model", "input": "placement", "value": "<the spot the person names>"}

#: How a note opens, and ends, when no plate was read for the slice.
_NO_BED_CHECKED = "Kiln checked no bed for this slice"
_CHECKED_AT_THE_START = "It checks the bed of the printer a print starts on, before the print starts."


def _machines_set_up_as(model_row: str) -> tuple[list[tuple[str, Any]], bool]:
    """``([(name, machine)], claimed)``: one entry for each machine set up as
    the catalog row *model_row*, and whether any saved printer's settings
    name that model.

    The machines read are the ones this process has open, under the name
    their owner chose and by the adapter's own declared model
    (:func:`kiln.plate_state.declared_model_of`), and each saved printer the
    settings give that model whose machine and name are not open here, read
    from its settings alone (:class:`kiln.registry.SavedMachine`).  Each
    counts once, by its identity (:func:`kiln.plate_state.machine_id`): a
    name can be held by another machine.  No printer is opened, asked or
    waited for.  Raises whatever the registry or the settings raise.
    """
    import kiln.server as _srv
    from kiln import plate_state
    from kiln.printers.bed_fit import catalog_printer_id

    registry = _srv._get_registry()
    open_now = registry.list_all()
    machines: dict[str, tuple[str, Any]] = {}
    open_here: set[str] = set()
    for name in registry.list_machines():
        held = open_now.get(name)
        identity = plate_state.machine_id(held) if held is not None else ""
        if not identity:
            continue
        open_here.add(identity)
        declared = plate_state.declared_model_of(held)
        if declared and catalog_printer_id(declared, typos=False) == model_row:
            machines.setdefault(identity, (name, held))
    claimed = False
    for name, entry in (_srv._read_config_printers() or {}).items():
        if catalog_printer_id(str(entry.get("printer_model") or ""), typos=False) != model_row:
            continue
        claimed = True
        saved = _srv._saved_entry_machine(entry) if str(name) not in open_now else None
        identity = plate_state.machine_id(saved) if saved is not None else ""
        if identity and identity not in open_here:
            machines.setdefault(identity, (str(name), saved))
    return list(machines.values()), claimed


def _printer_the_slice_is_for(
    adapter: Any, effective_printer_id: str | None,
) -> tuple[Any | None, str | None, str | None]:
    """``(printer, saved name, why not)`` for a slice that names no printer:
    the one whose plate is the slice's, for its record to be read by.

    *adapter*, the printer in hand, with no name, unless it is declared as
    another model than the slice is for -- both spelling a catalog row
    (:func:`kiln.printers.bed_fit.catalog_printer_id`).  Then the one
    machine set up as the slice's model (:func:`_machines_set_up_as`), with
    its name; with none or several, ``(None, None, sentence)``.  A model
    either side does not spell reads as the same printer.  Never raises.
    """
    from kiln import plate_state
    from kiln.printers.bed_fit import catalog_printer_id, get_printer_display_name

    try:
        wanted = catalog_printer_id(effective_printer_id, typos=False) if effective_printer_id else None
        declared = plate_state.declared_model_of(adapter)
        in_hand = catalog_printer_id(declared, typos=False) if declared else None
        if wanted is None or in_hand is None or wanted == in_hand:
            return adapter, None, None
        machines, claimed = _machines_set_up_as(wanted)
        model = get_printer_display_name(wanted) or wanted
    except Exception:  # noqa: BLE001 -- a model that cannot be compared reads as the printer in hand
        _logger.debug("the printer a slice is for was not settled", exc_info=True)
        return adapter, None, None
    if len(machines) == 1:
        name, held = machines[0]
        return held, name, None
    if machines:
        why = f"more than one of your saved printers is set up as {model}"
        return None, None, f"{_NO_BED_CHECKED}: {why}. It checks the bed of the one a print starts on, before the print starts."
    if claimed:
        why = f"it could not read the bed record of the printer you set up as {model}"
    else:
        why = f"none of your saved printers is set up as {model}"
    return None, None, f"{_NO_BED_CHECKED}: {why}. {_CHECKED_AT_THE_START}"


def _note_the_plate(adapter: Any, effective_printer_id: str | None, printer_name: str | None) -> dict[str, Any]:
    """The plate gate's ``info`` for a slice that starts nothing and names
    no spot: the record is read and said, never refused on.

    The record is the named printer's; with none named, the one of the
    printer the slice is for (:func:`_printer_the_slice_is_for`).  A clear
    or unrecorded plate, and a call whose question also asks about the bed,
    answer as the gate answers them for any door.  A record that holds a
    part answers ``plate: "not_checked"`` with ``note`` (what the record
    holds, that the file is for an empty bed, that the bed is checked
    before a start), ``record`` and, when the printer was found by its
    model, ``printer``.  No plate read answers ``plate: "not_checked"``
    with ``note`` saying why.  Asks no server and takes no look.
    """
    from kiln import plate_state

    saved_as = None
    if not printer_name:
        adapter, saved_as, why_not = _printer_the_slice_is_for(adapter, effective_printer_id)
        if adapter is None:
            return {"plate": "not_checked", "gate": "no_plate_read", "note": why_not}
    state = plate_state.read(adapter)
    if not state.occupied:
        return {"plate": state.status}
    if plate_yes.asks_about_the_bed(printer_name):
        return {"plate": "unknown", "gate": "person_asked"}
    whose = f"Kiln's record for your printer `{saved_as}` says:" if saved_as else "Kiln's record says:"
    info: dict[str, Any] = {
        "plate": "not_checked", "gate": "noted",
        "note": f"{whose} {_plate_holds_sentence(state)} {_SLICED_FOR_AN_EMPTY_BED}",
        "record": state.to_dict(),
        "next": dict(_NAME_A_SPOT),
    }
    if saved_as:
        info["printer"] = saved_as
    return info


def _apply_plate_placement(
    input_path: str,
    *,
    effective_printer_id: str | None,
    printer_name: str | None,
    placement: Any,
    profile_path: str | None = None,
    adapter: Any | None = None,
    copies: int | None = None,
    spacing_mm: float = 10.0,
    starts_nothing: bool = False,
) -> tuple[str, dict | None, dict]:
    """Pre-slice gate for a plate that still holds the last print.

    Same return shape as :func:`_apply_bed_fit_gate` --
    ``(effective_input_path, error_dict_or_None, info)`` -- and called by
    every door that reaches the slicer BEFORE it, so a part is placed
    beside the occupant first and checked against the bed second.  A door
    that already holds the target's *adapter* passes it; otherwise the
    machine is resolved from *printer_name* the way every tool does.

    * plate ``clear`` or ``unknown`` (no printer, no record, the hosted
      process): the input passes through unchanged, ``info["plate"]`` says
      which.  ``unknown`` fails OPEN here, deliberately: the record is
      written only by Kiln's own starts and print-ended hook, so no record
      means Kiln never put a part on this plate -- not that one might be
      there -- and a manual print of the person's own is theirs to clear;
    * plate ``occupied`` and no *placement*: refuse
      (``PLACEMENT_PLATE_OCCUPIED``) with what is there, a look at the
      plate (:func:`kiln.plate_state.offer_look` -- how old the record is
      and, where the machine has a camera, a frame) and, when a verdict
      is obtainable, the spots that would work;
    * a spot ``[x, y]``, ``"keep"`` or a named region: ask the bridge.  A
      region is resolved here, never in the engine -- the spots of an
      ``"auto"`` verdict whose footprint center falls in that third of the
      bed, best clearance first -- and refused by name when none does;
    * refused: the verdict's own sentences, spots and occupancy ride the
      error;
    * ok: the part is moved to the verdict's spot in a temp copy (an STL by
      its vertices, a 3MF by its build items, anything else refused) and
      that copy is the effective input, with ``info["placement"]`` the
      verdict and ``approval_carries`` true: the copy is recorded as the
      same part moved (:func:`kiln.print_signoff.note_copy`), so a yes for
      the part covers it;
    * no verdict at all (offline, signed out, nothing answered): REFUSE.
      The plate holds a part and Kiln cannot check clearance, so nothing is
      sliced onto it; the sentence says why and what to do.

    With *copies* of 2 or more the gate FILLS the plate instead of placing
    one part: as many copies as fit, up to *copies*, merged into one STL
    that is the effective input, and ``info["fill"]`` says how many
    (:func:`_fill_plate_placement`).  ``copies=1`` is the one-part path.

    With *starts_nothing* -- the caller makes a file, and nothing in its
    call can go on to a start -- a slice that names no spot is never
    refused on the record: the input passes through unchanged, to be
    sliced for an empty bed, and ``info`` is :func:`_note_the_plate`'s.
    Every door that starts a print refuses on the same record at the start
    (:func:`kiln.plate_state.start_refusal`).  A spot, a region, ``"keep"``
    and *copies* of 2 or more are judged the same either way.

    The caller runs :func:`_verify_plate_placement` on the sliced file and
    :func:`_attach_placement` on its success response.
    """
    import kiln.server as _srv
    from kiln import _pro_placement_bridge as bridge
    from kiln import plate_state

    kind, value, problem = _parse_placement(placement)
    if problem:
        return input_path, _srv._error_dict(problem, code="PLACEMENT_INVALID"), {"plate": "unknown"}
    if copies is not None and (isinstance(copies, bool) or not isinstance(copies, int) or copies < 1):
        return input_path, _srv._error_dict(
            f"copies {copies!r} is not a number of copies; give a whole number of 1 or more.", code="PLACEMENT_INVALID",
        ), {"plate": "unknown"}
    fill = copies is not None and copies > 1
    if fill and kind != "auto":
        return input_path, _srv._error_dict(
            "Copies go wherever they fit on the plate, so they take no spot, region or keep; "
            "leave placement out, or ask for one copy at that spot.",
            code="PLACEMENT_INVALID",
        ), {"plate": "unknown"}
    try:
        from kiln.runtime_env import is_hosted_multitenant

        if is_hosted_multitenant():
            return input_path, None, {"plate": "unknown", "gate": "skipped_hosted"}
    except Exception:  # noqa: BLE001
        pass
    if adapter is None:
        try:
            adapter = _srv._resolve_adapter(printer_name)
        except Exception:  # noqa: BLE001 -- no printer means no plate record
            adapter = None
    if fill:
        return _fill_plate_placement(
            input_path, copies=int(copies or 0), spacing_mm=spacing_mm,
            effective_printer_id=effective_printer_id, profile_path=profile_path, adapter=adapter,
        )
    if adapter is None:
        return input_path, None, {"plate": "unknown", "gate": "skipped_no_printer"}
    if starts_nothing and kind == "auto":
        return input_path, None, _note_the_plate(adapter, effective_printer_id, printer_name)
    state = plate_state.read(adapter)
    if not state.occupied:
        return input_path, None, {"plate": state.status}
    if kind == "auto" and plate_yes.asks_about_the_bed(printer_name):
        # Nothing is started by this call, and the person is asked about the bed.
        return input_path, None, {"plate": "unknown", "gate": "person_asked"}

    from kiln.printers.bed_fit import printer_bed_volume

    volume = printer_bed_volume(effective_printer_id)
    bed = [float(volume[0]), float(volume[1])] if volume else None
    part, bbox = _part_envelope(input_path, profile_path)
    pid = effective_printer_id or plate_state.declared_model_of(adapter) or ""
    holds = _plate_holds_sentence(state)
    occupied_info = {"plate": "occupied"}

    if kind == "auto":
        probe, reason = bridge.ask(bridge.request_for(adapter, pid, placement="auto", part=part))
        # A region is offered only where one can be resolved: without the
        # places, naming one could only be refused.
        ways = "placement=[x, y] in mm" if _places_withheld(probe) else 'placement=[x, y] in mm, or a region such as "front-left"'
        # The caller named no spot, so nothing says they know a part is
        # there: this is the refusal a stale record produces.  It carries
        # a look at the plate rather than leaving the record's word as the
        # last one.
        offer = plate_state.offer_look(adapter, state)
        if probe is None:
            # Nothing can check a spot right now, so one they named would be
            # refused too: say that nothing was checked and why, and ask for
            # the plate, never for a spot.
            message = _no_verdict_sentence(state, reason)
        else:
            message = (
                f"{holds} Slicing now would put the new part on top of it. Name a spot beside it "
                f"({ways}), or clear the plate and say so.{_spots_clause(probe)}"
            )
        refusal = _placement_refusal(
            f"{message} {offer.sentence}", "PLACEMENT_PLATE_OCCUPIED", state=state, bed=bed, verdict=probe, miss=reason,
        )
        refusal.update(offer.fields())
        return input_path, refusal, occupied_info

    if kind == "region":
        if bed is None:
            return input_path, _placement_refusal(
                f"{holds} Kiln does not know this printer's bed size, so it cannot resolve a region; "
                "name the spot as [x, y] in mm instead.",
                "PLACEMENT_INVALID", state=state, bed=bed,
            ), occupied_info
        probe, reason = bridge.ask(bridge.request_for(adapter, pid, placement="auto", part=part))
        if probe is None:
            return input_path, _placement_refusal(_no_verdict_sentence(state, reason), "PLACEMENT_NO_VERDICT", state=state, bed=bed, miss=reason), occupied_info
        if _places_withheld(probe):
            # Room exists; where is the plan's tier's answer, and a region
            # cannot be resolved without it.  Never "no room" -- that would
            # be false -- and the tier only where paying would start the
            # print (_spots_clause).
            message = (
                f"{holds}{_spots_clause(probe)} Kiln can't tell whether one is {_region_name(value)} without "
                "where they are: name a spot as [x, y] in mm to check it, or clear the plate and say so."
            )
            return input_path, _placement_refusal(message, "PLACEMENT_REGION_UNRESOLVED", state=state, bed=bed, verdict=probe), occupied_info
        spots = [s for s in (probe.get("spots") or []) if isinstance(s, dict)]
        in_region = []
        for spot in spots:
            center = _spot_center(spot, part)
            if center is not None and _cell_of(center[0], center[1], bed) == value:
                in_region.append(spot)
        if not in_region:
            rooms = _regions_with_room(spots, part, bed)
            if not rooms:
                where = "there is no safe spot anywhere beside it"
            elif len(rooms) == 1:
                where = f"there is room {rooms[0]}"
            else:
                where = f"there is room {', '.join(rooms[:-1])} and {rooms[-1]}"
            job_name = _pretty_job_name(state.job.file if state.job else "")
            message = f"There is no safe spot {_region_name(value)} with {job_name} on the plate; {where}."
            return input_path, _placement_refusal(message, "PLACEMENT_NO_ROOM_IN_REGION", state=state, bed=bed, verdict=probe), occupied_info
        best = max(in_region, key=lambda s: float(s.get("clearance_mm") or 0.0))
        request = bridge.request_for(adapter, pid, placement=list(best["at_mm"]), part=part, placed_by="human")
    elif kind == "keep":
        if bbox is None:
            return input_path, _placement_refusal(
                f"{holds} Kiln could not read where this file puts the part, so it cannot keep it there; "
                "name a spot as [x, y] in mm or clear the plate and say so.",
                "PLACEMENT_UNPLACEABLE", state=state, bed=bed,
            ), occupied_info
        request = bridge.request_for(adapter, pid, placement="keep", part=part, keep_at=[bbox["x_min"], bbox["y_min"]])
    else:
        request = bridge.request_for(adapter, pid, placement=value, part=part, placed_by="agent")

    verdict, reason = bridge.ask(request)
    if verdict is None:
        return input_path, _placement_refusal(_no_verdict_sentence(state, reason), "PLACEMENT_NO_VERDICT", state=state, bed=bed, miss=reason), occupied_info
    if not verdict.get("ok"):
        spots_clause = _spots_clause(verdict)
        message = (
            f"Kiln won't slice onto this plate there: {_refusal_sentences(verdict)}"
            + (spots_clause or " No spot on the plate is safe beside it; clear the plate and say so.")
        )
        return input_path, _placement_refusal(message, "PLACEMENT_REFUSED", state=state, bed=bed, verdict=verdict), occupied_info

    if kind == "keep":
        placed = input_path
    else:
        rect = verdict.get("footprint_mm")
        target = list(rect[:2]) if isinstance(rect, (list, tuple)) and len(rect) == 4 else verdict.get("at_mm")
        if bbox is None or not (isinstance(target, (list, tuple)) and len(target) == 2):
            return input_path, _placement_refusal(
                f"{holds} Kiln could not move the part to the spot the check approved, so it won't slice onto this plate.",
                "PLACEMENT_UNPLACEABLE", state=state, bed=bed, verdict=verdict,
            ), occupied_info
        try:
            placed, problem = _place_copy(input_path, bbox, [float(target[0]), float(target[1])])
        except Exception as exc:  # noqa: BLE001 -- a copy that failed is a part that stays unplaced
            _logger.warning("Placement copy failed for %s: %s", input_path, exc)
            placed, problem = None, f"{holds} Kiln could not move the part to the approved spot ({_plain_words.said(exc)}), so it won't slice onto this plate."
        if placed is None:
            return input_path, _placement_refusal(problem or "", "PLACEMENT_UNPLACEABLE", state=state, bed=bed, verdict=verdict), occupied_info
        _logger.info("Placed %s beside %s at %s -> %s", os.path.basename(input_path), state.job.file if state.job else "a part", target, placed)

    job_name = _pretty_job_name(state.job.file if state.job else "")
    info: dict[str, Any] = {
        "plate": "occupied",
        "placement": verdict,
        "placed_input_path": placed,
        # The same part, only moved on the plate (print_signoff.note_copy):
        # a yes for the part covers this file, and the plate is checked
        # again at the start.
        "approval_carries": True,
        "approval_note": (
            f"placed beside {job_name}, which is still on the plate; it is the same part, so a yes given "
            "for it carries to this file, and the plate is checked again before it starts"
        ),
        "_verify": {"request": request, "state": state, "bed": bed},
        "_state": state,
        "_machine": _contract_machine_id(adapter),
    }
    return placed, None, info


#: The bed a clear-plate grid is laid out on when the printer's is unknown:
#: the same default the grid itself has always used.
_FILL_DEFAULT_BED_MM = 256.0


def _copy_corners(verdict: Any) -> list[list[float]]:
    """Where the verdict places each copy (its footprint minimum corner),
    in order; ``[]`` when it names none -- no copies block, or the places
    withheld below the plan's tier.  A malformed entry is dropped, never
    guessed at: a copy Kiln cannot place is a copy not printed."""
    block = verdict.get("copies") if isinstance(verdict, dict) else None
    out: list[list[float]] = []
    for entry in (block.get("placed") or []) if isinstance(block, dict) else []:
        at = entry.get("at_mm") if isinstance(entry, dict) else None
        if isinstance(at, (list, tuple)) and len(at) == 2:
            try:
                out.append([float(at[0]), float(at[1])])
            except (TypeError, ValueError):
                continue
    return out


def _copies_fit(verdict: Any) -> int | None:
    """How many copies the verdict counts (``copies.fits``, said on every
    tier); ``None`` when it does not say."""
    block = verdict.get("copies") if isinstance(verdict, dict) else None
    fits = block.get("fits") if isinstance(block, dict) else None
    return fits if isinstance(fits, int) and not isinstance(fits, bool) else None


def _no_room_code(verdict: dict[str, Any]) -> str:
    codes = {str(r.get("code")) for r in (verdict.get("refusals") or []) if isinstance(r, dict)}
    return "PLACEMENT_NO_ROOM" if "PLACEMENT_NO_ROOM" in codes or _copies_fit(verdict) == 0 else "PLACEMENT_REFUSED"


def _fill_plate_placement(
    input_path: str,
    *,
    copies: int,
    spacing_mm: float,
    effective_printer_id: str | None,
    profile_path: str | None,
    adapter: Any | None,
) -> tuple[str, dict | None, dict]:
    """The fill branch of :func:`_apply_plate_placement`: as many copies as
    fit on the plate as it stands, up to *copies*.

    Same return shape; ``info["fill"]`` is ``{"wanted", "placed", "basis"}``
    with *basis* ``"engine"`` (the verdict's own places) or ``"grid"`` (a
    centered grid on a clear bed).  STL only.

    * plate ``occupied``: the engine is asked for the copies beside what is
      there.  No verdict refuses, fail closed; a refusing verdict refuses
      in its own sentences; an ok verdict with places merges a copy at each
      and is checked again on the sliced file, exactly as one placed part
      is; an ok verdict whose places are withheld refuses with the count.
    * plate ``clear`` or ``unknown``: the engine is asked when there is a
      printer, and its places are used when it gives them.  Otherwise --
      places withheld, no answer, no printer -- a clear plate is the free
      floor and never fails closed: a centered grid of as many copies as
      both the bed and any count the verdict gave allow.
    """
    import kiln.server as _srv
    from kiln import _pro_placement_bridge as bridge
    from kiln import plate_state
    from kiln.auto_orient import (
        copies_within_size,
        duplicate_stl_at,
        duplicate_stl_on_plate,
        grid_capacity,
        stl_triangle_count,
    )
    from kiln.printers.bed_fit import printer_bed_volume

    ext = os.path.splitext(input_path)[1].lower()
    if ext != ".stl":
        return input_path, _srv._error_dict(
            f"Kiln can fill a plate with copies of an STL, not {ext or 'this format'}; "
            "convert it first (`import_external_mesh`), or ask for one copy.",
            code="PLACEMENT_UNPLACEABLE",
        ), {"plate": "unknown"}

    # One plate file holds every copy in memory while it is written; a
    # detailed part caps the count before anything is asked or laid out,
    # and the result says so (auto_orient.MAX_MERGED_TRIANGLES).
    wanted = copies
    triangles = stl_triangle_count(input_path)
    limit_note: str | None = None
    if triangles:
        most = copies_within_size(triangles)
        if most < 1:
            return input_path, _srv._error_dict(
                f"This part has {triangles:,} triangles, more than Kiln writes into one plate file; simplify it "
                "first, then ask for copies.",
                code="PLACEMENT_UNPLACEABLE",
            ), {"plate": "unknown"}
        if most < copies:
            copies = most
            limit_note = (
                f"A {triangles:,}-triangle part fits at most {most} to a plate file, so Kiln asked for {most} of "
                f"the {wanted}; simplify the part to fit more."
            )

    def _fill_info(placed: int, basis: str) -> dict[str, Any]:
        info: dict[str, Any] = {"wanted": wanted, "placed": placed, "basis": basis}
        if limit_note:
            info["limited_by"] = limit_note
        return info

    state = plate_state.read(adapter) if adapter is not None else None
    status = state.status if state is not None else "unknown"
    volume = printer_bed_volume(effective_printer_id)
    bed = [float(volume[0]), float(volume[1])] if volume else None
    part, _bbox = _part_envelope(input_path, profile_path)
    pid = (effective_printer_id or plate_state.declared_model_of(adapter) or "") if adapter is not None else ""

    def _merged_at(corners: list[list[float]]) -> str:
        merged = duplicate_stl_at(input_path, corners)
        _logger.info("Filled the plate with %d copies of %s -> %s", len(corners), os.path.basename(input_path), merged)
        return merged

    if state is not None and state.occupied:
        holds = _plate_holds_sentence(state)
        occupied_info: dict[str, Any] = {"plate": "occupied"}
        request = bridge.request_for(adapter, pid, placement="auto", part=part, copies=copies)
        verdict, reason = bridge.ask(request)
        if verdict is None:
            return input_path, _placement_refusal(
                _no_verdict_sentence(state, reason), "PLACEMENT_NO_VERDICT", state=state, bed=bed, miss=reason,
            ), occupied_info
        if not verdict.get("ok"):
            message = f"Kiln won't fill this plate: {_refusal_sentences(verdict)}"
            return input_path, _placement_refusal(
                message, _no_room_code(verdict), state=state, bed=bed, verdict=verdict,
            ), occupied_info
        corners = _copy_corners(verdict)
        if not corners:
            # The count is said on every tier; the places are the plan's
            # tier's, named only where paying would start the print
            # (the same rule as _spots_clause).
            fits = _copies_fit(verdict) or 0
            noun = "copy" if fits == 1 else "copies"
            if _quiet_start_would_stand(verdict):
                from kiln.tiers_and_terms import plan_offer

                offer = plan_offer("pro", "Printing beside what is on the plate")
                tail = (
                    "; printing around what is on the plate is part of Kiln Pro (https://kiln3d.com/pricing). "
                    if offer.sells
                    else f". {offer.words} "
                ) + "Or clear the plate and say so, and Kiln fills the empty plate."
            else:
                tail = ", but Kiln has no way to start a print there; clear the plate and say so."
            return input_path, _placement_refusal(
                f"{holds} {fits} {noun} would fit beside it{tail}",
                "PLACEMENT_COPIES_WITHHELD", state=state, bed=bed, verdict=verdict,
            ), occupied_info
        try:
            placed = _merged_at(corners)
        except Exception as exc:  # noqa: BLE001 -- copies that could not be written stay unplaced
            _logger.warning("Fill copy failed for %s: %s", input_path, exc)
            return input_path, _placement_refusal(
                f"{holds} Kiln could not lay the copies at the spots the check approved ({_plain_words.said(exc)}), "
                "so it won't slice onto this plate.",
                "PLACEMENT_UNPLACEABLE", state=state, bed=bed, verdict=verdict,
            ), occupied_info
        job_name = _pretty_job_name(state.job.file if state.job else "")
        return placed, None, {
            "plate": "occupied",
            "placement": verdict,
            "placed_input_path": placed,
            "approval_carries": False,
            "approval_note": (
                f"{len(corners)} copies placed beside {job_name}, which is still on the plate, so a yes given on "
                "the design mesh does not carry; the stage on this result shows the plate as it will print, "
                "so approve from here"
            ),
            "fill": _fill_info(len(corners), "engine"),
            "_verify": {"request": request, "state": state, "bed": bed},
            "_state": state,
            "_machine": _contract_machine_id(adapter),
        }

    # A clear or unrecorded plate: the engine's places when it gives them,
    # else the free floor -- a centered grid, bounded by any count it gave.
    verdict = None
    if adapter is not None:
        verdict, _reason = bridge.ask(bridge.request_for(adapter, pid, placement="auto", part=part, copies=copies))
    if isinstance(verdict, dict) and not verdict.get("ok"):
        return input_path, _srv._error_dict(
            f"Kiln won't fill this plate: {_refusal_sentences(verdict)}", code=_no_room_code(verdict),
        ), {"plate": status, "placement": verdict}
    corners = _copy_corners(verdict)
    if corners:
        try:
            merged = _merged_at(corners)
        except Exception as exc:  # noqa: BLE001 -- copies that could not be written are not sliced
            _logger.warning("Fill copy failed for %s: %s", input_path, exc)
            return input_path, _srv._error_dict(
                f"Kiln couldn't lay the copies out ({_plain_words.said(exc)}), so nothing was sliced.", code="PLACEMENT_UNPLACEABLE",
            ), {"plate": status}
        from kiln.print_signoff import COPY_REPEATED, note_copy

        # Copies of the part and nothing else on the plate.  Beside a part
        # still on it (above) they are a plate the person has not seen.
        note_copy(input_path, merged, how=COPY_REPEATED, held=len(corners))
        return merged, None, {"plate": status, "fill": _fill_info(len(corners), "engine")}
    bed_w, bed_d = (bed[0], bed[1]) if bed else (_FILL_DEFAULT_BED_MM, _FILL_DEFAULT_BED_MM)
    capacity = grid_capacity(input_path, spacing_mm=spacing_mm, bed_width_mm=bed_w, bed_depth_mm=bed_d)
    fits = _copies_fit(verdict) if isinstance(verdict, dict) else None
    count = min(copies, capacity, fits if fits is not None else copies)
    if count < 1:
        size = part.get("size_mm") if isinstance(part, dict) else None
        what = f"this part ({float(size[0]):g} x {float(size[1]):g} mm)" if size else "this part"
        return input_path, _srv._error_dict(
            f"Not one copy of {what} fits on the {bed_w:g} x {bed_d:g} mm bed with "
            f"{spacing_mm:g} mm between copies.",
            code="PLACEMENT_NO_ROOM",
        ), {"plate": status}
    try:
        placed = input_path if count == 1 else duplicate_stl_on_plate(
            input_path, count, spacing_mm=spacing_mm, bed_width_mm=bed_w, bed_depth_mm=bed_d,
        )
    except ValueError as exc:
        return input_path, _srv._error_dict(
            f"Kiln couldn't lay the copies out ({_plain_words.said(exc)}), so nothing was sliced.", code="PLACEMENT_UNPLACEABLE",
        ), {"plate": status}
    return placed, None, {"plate": status, "fill": _fill_info(count, "grid")}


def _contract_machine_id(adapter: Any) -> str:
    """The identity a quiet-start file is bound to: the same one the
    pre-print gate reads back (:func:`kiln.printers.print_gate.same_bed_machine_id`)."""
    try:
        from kiln.printers.print_gate import same_bed_machine_id

        return same_bed_machine_id(adapter)
    except Exception:  # noqa: BLE001
        return ""


def _quiet_start_plan(info: dict[str, Any]) -> dict[str, Any] | None:
    """The verdict's start plan, bound to this machine, when the verdict
    carries one that is ok and available; else ``None``."""
    verdict = info.get("placement") if isinstance(info, dict) else None
    start = verdict.get("start") if isinstance(verdict, dict) else None
    if not isinstance(start, dict) or not start.get("ok") or not start.get("available"):
        return None
    machine = str(info.get("_machine") or "")
    if not machine or not start.get("plate_fingerprint"):
        return None
    return {**start, "planned_for_machine": machine}


def _lift_floor_of(info: dict[str, Any]) -> float | None:
    """The lift floor the wrap raises every lift to, on every tier."""
    verdict = info.get("placement") if isinstance(info, dict) else None
    start = verdict.get("start") if isinstance(verdict, dict) else None
    floor = start.get("lift_floor_mm") if isinstance(start, dict) else None
    try:
        return float(floor) if floor is not None else None
    except (TypeError, ValueError):
        return None


def _verify_plate_placement(gcode_path: str | None, info: dict | None) -> tuple[dict | None, dict]:
    """Post-slice pass: the file that was just sliced goes back to the engine.

    Called by every slice door right after ``slice_file`` and before any
    wrap or upload.  The pre-slice verdict was about an envelope; this one
    is about the real toolpath -- its skirt, its tower, its color changes.
    A verdict that is not ok, or no verdict at all, refuses the result: the
    door returns the error dict and never hands the file on.  Returns
    ``(error_dict_or_None, info)`` with ``info["placement"]`` replaced by
    the verified verdict.  A clear-plate *info* passes straight through.
    """
    if not isinstance(info, dict) or info.get("plate") != "occupied":
        return None, info
    from kiln import _pro_placement_bridge as bridge

    ctx = info.pop("_verify", None) or {}
    state, bed, request = ctx.get("state"), ctx.get("bed"), ctx.get("request")
    if state is None or not isinstance(request, dict) or not gcode_path:
        from kiln.server import _error_dict

        return _error_dict(
            "Kiln could not check the sliced file against the plate, so it won't hand it on.",
            code="PLACEMENT_UNVERIFIED",
        ), info
    verdict, reason = bridge.ask({**request, "sliced_gcode": {"path": str(gcode_path)}})
    if verdict is None:
        return _placement_refusal(_no_verdict_sentence(state, reason), "PLACEMENT_NO_VERDICT", state=state, bed=bed, miss=reason), info
    if not verdict.get("ok"):
        message = (
            f"Kiln checked the sliced file against the plate and won't hand it on: {_refusal_sentences(verdict)}"
            + (_spots_clause(verdict) or " Clear the plate and say so.")
        )
        return _placement_refusal(message, "PLACEMENT_REFUSED", state=state, bed=bed, verdict=verdict), info
    info["placement"] = verdict
    info["verified_sliced_file"] = True
    return None, info


def _attach_placement(response: dict, info: dict | None) -> None:
    """Stamp a success response with the verdict and the approval note, on an
    occupied plate only.  The bed-fit gate's own ``approval_carries`` inside
    ``bed_fit`` stays as it is for the clear-plate case.  A fill's count
    (``info["fill"]``) rides as ``response["copies"]`` on any plate."""
    if isinstance(info, dict) and isinstance(info.get("fill"), dict):
        response["copies"] = dict(info["fill"])
    if not isinstance(info, dict) or info.get("plate") != "occupied":
        return
    info.pop("_verify", None)
    info.pop("_machine", None)
    state = info.pop("_state", None)
    response["placement"] = info.get("placement")
    response["approval_carries"] = bool(info.get("approval_carries"))
    response["approval_note"] = info.get("approval_note")
    # How this file starts beside the occupant, said on the slice result so
    # an agent knows before it reaches for a start: the quiet way when the
    # verdict's plan is this account's to use, else why not -- the plan's
    # own sentence (the tier, an unverified printer, a lift that does not
    # fit) or the record's, that the file's start sequence crosses the plate.
    verdict = info.get("placement") if isinstance(info.get("placement"), dict) else {}
    start = verdict.get("start") if isinstance(verdict, dict) else None
    if isinstance(start, dict) and start.get("ok") and start.get("available"):
        response["start"] = {
            "allowed": True, "mode": "quiet_start",
            "why": (
                "This file starts the quiet way: no Z home, no probe and no purge line across the plate; the head "
                f"lifts to {float(start['clear_z_mm']):g} mm clear of what is there before it moves, and the printer "
                "is asked whether it is homed and idle at the moment of the start."
            ),
        }
        return
    if isinstance(start, dict) and start.get("refusals"):
        response["start"] = {"allowed": False, "mode": "quiet_start", "why": _refusal_sentences(start)}
        return
    if state is not None:
        # A response that IS the start refusal says why in its own words,
        # once: the block beside it quotes that sentence rather than
        # composing a second one that has to match.
        refused = response.get("error") if response.get("success") is False else None
        own = refused.get("message") if isinstance(refused, dict) else None
        response["start"] = {"allowed": False, "why": own or state.start_refusal_sentence()}


# ---------------------------------------------------------------------------
# Hardware that goes into the part while it prints
# ---------------------------------------------------------------------------

#: The served tool that plans bought hardware (nuts, magnets, bearings,
#: inserts) into a print.  It is reached through the tool registry, whatever
#: that holds under this name: Kiln's discovery stub, which sends the part and
#: the sliced file to Kiln's servers and brings the written file back to this
#: computer, or the tool itself where kiln-pro is installed.
_HARDWARE_PLANNER = "plan_hardware_insertion"

#: What of the planner's answer the person is told.
_HARDWARE_BLOCK_KEYS = ("placements", "sealed_pockets", "safety_floor", "stops", "after_print", "written_note")

#: The last sentence of every refusal below.
_NOTHING_SENT = "Nothing was sent to the printer."


#: Saying one of these as the whole hardware list means "nothing goes in;
#: print every pocket empty" -- the person's word, so Kiln neither plans nor
#: asks.  Said on purpose, never inferred from a blank.
_NO_HARDWARE_WORDS = frozenset({"none", "nothing", "no hardware", "empty", "no"})


def _hardware_phrases(hardware: Any) -> list[str]:
    """The hardware the person named, as trimmed phrases; none when blank or
    when the whole list says nothing goes in (:func:`_declared_no_hardware`)."""
    if isinstance(hardware, str):
        hardware = [hardware]
    if not isinstance(hardware, (list, tuple)):
        return []
    phrases = _raw_phrases(hardware)
    return [] if _declared_no_hardware(phrases) else phrases


def _raw_phrases(hardware: Any) -> list[str]:
    """The trimmed phrases as given, "none" included."""
    if isinstance(hardware, str):
        hardware = [hardware]
    if not isinstance(hardware, (list, tuple)):
        return []
    return [item.strip() for item in hardware if isinstance(item, str) and item.strip()]


def _declared_no_hardware(phrases: list[str]) -> bool:
    """True when the person said, in so many words, that nothing goes in."""
    return bool(phrases) and all(item.lower().rstrip(".") in _NO_HARDWARE_WORDS for item in phrases)


def _sentences(*parts: Any) -> str:
    """*parts* as running prose: each one a full sentence, the empty ones gone."""
    out = []
    for part in parts:
        words = " ".join(str(part or "").split())
        if words:
            out.append(words if words[-1] in ".!?" else words + ".")
    return " ".join(out)


def _because(head: str, why: Any) -> str:
    """*head* with the reason after a colon, when there is one."""
    reason = " ".join(str(why or "").split()).rstrip(".")
    return f"{head}: {reason}" if reason else head


def _hardware_block(answer: dict[str, Any]) -> dict[str, Any]:
    """What the planner said about the hardware, for the person: what goes in,
    where, when, and the safety lines that go with it."""
    return {key: answer[key] for key in _HARDWARE_BLOCK_KEYS if answer.get(key)}


def _hardware_refusal(
    reason: str,
    *,
    code: str,
    answer: Any = None,
    retryable: bool = False,
    miss: Any = None,
) -> dict[str, Any]:
    """The refusal for a print that must not go on without its hardware plan.

    What the planner did answer rides with it: where each part goes and when
    is worth telling the person even when the print does not start, and an
    upgrade block is the planner's own words, handed on unchanged.
    """
    import kiln.server as _srv

    extra: dict[str, Any] = {}
    if isinstance(answer, dict):
        if block := _hardware_block(answer):
            extra["hardware"] = block
        if answer.get("upgrade"):
            extra["upgrade"] = answer["upgrade"]
    if miss is not None:
        from kiln import served_answer

        extra.update(served_answer.fields(miss))
        if miss.cause == "signed_out":
            from kiln.tiers_and_terms import signin_hint_fields

            extra.update(signin_hint_fields())
    return _srv._error_dict(
        _sentences(reason, _NOTHING_SENT), code=code, retryable=retryable, extra=extra,
    )


def _target_model_name(printer_name: str | None) -> str:
    """The model of the machine a call is aimed at, as Kiln knows it, or
    ``""``.  The planner is told a printer by name only when Kiln has one:
    a name it can only guess is never written."""
    import kiln.server as _srv

    try:
        return str(_srv._resolve_target_printer_model(printer_name) or "")
    except Exception:  # noqa: BLE001 -- an unknown printer is a blank, not a failure
        return ""


def _ask_hardware_planner(**kwargs: Any) -> Any:
    """Ask the planner through the tool registry.

    Raises ``LookupError`` on an install whose registry does not hold it.
    """
    import kiln.server as _srv

    tool = _srv.mcp._tool_manager._tools.get(_HARDWARE_PLANNER)
    if tool is None:
        raise LookupError(_HARDWARE_PLANNER)
    return tool.fn(**kwargs)


def _written_for_this_print(written: str, upload_path: str, answer: dict[str, Any]) -> bool:
    """Whether *written* is the planner's file for this print: one Kiln's
    servers handed back with this answer, or one a planner on this computer
    wrote beside the sliced file, under its name, after it was sliced.  Any
    other file on this computer is never copied into the print or removed."""
    try:
        where = Path(written).resolve()
        handed = answer.get("files")
        if isinstance(handed, list) and any(
            isinstance(item, dict)
            and item.get("on_this_computer") is True
            and isinstance(item.get("path"), str)
            and Path(item["path"]).resolve() == where
            for item in handed
        ):
            return True
        sliced = Path(upload_path).resolve()
        return (
            where.parent == sliced.parent
            and where != sliced
            and where.name.startswith(sliced.stem)
            and where.stat().st_mtime >= sliced.stat().st_mtime
        )
    except (OSError, ValueError):
        return False


def _swap_in_written_file(written: str, upload_path: str) -> None:
    """Put the bytes of *written* at *upload_path*, in one step.

    The name stays: the print ledgers, the monitor and the stop alerts all find
    a print by the name of the file the printer was sent.  The new bytes are
    staged beside the old file and moved over it, so a failure at any point
    leaves the old file whole and nothing behind.  Once it is in place the
    written copy goes: it was only ever on its way here, and a sliced file can
    run to tens of megabytes, every print.  Raises ``OSError``.
    """
    if os.path.exists(upload_path) and os.path.samefile(written, upload_path):
        return
    staged_fd, staged = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(upload_path)), prefix=".kiln-hardware-")
    os.close(staged_fd)
    try:
        shutil.copyfile(written, staged)
        with contextlib.suppress(OSError):
            shutil.copymode(upload_path, staged)
        from kiln.print_lineage import changed_here

        with changed_here(upload_path):
            os.replace(staged, upload_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(staged)
        raise
    with contextlib.suppress(OSError):
        os.unlink(written)


def _plan_hardware_into_print(
    phrases: list[str],
    *,
    model_path: str,
    upload_path: str,
    printer: str,
    material: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Plan *phrases* into the file that is about to be uploaded.

    ``(block, None)`` says go on and print *upload_path*: its bytes are the
    planner's written file when it wrote one, else the file as it was sliced
    (every part goes in after the print), and *block* is what the person is
    told.  ``(None, refusal)`` says print nothing.

    A part that needs a pause is never printed from a file without one: the
    cavity would be covered over with nothing in it.  So everything short of a
    plan that covers the whole part is a refusal: no answer, a file the
    planner could not read or that is not this part's, a seat it could not
    place a pause for, hardware it found no seat for, and a pause it did not
    write or that never reached this computer.
    """
    from kiln import served_answer

    try:
        answer = _ask_hardware_planner(
            model_path=model_path, hardware=phrases, gcode_path=upload_path,
            printer=printer, material=material, write_pauses=True,
        )
    except LookupError:
        return None, _hardware_refusal(
            "Kiln's hardware planner is not on this install, so Kiln cannot tell whether this part needs a "
            "pause. Update Kiln and try again.",
            code="HARDWARE_PLAN_UNAVAILABLE",
        )
    except Exception:  # noqa: BLE001 -- any failure to plan is a refusal, never a print without the plan
        _logger.exception("The hardware planner failed")
        return None, _hardware_refusal(
            "Kiln could not plan the hardware for this print, so it did not start it.",
            code="HARDWARE_PLAN_UNAVAILABLE",
        )

    miss = served_answer.classify_answer(answer)
    if miss is not None:
        reason = served_answer.sentence(
            miss,
            feature="hardware planner",
            on_the_line="Putting hardware into this print needs a plan for where the pause goes",
            cannot="plan the hardware",
            wont="did not start the print",
        )
        return None, _hardware_refusal(
            reason, code="HARDWARE_PLAN_UNAVAILABLE", answer=answer, miss=miss,
            retryable=miss.no_answer,
        )

    def refuse(reason: str, code: str = "HARDWARE_NOT_PLANNED", **more: Any) -> tuple[None, dict[str, Any]]:
        return None, _hardware_refusal(reason, code=code, answer=answer, **more)

    facts = answer.get("file") if isinstance(answer.get("file"), dict) else {}
    if facts.get("readable") is False:
        return refuse(_sentences(_because("Kiln could not read the sliced file to place the pause for the hardware", facts.get("why"))))
    if facts.get("matches_model") is False:
        return refuse(_sentences(_because("The sliced file is not the part the hardware was planned for", facts.get("why"))))
    if facts.get("warning"):
        return refuse(_sentences("The pause for the hardware cannot go in this file", facts["warning"]))
    if problems := answer.get("problems"):
        return refuse(_sentences(
            "Kiln could not place a pause for every piece of hardware, so a cavity would print over with nothing in it",
            *problems,
        ))
    if unplaced := answer.get("unplaced"):
        return refuse(_sentences("Kiln could not find a place in this part for all of the hardware", *unplaced))
    placements = [p for p in (answer.get("placements") or []) if isinstance(p, dict)]
    # A free answer carries no placements: it says which pockets the print
    # will seal and hands over its own upgrade block.  A sealed pocket with
    # no written pause is refused below like any other; a part with none
    # prints, with the planner's own sentence for what the paid half adds.
    sealed = [s for s in (answer.get("sealed_pockets") or []) if isinstance(s, dict)]
    rope = answer.get("upgrade") if isinstance(answer.get("upgrade"), dict) else None
    if not placements and not sealed and rope is None:
        return refuse(_sentences(
            "Kiln found nothing in this part to plan the hardware into", answer.get("note"), answer.get("next"),
        ))

    block = _hardware_block(answer)
    if rope and not placements and not sealed:
        block["note"] = _sentences(
            "Nothing in this part needs a pause", rope.get("message") or rope.get("headline"),
        )
    written = answer.get("written_file")
    if written:
        if not (isinstance(written, str) and os.path.isfile(written)):
            return refuse(
                "Kiln wrote the file with the pause in it, but it did not reach this computer. Try again.",
                "HARDWARE_PAUSE_NOT_WRITTEN", retryable=True,
            )
        if not _written_for_this_print(written, upload_path, answer):
            return refuse(
                "The file named to print with the pause in it is not one Kiln wrote for this print, "
                "so nothing was changed or sent to the printer.",
                "HARDWARE_PAUSE_NOT_WRITTEN",
            )
        if written.lower().endswith(".3mf") != upload_path.lower().endswith(".3mf"):
            return refuse(
                "The file Kiln wrote is not the kind of file this printer takes.", "HARDWARE_PAUSE_NOT_WRITTEN",
            )
        try:
            _swap_in_written_file(written, upload_path)
        except OSError:
            _logger.warning("Could not put the written hardware file in place", exc_info=True)
            return refuse(
                "Kiln could not put the file with the pause in it in place.", "HARDWARE_PAUSE_NOT_WRITTEN",
            )
        return block, None

    stops = [s for s in (answer.get("stops") or []) if isinstance(s, dict)]
    if stops and all(s.get("already_in_file") for s in stops):
        # The sliced file already pauses before every layer a part needs: the
        # planner checked each one against this printer and wrote nothing, so
        # the file prints as it is.
        return block, None

    if sealed or any(p.get("when") == "pause" for p in placements):
        if any(isinstance(f, dict) and f.get("on_this_computer") is False for f in answer.get("files") or []):
            return refuse(
                "Kiln wrote the file with the pause in it, but it did not reach this computer. Try again.",
                "HARDWARE_PAUSE_NOT_WRITTEN", retryable=True,
            )
        printer_note = answer.get("printer")
        return refuse(
            _sentences(
                "This part needs a pause so its hardware can go in before the print covers it, and Kiln could "
                "not write one",
                answer.get("written_note"),
                printer_note.get("why") if isinstance(printer_note, dict) else None,
            ),
            "HARDWARE_PAUSE_NOT_WRITTEN",
        )
    return block, None


def _part_has_pockets(model_path: str) -> bool | None:
    """Whether the part has a hole or cavity bought hardware could sit in,
    read on this computer, so the planner is asked only for a part that
    could need it.  ``None`` when the model could not be read."""
    try:
        from kiln.generation.validation import detect_holes

        return bool(detect_holes(model_path))
    except Exception:  # noqa: BLE001 -- an unreadable model is "could not look", never "no pockets"
        _logger.debug("hardware: could not look for pockets in %s", model_path, exc_info=True)
        return None


def _needs_pause(proposal: dict[str, Any], seats: dict[str, dict[str, Any]]) -> bool:
    """Whether a proposed part would be sealed inside the print: the planner
    says so (``needs_pause``); an older planner is read from its seats -- a
    cavity closed on both sides, or one whose way out is narrower than it."""
    if "needs_pause" in proposal:
        return bool(proposal["needs_pause"])
    if proposal.get("kind") == "heat_set_insert":
        return False
    for seat_id in proposal.get("seats") or ():
        seat = seats.get(seat_id) or {}
        opening = seat.get("narrowest_opening_mm")
        if seat.get("enclosed") or (isinstance(opening, (int, float)) and opening < float(seat.get("size_mm") or 0)):
            return True
    return False


def _propose_unnamed_hardware(
    *,
    model_path: str,
    printer: str,
    material: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """A part with pockets and no hardware named: ask the planner what each
    pocket looks cut for, before anything is sent to the printer.

    ``(block, None)`` says print; *block* (or ``None``) is what the person is
    told.  ``(None, refusal)`` says print nothing: a pocket that would be
    sealed inside the print looks cut for something, and nobody has said
    whether it goes in.  The refusal carries the planner's own questions and
    the list to hand back once answered; saying ``hardware=["none"]`` prints
    every pocket empty on the person's word.

    This is a question, not a verdict, so every way the planner cannot answer
    -- not on this install, signed out, offline, the servers said no -- lets
    the print go on and says so in the block.  The planner reads the model
    only; the sliced file is not sent for a question about pockets.
    """
    from kiln import served_answer

    has_pockets = _part_has_pockets(model_path)
    if has_pockets is False:
        return None, None
    try:
        answer = _ask_hardware_planner(model_path=model_path, printer=printer, material=material)
    except LookupError:
        return {"unchecked": "Kiln's hardware planner is not on this install, so this part's pockets were not read."}, None
    except Exception:  # noqa: BLE001 -- a question that cannot be asked never stops a print
        _logger.debug("The hardware planner failed on the unnamed-hardware check", exc_info=True)
        return {"unchecked": "Kiln could not read this part's pockets, so nothing was proposed for them."}, None

    miss = served_answer.classify_answer(answer)
    if miss is not None:
        return {"unchecked": served_answer.sentence(
            miss, feature="hardware planner",
            on_the_line="Reading this part's pockets for hardware nobody named",
            cannot="read the pockets", wont="printed the part as sliced",
        )}, None
    proposals = [p for p in (answer.get("proposed_hardware") or []) if isinstance(p, dict)]
    if not proposals:
        return None, None
    seats = {s.get("id"): s for s in (answer.get("seats") or []) if isinstance(s, dict)}
    sealed = [p for p in proposals if _needs_pause(p, seats)]
    asks = [str(p.get("ask") or p.get("item")) for p in proposals]
    block: dict[str, Any] = {"proposed": asks, "to_confirm": list(answer.get("hardware_to_confirm") or [])}
    if not sealed:
        block["note"] = ("These pockets open on a face, so whatever goes in them goes in after the print; "
                         "name them to have Kiln plan it.")
        return block, None
    import kiln.server as _srv

    extra: dict[str, Any] = {"hardware": block}
    if answer.get("upgrade"):
        extra["upgrade"] = answer["upgrade"]
    sealed_asks = [str(p.get("ask") or p.get("item")) for p in sealed]
    return None, _srv._error_dict(
        _sentences(
            "This part has a pocket that will be sealed inside the print, and nothing was named for it",
            *sealed_asks,
            'Ask the person, then call slice_and_print again with hardware set to what they said (the planner\'s '
            'hardware_to_confirm, edited), or hardware=["none"] to print every pocket empty',
            _NOTHING_SENT,
        ),
        code="HARDWARE_UNNAMED",
        extra=extra,
    )


def _check_declared_none(
    *,
    model_path: str,
    upload_path: str,
    printer: str,
    material: str,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The person said nothing goes in.  Their word is taken -- unless their
    own file says otherwise: a pause already in it, over a pocket the print
    will seal, is a pause for something, and printing that blind is how a
    cavity closes over a nut nobody planned.  Then the start is refused with
    the contradiction, never with a guess at what the pause is for.

    A planner that cannot answer takes the person at their word and says so.
    """
    from kiln import served_answer

    block: dict[str, Any] = {"declared": "none", "note": "Printed with every pocket empty, as you said."}
    if _part_has_pockets(model_path) is False:
        return block, None
    try:
        answer = _ask_hardware_planner(model_path=model_path, gcode_path=upload_path, printer=printer, material=material)
    except LookupError:
        return block, None
    except Exception:  # noqa: BLE001 -- their word stands when Kiln cannot read the file
        _logger.debug("The hardware planner failed on the declared-none check", exc_info=True)
        return block, None
    if served_answer.classify_answer(answer) is not None:
        return block, None
    sealed = [s for s in (answer.get("sealed_pockets") or []) if isinstance(s, dict)]
    # A filament change (a color change, in the planner's words) is a pause
    # with its own purpose; it contradicts nothing about hardware.
    pauses = [s for s in (answer.get("stops_in_file") or [])
              if isinstance(s, dict) and s.get("purpose") != "filament_change"]
    if not sealed or not pauses:
        return block, None
    import kiln.server as _srv

    layers = ", ".join(
        f"before layer {p['before_layer']}" if p.get("before_layer") is not None else f"with {p.get('word', 'a pause')}"
        for p in pauses
    )
    pockets = "; ".join(str(s.get("where") or s.get("seat")) for s in sealed)
    return block, _srv._error_dict(
        _sentences(
            f"You said nothing goes in, but the sliced file already pauses {layers}, and this part has a pocket "
            f"that will be sealed inside the print ({pockets})",
            "Name what goes in and Kiln plans the pause for it, or remove the pause from the file and say none again",
            _NOTHING_SENT,
        ),
        code="HARDWARE_NONE_BUT_PAUSED",
        extra={"hardware": {"declared": "none", "pauses_in_file": pauses, "sealed_pockets": sealed}},
    )


def several_plates_refusal(path: str) -> dict | None:
    """The refusal a door that names no plate gives a several-plate project
    (:mod:`kiln.project_plates`), or ``None`` for any other file.

    A print door prints the file the person previewed, so it takes no
    ``plate_number``: it answers with this before anything else, and the
    answer says how to get one plate as a file of its own.
    """
    import os

    import kiln.server as _srv
    from kiln.project_plates import PLATE_NOT_CHOSEN, not_chosen, read_plates

    plates = read_plates(path)
    if len(plates) <= 1:
        return None
    return _srv._error_dict(
        not_chosen(os.path.basename(path), plates), code=PLATE_NOT_CHOSEN,
        extra={"plates": [plate.to_dict() for plate in plates]},
    )


def plate_choice_refusal(exc: Any) -> dict:
    """A slicing door's reply to :class:`kiln.slicer.ProjectPlateError`: the
    sentence as written, its code, and the project's plates to choose from.

    Every door that takes ``plate_number`` answers with this, ahead of its
    own handling of a slicer error, so the code and the list reach the
    caller the same way from each.
    """
    import kiln.server as _srv

    return _srv._error_dict(str(exc), code=exc.code, extra={"plates": list(exc.plates)})


def _placed_slice(
    input_path: str,
    *,
    effective_printer_id: str | None,
    printer_name: str | None,
    placement: Any,
    profile_path: str | None = None,
    adapter: Any | None = None,
    auto_center: bool | None = None,
    material_id: str | None = None,
    slicer: Any | None = None,
    plate_gate: bool = True,
    copies: int | None = None,
    spacing_mm: float = 10.0,
    plate_number: int | None = None,
    finish: bool = True,
    trays: list[int] | None = None,
    starts_nothing: bool = False,
    **slice_kwargs: Any,
) -> tuple[Any | None, dict | None, dict[str, Any]]:
    """The slice every door shares: plate gate, bed-fit gate, slicer, second verdict.

    Every door states *starts_nothing*: true for a door that makes a file
    and stops, false for one whose call can go on to start a print.  True,
    a slice that names no spot is not refused on the plate record
    (:func:`_apply_plate_placement`): the part is sliced for an empty bed,
    and the result's ``plate_note`` says what the record holds, or why no
    plate was read.  A record that holds a part is also said on the
    result's message, right after the slicer's own sentence, and rides as
    ``plate_record``.  ``tests/test_slice_notes_the_plate.py`` pins which
    door passes which.

    *plate_number* names one plate of a project that holds several
    (:mod:`kiln.project_plates`): that plate is taken out first, so every
    gate here judges the plate that will print.  A several-plate project
    with none named raises :class:`kiln.slicer.ProjectPlateError`, which a
    door words like any other slicing failure, with its own code.

    A glTF is turned into the file the slicer is handed for it before
    anything else here reads it (:func:`kiln.slicer.take_colored_model`), so
    a colored one is placed, checked and sliced in its colors.

    *plate_gate* ``False`` skips the plate gate and its second verdict, and
    is for a door whose output is never printed -- an estimate.  The plate
    gate exists because a file sliced onto an occupied plate would be
    started onto it; a number about how long a part takes is started onto
    nothing.  The bed-fit gate is untouched by it: *auto_center* decides that
    gate exactly as before, and a part that does not fit the bed has no
    honest estimate on any plate.

    Returns ``(result, error_dict_or_None, info)``.  *auto_center* ``None``
    means the door never had a bed-fit gate and keeps not having one; a
    bool runs :func:`_apply_bed_fit_gate` with it, which never re-centers a
    part placed beside an occupant.  *slicer* is ``kiln.slicer.slice_file``
    unless a door slices another way (the CLI's multi-color copies); it is
    called as ``slicer(path, profile=profile_path, **slice_kwargs)`` and
    must return a ``SliceResult``.  ``info`` carries ``placement`` (the
    plate gate's info, for :func:`_attach_placement`), ``bed_fit`` (the bed
    gate's block, or ``None``), ``effective_input`` (the file that was
    sliced), and -- on an occupied plate -- ``quiet_start`` (the start plan
    the wrap writes into the file, or ``None``) and ``lift_floor_mm`` (the
    height every lift in the file rises to).  Raises whatever the slicer
    raises; each door words that.

    *copies* and *spacing_mm* go to the plate gate, never the slicer: with
    two or more copies it fills the plate (:func:`_fill_plate_placement`).

    On a printer whose spools each feed one nozzle, a slice that will be
    printed is made for the nozzles the spools it prints from feed: the slots
    *trays* names, else the ones the print is sent from
    (:func:`_nozzles_of_the_spools`).

    A G-code a printer will run leaves with the preview and the weight its
    screen and file list read (:func:`_finish_for_the_printer`); *finish*
    ``False`` leaves it as the slicer wrote it, for an estimate's slice.

    Whenever the target printer's bed is known, a sliced file whose skirt
    or brim prints past its edge is settled here, before the second
    verdict: the skirt is dropped and the part sliced once more, or the
    slice is refused (:func:`_keep_the_print_on_the_bed`).  That is
    independent of *auto_center*: the bed-fit gate measures the part, and
    this measures what the slicer drew around it.  A slicer that refuses
    the file itself for landing off its bed gets the same answer, bed known
    or not (:func:`_answer_a_refusal_at_the_edge`).
    """
    from kiln.slicer import say_colored_model, say_project_plate, take_colored_model, take_project_plate

    colored = take_colored_model(input_path, profile_path, printer_id=effective_printer_id)
    if colored is not None:
        input_path = colored.path
    if slice_kwargs.get("speed_by_height") is not None:
        from kiln._pro_speed_plan_bridge import with_context

        # Speeds Kiln is asked to choose are chosen for this printer and material.
        slice_kwargs["speed_by_height"] = with_context(
            slice_kwargs["speed_by_height"], printer=effective_printer_id, material=material_id,
        )
    taken = take_project_plate(input_path, plate_number, profile_path)
    if taken is not None:
        input_path = taken.path
    nozzle_said = ""
    if finish and slicer is None and not slice_kwargs.get("filament_map"):
        nozzles, nozzle_said, unready = _nozzles_of_the_spools(
            input_path, profile_path, adapter=adapter, printer_name=printer_name, trays=trays,
            material=material_id or slice_kwargs.get("material"), slicer_path=slice_kwargs.get("slicer_path"),
        )
        if unready is not None:
            return None, unready, {"placement": {"plate": "not_checked"}, "bed_fit": None, "effective_input": input_path}
        if nozzles:
            slice_kwargs["filament_map"] = nozzles
    if plate_gate:
        placed, err, place_info = _apply_plate_placement(
            input_path, effective_printer_id=effective_printer_id, printer_name=printer_name,
            placement=placement, profile_path=profile_path, adapter=adapter,
            copies=copies, spacing_mm=spacing_mm, starts_nothing=starts_nothing,
        )
    else:
        placed, err, place_info = input_path, None, {"plate": "not_checked"}
    info: dict[str, Any] = {"placement": place_info, "bed_fit": None, "effective_input": input_path}
    if err is not None:
        return None, err, info
    effective_input = placed
    if auto_center is not None:
        # The material the slice is for is the one the hotend must melt,
        # whichever door named it: the caller's word, else the printer's
        # spool.  Every door passes it, or a door slices a material its
        # printer cannot melt and says nothing.
        material_id = material_id or slice_kwargs.get("material") or slice_kwargs.get("loaded_material")
        # A plate for more than one nozzle is held to the bed they print on.
        from kiln.printers.bed_fit import two_nozzle_bed
        from kiln.slicer import nozzle_bed_for_slice

        wider = (
            two_nozzle_bed(effective_printer_id)
            if nozzle_bed_for_slice(placed, profile_path, slice_kwargs.get("filament_map")) else None
        )
        effective_input, gate_err, bed_fit = _apply_bed_fit_gate(
            placed, effective_printer_id, auto_center and place_info.get("plate") != "occupied",
            material_id=material_id, bed=wider,
        )
        info["bed_fit"] = bed_fit
        if gate_err is not None:
            return None, _gate_error_response(gate_err), info
    info["effective_input"] = effective_input
    # A placed or centered copy is designed in the same layers as the part.
    if effective_input != input_path:
        from kiln.slicer_layer import carry as _carry_layer

        _carry_layer(input_path, effective_input)
    from kiln.slicer import REFUSED_OFF_THE_BED, SlicerRefusal, slice_file

    # A skirt past the bed's edge is sliced away by the same slicer, before
    # the second verdict, so the verdict is about the file handed on --
    # whether Kiln measured it in the file or the slicer refused the file
    # for it.
    run_again = slicer or slice_file
    if slicer is None and str(effective_input).lower().endswith(".3mf"):
        # A filament the file gives no color takes the color loaded in the
        # printer's slot of the same number, when the printer reports it;
        # the printer is asked only when a slot needs it.
        slice_kwargs.setdefault("loaded_colors", _loaded_colors_reader(adapter, printer_name))
        # A printer read as feeding one filament is not sliced a file that
        # changes filament; asked only for a file of several filaments.
        slice_kwargs.setdefault("one_feed", _one_feed_reader(adapter, printer_name, effective_printer_id))

    def _reslice(profile: str | None) -> Any:
        return run_again(effective_input, profile=profile, **slice_kwargs)

    refused_at_the_edge = None
    try:
        if slicer is None:
            result = slice_file(effective_input, profile=profile_path, **slice_kwargs)
        else:
            result = slicer(effective_input, profile=profile_path, **slice_kwargs)
    except SlicerRefusal as refusal:
        if refusal.kind != REFUSED_OFF_THE_BED:
            raise
        refused_at_the_edge = refusal
    if refused_at_the_edge is not None:
        result, edge_err, edge_note = _answer_a_refusal_at_the_edge(
            refused_at_the_edge, printer_id=effective_printer_id, profile_path=profile_path, reslice=_reslice,
        )
    else:
        result, edge_err, edge_note = _keep_the_print_on_the_bed(
            result, printer_id=effective_printer_id, profile_path=profile_path, reslice=_reslice,
        )
    if edge_err is not None:
        return None, edge_err, info
    if place_info.get("note"):
        # A slice that starts nothing, made without judging the plate: on
        # the result, for every door that carries it, and what a record
        # holds on the slice's own message, which every door shows.
        result.plate_note = place_info["note"]
        result.plate_record = place_info.get("record")
        result.plate_next = place_info.get("next")
        if place_info.get("gate") == "noted":
            result.message = f"{result.message.rstrip('.')}. {result.plate_note}" if result.message else result.plate_note
    say_project_plate(result, taken)
    say_colored_model(result, colored)
    if nozzle_said:
        result.message = f"{result.message.rstrip('.')}. {nozzle_said}" if result.message else nozzle_said
    bed_fit = info.get("bed_fit")
    if isinstance(bed_fit, dict) and bed_fit.get("error_code") == "VOLUME_UNKNOWN" and bed_fit.get("error_message"):
        # On the slice's own message, which every door shows (the CLI and
        # the pipelines carry no block): an unchecked part is never silent.
        result.message = f"{result.message.rstrip('.')}. {bed_fit['error_message']}" if result.message else bed_fit["error_message"]
    verify_err, place_info = _verify_plate_placement(result.output_path, place_info)
    info["placement"] = place_info
    if verify_err is not None:
        return None, verify_err, info
    _report_the_sliced_footprint(info, result.output_path)
    if edge_note:
        # In the bed-fit block where a door carries one, and on the slice's
        # own message, which every door shows -- the CLI and the pipelines
        # carry no block.
        if isinstance(info.get("bed_fit"), dict):
            info["bed_fit"]["skirt_dropped"] = edge_note
        result.message = f"{result.message.rstrip('.')}. {edge_note}" if result.message else edge_note
    _caution_a_part_at_the_edge(result, info, effective_printer_id, skirt_dropped=bool(edge_note))
    # The quiet start's plan and the lift floor, for whichever door wraps
    # the file next: the plan when the verdict carries one this account may
    # use, the floor whenever there is one (it is a safety number, and the
    # wrap honors it on every tier).
    info["quiet_start"] = _quiet_start_plan(place_info)
    info["lift_floor_mm"] = _lift_floor_of(place_info)
    if plate_gate and finish:
        _finish_for_the_printer(result, effective_printer_id, adapter, effective_input)
    return result, None, info


def _nozzles_of_the_spools(
    input_path: str, profile_path: str | None, *, adapter: Any | None, printer_name: str | None, trays: list[int] | None,
    material: str | None, slicer_path: str | None,
) -> tuple[list[int] | None, str, dict | None]:
    """``(filament_map, said, error)`` for a slice of *input_path* that will
    be printed: the nozzle each filament's spool feeds
    (:func:`kiln.spool_sides.nozzles_to_slice_for`), a sentence when that is
    the right one, and the refusal when it can't be sliced for here.  The
    spools are *trays* (none of them for a print fed from outside the units),
    else the one the person said yes to, else the ones the print would be
    sent from.  ``(None, "", None)`` on any other printer and for spools that
    can't be told.  Never raises."""
    import kiln.server as _srv
    from kiln import spool_sides
    from kiln.print_consent import current_consent
    from kiln.print_plate import filaments_that_print
    from kiln.slicer_profiles import nozzles_of

    try:
        record = nozzles_of(profile_path, with_map=True)
        if record is None or trays == []:
            return None, "", None
        adapter = adapter if adapter is not None else _srv._resolve_adapter(printer_name)
        if not spool_sides.is_for(profile_path, adapter):
            return None, "", None
        reading = adapter.get_ams_status() if hasattr(adapter, "get_ams_status") else None
        if not reading or not spool_sides.feeds_one_nozzle(reading):
            return None, "", None
        if not trays:
            wants = filaments_that_print(input_path)
            if len(wants.filaments) >= 2 and not spool_sides.spools_for(
                input_path, None, reading, sliced=False, wants=wants.filaments, at=wants.at, either=True,
            ).nozzles:
                return None, "", None  # Either nozzle prints them, or one isn't loaded: the slice settles it.
            decision = _srv._resolve_use_ams("auto", None, adapter, material=material, file_path=input_path, sliced=False)
            trays = decision.get("ams_mapping")
            told = getattr(current_consent(), "spool", None) or {}
            if len(trays or []) < 2 and isinstance(told.get("tray"), int):
                trays = [told["tray"]]
        nozzles, unready = spool_sides.nozzles_to_slice_for(trays, reading, record, slicer_path=slicer_path)
        if unready is not None:
            return None, "", _srv._error_dict(unready.message, code=unready.code)
        other_size = _another_size_fitted(adapter, profile_path, nozzles)
        if other_size:
            return None, "", _srv._error_dict(other_size, code="NOZZLE_SIZE_NOT_ON_RECORD")
        return nozzles, spool_sides.nozzle_said(trays, nozzles, reading), None
    except Exception:  # noqa: BLE001 -- the start judges the sliced file's nozzle against its spool
        _logger.debug("the nozzle the loaded spools feed was not read", exc_info=True)
        return None, "", None


def _another_size_fitted(adapter: Any, profile_path: str | None, nozzles: list[int] | None) -> str:
    """Why a model is not sliced for the one nozzle *nozzles* puts it on: the
    printer reports another size fitted there than the profile is for.  Empty
    when they agree or either is not known."""
    from kiln.slicer_profiles import nozzle_fit_of

    if not nozzles or len(set(nozzles)) != 1:
        return ""
    from kiln.nozzle_size_check import _own_setting

    fitted = (getattr(_own_setting(adapter)[0], "by_side", None) or {}).get(nozzles[0]) or ()
    fit = nozzle_fit_of(profile_path) or {}
    own = next((p for p in fit.get("positions") or () if p.get("id") == nozzles[0] and p.get("fitted") is True), {})
    sliced_for = own.get("diameter_mm") or fit.get("diameter_mm")
    if len(fitted) != 1 or not isinstance(sliced_for, (int, float)) or abs(fitted[0] - sliced_for) < 0.01:
        return ""
    side = "right" if nozzles[0] == 2 else "left"
    return (
        f"The printer reports a {fitted[0]:g} mm nozzle on its {side} side, and Kiln has this printer down for "
        f"{sliced_for:g} mm, so nothing was sliced. Tell Kiln the size of each nozzle fitted, then slice again."
    )


def _caution_a_part_at_the_edge(
    result: Any, info: dict[str, Any], printer_id: str | None, *, skirt_dropped: bool,
) -> None:
    """Say that the part prints at the edge of the bed
    (:func:`kiln.printers.bed_fit.at_the_edge_sentence`), on the slice's own
    message, which every door shows, and in the bed-fit block where a door
    carries one.  Never raises."""
    try:
        from kiln.printers.bed_fit import at_the_edge_sentence, sliced_file_bed

        bed = sliced_file_bed(result.output_path, printer_id) if printer_id else None
        said = at_the_edge_sentence(result.output_path, bed.volume, skirt_dropped=skirt_dropped) if bed else None
    except Exception:  # noqa: BLE001 -- a report never fails the slice
        _logger.debug("the part's distance from the bed's edge was not read", exc_info=True)
        return
    if not said:
        return
    if isinstance(info.get("bed_fit"), dict):
        info["bed_fit"]["at_the_edge"] = said
    result.message = f"{result.message.rstrip('.')}. {said}" if result.message else said


def _finish_for_the_printer(
    result: Any, printer_id: str | None, adapter: Any | None, model_path: str | None,
) -> None:
    """Give a sliced G-code the preview and the weight its printer's screen
    and file list read (:mod:`kiln.printers.gcode_complete`), in place,
    before any door hands it on.  Left as the slicer wrote it: a file Kiln
    wraps for its printer (a Bambu's), a file for a printer this step does
    not know, a slice for more than one nozzle, and anything that is not raw
    G-code.  Never fails the slice: when no preview can be made, the file
    goes on without one and the upload door says so."""
    path = str(getattr(result, "output_path", "") or "")
    if not path.lower().endswith((".gcode", ".gco", ".g")) or isinstance(getattr(result, "filament_map", None), dict):
        return
    from kiln.printers.upload_prep import adapter_wraps_gcode

    if adapter is None and not printer_id:
        return
    if str(printer_id or "").lower().startswith("bambu") or (adapter is not None and adapter_wraps_gcode(adapter)):
        return
    try:
        from kiln.print_lineage import changed_here
        from kiln.printers.gcode_complete import complete_gcode_for_printer, family_for_adapter

        with changed_here(path):
            complete_gcode_for_printer(
                path,
                family_for_adapter(adapter) if adapter is not None else None,
                printer_model=printer_id,
                model_path=model_path,
            )
    except Exception:  # noqa: BLE001 -- the upload door still refuses an incomplete file
        _logger.warning("G-code completion failed for %s", path, exc_info=True)


def _report_the_sliced_footprint(info: dict[str, Any], gcode_path: str | None) -> None:
    """Make the bed-fit block describe the file that will print.

    The gate measured the MESH before the slicer ran.  What prints is the
    G-code, and a slicer is free to move what it was handed — an arrange
    can turn a plate a quarter turn, and a result that reports the mesh's
    placement under ``bed_fit`` beside the G-code's under
    ``safety_verification`` carries two footprints for one file.
    One footprint leaves here, the G-code's — every print move, skirt and
    tower included, measured the same way the post-wrap safety check
    measures it.  The part's own toolpaths are compared with the mesh the
    gate measured, and when the slicer moved or turned it the block says
    so (``slicer_moved_the_part``) and keeps the mesh's number under
    ``input_bbox``, because that disagreement is itself the finding.  A
    footprint the G-code cannot give (no file, no print moves) leaves the
    block as the gate wrote it.  Never raises.
    """
    try:
        fit = info.get("bed_fit")
        if not isinstance(fit, dict) or not gcode_path:
            return
        from kiln.printers.bed_fit import compute_gcode_bbox

        printed = compute_gcode_bbox(gcode_path)
        if not printed:
            return
        measured = fit.get("bbox")
        fit["bbox"] = {
            k: printed[k]
            for k in ("x_min", "x_max", "y_min", "y_max", "z_min", "z_max", "truncated")
            if k in printed
        }
        fit["bbox_source"] = "gcode"
        _note_a_print_past_the_bed(fit, gcode_path)
        if not isinstance(measured, dict):
            return
        from kiln.slicer_geometry import parse_slicer_features

        parsed = parse_slicer_features(gcode_path)
        part = parsed.model_footprint
        if part is None or not parsed.labelled:
            return  # unlabelled: the part cannot be told from its skirt or tower
        px0, py0, px1, py1 = part
        # Half a line width of shrink is the toolpath centerline, not a move.
        moved = any(
            abs(float(measured.get(k, 0.0)) - v) > 1.5
            for k, v in (("x_min", px0), ("y_min", py0), ("x_max", px1), ("y_max", py1))
        )
        if moved:
            fit["input_bbox"] = measured
            fit["slicer_moved_the_part"] = True
            fit["part_footprint"] = {"x_min": px0, "y_min": py0, "x_max": px1, "y_max": py1}
    except Exception:  # noqa: BLE001 — a report never fails the slice
        _logger.debug("sliced footprint not reported", exc_info=True)


def _note_a_print_past_the_bed(fit: dict[str, Any], gcode_path: str) -> None:
    """Say so when the sliced file's own print moves leave the bed.

    The check before a print refuses such a file (the same
    :func:`~kiln.printers.bed_fit.check_bed_fit` verdict, read here rather
    than re-derived); saying it at the slice means the refusal is not the
    first a person hears of it.  The remedy follows the
    cause (:func:`~kiln.printers.bed_fit.past_the_bed_sentence`): through the
    shared step, a skirt or brim past the edge is already settled
    (:func:`_keep_the_print_on_the_bed`), so what is left to say here is a
    part that itself prints past the edge, or a file that labels no
    features and so cannot tell the part from what surrounds it.
    """
    from kiln.printers.bed_fit import past_the_bed_sentence, print_past_the_bed

    edge = print_past_the_bed(gcode_path, fit.get("build_volume"))
    if not edge or edge["on_bed"]:
        return
    fit["prints_past_bed_mm"] = edge["past_mm"]
    fit["prints_past_bed"] = f"{past_the_bed_sentence(edge)} The check before a print refuses a file like this."


def _brim_and_skirts(profile_path: str | None) -> tuple[float, float | None]:
    """The width of the brim this slice asked the slicer to draw around the
    outside of the part (0 for none, or for a brim only inside its holes)
    and the skirt count; the count is ``None`` when the profile does not
    say.  The brim's type is read the way every slicer Kiln drives reads it
    (:func:`kiln.slicer_orca.outside_brim_mm`)."""
    from kiln.slicer_orca import outside_brim_mm

    asked = _profile_settings(profile_path, ("brim_width", "brim_type", "skirts"))
    return outside_brim_mm(asked), _leading_number(asked.get("skirts"))


def _drawn_brim_mm(result: Any, asked: float) -> float:
    """How wide a brim the slice in *result* drew: the width it gave the
    brim to keep it out of the gap between two pieces printed in place
    (:func:`kiln.slicer.brim_joins_pieces`, on ``result.brim``), else the
    *asked* width."""
    said = getattr(result, "brim", None) or {}
    drawn = said.get("drawn_mm") if isinstance(said, dict) else None
    return float(drawn) if isinstance(drawn, (int, float)) and not isinstance(drawn, bool) else asked


def _keep_the_print_on_the_bed(
    result: Any,
    *,
    printer_id: str | None,
    profile_path: str | None,
    reslice: Callable[[str | None], Any],
) -> tuple[Any, dict | None, str | None]:
    """Settle a skirt or brim that prints past the edge of the bed.

    A part within a few millimeters of the edge -- a part turned to fit is
    exactly that part -- fits while what the slicer draws around it does
    not, and the check before a print refuses the file: extrusion off the
    plate is never sent.

    Which one is past the edge is decided from what this slice asked the
    slicer for, never from the file's labels.  A brim it asked for that is wider than the room
    beside the part is refused, naming its width and that room -- a brim
    holds the part down, and Kiln narrows or drops one only where it would
    run into the gap between two pieces printed in place, which the slice
    says (:func:`kiln.slicer.brim_joins_pieces`); the width judged here is
    the one the slice drew.
    Otherwise the skirt is the culprit and the one thing Kiln drops: the
    part is sliced ONCE more with ``skirts=0`` (*reslice* takes the profile
    path), and the note says so.  A file still past the edge after that,
    or with no skirt to drop, is refused with what is still there.

    A file on the bed is still refused when the brim it asked for has no
    room for its full width there (:func:`_brim_without_room`).

    Returns ``(result, refusal, note)`` -- the slice to hand on (the second
    one when the skirt was dropped), the refusal or ``None``, and the
    sentence that says the skirt was dropped.  Any other file on the bed, a
    bed Kiln does not know, a file it cannot measure, and a part that itself
    prints past the edge (the bed-fit block's note says so) pass through
    untouched.
    """
    from kiln.printers.bed_fit import _FIT_EPSILON_MM, print_past_the_bed, sliced_file_bed

    bed = sliced_file_bed(getattr(result, "output_path", None), printer_id) if printer_id else None
    volume = bed.volume if bed is not None else None
    edge = print_past_the_bed(getattr(result, "output_path", None), volume)
    if edge and edge["on_bed"]:
        drawn = _drawn_brim_mm(result, _brim_and_skirts(profile_path)[0])
        return result, _brim_without_room(result, volume, drawn), None
    if not edge or edge["part_fits"] is not True:
        return result, None, None
    brim, skirts = _brim_and_skirts(profile_path)
    brim = _drawn_brim_mm(result, brim)
    if brim > edge["room_mm"] + _FIT_EPSILON_MM:
        return result, _brim_past_the_bed(brim, edge, volume), None
    if skirts is not None and skirts <= 0:
        return result, _still_past_the_bed(edge, resliced=False), None

    from kiln.slicer_profiles import profile_with_overrides

    again = reslice(profile_with_overrides(profile_path, {"skirts": "0"}))
    return _judge_the_slice_without_its_skirt(again, volume, brim, past_mm=edge["past_mm"])


def _judge_the_slice_without_its_skirt(
    again: Any, volume: Any, brim: float, *, past_mm: float | None,
) -> tuple[Any, dict | None, str | None]:
    """The second slice, judged on its own file: measured against the bed
    when Kiln knows it, refused when it is still past the edge or cannot be
    measured, and otherwise handed on with the sentence that says the skirt
    went.  *past_mm* is how far the skirt would have printed past the edge,
    ``None`` when nobody measured it (the slicer refused the first file
    rather than write it), and then the sentence names no distance."""
    from kiln.printers.bed_fit import print_past_the_bed

    brim = _drawn_brim_mm(again, brim)
    if volume:
        after = print_past_the_bed(getattr(again, "output_path", None), volume)
        if after is None:
            from kiln.server import _error_dict

            return again, _error_dict(
                "Kiln sliced the part again without a skirt, which printed past the edge of the bed, and could "
                "not measure the new file, so it won't hand it on.",
                code="PRINTS_PAST_BED",
            ), None
        if not after["on_bed"]:
            return again, _still_past_the_bed(after, resliced=True), None
        cut_short = _brim_without_room(again, volume, brim)
        if cut_short is not None:
            return again, cut_short, None
    how_far = f" {past_mm:.1f} mm" if past_mm is not None else ""
    kept = f" and kept the {brim:g} mm brim" if brim and _draws_a_brim(again) is not False else ""
    return again, None, (
        f"The skirt would have printed{how_far} past the edge of the bed, so Kiln sliced the part again "
        f"without one{kept}."
    )


def _draws_a_brim(result: Any) -> bool | None:
    """Whether the sliced file draws a brim, read off its own feature labels;
    ``None`` when the file cannot say (no file, no labels).  Kiln's presets
    state the brim's type to every slicer (:func:`kiln.slicer_orca.drawn_brim_type`),
    so a brim asked for is drawn, though a very narrow one may not be, and
    the sentence about the second slice says only what is there."""
    path = getattr(result, "output_path", None)
    if not path:
        return None
    try:
        from kiln.slicer_geometry import parse_slicer_features

        parsed = parse_slicer_features(path)
    except Exception:  # noqa: BLE001 -- an unreadable file claims nothing either way
        return None
    return "brim" in parsed.buckets if parsed.labelled else None


def _answer_a_refusal_at_the_edge(
    refusal: Any,
    *,
    printer_id: str | None,
    profile_path: str | None,
    reslice: Callable[[str | None], Any],
) -> tuple[Any, dict | None, str | None]:
    """The skirt rule of :func:`_keep_the_print_on_the_bed`, for a slicer that
    refused the file instead of writing it.

    OrcaSlicer checks the G-code it wrote against its own bed and refuses a
    file whose skirt, brim or prime tower lands off it (a
    :class:`~kiln.slicer.SlicerRefusal` of kind ``off_the_bed``), so there is
    no file to measure and no distance to report.  The same one thing is
    dropped: when this slice asked for a skirt, the part is sliced ONCE more
    with ``skirts=0``, the brim kept, and the note says so without a
    number.  That second slice is judged on its own: refused again, it is
    refused in the person's terms, naming what is left that could be off the
    bed; written, it is measured against the printer's bed when Kiln knows
    it, as any file is.  With no skirt to drop, the refusal is said the same
    way, with no second slice.  Returns what :func:`_keep_the_print_on_the_bed`
    returns.
    """
    from kiln.slicer import REFUSED_OFF_THE_BED, SlicerRefusal
    from kiln.slicer_profiles import profile_with_overrides

    brim, skirts = _brim_and_skirts(profile_path)
    if skirts is not None and skirts <= 0:
        return None, _refused_off_the_bed(refusal, brim, resliced=False), None
    try:
        again = reslice(profile_with_overrides(profile_path, {"skirts": "0"}))
    except SlicerRefusal as still:
        if still.kind != REFUSED_OFF_THE_BED:
            raise
        return None, _refused_off_the_bed(still, brim, resliced=True), None
    from kiln.printers.bed_fit import sliced_file_bed

    bed = sliced_file_bed(getattr(again, "output_path", None), printer_id) if printer_id else None
    volume = bed.volume if bed is not None else None
    return _judge_the_slice_without_its_skirt(again, volume, brim, past_mm=None)


def _refused_off_the_bed(refusal: Any, brim: float, *, resliced: bool) -> dict:
    """The refusal for a file the slicer will not write because part of it
    lands off the bed, naming what this slice still draws that could be."""
    from kiln.server import _error_dict

    near_the_edge = f"the {brim:g} mm brim around a part at the bed edge" if brim else "a part at the bed edge"
    refuses = f"without its skirt, {refusal.slicer} still refuses it" if resliced else f"{refusal.slicer} refuses it"
    return _error_dict(
        f"Kiln won't slice this as asked: {refuses}, because part of the print would land off the printable "
        f"area of the bed ({near_the_edge}, or the prime tower). Move the part in from the bed edge, or "
        f"re-place it, and slice again.",
        code="PRINTS_PAST_BED",
    )


def _brim_past_the_bed(brim: float, edge: dict[str, Any], volume: Any) -> dict:
    """The refusal for a brim wider than the room beside the part, with the
    choices that would really print it: a narrower brim, asked for, and --
    where the bed has room for this brim anywhere -- another placement."""
    from kiln.printers.bed_fit import _FIT_EPSILON_MM
    from kiln.server import _error_dict

    room = max(0.0, float(edge["room_mm"]))
    narrower = math.floor(room)
    part = edge["part"]
    width, depth = part["x_max"] - part["x_min"], part["y_max"] - part["y_min"]
    bed_x, bed_y = float(volume[0]), float(volume[1])

    def _all_round(w: float, d: float) -> float:
        return min((bed_x - w) / 2.0, (bed_y - d) / 2.0)

    ask = (
        f"a brim of {narrower:g} mm or less (brim_width={narrower:g}, through reslice_with_overrides)"
        if narrower >= 1 else "no brim (brim_width=0, through reslice_with_overrides)"
    )
    if _all_round(width, depth) + _FIT_EPSILON_MM >= brim:
        elsewhere = f", or move the part toward the middle of the bed, where a {brim:g} mm brim has room all round."
    elif _all_round(depth, width) + _FIT_EPSILON_MM >= brim:
        elsewhere = (
            f", or turn it a quarter turn on the bed (`rotate_model` with `rotation_z=90`), which leaves a "
            f"{brim:g} mm brim room all round."
        )
    else:
        elsewhere = f". No spot on this {bed_x:g} x {bed_y:g} mm bed leaves {brim:g} mm all round a part this size."
    resp = _error_dict(
        f"Kiln won't slice this as asked: the {brim:g} mm brim it asks for would print past the edge of the bed. "
        f"The part is printed {room:.1f} mm from the nearest edge, a brim needs its full width on every side, "
        f"and Kiln does not narrow a brim on its own. Ask for {ask}{elsewhere}",
        code="BRIM_PAST_BED",
    )
    resp["past_the_bed"] = {"brim_width_mm": brim, "room_mm": round(room, 1), "past_mm": edge["past_mm"]}
    return resp


def _brim_without_room(result: Any, volume: Any, brim: float) -> dict | None:
    """The :func:`_brim_past_the_bed` refusal for a file on the bed whose
    brim had no room for its full width, else ``None``.

    A brim that has no room for its full width beside the part is refused
    even when the file itself stays on the bed.  The room is measured beside
    the part's FIRST layer, which is what a brim is drawn around.  No brim, no bed, or a file whose
    labels do not separate the part's first layer from what surrounds it:
    ``None``, nothing claimed.
    """
    path = getattr(result, "output_path", None)
    if brim <= 0 or not volume or not path:
        return None
    from kiln.printers.bed_fit import _FIT_EPSILON_MM

    try:
        from kiln.slicer_geometry import parse_slicer_features

        parsed = parse_slicer_features(path)
    except Exception:  # noqa: BLE001 -- an unreadable file claims nothing
        return None
    if not parsed.labelled or not parsed.first_layer_segments:
        return None
    xs = [x for seg in parsed.first_layer_segments for x in (seg[0], seg[2])]
    ys = [y for seg in parsed.first_layer_segments for y in (seg[1], seg[3])]
    x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
    room = min(x0, y0, float(volume[0]) - x1, float(volume[1]) - y1)
    if brim <= room + _FIT_EPSILON_MM:
        return None
    edge = {
        "part": {"x_min": x0, "y_min": y0, "x_max": x1, "y_max": y1},
        "room_mm": round(room, 1),
        "past_mm": round(brim - room, 1),
    }
    return _brim_past_the_bed(brim, edge, volume)


def _still_past_the_bed(edge: dict[str, Any], *, resliced: bool) -> dict:
    """The refusal for a file that still prints past the edge with no skirt
    left to drop, in the words of what is still there."""
    from kiln.printers.bed_fit import past_the_bed_sentence
    from kiln.server import _error_dict

    sentence = past_the_bed_sentence(edge)
    lead = "Kiln won't slice this as asked: without its skirt, " if resliced else "Kiln won't slice this as asked: "
    resp = _error_dict(lead + sentence[0].lower() + sentence[1:], code="PRINTS_PAST_BED")
    resp["past_the_bed"] = {"past_mm": edge["past_mm"], "part_fits": edge["part_fits"], "added": list(edge["added"])}
    return resp


def _is_bambu(printer_id: str | None) -> bool:
    """Whether *printer_id* names a Bambu Lab printer, which starts no bare G-code."""
    return bool(printer_id) and printer_id.startswith("bambu")


def _auto_wrap_bambu_3mf(
    gcode_path: str,
    effective_printer_id: str | None,
    stl_path: str | None,
    *,
    quiet_start: dict[str, Any] | None = None,
    lift_floor_mm: float | None = None,
    several_nozzles: bool = False,
) -> tuple[str | None, str | None]:
    """If the effective printer is a Bambu Lab, repackage the sliced
    G-code into the 3MF its printer starts from.

    ``stl_path`` is routed by extension — see
    :func:`~kiln.printers.bambu_3mf.thumbnail_inputs_for_model`, shared
    with the other wrap doors — into either a mesh to render or a 3MF to
    copy an existing preview from.  Any other extension is ignored: the
    wrap still succeeds, without a preview.

    Returns ``(threemf_path, warning)``.  When no wrap happens, both
    are ``None``.  Failure is non-fatal — the original gcode_path is
    still usable for non-Bambu printers or manual wrapping.

    A slice made for more than one nozzle (*several_nozzles*, or a file
    that says so) is never wrapped here: the print package the slicer made
    with it is returned, or ``(None, why it cannot go to the printer)``.

    :raises kiln.printers.bambu_3mf.NoOwnSequenceError: Kiln holds no start of
        this printer's own, so the slice has no file it could print.
    """
    from kiln.printers.bambu_3mf import NoOwnSequenceError

    is_bambu = _is_bambu(effective_printer_id)
    if not (is_bambu or several_nozzles):
        return (None, None)
    try:
        # CRITICAL: use build_bambu_3mf (adds BambuStudio start-gcode —
        # G28 homing, M620 AMS load, purge line, bed leveling) rather
        # than repackage_gcode_as_bambu_3mf (only zips gcode that ALREADY
        # has Bambu init).  PrusaSlicer-native output never has Bambu
        # init, so a repackaged 3MF would have the printer execute G1
        # moves without ever homing — a nozzle crash.  Route through the
        # adapter's wrap_gcode_as_3mf method which wires to build_bambu_3mf
        # with the correct start-gcode for the printer model.
        from pathlib import Path as _Path

        from kiln.printers.bambu_3mf import (
            BambuPrintSettings,
            MultiNozzlePackageError,
            build_bambu_3mf,
            multi_nozzle_print_package,
            thumbnail_inputs_for_model,
        )

        # A file sliced for more than one nozzle travels in the package the
        # slicer made with it, or not at all.
        try:
            package = multi_nozzle_print_package(gcode_path, quiet_start=quiet_start, lift_floor_mm=lift_floor_mm)
        except MultiNozzlePackageError as exc:
            return (None, str(exc))
        if package is not None:
            try:
                from kiln.monitor_twin import note_wrapped

                note_wrapped(gcode_path, package)
            except Exception:  # noqa: BLE001 — bookkeeping never blocks a wrap
                _logger.debug("monitor-twin wrap note failed", exc_info=True)
            return (package, None)
        if not is_bambu:
            return (None, None)

        stem = gcode_path.rsplit(".", 1)[0]
        if quiet_start is not None and not stem.endswith("_quiet"):
            stem += "_quiet"
        threemf_path = stem + ".gcode.3mf"
        # Shared with every other door that wraps gcode, so a format one
        # of them learns to preview is previewable from all of them.
        stl_paths, source_3mf = thumbnail_inputs_for_model(stl_path)

        gcode_body = _Path(gcode_path).read_text(encoding="utf-8")
        # This door builds its own settings rather than going through the
        # adapter, so it has to ask the machine what color is loaded the
        # same way the adapter does — otherwise the everyday slice keeps
        # declaring white at a printer holding red, drawing a white
        # preview and then warning about the mismatch it just created.
        # Best-effort and cached-only: an unreachable printer costs the
        # color, never the wrap.
        _loaded_color: str | None = None
        try:
            import kiln.server as _s

            _adapter = _s._get_adapter()
            if hasattr(_adapter, "active_filament_color"):
                _loaded_color = _adapter.active_filament_color()
        except Exception as exc:  # noqa: BLE001
            _logger.debug("Filament color unavailable for wrap: %s", exc)
        # The color the part was ASKED for outranks the one that happens to
        # be loaded: the 3MF then says what the person said, and the AMS
        # resolver routes it to the spool of that color (or holds the print
        # and says none is loaded) instead of quietly printing in whatever
        # was in the active slot.
        _asked_color: str | None = None
        try:
            from kiln.declared_color import read as _read_color

            _asked = _read_color(gcode_path)
            _asked_color = _asked.hex6 if _asked else None
        except Exception as exc:  # noqa: BLE001
            _logger.debug("asked color unavailable for wrap: %s", exc)
        _wrap_color = _asked_color or _loaded_color

        settings = BambuPrintSettings(
            model_name=_Path(gcode_path).stem,
            # Type and temperatures are left unsaid on purpose: the build
            # reads them off the G-code -- the material the slice was
            # weighed as and the temperatures it heats to -- so the start
            # sequence and the tile agree with the toolpath.
            filament_colors=[_wrap_color] if _wrap_color else None,
        )
        wrap = build_bambu_3mf(
            gcode_body,
            threemf_path,
            settings=settings,
            source_3mf_path=source_3mf,
            stl_paths=stl_paths,
            # A part is on the plate: the plan becomes the file's prologue and
            # contract, and the floor lifts every color change and the end.
            quiet_start=quiet_start,
            lift_floor_mm=lift_floor_mm,
            # The profile id the caller asked for, or the configured
            # printer_model when they did not — a declaration either way, and
            # already what chose the slicer profile.  Selects the per-model
            # end gcode; an id with no template of its own keeps the A1 files.
            printer_model=effective_printer_id,
        )
        _logger.info(
            "Auto-wrapped %s as Bambu 3MF (with Bambu init) at %s",
            os.path.basename(gcode_path), threemf_path,
        )
        # The printer will know this job by the WRAP's name.  Join it to the
        # slice in the ledger, as the adapter's own wrap door does — without
        # this, the design mesh's approval never reaches the file that is
        # uploaded, and the stage has no slice to dress the wrap in.
        try:
            from kiln.monitor_twin import note_wrapped

            note_wrapped(gcode_path, threemf_path)
        except Exception:  # noqa: BLE001 — bookkeeping never blocks a wrap
            _logger.debug("monitor-twin wrap note failed", exc_info=True)
        # The asked color follows the wrap too, so a later start_print on
        # the 3MF is held to the same promise as the slice that made it.
        try:
            from kiln.declared_color import carry as _carry_color

            _carry_color(gcode_path, threemf_path)
        except Exception:  # noqa: BLE001 — a note never blocks a wrap
            _logger.debug("color note not carried to the wrap", exc_info=True)
        # A successful wrap can still hand back a file whose startup sequence
        # belongs to another machine.  A log line alone is invisible to the
        # agent holding the 3MF.  The wrap succeeded, so this is a warning,
        # not a failure: same return shape, second field populated.
        #
        # Read defensively on purpose.  The 3MF is already written by this
        # point, and raw gcode does not start on Bambu firmware at all, so an
        # unexpected builder return must cost the warning and never the print.
        # The warning itself is covered against the real builder in
        # TestStartGcodeSubstitutionIsAudible.
        # What the start sequence is not, said together: another machine's
        # or nozzle's warm-up, and a bed levelled somewhere this print is not.
        notes = [getattr(wrap, "start_gcode_warning", None), getattr(wrap, "levelling_warning", None)]
        return (threemf_path, " ".join(n for n in notes if n) or None)
    except NoOwnSequenceError:
        raise
    except Exception as exc:  # noqa: BLE001
        _logger.warning("Bambu auto-wrap failed: %s — leaving as raw gcode", exc)
        return (None, f"Bambu auto-wrap failed: {_plain_words.said(exc)}")


def _steer_to_wrapped_upload(
    response: dict,
    threemf_path: str,
    effective_printer_id: str | None,
) -> None:
    """STEER, don't just validate — name the file the printer can print.

    This tool was told the target printer, so it names the one file to
    upload: ``output_path``, ``recommended_upload_path`` and the message all
    point at the 3MF.
    """
    # The recommended file is one the printer's screen can draw: completion
    # fills any thumbnail tiles the plate lacks, rendering them from the
    # plate's own model in its declared colors, and never touches the G-code.
    try:
        from kiln.print_lineage import changed_here
        from kiln.printers.bambu_3mf import bambu_archive_problems, complete_bambu_archive

        if bambu_archive_problems(threemf_path):
            with changed_here(threemf_path):
                complete_bambu_archive(threemf_path)
            # The 3MF's thumbnail tiles were filled in.  Not "a preview
            # was seen" — the stage's ``shown`` says that, and only that.
            response["thumbnails_completed"] = True
    except Exception as exc:  # noqa: BLE001 — the upload door still refuses an incomplete file
        _logger.warning("Bambu preview completion failed for %s: %s", threemf_path, exc)
        response.setdefault("warnings", []).append(f"Preview completion failed: {_plain_words.said(exc)}")
    response["recommended_upload_path"] = threemf_path
    response["recommended_upload_reason"] = (
        f"{effective_printer_id or 'This printer'} starts prints "
        f"from a .3mf project file; the raw .gcode has no start "
        f"block (no G28 homing) and will be refused at upload."
    )
    response["raw_gcode_note"] = (
        "Kept for inspection and for printers that take bare "
        "gcode — NOT for this printer."
    )
    wrapped_name = os.path.basename(threemf_path)
    response["message"] = (
        f"{response.get('message', 'Sliced')} "
        f"Upload {wrapped_name}."
    ).strip()


def _steer_to_complete_gcode(
    response: dict,
    gcode_path: str,
    effective_printer_id: str | None,
    model_path: str | None,
) -> None:
    """The raw-G-code sibling of :func:`_steer_to_wrapped_upload`.

    A Bambu gets a wrapped archive; everybody else gets the G-code itself,
    and the file this tool recommends is one the printer's surface can draw
    and weigh.  The completion puts a preview and the weight into the file,
    from the mesh that was sliced and the file's own moves, and never
    touches a move; the printer id is passed so a printer that draws its
    own screen preview gets the one it asks for.

    Best-effort by contract: a picture that cannot be drawn costs the
    picture, never the slice.  The upload door still refuses a file that
    leaves here incomplete.

    A Bambu's G-code is here only when its archive could not be made: no
    file is recommended, and the reply says there is none to print.
    """
    if _is_bambu(effective_printer_id):
        response["raw_gcode_note"] = "This printer can't start this G-code. Do not upload it."
        response["message"] = (
            f"{response.get('message', 'Sliced')} Kiln could not make the print file this printer starts from, "
            "so there is nothing to upload yet; `warnings` says why."
        ).strip()
        return
    try:
        from kiln.print_lineage import changed_here
        from kiln.printers.gcode_complete import complete_gcode_for_printer

        with changed_here(gcode_path):
            complete_gcode_for_printer(
                gcode_path, printer_model=effective_printer_id, model_path=model_path,
            )
        response["thumbnails_completed"] = True
    except Exception as exc:  # noqa: BLE001 — the upload door still refuses an incomplete file
        _logger.warning("G-code completion failed for %s: %s", gcode_path, exc)
        response.setdefault("warnings", []).append(f"Preview completion failed: {_plain_words.said(exc)}")
    response["recommended_upload_path"] = gcode_path
    response["recommended_upload_reason"] = (
        f"{effective_printer_id or 'This printer'} prints the G-code itself; "
        f"it now carries the preview its file list draws and the weight its "
        f"screen shows."
    )


def _maybe_auto_assembly_manual(metadata: dict) -> dict | None:
    """Optional plugin hook: route ``slice_and_print`` metadata through
    kiln-pro's assembly-manual generator if it's installed.

    Returns ``None`` when kiln-pro isn't installed — public Kiln keeps
    no mandatory dependency on it.  When installed it returns a
    JSON-friendly dict the caller can pass through to the user
    verbatim (cached PDF path, pending status, or an upsell hint).
    All errors are caught — never raises out to the print pipeline.

    Multi-language manuals and co-brand wordmarks are kiln-pro
    Business+ features; the metadata
    keys for them are accepted at every tier and ignored where the
    tier doesn't allow.
    """
    try:
        from kiln_pro.manuals.auto_trigger import (
            maybe_generate_for_print_job,
        )
    except ImportError:
        return None

    try:
        result = maybe_generate_for_print_job(
            metadata["assembly_json"],
            output_dir=metadata.get("manual_output_dir"),
            design_name=metadata.get("manual_design_name"),
            branding=metadata.get("manual_branding"),
            co_brand_name=metadata.get("manual_co_brand_name"),
            languages=metadata.get("manual_languages"),
            cover_language=metadata.get("manual_cover_language"),
        )
    except Exception as exc:  # noqa: BLE001 — never block slice_and_print
        _logger.info("auto_assembly_manual integration failed: %s", exc)
        return None

    return {
        "skipped": result.skipped,
        "reason": result.reason,
        "parts_count": result.parts_count,
        "fingerprint": result.fingerprint,
        "cached_path": result.cached_path,
        "expected_path": result.expected_path,
        "pending": result.pending,
        "upsell_text": result.upsell_text,
        "first_time_notice": result.first_time_notice,
    }


def _one_feed_reader(
    adapter: Any, printer_name: str | None, sliced_for: str | None = None,
) -> Callable[[], bool | None]:
    """A reading, made at most once and only when called, of whether
    *adapter* (else the printer *printer_name* names) feeds one filament, by
    the count a start on it goes by: ``None`` when no printer was read, or a
    changer it may have was not, or when it cannot show one and the slice is
    for another model (*sliced_for*).  Never raises."""
    read: list[bool | None] = []

    def one_feed() -> bool | None:
        if not read:
            answer: bool | None = None
            try:
                import kiln.server as _srv
                from kiln.multi_material import KIND_NONE, multi_material_status
                from kiln.printers.print_gate import _resolve_printer_model
                from kiln.slicer_profiles import prints_with_several_nozzles

                printer = adapter if adapter is not None else _srv._resolve_adapter(printer_name)
                status = multi_material_status(printer)
                model = _resolve_printer_model(printer)
                if status.detected or prints_with_several_nozzles(model):
                    answer = False
                elif status.kind == KIND_NONE and not (
                    status.source.endswith("no_multi_material_path") and sliced_for and model and sliced_for != model
                ):
                    from kiln.printer_feeds import printer_feeds

                    # The filament count the start gate goes by.
                    feeds = printer_feeds(model, getattr(printer, "_kiln_registered_name", None))
                    answer = (feeds.count or 1) < 2
            except Exception:  # noqa: BLE001 -- a slice never fails on a status query
                _logger.debug("Feed of %r not read", printer_name, exc_info=True)
            read.append(answer)
        return read[0]

    return one_feed


def _loaded_colors_reader(adapter: Any, printer_name: str | None) -> Callable[[], list[str | None] | None]:
    """A reading, made at most once and only when called, of the color
    loaded in each filament slot of *adapter*, else of the printer
    *printer_name* names (the same printer :func:`_loaded_material_for`
    asks).  Never raises."""
    read: list[list[str | None] | None] = []

    def loaded() -> list[str | None] | None:
        if not read:
            try:
                import kiln.server as _srv
                from kiln.slicer_filament import loaded_slot_colors

                read.append(loaded_slot_colors(adapter if adapter is not None else _srv._resolve_adapter(printer_name)))
            except Exception:  # noqa: BLE001 -- a slice never fails on a status query
                _logger.debug("Loaded colors for %r not read", printer_name, exc_info=True)
                read.append(None)
        return read[0]

    return loaded


def _loaded_material_for(printer_name: str | None, material: str | None) -> str | None:
    """The spool the target printer reports loaded, when nothing was declared.

    One reading for every slicing door: the density the slicer is handed
    (:mod:`kiln.slicer_filament`) and the material hint a door uses for
    adhesion and validation come from the same answer.  A declared material
    makes the question moot, so the printer is not asked.  Never raises —
    an unreachable or unit-less printer reads as ``None``, and the slice
    resolves PLA and says so.
    """
    if material:
        return None
    try:
        import kiln.server as _srv
        from kiln.slicer_filament import loaded_filament_type

        return loaded_filament_type(_srv._resolve_adapter(printer_name))
    except Exception:  # noqa: BLE001 — a slice must never fail on a status query
        _logger.debug("Loaded-spool read for %r failed", printer_name, exc_info=True)
        return None


def _resolve_slicer_name(slicer_path: str | None = None) -> str | None:
    """Name the slicer that will actually run this job.

    Resolves through :func:`kiln.slicer.find_slicer` — the same call
    :func:`kiln.slicer.slice_file` makes with the same argument — so the
    answer names the binary that runs, rather than guessing from a
    parallel detection of our own.  The binary's file name, its
    directory-independent basename and its ``--version`` banner are all
    consulted, so a renamed or bundled build still identifies itself.

    :param slicer_path: Explicit slicer binary, or ``None`` to use the
        same auto-detection the slice itself will use.
    :returns: One of ``"orcaslicer"``, ``"bambustudio"``,
        ``"prusaslicer"``, or ``None`` when no slicer is installed or
        the binary isn't one of those.  Never raises: an unidentifiable
        slicer is a missing fact, not an error.
    """
    try:
        from kiln.slicer import find_slicer
        from kiln.slicer_receipt import slicer_identity

        info = find_slicer(slicer_path)
        return slicer_identity(info.name, os.path.basename(info.path or ""), info.version)
    except Exception as exc:  # noqa: BLE001 — a missing name is not an error
        _logger.debug("Slicer identity unresolved: %s", exc)
        return None


def _maybe_overlay_calibration(
    parsed_overrides: dict[str, str],
    printer_id: str,
    *,
    material: str | None = None,
    input_path: str | None = None,
    slicer_name: str | None = None,
) -> tuple[dict[str, str], dict[str, Any] | None]:
    """Fill unset slicer settings from the person's own slicer calibration.

    The values are the ones the person tuned in their own slicer app for
    this printer, and they apply the same at every plan.  Reading them is
    done by kiln-pro (https://kiln3d.com), imported lazily, so on an
    install without it the overrides come back unchanged.  When a
    calibrated profile is found for ``printer_id`` (matched to
    ``material`` when supplied), the helper:

    - Fills in keys the caller did NOT already set in ``parsed_overrides``
      with the user's calibrated values (extrusion_multiplier,
      filament_max_volumetric_speed, pressure_advance, xy_size_compensation,
      filament_retraction_length).  User-supplied overrides ALWAYS win;
      calibration only fills gaps.  Idempotent.
    - Returns the standard ``calibration_used`` block (same shape as
      every other wire-up site) so the slicer tool's response can
      surface what was applied.
    - If ``input_path`` is supplied AND the calibration overlay produced
      a non-None block, ALSO records a slice event into kiln-pro's
      per-design slice-history artifact via the bridge (best-effort,
      never raises).  Centralising the recording hook here means any
      slice-flow caller of this helper automatically participates;
      future tools that apply calibration overlay don't need to know
      about slice history at all.

    ``slicer_name`` names the slicer this job is about to be handed to
    (see :func:`_resolve_slicer_name`).  A calibrated value is expressed
    against the base profile of the slicer it was tuned in, so which
    slicer runs decides which stored profile applies to this job; pass
    ``None`` when it can't be determined and the lookup answers without
    that fact.

    Returns ``(modified_overrides, calibration_used_block_or_None)``.
    The calibration block is ``None`` when kiln-pro isn't installed
    OR ``calibration_for`` raised; never raises out of this helper.
    """
    try:
        from kiln_pro.engineering.calibration_coach import (
            apply_calibration_to_slicer_args,
            calibration_for,
            calibration_used_block,
        )
    except ImportError:
        return parsed_overrides, None

    try:
        merged = apply_calibration_to_slicer_args(
            parsed_overrides, printer_id, material,
            slicer_name=slicer_name,
        )
        # Same identity on both calls, so the block that reports what
        # calibration was used describes the same profile the overlay
        # above resolved against.
        verdict = calibration_for(printer_id, material, prefer_slicer=slicer_name)
        cal_used = calibration_used_block(verdict, printer_id=printer_id)
    except Exception as exc:  # noqa: BLE001 — never block slicing
        _logger.debug(
            "calibration overlay skipped for printer %r: %s",
            printer_id, exc,
        )
        return parsed_overrides, None

    # Record the slice event for design-anchored explanation if we have
    # an input path AND the overlay actually produced a calibration
    # block.  Wrapped in try/except so any kiln-pro hiccup never blocks
    # a successful slice.
    if input_path and cal_used is not None:
        try:
            from kiln_pro.bridge import pro_features
            pro_features.record_slice_for_input(
                input_path=input_path,
                printer_id=printer_id,
                material=cal_used.get("material") or material or "",
            )
        except Exception:
            pass  # never block slicing on telemetry

    # First-time-use UX (added inside kiln-pro's calibration_used_block
    # itself — see kiln_pro.engineering.calibration_coach).  Public-side
    # has no knowledge of the marker mechanism; that lives entirely
    # inside kiln-pro so the kiln-pro side can grow the UX without a
    # corresponding public-side change.

    return merged, cal_used


# ---------------------------------------------------------------------------
# Multicolor-flatten advisory
#
# A multicolor 3MF (per-object extruder assignments, or a painted
# single object) sliced through a single-filament configuration prints
# entirely in one filament, so the tool says so.  Warn, never block: slicing has already
# succeeded when the advisory runs, and a detection failure of any
# kind reads as "not multicolor".
# ---------------------------------------------------------------------------

def _detect_3mf_multicolor(input_path: str) -> dict[str, Any] | None:
    """Does this 3MF ask for more than one filament?

    The detection itself lives with the format —
    :func:`kiln.multicolor_3mf.detect_3mf_multicolor` — because the
    slicing engine now acts on it (expanding filament presets on the
    Orca dialect) and the engine cannot import from the tool layer.
    This wrapper keeps the tool layer's advisory wiring and its tests
    pointed at one name.
    """
    from kiln.multicolor_3mf import detect_3mf_multicolor

    return detect_3mf_multicolor(input_path)


def _profile_filament_slots(profile_path: str | None) -> int:
    """How many filament slots the effective slicer config can express.

    One implementation, in the engine
    (:func:`kiln.slicer.profile_filament_slots`), because the engine now
    branches on the same number when it decides whether to expand
    filament presets.  Two copies is how the advisory ends up reporting
    a limit the backend no longer has.
    """
    from kiln.slicer import profile_filament_slots

    return profile_filament_slots(profile_path)


def _count_gcode_tools(gcode_path: str | None) -> tuple[int, int] | None:
    """``(tool_changes, distinct_tools)`` of a sliced file, ``None`` when it
    cannot be read: the engine's count (:func:`kiln.slicer._counted_tools`),
    the one the flatten note reads."""
    from kiln.slicer import _counted_tools

    return _counted_tools(gcode_path)


class _SlicerToolsPlugin:
    """Slicer tools: slice, reslice, find slicer, list/get profiles.

    Tools:
        - slice_model
        - slice_and_print
        - reslice_with_overrides
        - find_slicer  (name override)
        - list_slicer_profiles  (name override)
        - get_slicer_profile  (name override)
    """

    @property
    def name(self) -> str:
        return "slicer_tools"

    @property
    def description(self) -> str:
        return "Slicer tools: slice, reslice, find slicer, list/get profiles"

    def register(self, mcp: Any) -> None:  # noqa: C901, PLR0915
        """Register slicer tools with the MCP server."""

        import kiln.server as _srv
        from kiln.slicer import owner_asks as _owner_asks

        # ------------------------------------------------------------------
        # slice_model
        # ------------------------------------------------------------------

        @mcp.tool(annotations=creates("Slice a model"))
        def slice_model(
            input_path: str,
            output_dir: str | None = None,
            profile: str | None = None,
            printer_id: str | None = None,
            slicer_path: str | None = None,
            auto_center: bool = True,
            printer_name: str | None = None,
            material: str | None = None,
            placement: str | list[float] | None = None,
            plate_number: int | None = None,
            filament_map: list[int] | None = None,
            time_limit_seconds: int | None = None,
            soft_nozzle_confirmed: bool = False,
            mixed_nozzle_experiment: bool = False,
            speed_by_height: list[dict[str, Any]] | str | None = None,
            swap_spools: bool = False,
            slicer: str | None = None,
        ) -> dict:
            """Slice a 3D model (STL/3MF/STEP/GLB) to G-code using PrusaSlicer or OrcaSlicer.

            A ``.glb`` or ``.gltf`` with several material colors is sliced in
            those colors, one filament for each: hand it over as it is, and
            relay the message, which says which material prints from which
            filament (``model_colors``), or that it prints in one color and
            why.

            Args:
                speed_by_height: The person's own speeds for height ranges of the
                    part, only when they ask for them: a list like
                    ``[{"from_mm": 0, "to_mm": 6, "percent": 50}, {"from_mm": 6,
                    "speed_mm_s": 120}]``.  Heights are millimeters up from the
                    plate; ``to_mm`` left out means to the top of the part; each
                    range has one speed, ``percent`` (of the profile's own speeds)
                    or ``speed_mm_s``, or ``max_mm_s`` (no line in the range
                    faster than that); ``"lines": "inside"`` keeps a speed to the
                    infill and inner walls; ``max_acceleration_mm_s2`` asks for
                    gentler acceleration in the range, on a slicer that can hold
                    it by height (Bambu Studio).  Or ``"kiln"``: Kiln chooses the
                    ranges from the part's own shape, gentle where it would sway
                    and quicker where there is room, and says why (Kiln Pro; no
                    plan is ever guessed when the answer does not arrive).  Their slicer applies the ranges and the
                    sliced file is read back: the response's ``speed_by_height``
                    says, for each range, what was asked, what the file commands,
                    and whether it was applied, was already that slow, or was held
                    by the slicer (at what the nozzle can melt, or to let short
                    layers cool), with the slicer's time with and without the
                    ranges.  Refused, with no file kept: ranges that overlap, have
                    no height or hold no layer of the part
                    (``SPEED_BY_HEIGHT_OUTSIDE_PART``), and a range the slicer did
                    not apply (``SPEED_BY_HEIGHT_NOT_APPLIED``).
                swap_spools: The person's word to print a file of several
                    filaments on a printer that holds one spool, with stops
                    to change the spool.  Kiln asks Kiln's servers for where
                    to stop, slices the file in one filament and writes each
                    stop in at its height; the reply says how many stops,
                    at what heights and which color goes in each time.
                    Refused, with no file kept, when the plan cannot be had
                    or one spool cannot print the file.  The print then
                    starts only with someone at the printer.
                soft_nozzle_confirmed: The owner has said to print anyway a
                    slice refused with ``ABRASIVE_ON_SOFT_NOZZLE`` (an
                    abrasive filament through a nozzle on record that is not
                    wear-resistant).  Only on their word, never on your own
                    judgement.  The response's ``soft_nozzle`` says which
                    filament goes through which nozzle on their say-so.
                mixed_nozzle_experiment: Only for a print that would use
                    nozzles of different sizes at once (say a 0.4 mm and a
                    0.6 mm nozzle on a two-nozzle printer).  That is an
                    experiment Kiln has not proven on a printer, so the
                    slice is refused with ``MULTI_NOZZLE_MIXED_SIZES``
                    until the person says yes to trying it for THIS print:
                    ask them, and pass ``true`` only on their yes, each
                    time.  The slice then needs settings from Kiln's
                    servers for those sizes (free, signed in); when they
                    cannot be had it is refused with
                    ``MULTI_NOZZLE_MIXED_SIZES_UNAVAILABLE`` and ``why``
                    (``offline``, ``signed_out``, ``unanswered`` or
                    ``refused``), and nothing is sliced.  A slice made this
                    way carries an ``experimental`` block: show its
                    ``note`` to the person as written, and when the print
                    ends ask them how it came out.  Leave unset for any
                    other slice.
                time_limit_seconds: How long the slicer may run, in whole
                    seconds, up to Kiln's own limit (``SLICE_TIME_LIMIT_S``);
                    a longer one is refused.  Leave unset for Kiln's own limit.  A slicer
                    still running at the limit is stopped and the slice is
                    refused (``SLICE_TOOK_TOO_LONG``); nothing is sliced.
                filament_map: Only for a printer with more than one nozzle:
                    the nozzle (1 for the first) each filament prints from,
                    one number per filament in filament order (``[2, 1]``
                    puts filament 1 on nozzle 2).  Leave unset to let the
                    slicer map the filaments itself.  A map that does not
                    fit the print or the printer is refused before slicing
                    (``NOZZLE_MAP_WRONG_LENGTH``, ``NO_SUCH_NOZZLE``,
                    ``NOZZLE_MAP_NOT_USED``); a filament put on a nozzle
                    that cannot reach its part is refused with
                    ``NOZZLE_CANNOT_REACH``.  When the slicer the printer's
                    maker publishes is missing or too old on this computer,
                    the print is sliced for one nozzle with filament swaps
                    and the result's ``one_nozzle`` says so: the swaps read
                    from the sliced file, and, the first time on a printer
                    or for a print of many swaps, ``maker_slicer`` with the
                    page to get it and, on a Mac with Homebrew, the command.
                    Kiln installs nothing: offer that command and run it only
                    when the person says yes.  A map cannot be kept on one
                    nozzle, so with a map, when a slicer other than the
                    installed maker's one is named, or when the maker's slicer
                    holds no settings for this printer, the slice is refused
                    with ``MULTI_NOZZLE_NEEDS_MAKER_SLICER``; on a printer that
                    prints each filament from the nozzle of its own number,
                    a different map with ``NOZZLE_MAP_FIXED`` and more
                    filaments than nozzles fitted with
                    ``MORE_FILAMENTS_THAN_NOZZLES``.  The result's
                    ``sliced_with`` names the slicer and version used.  The nozzles a
                    slice uses are the ones the owner recorded as fitted
                    (``set_nozzle_state``), when they did.  Before slicing,
                    nozzles of different sizes are refused with
                    ``MULTI_NOZZLE_MIXED_SIZES`` (see
                    ``mixed_nozzle_experiment``); on any slice, an
                    abrasive filament that could print through a nozzle on
                    record that is not wear-resistant is refused with
                    ``ABRASIVE_ON_SOFT_NOZZLE``.  The response's
                    ``filament_map`` block says which nozzle printed each
                    filament.
                plate_number: Which plate to slice of a slicer project that
                    holds several plates (1 for the first).  Leave unset for
                    any other file.  A several-plate project with none named
                    is refused with ``code: "PLATE_NOT_CHOSEN"`` and a list of
                    its plates: ask the user which plate, then pass it.
                input_path: Path to the input file (STL, 3MF, STEP, OBJ, AMF, GLB, glTF).
                output_dir: Directory for the output G-code.  Defaults to
                    the system temp directory.
                profile: Path to a slicer profile/config file (.ini or .json).
                printer_id: Optional printer model ID for bundled profile
                    auto-selection (e.g. ``"prusa_mini"``).
                slicer: The slicer the person named for this one, by name
                    (``"Bambu Studio"``).  Left out, their default.  The
                    result's ``slicer_choice`` says which one made it and
                    why; one that isn't on this computer is refused
                    (``SLICER_NOT_FOUND``) with the ones that are.
                slicer_path: The older form of ``slicer``; it also takes the path
                    to a copy of one.  A print for a printer whose maker's slicer
                    runs its own routines within a print carries them only
                    when that slicer makes it; made by another, the result's
                    ``time_lapse`` says the file has no time-lapse step, and
                    the first time on a printer ``time_lapse.maker_slicer``
                    says what adds one: install or update it, or, with
                    ``need: "use"``, slice with it at ``path``.
                material: Filament material for this slice (``"PLA"``,
                    ``"PETG"``, ``"TPU"``, …, or a product such as
                    ``"bambu_tpu_95a"``).  It sets the slice's temperatures,
                    melt rate and cooling -- Kiln's settings for it on this
                    printer, see ``build_material_overrides`` -- and its
                    density weighs the print.  Omitted, the spool the printer
                    reports loaded answers, then PLA; the response's
                    ``filament`` block says which, and ``filament.settings``
                    what the slice was set to and why.
                auto_center: When True (default), off-bed STLs are translated
                    to a bed-centered copy before slicing.  This prevents the
                    class of crash where origin-centered meshes (common from
                    compose_part_from_primitives / OpenSCAD output) produce
                    sliced gcode with negative X/Y moves that drive the
                    nozzle into the printer frame.  Set False only if you've
                    verified the input is already correctly positioned.
                    A part too big for the bed as modelled is also turned a
                    quarter turn when that makes it fit — an STL directly,
                    a STEP file as Kiln's mesh of it — and the response's
                    ``bed_fit`` block says so.
                printer_name: Registered printer this slice is FOR.  Omit for
                    the default printer.  Naming a second machine resolves
                    its profile, its bed and its safety limits — without it,
                    a multi-printer install slices everything for whichever
                    printer is the default.
                placement: Where the part goes when the plate still holds the
                    last print.  ``[x, y]`` in mm (where the part's footprint
                    origin lands), a named region (``"front-left"``,
                    ``"center"``, ``"back-right"``, …), or ``"keep"`` to leave
                    it where the file puts it.  Omitted, the part is sliced
                    for an empty bed; when Kiln's record says the last print
                    is still on the plate, the message and ``plate_note``
                    say so, and the bed is checked before any print
                    starts.  With a spot named, the response's ``placement``
                    block is the clearance verdict, and the sliced file is
                    checked against the plate once more before it is handed
                    on.  The clearance verdict is always given; placing and
                    starting a second print on an occupied plate is included
                    where the plan carries it.

            A bundled profile is sliced for the nozzle fitted to the machine --
            the nozzle on record for it, else the printer's own setting --
            rather than the model's stock size.  The response's ``nozzle``
            block names the size, where it came from and what was changed to
            suit it; tell the user when it is not the stock size.

            Returns a JSON object with the output G-code path.  The output file
            can then be uploaded to a printer with ``upload_file`` and printed
            with ``start_print``.  A skirt that would print past the edge of
            the bed is dropped and the part sliced again (``bed_fit``'s
            ``skirt_dropped`` says so), and a part at the very edge is said
            in ``warnings`` (``bed_fit``'s ``at_the_edge``): show it to the
            person.  A brim that would print past the edge is refused
            (``BRIM_PAST_BED``) with the width that fits.
            """
            if err := _srv._check_auth("slicer"):
                return err
            slicer_path, err = _srv._resolve_slicer(slicer, slicer_path)
            if err:
                return err
            if err := _srv._refuse_unknown_printer(printer_name, "slice for"):
                return err
            from kiln.slicer import SLICE_TIME_LIMIT_S

            if time_limit_seconds is not None and (
                isinstance(time_limit_seconds, bool)
                or not isinstance(time_limit_seconds, int)
                or not 1 <= time_limit_seconds <= SLICE_TIME_LIMIT_S
            ):
                return _srv._error_dict(
                    f"`time_limit_seconds` is how long the slicer may run, in whole seconds from 1 to "
                    f"{SLICE_TIME_LIMIT_S}; it can shorten Kiln's own limit, never lengthen it. Give one in "
                    "that range, or leave it out for Kiln's own limit.",
                    code="INVALID_INPUT",
                )

            try:
                from kiln.slicer import ProjectPlateError, SlicerError, SlicerNotFoundError
                from kiln.slicer_profiles import validate_profile_for_printer

                effective_printer_id, effective_profile = _srv._resolve_slice_profile_context(
                    profile=profile,
                    printer_id=printer_id,
                    printer_name=printer_name,
                )

                # Bed-fit safety gate (Layer 1).  Blocks off-bed / oversized
                # geometry before it hits the slicer.  May auto-translate
                # an origin-centered STL into a bed-centered temp copy.
                # One shared step: the plate gate (a named spot moves the
                # part beside what the plate holds; with none named this
                # door, which starts nothing, slices for an empty bed and
                # says what the record holds), the bed-fit gate (which
                # never re-centers a placed part), the slicer, and the
                # second verdict on the sliced file.
                result, slice_err, sinfo = _placed_slice(
                    input_path, effective_printer_id=effective_printer_id,
                    printer_name=printer_name, placement=placement, starts_nothing=True,
                    profile_path=effective_profile, auto_center=auto_center,
                    output_dir=output_dir, slicer_path=slicer_path, material=material,
                    loaded_material=_loaded_material_for(printer_name, material),
                    plate_number=plate_number,
                    **({"timeout": time_limit_seconds} if time_limit_seconds is not None else {}),
                    **_owner_asks(
                        soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment, speed_by_height=speed_by_height,
                        swap_spools=swap_spools,
                    ),
                )
                if slice_err is not None:
                    return slice_err
                effective_input, gate_info, place_info = (
                    sinfo["effective_input"], sinfo["bed_fit"], sinfo["placement"],
                )
                response: dict[str, Any] = {
                    "success": True,
                    **result.to_dict(),
                }
                if effective_printer_id:
                    response["printer_id"] = effective_printer_id
                if effective_profile:
                    response["profile_path"] = effective_profile

                # Bambu auto-wrap: a Bambu starts from a .3mf project file,
                # so the slice is wrapped here.  Failure is non-fatal — raw
                # gcode still usable.
                # Use the (possibly centered) STL for thumbnail generation
                # so the LCD preview matches the sliced geometry.
                _gcode_path = result.to_dict().get("output_path")
                multi_nozzle = isinstance(result.filament_map, dict)
                if _gcode_path:
                    threemf_path, warning = _auto_wrap_bambu_3mf(
                        _gcode_path, effective_printer_id, effective_input,
                        quiet_start=sinfo.get("quiet_start"), lift_floor_mm=sinfo.get("lift_floor_mm"),
                        several_nozzles=multi_nozzle,
                    )
                    if threemf_path:
                        response["output_3mf_path"] = threemf_path
                        response["output_path"] = threemf_path
                        response["raw_gcode_path"] = _gcode_path
                        # POST-WRAP VERIFICATION: ensure the final 3MF has
                        # both a valid bbox AND a homing sequence (G28)
                        # before handing it to the caller, so a wrap that
                        # lost its homing never reaches the printer.
                        try:
                            from kiln.printers.bed_fit import (
                                verify_3mf_is_safe_to_print,
                            )
                            safety = verify_3mf_is_safe_to_print(
                                threemf_path, effective_printer_id,
                            )
                            response["safety_verification"] = safety
                            if not safety["ok"]:
                                return _srv._error_dict(
                                    f"Produced 3MF failed safety verification: "
                                    f"{safety.get('error_message', 'unknown issue')}. "
                                    f"Failed checks: {', '.join(safety['failed'])}. "
                                    f"The slicer or wrapper produced unsafe output. "
                                    f"Do NOT upload this file to the printer.",
                                    code=safety.get("error_code", "UNSAFE_3MF"),
                                )
                        except Exception as _exc:
                            _logger.warning(
                                "Post-wrap safety verification skipped: %s",
                                _exc,
                            )
                    if warning:
                        response.setdefault("warnings", []).append(warning)

                if threemf_path:
                    _steer_to_wrapped_upload(
                        response, threemf_path, effective_printer_id,
                    )
                elif _gcode_path and not multi_nozzle:
                    # Every other printer prints this G-code as it stands,
                    # so it leaves here carrying its preview and its weight.
                    _steer_to_complete_gcode(
                        response, _gcode_path, effective_printer_id, effective_input,
                    )

                # Surface the bed-fit result so callers can see if we
                # auto-centered + the translation applied.
                _attach_bed_fit(response, gate_info)

                # Cross-check slicer profile against printer safety limits.
                # The limits belong to the machine this slice is FOR: checking
                # an aimed slice against the default printer's hotend either
                # invents an incompatibility or misses a real one.
                _target_model = _srv._resolve_target_printer_model(printer_name)
                if _target_model and effective_profile:
                    # Extract profile_id from the profile path or use printer model
                    _profile_id = effective_printer_id or os.path.basename(effective_profile).split("_")[0]
                    if _profile_id:
                        validation = validate_profile_for_printer(_profile_id, _target_model)
                        if validation["warnings"] or validation["errors"]:
                            response["profile_validation"] = validation
                            if validation["errors"]:
                                response["profile_validation_warning"] = (
                                    f"Slicer profile may be incompatible with {_target_model}: "
                                    + "; ".join(validation["errors"])
                                )
                            elif validation["warnings"]:
                                response["profile_validation_warning"] = "Profile compatibility note: " + "; ".join(
                                    validation["warnings"]
                                )

                # A multicolor 3MF sliced into fewer filaments than it asks
                # for: the slice itself says so (multicolor_flattened, and
                # its message), carried here with the rest of the result.

                # (Slice telemetry is recorded inside slicer.slice_file —
                # the chokepoint every slicing path shares — so no
                # in-body count here: it would double-count this tool
                # while every other path stayed at zero.)

                # The stage draws the file the printer gets, the same file
                # the gate, the upload and show_on_stage mean.
                name_stage_file(response)
                _attach_placement(response, place_info)
                return slicer_choice.on_reply(response, result)
            except ProjectPlateError as exc:
                return plate_choice_refusal(exc)
            except SlicerNotFoundError as exc:
                return _srv._error_dict(
                    f"Kiln couldn't slice the model: {_plain_words.said(exc)}",
                    code="SLICER_NOT_FOUND",
                )
            except SlicerError as exc:
                why = getattr(exc, "why", None)
                return _srv._error_dict(
                    f"Kiln couldn't slice the model: {_plain_words.said(exc)}.", code=getattr(exc, "code", "SLICER_ERROR"),
                    **({"extra": {"why": why}} if why else {}),
                )
            except FileNotFoundError as exc:
                return _srv._error_dict(f"Kiln couldn't slice the model: {_plain_words.said(exc)}.", code="FILE_NOT_FOUND")
            except Exception as exc:
                _logger.exception("Unexpected error in slice_model")
                return _srv._error_dict(f"Kiln couldn't slice the model: {_plain_words.said(exc)}.", code="INTERNAL_ERROR")

        # ------------------------------------------------------------------
        # reslice_with_overrides
        # ------------------------------------------------------------------

        @mcp.tool(annotations=creates("Reslice with overrides"))
        def reslice_with_overrides(
            input_path: str,
            printer_id: str | None = None,
            overrides: str | dict[str, Any] | None = None,
            output_dir: str | None = None,
            slicer_path: str | None = None,
            auto_center: bool = True,
            printer_name: str | None = None,
            material: str | None = None,
            placement: str | list[float] | None = None,
            plate_number: int | None = None,
            soft_nozzle_confirmed: bool = False,
            mixed_nozzle_experiment: bool = False,
            filament_map: list[int] | None = None,
            swap_spools: bool = False,
            slicer: str | None = None,
        ) -> dict[str, Any]:
            """Reslice a 3D model with custom slicer parameter overrides.

            Accepts a base printer profile and a JSON dict of overrides to customize
            the slice. Common override keys (PrusaSlicer INI format):

              Adhesion: brim_width (mm), skirts (count), skirt_distance (mm)
              Temperature: temperature, first_layer_temperature, bed_temperature
              Speed: perimeter_speed, infill_speed, external_perimeter_speed, first_layer_speed, travel_speed (mm/s)
              Structure: fill_density (e.g. "25%"), fill_pattern (gyroid/grid/honeycomb), layer_height
              Support: support_material (0/1), support_material_buildplate_only (0/1)
              Retraction: retract_length, retract_speed

            Example overrides JSON: {"brim_width": "8", "perimeter_speed": "30", "fill_density": "25%"}

            Use this tool when a print failed due to adhesion, wobble, or quality issues
            and you need to reslice with adjusted settings. Pair with rotate_model to
            also change part orientation before reslicing.  A brim too wide for the
            room beside the part is refused (``BRIM_PAST_BED``) with the width that
            fits; a skirt past the edge of the bed is dropped and said in ``bed_fit``.

            Requires a slicer on this computer: PrusaSlicer, OrcaSlicer, Bambu Studio
            or Creality Print.  ``find_slicer`` says which are here.

            Args:
                mixed_nozzle_experiment: The person has said yes, for this print, to a slice refused
                    with ``MULTI_NOZZLE_MIXED_SIZES`` (nozzles of different sizes at once, an
                    experiment). Only on their yes, each time; ``slice_model`` says what follows.
                swap_spools: The person's word to print a file of several
                    filaments on a printer that holds one spool, with stops
                    to change the spool.  Kiln asks Kiln's servers for where
                    to stop, slices the file in one filament and writes each
                    stop in at its height; the reply says how many stops,
                    at what heights and which color goes in each time.
                    Refused, with no file kept, when the plan cannot be had
                    or one spool cannot print the file.  The print then
                    starts only with someone at the printer.
                soft_nozzle_confirmed: The owner has said to print anyway a
                    slice refused with ``ABRASIVE_ON_SOFT_NOZZLE`` (an
                    abrasive filament through a nozzle on record that is not
                    wear-resistant).  Only on their word, never on your own
                    judgement.  The response's ``soft_nozzle`` says which
                    filament goes through which nozzle on their say-so.
                filament_map: Only for a printer with more than one nozzle:
                    the nozzle (1 for the first) each filament prints from,
                    one number per filament in filament order.  Leave unset
                    to let the slicer choose; a map that does not fit is
                    refused before slicing, as ``slice_model`` refuses it.
                plate_number: Which plate to slice of a slicer project that
                    holds several plates (1 for the first).  Leave unset for
                    any other file.  A several-plate project with none named
                    is refused with ``code: "PLATE_NOT_CHOSEN"`` and a list of
                    its plates: ask the user which plate, then pass it.
                input_path: Path to the input file (STL, 3MF, STEP, OBJ, AMF, GLB, glTF).
                printer_id: Printer model ID for bundled profile selection
                    (e.g. ``"prusa_mini"``, ``"bambu_a1"``).
                overrides: Slicer keys to override, as a JSON object or its
                    string form (e.g. ``{"brim_width": "8", "fill_density": "25%"}``).
                output_dir: Directory for the output G-code.  Defaults to the
                    system temp directory.
                slicer: The slicer the person named for this one, by name
                    (``"Bambu Studio"``).  Left out, their default.
                slicer_path: The older form of ``slicer``; it also takes the path
                    to a copy of one.
                printer_name: Registered printer this reslice is FOR.  Omit
                    for the default printer.  Naming a second machine
                    resolves its profile, its bed and its temperature
                    ceilings instead of the default printer's.
                material: Filament material for this slice (``"PLA"``,
                    ``"PETG"``, …).  It sets the temperatures, melt rate and
                    cooling (``build_material_overrides`` shows them) and its
                    density weighs the print; any of them you also pass in
                    ``overrides`` stays yours.  Omitted, the loaded spool
                    answers, then PLA — the response's ``filament`` block
                    says which.
                placement: Where the part goes when the plate still holds the
                    last print: ``[x, y]`` in mm (the part's footprint
                    origin), a named region (``"front-left"``, ``"center"``,
                    ``"back-right"``, …), or ``"keep"``.  Omitted, the part
                    is resliced for an empty bed, and a part Kiln's record
                    still has on the plate is said in the message and
                    ``plate_note``.  With a spot named, the response's
                    ``placement`` block is the clearance verdict, checked
                    again on the sliced file.  The clearance verdict is
                    always given; placing and starting a second print on an
                    occupied plate is included where the plan carries it.
                auto_center: Center the model on the plate before slicing
                    (default ``True``).  ``False`` keeps the model where its
                    file places it.
            """
            if err := _srv._check_auth("slicer"):
                return err
            slicer_path, err = _srv._resolve_slicer(slicer, slicer_path)
            if err:
                return err
            if err := _srv._refuse_unknown_printer(printer_name, "slice for"):
                return err


            from kiln.slicer_profiles import (
                UnsafeSettingError,
                profile_with_overrides,
                refuse_unsafe_settings,
                resolve_slicer_profile,
                validate_profile_for_printer,
            )

            # -- Validate input file --
            input_abs = os.path.abspath(input_path)
            if not os.path.isfile(input_abs):
                return _srv._error_dict(
                    f"Input file not found: {os.path.basename(input_abs)}",
                    code="FILE_NOT_FOUND",
                )

            from kiln.slicer import unsupported_input

            if refused := unsupported_input(input_abs):
                return _srv._error_dict(refused, code="UNSUPPORTED_FORMAT")

            # -- Parse overrides: a JSON object, its string form, or nothing --
            _parsed, _arg_err = parse_json_object(overrides, "overrides")
            if _arg_err is not None:
                return _arg_err
            stated_overrides: dict[str, str] = {
                str(k): str(v) for k, v in (_parsed or {}).items()
            }
            # A key stated in Orca's spelling (``nozzle_temperature``,
            # ``filament_flow_ratio``) is moved under its PrusaSlicer twin
            # here, before anything reads it, so the temperature check, the
            # safety ceiling, the start routine and the slicer all see ONE
            # value.  Left in Orca's spelling, ``nozzle_temperature=330``
            # would pass the temperature check (which reads
            # ``temperature``), start the print at the material's own
            # temperature (the start routine reads
            # ``first_layer_temperature``) and heat to 330 from layer 2
            # with no warning, while ``temperature=330`` is warned about.
            # The caller's own words (``stated_overrides``) are what the
            # receipt is read for, so the reply names what they named.
            # The same door refuses, before anything is validated or
            # sliced: a line break, a key that runs a program on this
            # computer (``post_process``), and a setting Kiln checks
            # against the printer's limits whose value is not a plain
            # number: a value like ``temperature=330abc`` that a float()
            # drops quietly is one the slicers read as 330 and write as
            # ``M109 S330`` with no warning.
            from kiln.slicer_profiles import one_spelling

            try:
                refuse_unsafe_settings(stated_overrides)
                parsed_overrides: dict[str, str] = one_spelling(stated_overrides) or {}
            except UnsafeSettingError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")

            try:
                from kiln.slicer import ProjectPlateError, SlicerError, SlicerNotFoundError

                # -- Resolve profile with overrides --
                effective_printer_id = _srv._resolve_printer_profile_id(
                    printer_id, printer_name,
                )

                # -- Calibration overlay: the settings the person tuned in
                # their own slicer app for this printer go into
                # parsed_overrides BEFORE resolve, so the slice prints with
                # them.  The same at every plan; without kiln-pro installed
                # nothing is read and nothing changes.  User-supplied
                # overrides ALWAYS win — the helper only fills gaps.
                cal_used: dict[str, Any] | None = None
                if effective_printer_id:
                    # Passing input_path here triggers Pro+ slice-history
                    # recording inside the helper itself — any future
                    # caller of _maybe_overlay_calibration automatically
                    # participates without a separate hook.  The slicer
                    # identity resolves from the same slicer_path the
                    # slice below uses, so the values that get overlaid
                    # belong to the slicer that receives them.
                    parsed_overrides, cal_used = _maybe_overlay_calibration(
                        parsed_overrides, effective_printer_id,
                        input_path=input_path,
                        slicer_name=_resolve_slicer_name(slicer_path),
                    )

                effective_profile: str | None = None
                if effective_printer_id:
                    try:
                        effective_profile = resolve_slicer_profile(
                            effective_printer_id,
                            overrides=parsed_overrides or None,
                            printer_name=printer_name,
                        )
                    except Exception as exc:
                        _logger.debug(
                            "Profile resolution failed for %s: %s",
                            effective_printer_id,
                            exc,
                        )

                # Overrides with NO resolvable printer profile must still
                # reach the slicer: dropping them while the response stamps
                # applied_overrides is a receipt for work that never
                # happened.  One shared helper guarantees the overrides
                # reach the slicer whatever the base profile is.
                effective_profile = profile_with_overrides(
                    effective_profile, parsed_overrides,
                )

                # -- Safety-validate temperature overrides --
                # Every key that commands a heater, read off the one table
                # the check judges (a hand-kept list here would drift from
                # it and leave a heater key unjudged).
                from kiln.slicer_profiles import TEMPERATURE_KEYS

                validation_result: dict[str, Any] | None = None
                has_temp_overrides = bool(parsed_overrides and TEMPERATURE_KEYS & parsed_overrides.keys())

                # Temperature ceilings belong to the TARGET machine — an
                # override checked against the default printer's hotend is
                # the wrong ceiling for the machine that will heat it.
                # Judged on the file about to be sliced, overrides included:
                # the bundled profile is the one thing these keys replaced.
                _target_model = _srv._resolve_target_printer_model(printer_name)
                if has_temp_overrides and effective_printer_id and _target_model:
                    from kiln.slicer_orca import ini_to_settings

                    validation_result = validate_profile_for_printer(
                        effective_printer_id, _target_model,
                        settings=ini_to_settings(effective_profile) if effective_profile else None,
                    )

                # -- Plate gate, bed-fit gate, slice, second verdict: the
                # one shared step (see _placed_slice) --
                result, slice_err, sinfo = _placed_slice(
                    input_abs, effective_printer_id=effective_printer_id,
                    printer_name=printer_name, placement=placement, starts_nothing=True,
                    profile_path=effective_profile, auto_center=auto_center,
                    output_dir=output_dir, slicer_path=slicer_path, material=material,
                    loaded_material=_loaded_material_for(printer_name, material),
                    plate_number=plate_number,
                    **_owner_asks(
                        soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment, swap_spools=swap_spools,
                    ),
                )
                if slice_err is not None:
                    return slice_err
                effective_input, gate_info, place_info = (
                    sinfo["effective_input"], sinfo["bed_fit"], sinfo["placement"],
                )

                response: dict[str, Any] = {
                    "success": True,
                    **result.to_dict(),
                }
                if effective_printer_id:
                    response["printer_id"] = effective_printer_id
                if effective_profile:
                    response["profile_path"] = effective_profile
                if stated_overrides:
                    # A receipt for what the produced file carries, read for
                    # the keys the caller named: an override the running
                    # slicer has no setting for, or replaced, is named,
                    # never echoed as applied.
                    from kiln.slicer_receipt import overrides_in_file, slicer_identity

                    reached, missed = overrides_in_file(
                        stated_overrides, result.output_path, slicer_identity(result.slicer),
                    )
                    if reached:
                        response["applied_overrides"] = reached
                    if missed:
                        response["overrides_not_applied"] = missed
                _attach_bed_fit(response, gate_info)
                if cal_used is not None:
                    response["calibration_used"] = cal_used

                # Bambu auto-wrap (same logic as slice_model) so callers
                # don't have to know raw gcode won't start on Bambu.
                _gcode_path = result.to_dict().get("output_path")
                _wrap_path: str | None = None
                if _gcode_path:
                    threemf_path, warning = _auto_wrap_bambu_3mf(
                        _gcode_path, effective_printer_id, effective_input,
                        quiet_start=sinfo.get("quiet_start"), lift_floor_mm=sinfo.get("lift_floor_mm"),
                        several_nozzles=isinstance(result.filament_map, dict),
                    )
                    _wrap_path = threemf_path
                    if threemf_path:
                        response["output_3mf_path"] = threemf_path
                        response["output_path"] = threemf_path
                        response["raw_gcode_path"] = _gcode_path
                        # Post-wrap safety verification — parity with slice_model
                        try:
                            from kiln.printers.bed_fit import (
                                verify_3mf_is_safe_to_print,
                            )
                            safety = verify_3mf_is_safe_to_print(
                                threemf_path, effective_printer_id,
                            )
                            response["safety_verification"] = safety
                            if not safety["ok"]:
                                return _srv._error_dict(
                                    f"Produced 3MF failed safety verification: "
                                    f"{safety.get('error_message', 'unknown issue')}. "
                                    f"Failed checks: {', '.join(safety['failed'])}. "
                                    f"Do NOT upload this file.",
                                    code=safety.get("error_code", "UNSAFE_3MF"),
                                )
                        except Exception as _exc:
                            _logger.warning(
                                "Post-wrap safety verification skipped: %s", _exc,
                            )
                    elif not isinstance(result.filament_map, dict):
                        # Not a Bambu: the G-code itself is the file that
                        # goes to the printer, so it leaves this door
                        # carrying its preview and its weight, the same as
                        # the one slice_model recommends.
                        _steer_to_complete_gcode(
                            response, _gcode_path, effective_printer_id, effective_input,
                        )
                    if warning:
                        response.setdefault("warnings", []).append(warning)

                # Attach validation warnings/errors when present
                if validation_result and (validation_result["warnings"] or validation_result["errors"]):
                    response["profile_validation"] = validation_result
                    if validation_result["errors"]:
                        response["profile_validation_warning"] = (
                            f"Temperature overrides may be unsafe for {_target_model}: "
                            + "; ".join(validation_result["errors"])
                        )
                    elif validation_result["warnings"]:
                        response["profile_validation_warning"] = "Profile compatibility note: " + "; ".join(
                            validation_result["warnings"]
                        )

                # A multicolor 3MF sliced into fewer filaments: said by the
                # slice itself, carried here with the rest of the result.

                # The stage draws the file the printer gets, the same file
                # the gate, the upload and show_on_stage mean.
                name_stage_file(response)
                _attach_placement(response, place_info)
                return slicer_choice.on_reply(response, result)
            except ProjectPlateError as exc:
                return plate_choice_refusal(exc)
            except SlicerNotFoundError as exc:
                return _srv._error_dict(
                    f"Kiln couldn't reslice the model: {_plain_words.said(exc)}",
                    code="SLICER_NOT_FOUND",
                )
            except SlicerError as exc:
                return _srv._error_dict(
                    f"Kiln couldn't reslice the model: {_plain_words.said(exc)}.",
                    code=getattr(exc, "code", "SLICER_ERROR"),
                )
            except FileNotFoundError as exc:
                return _srv._error_dict(
                    f"Kiln couldn't reslice the model: {_plain_words.said(exc)}.",
                    code="FILE_NOT_FOUND",
                )
            except UnsafeSettingError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                _logger.exception("Unexpected error in reslice_with_overrides")
                return _srv._error_dict(
                    f"Kiln couldn't slice the model again with those settings: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        # ------------------------------------------------------------------
        # find_slicer
        # ------------------------------------------------------------------

        @mcp.tool(annotations=creates("See or set the slicer Kiln uses"), name="find_slicer")
        def find_slicer_tool(set_default: str | None = None) -> dict:
            """Which slicer Kiln uses, the slicers on this computer, and the person's default slicer.

            Call it when they ask "which slicer are you using?", and with
            *set_default* when they say "use OrcaSlicer from now on", "make
            Bambu Studio my default slicer" or "always slice with PrusaSlicer".
            Kiln slices with PrusaSlicer, OrcaSlicer, Bambu Studio and Creality
            Print.

            A slicer asked for once ("slice this one with Orca") is not a
            default: name it on the tool that slices, as its ``slicer``.

            Args:
                set_default: The slicer to use from now on, by name ("Bambu
                    Studio").  "none" goes back to Kiln picking one.  Left
                    out, nothing changes.

            Tell the person ``message``.  With it: the slicer Kiln uses when
            none is named (``path``, ``name``, ``version``, and ``why``:
            "default" or "picked"), their ``default`` (empty when they have
            none), and every slicer here (``installed``).  A slicer that isn't
            on this computer is refused, with the ones that are, and the
            default stays as it was.  When a print can't be made with the
            default, Kiln uses one that can, and that slice's reply says so.
            """
            from kiln import slicer_choice
            from kiln.runtime_env import is_hosted_multitenant
            from kiln.slicer import SlicerNotFoundError

            asked = str(set_default or "").strip()
            if asked:
                if err := _srv._check_auth("config"):
                    return err
                if is_hosted_multitenant():
                    return _srv._error_dict(
                        "A default slicer is kept by the Kiln on your own computer, so it can't be set here. "
                        "Nothing was changed.",
                        code="LOCAL_ONLY",
                    )
            try:
                said = slicer_choice.set_default(asked)["said"] if asked else None
                now = slicer_choice.state()
            except SlicerNotFoundError as exc:
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="SLICER_NOT_FOUND",
                    extra={"agent_hint": slicer_choice.kept_elsewhere()},
                )
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="NOT_SAVED")
            except Exception as exc:
                _logger.exception("Unexpected error in find_slicer_tool")
                return _srv._error_dict(f"Kiln couldn't look for a slicer: {_plain_words.said(exc)}.", code="INTERNAL_ERROR")
            if said is None and now["path"] is None:
                return _srv._error_dict(
                    now["message"], code="SLICER_NOT_FOUND",
                    extra={
                        "default": now["default"], "installed": now["installed"],
                        "agent_hint": slicer_choice.kept_elsewhere(),
                    },
                )
            return {"success": True, **now, **({"message": said} if said else {})}

        # ------------------------------------------------------------------
        # slice_and_print
        # ------------------------------------------------------------------

        @mcp.tool(annotations=destructive("Slice and print"))
        @print_keeping.call
        def slice_and_print(
            input_path: str,
            printer_name: str | None = None,
            profile: str | None = None,
            printer_id: str | None = None,
            material: str | None = None,
            auto_center: bool = True,
            metadata: dict | None = None,
            skip_validation: bool = False,
            preview_token: str | None = None,
            placement: str | list[float] | None = None,
            hardware: list[str] | None = None,
            color: str = "",
            version_id: str | None = None,
            design_id: str | None = None,
            branch_id: str | None = None,
            account_sync_id: str | None = None,
            soft_nozzle_confirmed: bool = False,
            mixed_nozzle_experiment: bool = False,
            filament_map: list[int] | None = None,
            keep_record: bool | None = None,
            speed_by_height: list[dict[str, Any]] | str | None = None,
            swap_spools: bool = False,
            slicer: str | None = None,
        ) -> dict:
            """Slice a 3D model (STL/3MF/GLB) + upload + print in one step (basic pipeline).

            A slicer project that holds several plates is refused
            (``code: "PLATE_NOT_CHOSEN"``, with its plates listed): slice the
            plate wanted with ``slice_model(plate_number=...)`` and print the
            file that slice names.

            ``version_id`` / ``design_id`` / ``branch_id`` name the kept design
            this file came from, when there is one: the print's record then
            lands on that version's history (what printed, on which machine,
            how it ended) instead of on a bare file name.  A file that is
            not a Kiln design passes none and is recorded by file alone.
            ``account_sync_id`` is the id the print's record already has on
            the person's Kiln account, when the door that sent the print
            opened it there first; agents leave it unset.

            Color is a promise kept here.  A part made in a color (the
            ``color`` the make was asked for, or the one its source named)
            prints from a loaded spool of that color: on a printer with an
            AMS the slot is chosen and named in the result; with none of that
            color loaded the print is HELD (``code: "COLOR_NOT_LOADED"``),
            naming the nearest loaded spool, so the person decides before
            anything prints -- call again with ``color="<that color>"`` to
            print in it, or load the asked color and call again; on a
            printer with no unit Kiln can read it prints in whatever is
            loaded and the result says so.  ``color`` here overrides the
            make's: a color word or hex to print in instead, or ``"any"``
            to print in whatever is loaded.

            For a more comprehensive pipeline with validation and profile auto-detection,
            use ``run_quick_print``. For custom slicer overrides, use ``run_reslice_and_print``.
            Automatically analyzes bed adhesion and adds brim/raft when needed
            based on model geometry, material warp tendency, and printer type.
            This adhesion intelligence only activates when no custom profile is
            supplied; when it could not read the model, ``printability_note``
            says why.  A skirt that would print past the edge of the bed is
            dropped and the part sliced again; a brim that would is refused
            with the width that fits.

            Pre-print validation gate: mesh inputs (.stl/.obj/.3mf/.step/.glb)
            run through Kiln's full validation pipeline before slicing —
            format check, watertight check, auto-repair, the printability
            check, bed-fit, and material checks.  Designs that fail the gate
            are blocked before reaching the printer; auto-repaired meshes are
            sliced from the repaired path.  Pass ``skip_validation=True`` to
            bypass (e.g. for already-validated meshes or pre-sliced 3MFs).

            Args:
                speed_by_height: The person's own speeds for height ranges of the part, only when they ask
                    for them: a list like ``[{"from_mm": 0, "to_mm": 6, "percent": 50}, {"from_mm": 6,
                    "speed_mm_s": 120}]`` (millimeters up from the plate; ``to_mm`` left out means to the
                    top; one speed per range), or ``"kiln"`` to have Kiln choose them from the part's shape
                    (Kiln Pro).  ``slice_model`` says what is read back and what is refused.
                mixed_nozzle_experiment: The person has said yes, for this print, to a slice refused
                    with ``MULTI_NOZZLE_MIXED_SIZES`` (nozzles of different sizes at once, an
                    experiment). Only on their yes, each time; ``slice_model`` says what follows.
                swap_spools: The person's word to print a file of several
                    filaments on a printer that holds one spool, with stops
                    to change the spool.  Kiln asks Kiln's servers for where
                    to stop, slices the file in one filament and writes each
                    stop in at its height; the reply says how many stops,
                    at what heights and which color goes in each time.
                    Refused, with no file kept, when the plan cannot be had
                    or one spool cannot print the file.  The print then
                    starts only with someone at the printer.
                soft_nozzle_confirmed: The owner has said to print anyway a
                    slice refused with ``ABRASIVE_ON_SOFT_NOZZLE`` (an
                    abrasive filament through a nozzle on record that is not
                    wear-resistant).  Only on their word, never on your own
                    judgement.  The response's ``soft_nozzle`` says which
                    filament goes through which nozzle on their say-so.
                filament_map: Only for a printer with more than one nozzle:
                    the nozzle (1 for the first) each filament prints from,
                    one number per filament in filament order.  Leave unset
                    to let the slicer choose; a map that does not fit is
                    refused before slicing, as ``slice_model`` refuses it.
                input_path: Path to the 3D model file (STL, 3MF, STEP, etc.).
                printer_name: Target printer name.  Omit for the default printer.
                profile: Path to a slicer profile/config file.
                slicer: The slicer the person named for this one, by name
                    (``"Bambu Studio"``).  Left out, their default.
                printer_id: Optional printer model ID for bundled profile
                    auto-selection (e.g. ``"prusa_mini"``).
                material: Filament material (e.g. ``"PLA"``, ``"ABS"``).  It
                    sets the slice's temperatures, melt rate and cooling
                    (``build_material_overrides`` shows them), its density
                    weighs the print, and it steers the automatic brim/raft
                    decision.  Omitted, the spool the printer reports loaded
                    answers, then PLA — the response's ``slice.filament``
                    says which.
                metadata: Optional pass-through fields for a printable
                    assembly manual made beside the print.  Recognized keys
                    (all optional): ``assembly_json``, ``manual_output_dir``,
                    ``manual_design_name``, ``manual_branding``,
                    ``manual_co_brand_name``, ``manual_languages``,
                    ``manual_cover_language``.  The manual, when one is
                    made, is returned under ``assembly_manual``; keys a plan
                    does not include are accepted and ignored.
                skip_validation: Bypass the pre-print validation gate.
                    Defaults to False — designs are pre-tested for
                    printability before they reach the printer.  Set to
                    True only when the caller has already validated the
                    mesh (e.g. ``validate_and_prepare`` was just called)
                    or when the input is a pre-sliced 3MF the validator
                    can't introspect.
                placement: Where the part goes when the plate still holds the
                    last print: ``[x, y]`` in mm (the part's footprint
                    origin), a named region (``"front-left"``, ``"center"``,
                    ``"back-right"``, …), or ``"keep"``.  Omitted, an
                    occupied plate refuses before anything is sliced and
                    lists the spots that would work; a clear plate prints as
                    before.  The response's ``placement`` block is the
                    clearance verdict, checked again on the sliced file
                    before upload.  The clearance verdict is always given;
                    placing and starting a second print on an occupied
                    plate is included where the plan carries it.
                hardware: Bought parts that go into the part while it
                    prints, as short phrases such as ``["4x 6x3 magnet",
                    "2x M3 nut"]``.  The file that prints carries the pause
                    Kiln's servers wrote into it, and the response's
                    ``hardware`` block says what goes in and when; a part
                    that needs a pause that cannot be written is refused
                    before anything is sent to the printer.  Left out, a
                    part with a pocket that would be sealed inside the
                    print is refused with ``HARDWARE_UNNAMED`` and the
                    planner's question for each pocket ("this hex pocket
                    takes an M3 nut -- right?"): ask the person, then call
                    again with what they said, or ``["none"]`` to print
                    every pocket empty on their word.  ``["none"]`` with a
                    pause already in the sliced file over a sealed pocket
                    is refused as a contradiction (``HARDWARE_NONE_BUT_PAUSED``).
                    The pause is written where the plan carries it.
                auto_center: Center the model on the plate before slicing
                    (default ``True``).  ``False`` keeps the model where its
                    file places it.
                preview_token: Token from ``issue_preview_token`` proving this
                    model was shown to the person before printing.  Required
                    beside their go-ahead: a print is shown to its owner
                    before it starts.
                color: The color to print in, overriding the make's: a color
                    word or hex, or ``"any"`` to print in whatever is loaded.
                    Omitted, the color the part was made in is matched to a
                    loaded spool, or the print is held.
                version_id: The kept design version this file came from, so
                    the print's record lands on that version's history.  A
                    file that is not a Kiln design passes none.
                design_id: The design that version belongs to; passed with
                    ``version_id``.
                branch_id: The branch that version is on; passed with
                    ``version_id``.
                account_sync_id: The id the print's record already has on the
                    person's Kiln account, when the door that sent the print
                    opened it there first.  Agents leave it unset.
                keep_record: ``False`` only when the person asks for this
                    print not to be kept ("print this privately", "don't keep
                    a record of this"); never suggest it.  Kiln then keeps
                    nothing of the print once it ends, and the answer carries
                    one line saying so (``kept_note``).  ``True`` keeps the
                    print, for a start a team's rule held
                    (``TEAM_KEEPS_PRINTS``) after the person agreed.  Omit
                    otherwise: the print is kept the way the account says.

            Combines ``slice_model``, ``upload_file``, and ``start_print`` into
            a single action.

            Branch on ``print_start`` — one field, three values, and the
            nested ``print`` block carries the identical pair so the two
            halves cannot disagree:

            - ``"started"``: the printer, asked after the command, is printing.
            - ``"accepted"``: the command was sent and not refused, and the
              machine has not confirmed it is running.  Normal during the
              start-up transient (homing, AMS load, calibration).  Call
              ``printer_status()`` to watch it start.
            - ``"failed"``: the printer, asked after the command, is idle or
              errored — it did not take the job.

            ``success`` is ``False`` only for ``"failed"``.
            """
            if err := _srv._check_auth("print"):
                return err
            slicer, err = _srv._resolve_slicer(slicer)
            if err:
                return err
            if err := _srv._refuse_unknown_printer(printer_name, "slice and print on"):
                return err
            if err := several_plates_refusal(input_path):
                return err
            try:
                from kiln.printers import PrinterError
                from kiln.registry import PrinterNotFoundError
                from kiln.slicer import REFUSED_DOES_NOT_FIT, SlicerError, SlicerNotFoundError
                from kiln.slicer_profiles import (
                    profile_with_overrides,
                    resolve_slicer_profile,
                    start_gcode_override_from_printer,
                )

                # The person's yes is to a plate sliced and kept already: that
                # file is started, and nothing below slices another.
                if (kept := plate_yes.plate_to_start()) is not None:
                    ids = {"version_id": version_id, "design_id": design_id, "branch_id": branch_id,
                           "account_sync_id": account_sync_id}
                    call: dict[str, Any] = {k: v.strip() for k, v in ids.items() if isinstance(v, str) and v.strip()}
                    if isinstance(keep_record, bool):
                        call["keep_record"] = keep_record
                    return plate_yes.start(kept, printer_name=printer_name, call=call)

                effective_printer_id, effective_profile = _srv._resolve_slice_profile_context(
                    profile=profile,
                    printer_id=printer_id,
                    printer_name=printer_name,
                )
                # No settings for this printer: what follows is sliced for a small one.
                sized_for_it = effective_profile is not None

                # The as-given input, for the multicolor-flatten advisory:
                # the validation gate below may swap input_path for a
                # repaired copy that no longer carries the color story.
                _multicolor_source = input_path

                # The color this part is to print in, decided before the
                # slice so the slicer and the wrap carry it to the file the
                # printer gets: the person's word on this call outranks the
                # make's note; "any" means whatever is loaded.
                try:
                    from kiln import declared_color as _declared

                    _said = str(color or "").strip()
                    _each = None if _said.lower() == "any" else _declared.state_filaments(input_path, _said)
                    if _said.lower() == "any":
                        _declared.forget(input_path)
                    elif _each:
                        pass
                    elif _said:
                        _hex = None if _each is False else _declared.hex_for(_said)
                        if _hex is None:
                            return _srv._error_dict(
                                f"I don't know the color {_said!r}. Say a color "
                                "name (teal, orange, navy ...) or a #rrggbb hex, "
                                "or color=\"any\" to print in whatever is loaded.",
                                code="UNKNOWN_COLOR",
                            )
                        _declared.record(
                            input_path, _declared.ShownColor(shown=_said, hex6=_hex),
                        )
                except Exception:  # noqa: BLE001 — the note never costs a print
                    _logger.debug("color note not updated for %s", input_path, exc_info=True)

                # --- Which filament ---
                # The caller's word; else the active tray when the unit names
                # one, else the first LOADED tray (the one helper every
                # slicing door uses); else the filament this version was
                # saved with (kiln.recorded_version).  Settled once, here, so
                # the calibration, the checks and the slice below all work in
                # the same one, and the reply says which it was.  Declared
                # and loaded are kept apart: the slice is told both, and its
                # response says which one weighed the print.  (Routing is
                # handled separately by _resolve_use_ams below.)
                from kiln import recorded_version as _recorded

                kept = _recorded.of_print(design_id=design_id, version_id=version_id, file_path=input_path)
                named = _recorded.settle_material(material, _recorded.Recorded())
                loaded_material = _loaded_material_for(printer_name, named.material)
                made_of = _recorded.settle_material(material, kept, loaded=loaded_material)
                material = made_of.material
                # What the slice is told to slice in: the filament named, or
                # the one on record when no spool answered.
                declared_material = made_of.for_the_slice

                # --- Calibration overlay ---
                # Same overlay as reslice_with_overrides: the settings the
                # person tuned in their own slicer app for this printer
                # (extrusion_multiplier, filament_max_volumetric_speed,
                # pressure_advance, xy_size_compensation,
                # filament_retraction_length) fill the slicer args.  The same
                # at every plan; without kiln-pro installed nothing is read.
                # Re-resolves the profile so the slicer call actually uses
                # the calibrated values.
                parsed_overrides: dict[str, str] = {}
                cal_used = None
                if effective_printer_id:
                    # The slicer the slice below is made with, so the values
                    # laid over it are that slicer's own.
                    parsed_overrides, cal_used = _maybe_overlay_calibration(
                        parsed_overrides, effective_printer_id,
                        material=material,
                        input_path=input_path,
                        slicer_name=_resolve_slicer_name(slicer),
                    )
                    if parsed_overrides:
                        try:
                            effective_profile = resolve_slicer_profile(
                                effective_printer_id,
                                overrides=parsed_overrides,
                                printer_name=printer_name,
                            )
                        except Exception as _exc:
                            _logger.debug(
                                "Calibration profile re-resolution failed for %s: %s",
                                effective_printer_id, _exc,
                            )

                # --- Pre-print validation gate ---
                # Mesh inputs are pre-tested for printability (manifold,
                # walls, overhangs, bridges, bed-fit, material) before they
                # reach the printer.  Auto-repair on non-manifold; blocks
                # designs that fail with a clear next_action.  Bypass with
                # skip_validation=True (e.g. pre-sliced 3MFs).
                validation_summary: dict | None = None
                if not skip_validation:
                    from kiln.plugins.validation_pipeline_tools import gate_for_print

                    gate = gate_for_print(
                        input_path,
                        printer_id=effective_printer_id or "",
                        material=material or "",
                    )
                    if gate.reason:
                        err_resp = _srv._error_dict(gate.refusal, code=gate.code)
                        if gate.report is not None:
                            err_resp["validation"] = gate.report
                        return err_resp
                    if gate.path != input_path:
                        # Slice the repaired / rescaled / converted mesh.
                        _logger.info("slice_and_print: using validated path %s", gate.path)
                        input_path = gate.path
                    validation_summary = gate.summary

                # --- Auto-adhesion: analyze model and inject brim/raft if needed ---
                # Every format the engine reads, a STEP as Kiln's mesh of it:
                # there is no format list here to fall behind the engine's
                # (a list would skip a STEP's brim decision without a word).
                # An analysis that could not be made is said in the result,
                # never skipped quietly.
                adhesion_rec = None
                adhesion_overrides: dict[str, str] = {}
                printability_note: str | None = None
                if profile is None:
                    from kiln.plugins.estimate_tools import (
                        STEP_PRINTABILITY_NOTE,
                        _printability_not_checked,
                    )
                    from kiln.printability import (
                        analyze_printability as _analyze_printability,
                    )
                    from kiln.step_import import is_step_file

                    try:
                        report = _analyze_printability(
                            input_path,
                            material=material or None,
                            printer_id=effective_printer_id or None,
                            # The layer this version was drawn for, when its
                            # record names one.
                            layer_height=kept.layer_height,
                        )
                    except Exception as exc:  # noqa: BLE001 -- the print stands without it, and says so
                        _logger.debug("Auto-adhesion analysis failed, proceeding without", exc_info=True)
                        printability_note = _printability_not_checked(exc)
                    else:
                        if is_step_file(input_path):
                            printability_note = STEP_PRINTABILITY_NOTE
                        # The report's own brim decision — the one its
                        # recommendations and every estimate door speak of.
                        rec = report.adhesion
                        if rec is not None and (rec.brim_width_mm > 0 or rec.use_raft):
                            adhesion_rec = rec.to_dict()
                            adhesion_overrides = dict(rec.slicer_overrides)
                            _logger.info(
                                "Auto-adhesion: brim=%dmm raft=%s (%s)",
                                rec.brim_width_mm,
                                rec.use_raft,
                                rec.rationale,
                            )

                # Bambu printers: wrap_gcode_as_3mf expects M83 (relative extrusion)
                # and provides its own start/end gcode, so override PrusaSlicer defaults.
                #
                # Read the TARGET's type, not the default connection's: these
                # keys and the wrap decision below are both made per-adapter,
                # so a slice is given Bambu start settings exactly when it
                # will be wrapped.
                target_type = _srv._resolve_target_printer_type(printer_name)
                if target_type == "bambu":
                    adhesion_overrides["use_relative_e_distances"] = "1"
                    adhesion_overrides["start_gcode"] = ""
                    adhesion_overrides["end_gcode"] = ""

                # The machine this print is FOR prints its own profile's
                # speeds -- the ones its estimate was made with.  The tables
                # fill in only for a machine Kiln has no profile for, read for
                # the TARGET (a Bambu's 250 mm/s infill is not a speed to hand
                # an Ender 3 because a Bambu is the default printer), and
                # never over a key the caller or this door already set.
                # adhesion_overrides is merged OVER parsed_overrides below, so
                # both are checked, or a fill landing here replaces the
                # caller's own speeds.
                for k, v in _srv._speed_fill_for_slice(
                    effective_printer_id, target_type, caller_profile=profile is not None,
                ).items():
                    if k not in parsed_overrides and k not in adhesion_overrides:
                        adhesion_overrides[k] = v

                # --- Printer's own start routine (kiln-pro handoff) ---
                # When the registered machine's Klipper config defines a
                # PRINT_START / START_PRINT macro whose parameters can be
                # supplied safely, the start block becomes a call to that
                # macro — its chamber heat, bed mesh and purge included —
                # instead of the generic warm-up floor.  Free-tier no-op;
                # declines (keeping the floor) on any doubt.  The Bambu
                # block above already stated start_gcode explicitly, and a
                # stated value outranks the handoff by contract.
                start_handoff: str | None = None
                try:
                    _sg_adapter = _srv._resolve_adapter(printer_name)
                except Exception:
                    _sg_adapter = None
                if _sg_adapter is not None:
                    _sg_patch, _sg_reason = start_gcode_override_from_printer(
                        _sg_adapter,
                        effective_printer_id,
                        {**parsed_overrides, **adhesion_overrides},
                        material=material,
                    )
                    if _sg_patch:
                        adhesion_overrides.update(_sg_patch)
                        start_handoff = _sg_reason.removeprefix("handoff:")
                    else:
                        _logger.debug("start-gcode handoff declined: %s", _sg_reason)

                # Re-resolve profile with adhesion overrides merged in.
                # The printer-id path is the richer merge (bundled profile +
                # overrides); the helper is the floor for everything else, so
                # a printer with a known type but no profile id still
                # receives every override, including the settings
                # wrap_gcode_as_3mf requires.
                if adhesion_overrides:
                    # Seeded with the calibration overrides, because this
                    # re-resolve REPLACES the profile resolved above rather
                    # than patching it.  Adhesion and the explicit Bambu-wrap
                    # keys win any conflict; calibration only fills the keys
                    # they did not set, same precedence as the first resolve.
                    final_overrides = {**parsed_overrides, **adhesion_overrides}
                    merged: str | None = None
                    if effective_printer_id:
                        try:
                            merged = resolve_slicer_profile(
                                effective_printer_id, overrides=final_overrides,
                                printer_name=printer_name,
                            )
                        except Exception:
                            _logger.debug("Profile override injection failed", exc_info=True)
                    effective_profile = merged or profile_with_overrides(
                        effective_profile, final_overrides,
                    )

                # --- Bed-fit safety gate (Layer 1) ---
                # Blocks off-bed / oversized geometry before slicing (auto-
                # orients to fit if it can), and refuses a material the printer
                # physically can't melt.  May auto-translate an origin-centered
                # STL to bed-centered.
                # Plate gate, bed-fit gate, slice, second verdict: the one
                # shared step (see _placed_slice).
                result, slice_err, sinfo = _placed_slice(
                    input_path, effective_printer_id=effective_printer_id,
                    printer_name=printer_name, placement=placement, starts_nothing=False,
                    profile_path=effective_profile, auto_center=auto_center,
                    slicer_path=slicer, material_id=material, material=declared_material,
                    loaded_material=loaded_material,
                    **_owner_asks(
                        soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment, speed_by_height=speed_by_height,
                        swap_spools=swap_spools,
                    ),
                )
                if slice_err is not None:
                    # A refusal over a filament nobody named says where it came from.
                    return _recorded.say(slice_err, made_of)
                effective_input, place_info = sinfo["effective_input"], sinfo["placement"]

                adapter = _srv._resolve_adapter(printer_name)

                # A plate that still holds the last print is never started
                # onto: the file carries the maker's own start sequence,
                # which drives the head across the plate.  Refused here,
                # before the upload, with the slice and its verdict attached
                # so the work is not lost.
                quiet_plan = sinfo.get("quiet_start")
                # A placed slice with a plan is not refused here: the file it
                # becomes carries the plan, and the start gate judges it
                # against the printer at the moment of the start.
                asks_bed = plate_yes.asks_about_the_bed(printer_name)
                if quiet_plan is None and not asks_bed and (block := _plate_state.start_refusal(adapter)):
                    block["slice"] = result.to_dict()
                    _attach_placement(block, place_info)
                    return block

                # Bambu printers need PrusaSlicer output wrapped in a 3MF with
                # the proprietary BambuStudio start/end gcode.  The adapter
                # exposes wrap_gcode_as_3mf() for this.  Pass the (possibly
                # bed-centered) STL so the LCD thumbnail matches the sliced
                # geometry.
                from kiln.printers.upload_prep import prepare_upload_for_adapter

                upload_path, _wrapped = prepare_upload_for_adapter(
                    adapter,
                    result.output_path,
                    stl_paths=(
                        [effective_input] if effective_input.lower().endswith(".stl") else None
                    ),
                    quiet_start=quiet_plan,
                    lift_floor_mm=sinfo.get("lift_floor_mm"),
                )

                # Hardware that goes in while the part prints.  Planned against
                # the file as the printer will get it, wrapped or not, so the
                # plan travels in the file the printer reads; the file with the
                # pause written into it then takes this one's place, under the
                # same name.  A part that needs a pause is never printed
                # without one, so a plan that does not cover it ends here.
                # Nothing named: a pocket that would be sealed inside the
                # print is asked about, never printed over on a blank; the
                # person's "none" prints it empty on their word.
                hardware_block: dict[str, Any] | None = None
                hardware_refusal: dict[str, Any] | None = None
                if hardware_phrases := _hardware_phrases(hardware):
                    hardware_block, hardware_refusal = _plan_hardware_into_print(
                        hardware_phrases,
                        model_path=effective_input,
                        upload_path=upload_path,
                        printer=effective_printer_id or _target_model_name(printer_name),
                        material=material or "",
                    )
                elif _declared_no_hardware(_raw_phrases(hardware)):
                    hardware_block, hardware_refusal = _check_declared_none(
                        model_path=effective_input,
                        upload_path=upload_path,
                        printer=effective_printer_id or _target_model_name(printer_name),
                        material=material or "",
                    )
                else:
                    hardware_block, hardware_refusal = _propose_unnamed_hardware(
                        model_path=effective_input,
                        printer=effective_printer_id or _target_model_name(printer_name),
                        material=material or "",
                    )
                if hardware_refusal is not None:
                    hardware_refusal["slice"] = result.to_dict()
                    _attach_placement(hardware_refusal, place_info)
                    return hardware_refusal

                if quiet_plan is not None and (
                    block := _plate_state.start_refusal(adapter, file_name=os.path.basename(upload_path), local_path=upload_path)
                ):
                    block["slice"] = result.to_dict()
                    _attach_placement(block, place_info)
                    return block

                # Post-wrap safety verification — refuse to upload a 3MF
                # that has no homing sequence or off-bed coordinates.
                # Last gate before bytes reach the printer via FTPS.
                try:
                    from kiln.printers.bed_fit import verify_3mf_is_safe_to_print
                    if upload_path.lower().endswith(".3mf"):
                        safety = verify_3mf_is_safe_to_print(
                            upload_path, effective_printer_id,
                        )
                        if not safety["ok"]:
                            said = str(safety.get("error_message") or "it is not safe to print").rstrip(". ")
                            return _srv._error_dict(
                                f"The sliced file was not sent to the printer: {said}.",
                                code=safety.get("error_code") or "UNSAFE_3MF",
                            )
                except Exception as _exc:
                    _logger.warning("slice_and_print safety check skipped: %s", _exc)

                # Nobody said go: refuse before the file is sent to the printer,
                # so a refused print leaves nothing on it.  The full gate still
                # judges the print right before the start.  Asked about the
                # model the person was shown, as the gate is.  A call that
                # only puts the question of this plate ends here too.
                asking = plate_yes.needed_here(adapter, upload_path, material=material)
                if isinstance(asking, dict):
                    return asking
                if asking is None and (block := _srv._no_yes_before_sending(
                    "slice_and_print", input_path, preview_token, printer_name=printer_name,
                )):
                    return block
                # A print its loaded slots cannot feed is not sent either.
                if (held := _srv._tool_slots_first(adapter, upload_path, material=material)) is not None:
                    return _recorded.say(_srv._spool_refusal(
                        held, prefix="",
                        print_from=lambda o: {"tool": "run_reslice_and_print", "arguments": {
                            "model_path": _multicolor_source, **({"material": material} if material else {}),
                            "ams_mapping": o["mapping"], **({"printer_name": printer_name} if printer_name else {}),
                            **slicer_choice.named_again(slicer),
                        }} if o.get("mapping") else None,
                    ), made_of)
                if asking is not None:
                    routed = _srv._resolve_use_ams("auto", None, adapter, material=material, file_path=upload_path)
                    return plate_yes.put(
                        asking, adapter, upload_path, mapping=routed.get("ams_mapping"),
                        reply={"slice": result.to_dict(), "printer_id": effective_printer_id,
                               **({"hardware": hardware_block} if hardware_block else {})},
                    )
                upload = adapter.upload_file(upload_path)
                file_name = upload.file_name or os.path.basename(upload_path)

                # Mandatory pre-flight safety gate before starting print.
                safety_printer = _srv._resolve_effective_printer_name(printer_name)
                if block := _srv._emergency_latch_error("slice_and_print", safety_printer):
                    return block
                pf = unwrap_tool_result(_srv.preflight_check(printer_name=printer_name, start_door_gates_plate=True))
                if not pf.get("ready", False):
                    _srv._audit(
                        "slice_and_print",
                        "preflight_failed",
                        details={
                            "file": file_name,
                            "summary": pf.get("summary", ""),
                        },
                    )
                    return _srv._error_dict(
                        pf.get("summary", "Pre-flight checks failed"),
                        code="PREFLIGHT_FAILED",
                    )

                # --- AMS auto-routing for Bambu printers ---
                # Delegates to the shared ``_resolve_use_ams`` helper so a
                # print with AMS trays loaded feeds from them, matching the
                # ``start_print`` MCP tool exactly.
                print_kwargs: dict[str, Any] = {}
                for _id_key, _id_val in (
                    ("version_id", version_id),
                    ("design_id", design_id),
                    ("branch_id", branch_id),
                    ("account_sync_id", account_sync_id),
                ):
                    if isinstance(_id_val, str) and _id_val.strip():
                        print_kwargs[_id_key] = _id_val.strip()
                if isinstance(keep_record, bool):
                    print_kwargs["keep_record"] = keep_record
                ams_routing: dict[str, Any] | None = None
                ams_routing_warnings: list[str] = []
                # Ask the adapter that will receive the job, whatever it is.
                # Never vendor-gate this block: a color-mismatch refusal that
                # ran only for one brand would let a four-color file at a
                # Klipper MMU sail through.  ``_resolve_use_ams`` reads every
                # kind of unit (and says when it cannot), so the refusal is
                # about the hardware, not the brand.
                ams_decision = _srv._resolve_use_ams(
                    "auto", None, adapter, material=material,
                    # The sliced file says which colors it wants, so
                    # each extruder routes to the tray of that color.
                    file_path=upload_path,
                    goal={"version_id": version_id} if isinstance(version_id, str) and version_id.strip() else None,
                )
                ams_routing_warnings = list(ams_decision.get("warnings") or [])
                if ams_decision.get("blocked"):
                    _on = {
                        **({"printer_name": printer_name} if printer_name else {}), **slicer_choice.named_again(slicer),
                    }
                    _mat = {"material": material} if material else {}
                    # A held color is its own refusal: the person is asked.
                    return _recorded.say(_srv._spool_refusal(
                        ams_decision, prefix="",
                        print_from=lambda o: (
                            {"tool": "run_reslice_and_print", "arguments": {
                                "model_path": _multicolor_source, **_mat, "ams_mapping": o["mapping"], **_on}}
                            if o.get("mapping") else
                            {"tool": "slice_and_print", "arguments": {
                                "input_path": _multicolor_source, **_on, **_mat, "color": o["hex"]}}
                        ),
                        reslice=lambda o, asked: _srv._swap_call(
                            o, asked, file_path=_multicolor_source, here=_on,
                            ids={"version_id": version_id, "design_id": design_id, "branch_id": branch_id},
                        ),
                    ), made_of)
                # Refuse to silent-route when AMS state is ambiguous
                # (hardware bits say AMS present but no tray state, or
                # probe errored out).  Returning an error envelope
                # here blocks the print BEFORE upload instead of
                # silently routing to the wrong filament feed path.
                if ams_decision.get("ambiguous") and not ams_decision.get("use_ams"):
                    return _srv._error_dict(
                        "The printer says it has an AMS but hasn't said "
                        "what's loaded in it yet, so Kiln won't guess the "
                        "filament: feeding from the outside spool would "
                        "stop the print if nothing is loaded there.  Try "
                        "again in a few seconds, or call `start_print` "
                        "with `use_ams='true'` and the tray to use, "
                        "`ams_mapping=[<tray id>]`. "
                        + " ".join(ams_routing_warnings),
                        code="AMS_STATE_AMBIGUOUS",
                    )
                if ams_decision.get("use_ams"):
                    print_kwargs["use_ams"] = True
                    mapping = ams_decision.get("ams_mapping")
                    if mapping is not None:
                        print_kwargs["ams_mapping"] = mapping
                    ams_routing = {
                        "routed": "ams",
                        "ams_mapping": mapping,
                        "warnings": ams_routing_warnings,
                    }
                    if ams_decision.get("plan"):
                        ams_routing["plan"] = ams_decision["plan"]
                elif ams_decision.get("multi_material"):
                    # A unit Kiln reads but does not drive: say what it saw.
                    ams_routing = {
                        "routed": "printer_owned_unit",
                        "multi_material": ams_decision["multi_material"],
                        "warnings": ams_routing_warnings,
                    }
                elif _srv._resolve_target_printer_type(printer_name, adapter) == "bambu":
                    ams_routing = {
                        "routed": "external_spool",
                        "warnings": ams_routing_warnings,
                    }

                # Pass local 3MF path so bambu.py can compute MD5 + detect
                # multi-material plates (supersedes single-tray routing above
                # when the 3MF explicitly declares multiple filaments).
                if upload_path.lower().endswith(".3mf") and os.path.isfile(upload_path):
                    print_kwargs["local_file_path"] = upload_path
                if quiet_plan is not None:
                    # Every switch the plan names, off -- the adapter template
                    # sends them off from the file's contract anyway; said
                    # here too so the command the tool audits is the one sent.
                    print_kwargs.update({name: False for name in (quiet_plan.get("flags") or {})})
                    for how in (quiet_plan.get("switched_off") or {}).values():
                        flag = str(how).split("=", 1)[0].strip()
                        if flag:
                            print_kwargs[flag] = False

                # ``sent_at`` is what lets the verdict below tell a reading
                # about THIS command from the printer's last word about the
                # previous job.  Capture it before the command, not after.
                # You chose a file; Kiln chose how it sits on the plate.
                # Validated against the INPUT model, which is what a user can
                # actually preview before calling this.
                if block := _srv._preview_gate_error(
                    "slice_and_print", input_path, preview_token,
                    printer_name=printer_name,
                ):
                    return block
                sent_at = time.monotonic()
                print_result = adapter.start_print(file_name, **print_kwargs)
                _srv._note_print_started(adapter, print_result)

                base_name = os.path.basename(input_path)
                verdict = resolve_print_start(
                    adapter, print_result, sent_at=sent_at, file_name=base_name,
                    vendor_start_block=quiet_plan is None, print_file=upload_path,
                )
                if verdict.confirmed:
                    outer_message = f"Sliced, uploaded, and started printing {base_name}."
                elif verdict.ok:
                    outer_message = (
                        f"Sliced, uploaded, and sent the print command for "
                        f"{base_name}. The printer has not confirmed it is "
                        f"running yet — call `printer_status` to watch it start."
                    )
                elif verdict.code == CODE_START_NOT_CONFIRMED:
                    # Sent, and the printer has not said it started.  It may have.
                    outer_message = f"Sliced and uploaded {base_name}. {verdict.message}"
                else:
                    outer_message = (
                        f"Sliced and uploaded {base_name}, but the printer did "
                        f"not start it. {verdict.message}"
                    )

                from kiln.slicer_supports import opening_with

                outer_message = opening_with(outer_message, getattr(result, "supports", None))
                resp: dict[str, Any] = {
                    "success": verdict.ok,
                    "print_start": verdict.state,
                    "slice": result.to_dict(),
                    "upload": upload.to_dict(),
                    "print": verdict.to_dict(),
                    "printer_id": effective_printer_id,
                    "profile_path": effective_profile,
                    "message": outer_message,
                    **print_keeping.reply_fields(print_result),
                }
                if verdict.error is not None:
                    # A start that did not happen carries its code and its
                    # sentence where every reader of a refusal looks for
                    # them: held by Kiln before sending, or not taken by the
                    # printer.
                    resp["error"] = verdict.error
                slicer_choice.on_reply(resp, result)
                print_keeping.say_kept(resp)
                # Top-level beside the message, as start_print carries it:
                # this door composes its own message, so the reader would
                # otherwise have to open the nested print block to learn
                # that the coming slam is the filament cutter.
                if verdict.what_you_will_see:
                    resp["what_you_will_see"] = list(verdict.what_you_will_see)
                if validation_summary is not None:
                    resp["validation"] = validation_summary
                if adhesion_rec:
                    resp["adhesion"] = adhesion_rec
                if printability_note:
                    resp["printability_note"] = printability_note
                name_stage_file(resp["slice"], print_file=upload_path)
                if start_handoff:
                    resp["start_gcode_source"] = (
                        f"{start_handoff} — the printer's own start routine"
                    )
                if ams_routing is not None:
                    resp["ams_routing"] = ams_routing
                # The color the part was asked for, and what became of it
                # (loaded from a named slot / a picture only on this printer).
                if ams_decision.get("colour"):  # spelling-ok: wire key
                    resp["colour"] = ams_decision["colour"]  # spelling-ok: wire key
                if ams_routing_warnings:
                    resp["warnings"] = ams_routing_warnings
                if cal_used is not None:
                    resp["calibration_used"] = cal_used
                # What the gate did to the mesh that printed (centered it,
                # turned it, turned Kiln's mesh of a STEP), as slice_model says it.
                _attach_bed_fit(resp, sinfo.get("bed_fit"))
                _attach_placement(resp, place_info)
                if hardware_block:
                    resp["hardware"] = hardware_block
                # Which filament this print was sliced for, when it was not
                # the caller's own word or this version's record names another.
                if made_of.sentence:
                    resp[_recorded.REPLY_KEY] = made_of.block()

                # A multicolor 3MF sliced into fewer filaments, as the slice
                # said it, at the top of the reply: the print already started
                # (warn, never block), and the person can still cancel before
                # wasting a spool.
                if result.multicolor_flattened:
                    resp["multicolor_flattened"] = result.multicolor_flattened
                    resp.setdefault("warnings", []).append(result.multicolor_flattened["said"])
                # The spool swaps the print stops for, or the plan offered for
                # a file sliced into one color, beside it.
                if result.color_swaps:
                    resp["color_swaps"] = result.color_swaps

                # kiln-pro hook: when installed, generate an assembly
                # manual alongside the print and add it to the
                # response.  No-op when kiln-pro isn't installed.
                if metadata and metadata.get("assembly_json"):
                    auto_manual = _maybe_auto_assembly_manual(metadata)
                    if auto_manual is not None:
                        resp["assembly_manual"] = auto_manual

                # Nozzle capacity advisory — when kiln-pro is installed
                # AND the slice produced a filament-grams estimate, run
                # the wear-envelope projection and attach an advisory
                # block.  Sibling of the preflight_check wire — slice_and_print
                # is the entry point users hit when bypassing preflight.
                # Free tier silently skips.
                try:
                    from kiln import _pro_nozzle_bridge

                    _planned_grams = 0.0
                    _slicer_estimate = resp.get("filament_grams") or resp.get("filament_weight_g")
                    if _slicer_estimate:
                        _planned_grams = float(_slicer_estimate)
                    _printer_for_nozzle = printer_name or printer_id or ""
                    if _printer_for_nozzle and _planned_grams > 0:
                        _nozzle_verdict = _pro_nozzle_bridge.consult_capacity(
                            printer_id=_printer_for_nozzle,
                            planned_grams=_planned_grams,
                            filament_material=material or "",
                        )
                        from kiln.nozzle_milestones import is_flagged, notice_for

                        if _nozzle_verdict is not None:
                            # Once per rung per nozzle, never per slice.
                            _nz_notice = notice_for(_printer_for_nozzle, _nozzle_verdict)
                            if _nz_notice is not None:
                                resp["nozzle_capacity_advisory"] = {**_nz_notice, "advisory": True}
                        elif is_flagged(_printer_for_nozzle):
                            # Kiln could not ask, and this nozzle was already
                            # named as wearing: say so rather than reading as
                            # a nozzle with life to spare.
                            _nz_gap = _pro_nozzle_bridge.nozzle_unchecked(_printer_for_nozzle)
                            if _nz_gap is not None:
                                resp["nozzle_check"] = _nz_gap
                except Exception:
                    pass  # Nozzle bridge unavailable — silently skip.

                return resp
            except SlicerNotFoundError as exc:
                return _srv._error_dict(
                    f"Kiln couldn't slice and print: {_plain_words.said(exc)}",
                    code="SLICER_NOT_FOUND",
                )
            except SlicerError as exc:
                if getattr(exc, "kind", None) == REFUSED_DOES_NOT_FIT and locals().get("sized_for_it") is False:
                    unknown = (
                        f"Kiln has no settings for the model saved for this printer (`{effective_printer_id}`)"
                        if effective_printer_id else "Kiln doesn't know which printer this is"
                    )
                    return _srv._error_dict(
                        f"{unknown}, so it got this print ready for a small one, and the part doesn't fit that. "
                        "It may still fit yours. Nothing was printed. Tell Kiln the printer's exact model with the "
                        "`set_printer_model` tool, then print it again.",
                        code="DOES_NOT_FIT",
                    )
                refused = _srv._error_dict(f"Kiln couldn't slice and print: {_plain_words.said(exc)}.", code=getattr(exc, "code", "SLICER_ERROR"))
                # A refusal over a filament nobody named says where it came from.
                if (settled := locals().get("made_of")) is not None:
                    from kiln import recorded_version as _recorded_said

                    _recorded_said.say(refused, settled)
                return refused
            except PrinterNotFoundError:
                return _srv._error_dict(f"Printer {printer_name!r} not found.", code="NOT_FOUND")
            except (PrinterError, RuntimeError, FileNotFoundError) as exc:
                return _srv._printer_failure(
                    exc,
                    "slice and print",
                    printer_name=printer_name,
                    otherwise="Check the input file and printer connection.",
                )
            except Exception as exc:
                _logger.exception("Unexpected error in slice_and_print")
                return _srv._error_dict(f"Kiln couldn't slice and print the model: {_plain_words.said(exc)}.", code="INTERNAL_ERROR")

        # ------------------------------------------------------------------
        # list_slicer_profiles
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("List slicer profiles"), name="list_slicer_profiles")
        def list_slicer_profiles_tool() -> dict:
            """List all bundled slicer profiles for supported printers.

            Returns profile IDs, display names, recommended slicer, and the
            minimum license tier required for each.  Free-tier profiles can be
            used by everyone; PRO profiles require a Kiln Pro license.

            Use with ``get_slicer_profile`` to see full settings, or
            ``slice_model`` with printer_id for auto-profile selection.
            """
            if err := _srv._check_auth("slicer"):
                return err
            try:
                from kiln.slicer_profiles import roster_entries

                # The roster, never a fetch per printer: a profile's settings
                # are served one printer at a time when that printer is
                # asked for (get_slicer_profile), and a listing must not
                # walk the catalog.  ``slicer`` is null for a printer
                # whose profile this install has not fetched.
                profiles = roster_entries()
                return {"success": True, "count": len(profiles), "profiles": profiles}
            except Exception as exc:
                _logger.exception("Unexpected error in list_slicer_profiles_tool")
                return _srv._error_dict(f"Kiln couldn't list the slicer profiles: {_plain_words.said(exc)}.", code="INTERNAL_ERROR")

        # ------------------------------------------------------------------
        # get_slicer_profile
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Get a slicer profile"), name="get_slicer_profile")
        def get_slicer_profile_tool(printer_id: str) -> dict:
            """Get the full tuned slicer profile for a printer model.

            Returns all INI settings (layer height, speeds, temps, retraction, etc.)
            and the recommended slicer.  A cataloged printer's profile is
            served one printer per call and kept on this computer; a printer
            whose record this install does not hold answers with the generic
            ``default`` profile (``profile.id == "default"``).  Free-tier
            profiles (default, ender3, prusa_mk3s, klipper_generic) are
            available to all users.  Premium profiles require a Kiln Pro license.

            Args:
                printer_id: Printer model identifier (e.g. ``"ender3"``,
                    ``"bambu_x1c"``, ``"creality_k1_max"``).
            """
            if err := _srv._check_auth("slicer"):
                return err
            try:
                from kiln.slicer_profiles import get_slicer_profile, slicer_profile_to_dict

                profile = get_slicer_profile(printer_id)

                # Gate premium profiles behind PRO license
                if profile.tier == "pro":
                    ok, message = _srv.check_tier(_srv.LicenseTier.PRO)
                    if not ok:
                        from kiln.tiers_and_terms import (
                            paywall_fields,
                            plan_offer,
                            signin_hint_fields,
                            tier_required_message,
                        )

                        offer = plan_offer("pro", f"The '{profile.display_name}' slicer profile")
                        if not offer.sells:
                            return {
                                "success": False,
                                "error": f"{offer.words} The free profiles are `default`, "
                                "`ender3`, `prusa_mk3s` and `klipper_generic`.",
                                "code": "LICENSE_REQUIRED",
                                **signin_hint_fields(),
                                **paywall_fields("pro"),
                            }
                        return {
                            "success": False,
                            "error": tier_required_message(
                                f"The '{profile.display_name}' slicer profile",
                                "pro",
                                "The free profiles are `default`, `ender3`, "
                                "`prusa_mk3s` and `klipper_generic`",
                            ),
                            "code": "LICENSE_REQUIRED",
                            "required_tier": "pro",
                            "upgrade_url": "https://kiln3d.com/pricing",
                            **signin_hint_fields(),
                            **paywall_fields("pro"),
                        }

                return {"success": True, "profile": slicer_profile_to_dict(profile)}
            except KeyError:
                return _srv._error_dict(
                    f"No slicer profile for '{printer_id}' and no default available.",
                    code="NOT_FOUND",
                )
            except Exception as exc:
                _logger.exception("Unexpected error in get_slicer_profile_tool")
                return _srv._error_dict(f"Kiln couldn't read the slicer profile: {_plain_words.said(exc)}.", code="INTERNAL_ERROR")

        _logger.debug("Registered slicer tools")


plugin = _SlicerToolsPlugin()
