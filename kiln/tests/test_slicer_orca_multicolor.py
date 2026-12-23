"""Multicolor 3MF slicing through the Orca dialect.

Pins that a painted multicolor 3MF (dual-channel paint_color +
mmu_segmentation, as written by compose_painted_3mf / paint_mesh_regions)
sliced through the Orca dialect gets one filament preset per color and
emits tool changes.

Three layers of coverage, mirroring test_slicer_orca.py's split:

* unit — the N-filament preset expansion and the process keys the
  painted path sets;
* wiring — ``_slice_with_orca`` argv and the Prusa→Orca auto-switch,
  with the slicer subprocess mocked (house idiom);
* binary — the real OrcaSlicer slicing a real painted file, asserting
  tool changes in the emitted G-code.
"""

from __future__ import annotations

import os
import re
import struct
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kiln.multicolor_3mf import (
    compose_painted_3mf,
    detect_3mf_multicolor,
    multicolor_filament_colors,
)
from kiln.slicer import (
    SlicerInfo,
    _wipe_tower_placement,
    _wipe_tower_position,
    profile_filament_slots,
    slice_file,
)
from kiln.slicer_orca import (
    PER_FILAMENT_BY_PLACE,
    PRIME_TOWER_WIDTH_MM,
    settings_to_orca_presets,
    write_orca_presets,
)

_ORCA = "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"
_BAMBU_STUDIO = "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"

_SETTINGS = {
    "nozzle_diameter": "0.4",
    "layer_height": "0.2",
    "bed_shape": "0x0,256x0,256x256,0x256",
    "temperature": "220",
    "bed_temperature": "60",
    "use_relative_e_distances": "1",
}

_COLORS = ["#F2F2F2", "#D32F2F", "#1A1A1A"]

# A tetrahedron tall enough to slice into real layers, with one color per
# side face — every layer touches all three states, so a slice that keeps
# the colors MUST change tools.  Real geometry, not a token fixture: a
# degenerate mesh here would let the regression test pass on a slicer
# that emitted nothing.
_TETRA_TRIS = [
    ((0, 0, 0), (30, 0, 0), (15, 30, 0)),
    ((0, 0, 0), (15, 30, 0), (15, 12, 24)),
    ((30, 0, 0), (15, 12, 24), (15, 30, 0)),
    ((0, 0, 0), (15, 12, 24), (30, 0, 0)),
]
_TETRA_COLORS = [_COLORS[0], _COLORS[0], _COLORS[1], _COLORS[2]]


def _painted_3mf(tmp_path: Path, at: tuple[float, float] = (0.0, 0.0)) -> str:
    """The painted tetrahedron as a 3MF, in the bed's front-left corner unless
    *at* moves it."""
    dx, dy = at
    result = compose_painted_3mf(
        [tuple((x + dx, y + dy, z) for x, y, z in tri) for tri in _TETRA_TRIS],
        _TETRA_COLORS,
        output_path=str(tmp_path / "painted.3mf"),
        name="tetra",
    )
    assert result["success"], result
    return result["output_path"]


def _write_cube_stl(path: Path, size: float = 20.0) -> str:
    lo, hi = 0.0, size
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
    return str(path)


def _profile_ini(tmp_path: Path) -> str:
    ini = tmp_path / "profile.ini"
    ini.write_text(
        "".join(f"{k} = {v}\n" for k, v in _SETTINGS.items())
    )
    return str(ini)


def _with_purge(threemf: str, volumes: list, multiplier: object = "1") -> str:
    """*threemf* saying, as a slicer project does, how much each change of
    filament purges."""
    import json
    import zipfile

    with zipfile.ZipFile(threemf) as was:
        members = [(info, was.read(info.filename)) for info in was.infolist()
                   if info.filename != "Metadata/project_settings.config"]
    with zipfile.ZipFile(threemf, "w", zipfile.ZIP_DEFLATED) as now:
        for info, body in members:
            now.writestr(info, body)
        now.writestr("Metadata/project_settings.config",
                     json.dumps({"flush_volumes_matrix": volumes, "flush_multiplier": multiplier}))
    return threemf


def _extruded_bounds(gcode_path: str) -> tuple[float, float, float, float]:
    """``(x0, x1, y0, y1)`` of every move that lays plastic while moving."""
    x = y = 0.0
    xs: list[float] = []
    ys: list[float] = []
    for line in Path(gcode_path).read_text(errors="replace").splitlines():
        if not line.startswith("G1"):
            continue
        words = dict(re.findall(r"([XYE])(-?\d*\.?\d+)", line.split(";")[0]))
        nx, ny = float(words.get("X", x)), float(words.get("Y", y))
        if float(words.get("E", 0)) > 0 and (nx, ny) != (x, y):
            xs += [x, nx]
            ys += [y, ny]
        x, y = nx, ny
    return min(xs), max(xs), min(ys), max(ys)


def _count_tools(gcode_path: str) -> tuple[list[str], int]:
    text = Path(gcode_path).read_text(errors="replace")
    tools = re.findall(r"^T(\d+)\b", text, re.M)
    changes = sum(1 for a, b in zip(tools, tools[1:], strict=False) if a != b)
    return sorted(set(tools)), changes


def _installed(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


# ---------------------------------------------------------------------------
# Unit: preset expansion
# ---------------------------------------------------------------------------


class TestFilamentExpansion:
    def test_one_preset_per_color_in_order(self):
        p = settings_to_orca_presets(
            _SETTINGS, name="t", filament_colors=_COLORS,
        )
        assert [f["filament_colour"] for f in p.filaments] == [
            ["#F2F2F2"], ["#D32F2F"], ["#1A1A1A"],
        ]
        assert [f["name"] for f in p.filaments] == [
            "t_filament_1", "t_filament_2", "t_filament_3",
        ]

    def test_every_slot_states_filament_is_support(self):
        """Every per-filament vector is stated once per filament."""
        p = settings_to_orca_presets(
            _SETTINGS, name="t", filament_colors=_COLORS,
        )
        for f in p.filaments:
            assert f["filament_is_support"] == ["0"]
            assert len(f["filament_colour"]) == 1

    def test_every_slot_states_what_the_slicer_reads_by_place(self):
        """Each filament states every setting read by its place in the list."""
        p = settings_to_orca_presets(
            _SETTINGS, name="t", filament_colors=_COLORS, wipe_tower_xy=(200.0, 60.0),
        )
        for f in p.filaments:
            assert {key: f[key] for key in PER_FILAMENT_BY_PLACE} == {
                key: [value] for key, value in PER_FILAMENT_BY_PLACE.items()
            }
            assert f["filament_prime_volume"] == [p.process["prime_volume"]]

    def test_slots_differ_only_in_identity_and_color(self):
        p = settings_to_orca_presets(
            _SETTINGS, name="t", filament_colors=_COLORS,
        )
        varying = {"name", "filament_colour"}
        base = {k: v for k, v in p.filaments[0].items() if k not in varying}
        for f in p.filaments[1:]:
            assert {k: v for k, v in f.items() if k not in varying} == base

    def test_line_widths_derive_from_nozzle(self):
        """The painted path states a positive width for every flow it uses."""
        p = settings_to_orca_presets(
            dict(_SETTINGS, nozzle_diameter="0.6"),
            name="t",
            filament_colors=_COLORS,
        )
        for key in (
            "line_width", "inner_wall_line_width", "outer_wall_line_width",
            "top_surface_line_width", "sparse_infill_line_width",
            "internal_solid_infill_line_width", "initial_layer_line_width",
            "support_line_width",
        ):
            assert p.process[key] == "0.63", key

    def test_prime_tower_enabled_and_placed(self):
        """The painted path places the parts inside the printable area."""
        p = settings_to_orca_presets(
            _SETTINGS, name="t", filament_colors=_COLORS,
            wipe_tower_xy=(200.0, 60.0),
        )
        assert p.process["enable_prime_tower"] == "1"
        assert p.process["wipe_tower_x"] == "200.00"
        assert p.process["wipe_tower_y"] == "60.00"
        assert float(p.process["prime_tower_width"]) == PRIME_TOWER_WIDTH_MM

    def test_no_placement_means_no_tower_not_a_broken_one(self):
        """With no placement Kiln omits the tower, and the file still slices
        with every color.
        """
        p = settings_to_orca_presets(
            _SETTINGS, name="t", filament_colors=_COLORS, wipe_tower_xy=None,
        )
        assert "enable_prime_tower" not in p.process
        assert "wipe_tower_x" not in p.process
        # The rest of the multicolor emission is untouched.
        assert len(p.filaments) == 3
        assert p.process["line_width"] == "0.42"

    def test_single_filament_output_is_unchanged(self):
        """The regression guard: an unpainted slice emits no prime tower, no
        widths, and one filament preset under its usual name.
        """
        p = settings_to_orca_presets(_SETTINGS, name="t")
        assert len(p.filaments) == 1
        assert p.filaments[0] is p.filament
        assert p.filament["name"] == "t_filament"
        for key in ("enable_prime_tower", "line_width", "wipe_tower_x"):
            assert key not in p.process
        assert "filament_colour" not in p.filament

    def test_one_color_is_not_multicolor(self):
        p = settings_to_orca_presets(
            _SETTINGS, name="t", filament_colors=["#FF0000"],
        )
        assert len(p.filaments) == 1
        assert "enable_prime_tower" not in p.process

    def test_written_files_one_per_slot(self, tmp_path):
        w = write_orca_presets(
            _SETTINGS, str(tmp_path), name="t", filament_colors=_COLORS,
        )
        assert len(w.filament_paths) == 3
        assert all(os.path.isfile(p) for p in w.filament_paths)
        assert w.filament_path == w.filament_paths[0]

    def test_single_written_file_keeps_historical_name(self, tmp_path):
        w = write_orca_presets(_SETTINGS, str(tmp_path), name="t")
        assert w.filament_paths == (w.filament_path,)
        assert os.path.basename(w.filament_path) == "t_filament.json"


# ---------------------------------------------------------------------------
# Unit: detection evidence for the engine
# ---------------------------------------------------------------------------


class TestDetectionForSlicing:
    def test_painted_file_reports_palette_and_slots(self, tmp_path):
        evidence = detect_3mf_multicolor(_painted_3mf(tmp_path))
        assert evidence is not None
        assert evidence["palette"] == _COLORS
        assert evidence["filament_slots_needed"] == 3

    def test_palette_is_the_richest_across_model_members(self, tmp_path):
        """A 3MF may carry several .model parts; the palette count must
        be the MAX over them, not whichever one was read first."""
        path = tmp_path / "two_members.3mf"
        def group(n: int) -> str:
            entries = "".join(
                f'<m:color color="#{i:02X}0000"/>' for i in range(n)
            )
            return (
                f'<model><resources><m:colorgroup id="9">{entries}'
                "</m:colorgroup></resources></model>"
            )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/a.model", group(3))
            zf.writestr("3D/b.model", group(5))
        evidence = detect_3mf_multicolor(str(path))
        assert evidence is not None
        assert evidence["palette_colors"] == 5
        assert evidence["filament_slots_needed"] == 5

    @pytest.mark.parametrize(
        "entries",
        [
            '<m:color color="FF0000"/><m:color color="00FF00"/>',
            "<m:color color='#FF0000'/><m:color color='#00FF00'/>",
            '<m:color id="1" color="#FF0000"/><m:color id="2" color="#00FF00"/>',
        ],
        ids=["no-hash", "single-quoted", "attrs-before-color"],
    )
    def test_palette_spellings_still_detect(self, tmp_path, entries):
        """Detection must not narrow with the value-capturing regex: a
        palette entry spelled unusually is still a palette entry, and
        missing it would silently un-detect a multicolor file."""
        path = tmp_path / "spelling.3mf"
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr(
                "3D/3dmodel.model",
                f'<model><resources><m:colorgroup id="2">{entries}'
                "</m:colorgroup></resources></model>",
            )
        evidence = detect_3mf_multicolor(str(path))
        assert evidence is not None
        assert evidence["palette_colors"] == 2
        assert evidence["palette"] == ["#FF0000", "#00FF00"]

    def test_slots_are_a_max_not_a_count(self, tmp_path):
        """Paint states {1, 3} use two filaments but need THREE slots —
        state 3 is "filament 3", and T2 cannot exist with two presets."""
        path = tmp_path / "sparse.3mf"
        model = (
            '<?xml version="1.0"?><model><resources><object id="1">'
            '<mesh><triangles>'
            '<triangle v1="0" v2="1" v3="2" paint_color="4"/>'
            '<triangle v1="0" v2="2" v3="3" paint_color="0C"/>'
            "</triangles></mesh></object></resources></model>"
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", model)
        evidence = detect_3mf_multicolor(str(path))
        assert evidence is not None
        assert evidence["filament_slots_needed"] == 3

    def test_a_slot_past_the_palette_is_not_given_a_color(self, tmp_path):
        """A slot the file states no color for gets none here: never a
        stand-in passed off as the file's (the slice draws it in a plain
        placeholder and says so)."""
        from kiln.multicolor_3mf import NOT_STATED, slot_colors

        evidence = detect_3mf_multicolor(_painted_3mf(tmp_path))
        colors = multicolor_filament_colors(evidence, 5)
        assert colors[:3] == _COLORS
        assert colors[3:] == [None, None]
        assert [where for _, where in slot_colors(evidence, 5)][3:] == [NOT_STATED, NOT_STATED]

    def test_a_slot_the_file_leaves_takes_the_color_loaded(self, tmp_path):
        from kiln.multicolor_3mf import FROM_FILE, FROM_LOADED, slot_colors

        evidence = {**detect_3mf_multicolor(_painted_3mf(tmp_path)), "loaded_colors": [None, None, None, "#123456"]}
        pairs = slot_colors(evidence, 4)
        assert pairs[:3] == [(c, FROM_FILE) for c in _COLORS]
        assert pairs[3] == ("#123456", FROM_LOADED)


# ---------------------------------------------------------------------------
# Unit: prime tower placement
# ---------------------------------------------------------------------------


class TestWipeTowerPosition:
    def test_tower_lands_on_bed_and_clear_of_model(self, tmp_path):
        threemf = _painted_3mf(tmp_path)
        xy = _wipe_tower_position(_SETTINGS, threemf, 30.0)
        assert xy is not None
        x, y = xy
        assert x >= 0 and x + 30 <= 256
        assert y >= 0 and y + 30 <= 256
        # The tetra bbox is placed mid-plate by compose_painted_3mf;
        # whichever side won, the tower's footprint must not intersect it.
        from kiln.printers.bed_fit import compute_3mf_geometry_bbox

        bbox = compute_3mf_geometry_bbox(threemf)
        assert bbox is not None
        assert (
            x >= bbox["x_max"] or x + 30 <= bbox["x_min"]
            or y >= bbox["y_max"] or y + 30 <= bbox["y_min"]
        )

    def test_the_tower_clears_the_models_brim(self, tmp_path):
        """The brim is what the model's first layer prints past the part:
        the tower keeps its margin from the brim's edge, not the part's."""
        threemf = _painted_3mf(tmp_path, at=(100.0, 100.0))
        x, y = _wipe_tower_position({**_SETTINGS, "brim_width": "8"}, threemf, 30.0)
        from kiln.printers.bed_fit import compute_3mf_geometry_bbox

        bbox = compute_3mf_geometry_bbox(threemf)
        gap = max(x - bbox["x_max"], bbox["x_min"] - (x + 30), y - bbox["y_max"], bbox["y_min"] - (y + 30))
        assert gap >= 5.0 + 8.0 - 1e-6, (gap, (x, y), bbox)

    def test_no_bed_shape_means_no_position(self, tmp_path):
        assert _wipe_tower_position({}, _painted_3mf(tmp_path), 30.0) is None

    def test_bed_too_small_gives_no_position_not_an_off_plate_one(
        self, tmp_path,
    ):
        """On a bed narrower than the tower the corner formula yields a
        NEGATIVE coordinate, so no position is given: no tower, and the colors
        still print.
        """
        xy = _wipe_tower_position(
            {"bed_shape": "0x0,30x0,30x30,0x30"},
            _painted_3mf(tmp_path),
            30.0,
        )
        assert xy is None

    def test_bed_exactly_large_enough_still_places(self, tmp_path):
        xy = _wipe_tower_position(
            {"bed_shape": "0x0,40x0,40x40,0x40"},
            _painted_3mf(tmp_path),
            30.0,
        )
        assert xy is not None
        x, y = xy
        assert x >= 0
        assert y >= 0
        assert x + 30 <= 40
        assert y + 30 <= 40

    def test_unreadable_model_still_lands_on_bed(self, tmp_path):
        missing = str(tmp_path / "nope.3mf")
        xy = _wipe_tower_position(_SETTINGS, missing, 30.0)
        assert xy is not None
        x, y = xy
        assert x >= 0 and x + 30 <= 256
        assert y >= 0 and y + 30 <= 256


# ---------------------------------------------------------------------------
# Wiring: argv and the auto-switch (mocked slicer — house idiom)
# ---------------------------------------------------------------------------


def _orca_info() -> SlicerInfo:
    return SlicerInfo(path="/fake/OrcaSlicer", name="orcaslicer",
                      version="OrcaSlicer-2.3.2:")


def _prusa_info() -> SlicerInfo:
    return SlicerInfo(path="/fake/PrusaSlicer", name="prusa-slicer",
                      version="PrusaSlicer-2.9.4 based on Slic3r")


class TestOrcaArgvWiring:
    def test_load_filaments_gets_all_slots(self, tmp_path):
        threemf = _painted_3mf(tmp_path)
        seen: dict = {}

        def fake_run(cmd, *, timeout, retryable_returncodes,
                     remove_partial_output, output_is_complete, cwd=None):
            seen["cmd"] = list(cmd)
            work_dir = cmd[cmd.index("--outputdir") + 1]
            Path(work_dir, "plate_1.gcode").write_text(
                "T0\nT1\nT2\n; filament used [mm] = 1.0\n"
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            patch("kiln.slicer.find_slicer", return_value=_orca_info()),
            patch("kiln.slicer._run_slicer_with_startup_retry", fake_run),
        ):
            result = slice_file(
                threemf,
                output_dir=str(tmp_path / "out"),
                profile=_profile_ini(tmp_path),
            )
        assert result.success
        cmd = seen["cmd"]
        filaments = cmd[cmd.index("--load-filaments") + 1].split(";")
        assert len(filaments) == 3
        # Named for the profile, one per slot, in slot order.  The file the
        # slicer loads is derived from the profile (it carries the filament
        # density — kiln.slicer_filament) and keeps the profile's stem.
        names = [os.path.basename(f) for f in filaments]
        assert all(n.startswith("profile_") for n in names), names
        assert [n.rsplit("_filament_", 1)[1] for n in names] == ["1.json", "2.json", "3.json"]

    def test_plain_3mf_still_loads_one_filament(self, tmp_path):
        from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

        cube = _write_cube_stl(tmp_path / "cube.stl")
        composed = compose_multicolor_3mf(
            [ColorPart(cube, extruder=1, name="cube")],
            output_path=str(tmp_path / "plain.3mf"),
        )
        assert composed["success"], composed
        seen: dict = {}

        def fake_run(cmd, *, timeout, retryable_returncodes,
                     remove_partial_output, output_is_complete, cwd=None):
            seen["cmd"] = list(cmd)
            work_dir = cmd[cmd.index("--outputdir") + 1]
            Path(work_dir, "plate_1.gcode").write_text(
                "T0\n; filament used [mm] = 1.0\n"
            )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            patch("kiln.slicer.find_slicer", return_value=_orca_info()),
            patch("kiln.slicer._run_slicer_with_startup_retry", fake_run),
        ):
            result = slice_file(
                composed["output_path"],
                output_dir=str(tmp_path / "out"),
                profile=_profile_ini(tmp_path),
            )
        assert result.success
        cmd = seen["cmd"]
        filaments = cmd[cmd.index("--load-filaments") + 1].split(";")
        assert len(filaments) == 1


class TestPrusaAutoSwitch:
    def test_painted_3mf_switches_to_installed_orca(self, tmp_path):
        threemf = _painted_3mf(tmp_path)
        seen: dict = {}

        def fake_orca(slicer, input_abs, out_file, *, profile,
                      extra_args, timeout, multicolor=None, drawn_as=None, figure=None):
            seen["slicer"] = slicer
            seen["multicolor"] = multicolor
            from kiln.slicer import SliceResult

            Path(out_file).write_text("".join(f"T{n}\nG1 X{n + 1} E1\n" for n in range(3)) + "; filament used\n")
            return SliceResult(success=True, output_path=out_file,
                               slicer=slicer.name, message=f"Sliced -> {Path(out_file).name}")

        with (
            patch("kiln.slicer.find_slicer", return_value=_prusa_info()),
            patch("kiln.slicer._find_bambu_dialect_slicer",
                  return_value=_orca_info()),
            patch("kiln.slicer._slice_with_orca", fake_orca),
        ):
            result = slice_file(
                threemf,
                output_dir=str(tmp_path / "out"),
                profile=_profile_ini(tmp_path),
            )
        assert seen["slicer"].name == "orcaslicer"
        assert result.success
        assert f"-> {Path(result.output_path).name} with OrcaSlicer, which Kiln picked to keep the colors." in result.message
        assert result.message.count("OrcaSlicer") == 1
        # The evidence is gathered once and handed on, so the backend
        # never re-scans the archive to learn what slice_file already knew.
        assert seen["multicolor"]["filament_slots_needed"] == 3

    def test_explicit_slicer_path_is_honored(self, tmp_path):
        """An explicit slicer_path is the user's choice: no switch, even
        for a painted file with an Orca installed."""
        threemf = _painted_3mf(tmp_path)
        fake_prusa = tmp_path / "PrusaSlicer"
        fake_prusa.write_text("#!/bin/sh\necho PrusaSlicer-2.9.4\n")
        fake_prusa.chmod(0o755)

        def fake_run(cmd, *, timeout, retryable_returncodes,
                     remove_partial_output, output_is_complete, cwd=None):
            out = cmd[cmd.index("--output") + 1]
            Path(out).write_text("T0\n; filament used [mm] = 1.0\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            patch(
                "kiln.slicer._find_bambu_dialect_slicer",
                return_value=SlicerInfo(path="/Applications/OrcaSlicer", name="orcaslicer"),
            ),
            patch("kiln.slicer._run_slicer_with_startup_retry", fake_run),
        ):
            result = slice_file(
                threemf,
                output_dir=str(tmp_path / "out"),
                profile=_profile_ini(tmp_path),
                slicer_path=str(fake_prusa),
            )
        assert result.success
        assert result.slicer_choice["name"] == "PrusaSlicer" and result.slicer_choice["why"] == "named"

    def test_multi_slot_profile_keeps_prusa(self, tmp_path):
        """A profile that already expresses the colors (MMU) is not
        second-guessed — PrusaSlicer can print them."""
        threemf = _painted_3mf(tmp_path)
        ini = tmp_path / "mmu.ini"
        ini.write_text(
            "nozzle_diameter = 0.4,0.4,0.4\n"
            "bed_shape = 0x0,256x0,256x256,0x256\n"
        )

        def fake_run(cmd, *, timeout, retryable_returncodes,
                     remove_partial_output, output_is_complete, cwd=None):
            out = cmd[cmd.index("--output") + 1]
            Path(out).write_text("T0\n; filament used [mm] = 1.0\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            patch("kiln.slicer.find_slicer", return_value=_prusa_info()),
            patch("kiln.slicer._find_bambu_dialect_slicer") as probe,
            patch("kiln.slicer._run_slicer_with_startup_retry", fake_run),
        ):
            result = slice_file(
                threemf,
                output_dir=str(tmp_path / "out"),
                profile=str(ini),
            )
        probe.assert_not_called()
        assert result.success

    def test_no_orca_installed_keeps_prusa(self, tmp_path):
        threemf = _painted_3mf(tmp_path)

        def fake_run(cmd, *, timeout, retryable_returncodes,
                     remove_partial_output, output_is_complete, cwd=None):
            out = cmd[cmd.index("--output") + 1]
            Path(out).write_text("T0\n; filament used [mm] = 1.0\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            patch("kiln.slicer.find_slicer", return_value=_prusa_info()),
            patch("kiln.slicer._find_bambu_dialect_slicer",
                  return_value=None),
            patch("kiln.slicer._run_slicer_with_startup_retry", fake_run),
        ):
            result = slice_file(
                threemf,
                output_dir=str(tmp_path / "out"),
                profile=_profile_ini(tmp_path),
            )
        assert result.success
        assert "to keep the colors" not in result.message


class TestProfileSlotCount:
    def test_no_profile_is_one(self):
        assert profile_filament_slots(None) == 1

    def test_three_values_are_three(self, tmp_path):
        ini = tmp_path / "p.ini"
        ini.write_text("nozzle_diameter = 0.4, 0.4, 0.6\n")
        assert profile_filament_slots(str(ini)) == 3


class TestATowerShapedForItsPurge:
    """The Orca dialect purges each change of filament into the tower, so the
    tower is sized from the purge and placed so the plate still fits the
    bed; this test pins that a heavily purging two-color plate slices.
    """

    #: The parts of that plate.
    _PLATE = {"x_min": 22.7, "x_max": 236.2, "y_min": 24.3, "y_max": 219.3, "z_min": 0.0, "z_max": 85.0}
    #: Its purge volumes, and the footprint allowed for the tower at 0.2 mm
    #: layers with two filaments.
    _VOLUMES = ["0", "196", "641", "0"]
    _AREA = 1.25 * (641.0 + 30.0) / 0.2

    def _placed(self, tmp_path, monkeypatch, bbox, *, volumes=None, slots=2, multiplier="1"):
        import kiln.printers.bed_fit as bed_fit

        monkeypatch.setattr(bed_fit, "compute_3mf_geometry_bbox", lambda _path: dict(bbox))
        threemf = _painted_3mf(tmp_path)
        if volumes is not None:
            _with_purge(threemf, volumes, multiplier)
        return _wipe_tower_placement(_SETTINGS, threemf, slots)

    def test_a_full_plate_gets_a_wide_tower_behind_the_parts(self, tmp_path, monkeypatch):
        x, y, wide = self._placed(tmp_path, monkeypatch, self._PLATE, volumes=self._VOLUMES)
        deep = self._AREA / wide
        assert wide * deep == pytest.approx(self._AREA)
        # 5 mm from the parts; 8 mm from the bed's edge, where its skirt goes.
        assert y == pytest.approx(219.3 + 5.0) and y + deep <= 248.0 + 1e-6
        assert x >= 8.0 and x + wide <= 248.0 + 1e-6
        assert wide == pytest.approx(self._AREA / (248.0 - 224.3))

    def test_room_beside_the_parts_keeps_the_tower_narrow(self, tmp_path, monkeypatch):
        beside = {**self._PLATE, "x_min": 20.0, "x_max": 120.0, "y_min": 20.0, "y_max": 120.0}
        x, y, wide = self._placed(tmp_path, monkeypatch, beside, volumes=self._VOLUMES)
        assert (x, wide) == (125.0, PRIME_TOWER_WIDTH_MM)
        assert y >= 8.0 and y + self._AREA / wide <= 248.0 + 1e-6

    def test_each_filament_after_the_first_adds_a_change_a_layer(self, tmp_path, monkeypatch):
        volumes = ["0", "641", "641", "641", "0", "641", "641", "641", "0"]
        shorter = {**self._PLATE, "y_max": 150.0}
        _x, _y, wide = self._placed(tmp_path, monkeypatch, shorter, volumes=volumes, slots=3)
        assert wide == pytest.approx(2 * self._AREA / (248.0 - 155.0))
        # Behind the full plate two changes a layer have no room: no tower.
        assert self._placed(tmp_path, monkeypatch, self._PLATE, volumes=volumes, slots=3) is None

    def test_the_projects_multiplier_scales_the_purge(self, tmp_path, monkeypatch):
        _x, _y, wide = self._placed(tmp_path, monkeypatch, self._PLATE, volumes=self._VOLUMES, multiplier=["0.5"])
        assert wide == pytest.approx(1.25 * (641.0 * 0.5 + 30.0) / 0.2 / (248.0 - 224.3))

    def test_no_room_anywhere_means_no_tower(self, tmp_path, monkeypatch):
        full = {**self._PLATE, "x_min": 6.0, "x_max": 250.0, "y_min": 6.0, "y_max": 250.0}
        assert self._placed(tmp_path, monkeypatch, full, volumes=self._VOLUMES) is None

    @pytest.mark.parametrize("volumes", [None, ["0", "100", "100", "0"], ["0", "many", "x", "0"], ["0", "9e9", "0", "0"]])
    def test_a_file_that_states_no_large_purge_is_placed_as_it_always_was(self, tmp_path, monkeypatch, volumes):
        placed = self._placed(tmp_path, monkeypatch, self._PLATE, volumes=volumes)
        square = _wipe_tower_position(_SETTINGS, str(tmp_path / "painted.3mf"), PRIME_TOWER_WIDTH_MM)
        assert placed == (*square, PRIME_TOWER_WIDTH_MM)

    def test_the_width_chosen_is_the_width_the_slicer_is_given(self):
        wide = settings_to_orca_presets(
            _SETTINGS, name="t", filament_colors=_COLORS, wipe_tower_xy=(60.0, 224.0), wipe_tower_width_mm=125.5,
        ).process
        assert (wide["prime_tower_width"], wide["wipe_tower_x"], wide["wipe_tower_y"]) == ("125.5", "60.00", "224.00")


# ---------------------------------------------------------------------------
# Binary: the real slicer, the real claim
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _installed(_ORCA), reason="OrcaSlicer not installed")
class TestRealOrcaMulticolor:
    """Driven with a BUNDLED profile, the one every slicing door resolves, so
    this class tests Kiln's real path.

    The parts sit mid-bed so the plate is within the printable area; the
    refusal of an off-bed plate is pinned in ``test_slicer_refusals.py``.
    """

    #: The bed center of the A1 the bundled profile is for, less half a part.
    _MID_BED = (113.0, 113.0)

    def test_painted_3mf_keeps_all_colors(self, tmp_path):
        """The headline: three painted colors in, three tools out, with
        actual tool changes — the exact measurement the
        multicolor_flattened advisory takes, asserted positively."""
        from kiln.slicer_profiles import resolve_slicer_profile

        result = slice_file(
            _painted_3mf(tmp_path, at=self._MID_BED),
            output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile("bambu_a1"),
            slicer_path=_ORCA,
            timeout=600,
        )
        assert result.success, result.message
        assert "crashed" not in result.message
        tools, changes = _count_tools(result.output_path)
        assert tools == ["0", "1", "2"]
        assert changes > 0

    def test_a_project_with_real_purge_volumes_still_slices_on_the_bed(self, tmp_path):
        """Three colors in every layer: the tower is sized for the purge, stays
        on the bed, and the slice succeeds.
        """
        from kiln.slicer_profiles import resolve_slicer_profile

        painted = _with_purge(_painted_3mf(tmp_path, at=self._MID_BED), ["0", "641", "641", "641", "0", "641", "641", "641", "0"])
        result = slice_file(
            painted, output_dir=str(tmp_path / "out"), profile=resolve_slicer_profile("bambu_a1"),
            slicer_path=_ORCA, timeout=600,
        )
        assert result.success, result.message
        tools, changes = _count_tools(result.output_path)
        assert tools == ["0", "1", "2"] and changes > 0
        x0, x1, y0, y1 = _extruded_bounds(result.output_path)
        assert x0 >= 0.0 and y0 >= 0.0 and x1 <= 256.0 and y1 <= 256.0, (x0, x1, y0, y1)
        # A tower that took the purge is far larger than the 30 mm part.
        assert (x1 - x0) * (y1 - y0) > 4000.0

    def test_unpainted_model_still_slices_single_filament(self, tmp_path):
        """Regression: the multicolor machinery must not touch a plain
        single-filament slice."""
        from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf

        cube = _write_cube_stl(tmp_path / "cube.stl")
        x, y = self._MID_BED
        composed = compose_multicolor_3mf(
            [ColorPart(cube, extruder=1, name="cube", x=x, y=y)],
            output_path=str(tmp_path / "plain.3mf"),
        )
        assert composed["success"], composed
        from kiln.slicer_profiles import resolve_slicer_profile

        result = slice_file(
            composed["output_path"],
            output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile("bambu_a1"),
            slicer_path=_ORCA,
            timeout=600,
        )
        assert result.success, result.message
        assert "crashed" not in result.message
        tools, _changes = _count_tools(result.output_path)
        assert len(tools) <= 1


def _slab_stl(path: Path, z0: float, z1: float, wide: float = 40.0) -> str:
    """A flat square block from *z0* to *z1*, its corner at the origin."""
    v = [(x, y, z) for z in (z0, z1) for x, y in ((0, 0), (wide, 0), (wide, wide), (0, wide))]
    faces = [
        (0, 3, 2), (0, 2, 1), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
        (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
    ]
    with open(path, "wb") as fh:
        fh.write(b"\0" * 80 + struct.pack("<I", len(faces)))
        for face in faces:
            fh.write(struct.pack("<3f", 0, 0, 0))
            for i in face:
                fh.write(struct.pack("<3f", *v[i]))
            fh.write(struct.pack("<H", 0))
    return str(path)


def _slicer_settings(gcode_path: str) -> dict[str, str]:
    """The settings the slicer wrote into the file it sliced, as it holds them."""
    found = re.findall(r"^; ([a-z0-9_]+) = ?(.*)$", Path(gcode_path).read_text(errors="replace"), re.M)
    return {key: value.strip() for key, value in found}


def _filament_by_layer(gcode_path: str) -> dict[float, set[int]]:
    """Layer top -> the filaments that lay plastic on the part there, counted
    from 1.  The tower is left out; nothing selected yet is the first."""
    layers: dict[float, set[int]] = {}
    z, tool, tower = None, 0, False
    for line in Path(gcode_path).read_text(errors="replace").splitlines():
        if found := re.match(r"; Z_HEIGHT:\s*([\d.]+)|;Z:([\d.]+)", line):
            z = float(found[1] or found[2])
        elif "WIPE_TOWER_START" in line or "CP TOOLCHANGE START" in line:
            tower = True
        elif "WIPE_TOWER_END" in line or "CP TOOLCHANGE END" in line:
            tower = False
        elif (found := re.match(r"T(\d+)\b", line)) and int(found[1]) < 16:
            tool = int(found[1])
        elif z is not None and not tower and re.match(r"G1 .*X.*E\.?\d", line):
            layers.setdefault(z, set()).add(tool + 1)
    return layers


@pytest.mark.parametrize(
    "slicer",
    [
        pytest.param(path, id=name, marks=pytest.mark.skipif(not _installed(path), reason=f"{name} not installed"))
        for name, path in (("OrcaSlicer", _ORCA), ("BambuStudio", _BAMBU_STUDIO))
    ],
)
class TestEveryLayerPrintsInItsOwnFilament:
    """A part of stacked colors, sliced for real: each layer is laid down in
    the filament the file gives it, from the first layer to the last."""

    @pytest.mark.parametrize(
        "bands",
        [
            [(0.0, 3.0, 1), (3.0, 4.0, 2)],
            [(0.0, 1.0, 2), (1.0, 4.0, 1), (4.0, 5.0, 2)],
            [(0.0, 2.0, 1), (2.0, 3.0, 3), (3.0, 4.0, 2)],
        ],
        ids=["a second color on top", "a second color under and over", "three colors"],
    )
    def test_the_colors_stand_where_the_file_puts_them(self, tmp_path, slicer, bands):
        from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf
        from kiln.slicer_profiles import resolve_slicer_profile

        parts = [
            ColorPart(_slab_stl(tmp_path / f"band{i}.stl", z0, z1), extruder=filament, name=f"band{i}", x=108.0, y=108.0)
            for i, (z0, z1, filament) in enumerate(bands)
        ]
        composed = compose_multicolor_3mf(parts, output_path=str(tmp_path / "bands.3mf"))
        assert composed["success"], composed
        result = slice_file(
            composed["output_path"], output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile("bambu_a1"), slicer_path=slicer, timeout=600,
        )
        assert result.success, result.message
        assert result.multicolor_flattened is None, result.message

        held = _slicer_settings(result.output_path)
        filaments = len(held["filament_colour"].split(";"))  # spelling-ok: slicer key
        assert filaments == max(filament for _, _, filament in bands)
        for key in PER_FILAMENT_BY_PLACE:
            if held.get(key):
                assert len(re.split(r"[;,]", held[key])) == filaments, key

        layers = _filament_by_layer(result.output_path)
        # Every layer the bands make is read: 0.2 mm layers to the top.
        assert len(layers) == round(max(z1 for _, z1, _ in bands) / 0.2)
        wrong = {
            top: used for top, used in layers.items()
            if used != {next(f for z0, z1, f in bands if z0 <= top - 0.1 < z1)}
        }
        assert wrong == {}


    def test_the_values_stated_are_the_slicers_own(self, tmp_path, slicer):
        """A slice in one filament agrees with the per-filament settings Kiln
        states."""
        from kiln.multicolor_3mf import ColorPart, compose_multicolor_3mf
        from kiln.slicer_profiles import resolve_slicer_profile

        composed = compose_multicolor_3mf(
            [ColorPart(_slab_stl(tmp_path / "one.stl", 0.0, 2.0), extruder=1, name="one", x=108.0, y=108.0)],
            output_path=str(tmp_path / "one.3mf"),
        )
        assert composed["success"], composed
        result = slice_file(
            composed["output_path"], output_dir=str(tmp_path / "out"),
            profile=resolve_slicer_profile("bambu_a1"), slicer_path=slicer, timeout=600,
        )
        assert result.success, result.message
        held = _slicer_settings(result.output_path)
        # The prime volume is Kiln's own amount, stated with the tower.
        known = {key: held[key] for key in PER_FILAMENT_BY_PLACE if key in held and key != "filament_prime_volume"}
        assert len(known) >= 3
        assert known == {key: PER_FILAMENT_BY_PLACE[key] for key in known}


# ---------------------------------------------------------------------------
# A file that opens with a filament other than the first says so as a command
# ---------------------------------------------------------------------------


def _opens_with(note: str | None, later: str | None = "T0", first: str | None = None) -> str:
    """A sliced body: an optional opening-filament note, an optional
    selection before the first extrusion, one layer, an optional later
    selection, a second layer."""
    out = ["; EXECUTABLE_BLOCK_START", "M190 S65", "M104 S220 T1", "; MACHINE_START_GCODE_END"]
    if note:
        out.append(note)
    out += ["M109 S220 T1", "G90", "M83"]
    if first:
        out.append(first)
    out += ["; CHANGE_LAYER", "; Z_HEIGHT: 0.2", "G1 Z.2", "G1 E.8 F1800", "G1 X10 Y10 E.5"]
    if later:
        out.append(later)
    out += ["; CHANGE_LAYER", "; Z_HEIGHT: 0.4", "G1 Z.4", "G1 X20 Y10 E.5"]
    out += ["; filament_colour = #FFFFFF;#000000", "; filament_type = PLA;PLA"]
    return "\n".join(out) + "\n"


class TestTheOpeningFilamentIsStated:
    def test_the_selection_is_written_after_the_note(self, tmp_path):
        from kiln.gcode import extruded_mm_per_tool, state_first_filament, tool_changes

        path = tmp_path / "plate.gcode"
        path.write_text(_opens_with(";VT1 H-1"))
        assert tool_changes(path.read_text()) == (1, 2)

        assert state_first_filament(str(path)) == 1

        lines = path.read_text().splitlines()
        assert lines[lines.index(";VT1 H-1") + 1] == "T1"
        assert tool_changes(path.read_text()) == (1, 2)
        per_tool = extruded_mm_per_tool(path.read_text())
        assert per_tool[1] > 0 and per_tool[0] > 0

    @pytest.mark.parametrize(
        "body",
        [
            _opens_with(";VT1 H-1", first="T1"),
            _opens_with(None),
            _opens_with(";VT0 H-1", later="T1"),
            _opens_with(";VT1 H-1", later=None),
            _opens_with(";VT255 H-1"),
        ],
        ids=["already selects", "no note", "first tray", "never changes", "not a tray"],
    )
    def test_any_other_file_is_left_byte_for_byte(self, tmp_path, body):
        from kiln.gcode import state_first_filament

        path = tmp_path / "plate.gcode"
        path.write_text(body)
        assert state_first_filament(str(path)) is None
        assert path.read_text() == body

    def test_the_count_reads_the_opening_filament_from_the_note(self):
        """A file that opens on the filament its slicer notes, and selects
        one other, changes once between two filaments, whichever opens."""
        from kiln.gcode import tool_changes

        assert tool_changes(_opens_with(";VT0 H-1", later="T1")) == (1, 2)
        assert tool_changes(_opens_with(";VT1 H-1", later="T0")) == (1, 2)
        assert tool_changes(_opens_with(";VT1 H-1", first="T1", later="T0")) == (1, 2)
        assert tool_changes(_opens_with(";VT1 H-1", later=None)) == (0, 1)
        assert tool_changes(_opens_with(";VT255 H-1", later="T1")) == (0, 1)
        # With no note the count is the selections alone.
        assert tool_changes(_opens_with(None, later="T1")) == (0, 1)
        assert tool_changes(_opens_with(None, first="T1", later="T0")) == (1, 2)
        assert tool_changes(_opens_with(None, later=None)) == (0, 0)

    def test_a_missing_file_is_no_error(self, tmp_path):
        from kiln.gcode import state_first_filament

        assert state_first_filament(str(tmp_path / "gone.gcode")) is None

    def test_the_slice_hands_back_a_file_that_states_it(self, tmp_path):
        threemf = _painted_3mf(tmp_path)

        def fake_run(cmd, *, timeout, retryable_returncodes,
                     remove_partial_output, output_is_complete, cwd=None):
            work_dir = cmd[cmd.index("--outputdir") + 1]
            Path(work_dir, "plate_1.gcode").write_text(_opens_with(";VT1 H-1"))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            patch("kiln.slicer.find_slicer", return_value=_orca_info()),
            patch("kiln.slicer._run_slicer_with_startup_retry", fake_run),
        ):
            result = slice_file(
                threemf,
                output_dir=str(tmp_path / "out"),
                profile=_profile_ini(tmp_path),
            )
        assert result.success
        selections = [ln for ln in Path(result.output_path).read_text().splitlines() if ln in ("T0", "T1")]
        assert selections == ["T1", "T0"]

    def test_the_print_package_loads_the_opening_filament_first(self, tmp_path):
        """The mark's filament is loaded before the first layer and the
        part's after it; unstated, the package loads neither."""
        from kiln.gcode import state_first_filament
        from kiln.printers.bambu_3mf import KILN_COLOR_CHANGE_NOTE, _reset_cache, build_bambu_3mf

        def loads(body: str) -> list[str]:
            _reset_cache()
            out = tmp_path / "out.3mf"
            build_bambu_3mf(body, str(out), printer_model="bambu_a1")
            with zipfile.ZipFile(out) as zf:
                plate = zf.read("Metadata/plate_1.gcode").decode(errors="replace")
            _reset_cache()
            return [ln.split()[1] for ln in plate.splitlines() if KILN_COLOR_CHANGE_NOTE in ln]

        path = tmp_path / "plate.gcode"
        path.write_text(_opens_with(";VT1 H-1"))
        assert loads(path.read_text()) == []

        state_first_filament(str(path))
        assert loads(path.read_text()) == ["S1A", "S0A"]


# ---------------------------------------------------------------------------
# The tower keeps clear of what is printed around the part
# ---------------------------------------------------------------------------


def _gap(xy: tuple[float, float], threemf: str, width: float = 30.0) -> float:
    """The clear distance from the part's outline to a tower at *xy*."""
    from kiln.printers.bed_fit import compute_3mf_geometry_bbox

    bbox = compute_3mf_geometry_bbox(threemf)
    x, y = xy
    return max(x - bbox["x_max"], bbox["x_min"] - (x + width), y - bbox["y_max"], bbox["y_min"] - (y + width))


class TestTowerClearOfSupports:
    """The tower is placed clear of the part's supports as well as its
    outline."""

    def test_tree_supports_move_the_tower_out(self, tmp_path):
        threemf = _painted_3mf(tmp_path, at=(100.0, 100.0))
        plain = _gap(_wipe_tower_position(_SETTINGS, threemf, 30.0), threemf)
        trees = {**_SETTINGS, "support_material": "1", "support_material_style": "organic"}
        with_trees = _gap(_wipe_tower_position(trees, threemf, 30.0), threemf)
        # The tower stands clear of the tree supports around the part.
        assert with_trees >= 5.0 + 6.5, with_trees
        assert with_trees > plain

    def test_other_supports_move_it_out_less(self, tmp_path):
        threemf = _painted_3mf(tmp_path, at=(100.0, 100.0))
        grid = _gap(_wipe_tower_position({**_SETTINGS, "support_material": "1"}, threemf, 30.0), threemf)
        trees = _gap(
            _wipe_tower_position(
                {**_SETTINGS, "support_material": "1", "support_material_style": "organic"}, threemf, 30.0,
            ),
            threemf,
        )
        plain = _gap(_wipe_tower_position(_SETTINGS, threemf, 30.0), threemf)
        assert plain < grid < trees

    def test_the_wider_gap_still_lands_on_the_bed(self, tmp_path):
        trees = {**_SETTINGS, "support_material": "1", "support_material_style": "organic"}
        for at in ((100.0, 100.0), (200.0, 110.0), (20.0, 110.0), (110.0, 200.0)):
            threemf = _painted_3mf(tmp_path, at=at)
            x, y = _wipe_tower_position(trees, threemf, 30.0)
            assert x >= 0 and x + 30 <= 256 and y >= 0 and y + 30 <= 256, (at, x, y)


class TestTowerCollisionIsRetried:
    def _run(self, tmp_path, refusals: int, *, at=(100.0, 100.0), bbox=None, purge=None, settings=None, monkeypatch=None):
        threemf = _painted_3mf(tmp_path, at=at)
        if purge is not None:
            _with_purge(threemf, purge)
        if bbox is not None:
            import kiln.printers.bed_fit as bed_fit

            monkeypatch.setattr(bed_fit, "compute_3mf_geometry_bbox", lambda _path: dict(bbox))
        towers: list = []
        runs = {"n": 0}

        def fake_run(cmd, *, timeout, retryable_returncodes,
                     remove_partial_output, output_is_complete, cwd=None):
            runs["n"] += 1
            work_dir = cmd[cmd.index("--outputdir") + 1]
            if runs["n"] <= refusals:
                return SimpleNamespace(
                    returncode=155, stdout="", stderr="Path conflicts found between WipeTower and part\n",
                )
            Path(work_dir, "plate_1.gcode").write_text("T0\nT1\nT2\n; filament used [mm] = 1.0\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        import kiln.slicer as slicer_module

        real = slicer_module._wipe_tower_placement

        def watched(settings, input_abs, slots, extra_mm=0.0, room=None, **how):
            placed = real(settings, input_abs, slots, extra_mm, room, **how)
            towers.append((extra_mm, placed))
            return placed

        ini = tmp_path / "profile.ini"
        ini.write_text("".join(f"{k} = {v}\n" for k, v in {**_SETTINGS, **(settings or {})}.items()))
        self.towers, self.runs, self.threemf = towers, runs, threemf
        with (
            patch("kiln.slicer.find_slicer", return_value=_orca_info()),
            patch("kiln.slicer._run_slicer_with_startup_retry", fake_run),
            patch("kiln.slicer._wipe_tower_placement", watched),
        ):
            return slice_file(threemf, output_dir=str(tmp_path / "out"), profile=str(ini))

    def test_a_tower_collision_places_the_tower_further_and_slices_again(self, tmp_path):
        result = self._run(tmp_path, refusals=1)
        assert result.success
        assert [extra for extra, _ in self.towers] == [0.0, 10.0] and self.runs["n"] == 2
        first, second = (_gap(placed[:2], self.threemf) for _, placed in self.towers)
        assert second - first == pytest.approx(10.0)

    def test_the_tower_is_placed_further_twice_and_no_more(self, tmp_path):
        from kiln.slicer import SlicerRefusal

        with pytest.raises(SlicerRefusal) as refused:
            self._run(tmp_path, refusals=99)
        assert refused.value.code == "OBJECTS_COLLIDE"
        assert [extra for extra, _ in self.towers] == [0.0, 10.0, 20.0] and self.runs["n"] == 3
        gaps = [_gap(placed[:2], self.threemf) for _, placed in self.towers]
        assert gaps[1] - gaps[0] == pytest.approx(10.0) and gaps[2] - gaps[0] == pytest.approx(20.0)

    def test_the_refusal_is_said_about_the_tower_kiln_placed(self, tmp_path):
        from kiln.slicer import SlicerRefusal

        with pytest.raises(SlicerRefusal) as refused:
            self._run(tmp_path, refusals=99)
        said = str(refused.value)
        assert "prime tower" in said and "Move the part" in said
        assert "join them into one object" not in said

    #: A plate with room behind the parts for a tower sized for three
    #: filaments' purge, and none once it must stand 10 mm further from them.
    _FULL = {"x_min": 22.7, "x_max": 236.2, "y_min": 24.3, "y_max": 205.0, "z_min": 0.0, "z_max": 85.0}

    def test_a_collided_slice_is_never_made_again_with_no_tower(self, tmp_path, monkeypatch):
        """With no room further out the next try has no tower at all: that is
        not sliced, and the refusal stands."""
        from kiln.slicer import SlicerRefusal

        with pytest.raises(SlicerRefusal) as refused:
            self._run(tmp_path, refusals=1, bbox=self._FULL, purge=["0", "196", "641", "0"], monkeypatch=monkeypatch)
        assert refused.value.code == "OBJECTS_COLLIDE" and "prime tower" in str(refused.value)
        assert self.towers[0][1] is not None, "the first try had a tower"
        assert self.towers[1] == (10.0, None), "further out there is no room for one"
        assert self.runs["n"] == 1, "the slicer is not run again without a tower"

    def test_a_tower_with_nowhere_else_to_go_is_not_sliced_again_where_it_stood(self, tmp_path, monkeypatch):
        """No side of the part has room, so the tower stands in the bed's
        corner however far out it is asked to go: one slice, one refusal."""
        from kiln.slicer import SlicerRefusal

        wide = {"x_min": 20.0, "x_max": 236.0, "y_min": 20.0, "y_max": 236.0, "z_min": 0.0, "z_max": 10.0}
        with pytest.raises(SlicerRefusal):
            self._run(tmp_path, refusals=99, bbox=wide, monkeypatch=monkeypatch)
        assert self.towers[0][1] == self.towers[1][1], "the corner, both times"
        assert self.runs["n"] == 1

    def test_two_parts_colliding_are_not_retried(self, tmp_path):
        from kiln.slicer import SlicerRefusal, _tower_collided

        parts = SlicerRefusal("x", kind="paths_collide", code="OBJECTS_COLLIDE", slicer="s", objects=("lid", "box"))
        tower = SlicerRefusal("x", kind="paths_collide", code="OBJECTS_COLLIDE", slicer="s", objects=("WipeTower", "box"))
        assert not _tower_collided(parts)
        assert _tower_collided(tower)


class TestATowerIsPlacedForTheSizeItPrints:
    """Bambu Studio builds a square tower whatever width it is told, larger
    with each filament and with a thinner layer.  A printer whose own change
    of filament purges away from the plate has no purge in its tower."""

    #: How wide its tower prints at 0.2 mm layers, without the brim, by filaments.
    _PRINTS = {2: 24.1, 3: 33.0, 4: 38.5, 5: 43.6, 6: 49.5, 8: 57.0}
    #: Parts with 46 mm of clear bed at their right and 126 mm behind them.
    _PARTS = {"x_min": 20.0, "x_max": 200.0, "y_min": 20.0, "y_max": 120.0, "z_min": 0.0, "z_max": 20.0}

    def _placed(self, tmp_path, monkeypatch, slots, *, settings=None, volumes=None, room=None, **how):
        import kiln.printers.bed_fit as bed_fit

        monkeypatch.setattr(bed_fit, "compute_3mf_geometry_bbox", lambda _path: dict(self._PARTS))
        threemf = _painted_3mf(tmp_path)
        if volumes is not None:
            _with_purge(threemf, volumes)
        return _wipe_tower_placement({**_SETTINGS, **(settings or {})}, threemf, slots, room=room, **how)

    def _stands_clear(self, placed, prints: float) -> None:
        x, y, wide = placed
        assert wide == PRIME_TOWER_WIDTH_MM
        assert min(x, y) >= 5.0 and max(x, y) + prints <= 251.0, "the tower runs off the bed"
        assert x >= 205.0 or y >= 125.0, "the tower stands on the parts"

    @pytest.mark.parametrize("filaments", sorted(_PRINTS))
    def test_a_square_tower_stands_on_the_bed_and_clear_of_the_parts(self, tmp_path, monkeypatch, filaments):
        placed = self._placed(tmp_path, monkeypatch, filaments, square=True)
        self._stands_clear(placed, self._PRINTS[filaments])

    def test_a_thinner_layer_makes_a_square_tower_larger(self, tmp_path, monkeypatch):
        thin = {"layer_height": "0.12"}
        self._stands_clear(self._placed(tmp_path, monkeypatch, 4, settings=thin, square=True), 48.1)

    def test_the_room_a_square_tower_needs_is_told(self, tmp_path, monkeypatch):
        room: dict = {}
        self._placed(tmp_path, monkeypatch, 8, room=room, square=True)
        assert room["need_mm"][0] == room["need_mm"][1] >= self._PRINTS[8]

    def test_a_purge_that_leaves_the_plate_takes_no_room_on_it(self, tmp_path, monkeypatch):
        volumes = ["0" if i == j else "280" for i in range(4) for j in range(4)]
        on_the_tower = self._placed(tmp_path, monkeypatch, 4, volumes=volumes)
        elsewhere = self._placed(tmp_path, monkeypatch, 4, volumes=volumes, purged_elsewhere=True)
        assert on_the_tower != elsewhere, "a tower that takes the purge is placed for its size"
        assert elsewhere == self._placed(tmp_path, monkeypatch, 4)

    @pytest.mark.parametrize(("program", "purge", "square", "elsewhere"), [
        ("OrcaSlicer", None, False, False), ("OrcaSlicer", "1", False, False), ("OrcaSlicer", "0", False, True),
        ("BambuStudio", None, True, False),
    ])
    def test_the_slicer_and_the_printers_settings_say_which(self, tmp_path, monkeypatch, program, purge, square, elsewhere):
        import kiln.slicer as slicer_module

        monkeypatch.setattr(
            slicer_module, "_whole_file_machine_facts",
            lambda *_a, **_k: {} if purge is None else {"purge_in_prime_tower": purge},
        )
        asked: dict = {}

        def placement(*_args, **how):
            asked.update(how)
            return 100.0, 100.0, PRIME_TOWER_WIDTH_MM

        def fake_run(cmd, **_kwargs):
            Path(cmd[cmd.index("--outputdir") + 1], "plate_1.gcode").write_text("T0\nT1\nT2\n; filament used [mm] = 1.0\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        source = _painted_3mf(tmp_path)
        with (
            patch("kiln.slicer._wipe_tower_placement", placement),
            patch("kiln.slicer._run_slicer_with_startup_retry", fake_run),
        ):
            slicer_module._slice_with_orca(
                SlicerInfo(path=f"/fake/{program}", name=program.lower()), source, str(tmp_path / "out.gcode"),
                profile=_profile_ini(tmp_path), extra_args=None, timeout=60,
                multicolor=detect_3mf_multicolor(source), whole_file=True,
            )
        assert asked == {"square": square, "purged_elsewhere": elsewhere}


class TestAShapedTowerKeepsClearOfSupportsToo:
    """The tower sized for a file's purge is placed by its own code: it
    allows for the supports round the part as the square one does."""

    _PLATE = {"x_min": 20.0, "x_max": 120.0, "y_min": 20.0, "y_max": 120.0, "z_min": 0.0, "z_max": 85.0}

    def _x(self, tmp_path, monkeypatch, settings):
        import kiln.printers.bed_fit as bed_fit

        monkeypatch.setattr(bed_fit, "compute_3mf_geometry_bbox", lambda _path: dict(self._PLATE))
        threemf = _painted_3mf(tmp_path)
        _with_purge(threemf, ["0", "196", "641", "0"])
        x, _y, _wide = _wipe_tower_placement({**_SETTINGS, **settings}, threemf, 2)
        return x - self._PLATE["x_max"]

    def test_it_stands_further_from_a_part_with_tree_supports(self, tmp_path, monkeypatch):
        assert self._x(tmp_path, monkeypatch, {}) == pytest.approx(5.0)
        trees = {"support_material": "1", "support_material_style": "organic"}
        assert self._x(tmp_path, monkeypatch, trees) == pytest.approx(13.0)
        assert self._x(tmp_path, monkeypatch, {"support_material": "1"}) == pytest.approx(8.0)


class TestNoPlaceForATowerIsSaid:
    """A slice of several filaments with no place on the bed for a prime
    tower is made without one, and says so."""

    #: Parts filling the plate: no side has room for a tower shaped for this
    #: file's purge.
    _FULL = {"x_min": 6.0, "x_max": 250.0, "y_min": 6.0, "y_max": 250.0, "z_min": 0.0, "z_max": 24.0}
    #: The same parts with the right half of the bed free.
    _ROOM = {**_FULL, "x_max": 120.0}

    def _run(self, tmp_path, monkeypatch, bbox, *, source=None, tool=None):
        import kiln.printers.bed_fit as bed_fit

        monkeypatch.setattr(bed_fit, "compute_3mf_geometry_bbox", lambda _path: dict(bbox) if bbox else None)
        if source is None:
            source = _with_purge(_painted_3mf(tmp_path), ["0", "196", "641", "0"])
        seen: dict = {}

        def fake_run(cmd, *, timeout, retryable_returncodes, remove_partial_output, output_is_complete, cwd=None):
            work_dir = cmd[cmd.index("--outputdir") + 1]
            settings = cmd[cmd.index("--load-settings") + 1].split(";")[1]
            seen["process"] = Path(settings).read_text()
            Path(work_dir, "plate_1.gcode").write_text("T0\nT1\nT2\n; filament used [mm] = 1.0\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.seen = seen
        with (
            patch("kiln.slicer.find_slicer", return_value=_orca_info()),
            patch("kiln.slicer._run_slicer_with_startup_retry", fake_run),
        ):
            if tool is not None:
                return tool(
                    input_path=source, output_dir=str(tmp_path / "out"), printer_id=None,
                    profile=_profile_ini(tmp_path),
                )
            return slice_file(source, output_dir=str(tmp_path / "out"), profile=_profile_ini(tmp_path))

    def test_a_full_plate_is_sliced_without_a_tower_and_says_so(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, self._FULL)
        assert result.success
        assert "enable_prime_tower" not in self.seen["process"], "control: really no tower"
        block = result.to_dict()["prime_tower"]
        assert {k: block[k] for k in ("placed", "why")} == {"placed": False, "why": "no_clear_place"}
        said = block["said"]
        assert said in result.message
        assert said.startswith("This print was sliced with no prime tower: the bed has no clear place for one")
        assert "change of filament or tool" in said and "put fewer parts on the plate" in said

    def test_parts_kiln_cannot_place_are_not_called_a_full_bed(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, None)
        assert result.prime_tower["why"] == "parts_unread"
        assert "could not tell where the parts stand" in result.message
        assert "no clear place" not in result.message

    def test_a_plate_with_room_says_nothing_new(self, tmp_path, monkeypatch):
        result = self._run(tmp_path, monkeypatch, self._ROOM)
        assert result.success
        assert '"enable_prime_tower": "1"' in self.seen["process"], "control: the tower was placed"
        assert result.prime_tower is None and "prime_tower" not in result.to_dict()
        assert "prime tower" not in result.message

    def test_one_filament_says_nothing(self, tmp_path, monkeypatch):
        cube = _write_cube_stl(tmp_path / "cube.stl")
        result = self._run(tmp_path, monkeypatch, self._FULL, source=cube)
        assert result.success
        assert result.prime_tower is None and "prime tower" not in result.message

    def test_the_note_reaches_the_slice_model_reply(self, tmp_path, monkeypatch):
        from kiln import monitor_twin
        from kiln.plugins.slicer_tools import _SlicerToolsPlugin

        monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
        twin = tmp_path / "twin"
        monkeypatch.setattr(monitor_twin, "_TWIN_DIR", twin)
        monkeypatch.setattr(monitor_twin, "_SLICES_FILE", twin / "slices.json")
        monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", twin / "active.json")
        tools: dict = {}

        class _FakeMcp:
            def tool(self, name=None, **_kwargs):
                def decorator(fn):
                    tools[name or fn.__name__] = fn
                    return fn

                return decorator

        _SlicerToolsPlugin().register(_FakeMcp())
        with patch("kiln.server._check_auth", return_value=None):
            reply = self._run(tmp_path, monkeypatch, self._FULL, tool=tools["slice_model"])
        assert reply["success"], reply
        assert reply["prime_tower"]["placed"] is False
        assert reply["prime_tower"]["said"] in reply["message"]

    def test_the_quick_print_step_carries_the_block(self, tmp_path, monkeypatch):
        from kiln.pipelines import _slice_step_data

        result = self._run(tmp_path, monkeypatch, self._FULL)
        assert _slice_step_data(result)["prime_tower"] == result.prime_tower


class TestWhyThereIsNoTower:
    @pytest.mark.parametrize(
        ("bed", "why"),
        [("", "bed_unknown"), ("0x0,35x0,35x35,0x35", "bed_too_small"), (_SETTINGS["bed_shape"], "no_clear_place")],
    )
    def test_each_cause_is_named(self, tmp_path, bed, why):
        from kiln.slicer import _no_tower_why

        assert _no_tower_why({**_SETTINGS, "bed_shape": bed}, _painted_3mf(tmp_path)) == why

    def test_each_cause_is_said_in_its_own_words(self):
        from kiln.slicer import SliceResult, _say_no_tower

        for why, words in (
            ("bed_unknown", "do not state the bed's size"),
            ("bed_too_small", "too small to hold a prime tower"),
            ("file_unmarked", "could not mark the tower's place"),
        ):
            result = SliceResult(success=True, message="Sliced.", prime_tower={"placed": False, "why": why})
            _say_no_tower(result)
            assert words in result.message and "no clear place" not in result.message


class TestATowerThePrinterWipesOnIsNeverLeftOut:
    """A printer whose maker's print settings wipe the nozzle on the side of
    the prime tower at each change of tool is not sliced without a tower."""

    _FULL = TestNoPlaceForATowerIsSaid._FULL
    #: Free strips on the left (7 mm) and right (11 mm) of the usable bed,
    #: both too narrow for the tower; nothing behind or in front.
    _TWO_STRIPS = {"x_min": 20.0, "x_max": 232.0, "y_min": 10.0, "y_max": 246.0, "z_min": 0.0, "z_max": 24.0}

    def _slice(self, tmp_path, monkeypatch, scrape, bbox=None):
        import kiln.printers.bed_fit as bed_fit
        import kiln.slicer as slicer_module

        monkeypatch.setattr(bed_fit, "compute_3mf_geometry_bbox", lambda _path: dict(bbox or self._FULL))
        monkeypatch.setattr(
            slicer_module, "_whole_file_process_facts",
            lambda *_a, **_k: {} if scrape is None else {"prime_tower_side_scrape": scrape},
        )
        runs = {"n": 0}

        def fake_run(cmd, **_kwargs):
            runs["n"] += 1
            Path(cmd[cmd.index("--outputdir") + 1], "plate_1.gcode").write_text("T0\nT1\nT2\n; filament used [mm] = 1.0\n")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        self.runs = runs
        source = _with_purge(_painted_3mf(tmp_path), ["0", "196", "641", "0"])
        with patch("kiln.slicer._run_slicer_with_startup_retry", fake_run):
            return slicer_module._slice_with_orca(
                _orca_info(), source, str(tmp_path / "out.gcode"), profile=_profile_ini(tmp_path), extra_args=None,
                timeout=60, multicolor=detect_3mf_multicolor(source), whole_file=True,
            )

    def test_it_is_refused_before_the_slicer_runs_with_the_room_it_needs(self, tmp_path, monkeypatch):
        from kiln.slicer import SlicerRefusal

        with pytest.raises(SlicerRefusal) as refused:
            self._slice(tmp_path, monkeypatch, "1", bbox=self._TWO_STRIPS)
        said = str(refused.value)
        assert refused.value.code == "NO_ROOM_FOR_PRIME_TOWER" and self.runs["n"] == 0
        assert said.startswith("Kiln did not slice this: this printer's tool change wipes the nozzle on the side")
        # The message states the room this file's tower needs.
        assert "The tower needs about 30 x 280 mm" in said
        # The larger of the two strips, never the smaller (7 x 240, on the left).
        assert "the most room beside the parts is 11 x 240 mm, at the right of the bed" in said
        assert refused.value.room["side"] == "right" and refused.value.room["why"] == "no_clear_place"

    @pytest.mark.parametrize("scrape", [None, "0"])
    def test_with_the_wipe_unstated_or_off_it_slices_and_says_so(self, tmp_path, monkeypatch, scrape):
        result = self._slice(tmp_path, monkeypatch, scrape)
        assert result.success and self.runs["n"] == 1
        assert result.prime_tower["placed"] is False


