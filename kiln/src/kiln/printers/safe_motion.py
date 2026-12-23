"""Safe-motion planning for a nozzle over a bed that is NOT empty."""
from __future__ import annotations

import contextlib
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kiln.gcode import GCODE_NUMBER, axis_value, feature_label
from kiln.gcode_objects import is_object_end as _is_object_end
from kiln.gcode_objects import match_object_start as _match_object_start
from kiln.slicer_geometry import CLASS_LABELS, classify_feature
from kiln.untrusted_zip import UntrustedZipFile

logger = logging.getLogger(__name__)

# Default clearance for the pre-home relative lift
DEFAULT_LIFT_MM = 5.0
DEFAULT_OCCUPIED_MARGIN_MM = 10.0
# How far inside the bed rectangle a park corner is placed.
DEFAULT_EDGE_INSET_MM = 5.0

# Line cap for occupancy scans
_OCCUPANCY_MAX_LINES = 5_000_000
# What a slicer builds beside the parts is in the way once it stands higher
# than an ordinary skirt: a prime tower, a draft shield.
_LOW_BESIDE_PARTS_MM = 2.0

_LIFT_FEEDRATE = 600  # mm/min — deliberate, not a travel move
_TRAVEL_FEEDRATE = 6000

_G28_RE = re.compile(r"^\s*(?:N\d+\s*)?G\s*0*28(?!\d)(?P<rest>[^;*]*)", re.IGNORECASE)


def homes_z(command: str) -> bool:
    """True if a gcode command would home the Z axis."""
    m = _G28_RE.match(command)
    if not m:
        return False
    rest = m.group("rest").upper()
    axes = set(re.findall(r"[XYZ]", rest))
    return not axes or "Z" in axes


def first_homing_index(commands: list[str]) -> int | None:
    """Index of the first G28 in *commands*, or ``None``."""
    for i, cmd in enumerate(commands):
        if _G28_RE.match(cmd):
            return i
    return None


def check_mid_print_sequence(commands: list[str]) -> list[str]:
    """Validate a mid-print gcode sequence against the two invariants."""
    violations: list[str] = []
    lift_seen = False
    relative = False
    for i, cmd in enumerate(commands):
        stripped = cmd.split(";", 1)[0].strip().upper()
        if not stripped:
            continue
        if homes_z(stripped):
            violations.append(
                f"line {i}: {cmd.strip()!r} homes Z with a part on the bed"
            )
        if stripped.startswith("G91"):
            relative = True
        elif stripped.startswith("G90"):
            relative = False
        if relative and re.match(r"^G[01]\b", stripped):
            z = axis_value(stripped, "Z")
            if z is not None and z > 0:
                lift_seen = True
        if _G28_RE.match(stripped) and not lift_seen:
            violations.append(
                f"line {i}: {cmd.strip()!r} homes before any relative Z lift"
            )
    return violations


# ---------------------------------------------------------------------------
# Occupied region
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OccupiedRegion:
    """XY rectangle the partial print occupies, margin included."""

    x_min: float
    x_max: float
    y_min: float
    y_max: float
    margin_mm: float
    z_top_mm: float | None = None
    source: str = "unknown"
    name: str | None = None

    def contains(self, x: float, y: float) -> bool:
        """True if (x, y) falls inside the region INCLUDING margin."""
        return (
            self.x_min - self.margin_mm <= x <= self.x_max + self.margin_mm
            and self.y_min - self.margin_mm <= y <= self.y_max + self.margin_mm
        )


_EXCLUDE_OBJECT_RE = re.compile(
    r"^EXCLUDE_OBJECT_DEFINE\s+(?P<params>.*)$", re.IGNORECASE
)
_NAME_PARAM_RE = re.compile(r"\bNAME=(?P<name>\S+)", re.IGNORECASE)
_POLYGON_PARAM_RE = re.compile(r"\bPOLYGON=(?P<poly>\[\[.*?\]\])", re.IGNORECASE)

_MOVE_X_RE = re.compile(rf"(?<![A-Za-z])X({GCODE_NUMBER})")
_MOVE_Y_RE = re.compile(rf"(?<![A-Za-z])Y({GCODE_NUMBER})")
_MOVE_Z_RE = re.compile(rf"(?<![A-Za-z])Z({GCODE_NUMBER})")
_MOVE_E_RE = re.compile(rf"(?<![A-Za-z])E({GCODE_NUMBER})")


def _job_gcode_lines(job_path: str, plate_number: int | None = None):
    """Iterator over the job's gcode lines (a sliced 3MF's plate
    *plate_number*, or its only plate), or ``None`` for non-gcode files."""
    import io
    import zipfile

    path = Path(job_path)
    ext = path.suffix.lower()
    if ext == ".gcode":
        return open(path, encoding="utf-8", errors="replace")
    if ext == ".3mf":
        try:
            from kiln.gcode import _MAX_SCAN_BYTES
            from kiln.gcode_metadata import plate_gcode_member, read_member_text

            with UntrustedZipFile(path) as zf:
                member = plate_gcode_member(zf, plate_number)
                if member is None:
                    return None
                data = read_member_text(zf, member, _MAX_SCAN_BYTES)
            return io.StringIO(data)
        except (zipfile.BadZipFile, KeyError, OSError, ValueError):
            return None
    return None


def occupied_regions_for_job(
    job_path: str,
    *,
    margin_mm: float = DEFAULT_OCCUPIED_MARGIN_MM,
    stop_after_line: int | None = None,
    plate_number: int | None = None,
) -> list[OccupiedRegion] | None:
    """Per-object occupied regions, with per-object heights where the gcode reveals them,
    and one for each thing the slicer built beside the objects, such as a prime tower.

    A sliced 3MF is read as plate *plate_number*; with none named, a 3MF of
    several plates is every plate's regions together (which one is on the
    bed is not known), and unknown when any plate's are."""
    path = Path(job_path)
    if not path.is_file():
        return None
    if plate_number is None and path.suffix.lower() == ".3mf":
        from kiln.printers.bed_fit import _plates_to_judge

        plates = _plates_to_judge(job_path, None)
        if len(plates) > 1:
            every: list[OccupiedRegion] = []
            for plate in plates:
                found = occupied_regions_for_job(
                    job_path, margin_mm=margin_mm, stop_after_line=stop_after_line, plate_number=plate,
                )
                if found is None:
                    return None
                every.extend(found)
            return every

    lines = _job_gcode_lines(job_path, plate_number)
    define_boxes: dict[str, tuple[float, float, float, float]] = {}
    observed: dict[str, dict[str, float]] = {}
    beside: dict[str, dict[str, float]] = {}
    truncated = False
    if lines is not None:
        try:
            current: str | None = None
            feature = "model"
            relative = False
            last_z: float | None = None
            anon = 0
            for i, line in enumerate(lines):
                if stop_after_line is not None and i >= stop_after_line:
                    break  # asked-for stop, NOT truncation
                if i > _OCCUPANCY_MAX_LINES:
                    truncated = True
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                first = stripped[0]
                if first in ";EeMm":
                    opened = _match_object_start(stripped)
                    if opened is not None:
                        current = opened[1]
                        continue
                    if _is_object_end(stripped):
                        current = None
                    label = feature_label(stripped)
                    if label is not None:
                        feature = classify_feature(label)
                        continue
                    m = _EXCLUDE_OBJECT_RE.match(stripped)
                    if m:
                        params = m.group("params")
                        poly_m = _POLYGON_PARAM_RE.search(params)
                        if poly_m:
                            try:
                                import json

                                pts = json.loads(poly_m.group("poly"))
                                xs = [float(p[0]) for p in pts]
                                ys = [float(p[1]) for p in pts]
                            except (ValueError, TypeError, IndexError):
                                xs = ys = []
                            if xs and ys:
                                name_m = _NAME_PARAM_RE.search(params)
                                anon += 0 if name_m else 1
                                key = (
                                    name_m.group("name")
                                    if name_m
                                    else f"object_{anon}"
                                )
                                define_boxes[key] = (
                                    min(xs), max(xs), min(ys), max(ys),
                                )
                    continue
                if not (stripped.startswith("G0") or stripped.startswith("G1")):
                    if stripped.startswith("G91"):
                        relative = True
                    elif stripped.startswith("G90"):
                        relative = False
                    continue
                code = stripped.split(";", 1)[0]
                zm = _MOVE_Z_RE.search(code)
                if zm and not relative:
                    last_z = float(zm.group(1))
                if current is None and feature not in CLASS_LABELS:
                    continue
                if _MOVE_E_RE.search(code) is None:
                    continue
                xm = _MOVE_X_RE.search(code)
                ym = _MOVE_Y_RE.search(code)
                if xm is None and ym is None:
                    continue
                box = (beside if current is None else observed).setdefault(
                    feature if current is None else current,
                    {
                        "x_min": float("inf"), "x_max": float("-inf"),
                        "y_min": float("inf"), "y_max": float("-inf"),
                        "z_max": float("-inf"),
                    },
                )
                if xm:
                    v = float(xm.group(1))
                    box["x_min"] = min(box["x_min"], v)
                    box["x_max"] = max(box["x_max"], v)
                if ym:
                    v = float(ym.group(1))
                    box["y_min"] = min(box["y_min"], v)
                    box["y_max"] = max(box["y_max"], v)
                if last_z is not None:
                    box["z_max"] = max(box["z_max"], last_z)
        except OSError as exc:
            logger.warning(
                "occupied_regions_for_job failed for %s: %s", job_path, exc
            )
            return None
        finally:
            with contextlib.suppress(Exception):
                lines.close()

    if truncated:
        logger.warning(
            "occupied_regions_for_job: scan truncated for %s — "
            "treating occupancy as unknown", job_path,
        )
        return None

    regions: list[OccupiedRegion] = []
    for name in sorted(set(define_boxes) | set(observed)):
        seen = observed.get(name)
        declared = define_boxes.get(name)
        boxes = []
        if seen is not None and seen["x_min"] <= seen["x_max"]:
            boxes.append((seen["x_min"], seen["x_max"], seen["y_min"], seen["y_max"]))
        if declared is not None:
            boxes.append(declared)
        if not boxes:
            continue
        z_top = None
        if seen is not None and seen["z_max"] > float("-inf"):
            z_top = seen["z_max"]
        regions.append(
            OccupiedRegion(
                x_min=min(b[0] for b in boxes),
                x_max=max(b[1] for b in boxes),
                y_min=min(b[2] for b in boxes),
                y_max=max(b[3] for b in boxes),
                margin_mm=margin_mm,
                z_top_mm=z_top,
                source="object_markers" if seen is not None else "exclude_object",
                name=name,
            )
        )
    if regions:
        return regions + [
            OccupiedRegion(
                x_min=box["x_min"], x_max=box["x_max"], y_min=box["y_min"], y_max=box["y_max"],
                margin_mm=margin_mm, z_top_mm=box["z_max"], source="slicer_feature",
                name=CLASS_LABELS[what].lower(),
            )
            for what, box in sorted(beside.items())
            if box["z_max"] > _LOW_BESIDE_PARTS_MM and box["x_min"] <= box["x_max"] and box["y_min"] <= box["y_max"]
        ]
    single = occupied_region_for_job(job_path, margin_mm=margin_mm, plate_number=plate_number)
    return [single] if single is not None else None


def occupied_region_for_job(
    job_path: str,
    *,
    margin_mm: float = DEFAULT_OCCUPIED_MARGIN_MM,
    z_top_mm: float | None = None,
    plate_number: int | None = None,
) -> OccupiedRegion | None:
    """Occupied XY region derived from the job artifact's own moves (a
    sliced 3MF's plate *plate_number*, or its only plate; unknown for a 3MF
    of several with none named)."""
    from kiln.printers import bed_fit

    path = Path(job_path)
    if not path.is_file():
        return None
    ext = path.suffix.lower()
    bbox = None
    source = ""
    if ext == ".gcode":
        bbox = bed_fit.compute_gcode_bbox(job_path, max_lines=_OCCUPANCY_MAX_LINES)
        source = "gcode_bbox"
    elif ext == ".3mf":
        if plate_number is None and len(bed_fit._plates_to_judge(job_path, None)) > 1:
            return None
        bbox = bed_fit.compute_3mf_bbox(job_path, max_lines=_OCCUPANCY_MAX_LINES, plate_number=plate_number)
        source = "3mf_gcode_bbox"
        if bbox is None:
            bbox = bed_fit.compute_mesh_bbox(job_path)
            source = "3mf_geometry_bbox"
    else:
        bbox = bed_fit.compute_mesh_bbox(job_path)
        source = "mesh_bbox"
    if bbox is None:
        return None
    if bbox.get("truncated"):
        logger.warning(
            "occupied_region_for_job: bbox scan truncated for %s — "
            "treating occupancy as unknown", job_path,
        )
        return None
    return OccupiedRegion(
        x_min=bbox["x_min"],
        x_max=bbox["x_max"],
        y_min=bbox["y_min"],
        y_max=bbox["y_max"],
        margin_mm=margin_mm,
        z_top_mm=z_top_mm if z_top_mm is not None else (bbox.get("z_max") or None),
        source=source,
    )


def regions_not_cleared_at(
    regions: list[OccupiedRegion] | None,
    travel_z_mm: float,
    *,
    clearance_mm: float = 0.0,
    ignore_names: set[str] | None = None,
) -> list[OccupiedRegion] | None:
    """Regions a nozzle at ``travel_z_mm`` would NOT provably fly over."""
    if regions is None:
        return None
    blocked: list[OccupiedRegion] = []
    for region in regions:
        if ignore_names and region.name in ignore_names:
            continue
        top = region.z_top_mm
        if top is None or top >= travel_z_mm - clearance_mm:
            blocked.append(region)
    return blocked


# ---------------------------------------------------------------------------
# Homing behavior (per-machine, not per-family)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class HomingBehavior:
    """Where and how this machine homes — read from ITS config, not its brand."""

    style: str = "unknown"
    home_xy: tuple[float, float] | None = None
    notes: list[str] = field(default_factory=list)


def _config_section(config: dict | None, name: str) -> dict | None:
    """Case-insensitive section lookup in a parsed Klipper config."""
    if not isinstance(config, dict):
        return None
    for key, value in config.items():
        if key.strip().lower() == name and isinstance(value, dict):
            return value
    return None


def bed_rect_from_config(
    config: dict | None,
) -> tuple[float, float, float, float] | None:
    """Usable XY rectangle read from the machine's OWN Klipper config."""
    sx = _config_section(config, "stepper_x")
    sy = _config_section(config, "stepper_y")
    if sx is None or sy is None:
        return None
    try:
        x_max = float(str(sx["position_max"]).strip())
        y_max = float(str(sy["position_max"]).strip())
        x_min = float(str(sx.get("position_min", 0.0)).strip() or 0.0)
        y_min = float(str(sy.get("position_min", 0.0)).strip() or 0.0)
    except (KeyError, ValueError, TypeError):
        return None
    if x_max <= x_min or y_max <= y_min:
        return None
    return (x_min, x_max, y_min, y_max)


def home_xy_from_config(
    config: dict | None,
) -> tuple[float, float] | None:
    """Where ``G28 X Y`` leaves the toolhead, read from the machine's OWN config (``stepper_x``/``stepper_y`` ``position_endstop``)."""
    sx = _config_section(config, "stepper_x")
    sy = _config_section(config, "stepper_y")
    if sx is None or sy is None:
        return None
    try:
        hx = float(str(sx["position_endstop"]).strip())
        hy = float(str(sy["position_endstop"]).strip())
    except (KeyError, ValueError, TypeError):
        return None
    return (hx, hy)


def _resolve_bed_rect(
    printer_id: str | None,
    bed_rect: tuple[float, float, float, float] | None,
) -> tuple[float, float, float, float] | None:
    """The planning rectangle: explicit override first, then catalog."""
    if bed_rect is not None:
        return bed_rect
    from kiln.printers import bed_fit

    volume = bed_fit.get_build_volume(printer_id)
    if volume is None:
        return None
    return (0.0, volume[0], 0.0, volume[1])


def analyze_homing_config(config: dict | None) -> HomingBehavior:
    """Derive homing behavior from a parsed Klipper config."""
    if not isinstance(config, dict):
        return HomingBehavior()

    def _section(name: str) -> dict | None:
        return _config_section(config, name)

    notes: list[str] = []
    safe_z = _section("safe_z_home")
    if safe_z is not None:
        home_xy: tuple[float, float] | None = None
        raw = str(safe_z.get("home_xy_position", "")).strip()
        if raw:
            parts = [p.strip() for p in raw.split(",")]
            if len(parts) >= 2:
                try:
                    home_xy = (float(parts[0]), float(parts[1]))
                except ValueError:
                    notes.append(
                        f"unparseable safe_z_home home_xy_position: {raw!r}"
                    )
        notes.append(
            "safe_z_home: a bare G28 travels to the configured XY and "
            "descends Z there"
        )
        return HomingBehavior(style="safe_z_home", home_xy=home_xy, notes=notes)

    stepper_z = _section("stepper_z")
    if stepper_z is not None:
        endstop = str(stepper_z.get("endstop_pin", "")).lower()
        if "probe" in endstop or "bltouch" in endstop:
            notes.append(
                "probe-as-Z-endstop without safe_z_home: G28 probes "
                "wherever the head currently is"
            )
            return HomingBehavior(style="probe_in_place", notes=notes)
        if endstop:
            notes.append("physical Z endstop: G28 descends at the endstop corner")
            return HomingBehavior(style="endstop", notes=notes)

    return HomingBehavior(notes=["no stepper_z/safe_z_home sections found"])


# ---------------------------------------------------------------------------
# Park-point planning
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ParkPlan:
    """Outcome of park-point planning."""

    ok: bool
    reason: str
    xy: tuple[float, float] | None = None


def plan_park_point(
    printer_id: str | None,
    occupied: OccupiedRegion | list[OccupiedRegion] | None,
    *,
    edge_inset_mm: float = DEFAULT_EDGE_INSET_MM,
    bed_rect: tuple[float, float, float, float] | None = None,
) -> ParkPlan:
    """Choose a park point PROVABLY outside every occupied region."""
    rect = _resolve_bed_rect(printer_id, bed_rect)
    if rect is None:
        return ParkPlan(
            ok=False,
            reason=(
                f"bed geometry unknown for printer {printer_id!r} — cannot "
                "prove any XY point is on the bed"
            ),
        )
    if occupied is None:
        return ParkPlan(
            ok=False,
            reason=(
                "occupied region unknown (job artifact missing or "
                "unparseable) — cannot prove any XY point is clear"
            ),
        )
    regions = [occupied] if isinstance(occupied, OccupiedRegion) else list(occupied)
    if not regions:
        return ParkPlan(
            ok=False,
            reason="empty occupied-region list — occupancy was not derived",
        )
    bx0, bx1, by0, by1 = rect
    inset = edge_inset_mm
    corners = [
        (bx0 + inset, by0 + inset),
        (bx1 - inset, by0 + inset),
        (bx0 + inset, by1 - inset),
        (bx1 - inset, by1 - inset),
    ]
    clear = [
        c for c in corners if not any(r.contains(*c) for r in regions)
    ]
    if not clear:
        return ParkPlan(
            ok=False,
            reason=(
                "occupied regions (plus margin) cover every candidate park "
                "corner — no on-bed point is provably clear"
            ),
        )

    def _distance_to_nearest_part(corner: tuple[float, float]) -> float:
        px, py = corner
        best = float("inf")
        for r in regions:
            cx = (r.x_min + r.x_max) / 2.0
            cy = (r.y_min + r.y_max) / 2.0
            best = min(best, (px - cx) ** 2 + (py - cy) ** 2)
        return best

    best = max(clear, key=_distance_to_nearest_part)
    return ParkPlan(ok=True, reason="corner farthest from the nearest part", xy=best)


# ---------------------------------------------------------------------------
# Travel planning — a provably clear route between two on-bed points
# ---------------------------------------------------------------------------

_CORNER_EPS_MM = 0.01


@dataclass(frozen=True)
class TravelPlan:
    """Outcome of travel planning."""

    ok: bool
    reason: str
    waypoints: list[tuple[float, float]] = field(default_factory=list)
    strategy: str = ""


def _rect(region: OccupiedRegion) -> tuple[float, float, float, float]:
    """Inflated keep-out box (margin included) as (x0, x1, y0, y1)."""
    return (
        region.x_min - region.margin_mm,
        region.x_max + region.margin_mm,
        region.y_min - region.margin_mm,
        region.y_max + region.margin_mm,
    )


def _segment_enters_rect(
    p: tuple[float, float],
    q: tuple[float, float],
    rect: tuple[float, float, float, float],
) -> bool:
    """True if segment p->q passes through the OPEN interior of *rect*."""
    x0, x1, y0, y1 = rect
    px, py = p
    qx, qy = q
    dx = qx - px
    dy = qy - py
    t_enter = 0.0
    t_exit = 1.0
    for delta, lo, hi, start in ((dx, x0, x1, px), (dy, y0, y1, py)):
        if delta == 0.0:
            if start <= lo or start >= hi:
                return False  # parallel and on/outside this slab boundary
            continue
        t_lo = (lo - start) / delta
        t_hi = (hi - start) / delta
        if t_lo > t_hi:
            t_lo, t_hi = t_hi, t_lo
        t_enter = max(t_enter, t_lo)
        t_exit = min(t_exit, t_hi)
        if t_enter >= t_exit:
            return False
    return t_enter < t_exit


def _segment_clear(
    p: tuple[float, float],
    q: tuple[float, float],
    rects: list[tuple[float, float, float, float]],
) -> bool:
    return not any(_segment_enters_rect(p, q, r) for r in rects)


def plan_travel(
    printer_id: str | None,
    start_xy: tuple[float, float],
    goal_xy: tuple[float, float],
    obstacles: list[OccupiedRegion] | OccupiedRegion | None,
    *,
    travel_z_mm: float | None = None,
    ignore_names: set[str] | None = None,
    bed_rect: tuple[float, float, float, float] | None = None,
) -> TravelPlan:
    """Plan an XY route from *start_xy* to *goal_xy* that provably avoids every obstacle region (margin included), or refuse."""
    rect_bounds = _resolve_bed_rect(printer_id, bed_rect)
    if rect_bounds is None:
        return TravelPlan(
            ok=False,
            reason=(
                f"bed geometry unknown for printer {printer_id!r} — cannot "
                "prove the route stays on the bed"
            ),
        )
    if obstacles is None:
        return TravelPlan(
            ok=False,
            reason=(
                "occupied regions unknown (job artifact missing or "
                "unparseable) — cannot prove any route is clear"
            ),
        )
    if isinstance(obstacles, OccupiedRegion):
        obstacles = [obstacles]
    if ignore_names:
        obstacles = [o for o in obstacles if o.name not in ignore_names]

    bx0, bx1, by0, by1 = rect_bounds
    for label, (x, y) in (("start", start_xy), ("goal", goal_xy)):
        if not (bx0 <= x <= bx1 and by0 <= y <= by1):
            return TravelPlan(
                ok=False,
                reason=(
                    f"{label} ({x:g}, {y:g}) is outside the usable bed "
                    f"[{bx0:g}..{bx1:g}] x [{by0:g}..{by1:g}]"
                ),
            )

    # 1
    if travel_z_mm is not None and obstacles:
        tops = [o.z_top_mm for o in obstacles]
        if all(t is not None and t < travel_z_mm for t in tops):
            return TravelPlan(
                ok=True,
                reason=(
                    f"travel at Z={travel_z_mm:g} clears every part "
                    f"(tallest {max(tops):g})"
                ),
                waypoints=[start_xy, goal_xy],
                strategy="fly_over",
            )

    rects = [_rect(o) for o in obstacles]

    for label, point in (("start", start_xy), ("goal", goal_xy)):
        inside = [
            o.name or o.source
            for o, r in zip(obstacles, rects, strict=True)
            if r[0] < point[0] < r[1] and r[2] < point[1] < r[3]
        ]
        if inside:
            return TravelPlan(
                ok=False,
                reason=(
                    f"{label} is inside the keep-out area "
                    f"{inside[0]!r} (counting the margin), so Kiln can't prove the "
                    "way there is clear. Pass `ignore_names` to aim at it "
                    "deliberately."
                ),
            )

    # 2. Direct.
    if _segment_clear(start_xy, goal_xy, rects):
        return TravelPlan(
            ok=True,
            reason="direct segment misses every keep-out region",
            waypoints=[start_xy, goal_xy],
            strategy="direct",
        )

    # 3. Visibility graph over pushed-out box corners.
    nodes: list[tuple[float, float]] = [start_xy, goal_xy]
    for x0, x1, y0, y1 in rects:
        for cx, cy in (
            (x0 - _CORNER_EPS_MM, y0 - _CORNER_EPS_MM),
            (x1 + _CORNER_EPS_MM, y0 - _CORNER_EPS_MM),
            (x0 - _CORNER_EPS_MM, y1 + _CORNER_EPS_MM),
            (x1 + _CORNER_EPS_MM, y1 + _CORNER_EPS_MM),
        ):
            if bx0 <= cx <= bx1 and by0 <= cy <= by1:
                nodes.append((cx, cy))

    import heapq

    n = len(nodes)
    adjacency: list[list[tuple[int, float]]] = [[] for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            if _segment_clear(nodes[i], nodes[j], rects):
                dist = (
                    (nodes[i][0] - nodes[j][0]) ** 2
                    + (nodes[i][1] - nodes[j][1]) ** 2
                ) ** 0.5
                adjacency[i].append((j, dist))
                adjacency[j].append((i, dist))

    best = {0: 0.0}
    prev: dict[int, int] = {}
    heap: list[tuple[float, int]] = [(0.0, 0)]
    while heap:
        d, u = heapq.heappop(heap)
        if u == 1:
            break
        if d > best.get(u, float("inf")):
            continue
        for v, w in adjacency[u]:
            nd = d + w
            if nd < best.get(v, float("inf")):
                best[v] = nd
                prev[v] = u
                heapq.heappush(heap, (nd, v))

    if 1 not in best:
        return TravelPlan(
            ok=False,
            reason=(
                "no clear route exists: the keep-out regions (margin "
                "included) separate start from goal on this bed"
            ),
        )
    order = [1]
    while order[-1] != 0:
        order.append(prev[order[-1]])
    waypoints = [nodes[i] for i in reversed(order)]
    return TravelPlan(
        ok=True,
        reason=f"routed around {len(rects)} keep-out region(s)",
        waypoints=waypoints,
        strategy="route_around",
    )


def plan_live_park(
    printer_id: str | None,
    start_xy: tuple[float, float] | None,
    occupied: list[OccupiedRegion] | OccupiedRegion | None,
    *,
    bed_rect: tuple[float, float, float, float] | None = None,
    edge_inset_mm: float = DEFAULT_EDGE_INSET_MM,
    ignore_names: set[str] | None = None,
) -> TravelPlan:
    """A PROVEN route from *start_xy* to the best clear park corner."""
    if start_xy is None:
        return TravelPlan(
            ok=False,
            reason=(
                "post-home toolhead position unknown (machine config does "
                "not state its endstop positions) — cannot prove any park "
                "route"
            ),
        )
    park = plan_park_point(
        printer_id, occupied, edge_inset_mm=edge_inset_mm, bed_rect=bed_rect
    )
    if not park.ok:
        return TravelPlan(ok=False, reason=park.reason)

    regions = (
        [occupied] if isinstance(occupied, OccupiedRegion) else list(occupied or [])
    )
    rect = _resolve_bed_rect(printer_id, bed_rect)
    bx0, bx1, by0, by1 = rect  # non-None: plan_park_point succeeded above
    inset = edge_inset_mm
    corners = [
        (bx0 + inset, by0 + inset),
        (bx1 - inset, by0 + inset),
        (bx0 + inset, by1 - inset),
        (bx1 - inset, by1 - inset),
    ]

    def _distance_to_nearest_part(corner: tuple[float, float]) -> float:
        px, py = corner
        return min(
            (px - (r.x_min + r.x_max) / 2.0) ** 2
            + (py - (r.y_min + r.y_max) / 2.0) ** 2
            for r in regions
        )

    clear = sorted(
        (c for c in corners if not any(r.contains(*c) for r in regions)),
        key=_distance_to_nearest_part,
        reverse=True,
    )
    for corner in clear:
        route = plan_travel(
            printer_id,
            start_xy,
            corner,
            regions,
            ignore_names=ignore_names,
            bed_rect=bed_rect,
        )
        if route.ok:
            return TravelPlan(
                ok=True,
                reason=(
                    f"park at ({corner[0]:g}, {corner[1]:g}) — {route.reason}"
                ),
                waypoints=route.waypoints,
                strategy=route.strategy,
            )
    return TravelPlan(
        ok=False,
        reason=(
            "no clear park corner is reachable by a provable route from "
            f"({start_xy[0]:g}, {start_xy[1]:g})"
        ),
    )


# ---------------------------------------------------------------------------
# Sequence builders — the one copy of the proven shape
# ---------------------------------------------------------------------------

def build_lift_and_home_xy(
    *,
    lift_mm: float = DEFAULT_LIFT_MM,
    feedrate: int = _LIFT_FEEDRATE,
) -> list[str]:
    """Relative Z lift, then home X/Y only."""
    return [
        "G91",  # Relative positioning
        f"G1 Z{lift_mm:g} F{feedrate}",  # Lift clear of the part FIRST
        "G90",  # Absolute positioning
        "G28 X Y",
    ]


def build_resume_preamble(
    *,
    hotend_temp: int,
    bed_temp: int,
    resume_z_mm: float,
    lift_mm: float = DEFAULT_LIFT_MM,
    prime_mm: float = 5.0,
    retract_mm: float = 2.0,
    header_comment: str | None = None,
) -> list[str]:
    """The generalized resume preamble: heat -> lift -> home X/Y -> wait for temps -> travel to safe Z above the resume layer -> prime."""
    commands: list[str] = []
    if header_comment:
        commands.append(f"; {header_comment}")
    commands += [
        f"M104 S{hotend_temp}",  # Start heating hotend (non-blocking)
        f"M140 S{bed_temp}",  # Start heating bed (non-blocking)
        *build_lift_and_home_xy(lift_mm=lift_mm),
        f"M109 S{hotend_temp}",  # Wait for hotend
        f"M190 S{bed_temp}",  # Wait for bed
    ]
    if resume_z_mm > 0:
        commands.append(
            f"G1 Z{resume_z_mm + lift_mm:.1f} F{_LIFT_FEEDRATE}"  # Safe Z above resume layer
        )
    else:
        commands.append(
            "; resume Z unknown — staying at the lifted height; descend "
            "only once the resume Z is known"
        )
    if prime_mm > 0:
        commands.append(f"G1 E{prime_mm:g} F300")  # Prime nozzle
    if retract_mm > 0:
        commands.append(f"G1 E-{retract_mm:g} F2400")  # Retract against ooze
    return commands


def build_quiet_start_preamble(
    *,
    hotend_temp: int,
    bed_temp: int,
    clear_z_mm: float,
    travel_to_mm: tuple[float, float],
    first_layer_z_mm: float,
    approach_mm: float = 5.0,
    home_xy_gcode: str = "G28 X Y",
    prime_mm: float = 5.0,
    purge_at_mm: tuple[float | None, float | None] | None = None,
) -> list[str]:
    """The quiet start: the print beside a part still on the plate."""
    cx, cy = float(travel_to_mm[0]), float(travel_to_mm[1])
    waits = [
        f"M190 S{int(bed_temp)}  ; wait for the bed",
        f"M109 S{int(hotend_temp)}  ; wait for the hotend",
    ]
    prime = [
        "; --- Extruder prime on quiet start ---",
        "G92 E0  ; the E counter is undefined after the last print ended",
        f"G1 E{prime_mm:g} F60  ; prime",
        "G92 E0  ; re-anchor E so the first build move starts from 0",
        "G4 P500  ; let the prime settle",
    ]
    lines = [
        f"M140 S{int(bed_temp)}  ; bed target, no wait: nothing moves yet",
        f"M104 S{int(hotend_temp)}  ; hotend target, no wait",
        "G21  ; millimeters",
        "G90  ; absolute positioning: the lift below is a height, not a distance",
        "M83  ; relative extrusion, as the body was sliced",
        f"G1 Z{clear_z_mm:.2f} F{_LIFT_FEEDRATE}  ; clear of everything on the plate, wherever the head rests",
        f"{home_xy_gcode}  ; home X and Y at that height; never Z with parts on the plate",
    ]
    chute = _chute_move(purge_at_mm)
    if chute is not None:
        lines.append(f"{chute}  ; over the printer's own waste chute, off the plate, still clear")
        lines += waits + prime
        lines.append(f"G1 X{cx:.2f} Y{cy:.2f} F{_TRAVEL_FEEDRATE}  ; over the new part's own footprint, still clear")
        lines.append(f"G1 Z{float(first_layer_z_mm) + float(approach_mm):.2f} F{_LIFT_FEEDRATE}  ; down over the new footprint only")
        return lines
    lines.append(f"G1 X{cx:.2f} Y{cy:.2f} F{_TRAVEL_FEEDRATE}  ; over the new part's own footprint, still clear")
    lines += waits
    lines.append(f"G1 Z{float(first_layer_z_mm) + float(approach_mm):.2f} F{_LIFT_FEEDRATE}  ; down over the new footprint only")
    return lines + prime


def chute_move(
    purge_at_mm: tuple[float | None, float | None] | None,
    *,
    feedrate: int = _TRAVEL_FEEDRATE,
) -> str | None:
    """The travel to the chute as one absolute move, or ``None`` without a chute; an axis given as ``None`` is kept where the head already is."""
    if not purge_at_mm:
        return None
    x, y = purge_at_mm
    words = []
    if x is not None:
        words.append(f"X{float(x):.2f}")
    if y is not None:
        words.append(f"Y{float(y):.2f}")
    if not words:
        return None
    return "G1 " + " ".join(words) + f" F{feedrate}"


#: The old private spelling, kept so nothing that imported it breaks.
_chute_move = chute_move


def build_safe_abort_sequence(
    *,
    lift_mm: float = 10.0,
    park_route: TravelPlan | None = None,
) -> list[str]:
    """Abort with the part still on the bed: heaters off, lift, home X/Y, optionally park clear of the part, release steppers."""
    commands = [
        "M104 S0",  # Hotend heater off
        "M140 S0",  # Bed heater off
        *build_lift_and_home_xy(lift_mm=lift_mm, feedrate=1000),
    ]
    if park_route is not None:
        commands.extend(build_park_moves(park_route))
    commands.append("M84")  # Disable steppers — nothing moves after this
    return commands


def build_park_moves(
    route: TravelPlan, *, feedrate: int = _TRAVEL_FEEDRATE
) -> list[str]:
    """Absolute XY moves along a proven park route (first waypoint is the current position and is skipped)."""
    if not route.ok or len(route.waypoints) < 2:
        return [f"; park skipped — {route.reason}"]
    moves = [
        f"G1 X{x:.1f} Y{y:.1f} F{feedrate}"
        for x, y in route.waypoints[1:]
    ]
    moves[-1] += "  ; park clear of the part"
    return moves


#: The most a firmware resume sends for each number it is handed, on every
#: computer, offline or not; a prime is held to the purge limit
#: (:data:`kiln.printers.base.MAX_PURGE_LENGTH_MM`).
RESUME_FLOW_PCT: tuple[float, float] = (10.0, 300.0)
RESUME_FAN_PCT: tuple[float, float] = (0.0, 100.0)
RESUME_HEIGHT_MM: tuple[float, float] = (0.0, 2000.0)


def _figure(value: float) -> str:
    return f"{value:g}" if abs(value) < 1e6 else f"{value:,.0f}"


def _held_for_resume(value: Any, span: tuple[float, float], what: str, unit: str) -> None:
    """Raise :class:`~kiln.printers.base.PrinterError` with one sentence
    naming what Kiln sends unless *value* is a number inside *span*."""
    from kiln.printers.base import PrinterError

    low, high = span
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise PrinterError(f"{what} must be a number, so Kiln did not resume the print.") from None
    if not low <= number <= high:
        raise PrinterError(
            f"{what} can be {_figure(low)} to {_figure(high)}{unit}, so Kiln did not resume the print "
            f"with {_figure(number)}{unit}."
        )


def resume_height_limit(adapter: Any) -> float | None:
    """This printer's own height limit, in millimeters, where Kiln knows it:
    its model's motion record, settled by what the machine reports about
    itself (``adapter.motion_facts()``); ``None`` when neither says."""
    try:
        facts = adapter.motion_facts()
    except Exception:  # noqa: BLE001 -- a limit Kiln cannot read leaves the general bound
        return None
    value = getattr(facts, "z_travel_limit_mm", None)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        return None
    return float(value)


def resume_height_line(z_height_mm: float, z_clearance_mm: float) -> str:
    """The line a resume's reply leads with: the height Kiln set on the printer
    (the resume height plus the lift above it)."""
    z, lift = float(z_height_mm), float(z_clearance_mm)
    return (
        f"Kiln set the printer's height to {_figure(z + lift)} mm, {_figure(lift)} mm above the resume "
        f"height of {_figure(z)} mm."
    )


def firmware_resume_commands(
    *,
    z_height_mm: float,
    hotend_temp_c: float,
    bed_temp_c: float,
    fan_speed_pct: float,
    flow_rate_pct: float,
    prime_length_mm: float,
    z_clearance_mm: float,
    height_limit_mm: float | None = None,
) -> list[str]:
    """The firmware resume's positioning sequence, once each number handed to
    it is one a printer takes: a flow, fan, prime or height past its bound
    (or above *height_limit_mm*, this printer's own limit where Kiln knows it)
    raises :class:`~kiln.printers.base.PrinterError` and nothing is built.
    Both resume doors build through this; ``tests/test_firmware_resume.py``.
    """
    from kiln.printers.base import MAX_PURGE_LENGTH_MM, PrinterError

    _held_for_resume(flow_rate_pct, RESUME_FLOW_PCT, "A flow rate", "%")
    _held_for_resume(fan_speed_pct, RESUME_FAN_PCT, "A fan speed", "%")
    _held_for_resume(prime_length_mm, (0.0, float(MAX_PURGE_LENGTH_MM)), "A prime", " mm")
    _held_for_resume(z_height_mm, RESUME_HEIGHT_MM, "A resume height", " mm")
    if height_limit_mm is not None and float(z_height_mm) > float(height_limit_mm):
        raise PrinterError(
            f"This printer can raise its nozzle to {_figure(float(height_limit_mm))} mm at most, so Kiln did "
            f"not resume the print at {_figure(float(z_height_mm))} mm."
        )
    return build_firmware_resume_positioning(
        z_height_mm=z_height_mm, hotend_temp_c=hotend_temp_c, bed_temp_c=bed_temp_c,
        fan_pwm=int(fan_speed_pct * 2.55), flow_rate_pct=flow_rate_pct,
        prime_length_mm=prime_length_mm, z_clearance_mm=z_clearance_mm,
    )


def build_firmware_resume_positioning(
    *,
    z_height_mm: float,
    hotend_temp_c: float,
    bed_temp_c: float,
    fan_pwm: int,
    flow_rate_pct: float,
    prime_length_mm: float,
    z_clearance_mm: float,
) -> list[str]:
    """Positioning sequence for firmware-level resume (Marlin-style printers driven over serial/OctoPrint)."""
    return [
        "M413 S0",  # Disable Marlin power-loss recovery
        "G91",  # Relative positioning
        f"G1 Z{z_clearance_mm} F300",  # Lift clear of the part BEFORE homing
        "G90",  # Absolute positioning
        "G28 X Y",
        f"M140 S{bed_temp_c}",  # Start heating bed (non-blocking)
        f"M104 S{hotend_temp_c}",  # Start heating hotend (non-blocking)
        f"M190 S{bed_temp_c}",  # Wait for bed temp
        f"M109 S{hotend_temp_c}",  # Wait for hotend temp
        "G92 E0",  # Reset extruder position
        f"G92 Z{z_height_mm + z_clearance_mm}",
        f"G1 E{prime_length_mm} F200",  # Prime nozzle
        "G92 E0",  # Reset extruder again
        f"M106 S{fan_pwm}",  # Part-cooling fan
        f"M221 S{int(flow_rate_pct)}",  # Flow rate multiplier
    ]
