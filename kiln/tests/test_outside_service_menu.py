"""The outside-service make tools are off the menu while no key is attached.

Kiln makes parts with no API key.  With no outside 3D service attached, no
surface that lists tools or suggests a way to make a part may show one of
the tools that drive such a service, or suggest one; a call by name still
answers with the keyless handoff.
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kiln import outside_service_menu as menu
from kiln.generation.registry import _ENV_PROVIDER_MAP

_SERVICE_WORDS = re.compile(r"\bmeshy\b|\btripo3d\b|text-to-3d", re.IGNORECASE)

#: The connected app a request comes from: the door reads which protocol it speaks.
_AN_APP = SimpleNamespace(protocol_version="2025-06-18")


@pytest.fixture
def no_key(monkeypatch):
    for name in _ENV_PROVIDER_MAP:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def with_key(monkeypatch, no_key):
    monkeypatch.setenv("KILN_MESHY_API_KEY", "test-only")


def _listed() -> dict[str, str]:
    """Name -> description of every tool the real ``tools/list`` door answers."""
    import kiln.server as srv
    from kiln.mcp_compat import MCP_SDK_MAJOR, lowlevel_server

    server = lowlevel_server(srv.mcp)

    async def ask():
        if MCP_SDK_MAJOR >= 2:
            return await server.get_request_handler("tools/list").handler(_AN_APP, None)
        from mcp.types import ListToolsRequest

        answer = await server.request_handlers[ListToolsRequest](
            ListToolsRequest(method="tools/list")
        )
        return getattr(answer, "root", answer)

    return {tool.name: tool.description or "" for tool in asyncio.run(ask()).tools}


def test_every_named_tool_is_a_registered_tool():
    import kiln.server as srv

    assert menu.OUTSIDE_SERVICE_TOOLS <= set(srv.mcp._tool_manager._tools)


def test_with_no_key_the_list_shows_none_of_them(no_key):
    listed = _listed()
    assert not (menu.OUTSIDE_SERVICE_TOOLS & set(listed))
    assert "compile_scad" in listed


def test_with_a_key_the_list_shows_all_of_them(with_key):
    assert menu.OUTSIDE_SERVICE_TOOLS <= set(_listed())


def test_with_no_key_no_listed_make_tool_points_at_a_hidden_one(no_key):
    """A description that names a tool the agent cannot see sends it looking
    for a door that is not on its list."""
    hidden = re.compile("|".join(sorted(menu.OUTSIDE_SERVICE_TOOLS)))
    pointing = {
        name: sorted(set(hidden.findall(text)))
        for name, text in _listed().items()
        if getattr(_fn(name), "__module__", "").startswith("kiln.") and hidden.search(text)
    }
    assert not pointing


def test_with_no_key_the_prompt_builder_names_no_outside_service(no_key):
    assert not _SERVICE_WORDS.search(_listed()["build_generation_prompt"])


def _fn(name: str):
    import kiln.server as srv

    tool = srv.mcp._tool_manager._tools.get(name)
    return getattr(tool, "fn", None)


def test_a_call_by_name_still_answers_with_the_keyless_handoff(no_key):
    import kiln.server as srv
    from kiln.front_door import AGENT_AUTHORS_KEY

    srv._generation_providers.pop("meshy", None)
    with patch("kiln.server._MESHY_API_KEY", ""), patch(
        "kiln.server._check_auth", return_value=None
    ):
        answer = _fn("generate_model")(prompt="a small dragon")
    assert answer["success"] is True
    assert answer[AGENT_AUTHORS_KEY] is True


def test_kilns_own_agent_loop_shows_none_of_them_without_a_key(no_key):
    from kiln import agent_loop

    shown = {schema["function"]["name"] for schema in agent_loop.get_all_tool_schemas()}
    assert not (menu.OUTSIDE_SERVICE_TOOLS & shown)
    assert menu.OUTSIDE_SERVICE_TOOLS <= set(agent_loop._ensure_tool_cache())


@patch("kiln.server._check_auth", return_value=None)
def test_the_advisor_suggests_no_outside_service_without_a_key(_auth, no_key):
    advisor = _fn("design_advisor")
    for prompt in ("a dragon sculpture with detailed wings", "something nice for my desk that holds many things at once"):
        answer = advisor(prompt)
        assert answer["recommended_approach"] in ("openscad", "template")
        said = " ".join([answer["approach_reason"], *answer.get("suggested_workflow", [])])
        assert not _SERVICE_WORDS.search(said)
        assert not (menu.OUTSIDE_SERVICE_TOOLS & set(re.findall(r"[a-z_]+", said)))


def test_the_skill_manifest_and_first_steps_suggest_none_of_them():
    from dataclasses import asdict

    from kiln.consumer import get_onboarding
    from kiln.skill_manifest import generate_manifest

    words = str(asdict(generate_manifest())) + str(get_onboarding())
    assert "generate_model(" not in words
