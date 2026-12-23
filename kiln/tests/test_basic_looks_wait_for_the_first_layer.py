"""The basic watch plan's first two looks are each of a layer, not of a minute.

Pinned here:
  - nothing asks for a look at the first layer while a printer that names its
    layers is still at layer 0, whatever its percent reads;
  - the first look comes in the first layer and the second at the third;
  - on a printer that names no layer the first look waits for the print's
    first percent, and comes before the second;
  - the sentence the person hears gives no time for the first layer.

A/B: the first three fail on looks timed from the start; the third also fails
when the second look carries no time of its own.
"""

from __future__ import annotations

from typing import Any

import pytest

from kiln import report_clock, watch_plan
from kiln.printers.base import JobProgress, PrinterState, PrinterStatus

FIRST, EARLY = "first layer", "early layers holding to the bed"


class _Print:
    """A print on the basic plan, read as its printer reports it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **plan: Any) -> None:
        self.now, self.serial, self.name = 1000.0, "BASIC-LOOKS", "bench"
        monkeypatch.setattr(report_clock, "_now", lambda: self.now)
        report_clock._reset_for_tests()
        report_clock.begin(self, watch_plan.build_watch_plan(**plan))

    def reads(self, percent: float, layer: int | None = None, *, minutes: float, of: int | None = None) -> list[str]:
        """The looks asked for while the printer goes on reporting this for *minutes*, read every 20 seconds."""
        seen: list[str] = []
        for _ in range(int(minutes * 3)):
            self.now += 20
            job = JobProgress(file_name="part.gcode", completion=percent, current_layer=layer, total_layers=of)
            owed = report_clock.look(self, PrinterState(connected=True, state=PrinterStatus.PRINTING), job)
            seen += [c["look"] for c in owed.checkpoints if c["look"] not in seen]
        return seen


@pytest.fixture(autouse=True)
def _own_clock() -> Any:
    yield
    report_clock._reset_for_tests()


def test_no_look_at_the_first_layer_over_a_bare_plate(monkeypatch) -> None:
    """The percent climbs to 10 through a long start routine, at layer 0 of 20."""
    p = _Print(monkeypatch)
    for percent in range(1, 11):
        assert p.reads(percent, 0, minutes=1, of=20) == [], f"a look at {percent}% with nothing on the plate"
    assert p.reads(10, 1, minutes=3, of=20) == [FIRST]


def test_the_second_look_comes_with_the_third_layer(monkeypatch) -> None:
    p = _Print(monkeypatch)
    assert EARLY not in p.reads(0, 0, minutes=12, of=20) + p.reads(4, 1, minutes=12, of=20) + p.reads(8, 2, minutes=3, of=20)
    assert EARLY in p.reads(9, 3, minutes=1, of=20)


def test_a_printer_that_names_no_layer_is_looked_at_in_order(monkeypatch) -> None:
    p = _Print(monkeypatch)
    assert p.reads(0, minutes=9) == [], "a look before the print's first percent"
    assert p.reads(1, minutes=5) == [FIRST]
    assert p.reads(5, minutes=6) == [FIRST, EARLY]


def test_a_short_print_keeps_both_looks_and_no_time_is_promised_for_them() -> None:
    for plan in (watch_plan.build_watch_plan(estimated_s=300), watch_plan.build_watch_plan()):
        assert [(c["look"], c["layer"], c["relative_to"], c["camera"]) for c in plan["checkpoints"][:2]] == [
            (FIRST, 1, "first_plastic", True), (EARLY, 3, "first_plastic", True),
        ]
        assert "a look at the first layer as it goes down, and right away if it pauses" in plan["say_once"]
