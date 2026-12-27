"""A print Kiln has no file for is refused, and nothing is sent.

A Bambu Lab printer starts from a packaged file and never from raw G-code.
When Kiln does not know which model the printer is, or holds no start of that
printer's own, there is no such file: every door that slices and sends says
why, in the refusal's own words and code, and uploads nothing.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest

from kiln import server
from kiln.printers.bambu_3mf import NoOwnSequenceError, NoPrinterModelError, _select_start_gcode, model_for_print_file
from tests.test_watchdog_attached_to_every_print import (  # noqa: F401 -- fixtures
    _Bench,
    _fresh_process,
    _on_the_server,
    _plugin_tools,
    _ready,
    _sliced,
    model_files,
)


def _which_model() -> None:
    model_for_print_file(None, None)


def _no_start_of_its_own() -> None:
    _select_start_gcode("bambu_p3c", 0.4)


#: What stops the file, the code it is refused with, and what the person is told.
_REFUSALS = [
    pytest.param(_which_model, NoPrinterModelError, "doesn't know which Bambu Lab model", id="which-model"),
    pytest.param(_no_start_of_its_own, NoOwnSequenceError, "no start routine of this printer's own", id="no-start"),
]
_every_refusal = pytest.mark.parametrize("refuse, kind, words", _REFUSALS)


class _Packs(_Bench):
    """A printer whose files Kiln packages, and which cannot be packaged for."""

    def __init__(self, refuse) -> None:
        super().__init__()
        self._refuse = refuse
        self.sent: list[str] = []

    def wrap_gcode_as_3mf(self, gcode_path: str, **_kwargs) -> str:
        self._refuse()
        raise AssertionError("the refusal under test did not refuse")

    def upload_file(self, file_path: str):
        self.sent.append(file_path)
        return super().upload_file(file_path)


@pytest.fixture
def workshop(monkeypatch, model_files):
    def stand_up(refuse) -> tuple[_Packs, str]:
        stl, gcode = model_files
        printer = _Packs(refuse)
        _on_the_server(workshop=printer)
        monkeypatch.setattr("kiln.slicer.slice_file", _sliced(gcode))
        monkeypatch.setattr(server, "preflight_check", _ready)
        return printer, str(stl)

    return stand_up


def _refused(out: dict, printer: _Packs, kind, words: str) -> None:
    assert out.get("success") is False, out
    assert out["error"]["code"] == kind.code, out["error"]
    assert words in out["error"]["message"], out["error"]
    assert printer.sent == [] and printer.started == []


@_every_refusal
def test_slice_and_print(monkeypatch, workshop, refuse, kind, words):
    from kiln.plugins import slicer_tools

    printer, stl = workshop(refuse)
    monkeypatch.setattr(server, "_resolve_slice_profile_context", lambda **kwargs: (None, None))
    monkeypatch.setattr(
        slicer_tools, "_apply_bed_fit_gate",
        lambda path, printer_id, auto_center, material_id=None, bed=None: (path, None, {}),
    )

    out = _plugin_tools(slicer_tools)["slice_and_print"](
        input_path=stl, printer_name="workshop", material="PLA", skip_validation=True,
    )

    _refused(out, printer, kind, words)


@_every_refusal
def test_retry_print_with_fix(monkeypatch, workshop, refuse, kind, words):
    from kiln.plugins import smart_print_tools

    printer, stl = workshop(refuse)
    monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *a, **k: None)
    monkeypatch.setattr(
        "kiln.printability.analyze_printability", mock.Mock(side_effect=RuntimeError("not the subject")),
    )
    monkeypatch.setattr(server, "_map_printer_hint_to_profile_id", lambda *a, **k: None)
    monkeypatch.setattr(server, "_PRINTER_MODEL", None)

    out = _plugin_tools(smart_print_tools)["retry_print_with_fix"](
        model_path=stl, printer_name="workshop", skip_diagnosis=True, skip_validation=True,
    )

    _refused(out, printer, kind, words)


@_every_refusal
def test_the_quick_print_pipeline(workshop, refuse, kind, words):
    from kiln.pipelines import quick_print

    printer, stl = workshop(refuse)

    result = quick_print(model_path=stl, printer_name="workshop", skip_validation=True)

    assert result.success is False, result.message
    upload = next(step for step in result.steps if step.name == "upload")
    assert upload.success is False and words in upload.message, upload.message
    assert printer.sent == [] and printer.started == []


def test_kiln_slice_print_after(monkeypatch, model_files):
    """The terminal's door, with a real Bambu connection whose serial number names no model."""
    from click.testing import CliRunner

    from kiln.cli.main import cli
    from kiln.printers.bambu import BambuAdapter

    stl, gcode = model_files
    printer = BambuAdapter(host="192.0.2.1", access_code="12345678", serial="ZZZ00A000000001", timeout=2)
    sent: list[str] = []
    monkeypatch.setattr(printer, "upload_file", sent.append)
    monkeypatch.setattr(BambuAdapter, "active_filament_color", lambda self: None)
    monkeypatch.setattr("kiln.cli.main._get_adapter_from_ctx", lambda ctx: printer)
    monkeypatch.setattr("kiln.slicer.slice_file", _sliced(gcode))

    done = CliRunner().invoke(cli, ["slice", str(stl), "--print-after", "--skip-validation", "--json"])

    assert done.exit_code == 1, done.output
    error = json.loads(done.output)["error"]
    assert error["code"] == NoPrinterModelError.code, error
    assert "doesn't know which Bambu Lab model" in error["message"], error
    assert sent == []


def test_a_preview_that_could_not_be_drawn_still_costs_no_print(model_files):
    """Only a print with no file of its own is refused: any other trouble while packaging is as before."""
    from kiln.printers.upload_prep import prepare_upload_for_adapter

    _stl, gcode = model_files

    def trouble() -> None:
        raise RuntimeError("no preview")

    assert prepare_upload_for_adapter(_Packs(trouble), str(gcode)) == (str(gcode), False)
