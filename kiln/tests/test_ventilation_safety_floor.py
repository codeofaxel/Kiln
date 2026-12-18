"""Fume-producing materials carry a ventilation warning, free.

The warning lives in the public materials file, free on every plan.  This
test pins that every such material has one and fails if one is ever moved
out of the public file.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

MATERIALS = (
    Path(__file__).resolve().parents[1]
    / "src" / "kiln" / "data" / "design_knowledge" / "materials.json"
)

# Materials whose own record says they are printed hot enough, or are chemically
# such, that the working area needs ventilating.  Every one of these emits
# either styrene, a polycarbonate fraction, or caprolactam.
NEEDS_VENTILATION = (
    "abs", "abs_esd", "asa",
    "polycarbonate", "pc_abs", "pc_esd",
    "nylon", "cf_nylon", "pa6_gf", "pa612_esd",
    "peek", "pekk", "pekk_esd", "pei_1010", "pei_9085", "pei_esd", "pps", "ppsu",
)

# Filled materials: the print is one hazard, machining the finished part is
# another, and the second one is not obvious from the first.
RESPIRABLE_DUST = ("cf_nylon", "pa6_gf")


@pytest.fixture(scope="module")
def materials() -> dict:
    return json.loads(MATERIALS.read_text(encoding="utf-8"))


@pytest.mark.parametrize("material", NEEDS_VENTILATION)
def test_fume_producing_materials_warn_about_ventilation(materials, material: str):
    entry = materials[material]["chemical"]
    assert entry.get("ventilation_required") is True, (
        f"{material} produces fume and carries no ventilation flag"
    )
    warning = entry.get("handling_warning") or ""
    assert len(warning) > 40, f"{material} has no usable handling warning"
    assert "ventilat" in warning.lower(), (
        f"{material}'s warning never tells the reader to ventilate: {warning!r}"
    )


@pytest.mark.parametrize("material", RESPIRABLE_DUST)
def test_filled_materials_warn_about_machining_the_finished_part(
    materials, material: str
):
    warning = materials[material]["chemical"]["handling_warning"].lower()
    assert any(w in warning for w in ("sanding", "drilling", "machining")), (
        f"{material} is fiber-filled but its warning covers only the print"
    )
    assert "dust" in warning or "respirator" in warning


def test_the_enclosure_is_not_offered_as_a_substitute_for_ventilating(materials):
    """An enclosure concentrates fume; it must never read as the mitigation.

    A closed chamber plus a carbon filter is exactly the setup that makes a
    user believe the problem is handled, which is why the styrene warnings say
    so explicitly rather than leaving it to be inferred.
    """
    for material in ("abs", "asa"):
        warning = materials[material]["chemical"]["handling_warning"].lower()
        assert "enclosure" in warning or "chamber" in warning, (
            f"{material}'s warning does not address the enclosure at all"
        )


def test_no_fume_warning_hides_in_the_paid_overlay(materials):
    """Every warning asserted above must be in the PUBLIC file, not an overlay."""
    for material in NEEDS_VENTILATION:
        assert "handling_warning" in materials[material]["chemical"], (
            f"{material}'s warning is not in the public file, so a free caller "
            "who most needs it is the one who cannot see it"
        )


SNAPSHOT = Path(__file__).resolve().parent / "data" / "material_safety_floor_snapshot.json"


def _floor_words(materials: dict, field: str) -> dict[str, str]:
    return {
        key: row["chemical"][field]
        for key, row in materials.items()
        if not key.startswith("_") and field in (row.get("chemical") or {})
    }


@pytest.mark.parametrize("field", ("handling_warning", "food_safe"))
def test_every_fume_warning_and_food_word_is_kept_word_for_word(materials, field: str):
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))[field]
    assert _floor_words(materials, field) == snapshot, (
        f"the public materials file no longer states every {field} exactly as the snapshot does"
    )


def test_the_snapshot_holds_every_warning_and_food_word():
    snapshot = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert len(snapshot["handling_warning"]) == 18
    assert len(snapshot["food_safe"]) == 38
