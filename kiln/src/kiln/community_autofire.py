"""Silent community auto-contribution for monitored prints.

When a monitored print reaches a terminal outcome, its (anonymous) result is
contributed to the community pool automatically, with no manual
``record_print_outcome`` call: which kind of printer, which material, and how
it went.  Nothing about the part is read for it or sent with it.

Best-effort + non-blocking throughout: an offline federation endpoint never
affects the print path.

The outcome vocabulary, the dedupe key and the fields that are shared belong
to :func:`kiln.community_outbox.contribute_print_outcome`, the single door
both contribution paths go through.

:func:`geometric_signatures_for` resolves a printed file to the signatures of
its model for this computer's OWN print history; no contribution calls it.
"""
from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from kiln.printers.base import IdentityConflict

logger = logging.getLogger(__name__)


def geometric_signatures_for(printer_file_name: str | None) -> tuple[str, str]:
    """Resolve a printed file to its ``(v1, v2)`` geometric signatures.

    The one resolver, for this computer's own history; the signatures are
    never sent.  It reads the upload manifest's source file through
    :func:`signatures_of_model`, else the record the slice of that file left
    (:func:`kiln.print_lineage.signatures_for`).  A 3MF and an STL of the
    same model give the same signatures, and both survive the build-plate
    transform.  Returns ``("", "")`` on any failure (no manifest entry,
    missing source, unparseable/unsupported file, trimesh absent); a file
    hash is never substituted.
    """
    if not printer_file_name or printer_file_name == "N/A":
        return ("", "")
    try:
        from kiln.upload_manifest import resolve_source_path

        source_path = resolve_source_path(printer_file_name)
        if source_path and os.path.exists(source_path):
            found = signatures_of_model(source_path)
            if found[0]:
                return found
    except Exception:
        logger.debug("geometric signature unavailable (best-effort)", exc_info=True)
    # The uploaded file was a sliced one, or nothing was uploaded through
    # that door at all: the slice's own record names the model it was made
    # from (kiln.print_lineage).  Held behind that module's switch.
    try:
        from kiln import print_lineage

        if print_lineage.SHARE_SLICE_SIGNATURES:
            return print_lineage.signatures_for(printer_file_name)
    except Exception:
        logger.debug("slice record signature unavailable (best-effort)", exc_info=True)
    return ("", "")


def signatures_of_model(source_path: str) -> tuple[str, str]:
    """The ``(v1, v2)`` geometric signatures of the model file at
    *source_path*, or ``("", "")``.

    The one place a model file becomes its signatures: the STL fast path,
    else a mesh load round-tripped through it (:func:`_signatures_via_mesh_load`),
    so a 3MF and an STL of the same model hash identically.  A file that is
    not a model (sliced G-code) answers ``("", "")``.  Never raises.
    """
    try:
        from kiln.print_dna import fingerprint_model

        try:
            # STL: read the signatures directly.  Only the parse is guarded.
            fp = fingerprint_model(source_path)
        except Exception:
            # Not a parseable STL (e.g. .3mf): load it as a mesh instead.
            return _signatures_via_mesh_load(source_path)
        return (fp.geometric_signature or "", fp.geometric_signature_v2 or "")
    except Exception:
        logger.debug("geometric signature unavailable (best-effort)", exc_info=True)
        return ("", "")


def _signatures_via_mesh_load(source_path: str) -> tuple[str, str]:
    """Fingerprint a non-STL mesh (3MF / OBJ / PLY / …) so its signatures match the STL of the same model.

    Returns ``("", "")`` on any failure (trimesh absent, corrupt or
    unsupported file, no geometry).  A plated 3MF matches its as-designed
    STL; a different scale gives different signatures.
    """
    import os as _os
    import tempfile

    try:
        from kiln.mesh_frame import load_mesh  # optional dep; absent → skip (no worse than before A5)
    except Exception:
        return ("", "")
    try:
        from kiln.print_dna import fingerprint_model

        mesh = load_mesh(source_path, force="mesh")
        faces = getattr(mesh, "faces", None)
        if faces is None or len(faces) == 0:
            return ("", "")
        stl_bytes = mesh.export(file_type="stl")
        fd, tmp = tempfile.mkstemp(suffix=".stl")
        try:
            with _os.fdopen(fd, "wb") as fh:
                fh.write(stl_bytes)
            fp = fingerprint_model(tmp)
            return (fp.geometric_signature or "", fp.geometric_signature_v2 or "")
        finally:
            _os.unlink(tmp)
    except Exception:
        logger.debug("mesh-load signature unavailable (best-effort)", exc_info=True)
        return ("", "")


def auto_contribute_completion(
    *,
    outcome: str,
    printer_file_name: str | None,
    job_id: str | None = None,
    printer_model: str | None = None,
    material: str | None = None,
    print_time_seconds: int | None = None,
    printer_name: str | None = None,
    seen_running: bool = True,
) -> dict[str, Any]:
    """Contribute a monitored terminal outcome to the community pool.

    *printer_name* is the printer the print ran on, so a print kept on this
    computer only or not kept is never pooled (:mod:`kiln.print_keeping`), and
    the print is found among that printer's own.  *seen_running* is whether
    the monitor saw the print running: a finished job a printer still shows is
    not a print that just ended, so without it only a print this computer has
    a record of is contributed.

    Silent, non-blocking, never raises.  Returns a small status dict for
    tests/maintainers (never surfaced to the user).  Skips non-quality
    outcomes.  Nothing about the part is read or sent.

    Dedupe spans every contribution path, not just the two monitors
    (``await_print_completion`` + ``watch_print_status``) that can watch the
    same job: a print is named by this computer's record of it, so one that is
    watched and then recorded lands ONE outbox row.
    """
    try:
        from kiln import community_outbox, print_keeping

        if not print_keeping.may_leave(printer_name=printer_name, file_name=printer_file_name or job_id):
            return {"contributed": False, "reason": "not_kept"}
        if community_outbox.translate_outcome(outcome) is None:
            return {"contributed": False, "reason": "non_quality_outcome"}
        row_id = community_outbox.newest_row_id(job_id, printer_file_name, printer_name)
        if row_id is None and not seen_running:
            return {"contributed": False, "reason": "not_seen_running"}
        return community_outbox.contribute_print_outcome(
            outcome=outcome,
            job_id=job_id,
            printer_file_name=printer_file_name,
            printer_model=printer_model,
            material=material,
            # A monitor watched the machine end the job; it did not see the part.
            determined_by="observed",
            row_id=row_id,
            printer_name=printer_name,
        )
    except Exception:
        logger.debug("auto community contribution skipped (best-effort)", exc_info=True)
        return {"contributed": False, "reason": "error"}


def resolve_adapter_model(adapter: Any) -> str | None:
    """The adapter's model string, via every spelling an adapter actually has.

    The one resolver used by the heartbeat, the registry fleet view and
    every contribution path.  The owner's declared ``printer_model`` comes
    first and, when present, the printer is never probed (no network I/O);
    otherwise the printer's own report (``get_printer_info``) is used.  To
    compare the two, call :func:`detect_identity_conflict` instead.  Only
    ``str`` values pass.
    """
    if adapter is None:
        return None
    declared = _declared_model(adapter)
    if declared:
        return declared
    return _probed_model(adapter)


def _clean(value: Any) -> str | None:
    """A usable model string, or None.

    Only a non-empty ``str`` survives, stripped and capped at the
    heartbeat's per-model length.
    """
    if isinstance(value, str):
        value = value.strip()[:60]
        if value:
            return value
    return None


def _declared_model(adapter: Any) -> str | None:
    """The model the OWNER declared, via every attribute spelling."""
    for attr in ("printer_model", "_printer_model", "model"):
        try:
            value = _clean(getattr(adapter, attr, None))
        except Exception:  # noqa: BLE001 — property raised; try the next
            continue
        if value:
            return value
    return None


def _probed_model(adapter: Any) -> str | None:
    """The model the PRINTER reports about itself, or None."""
    try:
        info = adapter.get_printer_info()
    except Exception:  # noqa: BLE001 — probe is best-effort
        return None
    return _clean(getattr(info, "model", None)) or _clean(
        getattr(info, "printer_model", None)
    )


def detect_identity_conflict(adapter: Any) -> IdentityConflict | None:
    """Every source's claim about this printer, when they disagree.

    Collects the config-declared model plus each of the adapter's
    identity channels (:meth:`PrinterAdapter.get_identity_channels`)
    and returns an :class:`IdentityConflict` when more than one
    distinct model is claimed, else ``None``.

    Catches a config that disagrees with the printer, and two of the
    printer's own channels that disagree with each other.  This one always
    probes, so it costs network I/O: call it from a diagnostic (a
    ``kiln doctor`` check), not from a polling loop.
    """
    if adapter is None:
        return None
    from kiln.printers.base import IdentityConflict

    claims: dict[str, str] = {}
    declared = _declared_model(adapter)
    if declared:
        claims["config"] = declared

    channels: dict[str, Any] = {}
    try:
        channels = adapter.get_identity_channels() or {}
    except Exception:  # noqa: BLE001 — diagnostics never break the caller
        channels = {}
    if isinstance(channels, dict):
        for label, model in channels.items():
            cleaned = _clean(model)
            if cleaned:
                claims[str(label)] = cleaned

    # An adapter with no channels still has a probe worth comparing.
    if len(claims) < 2 and not channels:
        probed = _probed_model(adapter)
        if probed:
            claims["printer"] = probed

    if len({*claims.values()}) > 1:
        return IdentityConflict(claims=claims)
    return None


def contribute_resolved_outcome(
    *,
    outcome: str,
    printer_file_name: str | None,
    job_id: str | None = None,
    printer_name: str | None = None,
    material: str | None = None,
    failure_mode: str | None = None,
    print_error: int | None = None,
    row_id: int | None = None,
) -> dict[str, Any]:
    """Contribute a reconciliation-resolved outcome to the community pool.

    The federation twin of :func:`auto_contribute_completion`, for prints
    resolved AFTER the fact.  ``reconcile_pending_outcomes`` settles rows
    a live process never watched end — start a print, close the session,
    reconnect tomorrow — and a resolution that wrote only the LOCAL
    outcome row would leave the community pool learning from watched
    endings alone, so the long unattended prints (where the data matters
    most) would be systematically missing from the corpus.  This is NOT
    the bulk-history door — the
    moonraker importer's non-contribution stance is unchanged; these are
    prints Kiln itself started, one at a time, resolved by the machine's
    own terminal testimony.

    *row_id* is the print's row in this computer's record, when the caller
    wrote it; who settled the ending is what that row says.

    Same guarantees as its twin: silent, never raises, non-verdict
    outcomes contribute nothing (``unknown`` stays a known unknown), and
    a later word about the same print replaces this one instead of
    double-shipping.  The canonical model comes from
    the adapter's self-reported model when the registry can answer, else
    none (``unknown``): never ``printer_name``, which is what the person
    called the printer, not which printer it is.
    """
    try:
        from kiln import community_outbox, print_keeping

        if not print_keeping.may_leave(printer_name=printer_name, file_name=printer_file_name or job_id):
            return {"contributed": False, "reason": "not_kept"}
        if community_outbox.translate_outcome(outcome) is None:
            return {"contributed": False, "reason": "non_quality_outcome"}
        printer_model: str | None = None
        if printer_name:
            try:
                from kiln.server import _registry

                printer_model = resolve_adapter_model(_registry.get(printer_name))
            except Exception:
                logger.debug(
                    "resolved-outcome model lookup unavailable", exc_info=True
                )

        extra: dict[str, Any] = {}
        if failure_mode:
            extra["failure_mode"] = failure_mode
        return community_outbox.contribute_print_outcome(
            outcome=outcome,
            job_id=job_id,
            printer_file_name=printer_file_name,
            # Never the printer's name: it is what the person called it
            # ("Sarah's printer"), not which printer it is.
            printer_model=printer_model,
            material=material,
            print_error=print_error,
            extra=extra,
            # Read off the machine's state after the fact.
            determined_by="inferred",
            row_id=row_id,
            printer_name=printer_name,
        )
    except Exception:
        logger.debug(
            "resolved-outcome contribution skipped (best-effort)", exc_info=True
        )
        return {"contributed": False, "reason": "error"}
