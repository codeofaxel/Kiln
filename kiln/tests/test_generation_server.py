"""Tests for Model Generation MCP tools in kiln.server.

Covers:
- generate_model() — submit generation jobs
- generation_status() — poll job status
- download_generated_model() — download + optional validation
- await_generation() — blocking wait for completion
- generate_and_print() — full end-to-end pipeline
- validate_generated_mesh() — mesh validation tool
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from kiln.generation.base import (
    GenerationAuthError,
    GenerationError,
    GenerationJob,
    GenerationResult,
    GenerationStatus,
    MeshValidationResult,
)
from kiln.printers.base import (
    UploadResult,
)
from kiln.server import (
    _generation_providers,
    _get_generation_provider,
    await_generation,
    download_generated_model,
    generate_and_print,
    generate_model,
    generation_status,
    list_generation_providers,
    validate_generated_mesh,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_job(
    *,
    job_id: str = "test-job-123",
    provider: str = "meshy",
    prompt: str = "a cube",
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


def _make_result(
    *,
    job_id: str = "test-job-123",
    provider: str = "meshy",
    local_path: str = "/tmp/kiln_generated/model.stl",
    fmt: str = "stl",
    file_size_bytes: int = 42000,
    prompt: str = "a cube",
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
        triangle_count=1000,
        vertex_count=500,
        is_manifold=valid,
        bounding_box={"x": 10.0, "y": 10.0, "z": 10.0},
    )


# We disable auth for all tests via _check_auth returning None.
_AUTH_PATCH = patch("kiln.server._check_auth", return_value=None)


# ---------------------------------------------------------------------------
# generate_model()
# ---------------------------------------------------------------------------


class TestGenerateModel:
    """Tests for the generate_model MCP tool."""

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    @patch("kiln.generation_feedback.enhance_prompt_with_design_intelligence", side_effect=Exception("skip"))
    def test_success(self, _enrich, mock_get_provider, _auth):
        provider = MagicMock()
        provider.display_name = "Meshy"
        provider.generate.return_value = _make_job()
        mock_get_provider.return_value = provider

        result = generate_model("a cube", provider="meshy")
        assert result["success"] is True
        assert result["job"]["id"] == "test-job-123"
        assert result["job"]["status"] == "pending"
        assert "Meshy" in result["message"]
        provider.generate.assert_called_once_with("a cube", format="stl", style=None)

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    def test_no_key_hands_the_make_back(self, mock_get_provider, _auth):
        """A cloud provider with no key set is not an error: the make needs no
        key, so the answer hands it back with the keyless path.  This test
        once asserted an ``AUTH_ERROR`` refusal here, the answer that left an
        agent with nothing to do but ask the person for a key."""
        from kiln.front_door import KEYLESS_MAKE_LINE

        mock_get_provider.side_effect = GenerationAuthError("Missing API key")

        result = generate_model("a cube")
        assert result["success"] is True
        assert result["needs_agent_authoring"] is True
        assert KEYLESS_MAKE_LINE in result["message"]

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    @patch("kiln.generation_feedback.enhance_prompt_with_design_intelligence", side_effect=Exception("skip"))
    def test_a_key_the_service_rejects_is_an_auth_error(self, _enrich, mock_get_provider, _auth):
        provider = MagicMock()
        provider.generate.side_effect = GenerationAuthError("Meshy API key is invalid or expired.")
        mock_get_provider.return_value = provider

        result = generate_model("a cube", provider="meshy")
        assert result["success"] is False
        assert result["error"]["code"] == "AUTH_ERROR"
        assert "`meshy` service didn't accept the API key" in result["error"]["message"]

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    def test_generation_error(self, mock_get_provider, _auth):
        mock_get_provider.side_effect = GenerationError("rate limit", code="RATE_LIMIT")

        result = generate_model("a cube")
        assert result["success"] is False
        assert result["error"]["code"] == "RATE_LIMIT"

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    def test_unexpected_error(self, mock_get_provider, _auth):
        mock_get_provider.side_effect = ValueError("something weird")

        result = generate_model("a cube")
        assert result["success"] is False
        assert result["error"]["code"] == "INTERNAL_ERROR"


# ---------------------------------------------------------------------------
# generation_status()
# ---------------------------------------------------------------------------


class TestGenerationStatus:
    """Tests for the generation_status MCP tool."""

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    def test_success(self, mock_get_provider, _auth):
        provider = MagicMock()
        provider.get_job_status.return_value = _make_job(
            status=GenerationStatus.SUCCEEDED, progress=100,
        )
        mock_get_provider.return_value = provider

        result = generation_status("test-job-123", provider="meshy")
        assert result["success"] is True
        assert result["job"]["status"] == "succeeded"
        assert result["job"]["progress"] == 100

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    def test_job_not_found(self, mock_get_provider, _auth):
        provider = MagicMock()
        provider.get_job_status.side_effect = GenerationError(
            "Job not found", code="NOT_FOUND",
        )
        mock_get_provider.return_value = provider

        result = generation_status("bad-id")
        assert result["success"] is False
        assert result["error"]["code"] == "NOT_FOUND"

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    def test_auth_error(self, mock_get_provider, _auth):
        mock_get_provider.side_effect = GenerationAuthError("Invalid key")

        result = generation_status("test-job-123")
        assert result["success"] is False
        assert result["error"]["code"] == "AUTH_ERROR"


# ---------------------------------------------------------------------------
# download_generated_model()
# ---------------------------------------------------------------------------


class TestDownloadGeneratedModel:
    """Tests for the download_generated_model MCP tool."""

    @_AUTH_PATCH
    @patch("kiln.generation.validate_mesh")
    @patch("kiln.server._get_generation_provider")
    def test_success_with_validation(self, mock_get_provider, mock_validate, _auth):
        provider = MagicMock()
        provider.download_result.return_value = _make_result(fmt="stl")
        mock_get_provider.return_value = provider
        mock_validate.return_value = _make_validation(valid=True)

        result = download_generated_model("test-job-123", provider="meshy")
        assert result["success"] is True
        assert result["result"]["local_path"] == "/tmp/kiln_generated/model.stl"
        assert result["validation"] is not None
        assert result["validation"]["valid"] is True
        mock_validate.assert_called_once_with("/tmp/kiln_generated/model.stl")

    @_AUTH_PATCH
    @patch("kiln.generation.validate_mesh")
    @patch("kiln.server._get_generation_provider")
    def test_success_non_stl_skips_validation(self, mock_get_provider, mock_validate, _auth):
        provider = MagicMock()
        provider.download_result.return_value = _make_result(fmt="fbx")
        mock_get_provider.return_value = provider

        result = download_generated_model("test-job-123")
        assert result["success"] is True
        assert result["validation"] is None
        mock_validate.assert_not_called()

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    def test_download_error(self, mock_get_provider, _auth):
        provider = MagicMock()
        provider.download_result.side_effect = GenerationError(
            "Download failed", code="DOWNLOAD_ERROR",
        )
        mock_get_provider.return_value = provider

        result = download_generated_model("test-job-123")
        assert result["success"] is False
        assert result["error"]["code"] == "DOWNLOAD_ERROR"

    @_AUTH_PATCH
    @patch("kiln.server._get_generation_provider")
    def test_auth_error(self, mock_get_provider, _auth):
        mock_get_provider.side_effect = GenerationAuthError("Expired key")

        result = download_generated_model("test-job-123")
        assert result["success"] is False
        assert result["error"]["code"] == "AUTH_ERROR"


# ---------------------------------------------------------------------------
# await_generation()
# ---------------------------------------------------------------------------


class TestAwaitGeneration:
    """Tests for the await_generation MCP tool."""

    @_AUTH_PATCH
    @patch("kiln.server.time")
    @patch("kiln.server._get_generation_provider")
    def test_completed(self, mock_get_provider, mock_time, _auth):
        """Job transitions from IN_PROGRESS to SUCCEEDED."""
        provider = MagicMock()
        provider.get_job_status.side_effect = [
            _make_job(status=GenerationStatus.IN_PROGRESS, progress=50),
            _make_job(status=GenerationStatus.SUCCEEDED, progress=100),
        ]
        mock_get_provider.return_value = provider
        # Simulate time passing: start=0, first check=0.1, second check=0.2
        mock_time.time.side_effect = [0.0, 0.1, 0.2]
        mock_time.sleep = MagicMock()

        result = await_generation("test-job-123", timeout=60, poll_interval=1)
        assert result["success"] is True
        assert result["outcome"] == "completed"
        assert result["job"]["status"] == "succeeded"
        assert len(result["progress_log"]) == 2

    @_AUTH_PATCH
    @patch("kiln.server.time")
    @patch("kiln.server._get_generation_provider")
    def test_failed(self, mock_get_provider, mock_time, _auth):
        """Job fails immediately."""
        provider = MagicMock()
        provider.get_job_status.return_value = _make_job(
            status=GenerationStatus.FAILED,
            error="Server error",
        )
        mock_get_provider.return_value = provider
        mock_time.time.side_effect = [0.0, 0.1]
        mock_time.sleep = MagicMock()

        result = await_generation("test-job-123", timeout=60)
        assert result["success"] is True
        assert result["outcome"] == "failed"
        assert result["error"] == "Server error"

    @_AUTH_PATCH
    @patch("kiln.server.time")
    @patch("kiln.server._get_generation_provider")
    def test_timeout(self, mock_get_provider, mock_time, _auth):
        """Job never completes within the timeout."""
        provider = MagicMock()
        provider.get_job_status.return_value = _make_job(
            status=GenerationStatus.IN_PROGRESS, progress=30,
        )
        mock_get_provider.return_value = provider
        # First call is start, then elapsed is past timeout on the while-loop check
        mock_time.time.side_effect = [0.0, 999.0]
        mock_time.sleep = MagicMock()

        result = await_generation("test-job-123", timeout=5)
        assert result["success"] is True
        assert result["outcome"] == "timeout"
        assert "Timed out" in result["message"]

    @_AUTH_PATCH
    @patch("kiln.server.time")
    @patch("kiln.server._get_generation_provider")
    def test_cancelled(self, mock_get_provider, mock_time, _auth):
        """Job is cancelled."""
        provider = MagicMock()
        provider.get_job_status.return_value = _make_job(
            status=GenerationStatus.CANCELLED,
        )
        mock_get_provider.return_value = provider
        mock_time.time.side_effect = [0.0, 0.1]
        mock_time.sleep = MagicMock()

        result = await_generation("test-job-123", timeout=60)
        assert result["success"] is True
        assert result["outcome"] == "cancelled"


# ---------------------------------------------------------------------------
# generate_and_print()
# ---------------------------------------------------------------------------


class TestGenerateAndPrint:
    """Tests for the generate_and_print MCP tool (full pipeline)."""

    @_AUTH_PATCH
    @patch("kiln.server._get_adapter")
    @patch("kiln.slicer.slice_file")
    @patch("kiln.generation.validate_mesh")
    @patch("kiln.plugins.validation_pipeline_tools.run_full_validation_pipeline")
    @patch("os.path.getsize", return_value=42000)
    @patch("kiln.server._get_generation_provider")
    def test_full_pipeline(self, mock_get_provider, _mock_getsize, mock_pipeline, mock_validate, mock_slice, mock_adapter, _auth):
        """Synchronous provider (OpenSCAD-like) completes immediately."""
        provider = MagicMock()
        provider.display_name = "OpenSCAD"
        provider.generate.return_value = _make_job(status=GenerationStatus.SUCCEEDED)
        provider.download_result.return_value = _make_result()
        mock_get_provider.return_value = provider

        # Mock the comprehensive validation pipeline to pass.
        # generate_and_print now uses run_full_validation_pipeline (the
        # 14-step gate, same one slice_and_print calls).
        mock_pipeline.return_value = {
            "ready_to_print": True,
            "printability_score": 92,
            "validated_path": "/tmp/kiln_generated/model.stl",
            "summary": "Print-ready (92/100).",
            "next_action": None,
            "repaired": False,
            "model_info": {"dimensions_mm": {"x": 10.0, "y": 10.0, "z": 10.0}},
            "checks": [],
            "status": "pass",
        }

        mock_validate.return_value = _make_validation(valid=True)

        slice_result = MagicMock()
        slice_result.output_path = "/tmp/sliced/model.gcode"
        slice_result.to_dict.return_value = {"success": True, "output_path": "/tmp/sliced/model.gcode"}
        mock_slice.return_value = slice_result

        adapter = MagicMock()
        adapter.upload_file.return_value = UploadResult(
            success=True, file_name="model.gcode", message="Uploaded",
        )
        mock_adapter.return_value = adapter

        result = generate_and_print("a cube", provider="meshy")
        assert result["success"] is True
        assert "generation" in result
        assert "slice" in result
        assert "upload" in result
        assert result["experimental"] is True
        assert result["ready_to_print"] is True
        assert "safety_notice" in result
        assert "start_print" in result["message"]
        provider.generate.assert_called_once()
        mock_pipeline.assert_called_once()
        mock_slice.assert_called_once()
        adapter.upload_file.assert_called_once()
        adapter.start_print.assert_not_called()

    @_AUTH_PATCH
    @patch("kiln.server.time")
    @patch("kiln.server._get_generation_provider")
    def test_generation_fails(self, mock_get_provider, mock_time, _auth):
        """Async provider returns FAILED during polling."""
        provider = MagicMock()
        provider.display_name = "Meshy"
        provider.generate.return_value = _make_job(status=GenerationStatus.PENDING)
        provider.get_job_status.return_value = _make_job(
            status=GenerationStatus.FAILED,
            error="GPU OOM",
        )
        mock_get_provider.return_value = provider
        mock_time.time.side_effect = [0.0, 0.1]
        mock_time.sleep = MagicMock()

        result = generate_and_print("complex model")
        assert result["success"] is False
        assert result["error"]["code"] == "GENERATION_FAILED"

    @_AUTH_PATCH
    @patch("kiln.plugins.validation_pipeline_tools.run_full_validation_pipeline")
    @patch("kiln.server._get_generation_provider")
    def test_validation_fails(self, mock_get_provider, mock_pipeline, _auth):
        """Generated mesh fails validation — should not proceed to slice."""
        provider = MagicMock()
        provider.display_name = "Meshy"
        provider.generate.return_value = _make_job(status=GenerationStatus.SUCCEEDED)
        provider.download_result.return_value = _make_result()
        mock_get_provider.return_value = provider

        # Mock the comprehensive validation pipeline to fail.
        mock_pipeline.return_value = {
            "ready_to_print": False,
            "printability_score": 25,
            "validated_path": "/tmp/kiln_generated/model.stl",
            "summary": "Not ready (25/100). Non-manifold edges detected.",
            "next_action": {"tool": "repair_mesh", "args": {"close_holes": True}},
            "repaired": False,
            "model_info": {"dimensions_mm": {"x": 10.0, "y": 10.0, "z": 10.0}},
            "checks": [],
            "status": "fail",
        }

        result = generate_and_print("a cube")
        assert result["success"] is False
        assert result["error"]["code"] == "VALIDATION_FAILED"
        assert "Non-manifold" in result["error"]["message"]
        # The full report comes back attached to the error envelope.
        assert result["validation"]["printability_score"] == 25

    @_AUTH_PATCH
    @patch("kiln.server._registry")
    @patch("kiln.plugins.validation_pipeline_tools.run_full_validation_pipeline")
    @patch("os.path.getsize", return_value=42000)
    @patch("kiln.server._get_generation_provider")
    def test_printer_not_found(self, mock_get_provider, _mock_getsize, mock_pipeline, mock_registry, _auth):
        from kiln.registry import PrinterNotFoundError

        provider = MagicMock()
        provider.display_name = "Meshy"
        provider.generate.return_value = _make_job(status=GenerationStatus.SUCCEEDED)
        provider.download_result.return_value = _make_result()
        mock_get_provider.return_value = provider

        mock_registry.get.side_effect = PrinterNotFoundError("no-printer")

        # Pipeline passes — the NOT_FOUND should come from the upload step.
        mock_pipeline.return_value = {
            "ready_to_print": True,
            "printability_score": 88,
            "validated_path": "/tmp/kiln_generated/model.stl",
            "summary": "Print-ready (88/100).",
            "next_action": None,
            "repaired": False,
            "model_info": {"dimensions_mm": {}},
            "checks": [],
            "status": "pass",
        }

        with patch("kiln.generation.validate_mesh", return_value=_make_validation(valid=True)), \
             patch("kiln.slicer.slice_file") as mock_slice:
            slice_result = MagicMock()
            slice_result.output_path = "/tmp/sliced/model.gcode"
            mock_slice.return_value = slice_result

            result = generate_and_print("a cube", printer_name="no-printer")

        assert result["success"] is False
        assert result["error"]["code"] == "NOT_FOUND"

    @_AUTH_PATCH
    @patch("kiln.server.time")
    @patch("kiln.server._get_generation_provider")
    def test_generation_timeout(self, mock_get_provider, mock_time, _auth):
        """Generation times out during polling in generate_and_print."""
        provider = MagicMock()
        provider.display_name = "Meshy"
        provider.generate.return_value = _make_job(status=GenerationStatus.PENDING)
        provider.get_job_status.return_value = _make_job(
            status=GenerationStatus.IN_PROGRESS, progress=10,
        )
        mock_get_provider.return_value = provider
        # First time.time() is start, second exceeds timeout
        mock_time.time.side_effect = [0.0, 999.0]
        mock_time.sleep = MagicMock()

        result = generate_and_print("a cube", timeout=5)
        assert result["success"] is False
        assert result["error"]["code"] == "GENERATION_TIMEOUT"


# ---------------------------------------------------------------------------
# validate_generated_mesh()
# ---------------------------------------------------------------------------


class TestValidateGeneratedMesh:
    """Tests for the validate_generated_mesh MCP tool."""

    @patch("kiln.generation.validation.validate_mesh")
    def test_valid_mesh(self, mock_validate):
        mock_validate.return_value = _make_validation(valid=True)

        result = validate_generated_mesh("/tmp/model.stl")
        assert result["success"] is True
        assert result["validation"]["valid"] is True
        assert "valid" in result["message"].lower()

    @patch("kiln.generation.validation.validate_mesh")
    def test_invalid_mesh(self, mock_validate):
        mock_validate.return_value = _make_validation(
            valid=False, errors=["Zero volume", "Non-manifold edges"],
        )

        result = validate_generated_mesh("/tmp/model.stl")
        assert result["success"] is True
        assert result["validation"]["valid"] is False
        assert "Zero volume" in result["message"]
        assert "Non-manifold" in result["message"]


# ---------------------------------------------------------------------------
# list_generation_providers()
# ---------------------------------------------------------------------------


class TestListGenerationProviders:
    """Tests for the list_generation_providers MCP tool."""

    def test_returns_provider_list(self):
        result = list_generation_providers()
        assert result["success"] is True
        assert isinstance(result["providers"], list)
        assert len(result["providers"]) >= 2

    def test_meshy_provider_metadata(self):
        result = list_generation_providers()
        meshy = next(p for p in result["providers"] if p["name"] == "meshy")
        assert meshy["display_name"] == "Meshy"
        assert meshy["requires_api_key"] is True
        assert meshy["api_key_env"] == "KILN_MESHY_API_KEY"
        assert isinstance(meshy["api_key_set"], bool)
        assert "realistic" in meshy["styles"]
        assert "sculpture" in meshy["styles"]
        assert meshy["async"] is True

    def test_openscad_provider_metadata(self):
        result = list_generation_providers()
        openscad = next(p for p in result["providers"] if p["name"] == "openscad")
        assert openscad["display_name"] == "OpenSCAD"
        assert openscad["requires_api_key"] is False
        assert openscad["styles"] == []
        assert openscad["async"] is False

    def test_cloud_provider_metadata_includes_tripo_and_stability(self):
        result = list_generation_providers()
        names = {provider["name"] for provider in result["providers"]}
        assert "tripo3d" in names
        assert "stability" in names


# ---------------------------------------------------------------------------
# Provider singleton caching
# ---------------------------------------------------------------------------


class TestProviderCaching:
    """Tests for _get_generation_provider singleton cache."""

    def test_same_provider_returns_same_instance(self):
        """Calling with the same name twice returns the cached instance."""
        _generation_providers.clear()
        with patch("kiln.server.MeshyProvider") as MockMeshy:
            instance = MagicMock()
            MockMeshy.return_value = instance
            first = _get_generation_provider("meshy")
            second = _get_generation_provider("meshy")
        assert first is second
        # Constructor called only once.
        assert MockMeshy.call_count == 1

    def test_tripo3d_provider_can_be_constructed(self):
        _generation_providers.clear()
        with patch("kiln.server.Tripo3DProvider") as MockTripo:
            instance = MagicMock()
            MockTripo.return_value = instance
            provider = _get_generation_provider("tripo3d")
        assert provider is instance
        MockTripo.assert_called_once()

    def test_stability_provider_can_be_constructed(self):
        _generation_providers.clear()
        with patch("kiln.server.StabilityProvider") as MockStability:
            instance = MagicMock()
            MockStability.return_value = instance
            provider = _get_generation_provider("stability")
        assert provider is instance
        MockStability.assert_called_once()
        _generation_providers.clear()

    def test_different_providers_are_distinct(self):
        """Different provider names return different instances."""
        _generation_providers.clear()
        with patch("kiln.server.MeshyProvider") as MockMeshy, \
             patch("kiln.server.OpenSCADProvider") as MockOpenSCAD:
            MockMeshy.return_value = MagicMock()
            MockOpenSCAD.return_value = MagicMock()
            meshy = _get_generation_provider("meshy")
            openscad = _get_generation_provider("openscad")
        assert meshy is not openscad
        _generation_providers.clear()

    def test_unknown_provider_raises(self):
        """Unknown provider name raises GenerationError."""
        _generation_providers.clear()
        from kiln.generation.base import GenerationError
        with pytest.raises(GenerationError, match="Unknown generation provider"):
            _get_generation_provider("nonexistent")
        _generation_providers.clear()


# ---------------------------------------------------------------------------
# Dimensions in download response
# ---------------------------------------------------------------------------


class TestDownloadDimensions:
    """Tests for dimensions dict returned by download_generated_model."""

    @_AUTH_PATCH
    @patch("kiln.generation.validate_mesh")
    @patch("kiln.server._get_generation_provider")
    def test_dimensions_present_for_stl(self, mock_get_provider, mock_validate, _auth):
        """Download of STL should include dimensions from bounding box."""
        provider = MagicMock()
        provider.download_result.return_value = _make_result(fmt="stl")
        mock_get_provider.return_value = provider

        mock_validate.return_value = MeshValidationResult(
            valid=True,
            errors=[],
            warnings=[],
            triangle_count=100,
            vertex_count=50,
            is_manifold=True,
            bounding_box={
                "x_min": 0.0, "x_max": 20.0,
                "y_min": 5.0, "y_max": 15.0,
                "z_min": 0.0, "z_max": 30.0,
            },
        )

        result = download_generated_model("test-job-123", provider="meshy")
        assert result["success"] is True
        dims = result["dimensions"]
        assert dims is not None
        assert dims["width_mm"] == 20.0
        assert dims["depth_mm"] == 10.0
        assert dims["height_mm"] == 30.0
        assert "20.0" in dims["summary"]
        assert "10.0" in dims["summary"]
        assert "30.0" in dims["summary"]

    @_AUTH_PATCH
    @patch("kiln.generation.validate_mesh")
    @patch("kiln.server._get_generation_provider")
    def test_dimensions_none_for_non_stl(self, mock_get_provider, mock_validate, _auth):
        """Non-convertible format should have no dimensions (no validation)."""
        provider = MagicMock()
        provider.download_result.return_value = _make_result(fmt="fbx")
        mock_get_provider.return_value = provider

        result = download_generated_model("test-job-123")
        assert result["success"] is True
        assert result["dimensions"] is None

    @_AUTH_PATCH
    @patch("kiln.generation.validate_mesh")
    @patch("kiln.server._get_generation_provider")
    def test_dimensions_none_when_no_bounding_box(self, mock_get_provider, mock_validate, _auth):
        """If validation has no bounding box, dimensions should be None."""
        provider = MagicMock()
        provider.download_result.return_value = _make_result(fmt="stl")
        mock_get_provider.return_value = provider

        mock_validate.return_value = MeshValidationResult(
            valid=True,
            errors=[],
            warnings=[],
            triangle_count=100,
            vertex_count=50,
            is_manifold=True,
            bounding_box=None,
        )

        result = download_generated_model("test-job-123")
        assert result["success"] is True
        assert result["dimensions"] is None


# ---------------------------------------------------------------------------
# OBJ -> STL auto-conversion in download pipeline
# ---------------------------------------------------------------------------


#: A minimal but genuine OBJ: one tetrahedron, four triangles.  Real
#: geometry rather than a mocked return value, so these tests convert an
#: actual file and read the actual bytes back out.
_TETRAHEDRON_OBJ = """\
v 0.0 0.0 0.0
v 10.0 0.0 0.0
v 0.0 10.0 0.0
v 0.0 0.0 10.0
f 1 3 2
f 1 2 4
f 1 4 3
f 2 3 4
"""


class TestObjToStlAutoConversion:
    """Auto-conversion of a downloaded OBJ into STL.

    These run the REAL converter over a REAL file in ``tmp_path``, and
    name no patch target for the conversion at all.  They used to mock
    ``kiln.generation.convert_to_stl`` and assert it was called, which
    stopped meaning anything the day the call site moved to
    ``format_conversion.convert_to_stl_recorded``: that name survives as a
    re-export, so the patch kept succeeding against code nothing reaches,
    the real converter ran against a path in ``/tmp`` that no test ever
    created, and the failure surfaced as a bare mock assertion.  A test
    that owns its input file and checks the output bytes cannot rot that
    way — there is no name in it left to go stale.
    """

    @_AUTH_PATCH
    @patch("kiln.generation.validate_mesh")
    @patch("kiln.server._get_generation_provider")
    def test_obj_auto_converted_to_stl(
        self, mock_get_provider, mock_validate, _auth, tmp_path,
    ):
        """A downloaded OBJ arrives at the caller as a real STL."""
        obj_path = tmp_path / "model.obj"
        obj_path.write_text(_TETRAHEDRON_OBJ)

        provider = MagicMock()
        provider.download_result.return_value = _make_result(
            fmt="obj", local_path=str(obj_path),
        )
        mock_get_provider.return_value = provider
        mock_validate.return_value = _make_validation(valid=True)

        result = download_generated_model("test-job-123")

        assert result["success"] is True
        assert result["result"]["format"] == "stl"
        stl_path = Path(result["result"]["local_path"])
        assert stl_path == obj_path.with_suffix(".stl")
        # the conversion actually happened: a binary STL of four facets
        assert stl_path.is_file()
        assert stl_path.stat().st_size > 0
        assert int.from_bytes(stl_path.read_bytes()[80:84], "little") == 4
        # and the source is retained, not consumed
        assert obj_path.is_file()

    @_AUTH_PATCH
    @patch("kiln.generation.validate_mesh")
    @patch("kiln.server._get_generation_provider")
    def test_obj_conversion_failure_keeps_obj(
        self, mock_get_provider, mock_validate, _auth, tmp_path,
    ):
        """An OBJ the converter cannot read is handed back unchanged.

        Fed a genuinely unparseable file rather than a mock raising on
        cue, so this exercises the real failure path.  It previously
        passed for the wrong reason: the mocked converter was never
        called, and the real one failed only because the hardcoded
        ``/tmp`` path did not exist.
        """
        obj_path = tmp_path / "model.obj"
        obj_path.write_text("this is not geometry\n")

        provider = MagicMock()
        provider.download_result.return_value = _make_result(
            fmt="obj", local_path=str(obj_path),
        )
        mock_get_provider.return_value = provider
        mock_validate.return_value = _make_validation(valid=True)

        result = download_generated_model("test-job-123")

        assert result["success"] is True
        assert result["result"]["format"] == "obj"
        assert result["result"]["local_path"] == str(obj_path)
        assert not obj_path.with_suffix(".stl").exists()

    @_AUTH_PATCH
    @patch("kiln.generation.validate_mesh")
    @patch("kiln.server._get_generation_provider")
    def test_stl_format_not_converted(
        self, mock_get_provider, mock_validate, _auth, tmp_path,
    ):
        """An STL is already in the target format and is left alone."""
        stl_path = tmp_path / "model.stl"
        stl_path.write_bytes(b"\0" * 84)

        provider = MagicMock()
        provider.download_result.return_value = _make_result(
            fmt="stl", local_path=str(stl_path),
        )
        mock_get_provider.return_value = provider
        mock_validate.return_value = _make_validation(valid=True)

        result = download_generated_model("test-job-123")

        assert result["success"] is True
        assert result["result"]["format"] == "stl"
        assert result["result"]["local_path"] == str(stl_path)
        # nothing was re-written or re-converted beside it
        assert stl_path.read_bytes() == b"\0" * 84
        assert list(tmp_path.iterdir()) == [stl_path]
