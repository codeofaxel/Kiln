"""Kiln states no time left while a Klipper printer's print clock has not begun, and says how long the print has really been going."""

from __future__ import annotations

import time
from typing import Any
from unittest import mock

import pytest

import kiln.server as server
from kiln.printers import progress_motion
from kiln.printers.moonraker import MoonrakerAdapter

FILE = "bracket.gcode"


def _report(*, clock: float, progress: float, began: float | None = None) -> list[str]:
    """The lines of the report on a print whose own clock reads *clock* seconds."""
    status: dict[str, Any] = {
        "print_stats": {"state": "printing", "filename": FILE, "print_duration": clock, "total_duration": 469.0},
        "virtual_sdcard": {"progress": progress, "file_position": 16548, "file_size": 562575},
        "toolhead": {"extruder": "extruder"}, "extruder": {"temperature": 139.6, "target": 140.0},
        "heater_bed": {"temperature": 50.3, "target": 50.0},
    }
    answers = {"/printer/info": {"state": "ready"}, "/printer/objects/query": {"status": status}, "/printer/objects/list": {"objects": list(status)}}
    adapter = MoonrakerAdapter(host="http://192.0.2.10:7125", retries=1)
    row = None if began is None else {"created_at": time.time() - began, "outcome": "pending", "file_name": FILE}
    progress_motion.reset_progress_observations()
    with (
        mock.patch.object(adapter, "_get_json", side_effect=lambda path, **_: {"result": answers.get(path, {})}),
        mock.patch.object(server, "_get_adapter", return_value=adapter),
        mock.patch("kiln.print_figures._record_of", return_value=row),
    ):
        said = server.monitor_print(include_snapshot=False)
    assert isinstance(said, str), said
    return said.splitlines()


def test_a_clock_that_has_not_begun_gives_no_time_left() -> None:
    assert "- Time elapsed: ~0s | Remaining: not known" in _report(clock=0.0, progress=0.0294)


def test_how_long_it_has_been_going_is_kilns_own_record_until_the_clock_begins() -> None:
    assert "- Time elapsed: ~7 min | Remaining: not known" in _report(clock=0.0, progress=0.0294, began=471)


@pytest.mark.parametrize("began", [None, 1100])
def test_a_clock_that_is_running_is_the_printers(began) -> None:
    assert "- Time elapsed: ~10 min | Remaining: ~10 min" in _report(clock=600.0, progress=0.5, began=began)
