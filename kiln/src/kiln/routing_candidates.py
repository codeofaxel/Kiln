"""Build the printer candidate list that fleet routing scores.

The job router answers "which printer should run this?" from a list of
printer-info dicts.  Assembling that list — probing each adapter's
state, reading the loaded filament and the declared model, asking the
start gate whether its hotend can melt the job's material, folding in
queue depth and historical success rate — is the same work no matter
who is asking, so it lives here and every door calls it.

Every door that picks one printer from several calls it: ``route_print_job``
and ``kiln route``, the multi-copy split and the fleet reroute.  The queue
reads the same repair record (:mod:`kiln.machine_repairs`) when it hands a
job to a printer, and every start is held to it at the printer
(:meth:`kiln.printers.base.PrinterAdapter.start_print`).

Every lookup here is best-effort: a printer that cannot be probed still
appears as a candidate with unknown status rather than vanishing from
the fleet.
"""

from __future__ import annotations

import logging
from typing import Any

from kiln.materials import normalize_material_type

logger = logging.getLogger(__name__)

#: Wall-clock seconds assumed per already-queued job when estimating
#: how long a printer will be busy before it could start this one.
_ASSUMED_SECONDS_PER_QUEUED_JOB = 1800.0

#: Printer states that mean work is in progress, so the machine is not
#: free right now even when its queue is empty.
#:
#: "stale" is one of them.  An expired reading cannot show a machine is
#: free, and routing a job to one whose last known state was PRINTING is
#: how two prints end up on one bed.  Kept in step with
#: :func:`kiln.printers.base.status_is_occupied` by the test that pins the
#: two together.
_BUSY_STATES = frozenset(
    {"printing", "busy", "paused", "cancelling", "stale"}
)

#: Extensions that are plain machine code — every printer backend takes
#: them, so an adapter that advertises nothing still gets a chance.
_UNIVERSAL_EXTENSIONS = frozenset({".gcode", ".gco", ".g"})


def adapter_supports_extension(adapter: Any, extension: str) -> bool:
    """Return True if *adapter* advertises support for *extension*.

    Defaults to True: an adapter that publishes no capability list has
    not said no, and excluding it would shrink the fleet on missing
    metadata rather than on a real answer.
    """
    ext = extension.lower().strip()
    if not ext:
        return True
    try:
        capabilities = getattr(adapter, "capabilities", None)
        supported = getattr(capabilities, "supported_extensions", None)
        if not supported:
            return True
        return ext in {str(v).lower() for v in supported}
    except Exception:
        return True


def version_results_by_machine(db: Any, version_id: str | None) -> dict[str, dict[str, int]]:
    """Each machine's settled results printing *version_id*, keyed by machine
    fingerprint (:meth:`kiln.persistence.KilnDB.settled_version_results`);
    ``{}`` for no version, no store, or a version never printed here.  Never
    raises: a read that fails leaves every candidate without the block,
    which the router reads as no history, never as a bad one."""
    if not version_id or db is None:
        return {}
    try:
        return dict(db.settled_version_results(version_id))
    except Exception:  # noqa: BLE001 -- history is a refinement, never a blocker
        logger.debug("settled results for version %s not read", version_id, exc_info=True)
        return {}


def repair_block_by_machine(db: Any, fingerprint: str | None) -> dict[str, Any] | None:
    """The ``repair`` block for one machine (:func:`kiln.machine_repairs.routing_block`):
    ``{"status": "needed", "since"}`` for a machine marked out of service,
    ``{"status": "done", "at", "kind"}`` for a repaired one, ``None`` for a
    machine with nothing on record, no store, or no stable identity.  Never
    raises: a record that cannot be read leaves the candidate without the
    block, which the router reads as nothing said."""
    if not fingerprint or db is None:
        return None
    try:
        from kiln.machine_repairs import condition_summary, routing_block

        return routing_block(condition_summary(db.machine_condition(fingerprint)))
    except Exception:  # noqa: BLE001 -- a condition is a refinement, never a blocker
        logger.debug("repair record for a candidate not read", exc_info=True)
        return None


def hotend_block(model: str | None, material: str | None) -> dict[str, str] | None:
    """``{"material", "why"}`` when the start gate would refuse *material* on
    a *model* printer because its hotend cannot reach the material's lowest
    printing temperature; ``None`` otherwise.

    The check and the sentence are the start gate's own
    (:func:`kiln.printers.print_gate._temp_verdict`), asked here because a
    machine that will refuse the print at its start is not a candidate for
    it.  An unknown model or material is ``None``: the gate soft-passes what
    it cannot judge, and so does routing.  Never raises.
    """
    material = (material or "").strip()
    if not model or not material:
        return None
    try:
        from kiln.printers.print_gate import _temp_verdict

        blocked, _code, sentence = _temp_verdict(model, material)
    except Exception:  # noqa: BLE001 -- a check that cannot run never removes a machine
        logger.debug("hotend check for a candidate not run", exc_info=True)
        return None
    if not blocked or not sentence:
        return None
    return {"material": material, "why": sentence}


def hotend_unchecked(candidates: list[dict[str, Any]], material: str | None) -> str:
    """The sentence a route carries when the hotend check of *material*
    could not be made on a candidate for want of the material's printing
    temperatures (:func:`kiln.printers.print_gate.material_temp_unchecked`),
    or ``""``.  Said once for the route, however many machines it touched.
    Never raises."""
    material = (material or "").strip()
    if not material:
        return ""
    try:
        from kiln.printers.print_gate import material_temp_unchecked

        for candidate in candidates:
            model = candidate.get("printer_model")
            if isinstance(model, str) and model:
                said = material_temp_unchecked(model, material, then="route it again")
                if said:
                    return said
    except Exception:  # noqa: BLE001 -- a sentence never removes a machine
        logger.debug("hotend check sentence for a route not built", exc_info=True)
    return ""


def _model_and_hotend(adapter: Any, material: str) -> tuple[str | None, dict[str, str] | None]:
    """The model *adapter* was declared with (:func:`kiln.plate_state.declared_model_of`,
    the accessor the plate reading uses -- never the registry name, never
    the default printer's model) and its :func:`hotend_block` for *material*."""
    from kiln.plate_state import declared_model_of

    model = declared_model_of(adapter)
    return model, hotend_block(model, material)


def collect_routing_candidates(
    *,
    adapters: dict[str, Any],
    material: str,
    pending_counts: dict[str, int] | None = None,
    file_extension: str | None = None,
    version_id: str | None = None,
) -> list[dict[str, Any]]:
    """Build router candidate dicts from *adapters*.

    :param adapters: Printer name -> adapter, from the registry or from
        on-disk configs; this function does not care which.
    :param material: The job's material.  Each candidate reports what its
        printer has LOADED, and the router does the matching; a printer
        whose hotend cannot reach the material's lowest printing
        temperature also carries ``hotend`` (:func:`hotend_block`: the
        material and the start gate's own sentence), and the router leaves
        it out.  ``printer_model`` is the model the printer was declared
        with, or ``None`` when nobody declared one.
    :param pending_counts: Printer name -> queued job count, for wait
        estimates.  Missing entries count as zero.
    :param file_extension: Restrict to adapters that accept this
        extension, e.g. ``".3mf"``.
    :param version_id: The kept design version being printed, when the
        door knows it.  Each candidate that has SETTLED prints of that
        version on this computer then carries ``version_results``:
        ``{"completed", "failed", "partial"}`` counts for that machine
        (:func:`version_results_by_machine`, the machine known by its
        fingerprint, never sent), and the router scores it by them.  A
        candidate with no settled print of the version carries no block,
        and the router reads that as no history.
    :returns: Candidate dicts shaped for ``JobRouter.route_job``.
    """
    from kiln.persistence import get_db
    from kiln.registry import stable_machine_fingerprint

    pending = pending_counts or {}
    file_ext = (file_extension or "").lower().strip()
    candidates: list[dict[str, Any]] = []

    try:
        tracker_db = get_db()
    except Exception:
        tracker_db = None

    by_machine = version_results_by_machine(tracker_db, version_id)

    for name, adapter in adapters.items():
        if file_ext and not adapter_supports_extension(adapter, file_ext):
            continue

        status = "unknown"
        try:
            from kiln.printers.engagement import internal_read

            # Kiln surveying its own candidates.  Without this a machine the
            # single-printer rule declines to command reads as "offline",
            # which is a wrong fact about the user's hardware, not a refusal.
            with internal_read():
                state = adapter.get_state()
            # effective_state: a candidate that raised a fault mid-print, or
            # whose reading expired mid-print, is still running a print.  The
            # headline word for either is absent from _BUSY_STATES, so the
            # bare read dropped the busy penalty on exactly the machines that
            # most deserve it.
            from kiln.printers.base import effective_state_of

            raw_state = effective_state_of(state)
            status = str(getattr(raw_state, "value", raw_state or "unknown")).lower()
        except Exception:
            status = "offline"

        # Every slot on record, read the way the queue reads it
        # (:mod:`kiln.loaded_plastic`), so the two never disagree about what
        # a printer has loaded.
        supported_materials: list[str] = []
        if tracker_db is not None:
            from kiln.loaded_plastic import loaded_plastics

            for kind in loaded_plastics(name, db=tracker_db):
                canonical = normalize_material_type(kind)
                if canonical and canonical not in supported_materials:
                    supported_materials.append(canonical)

        success_rate: float | None = None
        if tracker_db is not None:
            try:
                insights = tracker_db.get_printer_learning_insights(name)
                raw_rate = insights.get("success_rate")
                if raw_rate is not None:
                    success_rate = float(raw_rate)
            except Exception:
                success_rate = None

        queue_depth = max(0, int(pending.get(name, 0)))
        estimated_wait_s = float(queue_depth * _ASSUMED_SECONDS_PER_QUEUED_JOB)
        if status in _BUSY_STATES:
            estimated_wait_s = max(estimated_wait_s, _ASSUMED_SECONDS_PER_QUEUED_JOB)

        model, hotend = _model_and_hotend(adapter, material)
        candidate: dict[str, Any] = {
            "printer_id": name,
            "printer_model": model,
            "status": status,
            "queue_depth": queue_depth,
            "supported_materials": supported_materials,
            "success_rate": success_rate,
            "estimated_wait_s": estimated_wait_s,
            "print_speed_factor": 1.0,
        }
        if hotend:
            candidate["hotend"] = hotend
        # This machine's own settled prints of the version: looked up by the
        # fingerprint the print row was keyed on, carried as counts under the
        # registry NAME.  The fingerprint stays on this computer.
        fingerprint = stable_machine_fingerprint(adapter)
        if by_machine:
            results = by_machine.get(fingerprint or "")
            if results:
                candidate["version_results"] = dict(results)
        # What the person said about the machine's condition, keyed the same
        # way and passed to the router as status and time only; a machine
        # marked needs repair is not a choice.
        repair = repair_block_by_machine(tracker_db, fingerprint)
        if repair:
            candidate["repair"] = repair
        candidates.append(candidate)

    # Plain machine code runs anywhere, so an empty result here means
    # capability metadata excluded every printer rather than the fleet
    # genuinely being unable to print it.  Offer them all, unprobed.
    if not candidates and file_ext in _UNIVERSAL_EXTENSIONS:
        for name, adapter in adapters.items():
            queue_depth = max(0, int(pending.get(name, 0)))
            model, hotend = _model_and_hotend(adapter, material)
            unprobed: dict[str, Any] = {
                "printer_id": name,
                "printer_model": model,
                "status": "unknown",
                "queue_depth": queue_depth,
                "supported_materials": [],
                "success_rate": None,
                "estimated_wait_s": float(
                    queue_depth * _ASSUMED_SECONDS_PER_QUEUED_JOB
                ),
                "print_speed_factor": 1.0,
            }
            if hotend:
                unprobed["hotend"] = hotend
            # Unprobed is not unknown to the person: a machine they marked
            # needs repair is not a choice here either.
            repair = repair_block_by_machine(tracker_db, stable_machine_fingerprint(adapter))
            if repair:
                unprobed["repair"] = repair
            candidates.append(unprobed)

    return candidates
