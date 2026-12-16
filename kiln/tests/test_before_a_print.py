"""Kiln's servers may say something before a kept version prints.

Through the real adapter template (``PrinterAdapter.start_print`` runs the
pre-print gate) and the real request helper, with only the network and the
sign-in stood in:

* the servers answer a hold: the start is refused with their sentence,
  nothing reaches the printer, and the same start again goes through;
* each miss (offline, signed out, no answer, refused) starts as it would
  have, saying nothing;
* a one-step print a person runs is asked about the same way, through the
  real pipelines and tools;
* a start nobody asked for in the call making it (the queue's own, a
  standing yes) is never asked about;
* only the version id leaves this computer.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

import pytest

httpx = pytest.importorskip("httpx")

from kiln import auth_session, before_a_print, print_signoff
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

VERSION = "ver-7f3a"
SAID = "Something about this version, worded by Kiln's servers."


class _Printer(PrinterAdapter):
    def __init__(self) -> None:
        self.sent: list[str] = []

    @property
    def name(self) -> str:
        return "fake"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return PrinterCapabilities()

    def get_state(self) -> PrinterState:
        return PrinterState(state=PrinterStatus.IDLE, connected=True)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def list_files(self) -> list[PrinterFile]:
        return [PrinterFile(name="part.gcode", path="part.gcode", size_bytes=1)]

    def upload_file(self, file_path: str) -> UploadResult:
        return UploadResult(success=True, file_name=os.path.basename(file_path), message="ok")

    def _start_print_impl(self, file_name: str, **kwargs: Any) -> PrintResult:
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
        return True

    def delete_file(self, file_path: str) -> bool:
        return True


class _Response:
    def __init__(self, status: int, data: Any) -> None:
        self.status_code = status
        self._data = data
        self.headers: dict[str, str] = {}
        self.content = b""

    def json(self) -> Any:
        return self._data


class _Servers:
    """Kiln's servers as this computer meets them: holds a version once,
    then lets the same version through.  ``mode`` stands in a miss."""

    def __init__(self) -> None:
        self.mode = "answer"
        self.held: set[str] = set()
        self.asked: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **sent: Any) -> _Response:
        if not url.endswith(before_a_print.PATH):
            return _Response(404, {"status": "error", "error": "Not here."})
        self.asked.append({"method": method, "url": url, **sent})
        if self.mode == "offline":
            raise httpx.ConnectError("no route")
        if self.mode == "no_answer":
            raise httpx.ReadTimeout("no answer")
        if self.mode == "refused":
            return _Response(403, {"status": "error", "error": "Not allowed."})
        version = (sent.get("json") or {}).get("version_id")
        if version in self.held:
            return _Response(200, {"status": "success", "success": True, "hold": False, "say": "Already said."})
        self.held.add(version)
        return _Response(200, {"status": "success", "success": True, "hold": True, "say": SAID})


@pytest.fixture
def servers(monkeypatch, tmp_path):
    # The install a customer has: no private package beside it.
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setenv(before_a_print.TEST_OPT_IN_ENV, "1")
    monkeypatch.delenv(before_a_print.SWITCH_ENV, raising=False)
    print_signoff._reset_for_tests()
    fake = _Servers()
    monkeypatch.setattr(httpx, "request", fake.request)
    monkeypatch.setattr(
        auth_session, "resolve_api_bearer", lambda *a, **k: auth_session.ApiBearer(token="t0k", state="live"),
    )
    yield fake
    print_signoff._reset_for_tests()


def test_a_hold_refuses_with_the_servers_sentence_and_the_same_start_again_prints(servers):
    printer = _Printer()
    first = printer.start_print("part.gcode", version_id=VERSION)
    assert first.success is False and first.refused_before_send is True
    assert getattr(first, "code", "") == before_a_print.CODE
    assert first.message.startswith(SAID)
    assert "start the same print again" in first.message
    assert printer.sent == [], "a held start never reaches the printer"

    again = printer.start_print("part.gcode", version_id=VERSION)
    assert again.success is True and printer.sent == ["part.gcode"]
    assert "Already said" not in again.message, "words without a hold are not shown"
    assert len(servers.asked) == 2


@pytest.mark.parametrize("miss", ["offline", "no_answer", "refused", "signed_out"])
def test_every_miss_prints_as_it_would_have(servers, monkeypatch, miss):
    if miss == "signed_out":
        monkeypatch.setattr(
            auth_session, "resolve_api_bearer", lambda *a, **k: auth_session.ApiBearer(token="", state="signed_out"),
        )
    else:
        servers.mode = miss
    printer = _Printer()
    result = printer.start_print("part.gcode", version_id=VERSION)
    assert result.success is True and printer.sent == ["part.gcode"]
    assert result.message == "started", "a miss says nothing"


def test_a_start_under_the_queues_name_is_never_asked_about(servers):
    printer = _Printer()
    print_signoff.grant("scheduler", "part.gcode", None, source=print_signoff.SOURCE_ELICITED)
    result = printer.start_print("part.gcode", version_id=VERSION)
    assert result.success is True and printer.sent == ["part.gcode"]
    assert servers.asked == []


def test_the_queue_starting_a_job_on_its_own_never_asks(servers, tmp_path):
    from kiln.events import EventBus
    from kiln.queue import PrintQueue
    from kiln.registry import PrinterRegistry
    from kiln.scheduler import JobScheduler

    printer = _Printer()
    registry = PrinterRegistry()
    registry.register("garage", printer)
    queue = PrintQueue(db_path=str(tmp_path / "q.db"))
    scheduler = JobScheduler(queue, registry, EventBus(), poll_interval=0.01)
    queue.submit("part.gcode", "garage", "test", metadata={"version_id": VERSION})
    scheduler.tick()
    assert printer.sent == ["part.gcode"]
    assert servers.asked == []


def test_only_the_version_id_leaves_this_computer(servers):
    printer = _Printer()
    printer.start_print("part.gcode", version_id=VERSION, material="PETG", serial="SN-123456", host="192.168.1.20")
    assert len(servers.asked) == 1
    asked = servers.asked[0]
    assert asked["method"] == "POST" and asked["url"].endswith(before_a_print.PATH)
    assert asked["json"] == {"version_id": VERSION}


def test_a_start_with_no_kept_version_is_not_asked_about(servers):
    printer = _Printer()
    result = printer.start_print("part.gcode")
    assert result.success is True and printer.sent == ["part.gcode"]
    assert servers.asked == []


# ---------------------------------------------------------------------------
# The one-step prints: a person's start is asked about, the queue's is not
# ---------------------------------------------------------------------------


def _cube(size: float = 20.0) -> bytes:
    """A closed cube as a binary STL."""
    import struct

    corners = [(x, y, z) for x in (0.0, size) for y in (0.0, size) for z in (0.0, size)]
    faces = [
        (0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6), (0, 1, 5), (0, 5, 4),
        (2, 6, 7), (2, 7, 3), (0, 4, 6), (0, 6, 2), (1, 3, 7), (1, 7, 5),
    ]
    out = b"\x00" * 80 + struct.pack("<I", len(faces))
    for face in faces:
        out += struct.pack("<3f", 0.0, 0.0, 0.0)
        for corner in face:
            out += struct.pack("<3f", *corners[corner])
        out += b"\x00\x00"
    return out


MODEL = _cube()


@pytest.fixture
def shop(servers, monkeypatch, tmp_path):
    """A registered printer, a stand-in slicer that keeps the real slice
    record, and a kept version whose model is the file being printed."""
    import hashlib
    import sqlite3
    import time
    from types import SimpleNamespace

    import kiln.history_vault as hv
    import kiln.monitor_twin as mt
    import kiln.persistence as persistence
    import kiln.preview_gate as pg
    from kiln import pipelines, preview_evidence, print_consent, server, slicer

    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    monkeypatch.setenv("KILN_DB_PATH", str(tmp_path / "kiln.db"))
    monkeypatch.setattr(persistence, "_db", None, raising=False)
    monkeypatch.setattr(hv, "_kiln_home", lambda: tmp_path / ".kiln")
    twin = tmp_path / ".kiln" / "monitor_twin"
    twin.mkdir(parents=True)
    monkeypatch.setattr(mt, "_TWIN_DIR", twin)
    monkeypatch.setattr(mt, "_SLICES_FILE", twin / "slices.json")
    preview_evidence._reset_for_tests()
    monkeypatch.setattr(pg, "_gate", pg.PreviewGate())

    model = tmp_path / "part.stl"
    model.write_bytes(MODEL)
    hv.HistoryVault().close()
    conn = sqlite3.connect(str(tmp_path / ".kiln" / "history_vault.db"))
    conn.execute(
        "INSERT INTO versions (version_id, design_id, parent_version_id, created_at, recipe, mesh_sha256) "
        "VALUES (?, ?, NULL, ?, '{}', ?)",
        (VERSION, "design-1", time.time(), hashlib.sha256(MODEL).hexdigest()),
    )
    conn.commit()
    conn.close()

    printer = _Printer()
    print_signoff.require_signoff(printer)
    sliced: list[str] = []

    def _slice(input_path: str, **kw: Any):
        out = tmp_path / "part.gcode"
        out.write_text("G28\n")
        sliced.append(input_path)
        slicer._record_slice(kw.get("profile"), os.path.abspath(input_path), str(out))
        return slicer.SliceResult(success=True, output_path=str(out), message="sliced", slicer="fake")

    monkeypatch.setattr(slicer, "slice_file", _slice)
    monkeypatch.setattr(pipelines, "_resolve_pipeline_adapter", lambda *_a, **_k: printer)
    monkeypatch.setattr(server, "_resolve_use_ams", lambda *a, **k: {"use_ams": False, "warnings": []})
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)

    async def _yes(ctx, message, **_kw):
        return print_consent.DialogAnswer("accept", "", choice=print_consent.CHOICE_THIS_PRINT)

    async def _no_account(*_a, **_k):
        return None

    monkeypatch.setattr(server, "host_can_ask_the_user", lambda *_a: True)
    monkeypatch.setattr(server, "ask_user_to_confirm", _yes)
    monkeypatch.setattr(server, "_consent_from_account", _no_account)

    def person_runs(tool: Any) -> dict[str, Any]:
        """One tool call a person approves: shown the print, asked, then run."""
        preview_evidence.record("stage", str(model), via="panel_fetch")
        issued = server.issue_preview_token(str(model), door="stage")
        assert issued["success"], issued

        async def _the_call():
            await server._obtain_print_consent(tool.__name__, {"model_path": str(model)}, object())
            return tool(str(model), printer_name="garage", preview_token=issued["token"], skip_validation=True)

        return asyncio.run(_the_call())

    yield SimpleNamespace(servers=servers, printer=printer, model=str(model), person_runs=person_runs, sliced=sliced)
    preview_evidence._reset_for_tests()


def _quick(shop) -> dict[str, Any]:
    from kiln import server

    return shop.person_runs(server.run_quick_print)


def _reslice(shop) -> dict[str, Any]:
    from kiln import server

    return shop.person_runs(server.run_reslice_and_print)


@pytest.mark.parametrize("run", [_quick, _reslice], ids=["quick_print", "reslice_and_print"])
def test_a_one_step_print_is_held_with_the_sentence_and_the_same_run_again_prints(shop, run):
    first = run(shop)
    assert first["success"] is False and shop.printer.sent == [], first
    assert first.get("code") == before_a_print.CODE, first
    assert SAID in first["message"] and "start the same print again" in first["message"]
    assert [a["json"] for a in shop.servers.asked] == [{"version_id": VERSION}]

    again = run(shop)
    assert again["success"] is True and shop.printer.sent == ["part.gcode"], again
    assert "code" not in again
    assert len(shop.servers.asked) == 2


@pytest.mark.parametrize("run", [_quick, _reslice], ids=["quick_print", "reslice_and_print"])
@pytest.mark.parametrize("miss", ["offline", "no_answer", "refused"])
def test_a_one_step_print_starts_on_every_miss(shop, run, miss):
    shop.servers.mode = miss
    out = run(shop)
    assert out["success"] is True and shop.printer.sent == ["part.gcode"], out
    assert len(shop.servers.asked) == 1


def test_a_pipeline_paused_before_its_start_is_asked_about_when_someone_resumes_it(shop):
    from kiln import pipelines

    yes = print_signoff.record_for(
        print_signoff.grant("run_quick_print", shop.model, "garage", source=print_signoff.SOURCE_PREVIEW_TOKEN)
    )
    print_signoff.clear()
    before = set(pipelines._executions)
    pipelines.quick_print(
        model_path=shop.model, printer_name="garage", skip_validation=True, pause_after_step=6, signoff=yes,
    )
    (new_id,) = set(pipelines._executions) - before
    run = pipelines._executions[new_id]
    assert run.state.value == "paused" and shop.servers.asked == []

    held = run.resume()
    assert held.success is False and shop.printer.sent == []
    assert SAID in held.message and held.steps[-1].data["code"] == before_a_print.CODE

    again = run.retry_step(len(held.steps) - 1)
    assert again.success is True and shop.printer.sent == ["part.gcode"]


def _queue_with(shop, tmp_path, metadata: dict[str, Any]):
    from kiln.events import EventBus
    from kiln.queue import PrintQueue
    from kiln.registry import PrinterRegistry
    from kiln.scheduler import JobScheduler

    registry = PrinterRegistry()
    registry.register("garage", shop.printer)
    queue = PrintQueue(db_path=str(tmp_path / "q.db"))
    scheduler = JobScheduler(queue, registry, EventBus(), poll_interval=0.01)
    scheduler._spawn = lambda work: work()
    yes = print_signoff.record_for(
        print_signoff.grant("multi_copy_print", shop.model, "garage", source=print_signoff.SOURCE_ELICITED)
    )
    print_signoff.clear()
    queue.submit("part.gcode", "garage", "test", metadata={"preview_signoff": yes, **metadata})
    return scheduler


def test_the_queue_laying_out_a_plate_on_its_own_never_asks(shop, tmp_path, monkeypatch):
    monkeypatch.setattr("kiln.printers.print_gate._concurrent_fleet_verdict", lambda adapter: None)
    scheduler = _queue_with(shop, tmp_path, {"fill": {"model_path": shop.model, "copies": 1}})
    scheduler.tick()
    assert shop.sliced and shop.printer.sent == ["part.gcode"]
    assert shop.servers.asked == []


def test_the_queue_starting_a_persons_job_on_its_own_never_asks(shop, tmp_path):
    scheduler = _queue_with(shop, tmp_path, {"version_id": VERSION})
    scheduler.tick()
    assert shop.printer.sent == ["part.gcode"]
    assert shop.servers.asked == []


@pytest.mark.parametrize(
    "source",
    [
        print_signoff.SOURCE_STANDING_OPT_IN,
        print_signoff.SOURCE_CI_BYPASS,
        print_signoff.SOURCE_RESUME,
        print_signoff.SOURCE_QUEUED,
        "standing_window",
        "always_allow",
    ],
)
def test_a_start_no_person_asked_for_in_its_call_is_never_asked_about(servers, source):
    printer = _Printer()
    print_signoff.grant("any_door", "part.gcode", None, source=source)
    result = printer.start_print("part.gcode", version_id=VERSION)
    assert result.success is True and printer.sent == ["part.gcode"]
    assert servers.asked == []
