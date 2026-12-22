"""A design keeps the name its person gave it (kiln.design_names)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kiln.design_names import UNTITLED, kept_name, name_for, own_name

ID = "0f" * 16
REAL = "City Skyline Desk Organizer"


@pytest.fixture
def library(tmp_path, monkeypatch) -> Path:
    root = tmp_path / "home" / ".kiln" / "designs"
    root.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KILN_DESIGNS_DIR", str(root))
    return root


@pytest.fixture
def tools() -> dict[str, Any]:
    from kiln.plugins.version_tools import plugin

    found: dict[str, Any] = {}

    class _Collects:
        def tool(self, *_a: Any, **_kw: Any):
            return lambda fn: found.setdefault(fn.__name__, fn)

    plugin.register(_Collects())
    return found


def _file(root: Path, number: int, name: str, *, design: str = ID, files: tuple[str, ...] = (), **more: Any) -> None:
    folder = root / design
    folder.mkdir(exist_ok=True)
    recipe = {
        "name": name, "design_id": design, "version": number, "version_id": f"{design[:4]}-{number}",
        "created": f"2026-11-{number:02d}T10:00:00+00:00", "source_scad": f"cube({number});",
        "parameters": {}, "parts": [], "merge_order": [], "notes": "", **more,
    }
    for file in files or (f".kiln_recipe.v{number}.json", ".kiln_recipe.json"):
        (folder / file).write_text(json.dumps(recipe), encoding="utf-8")


def _name_in(root: Path, file: str, design: str = ID) -> str:
    return json.loads((root / design / file).read_text(encoding="utf-8"))["name"]


def test_an_id_a_placeholder_and_nothing_are_not_names():
    assert [own_name(n, ID) for n in (ID, "", None, "  ", UNTITLED)] == [None] * 5
    assert own_name(f" {REAL} ", ID) == REAL
    assert own_name("Mug", "mug") == "Mug"


def test_a_version_saved_without_a_name_keeps_the_designs(library, tools):
    _file(library, 1, REAL)
    _file(library, 2, ID)
    assert tools["save_design_version"](design_id=ID, scad_source="cube(9);")["ok"]
    assert _name_in(library, ".kiln_recipe.v3.json") == _name_in(library, ".kiln_recipe.json") == REAL
    assert _name_in(library, ".kiln_recipe.v2.json") == ID


def test_a_current_copy_left_behind_does_not_bring_an_old_name_back(library, tools):
    _file(library, 1, "First Name")
    _file(library, 1, REAL, files=(".kiln_recipe.v1.json",))
    assert kept_name(ID) == REAL
    assert tools["save_design_version"](design_id=ID, scad_source="cube(9);")["ok"]
    assert _name_in(library, ".kiln_recipe.v2.json") == REAL


def test_a_search_by_name_finds_the_versions_kept_without_one(library, tools):
    _file(library, 1, REAL)
    _file(library, 2, ID)
    _file(library, 1, "other", design="other")
    found = tools["search_design_versions"](query="skyline")["versions"]
    assert {(v["design_id"], v["version"], v["name"]) for v in found} == {(ID, 1, REAL), (ID, 2, REAL)}


def test_the_history_answers_for_a_design_whose_folder_has_no_name(library):
    from kiln.history_vault import HistoryVault

    _file(library, 1, REAL)
    vault = HistoryVault()
    vault.sync_from_library(ID)
    vault.close()
    _file(library, 1, ID)
    assert kept_name(ID) == REAL


def test_a_piece_keeps_its_own_name_and_names_no_design(library):
    piece = {"piece_of": {"piece": 1}}
    _file(library, 1, ID)
    _file(library, 2, "left half", files=(".kiln_recipe.v2.json",), provenance=piece)
    assert kept_name(ID) is None
    assert name_for(ID, {"name": "left half", "provenance": piece}) == "left half"
