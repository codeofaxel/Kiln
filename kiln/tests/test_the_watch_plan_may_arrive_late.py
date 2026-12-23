"""A watch plan that arrives after its print's start has answered is still used.

Pinned here:
  - the plan goes to the print's clock as a plan that came in time would have
    been carried, with its own opening words alone, once, after that clock
    has begun;
  - only a plan goes: a miss, a refusal or a failure is dropped, and so is a
    plan for a print that another start on the same printer has replaced;
  - nothing that goes wrong with a late plan is raised anywhere;
  - a start that ran out of its own time says the plan is coming, and the next
    brief ask still goes out; servers that did not answer are said as before.

No test here reaches a network: the served door is stood in.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from kiln import _pro_watch_plan_bridge as bridge
from kiln import report_clock, served_answer, server
from kiln import watch_plan as wp
from kiln.print_start_verdict import resolve_print_start
from kiln.printers.base import PrinterState, PrinterStatus, PrintResult

COMING = (
    "Kiln is still getting this file ready, so the looks made for this part will follow. "
    "Until then it watches by the basic plan."
)
NO_ANSWER = {"status": "error", "code": "SERVER_UNREACHABLE", "why": "unanswered", "error": "No answer."}


def _plan(say_once: str = "I'll look twice.", *, lasts_s: int = 552) -> dict[str, Any]:
    looks = [
        {
            "id": "look-01", "why": "The first lines are going down.", "when": {"layer": 1, "seconds": 90},
            "check": ["the lines stick"], "bad": ["plastic dragging behind the nozzle"],
            "camera_can_see": {"answer": True, "why": "The camera sees the plate."},
        },
        {"id": "look-02", "why": "The print finishes.", "when": {"seconds": lasts_s}},
    ]
    return {"success": True, "schema": 1, "plan": {"looks": looks, "say_once": say_once, "watch_until_s": lasts_s}}


class _Printer:
    name = "bench"
    _printer_model = "bambu_a1"
    snapshot_source = "printer"

    def get_state(self) -> PrinterState:
        return PrinterState(connected=True, state=PrinterStatus.PRINTING)


class _Ask:
    """One ask of Kiln's servers: it answers when the test lets it go."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.arrived, self.go = threading.Event(), threading.Event()

    def __call__(self) -> Any:
        self.arrived.set()
        assert self.go.wait(20), "the test never let this answer go"
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def asks(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A signed-in install whose start waits a moment for its plan: the asks its servers get, in order."""
    served_answer._service_down_until = 0.0
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setattr(server, "_served_bearer", lambda: ("bearer", None))
    monkeypatch.setattr(bridge, "ASK_BUDGET_S", 0.4)
    monkeypatch.setattr(bridge, "_HAND_OVER_AFTER_S", 0.0, raising=False)
    coming: list[_Ask] = []
    made: list[_Ask] = []

    def _served(_tool: str, **_kw: Any) -> Any:
        made.append(coming.pop(0))
        return made[-1]()

    monkeypatch.setattr(server, "_pro_api_call", _served)
    yield coming
    for ask in (*coming, *made):
        ask.go.set()
    _workers_done()
    served_answer._service_down_until = 0.0


@pytest.fixture
def adopted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, dict[str, Any]]]:
    """What the print's clock was handed."""
    got: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(report_clock, "adopt", lambda printer, plan: got.append((printer, plan)) or True, raising=False)
    return got


@pytest.fixture
def raised(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Whatever a thread raised with nobody there to catch it."""
    got: list[Any] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: got.append(args.exc_value))
    return got


def _workers_done() -> None:
    for thread in threading.enumerate():
        if thread.name == "kiln-watch-plan-ask":
            thread.join(20)
            assert not thread.is_alive(), "a late ask never ended"


def _start(asks: list[_Ask], printer: Any, answer: Any, *, late: bool, lasts_s: int = 552) -> tuple[dict[str, Any], _Ask]:
    """A start on *printer* whose servers have *answer*: at once, or held until the test lets it go."""
    ask = _Ask(answer)
    asks.append(ask)
    if not late:
        ask.go.set()
    floor = wp.build_watch_plan(estimated_s=lasts_s)
    out = bridge.watch_plan_for(printer, floor=floor, local_file=None, estimated_s=lasts_s)
    assert ask.arrived.wait(20)
    return out, ask


def test_a_late_plan_reaches_the_prints_clock_as_one_in_time_is_carried(asks, adopted) -> None:
    printer = _Printer()
    in_time, _ = _start(asks, printer, _plan(lasts_s=7200), late=False, lasts_s=7200)
    assert in_time["key_moments"] and adopted == [], "a plan that came in time is the start's own"
    assert "short check" in in_time["say_once"], "what the waits cost is said at the start"
    basic, ask = _start(asks, printer, _plan(lasts_s=7200), late=True, lasts_s=7200)
    assert "key_moments" not in basic and "short check" in basic["say_once"] and adopted == []
    ask.go.set()
    _workers_done()
    assert adopted == [(printer, {**in_time, "say_once": "I'll look twice."})]
    assert adopted[0][1]["checkpoints"][0]["bad"] == ["plastic dragging behind the nozzle"]


def test_only_a_plan_is_handed_over(asks, adopted, raised) -> None:
    printer = _Printer()
    no_plan = (
        NO_ANSWER,
        {"success": False, "code": "INVALID_INPUT", "error": "That could not be read."},
        {"status": "error", "success": False, "code": "NOT_SERVED_HERE", "why": "unanswered", "error": "x"},
        {"success": True, "schema": 1, "plan": {"looks": [{"id": "a"}], "say_once": "Nothing to look at."}},
        OSError("the network went away"),
        "nonsense",
    )
    for answer in (*no_plan, _plan()):
        basic, ask = _start(asks, printer, answer, late=True)
        assert basic["basic_plan"]["said"] == COMING
        ask.go.set()
        _workers_done()
    assert [plan["say_once"] for _printer, plan in adopted] == ["I'll look twice."]
    assert raised == []


def test_a_late_plan_never_lands_on_the_print_started_after_it(asks, adopted) -> None:
    printer, other = _Printer(), _Printer()
    _, first = _start(asks, printer, _plan("The first print."), late=True)
    _, elsewhere = _start(asks, other, _plan("The other printer."), late=True)
    _, second = _start(asks, printer, _plan("The second print."), late=True)
    for ask in (first, elsewhere, second):
        ask.go.set()
    _workers_done()
    assert {plan["say_once"]: on for on, plan in adopted} == {"The other printer.": other, "The second print.": printer}


def test_a_late_plan_waits_for_the_starts_own_clock(asks, monkeypatch) -> None:
    """The answer lands while the start is still on its way to beginning its clock."""
    monkeypatch.setattr(bridge, "_HAND_OVER_AFTER_S", 1.5, raising=False)
    order: list[str] = []
    ask = _Ask(_plan())
    asks.append(ask)

    def _begin(_adapter: Any, _plan: Any) -> None:
        ask.go.set()
        time.sleep(0.4)
        order.append("the clock began")

    monkeypatch.setattr(report_clock, "begin", _begin)
    monkeypatch.setattr(report_clock, "adopt", lambda *_a: order.append("the plan was handed over"), raising=False)
    started = PrintResult(success=True, message="started")
    out = resolve_print_start(_Printer(), started, sent_at=time.monotonic(), file_name="tag.stl").to_dict()
    assert out["success"] is True
    _workers_done()
    assert order == ["the clock began", "the plan was handed over"]


@pytest.mark.parametrize("clock", ["fails", "takes no late plan"])
def test_a_clock_that_cannot_take_the_plan_costs_nothing(asks, raised, monkeypatch, clock) -> None:
    tried: list[Any] = []

    def _broken(*_a: Any) -> bool:
        tried.append(1)
        raise RuntimeError("the clock broke")

    monkeypatch.setattr(report_clock, "adopt", _broken if clock == "fails" else None, raising=False)
    basic, ask = _start(asks, _Printer(), _plan(), late=True)
    assert basic["basic_plan"]["said"] == COMING
    ask.go.set()
    _workers_done()
    assert raised == [] and len(tried) == (clock == "fails")


def test_running_out_of_our_own_time_is_not_the_servers_being_silent(asks, adopted) -> None:
    """The start says the plan is coming, and the next brief ask goes out."""
    began = time.monotonic()
    out, ask = _start(asks, _Printer(), _plan(), late=True)
    assert time.monotonic() - began < 10.0, "the start was held for the plan"
    assert out["say_once"] == f"{wp.build_watch_plan(estimated_s=552)['say_once']} {COMING}" and out["notes"] == [COMING]
    assert out["basic_plan"] == {"said": COMING, "why": "still_coming"}
    assert served_answer.ask_briefly(lambda _wait: {"success": True}) == ({"success": True}, None)
    ask.go.set()

    silent, _ = _start(asks, _Printer(), NO_ANSWER, late=False)
    assert silent["basic_plan"]["why"] == "unanswered" and COMING not in silent["say_once"]
    assert "Kiln's servers didn't answer" in silent["say_once"]
    asked: list[float] = []
    _answer, miss = served_answer.ask_briefly(asked.append)
    assert asked == [] and miss is not None and miss.retry_after_s > 0, "real silence still leaves them alone"
