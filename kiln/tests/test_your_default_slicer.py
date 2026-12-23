"""A person sees which slicer Kiln uses, and sets it, from their AI or a terminal.

``find_slicer`` answers "which slicer are you using?" and takes "use OrcaSlicer
from now on"; ``kiln slicer`` does both at a terminal, ``--slicer`` names one
for a single slice, and the lines that name the slicer say whose choice it is.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from kiln import slicer as sl
from kiln import slicer_choice
from kiln.cli import config

ALL_FOUR = {
    "PrusaSlicer": "PrusaSlicer-2.9.4", "OrcaSlicer": "OrcaSlicer-2.3.2",
    "BambuStudio": "BambuStudio-02.09.02.65", "CrealityPrint": "CrealityPrint-7.3.3.6461",
}


@pytest.fixture(autouse=True)
def person(monkeypatch, tmp_path):
    """A person with a Kiln folder of their own and nothing set."""
    monkeypatch.setattr(config, "get_config_path", lambda: tmp_path / "kiln" / "config.yaml")
    monkeypatch.delenv("KILN_SLICER_PATH", raising=False)


@pytest.fixture
def computer(monkeypatch, tmp_path):
    """Puts slicers on this computer, each saying its version, in the order Kiln finds them."""
    monkeypatch.setattr(sl.shutil, "which", lambda _name, **_kw: None)
    monkeypatch.setattr(sl, "_on", lambda _platform: False)

    def install(*names: str) -> dict[str, str]:
        paths = {}
        for name in names:
            program = tmp_path / "apps" / name
            program.parent.mkdir(exist_ok=True)
            program.write_text("#!/bin/sh\nexit 0\n")
            program.chmod(0o755)
            paths[name] = str(program)
        monkeypatch.setattr(sl, "_MACOS_PATHS", list(paths.values()))
        monkeypatch.setattr(sl, "_get_version", lambda path: ALL_FOUR.get(Path(path).name))
        return paths

    return install


def _ask(**arguments: Any) -> dict[str, Any]:
    """``find_slicer`` as an AI calls it, through the registered tool."""
    from kiln import server

    server._ensure_internal_tool_plugins_registered()
    reply = asyncio.run(server.mcp.call_tool("find_slicer", arguments))
    if isinstance(reply, tuple):
        reply = reply[0]
    blocks = reply if isinstance(reply, list) else reply.content
    return json.loads(blocks[0].text)


class TestFromAnAI:
    def test_it_says_which_slicer_why_and_what_else_is_here(self, computer):
        paths = computer(*ALL_FOUR)
        said = _ask()
        assert (said["path"], said["name"], said["version"]) == (
            paths["PrusaSlicer"], "prusaslicer", "PrusaSlicer-2.9.4",
        ), "the keys it always had"
        assert said["why"] == "picked" and said["default"] is None
        assert said["message"] == "You have no default slicer, so Kiln picks PrusaSlicer."
        assert [(one["name"], one["version"]) for one in said["installed"]] == [
            ("PrusaSlicer", "2.9.4"), ("OrcaSlicer", "2.3.2"), ("Bambu Studio", "02.09.02.65"),
            ("Creality Print", "7.3.3.6461"),
        ]

    def test_a_default_is_set_said_used_and_taken_back(self, computer):
        paths = computer(*ALL_FOUR)
        said = _ask(set_default="bambu studio")
        assert said["success"] is True and said["default"] == "Bambu Studio" and said["path"] == paths["BambuStudio"]
        assert said["message"].startswith("Bambu Studio is your default slicer now.")
        assert sl.find_slicer().path == paths["BambuStudio"], "every slice after it uses it"
        assert _ask()["message"] == "Kiln slices with Bambu Studio, your default, unless you name another."
        back = _ask(set_default="none")
        assert back["default"] is None and back["message"] == "You have no default slicer, so Kiln picks PrusaSlicer."

    def test_one_that_is_not_here_is_refused_with_what_is_and_the_default_stays(self, computer):
        computer("PrusaSlicer", "OrcaSlicer")
        _ask(set_default="OrcaSlicer")
        refused = _ask(set_default="Bambu Studio")
        assert refused["success"] is False and refused["error"]["code"] == "SLICER_NOT_FOUND"
        said = refused["error"]["message"]
        assert "so your default slicer is as it was" in said and "PrusaSlicer and OrcaSlicer" in said
        assert "nothing was sliced" not in said, "no slice was asked for"
        assert _ask()["default"] == "OrcaSlicer"

    def test_a_default_that_is_gone_is_said_with_what_is_here(self, computer):
        computer(*ALL_FOUR)
        _ask(set_default="Bambu Studio")
        computer("PrusaSlicer")
        gone = _ask()
        assert gone["error"]["code"] == "SLICER_NOT_FOUND" and gone["default"] == "Bambu Studio"
        assert gone["error"]["message"].startswith("Bambu Studio is your default slicer, and it isn't on this computer")
        assert [one["name"] for one in gone["installed"]] == ["PrusaSlicer"]

    def test_the_shared_server_keeps_nobodys_default(self, computer, monkeypatch):
        computer(*ALL_FOUR)
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        refused = _ask(set_default="OrcaSlicer")
        assert refused["error"]["code"] == "LOCAL_ONLY" and "your own computer" in refused["error"]["message"]
        assert not config.get_config_path().exists()

    def test_two_copies_of_one_slicer_are_both_shown(self, computer, monkeypatch, tmp_path):
        paths = computer("PrusaSlicer")
        second = tmp_path / "older" / "PrusaSlicer"
        second.parent.mkdir()
        second.write_text("#!/bin/sh\nexit 0\n")
        second.chmod(0o755)
        link = tmp_path / "link" / "prusa-slicer"
        link.parent.mkdir()
        link.symlink_to(paths["PrusaSlicer"])
        monkeypatch.setattr(sl, "_MACOS_PATHS", [str(link), paths["PrusaSlicer"], str(second)])
        assert [one["path"] for one in _ask()["installed"]] == [str(link), str(second)], "a link is not a second copy"

    def test_an_app_may_ask_before_it_changes_the_setting(self):
        from kiln import server

        server._ensure_internal_tool_plugins_registered()
        tool = next(tool for tool in asyncio.run(server.mcp.list_tools()) if tool.name == "find_slicer")
        hints = tool.annotations.model_dump(by_alias=True)
        assert hints["readOnlyHint"] is False and hints["destructiveHint"] is False
        for said in ("which slicer are you using", "from now on", "default slicer"):
            assert said in tool.description


def _run(*words: str) -> tuple[int, str]:
    """A command typed at a terminal: its exit code, and what it said on one line."""
    from click.testing import CliRunner

    from kiln.cli.main import cli

    ran = CliRunner().invoke(cli, list(words))
    return ran.exit_code, " ".join(ran.output.replace("\u2502", " ").split())


@pytest.fixture
def handed(monkeypatch, tmp_path) -> list[Any]:
    """The slicer each slice was handed, with nothing really sliced."""
    seen: list[Any] = []

    def slice_file(_path, **kw):
        seen.append(kw.get("slicer_path"))
        out = tmp_path / "part.gcode"
        out.write_text("G28\nG1 X10 Y10 Z0.2 E1\n")
        return sl.SliceResult(success=True, output_path=str(out), message="Sliced part.stl -> part.gcode")

    monkeypatch.setattr(sl, "slice_file", slice_file)
    return seen


@pytest.fixture
def part(tmp_path) -> str:
    import trimesh

    path = tmp_path / "part.stl"
    trimesh.creation.box(extents=(20, 20, 10)).export(path)
    return str(path)


class TestAtATerminal:
    def test_kiln_slicer_shows_what_is_used_and_sets_it(self, computer):
        paths = computer(*ALL_FOUR)
        code, said = _run("slicer")
        assert code == 0 and said.startswith("You have no default slicer, so Kiln picks PrusaSlicer.")
        assert f"Bambu Studio 02.09.02.65 {paths['BambuStudio']}" in said
        assert _run("slicer", "bambu", "studio")[1].startswith("Bambu Studio is your default slicer now.")
        assert sl.find_slicer().path == paths["BambuStudio"]
        assert "Kiln slices with Bambu Studio, your default" in _run("slicer")[1]
        assert _run("slicer", "none") == (0, "You have no default slicer, so Kiln picks PrusaSlicer.")

    def test_a_default_set_before_any_printer_is_added_draws_no_complaint(self, computer, caplog):
        computer(*ALL_FOUR)
        slicer_choice.set_default("OrcaSlicer")
        assert slicer_choice.choose().why == slicer_choice.DEFAULT
        assert "is missing" not in caplog.text

    def test_kiln_slicer_answers_a_program_the_same_way(self, computer):
        computer("PrusaSlicer", "OrcaSlicer")
        _run("slicer", "OrcaSlicer")
        code, said = _run("slicer", "--json")
        assert code == 0 and json.loads(said)["data"]["default"] == "OrcaSlicer"
        code, said = _run("slicer", "Bambu Studio", "--json")
        assert code == 1 and json.loads(said)["error"]["code"] == "SLICER_NOT_FOUND"
        computer("PrusaSlicer")
        code, said = _run("slicer", "--json")
        assert code == 1 and json.loads(said)["error"]["code"] == "SLICER_NOT_FOUND"
        assert [one["name"] for one in json.loads(said)["data"]["installed"]] == ["PrusaSlicer"]

    def test_a_model_given_to_the_wrong_word_is_pointed_at_the_right_one(self, computer, part):
        computer("PrusaSlicer")
        code, said = _run("slicer", part)
        assert code == 2 and f"kiln slice {part}" in said

    def test_a_settings_file_kiln_cannot_read_is_said_and_kept(self, computer):
        computer(*ALL_FOUR)
        path = config.get_config_path()
        path.parent.mkdir(parents=True)
        path.write_text("printers: {shop: {type: bambu, host: 10.0.0.2\n")
        code, said = _run("slicer", "OrcaSlicer", "--json")
        assert code == 1 and json.loads(said)["error"]["code"] == "NOT_SAVED"
        assert path.read_text() == "printers: {shop: {type: bambu, host: 10.0.0.2\n"

    @pytest.mark.parametrize("why", ["named", "default"])
    def test_a_slicer_that_is_not_here_stops_a_slice_before_the_person_is_asked(
        self, computer, monkeypatch, part, handed, why,
    ):
        computer(*ALL_FOUR)
        if why == "default":
            slicer_choice.set_default("Bambu Studio")
        computer("PrusaSlicer")
        monkeypatch.setattr("kiln.cli.main.cli_gate", lambda *a, **kw: pytest.fail("asked before it could slice"))
        named = ["--slicer", "Bambu Studio"] if why == "named" else []
        code, said = _run("slice", part, *named, "--print-after", "--json")
        assert code == 1 and json.loads(said)["error"]["code"] == "SLICER_NOT_FOUND"
        assert "Bambu Studio" in said and "On this computer: PrusaSlicer." in said and handed == []

    @pytest.mark.parametrize("why", ["named", "default"])
    def test_a_slicer_that_is_not_here_stops_a_make_before_it_is_paid_for(self, computer, monkeypatch, why):
        computer(*ALL_FOUR)
        if why == "default":
            slicer_choice.set_default("Bambu Studio")
        computer("PrusaSlicer")
        monkeypatch.setattr(
            "kiln.cli.main._resolve_generation_provider", lambda *_a: pytest.fail("made a model it could not slice"),
        )
        named = ["--slicer", "Bambu Studio"] if why == "named" else []
        code, said = _run("generate-and-print", "a phone stand", "--provider", "meshy", *named, "--json")
        assert code == 1 and json.loads(said)["error"]["code"] == "SLICER_NOT_FOUND"

    def test_the_slicer_named_for_a_make_is_the_one_its_slice_is_handed(self, computer, monkeypatch, part, handed):
        from types import SimpleNamespace

        from kiln.generation import GenerationStatus

        computer(*ALL_FOUR)
        job = SimpleNamespace(id="j", status=GenerationStatus.SUCCEEDED, progress=100, error=None, to_dict=dict)
        maker = SimpleNamespace(
            display_name="OpenSCAD", generate=lambda *_a, **_kw: job,
            download_result=lambda *_a, **_kw: SimpleNamespace(local_path=part, format="stl", file_size_bytes=684, to_dict=dict),
        )
        monkeypatch.setattr("kiln.cli.main._resolve_generation_provider", lambda *_a: maker)
        _run(
            "generate-and-print", "cube(20);", "--provider", "openscad", "--slicer", "orca", "--no-preview",
            "--printer-id", "ender3",
        )
        assert handed == ["orca"]


class TestTheLinesThatNameTheSlicer:
    @pytest.fixture(autouse=True)
    def one_default(self, computer):
        computer(*ALL_FOUR)
        slicer_choice.set_default("OrcaSlicer")

    def _checkup(self) -> dict[str, Any]:
        _code, said = _run("doctor", "--json")
        report = json.loads(said[said.index("{"):])
        checks = report.get("data", report).get("checks")
        return next(one for one in checks if one["name"] == "slicer")

    def test_the_checkup_says_it_is_the_default(self):
        assert self._checkup()["detail"] == "OrcaSlicer 2.3.2, your default"

    def test_the_checkup_says_a_default_that_is_gone(self, computer):
        computer("PrusaSlicer")
        line = self._checkup()
        assert line["ok"] is False and line["detail"].startswith("OrcaSlicer is your default slicer, and it isn't on")

    def test_the_first_run_check_says_it_too(self):
        from kiln.cli.main import _quickstart_verify

        assert {"name": "slicer", "ok": True, "detail": "OrcaSlicer 2.3.2, your default"} in _quickstart_verify()

    def test_kiln_health_says_it_and_keeps_its_keys(self, computer):
        assert "Slicer: OrcaSlicer 2.3.2, your default" in _run("health")[1]
        data = json.loads(_run("health", "--json")[1])["data"]
        assert data["slicer_available"] is True and data["slicer_name"] == "orcaslicer"
        assert data["slicer_version"] == "OrcaSlicer-2.3.2"
        computer("PrusaSlicer")
        assert "OrcaSlicer is your default slicer, and it isn't on this computer" in _run("health")[1]
