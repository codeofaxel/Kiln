"""Every slice and every pre-print check says a material's fume, burn or dust
warning, on every install.

The sentence is the public materials file's ``handling_warning``, read by the
one helper every door calls (:func:`kiln.material_safety.handling_note`):
:func:`kiln.slicer.slice_file`, the one place every slice door passes
through, puts it on the reply's ``handling``; ``preflight_check`` does the
same for the material it is told.  A slice with a real slicer runs only where
one is installed; the rest needs none.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kiln import slicer
from kiln.material_safety import handling_note

MATERIALS = Path(__file__).resolve().parents[1] / "src" / "kiln" / "data" / "design_knowledge" / "materials.json"


def _warning(material_id: str) -> str:
    return json.loads(MATERIALS.read_text(encoding="utf-8"))[material_id]["chemical"]["handling_warning"]


def _prusaslicer() -> str | None:
    for name in ("prusa-slicer", "PrusaSlicer", "prusaslicer"):
        found = shutil.which(name)
        if found:
            return found
    mac = "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer"
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


_PRUSA = _prusaslicer()


class TestTheHelper:
    def test_abs_carries_its_catalog_sentence(self):
        assert handling_note("ABS") == {"material": "abs", "warning": _warning("abs")}

    def test_a_spelling_resolves_to_the_catalog_row(self):
        assert handling_note("PC") == {"material": "polycarbonate", "warning": _warning("polycarbonate")}

    def test_a_material_with_no_warning_says_nothing(self):
        assert handling_note("PLA") is None

    @pytest.mark.parametrize("word", ("", "   ", None, 5, "not-a-plastic"))
    def test_nothing_named_says_nothing(self, word):
        assert handling_note(word) is None


class TestTheSliceChokepoint:
    def _sliced(self, tmp_path: Path, **kwargs):
        model = tmp_path / "part.stl"
        model.write_text("solid part\nendsolid part\n", encoding="utf-8")
        gcode = tmp_path / "part.gcode"
        gcode.write_text("; sliced\nG1 X1 Y1\n", encoding="utf-8")
        made = slicer.SliceResult(success=True, output_path=str(gcode), slicer="prusaslicer", message="Sliced.")
        with patch.object(slicer, "_slice_file", return_value=made):
            return slicer.slice_file(str(model), **kwargs)

    def test_a_slice_for_abs_carries_the_sentence(self, tmp_path):
        result = self._sliced(tmp_path, material="ABS")
        assert result.to_dict()["handling"] == {"material": "abs", "warning": _warning("abs")}

    def test_the_loaded_material_counts_when_none_is_named(self, tmp_path):
        result = self._sliced(tmp_path, loaded_material="ASA")
        assert result.to_dict()["handling"]["warning"] == _warning("asa")

    def test_a_slice_for_pla_carries_none(self, tmp_path):
        assert "handling" not in self._sliced(tmp_path, material="PLA").to_dict()


class TestThePrePrintCheck:
    @staticmethod
    def _state():
        from kiln.printers.base import PrinterStatus

        state = MagicMock()
        state.connected = True
        state.state = PrinterStatus.IDLE
        state.tool_temp_actual = state.bed_temp_actual = 25.0
        state.tool_temp_target = state.bed_temp_target = 0.0
        return state

    @pytest.mark.parametrize(("material", "row"), (("ABS", "abs"), ("nylon", "nylon")))
    def test_the_check_carries_the_sentence(self, material, row):
        from kiln import server

        with (
            patch.object(server, "_get_adapter") as adapter,
            patch.object(server, "_get_temp_limits", return_value=(300.0, 120.0)),
            patch.object(server, "get_db"),
            patch.object(server, "_registry") as registry,
        ):
            adapter.return_value.get_state.return_value = self._state()
            registry.count = 0
            result = server.preflight_check(expected_material=material)
        assert result["handling"] == {"material": row, "warning": _warning(row)}

    def test_no_material_named_carries_none(self):
        from kiln import server

        with (
            patch.object(server, "_get_adapter") as adapter,
            patch.object(server, "_get_temp_limits", return_value=(300.0, 120.0)),
            patch.object(server, "get_db"),
            patch.object(server, "_registry") as registry,
        ):
            adapter.return_value.get_state.return_value = self._state()
            registry.count = 0
            assert "handling" not in server.preflight_check()


@pytest.mark.skipif(_PRUSA is None, reason="PrusaSlicer not installed: public CI has no slicer")
def test_the_registered_slice_tool_says_the_sentence_for_abs(tmp_path):
    trimesh = pytest.importorskip("trimesh")
    from kiln import server

    model = tmp_path / "cube.stl"
    trimesh.creation.box(extents=(20.0, 20.0, 10.0)).export(model)
    out = tmp_path / "out"
    out.mkdir()
    reply = asyncio.run(server.mcp.call_tool("slice_model", {
        "input_path": str(model), "output_dir": str(out), "printer_id": "prusa_mk4",
        "slicer_path": _PRUSA, "material": "ABS",
    }))
    if isinstance(reply, tuple):
        reply = reply[0]
    blocks = reply if isinstance(reply, list) else reply.content
    body = json.loads(blocks[0].text)
    assert body.get("success") is True, body
    assert body["handling"] == {"material": "abs", "warning": _warning("abs")}
