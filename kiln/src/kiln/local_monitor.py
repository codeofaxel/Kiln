"""Kiln's inline print monitor, served by a locally installed Kiln.

WHAT THIS IS
------------
When an agent checks on a print, the host can open a live monitor panel
right in the conversation — state, progress, wall-clock finish, temps, and
the camera when a print is running — instead of leaving a status paragraph
to go stale in the transcript.  That panel is an MCP App (SEP-1865), the
same mechanism as the 3D stage next door in :mod:`kiln.local_stage`, and
this module is the same shape of door: resource registration, tool
stamping, and a result hook, all pure add-ons.

The panel document comes from :mod:`kiln.stage_cache` (fetched from the
hosted API, cached on disk); the payload it renders is the
``kiln.monitor.v1`` wire from :mod:`kiln.monitor_payload` — the same
contract the hosted connector's panel speaks, composed here from this
process's own printer registry.  This process holds the printer connection
(for Bambu, the one MQTT session), which is exactly why the panel must be
served from HERE and never from a sibling process.

WHAT RIDES THE RESULT, AND WHAT DOES NOT
----------------------------------------
The snapshot rides each monitor result: state, progress, temperatures,
the account and coverage axes — a few kilobytes of short strings.  It is
what the panel paints the instant the result lands, and the agent's own
watch loop (the repeated ``monitor_print`` calls it was already making)
keeps a panel current on a host that grants the view no callback.

The camera frame does NOT ride the result.  The panel fetches it itself:
it polls ``kiln_monitor_snapshot`` with ``include_camera`` through the
host's ``tools/call`` proxy, as the stage's view fetches geometry through
``kiln_viewer_payload``.  The verb is registered at install, so it is on
the tool list the host reads at initialize.  The snapshot file the report
saved is named in the result's ``live_monitor.snapshot_file``, for the
agent; the report's own ``Camera:`` line says where the PERSON sees the
camera (see WHAT THE RESULT SAYS ABOUT THE PANEL below).
``KILN_MONITOR_INLINE_CAMERA=1`` puts the frame in the result for a host
that renders panels and cannot proxy tools back.

The print's reports do NOT ride the result either.  They come on the same
poll, for the panel to draw, and the panel names the ones it drew in the
poll's ``drew`` (:func:`_reports_for_panel`).

WHAT THE RESULT SAYS ABOUT THE PANEL
------------------------------------
A declared MCP Apps extension does not prove a panel is drawn where the
person is looking, so every monitor result carries a ``Live monitor:``
line in the text report and a ``live_monitor`` block in
``structuredContent``, graded by the evidence this process actually holds:

* ``none`` — the host declared nothing and has read no panel document.
  The payload is withheld, the line names the web monitor
  (``app.kiln3d.com/monitor``), and no panel is claimed.
* ``attached`` — the host DECLARED the extension, nothing more.  The
  payload rides; the line says it is attached and where to look if no
  panel is drawn.
* ``open`` — the host has READ the monitor document this session, or a
  panel has polled ``kiln_monitor_snapshot``: the panel is proven to draw
  here, and the line says it is open and refreshing itself.

A report the wait hands over (:func:`carried_report`) brings no panel with
it, so it is ``open`` only while a panel polls, ``closed`` in an app that
draws panels and has none up, and ``none`` only in an app that draws none:
the same app is never told two different things.

The description clause stamped on the tools tells the agent to repeat
that line, never to assume a panel from the description.

THE ONE PROCESS THAT OWNS THE PRINTER
-------------------------------------
The panel is served by the process that already holds the printer
session; this door never spawns a sibling for it.  It lives inside the
server that owns the connection, and its status axis is a direct
in-process read.

THE ACCOUNT AXIS
----------------
The panel is free; using it live asks for the free Kiln account.  The
payload carries ``account.signed_in`` (resolved the same way
``monitor_twin.publish`` resolves it) and the panel renders the sign-in
invitation instead of the live view when it is false.  This gates the
premium RENDERING only: the text report, the camera snapshot file, and
every reading in it stay exactly as available as they have always been,
signed in or not — the floor never moves.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import re
import time
from typing import Any

from kiln import plain_words as _plain_words
from kiln.mcp_compat import (
    an_app_is_calling,
    result_is_error,
    result_structured_content,
    set_result_structured_content,
    tool_result_blocks,
    wrap_call_tool_result,
)
from kiln.monitor_payload import (
    MONITOR_STRUCTURED_CONTENT_KEY,
    compose_monitor_payload,
    is_active_print_state,
)
from kiln.printers.base import row_run_state

logger = logging.getLogger(__name__)

#: Opt out of the inline monitor (matches ``KILN_NO_LOCAL_STAGE`` next door).
_OPT_OUT_ENV = "KILN_NO_LOCAL_MONITOR"

#: Opt IN to the camera frame riding the result payload — the
#: ``KILN_STAGE_INLINE_GEOMETRY`` lever's monitor twin.  Off by default;
#: the panel fetches the frame through its own poll verb instead.
_INLINE_CAMERA_ENV = "KILN_MONITOR_INLINE_CAMERA"

#: What the lean result says in the frame's place.  The agent reads
#: ``structuredContent``, and a payload with no ``camera`` key would read
#: as a printer with no camera — this says the frame was withheld on
#: purpose, where the panel gets it, and where the agent's own copy is.
CAMERA_FETCHED_BY_PANEL_NOTE = (
    "camera frame not inlined: the panel fetches it through "
    "kiln_monitor_snapshot, and the report's Camera line names the saved "
    "snapshot file"
)

#: The ui:// URI monitor tool declarations point at via _meta.ui.resourceUri.
PRINT_MONITOR_RESOURCE_URI = "ui://kiln/print-monitor"

#: Resource name shown in host resource listings.
PRINT_MONITOR_RESOURCE_NAME = "kiln_print_monitor"

#: Appended to every monitor tool's description at stamp time — the
#: ``STAGE_DESCRIPTION_CLAUSE`` precedent: the ``_meta`` stamp is what a
#: HOST reads, but an AGENT deciding which tool to call reads descriptions,
#: and a capability that lives only in ``_meta`` is one no keyword search
#: over the tool surface can find.  Derived from roster membership, never
#: hand-typed per tool.
MONITOR_DESCRIPTION_CLAUSE = (
    "INLINE LIVE MONITOR: in apps that draw MCP Apps panels, this tool's "
    "result also carries Kiln's inline print monitor — a live panel with "
    "progress, temperatures, and the camera while a print runs. The "
    "result's own 'Live monitor:' line says whether that panel is open "
    "here, attached but unconfirmed, or not available in this app (then it "
    "names the web monitor instead); repeat what that line says and never "
    "tell the person a panel is open on the strength of this description. "
    "The panel polls the printer itself once open, so it needs no call to "
    "refresh it. The report does: while a print runs, the person is shown "
    "this whole report every 10 minutes or every 10% of the print, and "
    "await_print_completion comes back with it each time it is due. Calling "
    "this tool again while the panel is live returns the text report with a "
    "one-line card, not a second panel. Pass "
    "show_panel=True only when the person asks to see the panel again. "
    "Free with a Kiln sign-in; the text report below is always complete "
    "on its own."
)

#: Where the person sees the live monitor when the app they are in draws
#: no panel.  Spelled as every other door spells it (``server.py``'s
#: phone guidance), never as a tool argument.
WEB_MONITOR_URL = "app.kiln3d.com/monitor"

#: The ``Live monitor:`` line the text report ends with, and the
#: ``live_monitor.note`` the structured block carries, keyed by the
#: evidence grade (``none`` / ``attached`` / ``open``) — see the module
#: docstring, WHAT THE RESULT SAYS ABOUT THE PANEL.  The ``repeat`` grade
#: is ``open`` proven by the panel's own poll, said in the repeat's words.
LIVE_MONITOR_LINES: dict[str, str] = {
    "none": (
        "Live monitor: this app does not show Kiln's live panel; the live "
        f"monitor with the camera is at {WEB_MONITOR_URL} (sign-in required)."
    ),
    "attached": (
        "Live monitor: Kiln's live panel is attached to this result because "
        "this app said it draws MCP Apps panels. If no panel is drawn above, "
        f"the live monitor with the camera is at {WEB_MONITOR_URL} (sign-in "
        "required)."
    ),
    "open": "Live monitor: the live panel is open above and refreshes itself.",
    "repeat": (
        "Live monitor: the panel an earlier call opened is still live above "
        "and refreshes itself."
    ),
    # A report a wait handed over, in an app that draws panels but has none
    # up now (none was opened, it was closed, or its tab is hidden).
    "closed": f"Live monitor: not open in this app right now; it is also at {WEB_MONITOR_URL} (sign-in required).",
}

#: What the report's ``Camera:`` line says to the person; the saved frame's
#: path follows on its own line for the agent (:data:`AGENT_STILL_LINE`),
#: and in ``live_monitor.snapshot_file``.
CAMERA_LINES: dict[str, str] = {
    "none": (
        "Camera: frame captured; the live camera is in the monitor at "
        f"{WEB_MONITOR_URL}."
    ),
    "attached": (
        "Camera: frame captured; the live camera is in the panel above when "
        f"it is drawn, otherwise at {WEB_MONITOR_URL}."
    ),
    "open": "Camera: live in the panel above.",
    "repeat": "Camera: live in the panel above.",
    "closed": f"Camera: frame captured; the live camera is in the monitor at {WEB_MONITOR_URL}.",
}

#: The same line in a report the panel draws, which tells of a moment gone by:
#: the saved frame's path is the agent's and never reaches the panel.
PANEL_REPORT_CAMERA_LINE = "Camera: frame captured."

#: The line after ``Camera:``, also ``live_monitor.snapshot_note``: the panel is
#: the person's view, and this saved frame is the agent's own to look at.
AGENT_STILL_LINE = (
    "Your own still of this moment, to look at and judge the print by: {path} "
    "(a file on this computer for you, not a link to give the person)."
)

#: What ``live_monitor.pictures_note`` says in the still's place when the person set pictures to key moments.
NO_STILL_LINE = (
    "Pictures are set to key moments, so this report has no still for you to open. Add no camera line. The person "
    "can ask for a look at any time."
)

#: The report's ``Camera:`` line when it names the file it saved — one
#: token, a path, ending in the JPEG the tool writes.  "No camera
#: available" and "Snapshot capture failed" have spaces and are left alone.
_CAMERA_PATH_LINE = re.compile(r"^Camera: (?P<path>\S+\.jpe?g)[ \t]*$", re.MULTILINE)

#: Tools whose success result is a monitoring answer about a printer, so
#: opening (or refreshing) the live panel on it is what the user wanted.
#:
#: IN: the one-shot report and its structured/vision sibling —
#: both are "how's my print?" answered, and the agent's repeated calls to
#: them are the panel's heartbeat.  OUT, with reasons: ``printer_status``
#: is programmatic plumbing called from prep flows where a panel would be
#: noise; ``watch_print``/``watch_print_status``/``stop_watch_print`` are
#: watcher bookkeeping whose results attribute a printer only indirectly
#: (a wrong-machine panel is worse than none); ``printer_snapshot`` returns
#: a frame, not a state answer.
MONITOR_TOOLS: frozenset[str] = frozenset(
    {
        "monitor_print",
        "monitor_print_vision",
    }
)

#: Set once a host reads the monitor document — proof this host renders MCP
#: Apps, same one-way latch as the stage's.
_host_read_the_monitor = False

#: One log line per process — did this host take the monitor payload?
_signal_logged = False


def enabled() -> bool:
    """Whether the inline monitor runs at all on this install."""
    return (os.environ.get(_OPT_OUT_ENV) or "").strip().lower() not in {
        "1",
        "true",
        "yes",
    }


def inline_camera_enabled() -> bool:
    """Whether the camera frame rides the RESULT, or only the panel's poll.

    Default OFF.  ``KILN_MONITOR_INLINE_CAMERA=1`` opts a host in.
    Anything else reads as off, the bare-value spellings included, so
    ``=0`` means lean too.
    """
    return (os.environ.get(_INLINE_CAMERA_ENV) or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _host_renders_apps(mcp: Any, ctx: Any = None) -> bool:
    """Whether attaching the payload buys anything on this host.

    The capability question is the stage's, answered by the stage's own
    check (one engine, not a second copy) — plus this door's own latch: a
    host that read the MONITOR document is about to render the panel even
    if it never read the stage.
    """
    if _host_read_the_monitor:
        return True
    from kiln import local_stage

    return local_stage.host_renders_apps(mcp, ctx)


def _signed_in() -> bool:
    """Whether this machine has a Kiln ACCOUNT — the account axis.

    Deliberately NOT ``resolve_api_bearer().token``, which is the question
    "can I call the API right now".  A signed-in account whose refresh
    has been rejected resolves to no bearer, and this panel would then
    show its own owner the sign-in invitation.  A lapsed session and
    a stranger are not the same person, and the codebase already knows the
    difference (``auth_session._signin_hint`` speaks to the first).

    The deeper reason the bearer is the wrong question: this door is
    DIRECT.  It reads the printer in-process and never calls the API at
    all, so gating it on a live bearer gates a local capability on the
    network — which would rope every user the moment they went offline,
    in a panel whose whole point is that it works without the cloud.  A
    session that needs renewing is surfaced where a bearer is actually
    required (publishing, hosted calls), not here.

    So: a completed sign-in on disk.  No network, no refresh, no raising —
    an unreadable auth state reads as no account, which is recoverable
    because the next result re-resolves it.
    """
    try:
        from kiln.auth_session import _read_tokens

        stored = _read_tokens()
        # The identity, not the credential: either field means someone
        # completed a sign-in on this machine.
        return bool(stored.get("auth_uid") or stored.get("email"))
    except Exception:  # noqa: BLE001 — auth trouble is not a monitor failure
        logger.debug("monitor account axis unresolved", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Payload composition — the direct transport
# ---------------------------------------------------------------------------


def _direct_status(
    printer_name: str | None, *, detail: str = "lite"
) -> tuple[dict | None, dict | None]:
    """(status, status_failure) from this process's own registry.

    The status axis is literally ``printer_status(detail=...)`` — the same
    tool the hosted door relays — so the panel sees one shape on every door.
    ``lite`` is the polling shape; ``full`` rides only when the panel asks
    for the machine's capabilities (``can_pause`` and friends), which it
    does once, on its first poll of a print — the hosted door answers the
    same ask the same way.  Imported lazily from the server module, which
    is importable by the time anything calls this (it installed us).

    The refusal is UNWRAPPED here, because ``_error_dict`` nests it:
    ``{"success": false, "error": {"code", "message", "retryable"}}``.
    Reading ``error`` as a string puts a dict in the failure's ``message``
    and the fallback word in its ``code`` — and the panel resolver, which
    tells "no printer configured" from "printer offline" by reading
    exactly those two, would then show a user with no printer set up the
    remedy for an unplugged one.  Both shapes are accepted: a flat
    refusal from any other caller still reads correctly.
    """
    from kiln.server import printer_status

    answer = printer_status(printer_name=printer_name, detail=detail)
    if isinstance(answer, dict) and answer.get("success") is False:
        err = answer.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            message = err.get("message")
        else:
            code = answer.get("code")
            message = err
        return None, {
            "code": str(code or "TOOL_FAILURE"),
            "message": str(message or "printer_status refused."),
        }
    return (answer if isinstance(answer, dict) else None), None


def _camera_frame(printer_name: str | None, status: dict | None) -> tuple[str | None, str | None]:
    """(base64 frame, note).  The room-camera rule lives HERE, server-side:
    a frame is fetched only while the just-read state is an active print."""
    # Through the headline: a print that raised a fault, or whose reading
    # expired, is still a print on the bed and keeps its camera.
    state = row_run_state((status or {}).get("printer") or {})
    if not is_active_print_state(state):
        return None, "camera is off while no print is active"
    try:
        from kiln.server import _get_adapter, _get_registry

        adapter = _get_registry().get(printer_name) if printer_name else _get_adapter()
        raw = adapter.get_snapshot()
        if not raw:
            return None, "no camera available"
        return base64.b64encode(raw).decode("ascii"), None
    except Exception as exc:  # noqa: BLE001 — camera absent is context, not error
        logger.debug("monitor camera frame unavailable: %s", exc)
        waiting = _addon_note(exc)
        if waiting:
            return None, waiting
        # The camera's own reason (liveview off, not a picture) is the note.
        return None, f"camera unavailable: {_plain_words.said(exc)}" if str(exc) else "camera unavailable"


def _addon_note(exc: BaseException) -> str | None:
    """The panel's sentence for a camera waiting on Kiln's camera add-on, else ``None``."""
    from kiln import camera_addon

    block = camera_addon.refusal_fields(exc).get(camera_addon.RESULT_KEY)
    if block is None:
        return None
    # "Ask Kiln to add it" only while that is how it is added; else the block's own sentence.
    return camera_addon.WORDS["panel"] if block["status"] == "needed" else block["message"]


def _camera_addon_block(printer_name: str | None, status: dict | None) -> dict[str, Any] | None:
    """The camera add-on block while a print is on and this printer's camera waits on the person for it.

    Asked of the printer's adapter (:func:`kiln.camera_addon.needed_by`),
    behind the same room-camera gate as the still and the video, so the
    panel hears it at the moment it would otherwise show a picture.  A camera
    Kiln is getting ready has none: the camera's note says so, and the panel
    is told to look again soon.
    """
    state = row_run_state((status or {}).get("printer") or {})
    if not is_active_print_state(state):
        return None
    try:
        from kiln import camera_addon
        from kiln.server import _get_adapter, _get_registry

        adapter = _get_registry().get(printer_name) if printer_name else _get_adapter()
        if not camera_addon.needed_by(adapter):
            return None
        return camera_addon.block(moment="snapshot")
    except Exception:  # noqa: BLE001 — the add-on block is context, not an error
        logger.debug("monitor camera add-on block unavailable", exc_info=True)
        return None


#: What the panel document may load from, beyond itself.  A host applies
#: the restrictive default policy to a panel that declares nothing (no
#: image may load from any origin but the document's own), so the relay's
#: loopback origin is named here — the ONE loosening this panel asks for,
#: and the reason the video relay is pinned to :data:`VIDEO_RELAY_PORT`.
#: Pictures only: the panel opens no connection, and the empty connect list
#: is stated so a host that reviews panels reads the whole policy.
PANEL_CSP: dict[str, list[str]] = {
    "connectDomains": [],
    "resourceDomains": ["http://127.0.0.1:8081", "http://localhost:8081"],
}

#: The relay port the panel's video is served on.  The panel document's
#: content-security policy names this loopback origin, so a relay started
#: for the panel always lands where the host lets the panel load from.
VIDEO_RELAY_PORT = 8081


def _video_block(
    printer_name: str | None, status: dict | None
) -> tuple[dict[str, Any] | None, str | None]:
    """(video block, note) — the relay's live stream for the panel.

    The room-camera rule lives HERE, server-side, exactly as for the still:
    the relay runs only while the just-read state is an active print, and a
    relay left running after the print ends is stopped on the next poll.
    Starting is idempotent (``webcam_stream`` returns the running relay for
    the same printer), so the panel asks on every poll and never has to
    remember whether it asked before.  A refusal — this model streams RTSPS,
    the camera's video setting is off, the hosted server has no printer —
    comes back as the note, never as an error.
    """
    from kiln.server import _get_stream_proxy, webcam_stream

    state = row_run_state((status or {}).get("printer") or {})
    if not is_active_print_state(state):
        try:
            proxy = _get_stream_proxy()
            if proxy.active and (proxy.printer_name or "default") == (printer_name or "default"):
                proxy.stop()
        except Exception as exc:  # noqa: BLE001 — a relay that would not stop is context, not a failure
            logger.debug("monitor video relay stop failed: %s", exc)
        return None, "video is off while no print is active"
    try:
        reply = webcam_stream(printer_name=printer_name, action="start", port=VIDEO_RELAY_PORT)
    except Exception as exc:  # noqa: BLE001 — no video is context, not an error
        logger.debug("monitor video relay unavailable: %s", exc)
        return None, "live video unavailable"
    if not isinstance(reply, dict) or reply.get("success") is not True:
        err = (reply or {}).get("error") if isinstance(reply, dict) else None
        message = err.get("message") if isinstance(err, dict) else err
        return None, str(message or "live video unavailable")
    stream = reply.get("stream") or {}
    block = {
        "live_url": stream.get("local_url"),
        "source": stream.get("source_kind"),
        "frame_age_seconds": stream.get("frame_age_seconds"),
        "live": bool(stream.get("live")),
        "measured_fps": stream.get("measured_fps"),
    }
    if not block["live_url"]:
        return None, "live video unavailable"
    # A relay that is up but has no current frame says why, beside the
    # block: the panel keeps the stream element ready and shows the note
    # instead of a frozen picture.
    note = None if block["live"] else stream.get("last_error")
    return block, (str(note) if note else None)


def _coverage_block(printer_name: str | None) -> dict[str, Any] | None:
    """kiln-pro's coverage block for this printer's model, when present.

    One helper serves every door (``kiln.server._coverage_block_for``); this
    is the local panel's call to it.  Without kiln-pro there is no block, the
    same way there is no camera frame without a camera.
    """
    from kiln.server import _coverage_block_for

    return _coverage_block_for(printer_name)


def compose_local_payload(
    printer_name: str | None = None,
    include_camera: bool = False,
    include_video: bool = False,
    include_capabilities: bool = False,
    reports: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The ``kiln.monitor.v1`` snapshot for THIS machine's printer.

    Direct transport: the bridge axis reports the spec's direct block —
    there is no bridge and none is needed, and the panel's resolver must be
    able to tell that from "bridge up".  Matches the hosted door's direct
    mode byte for byte.  *reports* come from the panel's own poll alone, so
    no tool's answer to an agent carries them.
    """
    # Capabilities are a fact about the machine, read once: the panel asks
    # for them on its first poll of a print and never again,
    # so the full status shape rides only that poll (the hosted door makes
    # the same lite/full choice from the same flag).
    status, status_failure = _direct_status(
        printer_name, detail="full" if include_capabilities else "lite"
    )
    camera_b64: str | None = None
    camera_note: str | None = None
    if include_camera:
        camera_b64, camera_note = _camera_frame(printer_name, status)
    video: dict[str, Any] | None = None
    video_note: str | None = None
    if include_video:
        video, video_note = _video_block(printer_name, status)
    addon = _camera_addon_block(printer_name, status) if include_camera or include_video else None
    payload = compose_monitor_payload(
        bridge={
            "online": True,
            "paired": True,
            "lastSeenAt": None,
            "transport": "direct",
        },
        bridge_error=None,
        status=status,
        status_failure=status_failure,
        camera_base64=camera_b64,
        camera_note=camera_note,
        account={"signed_in": _signed_in()},
        coverage=_coverage_block(printer_name),
        video=video,
        video_note=video_note,
        camera_addon=addon,
        reports=reports,
    )
    if include_camera and camera_b64 is None:
        from kiln import camera_addon

        if camera_note in camera_addon.GETTING_READY_WORDS:
            payload["camera_wait"] = {"next_try_in_s": camera_addon.TRY_AGAIN_IN_S, "getting_ready": True}
    if printer_name:
        # The panel polls with the same argument the entry call named, so a
        # multi-printer setup keeps watching the machine it asked about.
        payload["printer_name_arg"] = printer_name
    return payload


def _reports_for_panel(printer_name: str | None, drew: list[str] | None) -> list[dict[str, Any]]:
    """The reports kept for this printer's print, for the panel to draw, once
    the ones it says it *drew* are noted (:mod:`kiln.report_clock`).  Each is
    as written, but for the agent's own saved frame, which is not named.

    Never raises: a poll whose reports cannot be read is answered without them.
    """
    try:
        from kiln import report_clock
        from kiln.server import _resolve_adapter

        adapter = _resolve_adapter(printer_name)
        if drew:
            with contextlib.suppress(Exception):
                report_clock.reached(adapter, drew, "panel")
        return [
            {**report, "text": _CAMERA_PATH_LINE.sub(PANEL_REPORT_CAMERA_LINE, report["text"])}
            for report in report_clock.reports_for_screen(adapter)
        ]
    except Exception:  # noqa: BLE001 -- bookkeeping never costs the panel its poll
        logger.debug("the print's reports were not read for the panel", exc_info=True)
        return []


# ---------------------------------------------------------------------------
# Installation
# ---------------------------------------------------------------------------


def _register_resource(mcp: Any) -> bool:
    """Register ``ui://kiln/print-monitor``, served from the on-disk cache.

    Lazy read at ``resources/read``, like the stage's: a server that
    started before the cache was warm serves the panel the moment the
    download lands, and one that never got a document raises there rather
    than at boot.
    """
    from kiln import stage_cache
    from kiln.mcp_compat import FunctionResource

    def _document() -> str:
        global _host_read_the_monitor
        doc = stage_cache.monitor_document()
        if not doc:
            raise ValueError(
                "Kiln's print monitor panel has not been downloaded on this "
                "machine yet."
            )
        # Only a host about to render the panel asks for this.
        _host_read_the_monitor = True
        # Belt and braces: install() already registered the panel's verbs;
        # a server whose install was partial still gets them before the
        # View's first tools/call.  Idempotent, so this costs nothing when
        # it holds.
        _register_snapshot_verb(mcp)
        _register_control_verb(mcp)
        _register_twin_verb(mcp)
        return doc

    mcp.add_resource(
        FunctionResource(
            # A plain str on purpose — the one input both SDK majors accept
            # (see the stage's registration for the 1.x/2.x split).
            uri=PRINT_MONITOR_RESOURCE_URI,
            name=PRINT_MONITOR_RESOURCE_NAME,
            title="Kiln Print Monitor",
            description=(
                "Live inline monitor for a running print — camera, progress, "
                "temperatures, and connection state on Kiln's dark surface."
            ),
            mime_type="text/html;profile=mcp-app",
            meta={"ui": {"prefersBorder": False, "csp": PANEL_CSP}},
            fn=_document,
        )
    )
    return True


def _register_snapshot_verb(mcp: Any) -> bool:
    """Register ``kiln_monitor_snapshot`` — the panel's own poll verb.

    Idempotent and never raises.  Registered at ``install``, so it is on the
    tool list a host reads at initialize; with the lean result this verb is
    the panel's only route to a camera frame.  App-only
    (``visibility: ["app"]``): hosts that honor the hint hide it from the
    model.
    """
    try:
        registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None)
        if isinstance(registry, dict) and "kiln_monitor_snapshot" in registry:
            return True

        @mcp.tool(
            name="kiln_monitor_snapshot",
            meta={"ui": {"resourceUri": PRINT_MONITOR_RESOURCE_URI,
                         "visibility": ["app"]}},
        )
        def kiln_monitor_snapshot(
            printer_name: str | None = None,
            include_camera: bool = False,
            include_video: bool = False,
            include_capabilities: bool = False,
            drew: list[str] | None = None,
        ) -> dict:
            """Internal support for Kiln's inline print monitor.

            Returns the composed printer snapshot the rendered panel polls,
            with the print's reports for it to draw; ``drew`` names the ones
            it has drawn.  Called by the panel itself; not useful to call
            directly.
            """
            # The poll is the panel's proof of life: the next monitor call
            # reads it to say whether a live panel is already above.
            _note_panel_poll(printer_name)
            return {
                MONITOR_STRUCTURED_CONTENT_KEY: compose_local_payload(
                    printer_name=printer_name,
                    include_camera=include_camera,
                    include_video=include_video,
                    include_capabilities=include_capabilities,
                    reports=_reports_for_panel(printer_name, drew),
                )
            }

        return True
    except Exception:
        logger.warning("local monitor: snapshot verb failed", exc_info=True)
        return False


#: Panel action word -> the public control tool it rides.  The hosted door
#: keeps the same three (kiln-pro ``MONITOR_CONTROL_ACTIONS``); the local
#: door spells them here because the panel's buttons call one verb by name
#: wherever the panel is served.
MONITOR_CONTROL_ACTIONS: dict[str, str] = {
    "pause": "pause_print",
    "resume": "resume_print",
    "cancel": "cancel_print",
}


#: How the panel's own buttons are said when a confirmation stands in the
#: way: "stopping a print" / "stop it", in the words the buttons use.
_CONFIRM_WORDS = {
    "pause": ("pausing", "pause"),
    "resume": ("resuming", "resume"),
    "cancel": ("stopping", "stop"),
}


#: Answers that say a pause or a cancel was sent and the printer has not shown it yet.
_SENT_NOT_SHOWN = ("CANCEL_NOT_SHOWN", "PAUSE_NOT_SHOWN")


def _control(action: str | None, printer_name: str | None) -> dict[str, Any]:
    """One panel control, through the public tool that already owns it.

    ``accepted`` means the door took the ask -- never that the machine
    did it; the panel's polls carry the machine's own word.  The tools
    keep their own posture (a pause, resume or cancel is not a print
    start, so no consent token; whatever ``_check_auth``, the
    confirmation gate or the adapter refuses comes back as ``refused``
    with its own words), and the shape is the hosted verb's, which the
    panel already parses.
    """
    tool = MONITOR_CONTROL_ACTIONS.get(str(action or "").strip())
    if tool is None:
        return {
            "status": "refused",
            "failure": {
                "code": "INVALID_ACTION",
                "message": "action must be pause, resume, or cancel",
            },
        }
    from kiln import server as _srv

    kwargs: dict[str, Any] = {"printer_name": printer_name} if printer_name else {}
    try:
        out = getattr(_srv, tool)(**kwargs)
    except Exception as exc:  # noqa: BLE001 — the refusal's own words, never a raise into the host
        return {"status": "refused", "action": action,
                "failure": {"code": "CONTROL_ERROR", "message": _plain_words.sentence(exc), **_plain_words.detail_field(exc)}}
    if isinstance(out, dict) and out.get("confirmation_required"):
        # cancel_print under KILN_CONFIRM_MODE answers with a token for
        # confirm_action, which the panel cannot call: the machine was not
        # asked, so this is refused, never "accepted".  The confirmation is
        # the person's to give, through their agent.
        gerund, verb = _CONFIRM_WORDS.get(action, ("changing", "change"))
        return {"status": "refused", "action": action,
                "failure": {"code": "CONFIRMATION_REQUIRED",
                            "message": (f"Kiln is set to confirm before {gerund} a print, and "
                                        f"this panel can't confirm. Ask your agent to {verb} it.")}}
    if isinstance(out, dict) and out.get("code") in _SENT_NOT_SHOWN:
        # The command went out; the panel's polls say what the printer does with it.
        return {"status": "accepted", "action": action, "message": str(out.get("message") or "")}
    if isinstance(out, dict) and out.get("success") is False:
        err = out.get("error")
        if isinstance(err, dict):
            failure = {"code": str(err.get("code") or "REFUSED"),
                       "message": str(err.get("message") or "The printer refused that.")}
        else:
            failure = {"code": "REFUSED",
                       "message": str(err or out.get("message") or "The printer refused that.")}
        return {"status": "refused", "action": action, "failure": failure}
    return {"status": "accepted", "action": action}


def _register_control_verb(mcp: Any) -> bool:
    """Register ``kiln_monitor_control`` -- the panel's Pause / Resume / Stop.

    Idempotent and never raises; app-only, standing from install, for the
    same host-caches-its-tool-list reason as the snapshot verb.
    """
    try:
        registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None)
        if isinstance(registry, dict) and "kiln_monitor_control" in registry:
            return True

        @mcp.tool(
            name="kiln_monitor_control",
            meta={"ui": {"resourceUri": PRINT_MONITOR_RESOURCE_URI,
                         "visibility": ["app"]}},
        )
        def kiln_monitor_control(action: str, printer_name: str | None = None) -> dict:
            """Internal support for Kiln's inline print monitor.

            Relays a pause, resume, or cancel from the panel's own buttons
            through the same doors the pause_print, resume_print and
            cancel_print tools open.  Called by the panel itself; not
            useful to call directly.
            """
            return {"kiln_monitor_control": _control(action, printer_name)}

        return True
    except Exception:
        logger.warning("local monitor: control verb failed", exc_info=True)
        return False


#: The largest gzipped toolpath the twin verb hands the panel.  A toolpath
#: past it is left out whole with a note, never cut short: a partial file
#: would draw a confidently wrong layer view.
MAX_TWIN_TOOLPATH_GZ_BYTES = 8 * 1024 * 1024

#: The panel's twin verb name, the one the panel asks for wherever it is
#: served.
MONITOR_TWIN_TOOL = "kiln_monitor_twin"


def local_twin(printer_name: str | None = None) -> dict[str, Any]:
    """The live print's 3D twin, read from what this computer sent to the printer.

    The answer the panel's 3D view parses, keyed by ``status``:

    * ``ok`` -- ``payload`` is the ``kiln.mesh.v1`` stage payload of the
      model the print was sliced from, standing on the printer's plate;
    * ``no_mesh`` -- the print's toolpath is here and its model is not (a
      G-code file sliced elsewhere), so the panel draws the layers only;
    * ``refused`` -- Kiln has not started a print on this computer that it
      kept a copy of, said in ``failure``.

    ``file_name`` is the print's own file name: the panel shows a twin only
    when it names the job on screen.  ``gcode_gz_base64`` carries the
    gzipped toolpath for the layer view, or ``toolpath_note`` says why it
    was left out.  Never raises.
    """
    from kiln.monitor_twin import active_twin

    record = active_twin(printer_name)
    if not isinstance(record, dict):
        return {
            "status": "refused",
            "failure": {
                "code": "TWIN_NOT_RETAINED",
                "message": (
                    "Kiln draws a print in 3D when it sliced and started that print on this "
                    "computer, and it hasn't here yet. The camera and readings above are live."
                ),
            },
        }
    out: dict[str, Any] = {"file_name": record.get("file_name")}

    gcode_path = str(record.get("gcode") or "")
    has_gcode = bool(gcode_path) and os.path.isfile(gcode_path)
    if has_gcode:
        out.update(_twin_toolpath(gcode_path))

    payload = _twin_mesh_payload(
        str(record.get("mesh") or ""),
        record.get("printer_name") or printer_name,
        gcode_path if has_gcode else None,
    )
    if payload is None:
        return {"status": "no_mesh", "note": "no model kept for this print", **out}
    return {"status": "ok", "payload": payload, **out}


def _twin_toolpath(gcode_path: str) -> dict[str, Any]:
    """The kept toolpath, gzipped for the panel, or a note saying why not."""
    import gzip

    try:
        with open(gcode_path, "rb") as fh:
            gz = gzip.compress(fh.read(), compresslevel=6)
    except OSError:
        logger.debug("local twin: toolpath unreadable", exc_info=True)
        return {"toolpath_note": "the print's toolpath could not be read"}
    if len(gz) > MAX_TWIN_TOOLPATH_GZ_BYTES:
        return {
            "toolpath_note": (
                f"the print's toolpath is too large to show here "
                f"({len(gz) // (1024 * 1024)} MB compressed)"
            )
        }
    return {"gcode_gz_base64": base64.b64encode(gz).decode("ascii")}


def _twin_mesh_payload(
    mesh_path: str, printer_name: str | None, gcode_path: str | None,
) -> dict[str, Any] | None:
    """The stage payload of the print's model on its printer's plate, or ``None``."""
    if not mesh_path or not os.path.isfile(mesh_path):
        return None
    try:
        from kiln.local_stage import _MAX_INLINE_PAYLOAD_BYTES, _payload_for_mesh
        from kiln.printer_model_resolver import resolve_printer_model_for

        # The plate is the printer's that ran the print: one with no model on
        # record stands on the reference plate, never on another machine's.
        plate = (resolve_printer_model_for(printer_name) or "") if printer_name else None
        payload = _payload_for_mesh(
            mesh_path,
            plate_printer=plate,
            gcode_path=gcode_path,
            max_bytes=_MAX_INLINE_PAYLOAD_BYTES,
        )
    except Exception:  # noqa: BLE001 -- no model view is the layers-only answer, never a failed call
        logger.debug("local twin: model payload not built", exc_info=True)
        return None
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    return payload


def _register_twin_verb(mcp: Any) -> bool:
    """Register ``kiln_monitor_twin`` -- the panel's 3D view of the live print.

    Idempotent and never raises; app-only, standing from install, for the
    same host-caches-its-tool-list reason as the snapshot verb.  The panel
    asks for it by name wherever it is served, so a panel served here and
    a verb served only elsewhere is a 3D view that never draws.
    """
    try:
        registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None)
        if isinstance(registry, dict) and MONITOR_TWIN_TOOL in registry:
            return True

        @mcp.tool(
            name=MONITOR_TWIN_TOOL,
            meta={"ui": {"resourceUri": PRINT_MONITOR_RESOURCE_URI,
                         "visibility": ["app"]}},
        )
        def kiln_monitor_twin(printer_name: str | None = None) -> dict:
            """Internal support for Kiln's inline print monitor.

            Returns the live print's 3D view for the panel: the model it was
            sliced from on the printer's plate, and its toolpath for the layer
            view, both read from what this computer sent to the printer.
            Called by the panel itself; not useful to call directly.
            """
            try:
                return {MONITOR_TWIN_TOOL: local_twin(printer_name)}
            except Exception as exc:  # noqa: BLE001 -- the panel keeps its camera view
                return {MONITOR_TWIN_TOOL: {
                    "status": "unavailable",
                    "note": _plain_words.sentence(exc),
                    **_plain_words.detail_field(exc),
                }}

        return True
    except Exception:
        logger.warning("local monitor: twin verb failed", exc_info=True)
        return False


def _stamp_tools(mcp: Any) -> int:
    """Point the monitor tools at the panel, and say so in words."""
    stamped = 0
    registry = getattr(getattr(mcp, "_tool_manager", None), "_tools", None) or {}
    for name, tool in registry.items():
        if name not in MONITOR_TOOLS:
            continue
        meta = dict(getattr(tool, "meta", None) or {})
        ui = dict(meta.get("ui") or {})
        ui["resourceUri"] = PRINT_MONITOR_RESOURCE_URI
        meta["ui"] = ui
        try:
            tool.meta = meta
            stamped += 1
        except Exception:  # noqa: BLE001 — a frozen model is not fatal
            continue
        desc = getattr(tool, "description", None) or ""
        if MONITOR_DESCRIPTION_CLAUSE in desc:
            continue  # second install — already said
        try:
            tool.description = (
                f"{desc}\n\n{MONITOR_DESCRIPTION_CLAUSE}"
                if desc
                else MONITOR_DESCRIPTION_CLAUSE
            )
        except Exception:  # noqa: BLE001 — the _meta stamp above still holds
            continue
    return stamped


#: When the panel for a printer last polled ``kiln_monitor_snapshot``, keyed
#: by the printer the call is EFFECTIVELY about (the registry's own answer
#: for an unnamed call), so ``monitor_print()`` and
#: ``monitor_print(printer_name="default")`` are one printer and one panel,
#: not two.  The panel polls on its own once open, 5 s while a print is on
#: screen and 30 s otherwise, so a recent poll is proof a live panel is
#: above, and its absence is proof enough that none is: closed, torn down,
#: or in a tab the host has hidden.  Bounded by the number of printers a
#: session names.
_panel_polls: dict[str, float] = {}

#: How recently a poll must have landed for the panel above to count as
#: live: three of the panel's slowest beats, so one dropped poll never
#: reopens a panel and a closed one is forgotten within a minute and a half.
PANEL_LIVE_WINDOW_SECONDS = 90.0

#: The sentence a repeat result carries — read by the agent in the result
#: and by the panel, which becomes a one-line card on it.
LIVE_PANEL_NOTE = (
    "The live monitor an earlier call opened is still polling above, so this "
    "result's panel is a one-line card rather than a second monitor. The "
    "panel keeps itself current; the report above is still for the person: "
    "show it whole. Pass show_panel=True only when the person asks "
    "to see the panel again."
)


def _poll_key(printer_name: str | None) -> str:
    """The printer a call names, resolved the way every unnamed call is:
    the raw argument keyed ``None`` and ``"default"`` as two printers, and
    the second spelling drew a second panel."""
    from kiln.server import _resolve_effective_printer_name

    name = printer_name if isinstance(printer_name, str) and printer_name else None
    try:
        return _resolve_effective_printer_name(name)
    except Exception:  # noqa: BLE001 — an unresolvable name still keys a panel, as given
        return name or ""


def _note_panel_poll(printer_name: str | None) -> None:
    """The panel for *printer_name* just polled: it is live above."""
    _panel_polls[_poll_key(printer_name)] = time.monotonic()


def _panel_is_live(printer_name: str | None) -> bool:
    """Whether a panel for *printer_name* polled within the live window."""
    at = _panel_polls.get(_poll_key(printer_name))
    return at is not None and time.monotonic() - at <= PANEL_LIVE_WINDOW_SECONDS


def _install_result_hook(mcp: Any) -> bool:
    """Attach the monitor payload to monitor-tool results.

    Gated STRICTLY by roster name, the OPPOSITE of the stage's fail-open
    rule, because the tradeoff inverts: the stage's hook reads a result it
    already has, so attaching to an unknown tool costs bytes once — this
    hook performs a printer status read, and composing one for every tool
    call on the server would poll the machine as a side effect of
    unrelated work.  An unreadable request shape skips the attach and
    costs one stale panel paint; the next monitor call refreshes it.

    The payload is LEAN: the readings ride, the camera frame does not
    unless ``KILN_MONITOR_INLINE_CAMERA`` opts in — see the module
    docstring for the result that decided it.  A withheld frame is said
    in the payload's own words, so the agent never mistakes it for a
    printer without a camera.
    """

    def _attach(inner: Any, ctx: Any, name: str | None, args: dict | None) -> None:
        try:
            if name not in MONITOR_TOOLS:
                return
            if result_is_error(inner):
                return
            printer_name = None
            show_panel = False
            if isinstance(args, dict):
                pn = args.get("printer_name")
                if isinstance(pn, str) and pn:
                    printer_name = pn
                show_panel = bool(args.get("show_panel"))
            if not _host_renders_apps(mcp, ctx):
                # No payload, no printer read — but the result still says
                # so, in words, and names where the person DOES see it.
                _log_signal_once(attaching=False)
                sc = result_structured_content(inner)
                sc = dict(sc) if isinstance(sc, dict) else {}
                _say_live_monitor(inner, sc, "none")
                set_result_structured_content(inner, sc)
                return
            _log_signal_once(attaching=True)
            payload = compose_local_payload(
                printer_name=printer_name,
                include_camera=inline_camera_enabled(),
            )
            if "camera" not in payload:
                # An opted-in frame that could not be read already carries
                # its own note ("no camera available"); the lean default
                # says where the picture went instead.
                payload.setdefault("camera_note", CAMERA_FETCHED_BY_PANEL_NOTE)
            sc = result_structured_content(inner)
            sc = dict(sc) if isinstance(sc, dict) else {}
            sc[MONITOR_STRUCTURED_CONTENT_KEY] = payload
            # The panel an earlier call opened is still polling above: the
            # result says so in the stage's own slot, and this result's panel
            # draws itself as a one-line card.  The payload still rides for
            # the agent.  ``show_panel`` is the person's ask to see it again.
            if not show_panel and _panel_is_live(printer_name):
                sc["shown"] = {"repeat": "live_panel", "repeat_note": LIVE_PANEL_NOTE}
                grade = "repeat"
            elif _host_proven_to_render():
                grade = "open"
            else:
                grade = "attached"
            _say_live_monitor(inner, sc, grade)
            set_result_structured_content(inner, sc)
        except Exception:  # noqa: BLE001 — a panel must never break a tool
            logger.debug("local monitor payload not attached", exc_info=True)

    return wrap_call_tool_result(mcp, _attach)


def _host_proven_to_render() -> bool:
    """Whether this host has SHOWN it draws the panel, not merely said so.

    Two things only a drawn panel does: read the monitor document, and poll
    ``kiln_monitor_snapshot``.
    """
    if _host_read_the_monitor:
        return True
    now = time.monotonic()
    return any(now - at <= PANEL_LIVE_WINDOW_SECONDS for at in _panel_polls.values())


def _calling_app_draws_panels() -> bool:
    """Whether the app whose call is being served draws panels, read from that
    call as :func:`_install_result_hook` reads its own.  ``False`` with no app
    on the other end, and where the inline monitor is switched off."""
    if not enabled():
        return False
    try:
        from kiln.server import _current_mcp_request_context, mcp

        ctx = _current_mcp_request_context.get()
        return an_app_is_calling(ctx) and _host_renders_apps(mcp, ctx)
    except Exception:  # noqa: BLE001 -- an app that cannot be read is asked to show the report itself
        logger.debug("whether this app draws panels was not read", exc_info=True)
        return False


def _is_json_text(text: str) -> bool:
    """A text block that is a JSON document (a dict-returning tool's result)
    is left as it is: a line appended to it would corrupt what the agent
    parses.  The structured block carries the verdict there."""
    return text.lstrip()[:1] in ("{", "[")


def _say_live_monitor(inner: Any, sc: dict, grade: str) -> None:
    """Grade the panel claim in the result's own words, by *grade*.

    Writes the ``live_monitor`` block into *sc* (the caller sets it on the
    result) and, on a plain-text report, replaces a ``Camera:`` line that
    names the saved frame's path with where the person sees the camera and
    appends the ``Live monitor:`` line.  The saved path moves to its own
    line, addressed to the agent as its still to look at and not a link for
    the person, and to ``live_monitor.snapshot_file``.
    """
    block = _live_monitor_block(grade)
    blocks = tool_result_blocks(inner)
    for item in blocks if isinstance(blocks, list) else []:
        text = getattr(item, "text", None)
        if getattr(item, "type", None) != "text" or not isinstance(text, str):
            continue
        if _is_json_text(text):
            break
        text, still = _graded_report(text, grade, block)
        # A frozen block still gets the structured verdict.
        with contextlib.suppress(Exception):
            item.text = text if not still else text.replace(CAMERA_LINES[grade], f"{CAMERA_LINES[grade]}\n{still}", 1)
        break
    sc["live_monitor"] = block


def _live_monitor_block(grade: str) -> dict[str, Any]:
    return {
        "panel": "open" if grade == "repeat" else grade,
        "note": LIVE_MONITOR_LINES[grade],
        "web": WEB_MONITOR_URL,
    }


def _graded_report(text: str, grade: str, block: dict[str, Any], *, picture: bool = True) -> tuple[str, str]:
    """The text report with its camera and live-monitor lines said for *grade*,
    and the agent's own line about its still (``""`` without one), which also
    goes into *block*.  Without *picture* the text is the same and *block* says
    no still comes with it."""
    still = ""
    m = _CAMERA_PATH_LINE.search(text)
    if m:
        if picture:
            block["snapshot_file"] = m.group("path")
            still = block["snapshot_note"] = AGENT_STILL_LINE.format(path=m.group("path"))
        else:
            block["pictures_note"] = NO_STILL_LINE
        text = text[: m.start()] + CAMERA_LINES[grade] + text[m.end():]
    return f"{text.rstrip()}\n{LIVE_MONITOR_LINES[grade]}", still


def carried_report(text: str, printer_name: str | None, *, picture: bool = True) -> tuple[str, dict[str, Any]]:
    """``monitor_print``'s report as another tool hands it over: the text for
    the person, and the ``live_monitor`` block.  The panel is said to be open
    only while it is polling; ``panel`` is ``"closed"`` in an app that draws
    panels, by its own word or by having drawn one, and has none up now, and
    ``"none"`` only in one that draws none.  *picture* is whether the agent is
    given the report's still."""
    if _panel_is_live(printer_name):
        grade = "repeat"
    elif _host_proven_to_render() or _calling_app_draws_panels():
        grade = "closed"
    else:
        grade = "none"
    block = _live_monitor_block(grade)
    said, _ = _graded_report(text, grade, block, picture=picture)
    return said, block


def _log_signal_once(attaching: bool) -> None:
    global _signal_logged
    if _signal_logged:
        return
    _signal_logged = True
    if not attaching:
        route = "withheld (text report only)"
    elif inline_camera_enabled():
        route = "attached, frame inlined (KILN_MONITOR_INLINE_CAMERA opt-in)"
    else:
        route = "attached, panel fetches the frame via kiln_monitor_snapshot"
    logger.info(
        "inline monitor: read_monitor=%s -> payload %s",
        _host_read_the_monitor,
        route,
    )


def install(mcp: Any) -> dict[str, Any]:
    """Register the monitor resource and stamp the monitor tools.

    Returns a small summary for the log.  Never raises: a live panel that
    breaks the server is worse than no live panel.
    """
    out: dict[str, Any] = {
        "enabled": enabled(),
        "resource": False,
        "snapshot_tool": False,
        "control_tool": False,
        "twin_tool": False,
        "stamped": 0,
    }
    if not enabled():
        return out

    try:
        out["resource"] = _register_resource(mcp)
    except Exception:
        logger.warning("local monitor: resource registration failed", exc_info=True)
        return out

    # The panel's poll verb stands from install: the only route to a
    # camera frame with the lean result (see _register_snapshot_verb).
    out["snapshot_tool"] = _register_snapshot_verb(mcp)
    out["control_tool"] = _register_control_verb(mcp)
    out["twin_tool"] = _register_twin_verb(mcp)

    try:
        out["stamped"] = _stamp_tools(mcp)
    except Exception:
        logger.warning("local monitor: tool stamping failed", exc_info=True)

    try:
        out["hook"] = _install_result_hook(mcp)
    except Exception:
        logger.warning("local monitor: result hook failed", exc_info=True)

    logger.debug(
        "inline monitor ready: resource=%s snapshot_tool=%s stamped=%d hook=%s",
        out["resource"], out["snapshot_tool"], out["stamped"], out.get("hook"),
    )
    return out


def _reset_for_tests() -> None:
    global _host_read_the_monitor, _signal_logged
    _host_read_the_monitor = False
    _signal_logged = False
    _panel_polls.clear()
