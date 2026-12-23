"""Design reasoning, structural analysis, and plate arrangement tools plugin.

Extracts design-reasoning-domain MCP tools from server.py into a focused
plugin module.  All tools delegate to helpers in ``kiln.design_reasoning``,
``kiln.generation.validation``, ``kiln.design_intelligence``, and
``kiln.multicolor_3mf`` — accessed via lazy imports inside function bodies.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` --
no manual imports needed.
"""

from __future__ import annotations

import logging
from typing import Any

from kiln import outside_service_menu
from kiln import plain_words as _plain_words
from kiln.assumed_bed import REPLY_KEY, plate_for_door, printer_fields
from kiln.tool_annotations import creates, destructive, read_only

_logger = logging.getLogger(__name__)


def _attach_brief_to_iteration_result(
    brief_id: str, best_result: dict[str, Any],
) -> None:
    """Record the best mesh against the saved goal, through the one helper
    every make door calls (``kiln.front_door.join_goal``), which also says
    in the envelope what became of the id -- or, when none was named, what
    starting with the front door would have kept.

    Reads the mesh path out of either ``best_result["result"]["local_path"]``
    (download_result envelope) or ``best_result["job"]["local_path"]``.
    """
    from kiln.front_door import join_goal

    mesh_path: str | None = None
    for nested in ("result", "job"):
        block = best_result.get(nested)
        if isinstance(block, dict):
            v = block.get("local_path")
            if isinstance(v, str) and v:
                mesh_path = v
                break
    join_goal(brief_id, best_result, mesh_path)


def _resolve_tool_build_volume(
    printer_id: str | None,
) -> tuple[str, tuple[float, float, float]] | None:
    if not printer_id:
        return None
    from kiln.printers.bed_fit import require_build_volume

    # A model id, or a printer by the name its owner gave it.
    return require_build_volume(
        printer_id, instead="omit printer_id and pass explicit bed/plate dimensions",
    )


class _DesignReasoningToolsPlugin:
    """Structural analysis, design reinforcement, plate arrangement, and
    template optimization tools.

    Tools:
        - analyze_structural_risks
        - recommend_design_reinforcements
        - assess_load_bearing
        - design_improvement_plan
        - apply_design_reinforcements
        - infer_print_settings
        - design_advisor
        - arrange_parts_on_plate
        - auto_arrange_parts_on_plate
        - optimize_template_params
        - solve_template_constraints
        - iterate_design
        - optimize_print_orientation
        - check_print_readiness
        - estimate_support_material
    """

    @property
    def name(self) -> str:
        return "design_reasoning_tools"

    @property
    def description(self) -> str:
        return "Structural analysis, design reinforcement, plate arrangement, and template optimization tools"

    def register(self, mcp: Any) -> None:  # noqa: C901, PLR0915
        """Register design reasoning tools with the MCP server."""

        import kiln.server as _srv

        # ------------------------------------------------------------------
        # analyze_structural_risks
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Analyze structural risks"))
        def analyze_structural_risks(
            file_path: str,
            min_cross_section_mm2: float | None = None,
            sharp_angle_threshold_deg: float | None = None,
            material: str = "",
            printer_id: str = "",
        ) -> dict:
            """Analyze an STL mesh for structural weak points.

            Goes beyond printability to find **structural** risks:
            - **thin_neck**: narrow cross-sections that will snap under load
            - **stress_concentration**: abrupt section changes that focus stress
            - **cantilever**: unsupported overhanging geometry
            - **sharp_corner**: sharp inside (concave) corners, where cracks start;
              outside edges never count
            - **insufficient_base**: the part may get knocked over while it prints
            - **weak_layer_adhesion**: overhangs in structurally critical areas

            Returns risk locations as (x, y, z) coordinates in mm so agents
            can reason about *where* problems are, not just *that* they exist.

            A file smaller than anything a printer makes (a scene exported
            in meters) is answered with ``units_question`` and no risk: the
            counts are ``None`` until its size is settled.

            :param file_path: Path to the STL file.
            :param min_cross_section_mm2: Minimum safe cross-section area.
                Leave unset for Kiln's own threshold.
            :param sharp_angle_threshold_deg: How far the surface must turn inward
                across an edge, in degrees, for an inside corner to count as
                sharp.  Leave unset for Kiln's own threshold, the same for
                every caller.
            :param material: The filament it will print in, when known, for
                whether it stays put on the plate.
            :param printer_id: The printer it will print on, when known, for
                the same.
            :returns: Dict with ``risks`` list, each containing location, severity, and description.
            """
            try:
                from kiln.design_reasoning import generate_improvement_plan as _plan

                # The plan is the one reading every structural door shares,
                # so this door says the units question the way they do.
                plan = _plan(
                    file_path,
                    min_cross_section_mm2=min_cross_section_mm2,
                    sharp_angle_threshold_deg=sharp_angle_threshold_deg,
                    material=material or "",
                    printer=printer_id or "",
                )
                from kiln.design_reasoning import SHAPE_ONLY_NOTE, describe_structural_risks

                return {
                    "success": True,
                    "risk_count": None if plan.units_question else len(plan.risks),
                    "critical_count": plan.critical_count,
                    "warning_count": plan.warning_count,
                    "risks": [r.to_dict() for r in plan.risks],
                    # The sentence every structural door says, and what the
                    # check covers: a count of zero alone reads as "it holds".
                    **({} if plan.units_question else {"summary": describe_structural_risks(plan.risks)}),
                    "scope_note": SHAPE_ONLY_NOTE,
                    **({"units_question": plan.units_question} if plan.units_question else {}),
                }
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't analyze the structure: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # recommend_design_reinforcements
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Recommend reinforcements"))
        def recommend_design_reinforcements(
            file_path: str,
            min_cross_section_mm2: float | None = None,
            material: str = "",
            printer_id: str = "",
        ) -> dict:
            """Recommend specific reinforcements for an STL mesh.

            Analyzes geometry to find structural risks, then generates actionable
            recommendations with **specific locations** and what each one does for the part:
            - **gusset**: triangular support at cantilever bases
            - **fillet**: smooth transitions at stress concentrations
            - **thicken_wall**: add material at thin necks
            - **add_base**: widen the base for stability
            - **reorient**: change print orientation for layer strength

            Each recommendation includes the coordinates where the reinforcement
            should be applied and which Kiln tool to use (e.g., ``add_mesh_fillet()``).

            A file smaller than anything a printer makes is answered with
            ``units_question`` and no recommendation.

            :param file_path: Path to the STL file.
            :param min_cross_section_mm2: Minimum safe cross-section area.
                Leave unset for Kiln's own threshold.
            :param material: The filament it will print in, when known, for
                whether it stays put on the plate.
            :param printer_id: The printer it will print on, when known, for
                the same.
            :returns: Dict with ``reinforcements`` list.
            """
            try:
                from kiln.design_reasoning import generate_improvement_plan as _plan

                plan = _plan(
                    file_path, min_cross_section_mm2=min_cross_section_mm2,
                    material=material or "", printer=printer_id or "",
                )
                from kiln.design_reasoning import SHAPE_ONLY_NOTE

                return {
                    "success": True,
                    "recommendation_count": None if plan.units_question else len(plan.reinforcements),
                    "reinforcements": [r.to_dict() for r in plan.reinforcements],
                    # "Nothing to reinforce" is about the shape, never a load.
                    "scope_note": SHAPE_ONLY_NOTE,
                    **({"units_question": plan.units_question} if plan.units_question else {}),
                }
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't work out the reinforcement: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # assess_load_bearing
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Assess load bearing"))
        def assess_load_bearing(file_path: str) -> dict:
            """Analyze load-bearing characteristics of a mesh from its geometry.

            Infers structural behavior by analyzing surface normals, shape type,
            and cross-section distribution:
            - **primary_load_axis**: which direction the part resists force
            - **load_surfaces**: which surfaces bear load (with area fractions)
            - **weak_axis**: the most vulnerable direction for failure
            - **recommended_print_orientation**: how to orient for maximum strength
            - **layer_direction_concern**: how FDM layers affect structural integrity

            This is the difference between "PLA is good for prototypes" (lookup)
            and "this bracket should be printed on its side because the load path
            crosses layer boundaries" (geometric reasoning).

            :param file_path: Path to the STL file.
            :returns: Dict with load analysis.
            """
            try:
                from kiln.design_reasoning import SHAPE_ONLY_NOTE
                from kiln.design_reasoning import assess_load_bearing as _assess

                analysis = _assess(file_path)
                return {
                    "success": True,
                    **analysis.to_dict(),
                    # How the part would carry a load, read from its shape;
                    # it is not a check that it carries one.
                    "scope_note": SHAPE_ONLY_NOTE,
                }
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't analyze the load: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # design_improvement_plan
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Design improvement plan"))
        def design_improvement_plan(
            file_path: str,
            min_cross_section_mm2: float | None = None,
            sharp_angle_threshold_deg: float | None = None,
            material: str = "",
            printer_id: str = "",
        ) -> dict:
            """Generate a complete structural improvement plan for a design.

            The **full design reasoning pipeline** — combines risk analysis,
            reinforcement recommendations, and load analysis into one actionable
            report.  Its ``summary`` names the risks found, the worst first, and
            the first thing to do; the overall structural score (0-100, A-F
            grade) stays in the report for comparing versions of the part.

            This is the tool that makes Kiln a **design advisor**, not just a
            geometry validator. It answers: "This bracket needs a gusset at the
            load point" — not just "the part has thin walls."

            The plan includes:
            1. **Risks**: all structural weak points with locations and severity
            2. **Reinforcements**: specific fixes and what each does for the part
            3. **Load analysis**: how the part handles forces, best print orientation
            4. **Summary**: the risks named, and a score for comparing versions

            :param file_path: Path to the STL file.
            :param min_cross_section_mm2: Minimum safe cross-section area.
                Leave unset for Kiln's own threshold.
            :param sharp_angle_threshold_deg: How far the surface must turn inward
                across an edge, in degrees, for an inside corner to count as
                sharp.  Leave unset for Kiln's own threshold, the same for
                every caller.
            :param material: The filament it will print in, when known, for
                whether it stays put on the plate.
            :param printer_id: The printer it will print on, when known, for
                the same.
            :returns: Complete improvement plan as dict.
            """
            try:
                from kiln.design_reasoning import generate_improvement_plan as _plan

                plan = _plan(
                    file_path,
                    min_cross_section_mm2=min_cross_section_mm2,
                    sharp_angle_threshold_deg=sharp_angle_threshold_deg,
                    material=material or "",
                    printer=printer_id or "",
                )
                return {
                    "success": True,
                    **plan.to_dict(),
                }
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't make the improvement plan: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # apply_design_reinforcements
        # ------------------------------------------------------------------

        @mcp.tool(annotations=creates("Apply reinforcements"))
        def apply_design_reinforcements(
            file_path: str,
            output_path: str = "",
            fillet_radius_mm: float = 1.5,
            wall_thicken_mm: float = 0.6,
            base_height_mm: float = 2.0,
            printer_id: str = "",
            nozzle_mm: float | None = None,
            layer_height_mm: float | None = None,
            material: str = "",
            fastener: str = "",
        ) -> dict:
            """Analyze a part for structural risks, then auto-apply fixes.

            This is the **one-step design hardening tool** — it runs the full
            structural analysis pipeline, then applies every applicable fix:

            - **Thin necks** → thickened walls (+material at narrow sections)
            - **Sharp inside corners** → rounded, so the load spreads (outside edges are left as they are)
            - **Insufficient base** → a base plate wide enough that the part no
              longer reads as a tipping risk

            Each fix is kept only if the part it makes carries no more
            structural risk than the part before it; one that would is left
            out and listed in ``skipped`` with what it would have added.
            Cantilevers are listed in ``skipped`` with where to add a rib
            (``locations_mm``): Kiln knows where an overhang is, not which
            wall carries it, so it does not place one.

            Thickening and edge rounding are done on the part's CAD file, so
            pass its STEP file when there is one (or a mesh Kiln converted
            from one that still sits beside it).  When every fix applied was
            a CAD one the result carries ``step_path``, the reinforced part as
            CAD.  On a mesh with no CAD file, edge rounding is skipped with
            the reason.

            Edge rounding is sized for the printer: name it (or the nozzle,
            layer height and material) and each rounded edge keeps one nozzle
            width of flat beside it.  Each rounded entry's ``edges`` lists
            what was finished, what stayed sharp and why, and ``cautions``
            for edges that will print badly; ``print_aware`` sums it up.
            Choosing the finish edge by edge for the printer and material is
            a Kiln Pro feature.

            ``summary`` says which structural risks the part had and which
            remain; ``before_score`` / ``after_score`` compare the two
            versions.  Reinforcements that can't be auto-applied (like
            ``reorient``) are listed in ``skipped`` with guidance.

            Requires OpenSCAD for the base plate.

            AGENT DISPLAY CONTRACT: a result carries a before|after self-check
            of the part.  Look at it and write what changed before calling
            the job done.

            :param file_path: The part: an STL, or its STEP file.
            :param output_path: Output path (defaults to ``<name>_reinforced.stl``).
            :param fillet_radius_mm: Fillet radius for sharp corners (default 1.5).
            :param wall_thicken_mm: Amount to add to thin walls (default 0.6).
            :param base_height_mm: Height of stabilizing base plate (default 2.0).
            :param printer_id: The printer the part is for.
            :param nozzle_mm: The nozzle size, when it differs from the one
                Kiln has for the printer.
            :param layer_height_mm: The layer height it will print at.
            :param material: The material it will print in.
            :param fastener: The fastener the part's holes take, e.g.
                ``"M3"`` — pass only if the user actually named one.  Kiln
                does not read the part looking for screw holes.  Where the
                plan includes it, each hole that threads onto it is prepared
                for it as the corners are rounded; otherwise the holes are
                left as drawn and ``print_aware`` says so.
            :returns: Dict with before/after scores, applied/skipped reinforcements.
            """
            if err := _srv._check_auth("generate"):
                return err
            try:
                from kiln.design_reasoning import apply_reinforcements

                result = apply_reinforcements(
                    file_path,
                    output_path=output_path or None,
                    fillet_radius_mm=fillet_radius_mm,
                    wall_thicken_mm=wall_thicken_mm,
                    base_height_mm=base_height_mm,
                    printer_id=printer_id or None,
                    nozzle_mm=nozzle_mm,
                    layer_height_mm=layer_height_mm,
                    material=material or None,
                    fastener=fastener.strip() or None,
                )
                response = {"success": True, **result.to_dict()}
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    from kiln.step_import import ensure_mesh_path

                    # A STEP input is graded against Kiln's mesh of it.
                    return attach_inspect_bundle(
                        response, level="quick", self_check_before=ensure_mesh_path(file_path)[0],
                    )
                except ImportError:
                    return response
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't add the reinforcement: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # infer_print_settings
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Infer print settings"))
        def infer_print_settings(
            file_path: str,
            material: str = "",
        ) -> dict:
            """Infer optimal slicer settings from structural analysis.

            Returns concrete slicer settings (perimeters, infill, supports,
            brim, layer height) adjusted for the structural risks found in the
            mesh, each with the reason it was changed.  Defaults vary by
            material.

            :param file_path: Path to the STL file.
            :param material: Filament type (PLA, PETG, ABS, Nylon, TPU, ASA, PC).
                Name it: called without one, Kiln asks which and works nothing out.
            :returns: Dict with perimeters, infill, supports, brim, layer height,
                      orientation, special notes, and confidence level.
            """
            from kiln.named_plastic import ask_when_unnamed

            if ask := ask_when_unnamed(material):
                return ask
            try:
                from kiln.design_reasoning import infer_print_settings as _infer

                result = _infer(file_path, material=material)
                return {"success": True, **result.to_dict()}
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't work out the print settings: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # design_advisor
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Design method advisor"))
        def design_advisor(
            prompt: str, printer_model: str = "", material: str = "",
        ) -> dict:
            """Ask which generation method to use for a design idea (triage tool — call FIRST).

            Analyzes the design prompt and recommends:
            - Which generation approach to use (template, OpenSCAD, or AI)
            - Which template matches (if any)
            - Material recommendations
            - Key constraints to consider
            - Estimated complexity

            :param prompt: Text description of the desired object.
            :param printer_model: Optional printer model for constraints.
            :param material: Optional material the user has already named
                ("for ABS") — tunes the constraint analysis to it.
            :returns: Dict with recommendations.
            """
            prompt_lower = prompt.lower()
            recommendations: dict[str, Any] = {"prompt": prompt}

            # Check for template matches through the same search every
            # other discovery door uses, so the whole library is
            # reachable here and a recommended id is always renderable.
            try:
                from kiln.design_intelligence import (
                    find_generatable_design_templates,
                )

                matching_templates: list[dict[str, str]] = [
                    {
                        "template_id": tpl["template_id"],
                        "display_name": tpl["display_name"],
                        "description": tpl["description"],
                    }
                    for tpl in find_generatable_design_templates(prompt)[:5]
                ]
                recommendations["matching_templates"] = matching_templates
            except Exception:
                recommendations["matching_templates"] = []

            # Determine best approach
            is_geometric = any(
                w in prompt_lower
                for w in [
                    "box",
                    "bracket",
                    "mount",
                    "holder",
                    "clip",
                    "hook",
                    "shelf",
                    "stand",
                    "frame",
                    "enclosure",
                    "gear",
                    "hinge",
                    "screw",
                    "nut",
                    "bolt",
                    "washer",
                    "spacer",
                    "bushing",
                ]
            )
            is_organic = any(
                w in prompt_lower
                for w in [
                    "figure",
                    "sculpture",
                    "animal",
                    "character",
                    "face",
                    "statue",
                    "bust",
                    "organic",
                    "creature",
                    "dragon",
                    "plant",
                    "flower",
                    "tree",
                    "body",
                ]
            )
            is_simple = len(prompt.split()) < 8 and not is_organic

            if recommendations["matching_templates"]:
                approach = "template"
                approach_reason = (
                    f"Template '{recommendations['matching_templates'][0]['template_id']}' "
                    f"matches your request. Templates produce reliable, parameterized designs."
                )
                confidence = "high"
            elif is_geometric and not is_organic:
                approach = "openscad"
                approach_reason = (
                    "Geometric/mechanical objects work best with OpenSCAD parametric code. "
                    "Have the AI write OpenSCAD code, then compile it locally."
                )
                confidence = "high"
            elif not outside_service_menu.key_attached():
                # No outside 3D service is attached, so none is suggested:
                # the keyless make is the whole answer.
                approach = "openscad"
                approach_reason = (
                    "Write the OpenSCAD for this shape and compile it locally. "
                    "Sculpted shapes take more care: build them from blended "
                    "primitives and check the preview from every side."
                    if is_organic
                    else "Write OpenSCAD for the design, then compile it locally."
                )
                confidence = "medium" if is_organic else "low"
            elif is_organic:
                approach = "meshy"
                approach_reason = (
                    "Organic/sculptural objects work best with AI mesh generation. "
                    "Meshy or similar providers excel at organic shapes."
                )
                confidence = "medium"
            else:
                approach = "openscad" if is_simple else "meshy"
                approach_reason = (
                    "Could work with either approach. OpenSCAD for precise dimensions, "
                    "Meshy for complex/artistic shapes."
                )
                confidence = "low"

            recommendations["recommended_approach"] = approach
            recommendations["approach_reason"] = approach_reason
            recommendations["confidence"] = confidence

            # Complexity estimate
            word_count = len(prompt.split())
            if word_count < 5:
                complexity = "simple"
            elif word_count < 15:
                complexity = "moderate"
            else:
                complexity = "complex"
            recommendations["estimated_complexity"] = complexity

            # Material recommendations
            try:
                from kiln.design_intelligence import get_design_constraints

                # The advisor shows the brief's own rules, never the
                # plastic's design limits, so it does not read them.
                brief = get_design_constraints(
                    prompt,
                    material=material or None,
                    printer_model=printer_model or None,
                    material_limits=False,
                )
                if brief.recommended_material:
                    mat = brief.recommended_material
                    recommendations["recommended_material"] = {
                        "name": mat.material.display_name if mat.material else mat.material_id,
                        "reason": mat.reason,
                    }
                if brief.combined_rules:
                    rules = brief.combined_rules
                    key_constraints = []
                    if rules.get("min_wall_thickness_mm"):
                        key_constraints.append(f"Min wall: {rules['min_wall_thickness_mm']}mm")
                    if rules.get("max_unsupported_overhang_deg"):
                        key_constraints.append(
                            f"Max overhang: {rules['max_unsupported_overhang_deg']}\u00b0"
                        )
                    recommendations["key_constraints"] = key_constraints
            except Exception:
                pass

            # Suggested workflow
            if approach == "template":
                tid = recommendations["matching_templates"][0]["template_id"]
                recommendations["suggested_workflow"] = [
                    f"1. list_design_templates() \u2014 review '{tid}' parameters",
                    f"2. generate_from_template('{tid}', ...) \u2014 customize parameters",
                    "3. analyze_mesh_geometry(file) \u2014 verify printability",
                    "4. estimate_print_time(file) \u2014 check time/filament",
                    "5. Upload and print",
                ]
            elif approach == "openscad":
                recommendations["suggested_workflow"] = [
                    "1. Write OpenSCAD code for the design",
                    "2. validate_openscad_code(code) \u2014 check for errors",
                    "3. compile_scad(scad_code) \u2014 compile",
                    "4. analyze_mesh_geometry(file) \u2014 verify printability",
                    "5. optimize_print_orientation(file) \u2014 if needed",
                    "6. estimate_print_time(file) \u2014 check time/filament",
                    "7. Upload and print",
                ]
            else:
                recommendations["suggested_workflow"] = [
                    "1. generate_model(prompt, provider='meshy') \u2014 AI generation",
                    "2. await_generation(job_id) \u2014 wait for completion",
                    "3. download_generated_model(job_id) \u2014 auto-converts to STL",
                    "4. analyze_mesh_geometry(file) \u2014 verify printability",
                    "5. repair_mesh(file) \u2014 fix common issues",
                    "6. optimize_print_orientation(file) \u2014 minimize supports",
                    "7. estimate_print_time(file) \u2014 check time/filament",
                    "8. Upload and print",
                ]

            return {"success": True, **recommendations}

        # ------------------------------------------------------------------
        # arrange_parts_on_plate
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Arrange parts on a plate"))
        def arrange_parts_on_plate(
            file_paths: str,
            plate_width_mm: float | None = None,
            plate_depth_mm: float | None = None,
            spacing_mm: float = 5.0,
            copies: str = "",
            printer_id: str = "",
        ) -> dict:
            """Pack multiple STL files onto a virtual build plate.

            Uses greedy bottom-left bin-packing (largest parts first) to
            efficiently arrange parts with configurable spacing. Reports
            which parts fit, which overflow, and plate utilization.

            Supports printing multiple copies of parts via the copies parameter.

            :param file_paths: JSON array of file paths, e.g. ``["/tmp/a.stl", "/tmp/b.stl"]``.
            :param plate_width_mm: Build plate width in mm.  Used when no
                printer is on record for this person, or when smaller than
                that printer's bed.  With neither, a 256 mm plate is used
                and ``bed_used`` says nobody chose it.
            :param plate_depth_mm: Build plate depth in mm (as the width).
            :param spacing_mm: Minimum gap between parts in mm (default 5).
            :param copies: Optional JSON dict of filename->count, e.g. ``{"part.stl": 3}``.
            :param printer_id: Optional supported printer model id, or the
                name of a printer set up in Kiln.  When provided, printer
                intelligence supplies the plate size.
                Keep passing it downstream — a later
                ``compose_multicolor_3mf`` without it judges the layout
                against a 256mm default plate.
            :returns: Dict with arranged_parts, overflow_parts, plate_utilization, summary.
            """
            _srv._check_auth("design:arrange")
            try:
                import json as _json

                from kiln.design_reasoning import arrange_on_plate

                parsed_paths = _json.loads(file_paths)
                parsed_copies = _json.loads(copies) if copies else None
                bed, plate_width_mm, plate_depth_mm, _plate_printer = plate_for_door(
                    printer_id or None, plate_width_mm, plate_depth_mm,
                    instead="omit printer_id and pass explicit bed/plate dimensions",
                )

                result = arrange_on_plate(
                    parsed_paths,
                    plate_width_mm=plate_width_mm,
                    plate_depth_mm=plate_depth_mm,
                    spacing_mm=spacing_mm,
                    copies=parsed_copies,
                )
                response = {"success": True, **result.to_dict()}
                if (fields := printer_fields(bed)) and bed.within is None:
                    response.update(fields, bed_dims_mm=[plate_width_mm, plate_depth_mm])
                response[REPLY_KEY] = bed.to_dict()
                return response
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't arrange the plate: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # auto_arrange_parts_on_plate
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Auto-arrange parts on a plate"))
        def auto_arrange_parts_on_plate(
            part_specs: list[dict],
            plate_width: float | None = None,
            plate_depth: float | None = None,
            gap_mm: float = 5.0,
            printer_id: str = "",
        ) -> dict:
            """Calculate non-overlapping XY positions for multiple parts on a print plate.

            Use this **before** :func:`compose_multicolor_3mf` when you have multiple
            separate objects (e.g., two coasters) to print in one job.  Parts that
            share the same ``group`` index are treated as a multi-color unit and
            placed at the *same* XY position (they overlap intentionally).

            Returns a list of positioned part specs ready to pass directly to
            ``compose_multicolor_3mf`` — pass the SAME ``printer_id`` to that
            call: the composer re-centers a group it judges off ITS plate
            (256mm by default), so composing a layout packed for a different
            bed without the printer undoes this placement.

            Arrangement strategy (free tier): simple left-to-right row layout.  For
            maximum plate density (2D bin-packing), use kiln-pro.

            Example -- two coasters, each with a body + QR layer::

                positioned = auto_arrange_parts_on_plate(part_specs=[
                    {"stl_path": "/tmp/c1_body.stl", "extruder": 1, "group": 0, "material": "PLA Gray"},
                    {"stl_path": "/tmp/c1_qr.stl",   "extruder": 2, "group": 0, "material": "PLA Black"},
                    {"stl_path": "/tmp/c2_body.stl",  "extruder": 1, "group": 1, "material": "PLA Gray"},
                    {"stl_path": "/tmp/c2_qr.stl",    "extruder": 2, "group": 1, "material": "PLA Black"},
                ], plate_width=256, plate_depth=256, gap_mm=5)
                # -> each part now has "x", "y" set; pass to compose_multicolor_3mf

            Args:
                part_specs: List of dicts, each with:

                    * ``stl_path`` (str) -- absolute path to the STL
                    * ``extruder`` (int) -- 1-indexed AMS slot
                    * ``group`` (int, optional) -- parts sharing a group get the same
                      XY position (multi-color unit).  Default: each part is its own group.
                    * ``name`` (str, optional) -- label in slicer
                    * ``color`` (str, optional) -- hex preview color
                    * ``material`` (str, optional) -- filament label (also triggers
                      compatibility checks when passed to compose_multicolor_3mf)

                plate_width: Print plate X dimension in mm.  Used when no
                    printer is on record for this person, or when smaller
                    than that printer's bed; with neither, a 256 mm plate
                    is used and ``bed_used`` says nobody chose it.
                plate_depth: Print plate Y dimension in mm (as the width).
                gap_mm: Minimum spacing between groups in mm.
                printer_id: Optional printer: a supported model id, or the
                    name of a printer set up in Kiln.  When provided, its
                    recorded plate size replaces the explicit dimensions.

            Returns:
                Dict with ``success``, ``parts`` list (each part has ``x``, ``y`` set),
                ``group_count``, ``fits_bed`` (``False`` when the rows run past
                the bed: the message then gives the layout's size, the bed's, and
                what to do, instead of the next step), ``bed_fit``, and
                ``message``.
            """
            _srv._check_auth("design:compose")

            try:
                from kiln.multicolor_3mf import auto_arrange_parts as _arrange
            except ImportError as exc:
                return {"success": False, "error": f"Kiln's multi-color file builder didn't load: {_plain_words.said(exc)}.", **_plain_words.detail_field(exc)}

            try:
                bed, plate_width, plate_depth, plate_printer = plate_for_door(
                    printer_id or None, plate_width, plate_depth,
                    instead="omit printer_id and pass explicit bed/plate dimensions",
                )
                arranged = _arrange(
                    part_specs,
                    plate_width=plate_width,
                    plate_depth=plate_depth,
                    gap_mm=gap_mm,
                )
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")

            groups_seen: set = set()
            for spec in part_specs:
                g = spec.get("group")
                if g is not None:
                    groups_seen.add(int(g))

            result_parts = [
                {
                    "stl_path": p.stl_path,
                    "extruder": p.extruder,
                    "name": p.name,
                    "color": p.color,
                    "material": p.material,
                    "x": p.x,
                    "y": p.y,
                    "z": p.z,
                }
                for p in arranged
            ]

            group_count = len(groups_seen) if groups_seen else len(arranged)
            # The row layout keeps adding rows past the plate when the parts
            # run out of room, so the layout is judged before it is called a
            # plate -- by the same judgment the slice and start gates make.
            from kiln.multicolor_3mf import placed_bbox, plate_bed
            from kiln.printers.bed_fit import plate_fit

            bed_w, bed_d, bed_h, bed_words = plate_bed(plate_width, plate_depth, plate_printer)
            fit = plate_fit(placed_bbox(arranged), (bed_w, bed_d, bed_h), bed=bed_words)
            if fit["fits"] is False:
                message = (
                    f"Laid out {len(arranged)} parts ({group_count} groups) in rows with a "
                    f"{gap_mm}mm gap, and they do not fit. {fit['message']}"
                )
            else:
                message = (
                    f"Arranged {len(arranged)} parts ({group_count} groups) "
                    f"on a {plate_width}\u00d7{plate_depth}mm plate with {gap_mm}mm gap. "
                    f"Pass 'parts' directly to `compose_multicolor_3mf`."
                )
            response = {
                "success": True,
                "parts": result_parts,
                "group_count": group_count,
                "fits_bed": fit["fits"],
                "bed_fit": fit,
                "message": f"{message} {bed.sentence()}",
                REPLY_KEY: bed.to_dict(),
            }
            if (fields := printer_fields(bed)) and bed.within is None:
                response.update(fields, bed_dims_mm=[plate_width, plate_depth])
            return response

        # ------------------------------------------------------------------
        # optimize_template_params
        # ------------------------------------------------------------------

        @mcp.tool(annotations=creates("Optimize template parameters"))
        def optimize_template_params(
            template_id: str,
            samples_per_param: int = 3,
            max_variants: int = 27,
            constraints: str = "",
            output_dir: str = "",
        ) -> dict:
            """Find the structurally strongest version of a parametric template.

            Sweeps each template parameter across its [min, max] range at
            evenly spaced sample points, generates every combination via
            OpenSCAD, runs structural analysis on each variant, and returns
            the configuration with the highest structural score.

            Use this when you want to **automatically** find optimal dimensions
            for a functional part -- e.g. "what wall thickness and bracket
            height give the strongest shelf bracket?"

            :param template_id: Template ID from the design template library.
            :param samples_per_param: Sample points per parameter (default 3).
            :param max_variants: Maximum total variants to test (default 27).
            :param constraints: JSON string of constraints, e.g.
                   ``{"max_width_mm": 100, "max_height_mm": 50}``.
            :param output_dir: Directory for generated STLs (temp dir if empty).
            :returns: Dict with best_params, best_score, best_grade, best_stl_path,
                      variants_tested, all_scores, and summary.
            """
            _srv._check_auth("design:optimize")
            try:
                import json as _json

                from kiln.design_reasoning import optimize_template_params as _optimize

                parsed_constraints = None
                if constraints:
                    parsed_constraints = _json.loads(constraints)

                result = _optimize(
                    template_id,
                    samples_per_param=samples_per_param,
                    max_variants=max_variants,
                    constraints=parsed_constraints,
                    output_dir=output_dir or None,
                )
                response = {"success": True, **result.to_dict()}
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", source_path=response.get("best_stl_path"),
                    )
                except ImportError:
                    return response
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't tune the template: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # solve_template_constraints
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Solve template constraints"))
        def solve_template_constraints(
            template_id: str,
            constraints: str,
        ) -> dict:
            """Solve parametric constraints to find valid template parameters.

            Given a template and constraints (min/max/equals/ratio), iteratively
            adjusts parameters to satisfy all constraints while staying within
            the template's declared parameter ranges.

            :param template_id: Template identifier (e.g., "shelf_bracket").
            :param constraints: JSON object mapping param names to constraint dicts.
                Example: ``{"width": {"min": 20, "max": 50}, "height": {"equals": 30}}``
                Supported keys: min, max, equals, ratio (e.g. ``{"ratio": ["width", 0.5]}``).
            :returns: Dict with solved_params, satisfied/violated constraints,
                plus ``dof`` (how many parameters no constraint pinned),
                ``free`` (one sentence per unpinned parameter and the value it
                was left at) and ``defaults_applied``.  Tell the person what
                was left free rather than silently accepting a default:
                ``min``/``max`` bound a parameter without choosing it.
            """
            _srv._check_auth("design:optimize")
            import json as _json

            try:
                constraint_dict = (
                    _json.loads(constraints) if isinstance(constraints, str) else constraints
                )
            except _json.JSONDecodeError:
                return _srv._error_dict("Kiln couldn't read `constraints`: check its brackets and quotes.", code="INVALID_ARGS")

            try:
                from kiln.design_reasoning import solve_constraints

                result = solve_constraints(template_id, constraint_dict)
                return {"success": True, **result.to_dict()}
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't solve the constraints: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # iterate_design
        # ------------------------------------------------------------------

        @mcp.tool(annotations=destructive("Iterate a generated design"))
        def iterate_design(
            prompt: str,
            provider: str = "openscad",
            max_iterations: int = 3,
            material: str = "",
            printer_model: str = "",
            goal_id: str = "",
        ) -> dict:
            """Automated design iteration: generate -> validate -> improve -> regenerate.

            Runs a closed loop that generates a model, validates it for
            printability issues, and if issues are found, improves the prompt
            and regenerates.  Stops when the model passes validation or
            max_iterations is reached.  Returns the best result.

            :param prompt: Text description or OpenSCAD code.
            :param provider: Generation provider (default ``"openscad"``).
            :param max_iterations: Maximum improvement attempts (1-5).
            :param material: Optional material for design intelligence.
            :param printer_model: Optional printer model for constraints.
            :param goal_id: The saved goal's id from ``design_session``, so
                the best iteration is recorded against the goal and checked
                against it, including against any picture kept on the goal
                (``reference_check``).  Empty when there is no goal.
            :returns: Dict with the best result and iteration history.
            """
            if err := _srv._check_auth("generate"):
                return err
            from kiln.generation.validation import analyze_mesh
            from kiln.generation_feedback import (
                analyze_for_feedback,
                enhance_prompt_with_design_intelligence,
                generate_improved_prompt,
                get_provider_prompt_limit,
            )

            max_iterations = max(1, min(5, max_iterations))
            iterations: list[dict[str, Any]] = []
            best_result: dict[str, Any] | None = None
            best_score = -1

            from kiln.front_door import provider_or_handoff

            try:
                gen, handoff = provider_or_handoff(provider, prompt)
            except Exception as exc:
                return _srv._error_dict(f"The model generator ran into a problem: {_plain_words.said(exc)}.", code="PROVIDER_ERROR")
            if handoff is not None:
                return handoff

            current_prompt = prompt
            material_basic: dict[str, Any] | None = None
            # Which filament the design is made for: the one named, else
            # what the goal's part was last saved as.
            from kiln import recorded_version as _recorded

            made_of = _recorded.settle_material(material, _recorded.of_goal(goal_id))

            # Pre-enrich with design intelligence (skip for OpenSCAD raw code)
            if provider != "openscad":
                try:
                    limit = get_provider_prompt_limit(provider)
                    enriched = enhance_prompt_with_design_intelligence(
                        current_prompt,
                        material=made_of.material,
                        printer_model=printer_model or None,
                        max_length=limit,
                    )
                    current_prompt = enriched.improved_prompt
                    material_basic = enriched.material_basic
                except Exception:
                    pass

            for i in range(max_iterations):
                iteration: dict[str, Any] = {"iteration": i + 1, "prompt": current_prompt[:200]}

                # Generate
                try:
                    job = gen.generate(current_prompt, format="stl")
                except Exception as exc:
                    iteration["status"] = "generation_failed"
                    iteration["error"] = _plain_words.sentence(exc)
                    iterations.append(iteration)
                    continue

                if job.status.value == "failed":
                    iteration["status"] = "generation_failed"
                    iteration["error"] = job.error
                    iterations.append(iteration)
                    continue

                # For async providers, we'd need to poll -- skip for OpenSCAD
                if job.status.value != "succeeded":
                    iteration["status"] = "pending"
                    iteration["job_id"] = job.id
                    iterations.append(iteration)
                    # Can't iterate further on async providers in a sync loop
                    best_result = {"job": job.to_dict()}
                    break

                # Download and analyze (a GLB or OBJ as the STL beside it)
                try:
                    from kiln.format_conversion import convert_generated_result

                    dl, conversion = convert_generated_result(gen.download_result(job.id), tool="iterate_design")
                    if conversion:
                        iteration["conversion"] = conversion
                    analysis = analyze_mesh(dl.local_path)
                    iteration["analysis"] = {
                        "issues": analysis.printability_issues,
                        "triangles": analysis.triangle_count,
                        "volume_mm3": analysis.volume_mm3,
                        "dimensions_mm": analysis.dimensions_mm,
                    }
                    iteration["status"] = "succeeded"
                    iteration["file_path"] = dl.local_path

                    if analysis.mesh_check_score > best_score:
                        best_score = analysis.mesh_check_score
                        best_result = {
                            "job": job.to_dict(),
                            "result": dl.to_dict(),
                            "analysis": analysis.to_dict(),
                        }

                    # If score is good enough, stop iterating
                    if analysis.mesh_check_score >= 80:
                        iteration["outcome"] = "passed"
                        iterations.append(iteration)
                        break

                    # Generate improved prompt
                    if i < max_iterations - 1:
                        feedback = analyze_for_feedback(
                            dl.local_path,
                            original_prompt=current_prompt,
                            printability_report=analysis.to_dict(),
                        )
                        if feedback:
                            improved = generate_improved_prompt(
                                prompt,  # Use original, not enriched
                                feedback,
                                iteration=i + 2,
                                provider=provider,
                            )
                            current_prompt = improved.improved_prompt
                            iteration["outcome"] = "needs_improvement"
                            iteration["feedback_applied"] = len(feedback)
                        else:
                            iteration["outcome"] = "no_feedback"

                except Exception as exc:
                    iteration["status"] = "analysis_failed"
                    iteration["error"] = _plain_words.sentence(exc)

                iterations.append(iteration)

            if best_result is None:
                return _srv._error_dict("None of the attempts worked.", code="ITERATION_EXHAUSTED")

            # When the caller named a saved goal and the best round produced a mesh,
            # write the ``design_brief:<id>`` sidecar beside it.  Skipped when that
            # fails.
            _attach_brief_to_iteration_result(goal_id, best_result)

            # The quick mesh check that picked the best round stays in the
            # process (kiln.printability.RATING_KEYS); each round's outcome
            # and issues say how it went.
            response = {
                "success": True,
                "iterations": iterations,
                "iteration_count": len(iterations),
                "brief_id": goal_id or None,
                **best_result,
            }
            if material_basic is not None:
                # No material was picked for the part the prompt describes.
                response["material_basic"] = material_basic
            _recorded.say(response, made_of)
            # The best round is still a make: a piece left in the air is
            # said on it like on every other make door.
            from kiln.fusion_check import attach_fusion_report

            attach_fusion_report(
                response, best_result.get("result", {}).get("local_path"),
            )
            try:
                from kiln_pro.plugins.git_render_tools import (
                    attach_inspect_bundle,
                )

                return attach_inspect_bundle(
                    response,
                    level="full",
                    source_path=best_result.get("result", {}).get("local_path"),
                )
            except ImportError:
                return response

        # ------------------------------------------------------------------
        # optimize_print_orientation
        # ------------------------------------------------------------------

        @mcp.tool(annotations=destructive("Optimize print orientation"))
        def optimize_print_orientation(
            file_path: str,
            output_path: str = "",
            material: str = "",
            printer_id: str = "",
        ) -> dict:
            """Auto-rotate a mesh to minimize overhangs and maximize bed contact.

            Tests multiple candidate orientations and picks the one with the
            fewest overhangs and the most bed contact.  Re-orients the mesh
            and places it flat on the build plate (z_min = 0).

            ``printability_verdict`` / ``printability_verdict_text`` are the
            chosen orientation's verdict from ``analyze_printability`` itself,
            judged for ``material`` and ``printer_id`` — pass the same ones
            you gave ``analyze_printability`` and the two match.

            :param file_path: Path to the STL file.
            :param output_path: Output path.  Defaults to overwriting the input.
            :param material: Material the verdict is judged for.  Left empty,
                no plastic is assumed: the verdict is checked with general figures, no
                one plastic's, and ``no_plastic_named`` says so.
            :param printer_id: Optional printer the verdict is judged for.
            :returns: Dict with rotation angles, overhang stats, the
                printability verdict, and new dimensions.
            """
            if err := _srv._check_auth("generate"):
                return err
            try:
                from kiln.generation.validation import optimize_orientation
                from kiln.named_plastic import judged_for_any_plastic, say_when_unnamed

                with judged_for_any_plastic(material) as plastic:
                    result = optimize_orientation(
                        file_path,
                        output_path=output_path or None,
                        material=plastic,
                        printer_id=printer_id or None,
                    )
                response = say_when_unnamed(material, {"success": True, **result})
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", source_path=response.get("path"),
                    )
                except ImportError:
                    return response
            except Exception as exc:
                return _srv._error_dict(
                    f"Kiln couldn't find the best orientation: {_plain_words.said(exc)}.", code="ORIENT_ERROR"
                )

        # ------------------------------------------------------------------
        # check_print_readiness
        # ------------------------------------------------------------------

        @mcp.tool(annotations=creates("Check print readiness"))
        def check_print_readiness(
            file_path: str,
            auto_fix: bool = False,
            output_path: str = "",
            bed_x_mm: float = 0.0,
            bed_y_mm: float = 0.0,
            bed_z_mm: float = 0.0,
            printer_id: str = "",
            material: str = "",
        ) -> dict:
            """Single-call print readiness check with optional auto-repair.

            Checks the mesh is sound (parseable, manifold, no floating
            regions, no degenerate triangles, fits the build plate) and reads
            ``analyze_printability``'s verdict, which knows a short ceiling
            bridges.  ``can_print`` is true only when the mesh is sound and
            Kiln's verdict lets the part print, the same verdict the print
            pipeline refuses on.  ``verdict`` is ``ready_to_print``,
            ``printable_with_supports``, ``check_before_printing`` (the
            verdict asks for a check; ``can_print`` is false, and a print of
            it still starts on the person's yes, the check said in the
            approval),
            ``wont_print`` (sound, but it won't print as it is) or
            ``needs_fixes`` (a mesh fault, named in ``issues``).
            ``validate_and_prepare`` runs the full pre-print pipeline.

            ``bed_check`` says which bed the part was held to: ``printer_id``'s,
            else the person's own printer, else the three bed dimensions,
            which count only when no printer is on record.  With none of
            those ``bed_check.checked`` is false and no bed size is assumed:
            relay ``bed_check.note``, and never say the part fits a bed that
            was not checked.  ``bed_used.note`` says which bed was used and
            where it came from; relay it.

            With ``auto_fix=True``, automatically repairs degenerate triangles,
            closes holes, and removes floating regions.

            :param file_path: Path to mesh file.
            :param auto_fix: Attempt automatic repairs (default False).
            :param output_path: Where to write the fixed file.
            :param bed_x_mm: Build plate X dimension in mm.  Give all three
                bed dimensions, or none (0).  Used only when no printer is
                on record for this person; with one on record the part is
                checked against that printer's bed and this size is only
                mentioned.
            :param bed_y_mm: Build plate Y dimension in mm.
            :param bed_z_mm: Build plate Z dimension in mm.
            :param printer_id: Optional supported printer model id, or the
                name of a printer set up in Kiln.  When provided, printer
                intelligence supplies the build volume.
            :param material: Material the supports verdict and the
                ``printability_verdict`` are judged for (default ``"pla"``) —
                ``analyze_printability``'s own, so the two agree.
            :returns: Dict with can_print verdict, issues, and actions taken.
            """
            if auto_fix and (err := _srv._check_auth("generate")):
                return err
            try:
                from kiln.generation.validation import can_print_now

                stated = (bed_x_mm, bed_y_mm, bed_z_mm)
                if any(v < 0 for v in stated) or (any(stated) and not all(stated)):
                    return _srv._error_dict(
                        "Give all three bed dimensions in mm (`bed_x_mm`, `bed_y_mm`, `bed_z_mm`), or none of them.",
                        code="INVALID_ARGS",
                    )
                printer_bed_mm = stated if all(stated) else None

                # A named printer Kiln has no bed for is refused by name
                # here; the bed itself is chosen in can_print_now.
                from kiln.assumed_bed import NAMED_MODEL, PRINTER, assumed_bed

                bed = assumed_bed(printer_id or None, stated=printer_bed_mm)
                if printer_id and bed.source not in (PRINTER, NAMED_MODEL) and bed.no_bed_for is None:
                    _resolve_tool_build_volume(printer_id)
                resolved_model_id = None
                if printer_id and bed.source in (PRINTER, NAMED_MODEL):
                    from kiln.printers.bed_fit import resolve_build_volume

                    resolved = resolve_build_volume(printer_id)
                    resolved_model_id = resolved[0] if resolved else None

                from kiln.named_plastic import judged_for_any_plastic, say_when_unnamed

                with judged_for_any_plastic(material) as plastic:
                    response = say_when_unnamed(material, {
                        "success": True,
                        **can_print_now(
                            file_path,
                            auto_fix=auto_fix,
                            output_path=output_path or None,
                            printer_bed_mm=printer_bed_mm,
                            printer_id=printer_id or None,
                            material=plastic,
                        ),
                    })
                if resolved_model_id and bed.volume is not None:
                    response["bed_size_source"] = "printer_intelligence"
                    response["bed_size_model_id"] = resolved_model_id
                    response["bed_dims_mm"] = list(bed.volume)
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("fixed_file",),
                    )
                except ImportError:
                    return response
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _srv._error_dict(f"Kiln couldn't check whether it's ready to print: {_plain_words.said(exc)}.")

        # ------------------------------------------------------------------
        # estimate_support_material
        # ------------------------------------------------------------------

        @mcp.tool(annotations=read_only("Estimate support material"))
        def estimate_support_material(file_path: str) -> dict:
            """Estimate support material needed for a mesh.

            Analyzes overhang triangles and projects them to the build plate
            to estimate the volume and weight of support material required.

            :param file_path: Path to a mesh (.stl, .obj, .glb, .3mf) or a CAD
                file (.step, .stp), which is converted automatically.
            :returns: Dict with support volume (mm\u00b3), weight (g), and overhang stats.
            """
            # STEP in, mesh out, through the shared door.
            from kiln.step_import import resolve_mesh_input

            file_path, _conversion, _refusal = resolve_mesh_input(file_path)
            if _refusal:
                return _refusal

            try:
                from kiln.auto_orient import support_estimate_message
                from kiln.generation.validation import estimate_support_volume

                result = estimate_support_volume(file_path)
                message = support_estimate_message(
                    result["printability_verdict"], result["printability_verdict_text"],
                    result["support_reason"],
                    f"Estimated support volume: {result['support_volume_mm3']:.1f} mm3 "
                    f"({result['support_weight_g']:.1f} g)." if result["support_volume_mm3"] > 0 else "",
                )
                return {"success": True, **result, "message": message}
            except Exception as exc:
                return _srv._error_dict(
                    f"Kiln couldn't estimate the supports: {_plain_words.said(exc)}.", code="SUPPORT_ERROR"
                )

        _logger.debug("Registered design reasoning tools")


plugin = _DesignReasoningToolsPlugin()
