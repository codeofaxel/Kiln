"""Kiln's notes on a slice that irons reach the person at every door that
slices: the terminal's own output, a print pipeline's slice step, the slice
estimate, and the multicolor-copies slice.  A door that fetched the notes
and dropped them made the person pay the wait for nothing."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from kiln.slicer import SliceResult
from tests.test_copies_in_colors_are_one_print import _cube  # noqa: F401 -- the fixture isolates the slice record

_STUDIO = "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"

NOTES = {
    "surfaces": "top",
    "says": ["Ironing adds about 12 min to this print."],
    "upgrade_hint": "Kiln Pro also says when ironing won't help a part. https://kiln3d.com/pricing",
}


def _ironed(tmp_path: Path) -> SliceResult:
    out = tmp_path / "part.gcode"
    out.write_text(";LAYER_CHANGE\n;Z:0.2\nG1 X1 Y1 E1\nG1 X2 Y2 E1\n")
    return SliceResult(success=True, output_path=str(out), slicer="prusa-slicer", message="Sliced.", ironing=dict(NOTES))


def test_the_terminal_prints_the_notes(tmp_path):
    from click.testing import CliRunner

    from kiln.cli.main import cli

    stl = tmp_path / "part.stl"
    stl.write_text("solid x\nendsolid x\n")
    with patch("kiln.cli.main._cli_placed_slice", return_value=(_ironed(tmp_path), {})):
        run = CliRunner().invoke(cli, ["slice", str(stl), "-o", str(tmp_path / "out")])
    assert "Ironing: Ironing adds about 12 min to this print." in run.output, run.output
    assert "Ironing: Kiln Pro also says when ironing won't help a part." in run.output


def test_a_pipelines_slice_step_keeps_the_notes(tmp_path):
    from kiln.pipelines import _slice_step_data

    assert _slice_step_data(_ironed(tmp_path))["ironing"] == NOTES


def test_the_print_time_estimate_keeps_the_notes(tmp_path):
    from kiln.plugins import estimate_tools

    tools: dict = {}

    class _Mcp:
        def tool(self, *_a, **_kw):
            def keep(fn):
                tools[fn.__name__] = fn
                return fn

            return keep

    estimate_tools.plugin.register(_Mcp())
    stl = tmp_path / "part.stl"
    stl.write_text("solid x\nendsolid x\n")
    with patch.object(estimate_tools, "_estimate_slice", return_value=(_ironed(tmp_path), None, {"placement": None})):
        reply = tools["estimate_print_time"](file_path=str(stl))
    assert reply.get("ironing") == NOTES, reply


@pytest.mark.skipif(not os.access(_STUDIO, os.X_OK), reason="Bambu Studio is not installed")
def test_the_multicolor_copies_slice_reads_the_notes_off_the_file_that_prints(tmp_path, _cube, monkeypatch):  # noqa: F811
    """The merged file irons every copy, so its notes are read again off it:
    two copies iron about twice as long as one."""
    import kiln.server as srv
    from kiln import _pro_ironing_bridge as bridge
    from kiln.slicer import slice_file, slice_multicolor_copies
    from kiln.slicer_profiles import resolve_slicer_profile

    def served(tool_name, **kwargs):
        seconds = sum(row[1] for row in kwargs.get("passes") or [])
        return {"success": True, "cautions": [f"{seconds:.0f}"], "advice": []}

    monkeypatch.setattr(srv, "_pro_api_call", served)
    monkeypatch.setattr(bridge, "_service_down_until", 0.0)
    profile = resolve_slicer_profile("bambu_a1", overrides={"ironing_type": "top"})
    one = slice_file(_cube, profile=profile, slicer_path=_STUDIO, output_dir=str(tmp_path / "one"))
    two = slice_multicolor_copies(
        _cube, 2, printer_id="bambu_a1", profile=profile, slicer_path=_STUDIO, output_dir=str(tmp_path / "two"),
    )
    assert one.ironing and two.ironing, (one.ironing, two.ironing)
    assert float(two.ironing["says"][0]) > 1.5 * float(one.ironing["says"][0])
