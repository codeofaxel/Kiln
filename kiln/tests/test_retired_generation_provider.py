"""A retired generation service is refused by name at every door, in one sentence.

Kiln does not make shapes with Gemini or Stability AI.  A caller can still
name one (an agent, a script, a person's habit), and every door that turns a
name into a maker answers with that service's sentence, which names the
keyless way to make the shape: the server's provider lookup, the make doors
(which hand the make back), the doors that read a job back, the
original-design loop and its ``auto`` pick, the registry, the provider
listing and the ``kiln generate`` commands.  A retired service's key still set
on the computer is said, never used.

The reference sentence is read from the server door itself, and each case
checks its own door's behavior first, so a door that answers another way
fails on what it did.  Every case runs once for each retired service.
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

#: Each retired service, as a caller types it, and the setting its key was
#: read from.
_RETIRED_KEYS = {
    "gemini": "KILN_GEMINI_API_KEY",
    "stability": "KILN_STABILITY_API_KEY",
}
_RETIRED_NAMES = tuple(_RETIRED_KEYS)

#: The modules each retired service's code lived in.
_GONE_MODULES = {
    "gemini": ("kiln.generation.gemini", "kiln.generation.visual_verify"),
    "stability": ("kiln.generation.stability",),
}

_LIVE_KEYS = ("KILN_MESHY_API_KEY", "KILN_TRIPO3D_API_KEY")
_CLOUD_KEYS = (*_LIVE_KEYS, *_RETIRED_KEYS.values())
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


@pytest.fixture(params=_RETIRED_NAMES)
def retired(request) -> str:
    """One retired service's name, as a caller types it."""
    return request.param


def _sentence(name: str) -> str:
    """The retirement sentence for *name*, as the server door says it."""
    from kiln import server

    with pytest.raises(GenerationError) as refused:
        server._get_generation_provider(name)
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


def _names_no_retired_service(text: str) -> bool:
    lowered = text.lower()
    return not any(name in lowered for name in _RETIRED_NAMES)


class TestTheSentence:
    """What the sentence says and where it is written."""

    def test_the_retired_services_are_these(self):
        from kiln.generation.retired import RETIRED_KEY_ENV, RETIRED_PROVIDERS

        assert set(RETIRED_PROVIDERS) == set(_RETIRED_NAMES)
        assert RETIRED_KEY_ENV == _RETIRED_KEYS

    def test_it_names_the_service_and_the_keyless_doors(self, retired):
        sentence = _sentence(retired)
        assert retired in sentence.lower()
        assert f"`{FRONT_DOOR}`" in sentence and f"`{FALLBACK_LOOP}`" in sentence
        assert sentence.endswith(".") and "\n" not in sentence

    def test_it_is_plain_words(self, retired):
        from kiln.plain_words import technical_words

        assert technical_words(_sentence(retired)) == []

    def test_it_is_written_in_one_source_file(self, retired):
        sentence = _sentence(retired)
        head = sentence[: sentence.lower().index(retired)]
        homes = sorted(
            path.relative_to(_SRC).as_posix()
            for path in _SRC.rglob("*.py")
            if head in path.read_text(encoding="utf-8")
        )
        assert homes == ["generation/retired.py"]


class TestNothingReachesTheRetiredCode:
    """The retired makers' code is gone, and nothing names it."""

    def test_the_modules_are_gone(self, retired):
        for module in _GONE_MODULES[retired]:
            assert not (_SRC / Path(*module.split(".")[1:])).with_suffix(".py").exists(), module

    def test_no_source_file_imports_or_names_them(self, retired):
        gone = _GONE_MODULES[retired]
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
                if any(name in gone for name in names):
                    found.append(f"{path.relative_to(_SRC).as_posix()}:{node.lineno}")
        assert not found, found

    def test_the_gemini_key_stays_out_of_the_logs(self):
        from kiln import server

        assert _RETIRED_KEYS["gemini"] in server._SECRET_ENV_VARS


class TestTheServerDoor:
    """``kiln.server._get_generation_provider``: every MCP generation tool's lookup."""

    def test_it_is_refused_by_name_and_nothing_is_built(self, retired):
        from kiln import server

        for spelling in (retired, retired.title(), f" {retired} "):
            with pytest.raises(GenerationError) as refused:
                server._get_generation_provider(spelling)
            assert refused.value.code == RETIRED_CODE, spelling
            assert server._generation_providers == {}
            assert str(refused.value) == _sentence(retired)

    def test_it_is_refused_with_its_key_set(self, retired, monkeypatch):
        from kiln import server

        monkeypatch.setenv(_RETIRED_KEYS[retired], "test-key")
        with pytest.raises(GenerationError) as refused:
            server._get_generation_provider(retired)
        assert refused.value.code == RETIRED_CODE

    def test_an_unknown_name_is_still_unknown_and_lists_only_current_makers(self):
        from kiln import server

        with pytest.raises(GenerationError) as refused:
            server._get_generation_provider("nonsense")
        assert refused.value.code == "UNKNOWN_PROVIDER"
        assert _names_no_retired_service(str(refused.value))


class TestTheMakeDoorsHandTheMakeBack:
    """A make door named a retired service hands the make back, the sentence first."""

    def test_the_front_door_hands_it_back(self, retired):
        from kiln.front_door import provider_or_handoff

        gen, handoff = provider_or_handoff(retired, "a phone stand")
        assert gen is None and handoff is not None
        assert handoff["success"] is True and handoff["needs_agent_authoring"] is True
        assert handoff["provider"] == retired and handoff["prompt"] == "a phone stand"
        assert handoff["message"].startswith(_sentence(retired))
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
    def test_every_make_door_hands_it_back_even_with_its_key_set(self, retired, tool, nothing, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEYS[retired], "test-key")
        out = _call(tool, {"prompt": "a vase", "provider": retired})
        assert out.get("success") is True and out.get("needs_agent_authoring") is True, out
        assert out["message"].startswith(_sentence(retired))
        assert nothing in out["message"] and KEYLESS_MAKE_LINE in out["message"]

    @pytest.mark.parametrize("tool", ["generation_status", "download_generated_model", "await_generation"])
    def test_a_door_that_reads_a_job_back_says_the_sentence(self, retired, tool):
        out = _call(tool, {"job_id": "job-1", "provider": retired})
        assert out.get("success") is False, out
        assert out["error"]["code"] == RETIRED_CODE
        assert _sentence(retired) in out["error"]["message"]


class TestTheOriginalDesignLoop:
    """``generate_model_with_provider`` and its ``auto`` pick."""

    def test_naming_it_is_refused_with_the_sentence(self, retired, tmp_path):
        from kiln.original_design import generate_original_design

        with pytest.raises(GenerationError) as refused:
            generate_original_design("a wall bracket", provider=retired, output_dir=str(tmp_path), max_attempts=1)
        assert refused.value.code == RETIRED_CODE
        assert str(refused.value) == _sentence(retired)

    def test_the_tool_says_the_sentence(self, retired):
        out = _call("generate_model_with_provider", {"requirements": "a wall bracket", "provider": retired})
        assert out.get("success") is False, out
        assert out["error"]["code"] == RETIRED_CODE
        assert out["error"]["message"] == _sentence(retired)

    @staticmethod
    def _auto():
        from kiln.original_design import _resolve_original_design_provider

        return _resolve_original_design_provider("auto", "a phone stand with a flat base")

    def test_auto_with_no_key_names_no_retired_service(self):
        with pytest.raises(GenerationError) as refused:
            self._auto()
        assert refused.value.code == "NO_PROVIDER"
        assert _names_no_retired_service(str(refused.value))

    def test_auto_with_only_the_retired_key_says_so(self, retired, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEYS[retired], "test-key")
        with pytest.raises(GenerationError) as refused:
            self._auto()
        assert refused.value.code == "NO_PROVIDER"
        assert str(refused.value).endswith(_sentence(retired))

    def test_auto_with_every_retired_key_says_each(self, monkeypatch):
        for key in _RETIRED_KEYS.values():
            monkeypatch.setenv(key, "test-key")
        with pytest.raises(GenerationError) as refused:
            self._auto()
        assert refused.value.code == "NO_PROVIDER"
        for name in _RETIRED_NAMES:
            assert _sentence(name) in str(refused.value)

    def test_auto_beside_a_live_key_picks_the_live_one_and_says_so(self, retired, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEYS[retired], "test-key")
        monkeypatch.setenv("KILN_MESHY_API_KEY", "test-key")
        name, provider, reason = self._auto()
        assert (name, provider.name) == ("meshy", "meshy")
        assert reason.endswith(_sentence(retired))

    def test_auto_with_a_live_key_alone_says_nothing_of_it(self, monkeypatch):
        monkeypatch.setenv("KILN_MESHY_API_KEY", "test-key")
        name, _provider, reason = self._auto()
        assert name == "meshy"
        assert _names_no_retired_service(reason)


class TestTheRegistryAndTheListing:
    """What is discovered from keys, and what ``list_generation_providers`` says."""

    def test_the_retired_key_alone_registers_nothing(self, retired, monkeypatch):
        from kiln.generation.registry import GenerationRegistry

        monkeypatch.setenv(_RETIRED_KEYS[retired], "test-key")
        registry = GenerationRegistry()
        assert registry.auto_discover() == []
        assert registry.list_providers() == []

    def test_the_listing_without_the_key_never_names_it(self):
        out = _call("list_generation_providers", {})
        listed = {provider["name"] for provider in out["providers"]}
        assert not listed & set(_RETIRED_NAMES)
        assert "retired" not in out

    def test_the_listing_with_the_key_set_names_it_with_the_sentence(self, retired, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEYS[retired], "test-key")
        out = _call("list_generation_providers", {})
        assert retired not in {provider["name"] for provider in out["providers"]}
        assert out["retired"] == [{"name": retired, "message": _sentence(retired)}]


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

    def test_naming_it_says_the_sentence(self, retired, kiln_cli):
        result, _asked = kiln_cli("generate", "a phone stand", "--provider", retired, "--json")
        error = self._error(result)
        assert error["code"] == RETIRED_CODE
        assert error["message"] == _sentence(retired)

    def test_a_person_reads_the_sentence_with_no_traceback(self, retired, kiln_cli):
        result, _asked = kiln_cli("generate", "a phone stand", "--provider", retired)
        assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
        assert "Traceback" not in result.output
        assert " ".join(_sentence(retired).split()) in _as_read(result.output)

    def test_no_maker_named_starts_none(self, kiln_cli):
        result, asked = kiln_cli("generate", "a phone stand", "--json")
        error = self._error(result)
        assert asked == []
        assert error["code"] == "PROVIDER_REQUIRED"
        assert "`--provider`" in error["message"]
        for maker in ("openscad", "meshy", "tripo3d"):
            assert f"`{maker}`" in error["message"]
        assert _names_no_retired_service(error["message"])

    def test_no_maker_named_with_the_retired_key_set_says_the_sentence_too(self, retired, kiln_cli, monkeypatch):
        monkeypatch.setenv(_RETIRED_KEYS[retired], "test-key")
        result, asked = kiln_cli("generate", "a phone stand", "--json")
        error = self._error(result)
        assert asked == []
        assert error["message"].endswith(_sentence(retired))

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

    def test_generate_and_print_says_the_same(self, retired, kiln_cli):
        result, _asked = kiln_cli("generate-and-print", "a vase", "--provider", retired, "--json")
        assert self._error(result)["code"] == RETIRED_CODE
        result, asked = kiln_cli("generate-and-print", "a vase", "--json")
        assert self._error(result)["code"] == "PROVIDER_REQUIRED"
        assert asked == [retired], "the call that named no maker started one"

    @pytest.mark.parametrize("command", ["generate-status", "generate-download"])
    def test_reading_a_job_back_defaults_to_meshy(self, retired, kiln_cli, command):
        _result, asked = kiln_cli(command, "job-1", "--json")
        assert asked == ["meshy"]
        result, _asked = kiln_cli(command, "job-1", "--provider", retired, "--json")
        assert self._error(result)["code"] == RETIRED_CODE

    @pytest.mark.parametrize("command", ["generate", "generate-and-print", "generate-status", "generate-download"])
    def test_help_never_offers_it(self, kiln_cli, command):
        result, _asked = kiln_cli(command, "--help")
        assert result.exit_code == 0
        assert _names_no_retired_service(result.output)
        assert "--image" not in result.output and "--verify" not in result.output

    def test_a_mistyped_maker_lists_only_current_makers(self, kiln_cli):
        result, asked = kiln_cli("generate", "a vase", "--provider", "nonsense")
        assert result.exit_code == 2 and asked == []
        assert _names_no_retired_service(result.output)

    @pytest.mark.skipif(shutil.which("openscad") is None, reason="needs OpenSCAD on this machine")
    def test_the_hidden_verify_switch_is_still_taken(self, kiln_cli):
        result, _asked = kiln_cli(
            "generate", "cube([2, 2, 2]);", "--provider", "openscad", "--no-verify", "--no-preview", "--json",
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout)["status"] == "success"
