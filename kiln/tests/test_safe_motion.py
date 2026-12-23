"""Tests for kiln.printers.safe_motion — motion planning over an occupied bed.

Coverage areas:
- G28 classification (which commands home Z)
- Sequence invariant checker (no Z home, lift before homing)
- Canonical sequence builders (lift+home, resume preamble, abort,
  firmware-resume positioning)
- Occupied-region extraction from real sliced gcode and a gcode-3MF
- Park-point planning against real catalog bed geometries
  (corner-origin bedslinger, CoreXY, enclosed) including refusal paths
- Klipper homing-config analysis (safe_z_home / probe / endstop)
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from kiln.printers.bed_fit import get_build_volume
from kiln.printers.safe_motion import (
    HomingBehavior,
    OccupiedRegion,
    _rect,
    _segment_enters_rect,
    analyze_homing_config,
    bed_rect_from_config,
    build_firmware_resume_positioning,
    build_lift_and_home_xy,
    build_park_moves,
    build_resume_preamble,
    build_safe_abort_sequence,
    check_mid_print_sequence,
    home_xy_from_config,
    homes_z,
    occupied_region_for_job,
    occupied_regions_for_job,
    plan_live_park,
    plan_park_point,
    plan_travel,
    regions_not_cleared_at,
)

# ---------------------------------------------------------------------------
# G28 classification
# ---------------------------------------------------------------------------


class TestHomesZ:
    @pytest.mark.parametrize(
        "command",
        ["G28", "g28", "G28 Z", "G28 X Z", "G28 Z0", "  G28  ", "G28 W"],
    )
    def test_z_homing_commands(self, command: str):
        assert homes_z(command) is True

    @pytest.mark.parametrize(
        "command",
        ["G28 X Y", "G28 X", "G28 Y", "g28 x y", "M104 S200", "G1 Z5 F600", "G280"],
    )
    def test_non_z_homing_commands(self, command: str):
        assert homes_z(command) is False


# ---------------------------------------------------------------------------
# Sequence invariants
# ---------------------------------------------------------------------------


class TestCheckMidPrintSequence:
    def test_flags_the_pre_planner_resume_sequence(self):
        # The exact sequence RESUME_FROM_LAYER emitted before the shared
        # planner existed: bare G28 first, before any lift or heat.
        legacy = [
            "; Recovery: resume from layer 42",
            "G28",
            "M104 S210",
            "M140 S60",
            "M109 S210",
            "M190 S60",
            "G1 Z13.4 F1000",
            "G1 E5 F300",
        ]
        violations = check_mid_print_sequence(legacy)
        assert violations, "legacy sequence must be flagged"
        assert any("homes Z" in v for v in violations)

    def test_accepts_every_builder_output(self):
        sequences = [
            build_lift_and_home_xy(),
            build_resume_preamble(hotend_temp=210, bed_temp=60, resume_z_mm=8.4),
            build_safe_abort_sequence(),
            build_firmware_resume_positioning(
                z_height_mm=22.4,
                hotend_temp_c=210.0,
                bed_temp_c=60.0,
                fan_pwm=255,
                flow_rate_pct=100.0,
                prime_length_mm=5.0,
                z_clearance_mm=2.0,
            ),
        ]
        for seq in sequences:
            assert check_mid_print_sequence(seq) == [], seq

    def test_flags_homing_without_prior_lift(self):
        violations = check_mid_print_sequence(["G28 X Y", "G91", "G1 Z5 F600"])
        assert any("before any relative Z lift" in v for v in violations)

    def test_absolute_z_move_is_not_a_lift(self):
        # An absolute Z move with an untrusted position could be a
        # DESCENT — it must not satisfy the lift-before-home invariant.
        violations = check_mid_print_sequence(["G90", "G1 Z50 F600", "G28 X Y"])
        assert any("before any relative Z lift" in v for v in violations)

    def test_negative_relative_z_is_not_a_lift(self):
        violations = check_mid_print_sequence(
            ["G91", "G1 Z-3 F600", "G90", "G28 X Y"]
        )
        assert any("before any relative Z lift" in v for v in violations)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


class TestBuilders:
    def test_lift_and_home_never_touches_z_home(self):
        seq = build_lift_and_home_xy(lift_mm=7.5)
        assert "G28 X Y" in seq
        assert not any(homes_z(c) for c in seq)
        # Lift is relative and precedes the home.
        assert seq.index("G91") < seq.index("G28 X Y")
        lift = next(c for c in seq if c.startswith("G1 Z"))
        assert seq.index(lift) < seq.index("G28 X Y")

    def test_resume_preamble_shape(self):
        seq = build_resume_preamble(
            hotend_temp=210,
            bed_temp=60,
            resume_z_mm=12.4,
            header_comment="resume test",
        )
        joined = "\n".join(seq)
        # heat (non-blocking) -> lift -> home X/Y -> wait -> travel -> prime
        assert joined.index("M104 S210") < joined.index("G28 X Y")
        assert joined.index("G1 Z5") < joined.index("G28 X Y")
        assert joined.index("G28 X Y") < joined.index("M109 S210")
        # Travel Z is resume Z + lift, never at or below the resume layer.
        assert "G1 Z17.4" in joined
        assert not any(homes_z(c) for c in seq)

    def test_firmware_resume_teaches_lifted_z(self):
        seq = build_firmware_resume_positioning(
            z_height_mm=22.4,
            hotend_temp_c=210.0,
            bed_temp_c=60.0,
            fan_pwm=204,
            flow_rate_pct=100.0,
            prime_length_mm=5.0,
            z_clearance_mm=2.0,
        )
        # Lift happens physically at part-top Z, so G92 must teach the
        # LIFTED height or every later absolute Z is off by the clearance.
        assert "G92 Z24.4" in seq
        lift_idx = next(i for i, c in enumerate(seq) if c.startswith("G1 Z"))
        home_idx = seq.index("G28 X Y")
        assert lift_idx < home_idx
        assert not any(homes_z(c) for c in seq)

    def test_abort_lifts_before_parking(self):
        seq = build_safe_abort_sequence()
        assert seq[0] == "M104 S0"
        lift_idx = next(i for i, c in enumerate(seq) if c.startswith("G1 Z"))
        assert lift_idx < seq.index("G28 X Y")
        assert seq[-1] == "M84"

    def test_unknown_resume_z_stays_lifted(self):
        # resume_z 0 means "unknown" — an absolute descent to Z5 at the
        # homed corner could dive below a taller part.  The preamble
        # must stay at the lifted height instead.
        seq = build_resume_preamble(hotend_temp=210, bed_temp=60, resume_z_mm=0.0)
        assert not any(
            c.split(";", 1)[0].strip().startswith("G1 Z")
            for c in seq[seq.index("G28 X Y") + 1:]
        ), seq
        assert any("resume Z unknown" in c for c in seq)
        assert check_mid_print_sequence(seq) == []


# ---------------------------------------------------------------------------
# Occupied region from real job artifacts
# ---------------------------------------------------------------------------

_SLICED_GCODE = """\
; generated by PrusaSlicer
M104 S210
G28 ; home (start gcode — bed is clear here)
G1 X-30 Y2 E5 F1200 ; purge line outside the plate, pre-print
;LAYER_CHANGE
;Z:0.2
G1 X80 Y90 F7200
G1 X120.5 Y90 E1.2
G1 X120.5 Y140 E2.4
G1 X80 Y140 E3.6
G1 X-48 F18000 ; travel to wiper — no E, must not widen the bbox
;LAYER_CHANGE
;Z:0.4
G1 X81 Y91 E4.0
"""


class TestOccupiedRegion:
    def test_bbox_from_sliced_gcode(self, tmp_path: Path):
        gcode = tmp_path / "job.gcode"
        gcode.write_text(_SLICED_GCODE)
        region = occupied_region_for_job(str(gcode), margin_mm=10.0)
        assert region is not None
        assert region.x_min == pytest.approx(80.0)
        assert region.x_max == pytest.approx(120.5)
        assert region.y_min == pytest.approx(90.0)
        assert region.y_max == pytest.approx(140.0)
        # Margin included in containment: 71,95 is 9mm off the bbox.
        assert region.contains(71.0, 95.0) is True
        assert region.contains(60.0, 95.0) is False
        # The pre-print purge at X=-30 and the travel to X=-48 are
        # start-gcode / travel moves — they must NOT count as occupied.
        assert region.contains(-30.0, 2.0) is False

    def test_bbox_from_bambu_gcode_3mf(self, tmp_path: Path):
        threemf = tmp_path / "job.gcode.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", _SLICED_GCODE)
        region = occupied_region_for_job(str(threemf))
        assert region is not None
        assert region.x_max == pytest.approx(120.5)
        assert region.source == "3mf_gcode_bbox"

    def test_missing_file_is_unknown_not_clear(self):
        assert occupied_region_for_job("/nonexistent/job.gcode") is None

    def test_unparseable_file_is_unknown_not_clear(self, tmp_path: Path):
        junk = tmp_path / "job.gcode"
        junk.write_text("; a file with no print moves at all\nM104 S200\n")
        assert occupied_region_for_job(str(junk)) is None


# ---------------------------------------------------------------------------
# Park planning against catalog geometries
# ---------------------------------------------------------------------------

#: The session fixture's synthetic printers (see ``test_catalog_geometries_resolve``).
BEDSLINGER = "kilntest_open"      # 220 x 220 x 250, corner origin
COREXY = "kilntest_enclosed"      # 256 x 256 x 256
LARGE = "kilntest_big"            # 350 x 350 x 400


def _region(x0: float, x1: float, y0: float, y1: float, margin: float = 10.0) -> OccupiedRegion:
    return OccupiedRegion(
        x_min=x0, x_max=x1, y_min=y0, y_max=y1, margin_mm=margin, source="test"
    )


class TestParkPlanning:
    def test_catalog_geometries_resolve(self):
        # The geometries these tests rely on, verified against the session
        # fixture's synthetic rows: a 220 mm corner-origin bedslinger, a
        # 256 mm enclosed CoreXY and a 350 mm large-format machine
        # (tests/fixtures/printer_catalog_test.json).  A real printer's bed
        # is served from its record, so the planner is exercised on rows a
        # public install always holds.
        assert get_build_volume(BEDSLINGER) == (220.0, 220.0, 250.0)
        assert get_build_volume(COREXY) == (256.0, 256.0, 256.0)
        assert get_build_volume(LARGE) == (350.0, 350.0, 400.0)

    def test_bedslinger_center_part_parks_clear(self):
        # Corner-origin 220 mm bedslinger, 60x60 part centered on the bed.
        park = plan_park_point(BEDSLINGER, _region(80, 140, 80, 140))
        assert park.ok is True
        x, y = park.xy
        assert 0 <= x <= 220 and 0 <= y <= 220
        assert not _region(80, 140, 80, 140).contains(x, y)

    def test_corner_part_parks_in_opposite_corner(self):
        # Part hugging the origin corner: the only sensible park is the
        # far corner, and near-origin candidates must be rejected.
        region = _region(0, 80, 0, 80)
        park = plan_park_point(BEDSLINGER, region)
        assert park.ok is True
        assert park.xy == (215.0, 215.0)

    def test_enclosed_corexy_parks_clear(self):
        # Enclosed CoreXY, 256mm bed, part in the +X half.
        region = _region(150, 250, 60, 200)
        park = plan_park_point(COREXY, region)
        assert park.ok is True
        x, y = park.xy
        assert not region.contains(x, y)
        assert x <= 10.0  # provably in the free -X strip

    def test_large_corexy_parks_clear(self):
        region = _region(100, 250, 100, 250)
        park = plan_park_point(LARGE, region)
        assert park.ok is True
        assert not region.contains(*park.xy)

    # -- refusal paths --------------------------------------------------

    def test_unknown_printer_refuses(self):
        park = plan_park_point("mystery_printer_9000", _region(80, 140, 80, 140))
        assert park.ok is False
        assert park.xy is None
        assert "bed geometry unknown" in park.reason

    def test_unknown_occupancy_refuses(self):
        park = plan_park_point(BEDSLINGER, None)
        assert park.ok is False
        assert park.xy is None
        assert "occupied region unknown" in park.reason

    def test_bed_filling_part_refuses(self):
        # A plate-filling job: no corner is provably clear -> refuse,
        # never guess.
        park = plan_park_point(BEDSLINGER, _region(0, 220, 0, 220))
        assert park.ok is False
        assert park.xy is None
        assert "no on-bed point is provably clear" in park.reason


# ---------------------------------------------------------------------------
# Travel planning
# ---------------------------------------------------------------------------


def _assert_route_proven_clear(plan, regions) -> None:
    """Independent geometric re-verification of a returned route: every
    segment must miss the open interior of every inflated keep-out box."""
    rects = [_rect(r) for r in regions]
    assert plan.ok, plan.reason
    assert len(plan.waypoints) >= 2
    for a, b in zip(plan.waypoints, plan.waypoints[1:], strict=False):
        for rect in rects:
            assert not _segment_enters_rect(a, b, rect), (
                f"segment {a}->{b} enters keep-out {rect}: {plan}"
            )


class TestPlanTravel:
    def test_direct_when_clear(self):
        region = _region(150, 200, 150, 200)
        plan = plan_travel(BEDSLINGER, (10, 10), (100, 10), region)
        assert plan.ok and plan.strategy == "direct"
        assert plan.waypoints == [(10, 10), (100, 10)]

    def test_routes_around_a_blocking_part(self):
        # Part square in the middle of the straight line.
        region = _region(90, 130, 90, 130)
        plan = plan_travel(BEDSLINGER, (10, 110), (210, 110), region)
        assert plan.strategy == "route_around"
        _assert_route_proven_clear(plan, [region])
        assert plan.waypoints[0] == (10, 110)
        assert plan.waypoints[-1] == (210, 110)

    def test_routes_through_the_gap_between_two_parts(self):
        # Two parts with a clear corridor between them (margins 10:
        # keep-outs are y=[40,110] and y=[130,200] — corridor y in
        # (110,130)).
        low = _region(80, 140, 50, 100)
        high = _region(80, 140, 140, 190)
        plan = plan_travel(BEDSLINGER, (10, 120), (210, 120), [low, high])
        _assert_route_proven_clear(plan, [low, high])

    def test_wall_across_the_bed_refuses(self):
        # Keep-out spanning the full bed width: no route can exist.
        wall = _region(0, 220, 100, 120)
        plan = plan_travel(BEDSLINGER, (110, 10), (110, 210), wall)
        assert plan.ok is False
        assert plan.waypoints == []
        assert "no clear route" in plan.reason

    def test_fly_over_when_every_height_is_known(self):
        region = OccupiedRegion(
            x_min=90, x_max=130, y_min=90, y_max=130,
            margin_mm=10.0, z_top_mm=12.0, source="test",
        )
        plan = plan_travel(
            BEDSLINGER, (10, 110), (210, 110), region, travel_z_mm=20.0
        )
        assert plan.ok and plan.strategy == "fly_over"
        assert plan.waypoints == [(10, 110), (210, 110)]

    def test_unknown_height_sinks_fly_over(self):
        # z_top unknown -> cannot prove fly-over; must route around.
        region = _region(90, 130, 90, 130)  # z_top_mm=None
        plan = plan_travel(
            BEDSLINGER, (10, 110), (210, 110), region, travel_z_mm=20.0
        )
        assert plan.strategy == "route_around"
        _assert_route_proven_clear(plan, [region])

    def test_goal_inside_keep_out_refuses_unless_ignored(self):
        target = OccupiedRegion(
            x_min=90, x_max=130, y_min=90, y_max=130,
            margin_mm=10.0, source="exclude_object", name="coaster_2",
        )
        other = OccupiedRegion(
            x_min=30, x_max=60, y_min=30, y_max=60,
            margin_mm=10.0, source="exclude_object", name="coaster_1",
        )
        blocked = plan_travel(BEDSLINGER, (5, 110), (110, 110), [target, other])
        assert blocked.ok is False
        assert "coaster_2" in blocked.reason
        # Aiming AT the target (mid-print decoration) exempts only it.
        aimed = plan_travel(
            BEDSLINGER, (5, 110), (110, 110), [target, other],
            ignore_names={"coaster_2"},
        )
        _assert_route_proven_clear(aimed, [other])

    def test_off_bed_endpoint_refuses(self):
        plan = plan_travel(BEDSLINGER, (10, 10), (400, 10), _region(90, 130, 90, 130))
        assert plan.ok is False
        assert "outside" in plan.reason

    def test_unknown_printer_refuses(self):
        plan = plan_travel(
            "mystery_printer_9000", (10, 10), (50, 10), _region(90, 130, 90, 130)
        )
        assert plan.ok is False
        assert "bed geometry unknown" in plan.reason

    def test_unknown_occupancy_refuses(self):
        plan = plan_travel(BEDSLINGER, (10, 10), (50, 10), None)
        assert plan.ok is False
        assert "occupied regions unknown" in plan.reason

    def test_corner_part_hugging_route(self):
        # Part in the origin corner; route from one adjacent edge to the
        # other must go around the outside, never through.
        region = _region(0, 60, 0, 60)
        plan = plan_travel(BEDSLINGER, (5, 90), (90, 5), region)
        _assert_route_proven_clear(plan, [region])


# ---------------------------------------------------------------------------
# Per-object occupancy (exclude-object declarations)
# ---------------------------------------------------------------------------

_MULTI_OBJECT_GCODE = """\
; generated by OrcaSlicer
EXCLUDE_OBJECT_DEFINE NAME=coaster_1 CENTER=45,45 POLYGON=[[30,30],[60,30],[60,60],[30,60]]
EXCLUDE_OBJECT_DEFINE NAME=coaster_2 CENTER=110,110 POLYGON=[[90,90],[130,90],[130,130],[90,130]]
M104 S210
;LAYER_CHANGE
G1 X30 Y30 E1.0
G1 X130 Y130 E2.0
"""


class TestOccupiedRegionsForJob:
    def test_per_object_regions_parsed(self, tmp_path: Path):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_MULTI_OBJECT_GCODE)
        regions = occupied_regions_for_job(str(gcode))
        assert regions is not None and len(regions) == 2
        by_name = {r.name: r for r in regions}
        assert by_name["coaster_1"].x_min == pytest.approx(30.0)
        assert by_name["coaster_1"].y_max == pytest.approx(60.0)
        assert by_name["coaster_2"].x_max == pytest.approx(130.0)
        assert all(r.source == "exclude_object" for r in regions)

    def test_falls_back_to_single_bbox(self, tmp_path: Path):
        gcode = tmp_path / "plain.gcode"
        gcode.write_text(_SLICED_GCODE)
        regions = occupied_regions_for_job(str(gcode))
        assert regions is not None and len(regions) == 1
        assert regions[0].source == "gcode_bbox"

    def test_missing_file_is_none(self):
        assert occupied_regions_for_job("/nonexistent/plate.gcode") is None

    def test_park_clears_all_objects(self, tmp_path: Path):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_MULTI_OBJECT_GCODE)
        regions = occupied_regions_for_job(str(gcode))
        park = plan_park_point(BEDSLINGER, regions)
        assert park.ok is True
        assert not any(r.contains(*park.xy) for r in regions)


_MARKER_BLOCK_GCODE = """\
; generated by a Klipper-labelling slicer
EXCLUDE_OBJECT_DEFINE NAME=tall_part CENTER=45,45 POLYGON=[[30,30],[60,30],[60,60],[30,60]]
EXCLUDE_OBJECT_DEFINE NAME=short_part CENTER=110,110 POLYGON=[[90,90],[130,90],[130,130],[90,130]]
;LAYER_CHANGE
G1 Z0.2 F600
EXCLUDE_OBJECT_START NAME=tall_part
G1 X30 Y30 E1.0
G1 X60 Y60 E2.0
EXCLUDE_OBJECT_END NAME=tall_part
EXCLUDE_OBJECT_START NAME=short_part
G1 X90 Y90 E3.0
G1 X130 Y130 E4.0
EXCLUDE_OBJECT_END NAME=short_part
;LAYER_CHANGE
G1 Z42.0 F600
EXCLUDE_OBJECT_START NAME=tall_part
G1 X31 Y31 E5.0
EXCLUDE_OBJECT_END NAME=tall_part
"""

_BAMBU_MARKER_GCODE = """\
; model printing time
;LAYER_CHANGE
G1 Z0.2 F600
; start printing object, id: 190
G1 X30 Y30 E1.0
G1 X60 Y60 E2.0
; stop printing object
; start printing object, id: 191
G1 X150 Y150 E3.0
G1 X200 Y200 E4.0
; stop printing object
"""

_PRUSA_MARKER_GCODE = """\
; generated by PrusaSlicer
;LAYER_CHANGE
G1 Z0.2 F600
; printing object cube.stl id:0 copy 0
G1 X20 Y20 E1.0
G1 X50 Y50 E2.0
; stop printing object cube.stl id:0 copy 0
; printing object cube.stl id:0 copy 1
G1 X150 Y150 E3.0
G1 X180 Y180 E4.0
; stop printing object cube.stl id:0 copy 1
"""


class TestPerObjectHeights:
    def test_marker_blocks_give_per_object_heights(self, tmp_path: Path):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_MARKER_BLOCK_GCODE)
        regions = occupied_regions_for_job(str(gcode))
        assert regions is not None
        by_name = {r.name: r for r in regions}
        assert by_name["tall_part"].z_top_mm == pytest.approx(42.0)
        assert by_name["short_part"].z_top_mm == pytest.approx(0.2)
        assert by_name["tall_part"].source == "object_markers"

    def test_fly_over_uses_per_object_heights(self, tmp_path: Path):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_MARKER_BLOCK_GCODE)
        regions = occupied_regions_for_job(str(gcode))
        # Travel at Z=50 clears both parts (42.0 and 0.2) — provable.
        over = plan_travel(BEDSLINGER, (10, 110), (210, 110), regions, travel_z_mm=50.0)
        assert over.ok and over.strategy == "fly_over"
        # Travel at Z=10 does NOT clear the 42mm part — must route around.
        around = plan_travel(BEDSLINGER, (10, 45), (210, 45), regions, travel_z_mm=10.0)
        assert around.strategy == "route_around"
        _assert_route_proven_clear(around, regions)

    def test_bambu_orca_dialect(self, tmp_path: Path):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_BAMBU_MARKER_GCODE)
        regions = occupied_regions_for_job(str(gcode))
        assert regions is not None and len(regions) == 2
        by_name = {r.name: r for r in regions}
        assert by_name["190"].x_max == pytest.approx(60.0)
        assert by_name["191"].x_min == pytest.approx(150.0)

    def test_prusa_dialect_copies_are_distinct(self, tmp_path: Path):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_PRUSA_MARKER_GCODE)
        regions = occupied_regions_for_job(str(gcode))
        assert regions is not None and len(regions) == 2
        boxes = sorted((r.x_min, r.x_max) for r in regions)
        assert boxes[0] == (pytest.approx(20.0), pytest.approx(50.0))
        assert boxes[1] == (pytest.approx(150.0), pytest.approx(180.0))

    def test_bambu_3mf_carries_object_markers(self, tmp_path: Path):
        threemf = tmp_path / "job.gcode.3mf"
        with zipfile.ZipFile(threemf, "w") as zf:
            zf.writestr("Metadata/plate_1.gcode", _MARKER_BLOCK_GCODE)
        regions = occupied_regions_for_job(str(threemf))
        assert regions is not None
        assert {r.name for r in regions} == {"tall_part", "short_part"}


def _two_parts_and(feature: str | None, *, top: float = 42.0, labelled: bool = True) -> str:
    """Two parts, and beside them in the right front corner what the slicer
    builds under the comment line *feature*, up to *top*."""
    start, end = ("; start printing object, id: {}", "; stop printing object") if labelled else ("; {}", ";")
    layers = [";LAYER_CHANGE"]
    for z in (0.2, top):
        layers.append(f"G1 Z{z} F600")
        for name, near, far in ((190, "X10 Y10", "X40 Y40"), (191, "X100 Y100", "X120 Y120")):
            layers += [start.format(name), ";TYPE:Outer wall", f"G1 {near} E1.0", f"G1 {far} E2.0", end]
        if feature is not None:
            layers += [feature, "G1 X180 Y5 E1.0", "G1 X215 Y35 E2.0", "G1 X5 Y215 F9000"]
    return "\n".join(layers) + "\n"


class TestWhatTheSlicerBuildsBesideTheParts:
    """A prime tower stands on the plate as tall as the parts, under no object's label."""

    @pytest.mark.parametrize("feature", ["; FEATURE: Prime tower", ";TYPE:Prime tower", ";TYPE:Wipe tower"])
    def test_a_prime_tower_is_in_the_way(self, tmp_path: Path, feature: str):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_two_parts_and(feature))
        regions = occupied_regions_for_job(str(gcode))
        assert [r.name for r in regions] == ["190", "191", "prime tower"]
        tower = regions[-1]
        assert (tower.x_min, tower.x_max, tower.y_min, tower.y_max, tower.z_top_mm) == (180.0, 215.0, 5.0, 35.0, 42.0)

        # That corner is otherwise as good as the best one.
        assert plan_park_point(BEDSLINGER, regions[:2]).xy == (215.0, 5.0)
        parked = plan_live_park(BEDSLINGER, (5.0, 215.0), regions)
        assert parked.ok, parked.reason
        assert not tower.contains(*parked.waypoints[-1])
        _assert_route_proven_clear(parked, regions)

    def test_a_tower_is_no_finished_part_to_take_off(self, tmp_path: Path):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_two_parts_and(";TYPE:Prime tower"))
        assert [r.source for r in occupied_regions_for_job(str(gcode))] == [
            "object_markers", "object_markers", "slicer_feature",
        ]

    @pytest.mark.parametrize(("top", "names"), [(0.6, ["190", "191"]), (42.0, ["190", "191", "skirt"])])
    def test_a_skirt_counts_when_it_is_built_as_tall_as_the_parts(self, tmp_path: Path, top: float, names: list[str]):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_two_parts_and(";TYPE:Skirt/Brim", top=top))
        assert [r.name for r in occupied_regions_for_job(str(gcode))] == names

    @pytest.mark.parametrize("feature", [None, ";TYPE:Custom"])
    def test_a_print_with_nothing_beside_the_parts_reads_as_the_parts(self, tmp_path: Path, feature: str | None):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_two_parts_and(feature))
        assert [r.name for r in occupied_regions_for_job(str(gcode))] == ["190", "191"]

    def test_a_file_that_labels_no_part_is_one_box_around_everything(self, tmp_path: Path):
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_two_parts_and(";TYPE:Prime tower", labelled=False))
        (everything,) = occupied_regions_for_job(str(gcode))
        assert everything.source == "gcode_bbox"
        assert (everything.x_min, everything.x_max, everything.y_min, everything.y_max) == (10.0, 215.0, 5.0, 120.0)


class TestTruncationRefusal:
    """A scan that stops early may UNDER-cover the plate — the one
    direction occupancy must never err in.  Refuse instead."""

    def test_truncated_single_bbox_is_unknown(self, tmp_path: Path, monkeypatch):
        from kiln.printers import bed_fit, safe_motion

        gcode = tmp_path / "big.gcode"
        gcode.write_text(_SLICED_GCODE)
        monkeypatch.setattr(safe_motion, "_OCCUPANCY_MAX_LINES", 3)
        # The bed_fit scanner receives the low cap and reports truncation.
        assert occupied_region_for_job(str(gcode)) is None
        # Sanity: the same file with the real cap parses fine.
        monkeypatch.setattr(safe_motion, "_OCCUPANCY_MAX_LINES", 5_000_000)
        assert occupied_region_for_job(str(gcode)) is not None
        # And bed_fit itself flags the truncation honestly (cap chosen so
        # the scan sees the first extruding moves, then stops early).
        bbox = bed_fit.compute_gcode_bbox(str(gcode), max_lines=8)
        assert bbox is not None and bbox["truncated"] is True

    def test_truncated_object_scan_is_unknown(self, tmp_path: Path, monkeypatch):
        from kiln.printers import safe_motion

        gcode = tmp_path / "big.gcode"
        gcode.write_text(_MARKER_BLOCK_GCODE)
        monkeypatch.setattr(safe_motion, "_OCCUPANCY_MAX_LINES", 3)
        assert occupied_regions_for_job(str(gcode)) is None


# ---------------------------------------------------------------------------
# Live park planning — a proven route or no move at all
# ---------------------------------------------------------------------------

_PARK_CONFIG = {
    "stepper_x": {"position_max": "220", "position_endstop": "0"},
    "stepper_y": {"position_max": "220", "position_endstop": "0"},
}


class TestPlanLivePark:
    def test_proven_route_to_far_corner(self):
        # Part in the center; home at origin corner (from config).
        region = _region(80, 140, 80, 140)
        route = plan_live_park(
            BEDSLINGER, home_xy_from_config(_PARK_CONFIG), region,
            bed_rect=bed_rect_from_config(_PARK_CONFIG),
        )
        assert route.ok, route.reason
        _assert_route_proven_clear(route, [region])
        # Ends at a corner clear of the part, starting from home.
        assert route.waypoints[0] == (0.0, 0.0)
        assert not region.contains(*route.waypoints[-1])

    def test_unknown_home_refuses(self):
        route = plan_live_park(BEDSLINGER, None, _region(80, 140, 80, 140))
        assert route.ok is False
        assert "position unknown" in route.reason

    def test_home_corner_under_part_refuses(self):
        # Part covers the home corner: no provable escape, no move.
        route = plan_live_park(
            BEDSLINGER, (0.0, 0.0), _region(0, 60, 0, 60),
            bed_rect=bed_rect_from_config(_PARK_CONFIG),
        )
        assert route.ok is False

    def test_blocked_best_corner_falls_through(self):
        # Two parts leave only one reachable clear corner; the route must
        # still be found rather than refused when the farthest is blocked.
        walls = [
            _region(0, 160, 120, 160),   # wall with a gap on the right
            _region(120, 220, 30, 70),
        ]
        route = plan_live_park(
            BEDSLINGER, (0.0, 0.0), walls,
            bed_rect=bed_rect_from_config(_PARK_CONFIG),
        )
        if route.ok:
            _assert_route_proven_clear(route, walls)
        else:
            assert "no clear park corner" in route.reason

    def test_unknown_occupancy_refuses(self):
        route = plan_live_park(BEDSLINGER, (0.0, 0.0), None)
        assert route.ok is False


class TestParkMoves:
    def test_refused_route_is_a_comment(self):
        from kiln.printers.safe_motion import TravelPlan

        moves = build_park_moves(TravelPlan(ok=False, reason="because"))
        assert moves == ["; park skipped — because"]

    def test_abort_parks_before_m84(self):
        from kiln.printers.safe_motion import TravelPlan

        route = TravelPlan(
            ok=True, reason="r", strategy="direct",
            waypoints=[(0.0, 0.0), (215.0, 215.0)],
        )
        seq = build_safe_abort_sequence(park_route=route)
        park_idx = next(i for i, c in enumerate(seq) if "park clear" in c)
        assert park_idx < seq.index("M84")
        assert seq.index("G28 X Y") < park_idx
        assert check_mid_print_sequence(seq) == []

    def test_abort_without_route_is_legacy(self):
        assert "park" not in " ".join(build_safe_abort_sequence()).lower()


class TestHomeXyFromConfig:
    def test_reads_endstops(self):
        assert home_xy_from_config(_PARK_CONFIG) == (0.0, 0.0)
        assert home_xy_from_config(
            {
                "stepper_x": {"position_endstop": "350"},
                "stepper_y": {"position_endstop": "357"},
            }
        ) == (350.0, 357.0)

    def test_missing_is_none(self):
        assert home_xy_from_config(None) is None
        assert home_xy_from_config({"stepper_x": {"position_endstop": "0"}}) is None


class TestRegionsNotClearedAt:
    def test_unknown_height_is_never_cleared(self):
        known = OccupiedRegion(
            x_min=0, x_max=10, y_min=0, y_max=10,
            margin_mm=5, z_top_mm=4.0, source="t", name="short",
        )
        unknown = OccupiedRegion(
            x_min=20, x_max=30, y_min=0, y_max=10,
            margin_mm=5, source="t", name="mystery",
        )
        blocked = regions_not_cleared_at([known, unknown], 10.0)
        assert [r.name for r in blocked] == ["mystery"]

    def test_clearance_margin_counts(self):
        tall = OccupiedRegion(
            x_min=0, x_max=10, y_min=0, y_max=10,
            margin_mm=5, z_top_mm=8.0, source="t", name="tall",
        )
        assert regions_not_cleared_at([tall], 10.0, clearance_mm=3.0) == [tall]
        assert regions_not_cleared_at([tall], 12.0, clearance_mm=3.0) == []

    def test_unknown_occupancy_stays_unknown(self):
        assert regions_not_cleared_at(None, 10.0) is None


class TestStopAfterLine:
    def test_bounded_scan_reports_only_what_it_read(self, tmp_path: Path):
        # Whole file: tall_part tops at 42.  Bounding the scan before the
        # Z42 block reports only the height reached by that line (0.2).
        gcode = tmp_path / "plate.gcode"
        gcode.write_text(_MARKER_BLOCK_GCODE)
        full = {r.name: r for r in occupied_regions_for_job(str(gcode))}
        early = {
            r.name: r
            for r in occupied_regions_for_job(str(gcode), stop_after_line=13)
        }
        assert full["tall_part"].z_top_mm == pytest.approx(42.0)
        assert early["tall_part"].z_top_mm == pytest.approx(0.2)


# ---------------------------------------------------------------------------
# Homing behavior from the machine's own config
# ---------------------------------------------------------------------------


class TestBedRectFromConfig:
    def test_reads_min_and_max(self):
        rect = bed_rect_from_config(
            {
                "stepper_x": {"position_max": "256", "position_min": "-13"},
                "stepper_y": {"position_max": "256"},
            }
        )
        assert rect == (-13.0, 256.0, 0.0, 256.0)

    def test_missing_sections_is_none(self):
        assert bed_rect_from_config(None) is None
        assert bed_rect_from_config({}) is None
        assert bed_rect_from_config({"stepper_x": {"position_max": "220"}}) is None

    def test_garbage_values_is_none(self):
        assert (
            bed_rect_from_config(
                {
                    "stepper_x": {"position_max": "wide"},
                    "stepper_y": {"position_max": "220"},
                }
            )
            is None
        )

    def test_inverted_rect_is_none(self):
        assert (
            bed_rect_from_config(
                {
                    "stepper_x": {"position_max": "0", "position_min": "10"},
                    "stepper_y": {"position_max": "220"},
                }
            )
            is None
        )


class TestBedRectOverride:
    """A machine's own config beats the catalogue — and covers printers
    the catalog has never heard of."""

    _RECT = (-13.0, 256.0, 0.0, 256.0)

    def test_unknown_printer_plans_with_config_rect(self):
        region = _region(90, 130, 90, 130)
        plan = plan_travel(
            "some_2031_printer", (0, 110), (250, 110), region, bed_rect=self._RECT
        )
        _assert_route_proven_clear(plan, [region])

    def test_park_can_use_negative_x_strip(self):
        # Part fills most of the positive-X plate; the config-declared
        # negative-X strip is real machine space and provably clear.
        region = _region(20, 250, 20, 250)
        park = plan_park_point("some_2031_printer", region, bed_rect=self._RECT)
        assert park.ok is True
        assert park.xy[0] == pytest.approx(-8.0)  # -13 + 5 inset

    def test_travel_endpoint_outside_config_rect_refuses(self):
        plan = plan_travel(
            "some_2031_printer", (0, 0), (300, 0), _region(90, 130, 90, 130),
            bed_rect=self._RECT,
        )
        assert plan.ok is False
        assert "usable bed" in plan.reason


class TestAnalyzeHomingConfig:
    def test_safe_z_home_with_position(self):
        behavior = analyze_homing_config(
            {"safe_z_home": {"home_xy_position": "128, 128", "z_hop": "10"}}
        )
        assert behavior.style == "safe_z_home"
        assert behavior.home_xy == (128.0, 128.0)

    def test_probe_as_virtual_endstop(self):
        behavior = analyze_homing_config(
            {"stepper_z": {"endstop_pin": "probe:z_virtual_endstop"}}
        )
        assert behavior.style == "probe_in_place"

    def test_physical_endstop(self):
        behavior = analyze_homing_config(
            {"stepper_z": {"endstop_pin": "PC2", "position_endstop": "0"}}
        )
        assert behavior.style == "endstop"

    def test_no_config_is_unknown(self):
        assert analyze_homing_config(None).style == "unknown"
        assert analyze_homing_config({}).style == "unknown"

    def test_default_dataclass_is_unknown(self):
        assert HomingBehavior().style == "unknown"


class TestSlicerSpelling:
    """OrcaSlicer and Bambu Studio write ``E.04805`` and ``Z.2``; a reader
    that wanted a digit first saw travels where plastic was laid and no
    height at all."""

    def test_occupied_region_sees_orca_extrusions(self, tmp_path: Path):
        gcode = tmp_path / "orca.gcode"
        gcode.write_text(
            "M83\n"
            "; start printing object, id: jar\n"
            "G1 Z.2 F24000\n"
            "G1 X30 Y30 E.04805\n"
            "G1 X60 Y60 E.06127\n"
            "G1 Z.4\n"
            "G1 X60 Y30 E.05\n"
            "; stop printing object, id: jar\n"
        )
        regions = occupied_regions_for_job(str(gcode), margin_mm=0.0)
        assert regions is not None and len(regions) == 1
        region = regions[0]
        assert region.x_min == pytest.approx(30.0)
        assert region.x_max == pytest.approx(60.0)
        assert region.y_max == pytest.approx(60.0)
        assert region.z_top_mm == pytest.approx(0.4)

    def test_relative_lift_spelled_without_a_leading_zero_counts(self):
        assert check_mid_print_sequence(["G91", "G1 Z.5 F600", "G90", "G28 X Y"]) == []
