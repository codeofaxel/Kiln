"""Two tests that save a design of one name never read each other's versions.

The pair below runs in file order in one process.  Each saves "coaster" into
a design library of its own and counts what Kiln then finds.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def _kept(folder: Path, monkeypatch, versions: int) -> int:
    """Save *versions* of "coaster" and count the versions the history holds."""
    from kiln.history_vault import HistoryVault

    design = folder / "designs" / "coaster"
    design.mkdir(parents=True)
    monkeypatch.setenv("KILN_DESIGNS_DIR", str(folder / "designs"))
    for n in range(1, versions + 1):
        (design / f".kiln_recipe.v{n}.json").write_text(json.dumps({
            "name": "coaster", "design_id": "coaster", "version": n, "version_id": f"{folder.name}-{n}",
            "source_scad": f"cube({n});", "created": f"2026-01-0{n}T00:00:00+00:00",
        }))
    vault = HistoryVault()
    try:
        vault.sync_from_library("coaster")
        return vault.version_count("coaster")
    finally:
        vault.close()


@pytest.mark.parametrize("versions", [1, 3])
def test_a_design_name_two_tests_share(versions, tmp_path, monkeypatch):
    assert _kept(tmp_path, monkeypatch, versions) == versions
