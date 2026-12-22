"""A calibration is not started while the printer reports a print running or paused.

Covers both doors that start one (the ``calibrate_direct`` tool and
``kiln calibrate``): refused running and paused with what still works,
refused when Kiln cannot read whether a print is on it, started on an idle one;
refused busy, canceling, on a fault and on a reading gone stale after idle.
"""

from __future__ import annotations

from unittest import mock
from unittest.mock import patch

import pytest
from click.testing import CliRunner

import kiln.server as server
from kiln.cli.main import cli
from kiln.printers.base import PrinterState, PrinterStatus, PrintResult

IN_FLIGHT = [PrinterStatus.PAUSED, PrinterStatus.PRINTING, PrinterStatus.BUSY, PrinterStatus.CANCELLING]
LEFT_ALONE = [PrinterStatus.IDLE]
UNREAD = [PrinterStatus.UNKNOWN, PrinterStatus.STALE, PrinterStatus.OFFLINE, RuntimeError("cannot be asked")]


def _printer(state: PrinterStatus | Exception) -> mock.MagicMock:
    adapter = mock.MagicMock()
    if isinstance(state, Exception):
        adapter.get_state.side_effect = state
    else:
        adapter.get_state.return_value = PrinterState(connected=True, state=state)
    adapter.run_calibration.return_value = PrintResult(success=True, message="Started bed leveling calibration.")
    return adapter


@pytest.fixture()
def _tool(monkeypatch):
    monkeypatch.setattr(server, "_tool_limiter", server._ToolRateLimiter())
    fn = server.run_calibration
    return getattr(fn, "fn", getattr(fn, "callback", fn))


class TestTheCalibrateTool:
    @pytest.mark.parametrize("state", IN_FLIGHT)
    def test_a_print_in_flight_is_not_calibrated(self, monkeypatch, _tool, state):
        adapter = _printer(state)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        result = _tool()
        assert result["success"] is False and result["error"]["code"] == "PRINTER_BUSY"
        assert "Pause, resume, cancel and temperatures work as usual" in result["error"]["message"]
        adapter.run_calibration.assert_not_called()

    @pytest.mark.parametrize("state", UNREAD)
    def test_a_printer_kiln_cannot_read_is_not_calibrated(self, monkeypatch, _tool, state):
        adapter = _printer(state)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        result = _tool()
        assert result["success"] is False
        assert "could not read whether a print is on the printer" in result["error"]["message"]
        adapter.run_calibration.assert_not_called()

    @pytest.mark.parametrize("state", LEFT_ALONE)
    def test_a_printer_with_no_print_is_calibrated_as_before(self, monkeypatch, _tool, state):
        adapter = _printer(state)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        _tool()
        adapter.run_calibration.assert_called_once()


class TestTheCalibrateCommand:
    def _run(self, adapter, monkeypatch):
        monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
        config = {"type": "moonraker", "host": "http://test.local:7125", "timeout": 30, "retries": 3}
        with (
            patch("kiln.cli.main._make_adapter", return_value=adapter),
            patch("kiln.cli.main.load_printer_config", return_value=config),
            patch("kiln.cli.main.validate_printer_config", return_value=(True, None)),
        ):
            return CliRunner().invoke(cli, ["calibrate", "--json"])

    @pytest.mark.parametrize("state", IN_FLIGHT)
    def test_a_print_in_flight_is_not_calibrated(self, monkeypatch, state):
        adapter = _printer(state)
        result = self._run(adapter, monkeypatch)
        assert result.exit_code == 1 and "PRINTER_BUSY" in result.output
        adapter.run_calibration.assert_not_called()

    @pytest.mark.parametrize("state", UNREAD)
    def test_a_printer_kiln_cannot_read_is_not_calibrated(self, monkeypatch, state):
        adapter = _printer(state)
        assert self._run(adapter, monkeypatch).exit_code == 1
        adapter.run_calibration.assert_not_called()

    @pytest.mark.parametrize("state", LEFT_ALONE)
    def test_a_printer_with_no_print_is_calibrated_as_before(self, monkeypatch, state):
        adapter = _printer(state)
        self._run(adapter, monkeypatch)
        adapter.run_calibration.assert_called_once()


def _quiet_after_idle() -> mock.MagicMock:
    adapter = _printer(PrinterStatus.IDLE)
    adapter.get_state.return_value = PrinterState(
        connected=True, state=PrinterStatus.IDLE, state_age_seconds=20535.0, state_stale_after_seconds=60.0,
    )
    return adapter


class TestOnlyACurrentIdleReadingIsCalibrated:
    def test_the_tool_refuses_a_reading_gone_quiet_after_idle(self, monkeypatch, _tool):
        adapter = _quiet_after_idle()
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        result = _tool()
        assert result["success"] is False
        assert "could not read whether a print is on the printer" in result["error"]["message"]
        adapter.run_calibration.assert_not_called()

    def test_the_command_refuses_a_reading_gone_quiet_after_idle(self, monkeypatch):
        adapter = _quiet_after_idle()
        assert TestTheCalibrateCommand()._run(adapter, monkeypatch).exit_code == 1
        adapter.run_calibration.assert_not_called()

    def test_a_fault_is_refused_and_says_to_clear_it(self, monkeypatch, _tool):
        adapter = _printer(PrinterStatus.ERROR)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        result = _tool()
        assert result["success"] is False and "Clear the fault" in result["error"]["message"]
        adapter.run_calibration.assert_not_called()
        assert TestTheCalibrateCommand()._run(adapter, monkeypatch).exit_code == 1
        adapter.run_calibration.assert_not_called()

    @pytest.mark.parametrize("state", [PrinterStatus.BUSY, PrinterStatus.CANCELLING])
    def test_a_busy_printer_is_told_it_is_busy(self, monkeypatch, _tool, state):
        adapter = _printer(state)
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        assert "the printer reports it is busy" in _tool()["error"]["message"]
