"""Every poll of the live monitor reads the printer again, and says when.

The panel a person watches a print in asks for the printer's reading every
few seconds through ``kiln_monitor_snapshot``.  Each answer is a new reading
of the printer the panel is about:

- a reading that changed between two polls is in the second answer;
- a poll that names no printer and a poll that names the active printer by
  its saved name are answered from one reading, also when another printer is
  saved under the name ``default``;
- what Kiln is watching on a printer is the same answer whichever of its
  names the poll used;
- every answer says when Kiln read the printer and when the printer last
  reported, so a reader can show how old a reading is.

Run through the real poll verb, the real status tool and the real startup
step; the printer is a stand-in whose reading the test sets by hand.
"""

from __future__ import annotations

import contextlib
import json
import threading
from datetime import datetime, timedelta, timezone

import anyio
import pytest
import yaml

import kiln.registry as registry_module
import kiln.server as server
from kiln import local_monitor
from kiln.mcp_compat import FastMCP, call_registered_tool
from kiln.monitor_payload import MONITOR_STRUCTURED_CONTENT_KEY
from kiln.printers.base import (
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterState,
    PrinterStatus,
    PrintResult,
)
from kiln.registry import PrinterRegistry

ACTIVE = "workshop"
OTHER_HOST, ACTIVE_HOST = "192.0.2.10", "192.0.2.20"


class _StandIn(PrinterAdapter):
    """A printer whose reading the test sets by hand."""

    def __init__(self, host: str, api_key: str | None = None, **_: object) -> None:
        self.host = host
        self.serial = ""
        self.nozzle, self.bed = 29.0, 28.0
        self.age: float | None = None
        self.stale_after: float | None = None
        self.answers = True
        self._capabilities = PrinterCapabilities()

    @property
    def name(self) -> str:
        return "moonraker"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return self._capabilities

    def get_state(self) -> PrinterState:
        if not self.answers:
            return PrinterState(connected=False, state=PrinterStatus.OFFLINE)
        return PrinterState(
            connected=True,
            state=PrinterStatus.PRINTING,
            tool_temp_actual=self.nozzle,
            tool_temp_target=220.0,
            bed_temp_actual=self.bed,
            bed_temp_target=55.0,
            state_age_seconds=self.age,
            state_stale_after_seconds=self.stale_after,
        )

    def get_job(self) -> JobProgress:
        return JobProgress(file_name="part.gcode", completion=12.0)

    def _start_print_impl(self, file_name, **kwargs) -> PrintResult:
        return PrintResult(success=True, message="Started.")


_StandIn.__abstractmethods__ = frozenset()


@pytest.fixture
def two_saved_printers(tmp_path, monkeypatch):
    """A Kiln process just started with two saved printers: one saved as
    ``default``, and the active one under its own name.  Gives the active
    printer's stand-in."""
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (
        "KILN_PRINTER_HOST", "KILN_PRINTER_TYPE", "KILN_PRINTER_API_KEY", "KILN_PRINTER_SERIAL",
        "KILN_PRINTER_MODEL", "KILN_PRINTER_CONFIG_IGNORE_YAML",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    monkeypatch.setattr(server, "MoonrakerAdapter", _StandIn)

    registry = PrinterRegistry()
    monkeypatch.setattr(registry_module, "_registry_singleton", registry)
    monkeypatch.setattr(server, "_registry", registry)
    monkeypatch.setattr(server, "_adapter", None)
    monkeypatch.setattr(server, "_runtime_config_resolved", False)
    monkeypatch.setattr(server, "_watchers", {})
    local_monitor._reset_for_tests()

    config = tmp_path / ".kiln" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        yaml.safe_dump(
            {
                "printers": {
                    "default": {"type": "moonraker", "host": OTHER_HOST},
                    ACTIVE: {"type": "moonraker", "host": ACTIVE_HOST},
                },
                "active_printer": ACTIVE,
            }
        )
    )
    server._reload_env_config()
    server.register_configured_printers()
    printer = registry.get(ACTIVE)
    assert printer.host == ACTIVE_HOST
    yield printer
    local_monitor._reset_for_tests()


def _poll(**arguments) -> dict:
    """One poll through the verb the panel calls; the status in its answer."""
    mcp = FastMCP("monitor poll")
    assert local_monitor._register_snapshot_verb(mcp)
    result = anyio.run(call_registered_tool, mcp, "kiln_monitor_snapshot", arguments)
    payload = _answer(result)[MONITOR_STRUCTURED_CONTENT_KEY]
    assert "status" in payload, payload
    return payload["status"]


def _answer(result) -> dict:
    if isinstance(result, dict):
        return result
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
        return result[1]
    structured = getattr(result, "structured_content", None) or getattr(result, "structuredContent", None)
    if isinstance(structured, dict):
        return structured
    blocks = result if isinstance(result, list) else getattr(result, "content", None) or []
    for block in blocks:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            with contextlib.suppress(ValueError):
                return json.loads(text)
    raise AssertionError(f"unreadable tool result: {result!r}")


def _temps(status: dict) -> tuple[float, float]:
    return status["printer"]["tool_temp_actual"], status["printer"]["bed_temp_actual"]


@pytest.mark.parametrize("named", [None, ACTIVE, "default"], ids=["no name", "saved name", "default"])
def test_a_reading_that_changed_is_in_the_next_poll(two_saved_printers, named):
    arguments = {"printer_name": named} if named else {}
    assert _temps(_poll(**arguments)) == (29.0, 28.0)

    two_saved_printers.nozzle, two_saved_printers.bed = 140.0, 55.0

    assert _temps(_poll(**arguments)) == (140.0, 55.0)


def test_a_poll_with_no_name_and_one_with_the_saved_name_read_one_printer(two_saved_printers):
    """The panel opened by a call naming no printer and the one opened by a
    call naming it show the same reading."""
    _poll()
    _poll(printer_name=ACTIVE)

    two_saved_printers.nozzle, two_saved_printers.bed = 140.0, 55.0

    assert _temps(_poll()) == _temps(_poll(printer_name=ACTIVE)) == (140.0, 55.0)
    assert server._get_adapter() is two_saved_printers


class _Watch:
    """A background watch as the server keeps one: a name and a live thread."""

    def __init__(self, printer_name: str) -> None:
        self._printer_name = printer_name
        self._snapshot_interval = 60
        self._stall_timeout = 600
        self._result = None
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._done.wait, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._done.set()
        self._thread.join(timeout=5)


@pytest.mark.parametrize("watched_as", [ACTIVE, "default", ACTIVE.upper(), f"my {ACTIVE}"])
@pytest.mark.parametrize("named", [None, ACTIVE, "default"], ids=["no name", "saved name", "default"])
def test_a_watch_on_the_printer_is_seen_under_each_of_its_names(two_saved_printers, watched_as, named):
    """A watch started under one of the printer's names, or a mention of it
    as a person types it, is on the printer: a poll under any of its names
    says so."""
    arguments = {"printer_name": named} if named else {}
    assert _poll(**arguments)["kiln_watch"]["watch"]["active"] is False

    watch = _Watch(watched_as)
    server._watchers["w1"] = watch
    try:
        seen = _poll(**arguments)["kiln_watch"]["watch"]
    finally:
        watch.stop()

    assert seen["active"] is True
    assert seen["count"] == 1


@pytest.mark.parametrize("typed", ["GARAGE", "my garage"])
def test_a_mention_of_another_printer_never_shows_on_this_one(two_saved_printers, typed):
    from kiln.watch_state import kiln_watch_state

    garage = _StandIn(OTHER_HOST)
    server._get_registry().register("garage", garage)
    watch = _Watch(typed)
    server._watchers["w1"] = watch
    try:
        here = [_poll()["kiln_watch"]["watch"], _poll(printer_name=ACTIVE)["kiln_watch"]["watch"]]
        there = kiln_watch_state("garage", adapter=garage)["watch"]
    finally:
        watch.stop()

    assert here == [{"active": False, "count": 0}] * 2
    assert there["active"] is True


def test_a_watch_on_another_printer_is_not_counted(two_saved_printers):
    watch = _Watch("another printer")
    server._watchers["w1"] = watch
    try:
        seen = _poll()["kiln_watch"]["watch"]
    finally:
        watch.stop()

    assert seen == {"active": False, "count": 0}


def _moment(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    assert moment.tzinfo is not None, "a time with no zone cannot be compared across computers"
    return moment


def _now() -> datetime:
    """Now, to the millisecond: as fine as an answer says its times, so a
    read inside the same millisecond never looks earlier than its start."""
    return _moment(datetime.now(tz=timezone.utc).isoformat(timespec="milliseconds"))


@pytest.mark.parametrize("detail", ["lite", "full"])
def test_every_answer_says_when_it_was_read(two_saved_printers, detail):
    before = _now()
    status = server.printer_status(detail=detail)
    after = _now()

    assert before <= _moment(status["read_at"]) <= after
    # A printer asked on every read reported when it was read.
    assert status["printer_reported_at"] == status["read_at"]


def test_a_reading_the_printer_gave_earlier_carries_that_earlier_time(two_saved_printers):
    two_saved_printers.age = 42.0

    status = _poll()

    read, reported = _moment(status["read_at"]), _moment(status["printer_reported_at"])
    assert read - reported == timedelta(seconds=42)


def test_two_polls_carry_two_read_times(two_saved_printers):
    first = _moment(_poll()["read_at"])
    second = _moment(_poll()["read_at"])

    assert second > first


def test_a_printer_that_did_not_answer_has_no_report_time(two_saved_printers):
    two_saved_printers.answers = False

    status = _poll()

    assert _moment(status["read_at"])
    assert "printer_reported_at" not in status


def test_a_kept_report_of_unknown_age_has_no_report_time(two_saved_printers):
    """A printer that sends reports on its own, before the age of the one
    Kiln holds is known: no time is made up for it."""
    two_saved_printers.stale_after = 60.0

    status = _poll()

    assert _moment(status["read_at"])
    assert "printer_reported_at" not in status
