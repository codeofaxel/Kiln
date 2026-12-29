"""The loops that decide "has this print ended" must see a fault correctly.

Each loop is driven here, not asserted about.  Two accessors, two
directions:

* ``confirmed_state`` -- "has it ENDED".  Looks through a fault, never
  through staleness, because an expired reading is not evidence that anything
  finished and a watch closed on one is a watch closed on a live print.
* ``effective_state`` -- "might it be BUSY".  Looks through both, because a
  refused action is an inconvenience and acting on an occupied machine is a
  crash.

The classes below are split on exactly that line.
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


@pytest.fixture(autouse=True)
def _no_rate_limiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tool limiter is off, so each test meets only the block it checks."""
    from kiln.server import _tool_limiter

    monkeypatch.setattr(_tool_limiter, "check", lambda *a, **kw: None)


def _state(
    run: PrinterStatus,
    *,
    fault: bool = False,
    stale: bool = False,
    connected: bool = True,
) -> PrinterState:
    """A reading of a machine doing *run*, optionally faulted and/or stale."""
    kwargs: dict[str, Any] = {}
    if stale:
        kwargs["state_age_seconds"] = 1396.0
        kwargs["state_stale_after_seconds"] = 60.0
    return PrinterState(
        connected=connected,
        state=run,
        print_error=FAULT if fault else None,
        **kwargs,
    )


def _adapter(state: PrinterState, job: JobProgress | None = None) -> mock.MagicMock:
    a = mock.MagicMock()
    a.name = "test-printer"
    a.capabilities = PrinterCapabilities(can_snapshot=False)
    a.get_state.return_value = state
    a.get_job.return_value = job or JobProgress(
        completion=12.0, file_name="plate_1.3mf"
    )
    return a


# ---------------------------------------------------------------------------
# "Has it ended" -- through a fault, never through silence
# ---------------------------------------------------------------------------


class TestTheEndingQuestion:
    """A fault must not end a print; silence must not end one either."""

    def test_the_accessor_answers_both_halves(self) -> None:
        """The contract the loops below depend on, stated once."""
        faulted = _state(PrinterStatus.PRINTING, fault=True)
        silent = _state(PrinterStatus.IDLE, stale=True)

        # A fault took the headline, but the machine is printing.
        assert faulted.state is PrinterStatus.ERROR
        assert faulted.confirmed_state is PrinterStatus.PRINTING
        # An expired reading confirms nothing, whatever it last said.
        assert silent.effective_state is PrinterStatus.IDLE
        assert silent.confirmed_state is PrinterStatus.STALE

    def test_the_first_layer_watch_survives_a_fault(self) -> None:
        """A fault raised during the first layers, which is when this monitor
        is watching, must not close the watch; closing it abandons the print
        it was opened for.
        """
        from kiln.print_monitor import FirstLayerMonitor, MonitorPolicy

        monitor = FirstLayerMonitor(
            _adapter(_state(PrinterStatus.PRINTING, fault=True)),
            "test-printer",
            policy=MonitorPolicy(
                first_layer_delay_seconds=0,
                first_layer_check_count=1,
                first_layer_interval_seconds=0,
                monitoring_mode="telemetry",
            ),
        )

        result = monitor.monitor()

        assert result.outcome != "print_ended"

    def test_the_first_layer_watch_still_sits_through_silence(self) -> None:
        """A reading that has expired over an idle run state is not evidence
        the print finished, so the watch stays open.
        """
        from kiln.print_monitor import FirstLayerMonitor, MonitorPolicy

        monitor = FirstLayerMonitor(
            _adapter(_state(PrinterStatus.IDLE, stale=True)),
            "test-printer",
            policy=MonitorPolicy(
                first_layer_delay_seconds=0,
                first_layer_check_count=1,
                first_layer_interval_seconds=0,
                monitoring_mode="telemetry",
            ),
        )

        result = monitor.monitor()

        assert result.outcome != "print_ended"

    def test_the_first_layer_watch_still_stops_when_the_print_really_ends(
        self,
    ) -> None:
        """Guard on the other side: it must not become un-endable."""
        from kiln.print_monitor import FirstLayerMonitor, MonitorPolicy

        monitor = FirstLayerMonitor(
            _adapter(_state(PrinterStatus.IDLE)),
            "test-printer",
            policy=MonitorPolicy(
                first_layer_delay_seconds=0,
                first_layer_check_count=1,
                first_layer_interval_seconds=0,
                monitoring_mode="telemetry",
            ),
        )

        result = monitor.monitor()

        assert result.outcome == "print_ended"

    def test_await_completion_does_not_call_a_faulted_print_over(self) -> None:
        from unittest.mock import patch

        from kiln import server

        adapter = _adapter(_state(PrinterStatus.PRINTING, fault=True))
        with patch("kiln.server._get_adapter", return_value=adapter):
            out = server.await_print_completion(timeout=1, poll_interval=1)

        assert out["outcome"] not in ("completed", "failed")

    def test_await_completion_gives_a_faulted_idle_machine_an_outcome(self) -> None:
        """The other half: a job whose machine sits idle showing a fault must
        still get an outcome, not fall between both branches.  The printer
        named no finish, so the outcome is the fault's, never "completed"."""
        from unittest.mock import patch

        from kiln import server

        adapter = _adapter(
            _state(PrinterStatus.IDLE, fault=True), JobProgress(file_name="p.3mf")
        )
        with patch("kiln.server._get_adapter", return_value=adapter):
            out = server.await_print_completion(timeout=30, poll_interval=1)

        assert out["outcome"] == "failed"

    def test_await_completion_does_not_call_a_bare_idle_finished(self) -> None:
        """An idle printer that names no ending, shows no fault and no job at
        100% is answered as unknown, in words to show the person."""
        from unittest.mock import patch

        from kiln import server

        adapter = _adapter(_state(PrinterStatus.IDLE), JobProgress(file_name="p.3mf", completion=40.0))
        with patch("kiln.server._get_adapter", return_value=adapter):
            out = server.await_print_completion(timeout=30, poll_interval=1)

        assert out["outcome"] == "unknown"
        assert "does not know how this print ended" in out["message"]

    def test_await_completion_does_not_call_a_lost_printer_failed(self) -> None:
        """Losing contact says nothing about the print: unknown, never failed."""
        from unittest.mock import patch

        from kiln import server

        adapter = _adapter(_state(PrinterStatus.OFFLINE, connected=False), JobProgress(file_name="p.3mf"))
        with patch("kiln.server._get_adapter", return_value=adapter):
            out = server.await_print_completion(timeout=30, poll_interval=1)

        assert out["outcome"] == "unknown" and "error" not in out
        assert "lost contact" in out["message"]

    def test_the_cli_wait_does_not_call_a_faulted_print_over(self) -> None:
        """`kiln printer wait` must not report a running print as finished."""
        from click.testing import CliRunner

        from kiln.cli.main import cli

        adapter = _adapter(_state(PrinterStatus.PRINTING, fault=True))
        with mock.patch("kiln.cli.main._get_adapter_from_ctx", return_value=adapter):
            out = CliRunner().invoke(
                cli, ["wait", "--interval", "1", "--timeout", "2", "--json"]
            )

        # Neither ending branch may fire: the print is still running.
        assert "final_state" not in (out.output or "")

    def test_the_cli_wait_reports_a_faulted_idle_machine_as_finished(self) -> None:
        """A machine that latched a code after the print ended still
        produces an ending."""
        from click.testing import CliRunner

        from kiln.cli.main import cli

        adapter = _adapter(_state(PrinterStatus.IDLE, fault=True))
        with mock.patch("kiln.cli.main._get_adapter_from_ctx", return_value=adapter):
            out = CliRunner().invoke(
                cli, ["wait", "--interval", "1", "--timeout", "5", "--json"]
            )

        # It reaches an ending, and the label it prints is the headline, the
        # fault.
        assert '"final_state"' in (out.output or "")
        assert '"error"' in (out.output or "")

    def test_the_background_watch_survives_a_fault(self) -> None:
        """The watch a user opens on a print, closed by a clumping probe."""
        from kiln.plugins.monitoring_tools import _PrintWatcher

        watcher = _PrintWatcher(
            "w1",
            _adapter(_state(PrinterStatus.PRINTING, fault=True)),
            "test-printer",
            snapshot_interval=9999,
            poll_interval=1,
            timeout=1,
            stall_timeout=0,
        )
        # The loop's clock starts now.
        watcher._start_time = time.time()
        watcher._run()

        # It ran out its (1s) timeout instead of declaring the print over.
        assert (watcher._result or {}).get("outcome") == "timeout"

    def test_the_background_watch_still_ends_on_a_real_ending(self) -> None:
        """Guard on the other side: it must not become un-endable."""
        from kiln.plugins.monitoring_tools import _PrintWatcher

        watcher = _PrintWatcher(
            "w2",
            _adapter(_state(PrinterStatus.ERROR)),
            "test-printer",
            snapshot_interval=9999,
            poll_interval=1,
            timeout=30,
            stall_timeout=0,
        )
        # The loop's clock starts now.
        watcher._start_time = time.time()
        watcher._run()

        assert (watcher._result or {}).get("outcome") == "failed"

    def test_the_lifecycle_wrap_does_not_file_a_running_print_as_failed(
        self,
    ) -> None:
        """A fault mid-print is not a terminal transition, on every status
        read: the running print is not recorded as failed, and its real
        ending is recorded when it comes.
        """
        from kiln.printers.base import _feed_outcome_lifecycle

        asked: list[tuple] = []

        def _spy(prev, new):
            asked.append((prev, new))
            return False

        with (
            mock.patch("kiln.auto_record_hook.is_terminal_transition", _spy),
            mock.patch(
                "kiln.auto_record_hook.observe_state", return_value="printing"
            ),
            mock.patch("kiln.auto_record_hook.reconcile_pending_outcomes"),
        ):
            adapter = _adapter(_state(PrinterStatus.PRINTING, fault=True))
            adapter._kiln_outcome_delegated = False
            _feed_outcome_lifecycle(adapter, adapter.get_state.return_value)

        assert asked, "the lifecycle wrap did not run"
        # The edge it was asked about must be the RUN state, never the fault.
        assert all(new != "error" for _prev, new in asked), asked


# ---------------------------------------------------------------------------
# "Might it be busy" -- through everything, fail closed
# ---------------------------------------------------------------------------


class TestTheBusyQuestion:
    """Every refusal that protects a machine mid-job."""

    def test_a_mid_print_z_home_is_still_blocked_on_a_faulted_print(self) -> None:
        """Homing Z mid-print drives the nozzle through the part."""
        from unittest.mock import patch

        from kiln import server

        adapter = _adapter(_state(PrinterStatus.PRINTING, fault=True))
        with patch("kiln.server._get_adapter", return_value=adapter):
            out = server.send_gcode("G28 Z")

        assert out["success"] is False
        # The mid-print refusal specifically -- a generic failure would let
        # this pass while the block itself had stopped matching.
        assert out["error"]["code"] == "GCODE_MIDPRINT_Z_HOME"
        adapter.send_gcode.assert_not_called()

    def test_a_mid_print_z_home_is_blocked_on_a_silent_printer_too(self) -> None:
        """Reading through staleness here is the conservative direction."""
        from unittest.mock import patch

        from kiln import server

        adapter = _adapter(_state(PrinterStatus.PRINTING, stale=True))
        with patch("kiln.server._get_adapter", return_value=adapter):
            out = server.send_gcode("G28 Z")

        assert out["success"] is False
        assert out["error"]["code"] == "GCODE_MIDPRINT_Z_HOME"

    def test_a_filament_op_is_still_refused_during_a_faulted_print(self) -> None:
        from kiln.printers.base import PrinterAdapter, PrinterError

        adapter = mock.MagicMock()
        adapter.get_state.return_value = _state(PrinterStatus.PRINTING, fault=True)

        with pytest.raises(PrinterError, match="while a print is running"):
            PrinterAdapter._prepare_filament_op(
                adapter,
                "load",
                slot=None,
                material=None,
                temperature=None,
                length_mm=None,
            )

    def test_a_paused_faulted_print_still_warns_the_extruder_is_over_the_part(
        self,
    ) -> None:
        """A pause caused BY a fault is the commonest paused case there is."""
        from kiln.printers.base import PrinterAdapter

        adapter = mock.MagicMock()
        adapter.get_state.return_value = _state(PrinterStatus.PAUSED, fault=True)
        adapter._filament_material_window.return_value = (200.0, 220.0, "test")
        adapter._done_by_the_printer.return_value = None

        plan = PrinterAdapter._prepare_filament_op(
            adapter,
            "purge",
            slot=None,
            material=None,
            temperature=None,
            length_mm=50.0,
        )

        assert plan.printer_paused is True

    def test_resume_verification_is_not_fooled_by_a_fault(self) -> None:
        """A fault landing during the pause must not read as "it resumed"."""
        from kiln.printers.base import PrinterAdapter, PrintResult

        adapter = mock.MagicMock()
        adapter._RESUME_VERIFY_TIMEOUT = 0.0
        adapter._RESUME_VERIFY_INTERVAL = 0.0
        adapter.get_state.return_value = _state(PrinterStatus.PAUSED, fault=True)

        out = PrinterAdapter._verify_resume_took(
            adapter, PrintResult(success=True, message="sent")
        )

        assert out.success is False
        assert "still reports paused" in out.message

    def test_the_pause_keep_alive_is_not_ended_by_a_fault(self) -> None:
        """A fault arriving during a pause is not the pause ending."""
        assert (
            _state(PrinterStatus.PAUSED, fault=True).confirmed_state
            is PrinterStatus.PAUSED
        )


# ---------------------------------------------------------------------------
# The readers that hold a WORD, not an object
# ---------------------------------------------------------------------------


class TestTheSerializedWord:
    """A printer that went silent or faulted mid-job stays in every "this
    machine is working" listing, read from the run state, not the headline.
    """

    def test_the_row_helper_sees_through_both_promotions(self) -> None:
        from kiln.printers.base import row_run_state

        faulted = _state(PrinterStatus.PRINTING, fault=True).to_dict()
        silent = _state(PrinterStatus.PRINTING, stale=True).to_dict()
        plain = _state(PrinterStatus.PRINTING).to_dict()

        assert row_run_state(faulted) == "printing"
        assert row_run_state(silent) == "printing"
        assert row_run_state(plain) == "printing"

    def test_the_fleet_row_carries_what_the_classifiers_need(self) -> None:
        """The registry's row carries the displaced run state for the
        classifiers downstream."""
        from kiln.printers.base import row_run_state, status_is_occupied
        from kiln.registry import PrinterRegistry

        registry = PrinterRegistry()
        registry.register(
            "a1", _adapter(_state(PrinterStatus.PRINTING, fault=True))
        )
        rows = registry.get_fleet_status()

        row = rows[0] if isinstance(rows, list) else list(rows.values())[0]
        assert row["state"] == "error"
        assert row_run_state(row) == "printing"
        assert status_is_occupied(row_run_state(row)) is True

    def test_the_trim_guard_will_not_kill_a_watch_on_a_faulted_print(self) -> None:
        """The trim guard keeps a server watching a faulted live print."""
        from kiln import serve_siblings

        adapter = _adapter(_state(PrinterStatus.PRINTING, fault=True))
        registry = mock.MagicMock()
        registry.list_all.return_value = {"a1": adapter}

        with mock.patch("kiln.server._get_registry", return_value=registry):
            out = serve_siblings.printing_now()

        assert out["active"], out

    def test_the_camera_does_not_go_dark_at_the_fault(self) -> None:
        """The moment a fault appears is the moment someone wants to look."""
        from kiln.local_monitor import _camera_frame

        status = {"printer": _state(PrinterStatus.PRINTING, fault=True).to_dict()}
        adapter = _adapter(_state(PrinterStatus.PRINTING, fault=True))
        adapter.get_snapshot.return_value = b"\xff\xd8\xff\xd9"

        with (
            mock.patch("kiln.server._get_adapter", return_value=adapter),
            mock.patch("kiln.server._get_registry"),
        ):
            frame, note = _camera_frame(None, status)

        assert frame is not None, note

    def test_the_watch_block_says_a_print_is_on_a_faulted_machine(self) -> None:
        from kiln.watch_state import kiln_watch_state

        faulted = _state(PrinterStatus.PRINTING, fault=True).to_dict()
        from kiln.printers.base import row_run_state

        watch = kiln_watch_state(
            "default", adapter=object(), state_word=row_run_state(faulted)
        )

        assert watch["printing"] is True


# ---------------------------------------------------------------------------
# The remaining loops, driven rather than described
# ---------------------------------------------------------------------------


class TestTheLastLoops:
    """The scheduler and background watch, driven through a fault."""

    def test_the_scheduler_does_not_close_a_job_on_a_faulted_print(self) -> None:
        """A fault mid-print is not the job ending."""
        from kiln.scheduler import JobScheduler

        queue, registry, bus = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
        registry.get.return_value = _adapter(
            _state(PrinterStatus.PRINTING, fault=True)
        )
        sched = JobScheduler(queue, registry, bus)
        sched._active_jobs = {"j1": "a1"}
        sched._emergency_block_reason = lambda _n: None

        out = sched.tick()

        assert out["completed"] == []
        assert out["failed"] == []

    def test_the_scheduler_closes_a_job_on_a_faulted_idle_machine(self) -> None:
        """A machine that latched a code after the print ended closes the job."""
        from kiln.scheduler import JobScheduler

        queue, registry, bus = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
        registry.get.return_value = _adapter(_state(PrinterStatus.IDLE, fault=True))
        sched = JobScheduler(queue, registry, bus)
        sched._active_jobs = {"j1": "a1"}
        sched._emergency_block_reason = lambda _n: None

        out = sched.tick()

        assert out["completed"] == ["j1"]

    def test_the_scheduler_still_closes_a_job_on_a_real_ending(self) -> None:
        from kiln.scheduler import JobScheduler

        queue, registry, bus = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
        registry.get.return_value = _adapter(_state(PrinterStatus.IDLE))
        sched = JobScheduler(queue, registry, bus)
        sched._active_jobs = {"j1": "a1"}
        sched._emergency_block_reason = lambda _n: None

        out = sched.tick()

        assert out["completed"] == ["j1"]

    def test_the_scheduler_does_not_close_a_job_on_a_silent_printer(self) -> None:
        """A silent printer's job stays open."""
        from kiln.scheduler import JobScheduler

        queue, registry, bus = mock.MagicMock(), mock.MagicMock(), mock.MagicMock()
        registry.get.return_value = _adapter(_state(PrinterStatus.IDLE, stale=True))
        sched = JobScheduler(queue, registry, bus)
        sched._active_jobs = {"j1": "a1"}
        sched._emergency_block_reason = lambda _n: None

        out = sched.tick()

        assert out["completed"] == []

    def test_await_completion_does_not_call_a_silent_printer_finished(self) -> None:
        """``effective_state`` here would report a print that went quiet as
        completed; that is why these loops use ``confirmed_state``."""
        from unittest.mock import patch

        from kiln import server

        adapter = _adapter(_state(PrinterStatus.IDLE, stale=True))
        with patch("kiln.server._get_adapter", return_value=adapter):
            out = server.await_print_completion(timeout=1, poll_interval=1)

        assert out["outcome"] not in ("completed", "failed")

    def test_the_background_watch_completes_on_a_faulted_idle_machine(self) -> None:
        """The watch ends on a machine that is idle with a fault latched, and
        says the print failed: the fault is the evidence of how it ended."""
        import time

        from kiln.plugins.monitoring_tools import _PrintWatcher

        watcher = _PrintWatcher(
            "w3",
            _adapter(_state(PrinterStatus.IDLE, fault=True)),
            "test-printer",
            snapshot_interval=9999,
            poll_interval=1,
            timeout=120,
            stall_timeout=0,
        )
        watcher._start_time = time.time() - 40
        watcher._run()

        assert (watcher._result or {}).get("outcome") == "failed"

    def test_the_background_watch_does_not_complete_on_a_silent_printer(
        self,
    ) -> None:
        """A reading that expired is not evidence the print completed."""
        import time

        from kiln.plugins.monitoring_tools import _PrintWatcher

        watcher = _PrintWatcher(
            "w4",
            _adapter(_state(PrinterStatus.IDLE, stale=True)),
            "test-printer",
            snapshot_interval=9999,
            poll_interval=1,
            timeout=1,
            stall_timeout=0,
        )
        watcher._start_time = time.time() - 40
        watcher._run()

        assert (watcher._result or {}).get("outcome") != "completed"

    def test_the_pause_keep_alive_is_not_dropped_by_a_fault(self) -> None:
        """A fault arriving during a pause must not read as "the pause ended".

        Driven through ``_reassert``, the one place the class decides to
        keep going, so the decision is exercised rather than described.
        """
        import threading

        from kiln.server import _PauseKeepAlive

        keeper = _PauseKeepAlive()
        stop = threading.Event()
        adapter = _adapter(_state(PrinterStatus.PAUSED, fault=True))
        # A real hold always has something to heat: one with nothing left
        # ends on that ground alone, which would pass this for the wrong reason.
        keeper._entries = {
            "k": {"adapter": adapter, "targets": {"bed": 60.0}, "stop_event": stop}
        }

        assert keeper._reassert("k", stop) is True

    def test_the_pause_keep_alive_still_stops_when_the_pause_ends(self) -> None:
        import threading

        from kiln.server import _PauseKeepAlive

        keeper = _PauseKeepAlive()
        stop = threading.Event()
        adapter = _adapter(_state(PrinterStatus.PRINTING))
        keeper._entries = {
            "k": {"adapter": adapter, "targets": {}, "stop_event": stop}
        }

        assert keeper._reassert("k", stop) is False

    def test_the_watch_block_reports_a_print_through_the_status_door(self) -> None:
        """Driven through ``printer_status``, so the call site is exercised."""
        from unittest.mock import patch

        from kiln import server

        adapter = _adapter(_state(PrinterStatus.PRINTING, fault=True))
        with patch("kiln.server._get_adapter", return_value=adapter):
            out = server.printer_status(detail="lite")

        assert out["printer"]["state"] == "error"
        assert out["kiln_watch"]["printing"] is True


class TestNoMidPrintGuardReadsTheBareHeadline:
    """A guard that refuses an action WHILE A PRINT IS RUNNING reads the
    run state, never the bare headline, on every adapter.
    """

    @pytest.mark.parametrize(
        "module,cls_name",
        [
            ("kiln.printers.octoprint", "OctoPrintAdapter"),
            ("kiln.printers.moonraker", "MoonrakerAdapter"),
        ],
    )
    def test_the_firmware_update_guard_reads_through_the_headline(
        self, module: str, cls_name: str
    ) -> None:
        """A firmware update mid-print restarts the host; on Moonraker that
        restarts Klipper, which is a hard halt on a live job."""
        import importlib

        from kiln.printers.base import PrinterError

        cls = getattr(importlib.import_module(module), cls_name)
        adapter = mock.MagicMock()
        adapter.get_state.return_value = _state(
            PrinterStatus.PRINTING, fault=True
        )

        with pytest.raises(PrinterError, match="(?i)while printing"):
            cls.update_firmware(adapter)
