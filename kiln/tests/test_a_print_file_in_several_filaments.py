"""A print file in several filaments is shown in the filament each part prints from.

A slicer that writes a print file (Bambu Studio, OrcaSlicer: a
``.gcode.3mf``) carries the model inside it with no color of its own: each
part's filament slot is in the file's object settings and each slot's color
in its saved settings.  The stage drew such a file in one gray, so a donut
printing in orange, white, black and red was approved as a gray donut.

Pinned here, through the real door and the panel's own fetch:

* each part of a print file in several filaments arrives in its filament's
  color, at that part's own vertices, and ``show_on_stage`` says so;
* a print file in one filament arrives with no colors, as before;
* a print file that does not state a color for every part it prints
  arrives with no colors, and ``show_on_stage`` says why it is one color.
"""

from __future__ import annotations

import base64
import json
import zipfile
from pathlib import Path

import pytest

from kiln.multicolor_3mf import print_file_part_colors
from tests.test_an_existing_file_on_the_stage import _isolated, _panel_fetches, _show  # noqa: F401

np = pytest.importorskip("numpy")

#: The donut's four filaments, by slot.
DONUT = ["#F99963", "#FFFFFF", "#161616", "#DE4343"]
_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
_PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
#: Where each part stands along x, mm: far enough apart to tell by position.
_PART_X = [0.0, 40.0, 80.0, 120.0]


def _box(lo: float) -> tuple[str, str]:
    """A 20 x 20 x 10 mm box's vertices and triangles, from *lo* along x."""
    corners = [(x, y, z) for z in (0.0, 10.0) for y in (0.0, 20.0) for x in (lo, lo + 20.0)]
    faces = [(0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6), (0, 1, 5), (0, 5, 4),
             (2, 6, 7), (2, 7, 3), (0, 4, 6), (0, 6, 2), (1, 3, 7), (1, 7, 5)]
    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in corners)
    triangles = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
    return vertices, triangles


def _print_file(path: Path, slots: list[int], colors: list[str], *, plate: bool = True) -> str:
    """A print file the way Bambu Studio writes one: an assembly placing one
    part per entry of *slots* from a model part of its own, each part's slot
    in the object settings, the slot colors in the saved settings, and the
    plate's G-code beside them (left out with *plate* False: a project)."""
    objects = "".join(
        f'<object id="{i + 1}" type="model"><mesh><vertices>{v}</vertices><triangles>{t}</triangles></mesh></object>'
        for i, (v, t) in enumerate(_box(x) for x in _PART_X[: len(slots)])
    )
    components = "".join(
        f'<component p:path="/3D/Objects/object_1.model" objectid="{i + 1}"/>' for i in range(len(slots))
    )
    root = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{_CORE}" xmlns:p="{_PROD}" '
        f'requiredextensions="p"><resources><object id="{len(slots) + 1}" type="model">'
        f"<components>{components}</components></object></resources>"
        f'<build><item objectid="{len(slots) + 1}" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></build></model>'
    )
    parts = "".join(
        f'<part id="{i + 1}" subtype="normal_part"><metadata key="name" value="part{i + 1}"/>'
        f'<metadata key="extruder" value="{slot}"/></part>'
        for i, slot in enumerate(slots)
    )
    settings = (
        f'<?xml version="1.0" encoding="UTF-8"?><config><object id="{len(slots) + 1}">'
        f'<metadata key="name" value="donut"/><metadata key="extruder" value="1"/>{parts}</object></config>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", root)
        zf.writestr(
            "3D/Objects/object_1.model",
            f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{_CORE}">'
            f"<resources>{objects}</resources><build/></model>",
        )
        zf.writestr("Metadata/model_settings.config", settings)
        zf.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": colors}))  # spelling-ok: slicer key
        if plate:
            zf.writestr("Metadata/plate_1.gcode", "; HEADER_BLOCK_START\nG28\nG1 X10 Y10 E1\n")
    return str(path)


def _colors_by_part(payload: dict) -> list[set[tuple[int, int, int]]]:
    """The colors the payload gives each part's vertices, parts told apart
    by where they stand along x (the stage keeps x)."""
    positions = np.frombuffer(base64.b64decode(payload["positions"]), dtype=np.float32).reshape(-1, 3)
    rgba = np.frombuffer(base64.b64decode(payload["vertex_colors"]), dtype=np.uint8).reshape(-1, 4)
    x = positions[:, 0] - positions[:, 0].min()
    out = []
    for lo in _PART_X:
        mine = (x >= lo - 1.0) & (x <= lo + 21.0)
        assert mine.any(), f"no vertices at x {lo}"
        out.append({tuple(int(c) for c in px[:3]) for px in rgba[mine]})
    return out


def _rgb(hex_color: str) -> tuple[int, int, int]:
    return tuple(int(hex_color[i: i + 2], 16) for i in (1, 3, 5))  # type: ignore[return-value]


def test_each_part_reaches_the_panel_in_the_filament_it_prints_from(tmp_path: Path) -> None:
    archive = _print_file(tmp_path / "donut.gcode.3mf", [1, 2, 3, 4], DONUT)
    sc = _show(archive)
    assert sc["success"] is True
    assert sc["colors"] == "each part is drawn in the color of the filament that prints it"
    by_part = _colors_by_part(_panel_fetches(sc))
    assert by_part == [{_rgb(c)} for c in DONUT]


def test_a_part_follows_its_own_slot_not_its_place(tmp_path: Path) -> None:
    archive = _print_file(tmp_path / "swapped.gcode.3mf", [4, 3, 2, 1], DONUT)
    assert print_file_part_colors(archive).colors == {
        "1": _rgb(DONUT[3]), "2": _rgb(DONUT[2]), "3": _rgb(DONUT[1]), "4": _rgb(DONUT[0]),
    }


def test_a_print_file_in_one_filament_is_shown_as_before(tmp_path: Path) -> None:
    archive = _print_file(tmp_path / "plain.gcode.3mf", [1, 1, 1, 1], DONUT)
    assert print_file_part_colors(archive).colors == {}
    sc = _show(archive)
    assert "colors" not in sc
    assert "vertex_colors" not in _panel_fetches(sc)


def test_a_color_the_file_does_not_state_is_never_painted(tmp_path: Path) -> None:
    archive = _print_file(tmp_path / "unsaid.gcode.3mf", [1, 2, 3, 4], DONUT[:3])
    answer = print_file_part_colors(archive)
    assert answer.colors == {}
    assert answer.said and "4 filaments" in answer.said
    sc = _show(archive)
    assert sc["colors"] == answer.said
    assert "vertex_colors" not in _panel_fetches(sc)


def test_a_project_is_not_read_as_a_print_file(tmp_path: Path) -> None:
    archive = _print_file(tmp_path / "project.3mf", [1, 2, 3, 4], DONUT, plate=False)
    assert print_file_part_colors(archive).colors == {}
