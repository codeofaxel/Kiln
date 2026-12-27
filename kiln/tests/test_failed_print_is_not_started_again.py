"""A queued print that went wrong while Kiln watched it is not started again on its own.

The part is still on the plate and nobody has looked at it, so nothing prints
over it until the person asks for the print again.
"""

from __future__ import annotations

from tests.test_scheduler import make_mock_adapter

from kiln.events import EventBus
from kiln.printers.base import PrinterState, PrinterStatus
from kiln.queue import JobStatus, PrintQueue
from kiln.registry import PrinterRegistry
from kiln.scheduler import JobScheduler


def _run(*seen: PrinterStatus, fill: dict | None = None):
    """Start one queued print, let the printer say each of *seen*, then clear it; returns (starts, job)."""
    queue, registry = PrintQueue(), PrinterRegistry()
    scheduler = JobScheduler(queue, registry, EventBus(), poll_interval=0.01, retry_backoff_base=0.0)
    scheduler._spawn = lambda work: None  # a group run's next plate is sliced elsewhere
    printer = make_mock_adapter(name="printer-1")
    registry.register("printer-1", printer)
    job = queue.submit(file_name="benchy.gcode")
    scheduler.tick()
    assert printer.start_print.call_count == 1
    if fill:
        queue.update_metadata(job, {"fill": fill})
    for state in (*seen, PrinterStatus.IDLE, PrinterStatus.IDLE, PrinterStatus.IDLE):
        printer.get_state.return_value = PrinterState(connected=True, state=state)
        scheduler.tick()
    return printer.start_print.call_count, queue.get_job(job)


def test_the_error_ends_the_job_and_says_what_to_do():
    starts, job = _run(PrinterStatus.PRINTING, PrinterStatus.PRINTING, PrinterStatus.ERROR)
    assert starts == 1
    assert job.status == JobStatus.FAILED
    assert "does not start it again by itself" in job.error and "queue it again" in job.error


def test_a_print_the_printer_took_is_over_even_before_it_was_seen_printing():
    """The printer took the file and then reported an error, so what is on the plate is not known."""
    starts, job = _run(PrinterStatus.ERROR)
    assert starts == 1 and job.status == JobStatus.FAILED


def test_one_of_many_copies_is_still_the_runs_to_decide():
    """The person asked a group of printers for a number of parts; a failed plate is settled by that run."""
    starts, job = _run(PrinterStatus.PRINTING, PrinterStatus.ERROR, fill={"copies": 4})
    assert starts == 1 and job.status == JobStatus.FAILED
    assert "does not start it again" not in job.error, "its copies go back in the run"
