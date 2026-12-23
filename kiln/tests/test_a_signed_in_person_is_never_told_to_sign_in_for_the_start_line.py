"""The start line points at a sign-in only where a sign-in is what is missing.

Every Bambu start and every early monitor report says what the printer's own
start sequence looks like.  Without a reading for the model they say the one
generic line, whose last sentence offers the reading "free with a Kiln
sign-in".  Pinned here, from a sign-in file on disk to the sentence a person
reads, with only the network and kiln-pro stood in for:

* an install that holds a sign-in never reads that sentence when its model has
  no reading, from Kiln's servers or from kiln-pro beside it, when no model is
  declared, or when nothing was asked;
* an install with no sign-in reads it;
* a reading that could not be asked for says why instead.
"""

from __future__ import annotations

import base64
import json
import socket
import sys
import time
import urllib.error
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from kiln import start_narrative as narrative
from kiln.print_start_verdict import resolve_print_start
from kiln.printers.base import PrinterState, PrinterStatus, PrintResult

OFFER = " Kiln's stage-by-stage reading for this model is free with a Kiln sign-in."
START = narrative.GENERIC_BAMBU_START.removesuffix(OFFER)
STAGE = narrative.GENERIC_BAMBU_START_STAGE_LINE.removesuffix(OFFER)
CANNOT = " Kiln can't get this model's stage-by-stage reading right now "

#: What Kiln's servers answer for a model they have no start reading for.
NO_READING = {
    "success": True, "printer_model": "bambu_p3c", "known": False, "verified": False,
    "stages": [], "cancel": None, "cancel_verified": False, "stage_reading": None,
}


class _Bambu:
    name = "bambu"

    def __init__(self, model: str = "bambu_p3c") -> None:
        self._printer_model = model

    def get_state(self) -> PrinterState:
        return PrinterState(connected=True, state=PrinterStatus.PRINTING)


class _Install:
    """One computer: its sign-in file, and what Kiln's servers do."""

    def __init__(self, home: Any) -> None:
        self._file = home / ".kiln" / "auth_tokens.json"
        #: How many times Kiln's servers were asked for a start reading.
        self.asked = 0
        self.wire: Any = NO_READING

    def signs_in(self, **more: Any) -> None:
        claims = base64.urlsafe_b64encode(json.dumps({"sub": "a-person", "exp": time.time() + 3600}).encode()).decode()
        self._file.parent.mkdir(parents=True, exist_ok=True)
        self._file.write_text(json.dumps({
            "access_token": f"e30.{claims.rstrip('=')}.sig", "refresh_token": "r", "email": "a@example.com", **more,
        }))

    def loses_its_sign_in(self) -> None:
        """Kiln's servers refused to renew it, for good."""
        self.signs_in(refresh_token="", refresh_rejected_at="earlier")

    def urlopen(self, request: Any, *_a: Any, **_kw: Any) -> Any:
        self.asked += str(getattr(request, "full_url", request)).endswith(f"/{narrative.WIRE_TOOL}")
        if isinstance(self.wire, Exception):
            raise self.wire
        body = mock.MagicMock(status=200)
        body.read.return_value = json.dumps(self.wire).encode()
        body.__enter__.return_value = body
        return body


@pytest.fixture
def install(tmp_path, monkeypatch) -> _Install:
    """A plain install: no kiln-pro here, and Kiln's servers one stub away."""
    here = _Install(tmp_path)
    monkeypatch.setenv("KILN_AUTH_HOME", str(tmp_path))
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    monkeypatch.setitem(sys.modules, "kiln_pro.bridge", None)
    monkeypatch.setattr("urllib.request.urlopen", here.urlopen)
    return here


@pytest.fixture
def pro_beside(install, monkeypatch) -> _Install:
    """The same computer with kiln-pro importable beside Kiln."""
    nothing = SimpleNamespace(
        start_stages_block=lambda model: {"known": False, "stages": [], "cancel": None},
        start_stage_reading=lambda model, nozzle_target_c: None,
    )
    bridge = SimpleNamespace(pro_features=SimpleNamespace(is_available=lambda _f: True, device_intelligence=nothing))
    monkeypatch.setitem(sys.modules, "kiln_pro", mock.MagicMock())
    monkeypatch.setitem(sys.modules, "kiln_pro.bridge", bridge)
    return install


def _start_reply(adapter: _Bambu) -> str:
    """The line in the answer every start door gives."""
    started = PrintResult(success=True, message="Started.")
    [line] = resolve_print_start(adapter, started, sent_at=time.monotonic(), file_name="a.3mf").to_dict()["what_you_will_see"]
    return line


def _report_line(adapter: _Bambu, target: float | None = 220.0) -> str | None:
    """The line the monitor report carries at layer 0."""
    return narrative.start_stage_line(adapter, nozzle_target_c=target, layer=0)


@pytest.mark.parametrize("where", ["install", "pro_beside"])
def test_a_model_with_no_reading_points_only_a_stranger_at_a_sign_in(where, request) -> None:
    here = request.getfixturevalue(where)
    stranger = (_start_reply(_Bambu()), _report_line(_Bambu()))
    here.signs_in()
    member = (_start_reply(_Bambu()), _report_line(_Bambu()))
    assert member == (START, STAGE)
    assert stranger == (START + OFFER, STAGE + OFFER)
    assert here.asked == (2 if where == "install" else 0), "the sign-in is read from this computer, never asked for"


@pytest.mark.parametrize("where", ["install", "pro_beside"])
def test_nothing_asked_is_no_reason_to_sign_in_again(where, request) -> None:
    here = request.getfixturevalue(where)
    here.signs_in()
    assert _start_reply(_Bambu(model="")) == START
    assert _report_line(_Bambu(model="")) == STAGE
    assert _report_line(_Bambu(), target=None) == STAGE
    assert here.asked == 0


def test_a_sign_in_that_ran_out_gains_nothing_where_there_is_no_reading(pro_beside) -> None:
    pro_beside.loses_its_sign_in()
    assert (_start_reply(_Bambu()), _report_line(_Bambu())) == (START, STAGE)


@pytest.mark.parametrize("wire, why", [
    (urllib.error.URLError(socket.gaierror(8, "no such host")),
     "(this computer is offline); reconnect to the internet and try again."),
    (urllib.error.URLError(ConnectionRefusedError(61, "refused")),
     "(Kiln's servers didn't answer); wait a minute and try again."),
    ({"success": False, "code": "NOT_ALLOWED", "error": "This account is on hold."},
     "(Kiln's servers said no: This account is on hold)."),
])
def test_a_reading_that_could_not_be_asked_for_says_why(install, wire, why) -> None:
    """One start, read twice: the servers have no reading, then cannot be
    asked at the nozzle's next temperature."""
    install.signs_in()
    assert _report_line(_Bambu(), target=140.0) == STAGE
    install.wire = wire
    assert _report_line(_Bambu(), target=220.0) == STAGE + CANNOT + why


def test_a_sign_in_the_servers_ended_is_pointed_back_at_signing_in(install) -> None:
    install.signs_in()
    assert _report_line(_Bambu(), target=140.0) == STAGE
    install.loses_its_sign_in()
    assert _report_line(_Bambu(), target=220.0) == STAGE + OFFER
