"""A reprint asked for by name takes the one model file called exactly that
and says which file it took.  Several, or only files with the name inside
theirs, are listed unopened and nothing prints.

Every call goes through the server's own dispatcher, and the print step is a
stand-in that records the file it was handed.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import pytest

import kiln.server as srv
from kiln import found_models, runtime_env


@pytest.fixture
def home(tmp_path, monkeypatch):
    here = tmp_path / "home"
    for folder in ("Downloads", "Desktop", "Documents"):
        (here / folder).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(here))
    monkeypatch.setenv("USERPROFILE", str(here))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(srv, "_terms_gate_blocks", lambda _name: False)
    monkeypatch.delenv(runtime_env.HOSTED_ENV_VAR, raising=False)
    return here


@pytest.fixture
def handed(monkeypatch):
    """The files the print step was handed."""
    files: list[str] = []

    def stand_in(**arguments):
        files.append(arguments["file_path"])
        return {"success": True}

    monkeypatch.setattr(srv, "reprint_with_material", stand_in)
    return files


def _model(path: Path, *, age_s: float = 0.0) -> Path:
    path.write_bytes(b"solid part\nendsolid part\n")
    then = time.time() - age_s
    os.utime(path, (then, then))
    return path


def _reprint(name: str, **more) -> dict:
    return asyncio.run(srv.mcp._tool_manager.call_tool(
        "smart_reprint", {"file_name": name, "material_id": "petg", "auto_ams": False, **more},
    ))


def test_the_file_called_exactly_that_wins_over_a_newer_longer_name(home, handed):
    whistle = _model(home / "Downloads" / "whistle.3mf", age_s=9000)
    _model(home / "Downloads" / "whistle stand.3mf")

    reply = _reprint("whistle")

    assert handed == [str(whistle)]
    assert reply["model_path"] == str(whistle)
    assert str(whistle) in reply["file_used"]


def test_a_name_only_inside_another_is_listed_and_nothing_prints(home, handed):
    stand = _model(home / "Downloads" / "whistle stand.3mf")

    reply = _reprint("whistle")

    assert handed == []
    assert reply["success"] is False
    assert reply["error"]["code"] == "WHICH_FILE"
    assert reply["files_that_could_be_it"] == [str(stand)]
    assert str(stand) in reply["error"]["message"]


def test_two_files_of_the_name_are_listed_newest_first_and_nothing_prints(home, handed):
    older = _model(home / "Desktop" / "whistle.stl", age_s=500)
    newer = _model(home / "Downloads" / "whistle.3mf")
    _model(home / "Downloads" / "whistle stand.3mf")

    reply = _reprint("whistle")

    assert handed == []
    assert reply["error"]["code"] == "WHICH_FILE"
    assert reply["files_that_could_be_it"] == [str(newer), str(older)]


def test_a_name_with_its_ending_means_that_kind_of_file(home, handed):
    _model(home / "Desktop" / "whistle.stl")
    wanted = _model(home / "Downloads" / "Whistle.3mf", age_s=500)

    _reprint("whistle.3mf")

    assert handed == [str(wanted)]


def test_a_numbered_download_and_its_original_are_two_files(home, handed):
    _model(home / "Downloads" / "whistle.3mf", age_s=500)
    _model(home / "Downloads" / "whistle (1).3mf")

    reply = _reprint("whistle")

    assert handed == []
    assert len(reply["files_that_could_be_it"]) == 2


def test_a_full_path_is_taken_as_given(home, handed):
    part = _model(home / "Downloads" / "whistle stand.3mf")
    _model(home / "Downloads" / "whistle.3mf")

    reply = _reprint(str(part))

    assert handed == [str(part)]
    assert "file_used" not in reply


def test_a_folder_the_person_adds_is_looked_in(home, handed, tmp_path):
    shelf = tmp_path / "shelf"
    shelf.mkdir()
    part = _model(shelf / "whistle.stl")

    _reprint("whistle", search_dirs=[str(shelf)])

    assert handed == [str(part)]


def test_no_file_of_the_name_is_said_so(home, handed):
    reply = _reprint("whistle")

    assert handed == []
    assert reply["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize("asked", ["whistle", "~/Downloads/whistle.3mf", "~/Downloads/absent.3mf", "FULL"])
def test_the_shared_server_looks_in_no_folder(home, handed, monkeypatch, asked):
    part = _model(home / "Downloads" / "whistle.3mf")
    monkeypatch.setattr(srv, "_check_auth", lambda _scope: None)
    monkeypatch.setenv(runtime_env.HOSTED_ENV_VAR, "1")

    reply = srv.smart_reprint(
        file_name=str(part) if asked == "FULL" else asked, material_id="petg", auto_ams=False,
    )

    assert handed == []
    assert reply["error"]["code"] == "NOT_FOUND"
    assert str(home) not in str(reply)
    assert "Downloads" not in str(reply)


@pytest.mark.parametrize("name", ["", "   ", "*", ".3mf"])
def test_a_name_that_names_nothing_finds_nothing(home, handed, name):
    _model(home / "Downloads" / "whistle.3mf")

    reply = _reprint(name)

    assert handed == []
    assert reply["error"]["code"] == "NOT_FOUND"


def test_the_shared_temp_folder_is_not_looked_in(home, handed, tmp_path, monkeypatch):
    import tempfile

    name = f"kiln-reprint-probe-{os.getpid()}"
    probe = _model(Path(tempfile.gettempdir()) / f"{name}.stl")
    slash_tmp = Path("/tmp") / f"{name}.stl"
    made = not slash_tmp.exists() and os.access("/tmp", os.W_OK)
    if made:
        _model(slash_tmp)
    try:
        reply = _reprint(name)
    finally:
        probe.unlink()
        if made:
            slash_tmp.unlink()

    assert handed == []
    assert reply["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize("asked", ["Downloads/whistle", "/no/such/place/whistle.3mf", "../whistle", "~/Desktop/whistle.3mf"])
def test_a_path_that_is_not_there_is_never_looked_for_elsewhere(home, handed, asked):
    _model(home / "Documents" / "whistle.3mf")

    reply = _reprint(asked)

    assert handed == []
    assert reply["error"]["code"] == "NOT_FOUND"
    assert "Documents" not in str(reply)


def test_a_path_from_the_home_folder_is_taken_as_given(home, handed):
    part = _model(home / "Desktop" / "whistle.3mf")
    _model(home / "Documents" / "whistle.3mf")

    _reprint("~/Desktop/whistle.3mf")

    assert handed == [str(part)]


def test_a_name_alone_is_not_opened_from_the_working_folder(home, handed, tmp_path):
    _model(tmp_path / "whistle.3mf")

    reply = _reprint("whistle.3mf")

    assert handed == []
    assert reply["error"]["code"] == "NOT_FOUND"


def test_a_look_cut_short_never_picks_a_file(home, handed, monkeypatch):
    for n in range(30):
        _model(home / "Downloads" / f"part {n}.stl")
    only_seen = _model(home / "Downloads" / "whistle.3mf")
    _model(home / "Documents" / "whistle.3mf")
    monkeypatch.setattr(found_models, "MOST_READ", 10)

    reply = _reprint("whistle")

    assert handed == []
    assert reply["error"]["code"] in {"WHICH_FILE", "NOT_FOUND"}
    assert "could not look through all of" in reply["error"]["message"]
    assert only_seen.parent.name in reply["error"]["message"]


def test_more_files_than_are_shown_are_counted_in_full(home, handed):
    for n in range(1, 7):
        _model(home / "Downloads" / f"whistle ({n}).3mf", age_s=n)

    reply = _reprint("whistle")

    assert handed == []
    assert len(reply["files_that_could_be_it"]) == found_models.MOST_SHOWN
    assert "There are 6 model files" in reply["error"]["message"]
    assert f"the newest {found_models.MOST_SHOWN}" in reply["error"]["message"]


def test_a_numbered_name_means_that_numbered_file(home, handed):
    _model(home / "Downloads" / "whistle.3mf")
    numbered = _model(home / "Downloads" / "whistle (1).3mf")

    _reprint("whistle (1).3mf")

    assert handed == [str(numbered)]


def test_an_accented_name_is_found_however_it_is_stored(home, handed):
    import unicodedata

    part = _model(home / "Downloads" / (unicodedata.normalize("NFD", "café") + ".3mf"))

    _reprint(unicodedata.normalize("NFC", "café"))

    assert [os.path.realpath(f) for f in handed] == [os.path.realpath(part)]


def test_one_folder_named_two_ways_holds_one_file(home, handed):
    _model(home / "Downloads" / "whistle.3mf")

    _reprint("whistle", search_dirs=[str(home / "Documents" / ".." / "Downloads")])

    assert len(handed) == 1
