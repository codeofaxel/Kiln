"""The print bed the 3D stage stands a model on.

The bed is the only object in the frame with a known size, so it is what
tells a person how big the part is — and, when the part hangs off the edge,
that it will not print in one piece.  Two things have to hold or it lies:

* the dimensions are the CALLER's machine or they are declared a reference
  plate.  A 256 mm square drawn as if it were somebody's 350 mm bed is a
  wrong answer delivered confidently;
* every door that builds a payload attaches one.  The stage draws what
  arrives; a door that forgets is a stage with no bed under it, which is the
  bug this file exists for.

And one thing has to hold or the bed is useless: the part has to be ON it.
Model coordinates put the origin at a corner of the part, the plate is
centered on the origin, so an uncentred payload draws a correct bed with the
part parked in a quadrant of it.
"""

from __future__ import annotations

import base64
import struct

import pytest

from kiln import local_stage, stage_plate


def _real_cube(path):
    trimesh = pytest.importorskip("trimesh")
    trimesh.creation.box(extents=(20.0, 20.0, 20.0)).export(str(path))
    return str(path)


class TestResolution:
    def test_a_known_printer_gives_its_own_bed(self):
        plate = stage_plate.resolve_stage_plate("kilntest_wide")
        assert (plate["x_mm"], plate["y_mm"]) == (240.0, 200.0)
        assert plate["z_mm"] == 230.0
        assert plate["source"] == "printer"
        assert plate["printer_id"] == "kilntest_wide"
        assert plate["label"] == "Kilntest Wide 240"

    def test_a_non_square_bed_survives_as_a_rectangle(self):
        """The reason this module exists: one number cannot describe a bed."""
        plate = stage_plate.resolve_stage_plate("kilntest_wide")
        assert plate["x_mm"] != plate["y_mm"]

    def test_a_human_label_resolves_the_same_as_the_id(self):
        assert stage_plate.resolve_stage_plate("Kilntest Open 220")["printer_id"] == "kilntest_open"

    def test_an_unknown_printer_is_a_reference_plate_not_a_guess(self):
        plate = stage_plate.resolve_stage_plate("totally_made_up_xyz")
        assert plate == stage_plate.default_stage_plate()
        assert plate["source"] == "default"
        assert plate["label"] is None, "a plate must not claim a printer we cannot name"

    def test_the_reference_plate_names_no_volume(self):
        """z_mm is what licenses drawing a build envelope — never invent one."""
        assert stage_plate.default_stage_plate()["z_mm"] is None

    def test_no_configured_model_falls_back_rather_than_inferring(self, monkeypatch):
        monkeypatch.setattr(
            "kiln.printer_model_resolver.resolve_printer_model", lambda: None
        )
        assert stage_plate.resolve_stage_plate()["source"] == "default"

    def test_the_hosted_process_never_serves_its_own_box_as_yours(self, monkeypatch):
        """One process, one ~/.kiln, every customer.  That file's printer_model
        belongs to the Fly machine, not to whoever is calling."""
        monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
        monkeypatch.setattr(
            "kiln.printer_model_resolver.resolve_printer_model",
            lambda: pytest.fail("hosted resolution read the shared config"),
        )
        assert stage_plate.resolve_stage_plate()["source"] == "default"

    def test_an_explicit_printer_id_is_honored_even_hosted(self, monkeypatch):
        """The hosted skip is about the SHARED file, not about refusing to
        answer for a printer the caller named."""
        monkeypatch.setenv("KILN_HOSTED_MULTITENANT", "1")
        assert stage_plate.resolve_stage_plate("kilntest_wide")["source"] == "printer"

    def test_a_broken_catalog_still_yields_a_bed(self, monkeypatch):
        monkeypatch.setattr(
            "kiln.printers.bed_fit.resolve_build_volume",
            lambda _pid: (_ for _ in ()).throw(RuntimeError("catalog on fire")),
        )
        assert stage_plate.resolve_stage_plate("kilntest_wide")["source"] == "default"


class TestAttach:
    def test_stamps_the_plate_onto_a_payload(self):
        payload = stage_plate.attach_stage_plate({"kind": "kiln.mesh.v1"}, "kilntest_wide")
        assert payload["plate"]["x_mm"] == 240.0

    def test_no_payload_passes_through(self):
        assert stage_plate.attach_stage_plate(None) is None


class TestEveryDoorAttachesIt:
    """The one-door fallacy, applied to furniture: fixing the door a user
    knocks on is half the job."""

    def test_the_result_hook_payload_carries_a_plate(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "kiln.printer_model_resolver.resolve_printer_model", lambda: "kilntest_wide"
        )
        mesh = _real_cube(tmp_path / "cube.stl")
        token = local_stage._mint(mesh)
        payload = local_stage._inline_payload(token)
        assert payload["plate"]["printer_id"] == "kilntest_wide"

    def test_the_panels_own_fetch_verb_carries_a_plate(self, tmp_path, monkeypatch):
        """The lazy-fetch door: a host that renders the panel but hands the
        geometry back through a tool call gets the same bed as the inline one."""
        monkeypatch.setattr(
            "kiln.printer_model_resolver.resolve_printer_model", lambda: "kilntest_wide"
        )
        mesh = _real_cube(tmp_path / "cube.stl")
        payload = local_stage._payload_for_mesh(mesh)
        assert payload["plate"]["printer_id"] == "kilntest_wide"

    def test_an_unreadable_mesh_still_raises_for_the_door_that_answers_a_person(
        self, tmp_path
    ):
        """_payload_for_mesh must not swallow: the fetch verb turns the error
        into a sentence, and a silent None strands the panel waiting."""
        bad = tmp_path / "empty.stl"
        bad.write_bytes(bytes(bytearray(b"\x00" * 80) + struct.pack("<I", 0)))
        with pytest.raises(Exception):
            local_stage._payload_for_mesh(str(bad))


def _corner_box(path, extents=(120.0, 150.0, 20.0)):
    """A part in raw model coordinates: origin at its own corner, resting on
    z = 0.  This is how most parametric templates actually arrive — the SCAD
    that made them starts a cube at the origin and grows it."""
    trimesh = pytest.importorskip("trimesh")
    box = trimesh.creation.box(extents=extents)
    box.apply_translation([e / 2.0 for e in extents])
    box.export(str(path))
    return str(path)


def _mesh_space_positions(payload):
    """The payload's own vertices, read back into mesh space.

    ``positions`` ship viewer-space (x, y, z) = (mesh x, mesh z, -mesh y),
    so this is the inverse of the rotation :mod:`kiln.mesh_payload` bakes in.
    """
    np = pytest.importorskip("numpy")
    xyz = np.frombuffer(base64.b64decode(payload["positions"]), dtype="<f4")
    xyz = xyz.reshape(-1, 3)
    return xyz[:, 0], -xyz[:, 2], xyz[:, 1]


class TestTheModelSitsOnThePlate:
    """The plate is centered on the origin; a template's coordinates are not.
    Without this the bed is drawn correctly and the part is parked in a
    corner of it — which reads as a part that will not print."""

    def test_an_off_origin_part_comes_back_centered(self, tmp_path):
        mesh = _corner_box(tmp_path / "panel.stl")
        bbox = local_stage._payload_for_mesh(mesh)["bbox"]
        assert bbox["min"][0] == pytest.approx(-60.0, abs=1e-3)
        assert bbox["max"][0] == pytest.approx(60.0, abs=1e-3)
        assert bbox["min"][1] == pytest.approx(-75.0, abs=1e-3)
        assert bbox["max"][1] == pytest.approx(75.0, abs=1e-3)

    def test_the_part_still_rests_on_the_bed(self, tmp_path):
        """Z is not ours to move.  A part lifted off the plate — or sunk into
        it — is a lie about the print, not a nicer camera angle."""
        mesh = _corner_box(tmp_path / "panel.stl")
        payload = local_stage._payload_for_mesh(mesh)
        assert payload["bbox"]["min"][2] == pytest.approx(0.0, abs=1e-3)
        assert payload["bbox"]["max"][2] == pytest.approx(20.0, abs=1e-3)
        _x, _y, z = _mesh_space_positions(payload)
        assert float(z.min()) == pytest.approx(0.0, abs=1e-3)

    def test_a_part_below_the_bed_keeps_its_own_z(self, tmp_path):
        """Not every model rests on z = 0 — some straddle it.  Centering is an
        X/Y act; whatever the part claimed about height survives it."""
        trimesh = pytest.importorskip("trimesh")
        box = trimesh.creation.box(extents=(20.0, 20.0, 80.0))
        box.apply_translation([100.0, 40.0, 0.0])  # z spans -40 .. +40
        mesh = str(tmp_path / "straddle.stl")
        box.export(mesh)
        bbox = local_stage._payload_for_mesh(mesh)["bbox"]
        assert bbox["min"][2] == pytest.approx(-40.0, abs=1e-3)
        assert bbox["max"][2] == pytest.approx(40.0, abs=1e-3)

    def test_the_bbox_describes_where_the_vertices_actually_are(self, tmp_path):
        """A payload whose bbox names a different place than its positions is
        worse than one that never centered anything."""
        mesh = _corner_box(tmp_path / "panel.stl")
        payload = local_stage._payload_for_mesh(mesh)
        x, y, z = _mesh_space_positions(payload)
        bbox = payload["bbox"]
        for axis, values in enumerate((x, y, z)):
            assert float(values.min()) == pytest.approx(bbox["min"][axis], abs=1e-3)
            assert float(values.max()) == pytest.approx(bbox["max"][axis], abs=1e-3)

    def test_the_part_keeps_its_size(self, tmp_path):
        """Centering is a translation.  Nothing about how big the part is —
        the number the user reads off the stage — may move."""
        mesh = _corner_box(tmp_path / "panel.stl")
        size = local_stage._payload_for_mesh(mesh)["bbox"]["size"]
        assert size == pytest.approx([120.0, 150.0, 20.0], abs=1e-3)

    def test_an_already_centered_part_is_left_exactly_alone(self, tmp_path):
        mesh = _real_cube(tmp_path / "cube.stl")  # trimesh boxes are origin-centered
        payload = local_stage._payload_for_mesh(mesh)
        assert payload["bbox"]["min"][:2] == pytest.approx([-10.0, -10.0], abs=1e-3)
        x, y, _z = _mesh_space_positions(payload)
        assert float(x.min()) == pytest.approx(-10.0, abs=1e-3)
        assert float(y.min()) == pytest.approx(-10.0, abs=1e-3)

    def test_a_downgraded_payload_passes_through_untouched(self, tmp_path):
        """The too-big-to-send shape carries a bbox and NO geometry.  Moving
        the bbox alone would manufacture the disagreement above."""
        trimesh = pytest.importorskip("trimesh")
        ball = trimesh.creation.icosphere(subdivisions=3, radius=10.0)
        ball.apply_translation([10.0, 10.0, 10.0])  # off origin, resting on z=0
        mesh = str(tmp_path / "ball.stl")
        ball.export(mesh)
        payload = local_stage._payload_for_mesh(mesh, max_bytes=1_000)
        assert payload["downgraded"] is True
        assert "positions" not in payload
        assert payload["bbox"]["min"][:2] == pytest.approx([0.0, 0.0], abs=1e-3)
        assert payload["plate"]["source"] in {"printer", "default"}

    def test_a_downgraded_payload_with_no_bbox_at_all_does_not_crash(self):
        payload = {"kind": "kiln.mesh.v1", "downgraded": True, "reason": "too big"}
        assert local_stage._center_on_plate(dict(payload)) == payload

    def test_unreadable_geometry_degrades_to_uncentred_never_raises(self):
        """Requirement of the whole module: the stage must not be able to
        fail a tool call.  Corrupt positions come back exactly as they went
        in — off center, and still drawable."""
        broken = {
            "kind": "kiln.mesh.v1",
            "positions": base64.b64encode(b"\x00" * 5).decode("ascii"),  # not xyz-sized
            "bbox": {"min": [0.0, 0.0, 0.0], "max": [10.0, 10.0, 10.0],
                     "size": [10.0, 10.0, 10.0]},
            "downgraded": False,
        }
        out = local_stage._center_on_plate(dict(broken))
        assert out["positions"] == broken["positions"]
        assert out["bbox"] == broken["bbox"]

    def test_none_passes_through(self):
        assert local_stage._center_on_plate(None) is None


class TestEveryDoorGoesThroughThePayloadBuilder:
    """No module may build a stage payload around the chokepoint.

    ``local_stage._payload_for_mesh`` is what stands a model on the plate
    and stamps this install's bed on it.  A caller that reaches for
    ``mesh_to_viewer_payload`` directly gets neither, and the result is
    two surfaces disagreeing about the same mesh — which is exactly what
    happened: ``stage_still`` photographs this very stage and built its
    own payload, so its stills showed the part parked in a corner over a
    bed the document had to invent.

    Pinning the door that was fixed would not have caught that one.  This
    pins the RULE, so the fourth caller fails here instead of shipping.
    """

    def test_only_local_stage_calls_the_encoder_directly(self):
        import ast
        import pathlib

        src_root = pathlib.Path(__file__).parent.parent / "src" / "kiln"
        allowed = {"mesh_payload.py", "local_stage.py"}
        # Two named exceptions, each scoped to its function.  A print already
        # standing on the plate is drawn INSIDE a stage payload's occupancy
        # block, set down where its own G-code printed it.  Standing it on
        # the plate or centering it would move it off the spot it occupies.
        # It is not a payload, so it takes the raw geometry -- here and
        # nowhere else in the module.
        # The part a sliced file prints is the second: geometry laid inside
        # that file's own payload, beside the lines it was drawn from and
        # standing where they stand.
        sanctioned = {("stage_plate.py", "_build_occupant"), ("printed_solid.py", "attach_to_payload")}
        offenders = []
        for path in src_root.rglob("*.py"):
            if path.name in allowed:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "mesh_to_viewer_payload(" not in text:
                continue
            tree = ast.parse(text)
            parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
                if name != "mesh_to_viewer_payload":
                    continue
                up = parents.get(node)
                while up is not None and not isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    up = parents.get(up)
                where = up.name if up is not None else "<module>"
                if (path.name, where) not in sanctioned:
                    offenders.append(f"{path.relative_to(src_root).as_posix()}:{where}")

        assert not offenders, (
            "these modules build a stage payload without the plate or the "
            f"centering: {offenders}. Call local_stage._payload_for_mesh "
            "instead — it takes the same encoder kwargs."
        )

    def test_the_stills_renderer_uses_the_door(self):
        """The door the rule above was written for, named explicitly."""
        import pathlib

        still = (
            pathlib.Path(__file__).parent.parent
            / "src" / "kiln" / "stage_still.py"
        ).read_text(encoding="utf-8")

        assert "_payload_for_mesh(" in still
        assert "mesh_to_viewer_payload(" not in still


class TestAttachStandsThePartOnThePlate:
    """The stage draws its bed centered on the origin.  A slicer-placed 3MF
    sits at ITS bed's center, 128 mm from the origin, and renders at the
    corner of the stage's plate on a hosted view whose door stamps no
    plate and centers nothing.  Plate and placement arrive from one
    call."""

    def _payload(self, lo, hi):
        import base64

        import numpy as np

        # viewer space: x = mesh x, y = mesh z, z = -mesh y
        pts = np.array(
            [[lo[0], lo[2], -lo[1]], [hi[0], hi[2], -hi[1]]], dtype="<f4"
        )
        return {
            "kind": "kiln.mesh.v1",
            "positions": base64.b64encode(pts.tobytes()).decode("ascii"),
            "bbox": {"min": list(lo), "max": list(hi), "size": [hi[i] - lo[i] for i in range(3)]},
        }

    def test_an_off_origin_part_comes_back_centered_in_x_and_y(self):
        from kiln.stage_plate import attach_stage_plate

        p = attach_stage_plate(self._payload([60.75, 96.65, 0.0], [195.25, 159.35, 55.0]))
        assert p["bbox"]["min"][0] == -p["bbox"]["max"][0]
        assert p["bbox"]["min"][1] == -p["bbox"]["max"][1]
        assert p["bbox"]["min"][2] == 0.0 and p["bbox"]["max"][2] == 55.0, "Z is never moved"
        assert p["plate"]["x_mm"] > 0

    def test_the_vertices_move_with_the_bbox(self):
        import base64

        import numpy as np

        from kiln.stage_plate import attach_stage_plate

        p = attach_stage_plate(self._payload([100.0, 100.0, 0.0], [160.0, 140.0, 10.0]))
        xyz = np.frombuffer(base64.b64decode(p["positions"]), dtype="<f4").reshape(-1, 3)
        assert float(xyz[:, 0].min()) == -30.0 and float(xyz[:, 0].max()) == 30.0
        # mesh +y is viewer -z
        assert float(xyz[:, 2].min()) == -20.0 and float(xyz[:, 2].max()) == 20.0

    def test_a_centered_part_is_left_byte_identical(self):
        from kiln.stage_plate import attach_stage_plate

        raw = self._payload([-5.0, -5.0, 0.0], [5.0, 5.0, 2.0])
        before = raw["positions"]
        assert attach_stage_plate(raw)["positions"] == before


class _SliceResult:
    """A finished slice_model call, as the lowlevel hook sees it."""

    def __init__(self, payload):
        import json

        self.content = [type("B", (), {"text": json.dumps(payload)})()]
        self.isError = False
        self.structuredContent = None


def _loop(x0, y0, x1, y1, z):
    return (
        f"G1 X{x0} Y{y0} Z{z} F6000\nG1 X{x1} Y{y0} E0.1\nG1 X{x1} Y{y1} E0.1\n"
        f"G1 X{x0} Y{y1} E0.1\nG1 X{x0} Y{y0} E0.1\n"
    )


class TestASliceShowsThePlateAsItWillPrint:
    """The slice doors are on the roster, so what does their panel show?
    Not the input (disqualified), not the wrapped ``.gcode.3mf`` (an
    archive, ranked as the product) — the mesh the slicer was handed,
    standing on this install's bed, dressed in the skirt and the prime
    tower the slice added.  The jar's 30 mm tower was never in any
    preview until this."""

    def test_the_stage_names_the_sliced_mesh_and_carries_the_slicers_additions(
        self, tmp_path, monkeypatch,
    ):
        from kiln import monitor_twin

        d = tmp_path / "twin"
        monkeypatch.setattr(monitor_twin, "_TWIN_DIR", d)
        monkeypatch.setattr(monitor_twin, "_SLICES_FILE", d / "slices.json")
        monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", d / "active.json")
        monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
        monkeypatch.setattr(
            "kiln.printer_model_resolver.resolve_printer_model", lambda: "kilntest_open"
        )
        local_stage._reset_for_tests()

        cube = _real_cube(tmp_path / "cube.stl")          # 20 mm, centered on the origin
        gcode = tmp_path / "cube.gcode"
        lines = ["; generated by OrcaSlicer 2.3.2 on 2026-09-21", "G90", "M83", "G28"]
        for i in range(2):
            z = 0.2 * (i + 1)
            lines += [";LAYER_CHANGE", f";Z:{z}"]
            if i == 0:
                lines += [";TYPE:Skirt", _loop(116, 116, 140, 140, z)]
            lines += [";TYPE:Outer wall", _loop(118, 118, 138, 138, z)]
            lines += [";TYPE:Prime tower", _loop(150, 118, 160, 128, z)]
        gcode.write_text("\n".join(lines) + "\n")
        monitor_twin.note_sliced(cube, str(gcode))
        wrap = tmp_path / "cube.gcode.3mf"
        wrap.write_bytes(b"PK\x03\x04not-a-real-archive")

        token = local_stage.token_for_call_result(_SliceResult({
            "success": True,
            "input_path": cube,
            "output_path": str(wrap),
            "output_3mf_path": str(wrap),
            "raw_gcode_path": str(gcode),
            "stage_mesh_path": cube,
        }))
        assert token and local_stage.resolve(token) == cube

        payload = local_stage._payload_for_mesh(cube)
        assert payload["plate"]["printer_id"] == "kilntest_open"
        classes = {f["class"] for f in payload["slicer"]["features"]}
        assert {"skirt", "prime_tower"} <= classes, classes
