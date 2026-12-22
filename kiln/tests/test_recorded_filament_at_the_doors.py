"""A kept version's filament reaches the slicer, and the reply says which was used.

The print door is run for real: PrusaSlicer slices a cube, and the file it
writes is read for the filament it was sliced as and the temperature it
prints at.  A reply that names a filament the slicer never used would be
worse than no reply, so every case reads both.

The fleet route is run through its registered tool with the served plan
stood in, and what it sends is read.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from kiln import recorded_version as recorded
from kiln.history_vault import HistoryVault
from tests.test_plate_placement_doors import _cube, _machine, _slicer_tools


def _have_prusaslicer() -> bool:
    try:
        from kiln.slicer import find_slicer, slicer_cli_family

        return slicer_cli_family(find_slicer()) == "prusa"
    except Exception:  # noqa: BLE001 -- no slicer is no slicer
        return False


needs_slicer = pytest.mark.skipif(not _have_prusaslicer(), reason="PrusaSlicer not installed")


def _keep(version_id: str, material: str = "", *, parts: Any = None, created_at: float = 1.0) -> str:
    recipe: dict[str, Any] = {"design_id": "bracket", "stl_path": "bracket.stl"}
    if material:
        recipe["provenance"] = {"material": material}
    if parts:
        recipe["parts"] = parts
    vault = HistoryVault()
    try:
        vault._put_version("bracket", {"version_id": version_id, "created_at": created_at}, recipe)
        vault._conn.commit()
    finally:
        vault.close()
    return version_id


@pytest.fixture()
def print_door(tmp_path, monkeypatch):
    """The real ``slice_and_print`` with a real slice, in a home of its own,
    on a printer that takes the upload and the start."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    import kiln.server as srv
    from kiln import slicer as slicer_module

    machine = _machine()
    machine.start_print = lambda *a, **k: SimpleNamespace(success=True, message="started", to_dict=lambda: {"success": True})
    monkeypatch.setattr(srv, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "_pro_api_call", lambda tool, **kw: {"status": "error", "error": "no network in tests"})
    monkeypatch.setattr(srv, "_resolve_adapter", lambda *_a, **_k: machine)
    monkeypatch.setattr(srv, "_emergency_latch_error", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "preflight_check", lambda *_a, **_k: {"ready": True})
    monkeypatch.setattr(srv, "_get_heater_watchdog", lambda *_a, **_k: MagicMock())
    monkeypatch.setattr(srv, "_audit", lambda *_a, **_k: None)
    real_slice = slicer_module.slice_file
    sliced: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        result = real_slice(*args, **kwargs)
        sliced.append(result)
        return result

    def run(*, loaded: str | None = None, **kwargs: Any) -> tuple[dict[str, Any], dict[str, str]]:
        sliced.clear()
        stl = _cube(tmp_path / "part.stl", off=(100.0, 100.0, 0.0))
        with patch("kiln.slicer.slice_file", spy), \
                patch("kiln.plugins.slicer_tools._loaded_material_for", lambda _p, named: None if named else loaded):
            reply = _slicer_tools()["slice_and_print"](
                input_path=stl, printer_id="ender3", skip_validation=True, **kwargs)
        written: dict[str, str] = {}
        path = getattr(sliced[-1], "output_path", None) if sliced else None
        if path and os.path.exists(path):
            text = Path(path).read_text(errors="ignore")
            for key in ("filament_type", "temperature"):
                found = re.search(rf"^; {key} = (.*)$", text, re.M)
                if found:
                    written[key] = found.group(1).strip()
        return reply, written

    return run


@needs_slicer
def test_with_none_named_the_file_is_sliced_in_the_kept_versions_filament(print_door):
    """Fails without the hand-over to the slicer: the reply said PETG and the
    file was sliced as PLA at 210."""
    _keep("v1", "petg")
    reply, written = print_door(version_id="v1")
    assert reply["success"] is True
    assert written["filament_type"] == "PETG"
    # Hotter than the same part with nothing on record, which slices as PLA.
    _plain, as_pla = print_door()
    assert as_pla["filament_type"] == "PLA" and float(written["temperature"]) > float(as_pla["temperature"])
    assert reply["slice"]["filament"]["material"] == "PETG"
    used = reply[recorded.REPLY_KEY]
    assert (used["material"], used["source"]) == ("petg", "version_record")
    assert "No filament was named, so this used PETG" in used["sentence"]


@needs_slicer
def test_a_loaded_spool_outranks_the_record_and_the_reply_says_both(print_door):
    _keep("v1", "petg")
    reply, written = print_door(version_id="v1", loaded="PLA")
    assert written["filament_type"] == "PLA"
    used = reply[recorded.REPLY_KEY]
    assert used["source"] == "loaded_spool"
    assert used["sentence"].endswith("the spool the printer reports loaded. This version was saved as PETG.")


@needs_slicer
def test_the_filament_named_wins_over_the_record_and_the_spool(print_door):
    _keep("v1", "petg")
    reply, written = print_door(version_id="v1", material="ABS", loaded="PLA")
    assert written["filament_type"] == "ABS"
    assert reply[recorded.REPLY_KEY]["sentence"] == "This used ABS, as you said. This version was saved as PETG."
    same, written = print_door(version_id="v1", material="PETG")
    assert written["filament_type"] == "PETG" and recorded.REPLY_KEY not in same


@needs_slicer
@pytest.mark.parametrize("named", [{}, {"version_id": "nobody-has-this"}, {"version_id": "several"}, {"version_id": "blank"}])
def test_with_no_filament_on_record_the_slice_is_what_it_always_was(print_door, named):
    """No version, a version this computer does not keep, a version in
    several parts, a version saved with no filament: PLA, and nothing said."""
    _keep("several", "petg", parts=[{"name": "base"}, {"name": "lid"}])
    _keep("blank")
    reply, written = print_door(**named)
    assert reply["success"] is True and written["filament_type"] == "PLA"
    assert recorded.REPLY_KEY not in reply


@needs_slicer
def test_a_record_spelled_loosely_is_still_read(print_door):
    _keep("v1", "  PeTg  ")
    _reply, written = print_door(version_id="v1")
    assert written["filament_type"] == "PETG"


def test_a_refusal_over_a_filament_nobody_named_says_where_it_came_from(print_door, tmp_path):
    """A version saved in a filament this slice cannot be set for is refused
    as it would be when named, and the reply says the filament came from the
    record, so the person is not told off for a word they never said."""
    from kiln.slicer import SlicerError

    _keep("v1", "peek")
    with patch("kiln.slicer.slice_file", side_effect=SlicerError("this slice cannot be set for PEEK")):
        reply = _slicer_tools()["slice_and_print"](
            input_path=_cube(tmp_path / "refused.stl", off=(100.0, 100.0, 0.0)), printer_id="ender3",
            skip_validation=True, version_id="v1")
    assert reply["success"] is False
    used = reply[recorded.REPLY_KEY]
    assert (used["material"], used["source"]) == ("peek", "version_record")
    assert "this version was saved as that" in used["sentence"]


def test_the_fleet_route_is_for_the_filament_named_and_says_what_the_version_was_saved_as(tmp_path, monkeypatch):
    from tests.test_route_print_job_plain_install import PLAN, _FakeMCP, _gcode, _Registry
    from tests.test_route_print_job_plain_install import _machine as _fleet_machine

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    import kiln.server as srv
    from kiln.plugins import fleet_tools
    from kiln.queue import PrintQueue

    monkeypatch.setattr(srv, "_check_auth", lambda scope: None)
    monkeypatch.setattr(srv, "requires_tier", lambda tier: (lambda fn: fn), raising=False)
    monkeypatch.setattr(srv, "_get_queue", lambda: PrintQueue())
    monkeypatch.setitem(sys.modules, "kiln.job_router", None)
    monkeypatch.setitem(sys.modules, "kiln.placement_fleet", None)
    registry = _Registry({"a": _fleet_machine("a"), "b": _fleet_machine("b")})
    monkeypatch.setattr(srv, "_get_registry", lambda: registry)
    monkeypatch.setattr(srv, "_registry", registry, raising=False)
    sent: list[dict[str, Any]] = []

    def served(tool, _timeout=None, _asked_by_user=True, **kw):
        sent.append({"tool": tool, **kw})
        return dict(PLAN)

    monkeypatch.setattr(srv, "_pro_api_call", served)
    mcp = _FakeMCP()
    fleet_tools._FleetToolsPlugin().register(mcp)
    route = mcp.tools["route_print_job"]
    _keep("v1", "pla")
    job = _gcode(tmp_path / "job.gcode")

    reply = route(file_path=job, material="PETG", version_id="v1")
    assert reply["success"] is True and sent[-1]["material"] == "PETG"
    assert reply[recorded.REPLY_KEY]["sentence"] == "This used PETG, as you said. This version was saved as PLA."
    same = route(file_path=job, material="PLA", version_id="v1")
    assert sent[-1]["material"] == "PLA" and recorded.REPLY_KEY not in same
    plain = route(file_path=job, material="PETG")
    assert sent[-1]["material"] == "PETG" and recorded.REPLY_KEY not in plain


def test_a_pipeline_hands_the_slicer_the_kept_versions_filament(tmp_path, monkeypatch):
    """The step every print pipeline slices through, up to the slicer's door."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    from kiln import pipelines

    _keep("v1", "petg")
    handed: list[Any] = []

    def slicer_door(_path: str, **kwargs: Any) -> Any:
        handed.append(kwargs.get("material"))
        return SimpleNamespace(message="sliced", output_path="part.gcode", slicer="stand-in"), None, {"placement": None}

    monkeypatch.setattr("kiln.plugins.slicer_tools._placed_slice", slicer_door)
    stl = _cube(tmp_path / "part.stl", off=(100.0, 100.0, 0.0))

    def slice_step(**kwargs: Any) -> Any:
        step, _gcode = pipelines._slice_step(
            model_path=stl, step_start=0.0, effective_pid="ender3", printer_name=None, placement=None, profile=None,
            adapter=None, **kwargs)
        assert step.success is True, step.message
        return step

    kept = slice_step(identity={"version_id": "v1"}, material=None)
    assert handed == ["petg"]
    assert kept.data[recorded.REPLY_KEY]["source"] == "version_record"
    slice_step(identity={"version_id": "v1"}, material="ABS")
    slice_step(identity=None, material=None)
    assert handed == ["petg", "ABS", None]
