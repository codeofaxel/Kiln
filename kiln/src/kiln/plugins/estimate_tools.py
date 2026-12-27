"""Estimation tools plugin — cost, time, progress, and material estimates.

Provides MCP tools for estimating print costs, time, progress, and
material usage.  Includes ``slice_and_estimate`` (slice + report without
printing) and four tools extracted from ``server.py``:

- ``estimate_cost`` — filament + electricity cost from G-code
- ``estimate_print_time`` — time/filament from model or G-code
- ``estimate_material_cost`` — material weight/cost from mesh geometry
- ``estimate_print_progress`` — phase-aware progress prediction

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` —
no manual imports needed.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from kiln import plain_words as _plain_words
from kiln import slicer_choice
from kiln.cost_estimator import PRINTER_WATTS, USD_PER_KWH
from kiln.named_plastic import or_assumed, say_when_assumed
from kiln.tool_annotations import read_only

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

#: What an estimate says about its printability block when the analysis ran
#: on Kiln's mesh of a CAD file rather than on the file itself.
STEP_PRINTABILITY_NOTE = "Printability and the brim decision were read from Kiln's mesh of this STEP file."


def _printability_not_checked(exc: Exception) -> str:
    """The sentence an estimate carries when the printability analysis could
    not be made, with the engine's own reason: a CAD file this machine cannot
    convert, a format the engine does not read, a mesh it could not parse.

    An estimate still stands without the analysis, so the door does not
    refuse -- but it says so, because a result with no score and no brim
    decision would otherwise read the same as one with nothing to report.
    """
    return f"Printability and the brim decision were not checked: {' '.join(str(exc).split())}"


def _format_time(seconds: int | None) -> str:
    """Convert seconds to a human-readable duration string.

    Args:
        seconds: Duration in seconds, or ``None``.

    Returns:
        A string like ``"1h 30m"``, ``"45m"``, or ``"unknown"``.
    """
    if seconds is None:
        return "unknown"
    hours, remainder = divmod(seconds, 3600)
    minutes = remainder // 60
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


# ---------------------------------------------------------------------------
# The estimate's slice: never refused because of the plate
# ---------------------------------------------------------------------------

#: What an estimate says when the plate still holds the last print and the
#: part could not be placed beside it: the number is real, for the part on an
#: empty plate.
EMPTY_PLATE_ESTIMATE_NOTE = (
    "The plate still holds the last print, so this is the estimate for the part on an empty plate."
)


def _with_learned_time(response: dict[str, Any], printer_id: str | None) -> dict[str, Any]:
    """*response* with ``learned_time`` when the only printer Kiln knows of
    (of *printer_id*'s model, when one was named) has timed prints: the
    slicer's time as that printer really prints it."""
    from kiln.learned_print_time import attach_learned_time

    attach_learned_time(response, printer_model=printer_id or None)
    return response


def _estimate_slice(input_path: str, **kwargs: Any) -> tuple[Any, dict | None, dict[str, Any]]:
    """The shared slice step for a door that only estimates.

    An estimate never refuses because of the plate.  The plate gate exists
    because a file sliced onto an occupied plate would be started onto it,
    and an estimate is started onto nothing.  So: slice through the shared
    step as usual -- a safe named spot still gives the estimate of the part
    THERE -- and when the step refuses because the plate is occupied, slice
    again without the plate gate and say, in ``info["plate_note"]``, that
    this is the part on an empty plate.  Every other refusal stands: a part
    that does not fit the bed (on a door that checks it), and a placement
    argument that cannot be read, are the caller's to hear about.

    The one caller of the shared step allowed to switch the plate gate off;
    a test holds that to this function, so a door that prints cannot borrow it.
    """
    from kiln.plugins.slicer_tools import _placed_slice

    # Stated false: this function answers an occupied plate itself, below,
    # with the estimate's own note.
    result, err, info = _placed_slice(input_path, finish=False, starts_nothing=False, **kwargs)
    placement_info = info.get("placement") if isinstance(info, dict) else None
    code = (err.get("error") or {}).get("code") if isinstance(err, dict) else None
    # Judged by the refusal's own code, never by which gate ran last: the
    # second verdict on the sliced file refuses AFTER the bed-fit gate has
    # run, and is still the plate's refusal.  A placement argument that
    # cannot be read refuses before the record is read, so it never carries
    # an occupied plate and stands.
    plate_refused = (
        isinstance(code, str)
        and code.startswith("PLACEMENT_")
        and isinstance(placement_info, dict)
        and placement_info.get("plate") == "occupied"
    )
    if not plate_refused:
        return result, err, info
    result, err, info = _placed_slice(input_path, plate_gate=False, finish=False, starts_nothing=False, **kwargs)
    if err is None:
        info["plate_note"] = EMPTY_PLATE_ESTIMATE_NOTE
    return result, err, info


# ---------------------------------------------------------------------------
# Plugin class
# ---------------------------------------------------------------------------


class _EstimateToolsPlugin:
    """Estimation tools — cost, time, progress, material, slice-and-estimate.

    Tools:
        - slice_and_estimate
        - estimate_cost
        - estimate_print_time
        - estimate_material_cost
        - estimate_print_progress
        - estimate_before_design
        - list_multi_material_addons
    """

    @property
    def name(self) -> str:
        return "estimate_tools"

    @property
    def description(self) -> str:
        return "Cost, time, progress, material, and slice-and-estimate tools"

    def register(self, mcp: Any) -> None:
        """Register estimate tools with the MCP server."""

        @mcp.tool(annotations=read_only("Slice and estimate"))
        def slice_and_estimate(
            input_path: str,
            printer_id: str | None = None,
            profile: str | None = None,
            material: str | None = None,
            printer_name: str | None = None,
            placement: str | list[float] | None = None,
            plate_number: int | None = None,
            soft_nozzle_confirmed: bool = False,
            mixed_nozzle_experiment: bool = False,
            filament_map: list[int] | None = None,
            speed_by_height: list[dict[str, Any]] | str | None = None,
            slicer: str | None = None,
        ) -> dict:
            """Primary estimation tool — slice a 3D model and return time, filament, cost, and printability analysis.

            For G-code files (already sliced), use ``estimate_cost`` instead.
            For quick volume-based estimates without slicing, use ``estimate_material_cost``.

            Slices the model using PrusaSlicer or OrcaSlicer, parses the
            output G-code for time and filament metadata, runs printability
            analysis on the file as it was sliced (a STEP file as Kiln's
            mesh of it), and returns adhesion recommendations — all without
            uploading or starting a print.  When the analysis could not be
            made, ``printability`` is null and ``printability_note`` says
            why.

            Use this tool to answer "how long will this take?" or "how much
            filament will I use?" before committing to a print job.

            Args:
                speed_by_height: The person's own speeds for height ranges of the part, only when they ask
                    for them: a list like ``[{"from_mm": 0, "to_mm": 6, "percent": 50}, {"from_mm": 6,
                    "speed_mm_s": 120}]`` (millimeters up from the plate; ``to_mm`` left out means to the
                    top; one speed per range), or ``"kiln"`` to have Kiln choose them from the part's shape
                    (Kiln Pro).  ``slice_model`` says what is read back and what is refused.
                mixed_nozzle_experiment: The person has said yes, for this print, to a slice refused
                    with ``MULTI_NOZZLE_MIXED_SIZES`` (nozzles of different sizes at once, an
                    experiment). Only on their yes, each time; ``slice_model`` says what follows.
                soft_nozzle_confirmed: The owner has said to print anyway a
                    slice refused with ``ABRASIVE_ON_SOFT_NOZZLE`` (an
                    abrasive filament through a nozzle on record that is not
                    wear-resistant).  Only on their word, never on your own
                    judgement.
                filament_map: Only for a printer with more than one nozzle:
                    the nozzle (1 for the first) each filament prints from,
                    one number per filament in filament order.  Leave unset
                    to let the slicer choose; a map that does not fit is
                    refused before slicing, as ``slice_model`` refuses it.
                plate_number: Which plate to estimate of a slicer project that
                    holds several plates (1 for the first).  Leave unset for
                    any other file.  A several-plate project with none named
                    is refused with ``code: "PLATE_NOT_CHOSEN"`` and a list of
                    its plates: ask the user which plate, then pass it.
                input_path: Path to the input file (STL, OBJ, 3MF, STEP, AMF, GLB, glTF).
                printer_id: Optional printer model ID for bundled profile
                    auto-selection (e.g. ``"bambu_a1"``, ``"prusa_mini"``).
                profile: Path to a slicer profile/config file (.ini or .json).
                    Takes precedence over ``printer_id`` auto-selection.
                slicer: The slicer the person named for this one, by name
                    (``"Bambu Studio"``).  Left out, their default.
                material: Filament material (e.g. ``"PLA"``, ``"PETG"``,
                    ``"TPU"``).  The slice is set for it -- temperatures,
                    melt rate and cooling -- so the time is the time THIS
                    material takes (a TPU part is far slower than the same
                    part in PLA), and its density gives the weight.
                    Left out, Kiln assumes PLA and says so (``plastic``).
                printer_name: Registered printer this estimate is FOR.  Omit
                    for the default printer.  An estimate is only as true as
                    the profile behind it, so naming a second machine costs
                    the job on that machine rather than on the default.
                placement: Where the part goes when the plate still holds the
                    last print: ``[x, y]`` in mm (the part's footprint
                    origin), a named region (``"front-left"``, ``"center"``,
                    ``"back-right"``, …), or ``"keep"``.  An estimate never
                    refuses because of the plate: when the plate still holds
                    the last print and no safe spot is named, the estimate is
                    for the part on an empty plate and ``plate_note`` says
                    so.  Where a named spot is safe, the estimate is of the
                    part there, with the clearance verdict in ``placement``.
            """
            import kiln.server as _srv
            named_material, material = material, or_assumed(material)
            if err := _srv._check_auth("slicer"):
                return err
            slicer, err = _srv._resolve_slicer(slicer)
            if err:
                return err
            if err := _srv._refuse_unknown_printer(printer_name, "estimate for"):
                return err

            from kiln.gcode_metadata import extract_metadata
            from kiln.plugins.slicer_tools import plate_choice_refusal
            from kiln.printability import analyze_printability
            from kiln.slicer import ProjectPlateError, SlicerError, SlicerNotFoundError, owner_asks

            try:
                # 1. Resolve the slicer profile
                effective_printer_id, effective_profile = _srv._resolve_slice_profile_context(
                    profile=profile,
                    printer_id=printer_id,
                    printer_name=printer_name,
                )

                # 2. Bed-fit gate, then slice.  Without the gate an oversized
                # part reaches the slicer and comes back as an opaque "output
                # file was not created", where slice_model says EXCEEDS_BED
                # with the dimensions.  Same
                # helper, same refusal shape, so the two doors cannot differ.
                from kiln.plugins.slicer_tools import _attach_bed_fit, _attach_placement

                # The same shared step as the slice doors, so an estimate is
                # of the part where it will actually print -- but it never
                # refuses because of the plate (_estimate_slice).  The slicer
                # weighs the print with this material's density
                # (kiln.slicer_filament), so the estimate's grams are its own.
                result, slice_err, sinfo = _estimate_slice(
                    input_path, effective_printer_id=effective_printer_id,
                    printer_name=printer_name, placement=placement,
                    profile_path=effective_profile, auto_center=True,
                    slicer_path=slicer, material=material, plate_number=plate_number,
                    **owner_asks(
                        soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment, speed_by_height=speed_by_height,
                    ),
                )
                if slice_err is not None:
                    return slice_err
                place_info = sinfo["placement"]

                # 3. Parse gcode metadata
                meta = None
                if result.output_path and os.path.isfile(result.output_path):
                    try:
                        meta = extract_metadata(result.output_path)
                    except Exception as exc:
                        _logger.debug("Could not extract gcode metadata: %s", exc)

                # 4. Build estimate dict.  The grams are the slicer's own
                # (it was handed this material's density and wrote them);
                # only a file with no such line falls back to length x the
                # cross-section x the density the slice was told about --
                # never a fixed PLA constant beside a block that says PETG.
                from kiln.slicer_filament import SliceFilament

                resolved = getattr(result, "filament", None)
                mat_upper = (
                    resolved.material if isinstance(resolved, SliceFilament)
                    else material.upper()
                )
                filament_mm = meta.filament_used_mm if meta else None
                filament_g: float | None = None
                # Where the grams came from, in the cost estimator's words,
                # so they read apart from the printability block's
                # mesh-volume estimate beside them.
                filament_source: str | None = None
                slicer_grams: float | None = None
                if result.output_path and os.path.isfile(result.output_path):
                    from kiln.slicer import _parse_gcode_estimates

                    slicer_grams = _parse_gcode_estimates(result.output_path).get("filament_weight_g")
                if slicer_grams:
                    filament_g = round(float(slicer_grams), 2)
                    filament_source = "slicer_header"
                elif filament_mm is not None:
                    filament_source = "slicer_length_x_density"
                    import math as _math

                    fil = getattr(result, "filament", None)
                    known = isinstance(fil, SliceFilament)
                    diameter = fil.diameter_mm if known else 1.75
                    if known:
                        density = fil.density_g_per_cm3
                    else:
                        from kiln.cost_estimator import BUILTIN_MATERIALS, DEFAULT_MATERIAL, resolve_material

                        density = (resolve_material(material) or BUILTIN_MATERIALS[DEFAULT_MATERIAL]).density_g_per_cm3
                    filament_g = round(filament_mm * _math.pi * (diameter / 2) ** 2 * density / 1000.0, 2)

                time_sec = meta.estimated_time_seconds if meta else None
                time_human = _format_time(time_sec)
                slicer_name = (meta.slicer if meta and meta.slicer else None) or result.slicer

                estimate: dict[str, Any] = {
                    "estimated_time_seconds": time_sec,
                    "estimated_time_human": time_human,
                    "filament_used_mm": filament_mm,
                    "filament_used_grams": filament_g,
                    "filament_source": filament_source,
                    "material": mat_upper,
                    "slicer": slicer_name,
                }
                if isinstance(getattr(result, "filament", None), SliceFilament):
                    estimate["filament"] = result.filament.to_dict()
                # The slicer's time as this printer really prints it, from
                # its own prints (kiln.learned_print_time).
                from kiln.learned_print_time import learned_time

                learned = learned_time(
                    time_sec, printer_name, printer_model=effective_printer_id or printer_id or None,
                )
                if learned:
                    estimate["learned_time"] = learned

                # 5. Printability analysis, of the file that was SLICED: the
                # bed-fit gate may have turned the part to fit, and the brim
                # decision has to be for the face that is on the bed.  The
                # engine reads every mesh format and takes a CAD file as
                # Kiln's mesh of it, so there is no format list here to fall
                # behind it.  An analysis that could not be made is said in
                # the result (``printability_note``), never skipped quietly.
                from kiln.step_import import is_step_file

                analyzed_path = sinfo.get("effective_input") or input_path
                printability_dict: dict[str, Any] | None = None
                verdict_key: str | None = None
                verdict_text: str | None = None
                verdict_keys: dict[str, str | None] = {
                    "printability_verdict": None, "printability_verdict_text": None,
                }
                adhesion_dict: dict[str, Any] | None = None
                adhesion_rationale: str | None = None
                brim_said = False
                printability_note: str | None = None
                printability_checked = False

                try:
                    # The printer and filament this estimate is FOR, so
                    # the report, its brim decision and the slice agree.
                    report = analyze_printability(
                        analyzed_path,
                        material=mat_upper,
                        printer_id=effective_printer_id or printer_id or None,
                    )
                    printability_dict = report.to_dict()
                    printability_checked = True
                    from kiln.printability import footing as _footing
                    from kiln.printability import verdict_block as _verdict_block

                    verdict_keys = dict(_verdict_block(report))
                    verdict_key = verdict_keys["printability_verdict"]
                    verdict_text = verdict_keys["printability_verdict_text"]
                    # A verdict that names how the part must be held down
                    # has said the brim decision; it is not said twice.
                    held_down = _footing(report)
                    brim_said = bool(held_down) and held_down in (verdict_text or "")
                    if is_step_file(analyzed_path):
                        printability_note = STEP_PRINTABILITY_NOTE

                    # 6. Adhesion: the report's own decision, the one
                    # every brim sentence in the response comes from.
                    if report.adhesion is not None:
                        adhesion_dict = report.adhesion.to_dict()
                        adhesion_rationale = report.adhesion.rationale
                except Exception as exc:  # noqa: BLE001 -- the estimate stands without it, and says so
                    _logger.debug("Printability/adhesion analysis failed: %s", exc)
                    if not printability_checked:
                        printability_note = _printability_not_checked(exc)

                # 7. Build human-readable summary message
                parts: list[str] = [f"Estimated {time_human}"]
                if filament_g is not None:
                    parts[0] += f", {filament_g}g {mat_upper}"
                if learned and learned["learned"]:
                    parts[0] = learned["said"].rstrip(".")
                    if filament_g is not None:
                        parts.insert(1, f"Uses {filament_g}g {mat_upper}")
                # The verdict, never the score: the score is in the report
                # for comparing versions of a part.
                if verdict_text:
                    parts.append(verdict_text)
                if adhesion_rationale and not brim_said:
                    parts.append(adhesion_rationale)
                if not printability_checked:
                    parts.append("Printability and the brim decision were not checked")
                # Each part is a sentence; one that already ends in a period
                # must not end in two.
                message = ". ".join(part.rstrip(".") for part in parts) + "."

                # 8. Assemble response
                response: dict[str, Any] = {
                    "success": True,
                    "slice": result.to_dict(),
                    "estimate": estimate,
                    "printability": printability_dict,
                    # The one printability answer (kiln.printability.verdict);
                    # None when the check could not run.
                    "verdict": verdict_key,
                    **verdict_keys,
                    "adhesion": adhesion_dict,
                    "printer_id": effective_printer_id,
                    "profile_path": effective_profile,
                    "message": message,
                }
                if printability_note:
                    response["printability_note"] = printability_note
                # A part the gate turned or moved to fit is estimated as it
                # was sliced; the block says so, as on the slice doors.
                _attach_bed_fit(response, sinfo.get("bed_fit"))
                _attach_placement(response, place_info)
                if sinfo.get("plate_note"):
                    # In the summary as well as beside it: the summary is what
                    # gets read, and a number without its caveat is a number
                    # someone will plan a plate around.
                    response["plate_note"] = sinfo["plate_note"]
                    response["message"] = f"{message} {sinfo['plate_note']}"
                slicer_choice.on_reply(response, result)
                return say_when_assumed(named_material, response)

            except ProjectPlateError as exc:
                return plate_choice_refusal(exc)
            except SlicerNotFoundError as exc:
                return _srv._error_dict(
                    f"Kiln couldn't slice the model: {_plain_words.said(exc)}",
                    code="SLICER_NOT_FOUND",
                )
            except SlicerError as exc:
                # The slicer's refusal is not the whole answer: Kiln's own
                # check may already say why the part does not print (a cone
                # on its tip: "no extrusions in the first layer" from the
                # slicer, "almost nothing touches the bed" from the check).
                # The reply carries the verdict, and leads with it when it
                # is a stop or a check, so the stderr line never stands
                # alone.  Said once: a part the check calls ready keeps the
                # slicer's words as the message.
                failed = _srv._error_dict(
                    f"Kiln couldn't slice the model: {_plain_words.said(exc)}.",
                    code=getattr(exc, "code", "SLICER_ERROR"),
                )
                try:
                    from kiln.printability import PRINTS, verdict_block

                    said = verdict_block(analyze_printability(input_path, material=material))
                except Exception:  # noqa: BLE001 -- the slicer's answer stands without it
                    return failed
                failed.update(said)
                if said["printability_verdict"] not in PRINTS:
                    failed["error"]["message"] = (
                        f"{said['printability_verdict_text']} {failed['error']['message']}"
                    )
                return failed
            except FileNotFoundError as exc:
                return _srv._error_dict(
                    f"Kiln couldn't slice the model: {_plain_words.said(exc)}.",
                    code="FILE_NOT_FOUND",
                )
            except Exception as exc:
                _logger.exception("Unexpected error in slice_and_estimate")
                return _srv._error_dict(
                    f"Kiln couldn't slice and estimate the model: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        # ------------------------------------------------------------------
        # estimate_cost
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Estimate G-code cost"))
        def estimate_cost(
            file_path: str,
            material: str = "",
            electricity_rate: float = USD_PER_KWH,
            printer_wattage: float = PRINTER_WATTS,
            printer_id: str = "",
            plate_number: int | None = None,
        ) -> dict:
            """Estimate the cost of a print job from a G-code file (already-sliced only).

            For STL/OBJ files, use ``slice_and_estimate`` instead — it slices
            and estimates in one step.

            The slicer's own ``filament used`` totals are the filament
            figures when the file carries them; otherwise Kiln counts the
            extruding moves itself.  ``estimate.filament_source`` says which,
            and a ``warnings`` entry names both numbers when Kiln's count
            sits more than 5% from the slicer's total.

            Each filament is priced as the material the file was sliced
            for; ``estimate.filaments`` lists them and
            ``estimate.material_source`` says where the material came from.
            When Kiln's servers answer, the estimate also
            carries a ``cost_intelligence`` field; what it holds depends on
            the tier.

            Args:
                file_path: Path to the G-code file.
                material: Filament material (PLA, PETG, ABS, TPU, ASA, NYLON,
                    PC, …).  Leave empty to use what the file was sliced
                    for, PLA when it names nothing; a named material prices
                    every filament.
                electricity_rate: Cost per kWh in USD (default: the US average).
                printer_wattage: Printer power consumption in watts (default 120).
                printer_id: Optional registered printer the print is for;
                    passed on with the file when kiln-pro is asked.
                plate_number: For a sliced 3MF of several plates, the plate to
                    price (1 for the first).  Omit to price every plate
                    together; ``covers`` then says "all N plates".
            """
            import kiln.server as _srv

            try:
                estimate = _srv._get_cost_estimator().estimate_from_file(
                    file_path,
                    material=material or None,
                    electricity_rate=electricity_rate,
                    printer_wattage=printer_wattage,
                    plate_number=plate_number,
                )
                data = estimate.to_dict()
                from kiln._pro_cost_bridge import attach_cost_intelligence

                attach_cost_intelligence(data, file_path, printer_id=printer_id or "", plate_number=plate_number)
                # The slicer's time as the printer really prints it.
                from kiln.learned_print_time import attach_learned_time

                attach_learned_time(data, printer_id or None)
                return {"success": True, "estimate": data}
            except FileNotFoundError as exc:
                return _srv._error_dict(f"Kiln couldn't estimate the cost: {_plain_words.said(exc)}.", code="FILE_NOT_FOUND")
            except ValueError as exc:
                return _srv._error_dict(f"Kiln couldn't estimate the cost: {_plain_words.said(exc)}.", code="INVALID_ARGS")
            except Exception as exc:
                _logger.exception("Unexpected error in estimate_cost")
                return _srv._error_dict(
                    f"Kiln couldn't estimate the cost: {_plain_words.said(exc)}.", code="INTERNAL_ERROR"
                )

        # ------------------------------------------------------------------
        # estimate_print_time
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Estimate print time and filament"))
        def estimate_print_time(
            file_path: str,
            profile: str = "",
            printer_id: str = "",
            slicer_path: str = "",
            material: str = "",
            placement: str | list[float] | None = None,
            plate_number: int | None = None,
            soft_nozzle_confirmed: bool = False,
            mixed_nozzle_experiment: bool = False,
            filament_map: list[int] | None = None,
            slicer: str | None = None,
        ) -> dict:
            """Estimate print time and filament usage for a model.

            Slices the model and parses the G-code for print time, filament
            length/weight, and layer count.

            For **already-sliced** G-code files, pass the ``.gcode`` path
            directly — it will be parsed without re-slicing.

            Weight needs a filament density, which lives on a filament
            profile; Kiln's bundled profiles describe a PRINTER and name no
            filament, so pass ``material`` to get a weight.  Without it the
            weight is reported as absent rather than guessed — a key missing
            from the result means the slicer could not answer it, never that
            the answer is zero.

            **See also:** ``estimate_material_cost`` for weight and cost from
            a mesh with your own price per kg, and ``slice_and_estimate`` for
            a fuller analysis with the printability verdict.

            :param file_path: Path to STL/3MF/OBJ or .gcode file.
            :param profile: Optional slicer profile path.
            :param printer_id: Optional printer model ID for bundled profile
                (e.g. ``"bambu_a1"``).  Used when no explicit profile is given.
            :param slicer: The slicer the person named for this one, by name
                (``"Bambu Studio"``).  Left out, their default.  Not read
                for a ``.gcode`` input.
            :param slicer_path: The older form of ``slicer``; it also takes the
                path to a copy of one.
            :param material: Optional filament family (``"PLA"``, ``"PETG"``,
                …) used only as a density source for the weight.
            :returns: Dict with time, filament, and layer estimates.
            :param plate_number: Which plate to estimate of a slicer project
                that holds several plates (1 for the first).  Leave unset for
                any other file.  A several-plate project with none named is
                refused with ``code: "PLATE_NOT_CHOSEN"`` and a list of its
                plates: ask the user which plate, then pass it.
            :param placement: Where the part goes when the plate still holds
                the last print: ``[x, y]`` in mm, a named region
                (``"front-left"``, ``"center"``, …) or ``"keep"``.  An
                estimate never refuses because of the plate: with no safe
                spot named the estimate is for the part on an empty plate
                and ``plate_note`` says so.  Not read for a ``.gcode`` input.
            :param mixed_nozzle_experiment: The person has said yes, for this print, to a slice
                refused with ``MULTI_NOZZLE_MIXED_SIZES`` (nozzles of different sizes at once, an
                experiment). Only on their yes, each time; ``slice_model`` says what follows.
            :param soft_nozzle_confirmed: The owner has said to print anyway a
                slice refused with ``ABRASIVE_ON_SOFT_NOZZLE`` (an abrasive
                filament through a nozzle on record that is not
                wear-resistant).  Only on their word, never on your own
                judgement.
            :param filament_map: Only for a printer with more than one nozzle:
                the nozzle (1 for the first) each filament prints from, one
                number per filament in filament order.  Leave unset to let the
                slicer choose; a map that does not fit is refused before
                slicing, as ``slice_model`` refuses it.
            """
            import kiln.server as _srv
            if err := _srv._check_auth("slicer"):
                return err

            try:
                from kiln.slicer import _parse_gcode_estimates, derive_filament_weight

                # If already a gcode file, just parse it directly.  The weight
                # is derived here too: a pre-sliced file is missing it for the
                # same reason, and a caller who named a material should not get
                # a different answer for having sliced first.
                if file_path.lower().endswith((".gcode", ".gco", ".g")):
                    result = _parse_gcode_estimates(file_path)
                    derive_filament_weight(result, material or None)
                    return _with_learned_time({"success": True, **result}, printer_id)

                asked, err = _srv._resolve_slicer(slicer, slicer_path)
                if err:
                    return err

                # Otherwise, slice first with the right profile -- through
                # the same shared step as every slice door, never refusing
                # because of the plate (_estimate_slice).
                from kiln.plugins.slicer_tools import _attach_placement
                from kiln.slicer import estimates_for_result, owner_asks

                resolved_profile = profile or None
                if not resolved_profile and printer_id:
                    # The bundled profile for the model, the way every slice
                    # door resolves it.
                    from kiln.slicer_profiles import resolve_slicer_profile

                    resolved_profile = resolve_slicer_profile(printer_id)

                result, slice_err, sinfo = _estimate_slice(
                    file_path, effective_printer_id=printer_id or None, printer_name=None,
                    placement=placement, profile_path=resolved_profile,
                    slicer_path=asked, material=material or None,
                    plate_number=plate_number,
                    **owner_asks(soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment),
                )
                if slice_err is not None:
                    return slice_err
                response = {"success": True, **estimates_for_result(result, material or None)}
                if getattr(result, "ironing", None) is not None:
                    response["ironing"] = result.ironing
                _attach_placement(response, sinfo["placement"])
                if sinfo.get("plate_note"):
                    response["plate_note"] = sinfo["plate_note"]
                return slicer_choice.on_reply(_with_learned_time(response, printer_id), result)
            except Exception as exc:
                from kiln.slicer import ProjectPlateError

                if isinstance(exc, ProjectPlateError):
                    from kiln.plugins.slicer_tools import plate_choice_refusal

                    return plate_choice_refusal(exc)
                return _srv._error_dict(f"Kiln couldn't estimate the print: {_plain_words.said(exc)}.", code="ESTIMATE_ERROR")

        # ------------------------------------------------------------------
        # estimate_material_cost
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Estimate material cost"))
        def estimate_material_cost(
            file_path: str,
            material: str = "",
            infill_pct: float = 20.0,
            wall_layers: int = 3,
            cost_per_kg: float = 0.0,
            nozzle_mm: float | None = None,
        ) -> dict:
            """Estimate material usage and cost for printing a mesh.

            Computes filament weight, length, and cost based on mesh volume,
            infill percentage, wall shell count, and material density.  The
            walls are as wide as the nozzle, and the reply's ``nozzle`` says
            which size was used and where it came from.

            **See also:** ``estimate_print_cost_from_mesh`` for a richer
            estimate that includes support material, adhesion, and electricity.

            Supported materials: pla, petg, abs, tpu, asa, nylon, pc, pla+,
            carbon_fiber_pla.

            :param file_path: Path to mesh file (.stl, .obj, or .glb).
            :param material: The plastic the cost is for. Name it: called without one, Kiln asks which and works nothing out.
            :param infill_pct: Interior fill percentage 0-100 (default 20).
            :param wall_layers: Number of perimeter shells (default 3).
            :param cost_per_kg: Override material cost in $/kg (0 = use default).
            :param nozzle_mm: Nozzle size in mm.  Left out, Kiln uses the
                nozzle of the only printer it knows of, else its default.
            :returns: Dict with weight, filament length, cost, and ``nozzle``.
            """
            from kiln.named_plastic import ask_when_unnamed

            if ask := ask_when_unnamed(material):
                return ask
            import kiln.server as _srv

            try:
                from kiln.assumed_nozzle import assumed_nozzle
                from kiln.generation.validation import (
                    estimate_material_cost as _estimate_cost,
                )

                nozzle = assumed_nozzle(None, stated=nozzle_mm, or_only_printer=True)
                return {
                    "success": True,
                    **_estimate_cost(
                        file_path,
                        material=material,
                        infill_pct=infill_pct,
                        wall_layers=wall_layers,
                        cost_per_kg=cost_per_kg if cost_per_kg > 0 else None,
                        nozzle_mm=nozzle.diameter_mm,
                    ),
                    "nozzle": nozzle.to_dict(),
                }
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't estimate the cost: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # estimate_print_progress
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Estimate print progress"))
        def estimate_print_progress(
            printer_name: str,
            *,
            elapsed_seconds: float | None = None,
            total_layers: int | None = None,
            current_layer: int | None = None,
        ) -> dict:
            """Estimate print progress and when the print running now will end.

            Breaks a print into phases -- preparing, printing, cooling, and
            post-processing -- from how far it has got and how long it has
            run.  When the printer has finished enough prints Kiln started,
            ``learned_time_left`` says when this one should end by its own
            record (the slicer's time for the file, as this printer really
            prints it), beside the printer's own countdown.

            Supply ``elapsed_seconds``, ``total_layers``, and ``current_layer``
            when available; any omitted values will be read from the printer's
            live status.

            :param printer_name: Printer running the job.
            :param elapsed_seconds: Seconds elapsed since print start.  Omit to
                read from printer status.
            :param total_layers: Total layer count for the job.  Omit to read
                from printer/G-code metadata.
            :param current_layer: Current layer being printed.  Omit to read
                from printer status.

            See also: ``printer_status()``, ``get_print_outcomes()``.
            """
            import kiln.server as _srv

            try:
                from kiln.learned_print_time import learned_time_left
                from kiln.print_figures import fill_elapsed
                from kiln.printers.base import outcome_printer_name
                from kiln.progress import ProgressEstimator

                adapter = _srv._get_registry().get(printer_name)
                state, job = _srv.read_status(adapter)
                jd = job.to_dict()
                fill_elapsed(jd, adapter, state, job)
                elapsed = elapsed_seconds if elapsed_seconds is not None else jd.get("print_time_seconds")
                layer = current_layer if current_layer is not None else jd.get("current_layer")
                layers = total_layers if total_layers is not None else jd.get("total_layers")
                pct = (
                    100.0 * float(layer) / float(layers)
                    if layer is not None and layers
                    else jd.get("completion")
                )
                if jd.get("active") is False or elapsed is None or pct is None:
                    return _srv._error_dict(
                        f"{printer_name} has no print running that says how far it has got; nothing to estimate.",
                        code="NO_ACTIVE_JOB",
                    )
                # A fresh estimator per call: the module's shared one keeps
                # every estimate it makes, for every caller of this process.
                estimate = ProgressEstimator().estimate_from_progress(
                    progress_pct=float(pct), elapsed_s=float(elapsed),
                )
                out: dict[str, Any] = {"success": True, "progress": estimate.to_dict()}
                if jd.get("print_time_left_seconds") is not None:
                    out["printer_time_left_seconds"] = jd["print_time_left_seconds"]
                left = learned_time_left(
                    outcome_printer_name(adapter), float(elapsed), jd.get("print_time_left_seconds"),
                )
                if left:
                    out["learned_time_left"] = left
                    out["message"] = left["said"]
                return out
            except Exception as exc:
                _logger.exception("Error in estimate_print_progress")
                return _srv._error_dict(
                    f"Kiln couldn't estimate the print progress: {_plain_words.said(exc)}.", code="PROGRESS_ERROR"
                )

        # ------------------------------------------------------------------
        # estimate_before_design
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Estimate before designing"))
        def estimate_before_design(
            width_mm: float = 0.0,
            depth_mm: float = 0.0,
            height_mm: float = 0.0,
            template_id: str = "",
            template_overrides: str = "",
            materials: str = "PLA",
            material_fractions: str = "",
            material_roles: str = "",
            infill_percent: float = -1.0,
            layer_height_mm: float = 0.0,
            nozzle_mm: float | None = None,
            wall_layers: int = 3,
            printer_id: str = "",
            tool_changer_addon: str = "",
            electricity_rate: float = USD_PER_KWH,
            printer_wattage: float = PRINTER_WATTS,
            filament_map: list[int] | None = None,
        ) -> dict:
            """Estimate print time, cost, and filament usage BEFORE generating a model.

            Works from dimensions alone — no file, no slicing, no generation
            needed.  Use this to answer "how long will it take?", "how much
            will it cost?", and "how much filament?" before committing to a
            design.

            **Two ways to specify dimensions:**

            1. **Direct dimensions** — provide ``width_mm``, ``depth_mm``,
               ``height_mm`` explicitly.
            2. **Template** — provide ``template_id`` (e.g. ``"phone_stand"``,
               ``"box_with_lid"``) and optional ``template_overrides`` to use
               the template's default dimensions.

            **Multi-material prints:** Pass comma-separated materials
            (e.g. ``"PLA,PLA"`` for two-color) with optional fractions
            (e.g. ``"0.85,0.15"`` for body + accent).  The tool estimates
            per-filament usage and tool change overhead automatically.

            Returns time estimate, per-filament weight/length/cost breakdown,
            electricity cost, total cost, and tool swap count.

            :param width_mm: Part width (X) in mm.  Required if no template.
            :param depth_mm: Part depth (Y) in mm.  Required if no template.
            :param height_mm: Part height (Z) in mm.  Required if no template.
            :param template_id: Design template ID (e.g. ``"phone_stand"``).
                Resolves dimensions from template defaults.  Overrides
                width/depth/height if provided.
            :param template_overrides: JSON string of template parameter
                overrides (e.g. ``'{"phone_width": 85}'``).
            :param materials: Comma-separated material names
                (e.g. ``"PLA"`` or ``"PLA,PLA"`` for two-color).
            :param material_fractions: Comma-separated volume fractions
                (e.g. ``"0.85,0.15"``).  Must match materials count and sum
                to 1.0.  Default: body gets 85%, accents split the rest.
            :param material_roles: Comma-separated role labels
                (e.g. ``"body,accent"``).  Default: auto-generated.
            :param infill_percent: Infill density override (0-100).
                Default: from printer profile or 20%.  Pass ``-1`` for auto.
            :param layer_height_mm: Layer height override.  ``0`` = auto.
            :param nozzle_mm: Nozzle diameter in mm.  Leave unset for the
                nozzle Kiln has for ``printer_id`` (or the only printer it
                knows of), else 0.4.
            :param wall_layers: Number of perimeter shells (default 3).
            :param printer_id: Printer model for speed/setting lookup
                (e.g. ``"bambu_a1"``, ``"prusa_mk4"``).
            :param tool_changer_addon: Optional multi-material add-on ID.
                Overrides the printer's built-in tool change timing.
                Examples: ``"creality_cfs"`` (K1 series),
                ``"mosaic_palette3"`` (universal), ``"coprint_kcm"``
                (Klipper printers), ``"chameleon_mk4"`` (universal),
                ``"elegoo_canvas"`` (Centauri Carbon 2).
                Use ``list_multi_material_addons`` to see all options.
            :param electricity_rate: Cost per kWh in USD (default: the US average).
            :param printer_wattage: Printer power in watts (default 120).
            :param filament_map: Only for a printer with more than one nozzle:
                the nozzle (1 for the first) each material prints from, in
                material order.  The estimate then times moves between
                nozzles and filament swaps apart.
            """
            import json as _json

            import kiln.server as _srv

            try:
                from kiln.pre_estimate import (
                    estimate_from_dimensions,
                    estimate_from_template,
                )

                # Parse comma-separated inputs
                mat_list = [m.strip() for m in materials.split(",") if m.strip()]
                if not mat_list:
                    mat_list = ["PLA"]

                frac_list: list[float] | None = None
                if material_fractions.strip():
                    frac_list = [float(f.strip()) for f in material_fractions.split(",")]

                role_list: list[str] | None = None
                if material_roles.strip():
                    role_list = [r.strip() for r in material_roles.split(",")]

                eff_infill: float | None = None if infill_percent < 0 else infill_percent
                eff_layer: float | None = layer_height_mm if layer_height_mm > 0 else None
                eff_printer: str | None = printer_id if printer_id else None
                from kiln.assumed_nozzle import assumed_nozzle, recorded_positions

                nozzle = assumed_nozzle(eff_printer, stated=nozzle_mm, or_only_printer=True)
                nozzle_mm = nozzle.diameter_mm
                fitted = recorded_positions(nozzle.printer_id)
                eff_addon: str | None = tool_changer_addon if tool_changer_addon.strip() else None

                # Parse template overrides
                tpl_overrides: dict[str, Any] | None = None
                if template_overrides.strip():
                    tpl_overrides = _json.loads(template_overrides)

                # Route to template or direct estimation
                if template_id.strip():
                    est = estimate_from_template(
                        template_id.strip(),
                        param_overrides=tpl_overrides,
                        materials=mat_list,
                        material_fractions=frac_list,
                        material_roles=role_list,
                        infill_percent=eff_infill,
                        layer_height_mm=eff_layer,
                        nozzle_mm=nozzle_mm,
                        wall_layers=wall_layers,
                        printer_id=eff_printer,
                        tool_changer_addon=eff_addon,
                        electricity_rate=electricity_rate,
                        printer_wattage=printer_wattage,
                        filament_map=filament_map,
                        fitted_positions=fitted,
                    )
                else:
                    if width_mm <= 0 or depth_mm <= 0 or height_mm <= 0:
                        return _srv._error_dict(
                            "Give `width_mm`, `depth_mm` and `height_mm` "
                            "(each above 0), or a `template_id`.",
                            code="MISSING_DIMENSIONS",
                        )
                    est = estimate_from_dimensions(
                        width_mm,
                        depth_mm,
                        height_mm,
                        materials=mat_list,
                        material_fractions=frac_list,
                        material_roles=role_list,
                        infill_percent=eff_infill,
                        layer_height_mm=eff_layer,
                        nozzle_mm=nozzle_mm,
                        wall_layers=wall_layers,
                        printer_id=eff_printer,
                        tool_changer_addon=eff_addon,
                        electricity_rate=electricity_rate,
                        printer_wattage=printer_wattage,
                        filament_map=filament_map,
                        fitted_positions=fitted,
                    )

                # Build human-readable summary
                parts: list[str] = [
                    f"Estimated {est.estimated_time_human}",
                    f"{est.total_weight_grams}g total filament",
                    f"${est.total_cost_usd:.2f} total cost",
                ]
                if est.tool_changes > 0:
                    changer_label = est.tool_changer_addon_name or est.tool_change_type
                    parts.append(
                        f"{est.tool_changes} tool swaps "
                        f"({changer_label}, "
                        f"+{_format_time(est.tool_change_time_seconds)})"
                    )

                filament_summary = []
                for f in est.filaments:
                    filament_summary.append(
                        f"{f.material} ({f.role}): {f.weight_grams}g, "
                        f"{f.length_meters}m, ${f.cost_usd:.2f}"
                    )

                return {
                    "success": True,
                    "estimate": est.to_dict(),
                    "message": " | ".join(parts),
                    "filament_summary": filament_summary,
                    "nozzle": nozzle.to_dict(),
                }

            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_INPUT")
            except Exception as exc:
                _logger.exception("Unexpected error in estimate_before_design")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        # ------------------------------------------------------------------
        # list_multi_material_addons
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("List multi-material add-ons"))
        def list_multi_material_addons(
            printer_id: str = "",
        ) -> dict:
            """List available multi-material add-on systems for 3D printers.

            Returns a catalog of optional multi-material add-ons (Creality CFS,
            Mosaic Palette, Co Print KCM, 3D Chameleon, Elegoo CANVAS) with
            their tool change times, color capacity, and compatibility info.

            When a ``printer_id`` is provided, only add-ons compatible with
            that printer are returned.  Universal add-ons (Palette, Chameleon)
            appear for all printers.  Klipper-only add-ons (KCM) appear only
            for Klipper-based printers.

            Use the returned ``id`` values as the ``tool_changer_addon``
            parameter in ``estimate_before_design`` to model multi-material
            prints on printers that don't have a built-in tool changer.

            :param printer_id: Optional printer model to filter by compatibility
                (e.g. ``"k1"``, ``"ender3"``, ``"voron_2"``).
            """
            import kiln.server as _srv

            try:
                from kiln.pre_estimate import list_addons

                eff_printer: str | None = printer_id if printer_id.strip() else None
                addons = list_addons(printer_id=eff_printer)

                return {
                    "success": True,
                    "count": len(addons),
                    "addons": addons,
                    "message": (
                        f"{len(addons)} add-on(s) available"
                        + (f" for {printer_id}" if eff_printer else "")
                        + ". To use one, pass its `id` as `tool_changer_addon` to `estimate_before_design`."
                    ),
                }
            except Exception as exc:
                _logger.exception("Error in list_multi_material_addons")
                return _srv._error_dict(
                    f"Kiln couldn't list the add-ons: {_plain_words.said(exc)}.", code="INTERNAL_ERROR"
                )

        _logger.debug("Registered estimate tools")


plugin = _EstimateToolsPlugin()
