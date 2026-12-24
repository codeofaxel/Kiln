"""Kiln's inline 3D stage, served by a locally installed Kiln.

WHAT THIS IS
------------
When a make finishes, the host can open a 3D panel right in the
conversation — drag to rotate, look underneath, check the back — instead of
handing over a flat PNG.  That panel is an MCP App (SEP-1865): a ``ui://``
HTML resource the host renders, pointed at by ``_meta.ui.resourceUri`` on
the tools that produce geometry.

Kiln's hosted connection serves it; so does this module, from a local
``kiln serve``, using nothing but public Kiln: the
stage document comes from :mod:`kiln.stage_cache`, the geometry from
:mod:`kiln.mesh_payload`.  A free install gets the same stage as a paid one.

THE GEOMETRY DOES NOT RIDE THE RESULT
-------------------------------------
The result carries a small token, and the panel fetches the mesh through
``kiln_viewer_payload``, so the tool's own result reaches the agent intact.
The View fetches through the host's ``tools/call`` proxy where the host
offers one, and shows a card where it does not; the conversation's PNG
covers that case.  The gates below decide whether the token buys a panel:
the host supports MCP Apps, and the called tool is stamped to open the
stage.

``KILN_STAGE_INLINE_GEOMETRY=1`` puts the geometry in the result instead,
for a host that renders panels and cannot proxy tools back.

A TOKEN EXPIRES
---------------
A panel re-rendered from scrollback after ``_TOKENS_MAX`` further makes
fetches a dead token and shows its "preview unavailable" card over the PNG
still in the conversation.

The still image is the floor under all of it, always.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

from kiln import plain_words as _plain_words
from kiln.drawable_mesh import DRAWABLE_MESH_SUFFIXES
from kiln.mcp_compat import (
    capture_request_context,
    client_capabilities,
    client_info,
    result_is_error,
    result_structured_content,
    set_result_structured_content,
    wrap_call_tool_result,
)
from kiln.mesh_payload import VIEWER_STRUCTURED_CONTENT_KEY, mesh_to_viewer_payload

logger = logging.getLogger(__name__)

#: Opt out of the inline stage (matches ``KILN_NO_STAGE_LINKS`` next door).
#: The stage is ON by default.
_OPT_OUT_ENV = "KILN_NO_LOCAL_STAGE"

#: Registers the two support verbs — the panel's own fetch tool and a smoke
#: test.  Off by default.
_DIAGNOSTICS_ENV = "KILN_LOCAL_STAGE_DIAGNOSTICS"

#: Extension identifier from SEP-1865 — hosts negotiate MCP Apps under this.
MCP_APPS_EXTENSION_ID = "io.modelcontextprotocol/ui"

#: The spec-mandated mimetype for MCP App HTML resources (exact string).
MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"

#: The ui:// URI tool declarations point at via _meta.ui.resourceUri.
MESH_VIEWER_RESOURCE_URI = "ui://kiln/mesh-viewer"

#: Resource name shown in host resource listings.
MESH_VIEWER_RESOURCE_NAME = "kiln_mesh_viewer"

#: What the stage document may reach beyond itself: nothing.  Its scripts,
#: styles and model ride inside the document or the tool's reply, so the
#: policy names no origin, and says so explicitly.
PANEL_CSP: dict[str, list[str]] = {"connectDomains": [], "resourceDomains": []}

#: Appended to every stage tool's description at stamp time, so the stage is
#: discoverable in the tool listing agents search; the stage machinery itself
#: rides ``_meta`` and the result hook, which no schema shows.  Derived from
#: roster membership, never hand-typed per tool.
STAGE_DESCRIPTION_CLAUSE = (
    "INLINE 3D STAGE: on success this tool opens Kiln's interactive 3D "
    "stage — an inline viewer panel the user can orbit, zoom, and turn over "
    "— in hosts that render MCP Apps panels (Kiln's hosted connection "
    "attaches a browser stage link for hosts that don't). Oversized meshes "
    "are decimated automatically for the stage; the PNG preview is the "
    "floor, not the whole experience."
)

#: Tools whose success result reliably names a mesh the user just made or
#: changed, so opening a 3D panel on it is what they wanted.
#:
#: THE ONE LIST, READ BY BOTH DOORS.  A local ``kiln serve`` stamps from it
#: below; Kiln's hosted connector imports it rather than keeping a second
#: copy.
#:
#: Every tool wired to the preview chokepoint belongs here unless the
#: stage-coverage ledger records a reason otherwise.  A tool sits OUT when
#: it is a bookkeeping act on geometry the user has already seen
#: (branch/save/sign keep their PNG receipt), an N-result batch or a fleet
#: door, or a change the stage payload cannot show.
#:
#: THE SLICE DOORS ARE IN: the stage shows the bed position, which filament
#: each color maps to, and the slicer's own additions (supports, brim, a
#: prime tower) before a start.  A slice door's result names the mesh the slicer
#: was handed (``stage_mesh_path``; see
#: :func:`kiln.stage_link.find_mesh_path`), and the stage dresses it in
#: the slice's own skirt and tower from this machine's ledger.  The start
#: token stays the only wall: nothing here gates ``upload_file``.
#:
#: ``show_on_stage`` is the one door on this list that makes nothing: it
#: opens the stage on a file that already exists, a sliced print file
#: included, so the print gate can be answered for an existing file.
#: ``visualize_model`` stays off: it is the still door.
#:
#: ``audit_original_design`` makes nothing either: a finished check opens
#: the stage on the file it checked.
#:
#: The download doors are in: ``download_model`` names the first file the
#: stage can draw, and says where the files came from (``kiln.arrival``).
#: ``download_and_upload`` stays out with ``upload_file``: the print gate
#: asks to see that file before a start.
VIEWER_TOOLS: frozenset[str] = frozenset(
    {
        "add_feature_during_print",
        "add_mesh_chamfer",
        "add_mesh_fillet",
        "add_pin_joints",
        "apply_decoration",
        "apply_decoration_preset",
        "apply_design_reinforcements",
        "apply_geometric_texture",
        "apply_image_texture",
        "apply_mid_print_decoration_plan",
        "apply_procedural_texture",
        "attach_part_feature",
        "audit_original_design",
        "auto_add_rubber_feet",
        "auto_color_by_height",
        "auto_color_by_region",
        "auto_multicolor_from_texture",
        "boolean_mesh_op",
        "build_organic_mesh",
        "center_model_on_bed",
        "change_part_color",
        "cherry_pick_decoration_modification",
        "cherry_pick_feature_modification",
        "cherry_pick_modification",
        "compile_scad",
        "compose_assembly_parts",
        "compose_models",
        "compose_multicolor_3mf",
        "compose_part_from_primitives",
        "decorate_during_print",
        "decorate_surface",
        "design_to_gcode_pipeline",
        "download_generated_model",
        "download_model",
        "extract_model_from_3mf",
        "generate_and_print",
        "generate_ashtray",
        "generate_bookmark",
        "generate_coaster",
        "generate_fridge_magnet",
        "generate_frisbee",
        "generate_from_template",
        "generate_jewelry_tray",
        "generate_keychain",
        "generate_license_plate_frame",
        "generate_model_with_provider",
        "generate_nameplate",
        "generate_ornament",
        "generate_pen_cup",
        "generate_pet_bowl",
        "generate_pet_tag",
        "generate_rolling_tray",
        "generate_soap_dish",
        "generate_wall_plaque",
        "hollow_mesh_model",
        "import_external_feature",
        "import_external_mesh",
        "import_model_parts",
        "import_step_file",
        "iterate_design",
        "keep_painted_detail",
        "make_printable",
        "merge_decoration_preset_branches",
        "merge_design_branches",
        "merge_feature_branches",
        "merge_mesh_files",
        "merge_stl",
        "mirror_mesh_model",
        "optimize_print_orientation",
        "paint_mesh_regions",
        "optimize_template_params",
        "plan_mid_print_decoration",
        "prepare_ai_model_for_print",
        "preview_mid_print_session",
        "rebase_design_branch",
        "rebase_feature_branch",
        "rebase_preset_branch",
        "rebuild_design",
        "remove_mesh_floating_regions",
        "repair_mesh",
        "rescale_model",
        "reslice_with_overrides",
        "rollback_design_version",
        "rollback_feature",
        "rotate_model",
        "run_reslice_and_print",
        "scale_mesh_to_fit",
        "separate_overlapping_parts",
        "show_on_stage",
        "simplify_mesh_model",
        "slice_and_estimate",
        "slice_and_print",
        "slice_model",
        "smart_generate_from_template",
        "splice_mesh_at_z",
        "split_mesh_by_component",
        "split_mesh_to_fit",
        "thicken_mesh_walls",
        "tweak_and_compile_scad",
    }
)

#: token -> mesh path.  Bounded; oldest dropped first.  The fast path for
#: the process that minted; every other Kiln server on this machine answers
#: from the shared ledger under ``~/.kiln`` (see _ledger_write), which also
#: survives restarts.  A deleted mesh gets the "could not read" card.
_tokens: dict[str, str] = {}
#: How many makes back a panel can still fetch its mesh; a panel
#: re-rendered from scrollback draws while its token is in the ledger.
_TOKENS_MAX = 512
_lock = threading.Lock()

_MESH_SUFFIXES = DRAWABLE_MESH_SUFFIXES

#: The encoder's budget for a payload that rides a conversation.  A mesh
#: past this gets the "too big" card plus the still image instead.
_MAX_INLINE_PAYLOAD_BYTES = 6 * 1024 * 1024

#: Set once a host reads the stage document: this host renders MCP Apps.
#: Process-wide because a stdio server serves one host.
_host_read_the_stage = False

#: One log line per process saying what this host declared.
_signal_logged = False

#: Seconds a minted token is given for the panel's fetch to arrive before
#: the mint counts as unfetched.  Never slept through: the clock is read on
#: the NEXT result, so no tool call ever waits on a panel (see
#: panel_fetches_stalled).
_FETCH_GRACE_S = 3.0

#: The stage's own monotonic clock — a name, so a test can move it.
_now = time.monotonic

#: token -> (mesh path, minted-at monotonic, minted-at wall clock), for
#: mints a rendered panel was expected to fetch and has not yet.  An entry
#: leaves on its fetch, or when it crosses the grace and is judged.
_awaiting_fetch: dict[str, tuple[str, float, float]] = {}

#: The stage result just before this one: its token, the file it drew and
#: what it drew (:func:`kiln.stage_link.stage_identity`), so the next result
#: can say when the panel above already shows the same thing.
_last_shown: tuple[str, str, str, float] | None = None

#: How long "just above" lasts.  Past this the drawing above is no longer
#: taken to be on the person's screen, and the same file is drawn again.
_REPEAT_WINDOW_S = 120.0

#: The key ``show_on_stage`` sets when the person could not see the panel.
BROWSER_LINK_ASKED = "browser_link_asked"

#: The key ``show_on_stage`` sets so a result with no panel and no link
#: carries still pictures made on this computer.
STILLS_WHEN_NO_DOOR = "stills_when_no_door"

#: The key ``show_on_stage`` sets because it was called to show a file: its
#: panel draws the part, whatever the panel above it holds.
SHOW_ASKED = "show_asked"

#: The angles of the still pictures that stand in for a missing door.
_STAND_IN_ANGLES = ("isometric", "front", "top")

#: Tokens whose panel has fetched (or whose geometry rode the result): the
#: person has that drawing on screen.  A repeat is only called one when the
#: result above was actually drawn — a panel that never loaded left nothing
#: to repeat.  Bounded; only the most recent result is ever asked about.
_shown_tokens: dict[str, None] = {}
_SHOWN_TOKENS_MAX = 64

#: Set once a mint crossed the grace with no fetch on record anywhere.
#: Sticky until a fetch lands.  Read by the result hook and by
#: ``visualize_model``; it never blocks anything.
_fetches_stalled = False

#: Set once a rendered panel has fetched geometry — from this process, or
#: from a sibling server this process learned of through the shared record.
#: Until then the browser link rides beside the token; the result goes lean
#: again after.  A host that draws no panel never proves one, so for it the
#: link is the stage.  Not kept across a restart; restart_server clears it
#: before the exec.
_panel_proven = False

#: While the panel's fetches are not arriving, a result leaves the panel
#: closed and shows the part another way.  The panel is tried again this
#: many seconds after its last try, so a panel that works again is found.
_PANEL_RETRY_S = 120.0

#: When the panel was last sent a part to fetch (the stage's own clock).
_last_panel_try = 0.0

#: The one line the panel shows while it is left closed.
PANEL_RESTING_STAGE: dict[str, str] = {
    "panel": "compact",
    "line": (
        "The 3D view is not loading in this app right now. Ask your assistant "
        "for the picture of this part or the link to it."
    ),
}

#: What a result says first while the panel's fetches are not arriving.
_NOT_LOADING = "The 3D view is not loading in this app right now"

#: What an agent does when neither a link nor a picture could be given.
STALLED_WAY_OUT = (
    "Tell the person the part was made and could not be shown this time. To "
    "show it, call show_on_stage(file_path, browser_link=True) for this file."
)

#: What every door says while the panel is not fetching — the make results
#: and ``visualize_model`` carry this same sentence, so an agent reading
#: either learns the browser link IS the stage today, and why.
PANEL_FETCH_FALLBACK_NOTE = (
    "Kiln's inline 3D panel did not load in this chat, so the viewer_url IS "
    "the 3D stage for now: hand it to the user. A chat open in a web browser "
    "may not be able to draw the panel of a Kiln that runs on the person's "
    "own computer, while the same chat opened in the app on that computer "
    "can. In that app, reconnecting the Kiln MCP server, or opening a new "
    "chat, brings back a panel that stopped loading."
)


def enabled() -> bool:
    """Whether the inline stage runs at all on this install."""
    return (os.environ.get(_OPT_OUT_ENV) or "").strip().lower() not in {
        "1",
        "true",
        "yes",
    }


def inline_geometry_enabled() -> bool:
    """Whether geometry rides the RESULT, or only the token does.

    Default OFF: the result carries a token and the panel fetches the
    geometry itself through ``kiln_viewer_payload``, so the tool's own
    result reaches the agent intact.  ``KILN_STAGE_INLINE_GEOMETRY=1`` opts
    a host back in; anything else reads as off, ``=0`` included.
    """
    return (os.environ.get("KILN_STAGE_INLINE_GEOMETRY") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def diagnostics_enabled() -> bool:
    return (os.environ.get(_DIAGNOSTICS_ENV) or "").strip().lower() in {
        "1",
        "true",
        "yes",
    }


def _token_ledger_path() -> Path:
    """The machine-wide token ledger, next to the other ``~/.kiln`` stores."""
    home = Path(os.environ.get("KILN_HOME", "").strip() or (Path.home() / ".kiln"))
    return home / "stage_tokens.json"


def _ledger_write(token: str, mesh_path: str) -> None:
    """Record a token in the shared ledger, best-effort and atomic.

    The ledger makes the token machine-wide: any Kiln server on this
    machine can resolve it to the local mesh path, the same trust domain
    the mesh lives in.  Bounded, oldest first; 0600 because a token is a
    capability.

    Never raises — a mesh nobody can fetch later must not fail the make now.
    """
    try:
        import tempfile

        path = _token_ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(entries, dict):
                entries = {}
        except (OSError, ValueError):
            entries = {}
        entries[token] = mesh_path
        while len(entries) > _TOKENS_MAX:
            entries.pop(next(iter(entries)), None)
        fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".stage_tokens_")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(entries, fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
    except Exception:  # noqa: BLE001
        logger.debug("stage token ledger write skipped", exc_info=True)


def _ledger_read(token: str) -> str | None:
    """The ledger's answer for a token minted by any process, or ``None``."""
    try:
        entries = json.loads(_token_ledger_path().read_text(encoding="utf-8"))
        value = entries.get(token) if isinstance(entries, dict) else None
        return value if isinstance(value, str) and value else None
    except Exception:  # noqa: BLE001
        return None


def _record(token: str, mesh_path: str) -> str:
    """Bind *token* to *mesh_path* in memory AND in the shared ledger.

    The recording half of :func:`_mint`, split out because a token minted
    ELSEWHERE sometimes has to resolve here too (see ``_adopt``).  One path
    rather than two: the bound of the fast-path dict and the ledger write
    have to stay in step, and two copies of that pairing would not.
    """
    with _lock:
        # Only evict when this is a NEW token.  Re-binding an existing one is
        # not growth, and treating it as growth would drop an unrelated live
        # token every time a result was re-staged.
        if len(_tokens) >= _TOKENS_MAX and token not in _tokens:
            _tokens.pop(next(iter(_tokens)), None)
        _tokens[token] = mesh_path
    _ledger_write(token, mesh_path)
    return token


def _mint(mesh_path: str) -> str:
    return _record(secrets.token_urlsafe(18), mesh_path)


def _adopt(token: str, mesh_path: str) -> str:
    """Let a token minted elsewhere resolve to a local mesh on this door.

    A kiln-pro tool that stores its result in the cloud returns a HOSTED
    artifact token; this makes that token resolve to the local mesh at this
    door's payload verb.  Recorded through the same ledger as a minted
    token, so a sibling Kiln server answers it too.
    """
    return _record(token, mesh_path)


def resolve(token: str) -> str | None:
    with _lock:
        hit = _tokens.get(token)
    # The minting process answers from memory; every OTHER Kiln server on
    # this machine answers from the shared ledger.  See _ledger_write.
    return hit or _ledger_read(token)


# ---------------------------------------------------------------------------
# Did the panel actually fetch?
# ---------------------------------------------------------------------------
#
# A host can declare MCP Apps, load the panel HTML, and still never call
# ``kiln_viewer_payload`` — a host holding a tool list it cached before a
# ``restart_server`` does exactly that (it does not re-list on
# ``tools/list_changed``).  If the declaration alone decided, the token
# would ride alone and no link would be attached: neither the panel nor
# the link would work, and nothing would say so.
#
# The stage cannot make the host fetch.  What it can do is notice that a
# fetch it expected never came, and put the browser stage link on the next
# result as if the host drew no panel — which, in every way that matters
# to the user, it did not.


def _expect_fetch(token: str, mesh_path: str) -> None:
    """A panel will open on this result and must come back for the mesh."""
    global _last_panel_try
    with _lock:
        _last_panel_try = _now()
        _awaiting_fetch[token] = (mesh_path, _now(), time.time())


def _fetch_arrived(token: str) -> None:
    """The panel fetched: whatever was feared, fetches are arriving."""
    global _fetches_stalled, _panel_proven
    with _lock:
        _awaiting_fetch.pop(token, None)
        _fetches_stalled = False
        _panel_proven = True
        gave_up = token in _gave_up
    if not gave_up:
        _drawn(token)


#: Tokens whose panel said it showed no part (it gave up waiting, or the part
#: would not draw).  From then on handing the part over is no look; the panel
#: says when it has drawn it.
_gave_up: dict[str, None] = {}
#: Tokens whose part this process handed over, and whether being handed it is
#: being shown it (:func:`_shown_by_handing_over`).
_handed_over: dict[str, bool] = {}
_PANEL_WORDS_MAX = 64


def _panel_said(token: str, mesh: str, drawn: bool) -> dict:
    """The panel's own word on whether the part for *token* is on screen.
    ``False`` takes back the look the hand-over recorded; ``True`` after that
    records it, believed only for a part this process handed over."""
    from kiln import preview_evidence

    if not drawn:
        with _lock:
            _gave_up.pop(token, None)
            _gave_up[token] = None
            while len(_gave_up) > _PANEL_WORDS_MAX:
                _gave_up.pop(next(iter(_gave_up)))
            _shown_tokens.pop(token, None)
        preview_evidence.withdraw("stage", mesh, token=token)
        return {"success": True}
    with _lock:
        believed = _handed_over.get(token, False)
        if believed:
            _gave_up.pop(token, None)
    if not believed:
        return {"success": False, "error": "Nothing was handed over for that token."}
    preview_evidence.record("stage", mesh, via="panel_drawn", token=token)
    _drawn(token)
    return {"success": True}


def _drawn(token: str) -> None:
    """The geometry for *token* reached a panel: its drawing is on screen."""
    with _lock:
        _shown_tokens.pop(token, None)
        _shown_tokens[token] = None
        while len(_shown_tokens) > _SHOWN_TOKENS_MAX:
            _shown_tokens.pop(next(iter(_shown_tokens)))


def panel_proven() -> bool:
    """Whether a rendered panel has fetched geometry since this server
    started — the one fact that separates a panel the host can draw from
    one it merely declared."""
    return _panel_proven


def forget_panel_proof() -> None:
    """The next result must prove the panel again.  Called before a
    restart, whose fresh process starts unproven anyway; saying it here
    keeps THIS process honest if the exec never happens."""
    global _panel_proven
    with _lock:
        _panel_proven = False


def _fetched_by_any_server(mesh_path: str, since_wall: float) -> bool:
    """Whether SOME Kiln server on this machine served a panel fetch for
    *mesh_path* at or after the mint.

    Read from the shared stage record, so a fetch served by any Kiln server
    on this machine counts.
    """
    try:
        from kiln.preview_evidence import evidence_for

        facts = evidence_for(mesh_path).get("stage")
        if not isinstance(facts, dict) or facts.get("via") != "panel_fetch":
            return False
        at = facts.get("at")
        # A second of slack: two clocks, one file, no ordering guarantee.
        return isinstance(at, (int, float)) and at >= since_wall - 1.0
    except Exception:  # noqa: BLE001
        return False


def panel_fetches_stalled() -> bool:
    """Whether the rendered panel's fetches are failing to arrive.

    Judges every mint that has crossed the grace since the last look: one
    fetched by this process or by any sibling server is fine; one nobody
    fetched flips the flag.  Sticky until a fetch lands, and read on the
    NEXT result — this never waits for anything.
    """
    global _fetches_stalled, _panel_proven
    now = _now()
    with _lock:
        due = {
            tok: entry
            for tok, entry in _awaiting_fetch.items()
            if now - entry[1] >= _FETCH_GRACE_S
        }
        for tok in due:
            _awaiting_fetch.pop(tok, None)
    if not due:
        return _fetches_stalled
    unfetched = [
        mesh for mesh, _minted, wall in due.values()
        if not _fetched_by_any_server(mesh, wall)
    ]
    with _lock:
        was = _fetches_stalled
        _fetches_stalled = bool(unfetched)
        if len(unfetched) < len(due):
            # A sibling served at least one of these: the panel is real.
            _panel_proven = True
        elif unfetched:
            # A panel whose fetches stopped must prove itself again.
            _panel_proven = False
    if unfetched and not was:
        logger.warning(
            "inline stage: the panel's fetch for %s never arrived within %.0fs — "
            "results carry the browser stage link until a fetch lands; a chat "
            "open in a web browser may not draw the panel of a Kiln on this "
            "computer, and a host holding a tool list cached before a "
            "restart_server needs the Kiln MCP server reconnected or a new chat",
            Path(unfetched[0]).name,
            _FETCH_GRACE_S,
        )
    return _fetches_stalled


def _panel_rests() -> bool:
    """Whether a result leaves the panel closed: its fetches are not
    arriving and its next try is not yet due.  Reads the stall
    flag as it stands; the caller has already judged it."""
    with _lock:
        return _fetches_stalled and _now() - _last_panel_try < _PANEL_RETRY_S


def panel_fetch_fallback_note() -> str | None:
    """The sentence every door carries while fetches are not arriving, or
    ``None`` — one source, so no two results explain it differently."""
    return PANEL_FETCH_FALLBACK_NOTE if panel_fetches_stalled() else None


# ---------------------------------------------------------------------------
# Does this host render MCP Apps?
# ---------------------------------------------------------------------------


def _declared_extensions(mcp: Any, ctx: Any = None) -> dict[str, Any]:
    """What the connected host declared it supports, as a flat dict.

    Reads both keys the extension mechanism has been spelled with —
    ``capabilities.extensions`` (SEP-1865) and ``capabilities.experimental``
    (where SDKs park unrecognised extensions).  Never raises: no session,
    an exotic SDK, or a host that declared nothing all read as "nothing".

    ``ctx`` is the request context a handler was invoked with; on SDK 2 it is
    the only place the session lives, so callers inside the result hook must
    forward it or a 2.x host always reads as "declared nothing".
    """
    out: dict[str, Any] = {}
    caps = client_capabilities(mcp, ctx)
    if caps is None:
        return out
    # ``extensions`` is not a modelled field on every SDK, so it arrives as
    # an extra rather than an attribute — check both places it can land.
    for block in (
        getattr(caps, "extensions", None),
        (getattr(caps, "model_extra", None) or {}).get("extensions"),
        getattr(caps, "experimental", None),
    ):
        if isinstance(block, dict):
            out.update(block)
    return out


def host_declares_apps(mcp: Any, ctx: Any = None) -> bool:
    """Whether the host DECLARED the MCP Apps extension at initialize.

    The declaration alone — not the stage-read safety net that
    :func:`host_renders_apps` also honors — because a reader describing
    the host (``kiln.agent_host``) wants what the host said about itself,
    not what this session later proved.
    """
    return MCP_APPS_EXTENSION_ID in _declared_extensions(mcp, ctx)


def host_renders_apps(mcp: Any, ctx: Any = None) -> bool:
    """Whether it is safe — and useful — to put geometry in the result.

    Two positive signals, either one sufficient:

    * the host **declared** the MCP Apps extension at initialize, or
    * the host has **read the stage document** this session, which no host
      does unless it is about to render the panel.

    Absent both, the result stays lean.  A host that declares the
    extension at initialize gets the panel on its first make, and the
    declared form is pinned in the tests; the resource-read signal covers a
    host that renders without saying so.
    """
    if _host_read_the_stage:
        return True
    return MCP_APPS_EXTENSION_ID in _declared_extensions(mcp, ctx)


def _log_signal_once(mcp: Any, renders: bool, ctx: Any = None) -> None:
    """State, once, what this host declared and what the panel gets.

    ``renders`` is what the panel declared, not the geometry verdict: the result
    is lean by default whatever the host declared, so this line reports the
    mesh route — the View's own fetch, or the opted-in inline payload —
    rather than claiming an attach that no longer happens.
    """
    global _signal_logged
    if _signal_logged:
        return
    _signal_logged = True
    # Through the one accessor that knows both SDK spellings of the field:
    # reading ``clientInfo`` directly named every host "unknown" on SDK 2.
    try:
        info = client_info(mcp, ctx)
        who = (
            f"{getattr(info, 'name', '?')}/{getattr(info, 'version', '?')}"
            if info is not None else "unknown host"
        )
    except Exception:  # noqa: BLE001
        who = "unknown host"
    if not renders:
        route = "no panel (still image only)"
    elif inline_geometry_enabled():
        route = "inlined into the result (KILN_STAGE_INLINE_GEOMETRY opt-in)"
    else:
        # About the HOST's declaration, not about this call: whether the
        # panel actually fetches is a separate fact (``panel_proven``),
        # and every result says which door it took in ``shown``.
        route = "panel fetches it via kiln_viewer_payload (unproven until a fetch lands)"
    logger.info(
        "inline stage: host=%s declared=%s read_stage=%s -> geometry %s",
        who,
        sorted(_declared_extensions(mcp, ctx)) or "none",
        _host_read_the_stage,
        route,
    )


# ---------------------------------------------------------------------------
# Reading a mesh back out of a finished tool call
# ---------------------------------------------------------------------------


def _mesh_from_result_json(text: str) -> str | None:
    """The mesh a serialized tool result names, if any."""
    try:
        parsed = json.loads(text)
    except Exception:  # noqa: BLE001 — prose content, not a result envelope
        return None
    if not isinstance(parsed, dict) or parsed.get("success") is False:
        return None
    from kiln.stage_link import find_mesh_path

    return find_mesh_path(parsed)


def _result_as_dict(result: Any) -> dict | None:
    """The tool's own return value, parsed back out of its content blocks."""
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if not isinstance(text, str):
            continue
        try:
            parsed = json.loads(text)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


#: Said in place of the still-picture hint for a sliced file, which has none.
_SLICED_NO_STILL = (
    " A sliced file is shown in an app that draws Kiln's 3D stage, through the browser "
    "link, or in still pictures where this computer can photograph the stage; or give "
    "Kiln the model it came from."
)


def _sliced_suffixes() -> frozenset[str]:
    from kiln.stage_link import _SLICED_SUFFIXES

    return _SLICED_SUFFIXES


def _stage_draws(path: Path) -> bool:
    """Whether the stage draws the file at *path*: a mesh, or a sliced file
    where this computer's stage can draw one from its printed lines."""
    suffix = path.suffix.lower()
    if suffix in _MESH_SUFFIXES:
        return True
    from kiln.preview_evidence import stage_draws_sliced_files
    from kiln.stage_link import _SLICED_SUFFIXES

    return suffix in _SLICED_SUFFIXES and stage_draws_sliced_files()


def token_for_call_result(result: Any) -> str | None:
    """Mint a stage token for a finished ``CallToolResult``, or ``None``.

    Reads the SERIALIZED result, the form a tool call has where every tool
    passes through.

    Never raises.
    """
    if not enabled():
        return None
    try:
        if result_is_error(result):
            return None
        hosted_token: str | None = None
        existing = result_structured_content(result)
        if not isinstance(existing, dict):
            # A served tool's answer arrives as text alone; its artifact
            # block is in there.
            existing = _result_as_dict(result)
        if isinstance(existing, dict):
            art = existing.get("artifact")
            if isinstance(art, dict) and art.get("artifact_token"):
                # NOT a reason to bail out.  The hosted shape is what the
                # viewer will present to this door, and this door only knows
                # local tokens — so leaving now is precisely what produced the
                # gray stage.  Carry the token down and bind it to the mesh.
                hosted_token = str(art["artifact_token"]) or None
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if not isinstance(text, str):
                continue
            mesh = _mesh_from_result_json(text)
            if not mesh:
                continue
            path = Path(mesh)
            if not path.is_file() or not _stage_draws(path):
                continue
            if hosted_token:
                return _adopt(hosted_token, mesh)
            return _mint(mesh)
        if hosted_token:
            # A make built on Kiln's servers names no file on this
            # computer.  Its look was fetched when it arrived
            # (kiln.served_makes), and the stage shows that.
            from kiln.served_makes import arrival_path

            look = arrival_path(hosted_token)
            if look:
                return _adopt(hosted_token, look)
    except Exception as exc:  # noqa: BLE001 — a stage must never break a tool
        logger.debug("local stage token not minted: %s", exc)
    return None


def _center_on_plate(payload: dict | None) -> dict | None:
    """Kept for callers and tests that reach it here; the centering itself
    now lives beside the plate in :func:`kiln.stage_plate.stand_on_plate`,
    where every door that stamps a bed gets it."""
    from kiln.stage_plate import stand_on_plate

    return stand_on_plate(payload)


def _payload_for_mesh(
    mesh: str,
    *,
    plate_printer: str | None = None,
    gcode_path: str | None = None,
    **encode: Any,
) -> dict:
    """Encode *mesh*, stand it on the plate, and stamp this install's bed on.

    The one place a payload is built for the stage — all FIVE doors go
    through it: the result hook, the panel's lazy fetch, the still
    renderer in :mod:`kiln.stage_still`, which photographs this same stage,
    the software painter in :mod:`kiln.stage_paint`, which paints it
    where no browser can photograph it, and the print monitor's 3D view of
    a running print (:func:`kiln.local_monitor.local_twin`).  A painter
    that read files itself would never see a painted part's colors.

    *plate_printer* names the printer whose plate the part stands on (left
    out, this install's default printer; ``""``, the reference plate) and
    *gcode_path* the slice that is printing, for a door that already holds
    both.
    None of them can ship geometry with no bed under it: the stage draws the
    plate from what arrives here, and a payload that names no plate falls
    back to a reference square for a bed it knows nothing about.  Same
    reasoning puts the centering here: a door that forgot it would draw a
    correct bed with the part parked in a corner of it.

    A stills door that built its payload directly would be exempt from
    both — so a still and the live stage would disagree about the same
    mesh.  That is the failure this docstring is here to prevent, and
    it is why the count above is worth keeping accurate: a sixth caller
    that reaches for ``mesh_to_viewer_payload`` instead of this function
    silently opts out of the bed and the centering.

    Raises whatever the encoder raises; each door decides what to say about
    it, since they are not all answering a person.

    The mesh path rides along so the plate door can find the slice this
    machine made of it and lay the skirt, brim, prime tower and supports
    around the part (:mod:`kiln.slicer_geometry`) — a mesh nobody sliced
    gets exactly the payload it always did.  It also finds where a
    downloaded or generated file came from (:func:`kiln.arrival.stage_block`),
    so every door's stage says it, not just the result that opened it.
    """
    from kiln.print_plate import plate_file, plate_that_prints
    from kiln.stage_link import drawn_from_lines

    toolpath_moves = encode.pop("toolpath_moves", None)
    if (plate := plate_that_prints(mesh)) is not None:
        # An archive of several plates is shown as the plate a start prints.
        mesh = plate_file(mesh, plate) or mesh
    if drawn_from_lines(mesh):
        if toolpath_moves:
            from kiln.toolpath_thin import still_payload

            return still_payload(mesh, plate_printer, max_moves=toolpath_moves)
        from kiln.printed_solid import attach_to_payload as attach_solid

        return attach_solid(_payload_for_sliced_file(mesh, plate_printer), mesh)

    from kiln import assembly_stage, joint_stage, mechanism_stage
    from kiln.arrival import stage_block
    from kiln.stage_plate import attach_stage_plate

    # The joints ride in the geometry's own frame, put on before the plate
    # step so it moves them with the part (kiln.joint_stage).
    # A composed assembly too large to send whole is simplified one part at
    # a time, so the stage can still tell its parts apart.
    if "keep_runs" not in encode:
        # A file that plays a mechanism and carries no parts record still
        # has its parts named by the mechanism.
        runs = assembly_stage.runs_for(mesh) or mechanism_stage.runs_for(mesh)
        if runs:
            encode = {**encode, "keep_runs": runs}
    payload = joint_stage.attach_to_payload(mesh_to_viewer_payload(mesh, **encode), mesh)
    # Which triangles are each part and which parts are one piece: no
    # positions, so the plate's offset leaves it as it is.
    payload = assembly_stage.attach_to_payload(payload, mesh)
    # A mechanism played at compose: every part's pose through the cycle
    # (kiln.mechanism_stage), put on before the plate step like the joints.
    payload = mechanism_stage.attach_to_payload(payload, mesh)
    payload = attach_stage_plate(payload, plate_printer, mesh_path=mesh, gcode_path=gcode_path)
    if isinstance(payload, dict) and payload.get("pose") and payload.get("mechanism"):
        mechanism_stage.withhold(
            payload["mechanism"], "the stage shows the part turned as the slicer placed it",
        )
    if isinstance(payload, dict) and payload.get("pose") and payload.get("joints"):
        joint_stage.withhold(
            payload["joints"], "the stage shows the part turned as the slicer placed it",
        )
    if isinstance(payload, dict) and payload.get("pose"):
        assembly_stage.turned(payload.get("assembly"))
    arrival = stage_block(mesh)
    if arrival:
        payload["arrival"] = arrival
    _attach_shown_color(payload, mesh)
    return payload


def _attach_shown_color(payload: Any, mesh: str) -> None:
    """Put the color the part is shown in on *payload* as ``tint``
    (``#rrggbb``): the color the note beside the file names
    (:mod:`kiln.declared_color`), the same one the make's reply states.

    A file that brings colors of its own (``vertex_colors``) keeps them, and
    a file with no note, or a note for other bytes, gets no ``tint``: the
    stage then draws it in its neutral gray.  Never raises.
    """
    if not isinstance(payload, dict) or payload.get("vertex_colors"):
        return
    try:
        from kiln.declared_color import read as read_color_note

        color = read_color_note(mesh)
    except Exception:  # noqa: BLE001 -- a color never costs the stage
        logger.debug("shown color unavailable for %s", mesh, exc_info=True)
        return
    if color is not None:
        payload["tint"] = color.hex6


def _payload_for_sliced_file(path: str, plate_printer: str | None) -> dict:
    """The stage payload for a sliced file drawn from its own printed lines:
    the file's G-code, gzipped, and the plate it prints on.

    A file too large to hand over, or a binary one that cannot be read in
    full, carries a ``toolpath_note`` in place of the lines.
    """
    from kiln import binary_gcode
    from kiln.local_monitor import _twin_toolpath
    from kiln.preview_evidence import TOOLPATH_PAYLOAD_KIND
    from kiln.stage_plate import resolve_stage_plate

    with binary_gcode.text_file(path) as text_path:
        packed = (
            _twin_toolpath(text_path)
            if text_path
            else {"toolpath_note": "this sliced file could not be read in full"}
        )
    return {
        "kind": TOOLPATH_PAYLOAD_KIND,
        "file_name": os.path.basename(path),
        "plate": resolve_stage_plate(plate_printer),
        **packed,
    }


#: Tokens whose sliced file's lines this process handed to a panel, newest
#: last.  A panel's word that it drew a file counts only for one of these.
_LINES_HANDED_MAX = 64
_lines_handed: dict[str, None] = {}


def _note_lines_handed(token: str | None, payload: Any) -> None:
    """Remember that *payload* carried a sliced file's lines for *token*."""
    from kiln.preview_evidence import TOOLPATH_PAYLOAD_KIND

    if not token or not isinstance(payload, dict):
        return
    if payload.get("kind") != TOOLPATH_PAYLOAD_KIND or not (payload.get("gcode_gz_base64") or payload.get("solid")):
        return
    with _lock:
        _lines_handed.pop(token, None)
        _lines_handed[token] = None
        while len(_lines_handed) > _LINES_HANDED_MAX:
            _lines_handed.pop(next(iter(_lines_handed)))


def _shown_by_handing_over(payload: Any) -> bool:
    """Whether handing *payload* to the panel is itself the look.  It is for
    a model.  A sliced file is shown only once the panel says it drew it
    (:func:`_sliced_file_drawn`): its lines can be handed over and end on a
    card that draws nothing."""
    if not isinstance(payload, dict):
        return False
    from kiln.preview_evidence import TOOLPATH_PAYLOAD_KIND

    return payload.get("kind") != TOOLPATH_PAYLOAD_KIND


def _sliced_file_drawn(token: str, path: str, layers: Any) -> dict:
    """The panel says it drew *layers* layers of the sliced file at *path*:
    the look the print gate reads for a sliced file.  Believed only for a
    token whose lines this process handed over."""
    from kiln.stage_link import drawn_from_lines

    drew = isinstance(layers, int) and not isinstance(layers, bool) and layers > 0
    with _lock:
        handed = token in _lines_handed
    if (
        not drew
        or not handed
        or not os.path.isfile(path)
        or not drawn_from_lines(path)
    ):
        return {"success": False, "error": "Nothing was drawn for that token."}
    from kiln.preview_evidence import record as _record_evidence

    _record_evidence("stage", path, via="panel_drawn")
    return {"success": True}


def _inline_payload(token: str) -> dict | None:
    """The viewer payload for a minted token, encoded to the inline budget.

    The budget is handed to the encoder rather than checked afterwards, so a
    mesh too big to ride the wire comes back as the honest "too big" card the
    panel can show — not as a silent ``None`` that leaves the stage waiting
    on geometry nobody is going to send.
    """
    mesh = resolve(token)
    if not mesh:
        return None
    try:
        return _payload_for_mesh(mesh, max_bytes=_MAX_INLINE_PAYLOAD_BYTES)
    except Exception:  # noqa: BLE001 — no payload is not a failed tool call
        logger.debug("inline payload unavailable", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Installation
# ---------------------------------------------------------------------------


def _write_test_cube() -> str | None:
    """A 20mm binary-STL cube in a temp file.  No dependencies on purpose —
    the diagnostic must not fail for a reason unrelated to what it tests."""
    import struct
    import tempfile

    s = 20.0
    v = [(0, 0, 0), (s, 0, 0), (s, s, 0), (0, s, 0),
         (0, 0, s), (s, 0, s), (s, s, s), (0, s, s)]
    faces = [(0, 3, 2), (0, 2, 1), (4, 5, 6), (4, 6, 7),
             (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
             (1, 2, 6), (1, 6, 5), (0, 4, 7), (0, 7, 3)]
    try:
        blob = bytearray(b"\x00" * 80) + struct.pack("<I", len(faces))
        for a, b, c in faces:
            blob += struct.pack("<3f", 0.0, 0.0, 0.0)
            for idx in (a, b, c):
                blob += struct.pack("<3f", *v[idx])
            blob += struct.pack("<H", 0)
        fd, path = tempfile.mkstemp(suffix=".stl", prefix="kiln_stage_smoke_")
        with os.fdopen(fd, "wb") as fh:
            fh.write(bytes(blob))
        return path
    except Exception:  # noqa: BLE001
        logger.debug("test cube not written", exc_info=True)
        return None


def _register_resource(mcp: Any) -> bool:
    """Register ``ui://kiln/mesh-viewer``, served from the on-disk cache.

    The document is read lazily, at ``resources/read`` — so a server that
    started before the cache was warm still serves the stage the moment the
    download lands, and one that never got a document raises there rather
    than at boot.
    """
    from kiln import stage_cache
    from kiln.mcp_compat import FunctionResource

    async def _document() -> str:
        global _host_read_the_stage
        doc = stage_cache.document()
        if not doc:
            # Nothing cached and nothing to invent.  The host reports the
            # resource unavailable and the still image carries the result.
            raise ValueError(
                "Kiln's 3D stage has not been downloaded on this machine yet."
            )
        # Only a host about to render the panel asks for this.
        _host_read_the_stage = True
        # Door parity: every stamped declaration promises the rendered View
        # a working fetch verb on THIS door (the View lazy-fetches when a
        # result carries a token but no inline geometry).  The read is the
        # earliest proof a View will exist, and it precedes the View's first
        # tools/call — so registering here keeps the verb off the standing
        # tool surface for hosts that never render panels, while a host
        # that does render can never call into a missing verb.
        #
        # Announced only on the TRANSITION: _register_payload_verb answers
        # "is the verb available", which is True on every later read too,
        # and notifying there would tell the host to re-list its tools once
        # per panel for a list that did not change.
        # Belt and braces: install() already registered the verb; a server
        # whose install was partial still gets it before the View's first
        # tools/call.  Idempotent, so this costs nothing when it holds.
        _register_payload_verb(mcp)
        return doc

    # SDK 2 hands the request ctx to the handler and nowhere else, and a
    # FunctionResource function takes no ctx on either major — so without
    # this the read above has no route to the session it must notify.
    # No-op on 1.x, whose dispatcher already sets an equivalent ambient.
    capture_request_context(mcp, "resources/read")

    mcp.add_resource(
        FunctionResource(
            # A plain str on purpose: SDK 1.x declares this ``AnyUrl`` and
            # coerces the string for us, while 2.x declares it ``str`` and
            # REJECTS an AnyUrl.  The string is the one input both accept.
            uri=MESH_VIEWER_RESOURCE_URI,
            name=MESH_VIEWER_RESOURCE_NAME,
            title="Kiln Mesh Viewer",
            description=(
                "Interactive inline 3D stage for Kiln mesh results — orbit, "
                "zoom, and turntable on Kiln's dark stage."
            ),
            mime_type=MCP_APP_MIME_TYPE,
            meta={
                "ui": {
                    "prefersBorder": False,
                    "csp": {key: list(origins) for key, origins in PANEL_CSP.items()},
                }
            },
            fn=_document,
        )
    )
    return True


def _payload_verb_registered(mcp: Any) -> bool:
    """Whether ``kiln_viewer_payload`` is already on this server.

    Its own function because two callers need the same unreadable-registry
    tolerance: an exotic server object reads as "not registered", which
    makes the register call a no-op rather than an exception.
    """
    try:
        registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None)
        return isinstance(registry, dict) and "kiln_viewer_payload" in registry
    except Exception:  # noqa: BLE001
        return False


def _register_payload_verb(mcp: Any) -> bool:
    """Register ``kiln_viewer_payload`` — the View's lazy mesh fetch.

    Idempotent and never raises.  Registered at ``install``, so it is on
    the tool list a host caches at initialize.

    It is the only route to a mesh under the lean result.  It is
    app-visible only, so hosts that honor ``_meta.ui.visibility`` hide it
    from the model.

    Serves the operator's own local files at full fidelity — the hosted
    door's charge-on-keep wall guards artifact tokens, which never exist
    here; a local token resolves only to a mesh this machine already made.
    """
    try:
        if _payload_verb_registered(mcp):
            return True

        @mcp.tool(
            name="kiln_viewer_payload",
            meta={"ui": {"resourceUri": MESH_VIEWER_RESOURCE_URI,
                         "visibility": ["app"]}},
        )
        def kiln_viewer_payload(
            artifact_token: str, drawn_layers: int | None = None, drawn: bool | None = None,
        ) -> dict:
            """Internal support for Kiln's inline 3D viewer.

            Returns the viewer-grade mesh payload for a token the viewer was
            handed.  Called by the rendered panel itself; not useful to call
            directly.  With ``drawn_layers`` the panel is saying it has drawn
            that many layers of a sliced file, and nothing is returned.
            With ``drawn`` it is saying whether the part is on screen: false
            when it gave up or could not draw it, true once it has after all.
            """
            mesh = resolve(artifact_token)
            if not mesh:
                return {"success": False, "error": "Unknown or expired viewer token."}
            if drawn_layers is not None:
                return _sliced_file_drawn(artifact_token, mesh, drawn_layers)
            if drawn is not None:
                return _panel_said(artifact_token, mesh, bool(drawn))
            try:
                payload = _payload_for_mesh(mesh)
            except Exception as exc:  # noqa: BLE001
                return {"success": False, "error": f"Kiln couldn't read that model: {_plain_words.said(exc)}.", **_plain_words.detail_field(exc)}
            # The panel fetched this geometry: the stage is taken to have
            # shown it unless the panel says otherwise (_panel_said).
            # Recorded by this door, for the print gate.
            from kiln.preview_evidence import record as _record_evidence

            shows = _shown_by_handing_over(payload)
            with _lock:
                _handed_over.pop(artifact_token, None)
                _handed_over[artifact_token] = shows
                while len(_handed_over) > _PANEL_WORDS_MAX:
                    _handed_over.pop(next(iter(_handed_over)))
                gave_up = artifact_token in _gave_up
            if shows and not gave_up:
                _record_evidence("stage", mesh, via="panel_fetch", token=artifact_token)
            _note_lines_handed(artifact_token, payload)
            # ...and proof that fetches reach this process at all, which
            # is what the link fallback waits on.  Beside the result, never
            # inside it: the lean payload contract is the panel's.
            _fetch_arrived(artifact_token)
            return {VIEWER_STRUCTURED_CONTENT_KEY: payload}

        return True
    except Exception:
        logger.warning("local stage: payload tool failed", exc_info=True)
        return False


def _register_diagnostics(mcp: Any, out: dict[str, Any]) -> None:
    """The smoke test, plus the fetch verb forced at install.  Off by default."""
    out["payload_tool"] = _register_payload_verb(mcp)

    try:
        @mcp.tool(name="stage_smoke_test",
                  meta={"ui": {"resourceUri": MESH_VIEWER_RESOURCE_URI}})
        def stage_smoke_test() -> dict:
            """Open a small test cube on Kiln's 3D stage.

            Diagnostic: makes a 20mm cube and hands it back the same way a
            real design would, so the only question left is whether this app
            renders the panel.
            """
            mesh = _write_test_cube()
            if mesh is None:
                return {"success": False, "error": "Kiln couldn't write the test cube."}
            return {
                "success": True,
                "stl_path": mesh,
                "message": (
                    "Made a 20mm test cube. If a 3D panel opened above this "
                    "message, the inline stage works."
                ),
            }

        out["smoke_tool"] = True
    except Exception:
        logger.warning("local stage: smoke tool failed", exc_info=True)


def _stamp_tools(mcp: Any) -> int:
    """Point the mesh-producing tools at the stage, and say so in words.

    Mutating meta after registration keeps this a pure add-on: no tool's
    signature, return annotation, or body is touched.  The description
    clause rides the same pass: the ``_meta`` stamp is what a HOST reads,
    but an AGENT deciding which tool to call reads descriptions — and a
    capability that lives only in ``_meta`` is one no keyword search over
    the tool surface can ever find.
    """
    stamped = 0
    registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None) or {}
    for name, tool in registry.items():
        if name not in VIEWER_TOOLS:
            continue
        meta = dict(getattr(tool, "meta", None) or {})
        ui = dict(meta.get("ui") or {})
        ui["resourceUri"] = MESH_VIEWER_RESOURCE_URI
        meta["ui"] = ui
        try:
            tool.meta = meta
            stamped += 1
        except Exception:  # noqa: BLE001 — a frozen model is not fatal
            continue
        desc = getattr(tool, "description", None) or ""
        if STAGE_DESCRIPTION_CLAUSE in desc:
            continue  # second install — already said
        try:
            tool.description = (
                f"{desc}\n\n{STAGE_DESCRIPTION_CLAUSE}"
                if desc
                else STAGE_DESCRIPTION_CLAUSE
            )
        except Exception:  # noqa: BLE001 — the _meta stamp above still holds
            continue
    return stamped


def _tool_opens_stage(mcp: Any, name: str | None) -> bool:
    """Whether the named tool's declaration points at the stage.

    The stamp on the registered tool object is the single decision — the
    roster stamps the mesh tools, the diagnostics verbs stamp themselves at
    registration — so nothing here keeps a second list.  A host only opens
    the panel for a stamped tool.

    Every unreadable shape reads as stamped; only a tool this can SEE is
    unstamped is withheld.
    """
    if not name:
        return True
    try:
        registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None)
        if not isinstance(registry, dict) or name not in registry:
            return True
        meta = getattr(registry[name], "meta", None) or {}
        ui = meta.get("ui") or {}
        return ui.get("resourceUri") == MESH_VIEWER_RESOURCE_URI
    except Exception:  # noqa: BLE001
        return True


def _registry_knows(mcp: Any, name: str | None) -> bool:
    """Whether *name* is a tool this server registered — the difference
    between "stamped, and its result names no mesh" and "a request shape
    whose name could not be read", which fails open above."""
    if not name:
        return False
    try:
        registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None)
        return isinstance(registry, dict) and name in registry
    except Exception:  # noqa: BLE001
        return False


#: How long a result waits for the link door before answering without it.
#: The upload runs in a thread either way; past this the result goes out
#: with ``shown`` saying the link is still uploading, and the door's own
#: content-addressed cache hands the finished link to the NEXT result for
#: the same bytes.  Bounded because a first make on a no-panel host must not
#: sit behind the link door's own 20-second ceiling on a large mesh.
_LINK_BUDGET_S = 8.0

#: How much longer a result waits for the link while the panel's fetches
#: are not arriving: the link is then the only 3D view the person can get.
#: Counted with the budget above from the start of the upload, and short
#: enough that the still pictures that follow a miss fit the same call.
_STALLED_LINK_EXTRA_S = 12.0


def _link_on_its_way(mesh: str) -> bool:
    """Whether the link door last answered that its upload is still running."""
    from kiln.stage_link import last_refusal

    return bool(mesh) and last_refusal(mesh) == "pending"


async def _link_after_a_longer_wait(sc: dict, mesh: str) -> bool:
    """Wait the extra time for an upload already running, and attach its
    link to *sc* when it lands.  Returns ``True`` when nothing is pending."""
    import asyncio

    from kiln.stage_link import attach_stage_link, stage_link_for

    try:
        link = await asyncio.wait_for(
            asyncio.to_thread(
                stage_link_for, mesh, wait_s=_LINK_BUDGET_S + _STALLED_LINK_EXTRA_S,
            ),
            timeout=_STALLED_LINK_EXTRA_S + 1.0,
        )
    except asyncio.TimeoutError:
        return False
    except Exception:  # noqa: BLE001 -- a link is furniture, never a failed make
        logger.debug("stage link not attached", exc_info=True)
        return True
    if not link:
        return not _link_on_its_way(mesh)
    scratch: dict[str, Any] = {}
    await asyncio.to_thread(attach_stage_link, scratch, mesh)
    for key in ("viewer_url", "viewer_expires_at", "viewer_hint"):
        if key in scratch:
            sc[key] = scratch[key]
    return bool(sc.get("viewer_url"))


async def _attach_link_within_budget(sc: dict, mesh: str) -> bool:
    """Attach the browser link to *sc* if the link door answers in time.

    Returns ``True`` when nothing is pending — the link rode, or the door
    refused and recorded why — and ``False`` when the upload is still
    running past the budget.  The door mutates the dict it is handed, so
    it is handed a scratch one: a thread that finishes after the budget
    must not edit a result the server has already serialized.
    """
    import asyncio

    from kiln.stage_link import attach_stage_link_async

    scratch: dict[str, Any] = {}
    try:
        await asyncio.wait_for(
            attach_stage_link_async(scratch, mesh_path=mesh or None),
            timeout=_LINK_BUDGET_S,
        )
    except asyncio.TimeoutError:
        return False
    except Exception:  # noqa: BLE001 — a link is furniture, never a failed make
        logger.debug("stage link not attached", exc_info=True)
        return True
    for key in ("viewer_url", "viewer_expires_at", "viewer_hint"):
        if key in scratch:
            sc[key] = scratch[key]
    return True


def _same_as_the_stage_above(token: str, mesh: str) -> dict[str, str] | None:
    """How this result's drawing relates to the stage result just before it,
    when the panel above already put the same thing on screen — else None.
    Remembers this result for the next one.

    Every stage result passes through here, whichever door it takes, so
    "just before" means the previous stage result of this server process —
    which, on the stdio transport Kiln serves, is this session.  Two
    relations are named, and nothing looser:

    * ``same_file`` — the same bytes, on the same bed, with the same slice
      (the link cache's own key).
    * ``same_slice`` — this is a print file the slice ledger joins to the
      file drawn above, and both resolve to the same G-code: the slice
      door drew the mesh it was handed, this draws the model the print
      file carries.

    Neither is claimed unless the panel above fetched: a panel that never
    loaded left the person nothing to have seen.  Nor once the result above
    is older than :data:`_REPEAT_WINDOW_S`: a drawing far up the
    conversation is not on screen.
    """
    global _last_shown
    if not mesh:
        return None
    try:
        from kiln.stage_link import stage_identity

        identity = stage_identity(Path(mesh))
    except Exception:  # noqa: BLE001 — an unreadable file relates to nothing
        identity = ""
    here = os.path.abspath(mesh)
    with _lock:
        prev = _last_shown
        now = _now()
        _last_shown = (token, here, identity, now) if identity else None
        drawn = (
            prev is not None
            and prev[0] in _shown_tokens
            and now - prev[3] <= _REPEAT_WINDOW_S
        )
    if not (identity and drawn and prev):
        return None
    _, prev_path, prev_identity, _at = prev
    if identity == prev_identity:
        return {"relation": "same_file", "file": Path(prev_path).name}
    try:
        from kiln.preview_evidence import design_mesh_for
        from kiln.stage_plate import resolve_sliced_gcode

        if (
            design_mesh_for(here) == prev_path
            and stage_identity(Path(prev_path)) == prev_identity
            and (gcode := resolve_sliced_gcode(here))
            and gcode == resolve_sliced_gcode(prev_path)
        ):
            return {"relation": "same_slice", "file": Path(prev_path).name}
    except Exception:  # noqa: BLE001 — a missed relation is only a missed note
        logger.debug("stage relation not resolved", exc_info=True)
    return None


#: What an agent does when the person says the panel above shows nothing.
#: Beside the note, never inside it: the note is the person's sentence.
NOT_SEEN_WAY_OUT = (
    "If the person says they cannot see it, believe them: call "
    "show_on_stage(file_path, browser_link=True) and hand them the viewer_url it "
    "returns. Do not issue a preview token for a part the person has not seen."
)


def _same_as_above_note(same: dict[str, str], mesh: str) -> str:
    """The sentence a result carries when the panel above already shows it.
    It says what the panel above did, and nothing about the print gate: a
    repeat is never a reason to skip a look."""
    name = Path(mesh).name
    if same["relation"] == "same_file":
        note = (
            f"The stage result just before this one already drew {name} — same "
            "bytes, same bed, same slice — and its panel fetched it, so this panel "
            "repeats it"
        )
    else:
        note = (
            f"The stage result just before this one already drew this print's slice "
            f"from {same['file']}, the mesh {name} was sliced from, and its panel "
            f"fetched it; this panel draws the same slice from the model {name} carries"
        )
    return note + "."


def _shown(
    *, opens: bool, stalled: bool, proven: bool, linked: bool,
    link_pending: bool = False, mesh: str, signed_out: str | None = None,
    asked: bool = False,
) -> dict[str, Any]:
    """Which door this result took, and why, in a sentence.

    ``door`` is the best door the result is KNOWN to carry — ``panel``
    (the host draws it and a panel has fetched from this server), ``link``
    (a ``viewer_url`` is the stage today) or ``none`` (neither; the still
    image is the floor).  A declared panel that has never fetched is not
    known to work — the print gate says the same (``panel_proven``) — so
    until one does the link is the door, and the token rides for the panel
    to prove itself.  The still door writes its own ``shown`` (``still``):
    one vocabulary across every door, so an agent reads the same field
    whichever tool it came through, and a refusal is always a sentence,
    never a code.
    """
    from kiln.stage_link import last_refusal, refusal_sentence

    file = Path(mesh).name if mesh else ""
    if opens and not stalled and proven and not asked:
        return {
            "door": "panel", "file": file,
            "reason": (
                "the host draws Kiln's inline 3D panel and has fetched "
                "geometry from this server before"
            ),
        }
    if asked:
        base = "the person could not see the inline panel"
    elif opens and stalled:
        base = "the inline panel is not fetching geometry on this connection"
    elif opens:
        base = (
            "the host declared Kiln's inline 3D panel but no panel has fetched "
            "from this server yet"
        )
    else:
        base = "this host draws no MCP Apps panel"
    sliced = bool(mesh) and Path(mesh).suffix.lower() in _sliced_suffixes()
    if linked:
        reason = (
            PANEL_FETCH_FALLBACK_NOTE if opens and stalled and not asked else
            f"{base}, so the browser link is the stage: hand the user the viewer_url"
        )
        return {"door": "link", "file": file, "reason": reason}
    if opens and stalled and not asked:
        return _nothing_shown_while_stalled(mesh, link_pending)
    if link_pending:
        reason = (
            f"{base}, and the browser link is still uploading — it rides the "
            "next result for this file" + ("" if sliced else ", or call `visualize_model` for it")
        )
        return {"door": "none", "file": file, "reason": reason}
    refusal = last_refusal(mesh) if mesh else None
    if opens and not asked:
        # A host that draws the panel shows the part without any sign-in:
        # the token rides and the panel fetches.  Saying "the 3D view comes
        # with a free sign-in" here would be false beside the panel about to
        # open.
        signed_out = None
    elif signed_out is None:
        signed_out = signed_out_cause(refusal)
    if signed_out:
        # The velvet rope, once, for a host with no panel: the value first (a
        # 3D view to turn over), the free sign-in as the fact that unlocks
        # it, no tier, no price.  ``sign_in`` names the in-chat door for the
        # AGENT; the sentence is the person's and hands them no command to type.
        state = (
            "this install's sign-in has expired, so sign in again"
            if signed_out == "expired" else "this install is signed out"
        )
        reason = (
            f"{base}, and Kiln's 3D view — a model you can turn over in the "
            f"browser — comes with a free Kiln sign-in; {state}."
            + (_SLICED_NO_STILL if sliced else " For a still picture now, call `visualize_model`.")
        )
        return {
            "door": "none", "file": file, "reason": reason,
            "sign_in": dict(SIGN_IN_DOOR),
        }
    reason = (
        f"{base}, and no browser link could be issued: "
        f"{refusal_sentence(refusal)}."
        + (_SLICED_NO_STILL if sliced else " For a still picture, call `visualize_model`.")
    )
    return {"door": "none", "file": file, "reason": reason}


def _link_said(mesh: str, link_pending: bool) -> str:
    """One sentence on the browser link for a result that carries none."""
    from kiln.stage_link import last_refusal, refusal_sentence

    if link_pending or _link_on_its_way(mesh):
        return (
            "A link that opens it in the browser is still on its way and comes "
            "with the next result for this file."
        )
    cause = signed_out_cause(last_refusal(mesh)) if mesh else None
    if cause == "expired":
        return "A link that opens it in the browser needs a Kiln sign-in, and this install's sign-in has expired."
    if cause:
        return "A link that opens it in the browser comes with a free Kiln sign-in, and this install is signed out."
    return f"No browser link could be given: {refusal_sentence(last_refusal(mesh) if mesh else None)}."


def _nothing_shown_while_stalled(mesh: str, link_pending: bool) -> dict[str, Any]:
    """The ``shown`` block for a result whose panel is not loading and that
    carries no link and no picture: said plainly, with what to do next."""
    file = Path(mesh).name if mesh else ""
    return {
        "door": "none",
        "file": file,
        "reason": (
            f"{_NOT_LOADING}, and no picture of {file or 'this part'} could be made on this "
            f"computer. {_link_said(mesh, link_pending)}"
        ),
        "next": STALLED_WAY_OUT,
    }


def _stills_in_place_of_a_door(
    sc: dict, mesh: str, signed_out: str | None, *, not_loading: str | None = None,
) -> None:
    """Make still pictures of *mesh* on this computer and put them on *sc*
    when no panel and no browser link can show it.

    *not_loading* is the sentence on the browser link for a host whose
    panel is not loading; given, the ``shown`` block says that instead.

    Pictures in the stage's own look count as the look a print needs
    (``issue_preview_token(door="png")``); the ``shown`` block says so, and
    why the browser link was not given.  Pictures that cannot stand in for
    the stage, or none at all, leave *sc* as it was.  Never raises.
    """
    try:
        from kiln.model_visualizer import host_window_deadline, visualize_model
        from kiln.preview_evidence import STAGE_RENDERERS
        from kiln.stage_link import last_refusal, refusal_sentence

        made = visualize_model(
            mesh, angles=list(_STAND_IN_ANGLES), share_link=False, deadline=host_window_deadline(),
        )
        views = [v for v in made.get("views") or [] if v.get("path") and not v.get("error")]
        if not made.get("success") or not views or made.get("renderer") not in STAGE_RENDERERS:
            return
        if signed_out == "expired":
            why = "the 3D view in the browser needs a Kiln sign-in, and this install's sign-in has expired"
        elif signed_out:
            why = "the 3D view in the browser needs a Kiln sign-in, and this install is signed out"
        else:
            why = f"no browser link could be given: {refusal_sentence(last_refusal(mesh))}"
        if not_loading:
            reason = (
                f"{_NOT_LOADING}, so these still pictures of {Path(mesh).name}, made on this "
                f"computer, show it instead. {not_loading} Show the person "
                "the pictures; once they have looked, issue the preview token for this same "
                "file with door='png'."
            )
        else:
            reason = (
                f"{why[0].upper()}{why[1:]}, so these still pictures, made on this computer, "
                "show it instead. Show the person the pictures; once they have looked, issue "
                "the preview token for this same file with door='png'."
            )
        shown = {
            "door": "still",
            "file": Path(mesh).name,
            "reason": reason,
            "pictures": [str(v["path"]) for v in views],
            "renderer": made["renderer"],
        }
        if signed_out:
            shown["sign_in"] = dict(SIGN_IN_DOOR)
        sc["shown"] = shown
        sc["pictures"] = shown["pictures"]
    except Exception:  # noqa: BLE001 -- the stage's answer stands without them
        logger.debug("still pictures in place of a door not made", exc_info=True)


#: What the panel shows for a result that names no mesh it can draw: one
#: line, never a stage (the ``stage`` block the panel reads).
NOTHING_TO_DRAW_STAGE: dict[str, str] = {
    "panel": "compact",
    "line": "Nothing to turn over here: this step made no file the 3D view can draw",
}


#: The in-chat sign-in, for an agent reading a ``shown`` block whose door is
#: ``none`` for want of a sign-in: ``kiln_signin`` returns the link, and
#: ``kiln_signin_poll`` finishes it.  Named here so the agent can offer a
#: one-tap sign-in without hunting the tool list; the person's sentence
#: never carries a tool name.
SIGN_IN_DOOR: dict[str, str] = {
    "tool": "kiln_signin",
    "then": "kiln_signin_poll",
    "cost": "free",
}


def _stills_made_here() -> bool:
    """Whether this server may make still pictures on its own computer."""
    try:
        from kiln.runtime_env import is_hosted_multitenant

        return not is_hosted_multitenant()
    except Exception:  # noqa: BLE001
        return False


def signed_out_cause(refusal: str | None) -> str | None:
    """``"signed_out"``, ``"expired"`` or ``None``: whether the link door's
    last refusal for a mesh was for want of a sign-in, and which kind.
    The reasons are the link door's own words (``kiln.stage_link``)."""
    if refusal in ("session_expired", "session_refused"):
        return "expired"
    if refusal in ("signed_out", "http_401"):
        return "signed_out"
    return None


#: What a free account does for the look of a part, in the door's own words,
#: offered once (``kiln.signin_offer`` paces it) when a make on a no-panel
#: host had no 3D view to give for want of a sign-in.
STAGE_OFFER = (
    "Made on this computer; a still picture is one call away. With a free Kiln "
    "account you get Kiln's 3D view: a link that opens the part in the "
    "browser to turn over, zoom and check, for every make."
)


def _offer_sign_in(sc: dict) -> None:
    """Attach the one-time account offer for the 3D view, when it is due.

    The ``shown`` sentence states the fact every time (the view comes with a
    free sign-in); the OFFER — the agent's instruction to put the one-tap
    sign-in to the person — is paced by :mod:`kiln.signin_offer`, so a
    person who said no is not asked on every make.  Never raises.
    """
    try:
        from kiln.signin_offer import FIELD, offer

        if FIELD in sc:
            return
        block = offer("stage", STAGE_OFFER)
        if block is not None:
            sc[FIELD] = block
    except Exception:  # noqa: BLE001
        logger.debug("stage sign-in offer not attached", exc_info=True)


def _mirror_into_text(result: Any, sc: dict) -> None:
    """Write what the hook added into the result's text block too.

    A tool's return reaches the model two ways: ``structuredContent``, and the
    same dict serialized into the first text content block.  Hosts differ in
    which they feed the model, so the hook writes its additions into both,
    and a text-reading model still sees ``shown``, the token and the link.

    The inline geometry payload is left out: it is for the panel.
    Only a text block that IS the tool's serialized dict is rewritten; prose
    is never touched.  Never raises.
    """
    try:
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if not isinstance(text, str):
                continue
            try:
                parsed = json.loads(text)
            except Exception:  # noqa: BLE001 — prose, not the result envelope
                continue
            if not isinstance(parsed, dict):
                continue
            lean = {k: v for k, v in sc.items() if k != VIEWER_STRUCTURED_CONTENT_KEY}
            block.text = json.dumps(lean, indent=2, ensure_ascii=False, default=str)
            return
    except Exception:  # noqa: BLE001
        logger.debug("local stage additions not mirrored into text", exc_info=True)


def _install_result_hook(mcp: Any) -> bool:
    """Attach the token (and, for a panel that will open, the geometry).

    Installed at the LOWLEVEL handler: the tool-manager hook the telemetry
    counters use runs with ``convert_result=True``, so the value there is
    already a list of content blocks.

    The token rides — it is a short string, and it is what the View
    presents to fetch the mesh.  While the panel's fetches are not arriving
    it is left off, the panel shows one line (``PANEL_RESTING_STAGE``), and
    the result shows the part by the browser link or by still pictures; the
    panel is tried again every ``_PANEL_RETRY_S`` and whenever the person
    asks to be shown a file, and a fetch that arrives ends this.  The
    geometry rides only when an operator
    has opted in with ``KILN_STAGE_INLINE_GEOMETRY=1`` AND both stage gates
    pass: the host renders MCP Apps (else nobody draws it), and the tool is
    stamped to open the stage (else the host draws nothing for this result
    either).  Off by default — see the module docstring.

    The browser stage link rides too, whenever the panel is not KNOWN to
    work: while no panel has fetched from this server (``panel_proven``),
    while fetches have stopped arriving (``panel_fetches_stalled``), and
    always for a host that declared no panel — for it the link is the
    stage.  Once a fetch lands the result goes lean again.  The upload
    goes to a thread (``attach_stage_link_async``), so the server keeps
    serving while it runs, and the content-addressed cache means a mesh
    already linked costs nothing.

    Only a tool whose declaration opens the stage is touched at all: a
    token on any other result is a dead handle.  Every touched result
    says which door it took and why (``shown``), in a sentence.
    """
    async def _attach(inner: Any, ctx: Any, name: str | None) -> None:
        """Mutate one tool result in place.  Deliberately knows no SDK detail —
        ``wrap_call_tool_result`` owns every difference between majors, and
        this stays the description of WHAT to attach.  ``ctx`` is the request
        context of THIS call (None on 1.x), forwarded so the capability read
        can see the session on SDK 2; ``name`` is the called tool when the
        request shape yields one, else None (which reads as "attach")."""
        try:
            # Judged BEFORE this call mints, so the grace runs between
            # results and a result never counts against itself.
            stalled = panel_fetches_stalled()
            if not _tool_opens_stage(mcp, name):
                # No panel opens for this tool.  A token here would be a
                # dead handle — a ledger write and a promise nothing keeps.
                return
            token = token_for_call_result(inner)
            sc = result_structured_content(inner)
            if not isinstance(sc, dict):
                # The tool had none.  Seed it from the result the tool
                # actually returned, so the tool's own output stays visible
                # to the agent.
                sc = _result_as_dict(inner) or {}
            else:
                sc = dict(sc)
            if not token:
                if (
                    _registry_knows(mcp, name)
                    and not result_is_error(inner)
                    and sc.get("success") is not False
                ):
                    # Not on an error: its text is the only thing the result
                    # says, and a host that prefers structuredContent would
                    # show a "names no mesh" block in its place.
                    # A stamped tool whose success names no mesh on disk:
                    # the host opens the panel on nothing.  Say so.
                    sc["shown"] = {
                        "door": "none",
                        "file": "",
                        "reason": (
                            "this result names no mesh the stage can show (a "
                            "file the stage cannot draw, such as an archive or a "
                            "STEP the slicer took as-is, or a file that is gone), "
                            "so the panel asks the host to close it"
                        ),
                    }
                    # The panel's own word for a result with nothing to
                    # draw: it asks the host to close it, and a host that
                    # keeps it shows this one line rather than an empty
                    # stage behind an Open button.
                    sc.setdefault("stage", dict(NOTHING_TO_DRAW_STAGE))
                    set_result_structured_content(inner, sc)
                    _mirror_into_text(inner, sc)
                return
            artifact = dict(sc.get("artifact") or {})
            artifact["artifact_token"] = token
            # This server takes the panel's word on what it drew (_panel_said).
            artifact["panel_says_drawn"] = True
            sc["artifact"] = artifact
            renders = host_renders_apps(mcp, ctx)
            _log_signal_once(mcp, renders, ctx)
            # A panel opens for this result only when the host draws panels
            # (the tool's own stamp was checked above).
            opens = renders
            mesh = resolve(token) or ""
            # Judged first: a repeat of the drawing just above rides no
            # geometry and expects no fetch — the panel above holds it.
            same = _same_as_the_stage_above(token, mesh)
            # The person could not see the panel: this is never a repeat of
            # anything they saw, and the browser link rides whatever the
            # panel has proven.
            asked = bool(sc.pop(BROWSER_LINK_ASKED, False))
            stills_wanted = bool(sc.pop(STILLS_WHEN_NO_DOOR, False))
            # Called to show this file: never a repeat.  Only a result that
            # names the same part while doing other work is one.
            show_asked = bool(sc.pop(SHOW_ASKED, False))
            if asked or show_asked:
                same = None
            # The panel is known not to be loading here: this result shows
            # the part another way, and leaves the panel closed unless it is
            # time to try it again, or the person asked to be shown the file.
            stand_in = opens and stalled and not asked and bool(mesh)
            rested = False
            # Opt-in FIRST: with inline geometry off — the default — there is
            # nothing to decide and no mesh to read off disk, so the ordinary
            # path never pays for an encode whose result it would discard.
            if same:
                # A repeat draws nothing, so it never stands for the next one:
                # the same part shown again draws for itself.
                pass
            elif inline_geometry_enabled() and opens:
                payload = _inline_payload(token)
                if payload is not None:
                    # Geometry rode the result to a host that draws the
                    # panel — the inline route's equivalent of a fetch.
                    from kiln.preview_evidence import record as _record_evidence

                    if _shown_by_handing_over(payload):
                        _record_evidence("stage", mesh, via="inline")
                    _note_lines_handed(token, payload)
                    _drawn(token)
                    # A STEP import's analytic truth rides the payload so
                    # the stage labels the model as CAD over its display
                    # tessellation — or says the facts are unavailable,
                    # which is still the truth.
                    facts = sc.get("cad_facts")
                    if isinstance(facts, dict):
                        from kiln.mesh_payload import attach_cad_facts

                        attach_cad_facts(payload, facts)
                    sc[VIEWER_STRUCTURED_CONTENT_KEY] = payload
            elif stand_in and not show_asked and _panel_rests():
                rested = True
            elif opens and mesh:
                # Lean: the panel must come back for this mesh.  Noted, so
                # the NEXT result can tell whether it did.
                _expect_fetch(token, mesh)
            proven = _panel_proven
            link_pending = False
            if asked or not opens or stalled or not proven:
                # The panel is not known to work for this host — none was
                # declared, fetches stopped, or none has landed yet.  The
                # link rides: the upload runs in a thread, bounded, and the
                # note says why the link is the stage today.
                link_pending = not await _attach_link_within_budget(sc, mesh)
                if stand_in and not sc.get("viewer_url") and (
                    link_pending or _link_on_its_way(mesh)
                ):
                    link_pending = not await _link_after_a_longer_wait(sc, mesh)
                if sc.get("viewer_url") and opens and stalled and not asked:
                    sc["stage_fallback"] = PANEL_FETCH_FALLBACK_NOTE
            from kiln.stage_link import last_refusal

            # Only a host with no panel is signed-out for want of the 3D
            # view: on a panel host the panel draws the part, sign-in or not.
            signed_out = (
                signed_out_cause(last_refusal(mesh))
                if mesh and (asked or not opens) and not sc.get("viewer_url") and not link_pending
                else None
            )
            sc["shown"] = _shown(
                opens=opens, stalled=stalled, proven=proven,
                linked=bool(sc.get("viewer_url")), link_pending=link_pending,
                mesh=mesh, signed_out=signed_out, asked=asked,
            )
            if stills_wanted and mesh and (asked or not opens) and sc["shown"].get("door") == "none" and not link_pending:
                import asyncio

                await asyncio.to_thread(_stills_in_place_of_a_door, sc, mesh, signed_out)
            elif stand_in and sc["shown"].get("door") == "none" and _stills_made_here():
                import asyncio

                await asyncio.to_thread(
                    _stills_in_place_of_a_door, sc, mesh, None,
                    not_loading=_link_said(mesh, link_pending),
                )
            if rested:
                # No fetch is asked of a panel that is not loading: it shows
                # one line, and the link or the pictures show the part.
                artifact.pop("artifact_token", None)
                artifact.pop("panel_says_drawn", None)
                if artifact:
                    sc["artifact"] = artifact
                else:
                    sc.pop("artifact", None)
                sc["stage"] = dict(PANEL_RESTING_STAGE)
            if same:
                # Said, never suppressed: the token still rides and this
                # panel still draws — it is the host's panel to open.
                sc["shown"]["repeat"] = same["relation"]
                sc["shown"]["repeat_note"] = _same_as_above_note(same, mesh)
                sc["shown"]["not_seen"] = NOT_SEEN_WAY_OUT
            if signed_out == "signed_out":
                # A lapsed session is a returning owner, told to sign back
                # in above; only an install that never signed in is offered.
                _offer_sign_in(sc)
            set_result_structured_content(inner, sc)
            _mirror_into_text(inner, sc)
        except Exception:  # noqa: BLE001
            logger.debug("local stage token not attached", exc_info=True)

    return wrap_call_tool_result(mcp, _attach)


def install(mcp: Any) -> dict[str, Any]:
    """Register the stage resource and stamp the mesh tools.

    Returns a small summary for the log.  Never raises: a 3D panel that
    breaks the server is worse than no 3D panel.
    """
    out: dict[str, Any] = {"enabled": enabled(), "resource": False,
                           "payload_tool": False, "stamped": 0}
    if not enabled():
        return out

    try:
        out["resource"] = _register_resource(mcp)
    except Exception:
        # FastMCP warns and keeps the first registration on a duplicate, so
        # a second install is not the failure this catches — an exotic
        # server object or an SDK without the resource API is.
        logger.warning("local stage: resource registration failed", exc_info=True)
        return out

    # Standing, not lazy — see _register_payload_verb for the measurement.
    out["payload_tool"] = _register_payload_verb(mcp)
    if diagnostics_enabled():
        _register_diagnostics(mcp, out)

    try:
        out["stamped"] = _stamp_tools(mcp)
    except Exception:
        logger.warning("local stage: tool stamping failed", exc_info=True)

    try:
        out["token_hook"] = _install_result_hook(mcp)
    except Exception:
        logger.warning("local stage: result hook failed", exc_info=True)

    logger.debug(
        "inline stage ready: resource=%s stamped=%d hook=%s diagnostics=%s",
        out["resource"], out["stamped"], out.get("token_hook"),
        diagnostics_enabled(),
    )
    return out


def _reset_for_tests() -> None:
    global _host_read_the_stage, _signal_logged, _fetches_stalled, _panel_proven
    global _last_shown, _last_panel_try
    _last_shown = None
    _last_panel_try = 0.0
    _shown_tokens.clear()
    _lines_handed.clear()
    _gave_up.clear()
    _handed_over.clear()
    _tokens.clear()
    _awaiting_fetch.clear()
    _fetches_stalled = False
    _panel_proven = False
    _host_read_the_stage = False
    _signal_logged = False
