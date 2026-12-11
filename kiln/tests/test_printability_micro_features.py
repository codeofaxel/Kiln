"""Regression tests: self-supporting micro-features must not lower the printability grade.

Narrow recess ceilings, thread reliefs, flange lips and thin rims must not
lower the grade of Kiln's own ``threaded_jar`` template.  These tests pin
that with synthetic meshes, no OpenSCAD needed.
"""

from __future__ import annotations

import math
import os
import struct

import pytest

from kiln import printability as P
from kiln.printability import analyze_printability

# ---------------------------------------------------------------------------
# Mesh builders
# ---------------------------------------------------------------------------


def _make_binary_stl(triangles: list[tuple]) -> bytes:
    out = bytearray(b"\x00" * 80)
    out += struct.pack("<I", len(triangles))
    for tri in triangles:
        out += struct.pack("<fff", 0.0, 0.0, 0.0)
        for v in tri:
            out += struct.pack("<fff", *v)
        out += struct.pack("<H", 0)
    return bytes(out)


def _write_stl(tmpdir, name: str, triangles: list[tuple]) -> str:
    path = os.path.join(str(tmpdir), name)
    with open(path, "wb") as fh:
        fh.write(_make_binary_stl(triangles))
    return path


def _hollow_cylinder_triangles(
    *,
    outer_r: float = 27.5,
    wall: float = 2.4,
    height: float = 55.0,
    segments: int = 48,
) -> list[tuple]:
    """Open-top hollow cylinder (a plain jar body): outer wall, inner
    wall, solid floor, flat rim."""
    inner_r = outer_r - wall
    floor = wall
    tris: list[tuple] = []

    def ring(r: float, z: float) -> list[tuple[float, float, float]]:
        return [
            (r * math.cos(2 * math.pi * i / segments),
             r * math.sin(2 * math.pi * i / segments), z)
            for i in range(segments)
        ]

    ob, ot = ring(outer_r, 0.0), ring(outer_r, height)
    ib, it = ring(inner_r, floor), ring(inner_r, height)
    ctr_bottom = (0.0, 0.0, 0.0)
    ctr_floor = (0.0, 0.0, floor)
    for i in range(segments):
        j = (i + 1) % segments
        # outer wall (outward)
        tris.append((ob[i], ob[j], ot[j]))
        tris.append((ob[i], ot[j], ot[i]))
        # inner wall (inward)
        tris.append((ib[i], it[j], ib[j]))
        tris.append((ib[i], it[i], it[j]))
        # bottom disc (down)
        tris.append((ctr_bottom, ob[j], ob[i]))
        # floor top disc (up)
        tris.append((ctr_floor, ib[i], ib[j]))
        # rim annulus (up)
        tris.append((ot[i], ot[j], it[j]))
        tris.append((ot[i], it[j], it[i]))
    return tris


def _extruded_profile_triangles(
    profile: list[tuple[float, float]],
    cap_triangles: list[tuple[int, int, int]],
    depth: float = 12.0,
) -> list[tuple]:
    """Extrude a closed 2D XZ profile along +Y with pre-triangulated
    caps.  ``profile`` is counter-clockwise viewed from -Y."""
    front = [(x, 0.0, z) for x, z in profile]
    back = [(x, depth, z) for x, z in profile]
    tris: list[tuple] = []
    n = len(profile)
    for i in range(n):
        j = (i + 1) % n
        tris.append((front[i], front[j], back[j]))
        tris.append((front[i], back[j], back[i]))
    for a, b, c in cap_triangles:
        tris.append((front[a], front[c], front[b]))
        tris.append((back[a], back[b], back[c]))
    return tris


# 2 mm-thick, 30 mm-tall wall with a 1 mm bump protruding at z 15–17:
# the bump's flat 1 mm underside is a classic self-supporting flange lip.
_BUMP_WALL_PROFILE = [
    (0.0, 0.0), (2.0, 0.0), (2.0, 15.0), (3.0, 15.0),
    (3.0, 17.0), (2.0, 17.0), (2.0, 30.0), (0.0, 30.0),
]
_BUMP_WALL_CAPS = [
    (0, 1, 2), (0, 2, 6), (0, 6, 7), (2, 3, 4), (2, 4, 5),
]

# Same wall with a 1 mm-deep pocket (recess) at z 15–17 instead — the
# debossed-logo case.  The pocket ceiling at z=17 spans 1 mm radially
# but the full extrusion depth tangentially.
_POCKET_WALL_PROFILE = [
    (0.0, 0.0), (2.0, 0.0), (2.0, 15.0), (1.0, 15.0),
    (1.0, 17.0), (2.0, 17.0), (2.0, 30.0), (0.0, 30.0),
]
_POCKET_WALL_CAPS = [
    (0, 1, 2), (0, 2, 3), (0, 3, 4), (0, 4, 5), (0, 5, 6), (0, 6, 7),
]

# 6 mm-wide, 20 mm-tall wall with a 1 mm-wide, 3 mm-tall spike on top —
# the cross-section collapses 6:1 at z=20 with only the spike above.
_SPIKE_TOP_PROFILE = [
    (0.0, 0.0), (6.0, 0.0), (6.0, 20.0), (4.0, 20.0),
    (4.0, 23.0), (3.0, 23.0), (3.0, 20.0), (0.0, 20.0),
]
_SPIKE_TOP_CAPS = [
    (0, 1, 2), (0, 2, 7), (7, 2, 3), (7, 3, 6), (3, 4, 5), (3, 5, 6),
]


def _box_triangles(
    x0: float, y0: float, z0: float,
    x1: float, y1: float, z1: float,
) -> list[tuple]:
    v = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    faces = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
        (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
    ]
    return [(v[a], v[b], v[c]) for a, b, c in faces]


# ---------------------------------------------------------------------------
# The headline regression: trivially printable parts are not graded F.
# ---------------------------------------------------------------------------


class TestPlainHollowCylinder:
    def test_not_graded_f(self, tmp_path):
        """A plain open-top hollow cylinder (the threaded_jar body minus the
        thread) must grade well.
        """
        p = _write_stl(tmp_path, "cylinder.stl", _hollow_cylinder_triangles())
        r = analyze_printability(p, material="pla")
        assert r.grade != "F"
        assert r.printable
        assert r.score >= 80, (
            f"plain hollow cylinder scored {r.score} ({r.grade}); "
            f"recommendations: {r.recommendations}"
        )
        assert not r.overhangs.needs_supports
        assert not r.bridging.needs_supports_for_bridges


class TestSelfSupportingMicroFeatures:
    def test_flange_lip_is_not_a_support_case(self, tmp_path):
        """A 1 mm bump on a wall has a flat underside, but it closes by
        lateral reach from the wall below — no supports, no deduction."""
        p = _write_stl(
            tmp_path, "bump.stl",
            _extruded_profile_triangles(_BUMP_WALL_PROFILE, _BUMP_WALL_CAPS),
        )
        r = analyze_printability(p, material="pla")
        assert not r.overhangs.needs_supports
        assert not r.bridging.needs_supports_for_bridges
        # What its blocks charged; a check the report names for another
        # reason holds the score apart from them (``check_deduction``).
        assert r.score - r.check_deduction >= 80

    def test_recess_ceiling_reports_depth_not_length(self, tmp_path):
        """A 1 mm-deep pocket in a wall (a debossed logo) has a ceiling 12 mm
        long but only 1 mm deep; its span is the pocket depth, so it must not
        count as a long bridge.
        """
        p = _write_stl(
            tmp_path, "pocket.stl",
            _extruded_profile_triangles(
                _POCKET_WALL_PROFILE, _POCKET_WALL_CAPS,
            ),
        )
        r = analyze_printability(p, material="pla")
        assert r.bridging.bridge_count > 0  # the ceiling IS detected
        assert r.bridging.max_bridge_length_mm < 5.0, (
            f"recess ceiling measured {r.bridging.max_bridge_length_mm} mm "
            f"— bbox-length regression?"
        )
        assert not r.bridging.needs_supports_for_bridges
        assert not r.overhangs.needs_supports

    def test_feature_flush_on_floor_is_supported(self, tmp_path):
        """A boolean seam: a block starting a hair above a floor slab is
        topologically unanchored but rests on solid material — printable
        as an ordinary layer bond."""
        tris = _box_triangles(0, 0, 0, 20, 20, 2)
        tris += _box_triangles(8, 8, 2.05, 11, 11, 5)
        p = _write_stl(tmp_path, "flush.stl", tris)
        r = analyze_printability(p, material="pla")
        assert not r.bridging.needs_supports_for_bridges
        assert not r.overhangs.needs_supports

    def test_floating_island_still_flagged(self, tmp_path):
        """Counterpart to the flush-on-floor case: the same block
        floating mid-air with nothing below must keep its support
        verdict — the exemption must not swallow genuine islands."""
        tris = _box_triangles(0, 0, 0, 20, 20, 2)
        tris += _box_triangles(8, 8, 10.0, 11, 11, 13)
        p = _write_stl(tmp_path, "island.stl", tris)
        r = analyze_printability(p, material="pla")
        assert r.bridging.needs_supports_for_bridges
        assert r.overhangs.needs_supports


class TestThermalSignificanceFloor:
    def test_spike_rim_is_not_critical(self, tmp_path):
        """A thin decorative spike atop a wall collapses the cross-section 6:1
        with only a sliver of print above the step; it must not be graded
        critical.
        """
        p = _write_stl(
            tmp_path, "spike.stl",
            _extruded_profile_triangles(
                _SPIKE_TOP_PROFILE, _SPIKE_TOP_CAPS,
            ),
        )
        r = analyze_printability(p, material="pla")
        assert r.thermal_stress is not None
        assert r.thermal_stress.risk_level in ("low", "moderate")
        assert r.thermal_stress.score_deduction == 0


class TestThreadedJarTemplate:
    """The template itself: a real swept helical thread on both parts."""

    def _template(self):
        import json
        from pathlib import Path
        data = Path(__file__).parent.parent / "src" / "kiln" / "data"
        return json.loads(
            (data / "design_templates.json").read_text()
        )["threaded_jar"]

    def test_swept_thread_replaces_cone_string(self):
        scad = self._template()["scad_template"]
        assert "helical_thread" in scad
        # The cone-string signature: pointed cylinders (d2=0) stacked
        # along the helix.
        assert "d2=0" not in scad.replace(" ", "")

    def test_lid_gets_internal_thread(self):
        scad = self._template()["scad_template"]
        lid_body = scad.split("module lid()")[1]
        assert "helical_thread" in lid_body

    def test_thread_stays_flush_with_body(self):
        """The sweep is inset so max Z equals the body height."""
        scad = self._template()["scad_template"]
        assert "length - 2 * half" in scad


def _plate_with_post_triangles(pw, pd, pt, post_w, post_d, post_h):
    """One closed mesh: a plate with a centered rectangular post on
    top.  The plate top is a proper annulus around the post footprint,
    so there are no internal faces."""
    x0, y0 = (pw - post_w) / 2, (pd - post_d) / 2
    x1, y1 = x0 + post_w, y0 + post_d
    zt, zp = pt, pt + post_h
    tris = []

    def quad(a, b, c, e):
        tris.append((a, b, c))
        tris.append((a, c, e))

    # plate bottom (down)
    quad((0, 0, 0), (0, pd, 0), (pw, pd, 0), (pw, 0, 0))
    # plate sides
    quad((0, 0, 0), (pw, 0, 0), (pw, 0, zt), (0, 0, zt))
    quad((pw, 0, 0), (pw, pd, 0), (pw, pd, zt), (pw, 0, zt))
    quad((pw, pd, 0), (0, pd, 0), (0, pd, zt), (pw, pd, zt))
    quad((0, pd, 0), (0, 0, 0), (0, 0, zt), (0, pd, zt))
    # plate top: annulus strips around the post footprint (up)
    quad((0, 0, zt), (pw, 0, zt), (pw, y0, zt), (0, y0, zt))
    quad((0, y1, zt), (pw, y1, zt), (pw, pd, zt), (0, pd, zt))
    quad((0, y0, zt), (x0, y0, zt), (x0, y1, zt), (0, y1, zt))
    quad((x1, y0, zt), (pw, y0, zt), (pw, y1, zt), (x1, y1, zt))
    # post sides
    quad((x0, y0, zt), (x1, y0, zt), (x1, y0, zp), (x0, y0, zp))
    quad((x1, y0, zt), (x1, y1, zt), (x1, y1, zp), (x1, y0, zp))
    quad((x1, y1, zt), (x0, y1, zt), (x0, y1, zp), (x1, y1, zp))
    quad((x0, y1, zt), (x0, y0, zt), (x0, y0, zp), (x0, y1, zp))
    # post top (up)
    quad((x0, y0, zp), (x1, y0, zp), (x1, y1, zp), (x0, y1, zp))
    return tris


class TestMembraneArtifacts:
    """Zero-thickness membrane pairs (exactly-coincident stacked solids
    OpenSCAD failed to fuse) must not read as interior ceilings.
    """

    def test_membrane_pair_changes_nothing(self, tmp_path):
        box = _box_triangles(0, 0, 0, 30, 20, 10)
        quad = [(5.0, 5.0, 5.0), (25.0, 5.0, 5.0),
                (25.0, 15.0, 5.0), (5.0, 15.0, 5.0)]
        membrane = [
            (quad[0], quad[1], quad[2]), (quad[0], quad[2], quad[3]),
            (quad[0], quad[2], quad[1]), (quad[0], quad[3], quad[2]),
        ]
        clean = analyze_printability(
            _write_stl(tmp_path, "clean.stl", box), material="pla")
        dirty = analyze_printability(
            _write_stl(tmp_path, "dirty.stl", box + membrane),
            material="pla")
        assert dirty.score == clean.score
        assert (dirty.overhangs.overhang_triangle_count
                == clean.overhangs.overhang_triangle_count)
        assert dirty.triangle_count == clean.triangle_count

    def test_real_geometry_keeps_all_faces(self, tmp_path):
        box = _box_triangles(0, 0, 0, 30, 20, 10)
        r = analyze_printability(
            _write_stl(tmp_path, "box.stl", box), material="pla")
        assert r.triangle_count == 12


def _with_level_rules(monkeypatch, rules):
    """Hand *rules* to the thermal check the way a judgment block does."""
    block = {**P._THERMAL_STRESS_PUBLIC_DEFAULTS, "level_shift_rules": rules}
    monkeypatch.setattr(
        "kiln.design_intelligence.load_pro_overlay_or_empty",
        lambda kind: {"thermal_stress": block} if kind == "printability_judgment" else {},
    )


def _thick_section_rule(shift, *, at_least=10.0):
    """A rule for these tests: a section this thick moves the level."""
    return {
        "when": [{"metric": "section_thickness_mm", "operator": ">=", "threshold": at_least}],
        "section": {"band_mm": 5.0, "wall_normal_max": 0.5},
        "shift": shift,
    }


class TestThermalLevelRules:
    """The thermal level can be moved by rules a judgment block supplies.
    The public floor supplies none, so its level stands."""

    _POST = (120, 80, 5, 12, 12, 30)
    _FIN = (120, 80, 5, 1.6, 30, 12)

    def _level(self, tmp_path, shape, name):
        tris = _plate_with_post_triangles(*shape)
        return analyze_printability(_write_stl(tmp_path, name, tris), material="pla").thermal_stress

    def test_the_public_floor_has_no_rules(self):
        assert "level_shift_rules" not in P._THERMAL_STRESS_PUBLIC_DEFAULTS

    def test_with_no_rules_the_level_stands(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "_material_stress_factor", lambda material: 1.0)
        assert self._level(tmp_path, self._POST, "post.stl").risk_level == "critical"

    def test_a_rule_that_holds_moves_the_level_by_its_steps(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "_material_stress_factor", lambda material: 1.0)
        _with_level_rules(monkeypatch, [_thick_section_rule(-2)])
        eased = self._level(tmp_path, self._POST, "post.stl")
        assert eased.risk_level == "moderate"
        assert eased.score_deduction == -5

    def test_a_rule_that_does_not_hold_changes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "_material_stress_factor", lambda material: 1.0)
        _with_level_rules(monkeypatch, [_thick_section_rule(-2)])
        assert self._level(tmp_path, self._FIN, "fin.stl").risk_level == "critical"

    def test_the_first_rule_that_holds_wins(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "_material_stress_factor", lambda material: 1.0)
        _with_level_rules(monkeypatch, [_thick_section_rule(-1), _thick_section_rule(-3)])
        assert self._level(tmp_path, self._POST, "post.stl").risk_level == "high"

    def test_a_level_never_leaves_the_scale(self, tmp_path, monkeypatch):
        monkeypatch.setattr(P, "_material_stress_factor", lambda material: 1.0)
        _with_level_rules(monkeypatch, [_thick_section_rule(-9)])
        assert self._level(tmp_path, self._POST, "post.stl").risk_level == "low"

    def test_a_condition_can_read_the_materials_factor(self, tmp_path, monkeypatch):
        rule = _thick_section_rule(-2)
        rule["when"].append({"metric": "material_stress_factor", "operator": "<=", "threshold": 0.5})
        _with_level_rules(monkeypatch, [rule])
        monkeypatch.setattr(P, "_material_stress_factor", lambda material: 1.0)
        assert self._level(tmp_path, self._POST, "a.stl").risk_level == "critical"
        # At a factor the rule accepts, the level is worked out from a
        # smaller figure first, then moved.
        monkeypatch.setattr(P, "_material_stress_factor", lambda material: 0.5)
        unmoved = P._shift_risk_level([], "high", triangles=[], stress_zones=[], stress_factor=0.5)
        assert unmoved == "high"
        with_rule = self._level(tmp_path, self._POST, "b.stl").risk_level
        _with_level_rules(monkeypatch, [])
        without_rule = self._level(tmp_path, self._POST, "c.stl").risk_level
        order = ("low", "moderate", "high", "critical")
        assert order.index(with_rule) == max(0, order.index(without_rule) - 2)
        assert with_rule != without_rule

    @pytest.mark.parametrize("broken", [
        {"shift": -2},
        {"when": [], "shift": -2},
        {"when": [{"metric": "section_thickness_mm", "operator": ">=", "threshold": 1.0}], "shift": -2},
        {"when": [{"metric": "no_such_metric", "operator": ">=", "threshold": 1.0}], "shift": -2},
        {"when": [{"metric": "risk_level", "operator": "!=", "threshold": "low"}], "shift": "far"},
        "not a rule",
    ])
    def test_a_rule_that_cannot_be_read_is_skipped(self, tmp_path, monkeypatch, broken):
        monkeypatch.setattr(P, "_material_stress_factor", lambda material: 1.0)
        _with_level_rules(monkeypatch, [broken])
        assert self._level(tmp_path, self._POST, "post.stl").risk_level == "critical"


def _plate_with_bottom_recess_triangles(pw, pd, pt, rw, rd, depth):
    """One closed mesh: a plate with a centered rectangular recess in
    its UNDERSIDE (ceiling at z=depth), like a bottom QR pocket."""
    x0, y0 = (pw - rw) / 2, (pd - rd) / 2
    x1, y1 = x0 + rw, y0 + rd
    tris = []

    def quad(a, b, c, e):
        tris.append((a, b, c))
        tris.append((a, c, e))

    # bottom annulus around the recess (down)
    quad((0, 0, 0), (0, y0, 0), (pw, y0, 0), (pw, 0, 0))
    quad((0, y1, 0), (0, pd, 0), (pw, pd, 0), (pw, y1, 0))
    quad((0, y0, 0), (0, y1, 0), (x0, y1, 0), (x0, y0, 0))
    quad((x1, y0, 0), (x1, y1, 0), (pw, y1, 0), (pw, y0, 0))
    # recess walls
    quad((x0, y0, 0), (x0, y0, depth), (x1, y0, depth), (x1, y0, 0))
    quad((x1, y0, 0), (x1, y0, depth), (x1, y1, depth), (x1, y1, 0))
    quad((x1, y1, 0), (x1, y1, depth), (x0, y1, depth), (x0, y1, 0))
    quad((x0, y1, 0), (x0, y1, depth), (x0, y0, depth), (x0, y0, 0))
    # recess ceiling (down)
    quad((x0, y0, depth), (x0, y1, depth), (x1, y1, depth), (x1, y0, depth))
    # plate top (up)
    quad((0, 0, pt), (pw, 0, pt), (pw, pd, pt), (0, pd, pt))
    # plate sides
    quad((0, 0, 0), (pw, 0, 0), (pw, 0, pt), (0, 0, pt))
    quad((pw, 0, 0), (pw, pd, 0), (pw, pd, pt), (pw, 0, pt))
    quad((pw, pd, 0), (0, pd, 0), (0, pd, pt), (pw, pd, pt))
    quad((0, pd, 0), (0, 0, 0), (0, 0, pt), (0, pd, pt))
    return tris


class TestBedProximateCeilings:
    """A wide ceiling a hair above the bed (a bottom QR pocket) is exempt
    from the support verdict.  The exemption must NOT reach ceilings with
    real air under them.
    """

    def test_bottom_pocket_is_exempt(self, tmp_path):
        tris = _plate_with_bottom_recess_triangles(60, 60, 4, 40, 40, 0.5)
        r = analyze_printability(
            _write_stl(tmp_path, "pocket.stl", tris), material="pla")
        assert not r.bridging.needs_supports_for_bridges
        assert not r.overhangs.needs_supports
        # the span itself still reports honestly
        assert r.bridging.max_bridge_length_mm > 30

    def test_elevated_ceiling_keeps_its_verdict(self, tmp_path):
        tris = _plate_with_bottom_recess_triangles(60, 60, 8, 40, 40, 5.0)
        r = analyze_printability(
            _write_stl(tmp_path, "cavity.stl", tris), material="pla")
        assert r.bridging.needs_supports_for_bridges


def _leaning_column_triangles(lean_deg=51.34, w=10.0, h=12.0, depth=12.0):
    """Closed parallelogram column leaning +X: its right face is a
    genuine sloped free-air overhang at ``lean_deg`` from vertical."""
    dx = h * math.tan(math.radians(lean_deg))
    profile = [(0.0, 0.0), (w, 0.0), (w + dx, h), (dx, h)]
    caps = [(0, 1, 2), (0, 2, 3)]
    return _extruded_profile_triangles(profile, caps, depth=depth)


class TestFreeAirMetrics:
    """max_free_air_span_mm / max_free_air_overhang_deg exclude what is
    exempt by mechanism (solid below, bed-proximate) and, for the angle,
    flat bridge decks; the raw fields keep reporting everything.
    """

    def test_bottom_pocket_reports_raw_but_zero_free_air(self, tmp_path):
        tris = _plate_with_bottom_recess_triangles(60, 60, 4, 40, 40, 0.5)
        r = analyze_printability(
            _write_stl(tmp_path, "p.stl", tris), material="pla")
        assert r.bridging.max_bridge_length_mm > 30       # honest
        assert r.bridging.max_free_air_span_mm == 0.0     # exempt
        assert r.overhangs.max_free_air_overhang_deg < 45

    def test_elevated_cavity_is_free_air(self, tmp_path):
        tris = _plate_with_bottom_recess_triangles(60, 60, 8, 40, 40, 5.0)
        r = analyze_printability(
            _write_stl(tmp_path, "c.stl", tris), material="pla")
        assert r.bridging.max_free_air_span_mm > 30

    def test_short_bridge_stays_free_air(self, tmp_path):
        """A 7 mm elevated free-air bridge clears the public 10 mm rule (no
        supports verdict) but MUST stay visible in the free-air span, which
        per-material limits read.
        """
        tris = _plate_with_bottom_recess_triangles(30, 30, 8, 7, 7, 5.0)
        r = analyze_printability(
            _write_stl(tmp_path, "s.stl", tris), material="pla")
        assert not r.bridging.needs_supports_for_bridges
        assert 5.0 < r.bridging.max_free_air_span_mm <= 10.0

    def test_flush_seam_is_not_free_air(self, tmp_path):
        """Boolean seam resting on solid material: exempt by
        mechanism, so no free-air span either."""
        tris = _box_triangles(0, 0, 0, 20, 20, 2)
        tris += _box_triangles(8, 8, 2.05, 11, 11, 5)
        r = analyze_printability(
            _write_stl(tmp_path, "f.stl", tris), material="pla")
        assert r.bridging.max_free_air_span_mm < 1.0

    def test_sloped_wall_angle_is_free_air(self, tmp_path):
        """A genuinely leaning wall reports its true angle in the
        free-air field — including angles below the 45-degree public
        threshold, which TPU-class limits need to see."""
        tris = _leaning_column_triangles(lean_deg=51.34)
        r = analyze_printability(
            _write_stl(tmp_path, "l.stl", tris), material="pla")
        assert 48 < r.overhangs.max_free_air_overhang_deg < 55

    def test_tabletop_deck_is_span_domain_not_angle_domain(self, tmp_path):
        """A wide flat ceiling is judged by its span; it must not
        push the free-air ANGLE to 90 the way the raw field does."""
        tris = _plate_with_bottom_recess_triangles(60, 60, 8, 40, 40, 5.0)
        r = analyze_printability(
            _write_stl(tmp_path, "t.stl", tris), material="pla")
        assert r.overhangs.max_overhang_angle >= 89.0
        assert r.overhangs.max_free_air_overhang_deg < 45
