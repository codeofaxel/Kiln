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


def _loop(x0: float, y0: float, x1: float, y1: float) -> list[str]:
    lines = [f"G1 X{x0} Y{y0} F6000"]
    lines += [f"G1 X{x} Y{y} E0.5 F1800" for x, y in ((x1, y0), (x1, y1), (x0, y1), (x0, y0))]
    return lines


class TestTheReaderFollowsHowFilesAreWritten:
    def test_lowercase_words_and_words_run_together(self, tmp_path):
        lines = ["g28", "g90", "m83", ";LAYER_CHANGE", "G1Z40", "G01 X60 Y40 E.5", "g1z75f600", "g1x40y40e0.5"]
        assert compute_gcode_bbox(_write(tmp_path / "low.gcode", lines))["z_max"] == pytest.approx(75.0)

    def test_an_arc_lays_plastic_at_its_height(self, tmp_path):
        lines = _layers(30) + ["G1 Z64 F600", "G2 X60 Y60 I10 J0 E0.8"]
        assert compute_gcode_bbox(_write(tmp_path / "arc.gcode", lines))["z_max"] == pytest.approx(64.0)

    def test_an_extruder_count_set_back_to_zero_is_not_a_retract(self, tmp_path):
        lines = ["G28", "G90", "M82", ";LAYER_CHANGE", "G1 Z20 F600", "G1 X40 Y40 E5", "G1 X60 Y40 E9",
                 "G92 E0", "G1 Z44 F600", "G1 X60 Y60 E0.6",   # 0.6 after the reset is plastic laid
                 "G1 Z90 F600", "G1 X10 Y10 E0.2"]            # 0.2 after 0.6 is a pull back, high above
        assert compute_gcode_bbox(_write(tmp_path / "reset.gcode", lines))["z_max"] == pytest.approx(44.0)

    def test_a_lower_layer_printed_later_does_not_lower_the_top(self, tmp_path):
        lines = _layers(50, absolute_e=True) + ["G1 Z5 F600", "G1 X80 Y80 E900", "G1 X90 Y80 E901"]  # one part after another
        assert compute_gcode_bbox(_write(tmp_path / "seq.gcode", lines))["z_max"] == pytest.approx(50.0)


class TestOneReadServesEveryDoor:
    def _count_reads(self, monkeypatch) -> list[str]:
        from kiln.printers import bed_fit

        reads: list[str] = []
        real = bed_fit._read_gcode_bbox

        def counted(path, **kw):
            reads.append(str(path))
            return real(path, **kw)

        monkeypatch.setattr(bed_fit, "_read_gcode_bbox", counted)
        return reads

    def test_a_refused_file_is_read_once(self, tmp_path, monkeypatch):
        reads = self._count_reads(monkeypatch)
        path = _write(tmp_path / "tall.gcode", _layers(150))
        assert validate_gcode_for_printer(path, SMALL)["error_code"] == "EXCEEDS_BED"
        assert evaluate_pre_print_gate(path, SMALL)["blocked"] is True
        assert len(reads) == 1, reads

    def test_a_file_written_again_is_read_again(self, tmp_path, monkeypatch):
        reads = self._count_reads(monkeypatch)
        path = tmp_path / "part.gcode"
        assert validate_gcode_for_printer(_write(path, _layers(100)), SMALL)["ok"] is True
        path.unlink()
        refused = validate_gcode_for_printer(_write(path, _layers(150)), SMALL)
        assert refused["error_code"] == "EXCEEDS_BED" and len(reads) == 2

    def test_what_a_caller_changes_is_not_handed_to_the_next(self, tmp_path):
        path = _write(tmp_path / "a.gcode", _layers(80))
        compute_gcode_bbox(path)["z_max"] = 0.0
        assert compute_gcode_bbox(path)["z_max"] == pytest.approx(80.0)


def test_a_file_longer_than_the_height_is_followed_says_so(tmp_path, monkeypatch):
    from kiln.printers import bed_fit

    monkeypatch.setattr(bed_fit, "_HEIGHT_SCAN_LINES", 40)
    bbox = compute_gcode_bbox(_write(tmp_path / "long.gcode", _layers(150)))
    assert bbox["height_truncated"] is True and bbox["z_max"] < 150.0
    assert compute_gcode_bbox(_write(tmp_path / "short.gcode", _layers(3)))["height_truncated"] is False


def test_too_tall_with_a_skirt_past_the_edge_says_both(tmp_path):
    lines = ["; generated by PrusaSlicer 2.9.4", "G90", "M83", ";TYPE:Custom", "G28", "G1 Z0.2 F600",
             ";LAYER_CHANGE", ";Z:0.2", ";TYPE:Skirt/Brim", ";WIDTH:0.42", *_loop(-3, -3, 123, 123),
             ";TYPE:External perimeter", *_loop(10, 10, 110, 110)]
    z = 0.2
    while z < 150:
        z += 5
        lines += [";LAYER_CHANGE", f";Z:{z:g}", f"G1 Z{z:g} F600", ";TYPE:External perimeter", *_loop(10, 10, 110, 110)]
    result = validate_gcode_for_printer(_write(tmp_path / "both.gcode", lines), SMALL)
    assert result["error_code"] in ("EXCEEDS_BED", "OFF_BED_GEOMETRY")
    said = result["error_message"]
    assert "skirt" in said and "mm high" in said and "120 mm" in said, said


def test_a_part_that_widens_far_into_the_file_is_held_to_the_bed(tmp_path):
    """A narrow base, then 300,000 lines later a layer wider than the bed."""
    lines = ["; generated by PrusaSlicer 2.9.4", "G28", "G90", "M83", "G1 Z0.2 F600"]
    z = 0.2
    while len(lines) < 300_000:
        lines += [";LAYER_CHANGE", f"G1 Z{z:.2f} F600"]
        for _ in range(400):
            lines += _loop(40, 40, 80, 80)[1:]
        z += 0.01
    lines += [";LAYER_CHANGE", f"G1 Z{z:.2f} F600", *_loop(-60, 40, 180, 80)]
    path = _write(tmp_path / "flare.gcode", lines)
    bbox = compute_gcode_bbox(path)
    assert bbox["truncated"] is False
    assert bbox["x_min"] == pytest.approx(-60.0) and bbox["x_max"] == pytest.approx(180.0)
    assert validate_gcode_for_printer(path, SMALL)["error_code"] == "EXCEEDS_BED"


def test_a_caller_that_caps_the_read_is_told_it_stopped_early(tmp_path):
    bbox = compute_gcode_bbox(_write(tmp_path / "capped.gcode", _layers(60)), max_lines=20)
    assert bbox["truncated"] is True


class TestAFileIsHeldToItsOwnNozzles:
    """A printer whose nozzles reach different heights: a sliced file that
    states which nozzles print it is held to the lowest of theirs; a file
    that states none, or a printer whose heights are not known, to the
    printer's own bed."""

    @pytest.fixture
    def two_heights(self, monkeypatch):
        from kiln import slicer_profiles

        monkeypatch.setattr(slicer_profiles, "nozzle_heights", lambda pid: {1: 120.0, 2: 130.0} if pid == SMALL else None)

    @staticmethod
    def _file(tmp_path, top: float, nozzles: str | None, *, by: str = "BambuStudio 02.09.01.70",
              later: str | None = None) -> str:
        said = ["; HEADER_BLOCK_START", f"; {by}", "; HEADER_BLOCK_END"]
        said += [f"; filament_map = {nozzles}"] if nozzles else []
        tail = [f"; filament_map = {later}"] if later else []
        return _write(tmp_path / f"part_{nozzles}_{later}.gcode", said + _layers(top) + tail)

    def test_a_file_on_the_taller_nozzle_reaches_its_height(self, tmp_path, two_heights):
        assert validate_gcode_for_printer(self._file(tmp_path, 125, "2"), SMALL)["ok"] is True
        assert evaluate_pre_print_gate(self._file(tmp_path, 125, "2"), SMALL)["blocked"] is False

    def test_a_file_on_the_shorter_nozzle_keeps_its_height(self, tmp_path, two_heights):
        refused = validate_gcode_for_printer(self._file(tmp_path, 125, "1"), SMALL)
        assert refused["error_code"] == "EXCEEDS_BED"
        assert "120 mm" in refused["error_message"]
        assert "nozzles this file prints with" in refused["error_message"]

    def test_a_file_on_both_is_held_to_the_shorter(self, tmp_path, two_heights):
        assert validate_gcode_for_printer(self._file(tmp_path, 125, "2,1"), SMALL)["error_code"] == "EXCEEDS_BED"

    def test_past_the_taller_nozzle_is_refused_at_its_height(self, tmp_path, two_heights):
        refused = validate_gcode_for_printer(self._file(tmp_path, 135, "2"), SMALL)
        assert refused["error_code"] == "EXCEEDS_BED" and "130 mm" in refused["error_message"]

    def test_a_file_that_names_no_nozzle_is_held_to_the_printers_bed(self, tmp_path, two_heights):
        assert validate_gcode_for_printer(self._file(tmp_path, 125, None), SMALL)["error_code"] == "EXCEEDS_BED"

    def test_a_nozzle_the_record_does_not_know_keeps_the_printers_bed(self, tmp_path, two_heights):
        assert validate_gcode_for_printer(self._file(tmp_path, 125, "3"), SMALL)["error_code"] == "EXCEEDS_BED"

    def test_a_slicer_that_does_not_keep_nozzle_heights_cannot_raise_it(self, tmp_path, two_heights):
        for by in ("OrcaSlicer 2.3.2", "PrusaSlicer 2.9.4", "some notes"):
            refused = validate_gcode_for_printer(self._file(tmp_path, 125, "2", by=by), SMALL)
            assert refused["error_code"] == "EXCEEDS_BED", by

    def test_nozzle_lines_that_disagree_cannot_raise_it(self, tmp_path, two_heights):
        refused = validate_gcode_for_printer(self._file(tmp_path, 125, "2", later="1"), SMALL)
        assert refused["error_code"] == "EXCEEDS_BED"
        assert validate_gcode_for_printer(self._file(tmp_path, 125, "2", later="2"), SMALL)["ok"] is True

    def test_with_no_heights_known_the_printers_bed_holds(self, tmp_path):
        assert validate_gcode_for_printer(self._file(tmp_path, 125, "2"), SMALL)["error_code"] == "EXCEEDS_BED"


class TestTheHeightsAreReadOffTheRecord:
    def _held(self, monkeypatch, positions):
        from kiln import slicer_profiles

        monkeypatch.setitem(slicer_profiles._raw_rows, SMALL, {"nozzles": {"positions": positions}})
        monkeypatch.setattr(slicer_profiles, "get_slicer_profile", lambda pid: type("P", (), {"id": pid})())
        return slicer_profiles.nozzle_heights(SMALL)

    def test_each_position_by_its_number(self, monkeypatch):
        heights = self._held(monkeypatch, [{"id": 1, "max_height": 320}, {"id": 2, "max_height": 325}])
        assert heights == {1: 320.0, 2: 325.0}

    def test_a_position_with_no_height_means_none_are_known(self, monkeypatch):
        assert self._held(monkeypatch, [{"id": 1, "max_height": 320}, {"id": 2}]) is None
        assert self._held(monkeypatch, [{"id": 1, "max_height": True}, {"id": 2, "max_height": 325}]) is None
