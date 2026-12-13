"""A relayed call that fails on the person's computer answers in plain words.

The web shows the block's ``message`` to a person, so it is a sentence they
can act on, never Python's text.  The technical text rides in ``detail``, and
``kind`` names what failed as an identifier from Kiln's code, never text a
person, a file or a printer named.  A released server reads only
``message`` and ``tool``, so both stay.
"""

from __future__ import annotations

from kiln.bridge_client import UNKNOWN_KIND, handle_relay_request, relayed_kind
from kiln.plain_words import technical_words
from kiln.printers.base import PrinterError


def _failing(exc):
    def call_tool(name, args):
        raise exc

    return call_tool


def _never_fetch(token):
    raise AssertionError("no download for this call")


def _error_of(tool, exc, *, args=None, fetch=_never_fetch):
    resp = handle_relay_request(
        {"request_id": "r1", "tool_name": tool, "args": args or {}},
        call_tool=_failing(exc),
        fetch_artifact=fetch,
    )
    assert resp["ok"] is False and resp["request_id"] == "r1"
    return resp["error"]


def test_a_crash_in_a_print_is_said_in_plain_words_with_its_kind_and_detail():
    error = _error_of(
        "slice_and_print", KeyError("bed_size"),
        args={"cloud_artifact_token": "tok"}, fetch=lambda token: "/tmp/kiln-relay-x/model.stl",
    )
    message = error["message"]
    assert technical_words(message) == [], message
    assert "KeyError" not in message and "bed_size" not in message
    # A print that crashed may have started: the sentence says where to look.
    assert "printer" in message.lower() and "started" in message
    assert error["detail"].startswith("KeyError") and "bed_size" in error["detail"]
    assert error["kind"] == "KeyError"
    assert error["tool"] == "slice_and_print"


def test_a_failure_before_the_tool_ran_says_nothing_reached_the_printer():
    def fetch(token):
        raise ConnectionResetError(54, "Connection reset by peer")

    error = _error_of(
        "slice_and_print", AssertionError("the tool must not run"),
        args={"cloud_artifact_token": "tok"}, fetch=fetch,
    )
    assert technical_words(error["message"]) == [], error["message"]
    assert "Nothing was sent to the printer." in error["message"]
    assert "Errno" not in error["message"] and "Errno" in error["detail"]
    assert error["kind"] == "ConnectionResetError"


def test_kilns_own_failure_keeps_its_words_and_names_its_own_code():
    said = "The printer did not answer. Check that it is on."
    error = _error_of("pause_print", PrinterError(said, code="PRINTER_OFFLINE"))
    assert error["message"] == said
    assert error["kind"] == "PRINTER_OFFLINE"


def test_kind_is_only_ever_an_identifier():
    # A code that is not an identifier is never sent: the class name is.
    assert relayed_kind(PrinterError("x", code="/Users/someone/part.stl")) == "PrinterError"
    assert relayed_kind(PrinterError("x", code="Office Printer")) == "PrinterError"
    assert relayed_kind(PrinterError("x", code="A" * 49)) == "PrinterError"
    assert relayed_kind(PrinterError("x", code="BAD\n")) == "PrinterError"

    class _Odd(Exception):
        pass

    _Odd.__name__ = "not an identifier"
    assert relayed_kind(_Odd("x")) == UNKNOWN_KIND


def test_an_address_in_the_failure_never_leaves_this_computer():
    error = _error_of("printer_status", OSError(f"cannot reach 192.168.1.40 on {'/dev/ttyUSB0'}"))
    for text in (error["message"], error["detail"]):
        assert "192.168.1.40" not in text and "/dev/ttyUSB0" not in text
