"""Abstract base for 3D model generation providers.

Every generation backend (Meshy, OpenSCAD, Tripo3D, etc.) implements
:class:`GenerationProvider` so that the rest of the system can generate
3D-printable models from text descriptions through a uniform interface.

Workflow::

    1. generate(prompt)        -> GenerationJob (async, returns job ID)
    2. get_job_status(job_id)  -> GenerationJob (poll for completion)
    3. download_result(job_id) -> GenerationResult (local file path)
"""

from __future__ import annotations

import enum
import functools
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar

from kiln.daily_stats import counts_outside_service, record_generation_provider

if TYPE_CHECKING:
    from kiln.generation.job_records import JobRecord, JobRecordStore

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class GenerationStatus(enum.Enum):
    """Lifecycle states for a generation job."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class GenerationError(Exception):
    """Base exception for model generation errors."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class GenerationAuthError(GenerationError):
    """Raised when an API key is missing or invalid."""


class GenerationTimeoutError(GenerationError):
    """Raised when a generation job exceeds the maximum wait time."""


class GenerationValidationError(GenerationError):
    """Raised when a generated mesh fails validation checks."""


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class GenerationJob:
    """State of a generation job."""

    id: str
    provider: str
    prompt: str
    status: GenerationStatus
    progress: int = 0
    created_at: float = 0.0
    format: str = "stl"
    style: str | None = None
    error: str | None = None
    #: One line for each setting OpenSCAD would have ignored that Kiln read by
    #: the module's own name before building (:mod:`kiln.scad_settings`).
    settings_read: list[str] = field(default_factory=list)
    #: The code the part was built from, when Kiln corrected it; else None.
    corrected_source: str | None = None
    #: Sentences said with the part: one per ``echo("KILN NOTE: ...")`` the
    #: source wrote (a template that builds what was asked but has something
    #: to say about it), and :attr:`fast_engine_kept` when it is set.
    notes: list[str] = field(default_factory=list)
    #: The sentence said when the file is OpenSCAD's fast engine's although
    #: that engine left it open (:func:`kiln.openscad_runner.fast_engine_kept_sentence`);
    #: None otherwise.
    fast_engine_kept: str | None = None
    #: Set when :attr:`error` is Kiln's own sentence (a setting ignored, a
    #: part left out), so it is said as written; None otherwise.
    error_code: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        if not self.settings_read:  # said only when Kiln corrected the code
            data.pop("settings_read")
            data.pop("corrected_source")
        if not self.notes:
            data.pop("notes")
        if not self.fast_engine_kept:
            data.pop("fast_engine_kept")
        if not self.error_code:
            data.pop("error_code")
        return data


@dataclass
class GenerationResult:
    """Outcome of a completed generation job."""

    job_id: str
    provider: str
    local_path: str
    format: str
    file_size_bytes: int
    prompt: str
    #: The picture an image-to-3D job was made from ("" for any other job):
    #: the make is meant to look like it, so it is compared with it.
    source_image: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MeshValidationResult:
    """Outcome of mesh validation checks."""

    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # What a person should know that is not wrong with the file: pieces that
    # sit on each other, each closed, for one.
    notes: list[str] = field(default_factory=list)
    triangle_count: int = 0
    vertex_count: int = 0
    # Every piece is closed (watertight) and meets itself nowhere: each of
    # its edges is shared by exactly two of its triangles.  Separate pieces
    # in contact still count: each is closed, and a note says how they print.
    is_manifold: bool = False
    bounding_box: dict[str, float] | None = None
    # What a person is told about the surface (kiln.mesh_closure): the
    # sentences beside ``closed`` and ``manifold``.  Empty when the mesh was
    # not read.
    closure: dict[str, Any] = field(default_factory=dict)

    @property
    def closed_solid(self) -> bool:
        """Whether the mesh is a closed solid: it reads, and every piece of
        it is closed.  ``valid`` says only that the file reads as a mesh."""
        return bool(self.valid and self.is_manifold)

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "closed_solid": self.closed_solid}


@dataclass
class MeshAnalysis:
    """Detailed geometric and printability analysis of a 3D mesh."""

    triangle_count: int = 0
    vertex_count: int = 0
    is_manifold: bool = False
    bounding_box: dict[str, float] | None = None
    dimensions_mm: dict[str, float] | None = None
    volume_mm3: float = 0.0
    surface_area_mm2: float = 0.0
    center_of_mass: dict[str, float] | None = None
    connected_components: int = 0
    # How many separate solids those pieces print as: pieces that share a
    # surface or sink into one another are one (kiln.mesh_bodies).
    solid_count: int = 0
    degenerate_triangles: int = 0
    overhang_triangle_count: int = 0
    overhang_percentage: float = 0.0
    max_overhang_angle_deg: float = 0.0
    #: A quick 0-100 mesh check: watertight, loose parts, overhang
    #: angle and share, degenerate faces, size.  It is not the
    #: printability verdict, which judges an overhang by whether a slicer
    #: can print it.  It stays in the process like the printability rating
    #: (:data:`kiln.printability.RATING_KEYS`): :meth:`to_dict` leaves it
    #: out, so no reply carries it.
    mesh_check_score: int = 0
    printability_issues: list[str] = field(default_factory=list)
    #: Why this file cannot print as a part at all -- unreadable, empty,
    #: every triangle degenerate, or flat (every point in one plane) -- or
    #: ``None`` when it can.  Every print verdict asks this before judging anything else
    #: (:func:`kiln.generation.validation.unprintable_geometry_reason`).
    unprintable_geometry: str | None = None
    #: Whether the surface is closed, in the words every door says
    #: (:mod:`kiln.mesh_closure`); empty when the mesh was not read.
    closure: dict[str, Any] = field(default_factory=dict)

    def has_geometry(self) -> bool:
        """True when the analysis is about an actual mesh.

        ``analyze_mesh`` never raises — a file it cannot read comes back as
        this dataclass zeroed out, with the reason in
        :attr:`printability_issues`.  Callers that treat such a result as a
        real analysis end up reporting a valid file as an empty, broken
        mesh (0 triangles, "not manifold"), which is a misdiagnosis.  Check
        this first: False means "the INPUT could not be read," not "the
        mesh is bad."
        """
        return self.triangle_count > 0

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        # A rating stays in the process; see mesh_check_score.
        out.pop("mesh_check_score", None)
        return out


# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------


def _count_generation(provider: Any, job: Any) -> None:
    """Count one generation the provider ACCEPTED, under its own name.

    A job that came back already failed (a compile error, a rejected
    prompt) is not counted: the question this answers is which providers
    people's models actually come from.
    """
    if getattr(job, "status", None) is GenerationStatus.FAILED:
        return
    record_generation_provider(provider.name)


def _notes_arrival(download: Any) -> Any:
    """Wrap a provider's ``download_result`` so the file it returns gets
    its arrival note (:mod:`kiln.arrival`)."""

    @functools.wraps(download)
    def _download(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = download(self, *args, **kwargs)
        from kiln.arrival import note_generation

        note_generation(self, result)
        return result

    return _download


class GenerationProvider(ABC):
    """Abstract base for 3D model generation backends.

    Concrete providers must implement :meth:`generate`,
    :meth:`get_job_status`, and :meth:`download_result`.

    Every subclass's :meth:`generate` is counted in the daily usage stats
    under the provider's own :attr:`name`, and every file its
    :meth:`download_result` returns gets a note saying where it came from
    (see ``__init_subclass__``), so a provider added later is counted and
    noted with no further wiring.
    """

    #: The provider draws in millimeters, so the size a file arrives at is
    #: the size it was designed at.  Kiln sends Tripo and Meshy a prompt and
    #: never a size, so each picks its own scale and the file's size is not
    #: taken as millimeters.
    sets_real_size: ClassVar[bool] = False

    #: The model is drawn by a service outside this machine, so where it came
    #: from earns a note.  False for a provider that compiles code here: the
    #: code is its own record.
    drawn_elsewhere: ClassVar[bool] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Wrapped here rather than at each caller: the MCP tools, the CLI
        # and the pipelines all reach a provider their own way, and the
        # one thing they share is these methods.
        generate = cls.__dict__.get("generate")
        if callable(generate) and not getattr(generate, "__isabstractmethod__", False):
            cls.generate = counts_outside_service("generation", _count_generation)(generate)
        download = cls.__dict__.get("download_result")
        if callable(download) and not getattr(download, "__isabstractmethod__", False):
            cls.download_result = _notes_arrival(download)

    @property
    @abstractmethod
    def name(self) -> str:
        """Machine-readable identifier (e.g. ``"meshy"``)."""

    @property
    @abstractmethod
    def display_name(self) -> str:
        """Human-readable name (e.g. ``"Meshy"``)."""

    @abstractmethod
    def generate(
        self,
        prompt: str,
        *,
        format: str = "stl",
        style: str | None = None,
        **kwargs: Any,
    ) -> GenerationJob:
        """Submit a text-to-3D generation job.

        Args:
            prompt: Text description of the desired 3D model.
            format: Desired output format (``"stl"``, ``"obj"``, ``"glb"``).
            style: Optional style hint (provider-specific).
            **kwargs: Provider-specific options.

        Returns:
            A :class:`GenerationJob` with the job ID and initial status.

        Raises:
            GenerationError: If submission fails.
            GenerationAuthError: If credentials are missing or invalid.
        """

    @abstractmethod
    def get_job_status(self, job_id: str) -> GenerationJob:
        """Poll the status of a generation job.

        Args:
            job_id: Job ID returned by :meth:`generate`.

        Returns:
            Updated :class:`GenerationJob` with current status and progress.

        Raises:
            GenerationError: If the status check fails.
        """

    @abstractmethod
    def download_result(
        self,
        job_id: str,
        output_dir: str | None = None,
    ) -> GenerationResult:
        """Download the generated model to local storage.

        Args:
            job_id: Job ID of a completed generation job.
            output_dir: Directory to save the model file (default: a
                ``kiln_generated`` folder in ``kiln.output_paths.kiln_temp_dir``).

        Returns:
            A :class:`GenerationResult` with the local file path.

        Raises:
            GenerationError: If the download fails or the job is not complete.
        """

    def list_styles(self) -> list[str]:
        """Return available style options for this provider.

        Returns an empty list by default.  Override in providers that
        support style selection.
        """
        return []

    # ------------------------------------------------------------------
    # Job records (kiln.generation.job_records)
    # ------------------------------------------------------------------

    def _job_records(self) -> JobRecordStore:
        """The store this provider's jobs are kept in, for this call: the
        one a deployment supplies, else the provider's own memory.

        Resolved on every call, never cached: the store a call gets can
        depend on who is calling.  A supplied store that fails raises; it
        never falls back to this memory.
        """
        from kiln.generation.job_records import MemoryJobRecords, supplied_store_for

        supplied = supplied_store_for(self)
        if supplied is not None:
            return supplied
        if getattr(self, "_local_jobs", None) is None:
            # A provider whose constructor made none (a test double, a
            # subclass written before job records existed).
            self._local_jobs = MemoryJobRecords()
        return self._local_jobs

    def _known_job(self, store: JobRecordStore, job_id: str) -> JobRecord | None:
        """*store*'s record of *job_id*, or ``None``.

        A strict store's missing record is a job this caller never started:
        it is not found, and the service that ran it is not asked.
        """
        record = store.get(self.name, job_id)
        if record is None and store.strict:
            raise GenerationError(f"Job {job_id!r} not found.", code="JOB_NOT_FOUND")
        return record

    # ------------------------------------------------------------------
    # A finished file, fetched from the service's signed link
    # ------------------------------------------------------------------

    #: What a person is told when a signed link has run out; empty means the
    #: general sentence naming the service.
    expired_link_message: ClassVar[str] = ""

    #: The answers a signed link gives once it has run out.
    _EXPIRED_LINK_STATUSES: ClassVar[frozenset[int]] = frozenset({403, 404, 410})

    def _fetch_signed_file(self, url: str, path: str, *, timeout: int) -> None:
        """Write the file at the service's signed *url* to *path*.

        The link carries its own permission, so the request carries none of
        the person's: their key goes to the service's API only.  Every cloud
        provider fetches its finished files here
        (``kiln/tests/test_maker_downloads_carry_no_key.py``).
        """
        import requests

        service = self.display_name
        try:
            resp = requests.get(url, timeout=timeout, stream=True)
        except requests.ConnectionError:
            raise GenerationError(f"Kiln couldn't reach {service}'s download server.", code="CONNECTION_ERROR") from None
        except requests.Timeout:
            raise GenerationError(f"{service}'s file host timed out.", code="TIMEOUT") from None
        if resp.status_code in self._EXPIRED_LINK_STATUSES:
            raise GenerationError(
                self.expired_link_message
                or f"{service}'s download link for this job has expired; make it again to get a new one.",
                code="RESULT_EXPIRED",
            )
        if not resp.ok:
            raise GenerationError(f"{service}'s file host answered HTTP {resp.status_code}.", code="DOWNLOAD_ERROR")
        with open(path, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                fh.write(chunk)
