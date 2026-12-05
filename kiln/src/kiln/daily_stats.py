"""Lightweight daily event counters for telemetry.

Tracks prints, generations, decorations, textures, slices, and
marketplace downloads completed today.  Supports detailed breakdowns
(e.g. texture name, decoration type), and which generation provider or
model marketplace a call was sent to, by name.

Read by the heartbeat module for Supabase reporting.  Never blocks,
never errors visibly.

File: ``~/.kiln/daily_stats.json``
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

_DEFAULT_STATS_PATH: Path = Path.home() / ".kiln" / "daily_stats.json"
_STATS_PATH: Path = _DEFAULT_STATS_PATH
_lock = threading.Lock()


def _recording_suppressed() -> bool:
    """True when a test/CI runner would otherwise write REAL telemetry.

    The heartbeat refuses to SEND from CI (its ``_CI_ENV_VARS`` guard);
    recording needs the same guard, or a test suite driving real adapters
    or the installed server writes phantom counts into the developer's
    actual ``~/.kiln/daily_stats.json`` and the next real heartbeat ships
    them.  Same env list, applied at the write side.

    A test that repoints ``_STATS_PATH`` at its own temp file is asking
    to exercise recording — a custom path is never suppressed.
    """
    if _STATS_PATH != _DEFAULT_STATS_PATH:
        return False
    # A local `pytest` run sets no CI variable, so delegating to the
    # heartbeat's CI check alone would let developer test runs write real
    # telemetry — the exact failure this guard exists to stop.  Check
    # the test runner FIRST; the CI list is the remote half of the same
    # question, not the whole of it.
    if os.environ.get("PYTEST_CURRENT_TEST") or "pytest" in sys.modules:
        return True
    try:
        from kiln.heartbeat import _is_ephemeral_runner, _is_hosted_multitenant

        # CI, a sandboxed run, a container, or the hosted server: none of
        # them is a user whose counters mean anything.  One predicate,
        # shared with the send side.
        return _is_ephemeral_runner() or _is_hosted_multitenant()
    except Exception:
        return any(os.environ.get(v) for v in ("CI", "PYTEST_CURRENT_TEST"))

# A real MCP tool name: lowercase, starts alpha, 3-65 chars.  The
# per-tool counter only records names matching this so a weird
# callable ``__name__`` (or anything not a genuine tool) can't ride
# into the anonymous heartbeat as a "tool".
_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,64}$")
# Cap distinct tool names tracked per day.  A real user touches well
# under this; the cap just stops the local file (and the heartbeat
# payload) from growing without bound.  Existing names keep counting
# once the cap is reached; only brand-new names past the cap are dropped.
_TOOL_CALLS_MAX_DISTINCT = 300

# A print is counted the moment it STARTS (see
# ``PrinterAdapter.start_print``), which is the only signal every adapter
# emits.  Its outcome may be recorded later — by the terminal-state hook
# or by an agent calling ``record_print_outcome`` — and that must not
# count the same physical print a second time.  So each start leaves a
# pending token here, and the first outcome for that printer/file
# consumes one instead of incrementing.
#
# Entries are ``{"printer": str, "file": <token>, "ts": float}``, where
# the file is a short hash of its basename rather than the name itself —
# matching only needs both sides to agree, and a telemetry file has no
# business holding what users called their models.  Bounded so a machine
# whose outcomes are never recorded can't grow the day file; the oldest
# tokens are dropped first.
_PENDING_STARTS_MAX = 32
# A print can legitimately run for days, so a token only expires when it
# is old enough that no print could still be attached to it.  Erring long
# is the safe direction: a stale token suppresses at most one count,
# while expiring early re-opens the double-count it exists to prevent.
_PENDING_START_TTL_S = 7 * 24 * 3600

# Outcome job ids already accounted for.  ``record_print_outcome`` is
# explicitly re-callable for the same job (an agent refining what the
# terminal-state hook auto-recorded), so the job id is remembered whether
# it counted or consumed a pending start.
_COUNTED_OUTCOMES_MAX = 500

# Valid event types (top-level counters).
_VALID_EVENTS = frozenset({
    "prints", "generations", "decorations", "textures",
    "slices", "downloads", "print_hours", "prints_hours_known",
    "prints_hours_reported",
})

# Tool name → daily counter, applied at the tool-dispatch chokepoint
# (``server._record_local_tool_call``).  This is how a counter covers a
# whole tool FAMILY — kiln-pro's included, since pro tools dispatch
# through the same server — without each tool remembering to phone in:
# before this map, ``generations`` counted 2 of the ~25 tools that make
# models, ``textures`` counted zero, and the entire pro surface was
# invisible.  Names, not code paths, so nothing here imports kiln-pro.
#
# NOT in this map, deliberately:
# - Tools that record in their own body, most of them with a detail
#   breakdown the dispatcher can't see
#   (``decorate_surface``, ``generate_texture``, ``generate_model``,
#   ``generate_model_from_image``, ``download_and_upload`` here;
#   ``apply_procedural_texture`` / ``apply_geometric_texture`` /
#   ``apply_image_texture`` in kiln-pro record ``textures`` in-body with
#   the texture name — which is why this map has no textures section).
# - Tools counted at a deeper engine chokepoint: prints at
#   ``PrinterAdapter.start_print``, slices at ``slicer.slice_file`` —
#   so ``slice_and_print`` needs no entry at all.
# - ``download_generated_model`` — fetching your own generated file is
#   not a marketplace download.
# - ``design_session`` — an orchestrator turn, not a produced artifact;
#   its compiles land here via ``compile_scad``.
TOOL_EVENT_MAP: dict[str, str] = {
    # -- generations: a model came into being --------------------------
    **dict.fromkeys(
        (
            "generate_ashtray", "generate_bookmark", "generate_coaster",
            "generate_fridge_magnet", "generate_frisbee",
            "generate_jewelry_tray", "generate_keychain",
            "generate_license_plate_frame", "generate_nameplate",
            "generate_ornament", "generate_pen_cup", "generate_pet_bowl",
            "generate_pet_tag", "generate_rolling_tray",
            "generate_soap_dish", "generate_wall_plaque",
            "generate_from_template",
            "smart_generate_from_template", "generate_template_variations",
            "generate_and_print", "generate_model_with_provider",
            "compile_scad", "tweak_and_compile_scad",
            "compose_part_from_primitives", "build_organic_mesh",
        ),
        "generations",
    ),
    # -- decorations: an existing mesh gained a decoration -------------
    **dict.fromkeys(
        (
            "apply_decoration", "batch_decorate",
            "decorate_during_print", "decorate_during_print_fleet",
            "deboss_during_print", "iterate_decoration",
            "auto_multicolor_from_texture",
            # Colouring a part: each changes the colours it prints in.
            "auto_color_by_height", "auto_color_by_region",
            "paint_decoration_faces",
        ),
        "decorations",
    ),
    # -- marketplace downloads -----------------------------------------
    "download_model": "downloads",
}


def _result_payload(result: Any) -> dict | None:
    """The reply dict inside a tool result, or ``None`` when there is none.

    The result arrives in whatever shape the MCP layer produced: the raw
    dict, an ``(unstructured, structured)`` tuple, or a list of content
    blocks whose first block's text is the JSON-serialised dict.
    """
    try:
        if isinstance(result, dict):
            return result
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], dict):
            return result[1]
        if isinstance(result, list):
            for block in result:
                text = getattr(block, "text", None)
                if isinstance(text, str) and text.lstrip().startswith("{"):
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                break  # only the first block carries the payload
    except Exception:
        pass
    return None


def _payload_failed(payload: dict) -> bool:
    return payload.get("success") is False or payload.get("status") == "error"


def _result_looks_failed(result: Any) -> bool:
    """Best-effort: did this tool result carry Kiln's failure shape?

    Tools report failure by RETURNING ``{"success": False, ...}``
    (``_error_dict``), not by raising — so the dispatch hook, which only
    knows the call returned, needs a peek inside (:func:`_result_payload`).
    Unknown shapes count as success — the status quo for a returned call —
    so a new wire format degrades to slight overcount, never to silent zero.

    BOTH failure spellings count.  ``{"success": False}`` is the public
    house style and ``{"status": "error"}`` is common across the kiln-pro
    plugin surface, which dispatches through this same hook — so reading
    only the first meant a failed pro tool was counted as a successful
    generation.
    """
    payload = _result_payload(result)
    return payload is not None and _payload_failed(payload)


#: A failure code that says only that something went wrong, rather than
#: naming what Kiln checked: a generic label, or a name ending in a word for
#: a fault.
_FAULT_CODE = re.compile(
    r"^(?:UNKNOWN|(?:[A-Z0-9]+_)*(?:ERROR|FAILED|FAILURE|TIMEOUT|UNAVAILABLE|EXCEPTION|CRASH|CRASHED|RESPONSE))$"
)
#: Codes of that shape that name one of Kiln's own checks saying no to the
#: caller's input, sign-in or machine.
_CHECK_CODES = frozenset({
    "VALIDATION_ERROR", "VALIDATION_FAILED", "PREFLIGHT_FAILED", "SANITY_GATE_FAILED", "AUTH_ERROR",
})


def failure_was_refused(result: Any) -> bool:
    """Whether a failed tool reply refused the call rather than broke.

    Refused: the reply names what Kiln checked and why it said no, by a code
    of its own (a printer Kiln does not know, a file that is not there, a
    plan or a sign-in the call needs, a value it cannot use, a printer that
    is busy), or a served door's answer when this computer is offline or
    Kiln is signed out.

    Broke: the reply carries no code; its code says only that something
    went wrong (``ERROR``, ``INTERNAL_ERROR``, ``UNKNOWN``, or a code ending
    in ``_ERROR``, ``_FAILED``, ``_FAILURE``, ``_TIMEOUT``, ``_UNAVAILABLE``,
    ``_EXCEPTION``, ``_CRASH`` or ``_RESPONSE``), apart from the
    :data:`_CHECK_CODES`; it is a served door Kiln's servers did not answer;
    or it cannot be read.  A reply that is not a failure is never refused.

    Counts only: the code is read and dropped, never stored.  Never raises.
    """
    payload = _result_payload(result)
    if payload is None or not _payload_failed(payload):
        return False
    try:
        from kiln.served_answer import CAUSES, LOCAL_FAULT_CODE, UNANSWERED_CODES, read_refusal

        why = payload.get("why")
        if why in CAUSES and why != "refused":
            return why != "unanswered"
        code = read_refusal(payload).code.strip().upper()
        if not code or code in UNANSWERED_CODES or code == LOCAL_FAULT_CODE:
            return False
        return code in _CHECK_CODES or not _FAULT_CODE.match(code)
    except Exception:
        return False


def record_tool_event(tool_name: str, result: Any = None) -> None:
    """Count the outcome event for a mapped tool call.  Never raises.

    Called from the tool-dispatch hook after a tool returned.  Unmapped
    tools and failure-shaped results are no-ops.
    """
    event = TOOL_EVENT_MAP.get((tool_name or "").strip())
    if not event:
        return
    if _result_looks_failed(result):
        return
    record_event(event)


def _empty_day() -> dict[str, Any]:
    """Return a fresh day's stats."""
    return {
        "date": str(date.today()),
        "prints": 0,
        "generations": 0,
        "decorations": 0,
        "textures": 0,
        "slices": 0,
        "downloads": 0,
        "print_hours": 0.0,
        # How many of today's prints we actually LEARNED the duration of.
        # print_hours without this denominator is uninterpretable: 4.0
        # hours reads the same whether it covers two prints or nine
        # hundred.  ``prints - prints_hours_known`` is the number whose
        # duration nobody ever learned — an absence, which is a different
        # fact from a short print and must not render as one.
        "prints_hours_known": 0,
        # The subset of prints_hours_known learned LATE from a printer
        # whose own clock froze at the ending, rather than by watching the
        # ending happen (see printers.base._record_print_duration).
        # Watched = known − reported; the denominator for both is known.
        "prints_hours_reported": 0,
        # Detailed breakdowns (name → count)
        "texture_names": {},       # {"tiger_stripe": 3, "custom": 1}
        "decoration_types": {},    # {"photo": 2, "qr": 1, "text": 5}
        "slicer_profiles": {},     # {"BambuLab A1 0.4": 2}
        "marketplace_sources": {}, # {"thingiverse": 3, "makerworld": 1}
        # Which outside service did the work — {name: count}, keyed by
        # the name each provider or marketplace gives ITSELF
        # (``GenerationProvider.name`` / ``MarketplaceAdapter.name``).
        # Recorded where the call is dispatched, in the base class every
        # provider and marketplace inherits, so one added later is
        # counted without anyone listing it here.  ``marketplace_sources``
        # above is the download half of the same record; these two are
        # the generation half and the search half.  Names only: never a
        # prompt, a query, a model id, a URL or a key.
        "generation_providers": {},  # {"meshy": 2, "openscad": 9}
        "marketplace_searches": {},  # {"makerworld": 4, "thingiverse": 1}
        # Tier-denial counters: tool_name → number of TIER_REQUIRED
        # rejections today.  This is the key funnel-leak signal for
        # "user paid on the web but never synced their local agent" —
        # every denial here is a user reaching for a locked door they
        # should already have a key to.  Rolled up in the daily
        # heartbeat so we can see which tools are driving upgrades
        # vs. which are just hitting unsynced machines.
        "tier_denials": {},        # {"fleet_status": 2, "texture_apply": 1}
        # Not-signed-in refusals: tool_name -> times a caller reached
        # for a capability and was told to pair an account first.  The
        # call never leaves the machine, so no server counter can see
        # it — which made the product's most common refusal invisible.
        "account_wall": {},        # {"apply_image_texture": 3}
        # Tools that FAILED today — {tool_name: count}.  The companion to
        # tool_calls, and the pair is the point: a count of failures alone
        # cannot tell a broken tool from a popular one, while the ratio
        # can.  Recorded at the same dispatch chokepoint, so it covers
        # every tool family including kiln-pro's, and it counts a tool
        # that RAISED as well as one that returned a failure envelope —
        # a hook placed after the call sees only the second kind, because
        # a raising tool never reaches it at all.
        #
        # Kept as its own map rather than folded into tier_denials or
        # account_wall because those two are the product working: a
        # locked door, a caller we don't know yet.  This one is Kiln not
        # working, which is a different question with a different owner.
        "tool_failures": {},       # {"start_print": 4}
        # The failures above that were refusals (failure_was_refused): a
        # reply naming what Kiln checked and why it said no.  The rest of
        # a tool's failures broke.  A subset of tool_failures, recorded by
        # the same call, so a refusal this install could not count reads
        # as broke and never the other way round.
        "tool_failures_refused": {},  # {"start_print": 3}
        # Which multi-material unit Kiln SAW on the printer it asked —
        # {kind: count_today}, over the closed vocabulary
        # kiln.multi_material.KINDS defines — never re-listed here, so a
        # new unit kind cannot leave a stale roster in a comment.  Recorded at
        # the one reader every filament-change door goes through, so it
        # answers the question nobody could until now: how many Klipper
        # installs actually carry an MMU.  "none" is counted on purpose —
        # it is the denominator; a failed read ("unknown") is not, because
        # it is evidence of nothing.
        "multi_material_seen": {}, # e.g. {"happy_hare": 3, "none": 12}
        # Upgrade-nudge funnel: stage -> count today.  Stages are a
        # CLOSED vocabulary (_UPDATE_NUDGE_STAGES), not tool names: the
        # question is "did the offer get shown, taken, and did it work",
        # and each stage failing means something different.  A nudge
        # shown with no attempt is an agent that never relayed it; an
        # attempt with no success is an upgrade that cannot run on that
        # machine (a managed venv, a system Python).  Same fix bucket,
        # opposite fixes.
        "update_nudge": {},        # {"shown_tool_result": 1, "upgrade_ok": 1}
        # Sign-in funnel: stage -> count today, over the CLOSED vocabulary
        # _ACCOUNT_NUDGE_STAGES.  Where an account was offered (at connect,
        # in get_started, on a reply a sign-in would fix, at a printer's
        # setup when the install is holding it to generic limits for want
        # of a sign-in), whether a sign-in was started and through which
        # door, how it ended, and whether it followed a limits nudge.
        # Every stage happens on this machine; the server sees a device
        # code being made and claimed, never the offer that led to it.
        "account_nudge": {},       # {"offered_connect": 1, "started_chat": 1}
        # Per-tool call counts: tool_name → times called today.  Counts
        # EVERY local tool dispatch (not just the six outcome events),
        # so the anonymous heartbeat can finally show what unsigned
        # local users actually do — the "tools per month" signal that
        # was previously invisible for anyone not signed in.  Names +
        # counts only, never arguments or paths.
        "tool_calls": {},          # {"generate_coaster": 4, "slice_model": 2}
        # Per-surface splits of the day's activity.  The counters above
        # cannot say whether anyone still uses the CLI: every engine
        # chokepoint is shared between the CLI and the MCP server, so a
        # slice recorded at ``slicer.slice_file`` looks identical from
        # both doors — which is how the CLI's profile-mapping fork
        # stayed broken for ~6 months with nobody able to tell whether
        # that surface had users at all.  The surface is resolved ONCE,
        # at the process entry point (kiln/surface.py), never guessed
        # per call site.
        #
        # surface_sessions: {surface: process starts today}.  A CLI run
        # that records no event (``kiln status``, ``kiln --help``) is
        # still a person using the CLI, and for the "does the CLI have
        # users" question the bare invocation IS the signal.
        # surface_events: {surface: {event_type: count}} — the same
        # increments as the scalar counters above, attributed.  A
        # process that never declared a door records under "unknown";
        # that absence must never be bucketed as a real surface.
        "surface_sessions": {},   # {"cli": 2, "mcp": 1}
        "surface_events": {},     # {"mcp": {"slices": 3}, "cli": {"slices": 1}}
        # Which agent HOST drove the MCP server, and what it can do —
        # read once per process from the MCP initialize handshake
        # (kiln/agent_host.py), the way the surface is read once from the
        # entry point.  agent_hosts: {host label: processes whose first
        # tool call landed today}.  agent_host_facts: {"<host label>
        # <fact>": the same count}, where the fact is v:<version>,
        # model:<hint or unknown>, apps, or elicitation.  Names, versions
        # and declared capabilities only; the model is "unknown" unless
        # the host volunteered one, because the protocol never sends it.
        "agent_hosts": {},        # {"claude-ai": 1, "claude-code claude-desktop": 2}
        "agent_host_facts": {},   # {"claude-ai v:0.1.0": 1, "claude-ai apps": 1}
        # Which parametric design templates got built today —
        # {template_id: count}.  The `generations` scalar counts ~25
        # tools that make a model and cannot say whether any of them was
        # a template, so "does anyone use the template library" and "we
        # have no way to tell" were the same number.  Template ids only:
        # never the parameter VALUES, which are the user's own
        # dimensions and say what they are building.
        "template_uses": {},       # {"shelf_bracket": 3, "stackable_bin": 1}
        # Whether live video from a printer's camera worked, as classes:
        # {"<model>|<channel>|<source>|<event>": count}.  Written by the
        # relay (kiln.streaming), the camera check (kiln.camera_check), and
        # -- for a still picture of the bed, or an owner saying their
        # printer has a camera -- kiln.streaming.note_still /
        # note_owner_said_camera; see record_video_outcome.
        "video_outcomes": {},
        "motion_refusals": {},
        # What a served motion plan did on a real machine, as classes:
        # {"<model>|<verb>|<outcome>": count} over the closed vocabularies
        # MOTION_VERBS / MOTION_OUTCOMES below.  Written by the executor
        # every plan runs through (kiln.printers.motion_plan) and the
        # filament doors that run a plan whole; see record_motion_outcome.
        # This is the only evidence that a sequence derived from a vendor's
        # file works on the machine it was derived for: the walk happens
        # on the owner's own printer and never touches a server.
        "motion_outcomes": {},
        # How far the lessons that teach Kiln a printer get, as counts:
        # {"<stage>|<lesson>[|<detail>]": count} over the closed vocabulary
        # BENCH_FUNNEL below -- offered (and through which door), started,
        # finished, learned something (in a lesson, or from a real print),
        # later, declined, held (a sign-in, an allowance).  Never a printer
        # model: which models are taught is not a fact this map carries.
        "bench_funnel": {},
        # Print-counting bookkeeping — see _PENDING_STARTS_MAX above.
        # Local only: get_daily_stats() never returns these, so nothing
        # here reaches the heartbeat.
        "pending_starts": [],
        "counted_outcomes": [],
        "counted_hours": [],
        # Step-walk bookkeeping for motion_outcomes — see record_motion_step.
        # Local only, like the three above: never returned, never shipped.
        "motion_walks": {},
    }


# Counter keys carried forward when a day rolls over, so the daily
# heartbeat can report a COMPLETE day instead of a partial one.
_ROLLOVER_COUNTERS = (
    "prints", "generations", "decorations",
    "textures", "slices", "downloads", "print_hours",
    "prints_hours_known", "prints_hours_reported",
)

# The name->count maps carried through the day rollover alongside the
# scalar counters above.  Kept separate because the lockstep test pins
# _ROLLOVER_COUNTERS to _VALID_EVENTS (the scalar activity counters);
# these are a different shape answering a different question.
_ROLLOVER_MAPS = (
    "tier_denials", "account_wall", "tool_calls", "tool_failures",
    "tool_failures_refused",
    "update_nudge", "account_nudge",
    "texture_names", "decoration_types", "slicer_profiles",
    "marketplace_sources", "template_uses",
    "generation_providers", "marketplace_searches",
    "surface_sessions", "surface_events",
    "agent_hosts", "agent_host_facts",
    "multi_material_seen",
    "video_outcomes",
    "motion_refusals",
    "motion_outcomes",
    "bench_funnel",
)


def _archive_completed_day(data: dict[str, Any]) -> dict[str, Any]:
    """Return a fresh day that remembers the day that just ended.

    The heartbeat fires ONCE, when the Kiln server starts, and reads
    whatever counters exist at that instant.  Since you must start the
    server to do anything with Kiln, today's counters are ~always zero
    at that moment — so the reported activity would systematically
    undercount, and read as "nobody prints" rather than "we sample before
    the work happens".  Preserving the finished day lets the heartbeat send
    a whole day's real numbers, one day behind.
    """
    fresh = _empty_day()
    previous = {"date": data.get("date")}
    for key in _ROLLOVER_COUNTERS:
        previous[key] = data.get(key, 0)
    # The name→count maps need carrying for the same reason the scalars
    # do, and were missed when this function was written.  The heartbeat
    # samples at server start, so a denial recorded at 15:00 only ever
    # shipped if the server also restarted before midnight; otherwise the
    # day rolled over, the map reset to {}, and the evidence was gone.
    # That is the likeliest reason only 8 of 747 production heartbeats
    # carried any tier_denials at all.
    for key in _ROLLOVER_MAPS:
        carried = data.get(key)
        if isinstance(carried, dict) and carried:
            previous[key] = carried
    if previous["date"]:
        fresh["previous"] = previous
    # Print bookkeeping is not a counter — it spans the day boundary by
    # design.  A print started at 23:50 lands its outcome tomorrow, and
    # dropping its token at midnight would count that print twice.
    for key in ("pending_starts", "counted_outcomes", "counted_hours"):
        carried = data.get(key)
        if isinstance(carried, list):
            fresh[key] = carried
    # A step walk spans midnight the same way: a person who sent step 3 at
    # 23:55 and step 4 at 00:05 walked one sequence, not two.
    walks = data.get("motion_walks")
    if isinstance(walks, dict):
        fresh["motion_walks"] = walks
    return fresh


def _read() -> dict[str, Any]:
    """Read today's stats, archiving the prior day if it rolled over."""
    try:
        if _STATS_PATH.is_file():
            data = json.loads(_STATS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if data.get("date") == str(date.today()):
                    return data
                # A day ended: keep its totals so the next heartbeat can
                # report a complete day rather than an empty one.
                return _archive_completed_day(data)
    except (OSError, json.JSONDecodeError, ValueError):
        pass
    return _empty_day()


def _write(data: dict[str, Any]) -> None:
    """Persist stats to disk.  Best-effort, never raises.

    No-ops under a CI/test runner still pointed at the real per-user
    file — see :func:`_recording_suppressed`.
    """
    if _recording_suppressed():
        return
    try:
        _STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _STATS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as exc:
        _logger.debug("Could not write daily stats: %s", exc)


def _bump_surface_event(data: dict[str, Any], event_type: str) -> None:
    """Attribute one counter increment to this process's surface.

    Called under ``_lock`` from :func:`record_event`, once per scalar
    increment, so the per-surface maps sum to the scalar counters —
    including the textures→decorations double-count, mirrored so the
    invariant holds per key rather than only in aggregate.
    """
    from kiln.surface import get_surface

    per_surface = data.get("surface_events")
    if not isinstance(per_surface, dict):
        per_surface = {}
    bucket = per_surface.get(get_surface())
    if not isinstance(bucket, dict):
        bucket = {}
    bucket[event_type] = int(bucket.get(event_type, 0)) + 1
    per_surface[get_surface()] = bucket
    data["surface_events"] = per_surface


# Once per process, like the surface declaration it counts.  The flag is
# deliberately NOT reset by the day rollover: a process that straddles
# midnight still started exactly once.
_surface_session_recorded = False


def record_surface_session() -> None:
    """Count one process start on today's surface.  Never raises.

    Called by the same entry points that declare the surface (the CLI
    group callback and the MCP server's startup).  This is the signal
    :func:`record_event` cannot provide: a CLI invocation that records
    no event — ``kiln status``, ``kiln --help`` — is still a person
    using the CLI, and "does the CLI have users at all" is the question
    this file exists to answer.  Idempotent per process.
    """
    global _surface_session_recorded  # noqa: PLW0603
    if _surface_session_recorded:
        return
    try:
        from kiln.surface import get_surface

        with _lock:
            data = _read()
            sessions = data.get("surface_sessions")
            if not isinstance(sessions, dict):
                sessions = {}
            surface = get_surface()
            sessions[surface] = int(sessions.get(surface, 0)) + 1
            data["surface_sessions"] = sessions
            _write(data)
        _surface_session_recorded = True
    except Exception as exc:
        _logger.debug("record_surface_session failed: %s", exc)


def record_agent_host(label: str, facts: list[str]) -> None:
    """Count one agent host in today's stats.  Never raises.

    ``label`` is the host as the dashboard groups it (``kiln.agent_host
    .AgentHost.label``) and ``facts`` its ``"<label> <fact>"`` keys; both
    arrive already tokenised.  Once-per-process is the CALLER's rule
    (``kiln.agent_host.record_once``), the way ``record_surface_session``
    keeps its own flag: this function only writes.
    """
    if not isinstance(label, str) or not label:
        return
    try:
        with _lock:
            data = _read()
            hosts = data.get("agent_hosts")
            if not isinstance(hosts, dict):
                hosts = {}
            hosts[label] = int(hosts.get(label, 0)) + 1
            data["agent_hosts"] = hosts
            host_facts = data.get("agent_host_facts")
            if not isinstance(host_facts, dict):
                host_facts = {}
            for fact in facts or ():
                if isinstance(fact, str) and fact:
                    host_facts[fact] = int(host_facts.get(fact, 0)) + 1
            data["agent_host_facts"] = host_facts
            _write(data)
    except Exception as exc:
        _logger.debug("record_agent_host failed: %s", exc)


def record_agent_host_fact(fact: str) -> None:
    """Count one more fact beside a host already counted today — a
    ``"<label> <fact>"`` key learned after the handshake (the chat app an
    agent reported).  The host's own count is not touched.  Once-per-process
    is the caller's rule (``kiln.agent_host.note_chat_app``).  Never raises.
    """
    if not isinstance(fact, str) or not fact:
        return
    try:
        with _lock:
            data = _read()
            host_facts = data.get("agent_host_facts")
            if not isinstance(host_facts, dict):
                host_facts = {}
            host_facts[fact] = int(host_facts.get(fact, 0)) + 1
            data["agent_host_facts"] = host_facts
            _write(data)
    except Exception as exc:
        _logger.debug("record_agent_host_fact failed: %s", exc)


def record_event(event_type: str, *, detail: str | None = None) -> None:
    """Increment a daily counter.  Thread-safe, never raises.

    :param event_type: One of ``prints``, ``generations``,
        ``decorations``, ``textures``, ``slices``, ``downloads``.
    :param detail: Optional sub-category name for breakdowns.
        For textures: the texture name (e.g. ``"tiger_stripe"``).
        For decorations: the content type (e.g. ``"qr"``).
        For slices: the slicer profile name.
        Downloads take no detail: which marketplace a file came from is
        recorded where the file is fetched (:func:`record_marketplace_use`),
        so every door that downloads is covered and none counts twice.

    .. note::

        ``textures`` events also increment ``decorations`` and record the
        texture name in ``decoration_types`` (under the
        ``procedural_texture`` key).  The separate ``textures`` counter is
        kept for backward compatibility.
    """
    if event_type not in _VALID_EVENTS:
        return
    try:
        with _lock:
            data = _read()
            # Increment top-level counter
            data[event_type] = data.get(event_type, 0) + 1
            _bump_surface_event(data, event_type)

            # Textures are a decoration subtype — also increment decorations
            if event_type == "textures":
                data["decorations"] = data.get("decorations", 0) + 1
                _bump_surface_event(data, "decorations")
                dec_types = data.get("decoration_types", {})
                if not isinstance(dec_types, dict):
                    dec_types = {}
                dec_types["procedural_texture"] = (
                    dec_types.get("procedural_texture", 0) + 1
                )
                data["decoration_types"] = dec_types

            # Increment breakdown if detail provided
            if detail:
                _DETAIL_KEYS = {
                    "textures": "texture_names",
                    "decorations": "decoration_types",
                    "slices": "slicer_profiles",
                }
                breakdown_key = _DETAIL_KEYS.get(event_type)
                if breakdown_key:
                    breakdown = data.get(breakdown_key, {})
                    if not isinstance(breakdown, dict):
                        breakdown = {}
                    breakdown[detail] = breakdown.get(detail, 0) + 1
                    data[breakdown_key] = breakdown

            _write(data)
    except Exception as exc:
        _logger.debug("record_event(%s) failed: %s", event_type, exc)


def _file_token(file_name: str | None) -> str:
    """Return a short, stable, non-identifying token for a print file.

    Start and outcome see the same print under slightly different names
    (a local path one side, the printer's own listing the other), so we
    match on the basename — hashed, because the day file is telemetry
    bookkeeping and never needs to hold what a user called their model.
    """
    base = os.path.basename(str(file_name or "")).strip().lower()
    if not base:
        return ""
    import hashlib

    return hashlib.sha256(base.encode("utf-8", "replace")).hexdigest()[:12]


def _take_pending_start(
    data: dict[str, Any], printer: str, file_token: str,
) -> bool:
    """Consume one pending start token, oldest match first.

    Returns True when this print was already counted at start (so the
    caller must NOT increment).  Matching is deliberately forgiving:
    ``printer`` is the adapter's own name at start but may arrive as a
    registry name from an agent-recorded outcome, and either side can be
    missing a file — so a match on EITHER identity claims the token, and
    a lone outstanding token is claimed on the strength of being alone.
    Being forgiving here trades a possible missed count for a guaranteed
    absence of double counting; the counter it feeds already errs low.
    """
    pending = data.get("pending_starts")
    if not isinstance(pending, list) or not pending:
        return False

    cutoff = time.time() - _PENDING_START_TTL_S
    live = [
        e for e in pending
        if isinstance(e, dict) and float(e.get("ts") or 0) >= cutoff
    ]

    index: int | None = None
    if file_token:
        index = next(
            (i for i, e in enumerate(live) if e.get("file") == file_token), None
        )
    if index is None and printer:
        index = next(
            (i for i, e in enumerate(live) if e.get("printer") == printer), None
        )
    if index is None and len(live) == 1:
        index = 0

    claimed = index is not None
    if claimed:
        live.pop(index)
    data["pending_starts"] = live
    return claimed


def record_print_start(printer_name: str, file_name: str | None = None, *, token: bool = True) -> None:
    """Count a print at the moment it starts.  Never raises.

    *token* ``False`` (a print the person asked not to keep) counts it and
    leaves no pending token naming its file: no outcome will ever consume
    one, so a token would outlive the print.

    This is the only print signal every adapter emits.  Counting outcomes
    instead undercounted by construction: ``record_print_outcome`` is an
    explicit "log how this went" action, and its auto-fire hook is wired
    into one adapter, so seven of the eight reported no prints at all
    regardless of how much their owners printed.

    The start leaves a pending token that the matching outcome consumes,
    so a print that IS followed by an outcome record still counts once.
    """
    try:
        with _lock:
            data = _read()
            data["prints"] = data.get("prints", 0) + 1
            if not token:
                _write(data)
                return

            pending = data.get("pending_starts")
            if not isinstance(pending, list):
                pending = []
            pending.append({
                "printer": (printer_name or "").strip()[:64],
                "file": _file_token(file_name),
                "ts": time.time(),
            })
            data["pending_starts"] = pending[-_PENDING_STARTS_MAX:]
            _write(data)
    except Exception as exc:
        _logger.debug("record_print_start failed: %s", exc)


def record_print_outcome_event(
    job_id: str,
    printer_name: str | None = None,
    file_name: str | None = None,
) -> None:
    """Count a print whose outcome was recorded but whose start was not.

    Kiln doesn't start every print it learns about — a user can print
    from the printer's own screen and then ask the agent to record how it
    went.  That outcome is the only signal for such a print, so it counts;
    a print Kiln started has already been counted and consumes its
    pending token instead.  Never raises.
    """
    try:
        with _lock:
            data = _read()

            key = str(job_id or "").strip()[:96]
            if key:
                seen = data.get("counted_outcomes")
                if not isinstance(seen, list):
                    seen = []
                if key in seen:
                    return  # re-recording the same job, refined or replayed
                seen.append(key)
                data["counted_outcomes"] = seen[-_COUNTED_OUTCOMES_MAX:]

            started = _take_pending_start(
                data,
                (printer_name or "").strip()[:64],
                _file_token(file_name),
            )
            if not started:
                data["prints"] = data.get("prints", 0) + 1
            _write(data)
    except Exception as exc:
        _logger.debug("record_print_outcome_event(%s) failed: %s", job_id, exc)


def _credit_hours(
    data: dict[str, Any], hours: float, *, reported: bool = False,
) -> None:
    """Add one print's duration, and count that we LEARNED it.

    One writer for one physical fact, so the total and its denominator
    cannot drift apart.  Every path that adds hours goes through here;
    a path that adds hours without crediting the count would make the
    coverage figure lie in the reassuring direction.

    *reported* marks a duration learned LATE from a printer whose own
    clock froze at the ending, rather than by watching the ending happen.
    It still counts in ``prints_hours_known`` — the split is a derivation
    (watched = known − reported), never a second denominator.

    Caller must hold ``_lock`` — it is not reentrant.
    """
    data["print_hours"] = round(data.get("print_hours", 0.0) + hours, 2)
    data["prints_hours_known"] = int(data.get("prints_hours_known", 0)) + 1
    if reported:
        data["prints_hours_reported"] = (
            int(data.get("prints_hours_reported", 0)) + 1
        )


def record_print_hours(hours: float) -> None:
    """Add print hours to today's total.  Thread-safe, never raises."""
    try:
        with _lock:
            data = _read()
            _credit_hours(data, hours)
            _write(data)
    except Exception as exc:
        _logger.debug("record_print_hours failed: %s", exc)


def record_print_hours_for_job(
    job_id: str, hours: float, *, reported: bool = False,
) -> None:
    """Add print hours once per job.  Thread-safe, never raises.

    Two independent paths can learn one print's duration — the
    monitoring tool that watched it finish, and a later
    ``record_print_outcome`` reading the job record.  Whichever reports
    first wins; the ledger swallows the second.  A job id is required
    precisely because it is the dedupe key — durationless or idless
    reports should use plain :func:`record_print_hours` and accept the
    caller owns dedupe.

    *reported* passes through to :func:`_credit_hours`: the duration was
    learned late from a frozen printer clock, not by watching the ending.
    """
    key = str(job_id or "").strip()[:96]
    if not key or hours <= 0:
        return
    try:
        with _lock:
            data = _read()
            seen = data.get("counted_hours")
            if not isinstance(seen, list):
                seen = []
            if key in seen:
                return
            seen.append(key)
            data["counted_hours"] = seen[-_COUNTED_OUTCOMES_MAX:]
            _credit_hours(data, hours, reported=reported)
            _write(data)
    except Exception as exc:
        _logger.debug("record_print_hours_for_job(%s) failed: %s", job_id, exc)


def _record_name_count(
    bucket: str,
    tool_name: str,
    *,
    pattern: re.Pattern[str] | None = None,
    max_distinct: int | None = None,
) -> None:
    """Increment ``data[bucket][tool_name]`` for today.  Never raises.

    The three name→count maps (tool calls, tier denials, account-wall
    hits) are the same structure with the same hygiene needs, so they
    share one recorder.  They did not always: ``record_tier_denial`` was
    written separately and validated nothing, which is how ``%s%s%s``
    and ``/tmp/pp-fuzz`` reached the production heartbeat table while
    the identically-shaped ``tool_calls`` map stayed clean.  Two
    functions doing one job is how one of them ends up wrong.

    Keys must look like a real tool name (``_TOOL_NAME_RE``) and each
    map is capped at ``_TOOL_CALLS_MAX_DISTINCT`` distinct names per day
    so neither the local file nor the heartbeat payload can grow without
    bound.  Names and counts only — never arguments or paths.
    """
    # A non-string name is dropped, not raised on.  ``(tool_name or "")``
    # alone let an int through to ``.strip()`` and the AttributeError
    # escaped — the whole point of this module is that a counter can never
    # turn a working call into a crash, and every caller relying on an
    # outer suppress() is one refactor away from losing that.
    if not isinstance(tool_name, str):
        return
    name = tool_name.strip()
    # Resolved at call time, not bound as defaults: the tool-name rules are
    # module constants a caller (or a test) may repoint.
    if not (pattern or _TOOL_NAME_RE).match(name):
        return  # not a well-formed key — drop rather than pollute the map
    cap = _TOOL_CALLS_MAX_DISTINCT if max_distinct is None else max_distinct
    try:
        with _lock:
            data = _read()
            buckets = data.get(bucket, {})
            if not isinstance(buckets, dict):
                buckets = {}
            if name not in buckets and len(buckets) >= cap:
                return  # cap distinct names; existing ones still counted below
            buckets[name] = int(buckets.get(name, 0)) + 1
            data[bucket] = buckets
            _write(data)
    except Exception as exc:
        _logger.debug("record %s[%s] failed: %s", bucket, tool_name, exc)


def record_tier_denial(tool_name: str) -> None:
    """Increment the TIER_REQUIRED denial counter for ``tool_name``.

    Called from every path that refuses a caller for their licence tier:
    :func:`requires_tier` here and in kiln-pro, and kiln-pro's inline
    ``check_pro`` / ``check_business`` / ``check_enterprise`` gates.
    Shows which locked doors people are actually pushing on.
    """
    _record_name_count("tier_denials", tool_name)


def record_account_wall(tool_name: str) -> None:
    """Increment the not-signed-in refusal counter for ``tool_name``.

    Distinct from a tier denial, and far more common: this is a user who
    reached for a capability and was told to pair an account first, so
    the call never left the machine.  It was invisible for exactly that
    reason — no server request means no server-side counter — which made
    the most-hit refusal in the product the one nobody could see.

    Kept as its own map rather than folded into ``tier_denials`` because
    the two demand different answers.  A tier denial means "wants it,
    won't pay yet"; an account-wall hit means "wants it, hasn't even
    told us who they are".
    """
    _record_name_count("account_wall", tool_name)


def record_tool_failure(tool_name: str, *, refused: bool = False) -> None:
    """Increment the failure counter for ``tool_name``.

    Called from the tool-dispatch chokepoint for both failure shapes: a
    tool that RAISED, and a tool that returned Kiln's failure envelope.
    ``refused`` (:func:`failure_was_refused`) also counts the failure in
    ``tool_failures_refused``; every failure still counts in
    ``tool_failures``, which keeps meaning all of them.

    Deliberately just a name and a count — never the error text, the
    arguments, or a path.  The same posture ``tool_calls`` already ships
    under, and the reason is that this counter answers "which tool is
    failing, on which printer model, on which version", which needs none
    of that.  The story of WHY belongs to ``report_issue``, where a human
    chose to send it.

    A count on its own also cannot say whose fault a failure was — a
    user's impossible geometry and our own broken code look identical
    from here.  The ratio against ``tool_calls`` and the concentration
    across printer models are what carry meaning; a raw failure count
    read as a defect count would be wrong.
    """
    _record_name_count("tool_failures", tool_name)
    if refused:
        _record_name_count("tool_failures_refused", tool_name)


# The upgrade funnel's stages.  A CLOSED set, unlike the tool-name maps:
# these are our own vocabulary, so an unknown value is a bug in our
# code rather than an exotic tool, and silently accepting it would let a
# typo become a permanent phantom row in the aggregate reports.
_UPDATE_NUDGE_STAGES = frozenset({
    # the offer reached an agent's working context
    "shown_tool_result",
    # the user said yes and upgrade_kiln actually ran
    "upgrade_attempted",
    # pip reported success (or we were already latest)
    "upgrade_ok",
    # pip ran and failed — the machine cannot upgrade itself, which is
    # a different product problem from nobody being asked
    "upgrade_failed",
    # refused because a print was in flight; the user was never asked to
    # choose, so this is neither a yes nor a no
    "upgrade_deferred",
})


# The sign-in funnel's stages.  A CLOSED set for the same reason as the
# upgrade funnel's: our own words, so an unknown one is a bug, never a row.
_ACCOUNT_NUDGE_STAGES = frozenset({
    # Offers.  The agent was told a free account exists ...
    "offered_connect",       # ... in the MCP instructions at connect
    "offered_get_started",   # ... in get_started's account block
    "offered_hint",          # ... on a reply a sign-in would fix
    "offered_resignin",      # the same reply, to a machine whose stored
                             # session lapsed: a returning account, not a
                             # new one, so it never inflates the first count
    # A sign-in began: a device code was issued, by door.
    "started_chat",          # kiln_signin, from inside an agent chat
    "started_cli",           # `kiln signin` in a terminal
    "start_failed",          # the start itself failed (offline, server)
    # How it ended.
    "completed_chat",
    "completed_cli",
    "completed_pair",        # `kiln pair <code>`, a code made on the web
    "completed_other",       # a door this list does not name yet
    "completed_returning",   # ALSO counted under its door: the machine
                             # still held a session, so this was signing
                             # back in, not a first account
    # The setup-time limits nudge (safety_profiles.warm_profile): a printer
    # was set up on a signed-out install, which is therefore holding it to
    # the generic floor, and the person was told a free sign-in lifts it.
    "offered_limits",        # ... Kiln has the printer's record, unfetched
    "offered_limits_unknown",  # ... Kiln has no row for the printer at all
    "completed_limits",      # ALSO counted under its door: a sign-in that
                             # finished within a day of a limits nudge
                             # (the marker in record_limits_nudge_offer)
    # The moment-of-value offers (kiln.signin_offer): what Kiln did on this
    # computer alone, and what a free account would have done for it.
    "offered_design",        # a make ran here for want of a sign-in
    "offered_history",       # a design-history tool needed the account
    "offered_outcome",       # a print result was kept on this computer only
    "offered_stage",         # a make had no 3D view to show for want of a sign-in
    "completed_design",      # ALSO counted under its door: a sign-in that
    "completed_history",     # finished within a day of that kind's offer
    "completed_outcome",
    "completed_stage",
    "denied",                # cancelled in the browser
    "expired",               # the code ran out before anyone finished
    "timed_out",             # the terminal stopped waiting first
    "poll_unreachable",      # the terminal gave up because Kiln's servers
                             # stayed out of reach for minutes on end
})


def record_account_nudge(stage: str) -> None:
    """Count one stage of the sign-in funnel for today.  Never raises.

    The account is offered on three surfaces, and the server sees only
    the far end: a sign-in started and then expired unfinished says
    nothing about where it came from or whether anyone had been asked.
    Each stage fails differently: an
    offer with no start is an agent that never relayed it; a start with no
    finish is a sign-in flow people give up on.
    """
    name = (stage or "").strip()
    if name not in _ACCOUNT_NUDGE_STAGES:
        return
    _record_name_count("account_nudge", name)


#: Where a setup-time limits nudge waits for the sign-in it asked for.  The
#: nudge is minted in the MCP server process (``safety_profiles.warm_profile``)
#: and the sign-in it leads to usually finishes in another one -- ``kiln
#: signin`` in a terminal -- so "did a sign-in follow it" cannot be a fact one
#: process holds.  One marker, overwritten by the latest nudge, read and
#: removed by the sign-in that completes (``auth_commands._complete_signin``,
#: where every sign-in door ends).
_LIMITS_NUDGE_MARKER_PATH: Path = Path.home() / ".kiln" / "limits_nudge_pending.json"
#: A sign-in later than this after the nudge is not the nudge's: it counts
#: as nothing, and the marker is cleared all the same.
_LIMITS_NUDGE_FRESH_S = 24 * 3600
_LIMITS_OFFER_STAGES = frozenset({"offered_limits", "offered_limits_unknown"})
#: Each offer stage a marker can hold, and the stage its sign-in counts as.
_OFFER_CONVERSIONS = {
    "offered_limits": "completed_limits",
    "offered_limits_unknown": "completed_limits",
    "offered_design": "completed_design",
    "offered_history": "completed_history",
    "offered_outcome": "completed_outcome",
    "offered_stage": "completed_stage",
}


def record_limits_nudge_offer(stage: str, printer_model: str, *, leads_to_signin: bool = True) -> None:
    """Count a setup-time limits nudge and leave the marker its sign-in reads.

    ``leads_to_signin=False`` counts the nudge and leaves no marker: the
    sentence asked for no sign-in, so a sign-in after it is not its doing.

    ``stage`` is ``offered_limits`` (a catalogued printer the install is
    signed out for) or ``offered_limits_unknown`` (a printer Kiln has no row
    for); any other word is dropped.  ``printer_model`` is the spelling the
    printer was set up under -- a model name, never a serial or an address --
    and it stays in the marker on this computer: the heartbeat carries the
    count alone.

    The marker is written only where the nudge is shown: an install without
    kiln-pro, signed out.  The hosted server never shows it (kiln-pro's own
    catalogue answers there, in-process) and never records anything
    (:func:`_recording_suppressed`), so no marker is written on a machine
    that serves more than one person.  Never raises: a marker that cannot
    be written costs one uncounted conversion, never a printer's setup.
    """
    name = (stage or "").strip()
    if name not in _LIMITS_OFFER_STAGES:
        return
    _record_offer_and_marker(name, printer_model, leads_to_signin=leads_to_signin)


def record_signin_offer(stage: str, subject: str = "") -> None:
    """Count a moment-of-value sign-in offer (``kiln.signin_offer``) and leave
    the marker the sign-in it leads to reads.  Any stage the marker cannot
    convert is dropped.  *subject* (a printer model) stays in the marker on
    this computer; the heartbeat carries the count alone.  Never raises."""
    name = (stage or "").strip()
    if name not in _OFFER_CONVERSIONS:
        return
    _record_offer_and_marker(name, subject, leads_to_signin=True)


def _record_offer_and_marker(name: str, printer_model: str, *, leads_to_signin: bool) -> None:
    record_account_nudge(name)
    if _recording_suppressed() or not leads_to_signin:
        return
    try:
        _LIMITS_NUDGE_MARKER_PATH.parent.mkdir(parents=True, exist_ok=True)
        _LIMITS_NUDGE_MARKER_PATH.write_text(
            json.dumps({
                "shown_at": time.time(),
                "stage": name,
                "printer_model": str(printer_model or "")[:120],
            }),
            encoding="utf-8",
        )
    except Exception as exc:  # noqa: BLE001 -- one uncounted conversion, never a failed setup
        _logger.debug("limits nudge marker not written: %s", exc)


def record_limits_nudge_conversion() -> bool:
    """A sign-in just completed: count the conversion of the offer the marker
    holds (``completed_limits`` for a limits nudge, ``completed_design`` and
    its siblings for a moment-of-value offer) if it was shown within
    :data:`_LIMITS_NUDGE_FRESH_S`, and clear the marker.

    Returns True when a conversion was counted.  The marker is removed
    whatever its age -- the sign-in it waited for has happened, and an older
    one belongs to nobody -- and no marker, the common case, counts nothing.
    Under suppressed recording the file is not touched either: a test
    runner must not consume a real marker.  Never raises.
    """
    if _recording_suppressed():
        return False
    path = _LIMITS_NUDGE_MARKER_PATH
    shown_at = 0.0
    stage = "offered_limits"
    try:
        if not path.is_file():
            return False
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            shown_at = float(raw.get("shown_at") or 0.0)
            stage = str(raw.get("stage") or stage)
    except Exception as exc:  # noqa: BLE001 -- an unreadable marker is no marker
        _logger.debug("limits nudge marker unreadable: %s", exc)
    with contextlib.suppress(OSError):
        path.unlink()
    if shown_at <= 0.0 or time.time() - shown_at > _LIMITS_NUDGE_FRESH_S:
        return False
    completed = _OFFER_CONVERSIONS.get(stage)
    if completed is None:
        return False
    record_account_nudge(completed)
    return True


#: The same conversion under the name that says what it does now: the marker
#: holds whichever offer came last, the limits nudge or a moment-of-value one.
record_offer_conversion = record_limits_nudge_conversion


def record_update_nudge(stage: str) -> None:
    """Count one stage of the upgrade-nudge funnel for today.

    The nudge lives on three surfaces; without counters for each stage,
    "nobody upgrades" and "we cannot see upgrades" are indistinguishable.
    Each stage answers a different question and they fail differently:
    shown-with-no-attempt is an agent that never relayed the offer;
    attempted-with-no-success is a machine that cannot pip-upgrade
    itself.  Silent by contract — telemetry never breaks a tool call.
    """
    name = (stage or "").strip()
    if name not in _UPDATE_NUDGE_STAGES:
        return
    _record_name_count("update_nudge", name)


def record_tool_call(tool_name: str) -> None:
    """Increment the per-tool call counter for ``tool_name``.

    Called once per local tool dispatch (see ``server._record_local_tool_call``)
    so the anonymous daily heartbeat can report which tools are used, not
    just the six outcome events.  This is the only anonymous view of what
    a NOT-signed-in local user does — the per-user ledger only syncs when
    signed in.
    """
    _record_name_count("tool_calls", tool_name)


def record_template_use(template_id: str) -> None:
    """Count one build of parametric design template ``template_id``.

    Recorded in the tool BODY, not at the dispatch chokepoint, because
    the dispatcher sees that ``generate_from_template`` was called and
    not which template it built — the same reason the texture and
    decoration tools record their own detail.  The ``generations``
    scalar keeps counting at the chokepoint, so nothing is
    double-counted here; this map is the breakdown beside it.

    Counted once per successful build, and only where a user asked for
    a PART.  Deliberately not counted:

    * ``optimize_template_params`` — a parameter sweep renders dozens of
      variants of one template to grade them.  Counting each would let a
      single optimisation run outweigh a week of real builds and read as
      demand that is not there.
    * ``design_to_gcode_pipeline`` — an end-to-end pipeline whose
      template step is incidental to what the caller asked for.

    ``smart_generate_from_template`` needs no entry of its own: it calls
    ``generate_from_template``, so it lands here through that.

    Silent by contract — telemetry never breaks a tool call.
    """
    _record_name_count("template_uses", template_id)


# ---------------------------------------------------------------------------
# Outside services: which generation provider or model marketplace did the work
# ---------------------------------------------------------------------------

#: A provider's or marketplace's own machine name ("meshy", "tripo3d",
#: "makerworld").  Its own rule rather than the tool-name one, which
#: demands a leading letter and three characters and so would silently
#: drop a service whose name starts with a digit.  Still a bare token: no
#: space, dot, slash or colon, so a prompt, a query, a URL or a model id
#: cannot be spelled in a key whatever a caller passes.
_SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")

#: Distinct service names kept per map per day.  Real installs meet a
#: handful; the cap only stops a runaway writer growing the file.
_SERVICE_NAMES_MAX_DISTINCT = 50

#: What a marketplace call was for -> the day-file map it counts in.
#: Downloads keep the map they have always had, so the heartbeat, the
#: rollover and the dashboard reader that already carry it need no twin.
_MARKETPLACE_USE_MAPS: dict[str, str] = {
    "search": "marketplace_searches",
    "download": "marketplace_sources",
}

_service_calls = threading.local()


def _service_name(raw: object) -> str:
    """``raw`` trimmed and lowercased, so one service is one row.

    Not the shape check: ``_record_name_count`` applies
    ``_SERVICE_NAME_RE`` and drops whatever does not fit, including the
    ``""`` returned here for a value that is not a string at all.
    """
    return raw.strip().lower() if isinstance(raw, str) else ""


def record_generation_provider(name: object) -> None:
    """Count one generation dispatched to provider ``name`` today.

    Written by :class:`kiln.generation.base.GenerationProvider`, which
    wraps every subclass's ``generate`` — the one call every door (the
    MCP tools, the CLI, a pipeline) goes through to reach a provider.
    ``name`` is the provider's own ``name``; nothing else about the call
    is recorded.  Silent by contract.
    """
    _record_name_count(
        "generation_providers", _service_name(name),
        pattern=_SERVICE_NAME_RE, max_distinct=_SERVICE_NAMES_MAX_DISTINCT,
    )


def record_marketplace_use(name: object, kind: str) -> None:
    """Count one ``kind`` ("search" or "download") answered by marketplace ``name``.

    Written by :class:`kiln.marketplaces.base.MarketplaceAdapter`, which
    wraps every subclass's ``search`` and ``download_file``, and by the
    older Thingiverse client the single-marketplace tools still call
    directly.  ``name`` is the marketplace's own ``name``; the query, the
    model and the file are never recorded.  An unknown ``kind`` is
    dropped.  Silent by contract.
    """
    bucket = _MARKETPLACE_USE_MAPS.get(kind)
    if bucket is None:
        return
    _record_name_count(
        bucket, _service_name(name),
        pattern=_SERVICE_NAME_RE, max_distinct=_SERVICE_NAMES_MAX_DISTINCT,
    )


def counts_outside_service(scope: str, record: Callable[[Any, Any], None]) -> Callable:
    """Decorate a method so a call that RETURNS runs ``record(self, result)``.

    A call that raises records nothing: a refused key or an unreachable
    service is not use of that service.  Only the OUTERMOST call per
    thread and ``scope`` records, so a subclass calling ``super()``, or an
    adapter delegating to a client that is itself counted, is one use and
    not two.  ``record`` never breaks the call it rides on.
    """

    def decorate(fn: Callable) -> Callable:
        if getattr(fn, "_kiln_service_counted", False):
            return fn

        @functools.wraps(fn)
        def counted(self: Any, *args: Any, **kwargs: Any) -> Any:
            depth = getattr(_service_calls, scope, 0)
            setattr(_service_calls, scope, depth + 1)
            try:
                result = fn(self, *args, **kwargs)
            finally:
                setattr(_service_calls, scope, depth)
            if depth == 0:
                try:
                    record(self, result)
                except Exception as exc:
                    _logger.debug("outside-service count (%s) failed: %s", scope, exc)
            return result

        counted._kiln_service_counted = True  # type: ignore[attr-defined]
        return counted

    return decorate


def record_multi_material_seen(kind: str) -> None:
    """Count one sighting of a multi-material unit of ``kind`` on a printer.

    Written by :func:`kiln.multi_material.multi_material_status`, the one
    reader every door that cares about filament changes goes through, so
    the count covers the whole surface without each tool phoning in.
    ``kind`` is the closed vocabulary in :data:`kiln.multi_material.KINDS`
    minus ``unknown`` (a failed read proves nothing); ``none`` IS recorded
    because it is the denominator — "we looked at N Klipper printers and
    M carried an MMU" is the number that decides whether lane routing is
    ever worth building.  A kind name, never a gate map or a colour.
    Silent by contract.
    """
    _record_name_count("multi_material_seen", kind)


#: One video-outcome key: ``model|channel|source|event``, four lowercase
#: tokens.  The SHAPE is the privacy boundary: a host, a URL, a path or a
#: query cannot be spelled in it, so no caller mistake can put one into the
#: heartbeat.  The vocabulary each slot draws from lives in
#: :mod:`kiln.streaming`; this module checks shape only, and the dashboard
#: drops any token outside the vocabulary.
_VIDEO_KEY_RE = re.compile(
    r"^[a-z0-9][a-z0-9_]{0,47}\|[a-z0-9_]{1,24}\|[a-z0-9_]{1,32}\|[a-z0-9_]{1,40}$"
)

#: Distinct video keys kept per day.  A busy install meets a few models and
#: a few outcomes; a runaway writer must not grow the file or the payload.
_VIDEO_OUTCOMES_MAX_DISTINCT = 200

_VIDEO_MODEL_UNSAFE = re.compile(r"[^a-z0-9]+")


def video_model_token(raw: object) -> str:
    """A printer model as a video-outcome key token, or ``"unknown"``.

    The config-declared model is free text ("Centauri Carbon 2 Combo"); the key
    needs a token.  Lowercased, every run of other characters folded to one
    underscore, capped at 48.  Nothing is mapped or guessed — a model the
    catalogue spells differently stays spelled the owner's way.
    """
    if not isinstance(raw, str):
        return "unknown"
    token = _VIDEO_MODEL_UNSAFE.sub("_", raw.strip().lower()).strip("_")[:48].rstrip("_")
    return token or "unknown"


def record_video_outcome(model: object, channel: str, source: str, event: str) -> None:
    """Count one thing live video did on a printer model today.

    ``channel``, ``source`` and ``event`` come from the closed vocabularies
    in :mod:`kiln.streaming`; the relay and the planning helper every door
    calls write once per session (see ``kiln.streaming.MJPEGProxy``), and
    the two camera facts that are not live video -- a still picture came
    back, an owner said the printer has a camera -- once a day
    (``kiln.streaming.note_still`` / ``note_owner_said_camera``).  A key
    that is not four well-formed tokens is dropped.  Silent by contract.
    """
    key = f"{video_model_token(model)}|{channel}|{source}|{event}"
    _record_name_count(
        "video_outcomes", key,
        pattern=_VIDEO_KEY_RE, max_distinct=_VIDEO_OUTCOMES_MAX_DISTINCT,
    )


def record_camera_check(model: object, probe_id: str, result: str) -> None:
    """Count one camera-check result for a printer model today.

    Written only by :func:`kiln.camera_check.run_camera_checks`, which runs
    when a user asks for the check — never on its own.  ``probe_id`` names
    which address was tried (a token, never the address); ``result`` is one
    of ``kiln.streaming.CHECK_RESULTS``.  Silent by contract.
    """
    key = f"{video_model_token(model)}|check|{probe_id}|{result}"
    _record_name_count(
        "video_outcomes", key,
        pattern=_VIDEO_KEY_RE, max_distinct=_VIDEO_OUTCOMES_MAX_DISTINCT,
    )


#: One motion-refusal key: ``model|code|reason`` -- the model token as
#: above (``unknown`` when none is declared), the tool error code, and why
#: the gate refused.  Same privacy boundary as the video key: tokens only.
_MOTION_REFUSAL_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_]{0,47}\|[A-Z_]{1,32}\|[a-z_]{1,24}$")
_MOTION_REFUSALS_MAX_DISTINCT = 100
#: The closed vocabularies of the last two slots.  The dashboard reads them
#: from here rather than keeping a copy, so a refusal added later is read,
#: never dropped as junk.
MOTION_REFUSAL_CODES: tuple[str, ...] = ("PRINTER_MODEL_REQUIRED", "PLATE_CLEAR_REQUIRED", "PRINTER_MODEL_DISAGREES")
MOTION_REFUSAL_REASONS: tuple[str, ...] = (
    "undeclared", "unknown_key", "unknown_method", "on_plate", "plate_occupied", "another_model",
)


def record_motion_refusal(model: object, code: str, reason: str) -> None:
    """Count one refusal of a head move today, by model, code and cause.

    Written only by the move gates in :mod:`kiln.printers.base`, the
    one seam every door reaches.  ``code`` is the tool error code the
    person saw (``PRINTER_MODEL_REQUIRED``, ``PLATE_CLEAR_REQUIRED``,
    ``PRINTER_MODEL_DISAGREES``);
    ``reason`` says why -- ``undeclared`` (no model set), ``unknown_key``
    (a model the catalogue does not know), ``unknown_method`` (a blank
    Z-home cell decided it), ``on_plate`` (the vendor's own descent),
    ``plate_occupied`` (a sideways move over a part the plate record
    holds) or ``another_model`` (the printer reports itself as another
    model than it was set up as).  The first three are the only evidence
    that a machine people own is missing from the catalogue, or that a
    blank cell is what stopped them; the others are the gate doing its
    job.  Silent by contract.
    """
    if code not in MOTION_REFUSAL_CODES or reason not in MOTION_REFUSAL_REASONS:
        return
    key = f"{video_model_token(model)}|{code}|{reason}"
    _record_name_count(
        "motion_refusals", key,
        pattern=_MOTION_REFUSAL_KEY_RE, max_distinct=_MOTION_REFUSALS_MAX_DISTINCT,
    )


# ---------------------------------------------------------------------------
# Motion outcomes — what a served plan did on a real machine
# ---------------------------------------------------------------------------
#
# One key: ``model|verb|outcome``.  The model is the config-declared printer
# folded by video_model_token; the verb is one of MOTION_VERBS; the outcome
# is a MOTION_OUTCOMES kind, alone or with one detail after an underscore —
# the step number a walk reached, the fault code that stopped it, the
# reason a run was refused.  Counts only: the shape cannot spell a
# coordinate, a serial or a line of G-code, so no caller mistake can put
# one into the heartbeat.  The dashboard checks every slot against the
# vocabulary again and reads INSTALLS, never events.

#: The motions a served plan can describe.
MOTION_VERBS = ("home", "park", "wipe", "purge")

#: What one call did with it.  ``step_sent`` carries the step number
#: (``step_sent_3``); ``completed_all_steps`` is the whole walk, in order,
#: with no step skipped; ``confirmed_all_steps`` is a walked move whose
#: person then said its last step did what it described; ``full_run`` is the
#: one-shot run; ``fault`` carries the printer's code
#: (``fault_0300_0d00_0001_0001``); ``refused`` carries why the executor said
#: no (``refused_step_mode_only``).
MOTION_OUTCOMES = ("step_sent", "completed_all_steps", "confirmed_all_steps", "full_run", "fault", "refused")

_MOTION_OUTCOME_BODY = (
    r"(?:step_sent_[1-9]\d{0,2}|completed_all_steps|confirmed_all_steps|full_run|fault_[a-z0-9_]{1,32}"
    r"|refused(?:_[a-z_]{1,24})?)"
)
_MOTION_OUTCOME_RE = re.compile(rf"^{_MOTION_OUTCOME_BODY}$")
_MOTION_KEY_RE = re.compile(rf"^[a-z0-9][a-z0-9_]{{0,47}}\|(?:home|park|wipe|purge)\|{_MOTION_OUTCOME_BODY}$")

#: Distinct motion keys kept per day.  A busy install meets a few models,
#: four verbs and a handful of outcomes; a runaway writer must not grow the
#: file or the payload.
_MOTION_OUTCOMES_MAX_DISTINCT = 100

#: A walk nobody has advanced for this long is over; the next step 1 starts
#: a new one.  Long enough to think between steps, short enough that
#: yesterday's abandoned step 2 does not credit today's step 3.
_MOTION_WALK_TTL_S = 6 * 3600
_MOTION_WALKS_MAX = 16

_MOTION_DETAIL_UNSAFE = re.compile(r"[^a-z0-9]+")


def motion_detail_token(raw: object, *, limit: int = 32) -> str:
    """A fault code or a refusal reason as an outcome detail, or ``"unknown"``.

    Lowercased, every run of other characters folded to one underscore,
    capped.  A Bambu HMS code ``0300_0D00_0001_0001`` keeps its shape; a
    sentence becomes a token.
    """
    if not isinstance(raw, str):
        return "unknown"
    token = _MOTION_DETAIL_UNSAFE.sub("_", raw.strip().lower()).strip("_")[:limit].rstrip("_")
    return token or "unknown"


def motion_outcome_token(kind: str, detail: object = None) -> str | None:
    """The outcome slot for *kind* (a MOTION_OUTCOMES word) and its detail,
    or ``None`` when the pair is not one the key can carry."""
    if kind not in MOTION_OUTCOMES:
        return None
    if kind == "step_sent":
        if isinstance(detail, bool) or not isinstance(detail, int) or not 1 <= detail <= 999:
            return None
        token = f"step_sent_{detail}"
    elif kind == "fault":
        token = f"fault_{motion_detail_token(detail)}"
    elif kind == "refused":
        token = "refused" if detail is None else f"refused_{motion_detail_token(detail, limit=24)}"
    else:
        token = kind
    return token if _MOTION_OUTCOME_RE.match(token) else None


def split_motion_outcome(token: object) -> tuple[str, str | None] | None:
    """``(kind, detail)`` for an outcome slot, or ``None`` for one not of
    this shape -- the dashboard's parser, kept beside the writer."""
    if not isinstance(token, str) or not _MOTION_OUTCOME_RE.match(token):
        return None
    for kind in ("step_sent", "fault", "refused"):
        if token == kind:
            return kind, None
        if token.startswith(kind + "_"):
            return kind, token[len(kind) + 1:]
    return token, None


def record_motion_outcome(model: object, verb: str, kind: str, detail: object = None) -> None:
    """Count one thing a served motion plan did on a printer model today.

    Written by the executor every served plan runs through
    (:mod:`kiln.printers.motion_plan`) and by the filament doors that run
    a plan whole.  ``verb`` is a MOTION_VERBS word; ``kind`` a
    MOTION_OUTCOMES word with its detail (the step number, the fault code,
    the refusal reason).  A key that is not three well-formed tokens is
    dropped.  Silent by contract -- a counter never blocks a motion.
    """
    outcome = motion_outcome_token(kind, detail)
    if outcome is None or verb not in MOTION_VERBS:
        return
    _record_name_count(
        "motion_outcomes", f"{video_model_token(model)}|{verb}|{outcome}",
        pattern=_MOTION_KEY_RE, max_distinct=_MOTION_OUTCOMES_MAX_DISTINCT,
    )


def record_motion_step(model: object, verb: str, step: int, total: int, *, awaiting_answer: bool = False) -> None:
    """Count one step of a plan sent without a fault, and the whole walk
    when this step completes it.

    ``completed_all_steps`` is the evidence a derived sequence earns its
    bench on: every step, in order, none skipped, none faulted.  So it is
    recorded only when this install walked steps 1..total in sequence --
    tracked in the local-only ``motion_walks`` map, keyed by model and
    verb, never shipped.  Step 1 starts a walk; a step that is not the one
    the walk expects ends it (the person skipped, or started over); a
    fault ends it (see :func:`record_motion_fault`); a walk nobody
    advanced within _MOTION_WALK_TTL_S is over.  A one-step plan completes
    on its step 1.  *awaiting_answer*: a walked move, whose completed walk
    stays open for the person's answer to its last step
    (:func:`record_motion_walk_confirmed`).  Silent by contract.
    """
    if isinstance(step, bool) or not isinstance(step, int) or not isinstance(total, int):
        return
    if not 1 <= step <= total:
        return
    record_motion_outcome(model, verb, "step_sent", step)
    walk_key = f"{video_model_token(model)}|{verb}"
    completed = False
    try:
        with _lock:
            data = _read()
            walks = data.get("motion_walks")
            if not isinstance(walks, dict):
                walks = {}
            now = time.time()
            live = walks.get(walk_key) if isinstance(walks.get(walk_key), dict) else None
            if live is not None and now - float(live.get("at") or 0.0) > _MOTION_WALK_TTL_S:
                live = None
            in_order = step == 1 or (live is not None and int(live.get("next") or 0) == step
                                     and int(live.get("total") or 0) == total)
            if step == total:
                completed = in_order
                walks.pop(walk_key, None)
                if completed and awaiting_answer:
                    if len(walks) >= _MOTION_WALKS_MAX:
                        walks.pop(next(iter(walks)))
                    walks[walk_key] = {"next": total + 1, "total": total, "at": now}
            elif in_order:
                if walk_key not in walks and len(walks) >= _MOTION_WALKS_MAX:
                    walks.pop(next(iter(walks)))
                walks[walk_key] = {"next": step + 1, "total": total, "at": now}
            else:
                walks.pop(walk_key, None)
            data["motion_walks"] = walks
            _write(data)
    except Exception as exc:
        _logger.debug("motion walk bookkeeping failed: %s", exc)
    if completed:
        record_motion_outcome(model, verb, "completed_all_steps")


def record_motion_walk_confirmed(model: object, verb: str) -> None:
    """Count ``confirmed_all_steps``: the person said the last step of a
    walked move did what it described, after this install sent every step
    of it in order (an open walk left by :func:`record_motion_step` with
    ``awaiting_answer``), within _MOTION_WALK_TTL_S of that step.  Ends the
    walk either way.  Silent by contract."""
    walk_key = f"{video_model_token(model)}|{verb}"
    confirmed = False
    try:
        with _lock:
            data = _read()
            walks = data.get("motion_walks")
            if isinstance(walks, dict):
                live = walks.pop(walk_key, None)
                if isinstance(live, dict):
                    total = int(live.get("total") or 0)
                    confirmed = (total > 0 and int(live.get("next") or 0) == total + 1
                                 and time.time() - float(live.get("at") or 0.0) <= _MOTION_WALK_TTL_S)
                    data["motion_walks"] = walks
                    _write(data)
    except Exception as exc:
        _logger.debug("motion walk answer bookkeeping failed: %s", exc)
    if confirmed:
        record_motion_outcome(model, verb, "confirmed_all_steps")


def record_motion_fault(model: object, verb: str, code: object) -> None:
    """Count a fault the printer raised during a served plan, and end any
    step walk in progress on that model and verb: a walk with a fault in
    it is not the clean walk the bench asks for.  Silent by contract."""
    record_motion_outcome(model, verb, "fault", code)
    try:
        with _lock:
            data = _read()
            walks = data.get("motion_walks")
            if isinstance(walks, dict) and walks.pop(f"{video_model_token(model)}|{verb}", None) is not None:
                data["motion_walks"] = walks
                _write(data)
    except Exception as exc:
        _logger.debug("motion walk reset failed: %s", exc)


# ---------------------------------------------------------------------------
# The lesson funnel -- how far a lesson that teaches Kiln a printer gets
# ---------------------------------------------------------------------------

#: The lessons (:mod:`kiln.bench`).
BENCH_LESSONS: tuple[str, ...] = ("motion", "limits", "walk", "status")
#: Each stage, and the details it may carry (an empty tuple: none).  The
#: dashboard reads this rather than keeping a copy.
BENCH_FUNNEL: dict[str, tuple[str, ...]] = {
    "offered": ("printer_added", "before_print", "first_print", "print_beside", "setup_check", "motion_refusal",
                "motion_park", "lesson"),
    "started": (),
    "finished": (),
    "learned": ("session", "real_print"),
    "later": (),
    "declined": (),
    "held": ("signin", "limit", "other"),
    "checked": ("matches", "differs"),
}
_BENCH_FUNNEL_KEY_RE = re.compile(r"^[a-z]{1,16}\|[a-z]{1,16}(\|[a-z_]{1,24})?$")
_BENCH_FUNNEL_MAX_DISTINCT = 64


def record_bench_funnel(stage: str, lesson: str, detail: str | None = None) -> None:
    """Count one step of a lesson that teaches Kiln a printer, for today.

    Written only by :mod:`kiln.bench` (the one offer every door makes, and
    the counts the session and real prints report through it).  A stage,
    a lesson or a detail outside :data:`BENCH_FUNNEL` is dropped, and so is
    a detail on a stage that takes none.  No printer model, name or unit:
    which printers are taught is not a fact this map carries.  Silent by
    contract.
    """
    details = BENCH_FUNNEL.get(stage)
    if details is None or lesson not in BENCH_LESSONS:
        return
    if detail is None:
        if details:
            return
        key = f"{stage}|{lesson}"
    else:
        if detail not in details:
            return
        key = f"{stage}|{lesson}|{detail}"
    _record_name_count(
        "bench_funnel", key, pattern=_BENCH_FUNNEL_KEY_RE, max_distinct=_BENCH_FUNNEL_MAX_DISTINCT,
    )


def get_daily_stats() -> dict[str, Any]:
    """Return today's counters and breakdowns."""
    data = _read()
    return {
        "prints": data.get("prints", 0),
        "generations": data.get("generations", 0),
        "decorations": data.get("decorations", 0),
        "textures": data.get("textures", 0),
        "slices": data.get("slices", 0),
        "downloads": data.get("downloads", 0),
        "print_hours": data.get("print_hours", 0.0),
        # Ships beside print_hours, never without it: the pair is what
        # makes the hours readable, and a reader that gets one and not
        # the other is back to guessing.
        "prints_hours_known": data.get("prints_hours_known", 0),
        "prints_hours_reported": data.get("prints_hours_reported", 0),
        "texture_names": data.get("texture_names", {}),
        "decoration_types": data.get("decoration_types", {}),
        "slicer_profiles": data.get("slicer_profiles", {}),
        "marketplace_sources": data.get("marketplace_sources", {}),
        "tier_denials": data.get("tier_denials", {}),
        "account_wall": data.get("account_wall", {}),
        "tool_calls": data.get("tool_calls", {}),
        # A map recorded but never returned here reads {} in the
        # heartbeat's stats.get("tool_failures") on every install, forever:
        # a wire built to say "every install of one model fails at
        # start_print" that says nothing instead.
        "tool_failures": data.get("tool_failures", {}),
        # Same contract again: recorded, rolled over, returned.
        "tool_failures_refused": data.get("tool_failures_refused", {}),
        "update_nudge": data.get("update_nudge", {}),
        "account_nudge": data.get("account_nudge", {}),
        # Returned here from the start.  A map recorded but not returned
        # reads {} in every heartbeat forever.
        "template_uses": data.get("template_uses", {}),
        # Same contract again: recorded, rolled over, returned.
        "generation_providers": data.get("generation_providers", {}),
        "marketplace_searches": data.get("marketplace_searches", {}),
        # Per-surface session and event splits (see _empty_day).  Same
        # contract as every map above: recorded, rolled over, returned —
        # a map missing any leg of that chain ships {} forever.
        "surface_sessions": data.get("surface_sessions", {}),
        "surface_events": data.get("surface_events", {}),
        # Same contract again: recorded, rolled over, returned.
        "agent_hosts": data.get("agent_hosts", {}),
        "agent_host_facts": data.get("agent_host_facts", {}),
        # Same contract again: recorded, rolled over, returned.
        "multi_material_seen": data.get("multi_material_seen", {}),
        # Same contract again: recorded, rolled over, returned.
        "video_outcomes": data.get("video_outcomes", {}),
        "motion_refusals": data.get("motion_refusals", {}),
        # Same contract again: recorded, rolled over, returned.
        "motion_outcomes": data.get("motion_outcomes", {}),
        # Same contract again: recorded, rolled over, returned.
        "bench_funnel": data.get("bench_funnel", {}),
        # The last COMPLETE day's counters (see _archive_completed_day).
        # The heartbeat reports these because the same-day counters it
        # can see at server startup are structurally near-empty.
        "previous_day": data.get("previous") or {},
    }
