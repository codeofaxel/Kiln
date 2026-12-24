"""A slice that starts nothing notes the plate record; a door that prints refuses on it.

WHAT THIS PINS
--------------
The shared slice step takes ``starts_nothing``.  A door that only makes a
file passes it true, and then, with no ``placement`` named:

* a part on the target printer's record does not refuse the slice.  The
  part is sliced as for an empty bed (an off-bed part is still centered),
  and the reply's message says, right after the slicer's own sentence, what
  the record holds, that the file is for an empty bed, and that the bed is
  checked before any print starts.  The record rides beside it as ``plate``;
* nothing is asked of Kiln's servers and no camera frame is taken;
* with no printer named, the record read is the one of the printer the
  slice is for: when the printer in hand is another model, the one saved
  printer of the slice's model, named in the note; with none or several,
  no plate is read and ``plate_note`` says why.

A door that goes on to start a print passes it false and refuses on the
same record, and every call of the shared step states which it is.

The bridge and the slicer are stubbed; nothing here talks to a printer, a
slicer or the network.
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kiln import _pro_placement_bridge as bridge
from kiln import served_answer as sa
from kiln.plate_state import PlateJob, mark_clear, mark_occupied
from kiln.printers.bed_fit import compute_mesh_bbox

from .test_plate_placement_doors import _Bridge, _cube, _fake_slice, _machine, _occupy, _slicer_tools, _verdict

#: What follows the record's own sentence in the note.
_REST_OF_THE_NOTE = (
    " This file is sliced for an empty bed, and Kiln checks the bed before any print starts. "
    "Name a spot with `placement` and Kiln checks a place beside what is there instead."
)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    for name in list(sys.modules):
        if name == "kiln_pro" or name.startswith("kiln_pro."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    import kiln.server as srv
    from kiln import monitor_twin

    d = tmp_path / "twin"
    d.mkdir()
    monkeypatch.setattr(monitor_twin, "_TWIN_DIR", d)
    monkeypatch.setattr(monitor_twin, "_SLICES_FILE", d / "slices.json")
    monkeypatch.setattr(monitor_twin, "_ACTIVE_FILE", d / "active.json")
    monkeypatch.setattr(srv, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "_pro_api_call", lambda tool, **kw: {"status": "error", "error": "no network in tests"})
    monkeypatch.setattr("kiln.printers.bed_fit.get_build_volume", lambda pid: (240.0, 240.0, 250.0))


def _printer(model: str, serial: str) -> Any:
    machine = _machine()
    machine._printer_model = model
    machine.serial = serial
    return machine


def _printers(
    monkeypatch, active: Any, saved: dict[str, Any] | None = None, *, not_open: tuple[str, ...] = (),
    settings: dict[str, str] | None = None,
) -> None:
    """*active* answers a call that names no printer and is open as
    ``default``; *saved* are the person's printers by name, each open under
    its name unless listed in *not_open*.  *settings* is what the saved
    settings say each name's model is, when that is not the machine's own."""
    import kiln.server as srv
    from kiln.registry import PrinterRegistry

    saved = saved or {}
    registry = PrinterRegistry()
    registry.register("default", active)
    for name, machine in saved.items():
        if name not in not_open:
            registry.register(name, machine)

    def resolve(name: str | None = None) -> Any:
        if not name:
            return active
        return registry.get(name) if name in registry else saved[name]

    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_resolve_adapter", resolve)
    models = settings or {name: machine._printer_model for name, machine in saved.items()}
    monkeypatch.setattr(
        srv, "_read_config_printers", lambda: {name: {"type": "bambu", "printer_model": model} for name, model in models.items()},
    )


def _never_asked(monkeypatch) -> None:
    monkeypatch.setattr(bridge, "ask", lambda request: pytest.fail("a slice that starts nothing asks no server"))


def _note_for(machine: Any, *, printer: str | None = None) -> str:
    from kiln import plate_state

    whose = f"Kiln's record for your printer `{printer}` says: " if printer else "Kiln's record says: "
    return whose + plate_state.read(machine).holds_sentence() + _REST_OF_THE_NOTE


class TestTheTargetsOwnRecord:
    """The printer the slice is for holds a part on record."""

    @pytest.mark.parametrize("door", ["slice_model", "reslice_with_overrides"])
    def test_a_slice_only_door_slices_for_an_empty_bed_and_says_the_record(self, door, tmp_path, monkeypatch):
        ender = _printer("ender3", "ENDER0001")
        # A camera that must not be read: the note takes no frame.
        ender.snapshot_source = "printer"
        ender.get_snapshot = lambda *a, **k: pytest.fail("a slice that starts nothing takes no camera frame")
        _printers(monkeypatch, ender)
        _occupy(ender)
        _never_asked(monkeypatch)
        stl = _cube(tmp_path / "part.stl", off=(-60.0, -60.0, 0.0))
        spy, gcode = _fake_slice(tmp_path)
        extra = {"overrides": {"brim_width": "5"}} if door == "reslice_with_overrides" else {}
        with patch("kiln.slicer.slice_file", spy):
            resp = _slicer_tools()[door](printer_id="ender3", input_path=stl, **extra)

        assert resp["success"] is True, resp
        note = _note_for(ender)
        assert note.startswith("Kiln's record says: The last print, jar v2, is still on the plate (since ")
        # Right after the slicer's own sentence, where the reply is read.
        assert resp["message"].startswith(f"Sliced. {note}"), resp["message"]
        assert resp["plate_note"] == note
        assert resp["plate"]["status"] == "occupied" and resp["plate"]["job"]["file"] == "jar_v2.gcode.3mf"
        # No plan and no price is named, and nothing claims a spot beside the part.
        assert "Kiln Pro" not in resp["message"] and "pricing" not in resp["message"]
        for key in ("placement", "approval_note", "approval_carries", "start", "snapshot_path", "spots"):
            assert key not in resp, key
        # Sliced as for an empty bed: the off-bed part is centered on it.
        sliced = spy.call_args.args[0]
        assert sliced != stl and not sliced.endswith("_placed.stl")
        bbox = compute_mesh_bbox(sliced)
        assert ((bbox["x_min"] + bbox["x_max"]) / 2, (bbox["y_min"] + bbox["y_max"]) / 2) == pytest.approx((120.0, 120.0))

    def test_the_same_record_refuses_a_door_that_goes_on_to_print(self, tmp_path, monkeypatch):
        ender = _printer("ender3", "ENDER0001")
        _printers(monkeypatch, ender)
        _occupy(ender)
        stl = _cube(tmp_path / "part.stl")
        spy, _ = _fake_slice(tmp_path)
        tools = _slicer_tools()
        _never_asked(monkeypatch)
        with patch("kiln.slicer.slice_file", spy):
            sliced = tools["slice_model"](printer_id="ender3", input_path=stl)
        assert sliced["success"] is True and spy.call_count == 1

        monkeypatch.setattr(bridge, "ask", _Bridge((_verdict(ok=False, spots=[]), None)))
        with patch("kiln.slicer.slice_file", spy), \
                patch("kiln.printers.upload_prep.prepare_upload_for_adapter", side_effect=RuntimeError("stop here")):
            printed = tools["slice_and_print"](printer_id="ender3", input_path=stl, skip_validation=True)
        assert printed["success"] is False and printed["error"]["code"] == "PLACEMENT_PLATE_OCCUPIED"
        assert printed["error"]["message"].startswith("The last print, jar v2, is still on the plate (since ")
        assert spy.call_count == 1, "the door that prints slices nothing onto an occupied plate"

    @pytest.mark.parametrize("reason", [sa.Miss("offline"), sa.Miss("signed_out"), sa.Miss("unanswered")])
    def test_offline_or_signed_out_it_still_slices_and_claims_no_check_it_did_not_make(self, tmp_path, monkeypatch, reason):
        ender = _printer("ender3", "ENDER0001")
        _printers(monkeypatch, ender)
        _occupy(ender)
        asked = _Bridge((None, reason))
        monkeypatch.setattr(bridge, "ask", asked)
        spy, _ = _fake_slice(tmp_path)
        with patch("kiln.slicer.slice_file", spy):
            resp = _slicer_tools()["slice_model"](printer_id="ender3", input_path=_cube(tmp_path / "part.stl"))
        assert resp["success"] is True and spy.called
        assert asked.asked == [], "no verdict is asked for, so none can be missing"
        assert "why" not in resp
        said = resp["message"].lower()
        for word in ("server", "offline", "signed", "could not check", "couldn't check"):
            assert word not in said, word

class TestThePrinterTheSliceIsFor:
    """No printer is named and the printer in hand is another model than
    the slice is for: its plate is not this slice's plate."""

    def test_another_models_part_is_not_read_as_this_slices_plate(self, tmp_path, monkeypatch):
        a1 = _printer("bambu_a1", "A1SERIAL01")
        _printers(monkeypatch, a1, saved={"desk": a1})
        _occupy(a1)
        _never_asked(monkeypatch)
        stl = _cube(tmp_path / "part.stl", off=(10.0, 10.0, 0.0))
        spy, _ = _fake_slice(tmp_path)
        with patch("kiln.slicer.slice_file", spy):
            resp = _slicer_tools()["slice_model"](printer_id="ender3", input_path=stl)
        assert resp["success"] is True, resp
        assert spy.call_args.args[0] == stl
        assert resp["message"] == "Sliced", "another printer's part is not said of this slice"
        assert "plate" not in resp
        assert resp["plate_note"] == (
            "Kiln checked no bed for this slice: none of your saved printers is set up as Creality Ender 3 / "
            "Ender 3 Pro. It checks the bed of the printer a print starts on, before the print starts."
        )

    def test_the_one_saved_printer_of_that_model_is_the_plate_read_and_named(self, tmp_path, monkeypatch):
        a1 = _printer("bambu_a1", "A1SERIAL01")
        ender = _printer("Ender 3", "ENDER0001")
        _printers(monkeypatch, a1, saved={"desk": a1, "garage": ender})
        _occupy(a1)
        mark_occupied(ender, PlateJob(file="bracket.gcode", footprint_mm=[90, 90, 160, 160], max_z_mm=12.0, printer_id="ender3"))
        _never_asked(monkeypatch)
        spy, _ = _fake_slice(tmp_path)
        with patch("kiln.slicer.slice_file", spy):
            resp = _slicer_tools()["slice_model"](printer_id="ender3", input_path=_cube(tmp_path / "part.stl", off=(10.0, 10.0, 0.0)))
        assert resp["success"] is True, resp
        note = _note_for(ender, printer="garage")
        assert note.startswith("Kiln's record for your printer `garage` says: The last print, bracket, is still on the plate (since ")
        assert resp["message"] == f"Sliced. {note}" and resp["plate_note"] == note
        assert resp["plate"]["job"]["file"] == "bracket.gcode"
        assert "jar v2" not in resp["message"]

        # That printer's plate cleared: nothing is said of any plate.
        mark_clear(ender, "human")
        spy, _ = _fake_slice(tmp_path)
        with patch("kiln.slicer.slice_file", spy):
            resp = _slicer_tools()["slice_model"](printer_id="ender3", input_path=_cube(tmp_path / "again.stl", off=(10.0, 10.0, 0.0)))
        assert resp["success"] is True and resp["message"] == "Sliced"
        assert "plate_note" not in resp and "plate" not in resp

    def test_a_saved_printer_of_that_model_not_yet_open_is_opened_by_its_name(self, tmp_path, monkeypatch):
        a1 = _printer("bambu_a1", "A1SERIAL01")
        ender = _printer("ender3", "ENDER0001")
        _printers(monkeypatch, a1, saved={"desk": a1, "garage": ender}, not_open=("garage",))
        _occupy(a1)
        mark_occupied(ender, PlateJob(file="bracket.gcode", footprint_mm=[90, 90, 160, 160], max_z_mm=12.0, printer_id="ender3"))
        _never_asked(monkeypatch)
        spy, _ = _fake_slice(tmp_path)
        with patch("kiln.slicer.slice_file", spy):
            resp = _slicer_tools()["slice_model"](printer_id="ender3", input_path=_cube(tmp_path / "part.stl", off=(10.0, 10.0, 0.0)))
        assert resp["plate_note"] == _note_for(ender, printer="garage") and resp["plate"]["job"]["file"] == "bracket.gcode"

    def test_a_name_another_machine_holds_is_never_read_as_the_printer_the_settings_give_it(self, tmp_path, monkeypatch):
        """The settings give the name ``default`` to a printer of the
        slice's model, and this process has the active printer, another
        model, open under that name.  The machine is known by its own
        declared model, so no plate is read: not the active printer's, and
        none is claimed for the printer the settings name."""
        active = _printer("bambu_a1", "A1SERIAL01")
        _printers(monkeypatch, active, saved={"x": active}, settings={"default": "ender3", "x": "bambu_a1"})
        _occupy(active)
        # The printer the settings call "default" holds a part on record too.
        mark_occupied(
            _printer("ender3", "ENDER0001"),
            PlateJob(file="bracket.gcode", footprint_mm=[90, 90, 160, 160], max_z_mm=12.0, printer_id="ender3"),
        )
        _never_asked(monkeypatch)
        spy, _ = _fake_slice(tmp_path)
        with patch("kiln.slicer.slice_file", spy):
            resp = _slicer_tools()["slice_model"](printer_id="ender3", input_path=_cube(tmp_path / "part.stl", off=(10.0, 10.0, 0.0)))
        assert resp["success"] is True, resp
        assert resp["message"] == "Sliced" and "plate" not in resp
        assert resp["plate_note"] == (
            "Kiln checked no bed for this slice: it could not read the bed record of the printer you set up as "
            "Creality Ender 3 / Ender 3 Pro. It checks the bed of the printer a print starts on, before the print starts."
        )

    def test_several_saved_printers_of_that_model_read_no_plate_and_say_so(self, tmp_path, monkeypatch):
        a1 = _printer("bambu_a1", "A1SERIAL01")
        first, second = _printer("ender3", "ENDER0001"), _printer("ender3", "ENDER0002")
        _printers(monkeypatch, a1, saved={"desk": a1, "garage": first, "shed": second})
        for machine in (a1, first, second):
            _occupy(machine)
        _never_asked(monkeypatch)
        spy, _ = _fake_slice(tmp_path)
        with patch("kiln.slicer.slice_file", spy):
            resp = _slicer_tools()["slice_model"](printer_id="ender3", input_path=_cube(tmp_path / "part.stl", off=(10.0, 10.0, 0.0)))
        assert resp["success"] is True, resp
        assert resp["message"] == "Sliced" and "plate" not in resp
        assert resp["plate_note"] == (
            "Kiln checked no bed for this slice: more than one of your saved printers is set up as Creality "
            "Ender 3 / Ender 3 Pro. It checks the bed of the one a print starts on, before the print starts."
        )

    def test_a_printer_named_is_the_plate_read_whatever_its_model(self, tmp_path, monkeypatch):
        a1 = _printer("bambu_a1", "A1SERIAL01")
        _printers(monkeypatch, a1, saved={"desk": a1})
        monkeypatch.setattr("kiln.server._refuse_unknown_printer", lambda *_a, **_k: None)
        _occupy(a1)
        _never_asked(monkeypatch)
        spy, _ = _fake_slice(tmp_path)
        with patch("kiln.slicer.slice_file", spy):
            resp = _slicer_tools()["slice_model"](
                printer_id="ender3", printer_name="desk", input_path=_cube(tmp_path / "part.stl", off=(10.0, 10.0, 0.0)),
            )
        assert resp["success"] is True, resp
        assert resp["plate_note"] == _note_for(a1) and resp["plate"]["job"]["file"] == "jar_v2.gcode.3mf"


class TestTheTerminal:
    def test_kiln_slice_notes_the_record_and_print_after_refuses_on_it(self, tmp_path, monkeypatch):
        from click.testing import CliRunner

        from kiln.cli.main import cli

        ender = _printer("ender3", "ENDER0001")
        _printers(monkeypatch, ender)
        monkeypatch.setattr("kiln.cli.main._get_adapter_from_ctx", lambda ctx: ender)
        monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
        _occupy(ender)
        stl = _cube(tmp_path / "part.stl", off=(100.0, 100.0, 0.0))
        spy, _ = _fake_slice(tmp_path)
        runner = CliRunner()
        note = _note_for(ender)

        _never_asked(monkeypatch)
        with patch("kiln.slicer.slice_file", spy):
            res = runner.invoke(cli, ["slice", stl, "--printer-id", "ender3", "--json"])
            assert res.exit_code == 0, res.output
            data = json.loads(res.output)["data"]
            assert data["message"] == f"Sliced. {note}" and data["plate_note"] == note
            assert data["plate"]["status"] == "occupied" and "placement" not in data
            res = runner.invoke(cli, ["slice", stl, "--printer-id", "ender3"])
            assert res.exit_code == 0, res.output
            assert note in res.output
        assert spy.call_count == 2

        monkeypatch.setattr(bridge, "ask", _Bridge((_verdict(ok=False, spots=[]), None)))
        with patch("kiln.slicer.slice_file", spy):
            res = runner.invoke(cli, ["slice", stl, "--printer-id", "ender3", "--print-after", "--json"])
        assert res.exit_code == 1, res.output
        assert json.loads(res.output)["error"]["code"] == "PLACEMENT_PLATE_OCCUPIED"
        assert spy.call_count == 2, "nothing more is sliced once the command would go on to print"


# ---------------------------------------------------------------------------
# Every door says which it is
# ---------------------------------------------------------------------------

#: Every function that calls the shared slice step, or the terminal's
#: wrapper of it, and what it passes as ``starts_nothing``.  ``True`` only
#: where the call makes a file and nothing in it can go on to a start.
_DOORS = {
    ("plugins/slicer_tools.py", "slice_model"): {"True"},
    ("plugins/slicer_tools.py", "reslice_with_overrides"): {"True"},
    ("plugins/slicer_tools.py", "slice_and_print"): {"False"},
    ("plugins/estimate_tools.py", "_estimate_slice"): {"False"},
    ("plugins/smart_print_tools.py", "retry_print_with_fix"): {"False"},
    ("plugins/generation_ai_tools.py", "generate_and_print"): {"False"},
    ("pipelines.py", "_slice_step"): {"False"},
    ("design_reasoning.py", "design_to_gcode"): {"True"},
    ("design_rebuild.py", "slice_stl"): {"True"},
    ("cli/main.py", "_cli_placed_slice"): {"starts_nothing"},
    ("cli/main.py", "slice"): {"not print_after"},
    ("cli/main.py", "generate_and_print_cmd"): {"False"},
}
_SHARED_STEP_NAMES = frozenset({"_placed_slice", "_cli_placed_slice"})


def _calls_of_the_shared_step() -> dict[tuple[str, str], list[str | None]]:
    """``{(file, innermost function): [what each call passes as
    starts_nothing, or None when it states nothing]}``, read from the source."""
    import kiln

    root = Path(kiln.__file__).parent
    found: dict[tuple[str, str], list[str | None]] = {}

    def walk(node: ast.AST, rel: str, inside: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else inside
            if isinstance(child, ast.Call):
                target = child.func
                called = target.id if isinstance(target, ast.Name) else target.attr if isinstance(target, ast.Attribute) else ""
                if called in _SHARED_STEP_NAMES:
                    stated = next((ast.unparse(kw.value) for kw in child.keywords if kw.arg == "starts_nothing"), None)
                    found.setdefault((rel, inside), []).append(stated)
            walk(child, rel, name)

    for py in sorted(root.rglob("*.py")):
        try:
            tree = ast.parse(py.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        walk(tree, py.relative_to(root).as_posix(), "")
    return found


class TestEveryDoorSaysWhichItIs:
    def test_every_call_of_the_shared_step_states_whether_it_starts_nothing(self):
        calls = _calls_of_the_shared_step()
        silent = sorted(f"{rel}:{name}" for (rel, name), stated in calls.items() if None in stated)
        assert not silent, (
            f"these call the shared slice step without saying starts_nothing: {silent}.  A door that only makes "
            "a file passes True; a door whose call can go on to start a print passes False."
        )
        assert sum(len(stated) for stated in calls.values()) >= 14, "the walk does not see the calls it is about"

    def test_only_the_doors_that_make_a_file_and_stop_pass_true(self):
        calls = {door: set(stated) for door, stated in _calls_of_the_shared_step().items()}
        assert calls == _DOORS, (
            "the doors of the shared slice step changed.  A new one is listed here with what it passes, and "
            "True only when nothing in its call can go on to a start."
        )
