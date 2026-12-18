"""A part that needs supports is charged for it once.

A part that needs supports is charged for that once, not again under a
related heading.  Every other charge is unchanged, and no part scores lower.
"""

from __future__ import annotations

import sys

import numpy as np
import pytest

trimesh = pytest.importorskip("trimesh")

#: The blocks a part's need for supports is charged under.
_SUPPORT_TERMS = ("overhangs", "bridging", "supports")

#: The floor each part below must score at or above on the public path.
_BEFORE = {
    "block": 100, "mushroom_x0": 26, "mushroom_x4": 22, "t_shape": 54, "sphere": 58,
    "bridge_part": 68, "chamfer_45": 70, "tab_3mm": 100, "cantilever": 49, "column": 84,
    "abs_plate": 77,
}


@pytest.fixture(autouse=True)
def stands(monkeypatch):
    """Kiln's servers' answer to whether each part stays put on the plate:
    yes, unless said otherwise here or by a test (``stands.say``)."""
    from tests import _stands_answers as answers

    served = answers.ByFile(monkeypatch)
    served.say_named("column", answers.LIKELY)
    return served


def _block_kiln_pro(monkeypatch) -> None:
    """The public score: no paid package in reach, its submodules included."""
    for name in [n for n in sys.modules if n == "kiln_pro" or n.startswith("kiln_pro.")]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "kiln_pro", None)


def _box(lo, hi):
    b = trimesh.creation.box(extents=np.subtract(hi, lo))
    b.apply_translation(np.add(lo, hi) / 2.0)
    return b


def _mushroom(subdivisions: int):
    """An 80 mm cap on a 3 mm stem, the cap's mesh split *subdivisions* times."""
    cap = _box((-40, -40, 25), (40, 40, 27))
    for _ in range(subdivisions):
        cap = cap.subdivide()
    return trimesh.util.concatenate([_box((-1.5, -1.5, 0), (1.5, 1.5, 25)), cap])


def _chamfered_block():
    """A 20 x 20 x 10 block with a 2 mm, 45-degree chamfer round its base,
    built face by face: a convex hull needs scipy, which Kiln does not
    install, and a module that cannot build its parts collects nothing."""
    rings = ((0, 8), (2, 10), (10, 10))  # (height, half-width) of each square
    square = ((-1, -1), (1, -1), (1, 1), (-1, 1))  # counter-clockwise from above
    vertices = [(sx * h, sy * h, z) for z, h in rings for sx, sy in square]
    top = 4 * (len(rings) - 1)
    faces = [(0, 3, 2), (0, 2, 1), (top, top + 1, top + 2), (top, top + 2, top + 3)]
    for ring in range(len(rings) - 1):
        lo, hi = 4 * ring, 4 * (ring + 1)
        for i in range(4):
            j = (i + 1) % 4
            faces += [(lo + i, lo + j, hi + j), (lo + i, hi + j, hi + i)]
    return trimesh.Trimesh(vertices=np.array(vertices, dtype=float), faces=faces)


def _parts() -> dict[str, tuple[object, str]]:
    sphere = trimesh.creation.icosphere(subdivisions=3, radius=15)
    sphere.apply_translation((0, 0, -sphere.bounds[0][2]))
    chamfer = _chamfered_block()
    chamfer.apply_translation((10, 10, 0))
    column = trimesh.creation.cylinder(radius=3, height=60, sections=48)
    column.apply_translation([120, 120, 30])
    return {
        "block": (_box((0, 0, 0), (20, 20, 10)), "pla"),
        "mushroom_x0": (_mushroom(0), "pla"),
        "mushroom_x4": (_mushroom(4), "pla"),
        # A 40 x 10 x 10 bar on a 10 x 10 x 20 post.
        "t_shape": (trimesh.util.concatenate([_box((15, 0, 0), (25, 10, 20)),
                                              _box((0, 0, 20), (40, 10, 30))]), "pla"),
        "sphere": (sphere, "pla"),
        # Two 10 x 10 x 20 posts 30 mm apart under a 50 x 10 x 5 beam.
        "bridge_part": (trimesh.util.concatenate([_box((0, 0, 0), (10, 10, 20)),
                                                  _box((40, 0, 0), (50, 10, 20)),
                                                  _box((0, 0, 20), (50, 10, 25))]), "pla"),
        # A 20 x 20 x 10 block with a 2 mm, 45-degree chamfer round its base.
        "chamfer_45": (chamfer, "pla"),
        # A 3 mm tab on the side of a block: a lip a slicer reaches sideways.
        "tab_3mm": (trimesh.boolean.union([_box((0, 0, 0), (20, 20, 10)),
                                           _box((20, 8.5, 4), (23, 11.5, 6))]), "pla"),
        "cantilever": (trimesh.util.concatenate([_box((95, 95, 0), (105, 105, 30)),
                                                 _box((95, 95, 30), (165, 105, 35))]), "pla"),
        "column": (column, "pla"),
        "abs_plate": (_box((28, 28, 0), (228, 228, 2)), "abs"),
    }


@pytest.fixture(scope="module")
def reports(tmp_path_factory) -> dict[str, object]:
    from kiln.printability import analyze_printability

    folder = tmp_path_factory.mktemp("support_charges")
    out = {}
    with pytest.MonkeyPatch.context() as mp:
        _block_kiln_pro(mp)
        # Kiln's servers' answer for each part, made once for the module:
        # the column is likely to get knocked over, the rest stay put.
        from tests import _stands_answers as answers

        answers.ByFile(mp).say_named("column", answers.LIKELY)
        for name, (mesh, material) in _parts().items():
            path = folder / f"{name}.stl"
            mesh.export(str(path))
            out[name] = analyze_printability(str(path), material=material)
    return out


def _support_cost(report) -> int:
    return -sum(getattr(report, key).score_deduction for key in _SUPPORT_TERMS)


def _split(mesh, times: int):
    for _ in range(times):
        mesh = mesh.subdivide()
    return mesh


#: Three parts whose underside needs supports, built with the overhanging
#: piece's mesh split ``k`` times; the support charge must be the same for
#: every k.
_SPLIT = {
    "mushroom": lambda k: trimesh.util.concatenate([_box((-1.5, -1.5, 0), (1.5, 1.5, 25)),
                                                    _split(_box((-40, -40, 25), (40, 40, 27)), k)]),
    "t_shape": lambda k: trimesh.util.concatenate([_box((15, 0, 0), (25, 10, 20)),
                                                   _split(_box((0, 0, 20), (40, 10, 30)), k)]),
    "bridge_part": lambda k: trimesh.util.concatenate([_box((0, 0, 0), (10, 10, 20)),
                                                       _box((40, 0, 0), (50, 10, 20)),
                                                       _split(_box((0, 0, 20), (50, 10, 25)), k)]),
}


@pytest.mark.parametrize("name", sorted(_SPLIT))
def test_the_charge_does_not_move_with_the_mesh(name, tmp_path, monkeypatch):
    """The same part split finer and finer is the same part: its supports
    are charged the same, to the point, however many triangles carry it."""
    from kiln.printability import analyze_printability

    _block_kiln_pro(monkeypatch)
    costs, shares, scores = [], [], []
    for k in range(5):
        path = tmp_path / f"{name}_{k}.stl"
        _SPLIT[name](k).export(str(path))
        report = analyze_printability(str(path), material="pla")
        costs.append(_support_cost(report))
        shares.append(report.supports.support_area_percentage)
        scores.append(report.score)
    assert max(costs) - min(costs) <= 1, costs
    assert max(shares) - min(shares) < 0.5, shares
    assert max(scores) - min(scores) <= 1, scores


@pytest.mark.parametrize("name", ["t_shape", "bridge_part"])
def test_a_part_that_only_needs_supports_still_prints(reports, name):
    """A bar on a post and a beam across two posts stand well on the plate
    and need supports under one face each; they clear the printable line."""
    from kiln.printability import _PRINTABLE_SCORE_MIN

    report = reports[name]
    assert report.overhangs.needs_supports
    assert report.score >= _PRINTABLE_SCORE_MIN, (report.score, _support_cost(report))


def test_a_bridge_a_slicer_spans_costs_nothing(reports):
    """A short span a slicer bridges unaided, part of an overhang already
    charged, is not charged again as a bridge."""
    from kiln.printability import _MAX_SELF_SUPPORTING_BRIDGE_MM

    report = reports["sphere"]
    assert report.bridging.max_bridge_length_mm <= _MAX_SELF_SUPPORTING_BRIDGE_MM
    assert report.bridging.score_deduction == 0
    assert report.supports.score_deduction < 0  # the overhang is still charged, once


@pytest.mark.parametrize("name", sorted(_parts()))
def test_needing_supports_never_costs_more_than_30(reports, name):
    assert _support_cost(reports[name]) <= 30, {k: getattr(reports[name], k).score_deduction
                                                 for k in _SUPPORT_TERMS}


@pytest.mark.parametrize("name", ["block", "column", "abs_plate"])
def test_a_part_with_no_overhang_scores_what_it_did(reports, name):
    assert _support_cost(reports[name]) == 0
    assert _charged_score(reports[name]) == _BEFORE[name]


def _charged_score(report) -> int:
    """The score its blocks charged: what a check the report names took off
    to hold it under the printable line (the column is expected to come off
    the bed) is no support charge, and is added back."""
    return report.score - report.check_deduction


@pytest.mark.parametrize("name", sorted(_BEFORE))
def test_no_part_scores_lower_than_before(reports, name):
    assert _charged_score(reports[name]) >= _BEFORE[name], (reports[name].score, _BEFORE[name])


def test_the_charge_is_the_share_of_the_underside_held_up(reports):
    """The supports block states the area it charges for: the mushroom's
    cap is nearly its whole underside, the chamfer ring about a third of the
    block's."""
    mushroom = reports["mushroom_x0"].supports
    assert mushroom.support_area_percentage > 95
    assert mushroom.score_deduction in (-30, -29)
    chamfer = reports["chamfer_45"].supports
    assert chamfer.support_area_mm2 == pytest.approx(144, rel=0.02)
    assert chamfer.underside_area_mm2 == pytest.approx(400, rel=0.02)
    assert chamfer.support_area_percentage == pytest.approx(36, abs=0.5)
    assert chamfer.score_deduction == -8  # the charge expected for this overhang


def test_a_small_share_held_up_costs_nothing(tmp_path, monkeypatch):
    """A 40 mm block with a 6 mm tab out of one side at half height needs
    supports under the tab, a sliver of its underside, and is not charged."""
    from kiln.printability import analyze_printability

    _block_kiln_pro(monkeypatch)
    block = trimesh.boolean.union(
        [_box((0, 0, 0), (40, 40, 20)), _box((40, 17, 8), (46, 23, 12))], engine="manifold")
    path = tmp_path / "block_and_tab.stl"
    block.export(str(path))
    report = analyze_printability(str(path), material="pla")
    assert report.overhangs.needs_supports
    assert 0 < report.supports.support_area_percentage < 10
    assert _support_cost(report) == 0


def test_a_cylinder_on_its_side_holds_up_its_lower_flanks(tmp_path, monkeypatch):
    """A 20 mm cylinder lying on its side needs supports from the line it
    rests on up to where its sides lean 45 degrees, about half its underside
    seen from below, and is charged for it."""
    from kiln.printability import analyze_printability

    _block_kiln_pro(monkeypatch)
    lying = trimesh.creation.cylinder(radius=10, height=60, sections=64)
    lying.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2, [1, 0, 0]))
    lying.apply_translation((0, 0, -lying.bounds[0][2]))
    path = tmp_path / "lying.stl"
    lying.export(str(path))
    report = analyze_printability(str(path), material="pla")
    assert report.overhangs.needs_supports
    # From the contact strip (1.95 mm either side of the line) out to the
    # 45-degree line (7.07 mm): 5.1 of the underside's 10 mm each side.
    assert 45 < report.supports.support_area_percentage < 56
    assert 12 <= _support_cost(report) <= 15
