"""A wait on a print comes back the moment the print needs a person.

The wait used to answer only an ending.  A printer that paused for a fault
kept the wait open until its time limit, so the person at the machine saw
the fault before their agent said a word.  Each case drives the real tool.
"""

from __future__ import annotations

import time
from typing import Any
from unittest import mock

import pytest

from kiln.printers.base import (
    JobProgress,
    PrinterCapabilities,
    PrinterState,
    PrinterStatus,
)

#: A fault code: "failed to extrude the filament".
FAULT = 302022663

#: Long enough that a wait which sits through the stop fails on the clock.
LONG_WAIT_SECONDS = 30


@pytest.fixture(autouse=True)
def _no_rate_limiting(monkeypatch: pytest.MonkeyPatch) -> None:
    from kiln.server import _tool_limiter

    monkeypatch.setattr(_tool_limiter, "check", lambda *a, **kw: None)


def _state(run: PrinterStatus, *, fault: bool = False) -> PrinterState:
    return PrinterState(
        connected=True, state=run, print_error=FAULT if fault else None
    )


def _adapter(*states: PrinterState) -> mock.MagicMock:
    """A printer that reports *states* in order, then repeats the last."""
    a = mock.MagicMock()
    a.name = "test-printer"
    a.capabilities = PrinterCapabilities(can_snapshot=False)
    readings = list(states)

    def _next() -> PrinterState:
        return readings.pop(0) if len(readings) > 1 else readings[0]

    a.get_state.side_effect = _next
    a.get_job.return_value = JobProgress(completion=4.0, file_name="plate_1.3mf")
    return a


def _wait(adapter: Any) -> tuple[dict[str, Any], float]:
    from kiln import server

    began = time.time()
    with (
        mock.patch("kiln.server._get_adapter", return_value=adapter),
        mock.patch("kiln.hardware_stops.observe", return_value=None),
    ):
        out = server.await_print_completion(
            timeout=LONG_WAIT_SECONDS, poll_interval=1
        )
    return out, time.time() - began


class TestAStopForAFault:
    def test_a_print_paused_on_a_fault_is_answered_at_once(self) -> None:
        out, took = _wait(_adapter(_state(PrinterStatus.PAUSED, fault=True)))

        assert out["outcome"] == "needs_person"
        assert took < 5
        assert out["fault"]["needs_person"] is True
        assert out["fault"]["code"] in out["message"]

    def test_a_fault_raised_mid_wait_ends_the_wait_on_that_reading(self) -> None:
        adapter = _adapter(
            _state(PrinterStatus.PRINTING),
            _state(PrinterStatus.PRINTING),
            _state(PrinterStatus.PAUSED, fault=True),
        )

        out, took = _wait(adapter)

        assert out["outcome"] == "needs_person"
        assert took < 10
        assert adapter.get_state.call_count == 3

    def test_it_is_not_called_an_ending(self) -> None:
        """A paused print can be resumed: nothing here says it failed."""
        out, _ = _wait(_adapter(_state(PrinterStatus.PAUSED, fault=True)))

        assert out["outcome"] not in ("completed", "failed", "cancelled")
        assert out["state"] == "paused"


class TestAPlainPause:
    def test_a_pause_that_begins_mid_wait_is_answered_at_once(self) -> None:
        adapter = _adapter(
            _state(PrinterStatus.PRINTING), _state(PrinterStatus.PAUSED)
        )

        out, took = _wait(adapter)

        assert out["outcome"] == "paused"
        assert took < 10
        assert "fault" not in out

    def test_a_wait_begun_on_a_paused_print_waits_for_what_comes_next(
        self,
    ) -> None:
        """The person already knows it is paused; answering again would spin."""
        adapter = _adapter(
            _state(PrinterStatus.PAUSED),
            _state(PrinterStatus.PAUSED),
            _state(PrinterStatus.IDLE),
        )

        out, _ = _wait(adapter)

        # The pause is not answered again; the idle that follows is an ending
        # shown by no evidence, said as unknown.
        assert out["outcome"] == "unknown"
        assert adapter.get_state.call_count >= 3


class TestTheOtherSide:
    def test_a_fault_on_a_print_still_running_does_not_end_the_wait(self) -> None:
        from kiln import server

        adapter = _adapter(_state(PrinterStatus.PRINTING, fault=True))
        with (
            mock.patch("kiln.server._get_adapter", return_value=adapter),
            mock.patch("kiln.hardware_stops.observe", return_value=None),
        ):
            out = server.await_print_completion(timeout=1, poll_interval=1)

        assert out["outcome"] == "timeout"
