"""A Klipper printer that stops answering part way through a status read is silent, never idle."""

from __future__ import annotations

from unittest import mock

from requests.exceptions import Timeout

from kiln.printers.base import PrinterError, PrinterStatus
from kiln.printers.moonraker import MoonrakerAdapter


def test_the_second_read_timing_out_is_not_an_idle_printer():
    adapter = MoonrakerAdapter(host="http://192.0.2.10:7125")
    late = PrinterError("no answer")
    late.cause = Timeout()

    def answer(path, *a, **k):
        if path == "/printer/info":
            return {"result": {"state": "ready"}}
        raise late

    with mock.patch.object(adapter, "_get_json", side_effect=answer), \
            mock.patch.object(adapter, "_state_from_push_cache", return_value=None):
        state = adapter.get_state()
    assert state.state is not PrinterStatus.IDLE
    assert state.cause
