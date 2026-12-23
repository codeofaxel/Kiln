"""When a print ends, the wait's answer says what the agent does last: the whole
final report to the person, one line on the part, whatever else the answer
holds for them, and no more waiting.

Each ending goes through the real ``await_print_completion``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from kiln import server
from kiln.printers.base import JobProgress, JobResult, PrinterCapabilities, PrinterState, PrinterStatus
from kiln.queue import JobStatus


@pytest.fixture(autouse=True)
def _no_rate_limiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server._tool_limiter, "check", lambda *a, **kw: None)


def _ended(monkeypatch: pytest.MonkeyPatch, result: JobResult | None, percent: float, **kw: Any) -> dict[str, Any]:
    """What the wait answers for an idle printer that names *result* for its last print."""
    printer = mock.MagicMock()
    printer.name, printer.serial = "bench", "S-END"
    printer.capabilities = PrinterCapabilities(can_snapshot=False)
    printer.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.IDLE, last_job_result=result)
    printer.get_job.return_value = JobProgress(file_name="part.gcode", completion=percent)
    monkeypatch.setattr(server, "_get_adapter", lambda *a, **k: printer)
    monkeypatch.setattr(server, "_resolve_adapter", lambda *a, **k: printer)
    if "job_id" not in kw:
        kw["printer_name"] = "p3c"
    # An idle printer is answered for on the first reading, so the limit is never waited out.
    return server.await_print_completion(timeout=60, poll_interval=1, **kw)


ENDINGS = [
    ("completed", JobResult.COMPLETED, 100.0),
    ("failed", JobResult.FAILED, 40.0),
    ("cancelled", JobResult.CANCELLED, 40.0),
    ("unknown", None, 40.0),
]


@pytest.mark.parametrize(("outcome", "result", "percent"), ENDINGS, ids=[e[0] for e in ENDINGS])
def test_every_ending_asks_for_the_whole_final_report_and_one_line_on_the_part(
    monkeypatch: pytest.MonkeyPatch, outcome: str, result: JobResult | None, percent: float,
) -> None:
    out = _ended(monkeypatch, result, percent)
    assert out["outcome"] == outcome
    assert 'Call monitor_print(printer_name="p3c") once more' in out["next"]
    assert "show the person the whole final report as written" in out["next"]
    assert ("the finished part" in out["next"]) is (outcome == "completed")
    assert out["next"].endswith("This print is over, so do not call this wait again for it.")


def test_an_ending_kiln_cannot_name_is_said_first(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _ended(monkeypatch, None, 40.0)
    assert "does not know how this print ended" in out["message"]
    assert out["next"].startswith("Tell the person what `message` says. Call monitor_print(")


def test_nothing_else_the_answer_holds_for_the_person_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    left = {"stage": "after_print", "new": True, "say": "Press the two magnets in now."}
    monkeypatch.setattr("kiln.hardware_stops.observe", lambda *a, **k: left)
    monkeypatch.setattr(
        "kiln.ending_question.attach", lambda result, *a, **k: result.update(ask_the_person={"question": "How did it fit?"}),
    )
    out = _ended(monkeypatch, JobResult.COMPLETED, 100.0)
    assert out["hardware"] == left and "from `hardware`" in out["next"] and "question in `ask_the_person`" in out["next"]


def test_a_job_from_the_queue_names_the_printer_it_was_on(monkeypatch: pytest.MonkeyPatch) -> None:
    job = SimpleNamespace(
        status=JobStatus.COMPLETED, metadata={}, printer_name="voron", file_name="part.gcode",
        to_dict=lambda: {"printer_name": "voron", "file_name": "part.gcode"},
    )
    monkeypatch.setattr(server, "_get_queue", lambda: SimpleNamespace(get_job=lambda _id: job))
    out = _ended(monkeypatch, JobResult.COMPLETED, 100.0, job_id="job-1")
    assert out["outcome"] == "completed" and 'Call monitor_print(printer_name="voron") once more' in out["next"]
