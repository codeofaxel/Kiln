"""A design renamed from this computer is called the same in both places it is kept.

Kiln's servers name the copy in the person's Kiln account.  This computer's
copy then takes that name: every version it keeps, and the records a push is
made from.  The design's id, its folder and what it is synced with stay as
they are.  Every rename below runs through the stub an agent's call runs;
only the servers' answer is stood in.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from kiln import design_tie, server, version_numbers
from kiln import history_courier as courier
from kiln.design_names import kept_name
from kiln.history_vault import HistoryVault

OLD, NEW = "Honeycomb pen cup", "Hexagon pen cup"
KEY, LINE = "k2:" + "a" * 64, "k1:" + "a" * 64


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("KILN_DESIGNS_DIR", raising=False)
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    return tmp_path


def _file(home: Path, number: int, *, name: str = OLD, head: bool = True, **more: Any) -> Path:
    """Version *number* of the design ``pen-cup``, kept the way a save keeps one."""
    folder = home / ".kiln" / "designs" / "pen-cup"
    folder.mkdir(parents=True, exist_ok=True)
    recipe = {
        "name": name, "design_id": "pen-cup", "version": number, "version_id": f"v{number}" + "0" * 30,
        "created": f"2026-10-0{number}T12:00:00+00:00", "source_scad": f"cube({number});",
        "parameters": {}, "parts": [], **more,
    }
    for target in (f".kiln_recipe.v{number}.json", *((".kiln_recipe.json",) if head else ())):
        (folder / target).write_text(json.dumps(recipe), encoding="utf-8")
    return folder


def _record() -> None:
    vault = HistoryVault()
    try:
        vault.sync_from_library("pen-cup")
    finally:
        vault.close()


def _names(home: Path) -> dict[str, Any]:
    """The name each file and each record here holds."""
    folder = home / ".kiln" / "designs" / "pen-cup"
    vault = HistoryVault()
    try:
        records = {v: vault.version(v)["recipe"]["name"] for v in sorted(vault.version_ids("pen-cup"))}
    finally:
        vault.close()
    files = {p.name: json.loads(p.read_text(encoding="utf-8"))["name"] for p in folder.glob(".kiln_recipe*.json")}
    return {"files": files, "records": records}


def _renamed_in_the_account(**more: Any) -> dict[str, Any]:
    return {
        "status": "success", "design_id": "pen-cup", "old_design_id": "pen-cup", "name": NEW, "old_name": OLD,
        "id_changed": False, "versions_updated": 2, "note": "It is now called that.", **more,
    }


def _refusal(code: str, why: str | None = None) -> dict[str, Any]:
    return {"status": "error", "code": code, "error": "Said by the servers.", **({"why": why} if why else {})}


@pytest.fixture
def rename(monkeypatch):
    """Rename a design through the stub, the servers answering *answer*."""

    def run(answer: dict[str, Any], name: str = NEW, design_id: str = "pen-cup") -> dict[str, Any]:
        asked: list[tuple[str, dict[str, Any]]] = []

        def servers(tool: str, **call: Any) -> dict[str, Any]:
            asked.append((tool, call))
            return dict(answer)

        monkeypatch.setattr(server, "_pro_api_call", servers)
        out = server.served_tool("rename_design")(old_design_id=design_id, new_design_id=name)
        assert asked == [("rename_design", {"old_design_id": design_id, "new_design_id": name})]
        return out

    return run


class TestTheAccountHoldsTheDesign:
    """Both copies take the name; the id, the folder and the tie stay."""

    def test_every_version_here_takes_the_name_the_servers_gave(self, home, rename):
        _file(home, 1)
        _file(home, 2)
        _record()

        out = rename(_renamed_in_the_account(), name=f"  {NEW} ")

        held = _names(home)
        assert set(held["files"]) == {".kiln_recipe.json", ".kiln_recipe.v1.json", ".kiln_recipe.v2.json"}
        assert set(held["files"].values()) == {NEW} and set(held["records"].values()) == {NEW}
        assert len(held["records"]) == 2
        assert kept_name("pen-cup") == NEW
        assert out == {**_renamed_in_the_account(), "on_this_computer": {"recipe_files_updated": 3}}

    def test_nothing_but_the_name_changes(self, home, rename):
        folder = _file(home, 1)
        tie = {design_tie.KEY_FIELD: KEY, design_tie.LINE_FIELD: LINE, design_tie.ID_FIELD: "pen-cup"}
        (folder / design_tie.TIE_FILE).write_text(json.dumps(tie), encoding="utf-8")
        before = json.loads((folder / ".kiln_recipe.v1.json").read_text(encoding="utf-8"))

        rename(_renamed_in_the_account(design_key=KEY, design_line=LINE))

        after = json.loads((folder / ".kiln_recipe.v1.json").read_text(encoding="utf-8"))
        assert after == {**before, "name": NEW}
        assert [p.name for p in folder.parent.iterdir()] == ["pen-cup"]
        assert design_tie.tie_of(folder) == design_tie.Tie(KEY, LINE, "pen-cup")

    def test_a_version_waiting_to_be_pushed_goes_up_under_the_new_name(self, home, rename, monkeypatch):
        _file(home, 1)
        _file(home, 2)
        _record()
        rename(_renamed_in_the_account())

        sent: dict[str, Any] = {}

        def account(_tool: str, _method: str, path: str, body: Any = None, **_more: Any) -> dict[str, Any]:
            if path.endswith("/branches/push"):
                sent.update(body)
                return {"pushed_versions": [v["version_id"] for v in body["versions"]]}
            return {}

        monkeypatch.setattr(courier, "_request", account)
        assert courier.push("cloud_push_branch", "pen-cup")["status"] == "success"
        assert [s["recipe_dict"]["name"] for s in sent["provenance_sidecars"]] == [NEW, NEW]

    def test_the_next_version_saved_here_goes_by_the_new_name(self, home, rename):
        from kiln.design_recipe import create_recipe, save_recipe

        folder = _file(home, 1)
        rename(_renamed_in_the_account())

        recipe = create_recipe(name="pen-cup", parts=[], source_scad="cube(9);")
        recipe.design_id, recipe.version = "pen-cup", 2
        save_recipe(recipe, str(folder))
        assert json.loads((folder / ".kiln_recipe.v2.json").read_text(encoding="utf-8"))["name"] == NEW

    def test_which_version_is_the_newest_does_not_change(self, home, rename):
        folder = _file(home, 1)
        for number in (2, 3):
            _file(home, number)
        order = {f".kiln_recipe.v{n}.json": 1_760_000_000 + n for n in (1, 2, 3)} | {".kiln_recipe.json": 1_760_000_004}
        for file, second in order.items():
            os.utime(folder / file, (second, second))

        rename(_renamed_in_the_account())

        dates = {p.name: p.stat().st_mtime for p in folder.glob(".kiln_recipe*.json")}
        assert sorted(dates, key=dates.__getitem__) == list(order)
        assert all(abs(dates[file] - second) < 0.01 for file, second in order.items())

    def test_a_reader_that_kept_the_last_name_reads_the_new_one(self, home, rename):
        from kiln import held_versions

        folder = home / ".kiln" / "designs" / "pen-cup"
        _file(home, 1, stl_path=str(folder / "cup.stl"))
        (folder / "cup.stl").write_bytes(b"solid cup\nendsolid cup\n")
        model = held_versions.file_sha256(folder / "cup.stl")
        rename(_renamed_in_the_account())
        assert [v.name for v in held_versions.holding([model])] == [NEW]
        same_length = NEW.replace("Hexagon", "Octagon")

        rename(_renamed_in_the_account(name=same_length))

        assert [v.name for v in held_versions.holding([model])] == [same_length]

    def test_a_piece_of_a_split_keeps_its_own_name(self, home, rename):
        _file(home, 1)
        _file(home, 2, name="left half", head=False, provenance={"piece_of": {"piece": 1}})
        _record()

        rename(_renamed_in_the_account())

        held = _names(home)
        assert held["files"][".kiln_recipe.v2.json"] == "left half" and held["files"][".kiln_recipe.v1.json"] == NEW
        assert sorted(held["records"].values()) == [NEW, "left half"]

    def test_renaming_twice_changes_nothing_more(self, home, rename):
        folder = _file(home, 1)
        _record()
        rename(_renamed_in_the_account())
        once = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.glob(".kiln_recipe*.json")}

        again = rename(_renamed_in_the_account(old_name=NEW, versions_updated=0))

        assert again["status"] == "success" and again["on_this_computer"] == {"recipe_files_updated": 0}
        assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.glob(".kiln_recipe*.json")} == once

    def test_a_design_kept_here_only_as_records_takes_it_too(self, home, rename):
        folder = _file(home, 1)
        _record()
        shutil.rmtree(folder)

        out = rename(_renamed_in_the_account())

        assert out["on_this_computer"] == {"recipe_files_updated": 0}
        assert kept_name("pen-cup") == NEW

    def test_a_recipe_holding_half_a_character_is_renamed_like_any_other(self, home, rename):
        half = "a cup \ud83d"
        folder = _file(home, 1, notes=half)

        out = rename(_renamed_in_the_account())

        assert out["on_this_computer"] == {"recipe_files_updated": 2}
        kept = json.loads((folder / ".kiln_recipe.v1.json").read_text(encoding="utf-8"))
        assert kept["name"] == NEW and kept["notes"] == half

    def test_with_no_copy_here_the_answer_is_the_servers(self, home, rename):
        assert rename(_renamed_in_the_account()) == _renamed_in_the_account()
        assert not (home / ".kiln" / "history_vault.db").exists()


class TestTheAccountDoesNotHoldIt:
    """A design kept on this computer alone is renamed here, and the answer says so."""

    def test_it_is_renamed_here_and_the_answer_says_where(self, home, rename):
        _file(home, 1)
        _record()

        out = rename(_refusal("NOT_FOUND"), name=f" {NEW}  ")

        held = _names(home)
        assert set(held["files"].values()) == {NEW} and set(held["records"].values()) == {NEW}
        assert out == {
            "status": "success", "design_id": "pen-cup", "old_design_id": "pen-cup", "name": NEW, "old_name": OLD,
            "id_changed": False, "on_this_computer": {"recipe_files_updated": 2},
            "note": "Renamed on this computer. This design is not in your Kiln account.",
        }

    def test_renaming_it_twice_is_a_success_both_times(self, home, rename):
        _file(home, 1)
        rename(_refusal("NOT_FOUND"))

        again = rename(_refusal("NOT_FOUND"))

        assert again["status"] == "success" and again["on_this_computer"] == {"recipe_files_updated": 0}

    @pytest.mark.parametrize("spelling", ["Pen-Cup", "./pen-cup", "pen-cup/"])
    def test_another_spelling_of_its_id_is_a_miss_and_renames_nothing(self, home, rename, spelling):
        _file(home, 1)
        _record()
        before = _names(home)

        assert rename(_refusal("NOT_FOUND"), design_id=spelling) == _refusal("NOT_FOUND")

        assert _names(home) == before

    @pytest.mark.parametrize("held", ["an empty folder", "a piece of a split", "a file nothing can read"])
    def test_a_folder_with_nothing_to_rename_is_a_miss(self, home, rename, held):
        folder = _file(home, 1, name="left half", provenance={"piece_of": {"piece": 1}})
        if held == "a piece of a split":
            _record()
        else:
            for file in folder.iterdir():
                file.unlink()
        if held == "a file nothing can read":
            (folder / ".kiln_recipe.json").write_text("{", encoding="utf-8")

        assert rename(_refusal("NOT_FOUND")) == _refusal("NOT_FOUND")

    def test_a_design_kept_in_neither_place_is_still_a_miss(self, home, rename):
        assert rename(_refusal("NOT_FOUND")) == _refusal("NOT_FOUND")


class TestNothingChangesHere:
    """Whenever the account did not take the name, neither does this computer."""

    @pytest.mark.parametrize("answer", [
        _refusal("SERVER_UNREACHABLE", "offline"),
        _refusal("SERVER_UNREACHABLE", "unanswered"),
        _refusal("KILN_ACCOUNT_NOT_PAIRED", "signed_out"),
        _refusal("KILN_SESSION_EXPIRED", "signed_out"),
        _refusal("KILN_API_HTTP_ERROR", "refused"),
        _refusal("INVALID_INPUT"),
        _refusal("RENAME_FAILED"),
    ], ids=lambda a: f"{a['code']}-{a.get('why', 'said')}")
    def test_a_miss_or_a_refused_name(self, home, rename, answer):
        folder = _file(home, 1)
        _record()
        before = {p.name: p.read_bytes() for p in folder.iterdir()}

        assert rename(answer) == answer

        assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
        assert set(_names(home)["records"].values()) == {OLD}

    def test_a_folder_synced_with_a_different_design_keeps_its_name(self, home, rename):
        folder = _file(home, 1)
        tie = {design_tie.KEY_FIELD: KEY, design_tie.LINE_FIELD: LINE, design_tie.ID_FIELD: "pen-cup"}
        (folder / design_tie.TIE_FILE).write_text(json.dumps(tie), encoding="utf-8")
        theirs = _renamed_in_the_account(design_key="k2:" + "b" * 64, design_line="k1:" + "b" * 64)

        out = rename(theirs)

        assert kept_name("pen-cup") == OLD
        assert {k: v for k, v in out.items() if k != "on_this_computer"} == theirs
        assert out["on_this_computer"]["recipe_files_updated"] == 0
        assert "a different design" in out["on_this_computer"]["said"]

    def test_an_answer_that_gives_no_name(self, home, rename):
        _file(home, 1)
        moved = {"status": "success", "old_design_id": "pen-cup", "new_design_id": NEW, "new_directory": "/srv/x"}
        assert rename(moved) == moved
        assert kept_name("pen-cup") == OLD


class TestACopyThatIsBusy:
    """The account has the name; the answer says this computer's copy does not yet."""

    def test_it_is_said_and_a_second_rename_finishes_it(self, home, rename, monkeypatch):
        _file(home, 1)

        @contextmanager
        def held(_folder: Any):
            raise version_numbers._busy()
            yield  # pragma: no cover

        with monkeypatch.context() as busy:
            busy.setattr(version_numbers, "numbers_lock", held)
            out = rename(_renamed_in_the_account())
        assert out["status"] == "success" and out["name"] == NEW
        assert out["on_this_computer"]["recipe_files_updated"] == 0
        assert out["on_this_computer"]["said"] == (
            "This computer's copy hasn't taken the new name yet. Another save of this design is still running, "
            "so nothing was saved. Try again in a moment. Rename it again to finish."
        )
        assert kept_name("pen-cup") == OLD

        assert rename(_renamed_in_the_account(versions_updated=0))["on_this_computer"] == {"recipe_files_updated": 2}
        assert kept_name("pen-cup") == NEW

    def test_a_design_only_here_is_an_error_not_a_success(self, home, rename, monkeypatch):
        _file(home, 1)

        @contextmanager
        def held(_folder: Any):
            raise version_numbers._busy()
            yield  # pragma: no cover

        monkeypatch.setattr(version_numbers, "numbers_lock", held)
        out = rename(_refusal("NOT_FOUND"))
        assert out["status"] == "error" and out["code"] == "RENAME_FAILED" and out["retryable"] is True
        assert kept_name("pen-cup") == OLD

    def test_records_that_cannot_be_written_are_said_in_plain_sentences(self, home, rename, monkeypatch):
        _file(home, 1)
        _record()

        def locked(*_args: Any) -> int:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(HistoryVault, "name_versions", locked)
        out = rename(_renamed_in_the_account())
        assert out["on_this_computer"]["said"] == (
            "This computer's copy hasn't taken the new name yet. Kiln couldn't write to its own records just now. "
            "Rename it again to finish."
        )
