"""A command that may have reached the printer is never sent a second time.

A printer can take longer to answer a command than Kiln waits, and still be
carrying it out.  Sending it again runs it twice: a purge pushes twice the
plastic, a move goes twice as far, a print starts twice.  A read is safe to ask
again; so is a command whose connection was never made.
"""

from __future__ import annotations

import contextlib
from typing import Any
from unittest import mock

import pytest
from requests.exceptions import ConnectionError as ReqConnectionError
from requests.exceptions import ConnectTimeout, ReadTimeout
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from kiln.printers import duet, moonraker, octoprint, prusalink
from kiln.printers.base import PrinterError

TRIES = 3


def _ok() -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.ok, resp.status_code, resp.text = True, 200, "{}"
    resp.json.return_value = {}
    return resp


def _status(code: int) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.ok, resp.status_code, resp.text = False, code, "busy"
    resp.json.return_value = {}
    return resp


def _never_connected() -> ReqConnectionError:
    reason = NewConnectionError(None, "Failed to establish a new connection: refused")
    return ReqConnectionError(MaxRetryError(None, "/", reason=reason))


def _dropped_after_sending() -> ReqConnectionError:
    return ReqConnectionError(ProtocolError("Connection aborted.", ConnectionResetError()))


def _moonraker() -> Any:
    return moonraker.MoonrakerAdapter(host="http://k.local", timeout=5, retries=TRIES)


def _octoprint() -> Any:
    return octoprint.OctoPrintAdapter(host="http://o.local", api_key="k", timeout=5, retries=TRIES)


def _prusalink() -> Any:
    return prusalink.PrusaLinkAdapter(host="http://p.local", api_key="k", timeout=5, retries=TRIES)


def _duet() -> Any:
    adapter = duet.DuetAdapter(host="http://d.local", timeout=5, retries=TRIES)
    adapter._connected = True  # signed in already; the board's sign-in is not what is judged here
    return adapter


#: For each printer connection: how it is built, the module whose sleep is
#: skipped, a command that makes the printer act, and a read.
DOORS = [
    pytest.param(_moonraker, moonraker, ("POST", "/printer/gcode/script", {"params": {"script": "G1 E50 F150"}}),
                 ("GET", "/printer/info", {}), id="moonraker"),
    pytest.param(_octoprint, octoprint, ("POST", "/api/printer/command", {"json": {"commands": ["G1 E50 F150"]}}),
                 ("GET", "/api/printer", {}), id="octoprint"),
    pytest.param(_prusalink, prusalink, ("POST", "/api/v1/job/1/resume", {}),
                 ("GET", "/api/v1/status", {}), id="prusalink"),
    pytest.param(_duet, duet, ("GET", "/rr_gcode", {"params": {"gcode": "G1 E50 F150"}}),
                 ("GET", "/rr_status", {"params": {"type": 1}}), id="duet"),
]


def _send(adapter: Any, module: Any, call: tuple[str, str, dict[str, Any]], effects: list[Any]) -> mock.MagicMock:
    method, path, kwargs = call
    with mock.patch.object(adapter._session, "request", side_effect=effects) as sent, \
            mock.patch.object(module.time, "sleep"), contextlib.suppress(PrinterError):
        adapter._request(method, path, **kwargs)
    return sent


@pytest.mark.parametrize(("make", "module", "acts", "reads"), DOORS)
class TestACommandThatMayHaveArrivedIsSentOnce:
    def test_a_command_the_printer_was_slow_to_answer(self, make, module, acts, reads):
        adapter = make()
        method, path, kwargs = acts
        with mock.patch.object(adapter._session, "request", side_effect=[ReadTimeout("slow")] + [_ok()] * TRIES) as sent, \
                mock.patch.object(module.time, "sleep"), pytest.raises(PrinterError) as said:
            adapter._request(method, path, **kwargs)
        assert sent.call_count == 1
        assert "did not send it again" in str(said.value) and "may still be doing it" in str(said.value)

    def test_a_command_answered_with_a_busy_error(self, make, module, acts, reads):
        sent = _send(make(), module, acts, [_status(504)] + [_ok()] * TRIES)
        assert sent.call_count == 1

    def test_a_command_whose_connection_dropped_after_it_was_sent(self, make, module, acts, reads):
        sent = _send(make(), module, acts, [_dropped_after_sending()] + [_ok()] * TRIES)
        assert sent.call_count == 1

    def test_a_command_whose_connection_was_never_made_is_tried_again(self, make, module, acts, reads):
        sent = _send(make(), module, acts, [ConnectTimeout("no route"), _never_connected(), _ok()])
        assert sent.call_count == 3

    def test_a_read_is_asked_again(self, make, module, acts, reads):
        sent = _send(make(), module, reads, [ReadTimeout("slow"), _status(503), _ok()])
        assert sent.call_count == 3
