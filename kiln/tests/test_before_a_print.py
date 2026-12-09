"""Kiln's servers may say something before a kept version prints.

Through the real adapter template (``PrinterAdapter.start_print`` runs the
pre-print gate) and the real request helper, with only the network and the
sign-in stood in:

* the servers answer a hold: the start is refused with their sentence,
  nothing reaches the printer, and the same start again goes through;
* each miss (offline, signed out, no answer, refused) starts as it would
  have, saying nothing;
* a start made on a stored yes (the queue's own tick, a pipeline step) is
  never asked about;
* only the version id leaves this computer.
"""

from __future__ import annotations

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


@pytest.mark.parametrize("door", ["scheduler", "pipeline"])
def test_a_start_on_a_stored_yes_is_never_asked_about(servers, door):
    printer = _Printer()
    print_signoff.grant(door, "part.gcode", None, source=print_signoff.SOURCE_QUEUED)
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
