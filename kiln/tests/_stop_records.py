"""Kiln's own record of where prints stopped, for tests of the resume doors."""

from __future__ import annotations

import tempfile
import time
from typing import Any
from unittest.mock import patch

import pytest


class StopRecords:
    """Records laid through the recorder the resume doors read
    (:mod:`kiln.print_progress`), in a folder of this test's own and with
    the recorder's in-process memory fresh: written *age_s* ago, and, when
    *seen*, with a stop Kiln saw three seconds after that reading, as the
    recorder vouches for one.  The file's layers are 0.2 mm apart, with 50
    more above the record, unless *next_z_mm*, *layers* or *top_z_mm* say otherwise."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from kiln import auto_record_hook, print_progress

        monkeypatch.setenv("KILN_HOME", tempfile.mkdtemp(prefix="kiln-stop-records-"))
        monkeypatch.setattr(print_progress, "_WRITTEN", {})
        monkeypatch.setattr(print_progress, "_LAST_SEEN", {})
        monkeypatch.setattr(auto_record_hook, "_HOOK_STATE", auto_record_hook._HookState())
        self.recorder = print_progress

    def stopped(
        self, printer: Any, job: str, *, layer: int, z_mm: float, file: str | None = None,
        seen: bool = True, age_s: float = 5.0, next_z_mm: float | None = None, layers: int | None = None,
        top_z_mm: float | None = None,
    ) -> None:
        written = time.time() - age_s
        with patch.object(self.recorder.time, "time", return_value=written):
            self.recorder._record_for_tests(
                printer, job, layer=layer, z_mm=z_mm, file=file,
                next_z_mm=round(z_mm + 0.2, 4) if next_z_mm is None else next_z_mm,
                layers=layer + 50 if layers is None else layers,
                top_z_mm=round(z_mm + 10.0, 4) if top_z_mm is None else top_z_mm,
            )
        if seen:
            machine = self.recorder._machine_of(printer)[0]
            self.recorder._LAST_SEEN[machine] = (job, layer, written + 1.0)
            self.recorder.stopped(printer, read_at=written + 3.0)


def stop_records(monkeypatch: pytest.MonkeyPatch) -> StopRecords:
    return StopRecords(monkeypatch)
