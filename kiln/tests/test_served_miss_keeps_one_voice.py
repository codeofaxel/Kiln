"""A door's one line about a miss stays one line when the servers' answer
arrives already worded.

The served door wraps an HTTP error in an envelope that carries its own
sentence for the tool in ``error`` and the servers' words in ``why_detail``.
A door that rebuilds its own line from that envelope must take the servers'
words, never the envelope's sentence, or its line grows a second sentence
that names a tool the person never called.
"""

from __future__ import annotations

from kiln import served_answer
from kiln.material_basics import basic_pick_line


def _envelope(status: int, detail: str) -> dict:
    return served_answer.envelope_for_http("material_substitutes", status, {"detail": detail})


def test_a_worded_envelope_gives_the_servers_words_as_the_detail():
    miss = served_answer.classify_answer(_envelope(404, "Not Found"))
    assert miss is not None
    assert miss.detail == "Not Found"


def test_the_door_line_never_names_the_tool_the_envelope_named():
    for status, detail in ((404, "Not Found"), (409, "That request could not be read.")):
        line = basic_pick_line(served_answer.classify_answer(_envelope(status, detail)), feature="material pick")
        assert "material_substitutes" not in line
        assert line.count("Kiln can't") == 1


def test_an_answer_without_a_worded_detail_keeps_its_own_text():
    miss = served_answer.classify_answer({"success": False, "why": "refused", "error": "Not on this plan."})
    assert miss is not None and miss.detail == "Not on this plan."


def test_a_server_without_the_tool_did_not_answer_and_its_name_is_not_said():
    envelope = _envelope(404, "Unknown tool: material_substitutes")
    assert envelope["why"] == "unanswered"
    assert envelope["why_code"] == "NOT_SERVED_HERE"
    assert "said no" not in envelope["error"]
    assert "material_substitutes" not in envelope["why_detail"]
    miss = served_answer.classify_answer(envelope)
    assert miss is not None and miss.cause == "unanswered" and miss.no_answer
    line = basic_pick_line(miss, feature="material pick")
    assert "didn't answer" in line and "said no" not in line
    assert "material_substitutes" not in line


def test_a_retired_tool_keeps_the_servers_words():
    words = "That tool was replaced: ask for the material record instead."
    miss = served_answer.classify_answer(_envelope(404, words))
    assert miss is not None and miss.cause == "refused" and miss.detail == words


# ---------------------------------------------------------------------------
# Signed out: the sign-in sentence names what the person asked for, never the
# served tool behind it.
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from kiln import (  # noqa: E402
    _pro_adaptive_bridge,
    _pro_fetch_bridge,
    _pro_material_limits_bridge,
    _pro_material_pairing_bridge,
    _pro_material_pick_bridge,
    _pro_routing_bridge,
    _pro_substitution_bridge,
)


def _signed_out_misses():
    pick_printer = {"printer_has_enclosure": False, "printer_has_direct_drive": True, "max_hotend_temp_c": 260}
    return {
        _pro_routing_bridge.WIRE_TOOL: lambda: _pro_routing_bridge.pick("a shelf bracket")[1],
        "intent_materials/catalog": lambda: _pro_routing_bridge.catalog()[1],
        _pro_substitution_bridge.WIRE_TOOL: lambda: _pro_substitution_bridge.ask("PLA").miss,
        _pro_material_pairing_bridge.WIRE_TOOL: lambda: _pro_material_pairing_bridge.co_print("pla", "petg")[1],
        _pro_material_pairing_bridge.MIX_TOOL: lambda: _pro_material_pairing_bridge.mix_check(["PLA", "PETG"])[1],
        _pro_material_pick_bridge.FLOOR_WIRE_TOOL: lambda: _pro_material_pick_bridge.pick("a shelf bracket", pick_printer)[1],
        _pro_adaptive_bridge.WIRE_TOOL: lambda: _pro_adaptive_bridge.ask("materials")[1],
        _pro_material_limits_bridge.WIRE_TOOL: lambda: _pro_material_limits_bridge.ask("pla", nozzle_mm=0.4)[1],
        _pro_fetch_bridge.WIRE_TOOL: lambda: _pro_fetch_bridge.ask(
            "look", printer_model="voron_2", backend="moonraker", purpose="support",
        )[1],
    }


@pytest.fixture
def _signed_out_plain_install(monkeypatch):
    import kiln.server as srv

    monkeypatch.setattr(srv, "_served_bearer", lambda: ("", None))
    for bridge in (
        _pro_routing_bridge, _pro_adaptive_bridge, _pro_substitution_bridge, _pro_material_pick_bridge,
    ):
        monkeypatch.setattr(bridge, "_local", lambda *a, _not_here=bridge._NOT_HERE, **k: _not_here)
    monkeypatch.setattr(_pro_material_pick_bridge, "_service_down_until", 0.0)
    monkeypatch.setattr(_pro_material_pick_bridge, "_plan_includes_the_pick", lambda: False)
    monkeypatch.setattr(
        _pro_material_pairing_bridge, "_local_co_print", lambda *a, **k: _pro_material_pairing_bridge._NOT_HERE
    )
    monkeypatch.setattr(
        _pro_material_pairing_bridge, "_local_mix_check", lambda *a, **k: _pro_material_pairing_bridge._NOT_HERE
    )
    monkeypatch.setattr(
        _pro_material_limits_bridge, "_local", lambda *a, **k: _pro_material_limits_bridge._NOT_HERE
    )
    monkeypatch.setattr(_pro_material_limits_bridge, "_service_down_until", 0.0)
    monkeypatch.setattr(_pro_fetch_bridge, "_service_down_until", 0.0)


@pytest.mark.parametrize("wire", sorted(_signed_out_misses()))
def test_a_signed_out_miss_never_names_the_served_tool(wire, _signed_out_plain_install):
    miss = _signed_out_misses()[wire]()
    assert miss is not None and miss.cause == "signed_out", miss
    for name in (wire.split("/")[0], "intent_materials", "material_floor_pick"):
        assert name not in miss.detail, miss.detail
    assert miss.detail.startswith("Kiln"), miss.detail


#: Every name a bridge gives the sign-in sentence for what was asked for.
_SIGN_IN_NAMES = (
    _pro_routing_bridge.SIGN_IN_NAME,
    _pro_material_pick_bridge.SIGN_IN_NAME,
    _pro_material_pick_bridge.PRO_SIGN_IN_NAME,
    _pro_substitution_bridge.SIGN_IN_NAME,
    _pro_adaptive_bridge.SIGN_IN_NAME,
    _pro_material_pairing_bridge.SIGN_IN_NAME,
    _pro_material_pairing_bridge.MIX_SIGN_IN_NAME,
    _pro_material_limits_bridge.SIGN_IN_NAME,
    _pro_fetch_bridge.SIGN_IN_NAME,
)


def test_a_served_call_that_names_no_feature_never_says_its_door(monkeypatch):
    """The sign-in sentence once named the door itself ("printer_fetch_plan
    is free to use"): a call with no plain name for what was asked is said
    as "This"."""
    import kiln.server as srv

    monkeypatch.setattr(srv, "_served_bearer", lambda: ("", None))
    answer = srv._pro_api_call("an_internal_served_door", question="x")
    said = " ".join(str(answer.get(key) or "") for key in ("error", "message", "why_detail"))
    assert "an_internal_served_door" not in said, said
    assert "This is free to use" in said, said


@pytest.mark.parametrize("name", _SIGN_IN_NAMES)
def test_each_sign_in_name_is_one_thing_so_the_sentence_reads(name):
    """The sign-in sentence says "{name} is free to use": a name whose last
    word is a plural reads "...substitutes is free to use"."""
    last = name.split()[-1]
    assert not (last.endswith("s") and not last.endswith("ss")), name


@pytest.mark.parametrize("wire", sorted(_signed_out_misses()))
def test_a_signed_out_miss_says_the_name_with_is(wire, _signed_out_plain_install):
    miss = _signed_out_misses()[wire]()
    subject, sep, _rest = miss.detail.partition(" is free to use")
    assert sep and subject in _SIGN_IN_NAMES, miss.detail


# ---------------------------------------------------------------------------
# A refusal whose ``error`` is a bare code word is said in the servers' own
# sentence, found elsewhere in their answer, at every door.
# ---------------------------------------------------------------------------

_HEADLINE = "Kiln 9.9.9 or newer is required to continue."
#: The two codes the servers name their version floor with.
_FLOOR_CODES = ("UPDATE_REQUIRED", "UPGRADE_REQUIRED")


def _version_floor(code: str, *, headline: bool = True) -> dict:
    """The servers' version floor, as it answers (HTTP 426): the person's
    sentence is in the upgrade block, the ``error`` field is a code word."""
    answer = {"success": False, "error": code.lower(), "code": code}
    if headline:
        answer["upgrade"] = {"headline": _HEADLINE, "target": "9.9.9"}
    return answer


@pytest.mark.parametrize("code", _FLOOR_CODES)
def test_a_code_word_refusal_is_said_in_the_servers_sentence(code):
    miss = served_answer.classify_answer(_version_floor(code))
    assert miss is not None and miss.cause == "refused" and miss.code == code
    assert miss.detail == _HEADLINE


@pytest.mark.parametrize("code", _FLOOR_CODES)
def test_a_code_word_with_no_sentence_beside_it_is_no_reason_rather_than_a_word(code):
    miss = served_answer.classify_answer(_version_floor(code, headline=False))
    assert miss is not None and miss.detail == ""
    line = basic_pick_line(miss, feature="material pick")
    assert code.lower() not in line and "gave no reason" in line


@pytest.mark.parametrize("code", _FLOOR_CODES)
def test_the_version_floor_names_the_fix(code):
    """The servers name the Kiln they need; the fix is the person's own, so
    the sentence ends with it, with or without the servers' sentence, under
    either code."""
    for answer in (_version_floor(code), _version_floor(code, headline=False)):
        line = basic_pick_line(served_answer.classify_answer(answer), feature="material pick")
        assert "Update Kiln and " in line, line
        assert code.lower() not in line


@pytest.mark.parametrize("code", _FLOOR_CODES)
def test_a_floor_with_no_sentence_at_all_is_said_as_an_update(code):
    """A refusal that names the floor and carries no words of its own is
    shown Kiln's own sentence for it, under either code."""
    words = served_answer.read_refusal({"success": False, "code": code}).words()
    assert "needs an update to continue" in words, words


def test_a_code_word_takes_the_message_when_there_is_no_upgrade_block():
    miss = served_answer.classify_answer(
        {"status": "error", "code": "SUSPENDED", "error": "suspended", "message": "This account is paused."}
    )
    assert miss is not None and miss.detail == "This account is paused."


@pytest.mark.parametrize("wire", sorted(_signed_out_misses()))
def test_every_material_bridge_says_the_version_floor_in_words(wire, _signed_out_plain_install, monkeypatch):
    import kiln.server as srv

    monkeypatch.setattr(srv, "_pro_api_call", lambda *_a, **_k: _version_floor("UPDATE_REQUIRED"))
    miss = _signed_out_misses()[wire]()
    assert miss is not None and miss.cause == "refused", miss
    assert miss.detail == _HEADLINE, miss.detail


@pytest.mark.parametrize("code", _FLOOR_CODES)
def test_the_material_doors_never_end_on_the_code_word(code, _signed_out_plain_install, monkeypatch):
    import json

    import kiln.server as srv
    from kiln.material_routing import recommend_material

    monkeypatch.setattr(srv, "_pro_api_call", lambda *_a, **_k: _version_floor(code))
    replies = {
        "find_material_substitute": srv.find_material_substitute("PLA"),
        "recommend_material": recommend_material("a shelf bracket").to_dict(),
    }
    for door, reply in replies.items():
        said = json.dumps(reply)
        assert code.lower() not in said, (door, reply)
        assert _HEADLINE in said, (door, reply)
