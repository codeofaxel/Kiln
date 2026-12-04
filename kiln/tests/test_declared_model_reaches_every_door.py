"""A ``printer_model`` written in config.yaml reaches every door that reads it.

Each case writes a real ``~/.kiln/config.yaml`` and runs the real CLI
(``kiln doctor``, ``kiln set-model``) and the real adapter factories, with
only the printer's network answered by stand-ins.  The backends covered are
the ones whose adapter takes no model argument, so the model can only reach
them through the shared declaration helper.
"""

from __future__ import annotations

import json

import pytest
import responses
import yaml
from click.testing import CliRunner

from kiln.cli.config import load_printer_config
from kiln.cli.main import _make_adapter, cli
from kiln.printer_backends import PRINTER_TYPES
from kiln.printers.base import PrinterState, PrinterStatus

#: Backends built with no model argument, and the extra entry keys each needs.
_NO_MODEL_ARG_BACKENDS: dict[str, dict[str, str]] = {
    "moonraker": {},
    "octoprint": {"api_key": "KEY"},
    "duet": {},
    "prusalink": {"api_key": "KEY"},
}


def _write_config(home, printer_type: str, *, name: str = "ender5", model: str = "ender5") -> None:
    entry = {"type": printer_type, "host": "http://192.0.2.10:7125/", "printer_model": model}
    entry.update(_NO_MODEL_ARG_BACKENDS.get(printer_type, {}))
    config = {
        "printers": {name: entry},
        "active_printer": name,
        "settings": {"timeout": 30, "retries": 3},
    }
    kiln_dir = home / ".kiln"
    kiln_dir.mkdir(parents=True, exist_ok=True)
    (kiln_dir / "config.yaml").write_text(yaml.safe_dump(config))


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for var in ("KILN_PRINTER_HOST", "KILN_PRINTER_TYPE", "KILN_PRINTER_MODEL"):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


@pytest.fixture()
def offline_printer(monkeypatch):
    """Every adapter reports connected and idle; every other request is refused fast."""

    def _idle(self):
        return PrinterState(connected=True, state=PrinterStatus.IDLE)

    from kiln.printers import DuetAdapter, MoonrakerAdapter, OctoPrintAdapter, PrusaLinkAdapter

    for cls in (MoonrakerAdapter, OctoPrintAdapter, DuetAdapter, PrusaLinkAdapter):
        monkeypatch.setattr(cls, "get_state", _idle)
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    with responses.RequestsMock(assert_all_requests_are_fired=False):
        yield


def _doctor(home) -> dict[str, dict]:
    result = CliRunner().invoke(cli, ["doctor", "--json"])
    payload = json.loads(result.output[result.output.index("{"):])
    return {c["name"]: c for c in payload["checks"]}


class TestTheCliFactory:
    @pytest.mark.parametrize("printer_type", sorted(_NO_MODEL_ARG_BACKENDS))
    def test_config_model_is_the_adapters_declared_model(self, home, printer_type):
        _write_config(home, printer_type)
        adapter = _make_adapter(load_printer_config())
        assert adapter.declared_printer_model() == "ender5"


class TestDoctorReadsTheConfig:
    @pytest.mark.parametrize("printer_type", sorted(_NO_MODEL_ARG_BACKENDS))
    def test_config_line_names_the_active_printer(self, home, offline_printer, printer_type):
        _write_config(home, printer_type)
        checks = _doctor(home)
        assert checks["config"]["detail"] == "printer 'ender5' configured"

    @pytest.mark.parametrize("printer_type", sorted(_NO_MODEL_ARG_BACKENDS))
    def test_model_line_reports_the_declared_model(self, home, offline_printer, printer_type):
        _write_config(home, printer_type)
        check = _doctor(home)["printer_model"]
        assert check["ok"] is True
        assert not check.get("warn")
        assert check["detail"] == "ender5"

    @pytest.mark.parametrize("printer_type", ["moonraker", "octoprint", "duet"])
    def test_homing_line_reads_the_declared_model(self, home, offline_printer, printer_type):
        _write_config(home, printer_type)
        detail = _doctor(home)["homing"]["detail"]
        assert "no printer_model is declared" not in detail
        assert "ender5" in detail

    @pytest.mark.parametrize("printer_type", ["moonraker", "octoprint", "duet"])
    def test_filament_line_reads_the_declared_model(self, home, offline_printer, printer_type):
        _write_config(home, printer_type)
        detail = _doctor(home)["filament_handling"]["detail"]
        assert "no printer_model is declared" not in detail
        assert "ender5" in detail

    def test_active_printer_among_several_is_the_one_named(self, home, offline_printer):
        config = {
            "printers": {
                "voron": {"type": "moonraker", "host": "http://192.0.2.11", "printer_model": "voron_2"},
                "ender5": {"type": "moonraker", "host": "http://192.0.2.12", "printer_model": "ender5"},
            },
            "active_printer": "ender5",
        }
        (home / ".kiln").mkdir(parents=True, exist_ok=True)
        (home / ".kiln" / "config.yaml").write_text(yaml.safe_dump(config))
        checks = _doctor(home)
        assert checks["config"]["detail"] == "printer 'ender5' configured"
        assert checks["printer_model"]["detail"] == "ender5"


class TestSetModelAgreesWithDoctor:
    def test_model_already_set_is_what_doctor_reports(self, home, offline_printer):
        _write_config(home, "moonraker")
        said = CliRunner().invoke(cli, ["set-model", "Creality Ender-5"])
        assert said.exit_code == 0, said.output
        assert "ender5 is already set up as ender5." in said.output
        check = _doctor(home)["printer_model"]
        assert check["detail"] == "ender5"
        assert not check.get("warn")

    def test_a_new_model_set_reaches_doctor(self, home, offline_printer):
        _write_config(home, "moonraker", model="")
        said = CliRunner().invoke(cli, ["set-model", "Creality Ender-5"])
        assert said.exit_code == 0, said.output
        assert _doctor(home)["printer_model"]["detail"] == "ender5"


#: The optional package a backend's adapter needs to be built at all.
_NEEDS_PACKAGE = {"bambu": "paho.mqtt", "usb": "serial"}


def _entry_for(printer_type: str) -> tuple[dict[str, str], str]:
    """A saved entry for *printer_type* with the keys its factory needs, and its model."""
    if printer_type in _NEEDS_PACKAGE:
        pytest.importorskip(_NEEDS_PACKAGE[printer_type])
    model = "bambu_a1" if printer_type == "bambu" else "ender5"
    entry = {"type": printer_type, "host": "http://192.0.2.10:7125/", "printer_model": model}
    entry.update(
        {
            "octoprint": {"api_key": "KEY"},
            "prusalink": {"api_key": "KEY"},
            "bambu": {"host": "192.0.2.10", "access_code": "12345678", "serial": "01P00A000000000"},
            "elegoo": {"host": "192.0.2.10", "mainboard_id": "abc123"},
            "usb": {"host": "/dev/ttyUSB0"},
        }.get(printer_type, {})
    )
    return entry, model


@pytest.fixture()
def no_connect_at_build(monkeypatch, offline_printer):
    """The backends that reach for the machine while being built are built without it."""
    from kiln.printers import CrealityAdapter, SerialPrinterAdapter

    monkeypatch.setattr(CrealityAdapter, "_resolve_moonraker_url", lambda self: self._input_host)
    monkeypatch.setattr(SerialPrinterAdapter, "connect", lambda self: None)


@pytest.mark.usefixtures("no_connect_at_build")
class TestEveryFactoryEveryBackend:
    """Every adapter factory carries the declared model for every backend in the roster."""

    @pytest.mark.parametrize("printer_type", list(PRINTER_TYPES))
    def test_cli_factory(self, printer_type):
        from kiln.community_autofire import resolve_adapter_model

        entry, model = _entry_for(printer_type)
        adapter = _make_adapter(entry)
        assert adapter.declared_printer_model() == model
        assert resolve_adapter_model(adapter) == model

    @pytest.mark.parametrize("printer_type", list(PRINTER_TYPES))
    def test_server_factory(self, printer_type):
        from kiln.community_autofire import resolve_adapter_model
        from kiln.server import _build_adapter_from_config_entry

        entry, model = _entry_for(printer_type)
        adapter = _build_adapter_from_config_entry("ender5", entry)
        assert adapter.declared_printer_model() == model
        assert resolve_adapter_model(adapter) == model


class TestTheServerFactory:
    @pytest.mark.parametrize("printer_type", sorted(_NO_MODEL_ARG_BACKENDS))
    def test_purge_station_lookup_uses_the_declared_model(self, printer_type):
        from kiln.server import _build_adapter_from_config_entry

        entry = {"type": printer_type, "host": "http://192.0.2.10:7125/", "printer_model": "ender5"}
        entry.update(_NO_MODEL_ARG_BACKENDS[printer_type])
        adapter = _build_adapter_from_config_entry("ender5", entry)
        ok, why = adapter._station_supports(adapter.purge_station(), "wipe")
        assert ok is False
        assert "no printer_model is declared" not in why
        assert "ender5" in why


class TestDoctorTally:
    def test_warnings_are_counted_beside_the_passes(self, home, offline_printer):
        _write_config(home, "moonraker", model="")
        result = CliRunner().invoke(cli, ["doctor"])
        tally = next(line for line in result.output.splitlines() if "checks passed" in line)
        warned = sum(1 for line in result.output.splitlines() if line.lstrip().startswith("⚠"))
        assert warned > 0
        assert f"{warned} with a warning" in tally
