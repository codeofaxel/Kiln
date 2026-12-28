"""Tests for kiln.slicer — slicer discovery and slicing."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kiln.slicer import (
    SlicerError,
    SliceResult,
    SlicerInfo,
    SlicerNotFoundError,
    _get_version,
    _one_print_faults,
    find_slicer,
    slice_file,
    slice_multicolor_copies,
)
from tests._bambu_studio import BAMBU_STUDIO, skip_unless_wanted

# ---------------------------------------------------------------------------
# find_slicer
# ---------------------------------------------------------------------------


class TestFindSlicer:
    """Tests for slicer binary discovery."""

    def test_explicit_path_found(self, tmp_path):
        """When an explicit path is given that exists, return it."""
        slicer = tmp_path / "prusa-slicer"
        slicer.write_text("#!/bin/sh\necho test")
        slicer.chmod(0o755)

        with patch("kiln.slicer._get_version", return_value="2.7.1"):
            info = find_slicer(str(slicer))

        assert info.path == str(slicer)
        assert info.version == "2.7.1"

    def test_explicit_path_not_found(self):
        """When an explicit path is given that doesn't exist, raise."""
        with pytest.raises(SlicerNotFoundError, match="There is no slicer Kiln can start at"):
            find_slicer("/nonexistent/prusa-slicer")

    def test_auto_detect_on_path(self):
        """When a slicer is on PATH, find it."""
        with patch("shutil.which", return_value="/usr/bin/prusa-slicer"):
            with patch("kiln.slicer._get_version", return_value="2.7.1"):
                info = find_slicer()

        assert info.path == "/usr/bin/prusa-slicer"
        assert info.name == "prusa-slicer"

    def test_auto_detect_nothing_found(self):
        """When nothing is on PATH and no macOS apps, raise."""
        with patch("shutil.which", return_value=None), patch("os.path.isfile", return_value=False):
            with patch.dict(os.environ, {}, clear=True):
                with pytest.raises(SlicerNotFoundError):
                    find_slicer()

    def test_env_var_fallback(self, tmp_path):
        """KILN_SLICER_PATH env var is used as fallback."""
        slicer = tmp_path / "orca-slicer"
        slicer.write_text("#!/bin/sh\necho test")
        slicer.chmod(0o755)

        with patch("shutil.which", return_value=None), patch("kiln.slicer._MACOS_PATHS", []):
            with patch.dict(os.environ, {"KILN_SLICER_PATH": str(slicer)}):
                with patch("kiln.slicer._get_version", return_value=None):
                    info = find_slicer()

        assert info.path == str(slicer)


class TestGetVersion:
    """Tests for _get_version helper."""

    def test_version_captured(self):
        """Captures the first line of --version output."""
        mock_result = MagicMock()
        mock_result.stdout = "PrusaSlicer-2.7.1+linux-x64\n"
        mock_result.stderr = ""

        with patch("subprocess.run", return_value=mock_result):
            version = _get_version("/usr/bin/prusa-slicer")

        assert version == "PrusaSlicer-2.7.1+linux-x64"

    def test_version_error_returns_none(self):
        """If --version fails, return None."""
        with patch("subprocess.run", side_effect=OSError("not found")):
            version = _get_version("/nonexistent")

        assert version is None


# ---------------------------------------------------------------------------
# slice_file
# ---------------------------------------------------------------------------


class TestSliceFile:
    """Tests for the slicing function."""

    def test_input_not_found(self):
        """Raise FileNotFoundError when input doesn't exist."""
        with pytest.raises(FileNotFoundError, match="not found"):
            slice_file("/nonexistent/model.stl")

    def test_unsupported_extension(self, tmp_path):
        """Raise SlicerError for unsupported file types."""
        bad_file = tmp_path / "model.txt"
        bad_file.write_text("not a model")

        with pytest.raises(SlicerError, match="Unsupported input format"):
            slice_file(str(bad_file))

    def test_successful_slice(self, tmp_path):
        """Successful slicing returns a SliceResult with output path."""
        stl = tmp_path / "benchy.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")

        out_dir = tmp_path / "output"
        expected_out = out_dir / "benchy.gcode"

        mock_run = MagicMock()
        mock_run.returncode = 0
        mock_run.stdout = "Done"
        mock_run.stderr = ""

        def fake_slicer_run(*args, **kwargs):
            # Written DURING the run, as the real slicer does — a file
            # written up front is a stale leftover, which slice_file now
            # removes before running.
            expected_out.write_text("; gcode")
            return mock_run

        with patch("kiln.slicer.find_slicer") as mock_find:
            mock_find.return_value = SlicerInfo(
                path="/usr/bin/prusa-slicer", name="prusa-slicer", version="2.7.1"
            )
            with patch("subprocess.run", side_effect=fake_slicer_run):
                out_dir.mkdir()
                result = slice_file(
                    str(stl),
                    output_dir=str(out_dir),
                )

        assert result.success is True
        assert result.output_path == str(expected_out)
        assert result.slicer == "prusa-slicer"

    def test_slicer_failure(self, tmp_path):
        """SlicerError raised when slicer exits non-zero."""
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")

        mock_run = MagicMock()
        mock_run.returncode = 1
        mock_run.stdout = ""
        mock_run.stderr = "Error: bad geometry"

        with patch("kiln.slicer.find_slicer") as mock_find:
            mock_find.return_value = SlicerInfo(
                path="/usr/bin/prusa-slicer", name="prusa-slicer"
            )
            with patch("subprocess.run", return_value=mock_run):
                with pytest.raises(SlicerError, match="stopped with an error and made no file"):
                    slice_file(str(stl))

    def test_timeout(self, tmp_path):
        """SlicerError raised on subprocess timeout."""
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")

        with patch("kiln.slicer.find_slicer") as mock_find:
            mock_find.return_value = SlicerInfo(
                path="/usr/bin/prusa-slicer", name="prusa-slicer"
            )
            with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 300)):
                with pytest.raises(SlicerError, match="took too long") as refused:
                    slice_file(str(stl), timeout=300)
        assert refused.value.code == "SLICE_TOOK_TOO_LONG"

    def test_profile_not_found(self, tmp_path):
        """SlicerError when profile file doesn't exist."""
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")

        with patch("kiln.slicer.find_slicer") as mock_find:
            mock_find.return_value = SlicerInfo(
                path="/usr/bin/prusa-slicer", name="prusa-slicer"
            )
            with pytest.raises(SlicerError, match="Profile file not found"):
                slice_file(str(stl), profile="/nonexistent/profile.ini")

    def test_output_missing_after_slice(self, tmp_path):
        """SlicerError when slicer succeeds but output file not found."""
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")

        mock_run = MagicMock()
        mock_run.returncode = 0
        mock_run.stdout = "Done"
        mock_run.stderr = ""

        with patch("kiln.slicer.find_slicer") as mock_find:
            mock_find.return_value = SlicerInfo(
                path="/usr/bin/prusa-slicer", name="prusa-slicer"
            )
            with patch("subprocess.run", return_value=mock_run):
                with pytest.raises(SlicerError, match="finished without writing a file"):
                    slice_file(str(stl), output_dir=str(tmp_path / "nonexistent"))

    def test_custom_output_name(self, tmp_path):
        """Output name can be overridden."""
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")

        out_dir = tmp_path / "output"
        expected_out = out_dir / "custom.gcode"

        mock_run = MagicMock()
        mock_run.returncode = 0
        mock_run.stdout = ""
        mock_run.stderr = ""

        def fake_slicer_run(*args, **kwargs):
            expected_out.write_text("; gcode")
            return mock_run

        with patch("kiln.slicer.find_slicer") as mock_find:
            mock_find.return_value = SlicerInfo(
                path="/usr/bin/prusa-slicer", name="prusa-slicer"
            )
            with patch("subprocess.run", side_effect=fake_slicer_run):
                out_dir.mkdir()
                result = slice_file(
                    str(stl),
                    output_dir=str(out_dir),
                    output_name="custom.gcode",
                )

        assert result.output_path == str(expected_out)

    def test_no_printer_flag_passed_to_slicer(self, tmp_path):
        """PrusaSlicer should NOT receive a --printer flag (it doesn't exist)."""
        stl = tmp_path / "mini.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")
        out_dir = tmp_path / "output"
        expected_out = out_dir / "mini.gcode"

        mock_run = MagicMock()
        mock_run.returncode = 0
        mock_run.stdout = ""
        mock_run.stderr = ""

        def fake_slicer_run(*args, **kwargs):
            expected_out.write_text("; gcode")
            return mock_run

        with patch("kiln.slicer.find_slicer") as mock_find:
            mock_find.return_value = SlicerInfo(
                path="/usr/bin/prusa-slicer", name="prusa-slicer"
            )
            with patch("subprocess.run", side_effect=fake_slicer_run) as mock_subprocess:
                out_dir.mkdir()
                slice_file(
                    str(stl),
                    output_dir=str(out_dir),
                )

        cmd = mock_subprocess.call_args.args[0]
        assert "--printer" not in cmd


# ---------------------------------------------------------------------------
# Dataclass serialization
# ---------------------------------------------------------------------------


class TestDataclasses:
    """Tests for dataclass to_dict methods."""

    def test_slicer_info_to_dict(self):
        info = SlicerInfo(path="/usr/bin/ps", name="prusa-slicer", version="2.7")
        d = info.to_dict()
        assert d["path"] == "/usr/bin/ps"
        assert d["name"] == "prusa-slicer"
        assert d["version"] == "2.7"

    def test_slice_result_to_dict(self):
        r = SliceResult(
            success=True,
            output_path="/tmp/out.gcode",
            slicer="prusa-slicer",
            message="Done",
            stderr="warning: thin wall",
        )
        d = r.to_dict()
        assert d["success"] is True
        assert d["output_path"] == "/tmp/out.gcode"
        assert "thin wall" in d["stderr"]


# ---------------------------------------------------------------------------
# One print from start to end
# ---------------------------------------------------------------------------

ONE_PRINT = """\
; generated by a slicer
M83
G28
M104 S200
;LAYER_CHANGE
;Z:0.2
G1 Z0.2 F600
T0
G1 X10 Y10 E0.5
T1
G1 X50 Y50 E0.5
;LAYER_CHANGE
;Z:0.4
G1 Z0.4 F600
T0
G1 X20 Y20 E0.5
T1
G1 X60 Y60 E0.5
M104 S0
G28 X0
M84
"""


class TestOnePrintFromStartToEnd:
    """What is read from a file before it is handed over as one print."""

    def test_one_print_with_a_filament_for_every_copy_has_no_fault(self):
        assert _one_print_faults(ONE_PRINT, tools=2) == []

    def test_two_whole_prints_end_to_end_are_caught(self):
        """Each copy sliced alone and joined end to end switches the heater
        off and homes again before the second copy is printed."""
        faults = _one_print_faults(ONE_PRINT + ONE_PRINT, tools=2)
        assert faults and "stops or starts over part-way through" in faults[0]
        assert "`M104 S0`" in faults[0]

    def test_bambu_studios_layer_marks_are_read(self):
        bambu = ONE_PRINT.replace(";LAYER_CHANGE", "; CHANGE_LAYER").replace(";Z:", "; Z_HEIGHT: ")
        assert _one_print_faults(bambu, tools=2) == []

    def test_a_file_that_prints_every_copy_in_one_filament_is_caught(self):
        one_color = "\n".join(line for line in ONE_PRINT.splitlines() if line not in ("T0", "T1"))
        assert _one_print_faults(one_color, tools=2) == ["prints every copy in one filament"]

    def test_a_pseudo_tool_is_not_a_second_filament(self):
        """Bambu's start routine selects ``T1000``, which is not a tray: a
        file that prints every copy in its one filament is still told so."""
        one_color = "\n".join(line for line in ONE_PRINT.splitlines() if line != "T1")
        assert _one_print_faults("T1000\n" + one_color, tools=2) == ["prints every copy in one filament"]

    def test_a_file_with_no_layers_is_caught(self):
        assert _one_print_faults("G28\nM104 S200\n", tools=2) == ["holds no layers Kiln can read"]


def _triangle_stl(path) -> str:
    import struct

    with open(path, "wb") as f:
        f.write(b"\x00" * 80)
        f.write(struct.pack("<I", 1))
        f.write(struct.pack("<3f", 0, 0, 1))
        f.write(struct.pack("<3f", 0, 0, 0))
        f.write(struct.pack("<3f", 10, 0, 0))
        f.write(struct.pack("<3f", 5, 10, 0))
        f.write(struct.pack("<H", 0))
    return str(path)


class TestSliceMulticolorCopies:
    """Tests for slice_multicolor_copies (mocked slicer)."""

    def test_count_less_than_2_raises(self):
        with pytest.raises(ValueError, match="count must be >= 2"):
            slice_multicolor_copies("/tmp/model.stl", 1)

    def _sliced(self, tmp_path, gcode: str, count: int = 2, slicer: str = "orcaslicer"):
        calls = []

        def one_plate(input_path, **kwargs):
            calls.append(input_path)
            os.makedirs(kwargs["output_dir"], exist_ok=True)
            out_path = os.path.join(kwargs["output_dir"], "plate.gcode")
            with open(out_path, "w") as f:
                f.write(gcode)
            return SliceResult(success=True, output_path=out_path, slicer=slicer, message="OK")

        with patch("kiln.slicer.slice_file", side_effect=one_plate):
            result = slice_multicolor_copies(
                _triangle_stl(tmp_path / "cube.stl"), count, output_dir=str(tmp_path / "out"),
            )
        return result, calls

    def test_the_copies_are_sliced_once_as_one_plate_and_the_slicers_file_is_handed_over(self, tmp_path):
        result, calls = self._sliced(tmp_path, ONE_PRINT)

        assert len(calls) == 1 and calls[0].endswith(".3mf"), calls
        assert result.success is True and os.path.isfile(result.output_path)
        assert result.output_path.endswith("cube_multicolor.gcode")
        with open(result.output_path) as f:
            # The one line under the slicer's first says Kiln prepared the file (kiln.made_with).
            first, said, rest = f.read().split("\n", 2)
            assert said.startswith("; kiln_prepared_with = Kiln ")
            assert f"{first}\n{rest}".startswith(ONE_PRINT)

    def test_a_plate_that_came_back_in_one_filament_is_refused_in_plain_words(self, tmp_path):
        one_color = "\n".join(line for line in ONE_PRINT.splitlines() if line not in ("T0", "T1"))
        with pytest.raises(SlicerError) as refused:
            self._sliced(tmp_path, one_color, slicer="prusaslicer")
        said = str(refused.value)
        assert "prints every copy in one filament, so it is not handed over" in said
        assert "OrcaSlicer and Bambu Studio give each copy its own filament" in said
        assert not os.path.exists(tmp_path / "out" / "cube_multicolor.gcode")

    def test_whole_prints_end_to_end_are_never_handed_over(self, tmp_path):
        with pytest.raises(SlicerError, match="stops or starts over part-way through"):
            self._sliced(tmp_path, ONE_PRINT + ONE_PRINT)
        assert not os.path.exists(tmp_path / "out" / "cube_multicolor.gcode")


class TestCrashAfterFinishing:
    """A slicer killed by a signal AFTER writing complete G-code must not
    read as failure.  Salvage is narrow: signal deaths only, and only with
    the summary footer present; a reported error exit never salvages.
    """

    def _run(self, tmp_path, returncode, gcode_body, *, stale_body=None):
        stl = tmp_path / "model.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")
        out_dir = tmp_path / "output"
        out_dir.mkdir()
        expected_out = out_dir / "model.gcode"
        if stale_body is not None:
            # Leftover from a previous slice of the same model: the output
            # path is deterministic (input stem into the output dir), so
            # this is exactly what a crashed run finds already on disk.
            expected_out.write_text(stale_body)

        mock_run = MagicMock()
        mock_run.returncode = returncode
        mock_run.stdout = "Slicing result exported"
        mock_run.stderr = ""

        def fake_slicer_run(*args, **kwargs):
            # The mocked slicer writes DURING the run, as the real one does.
            # An earlier version of this helper wrote the file up front,
            # which made a stale leftover indistinguishable from fresh
            # output — the blindness that let the crash-salvage certify a
            # previous model's toolpath as this run's success.
            if gcode_body is not None:
                expected_out.write_text(gcode_body)
            return mock_run

        with patch("kiln.slicer.find_slicer") as mock_find:
            mock_find.return_value = SlicerInfo(
                path="/usr/bin/prusa-slicer", name="prusa-slicer"
            )
            with patch("subprocess.run", side_effect=fake_slicer_run):
                return slice_file(str(stl), output_dir=str(out_dir))

    def test_signal_death_with_complete_output_is_salvaged(self, tmp_path):
        result = self._run(
            tmp_path, -11,
            "G1 X1\nT1\nG1 X2\n; filament used [mm] = 427.40, 418.04\n; end\n",
        )
        assert result.success is True
        assert "signal 11" in result.message
        assert "verified complete" in result.message

    def test_signal_death_with_truncated_output_still_fails(self, tmp_path):
        with pytest.raises(SlicerError, match="crashed and made no file"):
            self._run(tmp_path, -11, "G1 X1\nG1 X2\n")  # no footer — died mid-write

    def test_error_exit_never_salvages_even_with_complete_output(self, tmp_path):
        """A REPORTED error is the slicer telling us something went wrong —
        a complete-looking file does not overrule it."""
        with pytest.raises(SlicerError, match="stopped with an error and made no file"):
            self._run(
                tmp_path, 1,
                "G1 X1\n; filament used [mm] = 100.00\n",
            )

    def test_signal_death_with_no_output_still_fails(self, tmp_path):
        with pytest.raises(SlicerError, match="crashed and made no file"):
            self._run(tmp_path, -11, None)

    def test_stale_gcode_from_a_previous_run_is_not_salvaged(self, tmp_path):
        """A slicer killed BEFORE writing anything must fail even though a
        previous run's complete file sits at the deterministic output path.
        Salvaging that file returns the PREVIOUS model's toolpath with
        success=True — and that path feeds start_print, so the failure
        mode is a real print of the wrong geometry."""
        with pytest.raises(SlicerError, match="crashed and made no file"):
            self._run(
                tmp_path, -11, None,
                stale_body="G1 X9\n; filament used [mm] = 99.00\n; end\n",
            )

    def test_stale_gcode_survives_alongside_a_fresh_salvage(self, tmp_path):
        """A leftover file must not poison the LEGITIMATE salvage either:
        when this run does write complete G-code before the signal death,
        the fresh output wins."""
        result = self._run(
            tmp_path, -11,
            "G1 X1\nT1\n; filament used [mm] = 427.40\n; end\n",
            stale_body="G1 X9\n; filament used [mm] = 99.00\n; end\n",
        )
        assert result.success is True
        assert "verified complete" in result.message

    def test_stale_gcode_does_not_mask_an_exit_zero_run_that_wrote_nothing(
        self, tmp_path
    ):
        """Same leftover, non-signal shape: a slicer that exits 0 without
        writing must not have last run's file vouch for it."""
        with pytest.raises(SlicerError, match="finished without writing a file"):
            self._run(
                tmp_path, 0, None,
                stale_body="G1 X9\n; filament used [mm] = 99.00\n; end\n",
            )


# ---------------------------------------------------------------------------
# Every bundled profile must survive a real slicer
# ---------------------------------------------------------------------------


def _real_prusaslicer() -> str | None:
    """A PrusaSlicer binary on this machine, or None."""
    import shutil

    for name in ("prusa-slicer", "PrusaSlicer", "prusaslicer"):
        found = shutil.which(name)
        if found:
            return found
    mac = "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer"
    return mac if os.path.isfile(mac) and os.access(mac, os.X_OK) else None


def _write_cube(path: str, size: float = 20.0) -> str:
    """Smallest printable solid: a binary-STL cube."""
    import struct

    v = [
        (0, 0, 0), (size, 0, 0), (size, size, 0), (0, size, 0),
        (0, 0, size), (size, 0, size), (size, size, size), (0, size, size),
    ]
    faces = [
        (0, 3, 2), (0, 2, 1), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
        (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
    ]
    with open(path, "wb") as fh:
        fh.write(b"\0" * 80)
        fh.write(struct.pack("<I", len(faces)))
        for a, b, c in faces:
            fh.write(struct.pack("<3f", 0, 0, 0))
            for i in (a, b, c):
                fh.write(struct.pack("<3f", *v[i]))
            fh.write(struct.pack("<H", 0))
    return path


@pytest.mark.skipif(_real_prusaslicer() is None, reason="needs a real PrusaSlicer")
class TestBundledProfilesActuallySlice:
    """Drive the real binary to confirm each bundled profile actually
    produces G-code; mocked subprocess calls cannot check that.
    """

    def _slice(self, printer_id: str, tmp_path) -> str:
        from kiln.slicer_profiles import resolve_slicer_profile

        tmp_path = Path(tmp_path)
        tmp_path.mkdir(parents=True, exist_ok=True)
        stl = _write_cube(str(tmp_path / "cube.stl"))
        result = slice_file(
            stl,
            profile=resolve_slicer_profile(printer_id),
            slicer_path=_real_prusaslicer(),
            output_dir=str(tmp_path / "out"),
            output_name=f"{printer_id}.gcode",
            timeout=300,
        )
        return result.output_path

    @pytest.mark.parametrize(
        "printer_id",
        [
            "bambu_a1", "bambu_a1_mini", "bambu_a2l", "bambu_h2s", "bambu_p1p",
            "bambu_p1s", "bambu_p2s", "bambu_x1c", "bambu_x1e",
        ],
    )
    def test_relative_e_profile_produces_gcode(self, printer_id, tmp_path) -> None:
        """All nine, not just the two that happened to declare layer_gcode."""
        assert os.path.getsize(self._slice(printer_id, tmp_path)) > 0

    def test_p2s_gcode_is_relative_e_and_resets_each_layer(self, tmp_path, served_roster_records) -> None:
        """The output is correct, not merely non-empty."""
        import re

        body = Path(self._slice("bambu_p2s", tmp_path)).read_text(encoding="utf-8")
        assert re.search(r"^M83", body, re.M), "expected relative extrusion"
        assert not re.search(r"^M82", body, re.M), "absolute extrusion leaked in"
        layers = body.count(";LAYER_CHANGE")
        resets = len(re.findall(r"^G92 E0", body, re.M))
        assert layers > 1
        assert resets >= layers - 1, f"{resets} E resets across {layers} layers"

    @pytest.mark.slow
    def test_every_prusaslicer_profile_in_the_bundle(self, tmp_path) -> None:
        """The wider net: any profile we tell users to slice with must slice.

        A printer that starts only a file its maker's slicer made is the one
        exception: PrusaSlicer named for it is refused with that reason, and
        no file is written.
        """
        from kiln.maker_slicer import NEEDS_MAKER_SLICER
        from kiln.slicer_profiles import get_slicer_profile, list_slicer_profiles

        failed, sliced, sent_to_maker = [], [], []
        for pid in list_slicer_profiles():
            if get_slicer_profile(pid).slicer != "prusaslicer":
                continue
            try:
                assert os.path.getsize(self._slice(pid, tmp_path / pid)) > 0
                sliced.append(pid)
            except Exception as exc:  # noqa: BLE001
                if getattr(exc, "code", None) == NEEDS_MAKER_SLICER:
                    assert not list((tmp_path / pid / "out").glob("*.gcode")), f"{pid}: refused, and a file was written"
                    sent_to_maker.append(pid)
                    continue
                failed.append(f"{pid}: {str(exc)[:80]}")
        assert not failed, "bundled profiles that cannot slice:\n" + "\n".join(failed)
        assert sliced, "no bundled profile was sliced"
        assert len(sent_to_maker) < len(sliced), f"most profiles were sent to another slicer: {sent_to_maker}"


# ---------------------------------------------------------------------------
# CLI dialect detection
# ---------------------------------------------------------------------------


class TestSlicerCliFamily:
    """Kiln builds one argv shape; it must know when that shape is wrong.

    ``slice_file`` emits ``--export-gcode/--output/--load``, which OrcaSlicer
    and BambuStudio do not have.  Those users used to reach the subprocess and
    get ``Invalid option --export-gcode`` and exit 254 from a tool that had
    just told them it found their slicer.
    """

    def _info(self, path, version=None, name=None):
        from kiln.slicer import SlicerInfo

        return SlicerInfo(path=path, name=name or os.path.basename(path).lower(), version=version)

    def test_orca_banner_is_bambu_family(self):
        from kiln.slicer import slicer_cli_family

        assert slicer_cli_family(self._info("/x/OrcaSlicer", "OrcaSlicer-2.3.2:")) == "bambu"

    def test_bambustudio_is_recognized_by_filename(self):
        """Its --version is itself an invalid option, so the banner is a log line."""
        from kiln.slicer import slicer_cli_family

        banner = "[2026-08-11 03:39:29] [trace] Initializing StaticPrintConfigs"
        assert slicer_cli_family(self._info("/x/BambuStudio", banner)) == "bambu"

    def test_banner_beats_filename(self):
        """A binary named orca-slicer that reports PrusaSlicer is a PrusaSlicer."""
        from kiln.slicer import slicer_cli_family

        info = self._info("/x/orca-slicer", "PrusaSlicer-2.9.4 based on Slic3r (with GUI support)")
        assert slicer_cli_family(info) == "prusa"

    def test_prusaslicer_banner_mentioning_slic3r_is_prusa(self):
        from kiln.slicer import slicer_cli_family

        info = self._info("/x/PrusaSlicer", "PrusaSlicer-2.9.4 based on Slic3r (with GUI support)")
        assert slicer_cli_family(info) == "prusa"

    def test_unknown_binary_falls_open_to_prusa(self):
        """No banner and no recognisable name keeps the pre-existing path."""
        from kiln.slicer import slicer_cli_family

        assert slicer_cli_family(self._info("/x/mystery", None)) == "prusa"

    def test_slice_file_runs_the_orca_dialect_not_the_slic3r_one(self, tmp_path):
        """An Orca binary is DRIVEN now, and never handed a Slic3r flag.

        This replaces the refusal that stood here while the Orca command line
        was unimplemented.  What it asserts is the part that must not regress:
        the dialects are never mixed.  Whether the argv it builds actually
        slices is a question no mock can answer — ``test_slicer_orca.py``
        drives the real binary for that.
        """
        from kiln.slicer import SlicerInfo

        stl = _write_cube(str(tmp_path / "cube.stl"))
        fake = SlicerInfo(path="/x/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2:")
        seen: dict = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            work = cmd[cmd.index("--outputdir") + 1]
            with open(os.path.join(work, "plate_1.gcode"), "w") as fh:
                fh.write("G28\n; filament used [mm] = 1\n")
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("kiln.slicer.find_slicer", return_value=fake), \
             patch("kiln.slicer.subprocess.run", side_effect=fake_run):
            result = slice_file(stl, output_dir=str(tmp_path / "out"))

        assert result.success is True
        assert "--slice" in seen["cmd"]
        assert not {"--export-gcode", "--output", "--load"} & set(seen["cmd"])

    def test_not_found_message_names_every_slicer_kiln_can_drive(self):
        """The advice has to match the capability, and has been wrong both ways.

        It first offered "PrusaSlicer or OrcaSlicer" while every command Kiln
        built was PrusaSlicer-only, sending the group most likely to own
        OrcaSlicer — Bambu owners — into a wall.  The fix for that named
        PrusaSlicer alone, which went stale the moment the Orca command line
        landed: a user with nothing installed was told to install one of the
        two slicers that would now work.

        So this asserts the invariant rather than either specific list: the
        message names each dialect ``slice_file`` can actually run.
        """
        with patch("shutil.which", return_value=None), \
             patch("kiln.slicer._MACOS_PATHS", []), \
             patch.dict(os.environ, {}, clear=True):
            with pytest.raises(SlicerNotFoundError) as exc:
                find_slicer()
        message = str(exc.value).lower()
        assert "prusaslicer" in message
        assert "orcaslicer" in message


@pytest.mark.skipif(_real_prusaslicer() is None, reason="needs a real PrusaSlicer")
class TestRealBinariesClassifyCorrectly:
    """The false-positive risk is the whole concern: never refuse a PrusaSlicer."""

    def test_real_prusaslicer_is_prusa_family(self):
        from kiln.slicer import find_slicer, slicer_cli_family

        assert slicer_cli_family(find_slicer(_real_prusaslicer())) == "prusa"

    @pytest.mark.parametrize(
        "app", ["/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer",
                pytest.param(BAMBU_STUDIO, marks=skip_unless_wanted())],
    )
    def test_real_bambu_family_binaries(self, app):
        from kiln.slicer import find_slicer, slicer_cli_family

        if not os.path.isfile(app):
            pytest.skip(f"{os.path.basename(app)} not installed")
        assert slicer_cli_family(find_slicer(app)) == "bambu"


class TestTheSliceNamesTheMeshItStaged:
    """Every slice door spreads or nests ``SliceResult.to_dict()``, so the
    one place to say which mesh the stage shows is here: the mesh the
    slicer was handed, absolute — the centered copy when the bed-fit gate
    moved it, the painted 3MF when that is what was sliced."""

    def test_the_result_carries_stage_mesh_path(self, tmp_path):
        stl = tmp_path / "benchy.stl"
        stl.write_bytes(b"solid test\nendsolid test\n")
        out_dir = tmp_path / "output"
        expected_out = out_dir / "benchy.gcode"
        mock_run = MagicMock()
        mock_run.returncode = 0
        mock_run.stdout = "Done"
        mock_run.stderr = ""

        def fake_slicer_run(*args, **kwargs):
            expected_out.write_text("; gcode")
            return mock_run

        with patch("kiln.slicer.find_slicer") as mock_find:
            mock_find.return_value = SlicerInfo(
                path="/usr/bin/prusa-slicer", name="prusa-slicer", version="2.7.1"
            )
            with patch("subprocess.run", side_effect=fake_slicer_run):
                out_dir.mkdir()
                result = slice_file(str(stl), output_dir=str(out_dir))

        assert result.stage_mesh_path == str(stl.resolve())
        assert result.to_dict()["stage_mesh_path"] == str(stl.resolve())


class TestASlicerStopIsSaidInPlainWords:
    """A slicer's own crash text stays out of the person's sentence and is kept as detail."""

    CRASH = (
        "libc++abi: terminating due to uncaught exception of type Slic3r::ConfigurationError: "
        "printer model Bambu Lab X2D has no multi-diameter rule set."
    )

    def test_a_programs_error_text_stays_out_of_the_sentence_and_in_the_detail(self):
        from kiln.slicer import slicer_stopped

        stopped = slicer_stopped(-6, self.CRASH)
        said = str(stopped)
        assert said.startswith("The slicer crashed and made no file.")
        assert "libc++abi" not in said and "Slic3r" not in said and "report_issue" in said
        assert stopped.program_said == self.CRASH

    def test_the_reply_carries_the_programs_words_as_detail(self):
        import kiln.server as srv
        from kiln.slicer import slicer_stopped

        try:
            raise slicer_stopped(-6, self.CRASH)
        except SlicerError as exc:
            reply = srv._error_dict(f"Kiln couldn't slice the model: {exc}.", code="SLICER_ERROR")
        assert "libc++abi" not in reply["error"]["message"]
        assert "no multi-diameter rule set" in reply["error"]["detail"]
        assert reply["error"]["message"].endswith("`report_issue`.")

    def test_a_plain_reason_is_said(self):
        from kiln.slicer import slicer_stopped

        said = str(slicer_stopped(1, "All objects are outside of the print volume."))
        assert said == (
            "The slicer stopped with an error and made no file. It said: All objects are outside of the print volume."
        )

    def test_a_slicers_refusal_naming_its_own_settings_is_still_said(self):
        """A slicer's refusal that names one of its own settings is said to the person."""
        from kiln.slicer import slicer_stopped

        said = str(slicer_stopped(0, "The Wipe Tower currently requires relative extruder addressing (use_relative_e_distances=1)."))
        assert "relative extruder addressing" in said and "report_issue" not in said
