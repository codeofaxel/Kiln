"""A printer whose adapter talks through another adapter is one printer.

The Creality adapter reaches its machine through a Moonraker link it holds
inside it.  Below the fleet tier Kiln works with one printer at a time, and
that count is of machines a person has: the link inside an adapter is never
a second one.  It must not claim the slot, and a call that passes through it
must not be refused in favour of the printer it belongs to.

The rule itself still holds: a second machine at another address is refused
while the first is printing.
"""

from __future__ import annotations

import pytest

from kiln.printers import engagement
from kiln.printers.base import (
    JobProgress,
    PrinterEngagementError,
    PrinterError,
    PrinterState,
    PrinterStatus,
    _make_engagement_gated,
)
from kiln.printers.creality import CrealityAdapter
from kiln.printers.moonraker import MoonrakerAdapter
from kiln.registry import PrinterRegistry

_PRINTING = PrinterState(connected=True, state=PrinterStatus.PRINTING)
_JOB = JobProgress(file_name="bracket.gcode", print_time_seconds=600)


def _saved(monkeypatch, registry: PrinterRegistry, name: str, address: str) -> CrealityAdapter:
    """A Creality printer saved under *name*, with Kiln working with nothing yet."""
    monkeypatch.setattr(CrealityAdapter, "_resolve_moonraker_url", lambda self: address)
    adapter = CrealityAdapter(address, model="k2_plus")
    registry.register(name, adapter)
    engagement._write_store({})
    engagement._verify_cache.clear()
    return adapter


@pytest.fixture
def printing(monkeypatch):
    """Every Moonraker link answers "printing", through the real gate; nothing reaches a network."""

    def _no_network(self, *args, **kwargs):
        raise PrinterError("no printer answers in this test")

    monkeypatch.setattr(MoonrakerAdapter, "_request", _no_network)
    monkeypatch.setattr(
        MoonrakerAdapter, "get_state", _make_engagement_gated("get_state", lambda self: _PRINTING)
    )
    monkeypatch.setattr(
        MoonrakerAdapter, "get_job", _make_engagement_gated("get_job", lambda self: _JOB)
    )
    yield
    engagement._verify_cache.clear()


@pytest.fixture
def k2plus(monkeypatch, printing):
    registry = PrinterRegistry()
    monkeypatch.setattr("kiln.registry.get_registry", lambda: registry)
    return _saved(monkeypatch, registry, "k2plus", "http://192.168.1.50:7125"), registry


class TestTheOnlyPrinterIsNeverRefused:
    def test_status_is_answered_every_time_while_it_prints(self, k2plus):
        adapter, _ = k2plus
        for _ in range(3):
            assert adapter.get_state().state is PrinterStatus.PRINTING
            assert adapter.get_job().file_name == "bracket.gcode"
            # The next read asks the printer again whether it still prints.
            engagement._verify_cache.clear()

    def test_the_slot_is_held_by_the_saved_printer_under_its_own_name(self, k2plus):
        adapter, _ = k2plus
        adapter.get_state()
        engagement._verify_cache.clear()
        adapter.get_state()
        held = engagement.current()
        assert held is not None
        assert held.label == "k2plus"
        assert held.machine == engagement.machine_id(adapter)

    def test_a_print_already_being_worked_with_stays_readable(self, k2plus, monkeypatch):
        adapter, _ = k2plus
        engagement.engage(adapter, None, reason="commanded")
        monkeypatch.setattr(engagement, "_still_engaged", lambda held, now=None: True)
        assert adapter.get_state().state is PrinterStatus.PRINTING
        assert adapter.get_job().file_name == "bracket.gcode"


class TestAPrinterKilnWasNotToldToSave:
    def test_a_printer_built_for_one_command_is_still_one_printer(self, k2plus, monkeypatch):
        adapter, registry = k2plus
        registry.unregister("k2plus")
        engagement.engage(adapter, None, reason="commanded")
        monkeypatch.setattr(engagement, "_still_engaged", lambda held, now=None: True)
        assert adapter.get_state().state is PrinterStatus.PRINTING
        assert adapter.get_job().file_name == "bracket.gcode"


class TestALinkNobodyMarked:
    def test_a_link_held_inside_the_printer_kiln_works_with_is_that_printer(
        self, k2plus, monkeypatch
    ):
        adapter, _ = k2plus
        adapter._backend._kiln_outcome_delegated = False
        engagement.engage(adapter, None, reason="commanded")
        monkeypatch.setattr(engagement, "_still_engaged", lambda held, now=None: True)
        assert adapter.get_state().state is PrinterStatus.PRINTING


class TestASecondMachineIsStillASecondMachine:
    def test_another_printer_is_refused_while_the_first_prints(self, k2plus, monkeypatch):
        first, registry = k2plus
        second = _saved(monkeypatch, registry, "garage", "http://192.168.1.51:7125")
        engagement.engage(first, None, reason="commanded")
        monkeypatch.setattr(engagement, "_still_engaged", lambda held, now=None: True)
        with pytest.raises(PrinterEngagementError) as refused:
            second.get_state()
        assert "k2plus" in str(refused.value)
        assert "garage" in str(refused.value)
