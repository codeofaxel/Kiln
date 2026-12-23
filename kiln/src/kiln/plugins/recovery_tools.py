"""Failure recovery, job splitting, and generation feedback tools plugin.

Provides MCP tools for intelligent failure analysis, multi-printer job
splitting, generation feedback loops, and AI-driven print failure
recovery with automatic resume.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` --
no manual imports needed.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

from kiln import plain_words as _plain_words
from kiln import slicer_choice
from kiln.plain_words import listed as _listed
from kiln.tool_annotations import creates, destructive, read_only

_logger = logging.getLogger(__name__)


# Keyword sets used by ``_classify_drift_kind_from_failure`` to map a
# failure context to a ``drift_kind`` value for the kiln-pro overlay.
# Shared by ``analyze_print_failure_smart`` and ``plan_failure_recovery``.
_DIMENSIONAL_DRIFT_KEYWORDS = (
    "first layer thickness",
    "first-layer thickness",
    "dimension",
    "dimensional",
    "geometry",
    "geometric",
    "small text",
    "fine detail",
    "fine-detail",
)
_FLOW_DRIFT_KEYWORDS = (
    "under-extrusion",
    "under extrusion",
    "underextrusion",
    "layer adhesion",
    "layer-adhesion",
    "clog",
    "clogged",
    "starved",
    "no extrusion",
)


def _classify_drift_kind_from_failure(
    failure_message: str | None,
    analysis: Any | None = None,
) -> str:
    """Map a free-form failure context to a ``drift_kind`` value.

    Returns ``"dimensional"``, ``"flow"``, or ``"unknown"``, read from
    keyword cues in the failure message and the classified analysis text.
    The value is consumed by the kiln-pro overlay.
    """
    msg = ((failure_message or "") + " " + str(analysis or "")).lower()
    if any(k in msg for k in _FLOW_DRIFT_KEYWORDS):
        return "flow"
    if any(k in msg for k in _DIMENSIONAL_DRIFT_KEYWORDS):
        return "dimensional"
    return "unknown"


_MESH_EXTENSIONS = (".stl", ".3mf", ".obj")


def _plan_fill(
    file_path: str, copies: int, material: str, *, quality: str | None, priority: str | None, share: str = "soonest",
    slicer: str | None = None,
) -> dict:
    """Ask for the copies plan over every registered printer, keep it, draw it.

    *slicer* is the slicer the person named: the plan's times come from it,
    and its plates are sliced with it when their turn comes."""
    import os

    import kiln.server as _srv
    from kiln import _pro_fleet_fill_bridge as fleet_fill
    from kiln import _pro_placement_bridge as placement
    from kiln.auto_record_hook import version_of_print_file
    from kiln.job_splitter import save_fill_plan
    from kiln.queue import JobStatus
    from kiln.routing_candidates import collect_routing_candidates

    if os.path.splitext(file_path)[1].lower() not in _MESH_EXTENSIONS:
        return _srv._error_dict(
            "Copies are laid out from the part's mesh: give the STL, 3MF or OBJ, not a sliced file.",
            code="VALIDATION_ERROR",
        )
    registry = _srv._get_registry()
    names = registry.list_names()
    if not names:
        return _srv._error_dict("No printers registered. Register printers before planning copies across them.", code="NO_PRINTERS")
    pending: dict[str, int] = {}
    for job in _srv._get_queue().list_jobs(status=JobStatus.QUEUED):
        if job.printer_name:
            pending[job.printer_name] = pending.get(job.printer_name, 0) + 1
    adapters = {name: registry.get(name) for name in names}
    version = version_of_print_file(file_path)
    # Which filament: the one named, else what this version was saved as,
    # else PLA (kiln.recorded_version).  The reply says which.
    from kiln import recorded_version as _recorded

    made_of = _recorded.settle_material(material, _recorded.of_version(version_id=version), fallback="pla")
    material = made_of.material
    # No file type to match: each printer's plate is sliced for that printer
    # when its turn comes.
    candidates = collect_routing_candidates(
        adapters=adapters, material=str(material).strip(), pending_counts=pending, version_id=version,
    )
    if not candidates:
        return _srv._error_dict("No registered printer can accept this file type.", code="NO_ELIGIBLE_PRINTERS")
    advice: list[dict[str, Any]] = []
    times, per_model, model_of = _printer_times(
        file_path, [str(c["printer_id"]) for c in candidates], adapters, str(material).strip(), advice=advice,
        **slicer_choice.named_again(slicer),
    )
    answer = fleet_fill.ask(
        file_path, copies, material=str(material).strip(), candidates=candidates, adapters=adapters,
        quality_priority={"draft": 1, "standard": 3, "fine": 5}.get((quality or "standard").lower(), 3),
        speed_priority={"low": 1, "normal": 3, "high": 5}.get((priority or "normal").lower(), 3),
        version_id=version, times=times, share=share,
    )
    if answer.get("success") is not True:
        return answer
    plan = answer["fill"]
    finish = _finish_estimate(plan, per_model, model_of, set(times), asked=share)
    from kiln import plate_state

    seen: dict[str, str] = {}
    for name, adapter in adapters.items():
        state = plate_state.read(adapter)
        if state.occupied:
            seen[name] = plate_state.fingerprint(state)
    plan_id = save_fill_plan(file_path, copies, str(material).strip(), plan, plates=seen, slicer=slicer)
    picture = None
    try:
        picture = _draw_fill(plan, file_path, adapters, placement, finish)
    except Exception:  # noqa: BLE001 -- a plan without its picture still says itself
        _logger.warning("copies plan picture failed", exc_info=True)
    go = (
        f"Show the person the plan; when they say go, call plan_multi_copy_split again with plan_id={plan_id!r} "
        "and submit=True."
        if plan.get("now") or plan.get("later") else "Nothing can be queued as the plates stand."
    )
    choice = _plates_choice(slicer)
    return slicer_choice.on_reply({
        **({_recorded.REPLY_KEY: made_of.block()} if made_of.sentence else {}),
        **({"slicer_choice": choice} if choice else {}),
        "success": True,
        "plan_id": plan_id,
        "plan": plan,
        "finish": finish,
        "picture": picture,
        "message": " ".join(
            part for part in (
                str(plan.get("summary") or ""),
                finish["sentence"] if finish else _untimed_sentence(plan, model_of, set(times), asked=share),
                choice["said"] if choice and (plan.get("now") or plan.get("later")) else "",
                go,
            ) if part
        ),
    }, *({"slicer_advice": each} for each in advice))


def _plates_choice(slicer: str | None) -> dict[str, Any] | None:
    """Which slicer the plates of a copies run are sliced with, for the
    replies that plan it and queue it: the slice's own ``slicer_choice``,
    said as what will happen, because each plate is sliced when its turn
    comes.  ``None`` with no slicer here."""
    from kiln.slicer import SlicerNotFoundError

    try:
        choice = slicer_choice.choose(slicer)
    except SlicerNotFoundError:
        return None
    said = f"Each plate is sliced with {choice.clause}, when its turn comes. {choice.note}".strip()
    return {**choice.to_dict(), "said": said}


def _printer_times(
    file_path: str, names: list[str], adapters: dict, material: str | None, *, slicer: str | None = None,
    advice: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, float]], dict[str, tuple[float, float]], dict[str, str]]:
    """Each printer's estimated time for the part, used by the copies plan,
    from the slicer its plates are sliced with (*slicer*, as the person named
    it, else their default).  *advice* is given each slice's
    ``slicer_advice``, for the plan's reply.

    Returns ``(times per printer, times per model, each printer's model)``;
    a printer whose model could not be sliced here, or that has no model
    set, has no time.
    """
    from kiln import plate_state
    from kiln.learned_print_time import learned_time_left, pace_for

    model_of: dict[str, str] = {}
    for name in names:
        try:
            model_of[name] = plate_state.declared_model_of(adapters[name]) or ""
        except Exception:  # noqa: BLE001 -- a printer whose model is unknown gets no time
            model_of[name] = ""
    first_of = {}
    for name, model in model_of.items():
        if model:
            first_of.setdefault(model, name)
    per_model = _model_times(file_path, first_of, material, advice=advice, **slicer_choice.named_again(slicer))
    times: dict[str, dict[str, float]] = {}
    for name, model in model_of.items():
        if model not in per_model:
            continue
        per_copy, per_plate = per_model[model][:2]
        try:
            job = adapters[name].get_job()
            left = job.print_time_left_seconds
            busy = float(left) if left else 0.0
            if busy:
                learned = learned_time_left(name, getattr(job, "print_time_seconds", None), left)
                busy = float(learned["seconds_left"]) if learned and learned.get("seconds_left") else busy
        except Exception:  # noqa: BLE001 -- a printer that says nothing adds nothing
            busy = 0.0
        times[name] = {
            "per_copy_seconds": round(per_copy, 1), "per_plate_seconds": round(per_plate, 1), "busy_seconds": busy,
        }
        grams = per_model[model][2:4]
        if len(grams) == 2 and grams[0]:
            # The same slices' filament, as the slicer wrote it.
            times[name]["per_copy_grams"] = round(grams[0], 2)
            times[name]["per_plate_grams"] = round(grams[1] or 0.0, 2)
        pace = pace_for(name)
        if pace is not None:
            times[name]["pace"] = {"factor": round(pace.factor, 4), "prints": pace.prints}
    return times, per_model, model_of


def _finish_estimate(
    plan: dict, per_model: dict[str, tuple[float, float]], model_of: dict[str, str], timed: set[str],
    *, asked: str = "soonest",
) -> dict | None:
    """When the run ends, in words, from the plan's own finish: the busiest
    printer's printing time, then the other share's, so the person sees the
    trade.  The time to clear a plate between is the person's and is not
    guessed.  ``None`` when no printer could be timed."""
    from kiln.generation.validation import _human_duration

    finish = plan.get("finish")
    if not isinstance(finish, dict) or not finish.get("busiest"):
        return None
    busiest, seconds = str(finish["busiest"]), float(finish.get("seconds") or 0.0)
    row = next((r for r in plan.get("printers") or [] if r.get("printer") == busiest), {})
    clears = int(row.get("later_plates") or 0)
    between = (
        f", plus clearing its plate {'once' if clears == 1 else 'twice' if clears == 2 else f'{clears} times'} in between"
        if clears else ""
    )
    which = "busiest printer" if not plan.get("untimed") else "busiest printer Kiln could time"
    sentence = (
        f"About {_human_duration(seconds)} of printing on the {which} ({busiest}){between}, "
        f"{_timed_by_words(plan)}.{_share_trade(plan, finish)}"
    )
    untimed = _untimed_sentence(plan, model_of, timed, asked=asked)
    untimed_printers = [str(p) for p in plan.get("untimed") or []]
    return {
        "per_model": {m: {"per_copy_seconds": round(t[0], 1), "per_plate_seconds": round(t[1], 1)} for m, t in per_model.items()},
        "printers_seconds": dict(finish.get("printers_seconds") or {}),
        "busiest": busiest,
        "seconds": seconds,
        "share": plan.get("share"),
        "other": finish.get("other"),
        "untimed_models": sorted({model_of.get(p, "") for p in untimed_printers if p not in timed} - {""}),
        "no_model_printers": [p for p in untimed_printers if not model_of.get(p)],
        "timed_by": dict(plan.get("timed_by") or {}),
        "sentence": f"{sentence} {untimed}" if untimed else sentence,
    }


def _timed_by_words(plan: dict) -> str:
    """Where the plan's times came from, in words: the slicer's estimate for
    each model, and which printers it was corrected for by how long prints
    really take on them (their own, or others of their model)."""
    timed_by = plan.get("timed_by") if isinstance(plan.get("timed_by"), dict) else {}
    own = sorted(p for p, t in timed_by.items() if isinstance(t, dict) and t.get("from") == "own_prints")
    kin = sorted(p for p, t in timed_by.items() if isinstance(t, dict) and t.get("from") == "same_model_prints")
    if not own and not kin:
        return "by the slicer's own estimate for each printer model"

    def listed(names: list[str]) -> str:
        return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"

    said = []
    if own:
        said.append(f"for {listed(own)} by {'its' if len(own) == 1 else 'their'} own past prints")
    if kin:
        said.append(f"for {listed(kin)} by past prints on other printers of the same model")
    return (
        "by the slicer's estimate for each printer model, corrected by how long prints really take: "
        + "; ".join(said)
    )


def _untimed_sentence(plan: dict, model_of: dict[str, str], timed: set[str], *, asked: str = "soonest") -> str:
    """Which printers the plan has no time for and why (a model the slicer
    could not do here, no model set, or a time-left reading Kiln's servers
    could not use, for a printer *timed* here), and what that changed: an
    even share when the soonest was asked for, or a finish that leaves them
    out."""
    from kiln.fleet_fill_picture import model_words

    untimed = [str(p) for p in plan.get("untimed") or []]
    if not untimed:
        return ""
    if not plan.get("finish"):
        return (
            "Kiln could not slice the part here for any of these printers, so the copies are shared evenly "
            "and no finish time is given."
        )
    models = sorted({model_of.get(p, "") for p in untimed if p not in timed} - {""})
    named = (
        [model_words(m) for m in models]
        + [f"{p} (no printer model set)" for p in untimed if not model_of.get(p)]
        + [f"{p} (its time left could not be read)" for p in untimed if p in timed]
    )
    listed = named[0] if len(named) == 1 else f"{', '.join(named[:-1])} or {named[-1]}"
    then = "the copies are shared evenly" if asked == "soonest" else "the time above leaves them out"
    return f"Kiln has no time for {listed}, so {then}."


def _share_trade(plan: dict, finish: dict) -> str:
    """The other share in one sentence: when it would end, and the plates
    it would leave to clear, more or fewer."""
    from kiln.generation.validation import _human_duration as duration

    other = finish.get("other")
    if not isinstance(other, dict):
        return ""
    mine, theirs = float(finish.get("seconds") or 0.0), float(other.get("seconds") or 0.0)
    extra = int(finish.get("plates") or 0) - int(other.get("plates") or 0)
    if plan.get("share") == "soonest":
        if theirs <= mine:
            return " Sharing them evenly would end no sooner."
        fewer = f", with {extra} fewer {'plate' if extra == 1 else 'plates'} to clear" if extra > 0 else ""
        return f" That is the soonest finish; shared evenly it would take about {duration(theirs)}{fewer}."
    if theirs >= mine:
        return " Shared evenly, as asked, which is also the soonest finish here."
    more = f", with {-extra} more {'plate' if extra == -1 else 'plates'} to clear" if extra < 0 else ""
    return f" Shared evenly, as asked; giving the faster printers more would finish in about {duration(theirs)}{more}."


#: How many printer models are sliced at once while a plan is made.
_SLICE_WORKERS = 4

#: Slicer times already worked out, keyed by the part's own bytes, the model,
#: the printer whose profile sliced it, the material and the slicer, so asking
#: again for the same run (shared the other way, say) does not slice it again.
#: Kept for ten minutes, so a profile changed since is read afresh; the oldest
#: go first.
_TIMES_KEPT_SECONDS = 600
_TIMES_KEPT_MAX = 64
_model_time_cache: dict[tuple[str, str, str, str, str], tuple[float, tuple[float, float] | None, dict | None]] = {}
_model_time_lock = threading.Lock()


def _model_times(
    file_path: str, model_printer: dict[str, str], material: str | None, *, slicer: str | None = None,
    advice: list[dict[str, Any]] | None = None,
) -> dict[str, tuple]:
    """``{model: (seconds each copy adds, seconds each plate costs once,
    grams each copy adds, grams each plate costs once)}`` from the slicer,
    using the model's own profile for one printer of that model.  The grams
    are ``None`` when the slicer wrote no filament weight.  A model that
    could not be sliced is left out.  *advice* is given each model's
    ``slicer_advice``, in order."""
    import time
    from concurrent.futures import ThreadPoolExecutor

    digest = _file_digest(file_path)
    made_with = slicer or slicer_choice.default() or ""

    def one(item: tuple[str, str]) -> tuple[str, tuple[float, float] | None, dict | None]:
        model, printer = item
        key = (digest or "", model, printer, material or "", made_with)
        with _model_time_lock:
            kept = _model_time_cache.get(key)
        if digest and kept and time.monotonic() - kept[0] < _TIMES_KEPT_SECONDS:
            return model, *kept[1:]
        result, said = _sliced_model_time(file_path, model, printer, material, **slicer_choice.named_again(slicer))
        if digest:
            with _model_time_lock:
                _model_time_cache[key] = (time.monotonic(), result, said)
                while len(_model_time_cache) > _TIMES_KEPT_MAX:
                    _model_time_cache.pop(next(iter(_model_time_cache)))
        return model, result, said

    with ThreadPoolExecutor(max_workers=_SLICE_WORKERS) as pool:
        timed = list(pool.map(one, model_printer.items()))
    if advice is not None:
        advice.extend(said for _model, _time, said in timed if said)
    return {model: t for model, t, _said in timed if t is not None}


def _sliced_model_time(
    file_path: str, model: str, printer: str, material: str | None, *, slicer: str | None = None,
) -> tuple[tuple[float, float, float | None, float | None] | None, dict[str, Any] | None]:
    """``(seconds each copy adds, seconds each plate costs once, grams each
    copy adds, grams each plate costs once)`` for one model, or ``None`` when
    the slicer could not do the part for it, and the slice's
    ``slicer_advice``.  The grams are ``None`` unless both slices state their
    filament weight."""
    named = slicer_choice.named_again(slicer)
    single = _sliced_reading(file_path, model, printer, material, **named)
    if single is None:
        return None, None
    pair = None
    try:
        from kiln.auto_orient import duplicate_stl_on_plate
        from kiln.printers.bed_fit import printer_bed_volume

        bed = printer_bed_volume(model)
        if bed:
            pair_path = duplicate_stl_on_plate(file_path, 2, bed_width_mm=float(bed[0]), bed_depth_mm=float(bed[1]))
            pair = _sliced_reading(pair_path, model, printer, material, **named)
    except Exception:  # noqa: BLE001 -- two copies that will not lay out leave the one-copy time
        pair = None
    seconds = _per_copy_and_plate(single[0], pair[0] if pair else None)
    grams = _per_copy_and_plate(single[1], pair[1] if pair else None) if single[1] and (not pair or pair[1]) else None
    return (*seconds, *(grams or (None, None))), single[2]


def _per_copy_and_plate(one: float, two: float | None) -> tuple[float, float]:
    """The share of one more copy and the plate's fixed share, split from a
    one-copy slice and a two-copy slice; the one-copy figure stands alone
    when the second is missing or no larger."""
    if two is not None and two > one:
        per_copy = two - one
        return per_copy, max(0.0, one - per_copy)
    return one, 0.0


def _sliced_seconds(file_path: str, model: str, printer: str, material: str | None) -> float | None:
    """The slicer's own time for *file_path* on *model*, or ``None``."""
    reading = _sliced_reading(file_path, model, printer, material)
    return reading[0] if reading else None


def _sliced_reading(
    file_path: str, model: str, printer: str, material: str | None, *, slicer: str | None = None,
) -> tuple[float, float | None, dict[str, Any] | None] | None:
    """The slicer's own time for *file_path* on *model*, the grams of
    filament it says the plate uses (``None`` when it wrote none) and the
    slice's ``slicer_advice``, or ``None`` when it could not slice the part."""
    import shutil
    import tempfile

    import kiln.server as _srv
    from kiln.gcode import slicer_filament_totals
    from kiln.gcode_metadata import extract_metadata, read_head_and_tail
    from kiln.plugins.estimate_tools import _estimate_slice

    # Its own folder: the slicer names its file after the part, so models
    # sliced side by side would otherwise write over each other's answer.
    out_dir = tempfile.mkdtemp(prefix="kiln_fill_time_")
    try:
        printer_id, profile = _srv._resolve_slice_profile_context(profile=None, printer_id=model, printer_name=printer)
        result, err, _info = _estimate_slice(
            file_path, effective_printer_id=printer_id, printer_name=printer, placement=None,
            profile_path=profile, auto_center=True, material=material or None, output_dir=out_dir,
            slicer_path=slicer,
        )
        if err is not None or result is None or not getattr(result, "output_path", None):
            return None
        seconds = extract_metadata(result.output_path).estimated_time_seconds
        if not seconds:
            return None
        grams = slicer_filament_totals("\n".join(read_head_and_tail(result.output_path))).weight_g
        return float(seconds), (float(grams) if grams else None), getattr(result, "slicer_advice", None)
    except Exception:  # noqa: BLE001 -- a model the slicer cannot do gets no time, never a guess
        _logger.debug("could not slice %s for %s", file_path, model, exc_info=True)
        return None
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def _draw_fill(plan: dict, file_path: str, adapters: dict, placement: Any, finish: dict | None = None) -> str:
    """The plan's picture, from what this install knows of each plate."""
    from kiln import plate_state
    from kiln.fleet_fill_picture import draw
    from kiln.printers.bed_fit import printer_bed_volume

    beds, on_plate, models = {}, {}, {}
    for name, adapter in adapters.items():
        model = plate_state.declared_model_of(adapter) or ""
        models[name] = model
        volume = printer_bed_volume(model) if model else None
        beds[name] = [float(volume[0]), float(volume[1])] if volume else None
        state = plate_state.read(adapter)
        on_plate[name] = [list(j.footprint_mm) for j in state.jobs if j.footprint_mm] if state.occupied else []
    part = (placement.job_envelope(file_path).get("part") or {}).get("size_mm")
    import os

    title = f"{plan.get('wanted')} copies of {os.path.splitext(os.path.basename(file_path))[0]}"
    return draw(
        plan, part_size_mm=part, beds=beds, on_plate=on_plate, models=models, title=title,
        printing_seconds=(finish or {}).get("printers_seconds"), finish=(finish or {}).get("sentence", ""),
    )


def _file_digest(path: str) -> str | None:
    """The SHA-256 of the file's bytes, or ``None`` when it cannot be read."""
    import hashlib

    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _same_file(a: str, b: str) -> bool:
    """Whether two paths hold the same bytes."""
    first = _file_digest(a)
    return first is not None and first == _file_digest(b)


def _submit_fill(
    file_path: str, plan_id: str, *, asks: dict | None = None, keep_record: bool | None = None,
    speed_by_height: Any = None, slicer: str | None = None,
) -> dict:
    """Queue a kept copies plan.  The door took the person's yes for the part
    (the preview gate) before calling this.  *asks* is the owner's word to
    print anyway and the filament-to-nozzle map, carried on every job.

    *speed_by_height*, given once for the run, is carried on every job too:
    the person's own ranges as given (refused here, whole, when they cannot
    be sliced), or ``"kiln"`` as an ask carrying the plan's material and
    every printer the plan gives copies to, so each printer's slice asks
    for its own speeds as one of the run.

    *slicer*, the slicer the person named, goes on every job; with none, the
    one named when the plan was made does."""
    import os

    import kiln.server as _srv
    from kiln import print_signoff
    from kiln.job_splitter import _fill_record, submit_fill_plan

    found = _fill_record(plan_id)
    if found is None:
        return _srv._error_dict(f"No copies plan {plan_id!r} on this computer; plan the copies first.", code="NOT_FOUND")
    kept, record, _status = found
    slicer = slicer or record.get("slicer")
    # The yes is asked for the part given here, and the plan prints the part
    # it kept: they must be the same part, byte for byte.
    if not _same_file(file_path, kept):
        return _srv._error_dict(
            f"{os.path.basename(file_path)} is not the part plan {plan_id} was made for; plan this part first.",
            code="PLAN_PART_MISMATCH",
        )
    signoff = print_signoff.record_for(print_signoff.current())
    names = [str(r.get("printer")) for r in (record.get("fill") or {}).get("printers") or []
             if r.get("now") or r.get("later")]
    # Every printer the plan queues to must be one the yes covers: refused
    # here, whole, rather than job by job at the printer.
    refusals = [why for name in names if (why := print_signoff.record_refusal(signoff, name))]
    if refusals:
        return _srv._error_dict("Nothing was queued: " + " ".join(refusals), code="CONSENT_SCOPE")
    if speed_by_height:
        from kiln import _pro_speed_plan_bridge as speed_plan
        from kiln.speed_by_height import SpeedByHeightError, checked

        if speed_plan.read_ask(speed_by_height) is None:
            try:
                checked(speed_by_height)
            except SpeedByHeightError as exc:
                return _srv._error_dict(f"Nothing was queued: {exc}", code=exc.code)
        else:
            speed_by_height = speed_plan.with_context(
                speed_by_height, material=record.get("material"), fleet=names,
            )
        asks = {**(asks or {}), "speed_by_height": speed_by_height}
    if isinstance(signoff, dict) and not signoff.get("scope") and not signoff.get("printer_name"):
        # A yes that named no printer (the run's own question) is written onto
        # each job as a yes for exactly this run's printers, so the queue
        # refuses any other at the start.
        signoff = {**signoff, "scope": names}
    out = submit_fill_plan(
        plan_id, signoff, asks=asks, keep_record=keep_record, **slicer_choice.named_again(slicer),
    )
    if out.get("already"):
        out["message"] = f"This plan was already {out['already']}; nothing was queued again."
        return out
    if not out.get("success"):
        return {**_srv._error_dict("Kiln could not queue this plan: " + "; ".join(out.get("errors") or []), code="QUEUE_ERROR"), **out}
    total = sum(int(q["copies"]) for q in out["queued"])
    printers = len(out["queued"])
    choice = _plates_choice(slicer)
    if choice:
        out["slicer_choice"] = choice
    out["message"] = (
        f"Queued {total} copies on {printers} printer{'s' if printers != 1 else ''}. Each starts on its own once its "
        "plate is clear, and later plates follow on the same printer as each plate is cleared. "
        + (f"{choice['said']} " if choice else "")
        + f"`split_plan_status({plan_id!r})` follows the run; `cancel_split_plan` stops it."
    )
    return out


def _fill_progress_sentence(run: dict) -> str:
    """Where a copies run stands, in a sentence."""
    plates = [p["plates"] for p in run.get("printers") or []]
    done = sum(p["done"] for p in plates)
    printing = sum(p["printing"] for p in plates)
    waiting = sum(p["waiting"] for p in plates)
    failed = sum(p["failed"] for p in plates)
    moved = sum(p.get("moved", 0) for p in plates)
    if run.get("status") == "planned":
        return "This plan has not been queued yet."
    good = run.get("copies_done") or 0
    parts = [f"{done} plate{'s' if done != 1 else ''} printed", f"{printing} printing", f"{waiting} waiting"]
    if failed:
        where = f", {moved} of them moved to another printer" if moved else ""
        parts.append(f"{failed} that did not come out (a failed plate's copies are queued again{where})")
    more = run.get("copies_to_come") or 0
    tail = f"; {more} copies still to come" if more else ""
    return f"{good} of {run.get('wanted')} copies printed: " + ", ".join(parts) + tail + "."


def _missing_model_file(file_path: str | None) -> str:
    """The sentence for a model file that is not on this computer, or ``""``
    when *file_path* is a file that is there."""
    import os

    if file_path and os.path.isfile(file_path):
        return ""
    if not file_path:
        return "No model file was named, so nothing was checked. Give the full path to the model file."
    return (
        f"Kiln couldn't find a file at `{file_path}`, so nothing was checked. "
        "Give the full path to the model file."
    )


def _shape_feedback(
    file_path: str, original_prompt: str, material: str, printer_id: str,
) -> tuple[list[Any], str, str]:
    """What the structural analysis says of the model at *file_path*:
    ``(feedback, units_question, not_checked)``.

    ``not_checked`` is a sentence when no shape could be read from the file;
    the feedback is then empty, so nothing is said about a shape nobody read.
    """
    import os

    not_checked = (
        f"Kiln couldn't read a shape from `{os.path.basename(file_path)}`, so its shape was not checked. "
        "Only the measurements you gave were judged. Give a mesh file Kiln can read, such as an STL, to have the shape checked."
    )
    try:
        from kiln.design_reasoning import analyze_structural_risks, assess_load_bearing
        from kiln.generation_feedback import structural_risks_to_feedback

        risks = analyze_structural_risks(file_path, material=material or "", printer=printer_id or "")
        load = assess_load_bearing(file_path)
    except (ValueError, ImportError):
        return [], "", not_checked
    if load.units_question:
        return (
            structural_risks_to_feedback(risks, original_prompt=original_prompt, load_analysis=load),
            load.units_question,
            "",
        )
    if load.primary_load_axis == "unknown" and load.weak_axis == "unknown":
        return [], "", not_checked
    return structural_risks_to_feedback(risks, original_prompt=original_prompt, load_analysis=load), "", ""


class _RecoveryToolsPlugin:
    """Failure recovery, job splitting, generation feedback, and AI-driven recovery tools.

    Tools:
        - analyze_print_failure_smart
        - get_recovery_plan
        - failure_history
        - plan_multi_copy_split (Kiln Business: copies across printers, wherever there is safe room)
        - plan_assembly_split
        - split_plan_status
        - cancel_split_plan
        - analyze_generation_feedback
        - improve_generation_prompt
        - generation_feedback_loop_status
        - detect_print_failure
        - plan_failure_recovery
        - start_print_recovery
        - confirm_print_recovery
        - cancel_print_recovery
        - get_recovery_session
        - get_recovery_steps
        - record_recovery_check
        - complete_print_recovery
        - get_recovery_statistics
    """

    @property
    def name(self) -> str:
        return "recovery_tools"

    @property
    def description(self) -> str:
        return "Failure recovery, job splitting, and generation feedback tools"

    def register(self, mcp: Any) -> None:  # noqa: PLR0915
        """Register recovery, splitting, and feedback tools with the MCP server."""

        import kiln.server as _srv

        # ---------------------------------------------------------------
        # Failure Recovery Tools
        # ---------------------------------------------------------------

        @mcp.tool(annotations=creates("Analyze a print failure"))
        def analyze_print_failure_smart(
            progress: float = 0.0,
            error_message: str | None = None,
            printer_name: str | None = None,
            job_id: str | None = None,
        ) -> dict:
            """Classify a print failure and suggest recovery steps.

            Uses heuristics based on error messages, print progress, and
            failure history to classify the failure type and generate an
            actionable recovery plan.

            With kiln-pro installed the answer can also carry
            ``nozzle_wear_hypothesis``: whether the printer's nozzle wear
            likely contributed.  That check is Kiln Pro; below it, a failure wear could
            explain carries ``nozzle_wear_hypothesis_gated`` saying so once.

            Args:
                progress: Print progress at failure (0.0 - 1.0).
                error_message: Error message from the printer or system.
                printer_name: Name of the printer that failed.
                job_id: Job ID of the failed print.
            """
            import kiln.server as _srv
            from kiln.failure_recovery import analyze_failure, record_failure

            if err := _srv._check_auth("read"):
                return err
            try:
                analysis = analyze_failure(
                    job_id=job_id,
                    printer_name=printer_name,
                    progress=progress,
                    error_message=error_message,
                )

                # Record the failure for future learning
                try:
                    record_failure(
                        analysis.classification,
                        analysis.recovery_plan,
                        printer_name=printer_name,
                        job_id=job_id,
                    )
                except Exception:
                    _logger.debug("Failed to record failure (non-fatal)")

                response: dict[str, Any] = {
                    "success": True,
                    "analysis": analysis.to_dict(),
                    "message": (
                        f"Failure classified as {analysis.classification.failure_type.value} "
                        f"(confidence: {analysis.classification.confidence:.0%}). "
                        f"Recommended action: {analysis.recovery_plan.action.value}."
                    ),
                }

                # Nozzle-wear contributing factor.  kiln-pro decides, by
                # the caller's tier, whether the block or a line saying
                # what it would add rides on this answer; this door only
                # merges what comes back.  A plain install has no kiln-pro
                # and the answer is unchanged.  Best-effort: a fault there
                # never costs the classification above.
                try:
                    from kiln_pro.recovery.nozzle_wear_hypothesis import (
                        wear_hypothesis_fields,
                    )

                    response.update(
                        wear_hypothesis_fields(
                            printer_id=printer_name,
                            drift_kind=_classify_drift_kind_from_failure(
                                failure_message=error_message,
                                analysis=analysis,
                            ),
                        )
                    )
                except ImportError:
                    pass  # a plain install: no kiln-pro, nothing to merge
                except Exception as exc:
                    _logger.debug(
                        "nozzle_wear_hypothesis failed (non-fatal): %s", exc,
                    )

                return response
            except Exception as exc:
                _logger.exception("Unexpected error in analyze_print_failure_smart")
                return _srv._error_dict(
                    f"Kiln couldn't finish analyzing the failure: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        @mcp.tool(annotations=read_only("Get a recovery plan"))
        def get_recovery_plan(
            failure_type: str,
            printer_name: str | None = None,
            has_power_loss_recovery: bool = False,
            has_filament_sensor: bool = False,
        ) -> dict:
            """Get a recovery plan for a specific failure type.

            Args:
                failure_type: One of: spaghetti, layer_shift, adhesion_loss,
                    nozzle_clog, stringing, thermal_runaway, power_loss,
                    filament_runout, warping, unknown.
                printer_name: Name of the affected printer.
                has_power_loss_recovery: Whether the printer supports
                    power-loss recovery.
                has_filament_sensor: Whether the printer has a filament
                    runout sensor.
            """
            import kiln.server as _srv
            from kiln.failure_recovery import (
                FailureClassification,
                FailureType,
                plan_recovery,
            )

            if err := _srv._check_auth("read"):
                return err
            try:
                ftype = FailureType(failure_type)
            except ValueError:
                return _srv._error_dict(
                    f"Unknown failure type: {failure_type!r}. "
                    f"Valid types: {_listed([ft.value for ft in FailureType], last='and')}",
                    code="VALIDATION_ERROR",
                )

            classification = FailureClassification(
                failure_type=ftype,
                confidence=1.0,
                evidence=["Manual classification"],
                progress_at_failure=0.0,
                time_printing_seconds=0,
                material_wasted_grams=0.0,
            )

            capabilities = {
                "power_loss_recovery": has_power_loss_recovery,
                "filament_sensor": has_filament_sensor,
            }

            plan = plan_recovery(
                classification,
                printer_name=printer_name,
                printer_capabilities=capabilities,
            )

            return {
                "success": True,
                "recovery_plan": plan.to_dict(),
                "message": f"Recovery plan for {failure_type}: {plan.action.value}.",
            }

        @mcp.tool(annotations=read_only("Failure history"))
        def failure_history(
            printer_name: str | None = None,
            failure_type: str | None = None,
            limit: int = 20,
        ) -> dict:
            """View failure history for a printer or failure type.

            Args:
                printer_name: Filter by printer name.
                failure_type: Filter by failure type.
                limit: Maximum records to return (default 20).

            The response declares its own SCOPE: these are the failures
            THIS machine recorded, and ``scope.local.total_records``
            gives the store's full matching count when ``limit``
            truncated the page.
            """
            import kiln.server as _srv
            from kiln.failure_recovery import (
                count_failure_records,
                get_failure_history,
            )
            from kiln.store_scope import FAILURE_HISTORY, scoped_store_response

            if err := _srv._check_auth("read"):
                return err
            try:
                records = get_failure_history(
                    printer_name=printer_name,
                    failure_type=failure_type,
                    limit=limit,
                )
                return scoped_store_response(
                    {
                        "success": True,
                        "records": records,
                        "count": len(records),
                    },
                    store=FAILURE_HISTORY,
                    items_key="records",
                    filters={
                        "printer_name": printer_name or None,
                        "failure_type": failure_type or None,
                        "limit": limit,
                    },
                    local_total=count_failure_records(
                        printer_name=printer_name, failure_type=failure_type
                    ),
                )
            except Exception as exc:
                _logger.exception("Unexpected error in failure_history")
                return _srv._error_dict(
                    f"Kiln couldn't read the failure history: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        # ---------------------------------------------------------------
        # Job Splitting Tools
        # ---------------------------------------------------------------

        @mcp.tool(annotations=destructive("Plan copies across printers"))
        @_srv.requires_tier(_srv.LicenseTier.BUSINESS)
        def plan_multi_copy_split(
            file_path: str,
            copies: int,
            material: str = "",
            plan_id: str | None = None,
            submit: bool = False,
            preview_token: str | None = None,
            quality: str | None = None,
            priority: str | None = None,
            share: str = "soonest",
            soft_nozzle_confirmed: bool = False,
            mixed_nozzle_experiment: bool = False,
            filament_map: list[int] | None = None,
            keep_record: bool | None = None,
            speed_by_height: list[dict] | str | None = None,
            slicer: str | None = None,
        ) -> dict:
            """Plan many copies of one part across your printers, wherever there is safe room.

            Requires Kiln Business.  Kiln reads every registered printer's
            plate as it stands and works out how many copies each printer
            takes now -- an empty plate filled, an occupied one filled
            beside what is already there -- and how many follow as later
            plates once a plate is cleared.  A printer marked needs repair,
            a plate nobody has looked at, or a plate with no room takes
            none, and says why.  By default the faster printers take more,
            so the run ends as soon as it can; ``share="even"`` gives every
            printer the same share.  The plan says when the run ends both
            ways, and how many more plates finishing sooner leaves to clear.
            Below Kiln Business, copies print on one printer with
            ``multi_copy_print(fill=True)``, plate after plate.

            Two steps.  Call it with the part (STL, 3MF or OBJ) and how many
            copies: it answers ``plan_id``, the plan per printer, and
            ``picture``, a top-down map of every plate.  AGENT DISPLAY
            CONTRACT: show ``picture`` to the person before anything is
            queued, and say ``message``.  When they say go, call it again
            with the same ``file_path`` and ``copies``, ``plan_id`` and
            ``submit=True`` (and ``preview_token``): one job per printer is
            queued, printers run side by side, each waits for its plate to
            be clear, and later plates follow on the same printer.  Follow
            the run with ``split_plan_status(plan_id)``; stop it with
            ``cancel_split_plan(plan_id)``.

            Args:
                file_path: The part, as a mesh (STL, 3MF or OBJ).
                copies: How many copies in all.
                material: The filament.  Left empty, the filament the
                    part was last saved as is used, else ``"pla"``.
                plan_id: The plan to queue, from the first call.
                submit: Queue the plan named by ``plan_id``.
                preview_token: The person's yes for the part, when submitting.
                quality: "draft", "standard" or "fine".
                priority: "low", "normal" or "high".
                share: "soonest" (the default) or "even".
                mixed_nozzle_experiment: The person has said yes, for this print, to a slice refused
                    with ``MULTI_NOZZLE_MIXED_SIZES`` (nozzles of different sizes at once, an
                    experiment). Only on their yes, each time; ``slice_model`` says what follows.
                soft_nozzle_confirmed: When submitting: the owner has said to
                    print anyway a plate refused with ``ABRASIVE_ON_SOFT_NOZZLE``
                    (an abrasive filament through a nozzle on record that is
                    not wear-resistant).  Every queued plate carries it.  Only
                    on their word, never on your own judgement.
                filament_map: When submitting, for printers with more than one
                    nozzle: the nozzle (1 for the first) each filament prints
                    from, one number per filament.  Every queued plate is
                    sliced with it.
                keep_record: ``False`` only when the person asks for these prints
                    not to be kept ("print this privately", "don't keep a record of
                    this"); never suggest it.  Kiln then keeps nothing of them, or of
                    the plan, once they end.  Read with ``submit``.  Omit otherwise.
                speed_by_height: When submitting: speeds for height ranges of the part,
                    given once for the whole run, as ``slice_model`` takes them -- the
                    person's own ranges, applied as given on every printer, or ``"kiln"``
                    for Kiln to choose each printer's own.  Each queued job keeps what its
                    slice made of every range under ``speed_by_height``.  A printer whose
                    slice cannot use the wish is not printed, and its job says why under
                    ``speed_by_height_refused``; the other printers go on.
                slicer: The slicer the person named for this run, by name (``"Bambu Studio"``).  Left out,
                    their default.  The plan keeps it for its plates; name another when submitting to
                    change it.
            """
            import os

            import kiln.server as _srv

            if err := _srv._check_auth("queue"):
                return err
            from kiln.job_splitter import plan_slicer

            slicer, gone = _srv._resolve_slicer(slicer or (plan_slicer(plan_id) if submit else None))
            if gone:
                return gone
            if isinstance(copies, bool) or not isinstance(copies, int) or copies < 1:
                return _srv._error_dict("copies must be a whole number of at least 1", code="VALIDATION_ERROR")
            if share not in ("soonest", "even"):
                return _srv._error_dict('share must be "soonest" or "even"', code="VALIDATION_ERROR")
            if not os.path.isfile(file_path):
                return _srv._error_dict(
                    f"There is no part at {file_path}. Check the path; nothing was planned or queued.",
                    code="FILE_NOT_FOUND",
                )
            if submit:
                if not plan_id:
                    return _srv._error_dict("To submit, pass the `plan_id` the plan gave you.", code="VALIDATION_ERROR")
                if block := _srv._preview_gate_error(
                    "plan_multi_copy_split", file_path, preview_token,
                    copies=_srv._copies_asked("plan_multi_copy_split", {"plan_id": plan_id, "submit": True}),
                ):
                    return block
                from kiln.slicer import owner_asks

                asks = owner_asks(soft_nozzle_confirmed, filament_map, mixed_nozzle_experiment)
                return _submit_fill(
                    file_path, plan_id, asks=asks, keep_record=keep_record, speed_by_height=speed_by_height,
                    slicer=slicer,
                )
            try:
                return _plan_fill(
                    file_path, copies, material, quality=quality, priority=priority, share=share, slicer=slicer,
                )
            except Exception as exc:
                _logger.exception("Unexpected error in plan_multi_copy_split")
                return _srv._error_dict(f"Kiln couldn't plan the copies: {_plain_words.said(exc)}.", code="INTERNAL_ERROR")

        @mcp.tool(annotations=read_only("Plan an assembly split"))
        def plan_assembly_split(
            file_paths: list[str],
            material: str = "",
        ) -> dict:
            """Split a multi-file assembly across printers.

            Assigns each file in a multi-part assembly to a different
            printer for parallel printing.

            Args:
                file_paths: List of file paths in the assembly.
                material: The plastic the parts print in. Name it: called without one, Kiln asks which and works nothing out.
            """
            import kiln.server as _srv
            from kiln.job_splitter import plan_assembly_split as _plan

            if err := _srv._check_auth("queue"):
                return err
            from kiln.named_plastic import ask_when_unnamed

            if ask := ask_when_unnamed(material):
                return ask
            if not file_paths:
                return _srv._error_dict(
                    "`file_paths` can't be empty.",
                    code="VALIDATION_ERROR",
                )
            try:
                plan = _plan(file_paths, material=material)
                return {
                    "success": True,
                    "plan": plan.to_dict(),
                    "message": (
                        f"Split {len(file_paths)} parts across {plan.total_printers} printers. "
                        f"Time savings: {plan.time_savings_percentage:.0f}%."
                    ),
                }
            except Exception as exc:
                _logger.exception("Unexpected error in plan_assembly_split")
                return _srv._error_dict(
                    f"Kiln couldn't plan the split: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        @mcp.tool(annotations=read_only("Split plan status"))
        def split_plan_status(plan_id: str) -> dict:
            """Check the progress of a split plan.

            Args:
                plan_id: The plan ID returned by submitting a split plan.
            """
            import kiln.server as _srv
            from kiln.job_splitter import fill_progress, get_split_progress

            if err := _srv._check_auth("read"):
                return err
            try:
                run = fill_progress(plan_id)
                if run is not None:
                    return {"success": True, "progress": run, "message": _fill_progress_sentence(run)}
                progress = get_split_progress(plan_id)
                return {
                    "success": True,
                    "progress": progress.to_dict(),
                    "message": (
                        f"Plan {plan_id}: {progress.completed_parts}/{progress.total_parts} "
                        f"completed ({progress.overall_progress:.0%})."
                    ),
                }
            except Exception as exc:
                _logger.exception("Unexpected error in split_plan_status")
                return _srv._error_dict(
                    f"Kiln couldn't check the split's progress: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        @mcp.tool(annotations=destructive("Cancel a split plan"))
        def cancel_split_plan(plan_id: str) -> dict:
            """Cancel all pending/in-progress parts of a split plan.

            Args:
                plan_id: The plan ID to cancel.
            """
            import kiln.server as _srv
            from kiln.job_splitter import cancel_split_plan as _cancel

            if err := _srv._check_auth("queue"):
                return err
            try:
                result = _cancel(plan_id)
                return result
            except Exception as exc:
                _logger.exception("Unexpected error in cancel_split_plan")
                return _srv._error_dict(
                    f"Kiln couldn't cancel the split plan: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        # ---------------------------------------------------------------
        # Generation Feedback Tools
        # ---------------------------------------------------------------

        @mcp.tool(annotations=read_only("Analyze generation feedback"))
        def analyze_generation_feedback(
            file_path: str,
            original_prompt: str,
            failure_mode: str | None = None,
            max_overhang_angle: float | None = None,
            min_wall_thickness: float | None = None,
            has_bridges: bool = False,
            has_floating_parts: bool = False,
            non_manifold: bool = False,
            material: str = "",
            printer_id: str = "",
        ) -> dict:
            """Analyze a generated model and get feedback for improvement.

            Returns feedback with specific constraints to add to the
            generation prompt to fix identified issues.

            Args:
                file_path: Path to the generated model file.  A file that
                    is not there is refused with ``FILE_NOT_FOUND``.
                original_prompt: The original generation prompt.
                failure_mode: Optional failure mode if the model was printed
                    and failed (e.g. ``"adhesion"``, ``"spaghetti"``).
                max_overhang_angle: Maximum overhang angle in degrees.
                min_wall_thickness: Minimum wall thickness in mm.
                has_bridges: Whether the model has bridge features.
                has_floating_parts: Whether the model has disconnected parts.
                non_manifold: Whether the mesh is non-manifold.
                material: The filament it will print in, when known, for
                    whether it stays put on the plate.
                printer_id: The printer it will print on, when known, for
                    the same.
            """
            import kiln.server as _srv
            from kiln.generation_feedback import analyze_for_feedback

            if err := _srv._check_auth("read"):
                return err
            if missing := _missing_model_file(file_path):
                return _srv._error_dict(missing, code="FILE_NOT_FOUND")
            try:
                printability_report: dict[str, Any] = {}
                if max_overhang_angle is not None:
                    printability_report["max_overhang_angle"] = max_overhang_angle
                if min_wall_thickness is not None:
                    printability_report["min_wall_thickness"] = min_wall_thickness
                if has_bridges:
                    printability_report["has_bridges"] = True
                if has_floating_parts:
                    printability_report["has_floating_parts"] = True
                if non_manifold:
                    printability_report["non_manifold"] = True

                feedback = analyze_for_feedback(
                    file_path,
                    original_prompt=original_prompt,
                    failure_mode=failure_mode,
                    printability_report=printability_report if printability_report else None,
                )

                # Structural analysis: geometry that will snap, crack or
                # topple comes back as constraints.  A file whose size
                # puts its units in question has none judged, and the
                # reply opens with that question; a file no shape could
                # be read from is said to be unchecked.
                shape_fb, units_question, not_checked = _shape_feedback(
                    file_path, original_prompt, material, printer_id,
                )
                feedback.extend(shape_fb)

                if feedback:
                    found = f"Found {len(feedback)} feedback items."
                else:
                    found = "" if units_question or not_checked else "No issues detected."
                return {
                    "success": True,
                    "feedback": [f.to_dict() for f in feedback],
                    "feedback_count": len(feedback),
                    "message": "  ".join(part for part in (units_question, not_checked, found) if part),
                }
            except Exception as exc:
                _logger.exception("Unexpected error in analyze_generation_feedback")
                return _srv._error_dict(
                    f"Kiln couldn't analyze the feedback: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        @mcp.tool(annotations=read_only("Improve a generation prompt"))
        def improve_generation_prompt(
            original_prompt: str,
            failure_mode: str | None = None,
            max_overhang_angle: float | None = None,
            min_wall_thickness: float | None = None,
            has_bridges: bool = False,
            iteration: int = 1,
            file_path: str | None = None,
            enforce_sanity: bool = True,
            material: str = "",
            printer_id: str = "",
        ) -> dict:
            """Generate an improved prompt from feedback.

            Adds physical constraints to the original prompt to address
            printability and structural issues, without modifying the
            creative intent.

            The improved prompt is run through a three-check sanity gate
            (no contradictions, fits the provider budget, ≥70% original-token overlap so intent
            is preserved).  When ``enforce_sanity=True`` (default) and
            the gate fails, this tool refuses with
            ``code="SANITY_GATE_FAILED"`` and returns the failure list
            instead of a contradictory prompt.  Callers that genuinely
            want the failed prompt — for inspection, repair, or model
            self-correction — set ``enforce_sanity=False`` and read
            ``improved_prompt.sanity`` from the response.

            Args:
                original_prompt: The original generation prompt.
                failure_mode: Optional failure mode if the model was printed
                    and failed (e.g. ``"adhesion"``, ``"spaghetti"``).
                max_overhang_angle: Maximum overhang angle detected.
                min_wall_thickness: Minimum wall thickness detected.
                has_bridges: Whether bridges were detected.
                iteration: Which retry iteration this is.
                file_path: Optional path to the STL file for structural
                    analysis.  When provided, the tool also analyzes
                    structural risks and folds them into the improved
                    prompt.  A file that is not there is refused with
                    ``FILE_NOT_FOUND``.
                enforce_sanity: When True (default), refuse the
                    response if the prompt sanity gate fails.  Pass
                    False to receive a contradictory prompt anyway —
                    useful when the agent intends to repair it before
                    sending to the generator.
                material: The filament it will print in, when known, for
                    whether it stays put on the plate.
                printer_id: The printer it will print on, when known, for
                    the same.
            """
            import kiln.server as _srv
            from kiln.generation_feedback import (
                analyze_for_feedback,
                generate_improved_prompt,
            )

            if err := _srv._check_auth("read"):
                return err
            if file_path and (missing := _missing_model_file(file_path)):
                return _srv._error_dict(missing, code="FILE_NOT_FOUND")
            try:
                printability_report: dict[str, Any] = {}
                if max_overhang_angle is not None:
                    printability_report["max_overhang_angle"] = max_overhang_angle
                if min_wall_thickness is not None:
                    printability_report["min_wall_thickness"] = min_wall_thickness
                if has_bridges:
                    printability_report["has_bridges"] = True

                feedback = analyze_for_feedback(
                    file_path or "",
                    original_prompt=original_prompt,
                    failure_mode=failure_mode,
                    printability_report=printability_report if printability_report else None,
                )

                # Structural feedback from mesh geometry: none for a file
                # whose size puts its units in question, which the reply
                # says first, and none for a file no shape could be read
                # from, which the reply says was not checked.
                units_question = not_checked = ""
                if file_path:
                    shape_fb, units_question, not_checked = _shape_feedback(
                        file_path, original_prompt, material, printer_id,
                    )
                    feedback.extend(shape_fb)

                improved = generate_improved_prompt(
                    original_prompt,
                    feedback,
                    iteration=iteration,
                )

                # Sanity gate: refuse contradictory / over-budget /
                # intent-drifted prompts before they reach the generator.
                # The agent gets the failure list and the would-be
                # prompt so it can pick a repair strategy (drop a
                # constraint, raise the budget, regenerate the original
                # request).
                if (
                    enforce_sanity
                    and improved.sanity is not None
                    and not improved.sanity.passed
                ):
                    err = _srv._error_dict(
                        f"The prompt contradicts itself in "
                        f"{len(improved.sanity.failures)} place(s), so Kiln "
                        "won't send it to the generator. Pass "
                        "`enforce_sanity=False` to get the prompt anyway.",
                        code="SANITY_GATE_FAILED",
                    )
                    err["sanity"] = improved.sanity.to_dict()
                    err["improved_prompt"] = improved.to_dict()
                    return err

                return {
                    "success": True,
                    "improved_prompt": improved.to_dict(),
                    "message": "  ".join(
                        part for part in (
                            units_question,
                            not_checked,
                            f"Improved prompt with {len(improved.constraints_added)} constraints "
                            f"(iteration {iteration}).",
                        ) if part
                    ),
                }
            except Exception as exc:
                _logger.exception("Unexpected error in improve_generation_prompt")
                return _srv._error_dict(
                    f"Kiln couldn't improve the prompt: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        @mcp.tool(annotations=read_only("Generation feedback status"))
        def generation_feedback_loop_status(model_id: str) -> dict:
            """Check the status of a generation feedback loop.

            Args:
                model_id: The model ID of the feedback loop.
            """
            import kiln.server as _srv
            from kiln.generation_feedback import get_feedback_loop

            if err := _srv._check_auth("read"):
                return err
            try:
                loop = get_feedback_loop(model_id)
                if loop is None:
                    return _srv._error_dict(
                        f"No feedback loop found for model {model_id!r}",
                        code="NOT_FOUND",
                    )
                return {
                    "success": True,
                    "feedback_loop": loop.to_dict(),
                    "message": (
                        f"Feedback loop for {model_id}: "
                        f"iteration {loop.current_iteration}, "
                        f"{'resolved' if loop.resolved else 'in progress'}."
                    ),
                }
            except Exception as exc:
                _logger.exception("Unexpected error in generation_feedback_loop_status")
                return _srv._error_dict(
                    f"Kiln couldn't check the feedback loop: {_plain_words.said(exc)}.",
                    code="INTERNAL_ERROR",
                )

        # ---------------------------------------------------------------
        # AI-Driven Failure Recovery Tools
        # ---------------------------------------------------------------

        @mcp.tool(annotations=destructive("Detect a print failure"))
        def detect_print_failure(
            printer_name: str,
            telemetry: dict[str, Any],
            telemetry_history: list[dict[str, Any]] | None = None,
            job_info: dict[str, Any] | None = None,
        ) -> dict:
            """Analyze printer telemetry to detect and classify a print failure.

            Examines current telemetry data and optional historical snapshots
            to identify failure conditions such as thermal runaway, layer shift,
            filament runout, adhesion loss, nozzle clogs, and more.

            The readings passed here are judged, not announced: a failure
            found in them is kept (for ``plan_failure_recovery``) and marked
            ``readings_from: "caller"``, but no failure alert goes out and the
            printer's own print watchdog keeps running.  Only readings Kiln
            takes off the printer itself, while it watches a print, announce
            a failure.

            Args:
                printer_name: Identifier of the printer to analyze.
                telemetry: Current telemetry snapshot with keys like
                    ``hotend_temp``, ``bed_temp``, ``connected``,
                    ``filament_detected``, etc.
                telemetry_history: Optional list of recent telemetry snapshots
                    for trend analysis (newest last).
                job_info: Optional current job metadata with keys like
                    ``file_name``, ``layer``, ``total_layers``, ``z_mm``.

            Returns a failure report dict if a failure is detected, or a
            success dict with ``failure_detected: False`` if no failure found.
            """
            import kiln.server as _srv
            from kiln.print_recovery import get_recovery_engine

            if err := _srv._check_auth("read"):
                return err
            try:
                engine = get_recovery_engine()
                # The readings are the caller's, so the engine judges them
                # and announces nothing (read_from_printer stays False).
                report = engine.detect_failure(
                    printer_name=printer_name,
                    telemetry=telemetry,
                    telemetry_history=telemetry_history,
                    job_info=job_info,
                )
                if report is None:
                    return {
                        "success": True,
                        "failure_detected": False,
                        "message": "No failure detected in telemetry data.",
                    }
                return {
                    "success": True,
                    "failure_detected": True,
                    "failure": report.to_dict(),
                    "message": (
                        "These readings came from you, not from the printer, "
                        "so no failure alert went out and the printer's print "
                        "watchdog keeps running."
                    ),
                }
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="VALIDATION_ERROR")
            except Exception as exc:
                _logger.exception("Unexpected error in detect_print_failure")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=read_only("Plan failure recovery"))
        def plan_failure_recovery(
            failure_id: str,
            printer_capabilities: dict[str, Any] | None = None,
            safety_profile: dict[str, Any] | None = None,
            part_attached: bool | None = None,
            try_untested_resume: bool = False,
        ) -> dict:
            """Generate a recovery plan for a previously detected failure.

            Uses the failure ID from a prior ``detect_print_failure`` call
            to look up the failure report and generate an appropriate recovery
            strategy with preparation steps, parameter adjustments, and risk
            assessment.

            **Which recovery tool to use:**

            - Have a printer_name + job_id from a failed print? → ``plan_print_recovery``
            - Have a failure_id from ``detect_print_failure``? → ``plan_failure_recovery`` (this tool)

            With kiln-pro installed the answer can also carry
            ``nozzle_wear_hypothesis`` (Kiln Pro), or below Pro
            ``nozzle_wear_hypothesis_gated``, as for
            ``analyze_print_failure_smart``.

            Picking the print back up where it stopped is offered only on a
            printer model a Kiln-built resume has been shown to work on, and
            only when the half-printed part is still on the plate; otherwise
            the plan is the next safe move and ``plan.not_offered`` says why
            and what to answer.

            Args:
                failure_id: The failure_id from a detect_print_failure result.
                printer_capabilities: Accepted for compatibility and ignored;
                    the plan is built from the failure record and the
                    printer's own recorded capabilities.
                safety_profile: Accepted for compatibility and ignored; the
                    plan reads the printer's own safety profile.
                part_attached: Your word on whether the half-printed part is
                    still stuck to the plate (true / false).  Left out, the
                    plan asks once before it offers a resume.
                try_untested_resume: Opt this printer in to a resume Kiln has
                    not yet seen work on its model; Kiln learns from how it goes.
            """
            import kiln.server as _srv
            from kiln.print_recovery import get_recovery_engine

            if err := _srv._check_auth("read"):
                return err
            try:
                engine = get_recovery_engine()
                failure = None
                for report in engine.get_failure_history(limit=500):
                    if report.failure_id == failure_id:
                        failure = report
                        break
                if failure is None:
                    return _srv._error_dict(
                        f"Failure report not found: {failure_id!r}",
                        code="NOT_FOUND",
                    )
                plan = engine.plan_recovery(
                    failure,
                    part_attached=part_attached,
                    try_untested_resume=try_untested_resume,
                    printer_capabilities=printer_capabilities,
                    safety_profile=safety_profile,
                )
                response: dict[str, Any] = {"success": True, "plan": plan.to_dict()}

                # Nozzle-wear contributing factor, decided and worded by
                # kiln-pro exactly as in analyze_print_failure_smart; this
                # door merges what comes back.  Best-effort: a fault there
                # never costs the plan above.
                try:
                    from kiln_pro.recovery.nozzle_wear_hypothesis import (
                        wear_hypothesis_fields,
                    )

                    # ``FailureReport`` carries the failure context as
                    # ``probable_cause`` plus an ``evidence`` list.
                    # Stitch both into one string the classifier can
                    # scan for keyword cues.
                    failure_text = " ".join(
                        [
                            getattr(failure, "probable_cause", "") or "",
                            *(getattr(failure, "evidence", []) or []),
                        ]
                    )
                    response.update(
                        wear_hypothesis_fields(
                            printer_id=failure.printer_name,
                            drift_kind=_classify_drift_kind_from_failure(
                                failure_message=failure_text,
                                analysis=failure,
                            ),
                        )
                    )
                except ImportError:
                    pass  # a plain install: no kiln-pro, nothing to merge
                except Exception as exc:
                    _logger.debug(
                        "nozzle_wear_hypothesis failed (non-fatal): %s", exc,
                    )

                return response
            except Exception as exc:
                _logger.exception("Unexpected error in plan_failure_recovery")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=destructive("Start a print recovery"))
        def start_print_recovery(
            plan_id: str,
            failure_id: str,
            part_attached: bool | None = None,
            try_untested_resume: bool = False,
        ) -> dict:
            """Begin executing a recovery plan.

            Creates a recovery session that tracks the recovery lifecycle.

            Args:
                plan_id: The plan_id from a plan_failure_recovery result.
                failure_id: The failure_id this recovery addresses.
                part_attached: The same answer given to plan_failure_recovery,
                    so the session runs the plan that was approved.
                try_untested_resume: The same answer given to
                    plan_failure_recovery.
            """
            import kiln.server as _srv
            from kiln.print_recovery import get_recovery_engine

            if err := _srv._check_auth("queue"):
                return err
            try:
                engine = get_recovery_engine()
                failure = None
                for report in engine.get_failure_history(limit=500):
                    if report.failure_id == failure_id:
                        failure = report
                        break
                if failure is None:
                    return _srv._error_dict(
                        f"Failure report not found: {failure_id!r}",
                        code="NOT_FOUND",
                    )
                plan = engine.plan_recovery(
                    failure, part_attached=part_attached, try_untested_resume=try_untested_resume,
                )
                plan.plan_id = plan_id
                # Best-effort PROVEN park route for aborts.  Every fact is
                # asked, none assumed: home position from the machine's own
                # config, occupancy from the job's own gcode.  Any missing
                # fact -> no park (the abort stays at the homing
                # position) — never a guessed move.
                park_route = None
                try:
                    from kiln.print_recovery import RecoveryStrategy
                    from kiln.printer_model_resolver import (
                        resolve_printer_model_for,
                    )
                    from kiln.printers.safe_motion import (
                        bed_rect_from_config,
                        home_xy_from_config,
                        occupied_regions_for_job,
                        plan_live_park,
                    )

                    if (
                        plan.strategy == RecoveryStrategy.SAFE_ABORT
                        and failure.gcode_path
                    ):
                        adapter = _srv._get_registry().get(failure.printer_name)
                        config = (
                            adapter.get_printer_config()
                            if hasattr(adapter, "get_printer_config")
                            else None
                        )
                        park_route = plan_live_park(
                            resolve_printer_model_for(failure.printer_name),
                            home_xy_from_config(config),
                            occupied_regions_for_job(failure.gcode_path),
                            bed_rect=bed_rect_from_config(config),
                        )
                except Exception:
                    _logger.debug(
                        "park-route planning skipped (non-fatal)", exc_info=True
                    )
                    park_route = None
                session = engine.start_recovery(
                    plan, failure, park_route=park_route
                )
                response = {
                    "success": True,
                    "session": session.to_dict(),
                    "message": f"Recovery session {session.session_id} started.",
                }
                # Attach a quick inspection bundle so the user sees the
                # mesh being recovered.  Recovery is a stressful moment;
                # visual reassurance that we're recovering the right
                # design matters.  Helper is failure-closed: render
                # failure decorates the response but cannot disrupt the
                # recovery state-machine setup.  Free-tier installs
                # (no kiln-pro) fall through unchanged.
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(response, level="quick")
                except ImportError:
                    return response
            except Exception as exc:
                _logger.exception("Unexpected error in start_print_recovery")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=destructive("Confirm a print recovery"))
        def confirm_print_recovery(session_id: str) -> dict:
            """Confirm that a recovery plan should proceed.

            For plans requiring human confirmation, transitions from
            ``awaiting_confirmation`` to ``executing``.

            Args:
                session_id: The session_id to confirm.
            """
            import kiln.server as _srv
            from kiln.print_recovery import get_recovery_engine

            if err := _srv._check_auth("queue"):
                return err
            try:
                engine = get_recovery_engine()
                session = engine.confirm_recovery(session_id)
                return {
                    "success": True,
                    "session": session.to_dict(),
                    "message": f"Recovery session {session_id} confirmed.",
                }
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_STATE")
            except Exception as exc:
                _logger.exception("Unexpected error in confirm_print_recovery")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=destructive("Cancel a print recovery"))
        def cancel_print_recovery(session_id: str, reason: str = "") -> dict:
            """Cancel an active recovery session.

            Args:
                session_id: The session_id to cancel.
                reason: Optional reason for the cancellation.
            """
            import kiln.server as _srv
            from kiln.print_recovery import get_recovery_engine

            if err := _srv._check_auth("queue"):
                return err
            try:
                engine = get_recovery_engine()
                session = engine.cancel_recovery(session_id, reason=reason)
                return {
                    "success": True,
                    "session": session.to_dict(),
                    "message": f"Recovery session {session_id} cancelled.",
                }
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_STATE")
            except Exception as exc:
                _logger.exception("Unexpected error in cancel_print_recovery")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=read_only("Recovery session status"))
        def get_recovery_session_status(session_id: str) -> dict:
            """Get the current status of a recovery session.

            Args:
                session_id: The session_id to query.
            """
            import kiln.server as _srv
            from kiln.print_recovery import get_recovery_engine

            if err := _srv._check_auth("read"):
                return err
            try:
                engine = get_recovery_engine()
                session = engine.get_session(session_id)
                if session is None:
                    return _srv._error_dict(
                        f"Recovery session not found: {session_id!r}",
                        code="NOT_FOUND",
                    )
                return {"success": True, "session": session.to_dict()}
            except Exception as exc:
                _logger.exception("Unexpected error in get_recovery_session_status")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=read_only("Recovery G-code steps"))
        def get_recovery_gcode_steps(session_id: str) -> dict:
            """Get the G-code/commands for executing a recovery.

            Args:
                session_id: The session_id to get steps for.
            """
            import kiln.server as _srv
            from kiln.print_recovery import get_recovery_engine

            if err := _srv._check_auth("read"):
                return err
            try:
                engine = get_recovery_engine()
                steps = engine.get_recovery_steps(session_id)
                return {"success": True, "steps": steps, "count": len(steps)}
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="NOT_FOUND")
            except Exception as exc:
                _logger.exception("Unexpected error in get_recovery_gcode_steps")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=creates("Record a recovery check"))
        def record_recovery_check(
            session_id: str,
            passed: bool,
            notes: str = "",
        ) -> dict:
            """Record a post-recovery monitoring check result.

            After recovery execution, monitoring checks verify the print
            is proceeding correctly.

            Args:
                session_id: The session_id being monitored.
                passed: Whether this monitoring check passed.
                notes: Optional notes about the check result.
            """
            import kiln.server as _srv
            from kiln.print_recovery import get_recovery_engine

            if err := _srv._check_auth("queue"):
                return err
            try:
                engine = get_recovery_engine()
                session = engine.record_monitoring_check(
                    session_id, passed=passed, notes=notes
                )
                return {
                    "success": True,
                    "session": session.to_dict(),
                    "monitoring_checks": session.monitoring_checks,
                    "monitoring_passed": session.monitoring_passed,
                }
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_STATE")
            except Exception as exc:
                _logger.exception("Unexpected error in record_recovery_check")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=destructive("Complete a print recovery"))
        def complete_print_recovery(
            session_id: str,
            success: bool,
            notes: str = "",
            alternative_printers: list[dict] | None = None,
            completion_pct_at_failure: float = 0.0,
        ) -> dict:
            """Mark a recovery session as completed.

            On failure (success=False) with ``alternative_printers`` and
            kiln-pro installed, the answer can carry a
            ``reroute_recommendation``: whether the failed job should
            move to one of those printers, and which.  Choosing between
            printers is Kiln Business; below
            it the answer says so once in ``reroute_recommendation_gated``.
            A failure that needs hands-on inspection of the printer is
            held where it is, in ``reroute_recommendation``, at every
            tier.  Recommendation only; the agent runs any move itself
            via ``submit_job`` / ``start_print``.

            Args:
                session_id: The session_id to complete.
                success: Whether the recovery was ultimately successful.
                notes: Final notes about the recovery outcome.
                alternative_printers: Optional other printers the job
                    could move to (each with ``printer_id`` plus optional
                    ``is_idle``, ``supported_materials``,
                    ``build_volume_mm``, ``success_rate``).  Read only
                    when ``success=False``.  Single-printer setups can
                    omit this.
                completion_pct_at_failure: How far the failed print got
                    (0.0–1.0); the recommendation weighs it.  Defaults
                    to 0.
            """
            import kiln.server as _srv
            from kiln.print_recovery import (
                MonitoringThresholdNotMet,
                get_recovery_engine,
            )

            if err := _srv._check_auth("queue"):
                return err
            try:
                engine = get_recovery_engine()
                session = engine.complete_recovery(
                    session_id, success=success, notes=notes
                )
                outcome = "completed successfully" if success else "failed"

                # Pro-tier: record the outcome and the plan's
                # parameter_adjustments (as fix_applied) to kiln-pro's store
                # for get_recovery_recommendations.  Best-effort — failures
                # here must not break the public recovery flow.
                pro_outcome: dict | None = None
                try:
                    from kiln_pro.bridge import pro_features

                    if pro_features is not None and pro_features.recovery is not None:
                        from kiln_pro.recovery.outcome_learning import record_outcome

                        plan = session.plan
                        failure = session.failure
                        # Compose fix_applied from the plan's
                        # parameter_adjustments for kiln-pro's store.
                        fix_applied: dict | None = None
                        if plan is not None and getattr(
                            plan, "parameter_adjustments", None,
                        ):
                            fix_applied = dict(plan.parameter_adjustments)
                        pro_outcome = record_outcome(
                            failure_type=failure.failure_type.value if failure else "unknown",
                            strategy=plan.strategy.value if plan else "unknown",
                            success=success,
                            printer_name=failure.printer_name if failure else None,
                            material_type=failure.material_type if failure else None,
                            notes=notes,
                            session_id=session_id,
                            fix_applied=fix_applied,
                        )
                except ImportError:
                    pass  # kiln-pro not installed — free tier
                except Exception as exc:
                    _logger.debug(
                        "kiln-pro outcome recording failed (non-fatal): %s", exc,
                    )

                # Whether the failed job should move to another printer —
                # only when the recovery FAILED and the caller listed some.
                # kiln-pro decides, by the caller's tier, what rides on this
                # answer: the recommendation, a hold on a safety-critical
                # failure, or one line saying what it would add; this door
                # only merges what comes back.  Recommendation only; never
                # moves anything.  Best-effort: a fault there never costs
                # the completion.
                reroute_fields: dict = {}
                failure = session.failure
                if not success and alternative_printers and failure is not None:
                    try:
                        from kiln_pro.recovery.failure_rerouter import (
                            reroute_fields_for_failure,
                        )

                        reroute_fields = reroute_fields_for_failure(
                            original_printer_id=failure.printer_name,
                            original_job_id=failure.failure_id,
                            failure_type=failure.failure_type.value,
                            completion_pct=completion_pct_at_failure,
                            alternative_printers=alternative_printers,
                            material=failure.material_type,
                        )
                    except ImportError:
                        pass  # a plain install: no kiln-pro, nothing to merge
                    except Exception as exc:
                        _logger.debug(
                            "kiln-pro reroute evaluation failed (non-fatal): %s",
                            exc,
                        )

                response: dict = {
                    "success": True,
                    "session": session.to_dict(),
                    "message": f"Recovery session {session_id} {outcome}.",
                }
                if pro_outcome is not None:
                    response["pro_outcome_recorded"] = True
                response.update(reroute_fields)
                # Attach a quick inspection bundle so the user sees the
                # mesh that just finished its recovery cycle.  Closes the
                # recovery experience with visual confirmation.  Helper
                # is failure-closed: render failure decorates the
                # response but cannot disrupt the recovery completion.
                try:
                    from kiln_pro.plugins.git_render_tools import (
                        attach_inspect_bundle,
                    )

                    return attach_inspect_bundle(response, level="quick")
                except ImportError:
                    return response
            except MonitoringThresholdNotMet as exc:
                # The structured error includes the deficit
                # so the orchestrator/UI can prompt for additional checks.
                err = _srv._error_dict(_plain_words.sentence(exc), code=exc.to_dict()["code"])
                err.update(exc.to_dict())
                return err
            except ValueError as exc:
                return _srv._error_dict(_plain_words.sentence(exc), code="INVALID_STATE")
            except Exception as exc:
                _logger.exception("Unexpected error in complete_print_recovery")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        @mcp.tool(annotations=read_only("Recovery statistics"))
        def get_recovery_statistics() -> dict:
            """Get historical recovery success rates and failure distribution.

            Returns aggregate statistics about all recovery attempts including
            success rates per strategy, failure type distribution, and active
            session counts.
            """
            import kiln.server as _srv
            from kiln.print_recovery import get_recovery_engine

            if err := _srv._check_auth("read"):
                return err
            try:
                engine = get_recovery_engine()
                stats = engine.get_recovery_statistics()
                return {"success": True, "statistics": stats}
            except Exception as exc:
                _logger.exception("Unexpected error in get_recovery_statistics")
                return _srv._error_dict(
                    _plain_words.sentence(exc), code="INTERNAL_ERROR"
                )

        _logger.debug("Registered recovery, splitting, feedback, and AI recovery tools")


plugin = _RecoveryToolsPlugin()
