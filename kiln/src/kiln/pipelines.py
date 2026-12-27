"""Pre-validated print pipelines — named command sequences that chain
multiple operations into reliable one-shot workflows.

Each pipeline is a composable sequence of steps (slice, preflight,
upload, print, monitor) that handles errors at each stage and returns
a structured result.

Available pipelines:
    * **quick_print** — slice → preflight → upload → start print
    * **calibrate** — home → bed level → PID tune → report
    * **benchmark** — slice benchmark model → print → report stats

Pause/Resume:
    Pipelines can be paused between steps for agent inspection.
    Use ``PipelineExecution`` to wrap a pipeline run with pause, resume,
    abort, and retry capabilities.

Usage::

    from kiln.pipelines import quick_print, PipelineResult

    result = quick_print(
        model_path="/path/to/model.stl",
        printer_name="ender3",
    )
    if result.success:
        print(f"Print started: {result.job_id}")
"""

from __future__ import annotations

import enum
import logging
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from kiln import plain_words as _plain_words
from kiln import slicer_choice
from kiln.print_signoff import grant_from_record
from kiln.print_start_verdict import resolve_print_start
from kiln.printers.base import PrinterEngagementError
from kiln.quoted_text import fence
from kiln.several_filaments import APPROVAL_CODE
from kiln.spool_pick import CHANGED_CODE

if TYPE_CHECKING:
    from kiln.plugins.validation_pipeline_tools import PrintGate

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


def _not_ready(state: Any) -> str:
    """Why the printer is not ready, and what to do about it.

    ``Printer not ready: stale`` is true and useless.  The adapter has
    already worked out the remedy for every state it reports that way, so
    this passes it through rather than making the reader go and ask a
    different tool.
    """
    from kiln.printers.base import PrinterState, PrinterStatus

    if not isinstance(state, PrinterState):
        return "Printer not ready."
    if state.state is PrinterStatus.STALE:
        label = f"stale (last seen {state.effective_state.value})"
    else:
        label = state.state.value
    remedy = f" {state.remedy}" if state.remedy else ""
    return f"Printer not ready: {label}.{remedy}"


@dataclass
class PipelineStep:
    """Result of a single step in a pipeline."""

    name: str
    success: bool
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    duration_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "name": self.name,
            "success": self.success,
            "message": self.message,
            "duration_seconds": round(self.duration_seconds, 2),
        }
        if self.data:
            d["data"] = self.data
        return d


@dataclass
class PipelineResult:
    """Outcome of a full pipeline execution."""

    pipeline: str
    success: bool
    message: str = ""
    steps: list[PipelineStep] = field(default_factory=list)
    job_id: str | None = None
    total_duration_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "pipeline": self.pipeline,
            "success": self.success,
            "message": self.message,
            "job_id": self.job_id,
            "total_duration_seconds": round(self.total_duration_seconds, 2),
            "steps": [s.to_dict() for s in self.steps],
        }
        # The slice step buries the mesh the stage should show two levels
        # down, where the stage's one-level scan cannot see it.  Lift it.
        for step in self.steps:
            staged = (step.data or {}).get("stage_mesh_path")
            if staged:
                d["stage_mesh_path"] = staged
                break
        # What the slice did about supports that changes what prints opens
        # the reply, once.
        for step in self.steps:
            supports = (step.data or {}).get("supports")
            first = supports.get("said_first") if isinstance(supports, dict) else None
            if first:
                if first not in d["message"]:
                    d["message"] = f"{first} {d['message']}".strip()
                break
        # Which filament the print used, and how Kiln knew, at the top of the
        # reply where every slicing door says it (kiln.recorded_version).
        for step in self.steps:
            used = (step.data or {}).get("material_used")
            if used:
                d["material_used"] = used
                break
        # A refusal answered whole in its own sentence has its code beside it.
        stopped = (self.steps[-1].data or {}).get("code") if self.steps and not self.success else None
        if stopped in _SAID_WHOLE_CODES:
            d["code"] = stopped
        # Which slicer made the file and why, and another one here that would suit it better.
        return slicer_choice.on_reply(d, *(step.data or {} for step in self.steps))


#: Refusals whose own sentence is the whole answer: it says what was made, if anything, and what to do next.
_SAID_WHOLE_CODES = frozenset({APPROVAL_CODE, CHANGED_CODE, slicer_choice.NOT_HERE})


def _start_print_step_message(verdict: Any, remote_name: str) -> str:
    """The start_print step's one-line message, matching its verdict.

    Both pipelines that start a print say the same three things, so they say
    them from one place — a step that reports "Print started" whatever the
    printer answered, including when it answered nothing, lies.
    """
    if verdict.confirmed:
        return f"Print started: {fence(remote_name)}"
    if verdict.ok:
        return f"Print command accepted, not yet confirmed running: {fence(remote_name)}"
    if verdict.code in _SAID_WHOLE_CODES:
        return verdict.message
    return f"Printer did not start {fence(remote_name)}. {verdict.message}"


# ---------------------------------------------------------------------------
# Pipeline state machine
# ---------------------------------------------------------------------------


class PipelineState(enum.Enum):
    """State of a pipeline execution."""

    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    ABORTED = "aborted"


# Module-level registry of active executions
_executions: dict[str, PipelineExecution] = {}  # type: ignore[name-defined]  # forward ref


@dataclass
class _StepDef:
    """Definition of a pipeline step (callable + metadata)."""

    name: str
    fn: Callable[..., PipelineStep]
    fatal: bool = True  # If True, a failure stops the pipeline


class PipelineExecution:
    """Wraps a pipeline run with pause, resume, abort, and retry support.

    Each execution tracks the pipeline name, step definitions, current
    position, state, and accumulated results.  The execution is
    registered in the module-level ``_executions`` dict automatically.
    """

    def __init__(
        self,
        pipeline_name: str,
        step_defs: list[_StepDef],
        *,
        pause_after_step: int | None = None,
    ) -> None:
        self.execution_id: str = secrets.token_hex(8)
        self.pipeline_name: str = pipeline_name
        self.step_defs: list[_StepDef] = step_defs
        self.current_step: int = 0
        self.state: PipelineState = PipelineState.RUNNING
        self.steps: list[PipelineStep] = []
        self.start_time: float = time.time()
        self.pause_after_step: int | None = pause_after_step
        self._pause_requested: bool = False

        # Register
        _executions[self.execution_id] = self

    # -- Control methods ---------------------------------------------------

    def pause(self) -> None:
        """Request pause at the next step boundary."""
        if self.state == PipelineState.RUNNING:
            self._pause_requested = True

    def resume(self) -> PipelineResult:
        """Resume from the current step after a pause."""
        if self.state != PipelineState.PAUSED:
            return self._build_result(
                success=False,
                message=f"Kiln can't resume this: it is {self.state.value}.",
            )
        self.state = PipelineState.RUNNING
        self._pause_requested = False
        return self._run_from_current()

    def abort(self) -> PipelineResult:
        """Abort the pipeline."""
        self.state = PipelineState.ABORTED
        return self._build_result(
            success=False,
            message="Pipeline aborted by user.",
        )

    def retry_step(self, step_index: int) -> PipelineResult:
        """Re-run a specific failed step, then continue from there.

        :param step_index: Zero-based index of the step to retry.
        """
        if step_index < 0 or step_index >= len(self.step_defs):
            return self._build_result(
                success=False,
                message=f"Invalid step index: {step_index} (pipeline has {len(self.step_defs)} steps)",
            )

        if step_index < len(self.steps) and self.steps[step_index].success:
            return self._build_result(
                success=False,
                message=f"Step {step_index} ('{self.step_defs[step_index].name}') did not fail — nothing to retry.",
            )

        # Reset position to the failed step and re-run from there
        self.current_step = step_index
        # Trim steps back to just before the retry point
        self.steps = self.steps[:step_index]
        self.state = PipelineState.RUNNING
        self._pause_requested = False
        return self._run_from_current()

    # -- Execution engine --------------------------------------------------

    def run(self) -> PipelineResult:
        """Execute the pipeline from the beginning."""
        return self._run_from_current()

    def _run_from_current(self) -> PipelineResult:
        """Execute steps starting from ``self.current_step``."""
        while self.current_step < len(self.step_defs):
            # Check for pause/abort before executing next step
            if self.state == PipelineState.ABORTED:
                return self._build_result(
                    success=False,
                    message="Pipeline aborted.",
                )

            if self._pause_requested:
                self.state = PipelineState.PAUSED
                self._pause_requested = False
                return self._build_result(
                    success=True,
                    message=f"Paused before step {self.current_step} ('{self.step_defs[self.current_step].name}')",
                )

            step_def = self.step_defs[self.current_step]
            try:
                step_result = step_def.fn()
            except Exception as exc:
                step_result = PipelineStep(
                    name=step_def.name,
                    success=False,
                    message=_plain_words.sentence(exc),
                )

            self.steps.append(step_result)
            self.current_step += 1

            if not step_result.success and step_def.fatal:
                self.state = PipelineState.FAILED
                said_whole = (step_result.data or {}).get("code") in _SAID_WHOLE_CODES
                return self._build_result(
                    success=False,
                    message=step_result.message if said_whole else f"The pipeline stopped at {step_def.name}: {step_result.message}",
                )

            # Check auto-pause after completing this step
            if (
                self.pause_after_step is not None
                and (self.current_step - 1) == self.pause_after_step
                and self.current_step < len(self.step_defs)
            ):
                self.state = PipelineState.PAUSED
                self.pause_after_step = None  # One-shot: don't re-trigger on resume
                return self._build_result(
                    success=True,
                    message=f"Paused after step {self.current_step - 1} ('{step_def.name}')",
                )

        self.state = PipelineState.COMPLETED
        return self._build_result(success=True, message="Pipeline completed.")

    def _build_result(self, *, success: bool, message: str) -> PipelineResult:
        return PipelineResult(
            pipeline=self.pipeline_name,
            success=success,
            message=message,
            steps=list(self.steps),
            total_duration_seconds=time.time() - self.start_time,
        )

    # -- Introspection -----------------------------------------------------

    def status_dict(self) -> dict[str, Any]:
        """Return current execution state as a dict."""
        completed = [s.to_dict() for s in self.steps]
        next_step_name: str | None = None
        if self.current_step < len(self.step_defs):
            next_step_name = self.step_defs[self.current_step].name

        return {
            "execution_id": self.execution_id,
            "pipeline": self.pipeline_name,
            "state": self.state.value,
            "current_step": self.current_step,
            "total_steps": len(self.step_defs),
            "next_step": next_step_name,
            "completed_steps": completed,
        }


# ---------------------------------------------------------------------------
# Execution registry helpers
# ---------------------------------------------------------------------------


def get_execution(execution_id: str) -> PipelineExecution | None:
    """Look up an active pipeline execution by ID."""
    return _executions.get(execution_id)


def list_executions() -> list[dict[str, Any]]:
    """Return summary of all tracked executions."""
    return [ex.status_dict() for ex in _executions.values()]


# ---------------------------------------------------------------------------
# Shared step helpers
# ---------------------------------------------------------------------------


def _resolve_pipeline_adapter(printer_name: str | None) -> Any:
    """Resolve the adapter a pipeline step should talk to.

    Never reach for the raw ``kiln.server`` registry global here: it stays
    ``None`` until the server's registry initializer runs, and a step that
    reads it directly raises, has the exception swallowed into a failed
    "Upload failed" step, and fails every pipeline upload with a registered
    printer.  This is the shared door for the pipelines (the same one
    ``retry_print_with_fix`` uses): ``_resolve_adapter`` initializes the
    registry, handles the default-printer case for a falsy name, and falls
    back to config.yaml.
    """
    from kiln.server import _resolve_adapter

    return _resolve_adapter(printer_name)


def _run_stability_check(model_path: str, ctx: dict[str, Any]) -> PipelineStep:
    """Ask whether the model stays put on the plate, and say what came back.

    Never fails the pipeline.  ``ctx["stability_warning"]`` is the sentence
    to show: the warning for a model at risk, or that the model was not
    checked and why.  It is ``None`` only for a model that was checked and
    stays put, and for a file that is not a model.
    """
    step_start = time.time()

    # Only check mesh files — skip pre-sliced gcode/3mf
    if not model_path.lower().endswith((".stl", ".obj")):
        ctx["stability_warning"] = None
        return PipelineStep(
            name="stability_check",
            success=True,
            message="Skipped: not a model file.",
            duration_seconds=time.time() - step_start,
        )

    try:
        from kiln.auto_orient import check_stability

        result = check_stability(
            model_path,
            material=str(ctx.get("material") or ""),
            printer=str(ctx.get("printer_name") or ctx.get("printer_id") or ""),
            brief=True,
        )
    except Exception as exc:
        logger.debug("Stability check did not run: %s", exc, exc_info=True)
        ctx["stability_warning"] = _STABILITY_NOT_CHECKED
        return PipelineStep(
            name="stability_check",
            success=True,
            message=_STABILITY_NOT_CHECKED,
            data={"checked": False, "stable": None, "level": ""},
            duration_seconds=time.time() - step_start,
        )
    ctx["stability_warning"] = None if result.stable else result.recommendation
    if result.checked and not result.stable:
        logger.warning("Stability check: %s", result.level)
    return PipelineStep(
        name="stability_check",
        success=True,
        message=result.recommendation,
        data={"checked": result.checked, "stable": result.stable, "level": result.level},
        duration_seconds=time.time() - step_start,
    )


#: Said when the check itself could not run on this file.
_STABILITY_NOT_CHECKED = (
    "Kiln did not check whether this model stays put on the plate while it prints. "
    "That is not a pass: look at how tall it is for what it stands on before you start."
)


def _loaded_material(adapter: Any, material: str | None) -> str | None:
    """The spool *adapter* reports loaded, asked only when nothing was declared."""
    if material or adapter is None:
        return None
    from kiln.slicer_filament import loaded_filament_type

    return loaded_filament_type(adapter)


def _owner_asks(
    soft_nozzle_confirmed: Any, filament_map: Any, mixed_nozzle_experiment: Any = False, speed_by_height: Any = None,
    swap_spools: Any = False,
) -> dict[str, Any]:
    """:func:`kiln.slicer.owner_asks`, imported when a pipeline slices."""
    from kiln.slicer import owner_asks

    return owner_asks(
        soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment, speed_by_height=speed_by_height,
        swap_spools=swap_spools,
    )


def _slice_step_data(result: Any) -> dict[str, Any]:
    """What a slice step records: the file, the slicer, why it was that one
    and another here that would suit the job better, the filament it was
    weighed with, the nozzle it was sliced for, whether it carries supports,
    the colors a multicolor file asked for that the slice prints in fewer
    filaments (its sentence is in the step's message too), the spool swaps
    the print stops for or the plan offered, where each filament's color
    came from, and Kiln's notes on a slice that irons."""
    data: dict[str, Any] = {
        "output_path": result.output_path, "slicer": result.slicer, **slicer_choice.said_of(result),
    }
    ironing = getattr(result, "ironing", None)
    if ironing is not None:
        data["ironing"] = ironing
    staged = getattr(result, "stage_mesh_path", None)
    if staged:
        data["stage_mesh_path"] = staged
    filament = getattr(result, "filament", None)
    if filament is not None:
        data["filament"] = filament.to_dict()
    nozzle = getattr(result, "nozzle", None)
    if nozzle:
        data["nozzle"] = nozzle
    supports = getattr(result, "supports", None)
    if supports is not None:
        data["supports"] = supports.to_dict()
    soft = getattr(result, "soft_nozzle", None)
    if isinstance(soft, dict):
        data["soft_nozzle"] = soft
    speeds = getattr(result, "speed_by_height", None)
    if isinstance(speeds, dict):
        data["speed_by_height"] = speeds
    flattened = getattr(result, "multicolor_flattened", None)
    if isinstance(flattened, dict):
        data["multicolor_flattened"] = flattened
    swaps = getattr(result, "color_swaps", None)
    if isinstance(swaps, dict):
        data["color_swaps"] = swaps
    sources = getattr(result, "slot_colors", None)
    if isinstance(sources, list):
        data["slot_colors"] = sources
    tower = getattr(result, "prime_tower", None)
    if isinstance(tower, dict):
        data["prime_tower"] = tower
    return data


def _failed_slice_step(exc: Exception, step_start: float) -> PipelineStep:
    """The slice step when the slicer raised.  A speed-by-height wish that
    could not be planned or applied keeps its code and ranges in the data,
    so a caller can say which wish was refused; nothing is sliced without
    it.  A slicer that is not on this computer is the whole answer, in its
    own sentence and under its own code."""
    from kiln.slicer import SlicerNotFoundError
    from kiln.speed_by_height import SpeedByHeightError

    if isinstance(exc, SlicerNotFoundError):
        return PipelineStep(
            name="slice", success=False, message=_plain_words.sentence(exc), data={"code": exc.code},
            duration_seconds=time.time() - step_start,
        )
    data: dict[str, Any] | None = None
    if isinstance(exc, SpeedByHeightError):
        data = {"code": exc.code, "error": str(exc)}
        if exc.ranges:
            data["ranges"] = list(exc.ranges)
    return PipelineStep(
        name="slice",
        success=False,
        message=f"The slicing didn't finish: {_plain_words.said(exc)}.",
        data=data,
        duration_seconds=time.time() - step_start,
    )


def _refused_step(name: str, err: dict[str, Any], step_start: float) -> PipelineStep:
    """A step the plate refused: the sentence is the message, the gate's own
    fields (the plate, spots, occupancy, the verdict) ride the data."""
    data: dict[str, Any] = {"error": err.get("error")}
    for key in ("plate", "spots", "occupancy", "placement"):
        if key in err:
            data[key] = err[key]
    return PipelineStep(
        name=name,
        success=False,
        message=str((err.get("error") or {}).get("message") or f"{name} refused"),
        data=data,
        duration_seconds=time.time() - step_start,
    )


def _spool_step(
    decision: dict[str, Any], step_start: float, *, model_path: str,
    printer_name: str | None, material: str | None, identity: dict[str, str] | None = None,
    slicer: str | None = None,
) -> PipelineStep:
    """The start step for a print the loaded spools cannot supply: the gate's
    sentence, and its choices carried out by ``run_reslice_and_print`` (a
    slot) and ``reprint_with_material`` (another plastic, with *identity*),
    each with the *slicer* the person named for this print."""
    from kiln.server import _mapping_of, _slicer_again, _spool_calls, _swap_call

    said = list(decision.get("warnings") or [])
    data: dict[str, Any] = {"ams_plan": decision.get("plan"), "ams_warnings": said}
    if decision.get("code"):
        data["code"] = decision.get("code")
    if decision.get("options"):
        here = {"printer_name": printer_name} if printer_name else {}
        data["options"] = _spool_calls(
            decision["options"],
            print_from=lambda o: {"tool": "run_reslice_and_print", "arguments": {
                "model_path": model_path, **here, **_slicer_again("run_reslice_and_print", slicer),
                **({"material": material} if material else {}), "ams_mapping": _mapping_of(o)}},
            reslice=lambda o, asked: _swap_call(
                o, asked, file_path=model_path, here={**here, **slicer_choice.named_again(slicer)}, ids=identity),
        )
    return PipelineStep(
        name="start_print",
        success=False,
        message=" ".join(said) if decision.get("options") else "Not started: " + " ".join(said),
        duration_seconds=time.time() - step_start,
        data=data,
    )


def _held_by_its_slots(
    adapter: Any, sliced_path: str, step_start: float, *, model_path: str, printer_name: str | None,
    material: str | None, use_ams: bool | None, ams_mapping: list[int] | None, identity: dict[str, str] | None = None,
    slicer: str | None = None,
) -> PipelineStep | None:
    """The start step of a print its loaded slots cannot feed, answered
    before the file is sent (:func:`kiln.server._tool_slots_first`); ``None``
    when nothing holds it."""
    from kiln.server import _tool_slots_first

    held = _tool_slots_first(adapter, sliced_path, material=material, use_ams=use_ams, ams_mapping=ams_mapping)
    if held is None:
        return None
    return _spool_step(
        held, step_start, model_path=model_path, printer_name=printer_name, material=material, identity=identity,
        slicer=slicer,
    )


def _start_refused_step(
    adapter: Any, step_start: float, *, file_name: str | None = None, local_path: str | None = None,
) -> PipelineStep | None:
    """The start step's plate gate: a plate that still holds the last print
    is never started onto (:func:`kiln.plate_state.start_refusal`).  A file
    wrapped with the quiet-start plan for this very plate passes here and
    is judged by the pre-print gate against the printer, live."""
    from kiln.plate_state import start_refusal

    block = start_refusal(adapter, file_name=file_name, local_path=local_path) if adapter is not None else None
    return _refused_step("start_print", block, step_start) if block else None


def _trays_named(use_ams: bool | None, ams_mapping: list[int] | None) -> list[int] | None:
    """The slots a call names to print from, none of them for a print fed from outside the
    filament units; ``None`` when it leaves them to Kiln."""
    return [] if use_ams is False else ams_mapping or None


def _slice_step(
    *,
    model_path: str,
    effective_pid: str | None,
    printer_name: str | None,
    adapter: Any,
    placement: Any,
    profile: str | None,
    step_start: float,
    copies: int | None = None,
    spacing_mm: float = 10.0,
    identity: dict[str, str] | None = None,
    **slice_kwargs: Any,
) -> tuple[PipelineStep, str | None]:
    """The slice step every pipeline shares, on the same step every slice
    tool uses (:func:`kiln.plugins.slicer_tools._placed_slice`): the plate
    gate, the slicer, the second verdict on the sliced file.

    *copies* and *spacing_mm* go to the plate gate (two or more fill the
    plate; the step's data then carries ``copies``), never the slicer.

    The filament is settled the way every slicing door settles it
    (:func:`kiln.recorded_version.settle_material`): the one named, else the
    spool the printer reports loaded, else what the kept version the model
    is (*identity*, else the model's own bytes) was saved with; the step's
    data says which under ``material_used``.

    Returns ``(step, gcode_path)``; a refused step carries no G-code and,
    being fatal, stops the pipeline.  Raises whatever the slicer raises,
    for the caller's own failed-step wording.
    """
    from kiln import recorded_version as _recorded
    from kiln.plugins.slicer_tools import _attach_placement, _placed_slice

    ids = identity or {}
    kept = _recorded.of_print(design_id=ids.get("design_id"), version_id=ids.get("version_id"), file_path=model_path)
    made_of = _recorded.settle_material(slice_kwargs.get("material"), kept, loaded=slice_kwargs.get("loaded_material"))
    if made_of.source == _recorded.FROM_RECORD:
        slice_kwargs["material"] = made_of.material
    result, err, info = _placed_slice(
        model_path, effective_printer_id=effective_pid, printer_name=printer_name,
        placement=placement, profile_path=profile, adapter=adapter,
        # Every pipeline goes on to send and start what it slices.
        copies=copies, spacing_mm=spacing_mm, starts_nothing=False, **slice_kwargs,
    )
    if err is not None:
        return _refused_step("slice", err, step_start), None
    data = _slice_step_data(result)
    _attach_placement(data, info["placement"])
    _recorded.say(data, made_of)
    # The quiet start's plan and the lift floor ride the step for the
    # upload step to wrap with; every pipeline copies them into its ctx.
    data["quiet_start"] = info.get("quiet_start")
    data["lift_floor_mm"] = info.get("lift_floor_mm")
    step = PipelineStep(
        name="slice",
        success=True,
        message=result.message,
        data=data,
        duration_seconds=time.time() - step_start,
    )
    return step, result.output_path


def _validate_mesh_step(
    model_path: str, *, printer_id: str, label: str,
) -> tuple[PipelineStep, PrintGate]:
    """Every pipeline's validate_mesh step, from the one shared print gate.

    The step fails, and the pipeline stops, whenever the gate refuses --
    including when the check could not run at all, which each pipeline used
    to log and print through.

    :returns: ``(step, gate)`` -- the step to record and the gate it came
        from, whose ``path`` is the mesh to slice.
    """
    from kiln.plugins._validation_pipeline_internals import ready_phrase
    from kiln.plugins.validation_pipeline_tools import gate_for_print

    step_start = time.time()
    gate = gate_for_print(model_path, printer_id=printer_id)
    data = gate.summary or {}
    if gate.reason:
        if gate.report is not None:
            data["next_action"] = gate.report.get("next_action")
        message = gate.refusal
    elif gate.report is None:
        message = f"Validation skipped (unsupported format {os.path.splitext(model_path)[1].lower()})"
    else:
        if gate.path != model_path:
            logger.info("%s: using validated path %s", label, gate.path)
        message = ready_phrase(gate.report)
    step = PipelineStep(
        name="validate_mesh",
        success=gate.reason is None,
        message=message,
        data=data,
        duration_seconds=time.time() - step_start,
    )
    return step, gate


def _target_printer_id(printer_id: str | None, printer_name: str | None) -> str | None:
    """The printer-model id EVERY step of an aimed pipeline should use.

    A pipeline is one job aimed at one machine, so the profile it slices
    with, the bed it is measured against and the firmware limits its
    G-code is scanned for have to name the same printer, including when
    the caller aims by ``printer_name`` alone.

    Resolved through the server's one resolver so a pipeline and a
    single-shot tool cannot disagree about what a printer is.  Falls
    back to the caller's own ``printer_id`` if the server module is
    unavailable (import cycles during partial initialization).
    """
    try:
        import kiln.server as _server

        return _server._resolve_printer_profile_id(printer_id, printer_name)
    except Exception as exc:  # noqa: BLE001 — resolution is best-effort
        logger.debug("Target printer resolution failed: %s", exc)
        return printer_id


def _safety_check_step(
    ctx: dict[str, Any],
    *,
    effective_pid: str | None,
    printer_name: str | None,
    prepare: Callable[[Any], tuple[str, bool]],
) -> PipelineStep:
    """The G-code safety scan on the file the upload step will send.

    The file is made here -- *prepare* wraps a Bambu target's G-code as a
    3MF -- and scanned through the reader every upload door shares
    (``kiln.printers.print_file_scan``), so the step judges the bytes the
    printer runs.  The upload step sends ``ctx["upload_path"]``, which
    carries this scan, and the adapter's upload wrapper reads it rather
    than scanning the same file again.  When the printer cannot be reached
    the sliced G-code is scanned, and the upload step reports the printer.
    """
    if not ctx["gcode_path"]:
        return PipelineStep(
            name="safety_check",
            success=True,
            message="Skipped: no `gcode_path`.",
        )
    step_start = time.time()
    try:
        from kiln.printers.base import upload_scan_target
        from kiln.printers.print_file_scan import dialect_for, refusal_sentence, scan_for_upload

        path, adapter, wrapped = ctx["gcode_path"], None, False
        try:
            adapter = ctx.get("adapter") or _resolve_pipeline_adapter(printer_name)
            path, wrapped = prepare(adapter)
        except Exception:  # noqa: BLE001 — the upload step reports an unreachable printer
            path, adapter = ctx["gcode_path"], None
        printer_id = effective_pid or (upload_scan_target(adapter) if adapter is not None else None)
        path, scan = scan_for_upload(
            path, printer_id=printer_id, dialect=dialect_for(getattr(adapter, "name", None), path=path),
        )
        if adapter is not None:
            ctx["adapter"] = adapter
            ctx["upload_path"], ctx["wrapped_3mf"] = path, wrapped
        valid = scan is None or scan.valid
        warnings = scan.warnings if scan is not None else []
        return PipelineStep(
            name="safety_check",
            success=valid,
            message=(
                f"Passed: {len(warnings)} warnings"
                if valid
                else "BLOCKED: " + refusal_sentence(path, scan, verb="uploaded", printer_id=printer_id)
            ),
            data={
                "valid": valid,
                "warnings": warnings[:5],
                "errors": scan.errors[:5] if scan is not None else [],
            },
            duration_seconds=time.time() - step_start,
        )
    except Exception as exc:
        logger.exception("G-code safety validation failed")
        return PipelineStep(
            name="safety_check",
            success=False,
            message=f"Kiln couldn't safety-check the G-code: {_plain_words.said(exc)}.",
            duration_seconds=time.time() - step_start,
        )


# ---------------------------------------------------------------------------
# quick_print pipeline
# ---------------------------------------------------------------------------


def quick_print(
    *,
    model_path: str,
    printer_name: str | None = None,
    printer_id: str | None = None,
    profile_path: str | None = None,
    slicer_path: str | None = None,
    pause_after_step: int | None = None,
    material: str | None = None,
    use_ams: bool | None = None,
    ams_mapping: list[int] | None = None,
    skip_validation: bool = False,
    signoff: dict[str, Any] | None = None,
    placement: str | list[float] | None = None,
    soft_nozzle_confirmed: bool = False,
    mixed_nozzle_experiment: bool = False,
    filament_map: list[int] | None = None,
    keep_record: bool | None = None,
    speed_by_height: Any = None,
    swap_spools: bool = False,
) -> PipelineResult:
    """Validate → slice → preflight → upload → start print in one call.

    ``soft_nozzle_confirmed`` is the owner's word to print anyway a slice
    refused with ``ABRASIVE_ON_SOFT_NOZZLE``; ``filament_map`` is the nozzle
    each filament prints from on a printer with more than one nozzle;
    ``mixed_nozzle_experiment`` is the person's yes, for this print, to a
    slice refused with ``MULTI_NOZZLE_MIXED_SIZES``
    (:func:`kiln.slicer.slice_file`, all three).

    ``speed_by_height`` is the person's own speeds for height ranges of the
    part, or ``"kiln"`` for Kiln to choose them for this printer
    (:func:`kiln.slicer.slice_file`).  ``swap_spools`` is the person's word
    to print a file of several filaments with spool swaps on a printer that
    holds one spool (:func:`kiln.slicer.slice_file`).  The slice step's data carries what
    each range commands under ``speed_by_height``; a wish that cannot be
    planned or applied fails the slice step with its ``code``, and nothing
    is sliced or printed without it.

    ``placement`` is where the part goes when the plate still holds the
    last print (``[x, y]`` in mm, a named region, or ``"keep"``); omitted,
    an occupied plate refuses at the slice step and lists the spots that
    would work.  Same gate as ``slice_model``.

    The pipeline pre-tests the mesh for printability before slicing
    (manifold, walls, overhangs, bridges, bed-fit, material).  Auto-repairs
    non-manifold meshes; the slicer runs against the repaired path.  Designs
    that fail the gate are blocked at the validation step with a clear
    next_action — they never reach the printer.

    Args:
        model_path: Path to input model (STL, 3MF, etc.).
        printer_name: Registered printer name in fleet. If omitted,
            uses the default printer.
        printer_id: Printer model ID for auto-selecting slicer profile
            and safety validation. E.g. ``"ender3"``, ``"bambu_x1c"``.
        profile_path: Explicit slicer profile path. If omitted and
            ``printer_id`` is given, the bundled profile is used.
        slicer_path: The slicer the person named for this print; with none,
            their default (:mod:`kiln.slicer_choice`).
        pause_after_step: Auto-pause after completing step N (0-indexed).
            When ``None``, the pipeline runs to completion synchronously.
        skip_validation: Bypass the pre-print validation step.  Defaults
            to False — designs are pre-tested for printability before
            they reach the printer.  Use True only for already-validated
            inputs or pre-sliced 3MFs the validator can't introspect.

    Returns:
        :class:`PipelineResult` with step-by-step outcomes.
    """
    # Shared mutable state between step closures.
    # ctx["model_path"] is the EFFECTIVE path used by downstream steps —
    # the validation step may update it to point at an auto-repaired or
    # auto-scaled mesh.
    ctx: dict[str, Any] = {
        "signoff": signoff,
        "keep_record": keep_record if isinstance(keep_record, bool) else None,
        "effective_profile": profile_path,
        "gcode_path": None,
        "adapter": None,
        "remote_name": None,
        "model_path": model_path,
        "validation_report": None,
    }
    effective_pid = _target_printer_id(printer_id, printer_name)

    def _validate_mesh() -> PipelineStep:
        if skip_validation:
            return PipelineStep(
                name="validate_mesh",
                success=True,
                message="Validation skipped (`skip_validation=True`).",
            )
        step, gate = _validate_mesh_step(
            model_path, printer_id=effective_pid or "", label="quick_print",
        )
        ctx["validation_report"] = gate.report
        if not gate.reason:
            ctx["model_path"] = gate.path
        return step

    def _resolve_profile() -> PipelineStep:
        if ctx["effective_profile"]:
            return PipelineStep(
                name="resolve_profile",
                success=True,
                message="Using explicit profile",
            )
        if not effective_pid:
            return PipelineStep(
                name="resolve_profile",
                success=True,
                message="No slicer profile needed.",
            )
        step_start = time.time()
        try:
            from kiln.slicer_profiles import resolve_slicer_profile

            ctx["effective_profile"] = resolve_slicer_profile(effective_pid, printer_name=printer_name)
            return PipelineStep(
                name="resolve_profile",
                success=True,
                message=f"Using bundled profile for {effective_pid}",
                data={"profile_path": ctx["effective_profile"], "printer_id": effective_pid},
                duration_seconds=time.time() - step_start,
            )
        except Exception as exc:
            return PipelineStep(
                name="resolve_profile",
                success=False,
                message=f"Kiln couldn't pick a slicer profile: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )

    def _slice() -> PipelineStep:
        step_start = time.time()
        try:
            from kiln.printers.upload_prep import slice_overrides_for_adapter
            from kiln.slicer_profiles import profile_with_overrides

            # A printer that uploads a wrapped 3MF needs the gcode sliced
            # for it (relative E, no slicer start/end block).  Decided from
            # the TARGET adapter, before the slicer runs, by the same helper
            # the upload step uses — so the two halves cannot disagree.
            slice_profile = ctx["effective_profile"]
            try:
                ctx["adapter"] = _resolve_pipeline_adapter(printer_name)
                prep = slice_overrides_for_adapter(ctx["adapter"])
                if prep:
                    slice_profile = profile_with_overrides(slice_profile, prep)
            except Exception:  # noqa: BLE001 — the upload step reports an unreachable printer
                pass

            # The density the slicer weighs the print with: the declared
            # material, else the spool the target reports loaded, else PLA
            # -- and the step says which (kiln.slicer_filament).  The
            # shared step also asks whether the plate still holds a part.
            step, ctx["gcode_path"] = _slice_step(
                model_path=ctx["model_path"],
                effective_pid=effective_pid,
                printer_name=printer_name,
                adapter=ctx.get("adapter"),
                placement=placement,
                profile=slice_profile,
                step_start=step_start,
                slicer_path=slicer_path,
                material=material,
                loaded_material=_loaded_material(ctx.get("adapter"), material),
                trays=_trays_named(use_ams, ams_mapping),
                **_owner_asks(
                    soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment, speed_by_height=speed_by_height,
                    swap_spools=swap_spools,
                ),
            )
            ctx["quiet_start"] = (step.data or {}).get("quiet_start")
            ctx["lift_floor_mm"] = (step.data or {}).get("lift_floor_mm")
            return step
        except Exception as exc:
            return _failed_slice_step(exc, step_start)

    def _prepare(adapter: Any) -> tuple[str, bool]:
        # Bambu printers take a wrapped 3MF, not raw gcode: uploading the
        # .gcode starts a job the firmware ignores.  The wrap goes through
        # the one helper every print door shares.
        from kiln.printers.upload_prep import prepare_upload_for_adapter

        model = ctx.get("model_path") or ""
        return prepare_upload_for_adapter(
            adapter,
            ctx["gcode_path"],
            stl_paths=[model] if model.lower().endswith(".stl") else None,
            quiet_start=ctx.get("quiet_start"),
            lift_floor_mm=ctx.get("lift_floor_mm"),
        )

    def _safety_check() -> PipelineStep:
        return _safety_check_step(
            ctx, effective_pid=effective_pid, printer_name=printer_name, prepare=_prepare,
        )

    def _upload() -> PipelineStep:
        step_start = time.time()
        try:
            # The file the safety step made and scanned, carrying its scan.
            if ctx.get("upload_path"):
                adapter, upload_path, wrapped = ctx["adapter"], ctx["upload_path"], ctx["wrapped_3mf"]
            else:
                adapter = _resolve_pipeline_adapter(printer_name)
                ctx["adapter"] = adapter
                upload_path, wrapped = _prepare(adapter)
            if held := _held_by_its_slots(
                adapter, upload_path, step_start, model_path=model_path, printer_name=printer_name,
                material=material, use_ams=use_ams, ams_mapping=ams_mapping, slicer=slicer_path,
            ):
                return held
            upload_result = adapter.upload_file(upload_path)
            remote_name = getattr(upload_result, "file_name", None) or os.path.basename(upload_path)
            ctx["remote_name"] = remote_name
            ctx["local_3mf_path"] = upload_path if wrapped else None
            return PipelineStep(
                name="upload",
                success=True,
                message=f"Uploaded {remote_name}",
                data={"remote_name": remote_name, "wrapped_3mf": wrapped},
                duration_seconds=time.time() - step_start,
            )
        except Exception as exc:
            return PipelineStep(
                name="upload",
                success=False,
                message=f"The upload didn't finish: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )

    def _preflight() -> PipelineStep:
        step_start = time.time()
        try:
            adapter = ctx["adapter"]
            if adapter is None:
                return PipelineStep(
                    name="preflight",
                    success=False,
                    message="No adapter available (upload step may have failed)",
                    duration_seconds=time.time() - step_start,
                )
            state = adapter.get_state()
            checks_passed = state.connected and state.state.value == "idle"
            return PipelineStep(
                name="preflight",
                success=checks_passed,
                message="Printer ready" if checks_passed else _not_ready(state),
                data={"connected": state.connected, "status": state.state.value},
                duration_seconds=time.time() - step_start,
            )
        except Exception as exc:
            return PipelineStep(
                name="preflight",
                success=False,
                message=f"The pre-print check didn't finish: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )

    def _start_print() -> PipelineStep:
        step_start = time.time()
        try:
            adapter = ctx["adapter"]
            remote_name = ctx["remote_name"]
            # A plate that still holds the last print is never started onto;
            # a file planned beside it the quiet way is judged at the gate.
            if refused := _start_refused_step(
                adapter, step_start, file_name=remote_name, local_path=ctx.get("local_3mf_path"),
            ):
                return refused
            if adapter is None or remote_name is None:
                return PipelineStep(
                    name="start_print",
                    success=False,
                    message="Kiln can't start the print: it has no printer connection or no file name.",
                    duration_seconds=time.time() - step_start,
                )
            # Resolve AMS routing through the shared resolver so a misleading
            # reported tray state can't silently route to the external spool
            # when trays are loaded.  Mirrors slice_and_print + the
            # start_print MCP tool.  Lazy import avoids a server<->pipelines
            # import cycle (R1).  Non-Bambu adapters return use_ams=False
            # and we leave the kwarg ABSENT so the Bambu adapter's own
            # single-filament auto-route safety net still governs (R3).
            from kiln.server import _from_the_approved_spool, _resolve_use_ams

            start_kwargs: dict[str, Any] = {}
            if ctx.get("local_3mf_path"):
                start_kwargs["local_file_path"] = ctx["local_3mf_path"]
            ams_decision = _resolve_use_ams(
                "auto" if use_ams is None else use_ams,
                ams_mapping,
                adapter,
                material=material,
                # The G-code just sliced says which colors it wants, so
                # each extruder is routed to the tray of that color.
                file_path=ctx.get("gcode_path"),
            )
            if ams_mapping is None:
                ams_decision = _from_the_approved_spool(
                    ams_decision, adapter, ctx.get("gcode_path"), None, ctx.get("signoff"),
                )
            ams_warnings = list(ams_decision.get("warnings") or [])
            if ams_decision.get("blocked"):
                return _spool_step(
                    ams_decision, step_start, model_path=model_path, printer_name=printer_name, material=material,
                    slicer=slicer_path,
                )
            ams_selection = None
            if ams_decision.get("use_ams"):
                start_kwargs["use_ams"] = True
                resolved_mapping = (
                    ams_mapping
                    if ams_mapping is not None
                    else ams_decision.get("ams_mapping")
                )
                if resolved_mapping is not None:
                    start_kwargs["ams_mapping"] = resolved_mapping
                ams_selection = ams_decision.get("selection")
            elif use_ams is False:
                # Caller EXPLICITLY opted out of AMS — forward use_ams=False
                # so the adapter's single-filament auto-route can't silently
                # re-enable AMS.  (Auto-resolved "no AMS" leaves the kwarg
                # absent on purpose — that's the R3 safety net.)
                start_kwargs["use_ams"] = False

            # The door that ran this pipeline passed the preview gate and
            # stored the clearance on the execution; re-granted here for
            # the file actually being started, because a pause before this
            # step resumes in a later call whose context has nothing.
            grant_from_record(
                ctx.get("signoff"), tool="pipeline", file_name=remote_name, printer_name=printer_name,
            )
            if isinstance(ctx.get("keep_record"), bool):
                start_kwargs["keep_record"] = ctx["keep_record"]
            sent_at = time.monotonic()
            print_result = adapter.start_print(remote_name, **start_kwargs)
            verdict = resolve_print_start(
                adapter, print_result, sent_at=sent_at, file_name=remote_name,
                vendor_start_block=ctx.get("quiet_start") is None,
            )

            step_data: dict[str, Any] = {
                "file_name": remote_name,
                "print_start": verdict.state,
                "print": verdict.to_dict(),
            }
            if code := (verdict.code or str(getattr(print_result, "code", "") or "")):
                step_data["code"] = code
            # Beside the AMS selection, at the step's top level, so the
            # one-shot doors can hoist it the same way: what the machine
            # is about to do is as much part of "it started" as which
            # tray it is feeding from.
            if verdict.what_you_will_see:
                step_data["what_you_will_see"] = list(verdict.what_you_will_see)
            if ams_selection is not None:
                step_data["ams_selection"] = ams_selection
            if ams_warnings:
                step_data["ams_warnings"] = ams_warnings
            ams_plan = ams_decision.get("plan") if "ams_decision" in locals() else None
            if ams_plan:
                step_data["ams_plan"] = ams_plan
            msg = _start_print_step_message(verdict, remote_name)
            if ams_plan and len(ams_plan.get("matches") or []) > 1:
                msg += f" (AMS: {ams_plan.get('summary')})"
            elif ams_selection is not None:
                # Studio's name for the slot (``B2``) when the record has
                # one, so two units' "slot 2" are never the same words.
                msg += (
                    f" (AMS slot {ams_selection.get('name') or ams_selection['slot']} — "
                    f"{ams_selection['type']})"
                )
            return PipelineStep(
                name="start_print",
                success=verdict.ok,
                message=msg,
                data=step_data,
                duration_seconds=time.time() - step_start,
            )
        except Exception as exc:
            return PipelineStep(
                name="start_print",
                success=False,
                message=f"Kiln couldn't start the print: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )

    def _check_stability() -> PipelineStep:
        return _run_stability_check(ctx["model_path"], ctx)

    step_defs = [
        _StepDef(name="validate_mesh", fn=_validate_mesh, fatal=True),
        _StepDef(name="resolve_profile", fn=_resolve_profile, fatal=False),
        _StepDef(name="stability_check", fn=_check_stability, fatal=False),
        _StepDef(name="slice", fn=_slice, fatal=True),
        _StepDef(name="safety_check", fn=_safety_check, fatal=True),
        _StepDef(name="upload", fn=_upload, fatal=True),
        _StepDef(name="preflight", fn=_preflight, fatal=True),
        _StepDef(name="start_print", fn=_start_print, fatal=True),
    ]

    execution = PipelineExecution(
        "quick_print",
        step_defs,
        pause_after_step=pause_after_step,
    )
    return execution.run()


# ---------------------------------------------------------------------------
# reslice_and_print pipeline
# ---------------------------------------------------------------------------


def reslice_and_print(
    *,
    model_path: str,
    printer_name: str | None = None,
    printer_id: str | None = None,
    overrides: dict[str, str] | None = None,
    profile_path: str | None = None,
    slicer_path: str | None = None,
    extra_args: list[str] | None = None,
    pause_after_step: int | None = None,
    material: str | None = None,
    use_ams: bool | None = None,
    ams_mapping: list[int] | None = None,
    skip_validation: bool = False,
    signoff: dict[str, Any] | None = None,
    placement: str | list[float] | None = None,
    copies: int | None = None,
    spacing_mm: float = 10.0,
    still_wanted: Callable[[], str | None] | None = None,
    soft_nozzle_confirmed: bool = False,
    mixed_nozzle_experiment: bool = False,
    filament_map: list[int] | None = None,
    keep_record: bool | None = None,
    speed_by_height: Any = None,
    swap_spools: bool = False,
    identity: dict[str, str] | None = None,
    in_place_of: str | None = None,
    started_by: str = "pipeline",
) -> PipelineResult:
    """Reslice a model with parameter overrides, then upload and print.

    ``started_by`` is the name the start is cleared under.

    ``identity`` (``version_id`` / ``design_id`` / ``branch_id``) names the
    kept design the model is, so the print's record lands on that version's
    history.  ``in_place_of`` is the plastic this print stands in for: kept
    with *material* on the slice's own record
    (:func:`kiln.print_lineage.note_material_swap`).

    ``soft_nozzle_confirmed`` is the owner's word to print anyway a slice
    refused with ``ABRASIVE_ON_SOFT_NOZZLE``; ``filament_map`` is the nozzle
    each filament prints from on a printer with more than one nozzle;
    ``mixed_nozzle_experiment`` is the person's yes, for this print, to a
    slice refused with ``MULTI_NOZZLE_MIXED_SIZES``
    (:func:`kiln.slicer.slice_file`, all three).

    ``speed_by_height`` is read as in :func:`quick_print`: the person's own
    ranges, or ``"kiln"``; a refused wish fails the slice step with its
    ``code`` and prints nothing.  ``swap_spools`` is read as in
    :func:`quick_print`.

    ``still_wanted``, when given, is asked right before the upload and again
    right before the start; a sentence back means the print is no longer
    wanted (a queued job cancelled while it was being prepared) and the
    pipeline stops there, sending nothing more to the printer.

    ``placement`` is where the part goes when the plate still holds the
    last print (``[x, y]`` in mm, a named region, or ``"keep"``); omitted,
    an occupied plate refuses at the slice step.  Same gate as
    ``reslice_with_overrides``.  ``copies`` (two or more) fills the plate
    with as many copies of the model as fit, up to that many, *spacing_mm*
    apart on a clear plate; the slice step's data says how many in
    ``copies``.

    Steps:
        1. validate_mesh — Pre-print printability gate (manifold, walls,
            overhangs, bridges, bed-fit, material).  Auto-repairs on
            non-manifold; blocks failed designs.  Skip with skip_validation=True.
        2. resolve_profile — Merge base profile with overrides
        3. slice — Call slicer with merged profile
        4. safety_check — Validate gcode against printer limits
        5. upload — Upload gcode to printer
        6. preflight — Verify printer is ready
        7. start_print — Begin printing

    Args:
        model_path: Path to STL/3MF file.
        printer_name: Registered printer name in fleet. If omitted,
            uses the default printer.
        printer_id: Printer model ID for base profile selection.
        overrides: Dict of PrusaSlicer INI key-value overrides.
        profile_path: Explicit profile path (overrides printer_id resolution).
        slicer_path: The slicer the person named for this print, as in
            :func:`quick_print`.
        extra_args: Additional CLI arguments to pass to the slicer.
        pause_after_step: Auto-pause after completing step N (0-indexed).
        skip_validation: Bypass the pre-print validation step.  Defaults
            to False — designs are pre-tested for printability before
            they reach the printer.

    Returns:
        :class:`PipelineResult` with step-by-step outcomes.
    """
    effective_overrides = dict(overrides or {})  # own copy: the prep below adds keys

    # Shared mutable state between step closures.
    # ctx["model_path"] is the EFFECTIVE path used by downstream steps —
    # the validation step may update it to point at an auto-repaired or
    # auto-scaled mesh.
    ctx: dict[str, Any] = {
        "signoff": signoff,
        "keep_record": keep_record if isinstance(keep_record, bool) else None,
        "identity": {k: v.strip() for k, v in (identity or {}).items()
                     if k in ("version_id", "design_id", "branch_id") and isinstance(v, str) and v.strip()},
        "effective_profile": profile_path,
        "gcode_path": None,
        "adapter": None,
        "remote_name": None,
        "model_path": model_path,
        "validation_report": None,
    }
    effective_pid = _target_printer_id(printer_id, printer_name)

    def _validate_mesh() -> PipelineStep:
        if skip_validation:
            return PipelineStep(
                name="validate_mesh",
                success=True,
                message="Validation skipped (`skip_validation=True`).",
            )
        step, gate = _validate_mesh_step(
            model_path, printer_id=effective_pid or "", label="reslice_and_print",
        )
        ctx["validation_report"] = gate.report
        if not gate.reason:
            ctx["model_path"] = gate.path
        return step

    def _resolve_profile() -> PipelineStep:
        if ctx["effective_profile"]:
            return PipelineStep(
                name="resolve_profile",
                success=True,
                message="Using explicit profile",
            )
        if not effective_pid:
            return PipelineStep(
                name="resolve_profile",
                success=True,
                message="No slicer profile needed: no `printer_id`.",
            )
        step_start = time.time()
        try:
            from kiln.slicer_profiles import one_spelling, resolve_slicer_profile

            # The caller's settings in one spelling FIRST, so the fill
            # below only fills what they left unset: a caller's
            # ``machine_start_gcode`` is their ``start_gcode``, and the
            # empty start block a wrapped Bambu slice needs must not be
            # laid beside it as a second, disagreeing statement.
            spelled = one_spelling(effective_overrides) or {}
            effective_overrides.clear()
            effective_overrides.update(spelled)

            # A wrapping target (Bambu) needs relative E and no slicer
            # start/end block; the wrap step documents it and the upload
            # step decides it from the same adapter.
            try:
                from kiln.printers.upload_prep import slice_overrides_for_adapter

                for _k, _v in slice_overrides_for_adapter(
                    _resolve_pipeline_adapter(printer_name)
                ).items():
                    effective_overrides.setdefault(_k, _v)
            except Exception:  # noqa: BLE001 — the upload step reports an unreachable printer
                pass
            ctx["effective_profile"] = resolve_slicer_profile(
                effective_pid, overrides=effective_overrides,
                printer_name=printer_name,
            )
            override_msg = f" with {len(effective_overrides)} override(s)" if effective_overrides else ""
            return PipelineStep(
                name="resolve_profile",
                success=True,
                message=f"Using bundled profile for {effective_pid}{override_msg}",
                data={
                    "profile_path": ctx["effective_profile"],
                    "printer_id": effective_pid,
                    "overrides": effective_overrides,
                },
                duration_seconds=time.time() - step_start,
            )
        except Exception as exc:
            return PipelineStep(
                name="resolve_profile",
                success=False,
                message=f"Kiln couldn't pick a slicer profile: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )

    def _slice() -> PipelineStep:
        step_start = time.time()
        try:
            # Same density ladder as quick_print, same helper, same receipt
            # -- and the same plate gate.
            try:
                adapter = _resolve_pipeline_adapter(printer_name)
            except Exception:  # noqa: BLE001 — the upload step reports an unreachable printer
                adapter = None
            step, ctx["gcode_path"] = _slice_step(
                model_path=ctx["model_path"],
                effective_pid=effective_pid,
                printer_name=printer_name,
                adapter=adapter,
                placement=placement,
                profile=ctx["effective_profile"],
                step_start=step_start,
                copies=copies,
                spacing_mm=spacing_mm,
                identity=ctx["identity"],
                slicer_path=slicer_path,
                extra_args=extra_args,
                material=material,
                loaded_material=_loaded_material(adapter, material),
                trays=_trays_named(use_ams, ams_mapping),
                **_owner_asks(
                    soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment, speed_by_height=speed_by_height,
                    swap_spools=swap_spools,
                ),
            )
            ctx["quiet_start"] = (step.data or {}).get("quiet_start")
            ctx["lift_floor_mm"] = (step.data or {}).get("lift_floor_mm")
            # The plate as sliced (a fill's merged copies), for the wrap's
            # preview tiles.
            ctx["stage_mesh_path"] = (step.data or {}).get("stage_mesh_path")
            if step.success and in_place_of and material and ctx.get("gcode_path"):
                from kiln.print_lineage import note_material_swap

                note_material_swap(ctx["gcode_path"], {"asked": str(in_place_of), "used": str(material)})
            return step
        except Exception as exc:
            return _failed_slice_step(exc, step_start)

    def _prepare(adapter: Any) -> tuple[str, bool]:
        # Bambu printers need gcode wrapped in a 3MF with proprietary
        # BambuStudio start/end sequences for the extruder to function.
        # Other adapters (OctoPrint, Moonraker, Serial) upload raw gcode.
        # One helper, shared with slice_and_print and quick_print.
        from kiln.printers.upload_prep import prepare_upload_for_adapter

        # The first extruder's temperature: a per-slot value
        # (``210,210``) is a list, and the door that let it in judged
        # every number in it.
        from kiln.slicer_profiles import judged_numbers

        _hot = judged_numbers(effective_overrides.get("temperature") or "", per_slot=True)
        _bed = judged_numbers(effective_overrides.get("bed_temperature") or "", per_slot=True)
        # The mesh the wrap draws its preview tiles from: the plate as it
        # was sliced where the slice step staged one (a fill's copies), else
        # the model, so the archive always carries its preview tiles.
        staged = str(ctx.get("stage_mesh_path") or "")
        model = staged if staged.lower().endswith(".stl") else str(ctx.get("model_path") or "")
        return prepare_upload_for_adapter(
            adapter,
            ctx["gcode_path"],
            stl_paths=[model] if model.lower().endswith(".stl") else None,
            hotend_temp=int(_hot[0]) if _hot else None,
            bed_temp=int(_bed[0]) if _bed else None,
            quiet_start=ctx.get("quiet_start"),
            lift_floor_mm=ctx.get("lift_floor_mm"),
        )

    def _safety_check() -> PipelineStep:
        return _safety_check_step(
            ctx, effective_pid=effective_pid, printer_name=printer_name, prepare=_prepare,
        )

    def _upload() -> PipelineStep:
        step_start = time.time()
        if still_wanted is not None:
            why = still_wanted()
            if why:
                return PipelineStep(
                    name="upload", success=False, message=f"Not sent: {why}",
                    data={"stopped": True}, duration_seconds=0.0,
                )
        try:
            # The file the safety step made and scanned, carrying its scan.
            if ctx.get("upload_path"):
                adapter, upload_path, wrapped_3mf = ctx["adapter"], ctx["upload_path"], ctx["wrapped_3mf"]
            else:
                adapter = _resolve_pipeline_adapter(printer_name)
                ctx["adapter"] = adapter
                upload_path, wrapped_3mf = _prepare(adapter)

            if held := _held_by_its_slots(
                adapter, upload_path, step_start, model_path=model_path, printer_name=printer_name,
                material=material, use_ams=use_ams, ams_mapping=ams_mapping, identity=ctx.get("identity"),
                slicer=slicer_path,
            ):
                return held
            upload_result = adapter.upload_file(upload_path)
            remote_name = getattr(upload_result, "file_name", None) or os.path.basename(upload_path)
            ctx["remote_name"] = remote_name
            ctx["local_3mf_path"] = upload_path if wrapped_3mf else None
            return PipelineStep(
                name="upload",
                success=True,
                message=f"Uploaded {remote_name}"
                + (" (Bambu 3MF wrapped)" if wrapped_3mf else ""),
                data={"remote_name": remote_name, "wrapped_3mf": wrapped_3mf},
                duration_seconds=time.time() - step_start,
            )
        except PrinterEngagementError as exc:
            # Another printer's turn on this plan, met at the upload, the
            # first gated command: said with its code, so a caller that
            # waits rather than retries (the queue) can tell.
            return PipelineStep(
                name="upload", success=False, message=f"The upload didn't finish: {_plain_words.said(exc)}.",
                data={"code": str((exc.verdict or {}).get("code") or "")},
                duration_seconds=time.time() - step_start,
            )
        except Exception as exc:
            return PipelineStep(
                name="upload",
                success=False,
                message=f"The upload didn't finish: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )

    def _preflight() -> PipelineStep:
        step_start = time.time()
        try:
            adapter = ctx["adapter"]
            if adapter is None:
                return PipelineStep(
                    name="preflight",
                    success=False,
                    message="No adapter available (upload step may have failed)",
                    duration_seconds=time.time() - step_start,
                )
            state = adapter.get_state()
            checks_passed = state.connected and state.state.value == "idle"
            return PipelineStep(
                name="preflight",
                success=checks_passed,
                message="Printer ready" if checks_passed else _not_ready(state),
                data={"connected": state.connected, "status": state.state.value},
                duration_seconds=time.time() - step_start,
            )
        except Exception as exc:
            return PipelineStep(
                name="preflight",
                success=False,
                message=f"The pre-print check didn't finish: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )

    def _start_print() -> PipelineStep:
        step_start = time.time()
        if still_wanted is not None:
            why = still_wanted()
            if why:
                return PipelineStep(
                    name="start_print", success=False, message=f"Not sent: {why}",
                    data={"stopped": True}, duration_seconds=0.0,
                )
        try:
            adapter = ctx["adapter"]
            remote_name = ctx["remote_name"]
            # A plate that still holds the last print is never started onto;
            # a file planned beside it the quiet way is judged at the gate.
            if refused := _start_refused_step(
                adapter, step_start, file_name=remote_name, local_path=ctx.get("local_3mf_path"),
            ):
                return refused
            if adapter is None or remote_name is None:
                return PipelineStep(
                    name="start_print",
                    success=False,
                    message="Kiln can't start the print: it has no printer connection or no file name.",
                    duration_seconds=time.time() - step_start,
                )
            # For Bambu 3MF uploads, pass local_file_path so the adapter
            # can compute MD5 and enable AMS auto-detection.
            start_kwargs: dict[str, Any] = {}
            local_3mf = ctx.get("local_3mf_path")
            if local_3mf:
                start_kwargs["local_file_path"] = local_3mf

            ams_selection = None
            ams_warnings: list[str] = []
            # A 3MF plate carries its own filament map.  Multi-material (or
            # unreadable) plates MUST defer to the adapter's auto-detect so we
            # never override a multi-color mapping; a confidently
            # single-material plate is safe to route through the resolver (one
            # filament, one tray) and so earns the same material-match +
            # selection record as quick_print.
            defer_multi_material_3mf = False
            if local_3mf:
                defer_multi_material_3mf = True  # fail-safe default
                _count_fn = getattr(adapter, "filament_count_3mf", None)
                if _count_fn is not None:
                    try:
                        _n = _count_fn(local_3mf)
                        if _n is not None and _n <= 1:
                            defer_multi_material_3mf = False
                    except Exception:
                        pass  # unreadable → stays deferred

            if use_ams is not None or ams_mapping is not None:
                # Explicit caller routing — pass straight through.
                if use_ams is not None:
                    start_kwargs["use_ams"] = use_ams
                if ams_mapping is not None:
                    start_kwargs["ams_mapping"] = ams_mapping
            else:
                # Every 3MF and raw G-code goes through the shared resolver.
                # A multi-material 3MF deferred to the adapter feeds extruder
                # N from slot N whatever is loaded there; the resolver reads
                # the colors the file wants and matches them to the trays.
                # When it cannot read them, the deferral stands.  Lazy import
                # avoids the server<->pipelines cycle (R1).
                from kiln.server import _from_the_approved_spool, _resolve_use_ams

                ams_decision = _from_the_approved_spool(
                    _resolve_use_ams(
                        "auto", None, adapter, material=material,
                        file_path=local_3mf or ctx.get("gcode_path"),
                    ),
                    adapter, local_3mf or ctx.get("gcode_path"), None, ctx.get("signoff"),
                )
                ams_warnings = list(ams_decision.get("warnings") or [])
                if ams_decision.get("blocked"):
                    return _spool_step(
                        ams_decision, step_start, model_path=model_path, printer_name=printer_name,
                        material=material, identity=ctx.get("identity"), slicer=slicer_path,
                    )
                if defer_multi_material_3mf and not ams_decision.get("plan"):
                    ams_decision = {"use_ams": False, "warnings": ams_warnings}
                if ams_decision.get("use_ams"):
                    start_kwargs["use_ams"] = True
                    if ams_decision.get("ams_mapping") is not None:
                        start_kwargs["ams_mapping"] = ams_decision["ams_mapping"]
                    ams_selection = ams_decision.get("selection")

            # The door that ran this pipeline passed the preview gate and
            # stored the clearance on the execution; re-granted here for
            # the file actually being started, because a pause before this
            # step resumes in a later call whose context has nothing.
            grant_from_record(
                ctx.get("signoff"), tool=started_by, file_name=remote_name, printer_name=printer_name,
            )
            if isinstance(ctx.get("keep_record"), bool):
                start_kwargs["keep_record"] = ctx["keep_record"]
            start_kwargs.update(ctx.get("identity") or {})
            sent_at = time.monotonic()
            try:
                print_result = adapter.start_print(remote_name, **start_kwargs)
            except PrinterEngagementError as exc:
                # Another printer's turn on this plan: said with its code, so
                # a caller that waits rather than retries (the queue) can tell.
                return PipelineStep(
                    name="start_print", success=False, message=f"Kiln couldn't start the print: {_plain_words.said(exc)}.",
                    data={"code": str((exc.verdict or {}).get("code") or "")},
                    duration_seconds=time.time() - step_start,
                )
            verdict = resolve_print_start(
                adapter, print_result, sent_at=sent_at, file_name=remote_name,
                vendor_start_block=ctx.get("quiet_start") is None,
            )
            step_data: dict[str, Any] = {
                "file_name": remote_name,
                "print_start": verdict.state,
                "print": verdict.to_dict(),
            }
            if code := (verdict.code or str(getattr(print_result, "code", "") or "")):
                # The start's code: the gate's, before anything was sent, or
                # the one a start the printer did not take carries.
                step_data["code"] = code
            # Beside the AMS selection, at the step's top level, so the
            # one-shot doors can hoist it the same way: what the machine
            # is about to do is as much part of "it started" as which
            # tray it is feeding from.
            if verdict.what_you_will_see:
                step_data["what_you_will_see"] = list(verdict.what_you_will_see)
            if ams_selection is not None:
                step_data["ams_selection"] = ams_selection
            if ams_warnings:
                step_data["ams_warnings"] = ams_warnings
            ams_plan = ams_decision.get("plan") if "ams_decision" in locals() else None
            if ams_plan:
                step_data["ams_plan"] = ams_plan
            msg = _start_print_step_message(verdict, remote_name)
            if ams_plan and len(ams_plan.get("matches") or []) > 1:
                msg += f" (AMS: {ams_plan.get('summary')})"
            elif ams_selection is not None:
                # Studio's name for the slot (``B2``) when the record has
                # one, so two units' "slot 2" are never the same words.
                msg += (
                    f" (AMS slot {ams_selection.get('name') or ams_selection['slot']} — "
                    f"{ams_selection['type']})"
                )
            return PipelineStep(
                name="start_print",
                success=verdict.ok,
                message=msg,
                data=step_data,
                duration_seconds=time.time() - step_start,
            )
        except Exception as exc:
            return PipelineStep(
                name="start_print",
                success=False,
                message=f"Kiln couldn't start the print: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )

    def _check_stability() -> PipelineStep:
        return _run_stability_check(ctx["model_path"], ctx)

    step_defs = [
        _StepDef(name="validate_mesh", fn=_validate_mesh, fatal=True),
        _StepDef(name="resolve_profile", fn=_resolve_profile, fatal=False),
        _StepDef(name="stability_check", fn=_check_stability, fatal=False),
        _StepDef(name="slice", fn=_slice, fatal=True),
        _StepDef(name="safety_check", fn=_safety_check, fatal=True),
        _StepDef(name="upload", fn=_upload, fatal=True),
        _StepDef(name="preflight", fn=_preflight, fatal=True),
        _StepDef(name="start_print", fn=_start_print, fatal=True),
    ]

    execution = PipelineExecution(
        "reslice_and_print",
        step_defs,
        pause_after_step=pause_after_step,
    )
    return execution.run()


def calibrate(
    *,
    printer_name: str | None = None,
    printer_id: str | None = None,
) -> PipelineResult:
    """Run a printer calibration sequence: home → bed level → report guidance.

    This pipeline doesn't actually perform PID tuning automatically
    (that requires physical monitoring), but it does:
    1. Verify printer is connected and idle
    2. Home all axes
    3. Run auto bed level if supported
    4. Return calibration guidance from the intelligence DB

    Args:
        printer_name: Registered printer name.
        printer_id: Printer model ID for calibration guidance.
    """
    start = time.time()
    steps: list[PipelineStep] = []

    # Step 1: Get adapter
    step_start = time.time()
    try:
        adapter = _resolve_pipeline_adapter(printer_name)
        state = adapter.get_state()
        steps.append(
            PipelineStep(
                name="connect",
                success=state.connected,
                message="Connected" if state.connected else "Printer offline",
                data={"status": state.state.value, "connected": state.connected},
                duration_seconds=time.time() - step_start,
            )
        )
        if not state.connected:
            return PipelineResult(
                pipeline="calibrate",
                success=False,
                message="Printer is not connected.",
                steps=steps,
                total_duration_seconds=time.time() - start,
            )
        # Calibration homes ALL axes and probes the bed — both need a
        # clear plate.  While a job is printing or paused the plate
        # carries a part, and the G28's Z descent (and the probe pass
        # after it) would drive the nozzle into it.
        # `is_occupied`: a STALE reading is not proof the plate is clear.
        if getattr(state, "is_occupied", False) is True:
            steps.append(
                PipelineStep(
                    name="connect",
                    success=False,
                    message=(
                        f"Printer is {state.effective_state.value} — calibration "
                        "homes Z and probes the bed, which needs a clear "
                        "plate. Finish or cancel the job first."
                    ),
                    duration_seconds=time.time() - step_start,
                )
            )
            return PipelineResult(
                pipeline="calibrate",
                success=False,
                message=(
                    f"Refused: printer is {state.effective_state.value} and "
                    "the bed carries a print. Calibrate only on a clear plate."
                ),
                steps=steps,
                total_duration_seconds=time.time() - start,
            )
        from kiln.gcode import calibration_refusal, print_in_flight

        if print_in_flight(adapter) == "unread" and (refused := calibration_refusal(adapter)) is not None:
            steps.append(PipelineStep(
                name="connect", success=False, message=refused, duration_seconds=time.time() - step_start,
            ))
            return PipelineResult(
                pipeline="calibrate", success=False, message=refused, steps=steps,
                total_duration_seconds=time.time() - start,
            )
    except Exception as exc:
        steps.append(
            PipelineStep(
                name="connect",
                success=False,
                message=f"Kiln couldn't connect to the printer: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )
        )
        return PipelineResult(
            pipeline="calibrate",
            success=False,
            message=f"The run stopped while connecting to the printer: {_plain_words.said(exc)}.",
            steps=steps,
            total_duration_seconds=time.time() - start,
        )

    # Step 2: Home axes
    step_start = time.time()
    try:
        adapter.send_gcode(["G28"])
        steps.append(
            PipelineStep(
                name="home",
                success=True,
                message="Homed all axes (G28)",
                duration_seconds=time.time() - step_start,
            )
        )
    except Exception as exc:
        steps.append(
            PipelineStep(
                name="home",
                success=False,
                message=f"Kiln couldn't home the printer: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )
        )

    # Step 3: Auto bed level
    step_start = time.time()
    leveled = False
    try:
        from kiln.level_bed import level_bed

        outcome = level_bed(adapter, printer_id=printer_id)
        leveled = outcome.leveled
        steps.append(
            PipelineStep(
                name="bed_level",
                success=leveled,
                message=outcome.message,
                data={"verdict": outcome.verdict, "commands_sent": list(outcome.commands_sent)},
                duration_seconds=time.time() - step_start,
            )
        )
    except Exception as exc:
        steps.append(
            PipelineStep(
                name="bed_level",
                success=False,
                message=f"Automatic bed leveling isn't available or didn't finish: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )
        )
    level_said = steps[-1].message

    # Step 4: Gather calibration guidance
    guidance: dict[str, str] = {}
    if printer_id:
        step_start = time.time()
        try:
            from kiln.printer_intelligence import get_printer_intel

            intel = get_printer_intel(printer_id)
            guidance = dict(intel.calibration)
            steps.append(
                PipelineStep(
                    name="guidance",
                    success=True,
                    message=f"Loaded calibration guidance for {intel.display_name}",
                    data={"calibration": guidance},
                    duration_seconds=time.time() - step_start,
                )
            )
        except Exception as exc:
            steps.append(
                PipelineStep(
                    name="guidance",
                    success=True,
                    message=f"Kiln has no calibration advice for this: {_plain_words.said(exc)}.",
                    duration_seconds=time.time() - step_start,
                )
            )

    return PipelineResult(
        pipeline="calibrate",
        success=leveled,
        message=(
            "Calibration sequence complete. Review guidance for next steps."
            if leveled
            else f"Calibration ran, but the bed is not confirmed leveled. {level_said}"
        ),
        steps=steps,
        total_duration_seconds=time.time() - start,
    )


# ---------------------------------------------------------------------------
# benchmark pipeline
# ---------------------------------------------------------------------------


def benchmark(
    *,
    printer_name: str | None = None,
    printer_id: str | None = None,
    model_path: str | None = None,
    profile_path: str | None = None,
    slicer_path: str | None = None,
    skip_validation: bool = False,
    soft_nozzle_confirmed: bool = False,
    mixed_nozzle_experiment: bool = False,
    filament_map: list[int] | None = None,
) -> PipelineResult:
    """Slice a benchmark model, upload, and report estimated stats.

    This pipeline prepares a benchmark print but does NOT start it
    automatically (benchmarks should be manually observed).

    Steps:
    1. Verify model is supplied
    2. Validate the mesh (manifold, walls, overhangs, bridges, bed-fit).
       Skipped when skip_validation=True (e.g. for fixed reference
       benchmark models that are pre-validated).
    3. Resolve slicer profile for printer
    4. Slice benchmark model (or user-provided model)
    5. Upload to printer
    6. Report printer stats from history

    Args:
        printer_name: Registered printer name.
        printer_id: Printer model for profile selection.
        model_path: Path to benchmark model. Uses a simple cube if omitted.
        profile_path: Explicit slicer profile path.
        slicer_path: The slicer the person named for it, as in
            :func:`quick_print`.
        skip_validation: Bypass the pre-print mesh validation step.
            Defaults to False — user-supplied benchmark meshes are
            pre-tested for printability before slicing.  Set to True
            for known-good fixed reference models.
        mixed_nozzle_experiment: The person has said yes, for this print, to a slice refused with
            ``MULTI_NOZZLE_MIXED_SIZES`` (nozzles of different sizes at once, an experiment). Only
            on their yes, each time; ``slice_model`` says what follows.
        soft_nozzle_confirmed: The owner's word to print anyway a slice
            refused with ``ABRASIVE_ON_SOFT_NOZZLE``; *filament_map* is the
            nozzle each filament prints from (:func:`kiln.slicer.slice_file`,
            both).
    """
    start = time.time()
    steps: list[PipelineStep] = []
    effective_pid = _target_printer_id(printer_id, printer_name)

    # Step 1: Verify we have a model
    if not model_path:
        steps.append(
            PipelineStep(
                name="model",
                success=False,
                message="Give a `model_path` (an STL file) to run the benchmark.",
            )
        )
        return PipelineResult(
            pipeline="benchmark",
            success=False,
            message="Give a `model_path` (an STL file) to run the benchmark.",
            steps=steps,
            total_duration_seconds=time.time() - start,
        )

    # Step 1b: Pre-print validation gate.
    # Same gate as quick_print / reslice_and_print so user-supplied
    # benchmark meshes get the same engineering review.  Skipped for
    # known-good reference models via skip_validation=True.
    if not skip_validation:
        step, gate = _validate_mesh_step(
            model_path, printer_id=effective_pid or "", label="benchmark",
        )
        steps.append(step)
        if gate.reason:
            return PipelineResult(
                pipeline="benchmark",
                success=False,
                message=(
                    "Benchmark blocked at validation: "
                    f"{(gate.report or {}).get('summary') or gate.refusal}"
                ),
                steps=steps,
                total_duration_seconds=time.time() - start,
            )
        model_path = gate.path
    else:
        steps.append(
            PipelineStep(
                name="validate_mesh",
                success=True,
                message="Validation skipped (`skip_validation=True`).",
            )
        )

    # Step 2: Resolve profile
    effective_profile = profile_path
    if not effective_profile and effective_pid:
        step_start = time.time()
        try:
            from kiln.slicer_profiles import resolve_slicer_profile

            effective_profile = resolve_slicer_profile(effective_pid, printer_name=printer_name)
            steps.append(
                PipelineStep(
                    name="resolve_profile",
                    success=True,
                    message=f"Using bundled profile for {effective_pid}",
                    data={"profile_path": effective_profile},
                    duration_seconds=time.time() - step_start,
                )
            )
        except Exception as exc:
            steps.append(
                PipelineStep(
                    name="resolve_profile",
                    success=True,
                    message=f"Kiln couldn't pick a slicer profile, so it used the slicer's defaults: {_plain_words.said(exc)}.",
                    duration_seconds=time.time() - step_start,
                )
            )

    # Step 3: Slice (through the shared step, so a plate that still holds
    # the last print refuses a benchmark exactly as it refuses a print).
    step_start = time.time()
    try:
        step, gcode_path = _slice_step(
            model_path=model_path,
            effective_pid=effective_pid,
            printer_name=printer_name,
            adapter=None,
            placement="auto",
            profile=effective_profile,
            step_start=step_start,
            slicer_path=slicer_path,
            **_owner_asks(soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment),
        )
        steps.append(step)
        if not step.success or not gcode_path:
            return PipelineResult(
                pipeline="benchmark",
                success=False,
                message=f"Benchmark refused at slicing: {step.message}",
                steps=steps,
                total_duration_seconds=time.time() - start,
            )
    except Exception as exc:
        failed = _failed_slice_step(exc, step_start)
        steps.append(failed)
        said_whole = (failed.data or {}).get("code") in _SAID_WHOLE_CODES
        return PipelineResult(
            pipeline="benchmark",
            success=False,
            message=failed.message if said_whole else f"The benchmark stopped at slicing: {_plain_words.said(exc)}.",
            steps=steps,
            total_duration_seconds=time.time() - start,
        )

    # Step 4: Upload
    step_start = time.time()
    try:
        adapter = _resolve_pipeline_adapter(printer_name)
        upload_result = adapter.upload_file(gcode_path)
        remote_name = getattr(upload_result, "file_name", None) or os.path.basename(gcode_path)
        steps.append(
            PipelineStep(
                name="upload",
                success=True,
                message=f"Uploaded benchmark file: {remote_name}",
                data={"remote_name": remote_name},
                duration_seconds=time.time() - step_start,
            )
        )
    except Exception as exc:
        steps.append(
            PipelineStep(
                name="upload",
                success=False,
                message=f"The upload didn't finish: {_plain_words.said(exc)}.",
                duration_seconds=time.time() - step_start,
            )
        )
        return PipelineResult(
            pipeline="benchmark",
            success=False,
            message=f"The benchmark stopped at upload: {_plain_words.said(exc)}.",
            steps=steps,
            total_duration_seconds=time.time() - start,
        )

    # Step 5: Get printer stats from history
    if printer_name:
        step_start = time.time()
        try:
            from kiln.persistence import get_db

            stats = get_db().get_printer_stats(printer_name)
            steps.append(
                PipelineStep(
                    name="stats",
                    success=True,
                    message=(
                        f"Printer stats: {stats.get('total_prints', 0)} prints, "
                        f"{stats.get('success_rate', 0):.0%} success rate"
                        if stats.get("settled_prints", stats.get("total_prints", 0))
                        else f"Printer stats: {stats.get('total_prints', 0)} prints, none finished or failed yet"
                    ),
                    data=stats,
                    duration_seconds=time.time() - step_start,
                )
            )
        except Exception as exc:
            steps.append(
                PipelineStep(
                    name="stats",
                    success=True,
                    message=f"Kiln couldn't read the printer's stats: {_plain_words.said(exc)}.",
                    duration_seconds=time.time() - step_start,
                )
            )

    return PipelineResult(
        pipeline="benchmark",
        success=True,
        message=f"Benchmark ready: {remote_name} uploaded. Start print manually to observe quality.",
        steps=steps,
        total_duration_seconds=time.time() - start,
    )


# ---------------------------------------------------------------------------
# Pipeline registry
# ---------------------------------------------------------------------------

PIPELINES = {
    "quick_print": {
        "function": quick_print,
        "description": "Slice → validate → upload → print in one shot.",
        "params": ["model_path", "printer_name", "printer_id", "profile_path"],
    },
    "reslice_and_print": {
        "function": reslice_and_print,
        "description": "Reslice with parameter overrides → validate → upload → print.",
        "params": ["model_path", "printer_name", "printer_id", "overrides", "profile_path"],
    },
    "calibrate": {
        "function": calibrate,
        "description": "Home → bed level → calibration guidance report.",
        "params": ["printer_name", "printer_id"],
    },
    "benchmark": {
        "function": benchmark,
        "description": "Slice benchmark model → upload → report printer stats.",
        "params": ["model_path", "printer_name", "printer_id", "profile_path"],
    },
}


def list_pipelines() -> list[dict[str, str]]:
    """Return metadata for all available pipelines."""
    return [
        {"name": name, "description": info["description"], "params": info["params"]} for name, info in PIPELINES.items()
    ]
