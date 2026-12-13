"""The spool swap plan, asked of Kiln's servers.

Wiring tests: the served answer is faked at the one function that calls
the servers (``kiln.server._pro_api_call``); nothing here reaches them.  A
plan comes back as it was given; each of the four misses (offline, signed
out, no answer, refused) is said in the shared voice, invents no plan, and
says the file still prints in one color.  The request carries numbers,
colors and the printer model only.
"""

from __future__ import annotations

import errno
import json
import socket
from pathlib import Path

import pytest

import kiln.server as srv
from kiln import _pro_color_swap_bridge as bridge
from kiln import served_answer

PLAN = {
    "schema": "color_swap_plan/1",
    "success": True,
    "kind": "by_height",
    "swap": {
        "ok": True, "count": 1,
        "first": {"slot": 1, "color": "#CC2222", "color_words": "red"},
        "changes": [{"after_mm": 4.0, "slot": 2, "color": "#EEEEEE", "color_words": "white", "lines": ["M600"]}],
        "why_not": None,
    },
    "say": "This prints in two colors if you swap the spool once, at 4 mm.",
    "choices": [{"id": "swap", "say": "Print it with one spool swap."}, {"id": "one_color", "say": "Print it in red."}],
    "stay_with_printer": True,
    "hides": None,
}

REQUEST = {
    "schema": "color_swap_request/1",
    "printer": {"model": "bambu_a1_mini", "one_feed": True, "connection": None, "loaded_color": None},
    "file": {"height_mm": 8.0, "painted": False, "filaments": []},
    "layer_height_mm": None,
}


def _answering(monkeypatch, answer=None, raises: BaseException | None = None) -> list[dict]:
    asked: list[dict] = []

    def fake(tool_name, /, **kwargs):
        asked.append({"tool": tool_name, **kwargs})
        if raises is not None:
            raise raises
        return answer

    monkeypatch.setattr(srv, "_pro_api_call", fake)
    return asked


def test_a_plan_comes_back_as_it_was_given(monkeypatch) -> None:
    asked = _answering(monkeypatch, PLAN)
    plan = bridge.plan_for(REQUEST, asked_by_person=True)
    assert plan["success"] is True and plan["kind"] == "by_height"
    assert plan["swap"]["ok"] is True and plan["swap"]["changes"] == PLAN["swap"]["changes"]
    assert plan["say"] == PLAN["say"] and [c["id"] for c in plan["choices"]] == ["swap", "one_color"]
    assert asked == [{"tool": "plan_color_swaps", "_asked_by_user": True, "_feature": "Kiln's spool swap plan",
                      "request": REQUEST}]


def _miss_said(plan: dict) -> str:
    assert plan["success"] is False and plan["planned"] is False
    assert plan["code"] == bridge.UNAVAILABLE_CODE
    assert "swap" not in plan and "choices" not in plan, "a miss never invents a plan"
    text = plan["error"]
    assert "Kiln can't get that plan right now because" in text
    assert "the file still prints in one color" in text.lower()
    return text


def test_offline(monkeypatch) -> None:
    _answering(monkeypatch, raises=OSError(errno.ENETUNREACH, "Network is unreachable"))
    plan = bridge.plan_for(REQUEST)
    assert plan["why"] == "offline"
    assert "this computer is offline" in _miss_said(plan)


def test_signed_out(monkeypatch) -> None:
    _answering(monkeypatch, {"success": False, "code": "KILN_ACCOUNT_NOT_PAIRED", "error": "Sign in to Kiln."})
    plan = bridge.plan_for(REQUEST)
    assert plan["why"] == "signed_out"
    assert "Kiln is signed out" in _miss_said(plan)


def test_no_answer(monkeypatch) -> None:
    _answering(monkeypatch, raises=ConnectionResetError("reset"))
    plan = bridge.plan_for(REQUEST)
    assert plan["why"] == "unanswered" and plan["retryable"] is True
    assert "didn't answer" in _miss_said(plan)


def test_refused(monkeypatch) -> None:
    _answering(monkeypatch, {"success": False, "code": "INVALID_INPUT", "error": "That file is too large to plan."})
    plan = bridge.plan_for(REQUEST)
    assert plan["why"] == "refused"
    text = _miss_said(plan)
    assert "said no" in text and "too large to plan" in text


@pytest.mark.parametrize("answer", [
    None,
    {"success": True},
    {**PLAN, "schema": "color_swap_plan/9"},
    {**PLAN, "kind": "teleport"},
    {**PLAN, "say": ""},
    {**PLAN, "swap": "yes"},
])
def test_an_answer_that_is_not_a_plan_is_no_answer(monkeypatch, answer) -> None:
    _answering(monkeypatch, answer)
    _miss_said(bridge.plan_for(REQUEST))


def test_every_miss_reads_in_the_shared_voice(monkeypatch) -> None:
    for cause in served_answer.CAUSES:
        text = bridge._miss(served_answer.Miss(cause, detail="no" if cause == "refused" else ""))["error"]
        assert text.startswith("The spool swap plan says where")
        assert not any(word in text for word in ("API", "bridge", "kiln-pro", "_REQUIRED", "HTTP"))


def test_the_door_is_on_the_roster() -> None:
    how, note = served_answer.HOSTED_DOORS["kiln._pro_color_swap_bridge"]
    assert how == "served_answer" and "one color" in note


def test_the_request_carries_numbers_colors_and_the_model_only(tmp_path: Path) -> None:
    pytest.importorskip("trimesh")
    import trimesh

    from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

    band = tmp_path / "secret_name_of_mine.stl"
    trimesh.creation.box(extents=(20, 20, 4)).export(band)
    parts = [
        ColorPart(stl_path=str(band), extruder=1, name="Alice's ring", color="#cc2222", x=100, y=100),
        ColorPart(stl_path=str(band), extruder=2, name="Alice's ring top", color="#eeeeee", x=100, y=100, z=4),
    ]
    out = tmp_path / "private_folder_name.3mf"
    assert compose_multicolor_3mf(parts, str(out)).get("success")
    request = bridge.request_for(str(out), printer_model="bambu_a1_mini", one_feed=True, loaded_color="#00ff00",
                                 layer_height_mm=0.2)
    assert request is not None
    text = json.dumps(request)
    for private in ("Alice", "secret_name", "private_folder", str(tmp_path)):
        assert private not in text
    assert request["printer"] == {"model": "bambu_a1_mini", "one_feed": True, "connection": None,
                                  "loaded_color": "#00FF00"}
    assert [f["color"] for f in request["file"]["filaments"]] == ["#CC2222", "#EEEEEE"]
    assert request["layer_height_mm"] == 0.2
    assert request["schema"] == "color_swap_request/1"


def test_a_file_whose_parts_cannot_be_read_asks_nothing(tmp_path: Path) -> None:
    path = tmp_path / "x.3mf"
    path.write_bytes(b"not a zip")
    assert bridge.request_for(str(path)) is None


def test_no_socket_is_opened_by_these_tests(monkeypatch) -> None:
    """The fake is the only way out: a real call would open a socket."""
    def refuse(*_args, **_kwargs):
        raise AssertionError("a test reached for the network")

    monkeypatch.setattr(socket, "create_connection", refuse)
    _answering(monkeypatch, PLAN)
    assert bridge.plan_for(REQUEST)["success"] is True
