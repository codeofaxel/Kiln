"""Learning and agent memory tools plugin.

Extracts cross-printer learning and persistent agent memory tools from
server.py into a focused plugin module.  These tools enable agents to
record print outcomes, query learning insights, get printer suggestions,
recommend settings, and persist notes across sessions.

Auto-discovered by :func:`~kiln.plugin_loader.register_all_plugins` —
no manual imports needed.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from typing import Any

from kiln import plain_words as _plain_words
from kiln.failure_vocabulary import (
    AUTO_CLASSIFY_MIN_CONFIDENCE as _AUTO_CLASSIFY_MIN_CONFIDENCE,
)
from kiln.failure_vocabulary import (
    CAUSES_A_GUESS_NEVER_NAMES as _CAUSES_A_GUESS_NEVER_NAMES,
)
from kiln.failure_vocabulary import (
    VALID_FAILURE_MODES as _VALID_FAILURE_MODES,
)
from kiln.failure_vocabulary import (
    to_canonical as _to_canonical_failure_mode,
)
from kiln.tool_annotations import destructive, read_only

_logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants — validation sets and safety limits
# ---------------------------------------------------------------------------

_VALID_OUTCOMES = frozenset({"success", "failed", "partial", "cancelled"})
_VALID_QUALITY_GRADES = frozenset({"excellent", "good", "acceptable", "poor"})


def _machine_identity(printer_name: str | None) -> dict[str, Any]:
    """Fingerprint and model of the registered printer under *printer_name*.

    Best-effort and read-only: an unregistered name, or an adapter with no
    serial and no address, contributes nothing rather than a guess.
    """
    if not printer_name or printer_name == "unknown":
        return {}
    try:
        import kiln.server as _srv
        from kiln.registry import machine_fingerprint

        adapter = _srv._get_registry().get(printer_name)
    except Exception:  # noqa: BLE001 -- a record never fails on identity
        return {}
    out: dict[str, Any] = {}
    try:
        fp = machine_fingerprint(adapter)
        if fp and ":object:" not in fp:
            out["machine_fingerprint"] = fp
    except Exception:  # noqa: BLE001
        pass
    try:
        declared = adapter.declared_printer_model()
        if declared:
            out["printer_model"] = str(declared)
    except Exception:  # noqa: BLE001
        pass
    return out


def _valid_determined_by() -> frozenset[str]:
    # Read from the store, never copied, so the door and the store accept
    # the same values.
    from kiln.persistence import KilnDB

    return KilnDB.VALID_DETERMINED_BY

# Hard safety limits — recorded settings cannot exceed these.
# Prevents malicious agents from poisoning the learning database
# with dangerous temperature data that could damage printers.
_MAX_SAFE_TOOL_TEMP: float = 320.0  # Above this, even high-temp materials are dangerous
_MAX_SAFE_BED_TEMP: float = 140.0
_MAX_SAFE_SPEED: float = 500.0  # mm/s — beyond any consumer printer

_LEARNING_SAFETY_NOTICE = (
    "These insights are advisory only. They do NOT override safety limits. "
    "Always run preflight checks before starting a print. Temperature and "
    "G-code safety enforcement applies regardless of learning data."
)


# ---------------------------------------------------------------------------
# Standalone functions — importable for direct calls and testing.
#
# Each function reads _check_auth, _error_dict, etc. from kiln.server at
# call time (via module attribute access) so that monkeypatching works in
# tests.
# ---------------------------------------------------------------------------


def _auto_classify_failure(
    job_id: str | None,
    printer_name: str | None,
) -> dict[str, Any] | None:
    """Run the failure classifier and translate its output for storage.

    Returns a dict describing the classification (always safe to echo to
    the caller), or ``None`` when the classifier cannot be reached.  The
    ``stored`` flag tells the caller whether the classification was
    confident enough to become the row's ``failure_mode``.

    Separated from ``record_print_outcome`` so the logic has a single
    testable entry point and so the caller still writes the outcome row
    when classification fails — never lets auto-classify break the
    primitive.
    """
    try:
        from kiln.failure_recovery import classify_failure
    except Exception:
        _logger.debug("Failure classifier unavailable", exc_info=True)
        return None

    try:
        # The classification alone: no recovery plan is wanted here, so none
        # is asked for.
        classification = classify_failure(job_id=job_id, printer_name=printer_name)
    except Exception:
        _logger.debug("Failure classifier raised", exc_info=True)
        return None

    raw_type = classification.failure_type.value
    canonical = _to_canonical_failure_mode(raw_type)
    stored = (
        canonical is not None
        and canonical not in _CAUSES_A_GUESS_NEVER_NAMES
        and classification.confidence >= _AUTO_CLASSIFY_MIN_CONFIDENCE
    )
    return {
        "failure_type": raw_type,
        "db_mode": canonical or raw_type,  # echo something even on untranslatable
        "confidence": round(classification.confidence, 3),
        "evidence": list(classification.evidence),
        "stored": stored,
        "min_confidence": _AUTO_CLASSIFY_MIN_CONFIDENCE,
    }


def _material_from_job(job_record: dict[str, Any] | None, job_id: str) -> str | None:
    """Material this job DECLARED, from the job's own records.

    Two stores, both recorded when the print was set up, both about this
    exact job: the print-history row (its ``material_type`` column, then its
    ``metadata`` payload) and the queue job's metadata, which is where a
    submitted job carries the material the scheduler routed it on.

    Returns ``None`` when no store names one — never a placeholder.
    """
    def named(value: Any) -> str | None:
        text = str(value or "").strip()
        # "unknown" is a placeholder some producers write instead of leaving
        # the field empty; it names nothing, so it is an absence here too.
        return text if text and text.lower() != "unknown" else None

    if job_record:
        metadata = job_record.get("metadata")
        for candidate in (
            job_record.get("material_type"),
            metadata.get("material_type") if isinstance(metadata, dict) else None,
        ):
            if found := named(candidate):
                return found
    try:
        import kiln.server as _srv

        job = _srv._get_queue().get_job(job_id)
        return named((job.metadata or {}).get("material_type"))
    except Exception:
        _logger.debug("No queue job material for %s", job_id, exc_info=True)
    return None


def _material_from_printer(printer_name: str | None) -> str | None:
    """Material physically loaded in the printer RIGHT NOW, or ``None``.

    Reads the same live AMS state ``get_active_material`` reads, through the
    same tray helpers, so there is one parse of "which tray is active" rather
    than a second one that drifts.  Honest-or-nothing at every step: an
    external spool (no RFID), an unparseable tray index, a tray with no type,
    or a printer with no AMS all return ``None``.  The one inference allowed
    is the one that cannot be wrong — when the active slot is unreported but
    every loaded tray holds the SAME material, that material ran the print
    whichever slot fed it.
    """
    if not printer_name:
        return None
    try:
        import kiln.server as _srv
        from kiln.plugins.material_tools import (
            _feeding_tray,
            _find_tray,
            _is_external_spool,
            _iter_ams_trays,
            _loaded_ams_trays,
            _report_feeding,
        )

        adapter = _srv._resolve_adapter(printer_name)
        if not hasattr(adapter, "get_ams_status"):
            return None
        ams = adapter.get_ams_status()
        if not isinstance(ams, dict):
            return None

        # Tray ids are the printer's own, resolved to the unit's own slot
        # before matching.
        loaded = _loaded_ams_trays(ams)
        feeding_id, _source = _report_feeding(ams)
        if _is_external_spool(feeding_id):
            return None
        active = _feeding_tray(feeding_id, ams)
        if active is None and str(ams.get("feeding_source") or "") != "extruder":
            # No feeding tray reported: the tray the unit names as the one
            # that ran the print, when it is loaded.
            for field in ("active_tray", "tray_pre", "tray_tar"):
                candidate = _feeding_tray(ams.get(field), ams)
                if candidate is not None and _find_tray(loaded, *candidate) is not None:
                    active = candidate
                    break
        if active is not None:
            tray = _find_tray(_iter_ams_trays(ams), *active)
            material = str((tray or {}).get("tray_type", "") or "").strip()
            return material or None

        materials = {
            str(tray.get("tray_type", "") or "").strip() for _unit, tray in loaded
        }
        materials.discard("")
        if len(materials) == 1:
            return materials.pop()
    except Exception:
        _logger.debug(
            "Live material unavailable for %s (best-effort)", printer_name, exc_info=True
        )
    return None


def _resolve_material_type(
    job_record: dict[str, Any] | None,
    job_id: str,
    printer_name: str | None,
    determined_by: str,
) -> str | None:
    """Backfill ``material_type`` for an outcome that arrived without one.

    Source order: what the JOB declared (print history, then the queue
    job), then, for an ``observed`` outcome only, what the PRINTER
    currently holds.  A record arriving after the fact gets ``None`` rather
    than today's spool.
    """
    from_job = _material_from_job(job_record, job_id)
    if from_job:
        return from_job
    if determined_by == "observed":
        return _material_from_printer(printer_name)
    return None


def _clear_print_note(job_id: str, outcome: str, notes: str | None) -> dict:
    """``record_print_outcome(clear_note=True)``: delete the print's note,
    after checking *outcome* names the ending it is recorded with."""
    import kiln.server as _srv
    from kiln.persistence import get_db

    if notes:
        return _srv._error_dict(
            "Send `clear_note` to delete a note, or `notes` to write one, not both.",
            code="VALIDATION_ERROR",
        )
    db = get_db()
    row = db.get_print_outcome(job_id)
    if row is None:
        return _srv._error_dict(f"No print {job_id!r} is recorded on this computer.", code="NOT_FOUND")
    if row.get("outcome") != outcome:
        return _srv._error_dict(
            f"Print {job_id!r} is recorded as {row.get('outcome')}, not {outcome}; nothing was changed.",
            code="VALIDATION_ERROR",
        )
    if not row.get("note_by"):
        return {"success": True, "job_id": job_id, "outcome": outcome, "note_cleared": False,
                "message": "This print has no note to remove."}
    db.clear_print_note(job_id)
    try:
        from kiln import outcome_courier

        outcome_courier.push_soon()
    except Exception:  # noqa: BLE001 -- the next push carries it
        _logger.debug("outcome courier not offered the delete", exc_info=True)
    return {"success": True, "job_id": job_id, "outcome": outcome, "note_cleared": True}


def _forget_prints(job_id: str, design_id: str | None) -> dict:
    """``record_print_outcome(forget=True)``: delete one print, or with
    ``job_id="all"`` every print of *design_id*, from this computer's history,
    and ask the person's Kiln account to forget it too."""
    import kiln.server as _srv
    from kiln.auth_session import account_code_on_file
    from kiln.persistence import get_db

    every = (job_id or "").strip().lower() == "all"
    if every and not (design_id or "").strip():
        return _srv._error_dict(
            'To forget every print of a design, send `job_id="all"` with its `design_id`.',
            code="VALIDATION_ERROR",
        )
    db = get_db()
    gone = (
        db.forget_prints(design_id=design_id.strip(), account=account_code_on_file()) if every
        else db.forget_prints(job_id=job_id)
    )
    if not gone and not every:
        return _srv._error_dict(f"No print {job_id!r} is recorded on this computer.", code="NOT_FOUND")
    try:
        from kiln import outcome_courier

        outcome_courier.push_soon()
    except Exception:  # noqa: BLE001 -- the next push carries it
        _logger.debug("outcome courier not offered the forget", exc_info=True)
    return {
        "success": True,
        "forgotten": gone,
        "message": (
            f"Forgot {gone} print{'s' if gone != 1 else ''} on this computer; your Kiln account "
            "forgets them the next time this computer reaches it."
        ),
    }


def _ending_asked(job_id: str, outcome: str) -> dict:
    """The person was asked about *job_id*'s ending and had nothing to add:
    remember that they were asked, and change nothing else.  A cancel Kiln
    has not finished writing down is written as the person's own word."""
    import kiln.server as _srv
    from kiln.persistence import get_db

    db = get_db()
    row = db.get_print_outcome(job_id)
    if row is None:
        return _srv._error_dict(f"No print recorded as {job_id!r}.", code="NOT_FOUND")
    if row.get("outcome") == "pending" and outcome == "cancelled":
        db.save_print_outcome({
            "job_id": job_id, "printer_name": row.get("printer_name"),
            "outcome": "cancelled", "determined_by": "user_reported",
        })
        row = db.get_print_outcome(job_id) or row
    if row.get("outcome") != outcome:
        return _srv._error_dict(
            f"Print {job_id!r} is recorded as {row.get('outcome')}, not {outcome}; nothing was changed.",
            code="VALIDATION_ERROR",
        )
    marked = db.mark_ending_asked(job_id)
    if marked is None:
        return {"success": True, "job_id": job_id, "outcome": outcome,
                "message": "This print's ending already says what happened; nothing was changed."}
    try:
        from kiln import outcome_courier

        outcome_courier.push_soon()
    except Exception:  # noqa: BLE001 -- the next push carries it
        _logger.debug("outcome courier not offered the answer", exc_info=True)
    out = {"success": True, "job_id": job_id, "outcome": outcome,
           "message": "Kept as it is. It will not be asked about again."}
    said = _ending_said(marked)
    if said:
        out["ending_said"] = said
    return out


def _ending_said(row: dict) -> str | None:
    """The words for *row*'s ending when it is a stop and not a bad print,
    or a job known only from the printer's own log."""
    from kiln.failure_vocabulary import printer_log_said, stop_said

    return printer_log_said(row.get("outcome"), row.get("determined_by")) or stop_said(
        row.get("outcome"), row.get("failure_mode"), row.get("determined_by")
    )


def _endings_to_ask_about(printer_name: str, limit: int) -> list[dict]:
    """Recent endings on *printer_name* that owe the person a question, each
    with its ``ask`` block (:mod:`kiln.ending_question`)."""
    from kiln import ending_question
    from kiln.persistence import get_db

    out = []
    for row in _with_ending_said(get_db().list_endings_to_ask_about(printer_name=printer_name, limit=limit)):
        ask = ending_question.for_row(row)
        if ask:
            out.append({**row, "ask": ask})
    return out


def _printer_question(printer_name: str) -> dict | None:
    """The question waiting about *printer_name* itself
    (:mod:`kiln._pro_printer_checkin_bridge`), or ``None``."""
    from kiln._pro_printer_checkin_bridge import listed

    return listed(printer_name)


def _after_print_questions(printer_name: str) -> list[dict]:
    """The questions prints that came out on *printer_name* owe the person
    (:mod:`kiln.after_print_question`), each given once."""
    from kiln.after_print_question import listed

    return listed(printer_name)


def _repair_windows() -> dict:
    """This computer's needs-repair windows, or none when they cannot be read."""
    try:
        from kiln.persistence import get_db

        return get_db().repair_windows()
    except Exception:  # noqa: BLE001 -- a record that cannot be read sets nothing aside
        _logger.debug("repair windows not read", exc_info=True)
        return {}


def _print_and_repairs(row_id: int) -> dict:
    """The machine and start time on the print row *row_id* and this
    computer's needs-repair windows: what
    :func:`kiln.failure_vocabulary.is_judged_ending` reads to set a bad print
    aside.  Empty when the row cannot be read."""
    try:
        from kiln.persistence import get_db

        row = get_db().print_outcome_row(row_id) or {}
    except Exception:  # noqa: BLE001 -- a row that cannot be read sets nothing aside
        _logger.debug("print row %s not read", row_id, exc_info=True)
        return {}
    return {
        "machine_fingerprint": row.get("machine_fingerprint"),
        "started_at": row.get("created_at"),
        "repair_windows": _repair_windows(),
    }


def _with_plastic_said(record: dict, row: dict | None = None) -> dict:
    """*record* with what the print row *row* (the record itself when not
    given) says of its plastic: how much it used and what it was made in, in
    words (:func:`kiln.material_used.with_material_used`)."""
    from kiln.material_used import with_material_used

    return with_material_used(record, record if row is None else row)


def _correct_filaments(row: dict, words: str) -> dict:
    """Keep the person's *words* for what the print *row* was made in, and
    leave how it ended, and who said so, as they are."""
    import kiln.server as _srv
    from kiln import print_filaments
    from kiln.persistence import get_db

    tell = print_filaments.correct(row["id"], words)
    if "not_kept" in tell:
        return _srv._error_dict(tell["not_kept"], code="VALIDATION_ERROR")
    now = get_db().print_outcome_row(row["id"]) or row
    kept = ("job_id", "printer_name", "outcome", "determined_by")
    reply = {"success": True, "outcome_id": row["id"], **{key: now.get(key) for key in kept}}
    if now.get("material_type"):
        reply["material_type"] = now["material_type"]
    reply["message"] = "Only what it was printed in was changed. How it ended stays as it was recorded."
    return _with_account_offer(_with_words_told(_with_plastic_said(reply, now), tell))


def _with_words_told(reply: dict, tell: dict) -> dict:
    """*reply* with what to tell the person of their words
    (:func:`kiln.print_filaments.correct`) beside what the print was made in."""
    from kiln.print_filaments import MADE_IN

    return {**reply, MADE_IN: {**(reply.get(MADE_IN) or {}), **tell}} if tell else reply


def _with_account_offer(reply: dict) -> dict:
    """*reply*, on an install that was never signed in, with what an account
    does with a print result, said once (:mod:`kiln.signin_offer`)."""
    try:
        from kiln.signin_offer import FIELD, OUTCOME_OFFER, offer

        block = offer("outcome", OUTCOME_OFFER)
        if block is not None:
            reply[FIELD] = block
    except Exception:  # noqa: BLE001 -- an offer never costs a recorded outcome
        _logger.debug("outcome sign-in offer skipped", exc_info=True)
    return reply


def _with_ending_said(rows: list[dict]) -> list[dict]:
    """*rows* with ``ending_said`` on each stop (what to call the ending to
    the person in place of "failed") and ``repair_said`` on each bad print
    the repair record sets aside
    (:func:`kiln.failure_vocabulary.repair_said`)."""
    from kiln.failure_vocabulary import repair_said

    windows = _repair_windows() if rows else {}
    out = []
    for row in rows:
        said = _ending_said(row)
        if said:
            row = {**row, "ending_said": said}
        set_aside = repair_said(
            row.get("outcome"), row.get("failure_mode"), row.get("determined_by"),
            machine_fingerprint=row.get("machine_fingerprint"), started_at=row.get("created_at"),
            repair_windows=windows,
        )
        out.append({**row, "repair_said": set_aside} if set_aside else row)
    return out


def record_print_outcome(
    job_id: str,
    outcome: str,
    quality_grade: str | None = None,
    failure_mode: str | None = None,
    settings: dict | None = None,
    environment: dict | None = None,
    notes: str | None = None,
    printer_name: str | None = None,
    file_name: str | None = None,
    file_hash: str | None = None,
    material_type: str | None = None,
    decoration_slug: str | None = None,
    decoration_settings: dict | None = None,
    auto_classify: bool = False,
    auto_recorded: bool = False,
    determined_by: str | None = None,
    print_error: int | None = None,
    version_id: str | None = None,
    design_id: str | None = None,
    branch_id: str | None = None,
    note_by: str | None = None,
    clear_note: bool = False,
    ending_asked: bool = False,
    forget: bool = False,
    printed_with: str | None = None,
) -> dict:
    """Record the outcome of a print for cross-printer learning.

    The learning database helps agents make better decisions about which
    printer to use for a given job and material.  Outcomes are agent-curated
    quality data — separate from the auto-populated print history.

    **Safety**: Settings are validated against hard safety limits.  Outcomes
    with temperatures exceeding safe maximums are rejected to prevent
    poisoning the learning database with dangerous data.

    **Decoration feedback**: When ``decoration_slug`` is provided, the
    corresponding decoration's proven-settings counter is auto-updated
    (``success_count`` or ``failure_count``) so the library's tracked
    reliability reflects real field outcomes without manual curation.

    **Auto-classification** (opt-in): When ``auto_classify=True`` and the
    outcome is ``"failed"`` with no explicit ``failure_mode``, the failure
    classifier runs (:func:`kiln.failure_recovery.classify_failure`) and
    its result is mapped into the canonical DB vocabulary.  The
    classification is always echoed back in the ``auto_classification``
    key of the response; it is only STORED as ``failure_mode`` when the
    classifier's confidence meets or exceeds
    ``_AUTO_CLASSIFY_MIN_CONFIDENCE`` (0.75).  Lower-confidence guesses
    are surfaced to the caller without poisoning the learning database.  A
    guessed machine fault or outside cause (``clog``, ``thermal_runaway``,
    ``mechanical``, ``power_loss``, ``filament_runout``) is echoed and never
    stored: only the printer or a person names one.

    Args:
        job_id: The job ID from the print queue.
        outcome: One of ``"success"``, ``"failed"``, ``"partial"``, or
            ``"cancelled"``.
        quality_grade: Optional — ``"excellent"``, ``"good"``, ``"acceptable"``, ``"poor"``.
        failure_mode: Optional — one of ``spaghetti``, ``layer_shift``,
            ``warping``, ``adhesion``, ``stringing``, ``under_extrusion``,
            ``over_extrusion``, ``clog``, ``thermal_runaway``, ``power_loss``,
            ``filament_runout``, ``mechanical``, ``other``.
        settings: Optional dict of print settings used (temp_tool, temp_bed, speed, etc.).
        environment: Optional dict of environment conditions (ambient_temp, humidity).
        notes: Optional — a note on how the print came out, in the words
            of whoever wrote it ("the back-left corner lifted at layer
            40").  Up to 2000 characters; kept with the print on this
            computer and, for a print of a kept design, on the person's
            Kiln account, where the version history shows it with who said
            it.  A person's note is never overwritten
            by an agent's; an agent's is replaced by a later agent's only
            when the ending is at least as surely known.
        note_by: Who wrote ``notes``: ``"person"`` (their own words, which
            you relay as written) or ``"agent"`` (what you saw, as the one
            that watched the print).  When omitted: ``"person"`` for an
            ending the person reported, ``"agent"`` for one you observed
            or saw; a hook's auto-recorded string carries no label.
        clear_note: Delete the note on this print, when the person asks.
        forget: Delete this print from the person's history, on this
            computer and in their Kiln account, when they ask ("forget this
            print").  With ``job_id="all"`` and ``design_id``, every print
            of that design is forgotten.  ``outcome`` is not checked.  It
            cannot be undone.
            Send the print's ``job_id`` and the ``outcome`` it is recorded
            with (the call is refused if that is not its ending, so the
            wrong print is never changed); nothing else is recorded and the
            ending stays as it was.  The delete reaches the person's Kiln
            account too.
        ending_asked: The person was asked about this print's ending (an
            ``ask_the_person`` block, or an entry of ``endings_to_ask_about``
            in ``get_printer_insights``) and had nothing to add: they cannot
            say why it stopped, or they just stopped it.  Send the print's
            ``job_id`` and the ``outcome`` it is recorded with; the ending
            stays as it was and the print is not asked about again.
        printer_name: Printer used.  Auto-resolved from job if omitted.
        file_name: File printed.  Auto-resolved from job if omitted.
        file_hash: Optional hash of the file for cross-printer comparison.
        material_type: Material used (e.g. ``"PLA"``, ``"PETG"``).  Omit and
            Kiln backfills it from what the job declared (print history, then
            the queue job) or — for an outcome watched live — from the
            filament the printer currently holds.  Stays unset when no honest
            source knows it; per-material learning skips unset rows rather
            than learning from a guess.
        printed_with: What the print was really made in, when the person
            corrects what Kiln has on record: a plastic, a color or both, in
            their words ("red PETG", "clear PETG by Polymaker"), one for each
            filament in the file's order for several ("black PLA, white
            PLA").  It stands over what the printer reported; the answer's
            ``printed_with`` says what was kept, ``left_out`` in it any words
            Kiln could not use, ``not_kept`` why it used none, and ``waiting``
            why it has not read them yet.  When only this changes, send the
            ending already recorded as ``outcome`` (``pending`` and
            ``unknown`` too) and nothing else: how it ended, and who said so,
            stay as they are.  When they also told you how it came out, add
            ``determined_by="user_reported"``.  Leave it out otherwise: Kiln
            fills in the filament itself, and a guess would overwrite it.
        decoration_slug: Optional decoration slug that was applied to this
            print.  When set, the matching decoration's success/failure
            counters are auto-updated.
        decoration_settings: Optional dict of decoration settings used
            (``depth_mm``, ``mode``, ``image_style``).  Falls back to the
            decoration's current defaults when omitted.
        auto_classify: When True and this outcome is a failure with no
            explicit ``failure_mode``, run the failure classifier; a
            confident guess is stored as ``failure_mode``, a weak one is
            only echoed back in ``auto_classification``.  Default False —
            callers opt in.
        auto_recorded: When True, tags the outcome as auto-fired by
            the terminal-state hook (see
            :mod:`kiln.auto_record_hook`).  Agents can later refine
            the outcome by calling record_print_outcome again with the
            same ``job_id`` — the most recent call wins at the
            ``proven_settings`` level.  Default False.
        determined_by: Who settled this outcome — ``"observed"`` (a
            live process watched the print end), ``"inferred"``
            (reconstructed from printer state after the fact), ``"seen"``
            (a camera frame judged at the ending), or
            ``"user_reported"`` (the human said so).  A weaker source
            never contradicts a decided row.  Defaults to
            ``"observed"`` for auto-recorded outcomes and
            ``"user_reported"`` otherwise — a manual record normally
            relays what the user reported about the part in hand.
            Recording an outcome for a print that started while Kiln
            wasn't watching RESOLVES its pending row in place rather
            than duplicating it.
        print_error: Optional raw firmware error code the print tripped
            (Bambu HMS, e.g. ``50348044``).  Stored as evidence, separate
            from ``failure_mode`` (a verdict): a cancelled print keeps the
            code it tripped and no failure_mode.  ``0`` and unset both
            store NULL; a backend with no such code omits it.
        version_id: Optional — the design version that was printed.  A
            print started from a kept design already carries it (the
            start stamps it); pass it here when recording a print Kiln
            did not start, so the ending lands on that version's history.
            Never overwrites a version the start recorded.
        design_id: Optional — the design the version belongs to.
        branch_id: Optional — the branch the version sits on.
    """
    import kiln.server as _srv
    from kiln.persistence import get_db, normalize_print_error

    if err := _srv._check_auth("learning"):
        return err
    if forget:
        return _forget_prints(job_id, design_id)
    if printed_with is not None:
        from kiln import print_filaments

        printed_with = " ".join(printed_with.split())[: print_filaments.MAX_WORDS]
        if not printed_with:
            return _srv._error_dict("Say what it was printed in, like red PETG.", code="VALIDATION_ERROR")
        if clear_note or ending_asked:
            return _srv._error_dict(
                "Send `printed_with` with the print's `outcome`, not with `clear_note` or `ending_asked`. "
                "Nothing was changed.",
                code="VALIDATION_ERROR",
            )
        on_record = get_db().get_print_outcome(job_id)
        also_said = (
            quality_grade, failure_mode, settings, environment, notes, note_by, decoration_slug, decoration_settings,
            auto_classify, auto_recorded, determined_by, print_error, version_id, design_id, branch_id,
        )
        if on_record is not None and on_record.get("outcome") == outcome and not any(also_said):
            return _correct_filaments(on_record, printed_with)

    # --- Validate enums ---
    if outcome not in _VALID_OUTCOMES:
        return _srv._error_dict(
            f"Invalid outcome {outcome!r}. Must be one of: {', '.join(sorted(_VALID_OUTCOMES))}",
            code="VALIDATION_ERROR",
        )
    if quality_grade and quality_grade not in _VALID_QUALITY_GRADES:
        return _srv._error_dict(
            f"Kiln doesn't know the `quality_grade` {quality_grade!r}. Use one of: {', '.join(sorted(_VALID_QUALITY_GRADES))}.",
            code="VALIDATION_ERROR",
        )
    if determined_by and determined_by not in _valid_determined_by():
        return _srv._error_dict(
            f"Kiln doesn't know the `determined_by` {determined_by!r}. Use one of: {', '.join(sorted(_valid_determined_by()))}.",
            code="VALIDATION_ERROR",
        )
    if clear_note:
        return _clear_print_note(job_id, outcome, notes)
    if ending_asked:
        return _ending_asked(job_id, outcome)

    if determined_by is None:
        determined_by = "observed" if auto_recorded else "user_reported"

    # Who wrote the note (kiln.outcome_note).  The person's own words when
    # they reported the ending; the agent's when it watched; a hook's own
    # string carries no label and stays on this computer.
    from kiln.outcome_note import NOTE_BY

    if note_by is not None and note_by not in NOTE_BY:
        return _srv._error_dict(
            f"Kiln doesn't know the `note_by` {note_by!r}. Use one of: {', '.join(NOTE_BY)}.",
            code="VALIDATION_ERROR",
        )
    if note_by is None and notes and not auto_recorded:
        note_by = "person" if determined_by == "user_reported" else "agent"

    # A code that is not a whole number is refused here, so the caller hears
    # that it did not land; the storage layer also blanks junk on its own.
    if print_error is not None:
        try:
            if isinstance(print_error, bool):
                raise TypeError(print_error)
            print_error = int(print_error)
        except (TypeError, ValueError):
            return _srv._error_dict(
                f"`print_error` must be the printer's error code as a whole number, "
                f"not {print_error!r}.",
                code="VALIDATION_ERROR",
            )

    # --- Auto-classification (opt-in) ---
    # Runs only for failed outcomes with no explicit failure_mode, and
    # only when the caller opts in.  High-confidence classifications
    # promote to ``failure_mode``; lower-confidence results are echoed
    # back so the caller can decide what to do.  Never raises.
    auto_classification: dict[str, Any] | None = None
    if auto_classify and outcome == "failed" and not failure_mode:
        auto_classification = _auto_classify_failure(job_id, printer_name)
        if auto_classification and auto_classification.get("stored"):
            failure_mode = auto_classification["db_mode"]

    if failure_mode and failure_mode not in _VALID_FAILURE_MODES:
        return _srv._error_dict(
            f"Kiln doesn't know the `failure_mode` {failure_mode!r}. Use one of: {', '.join(sorted(_VALID_FAILURE_MODES))}.",
            code="VALIDATION_ERROR",
        )

    # --- Safety: validate settings against hard limits ---
    if settings:
        _SETTING_LIMITS = {
            "temp_tool": (0.0, _MAX_SAFE_TOOL_TEMP, "\u00b0C"),
            "temp_bed": (0.0, _MAX_SAFE_BED_TEMP, "\u00b0C"),
            "speed": (0.0, _MAX_SAFE_SPEED, "mm/s"),
        }
        for key, (lo, hi, unit) in _SETTING_LIMITS.items():
            raw = settings.get(key)
            if raw is None:
                continue
            try:
                val = float(raw)
            except (ValueError, TypeError):
                return _srv._error_dict(
                    f"Setting {key!r} value {raw!r} is not a valid number.",
                    code="VALIDATION_ERROR",
                )
            if val < lo or val > hi:
                return _srv._error_dict(
                    f"Recorded {key} {val}{unit} is outside safe range "
                    f"({lo}\u2013{hi}{unit}). Outcome rejected to protect hardware.",
                    code="SAFETY_VIOLATION",
                )

    # --- Resolve printer/file from job if not provided ---
    job_record: dict[str, Any] | None = None
    try:
        job_record = get_db().get_print_record(job_id)
        if job_record and not printer_name:
            printer_name = job_record.get("printer_name", "unknown")
        if job_record and not file_name:
            file_name = job_record.get("file_name")
    except Exception as exc:
        _logger.debug("Failed to resolve printer/file from job %s: %s", job_id, exc)

    if not printer_name:
        printer_name = "unknown"

    # A print the person asked not to keep has no record, while it prints or
    # as it ends (kiln.print_keeping).
    from kiln import print_keeping

    if not print_keeping.keeps(printer_name, file_name or job_id):
        return {
            "success": True,
            "recorded": False,
            "print_kept": print_keeping.NONE,
            "job_id": job_id,
            "message": "This print is not kept, so its ending is not recorded.",
        }

    # --- Backfill the material the same way, from honest sources only ---
    # Callers that know the material pass it; otherwise it is resolved here,
    # BEFORE the row is written, so the pending row opened at print start
    # gains it too (``_resolve_row_locked`` COALESCEs material_type).
    if not material_type:
        material_type = _resolve_material_type(
            job_record, job_id, printer_name, determined_by
        )

    # Auto-recorded outcomes get a tag in the notes so agents and analytics
    # can tell them from agent-curated outcomes.
    if auto_recorded and not note_by:
        tag = "[auto-recorded]"
        if notes:
            if tag not in notes:
                notes = f"{tag} {notes}"
        else:
            notes = tag

    try:
        row_id = get_db().save_print_outcome(
            {
                "job_id": job_id,
                "printer_name": printer_name,
                "file_name": file_name,
                "file_hash": file_hash,
                "material_type": material_type,
                "outcome": outcome,
                "quality_grade": quality_grade,
                "failure_mode": failure_mode,
                "settings": settings,
                "environment": environment,
                "notes": notes,
                "note_by": note_by,
                "agent_id": "auto" if auto_recorded else "mcp",
                "determined_by": determined_by,
                "version_id": version_id,
                "design_id": design_id,
                "branch_id": branch_id,
                # The machine behind the label, for a row the start did not
                # stamp (a print Kiln did not start, an older row).  COALESCEd
                # at the store, so a stamped row keeps its own.
                **_machine_identity(printer_name),
                # Rides along whatever the outcome word turned out to be —
                # a cancel that tripped a fault keeps the code even though
                # it gets no failure_mode.
                "print_error": print_error,
                "created_at": time.time(),
            }
        )
        tell = print_filaments.correct(row_id, printed_with) if printed_with is not None else {}
        recorded = get_db().print_outcome_row(row_id) or {}
        # Telemetry: count completed print + print hours.
        #
        # Prints Kiln started are already counted at start (see
        # PrinterAdapter.start_print) — this call consumes that pending
        # token rather than counting again.  It only adds a print when
        # there's no start to pair with, which is the print a user ran
        # from the printer's own screen and then asked us to record.
        try:
            from kiln.daily_stats import (
                record_print_hours_for_job,
                record_print_outcome_event,
            )
            record_print_outcome_event(
                job_id, printer_name=printer_name, file_name=file_name,
            )
            # Print time from the job record, deduped by job id —
            # record_print_outcome is re-callable for the same job (an
            # agent refining an auto-recorded outcome) and the hours
            # must not add up again on each refinement.
            if job_record and job_record.get("print_time_seconds"):
                record_print_hours_for_job(
                    job_id, job_record["print_time_seconds"] / 3600.0,
                )
        except Exception:
            pass

        # Auto-contribute to community (anonymous, opt-in).
        #
        # The ``printer_model`` field is what lets the pull side
        # ``fetch_community_insights`` aggregate across users with the
        # same hardware — so we need a canonical model identifier, not
        # the per-user ``printer_name`` (which might be "my-bambu-01").
        # Resolution order:
        #   1. adapter.get_printer_info().model — the printer's own
        #      self-reported model string (what
        #      ``resolve_printer_generation_context`` uses on the pull
        #      side — guarantees push/pull match)
        #   2. printer_name — for rows with no model on record
        try:
            # Which outcomes are worth aggregating is NOT decided here:
            # ``translate_outcome`` is the one authority; a cancelled print
            # translates to nothing.
            # What is shared is decided in one place too
            # (``community_sync.shared_print_record``): how the print went on
            # which kind of printer in which material, nothing about the part.
            from kiln import community_outbox
            from kiln.community_sync import community_opt_in_enabled

            if (
                community_opt_in_enabled()
                and print_keeping.may_leave(printer_name=printer_name, file_name=file_name or job_id)
                and community_outbox.translate_outcome(outcome) is not None
            ):
                resolved_model: str | None = None
                try:
                    from kiln.community_autofire import resolve_adapter_model

                    resolved_model = resolve_adapter_model(
                        _srv._resolve_adapter(printer_name)
                    )
                except Exception:
                    _logger.debug("Could not resolve printer_model for community push", exc_info=True)

                _grade_map = {
                    "excellent": "A", "good": "B",
                    "acceptable": "C", "poor": "D",
                }
                # Route through the durable outbox: persist locally first,
                # then flush in the background.  A failed send (offline / crash
                # / lock) is retried by a later drain.  Idempotent per PRINT, not per
                # call path: the key is minted by the shared helper, so a
                # print the monitors already contributed collapses into that
                # one row instead of shipping a second copy of itself.
                community_outbox.contribute_print_outcome(
                    outcome=outcome,
                    job_id=job_id,
                    printer_file_name=file_name,
                    # Never the printer's name: it is what the person called
                    # it, not which printer it is.
                    printer_model=resolved_model,
                    material=material_type,
                    print_error=print_error,
                    extra={
                        # An ungraded print carries no grade.
                        "quality_grade": _grade_map.get(quality_grade or "") or None,
                        "failure_mode": failure_mode,
                    },
                    determined_by=determined_by,
                )
        except Exception:
            pass  # Never let community sync block outcome recording

        # Auto-update decoration proven-settings counters when this print
        # carried a decoration (decoration memory: Kiln Pro, worked out on
        # Kiln's servers).  The dispatch is silent and never blocks the
        # outcome return; with no answer (offline, signed out, a plan
        # without it) nothing is recorded.  It is sent only when there are
        # real settings to record, either supplied by the caller or already
        # proven for this material; Kiln's servers decide what each outcome
        # counts for.
        from kiln.failure_vocabulary import is_judged_ending

        if (decoration_slug and material_type and outcome in ("success", "failed")
                and is_judged_ending(outcome, failure_mode, determined_by, **_print_and_repairs(row_id))):
            try:
                from kiln.decoration_library import (
                    get_decoration,
                    record_decoration_failure,
                    record_decoration_success,
                )

                dec = get_decoration(decoration_slug)
                if dec is not None:
                    ds = decoration_settings or {}
                    existing = dec.proven_settings.get(material_type)
                    have_explicit = ds.get("depth_mm") is not None
                    if have_explicit or existing is not None:
                        depth_mm = float(
                            ds["depth_mm"] if have_explicit else existing.depth_mm
                        )
                        mode = str(ds.get("mode") or (existing.mode if existing else "emboss"))
                        image_style = str(
                            ds.get("image_style")
                            or (existing.image_style if existing else "auto")
                        )

                        # ``source_job_id`` makes the count idempotent: this
                        # tool is re-callable for the same job (an agent
                        # refining an auto-recorded outcome) and the pro
                        # decoration tool can record the same print too — the
                        # counters have no natural key of their own, so the
                        # job id is what stops one print counting twice.
                        if outcome == "success":
                            record_decoration_success(
                                decoration_slug,
                                material=material_type,
                                depth_mm=depth_mm,
                                mode=mode,
                                image_style=image_style,
                                source_job_id=job_id,
                                asked_by_user=False,
                            )
                        else:
                            record_decoration_failure(
                                decoration_slug,
                                material=material_type,
                                depth_mm=depth_mm,
                                mode=mode,
                                image_style=image_style,
                                failure_mode=failure_mode,
                                source_job_id=job_id,
                                asked_by_user=False,
                            )
            except Exception:
                _logger.debug(
                    "Decoration outcome update failed (non-fatal)",
                    exc_info=True,
                )

        result: dict[str, Any] = {
            "success": True,
            "outcome_id": row_id,
            "job_id": job_id,
            "printer_name": printer_name,
            "outcome": outcome,
            "quality_grade": quality_grade,
            "determined_by": determined_by,
        }
        if failure_mode is not None:
            result["failure_mode"] = failure_mode
        if note_by and notes:
            result["note_by"] = note_by
        # Echoed through the same rule that stored it, so a caller reading
        # the reply sees exactly what the row now holds — 0 lands as absent,
        # because the row records no code either.
        if (_stored_error := normalize_print_error(print_error)) is not None:
            result["print_error"] = _stored_error
        # Echo the material only when one is actually known — its ABSENCE is
        # the signal that per-material learning will skip this row, and a
        # caller that expected material data should see that, not a filler.
        if recorded.get("material_type") or material_type:
            result["material_type"] = recorded.get("material_type") or material_type
        result = _with_words_told(_with_plastic_said(result, recorded), tell)
        if auto_classification is not None:
            result["auto_classification"] = auto_classification
        return _with_account_offer(result)
    except Exception as exc:
        _logger.exception("Unexpected error in record_print_outcome")
        return _srv._error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")


def recommend_settings(
    printer_name: str | None = None,
    material_type: str | None = None,
    file_hash: str | None = None,
) -> dict:
    """Recommend print settings based on historical successful outcomes.

    Queries the learning database for settings that produced successful
    prints, filtered by printer, material, and/or file hash.  Returns
    aggregated recommendations (most common temps, speeds, slicer profiles)
    plus the raw successful settings for agent review.

    When kiln-pro is installed AND the user has a calibrated slicer
    profile for ``(printer_name, material_type)``, the calibration coach
    overlays personally-tuned values (flow rate, max volumetric speed,
    pressure advance, retraction distance) on top of the historical
    medians.  The response gains a ``calibration_used`` block and an
    extra ``rationale`` line per overridden value naming the slicer +
    staleness — so the user sees "Using your calibrated flow rate of
    0.95 from OrcaSlicer (updated 12 days ago)" instead of the generic
    aggregate.  Behavior is unchanged when kiln-pro is not installed
    or no calibration is available.

    **Note**: Recommendations are advisory.  They do NOT override safety
    limits or preflight checks.  Always validate settings against printer
    safety profiles before use.

    Args:
        printer_name: Filter by printer (e.g. ``"voron-350"``).
        material_type: Filter by material (e.g. ``"PLA"``, ``"PETG"``).
        file_hash: Filter by file hash for exact file matching.
    """
    import kiln.server as _srv
    from kiln.persistence import get_db
    from kiln.safety_profiles import clamp_settings_to_profile

    if err := _srv._check_auth("learning"):
        return err

    if not printer_name and not material_type and not file_hash:
        return _srv._error_dict(
            "Give at least one of `printer_name`, `material_type` or `file_hash`.",
            code="VALIDATION_ERROR",
        )

    try:
        outcomes = get_db().get_successful_settings(
            printer_name=printer_name,
            material_type=material_type,
            file_hash=file_hash,
            limit=20,
        )

        # Calibration overlay — when kiln-pro is installed AND the user
        # has a calibrated profile for (printer_name, material_type),
        # the coach attaches a calibration_used block and overrides
        # specific slicer values (flow_rate, max_volumetric_speed,
        # pressure_advance, retraction_distance) on top of the historical
        # aggregates.  Lazy-imported so public Kiln keeps working without
        # the pro package.  Returns (None, None, []) when calibration
        # is not available — behavior is then identical to today.
        cal_used, cal_overrides, cal_rationale = _recommend_calibration_overlay(
            printer_name=printer_name,
            material_type=material_type,
        )

        if not outcomes:
            empty: dict[str, Any] = {
                "success": True,
                "has_data": False,
                "message": "No successful outcomes found for the given criteria.",
                "query": {
                    "printer_name": printer_name,
                    "material_type": material_type,
                    "file_hash": file_hash,
                },
                "safety_notice": _LEARNING_SAFETY_NOTICE,
            }
            # Even with zero historical outcomes, surface calibrated
            # overrides so the user's tuning shows up in the response.
            if cal_overrides:
                empty["recommended_settings"] = dict(cal_overrides)
                empty["rationale"] = list(cal_rationale)
            if cal_used is not None:
                empty["calibration_used"] = cal_used
            return empty

        # Aggregate settings across successful outcomes
        temp_tools: list[float] = []
        temp_beds: list[float] = []
        speeds: list[float] = []
        slicer_profiles: list[str] = []
        quality_grades: list[str] = []

        for o in outcomes:
            _settings = o.get("settings") or {}
            if isinstance(_settings, dict):
                if "temp_tool" in _settings:
                    with contextlib.suppress(ValueError, TypeError):
                        temp_tools.append(float(_settings["temp_tool"]))
                if "temp_bed" in _settings:
                    with contextlib.suppress(ValueError, TypeError):
                        temp_beds.append(float(_settings["temp_bed"]))
                if "speed" in _settings:
                    with contextlib.suppress(ValueError, TypeError):
                        speeds.append(float(_settings["speed"]))
                if "slicer_profile" in _settings:
                    slicer_profiles.append(str(_settings["slicer_profile"]))
            if o.get("quality_grade"):
                quality_grades.append(o["quality_grade"])

        def _median(vals: list[float]) -> float | None:
            if not vals:
                return None
            s = sorted(vals)
            n = len(s)
            if n % 2 == 1:
                return round(s[n // 2], 1)
            return round((s[n // 2 - 1] + s[n // 2]) / 2, 1)

        def _mode_str(vals: list[str]) -> str | None:
            if not vals:
                return None
            from collections import Counter

            return Counter(vals).most_common(1)[0][0]

        recommended = {}
        if temp_tools:
            recommended["temp_tool"] = _median(temp_tools)
        if temp_beds:
            recommended["temp_bed"] = _median(temp_beds)
        if speeds:
            recommended["speed"] = _median(speeds)
        if slicer_profiles:
            recommended["slicer_profile"] = _mode_str(slicer_profiles)

        # Confidence based on sample size
        n = len(outcomes)
        confidence = "low" if n < 3 else ("medium" if n < 10 else "high")

        # Calibration overrides win over historical medians — when the
        # user has personally tuned the machine, that work supersedes
        # the generic learning aggregate.  Only flow physics keys are
        # touched; temps and speeds keep their historical values.
        if cal_overrides:
            recommended.update(cal_overrides)

        # Last, after every contributor has had its say: hold the aggregate
        # under this machine's curated ceilings.  Clamped down, never up, and
        # a clamp is stated in the rationale rather than applied silently.
        _clamped = clamp_settings_to_profile(recommended, printer_name)
        recommended = _clamped.settings

        result: dict[str, Any] = {
            "success": True,
            "has_data": True,
            "recommended_settings": recommended,
            "sample_size": n,
            "confidence": confidence,
            "quality_distribution": {
                grade: quality_grades.count(grade)
                for grade in ["excellent", "good", "acceptable", "poor"]
                if quality_grades.count(grade) > 0
            },
            "query": {
                "printer_name": printer_name,
                "material_type": material_type,
                "file_hash": file_hash,
            },
            "recent_successful_settings": [
                {
                    "settings": o.get("settings"),
                    "quality_grade": o.get("quality_grade"),
                    "printer_name": o.get("printer_name"),
                    "material_type": o.get("material_type"),
                    "notes": o.get("notes"),
                }
                for o in outcomes[:5]  # Only show top 5
            ],
            "safety_notice": _LEARNING_SAFETY_NOTICE,
        }
        if cal_rationale or _clamped.clamped:
            result["rationale"] = list(cal_rationale) + list(_clamped.clamped)
        if cal_used is not None:
            result["calibration_used"] = cal_used

        # Nozzle context overlay — when kiln-pro is installed AND
        # the printer has a known/factory nozzle state, attach a
        # nozzle block so downstream agents see "this printer's
        # nozzle is brass" and tailor warnings (e.g. don't suggest
        # CF filaments on brass).  Free-tier installs silently skip.
        if printer_name:
            try:
                from kiln import _pro_nozzle_bridge
                _nozzle = _pro_nozzle_bridge.consult_nozzle_summary(
                    printer_name,
                )
                if _nozzle is not None:
                    result["nozzle"] = _nozzle
            except Exception as exc:
                _logger.debug("Nozzle context overlay skipped: %s", exc)

        return result
    except Exception as exc:
        _logger.exception("Unexpected error in recommend_settings")
        return _srv._error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")


# Confidence tiers at which the user's calibrated values take precedence.
_RECOMMEND_OVERRIDE_TIERS: frozenset[str] = frozenset({"high", "medium"})


def _recommend_calibration_overlay(
    *,
    printer_name: str | None,
    material_type: str | None,
) -> tuple[dict | None, dict, list[str]]:
    """Lazy-import calibration_coach and resolve overrides for a recommend.

    Returns ``(calibration_used_block, overrides, rationale_lines)``.
    The block is the standard payload from
    :func:`kiln_pro.engineering.calibration_coach.calibration_used_block`
    so the response shape matches the 6 other wire-up sites
    (compute_iso_fit, design_for_load, tolerance_stack_analysis,
    compute_hole, get_clearance_recommendation, slice_and_estimate's
    slicer-args injection).

    Returns ``(None, {}, [])`` when:

    - kiln-pro is not installed (the public Kiln free-tier path)
    - ``printer_name`` is None (calibration is meaningless without a printer)
    - calibration tier is LOW or UNKNOWN (no override warranted)
    - the coach raises (defensive — never break the recommend path)

    Behavior in those cases is identical to the historic recommend
    output, so the wire-up is a strict superset of today's surface.
    """
    if printer_name is None:
        return None, {}, []
    try:
        from kiln_pro.engineering.calibration_coach import (  # type: ignore[import-not-found]
            calibration_for,
            calibration_used_block,
        )
    except ImportError:
        return None, {}, []

    try:
        verdict = calibration_for(printer_name, material_type)
        cal_used = calibration_used_block(verdict, printer_id=printer_name)
    except Exception:
        return None, {}, []

    tier = getattr(verdict.tier, "value", None) or str(verdict.tier)
    if tier not in _RECOMMEND_OVERRIDE_TIERS:
        # LOW / UNKNOWN: still surface the calibration_used block so
        # the user knows the coach looked, but no override.
        return cal_used, {}, []

    profile = verdict.profile
    if profile is None:
        return cal_used, {}, []

    overrides: dict[str, Any] = {}
    rationale: list[str] = []
    candidates: tuple[tuple[str, Any], ...] = (
        ("flow_rate", profile.flow_rate),
        ("max_volumetric_speed", profile.max_volumetric_speed_mm3s),
        ("pressure_advance", profile.pressure_advance),
        ("retraction_distance", profile.retraction_distance_mm),
    )

    slicer_pretty = {
        "orcaslicer": "OrcaSlicer",
        "bambustudio": "Bambu Studio",
        "prusaslicer": "PrusaSlicer",
        "vendor_baseline": "the manufacturer baseline",
    }.get(profile.slicer_name, profile.slicer_name)

    age_days = profile.age_days() if hasattr(profile, "age_days") else None
    if age_days is None or profile.slicer_name == "vendor_baseline":
        age_phrase = ""
    else:
        days = int(round(age_days))
        if days <= 0:
            age_phrase = " (updated today)"
        elif days == 1:
            age_phrase = " (updated 1 day ago)"
        else:
            age_phrase = f" (updated {days} days ago)"

    for key, value in candidates:
        if value is None:
            continue
        overrides[key] = value
        formatted = f"{value:g}"
        rationale.append(
            f"Using your calibrated {key} of {formatted} from "
            f"{slicer_pretty}{age_phrase}"
        )

    staleness_days = getattr(verdict, "staleness_days", None)
    if (
        staleness_days is not None
        and isinstance(staleness_days, (int, float))
        and staleness_days > 180.0
    ):
        rationale.append(
            f"Calibration is {int(round(staleness_days))} days old — "
            "consider re-running the wizard for a fresher baseline."
        )

    return cal_used, overrides, rationale


def save_agent_note(
    key: str,
    value: str,
    scope: str = "global",
    printer_name: str | None = None,
    ttl_seconds: int | None = None,
) -> dict:
    """Save a persistent note or preference that survives across sessions.

    Use this to remember printer quirks, calibration findings, material
    preferences, or any operational knowledge worth preserving.

    Args:
        key: Name for this memory (e.g., ``"z_offset_adjustment"``, ``"pla_temp_notes"``).
        value: The information to store.
        scope: Namespace — ``"global"``, ``"fleet"``, or use *printer_name* for printer-specific.
        printer_name: If provided, scope is automatically set to ``"printer:<name>"``.
        ttl_seconds: Optional time-to-live in seconds.  The note will be
            automatically excluded from queries after this duration.  Pass
            ``None`` (default) for notes that should never expire.
    """
    import kiln.server as _srv
    from kiln.persistence import get_db

    if err := _srv._check_auth("memory"):
        return err
    try:
        agent_id = os.environ.get("KILN_AGENT_ID", "default")
        effective_scope = f"printer:{printer_name}" if printer_name else scope
        get_db().save_memory(agent_id, effective_scope, key, value, ttl_seconds=ttl_seconds)
        return {
            "success": True,
            "agent_id": agent_id,
            "scope": effective_scope,
            "key": key,
            "ttl_seconds": ttl_seconds,
        }
    except Exception as exc:
        _logger.exception("Unexpected error in save_agent_note")
        return _srv._error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")


def get_agent_context(
    printer_name: str | None = None,
    scope: str | None = None,
) -> dict:
    """Retrieve all stored agent memory for context.

    Call this at the start of a session to recall what you've learned
    about printers, materials, and past print outcomes.  Expired entries
    are automatically filtered out.  Each entry includes a ``version``
    field showing how many times it has been updated.

    Args:
        printer_name: If provided, retrieves printer-specific memory.
        scope: Filter by scope (e.g., ``"global"``, ``"fleet"``).
    """
    import kiln.server as _srv
    from kiln.persistence import get_db

    if err := _srv._check_auth("memory"):
        return err
    try:
        agent_id = os.environ.get("KILN_AGENT_ID", "default")
        effective_scope = f"printer:{printer_name}" if printer_name else scope
        entries = get_db().list_memory(agent_id, scope=effective_scope)
        return {"success": True, "agent_id": agent_id, "entries": entries, "count": len(entries)}
    except Exception as exc:
        _logger.exception("Unexpected error in get_agent_context")
        return _srv._error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")


def clean_agent_memory() -> dict:
    """Remove all expired agent memory entries.

    Entries with a TTL that has elapsed are permanently deleted.
    Returns the count of entries removed.
    """
    import kiln.server as _srv
    from kiln.persistence import get_db

    if err := _srv._check_auth("memory"):
        return err
    try:
        deleted = get_db().clean_expired_notes()
        return {
            "success": True,
            "deleted_count": deleted,
            "message": f"Cleaned {deleted} expired memory entries.",
        }
    except Exception as exc:
        _logger.exception("Unexpected error in clean_agent_memory")
        return _srv._error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")


# ---------------------------------------------------------------------------
# Plugin class — registers standalone functions as MCP tools.
# ---------------------------------------------------------------------------



def _plate_rooms(
    names: list[str], file_name: str | None, registry: Any, *, material: str | None = None,
) -> tuple[dict[str, dict] | None, str | None]:
    """``(plates, note)``: one plate block per printer from the fleet survey,
    read without a part (so ``has_room`` is "a clear plate Kiln has a record
    of"), or ``(None, why)`` when it was not read -- a plan below the fleet's
    (the plan's own sentence), or a call that got no answer.  Where the survey
    is not on this computer the plates are read HERE and judged on Kiln's
    servers, the way ``route_print_job`` asks them
    (:func:`kiln.plugins.fleet_tools._served_plates`).  *registry* resolves
    each name to its adapter, the same registry the door ranks from; a
    *material* named for the suggestions rides along.  Never raises."""
    if not names:
        return {}, None
    adapters: dict[str, Any] = {}
    for name in names:
        try:
            adapters[name] = registry.get(name)
        except Exception:  # noqa: BLE001 -- the survey says "not registered" in its own row
            continue
    job = {"file": file_name or "", "part": None, "sliced_gcode_path": None}
    try:
        from kiln.placement_fleet import for_fleet
    except ImportError:
        from kiln.plugins.fleet_tools import _served_plates

        return _served_plates(job, list(names), adapters, material=material)
    try:
        survey = for_fleet(job, names, adapters=adapters)
    except Exception as exc:  # noqa: BLE001 -- advisory: a survey that fails is a note, never an error
        _logger.debug("plate survey failed for suggestions: %s", exc)
        return None, "Kiln could not read the plates for these printers."
    if isinstance(survey, dict) and survey.get("ok"):
        plates = survey.get("plates")
        return (dict(plates) if isinstance(plates, dict) else {}), None
    gate = survey.get("gate") if isinstance(survey, dict) else None
    note = str(gate.get("error") or gate.get("message") or "") if isinstance(gate, dict) else ""
    return None, note or "Plate room was not read for these printers."


class _LearningToolsPlugin:
    """Cross-printer learning and persistent agent memory tools.

    Provides tools for recording print outcomes, querying learning
    insights, suggesting printers and settings, and managing agent
    memory that persists across sessions.
    """

    @property
    def name(self) -> str:
        return "learning_tools"

    @property
    def description(self) -> str:
        return "Cross-printer learning and agent memory tools"

    def register(self, mcp: Any) -> None:
        """Register learning and memory tools with the MCP server."""

        # Lazy imports — by the time register() runs, server.py is fully
        # initialized so these resolve without circular import issues.
        from kiln.persistence import get_db
        from kiln.server import _check_auth, _error_dict, _registry

        mcp.tool(annotations=destructive("Record a print outcome"))(record_print_outcome)
        mcp.tool(annotations=read_only("Recommend print settings"))(recommend_settings)
        mcp.tool(annotations=destructive("Save an agent note"))(save_agent_note)
        mcp.tool(annotations=read_only("Get agent memory"))(get_agent_context)
        mcp.tool(annotations=destructive("Clean agent memory"))(clean_agent_memory)

        @mcp.tool(annotations=read_only("Printer insights"))
        def get_printer_insights(
            printer_name: str,
            limit: int = 20,
        ) -> dict:
            """Query cross-printer learning insights for a specific printer.

            Returns success rates, failure mode breakdown, and per-material
            statistics based on previously recorded outcomes — plus any
            UNRESOLVED prints: jobs that started (or ended) while no Kiln
            process was watching, whose outcome nobody has settled yet.

            **Agent contract for ``unresolved_prints``**: these entries are
            waiting on the one witness the machine can't replace — the
            user, who has the part.  When the moment is natural (not
            mid-task), ask casually ("Your ashtray finished while Kiln
            wasn't watching — did it come out OK?") and settle the answer
            via ``record_print_outcome(job_id=..., outcome=...,
            determined_by="user_reported")``.  Never guess an outcome on
            the user's behalf; an unresolved print stays out of all
            success-rate math until someone who knows answers.

            **Agent contract for ``endings_to_ask_about``**: recent prints
            the printer stopped without a reason, or that someone stopped
            before they finished.  Only the person knows whether the part
            was coming out bad.  Each entry carries ``ask``: the question,
            and the exact ``record_print_outcome`` call for each thing they
            can say.  Ask once, at a natural moment, and never pick an
            answer for them.  The same block rides as ``ask_the_person`` on
            the tool that reports a print's ending.

            **Agent contract for ``after_print_questions``**: what prints
            that came out owe the person now the part is in their hand, each
            given once.  A block's ``question``, and each entry of its
            ``joints`` with its own ``question``, are asked as written;
            ``record`` maps each thing they can say to the exact call that
            records it, and ``job_id``, ``printer_id`` and ``material``
            beside it fill that call.  A block may carry one more under
            ``then``.  Ask once, when they have the part, and never pick an
            answer for them; what they do not answer is left alone.  The
            same block can ride as ``ask_the_person`` on the tool that
            reports a print's ending.

            **Agent contract for ``printer_question``**: one question about
            this printer itself, or ``null``.  ``seen``, ``check`` (when
            present) and ``question`` are sentences to say to the person as
            written; ``record`` maps each thing they can say to the exact
            ``set_machine_repair`` call that records it.  ``check_part``
            names the part ``check`` is about: offering that part's steps is
            not an answer.  Ask once, at a natural moment, and never pick an
            answer for them.  The same block can ride as ``ask_the_person``
            on the tool that reports a print's ending, when that ending owes
            no question of its own.

            A row carrying ``ending_said`` ("Stopped: power cut") is a stop,
            not a bad print: say those words to the person, never "failed".
            A row carrying ``repair_said`` is a bad print made while the
            printer was marked needs repair: say those words; it counts
            about the printer and not against the design or the material.

            ``insights.printer_own_history`` counts jobs Kiln only read off
            the printer's own log: it neither started nor watched them, and
            nobody told Kiln how the parts came out.  They are in no success
            rate.  Say them apart ("your printer's own log lists N earlier
            jobs, M ran to the end"), never as prints that succeeded.  A row
            of that kind carries ``ending_said`` with the same meaning.  If
            the person says how one came out, ``record_print_outcome`` with
            its ``job_id`` makes it count.

            **Note**: Insights are advisory.  They do NOT override safety limits
            or preflight checks.

            Args:
                printer_name: The printer to get insights for.
                limit: Maximum recent outcomes to include (default 20).
            """
            if err := _check_auth("learning"):
                return err
            try:
                insights = get_db().get_printer_learning_insights(printer_name)
                # The person's own list: every ending, a stop under its own words.
                recent = get_db().list_print_outcomes(
                    printer_name=printer_name, limit=limit, include_stops=True,
                )
                unresolved = get_db().list_unresolved_outcomes(
                    printer_name=printer_name, limit=limit,
                )

                # Confidence level based on sample size
                total = insights.get("total_outcomes", 0)
                if total < 5:
                    confidence = "low"
                elif total < 20:
                    confidence = "medium"
                else:
                    confidence = "high"

                return {
                    "success": True,
                    "printer_name": printer_name,
                    "insights": insights,
                    "recent_outcomes": [_with_plastic_said(row) for row in _with_ending_said(recent)],
                    "unresolved_prints": unresolved,
                    "endings_to_ask_about": (asks := _endings_to_ask_about(printer_name, limit)),
                    # One question at a time: an ending's own question
                    # comes first, and the printer's waits for a later read.
                    "printer_question": None if asks else _printer_question(printer_name),
                    "after_print_questions": _after_print_questions(printer_name),
                    "confidence": confidence,
                    "safety_notice": _LEARNING_SAFETY_NOTICE,
                }
            except Exception as exc:
                _logger.exception("Unexpected error in get_printer_insights")
                return _error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")

        @mcp.tool(annotations=read_only("Suggest a printer for a job"))
        def suggest_printer_for_job(
            file_hash: str | None = None,
            material_type: str | None = None,
            file_name: str | None = None,
        ) -> dict:
            """Suggest the best printer for a job based on historical outcomes.

            Rankings are based on success rates from previously recorded outcomes,
            optionally filtered by file hash or material type.  Cross-references
            the printer registry for current availability.

            **Note**: Suggestions are advisory.  They do NOT override safety limits
            or preflight checks.  Always run preflight validation before starting
            a print regardless of learning data.

            Each suggestion also says ``has_room``: whether that printer's plate,
            as Kiln's record has it, can take a print right now (a clear plate;
            a part still on it, or no record, is ``false``), with the plate
            block beside it.  Advisory, like the rest: the slice and start doors
            judge the real part against the real plate.  The plate reading is a
            fleet feature (Kiln Business), the same on every install; below
            its tier ``has_room`` is ``null`` and ``plate_note`` says so, once.
            When the plates could not be read (offline, signed out, no
            answer), ``has_room`` is ``null`` and ``plate_note`` says why.

            Args:
                file_hash: Optional hash of the file to match previous prints.
                material_type: Optional material type to filter by (e.g. ``"PLA"``).
                file_name: Optional file name (informational, not used for matching).
            """
            if err := _check_auth("learning"):
                return err
            try:
                ranked = get_db().suggest_printer_for_outcome(
                    file_hash=file_hash,
                    material_type=material_type,
                )

                # Cross-reference availability from registry
                try:
                    # Any name of an idle machine is available, the alias included.
                    idle = set()
                    for idle_name in _registry.get_idle_printers():
                        aliases = _registry.aliases_of(idle_name)
                        idle.update(aliases if isinstance(aliases, list) and aliases else [idle_name])
                except Exception as exc:
                    _logger.debug("Failed to get idle printers for ranking: %s", exc)
                    idle = set()

                suggestions = []
                for entry in ranked:
                    pname = entry["printer_name"]
                    rate = entry["success_rate"]
                    total = entry["total_prints"]
                    suggestions.append(
                        {
                            "printer_name": pname,
                            "success_rate": rate,
                            "total_prints": total,
                            "score": round(rate * (1 - 1 / (1 + total)), 2),
                            "reason": f"{int(rate * 100)}% success rate ({total} prints)",
                            "currently_available": pname in idle,
                        }
                    )

                # Sort by score descending
                suggestions.sort(key=lambda s: s["score"], reverse=True)

                # The plate beside the history: kiln-pro's fleet survey, one
                # row per suggested printer, advisory like everything here.
                plates, plate_note = _plate_rooms(
                    [s["printer_name"] for s in suggestions], file_name, _registry, material=material_type,
                )
                for entry in suggestions:
                    block = plates.get(entry["printer_name"]) if plates is not None else None
                    entry["has_room"] = bool(block.get("has_room")) if isinstance(block, dict) else None
                    entry["plate"] = block if isinstance(block, dict) else None

                total_outcomes = sum(e["total_prints"] for e in ranked)
                confidence = "low" if total_outcomes < 5 else ("medium" if total_outcomes < 20 else "high")

                return {
                    "success": True,
                    "suggestions": suggestions,
                    "plate_note": plate_note,
                    "query": {
                        "file_hash": file_hash,
                        "material_type": material_type,
                        "file_name": file_name,
                    },
                    "data_quality": {
                        "total_outcomes": total_outcomes,
                        "printers_with_data": len(ranked),
                        "confidence": confidence,
                    },
                    "safety_notice": _LEARNING_SAFETY_NOTICE,
                }
            except Exception as exc:
                _logger.exception("Unexpected error in suggest_printer_for_job")
                return _error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")

        @mcp.tool(annotations=destructive("Delete an agent note"))
        def delete_agent_note(
            key: str,
            scope: str = "global",
            printer_name: str | None = None,
        ) -> dict:
            """Remove a stored note or preference.

            Args:
                key: The key of the note to delete.
                scope: The scope namespace (default ``"global"``).
                printer_name: If provided, targets ``"printer:<name>"`` scope.
            """
            if err := _check_auth("memory"):
                return err
            try:
                agent_id = os.environ.get("KILN_AGENT_ID", "default")
                effective_scope = f"printer:{printer_name}" if printer_name else scope
                deleted = get_db().delete_memory(agent_id, effective_scope, key)
                if not deleted:
                    return _error_dict(
                        f"No memory entry found for key '{key}' in scope '{effective_scope}'.",
                        code="NOT_FOUND",
                    )
                return {"success": True, "key": key, "scope": effective_scope}
            except Exception as exc:
                _logger.exception("Unexpected error in delete_agent_note")
                return _error_dict(_plain_words.sentence(exc), code="INTERNAL_ERROR")

        _logger.debug("Registered learning and agent memory tools")


plugin = _LearningToolsPlugin()
