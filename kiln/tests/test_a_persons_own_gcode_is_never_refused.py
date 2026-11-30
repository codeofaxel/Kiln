"""A person's own G-code is never refused for a missing preview or weight.

A file from another slicer (here Cura's shape: no picture, no weight, no
material named) is sent to a Klipper printer as a copy with a preview drawn
from its own moves.  Its filament weight comes from Kiln's servers, and only
when the material is known: never guessed, never waited on, and when there is
none the one line says why.  The moves are never changed.
"""

from __future__ import annotations

import io
import time
from pathlib import Path
from typing import Any

import pytest

from kiln import _pro_file_weight_bridge as bridge
from kiln.printers import gcode_complete
from kiln.printers.base import (
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterState,
    PrintResult,
    UploadResult,
)

CURA = (
    ";FLAVOR:Marlin\n"
    ";TIME:620\n"
    ";Filament used: 0.5m\n"
    ";Layer height: 0.2\n"
    ";Generated with Cura_SteamEngine 5.7.0\n"
    "M140 S60\nM104 S205\nM190 S60\nM109 S205\nG28\nM83\n"
    ";LAYER:0\n"
    + "".join(f"G1 X{10 + i} Y{10 + i} Z0.2 E1.5 F1800\n" for i in range(40))
    + "M104 S0\nM140 S0\nM84\n"
)


def _png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (400, 300), (30, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


class _Klipper(PrinterAdapter):
    """A Klipper printer behind Moonraker, as the upload door sees it."""

    def __init__(self) -> None:
        self.uploaded: list[str] = []
        self.set_safety_profile("kilntest_open")

    @property
    def name(self) -> str:
        return "moonraker"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return PrinterCapabilities()

    def declared_printer_model(self) -> str | None:
        return "kilntest_open"

    def upload_file(self, file_path: str) -> UploadResult:
        self.uploaded.append(file_path)
        return UploadResult(success=True, file_name=Path(file_path).name, message="Uploaded.")

    def _start_print_impl(self, file_name: str, **kwargs: Any) -> PrintResult:
        return PrintResult(success=True, message="started")

    def get_state(self) -> PrinterState:
        return PrinterState(connected=True)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def list_files(self) -> list:
        return []

    def delete_file(self, file_name: str) -> bool:
        return True

    def cancel_print(self) -> PrintResult:
        return PrintResult(success=True, message="ok")

    def pause_print(self) -> PrintResult:
        return PrintResult(success=True, message="ok")

    def _resume_print_impl(self) -> PrintResult:
        return PrintResult(success=True, message="ok")

    def emergency_stop(self) -> PrintResult:
        return PrintResult(success=True, message="ok")

    def send_gcode(self, command: str) -> str:
        return "ok"

    def set_tool_temp(self, celsius: float, tool: int = 0) -> bool:
        return True

    def set_bed_temp(self, celsius: float) -> bool:
        return True

    def _load_filament_impl(self, plan):
        raise NotImplementedError

    def _unload_filament_impl(self, plan):
        raise NotImplementedError

    def _purge_filament_impl(self, plan):
        raise NotImplementedError


@pytest.fixture(autouse=True)
def _setting(monkeypatch):
    monkeypatch.setattr(gcode_complete, "_render_preview", lambda *_a, **_k: _png())
    monkeypatch.setattr(bridge, "_service_down_until", 0.0)
    monkeypatch.setattr("kiln.slicer_filament.loaded_filament_type", lambda _adapter: None)


@pytest.fixture
def asked(monkeypatch) -> list[dict[str, Any]]:
    """Kiln's servers stood in: every weight ask is recorded and answered."""
    import kiln.server as srv

    calls: list[dict[str, Any]] = []

    def answer(tool_name, _timeout=None, _asked_by_user=True, _feature=None, **kwargs):
        calls.append({"tool": tool_name, "timeout": _timeout, **kwargs})
        return {"success": True, "known": True, "grams": [3.72], "basis": "the filament named"}

    monkeypatch.setattr(srv, "_pro_api_call", answer)
    return calls


def _file(tmp_path: Path, text: str = CURA) -> str:
    path = tmp_path / "bracket.gcode"
    path.write_text(text, encoding="utf-8")
    return str(path)


def _moves(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith(";")]


def test_a_cura_file_with_no_material_is_sent_with_a_preview_and_no_weight(tmp_path, asked):
    printer = _Klipper()
    path = _file(tmp_path)
    result = printer.upload_file(path)
    assert result.success
    (sent,) = printer.uploaded
    text = Path(sent).read_text(encoding="utf-8")
    assert gcode_complete.gcode_thumbnails(text)
    assert gcode_complete.declared_grams(text) == 0
    assert asked == [], "no material known: nothing is asked and nothing is guessed"
    assert "doesn't know which filament" in result.message


def test_the_moves_are_byte_identical(tmp_path, asked):
    printer = _Klipper()
    printer.upload_file(_file(tmp_path))
    assert _moves(Path(printer.uploaded[0]).read_text(encoding="utf-8")) == _moves(CURA)
    assert Path(tmp_path / "bracket.gcode").read_text(encoding="utf-8") == CURA


def test_a_known_material_gains_the_weight_kilns_servers_give(tmp_path, asked, monkeypatch):
    monkeypatch.setattr("kiln.slicer_filament.loaded_filament_type", lambda _adapter: "PETG")
    printer = _Klipper()
    result = printer.upload_file(_file(tmp_path))
    text = Path(printer.uploaded[0]).read_text(encoding="utf-8")
    assert gcode_complete.declared_grams(text) == pytest.approx(3.72)
    assert ";Filament weight = [3.72]" in text, "Moonraker reads a Cura file's weight from this line"
    assert result.message == "Uploaded."
    (ask,) = asked
    assert ask["tool"] == "weigh_print_file" and ask["timeout"] == bridge.TIMEOUT_S
    assert set(ask) == {"tool", "timeout", "lengths_mm", "diameter_mm", "material", "brand"}
    assert ask["material"] == ["PETG"] and ask["diameter_mm"] == 1.75
    assert all(isinstance(v, float) for v in ask["lengths_mm"])


def test_a_material_the_file_names_is_used(tmp_path, asked):
    named = CURA.replace(";FLAVOR:Marlin\n", ";FLAVOR:Marlin\n;MATERIAL:PLA\n")
    printer = _Klipper()
    printer.upload_file(_file(tmp_path, named))
    assert asked and asked[0]["material"] == ["PLA"]


def test_signed_out_the_file_is_sent_and_the_line_says_what_an_account_adds(tmp_path, monkeypatch):
    import kiln.server as srv

    monkeypatch.setattr("kiln.slicer_filament.loaded_filament_type", lambda _adapter: "PETG")
    monkeypatch.setattr(srv, "_pro_api_call", lambda *_a, **_k: {
        "success": False, "code": "ACCOUNT_REQUIRED", "error": "Sign in.",
    })
    printer = _Klipper()
    result = printer.upload_file(_file(tmp_path))
    assert result.success and printer.uploaded
    assert "free Kiln account adds an accurate weight" in result.message
    assert gcode_complete.declared_grams(Path(printer.uploaded[0]).read_text(encoding="utf-8")) == 0


def test_a_server_that_does_not_answer_never_holds_up_the_upload(tmp_path, monkeypatch):
    import kiln.server as srv

    calls: list[str] = []

    def silent(*_a, **_k):
        calls.append("asked")
        raise TimeoutError("timed out")

    monkeypatch.setattr("kiln.slicer_filament.loaded_filament_type", lambda _adapter: "PETG")
    monkeypatch.setattr(srv, "_pro_api_call", silent)
    printer = _Klipper()
    started = time.monotonic()
    first = printer.upload_file(_file(tmp_path))
    second = printer.upload_file(_file(tmp_path / ".." / tmp_path.name))
    assert time.monotonic() - started < bridge.TIMEOUT_S
    assert first.success and second.success and len(printer.uploaded) == 2
    assert calls == ["asked"], "after no answer, the next upload does not ask again"
    assert "weight" in first.message


def test_a_weight_the_slicer_wrote_is_kept_and_nothing_is_asked(tmp_path, asked, monkeypatch):
    monkeypatch.setattr("kiln.slicer_filament.loaded_filament_type", lambda _adapter: "PETG")
    weighed = CURA.replace(";Filament used: 0.5m\n", ";Filament used: 0.5m\n; total filament used [g] = 5.00\n")
    printer = _Klipper()
    printer.upload_file(_file(tmp_path, weighed))
    text = Path(printer.uploaded[0]).read_text(encoding="utf-8")
    assert gcode_complete.declared_grams(text) == pytest.approx(5.0)
    assert gcode_complete.gcode_thumbnails(text) and asked == []


def test_past_the_days_allowance_the_file_goes_and_the_line_says_when_it_resets(tmp_path, monkeypatch):
    import kiln.server as srv

    why = ("today's 10 weighings of files from other slicers are used; they start again at midnight UTC. "
           "Kiln Pro weighs 30 a day (https://kiln3d.com/pricing)")
    monkeypatch.setattr("kiln.slicer_filament.loaded_filament_type", lambda _adapter: "PETG")
    monkeypatch.setattr(srv, "_pro_api_call", lambda *_a, **_k: {
        "success": True, "known": False, "code": "DAILY_ALLOWANCE_USED", "why": why,
    })
    printer = _Klipper()
    result = printer.upload_file(_file(tmp_path))
    assert result.success and printer.uploaded
    assert "midnight UTC" in result.message and result.message.count("kiln3d.com") == 1


def test_the_material_kiln_was_told_is_loaded_is_used(tmp_path, asked, monkeypatch):
    from types import SimpleNamespace

    import kiln.server as srv

    monkeypatch.setattr("kiln.printers.kit_bed.config_name_of", lambda _adapter: "garage")
    monkeypatch.setattr(srv, "_get_material_tracker", lambda: SimpleNamespace(
        get_material=lambda name, tool_index=0: SimpleNamespace(material_type="PETG") if name == "garage" else None,
    ))
    printer = _Klipper()
    printer.upload_file(_file(tmp_path))
    assert asked and asked[0]["material"] == ["PETG"]
