"""Mesh manipulation and analysis tool plugin.

Migrated from server.py to reduce its size.  Covers mesh repair,
analysis, composition, boolean operations, scaling, mirroring,
hollowing, filleting, chamfering, splitting, merging, and more.

Each module exposes a module-level ``plugin`` variable implementing the
:class:`~kiln.plugin_loader.ToolPlugin` protocol.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` --
no manual imports needed.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from kiln import plain_words as _plain_words
from kiln.assumed_bed import REPLY_KEY, bed_for_door, default_plate, printer_fields, volume3
from kiln.tool_annotations import creates, destructive, read_only

_logger = logging.getLogger(__name__)


def _same_file(a: str, b: str) -> bool:
    """Whether two paths name one file (a door that wrote over its input)."""
    import os

    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.abspath(a) == os.path.abspath(b)


def _edge_census_sentence(
    census: dict[str, Any], source_path: str, *, converted: bool
) -> str:
    """Say what the edge census found AND whose artifact it found it in.

    The verdict clause is identical for both subjects; only the prefix and
    the trailing explanation change.  That is deliberate — the "whose
    artifact is this" clause then sits in a fixed position, first, whatever
    the answer turns out to be, so a reader who has seen one of these has
    seen the shape of all of them.

    The reframe exists because a non-manifold edge is a defect of the mesh
    REPRESENTATION, not of the shape.  A STEP solid has no triangles and so
    cannot have one.  Run the count on a converted CAD file and the honest
    subject of the sentence is Kiln's own tessellation — a real and useful
    thing to know, and a lie the moment it is worded as a finding about the
    file the user handed us.
    """
    source_name = os.path.basename(source_path)
    non_manifold = census["non_manifold_edges"]
    total = census["total_edges"]
    if census["is_watertight"]:
        verdict = f"watertight, 0 non-manifold edges out of {total}"
    else:
        # The verdict in the closure reading's words (kiln.mesh_closure), so
        # a surface that meets itself along a line is never called open here
        # while every other door calls it closed with no holes.
        status = (census.get("closure") or {}).get("status") or "not watertight"
        touching = int(census.get("touching_edges") or 0)
        verdict = (
            f"{status}: {non_manifold} non-manifold "
            f"edge{'' if non_manifold == 1 else 's'} out of "
            f"{total} ({census['boundary_edges']} boundary, "
            f"{census['t_junction_edges']} T-junction"
            + (
                f", {touching} of them where separate pieces meet, which is "
                "not a defect of either piece"
                if touching else ""
            )
            + ")"
        )

    if not converted:
        return f"Measured directly on {source_name}: {verdict}."

    opening = f"Measured on Kiln's mesh conversion of {source_name}, not on the CAD file itself: {verdict}."
    if census["is_watertight"]:
        return (
            f"{opening} Non-manifold edges are a mesh defect and a STEP solid "
            "cannot have them, so this grades Kiln's tessellation, not your "
            "CAD: a clean result means the converted mesh is sound to slice."
        )
    # Never "your CAD is fine" here.  An open surface model is a legitimate
    # STEP that genuinely tessellates to boundary edges, so the openness can
    # belong to the source (a four-wall shell converts to 8 boundary edges of
    # 16).  Both causes get named; neither is guessed.
    return (
        f"{opening} Non-manifold edges are a mesh defect, so this grades "
        "Kiln's tessellation, not your CAD: either the conversion left gaps, "
        "or your source is an open surface model rather than a closed solid. "
        "Worth checking which in CAD before you repair — repair_mesh closes "
        "the converted mesh and never touches your original."
    )


#: What a refused edge finish carries besides its message, when it has it.
_EDGE_REFUSAL_KEYS = ("measured", "method", "cad_source", "edges", "sized_for", "nozzle", "script", "volume_mm3")


def _finish_edges_tool(kind: str, file_path: str, size_mm: float, **options: Any) -> dict:
    """The body ``add_mesh_fillet`` and ``add_mesh_chamfer`` share, once each has checked its caller."""
    from kiln.server import _error_dict

    what = "Fillet" if kind == "fillet" else "Chamfer"
    try:
        from kiln.edge_finish import finish_part

        reply = finish_part(
            file_path, kind=kind, size_mm=size_mm,
            **{key: (value if value not in ("", None) else None) for key, value in options.items() if key != "plan_only"},
            plan_only=bool(options.get("plan_only")),
        )
    except ValueError as exc:
        return _error_dict(f"Kiln couldn't add the {what.lower()}: {_plain_words.said(exc)}.", code="INVALID_ARGS")
    except Exception as exc:
        return _error_dict(f"Kiln couldn't add the {what.lower()}: {_plain_words.said(exc)}.")
    if not reply.get("success"):
        return _error_dict(
            reply["message"], code=reply["code"], extra={k: reply[k] for k in _EDGE_REFUSAL_KEYS if k in reply},
        )
    if reply.get("plan_only"):
        return reply
    try:
        from kiln_pro.plugins.git_render_tools import attach_inspect_bundle

        from kiln.step_import import ensure_mesh_path

        # A STEP input is graded against Kiln's mesh of it.
        return attach_inspect_bundle(
            reply, level="quick", stl_keys=("path",),
            self_check_before=ensure_mesh_path(file_path)[0],
        )
    except ImportError:
        return reply


class _MeshToolsPlugin:
    """Mesh manipulation, analysis, and transformation tools.

    Covers:
    - Mesh validation and quality scoring
    - Mesh repair (basic and advanced)
    - Mesh composition (merge, boolean ops, primitives)
    - Mesh transformation (scale, mirror, hollow, fillet, chamfer)
    - Mesh analysis (geometry, pockets, non-manifold, cross-section)
    - Mesh splitting and floating region removal
    - Mesh export/import (3MF, STL)
    - Mesh estimation (weight, print time)
    """

    @property
    def name(self) -> str:
        return "mesh_tools"

    @property
    def description(self) -> str:
        return "Mesh manipulation, analysis, repair, composition, and transformation"

    def register(self, mcp: Any) -> None:  # noqa: C901
        """Register mesh tools with the MCP server."""

        # ---------------------------------------------------------------
        # Mesh validation
        # ---------------------------------------------------------------

        @mcp.tool(annotations=read_only("Validate a mesh"))
        def validate_generated_mesh(file_path: str) -> dict:
            """Validate a 3D mesh file's geometry.

            Checks that the file is a valid STL, OBJ, GLB, or 3MF, has reasonable
            dimensions, an acceptable polygon count, and is manifold
            (watertight).  It does not judge whether the part PRINTS (a sound
            mesh can still rest on a point): ``analyze_printability`` gives
            that verdict, and ``validate_and_prepare`` runs the whole
            pre-print check.

            ``message`` calls the mesh valid only when it reads and is
            closed.  ``validation.valid`` says the file reads as a mesh;
            ``validation.closed_solid`` says whether it is a closed solid
            (it reads, and every piece is closed), and a mesh that is not is
            told so in ``message`` and in ``validation.warnings``.

            Args:
                file_path: Path to an STL, OBJ, GLB, or 3MF file.
            """
            from kiln.generation.validation import validate_mesh, validation_said
            from kiln.server import _error_dict, logger

            try:
                result = validate_mesh(file_path)
                return {
                    "success": True,
                    "validation": result.to_dict(),
                    "message": validation_said(result),
                }
            except Exception as exc:
                logger.exception("Unexpected error in validate_generated_mesh")
                return _error_dict(f"Kiln couldn't check the model that was made: {_plain_words.said(exc)}.", code="INTERNAL_ERROR")

        # ---------------------------------------------------------------
        # Mesh scaling
        # ---------------------------------------------------------------

        @mcp.tool(annotations=destructive("Rescale a model"))
        def rescale_model(
            file_path: str,
            target_height_mm: float | None = None,
            scale_factor: float | None = None,
            max_dimension_mm: float | None = None,
            scale_x: float | None = None,
            scale_y: float | None = None,
            scale_z: float | None = None,
            longest_side_mm: float | None = None,
        ) -> dict:
            """Rescale an STL model to meet dimensional targets.

            Useful when a generated model is the wrong size for the printer's
            build volume or doesn't match the desired dimensions.

            **Uniform scaling** -- provide exactly ONE of:

            - ``target_height_mm``: Scale so Z-axis equals this value.
            - ``scale_factor``: Uniform multiplier (2.0 = double size).
            - ``max_dimension_mm``: Scale down so largest axis fits this limit.
              It never enlarges.
            - ``longest_side_mm``: Scale up or down so the longest side is
              exactly this many mm.  Use ``target_height_mm`` for a height
              once the model stands the way it prints.

            **Per-axis scaling** -- provide ``scale_x``, ``scale_y``, and/or
            ``scale_z``.  Omitted axes default to 1.0 (no change).

            Cannot combine uniform and per-axis options.

            Args:
                file_path: Path to the STL file to rescale (modified in-place).
                target_height_mm: Desired Z-axis height in mm.
                scale_factor: Uniform scale multiplier.
                max_dimension_mm: Maximum dimension on any axis.
                scale_x: Per-axis X scale factor.
                scale_y: Per-axis Y scale factor.
                scale_z: Per-axis Z scale factor.
                longest_side_mm: The longest side, in mm, up or down.

            A note of where the model came from (``kiln.arrival``) follows the
            rescaled file; any option but ``max_dimension_mm`` marks its size
            as one the person chose.

            A part with its CAD file beside it stays a CAD part through an
            even resize: the reply's ``step_path`` is the resized CAD.  A
            per-axis stretch is made on the mesh only, and ``cad_note`` says
            so.
            """
            from kiln.arrival import hold
            from kiln.server import _check_auth, _error_dict, logger

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.cad_follow import watch
                from kiln.generation.validation import rescale_stl

                held = hold(file_path)
                watched = watch(file_path)
                result = rescale_stl(
                    file_path,
                    target_height_mm=target_height_mm,
                    scale_factor=scale_factor,
                    max_dimension_mm=max_dimension_mm,
                    scale_x=scale_x,
                    scale_y=scale_y,
                    scale_z=scale_z,
                    longest_side_mm=longest_side_mm,
                )
                held.follow(result.get("path") or file_path, size_chosen=max_dimension_mm is None)
                response = {
                    "success": True,
                    **result,
                    "message": (
                        f"Model rescaled by x={result['scale_applied']['x']}, "
                        f"y={result['scale_applied']['y']}, z={result['scale_applied']['z']}"
                        if isinstance(result["scale_applied"], dict)
                        else f"Model rescaled by {result['scale_applied']}x."
                    ),
                    **watched.follow(result.get("path") or file_path, resized=True),
                }
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                    )
                except ImportError:
                    return response
            except ValueError as exc:
                return _error_dict(_plain_words.sentence(exc), code="INVALID_INPUT")
            except Exception as exc:
                logger.exception("Unexpected error in rescale_model")
                return _error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")

        # ---------------------------------------------------------------
        # Mesh analysis
        # ---------------------------------------------------------------

        @mcp.tool(annotations=read_only("Analyze mesh geometry"))
        def analyze_mesh_geometry(file_path: str) -> dict:
            """Deep geometric and printability analysis of a 3D mesh.

            Goes beyond basic validation to compute volume, surface area,
            center of mass, overhang detection, connected components (floating
            parts), and degenerate triangles.  For whether the part prints,
            call ``analyze_printability``: its verdict is the answer.

            Use this after generating a model to understand its geometry and
            identify printability issues before sending to the slicer.

            For a STEP/STP CAD file this converts it first and every metric
            below is measured on Kiln's mesh copy — except an added ``exact``
            block, which carries the volume, surface area and envelope read
            from the CAD file's own surfaces.  Those two disagree slightly
            and the exact ones are the part's: quote ``exact`` when telling
            a user how big their CAD part is.  ``mesh_quality_scorecard``
            gives the same file a fuller intake report.

            A mesh of more than one body also gets ``body_pairs``: for each
            pair of bodies, nearest first, the smallest gap between them in
            mm and, where two overlap, the volume they share (they print
            fused).  It is what a print-in-place part (gears in a ring, a
            pin in its knuckles) is designed against.  Bodies are numbered
            as the fusion findings number them, and each one's center, box
            and volume say which part it is.

            :param file_path: Path to a mesh (.stl, .obj, .glb, .3mf) or a CAD
                file (.step, .stp), which is converted automatically.
            :returns: Dict with full mesh analysis metrics, plus ``exact``
                for CAD input and ``body_pairs`` for a mesh of several bodies.
            """
            # STEP in, mesh out — the one shared door, never a per-tool
            # branch, so the CAD format engineering customers actually send
            # works here instead of failing several layers down.
            from kiln.step_import import resolve_mesh_input

            # Kept before the door overwrites the local: every metric below
            # is measured on the CONVERTED mesh, and the exact read needs the
            # file the user actually handed in.  Reading the post-door value
            # would answer "this is already triangles" for a CAD file.
            source_path = file_path

            file_path, _conversion, _refusal = resolve_mesh_input(file_path)
            if _refusal:
                return _refusal

            from kiln.server import _error_dict

            try:
                from kiln.generation.validation import (
                    analyze_mesh,
                    exact_geometry_block,
                )

                result = analyze_mesh(file_path)
                # A file the analyzer could not read must not come back as
                # success:True with a zeroed mesh — an agent reads that as
                # "your part is empty and broken."  A read failure is an
                # ERROR about the input, never an analysis of it.
                if not result.has_geometry():
                    reason = "; ".join(result.printability_issues) or "no geometry found"
                    if str(file_path).lower().endswith((".step", ".stp")):
                        reason += (
                            ". STEP is CAD geometry, not a mesh — run "
                            "import_step_file on it first, then analyze the "
                            "converted mesh."
                        )
                    return _error_dict(
                        f"Kiln couldn't read a mesh from this file: {reason}",
                        code="UNREADABLE_INPUT",
                    )
                out = {"success": True, **result.to_dict()}
                # One shared helper, one line, no per-door branch: None for
                # an ordinary mesh, so this costs a content sniff there.
                if exact := exact_geometry_block(source_path):
                    out["exact"] = exact
                if result.connected_components > 1:
                    from kiln.fusion_check import measure_body_pairs

                    out["body_pairs"] = measure_body_pairs(file_path)
                return out
            except Exception as exc:
                return _error_dict(f"Kiln couldn't analyze the model: {_plain_words.said(exc)}.", code="ANALYSIS_ERROR")

        @mcp.tool(annotations=read_only("Detect mesh pockets"))
        def detect_mesh_pockets(
            file_path: str,
            min_depth_mm: float = 0.3,
        ) -> dict:
            """Detect pockets and cavities in a mesh before multi-part composition.

            Analyzes a base model to find recessed regions (circular or rectangular
            pockets) on top and bottom faces. Call this before compose_models or
            multi_material_print to know pocket dimensions for overlay geometry.

            :param file_path: Path to the STL file to analyze.
            :param min_depth_mm: Minimum pocket depth to report (default 0.3mm).
            :returns: Dict with pocket list, dimensions, and positions.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.generation.validation import detect_mesh_pockets as _detect

                result = _detect(file_path, min_depth_mm=min_depth_mm)
                return {"success": True, **result}
            except Exception as exc:
                return _error_dict(f"Kiln couldn't find the pockets: {_plain_words.said(exc)}.", code="DETECT_ERROR")

        @mcp.tool(annotations=read_only("Analyze non-manifold edges"))
        def analyze_non_manifold_edges(file_path: str) -> dict:
            """Count and classify non-manifold edges in a mesh.

            Reports boundary edges (shared by 1 triangle), T-junction edges
            (shared by 3+ triangles), and manifold edges (shared by exactly 2).

            This is the diagnostic version of the manifold check -- use it
            to understand exactly how many edges are problematic before
            deciding whether to repair.

            A STEP/STP CAD file is converted first and the count is taken on
            the converted mesh, because a non-manifold edge is a defect of
            the triangles, not of the shape -- a STEP solid has none to be
            defective.  So on CAD input this measures KILN'S TESSELLATION,
            which is worth knowing (it says whether the conversion came out
            clean) and is not a finding about the user's file.  ``subject``
            says which artifact was measured and ``message`` says it in
            words.  AGENT CONTRACT: when ``subject`` is
            ``"kiln_tessellation"``, carry that attribution through to the
            user -- never report the count as a verdict on their CAD.

            :param file_path: Path to a mesh (.stl, .obj, .glb) or a
                STEP/STP CAD file.
            :returns: Dict with edge count breakdown, watertight status,
                ``subject``, ``message``, and (CAD only) ``converted_from``.
            """
            # STEP in, mesh out — the one shared door, never a per-tool
            # branch, so the CAD format engineering customers actually send
            # works here instead of failing several layers down.
            from kiln.step_import import resolve_mesh_input

            source_path = file_path
            file_path, _conversion, _refusal = resolve_mesh_input(file_path)
            if _refusal:
                return _refusal

            from kiln.server import _error_dict

            try:
                from kiln.generation.validation import count_non_manifold_edges

                census = count_non_manifold_edges(file_path)
            except Exception as exc:
                # Not retryable: a file these parsers cannot read will not
                # parse on the second attempt either.
                return _error_dict(
                    f"Kiln couldn't analyze the edges: {_plain_words.said(exc)}.", code="UNREADABLE_INPUT"
                )

            # Whether a conversion HAPPENED is the path changing, never the
            # record being present: ``resolve_mesh_input`` returns the input
            # string unchanged for a mesh and a fresh temp path for CAD, so a
            # converted STEP is never reported as measured on the file itself.
            converted = file_path != source_path
            response: dict[str, Any] = {
                "success": True,
                **census,
                # Always present, both subjects.  A caveat that appears only
                # when it applies is one an absent-minded reader learns
                # nothing from when it is missing.
                "subject": "kiln_tessellation" if converted else "input_mesh",
                "message": _edge_census_sentence(
                    census, source_path, converted=converted
                ),
            }
            if converted:
                response["converted_from"] = {
                    "source_file": source_path,
                    "mesh_path": file_path,
                    # None where the conversion's origin was never written
                    # down (a pre-record cache entry); naming a plausible
                    # backend there would report what is INSTALLED as what
                    # ran.  The attribution above does not depend on it.
                    "backend": _conversion.backend if _conversion else None,
                }
            return response

        @mcp.tool(annotations=read_only("Cross-section view"))
        def cross_section_view(
            file_path: str,
            plane: str = "z",
            offset_ratio: float = 0.5,
            offset_mm: str = "",
        ) -> dict:
            """Compute a 2D cross-section of a mesh at a cutting plane.

            Slices the mesh perpendicular to the chosen axis and returns
            contour polygons and cross-sectional area.  Useful for inspecting
            internal geometry (e.g., wall thickness, hole placement).

            :param file_path: Path to STL file.
            :param plane: Axis perpendicular to the cut -- "x", "y", or "z".
            :param offset_ratio: Fractional position 0.0-1.0 (default 0.5 = midpoint).
            :param offset_mm: If set, absolute position in mm (overrides offset_ratio).
            :returns: Dict with contour_count, contour_points, cross_section_area_mm2.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("design:analyze"):
                return err
            try:
                from kiln.design_reasoning import cross_section_at_plane

                kwargs: dict[str, Any] = {
                    "plane": plane,
                    "offset_ratio": offset_ratio,
                }
                if offset_mm:
                    kwargs["offset_mm"] = float(offset_mm)

                result = cross_section_at_plane(file_path, **kwargs)
                return {"success": True, **result.to_dict()}
            except FileNotFoundError as exc:
                return _error_dict(_plain_words.sentence(exc), code="FILE_NOT_FOUND")
            except ValueError as exc:
                return _error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _error_dict(f"Kiln couldn't make the cross-section: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=read_only("Mesh quality scorecard"))
        def mesh_quality_scorecard(
            file_path: str, material: str = "", printer_id: str = "",
        ) -> dict:
            """Assess a model — a review in words for a mesh, an intake
            report for a CAD file.  Neither carries a score or a grade.

            **For a mesh** (.stl, .obj, .glb) it reviews four areas:
            - **Printability**: ``analyze_printability``'s own verdict for
              ``material`` / ``printer_id`` — pass the ones you gave
              ``analyze_printability`` and the two match
            - **Structural**: aspect ratio, base stability, component count
            - **Efficiency**: fill ratio, support waste
            - **Quality**: triangle density, degenerate count

            and returns the printability verdict and each area's notes.
            ``subject`` is ``"mesh"``.

            **For a CAD file** (.step, .stp) it returns an INTAKE REPORT.
            ``subject`` is ``"cad_file"``, in three bands:

            - ``exact`` — read from the user's file by the CAD kernel:
              volume, surface area, envelope, validity, solid/shell/face
              counts, in mm.  These match their CAD package to the decimal
              and are the numbers to quote back to them.
            - ``measured`` — what genuinely needs triangles (overhangs,
              stability, floating parts), with the conversion named and this
              part's own conversion difference stated.
            - ``about_our_copy`` — triangle and degenerate counts for Kiln's
              generated mesh, as counts, never scored.

            When quoting a CAD part's size to a user, quote ``exact`` —
            ``about_our_copy`` describes Kiln's mesh, not their design.

            :param file_path: Path to a mesh (.stl, .obj, .glb) or a CAD file
                (.step, .stp).
            :param material: Material the printability verdict is judged for.
                Left empty, no plastic is assumed: the verdict is checked with
                general figures, no one plastic's, and ``no_plastic_named``
                says so.
            :param printer_id: Optional printer the printability verdict is
                judged for.
            :returns: Dict with the printability verdict and each area's notes
                for a mesh; the three-band intake report for a CAD file.
            """
            from kiln.server import _error_dict

            # Routed by CONTENT, not by extension.  The conversion door below
            # still goes by extension; the report says so when the two
            # disagree.
            from kiln.step_import import looks_like_step, resolve_mesh_input

            if looks_like_step(file_path):
                # STEP in, mesh out — the one shared door, kept HERE rather
                # than inside the report, so the CAD wire is visible at the
                # tool the way it is in every other tool that takes geometry.
                mesh_path, conversion, refusal = resolve_mesh_input(file_path)
                if refusal:
                    return refusal
                try:
                    from kiln.generation.validation import cad_intake_report
                    from kiln.named_plastic import judged_for_any_plastic, say_when_unnamed

                    with judged_for_any_plastic(material) as plastic:
                        return say_when_unnamed(material, {
                            "success": True,
                            **cad_intake_report(
                                file_path, mesh_path, conversion,
                                material=plastic,
                                printer_id=printer_id or None,
                            ),
                        })
                except Exception as exc:
                    return _error_dict(f"Kiln couldn't read the drawing: {_plain_words.said(exc)}.")

            try:
                from kiln.generation.validation import design_scorecard
                from kiln.named_plastic import judged_for_any_plastic, say_when_unnamed

                with judged_for_any_plastic(material) as plastic:
                    return say_when_unnamed(material, {
                        "success": True,
                        "subject": "mesh",
                        **design_scorecard(
                            file_path,
                            material=plastic,
                            printer_id=printer_id or None,
                        ),
                    })
            except Exception as exc:
                return _error_dict(f"Kiln couldn't build the scorecard: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=read_only("Compare mesh versions"))
        def compare_mesh_versions(file_a: str, file_b: str) -> dict:
            """Compare two mesh files and report geometric differences.

            Computes volume change, surface area change, dimension deltas,
            center-of-mass shift, the mesh-check delta, and an approximate
            Hausdorff distance showing how far the meshes differ spatially.

            Useful for verifying that a repair, rescale, or regeneration
            actually improved the model.

            :param file_a: Path to the reference (original) mesh.
            :param file_b: Path to the modified mesh.
            :returns: Dict with comparison metrics and ``meshes_identical`` flag.
            """
            from kiln.server import _error_dict

            try:
                from kiln.generation.validation import compare_meshes

                return {"success": True, **compare_meshes(file_a, file_b)}
            except Exception as exc:
                return _error_dict(f"Kiln couldn't compare the models: {_plain_words.said(exc)}.")

        # ---------------------------------------------------------------
        # Mesh repair
        # ---------------------------------------------------------------

        def _repair_mesh_impl(
            file_path: str,
            output_path: str,
            *,
            deep: bool,
            close_holes: bool,
            weld_tolerance: str = "",
        ) -> dict:
            """Shared repair path for ``repair_mesh`` and its deprecated alias.

            ``deep=False`` runs the fast pass (vertex weld + degenerate-triangle
            removal + normal recompute).  ``deep=True`` runs the boundary-aware
            engine, which also detects boundary edges and — when *close_holes*
            is True — closes small holes via fan triangulation.  An empty
            *weld_tolerance* means the engine's auto radius; a number is mm.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                weld: float | None = None
                if weld_tolerance != "":
                    weld = float(weld_tolerance)
                if deep:
                    from kiln.generation.validation import repair_stl_advanced

                    result = repair_stl_advanced(
                        file_path,
                        output_path=output_path or None,
                        close_holes=close_holes,
                        weld_tolerance=weld,
                    )
                else:
                    from kiln.generation.validation import repair_stl

                    result = repair_stl(
                        file_path,
                        output_path=output_path or None,
                        weld_tolerance=weld,
                    )
                response = {"success": True, **result}
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                        self_check_before=file_path,
                    )
                except ImportError:
                    return response
            except Exception as exc:
                return _error_dict(f"Kiln couldn't repair the model: {_plain_words.said(exc)}.", code="REPAIR_ERROR")

        @mcp.tool(annotations=destructive("Repair a mesh"))
        def repair_mesh(
            file_path: str,
            output_path: str = "",
            close_holes: bool = False,
            weld_tolerance: str = "",
        ) -> dict:
            """Repair mesh defects: rounding-noise seams, degenerates, holes.

            Every pass first welds vertices that sit on the same point to
            within rounding noise — scanned and AI-generated meshes
            routinely carry float rounding jitter that reads as thousands of
            phantom open edges, and welding is the honest fix for those.  The
            default pass then removes zero-area triangles and recomputes face
            normals.  Pass ``close_holes=True`` for the deep pass, which
            additionally finds boundary edges (edges shared by only one
            triangle) and closes small holes via fan triangulation — use it
            when the mesh is not watertight.

            Hole closing refuses rather than ruins: sewing triangles that
            merely re-stamp existing surface are discarded, and a closure
            that collapses the enclosed volume is rolled back with the
            reason in ``unrepaired``.

            The result states the output's actual condition: ``is_watertight``
            (which also refuses to certify a sheet-cancelling zero-volume
            surface), remaining boundary/pinch edge counts,
            ``enclosed_volume_mm3`` when the surface closes up, and — when
            defects survive the pass — an ``unrepaired`` list saying which
            defect classes this tool has no repair for (pinched edges, where
            3+ triangles meet along one line, are not holes and cannot be
            sewn; they must be fixed where the geometry was made).  Read
            ``unrepaired`` before telling the user the mesh is fixed.

            :param file_path: Path to the STL file to repair.
            :param output_path: Output path.  Defaults to overwriting the input.
            :param close_holes: Also close open holes and fix boundary edges
                (slower; default False).
            :param weld_tolerance: Weld radius in mm, as a string.  Empty =
                Kiln's own tiny auto radius (removes float-rounding seams,
                never real gaps); "0" disables welding.
            :returns: Dict with repair statistics and residual-defect report.
            """
            import kiln.server as _srv
            if err := _srv._check_auth("generate"):
                return err

            return _repair_mesh_impl(
                file_path, output_path,
                deep=close_holes, close_holes=close_holes,
                weld_tolerance=weld_tolerance,
            )

        # ---------------------------------------------------------------
        # Mesh manipulation (transform, splice, hollow, thicken, etc.)
        # ---------------------------------------------------------------

        @mcp.tool(annotations=creates("Splice meshes at a height"))
        def splice_mesh_at_z(
            top_path: str,
            bottom_path: str,
            z_plane: float,
            output_path: str = "",
        ) -> dict:
            """Splice two meshes at a z-plane: top from one STL, bottom from another.

            Takes geometry ABOVE *z_plane* from *top_path* and geometry BELOW
            *z_plane* from *bottom_path*.  Triangles crossing the boundary are
            clipped cleanly.  No boolean ops -- works on non-manifold meshes.

            **Use case:** Combine a body with the correct top (e.g. logo from
            v5.3) with a body that has the correct bottom (e.g. larger pocket
            from v5.4) to create the next design iteration.

            :param top_path: STL providing geometry above z_plane.
            :param bottom_path: STL providing geometry below z_plane.
            :param z_plane: Z height (mm) where the splice happens.
            :param output_path: Output STL path. Auto-generated if empty.
            :returns: Dict with splice stats and output path.
            """
            import os
            import tempfile

            from kiln.server import _check_auth, _error_dict, logger

            if err := _check_auth("design:merge"):
                return err
            try:
                from kiln.generation.validation import splice_mesh_at_z as _splice

                if not output_path:
                    _fd, output_path = tempfile.mkstemp(suffix=".stl", prefix="kiln_splice_")
                    os.close(_fd)

                result = _splice(top_path, bottom_path, z_plane, output_path)
                response = {"success": True, **result}
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                    )
                except ImportError:
                    return response
            except Exception as exc:
                logger.exception("splice_mesh_at_z failed")
                return _error_dict(f"Kiln couldn't splice the parts: {_plain_words.said(exc)}.", code="SPLICE_ERROR")

        @mcp.tool(annotations=destructive("Mirror a model"))
        def mirror_mesh_model(file_path: str, axis: str = "x", output_path: str = "") -> dict:
            """Mirror (reflect) a mesh along an axis.

            Creates a mirror image by negating coordinates on the chosen axis
            and reversing triangle winding order to preserve correct normals.

            :param file_path: Path to the STL file.
            :param axis: Axis to mirror ("x", "y", or "z", default "x").
            :param output_path: Output path (defaults to overwriting input).
            :returns: Dict with mirror info; ``step_path`` is the mirrored
                CAD when the part's CAD file sat beside it.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.cad_follow import watch
                from kiln.generation.validation import mirror_mesh

                watched = watch(file_path)
                response = {
                    "success": True,
                    **mirror_mesh(file_path, axis=axis, output_path=output_path or None),
                }
                response.update(watched.follow(response.get("path") or output_path or file_path, mirror=axis))
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                    )
                except ImportError:
                    return response
            except Exception as exc:
                return _error_dict(f"Kiln couldn't mirror the model: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=creates("Hollow a model"))
        def hollow_mesh_model(
            file_path: str,
            wall_thickness_mm: float = 2.0,
            output_path: str = "",
        ) -> dict:
            """Create a hollow version of a mesh to save material.

            Generates an inner offset shell and combines it with the outer
            surface.  Reports estimated material savings.

            :param file_path: Path to the STL file.
            :param wall_thickness_mm: Wall thickness in mm (default 2.0).
            :param output_path: Output path (defaults to ``<name>_hollow.stl``).
            :returns: Dict with hollowing stats and material savings.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.generation.validation import hollow_mesh

                response = {
                    "success": True,
                    **hollow_mesh(
                        file_path,
                        wall_thickness_mm=wall_thickness_mm,
                        output_path=output_path or None,
                    ),
                }
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                        self_check_before=file_path,
                    )
                except ImportError:
                    return response
            except Exception as exc:
                return _error_dict(f"Kiln couldn't hollow the model: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=creates("Thicken walls"))
        def thicken_mesh_walls(
            file_path: str,
            amount_mm: float = 0.5,
            output_path: str = "",
            keep_hole_size: bool = True,
        ) -> dict:
            """Thicken a part's walls by moving every surface out *amount_mm*.

            Two routes, and the reply says which ran:

            * **The CAD file** -- pass the part's STEP file (``.step`` /
              ``.stp``), or a mesh Kiln converted from one that still sits
              beside it.  The CAD kernel moves every face exactly, and round
              holes keep their size so screws still fit.  Walls gain twice the
              amount; the outside grows twice the amount on every axis.
            * **A mesh** with no CAD file -- vertices are moved and the result
              is MEASURED against the input: the thinnest wall must gain at
              least the amount, the surface must stay closed, and every hole
              must survive.  A result that fails is refused with the
              measurements and your file is left as it was (on a part with
              holes and thin features this is the usual outcome -- use the
              CAD route).

            Openings that are not round holes (slots, vents, cutouts) narrow by
            twice the amount on either route.

            Use after ``analyze_printability`` or ``predict_print_failures``
            flags thin walls.

            AGENT DISPLAY CONTRACT: the reply carries a before|after
            self-check of the part.  Look at it and write what changed before
            calling the job done.

            :param file_path: The part: a STEP file, or a mesh (STL/OBJ/3MF).
            :param amount_mm: How far every surface moves out, in mm (0-5).
            :param output_path: Output path (defaults to ``<name>_thickened.stl``).
            :param keep_hole_size: Keep round holes at their diameter
                (default).  False lets them close in with everything else.
            :returns: ``path``, ``method`` (``cad`` or ``mesh``), the
                measurements before and after, and a ``note``; or a refusal
                saying why the result was worse than the part.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.wall_thicken import thicken_part

                reply = thicken_part(
                    file_path,
                    amount_mm=amount_mm,
                    output_path=output_path or None,
                    keep_hole_size=keep_hole_size,
                )
            except ValueError as exc:
                return _error_dict(f"Kiln couldn't thicken the walls: {_plain_words.said(exc)}.", code="INVALID_ARGS")
            except Exception as exc:
                return _error_dict(f"Kiln couldn't thicken the walls: {_plain_words.said(exc)}.")
            if not reply.get("success"):
                return _error_dict(
                    reply["message"], code=reply["code"],
                    extra={k: reply[k] for k in ("measured", "method", "cad_failure") if k in reply},
                )
            try:
                from kiln_pro.plugins.git_render_tools import (
                    attach_inspect_bundle,
                )

                from kiln.step_import import ensure_mesh_path

                # A STEP input is graded against Kiln's mesh of it.
                return attach_inspect_bundle(
                    reply, level="quick", stl_keys=("path",),
                    self_check_before=ensure_mesh_path(file_path)[0],
                )
            except ImportError:
                return reply

        @mcp.tool(annotations=creates("Round a part's edges"))
        def add_mesh_fillet(
            file_path: str,
            radius_mm: float = 1.0,
            angle_threshold_deg: float = 60.0,
            output_path: str = "",
            edges: str = "",
            printer_id: str = "",
            nozzle_mm: float | None = None,
            layer_height_mm: float | None = None,
            material: str = "",
            plan_only: bool = False,
        ) -> dict:
            """Round a part's edges, exactly, on its CAD file.

            Pass the part's STEP file (or a mesh Kiln converted from one that
            still sits beside it).  The CAD kernel rebuilds each face, so the
            result is a closed solid of the size geometry gives; it comes back
            as a mesh (``path``) and as CAD beside it (``step_path``), so the
            next edit starts from CAD again.

            Literal: it rounds the edges you select at the radius you give.
            Two things can change that, and the reply says so each time:

            * an edge on a narrow face gets a smaller radius (the face keeps
              one nozzle width of flat), or stays sharp when what is left
              would not show in a print;
            * a hole's rim stays sharp unless you select it.

            ``edges.left_sharp`` lists every selected edge left sharp, with
            its reason.  ``edges.cautions`` says what will print badly as
            asked: a finish on the bed or facing down whose surface overhangs
            past what the printer bridges, and by how much.

            A mesh with no CAD file behind it is refused, since this tool
            rounds edges only on the CAD file's exact faces.  A part made
            from an OpenSCAD script is rounded in its script; the refusal
            names it.

            AGENT DISPLAY CONTRACT: a result carries a before|after self-check
            of the part.  Look at it and write what changed before calling
            the job done.

            :param file_path: The part: a STEP file, or a mesh converted from one.
            :param radius_mm: Fillet radius in mm (default 1.0).
            :param angle_threshold_deg: An edge is sharp when the surface
                turns at least this much across it (default 60).
            :param output_path: Output ``.stl`` path (defaults to
                ``<name>_filleted.stl``); the CAD is written beside it.
            :param edges: Which edges.  Empty or ``all``: every sharp edge.
                Words narrow it -- where the edge sits as the part prints
                (``vertical``, ``top``, ``bottom``, ``under``, ``sloped``) and
                which way the corner goes (``outside``, ``inside``);
                ``holes`` selects hole rims.  Combine with commas:
                ``top,outside``.  Or name edges by id: ``e12,e15`` (ids come
                from ``plan_only``).
            :param printer_id: The printer the part is for; sizes are limited
                by its nozzle and layer height.
            :param nozzle_mm: The nozzle size, when it differs from the one
                Kiln has for the printer.
            :param layer_height_mm: The layer height it will print at.
            :param material: The material it will print in.
            :param plan_only: Return the plan and every edge's id without
                building anything.
            :returns: ``path``, ``step_path``, ``edges`` (finished, left
                sharp, cautions), ``sized_for``, ``volume_mm3`` and the
                measurements before and after; or a refusal saying why.
            """
            from kiln.edge_plan import FILLET
            from kiln.server import _check_auth

            if err := _check_auth("generate"):
                return err
            return _finish_edges_tool(
                FILLET, file_path, radius_mm, angle_threshold_deg=angle_threshold_deg, output_path=output_path,
                edges=edges, printer_id=printer_id, nozzle_mm=nozzle_mm, layer_height_mm=layer_height_mm,
                material=material, plan_only=plan_only,
            )

        @mcp.tool(annotations=creates("Bevel a part's edges"))
        def add_mesh_chamfer(
            file_path: str,
            distance_mm: float = 0.5,
            angle_threshold_deg: float = 60.0,
            output_path: str = "",
            edges: str = "",
            printer_id: str = "",
            nozzle_mm: float | None = None,
            layer_height_mm: float | None = None,
            material: str = "",
            plan_only: bool = False,
        ) -> dict:
            """Bevel a part's edges, exactly, on its CAD file.

            The flat-faced twin of ``add_mesh_fillet``: same CAD route, same
            edge selection, same reply.

            Literal: it bevels the edges you select at the distance you give
            (measured along each face from the edge).  An edge on a narrow
            face gets a smaller bevel or stays sharp, a hole's rim stays sharp
            unless selected, and ``edges.left_sharp`` gives every reason.

            A mesh with no CAD file behind it is refused, and a part made
            from an OpenSCAD script is bevelled in its script; each refusal
            says which.

            AGENT DISPLAY CONTRACT: a result carries a before|after self-check
            of the part.  Look at it and write what changed before calling
            the job done.

            :param file_path: The part: a STEP file, or a mesh converted from one.
            :param distance_mm: Bevel distance from the edge in mm (default 0.5).
            :param angle_threshold_deg: An edge is sharp when the surface
                turns at least this much across it (default 60).
            :param output_path: Output ``.stl`` path (defaults to
                ``<name>_chamfered.stl``); the CAD is written beside it.
            :param edges: Which edges; see ``add_mesh_fillet``.
            :param printer_id: The printer the part is for.
            :param nozzle_mm: The nozzle size, when it differs from the one
                Kiln has for the printer.
            :param layer_height_mm: The layer height it will print at.
            :param material: The material it will print in.
            :param plan_only: Return the plan and every edge's id without
                building anything.
            :returns: ``path``, ``step_path``, ``edges`` (finished, left
                sharp, cautions), ``sized_for``, ``volume_mm3`` and the
                measurements before and after; or a refusal saying why.
            """
            from kiln.edge_plan import CHAMFER
            from kiln.server import _check_auth

            if err := _check_auth("generate"):
                return err
            return _finish_edges_tool(
                CHAMFER, file_path, distance_mm, angle_threshold_deg=angle_threshold_deg, output_path=output_path,
                edges=edges, printer_id=printer_id, nozzle_mm=nozzle_mm, layer_height_mm=layer_height_mm,
                material=material, plan_only=plan_only,
            )

        @mcp.tool(annotations=destructive("Scale a model to fit"))
        def scale_mesh_to_fit(
            file_path: str,
            max_x_mm: float | None = None,
            max_y_mm: float | None = None,
            max_z_mm: float | None = None,
            printer_id: str = "",
            output_path: str = "",
        ) -> dict:
            """Auto-scale a mesh to fit within a build volume while maintaining aspect ratio.

            Useful when a model is too large for your printer -- this uniformly
            shrinks it to the largest size that fits.

            :param file_path: Path to mesh file (.stl).
            :param max_x_mm: Largest X size to fit, in mm.  Give all three,
                or none.  With a printer on record for this person the part
                is kept within that printer's bed whatever is given here; a
                smaller size is kept.  With no printer and nothing given, a
                256 mm cube is used and the reply says nobody chose it.
            :param max_y_mm: Largest Y size to fit, in mm.
            :param max_z_mm: Largest Z size to fit, in mm.
            :param printer_id: Optional printer: a supported model id, or the
                name of a printer set up in Kiln.  When provided, its recorded
                build volume replaces the explicit dimensions.  ``bed_used``
                says which bed was used and where it came from.
            :param output_path: Output path. Defaults to overwriting input.
            :returns: Dict with original/new dimensions and scale factor;
                ``step_path`` is the resized CAD when the part's CAD file
                sat beside it, so a CAD part stays a CAD part.
            """
            from kiln.arrival import hold
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.cad_follow import watch
                from kiln.generation.validation import scale_to_fit
                held = hold(file_path)
                watched = watch(file_path)
                typed = (
                    (max_x_mm, max_y_mm, max_z_mm)
                    if max_x_mm is not None and max_y_mm is not None and max_z_mm is not None
                    else None
                )
                bed = bed_for_door(
                    printer_id or None, stated=typed, default=default_plate(height=True), typed_may_shrink=True,
                    instead="omit printer_id and pass explicit bed/plate dimensions",
                )
                max_x_mm, max_y_mm, max_z_mm = volume3(bed) or default_plate(height=True)

                response = {
                    "success": True,
                    **scale_to_fit(
                        file_path,
                        max_x_mm=max_x_mm,
                        max_y_mm=max_y_mm,
                        max_z_mm=max_z_mm,
                        output_path=output_path or None,
                    ),
                }
                held.follow(response.get("path") or output_path or file_path)
                made = response.get("path") or output_path or file_path
                if not response.get("already_fits") or not _same_file(made, file_path):
                    response.update(watched.follow(made, resized=not response.get("already_fits")))
                response.update(printer_fields(bed))
                response[REPLY_KEY] = bed.to_dict()
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                    )
                except ImportError:
                    return response
            except ValueError as exc:
                return _error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _error_dict(f"Kiln couldn't rescale the model: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=destructive("Center a model on the bed"))
        def center_model_on_bed(
            file_path: str,
            bed_x_mm: float | None = None,
            bed_y_mm: float | None = None,
            printer_id: str = "",
            output_path: str = "",
        ) -> dict:
            """Center a mesh on the build plate and place at z=0.

            Translates the model so it sits centered on the bed with its
            lowest point touching the build plate.

            :param file_path: Path to the STL file.
            :param bed_x_mm: Build plate X dimension, in mm.  Give both, or
                neither.  With a printer on record for this person the part
                is centered on that printer's bed whatever is given here; a
                smaller size is kept.  With no printer and nothing given, a
                256 mm plate is used and the reply says nobody chose it.
            :param bed_y_mm: Build plate Y dimension, in mm.
            :param printer_id: Optional printer: a supported model id, or the
                name of a printer set up in Kiln.  When provided, its recorded
                bed size replaces the explicit dimensions.  ``bed_used`` says
                which bed was used and where it came from.
            :param output_path: Output path (defaults to overwriting input).
            :returns: Dict with translation applied.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.assumed_bed import plate_for_door
                from kiln.cad_follow import watch
                from kiln.generation.validation import center_on_bed

                watched = watch(file_path)
                bed, bed_x_mm, bed_y_mm, _plate_printer = plate_for_door(
                    printer_id or None, bed_x_mm, bed_y_mm,
                    instead="omit printer_id and pass explicit bed dimensions",
                )

                response = {
                    "success": True,
                    **center_on_bed(
                        file_path,
                        bed_x_mm=bed_x_mm,
                        bed_y_mm=bed_y_mm,
                        output_path=output_path or None,
                    ),
                }
                response.update(watched.follow(response.get("path") or output_path or file_path))
                fields = printer_fields(bed)
                if fields:
                    # A plate: its two lengths, the bed that was centered on.
                    fields["bed_dims_mm"] = [bed_x_mm, bed_y_mm]
                response.update(fields)
                response[REPLY_KEY] = bed.to_dict()
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                    )
                except ImportError:
                    return response
            except ValueError as exc:
                return _error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _error_dict(f"Kiln couldn't center the model: {_plain_words.said(exc)}.")

        # ---------------------------------------------------------------
        # Mesh composition (merge, boolean, primitives)
        # ---------------------------------------------------------------

        @mcp.tool(annotations=creates("Compose models"))
        def compose_models(file_paths: list[str], output_path: str) -> dict:
            """Merge multiple mesh files into a single combined model.

            Concatenates all triangle geometry from the input files into one
            output STL.  No boolean operations — bodies are simply combined.
            Useful for multi-part assemblies or adding components to a design.

            **See also:** ``merge_mesh_files`` for the same operation with
            a different parameter style, or ``merge_stl`` for positional
            offset support.

            :param file_paths: List of .stl/.obj/.glb file paths to merge.
            :param output_path: Path for the combined output STL.
            :returns: Dict with merge statistics.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.generation.validation import compose_stls

                result = compose_stls(file_paths, output_path)
                response = {"success": True, **result}
                # Concatenation welds nothing: two pieces that touch or
                # all-but-touch stay separate shells.  Flag those pairs.
                from kiln.fusion_check import attach_fusion_report

                response = attach_fusion_report(response, result.get("path"))
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                    )
                except ImportError:
                    return response
            except Exception as exc:
                return _error_dict(f"Kiln couldn't combine the parts: {_plain_words.said(exc)}.", code="COMPOSE_ERROR")

        @mcp.tool(annotations=creates("Merge mesh files"))
        def merge_mesh_files(
            file_paths: list[str],
            output_path: str,
        ) -> dict:
            """Combine multiple STL files into a single mesh file (simple concatenation).

            For positioning parts with x/y/z offsets, use ``merge_stl`` instead.
            Useful for composing multi-part designs into one printable file.

            :param file_paths: List of STL file paths to merge.
            :param output_path: Destination path for the merged file.
            :returns: Dict with merge statistics.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.generation.validation import merge_stl_files

                response = {"success": True, **merge_stl_files(file_paths, output_path=output_path)}
                # Concatenation welds nothing — flag touching/near pairs.
                from kiln.fusion_check import attach_fusion_report

                response = attach_fusion_report(response, response.get("path"))
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                    )
                except ImportError:
                    return response
            except Exception as exc:
                return _error_dict(f"Kiln couldn't merge the files: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=creates("Boolean mesh operation"))
        def boolean_mesh_op(
            operation: str,
            file_paths: list[str],
            output_path: str = "",
        ) -> dict:
            """Perform a CSG boolean operation on two or more STL meshes.

            Uses OpenSCAD's boolean engine to compute:
            - **union**: combine multiple bodies into one
            - **difference**: subtract subsequent bodies from the first
            - **intersection**: keep only the overlapping region

            Requires OpenSCAD installed on the system.

            **Use cases:**
            - Subtract a cylinder from a block to create a hole
            - Combine multiple parts into a single printable body
            - Create complex shapes from simple primitives

            :param operation: ``"union"``, ``"difference"``, or ``"intersection"``.
            :param file_paths: List of STL file paths (minimum 2).
            :param output_path: Output path (defaults to a temp file).
            :returns: Dict with result path, operation, and triangle count.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.generation.openscad import boolean_mesh_operation

                response = {
                    "success": True,
                    **boolean_mesh_operation(
                        operation,
                        file_paths,
                        output_path=output_path or None,
                    ),
                }
                # A union that leaves multiple bodies did not weld its
                # inputs — tangent/flush contact survives CSG untouched.
                if operation == "union":
                    from kiln.fusion_check import attach_fusion_report

                    response = attach_fusion_report(
                        response, response.get("path"), expect_single_body=True,
                    )
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                    )
                except ImportError:
                    return response
            except FileNotFoundError as exc:
                return _error_dict(_plain_words.sentence(exc), code="FILE_NOT_FOUND")
            except ValueError as exc:
                return _error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _error_dict(f"Kiln couldn't combine the shapes: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=creates("Compose a part from primitives"))
        def compose_part_from_primitives(
            operations: list[dict],
            output_path: str = "",
            center_on_bed: bool = True,
            bed_x_mm: float = 0.0,
            bed_y_mm: float = 0.0,
            printer_id: str = "",
            goal_id: str = "",
            idea: str = "",
        ) -> dict:
            """Build a functional part by composing geometric primitives with booleans.

            The **CAD-aware generation path** -- instead of asking text-to-mesh AI
            to guess at geometry, describe parts as a tree of primitives combined
            with boolean operations. Produces exact, deterministic, functional parts.

            **SAFETY DEFAULT:** ``center_on_bed=True`` is the default.  OpenSCAD
            primitives are natively centered on the model origin
            (``cylinder(h,r)`` produces geometry centered on X/Y = (0,0), which
            means half the geometry lives at NEGATIVE X/Y).  Sending such an STL
            to most FDM printers (Bambu, Prusa, Ender, Creality) — whose bed
            origin is the front-left corner — causes the nozzle to drive off-bed
            into the purge/wipe assembly on layer 1.

            With ``center_on_bed=True`` the output STL is translated so it sits
            centered on the build plate and its lowest point touches z=0: the
            plate ``center_model_on_bed`` centers on, and ``bed_used`` says
            which one and where its size came from.  Set
            ``center_on_bed=False`` only if your downstream flow expects
            origin-centered geometry (e.g. further CAD composition).

            **Operation format** -- each item is either a primitive or boolean:

            Primitive: ``{"type": "primitive", "shape": "<shape>",
            "params": {...}, "translate": [x,y,z], "rotate": [rx,ry,rz]}``

            Boolean: ``{"type": "boolean", "operation": "union|difference|intersection",
            "children": [op1, op2, ...]}``

            **Primitive shapes and params:**
            - cube: ``{"size": [x,y,z]}`` or ``{"size": scalar}``
            - cylinder: ``{"h": height, "r": radius}`` or ``{"h", "r1", "r2"}``
            - sphere: ``{"r": radius}``
            - cone: ``{"h": height, "r1": bottom_r, "r2": top_r}``
            - torus: ``{"major_r": ring_radius, "minor_r": tube_radius}``
            - wedge: ``{"width": w, "depth": d, "height": h}``
            - hex_prism: ``{"r": radius, "h": height}``  -- hexagonal (for nuts)
            - text: ``{"text": "string", "size": 10, "depth": 2}``
            - rounded_cube: ``{"size": [x,y,z], "radius": 1}``
            - pipe: ``{"h": height, "outer_r": 10, "inner_r": 8}``

            Requires OpenSCAD installed on the system.

            :param goal_id: The saved goal's id from ``design_session``, so this make
                is recorded against the goal and checked against it. Empty when
                there is no goal.
            :param idea: What the person asked for, in a short sentence of their
                own words (``"a bracket that holds a shelf to the wall"``).  With
                no ``goal_id``, Kiln keeps it as what the object is, as
                ``design_session`` does.  Leave it empty rather than guess.
            :param operations: The part as a tree of operation dicts.  A
                primitive is ``{"type": "primitive", "shape": ..., "params": {...}}``
                with optional ``"translate": [x,y,z]`` and ``"rotate": [rx,ry,rz]``;
                shape is one of ``cube``, ``cylinder``, ``sphere``, ``cone``,
                ``torus``, ``wedge``, ``hex_prism``, ``text``, ``rounded_cube``,
                ``pipe``.  A boolean is ``{"type": "boolean", "children": [...]}``
                with ``"operation"`` ``union``, ``difference`` or ``intersection``.
                Shape params are listed in the tool description.
            :param output_path: Output path (defaults to temp file).
            :param center_on_bed: Translate output to bed-center (default True).
            :param bed_x_mm: Build plate X dimension for centering, in mm.
                Give both, or neither.  With a printer on record for this
                person the part is centered on that printer's bed whatever is
                given here; a smaller size is kept.  With no printer and
                nothing given, a 256 mm plate is used and ``bed_used`` says
                nobody chose it.
            :param bed_y_mm: Build plate Y dimension for centering, in mm.
            :param printer_id: Optional printer: a supported model id, or the
                name of a printer set up in Kiln.  When provided, its recorded
                bed size replaces the explicit dimensions.
            :returns: Dict with result path, SCAD code, triangle count, and
                (if centered) ``bed_centered=True``, the plate centered on
                (``bed_dims_mm``, ``bed_used``) and the applied translation.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.assumed_bed import plate_for_door
                from kiln.generation.openscad import compose_from_primitives

                # The one plate every centering door centers on: the printer
                # named, else this person's own printer, else the size given,
                # else a plate nobody chose, said as such in ``bed_used``.
                bed, bed_x_mm, bed_y_mm, _plate_printer = plate_for_door(
                    printer_id or None, bed_x_mm, bed_y_mm,
                    instead="omit printer_id and pass explicit bed dimensions",
                )

                result = compose_from_primitives(
                    operations,
                    output_path=output_path or None,
                )
                response: dict = {"success": True, **result}

                if center_on_bed:
                    stl_path = result.get("path")
                    if stl_path:
                        try:
                            from kiln.generation.validation import center_on_bed as _center
                            centered = _center(
                                stl_path,
                                bed_x_mm=bed_x_mm,
                                bed_y_mm=bed_y_mm,
                                output_path=None,  # overwrite
                            )
                            response["bed_centered"] = True
                            response.update(printer_fields(bed))
                            # A plate: its two lengths, the bed that was centered on.
                            response["bed_dims_mm"] = [bed_x_mm, bed_y_mm]
                            response[REPLY_KEY] = bed.to_dict()
                            response["translation_applied"] = centered.get(
                                "translation"
                            ) or centered.get("translate")
                        except Exception as exc:
                            # Centering is best-effort; leave STL untouched
                            # and surface a warning.  Downstream slicer gate
                            # will still catch off-bed geometry.
                            response["bed_centered"] = False
                            response.setdefault("warnings", []).append(
                                f"bed-centering failed: {_plain_words.said(exc)}"
                            )
                # One part was asked for — a multi-body result means some
                # primitive ended flush/tangent instead of overlapping.
                from kiln.fusion_check import attach_fusion_report

                response = attach_fusion_report(
                    response, response.get("path"), expect_single_body=True,
                )
                from kiln.front_door import join_goal

                join_goal(goal_id, response, response.get("path"))
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                    )
                except ImportError:
                    return response
            except ValueError as exc:
                return _error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _error_dict(f"Kiln couldn't combine the parts: {_plain_words.said(exc)}.")

        # ---------------------------------------------------------------
        # Mesh splitting and cleanup
        # ---------------------------------------------------------------

        @mcp.tool(annotations=creates("Split a mesh into parts"))
        def split_mesh_by_component(
            file_path: str,
            output_dir: str = "",
        ) -> dict:
            """Split a multi-component mesh into separate STL files.

            Identifies disconnected bodies (components) using shared-edge
            analysis and writes each as a separate file.

            :param file_path: Path to mesh file (.stl).
            :param output_dir: Directory for output files. Defaults to input directory.
            :returns: Dict with component count and file paths.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                import os

                from kiln.generation.validation import split_by_component

                response = {
                    "success": True,
                    **split_by_component(
                        file_path,
                        output_dir=output_dir or None,
                    ),
                }
                # Render the LARGEST split component as the canonical
                # preview — that's the dominant piece and usually what
                # the user means when they ask "what did we split into?".
                # Other components live in response["file_paths"] for the
                # user to inspect_design individually.  Falls back to the
                # input mesh if no components were emitted (defensive;
                # shouldn't happen on the success path).
                _file_paths = response.get("file_paths") or []
                _preview_source = (
                    max(_file_paths, key=os.path.getsize)
                    if _file_paths
                    else file_path
                )
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", source_path=_preview_source,
                    )
                except ImportError:
                    return response
            except Exception as exc:
                return _error_dict(f"Kiln couldn't split the model: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=destructive("Remove floating regions"))
        def remove_mesh_floating_regions(
            file_path: str,
            output_path: str = "",
            keep_largest: bool = True,
            min_triangle_pct: float = 1.0,
        ) -> dict:
            """Remove small disconnected components (floating geometry).

            Downloads and marketplace models often contain support pillars,
            internal fragments, or other floating geometry.  This tool
            identifies connected components and removes the small ones.

            :param file_path: Path to the STL file.
            :param output_path: Output path (defaults to overwriting input).
            :param keep_largest: Keep only the largest component (default True).
            :param min_triangle_pct: Min triangle % to keep (when keep_largest=False).
            :returns: Dict with removal statistics.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.generation.validation import remove_floating_regions

                response = {
                    "success": True,
                    **remove_floating_regions(
                        file_path,
                        output_path=output_path or None,
                        keep_largest=keep_largest,
                        min_triangle_pct=min_triangle_pct,
                    ),
                }
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                        self_check_before=file_path,
                    )
                except ImportError:
                    return response
            except Exception as exc:
                return _error_dict(f"Kiln couldn't remove the loose pieces: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=creates("Simplify a mesh"))
        def simplify_mesh_model(
            file_path: str,
            target_ratio: float = 0.5,
            output_path: str = "",
            max_megabytes: float = 0,
        ) -> dict:
            """Reduce a mesh's triangle count, keeping its shape, for faster slicing or a smaller file.

            Kiln's servers do the work, free on every plan: a signed-in
            install sends the file and the simplified file comes back to
            ``output_path``.  The result is measured against the original
            before anything is written.  A closed part stays closed and a
            damaged one gains no new damage, and its outline, its volume
            and its surface stay within limits set for a part of its size;
            the reply carries what was measured and the limit it was held
            to (``deviation_limit_mm``).

            When the count asked for would break one of those, the fewest
            triangles that keep them all are written instead and ``note``
            says why: tell the user, and do not call again with a smaller
            ratio to force it.  When the surface moved enough to matter
            for a tight fit, ``caution`` says by how much: pass it on.
            When nothing can be removed within the limits, when the file
            has more triangles than Kiln's servers simplify at once, or
            when the servers cannot be reached (offline, signed out, no
            answer), nothing is written, the file is left as it was, and
            the reply says why and what to do.

            Reads STL, OBJ, GLB, glTF, 3MF and STEP; always writes a binary
            STL.  A 3MF with more than one color or object is refused,
            since the STL would lose them.

            To make a model fit a size limit (the largest model a Kiln
            account keeps, the largest file a print service quotes), pass
            ``max_megabytes``: the file written is at most that large, as
            close to the original as that allows, or nothing is written and
            the reply says how close it came.  ``summary`` says the size
            before and after and how closely the two look the same: show
            it, with the before and after pictures, and save the slimmer
            copy as the next version only once the person says yes.  The
            original is never replaced.

            :param file_path: Path to the mesh.
            :param target_ratio: Fraction of the triangles to keep (0.01-1.0).
                Not read when ``max_megabytes`` is given.
            :param max_megabytes: The largest the file written may be, in
                megabytes.  Left at 0, ``target_ratio`` decides.
            :param output_path: Where to write the result.  Left empty, it
                is named ``<name>_simplified`` and ``path`` says where it
                was saved (Kiln's own files folder when the servers made it).
            :returns: ``path``; ``original_triangles``, ``asked_triangles``,
                ``simplified_triangles`` and ``reduction_pct``; whether the
                surface was closed before and after (``watertight_before`` /
                ``watertight_after``) and its open edges; the measured
                ``bounding_box_change_mm`` and ``volume_change_pct``; and
                how far the surface moved: ``max_deviation_mm``,
                ``typical_deviation_mm``, ``deviation_limit_mm`` and
                ``deviation_samples`` (how many points were measured).
                ``note`` and ``caution`` as above.  Or an error saying why
                nothing was written.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln._pro_simplify_bridge import simplify

                reply = simplify(
                    file_path, target_ratio=target_ratio, output_path=output_path,
                    max_megabytes=max_megabytes,
                )
                if reply.get("success") is not True:
                    if "message" not in reply:
                        # A miss worded for a person, or the servers' own
                        # answer: passed on as it is.
                        return reply
                    return _error_dict(
                        reply["message"], code=reply["code"],
                        extra={k: reply[k] for k in ("attempts", "asked_bytes", "reached_bytes") if k in reply},
                    )
                response = {**reply, "success": True}
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(
                        response, level="quick", stl_keys=("path",),
                        self_check_before=file_path,
                    )
                except ImportError:
                    return response
            except Exception as exc:
                return _error_dict(f"Kiln couldn't simplify the model: {_plain_words.said(exc)}.")

        # ---------------------------------------------------------------
        # Mesh export / import
        # ---------------------------------------------------------------

        @mcp.tool(annotations=creates("Export as 3MF"))
        def export_model_3mf(file_path: str, output_path: str = "") -> dict:
            """Export a mesh to 3MF format (preferred by modern slicers).

            Converts STL/OBJ/GLB to 3MF, a ZIP-based XML format used by
            PrusaSlicer, OrcaSlicer, and Bambu Studio.  3MF is more compact
            and supports metadata better than STL.

            :param file_path: Path to the input mesh file.
            :param output_path: Output 3MF path.  Auto-generated if empty.
            :returns: Dict with the output file path.
            """
            import os

            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.generation.validation import export_3mf
                from kiln.slicer_layer import read as read_layer

                out = export_3mf(file_path, output_path=output_path or None)
                file_size = os.path.getsize(out)
                message = f"Exported to 3MF ({file_size} bytes)."
                designed = read_layer(out)
                if designed is not None:
                    message += (
                        f" It carries the {designed.height_mm:g} mm layer height the part was "
                        "designed in as the object's own setting, so a slicer app prints it in "
                        "those layers; a layer height set on the object there replaces it."
                    )
                return {
                    "success": True,
                    "path": out,
                    "file_size_bytes": file_size,
                    "message": message,
                }
            except Exception as exc:
                return _error_dict(f"Kiln couldn't export the 3MF: {_plain_words.said(exc)}.", code="EXPORT_ERROR")

        @mcp.tool(annotations=creates("Extract a model from 3MF"))
        def extract_model_from_3mf(file_path: str, output_path: str = "") -> dict:
            """Extract the embedded 3D model from a .3mf or .gcode.3mf file to STL.

            3MF files are ZIP archives containing XML mesh geometry.  This tool
            parses the embedded model, extracts all mesh objects, and writes a
            binary STL file ready for slicing, multi-copy printing, or further
            mesh operations.

            .. note::
                For extracting a single object's **G-code** from a multi-object
                Bambu .gcode.3mf file, use ``extract_plate_object`` instead.
                Use ``list_plate_objects`` to discover available objects.

            Works with both standard 3MF files and Bambu Studio .gcode.3mf files
            (which bundle both G-code and the source model).  When multiple
            objects exist they are merged into a single STL.

            :param file_path: Path to the .3mf or .gcode.3mf file.
            :param output_path: Output STL path (auto-generated if empty).
            :returns: Dict with output path, triangle/vertex counts, and dimensions.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("generate"):
                return err
            try:
                from kiln.generation.validation import (
                    extract_model_from_3mf as _extract,
                )

                result = _extract(file_path, output_path=output_path or None)
                response = {"success": True, **result}
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(response, level="quick")
                except ImportError:
                    return response
            except FileNotFoundError as exc:
                return _error_dict(_plain_words.sentence(exc), code="FILE_NOT_FOUND")
            except Exception as exc:
                msg = f"3MF extraction failed: {_plain_words.said(exc)}"
                result = _error_dict(msg, code="EXTRACT_ERROR")
                if "no mesh geometry" in str(exc).lower():
                    result["hint"] = (
                        "This .gcode.3mf has no mesh data. Use `list_plate_objects` "
                        "to see what objects are on the plate, then "
                        "`extract_plate_object` to extract one object's G-code."
                    )
                return result

        # ---------------------------------------------------------------
        # The 3D stage, on a file that already exists
        # ---------------------------------------------------------------

        @mcp.tool(annotations=read_only("Show a file on the 3D stage"))
        def show_on_stage(file_path: str, browser_link: bool = False, plate_number: int = 1) -> dict:
            """Open Kiln's interactive 3D stage on a file that already exists.

            The door for "let me see it" when nothing needs making: a mesh
            from an earlier session, a download, or the sliced print file
            about to go to the printer.  Nothing is re-made, re-sliced,
            imported or written.  Free on every install, like the stage.

            What the stage draws (``shows`` says which, in words):

            - An STL, OBJ or 3MF is drawn as itself; a STEP file is drawn
              from Kiln's mesh of it.
            - A sliced ``.gcode.3mf`` is drawn as the model it carries — the
              file going to the printer, in its paint, or in the filament
              each part prints from when it prints in several — with the slicer's
              skirt, brim, prime tower and supports under EXTRAS while this
              machine still holds that slice's G-code.
            - A print file with no model of its own (raw G-code, or an
              archive holding only Kiln's 1 mm placeholder) is drawn as the
              mesh this machine sliced it from, and refused, with the
              reason, when there is no record of that mesh.
            - A sliced archive that holds several plates is drawn as one of
              them, ``plate_number``: the plate the print will be.

            Before a print: open the print file here, let the person turn it
            over, then call ``issue_preview_token(file_path, door="stage")``
            for that same file — the panel's own fetch is the evidence the
            gate reads.  On a host that draws no panel, or until a panel has
            fetched since the server started, the result also carries
            ``viewer_url``: hand it over, and use ``door="url"``.  With no
            panel and no link (signed out, or offline), the result carries
            ``pictures`` made on this computer: show them, and use
            ``door="png"``.  ``shown`` says which door this result took.

            ``visualize_model`` is the still-picture door: renders to check
            yourself, and a sign-off (``door="png"``) only where this host
            can show no panel.

            A slice result that opened the stage has already drawn its print,
            from the mesh the slicer was handed, and the print gate counts
            that panel's fetch for the print file the slice wrote.  Called on
            that print file right after, this draws the same slice again,
            from the model the file carries.  Each call draws the part, even
            when the panel just above already shows it.

            When the person says they cannot see the panel (it is blank,
            closed, or shows a card), call this again with
            ``browser_link=True``: the result carries a fresh ``viewer_url``
            on any host, and the panel's fetch stops counting as a look at
            this file for the print gate, so ``door="url"`` is the sign-off.
            Never issue a preview token for a part the person has not seen.

            :param file_path: Path to an STL, OBJ, 3MF, STEP, ``.gcode.3mf``
                or G-code file on this machine.
            :param browser_link: ``True`` when the person could not see the
                inline panel: hand back a browser link in its place.
            :param plate_number: The plate to show, of a sliced archive that
                holds several.  A look at one plate is no look at another:
                name the same plate to ``issue_preview_token`` and
                ``start_print``.
            :returns: ``stage_mesh_path`` (the file the stage draws),
                ``shows`` and ``message``, ``colors`` for a print file in
                several filaments, plus ``came_from`` for a file a
                generator or a marketplace download brought in; the stage
                adds ``artifact``, ``shown`` and, when the link is the
                stage, ``viewer_url``.
            """
            from kiln import local_stage
            from kiln.server import _error_dict

            if not local_stage.enabled():
                return _error_dict(
                    "Kiln's inline 3D stage is switched off on this install "
                    "(KILN_NO_LOCAL_STAGE is set); `visualize_model` gives still "
                    "pictures and a browser stage link instead.",
                    code="STAGE_OFF",
                )
            if not os.path.isfile(file_path):
                return _error_dict(f"File not found: {file_path}", code="FILE_NOT_FOUND")
            name = os.path.basename(file_path)

            # A CAD file is drawn from Kiln's mesh of it, through the one
            # conversion door every mesh tool shares.
            from kiln.step_import import resolve_mesh_input

            mesh_input, conversion, refusal = resolve_mesh_input(file_path)
            if refusal:
                return refusal

            # Which file the stage draws is the gate's own answer, so a file
            # this door opens is a file issue_preview_token can credit, and a
            # file it refuses is one the gate knows the stage cannot show.
            from kiln.preview_evidence import stage_file_for

            staged, shows = stage_file_for(mesh_input, plate_number)
            if staged is None:
                return _error_dict(
                    f"Kiln's 3D stage can't show {name}: {shows}.", code="NOT_STAGEABLE",
                )
            if conversion is not None:
                shows = f"Kiln's mesh of the CAD file {name}"
            # The stage believes a key that names it outright
            # (kiln.stage_link.find_mesh_path), so the token is minted for
            # exactly the file the evidence must be about.  No other key in
            # this result may carry a "stage" segment.
            result = {
                "success": True,
                "stage_mesh_path": staged,
                "file_path": os.path.abspath(file_path),
                "shows": shows,
                "message": (
                    f"Kiln's 3D stage shows {shows}. `shown` says whether the "
                    "host drew the inline panel, the `viewer_url` is the stage "
                    "for now, or still `pictures` show it. Before a print, once "
                    "the person has looked, issue the preview token for this same file."
                ),
            }
            # Which way up it stands, judged but never rewritten here: this
            # door writes no geometry, so a part that lies wrong is shown as
            # it is and the result says what turn stands it (kiln.arrival_pose).
            from kiln.arrival import announce
            from kiln.stage_link import drawn_from_lines

            # A file that arrived from a generator or a marketplace says
            # where it came from (kiln.arrival).
            announce(result, file_path)
            from kiln.runtime_env import is_hosted_multitenant

            # A print file in several filaments is drawn in theirs, or says
            # why it is drawn in one.  So is a 3MF nobody sliced, where this
            # computer holds the file and what was kept beside it.
            in_filaments = staged.lower().endswith(".gcode.3mf") or (
                staged.lower().endswith(".3mf") and not is_hosted_multitenant()
            )
            if in_filaments and not drawn_from_lines(staged):
                from kiln.multicolor_3mf import print_file_colors_sentence

                said = print_file_colors_sentence(staged)
                if said:
                    result["colors"] = said

            if not is_hosted_multitenant():
                # With no panel and no browser link, the answer carries still
                # pictures made on this computer.
                result[local_stage.STILLS_WHEN_NO_DOOR] = True
                # This door is called to show a file, so its panel draws it.
                result[local_stage.SHOW_ASKED] = True
            if browser_link and not is_hosted_multitenant():
                from kiln.preview_evidence import record_not_seen

                # The person's word, kept for the file the stage draws and
                # for the file named, which the gate is asked about.
                for seen_path in {staged, os.path.abspath(file_path)}:
                    record_not_seen(seen_path, plate_number=plate_number)
                result[local_stage.BROWSER_LINK_ASKED] = True
                result["message"] = (
                    "The person could not see the inline panel. When this answer carries a "
                    f"`viewer_url`, that link is the stage for {name}: hand it to them, and once "
                    "they have looked, issue the preview token for this same file with "
                    "door='url'. When it carries none, `shown` says why: show them the pictures "
                    "from `visualize_model` instead, and use door='png'."
                )
            if drawn_from_lines(staged):
                # A sliced file drawn from its own lines stands the way its
                # slicer placed it: there is no pose to judge.
                return result
            from kiln.arrival_pose import stand_up

            pose = stand_up(mesh_input, may_turn=False)
            result["pose"] = {k: v for k, v in pose.items() if k not in ("schema", "judged_at")}
            return result

        # ---------------------------------------------------------------
        # Mesh estimation (weight, print time)
        # ---------------------------------------------------------------

        @mcp.tool(annotations=read_only("Estimate printed weight"))
        def estimate_mesh_weight(
            file_path: str,
            material: str = "",
            infill_percent: float = 20.0,
            wall_thickness_mm: float = 1.2,
        ) -> dict:
            """Estimate the printed weight of a model file (a STEP file is converted first).

            Uses the divergence theorem to compute mesh volume, then applies
            material density, infill ratio, and shell fraction for a realistic
            weight estimate.

            :param file_path: Path to a mesh (.stl, .obj, .glb, .3mf) or a CAD
                file (.step, .stp), which is converted automatically.
            :param material: Material name (pla, abs, petg, tpu, nylon, etc.).
                Name it: called without one, Kiln asks which and works nothing out.
            :param infill_percent: Infill percentage 0-100 (default 20).
            :param wall_thickness_mm: Perimeter wall thickness in mm (default 1.2).
            :returns: Dict with volume, weight estimates, bounding box.
            """
            from kiln.server import _check_auth, _error_dict

            if err := _check_auth("design:analyze"):
                return err
            from kiln.named_plastic import ask_when_unnamed

            if ask := ask_when_unnamed(material):
                return ask
            # STEP in, mesh out — the one shared door, so a part that arrives
            # as CAD is estimated as it is instead of refused layers down.
            from kiln.step_import import resolve_mesh_input

            file_path, _conversion, _refusal = resolve_mesh_input(file_path)
            if _refusal:
                return _refusal

            try:
                from kiln.design_reasoning import estimate_weight

                result = estimate_weight(
                    file_path,
                    material=material,
                    infill_percent=infill_percent,
                    wall_thickness_mm=wall_thickness_mm,
                )
                return {"success": True, **result.to_dict()}
            except FileNotFoundError as exc:
                return _error_dict(_plain_words.sentence(exc), code="FILE_NOT_FOUND")
            except ValueError as exc:
                return _error_dict(_plain_words.sentence(exc), code="INVALID_ARGS")
            except Exception as exc:
                return _error_dict(f"Kiln couldn't estimate the weight: {_plain_words.said(exc)}.")

        @mcp.tool(annotations=read_only("Estimate print time"))
        def estimate_mesh_print_time(
            file_path: str,
            layer_height_mm: float = 0.2,
            print_speed_mm_s: float = 60.0,
            material: str = "",
        ) -> dict:
            """Rough print time estimate from mesh geometry (STL/OBJ/GLB; a STEP file is converted first).

            Divides the plastic the part needs by the rate a print head lays
            it down, plus per-layer overhead.  It is a planning figure for a
            printer it is not told about: ``range_seconds`` is how far a real
            slice has sat from it, and the printer is most of that spread.

            Unlike estimate_print_time (which slices the part with the
            printer's profile, and is the real answer when a slicer is
            installed), this works directly on mesh files before slicing.

            :param file_path: Path to a mesh (.stl, .obj, .glb, .3mf) or a CAD
                file (.step, .stp), which is converted automatically.
            :param layer_height_mm: Layer height for slicing.
            :param print_speed_mm_s: Average print speed in mm/s.
            :param material: The plastic the time is for (affects per-layer overhead).
                Name it: called without one, Kiln asks which and works nothing out.
            :returns: Dict with estimated time, its range, layer count,
                deposited plastic, assumptions, and note.
            """
            from kiln.named_plastic import ask_when_unnamed

            if ask := ask_when_unnamed(material):
                return ask
            from kiln.server import _error_dict

            # STEP in, mesh out — the one shared door, so a part that arrives
            # as CAD is estimated as it is instead of refused layers down.
            from kiln.step_import import resolve_mesh_input

            file_path, _conversion, _refusal = resolve_mesh_input(file_path)
            if _refusal:
                return _refusal

            try:
                from kiln.generation.validation import estimate_print_time_from_mesh

                return {
                    "success": True,
                    **estimate_print_time_from_mesh(
                        file_path,
                        layer_height_mm=layer_height_mm,
                        print_speed_mm_s=print_speed_mm_s,
                        material=material,
                    ),
                }
            except Exception as exc:
                return _error_dict(f"Kiln couldn't estimate the print time: {_plain_words.said(exc)}.")


plugin = _MeshToolsPlugin()
