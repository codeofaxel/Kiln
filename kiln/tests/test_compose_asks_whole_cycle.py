"""A quick mechanism answer that did not finish plays nothing, and compose asks the whole cycle.

``compose_assembly_parts`` asks Kiln's servers for the quick answer first.
When that answer comes back not playable because its check ran out of time,
the compose asks the whole cycle next and keeps its note beside the file
only when the whole cycle plays; the reply says nothing plays yet and that
the whole cycle is being checked.  A quick answer that could not read a
pair at all is not asked again.  Every check goes through the registered
tools on an install without kiln-pro, the served door stubbed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kiln import _pro_mechanism_bridge as bridge
from kiln import assembly, mechanism_stage
from tests.test_mechanism_door import _declared, _reply, _served_block, _whole_answer_kept


@pytest.fixture(scope="module")
def tools() -> dict:
    from kiln.plugins.assembly_tools import plugin

    captured: dict = {}

    class FakeMCP:
        def tool(self, **_kwargs):
            def decorator(fn):
                captured[fn.__name__] = fn
                return fn
            return decorator

    plugin.register(FakeMCP())
    return captured


def _not_finished(check: str, why: str):
    """The block the servers answer for a check that did not read every pair."""
    def build(_request: dict) -> dict:
        return {"kind": "kiln.mechanism.v1", "playable": False, "why_not": f"The {check} check did not finish.",
                "unfinished": why, "check": check, "clashes": []}
    return build


def _plays(check: str):
    def build(request: dict) -> dict:
        block = _served_block(request)
        block["check"] = check
        block["summary"] = f"answered for the {check}"
        return block
    return build


def _serve(monkeypatch, frames, cycle) -> list:
    """An install without kiln-pro whose served door answers *frames* for
    the quick answer and *cycle* for the whole one; what was asked, in order."""
    import kiln.server as server

    asked: list = []

    def door(tool, **kwargs):
        if tool != bridge.MECHANISM_TOOL:
            raise ConnectionRefusedError()
        asked.append(kwargs.get("check"))
        build = frames if kwargs.get("check") == "frames" else cycle
        return {"schema": "mechanism_answer/1", "mechanism": build(kwargs)}

    monkeypatch.setattr(bridge, "_here", lambda: False)
    monkeypatch.setattr(server, "_pro_api_call", door)
    return asked


def _compose(tools, tmp_path: Path) -> tuple[dict, Path]:
    composed = tmp_path / "automaton.stl"
    reply = _reply(tools["compose_assembly_parts"](assembly_json=_declared(tools, tmp_path),
                                                   output_path=str(composed)))
    assert reply["success"], reply
    return reply["data"]["mechanism"], composed


def test_a_quick_answer_that_ran_out_of_time_plays_nothing_and_the_whole_cycle_is_asked(tools, tmp_path, monkeypatch):
    asked = _serve(monkeypatch, _not_finished("frames", "time"), _plays("cycle"))
    said, composed = _compose(tools, tmp_path)
    _whole_answer_kept()
    assert asked == ["frames", "cycle"]
    kept = mechanism_stage.block_for(str(composed))
    assert kept["playable"] is True and kept["check"] == "cycle"
    assert said["playable"] is False and said["note"] is None and said["still_checking"] is True
    assert said["says"] == f"The frames check did not finish. {assembly._WHOLE_CYCLE_ASKED}"


def test_a_whole_cycle_that_did_not_finish_plays_nothing(tools, tmp_path, monkeypatch):
    asked = _serve(monkeypatch, _not_finished("frames", "time"), _not_finished("cycle", "time"))
    said, composed = _compose(tools, tmp_path)
    _whole_answer_kept()
    assert asked == ["frames", "cycle"]
    assert mechanism_stage.block_for(str(composed)) is None
    assert not Path(mechanism_stage.note_path_for(str(composed))).exists()
    assert said["playable"] is False and said["still_checking"] is True


def test_a_quick_answer_that_could_not_read_a_pair_is_not_asked_again(tools, tmp_path, monkeypatch):
    """No longer check reads a pair that could not be read at all."""
    asked = _serve(monkeypatch, _not_finished("frames", "not_read"), _plays("cycle"))
    said, composed = _compose(tools, tmp_path)
    _whole_answer_kept()
    assert asked == ["frames"]
    assert said["playable"] is False and said["says"] == "The frames check did not finish."
    assert "still_checking" not in said
    assert mechanism_stage.block_for(str(composed)) is None
