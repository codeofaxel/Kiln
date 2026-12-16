"""What a person said about a printer holds for every print nobody asked for.

A stop not yet cleared holds every start, whoever asks.  A standing window
the person closed, a nozzle size on record the file was not sliced for, and
a bed their leveling schedule says is due each hold a print no person asked
for in the call making it: a queued job, a yes stored on a paused pipeline
and granted again, the terminal's folder watcher.  A person's own start
still runs where the rule is about nobody asking, and the queue keeps a held
job in line and says why.
"""

from __future__ import annotations

import os
import time

import click
import pytest

from kiln import (
    bed_leveling,
    emergency,
    emergency_start,
    nozzle_size_check,
    preview_evidence,
    print_consent,
    print_signoff,
    server,
)
from kiln import persistence as persistence_mod
from kiln.persistence import KilnDB
from kiln.printers.base import (
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterFile,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
)

FILE = "part.gcode"


class _Printer(PrinterAdapter):
    """A real adapter subclass, so every start runs the whole template."""

    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.host = ""
        self.sent: list[str] = []
        self.gcode: list[str] = []

    @property
    def name(self) -> str:
        return "fake"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return PrinterCapabilities()

    def get_state(self) -> PrinterState:
        return PrinterState(state=PrinterStatus.IDLE, connected=True, state_age_seconds=3600.0)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def list_files(self) -> list[PrinterFile]:
        return [PrinterFile(name="part.gcode", path="part.gcode", size_bytes=1)]

    def upload_file(self, file_path: str) -> UploadResult:
        return UploadResult(success=True, file_name=os.path.basename(file_path), message="ok")

    def _start_print_impl(self, file_name: str, **kwargs) -> PrintResult:
        self.sent.append(file_name)
        return PrintResult(success=True, message="started")

    def cancel_print(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def pause_print(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def _resume_print_impl(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def emergency_stop(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def _load_filament_impl(self, plan):
        raise NotImplementedError

    def _unload_filament_impl(self, plan):
        raise NotImplementedError

    def _purge_filament_impl(self, plan):
        raise NotImplementedError

    def set_tool_temp(self, target: float) -> bool:
        return True

    def set_bed_temp(self, target: float) -> bool:
        return True

    def send_gcode(self, commands: list[str]) -> bool:
        self.gcode.extend(commands)
        return True

    def delete_file(self, file_path: str) -> bool:
        return True


@pytest.fixture
def db(tmp_path):
    return KilnDB(str(tmp_path / "kiln.db"))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path, db):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setattr(persistence_mod, "get_db", lambda: db)
    monkeypatch.setattr(server, "_read_config_printers", dict)
    monkeypatch.setattr(emergency, "_coordinator", None)
    preview_evidence._reset_for_tests()
    print_signoff._reset_for_tests()
    print_consent._reset_for_tests()
    yield
    preview_evidence._reset_for_tests()
    print_signoff._reset_for_tests()
    print_consent._reset_for_tests()


def _registered(name: str = "a1", serial: str = "SERIAL-A") -> _Printer:
    from kiln.registry import PrinterRegistry

    printer = _Printer(serial)
    PrinterRegistry().register(name, printer)
    return printer


def _queue(tmp_path, printer: _Printer, name: str = "a1"):
    from kiln.events import EventBus
    from kiln.queue import PrintQueue
    from kiln.registry import PrinterRegistry
    from kiln.scheduler import JobScheduler

    registry = PrinterRegistry()
    registry.register(name, printer)
    queue = PrintQueue(db_path=str(tmp_path / "q.db"))
    return queue, JobScheduler(queue, registry, EventBus(), poll_interval=0.01)


def _unattended(printer_name: str = "a1", file_name: str = FILE) -> None:
    print_signoff.grant("test", file_name, printer_name, source=print_signoff.SOURCE_QUEUED)


def _in_person(printer_name: str = "a1", file_name: str = FILE) -> None:
    print_signoff.grant("test", file_name, printer_name, source=print_consent.SOURCE_ELICITED)


def _sliced_for_nozzle(tmp_path, monkeypatch, size: float) -> str:
    import kiln.monitor_twin as twin

    path = tmp_path / "sliced.gcode"
    path.write_text(f"; nozzle_diameter = {size}\nG28\nG1 X10 Y10\n")
    monkeypatch.setattr(twin, "sliced_entry_for", lambda name: {"output": str(path)})
    return str(path)


def _nozzle_on_record(monkeypatch, size: float | None, *, answered: bool = True) -> list[str]:
    import kiln._pro_nozzle_bridge as bridge

    asked: list[str] = []

    def recorded(printer_id: str):
        asked.append(printer_id)
        return {"diameter_mm": size, "material": None, "answered": answered, "positions": None}

    monkeypatch.setattr(bridge, "consult_recorded_nozzle", recorded)
    return asked


def _leveling_due(db, name: str = "a1") -> None:
    manager = bed_leveling.BedLevelManager(db=db)
    manager.set_policy(name, bed_leveling.LevelingPolicy(enabled=True, max_prints_between_levels=1))
    assert manager.check_needed(name).needs_leveling


# ---------------------------------------------------------------------------
# An emergency stop not yet cleared holds every start
# ---------------------------------------------------------------------------


def test_a_stopped_printer_starts_nothing_whoever_asks():
    printer = _registered()
    emergency.get_emergency_coordinator().emergency_stop("a1", source="test")
    for grant in (_unattended, _in_person):
        grant()
        result = printer.start_print(FILE)
        assert not result.success and printer.sent == []
        assert result.code == emergency_start.LATCHED_CODE
        assert "`clear_emergency_stop`" in result.message


def test_a_cleared_stop_starts_again():
    printer = _registered()
    coordinator = emergency.get_emergency_coordinator()
    coordinator.emergency_stop("a1", source="test")
    coordinator.clear_stop("a1")
    _unattended()
    assert printer.start_print(FILE).success and printer.sent == [FILE]


def test_a_stop_filed_under_another_name_a_door_gives_holds_too():
    printer = _registered()
    emergency_start.also_latched_as(printer, "default")
    emergency.get_emergency_coordinator().emergency_stop("default", source="test")
    _in_person()
    assert not printer.start_print(FILE).success and printer.sent == []


def test_a_queued_job_on_a_stopped_printer_stays_in_line(tmp_path):
    printer = _Printer("SERIAL-A")
    queue, scheduler = _queue(tmp_path, printer)
    emergency.get_emergency_coordinator().emergency_stop("a1", source="test")
    job = queue.submit(FILE, "a1", "test")
    scheduler.tick()
    assert printer.sent == [] and queue.get_job(job).status.value == "queued"


# ---------------------------------------------------------------------------
# A closed standing window holds a yes stored under it
# ---------------------------------------------------------------------------


def _window(seconds: float = 600.0):
    from kiln import consent_windows

    return consent_windows._open_window(seconds=seconds, scope="a1", source="terminal")


def test_a_yes_stored_under_a_closed_window_is_not_granted_again(monkeypatch):
    from kiln import consent_windows

    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    printer = _registered()
    window = _window()
    record = {"source": print_consent.SOURCE_WINDOW, "window_id": window.id, "printer_name": "a1"}
    consent_windows.revoke_window(window.id)
    assert print_signoff.grant_from_record(record, tool="pipeline", file_name=FILE, printer_name="a1") is None
    result = printer.start_print(FILE)
    assert not result.success and printer.sent == []
    assert "has been revoked or has run out" in result.message
    assert "no preview sign-off reached the printer" not in result.message


def test_a_yes_stored_under_an_open_window_still_starts(monkeypatch):
    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    printer = _registered()
    window = _window()
    record = {"source": print_consent.SOURCE_WINDOW, "window_id": window.id, "printer_name": "a1"}
    assert print_signoff.grant_from_record(record, tool="pipeline", file_name=FILE, printer_name="a1") is not None
    assert printer.start_print(FILE).success and printer.sent == [FILE]


def test_a_stored_yes_is_judged_for_the_printer_it_was_given_for(monkeypatch):
    """A window is asked about the printer the yes was given for, so a
    pipeline that names its printer another way is not turned away."""
    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    window = _window()
    record = {"source": print_consent.SOURCE_WINDOW, "window_id": window.id, "printer_name": "a1"}
    assert print_signoff.grant_from_record(record, tool="pipeline", file_name=FILE, printer_name=None) is not None


def test_a_stored_yes_for_one_printer_is_not_granted_on_another(monkeypatch):
    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    record = {"source": print_consent.SOURCE_ELICITED, "printer_name": "a1"}
    assert print_signoff.grant_from_record(record, tool="pipeline", file_name=FILE, printer_name="b1") is None
    assert print_signoff.grant_from_record(record, tool="pipeline", file_name=FILE, printer_name="a1") is not None


def test_a_resumed_print_is_not_held_for_leveling(db, monkeypatch):
    """A print carried on after an interruption has a part on the bed;
    leveling then would drive the probe into it."""
    from kiln.printers import base

    printer = _registered()
    _leveling_due(db)
    monkeypatch.setattr(base, "_continues_held_print", lambda adapter, name: True)
    _unattended()
    assert printer.start_print(FILE).success and printer.sent == [FILE]


# ---------------------------------------------------------------------------
# The nozzle size on record
# ---------------------------------------------------------------------------


def test_a_file_sliced_for_another_nozzle_than_the_record_waits_for_a_person(tmp_path, monkeypatch):
    printer = _registered()
    _sliced_for_nozzle(tmp_path, monkeypatch, 0.4)
    asked = _nozzle_on_record(monkeypatch, 0.6)
    _unattended()
    result = printer.start_print(FILE)
    assert not result.success and printer.sent == []
    assert result.code == nozzle_size_check.RECORDED_DIFFERS_CODE
    assert "0.6 mm nozzle on record" in result.message and "0.4 mm" in result.message
    assert asked == ["a1"]
    _in_person()
    assert printer.start_print(FILE).success and printer.sent == [FILE]


@pytest.mark.parametrize(("size", "answered"), [(0.4, True), (None, True), (0.6, False)])
def test_a_matching_missing_or_unread_record_holds_nothing(tmp_path, monkeypatch, size, answered):
    printer = _registered()
    _sliced_for_nozzle(tmp_path, monkeypatch, 0.4)
    _nozzle_on_record(monkeypatch, size if answered else None, answered=answered)
    _unattended()
    assert printer.start_print(FILE).success and printer.sent == [FILE]


def test_a_queued_job_for_another_nozzle_waits_in_line_and_says_why(tmp_path, monkeypatch):
    printer = _Printer("SERIAL-A")
    queue, scheduler = _queue(tmp_path, printer)
    _sliced_for_nozzle(tmp_path, monkeypatch, 0.4)
    _nozzle_on_record(monkeypatch, 0.6)
    job = queue.submit(FILE, "a1", "test")
    scheduler.tick()
    assert printer.sent == []
    waiting = queue.get_job(job)
    assert waiting.status.value == "queued"
    note = waiting.metadata["waiting"]
    assert note["code"] == nozzle_size_check.RECORDED_DIFFERS_CODE and note["printers"] == ["a1"]
    assert "0.6 mm nozzle on record" in note["sentence"]


# ---------------------------------------------------------------------------
# The leveling schedule
# ---------------------------------------------------------------------------


def test_a_bed_due_to_be_leveled_waits_for_a_person(db):
    printer = _registered()
    _leveling_due(db)
    _unattended()
    result = printer.start_print(FILE)
    assert not result.success and printer.sent == [] and printer.gcode == []
    assert result.code == bed_leveling.LEVELING_DUE_CODE
    assert "`trigger_bed_level`" in result.message
    _in_person()
    assert printer.start_print(FILE).success and printer.sent == [FILE]


def test_a_leveled_bed_starts(db):
    printer = _registered()
    _leveling_due(db)
    db.save_leveling({
        "printer_name": "a1", "triggered_by": "manual", "started_at": time.time(), "completed_at": time.time(),
        "success": True, "mesh_data": None, "trigger_reason": "manual",
    })
    _unattended()
    assert printer.start_print(FILE).success and printer.sent == [FILE]


def test_the_print_count_survives_a_restart(db):
    """A fresh manager, as a restarted process has, counts the prints on
    record since the last leveling."""
    now = time.time()
    db.save_leveling({
        "printer_name": "a1", "triggered_by": "manual", "started_at": now - 60, "completed_at": now - 60,
        "success": True, "mesh_data": None, "trigger_reason": "manual",
    })
    bed_leveling.BedLevelManager(db=db).set_policy(
        "a1", bed_leveling.LevelingPolicy(enabled=True, max_prints_between_levels=2),
    )
    assert not bed_leveling.BedLevelManager(db=db).check_needed("a1").needs_leveling
    for n in range(2):
        db.save_print_record({
            "job_id": f"j{n}", "printer_name": "a1", "file_name": FILE, "status": "completed",
            "started_at": now - 30, "completed_at": now - 10, "created_at": now - 10,
        })
    status = bed_leveling.BedLevelManager(db=db).check_needed("a1")
    assert status.needs_leveling and status.prints_since_level == 2


def test_a_queued_job_waits_while_leveling_is_due(tmp_path, db):
    printer = _Printer("SERIAL-A")
    queue, scheduler = _queue(tmp_path, printer)
    _leveling_due(db)
    job = queue.submit(FILE, "a1", "test")
    scheduler.tick()
    assert printer.sent == [] and printer.gcode == []
    note = queue.get_job(job).metadata["waiting"]
    assert note["code"] == bed_leveling.LEVELING_DUE_CODE and "due to be leveled" in note["sentence"]


# ---------------------------------------------------------------------------
# The terminal's own printer handles
# ---------------------------------------------------------------------------


def _saved_printer(tmp_path, monkeypatch, printer: _Printer) -> None:
    from kiln.cli import config as cli_config
    from kiln.cli import main as cli_main

    path = tmp_path / "config.yaml"
    path.write_text("active_printer: a1\nprinters:\n  a1:\n    type: octoprint\n    host: http://10.0.0.9\n    api_key: k\n")
    monkeypatch.setattr(cli_config, "get_config_path", lambda: path)
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    monkeypatch.setattr(cli_main, "_make_adapter", lambda cfg: printer)


def test_the_terminals_handles_are_named_and_marked_as_the_tools_mark_them(tmp_path, monkeypatch):
    from kiln.cli import main as cli_main

    for build in (
        lambda: cli_main._load_fleet_adapters("a1")[0]["a1"],
        lambda: cli_main._get_adapter_from_ctx(click.Context(click.Command("x"), obj={"printer": None})),
    ):
        printer = _Printer("SERIAL-A")
        _saved_printer(tmp_path, monkeypatch, printer)
        handle = build()
        assert handle is printer
        assert printer._kiln_registered_name == "a1"
        assert print_signoff.signoff_required(printer)


def test_the_folder_watchers_handle_holds_a_printer_marked_needs_repair(tmp_path, monkeypatch, db):
    from kiln import machine_repairs
    from kiln.cli import main as cli_main

    printer = _Printer("SERIAL-A")
    _saved_printer(tmp_path, monkeypatch, printer)
    handle = cli_main._load_fleet_adapters("a1")[0]["a1"]
    machine_repairs.mark(handle, "needed", db=db)
    print_signoff.grant("kiln ingest-watch", FILE, "a1", source=print_signoff.SOURCE_STANDING_OPT_IN)
    result = handle.start_print(FILE)
    assert not result.success and printer.sent == []
    assert result.code == machine_repairs.NEEDS_REPAIR_CODE


# ---------------------------------------------------------------------------
# A record filed under any of a printer's names holds it
# ---------------------------------------------------------------------------


def _in_the_registry(monkeypatch, *names: str, serial: str = "SERIAL-A") -> dict[str, _Printer]:
    """One machine registered under each of *names* in the registry every
    door reads, as the server registers ``"default"`` beside a saved name."""
    from kiln import registry as registry_mod

    registry = registry_mod.PrinterRegistry()
    monkeypatch.setattr(registry_mod, "_registry_singleton", registry)
    monkeypatch.setattr(server, "_registry", registry)
    printers = {}
    for name in names:
        printers[name] = _Printer(serial)
        registry.register(name, printers[name])
    return printers


def test_a_stop_filed_under_a_nickname_holds(monkeypatch):
    printer = _in_the_registry(monkeypatch, "a1")["a1"]
    emergency.get_emergency_coordinator().emergency_stop("my a1", source="test")
    _unattended()
    result = printer.start_print(FILE)
    assert not result.success and printer.sent == []
    assert result.code == emergency_start.LATCHED_CODE


@pytest.mark.parametrize(("stopped", "started"), [("default", "a1"), ("a1", "default")])
def test_a_stop_under_default_holds_the_saved_name_and_the_reverse(monkeypatch, stopped, started):
    printers = _in_the_registry(monkeypatch, "default", "a1")
    emergency.get_emergency_coordinator().emergency_stop(stopped, source="test")
    _unattended(started)
    assert not printers[started].start_print(FILE).success and printers[started].sent == []
    assert emergency.get_emergency_coordinator().get_latch_status(started)["latched"]


def test_clearing_one_name_clears_the_machine(monkeypatch):
    printers = _in_the_registry(monkeypatch, "default", "a1")
    coordinator = emergency.get_emergency_coordinator()
    coordinator.emergency_stop("default", source="test")
    coordinator.emergency_stop("a1", source="test")
    assert coordinator.clear_stop("a1")
    _unattended("default")
    assert printers["default"].start_print(FILE).success and printers["default"].sent == [FILE]


@pytest.mark.parametrize("named", [None, "my a1"])
def test_the_terminals_stop_holds_the_folder_watchers_handle(tmp_path, monkeypatch, named):
    from click.testing import CliRunner

    from kiln.cli import main as cli_main

    printer = _Printer("SERIAL-A")
    _saved_printer(tmp_path, monkeypatch, printer)
    args = ["emergency-stop"] + (["--printer", named] if named else [])
    CliRunner().invoke(cli_main.cli, args, catch_exceptions=False)
    handle = cli_main._load_fleet_adapters("a1")[0]["a1"]
    print_signoff.grant("kiln ingest-watch", FILE, "a1", source=print_signoff.SOURCE_STANDING_OPT_IN)
    result = handle.start_print(FILE)
    assert not result.success and printer.sent == []
    assert result.code == emergency_start.LATCHED_CODE


def test_a_stop_filed_by_another_process_holds_a_running_watcher(monkeypatch):
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "1")
    printer = _in_the_registry(monkeypatch, "a1")["a1"]
    running = emergency.get_emergency_coordinator()
    other = emergency.EmergencyCoordinator()
    other.emergency_stop("a1", source="terminal")
    _unattended()
    assert not printer.start_print(FILE).success and printer.sent == []
    assert running.is_stopped("a1")
    other.clear_stop("a1")
    _unattended()
    assert printer.start_print(FILE).success and printer.sent == [FILE]


def test_a_process_that_read_earlier_does_not_erase_a_newer_stop(monkeypatch):
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "1")
    _in_the_registry(monkeypatch, "a1")
    earlier = emergency.EmergencyCoordinator()
    emergency.EmergencyCoordinator().emergency_stop("a1", source="terminal")
    earlier.register_interlock(emergency.SafetyInterlock(
        name="door", printer_id="b2", is_engaged=True, is_critical=False, last_checked=time.time(),
    ))
    assert emergency.EmergencyCoordinator().is_stopped("a1")


def test_a_schedule_set_with_no_name_reaches_the_saved_name(monkeypatch, db):
    printers = _in_the_registry(monkeypatch, "default", "a1")
    monkeypatch.setattr(server, "_bed_level_mgr", bed_leveling.BedLevelManager(db=db))
    assert server.set_leveling_policy(enabled=True, max_prints=1)["success"]
    _unattended()
    result = printers["a1"].start_print(FILE)
    assert not result.success and printers["a1"].sent == []
    assert result.code == bed_leveling.LEVELING_DUE_CODE
    assert server.bed_level_status("my a1")["status"]["needs_leveling"]


def test_a_leveling_under_one_name_counts_for_the_other(monkeypatch, db):
    printers = _in_the_registry(monkeypatch, "default", "a1")
    bed_leveling.BedLevelManager(db=db).set_policy(
        "a1", bed_leveling.LevelingPolicy(enabled=True, max_prints_between_levels=5),
    )
    db.save_leveling({
        "printer_name": "default", "triggered_by": "manual", "started_at": time.time(), "completed_at": time.time(),
        "success": True, "mesh_data": None, "trigger_reason": "manual",
    })
    _unattended()
    assert printers["a1"].start_print(FILE).success and printers["a1"].sent == [FILE]


def test_the_leveling_tools_resolve_a_nickname(monkeypatch, db):
    _in_the_registry(monkeypatch, "a1")
    manager = bed_leveling.BedLevelManager(db=db)
    monkeypatch.setattr(server, "_bed_level_mgr", manager)
    assert server.set_leveling_policy(enabled=True, max_prints=3, printer_name="my a1")["success"]
    assert bed_leveling.BedLevelManager(db=db).get_policy("a1").max_prints_between_levels == 3
    assert db.get_setting("leveling_policy:my a1") is None


# ---------------------------------------------------------------------------
# Every print Kiln started counts toward "every N prints"
# ---------------------------------------------------------------------------


def _leveled(db, name: str = "a1", ago: float = 60.0, every: int = 2) -> None:
    now = time.time()
    db.save_leveling({
        "printer_name": name, "triggered_by": "manual", "started_at": now - ago, "completed_at": now - ago,
        "success": True, "mesh_data": None, "trigger_reason": "manual",
    })
    bed_leveling.BedLevelManager(db=db).set_policy(
        name, bed_leveling.LevelingPolicy(enabled=True, max_prints_between_levels=every),
    )


def test_a_print_started_directly_counts_toward_leveling(db):
    printer = _registered()
    _leveled(db)
    for _ in range(2):
        _in_person()
        assert printer.start_print(FILE).success
    assert bed_leveling.BedLevelManager(db=db).check_needed("a1").prints_since_level == 2
    _unattended()
    result = printer.start_print(FILE)
    assert not result.success and result.code == bed_leveling.LEVELING_DUE_CODE


def test_the_folder_watchers_start_counts_toward_leveling(tmp_path, monkeypatch, db):
    from kiln.cli import main as cli_main

    printer = _Printer("SERIAL-A")
    _saved_printer(tmp_path, monkeypatch, printer)
    _leveled(db, every=5)
    handle = cli_main._load_fleet_adapters("a1")[0]["a1"]
    print_signoff.grant("kiln ingest-watch", FILE, "a1", source=print_signoff.SOURCE_STANDING_OPT_IN)
    assert handle.start_print(FILE).success
    assert bed_leveling.BedLevelManager(db=db).check_needed("a1").prints_since_level == 1


def test_the_count_starts_over_after_a_leveling(db):
    printer = _registered()
    _leveled(db)
    for _ in range(2):
        _in_person()
        printer.start_print(FILE)
    _leveled(db, ago=0.0)
    assert bed_leveling.BedLevelManager(db=db).check_needed("a1").prints_since_level == 0
    _unattended()
    assert printer.start_print(FILE).success


def test_a_refused_start_is_not_counted(db):
    printer = _registered()
    _leveled(db)
    emergency.get_emergency_coordinator().emergency_stop("a1", source="test")
    _in_person()
    assert not printer.start_print(FILE).success
    assert bed_leveling.BedLevelManager(db=db).check_needed("a1").prints_since_level == 0
