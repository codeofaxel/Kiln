"""An emergency stop that failed is never answered as one already made.

A second stop right after one that worked is answered without sending it
again.  A second stop right after one that failed is sent again, and the
answer is what happened this time.  Either way the printer stays held until
the stop is cleared.
"""

from __future__ import annotations

import pytest

import kiln.registry as registry_module
import kiln.server as server
from kiln.emergency import EmergencyCoordinator
from kiln.printers.base import PrinterError, PrinterState, PrinterStatus, PrintResult
from kiln.registry import PrinterRegistry


class _Printer:
    name = "octoprint"
    host = "192.0.2.9"

    def __init__(self) -> None:
        self.answers = False
        self.sent: list[object] = []

    def _send(self, what: object) -> None:
        self.sent.append(what)
        if not self.answers:
            raise PrinterError("connection refused")

    def emergency_stop(self) -> PrintResult:
        self._send("stop")
        return PrintResult(success=True, message="stopped")

    def send_gcode(self, commands: object) -> None:
        self._send(commands)

    def get_state(self) -> PrinterState:
        return PrinterState(connected=True, state=PrinterStatus.ERROR if self.answers else PrinterStatus.PRINTING)


@pytest.fixture
def shop(monkeypatch, tmp_path):
    monkeypatch.setenv("KILN_EMERGENCY_DEBOUNCE_SECONDS", "60")
    printer, registry = _Printer(), PrinterRegistry()
    registry.register("shop", printer)
    monkeypatch.setattr(registry_module, "_registry_singleton", registry)
    monkeypatch.setattr(server, "_registry", registry)  # a stop asks the server's own first
    return printer


def test_a_stop_after_a_failed_one_is_sent_again_and_reports_the_truth(shop, monkeypatch):
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    coordinator = EmergencyCoordinator()

    assert coordinator.emergency_stop("shop").success is False
    tried = len(shop.sent)
    again = coordinator.emergency_stop("shop")

    assert len(shop.sent) > tried
    assert again.success is False and again.error and "already_stopped" not in again.actions_taken
    assert coordinator.is_stopped("shop"), "nothing may start on a printer nobody confirmed stopped"

    shop.answers = True
    assert coordinator.emergency_stop("shop").success is True
    sent = len(shop.sent)
    repeat = coordinator.emergency_stop("shop")
    assert repeat.success is True and repeat.actions_taken == ["already_stopped"]
    assert len(shop.sent) == sent, "a stop that worked is not sent twice"


def test_another_kiln_process_tries_the_failed_stop_again_too(shop, monkeypatch, tmp_path):
    import kiln.persistence as persistence

    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "1")
    db = persistence.KilnDB(db_path=str(tmp_path / "k.db"))
    monkeypatch.setattr(persistence, "get_db", lambda: db)
    assert EmergencyCoordinator().emergency_stop("shop").success is False
    tried = len(shop.sent)

    again = EmergencyCoordinator().emergency_stop("shop")

    assert again.success is False and len(shop.sent) > tried
