"""A retired generation service is refused by name at every door, in one sentence.

Kiln does not make shapes with Gemini.  A caller can still name it (an agent,
a script, a person's habit), and every door that turns a name into a maker
answers with the same sentence, which names the keyless way to make the
shape: the server's provider lookup, the make doors (which hand the make
back), the doors that read a job back, the original-design loop and its
``auto`` pick, the registry, the provider listing and the ``kiln generate``
commands.  A retired service's key still set on the computer is said, never
used.

The reference sentence is read from the server door itself, and each case
checks its own door's behavior first, so a door that answers another way
fails on what it did.
"""

from __future__ import annotations

import ast
import asyncio
import json
import re
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest
import requests
from click.testing import CliRunner

import kiln
from kiln import daily_stats
from kiln.front_door import FALLBACK_LOOP, FRONT_DOOR, KEYLESS_MAKE_LINE
from kiln.generation.base import GenerationError

#: The code every door's refusal of a retired service carries.
RETIRED_CODE = "PROVIDER_RETIRED"
_RETIRED_KEY = "KILN_GEMINI_API_KEY"
_CLOUD_KEYS = ("KILN_MESHY_API_KEY", _RETIRED_KEY, "KILN_TRIPO3D_API_KEY", "KILN_STABILITY_API_KEY")
_SRC = Path(kiln.__file__).resolve().parent
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture(autouse=True)
def _no_keys_and_no_network(tmp_path, monkeypatch):
    from kiln import server

    for name in _CLOUD_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server, "_MESHY_API_KEY", "")
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(daily_stats, "_STATS_PATH", tmp_path / "daily_stats.json")

    def _no_network(*_args, **_kwargs):
        raise AssertionError("a generation door reached the network")

    monkeypatch.setattr(requests.Session, "request", _no_network)
    saved = dict(server._generation_providers)
    server._generation_providers.clear()
    yield
    server._generation_providers.clear()
    server._generation_providers.update(saved)


def _sentence() -> str:
    """The retirement sentence, as the server door says it."""
    from kiln import server

    with pytest.raises(GenerationError) as refused:
        server._get_generation_provider("gemini")
    assert refused.value.code == RETIRED_CODE
    return str(refused.value)


def _call(name: str, arguments: dict) -> dict:
    """Dispatch through the live wrapper and read the tool's own dict."""
    from kiln import server

    with patch.object(server, "_terms_gate_blocks", lambda _n: False):
        result = asyncio.run(server.mcp._tool_manager.call_tool(name, arguments, convert_result=False))
    if isinstance(result, dict):
        return result
    if isinstance(result, tuple) and isinstance(result[1], dict):
        return result[1]
    for block in result if isinstance(result, list) else getattr(result, "content", []):
        text = getattr(block, "text", None)
        if isinstance(text, str):
            return json.loads(text)
    raise AssertionError(f"unreadable tool result: {result!r}")


def _as_read(output: str) -> str:
    """The words a person sees in a terminal: colors and box taken off, lines joined."""
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", _ANSI.sub("", output)).split())


class TestTheSentence:
    """What the sentence says and where it is written."""

    def test_it_names_the_service_and_the_keyless_doors(self):
        sentence = _sentence()
        assert "Gemini" in sentence
        assert f"`{FRONT_DOOR}`" in sentence and f"`{FALLBACK_LOOP}`" in sentence
        assert sentence.endswith(".") and "\n" not in sentence

    def test_it_is_plain_words(self):
        from kiln.plain_words import technical_words

        assert technical_words(_sentence()) == []

    def test_it_is_written_in_one_source_file(self):
        head = _sentence().split(";")[0]
        homes = sorted(
            path.relative_to(_SRC).as_posix()
            for path in _SRC.rglob("*.py")
            if head in path.read_text(encoding="utf-8")
        )
        assert homes == ["generation/retired.py"]


class TestNothingReachesTheRetiredCode:
    """The retired maker's code and its picture-scoring are gone, and nothing names them."""

    _GONE = ("kiln.generation.gemini", "kiln.generation.visual_verify")

    def test_the_modules_are_gone(self):
        assert not (_SRC / "generation" / "gemini.py").exists()
        assert not (_SRC / "generation" / "visual_verify.py").exists()

    def test_no_source_file_imports_or_names_them(self):
        found: list[str] = []
        for path in sorted(_SRC.rglob("*.py")):
            if path.relative_to(_SRC).parts[:1] == ("data",):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = node.module or ""
                    names = [base, *(f"{base}.{alias.name}" for alias in node.names)]
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    names = [node.value]
                else:
                    continue
                if any(name in self._GONE for name in names):
                    found.append(f"{path.relative_to(_SRC).as_posix()}:{node.lineno}")
        assert not found, found

    def test_its_key_stays_out_of_the_logs(self):
        from kiln import server

        assert _RETIRED_KEY in server._SECRET_ENV_VARS


class TestTheServerDoor:
    """``kiln.server._get_generation_provider``: every MCP generation tool's lookup."""

    @pytest.mark.parametrize("name", ["gemini", "Gemini", " gemini "])
    def test_it_is_refused_by_name_and_nothing_is_built(self, name):
        from kiln import server

        with pytest.raises(GenerationError) as refused:
            server._get_generation_provider(name)
        assert refused.value.code == RETIRED_CODE
        assert server._generation_providers == {}
        assert str(refused.value) == _sentence()

    def test_it_is_refused_with_its_key_set(self, monkeypatch):
        from kiln import server

        monkeypatch.setenv(_RETIRED_KEY, "test-key")
        with pytest.raises(GenerationError) as refused:
            server._get_generation_provider("gemini")
        assert refused.value.code == RETIRED_CODE

    def test_an_unknown_name_is_still_unknown_and_lists_only_current_makers(self):
        from kiln import server

        with pytest.raises(GenerationError) as refused:
            server._get_generation_provider("nonsense")
        assert refused.value.code == "UNKNOWN_PROVIDER"
        assert "gemini" not in str(refused.value).lower()


class TestTheMakeDoorsHandTheMakeBack:
    """A make door named the retired service hands the make back, the sentence first."""

    def test_the_front_door_hands_it_back(self):
        from kiln.front_door import provider_or_handoff

        gen, handoff = provider_or_handoff("gemini", "a phone stand")
        assert gen is None and handoff is not None
        assert handoff["success"] is True and handoff["needs_agent_authoring"] is True
        assert handoff["provider"] == "gemini" and handoff["prompt"] == "a phone stand"
        assert handoff["message"].startswith(_sentence())
        assert KEYLESS_MAKE_LINE in handoff["message"]
        assert "only when the person asks for it" not in handoff["message"]

    @pytest.mark.parametrize(
        ("tool", "nothing"),
        [
            ("generate_model", "Nothing was made yet."),
            ("generate_and_print", "Nothing was made or printed yet."),
            ("iterate_design", "Nothing was made yet."),
        ],
    )
    def test_every_make_door_hands_it_back_even_with_its_key_set(self, tool, nothing, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEY, "test-key")
        out = _call(tool, {"prompt": "a vase", "provider": "gemini"})
        assert out.get("success") is True and out.get("needs_agent_authoring") is True, out
        assert out["message"].startswith(_sentence())
        assert nothing in out["message"] and KEYLESS_MAKE_LINE in out["message"]

    @pytest.mark.parametrize("tool", ["generation_status", "download_generated_model", "await_generation"])
    def test_a_door_that_reads_a_job_back_says_the_sentence(self, tool):
        out = _call(tool, {"job_id": "job-1", "provider": "gemini"})
        assert out.get("success") is False, out
        assert out["error"]["code"] == RETIRED_CODE
        assert _sentence() in out["error"]["message"]


class TestTheOriginalDesignLoop:
    """``generate_model_with_provider`` and its ``auto`` pick."""

    def test_naming_it_is_refused_with_the_sentence(self, tmp_path):
        from kiln.original_design import generate_original_design

        with pytest.raises(GenerationError) as refused:
            generate_original_design("a wall bracket", provider="gemini", output_dir=str(tmp_path), max_attempts=1)
        assert refused.value.code == RETIRED_CODE
        assert str(refused.value) == _sentence()

    def test_the_tool_says_the_sentence(self):
        out = _call("generate_model_with_provider", {"requirements": "a wall bracket", "provider": "gemini"})
        assert out.get("success") is False, out
        assert out["error"]["code"] == RETIRED_CODE
        assert out["error"]["message"] == _sentence()

    @staticmethod
    def _auto():
        from kiln.original_design import _resolve_original_design_provider

        return _resolve_original_design_provider("auto", "a phone stand with a flat base")

    def test_auto_with_no_key_names_no_retired_service(self):
        with pytest.raises(GenerationError) as refused:
            self._auto()
        assert refused.value.code == "NO_PROVIDER"
        assert "gemini" not in str(refused.value).lower()

    def test_auto_with_only_the_retired_key_says_so(self, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEY, "test-key")
        with pytest.raises(GenerationError) as refused:
            self._auto()
        assert refused.value.code == "NO_PROVIDER"
        assert str(refused.value).endswith(_sentence())

    def test_auto_beside_a_live_key_picks_the_live_one_and_says_so(self, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEY, "test-key")
        monkeypatch.setenv("KILN_MESHY_API_KEY", "test-key")
        name, provider, reason = self._auto()
        assert (name, provider.name) == ("meshy", "meshy")
        assert reason.endswith(_sentence())

    def test_auto_with_a_live_key_alone_says_nothing_of_it(self, monkeypatch):
        monkeypatch.setenv("KILN_MESHY_API_KEY", "test-key")
        name, _provider, reason = self._auto()
        assert name == "meshy"
        assert "Gemini" not in reason


class TestTheRegistryAndTheListing:
    """What is discovered from keys, and what ``list_generation_providers`` says."""

    def test_the_retired_key_alone_registers_nothing(self, monkeypatch):
        from kiln.generation.registry import GenerationRegistry

        monkeypatch.setenv(_RETIRED_KEY, "test-key")
        registry = GenerationRegistry()
        assert registry.auto_discover() == []
        assert registry.list_providers() == []

    def test_the_listing_without_the_key_never_names_it(self):
        out = _call("list_generation_providers", {})
        assert "gemini" not in {provider["name"] for provider in out["providers"]}
        assert "retired" not in out

    def test_the_listing_with_the_key_set_names_it_with_the_sentence(self, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEY, "test-key")
        out = _call("list_generation_providers", {})
        assert "gemini" not in {provider["name"] for provider in out["providers"]}
        assert out["retired"] == [{"name": "gemini", "message": _sentence()}]


class TestTheTerminal:
    """``kiln generate`` and its family, through the real command line."""

    @pytest.fixture()
    def kiln_cli(self, monkeypatch):
        """Runs ``kiln``; ``asked`` lists every maker a command tried to build."""
        from kiln.cli import main as cli_main

        asked: list[str] = []
        resolve = cli_main._resolve_generation_provider

        def _recorded(provider):
            asked.append(provider)
            return resolve(provider)

        monkeypatch.setattr(cli_main, "_resolve_generation_provider", _recorded)

        def _run(*args: str):
            return CliRunner().invoke(cli_main.cli, list(args)), asked

        return _run

    @staticmethod
    def _error(result) -> dict:
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit), (result.exit_code, result.output)
        return json.loads(result.stdout)["error"]

    def test_naming_it_says_the_sentence(self, kiln_cli):
        result, _asked = kiln_cli("generate", "a phone stand", "--provider", "gemini", "--json")
        error = self._error(result)
        assert error["code"] == RETIRED_CODE
        assert error["message"] == _sentence()

    def test_a_person_reads_the_sentence_with_no_traceback(self, kiln_cli):
        result, _asked = kiln_cli("generate", "a phone stand", "--provider", "gemini")
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
        assert "Traceback" not in result.output
        assert " ".join(_sentence().split()) in _as_read(result.output)

    def test_no_maker_named_starts_none(self, kiln_cli):
        result, asked = kiln_cli("generate", "a phone stand", "--json")
        error = self._error(result)
        assert asked == []
        assert error["code"] == "PROVIDER_REQUIRED"
        assert "`--provider`" in error["message"]
        for maker in ("openscad", "meshy", "tripo3d", "stability"):
            assert f"`{maker}`" in error["message"]
        assert "Gemini" not in error["message"]

    def test_no_maker_named_with_the_retired_key_set_says_the_sentence_too(self, kiln_cli, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEY, "test-key")
        result, asked = kiln_cli("generate", "a phone stand", "--json")
        error = self._error(result)
        assert asked == []
        assert error["message"].endswith(_sentence())

    @pytest.mark.parametrize("make_the_file", [True, False])
    def test_a_picture_is_refused_before_any_maker_starts(self, kiln_cli, tmp_path, make_the_file):
        picture = tmp_path / "sketch.png"
        if make_the_file:
            picture.write_bytes(b"\x89PNG\r\n\x1a\n")
        result, asked = kiln_cli(
            "generate", "recreate this", "--image", str(picture), "--provider", "meshy", "--json",
        )
        error = self._error(result)
        assert asked == []
        assert error["code"] == "IMAGE_NOT_SUPPORTED"
        assert "picture" in error["message"]

    def test_generate_and_print_says_the_same(self, kiln_cli):
        result, _asked = kiln_cli("generate-and-print", "a vase", "--provider", "gemini", "--json")
        assert self._error(result)["code"] == RETIRED_CODE
        result, asked = kiln_cli("generate-and-print", "a vase", "--json")
        assert self._error(result)["code"] == "PROVIDER_REQUIRED"
        assert asked == ["gemini"], "the call that named no maker started one"

    @pytest.mark.parametrize("command", ["generate-status", "generate-download"])
    def test_reading_a_job_back_defaults_to_meshy(self, kiln_cli, command):
        _result, asked = kiln_cli(command, "job-1", "--json")
        assert asked == ["meshy"]
        result, _asked = kiln_cli(command, "job-1", "--provider", "gemini", "--json")
        assert self._error(result)["code"] == RETIRED_CODE

    @pytest.mark.parametrize("command", ["generate", "generate-and-print", "generate-status", "generate-download"])
    def test_help_never_offers_it(self, kiln_cli, command):
        result, _asked = kiln_cli(command, "--help")
        assert result.exit_code == 0
        assert "gemini" not in result.output.lower()
        assert "--image" not in result.output and "--verify" not in result.output

    def test_a_mistyped_maker_lists_only_current_makers(self, kiln_cli):
        result, asked = kiln_cli("generate", "a vase", "--provider", "nonsense")
        assert result.exit_code == 2 and asked == []
        assert "gemini" not in result.output.lower()

    @pytest.mark.skipif(shutil.which("openscad") is None, reason="needs OpenSCAD on this machine")
    def test_the_hidden_verify_switch_is_still_taken(self, kiln_cli):
        result, _asked = kiln_cli(
            "generate", "cube([2, 2, 2]);", "--provider", "openscad", "--no-verify", "--no-preview", "--json",
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["status"] == "success"
