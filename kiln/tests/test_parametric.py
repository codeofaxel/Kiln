"""Tests for kiln.parametric — OpenSCAD parameter parsing, updating, validation."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kiln.parametric import (
    DerivedParameterError,
    ParameterDef,
    ParameterWarning,
    ScadModule,
    analyze_scad_structure,
    compile_scad_code,
    insert_into_scad_module,
    modify_scad_module,
    parse_openscad_parameters,
    tweak_and_compile,
    update_openscad_parameter,
    validate_openscad_parameters,
)

# ---------------------------------------------------------------------------
# parse_openscad_parameters
# ---------------------------------------------------------------------------


class TestParseOpenscadParameters:
    """parse_openscad_parameters extracts variable declarations."""

    def test_basic_variable_with_unit_comment(self):
        code = "wall_thickness = 2.5; // mm"
        params = parse_openscad_parameters(code)
        assert len(params) == 1
        p = params[0]
        assert p.name == "wall_thickness"
        assert p.value == 2.5
        assert p.unit == "mm"

    def test_parse_min_max_from_comment(self):
        code = "width = 75; // mm (min: 55, max: 100)"
        params = parse_openscad_parameters(code)
        assert len(params) == 1
        p = params[0]
        assert p.name == "width"
        assert p.value == 75.0
        assert p.min_value == 55.0
        assert p.max_value == 100.0

    def test_parse_degrees_unit(self):
        code = "angle = 45; // degrees"
        params = parse_openscad_parameters(code)
        assert len(params) == 1
        assert params[0].unit == "degrees"
        assert params[0].value == 45.0

    def test_variable_no_comment_defaults_unit(self):
        code = "height = 100;"
        params = parse_openscad_parameters(code)
        assert len(params) == 1
        assert params[0].name == "height"
        assert params[0].value == 100.0
        assert params[0].unit == "mm"

    def test_integer_value_parsed_as_float(self):
        code = "count = 4;"
        params = parse_openscad_parameters(code)
        assert len(params) == 1
        assert params[0].value == 4.0

    def test_stops_at_module_declaration(self):
        code = (
            "wall = 2; // mm\n"
            "module box() {\n"
            "  inner = 10;\n"
            "}\n"
        )
        params = parse_openscad_parameters(code)
        assert len(params) == 1
        assert params[0].name == "wall"

    def test_stops_at_function_declaration(self):
        code = (
            "wall = 2; // mm\n"
            "function double(x) = x * 2;\n"
            "extra = 99;\n"
        )
        params = parse_openscad_parameters(code)
        assert len(params) == 1

    def test_skips_comment_and_blank_lines(self):
        code = (
            "// This is a header comment\n"
            "\n"
            "// Another comment\n"
            "width = 50; // mm\n"
            "depth = 30; // mm\n"
        )
        params = parse_openscad_parameters(code)
        assert len(params) == 2
        assert params[0].name == "width"
        assert params[1].name == "depth"

    def test_multiple_parameters(self):
        code = (
            "width = 50; // mm\n"
            "depth = 30; // mm\n"
            "height = 20; // mm\n"
        )
        params = parse_openscad_parameters(code)
        assert len(params) == 3
        names = [p.name for p in params]
        assert names == ["width", "depth", "height"]

    def test_negative_value(self):
        code = "offset = -5; // mm"
        params = parse_openscad_parameters(code)
        assert len(params) == 1
        assert params[0].value == -5.0

    def test_stops_at_cube(self):
        code = (
            "size = 10; // mm\n"
            "cube([size, size, size]);\n"
        )
        params = parse_openscad_parameters(code)
        assert len(params) == 1

    def test_stops_at_use_keyword(self):
        code = (
            "wall = 2; // mm\n"
            'use <MCAD/boxes.scad>\n'
        )
        params = parse_openscad_parameters(code)
        assert len(params) == 1

    def test_stops_at_include_keyword(self):
        code = (
            "wall = 2; // mm\n"
            'include <config.scad>\n'
        )
        params = parse_openscad_parameters(code)
        assert len(params) == 1

    def test_parse_min_only(self):
        code = "wall = 2; // mm (min: 1.5)"
        params = parse_openscad_parameters(code)
        assert params[0].min_value == 1.5
        assert params[0].max_value is None

    def test_parse_max_only(self):
        code = "wall = 2; // mm (max: 10)"
        params = parse_openscad_parameters(code)
        assert params[0].max_value == 10.0
        assert params[0].min_value is None

    def test_parse_range_fallback(self):
        code = "width = 50; // mm (30 - 80)"
        params = parse_openscad_parameters(code)
        assert params[0].min_value == 30.0
        assert params[0].max_value == 80.0

    def test_empty_code_returns_empty(self):
        assert parse_openscad_parameters("") == []

    def test_only_comments_returns_empty(self):
        assert parse_openscad_parameters("// just a comment\n// another") == []


class TestParseDerivedParameters:
    """parse_openscad_parameters surfaces parameters computed from others."""

    def test_derived_line_surfaced_with_expression_and_depends_on(self):
        code = (
            "outer = 30; // mm\n"
            "wall = 2; // mm\n"
            "inner = outer - 2*wall; // mm inner size\n"
        )
        params = parse_openscad_parameters(code)
        assert [p.name for p in params] == ["outer", "wall", "inner"]
        inner = params[2]
        assert inner.derived is True
        assert inner.value is None
        assert inner.expression == "outer - 2*wall"
        assert inner.depends_on == ["outer", "wall"]
        assert inner.unit == "mm"
        assert inner.description == "inner size"
        assert inner.min_value is None
        assert inner.max_value is None

    def test_literal_lines_are_not_derived(self):
        params = parse_openscad_parameters("wall = 2; // mm")
        assert params[0].derived is False
        assert params[0].expression == ""
        assert params[0].depends_on == []

    def test_depends_on_orders_by_first_use_without_repeats(self):
        code = (
            "a = 1;\n"
            "b = 2;\n"
            "c = b + a * b;\n"
        )
        params = parse_openscad_parameters(code)
        assert params[2].depends_on == ["b", "a"]

    def test_derived_may_depend_on_another_derived(self):
        code = (
            "outer = 30;\n"
            "inner = outer - 4;\n"
            "half = inner / 2;\n"
        )
        params = parse_openscad_parameters(code)
        assert params[2].derived is True
        assert params[2].depends_on == ["inner"]

    def test_reference_to_name_declared_later_is_derived(self):
        # OpenSCAD top-level assignments are order-independent.
        code = (
            "inner = outer * 2;\n"
            "outer = 30;\n"
        )
        params = parse_openscad_parameters(code)
        assert [p.name for p in params] == ["inner", "outer"]
        assert params[0].derived is True
        assert params[0].depends_on == ["outer"]
        assert params[1].derived is False
        assert params[1].value == 30.0

    def test_name_declared_nowhere_is_not_a_dependency(self):
        code = (
            "wall = 2;\n"
            "inner = outer - 2*wall;\n"
        )
        params = parse_openscad_parameters(code)
        assert params[1].derived is True
        assert params[1].depends_on == ["wall"]

    def test_parameters_after_a_forward_reference_are_kept(self):
        code = (
            "inner = outer - 2*wall; // mm inner size\n"
            "outer = 30; // mm\n"
            "wall = 2; // mm\n"
            "height = 12; // mm\n"
        )
        params = parse_openscad_parameters(code)
        assert [p.name for p in params] == ["inner", "outer", "wall", "height"]
        assert params[0].derived is True
        assert params[0].depends_on == ["outer", "wall"]
        assert [p.value for p in params[1:]] == [30.0, 2.0, 12.0]

    def test_forward_reference_to_a_derived_name_is_derived(self):
        code = (
            "c = b + 1;\n"
            "b = a * 2;\n"
            "a = 10;\n"
        )
        params = parse_openscad_parameters(code)
        assert [p.name for p in params] == ["c", "b", "a"]
        assert params[0].depends_on == ["b"]
        assert params[1].depends_on == ["a"]

    def test_chained_derived_lists_the_name_the_line_references(self):
        code = (
            "a = 10;\n"
            "b = a * 2;\n"
            "c = b + 1;\n"
        )
        params = parse_openscad_parameters(code)
        assert params[2].derived is True
        assert params[2].depends_on == ["b"]
        assert params[1].depends_on == ["a"]

    def test_line_referencing_no_parameter_still_ends_the_block(self):
        code = (
            "inner = outer - 1;\n"
            "outer = 30;\n"
            "dims = [10, 20, 30];\n"
            "extra = 5;\n"
        )
        params = parse_openscad_parameters(code)
        assert [p.name for p in params] == ["inner", "outer"]
        assert params[0].depends_on == ["outer"]

    def test_vector_literal_stays_ignored(self):
        code = (
            "size = 10;\n"
            "dims = [10, 20, 30];\n"
            "extra = 5;\n"
        )
        params = parse_openscad_parameters(code)
        assert [p.name for p in params] == ["size"]

    def test_string_mentioning_a_param_stays_ignored(self):
        code = (
            "wall = 2;\n"
            'label = "the wall";\n'
        )
        params = parse_openscad_parameters(code)
        assert [p.name for p in params] == ["wall"]

    def test_function_of_nothing_known_stays_ignored(self):
        code = (
            "wall = 2;\n"
            "twist = sin(45) * 3;\n"
        )
        params = parse_openscad_parameters(code)
        assert [p.name for p in params] == ["wall"]

    def test_block_still_stops_at_module(self):
        code = (
            "outer = 30;\n"
            "wall = 2;\n"
            "inner = outer - 2*wall;\n"
            "module box() {\n"
            "  deeper = inner + 1;\n"
            "}\n"
        )
        params = parse_openscad_parameters(code)
        assert [p.name for p in params] == ["outer", "wall", "inner"]

    def test_derived_to_dict_carries_new_fields(self):
        code = "outer = 30;\ninner = outer - 4;\n"
        d = parse_openscad_parameters(code)[1].to_dict()
        assert d["derived"] is True
        assert d["value"] is None
        assert d["expression"] == "outer - 4"
        assert d["depends_on"] == ["outer"]

    def test_literal_to_dict_omits_expression_keys(self):
        d = parse_openscad_parameters("wall = 2;")[0].to_dict()
        assert d["derived"] is False
        assert "expression" not in d
        assert "depends_on" not in d


# ---------------------------------------------------------------------------
# update_openscad_parameter
# ---------------------------------------------------------------------------


class TestUpdateOpenscadParameter:
    """update_openscad_parameter replaces values in source code."""

    def test_basic_update(self):
        code = "wall = 2; // mm"
        result = update_openscad_parameter(code, "wall", 5)
        assert "wall = 5; // mm" in result

    def test_update_preserves_comment(self):
        code = "wall_thickness = 2; // mm (min: 1, max: 10)"
        result = update_openscad_parameter(code, "wall_thickness", 4)
        assert "wall_thickness = 4; // mm (min: 1, max: 10)" in result

    def test_raises_for_nonexistent_parameter(self):
        code = "wall = 2; // mm"
        with pytest.raises(ValueError, match="not_here"):
            update_openscad_parameter(code, "not_here", 5)

    def test_update_integer_to_float(self):
        code = "count = 4;"
        result = update_openscad_parameter(code, "count", 3.5)
        assert "count = 3.5;" in result

    def test_only_target_changed(self):
        code = "width = 50; // mm\ndepth = 30; // mm\n"
        result = update_openscad_parameter(code, "depth", 40)
        assert "width = 50; // mm" in result
        assert "depth = 40; // mm" in result

    def test_update_float_value(self):
        code = "wall = 2.5; // mm"
        result = update_openscad_parameter(code, "wall", 3.0)
        assert "wall = 3; // mm" in result

    def test_update_to_integer_representation(self):
        """When new value has no fractional part, use int form."""
        code = "size = 10.5; // mm"
        result = update_openscad_parameter(code, "size", 10.0)
        assert "size = 10;" in result

    def test_refuses_derived_param_naming_formula_and_inputs(self):
        code = (
            "outer = 30; // mm\n"
            "wall = 2; // mm\n"
            "inner = outer - 2*wall;\n"
        )
        with pytest.raises(
            DerivedParameterError,
            match=r"inner = outer - 2\*wall.*change outer, wall instead",
        ):
            update_openscad_parameter(code, "inner", 20)

    def test_derived_refusal_is_a_value_error(self):
        code = "outer = 30;\ninner = outer - 4;\n"
        with pytest.raises(ValueError, match="derived"):
            update_openscad_parameter(code, "inner", 20)

    def test_inputs_of_a_derived_param_still_update(self):
        code = "outer = 30;\ninner = outer - 4;\n"
        result = update_openscad_parameter(code, "outer", 50)
        assert "outer = 50;" in result
        assert "inner = outer - 4;" in result


# ---------------------------------------------------------------------------
# validate_openscad_parameters
# ---------------------------------------------------------------------------


class TestValidateOpenscadParameters:
    """validate_openscad_parameters checks values against limits."""

    @patch("kiln.material_limits.limits_for")
    def test_derived_params_are_skipped(self, mock_profile):
        mock_profile.return_value = SimpleNamespace(
            design_limits=lambda: {"min_wall_thickness_mm": 1.2},
        )
        code = (
            "wall = 0.5; // mm\n"
            "inner_wall = wall * 2; // mm\n"
        )
        warnings = validate_openscad_parameters(code, material="pla")
        assert [w.parameter_name for w in warnings] == ["wall"]

    def test_no_material_returns_empty_when_in_range(self):
        code = "wall = 2; // mm (min: 1, max: 5)"
        warnings = validate_openscad_parameters(code)
        assert warnings == []

    def test_no_material_comment_range_violation_below_min(self):
        code = "wall = 0.5; // mm (min: 1, max: 5)"
        warnings = validate_openscad_parameters(code)
        assert len(warnings) == 1
        assert warnings[0].limit_type == "min"
        assert warnings[0].limit_value == 1.0

    def test_no_material_comment_range_violation_above_max(self):
        code = "wall = 10; // mm (min: 1, max: 5)"
        warnings = validate_openscad_parameters(code)
        assert len(warnings) == 1
        assert warnings[0].limit_type == "max"

    @patch("kiln.material_limits.limits_for")
    def test_material_wall_thickness_violation(self, mock_profile):
        mock_profile.return_value = SimpleNamespace(
            design_limits=lambda: {"min_wall_thickness_mm": 1.2},
        )
        code = "wall_thickness = 0.8; // mm"
        warnings = validate_openscad_parameters(code, material="pla")
        assert any(
            w.parameter_name == "wall_thickness" and w.limit_type == "min"
            for w in warnings
        )

    @patch("kiln.material_limits.limits_for")
    def test_material_hole_diameter_violation(self, mock_profile):
        mock_profile.return_value = SimpleNamespace(
            design_limits=lambda: {"min_hole_diameter_mm": 2.0},
        )
        code = "hole_size = 1.0; // mm"
        warnings = validate_openscad_parameters(code, material="pla")
        assert any(
            w.parameter_name == "hole_size" and w.limit_type == "min"
            for w in warnings
        )

    @patch("kiln.material_limits.limits_for")
    def test_parameter_within_limits_no_warning(self, mock_profile):
        mock_profile.return_value = SimpleNamespace(
            design_limits=lambda: {"min_wall_thickness_mm": 1.0},
        )
        code = "wall_thickness = 2.0; // mm"
        warnings = validate_openscad_parameters(code, material="pla")
        assert warnings == []

    @patch("kiln.material_limits.limits_for")
    def test_multiple_violations(self, mock_profile):
        mock_profile.return_value = SimpleNamespace(
            design_limits=lambda: {
                "min_wall_thickness_mm": 1.2,
                "min_hole_diameter_mm": 2.0,
            },
        )
        code = (
            "wall_thickness = 0.5; // mm\n"
            "hole_diameter = 1.0; // mm\n"
        )
        warnings = validate_openscad_parameters(code, material="pla")
        param_names = [w.parameter_name for w in warnings]
        assert "wall_thickness" in param_names
        assert "hole_diameter" in param_names

    def test_comment_min_max_violation_combined(self):
        code = (
            "width = 10; // mm (min: 20, max: 100)\n"
            "height = 200; // mm (min: 5, max: 50)\n"
        )
        warnings = validate_openscad_parameters(code)
        assert len(warnings) == 2
        names = {w.parameter_name for w in warnings}
        assert names == {"width", "height"}

    @patch("kiln.material_limits.limits_for")
    def test_bridge_span_exceeds_max(self, mock_profile):
        mock_profile.return_value = SimpleNamespace(
            design_limits=lambda: {"max_bridge_length_mm": 20},
        )
        code = "bridge_span = 30; // mm"
        warnings = validate_openscad_parameters(code, material="pla")
        assert any(w.limit_type == "max" for w in warnings)

    @patch("kiln.material_limits.limits_for")
    def test_overhang_angle_exceeds_max(self, mock_profile):
        mock_profile.return_value = SimpleNamespace(
            design_limits=lambda: {"max_unsupported_overhang_deg": 50},
        )
        code = "overhang_angle = 60; // degrees"
        warnings = validate_openscad_parameters(code, material="pla")
        assert any(w.limit_type == "max" for w in warnings)

    def test_no_params_returns_empty(self):
        code = "module box() { cube([10,10,10]); }"
        assert validate_openscad_parameters(code) == []

    @patch("kiln.material_limits.limits_for")
    def test_recommended_wall_warning(self, mock_profile):
        """Value between min and recommended triggers a recommendation warning."""
        mock_profile.return_value = SimpleNamespace(
            design_limits=lambda: {
                "min_wall_thickness_mm": 0.8,
                "recommended_wall_thickness_mm": 1.6,
            },
        )
        code = "wall_thickness = 1.0; // mm"
        warnings = validate_openscad_parameters(code, material="pla")
        assert any("recommended" in w.message for w in warnings)

    @patch("kiln.material_limits.limits_for")
    def test_pin_diameter_violation(self, mock_profile):
        mock_profile.return_value = SimpleNamespace(
            design_limits=lambda: {"min_pin_diameter_mm": 3.0},
        )
        code = "pin_width = 1.5; // mm"
        warnings = validate_openscad_parameters(code, material="pla")
        assert any(w.parameter_name == "pin_width" for w in warnings)


# ---------------------------------------------------------------------------
# Dataclass to_dict
# ---------------------------------------------------------------------------


class TestDataclassToDict:
    """Dataclass serialization."""

    def test_parameter_def_to_dict(self):
        p = ParameterDef(
            name="width", value=50.0, unit="mm", description="total width",
            min_value=10.0, max_value=100.0,
        )
        d = p.to_dict()
        assert d["name"] == "width"
        assert d["value"] == 50.0
        assert d["unit"] == "mm"
        assert d["description"] == "total width"
        assert d["min_value"] == 10.0
        assert d["max_value"] == 100.0

    def test_parameter_def_to_dict_no_minmax(self):
        p = ParameterDef(name="height", value=20.0)
        d = p.to_dict()
        assert "min_value" not in d
        assert "max_value" not in d

    def test_parameter_warning_to_dict(self):
        w = ParameterWarning(
            parameter_name="wall",
            current_value=0.5,
            limit_value=1.0,
            limit_type="min",
            message="too thin",
        )
        d = w.to_dict()
        assert d["parameter_name"] == "wall"
        assert d["current_value"] == 0.5
        assert d["limit_value"] == 1.0
        assert d["limit_type"] == "min"
        assert d["message"] == "too thin"


# ---------------------------------------------------------------------------
# compile_scad_code
# ---------------------------------------------------------------------------


class TestCompileScadCode:
    """compile_scad_code compiles OpenSCAD to STL."""

    @patch("kiln.generation.openscad.OpenSCADProvider")
    def test_returns_stl_path(self, MockProvider):
        mock_job = SimpleNamespace(
            id="job1",
            status=SimpleNamespace(value="succeeded"),
            error=None,
        )
        mock_result = SimpleNamespace(local_path="/tmp/test.stl")
        instance = MockProvider.return_value
        instance.generate.return_value = mock_job
        instance.download_result.return_value = mock_result

        path = compile_scad_code("cube([10,10,10]);")
        assert path == "/tmp/test.stl"

    @patch("kiln.generation.openscad.OpenSCADProvider")
    def test_raises_on_failed_job(self, MockProvider):
        mock_job = SimpleNamespace(
            id="job1",
            status=SimpleNamespace(value="failed"),
            error="syntax error",
        )
        instance = MockProvider.return_value
        instance.generate.return_value = mock_job

        with pytest.raises(ValueError, match="compilation failed"):
            compile_scad_code("invalid code")

    @patch("shutil.move")
    @patch("kiln.generation.openscad.OpenSCADProvider")
    def test_moves_to_output_path(self, MockProvider, mock_move):
        mock_job = SimpleNamespace(
            id="job1",
            status=SimpleNamespace(value="succeeded"),
            error=None,
        )
        mock_result = SimpleNamespace(local_path="/tmp/original.stl")
        instance = MockProvider.return_value
        instance.generate.return_value = mock_job
        instance.download_result.return_value = mock_result

        path = compile_scad_code("cube([10,10,10]);", output_path="/tmp/custom.stl")
        mock_move.assert_called_once_with("/tmp/original.stl", "/tmp/custom.stl")
        assert path == "/tmp/custom.stl"


# ---------------------------------------------------------------------------
# A machine-readable header on line 1 survives every door
# ---------------------------------------------------------------------------


_SKETCH_HEADER = '// kiln:sketch/1 {"v": 1, "points": {"A": [0, 0], "B": [40, 0]}}'
_SKETCH_SCAD = (
    _SKETCH_HEADER + "\n"
    "width = 40; // mm\n"
    "height = 20; // mm\n"
    "module plate() {\n"
    "    square([width, height]);\n"
    "}\n"
    "plate();\n"
)


class TestHeaderLineSurvivesEveryDoor:
    """A comment header on line 1 reaches every public door byte-for-byte.

    Tools that hand back OpenSCAD may put a machine-readable header on
    line 1 and read it back later.  Nothing in public Kiln may strip,
    move or reformat it: the parser reads past it, the editors leave it,
    and the compiler writes it to the ``.scad`` file as line 1.
    """

    def test_parser_reads_past_the_header(self):
        params = parse_openscad_parameters(_SKETCH_SCAD)
        assert [p.name for p in params] == ["width", "height"]

    def test_update_parameter_keeps_line_one(self):
        out = update_openscad_parameter(_SKETCH_SCAD, "width", 50)
        assert out.splitlines()[0] == _SKETCH_HEADER
        assert "width = 50; // mm" in out

    def test_module_editors_keep_line_one(self):
        inserted = insert_into_scad_module(_SKETCH_SCAD, "plate", "circle(3);")
        assert inserted.splitlines()[0] == _SKETCH_HEADER
        modified = modify_scad_module(
            _SKETCH_SCAD, "plate", "module plate() { cube(1); }"
        )
        assert modified.splitlines()[0] == _SKETCH_HEADER

    @patch("kiln.generation.openscad.OpenSCADProvider")
    def test_tweak_hands_the_compiler_line_one(self, MockProvider):
        instance = MockProvider.return_value
        instance.generate.return_value = SimpleNamespace(
            id="job1", status=SimpleNamespace(value="succeeded"), error=None,
        )
        instance.download_result.return_value = SimpleNamespace(
            local_path="/tmp/tweaked.stl",
        )
        result = tweak_and_compile(_SKETCH_SCAD, "width", 50)
        assert result["updated_code"].splitlines()[0] == _SKETCH_HEADER
        compiled = instance.generate.call_args[0][0]
        assert compiled.splitlines()[0] == _SKETCH_HEADER

    def test_compile_writes_line_one_to_the_scad_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("KILN_OPENSCAD_BACKEND", "cgal")
        written: dict[str, str] = {}

        def fake_run(cmd, *_args, **_kwargs):
            out_path, scad_path = cmd[cmd.index("-o") + 1], cmd[-1]
            with open(scad_path, encoding="utf-8") as fh:
                written["first_line"] = fh.readline().rstrip("\n")
            with open(out_path, "wb") as fh:
                fh.write(b"solid kiln\nendsolid kiln\n")
            return SimpleNamespace(returncode=0, stderr="")

        # The provider looks its binary up when it is built, so the stand-in
        # goes in at that lookup: a machine with no OpenSCAD (CI) runs this too.
        with (
            patch("kiln.generation.openscad._find_openscad", return_value="openscad"),
            patch("kiln.generation.openscad.subprocess.run", side_effect=fake_run),
        ):
            stl = compile_scad_code(_SKETCH_SCAD, output_path=str(tmp_path / "plate.stl"))

        assert written["first_line"] == _SKETCH_HEADER
        assert stl == str(tmp_path / "plate.stl")


# ---------------------------------------------------------------------------
# tweak_and_compile
# ---------------------------------------------------------------------------


class TestTweakAndCompile:
    """tweak_and_compile updates params and compiles."""

    @patch("kiln.generation.openscad.OpenSCADProvider")
    def test_updates_parameter_and_compiles(self, MockProvider):
        mock_job = SimpleNamespace(
            id="job1",
            status=SimpleNamespace(value="succeeded"),
            error=None,
        )
        mock_result = SimpleNamespace(local_path="/tmp/tweaked.stl")
        instance = MockProvider.return_value
        instance.generate.return_value = mock_job
        instance.download_result.return_value = mock_result

        code = "wall = 2; // mm\ncube([wall, wall, wall]);"
        result = tweak_and_compile(code, "wall", 5.0)

        assert result["parameter_name"] == "wall"
        assert result["new_value"] == 5.0
        assert "wall = 5;" in result["updated_code"]
        assert result["stl_path"] == "/tmp/tweaked.stl"
        assert isinstance(result["warnings"], list)

    def test_raises_for_missing_parameter(self):
        code = "wall = 2; // mm\ncube([wall, wall, wall]);"
        with pytest.raises(ValueError, match="not_real"):
            tweak_and_compile(code, "not_real", 5.0)


# ---------------------------------------------------------------------------
# analyze_scad_structure
# ---------------------------------------------------------------------------


class TestAnalyzeScadStructure:
    """analyze_scad_structure parses OpenSCAD code structure."""

    def test_finds_modules(self):
        code = (
            "width = 50; // mm\n"
            "// The base plate\n"
            "module base() {\n"
            "    cube([width, width, 5]);\n"
            "}\n"
            "// Top cover\n"
            "module top() {\n"
            "    cube([width, width, 2]);\n"
            "}\n"
            "base();\n"
            "top();\n"
        )
        structure = analyze_scad_structure(code)
        assert len(structure.modules) == 2
        assert structure.modules[0].name == "base"
        assert structure.modules[0].description == "The base plate"
        assert structure.modules[1].name == "top"
        assert structure.modules[1].description == "Top cover"

    def test_finds_parameters(self):
        code = (
            "width = 50; // mm\n"
            "height = 30; // mm\n"
            "module box() {\n"
            "    cube([width, height, 10]);\n"
            "}\n"
        )
        structure = analyze_scad_structure(code)
        assert len(structure.parameters) == 2

    def test_detects_library_imports(self):
        code = (
            "include <BOSL2/std.scad>\n"
            "use <MCAD/boxes.scad>\n"
            "module test() { cube(10); }\n"
        )
        structure = analyze_scad_structure(code)
        assert structure.has_library_imports is True
        assert "BOSL2" in structure.libraries_used
        assert "MCAD" in structure.libraries_used

    def test_no_imports(self):
        code = "module test() { cube(10); }\n"
        structure = analyze_scad_structure(code)
        assert structure.has_library_imports is False
        assert structure.libraries_used == []

    def test_total_lines(self):
        code = "a = 1;\nb = 2;\nmodule x() { cube(1); }"
        structure = analyze_scad_structure(code)
        assert structure.total_lines == 3

    def test_to_dict(self):
        code = "width = 10; // mm\nmodule box() {\n    cube(width);\n}\n"
        structure = analyze_scad_structure(code)
        d = structure.to_dict()
        assert "parameters" in d
        assert "modules" in d
        assert "total_lines" in d
        assert "has_library_imports" in d
        assert "libraries_used" in d


# ---------------------------------------------------------------------------
# modify_scad_module
# ---------------------------------------------------------------------------


class TestModifyScadModule:
    """modify_scad_module replaces module implementations."""

    def test_replaces_module(self):
        code = (
            "module box() {\n"
            "    cube([10, 10, 10]);\n"
            "}\n"
            "box();\n"
        )
        new_mod = "module box() {\n    sphere(r=5);\n}"
        result = modify_scad_module(code, "box", new_mod)
        assert "sphere(r=5)" in result
        assert "cube([10, 10, 10])" not in result
        assert "box();" in result  # call preserved

    def test_raises_for_missing_module(self):
        code = "module box() { cube(10); }\n"
        with pytest.raises(ValueError, match="not_here"):
            modify_scad_module(code, "not_here", "module not_here() {}")

    def test_error_message_lists_available(self):
        code = "module box() { cube(10); }\nmodule lid() { cube(5); }\n"
        with pytest.raises(ValueError, match="box"):
            modify_scad_module(code, "missing", "module missing() {}")


# ---------------------------------------------------------------------------
# insert_into_scad_module
# ---------------------------------------------------------------------------


class TestInsertIntoScadModule:
    """insert_into_scad_module adds code inside modules."""

    def test_insert_at_end(self):
        code = (
            "module box() {\n"
            "    cube([10, 10, 10]);\n"
            "}\n"
        )
        result = insert_into_scad_module(code, "box", "sphere(r=2);", position="end")
        assert "sphere(r=2);" in result
        assert "cube([10, 10, 10])" in result

    def test_insert_at_start(self):
        code = (
            "module box() {\n"
            "    cube([10, 10, 10]);\n"
            "}\n"
        )
        result = insert_into_scad_module(code, "box", 'color("red")', position="start")
        lines = result.split("\n")
        # The inserted code should appear after the opening brace
        brace_idx = next(i for i, line in enumerate(lines) if "{" in line)
        assert 'color("red")' in lines[brace_idx + 1]

    def test_raises_for_missing_module(self):
        code = "module box() { cube(10); }\n"
        with pytest.raises(ValueError, match="nope"):
            insert_into_scad_module(code, "nope", "sphere(1);")


# ---------------------------------------------------------------------------
# ScadModule.to_dict
# ---------------------------------------------------------------------------


class TestScadModuleToDict:
    """ScadModule serialization."""

    def test_to_dict(self):
        m = ScadModule(
            name="test", line_start=1, line_end=3,
            code="module test() { cube(1); }", description="A test",
        )
        d = m.to_dict()
        assert d["name"] == "test"
        assert d["line_start"] == 1
        assert d["line_end"] == 3
        assert d["description"] == "A test"


# ---------------------------------------------------------------------------
# Template parameters are values
# ---------------------------------------------------------------------------


def _catalog() -> dict:
    import json
    from pathlib import Path

    import kiln

    path = Path(kiln.__file__).parent / "data" / "design_templates.json"
    return {k: v for k, v in json.loads(path.read_text()).items() if not k.startswith("_")}


def _defaults(tpl: dict) -> dict:
    return {name: spec["default"] for name, spec in tpl["parameters"].items()}


_needs_openscad = pytest.mark.skipif(
    __import__("shutil").which("openscad") is None,
    reason="OpenSCAD binary not installed",
)


class TestTemplateValuesAreValues:
    """A template parameter fills one slot with one value: a value carrying
    statements of its own is never pasted into the source as written."""

    INJECTED = "5; translate([200,0,0]) cube([10,10,77])"

    def test_a_number_slot_refuses_statements(self):
        from kiln.parametric import render_template_scad

        tpl = _catalog()["phone_stand"]
        with pytest.raises(ValueError, match="'thickness' takes a number"):
            render_template_scad(tpl, {**_defaults(tpl), "thickness": self.INJECTED})

    def test_the_template_tool_refuses_it_before_compiling(self):
        from kiln.server import generate_from_template

        with patch("kiln.server._get_generation_provider") as provider:
            result = generate_from_template("phone_stand", {"thickness": self.INJECTED})

        assert result.get("success") is False
        assert result["error"]["code"] == "VALIDATION_ERROR"
        assert "thickness" in result["error"]["message"]
        provider.assert_not_called()

    @pytest.mark.parametrize("value, rendered", [(6, "6"), (6.5, "6.5"), ("6", "6"), (" 6.5 ", "6.5"), ("-1e1", "-1e1")])
    def test_numbers_and_numeric_text_still_fill_the_slot(self, value, rendered):
        from kiln.parametric import render_template_scad

        tpl = _catalog()["phone_stand"]
        source = render_template_scad(tpl, {**_defaults(tpl), "thickness": value})
        before = tpl["scad_template"]
        assert before.count("${thickness}") >= 1
        assert source.count(rendered) >= before.count("${thickness}")
        assert "${thickness}" not in source

    @pytest.mark.parametrize("value", [True, None, [5], {"a": 1}, float("nan"), float("inf"), "5mm", "", "5 6"])
    def test_a_number_slot_refuses_everything_else(self, value):
        from kiln.parametric import render_template_scad

        tpl = _catalog()["phone_stand"]
        with pytest.raises(ValueError, match="thickness"):
            render_template_scad(tpl, {**_defaults(tpl), "thickness": value})

    def test_text_cannot_end_the_string_it_sits_in(self):
        from kiln.parametric import render_template_scad

        tpl = _catalog()["plant_label_stake"]
        label = 'A"; cube(99); x="'
        source = render_template_scad(tpl, {**_defaults(tpl), "text_string": label})
        assert 'txt = "A\\"; cube(99); x=\\"";' in source

    def test_a_trailing_backslash_cannot_swallow_the_closing_quote(self):
        from kiln.parametric import render_template_scad

        tpl = _catalog()["plant_label_stake"]
        source = render_template_scad(tpl, {**_defaults(tpl), "text_string": "A\\"})
        assert 'txt = "A\\\\";' in source

    def test_text_keeps_ordinary_punctuation(self):
        from kiln.parametric import render_template_scad

        tpl = _catalog()["plant_label_stake"]
        source = render_template_scad(tpl, {**_defaults(tpl), "text_string": "Mom's Basil #2; (hot)"})
        assert 'txt = "Mom\'s Basil #2; (hot)";' in source

    def test_text_refuses_control_characters(self):
        from kiln.parametric import render_template_scad

        tpl = _catalog()["plant_label_stake"]
        with pytest.raises(ValueError, match="text_string"):
            render_template_scad(tpl, {**_defaults(tpl), "text_string": "A\x00B"})

    def test_a_parameter_named_like_a_special_variable_does_not_rewrite_it(self):
        from kiln.parametric import render_template_scad

        tpl = {"scad_template": "$fn = 64;\nw = ${w};\ncube(w);\n", "parameters": {"w": {"default": 5}}}
        source = render_template_scad(tpl, {"w": 5, "fn": "3; cube(99)"})
        assert source.startswith("$fn = 64;\nw = 5;\ncube(w);\n")

    def test_text_in_an_unquoted_slot_is_refused(self):
        """What makes a slot take text is where it sits, not what the
        template says about it: a slot outside a string takes a number."""
        from kiln.parametric import render_template_scad

        tpl = {"scad_template": 'a = "${s}";\nb = ${s};\n', "parameters": {"s": {"default": "x", "type": "string"}}}
        with pytest.raises(ValueError, match="'s' takes a number"):
            render_template_scad(tpl, {"s": "cube(99)"})

    def test_every_catalog_template_still_renders_at_its_defaults(self):
        from kiln.parametric import render_template_scad

        for template_id, tpl in _catalog().items():
            source = render_template_scad(tpl, _defaults(tpl))
            assert "${" not in source, template_id

    def test_every_text_parameter_in_the_catalog_sits_inside_a_string(self):
        """A text default in a slot outside a string would stop rendering;
        this is the catalog-side half of the rule."""
        from kiln.parametric import template_slot_values

        for template_id, tpl in _catalog().items():
            assert "$$" not in tpl["scad_template"], template_id
            values = template_slot_values(tpl["scad_template"], _defaults(tpl))
            assert set(values) == set(tpl["parameters"]), template_id

    @_needs_openscad
    @pytest.mark.use_real_openscad_probe
    def test_injected_label_text_builds_no_extra_geometry(self):
        """The part itself: a label carrying a far-away cube must come back
        the size of a label stake."""
        import trimesh

        from kiln.parametric import compile_scad_code, render_template_scad

        tpl = _catalog()["plant_label_stake"]
        label = 'A"; translate([500,0,0]) cube(50); x="'
        source = render_template_scad(tpl, {**_defaults(tpl), "text_string": label})
        mesh = trimesh.load(compile_scad_code(source, timeout=120))
        assert max(mesh.extents) < 300


@_needs_openscad
class TestARelativeOutputPath:
    """A relative ``output_path`` names a file in the caller's working
    folder, though OpenSCAD runs in a scratch folder of its own, and the
    path handed back is absolute."""

    def test_the_part_lands_where_the_caller_said(self, tmp_path, monkeypatch):
        from pathlib import Path

        monkeypatch.chdir(tmp_path)

        path = compile_scad_code("cube([10, 10, 10]);", output_path="part.stl")

        assert Path(path).is_absolute()
        assert Path(path).resolve() == (tmp_path / "part.stl").resolve()
        assert (tmp_path / "part.stl").stat().st_size > 84


def test_an_expression_whose_string_never_closes_is_read_through_once():
    from kiln.parametric import _referenced_params

    began = time.process_time()
    assert _referenced_params('width + "' + '\\"' * 15_000, {"width"}) == ["width"]
    assert time.process_time() - began < 1.0
    assert _referenced_params('str("a \\"width\\" of ", width, depth)', {"width", "depth"}) == ["width", "depth"]


@pytest.mark.parametrize(("report", "sentence"), [
    ("ERROR: Assertion '(wall >= 1.2)' failed: \"The wall is too thin. \" in file a.scad, line 3", "The wall is too thin."),
    ("Assertion 'a' failed: \"the first\"\nAssertion 'b' failed: \"the second\"", "the first"),
    ("ERROR: Assertion 'false' failed in file a.scad, line 3", None),
    ("Assertion 'a' failed: \"never closed", None), ("Parser error", None), ("", None), (None, None),
])
def test_a_templates_own_sentence_is_lifted_out_of_the_report(report, sentence):
    from kiln.parametric import template_refusal

    assert template_refusal(report) == sentence


@pytest.mark.parametrize("line", [
    "x = " + " " * 1_600 + "y", "x = y" + " " * 20_000 + "z", "x = 1; // (" + " " * 40_000 + "y",
], ids=["after the sign", "in the value", "in the range"])
def test_a_line_with_a_long_gap_is_read_through_once(line):
    began = time.process_time()
    names = [found.name for found in parse_openscad_parameters(f"wall = 2; // mm\n{line}\n")]
    assert time.process_time() - began < 1.0
    assert names[0] == "wall"


def test_a_setting_line_reads_the_same_however_it_is_spaced():
    for line in ("inner=wall*2;//inside", "inner  =  wall*2  ;  //  inside", "inner = wall*2; // inside"):
        found = {p.name: p for p in parse_openscad_parameters(f"wall = 2; // mm (min: 1, max: 5)\n{line}\n")}
        assert (found["inner"].expression, found["inner"].depends_on) == ("wall*2", ["wall"]), line
        assert (found["wall"].min_value, found["wall"].max_value) == (1.0, 5.0)
