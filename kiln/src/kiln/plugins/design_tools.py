"""Design intelligence tools plugin — knowledge, constraints, recommendations.

Gives AI agents access to structured design knowledge so they can reason
about what makes a design *good* before generating geometry.  Agents query
material properties, design patterns, and functional constraints to produce
designs that are structurally sound, manufacturable, and fit for purpose.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` —
no manual imports needed.
"""

from __future__ import annotations

import logging
from typing import Any

from kiln import plain_words as _plain_words
from kiln.cost_estimator import PRINTER_WATTS, USD_PER_KWH
from kiln.tool_annotations import creates, read_only

_logger = logging.getLogger(__name__)


def _say_bed(response: dict[str, Any], stl_path: str) -> None:
    """Say on a compile's reply which bed the part was held to, if any
    (``bed_used``), and lead with it when the part does not fit that bed.
    Never raises."""
    try:
        from kiln.assumed_bed import REPLY_KEY, assumed_bed
        from kiln.printers.bed_fit import compute_mesh_bbox

        box = compute_mesh_bbox(stl_path)
        span = tuple(box[f"{a}_max"] - box[f"{a}_min"] for a in "xyz") if box else None
        bed = assumed_bed()
        response[REPLY_KEY] = bed.to_dict(span)
        misfit = bed.misfit(span)
        if misfit:
            response.setdefault("warnings", []).append(misfit)
            response["message"] = f"{misfit} {response.get('message') or ''}".strip()
    except Exception:  # noqa: BLE001 -- the compile is returned whatever this does
        _logger.debug("compile: bed not said", exc_info=True)


def _compile_failed(exc: BaseException) -> dict[str, Any]:
    """The reply for an OpenSCAD compile that failed with *exc*: the
    sentence for the person, and a code for the agent: the failure's own
    code when it names one, ``OPENSCAD_COMPILE_ERROR`` when OpenSCAD could
    not build the model, ``INTERNAL_ERROR`` for anything else."""
    code = getattr(exc, "code", None)
    if not isinstance(code, str) or not code:
        code = "OPENSCAD_COMPILE_ERROR" if isinstance(exc, ValueError) else "INTERNAL_ERROR"
    return {"success": False, "error": _plain_words.sentence(exc), "code": code, **_plain_words.detail_field(exc)}


def _public_template_summary(template: dict[str, Any]) -> dict[str, Any]:
    """Project a design PATTERN to its discovery fields.

    ``generatable`` and ``next_step`` ride along when the merged search
    put them there, because the one thing a caller must not have to
    guess is whether the id it just received can be rendered.
    """
    compatibility = template.get("material_compatibility") or {}
    summary = {
        "template_id": template.get("template_id"),
        "display_name": template.get("display_name"),
        "description": template.get("description"),
        "use_cases": list(template.get("use_cases") or []),
        "best_materials": list(compatibility.get("excellent") or []),
    }
    for label in ("generatable", "next_step"):
        if label in template:
            summary[label] = template[label]
    return summary


#: Told to every caller that receives a mixed result set.  The two
#: libraries answer different questions and only one of them renders.
_TEMPLATE_LIBRARY_GUIDANCE = (
    "Two kinds of result. generatable=true items are PARAMETRIC PARTS: "
    "pass the id to generate_from_template with the user's own "
    "dimensions and it renders a printable STL locally, free, with no "
    "AI provider. generatable=false items are DESIGN PATTERNS "
    "(snap fits, living hinges, press fits) — guidance for OpenSCAD you "
    "write yourself; generate_from_template does not accept them."
)


def _load_figure_miss(material: str, miss: Any) -> dict[str, Any]:
    """The answer when no load figure came back: the part is unchecked for
    the weight it will carry, and the reason, never a figure or a yes."""
    from kiln import served_answer

    text = served_answer.sentence(
        miss,
        feature="servers",
        on_the_line=f"A load figure says how much weight this {material} part can carry",
        cannot="size this part",
        wont="gives no load figure: treat the part as unchecked for the weight it will carry, never as able to hold it",
        then="ask again",
    )
    return {
        "success": False,
        "load_checked": False,
        "code": "LOAD_FIGURES_UNAVAILABLE",
        "error": text,
        "retryable": miss.no_answer,
        **served_answer.fields(miss),
    }


def _environment_check_miss(miss: Any) -> dict[str, Any]:
    """The answer when no environment check came back: the part is unchecked
    for where it will live, and the reason, never a verdict."""
    from kiln import served_answer

    text = served_answer.sentence(
        miss,
        feature="environment check",
        on_the_line="The environment check says whether this material suits where the part will live",
        cannot="make that check",
        wont="gives no verdict: treat the part as unchecked for that environment, never as recommended",
        then="ask again",
    )
    return {
        "success": False,
        "checked": False,
        "code": "ENVIRONMENT_CHECK_UNAVAILABLE",
        "error": text,
        "retryable": miss.no_answer,
        **served_answer.fields(miss),
    }


class _DesignToolsPlugin:
    """Design intelligence tools — knowledge, constraints, recommendations.

    Tools (FDM desktop):
        - analyze_design_requirements
        - build_generation_prompt
        - audit_original_design
        - get_material_design_profile
        - list_design_materials
        - recommend_design_material
        - estimate_structural_load
        - check_material_environment
        - get_design_template_info
        - list_design_templates_catalog
        - find_design_templates
        - match_design_requirements
        - validate_design_for_requirements
        - troubleshoot_print_issue
        - check_printer_material_compatibility
        - get_post_processing_guide
        - check_multi_material_pairing
        - get_print_diagnostic
        - estimate_print_cost_from_mesh
        - build_parametric_prompt
        - parse_scad_parameters
        - update_scad_parameter
        - validate_scad_parameters
        - list_design_components
        - match_design_components
        - compile_scad
        - tweak_and_compile_scad
        - analyze_scad_code
        - modify_scad_module
        - insert_into_scad
        - cache_design_with_source
        - get_design_source
    """

    @property
    def name(self) -> str:
        return "design_tools"

    @property
    def description(self) -> str:
        return "Design intelligence tools for constraint-aware design reasoning"

    def register(self, mcp: Any) -> None:
        """Register design intelligence tools with the MCP server."""

        @mcp.tool(annotations=read_only("Analyze design requirements"))
        def analyze_design_requirements(
            requirements: str,
            material: str | None = None,
        ) -> dict:
            """Analyze a functional requirement and return technical recommendations.

            This is the internal-lookup tool that resolves a natural-language
            requirement into material recommendations, applicable design
            patterns, dimensional constraints, print orientation rules, and
            expert guidance notes.

            For the user-facing flow — capturing what a user is making at the
            duty / environment / materials / safety layer and producing a
            saved goal that drives generation, the audit, and the post-print
            review — call ``design_session(verb="start", idea="...")`` first.
            That tool internally calls this one for technical lookups; agents
            calling ``analyze_design_requirements`` directly should treat it
            as a pre-design analysis pass, not the user-facing entry point.

            Examples:
                "shelf bracket that holds 10 lbs of books"
                "outdoor planter that holds water"
                "phone mount for car dashboard, survives summer heat"
                "snap-fit enclosure for a Raspberry Pi"
                "flexible phone case that absorbs drops"
                "cookie cutter, food safe"
                "decorative vase, looks premium"

            Args:
                requirements: Natural language description of what the object
                    needs to do — functional needs, environment, loads, etc.
                material: Optional material override (e.g. "petg"). If not
                    provided, the system recommends the best material.
            """
            from kiln.design_intelligence import get_design_constraints, with_design_notes_note

            try:
                analysis = get_design_constraints(
                    requirements,
                    material=material,
                )
                result = analysis.to_dict()
                result["success"] = True
                return with_design_notes_note(result)
            except Exception as exc:
                _logger.error(
                    "analyze_design_requirements failed: %s", exc, exc_info=True,
                )
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Build a generation prompt"))
        def build_generation_prompt(
            requirements: str,
            material: str | None = None,
            printer_model: str | None = None,
            provider: str | None = None,
        ) -> dict:
            """Build a design-aware generation prompt for original 3D creation.

            This is the best pre-generation tool for original designs. It takes
            a natural-language idea and appends manufacturing constraints,
            printer-fit limits, and material guidance, so the design you write
            is grounded in real printability constraints.

            ``provider`` sets the length budget. Use provider="openscad" for
            the full set of constraints, or omit it for the default limit.

            Args:
                requirements: Natural language description of the desired part.
                material: Optional material override (e.g. "petg").
                printer_model: Optional printer model ID (e.g. "bambu_a1").
                provider: Optional length budget, e.g. "openscad" (the
                    fullest) or the name of an attached outside service.
            """
            from kiln.design_intelligence import with_design_notes_note
            from kiln.generation_feedback import enhance_prompt_with_design_intelligence

            try:
                prompt = enhance_prompt_with_design_intelligence(
                    requirements,
                    material=material,
                    printer_model=printer_model,
                    provider=provider,
                )
                return with_design_notes_note({
                    "success": True,
                    "prompt": prompt.to_dict(),
                    "message": (
                        f"Built a design-aware prompt with "
                        f"{len(prompt.constraints_added)} constraints"
                        f"{f' for {provider} provider' if provider else ''}."
                    ),
                })
            except Exception as exc:
                _logger.error("Build generation prompt failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Audit an original design"))
        def audit_original_design(
            file_path: str,
            requirements: str,
            material: str | None = None,
            printer_model: str | None = None,
            build_volume_x: float | None = None,
            build_volume_y: float | None = None,
            build_volume_z: float | None = None,
            nozzle_diameter: float | None = None,
            layer_height: float | None = None,
            max_overhang_angle: float | None = None,
        ) -> dict:
            """Run a ruthless audit of an original design before printing.

            Combines design briefing, prompt enhancement, mesh validation,
            the printability check, orientation analysis, advanced diagnostics,
            and regeneration feedback into a single report.

            Use this after generating or modeling a new part to answer:
            "Is this genuinely ready to print, and if not, what exact changes
            should the agent make next?"

            The report says whether the design is ready
            (``ready_for_print``), what stops it (``blockers``), each thing
            that counts against it, in words (``readiness_reasons``), and
            what to do next (``next_actions``).

            Args:
                file_path: Path to STL or OBJ file.
                requirements: Functional requirements the design must satisfy.
                material: Optional material constraint (e.g. "petg").
                printer_model: Optional printer model ID (e.g. "bambu_a1").
                build_volume_x: Build volume X in mm, all three or none.
                    Used only when no printer is on record and
                    ``printer_model`` names none Kiln knows; a size given
                    beside a printer on record is only mentioned.
                build_volume_y: Build volume Y in mm, all three or none.
                    Used only when no printer is on record and
                    ``printer_model`` names none Kiln knows; a size given
                    beside a printer on record is only mentioned.
                build_volume_z: Build volume Z in mm, all three or none.
                    Used only when no printer is on record and
                    ``printer_model`` names none Kiln knows; a size given
                    beside a printer on record is only mentioned.
                nozzle_diameter: Nozzle diameter in mm.  Leave unset for the
                    nozzle Kiln has for ``printer_model``, else the stock
                    size; the report says which it used.
                layer_height: Layer height in mm.
                max_overhang_angle: Supportless overhang threshold in degrees.
                    Left out, the material's own limit.
            """
            from kiln.design_intelligence import with_design_notes_note
            from kiln.original_design import audit_original_design as _audit

            try:
                build_volume = None
                if (
                    build_volume_x is not None
                    and build_volume_y is not None
                    and build_volume_z is not None
                ):
                    build_volume = (
                        build_volume_x,
                        build_volume_y,
                        build_volume_z,
                    )

                audit = _audit(
                    file_path,
                    requirements,
                    material=material,
                    printer_model=printer_model,
                    build_volume=build_volume,
                    nozzle_diameter=nozzle_diameter,
                    layer_height=layer_height,
                    max_overhang_angle=max_overhang_angle,
                )
                result = audit.to_dict()
                result["success"] = True
                from kiln.assumed_bed import REPLY_KEY, assumed_bed

                result[REPLY_KEY] = assumed_bed(printer_model or None, stated=build_volume).to_dict()
                # The printability verdict leads, and a design that is not
                # ready says why: the one thing that stops it, or, when no
                # one thing does, everything that counts against it.
                gates = getattr(audit, "gates", None) or []
                blockers = getattr(audit, "blockers", None) or []
                said = next((g.message for g in gates if g.name == "printability"), "")
                other = next((b for b in blockers if b != said), None)
                rest = [
                    r for r in getattr(audit, "readiness_reasons", None) or [] if r != said
                ]
                if audit.ready_for_print:
                    outcome = "The design passes the audit."
                elif other:
                    outcome = f"Not ready for print: {other}"
                elif blockers or not rest:
                    outcome = "Not ready for print."
                else:
                    outcome = "Not ready for print. Together these count against it: " + " ".join(
                        r if r.endswith((".", "!", "?")) else f"{r}." for r in rest
                    )
                result["message"] = f"{said}  {outcome}".strip()
                # The part that was checked goes on the 3D stage beside the
                # answer; the stage reads the file this key names.
                result["stage_mesh_path"] = file_path
                return with_design_notes_note(result)
            except ValueError as exc:
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.error("Original design audit failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Get material design profile"))
        def get_material_design_profile(material: str) -> dict:
            """Compatibility lookup for a material's design profile.

            Returns the same fields as ``get_material_properties``: the
            public floor with the material's fuller record from Kiln's
            servers merged in, free with a free account.  When the record
            cannot be had the reply is the floor, ``record_in_hand`` is false
            and ``record_note`` says why.  For deeper engineering guidance,
            ask one specific question with ``answer_material_question``.

            Args:
                material: Material ID (for example ``"pla"`` or ``"petg"``).
            """
            from kiln.design_intelligence import get_public_material_profile

            try:
                profile = get_public_material_profile(material)
                if profile is None:
                    return {
                        "success": False,
                        "error": f"Unknown material: {material}.",
                    }
                from kiln._pro_material_properties_bridge import with_fuller_record

                result = with_fuller_record(profile.to_dict(), profile.material_id)
                result["success"] = True
                return result
            except Exception as exc:
                _logger.error("Material profile failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("List design materials"))
        def list_design_materials() -> dict:
            """List public material identifiers and safety/process summaries.

            Each entry carries the name, the food-contact word and the
            warping word from the public floor.  ``max_service_temp_c``
            appears only for a material whose fuller record is already in
            hand from an earlier lookup; ask ``get_material_properties`` for
            one material's record.
            """
            from kiln.design_intelligence import list_public_material_profiles

            try:
                from kiln._pro_material_properties_bridge import kept

                profiles = list_public_material_profiles()
                summaries = []
                for p in profiles:
                    summary = {
                        "material_id": p.material_id,
                        "display_name": p.display_name,
                        "category": p.category,
                        "food_safe": p.chemical.get("food_safe"),
                        "ease_of_print": p.thermal.get("warping_tendency"),
                    }
                    # Only a record already in hand; the list never asks per material.
                    in_hand = (kept(p.material_id) or {}).get("thermal") or {}
                    if in_hand.get("max_service_temp_c") is not None:
                        summary["max_service_temp_c"] = in_hand["max_service_temp_c"]
                    summaries.append(summary)
                return {
                    "success": True,
                    "materials": summaries,
                    "count": len(summaries),
                }
            except Exception as exc:
                _logger.error("List materials failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Recommend a design material"))
        def recommend_design_material(
            requirements: str,
            printer_has_enclosure: bool = False,
            printer_has_direct_drive: bool = True,
            max_hotend_temp_c: int = 300,
        ) -> dict:
            """Recommend material for engineering/functional parts (strength, heat, environment).

            Analyzes functional requirements and recommends the optimal
            material considering mechanical needs, environmental exposure,
            printer capabilities, and ease of printing.  Returns the top
            recommendation with reasoning, warnings, and alternatives.

            The pick is Kiln's, asked of Kiln's servers by a signed-in
            install (any plan).  When no pick comes (offline, signed out, no
            answer) the reply is basic (``basic: true``): the plastics this
            printer can melt, unranked, the cautions for this part in
            ``warnings``, and a ``message`` saying why there is no pick and
            what fixes it.

            **Which material tool to use:**

            - Designing a part and need engineering specs? → ``recommend_design_material`` (this tool)
            - Quick intent-based pick for your own printer? → ``recommend_material``
            - Ordering a print from a service? → ``suggest_material_for_order``

            Args:
                requirements: What the object needs to do (e.g. "hold 5 kg
                    of books on an outdoor shelf").
                printer_has_enclosure: Whether the printer has an enclosed
                    build chamber (needed for ABS, ASA, Nylon, PC).
                printer_has_direct_drive: Whether the printer has a direct
                    drive extruder (needed for TPU).
                max_hotend_temp_c: Maximum hotend temperature in Celsius.
            """
            from kiln.design_intelligence import basic_material_answer, material_pick_for_design

            try:
                rec, miss = material_pick_for_design(
                    requirements,
                    printer_has_enclosure=printer_has_enclosure,
                    printer_has_direct_drive=printer_has_direct_drive,
                    max_hotend_temp_c=max_hotend_temp_c,
                )
                if rec is None:
                    # No pick: the plastics this printer can melt, the
                    # cautions for this part, and why.
                    return basic_material_answer(requirements, max_hotend_temp_c, miss)
                result = rec.to_dict()
                result["success"] = True

                def _slug(obj):
                    """Extract a material slug from the recommendation
                    result's varied shapes (dict with material_id /
                    material / name keys, or a bare string)."""
                    if isinstance(obj, dict):
                        return (
                            obj.get("material_id")
                            or obj.get("material")
                            or obj.get("name")
                            or obj.get("display_name")
                        )
                    if isinstance(obj, str):
                        return obj
                    return None

                primary_slug = _slug(
                    result.get("material") or result.get("recommended_material")
                )

                # Food-safety floor: when the requirements imply food, drink,
                # mouth or pet contact, override a top pick rated not food
                # safe and keep only alternatives the rating allows.  Public
                # Kiln's rating and detector, so every install says the same.
                from kiln.material_safety import (
                    assess_food_safety,
                    filter_food_safe_materials,
                    use_case_implies_food_contact,
                )

                if use_case_implies_food_contact(requirements):
                    result["food_contact_use_case_detected"] = True
                    if primary_slug:
                        verdict = assess_food_safety(primary_slug)
                        result["food_safety"] = {
                            "primary_material": primary_slug,
                            "primary_material_verdict": verdict["verdict"],
                            "primary_material_warning": verdict["user_warning"],
                            "approved_alternatives": verdict["approved_alternatives"],
                        }
                        if verdict["verdict"] == "refuse":
                            warnings_list = result.setdefault("warnings", [])
                            warnings_list.insert(
                                0,
                                "FOOD-SAFETY OVERRIDE: " + verdict["user_warning"],
                            )
                            alts = verdict["approved_alternatives"]
                            if alts:
                                result["recommended_override"] = {
                                    "original_recommendation": primary_slug,
                                    "override_to": alts[0],
                                    "reason": "food_contact_safety",
                                }
                    raw_alts = result.get("alternatives") or []
                    if raw_alts and isinstance(raw_alts, list):
                        slugs = [_slug(a) for a in raw_alts]
                        safe_set = set(
                            filter_food_safe_materials(
                                [s for s in slugs if s], require="yes_or_conditional"
                            )
                        )
                        result["alternatives_food_safe_only"] = [
                            a for a, s in zip(raw_alts, slugs, strict=False) if s and s in safe_set
                        ]

                # Skin-contact floor (worn / handled against skin).  Free +
                # offline: the caution comes from the public skin_contact.json
                # floor, so it reaches every install without kiln-pro; when
                # kiln-pro is present the per-exposure verdict is layered on.
                # Advisory only — never asserts skin-safe, never blocks.
                from kiln.design_intelligence import (
                    _SKIN_CONTACT_LEAD,
                    _SKIN_CONTACT_TAIL,
                    get_skin_contact_floor,
                    use_case_implies_skin_contact,
                )
                if primary_slug and use_case_implies_skin_contact(requirements):
                    floor = get_skin_contact_floor(primary_slug)
                    if floor is not None:
                        sc = {
                            "material": floor.display_name,
                            "concern_level": floor.concern_level,
                            "honesty_note": floor.honesty_note,
                            "named_hazards": floor.named_hazards,
                            "refer_to_medical": floor.refer_to_medical,
                            "never_skin_safe": True,
                        }
                        # Say when the caution is inherited rather than written
                        # about this exact grade — the user should know which
                        # they are reading, and an inherited answer is still
                        # infinitely better than the silence this replaced.
                        if floor.is_uncharacterized:
                            sc["record_basis"] = "uncharacterized"
                        elif floor.inherited_from:
                            sc["record_basis"] = "inherited"
                            sc["inherited_from"] = floor.inherited_from
                        # Pro enrichment: the per-exposure verdict when
                        # kiln-pro is installed; free tier stops at the floor.
                        try:
                            from kiln_pro.skin_contact import engine as _skin  # noqa: WPS433

                            adv = _skin.free_floor_advisory(primary_slug, requirements)
                            if adv is not None:
                                sc["verdict"] = adv.get("verdict")
                                sc["exposure"] = adv.get("exposure")
                        except Exception:  # noqa: BLE001 — enrichment is best-effort; the floor stands
                            pass
                        result["skin_contact"] = sc
                        result.setdefault("warnings", []).append(
                            f"{_SKIN_CONTACT_LEAD} {floor.honesty_note or ''} {_SKIN_CONTACT_TAIL}"
                        )

                # Bonding caveat (reverse-link to the adhesive intelligence),
                # surfaced at material-selection time.  Two tiers from the
                # merged profile: Pro (overlay supplied a precise verdict) gets
                # the full block + caveat pointing at recommend_adhesive; free
                # (only the record's `hard_to_bond` flag)
                # gets a minimal block + an upgrade nudge.  The warning fires on
                # difficulty (hard/very_hard), never on primer_required alone,
                # so a flexible material (TPU) still warns.  Enrichment only —
                # never break the recommendation.
                try:
                    from kiln.design_intelligence import get_material_profile

                    profile = (
                        get_material_profile(primary_slug) if primary_slug else None
                    )
                    if profile is not None and not profile.bonding and rec.record_in_hand is not False:
                        # The gluing word is part of the material's served
                        # record; with no record in hand nothing is said here,
                        # and a record the pick already missed is not asked again.
                        from kiln._pro_material_properties_bridge import ask as _ask_record

                        record, _ = _ask_record(primary_slug, asked_by_user=False)
                        if record and record.get("bonding"):
                            profile.bonding = dict(record["bonding"])
                    if profile is not None and profile.bonding:
                        b = profile.bonding
                        if b.get("bonding_difficulty"):  # Pro overlay merged
                            result["bonding"] = {
                                "material": primary_slug,
                                "difficulty": b.get("bonding_difficulty"),
                                "primer_required": b.get("primer_required", False),
                                "recommended_primer": b.get("recommended_primer"),
                                "note": b.get("bonding_note"),
                                "for_details_use": "recommend_adhesive",
                            }
                        elif b.get("hard_to_bond"):  # the record's flag, no overlay depth
                            from kiln.tiers_and_terms import plan_offer

                            result["bonding"] = {"material": primary_slug, "hard_to_bond": True}
                            # The caveat below words the plan; the link rides
                            # only for a caller who would buy it.
                            if plan_offer("pro", "The adhesive that will hold it").buying:
                                result["bonding"]["upgrade_url"] = "https://kiln3d.com/pricing"
                        caveat = profile.bonding_caveat()
                        if caveat:
                            result.setdefault("warnings", []).insert(0, caveat)
                except Exception:  # noqa: BLE001 - enrichment must never break the rec
                    pass
                return result
            except Exception as exc:
                _logger.error("Material recommendation failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Estimate structural load"))
        def estimate_structural_load(
            material: str,
            cross_section_mm2: float,
            cantilever_length_mm: float,
            load_across_layers: bool = True,
        ) -> dict:
            """Estimate safe structural load for a cantilevered section.

            The figure is Kiln Pro's, worked
            out for this one part -- strength, sag and the arm's own weight,
            for any length of arm and size of section; below Pro the answer
            says the load was not checked.  A part whose arm cannot hold its
            own weight gets no figure: ``load_checked`` is false and
            ``message`` says why.  When the figure cannot be had (offline,
            signed out, no answer) the answer says why and that the part is
            unchecked.

            Args:
                material: Material ID (e.g. "petg", "nylon", "polycarbonate").
                cross_section_mm2: Effective load-bearing cross section in mm^2.
                cantilever_length_mm: Cantilever length in mm.
                load_across_layers: True when the load pulls the layer
                    interfaces apart (load along the build/Z direction —
                    the WEAK direction for FDM, so the figure is lower).
                    False when the load acts within the layer planes
                    (e.g. a bracket printed lying flat — the strong
                    direction). If unsure, leave True: it is the
                    conservative default.
            """
            from kiln.licensing import LicenseTier, check_tier

            try:
                from kiln.design_intelligence import load_table_materials, not_for_load, resolve_material_key

                # A material not made to carry weight gets no figure at any
                # plan, and no pitch for a plan that would not give one either.
                if (why := not_for_load(material)) is not None:
                    return {"success": True, "material": material, "load_checked": False, "message": why}
                known = resolve_material_key(material, {m: None for m in load_table_materials()})
                if known is None:
                    return {
                        "success": False,
                        "error": f"Unknown load table material: {material}. "
                        f"Available: {', '.join(load_table_materials())}.",
                    }
                # The figure is Kiln Pro's:
                # free is told, in words, that the load was not checked --
                # never a number it could read as a clearance.  The CALLER's
                # plan, through kiln.licensing: on Kiln's servers that is the
                # person asking, never the server's own sign-in.
                tier_ok, _tier_msg = check_tier(LicenseTier.PRO)
                if not tier_ok:
                    from kiln.design_intelligence import _is_pla_family
                    from kiln.load_bearing_detector import attach_load_bearing_nudge

                    unchecked = {
                        "success": True,
                        "material": material,
                        "load_checked": False,
                        "message": (
                            "Kiln doesn't check load on the free plan, so treat this part as "
                            "unverified for the weight it will carry."
                            + (" PLA sags over time under a load left on it." if _is_pla_family(material.lower()) else "")
                            + " Knocks, weight left on for months, humidity and any hardware bolted on all count against it."
                            + " Kiln Pro sizes it for the weight, how long it's held, and the way it's printed."
                        ),
                    }
                    return attach_load_bearing_nudge(unchecked, force=True, material=material)
                # The figure for THIS part is kiln-pro's, here or on Kiln's
                # servers (kiln._pro_load_bridge): the one door every caller
                # of the load figure goes through.
                from kiln._pro_load_bridge import load_figure

                estimate, miss = load_figure(
                    material,
                    cross_section_mm2,
                    cantilever_length_mm,
                    load_across_layers=load_across_layers,
                )
                if miss is not None:
                    return _load_figure_miss(material, miss)
                if estimate is None:
                    return {
                        "success": False,
                        "error": f"Unknown load table material: {material}. "
                        f"Available: {', '.join(load_table_materials())}.",
                    }
                # The caller holds Kiln Pro, so the answer is the figure and
                # its cautions, and no upgrade pitch: a pitch for a plan the
                # person already has reads as a broken product.  The free
                # answer above keeps it.
                return {**estimate, "success": True}
            except Exception as exc:
                _logger.error("Load estimation failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Check material for an environment"))
        def check_material_environment(
            material: str,
            environment: str,
            requirements: list[str] | None = None,
        ) -> dict:
            """Check whether a material is compatible with an environment, and
            optionally whether it meets the rules the part must meet.

            Kiln answers for the one material and the sentence given: a
            rating for each thing the sentence names (sunlight, water,
            vibration, wear, heat and cold, chemicals), the warnings that go
            with them and ``overall_verdict``.  Every caller gets every
            warning.  A verdict that a chemical is fine is part of Kiln
            Business; without it the chemical's
            rating says no warning is on file, ``warnings`` says so once and
            ``overall_verdict`` is never ``recommended`` on that chemical's
            account.  When the check cannot be made (offline, signed out, no
            answer) the reply says why, ``checked`` is false and there is no
            verdict: the part is unchecked for that environment.

            Args:
                material: Material ID from the design knowledge base.
                environment: Natural language environment description.
                requirements: Optional rules to check the material against
                    before printing: any of ``food_safe``, ``reach``,
                    ``rohs``, ``flame_retardant``, ``uv``.  The answer comes
                    back under ``rule_checks``: the material's warnings
                    always, and a meets / does-not-meet verdict with its
                    reason where the plan includes it; when the check cannot
                    be made, ``rule_checks.checked`` is false and no
                    requirement is called met.
            """
            from kiln import _pro_environment_bridge as _environment

            try:
                answer, miss = _environment.check(material, environment)
                if miss is not None:
                    if miss.code == _environment.REFUSED_CODE:
                        return {"success": False, "code": miss.code, "error": miss.detail}
                    return _environment_check_miss(miss)
                if not answer.get("known"):
                    return {
                        "success": False,
                        "error": f"Unknown material: {material}. "
                        "Available: pla, petg, abs, tpu, asa, nylon, polycarbonate.",
                    }
                result = {key: answer[key] for key in _environment.REPLY_KEYS if key in answer}
                result["success"] = True
                # One chemical at a time, with its reasons, is another door;
                # this reply carries only the pointer to it.  The plan a
                # verdict is part of is said by the answer itself when it
                # holds one back, so it is said here only when it was not.
                pointer = (
                    "For a specific reagent (diesel, acetone, bleach, vinegar, "
                    "UV …) with a cited verdict and the as-printed caveat, use "
                    "check_chemical_resistance."
                )
                if "chemical_verdicts_gated" not in result:
                    from kiln.tiers_and_terms import plan_offer

                    plan = plan_offer("business", "A cited verdict for a specific reagent").nudge(
                        "Safety warnings are free; "
                        "curated verdicts are part of Kiln Business: "
                        "https://kiln3d.com/pricing."
                    )
                    if plan:
                        pointer = f"{pointer} {plan}"
                result["cited_chemical_resistance"] = pointer
                if requirements:
                    from kiln._pro_material_rules_bridge import rule_checks

                    result["rule_checks"] = rule_checks(material, list(requirements))
                return result
            except Exception as exc:
                _logger.error(
                    "Environment compatibility check failed: %s",
                    exc,
                    exc_info=True,
                )
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        def get_printer_design_capabilities(printer_id: str) -> dict:
            """Get the design capability profile for a printer.

            Args:
                printer_id: Printer profile ID (e.g. "bambu_x1c", "voron_2").
            """
            from kiln.design_intelligence import (
                get_printer_design_profile,
                list_printer_profiles,
            )

            try:
                profile = get_printer_design_profile(printer_id)
                if profile is None:
                    available = [p.printer_id for p in list_printer_profiles()]
                    return {
                        "success": False,
                        "error": f"Unknown printer: {printer_id}. "
                        f"Available: {', '.join(available)}.",
                    }
                result = profile.to_dict()
                result["success"] = True
                return result
            except Exception as exc:
                _logger.error(
                    "Printer capability lookup failed: %s",
                    exc,
                    exc_info=True,
                )
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        def list_printer_design_profiles() -> dict:
            """List all known printer design capability profiles."""
            from kiln.design_intelligence import list_printer_profiles

            try:
                profiles = list_printer_profiles()
                return {
                    "success": True,
                    "profiles": [p.to_dict() for p in profiles],
                    "count": len(profiles),
                }
            except Exception as exc:
                _logger.error(
                    "List printer profiles failed: %s",
                    exc,
                    exc_info=True,
                )
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Get design template info"))
        def get_design_template_info(template: str) -> dict:
            """Look up one design template by id — parametric part or pattern.

            Resolves an id from EITHER library and says which it came
            from, so a caller never has to know in advance:

            * a PARAMETRIC PART (``generatable: true``) comes back with
              its full parameter list — names, defaults, and units — which
              is what you need to fill in the user's own dimensions and
              call ``generate_from_template``.
            * a DESIGN PATTERN (``generatable: false``) comes back with
              its use cases, material compatibility, and print
              orientation.  Patterns are guidance for OpenSCAD you write
              yourself; ``generate_from_template`` does not accept them.

            Args:
                template: Template identifier, from either library —
                    e.g. "shelf_bracket" (part) or "snap_fit_cantilever"
                    (pattern).  Use ``find_design_templates`` to search.
            """
            from kiln.design_intelligence import (
                get_generatable_design_template,
                get_public_design_template,
                list_generatable_design_templates,
                list_public_design_templates,
            )

            try:
                # Parametric parts first: they are the larger library and
                # the one a caller can actually render.
                part = get_generatable_design_template(template)
                if part is not None:
                    return {"success": True, **part}

                record = get_public_design_template(template)
                if record is None:
                    parts = [
                        item["template_id"]
                        for item in list_generatable_design_templates()
                    ]
                    patterns = [
                        item["template_id"]
                        for item in list_public_design_templates()
                    ]
                    return {
                        "success": False,
                        "error": (
                            f"Unknown template: {template}. "
                            f"Parametric parts: {', '.join(parts)}. "
                            f"Design patterns: {', '.join(patterns)}."
                        ),
                    }
                result = dict(record)
                result["success"] = True
                result["generatable"] = False
                result["next_step"] = (
                    "This is a design pattern, not a renderable part — "
                    "generate_from_template does not accept it. Apply the "
                    "guidance in OpenSCAD you write, then compile_scad."
                )
                return result
            except Exception as exc:
                _logger.error("Design template failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Browse design templates"))
        def list_design_templates_catalog() -> dict:
            """Browse the whole design-template library, both kinds.

            Returns every PARAMETRIC PART Kiln can render on its own —
            brackets, bins, stands, cases, hooks, jigs, clamps, plumbing
            and garden parts — followed by the DESIGN PATTERNS that are
            guidance rather than geometry.  Every entry carries a
            ``generatable`` flag and the call to make next.

            The parametric parts are FREE and need no AI provider: they
            compile locally through OpenSCAD.  Reach for one whenever a
            user wants a functional part to their own dimensions, and
            offer it before writing OpenSCAD from scratch — it is
            faster and every part in the library is print-verified.

            Use ``find_design_templates(use_case)`` to search rather than
            reading the whole catalog.
            """
            from kiln.design_intelligence import (
                list_generatable_design_templates,
                list_public_design_templates,
            )

            try:
                parts = list_generatable_design_templates()
                patterns = [
                    _public_template_summary(template)
                    for template in list_public_design_templates()
                ]
                for pattern in patterns:
                    pattern["generatable"] = False
                summaries = parts + patterns
                return {
                    "success": True,
                    "templates": summaries,
                    "count": len(summaries),
                    "generatable_count": len(parts),
                    "pattern_count": len(patterns),
                    "guidance": _TEMPLATE_LIBRARY_GUIDANCE,
                }
            except Exception as exc:
                _logger.error("List templates failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Find design templates"))
        def find_design_templates(use_case: str) -> dict:
            """Find a ready-made parametric part for what the user is making.

            CALL THIS FIRST whenever a user asks for a FUNCTIONAL PART to
            their own dimensions — a bracket that holds a shelf, a bin
            that fits a drawer, a clip for an 8 mm cable, a case for a
            board, an adapter between two hose sizes.  Kiln ships a
            library of print-verified parametric parts; offering one is
            faster and more reliable than writing OpenSCAD from scratch,
            it is FREE, and it needs no AI provider or API key.  Do not
            wait to be asked whether a template exists — search, and if
            something fits, offer it.

            Ranked best match first, across both libraries:

            * ``generatable: true`` — a PARAMETRIC PART.  The result
              carries its parameters, so you can fill in the user's
              dimensions and call ``generate_from_template(template_id, {...})``
              to render a printable STL.
            * ``generatable: false`` — a DESIGN PATTERN (snap fit, living
              hinge, press fit).  Guidance for OpenSCAD you write
              yourself; ``generate_from_template`` does not accept it.

            No match is a normal answer, not a failure — fall back to
            writing OpenSCAD and compiling with ``compile_scad``.

            Args:
                use_case: What the user is making, in their words —
                    e.g. "shelf bracket", "storage bin", "cable clip",
                    "enclosure", "gear train", "hose adapter".
            """
            from kiln.design_intelligence import search_all_design_templates

            try:
                found = search_all_design_templates(use_case)
                parts = found["generatable"]
                patterns = [
                    _public_template_summary(template)
                    for template in found["patterns"]
                ]
                templates = parts + patterns
                return {
                    "success": True,
                    "templates": templates,
                    "count": len(templates),
                    "generatable_count": len(parts),
                    "pattern_count": len(patterns),
                    "guidance": _TEMPLATE_LIBRARY_GUIDANCE,
                }
            except Exception as exc:
                _logger.error("Find templates failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Match design requirements"))
        def match_design_requirements(description: str) -> dict:
            """Identify which functional requirements apply to a design task.

            Scans natural language for requirement triggers (load bearing,
            watertight, outdoor, food safe, heat resistant, flexible, impact
            resistant, precision, aesthetic) and returns matched constraint
            sets with rules and guidance.

            Use this to understand WHAT constraints apply before getting
            the full design brief.

            Args:
                description: What the object needs to do (e.g. "outdoor
                    hook that holds a heavy hanging planter").
            """
            from kiln.design_intelligence import match_requirements, with_design_notes_note

            try:
                matched = match_requirements(description)
                return with_design_notes_note({
                    "success": True,
                    "matched_requirements": [m.to_dict() for m in matched],
                    "count": len(matched),
                })
            except Exception as exc:
                _logger.error("Match requirements failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}


        @mcp.tool(annotations=read_only("Validate design against requirements"))
        def validate_design_for_requirements(
            file_path: str,
            requirements: str,
            material: str | None = None,
        ) -> dict:
            """Validate a 3D model against functional design requirements.

            Checks that a generated STL/OBJ model meets the structural,
            dimensional, and manufacturability constraints implied by the
            requirements.  Returns pass/fail per check with specific fix
            suggestions for any failures.

            Call this AFTER generating a model and BEFORE printing it.
            If validation fails, use the fix suggestions to improve the
            generation prompt and regenerate.

            Args:
                file_path: Path to STL or OBJ file.
                requirements: Same requirements text used for analyze_design_requirements.
                material: Optional material (e.g. "petg").
            """
            from kiln.design_validator import validate_design

            try:
                report = validate_design(
                    file_path,
                    requirements,
                    material=material,
                )
                result = report.to_dict()
                result["success"] = True
                return result
            except ValueError as exc:
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.error("Design validation failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}


        # ── Troubleshooting, compatibility, and diagnostics ──────────────

        @mcp.tool(annotations=read_only("Troubleshoot a print issue"))
        def troubleshoot_print_issue(
            material: str,
            symptom: str,
        ) -> dict:
            """Diagnose a 3D printing problem by material and symptom.

            Searches the troubleshooting knowledge base for matching issues
            and returns root causes, prioritized fixes, prevention tips, and
            storage advice for that specific symptom.  The fixes and the
            storage advice come from Kiln's servers
            for any signed-in account; an answer made without them says why
            in ``fixes_note``; relay it, never as "nothing to fix".

            Use this when a user reports a print failure, quality issue, or
            asks "why is my print doing X?"

            Examples:
                material="pla", symptom="stringing"
                material="petg", symptom="poor layer adhesion"
                material="abs", symptom="warping"
            Args:
                material: Material ID (e.g. "pla", "petg", "abs", "tpu",
                    "nylon", "polycarbonate", "asa", "cf_nylon").
                symptom: Symptom keywords to search for (e.g.
                    "stringing", "warping", "clog", "brittle").
            """
            from kiln.design_intelligence import troubleshoot_print_issue as _troubleshoot

            try:
                if not isinstance(symptom, str) or not symptom.strip():
                    return {
                        "success": False,
                        "error": "symptom is required for troubleshooting.",
                    }
                result = _troubleshoot(material, symptom.strip())
                if result is None:
                    from kiln.catalog_keys import suggest_material_keys
                    from kiln.design_intelligence import list_troubleshooting_materials

                    known = list_troubleshooting_materials()
                    nearest = suggest_material_keys(material, known)
                    hint = (
                        f" Did you mean: {', '.join(nearest)}?" if nearest
                        else f" Available: {', '.join(known)}"
                    )
                    return {
                        "success": False,
                        "error": f"No troubleshooting data for '{material}'.{hint}",
                        "suggested_material_ids": nearest,
                    }
                out = result.to_dict()
                out["success"] = True
                out["match_count"] = len(result.matched_issues)
                return out
            except Exception as exc:
                _logger.error("Troubleshoot failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Check printer material compatibility"))
        def check_printer_material_compatibility(
            printer: str,
            material: str,
        ) -> dict:
            """Check if a specific printer can handle a material.

            Returns compatibility status (compatible / needs_upgrade /
            not_compatible), any required hardware upgrades (enclosure,
            hardened nozzle, dry box), and practical notes.

            Use this when a user asks "can my Ender 3 print nylon?" or
            another specific printer/material question.

            Args:
                printer: Printer model ID (e.g. "ender3", "bambu_x1c",
                    "prusa_mk4", "voron_2"). Use underscores, lowercase.
                material: Material to check (e.g. "nylon", "abs").
            """
            from kiln.design_intelligence import (
                check_printer_material_compatibility as _check_compat,
            )
            from kiln.design_intelligence import (
                list_compatibility_printers,
            )

            try:
                if not isinstance(material, str) or not material.strip():
                    return {
                        "success": False,
                        "error": "material is required for compatibility checks.",
                    }
                report = _check_compat(printer, material.strip())
                if report is None:
                    available = ", ".join(list_compatibility_printers())
                    return {
                        "success": False,
                        "error": f"No compatibility data for printer '{printer}'. "
                        f"Available: {available}",
                    }
                out = report.to_dict()
                out["success"] = True
                if out.get("resolved_from") == "default":
                    # A printer Kiln knows, answered from the generic floor:
                    # say why its own answer did not come, once.
                    from kiln.design_intelligence import compat_floor_reason

                    reason = compat_floor_reason(printer)
                    if reason is not None:
                        out["note"] = reason["line"]
                        if reason.get("why_generic"):
                            out["why_generic"] = reason["why_generic"]
                            # The miss this note names, set as an answer made
                            # here carries it, so it is said once.
                            out["why"] = reason["why_generic"]
                            out["why_code"] = reason.get("why_code", "")
                else:
                    # This printer's verdict without its notes: say why.
                    from kiln.design_intelligence import compat_notes_note

                    out.update(compat_notes_note(report))
                return out
            except Exception as exc:
                _logger.error("Compatibility check failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Post-processing guide"))
        def get_post_processing_guide(
            material: str,
            goal: str | None = None,
        ) -> dict:
            """Get bounded public post-processing help for one goal.

            Pass ``surface_finish``, ``paint``, ``strengthen``, or the name of
            one listed technique. Omitting ``goal`` returns a compact
            compatibility overview rather than the complete guide.  Every
            technique named carries its safety notes, and so does every way
            of strengthening that carries a caution (annealing, where it is
            suggested).  Each strengthening method says its effect in words.

            Free on every plan with a Kiln account.  Below Kiln Business a
            seat gets the full guide for a few distinct plastics a day; past
            that the answer is ``general: true``: ``techniques`` and
            ``strengthening_cautions``, each with its safety notes only, and
            ``message`` saying so and when it renews.  Relay the safety notes
            whole.

            When Kiln's finishing guide cannot be had (offline, signed out, no
            answer), the answer is ``basic: true``: ``techniques``, each finish
            the plastic takes with its safety notes, and ``strengthening_cautions``, each
            caution about strengthening it (only the one finish named, when
            ``goal`` names one of them), or ``steps``, one general step with its
            safety notes for a plastic not listed; and ``message`` saying why
            the rest of the guide is missing and how to get it.  Relay the
            safety notes whole and the rest as missing, never as this
            plastic's full guide.

            Args:
                material: Material ID (e.g. "pla", "abs", "petg", "nylon").
                goal: Optional: ``"surface_finish"``, ``"paint"``,
                    ``"strengthen"``, or the name of one technique from the
                    overview.  Omit for the compact overview.
            """
            from kiln import _pro_finishing_bridge as finishing
            from kiln.design_intelligence import _upgrade_hint
            from kiln.tiers_and_terms import plan_offer

            try:
                refused = finishing.refusal_for(material, goal)
                if refused is not None:
                    return {"success": False, "error": refused}
                asked = finishing.guide(material, goal)
                if asked.answer is None:
                    if asked.error is not None:
                        return {"success": False, "error": asked.error}
                    return finishing.basic_guide(asked.miss, material, goal)
                reply = finishing.reply_from(asked.answer)
                # The hint rides only for a caller who would buy the plan.
                if not reply.get("general") and plan_offer("pro", "Checked finishing steps").buying:
                    reply["upgrade_hint"] = _upgrade_hint("post_processing")
                return reply
            except Exception as exc:
                _logger.error("Post-processing guide failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Check multi-material pairing"))
        def check_multi_material_pairing(
            material_a: str,
            material_b: str,
        ) -> dict:
            """Check if two materials can be co-printed in dual extrusion.

            Returns compatibility (yes/no), interface adhesion quality,
            notes on temperature management, and soluble support dissolution
            instructions when applicable.  A filled filament (carbon, glass,
            wood or metal) also gets ``hardware_warnings`` saying it needs a
            hardened nozzle.

            When Kiln's pairing verdict cannot be had (offline, signed out,
            no answer, refused), the answer is ``basic: true``:
            ``compatible`` is ``null``, never a yes; ``notes`` says what the
            two materials' nozzle temperature ranges alone show; ``caution``
            says why the verdict is missing and how to get it.  Relay it as
            unjudged.  A material name longer than 64 characters is refused
            (``code: "INVALID_INPUT"``).

            Use this when a user asks "can I print PLA with TPU?" or
            "what support material works with ABS?" or planning any
            multi-material / dual-extrusion print.

            Args:
                material_a: First material (e.g. "pla", "abs").
                material_b: Second material (e.g. "tpu", "hips", "pva").
            """
            from kiln._pro_material_pairing_bridge import name_problem
            from kiln.design_intelligence import check_multi_material_compatibility

            problem = name_problem(material_a, material_b)
            if problem is not None:
                # Refused before anything is asked; the sentence repeats no name.
                return {"success": False, "code": "INVALID_INPUT", "error": problem}
            try:
                report = check_multi_material_compatibility(material_a, material_b)
                out = report.to_dict()
                out["success"] = True
                return out
            except Exception as exc:
                _logger.error("Multi-material check failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Print diagnostic"))
        def get_print_diagnostic(
            material: str,
            symptom: str,
            printer: str | None = None,
        ) -> dict:
            """Get a comprehensive print diagnostic combining multiple knowledge sources.

            This is the PRIMARY tool for debugging print problems.  Combines
            troubleshooting data (symptom matching, root causes, fixes),
            printer compatibility (upgrade requirements, known issues),
            storage advice (how to store it, humidity limits), and
            post-processing tips (strengthening options) into a single
            actionable response.

            Call this FIRST when a user reports any print quality problem.
            It cross-references all knowledge sources so the agent doesn't
            need to make multiple tool calls.  The fixes and the storage
            advice come from Kiln's servers for any signed-in
            account; an answer made without them says why in
            ``fixes_note``.  When Kiln's finishing guide
            cannot be had (offline, signed out, no answer),
            ``post_processing_tips`` holds one line saying why instead of
            tips; relay it as missing, never as "no tip applies".

            Examples:
                material="petg", symptom="stringing", printer="ender3"
                material="abs", symptom="warping", printer="bambu_a1"
                material="nylon", symptom="brittle"

            Args:
                material: Material being printed (e.g. "pla", "petg").
                symptom: What's going wrong (e.g. "stringing", "warping",
                    "poor adhesion", "clog", "brittle").
                printer: Optional printer model for compatibility context
                    (e.g. "ender3", "bambu_x1c").
            """
            from kiln.design_intelligence import (
                get_print_diagnostic as _get_diagnostic,
            )
            from kiln.design_intelligence import (
                list_troubleshooting_materials,
            )

            try:
                if not isinstance(symptom, str) or not symptom.strip():
                    return {
                        "success": False,
                        "error": "symptom is required for print diagnostics.",
                    }
                result = _get_diagnostic(
                    material,
                    symptom=symptom.strip(),
                    printer_id=printer,
                )
                if result is None:
                    available = ", ".join(list_troubleshooting_materials())
                    return {
                        "success": False,
                        "error": f"No data for material '{material}'. "
                        f"Available: {available}",
                    }
                out = result.to_dict()
                out["success"] = True
                out["issue_count"] = len(result.matched_issues)
                return out
            except Exception as exc:
                _logger.error("Print diagnostic failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        # ── Cost estimation ─────────────────────────────────────────────────

        @mcp.tool(annotations=read_only("Estimate print cost"))
        def estimate_print_cost_from_mesh(
            file_path: str,
            material: str = "",
            infill_percent: float = 20.0,
            wall_layers: int = 3,
            layer_height_mm: float = 0.2,
            nozzle_mm: float | None = None,
            include_supports: bool = False,
            support_density: float = 15.0,
            adhesion_type: str = "none",
            electricity_rate: float = USD_PER_KWH,
            printer_wattage: float = PRINTER_WATTS,
        ) -> dict:
            """Estimate total print cost from a 3D model file.

            Calculates material, support, adhesion, and electricity costs directly
            from mesh geometry — no G-code or slicing required. Includes a detailed
            cost breakdown and actionable recommendations to reduce cost.

            Supported materials: pla, pla+, petg, abs, tpu, asa, nylon, pc,
            cf-pla, silk-pla, hips, pva, pp, peek.

            Args:
                file_path: Path to a mesh (.stl, .obj, .glb, .3mf) or a CAD
                    file (.step, .stp), which is converted automatically.
                material: The plastic the cost is for. Name it: called without one, Kiln asks which and works nothing out.
                infill_percent: Interior fill percentage 0-100 (default 20).
                wall_layers: Number of perimeter shells (default 3).
                layer_height_mm: Layer height in mm (default 0.2).
                nozzle_mm: Nozzle diameter in mm.  Leave unset for the only
                    printer Kiln knows of, else 0.4; ``nozzle`` in the reply
                    says which.
                include_supports: Estimate support material cost (default False).
                support_density: Support infill percentage (default 15).
                adhesion_type: Bed adhesion type: "none", "brim", or "raft".
                electricity_rate: Electricity cost in $/kWh (default: the US average).
                printer_wattage: Printer power consumption in watts (default 120).
            """
            from kiln.named_plastic import ask_when_unnamed

            if ask := ask_when_unnamed(material):
                return ask
            from kiln.assumed_nozzle import assumed_nozzle
            from kiln.cost_estimator import CostEstimator

            # STEP in, mesh out — the one shared door, so a part that arrives
            # as CAD is estimated as it is instead of refused layers down.
            from kiln.step_import import resolve_mesh_input

            file_path, _conversion, _refusal = resolve_mesh_input(file_path)
            if _refusal:
                return _refusal

            try:
                nozzle = assumed_nozzle(None, stated=nozzle_mm, or_only_printer=True)
                estimator = CostEstimator()
                estimate = estimator.estimate_from_mesh(
                    file_path,
                    material=material,
                    infill_percent=infill_percent,
                    wall_layers=wall_layers,
                    layer_height_mm=layer_height_mm,
                    nozzle_mm=nozzle.diameter_mm,
                    include_supports=include_supports,
                    support_density=support_density,
                    adhesion_type=adhesion_type,
                    electricity_rate=electricity_rate,
                    printer_wattage=printer_wattage,
                )
                result = estimate.to_dict()
                result["success"] = True
                result["nozzle"] = nozzle.to_dict()
                return result
            except FileNotFoundError as exc:
                _logger.error("Cost estimation file not found: %s", exc)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except ValueError as exc:
                _logger.error("Cost estimation invalid input: %s", exc)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.error("Cost estimation failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        # ── Parametric OpenSCAD tools ──────────────────────────────────────

        @mcp.tool(annotations=read_only("Build a parametric prompt"))
        def build_parametric_prompt(
            requirements: str,
            material: str | None = None,
            printer_model: str | None = None,
        ) -> dict:
            """Build a prompt optimized for parametric OpenSCAD code generation.

            Returns an enhanced prompt with OpenSCAD-specific instructions that
            guide AI to produce well-structured parametric code with named
            variables, descriptive comments, and material-aware design limits.

            Use this instead of build_generation_prompt when you want the AI to
            generate editable OpenSCAD code rather than a mesh file.

            Args:
                requirements: Natural language description of the desired part.
                material: Optional material override (e.g. "petg").
                printer_model: Optional printer model ID (e.g. "bambu_a1").
            """
            from kiln.design_intelligence import with_design_notes_note
            from kiln.generation_feedback import build_parametric_generation_prompt

            try:
                prompt = build_parametric_generation_prompt(
                    requirements,
                    material=material,
                    printer_model=printer_model,
                )
                return with_design_notes_note({
                    "success": True,
                    "prompt": prompt.to_dict(),
                    "message": (
                        f"Built parametric OpenSCAD prompt with "
                        f"{len(prompt.constraints_added)} design constraints."
                    ),
                })
            except Exception as exc:
                _logger.error("Build parametric prompt failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Parse OpenSCAD parameters"))
        def parse_scad_parameters(scad_code: str) -> dict:
            """Parse parameter variables from OpenSCAD code.

            Extracts named dimension variables from the top of an OpenSCAD
            file, including their values, units, descriptions, and valid
            ranges (if annotated in comments).

            Use this after generating OpenSCAD code to discover which
            parameters can be adjusted. A parameter computed from others
            (``inner = outer - 2*wall;``) is returned with ``derived: true``,
            its ``expression`` and ``depends_on``; it moves when those
            change and cannot be set directly.

            Args:
                scad_code: OpenSCAD source code string.
            """
            from kiln.parametric import parse_openscad_parameters

            try:
                params = parse_openscad_parameters(scad_code)
                return {
                    "success": True,
                    "parameters": [p.to_dict() for p in params],
                    "count": len(params),
                    "message": f"Found {len(params)} adjustable parameters.",
                }
            except Exception as exc:
                _logger.error("Parse SCAD parameters failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Change an OpenSCAD parameter"))
        def update_scad_parameter(
            scad_code: str,
            parameter_name: str,
            new_value: float,
        ) -> dict:
            """Update a parameter value in OpenSCAD code.

            Finds the named variable declaration and replaces its value,
            preserving comments and formatting. Use this to tweak dimensions
            without regenerating the entire model. A derived parameter is
            refused with a message naming its formula and the parameters to
            change instead.

            Args:
                scad_code: OpenSCAD source code string.
                parameter_name: Name of the variable to update.
                new_value: New numeric value for the parameter.
            """
            from kiln.parametric import update_openscad_parameter

            try:
                updated = update_openscad_parameter(scad_code, parameter_name, new_value)
                return {
                    "success": True,
                    "updated_code": updated,
                    "message": f"Updated {parameter_name} to {new_value}.",
                }
            except ValueError as exc:
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.error("Update SCAD parameter failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Validate OpenSCAD parameters"))
        def validate_scad_parameters(
            scad_code: str,
            material: str | None = None,
        ) -> dict:
            """Validate OpenSCAD parameters against material design limits.

            Checks if parameter values (wall thickness, hole diameter, etc.)
            violate the design limits for the specified material. Catches
            issues before compilation and printing.

            Args:
                scad_code: OpenSCAD source code string.
                material: Optional material ID (e.g. "pla", "petg") to check
                    against material-specific limits.
            """
            from kiln.parametric import validate_openscad_parameters

            try:
                warnings = validate_openscad_parameters(scad_code, material=material)
                return {
                    "success": True,
                    "warnings": [w.to_dict() for w in warnings],
                    "count": len(warnings),
                    "valid": len(warnings) == 0,
                    "message": (
                        "All parameters within limits."
                        if not warnings
                        else f"Found {len(warnings)} parameter warnings."
                    ),
                }
            except Exception as exc:
                _logger.error("Validate SCAD parameters failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        # ── Library component tools ─────────────────────────────────────

        @mcp.tool(annotations=read_only("List design components"))
        def list_design_components(category: str | None = None) -> dict:
            """List available pre-built OpenSCAD components from bundled libraries.

            Kiln bundles BOSL2 OpenSCAD libraries with pre-built
            components for gears, threads, screws, bearings, hinges, and more.
            These components produce proven geometry — much better than
            generating complex mechanical parts from scratch.

            Categories: mechanical, fasteners, electronics

            Args:
                category: Optional filter by category. If not provided, lists
                    all available components.
            """
            from kiln.components import list_components

            try:
                components = list_components(category=category)
                return {
                    "success": True,
                    "components": [c.to_dict() for c in components],
                    "count": len(components),
                    "message": (
                        f"Found {len(components)} available components"
                        f"{f' in category {category!r}' if category else ''}."
                    ),
                }
            except Exception as exc:
                _logger.error("List components failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Match design components"))
        def match_design_components(description: str) -> dict:
            """Find pre-built library components matching a design description.

            Given a natural language description of what you want to build,
            identifies which bundled OpenSCAD library components can be used.
            Returns import lines, example usage, parameters, and guidance
            for each matching component.

            Examples:
                "hand crank with a gear" → finds spur_gear
                "box with a hinge" → finds knuckle_hinge
                "mounting bracket with screw holes" → finds screw_hole

            Args:
                description: Natural language description of the design.
            """
            from kiln.components import match_components

            try:
                matches = match_components(description)
                return {
                    "success": True,
                    "matches": [m.to_dict() for m in matches],
                    "count": len(matches),
                    "message": (
                        f"Found {len(matches)} matching components."
                        if matches
                        else "No matching components found. Design will use pure OpenSCAD."
                    ),
                }
            except Exception as exc:
                _logger.error("Match components failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}


        @mcp.tool(annotations=creates("Compile OpenSCAD"))
        def compile_scad(
            scad_code: str = "",
            scad_path: str = "",
            timeout: int = 300,
            fastener: str = "",
            goal_id: str = "",
            color: str = "",
            motion: dict | str | None = None,
            idea: str = "",
        ) -> dict:
            """Compile OpenSCAD code into an STL file.

            Takes OpenSCAD source code OR a path to a .scad file, compiles
            it using the local OpenSCAD binary, and returns the path to the
            generated STL. Kiln's bundled BOSL2 and MCAD libraries are on
            OpenSCAD's library path (``include <BOSL2/std.scad>``).

            For surface() heightmap operations (photo emboss, lithophane),
            increase timeout to 600+ seconds.

            Kiln checks the compiled part is joined up.  A piece that floats
            with nothing under it is joined to nothing and prints as a loose
            part on supports, or not at all, so the make is REFUSED
            (``code: "FLOATING_PIECES"``; ``error`` names the pieces, how
            far they are from the nearest surface, and the fix): correct
            the geometry and compile again.  Separate parts that all sit on
            the bed are a plate and pass; a piece held inside the part (a
            ball in a cage, a pin in its knuckles) passes with a warning; a
            piece that touches the rest without overlapping it is named in
            ``warnings``.

            A compile where OpenSCAD could not find an included library, an
            imported file or a module is refused too: OpenSCAD leaves that
            part out and still exits cleanly, so the file would be missing
            pieces.  ``error`` names what was missing.

            A setting the called module has no parameter for (OpenSCAD
            ignores it and builds the default size) is read by the module's
            own name when that is certain and a measured build confirms it:
            ``settings_read`` says what was read, once, and
            ``corrected_scad_code`` is the code built; keep that code.
            Otherwise the compile is refused and ``error`` lists the
            module's real settings.

            Color: pass ``color`` (a name such as ``"teal"`` or a hex) when
            the user asked for one, and the preview and the 3D stage show
            the part in it.  Left out, a single ``color("...")`` in the
            source is used.  It is how the part is SHOWN; it prints in
            whatever filament is loaded, and the result's ``color`` block
            says so.

            Round shapes: leave ``$fn`` out and Kiln cuts each curve by its
            size, writing that rule into the file it compiles.  Set ``$fn``
            only for a deliberate polygon (``$fn = 6`` for a hexagon).  A
            file that sets ``$fn``, ``$fa`` or ``$fs`` at the top compiles
            exactly as written, and the result's ``curve_resolution`` note
            says so.

            Named parts: a source may define each part as its own module and
            compose them in ``module main()``, drawing nothing at the top
            level; it compiles to ``main()``.  Kiln keeps generated designs
            this way, so a kept source compiles as it is.

            When you pass ``fastener``, the result carries a
            ``fastener_advice`` block saying the code compiled as written
            and nothing resized the hole for that fastener.  Kiln raises
            it once per session across every tool that can raise it.  Read
            its ``agent_instruction`` before repeating any of it.

            ``bed_used`` says which printer's bed the part was held to, or
            that it was held to none; a part bigger than that bed is said
            first in ``message``.

            Args:
                goal_id: The saved goal's id from ``design_session``, so this make
                    is recorded against the goal and checked against it. Empty when
                    there is no goal.
                idea: What the person asked for, in a short sentence of their own
                    words (``"a stand that holds my phone upright on the desk"``).
                    With no ``goal_id``, Kiln keeps it as what the object is, as
                    ``design_session`` does.  Leave it empty rather than guess.
                scad_code: Valid OpenSCAD source code (provide this OR scad_path).
                scad_path: Path to a .scad file (provide this OR scad_code).
                timeout: Maximum compilation time in seconds (default 300).
                fastener: The fastener the user named, e.g. ``"M4"`` — pass
                    only if they actually said one.  Kiln does NOT read your
                    OpenSCAD looking for screw holes; guessing intent out of
                    geometry would be wrong often. No argument, no advisory.
                color: The color the user asked for, shown on the preview and
                    the stage (a name or ``#rrggbb``).  Not a print setting.
                motion: When the part has pieces that move against each other (a
                    hinge, a gearbox, a slider): how it moves, in your source's own
                    part names, so the reply's ``motion`` can say whether it plays
                    and what was found.  ``{"parts": {name: [x, y, z]}}`` gives each
                    piece a point inside its material (millimeters, as modelled);
                    ``"joints"`` lists ``{"parts": [stays, moves], "kind": "hinge" |
                    "slider" | "fixed", "axis_point", "axis_direction", and
                    "range": [lo, hi] or "continuous": true}``; ``"driver"`` names
                    the piece a hand turns or slides (leave it out when each piece
                    moves on its own, like drawers in a case); ``"gears"`` (optional) lists
                    ``{"parts": [a, b], "teeth": [na, nb], "carrier": the piece
                    holding both axes, "inside": true when b is a ring with its
                    teeth inside}``.  Checked with a goal (``goal_id``) on a make
                    Kiln's servers answer; then the stage on this computer plays it
                    too.  Elsewhere the reply carries no ``motion``.
            """
            import kiln.server as _srv
            if err := _srv._check_auth("generate"):
                return err

            import os

            from kiln.parametric import compile_scad_source

            try:
                code = scad_code
                if not code and scad_path:
                    if not os.path.isfile(scad_path):
                        return {"success": False, "code": "FILE_NOT_FOUND", "error": f"File not found: {scad_path}"}
                    with open(scad_path, encoding="utf-8") as f:
                        code = f.read()
                if not code:
                    return {"success": False, "code": "INVALID_INPUT", "error": "Give `scad_code` or `scad_path`."}

                build = compile_scad_source(code, timeout=timeout)
                stl_path = build.stl_path
                response = {
                    "success": True,
                    "stl_path": stl_path,
                    "message": f"Compiled to {stl_path}",
                }
                if build.corrected_source:
                    # The fixed code is the design now: keep it, not the old.
                    response["settings_read"] = build.settings_read
                    response["corrected_scad_code"] = build.corrected_source
                    code = build.corrected_source
                if build.fast_engine_kept:
                    # The file is the fast engine's although it left the part
                    # open: said with the part, with what to do.
                    response["fast_engine_kept"] = build.fast_engine_kept
                    response.setdefault("warnings", []).append(build.fast_engine_kept)
                    response["message"] = f"{response['message']}. {build.fast_engine_kept}"
                from kiln.curve_resolution import AGENT_ADVICE, own_resolution

                _own = own_resolution(code)
                if _own:
                    response["curve_resolution"] = (
                        f"This file sets {_own} for the whole part, so it "
                        f"compiled exactly as written. {AGENT_ADVICE}"
                    )
                # Surface an outdated-OpenSCAD notice at make-time (not just a
                # buried log) so a maker who skipped get_started still finds out
                # their engine is slow / SVG-broken and how to upgrade.
                from kiln.emboss_generator import openscad_version_warning

                _osw = openscad_version_warning()
                if _osw:
                    response["openscad_warning"] = _osw
                from kiln.openscad_setup import attach_set_up_note

                attach_set_up_note(response)

                # DECLARED intent only.  The caller told us which fastener
                # this part is for; nothing here parses the source looking
                # for screw holes, because a guess that fires wrongly is a
                # field agents learn to skip.  Said once per session across
                # every seam that can say it (the shared content key in
                # ``kiln.fastener_advice``).  Wrapped — an advisory must
                # never cost the caller a compile that already succeeded.
                if fastener and fastener.strip():
                    try:
                        from kiln.fastener_advice import (
                            advice_for_named_fastener,
                        )

                        _free = advice_for_named_fastener(fastener.strip())
                        _deep = None
                        try:
                            from kiln_pro.bridge import pro_features
                        except ImportError:
                            pass
                        else:
                            if pro_features.is_available(
                                "fastener_hole_advice"
                            ):
                                _deep = (
                                    pro_features.fastener_hole_advice
                                    .advise_named_fastener(
                                        fastener.strip(), free_advice=_free,
                                    )
                                )
                        if _deep:
                            response["fastener_advice"] = _deep
                        elif _free:
                            response["fastener_advice"] = _free
                    except Exception:  # noqa: BLE001
                        _logger.debug(
                            "fastener advice skipped on compile",
                            exc_info=True,
                        )
                # Agent-authored SCAD is the door where a flush attachment
                # (a handle ending exactly on a curved wall) slips through:
                # the union compiles clean but never welds.  Flag pieces
                # that touch or all but touch; real designed clearances
                # (print-in-place joints) are wider and stay silent.
                from kiln.fusion_check import attach_fusion_report

                response = attach_fusion_report(response, stl_path, refuse_floating=True)
                if response.get("success") is not False:
                    _say_bed(response, stl_path)
                # A source in several colors prints in one; a source drawing
                # a logo is told the path that keeps its colors.
                from kiln.color_route import steer_compile

                if response.get("success") is not False:
                    steer_compile(response, code)
                # The color the part is SHOWN in: the caller's word first,
                # else the one color the source itself names.  Recorded on
                # the result in either case, so a stage with no renderer of
                # its own can still read it, and beside the made file, so the
                # print step can ask for it.
                from kiln.declared_color import attach_declared_color

                shown = attach_declared_color(
                    response, color, scad_code=code,
                    file_path=stl_path if response.get("success") is not False else None,
                )
                from kiln.front_door import join_goal

                join_goal(goal_id, response, stl_path)
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", body_color=shown,
                    )
                except ImportError:
                    return response
            except ValueError as exc:
                return _compile_failed(exc)
            except Exception as exc:
                _logger.error("Compile SCAD failed: %s", exc, exc_info=True)
                return _compile_failed(exc)

        @mcp.tool(annotations=creates("Tweak and compile OpenSCAD"))
        def tweak_and_compile_scad(
            scad_code: str,
            parameter_name: str,
            new_value: float,
            material: str | None = None,
            goal_id: str = "",
            color: str = "",
            idea: str = "",
        ) -> dict:
            """Update a parameter in OpenSCAD code and recompile to STL.

            The complete parametric tweaking workflow: changes a dimension
            variable, validates against material limits, and compiles a new
            STL — all in one step. Perfect for "make it 5mm wider" requests.

            A tweak that leaves a piece floating with nothing under it is
            refused like a compile is (``code: "FLOATING_PIECES"``, the fix
            in ``error``).  ``color`` shows the part in the color the user
            asked for, as on ``compile_scad``.

            Args:
                goal_id: The saved goal's id from ``design_session``, so this make
                    is recorded against the goal and checked against it. Empty when
                    there is no goal.
                idea: What the person asked for, in a short sentence of their own
                    words (``"a stand that holds my phone upright on the desk"``).
                    With no ``goal_id``, Kiln keeps it as what the object is, as
                    ``design_session`` does.  Leave it empty rather than guess.
                scad_code: OpenSCAD source code.
                parameter_name: Variable name to update (e.g. "wall_thickness").
                new_value: New numeric value.
                material: Optional material for limit validation (e.g. "pla").
                color: The color the user asked for, shown on the preview and
                    the stage (a name or ``#rrggbb``).  Not a print setting.
            """
            import kiln.server as _srv
            if err := _srv._check_auth("generate"):
                return err

            from kiln import recorded_version as _recorded
            from kiln.parametric import tweak_and_compile

            # Which filament the change is checked against: the one named,
            # else what the goal's part was last saved as.
            made_of = _recorded.settle_material(material, _recorded.of_goal(goal_id))
            try:
                result = tweak_and_compile(
                    scad_code, parameter_name, new_value, material=made_of.material,
                )
                warnings = result.get("warnings", [])
                suffix = f" with {len(warnings)} warnings" if warnings else ""
                response = {
                    "success": True,
                    **result,
                    "message": (
                        f"Updated {parameter_name}={new_value}, compiled to STL{suffix}."
                    ),
                }
                if result.get("fast_engine_kept"):
                    response["message"] = f"{response['message']} {result['fast_engine_kept']}"
                # Same door as compile_scad: a tweak can slide a part to
                # exact tangency or lift a feature clear of its host.  Judged
                # BEFORE the goal join, so a refused tweak is not recorded as
                # the part's next version.
                from kiln.fusion_check import attach_fusion_report

                response = attach_fusion_report(
                    response, response.get("stl_path"), refuse_floating=True,
                )
                from kiln.declared_color import attach_declared_color

                shown = attach_declared_color(
                    response, color, scad_code=response.get("updated_code") or scad_code,
                    file_path=(
                        response.get("stl_path")
                        if response.get("success") is not False else None
                    ),
                )
                from kiln.front_door import join_goal

                join_goal(goal_id, response, response.get("stl_path"))
                _recorded.say(response, made_of)
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", body_color=shown,
                    )
                except ImportError:
                    return response
            except ValueError as exc:
                return _compile_failed(exc)
            except Exception as exc:
                _logger.error(
                    "Tweak and compile failed: %s", exc, exc_info=True
                )
                return _compile_failed(exc)

        @mcp.tool(annotations=read_only("Analyze OpenSCAD code"))
        def analyze_scad_code(scad_code: str) -> dict:
            """Analyze the structure of OpenSCAD code.

            Parses parameters, modules, and library imports to understand
            the code's architecture. Use this before modifying code to know
            what modules exist and what each one does.

            Args:
                scad_code: OpenSCAD source code.
            """
            from kiln.parametric import analyze_scad_structure

            try:
                structure = analyze_scad_structure(scad_code)
                return {
                    "success": True,
                    "structure": structure.to_dict(),
                    "message": (
                        f"Found {len(structure.parameters)} parameters and "
                        f"{len(structure.modules)} modules."
                    ),
                }
            except Exception as exc:
                _logger.error(
                    "Analyze SCAD failed: %s", exc, exc_info=True
                )
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Replace an OpenSCAD module"))
        def modify_scad_module(
            scad_code: str,
            module_name: str,
            new_module_code: str,
        ) -> dict:
            """Replace a module in OpenSCAD code with new implementation.

            Finds the named module and replaces its body entirely. Use for
            major modifications like redesigning a component.

            Args:
                scad_code: OpenSCAD source code.
                module_name: Module to replace (e.g. "top_panel").
                new_module_code: Complete new module code including the
                    module declaration and braces.
            """
            from kiln.parametric import modify_scad_module as _modify

            try:
                updated = _modify(scad_code, module_name, new_module_code)
                return {
                    "success": True,
                    "updated_code": updated,
                    "message": f"Replaced module {module_name!r}.",
                }
            except ValueError as exc:
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.error(
                    "Modify SCAD module failed: %s", exc, exc_info=True
                )
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Insert into an OpenSCAD module"))
        def insert_into_scad(
            scad_code: str,
            module_name: str,
            code_to_insert: str,
            position: str = "end",
        ) -> dict:
            """Insert code into an OpenSCAD module without replacing it.

            Adds geometry or operations inside a module. Use for targeted
            additions like "add ventilation holes to the top panel" or
            "add screw holes to the base."

            Args:
                scad_code: OpenSCAD source code.
                module_name: Module to modify (e.g. "base_plate").
                code_to_insert: OpenSCAD code to insert.
                position: "end" (before closing brace) or "start" (after
                    opening brace). Default: "end".
            """
            from kiln.parametric import insert_into_scad_module

            try:
                updated = insert_into_scad_module(
                    scad_code, module_name, code_to_insert, position=position,
                )
                return {
                    "success": True,
                    "updated_code": updated,
                    "message": f"Inserted code into module {module_name!r} at {position}.",
                }
            except ValueError as exc:
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.error(
                    "Insert into SCAD failed: %s", exc, exc_info=True
                )
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}


        # ── Design DNA ───────────────────────────────────────────────

        @mcp.tool(annotations=creates("Cache design with source"))
        def cache_design_with_source(
            file_path: str,
            scad_source: str,
            generation_prompt: str = "",
            provider: str = "openscad",
            tags: list[str] | None = None,
            filament_type: str | None = None,
        ) -> dict:
            """Cache a design file alongside its parametric source code.

            Stores the STL/3MF file in the design cache and attaches the
            OpenSCAD source code and generation prompt so the design can
            be re-generated or tweaked later.

            Args:
                file_path: Path to the design file (STL, 3MF, etc.).
                scad_source: OpenSCAD source code that produced this file.
                generation_prompt: The prompt used to generate the design.
                provider: Generation provider name (e.g. "openscad", "meshy").
                tags: Optional tags for search.
                filament_type: Material type (e.g. "PLA", "PETG").
            """
            import kiln.server as _srv
            if err := _srv._check_auth("cache"):
                return err

            from kiln.curve_resolution import apply_rule
            from kiln.design_cache import get_design_cache

            try:
                cache = get_design_cache()
                entry = cache.add(
                    file_path,
                    tags=tags,
                    filament_type=filament_type,
                    # The source as compiled: Kiln's curve rule included.
                    scad_source=apply_rule(scad_source) if scad_source else scad_source,
                    generation_prompt=generation_prompt,
                    provider=provider,
                )
                return {
                    "success": True,
                    "design_id": entry.id,
                    "file_hash": entry.file_hash,
                    "has_source": entry.scad_source is not None,
                    "provider": entry.provider,
                    "message": f"Cached design {entry.id} with parametric source.",
                }
            except (FileNotFoundError, ValueError) as exc:
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}
            except Exception as exc:
                _logger.error("cache_design_with_source failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Get design source"))
        def get_design_source(design_id: str) -> dict:
            """Retrieve the parametric source code for a cached design.

            Returns the OpenSCAD source, generation prompt, and provider
            so the design can be re-generated, tweaked, or inspected.

            Args:
                design_id: ID of the cached design.
            """
            from kiln.design_cache import get_design_cache

            try:
                cache = get_design_cache()
                source_info = cache.get_source(design_id)
                if source_info is None:
                    return {"success": False, "error": f"Design {design_id!r} not found."}
                if source_info["scad_source"] is None:
                    return {
                        "success": True,
                        "design_id": design_id,
                        "has_source": False,
                        "message": "Design exists but has no parametric source attached.",
                    }
                return {
                    "success": True,
                    "design_id": design_id,
                    "has_source": True,
                    "scad_source": source_info["scad_source"],
                    "generation_prompt": source_info["generation_prompt"],
                    "provider": source_info["provider"],
                }
            except Exception as exc:
                _logger.error("get_design_source failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        @mcp.tool(annotations=read_only("Analyze warping risk"))
        def analyze_warping_risk(
            file_path: str,
            material: str = "",
            printer_id: str = "",
        ) -> dict:
            """Analyze warping risk for a 3D model based on geometry and material.

            Examines the mesh for warping risk factors: large flat surfaces that
            tend to curl at corners, tall/narrow geometry prone to thermal
            contraction pulling, and sharp base corners that lift. Cross-references
            with the material's known warping tendency (from thermal properties).

            Returns a risk assessment with:
            - risk_level: "low", "moderate", "high", or "critical"
            - large_flat_surfaces: detected flat areas prone to warping
            - height_to_base_ratio: geometry aspect ratio risk factor
            - material_warping_tendency: material's inherent warp behavior
            - recommendations: actionable mitigation advice, led by the brim
              or raft to use when the part calls for one
            - adhesion: the brim / raft decision for this part (width, raft,
              reason, slicer overrides) — the same one analyze_printability
              reports

            Args:
                file_path: Path to a mesh (.stl, .obj, .glb, .3mf) or a CAD
                    file (.step, .stp), which is converted automatically.
                material: Material ID (e.g. "pla", "abs", "petg"), used to look up
                    thermal warping tendency. Name it: called without one, Kiln asks which and works nothing out.
                printer_id: Optional registered printer whose real geometry
                    and calibration should inform the analysis.

            Examples:
                analyze_warping_risk("/path/to/model.stl", material="abs")
                analyze_warping_risk("/path/to/plate.stl", material="petg")
            """
            from kiln.named_plastic import ask_when_unnamed

            if ask := ask_when_unnamed(material):
                return ask
            # STEP in, mesh out — the one shared door, never a per-tool
            # branch, so the CAD format engineering customers actually send
            # works here instead of failing several layers down.
            from kiln.step_import import resolve_mesh_input

            file_path, _conversion, _refusal = resolve_mesh_input(file_path)
            if _refusal:
                return _refusal

            from kiln.printability import adhesion_advice, analyze_printability, verdict_block

            try:
                report = analyze_printability(
                    file_path, material=material, printer_id=printer_id or None,
                )
                if report.warping is not None:
                    result = report.warping.to_dict()
                    # The warping block states the risk and leaves the brim
                    # to the report's one adhesion decision.  This door
                    # serves that block alone, so it carries the decision
                    # with it: a high-risk part is never answered with no
                    # brim in the reply.
                    result["recommendations"] = (
                        adhesion_advice(report.adhesion) + result["recommendations"]
                    )
                    if report.adhesion is not None:
                        result["adhesion"] = report.adhesion.to_dict()
                    result["success"] = True
                    # The part's verdict, never its rating
                    # (kiln.printability.RATING_KEYS).
                    result.update(verdict_block(report))
                    return result
                return {
                    "success": False,
                    "error": "Warping analysis not available for this model.",
                }
            except Exception as exc:
                _logger.error("Warping analysis failed: %s", exc, exc_info=True)
                return {"success": False, "error": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}

        # ---------------------------------------------------------------
        # Brand filament profiles
        # ---------------------------------------------------------------

        def get_brand_filament_profile(profile_id: str) -> dict:
            """Get printing parameters for a specific brand filament.

            The names and the printer-damage flags (hardened nozzle,
            enclosure) are always answered. The brand's own tune -- nozzle
            and bed temperatures, speed, density, drying, AMS -- is part of
            Kiln Pro; below it, or offline, those figures are null and
            ``figures_unanswered`` says why.

            Args:
                profile_id: Brand filament ID (e.g. "bambu_pla_basic",
                    "prusament_petg", "polymaker_polyterra_pla")
            """
            from kiln.design_intelligence import brand_figures_unanswered
            from kiln.design_intelligence import get_brand_filament_profile as _get

            profile = _get(profile_id)
            if profile is None:
                return {"error": f"Brand filament profile '{profile_id}' not found", "status": "error"}
            out = {"status": "success", "data": profile.to_dict()}
            if not profile.has_figures():
                why = brand_figures_unanswered(profile.parent_material)
                out["figures_unanswered"] = (
                    f"{profile.brand} {profile.product_name}'s own tune is not in hand"
                    + (f": {why}" if why else "")
                    + "; the names and the printer-damage flags are answered."
                )
            return out

        def list_brand_filament_profiles(
            brand: str = "",
            parent_material: str = "",
        ) -> dict:
            """List available brand-specific filament profiles.

            Returns every known brand filament profile -- names and the
            printer-damage flags -- optionally filtered by brand name or
            parent material. A brand's own tune is part of Kiln Pro and is
            filled in one family at a time: filter by ``parent_material`` to
            get that family's figures; an unfiltered list on an install
            without kiln-pro is names only, and ``figures_unanswered`` names
            each family whose figures are not in hand and why.

            Args:
                brand: Filter by brand (e.g. "Bambu", "Prusament", "Polymaker")
                parent_material: Filter by parent material (e.g. "pla", "petg", "abs")
            """
            from kiln.design_intelligence import brand_figures_unanswered
            from kiln.design_intelligence import list_brand_filament_profiles as _list

            profiles = _list(
                brand=brand or None,
                parent_material=parent_material or None,
            )
            out = {
                "status": "success",
                "count": len(profiles),
                "data": [p.to_dict() for p in profiles],
            }
            missing = sorted({p.parent_material for p in profiles if not p.has_figures()})
            if missing:
                out["figures_unanswered"] = {
                    family: (brand_figures_unanswered(family) or "the figures were not asked for in a list of every family; filter by parent_material")
                    for family in missing
                }
            return out

        # ---------------------------------------------------------------
        # resolve_filament — unified filament resolver
        # ---------------------------------------------------------------

        @mcp.tool(annotations=read_only("Resolve filament profile"))
        def resolve_filament_profile(
            material_or_brand: str,
            printer_id: str = "",
        ) -> dict:
            """Resolve a material name or brand ID to a unified filament profile.

            Accepts EITHER a generic material (``"PLA"``, ``"TPU"``) OR a
            specific brand profile ID (``"bambu_pla_basic"``,
            ``"prusament_tpu_95a"``).  Brand profiles return manufacturer-exact
            specs (density, temps, drying, nozzle/enclosure requirements).
            Generic materials return conservative defaults.

            When ``printer_id`` is provided, also checks compatibility and
            returns warnings (e.g. "needs hardened nozzle", "needs enclosure",
            "not AMS compatible").

            Use this BEFORE slicing or printing to get exact filament specs.
            Pass the result to ``estimate_before_design`` for brand-accurate
            cost/time estimates.

            :param material_or_brand: Material name (``"PLA"``) or brand
                profile ID (``"bambu_petg_cf"``).
            :param printer_id: Optional printer model for compatibility checks.
            """
            import kiln.server as _srv

            try:
                from kiln.design_intelligence import resolve_filament

                eff_printer = printer_id if printer_id.strip() else None
                resolved = resolve_filament(
                    material_or_brand,
                    printer_id=eff_printer,
                )
                return {
                    "success": True,
                    "material": resolved.material_id,
                    "display_name": resolved.display_name,
                    "is_brand_specific": resolved.is_brand_specific,
                    "print_settings": {
                        "nozzle_temp_c": {
                            "target": resolved.nozzle_temp_optimal_c,
                            "range": list(resolved.nozzle_temp_range_c) if resolved.nozzle_temp_range_c else None,
                        },
                        "bed_temp_c": {
                            "target": resolved.bed_temp_optimal_c,
                            "range": list(resolved.bed_temp_range_c) if resolved.bed_temp_range_c else None,
                        },
                        "max_volumetric_speed_mm3s": (
                            resolved.max_volumetric_speed_mm3s
                        ),
                        "max_print_speed_mms": resolved.max_print_speed_mms,
                    },
                    "preparation": {
                        "drying_temp_c": resolved.drying_temp_c,
                        "drying_time_hours": resolved.drying_time_hours,
                        "enclosure_required": resolved.enclosure_required,
                        "hardened_nozzle_required": (
                            resolved.hardened_nozzle_required
                        ),
                        "ams_compatible": resolved.ams_compatible,
                    },
                    "warnings": resolved.warnings,
                }
            except Exception as exc:
                _logger.exception("Error in resolve_filament_profile")
                return _srv._error_dict(
                    f"Kiln couldn't find the filament: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        # ---------------------------------------------------------------
        # Template decoration profiles and design styles are Pro features.
        # See kiln_pro/plugins/template_decoration_tools.py and
        # kiln_pro/plugins/design_styles_tools.py.

        _logger.debug("Registered design tools")


plugin = _DesignToolsPlugin()
