"""A print asked for from an AI app can show its code on this computer.

The print waits on the person's account, which makes the code and checks
it.  This computer's part is to show it: a relayed ``show_print_code`` names
the waiting ask, the code, the printer and the part's size, and the banner is
a print's own.  Nothing relayed is put on the banner as words: the size comes
as three numbers and is worded here, and with no size no code
is shown.  This
computer does not check the code, keeps no answer for it, and no reply
carries it.

Covers the bridge's own list, the call itself, the banner, how often one is
shown, and what the bridge says about having a screen.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from kiln import bridge_client, screen_code
from kiln.bridge_client import (
    BRIDGE_ARGUMENTS,
    BRIDGE_OWN_ARGUMENTS,
    BRIDGE_REFUSED_CODE,
    BRIDGE_TOOLS,
    SHOW_CODE,
    handle_relay_request,
)

_ASK = {"ask": "pnd_one", "code": "4821", "printer_name": "a1", "size_mm": [60, 40, 8.5]}


@pytest.fixture
def home(monkeypatch):
    """This computer: a screen and one printer named ``a1``."""
    import kiln.server as srv

    monkeypatch.setattr(srv, "_get_registry", lambda: {"a1": object()})
    monkeypatch.setattr(srv, "_printer_label_for_a_person", lambda _name: "Bambu Lab A1")
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    screen_code._reset_for_tests()
    shown: list[screen_code.Issued] = []
    monkeypatch.setattr(screen_code, "_show_hook", lambda issued: shown.append(issued) or True)
    monkeypatch.setattr(screen_code, "screen_available", lambda: True)
    ran: list[str] = []

    def relayed(args: dict[str, Any], tool: str = SHOW_CODE) -> dict[str, Any]:
        out = handle_relay_request(
            {"request_id": "r", "tool_name": tool, "args": args},
            call_tool=lambda name, given: ran.append(name) or {"success": True},
            fetch_artifact=lambda _token: pytest.fail("a code fetches no file"),
        )
        return out["result"] if out.get("ok") else {"refused": out["error"]}

    yield relayed, shown, ran
    screen_code._reset_for_tests()


def test_the_handed_code_is_shown_beside_the_part_and_the_printer(home) -> None:
    relayed, shown, ran = home
    reply = relayed(dict(_ASK))
    assert reply["success"] is True and reply["code_shown"] == "shown"
    assert "4821" not in json.dumps(reply), "the code is on the screen, never in a reply"
    assert screen_code.banner_text(shown[0]) == (
        "Kiln print code 4821",
        "Your 60 x 40 x 8.5 mm part on Bambu Lab A1",
        "Type the code in your chat to print it.",
    )
    assert ran == [], "showing a code runs no tool"


def test_this_computer_keeps_nothing_that_could_answer_the_code(home) -> None:
    relayed, shown, ran = home
    relayed(dict(_ASK))
    assert screen_code.answer("4821")["outcome"] == screen_code.WRONG
    assert screen_code.answer("4821").get("nothing_live") is True, "it is not one of this computer's codes"
    assert screen_code.take_answer(shown[0].file_name, "a1") is None
    assert screen_code.status().get("live", []) in ([], 0, None) or "4821" not in json.dumps(screen_code.status())


@pytest.mark.parametrize(
    "change",
    [{"printer_name": "someone-elses"}, {"printer_name": ""}, {"ask": "../x"}, {"ask": "pnd one"}, {"ask": "x" * 81}],
)
def test_an_ask_or_a_printer_that_is_not_this_computers_shows_nothing(home, change) -> None:
    relayed, shown, ran = home
    reply = relayed({**_ASK, **change})
    assert reply["error"]["code"] == "NO_ASK_HERE"
    assert reply["error"]["message"] == "No print is waiting for a code on this computer."
    assert shown == []


@pytest.mark.parametrize("code", ["", "482", "48211", "abcd", "4821 2h", "48 21"])
def test_only_four_digits_are_ever_shown(home, code) -> None:
    relayed, shown, ran = home
    reply = relayed({**_ASK, "code": code})
    assert reply["success"] is True and reply["code_shown"] == "unavailable"
    assert shown == []


@pytest.mark.parametrize(
    "extra",
    ["words", "print_authority", "input_path", "file_name", "display_name", "named", "subject", "detail", "message"],
)
def test_the_bridge_takes_those_four_arguments_and_no_words_for_the_banner(home, extra) -> None:
    relayed, shown, ran = home
    reply = relayed({**_ASK, extra: "x"})
    assert reply["refused"]["code"] == BRIDGE_REFUSED_CODE and reply["refused"]["argument"] == extra
    assert shown == []


@pytest.mark.parametrize(
    "size",
    [
        None, [60, 40], [60, 40, 8, 1], ["60", "40", "8"], [True, 40, 8], [-1, 40, 8], [0, 0, 0],
        [float("nan"), 40, 8], [float("inf"), 40, 8], [1e9, 40, 8], "60 x 40 x 8 mm", {"x": 60},
    ],
)
def test_a_part_with_no_size_gets_no_code(home, size) -> None:
    relayed, shown, ran = home
    args = {**_ASK, "size_mm": size}
    if size is None:
        del args["size_mm"]
    reply = relayed(args)
    assert reply["success"] is True and reply["code_shown"] == "unavailable"
    assert shown == []


@pytest.mark.parametrize(
    ("size", "said"),
    [
        ([60, 40, 8.5], "60 x 40 x 8.5 mm"),
        ([100.4, 2.5, 0.0], "100 x 2.5 x 0 mm"),
        ((9.94, 10, 250.6), "9.9 x 10 x 251 mm"),
    ],
)
def test_the_size_reads_the_way_kiln_says_a_size(size, said) -> None:
    assert screen_code.size_words(size) == said


def test_typed_words_never_come_over_the_bridge(home) -> None:
    relayed, shown, ran = home
    reply = relayed({"words": "4821"}, tool="give_print_code")
    assert reply["refused"]["code"] == BRIDGE_REFUSED_CODE
    assert ran == []


def test_it_is_not_a_tool_and_not_on_the_list_the_web_or_an_app_may_name() -> None:
    from kiln import server

    assert SHOW_CODE not in server.mcp._tool_manager._tools
    assert SHOW_CODE not in BRIDGE_TOOLS and SHOW_CODE not in BRIDGE_ARGUMENTS
    assert dict(BRIDGE_OWN_ARGUMENTS) == {SHOW_CODE: frozenset({"ask", "code", "printer_name", "size_mm"})}
    with pytest.raises(TypeError):
        BRIDGE_OWN_ARGUMENTS["send_gcode"] = frozenset({"commands"})  # type: ignore[index]


def test_the_real_tool_caller_never_runs_it(monkeypatch) -> None:
    """Reached any other way than a relayed frame, the name runs nothing."""
    monkeypatch.setattr("kiln.server.ensure_runtime_config", lambda: None)
    monkeypatch.setattr("kiln.server.register_configured_printers", lambda: None)
    caller = bridge_client._default_tool_caller()
    with pytest.raises(ValueError):
        caller(SHOW_CODE, dict(_ASK))


def test_one_ask_is_shown_again_only_after_a_while_and_a_printer_only_so_often(home, monkeypatch) -> None:
    relayed, shown, ran = home
    assert relayed(dict(_ASK))["code_shown"] == "shown"
    again = relayed(dict(_ASK))
    assert again["code_shown"] == "shown" and len(shown) == 1, "the same ask inside the wait shows no second banner"
    for n in range(screen_code.MAX_ISSUES_PER_HOUR - 1):
        assert relayed({**_ASK, "ask": f"pnd_{n}"})["code_shown"] == "shown"
    over = relayed({**_ASK, "ask": "pnd_over"})
    assert over["code_shown"] == "cooldown" and over["seconds_left"] > 0
    assert len(shown) == screen_code.MAX_ISSUES_PER_HOUR


def test_the_hosted_server_shows_no_code(home, monkeypatch) -> None:
    relayed, shown, ran = home
    monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
    assert relayed(dict(_ASK))["error"]["code"] == "NO_ASK_HERE"
    assert shown == []


def test_a_computer_with_no_screen_says_so(home, monkeypatch) -> None:
    relayed, shown, ran = home
    monkeypatch.setattr(screen_code, "screen_available", lambda: False)
    assert relayed(dict(_ASK))["code_shown"] == "unavailable"


@pytest.mark.parametrize("screen", [True, False])
def test_the_bridge_says_it_shows_codes_only_where_there_is_a_screen(monkeypatch, screen) -> None:
    monkeypatch.setattr(screen_code, "screen_available", lambda: screen)
    sent: list[dict[str, Any]] = []

    class _Socket:
        async def send(self, frame: str) -> None:
            sent.append(json.loads(frame))

    asyncio.run(bridge_client.BridgeClient._announce(object.__new__(bridge_client.BridgeClient), _Socket(), ("a1",)))
    said = sent[0]["announce"]
    assert said["printers"] == ["a1"]
    assert ("shows_codes" in said) is screen, "a computer with no screen says what an older Kiln says"
    assert said.get("shows_codes", False) is screen
