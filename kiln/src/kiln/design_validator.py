"""Design validation pipeline — check generated STL against design constraints.

Validates a generated model *after* creation against the DesignBrief
constraints that were established *before* generation.  Catches geometry
that violates material limits, exceeds build volume, or creates
stability risks.

The pipeline:
    1. Get a DesignBrief from design intelligence (material, patterns, rules)
    2. Run printability analysis on the mesh (existing engine)
    3. Compare geometry against DesignBrief constraints (wall thickness,
       overhang angles, stability, bridges, adhesion)
    4. Return a structured report with pass/fail per check, severity,
       and actionable fix descriptions

Public API:
    validate_design          — full validation pipeline
    validation_to_feedback   — convert failures to generation feedback
    DesignValidationCheck    — single check result dataclass
    DesignValidationReport   — full report dataclass
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class DesignValidationCheck:
    """Result of a single validation check."""

    check_name: str
    passed: bool
    severity: str  # "critical", "warning", "info"
    actual_value: float | str
    required_value: float | str
    fix_suggestion: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_name": self.check_name,
            "passed": self.passed,
            "severity": self.severity,
            "actual_value": self.actual_value,
            "required_value": self.required_value,
            "fix_suggestion": self.fix_suggestion,
        }


@dataclass
class DesignValidationReport:
    """Full design validation report."""

    file_path: str
    requirements_text: str
    material: str | None
    overall_pass: bool
    checks: list[DesignValidationCheck] = field(default_factory=list)
    critical_count: int = 0
    warning_count: int = 0
    summary: str = ""
    #: When no material was picked for the part: the analysis's basic
    #: material block (``kiln.design_intelligence.material_basic_of``).
    material_basic: dict[str, Any] | None = None
    #: :attr:`summary` without what it says about the figures the checks
    #: read (why they are general, the day's allowance, what they leave
    #: out): for a reply that repeats the summary beside this report, so
    #: those lines are said once.  Not part of :meth:`to_dict`.
    checks_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        out = {
            "file_path": self.file_path,
            "requirements_text": self.requirements_text,
            "material": self.material,
            "overall_pass": self.overall_pass,
            "checks": [c.to_dict() for c in self.checks],
            "critical_count": self.critical_count,
            "warning_count": self.warning_count,
            "summary": self.summary,
        }
        if self.material_basic is not None:
            out["material_basic"] = dict(self.material_basic)
        return out


# ---------------------------------------------------------------------------
# Internal check functions
# ---------------------------------------------------------------------------


def _check_wall_thickness(
    min_wall_mm: float,
    required_mm: float,
    *,
    material_name: str = "",
    floor_mm: float | None = None,
    floor_why: str = "",
) -> DesignValidationCheck:
    """Check wall thickness against the required wall.

    *floor_mm* is the thinnest wall the plastic closes at all: below it the
    check is critical.  Between it and *required_mm* (the recommended wall,
    or the brief's own minimum) it is a warning.  With no floor given, a wall
    under half the required one is critical.  *floor_why* says why the floor
    is what it is (a static-safe grade's electrical minimum), said with a
    critical result."""
    passed = min_wall_mm >= required_mm
    material_clause = f" for {material_name}" if material_name else ""
    critical_below = floor_mm if floor_mm is not None else required_mm * 0.5

    if passed:
        severity = "info"
        fix = ""
    elif min_wall_mm < critical_below:
        severity = "critical"
        fix = (
            f"Increase wall thickness to at least {required_mm:.1f} mm"
            f"{material_clause}. Thinnest point is {min_wall_mm:.2f} mm "
            f"— thicken thin regions or increase the wall count in the slicer."
        )
        if floor_why:
            # The floor is the plastic's electrical minimum: the model's
            # walls have to be drawn thicker, and why is said.
            fix = (
                f"Increase wall thickness to at least {required_mm:.1f} mm"
                f"{material_clause}. Thinnest point is {min_wall_mm:.2f} mm. {floor_why}"
            )
    else:
        severity = "warning"
        fix = (
            f"Increase wall thickness to at least {required_mm:.1f} mm. "
            f"Current minimum is {min_wall_mm:.2f} mm{material_clause}."
        )

    return DesignValidationCheck(
        check_name="wall_thickness",
        passed=passed,
        severity=severity,
        actual_value=round(min_wall_mm, 2),
        required_value=required_mm,
        fix_suggestion=fix,
    )


def _unmeasured_wall_check(required_mm: float) -> DesignValidationCheck:
    """The wall check when the analysis could not measure the file's walls:
    it says so and states no thickness."""
    return DesignValidationCheck(
        check_name="wall_thickness",
        passed=False,
        severity="warning",
        actual_value="not measured",
        required_value=required_mm,
        fix_suggestion=(
            "Kiln could not measure this file's walls. Make sure the thinnest wall "
            f"is at least {required_mm:.1f} mm."
        ),
    )


def _check_overhang_angle(
    max_overhang_deg: float,
    limit_deg: float,
    *,
    material_name: str = "",
    layer_height_mm: float | None = None,
) -> DesignValidationCheck:
    """Check overhang angle against the material's unsupported limit at
    *layer_height_mm*, which the fix names: a thicker layer holds a
    shallower overhang.

    The printability engine reports ``max_overhang_angle`` in the usual
    FDM convention: degrees from vertical, where 0 is a vertical wall and
    90 is a horizontal ceiling. Higher values are more difficult to print.
    """
    # No overhangs detected = pass.
    if max_overhang_deg == 0:
        return DesignValidationCheck(
            check_name="overhang",
            passed=True,
            severity="info",
            actual_value=0,
            required_value=limit_deg,
            fix_suggestion="",
        )

    passed = max_overhang_deg <= limit_deg
    material_clause = f" for {material_name}" if material_name else ""
    if layer_height_mm:
        material_clause += f" at {layer_height_mm:g} mm layers"

    if passed:
        severity = "info"
        fix = ""
    else:
        severity = "warning"
        fix = (
            f"Re-orient the model to reduce overhangs below "
            f"{limit_deg:.0f} degrees{material_clause}, or enable "
            f"supports for steep regions."
        )

    return DesignValidationCheck(
        check_name="overhang",
        passed=passed,
        severity=severity,
        actual_value=round(max_overhang_deg, 1),
        required_value=limit_deg,
        fix_suggestion=fix,
    )


def _check_stability(
    file_path: str,
    *,
    material: str = "",
    printer: str = "",
    layer_height_mm: float | None = None,
) -> DesignValidationCheck:
    """Whether the model stays put on the plate while it prints, as Kiln's
    servers answered it (:func:`kiln._pro_stands_bridge.on_the_plate`).

    A model at risk fails the check with the answer's own sentence: critical
    when it is likely to get knocked over, a warning when it may.  A model
    that was not checked fails it too, as information: the sentence says why
    and the fix.  Only a model that was checked and stays put passes.
    """
    from kiln._pro_stands_bridge import on_the_plate

    answer = on_the_plate(
        file_path, material=material or "", printer=printer or "", layer_height_mm=layer_height_mm,
    )
    wanted = "stays put on the plate"
    if answer.checked and answer.stays:
        return DesignValidationCheck(
            check_name="stability", passed=True, severity="info",
            actual_value=answer.level, required_value=wanted, fix_suggestion="",
        )
    if answer.quiet:
        # No exact answer, and a rough look at its size flagged nothing.
        return DesignValidationCheck(
            check_name="stability", passed=True, severity="info",
            actual_value="nothing flagged by a rough look", required_value=wanted, fix_suggestion="",
        )
    if answer.checked:
        # Likely to get knocked over holds the design back, as it does in
        # the printability report and the structural analysis; "may" warns.
        from kiln._pro_stands_bridge import LIKELY

        return DesignValidationCheck(
            check_name="stability", passed=False,
            severity="critical" if answer.level == LIKELY else "warning",
            actual_value=answer.level, required_value=wanted, fix_suggestion=answer.said,
        )
    return DesignValidationCheck(
        check_name="stability", passed=False,
        severity="critical" if answer.refused else "info",
        actual_value="cannot be judged" if answer.refused else "not checked",
        required_value=wanted, fix_suggestion=answer.said,
    )


def _check_bridge_length(
    max_bridge_mm: float,
    limit_mm: float,
    *,
    material_name: str = "",
) -> DesignValidationCheck:
    """Check bridge length against the material's max bridge limit."""
    passed = max_bridge_mm <= limit_mm
    material_clause = f" for {material_name}" if material_name else ""

    if passed:
        severity = "info"
        fix = ""
    else:
        severity = "warning"
        fix = (
            f"Longest bridge is {max_bridge_mm:.1f} mm, "
            f"maximum{material_clause} is {limit_mm:.0f} mm. "
            f"Reduce bridge spans or enable supports in the slicer."
        )

    return DesignValidationCheck(
        check_name="bridge_length",
        passed=passed,
        severity=severity,
        actual_value=round(max_bridge_mm, 1),
        required_value=limit_mm,
        fix_suggestion=fix,
    )


def _check_bed_adhesion(
    contact_percentage: float,
    *,
    min_contact_pct: float = 15.0,
) -> DesignValidationCheck:
    """Check bed adhesion by contact area percentage."""
    passed = contact_percentage >= min_contact_pct

    if passed:
        severity = "info"
        fix = ""
    elif contact_percentage < 5.0:
        severity = "warning"
        fix = (
            f"Very low bed contact ({contact_percentage:.1f}%). "
            f"Add a flat base, use a brim or raft, or re-orient to "
            f"increase the contact surface above {min_contact_pct:.0f}%."
        )
    else:
        severity = "warning"
        fix = (
            f"Low bed contact ({contact_percentage:.1f}%). "
            f"Consider adding a brim or re-orienting the model."
        )

    return DesignValidationCheck(
        check_name="bed_adhesion",
        passed=passed,
        severity=severity,
        actual_value=round(contact_percentage, 1),
        required_value=min_contact_pct,
        fix_suggestion=fix,
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def validate_design(
    file_path: str,
    requirements_text: str,
    *,
    material: str | None = None,
    printer_model: str | None = None,
    build_volume: tuple[float, float, float] | None = None,
    nozzle_diameter: float | None = None,
    layer_height: float | None = None,
) -> DesignValidationReport:
    """Validate a generated model against design intelligence constraints.

    :param file_path: Path to the STL or OBJ file.
    :param requirements_text: Natural language requirements (same text
        used for ``analyze_design_requirements``).
    :param material: Optional material override (e.g. ``"petg"``).
    :param printer_model: Optional printer model for capability lookup.
    :param build_volume: Optional (X, Y, Z) build volume in mm.
    :param nozzle_diameter: The nozzle the part is printed with, when known:
        the walls are measured and judged for it.  Unset, the reference
        nozzle.
    :param layer_height: The layer height the part is printed at, when
        known: the overhangs are judged for it.  Unset, the layer Kiln
        slices the nozzle at.
    :returns: A :class:`DesignValidationReport`.
    :raises ValueError: If the file cannot be parsed.
    """
    from kiln.design_intelligence import get_design_constraints, material_basic_of
    from kiln.generic_limits import stated_nozzle_mm
    from kiln.printability import _fitted_layer_height, analyze_printability

    # One layer for every check below, as the printability check reads it.
    if layer_height is None:
        layer_height = _fitted_layer_height(stated_nozzle_mm(nozzle_diameter))

    path = Path(file_path)
    if not path.is_file():
        raise ValueError(f"File not found: {file_path}")

    # 1. Get DesignBrief from design intelligence.
    brief = get_design_constraints(
        requirements_text,
        material=material,
        printer_model=printer_model,
        nozzle_mm=nozzle_diameter,
        layer_height_mm=layer_height,
    )

    # 2. Run printability analysis, for the plastic the checks judge: one
    # plastic's limits read for the call, not a second one's as well.
    picked = brief.recommended_material
    report = analyze_printability(
        file_path,
        nozzle_diameter=nozzle_diameter,
        layer_height=layer_height,
        build_volume=build_volume,
        material=picked.material.material_id if picked and picked.material else None,
    )
    report_dict = report.to_dict()

    overhangs = report_dict.get("overhangs", {})
    thin_walls = report_dict.get("thin_walls", {})
    bridging_data = report_dict.get("bridging", {})


    rules = brief.combined_rules
    rec_material = brief.recommended_material
    material_name = ""
    material_limits: dict[str, Any] = {}

    resolved_material_id: str | None = None
    limits_notes: list[str] = []
    from kiln.material_limits import WALL_RECOMMENDED, limits_for

    if rec_material and rec_material.material:
        material_name = rec_material.material.display_name
        resolved_material_id = rec_material.material.material_id
        # One plastic's limits, from the one helper every check reads.
        plastic_limits = limits_for(resolved_material_id, nozzle_mm=nozzle_diameter, layer_height_mm=layer_height)
        material_limits = plastic_limits.design_limits()
        limits_notes = plastic_limits.notes()
    else:
        # No plastic picked: the wall check reads the plastic the person
        # named through the one helper every check reads (which says once
        # when it cannot place the name), else the general figures with
        # nothing asked.
        plastic_limits = limits_for(material or None, nozzle_mm=nozzle_diameter, layer_height_mm=layer_height)
    # The wall check warns below the recommended wall: the plastic's own
    # where it was read, the general three-line wall otherwise.
    wall_limits = _wall_limits(plastic_limits)
    recommended = plastic_limits.value(WALL_RECOMMENDED)
    if recommended and material_limits:
        material_limits.setdefault("recommended_wall_thickness_mm", float(recommended))

    # 3. Run checks.
    checks: list[DesignValidationCheck] = []

    # Wall thickness: the thinnest wall the analysis measured, judged for
    # every caller against the wall that closes (critical below it) and the
    # recommended wall (a warning below it).
    min_wall_required = _resolve_wall_thickness(rules, wall_limits)
    wall_floor = _wall_floor(rules, wall_limits)
    brief_wall = rules.get("min_wall_thickness_mm")
    if isinstance(brief_wall, (int, float)):
        # A wall under half the brief's own minimum stays critical, as the
        # material floor is.
        wall_floor = max(wall_floor or 0.0, 0.5 * float(brief_wall))
    if min_wall_required is not None:
        measured_wall = thin_walls.get("min_wall_thickness_mm")
        if isinstance(measured_wall, (int, float)) and not isinstance(measured_wall, bool) and measured_wall > 0:
            from kiln.material_limits import ESD_WALL

            checks.append(
                _check_wall_thickness(
                    float(measured_wall), min_wall_required, material_name=material_name, floor_mm=wall_floor,
                    floor_why=(
                        plastic_limits.why.get(ESD_WALL, "")
                        if plastic_limits.static_safe_floor() and wall_floor == plastic_limits.wall_floor_mm()
                        else ""
                    ),
                )
            )
        else:
            checks.append(_unmeasured_wall_check(min_wall_required))

    # Overhang angle
    overhang_limit = material_limits.get("max_unsupported_overhang_deg")
    if overhang_limit is not None:
        actual_overhang = overhangs.get("max_overhang_angle", 0)
        checks.append(
            _check_overhang_angle(
                actual_overhang, overhang_limit, material_name=material_name, layer_height_mm=layer_height,
            )
        )

    # Stays put on the plate while it prints
    checks.append(
        _check_stability(
            # The plastic's id, never its display name, which no table holds.
            file_path, material=resolved_material_id or material or "", printer=printer_model or "",
            layer_height_mm=layer_height,
        )
    )

    # Bridge length
    bridge_limit = material_limits.get("max_bridge_length_mm")
    if bridge_limit is not None:
        actual_bridge = bridging_data.get("max_bridge_length_mm", 0)
        if bridging_data.get("sticks_out_mm"):
            # A shelf held along one side is in that maximum and is no
            # bridge (the overhang check is where it is judged); the limit
            # is read against the spans that cross air between two holds.
            actual_bridge = bridging_data.get("max_free_air_span_mm", 0)
        checks.append(
            _check_bridge_length(actual_bridge, bridge_limit, material_name=material_name)
        )

    # Bed adhesion: the share of the footprint the report's own grade read
    # (a tube standing on its rim holds the disc inside it), so this check
    # and the report's adhesion risk describe the same contact.
    from kiln.printability import graded_contact

    contact_pct = graded_contact(report.bed_adhesion) if report.bed_adhesion is not None else 100.0
    checks.append(_check_bed_adhesion(contact_pct))

    # 4. Aggregate results.
    failed_checks = [c for c in checks if not c.passed]
    critical_count = sum(1 for c in failed_checks if c.severity == "critical")
    warning_count = sum(1 for c in failed_checks if c.severity == "warning")
    # A check that was not made is not a pass: the design passes only when
    # nothing critical was found and nothing went unchecked.
    overall_pass = critical_count == 0 and not any(c.actual_value == "not checked" for c in failed_checks)

    checks_summary = _build_summary(checks, failed_checks, material_name)
    summary = " ".join([checks_summary, *limits_notes]) if limits_notes else checks_summary

    return DesignValidationReport(
        file_path=file_path,
        requirements_text=requirements_text,
        material=resolved_material_id,
        overall_pass=overall_pass,
        checks=checks,
        critical_count=critical_count,
        warning_count=warning_count,
        summary=summary,
        material_basic=material_basic_of(brief),
        checks_summary=checks_summary,
    )


def validation_to_feedback(
    report: DesignValidationReport,
    original_prompt: str,
) -> list[Any]:
    """Convert validation failures into generation feedback for iterative improvement.

    Maps each failed check to a
    :class:`~kiln.generation_feedback.PrintFeedback` item with specific
    constraints that can be appended to the generation prompt.

    :param report: A :class:`DesignValidationReport` from :func:`validate_design`.
    :param original_prompt: The original generation prompt.
    :returns: List of :class:`~kiln.generation_feedback.PrintFeedback` items.
    """
    from kiln.generation_feedback import FeedbackType, PrintFeedback

    feedback_items: list[PrintFeedback] = []
    failed = [c for c in report.checks if not c.passed]

    if not failed:
        return feedback_items

    # Group failed checks by feedback type.
    printability_issues: list[str] = []
    printability_constraints: list[str] = []
    structural_issues: list[str] = []
    structural_constraints: list[str] = []

    for check in failed:
        name = check.check_name

        if name == "wall_thickness":
            printability_issues.append(
                f"Thin walls ({check.actual_value} mm, need {check.required_value} mm)"
            )
            printability_constraints.append(
                f"minimum wall thickness {check.required_value} mm"
            )

        elif name == "overhang":
            printability_issues.append(
                f"Steep overhangs ({check.actual_value} deg, max {check.required_value} deg)"
            )
            printability_constraints.append(
                f"no overhangs greater than {check.required_value} degrees"
            )

        elif name == "bridge_length":
            printability_issues.append(
                f"Long bridges ({check.actual_value} mm, max {check.required_value} mm)"
            )
            printability_constraints.append(
                f"minimize bridges, no spans greater than {check.required_value} mm"
            )

        elif name == "stability":
            if check.severity == "info":
                continue  # not checked: nothing is known to ask a redesign for
            # Said in the answer's own words: this door words none of its own.
            structural_issues.append(str(check.fix_suggestion))
            structural_constraints.append("a wider base for its height")

        elif name == "bed_adhesion":
            structural_issues.append(
                f"Low bed contact ({check.actual_value}% area)"
            )
            structural_constraints.append(
                "flat bottom surface for bed adhesion"
            )

    if printability_issues:
        severity = "critical" if any(
            c.severity == "critical" for c in failed if c.check_name in ("wall_thickness", "overhang", "bridge_length")
        ) else "moderate"
        feedback_items.append(
            PrintFeedback(
                original_prompt=original_prompt,
                feedback_type=FeedbackType.PRINTABILITY,
                issues=printability_issues,
                constraints=printability_constraints,
                severity=severity,
            )
        )

    if structural_issues:
        severity = "critical" if any(
            c.severity == "critical" for c in failed if c.check_name in ("stability", "bed_adhesion")
        ) else "moderate"
        feedback_items.append(
            PrintFeedback(
                original_prompt=original_prompt,
                feedback_type=FeedbackType.STRUCTURAL,
                issues=structural_issues,
                constraints=structural_constraints,
                severity=severity,
            )
        )

    return feedback_items


def wall_held_to(rules: dict[str, Any], plastic_limits: Any) -> float | None:
    """The wall :func:`validate_design_for_requirements` holds a part to: it
    warns below this, and is critical below the plastic's thinnest wall.

    The stricter of the brief's own rule (*rules*, a brief's
    ``combined_rules``), the plastic's recommended wall (its own where it was
    read, the general one otherwise) and the thinnest wall it closes at all
    (a static-safe grade's own minimum where it has one), from
    *plastic_limits* (:func:`kiln.material_limits.limits_for`).  A reader
    that tells a design what wall it needs reads it here, so it never states
    a wall the check does not hold.
    """
    return _resolve_wall_thickness(rules, _wall_limits(plastic_limits))


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _wall_limits(plastic_limits: Any) -> dict[str, Any]:
    """The wall figures the wall check reads from one plastic's limits: its
    design limits, with the recommended wall (the general one where the
    plastic has none of its own)."""
    from kiln.material_limits import WALL_RECOMMENDED

    limits = plastic_limits.design_limits()
    recommended = plastic_limits.value(WALL_RECOMMENDED)
    if recommended:
        limits.setdefault("recommended_wall_thickness_mm", float(recommended))
    return limits


def _resolve_wall_thickness(
    rules: dict[str, Any],
    material_limits: dict[str, Any],
) -> float | None:
    """Resolve the wall the design should have.

    The stricter (larger) of the brief's combined rule, the material's
    recommended wall and the thinnest wall the material closes at all.
    """
    candidates = [
        v
        for v in (
            rules.get("min_wall_thickness_mm"),
            material_limits.get("recommended_wall_thickness_mm"),
            rules.get("material_recommended_wall_thickness_mm"),
            _wall_floor(rules, material_limits),
        )
        if v is not None
    ]
    if not candidates:
        return None

    return max(candidates)


def _wall_floor(rules: dict[str, Any], material_limits: dict[str, Any]) -> float | None:
    """The thinnest wall the material closes at all (a static-safe grade's
    own electrical minimum where it has one): below it the check is
    critical.  ``None`` when the material carries none."""
    candidates = [
        v
        for v in (material_limits.get("min_wall_thickness_mm"), rules.get("material_min_wall_thickness_mm"))
        if v is not None
    ]
    return max(candidates) if candidates else None


def _build_summary(
    all_checks: list[DesignValidationCheck],
    failed_checks: list[DesignValidationCheck],
    material_name: str,
) -> str:
    """Build a human-readable summary string."""
    total = len(all_checks)
    passed = total - len(failed_checks)

    if not failed_checks:
        mat_clause = f" for {material_name}" if material_name else ""
        return f"All {total} checks passed{mat_clause}. Model is ready for printing."

    critical = [c for c in failed_checks if c.severity == "critical"]
    warnings = [c for c in failed_checks if c.severity == "warning"]

    parts: list[str] = [f"{passed}/{total} checks passed."]
    not_checked = [c for c in failed_checks if c.actual_value == "not checked"]
    if not_checked:
        names = ", ".join(c.check_name for c in not_checked)
        parts.append(f"Not checked: {names}.")

    if critical:
        names = ", ".join(c.check_name for c in critical)
        parts.append(f"{len(critical)} critical issue(s): {names}.")
    if warnings:
        names = ", ".join(c.check_name for c in warnings)
        parts.append(f"{len(warnings)} warning(s): {names}.")

    return " ".join(parts)
