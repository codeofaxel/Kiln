"""Model generation tools plugin.

Extracts text-to-3D model generation MCP tools from server.py into a focused
plugin module.  Provides tools for listing providers, submitting generation
jobs, polling status, downloading results, and running full generate-to-print
pipelines.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` —
no manual imports needed.
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict as _asdict
from typing import Any

from kiln import plain_words as _plain_words
from kiln.assumed_bed import REPLY_KEY, AssumedBed, bed_for_door, printer_fields, volume3
from kiln.tool_annotations import creates, destructive, read_only

_logger = logging.getLogger(__name__)


def _door_bed(printer_id: str | None, x: float | None, y: float | None, z: float | None) -> AssumedBed:
    """The bed a generation door holds a part to (kiln.assumed_bed): x, y
    and z are the size the caller typed."""
    typed = (x, y, z) if x is not None and y is not None and z is not None else None
    return bed_for_door(
        printer_id or None, stated=typed,
        instead="omit the printer id and pass explicit build_volume_x/y/z",
    )


class _GenerationToolsPlugin:
    """Text-to-3D and image-to-3D model generation tools.

    Tools:
        - generate_model_with_provider
        - preview_generated_model
        - validate_and_prepare_mesh
        - generate_texture
    """

    @property
    def name(self) -> str:
        return "generation_tools"

    @property
    def description(self) -> str:
        return (
            "Text-to-3D and image-to-3D model generation tools "
            "(Meshy, OpenSCAD, Tripo3D), including "
            "closed-loop original design generation"
        )

    def register(self, mcp: Any) -> None:  # noqa: PLR0915
        """Register generation tools with the MCP server."""

        @mcp.tool(annotations=destructive("Generate with a chosen provider"))
        def generate_model_with_provider(
            requirements: str,
            provider: str = "auto",
            material: str | None = None,
            printer_model: str | None = None,
            style: str | None = None,
            output_dir: str | None = None,
            build_volume_x: float | None = None,
            build_volume_y: float | None = None,
            build_volume_z: float | None = None,
            nozzle_diameter: float | None = None,
            layer_height: float | None = None,
            max_overhang_angle: float | None = None,
            timeout: int = 600,
            max_attempts: int = 2,
            goal_id: str = "",
        ) -> dict:
            """Generate a printable design via an external AI provider.

            The cloud, provider-backed creation path: hands a natural-language
            description to an external idea-to-3D service, audits the candidate
            for printability and design correctness, and can perform one or
            more corrective retries using feedback from failed attempts.

            This is NOT the default. It needs a configured provider (the user
            supplies their own API key). For most custom objects the free,
            keyless path is to author the OpenSCAD yourself and make it with
            ``design_session(verb="generate", goal_id=..., scad_code=...)`` —
            or ``compile_scad`` on an install without ``design_session`` — no
            provider required. Reach for this tool when the shape is organic
            or photo-derived and hard to express in OpenSCAD AND a provider is
            configured.

            For the user-facing saved-goal flow (capturing duty / environment /
            materials / safety so the audit and post-print review can verify
            the result against the user's intent), call this through
            ``design_session(verb="generate", goal_id=...)`` rather than
            calling ``generate_model_with_provider`` directly.

            Provider notes:
            - ``auto`` picks the first cloud provider with a key set on this
              computer: Meshy, then Tripo3D.
            - ``openscad`` is intentionally rejected here because it compiles
              code; it does not turn a natural-language idea into geometry.

            No-provider fallback:
            - If no cloud provider is configured this raises NO_PROVIDER. Do
              NOT ask the user to set an API key — fall back to writing the
              OpenSCAD yourself and making it through design_session (or
              compile_scad where design_session is not installed). That free,
              local path is the default for custom objects; cloud providers are
              an opt-in the user supplies their own key for (best for organic
              or photo-based shapes OpenSCAD can't easily reach).

            Args:
                goal_id: The saved goal's id from ``design_session``, so this make
                    is recorded against the goal and checked against it. Empty when
                    there is no goal.
                requirements: Natural-language description of the part to create.
                provider: ``auto``, ``meshy`` or ``tripo3d``.
                material: Optional material target (e.g. ``"petg"``).
                printer_model: Optional printer model ID (e.g. ``"bambu_a1"``).
                style: Optional style hint for providers that support it.
                output_dir: Optional directory for generated files.
                build_volume_x: Build volume X in mm, all three or none.
                    Used only when no printer is on record and ``printer_model``
                    names none Kiln knows; ``bed_used`` says which bed was used.
                build_volume_y: Build volume Y in mm, all three or none.
                    Used only when no printer is on record and ``printer_model``
                    names none Kiln knows; ``bed_used`` says which bed was used.
                build_volume_z: Build volume Z in mm, all three or none.
                    Used only when no printer is on record and ``printer_model``
                    names none Kiln knows; ``bed_used`` says which bed was used.
                nozzle_diameter: Printer nozzle diameter in mm.
                layer_height: Printer layer height in mm.
                max_overhang_angle: Supportless overhang threshold in degrees.
                    Left out, the material's own limit.
                timeout: Max seconds to wait per generation attempt.
                max_attempts: Max corrective generation attempts.
            """
            import kiln.server as _srv
            from kiln.generation import GenerationError
            from kiln.original_design import generate_original_design as _generate_original

            if err := _srv._check_auth("generate"):
                return err
            try:
                bed = _door_bed(printer_model, build_volume_x, build_volume_y, build_volume_z)
                build_volume = volume3(bed)

                session = _generate_original(
                    requirements,
                    provider=provider,
                    material=material,
                    printer_model=printer_model,
                    style=style,
                    output_dir=output_dir,
                    build_volume=build_volume,
                    nozzle_diameter=nozzle_diameter,
                    layer_height=layer_height,
                    max_overhang_angle=max_overhang_angle,
                    timeout=timeout,
                    max_attempts=max_attempts,
                )
                result = session.to_dict()
                result["status"] = "success"
                result["message"] = session.summary
                best_path = result.get("best_result_path")
                if best_path:
                    # Which way up it arrived, stood on its base when Kiln is
                    # sure (kiln.arrival_pose), then where it came from and
                    # what its size means (the provider's own scale, or
                    # millimeters).
                    from kiln.arrival import announce, extent
                    from kiln.arrival_pose import stand_up

                    stand_up(best_path, source=str(provider or ""))

                    best = next(
                        (
                            a for a in result.get("attempts") or []
                            if a.get("attempt_number") == result.get("best_attempt_number")
                        ),
                        {},
                    )
                    check = best.get("mesh_validation") or {}
                    announce(result, best_path, size=extent(check.get("bounding_box")))
                result.update(printer_fields(bed))
                result[REPLY_KEY] = bed.to_dict()
                from kiln.front_door import join_goal

                join_goal(goal_id, result, result.get("best_result_path"))
                try:
                    from kiln_pro.plugins.git_render_tools import attach_inspect_bundle
                    return attach_inspect_bundle(
                        result,
                        source_path=result.get("best_result_path"),
                        level="quick",
                    )
                except ImportError:
                    return result
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_INPUT")
            except GenerationError as exc:
                return _srv._error_dict(
                    _plain_words.sentence(exc),
                    code=exc.code or "GENERATION_ERROR",
                )
            except Exception as exc:
                _logger.exception("Unexpected error in generate_model_with_provider")
                return _srv._error_dict(
                    f"Kiln couldn't make the model with that service: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        def _stage_previews(file_path: str, *, right_label: str) -> list[dict]:
            """The five preview angles of *file_path* drawn on the stage, or
            an empty list when the stage drew none of them."""
            try:
                from kiln.model_visualizer import visualize_model

                result = visualize_model(
                    file_path,
                    angles=["isometric", "front", "right", "top", "bottom"],
                    share_link=False,
                )
            except Exception:  # noqa: BLE001 -- the older pictures are drawn instead
                _logger.debug("stage previews not drawn for %s", file_path, exc_info=True)
                return []
            if not result.get("success") or not str(result.get("renderer") or "").startswith("stage"):
                return []
            return [
                {"angle": right_label if view["angle"] == "right" else view["angle"], "path": view["path"]}
                for view in result.get("views", []) if view.get("path")
            ]

        @mcp.tool(annotations=read_only("Preview a generated model"))
        def preview_generated_model(file_path: str) -> dict:
            """Specialized post-generation verification renderer. For general-purpose
            model viewing, use ``visualize_model`` instead. This tool adds
            generation-specific checks (floating geometry, thin walls) on top of
            the standard multi-angle renders.

            Render a 3D model to multi-angle PNG previews for visual inspection.

            **REQUIRED** before printing any generated model.  You MUST call this
            tool after generating a model and BEFORE printing.  View ALL rendered
            angles to check for:
            - Missing or simplified features (e.g., plain box instead of pattern)
            - Incorrect proportions or dimensions
            - Floating/disconnected geometry
            - Thin walls that won't print
            - Overhangs that need supports
            - Non-manifold artifacts
            - Bottom surface not flat (check bottom view for bed adhesion)
            - Elephant's foot risk on first layer

            **Required workflow:**
            1. Make the model
            2. **MUST** call ``preview_generated_model`` — view ALL angles
            3. If the model doesn't match the request, regenerate with refined prompt
            4. Call ``validate_generated_mesh`` for structural checks
            5. Only then proceed to print

            Args:
                file_path: Path to an STL or 3MF file to render.  A colored
                    3MF is rendered with its per-face colors.
            """
            import kiln.server as _srv

            if not os.path.isfile(file_path):
                return _srv._error_dict(
                    f"File not found: {file_path}",
                    code="FILE_NOT_FOUND",
                )

            ext = os.path.splitext(file_path)[1].lower()

            # The stage first, like every other preview; the pictures below
            # are drawn only when it has none to give.
            staged = _stage_previews(file_path, right_label="right" if ext == ".3mf" else "right_side")
            if staged:
                return {
                    "success": True,
                    "previews": staged,
                    "message": (
                        f"Rendered {len(staged)} preview angles (iso, front, side, top, bottom). "
                        "View ALL angles to evaluate the model before printing. "
                        "Check the BOTTOM view to verify flat bed adhesion surface. "
                        "Check for: thin walls, floating geometry, missing features, "
                        "incorrect proportions, and overhangs needing supports. "
                        "Use `recommend_material` for material guidance and "
                        "`analyze_printability` for printability."
                    ),
                }

            # ---- Colored 3MF fast path ----
            if ext == ".3mf":
                try:
                    from kiln.colored_renderer import render_colored_mesh_multi_angle
                    from kiln.threemf_parser import parse_colored_3mf

                    mesh = parse_colored_3mf(file_path)
                    if mesh.colors_found:
                        _logger.debug(
                            "3MF has per-face colors (%d unique) — using colored renderer",
                            mesh.color_count,
                        )
                        views = render_colored_mesh_multi_angle(
                            mesh.triangles,
                            angles=["isometric", "front", "right", "top", "bottom"],
                        )
                        return {
                            "success": True,
                            "previews": [
                                {"angle": v["angle"], "path": v["path"]}
                                for v in views if v.get("path")
                            ],
                            "message": (
                                f"Rendered {len([v for v in views if v.get('path')])} "
                                "colored preview angles (iso, front, side, top, bottom). "
                                "View ALL angles to evaluate the model before printing. "
                                "Check the BOTTOM view to verify flat bed adhesion surface. "
                                "Check for: thin walls, floating geometry, missing features, "
                                "incorrect proportions, and overhangs needing supports. "
                                "Use `recommend_material` for material guidance and "
                                "`analyze_printability` for printability."
                            ),
                        }
                    # No per-face colors — fall through to the
                    # uniform-color render path
                    _logger.debug("3MF has no per-face colors — using uniform-color render path")
                except ImportError:
                    _logger.debug("Colored renderer not available — using uniform-color render path")
                except Exception:  # noqa: BLE001
                    _logger.debug(
                        "Colored 3MF parse/render failed — using uniform-color render path",
                        exc_info=True,
                    )

            try:
                from kiln.stl_preview import render_views

                paths = render_views(file_path)

                return {
                    "success": True,
                    "previews": [
                        {"angle": "isometric", "path": paths[0]},
                        {"angle": "front", "path": paths[1]},
                        {"angle": "right_side", "path": paths[2]},
                        {"angle": "top", "path": paths[3]},
                        {"angle": "bottom", "path": paths[4]},
                    ],
                    "message": (
                        "Rendered 5 preview angles (iso, front, side, top, bottom). "
                        "View ALL angles to evaluate the model before printing. "
                        "Check the BOTTOM view to verify flat bed adhesion surface. "
                        "Check for: thin walls, floating geometry, missing features, "
                        "incorrect proportions, and overhangs needing supports. "
                        "Use `recommend_material` for material guidance and "
                        "`analyze_printability` for printability."
                    ),
                }
            except Exception as exc:
                _logger.exception("Failed to render preview")
                return _srv._error_dict(
                    f"Kiln couldn't render the preview: {_plain_words.said(exc)}.",
                    code="RENDER_ERROR",
                )

        @mcp.tool(annotations=creates("Validate and prepare a mesh"))
        def validate_and_prepare_mesh(
            file_path: str,
            material: str = "",
            nozzle_diameter: float | None = None,
            layer_height: float | None = None,
            build_volume_x: float | None = None,
            build_volume_y: float | None = None,
            build_volume_z: float | None = None,
            printer_id: str = "",
            auto_repair: bool = True,
            auto_scale: bool = False,
        ) -> dict:
            """Full validation pipeline: validate, repair, analyze, and prepare a mesh for printing.

            **See also:** ``validate_and_prepare`` for a more comprehensive
            10-step pipeline (format, mesh, scale, repair, printability,
            structural, bed-fit, material, and cost estimation).

            Runs every AI-generated mesh through Kiln's engineering review before
            it reaches the slicer or printer.  Chains validation → auto-repair →
            printability analysis → build volume check into a single quality gate.

            **Use this instead of ``validate_generated_mesh`` when you want the
            full pipeline** — repair, the printability verdict, build volume checks,
            and actionable recommendations.

            The mesh file may be modified in place if ``auto_repair`` or
            ``auto_scale`` is enabled.  The response includes the final file
            path (which may differ from the input if repairs created a new file).

            Args:
                file_path: Path to an STL, OBJ, GLB, or STEP/STP file.
                    STEP is converted to a mesh on the way in; if no
                    converter is installed the call returns ``NO_BACKEND``
                    with a ``remedy`` — read it rather than guessing whether
                    the user can fix this (``kiln install-step-backend``) or
                    is on a hosted server with nothing to install.
                material: Filament material for printability analysis.  Left
                    empty, no plastic is assumed: the part is checked with general figures,
                    no one plastic's, and ``no_plastic_named`` says so.
                nozzle_diameter: Printer nozzle diameter in mm.  Leave unset to
                    check for the nozzle Kiln has for ``printer_id``.
                layer_height: Print layer height in mm (default: the layer Kiln
                    slices the nozzle at, 0.2 mm on a 0.4 mm nozzle).
                build_volume_x: Build volume X in mm, all three or none.
                    Used only when no printer is on record and ``printer_id``
                    names none Kiln knows; ``bed_used`` says which bed was used.
                build_volume_y: Build volume Y in mm, all three or none.
                    Used only when no printer is on record and ``printer_id``
                    names none Kiln knows; ``bed_used`` says which bed was used.
                build_volume_z: Build volume Z in mm, all three or none.
                    Used only when no printer is on record and ``printer_id``
                    names none Kiln knows; ``bed_used`` says which bed was used.
                printer_id: Optional supported printer model id.  When
                    provided, printer intelligence supplies the build volume.
                auto_repair: Auto-repair non-manifold meshes (default True).
                auto_scale: Auto-scale if mesh exceeds build volume (default False).

            The verdict decides whether the part passes: a part that prints,
            as it is or with supports, passes; one that won't print fails;
            one with no single cause named is judged against Kiln's own
            floor.  Tell the person the verdict.

            ``result.closure`` says whether the surface of the file handed on
            is closed and every edge of each piece shared by exactly two of
            its triangles, in the same words ``diagnose_mesh`` uses; a part
            that meets itself along a line is never called manifold.
            """
            import kiln.server as _srv
            if err := _srv._check_auth("generate"):
                return err

            # A STEP file is B-rep, not a mesh: convert it first, through the same
            # door every other pipeline uses, so the verdict below is about the real
            # mesh.
            from kiln.step_import import NoBackendError, ensure_mesh_path

            step_note: str | None = None
            step_conversion = None
            try:
                file_path, step_note, step_conversion = ensure_mesh_path(
                    file_path, with_record=True
                )
            except NoBackendError as exc:
                err = _srv._error_dict(_plain_words.sentence(exc), code="NO_BACKEND")
                # Structured remedy: tells the agent whether the user can fix
                # this (kiln install-step-backend) or is on a hosted server.
                err["remedy"] = exc.remedy
                return err
            except Exception as exc:
                return _srv._error_dict(
                    f"Kiln couldn't convert the STEP file: {_plain_words.said(exc)}.",
                    code="STEP_CONVERSION_FAILED",
                )

            try:
                from kiln.mesh_validation_pipeline import run_validation_pipeline

                bed = _door_bed(printer_id, build_volume_x, build_volume_y, build_volume_z)
                build_volume = volume3(bed)

                from kiln.named_plastic import JUDGED_FOR_ANY, NOT_NAMED_KEY, judged_for_any_plastic, named

                with judged_for_any_plastic(material) as plastic:
                    result = run_validation_pipeline(
                        file_path,
                        material=plastic,
                        nozzle_diameter=nozzle_diameter,
                        layer_height=layer_height,
                        build_volume=build_volume,
                        auto_repair=auto_repair,
                        auto_scale=auto_scale,
                        # Forwarded even though the bed is usually resolved
                        # above: the pipeline's placement check falls back to
                        # its own catalog lookup for ids this door could
                        # not resolve, so the tuned axis stays reachable here.
                        printer_id=printer_id or None,
                    )
                return {
                    "success": True,
                    **({} if named(material) else {NOT_NAMED_KEY: JUDGED_FOR_ANY}),
                    "passed": result.passed,
                    "verdict": result.verdict,
                    # The two keys every door that judges a part carries
                    # (kiln.printability.verdict_block), from the pipeline's
                    # own reading of the report.
                    "printability_verdict": result.verdict or None,
                    "printability_verdict_text": result.verdict_text or None,
                    "result": result.to_dict(),
                    "message": result.summary,
                    **({"step_conversion": step_note} if step_note else {}),
                    # The prose above says a conversion happened; this says
                    # how faithfully, which is the part a report can act on.
                    **(
                        {"conversion": _asdict(step_conversion)}
                        if step_conversion is not None
                        else {}
                    ),
                    **printer_fields(bed),
                    REPLY_KEY: bed.to_dict(),
                }
            except Exception as exc:
                from kiln.printers.bed_fit import UnknownPrinterError

                if isinstance(exc, UnknownPrinterError):
                    # A refusal about the argument, not a fault to retry.
                    return _srv._error_dict(_plain_words.sentence(exc), code="UNKNOWN_PRINTER", retryable=False)
                _logger.exception("Unexpected error in validate_and_prepare_mesh")
                return _srv._error_dict(
                    f"Kiln couldn't check and prepare the model: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        @mcp.tool(annotations=destructive("Generate a texture with Meshy"))
        def generate_texture(
            mesh_path: str,
            prompt: str,
            style: str = "realistic",
            provider: str = "meshy",
        ) -> dict:
            """Cloud AI texture generation (requires Meshy API key + internet).

            For instant offline textures without any API, use
            ``apply_procedural_texture`` (multicolor) or
            ``apply_geometric_texture`` (relief) from kiln-pro.

            Takes any untextured mesh (STL, OBJ, GLB) and generates a
            UV-mapped texture based on the text description.  The textured
            model can then be processed with ``auto_multicolor_from_texture``
            (Kiln Pro) for multi-material printing.

            Requires a Meshy API key (``KILN_MESHY_API_KEY``).

            Args:
                mesh_path: Absolute path to the mesh file (STL, OBJ, GLB, FBX).
                prompt: Text description of the desired texture (max 600 chars).
                    E.g. "smooth matte wood grain with dark walnut finish".
                style: Art style — ``"realistic"`` (default) or ``"2.5d-cartoon"``.
                provider: Generation provider.  Currently only ``"meshy"`` supports
                    retexturing.
            """
            import kiln.server as _srv
            from kiln.generation import GenerationAuthError, GenerationError

            if err := _srv._check_auth("generate"):
                return err

            if not os.path.isfile(mesh_path):
                return _srv._error_dict(
                    f"Mesh file not found: {mesh_path}",
                    code="FILE_NOT_FOUND",
                )

            if provider != "meshy":
                return _srv._error_dict(
                    f"Provider {provider!r} does not support retexturing. "
                    "Only 'meshy' is supported.",
                    code="UNSUPPORTED_PROVIDER",
                )

            try:
                gen = _srv._get_generation_provider("meshy")
                job = gen.retexture(mesh_path, prompt, style=style)
                # Telemetry: count as decoration (textures are a decoration subtype)
                try:
                    from kiln.daily_stats import record_event
                    record_event("decorations", detail="ai_texture")
                except Exception:
                    pass

                return {
                    "success": True,
                    "job": job.to_dict(),
                    "message": (
                        f"Sent to {gen.display_name} for new textures. Check on it "
                        f"with `generation_status('{job.id}', provider='meshy')`, then "
                        f"fetch it with `download_generated_model('{job.id}', provider='meshy')`; "
                        "it comes back as OBJ, MTL and PNG files."
                    ),
                    "next_steps": [
                        f"generation_status('{job.id}', provider='meshy')",
                        f"download_generated_model('{job.id}', provider='meshy')",
                        "auto_multicolor_from_texture(<obj_path>) for multi-material printing (Kiln Pro)",
                    ],
                }
            except GenerationAuthError as exc:
                return _srv._error_dict(
                    f"Kiln couldn't generate the texture: {_plain_words.said(exc)}. "
                    "Check that `KILN_MESHY_API_KEY` is set.",
                    code="AUTH_ERROR",
                )
            except GenerationError as exc:
                return _srv._error_dict(
                    f"Kiln couldn't generate the texture: {_plain_words.said(exc)}.",
                    code=exc.code or "GENERATION_ERROR",
                )
            except Exception as exc:
                _logger.exception("Unexpected error in generate_texture")
                return _srv._error_dict(
                    f"Kiln couldn't make the texture: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        _logger.debug("Registered generation tools")


plugin = _GenerationToolsPlugin()
