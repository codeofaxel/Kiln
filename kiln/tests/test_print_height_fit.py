"""A sliced file is held to the printer's height, not only its footprint.

The fit check reads how high a sliced file lays plastic (its extruding
moves, cross-checked with the height the slicer states) and refuses a file
that prints above what the printer builds, saying so in plain words.  Moves
that lay no plastic (a travel hop, the park after the last layer) are not
the part.  Every door that judges a sliced file goes through this reader:
the print start gate, the upload scan, and a sliced 3MF's plate.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from kiln.printers.bed_fit import (
    compute_gcode_bbox,
    validate_3mf_for_printer,
    validate_gcode_for_printer,
)
from kiln.printers.print_gate import evaluate_pre_print_gate

#: A synthetic printer from the test catalogue: 120 x 120 x 120 mm.
SMALL = "kilntest_small"


def _layers(top: float, *, step: float = 1.0, relative_z: bool = False, absolute_e: bool = False,
            labelled: bool = False) -> list[str]:
    """Layers of a 20 mm square from ``step`` up to ``top`` mm, as a slicer writes them."""
    lines = ["G28", "G90", "M82" if absolute_e else "M83"]
    if relative_z:
        lines.append("G1 Z0 F600")  # a slicer starts from a stated height, then steps up
    z, e = 0.0, 0.0
    while z + step <= top + 1e-9:
        lines.append(";LAYER_CHANGE")
        if relative_z:
            lines += ["G91", f"G1 Z{step:.3f} F600", "G90"]
            z += step
        else:
            z += step
            lines.append(f"G1 Z{z:.3f} F600")
        if labelled:
            lines.append(";TYPE:Outer wall")
        for x, y in ((40, 40), (60, 40), (60, 60), (40, 60), (40, 40)):
            e += 0.5
            lines.append(f"G1 X{x} Y{y} E{e if absolute_e else 0.5:.4f} F1800")
    return lines


def _write(path: Path, lines: list[str]) -> str:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _sliced_3mf(path: Path, gcode_lines: list[str]) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<?xml version='1.0'?><Types/>")
        zf.writestr("Metadata/plate_1.gcode", "\n".join(gcode_lines) + "\n")
    return str(path)


class TestTheReaderSeesHeight:
    def test_the_height_is_the_highest_layer_laid(self, tmp_path):
        bbox = compute_gcode_bbox(_write(tmp_path / "a.gcode", _layers(80)))
        assert bbox is not None
        assert bbox["z_max"] == pytest.approx(80.0)

    def test_a_travel_hop_lays_no_plastic(self, tmp_path):
        lines = _layers(80) + ["G1 Z110 F600", "G1 X10 Y10 F6000", "G1 Z80 F600", "G1 X40 Y40 E0.5"]
        assert compute_gcode_bbox(_write(tmp_path / "hop.gcode", lines))["z_max"] == pytest.approx(80.0)

    def test_the_park_after_the_last_layer_is_not_the_part(self, tmp_path):
        lines = _layers(80) + [
            "G1 E-0.8 F1800", "G1 Z180 F600", "G1 X0 Y110 F6000",
            "G1 X10 Y100 E-2 F1800",  # a retract riding a move, high above the part
        ]
        assert compute_gcode_bbox(_write(tmp_path / "park.gcode", lines))["z_max"] == pytest.approx(80.0)

    def test_relative_z_is_followed(self, tmp_path):
        bbox = compute_gcode_bbox(_write(tmp_path / "rel.gcode", _layers(90, relative_z=True)))
        assert bbox["z_max"] == pytest.approx(90.0)

    def test_absolute_extrusion_counts_only_plastic_laid(self, tmp_path):
        lines = _layers(70, absolute_e=True) + ["G1 Z150 F600", "G1 X10 Y10 E1.0 F1800"]
        assert compute_gcode_bbox(_write(tmp_path / "abs.gcode", lines))["z_max"] == pytest.approx(70.0)

    def test_the_slicers_own_height_counts_when_the_moves_name_none(self, tmp_path):
        lines = ["; HEADER_BLOCK_START", "; max_z_height: 150.00", "; HEADER_BLOCK_END",
                 ";LAYER_CHANGE", "G1 X40 Y40 E0.5", "G1 X60 Y40 E0.5"]
        assert compute_gcode_bbox(_write(tmp_path / "stated.gcode", lines))["z_max"] == pytest.approx(150.0)


class TestEveryDoorRefusesATallFile:
    def test_a_file_printing_above_the_printer_is_refused_in_plain_words(self, tmp_path):
        result = validate_gcode_for_printer(_write(tmp_path / "tall.gcode", _layers(150)), SMALL)
        assert result["ok"] is False
        assert result["error_code"] == "EXCEEDS_BED"
        said = result["error_message"]
        assert "150 mm" in said and "120 mm" in said, said

    def test_a_file_within_the_height_passes(self, tmp_path):
        assert validate_gcode_for_printer(_write(tmp_path / "ok.gcode", _layers(100)), SMALL)["ok"] is True

    def test_a_height_refusal_is_not_worded_as_a_footprint_one(self, tmp_path):
        result = validate_gcode_for_printer(_write(tmp_path / "tall_l.gcode", _layers(150, labelled=True)), SMALL)
        assert result["error_code"] == "EXCEEDS_BED"
        assert "past the edge" not in result["error_message"], result["error_message"]
        assert "150 mm" in result["error_message"]

    def test_a_sliced_3mf_plate_is_held_to_the_height(self, tmp_path):
        result = validate_3mf_for_printer(_sliced_3mf(tmp_path / "tall.gcode.3mf", _layers(150)), SMALL)
        assert result["ok"] is False
        assert result["error_code"] == "EXCEEDS_BED"

    def test_the_start_gate_refuses_a_tall_file(self, tmp_path):
        verdict = evaluate_pre_print_gate(_write(tmp_path / "tall.gcode", _layers(150)), SMALL)
        assert verdict["blocked"] is True
        assert verdict["code"] == "EXCEEDS_BED"


def _idle_state():
    from unittest.mock import MagicMock

    from kiln.printers.base import PrinterStatus

    state = MagicMock()
    state.connected = True
    state.state = PrinterStatus.IDLE
    state.tool_temp_actual = state.bed_temp_actual = 25.0
    state.tool_temp_target = state.bed_temp_target = 0.0
    return state


class TestPreflightSaysWhatTheStartDoorWillDo:
    def _preflight(self, path: str, monkeypatch):
        from unittest.mock import MagicMock

        from kiln import server

        adapter = MagicMock()
        adapter.get_state.return_value = _idle_state()
        registry = MagicMock()
        registry.count = 1
        registry.list_names.return_value = ["default"]
        monkeypatch.setattr(server, "_get_adapter", lambda: adapter)
        monkeypatch.setattr(server, "_get_temp_limits", lambda *a, **k: (280.0, 120.0))
        monkeypatch.setattr(server, "get_db", MagicMock())
        monkeypatch.setattr(server, "_registry", registry)
        monkeypatch.setattr(server, "_PRINTER_MODEL", SMALL, raising=False)
        return server.preflight_check(file_path=path)

    def test_a_file_the_start_door_refuses_is_not_ready(self, tmp_path, monkeypatch):
        result = self._preflight(_write(tmp_path / "tall.gcode", _layers(150)), monkeypatch)
        check = next(c for c in result["checks"] if c["name"] == "bed_fit")
        assert check["passed"] is False
        assert "150 mm" in check["message"]
        assert result["ready"] is False

    def test_a_file_that_fits_says_so(self, tmp_path, monkeypatch):
        result = self._preflight(_write(tmp_path / "ok.gcode", _layers(100)), monkeypatch)
        check = next(c for c in result["checks"] if c["name"] == "bed_fit")
        assert check["passed"] is True
