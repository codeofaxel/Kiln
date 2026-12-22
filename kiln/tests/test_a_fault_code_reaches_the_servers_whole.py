"""A fault code leaves this computer whole, so Kiln's servers can read it.

The bridge asks for a code's reading on its own, so everything in that ask
passes through the outbound guard.  Written in groups with dashes, a health
code looks like a phone number to the guard (``0003-0007``), and the servers
were asked about ``0500-0100-[a phone number]``.  Here a printer's own report
goes through the real status read, the real bridge, the real guard and the
real request, to a stand-in server that writes down what it was sent.
"""

from __future__ import annotations

import json
import re
from typing import Any
from unittest import mock

import pytest

import kiln._pro_fault_bridge as fault_bridge
import kiln.server as srv
from kiln.outbound_guard import scrub
from kiln.printers.base import describe_notices
from tests.test_served_fault_and_guide import _push, adapter, plain_install  # noqa: F401

SCREEN_CODE = 0x2A008012
#: No storage in the printer: the person is told it as a notice, never a fault.
NOTICE_CODE = "0500-0100-0003-0007"
HEALTH_CODES = {
    "2A00-7000-0002-0008": {"attr": 0x2A007000, "code": 0x00020008},
    "0500-0100-0003-0007": {"attr": 0x05000100, "code": 0x00030007},
    # The dryer's overheating warning rides the same ask.
    "0700-9600-0001-0001": {"attr": 0x07009600, "code": 0x00010001},
}


class _Answer:
    status = 200

    def __init__(self, body: dict[str, Any]) -> None:
        self._body = json.dumps(body).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _Answer:
        return self

    def __exit__(self, *_: Any) -> None:
        return None


@pytest.fixture
def asked(plain_install, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:  # noqa: F811
    """What the stand-in server was sent.  It reads a code the way Kiln's
    servers do: eight or sixteen hex digits once the separators are dropped,
    and nothing for anything else."""
    got: list[dict[str, Any]] = []

    def urlopen(req: Any, timeout: Any = None) -> _Answer:
        body = json.loads(req.data)
        assert req.full_url.endswith("/api/tools/fault_reading")
        got.append(body)
        digits = re.sub(r"[^0-9A-F]", "", body["code"].upper())
        whole = len(digits) in (8, 16) and not re.search(r"[^0-9A-Fa-f_-]", body["code"])
        reading = {"cause": f"Read {digits}.", "fix": "Do this.", "severity": "warning"} if whole else None
        return _Answer({"success": True, "reading": reading, "guide": None})

    monkeypatch.setattr(srv, "_served_bearer", lambda: ("a-sign-in", None))
    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    return got


def test_each_code_a_printer_reports_is_read(asked, adapter):  # noqa: F811
    _push(adapter, gcode_state="pause", print_error=SCREEN_CODE, hms=list(HEALTH_CODES.values()))
    state = adapter.get_state()
    faults = {f["code"]: f for f in state.faults}
    notices = {n["code"]: n for n in state.notices}
    assert set(faults) == {"2A00-8012", *HEALTH_CODES} - {NOTICE_CODE}
    assert set(notices) == {NOTICE_CODE}
    for code, entry in {**faults, **notices}.items():
        assert entry["reading"] == f"Read {code.replace('-', '')}.", code
        assert entry["remedy"] == "Do this.", code
    # The notice reaches the person with its own words and what they mean.
    told = describe_notices(state.notices)
    assert told.startswith(f"{NOTICE_CODE}: ") and "storage" in told
    assert "Read 0500010000030007." in told and "Do this." in told
    assert not [a for a in asked if "[" in a["code"]]


@pytest.mark.parametrize("code", sorted(HEALTH_CODES))
@pytest.mark.parametrize("sep", ["-", "_", " ", ""])
def test_a_health_code_arrives_however_it_was_written(asked, code, sep):
    written = code.replace("-", sep) if sep != " " else code + " 031520"
    assert fault_bridge.decode_fault(written, kind="hms")["cause"] == f"Read {code.replace('-', '')}."
    assert asked == [{"code": code.replace("-", ""), "kind": "hms"}]


def test_another_makes_words_go_as_they_were(asked):
    with mock.patch.object(srv, "_pro_api_call", return_value={"success": True, "reading": None}) as call:
        fault_bridge.served_reading("MCU 'mcu' shutdown: Timer too close", kind="klipper")
        fault_bridge.served_reading("FB2844", kind="creality")
    assert [c.kwargs["code"] for c in call.call_args_list] == ["MCU 'mcu' shutdown: Timer too close", "FB2844"]


def test_the_guard_itself_is_as_strict_as_before():
    """The form that is sent changed, not the guard."""
    assert scrub({"code": "0500-0100-0003-0007"}) == {"code": "0500-0100-[a phone number]"}
    assert "555" not in str(scrub({"code": "call 555-010-4477"}))
