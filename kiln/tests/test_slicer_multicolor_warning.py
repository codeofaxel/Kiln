"""Multicolor-flatten note, made by the slice and carried by every door.

A multicolor 3MF (compose_multicolor_3mf or compose_painted_3mf) sliced
through a single-filament configuration prints in one filament.  The slice
itself says so (:func:`kiln.slicer.slice_file` records
``multicolor_flattened`` and puts the sentence in its message), so every
door that carries a slice result says it.

These tests cover the detection helpers, the note
(``_multicolor_flatten_advisory``, the engine's
:func:`kiln.slicer.multicolor_flatten_note`), the slice recording it, and
the ``slice_model`` tool carrying it (real tool, slicer stood in).  The note
warns and never blocks; any detection failure reads as "not multicolor".
"""

from __future__ import annotations

import ast
import struct
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from kiln.multicolor_3mf import (
    ColorPart,
    compose_multicolor_3mf,
    compose_painted_3mf,
)
from kiln.plugins.slicer_tools import (
    _count_gcode_tools,
    _detect_3mf_multicolor,
    _profile_filament_slots,
)
from kiln.slicer import multicolor_flatten_note as _multicolor_flatten_advisory

# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _write_tri_stl(path: Path, z: float = 0.0) -> str:
    """Minimal binary STL: one triangle (enough for the composer)."""
    with open(path, "wb") as f:
        f.write(b"\x00" * 80)
        f.write(struct.pack("<I", 1))
        f.write(struct.pack("<3f", 0, 0, 1))
        f.write(struct.pack("<3f", 0, 0, z))
        f.write(struct.pack("<3f", 10, 0, z))
        f.write(struct.pack("<3f", 5, 10, z))
        f.write(struct.pack("<H", 0))
    return str(path)


_TETRA_TRIS = [
    ((0, 0, 0), (10, 0, 0), (5, 10, 0)),
    ((0, 0, 0), (5, 10, 0), (5, 5, 8)),
    ((10, 0, 0), (5, 5, 8), (5, 10, 0)),
    ((0, 0, 0), (5, 5, 8), (10, 0, 0)),
]


def _two_color_3mf(tmp_path: Path) -> str:
    """Multi-object form: two parts on two different extruders."""
    a = _write_tri_stl(tmp_path / "a.stl")
    b = _write_tri_stl(tmp_path / "b.stl", z=1.0)
    result = compose_multicolor_3mf(
        [
            ColorPart(a, extruder=1, name="body", color="#AAAAAA"),
            ColorPart(b, extruder=2, name="accent", color="#111111"),
        ],
        output_path=str(tmp_path / "two_color.3mf"),
    )
    assert result["success"], result
    return result["output_path"]


def _skipping_3mf(tmp_path: Path) -> str:
    """Two parts on filaments 1 and 3; filament 2 is used by nothing."""
    a = _write_tri_stl(tmp_path / "a.stl")
    b = _write_tri_stl(tmp_path / "b.stl", z=1.0)
    result = compose_multicolor_3mf(
        [
            ColorPart(a, extruder=1, name="body", color="#AAAAAA"),
            ColorPart(b, extruder=3, name="accent", color="#111111"),
        ],
        output_path=str(tmp_path / "skipping.3mf"),
    )
    assert result["success"], result
    return result["output_path"]


def _plain_3mf(tmp_path: Path) -> str:
    """Single part, single extruder, no color hints — not multicolor."""
    a = _write_tri_stl(tmp_path / "solo.stl")
    result = compose_multicolor_3mf(
        [ColorPart(a, extruder=1, name="solo")],
        output_path=str(tmp_path / "plain.3mf"),
    )
    assert result["success"], result
    return result["output_path"]


def _painted_3mf(tmp_path: Path, colors: list[str | None]) -> str:
    result = compose_painted_3mf(
        _TETRA_TRIS,
        colors,
        output_path=str(tmp_path / "painted.3mf"),
        name="painted",
    )
    assert result["success"], result
    return result["output_path"]


def _single_slot_ini(tmp_path: Path) -> str:
    ini = tmp_path / "single.ini"
    ini.write_text("layer_height = 0.2\nnozzle_diameter = 0.4\n")
    return str(ini)


def _toolless_gcode(tmp_path: Path) -> str:
    g = tmp_path / "out.gcode"
    # M104 T0 is heater targeting, not a tool change — must not count.
    g.write_text("; header\nG28\nM104 T0 S200\nG1 X0 Y0\nG1 X10 Y10 E0.5\n")
    return str(g)


# ---------------------------------------------------------------------------
# _detect_3mf_multicolor
# ---------------------------------------------------------------------------


class TestDetect3mfMulticolor:
    def test_multi_object_two_extruders_detected(self, tmp_path):
        evidence = _detect_3mf_multicolor(_two_color_3mf(tmp_path))
        assert evidence is not None
        assert evidence["extruders"] == [1, 2]

    def test_plain_single_part_not_detected(self, tmp_path):
        assert _detect_3mf_multicolor(_plain_3mf(tmp_path)) is None

    def test_two_parts_same_extruder_same_color_not_detected(self, tmp_path):
        a = _write_tri_stl(tmp_path / "a.stl")
        b = _write_tri_stl(tmp_path / "b.stl", z=1.0)
        result = compose_multicolor_3mf(
            [
                ColorPart(a, extruder=1, name="a", color="#AAAAAA"),
                ColorPart(b, extruder=1, name="b", color="#AAAAAA"),
            ],
            output_path=str(tmp_path / "one_filament.3mf"),
        )
        assert result["success"], result
        assert _detect_3mf_multicolor(result["output_path"]) is None

    def test_painted_two_colors_detected(self, tmp_path):
        path = _painted_3mf(
            tmp_path, ["#FF0000", "#FF0000", "#0000FF", None],
        )
        evidence = _detect_3mf_multicolor(path)
        assert evidence is not None
        assert evidence["palette_colors"] == 2

    def test_painted_single_color_not_detected(self, tmp_path):
        path = _painted_3mf(tmp_path, ["#FF0000"] * 4)
        assert _detect_3mf_multicolor(path) is None

    @pytest.mark.parametrize(
        "attribute",
        ["paint_color", "slic3rpe:mmu_segmentation"],
    )
    def test_native_paint_attribute_detected(self, tmp_path, attribute):
        """Slicer-native painted models (BambuStudio paint_color /
        PrusaSlicer mmu_segmentation) are detected when they carry two-plus
        DISTINCT paint states — a painting that is one state everywhere is
        one filament, and flattening it loses nothing."""
        path = tmp_path / "native_paint.3mf"
        model = (
            '<?xml version="1.0"?><model><resources><object id="1">'
            f"<mesh><triangles><triangle v1=\"0\" v2=\"1\" v3=\"2\" {attribute}=\"4\"/>"
            f"<triangle v1=\"0\" v2=\"2\" v3=\"3\" {attribute}=\"8\"/>"
            "</triangles></mesh></object></resources></model>"
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", model)
        evidence = _detect_3mf_multicolor(str(path))
        assert evidence is not None
        assert evidence["paint_attribute"] in (
            "paint_color", "mmu_segmentation",
        )

    def test_sub_triangle_painting_counts_filaments_not_strings(self, tmp_path):
        """Distinct paint encodings are counted by the filaments their leaves
        reference, not by string.  Here three distinct strings — state 2 painted
        whole ("8"), and two split shapes whose leaves are states 2 and 0 ("081" /
        "085") — reference two filaments: paint state 2 and the base filament,
        which is filament 1 when the file names none.
        """
        path = tmp_path / "split_paint.3mf"
        model = (
            '<?xml version="1.0"?><model><resources><object id="1">'
            '<mesh><triangles>'
            '<triangle v1="0" v2="1" v3="2" paint_color="8"/>'
            '<triangle v1="0" v2="2" v3="3" paint_color="081"/>'
            '<triangle v1="1" v2="2" v3="3" paint_color="085"/>'
            "</triangles></mesh></object></resources></model>"
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", model)
        evidence = _detect_3mf_multicolor(str(path))
        assert evidence is not None
        assert evidence["paint_filaments"] == 2

    def test_single_state_sub_triangle_painting_is_one_filament(self, tmp_path):
        """A painting that is state 1 everywhere — even via distinct full
        and split encodings — references one filament; flattening it loses
        nothing, so it must not read as multicolor.  ("4" is state 1
        whole; "441" is a two-way split whose leaves are both state 1.)"""
        path = tmp_path / "one_state.3mf"
        model = (
            '<?xml version="1.0"?><model><resources><object id="1">'
            '<mesh><triangles>'
            '<triangle v1="0" v2="1" v3="2" paint_color="4"/>'
            '<triangle v1="0" v2="2" v3="3" paint_color="441"/>'
            "</triangles></mesh></object></resources></model>"
        )
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("3D/3dmodel.model", model)
        assert _detect_3mf_multicolor(str(path)) is None

    def test_corrupt_zip_reads_as_not_multicolor(self, tmp_path):
        corrupt = tmp_path / "corrupt.3mf"
        corrupt.write_bytes(b"this is not a zip archive")
        assert _detect_3mf_multicolor(str(corrupt)) is None

    def test_missing_file_reads_as_not_multicolor(self, tmp_path):
        assert _detect_3mf_multicolor(str(tmp_path / "nope.3mf")) is None


# ---------------------------------------------------------------------------
# _profile_filament_slots
# ---------------------------------------------------------------------------


class TestProfileFilamentSlots:
    def test_no_profile_is_single_slot(self):
        assert _profile_filament_slots(None) == 1

    def test_single_value_nozzle_diameter(self, tmp_path):
        assert _profile_filament_slots(_single_slot_ini(tmp_path)) == 1

    def test_two_value_nozzle_diameter(self, tmp_path):
        ini = tmp_path / "dual.ini"
        ini.write_text("nozzle_diameter = 0.4,0.4\n")
        assert _profile_filament_slots(str(ini)) == 2

    def test_missing_key_is_single_slot(self, tmp_path):
        ini = tmp_path / "bare.ini"
        ini.write_text("layer_height = 0.2\n")
        assert _profile_filament_slots(str(ini)) == 1

    def test_unreadable_profile_is_single_slot(self, tmp_path):
        assert _profile_filament_slots(str(tmp_path / "gone.ini")) == 1

    def test_bundled_profile_is_single_slot(self):
        """Pin the premise: Kiln's bundled profiles are single-extruder."""
        from kiln.slicer_profiles import resolve_slicer_profile

        assert _profile_filament_slots(resolve_slicer_profile("ender3")) == 1


# ---------------------------------------------------------------------------
# _count_gcode_tools
# ---------------------------------------------------------------------------


class TestCountGcodeTools:
    def test_toolless_gcode(self, tmp_path):
        assert _count_gcode_tools(_toolless_gcode(tmp_path)) == (0, 0)

    def test_two_tools_counted(self, tmp_path):
        g = tmp_path / "multi.gcode"
        g.write_text("T0\nG1 X0\nT1\nG1 X1\nT0\nG1 X2\n")
        assert _count_gcode_tools(str(g)) == (2, 2)

    def test_repeated_same_tool_is_not_a_change(self, tmp_path):
        g = tmp_path / "same.gcode"
        g.write_text("T0\nG1 X0\nT0\nG1 X1\n")
        assert _count_gcode_tools(str(g)) == (0, 1)

    def test_unreadable_file_returns_none(self, tmp_path):
        assert _count_gcode_tools(str(tmp_path / "gone.gcode")) is None

    def test_pseudo_tools_are_no_change_and_an_indented_selection_is_one(self, tmp_path):
        g = tmp_path / "pseudo.gcode"
        g.write_text("T0\nG1 X0\n  T1 ; in a change routine\nT255\nT1\nT1000\nT0\nM104 T1 S200\n")
        assert _count_gcode_tools(str(g)) == (2, 2)

    def test_none_path_returns_none(self):
        assert _count_gcode_tools(None) is None


# ---------------------------------------------------------------------------
# _multicolor_flatten_advisory
# ---------------------------------------------------------------------------


class TestMulticolorFlattenAdvisory:
    def test_warns_on_multi_object_single_slot(self, tmp_path):
        block, warning = _multicolor_flatten_advisory(
            _two_color_3mf(tmp_path),
            _single_slot_ini(tmp_path),
            _toolless_gcode(tmp_path),
        )
        assert block is not None
        assert block["colors_flattened"] is True
        assert block["extruders"] == [1, 2]
        assert block["tool_changes"] == 0
        assert warning is not None
        assert warning.startswith("Sliced in ONE color")
        assert "the sliced file never changes filament" in warning
        assert "Starting this print asks first." in warning

    def test_warns_on_painted_single_slot(self, tmp_path):
        """Painted files carry native paint attributes, so the painted-on evidence
        (distinct paint filaments) outranks the palette count in the warning
        wording.
        """
        block, warning = _multicolor_flatten_advisory(
            _painted_3mf(tmp_path, ["#FF0000", "#FF0000", "#0000FF", None]),
            _single_slot_ini(tmp_path),
            _toolless_gcode(tmp_path),
        )
        assert block is not None
        assert warning is not None
        assert "colors painted on" in warning
        assert block["paint_filaments"] == 2

    def test_warns_without_gcode_measurement(self, tmp_path):
        """No readable G-code: the structural evidence still warns, just
        without the measured tool-change claim."""
        _block, warning = _multicolor_flatten_advisory(
            _two_color_3mf(tmp_path), _single_slot_ini(tmp_path), None,
        )
        assert warning is not None
        assert "measured" not in warning

    def test_no_warning_for_stl_input(self, tmp_path):
        stl = _write_tri_stl(tmp_path / "part.stl")
        assert _multicolor_flatten_advisory(
            stl, _single_slot_ini(tmp_path), _toolless_gcode(tmp_path),
        ) == (None, None)

    def test_no_warning_for_plain_3mf(self, tmp_path):
        assert _multicolor_flatten_advisory(
            _plain_3mf(tmp_path),
            _single_slot_ini(tmp_path),
            _toolless_gcode(tmp_path),
        ) == (None, None)

    def test_no_warning_when_profile_has_two_slots(self, tmp_path):
        ini = tmp_path / "dual.ini"
        ini.write_text("nozzle_diameter = 0.4,0.4\n")
        assert _multicolor_flatten_advisory(
            _two_color_3mf(tmp_path), str(ini), _toolless_gcode(tmp_path),
        ) == (None, None)

    def test_no_warning_when_gcode_measures_two_tools(self, tmp_path):
        """The measured output outranks the profile read: if two tools
        actually ran, the colors survived — don't cry wolf."""
        g = tmp_path / "multi.gcode"
        g.write_text("T0\nG1 X0\nT1\nG1 X1\n")
        assert _multicolor_flatten_advisory(
            _two_color_3mf(tmp_path), _single_slot_ini(tmp_path), str(g),
        ) == (None, None)

    def test_no_warning_when_a_skipped_filament_number_is_the_only_gap(self, tmp_path):
        """Parts on filaments 1 and 3 use two colors: a slice that selects two
        tools printed them both."""
        g = tmp_path / "two.gcode"
        g.write_text("T0\nG1 X0\nT2\nG1 X1\n")
        assert _multicolor_flatten_advisory(
            _skipping_3mf(tmp_path), _single_slot_ini(tmp_path), str(g),
        ) == (None, None)

    def test_a_skipped_filament_number_counts_the_colors_used(self, tmp_path):
        block, warning = _multicolor_flatten_advisory(
            _skipping_3mf(tmp_path), _single_slot_ini(tmp_path), _toolless_gcode(tmp_path),
        )
        assert block is not None and block["colors_in_file"] == 2
        assert warning is not None and warning.startswith("Sliced in ONE color: this file has 2 colors")

    def test_corrupt_zip_no_warning_no_raise(self, tmp_path):
        corrupt = tmp_path / "corrupt.3mf"
        corrupt.write_bytes(b"not a zip")
        assert _multicolor_flatten_advisory(
            str(corrupt), _single_slot_ini(tmp_path), _toolless_gcode(tmp_path),
        ) == (None, None)


# ---------------------------------------------------------------------------
# slice_model tool wiring (real tool, mocked slicer — house idiom)
# ---------------------------------------------------------------------------


def _register_slicer_tools() -> dict:
    """Register the plugin on a fake MCP and return captured tool fns."""
    from kiln.plugins.slicer_tools import plugin

    tools: dict = {}

    class FakeMCP:
        def tool(self_mcp, name: str | None = None, **_kwargs):
            def decorator(fn):
                tools[name or fn.__name__] = fn
                return fn
            return decorator

    plugin.register(FakeMCP())
    return tools


@pytest.fixture(scope="module")
def slicer_tools():
    return _register_slicer_tools()


class TestSliceModelToolWiring:
    def _slice(self, slicer_tools, tmp_path, input_path: str) -> dict:
        """Run the real slice_model tool with the slicer binary mocked out (the
        mock writes G-code with no tool changes).
        """
        from kiln.slicer import SliceResult

        gcode = _toolless_gcode(tmp_path)
        ini = _single_slot_ini(tmp_path)

        def fake_slice_file(path, **kwargs):
            # What slice_file does after the slicer ran: the note, made by
            # the engine on the file the slicer wrote.
            from kiln.multicolor_3mf import detect_3mf_multicolor
            from kiln.slicer import _say_colors_flattened

            made = SliceResult(
                success=True, output_path=gcode,
                slicer="prusa-slicer", message="ok",
            )
            evidence = detect_3mf_multicolor(path) if str(path).endswith(".3mf") else None
            _say_colors_flattened(made, path, evidence, ini)
            return made

        import kiln.server as _srv

        with patch.object(_srv, "_check_auth", return_value=None), \
                patch.object(
                    _srv, "_resolve_slice_profile_context",
                    return_value=(None, ini),
                ), \
                patch.object(_srv, "_PRINTER_MODEL", None), \
                patch("kiln.slicer.slice_file", side_effect=fake_slice_file):
            return slicer_tools["slice_model"](input_path=input_path)

    def test_two_color_3mf_gets_flatten_warning(self, slicer_tools, tmp_path):
        response = self._slice(
            slicer_tools, tmp_path, _two_color_3mf(tmp_path),
        )
        assert response["success"] is True
        assert response["multicolor_flattened"]["colors_flattened"] is True
        assert response["multicolor_flattened"]["tool_changes"] == 0
        assert response["message"].startswith("Sliced in ONE color: this file has 2 colors")
        assert response["message"].count("Sliced in ONE color") == 1

    def test_corrupt_3mf_slices_clean_without_warning(
        self, slicer_tools, tmp_path,
    ):
        """Detection failure must not break (or noise up) slicing."""
        corrupt = tmp_path / "corrupt.3mf"
        corrupt.write_bytes(b"not a zip")
        response = self._slice(slicer_tools, tmp_path, str(corrupt))
        assert response["success"] is True
        assert "multicolor_flattened" not in response
        assert "warnings" not in response

    def test_stl_slices_clean_without_warning(self, slicer_tools, tmp_path):
        stl = _write_tri_stl(tmp_path / "part.stl")
        response = self._slice(slicer_tools, tmp_path, stl)
        assert response["success"] is True
        assert "multicolor_flattened" not in response
        assert "warnings" not in response


class TestOnePlaceSaysIt:
    """The slice makes the note; no door makes its own."""

    def test_the_slice_records_the_note_and_says_it(self, tmp_path):
        from kiln.multicolor_3mf import detect_3mf_multicolor
        from kiln.slicer import SliceResult, _say_colors_flattened

        source = _two_color_3mf(tmp_path)
        made = SliceResult(success=True, output_path=_toolless_gcode(tmp_path), message="Sliced.")
        _say_colors_flattened(made, source, detect_3mf_multicolor(source), _single_slot_ini(tmp_path))
        assert made.multicolor_flattened["colors_in_file"] == 2
        assert made.multicolor_flattened["tool_changes"] == 0
        assert made.message.startswith("Sliced in ONE color: this file has 2 colors")
        assert made.message.endswith("Sliced.")
        assert made.to_dict()["multicolor_flattened"]["said"] in made.message

    def test_a_slice_that_keeps_its_colors_says_nothing(self, tmp_path):
        from kiln.multicolor_3mf import detect_3mf_multicolor
        from kiln.slicer import SliceResult, _say_colors_flattened

        source = _two_color_3mf(tmp_path)
        g = tmp_path / "two.gcode"
        g.write_text("T0\nG1 X1 E1\nT1\nG1 X2 E1\n")
        made = SliceResult(success=True, output_path=str(g), message="Sliced.")
        _say_colors_flattened(made, source, detect_3mf_multicolor(source), _single_slot_ini(tmp_path))
        assert made.multicolor_flattened is None and made.message == "Sliced."

    def test_a_one_spool_printer_is_never_told_to_install_another_slicer(self, tmp_path):
        """No slicer prints several filaments at once from one spool, so the
        line names none; the spool swap plan says what this printer can do."""
        from kiln.multicolor_3mf import detect_3mf_multicolor
        from kiln.slicer import SliceResult, _say_colors_flattened

        source = _two_color_3mf(tmp_path)
        for chosen in (False, True):
            made = SliceResult(success=True, output_path=_toolless_gcode(tmp_path), message="Sliced.")
            _say_colors_flattened(
                made, source, detect_3mf_multicolor(source), _single_slot_ini(tmp_path),
                chosen=chosen, one_spool=True,
            )
            said = made.multicolor_flattened["said"]
            assert "This printer holds one spool, so Kiln sliced it for one filament." in said
            assert "OrcaSlicer" not in said and "Bambu Studio" not in said and "install" not in said

    def test_a_slice_already_made_by_a_color_keeping_slicer_names_no_other(self, tmp_path):
        from kiln.multicolor_3mf import detect_3mf_multicolor
        from kiln.slicer import SliceResult, _say_colors_flattened

        source = _two_color_3mf(tmp_path)
        made = SliceResult(success=True, output_path=_toolless_gcode(tmp_path), message="Sliced.")
        _say_colors_flattened(made, source, detect_3mf_multicolor(source), _single_slot_ini(tmp_path), made_with="bambu")
        said = made.multicolor_flattened["said"]
        assert said.startswith("Sliced in ONE color") and said.endswith("Starting this print asks first.")
        assert "OrcaSlicer" not in said and "  " not in said

    def test_slice_file_makes_the_note_and_no_door_makes_its_own(self):
        import kiln.plugins.slicer_tools as tools
        import kiln.slicer as slicer

        def callers(module, name: str) -> set[str]:
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            found: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for inner in ast.walk(node):
                        if isinstance(inner, ast.Call) and getattr(inner.func, "id", None) == name:
                            found.add(node.name)
            return found

        assert "_slice_file" in callers(slicer, "_say_colors_flattened")  # slice_file's body
        doors = {"slice_model", "reslice_with_overrides", "slice_and_print"}
        assert not doors & callers(tools, "multicolor_flatten_note")
        assert not hasattr(tools, "_multicolor_flatten_advisory")


class TestPartialFlattening:
    """Warn whenever a painting names more filaments than the config has slots,
    whether some or all of its colors are lost.
    """

    def _six_state_3mf(self, tmp_path):
        colors = ["#F72323", "#FF9A1F", "#FFE81F", "#23C34A", "#2366F7", "#8A2BE2"]
        tris = [
            ((0, 0, 0), (10, 0, i), (5, 10, i + 1)) for i in range(6)
        ]
        return _painted_3mf_from(tmp_path, tris, colors)

    def test_six_colors_two_slots_warns_partial(self, tmp_path):
        path = self._six_state_3mf(tmp_path)
        ini = tmp_path / "dual.ini"
        ini.write_text("nozzle_diameter = 0.4,0.4\n")
        g = tmp_path / "out.gcode"
        g.write_text("T0\nG1 X1 E1\nT1\nG1 X2 E1\n; filament used [mm] = 10, 5\n")
        block, warning = _multicolor_flatten_advisory(path, str(ini), str(g))
        assert block is not None
        assert block["colors_in_file"] == 6
        assert warning.startswith("Sliced in 2 colors: this file has 6")
        assert "some of its colors print together" in warning

    def test_enough_slots_stays_quiet(self, tmp_path):
        path = self._six_state_3mf(tmp_path)
        ini = tmp_path / "six.ini"
        ini.write_text("nozzle_diameter = 0.4,0.4,0.4,0.4,0.4,0.4\n")
        block, warning = _multicolor_flatten_advisory(path, str(ini), None)
        assert block is None and warning is None

    def test_two_color_two_slot_unchanged(self, tmp_path):
        """Two colors, two slots: nothing lost, nothing said."""
        path = _painted_3mf_from(
            tmp_path,
            [((0, 0, 0), (10, 0, 0), (5, 10, 0)),
             ((0, 0, 1), (10, 0, 1), (5, 10, 1))],
            ["#F72323", "#2366F7"],
        )
        ini = tmp_path / "dual.ini"
        ini.write_text("nozzle_diameter = 0.4,0.4\n")
        block, warning = _multicolor_flatten_advisory(path, str(ini), None)
        assert block is None and warning is None


def _painted_3mf_from(tmp_path, tris, colors):
    result = compose_painted_3mf(
        tris, colors, output_path=str(tmp_path / "gauntlet_painted.3mf"),
    )
    assert result["success"], result
    return result["output_path"]
