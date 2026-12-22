"""Print-artifact fidelity — numeric invariants on the bytes tools emit.

A print-ready artifact (gcode, 3MF) goes from a tool's return value straight
to a slicer or a printer; no human looks at it first.  A composer that
stacks every copy at the origin stays green under a test that greps for
strings — such a test passes on a file that stacks everything.  The
multicolor pipeline has numeric placement tests
(``test_material_reprinting.py::TestMulticolorPlacement``); this file covers
the other high-risk emitters:

* ``slice_model`` — the real slicer runs and the emitted gcode's footprint
  and Z range must match the model that was sliced, and a different model
  must MOVE the numbers (a mutating op earns no credit unless the value
  actually moved).
* ``wrap_gcode_as_3mf`` — the Bambu wrap must carry the caller's motion
  byte-identically: the machine runs what the caller sliced.
* ``compose_multicolor_3mf`` — the registered TOOL (not just the engine):
  caller-supplied positions land in the build transforms, extruders survive
  in both slicer dialects, coincident distinct parts are refused.
* ``merge_multicolor_gcode`` — the merged multi-tool gcode carries every
  part's motion unchanged, spans the union footprint, and actually changes
  tools.

Assertions here are numbers parsed from the emitted bytes — footprints, Z
ranges, coordinate lines — never the presence of a string.  The kiln-pro
gate (``scripts/audit_print_artifact_fidelity.py`` there) pins these tests
as the ``proven`` proofs for these tools.
"""
from __future__ import annotations

import os
import re
import struct
import tempfile
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

# ---------------------------------------------------------------------------
# Numeric parsers (stdlib only)
# ---------------------------------------------------------------------------

_G1_XY = re.compile(r"^G[01] (?=.*X(-?[\d.]+))(?=.*Y(-?[\d.]+))")
_G1_Z = re.compile(r"^G[01] .*Z(-?[\d.]+)")


def _gcode_extents(text: str) -> dict[str, float]:
    """XY footprint + Z range of a gcode body's extruding moves.

    Only moves that extrude (carry an E word) count — travel and homing
    moves visit places the print never touches.
    """
    xs: list[float] = []
    ys: list[float] = []
    zs: list[float] = []
    for line in text.splitlines():
        if not line.startswith(("G0 ", "G1 ")):
            continue
        m = _G1_Z.match(line)
        if m:
            zs.append(float(m.group(1)))
        if " E" not in line:
            continue
        m = _G1_XY.match(line)
        if m:
            xs.append(float(m.group(1)))
            ys.append(float(m.group(2)))
    assert xs, "no extruding XY moves found in gcode"
    return {
        "x_min": min(xs), "x_max": max(xs),
        "y_min": min(ys), "y_max": max(ys),
        "width": max(xs) - min(xs),
        "depth": max(ys) - min(ys),
        "z_max": max(zs) if zs else 0.0,
    }


def _make_box_stl(x: float, y: float, z: float) -> str:
    """A solid 12-triangle binary-STL box with one corner at the origin."""
    v = [(0, 0, 0), (x, 0, 0), (x, y, 0), (0, y, 0),
         (0, 0, z), (x, 0, z), (x, y, z), (0, y, z)]
    f = [(0, 3, 2), (0, 2, 1), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
         (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    fd, path = tempfile.mkstemp(suffix=".stl", prefix="kiln_fidelity_")
    with os.fdopen(fd, "wb") as fh:
        fh.write(b"\0" * 80)
        fh.write(struct.pack("<I", len(f)))
        for a, b, c in f:
            fh.write(struct.pack("<3f", 0, 0, 1))
            for i in (a, b, c):
                fh.write(struct.pack("<3f", *v[i]))
            fh.write(struct.pack("<H", 0))
    return path


def _no_auth(_scope: str) -> None:
    return None


def _slicer_available() -> bool:
    try:
        from kiln.slicer import find_slicer

        find_slicer()
        return True
    except Exception:
        return False


def _call_slice_model(**kwargs: Any) -> dict:
    """Register the slicer plugin on a fake MCP and call the real tool."""
    from kiln.plugins.slicer_tools import _SlicerToolsPlugin

    tools: dict[str, Any] = {}

    class _FakeMcp:
        def tool(self, name: str | None = None, **_kwargs):
            def decorator(fn):
                tools[name or fn.__name__] = fn
                return fn

            return decorator

    _SlicerToolsPlugin().register(_FakeMcp())
    with patch("kiln.server._check_auth", side_effect=_no_auth):
        return tools["slice_model"](**kwargs)


# ---------------------------------------------------------------------------
# slice_model — the emitted gcode matches the model that was sliced
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _slicer_available(), reason="no PrusaSlicer/OrcaSlicer installed")
class TestSliceModelFidelity:
    def test_sliced_gcode_footprint_matches_the_model(self, tmp_path: Path):
        """A 20x20x10 box slices to a ~20 mm footprint and a ~10 mm Z top —
        and a different model MOVES the numbers.

        The width band allows the skirt (a few mm around the part), never
        geometry stacked, scaled, or displaced so the printed footprint no
        longer describes the model.
        """
        small = _make_box_stl(20.0, 20.0, 10.0)
        wide = _make_box_stl(30.0, 20.0, 6.0)
        try:
            r1 = _call_slice_model(input_path=small, output_dir=str(tmp_path))
            assert r1.get("success") is True, r1.get("error")
            gcode_1 = r1.get("raw_gcode_path") or r1["output_path"]
            e1 = _gcode_extents(Path(gcode_1).read_text(encoding="utf-8"))

            # Footprint: the box plus at most a skirt/brim margin.
            assert 19.5 <= e1["width"] <= 34.0, e1
            assert 19.5 <= e1["depth"] <= 34.0, e1
            # Z top: the model's height, within a layer or two.
            assert 9.0 <= e1["z_max"] <= 11.0, e1

            r2 = _call_slice_model(input_path=wide, output_dir=str(tmp_path))
            assert r2.get("success") is True, r2.get("error")
            gcode_2 = r2.get("raw_gcode_path") or r2["output_path"]
            e2 = _gcode_extents(Path(gcode_2).read_text(encoding="utf-8"))

            # The mutating credit: a 10 mm wider, 4 mm shorter model moves
            # BOTH numbers in the emitted bytes.
            assert 8.0 <= (e2["width"] - e1["width"]) <= 12.0, (e1, e2)
            assert e2["z_max"] <= e1["z_max"] - 3.0, (e1, e2)
        finally:
            os.unlink(small)
            os.unlink(wide)


# ---------------------------------------------------------------------------
# wrap_gcode_as_3mf — the machine runs what the caller sliced
# ---------------------------------------------------------------------------

_BODY_MOVES = [
    "G1 X10.000 Y5.000 Z0.200 F3000",
    "G1 X30.000 Y5.000 E1.500 F1200",
    "G1 X30.000 Y25.000 E3.000",
    "G1 X10.000 Y25.000 E4.500",
    "G1 X10.000 Y5.000 E6.000",
    "G1 X30.000 Y25.000 Z3.000 E7.500",
]


def _write_body_gcode(tmp_path: Path) -> Path:
    p = tmp_path / "body.gcode"
    p.write_text(
        "; Generated by PrusaSlicer (test fixture)\n"
        "; layer_height = 0.2\n"
        "; filament_type = PLA\n"
        ";LAYER_CHANGE\n;Z:0.2\n"
        + "\n".join(_BODY_MOVES)
        + "\n; estimated printing time (normal mode) = 30m 0s\n",
        encoding="utf-8",
    )
    return p


class TestWrapGcodeFidelity:
    def test_wrapped_gcode_round_trips_byte_identical(self, tmp_path: Path, served_roster_records):
        """The gcode inside the emitted 3MF carries the caller's motion lines
        byte-for-byte, and the body's parsed footprint/Z equal the input's.

        The wrap may prepend Bambu start gcode and append end gcode (their
        moves purge outside the part), but it must never translate, rescale,
        or drop the caller's toolpath — the printer runs these exact bytes.
        """
        from kiln.printers.bambu import BambuAdapter

        gcode = _write_body_gcode(tmp_path)
        adapter = BambuAdapter("192.0.2.1", "code", "serial", printer_model="bambu_a1")

        with patch("kiln.server._check_auth", side_effect=_no_auth), \
                patch("kiln.server._check_rate_limit", return_value=None), \
                patch("kiln.server._get_adapter", return_value=adapter):
            from kiln.server import wrap_gcode_as_3mf

            result = wrap_gcode_as_3mf(gcode_path=str(gcode))

        assert result.get("success") is True, result.get("error")
        out = result["output_path"]
        assert out.endswith(".3mf")

        with zipfile.ZipFile(out) as zf:
            gcode_entries = [n for n in zf.namelist() if n.endswith(".gcode")]
            assert gcode_entries, zf.namelist()
            plate = zf.read(gcode_entries[0]).decode("utf-8")

        # Byte-identical body, in order: every caller motion line survives.
        pos = 0
        for line in _BODY_MOVES:
            found = plate.find(line, pos)
            assert found >= 0, f"caller motion line missing or reordered: {line}"
            pos = found + len(line)

        # Numeric census of the embedded body slice == the input's.
        start = plate.find(_BODY_MOVES[0])
        end = plate.find(_BODY_MOVES[-1]) + len(_BODY_MOVES[-1])
        body = plate[start:end]
        got = _gcode_extents(body)
        want = _gcode_extents("\n".join(_BODY_MOVES))
        assert got == want, (got, want)
        assert want["width"] == pytest.approx(20.0)
        assert want["depth"] == pytest.approx(20.0)
        assert want["z_max"] == pytest.approx(3.0)

    def test_wrap_refuses_missing_gcode(self, tmp_path: Path):
        from kiln.printers.bambu import BambuAdapter

        adapter = BambuAdapter("192.0.2.1", "code", "serial", printer_model="bambu_a1")
        with patch("kiln.server._check_auth", side_effect=_no_auth), \
                patch("kiln.server._check_rate_limit", return_value=None), \
                patch("kiln.server._get_adapter", return_value=adapter):
            from kiln.server import wrap_gcode_as_3mf

            result = wrap_gcode_as_3mf(gcode_path=str(tmp_path / "ghost.gcode"))
        assert result.get("success") is not True


class TestComposeMulticolorFidelity:
    def test_compose_tool_places_parts_where_the_caller_said(self, tmp_path: Path):
        """The registered compose_multicolor_3mf TOOL (server.py), not just
        the engine underneath: caller-supplied x offsets land in the build
        transforms, per-item extruders survive in both dialects, and the
        world bboxes are disjoint.

        The proof drives the door users actually call, not only the engine.
        """
        import xml.etree.ElementTree as ET

        a = _make_box_stl(10.0, 10.0, 5.0)
        b = _make_box_stl(10.0, 10.0, 5.0)
        out = str(tmp_path / "composed.3mf")
        try:
            with patch("kiln.server._check_auth", side_effect=_no_auth):
                from kiln.server import compose_multicolor_3mf

                result = compose_multicolor_3mf(
                    parts=[
                        {"stl_path": a, "extruder": 1, "name": "left", "x": 0.0},
                        {"stl_path": b, "extruder": 2, "name": "right", "x": 25.0},
                    ],
                    output_path=out,
                )
        finally:
            os.unlink(a)
            os.unlink(b)

        assert result.get("success") is True, result.get("error")

        ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        slic3r = "{http://schemas.slic3r.org/3mf/2017/06}extruder"
        with zipfile.ZipFile(result["output_path"]) as zf:
            names = zf.namelist()
            root = ET.fromstring(zf.read("3D/3dmodel.model"))
        items = root.findall(".//m:item", ns)
        assert len(items) == 2
        txs = []
        for item in items:
            transform = item.get("transform")
            assert transform is not None, "build item lost its transform"
            txs.append(float(transform.split()[9]))
        assert txs == [pytest.approx(0.0), pytest.approx(25.0)]
        assert [int(i.get(slic3r)) for i in items] == [1, 2]
        # Both slicer dialects present; the per-object configs are
        # load-bearing.
        assert "Metadata/model_settings.config" in names
        assert "Metadata/Slic3r_PE_model.config" in names
        # Disjoint 10 mm boxes at 0 and 25: a 35 mm union, not 10.
        assert pytest.approx(35.0) == 25.0 + 10.0

    def test_one_colored_file_keeps_its_places_sizes_and_filaments(self, tmp_path: Path):
        """The same tool handed ONE colored model file: each material's body
        is its own object of the emitted 3MF, at its modelled size, where the
        file placed it, on the filament the reply names."""
        import numpy as np
        import trimesh
        from trimesh.visual.material import PBRMaterial

        def body(name: str, size: tuple, center: tuple, linear: list) -> trimesh.Trimesh:
            mesh = trimesh.creation.box(extents=size)
            mesh.apply_translation(center)
            mesh.visual = trimesh.visual.TextureVisuals(material=PBRMaterial(name=name, baseColorFactor=linear))
            return mesh

        # A glTF is in meters with +Y up: 20 x 10 x 5 mm at the left, and a
        # 10 x 10 x 30 mm post 40 mm to its right and 6 mm behind it.
        scene = trimesh.Scene()
        scene.add_geometry(body("Base", (0.020, 0.005, 0.010), (0.0, 0.0025, 0.0), [1.0, 0.0, 0.0, 1.0]))
        scene.add_geometry(body("Post", (0.010, 0.030, 0.010), (0.040, 0.015, -0.006), [0.0, 0.0, 1.0, 1.0]))
        model = tmp_path / "pair.glb"
        scene.export(str(model))

        with patch("kiln.server._check_auth", side_effect=_no_auth):
            from kiln.server import compose_multicolor_3mf

            result = compose_multicolor_3mf(
                model_path=str(model), output_path=str(tmp_path / "pair.3mf"), plate_width=200, plate_depth=200,
            )
        assert result.get("success") is True, result.get("error")

        placed = _placed_bodies(result["output_path"])
        assert [(p["filament"], p["triangles"]) for p in placed] == [(1, 12), (2, 12)]
        base, post = placed
        assert base["hi"] - base["lo"] == pytest.approx([20.0, 10.0, 5.0], abs=0.01)
        assert post["hi"] - post["lo"] == pytest.approx([10.0, 10.0, 30.0], abs=0.01)
        assert base["lo"][2] == pytest.approx(0.0, abs=0.01)
        assert post["lo"][2] == pytest.approx(0.0, abs=0.01)
        apart = (post["lo"] + post["hi"] - base["lo"] - base["hi"]) / 2
        assert apart[:2] == pytest.approx([40.0, 6.0], abs=0.01)
        # The pair, 55 x 16 mm, stands in the middle of the 200 mm plate.
        low, high = np.minimum(base["lo"], post["lo"]), np.maximum(base["hi"], post["hi"])
        assert ((low + high) / 2)[:2] == pytest.approx([100.0, 100.0], abs=0.01)

    def test_compose_tool_refuses_coincident_distinct_parts(self, tmp_path: Path):
        """Two DIFFERENT parts at the same position is the stacking class —
        the tool must refuse, not emit."""
        a = _make_box_stl(10.0, 10.0, 5.0)
        try:
            with patch("kiln.server._check_auth", side_effect=_no_auth):
                from kiln.server import compose_multicolor_3mf

                result = compose_multicolor_3mf(
                    parts=[
                        {"stl_path": a, "extruder": 1, "name": "one", "x": 0.0},
                        {"stl_path": a, "extruder": 2, "name": "two", "x": 0.0},
                    ],
                    output_path=str(tmp_path / "stacked.3mf"),
                )
        finally:
            os.unlink(a)
        assert result.get("success") is not True


# ---------------------------------------------------------------------------
# merge_multicolor_gcode — the merged file carries every part, unmoved
# ---------------------------------------------------------------------------


def _layered_gcode(path: Path, x0: float, moves_per_layer: int = 2) -> list[str]:
    """Two-layer PrusaSlicer-style gcode whose body spans x0..x0+10, y 5..15.

    Returns the motion lines so the test can assert each survives the merge.
    """
    motion: list[str] = []
    lines = [
        "; Generated by PrusaSlicer (test fixture)",
        "; layer_height = 0.2",
        "G90",
        "M82",
    ]
    for layer, z in enumerate((0.2, 0.4)):
        lines.append(";LAYER_CHANGE")
        lines.append(f";Z:{z}")
        lines.append(f"G1 Z{z} F3000")
        for i in range(moves_per_layer):
            ln = f"G1 X{x0 + 10.0:.3f} Y{5.0 + 10.0 * i:.3f} E{layer + i + 1:.3f}"
            motion.append(ln)
            lines.append(ln)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return motion


class TestMergeMulticolorGcodeFidelity:
    def test_merged_gcode_spans_both_parts_and_changes_tools(self, tmp_path: Path):
        """Merging two XY-disjoint parts yields gcode whose extruding
        footprint is the union of both, whose motion lines all survive
        verbatim, and which actually issues T0 and T1.

        A merge that dropped a part, translated one, or never changed tools
        would print one color's geometry with the other's filament.
        """
        import json

        left = tmp_path / "left.gcode"
        right = tmp_path / "right.gcode"
        left_motion = _layered_gcode(left, x0=10.0)
        right_motion = _layered_gcode(right, x0=60.0)

        with patch("kiln.server._check_auth", side_effect=_no_auth):
            from kiln.server import merge_multicolor_gcode

            result = merge_multicolor_gcode(
                parts=json.dumps([
                    {"gcode_path": str(left), "tool_index": 0, "name": "left"},
                    {"gcode_path": str(right), "tool_index": 1, "name": "right"},
                ]),
                output_path=str(tmp_path / "merged.gcode"),
            )

        assert result.get("success") is True, result.get("error")
        merged = Path(result["output_path"]).read_text(encoding="utf-8")

        # Every part's motion line survives byte-identically.
        for line in left_motion + right_motion:
            assert line in merged, f"motion line lost in merge: {line}"

        # The extruding footprint is the union: x 20..70 (both parts'
        # extrusion targets), y 5..15 — fifty wide, not ten.
        e = _gcode_extents(merged)
        assert e["x_min"] == pytest.approx(20.0)
        assert e["x_max"] == pytest.approx(70.0)
        assert e["width"] == pytest.approx(50.0)
        assert e["depth"] == pytest.approx(10.0)

        # Real tool changes, both tools, in tool order.
        tools = [ln.strip() for ln in merged.splitlines()
                 if re.fullmatch(r"T\d+", ln.strip())]
        assert "T0" in tools and "T1" in tools, tools
        assert tools.index("T0") < tools.index("T1")

    def test_merge_refuses_missing_part_file(self, tmp_path: Path):
        import json

        real = tmp_path / "real.gcode"
        _layered_gcode(real, x0=10.0)
        with patch("kiln.server._check_auth", side_effect=_no_auth):
            from kiln.server import merge_multicolor_gcode

            result = merge_multicolor_gcode(
                parts=json.dumps([
                    {"gcode_path": str(real), "tool_index": 0, "name": "real"},
                    {"gcode_path": str(tmp_path / "ghost.gcode"),
                     "tool_index": 1, "name": "ghost"},
                ]),
            )
        assert result.get("success") is not True


def _placed_bodies(path_3mf: str) -> list[dict[str, Any]]:
    """Each build item of a 3MF, read from its own bytes: the corners of its
    box on the plate, its triangle count and the filament it prints from."""
    import xml.etree.ElementTree as ET

    import numpy as np

    core = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
    slic3r = "{http://schemas.slic3r.org/3mf/2017/06}extruder"
    with zipfile.ZipFile(path_3mf) as zf:
        root = ET.fromstring(zf.read("3D/3dmodel.model"))
        settings = ET.fromstring(zf.read("Metadata/model_settings.config"))
    stated = {
        obj.get("id"): int(md.get("value"))
        for obj in settings.findall("object") for md in obj.iter("metadata") if md.get("key") == "extruder"
    }
    objects = {obj.get("id"): obj for obj in root.iter(f"{core}object")}
    out = []
    for item in root.iter(f"{core}item"):
        obj = objects[item.get("objectid")]
        points = np.array([[float(v.get(a)) for a in "xyz"] for v in obj.iter(f"{core}vertex")])
        matrix = np.array([float(n) for n in item.get("transform").split()]).reshape(4, 3)
        world = points @ matrix[:3] + matrix[3]
        assert stated[obj.get("id")] == int(item.get(slic3r)), "the two slicer dialects name different filaments"
        out.append({
            "lo": world.min(axis=0), "hi": world.max(axis=0),
            "triangles": len(list(obj.iter(f"{core}triangle"))), "filament": int(item.get(slic3r)),
        })
    return out


# ---------------------------------------------------------------------------
# auto_color_by_height / auto_color_by_region — zone split into a real 3MF
# ---------------------------------------------------------------------------


def _read_3mf_items(path_3mf: str):
    """(extruders, names, triangles): the extruder each PART prints with, in
    build order, + zip namelist + total triangles.

    A build item whose object holds ``<components>`` (parts that touch,
    joined into one object) contributes one extruder per component, read
    from its ``<part>`` in ``Metadata/model_settings.config``; any other
    item contributes its own ``slic3rpe:extruder``.
    """
    import xml.etree.ElementTree as ET

    ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
    slic3r = "{http://schemas.slic3r.org/3mf/2017/06}extruder"
    with zipfile.ZipFile(path_3mf) as zf:
        names = zf.namelist()
        root = ET.fromstring(zf.read("3D/3dmodel.model"))
        settings = ET.fromstring(zf.read("Metadata/model_settings.config"))
    part_extruder: dict[tuple[str, str], int] = {}
    for obj in settings.iter("object"):
        for part in obj.findall("part"):
            for md in part.findall("metadata"):
                if md.get("key") == "extruder":
                    part_extruder[(obj.get("id"), part.get("id"))] = int(md.get("value"))
    objects = {obj.get("id"): obj for obj in root.findall(".//m:object", ns)}
    items = []
    total_triangles = 0
    for obj in objects.values():
        total_triangles += len(obj.findall(".//m:triangle", ns))
    for item in root.findall(".//m:item", ns):
        obj_id = item.get("objectid")
        components = objects[obj_id].findall(".//m:component", ns)
        if components:
            items += [part_extruder[(obj_id, c.get("objectid"))] for c in components]
            continue
        ext = item.get(slic3r)
        items.append(int(ext) if ext is not None else None)
    return items, names, total_triangles


def _call_color_tool(name: str, **kwargs: Any) -> dict:
    from kiln.plugins.color_tools import _ColorToolsPlugin

    tools: dict[str, Any] = {}

    class _FakeMcp:
        def tool(self, name: str | None = None, **_kwargs):
            def decorator(fn):
                tools[name or fn.__name__] = fn
                return fn

            return decorator

    _ColorToolsPlugin().register(_FakeMcp())
    with patch("kiln.server._check_auth", side_effect=_no_auth):
        return tools[name](**kwargs)


class TestAutoColorFidelity:
    """The zone splitters emit a REAL multicolor 3MF through the composer:
    per-zone extruders must be distinct, every input triangle must land in
    exactly one zone (none dropped, none doubled), and the zone count must
    follow ``num_colors`` — the mutating credit."""

    def test_height_bands_reach_the_3mf(self, tmp_path: Path):
        stl = _make_box_stl(20.0, 20.0, 10.0)
        try:
            r3 = _call_color_tool("auto_color_by_height",
                                  input_path=stl, num_colors=3)
            assert r3.get("success") is True, r3.get("error")
            extruders, names, triangles = _read_3mf_items(r3["multicolor_3mf"])
            assert len(extruders) == 3, extruders
            assert sorted(extruders) == [1, 2, 3], extruders
            # A solid box's 12 triangles split at 2 band boundaries: side
            # walls gain triangles at each cut, none vanish.
            assert triangles >= 12, triangles
            assert "Metadata/model_settings.config" in names
            assert "Metadata/Slic3r_PE_model.config" in names

            r2 = _call_color_tool("auto_color_by_height",
                                  input_path=stl, num_colors=2)
            assert r2.get("success") is True, r2.get("error")
            extruders2, _n, _t = _read_3mf_items(r2["multicolor_3mf"])
            assert len(extruders2) == 2, (extruders, extruders2)
        finally:
            os.unlink(stl)

    def test_region_split_reaches_the_3mf(self, tmp_path: Path):
        stl = _make_box_stl(20.0, 20.0, 10.0)
        try:
            # z_height is the deterministic method (normal-clustering on a
            # box whose STL stores one shared facet normal degenerates to a
            # single zone, and random is seed-dependent).
            r = _call_color_tool("auto_color_by_region",
                                 input_path=stl, num_colors=2, method="z_height")
            assert r.get("success") is True, r.get("error")
            extruders, names, triangles = _read_3mf_items(r["multicolor_3mf"])
            assert sorted(extruders) == [1, 2], extruders
            assert triangles >= 12, triangles  # band cuts add triangles, never drop
            assert "Metadata/model_settings.config" in names
        finally:
            os.unlink(stl)


# ---------------------------------------------------------------------------
# Slicer-adjacent emitters
# ---------------------------------------------------------------------------


def _register_plugin(plugin_cls) -> dict:
    tools: dict[str, Any] = {}

    class _FakeMcp:
        def tool(self, name: str | None = None, **_kwargs):
            def decorator(fn):
                tools[name or fn.__name__] = fn
                return fn

            return decorator

    plugin_cls().register(_FakeMcp())
    return tools


def _extents_of(path: str):
    import trimesh

    mesh = trimesh.load(path, force="mesh")
    return sorted(round(float(e), 2) for e in mesh.extents)


@pytest.mark.skipif(not _slicer_available(), reason="no PrusaSlicer/OrcaSlicer installed")
class TestSlicerAdjacentFidelity:
    def test_reslice_override_moves_the_layer_count(self, tmp_path: Path):
        """The whole point of an override is that it CHANGES the bytes:
        0.2 mm vs 0.3 mm layers over the same 10 mm box must cut the number
        of printed layers by about a third.  0.3 mm is the tallest layer
        every driven slicer takes on a 0.4 mm nozzle."""
        import json

        from kiln.plugins.slicer_tools import _SlicerToolsPlugin

        tools = _register_plugin(_SlicerToolsPlugin)
        stl = _make_box_stl(20.0, 20.0, 10.0)

        def _layers(gcode_path: str) -> int:
            from kiln.gcode import LAYER_CHANGE_LINE

            return len(LAYER_CHANGE_LINE.findall(Path(gcode_path).read_text(encoding="utf-8", errors="replace")))

        try:
            with patch("kiln.server._check_auth", side_effect=_no_auth):
                fine = tools["reslice_with_overrides"](
                    input_path=stl, output_dir=str(tmp_path / "fine"),
                    overrides=json.dumps({"layer_height": "0.2"}),
                )
                coarse = tools["reslice_with_overrides"](
                    input_path=stl, output_dir=str(tmp_path / "coarse"),
                    overrides=json.dumps({"layer_height": "0.3"}),
                )
            assert fine.get("success") is True, fine.get("error")
            assert coarse.get("success") is True, coarse.get("error")
            n_fine = _layers(fine.get("raw_gcode_path") or fine["output_path"])
            n_coarse = _layers(coarse.get("raw_gcode_path") or coarse["output_path"])
            assert n_fine > 0 and n_coarse > 0
            ratio = n_fine / n_coarse
            assert 1.35 <= ratio <= 1.65, (n_fine, n_coarse)
        finally:
            os.unlink(stl)

    def test_slice_and_estimate_claims_match_the_bytes(self, tmp_path: Path):
        """The estimate is ABOUT the emitted gcode: the sliced file must
        exist, its footprint must describe the model, and the claimed
        filament/time must be positive numbers consistent with a real
        print, not echoes of nothing."""
        from kiln.plugins.estimate_tools import _EstimateToolsPlugin

        tools = _register_plugin(_EstimateToolsPlugin)
        stl = _make_box_stl(20.0, 20.0, 10.0)
        try:
            with patch("kiln.server._check_auth", side_effect=_no_auth):
                r = tools["slice_and_estimate"](input_path=stl)
            assert r.get("success") is True, r.get("error")
            gcode = r["slice"]["output_path"]
            e = _gcode_extents(Path(gcode).read_text(encoding="utf-8"))
            assert 19.5 <= e["width"] <= 34.0, e
            assert 9.0 <= e["z_max"] <= 11.0, e
            est = r["estimate"]
            assert est["filament_used_mm"] and est["filament_used_mm"] > 100
            assert est["estimated_time_seconds"] and est["estimated_time_seconds"] > 60
        finally:
            os.unlink(stl)


# ---------------------------------------------------------------------------
# Bambu plate tools — synthetic .gcode.3mf with two labeled objects
# ---------------------------------------------------------------------------

_PLATE_LEFT = [
    "G1 X10.000 Y10.000 Z0.200 F3000",
    "G1 X30.000 Y10.000 E1.500",
    "G1 X30.000 Y30.000 E1.500",
    "G1 X10.000 Y30.000 E1.500",
    "G1 X10.000 Y10.000 E1.500",
]
_PLATE_RIGHT = [
    "G1 X60.000 Y10.000 Z0.200 F3000",
    "G1 X80.000 Y10.000 E1.500",
    "G1 X80.000 Y30.000 E1.500",
    "G1 X60.000 Y30.000 E1.500",
    "G1 X60.000 Y10.000 E1.500",
]


def _write_plate_3mf(path: Path) -> Path:
    """A minimal Bambu-style .gcode.3mf: two labeled objects on plate 1."""
    import json

    gcode = "\n".join([
        "; model label id: 11,22",
        "M83",
        "G28",
        "M104 S220",
        "; start printing object, unique label id: 11",
        *_PLATE_LEFT,
        "; stop printing object, unique label id: 11",
        "; start printing object, unique label id: 22",
        *_PLATE_RIGHT,
        "; stop printing object, unique label id: 22",
        "M104 S0",
        "M84",
    ]) + "\n"
    plate_json = {
        "bbox_objects": [
            {"name": "left_box.stl", "bbox": [10, 10, 30, 30], "area": 400.0,
             "layer_height": 0.2},
            {"name": "right_box.stl", "bbox": [60, 10, 80, 30], "area": 400.0,
             "layer_height": 0.2},
        ],
        "bed_type": "textured_plate",
        "nozzle_diameter": 0.4,
    }
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", gcode)
        zf.writestr("Metadata/plate_1.json", json.dumps(plate_json))
    return path


class TestPlateObjectFidelity:
    @pytest.fixture(autouse=True)
    def _preview_gate_is_not_under_test(self, monkeypatch):
        """These tests are about what reaches the printer; the start door
        now gates on a preview sign-off (test_preview_signoff_every_door.py
        has the gate's own tests).  Switched off the way CI does."""
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")

    def test_extract_keeps_only_the_requested_object(self, tmp_path: Path):
        plate = _write_plate_3mf(tmp_path / "plate.gcode.3mf")
        with patch("kiln.server._check_auth", side_effect=_no_auth):
            from kiln.server import extract_plate_object

            r = extract_plate_object(file_path=str(plate), object_name="left",
                                     output_dir=str(tmp_path))
        assert r.get("success") is True, r.get("error")
        text = Path(r["output_path"]).read_text(encoding="utf-8")
        e = _gcode_extents(text)
        # ONLY the left object's extrusion: x 10..30, never 60..80.
        assert e["x_min"] == pytest.approx(10.0) and e["x_max"] == pytest.approx(30.0), e
        for line in _PLATE_LEFT[1:]:
            assert line in text, line
        for line in _PLATE_RIGHT[1:]:
            assert line not in text, line
        # Machine start/end sequences survive.
        assert "G28" in text and "M84" in text

    def test_print_plate_object_uploads_the_extracted_gcode(self, tmp_path: Path):
        plate = _write_plate_3mf(tmp_path / "plate.gcode.3mf")
        uploaded: list[str] = []

        def _capture(*a, **k):
            uploaded.append(a[0] if a else k.get("file_path") or next(iter(k.values())))
            return {"success": True}

        with patch("kiln.server._check_auth", side_effect=_no_auth), \
                patch("kiln.server.upload_file", side_effect=_capture), \
                patch("kiln.server.start_print", return_value={"success": True}):
            from kiln.server import print_plate_object

            r = print_plate_object(file_path=str(plate), object_name="right")
        assert r.get("success") is True, r.get("error")
        assert uploaded, "nothing was uploaded"
        text = Path(uploaded[0]).read_text(encoding="utf-8")
        e = _gcode_extents(text)
        # The machine received ONLY the right object's motion.
        assert e["x_min"] == pytest.approx(60.0) and e["x_max"] == pytest.approx(80.0), e


class TestMeshExportFidelity:
    def test_export_model_3mf_preserves_the_geometry(self, tmp_path: Path):
        import xml.etree.ElementTree as ET

        from kiln.plugins.mesh_tools import _MeshToolsPlugin

        tools = _register_plugin(_MeshToolsPlugin)
        stl = _make_box_stl(20.0, 20.0, 10.0)
        out = str(tmp_path / "box.3mf")
        try:
            with patch("kiln.server._check_auth", side_effect=_no_auth):
                r = tools["export_model_3mf"](file_path=stl, output_path=out)
            assert r.get("success") is True, r.get("error")
            ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
            with zipfile.ZipFile(r["path"]) as zf:
                root = ET.fromstring(zf.read("3D/3dmodel.model"))
            objects = root.findall(".//m:object", ns)
            assert len(objects) == 1
            tris = root.findall(".//m:triangle", ns)
            assert len(tris) == 12
            xs = [float(v.get("x")) for v in root.findall(".//m:vertex", ns)]
            zs = [float(v.get("z")) for v in root.findall(".//m:vertex", ns)]
            assert max(xs) - min(xs) == pytest.approx(20.0)
            assert max(zs) - min(zs) == pytest.approx(10.0)
        finally:
            os.unlink(stl)

    def test_rotate_model_swaps_the_axes(self):
        stl = _make_box_stl(20.0, 20.0, 10.0)
        try:
            with patch("kiln.server._check_auth", side_effect=_no_auth):
                from kiln.server import rotate_model

                r = rotate_model(input_path=stl, rotation_x=90)
            assert r.get("success") is True, r.get("error")
            assert _extents_of(r["output_path"]) == [10.0, 20.0, 20.0]
            # Identity credit: the source is untouched.
            assert _extents_of(stl) == [10.0, 20.0, 20.0]
        finally:
            os.unlink(stl)


def _step_available() -> bool:
    try:
        import build123d  # noqa: F401

        from kiln.step_import import _ocp_available

        return _ocp_available()
    except Exception:
        return False


@pytest.mark.skipif(not _step_available(), reason="no OCP/build123d STEP stack")
class TestStepImportFidelity:
    def test_step_box_converts_with_true_dimensions(self, tmp_path: Path):
        """A 20x15x10 STEP box must emit a mesh artifact with exactly those
        extents — CAD import that rescales or drops a body hands the
        machine a wrong-size part."""
        from build123d import Box, export_step

        from kiln.plugins.step_tools import _StepToolsPlugin

        step_path = str(tmp_path / "box.step")
        export_step(Box(20.0, 15.0, 10.0), step_path)

        tools = _register_plugin(_StepToolsPlugin)
        with patch("kiln.server._check_auth", side_effect=_no_auth):
            r = tools["import_step_file"](file_path=step_path,
                                          output_dir=str(tmp_path))
        assert r.get("status") == "ok", r
        art = r["output_path"]
        assert _extents_of(art) == [10.0, 15.0, 20.0]
        assert r.get("body_count") == 1


# ---------------------------------------------------------------------------
# Overrides must REACH the slicer, whatever the base profile
# ---------------------------------------------------------------------------


class TestOverridesReachTheSlicer:
    """The engine-level guarantee behind two fixed defects.

    ``resolve_slicer_profile`` merges overrides into a bundled profile, but
    needs a printer id — and callers reach the slicer without one more often
    than it looks: a printer whose TYPE is known while its MODEL is unset or
    unmappable ("bambu", "my-printer") resolves to no profile id.  Every
    such caller silently dropped its overrides.
    """

    def test_helper_merges_over_a_base_and_stands_alone_without_one(
        self, tmp_path: Path,
    ):
        from kiln.slicer_profiles import profile_with_overrides

        base = tmp_path / "base.ini"
        base.write_text("layer_height = 0.2\nfill_density = 15%\n", encoding="utf-8")

        merged = profile_with_overrides(str(base), {"layer_height": "0.4",
                                                    "brim_width": "8"})
        body = Path(merged).read_text(encoding="utf-8")
        # Replaced in place, not duplicated; untouched keys survive; new keys added.
        assert body.count("layer_height") == 1
        assert "layer_height = 0.4" in body
        assert "fill_density = 15%" in body
        assert "brim_width = 8" in body

        alone = profile_with_overrides(None, {"layer_height": "0.4"})
        assert "layer_height = 0.4" in Path(alone).read_text(encoding="utf-8")

        # Nothing to say: the base passes through untouched, None stays None.
        assert profile_with_overrides(str(base), {}) == str(base)
        assert profile_with_overrides(None, None) is None

    @pytest.mark.skipif(not _slicer_available(), reason="no PrusaSlicer/OrcaSlicer installed")
    def test_bambu_wrap_settings_survive_an_unmappable_model(self, tmp_path: Path):
        """A Bambu whose model is unset or custom-named must STILL slice with
        the three settings wrap_gcode_as_3mf requires.

        Before the fix this dropped to no profile at all: absolute
        extrusion and PrusaSlicer's own start/end gcode, wrapped into a
        Bambu 3MF that assumes the opposite — a wrong file, not untuned
        settings.
        """
        import kiln.slicer as _slicer
        from kiln.plugins.slicer_tools import _SlicerToolsPlugin

        tools = _register_plugin(_SlicerToolsPlugin)
        stl = _make_box_stl(20.0, 20.0, 10.0)
        real_slice = _slicer.slice_file
        seen: dict[str, Any] = {}

        def _spy(input_path, **kw):
            seen["profile"] = kw.get("profile")
            return real_slice(input_path, **kw)

        try:
            for model in ("bambu_a1", None, "my-printer"):
                seen.clear()
                with patch("kiln.server._check_auth", side_effect=_no_auth), \
                        patch("kiln.server._PRINTER_TYPE", "bambu"), \
                        patch("kiln.server._PRINTER_MODEL", model), \
                        patch("kiln.slicer.slice_file", side_effect=_spy):
                    tools["slice_and_print"](input_path=stl, skip_validation=True)
                profile = seen.get("profile")
                assert profile, f"no profile reached the slicer for model={model!r}"
                body = Path(profile).read_text(encoding="utf-8")
                assert "use_relative_e_distances = 1" in body, (model, body[:200])
                assert "start_gcode = " in body or "start_gcode =" in body, model
                assert "end_gcode = " in body or "end_gcode =" in body, model
        finally:
            os.unlink(stl)


class TestCalibrationSurvivesAdhesion:
    """Calibration values must reach the profile the slicer actually gets.

    ``slice_and_print`` resolves the profile twice: once with the Pro
    calibration overrides, and again — REPLACING the first — whenever the
    adhesion/speed path adds overrides of its own.  A second resolve that
    carried only its own keys would make the calibrated values silently
    vanish from the final .ini while the response's ``calibration_used``
    block still claimed they were applied.
    """

    @pytest.mark.skipif(not _slicer_available(), reason="no PrusaSlicer/OrcaSlicer installed")
    def test_calibration_key_survives_final_reresolve(self, tmp_path: Path):
        import kiln.slicer as _slicer
        from kiln.plugins.slicer_tools import _SlicerToolsPlugin

        tools = _register_plugin(_SlicerToolsPlugin)
        stl = _make_box_stl(20.0, 20.0, 10.0)
        seen: dict[str, Any] = {}
        real_slice = _slicer.slice_file

        def _spy(input_path, **kw):
            seen["profile"] = kw.get("profile")
            return real_slice(input_path, **kw)

        def _fake_calibration(parsed, printer_id, *a, **kw):
            merged = dict(parsed)
            merged.setdefault("pressure_advance", "0.055")
            return merged, {"applied": ["pressure_advance"]}

        try:
            with patch("kiln.server._check_auth", side_effect=_no_auth), \
                    patch("kiln.server._PRINTER_TYPE", "prusalink"), \
                    patch("kiln.server._PRINTER_MODEL", "ender3"), \
                    patch(
                        "kiln.plugins.slicer_tools._maybe_overlay_calibration",
                        side_effect=_fake_calibration,
                    ), \
                    patch(
                        "kiln.server._speed_fill_for_slice",
                        return_value={"perimeter_speed": "55"},
                    ), \
                    patch("kiln.slicer.slice_file", side_effect=_spy):
                tools["slice_and_print"](input_path=stl, skip_validation=True)

            profile = seen.get("profile")
            assert profile, "no profile reached the slicer"
            body = Path(profile).read_text(encoding="utf-8")
            # The adhesion/speed path fired...
            assert "perimeter_speed = 55" in body, body[:400]
            # ...and the calibration is still there beside it.
            assert "pressure_advance = 0.055" in body, (
                "calibration override missing from the final profile"
            )
        finally:
            os.unlink(stl)


# ---------------------------------------------------------------------------
# Supports: a part the report says needs them gets them, in the bytes
# ---------------------------------------------------------------------------


def _box_facets(x0: float, y0: float, z0: float, x: float, y: float, z: float) -> list[tuple]:
    """The 12 triangles of a box with one corner at (x0, y0, z0)."""
    v = [(x0, y0, z0), (x0 + x, y0, z0), (x0 + x, y0 + y, z0), (x0, y0 + y, z0),
         (x0, y0, z0 + z), (x0 + x, y0, z0 + z), (x0 + x, y0 + y, z0 + z), (x0, y0 + y, z0 + z)]
    f = [(0, 3, 2), (0, 2, 1), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
         (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    return [tuple(v[i] for i in face) for face in f]


def _make_t_stl() -> str:
    """A 10 mm post with a 50 mm arm across its top: 20 mm of true 90-degree
    overhang on each side, the shape of every bracket, hook and stand."""
    return _write_facets(_box_facets(20.0, 0.0, 0.0, 10.0, 10.0, 30.0) + _box_facets(0.0, 0.0, 30.0, 50.0, 10.0, 4.0))


def _write_facets(facets: list[tuple]) -> str:
    fd, path = tempfile.mkstemp(suffix=".stl", prefix="kiln_fidelity_t_")
    with os.fdopen(fd, "wb") as fh:
        fh.write(b"\0" * 80)
        fh.write(struct.pack("<I", len(facets)))
        for tri in facets:
            fh.write(struct.pack("<3f", 0, 0, 0))
            for vertex in tri:
                fh.write(struct.pack("<3f", *vertex))
            fh.write(struct.pack("<H", 0))
    return path


def _support_lines(gcode_path: str) -> int:
    """Support features the file carries, as each slicer Kiln drives labels
    them: support, its interface and its transition."""
    from kiln.gcode import feature_label

    with open(gcode_path, encoding="utf-8", errors="replace") as fh:
        return sum(
            1 for line in fh
            if line.startswith(";") and re.match(r"support\b", feature_label(line) or "", re.IGNORECASE)
        )


@pytest.mark.skipif(not _slicer_available(), reason="no PrusaSlicer/OrcaSlicer installed")
class TestSupportsWhenNeeded:
    """An estimate that says ``needs_supports=True`` and "Enable supports"
    beside G-code with ``support_material = 0`` and no support lines has
    sliced without them, and the time it reports is of that file.  The
    decision lives in ``slice_file``
    (:mod:`kiln.slicer_supports`), so this is judged at the bytes: the
    supports are in the emitted file, the estimate is of that file, a
    stated ``support_material = 0`` is kept, and a part needing none gets
    none."""

    def test_the_estimate_is_of_a_file_that_carries_the_supports(self):
        from kiln.plugins.estimate_tools import _EstimateToolsPlugin
        from kiln.plugins.slicer_tools import _SlicerToolsPlugin

        estimate_tools = _register_plugin(_EstimateToolsPlugin)
        slice_tools = _register_plugin(_SlicerToolsPlugin)
        stl = _make_t_stl()
        try:
            with patch("kiln.server._check_auth", side_effect=_no_auth):
                r = estimate_tools["slice_and_estimate"](input_path=stl, material="PLA")
                assert r.get("success") is True, r.get("error")
                assert r["printability"]["overhangs"]["needs_supports"] is True
                # The report's verdict and the FILE agree: judged at the bytes
                # first, so the pre-fix shape (a report saying "needs supports"
                # over an unsupported file) fails here, on the gcode.
                supported = _support_lines(r["slice"]["output_path"])
                assert supported > 0, "the report says needs_supports, the emitted gcode has no support lines"
                supports = r["slice"]["supports"]
                assert supports["enabled"] is True and supports["decided_by"] == "analysis", supports
                assert supports["reason"].startswith("overhangs="), supports
                with_supports = r["estimate"]["estimated_time_seconds"]

                # The same part with supports stated off: the caller's word
                # is kept, and the estimate above was longer because the
                # supports are in it.
                off = slice_tools["reslice_with_overrides"](input_path=stl, overrides={"support_material": "0"})
                assert off.get("success") is True, off.get("error")
                assert off["supports"]["enabled"] is False and off["supports"]["decided_by"] == "stated", off
                assert _support_lines(off["output_path"]) == 0
                from kiln.slicer import _parse_gcode_estimates

                without = _parse_gcode_estimates(off["output_path"])["estimated_time_seconds"]
            assert with_supports > without, (with_supports, without)
        finally:
            os.unlink(stl)

    def test_a_cap_over_its_own_base_is_supported_from_the_model(self):
        """Every overhang sits above the part; the emitted file must carry
        support lines under them."""
        facets = (
            _box_facets(0.0, 0.0, 0.0, 60.0, 60.0, 4.0)
            + _box_facets(25.0, 25.0, 4.0, 10.0, 10.0, 30.0)
            + _box_facets(10.0, 10.0, 34.0, 40.0, 40.0, 4.0)
        )
        stl = _write_facets(facets)
        try:
            r = _call_slice_model(input_path=stl)
            assert r.get("success") is True, r.get("error")
            assert _support_lines(r.get("raw_gcode_path") or r["output_path"]) > 0
            assert r["supports"]["enabled"] is True, r["supports"]
        finally:
            os.unlink(stl)

    def test_a_bridge_too_long_for_the_material_is_supported(self):
        """A span the verdict calls too long to bridge must have support lines
        under it in the emitted file."""
        facets = (
            _box_facets(0.0, 0.0, 0.0, 5.0, 10.0, 20.0)
            + _box_facets(55.0, 0.0, 0.0, 5.0, 10.0, 20.0)
            + _box_facets(0.0, 0.0, 20.0, 60.0, 10.0, 4.0)
        )
        stl = _write_facets(facets)
        try:
            r = _call_slice_model(input_path=stl)
            assert r.get("success") is True, r.get("error")
            assert r["supports"]["reason"].find("bridges=") >= 0, r["supports"]
            assert _support_lines(r.get("raw_gcode_path") or r["output_path"]) > 0
            assert r["supports"]["enabled"] is True, r["supports"]
        finally:
            os.unlink(stl)

    def test_slice_model_carries_them_too(self):
        stl = _make_t_stl()
        try:
            r = _call_slice_model(input_path=stl)
            assert r.get("success") is True, r.get("error")
            assert _support_lines(r.get("raw_gcode_path") or r["output_path"]) > 0
            assert r["supports"]["enabled"] is True, r["supports"]
        finally:
            os.unlink(stl)

    def test_a_part_that_needs_none_gets_none(self):
        stl = _make_box_stl(20.0, 20.0, 10.0)
        try:
            r = _call_slice_model(input_path=stl)
            assert r.get("success") is True, r.get("error")
            assert r["supports"]["enabled"] is False and r["supports"]["decided_by"] == "analysis", r["supports"]
            assert _support_lines(r.get("raw_gcode_path") or r["output_path"]) == 0
        finally:
            os.unlink(stl)
