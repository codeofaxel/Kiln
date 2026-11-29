"""A make door asked for a cloud provider with no key hands the make back.

Making a model never needs an API key: Kiln compiles OpenSCAD the agent
writes, free, on every tier.  A cloud text-to-3D service is an opt-in for a
person who brings their own key.  So ``generate_model`` (whose default
provider is a cloud one), ``generate_and_print`` and ``iterate_design``
answer a provider with no key set by handing the make back with the keyless
path, never by refusing: a refusal leaves the agent nothing to do but ask the
person for a key they do not need, and counts as a failed call.

Every test drives the registered tool through the live dispatch wrapper,
with the provider classes as they ship (no key in the environment).
"""

from __future__ import annotations

import asyncio
import json
import shutil
from unittest.mock import patch

import pytest

from kiln import daily_stats
from kiln.front_door import KEYLESS_MAKE_LINE

#: The answer's key that says nothing was made and the agent writes the design.
AGENT_AUTHORS_KEY = "needs_agent_authoring"

_CLOUD_KEYS = (
    "KILN_MESHY_API_KEY",
    "KILN_GEMINI_API_KEY",
    "KILN_TRIPO3D_API_KEY",
    "KILN_STABILITY_API_KEY",
)


@pytest.fixture(autouse=True)
def _no_cloud_keys(tmp_path, monkeypatch):
    from kiln import server

    for name in _CLOUD_KEYS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server, "_MESHY_API_KEY", "")
    monkeypatch.setattr(server, "_GEMINI_API_KEY", "")
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    saved = dict(server._generation_providers)
    server._generation_providers.clear()
    monkeypatch.setattr(daily_stats, "_STATS_PATH", tmp_path / "daily_stats.json")
    yield
    server._generation_providers.clear()
    server._generation_providers.update(saved)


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


def _failures() -> dict:
    return daily_stats._read().get("tool_failures", {})


@pytest.mark.parametrize("provider", ["meshy", "gemini", "tripo3d", "stability"])
def test_generate_model_hands_the_make_back_for_every_cloud_provider(provider):
    out = _call("generate_model", {"prompt": "a phone stand with a flat base", "provider": provider})
    assert out["success"] is True, out
    assert out[AGENT_AUTHORS_KEY] is True
    assert out["provider"] == provider
    assert out["prompt"] == "a phone stand with a flat base"
    assert KEYLESS_MAKE_LINE in out["message"]
    assert f"`{provider}`" in out["message"]
    assert "generate_model" not in _failures()


def test_the_default_provider_is_handed_back_too():
    """The call agents actually make: a prompt and nothing else."""
    out = _call("generate_model", {"prompt": "a vase"})
    assert out["success"] is True and out[AGENT_AUTHORS_KEY] is True
    assert "generate_model" not in _failures()


def test_generate_and_print_says_nothing_was_printed():
    out = _call("generate_and_print", {"prompt": "a vase"})
    assert out["success"] is True and out[AGENT_AUTHORS_KEY] is True
    assert out["message"].startswith("Nothing was made or printed yet:")
    assert KEYLESS_MAKE_LINE in out["message"]


def test_iterate_design_hands_the_make_back():
    out = _call("iterate_design", {"prompt": "a vase", "provider": "meshy"})
    assert out["success"] is True and out[AGENT_AUTHORS_KEY] is True
    assert KEYLESS_MAKE_LINE in out["message"]


def test_an_unknown_provider_is_still_refused():
    out = _call("generate_model", {"prompt": "a vase", "provider": "nonsense"})
    assert out["success"] is False
    assert out["error"]["code"] == "UNKNOWN_PROVIDER"


@pytest.mark.skipif(shutil.which("openscad") is None, reason="needs OpenSCAD on this machine")
def test_a_description_sent_to_openscad_fails_and_says_what_to_do():
    """OpenSCAD runs at once: a prompt that does not compile has already
    failed, and the answer says so instead of "job submitted"."""
    out = _call("generate_model", {"prompt": "a phone stand with a flat base", "provider": "openscad"})
    assert out["success"] is False, out
    assert out["error"]["code"] == "GENERATION_FAILED"
    assert "takes OpenSCAD code, not a description" in out["error"]["message"]
    assert KEYLESS_MAKE_LINE in out["error"]["message"]
    assert out["detail"]
    # Code that compiles is still made.
    made = _call("generate_model", {"prompt": "cube([10, 10, 10]);", "provider": "openscad"})
    assert made["success"] is True
    assert made["job"]["status"] == "succeeded"
