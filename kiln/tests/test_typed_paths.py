"""A file named the way a person names one: ``~/Downloads/whistle.3mf`` opens,
and ``whistle.3mf`` is answered with where a file of that name is, unopened.

Every call goes through the server's own dispatcher, the one place every tool
passes, so these hold for a tool added later too.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

import kiln.server as srv
from kiln import found_models, plain_words, runtime_env, typed_paths


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A person's home with the usual folders, and a working folder that is
    not one of them."""
    here = tmp_path / "home"
    for folder in ("Downloads", "Desktop", "Documents"):
        (here / folder).mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("HOME", str(here))
    monkeypatch.setenv("USERPROFILE", str(here))
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(srv, "_terms_gate_blocks", lambda _name: False)
    monkeypatch.delenv(runtime_env.HOSTED_ENV_VAR, raising=False)
    return here


def _cube(path: Path, side: float = 20.0, *, changed: float | None = None) -> Path:
    import trimesh

    trimesh.creation.box((side, side, side)).export(path)
    if changed is not None:
        os.utime(path, (changed, changed))
    return path


def _call(tool: str, **arguments) -> dict:
    return asyncio.run(srv.mcp._tool_manager.call_tool(tool, arguments))


# --- A path from the home folder opens ---------------------------------------


@pytest.mark.parametrize("ending", [".3mf", ".stl"])
def test_a_home_folder_path_reads_as_the_full_one(home, ending):
    part = _cube(home / "Downloads" / f"whistle{ending}")
    typed = _call("validate_and_prepare", input_path=f"~/Downloads/whistle{ending}")
    full = _call("validate_and_prepare", input_path=str(part))
    assert full["model_info"]["dimensions_mm"], "the full path has to be read for this to prove anything"
    assert typed["model_info"] == full["model_info"]
    assert typed["ready_to_print"] == full["ready_to_print"]


def test_the_tool_is_handed_the_full_path_in_every_shape_a_call_takes(home, monkeypatch):
    seen = {}

    def typed_paths_probe(file_path: str, file_paths: str, parts: list[dict], output_path: str, note: str) -> dict:
        seen.update(locals())
        return {"success": True}

    srv.mcp.tool()(typed_paths_probe)
    try:
        _cube(home / "Downloads" / "a.stl")
        _call(
            "typed_paths_probe",
            file_path="~/Downloads/a.stl",
            file_paths=json.dumps(["~/Downloads/a.stl", "b.stl"]),
            parts=[{"file_path": "~/Desktop/c.stl", "name": "c"}],
            output_path="~/Desktop/not made yet.stl",
            note="~/ is my home folder",
        )
    finally:
        srv.mcp._tool_manager._tools.pop("typed_paths_probe", None)
    assert seen["file_path"] == f"{home}/Downloads/a.stl"
    assert json.loads(seen["file_paths"]) == [f"{home}/Downloads/a.stl", "b.stl"]
    assert seen["parts"] == [{"file_path": f"{home}/Desktop/c.stl", "name": "c"}]
    assert seen["output_path"] == f"{home}/Desktop/not made yet.stl"
    assert seen["note"] == "~/ is my home folder"


def test_what_is_not_a_path_is_left_as_typed(home):
    given = {
        "value": "~/s3cret", "file_path": "whistle.3mf", "scad_code": "~/x\ncube(1);",
        "name": "~someone/x.stl", "count": 3, "note": "~/Downloads", "password": "~/",
    }
    assert typed_paths.in_full(given) == given


def test_only_the_path_changes_in_a_list_written_as_text(home):
    _cube(home / "Downloads" / "a.stl")
    typed = '[ {"path":"~/Downloads/a.stl","note":"café","n":1.0,"n":2} ]'
    assert typed_paths.in_full({"parts": typed})["parts"] == typed.replace("~", str(home))
    accented = '["~/Téléchargements/a.stl"]'
    assert typed_paths.in_full({"file_paths": accented})["file_paths"] == accented.replace("~", str(home))


# --- A bare name is answered, never guessed at -------------------------------


@pytest.mark.parametrize("tool", ["validate_and_prepare", "slice_model", "analyze_mesh_geometry"])
def test_a_bare_name_is_told_where_the_file_is_and_nothing_is_opened(home, tool):
    part = str(_cube(home / "Downloads" / "whistle.stl"))
    parameter = "input_path" if tool != "analyze_mesh_geometry" else "file_path"
    opened = []

    def hook(event, args):
        if event == "open" and watching and isinstance(args[0], str) and args[0].endswith("Downloads/whistle.stl"):
            opened.append(args[0])

    watching = True
    sys.addaudithook(hook)
    try:
        answer = _call(tool, **{parameter: "whistle.stl"})
    finally:
        watching = False
    assert answer[typed_paths.FOUND_KEY] == [part]
    assert part in answer["hint"]
    assert answer.get("success") is not True and answer.get("ready_to_print") is not True
    assert opened == []


def test_every_file_of_that_name_is_named_newest_first(home):
    old = _cube(home / "Downloads" / "whistle.stl", changed=1_000_000)
    again = _cube(home / "Downloads" / "whistle (1).stl", changed=2_000_000)
    _cube(home / "Downloads" / "whistle stand.stl")
    _cube(home / "Downloads" / "whistle.3mf")
    answer = _call("validate_and_prepare", input_path="whistle.stl")
    assert answer[typed_paths.FOUND_KEY] == [str(again), str(old)]
    assert "2 files" in answer["hint"]


def test_a_name_found_nowhere_says_where_kiln_looked_and_how_to_name_it(home):
    hint = _call("validate_and_prepare", input_path="whistle.stl")["hint"]
    assert "Downloads, Desktop or Documents" in hint
    assert "~/Downloads/whistle.stl" in hint


def test_a_folder_this_computer_will_not_open_is_said_to_be_unread(home, monkeypatch):
    real = os.scandir

    def scandir(path):
        if str(path).endswith("Downloads"):
            raise PermissionError(1, "Operation not permitted")
        return real(path)

    monkeypatch.setattr(found_models.os, "scandir", scandir)
    hint = _call("validate_and_prepare", input_path="whistle.stl")["hint"]
    assert "It is not in Desktop or Documents" in hint
    assert "did not let Kiln look in Downloads" in hint


def test_an_answer_about_something_else_gains_no_hint(home):
    _cube(home / "Downloads" / "whistle.stl")
    arguments = {"file_path": "whistle.stl"}
    for reply in (
        {"success": False, "error": {"code": "NOT_FOUND", "message": "Printer 'garage' not found."}},
        {"success": False, "error": "Printer model not found: x1c"},
        {"success": True, "message": "Saved."},
        {"success": True, "warning": "whistle.stl was not found, so the standard part was used."},
    ):
        assert typed_paths.say_where("upload_file", arguments, reply) == reply
    missing = {"success": False, "code": "FILE_NOT_FOUND"}
    assert typed_paths.say_where("delete_file", arguments, missing) == missing, "that file is on the printer"


def test_every_sentence_is_plain_words():
    for found in ([], ["/h/Downloads/a.stl"], ["/h/Downloads/a (1).stl", "/h/Downloads/a.stl"]):
        for unread in ([], ["Downloads"], ["Downloads", "Desktop", "Documents"]):
            said = typed_paths._sentence("a.stl", found, unread)
            assert plain_words.technical_words(said) == [], said


def test_a_place_to_write_is_never_answered_with_a_file_that_is_there(home):
    """A folder that is not there to save in: the unrelated file of that name is not offered."""
    _cube(home / "Downloads" / "cube.stl")
    _cube(home / "Downloads" / "out.stl")
    answer = _call(
        "mirror_mesh_model", file_path="~/Downloads/cube.stl", axis="x", output_path="~/no such folder/out.stl",
    )
    assert answer["success"] is False, "the save has to fail for this to prove anything"
    assert "hint" not in answer and typed_paths.FOUND_KEY not in answer
    missing = {"success": False, "code": "FILE_NOT_FOUND"}
    for name in ("output_path", "output_pdf_path", "save_path", "dest_dir", "output_dir"):
        assert typed_paths.say_where("a_tool", {name: "out.stl"}, missing) == missing, name


def test_a_file_on_the_printer_is_not_looked_for_here(home):
    _cube(home / "Downloads" / "whistle.3mf")
    reply = {"success": False, "error": "whistle.3mf was not found on the printer."}
    assert typed_paths.say_where("a_tool", {"file_path": "whistle.3mf"}, reply) == reply
    for tool, given in (("delete_file", {"file_path": "~/x.gcode"}), ("a_tool", {"remote_path": "~/x.gcode"})):
        assert typed_paths.in_full(given, tool) == given


def test_a_reply_keeps_what_it_already_says(home):
    part = str(_cube(home / "Downloads" / "whistle.stl"))
    given = {"file_path": "whistle.stl"}
    missing = {"success": False, "code": "FILE_NOT_FOUND"}
    said = typed_paths.say_where("a_tool", given, {**missing, "hint": "Try the other printer."})
    assert said["hint"].startswith("Try the other printer. ") and part in said["hint"]
    kept = typed_paths.say_where("a_tool", given, {**missing, "hint": {"next": "x"}})
    assert kept["hint"] == {"next": "x"} and kept[typed_paths.FOUND_KEY] == [part]


# --- Kiln's shared servers: the home folder there is nobody's ----------------


@pytest.fixture(params=["the server's own setting", "a hosted block"])
def shared_server(request, home, monkeypatch):
    """The dispatcher as Kiln's shared server runs it, with a file under the
    server's own home that no caller may learn of."""
    _cube(home / "Downloads" / "whistle.stl")
    if request.param == "a hosted block":
        with runtime_env.hosted_multitenant():
            yield home
    else:
        monkeypatch.setenv(runtime_env.HOSTED_ENV_VAR, "1")
        yield home


_looked: list[str] = []
_watching = [False]


def _watch(event, args):
    if _watching[0] and event in ("open", "os.scandir", "os.listdir") and isinstance(args[0], (str, os.PathLike)):
        _looked.append(os.fspath(args[0]))


sys.addaudithook(_watch)


def _call_watched(tool: str, **arguments) -> tuple[dict, list[str]]:
    _looked.clear()
    _watching[0] = True
    try:
        return _call(tool, **arguments), list(_looked)
    finally:
        _watching[0] = False


def test_on_the_shared_server_a_home_folder_path_reaches_the_tool_as_typed(shared_server):
    seen = {}

    def typed_paths_probe(file_path: str, file_paths: str, output_path: str) -> dict:
        seen.update(locals())
        return {"success": True}

    given = {
        "file_path": "~/Downloads/whistle.stl",
        "file_paths": json.dumps(["~/Downloads/whistle.stl"]),
        "output_path": "~/Desktop/out.stl",
    }
    srv.mcp.tool()(typed_paths_probe)
    try:
        _call("typed_paths_probe", **given)
    finally:
        srv.mcp._tool_manager._tools.pop("typed_paths_probe", None)
    assert {k: seen[k] for k in given} == given


@pytest.mark.parametrize("typed", ["~/Downloads/whistle.stl", "whistle.stl", "/nowhere/whistle.stl"])
@pytest.mark.parametrize("tool", ["validate_and_prepare", "analyze_mesh_geometry"])
def test_on_the_shared_server_no_folder_is_looked_in_or_named(shared_server, tool, typed):
    parameter = "input_path" if tool == "validate_and_prepare" else "file_path"
    answer, looked = _call_watched(tool, **{parameter: typed})
    assert answer.get("success") is not True and answer.get("ready_to_print") is not True
    assert typed_paths.FOUND_KEY not in answer and "hint" not in answer
    said = json.dumps(answer, default=str).replace(typed, "")
    assert str(shared_server) not in said and "Downloads" not in said and "Desktop" not in said
    theirs = tuple(str(shared_server / folder) for folder in found_models.NAMED_FOLDERS.values())
    assert [p for p in looked if p.startswith(theirs)] == []


def test_the_same_watch_sees_a_person_s_own_folders_looked_in(home):
    """The control: on a person's own computer the names are read, and no file is opened."""
    part = str(_cube(home / "Downloads" / "whistle.stl"))
    answer, looked = _call_watched("validate_and_prepare", input_path="whistle.stl")
    assert answer[typed_paths.FOUND_KEY] == [part]
    assert str(home / "Downloads") in looked and part not in looked


# --- The command line --------------------------------------------------------


def test_the_command_line_writes_out_what_a_shell_leaves(home):
    _cube(home / "Downloads" / "whistle.stl")
    assert typed_paths.words_in_full(
        ["slice", "~/Downloads/whistle.stl", "--output=~/out.gcode", "--note=~/hello", "~/nothing here", "-p", "a1"]
    ) == [
        "slice", f"{home}/Downloads/whistle.stl", f"--output={home}/out.gcode", "--note=~/hello", "~/nothing here",
        "-p", "a1",
    ]


@pytest.mark.skipif(os.name == "nt", reason="click writes the home folder in full on Windows itself")
def test_a_quoted_home_folder_path_reaches_a_command(home, monkeypatch, capsys):
    from kiln.cli.main import cli

    _cube(home / "Downloads" / "whistle.stl")
    monkeypatch.setattr(sys, "argv", ["kiln", "slice", "~/Downloads/whistle.stl", "--help-me-not"])
    with pytest.raises(SystemExit):
        cli()
    said = capsys.readouterr().err
    assert "help-me-not" in said
    seen = {}
    monkeypatch.setattr(sys, "argv", ["kiln", "slice", "~/Downloads/whistle.stl"])
    monkeypatch.setattr(cli.commands["slice"], "callback", lambda **kw: seen.update(kw))
    with pytest.raises(SystemExit):
        cli()
    assert f"{home}/Downloads/whistle.stl" in [str(v) for v in seen.values()]
