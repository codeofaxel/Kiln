"""Every answer about a saved design sees every place one is kept.

A design saved on this computer is in up to three places: the design library,
the design history and the version store (:mod:`kiln.held_versions`).  None of
them holds every design, and a reader that opens one of them fails without an
error: "no saved design" is also the true answer for a part nobody saved.

Three proofs, so that no reader can be one:

* the same design kept in one place at a time gets the same answer at every
  door that asks which design something is;
* no module opens one of the places by itself unless it is listed here with
  what it opens it for;
* a tool nobody has written yet, that writes a new file from a saved part, is
  still followed back to it.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import struct
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

SRC = Path(__file__).resolve().parents[1] / "src" / "kiln"
SOURCE = "cube(20);"
#: When the design in these tests was saved, as its recipe says.
CREATED = "2026-12-01T10:00:00+00:00"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("KILN_DB_PATH", str(tmp_path / ".kiln" / "kiln.db"))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    import kiln.design_versions as dv
    import kiln.history_vault as hv
    import kiln.persistence as persistence

    (tmp_path / ".kiln").mkdir(exist_ok=True)
    monkeypatch.setattr(persistence, "_db", None, raising=False)
    monkeypatch.setattr(hv, "_kiln_home", lambda: tmp_path / ".kiln")
    monkeypatch.setattr(dv, "_DEFAULT_DB_PATH", str(tmp_path / ".kiln" / "design_versions.db"))
    yield tmp_path
    monkeypatch.setattr(persistence, "_db", None, raising=False)


def cube(path: Path, size: float = 20.0, at: float = 0.0) -> Path:
    corners = [(x + at, y + at, z) for x in (0, size) for y in (0, size) for z in (0, size)]
    faces = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
             (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]
    body = b"".join(
        struct.pack("<3f", 0, 0, 0) + b"".join(struct.pack("<3f", *corners[i]) for i in f) + b"\0\0" for f in faces
    )
    path.write_bytes(b"\0" * 80 + struct.pack("<I", len(faces)) + body)
    return path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# One design, kept in one place at a time
# ---------------------------------------------------------------------------


def _file_in_library(home: Path, model: Path, *, version_id: str | None = "v-1", design: str = "mug") -> Path:
    folder = home / ".kiln" / "designs" / design
    folder.mkdir(parents=True, exist_ok=True)
    kept = folder / f"mesh.{sha(model)[:16]}.stl"
    kept.write_bytes(model.read_bytes())
    recipe = {
        "name": "Mug", "version": 1, "design_id": design, "source_scad": SOURCE, "stl_path": str(kept),
        "created": CREATED, "material": "PETG", "brief_id": "goal-1",
        **({"version_id": version_id} if version_id else {}),
    }
    for name in (".kiln_recipe.v1.json", ".kiln_recipe.json"):
        (folder / name).write_text(json.dumps(recipe), encoding="utf-8")
    return folder


def _library_only(home: Path, model: Path) -> None:
    _file_in_library(home, model)


def _history_only(home: Path, model: Path) -> None:
    import shutil

    from kiln.history_vault import HistoryVault

    folder = _file_in_library(home, model)
    vault = HistoryVault()
    assert vault.sync_from_library("mug") == 1
    vault.close()
    shutil.rmtree(folder)


def _both(home: Path, model: Path) -> None:
    from kiln.history_vault import HistoryVault

    _file_in_library(home, model)
    vault = HistoryVault()
    vault.sync_from_library("mug")
    vault.close()


def _library_with_its_id_in_the_version_store(home: Path, model: Path) -> None:
    from kiln.design_versions import DesignVersionStore

    _file_in_library(home, model, version_id=None)
    store = DesignVersionStore()
    store.save_version("mug", SOURCE)
    store._conn.execute("UPDATE design_versions SET version_id = 'v-1'")
    store._conn.commit()
    store.close()


PLACES = {
    "library": _library_only, "history": _history_only, "both": _both,
    "id in the version store": _library_with_its_id_in_the_version_store,
}


def _slice_and_start(home: Path, model: Path) -> dict[str, Any]:
    from kiln import print_lineage
    from kiln.auto_record_hook import print_identity_at_start

    gcode = home / "mug.gcode"
    gcode.write_text("; a slice\nG1 X1 Y1 Z0.2 E1\n", encoding="utf-8")
    print_lineage.record_slice(str(model), str(gcode))
    print_lineage.flush()
    return print_identity_at_start(object(), {"local_path": str(gcode)}, "mug.gcode")


def _at_a_start(home, model):
    row = _slice_and_start(home, model)
    return row.get("design_id"), row.get("version_id")


def _before_a_print(home, model):
    from kiln.auto_record_hook import version_of_print_file
    from kiln.held_versions import design_of

    _slice_and_start(home, model)
    version_id = version_of_print_file(str(home / "mug.gcode"))
    return design_of(version_id), version_id


def _from_the_model_itself(_home, model):
    from kiln.auto_record_hook import version_of_print_file
    from kiln.held_versions import design_of

    version_id = version_of_print_file(str(model))
    return design_of(version_id), version_id


def _once_it_has_ended(home, model):
    """A print of a part saved after it was printed."""
    from kiln import print_lineage, print_links
    from kiln.persistence import get_db

    _slice_and_start(home, model)
    record = print_lineage._load()["records"][-1]["id"]
    db = get_db()
    db.save_print_outcome({"job_id": "j", "printer_name": "p", "outcome": "success", "agent_id": "auto"})
    db.set_outcome_part("j", record, print_lineage.PART_SLICED_HERE)
    assert print_links.link() == 1
    row = db.get_print_outcome("j")
    return row["design_id"], row["version_id"]


#: Every door that is asked "which saved design is this".
DOORS = {
    "a print starting": _at_a_start,
    "a door choosing a printer": _before_a_print,
    "a model file": _from_the_model_itself,
    "a print that ended": _once_it_has_ended,
}


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("door", DOORS)
def test_every_door_names_the_design_wherever_it_is_kept(home, place, door):
    model = cube(home / "part.stl")
    PLACES[place](home, model)
    assert DOORS[door](home, model) == ("mug", "v-1")


@pytest.mark.parametrize("place", PLACES)
def test_every_record_of_a_version_is_read_wherever_it_is_kept(home, place):
    from kiln import held_versions, recorded_version
    from kiln.history_courier import designs_for_call
    from kiln.history_vault import HistoryVault
    from kiln.print_consent import _saved_version_name

    model = cube(home / "part.stl")
    PLACES[place](home, model)

    assert _saved_version_name(str(model)) == "“Mug” v1"
    assert recorded_version.of_version(version_id="v-1").material == "PETG"
    assert recorded_version.of_version(design_id="mug").material == "PETG"
    assert (recorded_version.newest_recipe_for_goal("goal-1") or {}).get("material") == "PETG"
    assert [(v.number, v.version_id) for v in held_versions.versions_of("mug")] == [(1, "v-1")]
    vault = HistoryVault()
    try:
        assert designs_for_call(vault, {"version_id": "v-1"})[0] == ["mug"]
    finally:
        vault.close()


def test_a_library_kept_somewhere_else_is_the_library(home, monkeypatch):
    """``KILN_DESIGNS_DIR`` moves it for every reader, not for half of them."""
    from kiln.held_versions import identity, versions_of
    from kiln.plugins.version_tools import _design_dir

    model = cube(home / "part.stl")
    _file_in_library(home, model)
    elsewhere = home / "designs-on-another-disk"
    (home / ".kiln" / "designs").rename(elsewhere)
    monkeypatch.setenv("KILN_DESIGNS_DIR", str(elsewhere))
    assert identity([sha(model)])["design_id"] == "mug"
    assert versions_of("mug")
    assert Path(_design_dir("mug")).parent == elsewhere.resolve()


@pytest.mark.parametrize("place", ["library", "both"])
def test_an_edit_finds_the_design_it_changes(home, place):
    from kiln.edit_lineage import _decide

    model = cube(home / "part.stl")
    PLACES[place](home, model)
    decision, parent, _held = _decide(sha(model), model.stat().st_size)
    assert (decision, parent.design_id, parent.version, parent.version_id) == ("head", "mug", 1, "v-1")



def test_a_new_version_is_numbered_past_one_only_the_history_keeps(home):
    """A design whose folder is gone still has its version 1.  The next save
    is version 2 under the design's own name, and version 1 is still listed:
    never a second version 1 standing where the first was."""
    import asyncio

    import kiln.server as srv
    from kiln import held_versions

    _history_only(home, cube(home / "part.stl"))
    srv._ensure_internal_tool_plugins_registered()
    save = srv.mcp._tool_manager._tools["save_design_version"]
    out = asyncio.run(save.run({"design_id": "mug", "scad_source": "cube(30);"}, None))
    if isinstance(out, list):
        out = next(x for x in out if isinstance(x, dict))
    assert out["version"]["version"] == 2
    kept = held_versions.versions_of("mug")
    assert [(h.number, h.name) for h in kept] == [(2, "Mug"), (1, "Mug")]
    assert kept[1].version_id == "v-1" and kept[0].source == "cube(30);"

@pytest.mark.parametrize("place", PLACES)
def test_the_versions_command_lists_it(home, place):
    from click.testing import CliRunner

    from kiln.cli.main import cli

    PLACES[place](home, cube(home / "part.stl"))
    shown = CliRunner().invoke(cli, ["versions", "list", "mug", "--json"])
    assert [v["version_number"] for v in json.loads(shown.output)["data"]] == [1]
    diff = CliRunner().invoke(cli, ["versions", "diff", "mug:1", "v-1"])
    assert "No differences" in diff.output


@pytest.mark.parametrize("place", PLACES)
def test_the_version_list_and_search_find_it(home, place):
    from kiln.plugins.version_tools import plugin

    tools: dict[str, Any] = {}

    class _Collects:
        def tool(self, *_a: Any, **_kw: Any):
            return lambda fn: tools.setdefault(fn.__name__, fn)

    plugin.register(_Collects())
    PLACES[place](home, cube(home / "part.stl"))
    listed = tools["list_design_versions"](design_id="mug")
    assert [v["version"] for v in listed["versions"]] == [1]
    assert [(v["design_id"], v["version"]) for v in tools["search_design_versions"](query="MUG")["versions"]] == [("mug", 1)]
    assert tools["search_design_versions"](query="teapot")["versions"] == []
    shown = tools["get_design_version"](version_id="mug:1")
    assert shown["version"]["source_scad"] == SOURCE


def test_the_newest_match_is_found_past_the_limit(home):
    """The search reads every match before it keeps the newest."""
    from kiln.held_versions import search

    for name, day in (("a", 1), ("b", 2), ("c", 3)):
        folder = _file_in_library(home, cube(home / f"{name}.stl", size=day), version_id=f"v-{name}", design=name)
        for path in folder.glob(".kiln_recipe*.json"):
            recipe = json.loads(path.read_text(encoding="utf-8"))
            recipe["created"] = f"2026-12-0{day}T10:00:00+00:00"
            path.write_text(json.dumps(recipe), encoding="utf-8")
    assert [h.design_id for h in search("mug")] == ["c", "b", "a"]


def test_a_design_locked_here_is_held_back_even_when_only_the_library_has_it(home):
    """A print row that names a version alone is judged by its design."""
    from kiln.history_vault import HistoryVault
    from kiln.outcome_courier import _kept_here

    _library_only(home, cube(home / "part.stl"))
    vault = HistoryVault()
    vault.set_locked("mug", True)
    vault.close()
    assert _kept_here([{"id": 7, "version_id": "v-1"}]) == {7}


# ---------------------------------------------------------------------------
# Exact, or not at all
# ---------------------------------------------------------------------------


def test_a_part_nobody_saved_names_nothing_and_makes_no_store(home):
    assert _at_a_start(home, cube(home / "part.stl")) == (None, None)
    assert not (home / ".kiln" / "history_vault.db").exists()


def test_two_designs_with_one_model_name_neither_unless_the_file_is_in_one(home):
    model = cube(home / "part.stl")
    _file_in_library(home, model)
    folder = _file_in_library(home, model, version_id="v-2", design="copy")
    assert _at_a_start(home, model) == (None, None)

    from kiln.monitor_twin import note_sliced

    kept = next(folder.glob("mesh.*.stl"))
    (home / "mug.gcode").write_text("; a slice\nG1 X2\n", encoding="utf-8")
    note_sliced(str(kept), str(home / "mug.gcode"))
    assert _at_a_start(home, kept) == ("copy", "v-2")


def test_a_model_written_over_since_the_slice_is_not_the_one_printed(home):
    """The slice's own hash answers, never what its path holds by now."""
    from kiln import print_lineage
    from kiln.auto_record_hook import print_identity_at_start

    model = cube(home / "part.stl")
    _file_in_library(home, model)
    gcode = home / "mug.gcode"
    gcode.write_text("; a slice\n", encoding="utf-8")
    print_lineage.record_slice(str(model), str(gcode))
    cube(model, size=30)
    _file_in_library(home, model, version_id="v-other", design="other")
    row = print_identity_at_start(object(), {"local_path": str(gcode)}, "mug.gcode")
    assert (row.get("design_id"), row.get("version_id")) == ("mug", "v-1")


def test_a_file_outside_the_library_counts_only_while_it_is_what_was_saved(home):
    from kiln.held_versions import identity

    model = cube(home / "part.stl")
    folder = _file_in_library(home, model)
    for path in folder.glob(".kiln_recipe*.json"):
        recipe = json.loads(path.read_text(encoding="utf-8"))
        recipe["stl_path"] = str(model)
        path.write_text(json.dumps(recipe), encoding="utf-8")
    import os

    saved = datetime.fromisoformat(CREATED).timestamp()
    os.utime(model, (saved, saved))
    assert identity([sha(model)])["version_id"] == "v-1"
    cube(model, size=30)
    assert identity([sha(model)]) == {}


# ---------------------------------------------------------------------------
# A file made from a saved part, by any tool there will ever be
# ---------------------------------------------------------------------------


def _through_a_new_tool(home: Path, write: Any, **arguments: Any) -> None:
    """Call a tool no list has ever named, through the server's own door."""
    import kiln.server as server

    async def here(_name: str, given: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        return {"ok": True, "result": {"where": [write(**given)]}}

    class _NoTools:
        _tools: dict[str, Any] = {}

    asyncio.run(server._served_or_here(_NoTools(), here, "a_tool_written_next_year", arguments, None, False))
    from kiln import print_lineage

    print_lineage.flush()


def test_a_copy_a_new_tool_only_moved_is_the_version(home):
    model = cube(home / "part.stl")
    _library_only(home, model)
    out = home / "moved.stl"
    _through_a_new_tool(home, lambda part: str(cube(out, at=37.5)), part=str(model))
    assert _at_a_start(home, out) == ("mug", "v-1")


def test_a_copy_a_new_tool_changed_is_the_design_and_no_version(home):
    model = cube(home / "part.stl")
    _library_only(home, model)
    out = home / "small.stl"
    _through_a_new_tool(home, lambda part: str(cube(out, size=10)), part=str(model))
    assert _at_a_start(home, out) == ("mug", None)

    from kiln.print_consent import _saved_version_name

    assert _saved_version_name(str(out)) == "", "a changed part is not called by the saved one's name"


def test_a_part_written_over_by_a_new_tool_is_still_followed(home):
    work = cube(home / "work.stl")
    _library_only(home, work)
    _through_a_new_tool(home, lambda part: str(cube(work, at=12.0)), part=str(work))
    assert _at_a_start(home, work) == ("mug", "v-1")


def test_a_plate_of_a_saved_part_and_a_loose_one_is_a_print_of_the_design(home):
    model, loose = cube(home / "part.stl"), cube(home / "loose.stl", size=5)
    _library_only(home, model)
    out = home / "both.stl"
    _through_a_new_tool(home, lambda parts: str(cube(out, size=25)), parts=[{"file": str(model)}, {"file": str(loose)}])
    assert _at_a_start(home, out) == ("mug", None)


def test_a_plate_of_two_saved_designs_names_neither(home):
    model, other = cube(home / "part.stl"), cube(home / "lid.stl", size=5)
    _library_only(home, model)
    _file_in_library(home, other, version_id="v-lid", design="lid")
    out = home / "both.stl"
    _through_a_new_tool(home, lambda parts: str(cube(out, size=25)), parts=[str(model), str(other)])
    assert _at_a_start(home, out) == (None, None)


def test_a_file_a_tool_built_and_sliced_without_saying_so_is_followed(home):
    """The plate a print door builds for itself never appears in its answer."""
    from kiln import made_from

    model = cube(home / "part.stl")
    _library_only(home, model)
    plate = home / "plate.stl"
    with made_from.handed_to_this_call(made_from.begin("a_print_door", {"model_path": str(model)})):
        cube(plate, size=40)
        assert _at_a_start(home, plate) == ("mug", None)


def test_a_file_a_terminal_command_wrote_is_followed(home):
    from kiln import made_from, print_lineage

    model, out = cube(home / "part.stl"), home / "moved.stl"
    _library_only(home, model)
    with made_from.command("any", ["any", str(model), "--output", str(out)]):
        cube(out, at=4.0)
    print_lineage.flush()
    assert _at_a_start(home, out) == ("mug", "v-1")


def test_a_file_that_was_already_there_is_not_made_from_what_a_tool_was_handed(home):
    import os

    model, older = cube(home / "part.stl"), cube(home / "older.stl", size=9)
    _library_only(home, model)
    os.utime(older, (time.time() - 60, time.time() - 60))
    _through_a_new_tool(home, lambda part: str(older), part=str(model))
    assert _at_a_start(home, older) == (None, None)


def test_a_mirror_image_is_not_the_part_moved(home):
    import numpy as np
    import trimesh

    from kiln.made_from import same_part

    points = np.array([[0, 0, 0], [30, 0, 0], [0, 20, 0], [0, 0, 10]], dtype=float)
    faces = [[0, 2, 1], [0, 1, 3], [1, 2, 3], [0, 3, 2]]
    a, turned, mirrored = home / "a.stl", home / "b.stl", home / "c.stl"
    mesh = trimesh.Trimesh(points, faces, process=False)
    mesh.export(a)
    moved = mesh.copy()
    moved.apply_transform(trimesh.transformations.rotation_matrix(0.7, [1, 2, 3], [5, 5, 5]))
    moved.export(turned)
    trimesh.Trimesh(points * [-1, 1, 1], faces, process=False).export(mirrored)
    assert same_part(str(a), str(turned))
    assert not same_part(str(a), str(mirrored))


# ---------------------------------------------------------------------------
# A print whose start nobody here saw
# ---------------------------------------------------------------------------


def _screen_print(home: Path, model: Path, *, name: str = "mug", layer: int | None = 100, outcome: str = "success"):
    from kiln import print_lineage, print_links
    from kiln.persistence import get_db

    gcode = home / "mug.gcode"
    gcode.write_text("; a slice\n", encoding="utf-8")
    print_lineage.record_slice(str(model), str(gcode))
    print_lineage.flush()
    data = print_lineage._load()
    for record in data["records"]:
        record["stated"] = {"layer_height_mm": 0.2, "size_mm": {"z": 20.0}}
    print_lineage._save(data)
    db = get_db()
    db.save_print_outcome({
        "job_id": name, "printer_name": "p", "file_name": "/data/Metadata/plate_1.gcode", "outcome": outcome,
        "agent_id": "auto",
    })
    db._conn.execute("UPDATE print_outcomes SET layer_at_end = ?", (layer,))
    db._conn.commit()
    print_links.link()
    return db.get_print_outcome(name)["version_id"]


def test_a_reprint_from_the_printers_screen_is_named_by_name_and_height(home):
    model = cube(home / "part.stl")
    _library_only(home, model)
    assert _screen_print(home, model) == "v-1"


def test_one_history_row_that_cannot_be_read_does_not_hide_the_rest(home, monkeypatch):
    from kiln import held_versions
    from kiln.history_vault import HistoryVault

    _history_only(home, cube(home / "part.stl"))
    ids = HistoryVault.version_ids
    monkeypatch.setattr(HistoryVault, "version_ids", lambda self, design: ["gone", *ids(self, design)])
    assert [h.version_id for h in held_versions.versions_of("mug")] == ["v-1"]


def test_a_reprint_of_a_name_two_versions_were_sliced_under_names_no_version(home):
    """Version 1 was sliced as mug.gcode and sent; version 2, as tall, was
    sliced under the same name.  A reprint from the printer's screen may be of
    either file, so the design is named and no version is: a print is never
    credited to a version that may not be the one printed."""
    from kiln import print_lineage
    from kiln.persistence import get_db

    first = cube(home / "part.stl")
    folder = _library_only(home, first) or home / ".kiln" / "designs" / "mug"
    gcode = home / "mug.gcode"
    gcode.write_text("; a slice\n", encoding="utf-8")
    print_lineage.record_slice(str(first), str(gcode))
    second = cube(home / "part2.stl", at=3.0)
    kept = folder / f"mesh.{sha(second)[:16]}.stl"
    kept.write_bytes(second.read_bytes())
    recipe = {"name": "Mug", "version": 2, "version_id": "v-2", "design_id": "mug", "source_scad": SOURCE + " ",
              "stl_path": str(kept), "created": CREATED}
    for name in (".kiln_recipe.v2.json", ".kiln_recipe.json"):
        (folder / name).write_text(json.dumps(recipe), encoding="utf-8")
    assert _screen_print(home, second) is None
    assert get_db().get_print_outcome("mug")["design_id"] == "mug"


@pytest.mark.parametrize("told", [
    {"layer": 40}, {"layer": None}, {"outcome": "failed"}, {"name": "someone elses mug"},
])
def test_a_name_alone_never_names_a_print(home, told):
    model = cube(home / "part.stl")
    _library_only(home, model)
    assert _screen_print(home, model, **told) is None


def test_the_database_is_not_closed_under_the_pass_that_names_prints(home):
    """The pass runs on a thread of its own and reads the one database every
    thread shares.  A close asked for while it reads waits for the read."""
    import threading

    from kiln.persistence import get_db

    db = get_db()
    real = db._conn
    reading, go_on, closed = threading.Event(), threading.Event(), threading.Event()

    class Slow:
        def execute(self, *args, **kwargs):
            reading.set()
            assert go_on.wait(10)
            return real.execute(*args, **kwargs)

        def close(self):
            closed.set()
            real.close()

        def __getattr__(self, name):
            return getattr(real, name)

    db._conn = Slow()
    reader = threading.Thread(target=db.prints_without_a_design)
    reader.start()
    assert reading.wait(10)
    closer = threading.Thread(target=db.close)
    closer.start()
    closer.join(0.3)
    still_open = not closed.is_set()
    go_on.set()
    reader.join(10)
    closer.join(10)
    assert still_open and closed.is_set()


def test_a_print_that_names_its_design_is_never_renamed(home):
    from kiln.persistence import get_db

    db = get_db()
    row = db.save_print_outcome({
        "job_id": "j", "printer_name": "p", "outcome": "success", "design_id": "said", "agent_id": "auto",
    })
    assert db.prints_without_a_design() == []
    assert not db.name_the_design_printed(row, design_id="other", version_id="v")
    assert db.get_print_outcome("j")["design_id"] == "said"


def test_on_kilns_servers_nothing_is_read_or_linked(home, monkeypatch):
    """One disk there serves every account: no library on it is anyone's."""
    from kiln import held_versions, made_from, print_links

    model = cube(home / "part.stl")
    _library_only(home, model)
    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
    monkeypatch.setattr(print_links.threading, "Thread", lambda **_kw: pytest.fail("a pass was started"))
    print_links.link_soon()
    assert held_versions.identity([sha(model)]) == {}
    assert held_versions.versions_of("mug") == []
    assert held_versions.search("mug") == []
    assert held_versions.version("v-1") is None
    assert made_from.begin("any", {"part": str(model)}) is None


# ---------------------------------------------------------------------------
# No module opens one of the places by itself
# ---------------------------------------------------------------------------

#: The places themselves, and the one module that reads them all.
OWNERS = {"held_versions.py", "history_vault.py", "design_versions.py"}

#: Who opens one place alone, and what for.  None of these answers which
#: design something is, or whether a design or version exists.  A new line
#: says what the function does with that one place, and why the others cannot
#: change its answer; "it was easier" is a reason to call
#: :mod:`kiln.held_versions` instead.
OPENS_ONE_PLACE = {
    "cli/history_commands.py::_vault": "branches, locks and sending: records only the history holds",
    "cli/main.py::versions_rollback": "writes the new version; the one it copies is found by held_versions",
    "cli/main.py::versions_save": "writes a version saved without a recipe file into the version store",
    "design_recipe.py::_kept_before": "what the file being written over said, in the folder being written",
    "design_recipe.py::list_recipe_versions": "one folder's recipe files; list_design_versions adds the rest",
    "design_recipe.py::save_recipe": "writes a version's recipe file",
    "edit_lineage.py::_keep": "the branch an edit was saved on",
    "edit_lineage.py::_records_naming": "which recipe files of one folder to point at the parent's own copy",
    "history_courier.py::_bring_here": "writes a branch the account sent into the history",
    "history_courier.py::_keep_library_remote": "a saved feature or preset, which only the history holds",
    "history_courier.py::_opened": "hands the history to a caller that writes to it or sends from it",
    "history_courier.py::designs_for_call": "a version the history has not taken in is asked of held_versions",
    "history_courier.py::push": "takes the design into the history, then sends its branches",
    "history_courier.py::push_library": "a saved feature or preset, which only the history holds",
    "history_courier.py::push_library_release": "a saved feature or preset, which only the history holds",
    "history_courier.py::push_release": "a signed release, which only the history holds",
    "history_courier.py::records_for_call": "takes the design into the history, then sends the history's records",
    "history_courier.py::take_delta": "applies an answer from the account to the history",
    "outcome_courier.py::_kept_here": "hands the design locks to locked_here",
    "outcome_courier.py::locked_here": "design locks and branches; a version's design, and a model's, by held_versions",
    "plugins/version_tools.py::_versioned_recipe_path": "a file's name; a version not at it is found by held_versions",
    "served_delete.py::_lock_here": "a design lock, which only the history holds",
    "served_delete.py::copy_here": "takes the design into the history first, then counts its versions",
    "served_delete.py::erase_here": "erases a design from every place, one after the other",
    "version_numbers.py::numbers_in_store": "the numbers one place gave; numbers_on_record adds every other place",
}

_OPENERS = {"HistoryVault", "DesignVersionStore", "_open_version_store"}
_LOOKUPS = {"versions_with_mesh", "design_of_version", "current_recipe"}


def _opens_one_place(node: ast.AST) -> bool:
    if isinstance(node, ast.Call):
        name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        if name in _OPENERS or name in _LOOKUPS:
            return True
    # A recipe file searched for or spelled out, and a query of the tables.
    text = "".join(
        p.value for p in (node.values if isinstance(node, ast.JoinedStr) else [node])
        if isinstance(p, ast.Constant) and isinstance(p.value, str)
    )
    return (
        text.startswith(".kiln_recipe") and ("*" in text or text.startswith(".kiln_recipe.v"))
    ) or "FROM design_versions" in text


def _found() -> set[str]:
    found: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        text = path.read_text(encoding="utf-8")
        if rel in OWNERS or not any(w in text for w in (*_OPENERS, *_LOOKUPS, ".kiln_recipe", "design_versions")):
            continue

        def walk(node: ast.AST, inside: str, rel: str = rel) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inside = node.name
                body = node.body[1:] if ast.get_docstring(node) else node.body
            else:
                body = list(ast.iter_child_nodes(node))
            if inside and _opens_one_place(node):
                found.add(f"{rel}::{inside}")
            for child in body:
                walk(child, inside)

        walk(ast.parse(text), "")
    return found


def test_no_module_opens_one_place_without_saying_what_for():
    found = _found()
    new, gone = sorted(found - set(OPENS_ONE_PLACE)), sorted(set(OPENS_ONE_PLACE) - found)
    assert not new, (
        "These open one of the places a design is kept, and a design can be in another: "
        f"{new}. Ask kiln.held_versions, which reads all three."
    )
    assert not gone, f"Listed here and no longer there: {gone}"


@pytest.mark.parametrize("code", [
    "vault.versions_with_mesh(sha)", "HistoryVault()", "folder.glob('.kiln_recipe*.json')",
    "f'.kiln_recipe.v{n}.json'", "c.execute('SELECT 1 FROM design_versions')", "design_versions.DesignVersionStore()",
])
def test_the_check_sees_each_way_of_opening_one(code):
    assert any(_opens_one_place(node) for node in ast.walk(ast.parse(code)))
