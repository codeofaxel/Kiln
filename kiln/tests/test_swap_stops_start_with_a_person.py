"""A print that stops for spool swaps starts only with someone there.

A file holding a filament change Kiln wrote (one, for a mark in a second
color, or several, for spool swaps) is refused at the start step when no
person asked for it in the call that starts it: a queued job, a standing
window, always allow.  A person's own start is their call, and a file with
no change starts as before.  The start reads the stops from the file it
would print.
"""

from __future__ import annotations

import os

import pytest

from kiln import filament_change as fc
from kiln import persistence as persistence_mod
from kiln import preview_evidence, print_consent, print_signoff, server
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
    """A real adapter subclass, so every start runs the whole template."""

    def __init__(self, serial: str) -> None:
        self.serial = serial
        self.host = ""
        self.sent: list[str] = []

    @property
    def name(self) -> str:
        return "fake"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return PrinterCapabilities()

    def get_state(self) -> PrinterState:
        return PrinterState(state=PrinterStatus.IDLE, connected=True, state_age_seconds=3600.0)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def list_files(self) -> list[PrinterFile]:
        return [PrinterFile(name="part.gcode", path="part.gcode", size_bytes=1)]

    def upload_file(self, file_path: str) -> UploadResult:
        return UploadResult(success=True, file_name=os.path.basename(file_path), message="ok")

    def _start_print_impl(self, file_name: str, **kwargs) -> PrintResult:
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


@pytest.fixture
def db(tmp_path):
    return KilnDB(str(tmp_path / "kiln.db"))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path, db):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    # The yes each start carries is not what is under test.
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setattr(persistence_mod, "get_db", lambda: db)
    monkeypatch.setattr(server, "_read_config_printers", lambda: {})
    preview_evidence._reset_for_tests()
    print_signoff._reset_for_tests()
    print_consent._reset_for_tests()
    yield
    preview_evidence._reset_for_tests()
    print_signoff._reset_for_tests()
    print_consent._reset_for_tests()


def _registered(name: str, serial: str) -> _Printer:
    from kiln.registry import PrinterRegistry

    printer = _Printer(serial)
    PrinterRegistry().register(name, printer)
    return printer


def _layers(count: int = 12) -> str:
    out = ["G28", "G90", "M83"]
    for n in range(1, count + 1):
        out += [";LAYER_CHANGE", f";Z:{n * 0.2:g}", ";HEIGHT:0.2", f"G1 Z{n * 0.2:g}", "G1 X10 Y10 E0.5"]
    return "\n".join(out) + "\n"


@pytest.fixture
def printed(tmp_path, monkeypatch):
    """The file the start would print: written into the sandbox, found the
    way the start finds it."""
    import kiln.monitor_twin as twin

    path = tmp_path / "part.gcode"
    path.write_text(_layers(), encoding="utf-8")
    monkeypatch.setattr(twin, "sliced_entry_for", lambda name: {"output": str(path)})
    return path


def _with(path, changes: list[float]) -> None:
    note = fc.make_notes([{"after_mm": after, "lines": ["M600"]} for after in changes])
    assert fc.apply_note(note, str(path)) is not None


NOBODY = [print_signoff.SOURCE_QUEUED, print_consent.SOURCE_WINDOW, print_consent.SOURCE_ALWAYS]


@pytest.mark.parametrize("source", NOBODY)
@pytest.mark.parametrize("changes, said", [([0.9, 1.3], "stops 2 times for spool swaps"),
                                           ([0.9], "stops once for a spool swap")])
def test_a_print_that_stops_for_swaps_waits_for_a_person(printed, source, changes, said) -> None:
    _with(printed, changes)
    printer = _registered("a1", "SERIAL-A")
    print_signoff.grant("scheduler", "part.gcode", "a1", source=source)
    result = printer.start_print("part.gcode")
    assert printer.sent == [] and result.refused_before_send is True
    assert result.code == fc.STOPS_UNATTENDED_CODE
    assert said in result.message
    assert "someone has to be at the printer" in result.message


def test_a_persons_own_start_is_their_call(printed) -> None:
    _with(printed, [0.9, 1.3])
    printer = _registered("a1", "SERIAL-A")
    print_signoff.grant("start_print", "part.gcode", "a1", source=print_consent.SOURCE_ELICITED)
    assert printer.start_print("part.gcode").success is True
    assert printer.sent == ["part.gcode"]


def test_a_stored_yes_given_again_is_nobody_asking(printed) -> None:
    _with(printed, [0.9])
    printer = _registered("a1", "SERIAL-A")
    print_signoff.grant("scheduler", "part.gcode", "a1", source=print_consent.SOURCE_ELICITED, from_record=True)
    assert printer.start_print("part.gcode").code == fc.STOPS_UNATTENDED_CODE


def test_a_file_with_no_stop_starts_as_before(printed) -> None:
    printer = _registered("a1", "SERIAL-A")
    print_signoff.grant("scheduler", "part.gcode", "a1", source=print_signoff.SOURCE_QUEUED)
    assert printer.start_print("part.gcode").message == "started"
