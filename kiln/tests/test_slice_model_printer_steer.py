"""slice_model steers to the file the TARGET printer can actually print.

THE FAILURE THIS PREVENTS
-------------------------
``slice_model(printer_id="bambu_a1")`` produced two artifacts — a raw
``.gcode`` and the wrapped ``.gcode.3mf`` — and its human-readable
message named the ``.gcode``.  That file has no start block, so on a
Bambu it homes nothing and drives straight into an extruding move.  A
caller holding both files picked the one the message named, and the
homing gate refused the upload three steps later.

The gate did its job.  But a tool that was TOLD the printer should not
route a caller into a file that printer cannot use and rely on a net
downstream: validation-at-the-end is a safety net, steering-at-the-start
is the product.

WHAT THIS PINS
--------------
That the response says WHICH file to upload, and that the prose agrees
with the field.  ``output_path`` already pointed at the 3MF before this
change — the message did not, and prose is what an agent reads.
"""

from __future__ import annotations

import os

import pytest


def _fake_slice_response(threemf: str, gcode: str) -> dict:
    """The response shape slice_model builds after a successful Bambu wrap."""
    return {
        "success": True,
        "message": f"Sliced part.stl -> {os.path.basename(gcode)}",
        "output_path": threemf,
        "output_3mf_path": threemf,
        "raw_gcode_path": gcode,
        "printer_id": "bambu_a1",
    }


def test_the_steer_names_the_wrapped_file_not_the_raw_gcode(tmp_path):
    """The recommendation must be the 3MF — the only startable file.

    Calls the REAL production helper, not a mirror of it: an earlier
    version of this test rebuilt the steer by hand on a fake dict, so
    deleting the block from slicer_tools left every test here green.
    """
    from kiln.plugins.slicer_tools import _steer_to_wrapped_upload

    threemf = str(tmp_path / "part.gcode.3mf")
    gcode = str(tmp_path / "part.gcode")

    resp = _fake_slice_response(threemf, gcode)
    _steer_to_wrapped_upload(resp, threemf, "bambu_a1")

    assert resp["recommended_upload_path"] == threemf
    assert resp["recommended_upload_path"] != resp["raw_gcode_path"]
    assert "bambu_a1" in resp["recommended_upload_reason"]
    assert "raw_gcode_note" in resp


def test_the_message_agrees_with_the_recommended_file():
    """Prose and field must not disagree — the prose is what gets read.

    Before the fix the message named the raw gcode while output_path
    named the 3MF.  Both were 'correct'; together they misdirected.
    """
    from kiln.plugins.slicer_tools import _steer_to_wrapped_upload

    threemf = "/tmp/part.gcode.3mf"
    resp = _fake_slice_response(threemf, "/tmp/part.gcode")
    _steer_to_wrapped_upload(resp, threemf, None)

    assert os.path.basename(threemf) in resp["message"], (
        "the message must name the file the caller should actually upload"
    )
    assert resp["message"].endswith(f"Upload {os.path.basename(threemf)}."), (
        "the steer must be the LAST sentence — the prose before it still "
        "names the raw gcode (built in kiln.slicer before the wrap exists)"
    )


def test_upload_file_docstring_no_longer_claims_gcode_only():
    """The docstring is the agent's contract; it must not be narrower
    than the function.

    ``upload_file``'s own bed-fit gate handles ``.3mf`` and
    ``.gcode.3mf``, and the Bambu adapter declares ``.3mf`` first — but
    the docstring said the extension had to be .gcode/.gco/.g, which is
    what sent a caller to the unprintable file.
    """
    from kiln import server

    doc = server.upload_file.__doc__ or ""
    assert ".3mf" in doc, (
        "upload_file's docstring must acknowledge .3mf — it is the ONLY "
        "format a Bambu starts a print from, and the docstring is what an "
        "agent reads before choosing a file"
    )
    assert "recommended_upload_path" in doc, (
        "the docstring should point callers at slice_model's steer instead "
        "of letting them choose between its outputs by hand"
    )


def test_bambu_adapter_still_declares_3mf_first():
    """The steer is derived from this, so it must not silently reorder."""
    from kiln.printers.bambu import BambuAdapter  # noqa: F401

    import inspect

    src = inspect.getsource(
        __import__("kiln.printers.bambu", fromlist=["bambu"])
    )
    assert 'supported_extensions=(".3mf"' in src, (
        "Bambu must declare .3mf first — the recommendation and the "
        "docstring both rest on that ordering being meaningful"
    )


# ---------------------------------------------------------------------------
# Honest fields: a filled-in thumbnail is not a preview a person
# saw, and a slice the gate moved does not inherit the design's yes.
# ---------------------------------------------------------------------------


def test_the_wrapped_steer_reports_thumbnails_not_a_preview(tmp_path, monkeypatch):
    """``preview_completed`` read as "someone saw a preview"; it meant the
    3MF's thumbnail tiles were filled in.  Say that."""
    import kiln.printers.bambu_3mf as _b3mf
    from kiln.plugins.slicer_tools import _steer_to_wrapped_upload

    monkeypatch.setattr(_b3mf, "bambu_archive_problems", lambda p: ["no tiles"])
    monkeypatch.setattr(_b3mf, "complete_bambu_archive", lambda p: None)
    threemf = tmp_path / "part.gcode.3mf"
    threemf.write_bytes(b"PK\x03\x04")
    resp = {"message": "Sliced"}
    _steer_to_wrapped_upload(resp, str(threemf), "bambu_a1")
    assert resp["thumbnails_completed"] is True
    assert "preview_completed" not in resp


def test_the_gcode_steer_uses_the_same_word(tmp_path, monkeypatch):
    from kiln.plugins.slicer_tools import _steer_to_complete_gcode

    monkeypatch.setattr(
        "kiln.printers.gcode_complete.complete_gcode_for_printer", lambda *a, **k: None,
    )
    gcode = tmp_path / "part.gcode"
    gcode.write_text("; gcode\n")
    resp = {"message": "Sliced"}
    _steer_to_complete_gcode(resp, str(gcode), "prusa_mk4", None)
    assert resp["thumbnails_completed"] is True
    assert "preview_completed" not in resp


def _off_bed(*_a, **_k):
    return {
        "ok": False, "error_code": "OFF_BED_GEOMETRY", "error_message": "off bed",
        "bbox": None, "build_volume": None, "suggested_translate": [12.0, 5.0, 0.0],
    }


def _on_bed(*_a, **_k):
    return {"ok": True, "error_code": None, "error_message": None,
            "bbox": None, "build_volume": None, "suggested_translate": None}


def test_an_auto_centered_slice_says_the_design_yes_carries(tmp_path, monkeypatch):
    """The gate slices a moved COPY.  It is the same part, so the yes given
    on the design covers it, and the result says so and by how much."""
    from pathlib import Path

    from kiln.plugins import slicer_tools

    # The design measures off the bed and the centered copy on it, as the
    # real measurement reads the two files.
    monkeypatch.setattr(
        "kiln.printers.bed_fit.validate_mesh_for_printer",
        lambda path, *a, **k: _on_bed() if path.endswith("_bedcentered.stl") else _off_bed(),
    )
    monkeypatch.setattr(
        "kiln.printers.bed_fit.apply_translation_to_stl",
        lambda src, t, dst: Path(dst).write_bytes(b"solid p\nendsolid p\n"),
    )
    monkeypatch.setattr(slicer_tools, "_material_temp_block", lambda *a, **k: None)
    stl = tmp_path / "part.stl"
    stl.write_bytes(b"solid p\nendsolid p\n")
    effective, err, info = slicer_tools._apply_bed_fit_gate(str(stl), "bambu_a1", True)
    assert err is None
    assert info["auto_centered"] is True and effective != str(stl)
    assert info["ok"] is True and info["error_code"] is None and info["error_message"] is None
    # Only moved onto the bed: the same part, so the yes for the design carries.
    assert info["approval_carries"] is True
    assert "13 mm" in info["approval_note"]
    assert "design" in info["approval_note"] and "carries" in info["approval_note"]


def test_a_3mf_slice_carries_the_yes_too(tmp_path, monkeypatch):
    """The non-STL branch never moves a mesh; it must say so the same way."""
    from kiln.plugins import slicer_tools

    monkeypatch.setattr("kiln.printers.bed_fit.validate_mesh_for_printer", _on_bed)
    monkeypatch.setattr(slicer_tools, "_material_temp_block", lambda *a, **k: None)
    threemf = tmp_path / "part.3mf"
    threemf.write_bytes(b"PK\x03\x04")
    _effective, err, info = slicer_tools._apply_bed_fit_gate(str(threemf), "bambu_a1", True)
    assert err is None and info["approval_carries"] is True


def test_a_slice_that_moved_nothing_carries_the_yes(tmp_path, monkeypatch):
    from kiln.plugins import slicer_tools

    monkeypatch.setattr("kiln.printers.bed_fit.validate_mesh_for_printer", _on_bed)
    monkeypatch.setattr(slicer_tools, "_material_temp_block", lambda *a, **k: None)
    stl = tmp_path / "part.stl"
    stl.write_bytes(b"solid p\nendsolid p\n")
    effective, err, info = slicer_tools._apply_bed_fit_gate(str(stl), "bambu_a1", True)
    assert err is None and effective == str(stl)
    assert info["approval_carries"] is True
    assert "approval_note" not in info


# ---------------------------------------------------------------------------
# A Bambu starts no bare G-code: with no print file made, none is recommended.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", ["slice_model", "reslice_with_overrides"])
@pytest.mark.parametrize("printer_id", ["bambu_h3c", "bambu_p3c"])
def test_a_printer_with_no_start_of_its_own_is_refused_not_handed_raw_gcode(tmp_path, monkeypatch, door, printer_id):
    """Kiln holds no start of these two, so a slice another slicer made is no print."""
    from kiln import server, slicer
    from tests.test_plate_placement_doors import _cube

    def sliced(input_path, *, output_dir=None, output_name=None, **_):
        out = tmp_path / "part.gcode"
        out.write_text(";LAYER_CHANGE\n;Z:0.2\n;HEIGHT:0.2\nG1 X10 Y10 Z0.2 F3000\nG1 X20 E1\n", encoding="utf-8")
        return slicer.SliceResult(success=True, output_path=str(out), slicer="prusaslicer", message="Sliced part.stl")

    monkeypatch.setattr(slicer, "_slice_file", sliced)
    server._ensure_internal_tool_plugins_registered()
    more = {"overrides": '{"brim_width": "5"}'} if door == "reslice_with_overrides" else {}
    said = server.mcp._tool_manager._tools[door].fn(
        input_path=_cube(tmp_path / "part.stl", off=(100.0, 100.0, 0.0)), printer_id=printer_id, **more,
    )
    assert said["success"] is False and said["error"]["code"] == "NO_OWN_START_SEQUENCE", said
    assert "no start routine of this printer's own" in said["error"]["message"]
    assert "recommended_upload_path" not in said


def test_a_bambu_whose_print_file_could_not_be_made_is_not_sent_the_raw_gcode(tmp_path):
    from kiln.plugins.slicer_tools import _steer_to_complete_gcode

    gcode = tmp_path / "part.gcode"
    gcode.write_text("G1 X10 Y10\n", encoding="utf-8")
    resp = {"success": True, "message": "Sliced part.stl -> part.gcode", "output_path": str(gcode)}
    _steer_to_complete_gcode(resp, str(gcode), "bambu_a1", None)
    assert "recommended_upload_path" not in resp and "recommended_upload_reason" not in resp
    assert "nothing to upload yet" in resp["message"] and "Do not upload it" in resp["raw_gcode_note"]
    assert gcode.read_text(encoding="utf-8") == "G1 X10 Y10\n"
