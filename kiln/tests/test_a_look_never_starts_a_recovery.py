"""A look at the plate can stop a recovery, and never starts one.

A recovery picks a stopped print up again on the half-printed part still on
the plate.  A bed that cooled can let that part come loose, so the recovery
starts onto it only on the person's own yes to that print, given after they
have checked the part is still stuck down.  A picture of the plate, judged by
an agent, is not that yes.  These tests walk the agent's own path: the start
is held, the refusal hands over a frame of the plate, the agent calls
``look_at_plate`` with what it says it saw, and the start is tried again with
nobody asked (a standing window, always allow, the print queue, the folder
watcher).

* ``seen="occupied"`` or ``seen="as_recorded"``: the part is there, and the
  recovery still waits for the person's yes.
* ``seen="clear"``: the part it would pick up is not on the plate.  The
  recovery is never started, on any yes: an empty plate needs the print
  started over, and a wrong "clear" would put it onto a part nobody checked.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from kiln import monitor_twin, plate_state, print_signoff, resume_provenance, server
from kiln.print_consent import (
    SOURCE_ALWAYS,
    SOURCE_ELICITED,
    SOURCE_STANDING_OPT_IN,
    SOURCE_WINDOW,
)
from kiln.print_signoff import SOURCE_QUEUED
from kiln.printers import base as printers_base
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
from tests._kiln_resume import reset_resume_records

JOB = "vase.gcode.3mf"
TOOLPATH = b"G28\nG1 Z0.2 F600\n; layer 40 of the vase\n"
RECOVERY = b"G1 Z8.2 F600\n; the vase again from layer 40\n"


def _png(width: int = 640, height: int = 480, gray: int = 128) -> bytes:
    """A real PNG the snapshot screen accepts: big enough, mid-bright, and
    varied enough not to read as a blank frame."""
    import struct
    import zlib

    rows = b""
    for y in range(height):
        row = b"\x00"
        for x in range(width):
            v = (gray + ((x * 7 + y * 13) % 90)) % 256
            row += bytes((v, v, v))
        rows += row

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


FRAME = _png()


class _Machine(PrinterAdapter):
    """A printer whose print stopped (a cancel, a power cut): idle, its job
    gone, a serial so its plate has a record of its own, and a camera of its
    own that answers with a usable frame."""

    def __init__(self, serial: str = "KILNLOOK0001") -> None:
        self.serial = serial
        self.files: dict[str, bytes] = {}
        self.started: list[str] = []

    @property
    def name(self) -> str:
        return "kilntest"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return PrinterCapabilities(can_snapshot=True)

    def get_state(self) -> PrinterState:
        return PrinterState(state=PrinterStatus.IDLE, connected=True)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def get_snapshot(self) -> bytes:
        return FRAME

    def list_files(self) -> list[PrinterFile]:
        return [PrinterFile(name=n, path=n, size_bytes=len(b)) for n, b in self.files.items()]

    def upload_file(self, file_path: str) -> UploadResult:
        name = os.path.basename(file_path)
        self.files[name] = Path(file_path).read_bytes()
        return UploadResult(success=True, file_name=name, message="ok")

    def _start_print_impl(self, file_name: str, **kwargs) -> PrintResult:
        self.started.append(file_name)
        return PrintResult(success=True, message="started")


_Machine.__abstractmethods__ = frozenset()


class _FakeMCP:
    def __init__(self) -> None:
        self.tools: dict = {}

    def tool(self, *a, **k):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn

        return deco


@pytest.fixture()
def machine(monkeypatch, tmp_path):
    printer = _Machine()
    printer._kiln_registered_name = "garage"
    monkeypatch.setattr(server, "_resolve_adapter", lambda *_a, **_k: printer)
    monkeypatch.setattr(server, "_resolve_control_target", lambda name=None: (printer, "garage"))
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(printers_base, "_preflight_upload_or_raise", lambda _a, path: path)
    monkeypatch.setattr(printers_base, "_incomplete_upload_reason", lambda _a, _path: None)
    monkeypatch.setattr(monitor_twin, "_TWIN_DIR", tmp_path / "twin")
    monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", tmp_path / "twin" / "active.json")
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    reset_resume_records()
    print_signoff.clear()
    yield printer
    reset_resume_records()
    print_signoff.clear()


@pytest.fixture()
def look_at_plate(machine):
    """The registered ``look_at_plate`` tool, as an agent calls it."""
    from kiln.plugins import homing_tools

    mcp = _FakeMCP()
    homing_tools._HomingToolsPlugin().register(mcp)
    return mcp.tools["look_at_plate"]


def _kiln_printed(machine: _Machine, tmp_path: Path) -> str:
    """Kiln started the vase on *machine*: the plate record holds its part,
    and Kiln kept its toolpath with its hash.  Returns the kept toolpath."""
    from kiln.registry import machine_fingerprint

    kept = tmp_path / "kept-vase.gcode"
    kept.write_bytes(TOOLPATH)
    (tmp_path / "twin").mkdir(exist_ok=True)
    active = monitor_twin._read_json(monitor_twin._ACTIVE_FILE, {}) or {}
    active[JOB] = {
        "file_name": JOB, "printer_name": "garage", "machine": machine_fingerprint(machine),
        "started_at": "2026-01-01T00:00:00+00:00", "gcode": str(kept),
        "gcode_sha256": hashlib.sha256(TOOLPATH).hexdigest(), "mesh": None,
    }
    monitor_twin._write_json(monitor_twin._ACTIVE_FILE, active)
    plate_state.mark_occupied(machine, plate_state.PlateJob(file=JOB, max_z_mm=40.0), source="kiln_started_print")
    return str(kept)


def _recovery(machine: _Machine, tmp_path: Path) -> str:
    """Kiln printed the vase, the print stopped, and a recovery maker built a
    file that picks it up again, offered it to the record and uploaded it
    through Kiln.  Returns the printer-side name."""
    kept = _kiln_printed(machine, tmp_path)
    built = tmp_path / "vase_resume_from_40.gcode"
    built.write_bytes(RECOVERY)
    record, why = resume_provenance.try_record_resume(
        str(built), source=kept, adapter=machine, made_by="recover_power_loss_print",
    )
    assert record is not None, why
    return machine.upload_file(str(built)).file_name


def _cleared_by(source: str | None, name: str) -> None:
    """The clearance a start carries: *source*, or none at all."""
    print_signoff.clear()
    if source is not None:
        print_signoff.grant("start_print", name, "garage", source=source)


#: Every way a start goes ahead with nobody asked about this print.
UNASKED = {
    "no yes": None,
    "standing window": SOURCE_WINDOW,
    "always allow": SOURCE_ALWAYS,
    "queued job": SOURCE_QUEUED,
    "watched folder": SOURCE_STANDING_OPT_IN,
}


# ---------------------------------------------------------------------------
# The agent's path: held, a frame handed over, a look, the start again
# ---------------------------------------------------------------------------


def test_the_held_recovery_hands_over_a_frame_of_the_plate(machine, tmp_path):
    name = _recovery(machine, tmp_path)
    _cleared_by(SOURCE_WINDOW, name)
    held = plate_state.start_refusal(machine, file_name=name)
    assert held["error"]["code"] == plate_state.RECOVERY_NEEDS_A_YES_CODE
    assert held["snapshot_path"] and Path(held["snapshot_path"]).read_bytes() == FRAME


@pytest.mark.parametrize("unasked", list(UNASKED), ids=list(UNASKED))
def test_a_look_that_says_clear_starts_nothing_unasked(machine, tmp_path, look_at_plate, unasked):
    name = _recovery(machine, tmp_path)
    _cleared_by(UNASKED[unasked], name)
    assert plate_state.start_hold(machine, file_name=name) is not None, "held before the look"
    print_signoff.clear()
    picture = look_at_plate()
    assert picture[0]["success"] is True
    judged = look_at_plate(seen="clear")
    assert judged["success"] is True, judged
    _cleared_by(UNASKED[unasked], name)
    assert plate_state.start_hold(machine, file_name=name) is not None, (
        "a look that says the plate is empty started the recovery with nobody asked"
    )


def test_a_look_that_says_clear_is_not_the_persons_yes_either(machine, tmp_path, look_at_plate):
    """With the part gone there is nothing to pick up again: even the
    person's own yes does not start the recovery onto an empty plate."""
    name = _recovery(machine, tmp_path)
    look_at_plate()
    look_at_plate(seen="clear")
    _cleared_by(SOURCE_ELICITED, name)
    assert plate_state.start_hold(machine, file_name=name) is not None


@pytest.mark.parametrize("seen", ["occupied", "as_recorded"])
def test_a_look_that_sees_the_part_leaves_it_waiting_for_the_person(machine, tmp_path, look_at_plate, seen):
    name = _recovery(machine, tmp_path)
    look_at_plate()
    assert look_at_plate(seen=seen)["success"] is True
    for unasked, source in UNASKED.items():
        _cleared_by(source, name)
        held = plate_state.start_hold(machine, file_name=name)
        assert held is not None and held[0] == plate_state.RECOVERY_NEEDS_A_YES_CODE, unasked
    _cleared_by(SOURCE_ELICITED, name)
    assert plate_state.start_hold(machine, file_name=name) is None, "the person's own yes still starts it"


# ---------------------------------------------------------------------------
# The print queue: the job waits, and a look does not send it
# ---------------------------------------------------------------------------


@pytest.fixture()
def queue_world(machine):
    from kiln.events import EventBus
    from kiln.queue import PrintQueue
    from kiln.registry import PrinterRegistry
    from kiln.scheduler import JobScheduler

    queue, registry = PrintQueue(), PrinterRegistry()
    registry.register("garage", machine)
    sched = JobScheduler(queue, registry, EventBus(), poll_interval=0.1, max_retries=2)
    return queue, sched


def test_the_queue_does_not_send_the_recovery_after_a_look_says_clear(machine, tmp_path, look_at_plate, queue_world):
    queue, sched = queue_world
    name = _recovery(machine, tmp_path)
    job = queue.submit(name, printer_name="garage")
    sched.tick()
    assert machine.started == [], "a queued job is not the person's yes to a recovery"
    wait = (queue.get_job(job).metadata or {}).get("waiting") or {}
    assert wait.get("code") == plate_state.RECOVERY_NEEDS_A_YES_CODE, wait
    look_at_plate()
    look_at_plate(seen="clear")
    sched.tick()
    sched.tick()
    assert machine.started == [], "a look that says the plate is empty sent the recovery"
