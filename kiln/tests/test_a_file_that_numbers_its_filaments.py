"""A 3MF that numbers its filaments and names no colors, on the stage.

Some design apps export a 3MF whose parts say which filament each prints
from and state no color anywhere.  Pinned here, through the real door and
the panel's own fetch:

* with no color kept for its filaments it is shown in one color, and
  ``show_on_stage`` says it names filaments and no colors;
* once colors are stated for its filaments (the note a print ask keeps
  beside the file), every part reaches the panel in the color stated for
  the filament it prints from, and ``show_on_stage`` says so;
* colors kept for other bytes are never painted on this file;
* the browser link's upload carries the kept colors, and a link made
  before they were stated is not reused after.
"""

from __future__ import annotations

import base64
import json
import zipfile
from pathlib import Path

import pytest

from kiln import declared_color, stage_link
from kiln.multicolor_3mf import print_file_part_colors
from tests.test_an_existing_file_on_the_stage import _isolated, _panel_fetches, _show  # noqa: F401

np = pytest.importorskip("numpy")

_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
#: Each part's name, the filament it prints from, and where it stands along x.
_PARTS = [("Socket", 2, 0.0), ("Plug", 1, 40.0), ("First letters", 1, 80.0), ("Second letters", 2, 120.0)]
ORANGE, WHITE = (255, 165, 0), (255, 255, 255)


def _box(lo: float) -> tuple[str, str]:
    corners = [(x, y, z) for z in (0.0, 10.0) for y in (0.0, 20.0) for x in (lo, lo + 20.0)]
    faces = [(0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6), (0, 1, 5), (0, 5, 4),
             (2, 6, 7), (2, 7, 3), (0, 4, 6), (0, 6, 2), (1, 3, 7), (1, 7, 5)]
    vertices = "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in corners)
    triangles = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
    return vertices, triangles


def _numbered_file(path: Path) -> str:
    """Four named parts in one object, each on filament 1 or 2, and no color
    anywhere: no materials, no saved slicer settings, no sliced plate."""
    objects, components, parts = "", "", ""
    for index, (name, filament, x) in enumerate(_PARTS, start=2):
        vertices, triangles = _box(x)
        objects += (
            f'<object id="{index}" name="{name}" type="model"><mesh><vertices>{vertices}</vertices>'
            f"<triangles>{triangles}</triangles></mesh></object>"
        )
        components += f'<component objectid="{index}"/>'
        parts += (
            f'<part id="{index}" subtype="normal_part"><metadata key="name" value="{name}"/>'
            f'<metadata key="extruder" value="{filament}"/></part>'
        )
    whole = len(_PARTS) + 2
    model = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{_CORE}"><resources>{objects}'
        f'<object id="{whole}" name="toy" type="model"><components>{components}</components></object>'
        f'</resources><build><item objectid="{whole}"/></build></model>'
    )
    settings = (
        f'<?xml version="1.0" encoding="UTF-8"?><config><object id="{whole}">'
        f'<metadata key="name" value="toy"/><metadata key="extruder" value="2"/>{parts}</object></config>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", model)
        zf.writestr("Metadata/model_settings.config", settings)
    return str(path)


def _colors_by_part(payload: dict) -> list[set[tuple[int, int, int]]]:
    """The colors the payload gives each part's vertices, parts told apart
    by where they stand along x (the stage keeps x)."""
    positions = np.frombuffer(base64.b64decode(payload["positions"]), dtype=np.float32).reshape(-1, 3)
    rgba = np.frombuffer(base64.b64decode(payload["vertex_colors"]), dtype=np.uint8).reshape(-1, 4)
    x = positions[:, 0] - positions[:, 0].min()
    out = []
    for _name, _filament, lo in _PARTS:
        mine = (x >= lo - 1.0) & (x <= lo + 21.0)
        assert mine.any(), f"no vertices at x {lo}"
        out.append({tuple(int(c) for c in px[:3]) for px in rgba[mine]})
    return out


def test_with_no_color_kept_it_is_one_color_and_the_reply_says_why(tmp_path: Path) -> None:
    toy = _numbered_file(tmp_path / "toy.3mf")
    answer = print_file_part_colors(toy)
    assert answer.colors == {}
    assert answer.said == "it names 2 filaments and no colors, so it is shown in one color"
    sc = _show(toy)
    assert sc["success"] is True
    assert sc["colors"] == "it names 2 filaments and no colors, so it is shown in one color"
    assert "vertex_colors" not in _panel_fetches(sc)


def test_colors_stated_for_its_filaments_reach_the_panel_part_by_part(tmp_path: Path) -> None:
    toy = _numbered_file(tmp_path / "toy.3mf")
    assert declared_color.state_filaments(toy, "orange, white") is True
    sc = _show(toy)
    assert sc["success"] is True
    assert sc["colors"] == "each part is drawn in the color stated for the filament that prints it"
    # Filament 1 is orange and filament 2 white, whatever order the parts come in.
    assert _colors_by_part(_panel_fetches(sc)) == [{WHITE}, {ORANGE}, {ORANGE}, {WHITE}]


def test_the_numbered_form_states_the_same_colors(tmp_path: Path) -> None:
    toy = _numbered_file(tmp_path / "toy.3mf")
    assert declared_color.state_filaments(toy, "2 white, 1 #ffa500") is True
    assert print_file_part_colors(toy).colors == {
        "Socket": WHITE, "Plug": ORANGE, "First letters": ORANGE, "Second letters": WHITE,
    }


def test_colors_kept_for_other_bytes_are_never_painted(tmp_path: Path) -> None:
    toy = _numbered_file(tmp_path / "toy.3mf")
    assert declared_color.state_filaments(toy, "orange, white") is True
    with zipfile.ZipFile(toy, "a") as zf:
        zf.writestr("Metadata/changed.txt", "the file is not the one the colors were stated for")
    assert print_file_part_colors(toy).colors == {}
    assert "vertex_colors" not in _panel_fetches(_show(toy))


def test_a_file_that_states_its_own_colors_is_left_to_them(tmp_path: Path) -> None:
    toy = _numbered_file(tmp_path / "toy.3mf")
    with zipfile.ZipFile(toy, "a") as zf:
        zf.writestr("Metadata/project_settings.config", json.dumps({"filament_colour": ["#112233", "#445566"]}))  # spelling-ok: slicer key
    answer = print_file_part_colors(toy)
    assert answer.colors == {} and answer.said is None


def test_a_file_whose_parts_state_their_own_colors_is_never_called_colorless(tmp_path: Path) -> None:
    toy = _numbered_file(tmp_path / "toy.3mf")
    with zipfile.ZipFile(toy) as zf:
        model = zf.read("3D/3dmodel.model").decode()
        settings = zf.read("Metadata/model_settings.config")
    model = model.replace(
        "<resources>",
        '<resources><basematerials id="90"><base name="one" displaycolor="#FFA500"/>'
        '<base name="two" displaycolor="#FFFFFF"/></basematerials>',
    )
    for index, (name, filament, _x) in enumerate(_PARTS, start=2):
        model = model.replace(
            f'<object id="{index}" name="{name}" type="model">',
            f'<object id="{index}" name="{name}" type="model" pid="90" pindex="{filament - 1}">',
        )
    own = tmp_path / "own.3mf"
    with zipfile.ZipFile(own, "w") as zf:
        zf.writestr("3D/3dmodel.model", model)
        zf.writestr("Metadata/model_settings.config", settings)
    answer = print_file_part_colors(str(own))
    assert answer.colors == {} and answer.said is None
    sc = _show(str(own))
    assert "colors" not in sc
    # Drawn from the file's own colors, as before.
    assert _colors_by_part(_panel_fetches(sc)) == [{WHITE}, {ORANGE}, {ORANGE}, {WHITE}]


def test_the_browser_links_upload_carries_the_kept_colors(tmp_path: Path, monkeypatch) -> None:
    toy = _numbered_file(tmp_path / "toy.3mf")
    assert stage_link._filament_colors_sidecar(Path(toy)) is None
    sent: list[dict] = []

    def _post(_sent, _token, _printer, _slicer, _joints, _assembly, _mechanism, _arrival, _httpx, *, filaments=None):
        sent.append({"filaments": filaments})
        return {"viewer_url": "https://app.kiln3d.com/view#v=tok", "expires_at": 9e9}, ""

    monkeypatch.setattr(stage_link, "_post_upload", _post)
    stage_link._upload(Path(toy), "token", None, "")
    assert sent[-1]["filaments"] is None

    declared_color.state_filaments(toy, "orange, white")
    stage_link._upload(Path(toy), "token", None, "")
    assert json.loads(sent[-1]["filaments"]) == {
        "filaments": [{"number": 1, "hex": "#FFA500"}, {"number": 2, "hex": "#FFFFFF"}],
    }


def test_the_upload_puts_the_kept_colors_on_the_wire(tmp_path: Path, monkeypatch) -> None:
    toy = _numbered_file(tmp_path / "toy.3mf")
    declared_color.state_filaments(toy, "orange, white")
    posted: list[dict] = []

    class _Resp:
        status_code = 200

        def json(self):
            return {"status": "success", "viewer_url": "https://app.kiln3d.com/view#v=tok", "expires_in": 1800}

    class _Httpx:
        @staticmethod
        def post(url, **kw):
            posted.append({name: part[1] for name, part in kw["files"].items() if name != "file"})
            return _Resp()

    stage_link._post_upload(
        (Path(toy), "toy.3mf"), "token", None, None, None, None, None, "", _Httpx,
        filaments=stage_link._filament_colors_sidecar(Path(toy)),
    )
    assert json.loads(posted[0]["filaments"])["filaments"][0] == {"number": 1, "hex": "#FFA500"}


def test_what_the_reply_says_when_the_panel_does_not_load_names_the_browser(tmp_path: Path) -> None:
    from kiln import local_stage

    note = local_stage.PANEL_FETCH_FALLBACK_NOTE
    assert "viewer_url" in note and "web browser" in note
    assert "tool list" not in note
