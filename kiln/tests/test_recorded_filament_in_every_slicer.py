"""The kept version's filament reaches every slicer installed here.

Each slicer on this computer slices a cube through the print door and
through the make-and-print door, and the file it writes is read for the
filament it was sliced as.  A slicer that is not installed is skipped.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from kiln import recorded_version as recorded
from kiln import slicer as slicer_module
from kiln.history_vault import HistoryVault
from tests.test_plate_placement_doors import _cube, _machine
from tests.test_recorded_filament_at_the_doors import _keep, print_door  # noqa: F401
from tests.test_watchdog_attached_to_every_print import _plugin_tools

GOAL = "goal-bracket"


def _slicers() -> list[Any]:
    found = []
    for path in slicer_module.installed_slicer_paths():
        name = slicer_module.slicer_name(path)
        found.append(pytest.param(path, id=name))
    return found or [pytest.param("", id="none", marks=pytest.mark.skip(reason="no slicer installed"))]


def _sliced_as(path: str | None) -> str:
    if not path or not os.path.exists(path):
        return ""
    found = re.search(r"^; filament_type = (.*)$", Path(path).read_text(errors="ignore"), re.M)
    return found.group(1).strip() if found else ""


@pytest.fixture(params=_slicers())
def only_slicer(request, monkeypatch):
    """This run sees one slicer, the one named."""
    monkeypatch.setattr(slicer_module, "installed_slicer_paths", lambda: [request.param])
    return request.param


def test_the_print_door_slices_in_the_kept_versions_filament(only_slicer, print_door):
    _keep("v1", "petg")
    reply, _written = print_door(version_id="v1")
    assert reply["success"] is True, reply
    assert _sliced_as(reply["slice"]["output_path"]) == "PETG"
    assert reply[recorded.REPLY_KEY]["source"] == "version_record"

    plain, _written = print_door()
    assert _sliced_as(plain["slice"]["output_path"]) == "PLA"
    assert recorded.REPLY_KEY not in plain

    named, _written = print_door(version_id="v1", material="ABS")
    assert _sliced_as(named["slice"]["output_path"]) == "ABS"
    assert named[recorded.REPLY_KEY]["source"] == "stated"


def _keep_for_goal(version_id: str, material: str) -> None:
    recipe: dict[str, Any] = {
        "design_id": "bracket", "stl_path": "bracket.stl", "brief_id": GOAL,
        "provenance": {"material": material},
    }
    vault = HistoryVault()
    try:
        vault._put_version("bracket", {"version_id": version_id, "created_at": 1.0}, recipe)
        vault._conn.commit()
    finally:
        vault.close()


@pytest.fixture()
def make_and_print(tmp_path, monkeypatch):
    """The real ``generate_and_print`` with a real slice: the maker hands
    back a cube, and the printer takes the upload."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("KILN_HOME", str(tmp_path / "kiln-home"))
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.delenv("KILN_HOSTED_MULTITENANT", raising=False)
    monkeypatch.setitem(sys.modules, "kiln_pro", None)
    import kiln.server as srv
    from kiln.generation.base import GenerationJob, GenerationResult, GenerationStatus
    from kiln.plugins import generation_ai_tools

    stl = _cube(tmp_path / "part.stl", off=(100.0, 100.0, 0.0))
    machine = _machine()
    machine.start_print = lambda *a, **k: SimpleNamespace(
        success=True, message="started", to_dict=lambda: {"success": True})

    class _Maker:
        display_name = "bench maker"

        def generate(self, prompt: str, format: str = "stl", style: str | None = None):
            return GenerationJob(id="job-1", provider="bench", prompt=prompt, status=GenerationStatus.SUCCEEDED)

        def download_result(self, job_id: str) -> GenerationResult:
            return GenerationResult(
                job_id=job_id, provider="bench", local_path=str(stl), format="stl",
                file_size_bytes=Path(stl).stat().st_size, prompt="a part")

    monkeypatch.setattr(srv, "_check_auth", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "_pro_api_call", lambda tool, **kw: {"status": "error", "error": "no network in tests"})
    monkeypatch.setattr(srv, "_resolve_adapter", lambda *_a, **_k: machine)
    monkeypatch.setattr(srv, "_emergency_latch_error", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "preflight_check", lambda *_a, **_k: {"ready": True})
    monkeypatch.setattr(srv, "_get_heater_watchdog", lambda *_a, **_k: MagicMock())
    monkeypatch.setattr(srv, "_audit", lambda *_a, **_k: None)
    monkeypatch.setattr(srv, "_get_generation_provider", lambda provider="meshy": _Maker())
    monkeypatch.setattr(
        "kiln.plugins.validation_pipeline_tools.run_full_validation_pipeline",
        lambda path, **kwargs: {"ready_to_print": True, "validated_path": str(stl)},
    )
    real_slice = slicer_module.slice_file
    sliced: list[Any] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        result = real_slice(*args, **kwargs)
        sliced.append(result)
        return result

    monkeypatch.setattr("kiln.slicer.slice_file", spy)
    door = _plugin_tools(generation_ai_tools)["generate_and_print"]

    def run(**kwargs: Any) -> tuple[dict[str, Any], str]:
        sliced.clear()
        reply = door(prompt="a part", provider="bench", printer_id="ender3", **kwargs)
        return reply, _sliced_as(getattr(sliced[-1], "output_path", None) if sliced else None)

    return run


def test_make_and_print_slices_in_the_filament_the_goals_part_was_saved_as(only_slicer, make_and_print):
    _keep_for_goal("v1", "petg")
    reply, sliced_as = make_and_print(goal_id=GOAL)
    assert reply["success"] is True, reply
    assert sliced_as == "PETG"
    used = reply[recorded.REPLY_KEY]
    assert (used["material"], used["source"]) == ("petg", "version_record")

    plain, sliced_as = make_and_print()
    assert plain["success"] is True and sliced_as == "PLA"
    assert recorded.REPLY_KEY not in plain

    named, sliced_as = make_and_print(goal_id=GOAL, material="ABS")
    assert sliced_as == "ABS"
    assert named[recorded.REPLY_KEY]["source"] == "stated"
