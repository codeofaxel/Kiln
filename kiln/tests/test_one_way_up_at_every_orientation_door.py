"""One tool turns a part the way up it prints best.

``auto_orient_model`` ranks the ways up, and with ``apply=True`` writes the
turned part and says how it prints that way up.  ``optimize_print_orientation``
is its old name: a setup that still calls it gets the same turn, the same
verdict and the reply it always got.  These tests call the registered tools on
a plain install.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests import _real_exports as rx

trimesh = pytest.importorskip("trimesh")

#: What the old name has always answered with, and says in the same words.
OLD_REPLY = {
    "overhang_percentage", "max_overhang_angle", "printability_verdict", "printability_verdict_text",
    "printability_material", "dimensions_mm",
}
#: What it spells its own way; the tool says these in ``output_path`` and ``result``.
OLD_SPELLINGS = {"path", "rotation_x_deg", "rotation_y_deg"}


def _tee(path: Path) -> str:
    """A 40 x 40 mm slab on a 10 mm stem: it prints best flipped, slab down."""
    stem = trimesh.creation.box(extents=(10, 10, 30))
    stem.apply_translation((0, 0, 15))
    slab = trimesh.creation.box(extents=(40, 40, 5))
    slab.apply_translation((0, 0, 32.5))
    trimesh.boolean.union([stem, slab]).export(str(path))
    return str(path)


def _ell(path: Path) -> str:
    """A 40 mm bar with a 40 mm post at one end."""
    bar = trimesh.creation.box(extents=(40, 10, 10))
    post = trimesh.creation.box(extents=(10, 10, 40))
    post.apply_translation((-15, 0, 15))
    trimesh.boolean.union([bar, post]).export(str(path))
    return str(path)


def _block(path: Path) -> str:
    trimesh.creation.box(extents=(40, 30, 10)).export(str(path))
    return str(path)


def _pill(path: Path) -> str:
    """A rod with round ends: some of it overhangs whichever way up it stands."""
    trimesh.creation.capsule(20, 6, count=[12, 12]).export(str(path))
    return str(path)


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """The registered tool's reply, the first in its session."""
    from kiln import served_public, server

    served_public._reset_for_tests()
    with rx.without_kiln_pro():
        return rx.call(server.mcp, name, args)


@pytest.mark.parametrize("make", [_tee, _ell, _block, _pill], ids=["tee", "ell", "block", "pill"])
def test_the_old_name_turns_a_part_as_the_tool_does(tmp_path: Path, make: Any) -> None:
    part = make(tmp_path / "part.stl")
    turned = _call("auto_orient_model", {"file_path": part, "apply": True, "output_path": str(tmp_path / "new.stl")})
    assert turned.get("success") is True, turned
    best = turned["result"]["best"]

    old = _call("optimize_print_orientation", {"file_path": part, "output_path": str(tmp_path / "old.stl")})
    assert old.get("success") is True, old
    assert set(old) >= OLD_REPLY | OLD_SPELLINGS, sorted((OLD_REPLY | OLD_SPELLINGS) - set(old))
    assert old["path"] == str(tmp_path / "old.stl")
    if make is _pill:
        assert turned["max_overhang_angle"] > 45, turned

    assert (old["rotation_x_deg"], old["rotation_y_deg"]) == (best["rotation_x"], best["rotation_y"])
    assert best["rotation_z"] == 0
    assert Path(old["path"]).read_bytes() == Path(turned["output_path"]).read_bytes()
    for same in (*sorted(OLD_REPLY), "no_plastic_named"):
        assert old[same] == turned[same], same
    # What each says about Kiln Pro's order is the same.
    assert old.get("upgrade_hint") == turned.get("upgrade_hint")


def test_a_slab_on_a_stem_is_turned_slab_down(tmp_path: Path) -> None:
    turned = _call("auto_orient_model", {"file_path": _tee(tmp_path / "tee.stl"), "apply": True})
    assert turned.get("success") is True, turned
    best = turned["result"]["best"]
    assert (best["rotation_x"], best["rotation_y"]) == (0.0, 180.0)
    assert turned["printability_verdict"] == "ready", turned
    assert turned["dimensions_mm"] == {"width_mm": 40.0, "depth_mm": 40.0, "height_mm": 35.0}
    low, _high = trimesh.load(turned["output_path"]).bounds
    assert low[2] == pytest.approx(0.0, abs=1e-6), "it stands on the plate"


def test_the_persons_file_is_left_as_it_was(tmp_path: Path) -> None:
    part = _tee(tmp_path / "tee.stl")
    before = Path(part).read_bytes()
    turned = _call("auto_orient_model", {"file_path": part, "apply": True})
    assert Path(part).read_bytes() == before
    assert turned["output_path"] == turned["oriented_file"] == str(tmp_path / "tee_oriented.stl")


def test_the_old_name_writes_over_an_stl_and_nothing_else(tmp_path: Path) -> None:
    """In place is what the old name always did with an STL.  Any other file
    is left as it is, and the turned part is written beside it."""
    part = _tee(tmp_path / "tee.stl")
    assert _call("optimize_print_orientation", {"file_path": part})["path"] == part

    other = tmp_path / "part.obj"
    trimesh.load(part).export(str(other))
    before = other.read_bytes()
    turned = _call("optimize_print_orientation", {"file_path": str(other)})
    assert turned.get("success") is True, turned
    assert other.read_bytes() == before and turned["path"] == str(tmp_path / "part_oriented.stl")


@pytest.mark.parametrize(("door", "extra"), [("auto_orient_model", {"apply": True}), ("optimize_print_orientation", {})])
def test_the_turned_part_can_be_shown(tmp_path: Path, door: str, extra: dict[str, Any]) -> None:
    """The 3D stage finds the part a reply made by the reply's own keys."""
    from kiln.stage_link import find_mesh_path

    reply = _call(door, {"file_path": _tee(tmp_path / "tee.stl"), "output_path": str(tmp_path / "turned.stl"), **extra})
    assert find_mesh_path(reply) == str(tmp_path / "turned.stl")


def test_the_verdict_is_for_the_nozzle_named(tmp_path: Path) -> None:
    """A 0.6 mm wall is fine for a 0.4 mm nozzle and too thin for a 0.8: the
    turned part's verdict is ``analyze_printability``'s for the size given."""
    plate = trimesh.creation.box(extents=(40, 40, 3))
    wall = trimesh.creation.box(extents=(40, 0.6, 20))
    wall.apply_translation((0, 0, 11))
    part = str(tmp_path / "wall.stl")
    trimesh.boolean.union([plate, wall]).export(part)
    said = {}
    for size in (0.4, 0.8):
        turned = _call("auto_orient_model", {"file_path": part, "apply": True, "nozzle_diameter": size})
        checked = _call("analyze_printability", {"file_path": turned["output_path"], "nozzle_diameter": size})
        assert turned["printability_verdict_text"] == checked["message"]
        said[size] = checked["message"]
    assert said[0.4] != said[0.8], said


def test_a_check_that_could_not_be_made_is_said_and_the_turn_stands(tmp_path: Path, monkeypatch: Any) -> None:
    import kiln.printability as printability

    def too_large(*_a: Any, **_k: Any) -> None:
        raise MemoryError("This model is too large to check here.")

    monkeypatch.setattr(printability, "analyze_printability", too_large)
    turned = _call("auto_orient_model", {"file_path": _tee(tmp_path / "tee.stl"), "apply": True})
    assert turned.get("success") is True and Path(turned["output_path"]).is_file(), turned
    assert turned["printability_verdict"] == "check"
    assert turned["printability_verdict_text"] == "Turned, and not checked: This model is too large to check here."
    assert turned["dimensions_mm"]["height_mm"] == 35.0, "what was measured is still said"


def test_a_ranking_alone_judges_and_writes_nothing(tmp_path: Path) -> None:
    part = _tee(tmp_path / "tee.stl")
    ranked = _call("auto_orient_model", {"file_path": part, "material": "PETG"})
    assert ranked.get("success") is True, ranked
    assert not {"output_path", "oriented_file", "printability_verdict"} & set(ranked)
    assert [p.name for p in tmp_path.iterdir()] == ["tee.stl"]
