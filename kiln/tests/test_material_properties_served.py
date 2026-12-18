"""A material's fuller record reaches the lookups from Kiln's servers.

The public materials file is the floor; the rest of a material's record is
asked one material at a time (``material_properties``) through
:mod:`kiln._pro_material_properties_bridge`.  The server is stood in here,
and kiln-pro is made unimportable, as on a customer's install.

* an answer in hand is merged into the floor, and the floor's own words win;
* each of the four misses (offline, signed out, no answer, refused) answers
  with the floor, ``record_in_hand`` false and one sentence saying why, and
  never reads as the whole record;
* the list never asks per material; the comparison says whose heat figures
  were not in hand.
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
from typing import Any

import pytest

from kiln import _pro_material_properties_bridge as bridge
from kiln import served_answer

#: A record with figures the floor never states, so a reply that carries one
#: read the served record.
_RECORD = {
    "thermal": {"max_service_temp_c": 71, "glass_transition_c": 81, "warping_tendency": "served words"},
    "chemical": {"uv_resistance": "fair", "food_safe": "served words"},
    "bonding": {"hard_to_bond": False},
}

_OFFLINE = socket.gaierror(8, "nodename nor servname provided")
_MISSES: dict[str, Any] = {
    "offline": _OFFLINE,
    "signed_out": {"success": False, "code": "KILN_ACCOUNT_NOT_PAIRED", "error": "Sign in to Kiln."},
    "unanswered": {"success": False, "code": "SERVER_UNREACHABLE", "error": "No answer."},
    "refused": {"success": False, "code": "NOT_FOUND", "error": "Kiln has no record for that material."},
}


def _answer(material: str = "petg") -> dict[str, Any]:
    return {"success": True, "material": material, "record": json.loads(json.dumps(_RECORD))}


def _forget() -> None:
    bridge._answers.clear()
    served_answer._service_down_until, served_answer._service_down_miss = 0.0, None


@pytest.fixture(autouse=True)
def _plain_install(monkeypatch, real_material_properties_door):
    """No kiln-pro on this machine, whatever the test runner has on its path,
    and the record asked through the served door the test stands in."""
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    _forget()
    yield
    _forget()


@pytest.fixture
def served(monkeypatch):
    import kiln.server as srv

    calls: list[dict[str, Any]] = []
    answers: list[Any] = []

    def fake(tool_name, _timeout=None, _asked_by_user=True, _feature=None, **kwargs):
        calls.append({"tool": tool_name, "_asked_by_user": _asked_by_user, **kwargs})
        answer = answers[0] if answers else _answer(kwargs.get("material", ""))
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(srv, "_pro_api_call", fake)
    monkeypatch.setattr(served_answer, "_route_to", lambda _host: False)
    return calls, answers


def _tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    from kiln import server

    server._ensure_internal_tool_plugins_registered()
    reply = asyncio.run(server.mcp.call_tool(name, args))
    if isinstance(reply, tuple):
        reply = reply[0]
    blocks = reply if isinstance(reply, list) else reply.content
    return json.loads(blocks[0].text)


class TestTheBridge:
    def test_the_request_is_one_material(self, served):
        calls, _ = served
        record, miss = bridge.ask("PETG")
        assert miss is None and record == _RECORD
        assert calls == [{"tool": "material_properties", "_asked_by_user": True, "material": "petg"}]

    def test_an_answer_is_kept_and_not_asked_again(self, served):
        calls, _ = served
        bridge.ask("petg")
        assert bridge.kept("petg") == _RECORD
        bridge.ask("petg")
        assert len(calls) == 1

    def test_only_the_record_blocks_travel_on(self, served):
        _, answers = served
        answers.append({**_answer(), "record": {**_RECORD, "sources": {"x": 1}}, "debug": {"y": 2}})
        record, _ = bridge.ask("petg")
        assert set(record) == set(bridge.BLOCKS)

    @pytest.mark.parametrize("cause", sorted(_MISSES))
    def test_each_miss_is_a_miss_and_nothing_is_kept(self, served, cause):
        _, answers = served
        answers.append(_MISSES[cause])
        record, miss = bridge.ask("petg")
        assert record is None and miss is not None and miss.cause == cause
        assert bridge.kept("petg") is None

    def test_the_floor_wins_where_both_speak(self):
        floor = {"thermal": {"warping_tendency": "low"}, "chemical": {"food_safe": "conditional"}}
        merged = bridge.merged(floor, _RECORD)
        assert merged["thermal"] == {"max_service_temp_c": 71, "glass_transition_c": 81, "warping_tendency": "low"}
        assert merged["chemical"]["food_safe"] == "conditional"
        assert merged["bonding"] == {"hard_to_bond": False}


class TestTheLookups:
    def test_an_answer_in_hand_is_merged(self, served):
        from kiln.server import get_material_properties

        result = get_material_properties("petg")
        assert result["success"] is True and result["record_in_hand"] is True
        assert result["material"]["thermal"]["max_service_temp_c"] == 71
        assert result["material"]["chemical"]["food_safe"] != "served words"
        assert "record_note" not in result

    @pytest.mark.parametrize("cause", sorted(_MISSES))
    def test_a_miss_answers_with_the_floor_and_says_so(self, served, cause):
        from kiln.server import get_material_properties

        _, answers = served
        answers.append(_MISSES[cause])
        result = get_material_properties("petg")
        assert result["success"] is True
        assert result["record_in_hand"] is False
        assert result["why"] == cause
        note = result["record_note"]
        assert "fuller record" in note and "not the whole record" in note
        assert "max_service_temp_c" not in result["material"]["thermal"]
        assert result["material"]["chemical"]["food_safe"]

    @pytest.mark.parametrize("cause", sorted(_MISSES))
    def test_the_design_profile_door_says_the_same(self, served, cause):
        _, answers = served
        answers.append(_MISSES[cause])
        result = _tool("get_material_design_profile", {"material": "petg"})
        assert result["success"] is True and result["record_in_hand"] is False and result["why"] == cause
        assert "not the whole record" in result["record_note"]

    def test_the_list_never_asks(self, served):
        calls, _ = served
        result = _tool("list_design_materials", {})
        assert result["success"] is True and not calls
        assert all("max_service_temp_c" not in row for row in result["materials"])

    def test_the_list_shows_a_figure_already_in_hand(self, served):
        bridge.ask("petg")
        result = _tool("list_design_materials", {})
        petg = next(row for row in result["materials"] if row["material_id"] == "petg")
        assert petg["max_service_temp_c"] == 71

    def test_the_comparison_names_whose_heat_figures_were_missing(self, served):
        from kiln.server import compare_material_properties

        _, answers = served
        answers.append(_MISSES["signed_out"])
        result = compare_material_properties("pla", "petg")
        assert result["success"] is True
        assert result["records_in_hand"] == {"pla": False, "petg": False}
        assert result["thermal"]["max_service_temp_c"] == {"pla": None, "petg": None}
        assert "pla and petg" in result["record_note"] and result["why"] == "signed_out"

    def test_the_comparison_reads_each_record_in_hand(self, served):
        from kiln.server import compare_material_properties

        result = compare_material_properties("pla", "petg")
        assert result["records_in_hand"] == {"pla": True, "petg": True}
        assert result["thermal"]["max_service_temp_c"] == {"pla": 71, "petg": 71}
        assert "record_note" not in result
