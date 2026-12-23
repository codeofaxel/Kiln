"""A person following a print is shown Kiln's whole report every 10 minutes or
every 10% of the print, whichever comes first, and the wait hands it over.
"""

from __future__ import annotations

from typing import Any
from unittest import mock

import pytest

from kiln import report_clock, watch_plan
from kiln.printers.base import JobProgress, PrinterCapabilities, PrinterState, PrinterStatus

REPORT = "Print Status — 12% complete\n- Layer: 5 / 40\nCamera: /tmp/kiln_monitor_abc123def456.jpg\nComments: none."
#: Past the first plastic by enough for the basic look at the first layer, and past the start by enough for any look.
AFTER_THE_START_S = 120


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(report_clock, "_now", c)
    return c


class _Printer:
    """A machine with its own serial, so two of them are two prints."""

    def __init__(self, serial: str = "S1") -> None:
        self.serial = serial
        self.name = serial


def _state(run: PrinterStatus = PrinterStatus.PRINTING, **kw: Any) -> PrinterState:
    return PrinterState(connected=True, state=run, **kw)


def _job(percent: float | None, **kw: Any) -> JobProgress:
    return JobProgress(completion=percent, file_name="part.3mf", **kw)


def _started(printer: Any, **plan: Any) -> None:
    report_clock.begin(printer, watch_plan.build_watch_plan(**plan) | {"checkpoints": plan.get("checkpoints_", [])})


def _owed(printer: Any, percent: float | None, run: PrinterStatus = PrinterStatus.PRINTING, **kw: Any) -> report_clock.Look:
    return report_clock.look(printer, _state(run), _job(percent), **kw)


def _show(printer: Any, percent: float | None, run: PrinterStatus = PrinterStatus.PRINTING) -> None:
    """The wait hands the agent the report for this reading."""
    report_clock.handed(printer, _state(run), _job(percent), REPORT)


class TestTheRule:
    def test_a_tenth_of_the_print_owes_a_report(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        clock.now += 30
        assert not _owed(p, 4).because
        clock.now += 30
        assert "10%" in _owed(p, 10).because

    def test_a_short_print_is_told_at_every_tenth_with_no_gap_kept_between(self, clock: _Clock) -> None:
        """A ten-minute print: a report about every minute."""
        p = _Printer()
        _started(p)
        told = 0
        for percent in range(1, 100):
            clock.now += 6
            if _owed(p, percent).because:
                told += 1
                _show(p, percent)
        assert told == 9

    def test_ten_minutes_owes_one_however_little_printed(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        _owed(p, 1)
        _show(p, 1)
        clock.now += watch_plan.REPORT_EVERY_S - 1
        assert not _owed(p, 3).because
        clock.now += 1
        assert "10 minutes" in _owed(p, 3).because

    def test_a_report_handed_over_starts_both_counts_again(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        clock.now += 60
        assert _owed(p, 12).because
        _show(p, 12)
        assert not _owed(p, 12).because
        clock.now += 20
        assert not _owed(p, 21).because
        assert _owed(p, 22).because

    def test_a_pause_owes_one_at_once_and_only_once(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        _owed(p, 2)
        look = _owed(p, 2, PrinterStatus.PAUSED)
        assert look.because == "the print paused" and look.was_running
        assert not _owed(p, 2, PrinterStatus.PAUSED).because

    def test_a_fault_the_printer_was_not_naming_owes_one(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        report_clock.look(p, _state(), _job(2))
        faulted = _state(faults=[{"code": "0310-801E"}])
        assert "something new" in report_clock.look(p, faulted, _job(2)).because
        report_clock.handed(p, faulted, _job(2), REPORT)
        assert not report_clock.look(p, faulted, _job(2)).because

    def test_a_fault_already_there_when_the_print_was_found_is_not_news(self, clock: _Clock) -> None:
        p = _Printer()
        standing = _state(faults=[{"code": "0500-0100-0003-0007"}])
        assert not report_clock.look(p, standing, _job(30)).because

    def test_a_checkpoint_of_the_plan_owes_one_and_is_named(self, clock: _Clock) -> None:
        """The basic look counts from the first plastic, not from the start."""
        p = _Printer()
        report_clock.begin(p, watch_plan.build_watch_plan())
        clock.now += AFTER_THE_START_S
        assert not _owed(p, 1).because
        clock.now += AFTER_THE_START_S
        look = _owed(p, 1)
        assert look.because and [c["look"] for c in look.checkpoints] == ["first layer"]
        _show(p, 1)
        assert not _owed(p, 1).because

    def test_a_checkpoint_just_after_a_report_rides_the_next_report(self, clock: _Clock) -> None:
        """A plan that lists many looks must not double the reports."""
        p = _Printer()
        report_clock.begin(p, watch_plan.build_watch_plan())
        clock.now += watch_plan.FIRST_LAYER_AT_S - 30
        assert _owed(p, 12).because
        _show(p, 12)
        clock.now += 30
        assert not _owed(p, 13).because
        clock.now += 60
        look = _owed(p, 22)
        assert "of the print is done" in look.because and [c["look"] for c in look.checkpoints] == ["first layer"]

    def test_a_print_found_already_running_owes_by_the_clock_not_by_what_it_had_printed(self, clock: _Clock) -> None:
        p = _Printer()
        assert not report_clock.look(p, _state(), _job(60)).because
        late = _Printer("S2")
        assert "10 minutes" in report_clock.look(late, _state(), _job(60, print_time_seconds=3000)).because

    def test_two_printers_are_two_prints(self, clock: _Clock) -> None:
        a, b = _Printer("A"), _Printer("B")
        _started(a)
        _started(b)
        clock.now += 60
        assert _owed(a, 15).because and not _owed(b, 3).because
        _show(a, 15)
        assert not _owed(a, 15).because and _owed(b, 11).because

    def test_another_print_on_the_machine_starts_again(self, clock: _Clock) -> None:
        p = _Printer()
        _owed(p, 80)
        clock.now += 30
        _show(p, 80)
        clock.now += 700
        _owed(p, None, PrinterStatus.IDLE)
        assert not _owed(p, 0).because
        clock.now += 60
        assert _owed(p, 10).because

    def test_a_reading_too_old_to_vouch_for_moves_nothing(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        _owed(p, 5)
        clock.now += 30
        stale = report_clock.look(p, _state(PrinterStatus.STALE), _job(95))
        assert not stale.because and stale.on
        assert not _owed(p, 6).because

    def test_no_print_owes_nothing(self, clock: _Clock) -> None:
        look = _owed(_Printer(), None, PrinterStatus.IDLE)
        assert not look.because and not look.on


class TestThePersonsOwnPace:
    def test_their_pace_replaces_the_ten_minutes_and_the_tenth(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        clock.now += 700
        assert not _owed(p, 40, every_s=1800).because
        clock.now += 1100
        assert "30 minutes" in _owed(p, 41).because

    def test_at_their_pace_a_checkpoint_rides_their_next_report(self, clock: _Clock) -> None:
        p = _Printer()
        report_clock.begin(p, watch_plan.build_watch_plan())
        _owed(p, 1, every_s=1800)
        clock.now += watch_plan.EARLY_LAYERS_AT_S + 60
        assert not _owed(p, 30).because
        clock.now += 1200
        look = _owed(p, 60)
        assert "30 minutes" in look.because and len(look.checkpoints) == 2

    def test_it_holds_for_the_rest_of_the_print(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        _owed(p, 1, every_s=0)
        clock.now += 5000
        assert not _owed(p, 90).because

    def test_the_end_only_still_says_a_pause(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        _owed(p, 1, every_s=0)
        assert _owed(p, 1, PrinterStatus.PAUSED).because == "the print paused"


class TestALateReportIsNamed:
    def test_a_print_nobody_is_waiting_on_is_named_once_an_interval(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        _owed(p, 1)
        assert report_clock.overdue() == []
        clock.now += watch_plan.REPORT_EVERY_S + 61
        assert report_clock.overdue() == [None]
        assert report_clock.overdue() == []

    def test_it_is_named_three_times_at_most_then_left(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        _owed(p, 1)
        named = 0
        for _ in range(8):
            clock.now += watch_plan.REPORT_EVERY_S + 61
            named += len(report_clock.overdue())
        assert named == 3

    def test_a_look_at_the_printers_status_enrolls_nobody(self, clock: _Clock) -> None:
        """Only a print started here or waited on is named late."""
        p = _Printer()
        report_clock.fetched(p, _state(), _job(20), REPORT)
        clock.now += 5000
        assert report_clock.overdue() == []

    def test_a_person_who_asked_for_the_end_only_is_not_reminded(self, clock: _Clock) -> None:
        p = _Printer()
        _started(p)
        _owed(p, 1, every_s=0)
        clock.now += 5000
        assert report_clock.overdue() == []

    def test_the_line_never_rides_a_result_on_the_shared_server(self, clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> None:
        from mcp.types import CallToolResult, TextContent

        from kiln import watch_state
        from kiln.mcp_compat import result_structured_content

        p = _Printer()
        _started(p)
        _owed(p, 1)
        clock.now += watch_plan.REPORT_EVERY_S + 61
        monkeypatch.setattr("kiln.runtime_env.is_hosted_multitenant", lambda: True)
        result = CallToolResult(content=[TextContent(type="text", text="{}")], structuredContent={"ok": True})
        watch_state._attach_late_report(result, None, "list_materials")
        assert watch_state.RESULT_LATE_REPORT_KEY not in result_structured_content(result)

    def test_the_line_rides_another_tools_result(self, clock: _Clock) -> None:
        from mcp.types import CallToolResult, TextContent

        from kiln import watch_state

        p = _Printer()
        _started(p)
        _owed(p, 1)
        clock.now += watch_plan.REPORT_EVERY_S + 61
        from kiln.mcp_compat import result_structured_content

        panel = CallToolResult(content=[TextContent(type="text", text="{}")], structuredContent={"ok": True})
        watch_state._attach_late_report(panel, None, "kiln_monitor_status")
        assert watch_state.RESULT_LATE_REPORT_KEY not in result_structured_content(panel)
        result = CallToolResult(content=[TextContent(type="text", text="{}")], structuredContent={"ok": True})
        watch_state._attach_late_report(result, None, "list_materials")
        said = result_structured_content(result)[watch_state.RESULT_LATE_REPORT_KEY]
        assert "monitor_print()" in said and "await_print_completion()" in said and "stop watching" in said
        assert result.content[-1].text == said


# ---------------------------------------------------------------------------
# The wait hands the report over
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_rate_limiting(monkeypatch: pytest.MonkeyPatch) -> None:
    from kiln.server import _tool_limiter

    monkeypatch.setattr(_tool_limiter, "check", lambda *a, **kw: None)


def _adapter(*readings: tuple[PrinterState, JobProgress], serial: str = "W1") -> mock.MagicMock:
    """A printer that reports *readings* in order, then repeats the last."""
    a = mock.MagicMock()
    a.name = "bench"
    a.serial = serial
    a.capabilities = PrinterCapabilities(can_snapshot=False)
    left = list(readings)
    seen: list[tuple[PrinterState, JobProgress]] = [left[0]]

    def _state_now() -> PrinterState:
        seen[0] = left.pop(0) if len(left) > 1 else left[0]
        return seen[0][0]

    a.get_state.side_effect = _state_now
    a.get_job.side_effect = lambda: seen[0][1]
    return a


def _wait(adapter: Any, written: Any = REPORT, **kw: Any) -> tuple[dict[str, Any], mock.MagicMock]:
    from kiln import server

    with (
        mock.patch("kiln.server._get_adapter", return_value=adapter),
        mock.patch("kiln.hardware_stops.observe", return_value=None),
        mock.patch("kiln.server.monitor_print", return_value=written) as monitor,
    ):
        out = server.await_print_completion(**{"timeout": 3, "poll_interval": 1, **kw})
    return out, monitor


class TestTheWaitComesBackWithTheReport:
    def test_a_tenth_printed_ends_the_wait_with_the_whole_report(self, clock: _Clock) -> None:
        a = _adapter((_state(), _job(3)), (_state(), _job(14)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        out, monitor = _wait(a)
        assert out["outcome"] == "report_due" and "of the print is done" in out["because"]
        assert out["report"].startswith("Print Status — 12% complete") and "Comments: none." in out["report"]
        assert "/tmp/kiln_monitor" not in out["report"]
        assert out["live_monitor"]["snapshot_file"] == "/tmp/kiln_monitor_abc123def456.jpg"
        assert "whole `report`" in out["next"] and "await_print_completion(timeout=" in out["next"]
        monitor.assert_called_once()

    def test_the_report_it_handed_over_starts_the_next_interval_and_is_not_called_shown(self, clock: _Clock) -> None:
        """Not "a report handed over counts as shown": nothing tells Kiln what the agent did with it, so it is
        not asked for again and is kept as not known to have been on a screen."""
        a = _adapter((_state(), _job(14)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        first, _ = _wait(a)
        again, monitor = _wait(a)
        assert first["outcome"] == "report_due" and again["outcome"] == "timeout"
        monitor.assert_not_called()
        assert "Say nothing" in again["next"] and "await_print_completion(timeout=" in again["next"]
        assert [(r["text"], r["on_screen"]) for r in report_clock.reports_for_screen(a)] == [(REPORT, False)]

    def test_a_wait_with_no_print_on_says_nothing_about_calling_again(self, clock: _Clock) -> None:
        out, _ = _wait(_adapter((_state(PrinterStatus.BUSY), _job(None))))
        assert out["outcome"] == "timeout" and "next" not in out

    def test_the_persons_own_pace_goes_in_with_the_call(self, clock: _Clock) -> None:
        a = _adapter((_state(), _job(3)), (_state(), _job(40)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        out, monitor = _wait(a, report_every_minutes=0)
        assert out["outcome"] == "timeout"
        monitor.assert_not_called()

    def test_a_call_that_names_no_timeout_stays_inside_one_tool_call(self, clock: _Clock) -> None:
        """A call that names no timeout returns within one tool call."""
        import time

        from kiln import mcp_tasks, server

        a = _adapter((_state(), _job(3)))
        began, real_wait, polls = time.time(), mcp_tasks.wait, []

        def a_few_polls(seconds: float) -> bool:
            polls.append(seconds)
            assert len(polls) < 8, "the wait ran past the app's limit"
            return real_wait(seconds)

        with (
            mock.patch("kiln.server._get_adapter", return_value=a),
            mock.patch("kiln.hardware_stops.observe", return_value=None),
            mock.patch("kiln.watch_plan.UNREAD_APP_WAIT_S", 2),
            mock.patch("kiln.mcp_tasks.wait", side_effect=a_few_polls),
        ):
            out = server.await_print_completion(poll_interval=1)
        assert out["outcome"] == "timeout" and time.time() - began < 10
        assert "await_print_completion(timeout=2)" in out["next"] and "progress_log" not in out

    def test_the_wait_fits_the_app_kiln_is_running_in(self, clock: _Clock) -> None:
        """The wait's length fits the app Kiln is running in."""
        from types import SimpleNamespace as Host

        from kiln.print_start_verdict import _plan_for

        def fit(name: str, version: str = "1.0.0") -> int:
            return watch_plan.wait_for_host(Host(name=name, version=version))[0]

        assert fit("claude-code") == watch_plan.REPORT_EVERY_S
        assert fit("gemini-cli-mcp-client") == fit("opencode") == 585
        assert fit("hermes-agent") == fit("goose") == fit("qwen-cli-mcp-client-kiln") == 285
        assert fit("codex-mcp-client", "0.179.0") == 285 and fit("codex-mcp-client", "0.150.0") == 285
        assert fit("codex-mcp-client", "0.140.2") == fit("codex-mcp-client", "unknown") == 45
        assert fit("cursor-vscode") == 105 and fit("cursor") == fit("cursor-cli") == 45
        assert fit("Visual Studio Code") == fit("Code - OSS") == fit("claude-ai") == watch_plan.LOCAL_WAIT_S
        for unread in ("kimi-code", "openclaw-bundle-mcp", "Cline", "Zed", "some-new-app", "", "goosey"):
            assert fit(unread) == watch_plan.UNREAD_APP_WAIT_S == 45, unread
        assert watch_plan.wait_for_host(None).seconds == 45
        assert all(seconds <= watch_plan.REPORT_EVERY_S for _row, seconds in watch_plan.HOST_WAIT_S)

        note = lambda name, version="1.0.0": watch_plan.wait_for_host(Host(name=name, version=version))[1]  # noqa: E731
        assert "tool_timeout_sec" in note("codex-mcp-client", "0.140.0") and note("codex-mcp-client", "0.179.0") == ""
        assert "tool_timeout_ms" in note("kimi-code") and "requestTimeoutMs" in note("openclaw-bundle-mcp")
        assert "context_server_timeout" in note("Zed") and "timeout setting" in note("Cline")
        assert note("claude-ai") == note("hermes-agent") == ""
        # A limit the person raised is passed on to the wait.
        for told in (note("kimi-code"), note("some-new-app"), note("codex-mcp-client", "0.140.0")):
            assert "less 15, as timeout from then on, up to 600" in told
        assert "moves this call to the background, do not call it again" in note("claude-code")

        a = _adapter((_state(), _job(3)))
        with mock.patch("kiln.agent_host.connected_host", return_value=Host(name="claude-code", version="2.1.0")):
            plan = _plan_for(a, "part.3mf", None)
        assert plan["wait_s"] == 600 and "await_print_completion(timeout=600)" in plan["how"]
        assert "moves this call to the background" in plan["how"]
        long = watch_plan.build_watch_plan(wait_s=600, estimated_s=20 * 3600)
        assert long["cost"]["wakeups"] == long["cost"]["reports"] == 120 and "short check" not in long["say_once"]
        short = watch_plan.build_watch_plan(wait_s=45, estimated_s=3600)
        assert "about every 45 seconds" in short["say_once"] and short["cost"]["wakeups"] == 80
        assert "asking for fewer reports does not remove those short checks" in short["say_once"]
        assert 'To end them, say "stop watching"' in short["say_once"]
        named = watch_plan.build_watch_plan(wait_s=45, estimated_s=3600, wait_setting="tool_timeout_sec")["say_once"]
        assert "Raising this app's tool_timeout_sec setting for Kiln does" in named
        for longer in (long, watch_plan.build_watch_plan(wait_s=120, estimated_s=3600)):
            assert "does not cut it off" not in longer["say_once"]

    def test_a_quiet_answer_is_only_what_the_agent_needs(self, clock: _Clock) -> None:
        a = _adapter((_state(), _job(3.4999)))
        out, _ = _wait(a, timeout=1)
        assert set(out) == {"success", "outcome", "completion", "next"} and out["completion"] == 3
        assert out["next"] == "Say nothing; call await_print_completion(timeout=1) again."

    def test_a_report_is_whole_every_time(self, clock: _Clock) -> None:
        """Each report stands on its own: nothing is left out because an earlier one said it."""
        a = _adapter((_state(), _job(14)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        first, _ = _wait(a)
        clock.now += watch_plan.REPORT_EVERY_S
        second, _ = _wait(a)
        assert first["outcome"] == second["outcome"] == "report_due" and first["report"] == second["report"]

    def test_stop_watching_is_kept_for_the_print(self, clock: _Clock) -> None:
        """Kiln keeps the stop for the print; a later wait starts the watch again."""
        from kiln import server

        a = _adapter((_state(), _job(3)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        _wait(a)
        with mock.patch("kiln.server._get_adapter", return_value=a):
            out = server.await_print_completion(stop_watching=True)
        assert out["outcome"] == "stopped" and out["kept"] is True and "no more" in out["next"]
        clock.now += 5000
        assert report_clock.overdue() == []
        _wait(a)
        clock.now += 5000
        assert report_clock.overdue() == [None]


    def test_a_wait_the_app_gave_up_on_takes_no_report(self, clock: _Clock) -> None:
        """A wait a newer one replaced hands over no report, and the report stays owed."""
        a = _adapter((_state(), _job(3)), (_state(), _job(3)), (_state(), _job(14)))
        report_clock.begin(a, watch_plan.build_watch_plan())

        def newer_call_arrives(*_a: Any) -> bool:
            report_clock.enter_wait(report_clock.wait_key(a, None), 120)
            return False

        with mock.patch("kiln.mcp_tasks.wait", side_effect=newer_call_arrives):
            out, monitor = _wait(a, timeout=30)
        assert out["outcome"] == "stopped" and "newer wait" in out["message"]
        assert "another chat is following this print now" in out["next"] and "unless they ask" in out["next"]
        monitor.assert_not_called()
        assert _owed(a, 14).because

    def test_a_caller_who_is_not_let_in_takes_no_ones_place(self, clock: _Clock) -> None:
        from kiln import server

        a = _adapter((_state(), _job(3)))
        mine = report_clock.enter_wait(report_clock.wait_key(a, None), 480)
        refused = {"success": False, "error": {"code": "AUTH", "message": "no"}}
        with (
            mock.patch("kiln.server._check_auth", return_value=refused),
            mock.patch("kiln.server._get_adapter", return_value=a),
        ):
            assert server.await_print_completion(timeout=480) == refused
        assert not report_clock.superseded(mine)

    def test_a_wait_never_runs_past_one_report_where_calls_block(self, clock: _Clock) -> None:
        """A longer timeout is capped at one report's wait."""
        assert report_clock.longest_wait(45) == 45 and report_clock.longest_wait(7200) == watch_plan.REPORT_EVERY_S
        a = _adapter((_state(), _job(14)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        out, _ = _wait(a, timeout=7200)
        assert out["outcome"] == "report_due" and f"timeout={watch_plan.REPORT_EVERY_S})" in out["next"]

    def test_a_wait_that_names_the_printer_and_one_that_does_not_are_one_print(self, clock: _Clock) -> None:
        """Through the real tool: the named wait steps aside for the unnamed one on the same machine."""
        from kiln import mcp_tasks, server

        a = _adapter((_state(), _job(3)))
        real_wait, nested, asked = mcp_tasks.wait, [], []

        def a_second_chat_asks(seconds: float) -> bool:
            if not asked:
                asked.append(True)
                nested.append(server.await_print_completion(timeout=1, poll_interval=1))
            return real_wait(0)

        with (
            mock.patch("kiln.server._get_adapter", return_value=a),
            mock.patch("kiln.server._resolve_adapter", return_value=a),
            mock.patch("kiln.hardware_stops.observe", return_value=None),
            mock.patch("kiln.mcp_tasks.wait", side_effect=a_second_chat_asks),
        ):
            first = server.await_print_completion(printer_name="voron", timeout=30, poll_interval=1)
        assert first["outcome"] == "stopped" and nested[0]["outcome"] == "timeout"

    def test_stop_watching_a_job_is_kept_on_its_printer_or_refused_in_a_sentence(self, clock: _Clock) -> None:
        from types import SimpleNamespace

        from kiln import server

        a = _adapter((_state(), _job(3)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        _owed(a, 3)
        queue = mock.MagicMock()
        queue.get_job.return_value = SimpleNamespace(printer_name="voron")
        with (
            mock.patch("kiln.server._get_queue", return_value=queue),
            mock.patch("kiln.server._resolve_adapter", return_value=a),
        ):
            out = server.await_print_completion(job_id="job-1", stop_watching=True)
        assert out["outcome"] == "stopped" and out["kept"] is True
        clock.now += 5000
        assert report_clock.overdue() == []
        queue.get_job.return_value = SimpleNamespace(printer_name=None)
        with mock.patch("kiln.server._get_queue", return_value=queue):
            refused = server.await_print_completion(job_id="job-2", stop_watching=True)
        assert refused["success"] is False and "kept nothing" in refused["error"]["message"]

    def test_the_persons_pace_is_said_again_in_what_comes_next(self, clock: _Clock) -> None:
        a = _adapter((_state(), _job(3)))
        out, _ = _wait(a, report_every_minutes=30)
        assert out["outcome"] == "timeout" and "report_every_minutes=30" in out["next"]

    def test_a_checkpoint_comes_back_as_a_look(self, clock: _Clock) -> None:
        a = _adapter((_state(), _job(1)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        _owed(a, 1)
        clock.now += AFTER_THE_START_S
        out, _ = _wait(a)
        assert out["outcome"] == "report_due" and [c["look"] for c in out["look"]] == ["first layer"]

    def test_a_pause_that_began_between_two_waits_is_said_by_the_next(self, clock: _Clock) -> None:
        """A wait opened on a print already paused says so."""
        a = _adapter((_state(), _job(5)))
        _wait(a)
        paused = _adapter((_state(PrinterStatus.PAUSED), _job(5)))
        out, _ = _wait(paused)
        assert out["outcome"] == "paused" and "monitor_print()" in out["next"]

    def test_a_reading_too_old_is_said_as_that_and_its_percent_is_not_passed_on(self, clock: _Clock) -> None:
        a = _adapter((_state(), _job(5)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        _wait(a)
        clock.now += watch_plan.REPORT_EVERY_S
        stale = PrinterState(connected=True, state=PrinterStatus.STALE, state_age_seconds=700.0)
        out, _ = _wait(_adapter((stale, _job(5))))
        assert out["outcome"] == "report_due" and "has not heard from the printer" in out["unread"]
        assert "completion" not in out

    def test_a_printer_that_went_offline_is_an_unknown_ending_not_a_report(self, clock: _Clock) -> None:
        a = _adapter((_state(), _job(5)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        _wait(a)
        clock.now += watch_plan.REPORT_EVERY_S
        out, monitor = _wait(_adapter((PrinterState(connected=False, state=PrinterStatus.OFFLINE), _job(5))))
        assert out["outcome"] == "unknown"
        monitor.assert_not_called()

    def test_a_report_that_could_not_be_written_is_said_and_not_asked_for_on_every_reading(self, clock: _Clock) -> None:
        a = _adapter((_state(), _job(14)))
        report_clock.begin(a, watch_plan.build_watch_plan())
        refused = {"success": False, "error": {"message": "Kiln could not reach the printer."}}
        out, _ = _wait(a, written=refused)
        assert out["outcome"] == "report_due" and out["message"] == "Kiln could not reach the printer."
        assert "report" not in out and "monitor_print()" in out["next"]
        assert _wait(a, written=refused)[0]["outcome"] == "timeout"


class TestWhatAFetchedReportIsWorthAndWhatStartsTheClock:
    def test_a_report_the_agent_fetched_itself_only_puts_the_owed_one_off(self, clock: _Clock) -> None:
        """The real ``monitor_print``.  Not "a report the agent fetched itself counts": counted, any caller's
        read would use up the report the person following the print is owed."""
        from kiln import server

        a = _adapter((_state(), _job(14)))
        _started(a)
        assert _owed(a, 14).because
        with mock.patch("kiln.server._get_adapter", return_value=a):
            written = server.monitor_print(include_snapshot=False)
        assert isinstance(written, str) and written.startswith("Print Status")
        assert not _owed(a, 14).because
        clock.now += report_clock._RIDES_S
        assert "14% of the print is done" in _owed(a, 14).because

    def test_a_start_begins_the_clock_with_its_plans_checkpoints(self, clock: _Clock) -> None:
        import time

        from kiln.print_start_verdict import resolve_print_start
        from kiln.printers.base import PrintResult

        a = _adapter((_state(), _job(0)))
        resolve_print_start(a, PrintResult(success=True, message="started"), sent_at=time.monotonic(), file_name="p.3mf")
        _owed(a, 1)
        clock.now += AFTER_THE_START_S
        assert [c["look"] for c in _owed(a, 1).checkpoints] == ["first layer"]


class TestTheWaitFollowsThePrinterItIsGiven:
    def test_a_named_printer_is_the_one_read_and_named_in_what_comes_next(self, clock: _Clock) -> None:
        """The wait reads the printer it names, never the default one."""
        from kiln import server

        other = _adapter((_state(), _job(14)), serial="OTHER")
        default = _adapter((_state(PrinterStatus.IDLE), _job(None)), serial="DEFAULT")
        report_clock.begin(other, watch_plan.build_watch_plan())
        with (
            mock.patch("kiln.server._get_adapter", return_value=default),
            mock.patch("kiln.server._resolve_adapter", side_effect=lambda name=None: other if name == "voron" else default),
            mock.patch("kiln.hardware_stops.observe", return_value=None),
            mock.patch("kiln.server.monitor_print", return_value=REPORT) as monitor,
        ):
            out = server.await_print_completion(printer_name="voron", timeout=3, poll_interval=1)
        assert out["outcome"] == "report_due"
        assert monitor.call_args.kwargs["printer_name"] == "voron"
        assert 'await_print_completion(printer_name="voron", timeout=' in out["next"]
        default.get_state.assert_not_called()


class TestTheReportSaysWhereTheLiveMonitorIs:
    def test_an_app_with_no_panel_up_is_sent_to_open_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from kiln import local_monitor

        monkeypatch.setattr(local_monitor, "_panel_is_live", lambda name: False)
        monkeypatch.setattr(local_monitor, "_host_proven_to_render", lambda: True)
        said, block = local_monitor.carried_report(REPORT, None)
        assert block["panel"] == "closed" and "not open in this app right now" in said
        nxt = watch_plan.after_a_report("await_print_completion()", "monitor_print()", panel_open=False)
        assert nxt.startswith("Call monitor_print() now")

    def test_a_live_panel_is_said_to_be_live(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from kiln import local_monitor

        monkeypatch.setattr(local_monitor, "_panel_is_live", lambda name: True)
        said, block = local_monitor.carried_report(REPORT, "p3c")
        assert block["panel"] == "open" and "Camera: live in the panel above." in said

    def test_the_monitors_own_words_no_longer_say_not_to_call_it_again(self) -> None:
        from kiln import local_monitor

        for text in (local_monitor.MONITOR_DESCRIPTION_CLAUSE, local_monitor.LIVE_PANEL_NOTE):
            assert "do not call this tool again" not in text
        assert "every 10 minutes or every 10% of the print" in local_monitor.MONITOR_DESCRIPTION_CLAUSE
