"""Tests for Model Generation CLI commands in kiln.cli.main.

Covers:
- generate — submit and optionally wait for a generation job
- generate-status — check job status
- generate-download — download completed model with optional validation
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from kiln.cli.main import cli
from kiln.generation.base import (
    GenerationAuthError,
    GenerationError,
    GenerationJob,
    GenerationResult,
    GenerationStatus,
    MeshValidationResult,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def runner():
    return CliRunner()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_job(
    *,
    job_id: str = "gen-abc-123",
    provider: str = "meshy",
    prompt: str = "a phone stand",
    status: GenerationStatus = GenerationStatus.PENDING,
    progress: int = 0,
    fmt: str = "stl",
    error: str | None = None,
) -> GenerationJob:
    return GenerationJob(
        id=job_id,
        provider=provider,
        prompt=prompt,
        status=status,
        progress=progress,
        created_at=1000.0,
        format=fmt,
        error=error,
    )


def _real_model(tmp_path) -> str:
    """A generated 20 mm cube on disk: the pre-print check reads the file."""
    import trimesh

    box = trimesh.creation.box(extents=(20, 20, 20))
    box.apply_translation((0, 0, 10))
    path = tmp_path / "model.stl"
    box.export(str(path))
    return str(path)


def _make_result(
    *,
    job_id: str = "gen-abc-123",
    provider: str = "meshy",
    local_path: str = "/tmp/kiln_generated/model.stl",
    fmt: str = "stl",
    file_size_bytes: int = 42000,
    prompt: str = "a phone stand",
) -> GenerationResult:
    return GenerationResult(
        job_id=job_id,
        provider=provider,
        local_path=local_path,
        format=fmt,
        file_size_bytes=file_size_bytes,
        prompt=prompt,
    )


def _make_validation(*, valid: bool = True, errors: list | None = None) -> MeshValidationResult:
    return MeshValidationResult(
        valid=valid,
        errors=errors or [],
        warnings=[],
        triangle_count=1200,
        vertex_count=600,
        is_manifold=valid,
        bounding_box={"x": 20.0, "y": 20.0, "z": 10.0},
    )


# ---------------------------------------------------------------------------
# generate
# ---------------------------------------------------------------------------


class TestGenerate:
    """Tests for the 'kiln generate' CLI command."""

    def test_generate_meshy_no_wait_json(self, runner):
        """Submit an async job and return the job ID without waiting."""
        with patch("kiln.generation.MeshyProvider") as MockProvider:
            provider = MockProvider.return_value
            provider.display_name = "Meshy"
            provider.generate.return_value = _make_job(
                status=GenerationStatus.PENDING, progress=0,
            )

            result = runner.invoke(cli, [
                "generate", "a phone stand", "--provider", "meshy", "--json",
            ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "success"
        assert data["data"]["job"]["id"] == "gen-abc-123"
        assert data["data"]["job"]["status"] == "pending"

    def test_generate_openscad_json(self, runner):
        """OpenSCAD completes synchronously — result returned immediately."""
        with patch("kiln.generation.OpenSCADProvider") as MockProvider, \
             patch("kiln.generation.validate_mesh") as mock_validate:
            provider = MockProvider.return_value
            provider.display_name = "OpenSCAD"
            provider.generate.return_value = _make_job(
                provider="openscad",
                prompt="cube([10,10,10]);",
                status=GenerationStatus.SUCCEEDED,
                progress=100,
            )
            provider.download_result.return_value = _make_result(
                provider="openscad",
                prompt="cube([10,10,10]);",
            )
            mock_validate.return_value = _make_validation(valid=True)

            result = runner.invoke(cli, [
                "generate", "cube([10,10,10]);", "--provider", "openscad", "--json",
            ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "success"
        assert "result" in data["data"]
        assert "validation" in data["data"]
        assert data["data"]["validation"]["valid"] is True

    def test_generate_openscad_json_includes_preview(self, runner):
        """Synchronous generation includes preview metadata by default."""
        with patch("kiln.generation.OpenSCADProvider") as MockProvider, \
             patch("kiln.generation.validate_mesh") as mock_validate, \
             patch("kiln.preview.render_multi_view_preview") as mock_preview:
            provider = MockProvider.return_value
            provider.display_name = "OpenSCAD"
            provider.generate.return_value = _make_job(
                provider="openscad",
                prompt="cube([10,10,10]);",
                status=GenerationStatus.SUCCEEDED,
                progress=100,
            )
            provider.download_result.return_value = _make_result(
                provider="openscad",
                prompt="cube([10,10,10]);",
            )
            mock_validate.return_value = _make_validation(valid=True)
            mock_preview.return_value = SimpleNamespace(
                to_dict=lambda: {"path": "/tmp/model_preview.svg", "format": "svg"}
            )

            result = runner.invoke(cli, [
                "generate", "cube([10,10,10]);", "--provider", "openscad", "--json",
            ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "success"
        assert data["data"]["preview"]["path"] == "/tmp/model_preview.svg"

    def test_generate_auth_error(self, runner):
        """Auth error returns non-zero exit and error JSON."""
        with patch("kiln.generation.MeshyProvider") as MockProvider:
            MockProvider.return_value.generate.side_effect = GenerationAuthError(
                "KILN_MESHY_API_KEY not set",
            )

            result = runner.invoke(cli, [
                "generate", "a cube", "--provider", "meshy", "--json",
            ])

        assert result.exit_code != 0
        data = json.loads(result.output)
        assert data["status"] == "error"
        assert "AUTH_ERROR" in data.get("code", "") or "API_KEY" in result.output.upper() or "AUTH" in result.output.upper()

    def test_generate_wait_timeout(self, runner):
        """--wait with a short timeout exits with error."""
        with patch("kiln.generation.MeshyProvider") as MockProvider, \
             patch("time.time") as mock_time_fn, \
             patch("time.sleep"):
            provider = MockProvider.return_value
            provider.display_name = "Meshy"
            provider.generate.return_value = _make_job(
                status=GenerationStatus.PENDING,
            )
            provider.get_job_status.return_value = _make_job(
                status=GenerationStatus.IN_PROGRESS, progress=10,
            )
            # Simulate time exceeding timeout
            mock_time_fn.side_effect = [0.0, 999.0]

            result = runner.invoke(cli, [
                "generate", "a cube", "--provider", "meshy",
                "--wait", "--timeout", "1", "--json",
            ])

        assert result.exit_code != 0

    def test_generate_text_output(self, runner):
        """Without --json flag, human-readable output is produced."""
        with patch("kiln.generation.MeshyProvider") as MockProvider:
            provider = MockProvider.return_value
            provider.display_name = "Meshy"
            provider.generate.return_value = _make_job(
                status=GenerationStatus.PENDING,
            )

            result = runner.invoke(cli, [
                "generate", "a phone stand", "--provider", "meshy",
            ])

        assert result.exit_code == 0
        assert "gen-abc-123" in result.output
        assert "submitted" in result.output.lower() or "Job" in result.output


# ---------------------------------------------------------------------------
# generate-status
# ---------------------------------------------------------------------------


class TestGenerateStatus:
    """Tests for the 'kiln generate-status' CLI command."""

    def test_status_json(self, runner):
        """Returns job info as JSON."""
        with patch("kiln.generation.MeshyProvider") as MockProvider:
            provider = MockProvider.return_value
            provider.get_job_status.return_value = _make_job(
                status=GenerationStatus.IN_PROGRESS, progress=65,
            )

            result = runner.invoke(cli, [
                "generate-status", "gen-abc-123", "--provider", "meshy", "--json",
            ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "success"
        assert data["data"]["job"]["progress"] == 65
        assert data["data"]["job"]["status"] == "in_progress"

    def test_status_error(self, runner):
        """Provider raises error — exits non-zero."""
        with patch("kiln.generation.MeshyProvider") as MockProvider:
            provider = MockProvider.return_value
            provider.get_job_status.side_effect = GenerationError(
                "Job not found", code="NOT_FOUND",
            )

            result = runner.invoke(cli, [
                "generate-status", "bad-id", "--provider", "meshy", "--json",
            ])

        assert result.exit_code != 0

    def test_status_text_output(self, runner):
        """Human-readable text output for generate-status."""
        with patch("kiln.generation.MeshyProvider") as MockProvider:
            provider = MockProvider.return_value
            provider.get_job_status.return_value = _make_job(
                status=GenerationStatus.SUCCEEDED, progress=100,
            )

            result = runner.invoke(cli, [
                "generate-status", "gen-abc-123", "--provider", "meshy",
            ])

        assert result.exit_code == 0
        assert "gen-abc-123" in result.output
        assert "succeeded" in result.output.lower() or "100" in result.output


# ---------------------------------------------------------------------------
# generate-download
# ---------------------------------------------------------------------------


class TestGenerateDownload:
    """Tests for the 'kiln generate-download' CLI command."""

    def test_download_json_with_validation(self, runner):
        """Download with validation enabled — JSON output."""
        with patch("kiln.generation.MeshyProvider") as MockProvider, \
             patch("kiln.generation.validate_mesh") as mock_validate:
            provider = MockProvider.return_value
            provider.download_result.return_value = _make_result(fmt="stl")
            mock_validate.return_value = _make_validation(valid=True)

            result = runner.invoke(cli, [
                "generate-download", "gen-abc-123",
                "--provider", "meshy", "--json",
            ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "success"
        assert "result" in data["data"]
        assert "validation" in data["data"]
        assert data["data"]["validation"]["valid"] is True

    def test_download_no_validate_flag(self, runner):
        """--no-validate skips mesh validation."""
        with patch("kiln.generation.MeshyProvider") as MockProvider, \
             patch("kiln.generation.validate_mesh") as mock_validate:
            provider = MockProvider.return_value
            provider.download_result.return_value = _make_result(fmt="stl")

            result = runner.invoke(cli, [
                "generate-download", "gen-abc-123",
                "--provider", "meshy", "--no-validate", "--json",
            ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "success"
        # validation key should not be present when skipped
        assert data["data"].get("validation") is None
        mock_validate.assert_not_called()

    def test_download_error(self, runner):
        """Provider raises error during download."""
        with patch("kiln.generation.MeshyProvider") as MockProvider:
            provider = MockProvider.return_value
            provider.download_result.side_effect = GenerationError(
                "Job not complete", code="NOT_READY",
            )

            result = runner.invoke(cli, [
                "generate-download", "gen-abc-123",
                "--provider", "meshy", "--json",
            ])

        assert result.exit_code != 0


class TestGenerateAndPrint:
    def test_generate_and_print_json_includes_preview_and_support_metadata(self, runner, tmp_path):
        with patch("kiln.generation.OpenSCADProvider") as MockProvider, \
             patch("kiln.generation.validate_mesh") as mock_validate, \
             patch("kiln.preview.render_multi_view_preview") as mock_preview, \
             patch("kiln.cli.main._resolve_slice_plan") as mock_plan, \
             patch("kiln.slicer.slice_file") as mock_slice, \
             patch("kiln.cli.main._get_adapter_from_ctx") as mock_get_adapter:
            provider = MockProvider.return_value
            provider.display_name = "OpenSCAD"
            provider.generate.return_value = _make_job(
                provider="openscad",
                prompt="cube([10,10,10]);",
                status=GenerationStatus.SUCCEEDED,
                progress=100,
            )
            provider.download_result.return_value = _make_result(
                local_path=_real_model(tmp_path),
                provider="openscad",
                prompt="cube([10,10,10]);",
            )
            mock_validate.return_value = _make_validation(valid=True)
            mock_preview.return_value = SimpleNamespace(
                to_dict=lambda: {"path": "/tmp/model_preview.svg", "format": "svg"}
            )
            mock_plan.return_value = {
                "profile_path": "/tmp/prusa_mini.ini",
                "extra_args": ["--bed-temperature", "60"],
                "material": "PLA",
                "support_style": "minimal",
                "support_reason": "overhangs=12.0%",
            }
            from kiln.slicer import SliceResult

            # A real SliceResult: the json payload carries its to_dict(),
            # filament block included, exactly as `kiln slice --json` does.
            mock_slice.return_value = SliceResult(
                success=True, output_path="/tmp/model.gcode", message="Sliced",
            )
            adapter = MagicMock()
            adapter.upload_file.return_value = SimpleNamespace(
                success=True,
                message="Uploaded",
                remote_name=None,
                file_name="model.gcode",
                to_dict=lambda: {"success": True},
            )
            mock_get_adapter.return_value = adapter

            result = runner.invoke(cli, [
                "generate-and-print",
                "cube([10,10,10]);",
                "--provider",
                "openscad",
                "--json",
            ])

        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "success"
        assert data["data"]["preview"]["path"] == "/tmp/model_preview.svg"
        assert data["data"]["material"] == "PLA"
        assert data["data"]["support_style"] == "minimal"

    @pytest.mark.parametrize("person_present", [False, True])
    def test_auto_print_asks_a_person_and_refuses_a_bare_shell(self, runner, monkeypatch, person_present, tmp_path):
        """--auto-print is not consent: the object did not exist when the
        flag was typed.  A person at the terminal is shown the generated
        model and asked; a shell with nobody at it is refused, so an agent
        cannot print a thing nobody saw by adding a flag."""
        from kiln.cli import print_gate

        monkeypatch.delenv("KILN_SKIP_PREVIEW_GATE", raising=False)
        monkeypatch.setattr(print_gate, "_person_is_present", lambda: person_present)
        monkeypatch.setattr(print_gate, "show_at_terminal", lambda *_a, **_k: print_gate.Shown())
        monkeypatch.setattr(print_gate, "_opened", lambda _target: True)  # the preview opened
        monkeypatch.setattr(print_gate, "_audit", lambda *a: None)
        with patch("kiln.generation.OpenSCADProvider") as MockProvider, \
             patch("kiln.generation.validate_mesh") as mock_validate, \
             patch("kiln.preview.render_multi_view_preview") as mock_preview, \
             patch("kiln.cli.main._resolve_slice_plan") as mock_plan, \
             patch("kiln.slicer.slice_file") as mock_slice, \
             patch("kiln.cli.main._get_adapter_from_ctx") as mock_get_adapter:
            provider = MockProvider.return_value
            provider.display_name = "OpenSCAD"
            provider.generate.return_value = _make_job(
                provider="openscad", prompt="cube([10,10,10]);",
                status=GenerationStatus.SUCCEEDED, progress=100,
            )
            provider.download_result.return_value = _make_result(
                local_path=_real_model(tmp_path),
                provider="openscad", prompt="cube([10,10,10]);",
            )
            mock_validate.return_value = _make_validation(valid=True)
            mock_preview.return_value = SimpleNamespace(to_dict=lambda: {"path": "/tmp/p.svg", "format": "svg"})
            mock_plan.return_value = {
                "profile_path": "/tmp/prusa_mini.ini", "extra_args": [], "material": "PLA",
                "support_style": None, "support_reason": None,
            }
            mock_slice.return_value = SimpleNamespace(output_path="/tmp/model.gcode", message="Sliced")
            adapter = MagicMock()
            adapter.upload_file.return_value = SimpleNamespace(
                success=True, message="Uploaded", remote_name=None, file_name="model.gcode",
                to_dict=lambda: {"success": True},
            )
            mock_get_adapter.return_value = adapter

            result = runner.invoke(cli, [
                "generate-and-print", "cube([10,10,10]);", "--provider", "openscad", "--auto-print",
            ], input="y\n")

        if person_present:
            assert result.exit_code == 0, result.output
            adapter.start_print.assert_called_once_with("model.gcode")
        else:
            assert result.exit_code != 0
            said = " ".join(result.output.replace("│", " ").split())
            assert "PREVIEW_NOT_CONFIRMED" not in said and "refuses to proceed without a preview confirmation" in said, said
            adapter.start_print.assert_not_called()
