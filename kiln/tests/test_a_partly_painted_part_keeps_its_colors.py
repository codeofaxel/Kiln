"""A part with some of its faces painted prints in the paint and in its own filament.

Faces with no paint print in the part's own filament, so a body with one
painted patch needs two: the file is read as such, sliced where filaments
change, and never folded into one without a word.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from kiln import slicer as engine
from kiln.multicolor_3mf import detect_3mf_multicolor, one_filament_color, painted_state_string

_CUBE = ((0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
         (2, 3, 7), (2, 7, 6), (1, 2, 6), (1, 6, 5), (3, 0, 4), (3, 4, 7))
_TOP = (2, 3)


def _painted(path: Path, states: dict[int, int], *, attribute: str = "paint_color", part_filament: int | None = None) -> str:
    """A 20 mm cube on the bed; ``states`` is triangle number -> filament painted on it."""
    import zipfile

    from kiln.multicolor_3mf import _CONTENT_TYPES, _RELS

    corners = [(x, y, z) for z in (0, 20) for x, y in ((0, 0), (20, 0), (20, 20), (0, 20))]
    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in corners)
    triangles = "".join(
        f'<triangle v1="{a}" v2="{b}" v3="{c}"'
        + (f' {attribute}="{painted_state_string(states[i])}"' if i in states else "") + "/>"
        for i, (a, b, c) in enumerate(_CUBE)
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", _CONTENT_TYPES)
        zf.writestr("_rels/.rels", _RELS)
        zf.writestr(
            "3D/3dmodel.model",
            '<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter"'
            ' xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
            ' xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06"><resources>'
            f'<object id="1" type="model"><mesh><vertices>{vertices}</vertices><triangles>{triangles}</triangles></mesh></object>'
            '</resources><build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 100 0"/></build></model>',
        )
        if part_filament is not None:
            zf.writestr(
                "Metadata/model_settings.config",
                '<?xml version="1.0" encoding="UTF-8"?><config><object id="1">'
                f'<metadata key="extruder" value="{part_filament}"/></object></config>',
            )
    return str(path)


@pytest.mark.parametrize("attribute", ["paint_color", "slic3rpe:mmu_segmentation"])
def test_a_painted_patch_and_the_body_are_two_filaments(attribute, tmp_path):
    evidence = detect_3mf_multicolor(_painted(tmp_path / "logo.3mf", dict.fromkeys(_TOP, 2), attribute=attribute))

    assert evidence is not None, "a patch of filament 2 on an unpainted body read as one filament"
    assert evidence["filament_numbers"] == [1, 2]
    assert evidence["filament_slots_needed"] == 2


def test_the_body_is_the_filament_its_part_is_on(tmp_path):
    evidence = detect_3mf_multicolor(_painted(tmp_path / "logo.3mf", dict.fromkeys(_TOP, 2), part_filament=3))

    assert evidence is not None
    assert evidence["filament_numbers"] == [2, 3]


@pytest.mark.parametrize(
    ("states", "part_filament"),
    [
        (dict.fromkeys(range(12), 2), None),  # painted all over in one filament
        (dict.fromkeys(_TOP, 1), None),       # painted in the filament the body is anyway
        (dict.fromkeys(_TOP, 2), 2),          # the same, with the part put on filament 2
        ({}, None),                           # nothing painted
    ],
)
def test_one_filament_is_still_one(states, part_filament, tmp_path):
    path = _painted(tmp_path / "plain.3mf", states, part_filament=part_filament)

    assert detect_3mf_multicolor(path) is None
    one_filament_color(path)  # still read, never raised


@pytest.mark.skipif(engine._find_bambu_dialect_slicer() is None, reason="needs OrcaSlicer or Bambu Studio installed: this reads what it wrote")
def test_the_sliced_file_changes_filament(tmp_path):
    from kiln.slicer_profiles import resolve_slicer_profile

    result = engine.slice_file(
        _painted(tmp_path / "logo.3mf", dict.fromkeys(_TOP, 2)),
        profile=resolve_slicer_profile("bambu_a1"), output_dir=str(tmp_path / "out"),
    )

    assert result.multicolor_flattened is None
    assert set(re.findall(r"^T(\d+)", Path(result.output_path).read_text(errors="replace"), re.MULTILINE)) == {"0", "1"}
