"""One app can keep one Kiln running for several chats.  A chat that only asks
how a print is going does not take the report, or the look, that the chat
following the print is owed.

Everything here goes through the real ``await_print_completion`` and the real
``monitor_print``, on one stand-in printer that names the same job on every
reading.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest import mock

import pytest

from kiln import report_clock, server
from kiln.printers.base import JobProgress, PrinterCapabilities, PrinterState, PrinterStatus
from kiln.watch_plan import REPORT_EVERY_PERCENT, REPORT_EVERY_S

#: The longest another chat's ask may hold back a report that has come due.
HELD_BACK_S = report_clock._RIDES_S


class _Bench:
    """One print, the chat that follows it, and another chat on the same Kiln."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.percent = 0.0
        self.layer = 0
        self.printer = mock.MagicMock()
        self.printer.name, self.printer.serial = "bench", "S-ONE"
        self.printer.capabilities = PrinterCapabilities(can_snapshot=False)
        self.printer.get_snapshot.return_value = None
        self.printer.get_state.side_effect = lambda: PrinterState(connected=True, state=PrinterStatus.PRINTING)
        self.printer.get_job.side_effect = lambda: JobProgress(
            completion=self.percent, current_layer=self.layer, total_layers=20, job_id="582", file_name="part.3mf",
        )

    def starts(self, *checkpoints: dict[str, Any]) -> None:
        report_clock.begin(self.printer, {"checkpoints": list(checkpoints)})

    def later(self, seconds: float, *, percent: float, layer: int) -> None:
        self.now += seconds
        self.percent, self.layer = percent, layer

    def the_follower_waits(self) -> dict[str, Any]:
        """One reading: the report it owes, or ``stopped`` when it owes none."""
        return server.await_print_completion(timeout=60)

    def another_chat_asks(self) -> None:
        said = server.monitor_print()
        assert isinstance(said, str) and said.startswith("Print Status"), said

    def the_follower_is_given_a_report(self, *, percent: float, layer: int) -> None:
        self.starts()
        self.later(REPORT_EVERY_S, percent=percent, layer=layer)
        assert self.the_follower_waits()["outcome"] == "report_due"


@pytest.fixture
def bench(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Bench]:
    b = _Bench()
    monkeypatch.setattr(report_clock, "_now", lambda: b.now)
    monkeypatch.setattr(server._tool_limiter, "check", lambda *a, **kw: None)
    monkeypatch.setattr(server, "_get_adapter", lambda *a, **kw: b.printer)
    monkeypatch.setattr(server, "_resolve_adapter", lambda *a, **kw: b.printer)
    monkeypatch.setattr("kiln.hardware_stops.observe", lambda *a, **kw: None)
    # The app stops a wait that has nothing to say after its first reading.
    monkeypatch.setattr("kiln.mcp_tasks.wait", lambda _seconds: True)
    yield b


def test_the_next_tenth_counts_from_the_report_the_follower_was_given(bench: _Bench) -> None:
    bench.the_follower_is_given_a_report(percent=42, layer=2)
    bench.later(70, percent=44, layer=3)
    bench.another_chat_asks()
    bench.later(260, percent=42 + REPORT_EVERY_PERCENT, layer=4)
    told = bench.the_follower_waits()
    assert told["outcome"] == "report_due", told
    assert "10% of the print is done" in told["because"]


def test_a_report_due_right_after_the_ask_is_held_two_minutes_at_most(bench: _Bench) -> None:
    bench.the_follower_is_given_a_report(percent=54, layer=4)
    bench.later(287, percent=63, layer=11)
    bench.another_chat_asks()
    bench.later(HELD_BACK_S, percent=67, layer=13)
    told = bench.the_follower_waits()
    assert told["outcome"] == "report_due", told


def test_the_ten_minutes_count_from_the_report_the_follower_was_given(bench: _Bench) -> None:
    bench.the_follower_is_given_a_report(percent=30, layer=5)
    bench.later(REPORT_EVERY_S - HELD_BACK_S, percent=33, layer=6)
    bench.another_chat_asks()
    bench.later(HELD_BACK_S, percent=34, layer=6)
    told = bench.the_follower_waits()
    assert told["outcome"] == "report_due", told
    assert "10 minutes" in told["because"]


def test_a_look_the_plan_names_is_still_the_followers(bench: _Bench) -> None:
    bench.starts({"layer": 1, "look": "first layer", "camera": True})
    bench.later(300, percent=4, layer=1)
    bench.another_chat_asks()
    bench.later(HELD_BACK_S, percent=6, layer=1)
    told = bench.the_follower_waits()
    assert told["outcome"] == "report_due", told
    assert [point["look"] for point in told["look"]] == ["first layer"]


def test_a_chat_that_keeps_asking_cannot_keep_the_follower_waiting(bench: _Bench) -> None:
    """The two minutes run from when the report came due, not from the latest ask."""
    bench.the_follower_is_given_a_report(percent=42, layer=2)
    told: dict[str, Any] = {}
    minutes = 0
    while minutes < 10 and told.get("outcome") != "report_due":
        minutes += 1
        bench.later(60, percent=42 + 2 * minutes, layer=2 + minutes)
        bench.another_chat_asks()
        told = bench.the_follower_waits()
    assert told["outcome"] == "report_due", told
    due_at = REPORT_EVERY_PERCENT / 2
    assert minutes <= due_at + HELD_BACK_S / 60
