"""A start the printer did not take answers with a code and a plain sentence.

Every door that starts a print publishes one verdict
(:func:`kiln.print_start_verdict.resolve_print_start`).  When that verdict is
``failed`` the door's reply carries an ``error`` block beside
``success: False``: the code the adapter named, else ``PRINTER_DID_NOT_START``
for a job the printer was told to start and did not take, or ``PRINT_NOT_SENT``
for a start Kiln held back before sending anything.  The message is the
printer's own reason in everyday words.

Driven through each start door with a real adapter template that talks to
nothing (the bench every start door's watchdog test uses), and through the
Bambu adapter's own start for the sentence a Bambu printer's error becomes.
"""

from __future__ import annotations

import time
from unittest import mock

import pytest

from kiln import server
from kiln.plain_words import technical_words
from kiln.print_start_verdict import FAILED, resolve_print_start
from kiln.printers.base import PrinterState, PrinterStatus, PrintResult
from tests.test_bambu_adapter import adapter_with_mqtt  # noqa: F401 -- a fixture
from tests.test_watchdog_attached_to_every_print import (  # noqa: F401 -- fixtures
    _Bench,
    _fresh_process,
    _on_the_server,
    _plugin_tools,
    _ready,
    _sliced,
    _tool,
    model_files,
)

#: What the bench says when it turns a job down.
_TURNED_DOWN = "The printer refused the job."
#: The wire codes, as readers of a reply see them.
CODE_PRINTER_DID_NOT_START = "PRINTER_DID_NOT_START"
CODE_NOT_SENT = "PRINT_NOT_SENT"


def _said_the_printer_did_not_start(out: dict) -> None:
    assert out.get("success") is False, out
    error = out.get("error")
    assert isinstance(error, dict), f"no error block: {out}"
    assert error["code"] == CODE_PRINTER_DID_NOT_START, error
    assert _TURNED_DOWN in error["message"], error
    assert technical_words(error["message"]) == [], error["message"]


# ---------------------------------------------------------------------------
# The verdict every door publishes
# ---------------------------------------------------------------------------


class _Idle:
    def get_state(self) -> PrinterState:
        return PrinterState(connected=True, state=PrinterStatus.IDLE)


def test_a_job_the_printer_did_not_take_carries_its_code():
    verdict = resolve_print_start(
        _Idle(), PrintResult(success=False, message=_TURNED_DOWN), sent_at=time.monotonic(), file_name="part.gcode",
    )

    assert verdict.state == FAILED
    assert verdict.error == {"code": CODE_PRINTER_DID_NOT_START, "message": _TURNED_DOWN, "retryable": False}
    assert verdict.to_dict()["error"] == verdict.error


def test_a_start_held_before_sending_keeps_the_code_it_was_held_with():
    from kiln.printers.base import CodedPrintResult

    held = CodedPrintResult(success=False, message="Held.", refused_before_send=True, code="EMERGENCY_STOP_ACTIVE")
    verdict = resolve_print_start(_Idle(), held, sent_at=time.monotonic())

    assert verdict.error["code"] == "EMERGENCY_STOP_ACTIVE"


def test_a_start_held_before_sending_with_no_code_of_its_own_still_carries_one():
    held = PrintResult(success=False, message="Kiln could not read which filaments it uses.", refused_before_send=True)
    verdict = resolve_print_start(_Idle(), held, sent_at=time.monotonic())

    assert verdict.error["code"] == CODE_NOT_SENT


def test_a_start_that_was_not_refused_carries_no_error():
    accepted = resolve_print_start(
        _Idle(), PrintResult(success=True, message="started"), sent_at=time.monotonic(),
    )

    assert accepted.error is None
    assert "error" not in accepted.to_dict()


# ---------------------------------------------------------------------------
# Every start door
# ---------------------------------------------------------------------------


def test_the_start_print_tool():
    _on_the_server(workshop=_Bench(accepts=False))

    _said_the_printer_did_not_start(_tool(server.start_print)(file_name="part.gcode", printer_name="workshop"))


def test_slice_and_print(monkeypatch, model_files):
    from kiln.plugins import slicer_tools

    stl, gcode = model_files
    _on_the_server(workshop=_Bench(accepts=False))
    monkeypatch.setattr(server, "_resolve_slice_profile_context", lambda **kwargs: (None, None))
    monkeypatch.setattr(
        slicer_tools, "_apply_bed_fit_gate",
        lambda path, printer_id, auto_center, material_id=None, bed=None: (path, None, {}),
    )
    monkeypatch.setattr(
        "kiln.slicer_profiles.start_gcode_override_from_printer",
        lambda adapter, printer_id, overrides, **_kw: (None, "declined: bench"),
    )
    monkeypatch.setattr("kiln.slicer.slice_file", _sliced(gcode))
    monkeypatch.setattr(server, "preflight_check", _ready)

    out = _plugin_tools(slicer_tools)["slice_and_print"](
        input_path=str(stl), printer_name="workshop", material="PLA", skip_validation=True,
    )

    _said_the_printer_did_not_start(out)
    assert out["print_start"] == FAILED


def test_retry_print_with_fix(monkeypatch, model_files):
    from kiln.plugins import smart_print_tools

    stl, gcode = model_files
    _on_the_server(workshop=_Bench(accepts=False))
    monkeypatch.setattr("kiln.slicer.slice_file", _sliced(gcode))
    monkeypatch.setattr("kiln.slicer_profiles.resolve_slicer_profile", lambda *a, **k: None)
    monkeypatch.setattr(
        "kiln.printability.analyze_printability", mock.Mock(side_effect=RuntimeError("not the subject")),
    )
    monkeypatch.setattr(server, "_map_printer_hint_to_profile_id", lambda *a, **k: None)
    monkeypatch.setattr(server, "_PRINTER_MODEL", None)
    monkeypatch.setattr(server, "preflight_check", _ready)

    _said_the_printer_did_not_start(
        _plugin_tools(smart_print_tools)["retry_print_with_fix"](
            model_path=str(stl), printer_name="workshop", skip_diagnosis=True, skip_validation=True,
        )
    )


def test_start_monitored_print(monkeypatch):
    from kiln.plugins import monitoring_tools

    _on_the_server(workshop=_Bench(accepts=False))
    monkeypatch.setattr(server, "_first_layer_monitors", {})
    monkeypatch.setattr(server, "preflight_check", _ready)

    _said_the_printer_did_not_start(
        _plugin_tools(monitoring_tools)["start_monitored_print"](file_name="part.gcode", printer_name="workshop")
    )


def test_download_and_upload(monkeypatch, model_files):
    _stl, gcode = model_files
    _on_the_server(workshop=_Bench(accepts=False))

    class _Marketplace:
        name = "myminifactory"
        display_name = "MyMiniFactory"
        supports_download = True

        def download_file(self, file_id: str, dest_dir: str) -> str:
            return str(gcode)

    class _Marketplaces:
        count = 1

        def get(self, name: str) -> _Marketplace:
            return _Marketplace()

    monkeypatch.setattr(server, "_marketplace_registry", _Marketplaces())
    monkeypatch.setattr(server, "_AUTO_PRINT_MARKETPLACE", True)
    monkeypatch.setattr(server, "preflight_check", _ready)

    _said_the_printer_did_not_start(
        _tool(server.download_and_upload)(file_id="7", source="myminifactory", printer_name="workshop")
    )


def test_generate_and_print(monkeypatch, model_files):
    from kiln.generation.base import GenerationJob, GenerationResult, GenerationStatus
    from kiln.plugins import generation_ai_tools

    stl, gcode = model_files
    _on_the_server(workshop=_Bench(accepts=False))

    class _Provider:
        display_name = "bench provider"

        def generate(self, prompt: str, format: str = "stl", style: str | None = None):
            return GenerationJob(id="job-1", provider="bench", prompt=prompt, status=GenerationStatus.SUCCEEDED)

        def download_result(self, job_id: str) -> GenerationResult:
            return GenerationResult(
                job_id=job_id, provider="bench", local_path=str(stl), format="stl",
                file_size_bytes=stl.stat().st_size, prompt="a part",
            )

    monkeypatch.setattr(server, "_get_generation_provider", lambda provider="meshy": _Provider())
    monkeypatch.setattr(
        "kiln.plugins.validation_pipeline_tools.run_full_validation_pipeline",
        lambda path, **kwargs: {"ready_to_print": True, "validated_path": str(stl)},
    )
    monkeypatch.setattr("kiln.printers.bed_fit.resolve_build_volume", lambda printer: None)
    monkeypatch.setattr(server, "_resolve_slice_profile_context", lambda **kwargs: (None, None))
    monkeypatch.setattr("kiln.slicer.slice_file", _sliced(gcode))
    monkeypatch.setattr(server, "_AUTO_PRINT_GENERATED", True)
    monkeypatch.setattr(server, "preflight_check", _ready)

    _said_the_printer_did_not_start(
        _plugin_tools(generation_ai_tools)["generate_and_print"](
            prompt="a part", provider="bench", printer_name="workshop",
        )
    )


def test_the_quick_print_pipeline(monkeypatch, model_files):
    from kiln.pipelines import quick_print

    stl, gcode = model_files
    _on_the_server(workshop=_Bench(accepts=False))
    monkeypatch.setattr("kiln.slicer.slice_file", _sliced(gcode))

    result = quick_print(model_path=str(stl), printer_name="workshop", skip_validation=True)

    assert result.success is False, result.message
    started = next(step for step in result.steps if step.name == "start_print")
    assert started.data["code"] == CODE_PRINTER_DID_NOT_START
    assert _TURNED_DOWN in started.message


# ---------------------------------------------------------------------------
# A Bambu printer's own error, in a person's words
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("error_code, shown", [(0x05008010, "0500-8010"), (12345678, "00BC-614E")])
def test_a_bambu_printer_s_error_is_said_as_its_screen_shows_it(
    monkeypatch, tmp_path, adapter_with_mqtt, error_code, shown,
):
    from kiln.printers.bambu import BambuAdapter

    monkeypatch.setenv("KILN_BAMBU_TLS_PIN_FILE", str(tmp_path / "pins.json"))
    # The printer's copy is not read back here: the subject is what the
    # printer said after the start command.
    monkeypatch.setattr(BambuAdapter, "read_print_file", lambda self, file_name: None)
    adapter_with_mqtt._last_status = {"gcode_state": "idle", "print_error": error_code}

    with mock.patch("kiln.printers.bambu.time.sleep"):
        result = adapter_with_mqtt.start_print("model.gcode.3mf")

    assert result.success is False
    said = result.message
    assert said.startswith("Kiln sent the print to the printer, and the printer didn't start it"), said
    assert f"error {shown}" in said, said
    assert said.endswith("Look at the printer's screen, clear the message there, then start the print again."), said
    for raw in (str(error_code), "hex", "Wiki", "LCD", "model.gcode.3mf"):
        assert raw not in said, raw
    assert technical_words(said) == [], said
