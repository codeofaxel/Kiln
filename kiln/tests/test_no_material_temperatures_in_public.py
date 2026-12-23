"""No per-material temperature, and no per-material storage or drying
advice, is written in the public package.

A material's temperatures are its record's, asked one material at a time
(:mod:`kiln._pro_material_properties_bridge`).  This reads every bundled data
file and every module-level table in ``kiln/src/kiln`` for a number beside a
material, under a key or a table name that speaks of heat (``temp``,
``nozzle``, ``bed``, ``hotend``, ``chamber``), and fails on any the allow list
below does not name with its reason.  A printer's own limits name no material
and are not read here.

A plastic's storage and drying advice (how dry to keep it, how hot and how
long to dry it, how to store it) comes from Kiln's servers.  The second half
of this file fails on any value beside a material under a key that speaks of
storage, drying or humidity, in a data file or a module-level table.

A material is a key the catalog's resolver or the cost table's lookup places.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest

_PACKAGE = Path(__file__).resolve().parents[1] / "src" / "kiln"
_SKIP_DIRS = ("scad_libraries", "__pycache__")
_HEAT = re.compile(r"temp|nozzle|bed|hotend|chamber", re.IGNORECASE)
_STORAGE = re.compile(r"dry|drying|humid|storage|moisture", re.IGNORECASE)

#: Per-material temperatures allowed in the public package, by where they
#: are (a ``*`` stands for any material), and why.
_ALLOWED: dict[str, str] = {}


def _is_material_factory():
    from kiln.catalog_keys import resolve_material_key
    from kiln.cost_estimator import resolve_material

    catalog = json.loads((_PACKAGE / "data" / "design_knowledge" / "materials.json").read_text(encoding="utf-8"))
    ids = [key for key in catalog if not key.startswith("_")]

    def is_material(word: Any) -> bool:
        if not isinstance(word, str) or not word.strip():
            return False
        return resolve_material_key(word, ids) is not None or resolve_material(word) is not None

    return is_material


def _number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return True
    return isinstance(value, list) and any(_number(item) for item in value)


def _json_findings(path: Path, is_material, root: Path = _PACKAGE) -> list[str]:
    """``file::a.*.b`` for each number in *path* beside a material under a heat key."""
    rel = path.relative_to(root).as_posix()
    found: list[str] = []

    def walk(node: Any, keys: list[str], material_at: int | None) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                here = material_at
                if here is None and is_material(key):
                    here = len(keys)
                walk(value, [*keys, str(key)], here)
            return
        if material_at is None or not _number(node):
            return
        if any(_HEAT.search(key) for i, key in enumerate(keys) if i != material_at):
            found.append(f"{rel}::" + ".".join("*" if i == material_at else key for i, key in enumerate(keys)))

    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    walk(doc, [], None)
    return found


def _numeric_constant(node: ast.AST) -> bool:
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        node = node.operand
    return isinstance(node, ast.Constant) and _number(node.value)


def _source_findings(path: Path, is_material, root: Path = _PACKAGE) -> list[str]:
    """``file::TABLE[key]`` for each module-level table in *path* that holds
    a number beside a material under a heat key or a heat-named table."""
    rel = path.relative_to(root).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            names = [t.id for t in statement.targets if isinstance(t, ast.Name)]
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            names = [statement.target.id]
        else:
            continue
        value = statement.value
        if not names or value is None:
            continue
        rows: list[tuple[Any, ast.AST]] = []
        if isinstance(value, ast.Dict):
            rows = [(k.value, v) for k, v in zip(value.keys, value.values, strict=True) if isinstance(k, ast.Constant)]
        elif isinstance(value, (ast.List, ast.Tuple)):
            rows = [
                (row.elts[0].value, row)
                for row in value.elts
                if isinstance(row, (ast.Tuple, ast.List)) and row.elts and isinstance(row.elts[0], ast.Constant)
            ]
        heat_named = bool(_HEAT.search(names[0]))
        for key, cell in rows:
            if not is_material(key):
                continue
            hot = False
            for node in ast.walk(cell):
                if isinstance(node, ast.keyword) and node.arg and _HEAT.search(node.arg) and _numeric_constant(node.value):
                    hot = True
                elif isinstance(node, ast.Dict):
                    hot = hot or any(
                        isinstance(k, ast.Constant) and isinstance(k.value, str) and _HEAT.search(k.value)
                        and _numeric_constant(v)
                        for k, v in zip(node.keys, node.values, strict=True)
                    )
            if not hot and heat_named:
                hot = any(_numeric_constant(node) for node in ast.walk(cell))
            if hot:
                found.append(f"{rel}::{names[0]}[{key!r}]")
    return found


def _files(suffix: str) -> list[Path]:
    return [
        path for path in sorted(_PACKAGE.rglob(f"*{suffix}"))
        if not any(part in _SKIP_DIRS for part in path.relative_to(_PACKAGE).parts)
    ]


def _findings() -> list[str]:
    is_material = _is_material_factory()
    found: list[str] = []
    for path in _files(".json"):
        found += _json_findings(path, is_material)
    for path in _files(".py"):
        found += _source_findings(path, is_material)
    return sorted(set(found))


class TestNoMaterialTemperatureInPublic:
    def test_no_per_material_temperature_outside_the_allow_list(self):
        stray = [where for where in _findings() if where not in _ALLOWED]
        assert not stray, (
            "a per-material temperature is written in the public package; read it from the "
            "material's record (kiln._pro_material_properties_bridge) instead:\n" + "\n".join(stray)
        )

    def test_every_allowed_temperature_is_still_there(self):
        found = set(_findings())
        assert not [where for where in _ALLOWED if where not in found], "an allow-list row is stale"

    def test_every_allowance_says_why(self):
        assert all(why.strip() for why in _ALLOWED.values())


class TestTheScanSeesATable:
    """The scan finds each shape a per-material temperature can take."""

    @pytest.fixture
    def is_material(self):
        return _is_material_factory()

    def test_a_data_file_keyed_by_material(self, tmp_path, is_material):
        path = tmp_path / "data" / "made_up.json"
        path.parent.mkdir()
        path.write_text(json.dumps({"pla": {"thermal": {"nozzle_c": [111, 222]}}}), encoding="utf-8")
        assert _json_findings(path, is_material, tmp_path) == ["data/made_up.json::*.thermal.nozzle_c"]

    def test_a_heat_key_above_the_material(self, tmp_path, is_material):
        path = tmp_path / "made_up.json"
        path.write_text(json.dumps({"bed_c": {"petg": 33}}), encoding="utf-8")
        assert _json_findings(path, is_material, tmp_path) == ["made_up.json::bed_c.*"]

    def test_a_printer_limit_names_no_material(self, tmp_path, is_material):
        path = tmp_path / "made_up.json"
        path.write_text(json.dumps({"made_up_printer": {"max_hotend_temp": 111}}), encoding="utf-8")
        assert _json_findings(path, is_material, tmp_path) == []

    @pytest.mark.parametrize(
        "source",
        [
            '_TEMP_TABLE = {"PLA": (111.0, 222.0)}\n',
            '_ROWS = {"PETG": {"max_chamber_c": 44.0}}\n',
            '_ROWS = {"ABS": Row(name="ABS", tool_temp=111.0)}\n',
            '_NOZZLE_TABLE = [("TPU", 111)]\n',
        ],
    )
    def test_a_table_in_source(self, tmp_path, is_material, source):
        path = tmp_path / "made_up.py"
        path.write_text(source, encoding="utf-8")
        assert len(_source_findings(path, is_material, tmp_path)) == 1

    def test_a_names_only_list_is_not_a_table(self, tmp_path, is_material):
        path = tmp_path / "made_up.py"
        path.write_text('MATERIALS_WITH_TEMPS = ("PLA", "PETG")\n_DENSITY = {"PLA": 1.1}\n', encoding="utf-8")
        assert _source_findings(path, is_material, tmp_path) == []


# ---------------------------------------------------------------------------
# Storage and drying advice
# ---------------------------------------------------------------------------


def _storage_json_findings(path: Path, is_material, root: Path = _PACKAGE) -> list[str]:
    """``file::a.*.b`` for each value in *path* beside a material under a key
    that speaks of storage, drying or humidity (a number, a word or a flag)."""
    rel = path.relative_to(root).as_posix()
    found: list[str] = []

    def walk(node: Any, keys: list[str], material_at: int | None) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                here = material_at
                if here is None and is_material(key):
                    here = len(keys)
                walk(value, [*keys, str(key)], here)
            return
        if material_at is None or isinstance(node, list) and not node:
            return
        if any(_STORAGE.search(key) for i, key in enumerate(keys) if i != material_at):
            found.append(f"{rel}::" + ".".join("*" if i == material_at else key for i, key in enumerate(keys)))

    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return []
    walk(doc, [], None)
    return found


def _storage_source_findings(path: Path, is_material, root: Path = _PACKAGE) -> list[str]:
    """``file::TABLE[key]`` for each module-level table in *path* that holds a
    value beside a material under a storage, drying or humidity key, or that
    is named for one."""
    rel = path.relative_to(root).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for statement in tree.body:
        if isinstance(statement, ast.Assign):
            names = [t.id for t in statement.targets if isinstance(t, ast.Name)]
        elif isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            names = [statement.target.id]
        else:
            continue
        value = statement.value
        if not names or not isinstance(value, ast.Dict):
            continue
        named = bool(_STORAGE.search(names[0]))
        for key, cell in zip(value.keys, value.values, strict=True):
            if not isinstance(key, ast.Constant) or not is_material(key.value):
                continue
            said = named
            for node in ast.walk(cell):
                if isinstance(node, ast.keyword) and node.arg and _STORAGE.search(node.arg):
                    said = True
                elif isinstance(node, ast.Dict):
                    said = said or any(
                        isinstance(k, ast.Constant) and isinstance(k.value, str) and _STORAGE.search(k.value)
                        for k in node.keys
                    )
            if said:
                found.append(f"{rel}::{names[0]}[{key.value!r}]")
    return found


def _storage_findings() -> list[str]:
    is_material = _is_material_factory()
    found: list[str] = []
    for path in _files(".json"):
        found += _storage_json_findings(path, is_material)
    for path in _files(".py"):
        found += _storage_source_findings(path, is_material)
    return sorted(set(found))


class TestNoMaterialStorageAdviceInPublic:
    def test_no_per_material_storage_or_drying_advice(self):
        stray = _storage_findings()
        assert not stray, (
            "a plastic's storage or drying advice is written in the public package; it comes "
            "from Kiln's servers with the troubleshooting answer instead:\n" + "\n".join(stray)
        )


class TestTheStorageScanSeesATable:
    """The storage scan finds each shape a per-material storage table can take."""

    @pytest.fixture
    def is_material(self):
        return _is_material_factory()

    def test_a_data_file_keyed_by_material(self, tmp_path, is_material):
        path = tmp_path / "data" / "made_up.json"
        path.parent.mkdir()
        path.write_text(
            json.dumps({"pla": {"keep": {"max_humidity_pct": 11, "how_to_store": "a box", "dry_hours": 2}}}),
            encoding="utf-8",
        )
        assert sorted(_storage_json_findings(path, is_material, tmp_path)) == [
            "data/made_up.json::*.keep.dry_hours",
            "data/made_up.json::*.keep.max_humidity_pct",
        ]

    def test_a_block_named_for_storage(self, tmp_path, is_material):
        path = tmp_path / "made_up.json"
        path.write_text(json.dumps({"petg": {"storage": {"method": "a bag"}}}), encoding="utf-8")
        assert _storage_json_findings(path, is_material, tmp_path) == ["made_up.json::*.storage.method"]

    def test_prose_and_printer_rows_are_not_tables(self, tmp_path, is_material):
        path = tmp_path / "made_up.json"
        path.write_text(
            json.dumps({"made_up_printer": {"upgrades": ["dry_box"]}, "pla": {"notes": ["keep it dry"]}}),
            encoding="utf-8",
        )
        assert _storage_json_findings(path, is_material, tmp_path) == []

    @pytest.mark.parametrize(
        "source",
        [
            '_DRYING = {"PLA": (11, 2)}\n',
            '_ROWS = {"PETG": {"drying_temp_c": 11}}\n',
            '_ROWS = {"ABS": Row(name="ABS", storage_method="a box")}\n',
        ],
    )
    def test_a_table_in_source(self, tmp_path, is_material, source):
        path = tmp_path / "made_up.py"
        path.write_text(source, encoding="utf-8")
        assert len(_storage_source_findings(path, is_material, tmp_path)) == 1
