"""A print start waits for a printer that is loading or unloading filament.

Each case starts a print through a real adapter's ``start_print``.  The
printer's readings are scripted; the clock is stepped by the wait's own
sleeps, so nothing here takes real time.
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from kiln import filament_hold, print_signoff
from kiln import persistence as persistence_mod
from kiln.persistence import KilnDB
from kiln.printers.base import (
    FILAMENT_LOADING,
    FILAMENT_UNLOADING,
    FilamentActivity,
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterFile,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
)

NAME = "a1"
FILE = "part.gcode"


def _moving(kind: str = FILAMENT_LOADING, slot: str = "A2") -> FilamentActivity:
    return FilamentActivity(kind=kind, slot=slot, source="test", evidence={"target": "1", "current": "255"})


class _Clock:
    """Monotonic time that moves only when the wait sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _Printer(PrinterAdapter):
    """Reports *readings* in order, then repeats the last one."""

    reports_filament_activity = True

    def __init__(self, *readings: FilamentActivity | None) -> None:
        self.serial = "SERIAL-A"
        self.host = ""
        self._kiln_registered_name = NAME
        self.readings = list(readings) or [None]
        self.sent = 0

    @property
    def name(self) -> str:
        return "fake"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return PrinterCapabilities()

    def get_state(self) -> PrinterState:
        reading = self.readings.pop(0) if len(self.readings) > 1 else self.readings[0]
        return PrinterState(state=PrinterStatus.IDLE, connected=True, filament_activity=reading)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def list_files(self) -> list[PrinterFile]:
        return [PrinterFile(name=FILE, path=FILE, size_bytes=1)]

    def upload_file(self, file_path: str) -> UploadResult:
        return UploadResult(success=True, file_name=os.path.basename(file_path), message="ok")

    def _start_print_impl(self, file_name: str, **kwargs: Any) -> PrintResult:
        self.sent += 1
        return PrintResult(success=True, message="started")

    def cancel_print(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def pause_print(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def _resume_print_impl(self) -> PrintResult:
        return PrintResult(success=True, message="")

    def emergency_stop(self) -> PrintResult:
        return PrintResult(success=True, message="stopped")

    def _load_filament_impl(self, plan: Any) -> Any:
        raise NotImplementedError

    def _unload_filament_impl(self, plan: Any) -> Any:
        raise NotImplementedError

    def _purge_filament_impl(self, plan: Any) -> Any:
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
def clock(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> _Clock:
    from kiln import preview_evidence, print_consent, server

    ticking = _Clock()
    monkeypatch.setattr(filament_hold.time, "monotonic", ticking.monotonic)
    monkeypatch.setattr(filament_hold.time, "sleep", ticking.sleep)
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    db = KilnDB(str(tmp_path / "kiln.db"))
    monkeypatch.setattr(persistence_mod, "get_db", lambda: db)
    monkeypatch.setattr(server, "_read_config_printers", lambda: {})
    for module in (preview_evidence, print_signoff, print_consent, filament_hold):
        module._reset_for_tests()
    yield ticking
    for module in (preview_evidence, print_signoff, print_consent, filament_hold):
        module._reset_for_tests()


def _a_person_asks() -> None:
    print_signoff.grant("start_print", FILE, NAME, source=print_signoff.SOURCE_ELICITED)


def _the_queue_starts() -> None:
    print_signoff.grant("scheduler", FILE, NAME, source=print_signoff.SOURCE_QUEUED)


def _a_standing_yes_starts() -> None:
    print_signoff.grant("start_print", FILE, NAME, source=print_signoff.SOURCE_PRIOR_APPROVAL)


class TestAPrinterNotMovingFilament:
    def test_starts_at_once_and_says_nothing(self, clock: _Clock) -> None:
        printer = _Printer(None)
        _a_person_asks()

        result = printer.start_print(FILE)

        assert result.success and result.message == "started"
        assert clock.now == 1000.0


class TestALoadThatFinishes:
    def test_the_print_waits_then_starts_and_says_it_waited(self, clock: _Clock) -> None:
        printer = _Printer(_moving(), _moving(), _moving(), None)
        _a_person_asks()

        result = printer.start_print(FILE)

        assert result.success and printer.sent == 1
        assert "loading filament from slot A2" in result.message
        assert "waited 15 seconds" in result.message

    def test_an_unload_is_waited_for_the_same_way(self, clock: _Clock) -> None:
        printer = _Printer(_moving(FILAMENT_UNLOADING), None)
        _the_queue_starts()

        result = printer.start_print(FILE)

        assert result.success and printer.sent == 1
        assert "unloading filament" in result.message


class TestALoadStillGoing:
    def test_a_persons_start_is_refused_after_the_wait_with_nothing_sent(self, clock: _Clock) -> None:
        printer = _Printer(_moving())
        _a_person_asks()

        result = printer.start_print(FILE)

        assert not result.success and printer.sent == 0
        assert result.refused_before_send is True
        assert result.code == filament_hold.CODE
        assert f"{NAME} is still loading filament from slot A2" in result.message
        assert "Nothing was sent to the printer." in result.message
        assert clock.now - 1000.0 == pytest.approx(filament_hold.WAIT_S)

    def test_the_queue_waits_longer_and_never_starts_on_it(self, clock: _Clock) -> None:
        printer = _Printer(_moving())
        _the_queue_starts()

        result = printer.start_print(FILE)

        assert not result.success and printer.sent == 0
        assert clock.now - 1000.0 == pytest.approx(filament_hold.QUEUE_WAIT_S)
        assert "start the same print again" not in result.message
        assert "Someone at the printer" in result.message


class TestAReadingThatNeverClears:
    def test_a_person_who_asks_again_after_it_has_stood_is_taken_at_their_word(self, clock: _Clock) -> None:
        printer = _Printer(_moving())
        _a_person_asks()
        assert not printer.start_print(FILE).success

        clock.now += filament_hold.STUCK_S
        _a_person_asks()
        result = printer.start_print(FILE)

        assert result.success and printer.sent == 1
        assert "started because you asked again" in result.message

    def test_asking_again_too_soon_waits_again(self, clock: _Clock) -> None:
        printer = _Printer(_moving())
        _a_person_asks()
        assert not printer.start_print(FILE).success

        _a_person_asks()
        result = printer.start_print(FILE)

        assert not result.success and printer.sent == 0

    @pytest.mark.parametrize("starter", [_the_queue_starts, _a_standing_yes_starts])
    def test_a_start_nobody_asked_for_is_never_let_through(self, clock: _Clock, starter: Any) -> None:
        printer = _Printer(_moving())
        starter()
        assert not printer.start_print(FILE).success

        clock.now += filament_hold.STUCK_S * 3
        starter()
        result = printer.start_print(FILE)

        assert not result.success and printer.sent == 0

    def test_a_different_spool_starts_the_count_again(self, clock: _Clock) -> None:
        printer = _Printer(_moving(slot="A2"))
        _a_person_asks()
        assert not printer.start_print(FILE).success

        clock.now += filament_hold.STUCK_S
        printer.readings = [_moving(slot="A3")]
        _a_person_asks()
        result = printer.start_print(FILE)

        assert not result.success and printer.sent == 0


class TestWhatIsNeverHeld:
    def test_a_stop_goes_straight_through(self, clock: _Clock) -> None:
        printer = _Printer(_moving())

        assert printer.emergency_stop().message == "stopped"
        assert clock.now == 1000.0

    def test_a_status_that_cannot_be_read_lets_the_print_start(self, clock: _Clock, monkeypatch: Any) -> None:
        printer = _Printer(None)
        _a_person_asks()
        monkeypatch.setattr(filament_hold, "_activity_of", lambda adapter: 1 / 0)

        assert printer.start_print(FILE).success


class TestAPrinterThatNeverReportsIt:
    def test_the_start_does_not_read_it_first(self, clock: _Clock) -> None:
        """Most printers say nothing about filament they are moving; asking
        them for a reading before every start only adds a round trip."""
        printer = _Printer(_moving())
        printer.reports_filament_activity = False
        reads = []
        real = printer.get_state
        printer.get_state = lambda: reads.append(1) or real()  # type: ignore[method-assign]
        _a_person_asks()

        assert filament_hold.hold_for_filament(printer, printer_name=NAME) is None
        assert reads == []


class TestTheNameTheHoldSays:
    def test_a_printer_known_only_by_the_default_alias_is_called_the_printer(self, clock: _Clock) -> None:
        printer = _Printer(_moving())
        printer._kiln_registered_name = "default"
        print_signoff.grant("start_print", FILE, "default", source=print_signoff.SOURCE_ELICITED)

        result = printer.start_print(FILE)

        assert not result.success and printer.sent == 0
        assert result.message.startswith("The printer is still loading filament from slot A2")
        assert "default" not in result.message
