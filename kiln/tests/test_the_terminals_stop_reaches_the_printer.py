"""An emergency stop typed at the terminal reaches the printer it names.

The terminal is its own process: no server has filled a registry in it, so
the stop has to reach the saved printer the command names, the same machine
a print from that terminal would go to, and say it reached it.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from kiln import emergency, server
from kiln import persistence as persistence_mod
from kiln import registry as registry_mod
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


class _Printer(PrinterAdapter):
    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.host = ""
        self.stops = 0

    @property
    def name(self) -> str:
        return "fake"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return PrinterCapabilities()

    def get_state(self) -> PrinterState:
        return PrinterState(state=PrinterStatus.ERROR if self.stops else PrinterStatus.PRINTING, connected=True)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def list_files(self) -> list[PrinterFile]:
        return []

    def upload_file(self, file_path: str) -> UploadResult:
        return UploadResult(success=True, file_name=file_path, message="ok")

    def _start_print_impl(self, file_name: str, **kwargs) -> PrintResult:
        return PrintResult(success=True, message="started")

    def cancel_print(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def pause_print(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def _resume_print_impl(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def emergency_stop(self) -> PrintResult:
        self.stops += 1
        return PrintResult(success=True, message="stopped")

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


@pytest.fixture
def printers(tmp_path, monkeypatch) -> dict[str, _Printer]:
    """Two saved printers, a1 the active one, in a terminal process no
    server has run in."""
    from kiln.cli import config as cli_config
    from kiln.cli import main as cli_main

    db = KilnDB(str(tmp_path / "kiln.db"))
    monkeypatch.setattr(persistence_mod, "get_db", lambda: db)
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    monkeypatch.delenv("KILN_PRINTER_HOST", raising=False)
    monkeypatch.setattr(emergency, "_coordinator", None)
    monkeypatch.setattr(server, "_registry", None)
    monkeypatch.setattr(registry_mod, "_registry_singleton", None)
    path = tmp_path / "config.yaml"
    path.write_text(
        "active_printer: a1\nprinters:\n"
        "  a1:\n    type: octoprint\n    host: http://10.0.0.1\n    api_key: k\n"
        "  b2:\n    type: octoprint\n    host: http://10.0.0.2\n    api_key: k\n"
    )
    monkeypatch.setattr(cli_config, "get_config_path", lambda: path)
    by_host = {"http://10.0.0.1": _Printer("SERIAL-A"), "http://10.0.0.2": _Printer("SERIAL-B")}
    monkeypatch.setattr(cli_main, "_make_adapter", lambda cfg: by_host[cfg["host"]])
    return {"a1": by_host["http://10.0.0.1"], "b2": by_host["http://10.0.0.2"]}


def _stop(*args: str) -> dict:
    from kiln.cli import main as cli_main

    result = CliRunner().invoke(cli_main.cli, ["emergency-stop", "--json", *args], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_a_stop_with_no_name_reaches_the_active_printer(printers):
    reply = _stop()
    assert printers["a1"].stops == 1 and printers["b2"].stops == 0
    assert reply["data"]["emergency_stop"]["success"] is True


def test_a_stop_by_a_nickname_reaches_that_printer(printers):
    reply = _stop("--printer", "my b2")
    assert printers["b2"].stops == 1 and printers["a1"].stops == 0
    assert reply["data"]["emergency_stop"]["success"] is True


def test_a_stop_of_every_printer_reaches_every_saved_printer(printers, monkeypatch):
    """On the plan that runs printers side by side; below it, a stop for a
    printer Kiln is not working with is refused by that plan's own rule."""
    from kiln.printers import engagement

    monkeypatch.setattr(engagement, "_multi_machine_tier", lambda: True)
    reply = _stop("--all")
    assert printers["a1"].stops >= 1 and printers["b2"].stops >= 1
    assert all(r["success"] for r in reply["data"]["results"])


def test_a_stop_the_printer_did_not_confirm_is_not_called_a_success(printers, monkeypatch):
    from kiln.cli import main as cli_main

    def refuses() -> PrintResult:
        return PrintResult(success=False, message="no answer")

    def unreachable(commands: list[str]) -> bool:
        raise ConnectionError("printer unreachable")

    monkeypatch.setattr(printers["a1"], "emergency_stop", refuses)
    monkeypatch.setattr(printers["a1"], "send_gcode", unreachable)
    result = CliRunner().invoke(cli_main.cli, ["emergency-stop", "--json"], catch_exceptions=False)
    reply = json.loads(result.output)
    assert result.exit_code == 1 and reply["status"] == "error"
    assert reply["error"]["code"] == "EMERGENCY_STOP_NOT_CONFIRMED"
    assert "reached a1." in reply["error"]["message"] and "power switch" in reply["error"]["message"]
    assert reply["data"]["emergency_stop"]["success"] is False


def test_a_stop_with_a_settings_file_nobody_can_read_says_which_file(printers):
    from kiln.cli import config as cli_config
    from kiln.cli import main as cli_main

    cli_config.get_config_path().write_text("printers:\n  a1: [unclosed\n", encoding="utf-8")
    said = CliRunner().invoke(cli_main.cli, ["emergency-stop", "--printer", "a1"], catch_exceptions=False)
    words = " ".join(said.output.replace("│", " ").split())
    assert said.exit_code != 0 and printers["a1"].stops == 0
    assert "can't read the file your printers are saved in" in words and "found no saved printer" not in words, words
