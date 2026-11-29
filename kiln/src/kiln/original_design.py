"""High-level auditing for original AI-generated 3D designs.

Combines Kiln's design intelligence, mesh validation, printability
analysis, orientation scoring, and feedback generation into one harsh
readiness audit. This is intended for original creations where agents
need a single answer to "is this actually ready to print, and if not,
what should change?"
"""

from __future__ import annotations

import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln.auto_orient import describe_orientation_change, find_optimal_orientation, worth_turning
from kiln.design_intelligence import (
    get_design_constraints,
    get_printer_design_profile,
)
from kiln.design_validator import validate_design
from kiln.generation.validation import validate_mesh
from kiln.generation_feedback import (
    analyze_for_feedback,
    design_validation_to_feedback,
    enhance_prompt_with_design_intelligence,
    generate_improved_prompt,
    resolve_printer_generation_context,
    structural_risks_to_feedback,
)
from kiln.printability import analyze_printability, passes, verdict_of


def intent_sidecar_path(mesh_path: str) -> Path | None:
    """Where the declared-intent sidecar of *mesh_path* lives, or ``None``.

    ``foo.stl`` → ``foo.stl.intent.json``.  The one spelling of that rule on
    this side: a saved goal's makes carry one, and the goal they belong to is
    named in it.
    """
    try:
        p = Path(mesh_path)
        return p.with_suffix(p.suffix + ".intent.json") if p.suffix else p.with_suffix(".intent.json")
    except (TypeError, ValueError):
        return None


def _intent_sidecar_exists(mesh_path: str) -> bool:
    """True when a declared-intent sidecar sits next to *mesh_path*.

    Judging the declared intent needs kiln-pro; seeing that it exists does
    not, and that is the whole point — an install that cannot verify a
    declared intent can still tell the user one was declared instead of
    going quiet.
    """
    sidecar = intent_sidecar_path(mesh_path)
    try:
        return sidecar is not None and sidecar.is_file()
    except OSError:
        return False


@dataclass
class AuditGate:
    """Single readiness gate inside the original-design audit.

    ``checked`` separates the two things a gate can mean.  ``checked``
    True with ``passed`` True is "we ran this and it came out clean";
    ``checked`` False is "this did not run", and then ``passed`` says
    nothing at all — it is False so no reader mistakes an unrun check
    for a clean one.  A gate that could not run is reported rather than
    left out of the list, because an absent gate reads as no concern.
    """

    name: str
    passed: bool
    severity: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)
    checked: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OriginalDesignAudit:
    """Complete audit output for an original 3D design.

    ``readiness_score`` and ``readiness_grade`` are the audit's tally: it
    ranks attempts against each other and, with the critical gates, decides
    ``ready_for_print``.  The tally starts from the printability rating, so
    like that rating it stays in the process (:data:`kiln.printability
    .RATING_KEYS`): :meth:`to_dict` leaves both out, and the reply says
    ``ready_for_print`` and ``readiness_reasons`` instead.
    """

    file_path: str
    requirements_text: str
    material: str | None
    printer_model: str | None
    build_volume_mm: dict[str, float] | None
    readiness_score: int
    readiness_grade: str
    ready_for_print: bool
    blockers: list[str]
    next_actions: list[str]
    design_requirements: dict[str, Any]
    enhanced_prompt: dict[str, Any]
    mesh_validation: dict[str, Any]
    printability: dict[str, Any]
    design_validation: dict[str, Any]
    mesh_diagnostics: dict[str, Any] | None
    orientation: dict[str, Any] | None
    structural_analysis: dict[str, Any] | None = None
    gates: list[AuditGate] = field(default_factory=list)
    feedback: list[dict[str, Any]] = field(default_factory=list)
    # Each thing that counts against the design being ready, in words, in
    # the order the tally weighs them: one line for everything the tally
    # takes off.  Empty when nothing does.
    readiness_reasons: list[str] = field(default_factory=list)
    # Printability remedies surfaced by the kiln-pro overlay.  When the
    # overlay is available (Pro+) it inspects the printability findings
    # and emits a structured list of fixes (design-side: thicken walls,
    # fillet corners; slicer-side: enable supports, lower bridging
    # speed).  This field carries the CANDIDATES — what the overlay
    # would do if the caller opted in.  None when no overlay ran.
    # See https://kiln3d.com for tier details.
    recommended_remedies: dict[str, Any] | None = None
    # Result of the remediation dispatch when ``apply_remedies=True``.
    # None when the caller didn't opt in.  When present, ``summary``
    # mirrors the overlay's ``apply_printability_remedies`` return —
    # design_fixes_applied, slicer_overrides, remediated_mesh_path,
    # manual_actions_required, etc.
    applied_remedies: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {key: value for key, value in asdict(self).items() if key not in _TALLY_KEYS}
        data["gates"] = [gate.to_dict() for gate in self.gates]
        return data


#: The audit's tally under every name a record carries it by; each record's
#: :meth:`to_dict` leaves these out (see :class:`OriginalDesignAudit`).
_TALLY_KEYS: frozenset[str] = frozenset({
    "readiness_score", "readiness_grade", "best_readiness_score", "best_readiness_grade",
})


@dataclass
class OriginalDesignGenerationAttempt:
    """Single generation attempt in the original-design loop."""

    attempt_number: int
    prompt_used: str
    provider: str
    status: str
    ready_for_print: bool
    readiness_score: int
    readiness_grade: str
    job: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    mesh_validation: dict[str, Any] | None = None
    audit: dict[str, Any] | None = None
    feedback: list[dict[str, Any]] = field(default_factory=list)
    next_prompt_suggestion: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if key not in _TALLY_KEYS}


@dataclass
class OriginalDesignGeneration:
    """Closed-loop original-design generation outcome."""

    requirements_text: str
    provider_requested: str
    provider_used: str
    provider_selection_reason: str
    material: str | None
    printer_model: str | None
    style: str | None
    max_attempts: int
    attempts_made: int
    ready_for_print: bool
    best_attempt_number: int | None
    best_readiness_score: int
    best_readiness_grade: str
    best_result_path: str | None
    summary: str
    next_actions: list[str]
    design_requirements: dict[str, Any]
    initial_prompt: dict[str, Any]
    attempts: list[OriginalDesignGenerationAttempt] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = {key: value for key, value in asdict(self).items() if key not in _TALLY_KEYS}
        data["attempts"] = [attempt.to_dict() for attempt in self.attempts]
        return data


def _score_to_grade(score: int) -> str:
    if score >= 90:
        return "A"
    if score >= 80:
        return "B"
    if score >= 70:
        return "C"
    if score >= 60:
        return "D"
    return "F"


def _build_volume_dict(
    build_volume: tuple[float, float, float] | None,
    printer_model: str | None,
) -> dict[str, float] | None:
    from kiln.assumed_bed import assumed_bed, volume3

    # The bed is the one kiln.assumed_bed picks.
    chosen = volume3(assumed_bed(printer_model, stated=build_volume))
    if chosen is not None:
        return {"x": float(chosen[0]), "y": float(chosen[1]), "z": float(chosen[2])}

    if not printer_model:
        return None

    profile = get_printer_design_profile(printer_model)
    if profile is None:
        return None

    return {
        "x": float(profile.build_volume_mm["x"]),
        "y": float(profile.build_volume_mm["y"]),
        "z": float(profile.build_volume_mm["z"]),
    }


def _printer_used(printer_model: str | None, build_volume: tuple[float, float, float] | None) -> str | None:
    """The printer every check of one design is for: the one named, else the
    model of the printer the bed is held to (:func:`kiln.assumed_bed.assumed_bed`),
    so the bed, the brief and the prompt never answer for different machines."""
    if printer_model:
        return printer_model
    from kiln.assumed_bed import assumed_bed
    from kiln.printer_model_resolver import resolve_printer_model_for

    on_record = assumed_bed(None, stated=build_volume).printer
    return (resolve_printer_model_for(on_record) or on_record) if on_record else None


def _dedupe_strings(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def _dedupe_feedback(items: list[Any]) -> list[dict[str, Any]]:
    seen: set[tuple[str, tuple[str, ...], tuple[str, ...], str]] = set()
    deduped: list[dict[str, Any]] = []

    for item in items:
        data = item.to_dict() if hasattr(item, "to_dict") else dict(item)
        key = (
            str(data.get("feedback_type", "")),
            tuple(data.get("constraints", []) or []),
            tuple(data.get("issues", []) or []),
            str(data.get("severity", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(data)

    return deduped


def _looks_like_openscad_code(text: str) -> bool:
    lowered = text.lower()
    scad_tokens = (
        "cube(",
        "cylinder(",
        "sphere(",
        "translate(",
        "rotate(",
        "linear_extrude(",
        "rotate_extrude(",
        "difference(",
        "union(",
        "module ",
    )
    return ";" in text and any(token in lowered for token in scad_tokens)


def _instantiate_generation_provider(provider_name: str) -> Any:
    normalized = provider_name.strip().lower()

    if normalized == "meshy":
        from kiln.generation.meshy import MeshyProvider

        return MeshyProvider()
    if normalized == "gemini":
        from kiln.generation.gemini import GeminiDeepThinkProvider

        return GeminiDeepThinkProvider()
    if normalized == "tripo3d":
        from kiln.generation.tripo3d import Tripo3DProvider

        return Tripo3DProvider()
    if normalized == "stability":
        from kiln.generation.stability import StabilityProvider

        return StabilityProvider()

    from kiln.generation.base import GenerationError

    raise GenerationError(
        f"Provider {provider_name!r} is not supported for original-design generation.",
        code="UNKNOWN_PROVIDER",
    )


def _resolve_original_design_provider(
    provider_name: str,
    requirements_text: str,
) -> tuple[str, Any, str]:
    from kiln.generation.base import GenerationAuthError, GenerationError

    normalized = (provider_name or "auto").strip().lower()

    if normalized == "openscad":
        raise GenerationError(
            "OpenSCAD only builds code it's given; it doesn't design from a description. "
            "Use `provider='gemini'` to design from words, or `generate_model` with "
            "your own OpenSCAD code.",
            code="INVALID_PROVIDER_INPUT",
        )

    if normalized != "auto":
        return (
            normalized,
            _instantiate_generation_provider(normalized),
            "User-selected provider.",
        )

    if _looks_like_openscad_code(requirements_text):
        raise GenerationError(
            "`generate_model_with_provider` expects natural-language requirements, not "
            "raw OpenSCAD code. Use `generate_model(provider='openscad')` to compile "
            "code directly.",
            code="INVALID_INPUT",
        )

    candidates = [
        (
            "gemini",
            "Gemini is preferred for original printable designs because it reasons "
            "into OpenSCAD and produces deterministic STL output.",
        ),
        (
            "meshy",
            "Meshy selected as the best available cloud text-to-3D fallback.",
        ),
        (
            "tripo3d",
            "Tripo3D selected as the next available text-to-3D backend.",
        ),
        (
            "stability",
            "Stability selected as the next available text-to-3D backend.",
        ),
    ]

    errors: list[str] = []
    for candidate, reason in candidates:
        try:
            return candidate, _instantiate_generation_provider(candidate), reason
        except (GenerationAuthError, GenerationError) as exc:
            errors.append(f"{candidate}: {_plain_words.said(exc)}")

    raise GenerationError(
        "No cloud generation backend is configured — and you don't need one. "
        "Default path for a custom object: write the OpenSCAD yourself and "
        "compile it locally with `compile_scad` — free, no API key, no signup. "
        "Only reach for cloud text-to-3D (Gemini/Meshy/Tripo3D/Stability, each "
        "needs the user's OWN API key) if the user explicitly asks, or wants an "
        "organic / photo-based shape OpenSCAD can't easily reach. Do NOT ask the "
        f"user to set an API key. (Provider details: {' | '.join(errors)})",
        code="NO_PROVIDER",
    )


def _await_generation_job(
    provider: Any,
    job: Any,
    *,
    timeout: int,
    poll_interval: int,
) -> Any:
    from kiln.generation.base import GenerationStatus, GenerationTimeoutError

    if job.status in {
        GenerationStatus.SUCCEEDED,
        GenerationStatus.FAILED,
        GenerationStatus.CANCELLED,
    }:
        return job

    start = time.time()
    while True:
        elapsed = time.time() - start
        if elapsed >= timeout:
            raise GenerationTimeoutError(
                f"Timed out after {timeout}s waiting for generation.",
                code="GENERATION_TIMEOUT",
            )

        job = provider.get_job_status(job.id)
        if job.status in {
            GenerationStatus.SUCCEEDED,
            GenerationStatus.FAILED,
            GenerationStatus.CANCELLED,
        }:
            return job

        time.sleep(poll_interval)


def _feedback_dicts_to_objects(
    feedback_items: list[dict[str, Any]],
    *,
    original_prompt: str,
) -> list[Any]:
    if not feedback_items:
        return []

    from kiln.generation_feedback import FeedbackType, PrintFeedback

    converted: list[PrintFeedback] = []
    for item in feedback_items:
        feedback_type = item.get("feedback_type", "printability")
        try:
            kind = FeedbackType(feedback_type)
        except ValueError:
            kind = FeedbackType.PRINTABILITY
        converted.append(
            PrintFeedback(
                original_prompt=original_prompt,
                feedback_type=kind,
                issues=list(item.get("issues", []) or []),
                constraints=list(item.get("constraints", []) or []),
                severity=str(item.get("severity", "moderate")),
            )
        )
    return converted


def _is_better_attempt(
    candidate: OriginalDesignGenerationAttempt,
    current_best: OriginalDesignGenerationAttempt | None,
) -> bool:
    if current_best is None:
        return True
    if candidate.ready_for_print != current_best.ready_for_print:
        return candidate.ready_for_print
    if candidate.readiness_score != current_best.readiness_score:
        return candidate.readiness_score > current_best.readiness_score
    return candidate.attempt_number < current_best.attempt_number


def audit_original_design(
    file_path: str,
    requirements_text: str,
    *,
    material: str | None = None,
    printer_model: str | None = None,
    build_volume: tuple[float, float, float] | None = None,
    nozzle_diameter: float | None = None,
    layer_height: float | None = None,
    max_overhang_angle: float | None = None,
    apply_remedies: bool = False,
) -> OriginalDesignAudit:
    """Run a harsh audit of an original design from intent to printability.

    :param apply_remedies: When True AND the kiln-pro printability
        overlay is installed, dispatch the overlay's structured
        remediation hints — design-side fixes (wall thickening, base
        plates, fillets) re-save the mesh via
        :func:`kiln.design_reasoning.apply_reinforcements`, slicer-side
        fixes collapse into a single overrides dict the caller can pass
        to ``reslice_with_overrides``.  Defaults to False — destructive
        mesh remediation never auto-fires.  Free / public installs
        ignore this kwarg silently because the overlay isn't available.
        Either way the audit's ``recommended_remedies`` field lists the
        candidate fixes the overlay would apply.
    """
    printer_model = _printer_used(printer_model, build_volume)
    build_volume_dict = _build_volume_dict(build_volume, printer_model)
    build_volume_tuple = (
        (
            build_volume_dict["x"],
            build_volume_dict["y"],
            build_volume_dict["z"],
        )
        if build_volume_dict
        else None
    )

    # Resolve printer context for audit prompt enrichment.
    audit_printer_ctx = resolve_printer_generation_context(material=material)

    from kiln.assumed_nozzle import assumed_nozzle
    from kiln.printability import _fitted_layer_height

    # One nozzle and one layer for every check below: the brief, the prompt,
    # the printability check and the design check judge the same part alike.
    nozzle = assumed_nozzle(printer_model, stated=nozzle_diameter)
    layer = layer_height or _fitted_layer_height(nozzle.diameter_mm)

    brief = get_design_constraints(
        requirements_text,
        material=material or audit_printer_ctx.material,
        printer_model=printer_model or audit_printer_ctx.printer_model,
        nozzle_mm=nozzle.diameter_mm,
        layer_height_mm=layer,
    )
    prompt = enhance_prompt_with_design_intelligence(
        requirements_text,
        material=material or audit_printer_ctx.material,
        printer_model=printer_model or audit_printer_ctx.printer_model,
        printer_context=audit_printer_ctx,
        nozzle_mm=nozzle.diameter_mm,
        layer_height_mm=layer,
    )
    mesh_validation = validate_mesh(file_path)

    printability = analyze_printability(
        file_path,
        nozzle_diameter=nozzle.diameter_mm,
        layer_height=layer,
        max_overhang_angle=max_overhang_angle,
        build_volume=build_volume_tuple,
        material=material,
    )
    # The engine was handed a size, not the printer: say where the size
    # really came from.
    printability.nozzle = nozzle.to_dict()
    design_validation = validate_design(
        file_path,
        requirements_text,
        material=material,
        printer_model=printer_model,
        build_volume=build_volume_tuple,
        nozzle_diameter=nozzle.diameter_mm,
        layer_height=layer,
    )

    orientation = None
    try:
        orientation = find_optimal_orientation(file_path)
    except ValueError:
        orientation = None

    diagnostics = None
    try:
        from kiln.mesh_diagnostics import diagnose_mesh

        diagnostics = diagnose_mesh(file_path)
    except ImportError:
        diagnostics = None
    except ValueError:
        diagnostics = None

    # Structural risk analysis — goes beyond printability to find
    # geometry that will snap, crack, or topple under real-world use.
    structural_risks: list[Any] = []
    structural_load: Any = None
    structural_plan: dict[str, Any] | None = None
    try:
        from kiln.design_reasoning import generate_improvement_plan as _gen_plan

        plan = _gen_plan(file_path)
        structural_risks = plan.risks
        structural_load = plan.load_analysis
        structural_plan = plan.to_dict()
    except (ValueError, ImportError):
        pass

    feedback_items: list[Any] = []
    feedback_items.extend(
        design_validation_to_feedback(design_validation, requirements_text)
    )
    feedback_items.extend(
        analyze_for_feedback(
            file_path,
            original_prompt=requirements_text,
            printability_report={
                "report": printability.to_dict(),
                "validation": mesh_validation.to_dict(),
                "mesh_diagnostics": diagnostics.to_dict() if diagnostics else None,
                "build_volume": build_volume_dict,
            },
        )
    )
    # Structural feedback — convert geometric risks into prompt constraints.
    feedback_items.extend(
        structural_risks_to_feedback(
            structural_risks,
            original_prompt=requirements_text,
            load_analysis=structural_load,
        )
    )
    feedback = _dedupe_feedback(feedback_items)

    # The one printability answer every door gives; the score below ranks
    # attempts against each other and is never the headline.
    verdict_key, verdict_text = verdict_of(printability)

    gates: list[AuditGate] = [
        AuditGate(
            name="mesh_validation",
            passed=mesh_validation.valid,
            severity="critical" if not mesh_validation.valid else "info",
            message=(
                "The file reads as a mesh."
                if mesh_validation.valid
                else "; ".join(mesh_validation.errors)
            ),
            details=mesh_validation.to_dict(),
        ),
        AuditGate(
            name="manifold_geometry",
            passed=mesh_validation.is_manifold,
            severity="critical" if not mesh_validation.is_manifold else "info",
            # The surface in the closure reading's words (kiln.mesh_closure).
            message=mesh_validation.closure.get("state") or (
                "The surface is closed (watertight)."
                if mesh_validation.is_manifold
                else "The surface is not closed."
            ),
            details={"is_manifold": mesh_validation.is_manifold},
        ),
        AuditGate(
            name="design_requirements",
            passed=design_validation.overall_pass,
            severity="critical" if not design_validation.overall_pass else "info",
            # The report itself is in the audit whole, with what it says
            # about the figures its checks read; the gate repeats only what
            # the checks found, so those lines are said once.
            message=design_validation.checks_summary or design_validation.summary,
            details={
                **design_validation.to_dict(),
                "summary": design_validation.checks_summary or design_validation.summary,
            },
        ),
        AuditGate(
            name="printability",
            # The verdict decides and is the message (kiln.printability
            # .passes): a part that prints with supports is no blocker, and
            # this audit's own bar of 75 applies where no cause is named.
            passed=passes(verdict_key, printability.score, bar=75),
            severity=(
                "critical" if verdict_key == "wont_print"
                else "info" if passes(verdict_key, printability.score, bar=75)
                else "warning"
            ),
            message=verdict_text,
            details=printability.to_dict(),
        ),
    ]

    # Structural integrity gate — critical risks block printing.  The risks
    # decide and are the message, as the verdict is for printability: a
    # critical risk fails the gate, warnings pass it as warnings (each kind
    # also costs the readiness score below once), and the structural score
    # stays in the details for comparing versions.  A file whose size puts
    # its units in question had no risk judged: the gate says it did not
    # run, and why, rather than passing over nothing.
    if structural_plan is not None and structural_plan.get("units_question"):
        gates.append(
            AuditGate(
                name="structural_integrity",
                passed=False,
                checked=False,
                severity="info",
                message=structural_plan["summary"],
                details=structural_plan,
            )
        )
    elif structural_plan is not None:
        from kiln.design_reasoning import describe_structural_risks

        struct_critical = structural_plan.get("critical_count", 0)
        struct_warnings = structural_plan.get("warning_count", 0)
        gates.append(
            AuditGate(
                name="structural_integrity",
                passed=struct_critical == 0,
                severity=(
                    "critical" if struct_critical > 0
                    else "warning" if struct_warnings > 0
                    else "info"
                ),
                message=describe_structural_risks(structural_risks),
                details=structural_plan,
            )
        )

    if diagnostics is not None:
        diag_passed = diagnostics.severity in {"clean", "minor"}
        gates.append(
            AuditGate(
                name="advanced_mesh_diagnostics",
                passed=diag_passed,
                severity="critical" if diagnostics.severity == "severe" else "warning" if not diag_passed else "info",
                message=(
                    "Advanced mesh diagnostics look healthy."
                    if diag_passed
                    else "; ".join(diagnostics.defects[:3])
                ),
                details=diagnostics.to_dict(),
            )
        )
    else:
        gates.append(
            AuditGate(
                name="advanced_mesh_diagnostics",
                passed=False,
                checked=False,
                severity="info",
                message=(
                    "Advanced mesh diagnostics did not run — trimesh is not "
                    "installed, so nothing here has been ruled out. Install "
                    "trimesh to get this check."
                ),
            )
        )

    # Orientation gate.  The message says what turning the part changes, in
    # its own units, as auto_orient_model does, and the gate warns exactly
    # when that turn gains something measurable (kiln.auto_orient
    # .worth_turning): less support, fewer overhangs, more bed contact or a
    # lower part.  The bed-contact scores stay in the details for comparing
    # versions; they are not the measure of a turn, since Kiln Pro's ranking
    # orders the poses without a score of its own.
    turn_it = orientation is not None and worth_turning(orientation)
    if orientation is not None:
        gates.append(
            AuditGate(
                name="orientation_efficiency",
                passed=not turn_it,
                severity="warning" if turn_it else "info",
                message=describe_orientation_change(orientation),
                details=orientation.to_dict(),
            )
        )

    # Optional kiln-pro intent verification: when the kiln-pro package
    # is installed and a ``<mesh>.intent.json`` sidecar exists next to
    # the mesh (written by an earlier pro-tier ``generate_from_template``
    # call), verify the mesh against the declared assertions and fold
    # the resulting gates + failure-feedback into this audit's existing
    # channels.  The retry loop in ``generate_original_design`` already
    # consumes that feedback unchanged.  Free / public installs and
    # meshes without a sidecar see the audit unchanged.  Intent
    # verification is a kiln-pro Pro+ feature — see https://kiln3d.com
    # for tier details.
    intent_critical_count = 0
    intent_warning_count = 0
    intent_reasons: list[str] = []
    intent_verification_ran = False
    try:
        from kiln_pro.bridge import pro_features
    except ImportError:
        pass
    else:
        if pro_features.is_available("intent_verification"):
            try:
                iv = pro_features.intent_verification
                intent_gates = iv.verify_intent_from_sidecar(file_path)
                intent_verification_ran = True
            except Exception:  # noqa: BLE001
                intent_gates = []
            for ig in intent_gates:
                gates.append(
                    AuditGate(
                        name=ig.name,
                        passed=ig.passed,
                        severity=ig.severity,
                        message=ig.message,
                        details=ig.details,
                    )
                )
                if not ig.passed:
                    if ig.severity == "critical":
                        intent_critical_count += 1
                        intent_reasons.append(ig.message)
                    elif ig.severity == "warning":
                        intent_warning_count += 1
                        intent_reasons.append(ig.message)
            failed_intent_gates = [g for g in intent_gates if not g.passed]
            if failed_intent_gates:
                try:
                    intent_feedback = iv.gates_to_feedback(
                        failed_intent_gates,
                        original_prompt=requirements_text,
                    )
                except TypeError:
                    # Older adapter signature without keyword arg.
                    intent_feedback = iv.gates_to_feedback(failed_intent_gates)
                except Exception:  # noqa: BLE001
                    intent_feedback = []
                for pf in intent_feedback:
                    feedback.append(
                        pf.to_dict() if hasattr(pf, "to_dict") else dict(pf)
                    )

            # Optional saved-goal summary (kiln-pro design_session
            # lifecycle).  When the mesh's intent sidecar was derived from
            # a saved design — i.e. the user committed to a goal
            # before generating — roll the per-assertion gates up into
            # one plain-language summary so the audit report can say
            # "your design matches what you asked for" (or doesn't)
            # without the user having to read each gate.  The summary
            # gate carries no score penalty: the underlying critical
            # gates already adjusted the score above.  Free / public
            # installs and meshes generated outside the saved-design
            # flow see the audit unchanged.  See https://kiln3d.com
            # for tier details.
            if pro_features.is_available("design_brief"):
                try:
                    db = pro_features.design_brief
                    intent_obj = iv.load_intent_sidecar(file_path)
                except Exception:  # noqa: BLE001
                    intent_obj = None
                if intent_obj is not None:
                    try:
                        summary_dict = db.check_brief_honor(
                            intent_gates=[g.to_dict() for g in intent_gates],
                            intent_generator=intent_obj.generator,
                        )
                    except Exception:  # noqa: BLE001
                        summary_dict = None
                    if summary_dict is not None:
                        gates.append(
                            AuditGate(
                                name=summary_dict["name"],
                                passed=summary_dict["passed"],
                                severity=summary_dict["severity"],
                                message=summary_dict["message"],
                                details=summary_dict.get("details", {}),
                            )
                        )

    # Say so when the intent check did not run.  Leaving it out of the
    # gate list made the audit report a clean bill of health over checks
    # that were never executed, which is the one direction that hurts.
    # Two different silences, and the difference matters to the reader:
    # a design with nothing declared has nothing to verify, while a
    # design that DOES carry a declared intent this install cannot read
    # is a real unknown.  Public Kiln can tell them apart, because the
    # sidecar is a file it can see even when it cannot interpret it.
    if not intent_verification_ran:
        has_intent_sidecar = _intent_sidecar_exists(file_path)
        gates.append(
            AuditGate(
                name="intent_verification",
                passed=False,
                checked=False,
                severity="info",
                message=(
                    "This design has a declared intent recorded beside it, "
                    "and this install cannot check the shape against it. "
                    "Nothing here says the design does or does not match "
                    "what was asked for. See https://kiln3d.com."
                    if has_intent_sidecar
                    else "No declared intent was recorded for this design, "
                    "so there was nothing to check the shape against."
                ),
                details={"declared_intent_present": has_intent_sidecar},
            )
        )
        if has_intent_sidecar:
            next_actions_intent = (
                "A declared intent for this design could not be checked "
                "here — confirm the shape matches what you asked for "
                "before printing."
            )
        else:
            next_actions_intent = ""
    else:
        next_actions_intent = ""

    # The tally ranks attempts against each other and, with the critical
    # gates, decides ready_for_print.  It starts from the printability
    # rating, so like that rating it stays in the process; the reply says
    # why instead: every deduction below is taken with the words that name
    # it (readiness_reasons).
    reasons: list[str] = []
    score = int(printability.score)
    if verdict_key != "ready":
        reasons.append(verdict_text)
    elif printability.score < 100 and printability.recommendations:
        reasons.append(printability.recommendations[0])
    if not mesh_validation.valid:
        score = min(score, 20)
        reasons.append("; ".join(mesh_validation.errors) or "The mesh did not pass validation.")
    if not mesh_validation.is_manifold:
        score -= 20
        reasons.append(mesh_validation.closure.get("state") or "The surface is not closed.")
    if design_validation.critical_count or design_validation.warning_count:
        score -= design_validation.critical_count * 12
        score -= design_validation.warning_count * 4
        reasons.append(design_validation.checks_summary or design_validation.summary)
    if diagnostics is not None:
        severity_penalty = {
            "clean": 0,
            "minor": 0,
            "moderate": 8,
            "severe": 20,
        }
        penalty = severity_penalty.get(diagnostics.severity, 0)
        if penalty:
            score -= penalty
            reasons.append(
                "; ".join(diagnostics.defects[:3])
                or f"Mesh diagnostics found {diagnostics.severity} defects."
            )
    if turn_it:
        score -= 5
        reasons.append(describe_orientation_change(orientation))
    # Structural risk penalty, once per KIND of risk at its worst severity:
    # six identical peg roots are one thing to round, and one narrow neck
    # read at twenty heights is one neck.  Different kinds add up, so a part
    # that gains a new kind of risk never scores higher; a critical risk is
    # heavy, a warning lighter.  The gate above still counts every risk.
    critical_kinds = {r.risk_type for r in structural_risks if r.severity == "critical"}
    warning_kinds = {r.risk_type for r in structural_risks if r.severity == "warning"} - critical_kinds
    score -= len(critical_kinds) * 15
    score -= len(warning_kinds) * 5
    if critical_kinds or warning_kinds:
        reasons.append(
            next((g.message for g in gates if g.name == "structural_integrity"), "")
        )
    # Intent-verification penalty (kiln-pro Pro+ overlay) — declared
    # geometric assertions that the mesh failed to satisfy.  Mirrors
    # the structural_integrity contribution shape; each declared assertion
    # is a kind of its own.
    score -= intent_critical_count * 15
    score -= intent_warning_count * 5
    reasons.extend(intent_reasons)
    score = max(0, min(100, score))
    grade = _score_to_grade(score)

    blockers = _dedupe_strings(
        [
            gate.message
            for gate in gates
            if not gate.passed and gate.severity == "critical"
        ]
    )

    next_actions = list(printability.recommendations)
    next_actions.extend(
        check.fix_suggestion
        for check in design_validation.checks
        if not check.passed and check.fix_suggestion
    )
    if diagnostics is not None:
        next_actions.extend(diagnostics.recommendations[:3])
    # Structural reinforcement recommendations as next actions.
    if structural_plan is not None:
        for rec in structural_plan.get("reinforcements", [])[:3]:
            desc = rec.get("description", "")
            if desc:
                next_actions.append(desc)
    if turn_it:
        # The turn and what it gains, in measured units: the line this
        # replaced promised less support, which a tall part laid down does
        # not get (it stands lower).
        next_actions.append(describe_orientation_change(orientation))
    if feedback:
        next_actions.append(
            f"Regenerate using the design-aware prompt: {prompt.improved_prompt}"
        )
    # A declared intent nobody could check is the reader's job now, so it
    # belongs in the actions rather than only in the gate list.
    if next_actions_intent:
        next_actions.append(next_actions_intent)
    next_actions = _dedupe_strings(next_actions)

    ready_for_print = all(
        gate.passed or gate.severity == "info"
        for gate in gates
        if gate.severity == "critical"
    ) and score >= 75

    # Optional kiln-pro printability overlay: when installed AND the
    # overlay has material-aware data for the requested material, run
    # the printability report through ``enrich_printability_report`` to
    # extract the structured ``recommended_actions`` list (each entry
    # carries a rule_id + design/slicer auto-fix hints).  Surface those
    # as candidate ``recommended_remedies`` so the caller sees what the
    # overlay would do.  When ``apply_remedies=True``, dispatch them
    # via ``apply_printability_remedies`` — the result lands in
    # ``applied_remedies`` and the caller can read which fixes ran vs
    # which need manual action.  Free / public installs and meshes
    # without an overlay match see the audit unchanged.  See
    # https://kiln3d.com for tier details.
    recommended_remedies: dict[str, Any] | None = None
    applied_remedies: dict[str, Any] | None = None
    try:
        from kiln_pro.bridge import pro_features as _po_pro_features
    except ImportError:
        _po_pro_features = None  # type: ignore[assignment]
    if _po_pro_features is not None and _po_pro_features.is_available(
        "printability_overlay"
    ):
        try:
            overlay = _po_pro_features.printability_overlay
            # For the nozzle the check above ran with, not the overlay's
            # own baseline: its floors scale with the size.
            checked_for = (getattr(printability, "nozzle", None) or {}).get("diameter_mm")
            try:
                enriched = overlay.enrich_printability_report(
                    {**printability.to_dict(), "layer_height_mm": layer},
                    material,
                    printer_model,
                    **({"nozzle_diameter_mm": checked_for} if checked_for else {}),
                )
            except TypeError:
                # A kiln-pro from before the overlay took a nozzle size.
                enriched = overlay.enrich_printability_report(
                    {**printability.to_dict(), "layer_height_mm": layer}, material, printer_model,
                )
            enrichment_block = (
                enriched.get("enrichment") if isinstance(enriched, dict) else None
            )
        except Exception:  # noqa: BLE001
            enrichment_block = None
        if isinstance(enrichment_block, dict):
            candidate_actions = enrichment_block.get("recommended_actions") or []
            if isinstance(candidate_actions, list) and candidate_actions:
                recommended_remedies = {
                    "actions": list(candidate_actions),
                    "applied": False,
                }
                if apply_remedies:
                    try:
                        applied_remedies = overlay.apply_printability_remedies(
                            enrichment_block,
                            file_path,
                        )
                    except Exception:  # noqa: BLE001
                        applied_remedies = None
                    if isinstance(applied_remedies, dict):
                        recommended_remedies["applied"] = True

    return OriginalDesignAudit(
        file_path=file_path,
        requirements_text=requirements_text,
        material=material,
        printer_model=printer_model,
        build_volume_mm=build_volume_dict,
        readiness_score=score,
        readiness_grade=grade,
        ready_for_print=ready_for_print,
        blockers=blockers,
        next_actions=next_actions,
        design_requirements=brief.to_dict(),
        enhanced_prompt=prompt.to_dict(),
        mesh_validation=mesh_validation.to_dict(),
        printability=printability.to_dict(),
        design_validation=design_validation.to_dict(),
        mesh_diagnostics=diagnostics.to_dict() if diagnostics else None,
        orientation=orientation.to_dict() if orientation else None,
        structural_analysis=structural_plan,
        gates=gates,
        feedback=feedback,
        readiness_reasons=_dedupe_strings([reason for reason in reasons if reason]),
        recommended_remedies=recommended_remedies,
        applied_remedies=applied_remedies,
    )


def generate_original_design(
    requirements_text: str,
    *,
    provider: str = "auto",
    material: str | None = None,
    printer_model: str | None = None,
    style: str | None = None,
    output_dir: str | None = None,
    build_volume: tuple[float, float, float] | None = None,
    nozzle_diameter: float | None = None,
    layer_height: float | None = None,
    max_overhang_angle: float | None = None,
    timeout: int = 600,
    poll_interval: int = 10,
    max_attempts: int = 2,
) -> OriginalDesignGeneration:
    """Generate, validate, and audit an original design across a few attempts."""
    from kiln.generation import (
        GenerationError,
        GenerationStatus,
        GenerationTimeoutError,
        GenerationValidationError,
    )

    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1.")
    if poll_interval < 1:
        raise ValueError("poll_interval must be at least 1 second.")

    printer_model = _printer_used(printer_model, build_volume)
    build_volume_dict = _build_volume_dict(build_volume, printer_model)
    from kiln.output_paths import kiln_output_dir

    effective_output_dir = output_dir or kiln_output_dir("kiln_original_designs")
    os.makedirs(effective_output_dir, exist_ok=True)

    # Resolve live printer context — auto-detect material, nozzle, build
    # volume, and common failure patterns from the actual printer state.
    printer_ctx = resolve_printer_generation_context(
        material=material,
        printer_name=None,  # Default printer.
    )
    # Use printer-resolved material if the user didn't specify one.
    effective_material = material or printer_ctx.material

    from kiln.assumed_nozzle import assumed_nozzle

    # The nozzle each attempt's audit judges with, so the brief and the
    # prompt ask for the walls the audit will hold the result to.
    seed_nozzle = assumed_nozzle(printer_model, stated=nozzle_diameter)
    from kiln.printability import _fitted_layer_height

    seed_layer = layer_height or _fitted_layer_height(seed_nozzle.diameter_mm)

    brief = get_design_constraints(
        requirements_text,
        material=effective_material,
        printer_model=printer_model or printer_ctx.printer_model,
        nozzle_mm=seed_nozzle.diameter_mm,
        layer_height_mm=seed_layer,
    )
    seed_prompt = enhance_prompt_with_design_intelligence(
        requirements_text,
        material=effective_material,
        printer_model=printer_model or printer_ctx.printer_model,
        printer_context=printer_ctx,
        nozzle_mm=seed_nozzle.diameter_mm,
        layer_height_mm=seed_layer,
    )
    provider_used, generation_provider, selection_reason = _resolve_original_design_provider(
        provider,
        requirements_text,
    )

    current_prompt = seed_prompt.improved_prompt
    attempts: list[OriginalDesignGenerationAttempt] = []
    best_attempt: OriginalDesignGenerationAttempt | None = None

    for attempt_number in range(1, max_attempts + 1):
        attempt = OriginalDesignGenerationAttempt(
            attempt_number=attempt_number,
            prompt_used=current_prompt,
            provider=provider_used,
            status="pending",
            ready_for_print=False,
            readiness_score=0,
            readiness_grade="F",
        )

        try:
            job = generation_provider.generate(
                current_prompt,
                format="stl",
                style=style,
                output_dir=effective_output_dir,
            )
            job = _await_generation_job(
                generation_provider,
                job,
                timeout=timeout,
                poll_interval=poll_interval,
            )
            attempt.job = job.to_dict()

            if job.status != GenerationStatus.SUCCEEDED:
                attempt.status = "generation_failed"
                attempt.error = job.error or f"Generation {job.status.value}."
                attempts.append(attempt)
                if _is_better_attempt(attempt, best_attempt):
                    best_attempt = attempt
                break

            result = generation_provider.download_result(
                job.id,
                output_dir=effective_output_dir,
            )

            # A GLB or OBJ is audited as the STL beside it, through the one
            # helper every door a generated file arrives through uses.
            from kiln.format_conversion import convert_generated_result

            result, conversion = convert_generated_result(result, tool="audit_original_design")

            if result.format not in {"stl", "obj"}:
                raise GenerationValidationError(
                    f"Provider returned a {result.format} file that Kiln could not turn into an STL to audit.",
                    code="UNSUPPORTED_FORMAT",
                )

            attempt.result = result.to_dict()
            if conversion is not None:
                # The receipt rides the attempt record like every other fact
                # about how this candidate came to be.
                attempt.result["conversion"] = conversion
            validation = validate_mesh(result.local_path)
            attempt.mesh_validation = validation.to_dict()

            if validation.valid:
                audit = audit_original_design(
                    result.local_path,
                    requirements_text,
                    material=material,
                    printer_model=printer_model,
                    build_volume=build_volume,
                    nozzle_diameter=nozzle_diameter,
                    layer_height=layer_height,
                    max_overhang_angle=max_overhang_angle,
                )
                attempt.audit = audit.to_dict()
                attempt.feedback = audit.feedback
                attempt.ready_for_print = audit.ready_for_print
                attempt.readiness_score = audit.readiness_score
                attempt.readiness_grade = audit.readiness_grade
                attempt.status = "audited"
            else:
                validation_feedback = analyze_for_feedback(
                    result.local_path,
                    original_prompt=current_prompt,
                    printability_report={
                        "validation": validation.to_dict(),
                        "build_volume": build_volume_dict,
                    },
                )
                attempt.feedback = _dedupe_feedback(validation_feedback)
                attempt.status = "validation_failed"
                attempt.error = "; ".join(validation.errors) or "Generated mesh failed validation."

            if _is_better_attempt(attempt, best_attempt):
                best_attempt = attempt

            if attempt.ready_for_print:
                attempts.append(attempt)
                break

            retry_feedback = _feedback_dicts_to_objects(
                attempt.feedback,
                original_prompt=current_prompt,
            )
            if attempt_number < max_attempts and retry_feedback:
                improved = generate_improved_prompt(
                    current_prompt,
                    retry_feedback,
                    iteration=attempt_number,
                )
                attempt.next_prompt_suggestion = improved.improved_prompt
                current_prompt = improved.improved_prompt

            attempts.append(attempt)

            if attempt_number < max_attempts and not attempt.next_prompt_suggestion:
                break

        except (
            GenerationError,
            GenerationTimeoutError,
            ValueError,
        ) as exc:
            attempt.status = "error"
            attempt.error = str(exc)
            attempts.append(attempt)
            if _is_better_attempt(attempt, best_attempt):
                best_attempt = attempt
            break

    if best_attempt is None:
        raise RuntimeError("Original design generation produced no attempts.")

    next_actions: list[str] = []
    if best_attempt.audit:
        next_actions.extend(best_attempt.audit.get("next_actions", []) or [])
    elif best_attempt.feedback:
        next_actions.append(
            "Regenerate using the improved prompt constraints from the previous attempt."
        )
    if not best_attempt.ready_for_print and not next_actions:
        next_actions.append(
            "Refine the prompt, switch to Gemini for better CAD reasoning, and retry."
        )
    next_actions = _dedupe_strings(next_actions)

    best_result_path = None
    if best_attempt.result:
        best_result_path = str(best_attempt.result.get("local_path") or "")

    # Attempts are ranked by their scores; what a person reads is the
    # outcome of the best one.
    summary = f"Best of {len(attempts)} attempt(s), via {provider_used}."
    if best_attempt.ready_for_print:
        summary += " The design is ready for print."
    elif best_attempt.error:
        summary += f" Blocked by: {best_attempt.error}"
    else:
        summary += " More iteration is needed before printing."

    return OriginalDesignGeneration(
        requirements_text=requirements_text,
        provider_requested=provider,
        provider_used=provider_used,
        provider_selection_reason=selection_reason,
        material=material,
        printer_model=printer_model,
        style=style,
        max_attempts=max_attempts,
        attempts_made=len(attempts),
        ready_for_print=best_attempt.ready_for_print,
        best_attempt_number=best_attempt.attempt_number,
        best_readiness_score=best_attempt.readiness_score,
        best_readiness_grade=best_attempt.readiness_grade,
        best_result_path=best_result_path,
        summary=summary,
        next_actions=next_actions,
        design_requirements=brief.to_dict(),
        initial_prompt=seed_prompt.to_dict(),
        attempts=attempts,
    )
