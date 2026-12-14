"""A printer's code or serial is taken as the person typed it.

An AI app may send an all-digit access code as a number, and a pasted code
often carries a space or a line break.  Either way the printer is set up with
the code itself: a number sent for a text parameter is read as its digits, and
the spaces around a code or a serial are dropped before it is used or saved.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from pydantic import BaseModel

from kiln.tool_args import coerce_tool_arguments


class _Args(BaseModel):
    name: str
    api_key: str | None = None
    serial: str | None = None
    baudrate: int | None = None
    verify_ssl: bool = True
    either: str | int | None = None


def test_a_whole_number_for_a_text_parameter_is_read_as_its_digits():
    out = coerce_tool_arguments(_Args, {"name": 7, "api_key": 12345678, "serial": 20240001})
    assert out == {"name": "7", "api_key": "12345678", "serial": "20240001"}


def test_a_number_stays_a_number_wherever_a_number_is_accepted():
    out = coerce_tool_arguments(_Args, {"name": "p", "baudrate": 250000, "either": 5})
    assert out["baudrate"] == 250000 and out["either"] == 5


def test_a_yes_or_no_or_a_fraction_is_never_read_as_text():
    sent = {"name": "p", "api_key": True, "serial": 1.5}
    assert coerce_tool_arguments(_Args, sent) == sent


class _Recorded:
    """Stands in for the Bambu connection: keeps what each was built with."""

    built: list[dict[str, Any]] = []

    def __new__(cls, **kwargs: Any) -> Any:
        from kiln.printers.bambu import BambuAdapter

        cls.built.append(kwargs)
        return BambuAdapter(**kwargs)


@pytest.fixture
def setup(monkeypatch, tmp_path):
    """``register_printer`` through the live tool door, for a Bambu printer
    whose address answers, saving to a config file of the test's own."""
    import requests

    from kiln import server

    config = tmp_path / "config.yaml"
    _Recorded.built = []
    monkeypatch.setattr(server, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr("kiln.cli.config.get_config_path", lambda: config)
    monkeypatch.setattr(requests, "head", lambda *_a, **_k: object())
    monkeypatch.setattr(server, "read_machine_identity_bounded", lambda _read: None)
    if server.BambuAdapter is None:
        pytest.skip("the Bambu connection needs paho-mqtt")
    monkeypatch.setattr(server, "BambuAdapter", _Recorded)

    def call(**given: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        arguments = {
            "name": "workshop-p1s", "printer_type": "bambu", "host": "192.0.2.44",
            "printer_model": "p1s", "verify_connection": False, **given,
        }
        with patch.object(server, "_terms_gate_blocks", lambda _n: False):
            reply = asyncio.run(server.mcp._tool_manager.call_tool("register_printer", arguments, convert_result=False))
        saved = (yaml.safe_load(config.read_text()) if config.exists() else {}) or {}
        return reply, (saved.get("printers") or {}).get("workshop-p1s") or {}

    return call


def test_an_all_digit_access_code_sent_as_a_number_sets_the_printer_up(setup):
    reply, saved = setup(api_key=12345678, serial="01P00A123456789")
    assert reply.get("success") is True, reply
    assert _Recorded.built[-1]["access_code"] == "12345678"
    assert saved["access_code"] == "12345678"


def test_the_spaces_around_a_pasted_code_and_serial_are_dropped(setup):
    reply, saved = setup(api_key=" 12345678\n", serial="  01P00A123456789 ")
    assert reply.get("success") is True, reply
    built = _Recorded.built[-1]
    assert (built["access_code"], built["serial"]) == ("12345678", "01P00A123456789")
    assert (saved["access_code"], saved["serial"]) == ("12345678", "01P00A123456789")


def test_a_code_that_is_only_spaces_is_asked_for_like_a_missing_one(setup):
    reply, saved = setup(api_key="   ", serial="01P00A123456789")
    assert reply.get("success") is False and not saved
    assert "access code" in reply["error"]["message"]


def test_the_printer_itself_is_given_the_code_without_the_spaces_around_it():
    from kiln.printers.bambu import BambuAdapter

    if BambuAdapter is None:
        pytest.skip("the Bambu connection needs paho-mqtt")
    printer = BambuAdapter(host="192.0.2.44", access_code=" 12345678 ", serial=" 01P00A123456789\n")
    assert printer._access_code == "12345678" and printer._serial == "01P00A123456789"
    assert printer._topic_report == "device/01P00A123456789/report"


def test_a_saved_printer_never_keeps_the_spaces_around_its_code(tmp_path):
    from kiln.cli.config import save_printer

    config = tmp_path / "config.yaml"
    save_printer(
        "workshop-p1s", "bambu", "192.0.2.44", access_code="12345678 ", serial=" 01P00A123456789",
        printer_model="p1s", config_path=config, probe=False,
    )
    saved = yaml.safe_load(config.read_text())["printers"]["workshop-p1s"]
    assert (saved["access_code"], saved["serial"]) == ("12345678", "01P00A123456789")
