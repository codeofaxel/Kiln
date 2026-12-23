"""Every kind of file a printer takes, and every model the slicer takes, is
held to the printer's height and to its footprint, at every door that judges it.

The kinds are read from the code, never listed here: what each printer
adapter declares it takes (``supported_extensions``) and the sliced kinds the
start gate names are judged at the start gate and the upload scan; what the
slicer takes is judged at the slice door.  Each kind owns a too-tall and a
too-wide fixture below, or a written reason in a ``NOT_READ`` table; a kind
with neither fails, so a new format arrives with its height check or with
its reason written down.  The tables only shrink.
"""

from __future__ import annotations

import ast
import zipfile
from pathlib import Path

import pytest

from kiln.printers import bed_fit
from kiln.printers.base import _preflight_upload_or_raise, _UnsafeUpload
from kiln.printers.print_gate import _SLICED_SUFFIXES, evaluate_pre_print_gate
from kiln.slicer import INPUT_EXTENSIONS, take_colored_model
from tests._binary_gcode import write_binary_gcode

SRC = Path(__file__).resolve().parents[1] / "src" / "kiln"

#: A synthetic printer from the test catalog: 120 x 120 x 120 mm.
SMALL = "kilntest_small"

#: Too tall and too wide for that printer in every orientation, so no turn
#: of the part could make either fit.
SIZES = {"tall": (20.0, 20.0, 150.0), "wide": (150.0, 20.0, 20.0)}

#: Kinds a printer takes that no door here can measure, and what a person is
#: told instead: the start gate reports the size unread, never a fit.
NOT_READ_BY_PRINTER_DOORS = {
    ".ctb": "a layer-image format with no moves to read; its size is reported unread",
}

#: Models the slicer takes that the slice door cannot measure.
NOT_READ_BY_SLICE_DOOR = {
    ".amf": "no AMF reader here; the file the slicer makes from it is judged at the start gate and the upload scan",
}


# ---------------------------------------------------------------------------
# The kinds, from the code
# ---------------------------------------------------------------------------


def _declared(node: ast.AST) -> ast.AST | None:
    if isinstance(node, ast.keyword) and node.arg == "supported_extensions":
        return node.value
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.value if node.target.id == "supported_extensions" else None
    return None


def _adapter_kinds() -> tuple[set[str], list[str]]:
    """Every extension a printer adapter declares, and the places one is
    declared through anything but a literal (which this cannot read)."""
    kinds: set[str] = set()
    unread: list[str] = []
    for path in sorted((SRC / "printers").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            value = _declared(node)
            if value is None:
                continue
            if not isinstance(value, (ast.Tuple, ast.List, ast.Set)):
                unread.append(f"{path.name}:{getattr(node, 'lineno', value.lineno)}")
                continue
            for element in value.elts:
                if isinstance(element, ast.Constant) and isinstance(element.value, str):
                    kinds.add(element.value.lower())
                else:
                    unread.append(f"{path.name}:{element.lineno}")
    return kinds, unread


def _printer_kinds() -> set[str]:
    return _adapter_kinds()[0] | {s.lower() for s in _SLICED_SUFFIXES}


def _slicer_kinds() -> set[str]:
    return {s.lower() for s in INPUT_EXTENSIONS}


# ---------------------------------------------------------------------------
# Fixtures: one too tall, one too wide, per kind
# ---------------------------------------------------------------------------


def _gcode_text(size: tuple[float, float, float]) -> str:
    """Layers of a ``w`` x ``d`` rectangle up to ``h``, as a slicer writes them."""
    w, d, h = size
    lines = ["G28", "G90", "M83", "G1 Z0 F600"]
    step = max(1.0, h / 20.0)
    z = 0.0
    while z + step <= h + 1e-9:
        z += step
        lines += [";LAYER_CHANGE", f"G1 Z{z:.3f} F600"]
        for x, y in ((10, 10), (10 + w, 10), (10 + w, 10 + d), (10, 10 + d), (10, 10)):
            lines.append(f"G1 X{x:.3f} Y{y:.3f} E0.5 F1800")
    return "\n".join(lines) + "\n"


def _sliced_3mf(path: Path, size: tuple[float, float, float]) -> str:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<?xml version='1.0'?><Types/>")
        zf.writestr("Metadata/plate_1.gcode", _gcode_text(size))
    return str(path)


def _mesh(path: Path, size: tuple[float, float, float]) -> str:
    trimesh = pytest.importorskip("trimesh")
    box = trimesh.creation.box(extents=size)
    box.apply_translation((0.0, 0.0, size[2] / 2.0))
    box.export(str(path))
    return str(path)


def _step(path: Path, size: tuple[float, float, float]) -> str:
    pytest.importorskip("OCP", reason="a real STEP file needs the CAD kernel to write and measure")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.STEPControl import STEPControl_StepModelType, STEPControl_Writer

    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(*size).Shape(), STEPControl_StepModelType.STEPControl_AsIs)
    writer.Write(str(path))
    return str(path)


def _gltf(path: Path, size: tuple[float, float, float]) -> str:
    """The box as a modelling program saves a glTF: in meters, +Y up."""
    trimesh = pytest.importorskip("trimesh")
    w, d, h = (v * 0.001 for v in size)
    box = trimesh.creation.box(extents=(w, h, d))
    if path.suffix == ".glb":
        path.write_bytes(box.export(file_type="glb"))
        return str(path)
    for name, data in box.export(file_type="gltf").items():
        (path if name.endswith(".gltf") else path.with_name(name)).write_bytes(data)
    return str(path)


def _gcode_file(path: Path, size: tuple[float, float, float]) -> str:
    path.write_text(_gcode_text(size), encoding="utf-8")
    return str(path)


def _binary_gcode_file(path: Path, size: tuple[float, float, float]) -> str:
    """The same moves packed the way a slicer writes binary G-code."""
    return write_binary_gcode(path, _gcode_text(size))


#: Per kind a printer takes: the shapes of file that kind can be.
PRINTER_FIXTURES = {
    ".bgcode": {"moves": _binary_gcode_file},
    ".gcode": {"moves": _gcode_file},
    ".gco": {"moves": _gcode_file},
    ".g": {"moves": _gcode_file},
    ".3mf": {"sliced": _sliced_3mf, "model": _mesh},
    ".gcode.3mf": {"sliced": _sliced_3mf},
}

#: Per model the slicer takes.
SLICER_FIXTURES = {
    ".stl": _mesh,
    ".obj": _mesh,
    ".3mf": _mesh,
    ".step": _step,
    ".stp": _step,
    ".glb": _gltf,
    ".gltf": _gltf,
}

PRINTER_CASES = [
    pytest.param(kind, shape, case, id=f"{kind}-{shape}-{case}")
    for kind, shapes in sorted(PRINTER_FIXTURES.items())
    for shape in sorted(shapes)
    for case in sorted(SIZES)
]
SLICER_CASES = [
    pytest.param(kind, case, id=f"{kind}-{case}") for kind in sorted(SLICER_FIXTURES) for case in sorted(SIZES)
]


def _build(tmp_path: Path, kind: str, shape: str, case: str) -> str:
    return PRINTER_FIXTURES[kind][shape](tmp_path / f"part_{case}{kind}", SIZES[case])


class _Printer:
    """An adapter the upload scan judges for the small printer."""

    name = "octoprint"

    def declared_printer_model(self) -> str:
        return SMALL


# ---------------------------------------------------------------------------
# The ledger holds every kind, and only kinds that exist
# ---------------------------------------------------------------------------


class TestEveryKindIsCovered:
    def test_the_kinds_are_found(self):
        kinds, unread = _adapter_kinds()
        assert {".gcode", ".3mf"} <= kinds, kinds
        assert not unread, f"declared through a name, so not read here; write the extensions out: {unread}"

    def test_every_printer_kind_has_fixtures_or_a_reason(self):
        missing = sorted(_printer_kinds() - set(PRINTER_FIXTURES) - set(NOT_READ_BY_PRINTER_DOORS))
        assert not missing, (
            f"a printer takes {missing} and nothing here proves a too-tall or too-wide one is refused: "
            "add its fixtures to PRINTER_FIXTURES, or its reason to NOT_READ_BY_PRINTER_DOORS"
        )

    def test_every_slicer_kind_has_fixtures_or_a_reason(self):
        missing = sorted(_slicer_kinds() - set(SLICER_FIXTURES) - set(NOT_READ_BY_SLICE_DOOR))
        assert not missing, f"the slicer takes {missing} with no fixture and no reason here"

    def test_no_reason_outlives_its_kind(self):
        stale = [k for k in NOT_READ_BY_PRINTER_DOORS if k not in _printer_kinds() or k in PRINTER_FIXTURES]
        stale += [k for k in NOT_READ_BY_SLICE_DOOR if k not in _slicer_kinds() or k in SLICER_FIXTURES]
        assert not stale, f"delete these NOT_READ rows: {stale}"

    def test_the_unread_tables_only_shrink(self):
        assert len(NOT_READ_BY_PRINTER_DOORS) <= 1
        assert len(NOT_READ_BY_SLICE_DOOR) <= 1


# ---------------------------------------------------------------------------
# Every door refuses both, for every kind
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "shape", "case"), PRINTER_CASES)
def test_the_start_gate_refuses(tmp_path, kind, shape, case):
    verdict = evaluate_pre_print_gate(_build(tmp_path, kind, shape, case), SMALL)
    assert verdict["blocked"] is True, verdict
    assert verdict["code"] == "EXCEEDS_BED"


@pytest.mark.parametrize(("kind", "shape", "case"), PRINTER_CASES)
def test_the_upload_scan_refuses(tmp_path, kind, shape, case):
    with pytest.raises(_UnsafeUpload) as refused:
        _preflight_upload_or_raise(_Printer(), _build(tmp_path, kind, shape, case))
    assert refused.value.code == "EXCEEDS_BED"


@pytest.mark.parametrize(("kind", "case"), SLICER_CASES)
def test_the_slice_door_refuses(tmp_path, kind, case):
    path = SLICER_FIXTURES[kind](tmp_path / f"part_{case}{kind}", SIZES[case])
    # The door judges the file the slicer is handed, which for a glTF is one Kiln makes of it.
    made = take_colored_model(path, None, printer_id=SMALL)
    fit = bed_fit.validate_mesh_for_printer(made.path if made else path, SMALL)
    assert fit["ok"] is False and fit["error_code"] == "EXCEEDS_BED", fit


@pytest.mark.parametrize("kind", sorted(NOT_READ_BY_PRINTER_DOORS))
def test_an_unread_kind_is_reported_unread_never_fitting(tmp_path, kind):
    path = tmp_path / f"part{kind}"
    path.write_bytes(b"\x00" * 64)
    verdict = evaluate_pre_print_gate(str(path), SMALL)
    assert (verdict.get("fit") or {}).get("error_code") == "BBOX_UNKNOWN", verdict


def test_the_sweep_fails_without_the_height_reader(tmp_path, monkeypatch):
    """Undo the height reading and the start gate lets a too-tall file through."""
    monkeypatch.setattr(bed_fit._LaidHeight, "read", lambda self, code, *, counts: None)
    monkeypatch.setattr(bed_fit, "_stated_height", lambda path: None)
    verdict = evaluate_pre_print_gate(_build(tmp_path, ".gcode", "moves", "tall"), SMALL)
    assert verdict["blocked"] is False
