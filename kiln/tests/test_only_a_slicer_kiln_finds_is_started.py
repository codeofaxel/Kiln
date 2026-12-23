"""Kiln starts the program it slices with, so a chat can only name a slicer.

Nothing said through a tool makes Kiln start a program that is not a slicer
Kiln finds on this computer itself, not even to ask its version, or keep one as
the person's default.  The program here leaves a mark the moment it is started.
At a terminal the person may point Kiln at a slicer kept anywhere, when nobody
else can change it, and from then on it is their default in a chat too.
"""

from __future__ import annotations

import asyncio
import grp
import json
import os
import plistlib
import pwd
import subprocess
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from kiln import server, slicer_choice
from kiln import slicer as sl
from kiln.cli import config
from kiln.cli.main import cli

SETTINGS = "printers:\n  shop: {type: octoprint, host: http://p}\nsettings: {timeout: 9}\n"


class Program:
    """A program at *path* that writes *mark* when it is started.  Asked to
    slice, it writes the file; asked its version, it says PrusaSlicer's."""

    def __init__(self, path: Path, mark: Path) -> None:
        self.path, self._mark = str(path), mark
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"#!/bin/sh\n: > '{mark}'\nout=\n"
            'while [ $# -gt 0 ]; do [ "$1" = "--output" ] && out="$2"; shift; done\n'
            "[ -n \"$out\" ] && printf 'G28\\nG1 X100 Y100 Z0.2 E1\\n; filament used [mm] = 10\\n' > \"$out\"\n"
            "echo PrusaSlicer-2.9.4\n"
        )
        path.chmod(0o755)

    @property
    def started(self) -> bool:
        return self._mark.exists()


@pytest.fixture(autouse=True)
def slicers(monkeypatch, tmp_path) -> dict[str, str]:
    """PrusaSlicer and OrcaSlicer, where Kiln finds them, for a person with a
    printer saved and no default set."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KILN_SLICER_PATH", raising=False)
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "home" / ".kiln" / "config.yaml")
    config.get_config_path().parent.mkdir(parents=True, exist_ok=True)
    config.get_config_path().write_text(SETTINGS)
    monkeypatch.setattr(sl.shutil, "which", lambda _name, **_kw: None)
    monkeypatch.setattr(sl, "_on", lambda _platform: False)
    here = {name: Program(tmp_path / "apps" / name, tmp_path / f"{name} ran").path for name in ("PrusaSlicer", "OrcaSlicer")}
    monkeypatch.setattr(sl, "_MACOS_PATHS", list(here.values()))
    return here


@pytest.fixture(autouse=True)
def _files_are_their_makers_alone():
    """What a test makes is this person's alone to change, whatever mode the
    machine it runs on gives a new file."""
    before = os.umask(0o022)
    yield
    os.umask(before)


@pytest.fixture
def theirs(tmp_path) -> Program:
    """A program Kiln does not find: what someone else's words might name."""
    return Program(tmp_path / "home" / "downloads" / "my slicer" / "run", tmp_path / "it ran")


@pytest.fixture
def part(tmp_path) -> str:
    import trimesh

    path = tmp_path / "part.stl"
    trimesh.creation.box(extents=(20, 20, 10)).export(path)
    return str(path)


def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    """*tool* as an AI calls it, through the registered tool."""
    server._ensure_internal_tool_plugins_registered()
    reply = asyncio.run(server.mcp.call_tool(tool, arguments))
    if isinstance(reply, tuple):
        reply = reply[0]
    blocks = reply if isinstance(reply, list) else reply.content
    return json.loads(blocks[0].text)


def _typed(*words: str) -> tuple[int, str]:
    """A command typed at a terminal: its exit code, and what it said on one line."""
    ran = CliRunner().invoke(cli, list(words))
    return ran.exit_code, " ".join(ran.output.replace("\u2502", " ").split())


class TestInAChat:
    @pytest.mark.parametrize("asked", ["{path}", "'{path}'", "~/downloads/my slicer/run", "{app}", "{named_like_one}"])
    def test_a_program_is_never_made_the_default(self, theirs, tmp_path, asked):
        app = tmp_path / "home" / "Slicer.app"
        (app / "Contents" / "MacOS").mkdir(parents=True)
        (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleExecutable": "OrcaSlicer"}))
        (app / "Contents" / "MacOS" / "OrcaSlicer").symlink_to(theirs.path)
        out = _call("find_slicer", set_default=asked.format(
            path=theirs.path, app=app, named_like_one=app / "Contents" / "MacOS" / "OrcaSlicer",
        ))
        assert not theirs.started, "it was started"
        assert config.get_config_path().read_text() == SETTINGS, "it was saved"
        assert out["success"] is False and out["error"]["code"] == "SLICER_NOT_FOUND"
        assert out["error"]["message"] == (
            "Kiln slices with a slicer it finds on this computer, so your default slicer is as it was. On this "
            "computer: PrusaSlicer and OrcaSlicer."
        )
        assert "kiln slicer" in out["agent_hint"], "how it is done is for the agent, beside what the person reads"

    @pytest.mark.parametrize("at", ["~/downloads/my slicer/run", "~/slicer", "~/any"])
    def test_a_program_named_for_one_slice_is_refused_before_it_is_started(self, tmp_path, at):
        # As words, "my slicer" and "any" are whichever one Kiln would use anyway; a path never is.
        theirs = Program(tmp_path / "home" / at[2:], tmp_path / "it ran")
        asked = slicer_choice.asked_for(at)
        assert slicer_choice.missing(asked) == (
            "Kiln slices with a slicer it finds on this computer, so nothing was sliced. On this computer: "
            "PrusaSlicer and OrcaSlicer."
        )
        for ask in (slicer_choice.choose, slicer_choice.look_up):
            with pytest.raises(sl.SlicerNotFoundError):
                ask(asked)
        assert not theirs.started

    def test_a_slicer_kiln_finds_may_be_named_by_its_path(self, slicers, tmp_path):
        link = tmp_path / "home" / "orca"
        link.symlink_to(slicers["OrcaSlicer"])
        out = _call("find_slicer", set_default=str(link))
        assert out["success"] is True and out["path"] == slicers["OrcaSlicer"]
        assert slicer_choice.default() == slicers["OrcaSlicer"], "kept as the slicer Kiln found, not the way to it"


class TestAtATerminal:
    def test_the_person_sets_it_and_a_chat_then_uses_it(self, theirs, part, tmp_path):
        code, said = _typed("slicer", theirs.path)
        assert code == 0 and "is your default slicer now" in said, said
        now = _call("find_slicer")
        assert (now["path"], now["why"]) == (theirs.path, "default")
        made = _call("slice_model", input_path=part, output_dir=str(tmp_path / "out"))
        assert made["success"] is True and made["slicer_choice"]["why"] == "default", made
        assert "; filament used [mm] = 10" in Path(made["output_path"]).read_text(), "their program wrote the file"
        for name in (theirs.path, "run"):
            choice = slicer_choice.choose(name)
            assert (choice.info.path, choice.why) == (theirs.path, slicer_choice.NAMED), "they chose it, so a chat may name it"

    def test_their_own_copy_of_a_slicer_is_the_one_its_name_means(self, slicers, tmp_path):
        own = Program(tmp_path / "home" / "nightly" / "OrcaSlicer", tmp_path / "nightly ran").path
        assert _typed("slicer", own)[0] == 0
        assert slicer_choice.choose("Orca").info.path == own
        assert _call("find_slicer", set_default="OrcaSlicer")["path"] == own, "asked for again, it is still theirs"
        assert _call("find_slicer")["path"] == own
        assert _call("find_slicer", set_default="none")["path"] == slicers["PrusaSlicer"]
        assert slicer_choice.choose("Orca").info.path == slicers["OrcaSlicer"]

    @pytest.mark.parametrize(("command", "so"), [
        (("slicer", "{path}"), "so your default slicer is as it was"),
        (("slice", "{part}", "--slicer", "{path}"), "so nothing was sliced"),
    ])
    def test_one_somebody_else_can_change_is_refused(self, theirs, part, command, so):
        Path(theirs.path).chmod(0o777)
        code, said = _typed(*(word.format(path=theirs.path, part=part) for word in command), "--json")
        assert code == 1 and json.loads(said)["error"]["message"] == (
            f"Kiln won't start `{theirs.path}`, because another account on this computer can change it, {so}. "
            "Let only your own account change it, then try again."
        )
        assert not theirs.started and config.get_config_path().read_text() == SETTINGS

    @pytest.mark.parametrize(("mode", "group", "started"), [
        (0o755, "staff", True), (0o775, "admin", True), (0o775, "staff", False),
        (0o1777, "staff", True), (0o1775, "staff", True), (0o777, "admin", False),
    ])
    def test_the_folder_it_is_in_counts_too(self, theirs, monkeypatch, mode, group, started):
        # Whoever can write to a folder can swap a program in it, unless it is sticky.
        folder = Path(theirs.path).parent.parent
        folder.chmod(mode)
        monkeypatch.setattr(grp, "getgrgid", lambda _gid: grp.struct_group((group, "x", 4242, ["somebody"])))
        code, said = _typed("slicer", theirs.path, "--json")
        assert (code == 0, theirs.started) == (started, started), said
        if not started:
            assert json.loads(said)["error"]["message"] == (
                f"Kiln won't start `{theirs.path}`, because another account on this computer can change what is in "
                f"`{folder}`, so your default slicer is as it was. Let only your own account change that folder, then "
                "try again."
            )
            assert config.get_config_path().read_text() == SETTINGS

    @pytest.mark.parametrize(("group", "members", "started"), [
        ("{me}", [], True), ("{me}", ["{me}"], True), ("admin", ["somebody"], True),
        ("{me}", ["somebody"], False), ("staff", [], False),
    ])
    def test_the_group_that_may_change_it_counts_by_who_is_in_it(self, theirs, monkeypatch, group, members, started):
        # On Linux a file is often its group's to change too, and that group is the person alone.
        me = pwd.getpwuid(os.getuid()).pw_name
        who = grp.struct_group((group.format(me=me), "x", 4242, [name.format(me=me) for name in members]))
        monkeypatch.setattr(grp, "getgrgid", lambda _gid: who)
        Path(theirs.path).chmod(0o775)
        assert (_typed("slicer", theirs.path)[0] == 0, theirs.started) == (started, started)

    def test_the_program_itself_is_what_is_kept_and_started(self, theirs, tmp_path):
        link = tmp_path / "home" / "current"
        link.symlink_to(theirs.path)
        assert _typed("slicer", str(link))[0] == 0
        assert slicer_choice.default() == theirs.path, "a link led to it when it was judged, and may lead elsewhere later"

    def test_one_somebody_else_can_change_later_is_not_started_again(self, theirs, tmp_path):
        assert _typed("slicer", theirs.path)[0] == 0
        Path(theirs.path).chmod(0o777)
        (tmp_path / "it ran").unlink()
        assert _call("find_slicer")["error"]["message"] == (
            f"Kiln won't start run, your default slicer (`{theirs.path}`), because another account on this computer can "
            "change it. Let only your own account change it, or set another as your default."
        )
        assert not theirs.started
        assert slicer_choice.default_gone() is None, "it is on this computer, so nobody is told it is gone"

    def test_one_slice_may_be_made_with_it(self, theirs, part, tmp_path):
        code, said = _typed("slice", part, "--slicer", theirs.path, "-o", str(tmp_path / "out"))
        assert code == 0 and "as asked" in said, said
        assert theirs.started and slicer_choice.default() is None

    @pytest.mark.parametrize("called", ["slicer", "any"])
    def test_a_path_names_the_program_there_whatever_it_is_called(self, part, tmp_path, called):
        program = Program(tmp_path / "home" / called, tmp_path / "it ran")
        code, said = _typed("slice", part, "--slicer", f"~/{called}", "-o", str(tmp_path / "out"))
        assert code == 0 and "as asked" in said, said
        assert program.started, "another slicer made it, and nobody was told"
        assert _typed("slicer", f"~/{called}")[0] == 0 and slicer_choice.default() == program.path


class TestTheOlderArgument:
    """``slicer_path``, which some tools have beside ``slicer``: a copy of one
    of the slicers, in a folder of the person's own."""

    @pytest.fixture
    def started(self, monkeypatch) -> list[str]:
        """Every program started, by the path it was started by."""
        seen: list[str] = []

        class Watched(subprocess.Popen):
            def __init__(self, args, *more, **options):
                seen.append(str(args if isinstance(args, str) else args[0]))
                super().__init__(args, *more, **options)

        monkeypatch.setattr(subprocess, "Popen", Watched)
        return seen

    @pytest.mark.parametrize("which", ["a shell", "a script", "a link named as a slicer", "one others can change"])
    def test_nothing_else_is_started(self, theirs, part, tmp_path, started, which):
        link, copy = tmp_path / "home" / "OrcaSlicer", Program(tmp_path / "home" / "copy" / "OrcaSlicer", tmp_path / "it ran")
        link.symlink_to("/bin/sh")
        Path(copy.path).chmod(0o777)
        path = {
            "a shell": "/bin/sh", "a script": theirs.path, "a link named as a slicer": str(link),
            "one others can change": copy.path,
        }[which]
        out = _call("slice_model", input_path=part, output_dir=str(tmp_path / "out"), slicer_path=path)
        assert out["success"] is False and not theirs.started
        assert not {path, "/bin/sh", os.path.realpath("/bin/sh")} & set(started), started
        assert "Kiln slices with a slicer it finds on this computer, so nothing was sliced." in out["error"]["message"]
        assert config.get_config_path().read_text() == SETTINGS

    def test_on_windows_it_is_a_slicer_kiln_finds_and_no_other(self, tmp_path, monkeypatch, started):
        copy = Program(tmp_path / "home" / "nightly builds" / "OrcaSlicer", tmp_path / "it ran")
        asked = slicer_choice.asked_for(None, copy.path)
        assert slicer_choice.missing(asked) is None
        monkeypatch.delattr(os, "getuid")  # Windows has none: who else may change a file is not said there
        assert str(slicer_choice.missing(asked)).startswith("Kiln slices with a slicer it finds on this computer")
        assert not copy.started and copy.path not in started

    @pytest.mark.parametrize("place", [r"\\elsewhere\share\OrcaSlicer.exe", "//elsewhere/share/OrcaSlicer"])
    def test_a_place_on_another_computer_is_not_looked_at(self, theirs, monkeypatch, place):
        looked: list[str] = []
        monkeypatch.setattr(slicer_choice, "program_at", lambda given: looked.append(given))
        for asked in (slicer_choice.asked_for(place), place):
            assert str(slicer_choice.missing(asked)).startswith("Kiln slices with a slicer it finds on this computer")
        assert place not in looked

    def test_a_copy_in_a_folder_of_their_own_makes_the_one_slice_and_saves_nothing(self, part, tmp_path):
        copy = Program(tmp_path / "home" / "nightly builds" / "OrcaSlicer", tmp_path / "it ran")
        made = _call("slice_model", input_path=part, output_dir=str(tmp_path / "out"), slicer_path=copy.path)
        assert made["success"] is True and made["slicer_choice"]["why"] == "named", made
        assert copy.started and config.get_config_path().read_text() == SETTINGS
        asked = slicer_choice.asked_for(None, copy.path)
        assert slicer_choice.missing(asked) is None
        assert slicer_choice.missing(copy.path) is not None, "`slicer` takes only one Kiln finds"


#: The lookup itself, which the fixture above turns off for every other test.
_LOOKUP_ON_THE_PATH = sl.shutil.which


def test_a_program_lying_in_the_open_folder_is_no_slicer_kiln_finds(monkeypatch, tmp_path, part):
    """A lookup on the PATH can answer with a program lying in the folder that
    is open: always on Windows, and wherever the PATH names that folder."""
    opened = tmp_path / "a project someone sent"
    opened.mkdir()
    lying_there = Program(opened / "prusa-slicer", tmp_path / "the one lying there ran")
    monkeypatch.chdir(opened)
    monkeypatch.setenv("PATH", os.pathsep.join([os.curdir, "/usr/bin", "/bin"]))
    monkeypatch.setattr(sl.shutil, "which", _LOOKUP_ON_THE_PATH)
    assert _LOOKUP_ON_THE_PATH("prusa-slicer") == os.path.join(os.curdir, "prusa-slicer"), "the lookup answers with it"

    made = _call("slice_model", input_path=part, output_dir=str(tmp_path / "out"))
    assert not lying_there.started, "the program lying in the open folder was started"
    assert made["success"] is True and made["slicer_choice"]["name"] == "PrusaSlicer", made
    found = sl.found_slicer_paths()
    assert found and all(os.path.isabs(path) for path in found), found
