"""A print that was STOPPED is not a print that succeeded.

A stopped print is recorded as cancelled, not as a success.
``register_cancel_intent`` marks the next ending after a cancel request as a
cancel, and every path that stops a print calls it:

* ``cancel_print``;
* ``kiln cancel`` — the CLI;
* the health monitor's auto-cancel;
* ``watch_print``'s cancel-at-percent;
* the print watchdog's emergency stop;
* the emergency coordinator's.

The helper keys off the adapter, so the writer and the reader agree on the
printer's name, and the intent is stored durably, so a process other than
the one that sent the stop still sees it.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

# Imported at module scope so the tool plugins load before the fixture below
# points KILN_DB_PATH at a throwaway database.
import kiln.server  # noqa: F401  (registers the tool plugins)
from kiln import auto_record_hook as hook
from kiln.printers import progress_motion as pm
from kiln.printers.base import PrinterState, PrinterStatus, PrintResult
from kiln.registry import PrinterRegistry


@pytest.fixture(autouse=True)
def _reset_lifecycle_state(tmp_path, monkeypatch):
    """Fresh in-memory state AND a throwaway database for the durable half.

    The database matters here in a way it does not elsewhere in this suite:
    a durable intent that leaked from the previous test would make these
    pass for the wrong reason.  ``persistence._db`` is a module singleton
    built on first use, so the env var alone would be ignored by every test
    after the first — it has to be torn down on both sides.
    """
    import kiln.persistence as persistence

    monkeypatch.setenv("KILN_DB_PATH", str(tmp_path / "kiln.db"))
    monkeypatch.setattr(persistence, "_db", None)
    hook._HOOK_STATE = hook._HookState()
    pm.reset_progress_observations()
    yield
    hook._HOOK_STATE = hook._HookState()
    pm.reset_progress_observations()
    persistence._db = None


@pytest.fixture(autouse=True)
def _no_db_writes(monkeypatch):
    calls: list[dict] = []

    import kiln.plugins.learning_tools as lt

    monkeypatch.setattr(
        lt, "record_print_outcome",
        lambda **kw: calls.append(kw) or {"success": True},
    )
    return calls


def _bambu(monkeypatch, *, registered_as: str | None = "garage"):
    from kiln.printers.bambu import BambuAdapter

    monkeypatch.setattr(BambuAdapter, "_ensure_mqtt", lambda self: None)
    adapter = BambuAdapter(
        host="192.0.2.20", access_code="00000000", serial="00M09A000000000",
    )
    if registered_as:
        PrinterRegistry().register(registered_as, adapter)
    return adapter


def _push(adapter, gcode_state: str, *, job: str = "bracket") -> None:
    payload = {
        "print": {
            "command": "push_status",
            "gcode_state": gcode_state,
            "subtask_name": job,
            "gcode_file": f"/sdcard/{job}.3mf",
            "print_error": 0,
        }
    }
    adapter._on_message(
        None, None, SimpleNamespace(payload=json.dumps(payload).encode())
    )


def _outcomes(calls) -> list[str]:
    return [c["outcome"] for c in calls]


def _word_on_row(job: str) -> str | None:
    """The ending this computer's row holds for *job*, written straight to
    the store when the printer named no ending."""
    from kiln.persistence import get_db

    row = get_db().get_print_outcome(job)
    return row["outcome"] if row else None


# ---------------------------------------------------------------------------
# Every door
# ---------------------------------------------------------------------------


def test_a_stop_from_any_door_is_recorded_as_a_cancel(_no_db_writes, monkeypatch):
    """The helper is what every stop path calls; this is that contract.

    Driven at the helper rather than through five tools, because what each
    door owes is exactly this one call — the tools are pinned separately
    below by reading their source.
    """
    adapter = _bambu(monkeypatch)

    _push(adapter, "RUNNING")
    hook.note_cancel_requested(adapter)
    _push(adapter, "IDLE")

    assert _outcomes(_no_db_writes) == ["cancelled"]


@pytest.mark.parametrize(
    ("module", "symbol"),
    [
        # cancel_print delegates its whole body to _cancel_print_on — the
        # engine kiln-pro's fleet fan-out drives too — so the call lives
        # there, and the tool's delegation is pinned separately below.
        ("kiln.server", "_cancel_print_on"),
        ("kiln.cli.main", "cancel"),
        ("kiln.print_health_monitor", None),
        ("kiln.plugins.monitoring_tools", None),
        ("kiln.print_watchdog", None),
        ("kiln.emergency", None),
    ],
)
def test_every_stop_path_notes_the_cancel(module, symbol):
    """Pinned by source: every stop path carries the call."""
    import importlib
    import inspect

    mod = importlib.import_module(module)
    if symbol is None:
        source = inspect.getsource(mod)
    else:
        fn = getattr(mod, symbol)
        source = inspect.getsource(getattr(fn, "fn", getattr(fn, "callback", fn)))

    # The CALL, with its bracket — not the bare name, which the import line also carries.
    # A cancel sent through ``shown.cancel`` is noted there (pinned below).
    assert "note_cancel_requested(" in source or "shown.cancel_print(" in source, (
        f"{module}{'.' + symbol if symbol else ''} ends a print without "
        "noting the cancel — its stops will record as successes"
    )


def test_the_cancel_every_door_sends_notes_it_before_the_command(monkeypatch):
    """``shown.cancel`` is what most doors call; the note is its first act."""
    from unittest.mock import MagicMock

    from kiln.printers import shown

    order: list[str] = []
    monkeypatch.setattr(hook, "note_cancel_requested", lambda adapter: order.append("noted"))
    adapter = MagicMock()
    adapter.cancel_print.side_effect = lambda: order.append("sent") or PrintResult(success=False, message="no")
    shown.cancel_print(adapter)
    assert order == ["noted", "sent"]


def test_the_cancel_tool_still_routes_through_the_engine():
    """The delegation the row above depends on.

    Pinned because the source scan can only follow it one way: if
    cancel_print ever stopped calling the engine and grew its own body
    again, the scan would keep passing against an engine nobody calls.
    """
    import inspect

    from kiln import server as ksrv

    body = inspect.getsource(getattr(ksrv.cancel_print, "fn", ksrv.cancel_print))
    assert "_cancel_print_on(" in body


def test_the_auto_cancel_that_saw_a_failure_is_not_filed_as_a_win(
    _no_db_writes, monkeypatch
):
    """The worst case, and the reason this is not merely tidiness.

    The health monitor cancels because it JUDGED the print to be failing.
    Recorded as a success, that print becomes training data arguing the
    settings which produced it were good.
    """
    adapter = _bambu(monkeypatch)

    _push(adapter, "RUNNING")
    # What print_health_monitor._auto_cancel does, in order.
    hook.note_cancel_requested(adapter)
    _push(adapter, "IDLE")

    assert _outcomes(_no_db_writes) == ["cancelled"]


# ---------------------------------------------------------------------------
# The durable half — the CLI's ending is watched by another process
# ---------------------------------------------------------------------------


def test_an_intent_survives_the_process_that_asked_for_it(_no_db_writes, monkeypatch):
    """``kiln cancel`` sends the stop and exits before the printer stops.

    Simulated exactly: the intent is registered, then every scrap of
    in-memory state is thrown away — a new process — and only then does the
    ending arrive.  Nothing in memory can survive that, so if this passes,
    the durable record is what carried it.
    """
    adapter = _bambu(monkeypatch)
    _push(adapter, "RUNNING")

    hook.note_cancel_requested(adapter)     # the CLI process
    hook._HOOK_STATE = hook._HookState()    # ...which then exits

    _push(adapter, "IDLE")                  # the server process sees the end

    assert _outcomes(_no_db_writes) == ["cancelled"]


def test_the_durable_intent_is_single_use(_no_db_writes, monkeypatch):
    """Consumed once, or it would label the NEXT print a cancel too."""
    adapter = _bambu(monkeypatch)
    _push(adapter, "RUNNING")
    hook.note_cancel_requested(adapter)
    hook._HOOK_STATE = hook._HookState()
    _push(adapter, "IDLE")

    # A second print on the same machine, ending with no stop asked for.
    hook._HOOK_STATE = hook._HookState()
    _push(adapter, "RUNNING", job="spool-holder")
    _push(adapter, "IDLE", job="spool-holder")

    assert _outcomes(_no_db_writes) == ["cancelled"]
    assert _word_on_row("spool-holder") == "unknown"


def test_a_new_print_clears_a_stale_intent(monkeypatch):
    """The intent lives until the next print starts on that machine."""
    adapter = _bambu(monkeypatch)
    hook.note_cancel_requested(adapter)

    from kiln.printers.base import outcome_printer_name

    name = outcome_printer_name(adapter)
    hook.clear_cancel_intent(name)

    assert hook._HOOK_STATE.consume_cancel_intent(name) is False


def test_start_print_clears_the_intent(monkeypatch):
    """And the clear is wired into the one path every print start passes."""
    import inspect

    from kiln.printers.base import PrinterAdapter

    source = inspect.getsource(PrinterAdapter.start_print)
    assert "clear_cancel_intent" in source


def test_a_stop_on_an_idle_printer_cannot_label_the_next_print(
    _no_db_writes, monkeypatch
):
    """``emergency_stop`` with no printer named sweeps EVERY machine.

    Idle ones included — and an idle printer has no print to cancel, so the
    intent left on it belongs to nothing.  ``start_print`` cannot clear it
    either, because the next print may be started from the printer's own
    touchscreen, which never passes through Kiln at all.  Watching the
    machine ENTER an active state is what retires it, and that is observed
    whoever started the print.
    """
    adapter = _bambu(monkeypatch)

    _push(adapter, "IDLE")                       # nothing running
    hook.note_cancel_requested(adapter)          # the sweep hits it anyway
    _push(adapter, "RUNNING", job="next-job")    # a touchscreen print begins
    _push(adapter, "IDLE", job="next-job")       # and ends, ambiguously

    assert _outcomes(_no_db_writes) == [], "the stale intent labelled nothing a cancel"
    assert _word_on_row("next-job") == "unknown"


def test_resuming_a_paused_print_does_not_retire_the_intent(monkeypatch):
    """The clear fires on entering an active state, and pause IS one.

    So a resume is not mistaken for a new print — otherwise cancelling a
    paused print would lose its label the moment the printer moved again.
    """
    adapter = _bambu(monkeypatch)
    _push(adapter, "RUNNING")
    _push(adapter, "PAUSE")
    hook.note_cancel_requested(adapter)
    _push(adapter, "RUNNING")

    from kiln.printers.base import outcome_printer_name

    assert hook._HOOK_STATE.consume_cancel_intent(
        outcome_printer_name(adapter)
    ) is True


def test_a_slow_stop_still_counts(_no_db_writes, monkeypatch):
    """A printer that takes a full minute to finish its stop sequence still has
    its cancel recorded as a cancel.
    """
    adapter = _bambu(monkeypatch)
    _push(adapter, "RUNNING")
    hook.note_cancel_requested(adapter)

    # Age the durable stamp well past the in-memory TTL, and drop memory so
    # only the durable record can answer.
    from kiln.persistence import get_db
    from kiln.printers.base import outcome_printer_name

    key = hook._CANCEL_INTENT_KEY.format(outcome_printer_name(adapter))
    get_db().set_setting(key, repr(time.time() - 60.0))
    hook._HOOK_STATE = hook._HookState()

    _push(adapter, "IDLE")

    assert _outcomes(_no_db_writes) == ["cancelled"]


def test_an_ancient_intent_is_refused(_no_db_writes, monkeypatch):
    """The backstop: nothing was watching, and no next print ever came."""
    adapter = _bambu(monkeypatch)
    _push(adapter, "RUNNING")
    hook.note_cancel_requested(adapter)

    from kiln.persistence import get_db
    from kiln.printers.base import outcome_printer_name

    key = hook._CANCEL_INTENT_KEY.format(outcome_printer_name(adapter))
    get_db().set_setting(
        key, repr(time.time() - (hook._CANCEL_INTENT_MAX_AGE_S + 60))
    )
    hook._HOOK_STATE = hook._HookState()

    _push(adapter, "IDLE")

    assert _outcomes(_no_db_writes) == [], "an intent past its age labels nothing a cancel"
    assert _word_on_row("bracket") == "unknown"


def test_a_stamp_from_the_future_is_not_an_eternal_intent(monkeypatch):
    """A wall clock can move backwards; a monotonic one cannot.

    That is the price of making this readable across processes, so a stamp
    that cannot be true is refused rather than trusted forever.
    """
    adapter = _bambu(monkeypatch)
    from kiln.persistence import get_db
    from kiln.printers.base import outcome_printer_name

    name = outcome_printer_name(adapter)
    get_db().set_setting(
        hook._CANCEL_INTENT_KEY.format(name), repr(time.time() + 3600)
    )

    assert hook._HOOK_STATE.consume_cancel_intent(name) is False


def test_a_broken_database_never_blocks_a_cancel(monkeypatch):
    """The ledger is not allowed to stand between a user and a stopped print."""
    import kiln.persistence as persistence

    def _explode(*a, **k):
        raise RuntimeError("database is on fire")

    monkeypatch.setattr(persistence, "get_db", _explode)

    adapter = _bambu(monkeypatch, registered_as=None)
    hook.note_cancel_requested(adapter)      # must not raise
    assert hook._HOOK_STATE.consume_cancel_intent("bambu") is True  # memory still works


# ---------------------------------------------------------------------------
# The ending we know most about — the one that was asked for
# ---------------------------------------------------------------------------


def test_a_cancel_that_trips_a_fault_is_still_a_cancel(_no_db_writes, monkeypatch):
    """Aborting a print can ITSELF trip a firmware fault.

    A cancel the user asked for is recorded as a cancel, never as a machine
    failure with a failure_mode taken from the fault the abort produced.
    """
    adapter = _bambu(monkeypatch)

    _push(adapter, "RUNNING")
    hook.note_cancel_requested(adapter)
    payload = {
        "print": {
            "command": "push_status",
            "gcode_state": "FAILED",
            "subtask_name": "bracket",
            "gcode_file": "/sdcard/bracket.3mf",
            "print_error": 50348044,
        }
    }
    adapter._on_message(
        None, None, SimpleNamespace(payload=json.dumps(payload).encode())
    )

    assert _outcomes(_no_db_writes) == ["cancelled"]
    # And no fabricated failure mode rides along with it.
    assert _no_db_writes[-1].get("failure_mode") in (None, "")


def test_a_spontaneous_fault_still_records_failed(_no_db_writes, monkeypatch):
    """No intent, same fault — the diagnosis must survive untouched.

    The change above is only allowed to reclassify endings somebody asked
    for.  A fault with no cancel behind it keeps its code-derived
    failure_mode, or the fix would cost exactly the signal it protects.
    """
    adapter = _bambu(monkeypatch)

    _push(adapter, "RUNNING")
    payload = {
        "print": {
            "command": "push_status",
            "gcode_state": "FAILED",
            "subtask_name": "bracket",
            "gcode_file": "/sdcard/bracket.3mf",
            "print_error": 50348032,  # 0300-4000: Z axis homing failed
        }
    }
    adapter._on_message(
        None, None, SimpleNamespace(payload=json.dumps(payload).encode())
    )

    assert _outcomes(_no_db_writes) == ["failed"]
    assert _no_db_writes[-1].get("failure_mode")


def test_a_bambu_emergency_stop_files_its_ending_before_it_waits(_no_db_writes, monkeypatch):
    """The Bambu emergency stop reads back whether the job ended, so the
    ending lands while the call is still running.

    A stop that waits for the ending could otherwise see its own fault filed
    as a machine failure, so the adapter files the cancel intent as soon as
    its commands are out.
    """
    from unittest import mock

    from kiln.printers.bambu import BambuAdapter

    adapter = _bambu(monkeypatch)
    adapter._mqtt_client = mock.MagicMock()
    adapter._mqtt_client.publish.return_value = mock.MagicMock(rc=0)
    monkeypatch.setattr(BambuAdapter, "_ensure_mqtt", lambda self: self._mqtt_client)
    _push(adapter, "RUNNING")

    read_back = adapter._estop_snapshot

    def _the_ending_lands_while_kiln_waits():
        if adapter._last_status.get("gcode_state") == "RUNNING":
            payload = {
                "print": {
                    "command": "push_status",
                    "gcode_state": "FAILED",
                    "subtask_name": "bracket",
                    "gcode_file": "/sdcard/bracket.3mf",
                    "print_error": 50348044,
                }
            }
            adapter._on_message(
                None, None, SimpleNamespace(payload=json.dumps(payload).encode())
            )
        return read_back()

    monkeypatch.setattr(adapter, "_estop_snapshot", _the_ending_lands_while_kiln_waits)

    result = adapter.emergency_stop()  # no caller notes anything afterwards

    assert result.success is True
    assert _outcomes(_no_db_writes) == ["cancelled"]
    assert _no_db_writes[-1].get("failure_mode") in (None, "")


# ---------------------------------------------------------------------------
# Pending rows: opened under the name their resolvers will look up
# ---------------------------------------------------------------------------


def test_pending_rows_open_under_the_registered_name():
    """Pending rows are opened under the registered name every resolver looks up.

    Both reconcile doors and save_print_outcome's pending-row adoption key on
    outcome_printer_name.  Pinned by source.
    """
    import inspect

    from kiln.printers.base import PrinterAdapter

    source = inspect.getsource(PrinterAdapter.start_print)
    assert "open_pending_outcome(\n                    outcome_printer_name(self)" in source, (
        "start_print opens pending rows under a name the resolvers will "
        "never look up"
    )


def test_reconcile_sweeps_rows_stranded_under_the_family_name(
    _no_db_writes, monkeypatch
):
    """Rows keyed by the backend family name are swept too.

    On the first status after connect, the sweep settles them: a row today's
    testimony cannot reach resolves to unknown, never success.
    """
    from kiln.persistence import get_db

    db = get_db()
    db.open_pending_outcome(
        job_id="start:bambu:1691000000000",
        printer_name="bambu",              # the backend family name
        file_name="old-part.gcode",
    )

    adapter = _bambu(monkeypatch)           # registered as "garage"
    _push(adapter, "IDLE", job="bracket")   # first status after connect
    # The reconcile runs off the network thread; wait for it.
    for t in threading.enumerate():
        if t.name == "kiln-outcome-reconcile":
            t.join(5.0)

    assert db.list_print_outcomes(printer_name="bambu", outcome="pending") == []
    # Settled to unknown — testimony from today cannot reach a days-old job —
    # and never laundered into a success.  include_all, because the default
    # listing hides unresolved rows.
    rows = db.list_print_outcomes(printer_name="bambu", limit=5, include_all=True)
    assert [r.get("outcome") for r in rows] == ["unknown"]


def test_the_polled_door_sweeps_the_family_name_too(_no_db_writes, monkeypatch):
    """The polled door's gate also asks under the family name, so such rows trigger the sweep."""
    from kiln.persistence import get_db
    from kiln.printers.base import (
        JobProgress,
        PrinterAdapter,
        PrinterCapabilities,
        PrinterState,
        PrintResult,
        UploadResult,
    )

    class _Idle(PrinterAdapter):
        # Filament handling is part of the adapter contract; these stubs
        # never move filament, so the hooks refuse.
        def _load_filament_impl(self, plan):
            raise NotImplementedError
        def _unload_filament_impl(self, plan):
            raise NotImplementedError
        def _purge_filament_impl(self, plan):
            raise NotImplementedError

        @property
        def name(self) -> str:
            return "moonraker"

        @property
        def capabilities(self) -> PrinterCapabilities:
            return PrinterCapabilities()

        def get_state(self) -> PrinterState:
            return PrinterState(connected=True, state=PrinterStatus.IDLE)

        def get_job(self) -> JobProgress:
            return JobProgress(file_name=None)

        def _start_print_impl(self, file_name, **kw):
            return PrintResult(success=True, message="ok")

        def list_files(self):
            return []

        def upload_file(self, file_path):
            return UploadResult(success=True, message="ok")

        def delete_file(self, file_name):
            return True

        def cancel_print(self):
            return PrintResult(success=True, message="ok")

        def pause_print(self):
            return PrintResult(success=True, message="ok")

        def _resume_print_impl(self):
            return PrintResult(success=True, message="ok")

        def emergency_stop(self):
            return PrintResult(success=True, message="ok")

        def send_gcode(self, command):
            return "ok"

        def set_tool_temp(self, celsius, tool=0):
            return True

        def set_bed_temp(self, celsius):
            return True

    db = get_db()
    db.open_pending_outcome(
        job_id="start:moonraker:1691000000001",
        printer_name="moonraker",
        file_name="old-benchy.gcode",
    )

    adapter = _Idle()
    PrinterRegistry().register("shop", adapter)
    adapter.get_state()                      # first poll after connect

    assert db.list_print_outcomes(printer_name="moonraker", outcome="pending") == []


# ---------------------------------------------------------------------------
# The levelling window — where a cancel can brick the printer
# ---------------------------------------------------------------------------
#
# A cancel during levelling can leave a latched homing fault; Kiln warns
# about this window and does not act on it.


def _job(layer, completion):
    from kiln.printers.base import JobProgress

    return JobProgress(
        file_name="bracket.3mf", current_layer=layer, completion=completion,
    )


def test_the_window_is_read_from_the_job_not_the_state():
    """The state word alone cannot tell levelling from printing; Kiln reads the
    levelling window from the printer's reported layer and progress.
    """
    from kiln.printers.base import in_calibration_window

    assert in_calibration_window(None, _job(0, 0.0)) is True
    assert in_calibration_window(None, _job(0, 1.0)) is False
    assert in_calibration_window(None, _job(3, 42.0)) is False
    # Unknown counts as inside: what this gates is a sentence, so an
    # unnecessary one costs nothing.
    assert in_calibration_window(None, None) is True


def test_nothing_is_sent_to_the_printer_for_the_window():
    """Kiln knows this window is hazardous and does NOT act on it.

    Kiln does not pause before cancelling in this window; the test pins that
    no extra command is sent mid-homing.
    """
    import inspect

    from kiln.printers.base import PrinterAdapter

    source = inspect.getsource(PrinterAdapter.__init_subclass__)
    assert "cancel_print" not in source or "_kiln_calibration_guarded" not in source, (
        "cancel_print is wrapped again — the pause was measured to do nothing"
    )


def test_cancelling_in_the_window_says_what_to_expect(monkeypatch):
    """After a cancel in the levelling window, the user is told to wait before power-cycling."""
    from unittest.mock import MagicMock

    from kiln import server
    from kiln.printers.base import PrinterCapabilities

    adapter = MagicMock()
    adapter.name = "bambu"
    adapter.capabilities = PrinterCapabilities(
        cancel_during_calibration_faults=True,
    )
    adapter.get_state.return_value = PrinterState(
        connected=True, state=PrinterStatus.PRINTING,
    )
    adapter.get_job.return_value = _job(0, 0.0)

    def _takes_the_cancel():
        adapter.get_state.return_value = PrinterState(connected=True, state=PrinterStatus.IDLE)
        return PrintResult(success=True, message="Print cancelled.")

    adapter.cancel_print.side_effect = _takes_the_cancel

    def _fixed():
        return adapter

    lim = server._tool_limiter
    for d in (lim._call_history, lim._last_call, lim._block_history, lim._cooldown_until):
        d.clear()
    monkeypatch.setattr(server, "_get_adapter", _fixed)

    fn = server.cancel_print
    out = getattr(fn, "fn", getattr(fn, "callback", fn))()

    assert "minute" in out["note"].lower()
    assert "power-cycl" in out["note"].lower()
    # And the cancel itself is untouched — no extra command to the printer.
    assert not adapter.pause_print.called


def test_a_normal_cancel_says_nothing_extra(monkeypatch):
    """Past the routine there is nothing to warn about, so it stays quiet."""
    from unittest.mock import MagicMock

    from kiln import server
    from kiln.printers.base import PrinterCapabilities

    adapter = MagicMock()
    adapter.name = "bambu"
    adapter.capabilities = PrinterCapabilities(
        cancel_during_calibration_faults=True,
    )
    adapter.get_state.return_value = PrinterState(
        connected=True, state=PrinterStatus.PRINTING,
    )
    adapter.get_job.return_value = _job(3, 42.0)
    adapter.cancel_print.return_value = PrintResult(
        success=True, message="Print cancelled.",
    )

    def _fixed():
        return adapter

    lim = server._tool_limiter
    for d in (lim._call_history, lim._last_call, lim._block_history, lim._cooldown_until):
        d.clear()
    monkeypatch.setattr(server, "_get_adapter", _fixed)

    fn = server.cancel_print
    out = getattr(fn, "fn", getattr(fn, "callback", fn))()

    assert "note" not in out


