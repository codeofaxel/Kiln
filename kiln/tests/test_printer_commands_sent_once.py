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


class TestKilnFindsOutWhatBecameOfIt:
    """After no answer, Kiln reads the printer, and never guesses."""

    @staticmethod
    def _settle(arrived, busy, *, refused=None, harmless=True, watch_s=10.0):
        from kiln.printers.base import not_sent_again, settle_unanswered

        sent: list[int] = []
        clock = iter(range(1000))
        outcome = settle_unanswered(
            not_sent_again(PrinterError("No answer.")), arrived=lambda: next(arrived), busy=lambda: next(busy),
            refused=lambda: refused, send_again=(lambda: sent.append(1)) if harmless else None,
            watch_s=watch_s, sleep=lambda s: None, clock=lambda: float(next(clock)),
        )
        return outcome, sent

    def test_a_command_it_got_and_finished_is_done(self):
        assert self._settle(iter([True]), iter([False])) == ("done", [])

    def test_a_command_it_got_is_done_only_once_it_has_finished(self):
        assert self._settle(iter([True, True, True]), iter([True, True, False])) == ("done", [])

    def test_a_command_it_got_and_refused_is_said_in_its_words(self):
        with pytest.raises(PrinterError) as said:
            self._settle(iter([True]), iter([False]), refused="Move out of range: 300.000 0.000 0.000 [0.000]")
        assert said.value.code == "PRINTER_REFUSED" and "Move out of range" in str(said.value)

    def test_a_command_still_running_past_the_watch_is_said_and_not_sent_again(self):
        with pytest.raises(PrinterError) as said:
            self._settle(iter([True] * 50), iter([True] * 50), watch_s=5.0)
        assert said.value.code == "ARRIVED_STILL_RUNNING"

    def test_a_harmless_command_an_idle_printer_never_got_goes_once_more(self):
        assert self._settle(iter([False, False]), iter([False, False])) == ("sent_again", [1])

    def test_one_read_without_a_record_is_not_enough(self):
        assert self._settle(iter([False, True]), iter([False, False])) == ("done", [])

    def test_a_command_that_would_act_twice_is_never_sent_again_by_itself(self):
        with pytest.raises(PrinterError) as said:
            self._settle(iter([False, False]), iter([False, False]), harmless=False)
        assert said.value.code == "SENT_ONCE_NOT_RECORDED"
        assert "most likely never arrived" in str(said.value) and "camera" in str(said.value)

    @pytest.mark.parametrize(("arrived", "busy"), [([None], [False]), ([False], [None])])
    def test_a_printer_that_cannot_be_read_is_not_guessed_at(self, arrived, busy):
        with pytest.raises(PrinterError) as said:
            self._settle(iter(arrived), iter(busy))
        assert said.value.code == "SENT_ONCE_NO_ANSWER" and "camera" in str(said.value)

    def test_a_printer_busy_with_no_record_past_the_watch_is_not_sent_it_again(self):
        with pytest.raises(PrinterError):
            self._settle(iter([False] * 50), iter([True] * 50), watch_s=5.0)


class TestKlipperSaysWhatBecameOfTheCommand:
    """Moonraker records each script the moment it arrives, and Klipper's replies after it."""

    def _printer(self, *, recorded, replies=(), store_fails=False):
        adapter = _moonraker()
        posts: list[str] = []

        def request(method, url, **kwargs):
            if url.endswith("/printer/gcode/script"):
                posts.append(kwargs["params"]["script"])
                if len(posts) == 1:
                    raise ReadTimeout("slow")
                return _ok()
            if url.endswith("/server/gcode_store"):
                if store_fails:
                    raise ReqConnectionError(ProtocolError("Connection aborted.", ConnectionResetError()))
                rows = [{"message": "// earlier", "time": 0.5, "type": "response"}]
                if recorded:
                    rows += [{"message": posts[0], "time": 1.0, "type": "command"},
                             *({"message": r, "time": 2.0, "type": "response"} for r in replies)]
                resp = _ok()
                resp.json.return_value = {"result": {"gcode_store": rows}}
                return resp
            if url.endswith("/printer/objects/query"):
                resp = _ok()
                resp.json.return_value = {"result": {"status": {"toolhead": {"print_time": 10.0, "estimated_print_time": 20.0}}}}
                return resp
            raise AssertionError(url)

        return adapter, posts, request

    def _send(self, adapter, request, lines=("M83", "G1 E50 F150", "M82")):
        with mock.patch.object(adapter._session, "request", side_effect=request), \
                mock.patch.object(moonraker.time, "sleep"), mock.patch("kiln.printers.base.time.sleep"):
            return adapter.send_gcode(list(lines))

    def test_a_script_the_printer_got_and_finished_is_done_and_not_sent_again(self):
        adapter, posts, request = self._printer(recorded=True)
        self._send(adapter, request)
        assert len(posts) == 1

    def test_a_script_the_printer_got_and_refused_says_why(self):
        adapter, posts, request = self._printer(recorded=True, replies=["!! Move out of range: 300.000 0.000 0.000 [0.000]"])
        with pytest.raises(PrinterError) as said:
            self._send(adapter, request)
        assert len(posts) == 1 and "Move out of range" in str(said.value)

    def test_a_push_an_idle_printer_never_got_is_left_for_a_look(self):
        adapter, posts, request = self._printer(recorded=False)
        with pytest.raises(PrinterError) as said:
            self._send(adapter, request)
        assert len(posts) == 1 and said.value.code == "SENT_ONCE_NOT_RECORDED"

    def test_a_temperature_an_idle_printer_never_got_is_set_again(self):
        adapter, posts, request = self._printer(recorded=False)
        self._send(adapter, request, lines=("M104 S210",))
        assert len(posts) == 2 and posts[0] == posts[1]

    def test_two_sends_of_the_same_lines_are_told_apart(self):
        adapter, posts, request = self._printer(recorded=True)
        self._send(adapter, request)
        self._send(adapter, request)
        assert posts[0] != posts[1], "each send carries its own mark, so an earlier one is never mistaken for it"

    @pytest.mark.parametrize("store_fails", [False, True])
    def test_what_kiln_says_says_each_thing_once(self, store_fails):
        adapter, _posts, request = self._printer(recorded=False, store_fails=store_fails)
        with pytest.raises(PrinterError) as said:
            self._send(adapter, request)
        sentences = [x.strip() for x in str(said.value).split(". ") if x.strip()]
        assert len(sentences) == len(set(sentences)), str(said.value)

    def test_a_printer_whose_record_cannot_be_read_is_not_guessed_at(self):
        adapter, posts, request = self._printer(recorded=False, store_fails=True)
        with pytest.raises(PrinterError) as said:
            self._send(adapter, request)
        assert len(posts) == 1 and said.value.code == "SENT_ONCE_NO_ANSWER"


# --- a stop is sent until it is answered --------------------------------------
#
# A stop is safe to repeat and the one command that must reach the printer, so
# the send-once rule above never applies to it: an emergency stop or a cancel
# whose answer was slow or lost is sent again.  Every printer connection that
# judges a resend through ``may_send_again`` is driven through a lost answer to
# its own stop here, found from the code, so a new connection cannot join the
# rule without joining this test.

import pathlib  # noqa: E402

from kiln.printers import base as _base  # noqa: E402


def _route(stop_path: str, *, status: dict[str, Any] | None = None):
    """A printer whose first answer to *stop_path* is lost; everything else answers."""
    stops: list[str] = []

    def request(method, url, **kwargs):
        if url.endswith(stop_path) or (stop_path == "/rr_gcode#M112" and url.endswith("/rr_gcode")
                                       and "M112" in str(kwargs.get("params"))):
            stops.append(method)
            if len(stops) == 1:
                raise ReadTimeout("slow")
            return _ok()
        resp = _ok()
        resp.json.return_value = status or {}
        return resp

    return stops, request


#: For each printer connection: how it is built, its module, the method that
#: stops, the request that carries the stop, and the status a read answers.
STOP_DOORS = [
    pytest.param(_moonraker, moonraker, "emergency_stop", "/printer/emergency_stop", None, id="moonraker-estop"),
    pytest.param(_moonraker, moonraker, "cancel_print", "/printer/print/cancel", None, id="moonraker-cancel"),
    pytest.param(_octoprint, octoprint, "emergency_stop", "/api/printer/command", None, id="octoprint-estop"),
    pytest.param(_octoprint, octoprint, "cancel_print", "/api/job", None, id="octoprint-cancel"),
    pytest.param(_prusalink, prusalink, "emergency_stop", "/api/v1/job/7", {"job": {"id": 7}}, id="prusalink-estop"),
    pytest.param(_prusalink, prusalink, "cancel_print", "/api/v1/job/7", {"job": {"id": 7}}, id="prusalink-cancel"),
    pytest.param(_duet, duet, "emergency_stop", "/rr_gcode#M112", None, id="duet-estop"),
]


@pytest.mark.parametrize(("make", "module", "action", "stop_path", "status"), STOP_DOORS)
def test_a_stop_whose_answer_was_lost_is_sent_again(make, module, action, stop_path, status):
    adapter = make()
    stops, request = _route(stop_path, status=status)
    with mock.patch.object(adapter._session, "request", side_effect=request), \
            mock.patch.object(module.time, "sleep"), mock.patch.object(_base.time, "sleep"):
        result = getattr(adapter, action)()
    assert len(stops) == 2, f"{action} was sent {len(stops)} time(s); a stop with no answer must be sent again"
    assert result.success


def test_every_connection_that_judges_a_resend_has_its_stop_driven_here():
    printers = pathlib.Path(_base.__file__).parent
    judging = {f.stem for f in printers.glob("*.py") if "may_send_again(" in f.read_text(encoding="utf-8")}
    judging.discard("base")
    covered = {p.values[1].__name__.rsplit(".", 1)[-1] for p in STOP_DOORS}
    assert judging <= covered, f"connections whose stop is never driven through a lost answer: {judging - covered}"


def test_outside_a_stop_a_command_that_may_have_arrived_is_still_sent_once():
    assert not _base.may_send_again("POST", ReadTimeout("slow"))
    with _base.sending_a_stop():
        assert _base.may_send_again("POST", ReadTimeout("slow"))
    assert not _base.may_send_again("POST", ReadTimeout("slow"))


def test_every_printer_connection_sends_its_stops_until_answered():
    import importlib
    import pkgutil

    import kiln.printers as pkg

    for info in pkgutil.iter_modules(pkg.__path__):
        with contextlib.suppress(Exception):
            importlib.import_module(f"kiln.printers.{info.name}")

    def concrete(cls):
        for sub in cls.__subclasses__():
            yield sub
            yield from concrete(sub)

    seen = 0
    for cls in set(concrete(_base.PrinterAdapter)):
        if getattr(cls, "__abstractmethods__", None) or not cls.__module__.startswith("kiln."):
            continue  # a stand-in a test defines is not a printer connection Kiln ships
        seen += 1
        for action in ("emergency_stop", "cancel_print"):
            assert getattr(getattr(cls, action), "_kiln_stop_resent", False), f"{cls.__name__}.{action}"
    assert seen >= 5


def test_a_prusalink_stop_it_cannot_confirm_says_what_to_do_and_blames_nothing_it_did_not_see():
    adapter = _prusalink()

    def request(method, url, **kwargs):
        if method == "DELETE":
            raise ReadTimeout("slow")
        resp = _ok()
        resp.json.return_value = {"job": {"id": 7}}  # the print is still running
        return resp

    with mock.patch.object(adapter._session, "request", side_effect=request), \
            mock.patch.object(prusalink.time, "sleep"), mock.patch.object(_base.time, "sleep"), \
            pytest.raises(PrinterError) as said:
        adapter.emergency_stop()
    words = str(said.value)
    assert said.value.code == "STOP_NOT_CONFIRMED"
    assert "power switch" in words and "raw G-code" not in words


def test_a_prusalink_stop_with_nothing_printing_says_so():
    adapter = _prusalink()

    def request(method, url, **kwargs):
        resp = _ok()
        resp.json.return_value = {"printer": {"state": "IDLE"}}
        return resp

    with mock.patch.object(adapter._session, "request", side_effect=request), \
            mock.patch.object(prusalink.time, "sleep"), pytest.raises(PrinterError) as said:
        adapter.emergency_stop()
    assert said.value.code == "NOTHING_TO_STOP" and "power switch" in str(said.value)
