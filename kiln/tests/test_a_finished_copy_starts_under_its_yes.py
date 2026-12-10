"""A person's own G-code that Kiln finishes on its way to the printer starts under the yes given for it.

A file with no preview picture for the printer's screen goes to the printer as
a finished copy: only comment lines are added, every move is unchanged.  The
preview and the yes were given for the person's own file, and the start is
usually a later call than the upload.  The start must be covered by them, and
nothing else under the same name may be.

These walk the journey on the real upload and start steps every door uses,
with the real preview token and the real start gate: upload, approve, start,
each in its own call (as separate tool calls are), on a printer that hands
its files back and on one that cannot.
"""

from __future__ import annotations

import contextvars
import hashlib
import io
import os
from pathlib import Path
from typing import Any

import pytest

from kiln import approved_bytes, monitor_twin, print_signoff, resume_provenance
from kiln.printers import gcode_complete
from kiln.printers.base import (
    JobProgress,
    PrinterAdapter,
    PrinterCapabilities,
    PrinterFile,
    PrinterState,
    PrinterStatus,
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


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Klipper(PrinterAdapter):
    """A Klipper printer behind Moonraker that keeps what it is sent."""

    reads_back = True

    def __init__(self) -> None:
        self.held: dict[str, bytes] = {}
        self.started: list[str] = []
        self._kiln_registered_name = "garage"
        self.set_safety_profile("kilntest_open")
        print_signoff.require_signoff(self)

    @property
    def name(self) -> str:
        return "moonraker"

    @property
    def capabilities(self) -> PrinterCapabilities:
        return PrinterCapabilities()

    def declared_printer_model(self) -> str | None:
        return "kilntest_open"

    def upload_file(self, file_path: str) -> UploadResult:
        name = Path(file_path).name
        self.held[name] = Path(file_path).read_bytes()
        return UploadResult(success=True, file_name=name, message="Uploaded.")

    def read_print_file(self, file_name: str) -> bytes | None:
        return self.held.get(os.path.basename(file_name)) if self.reads_back else None

    def list_files(self) -> list[PrinterFile]:
        return [PrinterFile(name=n, path=n, size_bytes=len(b)) for n, b in self.held.items()]

    def _start_print_impl(self, file_name: str, **kwargs: Any) -> PrintResult:
        self.started.append(file_name)
        return PrintResult(success=True, message="started")

    def get_state(self) -> PrinterState:
        return PrinterState(state=PrinterStatus.IDLE, connected=True)

    def get_job(self) -> JobProgress:
        return JobProgress()

    def delete_file(self, file_name: str) -> bool:
        return self.held.pop(os.path.basename(file_name), None) is not None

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


class _USBPrinter(_Klipper):
    """The same printer with no way to hand a file back."""

    reads_back = False


def _printer_of(family: str, *, reads_back: bool) -> _Klipper:
    """A printer of *family* (the way Kiln finishes a file for its screen)."""
    kind = type(f"_{family.title()}Printer", (_Klipper,), {
        "name": property(lambda self: family), "reads_back": reads_back,
    })
    return kind()


#: Every kind of printer Kiln finishes a file for, from the code.
_FAMILIES = sorted(set(gcode_complete._CLASS_FAMILIES.values()))


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    import kiln.preview_gate as pg
    import kiln.server as srv
    from kiln import _pro_file_weight_bridge as weight_bridge
    from kiln.printers import print_gate

    from kiln import output_paths

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
    monkeypatch.setattr(monitor_twin, "_TWIN_DIR", tmp_path / "twin")
    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", tmp_path / "twin" / "slices.json")
    monkeypatch.setattr(monitor_twin, "_FINISHED_FILE", tmp_path / "twin" / "finished.json", raising=False)
    (tmp_path / "outputs").mkdir()
    monkeypatch.setattr(output_paths, "kiln_temp_dir", lambda: str(tmp_path / "outputs"))
    monkeypatch.setattr(gcode_complete, "_render_preview", lambda *_a, **_k: _png())
    monkeypatch.setattr(weight_bridge, "_service_down_until", 0.0)
    monkeypatch.setattr("kiln.slicer_filament.loaded_filament_type", lambda _adapter: None)
    monkeypatch.setattr(print_gate, "_unknown_bed_verdict", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "_check_auth", lambda *_a, **_k: None)
    # Kiln's servers are never reached: a weight asked for is said as unknown.
    monkeypatch.setattr(srv, "_pro_api_call", lambda *_a, **_k: {"success": True, "known": False})
    monkeypatch.setattr(pg, "_gate", pg.PreviewGate())
    print_signoff._reset_for_tests()
    with resume_provenance._lock:
        resume_provenance._sent.clear()
    yield
    print_signoff._reset_for_tests()
    with resume_provenance._lock:
        resume_provenance._sent.clear()


def _own_call(fn, *args, **kwargs):
    """Run *fn* as one tool call runs: in a context of its own, so nothing a
    call keeps for itself reaches the next."""
    return contextvars.copy_context().run(fn, *args, **kwargs)


def _approve_and_start(printer: _Klipper, original: Path, name: str) -> PrintResult:
    """The start call: the preview token for the person's own file, the yes
    for it, the start gate, then the start on the printer."""
    import kiln.server as srv
    from kiln import preview_evidence
    from kiln.print_consent import PrintConsent, reset_consent, set_consent

    preview_evidence._reset_for_tests()
    preview_evidence.record("stage", str(original), via="panel_fetch")
    token = srv.issue_preview_token(str(original), door="stage")["token"]
    reset = set_consent(PrintConsent(
        tool="start_print", file_name=name, printer_name="garage", file_sha256=_sha(original.read_bytes()),
    ))
    try:
        assert srv._preview_gate_error("start_print", name, token, printer_name="garage") is None
    finally:
        reset_consent(reset)
        preview_evidence._reset_for_tests()
    clearance = print_signoff.current()
    assert clearance is not None and approved_bytes.same(clearance.yes_sha256, _sha(original.read_bytes()))
    return printer.start_print(name)


@pytest.mark.parametrize("printer_kind", [_Klipper, _USBPrinter], ids=["hands_files_back", "cannot_hand_back"])
def test_own_gcode_without_a_picture_uploads_is_approved_and_starts(tmp_path, printer_kind):
    original = tmp_path / "bracket.gcode"
    original.write_text(CURA, encoding="utf-8")
    printer = printer_kind()

    uploaded = _own_call(printer.upload_file, str(original))
    assert uploaded.success
    on_printer = printer.held["bracket.gcode"]
    assert on_printer != original.read_bytes(), "the file went as a finished copy, with a preview"
    assert gcode_complete.gcode_thumbnails(on_printer.decode("utf-8"))

    result = _own_call(_approve_and_start, printer, original, "bracket.gcode")
    assert result.success, result.message
    assert getattr(result, "code", "") != approved_bytes.CODE_NOT_APPROVED
    assert printer.started == ["bracket.gcode"]


@pytest.mark.parametrize("reads_back", [True, False], ids=["hands_files_back", "cannot_hand_back"])
@pytest.mark.parametrize("family", _FAMILIES)
def test_every_kind_of_printer_starts_the_file_it_was_sent_under_its_yes(tmp_path, family, reads_back):
    """Whatever Kiln adds for this printer's screen, the start that follows
    in another call is the approved file."""
    original = tmp_path / "bracket.gcode"
    original.write_text(CURA, encoding="utf-8")
    printer = _printer_of(family, reads_back=reads_back)
    assert gcode_complete.family_for_adapter(printer) == family
    assert _own_call(printer.upload_file, str(original)).success
    result = _own_call(_approve_and_start, printer, original, "bracket.gcode")
    assert result.success, f"{family}: {result.message}"
    assert printer.started == ["bracket.gcode"]


def test_one_file_sent_to_two_kinds_of_printer_starts_on_each(tmp_path):
    """Each kind of printer gets its own finished copy of the same file; the
    second never takes the first's place."""
    original = tmp_path / "bracket.gcode"
    original.write_text(CURA, encoding="utf-8")
    klipper, duet = _printer_of("moonraker", reads_back=True), _printer_of("duet", reads_back=True)
    _own_call(klipper.upload_file, str(original))
    _own_call(duet.upload_file, str(original))
    assert klipper.held["bracket.gcode"] != duet.held["bracket.gcode"]
    for printer in (klipper, duet):
        result = _own_call(_approve_and_start, printer, original, "bracket.gcode")
        assert result.success, f"{printer.name}: {result.message}"


def _moves(data: bytes) -> list[str]:
    return [ln.strip() for ln in data.decode("utf-8").splitlines() if ln.strip() and not ln.lstrip().startswith(";")]


def test_a_file_dropped_among_the_copies_by_hand_is_not_approved(tmp_path):
    """Approval is read from Kiln's own record of the copies it made, never
    from files found in a folder."""
    from kiln.output_paths import kiln_output_dir

    original = tmp_path / "bracket.gcode"
    original.write_text(CURA, encoding="utf-8")
    other = CURA.replace("X49", "X99").encode("utf-8")
    copies = Path(kiln_output_dir("kiln-finished-files"))
    source, made = _sha(original.read_bytes()), _sha(other)
    for place in (copies / source[:16] / made[:16], copies / source, copies / made, copies / source / made):
        place.mkdir(parents=True, exist_ok=True)
        (place / "bracket.gcode").write_bytes(other)
    printer = _Klipper()
    printer.held["bracket.gcode"] = other
    result = _own_call(_approve_and_start, printer, original, "bracket.gcode")
    assert result.success is False and printer.started == []
    assert getattr(result, "code", "") == approved_bytes.CODE_NOT_APPROVED


def test_kilns_record_of_a_finished_copy_holds_whole_fingerprints(tmp_path):
    original = tmp_path / "bracket.gcode"
    original.write_text(CURA, encoding="utf-8")
    printer = _Klipper()
    _own_call(printer.upload_file, str(original))
    on_printer = _sha(printer.held["bracket.gcode"])
    assert monitor_twin.finished_from(on_printer) == [_sha(original.read_bytes())]
    assert monitor_twin.finished_from(on_printer[:16]) == [], "a shortened fingerprint joins nothing"


def test_the_copy_is_made_from_the_bytes_that_were_approved(tmp_path, monkeypatch):
    """The file is changed on disk while Kiln finishes it: what reaches the
    printer still moves exactly as the approved file does."""
    original = tmp_path / "bracket.gcode"
    original.write_text(CURA, encoding="utf-8")
    approved = original.read_bytes()
    real = gcode_complete.complete_gcode_for_printer

    def swapped_meanwhile(path, *args, **kwargs):
        original.write_text(CURA.replace("X49", "X99"), encoding="utf-8")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(gcode_complete, "complete_gcode_for_printer", swapped_meanwhile)
    printer = _Klipper()
    _own_call(printer.upload_file, str(original))
    assert _moves(printer.held["bracket.gcode"]) == _moves(approved)


def test_a_finished_copy_that_moved_differently_is_never_sent(tmp_path, monkeypatch):
    """Only comment lines may change; a copy whose moves differ is not used,
    and the person's own file goes as it is."""
    original = tmp_path / "bracket.gcode"
    original.write_text(CURA, encoding="utf-8")
    real = gcode_complete.complete_gcode_for_printer

    def moves_a_line(path, *args, **kwargs):
        made = real(path, *args, **kwargs)
        Path(made).write_text(Path(made).read_text(encoding="utf-8").replace("X49", "X99"), encoding="utf-8")
        return made

    monkeypatch.setattr(gcode_complete, "complete_gcode_for_printer", moves_a_line)
    printer = _Klipper()
    _own_call(printer.upload_file, str(original))
    assert printer.held["bracket.gcode"] == original.read_bytes()


def test_other_bytes_under_the_finished_copys_name_still_do_not_start(tmp_path):
    original = tmp_path / "bracket.gcode"
    original.write_text(CURA, encoding="utf-8")
    printer = _Klipper()
    _own_call(printer.upload_file, str(original))
    # Something else is saved over the name on the printer after the upload.
    printer.held["bracket.gcode"] = CURA.replace("X49", "X99").encode("utf-8")
    with resume_provenance._lock:
        resume_provenance._sent.clear()
    result = _own_call(_approve_and_start, printer, original, "bracket.gcode")
    assert result.success is False
    assert getattr(result, "code", "") == approved_bytes.CODE_NOT_APPROVED
    assert printer.started == []


def test_a_finished_copy_of_one_file_is_not_covered_by_a_yes_for_another(tmp_path):
    first, second = tmp_path / "a" / "bracket.gcode", tmp_path / "b" / "bracket.gcode"
    for path, text in ((first, CURA), (second, CURA.replace("X49", "X48"))):
        path.parent.mkdir()
        path.write_text(text, encoding="utf-8")
    printer = _Klipper()
    _own_call(printer.upload_file, str(first))
    result = _own_call(_approve_and_start, printer, second, "bracket.gcode")
    assert result.success is False and printer.started == []
