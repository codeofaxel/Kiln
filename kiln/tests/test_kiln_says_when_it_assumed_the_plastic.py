"""A door that works in PLA because nobody named a plastic says so.

One test per place: called with no plastic the reply says Kiln assumed PLA,
and called with one it says nothing about it and works in that plastic.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest import mock

import pytest
from click.testing import CliRunner

from kiln import server
from tests import test_decorate_surface_reports_treatment as decorating
from tests import test_smart_print_plugins as estimating
from tests.test_assembly_tools import _register_assembly_tools
from tests.test_decorate_surface_provenance import _write_recipe

SAID = {"material": "PLA", "source": "assumed", "sentence": "No plastic was named, so Kiln assumed PLA."}

dummy_stl = decorating.dummy_stl
logo_png = decorating.logo_png


def _fn(tool):
    return getattr(tool, "fn", tool)


@pytest.fixture(autouse=True)
def _allowed():
    with mock.patch("kiln.server._check_auth", return_value=None):
        yield


# -- an assembly's parts ----------------------------------------------------


@pytest.fixture(scope="module")
def assembly_tools():
    return _register_assembly_tools()


EMPTY = {"name": "box", "assembly_id": "asm-1", "parts": [], "interfaces": []}


def _part(tools, part_id: str, onto=EMPTY, **named):
    return tools["add_assembly_part"](onto, part_id=part_id, file_path=f"{part_id}.stl", **named)


def test_adding_a_part_says_which_plastic_kiln_assumed(assembly_tools):
    unnamed = _part(assembly_tools, "lid")
    assert unnamed["plastic"] == SAID
    assert unnamed["data"]["parts"][0]["material"] == "", "nobody named one, and the record says so"

    stated = _part(assembly_tools, "lid", material="PETG")
    assert "plastic" not in stated
    assert stated["data"]["parts"][0]["material"] == "PETG"


def test_a_saved_part_with_no_plastic_is_not_read_as_pla_somebody_chose(assembly_tools):
    from kiln.assembly import Assembly

    saved = _part(assembly_tools, "base", _part(assembly_tools, "lid")["data"], material="PETG")["data"]
    del saved["parts"][0]["material"]
    assert [p.material for p in Assembly.from_dict(saved).parts] == ["", "PETG"]


def test_checking_an_assembly_names_the_parts_whose_plastic_kiln_assumed(assembly_tools, tmp_path):
    from tests.test_assembly import _write_box_stl

    paths = {}
    for i, part_id in enumerate(("clip", "body")):
        paths[part_id] = str(tmp_path / f"{part_id}.stl")
        _write_box_stl(paths[part_id], 10, 10, 10, offset_x=i * 10.3)
    joint = {"part_a_id": "clip", "part_b_id": "body", "joint_type": "snap_fit", "clearance_mm": 0.3}

    def _checked(**clip):
        parts = [{"part_id": p, "file_path": paths[p], "position_mm": [0, 0, 0], "rotation_deg": [0, 0, 0],
                  **({"material": "PETG"} if p == "body" else clip)} for p in ("clip", "body")]
        return assembly_tools["validate_assembly"]({**EMPTY, "parts": parts, "interfaces": [joint]})

    unnamed = _checked()
    assert unnamed["plastic"]["sentence"] == "No plastic was named for clip, so Kiln assumed PLA."
    assert "(PLA) is brittle" in json.dumps(unnamed["data"]), "judged in the plastic it says it assumed"
    stated = _checked(material="PETG")
    assert "plastic" not in stated and "is brittle" not in json.dumps(stated["data"])


# -- the estimate -----------------------------------------------------------


def _estimate(**named):
    from kiln.plugins.estimate_tools import plugin

    made, tools, seen = estimating.TestSliceAndEstimate(), estimating._MockMCP(), {}
    plugin.register(tools)

    def _slice(*_a, **kw):
        seen.update(kw)
        return made._make_slice_result()

    with (
        mock.patch("kiln.server._resolve_slice_profile_context", return_value=(None, None)),
        mock.patch("kiln.slicer.slice_file", side_effect=_slice),
        mock.patch("kiln.gcode_metadata.extract_metadata", return_value=made._make_meta()),
        mock.patch("os.path.isfile", return_value=True),
        mock.patch("kiln.printability.analyze_printability", side_effect=Exception("skip")),
    ):
        return tools.tools["slice_and_estimate"](input_path="/tmp/cube.stl", **named), seen


def test_an_estimate_says_which_plastic_kiln_assumed():
    unnamed, sliced_in = _estimate()
    assert unnamed["success"] is True and unnamed["plastic"] == SAID
    assert unnamed["estimate"]["material"] == "PLA" == sliced_in["material"], "the same figures as before"
    stated, sliced_in = _estimate(material="PETG")
    assert "plastic" not in stated and sliced_in["material"] == "PETG"


# -- decorating -------------------------------------------------------------


def _decorated(monkeypatch, tmp_path, stl, logo, **named):
    decorating._stub_after_content_prep(monkeypatch, tmp_path)
    monkeypatch.setenv("KILN_STAGE_PREVIEW", "0")
    from kiln.tool_results import unwrap_tool_result

    reply = unwrap_tool_result(_fn(server.decorate_surface)(model_path=stl, content=logo, **named))
    assert reply.get("status") == "success" or reply.get("success") is True, reply
    return reply


def test_a_decoration_says_which_plastic_kiln_assumed(monkeypatch, tmp_path, dummy_stl, logo_png):
    assert _decorated(monkeypatch, tmp_path, dummy_stl, logo_png)["plastic"] == SAID
    stated = _decorated(monkeypatch, tmp_path, dummy_stl, logo_png, material="PETG")
    assert "plastic" not in stated and stated["decoration"]["material"] == "PETG"


@pytest.mark.parametrize("recipe", [{"parameters": {"material": "PETG"}},
                                    {"parameters": {}, "provenance": {"material": "PETG"}}])
def test_a_decoration_takes_the_parts_recorded_plastic_only_when_none_was_named(
    monkeypatch, tmp_path, dummy_stl, logo_png, recipe,
):
    _write_recipe(str(tmp_path), **recipe)
    recorded = _decorated(monkeypatch, tmp_path, dummy_stl, logo_png)
    assert "plastic" not in recorded, "it is on record, not assumed"
    assert recorded["decoration"]["material"] == "PETG"
    assert recorded["provenance"]["material_source"] == "recipe"
    said_pla = _decorated(monkeypatch, tmp_path, dummy_stl, logo_png, material="PLA")
    assert said_pla["decoration"]["material"] == "PLA", "the person's word, kept"


def test_a_saved_look_hands_on_no_plastic_nobody_named(dummy_stl):
    from kiln.decoration.apply import apply_decoration_spec

    asked: list = []

    def _carve(**kw):
        asked.append(kw["material"])
        return {"success": True}

    with mock.patch("kiln.server.decorate_surface", side_effect=_carve):
        for named in ({}, {"material": "PETG"}):
            apply_decoration_spec(host_mesh_path=dummy_stl, pattern_family="text_deboss", content="text:HI", **named)
    assert asked == [None, "PETG"]


# -- copies in several colors ----------------------------------------------


AMS = {"success": True, "units": [{"unit_id": 0, "trays": [
    {"slot": 0, "tray_type": "PLA", "tray_color": "FF0000FF"},
    {"slot": 1, "tray_type": "PLA", "tray_color": "00FF00FF"},
]}]}
PETG_ONLY = {"success": True, "units": [{"unit_id": 0, "trays": [
    {"slot": 0, "tray_type": "PETG", "tray_color": "FF0000FF"},
    {"slot": 1, "tray_type": "PETG", "tray_color": "00FF00FF"},
]}]}


def _copies(tmp_path, ams, **named):
    from tests.test_assembly import _write_box_stl

    model = str(tmp_path / "cube.stl")
    _write_box_stl(model, 10, 10, 10)
    with (
        mock.patch("kiln.server._preview_gate_error", return_value=None),
        mock.patch("kiln.server._refuse_undriven_multi_material", return_value=None),
        mock.patch("kiln.server.ams_status", return_value=ams),
        mock.patch("kiln.server.run_reslice_and_print", return_value={"success": True}) as printed,
    ):
        return _fn(server.multi_color_copies)(model_path=model, **named), printed


def test_copies_say_which_plastic_kiln_assumed(tmp_path):
    unnamed, printed = _copies(tmp_path, AMS)
    assert unnamed["success"] is True, unnamed
    assert unnamed["plastic"] == SAID and printed.call_args.kwargs["material"] == "PLA"
    stated, _ = _copies(tmp_path, AMS, material="PLA")
    assert "plastic" not in stated


def test_copies_refused_for_want_of_pla_say_nobody_named_it(tmp_path):
    unnamed, _ = _copies(tmp_path, PETG_ONLY)
    assert unnamed["error"]["code"] == "NO_MATERIAL"
    assert unnamed["error"]["message"].endswith(SAID["sentence"])
    stated, _ = _copies(tmp_path, PETG_ONLY, material="PLA")
    assert stated["error"]["code"] == "NO_MATERIAL" and "assumed" not in stated["error"]["message"]


# -- records and settings saved with no plastic -----------------------------


@pytest.mark.parametrize("saved", [{}, {"material": None}])
def test_an_adaptive_plan_with_no_plastic_is_not_called_pla(saved):
    from kiln.plugins.adaptive_slicing_tools import export_adaptive_slicer_config

    plan = {"plan_id": "p", "total_layers": 1, "layer_heights": [0.2], "layer_regions": [[]],
            "layer_speeds": [1.0], "layer_cooling": [50], "total_height_mm": 0.2}
    notes = json.dumps(export_adaptive_slicer_config({**plan, **saved}, slicer="prusaslicer"))
    assert "Material: not named" in notes and "PLA" not in notes
    assert "Material: PETG" in json.dumps(
        export_adaptive_slicer_config({**plan, "material": "PETG"}, slicer="prusaslicer"))


def test_the_time_an_adaptive_plan_saves_does_not_name_a_plastic():
    from kiln import adaptive_slicer
    from kiln.plugins.adaptive_slicing_tools import estimate_adaptive_time_savings

    with mock.patch.object(adaptive_slicer.AdaptiveSlicer, "estimate_time_savings", return_value={}) as asked:
        assert estimate_adaptive_time_savings({"layer_heights": [0.2]})["success"] is True
    assert asked.call_args.args[0].material == ""


def test_an_order_saved_with_no_plastic_is_not_called_pla(monkeypatch):
    from kiln import print_service

    row = {"id": "o1", "status": "received", "created_at": 1.0, "updated_at": 1.0}
    held = SimpleNamespace(execute=lambda *_a, **_k: SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [row]))
    monkeypatch.setattr("kiln.persistence.get_db", lambda: SimpleNamespace(_conn=held, conn=held))
    monkeypatch.setattr(print_service, "get_db", lambda: SimpleNamespace(_conn=held, conn=held), raising=False)
    assert print_service.get_order_status("o1").material == ""
    assert [o.material for o in print_service.list_orders()] == [""]


# -- the folder watcher -----------------------------------------------------


def _watcher(tmp_path, *args):
    from kiln.cli.main import cli

    said = CliRunner().invoke(cli, ["ingest", *args], catch_exceptions=False)
    assert said.exit_code == 0, said.output
    return said.output


def test_the_folder_watcher_says_which_plastic_kiln_assumed(tmp_path, monkeypatch):
    from kiln.cli import main

    watched, config = tmp_path / "in", str(tmp_path / "service.json")
    watched.mkdir()
    started: list = []
    monkeypatch.setattr(main.run_program, "Popen", lambda cmd, **_kw: (
        started.append(cmd), SimpleNamespace(pid=4242, returncode=None, poll=lambda: None))[1])
    monkeypatch.setattr(main.time, "sleep", lambda _s: None)

    for named, line in ((), True), (("--material", "PETG"), False):
        _watcher(tmp_path, "service", "install", "--dir", str(watched), "--auto-queue", "--force",
                 "--config-path", config, *named)
        said = _watcher(tmp_path, "service", "start", "--config-path", config)
        assert (SAID["sentence"] in said) is line, said
        assert started[-1][-2:] == ["--material", "PETG"] if named else "--material" not in started[-1]
        (tmp_path / "service.pid").unlink()

    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")  # nobody is at this terminal
    monkeypatch.setattr(main, "_load_fleet_adapters", lambda **_kw: ({"one": object()}, []))
    watch = ("watch", "--dir", str(watched), "--auto-queue", "--once")
    assert SAID["sentence"] in _watcher(tmp_path, *watch)
    assert SAID["sentence"] not in _watcher(tmp_path, *watch, "--material", "PLA")
    assert json.loads(_watcher(tmp_path, *watch, "--json"))["data"]["plastic"] == SAID
    assert SAID["sentence"] not in _watcher(tmp_path, "watch", "--dir", str(watched), "--once"), "it only looks"
