"""A print sent into a Bambu printer's internal storage starts by its name.

A printer with no USB stick takes its job into internal storage, where
nothing can read it back.  Every start by name used to be judged without the
file, so a start that had to know the file's filaments was refused for a
record "that could not be read" while the file sat whole on this computer.
Kiln keeps which file it sent to which printer under which name, and a start
by that name is judged on exactly that file: the same bytes, unchanged since,
sent to that printer.  A same-named file sent elsewhere, or changed since, is
never it; then the refusal says what Kiln is missing, not that the file is bad.

The real upload into internal storage (a loopback file port), the real
registered tools, the real adapter; only the printer's answers are stood in.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kiln import resume_provenance, upload_manifest
from tests._approval_bench import open_shop, refusal_code, reset
from tests.test_bambu_internal_storage import (  # noqa: F401 -- the file port and its fixtures
    NAME,
    NO_STICK,
    P2S_SERIAL,
    X2D_SERIAL,
    _adapter,
    _pins,
    _plate,
    _route,
    _route_file_port,
    _starts,
    make_port,
    tls,
)

PRINTER = "workshop"
ORANGE = "FF6A13"


def _ams(orange: bool = True) -> dict:
    trays = [{"id": "0", "tray_type": "PLA", "tray_color": f"{ORANGE}FF", "remain": 80}] if orange else []
    return {"ams": {"ams": [{"id": "0", "trays": trays}], "ams_exist_bits": "1", "tray_exist_bits": "1" if orange else "0"}}


def _p3c_like(port, serial=X2D_SERIAL, **report):
    adapter = _adapter(serial, port, {**NO_STICK[0], **report})
    adapter._last_status["gcode_state"] = "IDLE"
    adapter._last_status.update(_ams())
    adapter._printer_model = "bambu_x2d"
    return adapter


@pytest.fixture
def shop(monkeypatch, tmp_path, make_port):  # noqa: F811
    port = make_port()
    _route(port)
    monkeypatch.setenv("KILN_SKIP_PREFLIGHT", "1")
    monkeypatch.setattr(upload_manifest, "_DEFAULT_MANIFEST_PATH", tmp_path / "upload_manifest.json")
    printer = _p3c_like(port)
    shop = open_shop(monkeypatch, tmp_path, **{PRINTER: printer})
    shop.port = port
    yield shop
    reset()


def _plate_file(tmp_path: Path) -> Path:
    """A sliced plate of one filament, in the slicer's own green."""
    path = _plate(tmp_path / NAME, gcode="; sliced\nG28\nG1 X10 Y10 Z0.2 E1\n")
    import zipfile

    with zipfile.ZipFile(path, "a") as zf:
        info = zf.getinfo("Metadata/plate_1.json")
        meta = json.loads(zf.read(info))
    assert meta["filament_colors"]
    return path


def _start(shop, path, **args):
    return shop.call(
        "start_print", file_name=NAME, printer_name=PRINTER, preview_token=shop.token(str(path)),
        use_ams="true", ams_mapping=[0], **args,
    )


def test_an_ams_print_uploaded_then_started_by_name_starts(shop, tmp_path):
    path = _plate_file(tmp_path)
    shop.upload(str(path))
    assert shop.port.files == {NAME: path.read_bytes()}
    assert refusal_code(_start(shop, path)) == "PREVIEW_NOT_CONFIRMED"
    shop.type_the_code()

    out = _start(shop, path)

    assert out.get("success") is True, out
    [command] = _starts(shop.printer)
    assert command["url"] == f"brtc://emmc/{NAME}" and command["ams_mapping"] == [0]
    import hashlib

    assert command["md5"] == hashlib.md5(path.read_bytes()).hexdigest(), "the printer is told which bytes to expect"


@pytest.mark.parametrize("since", ["changed", "moved"])
def test_a_file_changed_or_moved_since_it_was_sent_is_not_read_as_the_job(shop, tmp_path, since):
    """Kiln has no copy it can vouch for: the start is refused before anything
    is sent, and the refusal says so without calling the file broken."""
    from kiln.preview_gate import get_preview_gate

    path = _plate_file(tmp_path)
    shop.upload(str(path))
    if since == "changed":
        path.write_bytes(path.read_bytes() + b"\n")
    else:
        path.rename(tmp_path / "moved.gcode.3mf")
    assert resume_provenance.sent_file(shop.printer, NAME) is None
    token = get_preview_gate().issue(NAME, door="stage").token  # shown by its name on the printer
    args = {"file_name": NAME, "printer_name": PRINTER, "use_ams": "true", "ams_mapping": [0], "preview_token": token}
    shop.call("start_print", **args)
    shop.type_the_code()
    out = shop.call("start_print", **args)
    assert out.get("success") is False and _starts(shop.printer) == [], out
    said = str(out)
    assert "could not be read" not in said
    assert "has no copy" in said and "upload_file" in said, said
    assert out["approval"]["still_stands"] is True


def test_a_file_of_that_name_sent_to_another_printer_is_not_this_ones(shop, tmp_path, make_port):  # noqa: F811
    other = make_port()
    elsewhere = _p3c_like(other, serial=P2S_SERIAL)
    path = _plate_file(tmp_path)
    _route(other)
    assert elsewhere.upload_file(str(path)).success
    assert resume_provenance.sent_file(elsewhere, NAME) == str(path)
    assert resume_provenance.sent_file(shop.printer, NAME) is None


def test_another_kiln_on_this_computer_finds_what_this_one_sent(shop, tmp_path):
    """The record is on this computer, not in one Kiln's memory: the bridge
    and the app's own Kiln are two processes, and a restart is a third."""
    path = _plate_file(tmp_path)
    shop.upload(str(path))
    with resume_provenance._lock:
        resume_provenance._sent.clear()
        resume_provenance._sent_when.clear()
    assert resume_provenance.sent_file(shop.printer, NAME) == str(path)


def test_a_later_upload_of_that_name_by_another_kiln_is_the_later_word(shop, tmp_path):
    path = _plate_file(tmp_path)
    shop.upload(str(path))
    from kiln.registry import stable_machine_fingerprint

    machine = stable_machine_fingerprint(shop.printer)
    upload_manifest.record_sent(machine, NAME, sha256="0" * 64, path=str(tmp_path / "elsewhere.gcode.3mf"))
    assert resume_provenance.sent_file(shop.printer, NAME) is None
    assert resume_provenance.sent_sha256(shop.printer, NAME) == "0" * 64
