"""A print started from the terminal says that Kiln is not watching it, and where to watch it.

Covers the three CLI doors that start a print and then exit: ``kiln print``,
``kiln slice --print-after`` and ``kiln generate-and-print --auto-print``.
Its text tells a person the command that watches it and the web monitor, and
names no tool; the ``monitor`` block in its JSON names ``monitor_print`` and
``watch_print`` for an agent too.  A start the printer refused says none of it.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from kiln.cli.main import cli
from kiln.cli_command import kiln_command
from kiln.local_monitor import WEB_MONITOR_URL
from kiln.printers.base import (
    JobProgress,
    PrinterState,
    PrinterStatus,
    PrintResult,
    UploadResult,
)

UNCONFIRMED = (
    "Print command accepted for donut.gcode.3mf. Printer is preparing (state: prepare). "
    "Use `printer_status` to monitor — print has not yet confirmed running."
)


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def adapter():
    a = MagicMock()
    a.name = "mock"
    a.get_state.return_value = PrinterState(
        state=PrinterStatus.IDLE, connected=True,
        tool_temp_actual=22.0, tool_temp_target=0.0, bed_temp_actual=21.0, bed_temp_target=0.0,
    )
    a.get_job.return_value = JobProgress(
        file_name=None, completion=None, print_time_seconds=None, print_time_left_seconds=None,
    )
    a.upload_file.return_value = UploadResult(success=True, message="Uploaded", file_name="donut.gcode")
    a.start_print.return_value = PrintResult(success=True, message=UNCONFIRMED)
    return a


@pytest.fixture
def door(monkeypatch, adapter):
    monkeypatch.setenv("KILN_SKIP_PREVIEW_GATE", "1")
    monkeypatch.setenv("KILN_EMERGENCY_PERSIST", "0")
    monkeypatch.setattr("kiln.cli.main._make_adapter", lambda cfg: adapter)
    monkeypatch.setattr(
        "kiln.cli.main.load_printer_config",
        lambda *_a, **_k: {"type": "moonraker", "host": "http://t.local", "timeout": 1, "retries": 0},
    )
    monkeypatch.setattr("kiln.cli.main.validate_printer_config", lambda cfg: (True, None))
    return adapter


def _flat(output: str) -> str:
    return " ".join(output.replace("│", " ").split())


def _assert_names_the_monitor(text: str, *, printer: str | None = None) -> None:
    assert "Kiln is not watching this print" in text, text
    if printer is None:
        assert "`monitor_print()`" in text and "`watch_print()`" in text, text
        assert "`kiln monitor`" in text, text
    else:
        assert f'`monitor_print(printer_name="{printer}")`' in text, text
        assert f'`watch_print(printer_name="{printer}")`' in text, text
        assert f"`kiln --printer {printer} monitor`" in text, text
    assert "report the print's progress in that report's format" in text, text
    assert "await_print_completion" in text and "every 10 minutes or every 10% of the print" in text, text
    assert WEB_MONITOR_URL in text, text


def _assert_says_how_to_watch(text: str, *, printer: str | None = None) -> None:
    """What a person at the terminal reads: a command that runs here, and no tool names."""
    assert "Kiln is not watching this print" in text and WEB_MONITOR_URL in text, text
    watch = kiln_command("monitor") if printer is None else f"{kiln_command('--printer', printer)} monitor"
    assert f"run `{watch}`" in text and "AI app" in text, text
    for tool in ("monitor_print", "watch_print", "await_print_completion"):
        assert tool not in text, text


def _assert_monitor_block(block: dict, *, printer: str | None = None) -> None:
    assert block["watched_by_kiln"] is False
    assert block["tools"] == ["monitor_print", "watch_print", "await_print_completion"]
    assert block["printer_name"] == printer
    assert block["command"] == ("kiln monitor" if printer is None else f"kiln --printer {printer} monitor")
    assert block["web"] == WEB_MONITOR_URL
    _assert_names_the_monitor(block["note"], printer=printer)


class TestKilnPrint:
    def test_text_names_the_monitor_and_keeps_the_unconfirmed_start(self, runner, door):
        result = runner.invoke(cli, ["print", "donut.gcode.3mf"])
        assert result.exit_code == 0, result.output
        said = _flat(result.output)
        assert "print has not yet confirmed running" in said
        _assert_says_how_to_watch(said)

    def test_json_carries_the_monitor_block(self, runner, door):
        result = runner.invoke(cli, ["print", "donut.gcode.3mf", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)["data"]
        assert data["message"] == UNCONFIRMED
        _assert_monitor_block(data["monitor"])

    def test_a_named_printer_is_named_in_every_way_to_watch(self, runner, door):
        with patch("kiln.cli.config.configured_printer_name", return_value="garage"):
            text = runner.invoke(cli, ["--printer", "garage", "print", "donut.gcode.3mf"])
            js = runner.invoke(cli, ["--printer", "garage", "print", "donut.gcode.3mf", "--json"])
        assert text.exit_code == 0 and js.exit_code == 0, text.output + js.output
        _assert_says_how_to_watch(_flat(text.output), printer="garage")
        _assert_monitor_block(json.loads(js.output)["data"]["monitor"], printer="garage")

    def test_a_refused_start_says_nothing_about_watching(self, runner, door):
        door.start_print.return_value = PrintResult(success=False, message="The printer did not start donut.gcode.3mf.")
        text = runner.invoke(cli, ["print", "donut.gcode.3mf"])
        js = runner.invoke(cli, ["print", "donut.gcode.3mf", "--json"])
        assert "not watching" not in text.output and "monitor_print" not in text.output
        assert "monitor" not in json.loads(js.output)["data"]


class TestKilnSlicePrintAfter:
    def test_json_carries_the_monitor_block_on_the_print(self, runner, door, tmp_path):
        import trimesh

        stl = tmp_path / "donut.stl"
        box = trimesh.creation.box(extents=(20, 20, 20))
        box.apply_translation((0, 0, 10))
        box.export(str(stl))
        gcode = tmp_path / "donut.gcode"
        gcode.write_text("G28\n")
        sliced = MagicMock(message="Sliced", output_path=str(gcode))
        sliced.to_dict.return_value = {"output_path": str(gcode)}
        with patch("kiln.slicer.slice_file", return_value=sliced):
            result = runner.invoke(cli, ["slice", str(stl), "--print-after", "--json"])
        assert result.exit_code == 0, result.output
        _assert_monitor_block(json.loads(result.output)["data"]["print"]["monitor"])


class TestKilnGenerateAndPrint:
    def test_text_names_the_monitor(self, runner, monkeypatch, tmp_path):
        import trimesh

        from kiln.cli import print_gate
        from kiln.generation.base import (
            GenerationJob,
            GenerationResult,
            GenerationStatus,
            MeshValidationResult,
        )

        model = tmp_path / "model.stl"
        box = trimesh.creation.box(extents=(20, 20, 20))
        box.apply_translation((0, 0, 10))
        box.export(str(model))
        monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
        monkeypatch.setattr(print_gate, "_person_is_present", lambda: True)
        monkeypatch.setattr(print_gate, "render_for_terminal", lambda path: ([], None))
        monkeypatch.setattr(print_gate, "_opened", lambda _target: True)  # the preview opened
        monkeypatch.setattr(print_gate, "_audit", lambda *a: None)
        printer = MagicMock()
        printer.upload_file.return_value = SimpleNamespace(
            success=True, message="Uploaded", remote_name=None, file_name="model.gcode",
            to_dict=lambda: {"success": True},
        )
        printer.start_print.return_value = PrintResult(success=True, message=UNCONFIRMED)
        with patch("kiln.generation.OpenSCADProvider") as provider_cls, \
             patch("kiln.generation.validate_mesh") as validate, \
             patch("kiln.preview.render_multi_view_preview") as preview, \
             patch("kiln.cli.main._resolve_slice_plan") as plan, \
             patch("kiln.slicer.slice_file") as slice_file, \
             patch("kiln.cli.main._get_adapter_from_ctx", return_value=printer):
            provider = provider_cls.return_value
            provider.display_name = "OpenSCAD"
            provider.generate.return_value = GenerationJob(
                id="gen-1", provider="openscad", prompt="cube([10,10,10]);",
                status=GenerationStatus.SUCCEEDED, progress=100, created_at=1000.0, format="stl",
            )
            provider.download_result.return_value = GenerationResult(
                job_id="gen-1", provider="openscad", local_path=str(model), format="stl",
                file_size_bytes=1, prompt="cube([10,10,10]);",
            )
            validate.return_value = MeshValidationResult(
                valid=True, errors=[], warnings=[], triangle_count=12, vertex_count=8,
                is_manifold=True, bounding_box={"x": 20.0, "y": 20.0, "z": 20.0},
            )
            preview.return_value = SimpleNamespace(to_dict=lambda: {"path": "/tmp/p.svg", "format": "svg"})
            plan.return_value = {
                "profile_path": "/tmp/prusa_mini.ini", "extra_args": [], "material": "PLA",
                "support_style": None, "support_reason": None,
            }
            slice_file.return_value = SimpleNamespace(output_path="/tmp/model.gcode", message="Sliced")
            result = runner.invoke(
                cli, ["generate-and-print", "cube([10,10,10]);", "--provider", "openscad", "--auto-print"],
                input="y\n",
            )
        assert result.exit_code == 0, result.output
        printer.start_print.assert_called_once()
        _assert_says_how_to_watch(_flat(result.output))
