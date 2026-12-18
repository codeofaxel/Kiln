"""Where Kiln saves a result nobody named a place for.

Every such save goes through ``kiln.output_paths.kiln_temp_dir`` (or
``kiln_output_dir``), so a server running Kiln for many people can give each
request that person's own folder (``REQUEST_OUTPUT_ROOT``) and no two
people's results ever share a folder or a file name.  A save location that
builds its folder from ``tempfile.gettempdir()`` directly (``kiln_generated``,
``kiln_sliced``, ``kiln_previews``, a fixed ``kiln_multi_material.3mf``)
lands every person's results side by side.

The census below fails on a new direct ``gettempdir()`` call, so a save
location added later cannot quietly go back to the shared folder.  A call
that saves nothing (a check of where a caller-named path may point, the
terminal on a person's own computer) is listed with its reason.

A folder can also be shared by being written out: ``"/tmp/kiln_x"`` names
one place for every caller without calling ``gettempdir()`` at all, and the
census did not see it.  (The colored painter saved every multi-angle
picture as ``/tmp/kiln_colored_renders/colored_<angle>.png``, so a second
preview wrote over the first caller's pictures.)  The second census fails on
a temp-folder path written into the code, outside a docstring, unless it is
listed with why it saves nothing there.
"""

from __future__ import annotations

import ast
import os
import shutil
import tempfile
from pathlib import Path

import pytest

from kiln import output_paths

SRC = Path(output_paths.__file__).resolve().parent

#: ``file::function`` -> why a direct ``gettempdir()`` there is not a save
#: location for a caller's result.
NOT_A_SAVE_LOCATION = {
    "serve_siblings.py::_notes_dir": "where each running `kiln serve` on this machine notes the home it serves, for its siblings; machine-wide by design, never a caller's result",
    "output_paths.py::kiln_temp_dir": "the one place the machine's temp folder is the default",
    "output_paths.py::_temp_root": "checks where a caller-named path may point",
    "output_paths.py::_name_reason": "checks where a caller-named path may point",
    "persistence.py::<module>": "the test run's own database",
    "print_keeping.py::picture_roots": "where Kiln deletes plate pictures it recorded making; each is saved in kiln_temp_dir()",
    "dev_home_guard.py::protect": "reads where the temp folder is, to judge whether a home is scratch",
    "plugins/gcode_validation_tools.py::register.validate_print_quality": "checks where a caller-named path may point",
    "plugins/marketplace_tools.py::register.download_model": "checks where a caller-named path may point",
    "plugins/monitoring_tools.py::register.monitor_print_vision": "checks where a caller-named path may point",
    "server.py::printer_snapshot": "checks where a caller-named path may point",
    "generation/openscad.py::validate_scad": "a throwaway compile, deleted before it returns",
    "cli/main.py::report": "the terminal: one person's own computer",
    "cli/main.py::snapshot": "the terminal: one person's own computer",
    "cli/main.py::generate": "the terminal: one person's own computer",
    "cli/main.py::generate_download": "the terminal: one person's own computer",
    "cli/main.py::generate_and_print_cmd": "the terminal: one person's own computer",
}


def _gettempdir_calls(root: Path = SRC) -> set[str]:
    found: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        where: list[str] = []
        rel = path.relative_to(root).as_posix()

        class Visitor(ast.NodeVisitor):
            def visit_FunctionDef(self, node: ast.AST) -> None:
                where.append(node.name)  # type: ignore[attr-defined]
                self.generic_visit(node)
                where.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_Call(self, node: ast.Call) -> None:
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
                if name == "gettempdir":
                    found.add(f"{rel}::{'.'.join(where) or '<module>'}")
                self.generic_visit(node)

        Visitor().visit(tree)
    return found


#: ``file::function`` -> why a temp-folder path written into the code there
#: is not a place Kiln saves a caller's result.
NOT_A_FIXED_SAVE_LOCATION = {
    "served_makes.py::_is_elsewhere": "judges whether a path in a reply names a scratch file on the server that made it; saves nothing",
    "server.py::smart_reprint": "one of the folders searched for a file the person named; reads, saves nothing",
}

#: The machine's temp folders as a path is written.
_TEMP_ROOTS = ("/tmp", "/var/tmp", "/private/tmp")


def _docstrings(tree: ast.AST) -> set[int]:
    """The ``id`` of every docstring constant in *tree*."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                found.add(id(first.value))
    return found


class _TempPathVisitor(ast.NodeVisitor):
    """Collects ``file::function`` for each temp-folder path written into
    one file's code, docstrings left out."""

    def __init__(self, rel: str, skip: set[int], found: set[str]) -> None:
        self.rel, self.skip, self.found, self.where = rel, skip, found, []

    def visit_FunctionDef(self, node: ast.AST) -> None:
        self.where.append(node.name)  # type: ignore[attr-defined]
        self.generic_visit(node)
        self.where.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Constant(self, node: ast.Constant) -> None:
        value = node.value
        if isinstance(value, str) and id(node) not in self.skip and any(
            value == root or value.startswith(root + "/") for root in _TEMP_ROOTS
        ):
            self.found.add(f"{self.rel}::{'.'.join(self.where) or '<module>'}")


def _fixed_temp_paths(root: Path = SRC) -> set[str]:
    """Every ``file::function`` that writes a temp-folder path into its code."""
    found: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        _TempPathVisitor(path.relative_to(root).as_posix(), _docstrings(tree), found).visit(tree)
    return found


def test_no_save_location_writes_out_a_temp_folder():
    written = _fixed_temp_paths()
    unlisted = sorted(written - set(NOT_A_FIXED_SAVE_LOCATION))
    stale = sorted(set(NOT_A_FIXED_SAVE_LOCATION) - written)
    assert not unlisted, (
        f"a temp-folder path written into the code is one folder for every caller; save in "
        f"kiln.output_paths.kiln_temp_dir() / kiln_output_dir(): {unlisted}"
    )
    assert not stale, f"no longer writes a temp-folder path; delete the entry: {stale}"


def test_the_census_sees_a_written_out_temp_folder(tmp_path):
    """The second census can fail: the painter's old constant, and the same
    path inside an f-string, are caught; the same words in a docstring are
    not."""
    planted = tmp_path / "zz_planted_fixed.py"
    planted.write_text(
        '"""Saves to "/tmp/kiln_x" in the old days."""\n'
        '_DIR = "/tmp/kiln_colored_renders"\n\n'
        "def save(i):\n"
        '    """A docstring naming /tmp/kiln_x is prose."""\n'
        '    return f"/var/tmp/kiln_{i}.png"\n',
        encoding="utf-8",
    )
    assert _fixed_temp_paths(tmp_path) == {"zz_planted_fixed.py::<module>", "zz_planted_fixed.py::save"}


def test_every_save_location_reads_the_request_folder():
    calls = _gettempdir_calls()
    unlisted = sorted(calls - set(NOT_A_SAVE_LOCATION))
    stale = sorted(set(NOT_A_SAVE_LOCATION) - calls)
    assert not unlisted, (
        f"save in kiln.output_paths.kiln_temp_dir() / kiln_output_dir(), not gettempdir(): {unlisted}"
    )
    assert not stale, f"no longer calls gettempdir(); delete the entry: {stale}"


def test_the_census_sees_a_new_direct_call(tmp_path):
    """The census can fail: a planted save location is caught by name.

    Planted in a throwaway tree, never in the package: tests that scan the
    source run beside this one, and a file appearing and vanishing under
    them made them fail at random."""
    planted = tmp_path / "zz_planted_for_census.py"
    planted.write_text("import tempfile\n\ndef save():\n    return tempfile.gettempdir()\n", encoding="utf-8")
    assert "zz_planted_for_census.py::save" in _gettempdir_calls(tmp_path)


@pytest.fixture
def request_root(tmp_path):
    root = tmp_path / "their-own"
    root.mkdir()
    token = output_paths.REQUEST_OUTPUT_ROOT.set(str(root))
    try:
        yield root
    finally:
        output_paths.REQUEST_OUTPUT_ROOT.reset(token)


def test_unset_it_is_the_machines_temp_folder_as_before():
    assert output_paths.REQUEST_OUTPUT_ROOT.get() is None
    assert output_paths.kiln_temp_dir() == tempfile.gettempdir()


def test_set_every_result_goes_in_the_requests_own_folder(request_root):
    from kiln import model_visualizer

    assert output_paths.kiln_temp_dir() == str(request_root)
    made = Path(output_paths.kiln_output_dir("kiln_generated"))
    assert made.parent == request_root and made.is_dir()
    assert oct(made.stat().st_mode & 0o777) == "0o700"
    assert Path(model_visualizer._default_output_dir()).parent.parent == request_root


def _triangles(color=(200, 80, 40)):
    from kiln.threemf_parser import ColoredTriangle

    return [
        ColoredTriangle(v0=(0.0, 0.0, 0.0), v1=(10.0, 0.0, 0.0), v2=(0.0, 10.0, 0.0), color=color),
        ColoredTriangle(v0=(0.0, 0.0, 0.0), v1=(0.0, 10.0, 0.0), v2=(0.0, 0.0, 10.0), color=color),
    ]


def test_two_pictures_nobody_named_a_place_for_never_share_a_file():
    """The incident: the painter saved every multi-angle picture under one
    name, so a second call wrote over the first caller's pictures and the
    first caller opened someone else's part."""
    from kiln.colored_renderer import render_colored_mesh_multi_angle

    first = render_colored_mesh_multi_angle(_triangles(), angles=["isometric"], width=64, height=48)[0]["path"]
    kept = Path(first).read_bytes()
    second = render_colored_mesh_multi_angle(
        _triangles(color=(40, 80, 200)), angles=["isometric"], width=64, height=48,
    )[0]["path"]

    assert Path(second).read_bytes() != kept, "the two parts must draw differently for this to prove anything"

    assert Path(first).parent != Path(second).parent
    assert Path(first).read_bytes() == kept


def test_a_painted_picture_nobody_named_a_place_for_lands_in_the_request_folder(request_root):
    from kiln.colored_renderer import render_colored_mesh, render_colored_mesh_multi_angle

    one = render_colored_mesh(_triangles(), width=64, height=48).path
    many = render_colored_mesh_multi_angle(_triangles(), angles=["isometric"], width=64, height=48)[0]["path"]
    for picture in (one, many):
        assert Path(picture).resolve().is_relative_to(request_root.resolve()), picture


def test_a_preview_nobody_named_a_place_for_lands_in_the_request_folder(request_root, tmp_path):
    from kiln.preview import render_multi_view_preview

    mesh = tmp_path / "part.stl"
    mesh.write_text(
        "solid p\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 10 0 0\nvertex 0 10 0\n"
        "endloop\nendfacet\nendsolid p\n",
        encoding="utf-8",
    )
    result = render_multi_view_preview(str(mesh))
    assert Path(result.path).resolve().is_relative_to(request_root.resolve())


@pytest.mark.skipif(shutil.which("openscad") is None, reason="needs OpenSCAD")
def test_a_compiled_model_lands_in_the_request_folder(request_root):
    from kiln.parametric import compile_scad_code

    stl = compile_scad_code("cube(5);", timeout=60)
    assert Path(stl).resolve().is_relative_to(request_root.resolve())
    assert os.path.getsize(stl) > 0
