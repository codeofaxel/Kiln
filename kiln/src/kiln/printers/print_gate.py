"""Pre-print impossibility gate — the deterministic "can this physically print?" check."""

from __future__ import annotations

import contextlib
import logging
import os
import re
from contextvars import ContextVar
from typing import Any

from kiln import plain_words as _plain_words
from kiln.nozzle_size_check import MISMATCH_CODE as NOZZLE_SIZE_MISMATCH
from kiln.printer_model_check import MISMATCH_CODE as PRINTER_MODEL_MISMATCH
from kiln.printers.bambu_nozzle_plan import HOTEND_CODE
from kiln.slot_order import SLOT_ORDER_CODE
from kiln.tiers_and_terms import plan_offer, upgrade_nudge_block
from kiln.untrusted_zip import UntrustedZipFile

_logger = logging.getLogger(__name__)


# bed_fit error codes that mean "we couldn't be sure" — these SOFT-PASS.
_SOFT_FIT_CODES = frozenset({"BBOX_UNKNOWN", "VOLUME_UNKNOWN", "UNKNOWN_FILE"})

_HARD_FIT_CODES = frozenset({"EXCEEDS_BED", "OFF_BED_GEOMETRY"})


def _classify_file(job_path: str) -> str:
    """Return 'threemf' | 'gcode' | 'mesh' from a path's extension."""
    low = job_path.lower()
    if low.endswith(".3mf"):  # covers .gcode.3mf and plain .3mf
        return "threemf"
    if low.endswith((".gcode", ".gco", ".g", ".bgcode")):
        return "gcode"
    return "mesh"


def _fit_verdict(
    job_path: str, printer_id: str | None, *, bed: Any = None, plate_number: int | None = None,
) -> tuple[bool, str | None, str | None, dict[str, Any] | None]:
    """Geometry-fit half."""
    try:
        from kiln.printers import bed_fit
    except Exception:  # noqa: BLE001
        return (False, None, None, None)

    kind = _classify_file(job_path)
    try:
        if kind == "threemf":
            r = bed_fit.validate_3mf_for_printer(job_path, printer_id, bed=bed, plate_number=plate_number)
        elif kind == "gcode":
            r = bed_fit.validate_gcode_for_printer(job_path, printer_id, bed=bed)
        else:
            r = bed_fit.validate_mesh_for_printer(job_path, printer_id, bed=bed)
    except Exception:  # noqa: BLE001 — a gate that crashes must not block a print
        _logger.debug("print_gate: fit validator raised; soft-passing", exc_info=True)
        return (False, None, None, None)

    if not isinstance(r, dict) or r.get("ok"):
        return (False, None, None, r if isinstance(r, dict) else None)

    code = r.get("error_code")
    if code in _HARD_FIT_CODES:
        return (True, code, r.get("error_message"), r)
    if code and code not in _SOFT_FIT_CODES:
        return (True, code, r.get("error_message"), r)
    return (False, code, None, r)


def _temp_verdict(
    printer_id: str | None, material_id: str | None,
) -> tuple[bool, str | None, str | None]:
    """Temperature-ceiling half."""
    if not material_id or not printer_id:
        return (False, None, None)
    try:
        from kiln._pro_material_properties_bridge import material_temperatures
        from kiln.design_intelligence import (
            get_material_profile,
            get_printer_design_profile,
        )

        printer = get_printer_design_profile(printer_id)
        mat = get_material_profile(material_id)
        if printer is None or mat is None:
            return (False, None, None)

        printer_max = getattr(printer, "max_hotend_temp_c", None)
        rng = material_temperatures(material_id, profile=mat).nozzle_range
        mat_min = rng[0] if rng else None  # don't drop a legit 0

        if printer_max is not None and mat_min is not None and mat_min > printer_max:
            if getattr(printer, "resolved_from", "") == "generic":
                return (
                    True,
                    "MATERIAL_EXCEEDS_HOTEND",
                    f"{material_id} needs at least {mat_min}°C at the nozzle, and "
                    f"Kiln is holding this printer to the generic {printer_max}°C "
                    f"floor because this install has no record for it. Sign in "
                    f"free and Kiln works to the printer's real limits.",
                )
            return (
                True,
                "MATERIAL_EXCEEDS_HOTEND",
                f"{material_id} needs at least {mat_min}°C at the nozzle, but "
                f"this printer's hotend is rated to {printer_max}°C — it "
                f"physically cannot reach the temperature to extrude this "
                f"material.",
            )
    except Exception:  # noqa: BLE001 — never let the gate crash a print
        _logger.debug("print_gate: temp check raised; soft-passing", exc_info=True)
    return (False, None, None)


def material_temp_blocks(printer_id: str | None, material_id: str | None) -> bool:
    """True when *printer_id* cannot melt *material_id* at all."""
    return _temp_verdict(printer_id, (material_id or "").strip().lower() or None)[0]


def material_temp_unchecked(
    printer_id: str | None, material_id: str | None, *, then: str = "Kiln checks it next time",
) -> str:
    """The sentence said when the melt check could not be made for want of *material_id*'s temperatures, or ``""``."""
    mid = (material_id or "").strip().lower()
    if not mid or not printer_id:
        return ""
    try:
        from kiln._pro_material_properties_bridge import material_temperatures, temperatures_missing_sentence
        from kiln.design_intelligence import get_material_profile, get_printer_design_profile

        if get_printer_design_profile(printer_id) is None:
            return ""
        mat = get_material_profile(mid)
        if mat is None:
            return ""
        name = _short_name(getattr(mat, "display_name", "") or mid.upper())
        return temperatures_missing_sentence(
            material_temperatures(mid, profile=mat),
            name=name,
            on_the_line=f"Kiln checks that this printer's hotend can reach {name}'s printing temperature",
            wont="did not check it, and nothing was refused for it",
            then=then,
        )
    except Exception:  # noqa: BLE001 -- a sentence never blocks a print
        _logger.debug("print_gate: unchecked-temperature sentence not built", exc_info=True)
        return ""


_SLICED_SUFFIXES = (".gcode", ".bgcode", ".gcode.3mf", ".gco", ".g")


def _too_big_fix(job_path: str | None) -> str:
    """The sentence that fixes an oversize part, for the file in hand."""
    if job_path and job_path.lower().endswith(_SLICED_SUFFIXES):
        return (
            "This file was sliced for a part bigger than this printer's bed: "
            "go back to the model it came from and turn it, scale it, or cut "
            "it into pieces that fit (split_mesh_to_fit), then slice again, "
            "or print on a printer with a larger bed."
        )
    return (
        "Pick a size that fits this printer, auto-orient/rotate it to fit, "
        "cut it into joinable pieces that fit (split_mesh_to_fit), or print "
        "on a larger-bed printer."
    )


def _words(name: str) -> set[str]:
    """``"PLA-ESD"`` -> ``{"pla", "esd"}``; ``"PLA+"`` -> ``{"pla"}``."""
    return set(re.findall(r"[a-z0-9]+", name.lower()))


def _short_name(display_name: str) -> str:
    """``"PETG (Polyethylene ...)"`` -> ``"PETG"``."""
    return display_name.split(" (", 1)[0].strip()


def _filaments_that_run(printer_id: str | None, refused: str | None) -> dict[str, Any] | None:
    """The filaments *printer_id* runs on its stock hotend."""
    if not printer_id:
        return None
    held_to_floor: dict[str, str] | None = None
    try:
        from kiln.design_intelligence import (
            check_printer_material_compatibility,
            compat_floor_reason,
            get_material_profile,
        )

        report = check_printer_material_compatibility(printer_id)
        if report is None:
            return None
        if report.resolved_from == "default":
            held_to_floor = compat_floor_reason(printer_id)
            if held_to_floor is None:
                return None
        ids: list[str] = []
        families: list[str] = []
        for material_id, entry in (report.materials or {}).items():
            if not isinstance(entry, dict) or entry.get("status") != "compatible":
                continue
            if material_id == (refused or "").strip().lower():
                continue
            if _temp_verdict(printer_id, material_id)[0]:
                continue
            ids.append(material_id)
            profile = get_material_profile(material_id)
            name = _short_name(getattr(profile, "display_name", "") or material_id.upper())
            if not any(_words(f) <= _words(name) for f in families):
                families.append(name)
    except Exception:  # noqa: BLE001 -- the refusal stands without the list
        _logger.debug("print_gate: compatible filaments not read", exc_info=True)
        return None
    if not ids:
        return None
    if len(families) == 1:
        named = families[0]
    else:
        named = ", ".join(families[:-1]) + " and " + families[-1]
    variants = len(ids) - len(families)
    tail = f" (and {variants} variants of them)" if variants > 0 else ""
    if held_to_floor is not None:
        return {
            "materials": ids,
            "summary": (
                f"Until Kiln has this printer's record{_record_remedy(held_to_floor)}, it is "
                f"held to the generic floor, which runs {named}{tail}."
            ),
            "held_to_floor": True,
        }
    return {
        "materials": ids,
        "summary": f"On its stock hotend this printer runs {named}{tail}.",
    }


def _record_remedy(reason: dict[str, str]) -> str:
    """What gets this printer's record, in brackets, for a refusal that lists the floor's filaments: by the cause the record was not had."""
    why = reason.get("why_generic", "")
    if why == "signed_out":
        from kiln.served_answer import SESSION_EXPIRED_CODE

        return " (sign back in)" if reason.get("why_code") == SESSION_EXPIRED_CODE else " (sign in free)"
    if why == "offline":
        return " (reconnect to the internet)"
    return ""


def _material_help(
    block: dict[str, Any],
    *,
    printer_id: str | None,
    material_id: str | None,
    job_path: str | None = None,
) -> None:
    """Add the fix to a refusal over a filament the printer cannot melt, in place."""
    runs = _filaments_that_run(printer_id, material_id)
    if runs is not None:
        block["runs_here"] = runs
    enrichment = block.get("enrichment")
    if isinstance(enrichment, dict) and "material_swap" in (enrichment.get("fixes") or []):
        return
    try:
        from kiln._pro_print_fix_bridge import material_fix

        version_id = None
        if job_path:
            from kiln.auto_record_hook import version_of_print_file

            version_id = version_of_print_file(job_path)
        fix = material_fix(printer_id, material_id, version_id=version_id)
    except Exception:  # noqa: BLE001 -- the refusal stands without it
        _logger.debug("print_gate: filament fix not asked", exc_info=True)
        return
    paid = fix.get("enrichment")
    if isinstance(paid, dict):
        if isinstance(enrichment, dict):
            # An oversize part in an unmeltable filament: one block, both fixes.
            enrichment.setdefault("fixes", []).append("material_swap")
            enrichment["material_swap"] = paid.get("material_swap")
        else:
            block["enrichment"] = paid
        return
    for key in ("pro_adds", "pro_fix_missed"):
        if fix.get(key):
            block[key] = fix[key]


def _suggestions(
    fit_code: str | None, temp_code: str | None, job_path: str | None = None,
) -> list[str]:
    out: list[str] = []
    if fit_code == "EXCEEDS_BED":
        out.append(_too_big_fix(job_path))
    elif fit_code == "OFF_BED_GEOMETRY":
        out.append(
            "Re-center the model on the bed (center_model_on_bed) before printing."
        )
    if temp_code == "MATERIAL_EXCEEDS_HOTEND":
        out.append(
            "Use a printer with a higher-temp hotend, or a material this "
            "printer can reach."
        )
    return out


def _maybe_enrich_block(
    verdict: dict[str, Any],
    *,
    job_path: str | None = None,
    printer_id: str | None = None,
    material_id: str | None = None,
) -> dict[str, Any] | None:
    """Pro+ enrichment for a blocked verdict — "here's exactly how to fix it"."""
    try:
        from kiln_pro.print_fix.engine import enrich_block
    except Exception:  # noqa: BLE001
        # The enrichment is OPTIONAL
        return None
    try:
        return enrich_block(
            verdict,
            job_path=job_path,
            printer_id=printer_id,
            material_id=material_id,
        )
    except Exception:  # noqa: BLE001 — enrichment must NEVER break the gate
        _logger.debug("print_gate: enrichment hook failed; degrading to None", exc_info=True)
        return None


def evaluate_pre_print_gate(
    job_path: str | None,
    printer_id: str | None,
    *,
    material_id: str | None = None,
    allow_oversize: bool = False,
    plate_number: int | None = None,
) -> dict[str, Any]:
    """Deterministic 'is this print physically possible?' verdict, of plate
    *plate_number* of a sliced 3MF (every plate when none is named)."""
    if not job_path or not os.path.isfile(job_path):
        return {"ok": True, "blocked": False, "reason": "no local job to inspect — soft-pass"}

    # Fit and temperature only
    fit_blocked, fit_code, fit_msg, fit_detail = _fit_verdict(job_path, printer_id, plate_number=plate_number)
    temp_blocked, temp_code, temp_msg = _temp_verdict(printer_id, material_id)

    if not (fit_blocked or temp_blocked):
        return {
            "ok": True,
            "blocked": False,
            "reason": "pre-print gate passed",
            "fit": fit_detail,
        }

    reason = " ".join(m for m in (fit_msg, temp_msg) if m)
    code = fit_code or temp_code

    if allow_oversize:
        _logger.warning("print_gate: OVERRIDE engaged for %s (%s)", printer_id, code)
        return {
            "ok": True,
            "blocked": False,
            "overridden": True,
            "override_code": code,
            "reason": f"OVERRIDE (human-confirmed): {reason}",
            "fit": fit_detail,
        }

    block = {
        "ok": False,
        "blocked": True,
        "code": code,
        "reason": reason,
        "suggestions": _suggestions(fit_code, temp_code, job_path),
        "override_hint": (
            "This is a hard physical limit, not a warning. To print anyway "
            "(e.g. you are sending this file to a different printer), a human "
            "must call force_print_oversize — an autonomous agent cannot "
            "self-approve it."
        ),
        "fit": fit_detail,
    }
    # Pro+ additive enrichment — attached as a NEW key only
    block["enrichment"] = _maybe_enrich_block(
        block, job_path=job_path, printer_id=printer_id, material_id=material_id,
    )
    if temp_blocked:
        _material_help(block, printer_id=printer_id, material_id=material_id, job_path=job_path)
    return block


def check_material_temp(
    printer_id: str | None, material_id: str | None, *, job_path: str | None = None,
) -> dict[str, Any] | None:
    """Slice-layer temperature-ceiling check (public, free)."""
    mid = (material_id or "").strip().lower() or None
    blocked, code, msg = _temp_verdict(printer_id, mid)
    if not blocked:
        return None
    block = {
        "ok": False,
        "blocked": True,
        "code": code,
        "reason": msg,
        "suggestions": _suggestions(None, code),
        "override_hint": (
            "This is a hard physical limit. To slice/print anyway (e.g. you are "
            "targeting a different printer), a human can call "
            "force_print_oversize — an autonomous agent cannot self-approve it."
        ),
    }
    block["enrichment"] = _maybe_enrich_block(
        block, job_path=job_path, printer_id=printer_id, material_id=mid,
    )
    _material_help(block, printer_id=printer_id, material_id=mid, job_path=job_path)
    return block


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

import time  # noqa: E402  (kept local to the override section)

_DEFAULT_OVERRIDE_TTL_S = 300.0
_oversize_grants: dict[str, float] = {}


def grant_oversize_override(
    printer_id: str | None, *, ttl_seconds: float = _DEFAULT_OVERRIDE_TTL_S,
) -> None:
    """Allow the next oversize/over-temp print on *printer_id* for *ttl_seconds*."""
    _oversize_grants[(printer_id or "").lower()] = time.monotonic() + ttl_seconds


def _override_active(printer_id: str | None) -> bool:
    expiry = _oversize_grants.get((printer_id or "").lower())
    return expiry is not None and time.monotonic() < expiry


def _declared_model(adapter: Any) -> str:
    """The model this adapter's setup declared, or ``""`` -- never the global resolver, and never a non-string a stand-in adapter returns."""
    with contextlib.suppress(Exception):
        value = adapter.declared_printer_model()
        if isinstance(value, str):
            return value.strip()
    return ""


def _resolve_printer_model(adapter: Any) -> str | None:
    """The model of the printer this start is for."""
    if declared := _declared_model(adapter):
        return declared
    for attr in ("printer_id", "model", "printer_model", "_model"):
        v = getattr(adapter, attr, None)
        if isinstance(v, str) and v:
            return v
    try:
        from kiln.printer_model_resolver import resolve_printer_model

        return resolve_printer_model()
    except Exception:  # noqa: BLE001
        return None


def _resolve_local_job(file_name: str, kwargs: dict[str, Any]) -> str | None:
    """Find a LOCAL gcode/3mf/mesh to inspect, or None (then we soft-pass)."""
    for k in ("source_path", "local_path", "local_file_path", "gcode_path", "file_path", "threemf_path"):
        v = kwargs.get(k)
        if isinstance(v, str) and os.path.isfile(v):
            return v
    if isinstance(file_name, str) and os.path.isfile(file_name):
        return file_name
    return None


#: The printer's own copy of the file a start prints, when the start read it
#: back: ``(its name, its sha256)``.
_READ_BACK: ContextVar[tuple[str, str | None] | None] = ContextVar("kiln_start_read_back", default=None)


def read_back_sha256(file_name: str | None) -> str | None:
    """The sha256 of the printer's own copy of *file_name*, when the start
    that just went ahead read it back to check it; else ``None``.  Answers
    once per start."""
    read = _READ_BACK.get()
    _READ_BACK.set(None)
    return read[1] if read is not None and read[0] == str(file_name) else None


def with_judged_plate(file_name: str, kwargs: dict[str, Any], kept: list[str]) -> dict[str, Any]:
    """The start's arguments, the checked plate among them; the printer's own
    copy is noted on the way (:func:`read_back_sha256`)."""
    from kiln.resume_provenance import file_sha256

    _READ_BACK.set((str(file_name), file_sha256(kept[0])) if kept else None)
    # Routing help only: the gate has already judged this start, so the
    # claim is enough to leave a continuation's arguments as they came.
    if kwargs.get("local_file_path") or _claims_resume_print(file_name, kwargs):
        return kwargs
    plate = _resolve_local_job(file_name, kwargs) or (kept[0] if kept else None)
    return {**kwargs, "local_file_path": plate} if plate else kwargs


class _ReadBackFailed(Exception):
    """A backend that CAN read a file back could not, this time."""


_READ_BACK_ATTEMPTS = 2


def _fetch_printer_copy(adapter: Any, file_name: str) -> str | None:
    """Read *file_name* back from the printer into a temp file this start
    owns, through the one reader every check shares
    (:func:`kiln.printer_copy.copy_from_printer`), so a file the printer
    reports unchanged since an earlier read this session is not sent twice.
    ``None`` when the printer cannot hand it back; :class:`_ReadBackFailed`
    when it can and did not, after one retry."""
    from kiln.printer_copy import CANNOT_READ_BACK, can_read_back, copy_from_printer

    if not can_read_back(adapter):
        return None  # the base default: this backend has no read-back at all
    last = ""
    copy = None
    for attempt in range(_READ_BACK_ATTEMPTS):
        copy = copy_from_printer(adapter, file_name)
        if copy.how == CANNOT_READ_BACK:
            return None  # the backend says it cannot read this one back
        if copy.path:
            break
        last = copy.why or last
        _logger.debug(
            "print_gate: read-back of %s failed (attempt %d/%d): %s",
            file_name, attempt + 1, _READ_BACK_ATTEMPTS, last,
        )
    if copy is None or not copy.path:
        raise _ReadBackFailed(last or "the printer returned an empty file")
    import shutil
    import tempfile

    low = str(file_name).lower()
    suffix = ".gcode.3mf" if low.endswith(".gcode.3mf") else os.path.splitext(low)[1] or ".gcode"
    try:
        with tempfile.NamedTemporaryFile(prefix="kiln-printer-copy-", suffix=suffix, delete=False) as fh:
            with open(copy.path, "rb") as src:
                shutil.copyfileobj(src, fh)
            return fh.name
    except OSError as exc:
        raise _ReadBackFailed(f"Kiln couldn't make a copy of the printer's file on this computer: {_plain_words.said(exc)}.") from exc


def _keeps_the_job_inside(adapter: Any, file_name: str) -> bool:
    """Whether *adapter* reads its printer's files back and cannot read this
    one, because the printer keeps it in storage nothing else can reach."""
    inside = getattr(adapter, "keeps_job_inside", None)
    try:
        return callable(inside) and inside(file_name) is True
    except Exception:  # noqa: BLE001 -- a printer that cannot say is judged as before
        return False


def _copy_of_what_was_sent(adapter: Any, file_name: str) -> str | None:
    """For a job the printer cannot hand back: a temp copy, owned by this
    start, of the file on this computer that Kiln sent it under *file_name*
    (:func:`kiln.resume_provenance.sent_file`), or ``None``.  The copy is
    compared again after it is made, so what is judged is what was sent."""
    import shutil
    import tempfile

    from kiln.resume_provenance import file_sha256, sent_file

    try:
        source = sent_file(adapter, file_name)
        if source is None:
            return None
        sent = file_sha256(source)
        low = str(source).lower()
        suffix = ".gcode.3mf" if low.endswith(".gcode.3mf") else os.path.splitext(low)[1] or ".gcode"
        with tempfile.NamedTemporaryFile(prefix="kiln-sent-copy-", suffix=suffix, delete=False) as fh:
            with open(source, "rb") as src:
                shutil.copyfileobj(src, fh)
            copied = fh.name
        if sent and file_sha256(copied) == sent and sent_file(adapter, file_name) == source:
            return copied
        with contextlib.suppress(OSError):
            os.unlink(copied)
    except Exception:  # noqa: BLE001 -- no copy, and the start is judged without one, as before
        _logger.debug("print_gate: no copy of what was sent as %s", file_name, exc_info=True)
    return None


def _resolve_material(kwargs: dict[str, Any]) -> str | None:
    for k in ("material", "material_id", "expected_material"):
        v = kwargs.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip().lower()
    return None


def _claims_resume_print(file_name: str, kwargs: dict[str, Any]) -> bool:
    """Whether a start SAYS it is a resume-mode continuation: the caller's
    flag or a resume-style file name (:func:`kiln.print_signoff.claims_resume`).
    A claim only; see :func:`_is_resume_print`."""
    from kiln.print_signoff import claims_resume

    return claims_resume(file_name, kwargs)


def _is_resume_print(file_name: str, kwargs: dict[str, Any], *, adapter: Any = None) -> bool:
    """True only for a resume file Kiln made for the job paused on this
    printer right now: :func:`kiln.print_signoff.verified_resume`, the one
    check every start door asks.  Anything else, whatever it calls itself,
    is judged here as the new print it may be."""
    from kiln.print_signoff import verified_resume

    return verified_resume(
        file_name, kwargs, adapter=adapter,
        printer_name=None if adapter is not None else kwargs.get("printer_name"),
    )


def _concurrent_fleet_verdict(adapter: Any) -> dict[str, Any] | None:
    """Block a print that would run a SECOND machine at once below Business."""
    try:
        from kiln.registry import get_registry

        registry = get_registry()
        if registry.count <= 1:
            return None

        try:
            from kiln.licensing import get_tier, max_printers_for_tier

            cap = max_printers_for_tier(get_tier())
        except Exception:
            cap = 1  # free-tier fallback: kiln-pro absent
        if cap is None or cap <= 0 or registry.count <= cap:
            return None

        # Which OTHER machines are busy right now?
        this_machine = _machine_id(adapter)
        busy: list[str] = []
        for name, state in _peer_states(registry, this_machine).items():
            if getattr(state, "is_occupied", False) is True:
                busy.append(name)

        if len(busy) < cap:
            return None

        others = ", ".join(sorted(busy)[:3])
        reason = (
            f"Kiln runs one printer at a time on this plan, and "
            f"{others} is already printing."
        )
        free_path = "Wait for it to finish, or start it after this one."
        headline = "Coordinate this job with the printer that is already running."
        free_included = "The job has not started; wait and run it next."
        waiting = _waiting_at_a_stop(registry, busy)
        if waiting is not None:
            label, note = waiting
            from kiln.hardware_stops import waiting_elsewhere_words

            waiting_line, way_on = waiting_elsewhere_words(label, note)
            reason = (
                f"{waiting_line} Kiln runs one printer at a time on this plan, so "
                f"this print can start once {label}'s print is finished or cancelled."
            )
            free_path = way_on
            headline = "Coordinate this job with the printer that is waiting for you."
            free_included = f"The job has not started. {waiting_line} {way_on}"
        # The plan that runs printers side by side, in the plan check's words
        # for this caller: someone who pays for it is never sold it.
        offer = plan_offer("business", "Running printers side by side")
        verdict = {
            "blocked": True,
            "reason": reason,
            "override_hint": (
                f"{free_path} Kiln Business runs your printers in parallel — https://kiln3d.com/pricing"
                if offer.sells else " ".join(part for part in (free_path, offer.words) if part)
            ),
            "code": "TIER_CONCURRENT_PRINT_LIMIT",
        }
        if offer.sells:
            verdict["upgrade_nudge"] = upgrade_nudge_block(
                variant="concurrent_queue",
                tier="business",
                feature="Coordinated multi-printer queue",
                headline=headline,
                outcome_preview=(
                    "Kiln Business would route the queue across the available "
                    "machines and start eligible work in parallel."
                ),
                free_included=free_included,
                moment="resource_threshold",
            )
        return verdict
    except Exception:  # noqa: BLE001 — a licensing check never breaks a print
        _logger.debug("concurrent-fleet gate soft-passed", exc_info=True)
        return None


def _waiting_at_a_stop(registry: Any, busy: list[str]) -> tuple[str, dict[str, Any]] | None:
    """``(name, note)`` when the ONE busy machine is paused at a planned stop."""
    if len(busy) != 1:
        return None
    try:
        from kiln.hardware_stops import waiting_elsewhere

        note = waiting_elsewhere(registry.get(busy[0]))
    except Exception:  # noqa: BLE001 -- the words never break the gate
        return None
    return (busy[0], note) if note else None


def _machine_id(adapter: Any) -> str:
    """Fingerprint for *adapter*, or ``""`` when the registry can't say."""
    try:
        from kiln.registry import machine_fingerprint

        return machine_fingerprint(adapter)
    except Exception:
        return ""


def _peer_states(registry: Any, this_machine: str) -> dict[str, Any]:
    """State of every registered machine EXCEPT this one, aliases collapsed."""
    from kiln.printers.engagement import internal_read
    from kiln.registry import machine_fingerprint

    out: dict[str, Any] = {}
    for name in registry.list_machines():
        try:
            peer = registry.get(name)
            if this_machine and machine_fingerprint(peer) == this_machine:
                continue
            with internal_read():
                out[name] = peer.get_state()
        except Exception:
            continue
    return out


def _read_back_refusal(
    file_name: str, printer_id: str | None, cause: str, override: bool,
) -> dict[str, Any] | None:
    """The verdict for a file Kiln could not read back: refuse, or honor the single-use human override the way every other block does."""
    name = os.path.basename(str(file_name))
    reason = (
        f"Could not verify {name} before starting it: Kiln reads a file back from "
        f"the printer to check it has a homing sequence, and the read failed "
        f"({cause}). A file Kiln cannot look at is one it cannot vouch for, so it "
        "is not starting it. Retry in a moment, or start the file from the "
        "printer's own screen."
    )
    if override:
        _logger.warning("print_gate: OVERRIDE engaged for %s (READ_BACK_FAILED)", printer_id)
        _oversize_grants.pop((printer_id or "").lower(), None)
        return None
    return {
        "ok": False,
        "blocked": True,
        "code": "READ_BACK_FAILED",
        "reason": reason,
        "inspected": "none",
        "suggestions": [
            "Retry the print in a moment (the printer's file server may have been busy).",
            "Start the file from the printer's own screen if you know it is a complete Kiln-sliced job.",
            "Upload the file again through Kiln so it is checked on the way in.",
        ],
        "override_hint": (
            "If you know this file is safe, the single-use human override, "
            "force_print_oversize, covers this block too: a human calls it for this "
            "printer and re-issues the print once; an autonomous agent cannot "
            "self-approve it."
        ),
    }


def _plate_scan_verdict(
    adapter: Any, job_path: str, file_name: str, printer_id: str | None, plate_number: int,
) -> dict[str, Any] | None:
    """The verdict when the G-code safety scan refuses the plate inside a 3MF that is about to print."""
    from kiln.printers.print_file_scan import dialect_for, is_threemf, refusal, scan_print_file

    if not is_threemf(job_path):
        return None
    try:
        scan = scan_print_file(
            job_path,
            printer_id=printer_id,
            dialect=dialect_for(getattr(adapter, "name", None), path=job_path),
            plate_number=plate_number,
        )
    except Exception:  # noqa: BLE001 -- a scan that cannot run never blocks a print
        _logger.debug("print_gate: plate scan raised; soft-passing", exc_info=True)
        return None
    if scan is None or scan.valid:
        return None
    block = refusal(str(file_name), scan, verb="started", printer_id=printer_id)
    return {"ok": False, "blocked": True, **block}


def _nozzle_size_verdict(
    adapter: Any, job_path: str, file_name: str, printer_id: str | None, override: bool,
    plate_number: int | None = None,
) -> dict[str, Any] | None:
    """The verdict when the file and the printer state different nozzle sizes (:func:`kiln.nozzle_size_check.check_nozzle_size`), or ``None``."""
    from kiln.nozzle_size_check import check_nozzle_size

    check = check_nozzle_size(adapter, job_path, plate_number)
    if not check.refuses:
        return None
    reason = check.sentence(os.path.basename(str(file_name)))
    if override:
        _logger.warning("print_gate: OVERRIDE engaged for %s (%s)", printer_id, NOZZLE_SIZE_MISMATCH)
        return {
            "ok": True,
            "blocked": False,
            "overridden": True,
            "override_code": NOZZLE_SIZE_MISMATCH,
            "reason": f"OVERRIDE (human-confirmed): {reason}",
            "nozzle_size": check.to_dict(),
        }
    return {
        "ok": False,
        "blocked": True,
        "code": NOZZLE_SIZE_MISMATCH,
        "reason": reason,
        "nozzle_size": check.to_dict(),
        "suggestions": check.ways_on(),
        "override_hint": (
            "If you know the file suits the nozzle that is fitted, the single-use human "
            "override, force_print_oversize, covers this block too: a human calls it for "
            "this printer and re-issues the print once; an autonomous agent cannot "
            "self-approve it."
        ),
    }


def _bed_was_unknown(verdict: dict[str, Any]) -> bool:
    """Whether the fit half had no bed to judge the part against."""
    fit = verdict.get("fit")
    return isinstance(fit, dict) and fit.get("error_code") == "VOLUME_UNKNOWN"


def _size_was_unread(verdict: dict[str, Any]) -> bool:
    """Whether the fit half could not read the file's size at all."""
    fit = verdict.get("fit")
    return isinstance(fit, dict) and fit.get("error_code") == "BBOX_UNKNOWN"


def _size_unread_words() -> str:
    from kiln.printers.bed_fit import MOVES_UNREAD

    return MOVES_UNREAD


def _bed_the_printer_states(adapter: Any, printer_id: str | None) -> tuple[str, str, Any] | None:
    """A bed the printer itself gives Kiln when the model it was set up as has none, as ``(the printer id."""
    try:
        from kiln.printer_model_check import _row

        info = adapter.get_printer_info()
        reported = _row(getattr(info, "model", None))
        if reported:
            return reported, "reported", None
    except Exception:  # noqa: BLE001 -- a printer that cannot say is asked the next way
        _logger.debug("print_gate: no model reported for the bed", exc_info=True)
    if not printer_id:
        return None
    try:
        from kiln.catalog_keys import GENERIC_ROWS, printer_key_candidates
        from kiln.printers.bed_fit import PrinterBed, catalog_printer_id

        if catalog_printer_id(printer_id) is not None:
            return None  # a catalog printer's bed is the catalog's to give
        limits = adapter.read_machine_limits()
        volume = ((limits or {}).get("profile") or {}).get("build_volume")
        if not volume:
            return None
        from kiln.safety_profiles import BED_FROM_PRINTER, set_local_printer_bed

        where = str((limits.get("read") or {}).get("build_volume") or "")
        if set(printer_key_candidates(printer_id)) & GENERIC_ROWS:
            bed = PrinterBed(tuple(float(v) for v in volume), printer_id, BED_FROM_PRINTER, where)
            return printer_id, "configuration", bed
        set_local_printer_bed(printer_id, volume, kind=BED_FROM_PRINTER, where=where)
        return printer_id, "configuration", None
    except Exception:  # noqa: BLE001 -- no bed read is a bed still unknown
        _logger.debug("print_gate: no bed read off the printer", exc_info=True)
        return None


def _learn_kit_size(adapter: Any, printer_id: str | None) -> None:
    """A printer built in several sizes reads its own limits off its own
    configuration before its part is judged, unless it already said them:
    a size its owner chose is the maker's stock one, and the printer may
    have been set up to reach further."""
    try:
        from kiln.printers import kit_bed
        from kiln.printers.bed_fit import catalog_printer_id, kit_beds
        from kiln.safety_profiles import BED_FROM_PRINTER

        row = catalog_printer_id(printer_id) if printer_id else None
        if not row or not kit_beds(row):
            return
        held = kit_bed.bed_of(kit_bed.config_name_of(adapter) or row, row)
        if held is None or held[1] != BED_FROM_PRINTER:
            kit_bed.learn_from_printer(adapter, row)
    except Exception:  # noqa: BLE001 -- unread, the part is judged against the smallest size
        _logger.debug("print_gate: the printer's size was not read", exc_info=True)


def _unknown_bed_verdict(
    adapter: Any, job_path: str, file_name: str, printer_id: str | None, override: bool,
    plate_number: int | None = None,
) -> dict[str, Any] | None:
    """The verdict for a start whose printer has no bed Kiln knows, or ``None`` to let the start through."""
    stated = _bed_the_printer_states(adapter, printer_id)
    if stated is not None:
        judged_as, how, bed = stated
        blocked, code, msg, detail = _fit_verdict(job_path, judged_as, bed=bed, plate_number=plate_number)
        if (detail or {}).get("error_code") != "VOLUME_UNKNOWN":
            if not blocked:
                return {"ok": True, "blocked": False, "reason": "pre-print gate passed", "fit": detail}
            where = "the model it reports itself as" if how == "reported" else "its own configuration"
            reason = f"{msg} (Kiln judged it against the bed of {where}.)"
            if override:
                _logger.warning("print_gate: OVERRIDE engaged (%s) for %s", code, printer_id)
                return {
                    "ok": True, "blocked": False, "overridden": True, "override_code": code,
                    "reason": f"OVERRIDE (human-confirmed): {reason}", "fit": detail,
                }
            return {
                "ok": False, "blocked": True, "code": code, "fit": detail, "reason": reason,
                "suggestions": _suggestions(code, None, job_path),
            }
    from kiln.print_consent import person_chose_unchecked_bed
    from kiln.printers.bed_fit import BED_UNKNOWN_CODE, bed_unknown_sentence

    name = getattr(adapter, "_kiln_registered_name", None)
    name = name if isinstance(name, str) and name else None
    reason = bed_unknown_sentence(
        printer_id, what=os.path.basename(str(file_name)) or "this file", printer_name=name,
    )
    if person_chose_unchecked_bed(name):
        _logger.warning("print_gate: %s started without the bed check, the person's choice", printer_id)
        return {
            "ok": True, "blocked": False, "bed_unchecked_by_person": True,
            "reason": "Started without the bed-size check, the person's choice on this print's approval.",
        }
    if override:
        _logger.warning("print_gate: OVERRIDE engaged (%s) for %s", BED_UNKNOWN_CODE, printer_id)
        return {
            "ok": True, "blocked": False, "overridden": True, "override_code": BED_UNKNOWN_CODE,
            "reason": f"OVERRIDE (human-confirmed): {reason}",
        }
    return {
        "ok": False,
        "blocked": True,
        "code": BED_UNKNOWN_CODE,
        "reason": reason,
        "suggestions": [
            "Record the bed size the printer's maker publishes, on the person's yes, with set_printer_model.",
        ],
        "override_hint": (
            "If the maker publishes no bed size, a human can let this one print start without the "
            "check with force_print_oversize, the single-use override; an autonomous agent cannot "
            "self-approve it."
        ),
    }


def _printer_model_verdict(
    adapter: Any, job_path: str, file_name: str, override: bool, plate_number: int | None = None,
) -> dict[str, Any] | None:
    """The verdict when the printer reports itself as another model than it was set up as."""
    from kiln.printer_model_check import check_printer_model

    check = check_printer_model(adapter)
    if check.status != "differs":
        return None
    blocked, _code, fit_msg, fit_detail = _fit_verdict(job_path, check.reported_row, plate_number=plate_number)
    if not blocked:
        return None
    name = getattr(adapter, "_kiln_registered_name", None)
    measured = str(fit_msg or "").split(". ", 1)[0].rstrip(".")
    reason = (
        f"{os.path.basename(str(file_name))} was not started.  This printer was set up as "
        f"{check.declared_name}, but it reports itself as {check.reported_name}, and the part does not fit "
        f"{check.reported_name}'s bed: {measured}.  One of the two models is wrong.  If the printer is "
        f"{check.reported_name}, set it with {check.fix(name if isinstance(name, str) else '')}."
    )
    if override:
        _logger.warning("print_gate: OVERRIDE engaged (%s)", PRINTER_MODEL_MISMATCH)
        return {
            "ok": True,
            "blocked": False,
            "overridden": True,
            "override_code": PRINTER_MODEL_MISMATCH,
            "reason": f"OVERRIDE (human-confirmed): {reason}",
            "printer_model": check.to_dict(),
        }
    return {
        "ok": False,
        "blocked": True,
        "code": PRINTER_MODEL_MISMATCH,
        "reason": reason,
        "printer_model": check.to_dict(),
        "fit": fit_detail,
        "suggestions": [
            f"If the printer is {check.reported_name}, set its model to that and re-slice for its bed.",
            f"If it is {check.declared_name}, as set up, start this print once with the human override.",
        ],
        "override_hint": (
            f"If the printer is {check.declared_name}, a human can let this print start once with "
            "force_print_oversize, the single-use override: a human calls it for this printer and "
            "re-issues the print; an autonomous agent cannot self-approve it."
        ),
    }


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

FILAMENT_SLOTS_CODE = "FILAMENTS_EXCEED_SLOTS"

CHUTE_MISMATCH_CODE = "COLOR_CHANGE_CHUTE_MISMATCH"

_COLOR_CHANGE_SCAN_BYTES = 64 * 1024 * 1024
_COLOR_CHANGE_LINE_BYTES = 4096

#: Two chute positions within this are the same chute.
_CHUTE_MATCH_MM = 0.5

_PAIRING_CODES = frozenset({NOZZLE_SIZE_MISMATCH, FILAMENT_SLOTS_CODE, CHUTE_MISMATCH_CODE, PRINTER_MODEL_MISMATCH})


#: The code a start carries when its plate number is not a plate number.
PLATE_NUMBER_REFUSED = "PLATE_NUMBER_REFUSED"

#: The code a start carries when the file holds no plate the printer would
#: print under the number asked for, or two members that could be it.
PLATE_NOT_IN_FILE = "PLATE_NOT_IN_FILE"


class PlateNumberError(ValueError):
    """A plate number that is not one; its message is written to be shown."""


def printed_plate_number(kwargs: dict[str, Any]) -> int:
    """The plate a start prints, the one value every gate, reader and printer
    command uses: ``plate_number`` as given, 1 when none is.

    :raises PlateNumberError: in plain words, for anything but a whole number from 1 up.
    """
    value = kwargs.get("plate_number")
    if value is None:
        return 1
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise PlateNumberError(
            f"The plate to print has to be a whole number from 1 up, the plate's number as the slicer "
            f"shows it; {value!r} is not one, so nothing was started."
        )
    return value


def _plate_number(kwargs: dict[str, Any]) -> int:
    return printed_plate_number(kwargs)


def _printed_plate_verdict(job_path: str, file_name: str, plate_number: int) -> dict[str, Any] | None:
    """A refusal when the sliced 3MF at *job_path* holds G-code but not the
    member the printer asks for plate *plate_number*, or holds two members
    that could answer to it, or cannot be opened or that plate read;
    ``None`` for anything else.  The printer would fail on a missing plate,
    or print a plate no check has read."""
    if not str(job_path).lower().endswith(".3mf"):
        return None
    from kiln.gcode import _MAX_SCAN_BYTES
    from kiln.gcode_metadata import plate_gcode_member, plate_gcode_members, plate_member_ambiguous, read_member_text
    from kiln.untrusted_zip import UntrustedZipFile

    name = os.path.basename(str(file_name))
    try:
        with UntrustedZipFile(job_path) as zf:
            if not any(n.lower().endswith(".gcode") for n in zf.namelist()):
                return None
            ambiguous = plate_member_ambiguous(zf, plate_number)
            plates = [number for number, _ in plate_gcode_members(zf)]
            member = plate_gcode_member(zf, plate_number)
            if member is not None:
                # Every check after this one reads this plate: it has to be readable.
                read_member_text(zf, member, _MAX_SCAN_BYTES)
    except Exception as exc:  # noqa: BLE001 -- an archive Kiln cannot read is never passed unchecked
        _logger.debug("print_gate: %s could not be read as a print file", name, exc_info=True)
        return {
            "ok": False, "blocked": True, "code": PLATE_NOT_IN_FILE,
            "reason": (
                f"Kiln could not read {name}, so none of its checks could run and it was not started: "
                "the printer cannot be trusted with a file Kiln cannot read. Slice or export it again."
            ),
            "detail": _plain_words.detail_of(exc),
        }
    if plate_number in plates:
        return None
    if ambiguous:
        reason = (
            f"{name} holds more than one file that could be plate {plate_number}, so Kiln cannot tell which "
            "one the printer would print; it was not started. Save the project again from its slicer."
        )
    else:
        listed = ", ".join(str(n) for n in plates) or "none Kiln can read"
        reason = (
            f"{name} has no plate {plate_number} (its plates: {listed}), so the printer would have nothing "
            "to print, or another plate than the one checked; it was not started. Name one of its plates."
        )
    return {"ok": False, "blocked": True, "code": PLATE_NOT_IN_FILE, "reason": reason}


def _plate_colors(job_path: str, plate_number: int) -> list[str]:
    """The colors a sliced plate declares for the filaments it uses, read from its own."""
    from kiln.printers.bambu_3mf import _declared_filament_colors

    try:
        with UntrustedZipFile(job_path) as zf:
            text = zf.read(f"Metadata/plate_{plate_number}.json").decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 -- no plate record: nothing to judge
        return []
    return _declared_filament_colors(text) or []


def _kiln_color_change_chute(
    job_path: str, plate_number: int | None = None,
) -> tuple[float | None, float | None] | None:
    """Where the first color change Kiln wrote into plate *plate_number* (or the only plate) sends the head to purge, as ``(x, y)``."""
    from kiln.gcode import axis_value
    from kiln.gcode_metadata import plate_gcode_member, unpacks_in_chunks
    from kiln.printers.bambu_3mf import KILN_COLOR_CHANGE_NOTE

    note = KILN_COLOR_CHANGE_NOTE.encode("ascii")
    try:
        with UntrustedZipFile(job_path) as zf:
            member = plate_gcode_member(zf, plate_number)
            if member is None:
                return None
            info = zf.getinfo(member)
            if not unpacks_in_chunks(info):
                return None
            with zf.open(info) as fh:
                in_block = False
                read = 0
                while read < _COLOR_CHANGE_SCAN_BYTES:
                    line = fh.readline(_COLOR_CHANGE_LINE_BYTES)
                    if not line:
                        return None
                    read += len(line)
                    code = line.split(b";", 1)[0].strip()
                    if not in_block:
                        in_block = code.startswith(b"M620 S") and note in line
                        continue
                    if code.startswith(b"M621"):
                        return None
                    if code.startswith((b"G0 ", b"G1 ")):
                        text = code.decode("ascii", errors="replace")
                        x, y = axis_value(text, "X"), axis_value(text, "Y")
                        if x is not None or y is not None:
                            return (x, y)
    except Exception:  # noqa: BLE001 -- an archive Kiln cannot read is not judged here
        _logger.debug("print_gate: color-change scan skipped for %s", job_path, exc_info=True)
    return None


def _same_chute(a: tuple[float | None, float | None], b: tuple[float | None, float | None]) -> bool:
    return all(
        (p is None and q is None) or (p is not None and q is not None and abs(p - q) <= _CHUTE_MATCH_MM)
        for p, q in zip(a, b, strict=True)
    )


def _chute_words(point: tuple[float | None, float | None]) -> str:
    return " ".join(f"{axis}{value:g}" for axis, value in zip("XY", point, strict=True) if value is not None)


def _chute_verdict(
    adapter: Any, job_path: str, name: str, plate_number: int | None = None,
) -> dict[str, Any] | None:
    """Refuse a plate whose Kiln color change purges at a chute this printer does not have there.

    Plate *plate_number* is judged; with none named, every plate, the first
    that purges elsewhere answering."""
    declared = _declared_model(adapter)
    if not declared:
        return None
    from kiln.printers.bambu_3mf import flush_station_for
    from kiln.printers.bed_fit import _plates_to_judge

    station = flush_station_for(declared)
    found = None
    for plate in _plates_to_judge(job_path, plate_number):
        here = _kiln_color_change_chute(job_path, plate)
        if here is not None and not (station is not None and _same_chute(here, station)):
            found = here
            break
    if found is None:
        return None
    from kiln.printers.bed_fit import get_printer_display_name

    printer = get_printer_display_name(declared) or declared
    where = (
        f"its own chute is at {_chute_words(station)}"
        if station is not None
        else "Kiln has no waste-chute position on record for it"
    )
    return {
        "ok": False,
        "blocked": True,
        "code": CHUTE_MISMATCH_CODE,
        "reason": (
            f"{name} changes color with a block Kiln wrote for another printer: before each "
            f"purge it sends the head to {_chute_words(found)}, where that printer's waste "
            f"chute is. This printer is set up as a {printer}, and {where}, so Kiln did not "
            f"start it here. Print it on the printer it was sliced for, or slice it again for "
            f"the {printer} in a single color."
        ),
        "chute_in_file": list(found),
        "suggestions": [
            "Print it on the printer it was sliced for.",
            f"Or slice it again for the {printer} in a single color.",
        ],
    }


def _slots_verdict(adapter: Any, name: str, colors: list[str]) -> dict[str, Any] | None:
    """Refuse a plate that uses more filaments than the filament unit Kiln drives on this printer has slots."""
    needed = len(colors)
    if needed < 2:
        return None
    try:
        from kiln.multi_material import multi_material_status

        unit = multi_material_status(adapter)
    except Exception:  # noqa: BLE001 -- a unit Kiln cannot read is not counted
        return None
    slots = unit.num_slots or 0
    if not unit.driven_by_kiln or slots < 1 or needed <= slots:
        return None
    return {
        "ok": False,
        "blocked": True,
        "code": FILAMENT_SLOTS_CODE,
        "reason": (
            f"{name} uses {needed} filaments, and this printer's {unit.label} has {slots} slots, "
            "so it cannot load them all at once. Kiln did not start it. Slice it again with "
            f"{slots} filaments or fewer (parts in the same color can share one filament), or "
            "split the parts across plates by color and print each plate with its filaments loaded."
        ),
        "filaments": needed,
        "slots": slots,
        "multi_material": unit.to_dict(),
        "suggestions": [
            f"Slice it again with {slots} filaments or fewer; parts in the same color can share one.",
            "Or split the parts across plates by color, and print each plate with its filaments loaded.",
        ],
    }


def _filament_path_verdict(
    adapter: Any, job_path: str, file_name: str, kwargs: dict[str, Any],
) -> dict[str, Any] | None:
    """The plate against this printer's filament path, or ``None``."""
    if not str(job_path).lower().endswith(".3mf"):
        return None
    colors = _plate_colors(job_path, _plate_number(kwargs))
    if len(colors) < 2:
        return None
    name = os.path.basename(str(file_name)) or os.path.basename(str(job_path))
    return _chute_verdict(adapter, job_path, name, _plate_number(kwargs)) or _slots_verdict(adapter, name, colors)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------

SAME_BED_HEADER_START = "; --- Kiln same-bed retry safe startup ---"
SAME_BED_HEADER_END = "; --- End Kiln same-bed retry safe startup ---"
SAME_BED_MOTION_CONTRACT = "no_xyz_motion"
SAME_BED_MACHINE_KEY = "baked_for_machine"
SAME_BED_REQUIRED_KEYS = (
    "safe_startup_policy_id",
    "safe_startup_policy_version",
    "safe_startup_motion_contract",
    SAME_BED_MACHINE_KEY,
)
_SAME_BED_HEADER_SCAN_LINES = 64
_SAME_BED_HEADER_MAX_LINES = 256

HOMED_UNKNOWN_SENTENCE = (
    "this printer cannot report whether it is homed; same-bed retry is not "
    "supported here — run the homed-state measurement for this backend, or "
    "reslice and print normally"
)

# ---------------------------------------------------------------------------
# The quiet start: a print started beside a part still on the plate
# ---------------------------------------------------------------------------
QUIET_START_HEADER_START = "; --- Kiln quiet start ---"
QUIET_START_HEADER_END = "; --- End Kiln quiet start ---"
QUIET_START_MOTION_CONTRACT = "absolute_z_first"
QUIET_START_POLICY_VERSION = "1"
QUIET_START_REQUIRED_KEYS = (
    "quiet_start_policy_version",
    "motion_contract",
    "planned_for_machine",
    "planned_for_plate",
    "clear_z_mm",
    "lift_floor_mm",
    "switched_off",
)


def same_bed_machine_id(adapter: Any) -> str:
    """The identity a same-bed retry is bound to, or ``""`` when there is none."""
    try:
        from kiln.printers.engagement import machine_id

        fingerprint = machine_id(adapter)
    except Exception:  # noqa: BLE001
        fingerprint = ""
    if fingerprint:
        return fingerprint
    registered = getattr(adapter, "_kiln_registered_name", None)
    return registered if isinstance(registered, str) and registered else ""


def _gcode_head(path: str, max_lines: int, plate_number: int | None = None) -> list[str] | None:
    """The first *max_lines* of the job's gcode text, or ``None`` if unreadable.

    A sliced 3MF is read as plate *plate_number*; with none named, as its
    only plate, and not at all when it holds several: a header found on one
    plate is never taken as another's."""
    low = path.lower()
    try:
        if low.endswith(".3mf"):

            from kiln.gcode import _MAX_SCAN_BYTES
            from kiln.gcode_metadata import plate_gcode_member, read_member_text

            with UntrustedZipFile(path) as zf:
                member = plate_gcode_member(zf, plate_number)
                if member is None:
                    return None
                text = read_member_text(zf, member, _MAX_SCAN_BYTES)
            return text.splitlines()[:max_lines]
        out: list[str] = []
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                out.append(line.rstrip("\n"))
                if len(out) >= max_lines:
                    break
        return out
    except Exception:  # noqa: BLE001
        return None


def read_same_bed_contract(path: str, plate_number: int | None = None) -> dict[str, str] | None:
    """The ``; key: value`` lines of the same-bed safe-startup header (of plate *plate_number* of a sliced 3MF), or ``None`` when the file carries no such header at all."""
    head = _gcode_head(path, _SAME_BED_HEADER_MAX_LINES, plate_number)
    if not head:
        return None
    start = next(
        (i for i, line in enumerate(head[:_SAME_BED_HEADER_SCAN_LINES])
         if line.strip() == SAME_BED_HEADER_START),
        None,
    )
    if start is None:
        return None
    fields: dict[str, str] = {}
    for line in head[start + 1:]:
        stripped = line.strip()
        if stripped == SAME_BED_HEADER_END:
            break
        if not stripped.startswith(";"):
            continue
        body = stripped[1:].strip()
        key, sep, value = body.partition(":")
        if sep and key.strip() and " " not in key.strip():
            fields.setdefault(key.strip(), value.strip())
    return fields


def read_quiet_start_contract(path: str, plate_number: int | None = None) -> dict[str, str] | None:
    """The ``; key: value`` lines of Kiln's quiet-start header (of plate *plate_number* of a sliced 3MF), or ``None`` when the file carries no such header."""
    return _read_contract(path, QUIET_START_HEADER_START, QUIET_START_HEADER_END, plate_number)


def _read_contract(
    path: str, start_marker: str, end_marker: str, plate_number: int | None = None,
) -> dict[str, str] | None:
    head = _gcode_head(path, _SAME_BED_HEADER_MAX_LINES, plate_number)
    if not head:
        return None
    start = next(
        (i for i, line in enumerate(head[:_SAME_BED_HEADER_SCAN_LINES]) if line.strip() == start_marker),
        None,
    )
    if start is None:
        return None
    fields: dict[str, str] = {}
    for line in head[start + 1:]:
        stripped = line.strip()
        if stripped == end_marker:
            break
        if not stripped.startswith(";"):
            continue
        body = stripped[1:].strip()
        key, sep, value = body.partition(":")
        if sep and key.strip() and " " not in key.strip():
            fields.setdefault(key.strip(), value.strip())
    return fields


def evaluate_quiet_start(adapter: Any, job_path: str, kwargs: dict[str, Any] | None = None) -> dict[str, Any]:
    """Judge a quiet-start file against the machine and the plate, live."""
    name = os.path.basename(str(job_path))
    contract = read_quiet_start_contract(job_path, _plate_number(kwargs or {}))
    machine = same_bed_machine_id(adapter)
    verdict: dict[str, Any] = {
        "ok": False, "blocked": True, "accepted": False, "code": None, "condition": None, "reason": "",
        "contract": contract, "machine": machine, "homed_evidence": None, "kind": "quiet_start",
    }

    def refuse(code: str, condition: str, reason: str) -> dict[str, Any]:
        verdict.update(code=code, condition=condition, reason=reason)
        _audit_quiet_start(verdict, name)
        return verdict

    remedy = " Slice it again beside what is on the plate, or clear the plate and say so, then print it the ordinary way."
    if contract is None:
        return refuse("QUIET_START_NO_CONTRACT", "contract", f"{name} carries no Kiln quiet-start header." + remedy)
    missing = [k for k in QUIET_START_REQUIRED_KEYS if not contract.get(k)]
    if missing:
        return refuse(
            "QUIET_START_NO_CONTRACT", "contract",
            f"{name} carries an incomplete Kiln quiet-start header: missing {', '.join(missing)}." + remedy,
        )
    if contract["motion_contract"] != QUIET_START_MOTION_CONTRACT:
        return refuse(
            "QUIET_START_NO_CONTRACT", "contract",
            f"{name}'s motion_contract is '{contract['motion_contract']}', not '{QUIET_START_MOTION_CONTRACT}'; only a "
            "prologue that lifts clear of the plate before it moves sideways may start beside a part." + remedy,
        )
    if contract["quiet_start_policy_version"] != QUIET_START_POLICY_VERSION:
        return refuse(
            "QUIET_START_NO_CONTRACT", "contract",
            f"{name} was planned under quiet-start policy {contract['quiet_start_policy_version']}; this Kiln "
            f"reads version {QUIET_START_POLICY_VERSION}." + remedy,
        )
    planned_for = contract["planned_for_machine"]
    if not machine:
        return refuse(
            "QUIET_START_WRONG_MACHINE", "machine",
            f"Kiln cannot identify this printer (it reports no serial, no address and no registered name), so it "
            f"cannot confirm {name} was planned for it (planned for {planned_for})." + remedy,
        )
    if planned_for != machine:
        return refuse(
            "QUIET_START_WRONG_MACHINE", "machine",
            f"{name} was planned for {planned_for} and is being started on {machine}; the plate it was planned "
            "around is not this one." + remedy,
        )
    from kiln.plate_state import fingerprint, read

    state = read(adapter)
    now = fingerprint(state) if state.occupied else ""
    if not state.occupied:
        return refuse(
            "QUIET_START_PLATE_NOT_OCCUPIED", "plate",
            f"{name} was planned beside a part on the plate, and the record now says the plate is "
            f"{state.status}; a quiet start skips the printer's own homing and levelling, which an empty plate "
            "should have. Slice it again and print it the ordinary way.",
        )
    if contract["planned_for_plate"] != now:
        return refuse(
            "QUIET_START_PLATE_CHANGED", "plate",
            f"{name} was planned for a plate holding "
            f"{', '.join(os.path.basename(j.file) for j in state.jobs) or 'another part'} as it stood then; the "
            "record has changed since." + remedy,
        )
    printer_name = _registered_name(adapter)
    status = _latch_status(printer_name)
    if status and bool(status.get("latched")):
        blockers = status.get("critical_interlocks_pending") or []
        pending = " Critical interlocks pending: " + ", ".join(str(x) for x in blockers) + "." if blockers else ""
        return refuse(
            "QUIET_START_EMERGENCY_LATCHED", "emergency_latch",
            f"Emergency latch is active for printer '{printer_name}'.{pending} Resolve hazards, acknowledge, then "
            "clear via clear_emergency_stop(), and start again.",
        )
    try:
        state_now = adapter.get_state()
    except Exception as exc:  # noqa: BLE001
        return refuse(
            "QUIET_START_STATE_READ_FAILED", "printer_state",
            f"could not read the printer's state before the quiet start ({_plain_words.said(exc)}); try again in a moment.",
        )
    from kiln.printers.base import PrinterStatus, effective_state_of

    run_state = effective_state_of(state_now)
    if run_state in (PrinterStatus.PRINTING, PrinterStatus.PAUSED):
        return refuse(
            "QUIET_START_PRINTER_BUSY", "printer_state",
            f"the printer reports it is {run_state.value}; a quiet start begins only on an idle machine. Wait for "
            "that job to end, then start again.",
        )
    from datetime import datetime, timezone

    try:
        axes = adapter.homed_axes_now()
    except Exception as exc:  # noqa: BLE001
        return refuse(
            "QUIET_START_HOMED_READ_FAILED", "homed_axes",
            f"could not read which axes are homed from the printer ({_plain_words.said(exc)}); try again in a moment.",
        )
    try:
        field = adapter.homed_axes_field()
    except Exception:  # noqa: BLE001
        field = None
    verdict["homed_evidence"] = {
        "axes": None if axes is None else sorted(str(a).lower() for a in axes),
        "field": field,
        "read_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "backend": getattr(adapter, "name", None) or type(adapter).__name__,
    }
    if axes is None:
        return refuse(
            "QUIET_START_HOMED_UNKNOWN", "homed_axes",
            f"{name} was not started: this printer cannot report whether it is homed, and a quiet start lifts to "
            "an absolute height before it moves; clear the plate and print it the ordinary way.",
        )
    reported = set(verdict["homed_evidence"]["axes"])
    not_homed = sorted({"x", "y", "z"} - reported)
    if not_homed:
        return refuse(
            "QUIET_START_NOT_HOMED", "homed_axes",
            f"the printer reports homed axes: {','.join(sorted(reported)) or 'none'} — {','.join(not_homed)} not "
            "homed (it has been switched off since the last print), and a quiet start never homes Z with a part "
            "on the plate. Clear the plate, home the printer (home_axes), then print it the ordinary way.",
        )
    wanted = [n.strip() for n in contract["switched_off"].split(",") if n.strip()]
    given = kwargs or {}
    still_on = [n for n in wanted if bool(given.get(n, _START_FLAG_DEFAULTS.get(n, True)))]
    if still_on:
        return refuse(
            "QUIET_START_SWITCH_ON", "switches",
            f"{name} must start with {', '.join(still_on)} switched off -- each one drives the head across the "
            "plate -- and the start command left them on.",
        )
    verdict.update(
        ok=True, blocked=False, accepted=True, code="QUIET_START_ACCEPTED", condition=None,
        reason=(
            f"quiet start accepted on {machine}: the file carries Kiln's absolute-lift-first contract for the plate "
            "as it stands, and the printer reports x,y,z homed and idle."
        ),
    )
    _audit_quiet_start(verdict, name)
    return verdict


_START_FLAG_DEFAULTS: dict[str, bool] = {
    "bed_leveling": True,
    "flow_cali": False,
    "vibration_cali": False,
    "timelapse": False,
    "layer_inspect": False,
    "nozzle_clog_detect": True,
}


def _audit_quiet_start(verdict: dict[str, Any], name: str) -> None:
    """One line per decision, with the evidence the decision rested on."""
    evidence = verdict.get("homed_evidence") or {}
    axes = evidence.get("axes")
    _logger.info(
        "print_gate: quiet start %s on %s (%s): plate=%s axes=%s field=%s read_at=%s code=%s",
        "accepted" if verdict.get("accepted") else "refused",
        verdict.get("machine") or "-",
        name,
        (verdict.get("contract") or {}).get("planned_for_plate") or "-",
        ",".join(axes) if axes else ("none" if axes is not None else "-"),
        evidence.get("field") or "-",
        evidence.get("read_at") or "-",
        verdict.get("code"),
    )


def _latch_status(printer_name: str) -> dict[str, Any] | None:
    """The emergency coordinator's latch status for *printer_name* -- the same read ``kiln.server`` makes before any control tool runs."""
    try:
        from kiln.emergency import get_emergency_coordinator

        return get_emergency_coordinator().get_latch_status(printer_name)
    except Exception as exc:  # noqa: BLE001
        _logger.debug("emergency latch lookup failed for %s: %s", printer_name, exc)
        return None


def evaluate_same_bed_retry(adapter: Any, job_path: str, plate_number: int | None = None) -> dict[str, Any]:
    """Judge a no-homing file (plate *plate_number* of a sliced 3MF) as a same-bed retry, against the machine, live."""
    name = os.path.basename(str(job_path))
    contract = read_same_bed_contract(job_path, plate_number)
    machine = same_bed_machine_id(adapter)
    verdict: dict[str, Any] = {
        "ok": False,
        "blocked": True,
        "accepted": False,
        "code": None,
        "condition": None,
        "reason": "",
        "contract": contract,
        "machine": machine,
        "homed_evidence": None,
    }

    def refuse(code: str, condition: str, reason: str) -> dict[str, Any]:
        verdict.update(code=code, condition=condition, reason=reason)
        _audit_same_bed(verdict, name)
        return verdict

    # (a) the contract, whole.
    remedy_a = (
        " Re-bake the retry through auto_recover on this printer, or reslice "
        "the part and print it normally (a normal print homes first)."
    )
    if contract is None:
        return refuse(
            "SAME_BED_RETRY_NO_CONTRACT", "contract",
            f"{name} has no homing before its first move and carries no Kiln "
            f"same-bed retry safe-startup header, so it is not a same-bed retry."
            + remedy_a,
        )
    missing = [k for k in SAME_BED_REQUIRED_KEYS if not contract.get(k)]
    if missing:
        return refuse(
            "SAME_BED_RETRY_NO_CONTRACT", "contract",
            f"{name} carries an incomplete Kiln same-bed retry safe-startup "
            f"header: missing {', '.join(missing)}." + remedy_a,
        )
    if contract["safe_startup_motion_contract"] != SAME_BED_MOTION_CONTRACT:
        return refuse(
            "SAME_BED_RETRY_NO_CONTRACT", "contract",
            f"{name}'s safe_startup_motion_contract is "
            f"'{contract['safe_startup_motion_contract']}', not "
            f"'{SAME_BED_MOTION_CONTRACT}'; only a prologue that moves nothing "
            f"may skip homing." + remedy_a,
        )

    # (b) this machine is the one it was baked for.
    baked_for = contract[SAME_BED_MACHINE_KEY]
    if not machine:
        return refuse(
            "SAME_BED_RETRY_WRONG_MACHINE", "machine",
            f"Kiln cannot identify this printer (it reports no serial, no "
            f"address and no registered name), so it cannot confirm {name} "
            f"was baked for it (baked for {baked_for})." + remedy_a,
        )
    if baked_for != machine:
        return refuse(
            "SAME_BED_RETRY_WRONG_MACHINE", "machine",
            f"{name} was baked for {baked_for} and is being started on "
            f"{machine}; the bed it was planned around is not this one."
            + remedy_a,
        )

    # (c) no emergency latch.
    printer_name = _registered_name(adapter)
    status = _latch_status(printer_name)
    if status and bool(status.get("latched")):
        blockers = status.get("critical_interlocks_pending") or []
        pending = (
            " Critical interlocks pending: " + ", ".join(str(x) for x in blockers) + "."
            if blockers else ""
        )
        return refuse(
            "SAME_BED_RETRY_EMERGENCY_LATCHED", "emergency_latch",
            f"Emergency latch is active for printer '{printer_name}'.{pending} "
            f"Resolve hazards, acknowledge, then clear via "
            f"clear_emergency_stop(), and start the retry again.",
        )

    # (d) not printing or paused.
    try:
        state = adapter.get_state()
    except Exception as exc:  # noqa: BLE001
        return refuse(
            "SAME_BED_RETRY_STATE_READ_FAILED", "printer_state",
            f"could not read the printer's state before the retry ({_plain_words.said(exc)}); "
            f"retry in a moment, or reslice and print normally.",
        )
    from kiln.printers.base import PrinterStatus, effective_state_of

    run_state = effective_state_of(state)
    if run_state in (PrinterStatus.PRINTING, PrinterStatus.PAUSED):
        return refuse(
            "SAME_BED_RETRY_PRINTER_BUSY", "printer_state",
            f"the printer reports it is {run_state.value}; a same-bed retry "
            f"starts only on an idle machine. Wait for that job to end, or "
            f"cancel it, then start the retry again.",
        )

    from datetime import datetime, timezone

    try:
        axes = adapter.homed_axes_now()
    except Exception as exc:  # noqa: BLE001
        return refuse(
            "SAME_BED_RETRY_HOMED_READ_FAILED", "homed_axes",
            f"could not read which axes are homed from the printer ({_plain_words.said(exc)}); "
            f"retry in a moment, or reslice and print normally.",
        )
    try:
        field = adapter.homed_axes_field()
    except Exception:  # noqa: BLE001
        field = None
    verdict["homed_evidence"] = {
        "axes": None if axes is None else sorted(str(a).lower() for a in axes),
        "field": field,
        "read_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "backend": getattr(adapter, "name", None) or type(adapter).__name__,
    }
    if axes is None:
        return refuse(
            "SAME_BED_RETRY_HOMED_UNKNOWN", "homed_axes",
            f"{name} was not started: {HOMED_UNKNOWN_SENTENCE}.",
        )
    reported = set(verdict["homed_evidence"]["axes"])
    not_homed = sorted({"x", "y", "z"} - reported)
    if not_homed:
        return refuse(
            "SAME_BED_RETRY_NOT_HOMED", "homed_axes",
            f"the printer reports homed axes: {','.join(sorted(reported)) or 'none'} "
            f"— {','.join(not_homed)} not homed, and a same-bed retry cannot home "
            f"with the failed part on the bed. Clear the bed, home the printer "
            f"(home_axes), then reslice and print normally.",
        )

    verdict.update(
        ok=True, blocked=False, accepted=True, code="SAME_BED_RETRY_ACCEPTED",
        condition=None,
        reason=(
            f"same-bed retry accepted on {machine}: the file carries Kiln's "
            f"no-motion startup contract and the printer reports x,y,z homed."
        ),
    )
    _audit_same_bed(verdict, name)
    return verdict


def _registered_name(adapter: Any) -> str:
    registered = getattr(adapter, "_kiln_registered_name", None)
    if isinstance(registered, str) and registered:
        return registered
    return getattr(adapter, "name", "") or "printer"


def _audit_same_bed(verdict: dict[str, Any], name: str) -> None:
    """One line per decision, with the evidence the decision rested on."""
    evidence = verdict.get("homed_evidence") or {}
    axes = evidence.get("axes")
    _logger.info(
        "print_gate: same-bed retry %s on %s (%s): axes=%s field=%s read_at=%s code=%s",
        "accepted" if verdict.get("accepted") else "refused",
        verdict.get("machine") or "-",
        name,
        ",".join(axes) if axes else ("none" if axes is not None else "-"),
        evidence.get("field") or "-",
        evidence.get("read_at") or "-",
        verdict.get("code"),
    )


def _same_bed_or_original(
    adapter: Any,
    job_path: str,
    original: dict[str, Any],
    printer_id: str | None,
    material_id: str | None,
    plate_number: int | None = None,
) -> dict[str, Any]:
    """A no-homing block, re-judged as a same-bed retry when the file (plate *plate_number*) claims to be one; every other file gets *original* back untouched."""
    if read_same_bed_contract(job_path, plate_number) is None:
        return original
    temp_blocked, temp_code, temp_msg = _temp_verdict(printer_id, material_id)
    if temp_blocked:
        block = dict(original)
        block.update(code=temp_code, reason=temp_msg, suggestions=_suggestions(None, temp_code))
        return block
    verdict = evaluate_same_bed_retry(adapter, job_path, plate_number)
    if verdict.get("accepted"):
        return {
            "ok": True,
            "blocked": False,
            "reason": verdict["reason"],
            "same_bed_retry": verdict,
            "homed_evidence": verdict["homed_evidence"],
            "fit": original.get("fit"),
        }
    return {
        "ok": False,
        "blocked": True,
        "code": verdict["code"],
        "reason": verdict["reason"],
        "condition": verdict["condition"],
        "homed_evidence": verdict["homed_evidence"],
        "same_bed_retry": verdict,
        "fit": original.get("fit"),
    }


#: What a start of a printer's own file lacked for the printer's screen, said
#: on the start's result (:func:`unfinished_note`).  Lives as long as the call.
_UNFINISHED: ContextVar[str] = ContextVar("kiln_print_gate_unfinished", default="")
#: Set for a start whose file's size could not be read, in the size check's words.
_SIZE_UNCHECKED: ContextVar[str] = ContextVar("kiln_print_gate_size_unchecked", default="")
#: Set for a start whose material's melt check could not be made.
_TEMP_UNCHECKED: ContextVar[str] = ContextVar("kiln_print_gate_temp_unchecked", default="")
#: Set for a call whose person chose to print the file as it is.
_AS_IT_IS: ContextVar[bool] = ContextVar("kiln_print_gate_as_it_is", default=False)

#: The one gcode_problems finding the printer itself acts on: a screen that
#: refuses a file without its preview.  The rest only fill the screen.
_PRINTER_REFUSES = "no screen preview"


def unfinished_note() -> str:
    """The sentences a start carries about its file, or ``""``: that its size
    was not checked against the printer, when it could not be read; that its
    material's melt check could not be made; what it lacked for the printer's
    screen (a preview picture, the filament it uses); that it waited for the
    printer to finish moving filament."""
    from kiln.filament_hold import waited_note

    return " ".join(
        note for note in (waited_note(), _SIZE_UNCHECKED.get(), _TEMP_UNCHECKED.get(), _UNFINISHED.get()) if note
    )


#: Set for a call whose person chose to print a file of several colors in
#: the one color it was sliced for (:func:`answer_one_color`).
_ONE_COLOR: ContextVar[bool] = ContextVar("kiln_print_gate_one_color", default=False)

#: A file of several colors sliced into fewer, started with nobody saying
#: to print it that way.
COLORS_FLATTENED_CODE = "COLORS_FLATTENED"


def answer_one_color(use_ams: Any) -> None:
    """The feed a door was given, read as the person's answer: an explicit
    false (``use_ams`` false, ``--no-ams``) is their word to print in one
    color (:func:`_colors_flattened_verdict`), an explicit true their word
    that the printer changes filament itself (:func:`_no_changer_verdict`);
    "auto" answers neither.  Every door that takes a feed calls this before
    the start, so a later call's feed replaces an earlier one's answer."""
    _ONE_COLOR.set(use_ams is False or str(use_ams).lower().strip() in ("false", "no", "off", "0"))
    _HAS_CHANGER.set(use_ams is True or str(use_ams).lower().strip() in ("true", "yes", "on", "1"))


#: Set for a call whose person said the printer changes filament itself
#: (an explicit true for the feed), read by :func:`_no_changer_verdict` and
#: :func:`_slot_order_verdict`.
_HAS_CHANGER: ContextVar[bool] = ContextVar("kiln_print_gate_has_changer", default=False)

#: A file that prints with several filaments, started on a printer Kiln has
#: not seen a filament changer on.
FILAMENT_CHANGER_CODE = "FILAMENT_CHANGER_NOT_SEEN"

#: What :func:`_filaments_printed_with` read, by the file as it stood and its plate.
_printed_with: dict[Any, frozenset[int]] = {}


def _filaments_printed_with(job_path: str, plate_number: int | None) -> set[int]:
    """The filaments *job_path* lays plastic with: a tool the file selects
    and never prints with is not counted.  A binary G-code file is read
    unpacked.  Empty when it cannot be read.  A file is read whole once,
    until it changes."""
    from kiln.gcode import extruded_mm_per_tool
    from kiln.print_plate import _key, _remember

    file = _key(str(job_path))
    if file is not None and (kept := _printed_with.get((file, plate_number or 1))) is not None:
        return set(kept)

    def lines(body: Any) -> Any:
        for raw in body:
            yield raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw

    try:
        if str(job_path).lower().endswith(".3mf"):
            with UntrustedZipFile(job_path) as zf, zf.open(f"Metadata/plate_{plate_number or 1}.gcode") as body:
                laid = extruded_mm_per_tool(lines(body))
        else:
            from kiln.binary_gcode import text_file

            with text_file(job_path) as text:
                if text is None:
                    return set()
                with open(text, encoding="utf-8", errors="replace") as body:
                    laid = extruded_mm_per_tool(body)
    except Exception:  # noqa: BLE001 -- a file that cannot be read holds nothing
        _logger.debug("filaments a file prints with not read", exc_info=True)
        return set()
    printed = frozenset(tool for tool, mm in enumerate(laid) if mm > 0)
    if file is not None:
        _remember(_printed_with, (file, plate_number or 1), printed)
    return set(printed)


def _filaments_said(count: int) -> str:
    return "one filament" if count == 1 else f"up to {count} filaments"


def _held_for_filaments(
    name: str, needed: int, feeds: Any, status: Any, flags_taken: bool = False,
) -> tuple[str, list[str]]:
    """Why a start was held, in plain words, and what the person can do:
    what the file uses, what this printer prints by itself and who said so,
    and what Kiln could and could not see of a filament changer.  Each way on
    is one the person can take from where they are: *flags_taken* says the
    command line takes ``--use-ams`` for this printer."""
    from kiln.printer_feeds import FITTED, OWNER

    count = feeds.count
    if count is None:
        printer = "Kiln cannot tell how many filaments this printer prints in one job by itself"
    elif feeds.said_by == OWNER:
        printer = f"you told Kiln this printer prints {_filaments_said(count)} in one job"
    elif feeds.said_by == FITTED:
        printer = f"you told Kiln {count} of its heads are fitted, so it prints up to {count} filaments in one job"
    else:
        printer = f"this printer prints {_filaments_said(count)} in one job by itself"
        if feeds.most is not None and feeds.most > count:
            printer += f" as it ships, and it can be fitted with up to {feeds.most} heads"
    source = str(getattr(status, "source", "") or "")
    if source.endswith("no_multi_material_path"):
        changer = "Kiln does not read a filament changer on this kind of printer connection"
    elif getattr(status, "kind", None) == "unknown":
        changer = "Kiln could not read whether it has a filament changer"
    else:
        changer = "Kiln sees no filament changer on it"
    fewer = (
        "Slice it again for this printer, and Kiln slices it in one color."
        if (count or 1) == 1
        else f"Slice it again with no more than {count} filaments."
    )
    if feeds.said_by == OWNER:
        more = "If that has changed, tell Kiln the new number"
    elif count is None:
        more = (
            "If it prints more than one filament by itself (more heads, or a filament changer Kiln cannot "
            "see), tell Kiln how many"
        )
    else:
        more = "If it prints more than that (more heads, or a filament changer Kiln cannot see), tell Kiln how many"
    tell = (
        f"{more} once, through your AI assistant (`set_nozzle_state` with `feeds`); every start on it, the "
        "queue's and the command line's too, then goes by it."
    )
    if flags_taken:
        once = "To start it this once anyway, start it again with `use_ams` set to true (`--use-ams` at the command line)."
    else:
        once = (
            "To start it this once anyway, have your AI assistant start it again with `use_ams` set to true "
            "(the command line cannot do this on this printer)."
        )
    said = f"{name} uses {needed} filaments, {printer}, and {changer}. Kiln did not start it."
    return f"{said} {fewer} {tell} {once}", [fewer, tell, once]


def _takes_feed_flags(adapter: Any) -> bool:
    """Whether the command line takes ``--use-ams`` for *adapter*: it does
    for a Bambu printer and refuses the flag at any other.  Never raises."""
    try:
        from kiln.printers.bambu import BambuAdapter

        return isinstance(adapter, BambuAdapter)
    except Exception:  # noqa: BLE001 -- not known reads as not taken
        return False


def _no_changer_verdict(
    adapter: Any, job_path: str, file_name: str, plate_number: int | None = None,
) -> dict[str, Any] | None:
    """Hold a file that prints with more filaments than this printer prints
    in one job by itself (:func:`kiln.printer_feeds.printer_feeds`), on a
    printer Kiln has not seen a filament changer on, unless the person said
    it has one; ``None`` otherwise.  On one it has seen, the file's colors
    are held to the slots they come from (:func:`_slot_order_verdict`).
    Never raises."""
    try:
        needed = len(_filaments_printed_with(job_path, plate_number))
        # A print in one filament is held only to the slot a filament box draws it from.
        if needed < 2 and not callable(getattr(adapter, "get_cfs_status", None)):
            return None
        from kiln.multi_material import multi_material_status

        status = multi_material_status(adapter)
        if status.detected:
            return _slot_order_verdict(status, job_path, file_name, plate_number)
        if needed < 2:
            return None
        from kiln.printer_feeds import printer_feeds

        model, machine = _resolve_printer_model(adapter), getattr(adapter, "_kiln_registered_name", None)
        feeds = printer_feeds(model, machine)
        if feeds.count is not None and needed <= feeds.count:
            return None
        if _HAS_CHANGER.get():
            # One answer, one start: it is used up by the start it answered.
            _HAS_CHANGER.set(False)
            return None
        from kiln._pro_nozzle_bridge import ask_again_if_remembered

        if ask_again_if_remembered(machine or ""):
            # Never hold on a remembered answer: the owner's number is asked for afresh.
            feeds = printer_feeds(model, machine)
            if feeds.count is not None and needed <= feeds.count:
                return None
        name = os.path.basename(str(file_name)) or os.path.basename(str(job_path))
        reason, suggestions = _held_for_filaments(name, needed, feeds, status, _takes_feed_flags(adapter))
        return {
            "ok": False,
            "blocked": True,
            "code": FILAMENT_CHANGER_CODE,
            "reason": reason,
            "filaments": needed,
            "suggestions": suggestions,
        }
    except Exception:  # noqa: BLE001 -- a check that cannot be made holds nothing
        _logger.debug("filament-changer check not made", exc_info=True)
        return None


def _slot_order_verdict(
    status: Any, job_path: str, file_name: str, plate_number: int | None,
) -> dict[str, Any] | None:
    """Hold a file whose colors sit in other slots than the ones a printer
    that keeps its own table of them takes them from
    (:mod:`kiln.slot_order`), unless the person said to start it as it is;
    ``None`` otherwise."""
    from kiln.slot_order import drawn_for, held

    name = os.path.basename(str(file_name)) or os.path.basename(str(job_path))
    verdict = held(name, drawn_for(job_path, status, plate_number, name=name))
    if verdict is not None and _HAS_CHANGER.get():
        # One answer, one start: it is used up by the start it answered.
        _HAS_CHANGER.set(False)
        return None
    return verdict


def _rack_side_verdict(
    adapter: Any, job_path: str | None, file_name: str, plate_number: int,
) -> dict[str, Any] | None:
    """Hold a file, with or without a copy here, that a printer with a rack
    of hotends can only be started on by saying which hotend to use
    (:func:`kiln.printers.bambu_nozzle_plan.start_hold`); else ``None``."""
    judge = getattr(adapter, "rack_side_hold", None)
    held = judge(file_name, job_path, plate_number) if callable(judge) else None
    return {"ok": False, "blocked": True, **held} if isinstance(held, dict) else None


def _swaps_offered(job_path: str, plate_number: int | None) -> bool:
    """Whether the slice record of *job_path* says a plan of spool swaps
    that can print it was offered with the slice.  Never raises."""
    try:
        from kiln.print_lineage import resolve

        swaps = resolve(job_path, local_paths=[job_path], keep_foreign=False, plate_number=plate_number).get(
            "color_swaps"
        )
        return isinstance(swaps, dict) and swaps.get("offered") is True and swaps.get("swappable") is True
    except Exception:  # noqa: BLE001 -- a record that cannot be read offers nothing
        _logger.debug("spool swap offer not read", exc_info=True)
        return False


def _colors_flattened_verdict(job_path: str, file_name: str, plate_number: int | None) -> dict[str, Any] | None:
    """Hold a file whose own note says its colors were folded together
    (:data:`kiln.slicer.COLORS_FLATTENED_LINE`), unless the person chose to
    print it so; ``None`` otherwise.  Never raises."""
    try:
        from kiln.slicer import NOTE_HEAD_LINES, colors_flattened_note

        note = colors_flattened_note(_gcode_head(job_path, NOTE_HEAD_LINES, plate_number) or [])
        if note is None:
            return None
        if _ONE_COLOR.get():
            # One answer, one start: it is used up by the start it answered.
            _ONE_COLOR.set(False)
            from kiln.print_lineage import _note_on_record

            _note_on_record(job_path, "colors_flattened", {**note, "agreed": True})
            return None
        name = os.path.basename(str(file_name)) or os.path.basename(str(job_path))
        printed = "one color" if note["printed"] <= 1 else f"{note['printed']} colors"
        swappable = _swaps_offered(job_path, plate_number)
        swap_choice = (
            "Or print it with spool swaps: slice it again with `swap_spools` set to true (`--swap-spools` at "
            "the command line), and stay at the printer to change the spool at each stop."
        )
        return {
            "ok": False,
            "blocked": True,
            "code": COLORS_FLATTENED_CODE,
            "reason": (
                f"{name} has {note['in_file']} colors and was sliced to print in {printed}. Kiln did not "
                "start it. To print it in one color anyway, start it again with `use_ams` set to false "
                "(`--no-ams` at the command line); or split the parts across plates by color, and print each "
                "plate with its filament loaded."
                + (f" {swap_choice}" if swappable else "")
            ),
            "colors_in_file": note["in_file"],
            "printed_in": note["printed"],
            "suggestions": [
                "Print it in one color: start it again with `use_ams` set to false (`--no-ams` at the command line).",
                "Or split the parts across plates by color, and print each plate with its filament loaded.",
                *([swap_choice] if swappable else []),
            ],
        }
    except Exception:  # noqa: BLE001 -- a check that cannot read the file holds nothing
        _logger.debug("colors-flattened check not made", exc_info=True)
        return None


def print_as_it_is() -> None:
    """The person chose to print this call's file without what its screen
    lacks, so the start says nothing more about it."""
    _AS_IT_IS.set(True)


def screen_gaps(adapter: Any, path: str, file_name: str) -> tuple[list[str], bool]:
    """``(what the file lacks for the printer's screen, in words; whether the
    printer refuses the file without it)``.  Empty when it lacks nothing."""
    from kiln.printers.gcode_complete import declared_model_for_adapter, family_for_adapter, gcode_problems

    problems = gcode_problems(
        path, family_for_adapter(adapter), name=str(file_name or ""), printer_model=declared_model_for_adapter(adapter),
    )
    missing = []
    if any(p.startswith(("no preview", _PRINTER_REFUSES)) for p in problems):
        missing.append("preview picture")
    if any(p.startswith(("no weight", "no length")) for p in problems):
        missing.append("filament amount")
    return missing, any(p.startswith(_PRINTER_REFUSES) for p in problems)


def finished_copy(adapter: Any, path: str, file_name: str) -> str | None:
    """A copy of *path* named like *file_name*, with what the printer's screen
    reads added and every move unchanged, or ``None`` when it cannot be made
    whole (:func:`kiln.printers.gcode_complete.finish_copy`)."""
    from kiln.printers.gcode_complete import finish_copy

    target, _said = finish_copy(adapter, path, file_name)
    if target is None:
        return None
    return None if screen_gaps(adapter, target, file_name)[0] else target


def _note_unfinished(adapter: Any, fetched: str, file_name: str) -> None:
    """Say what the printer's own file lacks for its screen, with a finished
    copy to send back, unless the person chose to print it as it is."""
    missing, _refused = screen_gaps(adapter, fetched, file_name)
    if not missing or _AS_IT_IS.get():
        return
    from kiln.quoted_text import fence

    name = fence(os.path.basename(str(file_name))) if file_name else "the file"
    said = (
        f"{name} on the printer has no {' or '.join(missing)} for the printer's own screen; "
        "the print itself is not affected."
    )
    if copy := finished_copy(adapter, fetched, file_name):
        said += (
            f" Kiln made a copy with the {' and '.join(missing)} added and every move unchanged: {copy}. "
            f"To fix it on the printer, send that copy with `upload_file` once this print has finished; "
            f"it replaces {name} there."
        )
    _UNFINISHED.set(said)


def run_adapter_gate(
    adapter: Any, file_name: str, kwargs: dict[str, Any], *, keep: list[str] | None = None,
) -> dict[str, Any] | None:
    """Universal print-time backstop, called from ``PrinterAdapter.start_print``."""
    _UNFINISHED.set("")
    _SIZE_UNCHECKED.set("")
    _TEMP_UNCHECKED.set("")
    try:
        plate_number = printed_plate_number(kwargs)
    except ValueError as exc:
        return {"ok": False, "blocked": True, "code": PLATE_NUMBER_REFUSED, "reason": _plain_words.sentence(exc)}
    if _is_resume_print(file_name, kwargs, adapter=adapter):
        return None

    if fleet_blocked := _concurrent_fleet_verdict(adapter):
        return fleet_blocked

    from kiln.filament_hold import hold_for_filament

    if (moving := hold_for_filament(adapter, printer_name=_registered_name(adapter))) is not None:
        return moving

    printer_id = _resolve_printer_model(adapter)
    job = _resolve_local_job(file_name, kwargs)
    override = _override_active(printer_id)
    fetched: str | None = None
    if job is None:
        try:
            fetched = _fetch_printer_copy(adapter, file_name)
        except _ReadBackFailed as exc:
            return _read_back_refusal(file_name, printer_id, str(exc), override)
    from_here = False
    if job is None and fetched is None and _keeps_the_job_inside(adapter, file_name):
        fetched = _copy_of_what_was_sent(adapter, file_name)
        from_here = fetched is not None
    inspected = job if job is not None else fetched
    if inspected and (missing := _printed_plate_verdict(inspected, file_name, plate_number)):
        return missing
    from kiln.hardware_stops import stage as _stage_hardware_plan

    _stage_hardware_plan(adapter, file_name, inspected)
    material_id = _resolve_material(kwargs)
    if inspected and read_quiet_start_contract(inspected, plate_number) is not None:
        quiet = evaluate_quiet_start(adapter, inspected, kwargs)
        if quiet.get("blocked"):
            return {
                "ok": False, "blocked": True, "code": quiet["code"], "reason": quiet["reason"],
                "condition": quiet["condition"], "homed_evidence": quiet["homed_evidence"], "quiet_start": quiet,
            }
    _learn_kit_size(adapter, printer_id)
    from kiln.printers.kit_bed import config_name_of, judging
    from kiln.printers.start_macros import judged_on

    try:
        with judging(config_name_of(adapter)), judged_on(adapter):
            verdict = evaluate_pre_print_gate(
                inspected,
                printer_id,
                material_id=material_id,
                allow_oversize=override,
                plate_number=plate_number,
            )
        if inspected and verdict.get("blocked") and verdict.get("code") == "NO_HOMING_SEQUENCE":
            verdict = _same_bed_or_original(adapter, inspected, verdict, printer_id, material_id, plate_number)
        if not verdict.get("blocked") and (held := _rack_side_verdict(adapter, inspected, file_name, plate_number)):
            verdict = held
        if inspected and not verdict.get("blocked"):
            scanned = _plate_scan_verdict(adapter, inspected, file_name, printer_id, _plate_number(kwargs))
            if scanned is not None:
                verdict = scanned
        if fetched and not verdict.get("blocked") and str(printer_id or "").lower().startswith("bambu"):
            from kiln.printers.bambu_3mf import ARCHIVE_NOT_READY, archive_refusal_words, bambu_archive_problems

            problems = bambu_archive_problems(fetched, name=str(file_name or ""))
            if problems:
                verdict = {
                    "blocked": True,
                    "code": ARCHIVE_NOT_READY,
                    "reason": archive_refusal_words(str(file_name or ""), problems, on_the_printer=True),
                    "detail": "; ".join(problems),
                }
        elif fetched and not verdict.get("blocked"):
            from kiln.printers.gcode_complete import (
                declared_model_for_adapter,
                family_for_adapter,
                gcode_problems,
            )

            problems = gcode_problems(
                fetched, family_for_adapter(adapter), name=str(file_name or ""),
                printer_model=declared_model_for_adapter(adapter),
            )
            # The printer's own file starts when it lacks only what the screen
            # shows; a screen that refuses such a file still refuses it here.
            if problems and not any(p.startswith(_PRINTER_REFUSES) for p in problems):
                with contextlib.suppress(Exception):
                    _note_unfinished(adapter, fetched, file_name)
                problems = []
            if problems:
                verdict = {
                    "blocked": True,
                    "reason": (
                        f"{os.path.basename(str(file_name))} is not ready for the printer: "
                        + "; ".join(problems) + "."
                    ),
                }
        if inspected and not verdict.get("blocked") and _size_was_unread(verdict):
            _SIZE_UNCHECKED.set(str(verdict["fit"].get("error_message") or "") or _size_unread_words())
        if inspected and not verdict.get("blocked"):
            _TEMP_UNCHECKED.set(material_temp_unchecked(printer_id, material_id))
        if inspected and not verdict.get("blocked") and _bed_was_unknown(verdict):
            # The same start is judged again, so with the same macros in hand.
            with judged_on(adapter):
                judged = _unknown_bed_verdict(adapter, inspected, file_name, printer_id, override, plate_number)
            if judged is not None and (judged.get("blocked") or not verdict.get("overridden")):
                verdict = judged
            elif judged is not None:
                verdict = {**verdict, "fit": judged.get("fit", verdict.get("fit"))}
        if inspected and not verdict.get("blocked"):
            paired = _filament_path_verdict(adapter, inspected, file_name, kwargs)
            if paired is not None:
                verdict = paired
        if inspected and not verdict.get("blocked"):
            unfed = _no_changer_verdict(adapter, inspected, file_name, plate_number)
            if unfed is not None:
                verdict = unfed
        if inspected and not verdict.get("blocked"):
            folded = _colors_flattened_verdict(inspected, file_name, plate_number)
            if folded is not None:
                verdict = folded
        if inspected and not verdict.get("blocked"):
            sized = _nozzle_size_verdict(
                adapter, inspected, file_name, printer_id, override, _plate_number(kwargs)
            )
            if sized is not None:
                verdict = sized
        if inspected and not verdict.get("blocked"):
            disagrees = _printer_model_verdict(adapter, inspected, file_name, override, plate_number)
            if disagrees is not None:
                verdict = disagrees
    finally:
        if fetched and keep is not None:
            keep.append(fetched)
        elif fetched:
            with contextlib.suppress(OSError):
                os.unlink(fetched)
    if from_here:
        verdict["inspected"] = "sent_copy"
    elif fetched:
        verdict["inspected"] = "printer_copy"
        if verdict.get("blocked") and verdict.get("code") not in (
            *_PAIRING_CODES, FILAMENT_CHANGER_CODE, SLOT_ORDER_CODE, HOTEND_CODE, COLORS_FLATTENED_CODE,
        ):
            verdict["reason"] = (
                f"{verdict.get('reason', '')} This is the printer's own copy of "
                f"{os.path.basename(str(file_name))}, read back from its storage: the file "
                "was not made by a current Kiln and is not safe to start. Delete it from "
                "the printer (delete_file) and re-slice through Kiln."
            ).strip()
    if not verdict.get("blocked"):
        from kiln.before_a_print import held_start

        if (held := held_start(file_name, kwargs)) is not None:
            return held
    if override and verdict.get("overridden"):
        _oversize_grants.pop((printer_id or "").lower(), None)
    return verdict if verdict.get("blocked") else None
