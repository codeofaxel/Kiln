"""The ``kiln.monitor.v1`` wire — the inline print monitor's snapshot format.

This is the ONE home of the monitor payload contract, the way
:mod:`kiln.mesh_payload` is the one home of the mesh wire.  It began life
beside the hosted connector (kiln-pro's MCP Apps layer), which now
re-exports it from here — promoted when the local door learned to speak it,
exactly as the promotion note beside its original definition said it would
be.  A second copy of a wire format is a second wire format, so there is
exactly one.

It is serialization, not curated knowledge: which facts ride under which
keys, and nothing about what they mean.  The meaning lives in the six-state
resolver (the web Monitor's model, ported into the panel), which consumes
these axes and is the only place allowed to resolve a view.

The axes, mirroring the web resolver's inputs exactly:

* ``bridge`` / ``bridge_error`` — the pairing/reachability answer and the
  separate fact that the QUESTION failed.  A local instance answering for
  its own printer reports ``transport: "direct"`` — no bridge exists and
  none is needed, and the reader must be able to tell that from "bridge up".
* ``status`` / ``status_failure`` — the status tool's own answer, and its
  own structured refusal, which is a different fact from the transport
  failing.
* ``camera`` / ``camera_note`` — optional context, never an error.
* ``video`` / ``video_note`` — a live stream the panel can play from this
  machine's relay, or in words why there is none.  ``live_url`` is the
  relay's loopback MJPEG endpoint; ``frame_age_seconds`` and ``live`` say
  whether the picture is current, so a frozen frame is never presented as
  live.  Composed only by a door on the printer's own machine and only
  while a print is on it (the room-camera rule, server-side); the hosted
  relay door carries a note saying video is local-only.
* ``account`` — who is watching, where a door cares.  The hosted door never
  composes this axis (its callers are signed in structurally); the local
  door reports ``signed_in`` so the panel can offer the sign-in invitation
  instead of the live view.  Absent means "the door does not gate".
* ``camera_wait`` — beside a camera that gave no picture, when the panel
  should ask it again: ``next_try_in_s``, and ``getting_ready`` when the
  picture comes by itself and there is nothing to press.  Absent, the panel
  keeps its own pace.
* ``camera_addon`` — present while the printer's camera is waiting on the
  person for Kiln's camera add-on: the same block a refused snapshot carries
  (:func:`kiln.camera_addon.block`), whose ``status``, ``message`` and
  ``command`` a panel says in place of a bare no-picture caption.  Absent
  means nothing is waiting.
* ``reports`` — the print's reports as Kiln wrote them, oldest first, for the
  panel to draw.  Composed for the panel's own poll, never for a tool's
  answer to an agent.  ``text`` is one report, whole: someone else's words in
  it (the print file's name) stand between the marks of
  :mod:`kiln.quoted_text`, and a panel draws it as text, never as markup.
  Absent means no report is kept.
"""

from __future__ import annotations

from typing import Any

#: structuredContent key the composed snapshot rides under.
MONITOR_STRUCTURED_CONTENT_KEY = "kiln_monitor"

#: The payload's self-identifying kind marker.
MONITOR_PAYLOAD_KIND = "kiln.monitor.v1"

#: Machine states that mean "a print is on this machine" — the server-side
#: twin of the panel resolver's isPrintingish().  The camera gate reads this
#: SERVER-SIDE: a printer camera is a room camera, and the active-print rule
#: must not be enforceable only by panel JS.
#: "stale" is included: the camera gate must fail CLOSED.  A reading that
#: has expired cannot show the bed is empty, and a room camera opened on
#: that assumption is the one mistake this gate exists to prevent.
ACTIVE_PRINT_STATES = frozenset(
    {"printing", "paused", "busy", "cancelling", "stopping", "pausing", "stale"}
)


#: The ``video`` block's keys, in the order the panel reads them.
VIDEO_KEYS: tuple[str, ...] = (
    "live_url",
    "source",
    "frame_age_seconds",
    "live",
    "measured_fps",
)

#: One report's keys in the ``reports`` list, as
#: :func:`kiln.report_clock.reports_for_screen` names them.
REPORT_KEYS: tuple[str, ...] = (
    "id",
    "because",
    "percent",
    "layer",
    "text",
    "seconds_ago",
    "on_screen",
)


def is_active_print_state(state: Any) -> bool:
    """True when the machine's state word means a print is on it."""
    return isinstance(state, str) and state in ACTIVE_PRINT_STATES


def compose_monitor_payload(
    bridge: dict[str, Any] | None,
    bridge_error: str | None,
    status: dict[str, Any] | None,
    status_failure: dict[str, Any] | None,
    camera_base64: str | None,
    camera_note: str | None,
    account: dict[str, Any] | None = None,
    coverage: dict[str, Any] | None = None,
    video: dict[str, Any] | None = None,
    video_note: str | None = None,
    camera_addon: dict[str, Any] | None = None,
    reports: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The ``kiln.monitor.v1`` snapshot — pure composition, no I/O.

    Mirrors the web resolver's input axes exactly (monitorView.ts
    ``MonitorInputs``): the bridge answer and its failure are separate facts,
    the status tool's own refusal (``status_failure``) is a different fact
    from the transport failing, and the camera is optional context, never an
    error.  The panel's ported resolver consumes these axes; nothing here
    pre-resolves a view, because the resolver is the one place allowed to.
    """
    payload: dict[str, Any] = {"kind": MONITOR_PAYLOAD_KIND}
    if bridge is not None:
        payload["bridge"] = {
            "online": bool(bridge.get("online")),
            "paired": bool(bridge.get("paired")),
            "lastSeenAt": bridge.get("lastSeenAt"),
        }
        # Direct mode (a local instance on the printer's own machine) marks
        # its transport so a reader can tell "bridge up" from "no bridge
        # needed" — the panel ignores unknown fields, the agent should not.
        if bridge.get("transport"):
            payload["bridge"]["transport"] = bridge["transport"]
        # Why the relay last refused this bridge (its sign-in lapsed), as the
        # status route sends it.  The panel's and the web's resolvers read it
        # on the offline branch; a reader that does not know it sees plain
        # offline, which is what it would have seen before.
        refusal = bridge.get("refusal")
        if isinstance(refusal, dict) and refusal.get("reason"):
            payload["bridge"]["refusal"] = {
                "reason": str(refusal["reason"]),
                "at": refusal.get("at"),
            }
    if bridge_error:
        payload["bridge_error"] = bridge_error
    if status is not None:
        payload["status"] = status
    if status_failure is not None:
        payload["status_failure"] = {
            "code": status_failure.get("code"),
            "message": status_failure.get("message"),
        }
    if camera_base64:
        payload["camera"] = {"image_base64": camera_base64}
    if camera_note:
        payload["camera_note"] = camera_note
    if account is not None:
        payload["account"] = {"signed_in": bool(account.get("signed_in"))}
    if coverage:
        # What is actually watching this print, per failure class — composed
        # by kiln-pro when it is present, and shown BEFORE the user walks
        # away.  Optional context like the camera: its absence is never an
        # error, and the panel ignores fields it does not know.
        payload["coverage"] = {
            "headline": coverage.get("headline"),
            "by_status": coverage.get("by_status") or {},
            "known": bool(coverage.get("known")),
        }
        # The machine's own name and each conditional detector's clause,
        # when kiln-pro says them: the watching sentence names WHO watches
        # ("Your Bambu Lab A1 can't watch for spaghetti"), never "the
        # printer".  Optional, like the block's other courtesy fields.
        label = coverage.get("printer_label")
        if isinstance(label, str) and label.strip():
            payload["coverage"]["printer_label"] = label.strip()
        conditions = coverage.get("conditions")
        if isinstance(conditions, dict) and conditions:
            payload["coverage"]["conditions"] = {
                str(k): str(v) for k, v in conditions.items() if isinstance(v, str) and v
            }
    if video:
        # The relay's answer, projected to what the panel needs and nothing
        # more: where to play, what is feeding it, and how old the newest
        # frame is.  Unknown keys are dropped here so a relay field can
        # never leak onto the wire by accident.
        payload["video"] = {key: video.get(key) for key in VIDEO_KEYS}
    if video_note:
        payload["video_note"] = video_note
    if isinstance(camera_addon, dict) and camera_addon:
        payload["camera_addon"] = dict(camera_addon)
    if reports:
        # Projected like the video block, so nothing else of Kiln's record of
        # the print can ride along.  The text goes whole: a cut could take off
        # a closing quote mark.
        payload["reports"] = [{key: report.get(key) for key in REPORT_KEYS} for report in reports]
    return payload
