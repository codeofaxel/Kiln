"""One part, one way up, whichever door turns it.

``auto_orient_model`` and ``optimize_print_orientation`` both answer "which
way up should this part print?".  Both pick through
:func:`kiln.auto_orient.find_optimal_orientation`, so for the same part they
turn it the same way, and say the same about Kiln Pro's order of the poses.
These tests call the registered tools on a plain install.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from tests import _real_exports as rx

trimesh = pytest.importorskip("trimesh")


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


def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    from kiln import server

    with rx.without_kiln_pro():
        return rx.call(server.mcp, name, args)


@pytest.mark.parametrize("make", [_tee, _ell, _block], ids=["tee", "ell", "block"])
def test_both_doors_turn_one_part_the_same_way(tmp_path: Path, make: Any) -> None:
    part = make(tmp_path / "part.stl")
    picked = _call("auto_orient_model", {"file_path": part})
    assert picked.get("success") is True, picked
    best = picked["result"]["best"]

    copy = tmp_path / "copy.stl"
    shutil.copy(part, copy)
    turned = _call("optimize_print_orientation", {"file_path": str(copy), "output_path": str(tmp_path / "turned.stl")})
    assert turned.get("success") is True, turned

    assert (turned["rotation_x_deg"], turned["rotation_y_deg"]) == (best["rotation_x"], best["rotation_y"])
    assert best["rotation_z"] == 0
    # What each says about Kiln Pro's order is the same.
    assert turned.get("upgrade_hint") == picked.get("upgrade_hint")


def test_a_slab_on_a_stem_is_turned_slab_down(tmp_path: Path) -> None:
    turned = _call("optimize_print_orientation", {
        "file_path": _tee(tmp_path / "tee.stl"), "output_path": str(tmp_path / "turned.stl"),
    })
    assert turned.get("success") is True, turned
    assert (turned["rotation_x_deg"], turned["rotation_y_deg"]) == (0.0, 180.0)
    assert turned["printability_verdict"] == "ready", turned
