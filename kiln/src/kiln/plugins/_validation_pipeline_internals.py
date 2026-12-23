"""Internal helpers for ``validation_pipeline_tools``.

Constants, dataclasses, helper functions, and the eleven ``_step_*``
functions that implement the validation pipeline.  Split out from
``validation_pipeline_tools.py`` so that the public plugin file stays
focused on the MCP tool surface (the ``register`` method and its
``@mcp.tool()``-decorated inner functions).

This module has no ``plugin`` attribute, so ``plugin_loader`` imports
it but does not register anything — keeps tool discovery clean.
"""

from __future__ import annotations

import logging
import os
import re
import struct
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from kiln import plain_words as _plain_words
from kiln.cost_estimator import BUILTIN_MATERIALS, DEFAULT_MATERIAL

# The units judgement lives beside the rescale engine it steers, under a
# public name, so every door that takes a model in reads the one verdict.
from kiln.generation.validation import unit_verdict as _unit_verdict
from kiln.support_assessment import MATERIAL_ALIASES as _MATERIAL_ALIASES

_logger = logging.getLogger(__name__)

_SUPPORTED_FORMATS = {".stl", ".3mf", ".obj", ".step", ".stp", ".glb"}


# ---------------------------------------------------------------------------
# Internal dataclasses
# ---------------------------------------------------------------------------


@dataclass
class _CheckResult:
    """Result of a single validation check."""

    name: str
    passed: bool
    details: str
    severity: str = "info"  # "info", "warning", "error"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "details": self.details,
            "severity": self.severity,
        }


@dataclass
class _PipelineReport:
    """Aggregate report from the validation pipeline."""

    status: str = "pass"  # "pass", "fail", "pass_with_warnings"
    input_path: str = ""
    repaired: bool = False
    repaired_path: str | None = None
    cleanup_hint: str | None = None
    checks: list[_CheckResult] = field(default_factory=list)
    recommendations: list[str] = field(default_factory=list)
    ready_to_print: bool = True
    model_info: dict[str, Any] = field(default_factory=dict)
    # The pass/fail tally of the checks above (100 less a fixed amount per
    # failed or degraded check) — how ready this run found the file, not
    # how printable the part is.  ``score_breakdown`` itemises it.
    readiness_score: int = 100
    score_breakdown: list[str] = field(default_factory=list)
    # analyze_printability's own score and grade for the pipeline's material
    # and printer, from the printability check; ``None`` when that check
    # could not run.  Kept in the process: :meth:`to_dict` carries the
    # verdict below, never the rating (kiln.printability.RATING_KEYS).
    printability_score: int | None = None
    printability_grade: str | None = None
    # The printability check's verdict (kiln.printability.verdict) and its
    # sentence: what the printability step passes or fails on, and what a
    # person is told.  ``None`` when that check could not run.
    printability_verdict: str | None = None
    printability_verdict_text: str | None = None

    summary: str = ""
    validated_path: str = ""
    next_action: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "status": self.status,
            "input_path": self.input_path,
            "repaired": self.repaired,
            "repaired_path": self.repaired_path,
            "checks": [c.to_dict() for c in self.checks],
            "recommendations": self.recommendations,
            "ready_to_print": self.ready_to_print,
            "model_info": self.model_info,
            "printability_verdict": self.printability_verdict,
            "printability_verdict_text": self.printability_verdict_text,
            "readiness_score": self.readiness_score,
            "score_breakdown": self.score_breakdown,
            "summary": self.summary,
            "validated_path": self.validated_path,
            "next_action": self.next_action,
        }
        if self.cleanup_hint is not None:
            d["cleanup_hint"] = self.cleanup_hint
        return d


# ---------------------------------------------------------------------------
# Inline STL analysis fallback (no external deps)
# ---------------------------------------------------------------------------

_STL_HEADER_SIZE = 80
_STL_TRIANGLE_SIZE = 50

# ---------------------------------------------------------------------------
# Scoring constants
# ---------------------------------------------------------------------------

# The bar for a part the printability check names no single cause for
# (verdict ``check``); a part that prints, as it is or with supports, passes
# whatever it scores (kiln.printability.passes).
_MIN_PASS_SCORE = 60
_SCORE_PENALTY_ERROR = 25  # deduction for error-severity check failure
_SCORE_PENALTY_WARNING = 10  # deduction for warning-severity check failure
_SCORE_PENALTY_SKIP = 5  # deduction for skipped check (passed=True, severity="warning")
_SCORE_PENALTY_REPAIR = 15  # deduction when mesh required repair

# ---------------------------------------------------------------------------
# Material / cost estimation constants
# ---------------------------------------------------------------------------

# PLA's density and price, read from the one material table, never restated.
_PLA_DENSITY_G_PER_CM3 = BUILTIN_MATERIALS[DEFAULT_MATERIAL].density_g_per_cm3
_DEFAULT_INFILL_FACTOR = 0.3  # approximate infill ratio for volume estimation
_MATERIAL_COST_PER_GRAM = BUILTIN_MATERIALS[DEFAULT_MATERIAL].cost_per_kg_usd / 1000.0
_ABS_WARP_THRESHOLD_MM = 100.0  # bed footprint threshold for ABS/ASA warping warning


_REPR_PATTERN = re.compile(r"\b\w+Analysis\(|\bdict\(")


def _sanitize_summary_detail(detail: str) -> str:
    """Return a clean, human-readable version of a check detail string.

    Strips Python repr garbage (``SomethingAnalysis(``, ``dict(``), truncates
    to the first sentence if the result is over 80 chars, and hard-caps at
    80 chars with an ellipsis so the overall summary stays under 200 chars.
    """
    # Drop anything that looks like a Python repr constructor
    if _REPR_PATTERN.search(detail):
        # Keep only the part before the first repr token
        detail = _REPR_PATTERN.split(detail)[0].rstrip(" ,(")

    detail = detail.strip()

    if len(detail) <= 80:
        return detail

    # Try to truncate at the first sentence boundary: a stop followed by a
    # space or the end.  Any "." would cut "0.5mm" to "0." and the summary
    # would say a part measures nothing.
    end = re.search(r"[.!?](?=\s|$)", detail)
    if end and 0 < end.start() <= 80:
        return detail[: end.start() + 1]

    return detail[:80] + "..."


def _inline_stl_analysis(file_path: str) -> dict[str, Any]:
    """Extract triangle count, bounding box, and dimensions from an STL.

    Delegates to the canonical STL parser in
    :mod:`kiln.generation.validation` when available; falls back to a
    minimal inline binary parser otherwise.
    """
    path = Path(file_path)
    if not path.is_file():
        return {"error": f"File not found: {file_path}"}

    try:
        from kiln.generation.validation import (
            _compute_bounding_box,
            _parse_stl,
        )

        errors: list[str] = []
        triangles, vertices = _parse_stl(path, errors)
        if errors:
            return {"error": "; ".join(errors)}

        result: dict[str, Any] = {"triangle_count": len(triangles)}

        bbox = _compute_bounding_box(vertices)
        if bbox:
            dims = bbox.pop("dimensions_mm")
            result["bounding_box"] = bbox
            result["dimensions_mm"] = dims
            result["largest_dimension_mm"] = max(
                max(v[axis] for v in vertices) - min(v[axis] for v in vertices)
                for axis in range(3)
            )
            vol = dims["x"] * dims["y"] * dims["z"]
            result["bounding_box_volume_cm3"] = round(vol / 1000.0, 2)

        return result
    except (ImportError, ModuleNotFoundError):
        return _inline_stl_binary_fallback(path)


def _inline_stl_binary_fallback(path: Path) -> dict[str, Any]:
    """Minimal binary STL parser — no external dependencies."""
    import struct as _struct

    data = path.read_bytes()

    # ASCII STL detection — only return triangle count (no bounding box)
    if data[:5] == b"solid" and b"facet" in data[:1000]:
        count = data.count(b"endfacet")
        if count > 0:
            return {"triangle_count": count}
        return {"error": "Kiln couldn't read ASCII STL"}

    # Binary STL: 80-byte header + 4-byte count + 50 bytes per triangle
    if len(data) < 84:
        return {"error": f"File too small for binary STL: {len(data)} bytes"}

    tri_count = _struct.unpack_from("<I", data, 80)[0]
    expected_size = 84 + tri_count * 50
    if len(data) < expected_size:
        return {"error": f"Truncated STL: expected {expected_size} bytes, got {len(data)}"}

    result: dict[str, Any] = {"triangle_count": tri_count}

    if tri_count > 0:
        x_min = y_min = z_min = float("inf")
        x_max = y_max = z_max = float("-inf")

        for i in range(tri_count):
            offset = 84 + i * 50 + 12  # skip normal vector
            for _ in range(3):
                x, y, z = _struct.unpack_from("<fff", data, offset)
                x_min, x_max = min(x_min, x), max(x_max, x)
                y_min, y_max = min(y_min, y), max(y_max, y)
                z_min, z_max = min(z_min, z), max(z_max, z)
                offset += 12

        dims = {
            "x": round(x_max - x_min, 2),
            "y": round(y_max - y_min, 2),
            "z": round(z_max - z_min, 2),
        }
        result["bounding_box"] = {
            "x_min": round(x_min, 2), "x_max": round(x_max, 2),
            "y_min": round(y_min, 2), "y_max": round(y_max, 2),
            "z_min": round(z_min, 2), "z_max": round(z_max, 2),
        }
        result["dimensions_mm"] = dims
        result["largest_dimension_mm"] = max(x_max - x_min, y_max - y_min, z_max - z_min)
        vol = dims["x"] * dims["y"] * dims["z"]
        result["bounding_box_volume_cm3"] = round(vol / 1000.0, 2)

    return result


# ---------------------------------------------------------------------------
# Build volume lookup
# ---------------------------------------------------------------------------


class _BuildVolume(NamedTuple):
    """A resolved build volume and where its numbers came from."""

    dims: tuple[float, float, float]
    #: Ready-to-append parenthetical, or ``""`` when the number is Kiln's.
    provenance: str


def _resolve_build_volume(printer_id: str) -> _BuildVolume | None:
    """The bed :func:`kiln.printers.bed_fit.printer_bed` gives every fit
    door, with a note saying whose it is when it is not the catalog's.

    A printer Kiln does not know is not checked against a generic bed;
    with no bed this returns ``None`` and the step says the part was not
    checked and how the bed is found.  The caller attributes both passing
    and refusing verdicts to the bed's source.
    """
    try:
        from kiln import safety_profiles as sp
        from kiln.printers.bed_fit import BED_FROM_CATALOG, printer_bed

        bed = printer_bed(printer_id)
    except Exception:
        _logger.debug("Could not resolve the bed for %s", printer_id, exc_info=True)
        return None
    if bed is None:
        return None
    if bed.source == BED_FROM_CATALOG:
        return _BuildVolume(bed.volume, "")
    if bed.source == sp.BED_FROM_OWNER:
        return _BuildVolume(bed.volume, " (owner-set limit, not Kiln-verified)")
    return _BuildVolume(bed.volume, f" ({bed.said}, not Kiln-verified)")


def _get_build_volume_for_printer(printer_id: str) -> tuple[float, float, float] | None:
    """Resolve build volume from printer_id via intelligence, then profiles.

    Dimensions only, for callers that do not report a verdict about
    them.  One resolution path, so this can never disagree with
    :func:`_resolve_build_volume` about which source wins.
    """
    resolved = _resolve_build_volume(printer_id)
    return resolved.dims if resolved is not None else None


# ---------------------------------------------------------------------------
# Printability score computation
# ---------------------------------------------------------------------------


def ready_phrase(report: dict[str, Any]) -> str:
    """How a validation result that passes opens: ``Print-ready``, and with
    the supports it needs when it needs them.  A result whose printability
    verdict asks for a check opens with that verdict's own sentence, never
    with ``Print-ready``.

    No number: the scores stay on the result for comparing versions of a
    part, and what a person is told is the printability verdict.  What the
    verdict says after its first sentence (how a part standing on one small
    spot must be held down, :func:`kiln.printability.footing`) is part of
    being ready, so it rides along.
    """
    key = report.get("printability_verdict")
    said = str(report.get("printability_verdict_text") or "")
    head, _, tail = said.partition(". ")
    if key == "check":
        return said.rstrip(".") or "Check before printing"
    if key == "prints_with_supports":
        why = head[head.find("(") : head.rfind(")") + 1] if "(" in head else ""
        phrase = f"Print-ready with supports {why}".rstrip()
    else:
        phrase = "Print-ready"
    if key in ("ready", "prints_with_supports") and tail:
        phrase += ". " + tail.rstrip(".")
    return phrase


def _compute_readiness_score(
    checks: list[_CheckResult],
    *,
    repaired: bool,
) -> tuple[int, list[str]]:
    """Compute the 0-100 readiness tally from the pipeline check results.

    Not a printability score: it counts how the checks went, and a part
    whose checks all pass scores 100 here whatever
    :func:`kiln.printability.analyze_printability` makes of it.

    Failed checks, skipped or degraded checks, and a needed mesh repair
    each lower the tally; the result is clamped to [0, 100].

    :returns: (score, breakdown) where breakdown is a list of human-readable
        deduction strings.
    """
    score = 100
    breakdown: list[str] = []

    for c in checks:
        if not c.passed and c.severity == "error":
            score -= _SCORE_PENALTY_ERROR
            breakdown.append(f"-{_SCORE_PENALTY_ERROR}: failed check '{c.name}' (error)")
        elif not c.passed and c.severity == "warning":
            score -= _SCORE_PENALTY_WARNING
            breakdown.append(f"-{_SCORE_PENALTY_WARNING}: failed check '{c.name}' (warning)")
        elif c.passed and c.severity == "warning":
            score -= _SCORE_PENALTY_SKIP
            breakdown.append(f"-{_SCORE_PENALTY_SKIP}: warning on check '{c.name}'")

    if repaired:
        score -= _SCORE_PENALTY_REPAIR
        breakdown.append(f"-{_SCORE_PENALTY_REPAIR}: mesh required repair")

    score = max(0, min(100, score))
    return score, breakdown


# The recovery gate in kiln-pro imports the tally by its old name.
_compute_printability_score = _compute_readiness_score


# ---------------------------------------------------------------------------
# Material-specific checks
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Auto-scale constants and helpers
# ---------------------------------------------------------------------------

_SIMPLIFY_THRESHOLD = 100_000  # triangle count above which simplification is recommended


def _inline_stl_scale(stl_path: str, scale_factor: float) -> str:
    """Scale a binary STL by multiplying all vertex coordinates by *scale_factor*.

    Reads the binary STL, multiplies each vertex coordinate, and writes a new
    temp file.  Returns the path to the scaled file.

    Only handles binary STL format — ASCII STL is not supported for scaling.
    """
    src = Path(stl_path)
    with open(src, "rb") as fh:
        header = fh.read(_STL_HEADER_SIZE)
        if header[:5] == b"solid" and b"\n" in header:
            raise ValueError("ASCII STL not supported for inline scaling")
        count_bytes = fh.read(4)
        tri_count = struct.unpack("<I", count_bytes)[0]

        triangles_data = bytearray()
        for _ in range(tri_count):
            chunk = fh.read(_STL_TRIANGLE_SIZE)
            if len(chunk) < _STL_TRIANGLE_SIZE:
                break
            # Normal: 3 floats (unchanged), Vertices: 9 floats (scaled), attr: 2 bytes
            normal = chunk[:12]
            verts = struct.unpack_from("<9f", chunk, 12)
            attr = chunk[48:50]

            scaled_verts = struct.pack(
                "<9f", *(v * scale_factor for v in verts)
            )
            triangles_data += normal + scaled_verts + attr

    fd, out_path = tempfile.mkstemp(suffix=".stl", prefix="kiln_autoscale_")
    os.close(fd)
    with open(out_path, "wb") as fh:
        fh.write(header)
        fh.write(count_bytes)
        fh.write(bytes(triangles_data))

    return out_path


def _scaled_copy_path(stl_path: str) -> str:
    """A fresh temp path for a rescaled copy — same convention as the
    inline scaler, so both writers keep the never-mutate-the-original
    contract with one spelling of the output location."""
    fd, out_path = tempfile.mkstemp(suffix=Path(stl_path).suffix or ".stl", prefix="kiln_autoscale_")
    os.close(fd)
    return out_path


def _box_largest(box: Any) -> float:
    """The longest side of an exact ``{x_min, x_max, ...}`` box, or 0.0."""
    if not isinstance(box, dict):
        return 0.0
    try:
        return max(
            float(box["x_max"]) - float(box["x_min"]),
            float(box["y_max"]) - float(box["y_min"]),
            float(box["z_max"]) - float(box["z_min"]),
        )
    except (KeyError, TypeError, ValueError):
        return 0.0


def _max_dim_mm(model_info: dict[str, Any]) -> float:
    """Largest bounding-box dimension in mm, or 0.0 when it is not known.

    The measured ``largest_dimension_mm`` comes first: ``dimensions_mm`` is
    rounded for display, and the units judgement needs the unrounded size.

    ``or`` rather than ``dict.get``'s default throughout: a present-but-zero
    ``x`` falls through to ``width_mm``.
    """
    measured = model_info.get("largest_dimension_mm")
    if isinstance(measured, (int, float)) and measured > 0:
        return float(measured)
    dims = model_info.get("dimensions_mm") or model_info.get("bounding_box") or {}
    if not isinstance(dims, dict):
        return 0.0
    try:
        return max(
            float(dims.get("x") or dims.get("width_mm") or 0),
            float(dims.get("y") or dims.get("depth_mm") or 0),
            float(dims.get("z") or dims.get("height_mm") or 0),
        )
    except (TypeError, ValueError):
        return 0.0


def _auto_scale_if_needed(
    stl_path: str,
    model_info: dict[str, Any],
) -> tuple[str | None, float]:
    """Apply a unit correction to *stl_path* when exactly one explains its size.

    Thin wrapper over :func:`_unit_verdict` — the judgement is there, the
    file writing is here.

    :returns: (scaled_path, scale_factor), or (None, 0.0) when nothing was
        scaled, which includes both "already fine" and "we will not guess".
    """
    verdict = _unit_verdict(_max_dim_mm(model_info))
    if not verdict.corrected:
        return None, 0.0
    return _apply_scale(stl_path, verdict.factor)


def _apply_scale(stl_path: str, scale_factor: float) -> tuple[str | None, float]:
    """Write a rescaled copy of *stl_path* via the shared rescale engine.  A
    unit correction is not a size someone chose, so the note of where the
    model came from follows the copy unchanged (:mod:`kiln.arrival`)."""
    from kiln.arrival import hold

    held = hold(stl_path)
    scaled_path, factor = _scaled_by_engine(stl_path, scale_factor)
    if scaled_path is not None:
        held.follow(scaled_path)
    return scaled_path, factor


def _scaled_by_engine(stl_path: str, scale_factor: float) -> tuple[str | None, float]:
    """The rescaled copy of *stl_path* and the factor applied, or ``(None, 0.0)``."""
    # ``rescale_stl`` is the engine the ``rescale_model`` tool wraps.  The
    # engine handles ASCII and binary STL; an explicit ``output_path`` keeps
    # the write-a-copy contract — the caller's original is never mutated.
    try:
        from kiln.generation.validation import rescale_stl

        out = _scaled_copy_path(stl_path)
        result = rescale_stl(stl_path, scale_factor=scale_factor, output_path=out)
        scaled_path = result.get("path", "")
        if scaled_path and Path(scaled_path).exists():
            return scaled_path, scale_factor
    except Exception:
        _logger.debug("rescale_stl failed, using inline STL scaler", exc_info=True)

    try:
        return _inline_stl_scale(stl_path, scale_factor), scale_factor
    except Exception:
        _logger.debug("Inline STL scaling failed", exc_info=True)
        return None, 0.0


# ---------------------------------------------------------------------------
# Material-specific checks
# ---------------------------------------------------------------------------


def _run_material_check(
    material: str,
    model_info: dict[str, Any],
) -> _CheckResult | None:
    """Return a material-specific _CheckResult (always a warning) or None if
    no concern applies.

    Checks are bounding-box heuristics — no mesh traversal required.

    :param material: Normalized lowercase material name.
    :param model_info: ``report.model_info`` dict, may contain
        ``dimensions_mm`` with keys x/y/z or width_mm/depth_mm/height_mm.
    """
    mat = material.lower().strip()
    mat = _MATERIAL_ALIASES.get(mat, mat)

    dims = model_info.get("dimensions_mm") or model_info.get("bounding_box", {})
    x = float(dims.get("x", dims.get("width_mm", 0)) or 0)
    y = float(dims.get("y", dims.get("depth_mm", 0)) or 0)
    z = float(dims.get("z", dims.get("height_mm", 0)) or 0)
    min_dim = min(d for d in (x, y, z) if d > 0) if any(d > 0 for d in (x, y, z)) else 0.0

    if mat == "pla":
        # PLA droops on steep overhangs; use z-height as a proxy for overhang
        # depth — tall, narrow models are risky
        if z > 0 and (x > 0 or y > 0):
            aspect = z / max(x, y, 1.0)
            if aspect > 2.0:
                return _CheckResult(
                    name="material_check",
                    passed=False,
                    details=(
                        f"PLA warning: tall model (aspect ratio {aspect:.1f}) may have "
                        "steep overhangs >60° — consider supports or reorientation"
                    ),
                    severity="warning",
                )
        return _CheckResult(
            name="material_check",
            passed=True,
            details="PLA: no high-risk overhang geometry detected from bounding box",
        )

    if mat == "petg":
        if min_dim > 0 and min_dim < 1.0:
            return _CheckResult(
                name="material_check",
                passed=False,
                details=(
                    f"PETG warning: thin feature detected ({min_dim:.2f} mm minimum "
                    "dimension) — PETG strings on thin features <1 mm"
                ),
                severity="warning",
            )
        return _CheckResult(
            name="material_check",
            passed=True,
            details="PETG: no thin features <1 mm detected from bounding box",
        )

    if mat == "abs":
        bed_footprint = max(x, y)  # warping is a bed-adhesion problem — height is irrelevant
        if bed_footprint > _ABS_WARP_THRESHOLD_MM:
            return _CheckResult(
                name="material_check",
                passed=False,
                details=(
                    f"ABS/ASA warning: large bed footprint detected "
                    f"({bed_footprint:.0f} mm longest bed axis) — high warping risk; "
                    "use enclosure + brim"
                ),
                severity="warning",
            )
        return _CheckResult(
            name="material_check",
            passed=True,
            details=f"ABS/ASA: bed footprint within low-warp range (<{_ABS_WARP_THRESHOLD_MM:.0f} mm)",
        )

    if mat == "tpu":
        if min_dim > 0 and min_dim < 2.0:
            return _CheckResult(
                name="material_check",
                passed=False,
                details=(
                    f"TPU warning: fine detail detected ({min_dim:.2f} mm minimum "
                    "dimension) — TPU flexes and smears features <2 mm"
                ),
                severity="warning",
            )
        return _CheckResult(
            name="material_check",
            passed=True,
            details="TPU: no fine details <2 mm detected from bounding box",
        )

    # Unknown material — skip silently
    return None


# ---------------------------------------------------------------------------
# Pipeline step helpers (extracted from validate_and_prepare)
# ---------------------------------------------------------------------------


def _step_format_check(report: _PipelineReport, input_path: str) -> str | None:
    """Step 1: format check. Returns file extension, or None on early-exit."""
    path = Path(input_path)
    if not path.exists():
        report.checks.append(_CheckResult(
            name="format",
            passed=False,
            details=f"File not found: {input_path}",
            severity="error",
        ))
        report.status = "fail"
        report.ready_to_print = False
        report.validated_path = input_path
        report.summary = f"Not ready. 1 issue: File not found: {input_path}"
        report.readiness_score = 0
        report.next_action = None
        return None

    ext = path.suffix.lower()
    if ext not in _SUPPORTED_FORMATS:
        report.checks.append(_CheckResult(
            name="format",
            passed=False,
            details=f"Unsupported format: {ext}. Supported: {', '.join(sorted(_SUPPORTED_FORMATS))}",
            severity="error",
        ))
        report.status = "fail"
        report.ready_to_print = False
        report.validated_path = input_path
        report.summary = f"Not ready. 1 issue: Unsupported format: {ext}"
        report.readiness_score = 0
        report.next_action = None
        return None

    file_size = path.stat().st_size
    report.checks.append(_CheckResult(
        name="format",
        passed=True,
        details=f"{ext.upper().lstrip('.')} file, {file_size:,} bytes",
    ))
    return ext


def _step_mesh_analysis(
    report: _PipelineReport, input_path: str, ext: str,
) -> dict[str, Any]:
    """Step 2: mesh analysis. Returns mesh_info dict."""
    mesh_info: dict[str, Any] = {}
    try:
        from kiln.generation.validation import analyze_mesh

        analysis = analyze_mesh(input_path)
        mesh_info = analysis.to_dict()
        tri_count = mesh_info.get("triangle_count", 0)
        dims = mesh_info.get("dimensions_mm") or {}
        vol_mm3 = mesh_info.get("volume_mm3", 0)
        vol_cm3 = round(vol_mm3 / 1000.0, 2) if vol_mm3 else 0

        report.model_info["triangles"] = tri_count
        if dims:
            report.model_info["bounding_box"] = dims
            report.model_info["dimensions_mm"] = dims
        largest = _box_largest(mesh_info.get("bounding_box"))
        if largest > 0:
            report.model_info["largest_dimension_mm"] = largest
        if vol_cm3:
            report.model_info["bounding_box_volume_cm3"] = vol_cm3

        details = f"{tri_count:,} triangles"
        if vol_cm3:
            details += f", {vol_cm3:.1f} cm\u00b3"
        if dims:
            w = dims.get("width_mm", 0)
            d = dims.get("depth_mm", 0)
            h = dims.get("height_mm", 0)
            if w and d and h:
                details += f", {w:.1f} x {d:.1f} x {h:.1f} mm"

        problem = mesh_info.get("unprintable_geometry")
        report.checks.append(_CheckResult(
            name="mesh_geometry",
            passed=problem is None,
            details=problem or details,
            severity="error" if problem else "info",
        ))
    except ImportError:
        _logger.debug("kiln.generation.validation not available, using inline STL parser")
        if ext == ".stl":
            fallback = _inline_stl_analysis(input_path)
            if "error" not in fallback:
                tri_count = fallback.get("triangle_count", 0)
                report.model_info["triangles"] = tri_count
                if "bounding_box" in fallback:
                    report.model_info["bounding_box"] = fallback["bounding_box"]
                if "dimensions_mm" in fallback:
                    report.model_info["dimensions_mm"] = fallback["dimensions_mm"]
                if "largest_dimension_mm" in fallback:
                    report.model_info["largest_dimension_mm"] = fallback["largest_dimension_mm"]
                if "bounding_box_volume_cm3" in fallback:
                    report.model_info["bounding_box_volume_cm3"] = fallback["bounding_box_volume_cm3"]

                details = f"{tri_count:,} triangles (inline parser)"
                d_mm = fallback.get("dimensions_mm")
                if d_mm:
                    details += f", {d_mm['x']:.1f} x {d_mm['y']:.1f} x {d_mm['z']:.1f} mm"
                readable = tri_count > 0
                report.checks.append(_CheckResult(
                    name="mesh_geometry",
                    passed=readable,
                    details=details if readable else "Kiln could not read any geometry from this file.",
                    severity="info" if readable else "error",
                ))
            else:
                report.checks.append(_CheckResult(
                    name="mesh_geometry",
                    passed=False,
                    details=f"Inline parse failed: {fallback['error']}",
                    severity="error",
                ))
        else:
            report.checks.append(_CheckResult(
                name="mesh_geometry",
                passed=False,
                details=(
                    "Kiln could not check this file's geometry: the mesh "
                    "analysis is unavailable in this install."
                ),
                severity="error",
            ))
    except Exception as exc:
        _logger.debug("Mesh analysis failed: %s", exc, exc_info=True)
        report.checks.append(_CheckResult(
            name="mesh_geometry",
            passed=False,
            details=f"Kiln could not check this file's geometry: {_plain_words.said(exc)}",
            severity="error",
        ))
    return mesh_info


def _step_auto_scale(
    report: _PipelineReport, input_path: str, ext: str,
) -> tuple[str, bool]:
    """Step 2b: auto-scale. Returns (possibly-updated input_path, auto_scaled flag)."""
    _auto_scaled = False

    verdict = _unit_verdict(_max_dim_mm(report.model_info))

    # A size that no unit explains is reported for EVERY format; the
    # correction below is binary-STL only.  Each of these says the file is
    # not a size any printer makes, so the check is an error and the part
    # is not ready.
    if verdict.status in ("ambiguous", "oversize", "unexplained"):
        report.checks.append(_CheckResult(
            name="unit_check",
            passed=False,
            details=verdict.describe(),
            severity="error",
        ))
        report.recommendations.insert(0, verdict.describe())
        return input_path, False

    if verdict.status == "small":
        # Passing, info-level: the model is fine and untouched.  Every answer
        # about units comes from this one judgement.
        report.checks.append(_CheckResult(
            name="unit_check",
            passed=True,
            details=verdict.describe(),
            severity="info",
        ))
        return input_path, False

    if ext == ".stl" and verdict.corrected:
        scaled_path, scale_factor = _apply_scale(input_path, verdict.factor)
        if scaled_path is not None and scale_factor > 0:
            _auto_scaled = True
            report.checks.append(_CheckResult(
                name="auto_scale",
                passed=True,
                details=verdict.describe(),
            ))

            report.repaired = True
            report.repaired_path = scaled_path
            report.cleanup_hint = (
                f"Delete auto-scaled temp file when done: {scaled_path}"
            )

            # Re-run mesh geometry on the scaled model to update dimensions
            try:
                from kiln.generation.validation import analyze_mesh as _re_analyze

                re_analysis = _re_analyze(scaled_path)
                new_info = re_analysis.to_dict()
                new_dims = new_info.get("dimensions_mm") or {}
                if new_dims:
                    report.model_info["dimensions_mm"] = new_dims
                    report.model_info["bounding_box"] = new_dims
                new_largest = _box_largest(new_info.get("bounding_box"))
                if new_largest > 0:
                    report.model_info["largest_dimension_mm"] = new_largest
                new_vol = new_info.get("volume_mm3", 0)
                if new_vol:
                    report.model_info["bounding_box_volume_cm3"] = round(new_vol / 1000.0, 2)
            except Exception:
                # Fallback: compute new dims from scale factor
                for key in ("dimensions_mm", "bounding_box"):
                    d = report.model_info.get(key)
                    if d and isinstance(d, dict):
                        scaled_d = {}
                        for k, v in d.items():
                            try:
                                scaled_d[k] = round(float(v) * scale_factor, 2)
                            except (TypeError, ValueError):
                                scaled_d[k] = v
                        report.model_info[key] = scaled_d
                old_vol = report.model_info.get("bounding_box_volume_cm3", 0)
                if old_vol:
                    report.model_info["bounding_box_volume_cm3"] = round(
                        old_vol * (scale_factor ** 3), 2
                    )
                old_largest = report.model_info.get("largest_dimension_mm")
                if isinstance(old_largest, (int, float)) and old_largest > 0:
                    report.model_info["largest_dimension_mm"] = old_largest * scale_factor

            # Update working path for downstream steps
            input_path = scaled_path

    if verdict.corrected and not _auto_scaled:
        # The diagnosis held but no correction was written — a container the
        # inline scaler cannot rewrite (3MF, OBJ), or the write itself
        # failed.  The size is still unprintable, so silence here would be
        # the file format deciding whether the user finds out; instead the
        # same diagnosis goes out as an instruction.
        report.checks.append(_CheckResult(
            name="unit_check",
            passed=False,
            details=verdict.describe_unapplied(),
            severity="error",
        ))
        report.recommendations.insert(0, verdict.describe_unapplied())

    return input_path, _auto_scaled


def _step_watertight_check(
    report: _PipelineReport, input_path: str,
) -> bool | None:
    """Step 3: watertight check. Returns is_manifold."""
    is_manifold: bool | None = None
    try:
        from kiln.generation.validation import validate_mesh

        validation = validate_mesh(input_path)
        is_manifold = validation.is_manifold
        if is_manifold:
            # Pieces that only sit on each other are each closed; the note
            # says so instead of leaving it to look like a defect.
            report.checks.append(_CheckResult(
                name="watertight",
                passed=True,
                details=" ".join(["Every piece is closed (watertight).", *validation.notes]),
            ))
        else:
            from kiln.mesh_closure import closure_sentence

            issues = "; ".join(validation.errors) or closure_sentence(validation.closure) or "The surface is not closed."
            report.checks.append(_CheckResult(
                name="watertight",
                passed=False,
                details=issues,
                severity="warning",
            ))
    except ImportError:
        report.checks.append(_CheckResult(
            name="watertight",
            passed=True,
            details="Skipped — validation module unavailable",
            severity="warning",
        ))
    except Exception as exc:
        _logger.debug("Watertight check failed: %s", exc, exc_info=True)
        report.checks.append(_CheckResult(
            name="watertight",
            passed=True,
            details=f"Skipped — check error: {_plain_words.said(exc)}",
            severity="warning",
        ))
    return is_manifold


def _step_repair(
    report: _PipelineReport,
    input_path: str,
    path: Path,
    is_manifold: bool | None,
) -> str:
    """Step 4: auto-repair. Returns working_path."""
    if is_manifold is False:
        try:
            import shutil

            from kiln.generation.validation import repair_stl

            repair_dir = Path(tempfile.mkdtemp(prefix="kiln_repairs_"))
            suffix = path.suffix or ".stl"
            fd, repair_tmp_path = tempfile.mkstemp(
                suffix=suffix, prefix="kiln_vp_repair_", dir=str(repair_dir)
            )
            os.close(fd)
            shutil.copy2(input_path, repair_tmp_path)

            repair_stl(repair_tmp_path)

            # Re-check manifold status
            from kiln.generation.validation import validate_mesh as _re_validate

            post_repair = _re_validate(repair_tmp_path)
            if post_repair.is_manifold:
                report.repaired = True
                report.repaired_path = repair_tmp_path
                report.model_info["repair_dir"] = str(repair_dir)
                report.cleanup_hint = (
                    f"Delete repaired temp file when done: {repair_tmp_path}"
                )
                report.checks.append(_CheckResult(
                    name="repair",
                    passed=True,
                    details="Mesh repaired — now watertight",
                ))
            else:
                # Repair dir still exists — track for caller cleanup
                report.model_info["repair_dir"] = str(repair_dir)
                report.checks.append(_CheckResult(
                    name="repair",
                    passed=False,
                    details="Repair attempted but mesh remains non-manifold",
                    severity="warning",
                ))
                from kiln.mesh_closure import closure_sentence

                report.recommendations.append(
                    closure_sentence(post_repair.closure)
                    or "The surface is still not closed after repair."
                )
        except ImportError:
            report.checks.append(_CheckResult(
                name="repair",
                passed=True,
                details="Skipped — repair module unavailable",
                severity="warning",
            ))
        except Exception as exc:
            _logger.debug("Repair failed: %s", exc, exc_info=True)
            report.checks.append(_CheckResult(
                name="repair",
                passed=False,
                details=f"Repair failed: {_plain_words.said(exc)}",
                severity="warning",
            ))
            report.recommendations.append(
                "Auto-repair failed. Try repair_mesh with close_holes=True, or fix manually."
            )

    # Use repaired path for remaining analysis if available
    return report.repaired_path or input_path


def _step_printability(
    report: _PipelineReport,
    working_path: str,
    *,
    material: str = "pla",
    printer_id: str | None = None,
) -> None:
    """Step 5: printability analysis, for the pipeline's material and printer."""
    try:
        from kiln.printability import analyze_printability, check_reasons, passes, support_verdict, verdict_of

        pa_report = analyze_printability(
            working_path, material=material, printer_id=printer_id,
        )
        # The one support verdict, kept for the support step below so the
        # two checks cannot answer differently about the same part.
        report.model_info["support_verdict"] = support_verdict(pa_report)
        score = pa_report.score
        grade = pa_report.grade
        report.printability_score = score
        report.printability_grade = grade

        # The verdict decides and is what the check says (kiln.printability
        # .passes): a part that prints with supports passes whatever it
        # scores, and one that won't print as it is stops the pipeline.
        key, said = verdict_of(pa_report)
        report.printability_verdict, report.printability_verdict_text = key, said
        if key == "check":
            # Why, as facts (kiln.printability.CHECK_REASONS), for a door that
            # carries the check somewhere it cannot carry the sentence.
            report.model_info["check_reasons"] = check_reasons(pa_report)
        passed = passes(key, score, bar=_MIN_PASS_SCORE)
        details = said.rstrip(".")
        # A verdict that does not let the part print is this check's failure:
        # the result is not ready, whichever of the two it is.
        severity = "info" if passed else "error"

        if key != "wont_print" and getattr(pa_report, "thin_walls", None):
            tw = pa_report.thin_walls
            if isinstance(tw, list):
                count = len(tw)
            elif isinstance(tw, (int, float)):
                count = int(tw)
            elif hasattr(tw, "thin_wall_count"):
                count = tw.thin_wall_count
            else:
                count = 0
            if count > 0:
                # The count is of measurement points; the regions are the
                # distinct places, which is what a person looks for.
                places = len(getattr(tw, "problematic_regions", None) or []) or count
                min_w = getattr(tw, "min_wall_thickness_mm", None)
                if min_w:
                    details += f", thin walls at {places} place(s) (min {min_w:.2f}mm)"
                else:
                    details += f", thin walls at {places} place(s)"
        if hasattr(pa_report, "overhang_percentage") and pa_report.overhang_percentage:
            details += f", {pa_report.overhang_percentage:.0f}% overhang"

        report.checks.append(_CheckResult(
            name="printability",
            passed=passed,
            details=details,
            severity=severity,
        ))
        if hasattr(pa_report, "recommendations"):
            # The units question is asked once, by the unit check (step 2b),
            # when that check already asked it.
            asked = any(c.name == "unit_check" and not c.passed for c in report.checks)
            report.recommendations.extend(
                rec for rec in pa_report.recommendations
                if not (asked and rec == getattr(pa_report, "units_question", None))
            )
    except ImportError:
        report.checks.append(_CheckResult(
            name="printability",
            passed=False,
            details=(
                "Kiln could not run the printability analysis: it is "
                "unavailable in this install."
            ),
            severity="error",
        ))
    except Exception as exc:
        _logger.debug("Printability analysis failed: %s", exc, exc_info=True)
        report.checks.append(_CheckResult(
            name="printability",
            passed=False,
            details=f"Kiln could not run the printability analysis: {_plain_words.said(exc)}",
            severity="error",
        ))


def _step_structural(report: _PipelineReport) -> None:
    """Step 6: structural assessment, from the part's bounding box.

    Geometric risk factors only: how tall the part stands on its base, its
    smallest section, how shell-like it is.  How much weight a part can carry
    is a separate question (``estimate_structural_load``).
    """
    _struct_dims = report.model_info.get("dimensions_mm") or report.model_info.get("bounding_box", {})
    s_w = float(_struct_dims.get("x", _struct_dims.get("width_mm", 0)) or 0)
    s_d = float(_struct_dims.get("y", _struct_dims.get("depth_mm", 0)) or 0)
    s_h = float(_struct_dims.get("z", _struct_dims.get("height_mm", 0)) or 0)

    try:
        if s_w > 0 and s_d > 0 and s_h > 0:
            # Aspect ratio: height / min horizontal dim — tall = tippy
            min_horiz = min(s_w, s_d)
            aspect_ratio = s_h / min_horiz

            # Minimum cross-section from two smallest dims — proxy for thin-wall risk
            sorted_dims = sorted([s_w, s_d, s_h])
            min_cross_section = sorted_dims[0] * sorted_dims[1]

            # Surface-area-to-volume ratio from bbox — high = shell-like, fragile
            sa = 2.0 * (s_w * s_d + s_w * s_h + s_d * s_h)
            vol = s_w * s_d * s_h
            sa_vol_ratio = sa / vol if vol > 0 else 0.0

            is_risky = aspect_ratio >= 3.0 or min(s_w, s_d, s_h) <= 5.0
            severity = "warning" if is_risky else "info"

            report.checks.append(_CheckResult(
                name="structural",
                passed=not is_risky,
                details=(
                    f"Aspect ratio {aspect_ratio:.1f}:1"
                    f"{' (tall/narrow — consider adding a base)' if aspect_ratio >= 3.0 else ''}. "
                    f"Min cross-section {min_cross_section:.0f} mm\u00b2. "
                    f"Surface-to-volume ratio {sa_vol_ratio:.2f}/mm."
                ),
                severity=severity,
            ))
        else:
            report.checks.append(_CheckResult(
                name="structural",
                passed=True,
                details=(
                    "Skipped — dimensions not available for geometric assessment. "
                    "Use estimate_structural_load() for detailed analysis."
                ),
                severity="warning",
            ))
    except Exception as exc:
        _logger.debug("Structural assessment failed: %s", exc, exc_info=True)
        report.checks.append(_CheckResult(
            name="structural",
            passed=True,
            details=f"Skipped — assessment error: {_plain_words.said(exc)}",
            severity="warning",
        ))


#: ``model_info`` holds no support verdict when the printability step did
#: not run (or failed), which is different from a verdict of ``None``.
_NOT_DECIDED = object()


def _step_support_assessment(
    report: _PipelineReport,
    working_path: str,
    material: str,
    *,
    printer_ctx: dict[str, Any] | None = None,
    layer_height_mm: float = 0.2,
) -> None:
    """Step 5b: support feasibility assessment.  With no plastic named it
    says whether supports are needed and whether any would be sealed inside
    the part; which supports and how they come off are one plastic's."""
    ext = Path(working_path).suffix.lower()
    if ext != ".stl":
        return  # Only STL supported for now

    try:
        from kiln.support_assessment import assess_support_feasibility

        ctx = printer_ctx or {}
        decided = report.model_info.get("support_verdict", _NOT_DECIDED)
        assessment = assess_support_feasibility(
            stl_path=working_path,
            material=material,
            nozzle_diameter_mm=float(ctx.get("nozzle_diameter_mm", 0.4)),
            layer_height_mm=layer_height_mm if layer_height_mm > 0 else 0.2,
            # The printability step's verdict, when it ran; else the
            # assessment reads the same engine itself.
            needs_supports=None if decided is _NOT_DECIDED else decided is not None,
        )

        if not (material or "").strip():
            if assessment.trapped_regions:
                details, passed, severity = (
                    f"Sealed hollow inside the part: {len(assessment.trapped_regions)} "
                    f"support region(s) would print inside it. Supports inside a sealed "
                    f"hollow can't be removed; they stay inside the part."
                ), False, "warning"
            elif assessment.needs_supports:
                details, passed, severity = (
                    f"{assessment.overhang_percentage:.0f}% overhangs. Supports recommended."
                ), True, "info"
            else:
                details, passed, severity = "No supports needed.", True, "info"
            report.checks.append(_CheckResult(
                name="support_assessment", passed=passed, details=details, severity=severity,
            ))
            return

        report.model_info["support_assessment"] = assessment.to_dict()

        # Determine severity
        if assessment.trapped_regions:
            # Said, never refused.  Whether a sealed hollow that needs
            # supports should refuse the part is not decided; until it is,
            # it stays advisory, like the hard-removal warning below.
            report.checks.append(_CheckResult(
                name="support_assessment",
                passed=False,
                details=(
                    f"Sealed hollow inside the part: {len(assessment.trapped_regions)} "
                    f"support region(s) would print inside it. Supports inside a sealed "
                    f"hollow can't be removed; they stay inside the part."
                ),
                severity="warning",
            ))
        elif assessment.needs_supports and assessment.removal_difficulty == "hard":
            report.checks.append(_CheckResult(
                name="support_assessment",
                passed=False,
                details=(
                    f"{assessment.overhang_percentage:.0f}% overhangs require supports. "
                    f"{material.upper()} support removal is difficult — "
                    f"{assessment.removal_notes}"
                ),
                severity="warning",
            ))
        elif assessment.needs_supports:
            report.checks.append(_CheckResult(
                name="support_assessment",
                passed=True,
                details=(
                    f"{assessment.overhang_percentage:.0f}% overhangs. "
                    f"Supports recommended ({assessment.recommended_support_type}). "
                    f"Removal: {assessment.removal_difficulty}."
                ),
                severity="info",
            ))
        else:
            report.checks.append(_CheckResult(
                name="support_assessment",
                passed=True,
                details="No supports needed — all overhangs within material tolerance",
                severity="info",
            ))

        report.recommendations.extend(assessment.recommendations)

    except ImportError:
        report.checks.append(_CheckResult(
            name="support_assessment",
            passed=True,
            details="Skipped — support assessment module unavailable",
            severity="warning",
        ))
    except Exception as exc:
        _logger.debug("Support assessment failed: %s", exc, exc_info=True)
        report.checks.append(_CheckResult(
            name="support_assessment",
            passed=True,
            details=f"Skipped — assessment error: {_plain_words.said(exc)}",
            severity="warning",
        ))


def _step_bed_fit(
    report: _PipelineReport, printer_id: str, auto_scaled: bool,
) -> None:
    """Step 7: bed size check.

    ``auto_scaled`` is not consulted — there is no second-opinion
    scale_check for it to suppress (see the comment at the bottom) — but the
    parameter stays: these steps are consumed positionally outside this
    repo (kiln-pro's recovery validation gate), and a units question has no
    business changing the bed-fit signature.
    """
    if printer_id:
        resolved_vol = _resolve_build_volume(printer_id)
        build_vol = resolved_vol.dims if resolved_vol is not None else None
        vol_note = resolved_vol.provenance if resolved_vol is not None else ""
        if build_vol is not None:
            dims_mm = report.model_info.get("dimensions_mm") or report.model_info.get("bounding_box", {})
            mx = dims_mm.get("x", dims_mm.get("width_mm", 0))
            my = dims_mm.get("y", dims_mm.get("depth_mm", 0))
            mz = dims_mm.get("z", dims_mm.get("height_mm", 0))

            if mx > 0 and my > 0 and mz > 0:
                fits = mx <= build_vol[0] and my <= build_vol[1] and mz <= build_vol[2]
                vol_str = f"{build_vol[0]:.0f}x{build_vol[1]:.0f}x{build_vol[2]:.0f}mm"

                if fits:
                    # The passing verdict is attributed to the bed's source
                    # too.
                    report.checks.append(_CheckResult(
                        name="bed_fit",
                        passed=True,
                        details=f"Fits build volume ({vol_str}){vol_note}",
                    ))
                else:
                    report.checks.append(_CheckResult(
                        name="bed_fit",
                        passed=False,
                        details=(
                            f"Model {mx:.1f}x{my:.1f}x{mz:.1f}mm exceeds "
                            f"build volume ({vol_str}){vol_note}"
                        ),
                        severity="error",
                    ))
                    report.recommendations.append(
                        "Model exceeds printer build volume. "
                        "Use scale_mesh_to_fit to auto-shrink, or cut it into pieces that fit with split_mesh_to_fit."
                    )
            else:
                report.checks.append(_CheckResult(
                    name="bed_fit",
                    passed=True,
                    details="Skipped — model dimensions not available",
                    severity="warning",
                ))
        else:
            from kiln.printers.bed_fit import bed_unknown_sentence

            report.checks.append(_CheckResult(
                name="bed_fit",
                passed=True,
                details=bed_unknown_sentence(printer_id, what="this model"),
                severity="warning",
            ))

    # The units question is answered once, by ``_unit_verdict`` in step 2b.


def _step_material_check(report: _PipelineReport, material: str) -> None:
    """Step 8: material-specific check."""
    if material:
        mat_result = _run_material_check(material, report.model_info)
        if mat_result is not None:
            report.checks.append(mat_result)
        else:
            report.checks.append(_CheckResult(
                name="material_check",
                passed=True,
                details=f"Material '{material}' not recognized — check skipped",
                severity="warning",
            ))


def _step_estimate(report: _PipelineReport, working_path: str, material: str) -> None:
    """Step 9: print time, and the weight and cost in *material*.  A weight
    and a cost are one plastic's: with none named, the time alone is given."""
    from kiln.cost_estimator import resolve_material

    profile = resolve_material(material) if material and material.strip() else None
    if profile is None:
        _step_estimate_time_alone(report, working_path, unknown=(material or "").strip())
        return
    plastic = material.strip().upper()
    cost_per_gram = profile.cost_per_kg_usd / 1000.0
    _estimate_available = False
    try:
        from kiln.generation.validation import estimate_print_time_from_mesh as _est_fn

        est_result = _est_fn(working_path, material=material.strip())
        time_min = int(est_result.get("time_min", 0))
        filament_g = round(float(est_result.get("filament_g", 0)), 1)
        cost_usd = round(filament_g * cost_per_gram, 2)
        report.model_info["estimated_print_time_min"] = time_min
        report.model_info["estimated_filament_g"] = filament_g
        report.model_info["estimated_cost_usd"] = cost_usd
        _estimate_available = True
    except Exception as exc:  # noqa: BLE001 — an estimate is a courtesy, never a crash
        # A native .3mf, a flat STL, a reader that cannot open the file: the
        # estimator raises for each of these and must not take the whole
        # pipeline with it.  The bounding-box fallback below answers
        # instead, and says why.
        report.model_info["estimate_note"] = f"exact estimate unavailable: {_plain_words.said(exc)}"

    if not _estimate_available:
        # Fallback: rough estimate from bounding box volume
        bbox_vol_cm3 = report.model_info.get("bounding_box_volume_cm3", 0.0) or 0.0
        if bbox_vol_cm3 > 0:
            time_min = max(1, int(round(bbox_vol_cm3 * 8)))
            filament_g = round(bbox_vol_cm3 * profile.density_g_per_cm3 * _DEFAULT_INFILL_FACTOR, 1)
            cost_usd = round(filament_g * cost_per_gram, 2)
            report.model_info["estimated_print_time_min"] = time_min
            report.model_info["estimated_filament_g"] = filament_g
            report.model_info["estimated_cost_usd"] = cost_usd
            report.model_info["estimate_source"] = "bounding_box"
            est_detail = f"~{time_min} min, ~{filament_g}g {plastic}, ~${cost_usd:.2f} (rough, from bounding box)"
        else:
            time_min = 0
            filament_g = 0.0
            cost_usd = 0.0
            est_detail = "Could not estimate — bounding box dimensions unavailable"
    else:
        est_detail = f"~{time_min} min, ~{filament_g}g {plastic}, ~${cost_usd:.2f}"

    report.checks.append(_CheckResult(
        name="estimate",
        passed=True,
        details=est_detail,
        severity="info",
    ))


#: The plastic a time given with no plastic to weigh is worked out for, and said.
_TIME_ALONE_PLASTIC = "pla"


def _step_estimate_time_alone(report: _PipelineReport, working_path: str, *, unknown: str = "") -> None:
    """Step 9 with no plastic to weigh or price: the print time alone, for
    ``_TIME_ALONE_PLASTIC``, and the line says which plastic that is.
    *unknown* is a plastic that was named and Kiln has no weight or price for."""
    time_min = 0
    source = f", the time {_TIME_ALONE_PLASTIC.upper()} takes; another plastic can take a little longer"
    try:
        from kiln.generation.validation import estimate_print_time_from_mesh as _est_fn

        time_min = int(_est_fn(working_path, material=_TIME_ALONE_PLASTIC).get("time_min", 0))
    except Exception as exc:  # noqa: BLE001 — an estimate is a courtesy, never a crash
        report.model_info["estimate_note"] = f"exact estimate unavailable: {_plain_words.said(exc)}"
        bbox_vol_cm3 = report.model_info.get("bounding_box_volume_cm3", 0.0) or 0.0
        if bbox_vol_cm3 > 0:
            time_min = max(1, int(round(bbox_vol_cm3 * 8)))
            report.model_info["estimate_source"] = "bounding_box"
            source = " (rough, from bounding box)"
    if time_min:
        report.model_info["estimated_print_time_min"] = time_min
        ask = (
            f"Kiln has no weight or price for `{unknown}`, so only the time is given."
            if unknown else "Name a plastic for its weight and cost."
        )
        details = f"~{time_min} min{source}. {ask}"
    else:
        details = "Could not estimate — bounding box dimensions unavailable"
    report.checks.append(_CheckResult(name="estimate", passed=True, details=details, severity="info"))


# ---------------------------------------------------------------------------
# Plugin class
# ---------------------------------------------------------------------------
