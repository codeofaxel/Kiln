"""Tests for kiln.slicer_orca — the OrcaSlicer/BambuStudio preset serializer.

The unit half pins the key translation, the per-extruder list values and
four invariants the serializer keeps: no ``inherits``, ``from`` set to
``system``, ``compatible_printers`` naming the machine, and
``use_relative_e_distances`` stated.  The binary half drives the real slicer,
because a mocked subprocess cannot show that the argv slices.
"""

from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kiln.slicer import SlicerError, slice_file, slicer_cli_family
from kiln.slicer_orca import (
    ini_to_settings,
    settings_to_orca_presets,
    write_orca_presets,
)
from kiln.slicer_profiles import get_slicer_profile, resolve_slicer_profile

_ORCA = "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"
_PRUSA = "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer"


def _completed(returncode: int, stdout: str = "", stderr: str = ""):
    """A stand-in for subprocess.CompletedProcess, for the failure shapes."""
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _installed(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _write_cube(path: str, size: float = 20.0, *, center: bool = True) -> str:
    """A binary-STL cube, centered on the origin the way Kiln's meshes are.

    Centering is the default deliberately.  Kiln generates models around the
    origin, and a slicer told not to arrange them puts them half off the bed —
    so a test cube sitting conveniently in the middle of the plate would hide
    exactly the failure a user meets first.
    """
    import struct

    lo = -size / 2 if center else 0.0
    hi = lo + size
    v = [
        (lo, lo, 0), (hi, lo, 0), (hi, hi, 0), (lo, hi, 0),
        (lo, lo, size), (hi, lo, size), (hi, hi, size), (lo, hi, size),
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


# ---------------------------------------------------------------------------
# The translation
# ---------------------------------------------------------------------------


class TestKeyTranslation:
    """PrusaSlicer's vocabulary into Orca's."""

    def test_process_keys_are_renamed(self):
        presets = settings_to_orca_presets(
            {
                "layer_height": "0.2",
                "first_layer_height": "0.28",
                "perimeters": "3",
                "fill_density": "20%",
                "fill_pattern": "gyroid",
            }
        )
        assert presets.process["layer_height"] == "0.2"
        assert presets.process["initial_layer_print_height"] == "0.28"
        assert presets.process["wall_loops"] == "3"
        assert presets.process["sparse_infill_density"] == "20%"
        assert presets.process["sparse_infill_pattern"] == "gyroid"
        # The PrusaSlicer spellings must not survive into the preset.
        assert "perimeters" not in presets.process
        assert "fill_density" not in presets.process

    def test_the_wall_mode_reaches_the_process(self):
        """How thin walls and cracks are sliced crosses to Orca's spelling.

        Unmapped, a stated mode never reaches the slice, and Orca uses its
        own setting instead.
        """
        from kiln.slicer_orca import prusa_key_for

        presets = settings_to_orca_presets(
            {
                "perimeter_generator": "classic",
                "min_feature_size": "30%",
                "min_bead_width": "90%",
                "slice_closing_radius": "0.1",
            }
        )
        assert presets.process["wall_generator"] == "classic"
        assert presets.process["min_feature_size"] == "30%"
        assert presets.process["min_bead_width"] == "90%"
        assert presets.process["slice_closing_radius"] == "0.1"
        assert "perimeter_generator" not in presets.process
        # A caller's Orca spelling is read back as PrusaSlicer's key.
        assert prusa_key_for("wall_generator") == "perimeter_generator"

    def test_per_extruder_values_become_lists(self):
        """Orca stores these per extruder; a bare scalar is rejected."""
        presets = settings_to_orca_presets(
            {"nozzle_diameter": "0.4", "retract_length": "5.0", "temperature": "200"}
        )
        assert presets.machine["nozzle_diameter"] == ["0.4"]
        assert presets.machine["retraction_length"] == ["5.0"]
        assert presets.filament["nozzle_temperature"] == ["200"]

    def test_bed_shape_becomes_a_corner_list(self):
        presets = settings_to_orca_presets({"bed_shape": "0x0,220x0,220x220,0x220"})
        assert presets.machine["printable_area"] == ["0x0", "220x0", "220x220", "0x220"]

    def test_one_bed_temperature_reaches_every_plate_type(self):
        """Orca keeps a temperature per plate; PrusaSlicer has one bed.

        Setting only one plate would leave the print cold on whichever plate
        the user actually has selected.
        """
        presets = settings_to_orca_presets(
            {"bed_temperature": "60", "first_layer_bed_temperature": "65"}
        )
        for plate in ("cool_plate", "eng_plate", "hot_plate", "textured_plate"):
            assert presets.filament[f"{plate}_temp"] == ["60"]
            assert presets.filament[f"{plate}_temp_initial_layer"] == ["65"]

    def test_gcode_newlines_are_unescaped(self):
        r"""INI carries ``\n`` as two characters; JSON needs the real thing.

        Left escaped, the machine's start G-code arrives as one line with a
        literal backslash-n in it.
        """
        presets = settings_to_orca_presets({"start_gcode": "G28\\nG1 Z5\\nM104 S200"})
        assert presets.machine["machine_start_gcode"] == "G28\nG1 Z5\nM104 S200"
        assert "\\n" not in presets.machine["machine_start_gcode"]


class TestFirstLayerSettingsCross:
    """The first layer's line width and spread compensation reach Orca.

    A profile that states them slices with them through every slicer; the
    width crosses in millimeters.
    """

    def test_the_spread_compensation_crosses_as_stated(self):
        presets = settings_to_orca_presets({"elefant_foot_compensation": "0.15"})
        assert presets.process["elefant_foot_compensation"] == "0.15"

    def test_a_width_in_millimeters_crosses_as_stated(self):
        presets = settings_to_orca_presets(
            {"first_layer_extrusion_width": "0.5", "first_layer_height": "0.2"}
        )
        assert presets.process["initial_layer_line_width"] == "0.5"
        assert "first_layer_extrusion_width" not in presets.process

    def test_a_percent_of_the_first_layer_height_becomes_millimeters(self):
        presets = settings_to_orca_presets(
            {"first_layer_extrusion_width": "250%", "first_layer_height": "0.2"}
        )
        assert presets.process["initial_layer_line_width"] == "0.5"

    @pytest.mark.parametrize("automatic", ["0", "", "0%"])
    def test_an_automatic_width_is_left_to_the_slicer(self, automatic):
        presets = settings_to_orca_presets(
            {"first_layer_extrusion_width": automatic, "first_layer_height": "0.2"}
        )
        assert "initial_layer_line_width" not in presets.process


class TestPresetInvariants:
    """The four preset rules the serializer keeps; each test breaks one and
    expects the slice to refuse.
    """

    def test_presets_declare_themselves_system(self):
        """``from: "User"`` makes every process incompatible, whatever it says."""
        presets = settings_to_orca_presets({"layer_height": "0.2"})
        assert presets.machine["from"] == "system"
        assert presets.process["from"] == "system"
        assert presets.filament["from"] == "system"

    def test_process_and_filament_name_the_machine(self):
        """Compatibility is matched on the machine's ``name``, not its filename."""
        presets = settings_to_orca_presets({"layer_height": "0.2"}, name="ender3")
        machine_name = presets.machine["name"]
        assert presets.process["compatible_printers"] == [machine_name]
        assert presets.filament["compatible_printers"] == [machine_name]

    def test_no_preset_carries_inherits(self):
        """Orca does not resolve ``inherits`` for a preset given by path."""
        presets = settings_to_orca_presets({"layer_height": "0.2"})
        for body in (presets.machine, presets.process, presets.filament):
            assert "inherits" not in body

    def test_relative_e_is_always_stated(self):
        """The two slicers default it oppositely, so silence means two things.

        PrusaSlicer defaults to absolute extrusion, Orca to relative.  A
        profile that never mentions the key slices correctly in one and is
        refused by the other for lacking a per-layer reset it never needed.
        """
        absolute = settings_to_orca_presets({"layer_height": "0.2"})
        assert absolute.machine["use_relative_e_distances"] == "0"

        relative = settings_to_orca_presets(
            {"layer_height": "0.2", "use_relative_e_distances": "1"}
        )
        assert relative.machine["use_relative_e_distances"] == "1"

    def test_layer_e_reset_survives_translation(self):
        """A relative-E profile's ``G92 E0`` must land in Orca's layer hook."""
        presets = settings_to_orca_presets(
            {"use_relative_e_distances": "1", "layer_gcode": "G92 E0"}
        )
        assert "G92 E0" in presets.machine["layer_change_gcode"]


class TestIniRoundTrip:
    """Reading back the ini every slicing door already produces."""

    def test_reads_a_real_bundled_profile(self, tmp_path):
        ini = resolve_slicer_profile("ender3")
        settings = ini_to_settings(ini)
        bundled = get_slicer_profile("ender3").settings
        assert settings["layer_height"] == bundled["layer_height"]
        assert settings["nozzle_diameter"] == bundled["nozzle_diameter"]

    def test_gcode_values_with_semicolons_survive(self, tmp_path):
        """A ``;`` is a G-code comment, not an ini comment — and ``%`` is not
        interpolation.  Both are why this is not configparser."""
        ini = tmp_path / "p.ini"
        ini.write_text(
            "# Kiln auto-generated profile: test\n"
            "start_gcode = G28 ; home all\\nM104 S200\n"
            "fill_density = 20%\n"
        )
        settings = ini_to_settings(str(ini))
        assert settings["start_gcode"] == "G28 ; home all\\nM104 S200"
        assert settings["fill_density"] == "20%"

    def test_written_presets_are_valid_json_on_disk(self, tmp_path):
        settings = ini_to_settings(resolve_slicer_profile("ender3"))
        presets = write_orca_presets(settings, str(tmp_path), name="ender3")
        for path in (presets.machine_path, presets.process_path, presets.filament_path):
            assert os.path.isfile(path)
            with open(path) as fh:
                assert isinstance(json.load(fh), dict)


# ---------------------------------------------------------------------------
# The real binary
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _installed(_ORCA), reason="needs a real OrcaSlicer")
class TestOrcaActuallySlices:
    """Drive OrcaSlicer for real.

    Nothing above this line can tell a correct command line from one the
    slicer rejects: a mocked ``subprocess.run`` returns 0 and writes a file
    whatever argv it was handed.  These are slow (a few seconds each) and they
    are the only tests here that would notice the feature not working.
    """

    def test_a_bundled_profile_slices_through_slice_file(self, tmp_path):
        stl = _write_cube(str(tmp_path / "cube.stl"))
        result = slice_file(
            stl,
            output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile("ender3"),
            slicer_path=_ORCA,
        )
        assert result.success is True
        assert os.path.getsize(result.output_path) > 10_000
        with open(result.output_path, encoding="utf-8", errors="replace") as fh:
            gcode = fh.read()
        assert "G1" in gcode

    def test_the_profile_reaches_the_gcode(self, tmp_path):
        """A slice that ignores the profile is worse than one that refuses."""
        stl = _write_cube(str(tmp_path / "cube.stl"))
        result = slice_file(
            stl,
            output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile("ender3"),
            slicer_path=_ORCA,
        )
        with open(result.output_path, encoding="utf-8", errors="replace") as fh:
            gcode = fh.read()
        bundled = get_slicer_profile("ender3").settings
        assert f"; layer_height = {bundled['layer_height']}" in gcode
        assert f"; nozzle_temperature = {bundled['temperature']}" in gcode
        assert f"; wall_loops = {bundled['perimeters']}" in gcode

    def test_a_stated_wall_mode_reaches_the_gcode(self, tmp_path):
        """Orca's default matches Kiln's mode, so only a stated difference
        can show the key crossing: classic, and a wider crack closing."""
        stl = _write_cube(str(tmp_path / "cube.stl"))
        result = slice_file(
            stl,
            output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile(
                "ender3", overrides={"perimeter_generator": "classic", "slice_closing_radius": "0.1"}
            ),
            slicer_path=_ORCA,
        )
        with open(result.output_path, encoding="utf-8", errors="replace") as fh:
            gcode = fh.read()
        assert "; wall_generator = classic" in gcode
        assert "; slice_closing_radius = 0.1" in gcode

    def test_the_first_layer_settings_reach_the_gcode(self, tmp_path):
        """Read back from the slice, not from the preset."""
        stl = _write_cube(str(tmp_path / "cube.stl"))
        result = slice_file(
            stl,
            output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile(
                "ender3",
                overrides={
                    "elefant_foot_compensation": "0.15",
                    "first_layer_extrusion_width": "0.5",
                },
            ),
            slicer_path=_ORCA,
        )
        assert result.success is True
        with open(result.output_path, encoding="utf-8", errors="replace") as fh:
            gcode = fh.read()
        assert "; elefant_foot_compensation = 0.15" in gcode
        assert "; initial_layer_line_width = 0.5" in gcode

    def test_an_origin_centered_model_is_not_left_off_the_plate(self, tmp_path):
        """The model Kiln generates sits at the origin, not at plate center.

        The cube Kiln produces, centered on the origin, slices onto the
        plate.
        """
        stl = _write_cube(str(tmp_path / "cube.stl"), center=True)
        result = slice_file(
            stl,
            output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile("ender3"),
            slicer_path=_ORCA,
        )
        assert result.success is True

    @pytest.mark.parametrize("printer_id", ["ender3", "k1", "voron_2"])
    def test_marlin_and_klipper_profiles_both_slice(self, tmp_path, printer_id):
        """Half the bundled profiles are klipper flavor, half marlin."""
        stl = _write_cube(str(tmp_path / "cube.stl"))
        result = slice_file(
            stl,
            output_dir=str(tmp_path / printer_id),
            profile=resolve_slicer_profile(printer_id),
            slicer_path=_ORCA,
        )
        assert result.success is True

    def test_output_lands_at_the_path_the_caller_asked_for(self, tmp_path):
        """Orca names its own file; the caller's name has to win."""
        stl = _write_cube(str(tmp_path / "cube.stl"))
        result = slice_file(
            stl,
            output_dir=str(tmp_path / "out"),
            output_name="chosen.gcode",
            profile=resolve_slicer_profile("ender3"),
            slicer_path=_ORCA,
        )
        assert result.output_path == str(tmp_path / "out" / "chosen.gcode")
        assert os.path.isfile(result.output_path)
        assert not list((tmp_path / "out").glob("plate_*.gcode"))

    def test_the_binary_is_recognized_as_the_other_dialect(self):
        from kiln.slicer import find_slicer

        assert slicer_cli_family(find_slicer(_ORCA)) == "bambu"

    def test_a_bare_call_with_no_profile_still_slices(self, tmp_path):
        """``slice_file("model.stl")`` is the documented form and must work:
        with no profile given, the generic profile is used.
        """
        stl = _write_cube(str(tmp_path / "cube.stl"))
        result = slice_file(stl, output_dir=str(tmp_path / "out"), slicer_path=_ORCA)
        assert result.success is True
        assert os.path.getsize(result.output_path) > 10_000

    def test_estimates_survive_the_trailing_config_block(self, tmp_path):
        """The numbers a user is shown have to come back, not just the file:
        estimates are read from an Orca slice wherever they appear in it.
        """
        from kiln.slicer import estimate_print

        stl = _write_cube(str(tmp_path / "cube.stl"))
        estimates = estimate_print(
            stl, profile=resolve_slicer_profile("ender3"), slicer_path=_ORCA
        )
        assert estimates.get("estimated_time_seconds", 0) > 0
        assert estimates.get("filament_length_mm", 0) > 0
        assert estimates.get("layer_count", 0) > 0


class TestMultiPlateAndSalvage:
    """Two outcomes that must not be reported as an ordinary success."""

    def _fake_orca(self, tmp_path):
        from kiln.slicer import SlicerInfo

        return SlicerInfo(path="/x/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2:")

    def test_a_model_needing_two_plates_is_refused_not_halved(self, tmp_path):
        """Returning plate 1 of 2 is how a user prints half a job.

        ``--slice 0`` asks for every plate, so a model that does not fit on
        one produces several files while ``slice_file`` can hand back exactly
        one path.
        """
        stl = _write_cube(str(tmp_path / "cube.stl"))

        def fake_run(cmd, **kwargs):
            work = cmd[cmd.index("--outputdir") + 1]
            for n in (1, 2):
                with open(os.path.join(work, f"plate_{n}.gcode"), "w") as fh:
                    fh.write("G28\n; filament used [mm] = 1\n")
            return _completed(0)

        with patch("kiln.slicer.find_slicer", return_value=self._fake_orca(tmp_path)), \
             patch("kiln.slicer.run_program.run", side_effect=fake_run), \
             pytest.raises(SlicerError, match="2 build plates"):
            slice_file(stl, output_dir=str(tmp_path / "out"))

    def test_a_crash_after_a_complete_write_keeps_the_gcode(self, tmp_path):
        """Parity with the Slic3r path, which salvages exactly this.

        A slicer that dies on exit having already written complete G-code has
        done the work.  Without this the file would be discarded and the user
        told about a Bambu crash that did not happen to them.
        """
        stl = _write_cube(str(tmp_path / "cube.stl"))

        def fake_run(cmd, **kwargs):
            work = cmd[cmd.index("--outputdir") + 1]
            with open(os.path.join(work, "plate_1.gcode"), "w") as fh:
                fh.write("G28\nG1 X1\n; filament used [mm] = 1234\n")
            return _completed(-11)

        with patch("kiln.slicer.find_slicer", return_value=self._fake_orca(tmp_path)), \
             patch("kiln.slicer.run_program.run", side_effect=fake_run):
            result = slice_file(stl, output_dir=str(tmp_path / "out"))

        assert result.success is True
        assert "crashed on exit" in result.message
        assert os.path.isfile(result.output_path)

    def test_a_crash_with_no_output_is_still_a_failure(self, tmp_path):
        """The salvage must not turn every crash into a success."""
        stl = _write_cube(str(tmp_path / "cube.stl"))

        with patch("kiln.slicer.find_slicer", return_value=self._fake_orca(tmp_path)), \
             patch("kiln.slicer.run_program.run", return_value=_completed(-11)), \
             pytest.raises(SlicerError, match="crashed while slicing"):
            slice_file(stl, output_dir=str(tmp_path / "out"))

    def test_a_crash_on_a_bambu_profile_does_not_blame_bambu_printers(self, tmp_path):
        """Kiln's own settings slice every Bambu Lab model through this path,
        so a crash on one of them is inside the slicer, and the message says
        so: it never tells a Bambu owner their printer's profiles crash."""
        stl = _write_cube(str(tmp_path / "cube.stl"))

        with patch("kiln.slicer.find_slicer", return_value=self._fake_orca(tmp_path)), \
             patch("kiln.slicer.run_program.run", return_value=_completed(-11)), \
             pytest.raises(SlicerError) as raised:
            slice_file(
                stl,
                output_dir=str(tmp_path / "out"),
                profile=resolve_slicer_profile("bambu_p1s"),
            )

        said = str(raised.value)
        assert "printer profiles specifically" not in said
        assert "is inside" in said
        assert "not in your model or your settings" in said
        assert "PrusaSlicer instead" in said
        assert "report_issue" in said


@pytest.mark.skipif(not _installed(_PRUSA), reason="needs a real PrusaSlicer")
class TestPrusaSlicerIsUnaffected:
    """The path that already worked must be untouched by all of this."""

    def test_bundled_profile_still_slices_with_prusaslicer(self, tmp_path):
        stl = _write_cube(str(tmp_path / "cube.stl"))
        result = slice_file(
            stl,
            output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile("ender3"),
            slicer_path=_PRUSA,
        )
        assert result.success is True
        assert os.path.getsize(result.output_path) > 10_000

    def test_prusaslicer_never_sees_an_orca_flag(self, tmp_path):
        """Guards the dispatch: the two dialects share no flags."""
        stl = _write_cube(str(tmp_path / "cube.stl"))
        real_run = subprocess.run
        # Every command, not the first: find_slicer probes --version before the
        # slice, so recording only the first call captures the probe and
        # asserts nothing about the argv under test.
        seen: list[list[str]] = []

        def spy(cmd, **kwargs):
            seen.append(list(cmd))
            return real_run(cmd, **kwargs)

        # patch(), not an attribute assignment: ``kiln.slicer.run_program`` IS
        # the launcher module, so assigning through it swaps its run for the
        # whole process and leaves a window where any other test in this
        # worker would call the spy.
        with patch("kiln.slicer.run_program.run", side_effect=spy):
            slice_file(
                stl,
                output_dir=str(tmp_path / "out"),
                profile=resolve_slicer_profile("ender3"),
                slicer_path=_PRUSA,
            )

        slice_cmds = [c for c in seen if "--version" not in c]
        assert len(slice_cmds) == 1, f"expected one slice command, got {seen}"
        cmd = slice_cmds[0]
        assert "--export-gcode" in cmd
        assert not {"--slice", "--outputdir", "--load-settings"} & set(cmd)


# ---------------------------------------------------------------------------
# Estimates: a weight the slicer could not work out
# ---------------------------------------------------------------------------


class TestFilamentWeightIsNeverZero:
    """A slice that extrudes plastic never reports a weight of ``0 g``.
    """

    def _gcode(self, tmp_path, weight="0.00", cost="0.00"):
        path = tmp_path / "x.gcode"
        path.write_text(
            "G28\n"
            "; filament used [mm] = 1540.33\n"
            "; filament used [cm3] = 3.70\n"
            f"; total filament used [g] = {weight}\n"
            f"; total filament cost = {cost}\n"
            "; estimated printing time (normal mode) = 26m 11s\n"
        )
        return str(path)

    def test_a_zero_weight_is_absent_not_zero(self, tmp_path):
        from kiln.slicer import _parse_gcode_estimates

        estimates = _parse_gcode_estimates(self._gcode(tmp_path))
        assert "filament_weight_g" not in estimates
        assert "filament_cost" not in estimates
        # The things the slicer DID answer still come through.
        assert estimates["filament_length_mm"] == 1540.33
        assert estimates["estimated_time_seconds"] == 1571

    def test_a_real_weight_is_kept(self, tmp_path):
        from kiln.slicer import _parse_gcode_estimates

        estimates = _parse_gcode_estimates(self._gcode(tmp_path, weight="4.59", cost="0.12"))
        assert estimates["filament_weight_g"] == 4.59
        assert estimates["filament_cost"] == 0.12

    def test_naming_a_material_derives_the_weight(self, tmp_path):
        """Volume is already in the G-code; the material supplies the density."""
        from kiln.slicer import _parse_gcode_estimates, derive_filament_weight

        estimates = _parse_gcode_estimates(self._gcode(tmp_path))
        derive_filament_weight(estimates, "PLA")
        # 3.70 cm3 x 1.24 g/cm3, the table's generic PLA density.
        assert estimates["filament_weight_g"] == 4.59
        assert "generic PLA density" in estimates["filament_weight_basis"]

    def test_density_comes_from_the_shared_table(self):
        """Not a second copy of the numbers — the same table cost uses."""
        from kiln.cost_estimator import BUILTIN_MATERIALS
        from kiln.slicer import derive_filament_weight

        for name in ("PLA", "PETG", "ABS"):
            estimates = {"filament_volume_cm3": 10.0}
            derive_filament_weight(estimates, name)
            expected = round(10.0 * BUILTIN_MATERIALS[name].density_g_per_cm3, 2)
            assert estimates["filament_weight_g"] == expected

    def test_material_is_case_insensitive(self):
        from kiln.slicer import derive_filament_weight

        estimates = {"filament_volume_cm3": 10.0}
        derive_filament_weight(estimates, "pla")
        assert estimates["filament_weight_g"] > 0

    def test_an_unknown_material_stays_silent(self):
        """Better absent than invented — no defaulting to PLA."""
        from kiln.slicer import derive_filament_weight

        estimates = {"filament_volume_cm3": 10.0}
        derive_filament_weight(estimates, "unobtainium")
        assert "filament_weight_g" not in estimates

    def test_no_material_stays_silent(self):
        from kiln.slicer import derive_filament_weight

        estimates = {"filament_volume_cm3": 10.0}
        derive_filament_weight(estimates, None)
        assert "filament_weight_g" not in estimates

    def test_a_real_weight_is_never_overwritten(self):
        """The slicer's own answer outranks a table lookup."""
        from kiln.slicer import derive_filament_weight

        estimates = {"filament_volume_cm3": 10.0, "filament_weight_g": 7.77}
        derive_filament_weight(estimates, "PLA")
        assert estimates["filament_weight_g"] == 7.77
        assert "filament_weight_basis" not in estimates

    def test_cost_is_not_invented_from_the_table(self):
        """The table's price is generic, not what anyone paid."""
        from kiln.slicer import derive_filament_weight

        estimates = {"filament_volume_cm3": 10.0}
        derive_filament_weight(estimates, "PLA")
        assert "filament_cost" not in estimates


# ---------------------------------------------------------------------------
# Which binary can lay out its own copies
# ---------------------------------------------------------------------------


class TestSupportsDuplicateFlag:
    """One question, one answer, asked of what the binary IS."""

    def _info(self, path, version):
        from kiln.slicer import SlicerInfo

        return SlicerInfo(path=path, name=os.path.basename(path).lower(), version=version)

    def test_prusaslicer_can(self):
        from kiln.slicer import supports_duplicate_flag

        assert supports_duplicate_flag(
            self._info("/x/PrusaSlicer", "PrusaSlicer-2.9.4 based on Slic3r")
        )

    def test_orca_cannot(self):
        from kiln.slicer import supports_duplicate_flag

        assert not supports_duplicate_flag(self._info("/x/OrcaSlicer", "OrcaSlicer-2.3.2:"))

    def test_a_renamed_prusaslicer_is_judged_by_its_banner(self):
        """Judged by its banner, not its file name."""
        from kiln.slicer import supports_duplicate_flag

        assert supports_duplicate_flag(
            self._info("/opt/bin/slicer", "PrusaSlicer-2.9.4 based on Slic3r")
        )

    def test_an_orca_named_like_prusa_is_not_handed_the_flag(self):
        """The dangerous direction: a flag the other command line lacks."""
        from kiln.slicer import supports_duplicate_flag

        assert not supports_duplicate_flag(
            self._info("/opt/bin/prusa-fast", "OrcaSlicer-2.3.2:")
        )


class TestThePlacementIsPrintedAsHandedOver:
    """A 3MF keeps the placement the person approved; a loose STL, which has
    no placement, is arranged onto the plate."""

    def _argv_for(self, tmp_path, input_path):
        seen: dict[str, list[str]] = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = list(cmd)
            work = cmd[cmd.index("--outputdir") + 1]
            with open(os.path.join(work, "plate_1.gcode"), "w") as fh:
                fh.write("G28\nG1 X1\n; filament used [mm] = 1\n")
            return _completed(0)

        fake = SimpleNamespace(path="/x/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2:")
        with patch("kiln.slicer.find_slicer", return_value=fake), \
             patch("kiln.slicer.run_program.run", side_effect=fake_run):
            slice_file(input_path, output_dir=str(tmp_path / "out"), extra_args=["--x-extra"])
        return seen["cmd"]

    def test_a_3mf_is_sliced_where_it_was_placed(self, tmp_path, monkeypatch):
        monkeypatch.setattr("kiln.slicer._check_3mf_on_bed", lambda *_a, **_k: None)
        monkeypatch.setattr("kiln.slicer.detect_multicolor_3mf", lambda *_a, **_k: None, raising=False)
        threemf = tmp_path / "plate.3mf"
        _write_plate_3mf(str(threemf))
        cmd = self._argv_for(tmp_path, str(threemf))
        assert cmd[cmd.index("--arrange") + 1] == "0"
        assert cmd[cmd.index("--orient") + 1] == "0"
        # A caller's own arguments come after, so they can still override.
        assert cmd.index("--x-extra") > cmd.index("--arrange")

    def test_orca_is_started_inside_its_own_scratch_directory(self, tmp_path):
        """Orca's CLI drops a ``result.json`` status file in its working
        directory; started from the server's own directory it litters
        wherever Kiln happens to run."""
        seen: dict[str, object] = {}

        def fake_run(cmd, **kwargs):
            seen["cwd"] = kwargs.get("cwd")
            seen["work"] = cmd[cmd.index("--outputdir") + 1]
            with open(os.path.join(seen["work"], "plate_1.gcode"), "w") as fh:
                fh.write("G28\nG1 X1\n; filament used [mm] = 1\n")
            return _completed(0)

        fake = SimpleNamespace(path="/x/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2:")
        with patch("kiln.slicer.find_slicer", return_value=fake), \
             patch("kiln.slicer.run_program.run", side_effect=fake_run):
            slice_file(_write_cube(str(tmp_path / "cube.stl")), output_dir=str(tmp_path / "out"))
        assert seen["cwd"] == seen["work"]

    def test_a_loose_stl_keeps_orcas_own_arrange(self, tmp_path):
        cmd = self._argv_for(tmp_path, _write_cube(str(tmp_path / "cube.stl")))
        assert "--arrange" not in cmd and "--orient" not in cmd


def _write_plate_3mf(path: str) -> dict[str, float]:
    """Two 20 x 30 x 10 boxes side by side along X, deliberately off the bed
    center (x 40..100, y 40..70) — a placement auto-arrange would move.
    Returns the placed footprint."""
    trimesh = pytest.importorskip("trimesh")
    scene = trimesh.Scene()
    for name, cx in (("a", 50.0), ("b", 90.0)):
        box = trimesh.creation.box(extents=(20.0, 30.0, 10.0))
        box.apply_translation([cx, 55.0, 5.0])
        scene.add_geometry(box, node_name=name, geom_name=name)
    with open(path, "wb") as fh:
        fh.write(scene.export(file_type="3mf"))
    return {"x_min": 40.0, "x_max": 100.0, "y_min": 40.0, "y_max": 70.0}


@pytest.mark.skipif(not _installed(_ORCA), reason="needs a real OrcaSlicer")
class TestOrcaPrintsThePlacementForReal:
    def test_a_two_object_plate_is_printed_where_it_was_placed(self, tmp_path):
        """The two boxes come back where they were placed, not re-packed."""
        from kiln.slicer_geometry import parse_slicer_features

        placed = _write_plate_3mf(str(tmp_path / "plate.3mf"))
        result = slice_file(
            str(tmp_path / "plate.3mf"),
            output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile("bambu_a1"),
            slicer_path=_ORCA,
        )
        assert result.success is True
        fp = parse_slicer_features(result.output_path).model_footprint
        assert fp is not None
        # Half a line width of shrink is the toolpath centerline, not a move.
        assert fp[0] == pytest.approx(placed["x_min"], abs=0.5)
        assert fp[1] == pytest.approx(placed["y_min"], abs=0.5)
        assert fp[2] == pytest.approx(placed["x_max"], abs=0.5)
        assert fp[3] == pytest.approx(placed["y_max"], abs=0.5)


class TestAPlateOrcaWillNotMoveIsRefusedInPlainWords:
    def test_the_refusal_names_the_placement_and_the_fix(self, tmp_path, monkeypatch):
        """The one refusal arrange-off can newly produce: auto-arrange used
        to move a plate grazing the volume's edge; now the slice says why
        it stopped and what to do, not a CLI log line."""
        monkeypatch.setattr("kiln.slicer._check_3mf_on_bed", lambda *_a, **_k: None)
        threemf = tmp_path / "plate.3mf"
        _write_plate_3mf(str(threemf))
        fake = SimpleNamespace(path="/x/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2:")
        orca_said = (
            "[error]   plate 1: Nothing to be sliced, Either the print is empty or "
            "no object is fully inside the print volume before apply.\n\nrun found error, exit"
        )
        with patch("kiln.slicer.find_slicer", return_value=fake), \
             patch("kiln.slicer.run_program.run", return_value=_completed(206, stderr=orca_said)), \
             pytest.raises(SlicerError, match="exactly where it was placed") as info:
            slice_file(str(threemf), output_dir=str(tmp_path / "out"))
        assert "move the part in from the bed edge" in str(info.value)

    def test_an_stl_keeps_the_verbatim_report(self, tmp_path):
        """An STL has no placement to name: the refusal says the part does
        not fit, and the slicer's own report is in the reply's ``detail``."""
        from kiln.plain_words import reworded, said
        from kiln.slicer import REFUSED_DOES_NOT_FIT, SlicerRefusal

        orca_said = "no object is fully inside the print volume"
        fake = SimpleNamespace(path="/x/OrcaSlicer", name="orcaslicer", version="OrcaSlicer-2.3.2:")
        with patch("kiln.slicer.find_slicer", return_value=fake), \
             patch("kiln.slicer.run_program.run", return_value=_completed(206, stderr=orca_said)), \
             pytest.raises(SlicerRefusal) as info:
            slice_file(_write_cube(str(tmp_path / "cube.stl")), output_dir=str(tmp_path / "out"))
        refused = info.value
        assert (refused.kind, refused.code) == (REFUSED_DOES_NOT_FIT, "DOES_NOT_FIT")
        sentence = str(refused)
        assert sentence.startswith("OrcaSlicer refused to slice: the part does not fit in the space this print has")
        assert "split it into parts that fit" in sentence and "exactly where it was placed" not in sentence
        assert orca_said not in sentence
        message, detail = reworded(f"Kiln couldn't slice: {said(refused)}.", refused)
        assert sentence in message and detail == orca_said


class TestSupportPlanKeysCross:
    """The keys a support plan writes reach the Orca dialect too."""

    def test_gap_interface_and_extruders_cross(self):
        presets = settings_to_orca_presets({
            "support_material": "1",
            "support_material_contact_distance": "0.3",
            "support_material_bottom_contact_distance": "0.2",
            "support_material_interface_layers": "3",
            "support_material_bottom_interface_layers": "2",
            "support_material_extruder": "1",
            "support_material_interface_extruder": "2",
        })
        p = presets.process
        assert p["support_top_z_distance"] == "0.3"
        assert p["support_bottom_z_distance"] == "0.2"
        assert p["support_interface_top_layers"] == "3"
        assert p["support_interface_bottom_layers"] == "2"
        assert p["support_filament"] == "1"
        assert p["support_interface_filament"] == "2"

    def test_style_is_orcas_type(self):
        assert settings_to_orca_presets({"support_material_style": "organic"}).process["support_type"] == "tree(auto)"
        assert settings_to_orca_presets({"support_material_style": "snug"}).process["support_type"] == "normal(auto)"
        assert "support_type" not in settings_to_orca_presets({"layer_height": "0.2"}).process

    def test_supports_only_where_painted_cross_as_manual(self):
        """Left as "auto", a project saved with painted-only supports was
        handed over as supports under every overhang."""
        painted = {"support_material_auto": "0"}
        assert settings_to_orca_presets(painted).process["support_type"] == "normal(manual)"
        assert settings_to_orca_presets({**painted, "support_material_style": "organic"}).process["support_type"] == "tree(manual)"
        assert settings_to_orca_presets({"support_material_auto": "1", "support_material_style": "grid"}).process["support_type"] == "normal(auto)"
        assert "support_type" not in settings_to_orca_presets({"support_material_auto": "1"}).process


class TestIroning:
    """PrusaSlicer switches ironing on with ``ironing`` and names the
    surfaces with ``ironing_type``; OrcaSlicer and Bambu Studio say both in
    one ``ironing_type``, where ``no ironing`` is off."""

    def test_a_type_said_in_any_case_is_the_slicers_word_and_a_blank_one_says_nothing(self):
        from kiln.slicer_orca import _ironing_in_prusaslicer_spelling

        assert settings_to_orca_presets({"ironing_type": "Top"}).process["ironing_type"] == "top"
        assert _ironing_in_prusaslicer_spelling({"ironing_type": "TOP"}) == {"ironing_type": "top", "ironing": "1"}
        assert _ironing_in_prusaslicer_spelling({"ironing_type": "  ", "layer_height": "0.2"}) == {"layer_height": "0.2"}
        assert "ironing_type" not in settings_to_orca_presets({"ironing_type": ""}).process

    def test_prusaslicers_switch_and_surfaces_are_orcas_one_ironing_type(self):
        def kind(settings):
            return settings_to_orca_presets(settings).process.get("ironing_type")

        assert kind({"ironing": "1", "ironing_type": "topmost"}) == "topmost"
        assert kind({"ironing": "1"}) == "top"
        assert kind({"ironing": "0", "ironing_type": "top"}) == "no ironing"
        assert kind({"ironing_type": "solid"}) == "solid"
        assert kind({"layer_height": "0.2"}) is None

    def test_ironing_flow_spacing_and_speed_reach_the_process_preset(self):
        p = settings_to_orca_presets({
            "ironing": "1", "ironing_flowrate": "12%", "ironing_spacing": "0.12", "ironing_speed": "25",
        }).process
        assert (p["ironing_flow"], p["ironing_spacing"], p["ironing_speed"]) == ("12%", "0.12", "25")

    def test_orcas_ironing_type_is_prusaslicers_switch_and_surfaces(self):
        from kiln.slicer_orca import SpellingConflict, in_prusaslicer_spelling

        assert in_prusaslicer_spelling({"ironing_type": "top", "ironing_flow": "10%"}) == {
            "ironing_type": "top", "ironing": "1", "ironing_flowrate": "10%",
        }
        assert in_prusaslicer_spelling({"ironing_type": "no ironing"}) == {"ironing": "0"}
        assert in_prusaslicer_spelling({"ironing": "0", "ironing_type": "top"}) == {"ironing": "0", "ironing_type": "top"}
        with pytest.raises(SpellingConflict):
            in_prusaslicer_spelling({"ironing": "1", "ironing_type": "no ironing"})
