"""``kiln monitor``, typed in a terminal, run whole: the real watch on a printer that is a stand-in.

Nothing of the watch is replaced here, so a command that cannot find its
printer, stops early, or says a print ended when nothing says so, fails.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

from kiln import registry as registry_mod
from kiln.cli import main as cli_main
from kiln.cli.main import cli
from kiln.print_health_monitor import MonitorPolicy, MonitorSession, PrintHealthMonitor, auto_pause_in_words
from kiln.printers.base import (
    CAUSE_WRONG_ACCESS_CODE,
    JobProgress,
    JobResult,
    PrinterError,
    PrinterState,
    PrinterStatus,
    PrintResult,
)
from kiln.registry import PrinterRegistry
from tests._a_printer_day import APrinterDay

PRINTING, IDLE, OFFLINE = PrinterStatus.PRINTING, PrinterStatus.IDLE, PrinterStatus.OFFLINE


def ended(how: JobResult) -> PrinterState:
    return PrinterState(state=IDLE, connected=True, last_job_result=how)


@pytest.fixture
def terminal(tmp_path, monkeypatch) -> Callable[..., Any]:
    """``run(printer, *args)``: the command with *printer* saved as ``voron``, in a terminal of its own."""
    config = tmp_path / "config.yaml"
    config.touch(mode=0o600)
    config.write_text(yaml.safe_dump({
        "active_printer": "voron",
        "printers": {
            "voron": {"type": "moonraker", "host": "http://voron.local:7125"},
            "ender": {"type": "moonraker", "host": "http://ender.local:7125"},
        },
    }), encoding="utf-8")
    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: config)
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)

    def run(printer: APrinterDay, *args: str, others: dict[str, APrinterDay] | None = None) -> Any:
        fresh = PrinterRegistry()
        monkeypatch.setattr("kiln.registry.get_printer_registry", lambda: fresh)
        monkeypatch.setattr("kiln.registry.get_registry", lambda: fresh)
        monkeypatch.setattr("kiln.server._get_registry", lambda: fresh)
        at = {p.host: p for p in (printer, *(others or {}).values())}
        monkeypatch.setattr(cli_main, "_make_adapter", lambda cfg: at[cfg["host"]])
        return CliRunner().invoke(cli, [*args[: args.index("monitor")], "monitor", "--interval", "0.05", *args[args.index("monitor") + 1:]])

    return run


def test_it_watches_the_saved_printer_and_says_the_print_finished(terminal) -> None:
    out = terminal(APrinterDay(*[PRINTING] * 12, ended(JobResult.COMPLETED)), "monitor", "--timeout", "20")
    assert "Hotend: 215.0°C" in out.output, out.output
    assert out.output.rstrip().endswith("The printer says the print finished.")
    assert out.exit_code == 0


@pytest.mark.parametrize(("last", "said", "code"), [
    (ended(JobResult.CANCELLED), "The printer says the print was canceled.", 1),
    (ended(JobResult.FAILED), "The printer says the print failed.", 1),
    (PrinterStatus.ERROR, "The printer says the print failed. The printer reports an error. Its own screen says what went wrong.", 1),
    (PrinterState(state=IDLE, connected=True), "Kiln can't tell whether it finished.", 4),
])
def test_it_says_how_the_print_ended_and_never_calls_another_ending_finished(terminal, last, said, code) -> None:
    out = terminal(APrinterDay(*[PRINTING] * 8, last), "monitor", "--timeout", "20")
    assert out.output.rstrip().endswith(said), out.output
    assert out.exit_code == code


def test_a_print_nearly_done_is_still_watched(terminal) -> None:
    almost = APrinterDay(PRINTING, job=JobProgress(file_name="part.gcode", completion=99.6))
    out = terminal(almost, "monitor", "--timeout", "1")
    assert out.output.count("99.6%") > 3, out.output
    assert "the print is not over" in out.output and out.exit_code == 1


def test_with_json_every_line_is_an_object_and_the_last_says_how_it_ended(terminal) -> None:
    out = terminal(APrinterDay(*[PRINTING] * 12, ended(JobResult.COMPLETED)), "monitor", "--json", "--timeout", "20")
    lines = [json.loads(line) for line in out.output.splitlines() if line.strip()]
    assert len(lines) > 1 and all(line["printer"] == "voron" for line in lines)
    assert all("report" in line for line in lines[:-1])
    assert lines[-1]["ended_as"] == "completed" and out.exit_code == 0


def test_started_before_the_print_it_waits_for_the_print(terminal) -> None:
    out = terminal(APrinterDay(IDLE, IDLE, *[PRINTING] * 8, ended(JobResult.COMPLETED)), "monitor", "--timeout", "20")
    assert "Nothing is printing on 'voron' yet" in out.output, out.output
    assert out.output.rstrip().endswith("The printer says the print finished.") and out.exit_code == 0


def test_with_no_print_it_gives_up_and_says_so(terminal, monkeypatch) -> None:
    monkeypatch.setattr(cli_main, "_PRINT_START_WAIT_S", 0.3)
    out = terminal(APrinterDay(IDLE), "monitor")
    assert "No print started on 'voron'" in out.output and out.exit_code == 1, out.output
    assert "Hotend" not in out.output


@pytest.mark.parametrize(("reading", "said"), [
    (OFFLINE, "voron didn't answer"),
    (PrinterState(state=PrinterStatus.UNAUTHORIZED, connected=False, cause=CAUSE_WRONG_ACCESS_CODE), "voron turned down the"),
])
def test_a_printer_that_is_off_or_refuses_kiln_is_said_at_once(terminal, reading, said) -> None:
    out = terminal(APrinterDay(reading), "monitor")
    assert said in " ".join(out.output.replace("│", " ").split()), out.output
    assert out.exit_code == 1 and "Monitoring printer" not in out.output


def test_a_printer_that_drops_off_mid_print_is_watched_on_and_never_paused(terminal) -> None:
    gone = PrinterError("no route to host")
    printer = APrinterDay(*[PRINTING] * 6, *[OFFLINE] * 6, gone, *[PRINTING] * 8, ended(JobResult.COMPLETED))
    out = terminal(printer, "monitor", "--timeout", "20")
    assert printer.told == [] and "Auto-pause" not in out.output, out.output
    assert out.output.rstrip().endswith("The printer says the print finished.")


def test_a_plan_for_one_printer_watches_one_however_many_terminals_are_open(terminal) -> None:
    from kiln.printers import engagement

    ender = APrinterDay(PRINTING, host="http://ender.local:7125")
    engagement.engage(ender, None, reason="watching", label="ender")
    out = terminal(APrinterDay(PRINTING), "monitor", "--timeout", "1", others={"ender": ender})
    assert "Kiln is working with ender right now" in " ".join(out.output.replace("│", " ").split()), out.output
    assert out.exit_code == 1 and "Hotend" not in out.output


def test_reports_further_apart_than_a_wait_are_still_waited_for() -> None:
    """A long ``--interval`` leaves the queue empty for minutes; that is not the end of the watch."""
    class Slow:
        turns = [[], [], ["first"], [], ["second"], []]
        watching = True

        def iter_reports(self, _session: str, *, timeout: float) -> Any:
            assert timeout <= 1.0
            if not self.turns:
                raise KeyError("over")
            return iter(self.turns.pop(0))

        def get_session(self, _session: str) -> Any:
            return self

        is_watching = True

    assert list(cli_main._reports_until_it_stops(Slow(), "s", None)) == ["first", "second"]


class TestAPauseIsSaidOnlyOnceItHappened:
    def _watch(self, monkeypatch, adapter: Any) -> tuple[PrintHealthMonitor, MonitorSession]:
        monitor = PrintHealthMonitor()
        session = MonitorSession(session_id="s", printer_name="voron", job_id="j", policy=MonitorPolicy())
        monitor._sessions["s"] = session
        reg = PrinterRegistry()
        reg.register("voron", adapter)
        monkeypatch.setattr(registry_mod, "get_printer_registry", lambda: reg)
        return monitor, session

    def test_losing_touch_with_the_printer_never_asks_for_a_pause(self, monkeypatch) -> None:
        printer = APrinterDay(PRINTING)
        monitor, _ = self._watch(monkeypatch, printer)
        issue = monitor.report_issue("s", "detect_failure_communication_loss", 0.85)
        assert printer.told == [] and issue["auto_pause_triggered"] is False
        monitor.report_issue("s", "detect_failure_thermal_runaway", 1.0)
        assert printer.told == ["pause"]

    def test_the_word_paused_waits_for_the_printer(self, monkeypatch) -> None:
        said: list[str] = []

        class Asked(APrinterDay):
            def pause_print(self) -> PrintResult:
                said.append(auto_pause_in_words(monitor.get_latest_signals("voron")["auto_pause"]))
                self.days = [PrinterStatus.PAUSED]
                return super().pause_print()

        monitor, _ = self._watch(monkeypatch, Asked(PRINTING))
        monitor.report_issue("s", "health_critical", 1.0)
        said.append(auto_pause_in_words(monitor.get_latest_signals("voron")["auto_pause"]))
        assert said == ["asking the printer to pause", "paused"]

    def test_a_pause_the_printer_did_not_take_is_not_called_one(self, monkeypatch) -> None:
        class Deaf(APrinterDay):
            def pause_print(self) -> PrintResult:
                raise PrinterError("The printer didn't answer.")

        monitor, _ = self._watch(monkeypatch, Deaf(PRINTING))
        monitor.report_issue("s", "health_critical", 1.0)
        assert auto_pause_in_words(monitor.get_latest_signals("voron")["auto_pause"]).startswith("not paused (The printer didn't answer")
