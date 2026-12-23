"""A queued job is for a machine, whichever of its registered names it uses.

A printer can be registered under two names (the active printer under its own
name and ``default``).  The queue offers each machine under one of them, so
every comparison the scheduler makes between a job's printer, a running print
and an idle printer is made between machines: the job starts, it never starts
beside a print already running there, and what it says while it waits names
the printer by the name its owner chose.
"""

from __future__ import annotations

import pytest

import kiln.registry as registry_module
from kiln import print_signoff
from kiln.events import EventBus
from kiln.printers.base import PrinterStatus
from kiln.queue import JobStatus, PrintQueue
from kiln.registry import PrinterRegistry
from kiln.scheduler import JobScheduler, TurnWait

from .test_scheduler import make_mock_adapter


@pytest.fixture
def shop(monkeypatch):
    """One machine under two names, another beside it."""
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    registry = PrinterRegistry()
    monkeypatch.setattr(registry_module, "_registry_singleton", registry)
    workshop, garage = make_mock_adapter(), make_mock_adapter()
    workshop.host, garage.host = "192.0.2.7", "192.0.2.8"
    return registry, workshop, garage


def _scheduler(registry, queue):
    return JobScheduler(queue, registry, EventBus(), max_retries=0)


@pytest.mark.parametrize("names", [("default", "workshop"), ("bench", "workshop"), ("workshop",)])
def test_a_job_starts_under_every_name_of_an_idle_printer(shop, names):
    registry, workshop, _garage = shop
    for name in names:
        registry.register(name, workshop)
    for aimed_at in names:
        queue = PrintQueue()
        job = queue.submit(file_name="part.gcode", printer_name=aimed_at, submitted_by="t")

        _scheduler(registry, queue).tick()

        assert queue.get_job(job).status is JobStatus.PRINTING, aimed_at


def test_a_job_for_another_printer_is_not_taken(shop):
    registry, workshop, garage = shop
    registry.register("default", workshop)
    registry.register("workshop", workshop)
    registry.register("garage", garage)
    garage.get_state.return_value.state = PrinterStatus.PRINTING
    queue = PrintQueue()
    job = queue.submit(file_name="part.gcode", printer_name="garage", submitted_by="t")

    _scheduler(registry, queue).tick()

    assert queue.get_job(job).status is JobStatus.QUEUED
    assert not workshop.start_print.called


def test_a_yes_for_one_name_covers_the_same_printer_and_no_other(shop):
    registry, workshop, garage = shop
    registry.register("default", workshop)
    registry.register("workshop", workshop)
    registry.register("garage", garage)
    for scope in (None, ["default"]):
        record = {"printer_name": "default", "source": "dialog", **({"scope": scope} if scope else {})}
        assert print_signoff.record_refusal(record, "workshop") is None
        assert "garage" in print_signoff.record_refusal(record, "garage")
        assert print_signoff.record_refusal(record, "a printer nobody set up") is not None

        queue = PrintQueue()
        job = queue.submit(
            file_name="part.gcode", printer_name="default", submitted_by="t", metadata={"preview_signoff": record},
        )
        _scheduler(registry, queue).tick()
        assert queue.get_job(job).status is JobStatus.PRINTING, queue.get_job(job).error


def test_no_second_job_starts_beside_a_print_watched_under_the_other_name(shop):
    registry, workshop, _garage = shop
    registry.register("default", workshop)
    registry.register("workshop", workshop)
    queue = PrintQueue()
    scheduler = _scheduler(registry, queue)
    running = queue.submit(file_name="first.gcode", printer_name="default", submitted_by="t")
    queue.mark_starting(running)
    scheduler._active_jobs[running] = "default"
    scheduler._preparing.add(running)
    waiting = queue.submit(file_name="second.gcode", printer_name="workshop", submitted_by="t")

    scheduler.tick()

    assert queue.get_job(waiting).status is JobStatus.QUEUED
    assert not workshop.start_print.called
    said = scheduler.waiting_for(waiting)
    assert said["kind"] == "printing" and said["printers"] == ["workshop"]


def test_a_job_waiting_for_a_busy_printer_names_it_as_its_owner_does(shop):
    registry, workshop, _garage = shop
    registry.register("default", workshop)
    registry.register("workshop", workshop)
    workshop.get_state.return_value.state = PrinterStatus.PRINTING
    queue = PrintQueue()
    scheduler = _scheduler(registry, queue)
    queue.submit(file_name="ahead.gcode", printer_name="workshop", submitted_by="t")
    job = queue.submit(file_name="part.gcode", printer_name="default", submitted_by="t")

    scheduler.tick()

    said = scheduler.waiting_for(job)
    assert said["kind"] == "busy" and said["ahead"] == 1
    assert "workshop" in said["sentence"] and "default" not in said["sentence"]


def test_a_turn_ends_when_the_printer_it_waits_for_is_idle_under_its_other_name(shop):
    registry, workshop, garage = shop
    registry.register("default", workshop)
    registry.register("workshop", workshop)
    registry.register("garage", garage)
    scheduler = _scheduler(registry, PrintQueue())
    scheduler._turn_wait = TurnWait(busy=frozenset({"default"}), started=scheduler._clock(), note={})

    assert scheduler._turn_over(["garage"]) is False
    assert scheduler._turn_over(["workshop"]) is True


def test_a_wait_for_a_turn_lists_the_printing_machine_once(shop):
    registry, workshop, garage = shop
    registry.register("default", workshop)
    registry.register("workshop", workshop)
    registry.register("garage", garage)
    queue = PrintQueue()
    scheduler = _scheduler(registry, queue)
    job = queue.submit(file_name="part.gcode", printer_name="default", submitted_by="t")
    queue.mark_starting(job)
    waits: dict = {}

    scheduler._wait_turn(queue.get_job(job), "workshop", ["workshop"], "ONE_PRINTER_AT_A_TIME", waits)

    assert waits[job]["waiting_for"] == ["garage"]


def test_a_print_picked_up_after_a_restart_holds_its_printer(shop):
    registry, workshop, _garage = shop
    registry.register("default", workshop)
    registry.register("workshop", workshop)
    queue = PrintQueue()
    job = queue.submit(file_name="part.gcode", printer_name="default", submitted_by="t")
    queue.mark_starting(job)
    queue.mark_printing(job)
    workshop.get_state.return_value.state = PrinterStatus.PRINTING
    workshop.get_job.return_value.file_name = "part.gcode"
    scheduler = _scheduler(registry, queue)

    scheduler._settle_one(queue.get_job(job), [])

    assert scheduler.active_jobs == {job: "workshop"}


def test_the_plate_that_was_cleared_names_the_job_waiting_under_the_other_name(shop, monkeypatch):
    import kiln.server as server
    from kiln.plate_state import START_NOT_YET_CODE
    from kiln.plugins.queue_tools import next_up_after_clear

    registry, workshop, _garage = shop
    registry.register("default", workshop)
    registry.register("workshop", workshop)
    queue = PrintQueue()
    job = queue.submit(file_name="part.gcode", printer_name="default", submitted_by="t")
    queue.note_waiting(job, {"kind": "plate", "code": START_NOT_YET_CODE, "printers": ["workshop"]})
    monkeypatch.setattr(server, "_get_queue", lambda: queue)
    monkeypatch.setattr(server, "_get_registry", lambda: registry)

    for name in ("workshop", "default"):
        assert (next_up_after_clear(name) or {}).get("job_id") == job, name
