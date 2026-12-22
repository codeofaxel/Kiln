"""No support stands between parts that print in place apart.

Read from what the slice door hands back and from the sliced file itself:

* supports for such parts are asked for from the plate alone, and the answer
  says when something is left without one;
* a sliced file that carries support between the parts is made again with
  none, and the answer says so;
* one part alone keeps supports that stand on itself.

The first half runs anywhere, with a stand-in for the slicer.  The second
slices with every slicer installed here and reads the G-code; it skips
without one.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

trimesh = pytest.importorskip("trimesh")
np = pytest.importorskip("numpy")
pytest.importorskip("manifold3d")  # trimesh's boolean backend builds the parts

from kiln.slicer_supports import decide_supports  # noqa: E402
from tests.test_supports_stay_out_of_the_joints import (  # noqa: E402
    _EYE_RADIUS,
    _EYE_TOP,
    _IN_A_BORE_MM,
    _RESTING_MM,
    _extrusion,
    _in_the_part_frame,
    _two_pins,
)

PLATE_ONLY_KEY = "support_material_buildplate_only"
SUPPORT_KEY = "support_material"


@pytest.fixture(autouse=True)
def public_floor(monkeypatch):
    """Public Kiln's own floor answers: every ``kiln_pro`` import fails."""
    import sys

    for name in [n for n in sys.modules if n == "kiln_pro" or n.startswith("kiln_pro.")]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "kiln_pro", None)


def _box(lo, hi):
    mesh = trimesh.creation.box(extents=np.subtract(hi, lo))
    mesh.apply_translation(np.add(lo, hi) / 2.0)
    return mesh


def _slab_over_two_posts(path: Path) -> Path:
    """Three parts: a tall post, a short post, and a slab on a leg beside
    the tall one that passes just over it and well over the short one."""
    slab = _box((-6, 0, 0), (-0.4, 12, 8.4)).union(_box((-6, 0, 6.4), (32, 12, 8.4)))
    trimesh.util.concatenate([_box((0, 0, 0), (12, 12, 6)), _box((20, 0, 0), (32, 12, 3)), slab]).export(path)
    return path


def _cap_over_its_own_base(path: Path) -> Path:
    """One part: a cap on a stem over its own wider base."""
    part = _box((-15, -15, 0), (15, 15, 4)).union(_box((-2, -2, 4), (2, 2, 12))).union(_box((-12, -12, 12), (12, 12, 14)))
    part.export(path)
    return path


# ---------------------------------------------------------------------------
# What is asked for
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("build", [_slab_over_two_posts, lambda path: _two_pins(path)[0]])
def test_parts_that_print_in_place_apart_get_supports_from_the_plate_alone(tmp_path, build):
    decision = decide_supports(str(build(tmp_path / "parts.stl")), material="PLA", nozzle_diameter=0.4, layer_height=0.2)
    assert decision.enabled and decision.parts_apart, decision.note
    assert decision.settings[PLATE_ONLY_KEY] == "1", decision.settings
    assert "from the plate only" in decision.note


def test_the_answer_says_what_is_left_without_a_support(tmp_path):
    decision = decide_supports(str(_slab_over_two_posts(tmp_path / "slab.stl")), material="PLA")
    assert "what the plate cannot reach gets none and may sag" in decision.note, decision.note


def test_one_part_alone_may_have_supports_standing_on_itself(tmp_path):
    decision = decide_supports(str(_cap_over_its_own_base(tmp_path / "cap.stl")), material="PLA")
    assert decision.enabled and decision.settings[PLATE_ONLY_KEY] == "0"
    assert "print in place apart" not in decision.note


def _flat_kit(path: Path) -> Path:
    """Two separate plates lying on the bed well apart, with nothing over either."""
    trimesh.util.concatenate([_box((0, 0, 0), (20, 20, 3)), _box((40, 0, 0), (60, 20, 3))]).export(path)
    return path


def test_a_kit_laid_flat_is_left_as_it_was(tmp_path):
    decision = decide_supports(str(_flat_kit(tmp_path / "kit.stl")), material="PLA")
    assert not decision.enabled and not decision.parts_apart, decision.note


@pytest.mark.parametrize(("build", "plate_only"), [
    (lambda path: _two_pins(path)[0], "1"),
    (_cap_over_its_own_base, "0"),
])
def test_supports_a_project_saved_on_stand_on_the_plate_alone_for_such_parts_only(tmp_path, build, plate_only):
    from kiln.slicer_supports import ensure_profile_supports

    saved = {SUPPORT_KEY: "1", PLATE_ONLY_KEY: "0"}
    _profile, decision = ensure_profile_supports(None, str(build(tmp_path / "parts.stl")), material="PLA", project=saved)
    assert decision.enabled and decision.decided_by == "project", decision
    assert decision.settings[PLATE_ONLY_KEY] == plate_only, decision.settings
    assert ("from the plate only" in decision.note) is (plate_only == "1"), decision.note


def test_a_project_is_told_what_its_supports_from_the_plate_leave_without(tmp_path):
    from kiln.slicer_supports import ensure_profile_supports

    saved = {SUPPORT_KEY: "1", PLATE_ONLY_KEY: "0"}
    _profile, decision = ensure_profile_supports(
        None, str(_slab_over_two_posts(tmp_path / "slab.stl")), material="PLA", project=saved,
    )
    assert decision.settings[PLATE_ONLY_KEY] == "1", decision.settings
    assert "what the plate cannot reach gets none and may sag" in decision.note, decision.note
    assert decision.said_first.startswith("Supports come from the plate only"), decision.said_first


# ---------------------------------------------------------------------------
# What the door hands back, with a stand-in for the slicer
# ---------------------------------------------------------------------------


def _in_a_joint(stl: Path) -> tuple[tuple[float, float, float, float], tuple[float, float, float]]:
    """The part's box on the plate and a point just under a face inside one
    of its joints, both in the file's own frame."""
    from kiln.printability import _load_mesh_for_analysis

    decision = decide_supports(str(stl), material="PLA", nozzle_diameter=0.4, layer_height=0.2)
    tris = np.asarray(_load_mesh_for_analysis(str(stl))[0], dtype=float)
    faces = tris[list(decision.in_joints)]
    faces = faces[faces[:, :, 2].min(axis=1) >= 0.5]
    widest = faces[int(np.argmax(np.ptp(faces[:, :, 0], axis=1) * np.ptp(faces[:, :, 1], axis=1)))]
    x, y, z = widest.mean(axis=0)
    flat = tris[:, :, :2].reshape(-1, 2)
    return (*flat.min(axis=0), *flat.max(axis=0)), (float(x), float(y), float(z - 0.3))


def _sliced_text(box, support: tuple[float, float, float] | None) -> str:
    """A sliced file: the part's outer wall round *box*, and a short support
    line at *support*."""
    x0, y0, x1, y1 = box
    lines = ["M83", "G1 Z0.2", ";TYPE:External perimeter", f"G1 X{x0:.3f} Y{y0:.3f}"]
    lines += [f"G1 X{x:.3f} Y{y:.3f} E1" for x, y in ((x1, y0), (x1, y1), (x0, y1), (x0, y0))]
    if support is not None:
        x, y, z = support
        lines += [f"G1 Z{z:.3f}", ";TYPE:Support material", f"G1 X{x - 0.2:.3f} Y{y:.3f}", f"G1 X{x + 0.2:.3f} Y{y:.3f} E0.02"]
    return "\n".join(lines) + "\n"


@pytest.fixture
def door(tmp_path, monkeypatch):
    """The slice_model door over a stand-in slicer that lays one support
    line where it is told to whenever the profile has supports on.  Returns
    ``call(stl, box, support)`` and the list of runs, each ``True`` when
    that run had supports on."""
    import kiln.slicer as slicer_mod
    from kiln import monitor_twin
    from kiln.plugins.slicer_tools import _SlicerToolsPlugin
    from kiln.slicer_orca import ini_to_settings

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    twin = tmp_path / "twin"
    monkeypatch.setattr(monitor_twin, "_TWIN_DIR", twin)
    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", twin / "slices.json")
    monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", twin / "active.json")
    # No picture is read here, so none is drawn.
    monkeypatch.setattr("kiln.multicolor_3mf.render_plate_preview", lambda *_a, **_k: None)
    runs: list[bool] = []
    lays: dict = {}

    def stand_in(cmd, **_kwargs):
        on = ini_to_settings(cmd[cmd.index("--load") + 1]).get(SUPPORT_KEY, "0").strip() == "1"
        runs.append(on)
        Path(cmd[cmd.index("--output") + 1]).write_text(
            _sliced_text(lays["box"], lays["support"] if on or lays["whatever_is_asked"] else None), encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(slicer_mod, "_run_slicer_with_startup_retry", stand_in)
    monkeypatch.setattr(slicer_mod, "find_slicer", lambda *_a, **_k: SimpleNamespace(
        path="/stand-in/prusa-slicer", name="prusaslicer", version="2.9.4",
    ))
    monkeypatch.setattr(slicer_mod, "_gcode_output_is_complete", lambda *_a: True)
    tools: dict = {}

    class _Mcp:
        def tool(self, name=None, **_kwargs):
            def decorator(fn):
                tools[name or fn.__name__] = fn
                return fn

            return decorator

    _SlicerToolsPlugin().register(_Mcp())

    def call(stl: Path, box, support, *, whatever_is_asked: bool = False, **asked) -> dict:
        lays.update(box=box, support=support, whatever_is_asked=whatever_is_asked)
        with patch("kiln.server._check_auth", return_value=None):
            return tools["slice_model"](input_path=str(stl), output_dir=str(tmp_path / "out"), material="PLA", **asked)

    return call, runs


def _support_lines(path: str) -> int:
    return sum(1 for line in Path(path).read_text().splitlines() if line.startswith(";TYPE:Support"))


def test_a_file_with_support_between_its_parts_is_made_again_with_none(tmp_path, door):
    call, runs = door
    stl, _axes = _two_pins(tmp_path / "pins.stl")
    box, in_a_joint = _in_a_joint(stl)
    result = call(stl, box, in_a_joint)
    assert result.get("success"), result
    assert runs == [True, False], runs
    assert _support_lines(result.get("raw_gcode_path") or result["output_path"]) == 0
    supports = result["supports"]
    assert supports["enabled"] is False, supports
    assert "sliced again with none" in supports["note"] and "may sag" in supports["note"], supports["note"]
    assert "clear them before printing" not in str(result)
    # Said first, where the reply is read.
    assert result["message"].startswith("Kiln sliced this with no supports"), result["message"]
    assert result["message"].count("Kiln sliced this with no supports") == 1
    assert supports["said_first"] in result["message"]


def test_a_file_that_still_has_support_after_the_second_slice_is_refused(tmp_path, door):
    call, runs = door
    stl, _axes = _two_pins(tmp_path / "pins.stl")
    box, in_a_joint = _in_a_joint(stl)
    result = call(stl, box, in_a_joint, whatever_is_asked=True)
    assert runs == [True, False], runs
    assert result.get("success") is False, result
    said = str(result.get("error") or result.get("message"))
    assert "didn't make a print file" in said and "Nothing was sent to a printer" in said, said
    assert "sliced again with none" not in str(result)
    assert not list((tmp_path / "out").glob("*.gcode")), "the file that still carries support was handed back"


def test_the_persons_own_supports_are_kept_and_said(tmp_path, door):
    from kiln.slicer_profiles import profile_with_overrides

    call, runs = door
    stl, _axes = _two_pins(tmp_path / "pins.stl")
    box, in_a_joint = _in_a_joint(stl)
    own = profile_with_overrides(None, {SUPPORT_KEY: "1"}, stated=True)
    result = call(stl, box, in_a_joint, profile=own)
    assert result.get("success"), result
    assert runs == [True], runs
    supports = result["supports"]
    assert supports["enabled"] is True and supports["decided_by"] == "stated", supports
    assert result["message"].startswith("You set supports on"), result["message"]
    assert "can stand between them and join them" in supports["note"], supports["note"]


def test_the_persons_own_supports_on_one_part_say_nothing_more(tmp_path):
    from kiln.slicer_profiles import profile_with_overrides
    from kiln.slicer_supports import ensure_profile_supports

    own = profile_with_overrides(None, {SUPPORT_KEY: "1"}, stated=True)
    _profile, decision = ensure_profile_supports(own, str(_cap_over_its_own_base(tmp_path / "cap.stl")), material="PLA")
    assert decision.decided_by == "stated" and decision.said_first == "", decision.note
    from_plate = profile_with_overrides(None, {SUPPORT_KEY: "1", PLATE_ONLY_KEY: "1"}, stated=True)
    _profile, decision = ensure_profile_supports(from_plate, str(_two_pins(tmp_path / "pins.stl")[0]), material="PLA")
    assert decision.said_first == "", decision.note


def test_every_reply_opens_with_it_once():
    from kiln.pipelines import PipelineResult, PipelineStep
    from kiln.slicer_supports import SliceSupports, opening_with, without_supports

    taken = without_supports(SliceSupports(True, "analysis", "bridges=49.7mm", parts_apart=True))
    first = taken.said_first
    assert first.startswith("Kiln sliced this with no supports") and "bridges=49.7mm" in first
    assert opening_with("Sliced, uploaded, and started printing pins.stl.", taken).startswith(first)
    assert opening_with(f"{first} Sliced.", taken).count(first) == 1
    assert opening_with("Sliced.", SliceSupports(True, "analysis", "overhangs=2.7%")) == "Sliced."
    step = PipelineStep(name="slice", success=True, message="Sliced.", data={"supports": taken.to_dict()})
    said = PipelineResult(pipeline="quick_print", success=True, message="Printing pins.stl.", steps=[step]).to_dict()
    assert said["message"].startswith(first) and said["message"].endswith("Printing pins.stl."), said["message"]


def test_the_command_line_says_it_first(capsys):
    from kiln.cli.main import _echo_supports
    from kiln.slicer import SliceResult
    from kiln.slicer_supports import SliceSupports, without_supports

    taken = without_supports(SliceSupports(True, "analysis", "bridges=49.7mm", parts_apart=True))
    _echo_supports({}, SliceResult(success=True, output_path="/x.gcode", supports=taken))
    printed = capsys.readouterr().out
    assert printed.startswith("Kiln sliced this with no supports"), printed
    # Once: a slice whose own message already opens with it is not told twice.
    import click

    from kiln.slicer_supports import opening_with

    said = SliceResult(success=True, output_path="/x.gcode", supports=taken, message=opening_with("Sliced.", taken))
    click.echo(said.message)
    _echo_supports({}, said)
    assert capsys.readouterr().out.count("Kiln sliced this with no supports") == 1


def test_a_file_with_support_only_on_the_plate_is_kept(tmp_path, door):
    call, runs = door
    stl, _axes = _two_pins(tmp_path / "pins.stl")
    box, _point = _in_a_joint(stl)
    beside = (box[0] - 10.0, box[1] - 10.0, 0.2)
    result = call(stl, box, beside)
    assert result.get("success"), result
    assert runs == [True], runs
    assert result["supports"]["enabled"] is True, result["supports"]
    assert "sliced again" not in result["supports"]["note"]


def test_one_part_alone_keeps_a_support_that_stands_on_itself(tmp_path, door):
    call, runs = door
    stl = _cap_over_its_own_base(tmp_path / "cap.stl")
    result = call(stl, (-15.0, -15.0, 15.0, 15.0), (8.0, 0.0, 4.4))
    assert result.get("success"), result
    assert runs == [True], runs
    assert result["supports"]["enabled"] is True, result["supports"]
    assert _support_lines(result.get("raw_gcode_path") or result["output_path"]) == 1


# ---------------------------------------------------------------------------
# What every slicer lays down
# ---------------------------------------------------------------------------


def _installed_slicers() -> dict[str, str]:
    """The slicers on this machine Kiln drives, by name."""
    found = {}
    for name, commands, mac in (
        ("PrusaSlicer", ("prusa-slicer", "PrusaSlicer", "prusaslicer"),
         "/Applications/PrusaSlicer.app/Contents/MacOS/PrusaSlicer"),
        ("Bambu Studio", ("bambu-studio",), "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"),
        ("OrcaSlicer", ("orca-slicer",), "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"),
        ("Creality Print", ("CrealityPrint",), "/Applications/Creality Print.app/Contents/MacOS/CrealityPrint"),
    ):
        exe = next((shutil.which(c) for c in commands if shutil.which(c)), None)
        if exe is None and os.path.isfile(mac) and os.access(mac, os.X_OK):
            exe = mac
        if exe:
            found[name] = exe
    return found


_SLICERS = _installed_slicers()
needs_a_slicer = pytest.mark.skipif(not _SLICERS, reason="no slicer installed: public CI has none")

@pytest.fixture
def slice_model(tmp_path, monkeypatch):
    """The slice_model door, as an agent calls it."""
    from kiln import monitor_twin
    from kiln.plugins.slicer_tools import _SlicerToolsPlugin

    monkeypatch.setenv("KILN_HOME", str(tmp_path / "home"))
    twin = tmp_path / "twin"
    monkeypatch.setattr(monitor_twin, "_TWIN_DIR", twin)
    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", twin / "slices.json")
    monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", twin / "active.json")
    # No picture is read here, so none is drawn.
    monkeypatch.setattr("kiln.multicolor_3mf.render_plate_preview", lambda *_a, **_k: None)
    tools: dict = {}

    class _Mcp:
        def tool(self, name=None, **_kwargs):
            def decorator(fn):
                tools[name or fn.__name__] = fn
                return fn

            return decorator

    _SlicerToolsPlugin().register(_Mcp())

    def call(stl: Path, slicer: str, printer: str | None) -> dict:
        with patch("kiln.server._check_auth", return_value=None):
            result = tools["slice_model"](
                input_path=str(stl), output_dir=str(tmp_path / "out"), material="PLA",
                printer_id=printer, slicer_path=_SLICERS[slicer],
            )
        assert result.get("success"), result
        return result

    return call


def _support_in_the_part_frame(stl: Path, result: dict):
    """The sliced file's support samples, rows of (x, y, z), in the frame
    the part was drawn in."""
    return _in_the_part_frame(stl, *_extrusion(result.get("raw_gcode_path") or result["output_path"]))


def _over(points, x: tuple[float, float], y: tuple[float, float], above: float) -> int:
    """How many of *points* lie over the box *x* by *y*, higher than *above*."""
    if not len(points):
        return 0
    inside = (points[:, 0] > x[0]) & (points[:, 0] < x[1]) & (points[:, 1] > y[0]) & (points[:, 1] < y[1])
    return int((inside & (points[:, 2] > above)).sum())


@needs_a_slicer
@pytest.mark.parametrize("printer", [None, "bambu_p1s"])
@pytest.mark.parametrize("slicer", list(_SLICERS) or ["none installed"])
def test_no_support_is_laid_over_a_post_under_the_slab(tmp_path, slice_model, slicer, printer):
    stl = _slab_over_two_posts(tmp_path / "slab.stl")
    result = slice_model(stl, slicer, printer)
    points = _support_in_the_part_frame(stl, result)
    note = result["supports"]["note"]
    # Half a millimeter inside each post's outline, over its top.
    over_a_post = _over(points, (0.5, 11.5), (0.5, 11.5), 6.0) + _over(points, (20.5, 31.5), (0.5, 11.5), 3.0)
    assert over_a_post == 0, f"{slicer}: {over_a_post} of {len(points)} support samples over a post ({note})"
    assert "may sag" in note and "clear them before printing" not in note, note
    if not len(points):
        assert result["supports"]["enabled"] is False, result["supports"]


@needs_a_slicer
@pytest.mark.parametrize("printer", [None, "bambu_p1s"])
@pytest.mark.parametrize("slicer", list(_SLICERS) or ["none installed"])
def test_no_support_is_laid_in_a_joint_or_on_an_eye(tmp_path, slice_model, slicer, printer):
    stl, axes = _two_pins(tmp_path / "pins.stl")
    result = slice_model(stl, slicer, printer)
    points = _support_in_the_part_frame(stl, result)
    note = result["supports"]["note"]
    in_a_bore = on_an_eye = 0
    for x, y in axes:
        reach = np.hypot(points[:, 0] - x, points[:, 1] - y) if len(points) else np.zeros(0)
        in_a_bore += int((reach < _IN_A_BORE_MM).sum())
        on_an_eye += int(((reach < _EYE_RADIUS) & (points[:, 2] > _EYE_TOP) & (points[:, 2] <= _EYE_TOP + _RESTING_MM)).sum())
    assert in_a_bore == 0 and on_an_eye == 0, (
        f"{slicer}: {in_a_bore} support samples in a bore and {on_an_eye} on an eye, of {len(points)} ({note})"
    )
    assert "clear them before printing" not in note, note
    if result["supports"]["enabled"]:
        assert len(points) and "none stands inside the joints between them" in note, note
    else:
        assert not len(points) and "sliced again with none" in note, note


@needs_a_slicer
@pytest.mark.parametrize("slicer", list(_SLICERS) or ["none installed"])
def test_one_part_alone_still_gets_supports_on_itself(tmp_path, slice_model, slicer):
    stl = _cap_over_its_own_base(tmp_path / "cap.stl")
    result = slice_model(stl, slicer, None)
    points = _support_in_the_part_frame(stl, result)
    assert result["supports"]["enabled"] is True, result["supports"]
    on_the_base = _over(points, (-11.5, 11.5), (-11.5, 11.5), 4.0)
    assert on_the_base > 100, f"{slicer}: the cap over its own base is left on nothing ({len(points)} samples)"
