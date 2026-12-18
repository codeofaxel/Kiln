"""The public materials file carries only the fields its ledger names.

``scripts/public_material_tables.yaml`` names the materials file's fields
leaf by leaf (``thermal.warping_tendency``) on the file's keep row; every
field a material row carries must be one of them, so a field added to the
file fails here until someone decides it belongs in the public floor.  No
temperature is one of them: a material's temperatures are its record's,
served.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
MATERIALS = _ROOT / "kiln" / "src" / "kiln" / "data" / "design_knowledge" / "materials.json"
LEDGER = _ROOT / "scripts" / "public_material_tables.yaml"
KEEP_ROW = "data/design_knowledge/materials.json::(top)"

#: The roster block: profile ids, each with a brand and a product name.
ROSTER_FIELD = "brand_profiles"
ROSTER_LEAVES = {"brand", "product_name"}


@pytest.fixture(scope="module")
def allowed() -> set[str]:
    if not LEDGER.is_file():
        pytest.skip("the data ledger is not in this checkout")
    ledger = yaml.safe_load(LEDGER.read_text(encoding="utf-8"))
    return set(ledger["keep"][KEEP_ROW]["fields"])


def _leaves(row: dict, allowed: set[str]) -> set[str]:
    out: set[str] = set()
    for key, value in row.items():
        if isinstance(value, dict) and any(name.startswith(f"{key}.") for name in allowed):
            out |= {f"{key}.{leaf}" for leaf in value}
        else:
            out.add(key)
    return out


def test_every_field_a_material_carries_is_named_in_the_ledger(allowed: set[str]):
    materials = json.loads(MATERIALS.read_text(encoding="utf-8"))
    extra = {
        key: sorted(_leaves(row, allowed) - allowed)
        for key, row in materials.items()
        if not key.startswith("_") and isinstance(row, dict)
    }
    extra = {key: fields for key, fields in extra.items() if fields}
    assert not extra, f"material rows carry fields the ledger does not name: {extra}"


def test_every_block_is_named_leaf_by_leaf(allowed: set[str]):
    blocks = {"thermal", "slicing", "chemical", "bonding"}
    assert not blocks & allowed, "a whole block is named; name its leaves so a new one fails"


def test_the_brand_roster_carries_names_only():
    materials = json.loads(MATERIALS.read_text(encoding="utf-8"))
    for key, row in materials.items():
        if key.startswith("_") or not isinstance(row, dict):
            continue
        for profile, names in (row.get(ROSTER_FIELD) or {}).items():
            assert set(names) <= ROSTER_LEAVES, f"{key}.{ROSTER_FIELD}.{profile} carries {sorted(names)}"


def test_the_ledger_names_no_temperature(allowed: set[str]):
    """The floor states no per-material temperature; the record carries them."""
    from kiln._pro_material_properties_bridge import BED_FIELD, FIGURE_FIELDS, NOZZLE_FIELD

    served = {NOZZLE_FIELD, BED_FIELD, *FIGURE_FIELDS.values()}
    named = {leaf.split(".", 1)[-1] for leaf in allowed}
    assert not served & named, f"the public floor names a served temperature: {sorted(served & named)}"
